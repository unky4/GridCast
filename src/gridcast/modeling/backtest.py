"""Frozen-model retrospective replay; never writes simulated rows to live forecasts."""

import argparse
import hashlib
import json
import math
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import Connection, Engine, text

from gridcast.config import Settings
from gridcast.db import create_db_engine, transaction
from gridcast.ingestion.load import finish_run, start_run
from gridcast.modeling.features import extract
from gridcast.modeling.model import Artifact
from gridcast.modeling.registry import active_model
from gridcast.timeutils import parse_utc, utc_now


def add_backtest_parser(commands: argparse._SubParsersAction) -> None:
    p = commands.add_parser("backtest", help="retrospective replay and nominal 95%% intervals")
    p.add_argument("--source", choices=["elexon", "synthetic"], default="elexon")
    p.add_argument("--end", type=parse_utc, help="exclusive UTC midnight; default today")
    p.add_argument("--calibration-days", type=int, default=28)
    p.add_argument("--test-days", type=int, default=14)


def radius(errors: list[float]) -> float:
    """Finite-sample 95% absolute-residual order statistic; minimum 200 per bucket."""
    if len(errors) < 200 or not np.isfinite(errors).all():
        raise ValueError("need at least 200 finite calibration errors per six-hour lead bucket")
    rank = math.ceil((len(errors) + 1) * 0.95)
    return float(np.sort(np.abs(errors))[rank - 1])


def bucket(row: dict) -> int:
    lead = (row["target_start"] - row["issued_at"]).total_seconds() / 3600
    return min(3, max(0, int(lead // 6)))


def summarize_split(rows: list[dict], predicted: np.ndarray, radii: list[float]) -> list[dict]:
    result = []
    for b in range(4):
        pairs = [(r, float(p)) for r, p in zip(rows, predicted, strict=True) if bucket(r) == b]
        errors = np.array([p - float(r["demand_mw"]) for r, p in pairs])
        result.append(
            dict(
                lead_hours=f"{6 * b}–{6 * (b + 1)}",
                samples=len(errors),
                mae_mw=float(np.abs(errors).mean()) if len(errors) else None,
                rmse_mw=float(np.sqrt((errors**2).mean())) if len(errors) else None,
                bias_mw=float(errors.mean()) if len(errors) else None,
                coverage=float((np.abs(errors) <= radii[b]).mean()) if len(errors) else None,
                width_mw=2 * radii[b],
            )
        )
    return result


def replay(rows: list[dict], split: datetime, artifact: Artifact) -> dict:
    """Targets after split cannot influence calibrated widths."""
    complete = [
        r for r in rows if r["demand_mw"] is not None and r["demand_lag_168h_mw"] is not None
    ]
    calibration = [r for r in complete if r["target_start"] < split]
    test = [r for r in complete if r["target_start"] >= split]
    if not test:
        raise ValueError("no complete held-out test outcomes")
    cp, tp = artifact.predict(calibration), artifact.predict(test)
    if any(not np.isfinite(p).all() or (p < 0).any() or (p > 100000).any() for p in (cp, tp)):
        raise ValueError("replay predictions outside physical bounds")
    widths = [
        radius(
            [
                float(p) - float(r["demand_mw"])
                for r, p in zip(calibration, cp, strict=True)
                if bucket(r) == b
            ]
        )
        for b in range(4)
    ]
    return dict(
        radii_mw=widths,
        calibration_samples=len(calibration),
        test_samples=len(test),
        expected=len(rows),
        missing=len(rows) - len(complete),
        calibration=summarize_split(calibration, cp, widths),
        test=summarize_split(test, tp, widths),
    )


def backtest(
    engine: Engine, *, source: str, end: datetime, calibration_days: int, test_days: int
) -> dict:
    if (
        end.tzinfo is None
        or end.utcoffset() != timedelta(0)
        or any((end.hour, end.minute, end.second, end.microsecond))
    ):
        raise ValueError("end must be aware UTC midnight")
    if not 21 <= calibration_days <= 90 or not 7 <= test_days <= 90 or end > utc_now():
        raise ValueError("calibration must be 21–90 days, test 7–90 days, end not future")
    split = end - timedelta(days=test_days)
    start = split - timedelta(days=calibration_days)
    version, artifact = active_model(engine, source, "indo")
    with transaction(engine, read_only=True) as conn:
        model = conn.execute(
            text(
                "SELECT training_cutoff, metrics FROM ml.model_versions WHERE model_version_id=:v"
            ),
            {"v": version},
        ).one()
    if artifact.model_type == "ridge":
        selection_end = model.metrics.get("provenance", {}).get("test_start")
        if not selection_end or datetime.fromisoformat(selection_end) > start:
            raise ValueError(
                "Ridge training/selection overlaps replay: train with --end at least "
                "14 days before calibration starts, then retry"
            )
        if model.training_cutoff is None or model.training_cutoff > start:
            raise ValueError("model training cutoff overlaps replay")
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
    result = replay(rows, split, artifact)
    # Fail rather than publish apparently useful intervals on sparse history.
    if (
        result["calibration_samples"] < calibration_days * 48 * 0.9
        or result["test_samples"] < test_days * 48 * 0.9
    ):
        raise ValueError("less than 90% complete replay history; backfill missing demand first")
    return dict(
        result,
        source=source,
        model_version_id=version,
        model_type=artifact.model_type,
        calibration_start=start.isoformat(),
        test_start=split.isoformat(),
        end=end.isoformat(),
        nominal_coverage=0.95,
        method="absolute residual order statistic by 6h lead",
        evaluation="retrospective frozen model; daily 48-step issuances; ingestion history ignored",
        caveat="Revised backfill and serial dependence: nominal 95%, not guaranteed coverage. "
        "Daily replay lead buckets may differ from intraday live issuances.",
        dataset_sha256=hashlib.sha256(
            json.dumps(rows, default=str, sort_keys=True).encode()
        ).hexdigest(),
    )


def latest_report(conn: Connection, source: str, version: int, issued_at: datetime) -> dict | None:
    found = conn.execute(
        text("""SELECT report || jsonb_build_object('calibration_run_id',run_id)
FROM analytics.backtest_reports
WHERE source=:source AND model_version_id=:v AND finished_at<=:issue
AND finished_at>=:issue-interval '30 days'
ORDER BY finished_at DESC, run_id DESC LIMIT 1"""),
        dict(source=source, v=version, issue=issued_at),
    ).scalar_one_or_none()
    return found


def run_backtest(settings: Settings, run_id: str, args: argparse.Namespace) -> int:
    if not settings.database_url:
        raise ValueError("DATABASE_URL required")
    engine = create_db_engine(settings.database_url)
    start_run(engine, run_id=run_id, kind="backtest", started_at=utc_now())
    try:
        report = backtest(
            engine,
            source=args.source,
            end=args.end or utc_now().replace(hour=0, minute=0, second=0, microsecond=0),
            calibration_days=args.calibration_days,
            test_days=args.test_days,
        )
        finish_run(
            engine,
            run_id=run_id,
            status="succeeded",
            rows_read=report["expected"],
            rows_written=0,
            rows_rejected=report["missing"],
            watermark=None,
            details=report,
            error_summary=None,
        )
        print(json.dumps(report, indent=2))  # noqa: T201
        return 0
    except Exception:
        finish_run(
            engine,
            run_id=run_id,
            status="failed",
            rows_read=0,
            rows_written=0,
            rows_rejected=0,
            watermark=None,
            details={},
            error_summary="Backtest failed",
        )
        raise
    finally:
        engine.dispose()
