"""Link each live interval application to immutable calibration evidence."""

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ml.forecast_runs ADD COLUMN interval_calibration_run_id uuid "
        "REFERENCES ops.pipeline_runs(run_id)"
    )
    op.execute(
        "CREATE VIEW analytics.interval_provenance AS SELECT forecast_run_id, "
        "interval_calibration_run_id FROM ml.forecast_runs WHERE status='completed'"
    )
    op.execute("GRANT SELECT ON analytics.interval_provenance TO gridcast_reader")


def downgrade() -> None:
    assert_downgrade_allowed()
    op.execute("DROP VIEW analytics.interval_provenance")
    op.execute("ALTER TABLE ml.forecast_runs DROP COLUMN interval_calibration_run_id")
