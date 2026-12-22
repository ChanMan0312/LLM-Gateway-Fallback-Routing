"""In-process integration tests for steps 4 + 5: keys, attribution, model allow-lists, rate limits, budgets."""
import uuid
from decimal import Decimal as D

import httpx
from fastapi import FastAPI

from app.limits import BudgetTracker, RateLimiter
from app.providers.anthropic import AnthropicProvider
from app.providers.openai import OpenAIProvider
from app.proxy import GatewayProxy
from app.routes import router
from app.writer import budget_rows
from mock_provider.server import app as mock_app
from tests.test_auth import info
from tests.test_proxy import FakeWriter, prices

CHAT = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello there"}]}
AUTH = lambda k: {"authorization": f"Bearer {k}"}


class FakeKeyStore:
    def __init__(self, **keys): self.keys = keys
    async def lookup(self, raw): return self.keys.get(raw)


class Store:
    def __init__(self): self.totals = {}
    async def __call__(self, scopes, period): return {s: self.totals[s] for s in scopes if s in self.totals}


def build(keys, *, provider_key=None, budget_totals=None, rpm_default=None, **proxy_kw):
    writer, store = FakeWriter(), Store()
    store.totals = budget_totals or {}
    upstream = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock_app), base_url="http://mock")
    budgets = BudgetTracker(store)
    proxy = GatewayProxy(
        providers={"openai": OpenAIProvider("http://mock", provider_key), "anthropic": AnthropicProvider("http://mock", provider_key)},
        http=upstream, writer=writer, pricebook=prices(), keystore=FakeKeyStore(**keys), key_prefix="gw-",
        rate_limiter=RateLimiter(), default_rate_limit_rpm=rpm_default, budgets=budgets, **proxy_kw)
    gw = FastAPI(); gw.include_router(router); gw.state.proxy = proxy
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gw), base_url="http://gw"), writer, budgets


async def test_missing_unknown_revoked_expired_and_real_provider_keys_are_all_401_and_never_reach_the_provider():
    from datetime import datetime, timedelta, timezone
    client, writer, _ = build({"gw-revoked": info(revoked=True), "gw-expired": info(expires_at=datetime.now(timezone.utc) - timedelta(days=1))})
    for headers, needle in [({}, "Missing or invalid"), (AUTH("gw-unknown"), "invalid"), (AUTH("gw-revoked"), "revoked"),
                            (AUTH("gw-expired"), "expired"), (AUTH("sk-a-real-openai-key"), "Missing or invalid")]:
        r = await client.post("/v1/chat/completions", json=CHAT, headers=headers)
        assert r.status_code == 401 and needle in r.json()["error"]["message"], headers
        assert "x-mock-saw-auth" not in r.headers
    assert writer.events == []


async def test_valid_key_sets_identity_from_the_key_and_ignores_spoofed_team_headers():
    k = info(team="search", project="autocomplete")
    client, writer, _ = build({"gw-ok": k})
    r = await client.post("/v1/chat/completions", json=CHAT, headers={**AUTH("gw-ok"), "x-gateway-team": "finance",
                          "x-gateway-project": "payroll", "x-gateway-user": "alice", "x-gateway-tags": "feature=x"})
    assert r.status_code == 200
    (e,) = writer.events
    assert (e.team, e.project, e.team_id, e.project_id, e.virtual_key_id) == ("search", "autocomplete", k.team_id, k.project_id, k.id)
    assert e.end_user == "alice" and e.tags == {"feature": "x"}                  # client-supplied labels are kept


async def test_gateway_key_is_never_forwarded_upstream_and_the_provider_key_is_used_instead():
    client, _, _ = build({"gw-ok": info()}, provider_key="sk-real-secret")
    r = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))
    assert r.headers["x-mock-saw-auth"] == "Bearer sk-real-secret"
    client, _, _ = build({"gw-ok": info()}, provider_key=None)                    # no provider key configured
    r = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))
    assert r.headers["x-mock-saw-auth"] == ""                                     # ...still nothing leaks
    body = {"model": "claude-3-5-haiku-20241022", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]}
    r = await client.post("/v1/messages", json=body, headers={"x-api-key": "gw-ok"})   # Anthropic-style auth header
    assert r.status_code == 200 and "gw-ok" not in r.headers["x-mock-saw-auth"]


async def test_model_allow_list_403_with_glob_and_dated_model_names():
    client, writer, _ = build({"gw-ok": info(allowed_models=("gpt-4o-mini", "claude-*"))})
    assert (await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))).status_code == 200
    ok = await client.post("/v1/chat/completions", json={**CHAT, "model": "gpt-4o-mini-2024-07-18"}, headers=AUTH("gw-ok"))
    assert ok.status_code == 200                                                  # dated name matches via its canonical name
    r = await client.post("/v1/chat/completions", json={**CHAT, "model": "gpt-4o"}, headers=AUTH("gw-ok"))
    assert r.status_code == 403 and r.json()["error"]["type"] == "permission_error"
    blocked = writer.events[-1]
    assert blocked.error_type == "model_not_allowed" and blocked.cost_usd == 0 and blocked.output_tokens == 0


async def test_rate_limit_returns_429_with_retry_after_and_is_logged_but_throttled():
    client, writer, _ = build({"gw-ok": info(rate_limit_rpm=2)}, blocked_log_interval_s=60)
    r1 = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))
    r2 = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))
    assert (r1.status_code, r2.status_code) == (200, 200)
    assert r1.headers["x-ratelimit-remaining-requests"] == "1" and r2.headers["x-ratelimit-remaining-requests"] == "0"
    for _ in range(5):
        r = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))
        assert r.status_code == 429 and r.json()["error"]["type"] == "rate_limit_error"
        assert 1 <= int(r.headers["retry-after"]) <= 60 and r.headers["x-ratelimit-limit-requests"] == "2"
    limited = [e for e in writer.events if e.error_type == "rate_limited"]
    assert len(limited) == 1 and limited[0].status_code == 429 and limited[0].cost_usd == 0   # 5 refusals, 1 logged
    assert len([e for e in writer.events if e.status_code == 200]) == 2           # refusals never reached the provider


async def test_rate_limits_are_per_key_and_default_limit_applies_to_keys_without_their_own():
    client, _, _ = build({"gw-a": info(rate_limit_rpm=1), "gw-b": info(), "gw-c": info(rate_limit_rpm=1)}, rpm_default=2)
    codes = lambda *rs: [r.status_code for r in rs]
    a1 = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-a"))
    a2 = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-a"))
    c1 = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-c"))
    assert codes(a1, a2, c1) == [200, 429, 200]                                   # a's limit does not affect c
    b = [await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-b")) for _ in range(3)]
    assert codes(*b) == [200, 200, 429]                                           # default of 2 applied to b


async def test_budget_exhaustion_blocks_with_402_after_spend_reaches_the_limit():
    # each mock request costs ~$0.0000123, so a $0.00002 budget lets two through (the 2nd ends over the line)
    client, writer, budgets = build({"gw-ok": info(key_budget=D("0.00002"))})
    codes = [(await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))).status_code for _ in range(4)]
    assert codes == [200, 200, 402, 402]
    r = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH("gw-ok"))
    assert r.status_code == 402 and r.json()["error"]["type"] == "budget_exceeded" and "exhausted" in r.json()["error"]["message"]
    assert any(e.error_type == "budget_exceeded" and e.cost_usd == 0 for e in writer.events)
    assert budgets._reserved[("key", writer.events[0].virtual_key_id)] == 0       # reservations were all released


async def test_team_budget_applies_to_every_key_of_the_team_and_existing_spend_counts():
    team_id = uuid.uuid4()
    a, b = info(team_id=team_id, team_budget=D("1")), info(team_id=team_id, team_budget=D("1"))
    client, _, _ = build({"gw-a": a, "gw-b": b}, budget_totals={("team", team_id): D("1.00")})   # already at the limit
    for key in ("gw-a", "gw-b"):
        r = await client.post("/v1/chat/completions", json=CHAT, headers=AUTH(key))
        assert r.status_code == 402 and "team search" in r.json()["error"]["message"]


async def test_budget_reservations_are_released_for_errors_and_streams_too():
    k = info(key_budget=D("50"))
    client, writer, budgets = build({"gw-ok": k})
    await client.post("/v1/chat/completions", json=CHAT, headers={**AUTH("gw-ok"), "x-mock-scenario": "429"})
    await client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers=AUTH("gw-ok"))
    await client.post("/v1/messages", json={"model": "claude-3-5-haiku-20241022", "max_tokens": 9, "stream": True,
                      "messages": [{"role": "user", "content": "x"}]}, headers=AUTH("gw-ok"))
    scope = ("key", k.id)
    assert budgets._reserved[scope] == 0 and not budgets._open
    assert budgets.effective_spend(scope) == sum(e.cost_usd for e in writer.events)    # local total == what was logged


async def test_unpriced_model_policy_block_refuses_budgeted_keys_only():
    budgeted, free = info(key_budget=D("5")), info()
    body = {**CHAT, "model": "mystery-model"}
    client, _, _ = build({"gw-b": budgeted, "gw-f": free}, unpriced_policy="block")
    r = await client.post("/v1/chat/completions", json=body, headers=AUTH("gw-b"))
    assert r.status_code == 400 and "no configured price" in r.json()["error"]["message"]
    assert (await client.post("/v1/chat/completions", json=body, headers=AUTH("gw-f"))).status_code == 200
    client, _, _ = build({"gw-b": budgeted}, unpriced_policy="allow")
    assert (await client.post("/v1/chat/completions", json=body, headers=AUTH("gw-b"))).status_code == 200


# --------------------------------------------------------------------------- writer budget rows
def _event(**kw):
    from datetime import datetime, timezone
    from app.events import UsageEvent
    base = dict(event_id=uuid.uuid4(), ts=datetime(2026, 12, 15, 10, tzinfo=timezone.utc), request_id=uuid.uuid4(), attempt_no=1,
                team="t", project="p", end_user=None, environment=None, tags={}, virtual_key_id=None, team_id=None, project_id=None,
                provider="openai", endpoint="/v1/chat/completions", model="m", model_raw="m", streamed=False, status_code=200,
                error_type=None, client_disconnected=False, input_tokens=1, output_tokens=1, cached_tokens=0, cache_write_tokens=0,
                reasoning_tokens=0, usage_estimated=False, cost_usd=D("1"), price_id=1, latency_ms=1, ttft_ms=None)
    return UsageEvent(**{**base, **kw})


def test_budget_rows_sum_per_scope_and_month_and_skip_free_or_anonymous_events():
    from datetime import datetime, timezone
    k, p, t = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    batch = [_event(virtual_key_id=k, project_id=p, team_id=t, cost_usd=D("0.5")),
             _event(virtual_key_id=k, project_id=p, team_id=t, cost_usd=D("0.25")),
             _event(virtual_key_id=k, team_id=t, cost_usd=D("1"), ts=datetime(2027, 1, 1, 0, 0, 1, tzinfo=timezone.utc)),   # next month
             _event(virtual_key_id=k, team_id=t, cost_usd=None),                  # unpriced: nothing to add
             _event(virtual_key_id=k, team_id=t, cost_usd=D("0")),                # blocked: nothing to add
             _event(cost_usd=D("9"))]                                             # no identity (auth off)
    rows = {(s, sid, per.isoformat()): amt for s, sid, per, amt in budget_rows(batch)}
    assert rows == {("key", k, "2026-12-01"): D("0.75"), ("project", p, "2026-12-01"): D("0.75"), ("team", t, "2026-12-01"): D("0.75"),
                    ("key", k, "2027-01-01"): D("1"), ("team", t, "2027-01-01"): D("1")}
    assert budget_rows([]) == []
