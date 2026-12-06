"""Operational CLI, durable job lease, and explicit recovery."""

import argparse
import json
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import Engine, text

from gridcast.config import Settings
from gridcast.db import create_db_engine, transaction
from gridcast.ingestion.commands import _check_fixture_target, _context, _writer_url
from gridcast.ingestion.load import finish_run, start_run
from gridcast.ingestion.pipeline import run_ingest
from gridcast.jobs.lifecycle import forecast, monitor
from gridcast.modeling.model import Artifact
from gridcast.timeutils import utc_now


def add_job_parsers(commands: argparse._SubParsersAction) -> None:
    for name in ("forecast", "monitor", "batch", "rollback", "recover-lock", "storage"):
        parser = commands.add_parser(name, help=f"run {name} operational job")
        parser.add_argument("--source", choices=("elexon", "synthetic"), default="elexon")
        if name in ("forecast", "batch"):
            parser.add_argument("--invocation-key")
        if name == "batch":
            parser.add_argument("--fixtures", action="store_true")
        if name == "monitor":
            parser.add_argument("--days", type=int, default=7)
            parser.add_argument("--grace-minutes", type=int, default=120)
            parser.add_argument("--minimum", type=int, default=48)
            parser.add_argument("--shift-threshold", type=float, default=2)
            parser.add_argument("--mae-threshold", type=float, default=3000)
        if name == "rollback":
            parser.add_argument("--model-version", type=int, required=True)
        if name == "recover-lock":
            parser.add_argument(
                "--owner",
                required=True,
                help="exact owner UUID; first verify its process has stopped",
            )


@contextmanager
def mutation_lock(engine: Engine, owner: str) -> Iterator[None]:
    with transaction(engine) as conn:
        acquired = conn.execute(
            text(
                """
INSERT INTO ops.job_lock(name,owner) VALUES ('writer',:owner) ON CONFLICT DO
NOTHING RETURNING owner
"""
            ),
            {"owner": owner},
        ).scalar_one_or_none()
        if acquired is None:
            raise RuntimeError("another mutation owns ops.job_lock; inspect it before recover-lock")
    try:
        yield
    finally:
        with transaction(engine) as conn:
            conn.execute(
                text("""
DELETE FROM ops.job_lock WHERE name='writer' AND owner=:owner
"""),
                {"owner": owner},
            )


def rollback(engine: Engine, source: str, version: int) -> None:
    with transaction(engine, statement_timeout_ms=30000) as conn:
        conn.execute(
            text("""
SELECT pg_advisory_xact_lock(hashtextextended(:series,0))
"""),
            {"series": f"{source}/indo"},
        )
        row = conn.execute(
            text(
                """
SELECT payload,status FROM ml.model_versions WHERE model_version_id=:id AND
source=:source AND metric='indo' FOR UPDATE
"""
            ),
            dict(id=version, source=source),
        ).one()
        Artifact.model_validate(row.payload)
        if row.status not in ("retired", "champion"):
            raise ValueError("rollback requires a previously promoted model")
        conn.execute(
            text(
                """
UPDATE ml.model_versions SET status='retired' WHERE source=:source AND
metric='indo' AND status='champion'
"""
            ),
            {"source": source},
        )
        conn.execute(
            text("""
UPDATE ml.model_versions SET status='champion' WHERE model_version_id=:id
"""),
            {"id": version},
        )


def run_job(settings: Settings, run_id: str, args: argparse.Namespace) -> int:
    engine = create_db_engine(_writer_url(settings))
    try:
        if args.command == "recover-lock":
            with transaction(engine) as conn:
                removed = conn.execute(
                    text("""
DELETE FROM ops.job_lock WHERE owner=:owner RETURNING owner
"""),
                    {"owner": args.owner},
                ).scalar_one()
                conn.execute(
                    text(
                        """
UPDATE ops.pipeline_runs SET
status='failed',finished_at=now(),error_summary='Operator recovered stopped
job' WHERE run_id=:owner AND status='running'
"""
                    ),
                    {"owner": args.owner},
                )
            print(json.dumps({"recovered": str(removed)}))  # noqa: T201
            return 0
        if args.command == "storage":
            with transaction(engine, read_only=True) as conn:
                size = conn.execute(
                    text("""
SELECT pg_database_size(current_database())
""")
                ).scalar_one()
            print(  # noqa: T201
                json.dumps(
                    {
                        "database_bytes": size,
                        "quota_alert_bytes": int(0.7 * 512 * 1024 * 1024),
                        "quota_assumption": "512 MiB; verify provider quota",
                    }
                )
            )  # noqa: T201
            return 0
        now = utc_now()
        start_run(engine, run_id=run_id, kind=args.command, started_at=now, issued_at=now)
        try:
            source = args.source
            if args.command == "batch" and args.fixtures:
                _check_fixture_target(settings, _writer_url(settings))
                source = "synthetic"
            if args.command == "forecast":
                result = {
                    "forecast_run_id": forecast(
                        engine,
                        source=source,
                        issued_at=now,
                        invocation_key=args.invocation_key,
                        pipeline_id=run_id,
                    )
                }
            elif args.command == "monitor":
                result = {
                    "monitoring": monitor(
                        engine,
                        source=source,
                        cutoff=now,
                        days=args.days,
                        grace_minutes=args.grace_minutes,
                        minimum=args.minimum,
                        shift_threshold=args.shift_threshold,
                        mae_threshold=args.mae_threshold,
                        pipeline_id=run_id,
                    )
                }
            elif args.command == "rollback":
                rollback(engine, source, args.model_version)
                result = {"active_model": args.model_version}
            else:
                ctx = _context(
                    settings,
                    engine,
                    str(uuid4()),
                    fixtures=args.fixtures,
                    variant="initial",
                    budget=(2 + len(settings.weather_locations)) * settings.http_max_attempts,
                )
                try:
                    summary = run_ingest(ctx, lookback_hours=72)
                finally:
                    ctx.elexon_client.close()
                    ctx.open_meteo_client.close()
                if summary.status == "failed":
                    raise RuntimeError("demand ingestion failed; forecast publication stopped")
                # Freeze after ingestion: new rows must actually be available by issuance.
                issue = utc_now()
                result = {
                    "ingestion": summary.as_dict(),
                    "forecast_run_id": forecast(
                        engine,
                        source=source,
                        issued_at=issue,
                        invocation_key=args.invocation_key,
                        pipeline_id=run_id,
                    ),
                    "monitoring": monitor(engine, source=source, cutoff=issue, pipeline_id=run_id),
                }
            status = (
                "partial"
                if args.command == "batch" and summary.status == "partial"
                else "succeeded"
            )
            finish_run(
                engine,
                run_id=run_id,
                status=status,
                rows_read=0,
                rows_written=0,
                rows_rejected=0,
                watermark=None,
                details=result,
                error_summary=None,
            )
        except Exception:
            finish_run(
                engine,
                run_id=run_id,
                status="failed",
                rows_read=0,
                rows_written=0,
                rows_rejected=0,
                watermark=None,
                details={},
                error_summary="Job failed; see redacted command log",
            )
            raise
        print(json.dumps(result, indent=2, default=str))  # noqa: T201
        return 3 if status == "partial" else 0
    finally:
        engine.dispose()
