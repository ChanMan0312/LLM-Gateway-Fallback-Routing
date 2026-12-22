# LLM Gateway: starter (steps 1-3)

Pass-through proxy -> SSE streaming with usage extraction -> event logging and cost calculation.
Attribution is header-based for now (`x-gateway-team`, `x-gateway-project`, `x-gateway-user`,
`x-gateway-env`, `x-gateway-tags: k=v,k2=v2`);

Requires Python 3.11+ and PostgreSQL 14+.

## Run with Docker

    cp .env.example .env            # add provider keys, or switch to the mock provider
    docker compose --profile mock up --build

## Run locally

    pip install -r requirements-dev.txt
    psql "$DATABASE_URL" -f migrations/001_init.sql
    uvicorn mock_provider.server:app --port 9000 &
    OPENAI_BASE_URL=http://localhost:9000 ANTHROPIC_BASE_URL=http://localhost:9000 \
      uvicorn app.main:app --port 8000
    python scripts/smoke_test.py    # exercises streaming, errors, crash, disconnect
    pytest                          # unit + in-process integration tests (no DB needed)

## Use it

    from openai import OpenAI
    client = OpenAI(base_url="http://localhost:8000/v1", api_key="anything-for-now",
                    default_headers={"x-gateway-team": "search", "x-gateway-project": "autocomplete"})

Anthropic SDK: `base_url="http://localhost:8000"`. Then try the queries in `sql/dashboard_queries.sql`.

## Layout

    migrations/001_init.sql   schema: partitioned llm_requests, usage_hourly, price table, functions
    app/proxy.py              the streaming proxy (read the module docstring first)
    app/providers/            per-provider auth, body tweaks and usage extraction
    app/sse.py                incremental SSE parser
    app/pricing.py            price book + Decimal cost math
    app/writer.py             async queue -> batched COPY, disk spill, drain on shutdown
    mock_provider/            fake OpenAI/Anthropic server with failure scenarios
    tests/                    parser, provider, pricing and proxy tests

## Known limitations (deliberate, for later steps)

- No gateway auth yet: anyone who can reach the port can use your provider key.
- Spilled events (`spill/usage_events.jsonl`) are not replayed automatically.
- Retries/fallbacks (`attempt_no` is always 1), budgets, rate limits and caching are not implemented.
- Only `/v1/chat/completions`, `/v1/embeddings` and `/v1/messages`. The OpenAI Responses API,
  audio, images and batch endpoints need their own usage parsing.
