"""Model registry, forecast runs, forecasts and forecast reporting views.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06

ml.monitoring_results is deliberately NOT created yet: its columns depend on phase 5
decisions (lead buckets, drift statistics) and will be added by a later migration.
The writer's table privileges come from the default privileges set in 0001.
"""

from collections.abc import Sequence

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    """
    CREATE TABLE ml.model_versions (
        model_version_id      bigint      GENERATED ALWAYS AS IDENTITY,
        source                text        NOT NULL,
        metric                text        NOT NULL,
        model_type            text        NOT NULL,
        model_schema_version  integer     NOT NULL,
        payload               jsonb       NOT NULL,
        feature_names         text[]      NOT NULL DEFAULT '{}',
        metrics               jsonb       NOT NULL DEFAULT '{}'::jsonb,
        training_cutoff       timestamptz,
        mlflow_run_id         text,
        code_sha              text,
        status                text        NOT NULL DEFAULT 'candidate',
        created_at            timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT pk_model_versions PRIMARY KEY (model_version_id),
        CONSTRAINT ck_model_versions_source CHECK (source IN ('elexon', 'neso', 'synthetic')),
        CONSTRAINT ck_model_versions_metric CHECK (metric ~ '^[a-z][a-z0-9_]*$'),
        CONSTRAINT ck_model_versions_type CHECK (model_type IN ('seasonal_naive', 'ridge')),
        CONSTRAINT ck_model_versions_schema_version CHECK (model_schema_version > 0),
        CONSTRAINT ck_model_versions_payload CHECK (jsonb_typeof(payload) = 'object'),
        CONSTRAINT ck_model_versions_metrics CHECK (jsonb_typeof(metrics) = 'object'),
        CONSTRAINT ck_model_versions_status
            CHECK (status IN ('candidate', 'champion', 'rejected', 'retired')),
        CONSTRAINT ck_model_versions_code_sha CHECK (code_sha ~ '^[0-9a-f]{7,40}$')
    )
    """,
    # Partial unique index: at most ONE champion per forecast series, enforced by the database.
    """
    CREATE UNIQUE INDEX uq_model_versions_one_champion
        ON ml.model_versions (source, metric) WHERE status = 'champion'
    """,
    """
    CREATE TABLE ml.forecast_runs (
        forecast_run_id   uuid        NOT NULL,
        pipeline_run_id   uuid,
        model_version_id  bigint      NOT NULL,
        source            text        NOT NULL,
        metric            text        NOT NULL,
        issued_at         timestamptz NOT NULL,
        expected_horizon  smallint    NOT NULL DEFAULT 48,
        status            text        NOT NULL DEFAULT 'running',
        created_at        timestamptz NOT NULL DEFAULT now(),
        finished_at       timestamptz,
        CONSTRAINT pk_forecast_runs PRIMARY KEY (forecast_run_id),
        -- Target of the composite foreign key from ml.forecasts (see below).
        CONSTRAINT uq_forecast_runs_id_issued UNIQUE (forecast_run_id, issued_at),
        CONSTRAINT fk_forecast_runs_pipeline_run
            FOREIGN KEY (pipeline_run_id) REFERENCES ops.pipeline_runs (run_id),
        CONSTRAINT fk_forecast_runs_model_version
            FOREIGN KEY (model_version_id) REFERENCES ml.model_versions (model_version_id),
        CONSTRAINT ck_forecast_runs_source CHECK (source IN ('elexon', 'neso', 'synthetic')),
        CONSTRAINT ck_forecast_runs_horizon CHECK (expected_horizon BETWEEN 1 AND 336),
        CONSTRAINT ck_forecast_runs_status CHECK (status IN ('running', 'completed', 'failed')),
        CONSTRAINT ck_forecast_runs_finished CHECK ((status = 'running') = (finished_at IS NULL))
    )
    """,
    """
    CREATE INDEX ix_forecast_runs_series_issued
        ON ml.forecast_runs (source, metric, issued_at DESC)
    """,
    """
    CREATE TABLE ml.forecasts (
        forecast_run_id  uuid          NOT NULL,
        issued_at        timestamptz   NOT NULL,
        target_start     timestamptz   NOT NULL,
        horizon_step     smallint      NOT NULL,
        prediction_mw    numeric(10,3) NOT NULL,
        baseline_mw      numeric(10,3),
        lower_mw         numeric(10,3),
        upper_mw         numeric(10,3),
        CONSTRAINT pk_forecasts PRIMARY KEY (forecast_run_id, target_start),
        CONSTRAINT uq_forecasts_run_step UNIQUE (forecast_run_id, horizon_step),
        -- Composite FK: issued_at is copied from the run and must match it, which lets the
        -- CHECKs below compare target_start with the run's issue time inside one row.
        CONSTRAINT fk_forecasts_run FOREIGN KEY (forecast_run_id, issued_at)
            REFERENCES ml.forecast_runs (forecast_run_id, issued_at),
        CONSTRAINT ck_forecasts_half_hour CHECK (mod(EXTRACT(EPOCH FROM target_start), 1800) = 0),
        CONSTRAINT ck_forecasts_step CHECK (horizon_step BETWEEN 1 AND 336),
        -- Step k is the k-th half-hour start strictly after issuance:
        -- (k-1)*30 min < target_start - issued_at <= k*30 min.
        CONSTRAINT ck_forecasts_step_matches_target CHECK (
            EXTRACT(EPOCH FROM target_start - issued_at) > (horizon_step - 1) * 1800
            AND EXTRACT(EPOCH FROM target_start - issued_at) <= horizon_step * 1800
        ),
        CONSTRAINT ck_forecasts_prediction CHECK (prediction_mw BETWEEN 0 AND 100000),
        CONSTRAINT ck_forecasts_baseline CHECK (baseline_mw BETWEEN 0 AND 100000),
        CONSTRAINT ck_forecasts_interval CHECK (
            (lower_mw IS NULL AND upper_mw IS NULL)
            OR (lower_mw <= prediction_mw AND prediction_mw <= upper_mw)
        )
    )
    """,
    # Monitoring joins forecasts to actuals by target time.
    "CREATE INDEX ix_forecasts_target_start ON ml.forecasts (target_start)",
    # Only COMPLETED runs are published: a running or failed run is never visible here.
    """
    CREATE VIEW analytics.forecasts_published AS
    SELECT
        r.forecast_run_id,
        r.source,
        r.metric,
        r.issued_at,
        r.model_version_id,
        m.model_type,
        f.target_start,
        f.horizon_step,
        (EXTRACT(EPOCH FROM f.target_start - r.issued_at) / 60)::integer AS lead_minutes,
        f.prediction_mw,
        f.baseline_mw,
        f.lower_mw,
        f.upper_mw
    FROM ml.forecast_runs AS r
    JOIN ml.forecasts AS f ON f.forecast_run_id = r.forecast_run_id
    JOIN ml.model_versions AS m ON m.model_version_id = r.model_version_id
    WHERE r.status = 'completed'
    """,
    # Every published forecast with the latest actual (NULL until observed). Overlapping runs
    # forecast the same target several times: filter one lead-time bucket before averaging.
    """
    CREATE VIEW analytics.forecast_vs_actual AS
    SELECT
        p.*,
        a.demand_mw AS actual_mw,
        p.prediction_mw - a.demand_mw AS error_mw,
        a.demand_mw IS NOT NULL AS actual_available
    FROM analytics.forecasts_published AS p
    LEFT JOIN analytics.demand_latest AS a
        ON a.source = p.source
       AND a.metric = p.metric
       AND a.interval_start = p.target_start
    """,
    """
    GRANT SELECT ON analytics.forecasts_published, analytics.forecast_vs_actual
        TO gridcast_reader
    """,
]

DOWNGRADE = [
    "DROP VIEW analytics.forecast_vs_actual",
    "DROP VIEW analytics.forecasts_published",
    "DROP TABLE ml.forecasts",
    "DROP TABLE ml.forecast_runs",
    "DROP TABLE ml.model_versions",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    assert_downgrade_allowed()
    for statement in DOWNGRADE:
        op.execute(statement)
