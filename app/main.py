from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from .config import Settings
from .db import create_pool
from .maintenance import maintenance_loop
from .pricing import PriceBook
from .providers.anthropic import AnthropicProvider
from .providers.openai import OpenAIProvider
from .proxy import GatewayProxy
from .routes import router
from .writer import EventWriter


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = Settings.from_env()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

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
    }
    app.state.proxy = GatewayProxy(providers=providers, http=http, writer=writer, pricebook=pricebook,
                                   max_request_bytes=s.max_request_bytes)
    app.state.writer = writer
    maintenance = asyncio.create_task(maintenance_loop(pool, pricebook, s), name="maintenance")

    yield

    maintenance.cancel()
    await http.aclose()
    await writer.stop()          # drain queued events BEFORE closing the pool
    await pool.close()


app = FastAPI(title="LLM Gateway", lifespan=lifespan)
app.include_router(router)


@app.get("/healthz")
async def healthz():
    w: EventWriter = app.state.writer
    return {"status": "ok", "queue_size": w.queue_size, "written": w.written, "spilled": w.spilled}
