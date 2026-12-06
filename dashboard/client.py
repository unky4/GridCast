"""Bounded HTTP consumer and pure display transformations; no backend imports."""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pandas as pd


class ApiError(Exception):
    """Safe operator-facing failure without URLs or response bodies."""


def fetch(base: str, path: str, params: dict | None = None) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=httpx.Timeout(20, connect=5), follow_redirects=False) as client:
            response = client.get(base.rstrip("/") + path, params=params)
        if response.status_code == 404:
            raise ApiError("No published forecast yet; run the forecast pipeline first.")
        if response.status_code == 503:
            raise ApiError("API warming up or database unavailable. Wait, then press Refresh.")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError
        return payload
    except (httpx.HTTPError, ValueError) as from_error:
        raise ApiError(
            "API unavailable or invalid response. Check the API service, then Refresh."
        ) from from_error


def demand_range(end: datetime, days: int) -> dict[str, str]:
    if not 1 <= days <= 31:
        raise ValueError("Demand lookback must be 1–31 days")
    return {"start": (end - timedelta(days=days)).isoformat(), "end": end.isoformat()}


def series(points: list[dict], time_key: str, value_key: str) -> pd.DataFrame:
    if not points:
        return pd.DataFrame(columns=["UTC", "GW"])
    frame = pd.DataFrame(points)
    frame["UTC"] = pd.to_datetime(frame[time_key], utc=True)
    frame["GW"] = frame[value_key] / 1000
    # Reindex to expose missing half-hours as gaps, never interpolate or fill with zero.
    return frame.set_index("UTC")[["GW"]].sort_index().asfreq("30min").reset_index()


def peak(points: list[dict], now: datetime) -> dict | None:
    future = [
        p
        for p in points
        if now
        < datetime.fromisoformat(p["target_start"].replace("Z", "+00:00"))
        <= now + timedelta(hours=24)
    ]
    return max(future, key=lambda p: p["prediction_mw"]) if future else None


def now_utc() -> datetime:
    return datetime.now(UTC)
