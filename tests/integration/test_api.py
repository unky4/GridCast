"""HTTP acceptance against real PostgreSQL with labelled synthetic prior-batch fixtures."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from gridcast.api.main import create_app
from gridcast.config import Settings
from gridcast.db import transaction
from gridcast.jobs.lifecycle import forecast
from tests.integration.test_lifecycle import prepare

pytestmark = pytest.mark.integration


@pytest.fixture
def client(reader_engine):
    with TestClient(create_app(Settings(_env_file=None), reader_engine)) as client:
        yield client


def test_empty_and_validation(client):
    assert client.get("/health/live").json() == {"status": "ok"}
    assert client.get("/health/ready").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").json()["paths"]["/v1/demand"]
    assert client.get("/v1/status").json()["status"] == "no_data"
    assert client.get("/v1/forecasts/latest").status_code == 404
    assert client.get(f"/v1/forecasts/{uuid4()}").status_code == 404
    assert client.get("/v1/forecasts/no-uuid").status_code == 422
    assert client.get("/v1/weather/latest").json()["status"] == "no_data"
    assert client.get("/v1/metrics").json()["snapshots"] == []
    assert client.get("/v1/pipeline-runs").json() == {"runs": []}
    for params in (
        {},
        {"start": "2026-01-01", "end": "2026-01-02"},
        {"start": "2026-01-02T00:00Z", "end": "2026-01-01T00:00Z"},
        {"start": "2026-01-01T00:00Z", "end": "2026-02-02T00:00Z"},
    ):
        assert client.get("/v1/demand", params=params).status_code == 422
    for days in (0, 91, "bad"):
        assert client.get("/v1/metrics", params={"days": days}).status_code == 422
    assert client.post("/v1/demand").status_code == 405


def test_forecast_matches_committed_batch(client, writer_engine):
    issue, ids = prepare(writer_engine)
    run = forecast(writer_engine, source="synthetic", issued_at=issue)
    runs = client.get("/v1/pipeline-runs").json()["runs"]
    assert all(set(r) == {"run_id", "kind", "started_at", "finished_at", "status"} for r in runs)
    response = client.get("/v1/forecasts/latest?source=synthetic")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["forecast_run_id"] == str(run)
    assert payload["model_version_id"] == ids["active"]
    assert payload["status"] == "stale"
    assert payload["unit"] == "MW"
    assert len(payload["points"]) == 48
    assert payload["issued_at"].endswith("Z")
    with transaction(writer_engine) as conn:
        db = conn.execute(
            text("""
SELECT target_start, prediction_mw FROM ml.forecasts
WHERE forecast_run_id=:id ORDER BY target_start"""),
            {"id": run},
        ).all()
    assert [p["prediction_mw"] for p in payload["points"]] == [float(r.prediction_mw) for r in db]
    assert client.get(f"/v1/forecasts/{run}").json() == payload
    demand = client.get(
        "/v1/demand",
        params={
            "source": "synthetic",
            "start": "2026-08-25T00:00Z",
            "end": "2026-08-27T00:00Z",
        },
    ).json()
    assert len(demand["points"]) == 48
    assert demand["unit"] == "MW"
    assert client.get("/v1/status?source=synthetic").json()["status"] == "stale"


def test_db_failure_and_no_secret_errors(client, reader_engine):
    def fail(*args):
        raise DBAPIError("secret SQL", {}, Exception("secret-password"))

    event.listen(reader_engine, "before_cursor_execute", fail)
    try:
        assert client.get("/health/live").status_code == 200
        for route in ("/health/ready", "/v1/status", "/v1/metrics"):
            response = client.get(route)
            assert response.status_code == 503
            assert "secret" not in response.text
            assert response.json()["detail"]["request_id"] == response.headers["X-Request-ID"]
    finally:
        event.remove(reader_engine, "before_cursor_execute", fail)


def test_reader_grants_without_readonly_guard(reader_engine):
    # Turning off the session's default verifies GRANT denial, not merely transaction mode.
    with reader_engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ WRITE"))
        with pytest.raises(DBAPIError):
            conn.execute(text("DELETE FROM ml.forecasts"))
        conn.rollback()
    with transaction(reader_engine) as conn:
        assert conn.execute(text("SELECT count(*) FROM analytics.monitoring_history")).scalar() == 0
        with pytest.raises(DBAPIError):
            conn.execute(text("SELECT * FROM ml.monitoring_results"))


def test_demand_maximum_range(client, writer_engine):
    from datetime import timedelta

    from gridcast.synthetic import DemandRow
    from gridcast.timeutils import parse_utc
    from tests.integration.test_modeling import _load_demand

    start = parse_utc("2026-01-01T00:00Z")
    with transaction(writer_engine) as conn:
        _load_demand(
            conn,
            [
                DemandRow(
                    start + timedelta(minutes=30 * i),
                    30000,
                    start + timedelta(days=32),
                    start + timedelta(days=32),
                )
                for i in range(1489)
            ],
        )
    response = client.get(
        "/v1/demand",
        params={
            "source": "synthetic",
            "start": start.isoformat(),
            "end": (start + timedelta(days=31)).isoformat(),
        },
    )
    assert response.status_code == 200
    assert len(response.json()["points"]) == 1488


def test_monitoring_preserves_insufficient_data(client, writer_engine):
    from datetime import UTC, datetime

    from gridcast.jobs.lifecycle import monitor

    issue, ids = prepare(writer_engine)
    forecast(writer_engine, source="synthetic", issued_at=issue)
    monitor(writer_engine, source="synthetic", cutoff=datetime.now(UTC))
    response = client.get("/v1/metrics?source=synthetic&days=90")
    assert response.status_code == 200
    snapshots = response.json()["snapshots"]
    assert snapshots
    assert snapshots[0]["status"] == "insufficient_data"
    assert snapshots[0]["model_version_id"] == ids["active"]
    assert snapshots[0]["results"]["mae_mw"] is None
