"""Fixtures for integration tests against a REAL PostgreSQL test database.

Configuration (environment variables, or the repository's git-ignored .env):
    TEST_MIGRATION_DATABASE_URL  owner role  - migrations, resets
    TEST_DATABASE_URL            writer role - application writes
    TEST_API_DATABASE_URL        reader role - API reads

Safety: the database name must end in ``_test`` and the host must be local; otherwise the
tests refuse to run. The session drops and re-creates the GridCast schemas, so never point
these variables at a database whose contents matter.

If the variables are missing or the server is unreachable the tests are SKIPPED with the
reason, unless GRIDCAST_REQUIRE_DB_TESTS=1 (set in CI), in which case they FAIL.
"""

import argparse
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Connection, Engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError

from gridcast.db import create_db_engine, is_local_url, normalize_database_url, transaction
from gridcast.synthetic import load_synthetic_fixtures
from gridcast.timeutils import parse_utc

REPO_ROOT = Path(__file__).resolve().parents[2]
GRIDCAST_SCHEMAS = ("raw", "core", "analytics", "ml", "ops")
DATA_TABLES = (
    "ml.monitoring_results",
    "ops.job_lock",
    "ml.forecasts",
    "ml.forecast_runs",
    "ml.model_versions",
    "core.weather_forecasts",
    "core.demand_versions",
    "raw.ingestion_batches",
    "ops.pipeline_runs",
)
FIXED_LOAD_TIME = parse_utc("2026-04-06T12:00:00Z")


class IntegrationDbSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    test_migration_database_url: SecretStr | None = None
    test_database_url: SecretStr | None = None
    test_api_database_url: SecretStr | None = None


def _unavailable(reason: str) -> None:
    if os.environ.get("GRIDCAST_REQUIRE_DB_TESTS") == "1":
        pytest.fail(f"integration database required but unavailable: {reason}")
    pytest.skip(f"integration database unavailable: {reason}")


def _checked_url(secret: SecretStr | None, env_name: str) -> URL:
    if secret is None or not secret.get_secret_value().strip():
        _unavailable(f"{env_name} is not set (copy .env.example to .env)")
    assert secret is not None
    url = normalize_database_url(secret)
    if not (url.database or "").endswith("_test"):
        pytest.fail(f"{env_name} must name a database ending in '_test' (refusing to reset it)")
    if not is_local_url(url):
        pytest.fail(f"{env_name} must point at a local host (refusing remote databases)")
    return url


@pytest.fixture(scope="session")
def db_urls() -> dict[str, URL]:
    settings = IntegrationDbSettings()
    return {
        "owner": _checked_url(settings.test_migration_database_url, "TEST_MIGRATION_DATABASE_URL"),
        "writer": _checked_url(settings.test_database_url, "TEST_DATABASE_URL"),
        "reader": _checked_url(settings.test_api_database_url, "TEST_API_DATABASE_URL"),
    }


def alembic_config(url: URL, *, allow_destructive: bool = False) -> Config:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.attributes["database_url"] = url.render_as_string(hide_password=False)
    config.attributes["configure_logging"] = False
    config.cmd_opts = argparse.Namespace(x=["allow_destructive=yes"] if allow_destructive else [])
    return config


@pytest.fixture(scope="session")
def owner_engine(db_urls: dict[str, URL]) -> Iterator[Engine]:
    engine = create_db_engine(db_urls["owner"], application_name="gridcast-tests-owner")
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except OperationalError:
        engine.dispose()
        _unavailable("cannot connect (is `docker compose up -d db` running?)")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def migrated(owner_engine: Engine, db_urls: dict[str, URL]) -> None:
    """Start every test session from an empty schema, then apply all migrations."""
    with transaction(owner_engine) as connection:
        for schema in GRIDCAST_SCHEMAS:
            connection.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        connection.execute(text("DROP TABLE IF EXISTS public.alembic_version"))
    command.upgrade(alembic_config(db_urls["owner"]), "head")


@pytest.fixture(scope="session")
def writer_engine(db_urls: dict[str, URL], migrated: None) -> Iterator[Engine]:
    engine = create_db_engine(db_urls["writer"], application_name="gridcast-tests-writer")
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def reader_engine(db_urls: dict[str, URL], migrated: None) -> Iterator[Engine]:
    engine = create_db_engine(db_urls["reader"], application_name="gridcast-tests-reader")
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def empty_tables(request: pytest.FixtureRequest) -> None:
    """Each integration test starts with empty tables (schema kept)."""
    if request.node.get_closest_marker("integration") is None:
        return
    owner_engine: Engine = request.getfixturevalue("owner_engine")
    request.getfixturevalue("migrated")
    with transaction(owner_engine) as connection:
        connection.execute(text(f"TRUNCATE {', '.join(DATA_TABLES)} RESTART IDENTITY"))


@pytest.fixture
def synthetic_loaded(writer_engine: Engine) -> dict[str, int]:
    """Load the SYNTHETIC fixtures once for this test, committed, as the writer role."""
    with transaction(writer_engine) as connection:
        return load_synthetic_fixtures(connection, now=FIXED_LOAD_TIME)


@pytest.fixture
def writer(writer_engine: Engine) -> Iterator[Connection]:
    """A writer connection inside a transaction that is always rolled back."""
    with writer_engine.connect() as connection:
        transaction_ = connection.begin()
        try:
            yield connection
        finally:
            transaction_.rollback()
