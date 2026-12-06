"""Deterministic SYNTHETIC checks of the feature/artifact and validation contracts."""

import numpy as np
import pytest
from pydantic import ValidationError
from sklearn.linear_model import Ridge

from gridcast.modeling.model import FEATURES, Artifact, assemble
from gridcast.modeling.train import evaluate, passes_gate, scores
from gridcast.timeutils import parse_utc


def rows():
    return [
        dict(
            demand_lag_168h_mw=25000 + i * 10,
            local_half_hour=i % 48,
            local_iso_dow=1 + i % 7,
            is_weekend=i % 7 >= 5,
        )
        for i in range(100)
    ]


def test_json_sklearn_parity():
    data = rows()
    x = assemble(data)
    y = 100 + x[:, 0] * 0.9 + 20 * x[:, 1] - 30 * x[:, 4]
    fitted = Ridge(alpha=1).fit(x, y)
    artifact = Artifact(
        model_type="ridge", coefficients=tuple(fitted.coef_), intercept=float(fitted.intercept_)
    )
    loaded = Artifact.model_validate_json(artifact.model_dump_json())
    np.testing.assert_allclose(loaded.predict(data), fitted.predict(x), atol=1e-9)
    np.testing.assert_array_equal(Artifact(model_type="seasonal_naive").predict(data), x[:, 0])


@pytest.mark.parametrize(
    "change",
    [
        dict(schema_version=2),
        dict(coefficients=[1]),
        dict(feature_names=list(reversed(FEATURES))),
        dict(intercept=float("nan")),
        dict(preprocessing="unknown"),
        dict(unexpected=True),
    ],
)
def test_invalid_artifact(change):
    with pytest.raises(ValidationError):
        Artifact.model_validate({"model_type": "ridge", "coefficients": [0] * 5, **change})


def test_missing_features_fail():
    with pytest.raises(ValueError, match="weekly lag"):
        assemble([{**rows()[0], "demand_lag_168h_mw": None}])


def test_gate_and_metrics():
    good = {"mae_mw": 10, "coverage": 0.95, "samples": 600}
    assert passes_gate({"ridge": good, "baseline": good})
    for bad in [dict(mae_mw=11), dict(coverage=0.89), dict(samples=335)]:
        assert not passes_gate({"ridge": {**good, **bad}, "baseline": good})
    assert scores(np.array([10.0, 20.0]), np.array([12.0, 18.0]), 4) == {
        "mae_mw": 2.0,
        "rmse_mw": 2.0,
        "bias_mw": 0.0,
        "samples": 2,
        "coverage": 0.5,
    }


def test_no_evaluation_coverage_is_not_zero_error():
    metrics = evaluate(
        [],
        parse_utc("2026-01-01T00:00:00Z"),
        parse_utc("2026-01-15T00:00:00Z"),
        Artifact(model_type="ridge", coefficients=(0,) * 5),
    )
    assert metrics["ridge"]["mae_mw"] is None
    assert metrics["baseline"]["samples"] == 0
    assert not passes_gate(metrics)
