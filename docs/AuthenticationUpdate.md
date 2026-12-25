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

## How a request is handled

    key -> rate limit -> read body -> model allowed? -> budget exhausted? -> reserve -> provider -> record + settle
     401       429                        403                 402                                    (always)

Everything left of "provider" happens before any provider call, so refused requests cost nothing.

| Status | `error.type` | Meaning |
| --- | --- | --- |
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

## Development

    pip install -r requirements-dev.txt
    pytest                                     # 62 tests, no database needed
    # end-to-end, with Postgres running and migrations applied:
    uvicorn mock_provider.server:app --port 9000 &
    export ADMIN_TOKEN=admin-secret OPENAI_BASE_URL=http://localhost:9000 ANTHROPIC_BASE_URL=http://localhost:9000
    uvicorn app.main:app --port 8000 &
    python scripts/smoke_limits.py             # keys, attribution, 401/402/403/429, revoke, alerts
    python scripts/smoke_test.py               # streaming, errors, crashes, disconnects

## Configuration as code with gwctl

Teams, projects, budgets and model prices can live in one file, `gateway.yaml` (start from `gateway.example.yaml`),
and change through a preview-then-apply flow instead of ad-hoc calls. This is the recommended way to administer the gateway.

    pip install -r requirements-cli.txt
    export ADMIN_TOKEN=...                           # and GATEWAY_URL if it is not http://localhost:8000
    python cli/gwctl.py export -o gateway.yaml       # start from what is live today
    python cli/gwctl.py plan   -f gateway.yaml       # preview, changes nothing
    python cli/gwctl.py apply  -f gateway.yaml       # preview, ask, then apply

A plan looks like this:

    Plan 7216133f7a3d: 2 to create, 1 to update, 4 unchanged

      + team     search               monthly_budget_usd=500
      + project  search/autocomplete  monthly_budget_usd=100
      ~ team     support              monthly_budget_usd: 200 -> unlimited   ! removes a limit

    Not in the file, left unchanged: 1 team (research); 2 prices (openai/gpt-4o, openai/gpt-4o-mini)

Rules, chosen to be hard to misuse:

- Everything listed in the file is created or updated to match it. A team or project **listed without a budget is unlimited**,
  so deleting a budget line removes the limit. The plan flags it and `apply` asks you to confirm (`--yes` skips the question).
- Anything **not** listed is left alone. Nothing is ever deleted, and the plan tells you what it ignored.
- Applying is one database transaction (all changes land or none), and takes effect immediately.
- You apply exactly the plan you approved. If someone changes the configuration between your preview and your apply,
  the apply is refused (409) and you re-run `plan`.
- Unknown field names are errors, so a typo like `monthy_budget_usd` is reported instead of silently ignored.
- A changed price becomes a new version that applies from now on; past requests keep their cost.
- Keys are secrets and stay out of the file: `gwctl keys create --team search --project autocomplete --budget 25 --rpm 60`,
  `gwctl keys update <id> --budget none`, `gwctl keys revoke <id>`.
- `gwctl plan --check` exits with status 2 when the gateway differs from the file, which is handy as a CI drift check.

Every admin change (from gwctl or the API) is written to `admin_audit`: `gwctl audit`, `GET /admin/audit`, or the
"Recent admin changes" panel in Grafana. The recorded actor is `$GWCTL_ACTOR` or your OS user. It is a self-declared
label, not proof of identity, because the admin token is shared.

Other commands: `gwctl budgets` (spend against every budget), `gwctl keys list`, `gwctl prices list|unpriced|backfill`.

## Managing things one at a time (API)

Everything `gwctl` does goes through the admin API, which you can also call directly. All of this is live: no restart and no SQL. Examples use `H='-H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json"'`.

| I want to... | Do this |
| --- | --- |
| Add a team | `curl -X PUT localhost:8000/admin/teams/search $H -d '{"monthly_budget_usd":"500"}'` (creating a team's first key also creates it) |
| Change or remove a team budget | same call with a new number, or `null` to remove the limit |
| Add a project or set its budget | `PUT /admin/projects/search/autocomplete` with `{"monthly_budget_usd":"100"}` |
| See teams, projects and spend | `GET /admin/teams` and `GET /admin/budgets` |
| Change one key's budget, rate limit or models | `PATCH /admin/keys/{id}` with `{"monthly_budget_usd":"25","rate_limit_rpm":60,"allowed_models":["gpt-4o-mini"]}` |
| Add a model | `curl -X PUT localhost:8000/admin/prices/openai/gpt-4.1-mini $H -d '{"input_per_mtok":"0.40","output_per_mtok":"1.60","cached_input_per_mtok":"0.10"}'` |
| Change a model's price | the same `PUT` with the new numbers |
| Schedule a price change | add `"effective_from":"2027-02-01T00:00:00Z"` to the `PUT` |
| See which models have no price | `GET /admin/prices/unpriced` |
| Cost requests logged before the model had a price | `POST /admin/prices/backfill?days=30` |
| See current prices, or every version | `GET /admin/prices` and `GET /admin/prices?history=true` |

How prices behave:

- Prices are **USD per 1M tokens**. Omitted `cached_input_per_mtok` / `cache_write_per_mtok` are billed at the input price.
- History is append-only. A change applies **from then on**; requests already logged keep the cost they were charged,
  and each event records which price row it used (`llm_requests.price_id`).
- Use the model's canonical name (`gpt-4o-mini`). Dated names such as `gpt-4o-mini-2024-07-18` match it automatically,
  but a new family member such as `claude-sonnet-4-5` does **not** match `claude-sonnet-4`: it needs its own row until
  then its requests have no cost (visible in `/admin/prices/unpriced` and the dashboard's "Unpriced requests").
- Changes take effect immediately on the instance that handled the call, and on others within `PRICE_REFRESH_INTERVAL_S` (5 min).
- `backfill` prices only events that have **no** cost yet, adds that cost to the budget counters, and rebuilds the hourly
  rollups for the window. It does not recompute events that were already priced, so a price you entered wrongly can be
  fixed going forward but not retroactively through the API.
- Editing `model_prices` with SQL also works (the rows in `001_init.sql` are only example seed data), but it skips validation
  and the immediate refresh.

Not supported: renaming or deleting teams and projects, and a rate limit per team (rate limits are per key, plus
`DEFAULT_RATE_LIMIT_RPM` for keys without one).

## Admin API (all under `/admin`, bearer `ADMIN_TOKEN`; disabled if the token is unset)

| Method and path | Purpose |
| --- | --- |
| `POST /admin/keys` | Create a key (creates the team/project if new). Returns the raw key once. |
| `GET /admin/keys?team=` | List keys with limits and spend this month. Never includes keys or hashes. |
| `PATCH /admin/keys/{id}` | Change `name`, `monthly_budget_usd`, `rate_limit_rpm`, `allowed_models`. `null` clears a limit. |
| `POST /admin/keys/{id}/revoke` | Revoke immediately on this instance; other instances within `KEY_CACHE_TTL_S` (30 s). |
| `PUT /admin/teams/{team}` | Set a team budget. |
| `PUT /admin/projects/{team}/{project}` | Set a project budget. |
| `GET /admin/teams` | Teams and their projects with budgets and spend this month. |
| `GET /admin/config`, `PUT /admin/config` | Export the configuration; preview (default) or apply (`?apply=true`) a desired-state file. What `gwctl plan/apply` use. |
| `GET /admin/audit` | Recent admin changes. |
| `GET /admin/budgets` | Spend against every budget this month. |
| `GET /admin/prices`, `PUT /admin/prices/{provider}/{model}` | List current (or all historical) prices; add a model or change its price. |
| `GET /admin/prices/unpriced`, `POST /admin/prices/backfill` | Models with traffic but no price; cost the requests logged before a price existed. |
| `GET /admin/alerts` | Recent budget alerts. |

Interactive docs are served at `http://localhost:8000/docs`. Click **Authorize**, paste your `ADMIN_TOKEN`
(the token only, without the word "Bearer"), click Authorize and Close, then use **Try it out** on any `/admin` call.
The page itself is public; every admin call still needs the token.

## Development & Testing

    pip install -r requirements-dev.txt
    pytest                                     # 106 tests, no database needed
    # end-to-end, with Postgres running and migrations applied:
    uvicorn mock_provider.server:app --port 9000 &
    export ADMIN_TOKEN=admin-secret OPENAI_BASE_URL=http://localhost:9000 ANTHROPIC_BASE_URL=http://localhost:9000
    uvicorn app.main:app --port 8000 &
    python scripts/smoke_limits.py             # keys, attribution, 401/402/403/429, revoke, alerts
    python scripts/smoke_admin.py              # new model -> price -> backfill -> price change, limit changes
    python scripts/smoke_gwctl.py              # the CLI end to end: plan, apply, budgets enforced, audit
    python scripts/smoke_test.py               # streaming, errors, crashes, disconnects

## Layout

    migrations/001_init.sql          the whole schema: keys, events (partitioned), rollups, prices,
                                     budget counters/alerts/view, Grafana read-only role
    app/proxy.py                     admission pipeline + streaming proxy
    app/auth.py                      virtual keys, key store with TTL cache
    app/limits.py                    rate limiter, budget tracker, alert sink
    app/admin.py                     management API (every write is audited)
    app/gwconfig.py                  desired-state schema, diff and apply logic behind gwctl
    cli/gwctl.py                     command-line tool: plan/apply/export, keys, budgets, prices, audit
    gateway.example.yaml             starting point for your configuration file
    app/writer.py                    async batch writer (events + budget counters in one transaction)
    app/providers/, sse.py, pricing.py   provider adapters, SSE parser, cost maths
    mock_provider/                   fake OpenAI/Anthropic server with failure scenarios
    grafana/                         datasource, dashboard provisioning and dashboard JSON

## Known limitations

- Rate limits and budget totals live in process memory (see above). Redis would make them exact across instances.
- Spilled events (`spill/usage_events.jsonl`) are not replayed automatically, and they skip the budget counters;
  after replaying them run `SELECT rebuild_budget_usage();`.
- Downward corrections to budget counters only take effect after a restart or the next month
  (the in-memory total never moves down, by design).
- No retries/fallbacks, caching or token-per-minute limits yet. Per-end-user budgets and SSO are not implemented.
- Admin access is one shared token. The audit trail records a self-declared actor label, not a verified identity.
- `gwctl apply` never deletes: removing a team, project or price means editing the database by hand.
