-- Number of distinct half-hour intervals with at least one stored version in [:start, :end).
-- Backfill compares it with the expected number of intervals to skip complete chunks.
SELECT count(DISTINCT interval_start) AS intervals
FROM core.demand_versions
WHERE source = :source
  AND metric = :metric
  AND interval_start >= :start
  AND interval_start < :end
