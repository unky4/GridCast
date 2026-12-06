"""Separate retrospective calibration reports from live forecasts and monitoring."""

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

KINDS = (
    "'backfill','ingest','train','forecast','monitor','batch','rollback',"
    "'smoke','raw_cleanup','fixture_load'"
)


def upgrade() -> None:
    op.execute("ALTER TABLE ops.pipeline_runs DROP CONSTRAINT ck_pipeline_runs_kind")
    op.execute(
        "ALTER TABLE ops.pipeline_runs ADD CONSTRAINT ck_pipeline_runs_kind "
        f"CHECK (kind IN ({KINDS},'backtest'))"
    )
    op.execute("""CREATE VIEW analytics.backtest_reports AS
SELECT run_id, finished_at, details->>'source' AS source,
(details->>'model_version_id')::bigint AS model_version_id, details AS report
FROM ops.pipeline_runs WHERE kind='backtest' AND status='succeeded'""")
    op.execute("GRANT SELECT ON analytics.backtest_reports TO gridcast_reader")


def downgrade() -> None:
    assert_downgrade_allowed()
    op.execute("DROP VIEW analytics.backtest_reports")
    # Existing backtest evidence must be removed explicitly before downgrading.
    op.execute("ALTER TABLE ops.pipeline_runs DROP CONSTRAINT ck_pipeline_runs_kind")
    op.execute(
        "ALTER TABLE ops.pipeline_runs ADD CONSTRAINT ck_pipeline_runs_kind "
        f"CHECK (kind IN ({KINDS}))"
    )
