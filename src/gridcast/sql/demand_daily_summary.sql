-- Daily demand summary per Europe/London calendar day, local dates [:start_date, :end_date)
-- (dashboard, data-quality report).
--
-- A local day is [local midnight, next local midnight) converted to UTC, so it has 48
-- half-hours normally, 46 on the spring DST change and 50 on the autumn change.
-- expected_intervals is computed from the real day length; observed < expected = gaps.
-- LEFT JOIN + count(column) keeps days with no data (count = 0) instead of dropping them.
-- energy_gwh = sum(MW * 0.5 h) / 1000; only meaningful when the day is complete.
WITH local_days AS (
    SELECT
        d::date AS local_date,
        d AT TIME ZONE 'Europe/London' AS day_start_utc,
        (d + interval '1 day') AT TIME ZONE 'Europe/London' AS day_end_utc
    FROM generate_series(
        CAST(:start_date AS date)::timestamp,
        CAST(:end_date AS date)::timestamp - interval '1 day',
        interval '1 day'
    ) AS d
)
SELECT
    ld.local_date,
    (EXTRACT(EPOCH FROM ld.day_end_utc - ld.day_start_utc) / 1800)::integer
        AS expected_intervals,
    count(dl.interval_start) AS observed_intervals,
    round(avg(dl.demand_mw), 1) AS mean_mw,
    min(dl.demand_mw) AS min_mw,
    max(dl.demand_mw) AS max_mw,
    round(sum(dl.demand_mw) * 0.5 / 1000, 2) AS energy_gwh
FROM local_days AS ld
LEFT JOIN analytics.demand_latest AS dl
    ON dl.source = :source
   AND dl.metric = :metric
   AND dl.interval_start >= ld.day_start_utc
   AND dl.interval_start <  ld.day_end_utc
GROUP BY ld.local_date, ld.day_start_utc, ld.day_end_utc
ORDER BY ld.local_date
