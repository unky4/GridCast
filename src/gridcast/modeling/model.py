"""Frozen feature contract and safe JSON prediction (no executable serialization)."""

from typing import Literal, Self

import numpy as np
from pydantic import BaseModel, ConfigDict, FiniteFloat, model_validator

FEATURES = ("demand_lag_168h_mw", "hour_sin", "hour_cos", "weekday", "weekend")


def assemble(rows: list[dict]) -> np.ndarray:
    """Shared training/inference assembly; missing weekly lags explicitly fail."""
    values = []
    for row in rows:
        if row["demand_lag_168h_mw"] is None:
            raise ValueError("weekly lag unavailable; cannot predict this target")
        angle = 2 * np.pi * float(row["local_half_hour"]) / 48
        values.append(
            [
                float(row["demand_lag_168h_mw"]),
                np.sin(angle),
                np.cos(angle),
                float(row["local_iso_dow"]),
                float(row["is_weekend"]),
            ]
        )
    result = np.asarray(values, dtype=float).reshape(-1, len(FEATURES))
    if not np.isfinite(result).all():
        raise ValueError("nonfinite features")
    return result


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    model_type: Literal["ridge", "seasonal_naive"]
    feature_names: tuple[str, ...] = FEATURES
    coefficients: tuple[FiniteFloat, ...] = ()
    intercept: FiniteFloat = 0
    lag_hours: Literal[168] = 168
    missing_policy: Literal["fail"] = "fail"
    preprocessing: Literal["none"] = "none"

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        if self.feature_names != FEATURES:
            raise ValueError("unsupported feature order")
        expected = len(FEATURES) if self.model_type == "ridge" else 0
        if len(self.coefficients) != expected:
            raise ValueError("invalid coefficient count")
        return self

    def predict(self, rows: list[dict]) -> np.ndarray:
        features = assemble(rows)
        if self.model_type == "seasonal_naive":
            return features[:, 0]
        return features @ np.asarray(self.coefficients) + self.intercept
