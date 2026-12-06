from datetime import UTC, datetime, timedelta, timezone

import pytest

from gridcast.timeutils import LONDON, ensure_utc, format_utc, parse_utc, utc_now


def test_utc_now_is_timezone_aware_utc() -> None:
    now = utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_ensure_utc_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="naive"):
        ensure_utc(datetime(2026, 3, 29, 1, 30))


def test_ensure_utc_converts_fixed_offset() -> None:
    plus_two = timezone(timedelta(hours=2))
    result = ensure_utc(datetime(2026, 6, 1, 12, 0, tzinfo=plus_two))
    assert result == datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    assert result.tzinfo is UTC


@pytest.mark.parametrize(
    ("london_local", "expected_utc"),
    [
        # GMT (winter): London == UTC
        (datetime(2026, 1, 15, 9, 0), datetime(2026, 1, 15, 9, 0, tzinfo=UTC)),
        # BST (summer): London == UTC+1
        (datetime(2026, 7, 15, 9, 0), datetime(2026, 7, 15, 8, 0, tzinfo=UTC)),
        # Spring forward on 2026-03-29: 00:30 local is still GMT, 02:30 local is BST
        (datetime(2026, 3, 29, 0, 30), datetime(2026, 3, 29, 0, 30, tzinfo=UTC)),
        (datetime(2026, 3, 29, 2, 30), datetime(2026, 3, 29, 1, 30, tzinfo=UTC)),
    ],
)
def test_ensure_utc_handles_london_daylight_saving(
    london_local: datetime, expected_utc: datetime
) -> None:
    assert ensure_utc(london_local.replace(tzinfo=LONDON)) == expected_utc


def test_ambiguous_autumn_hour_uses_fold() -> None:
    # On 2026-10-25 local 01:30 happens twice; fold=0 is the first (BST), fold=1 the second (GMT).
    first = datetime(2026, 10, 25, 1, 30, tzinfo=LONDON, fold=0)
    second = datetime(2026, 10, 25, 1, 30, tzinfo=LONDON, fold=1)
    assert ensure_utc(first) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert ensure_utc(second) == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)


def test_format_utc_uses_z_suffix() -> None:
    value = datetime(2026, 12, 6, 13, 30, tzinfo=LONDON)  # December: GMT
    assert format_utc(value) == "2026-12-06T13:30:00Z"


def test_parse_utc_round_trip_and_offset_conversion() -> None:
    assert parse_utc("2026-12-06T13:30:00Z") == datetime(2026, 12, 6, 13, 30, tzinfo=UTC)
    assert parse_utc("2026-07-01T10:00:00+01:00") == datetime(2026, 7, 1, 9, 0, tzinfo=UTC)


def test_parse_utc_rejects_timestamp_without_offset() -> None:
    with pytest.raises(ValueError, match="naive"):
        parse_utc("2026-07-01T10:00:00")
