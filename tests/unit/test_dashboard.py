"""Offline synthetic dashboard acceptance checks."""

import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dashboard"))
import client as api  # noqa: E402


def test_transformations():
    points = [
        {"target_start": "2026-01-01T00:00:00Z", "prediction_mw": 30000},
        {"target_start": "2026-01-01T01:00:00Z", "prediction_mw": 40000},
    ]
    frame = api.series(points, "target_start", "prediction_mw")
    assert frame.GW.iloc[0] == 30
    assert frame.GW.isna().sum() == 1
    assert api.peak(points, datetime(2026, 1, 1, tzinfo=UTC)) == points[1]
    assert api.peak(points, datetime(2027, 1, 1, tzinfo=UTC)) is None
    assert api.demand_range(datetime(2026, 1, 2, tzinfo=UTC), 1)["start"].startswith("2026-01-01")
    with pytest.raises(ValueError):
        api.demand_range(datetime.now(UTC), 32)


@pytest.mark.parametrize("code", [404, 503, 500, 200])
def test_http_failures(monkeypatch, code):
    def get(self, *args, **kwargs):
        return httpx.Response(code, request=httpx.Request("GET", "http://test"), text="secret")

    monkeypatch.setattr(httpx.Client, "get", get)
    with pytest.raises(api.ApiError) as error:
        api.fetch("http://test", "/v1/forecasts/latest")
    assert "secret" not in str(error.value)


def test_app_empty_cache_filters_refresh(monkeypatch):
    calls = []

    def fetch(base, path, params):
        calls.append((path, params))
        return {}

    monkeypatch.setattr(api, "fetch", fetch)
    at = AppTest.from_file(ROOT / "dashboard/app.py", default_timeout=15).run()
    assert not at.exception
    assert any("Insufficient data" in x.value for x in at.info)
    count = len(calls)
    at.run()
    assert len(calls) == count
    at.slider[0].set_value(31).run()
    assert len(calls) == count + 1
    demand = calls[-1][1]
    assert datetime.fromisoformat(demand["end"]) - datetime.fromisoformat(
        demand["start"]
    ) == __import__("datetime").timedelta(days=31)
    at.button[0].click().run()
    assert len(calls) >= count + 8
    assert not at.exception


def test_app_unavailable(monkeypatch):
    def fail(*args):
        raise api.ApiError("API warming up or database unavailable. Wait, then press Refresh.")

    monkeypatch.setattr(api, "fetch", fail)
    at = AppTest.from_file(ROOT / "dashboard/app.py", default_timeout=15).run()
    assert not at.exception
    assert any("warming up" in w.value for w in at.warning)


def test_populated_app_matches_api(monkeypatch):
    def fetch(base, path, params):
        if path == "/v1/forecasts/latest":
            return {
                "status": "stale",
                "model_version_id": 7,
                "model_type": "ridge",
                "points": [
                    {
                        "target_start": "2026-01-01T00:00:00Z",
                        "prediction_mw": 35000,
                        "baseline_mw": 30000,
                    }
                ],
            }
        if path == "/v1/demand":
            return {"points": [{"interval_start": "2026-01-01T00:00:00Z", "demand_mw": 34000}]}
        if path == "/v1/metrics":
            return {
                "snapshots": [
                    {
                        "cutoff": "2026-01-02T00:00Z",
                        "window_start": "2026-01-01T00:00Z",
                        "model_version_id": 7,
                        "status": "insufficient_data",
                        "results": {
                            "mae_mw": 1000,
                            "rmse_mw": 1000,
                            "bias_mw": 1000,
                            "observed": 1,
                            "expected": 48,
                            "missing": 47,
                        },
                        "thresholds": {"selection": "latest issuance per target"},
                    }
                ]
            }
        return {}

    monkeypatch.setattr(api, "fetch", fetch)
    at = AppTest.from_file(ROOT / "dashboard/app.py", default_timeout=15)
    at.query_params["source"] = "synthetic"
    at.run()
    assert not at.exception
    assert any("SYNTHETIC" in w.value for w in at.warning)
    assert any(m.label == "MAE (MW)" and m.value == "1,000.0" for m in at.metric)
    matched = at.dataframe[0].value
    assert matched.GW_forecast.iloc[0] == 35
    assert matched.GW_actual.iloc[0] == 34
