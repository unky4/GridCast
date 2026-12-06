"""CLI: ``python -m gridcast backfill | ingest | raw-cleanup``.

Exit codes: 0 succeeded, 1 failed, 2 invalid arguments/configuration, 3 partial (some
sources or chunks failed; see the JSON result and ``ops.pipeline_runs``).
"""

import argparse
import json
import logging
from datetime import date, timedelta

from pydantic import SecretStr
from sqlalchemy import Engine

from gridcast.config import Settings
from gridcast.db import (
    DatabaseConfigError,
    create_db_engine,
    is_local_url,
    normalize_database_url,
)
from gridcast.ingestion import elexon, open_meteo
from gridcast.ingestion.fixtures import (
    ELEXON_FIXTURE_BASE_URL,
    OPEN_METEO_FIXTURE_BASE_URL,
    fixture_transports,
)
from gridcast.ingestion.http import JsonHttpClient, RequestBudget, RetryPolicy
from gridcast.ingestion.load import cleanup_raw_batches
from gridcast.ingestion.pipeline import (
    DEFAULT_BACKFILL_MAX_DAYS,
    DEFAULT_LOOKBACK_HOURS,
    IngestionContext,
    plan_backfill,
    run_backfill,
    run_ingest,
)
from gridcast.timeutils import LONDON, format_utc, utc_now

logger = logging.getLogger(__name__)

EXIT_USAGE = 2
DEFAULT_RAW_RETENTION_DAYS = 14


def _iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO date (YYYY-MM-DD): {value!r}") from None


def _fixture_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--fixtures",
        action="store_true",
        help="use the SYNTHETIC offline fake APIs instead of the network; rows are stored "
        "with source='synthetic' (local databases only)",
    )


def add_ingestion_parsers(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    backfill = commands.add_parser(
        "backfill",
        help="load historical Elexon INDO demand for settlement dates [start, end)",
        description=(
            "Fetch INDO demand for GB settlement dates in the half-open range [START, END) "
            "in chunks of at most 28 days, validate and upsert it. Re-running is safe: "
            "identical data is not duplicated, and chunks already complete are skipped "
            "unless --refetch is given."
        ),
    )
    backfill.add_argument("--start", required=True, type=_iso_date, help="first date (YYYY-MM-DD)")
    backfill.add_argument(
        "--end", required=True, type=_iso_date, help="end date, EXCLUSIVE (YYYY-MM-DD)"
    )
    backfill.add_argument(
        "--max-days",
        type=int,
        default=DEFAULT_BACKFILL_MAX_DAYS,
        help=f"refuse longer ranges (default {DEFAULT_BACKFILL_MAX_DAYS}, hard limit 731)",
    )
    backfill.add_argument(
        "--dry-run",
        action="store_true",
        help="print the chunk plan and request count; no network or database access",
    )
    backfill.add_argument(
        "--refetch", action="store_true", help="also fetch chunks that are already complete"
    )
    _fixture_flag(backfill)
    backfill.add_argument(
        "--fixture-variant",
        choices=("initial", "revised"),
        default="initial",
        help=argparse.SUPPRESS,
    )

    ingest = commands.add_parser(
        "ingest",
        help="incremental update: recent demand (overlapping window) + current city weather",
        description=(
            "Re-fetch demand for the last LOOKBACK hours (extended back to the stored "
            "watermark after an outage, at most 168 h) and one weather forecast snapshot per "
            "configured location. Demand failure => failed; weather-only failure => partial."
        ),
    )
    ingest.add_argument(
        "--lookback-hours",
        type=int,
        default=DEFAULT_LOOKBACK_HOURS,
        help=f"overlap window in hours, 1-168 (default {DEFAULT_LOOKBACK_HOURS})",
    )
    _fixture_flag(ingest)
    ingest.add_argument(
        "--fixture-variant",
        choices=("initial", "revised"),
        default="initial",
        help=argparse.SUPPRESS,
    )

    cleanup = commands.add_parser(
        "raw-cleanup",
        help="delete raw.ingestion_batches older than the retention period (dry run by default)",
        description=(
            "Retention for raw response samples only; core demand and weather rows are never "
            "deleted. Without --execute nothing is deleted."
        ),
    )
    cleanup.add_argument(
        "--older-than-days",
        type=int,
        default=DEFAULT_RAW_RETENTION_DAYS,
        help=f"retention in days, at least 1 (default {DEFAULT_RAW_RETENTION_DAYS})",
    )
    cleanup.add_argument("--execute", action="store_true", help="actually delete")


def _writer_url(settings: Settings) -> SecretStr:
    if settings.database_url is None:
        raise DatabaseConfigError("DATABASE_URL is not set (see .env.example)")
    return settings.database_url


def _check_fixture_target(settings: Settings, url: SecretStr) -> None:
    if settings.gridcast_env == "cloud" or not is_local_url(normalize_database_url(url)):
        raise DatabaseConfigError("--fixtures is only allowed against a local database")


def _context(
    settings: Settings, engine: Engine, run_id: str, *, fixtures: bool, variant: str, budget: int
) -> IngestionContext:
    shared_budget = RequestBudget(budget)
    retry = RetryPolicy(max_attempts=settings.http_max_attempts)
    elexon_transport = open_meteo_transport = None
    elexon_url, open_meteo_url = settings.elexon_base_url, settings.open_meteo_base_url
    if fixtures:
        elexon_transport, open_meteo_transport = fixture_transports(utc_now, variant=variant)
        elexon_url, open_meteo_url = ELEXON_FIXTURE_BASE_URL, OPEN_METEO_FIXTURE_BASE_URL
    return IngestionContext(
        engine=engine,
        run_id=run_id,
        clock=utc_now,
        elexon_client=JsonHttpClient(
            elexon_url,
            budget=shared_budget,
            timeout_s=settings.http_timeout_s,
            retry=retry,
            transport=elexon_transport,
            source="elexon",
        ),
        open_meteo_client=JsonHttpClient(
            open_meteo_url,
            budget=shared_budget,
            timeout_s=settings.http_timeout_s,
            retry=retry,
            transport=open_meteo_transport,
            source="open_meteo",
        ),
        locations=settings.weather_locations,
        demand_source="synthetic" if fixtures else elexon.SOURCE,
        weather_source="synthetic" if fixtures else open_meteo.SOURCE,
    )


def _print(result: dict[str, object]) -> None:
    print(json.dumps(result, indent=2, default=str))  # noqa: T201 - command result on stdout


def run_backfill_command(settings: Settings, run_id: str, args: argparse.Namespace) -> int:
    today = utc_now().astimezone(LONDON).date()
    try:
        plan = plan_backfill(
            args.start,
            args.end,
            today=today,
            max_days=args.max_days,
            max_attempts=settings.http_max_attempts,
        )
    except ValueError as error:
        logger.error("invalid backfill range", extra={"error": str(error)})
        return EXIT_USAGE
    if args.dry_run:
        _print({"status": "dry_run", "data_label": _label(args.fixtures), **plan.as_dict()})
        return 0
    try:
        url = _writer_url(settings)
        if args.fixtures:
            _check_fixture_target(settings, url)
    except DatabaseConfigError as error:
        logger.error("database configuration error", extra={"error": str(error)})
        return EXIT_USAGE
    engine = create_db_engine(url, application_name="gridcast-backfill")
    ctx = _context(
        settings,
        engine,
        run_id,
        fixtures=args.fixtures,
        variant=args.fixture_variant,
        budget=plan.max_requests,
    )
    try:
        summary = run_backfill(ctx, plan, refetch=args.refetch)
    finally:
        ctx.elexon_client.close()
        ctx.open_meteo_client.close()
        engine.dispose()
    _print({"data_label": _label(args.fixtures), **summary.as_dict()})
    return summary.exit_code


def run_ingest_command(settings: Settings, run_id: str, args: argparse.Namespace) -> int:
    try:
        url = _writer_url(settings)
        if args.fixtures:
            _check_fixture_target(settings, url)
    except DatabaseConfigError as error:
        logger.error("database configuration error", extra={"error": str(error)})
        return EXIT_USAGE
    if not 1 <= args.lookback_hours <= 168:
        logger.error("--lookback-hours must be between 1 and 168")
        return EXIT_USAGE
    engine = create_db_engine(url, application_name="gridcast-ingest")
    # At most one demand request (the window is <= 8 settlement dates) + one per location,
    # each with its retries; +1 request of slack.
    budget = (2 + len(settings.weather_locations)) * settings.http_max_attempts
    ctx = _context(
        settings,
        engine,
        run_id,
        fixtures=args.fixtures,
        variant=args.fixture_variant,
        budget=budget,
    )
    try:
        summary = run_ingest(ctx, lookback_hours=args.lookback_hours)
    finally:
        ctx.elexon_client.close()
        ctx.open_meteo_client.close()
        engine.dispose()
    _print({"data_label": _label(args.fixtures), **summary.as_dict()})
    return summary.exit_code


def run_raw_cleanup_command(settings: Settings, _run_id: str, args: argparse.Namespace) -> int:
    if args.older_than_days < 1:
        logger.error("--older-than-days must be at least 1")
        return EXIT_USAGE
    try:
        url = _writer_url(settings)
    except DatabaseConfigError as error:
        logger.error("database configuration error", extra={"error": str(error)})
        return EXIT_USAGE
    cutoff = utc_now() - timedelta(days=args.older_than_days)
    engine = create_db_engine(url, application_name="gridcast-raw-cleanup")
    try:
        cleanup = cleanup_raw_batches(engine, cutoff, execute=args.execute)
    finally:
        engine.dispose()
    deleted = cleanup.deleted_batches
    result = {
        "status": "deleted" if args.execute else "dry_run",
        "cutoff": format_utc(cutoff),
        "expired": cleanup.expired,
        "deleted_batches": deleted,
    }
    logger.info("raw cleanup", extra={"mode": result["status"], "deleted": deleted})
    _print(result)
    return 0


def _label(fixtures: bool) -> str:
    return "SYNTHETIC" if fixtures else "REAL"
