"""UTC time helpers.

Project rule: every timestamp stored or passed between components is a
timezone-aware ``datetime`` in UTC. Naive datetimes are rejected rather than
guessed, because a naive value could be UTC, Europe/London or anything else.
"""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC; raise ``ValueError`` for naive datetimes."""
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"naive datetime is not allowed (no timezone): {value.isoformat()}")
    return value.astimezone(UTC)


def format_utc(value: datetime) -> str:
    """Format an aware datetime as ISO 8601 UTC with a ``Z`` suffix."""
    return ensure_utc(value).isoformat().replace("+00:00", "Z")


def parse_utc(text: str) -> datetime:
    """Parse an ISO 8601 timestamp that carries an explicit offset (or ``Z``) into UTC."""
    return ensure_utc(datetime.fromisoformat(text))
