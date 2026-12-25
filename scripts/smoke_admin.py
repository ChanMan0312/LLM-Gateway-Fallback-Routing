"""End-to-end check of day-to-day administration: new model -> price -> backfill -> price change, and limit changes.

    ADMIN_TOKEN=admin-secret python scripts/smoke_admin.py      (gateway + mock provider running, see README)
"""
import asyncio
import os
import secrets
import sys

import httpx

GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
ADMIN = {"authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"}
RUN = secrets.token_hex(3)
results: list[bool] = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("PASS  " if cond else "FAIL  ") + name + (f"   [{detail}]" if detail else ""))


async def main() -> None:
    async with httpx.AsyncClient(base_url=GW, timeout=30) as c:
        team, model = f"pricing-{RUN}", f"newmodel-{RUN}"
        key = (await c.post("/admin/keys", json={"team": team, "project": "p1", "name": f"k-{RUN}"}, headers=ADMIN)).json()
        body = {"model": model, "messages": [{"role": "user", "content": "Say hello"}]}

        async def ask():
            r = await c.post("/v1/chat/completions", json=body, headers={"authorization": f"Bearer {key['key']}"})
            assert r.status_code == 200, r.text

        async def spend() -> float:
            await asyncio.sleep(2.2)                                    # batch writer flush
            rows = (await c.get("/admin/keys", params={"team": team}, headers=ADMIN)).json()
            return float(rows[0]["spent_this_month_usd"])

        # 1. a model nobody priced yet ---------------------------------------------------------------------------------
        await ask()
        check("unpriced model adds no spend", await spend() == 0)
        u = [x for x in (await c.get("/admin/prices/unpriced", headers=ADMIN)).json() if x["model"] == model]
        check("it is listed under /admin/prices/unpriced", len(u) == 1 and u[0]["requests"] == 1, str(u and u[0]["requests"]))

        # 2. add the model ------------------------------------------------------------------------------------------------------
        r = await c.put(f"/admin/prices/openai/{model}", headers=ADMIN, json={"input_per_mtok": "1.0", "output_per_mtok": "2.0", "notes": "launch price"})
        check("PUT price creates the model", r.status_code == 200 and r.json()["active"] is True, r.text[:80])
        r = await c.put(f"/admin/prices/nonsense/{model}", headers=ADMIN, json={"input_per_mtok": "1", "output_per_mtok": "1"})
        check("unknown provider is rejected -> 400", r.status_code == 400)
        r = await c.put(f"/admin/prices/openai/{model}", headers=ADMIN, json={"input_per_mtok": "-1", "output_per_mtok": "1"})
        check("negative price is rejected -> 422", r.status_code == 422)
        await ask()
        s1 = await spend()
        check("new requests are priced immediately", s1 > 0, f"one request cost ${s1:.8f}")

        # 3. the request logged before the price existed ---------------------------------------------------------------------------
        r = await c.post("/admin/prices/backfill", headers=ADMIN)
        bf = r.json()
        mine = [m for m in bf["models"] if m["model"] == model]
        check("backfill prices the earlier request", len(mine) == 1 and mine[0]["events"] == 1, str(mine))
        s2 = await spend()
        check("...and adds its cost to the key's budget counter", abs((s2 - s1) - s1) < s1 * 0.01, f"spend {s1:.8f} -> {s2:.8f}")
        left = [x for x in (await c.get("/admin/prices/unpriced", headers=ADMIN)).json() if x["model"] == model]
        check("model no longer listed as unpriced", left == [])
        bf2 = (await c.post("/admin/prices/backfill", headers=ADMIN)).json()
        check("backfill is idempotent (nothing left to price)", not [m for m in bf2["models"] if m["model"] == model])

        # 4. change the price: applies going forward only ----------------------------------------------------------------------------
        r = await c.put(f"/admin/prices/openai/{model}", headers=ADMIN, json={"input_per_mtok": "10.0", "output_per_mtok": "20.0"})
        check("price change accepted", r.status_code == 200)
        await ask()
        s3 = await spend()
        check("same request now costs 10x", abs((s3 - s2) - 10 * s1) < 10 * s1 * 0.01, f"+${s3 - s2:.8f} vs ${s1:.8f} before")
        hist = [x for x in (await c.get("/admin/prices", params={"history": "true"}, headers=ADMIN)).json() if x["model"] == model]
        check("history keeps both versions, newest first", len(hist) == 2 and float(hist[0]["input_per_mtok"]) == 10.0, f"{len(hist)} versions")
        cur = [x for x in (await c.get("/admin/prices", headers=ADMIN)).json() if x["model"] == model]
        check("/admin/prices shows only the current one", len(cur) == 1 and float(cur[0]["input_per_mtok"]) == 10.0)
        fut = await c.put(f"/admin/prices/openai/{model}", headers=ADMIN, json={"input_per_mtok": "99", "output_per_mtok": "99", "effective_from": "2099-01-01T00:00:00Z"})
        check("a future-dated price is scheduled, not applied", fut.status_code == 200 and fut.json()["active"] is False)
        cur = [x for x in (await c.get("/admin/prices", headers=ADMIN)).json() if x["model"] == model]
        check("...current price is unchanged", float(cur[0]["input_per_mtok"]) == 10.0)

        # 5. teams and limits ------------------------------------------------------------------------------------------------------------
        r = await c.put(f"/admin/teams/{team}", json={"monthly_budget_usd": "250"}, headers=ADMIN)
        r2 = await c.put(f"/admin/projects/{team}/p1", json={"monthly_budget_usd": "40"}, headers=ADMIN)
        t = [x for x in (await c.get("/admin/teams", headers=ADMIN)).json() if x["team"] == team][0]
        check("team and project budgets are set and listed", float(t["monthly_budget_usd"]) == 250 and float(t["projects"][0]["monthly_budget_usd"]) == 40)
        await c.put(f"/admin/teams/{team}", json={"monthly_budget_usd": None}, headers=ADMIN)
        t = [x for x in (await c.get("/admin/teams", headers=ADMIN)).json() if x["team"] == team][0]
        check("a null budget removes the limit", t["monthly_budget_usd"] is None)
        r = await c.patch(f"/admin/keys/{key['id']}", json={"rate_limit_rpm": 3, "monthly_budget_usd": "7.5"}, headers=ADMIN)
        check("key limits change in place", r.status_code == 200 and r.json()["rate_limit_rpm"] == 3 and float(r.json()["monthly_budget_usd"]) == 7.5)
        codes = [(await c.post("/v1/chat/completions", json=body, headers={"authorization": f"Bearer {key['key']}"})).status_code for _ in range(5)]
        check("the new rate limit is enforced right away", codes.count(429) >= 2, str(codes))
    sys.exit(0 if all(results) else 1)


asyncio.run(main())
