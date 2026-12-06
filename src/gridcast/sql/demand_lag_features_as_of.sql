-- Point-in-time weekly-lag features for forecast targets in [:start, :end) as known at :as_of.
-- Used by live forecasting and by simulated historical issuances.
--
-- 1. known_versions: only versions AVAILABLE at :as_of - ingested by then (first_seen_at)
--    and, when the source states a publication time, published by then. Later revisions
--    are invisible, exactly as they were to a forecaster at :as_of.
-- 2. ROW_NUMBER() picks the latest of those versions per interval with the same
--    deterministic revision order as analytics.demand_latest.
-- 3. targets: generate_series lists every half-hour target, so a missing lag shows as NULL
--    instead of the target disappearing.
-- 4. Lags are joined on EXACT timestamps (target - 168 h, target - 336 h). LAG(x, 336) over
--    rows would be wrong: after a missing interval it returns a value from the wrong time.
--    '168 hours' is exact elapsed time; '7 days' would follow calendar/DST rules.
WITH known_versions AS (
    SELECT
        v.interval_start,
        v.demand_mw,
        ROW_NUMBER() OVER (
            PARTITION BY v.interval_start
            ORDER BY v.published_at DESC NULLS LAST, v.first_seen_at DESC,
                     v.demand_version_id DESC
        ) AS revision_rank
    FROM core.demand_versions AS v
    WHERE v.source = :source
      AND v.metric = :metric
      AND v.first_seen_at <= CAST(:as_of AS timestamptz)
      AND (v.published_at IS NULL OR v.published_at <= CAST(:as_of AS timestamptz))
      AND v.interval_start >= CAST(:start AS timestamptz) - interval '336 hours'
      AND v.interval_start <  CAST(:end AS timestamptz)
),
known AS (
    SELECT interval_start, demand_mw
    FROM known_versions
    WHERE revision_rank = 1
),
targets AS (
    SELECT generate_series(
        CAST(:start AS timestamptz),
        CAST(:end AS timestamptz) - interval '30 minutes',
        interval '30 minutes'
    ) AS target_start
)
SELECT
    t.target_start,
    (t.target_start AT TIME ZONE 'Europe/London')::date AS local_date,
    (EXTRACT(HOUR FROM t.target_start AT TIME ZONE 'Europe/London') * 2
        + EXTRACT(MINUTE FROM t.target_start AT TIME ZONE 'Europe/London') / 30
    )::smallint AS local_half_hour,
    EXTRACT(ISODOW FROM t.target_start AT TIME ZONE 'Europe/London')::smallint AS local_iso_dow,
    EXTRACT(ISODOW FROM t.target_start AT TIME ZONE 'Europe/London') IN (6, 7) AS is_weekend,
    lag7.demand_mw AS demand_lag_168h_mw,
    lag14.demand_mw AS demand_lag_336h_mw,
    lag7.demand_mw IS NOT NULL AS has_lag_168h,
    lag14.demand_mw IS NOT NULL AS has_lag_336h
FROM targets AS t
LEFT JOIN known AS lag7 ON lag7.interval_start = t.target_start - interval '168 hours'
LEFT JOIN known AS lag14 ON lag14.interval_start = t.target_start - interval '336 hours'
ORDER BY t.target_start
