-- Diagnostic: row-offset LAG(336) versus timestamp-aligned 168 h lag, side by side.
-- Data-quality check for timestamp-aligned feature building.
--
-- LAG(demand_mw, 336) means "the value 336 ROWS earlier". That is 7 days earlier only if no
-- interval is missing. One missing row shifts every later row's lag by 30 minutes until the
-- gap leaves the 7-day window. row_lag_source_interval shows WHERE the row lag came from.
-- The series reads 336 h before :start so that LAG has 336 earlier rows to look back on.
WITH series AS (
    SELECT interval_start, demand_mw
    FROM analytics.demand_latest
    WHERE source = :source
      AND metric = :metric
      AND interval_start >= CAST(:start AS timestamptz) - interval '336 hours'
      AND interval_start <  CAST(:end AS timestamptz)
),
compared AS (
    SELECT
        s.interval_start,
        s.demand_mw,
        LAG(s.interval_start, 336) OVER w AS row_lag_source_interval,
        LAG(s.demand_mw, 336) OVER w AS row_lag_336_mw,
        aligned.demand_mw AS aligned_lag_168h_mw
    FROM series AS s
    LEFT JOIN series AS aligned
        ON aligned.interval_start = s.interval_start - interval '168 hours'
    WINDOW w AS (ORDER BY s.interval_start)
)
SELECT
    interval_start,
    row_lag_source_interval,
    row_lag_336_mw,
    aligned_lag_168h_mw,
    row_lag_source_interval IS DISTINCT FROM interval_start - interval '168 hours'
        AS row_lag_misaligned
FROM compared
WHERE interval_start >= CAST(:start AS timestamptz)
ORDER BY interval_start
