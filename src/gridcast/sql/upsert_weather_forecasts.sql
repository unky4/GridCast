-- Load a batch of hourly weather forecasts into core.weather_forecasts (ingestion).
--
-- Grain: one row per (source, location_code, valid_at, retrieved_at) = one value of one
-- forecast snapshot. A snapshot is immutable: re-loading it changes nothing (DO NOTHING),
-- and a later retrieval is a new snapshot, never an update of an older one.
--
-- Parameters
--   :rows   JSON array of objects: source, model, location_code, latitude, longitude, valid_at,
--           retrieved_at, source_run_at, temperature_c, wind_speed_kmh, relative_humidity_pct,
--           ingestion_batch_id
--   :run_id ops.pipeline_runs.run_id of the loading job
WITH incoming AS (
    SELECT DISTINCT ON (r.source, r.location_code, r.valid_at, r.retrieved_at) r.*
    FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r (
        source                text,
        model                 text,
        location_code         text,
        latitude              numeric(7,4),
        longitude             numeric(7,4),
        valid_at              timestamptz,
        retrieved_at          timestamptz,
        source_run_at         timestamptz,
        temperature_c         numeric(5,2),
        wind_speed_kmh        numeric(6,2),
        relative_humidity_pct numeric(5,2),
        ingestion_batch_id    bigint
    )
    ORDER BY r.source, r.location_code, r.valid_at, r.retrieved_at
)
INSERT INTO core.weather_forecasts (
    source, model, location_code, latitude, longitude, valid_at, retrieved_at, source_run_at,
    temperature_c, wind_speed_kmh, relative_humidity_pct, ingestion_batch_id, run_id
)
SELECT
    i.source, i.model, i.location_code, i.latitude, i.longitude, i.valid_at, i.retrieved_at,
    i.source_run_at, i.temperature_c, i.wind_speed_kmh, i.relative_humidity_pct,
    i.ingestion_batch_id, CAST(:run_id AS uuid)
FROM incoming AS i
ON CONFLICT ON CONSTRAINT uq_weather_forecasts_snapshot DO NOTHING
RETURNING weather_forecast_id
