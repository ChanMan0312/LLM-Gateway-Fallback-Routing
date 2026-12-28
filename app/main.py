from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from . import admin
from .auth import KeyStore
from .config import Settings
from .db import create_pool
from .limits import BudgetAlertSink, BudgetTracker, RateLimiter, pg_loader
from .maintenance import budget_loop, maintenance_loop
from .pricing import PriceBook
from .providers.anthropic import AnthropicProvider
from .providers.openai import OpenAIProvider
from .providers.gemini import GeminiProvider
from .proxy import GatewayProxy
from .routes import router
from .writer import EventWriter

log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = Settings.from_env()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if s.auth_mode not in {"required", "off"}:
        raise RuntimeError("AUTH_MODE must be 'required' or 'off'")

    pool = await create_pool(s.database_url)
    await pool.execute("SELECT ensure_llm_requests_partitions($1)", s.partition_months_ahead)
    pricebook = PriceBook()
    await pricebook.refresh(pool)

    writer = EventWriter(pool, queue_size=s.queue_size, batch_size=s.batch_size,
                         flush_interval_s=s.flush_interval_s, spill_path=s.spill_path)
    writer.start()

    # One shared client = one connection pool to the providers (keep-alive, no per-request TLS handshake).
    http = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=s.connect_timeout_s, read=s.read_timeout_s, write=30.0, pool=10.0),
        limits=httpx.Limits(max_connections=1000, max_keepalive_connections=200),
        follow_redirects=False,
    )
    providers = {
        "openai": OpenAIProvider(s.openai_base_url, s.openai_api_key, inject_stream_usage=s.inject_stream_usage),
        "anthropic": AnthropicProvider(s.anthropic_base_url, s.anthropic_api_key),
        "gemini": GeminiProvider(s.gemini_base_url, s.gemini_api_key),
    }

    keystore = KeyStore(pool, ttl_s=s.key_cache_ttl_s)
    rate_limiter = RateLimiter()
    budgets = BudgetTracker(pg_loader(pool), alert=BudgetAlertSink(pool, http, s.alert_webhook_url),
                            fail_open=s.budget_fail_open)

    if s.auth_mode == "required":
        if not s.admin_token:
            log.error("AUTH_MODE=required but ADMIN_TOKEN is not set: no keys can be created through the API")
        for name, prov in providers.items():
            if not prov.api_key:
                log.warning("no %s provider key configured: requests will reach %s without credentials",
                            name, name)
    else:
        log.warning("AUTH_MODE=off: no authentication, rate limits or budgets; team comes from x-gateway-team")

    app.state.settings = s
    app.state.pool = pool
    app.state.keystore = keystore
    app.state.pricebook = pricebook
    app.state.writer = writer
    app.state.proxy = GatewayProxy(
        providers=providers, http=http, writer=writer, pricebook=pricebook, max_request_bytes=s.max_request_bytes,
        keystore=keystore if s.auth_mode == "required" else None, key_prefix=s.key_prefix,
        rate_limiter=rate_limiter, default_rate_limit_rpm=s.default_rate_limit_rpm,
        budgets=budgets, unpriced_policy=s.unpriced_model_policy, blocked_log_interval_s=s.blocked_log_interval_s)

    tasks = [asyncio.create_task(maintenance_loop(pool, pricebook, s), name="maintenance"),
             asyncio.create_task(budget_loop(budgets, rate_limiter, s), name="budgets")]

    yield

    for t in tasks:
        t.cancel()
    await http.aclose()
    await writer.stop()          # drain queued events BEFORE closing the pool
    await pool.close()


app = FastAPI(title="LLM Gateway", lifespan=lifespan)
app.include_router(router)       # LLM endpoints (proxied)
app.include_router(admin.router)  # gateway's own management API


@app.get("/healthz")
async def healthz():
    w: EventWriter = app.state.writer
    return {"status": "ok", "auth_mode": app.state.settings.auth_mode,
            "queue_size": w.queue_size, "written": w.written, "spilled": w.spilled}
