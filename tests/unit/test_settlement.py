from datetime import UTC, date, datetime, timedelta

import pytest

from gridcast.settlement import (
    periods_in_day,
    settlement_dates_covering,
    settlement_day_start,
    settlement_fields,
    settlement_period_start,
)


@pytest.mark.parametrize(
    ("day", "periods", "first_start_utc"),
    [
        (date(2026, 3, 29), 46, datetime(2026, 3, 29, 0, 0, tzinfo=UTC)),  # spring: GMT->BST
        (date(2026, 3, 30), 48, datetime(2026, 3, 29, 23, 0, tzinfo=UTC)),  # first BST day
        (date(2026, 10, 25), 50, datetime(2026, 10, 24, 23, 0, tzinfo=UTC)),  # autumn
        (date(2026, 12, 6), 48, datetime(2026, 12, 6, 0, 0, tzinfo=UTC)),  # winter (GMT)
    ],
)
def test_day_length_and_first_period_match_real_elexon_responses(
    day: date, periods: int, first_start_utc: datetime
) -> None:
    # Values checked against /demand/outturn for these dates on 2026-12-06.
    assert periods_in_day(day) == periods
    assert settlement_day_start(day) == first_start_utc
    assert settlement_period_start(day, 1) == first_start_utc


def test_period_start_and_fields_round_trip_across_both_dst_days() -> None:
    for day in (date(2026, 3, 29), date(2026, 10, 25)):
        for period in range(1, periods_in_day(day) + 1):
            start = settlement_period_start(day, period)
            assert settlement_fields(start) == (day, period)


def test_autumn_repeated_local_hour_maps_to_distinct_periods() -> None:
    # 01:00-02:00 local happens twice on 2026-10-25: periods 3-4 (BST) and 5-6 (GMT).
    assert settlement_period_start(date(2026, 10, 25), 3) == datetime(
        2026, 10, 25, 0, 0, tzinfo=UTC
    )
    assert settlement_period_start(date(2026, 10, 25), 5) == datetime(
        2026, 10, 25, 1, 0, tzinfo=UTC
    )


@pytest.mark.parametrize(("day", "period"), [(date(2026, 3, 29), 47), (date(2026, 6, 1), 0)])
def test_nonexistent_period_is_rejected(day: date, period: int) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        settlement_period_start(day, period)


def test_settlement_dates_covering_uses_local_days() -> None:
    # 23:30 UTC on 2026-07-01 is already 00:30 BST on 2026-07-02.
    start = datetime(2026, 7, 1, 23, 30, tzinfo=UTC)
    assert settlement_dates_covering(start, start + timedelta(minutes=30)) == (
        date(2026, 7, 2),
        date(2026, 7, 2),
    )
    # A half-open end exactly at local midnight does not include the next day.
    end = settlement_day_start(date(2026, 12, 7))
    assert settlement_dates_covering(end - timedelta(hours=72), end)[1] == date(2026, 12, 6)
    with pytest.raises(ValueError):
        settlement_dates_covering(end, end)
