from collections import Counter
from datetime import UTC, date, datetime, timedelta

import pytest

from gridcast.synthetic import (
    DEMAND_END,
    DEMAND_START,
    MISSING_INTERVALS,
    REVISED_DAY_END,
    REVISED_DAY_START,
    demand_payload,
    demand_rows,
    forecast_targets,
    half_hours,
    settlement_fields,
    weather_payload,
)


def test_fixtures_are_deterministic_and_labelled_synthetic() -> None:
    assert demand_payload(demand_rows()) == demand_payload(demand_rows())
    assert weather_payload() == weather_payload()
    assert {row["source"] for row in demand_payload(demand_rows())} == {"synthetic"}
    assert {row["source"] for row in weather_payload()} == {"synthetic"}


def test_demand_rows_have_planned_gaps_and_revisions() -> None:
    rows = demand_rows()
    starts = Counter(row.interval_start for row in rows)
    all_intervals = list(half_hours(DEMAND_START, DEMAND_END))

    assert len(all_intervals) == 21 * 48
    assert not MISSING_INTERVALS & set(starts)
    revised = [t for t, count in starts.items() if count == 2]
    assert len(revised) == 48
    assert all(REVISED_DAY_START <= t < REVISED_DAY_END for t in revised)
    assert len(rows) == len(all_intervals) - len(MISSING_INTERVALS) + 48
    assert all(row.published_at < row.seen_at for row in rows)


@pytest.mark.parametrize(
    ("local_day", "periods"),
    [(date(2026, 3, 29), 46), (date(2026, 3, 30), 48), (date(2026, 10, 25), 50)],
)
def test_settlement_periods_follow_local_day_length(local_day: date, periods: int) -> None:
    start = datetime(local_day.year, local_day.month, local_day.day, tzinfo=UTC) - timedelta(
        hours=2
    )
    seen = [
        settlement_fields(t)
        for t in half_hours(start, start + timedelta(hours=30))
        if settlement_fields(t)[0] == local_day.isoformat()
    ]
    assert [period for _, period in seen] == list(range(1, periods + 1))


@pytest.mark.parametrize(
    ("issued_at", "first_target"),
    [
        (datetime(2026, 4, 1, 6, 17, tzinfo=UTC), datetime(2026, 4, 1, 6, 30, tzinfo=UTC)),
        (datetime(2026, 4, 1, 6, 0, tzinfo=UTC), datetime(2026, 4, 1, 6, 30, tzinfo=UTC)),
        (datetime(2026, 4, 1, 5, 59, 59, tzinfo=UTC), datetime(2026, 4, 1, 6, 0, tzinfo=UTC)),
    ],
)
def test_forecast_targets_start_strictly_after_issuance(
    issued_at: datetime, first_target: datetime
) -> None:
    targets = forecast_targets(issued_at)
    assert targets[0] == first_target
    assert len(targets) == 48
    assert targets[-1] - targets[0] == timedelta(hours=23, minutes=30)
