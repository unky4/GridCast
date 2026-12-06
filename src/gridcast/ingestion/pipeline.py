"""``backfill`` and ``ingest`` orchestration: extract -> validate -> load, with run status.

Unit of work: one HTTP response. For each response the job (1) fetches it with no database
connection in use, (2) validates it in memory, then (3) opens ONE short transaction that
records the raw batch and upserts its rows. A failure inside (3) rolls back both, so a batch
row never exists without its data or vice versa. Completed responses stay committed, so a
re-run only has to repeat what failed, and repeating a response is harmless (idempotent).

Status rules (stored in ``ops.pipeline_runs.status``):

- backfill: ``succeeded`` if every chunk loaded or was already complete; ``partial`` if some
  chunks failed and others loaded; ``failed`` if nothing could be loaded.
- ingest: demand is required and weather optional. Demand failed -> ``failed``, whatever
  weather did. Demand loaded but a weather location failed -> ``partial``. Everything
  loaded -> ``succeeded``.

Forecast publication rule (used by the batch job): the default
``stale_data_policy = "stop"`` allows publication only if demand ingestion succeeded in the
same batch. Weather is not a model input in v1, so a weather failure does not block it.
"""

import logging
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Engine

from gridcast.config import WeatherLocation
from gridcast.db import transaction
from gridcast.ingestion import elexon, open_meteo
from gridcast.ingestion.elexon import DateChunk, plan_chunks
from gridcast.ingestion.http import FetchResult, JsonHttpClient, SourceError
from gridcast.ingestion.load import (
    BatchRecord,
    demand_gaps,
    demand_interval_count,
    demand_watermark,
    finish_run,
    insert_batch,
    insert_weather,
    record_batch,
    start_run,
    upsert_demand,
)
from gridcast.ingestion.validation import ValidationReport
from gridcast.redaction import redact
from gridcast.settlement import HALF_HOUR, settlement_dates_covering, settlement_day_start
from gridcast.timeutils import LONDON, format_utc

logger = logging.getLogger(__name__)

DEFAULT_LOOKBACK_HOURS = 72
MAX_LOOKBACK_HOURS = 168
MAX_CATCH_UP = timedelta(hours=MAX_LOOKBACK_HOURS)  # ingest never reaches further back
DEFAULT_BACKFILL_MAX_DAYS = 365
HARD_BACKFILL_MAX_DAYS = 731
MAX_CONSECUTIVE_CHUNK_FAILURES = 3
STALE_DATA_POLICY = "stop"

SUCCEEDED, PARTIAL, FAILED, SKIPPED = "succeeded", "partial", "failed", "skipped"
EXIT_CODES = {SUCCEEDED: 0, FAILED: 1, PARTIAL: 3}


@dataclass
class Outcome:
    """Result of one unit of work (a demand chunk or a weather location)."""

    name: str
    status: str = SUCCEEDED
    reason: str | None = None
    message: str | None = None
    batch_id: int | None = None
    received: int = 0
    accepted: int = 0
    rejected: int = 0
    inserted: int = 0
    unchanged: int = 0
    revisions: int = 0
    validation: dict[str, Any] | None = None

    def fail(self, error: Exception) -> "Outcome":
        self.status = FAILED
        self.reason = error.reason if isinstance(error, SourceError) else type(error).__name__
        self.message = redact(str(error))[:500]
        return self

    def as_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value not in (None, 0)}

    def log_fields(self) -> dict[str, Any]:
        """Counts for a log line ('name' is reserved by logging.LogRecord; no examples)."""
        fields = self.as_dict()
        fields["unit"] = fields.pop("name")
        fields.pop("validation", None)
        return fields


@dataclass
class IngestionContext:
    engine: Engine
    run_id: str
    clock: Callable[[], datetime]
    elexon_client: JsonHttpClient
    open_meteo_client: JsonHttpClient
    locations: Sequence[WeatherLocation]
    demand_source: str = elexon.SOURCE  # 'synthetic' for fixture runs
    weather_source: str = open_meteo.SOURCE


@dataclass
class RunSummary:
    kind: str
    status: str
    run_id: str
    outcomes: list[Outcome] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]

    def totals(self) -> dict[str, int]:
        return {
            "received": sum(o.received for o in self.outcomes),
            "accepted": sum(o.accepted for o in self.outcomes),
            "rejected": sum(o.rejected for o in self.outcomes),
            "inserted": sum(o.inserted for o in self.outcomes),
            "unchanged": sum(o.unchanged for o in self.outcomes),
            "revisions": sum(o.revisions for o in self.outcomes),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "status": self.status,
            "run_id": self.run_id,
            "totals": self.totals(),
            **self.extra,
            "outcomes": [o.as_dict() for o in self.outcomes],
        }


def floor_half_hour(moment: datetime) -> datetime:
    seconds = int(moment.timestamp()) // 1800 * 1800
    return datetime.fromtimestamp(seconds, moment.tzinfo)


# --- demand -------------------------------------------------------------------------------


def ingest_demand_chunk(ctx: IngestionContext, chunk: DateChunk) -> Outcome:
    """Fetch, validate and load one settlement-date chunk. Never raises for source errors."""
    outcome = Outcome(name=f"demand {chunk.first}..{chunk.last}")
    window = (settlement_day_start(chunk.first), settlement_day_start(chunk.last + timedelta(1)))
    try:
        fetch = ctx.elexon_client.get_json(elexon.DEMAND_OUTTURN_PATH, chunk.params())
    except SourceError as error:
        return outcome.fail(error)

    try:
        parsed = elexon.parse_demand_response(fetch.data, retrieved_at=fetch.retrieved_at)
    except SourceError as error:
        outcome.fail(error)
        outcome.batch_id = _record_unloaded(
            ctx, _demand_batch(ctx, fetch, window, None, "rejected", error, _row_count(fetch))
        )
        return outcome

    report = parsed.report
    _copy_report(outcome, report)
    if report.received == 0:
        error = SourceError("empty_response", "the source returned no rows for this range")
        outcome.fail(error)
        outcome.batch_id = _record_unloaded(
            ctx, _demand_batch(ctx, fetch, window, report, "empty", error)
        )
        return outcome
    if not parsed.records:
        error = SourceError("no_valid_rows", "every row was rejected by validation")
        outcome.fail(error)
        outcome.batch_id = _record_unloaded(
            ctx, _demand_batch(ctx, fetch, window, report, "rejected", error)
        )
        return outcome

    rows = [r.to_row(source=ctx.demand_source, seen_at=fetch.retrieved_at) for r in parsed.records]
    batch = _demand_batch(ctx, fetch, window, report, "loaded")
    try:
        with transaction(ctx.engine) as connection:
            outcome.batch_id = insert_batch(connection, ctx.run_id, batch)
            counts = upsert_demand(connection, rows, ctx.run_id)
    except Exception as error:  # recorded on the outcome and logged; the run status shows it
        logger.exception("demand load failed; transaction rolled back")
        outcome.batch_id = None
        return outcome.fail(error)
    outcome.inserted, outcome.unchanged, outcome.revisions = (
        counts.inserted,
        counts.unchanged,
        counts.revisions,
    )
    logger.info("demand chunk loaded", extra=outcome.log_fields())
    return outcome


# --- weather ------------------------------------------------------------------------------


def ingest_weather_location(ctx: IngestionContext, location: WeatherLocation) -> Outcome:
    outcome = Outcome(name=f"weather {location.code}")
    try:
        fetch = ctx.open_meteo_client.get_json(
            open_meteo.FORECAST_PATH, open_meteo.forecast_params(location)
        )
    except SourceError as error:
        return outcome.fail(error)
    extra = {"location_code": location.code}
    try:
        parsed = open_meteo.parse_forecast_response(fetch.data, location)
    except SourceError as error:
        outcome.fail(error)
        batch = _batch(
            ctx.weather_source,
            open_meteo.FORECAST_PATH,
            fetch,
            None,
            None,
            "rejected",
            error=error,
            extra=extra,
        )
        outcome.batch_id = _record_unloaded(ctx, batch)
        return outcome
    report = parsed.report
    _copy_report(outcome, report)
    extra.update(parsed.metadata)
    if not parsed.records:
        error = SourceError("no_valid_rows", "every hour was rejected by validation")
        outcome.fail(error)
        batch = _batch(
            ctx.weather_source,
            open_meteo.FORECAST_PATH,
            fetch,
            None,
            report,
            "rejected",
            error=error,
            extra=extra,
        )
        outcome.batch_id = _record_unloaded(ctx, batch)
        return outcome
    window = (parsed.records[0].valid_at, parsed.records[-1].valid_at + timedelta(hours=1))
    batch = _batch(
        ctx.weather_source, open_meteo.FORECAST_PATH, fetch, window, report, "loaded", extra=extra
    )
    try:
        with transaction(ctx.engine) as connection:
            outcome.batch_id = insert_batch(connection, ctx.run_id, batch)
            rows = [
                r.to_row(
                    source=ctx.weather_source,
                    location=location,
                    retrieved_at=fetch.retrieved_at,
                    ingestion_batch_id=outcome.batch_id,
                )
                for r in parsed.records
            ]
            outcome.inserted = insert_weather(connection, rows, ctx.run_id)
    except Exception as error:  # recorded on the outcome and logged; the run status shows it
        logger.exception("weather load failed; transaction rolled back")
        outcome.batch_id = None
        return outcome.fail(error)
    outcome.unchanged = len(parsed.records) - outcome.inserted
    logger.info("weather snapshot loaded", extra=outcome.log_fields())
    return outcome


# --- helpers ------------------------------------------------------------------------------


def _row_count(fetch: FetchResult) -> int:
    data = fetch.data.get("data") if isinstance(fetch.data, dict) else None
    return len(data) if isinstance(data, list) else 0


def _copy_report(outcome: Outcome, report: ValidationReport) -> None:
    outcome.received = report.received
    outcome.accepted = report.accepted
    outcome.rejected = report.rejected_total
    outcome.validation = report.as_dict()
    if report.rejected_total:
        logger.warning(
            "rows rejected by validation",
            extra={"unit": outcome.name, "rejected": dict(report.rejected)},
        )


def _batch(
    source: str,
    endpoint: str,
    fetch: FetchResult,
    window: tuple[datetime, datetime] | None,
    report: ValidationReport | None,
    load_status: str,
    *,
    error: SourceError | None = None,
    record_count: int | None = None,
    extra: dict[str, Any] | None = None,
) -> BatchRecord:
    metadata: dict[str, Any] = dict(extra or {})
    if report is not None:
        metadata["validation"] = report.as_dict()
    if error is not None:
        metadata["error"] = {"reason": error.reason, "message": redact(str(error))[:500]}
    return BatchRecord(
        source=source,
        endpoint=endpoint,
        fetch=fetch,
        fetch_start=window[0] if window else None,
        fetch_end=window[1] if window else None,
        record_count=record_count
        if record_count is not None
        else (report.received if report else 0),
        load_status=load_status,
        rows_accepted=report.accepted if report and load_status == "loaded" else 0,
        rows_rejected=report.rejected_total if report else 0,
        metadata=metadata,
    )


def _demand_batch(
    ctx: IngestionContext,
    fetch: FetchResult,
    window: tuple[datetime, datetime],
    report: ValidationReport | None,
    load_status: str,
    error: SourceError | None = None,
    record_count: int | None = None,
) -> BatchRecord:
    return _batch(
        ctx.demand_source,
        elexon.DEMAND_OUTTURN_PATH,
        fetch,
        window,
        report,
        load_status,
        error=error,
        record_count=record_count,
    )


def _record_unloaded(ctx: IngestionContext, batch: BatchRecord) -> int | None:
    """Keep evidence of a response that was received but not loaded into core."""
    try:
        return record_batch(ctx.engine, ctx.run_id, batch)
    except Exception:  # the outcome is already failed; losing the audit row is logged
        logger.exception("could not record the rejected batch")
        return None


def _finish(
    ctx: IngestionContext,
    summary: RunSummary,
    watermark: datetime | None,
) -> RunSummary:
    totals = summary.totals()
    failed = [o for o in summary.outcomes if o.status == FAILED]
    error_summary = None
    if failed:
        error_summary = "; ".join(f"{o.name}: {o.reason}" for o in failed)
    finish_run(
        ctx.engine,
        run_id=ctx.run_id,
        status=summary.status,
        rows_read=totals["received"],
        rows_written=totals["inserted"],
        rows_rejected=totals["rejected"],
        watermark=watermark,
        details=summary.as_dict(),
        error_summary=error_summary,
    )
    log = logger.info if summary.status == SUCCEEDED else logger.warning
    log("run finished", extra={"kind": summary.kind, "status": summary.status, **totals})
    return summary


def _fail_run_on_crash(ctx: IngestionContext, kind: str, error: Exception) -> None:
    """Best effort: an unexpected error must not leave the run row 'running' forever."""
    try:
        finish_run(
            ctx.engine,
            run_id=ctx.run_id,
            status=FAILED,
            rows_read=0,
            rows_written=0,
            rows_rejected=0,
            watermark=None,
            details={"kind": kind, "crash": type(error).__name__},
            error_summary=redact(f"{type(error).__name__}: {error}"),
        )
    except Exception:
        logger.exception("could not mark the run as failed")


# --- backfill -----------------------------------------------------------------------------


@dataclass(frozen=True)
class BackfillPlan:
    start: date
    end: date  # exclusive
    chunks: list[DateChunk]
    max_requests: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "settlement_dates": f"[{self.start}, {self.end})",
            "days": (self.end - self.start).days,
            "chunks": [f"{c.first}..{c.last}" for c in self.chunks],
            "requests_planned": len(self.chunks),
            "max_requests_with_retries": self.max_requests,
        }


def plan_backfill(
    start: date, end: date, *, today: date, max_days: int, max_attempts: int
) -> BackfillPlan:
    """Validate the range and split it into requests. Raises ValueError for bad input."""
    if not 1 <= max_days <= HARD_BACKFILL_MAX_DAYS:
        raise ValueError(f"--max-days must be between 1 and {HARD_BACKFILL_MAX_DAYS}")
    if end <= start:
        raise ValueError("--end must be after --start (the range is [start, end))")
    if end > today + timedelta(days=1):
        raise ValueError(f"--end must not be after {today + timedelta(days=1)} (no future data)")
    days = (end - start).days
    if days > max_days:
        raise ValueError(f"range is {days} days; the limit is --max-days {max_days}")
    chunks = plan_chunks(start, end)
    return BackfillPlan(start, end, chunks, len(chunks) * max_attempts)


def _chunk_is_complete(ctx: IngestionContext, chunk: DateChunk, now: datetime) -> bool:
    start = settlement_day_start(chunk.first)
    end = min(settlement_day_start(chunk.last + timedelta(1)), floor_half_hour(now))
    if end <= start:
        return False
    expected = int((end - start) / HALF_HOUR)
    present = demand_interval_count(ctx.engine, ctx.demand_source, elexon.METRIC, start, end)
    return present >= expected


def run_backfill(ctx: IngestionContext, plan: BackfillPlan, *, refetch: bool) -> RunSummary:
    now = ctx.clock()
    start_run(ctx.engine, run_id=ctx.run_id, kind="backfill", started_at=now)
    summary = RunSummary("backfill", SUCCEEDED, ctx.run_id, extra={"plan": plan.as_dict()})
    try:
        consecutive_failures = 0
        for index, chunk in enumerate(plan.chunks):
            if consecutive_failures >= MAX_CONSECUTIVE_CHUNK_FAILURES:
                for remaining in plan.chunks[index:]:
                    summary.outcomes.append(
                        Outcome(
                            f"demand {remaining.first}..{remaining.last}",
                            status=SKIPPED,
                            reason="stopped_after_consecutive_failures",
                        )
                    )
                break
            if not refetch and _chunk_is_complete(ctx, chunk, now):
                summary.outcomes.append(
                    Outcome(f"demand {chunk.first}..{chunk.last}", SKIPPED, "already_complete")
                )
                continue
            outcome = ingest_demand_chunk(ctx, chunk)
            summary.outcomes.append(outcome)
            consecutive_failures = consecutive_failures + 1 if outcome.status == FAILED else 0

        summary.status = _backfill_status(summary.outcomes)
        window_start = settlement_day_start(plan.start)
        window_end = min(settlement_day_start(plan.end), floor_half_hour(ctx.clock()))
        summary.extra.update(_coverage(ctx, window_start, window_end))
        watermark = demand_watermark(ctx.engine, ctx.demand_source, elexon.METRIC)
        return _finish(ctx, summary, watermark)
    except Exception as error:
        _fail_run_on_crash(ctx, "backfill", error)
        raise


def _backfill_status(outcomes: Sequence[Outcome]) -> str:
    failed = any(o.status == FAILED for o in outcomes)
    stopped = any(o.reason == "stopped_after_consecutive_failures" for o in outcomes)
    usable = any(o.status == SUCCEEDED or o.reason == "already_complete" for o in outcomes)
    if not failed and not stopped:
        return SUCCEEDED
    return PARTIAL if usable else FAILED


def _coverage(ctx: IngestionContext, start: datetime, end: datetime) -> dict[str, Any]:
    gaps = demand_gaps(ctx.engine, ctx.demand_source, elexon.METRIC, start, end)
    return {
        "coverage_window": [format_utc(start), format_utc(end)],
        "missing_intervals": sum(g.missing_intervals for g in gaps),
        "gaps": [
            {
                "start": format_utc(g.start),
                "end": format_utc(g.end),
                "intervals": g.missing_intervals,
            }
            for g in gaps[:20]
        ],
    }


# --- incremental ingest -------------------------------------------------------------------


def ingest_window(
    now: datetime, lookback_hours: int, watermark: datetime | None
) -> tuple[datetime, datetime, bool]:
    """UTC window [start, end) of interval starts to (re)fetch, and whether it was extended.

    The window always overlaps the last ``lookback_hours`` (to pick up late publications and
    revisions). If the stored watermark is older than that, the window is extended back to
    the watermark so no interval is skipped, but never further than ``MAX_CATCH_UP``; a
    longer outage needs an explicit ``backfill``.
    """
    if not 1 <= lookback_hours <= MAX_LOOKBACK_HOURS:
        raise ValueError(f"--lookback-hours must be between 1 and {MAX_LOOKBACK_HOURS}")
    end = floor_half_hour(now)
    start = end - timedelta(hours=lookback_hours)
    extended = False
    if watermark is not None and watermark + HALF_HOUR < start:
        start = max(watermark + HALF_HOUR, end - MAX_CATCH_UP)
        extended = True
    return start, end, extended


def run_ingest(ctx: IngestionContext, *, lookback_hours: int) -> RunSummary:
    now = ctx.clock()
    start_run(ctx.engine, run_id=ctx.run_id, kind="ingest", started_at=now, issued_at=now)
    summary = RunSummary("ingest", SUCCEEDED, ctx.run_id)
    try:
        before = demand_watermark(ctx.engine, ctx.demand_source, elexon.METRIC)
        start, end, extended = ingest_window(now, lookback_hours, before)
        uncovered = None
        if before is not None and before + HALF_HOUR < start:
            # Outage longer than MAX_CATCH_UP: say so instead of silently leaving a hole.
            uncovered = [format_utc(before + HALF_HOUR), format_utc(start)]
            logger.warning(
                "intervals between the watermark and the ingest window are not fetched; "
                "run backfill for them",
                extra={"uncovered_start": uncovered[0], "uncovered_end": uncovered[1]},
            )
        first, last = settlement_dates_covering(start, end)
        demand_outcomes = [
            ingest_demand_chunk(ctx, chunk) for chunk in plan_chunks(first, last + timedelta(1))
        ]
        weather_outcomes = [ingest_weather_location(ctx, loc) for loc in ctx.locations]
        summary.outcomes = demand_outcomes + weather_outcomes

        demand_ok = all(o.status == SUCCEEDED for o in demand_outcomes)
        weather_ok = all(o.status == SUCCEEDED for o in weather_outcomes)
        summary.status = SUCCEEDED if demand_ok and weather_ok else PARTIAL if demand_ok else FAILED
        watermark = demand_watermark(ctx.engine, ctx.demand_source, elexon.METRIC)
        summary.extra.update(
            {
                "window": [format_utc(start), format_utc(end)],
                "window_extended_to_watermark": extended,
                "uncovered_since_watermark": uncovered,
                "settlement_dates": [first.isoformat(), last.isoformat()],
                "demand_status": SUCCEEDED if demand_ok else FAILED,
                "weather_status": SUCCEEDED if weather_ok else FAILED,
                "stale_data_policy": STALE_DATA_POLICY,
                "forecast_publication_allowed": publication_allowed(demand_ok),
                **freshness(watermark, now),
                **_coverage(ctx, start, end),
            }
        )
        return _finish(ctx, summary, watermark)
    except Exception as error:
        _fail_run_on_crash(ctx, "ingest", error)
        raise


def publication_allowed(demand_ok: bool, policy: str = STALE_DATA_POLICY) -> bool:
    """Default policy 'stop': no forecast is published from a batch whose demand failed."""
    if policy != "stop":
        raise ValueError(f"unknown stale data policy {policy!r}")
    return demand_ok


def freshness(watermark: datetime | None, now: datetime) -> dict[str, Any]:
    """Latest source interval and its age (the end of that interval to now)."""
    if watermark is None:
        return {"latest_interval_start": None, "data_age_minutes": None}
    age = now - (watermark + HALF_HOUR)
    return {
        "latest_interval_start": format_utc(watermark),
        "latest_interval_local": watermark.astimezone(LONDON).isoformat(),
        "data_age_minutes": round(age.total_seconds() / 60, 1),
    }
