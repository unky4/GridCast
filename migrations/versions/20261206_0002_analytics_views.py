"""Analytics views: latest demand, retrospective demand features, latest weather.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06

Views run with their *owner's* privileges, so gridcast_reader can SELECT a granted view
without any privilege on the underlying core tables.
"""

from collections.abc import Sequence

from alembic import op

from gridcast.migration_safety import assert_downgrade_allowed

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # Latest known version per interval (current knowledge, NOT point-in-time).
    # Revision order: source publication time (newest first, unknown last), then first
    # ingestion time, then the surrogate key as a final deterministic tie-break.
    """
    CREATE VIEW analytics.demand_latest AS
    SELECT DISTINCT ON (v.source, v.metric, v.interval_start)
        v.source,
        v.metric,
        v.interval_start,
        v.settlement_date,
        v.settlement_period,
        v.demand_mw,
        v.published_at,
        v.first_seen_at,
        v.last_seen_at,
        v.demand_version_id,
        count(*) OVER (PARTITION BY v.source, v.metric, v.interval_start) AS version_count
    FROM core.demand_versions AS v
    ORDER BY v.source, v.metric, v.interval_start,
             v.published_at DESC NULLS LAST, v.first_seen_at DESC, v.demand_version_id DESC
    """,
    """
    COMMENT ON VIEW analytics.demand_latest IS
        'Latest known demand version per (source, metric, interval_start). Uses all data '
        'ingested so far: not suitable for point-in-time (as-of) reads.'
    """,
    # Retrospective feature view for exploration and training on latest data.
    # Lags are joined on EXACT timestamps (168 h / 336 h earlier), never by row offset, so a
    # missing interval gives NULL instead of silently shifting every later lag.
    # '168 hours' (not '7 days'): timestamptz + '7 days' follows the session time zone's
    # calendar and would be 167 or 169 hours across a DST change.
    """
    CREATE VIEW analytics.demand_features AS
    WITH latest AS (
        SELECT source, metric, interval_start, demand_mw
        FROM analytics.demand_latest
    )
    SELECT
        cur.source,
        cur.metric,
        cur.interval_start,
        cur.demand_mw,
        (cur.interval_start AT TIME ZONE 'Europe/London')::date AS local_date,
        (EXTRACT(HOUR FROM cur.interval_start AT TIME ZONE 'Europe/London') * 2
            + EXTRACT(MINUTE FROM cur.interval_start AT TIME ZONE 'Europe/London') / 30
        )::smallint AS local_half_hour,
        EXTRACT(ISODOW FROM cur.interval_start AT TIME ZONE 'Europe/London')::smallint
            AS local_iso_dow,
        EXTRACT(ISODOW FROM cur.interval_start AT TIME ZONE 'Europe/London') IN (6, 7)
            AS is_weekend,
        lag7.demand_mw AS demand_lag_168h_mw,
        lag14.demand_mw AS demand_lag_336h_mw,
        lag7.demand_mw IS NOT NULL AS has_lag_168h,
        lag14.demand_mw IS NOT NULL AS has_lag_336h
    FROM latest AS cur
    LEFT JOIN latest AS lag7
        ON lag7.source = cur.source
       AND lag7.metric = cur.metric
       AND lag7.interval_start = cur.interval_start - interval '168 hours'
    LEFT JOIN latest AS lag14
        ON lag14.source = cur.source
       AND lag14.metric = cur.metric
       AND lag14.interval_start = cur.interval_start - interval '336 hours'
    """,
    """
    COMMENT ON VIEW analytics.demand_features IS
        'Retrospective features on latest data: Europe/London calendar fields and exact '
        'UTC-aligned 168 h / 336 h lags with availability flags. Live forecasting must use '
        'the point-in-time query gridcast/sql/demand_lag_features_as_of.sql instead.'
    """,
    # Freshest forecast for each (source, location, valid hour), with its retrieval time.
    """
    CREATE VIEW analytics.weather_latest AS
    SELECT DISTINCT ON (w.source, w.location_code, w.valid_at)
        w.source,
        w.location_code,
        w.latitude,
        w.longitude,
        w.valid_at,
        w.retrieved_at,
        w.model,
        w.temperature_c,
        w.wind_speed_kmh,
        w.relative_humidity_pct
    FROM core.weather_forecasts AS w
    ORDER BY w.source, w.location_code, w.valid_at, w.retrieved_at DESC
    """,
    """
    COMMENT ON VIEW analytics.weather_latest IS
        'Most recently retrieved forecast per location and valid hour (current knowledge).'
    """,
    # API role: only the views the API serves. demand_features is for jobs, not the API.
    "GRANT SELECT ON analytics.demand_latest, analytics.weather_latest TO gridcast_reader",
]

DOWNGRADE = [
    "DROP VIEW analytics.weather_latest",
    "DROP VIEW analytics.demand_features",
    "DROP VIEW analytics.demand_latest",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    assert_downgrade_allowed()
    for statement in DOWNGRADE:
        op.execute(statement)
