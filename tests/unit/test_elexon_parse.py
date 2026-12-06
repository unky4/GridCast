"""Elexon INDO response validation and request chunking (SYNTHETIC values, real layout)."""

from datetime import UTC, date, datetime, timedelta

import pytest

from gridcast.ingestion.elexon import (
    MAX_DAYS_PER_REQUEST,
    DemandRecord,
    parse_demand_response,
    plan_chunks,
)
from gridcast.ingestion.fixtures import elexon_rows
from gridcast.ingestion.http import SourceError
from tests.fakes import elexon_payload, elexon_row

RETRIEVED = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)


def parse(rows, retrieved_at: datetime = RETRIEVED):
    return parse_demand_response(elexon_payload(rows), retrieved_at=retrieved_at)


def test_valid_rows_become_canonical_utc_records() -> None:
    result = parse(
        [
            elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", 28409),
            elexon_row("2026-12-04T00:30:00Z", 2, "2026-12-04", 29535),
        ]
    )
    first = result.records[0]
    assert first == DemandRecord(
        interval_start=datetime(2026, 12, 4, 0, 0, tzinfo=UTC),
        settlement_date=date(2026, 12, 4),
        settlement_period=1,
        demand_mw=28409,
        published_at=datetime(2026, 12, 4, 0, 30, tzinfo=UTC),
    )
    assert result.report.received == 2
    assert result.report.accepted == 2
    assert result.report.rejected_total == 0
    row = first.to_row(source="elexon", seen_at=RETRIEVED)
    assert row["metric"] == "indo"
    assert row["interval_start"] == "2026-12-04T00:00:00Z"
    assert row["published_at"] == "2026-12-04T00:30:00Z"


@pytest.mark.parametrize(("day", "periods"), [(date(2026, 3, 29), 46), (date(2026, 10, 25), 50)])
def test_dst_days_parse_without_rejections(day: date, periods: int) -> None:
    rows = elexon_rows(day, day, RETRIEVED)
    rows = [r for r in rows if r["settlementPeriod"] != 20 or day.toordinal() % 5]
    result = parse(rows)
    assert result.report.rejected_total == 0
    assert {r.settlement_date for r in result.records} == {day}
    expected = periods - (1 if day.toordinal() % 5 == 0 else 0)
    assert len(result.records) == expected


def test_settlement_mismatch_is_rejected() -> None:
    # Autumn day: period 5 starts 01:00Z. A source that ignored DST would say 02:00Z.
    result = parse([elexon_row("2026-10-25T02:00:00Z", 5, "2026-10-25")])
    assert result.records == []
    assert result.report.rejected == {"settlement_mismatch": 1}


def test_missing_value_is_rejected_not_filled() -> None:
    result = parse(
        [
            elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", 28000),
            elexon_row("2026-12-04T00:30:00Z", 2, "2026-12-04", None),
        ]
    )
    assert [r.settlement_period for r in result.records] == [1]
    assert result.report.rejected == {"missing_value": 1}
    assert result.report.examples == [{"reason": "missing_value", "key": "2026-12-04T00:30:00Z"}]


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (-5, "out_of_bounds"),
        (150_000, "out_of_bounds"),
        ("25000", "non_numeric"),
        (True, "non_numeric"),
        (25000.5, "non_integer"),
        (float("inf"), "non_integer"),
    ],
)
def test_bad_values_are_rejected(value: object, reason: str) -> None:
    result = parse([elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", value)])
    assert result.report.rejected == {reason: 1}


def test_integral_float_is_accepted() -> None:
    result = parse([elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", 25000.0)])
    assert result.records[0].demand_mw == 25000


def test_implausible_value_is_flagged_but_kept() -> None:
    result = parse([elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", 5_000)])
    assert len(result.records) == 1
    assert result.report.flags == {"implausible_mw": 1}


@pytest.mark.parametrize(
    ("start", "publish", "reason"),
    [
        ("2026-12-04T00:00:00Z", "2026-12-04T00:10:00Z", "published_before_interval_end"),
        ("2026-12-04T00:00:00Z", "2026-12-07T00:00:00Z", "published_in_future"),
        ("2026-12-06T08:45:00Z", "2026-12-06T09:15:00Z", "not_half_hour"),
        ("2026-12-04T00:00:00", "2026-12-04T00:30:00Z", "naive_timestamp"),
        ("yesterday", "2026-12-04T00:30:00Z", "bad_timestamp"),
    ],
)
def test_time_semantics_are_enforced(start: str, publish: str, reason: str) -> None:
    result = parse([elexon_row(start, 1, "2026-12-04", publish=publish)])
    assert result.report.rejected == {reason: 1}


def test_interval_that_has_not_ended_is_rejected() -> None:
    # 08:30Z-09:00Z ends at 09:00 = retrieval time: fine. 09:00Z-09:30Z has not ended.
    rows = [
        elexon_row("2026-12-06T08:30:00Z", 18, "2026-12-06", publish=None),
        elexon_row("2026-12-06T09:00:00Z", 19, "2026-12-06", publish=None),
    ]
    result = parse(rows)
    assert [r.settlement_period for r in result.records] == [18]
    assert result.report.rejected == {"interval_not_ended": 1}


def test_missing_publish_time_is_allowed_and_stays_null() -> None:
    result = parse([elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", publish=None)])
    assert result.records[0].published_at is None


def test_exact_duplicates_are_collapsed_and_conflicts_rejected() -> None:
    a = elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", 28000)
    b = elexon_row("2026-12-04T00:30:00Z", 2, "2026-12-04", 29000)
    b_conflict = elexon_row("2026-12-04T00:30:00Z", 2, "2026-12-04", 29999)
    result = parse([a, a, b, b_conflict])
    assert [r.demand_mw for r in result.records] == [28000]
    assert result.report.duplicates_dropped == 1
    assert result.report.rejected == {"conflicting_duplicate": 2}


def test_same_interval_with_different_publish_times_are_two_versions() -> None:
    first = elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04", 28000)
    revised = elexon_row(
        "2026-12-04T00:00:00Z", 1, "2026-12-04", 28100, publish="2026-12-04T06:00:00Z"
    )
    result = parse([revised, first])
    assert [r.demand_mw for r in result.records] == [28000, 28100]
    assert result.records[0].version_hash != result.records[1].version_hash


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ([], "'data' list"),
        ({"metadata": {"datasets": ["INDO"]}}, "'data' list"),
        ({"metadata": {"datasets": ["ITSDO"]}, "data": []}, "INDO"),
        ({"data": ["not an object"]}, "not an object"),
        (
            {"data": [{"startTime": "2026-12-04T00:00:00Z", "settlementDate": "2026-12-04"}]},
            "lacks field",
        ),
    ],
)
def test_schema_mismatch_rejects_the_whole_response(payload: object, message: str) -> None:
    with pytest.raises(SourceError, match=message) as excinfo:
        parse_demand_response(payload, retrieved_at=RETRIEVED)
    assert excinfo.value.reason == "schema_mismatch"


def test_renamed_value_field_is_schema_drift() -> None:
    row = elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04")
    row["demand"] = row.pop("initialDemandOutturn")
    with pytest.raises(SourceError, match="initialDemandOutturn"):
        parse([row])


def test_new_extra_field_is_flagged_not_fatal() -> None:
    row = elexon_row("2026-12-04T00:00:00Z", 1, "2026-12-04")
    row["someNewField"] = 1
    result = parse([row])
    assert len(result.records) == 1
    assert result.report.unexpected_fields == ["someNewField"]


def test_empty_data_is_parsed_as_zero_rows() -> None:
    result = parse([])
    assert result.records == []
    assert result.report.received == 0


def test_plan_chunks_respects_the_28_day_limit_and_covers_the_range() -> None:
    chunks = plan_chunks(date(2025, 12, 6), date(2026, 12, 6))
    assert len(chunks) == 14
    assert all(1 <= c.days <= MAX_DAYS_PER_REQUEST for c in chunks)
    assert chunks[0].first == date(2025, 12, 6)
    assert chunks[-1].last == date(2026, 12, 5)  # end is exclusive
    for previous, current in zip(chunks, chunks[1:], strict=False):
        assert current.first == previous.last + timedelta(days=1)
    assert sum(c.days for c in chunks) == 365
    assert chunks[0].params() == {
        "settlementDateFrom": "2025-12-06",
        "settlementDateTo": "2026-01-02",
        "format": "json",
    }


@pytest.mark.parametrize(
    ("first", "end", "size"),
    [(date(2026, 1, 2), date(2026, 1, 2), 28), (date(2026, 1, 1), date(2026, 1, 2), 29)],
)
def test_plan_chunks_rejects_bad_input(first: date, end: date, size: int) -> None:
    with pytest.raises(ValueError):
        plan_chunks(first, end, size)
