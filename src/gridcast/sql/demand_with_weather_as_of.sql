-- Demand joined to the weather forecast snapshot that was AVAILABLE at :as_of
-- (dashboard weather panel; optional weather features in later extensions).
--
-- snapshot: per (location, valid hour) the most recent forecast retrieved at or before
-- :as_of. A forecast retrieved later than :as_of is never used, even if it is "better".
-- Join on matching timestamps: weather is hourly, demand half-hourly, so only on-the-hour
-- demand intervals have a weather row (inner join; half-past intervals are omitted by design).
WITH snapshot AS (
    SELECT DISTINCT ON (w.location_code, w.valid_at)
        w.location_code,
        w.valid_at,
        w.retrieved_at,
        w.temperature_c,
        w.wind_speed_kmh,
        w.relative_humidity_pct
    FROM core.weather_forecasts AS w
    WHERE w.source = :weather_source
      AND w.retrieved_at <= CAST(:as_of AS timestamptz)
      AND w.valid_at >= CAST(:start AS timestamptz)
      AND w.valid_at <  CAST(:end AS timestamptz)
    ORDER BY w.location_code, w.valid_at, w.retrieved_at DESC
)
SELECT
    d.interval_start,
    d.demand_mw,
    s.location_code,
    s.retrieved_at AS weather_retrieved_at,
    s.temperature_c,
    s.wind_speed_kmh,
    s.relative_humidity_pct
FROM analytics.demand_latest AS d
JOIN snapshot AS s ON s.valid_at = d.interval_start
WHERE d.source = :source
  AND d.metric = :metric
  AND d.interval_start >= CAST(:start AS timestamptz)
  AND d.interval_start <  CAST(:end AS timestamptz)
ORDER BY d.interval_start, s.location_code
