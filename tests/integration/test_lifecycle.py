"""SYNTHETIC lifecycle acceptance against PostgreSQL, never production."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from gridcast.db import transaction
from gridcast.jobs.commands import mutation_lock, rollback
from gridcast.jobs.lifecycle import forecast, monitor, targets
from gridcast.modeling.model import Artifact
from gridcast.modeling.registry import active_model, register
from gridcast.synthetic import DemandRow
from gridcast.timeutils import parse_utc
from tests.integration.test_modeling import _load_demand

pytestmark = pytest.mark.integration


def prepare(engine):
    issue = parse_utc("2026-09-01T12:00:00Z")
    rows = [
        DemandRow(
            t - timedelta(days=7),
            30000,
            t - timedelta(days=7) + timedelta(minutes=30),
            t - timedelta(days=7) + timedelta(minutes=35),
        )
        for t in targets(issue)
    ]
    with transaction(engine) as conn:
        _load_demand(conn, rows)
    ids = register(
        engine,
        source="synthetic",
        metric="indo",
        candidate=Artifact(model_type="ridge", coefficients=(1, 0, 0, 0, 0)),
        metrics={},
        cutoff=issue - timedelta(days=8),
        run_id="synthetic-test",
        code_sha=None,
        promote=False,
    )
    return issue, ids


def test_publication_replay_monitor_rollback(writer_engine):
    issue, ids = prepare(writer_engine)
    run = forecast(writer_engine, source="synthetic", issued_at=issue, invocation_key="test-slot")
    assert (
        forecast(
            writer_engine,
            source="synthetic",
            issued_at=issue + timedelta(hours=1),
            invocation_key="test-slot",
        )
        == run
    )
    with transaction(writer_engine) as conn:
        rows = conn.execute(
            text("SELECT * FROM analytics.latest_forecast ORDER BY target_start")
        ).all()
    assert len(rows) == 48
    assert len({r.target_start for r in rows}) == 48
    assert all(r.model_version_id == ids["active"] and r.issued_at == issue for r in rows)
    assert (
        monitor(writer_engine, source="synthetic", cutoff=issue)[0]["status"] == "insufficient_data"
    )
    with transaction(writer_engine) as conn:
        _load_demand(
            conn,
            [
                DemandRow(t, 30010, t + timedelta(minutes=30), t + timedelta(minutes=35))
                for t in targets(issue)
            ],
        )
    result = monitor(writer_engine, source="synthetic", cutoff=issue + timedelta(days=2))[0]
    assert result["observed"] == 48
    assert result["mae_mw"] == 10
    assert result["bias_mw"] == -10
    assert result["drift"] is True
    promoted = register(
        writer_engine,
        source="synthetic",
        metric="indo",
        candidate=Artifact(model_type="ridge", coefficients=(1, 0, 0, 0, 0)),
        metrics={},
        cutoff=issue,
        run_id="synthetic-pass",
        code_sha=None,
        promote=True,
    )
    rollback(writer_engine, "synthetic", ids["active"])
    assert active_model(writer_engine, "synthetic", "indo")[0] == ids["active"]
    assert promoted["active"] != ids["active"]
    with transaction(writer_engine) as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM ml.forecasts WHERE forecast_run_id=:id"), {"id": run}
            ).scalar_one()
            == 48
        )


def test_atomic_failure_and_lock(writer_engine):
    issue, _ = prepare(writer_engine)

    def fail(conn, cursor, statement, parameters, context, executemany):
        if "INSERT INTO ml.forecasts" in statement:
            raise RuntimeError("injected publication failure")

    event.listen(writer_engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            forecast(writer_engine, source="synthetic", issued_at=issue)
    finally:
        event.remove(writer_engine, "before_cursor_execute", fail)
    with transaction(writer_engine) as conn:
        assert conn.execute(text("SELECT count(*) FROM ml.forecast_runs")).scalar_one() == 0
    with (
        mutation_lock(writer_engine, str(uuid4())),
        pytest.raises(RuntimeError, match="another mutation"),
        mutation_lock(writer_engine, str(uuid4())),
    ):
        pytest.fail("lock allowed overlap")


def test_fixture_batch_and_demand_failure(writer_engine, db_urls, monkeypatch, capsys):
    import argparse

    from pydantic import SecretStr

    import gridcast.jobs.commands as commands
    from gridcast.config import Settings
    from gridcast.jobs.commands import run_job

    issue, _ = prepare(writer_engine)
    monkeypatch.setattr(commands, "utc_now", lambda: issue)
    settings = Settings(
        _env_file=None,
        database_url=SecretStr(db_urls["writer"].render_as_string(hide_password=False)),
    )
    args = argparse.Namespace(
        command="batch", source="synthetic", fixtures=True, invocation_key="batch-slot"
    )
    assert run_job(settings, str(uuid4()), args) == 0
    assert run_job(settings, str(uuid4()), args) == 0
    with transaction(writer_engine) as conn:
        assert conn.execute(text("SELECT count(*) FROM ml.forecast_runs")).scalar_one() == 1
    from types import SimpleNamespace

    monkeypatch.setattr(commands, "run_ingest", lambda *a, **k: SimpleNamespace(status="failed"))
    args.invocation_key = "failed-slot"
    with pytest.raises(RuntimeError, match="demand ingestion failed"):
        run_job(settings, str(uuid4()), args)
    with transaction(writer_engine) as conn:
        assert conn.execute(text("SELECT count(*) FROM ml.forecast_runs")).scalar_one() == 1
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM ops.pipeline_runs WHERE kind='batch' AND status='failed'"
                )
            ).scalar_one()
            == 1
        )
