"""Read-only persisted forecast API. No migrations, training or scheduling on startup."""

import logging
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from gridcast.api import schemas as s
from gridcast.api.queries import VIEWS, rows
from gridcast.config import Settings
from gridcast.db import create_db_engine, transaction
from gridcast.logging import bind_run_id, configure_logging

log = logging.getLogger(__name__)
Metric = Annotated[str, Query(pattern=r"^[a-z][a-z0-9_]{0,31}$")]


def connection(request: Request) -> Iterator[Connection]:
    engine = request.app.state.engine
    if engine is None:
        raise HTTPException(503, "dependency_unavailable")
    with transaction(engine, read_only=True, statement_timeout_ms=3000) as conn:
        yield conn


DB = Annotated[Connection, Depends(connection)]


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings()
        configure_logging(config.log_level, config.secret_values())
        owned = engine is None and config.api_database_url is not None
        app.state.engine = engine
        if owned:
            app.state.engine = create_db_engine(
                config.api_database_url,
                application_name="gridcast-api",
                pool_size=2,
                max_overflow=0,
                connect_timeout_s=3,
            )
        try:
            yield
        finally:
            if owned:
                app.state.engine.dispose()

    app = FastAPI(
        title="GridCast persisted forecast API",
        version="1.0.0",
        lifespan=lifespan,
        description="Read-only batch outputs. UTC timestamps; demand/predictions in MW. "
        "Synthetic source is test/demo data. No inference or training in HTTP requests.",
        responses={
            503: {"model": s.Error},
            500: {"model": s.Error},
            404: {"model": s.Error},
            422: {"model": s.Error},
        },
    )

    @app.middleware("http")
    async def correlate(request: Request, call_next):
        request_id = str(uuid4())
        request.state.request_id = request_id
        started = time.monotonic()
        with bind_run_id(request_id):
            try:
                response = await call_next(request)
            except Exception:
                log.error("api internal error")
                response = JSONResponse(
                    status_code=500,
                    content={"detail": {"code": "internal_error", "request_id": request_id}},
                )
            response.headers["X-Request-ID"] = request_id
            log.info(
                "http request",
                extra={
                    "method": request.method,
                    "status": response.status_code,
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )
            return response

    def error(request: Request, status: int, code: str) -> JSONResponse:
        return JSONResponse(
            status_code=status,
            content={
                "detail": {"code": code, "request_id": request.state.request_id},
            },
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError):
        return error(request, 503, "dependency_unavailable")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error(request, exc.status_code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error(request, 422, "invalid_request")

    @app.get("/health/live", response_model=s.Health)
    def live():
        return {"status": "ok"}

    @app.get("/health/ready", response_model=s.Health)
    def ready(conn: DB):
        # Resolve and actually SELECT each expected view: missing migrations and grants fail.
        for view in VIEWS:
            conn.execute(text(f"SELECT * FROM analytics.{view} LIMIT 0"))
        return {"status": "ready"}

    @app.get("/v1/status", response_model=s.Status)
    def status(conn: DB, source: s.Source = "elexon", metric: Metric = "indo"):
        found = rows(
            conn,
            """SELECT latest_interval, last_new_observation
FROM analytics.source_freshness WHERE source=:source AND metric=:metric""",
            source=source,
            metric=metric,
        )
        latest = (
            found[0]
            if found
            else {
                "latest_interval": None,
                "last_new_observation": None,
            }
        )
        age = (
            (datetime.now(UTC) - latest["latest_interval"]).total_seconds()
            if latest["latest_interval"]
            else None
        )
        ingestion = rows(
            conn,
            """SELECT max(finished_at) AS finished_at
FROM analytics.run_health WHERE kind IN ('ingest','backfill') AND status='succeeded'""",
        )
        return dict(
            source=source,
            metric=metric,
            **latest,
            age_seconds=age,
            status="no_data" if age is None else "stale" if age > 21600 else "fresh",
            last_successful_ingestion=ingestion[0]["finished_at"],
        )

    @app.get(
        "/v1/demand",
        response_model=s.Demand,
        description="Half-open [start,end), aware ISO timestamps, maximum 31 elapsed days; "
        "at most 1488 half-hour points. Latest reconciled versions.",
    )
    def demand(
        conn: DB,
        start: s.Timestamp,
        end: s.Timestamp,
        source: s.Source = "elexon",
        metric: Metric = "indo",
    ):
        if not timedelta(0) < end - start <= timedelta(days=31):
            raise HTTPException(422, "invalid_time_range")
        points = rows(
            conn,
            """SELECT interval_start, demand_mw, published_at,
first_seen_at, demand_version_id FROM analytics.demand_latest
WHERE source=:source AND metric=:metric AND interval_start>=:start AND interval_start<:end
ORDER BY interval_start LIMIT 1489""",
            source=source,
            metric=metric,
            start=start,
            end=end,
        )
        if len(points) > 1488:
            raise HTTPException(422, "row_limit_exceeded")
        return dict(source=source, metric=metric, start=start, end=end, points=points)

    def forecast_response(found: list[dict], conn: Connection) -> dict:
        if not found:
            raise HTTPException(404, "forecast_not_found")
        return dict(
            found[0],
            interval_calibration_run_id=rows(
                conn,
                "SELECT interval_calibration_run_id FROM analytics.interval_provenance "
                "WHERE forecast_run_id=:run",
                run=found[0]["forecast_run_id"],
            )[0]["interval_calibration_run_id"],
            points=found,
            status="stale" if found[-1]["target_start"] < datetime.now(UTC) else "fresh",
        )

    @app.get("/v1/forecasts/latest", response_model=s.Forecast)
    def latest(conn: DB, source: s.Source = "elexon", metric: Metric = "indo"):
        return forecast_response(
            rows(
                conn,
                """SELECT * FROM analytics.latest_forecast
WHERE source=:source AND metric=:metric ORDER BY target_start LIMIT 336""",
                source=source,
                metric=metric,
            ),
            conn,
        )

    @app.get("/v1/forecasts/{run_id}", response_model=s.Forecast)
    def by_run(run_id: UUID, conn: DB):
        return forecast_response(
            rows(
                conn,
                """SELECT * FROM analytics.forecasts_published
WHERE forecast_run_id=:run_id ORDER BY target_start LIMIT 336""",
                run_id=run_id,
            ),
            conn,
        )

    @app.get(
        "/v1/metrics",
        response_model=s.Metrics,
        description="Persisted monitoring snapshots, newest first; max 1000, truncation explicit.",
    )
    def metrics(
        conn: DB,
        days: Annotated[int, Query(ge=1, le=90)] = 7,
        source: s.Source = "elexon",
        metric: Metric = "indo",
    ):
        snapshots = rows(
            conn,
            """SELECT * FROM analytics.monitoring_history
WHERE source=:source AND metric=:metric AND cutoff>=:start AND cutoff<=:end
ORDER BY cutoff DESC, monitoring_id DESC LIMIT 1001""",
            source=source,
            metric=metric,
            start=datetime.now(UTC) - timedelta(days=days),
            end=datetime.now(UTC),
        )
        return dict(days=days, snapshots=snapshots[:1000], truncated=len(snapshots) > 1000)

    @app.get(
        "/v1/weather/latest",
        response_model=s.Weather,
        description="Latest known snapshots per location/hour, now through 48 hours. "
        "Units: Celsius, km/h, percent. Maximum 1000 points.",
    )
    def weather(conn: DB):
        now = datetime.now(UTC)
        points = rows(
            conn,
            """SELECT * FROM analytics.weather_latest
WHERE valid_at>=:start AND valid_at<:end
ORDER BY valid_at, source, location_code LIMIT 1001""",
            start=now,
            end=now + timedelta(hours=48),
        )
        stale = any(now - p["retrieved_at"] > timedelta(hours=6) for p in points)
        return dict(
            points=points[:1000],
            truncated=len(points) > 1000,
            status="no_data" if not points else "stale" if stale else "fresh",
        )

    @app.get("/v1/pipeline-runs", response_model=s.PipelineRuns)
    def pipeline_runs(conn: DB):
        # Global operational history; exclude details/errors that can contain secrets.
        return {
            "runs": rows(
                conn,
                """SELECT run_id, kind, started_at, finished_at, status
FROM analytics.run_health WHERE started_at>=:start
ORDER BY started_at DESC, run_id LIMIT 50""",
                start=datetime.now(UTC) - timedelta(days=7),
            )
        }

    @app.get("/v1/backtest/latest")
    def historical_report(conn: DB, source: s.Source = "elexon"):
        found = rows(
            conn,
            """SELECT report, finished_at FROM analytics.backtest_reports
WHERE source=:source ORDER BY finished_at DESC, run_id DESC LIMIT 1""",
            source=source,
        )
        return found[0] if found else {"report": None, "finished_at": None}

    return app


app = create_app()
