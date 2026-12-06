"""Open-Meteo hourly city forecasts: request parameters and response validation.

Source contract (verified against https://open-meteo.com/en/docs and real responses on
2026-12-06; see docs/DATA_CONTRACT.md, "Source: Open-Meteo"):

- ``GET {base}/forecast?latitude=..&longitude=..&hourly=temperature_2m,wind_speed_10m,
  relative_humidity_2m&timezone=GMT&forecast_days=2`` returns ``latitude``/``longitude`` of
  the model grid cell (snapped, slightly different from the request), ``utc_offset_seconds``,
  ``timezone``, ``hourly_units`` and ``hourly`` = parallel arrays keyed by variable name.
- With ``timezone=GMT`` the ``hourly.time`` strings (``2026-12-06T00:00``) carry no offset;
  they are UTC **only because** ``utc_offset_seconds == 0``, which is therefore checked.
- Units by default: temperature ``°C``, wind speed ``km/h``, relative humidity ``%``.
- The response states no model run time and no issue time. GridCast's ``retrieved_at`` (when
  the response arrived) is the availability time; ``source_run_at`` stays NULL.
- **An unknown variable name is silently ignored with HTTP 200** (observed with a typo), so
  every requested variable must be checked for presence, length and unit.
- Free tier: non-commercial use only, < 10,000 calls/day, 5,000/hour, 600/minute; data
  licensed CC BY 4.0 (attribution required).
"""

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from gridcast.config import WeatherLocation
from gridcast.ingestion.http import SourceError
from gridcast.ingestion.validation import ValidationReport
from gridcast.timeutils import format_utc

SOURCE = "open_meteo"
FORECAST_PATH = "forecast"
FORECAST_DAYS = 2
# variable -> (expected unit, record attribute, inclusive bounds = database CHECK bounds)
VARIABLES: dict[str, tuple[str, str, float, float]] = {
    "temperature_2m": ("°C", "temperature_c", -60.0, 60.0),
    "wind_speed_10m": ("km/h", "wind_speed_kmh", 0.0, 500.0),
    "relative_humidity_2m": ("%", "relative_humidity_pct", 0.0, 100.0),
}
MAX_GRID_OFFSET_DEG = 0.5  # returned grid cell must be close to the requested point
MAX_HOURS = 16 * 24  # Open-Meteo's maximum forecast length


def forecast_params(location: WeatherLocation) -> dict[str, str]:
    return {
        "latitude": f"{location.latitude:.4f}",
        "longitude": f"{location.longitude:.4f}",
        "hourly": ",".join(VARIABLES),
        "timezone": "GMT",
        "forecast_days": str(FORECAST_DAYS),
    }


@dataclass(frozen=True)
class WeatherRecord:
    valid_at: datetime  # UTC, on the hour
    temperature_c: float | None
    wind_speed_kmh: float | None
    relative_humidity_pct: float | None

    def to_row(
        self,
        *,
        source: str,
        location: WeatherLocation,
        retrieved_at: datetime,
        ingestion_batch_id: int | None,
    ) -> dict[str, Any]:
        """JSON-ready object for ``upsert_weather_forecasts.sql``."""
        return {
            "source": source,
            "model": None,  # Open-Meteo default "best_match" blend; not stated per response
            "location_code": location.code,
            "latitude": location.latitude,
            "longitude": location.longitude,
            "valid_at": format_utc(self.valid_at),
            "retrieved_at": format_utc(retrieved_at),
            "source_run_at": None,
            "temperature_c": self.temperature_c,
            "wind_speed_kmh": self.wind_speed_kmh,
            "relative_humidity_pct": self.relative_humidity_pct,
            "ingestion_batch_id": ingestion_batch_id,
        }


@dataclass(frozen=True)
class WeatherParseResult:
    records: list[WeatherRecord]
    report: ValidationReport
    grid_latitude: float
    grid_longitude: float
    metadata: dict[str, Any] = field(default_factory=dict)


def parse_forecast_response(payload: Any, location: WeatherLocation) -> WeatherParseResult:
    """Validate one location's forecast; raise SourceError if the response is unusable."""
    if not isinstance(payload, dict):
        raise SourceError("schema_mismatch", "expected a JSON object")
    if payload.get("error"):
        raise SourceError("source_error", f"Open-Meteo error: {str(payload.get('reason'))[:200]}")
    if payload.get("utc_offset_seconds") != 0:
        raise SourceError("schema_mismatch", "utc_offset_seconds is not 0 (times would not be UTC)")

    grid_lat, grid_lon = _check_location(payload, location)
    times, columns = _check_hourly(payload)

    report = ValidationReport(received=len(times))
    valid_times = _parse_times(times)
    records: list[WeatherRecord] = []
    for index, valid_at in enumerate(valid_times):
        values: dict[str, float | None] = {}
        reason = None
        for variable, (_unit, attribute, low, high) in VARIABLES.items():
            value = columns[variable][index]
            if value is None:
                values[attribute] = None
            elif isinstance(value, bool) or not isinstance(value, int | float):
                reason = "non_numeric"
            elif not math.isfinite(value) or not low <= value <= high:
                reason = f"out_of_bounds_{variable}"
            else:
                values[attribute] = float(value)
        if reason is None and all(v is None for v in values.values()):
            reason = "all_values_missing"
        if reason is not None:
            report.reject(reason, format_utc(valid_at))
            continue
        records.append(WeatherRecord(valid_at, **values))
    report.accepted = len(records)
    if len(times) != FORECAST_DAYS * 24:
        report.flags["unexpected_hour_count"] = len(times)
    metadata = {
        "grid_latitude": grid_lat,
        "grid_longitude": grid_lon,
        "elevation": payload.get("elevation"),
        "timezone": payload.get("timezone"),
        "hourly_units": payload.get("hourly_units"),
    }
    return WeatherParseResult(records, report, grid_lat, grid_lon, metadata)


def _check_location(payload: dict[str, Any], location: WeatherLocation) -> tuple[float, float]:
    lat, lon = payload.get("latitude"), payload.get("longitude")
    if not isinstance(lat, int | float) or not isinstance(lon, int | float):
        raise SourceError("schema_mismatch", "latitude/longitude missing from response")
    if (
        abs(lat - location.latitude) > MAX_GRID_OFFSET_DEG
        or abs(lon - location.longitude) > MAX_GRID_OFFSET_DEG
    ):
        raise SourceError(
            "location_mismatch",
            f"grid point ({lat}, {lon}) is far from {location.code} "
            f"({location.latitude}, {location.longitude})",
        )
    return float(lat), float(lon)


def _check_hourly(payload: dict[str, Any]) -> tuple[list[Any], dict[str, list[Any]]]:
    hourly, units = payload.get("hourly"), payload.get("hourly_units")
    if not isinstance(hourly, dict) or not isinstance(units, dict):
        raise SourceError("schema_mismatch", "hourly / hourly_units missing")
    times = hourly.get("time")
    if not isinstance(times, list):
        raise SourceError("schema_mismatch", "hourly.time missing")
    if not times:
        raise SourceError("empty_response", "hourly.time is empty")
    if len(times) > MAX_HOURS:
        raise SourceError("schema_mismatch", f"{len(times)} hours exceeds {MAX_HOURS}")
    columns: dict[str, list[Any]] = {}
    for variable, (unit, _attribute, _low, _high) in VARIABLES.items():
        column = hourly.get(variable)
        if not isinstance(column, list):
            raise SourceError("schema_mismatch", f"hourly.{variable} missing")
        if len(column) != len(times):
            raise SourceError(
                "schema_mismatch",
                f"hourly.{variable} has {len(column)} values for {len(times)} times",
            )
        if units.get(variable) != unit:
            raise SourceError(
                "unit_mismatch", f"{variable} unit is {units.get(variable)!r}, expected {unit!r}"
            )
        columns[variable] = column
    return times, columns


def _parse_times(times: list[Any]) -> list[datetime]:
    parsed: list[datetime] = []
    for value in times:
        if not isinstance(value, str):
            raise SourceError("schema_mismatch", "hourly.time contains a non-string")
        try:
            naive = datetime.fromisoformat(value)
        except ValueError:
            raise SourceError("schema_mismatch", f"bad hourly.time value {value[:40]!r}") from None
        if naive.tzinfo is not None:
            raise SourceError("schema_mismatch", "hourly.time unexpectedly carries an offset")
        # UTC because utc_offset_seconds == 0 was checked above.
        valid_at = naive.replace(tzinfo=UTC)
        if valid_at.minute or valid_at.second or valid_at.microsecond:
            raise SourceError("schema_mismatch", f"hourly.time {value!r} is not on the hour")
        if parsed and valid_at <= parsed[-1]:
            raise SourceError("schema_mismatch", "hourly.time is not strictly increasing")
        parsed.append(valid_at)
    return parsed
