"""End-to-end check of virtual keys, attribution, model allow-lists, rate limits and budgets.

    ADMIN_TOKEN=admin-secret AUTH_MODE=required \
    OPENAI_BASE_URL=http://localhost:9000 ANTHROPIC_BASE_URL=http://localhost:9000 \
        uvicorn app.main:app --port 8000          # (with the mock provider on :9000)
    ADMIN_TOKEN=admin-secret python scripts/smoke_limits.py

Uses fresh team names each run, so it is safe to run repeatedly.
"""
import asyncio
import os
import secrets
import sys

import httpx

GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
ADMIN = {"authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"}
CHAT = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Say hello"}]}
RUN = secrets.token_hex(3)
results: list[bool] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    results.append(bool(cond))
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))


async def chat(c, key, body=None, **headers):
    return await c.post("/v1/chat/completions", json=body or CHAT, headers={"authorization": f"Bearer {key}", **headers})


async def new_key(c, **body):
    r = await c.post("/admin/keys", json=body, headers=ADMIN)
    assert r.status_code == 201, r.text
    return r.json()


async def main() -> None:
    async with httpx.AsyncClient(base_url=GW, timeout=30) as c:
        # ---- authentication -------------------------------------------------------------------
        r = await c.post("/v1/chat/completions", json=CHAT)
        check("no key -> 401", r.status_code == 401)
        r = await chat(c, "sk-a-real-openai-key")
        check("real provider key is rejected, not forwarded -> 401", r.status_code == 401)
        r = await c.post("/admin/keys", json={"team": "x"}, headers={"authorization": "Bearer wrong"})
        check("admin API rejects a wrong admin token -> 401", r.status_code == 401)

        # ---- keys + attribution -------------------------------------------------------------------
        team = f"search-{RUN}"
        k = await new_key(c, team=team, project="autocomplete", name="autocomplete-prod", rate_limit_rpm=6,
                          allowed_models=["gpt-4o-mini", "claude-*"])
        check("key created once, raw key shown", k["key"].startswith("gw-") and "warning" in k)
        listed = (await c.get("/admin/keys", params={"team": team}, headers=ADMIN)).json()
        check("raw key and hash are never listed", len(listed) == 1 and "key" not in listed[0] and "key_hash" not in listed[0])
        r = await c.post("/v1/chat/completions", json=CHAT, headers={"authorization": f"Bearer {k['key']}", "x-gateway-team": "spoofed"})
        check("valid key works", r.status_code == 200, f"remaining={r.headers.get('x-ratelimit-remaining-requests')}")
        r = await c.post("/v1/messages", headers={"x-api-key": k["key"]}, json={
            "model": "claude-3-5-haiku-20241022", "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]})
        check("Anthropic-style x-api-key works", r.status_code == 200)

        # ---- model allow-list ---------------------------------------------------------------------------
        r = await chat(c, k["key"], {**CHAT, "model": "gpt-4o"})
        check("model outside the allow-list -> 403", r.status_code == 403, r.json()["error"]["message"])

        # ---- rate limit (6/min; 3 slots already used above, including the 403: rate limiting runs before the model check) ------------------------
        codes = [(await chat(c, k["key"])).status_code for _ in range(7)]
        check("rate limit: successes then 429", 429 in codes and codes.index(429) >= 1, str(codes))
        r = await chat(c, k["key"])
        check("429 carries Retry-After", r.status_code == 429 and int(r.headers["retry-after"]) >= 1, f"retry-after={r.headers.get('retry-after')}")

        # ---- key budget ------------------------------------------------------------------------------------
        bteam = f"budget-{RUN}"
        b = await new_key(c, team=bteam, project="batch", name=f"tiny-budget-{RUN}", monthly_budget_usd="0.0001")
        codes = [(await chat(c, b["key"])).status_code for _ in range(20)]
        ok = codes.count(200)
        check("key budget: requests allowed until spend reaches the limit, then 402", 5 <= ok <= 15 and codes[ok:] == [402] * (20 - ok), f"{ok} ok, then 402s")
        r = await chat(c, b["key"])
        check("402 error type is budget_exceeded", r.status_code == 402 and r.json()["error"]["type"] == "budget_exceeded", r.json()["error"]["message"])

        # ---- team budget shared by all of a team's keys --------------------------------------------------------
        fteam = f"finance-{RUN}"
        await c.put(f"/admin/teams/{fteam}", json={"monthly_budget_usd": "0.0002"}, headers=ADMIN)
        f1, f2 = await new_key(c, team=fteam, name="f1"), await new_key(c, team=fteam, name="f2")
        while (await chat(c, f1["key"])).status_code == 200:
            pass
        r = await chat(c, f2["key"])
        check("team budget spent via key 1 also blocks key 2", r.status_code == 402 and "team" in r.json()["error"]["message"])

        # ---- revoke ---------------------------------------------------------------------------------------------------
        v = await new_key(c, team=team, name="to-revoke")
        check("key works before revoke", (await chat(c, v["key"])).status_code == 200)
        await c.post(f"/admin/keys/{v['id']}/revoke", headers=ADMIN)
        r = await chat(c, v["key"])
        check("revoked key is refused immediately -> 401", r.status_code == 401 and "revoked" in r.json()["error"]["message"])

        # ---- raising a limit takes effect --------------------------------------------------------------------------------
        await c.patch(f"/admin/keys/{b['id']}", json={"monthly_budget_usd": "5"}, headers=ADMIN)
        check("raising the budget unblocks the key", (await chat(c, b["key"])).status_code == 200)

        r = await c.put(f"/admin/teams/{fteam}", json={"monthly_budget_usd": "0.00001"}, headers=ADMIN)
        check("budgets finer than $0.0001 are rejected instead of silently becoming $0", r.status_code == 422)

        await asyncio.sleep(2.5)                                    # let the batch writer flush
        budgets = {x["label"]: x for x in (await c.get("/admin/budgets", headers=ADMIN)).json()}
        tb = budgets.get(f"tiny-budget-{RUN}")
        check("/admin/budgets shows spend against the limit", tb is not None and float(tb["spent_usd"]) > 0, str(tb and (tb["spent_usd"], tb["limit_usd"])))
        alerts = (await c.get("/admin/alerts", headers=ADMIN)).json()
        mine = sorted(int(float(a["threshold"]) * 100) for a in alerts if f"tiny-budget-{RUN}" in a["label"])
        check("alerts recorded at 80% and 100%", mine[:2] == [80, 100], str(mine))
        print("healthz:", (await c.get("/healthz")).json())
    sys.exit(0 if all(results) else 1)


asyncio.run(main())
