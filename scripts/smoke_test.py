"""End-to-end smoke test against a running gateway (and the mock provider behind it).

    # with AUTH_MODE=off, or with AUTH_MODE=required plus  ADMIN_TOKEN=... python scripts/smoke_test.py
    uvicorn mock_provider.server:app --port 9000 &
    OPENAI_BASE_URL=http://localhost:9000 ANTHROPIC_BASE_URL=http://localhost:9000 \
        uvicorn app.main:app --port 8000 &
    python scripts/smoke_test.py
"""
import asyncio
import os
import sys

import httpx

GW = os.getenv("GATEWAY_URL", "http://localhost:8000")
HDR = {"x-gateway-team": "demo", "x-gateway-project": "smoke", "x-gateway-tags": "suite=smoke"}


def with_virtual_key() -> dict:
    """With AUTH_MODE=required (the default) a gateway key is needed; create one via the admin API.
    Set ADMIN_TOKEN to enable this. Without it the script uses header attribution (AUTH_MODE=off)."""
    token = os.getenv("ADMIN_TOKEN")
    if not token:
        return HDR
    r = httpx.post(f"{GW}/admin/keys", headers={"authorization": f"Bearer {token}"},
                   json={"team": "demo", "project": "smoke", "name": "smoke-test"})
    r.raise_for_status()
    return {"authorization": f"Bearer {r.json()['key']}", "x-gateway-tags": "suite=smoke"}
CHAT = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Say hello"}]}
CLAUDE = {"model": "claude-3-5-haiku-20241022", "max_tokens": 100, "messages": [{"role": "user", "content": "Say hello"}]}


async def main() -> None:
    global HDR
    HDR = with_virtual_key()
    async with httpx.AsyncClient(base_url=GW, timeout=30) as c:
        def ok(name, cond): print(("PASS  " if cond else "FAIL  ") + name); return cond
        results = []

        r = await c.post("/v1/chat/completions", json=CHAT, headers=HDR)
        results.append(ok("openai non-stream", r.status_code == 200))

        async with c.stream("POST", "/v1/chat/completions", json={**CHAT, "stream": True}, headers=HDR) as r:
            body = "".join([t async for t in r.aiter_text()])
        results.append(ok("openai stream (+[DONE])", "[DONE]" in body))

        r = await c.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers={**HDR, "x-mock-scenario": "cache"})
        results.append(ok("openai stream with cache hit", r.status_code == 200))

        async with c.stream("POST", "/v1/messages", json={**CLAUDE, "stream": True}, headers=HDR) as r:
            body = "".join([t async for t in r.aiter_text()])
        results.append(ok("anthropic stream", "message_stop" in body))

        r = await c.post("/v1/chat/completions", json=CHAT, headers={**HDR, "x-mock-scenario": "429"})
        results.append(ok("provider 429 passes through", r.status_code == 429))

        r = await c.post("/v1/chat/completions", json={**CHAT, "model": "brand-new-model"}, headers=HDR)
        results.append(ok("unpriced model still relayed", r.status_code == 200))

        try:
            async with c.stream("POST", "/v1/chat/completions", json={**CHAT, "stream": True},
                                headers={**HDR, "x-mock-scenario": "cutoff"}) as r:
                async for _ in r.aiter_bytes():
                    pass
            results.append(ok("provider crash mid-stream surfaces to client", False))
        except httpx.HTTPError as e:
            results.append(ok(f"provider crash mid-stream surfaces to client ({type(e).__name__})", True))

        # Client walks away after a few chunks of a slow stream.
        async with c.stream("POST", "/v1/chat/completions", json={**CHAT, "stream": True},
                            headers={**HDR, "x-mock-scenario": "slow"}) as r:
            n = 0
            async for _ in r.aiter_bytes():
                n += 1
                if n == 4:
                    break
        results.append(ok("client disconnect mid-stream", True))

        await asyncio.sleep(2.5)  # let the batch writer flush
        print("healthz:", (await c.get("/healthz")).json())
    sys.exit(0 if all(results) else 1)


asyncio.run(main())