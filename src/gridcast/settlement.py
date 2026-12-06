"""GB settlement dates and periods <-> UTC interval starts.

A *settlement date* is a Europe/London calendar day. Its *settlement periods* count the
half-hours from LOCAL midnight: 48 on a normal day, 46 on the spring DST change (last Sunday
of March, the clocks skip 01:00-02:00) and 50 on the autumn change (last Sunday of October,
01:00-02:00 happens twice).

The UTC start of period ``p`` on date ``d`` is therefore
``(local midnight of d, converted to UTC) + (p - 1) * 30 min``. UK clocks change at 01:00 UTC,
never at midnight, so local midnight is always unambiguous.

Elexon supplies both ``startTime`` (UTC) and ``settlementDate``/``settlementPeriod``; the
parser uses these helpers to check that the two agree (see ``gridcast.ingestion.elexon``).
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

from gridcast.timeutils import LONDON, ensure_utc

HALF_HOUR = timedelta(minutes=30)


def settlement_day_start(settlement_date: date) -> datetime:
    """UTC instant of local midnight at the start of ``settlement_date``."""
    local_midnight = datetime(
        settlement_date.year, settlement_date.month, settlement_date.day, tzinfo=LONDON
    )
    return local_midnight.astimezone(UTC)


def periods_in_day(settlement_date: date) -> int:
    """Number of half-hour settlement periods in the local day: 46, 48 or 50."""
    start = settlement_day_start(settlement_date)
    end = settlement_day_start(settlement_date + timedelta(days=1))
    return int((end - start) / HALF_HOUR)


def settlement_period_start(settlement_date: date, settlement_period: int) -> datetime:
    """UTC start of a settlement period; raises ``ValueError`` if the period does not exist."""
    count = periods_in_day(settlement_date)
    if not 1 <= settlement_period <= count:
        raise ValueError(
            f"settlement period {settlement_period} does not exist on {settlement_date} "
            f"({count} periods)"
        )
    return settlement_day_start(settlement_date) + (settlement_period - 1) * HALF_HOUR


def settlement_fields(interval_start: datetime) -> tuple[date, int]:
    """Settlement date and period of a UTC half-hour start (inverse of the function above)."""
    start = ensure_utc(interval_start)
    local_date = start.astimezone(LONDON).date()
    elapsed = start - settlement_day_start(local_date)
    return local_date, int(elapsed / HALF_HOUR) + 1


def settlement_dates(first: date, end_exclusive: date) -> Iterator[date]:
    """Yield settlement dates in the half-open range [first, end_exclusive)."""
    current = first
    while current < end_exclusive:
        yield current
        current += timedelta(days=1)


def settlement_dates_covering(start: datetime, end: datetime) -> tuple[date, date]:
    """Inclusive (first, last) settlement dates whose periods overlap UTC range [start, end)."""
    start_utc, end_utc = ensure_utc(start), ensure_utc(end)
    if end_utc <= start_utc:
        raise ValueError("end must be after start")
    first = start_utc.astimezone(LONDON).date()
    last = (end_utc - timedelta(microseconds=1)).astimezone(LONDON).date()
    return first, last
