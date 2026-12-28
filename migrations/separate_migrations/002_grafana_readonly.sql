-- Read-only role for Grafana. Idempotent: safe to run on a new or an existing database.
-- (Init scripts only run on an EMPTY data volume. On an existing DB apply it by hand:
--  docker compose exec db psql -U gateway -d gateway -f /docker-entrypoint-initdb.d/002_grafana_readonly.sql)
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana_ro') THEN
    CREATE ROLE grafana_ro LOGIN PASSWORD 'grafana_ro';
  ELSE
    ALTER ROLE grafana_ro WITH LOGIN PASSWORD 'grafana_ro';
  END IF;
END $$;

GRANT CONNECT ON DATABASE gateway TO grafana_ro;
GRANT USAGE ON SCHEMA public TO grafana_ro;
-- virtual_keys is deliberately NOT granted (it holds key hashes).
-- Granting on the partitioned parent covers every current and future monthly partition.
GRANT SELECT ON llm_requests, usage_hourly, model_prices, teams, projects TO grafana_ro;
