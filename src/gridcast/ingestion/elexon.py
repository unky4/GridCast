"""Elexon Insights INDO (Initial National Demand Outturn): request planning and validation.

Source contract (verified against the OpenAPI document and real responses on 2026-12-06;
see docs/DATA_CONTRACT.md, "Source: Elexon INDO"):

- ``GET {base}/demand/outturn?settlementDateFrom=YYYY-MM-DD&settlementDateTo=YYYY-MM-DD
  &format=json`` returns ``{"metadata": {"datasets": ["INDO", "ITSDO"]}, "data": [...]}``.
- Both dates are inclusive GB settlement dates (Europe/London days). The server rejects
  ranges longer than **28 days inclusive** with HTTP 400 (not stated in the OpenAPI text).
- Each row: ``publishTime`` (UTC, nullable), ``startTime`` (UTC interval start),
  ``settlementDate``, ``settlementPeriod``, ``initialDemandOutturn`` (INDO, MW, integer,
  nullable) and ``initialTransmissionSystemDemandOutturn`` (ITSDO, a DIFFERENT metric that
  includes station load, pumping and exports; ignored here).
- History is available back to at least 2020; future dates return ``data: []``.

GridCast stores only INDO (metric code ``indo``) and uses this one endpoint for both
backfill and incremental ingestion, so the two can never mix different demand definitions.

Validation policy: *structure* problems (not a JSON object, no ``data`` list, a required field
missing from a row, INDO absent from ``metadata.datasets``) mean the response is not what we
think it is, so the **whole response is rejected** (``schema_mismatch``). *Value* problems
in individual rows reject **only that row**, counted by reason; the interval then stays
missing (visible to ``demand_gaps``) instead of being filled. Suspicious-but-possible
values are **flagged** (counted) and kept.
"""

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from gridcast.ingestion.http import SourceError
from gridcast.ingestion.validation import ValidationReport
from gridcast.settlement import HALF_HOUR, settlement_period_start
from gridcast.timeutils import ensure_utc, format_utc

SOURCE = "elexon"
METRIC = "indo"
DEMAND_OUTTURN_PATH = "demand/outturn"
DATASET_CODE = "INDO"
MAX_DAYS_PER_REQUEST = 28  # server-enforced: "must not exceed 28 days" (inclusive)

VALUE_FIELD = "initialDemandOutturn"
REQUIRED_FIELDS = frozenset(
    {"publishTime", "startTime", "settlementDate", "settlementPeriod", VALUE_FIELD}
)
KNOWN_FIELDS = REQUIRED_FIELDS | {"initialTransmissionSystemDemandOutturn"}

# Hard bounds (the database CHECK constraint) reject; plausibility bounds only flag.
# GB INDO observed 2020-2026 lies roughly between 13 and 50 GW.
HARD_MIN_MW, HARD_MAX_MW = 0, 100_000
PLAUSIBLE_MIN_MW, PLAUSIBLE_MAX_MW = 10_000, 65_000


@dataclass(frozen=True)
class DateChunk:
    """Inclusive range of settlement dates fetched by one request."""

    first: date
    last: date

    @property
    def days(self) -> int:
        return (self.last - self.first).days + 1

    def params(self) -> dict[str, str]:
        return {
            "settlementDateFrom": self.first.isoformat(),
            "settlementDateTo": self.last.isoformat(),
            "format": "json",
        }


def plan_chunks(
    first: date, end_exclusive: date, days_per_chunk: int = MAX_DAYS_PER_REQUEST
) -> list[DateChunk]:
    """Split settlement dates [first, end_exclusive) into request-sized inclusive chunks."""
    if not 1 <= days_per_chunk <= MAX_DAYS_PER_REQUEST:
        raise ValueError(f"days_per_chunk must be between 1 and {MAX_DAYS_PER_REQUEST}")
    if end_exclusive <= first:
        raise ValueError("end date must be after start date")
    chunks = []
    current = first
    while current < end_exclusive:
        last = min(current + timedelta(days=days_per_chunk - 1), end_exclusive - timedelta(1))
        chunks.append(DateChunk(current, last))
        current = last + timedelta(days=1)
    return chunks


@dataclass(frozen=True)
class DemandRecord:
    """One validated INDO observation in canonical form."""

    interval_start: datetime  # UTC
    settlement_date: date
    settlement_period: int
    demand_mw: int
    published_at: datetime | None  # source publishTime; never inferred

    @property
    def version_hash(self) -> str:
        """Content hash of the revision identity (same fields as uq_demand_versions_identity)."""
        published = format_utc(self.published_at) if self.published_at else ""
        key = f"{SOURCE}|{METRIC}|{format_utc(self.interval_start)}|{self.demand_mw}|{published}"
        return hashlib.sha256(key.encode()).hexdigest()

    def to_row(self, *, source: str, seen_at: datetime) -> dict[str, Any]:
        """JSON-ready object for ``upsert_demand_versions.sql``."""
        return {
            "source": source,
            "metric": METRIC,
            "interval_start": format_utc(self.interval_start),
            "settlement_date": self.settlement_date.isoformat(),
            "settlement_period": self.settlement_period,
            "demand_mw": self.demand_mw,
            "published_at": format_utc(self.published_at) if self.published_at else None,
            "seen_at": format_utc(seen_at),
        }


@dataclass(frozen=True)
class DemandParseResult:
    records: list[DemandRecord]
    report: ValidationReport


class _RowRejected(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def parse_demand_response(payload: Any, *, retrieved_at: datetime) -> DemandParseResult:
    """Validate an ``/demand/outturn`` JSON payload; raise SourceError on schema mismatch."""
    rows = _check_structure(payload)
    report = ValidationReport(received=len(rows))
    unexpected = sorted({key for row in rows for key in row} - KNOWN_FIELDS)
    report.unexpected_fields = unexpected[:20]
    if unexpected:
        report.flags["unexpected_fields"] = len(unexpected)

    candidates: list[DemandRecord] = []
    for index, row in enumerate(rows):
        key = str(row.get("startTime", f"row {index}"))
        try:
            record = _parse_row(row, retrieved_at)
        except _RowRejected as rejection:
            report.reject(rejection.reason, key)
            continue
        if not PLAUSIBLE_MIN_MW <= record.demand_mw <= PLAUSIBLE_MAX_MW:
            report.flags["implausible_mw"] += 1
        candidates.append(record)

    records = _resolve_duplicates(candidates, report)
    report.accepted = len(records)
    return DemandParseResult(records, report)


def _check_structure(payload: Any) -> list[Mapping[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise SourceError("schema_mismatch", "expected a JSON object with a 'data' list")
    metadata = payload.get("metadata")
    if metadata is not None:
        datasets = metadata.get("datasets") if isinstance(metadata, dict) else None
        if not isinstance(datasets, list) or DATASET_CODE not in datasets:
            raise SourceError(
                "schema_mismatch", f"metadata.datasets does not include {DATASET_CODE}"
            )
    rows = payload["data"]
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise SourceError("schema_mismatch", f"data[{index}] is not an object")
        missing = REQUIRED_FIELDS - row.keys()
        if missing:
            raise SourceError(
                "schema_mismatch", f"data[{index}] lacks field(s): {', '.join(sorted(missing))}"
            )
    return rows


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise _RowRejected("bad_timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _RowRejected("bad_timestamp") from None
    if parsed.tzinfo is None:
        raise _RowRejected("naive_timestamp")  # never guess a time zone
    return ensure_utc(parsed)


def _parse_row(row: Mapping[str, Any], retrieved_at: datetime) -> DemandRecord:
    start = _parse_timestamp(row["startTime"])
    if start.timestamp() % HALF_HOUR.total_seconds() != 0:
        raise _RowRejected("not_half_hour")

    try:
        settlement_date = date.fromisoformat(str(row["settlementDate"]))
    except ValueError:
        raise _RowRejected("bad_settlement_date") from None
    period = row["settlementPeriod"]
    if not isinstance(period, int) or isinstance(period, bool):
        raise _RowRejected("bad_settlement_period")
    try:
        expected_start = settlement_period_start(settlement_date, period)
    except ValueError:
        raise _RowRejected("bad_settlement_period") from None
    if expected_start != start:
        # startTime and (settlementDate, settlementPeriod) disagree: e.g. DST mishandled.
        raise _RowRejected("settlement_mismatch")

    interval_end = start + HALF_HOUR
    if interval_end > retrieved_at:
        raise _RowRejected("interval_not_ended")  # an outturn cannot exist yet

    value = row[VALUE_FIELD]
    if value is None:
        raise _RowRejected("missing_value")  # left missing, never filled
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _RowRejected("non_numeric")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise _RowRejected("non_integer")
    demand_mw = int(value)
    if not HARD_MIN_MW <= demand_mw <= HARD_MAX_MW:
        raise _RowRejected("out_of_bounds")

    published_at = None
    if row["publishTime"] is not None:
        published_at = _parse_timestamp(row["publishTime"])
        if published_at < interval_end:
            raise _RowRejected("published_before_interval_end")
        if published_at > retrieved_at + timedelta(minutes=5):
            raise _RowRejected("published_in_future")

    return DemandRecord(start, settlement_date, period, demand_mw, published_at)


def _resolve_duplicates(
    records: Sequence[DemandRecord], report: ValidationReport
) -> list[DemandRecord]:
    """Drop exact repeats; reject contradictory rows (same interval and publication time,
    different values). Rows that differ in publication time are distinct versions."""
    by_key: dict[tuple[datetime, datetime | None], list[DemandRecord]] = {}
    for record in records:
        by_key.setdefault((record.interval_start, record.published_at), []).append(record)
    kept: list[DemandRecord] = []
    for (start, _), group in by_key.items():
        values = {record.demand_mw for record in group}
        if len(values) > 1:
            for _record in group:
                report.reject("conflicting_duplicate", format_utc(start))
            continue
        kept.append(group[0])
        report.duplicates_dropped += len(group) - 1
    kept.sort(
        key=lambda record: (
            record.interval_start,
            format_utc(record.published_at or record.interval_start),
        )
    )
    return kept
