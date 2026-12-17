"""The streaming reverse proxy.

Request flow (see README for the diagram):

    client -> handle() -> [parse, attribute, tweak body] -> upstream.send(stream=True)
                                  |
              SSE response? --yes--> _stream(): relay bytes unchanged, tee them to a StreamTap,
                                     record the event in a `finally` block
                            --no---> _buffered(): read body, parse usage, record, return

Rules that make this robust:
  1. Relay bytes untouched. The tap only observes copies; a metering bug must never corrupt or
     stall the stream (tap errors are caught and logged).
  2. Record in `finally`. A stream can end four ways: finished, upstream died, client left, or
     the server is shutting down. Exactly one event is written for each.
  3. Cleanup is shielded from cancellation. When the client disconnects, Starlette cancels the
     task; plain `await`s inside `finally` would be cancelled again. We shield the awaits.
  4. Recording never awaits. It is a put_nowait on the writer queue.
  5. Closing the upstream response on client disconnect tells the provider to stop generating.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator

import anyio
import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .events import Attribution, Usage, UsageEvent
from .pricing import PriceBook, compute_cost
from .providers.base import Provider, StreamTap

log = logging.getLogger("gateway.proxy")

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
}
# Not forwarded upstream. authorization/x-api-key are re-added by the provider adapter.
STRIP_REQUEST = HOP_BY_HOP | {"host", "content-length", "accept-encoding", "authorization", "x-api-key"}
# We hand httpx decoded bytes, so the encoding/length headers no longer describe what we send.
STRIP_RESPONSE = HOP_BY_HOP | {"content-length", "content-encoding"}


@dataclass
class RequestContext:
    request_id: uuid.UUID
    provider: str
    endpoint: str
    model_requested: str | None
    attribution: Attribution
    input_estimate: int
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    t0: float = field(default_factory=time.perf_counter)
    streamed: bool = False


async def _shielded_close(upstream: httpx.Response) -> None:
    with anyio.CancelScope(shield=True):
        await upstream.aclose()


class GatewayProxy:
    def __init__(self, *, providers: dict[str, Provider], http: httpx.AsyncClient,
                 writer, pricebook: PriceBook, max_request_bytes: int = 32 * 1024 * 1024) -> None:
        self.providers = providers
        self.http = http
        self.writer = writer
        self.pricebook = pricebook
        self.max_request_bytes = max_request_bytes

    # ------------------------------------------------------------------ entry
    async def handle(self, request: Request, provider_name: str) -> Response:
        provider = self.providers[provider_name]
        endpoint = request.url.path

        raw = await request.body()
        if len(raw) > self.max_request_bytes:
            return JSONResponse(provider.error_body("Request body too large", "request_too_large"), status_code=413)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except ValueError:
            return JSONResponse(provider.error_body("Request body must be a JSON object", "invalid_request_error"),
                                status_code=400)

        ctx = RequestContext(
            request_id=uuid.uuid4(),
            provider=provider.name,
            endpoint=endpoint,
            model_requested=body.get("model") if isinstance(body.get("model"), str) else None,
            attribution=Attribution.from_headers(request.headers),
            input_estimate=len(raw) // 4,           # ~4 bytes/token; only used if real usage never arrives
        )

        out_body = provider.prepare_body(endpoint, body)
        content = raw if out_body is body else json.dumps(out_body, separators=(",", ":")).encode()

        headers = {k: v for k, v in request.headers.items()
                   if k not in STRIP_REQUEST and not k.startswith("x-gateway-")}
        headers.update(provider.auth_headers(request.headers))
        headers["accept-encoding"] = "identity"     # keep the wire bytes readable by our tap
        headers["content-type"] = "application/json"

        url = f"{provider.base_url}{endpoint}"
        if request.url.query:
            url += f"?{request.url.query}"

        try:
            upstream = await self.http.send(
                self.http.build_request("POST", url, headers=headers, content=content), stream=True
            )
        except asyncio.CancelledError:                  # client left while we waited for the provider
            self._record(ctx, status_code=499, disconnected=True)
            raise
        except httpx.TimeoutException as exc:
            self._record(ctx, status_code=504, error_type="upstream_timeout")
            return JSONResponse(provider.error_body(f"Upstream timed out: {exc}", "gateway_timeout"), status_code=504)
        except httpx.HTTPError as exc:
            self._record(ctx, status_code=502, error_type=f"upstream_{type(exc).__name__}")
            return JSONResponse(provider.error_body(f"Upstream unreachable: {exc}", "gateway_upstream_error"),
                                status_code=502)

        out_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in STRIP_RESPONSE}
        out_headers["x-gateway-request-id"] = str(ctx.request_id)

        # Decide by what the provider actually returned, not by what the client asked for:
        # a request with stream=true that fails validation comes back as plain JSON.
        is_sse = upstream.headers.get("content-type", "").lower().startswith("text/event-stream")
        if is_sse and upstream.status_code < 400:
            ctx.streamed = True
            out_headers["cache-control"] = "no-cache"
            out_headers["x-accel-buffering"] = "no"     # stop nginx from buffering the stream
            return StreamingResponse(
                self._stream(ctx, provider, upstream),
                status_code=upstream.status_code,
                headers=out_headers,
            )
        return await self._buffered(ctx, provider, upstream, out_headers)

    # --------------------------------------------------------------- streaming
    async def _stream(self, ctx: RequestContext, provider: Provider, upstream: httpx.Response) -> AsyncIterator[bytes]:
        tap: StreamTap = provider.new_tap()
        first_chunk_at: float | None = None
        completed = False
        error_type: str | None = None
        try:
            async for chunk in upstream.aiter_bytes():
                if first_chunk_at is None:
                    first_chunk_at = time.perf_counter()
                try:
                    tap.feed(chunk)
                except Exception:                       # noqa: BLE001  metering must never break the stream
                    log.exception("stream tap failed; continuing to relay")
                yield chunk                             # StreamingResponse awaits the client socket here,
                                                        # which is natural backpressure on the upstream read
            completed = True
        except httpx.HTTPError as exc:                  # upstream died mid-stream (reset, timeout, bad framing)
            error_type = f"upstream_{type(exc).__name__}"
            raise                                       # abort the client connection: truncated != complete
        finally:
            # Reaching here with completed=False and no upstream error means the client went away
            # (CancelledError / GeneratorExit / failed send).
            await _shielded_close(upstream)
            self._record_stream(ctx, upstream.status_code, tap, first_chunk_at, completed, error_type)

    def _record_stream(self, ctx: RequestContext, status: int, tap: StreamTap, first_chunk_at: float | None,
                       completed: bool, error_type: str | None) -> None:
        disconnected = not completed and error_type is None
        usage = tap.usage
        if usage is None:
            # Never saw a usage report (cut off early, or a provider that does not send one).
            usage = Usage(input_tokens=ctx.input_estimate, output_tokens=tap.approx_output_tokens, estimated=True)
        elif not tap.done:
            # Partial usage (e.g. Anthropic message_start only): input is exact, output is a floor.
            usage.output_tokens = max(usage.output_tokens, tap.approx_output_tokens)
            usage.estimated = True
        ttft = int((first_chunk_at - ctx.t0) * 1000) if first_chunk_at else None
        self._record(ctx, status_code=status, usage=usage, model_raw=tap.model,
                     error_type=error_type or tap.error_type, ttft_ms=ttft, disconnected=disconnected)

    # ---------------------------------------------------------------- buffered
    async def _buffered(self, ctx: RequestContext, provider: Provider, upstream: httpx.Response,
                        out_headers: dict[str, str]) -> Response:
        try:
            content = await upstream.aread()
        except asyncio.CancelledError:
            self._record(ctx, status_code=499, disconnected=True)
            raise
        except httpx.HTTPError as exc:
            self._record(ctx, status_code=502, error_type=f"upstream_{type(exc).__name__}")
            return JSONResponse(provider.error_body(f"Upstream failed: {exc}", "gateway_upstream_error"), status_code=502)
        finally:
            await _shielded_close(upstream)

        usage = model = err = None
        try:
            data = json.loads(content)
        except ValueError:
            data = None
        if isinstance(data, dict):
            parsed = provider.parse_json_response(data)
            model, err = parsed.model, parsed.error_type
            usage = parsed.usage if upstream.status_code < 400 else None
        if upstream.status_code >= 400 and not err:
            err = f"http_{upstream.status_code}"

        self._record(ctx, status_code=upstream.status_code, usage=usage, model_raw=model, error_type=err)
        return Response(content=content, status_code=upstream.status_code, headers=out_headers)

    # ------------------------------------------------------------------ record
    def _record(self, ctx: RequestContext, *, status_code: int, usage: Usage | None = None,
                model_raw: str | None = None, error_type: str | None = None,
                ttft_ms: int | None = None, disconnected: bool = False) -> None:
        """Build the event and hand it to the writer. Synchronous, and never raises."""
        try:
            usage = usage or Usage()
            raw_model = model_raw or ctx.model_requested
            hit = self.pricebook.lookup(ctx.provider, raw_model)
            canonical, price = hit if hit else (raw_model or "unknown", None)
            a = ctx.attribution
            self.writer.enqueue(UsageEvent(
                event_id=uuid.uuid4(), ts=ctx.ts, request_id=ctx.request_id, attempt_no=1,
                team=a.team, project=a.project, end_user=a.end_user, environment=a.environment,
                tags=a.tags, virtual_key_id=a.virtual_key_id,
                provider=ctx.provider, endpoint=ctx.endpoint, model=canonical, model_raw=raw_model,
                streamed=ctx.streamed, status_code=status_code, error_type=error_type,
                client_disconnected=disconnected,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens, cache_write_tokens=usage.cache_write_tokens,
                reasoning_tokens=usage.reasoning_tokens, usage_estimated=usage.estimated,
                cost_usd=compute_cost(usage, price) if price else None,
                price_id=price.id if price else None,
                latency_ms=int((time.perf_counter() - ctx.t0) * 1000), ttft_ms=ttft_ms,
            ))
        except Exception:                               # noqa: BLE001
            log.exception("failed to record usage event")
