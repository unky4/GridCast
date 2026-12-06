"""Bound SQL over granted reporting views only."""

from sqlalchemy import Connection, text

VIEWS = (
    "demand_latest",
    "weather_latest",
    "latest_forecast",
    "forecasts_published",
    "source_freshness",
    "run_health",
    "monitoring_history",
    "backtest_reports",
    "interval_provenance",
)


def rows(connection: Connection, sql: str, **params: object) -> list[dict]:
    return [dict(row) for row in connection.execute(text(sql), params).mappings()]
