import pytest

from gridcast.db import normalize_database_url
from gridcast.migration_safety import (
    MigrationSafetyError,
    check_downgrade_allowed,
    check_migration_role,
)

LOCAL = normalize_database_url("postgresql://owner@localhost/gridcast_test")
REMOTE = normalize_database_url("postgresql://owner@ep-x.example.invalid/gridcast")
ALLOW = {"allow_destructive": "yes"}


def test_downgrade_allowed_only_with_flag_locally_outside_cloud() -> None:
    check_downgrade_allowed(ALLOW, LOCAL, "local")
    check_downgrade_allowed(ALLOW, LOCAL, "test")


@pytest.mark.parametrize(
    ("x_args", "url", "env", "message"),
    [
        ({}, LOCAL, "local", "allow_destructive"),
        ({"allow_destructive": "true"}, LOCAL, "local", "allow_destructive"),
        (ALLOW, REMOTE, "local", "local database"),
        (ALLOW, LOCAL, "cloud", "cloud"),
    ],
)
def test_downgrade_refused(x_args: dict[str, str], url, env: str, message: str) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(MigrationSafetyError, match=message):
        check_downgrade_allowed(x_args, url, env)


@pytest.mark.parametrize("role", ["gridcast_writer", "gridcast_reader"])
def test_application_roles_cannot_migrate(role: str) -> None:
    with pytest.raises(MigrationSafetyError):
        check_migration_role(role)


def test_owner_roles_can_migrate() -> None:
    check_migration_role("gridcast_owner")
    check_migration_role("neondb_owner")
