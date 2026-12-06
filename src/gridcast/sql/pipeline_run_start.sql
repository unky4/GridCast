-- Open a run-log row before a job does any work (status 'running').
-- Committed in its own short transaction, so the row is visible (and stays as evidence)
-- even if the job later crashes.
INSERT INTO ops.pipeline_runs (
    run_id, kind, invocation_key, issued_at, started_at, status, code_sha
)
VALUES (
    CAST(:run_id AS uuid), :kind, :invocation_key, :issued_at, :started_at, 'running', :code_sha
)
