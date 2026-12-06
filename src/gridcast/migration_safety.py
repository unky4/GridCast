"""Guards used by Alembic migrations (migrations/env.py and each ``downgrade()``).

Downgrades drop tables and data. They are allowed only when *all* of these hold:

1. the operator passed ``-x allow_destructive=yes`` (before the subcommand:
   ``alembic -x allow_destructive=yes downgrade -1``);
2. ``GRIDCAST_ENV`` is not ``cloud``;
3. the database host is local (localhost or a Compose service name).

So a cloud database can never be downgraded by accident, even with the flag.
"""

import os
from collections.abc import Mapping

from sqlalchemy.engine import URL

from gridcast.db import is_local_url

APPLICATION_ROLES = frozenset({"gridcast_writer", "gridcast_reader"})
ALLOW_DESTRUCTIVE_FLAG = "allow_destructive"


class MigrationSafetyError(RuntimeError):
    """A migration operation was refused for safety reasons."""


def check_downgrade_allowed(x_args: Mapping[str, str], url: URL, gridcast_env: str) -> None:
    """Raise :class:`MigrationSafetyError` unless a destructive downgrade is clearly intended."""
    if gridcast_env == "cloud":
        raise MigrationSafetyError("downgrades are disabled when GRIDCAST_ENV=cloud")
    if not is_local_url(url):
        raise MigrationSafetyError(
            "downgrades are only allowed on a local database (localhost or Compose service)"
        )
    if x_args.get(ALLOW_DESTRUCTIVE_FLAG, "").lower() != "yes":
        raise MigrationSafetyError(
            "downgrade drops tables and data; on a disposable local database re-run as "
            "`alembic -x allow_destructive=yes downgrade <target>`"
        )


def check_migration_role(current_user: str) -> None:
    """Migrations must run as the schema owner, never as a runtime application role."""
    if current_user in APPLICATION_ROLES:
        raise MigrationSafetyError(
            f"migrations must run as the owner role, not {current_user!r}; "
            "use MIGRATION_DATABASE_URL"
        )


def assert_downgrade_allowed() -> None:
    """Call at the top of every migration's ``downgrade()``."""
    from alembic import context, op  # imported lazily: only valid inside a migration run

    url = op.get_bind().engine.url
    gridcast_env = os.environ.get("GRIDCAST_ENV", "local").strip().lower()
    check_downgrade_allowed(context.get_x_argument(as_dictionary=True), url, gridcast_env)
