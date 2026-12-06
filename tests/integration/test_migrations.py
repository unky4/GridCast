"""Alembic migrations against the disposable test database."""

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.engine import URL

from gridcast.migration_safety import MigrationSafetyError

from .conftest import REPO_ROOT, alembic_config

pytestmark = pytest.mark.integration

HEAD = "0008"

SCHEMA_FINGERPRINT_SQL = """
SELECT 'column' AS kind, table_schema || '.' || table_name || '.' || column_name
       || ':' || data_type || ':' || is_nullable AS item
FROM information_schema.columns
WHERE table_schema IN ('raw', 'core', 'analytics', 'ml', 'ops')
UNION ALL
SELECT 'constraint', conrelid::regclass::text || '.' || conname || ':' || contype::text
FROM pg_constraint
WHERE connamespace::regnamespace::text IN ('raw', 'core', 'ml', 'ops')
UNION ALL
SELECT 'index', schemaname || '.' || indexname
FROM pg_indexes
WHERE schemaname IN ('raw', 'core', 'analytics', 'ml', 'ops')
UNION ALL
SELECT 'grant', grantee || ':' || table_schema || '.' || table_name || ':' || privilege_type
FROM information_schema.role_table_grants
WHERE grantee IN ('gridcast_writer', 'gridcast_reader')
ORDER BY 1, 2
"""


def _revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return connection.execute(text("SELECT max(version_num) FROM alembic_version")).scalar()


def _fingerprint(engine: Engine) -> list[tuple[str, str]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(SCHEMA_FINGERPRINT_SQL))]


def test_single_linear_head() -> None:
    script = ScriptDirectory.from_config(alembic_config(URL.create("postgresql+psycopg")))
    assert script.get_heads() == [HEAD]
    assert REPO_ROOT.joinpath("migrations", "env.py").is_file()


def test_upgrade_head_twice_is_a_no_op(
    owner_engine: Engine, db_urls: dict[str, URL], migrated: None
) -> None:
    before = _fingerprint(owner_engine)
    assert _revision(owner_engine) == HEAD

    command.upgrade(alembic_config(db_urls["owner"]), "head")

    assert _revision(owner_engine) == HEAD
    assert _fingerprint(owner_engine) == before
    assert len(before) > 100  # sanity: the fingerprint really covers the schema


def test_downgrade_to_base_and_upgrade_restores_schema_and_grants(
    owner_engine: Engine, db_urls: dict[str, URL], migrated: None
) -> None:
    before = _fingerprint(owner_engine)

    command.downgrade(alembic_config(db_urls["owner"], allow_destructive=True), "base")
    with owner_engine.connect() as connection:
        remaining = connection.execute(
            text(
                "SELECT count(*) FROM pg_namespace "
                "WHERE nspname IN ('raw', 'core', 'analytics', 'ml', 'ops')"
            )
        ).scalar_one()
        default_acls = connection.execute(text("SELECT count(*) FROM pg_default_acl")).scalar_one()
    assert remaining == 0
    assert default_acls == 0  # downgrade also removed the default privileges
    assert _revision(owner_engine) is None

    command.upgrade(alembic_config(db_urls["owner"]), "head")
    assert _revision(owner_engine) == HEAD
    assert _fingerprint(owner_engine) == before


def test_step_downgrade_and_upgrade_one_revision(
    owner_engine: Engine, db_urls: dict[str, URL], migrated: None
) -> None:
    column_sql = text(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = 'ops' AND table_name = 'pipeline_runs' AND column_name = 'details'"
    )
    command.downgrade(alembic_config(db_urls["owner"], allow_destructive=True), "-1")
    assert _revision(owner_engine) == "0007"
    with owner_engine.connect() as connection:
        assert connection.execute(column_sql).scalar() == 1  # 0004 retained
        assert (
            connection.execute(text("SELECT to_regclass('analytics.interval_provenance')")).scalar()
            is None
        )
        assert connection.execute(text("SELECT to_regclass('ml.forecasts')")).scalar()  # 0003 kept
    command.upgrade(alembic_config(db_urls["owner"]), "head")
    assert _revision(owner_engine) == HEAD
    with owner_engine.connect() as connection:
        assert connection.execute(column_sql).scalar() == 1
        assert connection.execute(text("SELECT to_regclass('ml.monitoring_results')")).scalar()


def test_downgrade_without_explicit_flag_is_refused(
    owner_engine: Engine, db_urls: dict[str, URL], migrated: None
) -> None:
    with pytest.raises(MigrationSafetyError, match="allow_destructive"):
        command.downgrade(alembic_config(db_urls["owner"]), "-1")
    assert _revision(owner_engine) == HEAD  # the failed downgrade was rolled back


def test_downgrade_is_refused_when_environment_is_cloud(
    owner_engine: Engine,
    db_urls: dict[str, URL],
    migrated: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GRIDCAST_ENV", "cloud")
    with pytest.raises(MigrationSafetyError, match="cloud"):
        command.downgrade(alembic_config(db_urls["owner"], allow_destructive=True), "-1")
    assert _revision(owner_engine) == HEAD


def test_migrations_refuse_to_run_as_application_role(
    db_urls: dict[str, URL], migrated: None
) -> None:
    with pytest.raises(MigrationSafetyError, match="owner role"):
        command.upgrade(alembic_config(db_urls["writer"]), "head")
