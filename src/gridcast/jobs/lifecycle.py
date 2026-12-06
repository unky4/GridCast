"""Atomic inference and bounded, reconciled monitoring. No model fitting here."""

import json
from datetime import datetime, timedelta
from uuid import uuid4

import numpy as np
from sqlalchemy import Engine, text

from gridcast.db import transaction
from gridcast.modeling.backtest import latest_report
from gridcast.modeling.features import extract
from gridcast.modeling.model import Artifact
from gridcast.modeling.registry import active_model


def targets(issued_at: datetime) -> list[datetime]:
    if issued_at.tzinfo is None or issued_at.utcoffset() != timedelta(0):
        raise ValueError("issuance must be aware UTC")
    first = (
        issued_at.replace(second=0, microsecond=0)
        - timedelta(minutes=issued_at.minute % 30)
        + timedelta(minutes=30)
    )
    return [first + timedelta(minutes=30 * i) for i in range(48)]


def forecast(
    engine: Engine,
    *,
    source: str,
    issued_at: datetime,
    invocation_key: str | None = None,
    pipeline_id: str | None = None,
) -> str:
    times = targets(issued_at)
    with transaction(engine, read_only=True) as conn:
        if invocation_key:
            old = conn.execute(
                text(
                    """
SELECT forecast_run_id, source FROM ml.forecast_runs WHERE
invocation_key=:key
"""
                ),
                {"key": invocation_key},
            ).first()
            if old:
                if old.source != source:
                    raise ValueError("invocation key belongs to another series")
                return str(old.forecast_run_id)
    version, artifact = active_model(engine, source, "indo")
    rows = extract(
        engine,
        source=source,
        metric="indo",
        start=times[0],
        end=times[-1] + timedelta(minutes=30),
        cutoff=issued_at,
        issued_at=issued_at,
        retrospective=False,
    )
    if [r["target_start"] for r in rows] != times:
        raise ValueError("incomplete or unordered horizon")
    prediction = artifact.predict(rows)
    baseline = Artifact(model_type="seasonal_naive").predict(rows)
    if any(
        not np.isfinite(a).all() or (a < 0).any() or (a > 100000).any()
        for a in (prediction, baseline)
    ):
        raise ValueError("predictions outside finite physical bounds; no clipping")
    run = str(uuid4())
    with transaction(engine, statement_timeout_ms=30000) as conn:
        calibration = latest_report(conn, source, version, issued_at)
        widths = calibration["radii_mw"] if calibration else None
        conn.execute(
            text("""
INSERT INTO ml.forecast_runs
(forecast_run_id,pipeline_run_id,model_version_id,source,metric,issued_at,status,invocation_key,
interval_calibration_run_id)
VALUES (:id,:pipeline,:version,:source,'indo',:issue,'running',:key,:calibration)
"""),
            dict(
                id=run,
                pipeline=pipeline_id,
                version=version,
                source=source,
                issue=issued_at,
                key=invocation_key,
                calibration=calibration["calibration_run_id"] if calibration else None,
            ),
        )
        conn.execute(
            text("""
INSERT INTO ml.forecasts
(forecast_run_id,issued_at,target_start,horizon_step,prediction_mw,baseline_mw,lower_mw,upper_mw)
VALUES (:id,:issue,:target,:step,:prediction,:baseline,:lower,:upper)
"""),
            [
                dict(
                    id=run,
                    issue=issued_at,
                    target=t,
                    step=i + 1,
                    prediction=float(prediction[i]),
                    baseline=float(baseline[i]),
                    lower=float(prediction[i]) - widths[i // 12] if widths else None,
                    upper=float(prediction[i]) + widths[i // 12] if widths else None,
                )
                for i, t in enumerate(times)
            ],
        )
        conn.execute(
            text(
                """
UPDATE ml.forecast_runs SET status='completed',finished_at=now() WHERE
forecast_run_id=:id
"""
            ),
            {"id": run},
        )
    return run


def summarize(
    rows: list[dict], *, minimum: int, shift_threshold: float, mae_threshold: float
) -> dict:
    matched = [r for r in rows if r["actual_mw"] is not None]
    result = dict(
        expected=len(rows),
        observed=len(matched),
        missing=len(rows) - len(matched),
        mae_mw=None,
        rmse_mw=None,
        bias_mw=None,
        standardized_shift=None,
        drift=False,
        status="insufficient_data",
    )
    if not matched:
        return result
    actual = np.array([float(r["actual_mw"]) for r in matched])
    reference = np.array([float(r["baseline_mw"]) for r in matched])
    error = np.array([float(r["prediction_mw"]) for r in matched]) - actual
    result.update(
        mae_mw=float(np.abs(error).mean()),
        rmse_mw=float(np.sqrt((error**2).mean())),
        bias_mw=float(error.mean()),
    )
    bounded = [
        r for r in matched if r.get("lower_mw") is not None and r.get("upper_mw") is not None
    ]
    result.update(
        interval_observed=len(bounded),
        interval_coverage=(
            sum(
                float(r["lower_mw"]) <= float(r["actual_mw"]) <= float(r["upper_mw"])
                for r in bounded
            )
            / len(bounded)
            if bounded
            else None
        ),
        interval_mean_width_mw=(
            float(np.mean([float(r["upper_mw"]) - float(r["lower_mw"]) for r in bounded]))
            if bounded
            else None
        ),
    )
    if len(matched) >= minimum:
        delta = abs(float(actual.mean() - reference.mean()))
        std = float(reference.std())
        # Constant reference: any nonzero shift is advisory; JSON never contains infinity.
        shift = delta / std if std > 0 else None
        drift = shift > shift_threshold if shift is not None else delta > 0
        result.update(
            standardized_shift=shift,
            drift=bool(drift),
            status="advisory" if drift or result["mae_mw"] > mae_threshold else "ok",
        )
    return result


def monitor(
    engine: Engine,
    *,
    source: str,
    cutoff: datetime,
    days: int = 7,
    grace_minutes: int = 120,
    minimum: int = 48,
    shift_threshold: float = 2,
    mae_threshold: float = 3000,
    pipeline_id: str | None = None,
) -> list[dict]:
    if (
        not 1 <= days <= 90
        or not 0 <= grace_minutes <= 1440
        or minimum < 2
        or shift_threshold <= 0
        or mae_threshold <= 0
    ):
        raise ValueError("invalid monitoring thresholds/window")
    end = cutoff - timedelta(minutes=grace_minutes)
    start = end - timedelta(days=days)
    thresholds = dict(
        version=1,
        minimum=minimum,
        grace_minutes=grace_minutes,
        shift_threshold=shift_threshold,
        mae_threshold=mae_threshold,
        selection="latest issuance per target",
        actuals="latest reconciled at evaluation",
    )
    with transaction(engine, statement_timeout_ms=30000) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                text("""
WITH selected AS ( SELECT DISTINCT ON (target_start) * FROM
analytics.forecasts_published WHERE source=:source AND metric='indo' AND
target_start>=:start AND target_start<:end AND issued_at<=:cutoff ORDER BY
target_start, issued_at DESC, forecast_run_id) SELECT s.*, a.demand_mw AS
actual_mw FROM selected s LEFT JOIN analytics.demand_latest a ON
a.source=s.source AND a.metric=s.metric AND a.interval_start=s.target_start
AND a.first_seen_at<=:cutoff AND (a.published_at IS NULL OR
a.published_at<=:cutoff)
"""),
                dict(source=source, start=start, end=end, cutoff=cutoff),
            ).mappings()
        ]
        versions = {r["model_version_id"] for r in rows}
        if not versions:
            versions = set(
                conn.execute(
                    text(
                        """
SELECT model_version_id FROM ml.model_versions WHERE source=:source AND
metric='indo' AND status='champion'
"""
                    ),
                    {"source": source},
                ).scalars()
            )
        freshness = conn.execute(
            text(
                """
SELECT max(interval_start) FROM analytics.demand_latest WHERE source=:source
AND metric='indo' AND first_seen_at<=:cutoff
"""
            ),
            dict(source=source, cutoff=cutoff),
        ).scalar_one()
        output = []
        for version in sorted(versions):
            result = summarize(
                [r for r in rows if r["model_version_id"] == version],
                minimum=minimum,
                shift_threshold=shift_threshold,
                mae_threshold=mae_threshold,
            )
            result.update(
                model_version_id=version,
                stale=freshness is None or cutoff - freshness > timedelta(hours=6),
                latest_interval=str(freshness) if freshness else None,
            )
            conn.execute(
                text("""
INSERT INTO ml.monitoring_results
(pipeline_run_id,model_version_id,cutoff,window_start,status,results,thresholds)
VALUES (:pipeline,:version,:cutoff,:start,:status,CAST(:result AS
jsonb),CAST(:thresholds AS jsonb))
"""),
                dict(
                    pipeline=pipeline_id,
                    version=version,
                    cutoff=cutoff,
                    start=start,
                    status=result["status"],
                    result=json.dumps(result, allow_nan=False),
                    thresholds=json.dumps(thresholds),
                ),
            )
            output.append(result)
        return output
