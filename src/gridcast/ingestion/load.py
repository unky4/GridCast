"""Database side of ingestion: run log, raw batches, demand/weather upserts, coverage.

Every function takes either an ``Engine`` (and opens its own short transaction) or a
``Connection`` that the caller already holds inside :func:`gridcast.db.transaction`. No
function here performs network I/O, so a transaction is never open while waiting for an API.
"""

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Engine

from gridcast.db import transaction
from gridcast.ingestion.http import FetchResult
from gridcast.queries import load_sql

MAX_SAMPLE_BYTES = 64 * 1024  # database CHECK allows 256 kB; keep samples well below
MAX_SAMPLE_ITEMS = 48  # one settlement day of demand rows
MAX_DETAILS_BYTES = 60_000  # database CHECK allows 65,536
_CODE_SHA = re.compile(r"^[0-9a-f]{7,40}$")


def code_sha() -> str | None:
    """Git commit of the running code, if the environment states it (CI sets GITHUB_SHA)."""
    for name in ("GRIDCAST_CODE_SHA", "GITHUB_SHA"):
        value = os.environ.get(name, "").strip().lower()
        if _CODE_SHA.match(value):
            return value
    return None


# --- run log ------------------------------------------------------------------------------


def start_run(
    engine: Engine,
    *,
    run_id: str,
    kind: str,
    started_at: datetime,
    issued_at: datetime | None = None,
    invocation_key: str | None = None,
) -> None:
    with transaction(engine) as connection:
        connection.execute(
            load_sql("pipeline_run_start"),
            {
                "run_id": run_id,
                "kind": kind,
                "invocation_key": invocation_key,
                "issued_at": issued_at,
                "started_at": started_at,
                "code_sha": code_sha(),
            },
        )


def finish_run(
    engine: Engine,
    *,
    run_id: str,
    status: str,
    rows_read: int,
    rows_written: int,
    rows_rejected: int,
    watermark: datetime | None,
    details: dict[str, Any],
    error_summary: str | None,
) -> None:
    with transaction(engine) as connection:
        result = connection.execute(
            load_sql("pipeline_run_finish"),
            {
                "run_id": run_id,
                "status": status,
                "rows_read": rows_read,
                "rows_written": rows_written,
                "rows_rejected": rows_rejected,
                "watermark": watermark,
                "details": json.dumps(bounded_details(details), default=str),
                "error_summary": error_summary[:2000] if error_summary else None,
            },
        )
        if result.rowcount != 1:
            raise RuntimeError(f"pipeline run {run_id} was not in status 'running'")


def bounded_details(details: dict[str, Any]) -> dict[str, Any]:
    """Keep run details under the size limit by dropping examples, then chunk lists."""
    if len(json.dumps(details, default=str)) <= MAX_DETAILS_BYTES:
        return details
    slim = json.loads(json.dumps(details, default=str))
    for outcome in slim.get("outcomes", []):
        if isinstance(outcome, dict) and isinstance(outcome.get("validation"), dict):
            outcome["validation"].pop("examples", None)
    if len(json.dumps(slim)) <= MAX_DETAILS_BYTES:
        return slim
    outcomes = slim.pop("outcomes", [])
    slim["outcomes_truncated"] = len(outcomes)
    slim["failed_outcomes"] = [o for o in outcomes if o.get("status") == "failed"][:20]
    return slim


# --- raw batches --------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchRecord:
    source: str
    endpoint: str
    fetch: FetchResult
    fetch_start: datetime | None
    fetch_end: datetime | None
    record_count: int
    load_status: str  # loaded | empty | rejected
    rows_accepted: int
    rows_rejected: int
    metadata: dict[str, Any]


def bounded_sample(
    payload: Any, max_items: int = MAX_SAMPLE_ITEMS, max_bytes: int = MAX_SAMPLE_BYTES
) -> tuple[Any, bool]:
    """Return (sample, truncated): the payload itself if small, else its lists shortened."""
    if len(json.dumps(payload, default=str)) <= max_bytes:
        return payload, False
    if isinstance(payload, dict):
        sample = {
            key: (value[:max_items] if isinstance(value, list) else value)
            for key, value in payload.items()
        }
        if len(json.dumps(sample, default=str)) <= max_bytes:
            return sample, True
    return {"sample_omitted": "payload exceeds sample size limit"}, True


def insert_batch(connection: Connection, run_id: str, batch: BatchRecord) -> int:
    sample, truncated = bounded_sample(batch.fetch.data)
    metadata = {
        "url": batch.fetch.url,
        "attempts": batch.fetch.attempts,
        "elapsed_ms": batch.fetch.elapsed_ms,
        "content_type": batch.fetch.content_type,
        "response_bytes": len(batch.fetch.body),
        **batch.metadata,
    }
    return connection.execute(
        load_sql("insert_ingestion_batch"),
        {
            "run_id": run_id,
            "source": batch.source,
            "endpoint": batch.endpoint,
            "request_params": json.dumps(batch.fetch.params),
            "fetch_start": batch.fetch_start,
            "fetch_end": batch.fetch_end,
            "retrieved_at": batch.fetch.retrieved_at,
            "http_status": batch.fetch.status_code,
            "record_count": batch.record_count,
            "checksum_sha256": batch.fetch.checksum_sha256,
            "response_metadata": json.dumps(metadata, default=str),
            "payload_sample": json.dumps(sample, default=str),
            "sample_truncated": truncated,
            "load_status": batch.load_status,
            "rows_accepted": batch.rows_accepted,
            "rows_rejected": batch.rows_rejected,
        },
    ).scalar_one()


def record_batch(engine: Engine, run_id: str, batch: BatchRecord) -> int:
    """Insert a batch in its own transaction (used when nothing goes to core)."""
    with transaction(engine) as connection:
        return insert_batch(connection, run_id, batch)


# --- core upserts -------------------------------------------------------------------------


@dataclass(frozen=True)
class UpsertCounts:
    inserted: int  # new versions (first sight of an interval, or a revision)
    unchanged: int  # identical versions seen again: only last_seen_at advanced
    revisions: int  # inserted versions whose interval already had another version


def upsert_demand(
    connection: Connection, rows: Sequence[dict[str, Any]], run_id: str
) -> UpsertCounts:
    if not rows:
        return UpsertCounts(0, 0, 0)
    result = connection.execute(
        load_sql("upsert_demand_versions"), {"rows": json.dumps(list(rows)), "run_id": run_id}
    ).all()
    inserted_ids = [row.demand_version_id for row in result if row.inserted]
    revisions = 0
    if inserted_ids:
        revisions = connection.execute(
            load_sql("count_revised_intervals"), {"version_ids": inserted_ids}
        ).scalar_one()
    return UpsertCounts(len(inserted_ids), len(result) - len(inserted_ids), revisions)


def insert_weather(connection: Connection, rows: Sequence[dict[str, Any]], run_id: str) -> int:
    if not rows:
        return 0
    result = connection.execute(
        load_sql("upsert_weather_forecasts"), {"rows": json.dumps(list(rows)), "run_id": run_id}
    ).all()
    return len(result)


# --- coverage -----------------------------------------------------------------------------


def demand_watermark(engine: Engine, source: str, metric: str) -> datetime | None:
    with transaction(engine, read_only=True) as connection:
        return connection.execute(
            load_sql("demand_watermark"), {"source": source, "metric": metric}
        ).scalar_one()


def demand_interval_count(
    engine: Engine, source: str, metric: str, start: datetime, end: datetime
) -> int:
    with transaction(engine, read_only=True) as connection:
        return connection.execute(
            load_sql("demand_interval_count"),
            {"source": source, "metric": metric, "start": start, "end": end},
        ).scalar_one()


@dataclass(frozen=True)
class Gap:
    start: datetime
    end: datetime
    missing_intervals: int


def demand_gaps(
    engine: Engine, source: str, metric: str, start: datetime, end: datetime
) -> list[Gap]:
    if end <= start:
        return []
    with transaction(engine, read_only=True) as connection:
        rows = connection.execute(
            load_sql("demand_gaps"),
            {"source": source, "metric": metric, "start": start, "end": end},
        ).all()
    return [Gap(row.gap_start, row.gap_end, row.missing_intervals) for row in rows]


# --- retention ----------------------------------------------------------------------------


@dataclass(frozen=True)
class CleanupResult:
    expired: list[dict[str, Any]]  # per source: batches, oldest, newest
    deleted_batches: int


def cleanup_raw_batches(engine: Engine, cutoff: datetime, *, execute: bool) -> CleanupResult:
    """Preview (default) or delete raw batches retrieved before ``cutoff``.

    Only ``raw.ingestion_batches`` is touched. Weather rows that referenced a deleted batch
    keep their data; their ``ingestion_batch_id`` becomes NULL (ON DELETE SET NULL).
    """
    with transaction(engine, read_only=not execute) as connection:
        expired = [
            dict(row._mapping)
            for row in connection.execute(load_sql("raw_batches_expired"), {"cutoff": cutoff})
        ]
        deleted = 0
        if execute:
            deleted = len(
                connection.execute(load_sql("delete_expired_raw_batches"), {"cutoff": cutoff}).all()
            )
    return CleanupResult(expired, deleted)
