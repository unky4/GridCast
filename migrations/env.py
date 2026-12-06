"""Alembic environment: connects as the owner role and runs the migrations.

URL precedence: ``config.attributes["database_url"]`` (set by tests) > MIGRATION_DATABASE_URL
from the environment or .env. The URL is never printed.

Offline mode (``alembic upgrade head --sql``) renders the SQL for review without connecting.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import text

from gridcast.config import Settings
from gridcast.db import create_db_engine
from gridcast.migration_safety import check_migration_role

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logging", True):
    fileConfig(config.config_file_name)

# Fail instead of waiting forever if another session holds a lock on a table being altered.
MIGRATION_LOCK_TIMEOUT = "10s"


def _migration_url() -> str:
    override = config.attributes.get("database_url")
    if override:
        return str(override)
    settings = Settings()
    if settings.migration_database_url is None:
        raise SystemExit(
            "MIGRATION_DATABASE_URL is not set. Set it in the environment or in .env "
            "(owner role; see .env.example)."
        )
    return settings.migration_database_url.get_secret_value()


def run_migrations_offline() -> None:
    context.configure(
        dialect_name="postgresql",
        literal_binds=True,
        transaction_per_migration=False,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_db_engine(
        _migration_url(), application_name="gridcast-migrations", pool_size=1, max_overflow=0
    )
    try:
        with engine.connect() as connection:
            current_user = connection.execute(text("SELECT current_user")).scalar_one()
            check_migration_role(current_user)
            connection.execute(text(f"SET lock_timeout = '{MIGRATION_LOCK_TIMEOUT}'"))
            # End the implicit transaction opened by the preflight queries, so that Alembic
            # starts (and commits) its own transaction around the migrations.
            connection.commit()

            context.configure(connection=connection)
            # All pending migrations run in ONE transaction: PostgreSQL DDL is transactional,
            # so a failure leaves the schema exactly as it was.
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
