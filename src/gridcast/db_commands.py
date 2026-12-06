"""``python -m gridcast db ...`` subcommands: check, load-synthetic, query."""

import argparse
import json
import logging
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import SecretStr
from sqlalchemy import text

from gridcast.config import Settings
from gridcast.db import (
    DatabaseConfigError,
    create_db_engine,
    is_local_url,
    normalize_database_url,
    transaction,
)
from gridcast.queries import READ_QUERIES, parse_params, run_read_query
from gridcast.synthetic import load_synthetic_fixtures
from gridcast.timeutils import format_utc, utc_now

logger = logging.getLogger(__name__)

ROLE_URL_FIELDS = {
    "writer": ("database_url", "DATABASE_URL"),
    "api": ("api_database_url", "API_DATABASE_URL"),
    "migration": ("migration_database_url", "MIGRATION_DATABASE_URL"),
}
EXPECTED_RELATIONS = (
    "analytics.demand_latest",
    "analytics.weather_latest",
    "analytics.forecasts_published",
    "analytics.forecast_vs_actual",
)
QUERY_TIMEOUT_MS = 30_000


def add_db_parser(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    db = commands.add_parser(
        "db",
        help="database utilities: check, load-synthetic, query",
        description="Database utilities. Connection URLs come from the environment or .env.",
    )
    db_commands = db.add_subparsers(dest="db_command", required=True, metavar="DB_COMMAND")

    check = db_commands.add_parser(
        "check", help="connect and report server, role, schema revision and expected views"
    )
    _add_role_option(check, default="writer", choices=("writer", "api", "migration"))

    db_commands.add_parser(
        "load-synthetic",
        help="load the SYNTHETIC test fixtures (source='synthetic'); local databases only",
        description="Idempotent: re-running inserts no duplicates. Uses DATABASE_URL (writer).",
    )

    query = db_commands.add_parser(
        "query",
        help="run a packaged read-only SQL query and print the result table",
        description="Runs gridcast/sql/<NAME>.sql in a READ ONLY transaction.",
    )
    query.add_argument("name", nargs="?", choices=sorted(READ_QUERIES), metavar="NAME")
    query.add_argument(
        "-p",
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="query parameter; timestamps ISO-8601 with offset, e.g. 2026-04-01T00:00:00Z",
    )
    query.add_argument("--list", action="store_true", help="list available queries and exit")
    _add_role_option(query, default="writer", choices=("writer", "api"))


def _add_role_option(parser: argparse.ArgumentParser, default: str, choices: Sequence[str]) -> None:
    parser.add_argument(
        "--role",
        default=default,
        choices=choices,
        help=f"which configured URL to use (default: {default})",
    )


def _role_url(settings: Settings, role: str) -> SecretStr:
    field_name, env_name = ROLE_URL_FIELDS[role]
    value = getattr(settings, field_name)
    if value is None:
        raise DatabaseConfigError(f"{env_name} is not set (see .env.example)")
    return value


def run_db(settings: Settings, run_id: str, args: argparse.Namespace) -> int:
    handlers = {"check": _check, "load-synthetic": _load_synthetic, "query": _query}
    try:
        return handlers[args.db_command](settings, args)
    except DatabaseConfigError as error:
        logger.error("database configuration error", extra={"error": str(error)})
        return 2


def _check(settings: Settings, args: argparse.Namespace) -> int:
    engine = create_db_engine(_role_url(settings, args.role), application_name="gridcast-check")
    try:
        with transaction(engine, read_only=True) as connection:
            info = connection.execute(
                text(
                    "SELECT current_setting('server_version') AS server_version, "
                    "current_database() AS database, current_user AS role, "
                    "current_setting('TimeZone') AS timezone"
                )
            ).one()
            revision = connection.execute(
                text(
                    "SELECT CASE WHEN to_regclass('public.alembic_version') IS NULL THEN NULL "
                    "ELSE (SELECT max(version_num) FROM public.alembic_version) END"
                )
            ).scalar_one_or_none()
            relations = {
                name: connection.execute(
                    text("SELECT to_regclass(:name) IS NOT NULL"), {"name": name}
                ).scalar_one()
                for name in EXPECTED_RELATIONS
            }
    finally:
        engine.dispose()
    result = {
        "status": "ok" if revision and all(relations.values()) else "schema_incomplete",
        **info._asdict(),
        "schema_revision": revision,
        "expected_views_present": relations,
    }
    print(json.dumps(result, indent=2))  # noqa: T201 - command result goes to stdout
    return 0 if result["status"] == "ok" else 1


def _load_synthetic(settings: Settings, _args: argparse.Namespace) -> int:
    raw_url = _role_url(settings, "writer")
    if settings.gridcast_env == "cloud" or not is_local_url(normalize_database_url(raw_url)):
        logger.error("refusing to load synthetic fixtures into a non-local database")
        return 2
    engine = create_db_engine(raw_url, application_name="gridcast-load-synthetic")
    try:
        with transaction(engine) as connection:
            counts = load_synthetic_fixtures(connection, now=utc_now())
    finally:
        engine.dispose()
    logger.info("synthetic fixtures loaded", extra=counts)
    print(json.dumps({"status": "ok", "data_label": "SYNTHETIC", **counts}, indent=2))  # noqa: T201
    return 0


def _query(settings: Settings, args: argparse.Namespace) -> int:
    if args.list or args.name is None:
        for name, spec in sorted(READ_QUERIES.items()):
            params = ", ".join(
                f"{key}={spec.defaults[key]}" if key in spec.defaults else key
                for key in spec.params
            )
            print(f"{name}\n    {spec.description}\n    params: {params}")  # noqa: T201
        return 0
    raw_params: dict[str, str] = {}
    for item in args.param:
        key, separator, value = item.partition("=")
        if not separator:
            raise DatabaseConfigError(f"parameter {item!r} must look like KEY=VALUE")
        raw_params[key.strip()] = value.strip()
    try:
        params = parse_params(READ_QUERIES[args.name], raw_params)
    except ValueError as error:
        logger.error("invalid query parameters", extra={"error": str(error)})
        return 2
    engine = create_db_engine(_role_url(settings, args.role), application_name="gridcast-query")
    try:
        with transaction(
            engine, read_only=True, statement_timeout_ms=QUERY_TIMEOUT_MS
        ) as connection:
            columns, rows = run_read_query(connection, args.name, params)
    finally:
        engine.dispose()
    print(format_table(columns, rows))  # noqa: T201
    print(f"({len(rows)} rows)")  # noqa: T201
    return 0


def format_cell(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, datetime):
        return format_utc(value) if value.tzinfo else value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


def format_table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Plain fixed-width table, similar to psql's aligned output."""
    cells = [[format_cell(value) for value in row] for row in rows]
    widths = [len(name) for name in columns]
    for row in cells:
        widths = [max(width, len(cell)) for width, cell in zip(widths, row, strict=True)]
    lines = [
        " | ".join(name.ljust(width) for name, width in zip(columns, widths, strict=True)),
        "-+-".join("-" * width for width in widths),
    ]
    lines += [
        " | ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        for row in cells
    ]
    return "\n".join(lines)
