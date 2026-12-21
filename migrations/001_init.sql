-- =============================================================================
-- LLM Gateway - initial schema (PostgreSQL 14+)
--
--   config tables : teams, projects, virtual_keys, model_prices
--   event table   : llm_requests   (range-partitioned by month on ts)
--   rollup table  : usage_hourly   (what dashboards and budget checks read)
--
-- Run automatically by docker-compose (mounted into /docker-entrypoint-initdb.d),
-- or manually:  psql "$DATABASE_URL" -f migrations/001_init.sql
-- =============================================================================


CREATE TABLE IF NOT EXISTS teams (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL UNIQUE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS projects (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name        text NOT NULL,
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
    monthly_budget_usd  numeric(14,4),                -- NULL = unlimited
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
    ('anthropic', 'claude-3-5-sonnet',      3.00, 15.00, 0.30,  3.75, '2024-01-01', 'EXAMPLE - verify')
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

-- Create the first partitions right away.
SELECT ensure_llm_requests_partitions(3);


-- Create read only user for grafana
CREATE ROLE grafana_ro LOGIN PASSWORD 'grafana_ro';
GRANT CONNECT ON DATABASE gateway TO grafana_ro;
GRANT USAGE ON SCHEMA public TO grafana_ro;
-- virtual_keys is deliberately left out (it holds key hashes)
GRANT SELECT ON llm_requests, usage_hourly, model_prices, teams, projects TO grafana_ro;