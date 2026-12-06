"""Render the migrations as SQL without a database (``alembic upgrade head --sql``)."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

REPO_ROOT = Path(__file__).resolve().parents[2]


def render(capsys: pytest.CaptureFixture[str], target: str) -> str:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.attributes["configure_logging"] = False
    command.upgrade(config, target, sql=True)
    return capsys.readouterr().out


def test_offline_upgrade_renders_reviewable_ddl(capsys: pytest.CaptureFixture[str]) -> None:
    sql = render(capsys, "head")
    for expected in (
        "CREATE SCHEMA core",
        "CREATE TABLE core.demand_versions",
        "UNIQUE NULLS NOT DISTINCT",
        "CREATE VIEW analytics.demand_latest",
        "CREATE TABLE ml.forecasts",
        "ALTER DEFAULT PRIVILEGES",
        "GRANT SELECT ON analytics.demand_latest, analytics.weather_latest TO gridcast_reader",
        "UPDATE alembic_version SET version_num='0004'",
        "CHECK (status IN ('running', 'succeeded', 'partial', 'failed'))",
    ):
        assert expected in sql, expected
    # Upgrades never drop data-bearing objects. Replacing a CHECK constraint needs
    # DROP CONSTRAINT + ADD CONSTRAINT (0004), which is the only DROP allowed.
    for destructive in ("DROP TABLE", "DROP COLUMN", "DROP SCHEMA", "DROP VIEW", "TRUNCATE"):
        assert destructive not in sql, destructive
    for line in sql.splitlines():
        if "DROP " in line:
            assert "DROP CONSTRAINT" in line, line
