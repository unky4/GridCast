"""Command-line interface: ``python -m gridcast <command>``.

Subcommands are added only when they are implemented. Each invocation gets a
run ID that is attached to every log line it produces.
"""

import argparse
import json
import logging
import sys
from collections.abc import Callable, Sequence
from datetime import datetime

from pydantic import ValidationError

from gridcast import __version__
from gridcast.config import Settings, describe_validation_error
from gridcast.db import create_db_engine
from gridcast.db_commands import add_db_parser, run_db
from gridcast.ingestion.commands import (
    add_ingestion_parsers,
    run_backfill_command,
    run_ingest_command,
    run_raw_cleanup_command,
)
from gridcast.jobs.commands import add_job_parsers, mutation_lock, run_job
from gridcast.logging import bind_run_id, configure_logging, new_run_id
from gridcast.modeling.backtest import add_backtest_parser, run_backtest
from gridcast.modeling.train import add_train_parser, run_train
from gridcast.timeutils import LONDON, format_utc, utc_now

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gridcast",
        description="GridCast: batch forecasting of Great Britain electricity demand.",
    )
    parser.add_argument("--version", action="version", version=f"gridcast {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser(
        "smoke",
        help="check installation and configuration (no network or database access)",
        description="Offline self-check: package import, settings, clock and time-zone data.",
    )
    add_db_parser(commands)
    add_ingestion_parsers(commands)
    add_train_parser(commands)
    add_backtest_parser(commands)
    add_job_parsers(commands)
    return parser


def run_smoke(settings: Settings, run_id: str, _args: argparse.Namespace) -> int:
    """Offline checks only: nothing here may contact a network service or database."""
    now = utc_now()
    winter_offset = datetime(2026, 1, 15, 12, tzinfo=LONDON).utcoffset()
    summer_offset = datetime(2026, 7, 15, 12, tzinfo=LONDON).utcoffset()
    checks = {
        "package_version": __version__,
        "utc_clock_is_aware": now.tzinfo is not None and now.utcoffset() is not None,
        "europe_london_tz_ok": (
            winter_offset is not None
            and summer_offset is not None
            and winter_offset.total_seconds() == 0
            and summer_offset.total_seconds() == 3600
        ),
    }
    ok = bool(checks["utc_clock_is_aware"] and checks["europe_london_tz_ok"])
    result = {
        "status": "ok" if ok else "failed",
        "run_id": run_id,
        "checked_at": format_utc(now),
        "checks": checks,
        "settings": settings.redacted_summary(),
    }
    print(json.dumps(result, indent=2))  # noqa: T201 - command result goes to stdout
    log = logger.info if ok else logger.error
    log("smoke completed", extra={"status": result["status"]})
    return 0 if ok else 1


COMMANDS: dict[str, Callable[[Settings, str, argparse.Namespace], int]] = {
    **{
        name: run_job
        for name in ("forecast", "monitor", "batch", "rollback", "recover-lock", "storage")
    },
    "smoke": run_smoke,
    "train": run_train,
    "backtest": run_backtest,
    "db": run_db,
    "backfill": run_backfill_command,
    "ingest": run_ingest_command,
    "raw-cleanup": run_raw_cleanup_command,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        settings = Settings()
    except ValidationError as error:
        # Logging is not configured yet (the log level itself may be invalid).
        print("Invalid GridCast configuration:", file=sys.stderr)  # noqa: T201
        for line in describe_validation_error(error):
            print(f"  {line}", file=sys.stderr)  # noqa: T201
        return 2

    configure_logging(settings.log_level, secrets=settings.secret_values())
    with bind_run_id(new_run_id()) as run_id:
        logger.info(
            "command started",
            extra={"command": args.command, "gridcast_env": settings.gridcast_env},
        )
        try:
            if getattr(args, "fixtures", False):
                from gridcast.ingestion.commands import _check_fixture_target, _writer_url

                try:
                    _check_fixture_target(settings, _writer_url(settings))
                except ValueError as error:
                    logger.error(str(error))
                    return 2
            if (
                args.command
                in (
                    "forecast",
                    "monitor",
                    "batch",
                    "rollback",
                    "train",
                    "backtest",
                    "ingest",
                    "backfill",
                    "raw-cleanup",
                )
                and settings.database_url
                and not getattr(args, "dry_run", False)
            ):
                engine = create_db_engine(settings.database_url)
                try:
                    with mutation_lock(engine, run_id):
                        return COMMANDS[args.command](settings, run_id, args)
                finally:
                    engine.dispose()
            return COMMANDS[args.command](settings, run_id, args)
        except Exception:
            # Not swallowed: logged with traceback (through the redacting formatter)
            # and reported to the caller as a non-zero exit code.
            logger.exception("command failed", extra={"command": args.command})
            return 1
