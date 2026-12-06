"""Synthetic historical replay through persisted live interval publication and reader API."""

import argparse
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from gridcast.api.main import create_app
from gridcast.config import Settings
from gridcast.db import transaction
from gridcast.jobs.lifecycle import forecast
from gridcast.modeling.backtest import backtest, run_backtest
from gridcast.modeling.model import Artifact
from gridcast.modeling.registry import register
from gridcast.synthetic import DemandRow, base_demand_mw, half_hours
from gridcast.timeutils import utc_now
from tests.integration.test_modeling import _load_demand

pytestmark = pytest.mark.integration


def test_replay_to_live_interval(writer_engine, reader_engine, db_urls):
    end = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    history = [
        DemandRow(t, base_demand_mw(t), t + timedelta(minutes=30), t + timedelta(minutes=35))
        for t in half_hours(end - timedelta(days=49), end)
    ]
    with transaction(writer_engine) as conn:
        _load_demand(conn, history)
    ids = register(
        writer_engine,
        source="synthetic",
        metric="indo",
        candidate=Artifact(model_type="ridge", coefficients=(1, 0, 0, 0, 0)),
        metrics={},
        cutoff=end,
        run_id="synthetic",
        code_sha=None,
        promote=False,
    )
    run_id = str(uuid4())
    settings = Settings(
        _env_file=None, database_url=db_urls["writer"].render_as_string(hide_password=False)
    )
    assert (
        run_backtest(
            settings,
            run_id,
            argparse.Namespace(source="synthetic", end=end, calibration_days=28, test_days=14),
        )
        == 0
    )
    with transaction(writer_engine, read_only=True) as conn:
        assert conn.execute(text("SELECT count(*) FROM ml.forecasts")).scalar() == 0
    run = forecast(writer_engine, source="synthetic", issued_at=utc_now())
    with TestClient(create_app(Settings(_env_file=None), reader_engine)) as client:
        payload = client.get(f"/v1/forecasts/{run}").json()
        assert payload["interval_calibration_run_id"] == run_id
        assert all(p["lower_mw"] <= p["prediction_mw"] <= p["upper_mw"] for p in payload["points"])
        report = client.get("/v1/backtest/latest?source=synthetic").json()["report"]
        assert report["test_samples"] == 14 * 48
        assert report["model_version_id"] == ids["active"]
    # Retraining invalidates calibration instead of applying another model's bands.
    with transaction(writer_engine) as conn:
        conn.execute(text("UPDATE ml.model_versions SET status='retired' WHERE status='champion'"))
    register(
        writer_engine,
        source="synthetic",
        metric="indo",
        candidate=Artifact(model_type="ridge", coefficients=(1, 0, 0, 0, 0)),
        metrics={},
        cutoff=end,
        run_id="synthetic",
        code_sha=None,
        promote=True,
    )
    with pytest.raises(ValueError, match="overlaps replay"):
        backtest(writer_engine, source="synthetic", end=end, calibration_days=28, test_days=14)
    run = forecast(writer_engine, source="synthetic", issued_at=utc_now())
    with TestClient(create_app(Settings(_env_file=None), reader_engine)) as client:
        assert client.get(f"/v1/forecasts/{run}").json()["points"][0]["lower_mw"] is None
