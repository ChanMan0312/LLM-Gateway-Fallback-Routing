# LLM Gateway

A self-hosted reverse proxy that sits in front of LLM providers (OpenAI, Anthropic, and more) and records every request, so you can see **who is using which model, how much it costs, and how it performs**, across a whole organization.

Teams point their SDKs at the gateway instead of the provider. The gateway authenticates the caller, enforces budgets and rate limits, forwards the request, streams the response back, and records token usage and cost, all without breaking streaming or adding noticeable latency.

> **Status:** Under active development. This is a self-learning project, so the roadmap below shows what is built and what is planned.

---

## Table of contents

- [Why this exists](#why-this-exists)
- [Features](#features)
- [Architecture](#architecture)
- [Tech stack](#tech-stack)
- [Quick start](#quick-start)
- [Usage](#usage)
- [Configuration](#configuration)
- [Data model](#data-model)
- [Dashboard](#dashboard)
- [Project structure](#project-structure)
- [Testing without spending money](#testing-without-spending-money)
- [Design notes](#design-notes)
- [Roadmap](#roadmap)
- [Contributing](#contributing)
- [License](#license)

---

## Why this exists

LLM spend is hard to attribute. Provider dashboards show one total per API key, which tells you nothing about which team, project, or feature is responsible. This project explores how to build a central gateway that provides:

- **Visibility:** usage, cost, latency, and errors broken down by org, team, project, user, and model
- **Control:** virtual API keys, budgets, rate limits, and model allowlists
- **Safety:** real provider keys never leave the gateway

The gateway only handles **LLM endpoints** (chat completions, messages, embeddings, and similar). It is a reverse proxy for specific routes, not a general-purpose forward proxy.

## Features

### Core
- OpenAI-compatible and Anthropic-compatible routes, so existing SDKs only need a new `base_url`
- Streaming (SSE) passthrough with no buffering
- Token usage extraction, including from streamed responses
- Cost calculation from a versioned price table
- Virtual API keys mapped to users, teams, and projects
- Per-key and per-team budgets with soft alerts and hard limits
- Rate limiting
- Usage dashboard (spend over time, top consumers, model mix, latency, errors)

### Planned
- Fallbacks and retries across providers
- Model aliases (for example `smart` maps to whichever model you choose)
- Exact-match response caching
- Spend anomaly alerts (Slack or email)
- Monthly chargeback reports (CSV export)
- Opt-in prompt and response logging with retention policies
- PII detection and guardrails

## Architecture

```mermaid
flowchart LR
    Clients["Clients<br/>apps, agents, SDKs"] --> Gateway

    subgraph Gateway["LLM gateway (hot path)"]
        direction TB
        Auth["Auth + policy<br/>keys, budgets, rate limits"]
        Router["Router<br/>model mapping, fallback"]
        Meter["Meter<br/>tee stream, read usage"]
        Auth --> Router --> Meter
    end

    Gateway --> Providers

    subgraph Providers["LLM providers"]
        OpenAI["OpenAI / Azure"]
        Anthropic["Anthropic / Bedrock"]
        Gemini["Gemini / Vertex / vLLM"]
    end

    Meter -. "usage events (async)" .-> Queue["In-process queue"]
    Queue --> Writer["Batch writer"]
    Writer --> PG[("Postgres")]
    PG --> Dash["Dashboard<br/>Grafana"]
```

The design splits work into two paths:

- **Hot path (synchronous):** authenticate, check limits, route, stream the response. Kept as small as possible.
- **Cold path (asynchronous):** read usage, compute cost, write the event, update rollups. A failure here never breaks a user's request.

### Request lifecycle

```mermaid
flowchart TD
    A[Authenticate virtual key] --> B[Check budget and rate limits]
    B --> C[Route to provider]
    C --> D[Stream response to client]
    D --> E[Read token usage]
    E --> F[Compute cost from price table]
    F --> G[Enqueue usage event]
    G --> H[Batch insert into Postgres]
    H --> I[Update hourly rollups]
```

## Tech stack

| Component | Choice |
|---|---|
| Gateway | Python, FastAPI, `httpx` (async streaming) |
| Database | PostgreSQL (config, events, rollups) |
| Event pipeline | `asyncio.Queue` with a background batch writer |
| Dashboard | Grafana (or Metabase / Streamlit) |
| Local environment | Docker Compose |

Postgres is intentionally the only datastore. It is enough for a learning project and for real workloads up to many millions of requests per month. See [Design notes](#design-notes) for how this could scale.

## Quick start

### Prerequisites
- Docker and Docker Compose
- At least one provider API key (OpenAI or Anthropic), or use the [mock provider](#testing-without-spending-money)

### Run it

```bash
git clone https://github.com/<your-username>/llm-gateway.git
cd llm-gateway

cp .env.example .env
# edit .env and add your provider keys and an admin token

docker compose up --build
```

This starts:

| Service | URL |
|---|---|
| Gateway | http://localhost:8000 |
| Postgres | localhost:5432 |
| Grafana | http://localhost:3000 |

Database migrations run automatically on startup.

## Usage

### 1. Create a virtual key

```bash
curl -X POST http://localhost:8000/admin/keys \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "team": "search",
        "project": "autocomplete",
        "monthly_budget_usd": 100
      }'
```

The response contains a key such as `gw-xxxxxxxx`. It is shown once; only a hash is stored.

### 2. Point your SDK at the gateway

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="gw-xxxxxxxx",  # virtual key, not a real provider key
)

response = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Hello!"}],
)
```

Anthropic works the same way:

```python
import anthropic

client = anthropic.Anthropic(
    base_url="http://localhost:8000",
    api_key="gw-xxxxxxxx",
)
```

### 3. Add optional attribution tags

```
x-gateway-tags: feature=summarizer,env=prod
```

Tags are stored with each request and can be used to slice the dashboard.

### 4. Enforce the gateway for your whole organization

The gateway can only see traffic sent to it. To make it the only path to LLM providers, block direct egress to provider domains (for example `api.openai.com`, `api.anthropic.com`) at your firewall or network policy and allow only the gateway to reach them.

## Configuration

Configuration is done through environment variables.

| Variable | Description | Default |
|---|---|---|
| `DATABASE_URL` | Postgres connection string | `postgresql://postgres:postgres@db:5432/gateway` |
| `ADMIN_TOKEN` | Token for the admin API | required |
| `OPENAI_API_KEY` | Real OpenAI key (held by the gateway) | optional |
| `ANTHROPIC_API_KEY` | Real Anthropic key (held by the gateway) | optional |
| `BATCH_SIZE` | Events per batch insert | `100` |
| `FLUSH_INTERVAL_MS` | Max time before a partial batch is flushed | `1000` |
| `BUDGET_FAIL_OPEN` | Allow requests if the budget check fails | `true` |
| `LOG_BODIES` | Store prompt and response bodies | `false` |

## Data model

### Tables

| Table | Purpose |
|---|---|
| `teams`, `projects`, `users` | Organization hierarchy |
| `virtual_keys` | Hashed keys, owner, scopes, budget, expiry |
| `model_prices` | Versioned per-model pricing with `effective_from` |
| `llm_requests` | One row per request (partitioned by month) |
| `usage_hourly` | Pre-aggregated rollups used by dashboards and budget checks |

### Event schema (`llm_requests`)

| Group | Fields |
|---|---|
| Identity | `request_id`, `team_id`, `project_id`, `user_id`, `virtual_key_id`, `environment`, `tags` |
| Request | `provider`, `model`, `endpoint`, `streamed`, `ts`, `attempt_no`, `fallback_from` |
| Usage | `input_tokens`, `output_tokens`, `cached_tokens`, `reasoning_tokens`, `usage_estimated` |
| Cost | `cost_usd`, `price_version` |
| Performance | `latency_ms`, `ttft_ms`, `status_code`, `error_type` |
| Optional | `prompt_hash`, `body_ref` |

Raw usage and the `price_version` are stored alongside the computed cost, so historical costs can be recomputed if prices change or a bug is found.

## Dashboard

Grafana dashboards live in `dashboards/grafana/` and read from `usage_hourly`, not the raw event table.

Planned panels:

- Spend over time (by team, project, model)
- Top teams, keys, and users
- Model mix and cost per model
- Latency percentiles (p50, p95, p99) and time to first token
- Error rate by provider
- Budget burn-down per team
- Cache hit rate and estimated savings
- Input-to-output token ratio (spots prompt bloat)
- Spend anomalies

## Project structure

```
llm-gateway/
├── app/
│   ├── main.py              # FastAPI entrypoint
│   ├── config.py            # Settings from environment
│   ├── auth/                # Virtual key validation
│   ├── providers/           # Provider adapters (base, openai, anthropic)
│   ├── proxy/               # Routing and SSE streaming
│   ├── metering/            # Usage extraction, pricing, batch writer
│   ├── budgets/             # Budget and rate limit checks
│   └── db/                  # Models and queries
├── migrations/              # SQL migrations
├── mock_provider/           # Fake LLM server for testing
├── dashboards/grafana/      # Dashboard definitions
├── tests/
├── docker-compose.yml
├── .env.example
└── README.md
```

## Testing without spending money

The repo includes a small mock provider that mimics OpenAI-style responses so you can develop and test without real API calls. It supports:

- Normal and streaming responses with usage in the final chunk
- Configurable latency
- Error modes (rate limits, 500s, timeouts)
- Mid-stream disconnects, to test estimated usage

Point the gateway at it by setting the provider base URL to `http://mock-provider:9000` in `.env`.

```bash
docker compose --profile mock up
pytest
```

## Design notes

**Streaming.** Responses are teed to the client without buffering and usage is read from the final chunks. OpenAI requires `stream_options.include_usage`, so the gateway injects it. If a client disconnects mid-stream, tokens are estimated with a tokenizer and the row is flagged `usage_estimated`.

**Cost calculation.** Prices are versioned. Calculation accounts for cached input tokens, reasoning tokens, and other provider-specific billing rules.

**Budget enforcement.** Checks read from the rollup table plus a short in-memory cache. An estimated cost is reserved before the call and reconciled after the response. Whether the gateway fails open or closed when the check is unavailable is configurable.

**Retries and fallbacks.** Every attempt is logged and linked to one logical request, because failed attempts can still consume tokens.

**Privacy.** Only metadata is logged by default. Prompt and response bodies are opt-in, stored separately, and subject to retention policies.

**Scaling beyond Postgres.** If volume grows, swap the in-process queue for Kafka or NATS, move `llm_requests` to ClickHouse, and use Redis for counters and rate limits. The event schema is designed to carry over unchanged.

## Roadmap

- [ ] **Step 1:** Pass-through proxy for one provider
- [ ] **Step 2:** SSE streaming with usage extraction
- [ ] **Step 3:** Event logging and cost calculation
- [ ] **Step 4:** Virtual keys and team attribution
- [ ] **Step 5:** Budgets and rate limits
- [ ] **Step 6:** Grafana dashboards and hourly rollups
- [ ] **Step 7:** Second provider (Anthropic) and adapter abstraction
- [ ] **Step 8:** Caching, anomaly alerts, fallbacks
- [ ] **Later:** Guardrails, SSO and RBAC, chargeback reports, audit logs

## Contributing

Contributions, ideas, and issues are welcome. This is a learning project, so feedback on the design is just as useful as code.

1. Fork the repo and create a feature branch
2. Make your changes with tests where appropriate
3. Open a pull request describing the change and why
