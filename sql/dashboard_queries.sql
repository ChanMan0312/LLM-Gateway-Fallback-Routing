-- Starter queries for Grafana. All read the hourly rollup unless noted.

-- Spend per day by team (last 30 days)
SELECT date_trunc('day', hour) AS day, team, sum(cost_usd) AS cost_usd
FROM usage_hourly
WHERE hour >= now() - interval '30 days'
GROUP BY 1, 2 ORDER BY 1, 2;

-- Top 10 models by spend this month
SELECT model, sum(cost_usd) AS cost_usd, sum(requests) AS requests,
       sum(input_tokens + cached_tokens) AS input_tokens, sum(output_tokens) AS output_tokens
FROM usage_hourly
WHERE hour >= date_trunc('month', now())
GROUP BY model ORDER BY cost_usd DESC LIMIT 10;

-- Error rate and average latency per provider (last 24h)
SELECT provider,
       sum(errors)::float / nullif(sum(requests), 0)        AS error_rate,
       sum(latency_ms_sum)::float / nullif(sum(requests), 0) AS avg_latency_ms,
       sum(ttft_ms_sum)::float / nullif(sum(ttft_count), 0)  AS avg_ttft_ms
FROM usage_hourly WHERE hour >= now() - interval '24 hours'
GROUP BY provider;

-- Cache effectiveness: share of input tokens served from the provider cache
SELECT team,
       sum(cached_tokens)::float / nullif(sum(input_tokens + cached_tokens), 0) AS cache_hit_share
FROM usage_hourly WHERE hour >= now() - interval '7 days'
GROUP BY team ORDER BY cache_hit_share DESC NULLS LAST;

-- Data quality: models getting traffic but missing from model_prices
SELECT provider, model, sum(requests) AS requests
FROM usage_hourly WHERE hour >= now() - interval '7 days' AND unpriced_requests > 0
GROUP BY 1, 2 ORDER BY requests DESC;

-- Raw-table query (exact percentiles need raw rows; keep the window short)
SELECT model,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms) AS p50_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY ttft_ms)    AS p95_ttft_ms
FROM llm_requests
WHERE ts >= now() - interval '24 hours' AND status_code < 400
GROUP BY model;

-- Requests that were cut short by the client (wasted or partial spend)
SELECT team, count(*) AS disconnects, sum(cost_usd) AS partial_cost_usd
FROM llm_requests
WHERE ts >= now() - interval '7 days' AND client_disconnected
GROUP BY team ORDER BY disconnects DESC;
