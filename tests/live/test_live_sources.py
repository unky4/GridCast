"""OPT-IN live smoke tests against the real Elexon and Open-Meteo APIs.

Skipped unless ``GRIDCAST_LIVE_TESTS=1``. Each test sends one or two tiny requests (a single
settlement date, a 6-hour publish window, one city) and writes nothing to any database.
Run with ``-s`` to see the reported latest timestamp and counts:

    GRIDCAST_LIVE_TESTS=1 pytest -m live -s
"""

import os
from collections.abc import Iterator
from datetime import timedelta

import pytest

from gridcast.config import DEFAULT_WEATHER_LOCATIONS, Settings
from gridcast.ingestion import elexon, open_meteo
from gridcast.ingestion.http import JsonHttpClient, RequestBudget
from gridcast.ingestion.pipeline import floor_half_hour
from gridcast.timeutils import LONDON, format_utc, utc_now

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("GRIDCAST_LIVE_TESTS") != "1",
        reason="live API tests are opt-in: set GRIDCAST_LIVE_TESTS=1",
    ),
]


@pytest.fixture
def elexon_client() -> Iterator[JsonHttpClient]:
    client = JsonHttpClient(
        Settings(_env_file=None).elexon_base_url, budget=RequestBudget(4), source="elexon"
    )
    yield client
    client.close()


def test_elexon_outturn_yesterday_is_complete_and_valid(elexon_client: JsonHttpClient) -> None:
    yesterday = utc_now().astimezone(LONDON).date() - timedelta(days=1)
    chunk = elexon.DateChunk(yesterday, yesterday)
    fetch = elexon_client.get_json(elexon.DEMAND_OUTTURN_PATH, chunk.params())
    result = elexon.parse_demand_response(fetch.data, retrieved_at=fetch.retrieved_at)

    print(  # noqa: T201
        f"\nELEXON {yesterday}: received={result.report.received} "
        f"accepted={result.report.accepted} rejected={dict(result.report.rejected)} "
        f"flags={dict(result.report.flags)} unexpected={result.report.unexpected_fields}"
    )
    assert result.report.rejected_total == 0
    assert result.report.unexpected_fields == []
    assert 46 <= len(result.records) <= 50
    assert all(r.published_at is not None for r in result.records)


def test_incremental_and_dataset_feeds_report_the_same_indo_values(
    elexon_client: JsonHttpClient,
) -> None:
    """Same metric check: /demand/outturn (used for backfill AND ingest) vs /datasets/INDO."""
    now = utc_now()
    today = now.astimezone(LONDON).date()
    outturn = elexon_client.get_json(
        elexon.DEMAND_OUTTURN_PATH, elexon.DateChunk(today - timedelta(1), today).params()
    )
    parsed = elexon.parse_demand_response(outturn.data, retrieved_at=outturn.retrieved_at)
    window_end = floor_half_hour(now)
    dataset = elexon_client.get_json(
        "datasets/INDO",
        {
            "publishDateTimeFrom": format_utc(window_end - timedelta(hours=6)),
            "publishDateTimeTo": format_utc(window_end),
            "format": "json",
        },
    )
    by_start = {format_utc(r.interval_start): r for r in parsed.records}
    compared = 0
    for row in dataset.data["data"]:
        record = by_start.get(row["startTime"].replace("+00:00", "Z"))
        if record is None:
            continue
        compared += 1
        assert row["dataset"] == "INDO"
        assert row["demand"] == record.demand_mw
        assert row["publishTime"] == format_utc(record.published_at)
    latest = parsed.records[-1]
    print(  # noqa: T201
        f"\nELEXON latest interval_start={format_utc(latest.interval_start)} "
        f"published_at={format_utc(latest.published_at)} records(2 days)={len(parsed.records)} "
        f"age_min={(now - latest.interval_start - timedelta(minutes=30)).total_seconds() / 60:.1f} "
        f"compared_with_INDO_dataset={compared}"
    )
    assert compared >= 6
    assert now - latest.interval_start < timedelta(hours=3)


def test_open_meteo_london_forecast_is_valid() -> None:
    settings = Settings(_env_file=None)
    location = DEFAULT_WEATHER_LOCATIONS[0]
    with JsonHttpClient(
        settings.open_meteo_base_url, budget=RequestBudget(2), source="open_meteo"
    ) as client:
        fetch = client.get_json(open_meteo.FORECAST_PATH, open_meteo.forecast_params(location))
    result = open_meteo.parse_forecast_response(fetch.data, location)
    print(  # noqa: T201
        f"\nOPEN-METEO {location.code}: hours={len(result.records)} "
        f"grid=({result.grid_latitude}, {result.grid_longitude}) "
        f"first={format_utc(result.records[0].valid_at)} rejected={dict(result.report.rejected)}"
    )
    assert len(result.records) == 48
    assert result.report.rejected_total == 0
