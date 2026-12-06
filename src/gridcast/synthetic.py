"""SYNTHETIC TEST DATA: deterministic demand revisions, weather snapshots and forecasts.

Nothing in this module is real data. Every row it produces carries ``source = 'synthetic'``
so it can never be mistaken for, or mixed with, Elexon or Open-Meteo data. Values come from
simple closed-form formulas (no randomness), so every run produces identical rows.

The data is designed to exercise the edge cases the SQL must handle:

- three weeks of half-hourly demand, 2026-03-16 00:00Z to 2026-04-06 00:00Z, crossing the
  spring DST change (Sunday 2026-03-29 is a 46-interval day in Europe/London);
- missing intervals: 2026-03-24 12:00Z and 12:30Z (a 2-interval gap) and 2026-04-03 03:00Z;
- a revision: every interval on 2026-04-01 (UTC) is re-published +150 MW the next morning;
- two weather snapshots per location, retrieved 12 hours apart, with overlapping valid hours;
- two completed forecast runs and one failed run (which must never be published).
"""

import json
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import pi, sin
from typing import Any

from sqlalchemy import Connection, text

from gridcast import settlement
from gridcast.queries import load_sql
from gridcast.timeutils import format_utc

SOURCE = "synthetic"
METRIC = "indo"
HALF_HOUR = timedelta(minutes=30)

DEMAND_START = datetime(2026, 3, 16, tzinfo=UTC)
DEMAND_END = datetime(2026, 4, 6, tzinfo=UTC)  # exclusive
MISSING_INTERVALS = frozenset(
    {
        datetime(2026, 3, 24, 12, 0, tzinfo=UTC),
        datetime(2026, 3, 24, 12, 30, tzinfo=UTC),
        datetime(2026, 4, 3, 3, 0, tzinfo=UTC),
    }
)
REVISED_DAY_START = datetime(2026, 4, 1, tzinfo=UTC)
REVISED_DAY_END = datetime(2026, 4, 2, tzinfo=UTC)
REVISION_DELTA_MW = 150
REVISION_PUBLISHED_AT = datetime(2026, 4, 2, 8, 0, tzinfo=UTC)
REVISION_SEEN_AT = datetime(2026, 4, 2, 8, 5, tzinfo=UTC)
INITIAL_PUBLICATION_DELAY = timedelta(minutes=45)
INITIAL_INGESTION_DELAY = timedelta(minutes=50)

LOCATIONS = {
    "london": (51.5072, -0.1276, 9.0),
    "manchester": (53.4808, -2.2426, 7.5),
    "glasgow": (55.8642, -4.2518, 6.0),
}
WEATHER_SNAPSHOTS = (
    # (retrieved_at, first valid hour, temperature offset vs. the first snapshot)
    (datetime(2026, 3, 31, 6, 10, tzinfo=UTC), datetime(2026, 3, 31, 0, tzinfo=UTC), 0.0),
    (datetime(2026, 3, 31, 18, 10, tzinfo=UTC), datetime(2026, 3, 31, 12, tzinfo=UTC), 0.5),
)
WEATHER_HOURS_PER_SNAPSHOT = 48

_NAMESPACE = uuid.UUID("6f1c2a9e-3b0d-4c55-9a43-2f7e0f5f9c11")  # fixed: deterministic run IDs
FORECAST_RUNS = (
    # (forecast_run_id, issued_at, status)
    (uuid.uuid5(_NAMESPACE, "forecast-1"), datetime(2026, 4, 1, 6, 17, tzinfo=UTC), "completed"),
    (uuid.uuid5(_NAMESPACE, "forecast-2"), datetime(2026, 4, 1, 18, 17, tzinfo=UTC), "completed"),
    (uuid.uuid5(_NAMESPACE, "forecast-3"), datetime(2026, 4, 2, 0, 17, tzinfo=UTC), "failed"),
)
FORECAST_STEPS = 48
SYNTHETIC_MODEL_TAG = "synthetic-fixture-v1"


@dataclass(frozen=True)
class DemandRow:
    interval_start: datetime
    demand_mw: int
    published_at: datetime
    seen_at: datetime


def half_hours(start: datetime, end: datetime) -> Iterator[datetime]:
    """Yield half-hour starts in the half-open range [start, end)."""
    current = start
    while current < end:
        yield current
        current += HALF_HOUR


def base_demand_mw(interval_start: datetime) -> int:
    """Smooth daily cycle (peak ~15:00 UTC), lower at weekends, slow drift across days."""
    hour = interval_start.hour + interval_start.minute / 60
    day_index = (interval_start - DEMAND_START).days
    weekend = interval_start.weekday() >= 5
    value = 30_000 + 6_000 * sin(2 * pi * (hour - 9) / 24) - (2_500 if weekend else 0)
    return round(value + 10 * day_index)


def demand_rows() -> list[DemandRow]:
    """Initial versions for every non-missing interval, plus revisions for 2026-04-01."""
    rows: list[DemandRow] = []
    for start in half_hours(DEMAND_START, DEMAND_END):
        if start in MISSING_INTERVALS:
            continue
        value = base_demand_mw(start)
        rows.append(
            DemandRow(
                start,
                value,
                start + INITIAL_PUBLICATION_DELAY,
                start + INITIAL_INGESTION_DELAY,
            )
        )
        if REVISED_DAY_START <= start < REVISED_DAY_END:
            rows.append(
                DemandRow(start, value + REVISION_DELTA_MW, REVISION_PUBLISHED_AT, REVISION_SEEN_AT)
            )
    return rows


def settlement_fields(interval_start: datetime) -> tuple[str, int]:
    """GB settlement date (ISO string) and period; see ``gridcast.settlement``."""
    settlement_date, settlement_period = settlement.settlement_fields(interval_start)
    return settlement_date.isoformat(), settlement_period


def demand_payload(rows: Sequence[DemandRow]) -> list[dict[str, Any]]:
    payload = []
    for row in rows:
        settlement_date, settlement_period = settlement_fields(row.interval_start)
        payload.append(
            {
                "source": SOURCE,
                "metric": METRIC,
                "interval_start": format_utc(row.interval_start),
                "settlement_date": settlement_date,
                "settlement_period": settlement_period,
                "demand_mw": row.demand_mw,
                "published_at": format_utc(row.published_at),
                "seen_at": format_utc(row.seen_at),
            }
        )
    return payload


def weather_payload() -> list[dict[str, Any]]:
    payload = []
    for retrieved_at, first_valid, offset in WEATHER_SNAPSHOTS:
        for code, (latitude, longitude, base_temperature) in LOCATIONS.items():
            for step in range(WEATHER_HOURS_PER_SNAPSHOT):
                valid_at = first_valid + timedelta(hours=step)
                daily = sin(2 * pi * (valid_at.hour - 9) / 24)
                payload.append(
                    {
                        "source": SOURCE,
                        "model": None,
                        "location_code": code,
                        "latitude": latitude,
                        "longitude": longitude,
                        "valid_at": format_utc(valid_at),
                        "retrieved_at": format_utc(retrieved_at),
                        "source_run_at": None,
                        "temperature_c": round(base_temperature + 4 * daily + offset, 1),
                        "wind_speed_kmh": round(18 + 6 * daily, 1),
                        "relative_humidity_pct": round(75 - 12 * daily, 1),
                        "ingestion_batch_id": None,
                    }
                )
    return payload


def forecast_targets(issued_at: datetime, steps: int = FORECAST_STEPS) -> list[datetime]:
    """The ``steps`` half-hour starts strictly after ``issued_at`` (forecast contract)."""
    epoch_seconds = int(issued_at.timestamp())
    first = datetime.fromtimestamp((epoch_seconds // 1800 + 1) * 1800, tz=UTC)
    return [first + k * HALF_HOUR for k in range(steps)]


def synthetic_prediction_mw(target_start: datetime) -> tuple[int, int]:
    """(prediction, baseline): baseline = initial value one week earlier; 'model' = +1 %."""
    baseline = base_demand_mw(target_start - timedelta(hours=168))
    return round(baseline * 1.01), baseline


def _insert_run(connection: Connection, run_id: uuid.UUID, started_at: datetime) -> None:
    connection.execute(
        text(
            "INSERT INTO ops.pipeline_runs (run_id, kind, started_at, status) "
            "VALUES (:run_id, 'fixture_load', :started_at, 'running')"
        ),
        {"run_id": run_id, "started_at": started_at},
    )


def _finish_run(connection: Connection, run_id: uuid.UUID, rows_read: int, written: int) -> None:
    connection.execute(
        text(
            "UPDATE ops.pipeline_runs SET status = 'succeeded', finished_at = clock_timestamp(), "
            "rows_read = :rows_read, rows_written = :written WHERE run_id = :run_id"
        ),
        {"run_id": run_id, "rows_read": rows_read, "written": written},
    )


def _ensure_model_version(connection: Connection) -> int:
    existing = connection.execute(
        text(
            "SELECT model_version_id FROM ml.model_versions "
            "WHERE source = :source AND metric = :metric AND payload->>'fixture' = :tag"
        ),
        {"source": SOURCE, "metric": METRIC, "tag": SYNTHETIC_MODEL_TAG},
    ).scalar_one_or_none()
    if existing is not None:
        return int(existing)
    payload = {"fixture": SYNTHETIC_MODEL_TAG, "rule": "lag_168h * 1.01 (synthetic)"}
    return int(
        connection.execute(
            text(
                "INSERT INTO ml.model_versions "
                "(source, metric, model_type, model_schema_version, payload, feature_names) "
                "VALUES (:source, :metric, 'seasonal_naive', 1, CAST(:payload AS jsonb), "
                "ARRAY['demand_lag_168h_mw']) RETURNING model_version_id"
            ),
            {"source": SOURCE, "metric": METRIC, "payload": json.dumps(payload)},
        ).scalar_one()
    )


def _load_forecasts(connection: Connection, run_id: uuid.UUID, model_version_id: int) -> int:
    inserted = 0
    for forecast_run_id, issued_at, status in FORECAST_RUNS:
        created = connection.execute(
            text(
                "INSERT INTO ml.forecast_runs (forecast_run_id, pipeline_run_id, model_version_id, "
                "source, metric, issued_at, expected_horizon, status, finished_at) "
                "VALUES (:id, :run_id, :model, :source, :metric, :issued_at, :steps, "
                "'running', NULL) ON CONFLICT (forecast_run_id) DO NOTHING "
                "RETURNING forecast_run_id"
            ),
            {
                "id": forecast_run_id,
                "run_id": run_id,
                "model": model_version_id,
                "source": SOURCE,
                "metric": METRIC,
                "issued_at": issued_at,
                "steps": FORECAST_STEPS,
            },
        ).scalar_one_or_none()
        if created is None:
            continue  # already loaded: forecast runs are immutable once written
        if status == "completed":
            rows = []
            for step, target in enumerate(forecast_targets(issued_at), start=1):
                prediction, baseline = synthetic_prediction_mw(target)
                rows.append(
                    {
                        "id": forecast_run_id,
                        "issued_at": issued_at,
                        "target": target,
                        "step": step,
                        "prediction": prediction,
                        "baseline": baseline,
                    }
                )
            connection.execute(
                text(
                    "INSERT INTO ml.forecasts (forecast_run_id, issued_at, target_start, "
                    "horizon_step, prediction_mw, baseline_mw) "
                    "VALUES (:id, :issued_at, :target, :step, :prediction, :baseline)"
                ),
                rows,
            )
            inserted += len(rows)
        # Publish (or fail) the run in the same transaction as its forecast rows.
        connection.execute(
            text(
                "UPDATE ml.forecast_runs SET status = :status, "
                "finished_at = :issued_at + interval '2 minutes' WHERE forecast_run_id = :id"
            ),
            {"status": status, "issued_at": issued_at, "id": forecast_run_id},
        )
    return inserted


def load_synthetic_fixtures(connection: Connection, *, now: datetime) -> dict[str, int]:
    """Load all synthetic fixtures inside the caller's transaction. Safe to re-run.

    Returns counts of rows newly inserted versus already present.
    """
    run_id = uuid.uuid4()
    _insert_run(connection, run_id, now)

    demand = demand_payload(demand_rows())
    demand_result = connection.execute(
        load_sql("upsert_demand_versions"), {"rows": json.dumps(demand), "run_id": run_id}
    ).all()
    demand_inserted = sum(1 for row in demand_result if row.inserted)

    weather = weather_payload()
    weather_inserted = len(
        connection.execute(
            load_sql("upsert_weather_forecasts"), {"rows": json.dumps(weather), "run_id": run_id}
        ).all()
    )

    model_version_id = _ensure_model_version(connection)
    forecasts_inserted = _load_forecasts(connection, run_id, model_version_id)

    written = demand_inserted + weather_inserted + forecasts_inserted
    _finish_run(connection, run_id, rows_read=len(demand) + len(weather), written=written)
    return {
        "demand_rows_offered": len(demand),
        "demand_versions_inserted": demand_inserted,
        "demand_versions_already_present": len(demand) - demand_inserted,
        "weather_rows_offered": len(weather),
        "weather_rows_inserted": weather_inserted,
        "forecast_rows_inserted": forecasts_inserted,
    }
