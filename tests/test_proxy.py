"""In-process integration tests: gateway app -> proxy -> mock provider, no network, no database."""
import json
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from app.pricing import PriceBook
from app.providers.anthropic import AnthropicProvider
from app.providers.base import StreamTap
from app.providers.openai import OpenAIProvider
from app.proxy import GatewayProxy
from app.routes import router
from mock_provider.server import WORDS, app as mock_app


class FakeWriter:
    def __init__(self): self.events = []
    def enqueue(self, e): self.events.append(e)


def prices():
    b = PriceBook()
    b.load([dict(id=1, provider="openai", model="gpt-4o-mini", input_per_mtok="0.15", output_per_mtok="0.60",
                 cached_input_per_mtok="0.075", cache_write_per_mtok=None),
            dict(id=2, provider="anthropic", model="claude-3-5-haiku", input_per_mtok="0.80", output_per_mtok="4.00",
                 cached_input_per_mtok="0.08", cache_write_per_mtok="1.00")])
    return b


def build(openai=None):
    writer = FakeWriter()
    upstream = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock_app), base_url="http://mock")
    proxy = GatewayProxy(providers={"openai": openai or OpenAIProvider("http://mock", None),
                                    "anthropic": AnthropicProvider("http://mock", None)},
                         http=upstream, writer=writer, pricebook=prices())
    gw = FastAPI()
    gw.include_router(router)
    gw.state.proxy = proxy
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=gw), base_url="http://gw")
    return client, writer, proxy, upstream


CHAT = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello there"}]}


async def test_non_stream_openai_is_relayed_and_metered():
    client, writer, *_ = build()
    r = await client.post("/v1/chat/completions", json=CHAT, headers={"x-gateway-team": "search", "x-gateway-tags": "feature=auto,env=dev"})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"]
    assert "x-gateway-request-id" in r.headers
    (e,) = writer.events
    assert (e.team, e.provider, e.model, e.model_raw) == ("search", "openai", "gpt-4o-mini", "gpt-4o-mini-2024-07-18")
    assert e.tags == {"feature": "auto", "env": "dev"}
    assert e.output_tokens == len(WORDS) and e.input_tokens > 0 and not e.streamed and not e.usage_estimated
    assert e.cost_usd > 0 and e.price_id == 1


async def test_stream_usage_is_captured_because_the_gateway_injects_include_usage():
    client, writer, *_ = build()
    r = await client.post("/v1/chat/completions", json={**CHAT, "stream": True})   # client did NOT ask for usage
    assert r.status_code == 200 and "data: [DONE]" in r.text
    (e,) = writer.events
    assert e.streamed and not e.usage_estimated and not e.client_disconnected
    assert e.output_tokens == len(WORDS) and e.ttft_ms is not None


async def test_cached_tokens_are_priced_separately():
    client, writer, *_ = build()
    await client.post("/v1/chat/completions", json=CHAT, headers={"x-mock-scenario": "cache"})
    (e,) = writer.events
    assert e.cached_tokens > 0 and e.input_tokens > 0
    expected = (Decimal(e.input_tokens) * Decimal("0.15") + Decimal(e.cached_tokens) * Decimal("0.075")
                + Decimal(e.output_tokens) * Decimal("0.60")) / 1_000_000
    assert e.cost_usd == expected.quantize(Decimal("0.00000001"))


async def test_stream_delivered_in_tiny_slices_is_still_metered_exactly():
    client, writer, *_ = build()
    r = await client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers={"x-mock-scenario": "split"})
    assert "data: [DONE]" in r.text
    (e,) = writer.events
    assert e.output_tokens == len(WORDS) and not e.usage_estimated


async def test_anthropic_stream_and_non_stream():
    client, writer, *_ = build()
    body = {"model": "claude-3-5-haiku-20241022", "max_tokens": 50, "messages": [{"role": "user", "content": "hi"}]}
    r1 = await client.post("/v1/messages", json=body)
    r2 = await client.post("/v1/messages", json={**body, "stream": True})
    assert r1.status_code == r2.status_code == 200 and "message_stop" in r2.text
    e1, e2 = writer.events
    assert not e1.streamed and e2.streamed
    for e in (e1, e2):
        assert e.model == "claude-3-5-haiku" and e.output_tokens == len(WORDS) and not e.usage_estimated


async def test_provider_errors_pass_through_unchanged_and_are_logged():
    client, writer, *_ = build()
    r = await client.post("/v1/chat/completions", json=CHAT, headers={"x-mock-scenario": "429"})
    assert r.status_code == 429 and r.headers["retry-after"] == "1"
    assert r.json()["error"]["type"] == "rate_limit_error"
    (e,) = writer.events
    assert e.status_code == 429 and e.error_type == "rate_limit_error" and e.output_tokens == 0


async def test_unknown_model_is_recorded_with_null_cost():
    client, writer, *_ = build()
    await client.post("/v1/chat/completions", json={**CHAT, "model": "some-new-model"})
    (e,) = writer.events
    assert e.model == "some-new-model"
    assert e.cost_usd is None and e.price_id is None and e.output_tokens == len(WORDS)


async def test_embeddings_are_metered():
    client, writer, *_ = build()
    r = await client.post("/v1/embeddings", json={"model": "text-embedding-3-small", "input": "hello"})
    assert r.status_code == 200
    assert writer.events[0].input_tokens > 0 and writer.events[0].endpoint == "/v1/embeddings"


async def test_invalid_body_is_rejected_and_non_llm_routes_do_not_exist():
    client, writer, *_ = build()
    assert (await client.post("/v1/chat/completions", content=b"not json")).status_code == 400
    assert (await client.get("/v1/files")).status_code == 404
    assert (await client.post("/v1/files", json={})).status_code == 404
    assert writer.events == []


async def test_upstream_unreachable_returns_502_and_is_logged():
    client, writer, proxy, _ = build()
    proxy.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused"))))
    r = await client.post("/v1/chat/completions", json=CHAT)
    assert r.status_code == 502 and r.json()["error"]["type"] == "gateway_upstream_error"
    assert writer.events[0].status_code == 502 and writer.events[0].error_type == "upstream_ConnectError"


async def test_a_broken_tap_never_breaks_the_stream():
    class BrokenTap(StreamTap):
        def on_event(self, ev): raise RuntimeError("bug in metering")

    class P(OpenAIProvider):
        def new_tap(self): return BrokenTap()

    client, writer, *_ = build(openai=P("http://mock", None))
    r = await client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    assert "data: [DONE]" in r.text                      # client still got the complete stream
    (e,) = writer.events
    assert e.usage_estimated                             # ...and we fell back to an estimate
