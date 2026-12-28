"""The streaming reverse proxy, with identity, rate limits and budgets in front.

Admission pipeline (cheapest checks first; every refusal happens BEFORE any provider call):

    authenticate key -> rate limit -> read body -> model allowed? -> budget exhausted? -> reserve

Then the request flow from step 3:

    upstream.send(stream=True)
        SSE response? --yes--> _stream(): relay bytes unchanged, tee them to a StreamTap,
                                          record the event in a `finally` block
                      --no---> _buffered(): read body, parse usage, record, return

Rules that keep streaming robust:
  1. Relay bytes untouched. The tap only observes copies; a metering bug must never corrupt or
     stall the stream (tap errors are caught and logged).
  2. Record in `finally`. A stream can end four ways: finished, upstream died, client left, or
     the server is shutting down. Exactly one event is written for each.
  3. Cleanup is shielded from cancellation. When the client disconnects, Starlette cancels the
     task; plain `await`s inside `finally` would be cancelled again. We shield the awaits.
  4. Recording never awaits. It is a put_nowait on the writer queue.
  5. Closing the upstream response on client disconnect tells the provider to stop generating.

Budget reservations follow the same rule as events: they are released in _record(), which every
exit path calls exactly once (a sweeper frees any that somehow never settle).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlencode
from datetime import datetime, timezone
from decimal import Decimal
from typing import AsyncIterator

import anyio
import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .auth import KeyInfo, KeyStore, extract_key
from .events import Attribution, Usage, UsageEvent
from .limits import BudgetTracker, RateLimiter, Reservation
from .pricing import PriceBook, compute_cost
from .providers.base import Provider, StreamTap

log = logging.getLogger("gateway.proxy")

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade",
}
# Not forwarded upstream. authorization/x-api-key are re-added by the provider adapter.
STRIP_REQUEST = HOP_BY_HOP | {"host", "content-length", "accept-encoding", "authorization", "x-api-key", "x-goog-api-key"}
# We hand httpx decoded bytes, so the encoding/length headers no longer describe what we send.
STRIP_RESPONSE = HOP_BY_HOP | {"content-length", "content-encoding"}
CLIENT_CREDENTIALS = ("authorization", "x-api-key", "x-goog-api-key")


@dataclass
class RequestContext:
    request_id: uuid.UUID
    provider: str
    endpoint: str
    attribution: Attribution
    model_requested: str | None = None
    input_estimate: int = 0
    identity: KeyInfo | None = None
    reservation: Reservation | None = None
    rate_headers: dict[str, str] = field(default_factory=dict)
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    t0: float = field(default_factory=time.perf_counter)
    streamed: bool = False


async def _shielded_close(upstream: httpx.Response) -> None:
    with anyio.CancelScope(shield=True):
        await upstream.aclose()


class GatewayProxy:
    def __init__(self, *, providers: dict[str, Provider], http: httpx.AsyncClient, writer, pricebook: PriceBook,
                 max_request_bytes: int = 32 * 1024 * 1024,
                 keystore: KeyStore | None = None, key_prefix: str = "gw-",
                 rate_limiter: RateLimiter | None = None, default_rate_limit_rpm: int | None = None,
                 budgets: BudgetTracker | None = None, unpriced_policy: str = "allow",
                 blocked_log_interval_s: float = 1.0) -> None:
        self.providers = providers
        self.http = http
        self.writer = writer
        self.pricebook = pricebook
        self.max_request_bytes = max_request_bytes
        self.keystore = keystore                 # None = auth off: identity comes from x-gateway-* headers
        self.key_prefix = key_prefix
        self.rate_limiter = rate_limiter
        self.default_rpm = default_rate_limit_rpm
        self.budgets = budgets
        self.unpriced_policy = unpriced_policy
        self.blocked_log_interval_s = blocked_log_interval_s
        self._blocked_last: dict[tuple, float] = {}

    # ------------------------------------------------------------------ entry
    async def handle(self, request: Request, provider_name: str) -> Response:
        provider = self.providers[provider_name]
        endpoint = request.url.path
        attribution = Attribution.from_headers(request.headers)
        identity: KeyInfo | None = None

        # 1. authenticate ---------------------------------------------------------------------
        if self.keystore is not None:
            raw_key = extract_key(request.headers, self.key_prefix, request.query_params)
            if raw_key is None:
                return self._error(provider, 401, "authentication_error",
                                   f"Missing or invalid API key. Use a gateway key starting with '{self.key_prefix}'.")
            try:
                identity = await self.keystore.lookup(raw_key)
            except Exception:                                   # noqa: BLE001
                log.exception("key lookup failed")
                return self._error(provider, 503, "gateway_unavailable", "Authentication service unavailable")
            reason = "invalid" if identity is None else identity.unusable_reason()
            if reason:
                return self._error(provider, 401, "authentication_error",
                                   "API key is invalid" if reason == "invalid" else f"API key is {reason}")
            # Identity comes from the key, never from client-supplied headers (x-gateway-user, -env and
            # -tags remain client-supplied labels).
            attribution.team, attribution.project = identity.team, identity.project
            attribution.team_id, attribution.project_id, attribution.virtual_key_id = (
                identity.team_id, identity.project_id, identity.id)

        ctx = RequestContext(request_id=uuid.uuid4(), provider=provider.name, endpoint=endpoint,
                             attribution=attribution, identity=identity)

        # 2. rate limit (before reading the body: refusing is cheapest this early) ----------------
        if identity is not None and self.rate_limiter is not None:
            rpm = identity.rate_limit_rpm or self.default_rpm
            if rpm:
                d = self.rate_limiter.hit(identity.id, rpm)
                ctx.rate_headers = {"x-ratelimit-limit-requests": str(d.limit),
                                    "x-ratelimit-remaining-requests": str(d.remaining),
                                    "x-ratelimit-reset-requests": f"{math.ceil(d.reset_after_s)}s"}
                if not d.allowed:
                    return self._reject(ctx, provider, 429, "rate_limit_error",
                                        f"Rate limit of {rpm} requests per minute exceeded for this key.",
                                        extra={**ctx.rate_headers, "retry-after": str(max(1, math.ceil(d.retry_after_s)))},
                                        reason="rate_limited")

        # 3. read + validate the body ---------------------------------------------------------------
        raw = await request.body()
        if len(raw) > self.max_request_bytes:
            return self._error(provider, 413, "request_too_large", "Request body too large")
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except ValueError:
            return self._error(provider, 400, "invalid_request_error", "Request body must be a JSON object")
        ctx.model_requested = provider.requested_model(endpoint, body)
        ctx.input_estimate = len(raw) // 4          # ~4 bytes/token; only used if real usage never arrives

        # 4. model allow-list --------------------------------------------------------------------------
        if identity is not None and identity.allowed_models is not None:
            hit = self.pricebook.lookup(provider.name, ctx.model_requested)
            if not identity.model_allowed(ctx.model_requested, hit[0] if hit else None):
                return self._reject(ctx, provider, 403, "permission_error",
                                    f"Model '{ctx.model_requested}' is not allowed for this key.", reason="model_not_allowed")

        # 5. budgets: refuse if exhausted, otherwise reserve the estimated cost ---------------------------
        if identity is not None and self.budgets is not None:
            limits = identity.budget_limits()
            if limits:
                if self.unpriced_policy == "block" and self.pricebook.lookup(provider.name, ctx.model_requested) is None:
                    return self._reject(ctx, provider, 400, "invalid_request_error",
                                        f"Model '{ctx.model_requested}' has no configured price, so its cost cannot be budgeted.",
                                        reason="model_not_priced")
                try:
                    await self.budgets.ensure_loaded(limits)
                except Exception:                               # noqa: BLE001  (only raised when fail-closed)
                    return self._error(provider, 503, "gateway_unavailable", "Budget service unavailable")
                exhausted = self.budgets.check(limits)
                if exhausted is not None:
                    return self._reject(ctx, provider, 402, "budget_exceeded",
                                        f"Monthly budget of ${exhausted.limit} for {exhausted.label} is exhausted.",
                                        reason="budget_exceeded")
                ctx.reservation = self.budgets.reserve(limits, self._estimate_cost(provider, body, ctx))

        # From here on, every exit path must reach _record() (it releases the reservation).
        try:
            return await self._forward(request, provider, ctx, body, raw)
        except BaseException:
            if ctx.reservation is not None and not ctx.reservation.settled:   # safety net for unexpected errors
                self.budgets.settle(ctx.reservation, Decimal(0))
            raise

    # --------------------------------------------------------------- forwarding
    async def _forward(self, request: Request, provider: Provider, ctx: RequestContext, body: dict, raw: bytes) -> Response:
        out_body = provider.prepare_body(ctx.endpoint, body)
        content = raw if out_body is body else json.dumps(out_body, separators=(",", ":")).encode()

        headers = {k: v for k, v in request.headers.items()
                   if k not in STRIP_REQUEST and not k.startswith("x-gateway-")}
        # With virtual keys on, the client's credential is OUR key: it must never be passed upstream.
        incoming = dict(request.headers.items())
        for name, value in provider.query_credentials(request.query_params).items():   # e.g. Gemini's ?key=
            incoming.setdefault(name, value)
        if ctx.identity is not None:
            incoming = {k: v for k, v in incoming.items() if k not in CLIENT_CREDENTIALS}
        headers.update(provider.auth_headers(incoming))
        headers["accept-encoding"] = "identity"     # keep the wire bytes readable by our tap
        headers["content-type"] = "application/json"

        url = f"{provider.base_url}{ctx.endpoint}"
        # Forward the query string (e.g. Gemini's alt=sse) but never a credential carried in it.
        params = [(k, v) for k, v in request.query_params.multi_items() if k not in provider.credential_query_params]
        if params:
            url += f"?{urlencode(params)}"

        try:
            upstream = await self.http.send(
                self.http.build_request("POST", url, headers=headers, content=content), stream=True
            )
        except asyncio.CancelledError:                  # client left while we waited for the provider
            self._record(ctx, status_code=499, disconnected=True)
            raise
        except httpx.TimeoutException as exc:
            self._record(ctx, status_code=504, error_type="upstream_timeout")
            return JSONResponse(provider.error_body(f"Upstream timed out: {exc}", "gateway_timeout"), status_code=504,
                                headers=ctx.rate_headers)
        except httpx.HTTPError as exc:
            self._record(ctx, status_code=502, error_type=f"upstream_{type(exc).__name__}")
            return JSONResponse(provider.error_body(f"Upstream unreachable: {exc}", "gateway_upstream_error"),
                                status_code=502, headers=ctx.rate_headers)

        out_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in STRIP_RESPONSE}
        out_headers["x-gateway-request-id"] = str(ctx.request_id)
        out_headers.update(ctx.rate_headers)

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

    # --------------------------------------------------------------- refusals
    def _error(self, provider: Provider, status: int, kind: str, message: str, extra: dict | None = None) -> JSONResponse:
        return JSONResponse(provider.error_body(message, kind), status_code=status, headers=extra)

    def _reject(self, ctx: RequestContext, provider: Provider, status: int, kind: str, message: str,
                *, reason: str, extra: dict | None = None) -> JSONResponse:
        """Refuse a request and log it as a zero-cost event, so blocked traffic is visible in dashboards.
        Logging is throttled per (key, reason): a client hammering a closed door cannot flood the table."""
        now = time.monotonic()
        key = (ctx.attribution.virtual_key_id, reason)
        if now - self._blocked_last.get(key, -1e9) >= self.blocked_log_interval_s:
            if len(self._blocked_last) > 10_000:
                self._blocked_last.clear()
            self._blocked_last[key] = now
            self._record(ctx, status_code=status, error_type=reason, blocked=True)
        return self._error(provider, status, kind, message, extra)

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
            return JSONResponse(provider.error_body(f"Upstream failed: {exc}", "gateway_upstream_error"),
                                status_code=502, headers=ctx.rate_headers)
        finally:
            await _shielded_close(upstream)

        usage = model = err = None
        try:
            data = json.loads(content)
        except ValueError:
            data = None
        if isinstance(data, (dict, list)):
            try:
                parsed = provider.parse_json_response(data)
            except Exception:                           # noqa: BLE001  metering must never break a response
                log.exception("could not read usage from the provider response")
            else:
                model, err = parsed.model, parsed.error_type
                usage = parsed.usage if upstream.status_code < 400 else None
        if upstream.status_code >= 400 and not err:
            err = f"http_{upstream.status_code}"

        self._record(ctx, status_code=upstream.status_code, usage=usage, model_raw=model, error_type=err)
        return Response(content=content, status_code=upstream.status_code, headers=out_headers)

    # ------------------------------------------------------------------ costs
    def _estimate_cost(self, provider: Provider, body: dict, ctx: RequestContext) -> Decimal:
        """Rough cost used only to reserve budget while a request is in flight."""
        hit = self.pricebook.lookup(provider.name, ctx.model_requested)
        if hit is None:
            return Decimal(0)
        requested = provider.requested_max_tokens(body)
        out_tokens = min(requested, 2048) if requested and requested > 0 else 512
        return compute_cost(Usage(input_tokens=ctx.input_estimate, output_tokens=out_tokens), hit[1])

    # ------------------------------------------------------------------ record
    def _record(self, ctx: RequestContext, *, status_code: int, usage: Usage | None = None,
                model_raw: str | None = None, error_type: str | None = None,
                ttft_ms: int | None = None, disconnected: bool = False, blocked: bool = False) -> None:
        """Build the event, settle the budget reservation and hand the event to the writer.
        Synchronous, and never raises."""
        cost: Decimal | None = None
        try:
            usage = usage or Usage()
            raw_model = model_raw or ctx.model_requested
            hit = self.pricebook.lookup(ctx.provider, raw_model)
            canonical, price = hit if hit else (raw_model or "unknown", None)
            if blocked:
                cost = Decimal(0)                       # refused before any provider call: nothing was spent
            elif price:
                cost = compute_cost(usage, price)
            a = ctx.attribution
            self.writer.enqueue(UsageEvent(
                event_id=uuid.uuid4(), ts=ctx.ts, request_id=ctx.request_id, attempt_no=1,
                team=a.team, project=a.project, end_user=a.end_user, environment=a.environment,
                tags=a.tags, virtual_key_id=a.virtual_key_id, team_id=a.team_id, project_id=a.project_id,
                provider=ctx.provider, endpoint=ctx.endpoint, model=canonical, model_raw=raw_model,
                streamed=ctx.streamed, status_code=status_code, error_type=error_type,
                client_disconnected=disconnected,
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens, cache_write_tokens=usage.cache_write_tokens,
                reasoning_tokens=usage.reasoning_tokens, usage_estimated=usage.estimated,
                cost_usd=cost, price_id=price.id if price else None,
                latency_ms=int((time.perf_counter() - ctx.t0) * 1000), ttft_ms=ttft_ms,
            ))
        except Exception:                               # noqa: BLE001
            log.exception("failed to record usage event")
        finally:
            if self.budgets is not None:
                self.budgets.settle(ctx.reservation, cost or Decimal(0))
