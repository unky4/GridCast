"""Fixed-alpha Ridge, chronological holdouts, explicit tracking, validation-only gate."""

import argparse
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timedelta
from importlib import resources
from time import perf_counter
from typing import Any

import numpy as np
from sklearn.linear_model import Ridge
from sqlalchemy import Engine, text

from gridcast.config import Settings
from gridcast.db import create_db_engine, transaction
from gridcast.modeling.features import extract
from gridcast.modeling.model import FEATURES, Artifact, assemble
from gridcast.modeling.registry import register
from gridcast.queries import load_sql
from gridcast.timeutils import parse_utc, utc_now


def checkout_sha() -> str | None:
    """Images omit Git and .git; source file hashes still record training provenance."""
    if shutil.which("git") is None:
        return None
    result = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5)
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and len(sha) == 40 else None


def add_train_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("train", help="train fixed Ridge and track validation promotion")
    parser.add_argument("--source", choices=["elexon", "synthetic"], default="elexon")
    parser.add_argument("--end", type=parse_utc, help="exclusive UTC midnight; default today")
    parser.add_argument("--days", type=int, choices=range(42, 366), default=90, metavar="42..365")


def scores(actual: np.ndarray, predicted: np.ndarray, expected: int) -> dict:
    error = predicted - actual
    return {
        "mae_mw": float(np.mean(np.abs(error))),
        "rmse_mw": float(np.sqrt(np.mean(error**2))),
        "bias_mw": float(np.mean(error)),
        "samples": len(error),
        "coverage": len(error) / expected,
    }


def evaluate(rows: list[dict], start: datetime, end: datetime, artifact: Artifact) -> dict:
    common = [
        r
        for r in rows
        if start <= r["target_start"] < end
        and r["demand_mw"] is not None
        and r["demand_lag_168h_mw"] is not None
    ]
    if not common:
        return {
            name: {"mae_mw": None, "rmse_mw": None, "bias_mw": None, "samples": 0, "coverage": 0.0}
            for name in ("ridge", "baseline")
        }
    actual = np.array([float(r["demand_mw"]) for r in common])
    expected = int((end - start).total_seconds() / 1800)
    return {
        name: scores(actual, model.predict(common), expected)
        for name, model in [
            ("ridge", artifact),
            ("baseline", Artifact(model_type="seasonal_naive")),
        ]
    }


def passes_gate(validation: dict) -> bool:
    ridge, baseline = validation["ridge"], validation["baseline"]
    return (
        ridge["coverage"] >= 0.9
        and ridge["samples"] >= 336
        and ridge["mae_mw"] <= baseline["mae_mw"]
    )


def train(
    engine: Engine, *, tracking_uri: str, source: str, end: datetime, days: int, pipeline_id: str
) -> dict[str, Any]:
    import mlflow

    started = perf_counter()
    if end.hour or end.minute or end.second or end.microsecond:
        raise ValueError("end must be UTC midnight")
    if not 42 <= days <= 365 or end > utc_now():
        raise ValueError("invalid training scope")
    start = end - timedelta(days=days)
    validation_start, test_start = end - timedelta(days=28), end - timedelta(days=14)
    cutoff = utc_now()
    rows = extract(
        engine,
        source=source,
        metric="indo",
        start=start,
        end=end,
        cutoff=cutoff,
        issued_at=cutoff,
        retrospective=True,
    )
    fitting = [
        r
        for r in rows
        if r["target_start"] < validation_start
        and r["demand_mw"] is not None
        and r["demand_lag_168h_mw"] is not None
    ]
    if len(fitting) < 336:
        raise ValueError("need at least 336 complete training rows before 28-day holdouts")
    fitted = Ridge(alpha=1.0).fit(assemble(fitting), [float(r["demand_mw"]) for r in fitting])
    artifact = Artifact(
        model_type="ridge", coefficients=tuple(fitted.coef_), intercept=float(fitted.intercept_)
    )
    validation = evaluate(rows, validation_start, test_start, artifact)
    promote = passes_gate(validation)
    test = evaluate(rows, test_start, end, artifact)  # reporting only; gate already frozen
    metrics = {
        "validation": validation,
        "test": test,
        "train_samples": len(fitting),
        "overall_coverage": sum(
            r["demand_mw"] is not None and r["demand_lag_168h_mw"] is not None for r in rows
        )
        / len(rows),
    }
    code_sha = checkout_sha()
    query = str(load_sql("model_features"))
    dataset_hash = hashlib.sha256(
        json.dumps(rows, default=str, sort_keys=True).encode()
    ).hexdigest()
    code_files = {}
    package = resources.files("gridcast")
    for name in (
        "modeling/model.py",
        "modeling/features.py",
        "modeling/train.py",
        "modeling/registry.py",
        "sql/model_features.sql",
    ):
        code_files[name] = hashlib.sha256(package.joinpath(name).read_bytes()).hexdigest()
    params = {
        "alpha": 1.0,
        "features": list(FEATURES),
        "source": source,
        "start": str(start),
        "training_cutoff_exclusive": str(validation_start),
        "test_start": str(test_start),
        "end": str(end),
        "extraction_cutoff": str(cutoff),
        "code_sha": code_sha or "uncommitted",
        "evaluation": "retrospective daily 48-step issuance; ingestion history ignored",
        "dataset_sha256": dataset_hash,
        "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
        "code_content_sha256": hashlib.sha256(
            json.dumps(code_files, sort_keys=True).encode()
        ).hexdigest(),
    }
    metrics["provenance"] = params
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment("gridcast-demand-v1")
    with mlflow.start_run(run_name=f"{source}-ridge", tags={"pipeline_run_id": pipeline_id}) as run:
        mlflow.log_params(params)
        for split, result in [("validation", validation), ("test", test)]:
            for model, values in result.items():
                mlflow.log_metrics(
                    {f"{split}_{model}_{k}": v for k, v in values.items() if v is not None}
                )
        mlflow.log_metrics(
            {"train_samples": len(fitting), "overall_coverage": metrics["overall_coverage"]}
        )
        mlflow.log_dict(code_files, "code_hashes.json")
        mlflow.log_dict(artifact.model_dump(mode="json"), "ridge.json")
        mlflow.log_dict(
            Artifact(model_type="seasonal_naive").model_dump(mode="json"), "baseline.json"
        )
        mlflow.log_dict({"params": params, "metrics": metrics}, "summary.json")
        mlflow.log_text(query, "features.sql")
        ids = register(
            engine,
            source=source,
            metric="indo",
            candidate=artifact,
            metrics=metrics,
            cutoff=validation_start,
            run_id=run.info.run_id,
            code_sha=code_sha,
            promote=promote,
        )
        mlflow.set_tags(
            {**{f"model_version_{k}": str(v) for k, v in ids.items()}, "promoted": str(promote)}
        )
        runtime = perf_counter() - started
        mlflow.log_metric("runtime_seconds", runtime)
        return {
            **ids,
            "mlflow_run_id": run.info.run_id,
            "promoted": promote,
            "runtime_seconds": runtime,
            "metrics": metrics,
        }


def run_train(settings: Settings, run_id: str, args: argparse.Namespace) -> int:
    if not settings.database_url or not settings.mlflow_tracking_uri:
        raise ValueError("DATABASE_URL and explicit MLFLOW_TRACKING_URI are required")
    engine = create_db_engine(settings.database_url)
    try:
        with transaction(engine) as conn:
            conn.execute(
                text(
                    "INSERT INTO ops.pipeline_runs(run_id,kind,started_at,status) "
                    "VALUES (:id,'train',:now,'running')"
                ),
                {"id": run_id, "now": utc_now()},
            )
        try:
            result = train(
                engine,
                tracking_uri=settings.mlflow_tracking_uri,
                source=args.source,
                end=args.end or utc_now().replace(hour=0, minute=0, second=0, microsecond=0),
                days=args.days,
                pipeline_id=run_id,
            )
        except Exception:
            with transaction(engine) as conn:
                conn.execute(
                    text(
                        "UPDATE ops.pipeline_runs SET status='failed', finished_at=:now, "
                        "error_summary='Training failed; see redacted command log' "
                        "WHERE run_id=:id"
                    ),
                    {"id": run_id, "now": utc_now()},
                )
            raise
        with transaction(engine) as conn:
            conn.execute(
                text(
                    "UPDATE ops.pipeline_runs SET status='succeeded', finished_at=:now, "
                    "details=CAST(:details AS jsonb) WHERE run_id=:id"
                ),
                {"id": run_id, "now": utc_now(), "details": json.dumps(result)},
            )
        print(json.dumps(result, indent=2))  # noqa: T201
        return 0
    finally:
        engine.dispose()
