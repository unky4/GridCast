"""Shared test fixtures.

Tests must not depend on the developer's shell environment or local ``.env``.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

SETTINGS_ENV_VARS = (
    "GRIDCAST_ENV",
    "LOG_LEVEL",
    "DATABASE_URL",
    "MIGRATION_DATABASE_URL",
    "API_DATABASE_URL",
    "MLFLOW_TRACKING_URI",
    "API_BASE_URL",
    "PORT",
    "ELEXON_BASE_URL",
    "OPEN_METEO_BASE_URL",
    "HTTP_TIMEOUT_S",
    "HTTP_MAX_ATTEMPTS",
    "WEATHER_LOCATIONS",
    "GRIDCAST_CODE_SHA",
    "GITHUB_SHA",
)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Remove GridCast variables and run each test from an empty directory (no ``.env``)."""
    for name in SETTINGS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    yield
