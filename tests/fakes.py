"""Test doubles for the source APIs (SYNTHETIC values in the verified real JSON shapes).

``ScriptedTransport`` answers requests from a per-path script: each entry is an
``httpx.Response``, an exception to raise (e.g. ``httpx.ReadTimeout``) or a callable
``request -> Response``. The last entry repeats, so ``[500]`` means "always 500". Every
request is recorded, so tests can assert how many attempts were made.
"""

import json
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

import httpx

_HALF = timedelta(minutes=30)
_HOUR = timedelta(hours=1)

ScriptEntry = httpx.Response | Exception | Callable[[httpx.Request], httpx.Response] | int


def json_response(payload: Any, status: int = 200, headers: dict[str, str] | None = None):
    return httpx.Response(
        status,
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )


class FixedClock:
    """A clock tests can move forward explicitly."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class ScriptedTransport(httpx.MockTransport):
    def __init__(
        self,
        scripts: dict[str, Sequence[ScriptEntry]],
        default: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        self.scripts = {path: list(entries) for path, entries in scripts.items()}
        self.default = default
        self.requests: list[httpx.Request] = []
        super().__init__(self._handle)

    def calls(self, suffix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith(suffix)]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = next((k for k in self.scripts if request.url.path.endswith(k)), None)
        if key is None:
            if self.default is not None:
                return self.default(request)
            return httpx.Response(404, content=b'{"message":"not scripted"}')
        entries = self.scripts[key]
        entry = entries.pop(0) if len(entries) > 1 else entries[0]
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, int):
            return httpx.Response(entry, content=b'{"error":"scripted"}')
        if isinstance(entry, httpx.Response):
            return entry
        return entry(request)


def elexon_row(
    start: str,
    period: int,
    settlement_date: str,
    value: Any = 25_000,
    publish: str | None = "default",
) -> dict[str, Any]:
    """One /demand/outturn row in the real field layout (values are synthetic)."""
    if publish == "default":
        start_dt = datetime.fromisoformat(start)
        publish = (start_dt + _HALF).isoformat().replace("+00:00", "Z")
    return {
        "publishTime": publish,
        "startTime": start,
        "settlementDate": settlement_date,
        "settlementPeriod": period,
        "initialDemandOutturn": value,
        "initialTransmissionSystemDemandOutturn": None if value is None else 30_000,
    }


def elexon_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"metadata": {"datasets": ["INDO", "ITSDO"]}, "data": rows}


def open_meteo_payload(
    hours: int = 48,
    *,
    start: str = "2026-12-06T00:00",
    latitude: float = 51.51147,
    longitude: float = -0.13078308,
) -> dict[str, Any]:
    """Real Open-Meteo layout (latitude/longitude snapped to a grid cell), synthetic values."""
    first = datetime.fromisoformat(start)
    times = [(first + _HOUR * h).strftime("%Y-%m-%dT%H:%M") for h in range(hours)]
    return {
        "latitude": latitude,
        "longitude": longitude,
        "generationtime_ms": 0.08,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 16.0,
        "hourly_units": {
            "time": "iso8601",
            "temperature_2m": "°C",
            "wind_speed_10m": "km/h",
            "relative_humidity_2m": "%",
        },
        "hourly": {
            "time": times,
            "temperature_2m": [9.0 + 0.1 * h for h in range(hours)],
            "wind_speed_10m": [4.0] * hours,
            "relative_humidity_2m": [87] * hours,
        },
    }
