-- Incremental watermark: the latest interval_start stored for a series (NULL if none).
-- Served by the leading columns of uq_demand_versions_identity (an index-only max).
SELECT max(interval_start) AS watermark
FROM core.demand_versions
WHERE source = :source
  AND metric = :metric
