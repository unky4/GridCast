"""transaction(): commit on success, roll back on error, read-only and timeout scoping."""

import uuid

import pytest
from psycopg import errors
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from gridcast.db import transaction

pytestmark = pytest.mark.integration

INSERT_RUN = (
    "INSERT INTO ops.pipeline_runs (run_id, kind, started_at, status) "
    "VALUES (:id, 'ingest', now(), 'running')"
)


def run_exists(engine: Engine, run_id: uuid.UUID) -> bool:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT EXISTS (SELECT 1 FROM ops.pipeline_runs WHERE run_id = :id)"),
            {"id": run_id},
        ).scalar_one()


def test_commits_when_block_succeeds(writer_engine: Engine) -> None:
    run_id = uuid.uuid4()
    with transaction(writer_engine) as connection:
        connection.execute(text(INSERT_RUN), {"id": run_id})
    assert run_exists(writer_engine, run_id)


def test_rolls_back_everything_when_block_raises(writer_engine: Engine) -> None:
    run_id = uuid.uuid4()
    with (
        pytest.raises(RuntimeError, match="simulated failure"),
        transaction(writer_engine) as connection,
    ):
        connection.execute(text(INSERT_RUN), {"id": run_id})
        raise RuntimeError("simulated failure after the insert")
    assert not run_exists(writer_engine, run_id)


def test_failed_forecast_publication_leaves_nothing_visible(writer_engine: Engine) -> None:
    """A forecast run and its rows are written in ONE transaction: all or nothing."""
    run_id = uuid.uuid4()
    with pytest.raises(DBAPIError), transaction(writer_engine) as connection:
        model = connection.execute(
            text(
                "INSERT INTO ml.model_versions (source, metric, model_type, "
                "model_schema_version, payload) VALUES ('synthetic', 'indo', "
                "'seasonal_naive', 1, '{}'::jsonb) RETURNING model_version_id"
            )
        ).scalar_one()
        connection.execute(
            text(
                "INSERT INTO ml.forecast_runs (forecast_run_id, model_version_id, source, "
                "metric, issued_at, status, finished_at) VALUES (:id, :model, 'synthetic', "
                "'indo', '2026-04-01T06:17Z', 'completed', now())"
            ),
            {"id": run_id, "model": model},
        )
        insert = text(
            "INSERT INTO ml.forecasts (forecast_run_id, issued_at, target_start, horizon_step, "
            "prediction_mw) VALUES (:id, '2026-04-01T06:17Z', :target, :step, :mw)"
        )
        connection.execute(
            insert, {"id": run_id, "target": "2026-04-01T06:30Z", "step": 1, "mw": 30000}
        )
        connection.execute(
            insert, {"id": run_id, "target": "2026-04-01T07:00Z", "step": 2, "mw": -5}
        )  # invalid: violates the CHECK
    with writer_engine.connect() as connection:
        published = connection.execute(
            text("SELECT count(*) FROM analytics.forecasts_published WHERE forecast_run_id = :id"),
            {"id": run_id},
        ).scalar_one()
        runs = connection.execute(text("SELECT count(*) FROM ml.forecast_runs")).scalar_one()
    assert (published, runs) == (0, 0)


def test_read_only_transaction_rejects_writes(writer_engine: Engine) -> None:
    with (
        pytest.raises(DBAPIError) as caught,
        transaction(writer_engine, read_only=True) as connection,
    ):
        connection.execute(text(INSERT_RUN), {"id": uuid.uuid4()})
    assert isinstance(caught.value.orig, errors.ReadOnlySqlTransaction)


def test_statement_timeout_applies_only_inside_the_transaction(writer_engine: Engine) -> None:
    with (
        pytest.raises(DBAPIError) as caught,
        transaction(writer_engine, statement_timeout_ms=100) as connection,
    ):
        connection.execute(text("SELECT pg_sleep(2)"))
    assert isinstance(caught.value.orig, errors.QueryCanceled)

    # The pooled connection is reused, but SET LOCAL ended with the transaction.
    with transaction(writer_engine) as connection:
        timeout = connection.execute(text("SHOW statement_timeout")).scalar_one()
    assert timeout == "5min"  # the writer role's default from sql/roles/app_roles.sql


def test_sessions_use_utc(writer_engine: Engine) -> None:
    with transaction(writer_engine) as connection:
        assert connection.execute(text("SHOW TimeZone")).scalar_one() == "UTC"
