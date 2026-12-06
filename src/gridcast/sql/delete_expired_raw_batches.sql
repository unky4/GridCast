-- Retention: delete raw batches older than :cutoff. core.weather_forecasts keeps its rows
-- (fk_weather_forecasts_batch is ON DELETE SET NULL); core tables are never touched here.
DELETE FROM raw.ingestion_batches
WHERE retrieved_at < :cutoff
RETURNING batch_id
