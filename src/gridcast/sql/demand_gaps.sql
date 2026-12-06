-- Missing half-hour intervals in [:start, :end), grouped into contiguous gaps
-- (ingestion coverage check and backfill planning).
--
-- generate_series lists every interval that SHOULD exist; NOT EXISTS keeps those with no
-- stored version. "Gaps and islands": consecutive missing intervals share the same value
-- of interval_start - row_number * 30 min, so GROUP BY that value merges each run.
-- Output gaps are half-open: [gap_start, gap_end).
WITH expected AS (
    SELECT generate_series(
        CAST(:start AS timestamptz),
        CAST(:end AS timestamptz) - interval '30 minutes',
        interval '30 minutes'
    ) AS interval_start
),
missing AS (
    SELECT e.interval_start
    FROM expected AS e
    WHERE NOT EXISTS (
        SELECT 1
        FROM core.demand_versions AS v
        WHERE v.source = :source
          AND v.metric = :metric
          AND v.interval_start = e.interval_start
    )
),
islands AS (
    SELECT
        interval_start,
        interval_start - ROW_NUMBER() OVER (ORDER BY interval_start) * interval '30 minutes'
            AS island_key
    FROM missing
)
SELECT
    min(interval_start) AS gap_start,
    max(interval_start) + interval '30 minutes' AS gap_end,
    count(*) AS missing_intervals
FROM islands
GROUP BY island_key
ORDER BY gap_start
