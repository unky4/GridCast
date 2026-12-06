"""Idempotent loading, revision retention, latest-version view and point-in-time reads."""

import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, text

from gridcast.db import transaction
from gridcast.queries import load_sql, run_read_query
from gridcast.synthetic import (
    REVISION_DELTA_MW,
    base_demand_mw,
    demand_rows,
    load_synthetic_fixtures,
)
from gridcast.timeutils import parse_utc

from .conftest import FIXED_LOAD_TIME

pytestmark = pytest.mark.integration

INTERVAL = "2026-05-01T12:00:00Z"


def upsert(
    connection: Connection, rows: list[dict[str, Any]], run_id: uuid.UUID | None = None
) -> list[bool]:
    """Load rows through the production upsert; return the 'inserted' flag per row."""
    if run_id is None:
        run_id = uuid.uuid4()
        connection.execute(
            text(
                "INSERT INTO ops.pipeline_runs (run_id, kind, started_at, status) "
                "VALUES (:id, 'ingest', now(), 'running')"
            ),
            {"id": run_id},
        )
    result = connection.execute(
        load_sql("upsert_demand_versions"), {"rows": json.dumps(rows), "run_id": run_id}
    )
    return [bool(row.inserted) for row in result]


def version(mw: float, seen_at: str, published_at: str | None = None) -> dict[str, Any]:
    return {
        "source": "synthetic",
        "metric": "indo",
        "interval_start": INTERVAL,
        "settlement_date": None,
        "settlement_period": None,
        "demand_mw": mw,
        "published_at": published_at,
        "seen_at": seen_at,
    }


def versions_of_interval(connection: Connection) -> list[Any]:
    return connection.execute(
        text(
            "SELECT demand_mw, published_at, first_seen_at, last_seen_at "
            "FROM core.demand_versions WHERE interval_start = :t ORDER BY demand_version_id"
        ),
        {"t": INTERVAL},
    ).all()


def latest(connection: Connection) -> Any:
    return connection.execute(
        text(
            "SELECT demand_mw, version_count FROM analytics.demand_latest "
            "WHERE source = 'synthetic' AND metric = 'indo' AND interval_start = :t"
        ),
        {"t": INTERVAL},
    ).one()


def test_fixture_reload_creates_no_duplicates(writer_engine: Engine) -> None:
    with transaction(writer_engine) as connection:
        first = load_synthetic_fixtures(connection, now=FIXED_LOAD_TIME)
    with transaction(writer_engine) as connection:
        second = load_synthetic_fixtures(connection, now=FIXED_LOAD_TIME)
        stored = connection.execute(text("SELECT count(*) FROM core.demand_versions")).scalar()
        weather = connection.execute(text("SELECT count(*) FROM core.weather_forecasts")).scalar()
        forecasts = connection.execute(text("SELECT count(*) FROM ml.forecasts")).scalar()

    expected_rows = len(demand_rows())
    assert first["demand_versions_inserted"] == expected_rows == 1053
    assert second["demand_versions_inserted"] == 0
    assert second["demand_versions_already_present"] == expected_rows
    assert second["weather_rows_inserted"] == 0
    assert second["forecast_rows_inserted"] == 0
    assert stored == expected_rows
    assert weather == first["weather_rows_inserted"] == 288
    assert forecasts == first["forecast_rows_inserted"] == 96


def test_identical_version_only_advances_last_seen(writer: Connection) -> None:
    assert upsert(writer, [version(30000, "2026-05-01T13:00Z", "2026-05-01T12:45Z")]) == [True]
    assert upsert(writer, [version(30000.0, "2026-05-01T19:00Z", "2026-05-01T12:45Z")]) == [False]

    rows = versions_of_interval(writer)
    assert len(rows) == 1
    assert rows[0].first_seen_at == parse_utc("2026-05-01T13:00:00Z")
    assert rows[0].last_seen_at == parse_utc("2026-05-01T19:00:00Z")


def test_older_resighting_does_not_move_last_seen_backwards(writer: Connection) -> None:
    upsert(writer, [version(30000, "2026-05-01T19:00Z")])
    upsert(writer, [version(30000, "2026-05-01T13:00Z")])  # e.g. a re-run of an old backfill
    assert versions_of_interval(writer)[0].last_seen_at == parse_utc("2026-05-01T19:00:00Z")


def test_unknown_publication_time_still_deduplicates(writer: Connection) -> None:
    upsert(writer, [version(30000, "2026-05-01T13:00Z", published_at=None)])
    upsert(writer, [version(30000, "2026-05-01T14:00Z", published_at=None)])
    assert len(versions_of_interval(writer)) == 1  # UNIQUE NULLS NOT DISTINCT


def test_duplicate_rows_within_one_batch_are_collapsed(writer: Connection) -> None:
    flags = upsert(writer, [version(30000, "2026-05-01T13:00Z")] * 3)
    assert flags == [True]
    assert len(versions_of_interval(writer)) == 1


def test_changed_value_is_retained_as_new_version_and_latest_picks_it(
    writer: Connection,
) -> None:
    upsert(writer, [version(30000, "2026-05-01T13:00Z", "2026-05-01T12:45Z")])
    upsert(writer, [version(30150, "2026-05-02T08:05Z", "2026-05-02T08:00Z")])

    rows = versions_of_interval(writer)
    assert [row.demand_mw for row in rows] == [Decimal("30000.000"), Decimal("30150.000")]
    assert latest(writer).demand_mw == Decimal("30150.000")
    assert latest(writer).version_count == 2


def test_latest_prefers_publication_time_over_ingestion_order(writer: Connection) -> None:
    # The newer publication arrives FIRST (e.g. backfill after live ingestion).
    upsert(writer, [version(30150, "2026-05-02T09:00Z", "2026-05-02T08:00Z")])
    upsert(writer, [version(30000, "2026-05-03T09:00Z", "2026-05-01T12:45Z")])
    assert latest(writer).demand_mw == Decimal("30150.000")


def test_latest_tie_break_is_deterministic(writer: Connection) -> None:
    # Same publication time; later first_seen_at wins.
    upsert(writer, [version(30000, "2026-05-01T13:00Z", "2026-05-01T12:45Z")])
    upsert(writer, [version(30010, "2026-05-01T14:00Z", "2026-05-01T12:45Z")])
    assert latest(writer).demand_mw == Decimal("30010.000")
    # Same publication AND ingestion time: highest surrogate key wins (deterministic).
    upsert(writer, [version(30020, "2026-05-01T14:00Z", "2026-05-01T12:45Z")])
    assert latest(writer).demand_mw == Decimal("30020.000")


def _lag_for(connection: Connection, as_of: str) -> Decimal | None:
    # Target 2026-04-08 00:00Z; its 168 h lag is 2026-04-01 00:00Z, which was revised.
    _, rows = run_read_query(
        connection,
        "demand_lag_features_as_of",
        {
            "source": "synthetic",
            "metric": "indo",
            "start": parse_utc("2026-04-08T00:00:00Z"),
            "end": parse_utc("2026-04-08T00:30:00Z"),
            "as_of": parse_utc(as_of),
        },
    )
    assert len(rows) == 1
    return rows[0][5]  # demand_lag_168h_mw


@pytest.mark.parametrize(
    ("as_of", "expected_delta"),
    [
        ("2026-04-02T07:59:00Z", 0),  # before the revision was published
        ("2026-04-02T08:02:00Z", 0),  # published, but GridCast had not yet ingested it
        ("2026-04-02T08:05:00Z", REVISION_DELTA_MW),  # ingested: now known
        ("2026-04-06T00:00:00Z", REVISION_DELTA_MW),
    ],
)
def test_point_in_time_read_ignores_versions_not_yet_available(
    writer_engine: Engine, synthetic_loaded: dict[str, int], as_of: str, expected_delta: int
) -> None:
    with transaction(writer_engine, read_only=True) as connection:
        lag = _lag_for(connection, as_of)
    initial = base_demand_mw(datetime.fromisoformat("2026-04-01T00:00:00+00:00"))
    assert lag == Decimal(initial + expected_delta)


def test_point_in_time_read_before_any_data_gives_null_lag(
    writer_engine: Engine, synthetic_loaded: dict[str, int]
) -> None:
    with transaction(writer_engine, read_only=True) as connection:
        assert _lag_for(connection, "2026-03-01T00:00:00Z") is None
