"""Role separation: reader is read-only on selected views; writer has DML but no DDL."""

import pytest
from psycopg import errors
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from gridcast.db import transaction

pytestmark = pytest.mark.integration

READER_VIEWS = (
    "analytics.demand_latest",
    "analytics.weather_latest",
    "analytics.forecasts_published",
    "analytics.forecast_vs_actual",
)


def assert_denied(engine: Engine, sql: str, error_type: type[Exception]) -> None:
    with pytest.raises(DBAPIError) as caught, transaction(engine) as connection:
        connection.execute(text(sql))
    assert isinstance(caught.value.orig, error_type), caught.value.orig


@pytest.mark.parametrize("view", READER_VIEWS)
def test_reader_can_select_granted_views(
    reader_engine: Engine, synthetic_loaded: dict[str, int], view: str
) -> None:
    with transaction(reader_engine) as connection:
        assert connection.execute(text(f"SELECT count(*) FROM {view}")).scalar_one() > 0


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM core.demand_versions LIMIT 1",
        "SELECT * FROM ml.forecasts LIMIT 1",
        "SELECT * FROM ops.pipeline_runs LIMIT 1",
        "SELECT * FROM analytics.demand_features LIMIT 1",  # job view, not granted to the API
    ],
)
def test_reader_cannot_read_tables_or_ungranted_views(reader_engine: Engine, sql: str) -> None:
    assert_denied(reader_engine, sql, errors.InsufficientPrivilege)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO core.demand_versions (source, metric, interval_start, demand_mw, "
        "first_seen_at, last_seen_at) VALUES ('synthetic', 'indo', now(), 1, now(), now())",
        "UPDATE ml.forecast_runs SET status = 'failed'",
        "DELETE FROM ops.pipeline_runs",
    ],
)
def test_reader_write_is_denied(reader_engine: Engine, sql: str) -> None:
    assert_denied(reader_engine, sql, errors.InsufficientPrivilege)


def test_reader_sessions_are_read_only_by_default(reader_engine: Engine) -> None:
    """Second line of defence (role setting): even a granted write would be refused."""
    with transaction(reader_engine) as connection:
        assert connection.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
    assert_denied(
        reader_engine,
        "CREATE TEMPORARY TABLE scratch (id int)",
        errors.ReadOnlySqlTransaction,
    )


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE core.writer_made (id int)",
        "CREATE TABLE public.writer_made (id int)",
        "CREATE VIEW analytics.writer_made AS SELECT 1",
        "ALTER TABLE core.demand_versions ADD COLUMN note text",
        "DROP TABLE core.demand_versions",
        "TRUNCATE core.demand_versions",
        "DELETE FROM core.demand_versions",
        "CREATE TEMPORARY TABLE scratch (id int)",
    ],
)
def test_writer_has_no_ddl_or_destructive_rights(writer_engine: Engine, sql: str) -> None:
    with pytest.raises(DBAPIError) as caught, transaction(writer_engine) as connection:
        connection.execute(text(sql))
    # "must be owner" errors are InsufficientPrivilege as well.
    assert isinstance(caught.value.orig, errors.InsufficientPrivilege), caught.value.orig


def test_writer_may_delete_only_raw_batches(writer_engine: Engine) -> None:
    with transaction(writer_engine) as connection:
        connection.execute(text("DELETE FROM raw.ingestion_batches WHERE false"))


def test_default_privileges_cover_tables_created_by_future_migrations(
    owner_engine: Engine,
) -> None:
    with owner_engine.connect() as connection:
        connection.begin()
        connection.execute(text("CREATE TABLE ml.future_table (id int)"))
        privileges = connection.execute(
            text(
                "SELECT has_table_privilege('gridcast_writer', 'ml.future_table', 'INSERT'), "
                "has_table_privilege('gridcast_writer', 'ml.future_table', 'DELETE'), "
                "has_table_privilege('gridcast_reader', 'ml.future_table', 'SELECT')"
            )
        ).one()
        connection.rollback()
    assert tuple(privileges) == (True, False, False)


def test_no_application_role_can_create_in_any_schema(owner_engine: Engine) -> None:
    with owner_engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT r.rolname, n.nspname FROM pg_roles r "
                "CROSS JOIN pg_namespace n "
                "WHERE r.rolname IN ('gridcast_writer', 'gridcast_reader') "
                "AND n.nspname IN ('public', 'raw', 'core', 'analytics', 'ml', 'ops') "
                "AND has_schema_privilege(r.rolname, n.nspname, 'CREATE')"
            )
        ).all()
    assert rows == []
