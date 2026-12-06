"""Named SQL queries shipped in ``gridcast/sql/*.sql``, with typed parameters.

Every query uses SQLAlchemy bound parameters (``:name``). Values travel separately from the
SQL text, so user input can never change the statement (no SQL injection) and PostgreSQL can
reuse the plan.

``READ_QUERIES`` lists the read-only queries available to ``python -m gridcast db query``.
The two ``upsert_*`` files are write statements used by the loaders, not by that command.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import cache
from importlib import resources
from typing import Any

from sqlalchemy import Connection, TextClause, text

from gridcast.timeutils import parse_utc

ParamParser = Callable[[str], Any]


def _parse_date(value: str) -> date:
    return date.fromisoformat(value)


def _parse_positive_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise ValueError("must be a non-negative integer")
    return number


@dataclass(frozen=True)
class QuerySpec:
    name: str
    description: str
    params: Mapping[str, ParamParser]
    defaults: Mapping[str, str] = field(default_factory=dict)


_SERIES = {"source": str, "metric": str}
_SERIES_DEFAULTS = {"source": "synthetic", "metric": "indo"}
_RANGE = {"start": parse_utc, "end": parse_utc}

READ_QUERIES: dict[str, QuerySpec] = {
    spec.name: spec
    for spec in (
        QuerySpec(
            "demand_latest_range",
            "Latest demand version per interval in [start, end)",
            {**_SERIES, **_RANGE, "max_rows": _parse_positive_int},
            {**_SERIES_DEFAULTS, "max_rows": "1000"},
        ),
        QuerySpec(
            "demand_lag_features_as_of",
            "Point-in-time 168 h / 336 h lag features for targets in [start, end) known at as_of",
            {**_SERIES, **_RANGE, "as_of": parse_utc},
            _SERIES_DEFAULTS,
        ),
        QuerySpec(
            "demand_lag_pitfall",
            "Row-offset LAG(336) vs timestamp-aligned 168 h lag (diagnostic)",
            {**_SERIES, **_RANGE},
            _SERIES_DEFAULTS,
        ),
        QuerySpec(
            "demand_rolling_24h",
            "Rolling 24 h mean: ROWS window vs RANGE (time) window",
            {**_SERIES, **_RANGE},
            _SERIES_DEFAULTS,
        ),
        QuerySpec(
            "demand_daily_summary",
            "Per Europe/London day: expected vs observed intervals, mean/min/max, energy",
            {**_SERIES, "start_date": _parse_date, "end_date": _parse_date},
            _SERIES_DEFAULTS,
        ),
        QuerySpec(
            "demand_gaps",
            "Contiguous gaps of missing half-hour intervals in [start, end)",
            {**_SERIES, **_RANGE},
            _SERIES_DEFAULTS,
        ),
        QuerySpec(
            "demand_with_weather_as_of",
            "Demand joined to the weather snapshot available at as_of",
            {**_SERIES, **_RANGE, "as_of": parse_utc, "weather_source": str},
            {**_SERIES_DEFAULTS, "weather_source": "synthetic"},
        ),
        QuerySpec(
            "forecast_vs_actual_by_lead",
            "One forecast per target within a lead-time bucket, joined to actuals",
            {
                **_SERIES,
                **_RANGE,
                "min_lead_minutes": _parse_positive_int,
                "max_lead_minutes": _parse_positive_int,
            },
            _SERIES_DEFAULTS,
        ),
    )
}


@cache
def load_sql(name: str) -> TextClause:
    """Return the packaged SQL file ``gridcast/sql/<name>.sql`` as a bindable statement."""
    if not name.replace("_", "").isalnum():
        raise ValueError(f"invalid query name {name!r}")
    resource = resources.files("gridcast").joinpath("sql", f"{name}.sql")
    if not resource.is_file():
        raise KeyError(f"no SQL file named {name!r}")
    return text(resource.read_text(encoding="utf-8"))


def parse_params(spec: QuerySpec, raw: Mapping[str, str]) -> dict[str, Any]:
    """Convert ``key=value`` strings into typed values; reject unknown or missing keys."""
    unknown = sorted(set(raw) - set(spec.params))
    if unknown:
        raise ValueError(f"unknown parameter(s) for {spec.name}: {', '.join(unknown)}")
    merged = {**spec.defaults, **raw}
    missing = sorted(set(spec.params) - set(merged))
    if missing:
        raise ValueError(f"missing parameter(s) for {spec.name}: {', '.join(missing)}")
    parsed: dict[str, Any] = {}
    for key, parser in spec.params.items():
        try:
            parsed[key] = parser(merged[key])
        except ValueError as error:
            raise ValueError(f"parameter {key}: {error}") from None
    return parsed


def run_read_query(
    connection: Connection, name: str, params: Mapping[str, Any]
) -> tuple[list[str], list[Sequence[Any]]]:
    """Execute a named read query and return (column names, rows)."""
    if name not in READ_QUERIES:
        raise KeyError(f"unknown query {name!r}; choose from: {', '.join(sorted(READ_QUERIES))}")
    result = connection.execute(load_sql(name), dict(params))
    return list(result.keys()), [tuple(row) for row in result]
