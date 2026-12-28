"""Gemini through the whole gateway (in-process): URL-borne model, ?key=, streaming, thinking, caching, limits."""
import uuid
from decimal import Decimal as D

import httpx
from fastapi import FastAPI

from app.events import Attribution
from app.limits import BudgetTracker, RateLimiter
from app.providers.anthropic import AnthropicProvider
from app.providers.gemini import GeminiProvider
from app.providers.openai import OpenAIProvider
from app.proxy import GatewayProxy, RequestContext
from app.pricing import PriceBook
from app.routes import router
from mock_provider.server import WORDS, app as mock_app
from tests.test_auth import info
from tests.test_proxy import FakeWriter
from tests.test_proxy_auth import FakeKeyStore, Store

MODEL = "gemini-3-flash-preview"
GEN = f"/v1beta/models/{MODEL}:generateContent"
STREAM = f"/v1beta/models/{MODEL}:streamGenerateContent"
BODY = {"contents": [{"role": "user", "parts": [{"text": "Say hello"}]}]}
HDR = lambda k: {"x-goog-api-key": k}


def prices():
    book = PriceBook()
    book.load([dict(id=7, provider="gemini", model=m, input_per_mtok=i, output_per_mtok=o, cached_input_per_mtok=c, cache_write_per_mtok=None)
               for m, i, o, c in [(MODEL, "0.50", "3.00", "0.05"), ("gemini-2.0-flash", "0.10", "0.40", None)]])
    return book


def build(keys=None, provider_key=None, **kw):
    writer = FakeWriter()
    upstream = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock_app), base_url="http://mock")
    proxy = GatewayProxy(
        providers={"gemini": GeminiProvider("http://mock", provider_key), "openai": OpenAIProvider("http://mock", None),
                   "anthropic": AnthropicProvider("http://mock", None)},
        http=upstream, writer=writer, pricebook=prices(),
        keystore=FakeKeyStore(**keys) if keys is not None else None, key_prefix="gw-",
        rate_limiter=RateLimiter() if keys is not None else None, budgets=BudgetTracker(Store()) if keys is not None else None, **kw)
    gw = FastAPI(); gw.include_router(router); gw.state.proxy = proxy
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gw), base_url="http://gw"), writer, proxy


async def test_generate_content_is_relayed_and_metered_with_the_model_taken_from_the_url():
    client, writer, _ = build()
    r = await client.post(GEN, json=BODY, headers={**HDR("anything"), "x-gateway-team": "search"})
    assert r.status_code == 200 and r.json()["candidates"][0]["content"]["parts"][0]["text"]
    (e,) = writer.events
    assert (e.provider, e.model, e.model_raw, e.endpoint, e.team, e.streamed) == ("gemini", MODEL, MODEL, GEN, "search", False)
    assert e.output_tokens == len(WORDS) and e.input_tokens > 0 and not e.usage_estimated and e.price_id == 7
    expected = (D(e.input_tokens) * D("0.50") + D(e.output_tokens) * D("3.00")) / 1_000_000
    assert e.cost_usd == expected.quantize(D("0.00000001"))


async def test_streaming_with_alt_sse_is_metered_from_the_last_chunk():
    client, writer, _ = build()
    r = await client.post(STREAM, params={"alt": "sse"}, json=BODY, headers=HDR("x"))
    assert r.headers["content-type"].startswith("text/event-stream") and r.text.count("data:") >= 3
    (e,) = writer.events
    assert e.streamed and not e.usage_estimated and not e.client_disconnected
    assert e.output_tokens == len(WORDS) and e.ttft_ms is not None


async def test_stream_delivered_in_tiny_slices_is_still_metered_exactly():
    client, writer, _ = build()
    await client.post(STREAM, params={"alt": "sse"}, json=BODY, headers={**HDR("x"), "x-mock-scenario": "split"})
    (e,) = writer.events
    assert e.output_tokens == len(WORDS) and not e.usage_estimated


async def test_without_alt_sse_google_streams_a_json_array_and_that_is_metered_too():
    client, writer, _ = build()
    r = await client.post(STREAM, json=BODY, headers=HDR("x"))
    assert isinstance(r.json(), list) and len(r.json()) >= 3
    (e,) = writer.events
    assert not e.streamed and e.output_tokens == len(WORDS) and not e.usage_estimated


async def test_thinking_tokens_are_billed_as_output():
    client, writer, _ = build()
    await client.post(GEN, json=BODY, headers={**HDR("x"), "x-mock-scenario": "thinking"})
    (e,) = writer.events
    assert e.reasoning_tokens == 40 and e.output_tokens == len(WORDS) + 40
    expected = (D(e.input_tokens) * D("0.50") + D(e.output_tokens) * D("3.00")) / 1_000_000
    assert e.cost_usd == expected.quantize(D("0.00000001"))


async def test_cached_tokens_are_priced_at_the_cached_rate():
    client, writer, _ = build()
    await client.post(GEN, json=BODY, headers={**HDR("x"), "x-mock-scenario": "cache"})
    (e,) = writer.events
    assert e.cached_tokens > 0 and e.input_tokens > 0
    expected = (D(e.input_tokens) * D("0.50") + D(e.cached_tokens) * D("0.05") + D(e.output_tokens) * D("3.00")) / 1_000_000
    assert e.cost_usd == expected.quantize(D("0.00000001"))


async def test_the_pinned_version_the_api_reports_is_priced_as_the_base_model():
    client, writer, _ = build()
    await client.post("/v1beta/models/gemini-2.0-flash:generateContent", json=BODY, headers=HDR("x"))
    (e,) = writer.events
    assert e.model == "gemini-2.0-flash" and e.model_raw == "gemini-2.0-flash-001" and e.cost_usd is not None


async def test_unknown_models_are_logged_without_a_cost_and_errors_pass_through_in_google_format():
    client, writer, _ = build()
    await client.post("/v1beta/models/gemini-future:generateContent", json=BODY, headers=HDR("x"))
    assert writer.events[0].cost_usd is None and writer.events[0].model == "gemini-future"
    r = await client.post(GEN, json=BODY, headers={**HDR("x"), "x-mock-scenario": "429"})
    assert r.status_code == 429 and r.json()["error"]["status"] == "RESOURCE_EXHAUSTED"
    assert writer.events[1].error_type == "RESOURCE_EXHAUSTED" and writer.events[1].status_code == 429


async def test_v1_works_and_unsupported_methods_get_a_google_style_404():
    client, writer, _ = build()
    assert (await client.post(f"/v1/models/{MODEL}:generateContent", json=BODY, headers=HDR("x"))).status_code == 200
    for path in (f"/v1beta/models/{MODEL}:embedContent", f"/v1beta/models/{MODEL}:countTokens", "/v1beta/interactions", "/v2/models/x:generateContent"):
        r = await client.post(path, json=BODY, headers=HDR("x"))
        assert r.status_code in (404, 405), path
    r = await client.post(f"/v1beta/models/{MODEL}:embedContent", json=BODY, headers=HDR("x"))
    assert r.json()["error"]["status"] == "NOT_FOUND" and "generateContent" in r.json()["error"]["message"]
    assert len(writer.events) == 1                                            # only the one that was supported


# ------------------------------------------------------------------------------------------ identity
async def test_virtual_key_as_header_or_as_query_parameter_and_it_is_never_forwarded():
    k = info(team="search", project="autocomplete")
    client, writer, _ = build({"gw-ok": k}, provider_key="AIza-gateway-secret")
    via_header = await client.post(GEN, json=BODY, headers=HDR("gw-ok"))
    via_query = await client.post(GEN, params={"key": "gw-ok"}, json=BODY)
    for r in (via_header, via_query):
        assert r.status_code == 200
        assert r.headers["x-mock-saw-auth"] == "AIza-gateway-secret"           # the provider's own key, not ours
        assert r.headers["x-mock-saw-key-param"] == ""                         # ?key= never reaches Google
    assert [(e.team, e.project, e.virtual_key_id) for e in writer.events] == [("search", "autocomplete", k.id)] * 2


async def test_alt_sse_survives_while_the_credential_is_stripped_from_the_query_string():
    client, _, _ = build({"gw-ok": info()}, provider_key=None)
    r = await client.post(STREAM, params={"alt": "sse", "key": "gw-ok"}, json=BODY)
    assert r.headers["content-type"].startswith("text/event-stream")           # alt=sse was forwarded
    assert r.headers["x-mock-saw-auth"] == "" and r.headers["x-mock-saw-key-param"] == ""


async def test_bad_keys_get_a_google_style_401_and_real_google_keys_are_refused():
    client, writer, _ = build({"gw-ok": info()})
    for kw in ({}, {"headers": HDR("AIzaSyRealGoogleKey")}, {"params": {"key": "AIzaSyRealGoogleKey"}}, {"headers": HDR("gw-unknown")}):
        r = await client.post(GEN, json=BODY, **kw)
        assert r.status_code == 401 and r.json()["error"]["status"] == "UNAUTHENTICATED", kw
    assert writer.events == []


async def test_with_auth_off_a_key_in_the_query_string_is_moved_to_the_header_for_google():
    client, _, _ = build()                                                   # no key store: pass-through mode
    r = await client.post(GEN, params={"key": "client-google-key"}, json=BODY)
    assert r.headers["x-mock-saw-auth"] == "client-google-key" and r.headers["x-mock-saw-key-param"] == ""


# ---------------------------------------------------------------------------------- limits and budgets
async def test_model_allow_list_uses_the_model_in_the_url():
    client, writer, _ = build({"gw-ok": info(allowed_models=(MODEL,))})
    assert (await client.post(GEN, json=BODY, headers=HDR("gw-ok"))).status_code == 200
    r = await client.post("/v1beta/models/gemini-2.0-flash:generateContent", json=BODY, headers=HDR("gw-ok"))
    assert r.status_code == 403 and r.json()["error"]["status"] == "PERMISSION_DENIED"
    assert writer.events[-1].error_type == "model_not_allowed"


async def test_rate_limit_and_budget_refusals_use_google_error_shapes():
    client, _, _ = build({"gw-rate": info(rate_limit_rpm=1), "gw-poor": info(key_budget=D("0.00000001"))})
    await client.post(GEN, json=BODY, headers=HDR("gw-rate"))
    r = await client.post(GEN, json=BODY, headers=HDR("gw-rate"))
    assert r.status_code == 429 and r.json()["error"]["status"] == "RESOURCE_EXHAUSTED" and "retry-after" in r.headers
    await client.post(GEN, json=BODY, headers=HDR("gw-poor"))
    r = await client.post(GEN, json=BODY, headers=HDR("gw-poor"))
    assert r.status_code == 402 and r.json()["error"]["code"] == 402


async def test_budget_reservation_sizes_itself_from_generation_config_max_output_tokens():
    _, _, proxy = build()
    provider = proxy.providers["gemini"]
    ctx = RequestContext(request_id=uuid.uuid4(), provider="gemini", endpoint=GEN, attribution=Attribution(), model_requested=MODEL, input_estimate=100)
    cost = lambda body: proxy._estimate_cost(provider, body, ctx)
    assert cost({}) == D("0.001586")                                           # (100 * 0.50 + 512 * 3.00) / 1e6
    assert cost({"generationConfig": {"maxOutputTokens": 1000}}) == D("0.00305")
    assert cost({"generationConfig": {"maxOutputTokens": 999999}}) == cost({"generationConfig": {"maxOutputTokens": 2048}})
