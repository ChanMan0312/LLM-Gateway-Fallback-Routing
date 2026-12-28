-- =============================================================================
-- Steps 4 + 5: virtual keys, team attribution, budgets.  Idempotent.
-- On an existing database apply it by hand:
--   docker compose exec db psql -U gateway -d gateway -f /docker-entrypoint-initdb.d/003_keys_budgets.sql
-- =============================================================================

-- Budgets can be set at three levels; a request must fit under ALL that apply.
ALTER TABLE teams        ADD COLUMN IF NOT EXISTS monthly_budget_usd numeric(14,4);
ALTER TABLE projects     ADD COLUMN IF NOT EXISTS monthly_budget_usd numeric(14,4);
ALTER TABLE virtual_keys ADD COLUMN IF NOT EXISTS name text;

-- The event table now records the stable ids next to the denormalized names, so spend can be
-- attributed by id even if a team or project is later renamed. (Recurses into all partitions.)
ALTER TABLE llm_requests ADD COLUMN IF NOT EXISTS team_id    uuid;
ALTER TABLE llm_requests ADD COLUMN IF NOT EXISTS project_id uuid;

-- ---------------------------------------------------------------------------
-- Running spend per scope and calendar month (UTC). The gateway's writer updates this in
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

-- Let the Grafana role see budgets (only if that role exists).
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro') THEN
    GRANT SELECT ON budget_status, budget_alerts TO grafana_ro;
  END IF;
END $$;
