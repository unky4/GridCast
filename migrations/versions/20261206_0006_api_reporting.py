"""Reader projection for persisted monitoring snapshots."""

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE VIEW analytics.monitoring_history AS
SELECT r.monitoring_id, r.pipeline_run_id, r.model_version_id, m.source, m.metric,
r.cutoff, r.window_start, r.status, r.results, r.thresholds
FROM ml.monitoring_results r JOIN ml.model_versions m USING (model_version_id)
""")
    op.execute("GRANT SELECT ON analytics.monitoring_history TO gridcast_reader")


def downgrade() -> None:
    assert_downgrade_allowed()
    op.execute("DROP VIEW analytics.monitoring_history")
