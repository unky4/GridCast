"""The packaged SQL queries return the expected results on the SYNTHETIC fixtures."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, text

from gridcast.db import transaction
from gridcast.queries import READ_QUERIES, parse_params, run_read_query
from gridcast.synthetic import FORECAST_RUNS, REVISION_DELTA_MW, base_demand_mw
from gridcast.timeutils import parse_utc

pytestmark = pytest.mark.integration


def query(engine: Engine, name: str, **raw: str) -> list[dict[str, Any]]:
    params = parse_params(READ_QUERIES[name], raw)
    with transaction(engine, read_only=True) as connection:
        columns, rows = run_read_query(connection, name, params)
    return [dict(zip(columns, row, strict=True)) for row in rows]


def by_time(rows: list[dict[str, Any]], key: str, at: str) -> dict[str, Any]:
    wanted = parse_utc(at)
    return next(row for row in rows if row[key] == wanted)


def utc(text_value: str) -> datetime:
    return parse_utc(text_value)


@pytest.fixture
def loaded(synthetic_loaded: dict[str, int]) -> None:
    return None


def test_gaps_are_found_and_grouped(writer_engine: Engine, loaded: None) -> None:
    rows = query(writer_engine, "demand_gaps", start="2026-03-16T00:00Z", end="2026-04-06T00:00Z")
    assert [(r["gap_start"], r["gap_end"], r["missing_intervals"]) for r in rows] == [
        (utc("2026-03-24T12:00Z"), utc("2026-03-24T13:00Z"), 2),
        (utc("2026-04-03T03:00Z"), utc("2026-04-03T03:30Z"), 1),
    ]


def test_gaps_include_intervals_beyond_the_data(writer_engine: Engine, loaded: None) -> None:
    rows = query(writer_engine, "demand_gaps", start="2026-04-05T23:00Z", end="2026-04-06T01:00Z")
    assert [(r["gap_start"], r["missing_intervals"]) for r in rows] == [
        (utc("2026-04-06T00:00Z"), 2)
    ]


def test_row_lag_336_is_wrong_after_a_missing_interval(writer_engine: Engine, loaded: None) -> None:
    rows = query(
        writer_engine, "demand_lag_pitfall", start="2026-03-28T00:00Z", end="2026-04-01T00:00Z"
    )
    # Two intervals are missing on 2026-03-24 at 12:00 and 12:30 UTC.
    # (a) Four days later the row lag silently comes from 1 hour too early.
    row = by_time(rows, "interval_start", "2026-03-28T00:00Z")
    assert row["row_lag_source_interval"] == utc("2026-03-20T23:00Z")
    assert row["row_lag_misaligned"] is True
    assert row["aligned_lag_168h_mw"] == base_demand_mw(utc("2026-03-21T00:00Z"))
    assert row["row_lag_336_mw"] != row["aligned_lag_168h_mw"]
    # (b) Where the true lag is missing, the aligned join says so (NULL); LAG invents a value.
    row = by_time(rows, "interval_start", "2026-03-31T12:00Z")
    assert row["aligned_lag_168h_mw"] is None
    assert row["row_lag_336_mw"] is not None
    # (c) Once the gap is more than 7 days back, both agree again.
    row = by_time(rows, "interval_start", "2026-03-31T13:00Z")
    assert row["row_lag_misaligned"] is False
    assert row["row_lag_336_mw"] == row["aligned_lag_168h_mw"]


def test_lag_features_are_exactly_168_hours_even_in_a_london_session(
    writer_engine: Engine, loaded: None
) -> None:
    # 2026-04-01 12:00Z is BST, its lag 2026-03-25 12:00Z is GMT: 168 h, not "same local time".
    params = parse_params(
        READ_QUERIES["demand_lag_features_as_of"],
        {"start": "2026-04-01T12:00Z", "end": "2026-04-01T13:00Z", "as_of": "2026-04-01T06:00Z"},
    )
    with transaction(writer_engine, read_only=True) as connection:
        connection.execute(text("SET LOCAL TIME ZONE 'Europe/London'"))
        columns, rows = run_read_query(connection, "demand_lag_features_as_of", params)
    first = dict(zip(columns, rows[0], strict=True))
    assert first["demand_lag_168h_mw"] == base_demand_mw(utc("2026-03-25T12:00Z"))
    assert first["local_half_hour"] == 26  # 13:00 BST
    assert first["demand_lag_336h_mw"] == base_demand_mw(utc("2026-03-18T12:00Z"))
    assert len(rows) == 2


def test_lag_features_list_every_target_and_flag_missing_lags(
    writer_engine: Engine, loaded: None
) -> None:
    rows = query(
        writer_engine,
        "demand_lag_features_as_of",
        start="2026-03-31T11:30Z",
        end="2026-03-31T13:30Z",
        as_of="2026-04-06T00:00Z",
    )
    assert [r["has_lag_168h"] for r in rows] == [True, False, False, True]


def test_daily_summary_handles_dst_and_gaps(writer_engine: Engine, loaded: None) -> None:
    rows = query(
        writer_engine, "demand_daily_summary", start_date="2026-03-23", end_date="2026-03-31"
    )
    summary = {r["local_date"]: (r["expected_intervals"], r["observed_intervals"]) for r in rows}
    assert summary[date(2026, 3, 24)] == (48, 46)  # two missing intervals
    assert summary[date(2026, 3, 28)] == (48, 48)
    assert summary[date(2026, 3, 29)] == (46, 46)  # spring DST: the local day is 23 hours
    assert summary[date(2026, 3, 30)] == (48, 48)
    assert len(rows) == 8


def test_daily_summary_autumn_day_expects_50_intervals(writer_engine: Engine) -> None:
    rows = query(
        writer_engine, "demand_daily_summary", start_date="2026-10-25", end_date="2026-10-26"
    )
    assert rows[0]["expected_intervals"] == 50
    assert rows[0]["observed_intervals"] == 0  # no data: the day is kept, not dropped
    assert rows[0]["mean_mw"] is None


def test_rolling_rows_window_overreaches_after_gap_but_range_window_does_not(
    writer_engine: Engine, loaded: None
) -> None:
    rows = query(
        writer_engine, "demand_rolling_24h", start="2026-03-24T13:00Z", end="2026-03-24T14:00Z"
    )
    first = rows[0]
    assert first["rows_in_row_window"] == 48
    assert first["row_window_span_hours"] == Decimal("25.0")  # 48 rows now span 25 h
    assert first["rows_in_24h_window"] == 46  # exactly 24 h: two intervals missing


def test_weather_join_uses_snapshot_available_at_as_of(writer_engine: Engine, loaded: None) -> None:
    common = {"start": "2026-03-31T15:00Z", "end": "2026-03-31T15:30Z"}
    morning = query(writer_engine, "demand_with_weather_as_of", as_of="2026-03-31T12:00Z", **common)
    evening = query(writer_engine, "demand_with_weather_as_of", as_of="2026-03-31T20:00Z", **common)
    before = query(writer_engine, "demand_with_weather_as_of", as_of="2026-03-31T06:00Z", **common)

    assert {r["location_code"] for r in morning} == {"london", "manchester", "glasgow"}
    assert {r["weather_retrieved_at"] for r in morning} == {utc("2026-03-31T06:10Z")}
    assert {r["weather_retrieved_at"] for r in evening} == {utc("2026-03-31T18:10Z")}
    london_am = next(r for r in morning if r["location_code"] == "london")
    london_pm = next(r for r in evening if r["location_code"] == "london")
    assert london_pm["temperature_c"] - london_am["temperature_c"] == Decimal("0.5")
    assert before == []  # nothing had been retrieved yet: no weather, rather than future data


def test_forecast_vs_actual_keeps_one_forecast_per_target(
    writer_engine: Engine, loaded: None
) -> None:
    run_1, run_2, failed_run = (run_id for run_id, _, _ in FORECAST_RUNS)
    rows = query(
        writer_engine,
        "forecast_vs_actual_by_lead",
        start="2026-04-01T00:00Z",
        end="2026-04-03T00:00Z",
        min_lead_minutes="0",
        max_lead_minutes="1440",
    )
    targets = [r["target_start"] for r in rows]
    assert len(targets) == len(set(targets)) == 72  # 48 + 48 targets, 24 overlapping
    assert failed_run not in {r["forecast_run_id"] for r in rows}

    overlap = by_time(rows, "target_start", "2026-04-01T20:00Z")
    assert overlap["forecast_run_id"] == run_2  # the most recent issuance wins
    assert overlap["actual_mw"] == base_demand_mw(utc("2026-04-01T20:00Z")) + REVISION_DELTA_MW
    assert overlap["error_mw"] == overlap["prediction_mw"] - overlap["actual_mw"]

    early = by_time(rows, "target_start", "2026-04-01T07:00Z")
    assert early["forecast_run_id"] == run_1


def test_forecast_lead_bucket_filters_by_lead_time(writer_engine: Engine, loaded: None) -> None:
    rows = query(
        writer_engine,
        "forecast_vs_actual_by_lead",
        start="2026-04-01T00:00Z",
        end="2026-04-03T00:00Z",
        min_lead_minutes="720",
        max_lead_minutes="1440",
    )
    assert len(rows) == 48
    assert all(720 <= r["lead_minutes"] < 1440 for r in rows)
    assert all(r["target_start"] - r["issued_at"] >= timedelta(hours=12) for r in rows)


def test_latest_range_is_bounded_and_reader_can_run_it(reader_engine: Engine, loaded: None) -> None:
    rows = query(
        reader_engine,
        "demand_latest_range",
        start="2026-04-01T00:00Z",
        end="2026-04-02T00:00Z",
        max_rows="10",
    )
    assert len(rows) == 10
    assert rows[0]["version_count"] == 2  # the revised day
    assert rows[0]["demand_mw"] == base_demand_mw(utc("2026-04-01T00:00Z")) + REVISION_DELTA_MW
