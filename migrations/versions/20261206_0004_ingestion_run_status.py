"""Ingestion bookkeeping: partial run status, rejected-row counts and per-batch load status.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-06

Incremental ETL needs to record outcomes the initial schema could not express:

- ``ops.pipeline_runs.status = 'partial'``: e.g. demand loaded but one weather location
  failed. "Succeeded" would hide the failure and "failed" would hide the usable demand.
- ``ops.pipeline_runs.rows_rejected`` and a bounded ``details`` JSON object: per-source
  status, rejection counts by reason, chunk outcomes. Never raw data (size CHECK).
- ``raw.ingestion_batches.load_status`` / ``rows_accepted`` / ``rows_rejected``: whether a
  received response was loaded, was empty, or was rejected as a whole (schema mismatch).

All changes are additive. Replacing a CHECK constraint needs DROP CONSTRAINT + ADD
CONSTRAINT; no data or column is dropped by the upgrade. The existing table-level grants
cover the new columns (privileges are per table, not per column).
"""

from collections.abc import Sequence

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # --- ops.pipeline_runs ---------------------------------------------------------------
    "ALTER TABLE ops.pipeline_runs DROP CONSTRAINT ck_pipeline_runs_status",
    """
    ALTER TABLE ops.pipeline_runs ADD CONSTRAINT ck_pipeline_runs_status
        CHECK (status IN ('running', 'succeeded', 'partial', 'failed'))
    """,
    """
    ALTER TABLE ops.pipeline_runs
        ADD COLUMN rows_rejected integer NOT NULL DEFAULT 0,
        ADD COLUMN details jsonb NOT NULL DEFAULT '{}'::jsonb,
        ADD CONSTRAINT ck_pipeline_runs_rows_rejected CHECK (rows_rejected >= 0),
        ADD CONSTRAINT ck_pipeline_runs_details_object CHECK (jsonb_typeof(details) = 'object'),
        ADD CONSTRAINT ck_pipeline_runs_details_size CHECK (octet_length(details::text) <= 65536)
    """,
    """
    COMMENT ON COLUMN ops.pipeline_runs.status IS
        'running | succeeded | partial (some sources/chunks failed, others loaded) | failed'
    """,
    """
    COMMENT ON COLUMN ops.pipeline_runs.details IS
        'Bounded JSON summary: per-source status, rejection counts by reason, chunk outcomes'
    """,
    # --- raw.ingestion_batches -----------------------------------------------------------
    """
    ALTER TABLE raw.ingestion_batches
        ADD COLUMN load_status text NOT NULL DEFAULT 'loaded',
        ADD COLUMN rows_accepted integer NOT NULL DEFAULT 0,
        ADD COLUMN rows_rejected integer NOT NULL DEFAULT 0,
        ADD CONSTRAINT ck_ingestion_batches_load_status
            CHECK (load_status IN ('loaded', 'empty', 'rejected')),
        ADD CONSTRAINT ck_ingestion_batches_row_counts
            CHECK (rows_accepted >= 0 AND rows_rejected >= 0
                   AND rows_accepted + rows_rejected <= record_count)
    """,
    """
    COMMENT ON COLUMN raw.ingestion_batches.load_status IS
        'loaded: valid rows written to core | empty: no records | rejected: whole response '
        'failed schema/semantic validation, nothing written to core'
    """,
]

DOWNGRADE = [
    """
    ALTER TABLE raw.ingestion_batches
        DROP CONSTRAINT ck_ingestion_batches_row_counts,
        DROP CONSTRAINT ck_ingestion_batches_load_status,
        DROP COLUMN rows_rejected,
        DROP COLUMN rows_accepted,
        DROP COLUMN load_status
    """,
    """
    ALTER TABLE ops.pipeline_runs
        DROP CONSTRAINT ck_pipeline_runs_details_size,
        DROP CONSTRAINT ck_pipeline_runs_details_object,
        DROP CONSTRAINT ck_pipeline_runs_rows_rejected,
        DROP COLUMN details,
        DROP COLUMN rows_rejected
    """,
    # Fails (deliberately) if any run is recorded as 'partial': nothing is rewritten silently.
    "ALTER TABLE ops.pipeline_runs DROP CONSTRAINT ck_pipeline_runs_status",
    """
    ALTER TABLE ops.pipeline_runs ADD CONSTRAINT ck_pipeline_runs_status
        CHECK (status IN ('running', 'succeeded', 'failed'))
    """,
    "COMMENT ON COLUMN ops.pipeline_runs.status IS NULL",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    assert_downgrade_allowed()
    for statement in DOWNGRADE:
        op.execute(statement)
