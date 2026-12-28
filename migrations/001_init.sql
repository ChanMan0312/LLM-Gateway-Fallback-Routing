-- =============================================================================
-- LLM Gateway: complete schema for a FRESH database (PostgreSQL 14+).
--
--   docker compose down -v && docker compose up --build
--       docker-compose mounts migrations/ into /docker-entrypoint-initdb.d and Postgres runs this
--       file once, when the data volume is empty.
--   By hand, on an empty database:   psql "$DATABASE_URL" -f migrations/001_init.sql
--
--   This file does NOT upgrade an existing database. To pick up schema changes, recreate it.
--
--   config tables  : teams, projects, virtual_keys, model_prices
--   event table    : llm_requests    (range-partitioned by month on ts)
--   rollups        : usage_hourly    (dashboards)  and  budget_usage  (budget enforcement)
--   budgets        : budget_usage, budget_alerts, budget_status (view), rebuild_budget_usage()
--   audit          : admin_audit     (who changed teams, budgets, keys and prices)
--   access         : grafana_ro      (read-only role for Grafana)
-- =============================================================================

-- ---------------------------------------------------------------------------
-- Organization + keys. Team and project come from the key; budgets can be set at three
-- levels (key, project, team) and a request must fit under all that apply.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS teams (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL UNIQUE,
    monthly_budget_usd numeric(14,4),             -- NULL = unlimited, 0 = block all spend
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS projects (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name        text NOT NULL,
    monthly_budget_usd numeric(14,4),             -- NULL = unlimited, 0 = block all spend
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS virtual_keys (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    key_hash            text NOT NULL UNIQUE,         -- sha256 of the key; never store the raw key
    key_prefix          text NOT NULL,                -- first chars, for display ("gw-ab12...")
    team_id             uuid REFERENCES teams(id),
    project_id          uuid REFERENCES projects(id),
    owner_label         text,
    name                text,                         -- human label, e.g. 'autocomplete-prod'
    monthly_budget_usd  numeric(14,4),                -- NULL = unlimited, 0 = block all spend
    rate_limit_rpm      integer,                      -- NULL = unlimited
    allowed_models      text[],                       -- NULL = all
    expires_at          timestamptz,
    revoked_at          timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Versioned price table. Prices are per 1M tokens, in USD.
-- A row is valid from effective_from until a newer row for the same
-- (provider, model) takes over, so history is never overwritten.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_prices (
    id                      bigserial PRIMARY KEY,
    provider                text NOT NULL,
    model                   text NOT NULL,            -- canonical name, e.g. 'gpt-4o-mini'
    input_per_mtok          numeric(12,6) NOT NULL,
    output_per_mtok         numeric(12,6) NOT NULL,
    cached_input_per_mtok   numeric(12,6),            -- cache reads; NULL -> falls back to input price
    cache_write_per_mtok    numeric(12,6),            -- cache writes; NULL -> falls back to input price
    effective_from          timestamptz NOT NULL DEFAULT now(),
    notes                   text,
    UNIQUE (provider, model, effective_from)
);

-- EXAMPLE SEED DATA ONLY. Provider prices change: verify every number against the
-- provider's pricing page before you trust any cost figure.
INSERT INTO model_prices
    (provider, model, input_per_mtok, output_per_mtok, cached_input_per_mtok, cache_write_per_mtok, effective_from, notes)
VALUES
    ('openai',    'gpt-4o-mini',            0.15,  0.60, 0.075, NULL, '2024-01-01', 'EXAMPLE - verify'),
    ('openai',    'gpt-4o',                 2.50, 10.00, 1.25,  NULL, '2024-01-01', 'EXAMPLE - verify'),
    ('openai',    'text-embedding-3-small', 0.02,  0.00, NULL,  NULL, '2024-01-01', 'EXAMPLE - verify'),
    ('anthropic', 'claude-3-5-haiku',       0.80,  4.00, 0.08,  1.00, '2024-01-01', 'EXAMPLE - verify'),
    ('anthropic', 'claude-3-5-sonnet',      3.00, 15.00, 0.30,  3.75, '2024-01-01', 'EXAMPLE - verify'),
    -- Gemini: text/image/video input rate. Cached tokens are billed at the input price until you set a cached price.
    ('gemini',    'gemini-3.1-flash-lite',  0.25,  1.50, NULL,  NULL, '2024-01-01', 'EXAMPLE - verify'),
    ('gemini',    'gemini-3-flash-preview', 0.50,  3.00, NULL,  NULL, '2024-01-01', 'EXAMPLE - verify')
ON CONFLICT DO NOTHING;

-- ---------------------------------------------------------------------------
-- Event table: one row per upstream attempt. Partitioned by month on ts.
--
-- * The primary key of a partitioned table must include the partition key,
--   hence (event_id, ts).
-- * Analytics columns are denormalized on purpose (team/project as text) so
--   dashboards never need joins and rows stay meaningful if config changes.
-- * Token columns are NORMALIZED across providers:
--     input_tokens        billable input that was NOT served from cache
--     cached_tokens       input tokens read from the provider's prompt cache
--     cache_write_tokens  input tokens written to the cache (Anthropic)
--     output_tokens       all output, including reasoning/thinking tokens
--     reasoning_tokens    informational subset of output_tokens
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS llm_requests (
    event_id            uuid        NOT NULL,
    ts                  timestamptz NOT NULL,
    request_id          uuid        NOT NULL,           -- logical request (shared by retries/fallbacks)
    attempt_no          smallint    NOT NULL DEFAULT 1,

    -- who
    team                text        NOT NULL DEFAULT 'unassigned',
    project             text        NOT NULL DEFAULT 'unassigned',
    end_user            text,
    environment         text,
    tags                jsonb       NOT NULL DEFAULT '{}'::jsonb,
    virtual_key_id      uuid,
    team_id             uuid,                         -- stable ids next to the names above,
    project_id          uuid,                         -- so spend survives a rename

    -- what
    provider            text        NOT NULL,
    endpoint            text        NOT NULL,
    model               text        NOT NULL,           -- canonical (price-book) name, used for grouping
    model_raw           text,                           -- exact model string the provider reported
    streamed            boolean     NOT NULL DEFAULT false,

    -- outcome
    status_code         smallint    NOT NULL,
    error_type          text,
    client_disconnected boolean     NOT NULL DEFAULT false,

    -- usage + cost
    input_tokens        integer     NOT NULL DEFAULT 0,
    output_tokens       integer     NOT NULL DEFAULT 0,
    cached_tokens       integer     NOT NULL DEFAULT 0,
    cache_write_tokens  integer     NOT NULL DEFAULT 0,
    reasoning_tokens    integer     NOT NULL DEFAULT 0,
    usage_estimated     boolean     NOT NULL DEFAULT false,
    cost_usd            numeric(14,8),                  -- NULL = model not in price table
    price_id            bigint,                         -- which model_prices row was applied

    -- performance
    latency_ms          integer     NOT NULL,
    ttft_ms             integer,                        -- time to first token/byte (streams only)

    PRIMARY KEY (event_id, ts)
) PARTITION BY RANGE (ts);

-- Safety net so an insert never fails because a monthly partition is missing.
CREATE TABLE IF NOT EXISTS llm_requests_default PARTITION OF llm_requests DEFAULT;

-- Indexes on the parent are created on every partition (current and future).
-- BRIN: tiny, and ideal because rows arrive in roughly ts order.
CREATE INDEX IF NOT EXISTS llm_requests_ts_brin        ON llm_requests USING brin (ts);
CREATE INDEX IF NOT EXISTS llm_requests_team_ts_idx    ON llm_requests (team, ts DESC);
CREATE INDEX IF NOT EXISTS llm_requests_project_ts_idx ON llm_requests (project, ts DESC);
CREATE INDEX IF NOT EXISTS llm_requests_model_ts_idx   ON llm_requests (model, ts DESC);
CREATE INDEX IF NOT EXISTS llm_requests_key_ts_idx     ON llm_requests (virtual_key_id, ts DESC) WHERE virtual_key_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS llm_requests_request_idx    ON llm_requests (request_id);
CREATE INDEX IF NOT EXISTS llm_requests_errors_idx     ON llm_requests (ts DESC) WHERE status_code >= 400;
-- Only add this if you actually filter on tags (it costs write throughput):
-- CREATE INDEX llm_requests_tags_gin ON llm_requests USING gin (tags jsonb_path_ops);

-- ---------------------------------------------------------------------------
-- Partition management
-- ---------------------------------------------------------------------------

-- Creates monthly partitions from last month through `months_ahead` months from now.
-- Idempotent. The app calls this at startup and hourly.
CREATE OR REPLACE FUNCTION ensure_llm_requests_partitions(months_ahead integer DEFAULT 2)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    i        integer;
    v_start  timestamptz;
    v_end    timestamptz;
    v_name   text;
    v_made   integer := 0;
BEGIN
    FOR i IN -1..months_ahead LOOP
        v_start := (date_trunc('month', now() AT TIME ZONE 'UTC') + make_interval(months => i))     AT TIME ZONE 'UTC';
        v_end   := (date_trunc('month', now() AT TIME ZONE 'UTC') + make_interval(months => i + 1)) AT TIME ZONE 'UTC';
        v_name  := 'llm_requests_' || to_char(v_start AT TIME ZONE 'UTC', 'YYYY_MM');
        IF to_regclass(v_name) IS NULL THEN
            EXECUTE format('CREATE TABLE %I PARTITION OF llm_requests FOR VALUES FROM (%L) TO (%L)',
                           v_name, v_start, v_end);
            v_made := v_made + 1;
        END IF;
    END LOOP;
    RETURN v_made;
END $$;

-- Retention: drops whole monthly partitions older than `keep_months`.
-- Instant, and creates no dead tuples (unlike DELETE).
CREATE OR REPLACE FUNCTION drop_old_llm_requests_partitions(keep_months integer)
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    r        record;
    v_month  date;
    v_cutoff date := (date_trunc('month', now() AT TIME ZONE 'UTC') - make_interval(months => keep_months))::date;
    v_drop   integer := 0;
BEGIN
    FOR r IN
        SELECT c.relname
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'llm_requests'::regclass
          AND c.relname ~ '^llm_requests_[0-9]{4}_[0-9]{2}$'
    LOOP
        v_month := to_date(substring(r.relname FROM '[0-9]{4}_[0-9]{2}$'), 'YYYY_MM');
        IF v_month < v_cutoff THEN
            EXECUTE format('DROP TABLE %I', r.relname);
            v_drop := v_drop + 1;
        END IF;
    END LOOP;
    RETURN v_drop;
END $$;

-- ---------------------------------------------------------------------------
-- Hourly rollup. Dashboards and budget checks read this, not the raw table.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS usage_hourly (
    hour                timestamptz NOT NULL,
    team                text        NOT NULL,
    project             text        NOT NULL,
    provider            text        NOT NULL,
    model               text        NOT NULL,
    requests            bigint      NOT NULL DEFAULT 0,
    errors              bigint      NOT NULL DEFAULT 0,
    unpriced_requests   bigint      NOT NULL DEFAULT 0,   -- data-quality signal: model missing from model_prices
    estimated_requests  bigint      NOT NULL DEFAULT 0,   -- rows whose token counts are estimates
    input_tokens        bigint      NOT NULL DEFAULT 0,
    output_tokens       bigint      NOT NULL DEFAULT 0,
    cached_tokens       bigint      NOT NULL DEFAULT 0,
    cache_write_tokens  bigint      NOT NULL DEFAULT 0,
    cost_usd            numeric(16,8) NOT NULL DEFAULT 0,
    latency_ms_sum      bigint      NOT NULL DEFAULT 0,
    ttft_ms_sum         bigint      NOT NULL DEFAULT 0,
    ttft_count          bigint      NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, team, project, provider, model)
);
CREATE INDEX IF NOT EXISTS usage_hourly_team_hour_idx ON usage_hourly (team, hour DESC);

-- Recomputes every hour touching the last `p_since` window from raw events.
-- Idempotent (it SETs, not adds), so it is safe to run as often as you like.
CREATE OR REPLACE FUNCTION refresh_usage_hourly(p_since interval DEFAULT interval '3 hours')
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
    v_rows bigint;
BEGIN
    INSERT INTO usage_hourly AS u (
        hour, team, project, provider, model,
        requests, errors, unpriced_requests, estimated_requests,
        input_tokens, output_tokens, cached_tokens, cache_write_tokens,
        cost_usd, latency_ms_sum, ttft_ms_sum, ttft_count)
    SELECT
        date_trunc('hour', ts), team, project, provider, model,
        count(*),
        count(*) FILTER (WHERE status_code >= 400 OR error_type IS NOT NULL),
        count(*) FILTER (WHERE cost_usd IS NULL),
        count(*) FILTER (WHERE usage_estimated),
        sum(input_tokens), sum(output_tokens), sum(cached_tokens), sum(cache_write_tokens),
        coalesce(sum(cost_usd), 0),
        sum(latency_ms),
        coalesce(sum(ttft_ms), 0),
        count(ttft_ms)
    FROM llm_requests
    WHERE ts >= date_trunc('hour', now() - p_since)
    GROUP BY 1, 2, 3, 4, 5
    ON CONFLICT (hour, team, project, provider, model) DO UPDATE SET
        requests           = EXCLUDED.requests,
        errors             = EXCLUDED.errors,
        unpriced_requests  = EXCLUDED.unpriced_requests,
        estimated_requests = EXCLUDED.estimated_requests,
        input_tokens       = EXCLUDED.input_tokens,
        output_tokens      = EXCLUDED.output_tokens,
        cached_tokens      = EXCLUDED.cached_tokens,
        cache_write_tokens = EXCLUDED.cache_write_tokens,
        cost_usd           = EXCLUDED.cost_usd,
        latency_ms_sum     = EXCLUDED.latency_ms_sum,
        ttft_ms_sum        = EXCLUDED.ttft_ms_sum,
        ttft_count         = EXCLUDED.ttft_count;
    GET DIAGNOSTICS v_rows = ROW_COUNT;
    RETURN v_rows;
END $$;

-- ---------------------------------------------------------------------------
-- Budgets. Running spend per scope and calendar month (UTC). The gateway's writer updates this in
-- the SAME TRANSACTION that inserts the events, so it can never disagree with llm_requests
-- (apart from spilled events). Budget checks read this instead of scanning raw events.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS budget_usage (
    scope         text          NOT NULL CHECK (scope IN ('key', 'project', 'team')),
    scope_id      uuid          NOT NULL,
    period_start  date          NOT NULL,                  -- first day of the month, UTC
    spent_usd     numeric(16,8) NOT NULL DEFAULT 0,
    updated_at    timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, scope_id, period_start)
);

-- One row per (scope, month, threshold) so an alert fires once, even across restarts and instances.
CREATE TABLE IF NOT EXISTS budget_alerts (
    scope         text          NOT NULL,
    scope_id      uuid          NOT NULL,
    period_start  date          NOT NULL,
    threshold     numeric(4,2)  NOT NULL,                  -- 0.80 = 80% of the limit
    label         text          NOT NULL,
    spent_usd     numeric(16,8) NOT NULL,
    limit_usd     numeric(14,4) NOT NULL,
    created_at    timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, scope_id, period_start, threshold)
);

-- Current-month budget picture for every team, project and (non-revoked) key.
-- Contains no key hashes, so it is safe to expose to Grafana.
CREATE OR REPLACE VIEW budget_status AS
WITH p AS (SELECT date_trunc('month', now() AT TIME ZONE 'UTC')::date AS period_start),
rows AS (
    SELECT 'team'::text AS scope, t.id AS scope_id, t.name AS label,
           t.monthly_budget_usd AS limit_usd, coalesce(u.spent_usd, 0) AS spent_usd
    FROM teams t CROSS JOIN p
    LEFT JOIN budget_usage u ON u.scope = 'team' AND u.scope_id = t.id AND u.period_start = p.period_start
    UNION ALL
    SELECT 'project', pr.id, t.name || '/' || pr.name, pr.monthly_budget_usd, coalesce(u.spent_usd, 0)
    FROM projects pr JOIN teams t ON t.id = pr.team_id CROSS JOIN p
    LEFT JOIN budget_usage u ON u.scope = 'project' AND u.scope_id = pr.id AND u.period_start = p.period_start
    UNION ALL
    SELECT 'key', k.id, coalesce(k.name, k.key_prefix), k.monthly_budget_usd, coalesce(u.spent_usd, 0)
    FROM virtual_keys k CROSS JOIN p
    LEFT JOIN budget_usage u ON u.scope = 'key' AND u.scope_id = k.id AND u.period_start = p.period_start
    WHERE k.revoked_at IS NULL
)
SELECT scope, scope_id, label, limit_usd, spent_usd,
       CASE WHEN limit_usd > 0 THEN round(spent_usd / limit_usd, 4) END AS used_fraction
FROM rows;

-- Rebuilds one month of counters from the raw events (same rule as the live writer: only cost > 0). Use it to repair drift, e.g. after
-- replaying spilled events or recomputing costs after a price fix.
CREATE OR REPLACE FUNCTION rebuild_budget_usage(
    p_period date DEFAULT date_trunc('month', now() AT TIME ZONE 'UTC')::date)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
    v_from timestamptz := p_period::timestamp AT TIME ZONE 'UTC';
    v_to   timestamptz := (p_period + interval '1 month')::timestamp AT TIME ZONE 'UTC';
    v_rows bigint;
BEGIN
    DELETE FROM budget_usage WHERE period_start = p_period;
    INSERT INTO budget_usage (scope, scope_id, period_start, spent_usd)
    SELECT s.scope, s.id, p_period, sum(s.cost)
    FROM (
        SELECT 'key'::text AS scope, virtual_key_id AS id, cost_usd AS cost FROM llm_requests
          WHERE ts >= v_from AND ts < v_to AND virtual_key_id IS NOT NULL AND cost_usd > 0
        UNION ALL
        SELECT 'project', project_id, cost_usd FROM llm_requests
          WHERE ts >= v_from AND ts < v_to AND project_id IS NOT NULL AND cost_usd > 0
        UNION ALL
        SELECT 'team', team_id, cost_usd FROM llm_requests
          WHERE ts >= v_from AND ts < v_to AND team_id IS NOT NULL AND cost_usd > 0
    ) s
    GROUP BY s.scope, s.id;
    GET DIAGNOSTICS v_rows = ROW_COUNT;
    RETURN v_rows;
END $$;

-- ---------------------------------------------------------------------------
-- Audit trail of changes made through the admin API / gwctl.
-- The admin token is shared, so `actor` is a self-declared label (X-Admin-Actor header, set by gwctl
-- from $GWCTL_ACTOR or the OS user) and client_ip is where the call came from. Useful for "who changed
-- this and when", not proof of identity.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admin_audit (
    id         bigserial   PRIMARY KEY,
    ts         timestamptz NOT NULL DEFAULT now(),
    actor      text        NOT NULL,
    client_ip  text,
    action     text        NOT NULL,                  -- e.g. config.apply, key.create, price.set
    target     text,
    detail     jsonb       NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS admin_audit_ts_idx ON admin_audit (ts DESC);

-- ---------------------------------------------------------------------------
-- Read-only role for Grafana. Created once; an existing role is left untouched, so a
-- password you changed is never reset. The default password is for local development:
-- change it in production (ALTER ROLE grafana_ro PASSWORD '...') and in grafana/datasources.yaml.
-- virtual_keys is deliberately NOT granted (it holds key hashes). Granting on the
-- partitioned parent covers every current and future monthly partition.
-- ---------------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro') THEN
    CREATE ROLE grafana_ro LOGIN PASSWORD 'grafana_ro';
  END IF;
END $$;

DO $$
BEGIN
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO grafana_ro', current_database());
END $$;
GRANT USAGE ON SCHEMA public TO grafana_ro;
GRANT SELECT ON llm_requests, usage_hourly, model_prices, teams, projects, budget_status, budget_alerts, admin_audit TO grafana_ro;

-- Create the first partitions right away.
SELECT ensure_llm_requests_partitions(3);
