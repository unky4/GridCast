-- Rolling 24-hour demand statistics (dashboard, monitoring context), two ways.
--
-- ROWS window: "the current row and the 47 rows before it". Equal to 24 h only when no
--   interval is missing; after a gap it silently reaches further back in time.
-- RANGE window: "rows whose interval_start lies within 23 h 30 min before the current one".
--   Always exactly 24 h of wall-clock time; after a gap it simply contains fewer rows.
-- The series reads 48 h before :start so that the first output rows have full windows (the
-- ROWS window may need more than 24 h of history when intervals are missing).
WITH series AS (
    SELECT interval_start, demand_mw
    FROM analytics.demand_latest
    WHERE source = :source
      AND metric = :metric
      AND interval_start >= CAST(:start AS timestamptz) - interval '48 hours'
      AND interval_start <  CAST(:end AS timestamptz)
),
windowed AS (
    SELECT
        interval_start,
        demand_mw,
        count(*) OVER last_48_rows AS rows_in_row_window,
        EXTRACT(EPOCH FROM interval_start - first_value(interval_start) OVER last_48_rows)
            / 3600 + 0.5 AS row_window_span_hours,
        round(avg(demand_mw) OVER last_48_rows, 1) AS mean_last_48_rows_mw,
        count(*) OVER last_24_hours AS rows_in_24h_window,
        round(avg(demand_mw) OVER last_24_hours, 1) AS mean_last_24h_mw
    FROM series
    WINDOW
        last_48_rows AS (ORDER BY interval_start ROWS BETWEEN 47 PRECEDING AND CURRENT ROW),
        last_24_hours AS (
            ORDER BY interval_start
            RANGE BETWEEN interval '23 hours 30 minutes' PRECEDING AND CURRENT ROW
        )
)
SELECT *
FROM windowed
WHERE interval_start >= CAST(:start AS timestamptz)
ORDER BY interval_start
