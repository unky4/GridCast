"""Open-Meteo forecast validation (SYNTHETIC values in the real response layout)."""

from datetime import UTC, datetime

import pytest

from gridcast.config import WeatherLocation
from gridcast.ingestion.http import SourceError
from gridcast.ingestion.open_meteo import forecast_params, parse_forecast_response
from tests.fakes import open_meteo_payload

LONDON = WeatherLocation(code="london", latitude=51.5072, longitude=-0.1276)


def test_valid_payload_gives_48_utc_hourly_records() -> None:
    result = parse_forecast_response(open_meteo_payload(), LONDON)
    assert len(result.records) == 48
    first = result.records[0]
    assert first.valid_at == datetime(2026, 12, 6, 0, tzinfo=UTC)
    assert (first.temperature_c, first.wind_speed_kmh, first.relative_humidity_pct) == (
        9.0,
        4.0,
        87.0,
    )
    assert result.records[-1].valid_at == datetime(2026, 12, 7, 23, tzinfo=UTC)
    assert result.grid_latitude == pytest.approx(51.51147)
    assert result.report.flags == {}
    row = first.to_row(
        source="open_meteo",
        location=LONDON,
        retrieved_at=datetime(2026, 12, 6, 8, tzinfo=UTC),
        ingestion_batch_id=7,
    )
    assert row["location_code"] == "london"
    assert row["valid_at"] == "2026-12-06T00:00:00Z"
    assert row["source_run_at"] is None  # the API states no model run time


def test_forecast_params_request_utc_and_two_days() -> None:
    params = forecast_params(LONDON)
    assert params == {
        "latitude": "51.5072",
        "longitude": "-0.1276",
        "hourly": "temperature_2m,wind_speed_10m,relative_humidity_2m",
        "timezone": "GMT",
        "forecast_days": "2",
    }


def test_missing_variable_is_schema_mismatch() -> None:
    # Observed live: a misspelled variable is silently dropped with HTTP 200.
    payload = open_meteo_payload()
    del payload["hourly"]["wind_speed_10m"]
    del payload["hourly_units"]["wind_speed_10m"]
    with pytest.raises(SourceError, match="wind_speed_10m") as excinfo:
        parse_forecast_response(payload, LONDON)
    assert excinfo.value.reason == "schema_mismatch"


def test_unit_change_is_rejected() -> None:
    payload = open_meteo_payload()
    payload["hourly_units"]["temperature_2m"] = "°F"
    with pytest.raises(SourceError) as excinfo:
        parse_forecast_response(payload, LONDON)
    assert excinfo.value.reason == "unit_mismatch"


def test_array_length_mismatch_is_rejected() -> None:
    payload = open_meteo_payload()
    payload["hourly"]["relative_humidity_2m"].pop()
    with pytest.raises(SourceError, match="47 values for 48 times"):
        parse_forecast_response(payload, LONDON)


def test_non_utc_offset_is_rejected() -> None:
    payload = open_meteo_payload()
    payload["utc_offset_seconds"] = 3600
    with pytest.raises(SourceError, match="utc_offset_seconds"):
        parse_forecast_response(payload, LONDON)


def test_far_away_grid_point_is_rejected() -> None:
    payload = open_meteo_payload(latitude=55.86, longitude=-4.25)  # Glasgow, not London
    with pytest.raises(SourceError) as excinfo:
        parse_forecast_response(payload, LONDON)
    assert excinfo.value.reason == "location_mismatch"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda h: h["time"].__setitem__(5, h["time"][4]),  # duplicate hour
        lambda h: h["time"].__setitem__(0, "2026-12-06T00:30"),  # not on the hour
        lambda h: h["time"].__setitem__(0, "2026-12-06T00:00+01:00"),  # unexpected offset
    ],
)
def test_bad_time_axis_is_rejected(mutate) -> None:
    payload = open_meteo_payload()
    mutate(payload["hourly"])
    with pytest.raises(SourceError) as excinfo:
        parse_forecast_response(payload, LONDON)
    assert excinfo.value.reason == "schema_mismatch"


def test_empty_time_axis_is_empty_response() -> None:
    payload = open_meteo_payload(hours=0)
    with pytest.raises(SourceError) as excinfo:
        parse_forecast_response(payload, LONDON)
    assert excinfo.value.reason == "empty_response"


def test_null_values_are_kept_as_null_but_all_null_hours_rejected() -> None:
    payload = open_meteo_payload()
    payload["hourly"]["wind_speed_10m"][0] = None
    for variable in ("temperature_2m", "wind_speed_10m", "relative_humidity_2m"):
        payload["hourly"][variable][1] = None
    payload["hourly"]["relative_humidity_2m"][2] = 140  # impossible humidity
    payload["hourly"]["temperature_2m"][3] = "warm"
    result = parse_forecast_response(payload, LONDON)

    assert result.records[0].wind_speed_kmh is None
    assert result.records[0].temperature_c == 9.0
    assert len(result.records) == 45
    assert result.report.rejected == {
        "all_values_missing": 1,
        "out_of_bounds_relative_humidity_2m": 1,
        "non_numeric": 1,
    }


def test_unexpected_hour_count_is_flagged() -> None:
    result = parse_forecast_response(open_meteo_payload(hours=24), LONDON)
    assert result.report.flags == {"unexpected_hour_count": 24}


def test_error_object_is_reported() -> None:
    with pytest.raises(SourceError, match="Latitude must be"):
        parse_forecast_response({"error": True, "reason": "Latitude must be in range"}, LONDON)
