"""Pure orchestration rules: windows, backfill plans, status and size bounds (no DB)."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from gridcast.ingestion.load import MAX_DETAILS_BYTES, bounded_details, bounded_sample
from gridcast.ingestion.pipeline import (
    FAILED,
    PARTIAL,
    SKIPPED,
    SUCCEEDED,
    Outcome,
    _backfill_status,
    floor_half_hour,
    freshness,
    ingest_window,
    plan_backfill,
    publication_allowed,
)

NOW = datetime(2026, 12, 6, 9, 17, 42, tzinfo=UTC)


def test_floor_half_hour() -> None:
    assert floor_half_hour(NOW) == datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    assert floor_half_hour(datetime(2026, 12, 6, 9, 30, tzinfo=UTC)).minute == 30


def test_ingest_window_overlaps_the_lookback() -> None:
    start, end, extended = ingest_window(NOW, 72, watermark=NOW - timedelta(hours=1))
    assert end == datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    assert end - start == timedelta(hours=72)
    assert not extended


def test_ingest_window_extends_back_to_an_old_watermark() -> None:
    watermark = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    start, _, extended = ingest_window(NOW, 72, watermark)
    assert start == watermark + timedelta(minutes=30)
    assert extended


def test_ingest_window_catch_up_is_bounded() -> None:
    start, end, extended = ingest_window(NOW, 72, datetime(2026, 1, 1, tzinfo=UTC))
    assert end - start == timedelta(hours=168)
    assert extended


@pytest.mark.parametrize("hours", [0, 169])
def test_ingest_window_rejects_out_of_range_lookback(hours: int) -> None:
    with pytest.raises(ValueError):
        ingest_window(NOW, hours, None)


def test_backfill_plan_counts_requests() -> None:
    plan = plan_backfill(
        date(2025, 12, 6), date(2026, 12, 6), today=date(2026, 12, 6), max_days=365, max_attempts=4
    )
    assert len(plan.chunks) == 14
    assert plan.max_requests == 56
    assert plan.as_dict()["days"] == 365


@pytest.mark.parametrize(
    ("start", "end", "max_days", "message"),
    [
        (date(2026, 12, 1), date(2026, 12, 1), 365, "after --start"),
        (date(2026, 12, 1), date(2026, 12, 9), 365, "future"),
        (date(2024, 1, 1), date(2026, 1, 1), 365, "--max-days"),
        (date(2026, 1, 1), date(2026, 1, 2), 0, "between 1 and 731"),
    ],
)
def test_backfill_plan_rejects_bad_ranges(
    start: date, end: date, max_days: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        plan_backfill(start, end, today=date(2026, 12, 6), max_days=max_days, max_attempts=4)


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([(SUCCEEDED, None), (SUCCEEDED, None)], SUCCEEDED),
        ([(SKIPPED, "already_complete")], SUCCEEDED),
        ([(SUCCEEDED, None), (FAILED, "http_500")], PARTIAL),
        ([(SKIPPED, "already_complete"), (FAILED, "http_500")], PARTIAL),
        ([(FAILED, "http_500"), (FAILED, "http_500")], FAILED),
        (
            [(FAILED, "t"), (SKIPPED, "stopped_after_consecutive_failures")],
            FAILED,
        ),
    ],
)
def test_backfill_status(statuses: list[tuple[str, str | None]], expected: str) -> None:
    outcomes = [Outcome("x", status, reason) for status, reason in statuses]
    assert _backfill_status(outcomes) == expected


def test_publication_policy_stops_on_demand_failure() -> None:
    assert publication_allowed(True) is True
    assert publication_allowed(False) is False
    with pytest.raises(ValueError):
        publication_allowed(True, policy="use_stale")


def test_freshness_reports_age_from_interval_end() -> None:
    result = freshness(datetime(2026, 12, 6, 8, 30, tzinfo=UTC), NOW)
    assert result["data_age_minutes"] == pytest.approx(17.7)
    assert freshness(None, NOW)["data_age_minutes"] is None


def test_bounded_sample_truncates_long_lists() -> None:
    payload = {"metadata": {"datasets": ["INDO"]}, "data": [{"v": "x" * 100}] * 2000}
    sample, truncated = bounded_sample(payload)
    assert truncated
    assert len(sample["data"]) == 48
    assert sample["metadata"] == payload["metadata"]
    small, truncated = bounded_sample({"data": [1, 2]})
    assert small == {"data": [1, 2]} and not truncated


def test_bounded_details_stays_under_the_database_limit() -> None:
    examples = [{"reason": "r", "key": "k" * 60}] * 10
    outcomes = [
        {
            "name": f"chunk {i}",
            "status": FAILED if i % 2 else SUCCEEDED,
            "validation": {"examples": examples, "rejected": {"x": i}},
        }
        for i in range(400)
    ]
    details = bounded_details({"kind": "backfill", "outcomes": outcomes})
    assert len(json.dumps(details)) <= MAX_DETAILS_BYTES
    assert details["kind"] == "backfill"
