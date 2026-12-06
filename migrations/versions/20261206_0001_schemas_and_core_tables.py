"""Schemas, run log, raw batches, demand versions, weather forecasts and role grants.

Revision ID: 0001
Revises:
Create Date: 2026-12-06

Preconditions: roles gridcast_writer and gridcast_reader exist (sql/roles/app_roles.sql) and
this migration runs as the owner role. All objects created here are owned by that role.
"""

from collections.abc import Sequence

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Allowed data sources. 'synthetic' marks generated test/demo data and keeps it separable.
DEMAND_SOURCES = "('elexon', 'neso', 'synthetic')"

UPGRADE = [
    # --- Preconditions -------------------------------------------------------------------
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gridcast_writer')
           OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gridcast_reader') THEN
            RAISE EXCEPTION 'roles gridcast_writer and gridcast_reader must exist; '
                'run sql/roles/app_roles.sql first';
        END IF;
    END
    $$
    """,
    # --- Schemas -------------------------------------------------------------------------
    "CREATE SCHEMA raw",
    "CREATE SCHEMA core",
    "CREATE SCHEMA analytics",
    "CREATE SCHEMA ml",
    "CREATE SCHEMA ops",
    "COMMENT ON SCHEMA raw IS 'Bounded samples of source responses; short retention'",
    "COMMENT ON SCHEMA core IS 'Validated, versioned source observations (system of record)'",
    "COMMENT ON SCHEMA analytics IS 'Read models: views for features, API and reporting'",
    "COMMENT ON SCHEMA ml IS 'Model registry, forecast runs and forecasts'",
    "COMMENT ON SCHEMA ops IS 'Pipeline run log'",
    # --- ops.pipeline_runs ---------------------------------------------------------------
    """
    CREATE TABLE ops.pipeline_runs (
        run_id          uuid        NOT NULL,
        kind            text        NOT NULL,
        invocation_key  text,
        scheduled_for   timestamptz,
        issued_at       timestamptz,
        started_at      timestamptz NOT NULL,
        finished_at     timestamptz,
        status          text        NOT NULL,
        rows_read       integer     NOT NULL DEFAULT 0,
        rows_written    integer     NOT NULL DEFAULT 0,
        watermark       timestamptz,
        code_sha        text,
        error_summary   text,
        CONSTRAINT pk_pipeline_runs PRIMARY KEY (run_id),
        CONSTRAINT uq_pipeline_runs_invocation_key UNIQUE (invocation_key),
        CONSTRAINT ck_pipeline_runs_kind CHECK (kind IN
            ('backfill', 'ingest', 'train', 'forecast', 'monitor', 'batch', 'fixture_load')),
        CONSTRAINT ck_pipeline_runs_status CHECK (status IN ('running', 'succeeded', 'failed')),
        CONSTRAINT ck_pipeline_runs_finished CHECK ((status = 'running') = (finished_at IS NULL)),
        CONSTRAINT ck_pipeline_runs_time_order CHECK (finished_at >= started_at),
        CONSTRAINT ck_pipeline_runs_counts CHECK (rows_read >= 0 AND rows_written >= 0),
        CONSTRAINT ck_pipeline_runs_code_sha CHECK (code_sha ~ '^[0-9a-f]{7,40}$'),
        CONSTRAINT ck_pipeline_runs_error_len CHECK (char_length(error_summary) <= 2000)
    )
    """,
    "CREATE INDEX ix_pipeline_runs_kind_started ON ops.pipeline_runs (kind, started_at DESC)",
    """
    COMMENT ON TABLE ops.pipeline_runs IS
        'One row per CLI job invocation. invocation_key deduplicates scheduled retries.'
    """,
    # --- raw.ingestion_batches -----------------------------------------------------------
    """
    CREATE TABLE raw.ingestion_batches (
        batch_id            bigint      GENERATED ALWAYS AS IDENTITY,
        run_id              uuid        NOT NULL,
        source              text        NOT NULL,
        endpoint            text        NOT NULL,
        request_params      jsonb       NOT NULL DEFAULT '{}'::jsonb,
        fetch_start         timestamptz,
        fetch_end           timestamptz,
        retrieved_at        timestamptz NOT NULL,
        http_status         smallint,
        record_count        integer     NOT NULL,
        checksum_sha256     text        NOT NULL,
        response_metadata   jsonb       NOT NULL DEFAULT '{}'::jsonb,
        payload_sample      jsonb,
        sample_truncated    boolean     NOT NULL DEFAULT false,
        CONSTRAINT pk_ingestion_batches PRIMARY KEY (batch_id),
        CONSTRAINT fk_ingestion_batches_run
            FOREIGN KEY (run_id) REFERENCES ops.pipeline_runs (run_id),
        CONSTRAINT ck_ingestion_batches_source
            CHECK (source IN ('elexon', 'open_meteo', 'neso', 'synthetic')),
        CONSTRAINT ck_ingestion_batches_window CHECK (fetch_end > fetch_start),
        CONSTRAINT ck_ingestion_batches_http_status CHECK (http_status BETWEEN 100 AND 599),
        CONSTRAINT ck_ingestion_batches_count CHECK (record_count >= 0),
        CONSTRAINT ck_ingestion_batches_checksum CHECK (checksum_sha256 ~ '^[0-9a-f]{64}$'),
        CONSTRAINT ck_ingestion_batches_sample_size
            CHECK (octet_length(payload_sample::text) <= 262144)
    )
    """,
    "CREATE INDEX ix_ingestion_batches_retrieved_at ON raw.ingestion_batches (retrieved_at)",
    "CREATE INDEX ix_ingestion_batches_run_id ON raw.ingestion_batches (run_id)",
    """
    COMMENT ON TABLE raw.ingestion_batches IS
        'One row per source HTTP response: checksum, counts, bounded sample. Retention 14 days.'
    """,
    # --- core.demand_versions ------------------------------------------------------------
    f"""
    CREATE TABLE core.demand_versions (
        demand_version_id   bigint        GENERATED ALWAYS AS IDENTITY,
        source              text          NOT NULL,
        metric              text          NOT NULL,
        interval_start      timestamptz   NOT NULL,
        settlement_date     date,
        settlement_period   smallint,
        demand_mw           numeric(10,3) NOT NULL,
        published_at        timestamptz,
        first_seen_at       timestamptz   NOT NULL,
        last_seen_at        timestamptz   NOT NULL,
        first_seen_run_id   uuid,
        last_seen_run_id    uuid,
        CONSTRAINT pk_demand_versions PRIMARY KEY (demand_version_id),
        CONSTRAINT fk_demand_versions_first_run
            FOREIGN KEY (first_seen_run_id) REFERENCES ops.pipeline_runs (run_id),
        CONSTRAINT fk_demand_versions_last_run
            FOREIGN KEY (last_seen_run_id) REFERENCES ops.pipeline_runs (run_id),
        -- Revision identity: the same value with the same publication time is the same version.
        -- NULLS NOT DISTINCT (PostgreSQL 15+) treats two NULL published_at values as equal.
        CONSTRAINT uq_demand_versions_identity UNIQUE NULLS NOT DISTINCT
            (source, metric, interval_start, demand_mw, published_at),
        CONSTRAINT ck_demand_versions_source CHECK (source IN {DEMAND_SOURCES}),
        CONSTRAINT ck_demand_versions_metric CHECK (metric ~ '^[a-z][a-z0-9_]*$'),
        CONSTRAINT ck_demand_versions_half_hour
            CHECK (mod(EXTRACT(EPOCH FROM interval_start), 1800) = 0),
        CONSTRAINT ck_demand_versions_settlement_period CHECK (settlement_period BETWEEN 1 AND 50),
        CONSTRAINT ck_demand_versions_settlement_pair
            CHECK ((settlement_date IS NULL) = (settlement_period IS NULL)),
        CONSTRAINT ck_demand_versions_mw_bounds CHECK (demand_mw >= 0 AND demand_mw <= 100000),
        CONSTRAINT ck_demand_versions_seen_order CHECK (last_seen_at >= first_seen_at)
    )
    """,
    # No separate "latest version" index: the unique constraint's index already starts with
    # (source, metric, interval_start), so range reads and DISTINCT ON use it, and sorting the
    # one or two versions per interval is trivial. Verified with EXPLAIN on ~53k rows
    # (sql/demo/explain_demand_latest.sql); an extra index would only slow down writes.
    """
    COMMENT ON TABLE core.demand_versions IS
        'Every distinct reported value per (source, metric, interval_start). Revisions are '
        'new rows; re-seeing an identical version only advances last_seen_at.'
    """,
    "COMMENT ON COLUMN core.demand_versions.interval_start IS 'Start of half-hour, UTC'",
    "COMMENT ON COLUMN core.demand_versions.demand_mw IS 'Average demand over interval, MW'",
    """
    COMMENT ON COLUMN core.demand_versions.published_at IS
        'Source publication time if the source supplies one; never inferred'
    """,
    """
    COMMENT ON COLUMN core.demand_versions.first_seen_at IS
        'When GridCast first ingested this exact version (availability for point-in-time reads)'
    """,
    # --- core.weather_forecasts ----------------------------------------------------------
    """
    CREATE TABLE core.weather_forecasts (
        weather_forecast_id     bigint       GENERATED ALWAYS AS IDENTITY,
        source                  text         NOT NULL,
        model                   text,
        location_code           text         NOT NULL,
        latitude                numeric(7,4) NOT NULL,
        longitude               numeric(7,4) NOT NULL,
        valid_at                timestamptz  NOT NULL,
        retrieved_at            timestamptz  NOT NULL,
        source_run_at           timestamptz,
        temperature_c           numeric(5,2),
        wind_speed_kmh          numeric(6,2),
        relative_humidity_pct   numeric(5,2),
        ingestion_batch_id      bigint,
        run_id                  uuid,
        CONSTRAINT pk_weather_forecasts PRIMARY KEY (weather_forecast_id),
        -- Raw batches expire after 14 days; the forecast row stays, the link becomes NULL.
        CONSTRAINT fk_weather_forecasts_batch FOREIGN KEY (ingestion_batch_id)
            REFERENCES raw.ingestion_batches (batch_id) ON DELETE SET NULL,
        CONSTRAINT fk_weather_forecasts_run
            FOREIGN KEY (run_id) REFERENCES ops.pipeline_runs (run_id),
        CONSTRAINT uq_weather_forecasts_snapshot
            UNIQUE (source, location_code, valid_at, retrieved_at),
        CONSTRAINT ck_weather_forecasts_source CHECK (source IN ('open_meteo', 'synthetic')),
        CONSTRAINT ck_weather_forecasts_location CHECK (location_code ~ '^[a-z][a-z0-9_]*$'),
        CONSTRAINT ck_weather_forecasts_latitude CHECK (latitude BETWEEN -90 AND 90),
        CONSTRAINT ck_weather_forecasts_longitude CHECK (longitude BETWEEN -180 AND 180),
        CONSTRAINT ck_weather_forecasts_hourly CHECK (mod(EXTRACT(EPOCH FROM valid_at), 3600) = 0),
        CONSTRAINT ck_weather_forecasts_temperature CHECK (temperature_c BETWEEN -60 AND 60),
        CONSTRAINT ck_weather_forecasts_wind CHECK (wind_speed_kmh BETWEEN 0 AND 500),
        CONSTRAINT ck_weather_forecasts_humidity CHECK (relative_humidity_pct BETWEEN 0 AND 100),
        CONSTRAINT ck_weather_forecasts_has_value
            CHECK (num_nonnulls(temperature_c, wind_speed_kmh, relative_humidity_pct) > 0)
    )
    """,
    "CREATE INDEX ix_weather_forecasts_retrieved_at ON core.weather_forecasts (retrieved_at)",
    """
    COMMENT ON TABLE core.weather_forecasts IS
        'Hourly point forecasts per location and retrieval (snapshot). retrieved_at is the '
        'availability time; source_run_at only if the provider states the model run time.'
    """,
    # --- Privileges ----------------------------------------------------------------------
    # Writer: read/write data, no DDL (no CREATE on any schema). Deletes only in raw
    # (retention cleanup). Reader: schema usage only; each view is granted explicitly.
    "GRANT USAGE ON SCHEMA raw, core, analytics, ml, ops TO gridcast_writer",
    "GRANT USAGE ON SCHEMA analytics TO gridcast_reader",
    "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA raw, core, ml, ops TO gridcast_writer",
    "GRANT DELETE ON ALL TABLES IN SCHEMA raw TO gridcast_writer",
    "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA raw, core, ml, ops TO gridcast_writer",
    # Default privileges apply to objects the owner (current role) creates LATER, so future
    # migrations do not need to remember the writer grants.
    """
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw, core, ml, ops
        GRANT SELECT, INSERT, UPDATE ON TABLES TO gridcast_writer
    """,
    "ALTER DEFAULT PRIVILEGES IN SCHEMA raw GRANT DELETE ON TABLES TO gridcast_writer",
    """
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw, core, ml, ops
        GRANT USAGE, SELECT ON SEQUENCES TO gridcast_writer
    """,
    "ALTER DEFAULT PRIVILEGES IN SCHEMA analytics GRANT SELECT ON TABLES TO gridcast_writer",
    # Lets runtime roles check the schema version (API readiness), nothing more.
    "GRANT SELECT ON public.alembic_version TO gridcast_writer, gridcast_reader",
]

DOWNGRADE = [
    "REVOKE SELECT ON public.alembic_version FROM gridcast_writer, gridcast_reader",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA analytics REVOKE SELECT ON TABLES FROM gridcast_writer",
    """
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw, core, ml, ops
        REVOKE USAGE, SELECT ON SEQUENCES FROM gridcast_writer
    """,
    "ALTER DEFAULT PRIVILEGES IN SCHEMA raw REVOKE DELETE ON TABLES FROM gridcast_writer",
    """
    ALTER DEFAULT PRIVILEGES IN SCHEMA raw, core, ml, ops
        REVOKE SELECT, INSERT, UPDATE ON TABLES FROM gridcast_writer
    """,
    "DROP TABLE core.weather_forecasts",
    "DROP TABLE core.demand_versions",
    "DROP TABLE raw.ingestion_batches",
    "DROP TABLE ops.pipeline_runs",
    "REVOKE USAGE ON SCHEMA raw, core, analytics, ml, ops FROM gridcast_writer",
    "REVOKE USAGE ON SCHEMA analytics FROM gridcast_reader",
    # RESTRICT (the default): fails if anything unexpected is still inside a schema.
    "DROP SCHEMA ops",
    "DROP SCHEMA ml",
    "DROP SCHEMA analytics",
    "DROP SCHEMA core",
    "DROP SCHEMA raw",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    assert_downgrade_allowed()
    for statement in DOWNGRADE:
        op.execute(statement)
