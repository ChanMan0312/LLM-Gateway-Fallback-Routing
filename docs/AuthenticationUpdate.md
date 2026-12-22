# LLM Gateway

A self-hosted reverse proxy for LLM APIs. Every request is authenticated with a **virtual key**,
attributed to a team and project, checked against **rate limits and budgets**, forwarded to the
provider (streaming included), and recorded with token usage and cost.

Requires Python 3.11+ and PostgreSQL 14+.

## Quick start (Docker)

    cp .env.example .env              # set ADMIN_TOKEN and your provider keys (or use the mock provider)
    docker compose --profile mock up --build

Create a key (the raw key is shown **once**):

    curl -s -X POST localhost:8000/admin/keys \
      -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
      -d '{"team":"search","project":"autocomplete","name":"autocomplete-prod",
           "monthly_budget_usd":"25","rate_limit_rpm":120,"allowed_models":["gpt-4o-mini","claude-*"]}'

Point any SDK at the gateway and use that key instead of a provider key:

    from openai import OpenAI
    client = OpenAI(base_url="http://localhost:8000/v1", api_key="gw-...")

    import anthropic
    client = anthropic.Anthropic(base_url="http://localhost:8000", api_key="gw-...")

### Upgrading an existing database

Postgres runs `migrations/` only on an empty data volume. On a database you already have, apply the new files once:

    docker compose exec db psql -U gateway -d gateway -f /docker-entrypoint-initdb.d/002_grafana_readonly.sql
    docker compose exec db psql -U gateway -d gateway -f /docker-entrypoint-initdb.d/003_keys_budgets.sql

Both are idempotent. **Apply 003 before starting this version**: the writer needs `budget_usage`.

## How a request is handled

    key -> rate limit -> read body -> model allowed? -> budget exhausted? -> reserve -> provider -> record + settle
     401       429                        403                 402                                    (always)

Everything left of "provider" happens before any provider call, so refused requests cost nothing.

| Status | `error.type` | Meaning |
|---|---|---|
| 401 | `authentication_error` | Missing, unknown, revoked or expired key. Real provider keys (`sk-...`) are rejected too. |
| 429 | `rate_limit_error` | Key exceeded `rate_limit_rpm`. Has `Retry-After` and `x-ratelimit-*` headers. |
| 403 | `permission_error` | Model not in the key's `allowed_models` (exact names or globs like `claude-*`). |
| 402 | `budget_exceeded` | A key, project or team budget for the month is used up. Not retryable until the month rolls over or the limit is raised. |
| 400 | `invalid_request_error` | Only with `UNPRICED_MODEL_POLICY=block`: model has no price, so it cannot be budgeted. |
| 503 | `gateway_unavailable` | Key or budget store unreachable (budgets fail open by default; key lookups cannot). |

Refusals (except 401) are logged as zero-cost events with `error_type` = `rate_limited`, `budget_exceeded`,
`model_not_allowed` or `model_not_priced`, throttled to one row per key and reason per second.

## Identity and attribution

- Team and project come **from the key**. `x-gateway-team` / `x-gateway-project` headers are ignored when auth is on.
- `x-gateway-user`, `x-gateway-env` and `x-gateway-tags: k=v,k2=v2` are client-supplied labels, stored as given.
  Treat them as convenient, not trustworthy.
- Only a SHA-256 of each key is stored. The gateway key is never forwarded upstream: the provider sees the
  gateway's own provider key.
- `AUTH_MODE=off` restores the old header-based attribution with no limits or budgets (local experiments only).

## Budgets

Set a monthly USD budget on a **key**, a **project** or a **team**. A request must fit under every budget that applies.
`0` blocks all spending; omitting it (null) means unlimited. Values have at most 4 decimal places.

    curl -X PUT localhost:8000/admin/teams/search -H "Authorization: Bearer $ADMIN_TOKEN" \
         -H "Content-Type: application/json" -d '{"monthly_budget_usd":"500"}'
    curl -X PUT localhost:8000/admin/projects/search/autocomplete ... -d '{"monthly_budget_usd":"100"}'

How enforcement works, and what it does **not** promise:

- Months are calendar months in **UTC**.
- Spend is a running counter in `budget_usage`, updated **in the same transaction** that inserts the events,
  so it cannot drift from `llm_requests`. `SELECT rebuild_budget_usage();` recomputes it from events.
- A request is refused when spend **has reached** the limit. While a request is in flight, an estimated cost
  (input size + `max_tokens`, capped) is *reserved* so concurrent bursts are counted; the reservation is replaced by
  the real cost when the request finishes.
- So a budget is a **soft cap**: it can be overshot by the real cost of requests already in flight,
  and by one request that starts just under the line.
- Unpriced models have no known cost and therefore never consume budget. Use `UNPRICED_MODEL_POLICY=block`
  if budgeted keys must not use them.
- Alerts fire once at 80% and 100% (stored in `budget_alerts`, logged, and POSTed to `ALERT_WEBHOOK_URL` if set).
- Totals are cached in memory and re-synced every 15 s, so multiple gateway instances share spend with that lag.
  After restarts the counters come from the database, so exhausted budgets stay exhausted.

## Rate limits

`rate_limit_rpm` per key (or `DEFAULT_RATE_LIMIT_RPM`): at most N requests in **any** rolling 60 seconds.
State is in process memory, so with several workers or replicas the effective limit is N times higher.
Token-per-minute limits are not implemented.

## Admin API (all under `/admin`, bearer `ADMIN_TOKEN`; disabled if the token is unset)

| Method and path | Purpose |
|---|---|
| `POST /admin/keys` | Create a key (creates the team/project if new). Returns the raw key once. |
| `GET /admin/keys?team=` | List keys with limits and spend this month. Never includes keys or hashes. |
| `PATCH /admin/keys/{id}` | Change `name`, `monthly_budget_usd`, `rate_limit_rpm`, `allowed_models`. `null` clears a limit. |
| `POST /admin/keys/{id}/revoke` | Revoke immediately on this instance; other instances within `KEY_CACHE_TTL_S` (30 s). |
| `PUT /admin/teams/{team}` | Set a team budget. |
| `PUT /admin/projects/{team}/{project}` | Set a project budget. |
| `GET /admin/budgets` | Spend against every budget this month. |
| `GET /admin/alerts` | Recent budget alerts. |

Interactive docs are served at `/docs`.

## Development

    pip install -r requirements-dev.txt
    pytest                                     # 62 tests, no database needed
    # end-to-end, with Postgres running and migrations applied:
    uvicorn mock_provider.server:app --port 9000 &
    export ADMIN_TOKEN=admin-secret OPENAI_BASE_URL=http://localhost:9000 ANTHROPIC_BASE_URL=http://localhost:9000
    uvicorn app.main:app --port 8000 &
    python scripts/smoke_limits.py             # keys, attribution, 401/402/403/429, revoke, alerts
    python scripts/smoke_test.py               # streaming, errors, crashes, disconnects

## Known limitations

- Rate limits and budget totals live in process memory (see above). Redis would make them exact across instances.
- Spilled events (`spill/usage_events.jsonl`) are not replayed automatically, and they skip the budget counters;
  after replaying them run `SELECT rebuild_budget_usage();`.
- Downward corrections to budget counters only take effect after a restart or the next month
  (the in-memory total never moves down, by design).
- No retries/fallbacks, caching or token-per-minute limits yet. Per-end-user budgets and SSO are not implemented.
- Admin access is one shared token.
