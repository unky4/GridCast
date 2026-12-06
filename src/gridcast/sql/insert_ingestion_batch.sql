-- Record one received source response (provenance and audit, not the system of record).
-- payload_sample is a bounded excerpt; checksum_sha256 covers the full response body.
INSERT INTO raw.ingestion_batches (
    run_id, source, endpoint, request_params, fetch_start, fetch_end, retrieved_at,
    http_status, record_count, checksum_sha256, response_metadata, payload_sample,
    sample_truncated, load_status, rows_accepted, rows_rejected
)
VALUES (
    CAST(:run_id AS uuid), :source, :endpoint, CAST(:request_params AS jsonb), :fetch_start,
    :fetch_end, :retrieved_at, :http_status, :record_count, :checksum_sha256,
    CAST(:response_metadata AS jsonb), CAST(:payload_sample AS jsonb), :sample_truncated,
    :load_status, :rows_accepted, :rows_rejected
)
RETURNING batch_id
