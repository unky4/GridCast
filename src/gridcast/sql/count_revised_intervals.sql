-- How many of the just-inserted versions are REVISIONS, i.e. their interval already had
-- another stored version. :version_ids is an array of demand_version_id values.
SELECT count(*) AS revisions
FROM core.demand_versions AS v
WHERE v.demand_version_id = ANY(CAST(:version_ids AS bigint[]))
  AND EXISTS (
      SELECT 1
      FROM core.demand_versions AS other
      WHERE other.source = v.source
        AND other.metric = v.metric
        AND other.interval_start = v.interval_start
        AND other.demand_version_id <> v.demand_version_id
  )
