-- Raw batches older than the retention cut-off (preview for raw-cleanup; read-only).
SELECT source, count(*) AS batches, min(retrieved_at) AS oldest, max(retrieved_at) AS newest
FROM raw.ingestion_batches
WHERE retrieved_at < :cutoff
GROUP BY source
ORDER BY source
