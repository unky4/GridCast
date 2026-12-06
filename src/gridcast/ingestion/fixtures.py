"""SYNTHETIC offline stand-ins for the Elexon and Open-Meteo APIs (``--fixtures`` runs, tests).

Nothing here is real data. The fake APIs answer with the same JSON *shape* as the real
endpoints (verified samples, 2026-12-06) but with formula-generated values, so the full
extract -> validate -> load path can run without network access. Fixture runs always load
under ``source = 'synthetic'``, never ``elexon`` / ``open_meteo``.

Deliberate quirks, so fixture runs exercise the edge cases:

- one missing interval (settlement period 20) on every settlement date whose ordinal is
  divisible by 5, so gaps are visible;
- intervals that have not ended yet (relative to the injected clock) are not returned;
- ``variant="revised"`` re-publishes every interval of the FIRST requested settlement date
  +120 MW with a publishTime six hours later than the original (an INDO-style revision);
- the server-side 28-day range limit and its HTTP 400 problem response are reproduced.
"""

import json
import math
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from gridcast.settlement import HALF_HOUR, periods_in_day, settlement_period_start
from gridcast.timeutils import format_utc

ELEXON_FIXTURE_BASE_URL = "https://elexon.fixture.invalid/bmrs/api/v1"
OPEN_METEO_FIXTURE_BASE_URL = "https://open-meteo.fixture.invalid/v1"
FIXTURE_LABEL = "SYNTHETIC"
MISSING_PERIOD = 20
REVISION_DELTA_MW = 120
REVISION_DELAY = timedelta(hours=6)


def fixture_demand_mw(interval_start: datetime) -> int:
    """Smooth daily cycle around 28 GW, peak ~17:00 UTC, lower at weekends."""
    hour = interval_start.hour + interval_start.minute / 60
    weekend = interval_start.weekday() >= 5
    return round(28_000 + 7_000 * math.sin(2 * math.pi * (hour - 11) / 24) - 3_000 * weekend)


def _json_response(status: int, payload: Any) -> httpx.Response:
    return httpx.Response(
        status,
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json; charset=utf-8"},
    )


def _problem(message: str) -> httpx.Response:
    return _json_response(
        400,
        {
            "title": "One or more validation errors occurred.",
            "status": 400,
            "errors": {"": [message]},
        },
    )


def elexon_rows(
    first: date, last: date, now: datetime, *, variant: str = "initial"
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    current = first
    while current <= last:
        for period in range(1, periods_in_day(current) + 1):
            start = settlement_period_start(current, period)
            published = start + HALF_HOUR
            if published > now:
                continue
            if current.toordinal() % 5 == 0 and period == MISSING_PERIOD:
                continue
            value = fixture_demand_mw(start)
            if variant == "revised" and current == first and published + REVISION_DELAY <= now:
                value += REVISION_DELTA_MW
                published += REVISION_DELAY
            rows.append(
                {
                    "publishTime": format_utc(published),
                    "startTime": format_utc(start),
                    "settlementDate": current.isoformat(),
                    "settlementPeriod": period,
                    "initialDemandOutturn": value,
                    "initialTransmissionSystemDemandOutturn": value + 4_000,
                }
            )
        current += timedelta(days=1)
    return rows


def elexon_handler(
    clock: Callable[[], datetime], *, variant: str = "initial"
) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/demand/outturn"):
            return _json_response(404, {"statusCode": 404, "message": "Resource not found"})
        try:
            first = date.fromisoformat(request.url.params["settlementDateFrom"])
            last = date.fromisoformat(request.url.params["settlementDateTo"])
        except (KeyError, ValueError):
            return _problem("Errors found when parsing DateTimes")
        if (last - first).days + 1 > 28:
            return _problem(
                "The date range between SettlementDateFrom and SettlementDateTo inclusive "
                "must not exceed 28 days"
            )
        payload = {
            "metadata": {"datasets": ["INDO", "ITSDO"], "fixture": FIXTURE_LABEL},
            "data": elexon_rows(first, last, clock(), variant=variant),
        }
        return _json_response(200, payload)

    return handle


def open_meteo_payload(latitude: float, longitude: float, now: datetime) -> dict[str, Any]:
    day_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
    hours = [day_start + timedelta(hours=h) for h in range(48)]
    cooler_north = (latitude - 51.5) * 0.6
    return {
        "latitude": round(latitude * 20) / 20,  # grid snapping, like the real API
        "longitude": round(longitude * 20) / 20,
        "generationtime_ms": 0.1,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 10.0,
        "fixture": FIXTURE_LABEL,
        "hourly_units": {
            "time": "iso8601",
            "temperature_2m": "°C",
            "wind_speed_10m": "km/h",
            "relative_humidity_2m": "%",
        },
        "hourly": {
            "time": [h.strftime("%Y-%m-%dT%H:%M") for h in hours],
            "temperature_2m": [
                round(8 - cooler_north + 3 * math.sin(2 * math.pi * (h.hour - 9) / 24), 1)
                for h in hours
            ],
            "wind_speed_10m": [
                round(12 + 5 * math.cos(2 * math.pi * h.hour / 24), 1) for h in hours
            ],
            "relative_humidity_2m": [80 - (h.hour % 12) for h in hours],
        },
    }


def open_meteo_handler(clock: Callable[[], datetime]) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/forecast"):
            return _json_response(404, {"error": True, "reason": "Not found"})
        try:
            latitude = float(request.url.params["latitude"])
            longitude = float(request.url.params["longitude"])
        except (KeyError, ValueError):
            return _json_response(400, {"error": True, "reason": "Parameter latitude missing"})
        return _json_response(200, open_meteo_payload(latitude, longitude, clock()))

    return handle


def fixture_transports(
    clock: Callable[[], datetime], *, variant: str = "initial"
) -> tuple[httpx.MockTransport, httpx.MockTransport]:
    """(elexon, open_meteo) transports that never touch the network."""
    return (
        httpx.MockTransport(elexon_handler(clock, variant=variant)),
        httpx.MockTransport(open_meteo_handler(clock)),
    )
