-- Latest known demand for a half-open UTC range [:start, :end) (API /v1/demand, dashboard).
--
-- Reads the analytics.demand_latest view. The filter is on the view's DISTINCT ON columns,
-- so PostgreSQL pushes it down into the view and only reads the requested intervals.
-- :max_rows bounds the response size.
SELECT
    interval_start,
    demand_mw,
    published_at,
    first_seen_at,
    version_count
FROM analytics.demand_latest
WHERE source = :source
  AND metric = :metric
  AND interval_start >= CAST(:start AS timestamptz)
  AND interval_start <  CAST(:end AS timestamptz)
ORDER BY interval_start
LIMIT :max_rows
