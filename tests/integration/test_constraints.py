"""Database constraints reject invalid rows (keys, NOT NULL, CHECK, UNIQUE, FK)."""

import uuid
from typing import Any

import pytest
from psycopg import errors
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.integration

RUN_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")  # synthetic test identifier


def assert_violation(
    connection: Connection,
    sql: str,
    params: dict[str, Any],
    error_type: type[Exception],
    constraint: str | None = None,
) -> None:
    """Run ``sql`` in a SAVEPOINT and assert PostgreSQL rejects it with the given error."""
    savepoint = connection.begin_nested()
    with pytest.raises(DBAPIError) as caught:
        connection.execute(text(sql), params)
    savepoint.rollback()
    assert isinstance(caught.value.orig, error_type), caught.value.orig
    if constraint is not None:
        assert caught.value.orig.diag.constraint_name == constraint


DEMAND_INSERT = """
INSERT INTO core.demand_versions
    (source, metric, interval_start, demand_mw, published_at, first_seen_at, last_seen_at)
VALUES (:source, 'indo', :start, :mw, NULL, :seen, :seen)
"""


def demand(**overrides: Any) -> dict[str, Any]:
    params = {
        "source": "synthetic",
        "start": "2026-04-01T12:00:00Z",
        "mw": 30000,
        "seen": "2026-04-01T13:00:00Z",
    }
    params.update(overrides)
    return params


def insert_run(connection: Connection) -> None:
    connection.execute(
        text(
            "INSERT INTO ops.pipeline_runs (run_id, kind, started_at, status) "
            "VALUES (:id, 'forecast', '2026-04-01T06:00:00Z', 'running')"
        ),
        {"id": RUN_ID},
    )


def insert_model(connection: Connection, status: str = "candidate") -> int:
    return connection.execute(
        text(
            "INSERT INTO ml.model_versions "
            "(source, metric, model_type, model_schema_version, payload, status) "
            "VALUES ('synthetic', 'indo', 'seasonal_naive', 1, '{}'::jsonb, :status) "
            "RETURNING model_version_id"
        ),
        {"status": status},
    ).scalar_one()


def insert_forecast_run(connection: Connection, run_id: uuid.UUID, issued_at: str) -> None:
    model_version_id = insert_model(connection)
    connection.execute(
        text(
            "INSERT INTO ml.forecast_runs "
            "(forecast_run_id, model_version_id, source, metric, issued_at) "
            "VALUES (:id, :model, 'synthetic', 'indo', :issued_at)"
        ),
        {"id": run_id, "model": model_version_id, "issued_at": issued_at},
    )


FORECAST_INSERT = """
INSERT INTO ml.forecasts (forecast_run_id, issued_at, target_start, horizon_step, prediction_mw)
VALUES (:id, :issued_at, :target, :step, :mw)
"""


def test_valid_demand_row_is_accepted(writer: Connection) -> None:
    writer.execute(text(DEMAND_INSERT), demand())
    assert writer.execute(text("SELECT count(*) FROM core.demand_versions")).scalar_one() == 1


def test_null_demand_is_rejected(writer: Connection) -> None:
    assert_violation(writer, DEMAND_INSERT, demand(mw=None), errors.NotNullViolation)


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"mw": -1}, "ck_demand_versions_mw_bounds"),
        ({"mw": 250000}, "ck_demand_versions_mw_bounds"),
        ({"start": "2026-04-01T12:15:00Z"}, "ck_demand_versions_half_hour"),
        ({"source": "made_up_source"}, "ck_demand_versions_source"),
    ],
)
def test_invalid_demand_values_are_rejected(
    writer: Connection, overrides: dict[str, Any], constraint: str
) -> None:
    assert_violation(writer, DEMAND_INSERT, demand(**overrides), errors.CheckViolation, constraint)


def test_last_seen_before_first_seen_is_rejected(writer: Connection) -> None:
    sql = DEMAND_INSERT.replace(":seen, :seen", ":seen, '2026-01-01T00:00:00Z'")
    assert_violation(writer, sql, demand(), errors.CheckViolation, "ck_demand_versions_seen_order")


def test_unknown_run_reference_is_rejected(writer: Connection) -> None:
    sql = """
    INSERT INTO core.demand_versions (source, metric, interval_start, demand_mw,
        first_seen_at, last_seen_at, first_seen_run_id)
    VALUES ('synthetic', 'indo', '2026-04-01T12:00Z', 30000, now(), now(), :run)
    """
    assert_violation(
        writer,
        sql,
        {"run": uuid.uuid4()},
        errors.ForeignKeyViolation,
        "fk_demand_versions_first_run",
    )


WEATHER_INSERT = """
INSERT INTO core.weather_forecasts (source, location_code, latitude, longitude, valid_at,
    retrieved_at, temperature_c, relative_humidity_pct)
VALUES ('synthetic', 'london', 51.5, -0.13, '2026-04-01T12:00Z', '2026-04-01T06:00Z',
    :temperature, :humidity)
"""


def test_duplicate_weather_snapshot_is_rejected(writer: Connection) -> None:
    writer.execute(text(WEATHER_INSERT), {"temperature": 10, "humidity": 70})
    assert_violation(
        writer,
        WEATHER_INSERT,
        {"temperature": 11, "humidity": 70},
        errors.UniqueViolation,
        "uq_weather_forecasts_snapshot",
    )


def test_out_of_range_humidity_is_rejected(writer: Connection) -> None:
    assert_violation(
        writer,
        WEATHER_INSERT,
        {"temperature": 10, "humidity": 120},
        errors.CheckViolation,
        "ck_weather_forecasts_humidity",
    )


def test_forecast_for_unknown_run_is_rejected(writer: Connection) -> None:
    params = {
        "id": uuid.uuid4(),
        "issued_at": "2026-04-01T06:17Z",
        "target": "2026-04-01T06:30Z",
        "step": 1,
        "mw": 30000,
    }
    assert_violation(
        writer, FORECAST_INSERT, params, errors.ForeignKeyViolation, "fk_forecasts_run"
    )


def test_forecast_issue_time_must_match_its_run(writer: Connection) -> None:
    run_id = uuid.uuid4()
    insert_forecast_run(writer, run_id, "2026-04-01T06:17Z")
    params = {
        "id": run_id,
        "issued_at": "2026-04-01T05:17Z",  # differs from the run's issued_at
        "target": "2026-04-01T05:30Z",
        "step": 1,
        "mw": 30000,
    }
    assert_violation(
        writer, FORECAST_INSERT, params, errors.ForeignKeyViolation, "fk_forecasts_run"
    )


@pytest.mark.parametrize(
    ("target", "step", "constraint"),
    [
        ("2026-04-01T06:00Z", 1, "ck_forecasts_step_matches_target"),  # before issuance
        ("2026-04-01T07:00Z", 1, "ck_forecasts_step_matches_target"),  # is step 2, not 1
        ("2026-04-01T06:45Z", 1, "ck_forecasts_half_hour"),
    ],
)
def test_forecast_target_must_match_horizon_step(
    writer: Connection, target: str, step: int, constraint: str
) -> None:
    run_id = uuid.uuid4()
    insert_forecast_run(writer, run_id, "2026-04-01T06:17Z")
    params = {
        "id": run_id,
        "issued_at": "2026-04-01T06:17Z",
        "target": target,
        "step": step,
        "mw": 30000,
    }
    assert_violation(writer, FORECAST_INSERT, params, errors.CheckViolation, constraint)


def test_duplicate_forecast_target_in_one_run_is_rejected(writer: Connection) -> None:
    run_id = uuid.uuid4()
    insert_forecast_run(writer, run_id, "2026-04-01T06:17Z")
    params = {
        "id": run_id,
        "issued_at": "2026-04-01T06:17Z",
        "target": "2026-04-01T06:30Z",
        "step": 1,
        "mw": 30000,
    }
    writer.execute(text(FORECAST_INSERT), params)
    assert_violation(writer, FORECAST_INSERT, params, errors.UniqueViolation, "pk_forecasts")


def test_only_one_champion_per_series(writer: Connection) -> None:
    insert_model(writer, status="champion")
    insert_model(writer, status="candidate")  # any number of candidates is fine
    sql = """
    INSERT INTO ml.model_versions (source, metric, model_type, model_schema_version, payload,
        status)
    VALUES ('synthetic', 'indo', 'ridge', 1, '{}'::jsonb, 'champion')
    """
    assert_violation(writer, sql, {}, errors.UniqueViolation, "uq_model_versions_one_champion")


def test_finished_run_needs_finish_time(writer: Connection) -> None:
    sql = """
    INSERT INTO ops.pipeline_runs (run_id, kind, started_at, status)
    VALUES (:id, 'ingest', now(), 'succeeded')
    """
    assert_violation(
        writer, sql, {"id": uuid.uuid4()}, errors.CheckViolation, "ck_pipeline_runs_finished"
    )


def test_duplicate_invocation_key_is_rejected(writer: Connection) -> None:
    sql = """
    INSERT INTO ops.pipeline_runs (run_id, kind, invocation_key, started_at, status)
    VALUES (:id, 'batch', 'batch:2026-04-01T06:17Z', now(), 'running')
    """
    writer.execute(text(sql), {"id": uuid.uuid4()})
    assert_violation(
        writer,
        sql,
        {"id": uuid.uuid4()},
        errors.UniqueViolation,
        "uq_pipeline_runs_invocation_key",
    )
