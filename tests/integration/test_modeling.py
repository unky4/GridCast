"""Real PostgreSQL training/registry checks using SYNTHETIC history only."""

import json
from datetime import timedelta
from uuid import uuid4

import mlflow
import numpy as np
import pytest
from sqlalchemy import text

from gridcast.db import transaction
from gridcast.modeling.features import extract
from gridcast.modeling.model import Artifact
from gridcast.modeling.registry import active_model, register
from gridcast.modeling.train import train
from gridcast.queries import load_sql
from gridcast.synthetic import DemandRow, _insert_run, base_demand_mw, demand_payload, half_hours
from gridcast.timeutils import parse_utc

pytestmark = pytest.mark.integration


def _load_demand(conn, rows):
    run_id = uuid4()
    _insert_run(conn, run_id, parse_utc("2026-12-01T00:00:00Z"))
    conn.execute(
        load_sql("upsert_demand_versions"),
        {"rows": json.dumps(demand_payload(rows)), "run_id": run_id},
    )


def test_training_restart_and_tracking(writer_engine, tmp_path):
    start = parse_utc("2026-06-01T00:00:00Z")
    end = start + timedelta(days=90)
    history = [
        DemandRow(t, base_demand_mw(t), t + timedelta(minutes=30), t + timedelta(minutes=35))
        for t in half_hours(start - timedelta(days=7), end)
    ]
    with transaction(writer_engine) as conn:
        _load_demand(conn, history)
    uri = f"sqlite:///{tmp_path}/tracking.db"
    result = train(
        writer_engine,
        tracking_uri=uri,
        source="synthetic",
        end=end,
        days=90,
        pipeline_id=str(uuid4()),
    )
    version, model = active_model(writer_engine, "synthetic", "indo")
    assert version == result["active"]
    assert result["metrics"]["validation"]["ridge"]["samples"] == 672
    client = mlflow.MlflowClient(tracking_uri=uri)
    run = client.get_run(result["mlflow_run_id"])
    assert run.info.status == "FINISHED"
    assert (
        run.data.metrics["validation_ridge_mae_mw"]
        == result["metrics"]["validation"]["ridge"]["mae_mw"]
    )
    assert run.data.params["training_cutoff_exclusive"] < run.data.params["test_start"]
    with transaction(writer_engine) as conn:
        stored = conn.execute(
            text("SELECT payload, mlflow_run_id FROM ml.model_versions WHERE model_version_id=:id"),
            {"id": version},
        ).one()
    assert stored[1] == result["mlflow_run_id"]
    reloaded = Artifact.model_validate_json(json.dumps(stored[0]))
    data = extract(
        writer_engine,
        source="synthetic",
        metric="indo",
        start=end,
        end=end + timedelta(days=1),
        cutoff=end,
        issued_at=end - timedelta(microseconds=1),
        retrospective=False,
    )
    np.testing.assert_allclose(model.predict(data), reloaded.predict(data))
    rejected = register(
        writer_engine,
        source="synthetic",
        metric="indo",
        candidate=Artifact(model_type="ridge", coefficients=(0,) * 5),
        metrics={},
        cutoff=start,
        run_id="rejected",
        code_sha=None,
        promote=False,
    )
    assert rejected["active"] == version
    assert active_model(writer_engine, "synthetic", "indo")[0] == version

    # Changing only held-out labels must change reporting, never fit or promotion.
    with transaction(writer_engine) as conn:
        conn.execute(
            text(
                "UPDATE core.demand_versions SET demand_mw=demand_mw+4000 "
                "WHERE interval_start>=:test_start"
            ),
            {"test_start": end - timedelta(days=14)},
        )
    second = train(
        writer_engine,
        tracking_uri=uri,
        source="synthetic",
        end=end,
        days=90,
        pipeline_id=str(uuid4()),
    )
    assert second["promoted"] == result["promoted"]
    assert second["metrics"]["validation"] == result["metrics"]["validation"]
    assert second["metrics"]["test"] != result["metrics"]["test"]
    with transaction(writer_engine) as conn:
        candidate_payloads = (
            conn.execute(
                text(
                    "SELECT payload FROM ml.model_versions WHERE model_type='ridge' "
                    "AND mlflow_run_id IN (:first, :second) ORDER BY model_version_id"
                ),
                {"first": result["mlflow_run_id"], "second": second["mlflow_run_id"]},
            )
            .scalars()
            .all()
        )
    assert candidate_payloads[0] == candidate_payloads[1]


def test_initial_baseline_fallback(writer_engine):
    ids = register(
        writer_engine,
        source="synthetic",
        metric="indo",
        candidate=Artifact(model_type="ridge", coefficients=(0,) * 5),
        metrics={},
        cutoff=None,
        run_id="test",
        code_sha=None,
        promote=False,
    )
    assert active_model(writer_engine, "synthetic", "indo")[0] == ids["baseline"]
    # Failure after retiring the old champion must roll back the whole transaction.
    with pytest.raises(ValueError):
        register(
            writer_engine,
            source="synthetic",
            metric="indo",
            candidate=Artifact(model_type="ridge", coefficients=(0,) * 5),
            metrics={"bad": float("nan")},
            cutoff=None,
            run_id="failed-promotion",
            code_sha=None,
            promote=True,
        )
    assert active_model(writer_engine, "synthetic", "indo")[0] == ids["baseline"]


def test_live_availability_and_exact_lag(writer_engine):
    target = parse_utc("2026-07-01T00:00:00Z")
    lag = target - timedelta(hours=168)
    with transaction(writer_engine) as conn:
        _load_demand(
            conn, [DemandRow(lag, 30000, lag + timedelta(hours=1), target + timedelta(hours=1))]
        )
    params = dict(
        source="synthetic",
        metric="indo",
        start=target,
        end=target + timedelta(hours=24),
        cutoff=target + timedelta(days=1),
        issued_at=target - timedelta(microseconds=1),
    )
    live = extract(writer_engine, **params, retrospective=False)
    retro = extract(writer_engine, **params, retrospective=True)
    assert live[0]["demand_lag_168h_mw"] is None
    assert float(retro[0]["demand_lag_168h_mw"]) == 30000
    assert retro[1]["demand_lag_168h_mw"] is None
    with transaction(writer_engine) as conn:
        conn.execute(
            text("UPDATE core.demand_versions SET published_at=:p"),
            {"p": target + timedelta(hours=1)},
        )
    assert extract(writer_engine, **params, retrospective=True)[0]["demand_lag_168h_mw"] is None
