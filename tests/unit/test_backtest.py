"""Deterministic synthetic replay; holdout labels cannot change calibration."""

from datetime import UTC, datetime, timedelta

import pytest

from gridcast.modeling.backtest import bucket, radius, replay
from gridcast.modeling.model import Artifact


def rows():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        dict(
            target_start=start + timedelta(minutes=30 * i),
            issued_at=(start + timedelta(minutes=30 * i)).replace(hour=0, minute=0)
            - timedelta(microseconds=1),
            demand_mw=30000 + (i % 13) * 10,
            demand_lag_168h_mw=30000,
            local_half_hour=i % 48,
            local_iso_dow=1,
            is_weekend=False,
        )
        for i in range(42 * 48)
    ]


def test_calibration_and_holdout_independence():
    data = rows()
    split = datetime(2026, 1, 29, tzinfo=UTC)
    artifact = Artifact(model_type="seasonal_naive")
    report = replay(data, split, artifact)
    assert report["calibration_samples"] == 28 * 48
    assert report["test_samples"] == 14 * 48
    assert len(report["test"]) == 4
    assert all(r["coverage"] >= 0.95 for r in report["test"])
    assert report["missing"] == 0
    for row in data:
        if row["target_start"] >= split:
            row["demand_mw"] += 10000
    changed = replay(data, split, artifact)
    assert changed["radii_mw"] == report["radii_mw"]
    assert all(r["coverage"] == 0 for r in changed["test"])


def test_sparse_and_nonfinite_rejected():
    with pytest.raises(ValueError):
        radius([1.0] * 199)
    with pytest.raises(ValueError):
        radius([float("nan")] * 200)
    assert radius(list(range(200))) == 190
    assert bucket(rows()[0]) == 0
    assert bucket(rows()[47]) == 3


def test_live_interval_coverage_uses_only_bounded_matches():
    from gridcast.jobs.lifecycle import summarize

    actuals = [
        dict(actual_mw=10, prediction_mw=11, baseline_mw=10, lower_mw=9, upper_mw=12),
        dict(actual_mw=20, prediction_mw=11, baseline_mw=10, lower_mw=9, upper_mw=12),
        dict(actual_mw=None, prediction_mw=11, baseline_mw=10, lower_mw=9, upper_mw=12),
    ]
    result = summarize(actuals, minimum=2, shift_threshold=2, mae_threshold=3000)
    assert result["interval_observed"] == 2
    assert result["interval_coverage"] == 0.5
    assert result["interval_mean_width_mw"] == 3
    assert result["missing"] == 1
