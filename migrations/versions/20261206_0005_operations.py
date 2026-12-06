"""Operational lifecycle state and reporting."""

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Explicit DELETE is required for lease release; other writer grants are inherited.
    op.execute("""
ALTER TABLE ops.pipeline_runs DROP CONSTRAINT ck_pipeline_runs_kind
""")
    op.execute(
        """
ALTER TABLE ops.pipeline_runs ADD CONSTRAINT ck_pipeline_runs_kind CHECK
(kind IN
('backfill','ingest','train','forecast','monitor','batch','rollback','smoke','raw_cleanup','fixture_load'))
"""
    )
    op.execute(
        """
CREATE TABLE ops.job_lock (name text PRIMARY KEY, owner uuid NOT NULL,
acquired_at timestamptz NOT NULL DEFAULT now())
"""
    )
    op.execute("""
ALTER TABLE ml.forecast_runs ADD COLUMN invocation_key text UNIQUE
""")
    op.execute("GRANT DELETE ON ops.job_lock TO gridcast_writer")
    op.execute("""
CREATE TABLE ml.monitoring_results ( monitoring_id bigint GENERATED ALWAYS
AS IDENTITY PRIMARY KEY, pipeline_run_id uuid REFERENCES ops.pipeline_runs,
model_version_id bigint NOT NULL REFERENCES ml.model_versions, cutoff
timestamptz NOT NULL, window_start timestamptz NOT NULL, status text NOT
NULL CHECK (status IN ('ok','advisory','insufficient_data')), results jsonb
NOT NULL, thresholds jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT
now())
""")
    op.execute("""
CREATE INDEX ON ml.monitoring_results (cutoff DESC, model_version_id)
""")
    op.execute("""
CREATE VIEW analytics.latest_forecast AS SELECT p.* FROM
analytics.forecasts_published p JOIN ( SELECT DISTINCT ON (source, metric)
source, metric, forecast_run_id FROM ml.forecast_runs WHERE
status='completed' ORDER BY source, metric, issued_at DESC, forecast_run_id)
r USING (source, metric, forecast_run_id)
""")
    op.execute(
        """
CREATE VIEW analytics.model_health AS SELECT model_version_id, source,
metric, model_type, status, metrics, training_cutoff FROM ml.model_versions
"""
    )
    op.execute(
        """
CREATE VIEW analytics.run_health AS SELECT run_id, kind, started_at,
finished_at, status, watermark, details, error_summary FROM
ops.pipeline_runs
"""
    )
    op.execute(
        """
CREATE VIEW analytics.source_freshness AS SELECT source, metric,
max(interval_start) AS latest_interval, max(first_seen_at) AS
last_new_observation FROM core.demand_versions GROUP BY source, metric
"""
    )
    for view in (
        "latest_forecast",
        "model_health",
        "run_health",
        "source_freshness",
    ):
        op.execute(f"GRANT SELECT ON analytics.{view} TO gridcast_reader")


def downgrade() -> None:
    assert_downgrade_allowed()
    for view in (
        "latest_forecast",
        "model_health",
        "run_health",
        "source_freshness",
    ):
        op.execute(f"DROP VIEW analytics.{view}")
    op.execute("DROP TABLE ml.monitoring_results")
    op.execute("""
ALTER TABLE ml.forecast_runs DROP COLUMN invocation_key
""")
    op.execute("DROP TABLE ops.job_lock")
