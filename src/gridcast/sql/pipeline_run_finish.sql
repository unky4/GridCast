-- Close a run-log row exactly once: only a 'running' row is updated, so a finished run can
-- never be overwritten. The caller checks that one row was affected.
-- GREATEST keeps finished_at >= started_at even if the job host's clock is slightly ahead
-- of the database server's clock.
UPDATE ops.pipeline_runs
SET status        = :status,
    finished_at   = GREATEST(clock_timestamp(), started_at),
    rows_read     = :rows_read,
    rows_written  = :rows_written,
    rows_rejected = :rows_rejected,
    watermark     = :watermark,
    details       = CAST(:details AS jsonb),
    error_summary = :error_summary
WHERE run_id = CAST(:run_id AS uuid)
  AND status = 'running'
