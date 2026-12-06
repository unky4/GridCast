-- Index demonstration with EXPLAIN (ANALYZE, BUFFERS). SYNTHETIC data, fully rolled back.
--
-- Run as the OWNER (ANALYZE needs table ownership) against a LOCAL database:
--   docker compose exec -T db psql -U gridcast_owner -d gridcast < sql/demo/explain_demand_latest.sql
--
-- 1. Plan on the tiny fixture table (after ANALYZE, so the planner has statistics). With
--    ~1,000 rows in a few pages either plan is fast; whatever it picks is fine.
-- 2. Insert ~3 years of half-hourly synthetic rows (52,608), ANALYZE, and plan the same
--    one-day query again: now the planner reads only the matching rows through an index.
-- 3. Compare the plans and the "Buffers: shared hit=N" lines (8 kB pages read).
-- 4. ROLLBACK: nothing is kept (the inserted rows and the new statistics are discarded).
\set ON_ERROR_STOP on
\timing off

BEGIN;

\echo '--- 1. tiny table (fixtures only) ---'
ANALYZE core.demand_versions;
SELECT count(*) AS demand_version_rows FROM core.demand_versions;
EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, SUMMARY OFF)
SELECT interval_start, demand_mw
FROM analytics.demand_latest
WHERE source = 'synthetic' AND metric = 'indo'
  AND interval_start >= '2026-04-01 00:00Z' AND interval_start < '2026-04-02 00:00Z';

\echo '--- 2. representative volume: 3 years of half-hours ---'
INSERT INTO core.demand_versions (source, metric, interval_start, demand_mw, published_at,
    first_seen_at, last_seen_at)
SELECT 'synthetic', 'plan_demo', t, 30000 + (extract(epoch FROM t)::bigint % 5000),
       t + interval '45 minutes', t + interval '50 minutes', t + interval '50 minutes'
FROM generate_series(timestamptz '2023-01-01 00:00Z', timestamptz '2025-12-31 23:30Z',
                     interval '30 minutes') AS t;
ANALYZE core.demand_versions;
SELECT count(*) AS demand_version_rows FROM core.demand_versions;

EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, SUMMARY OFF)
SELECT interval_start, demand_mw
FROM analytics.demand_latest
WHERE source = 'synthetic' AND metric = 'plan_demo'
  AND interval_start >= '2025-06-01 00:00Z' AND interval_start < '2025-06-02 00:00Z';

ROLLBACK;
