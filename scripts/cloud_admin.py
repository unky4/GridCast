"""Explicit local-only cloud operations; secrets stay in ignored .env.cloud."""

import argparse
import os
import secrets
import shutil
import subprocess

from alembic import command
from alembic.config import Config
from psycopg import Cursor, sql
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from gridcast.config import Settings
from gridcast.db import create_db_engine, normalize_database_url, transaction


def initialize_temporary_password(cursor: Cursor, role: str) -> None:
    """Neon needs a plaintext initial password; console reset must follow this."""
    if role not in ("gridcast_writer", "gridcast_reader"):
        raise ValueError("only GridCast runtime roles may be initialised")
    cursor.execute(
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls, "
        "pg_has_role(rolname, 'neon_superuser', 'member') "
        "FROM pg_roles WHERE rolname = %s",
        (role,),
    )
    flags = cursor.fetchone()
    if flags is None or any(flags):
        raise RuntimeError("runtime role missing or elevated; inspect grants before continuing")
    # Utility DDL does not support protocol-bound password parameters. psycopg quotes
    # both identifier and literal safely. Never print this query or retain the password.
    # Neon can record the temporary value in statement history: reset via Console next.
    cursor.execute(
        sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(secrets.token_urlsafe(32))
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation", choices=["check", "psql", "bootstrap-passwords", "migrate", "smoke"]
    )
    parser.add_argument("--confirm-host")
    parser.add_argument("--confirm-database")
    args = parser.parse_args()
    settings = Settings(_env_file=".env.cloud", gridcast_env="cloud")
    if not settings.migration_database_url:
        parser.error("set MIGRATION_DATABASE_URL in .env.cloud")
    url = normalize_database_url(settings.migration_database_url)
    if not (url.host or "").endswith(".neon.tech") or "-pooler" in (url.host or ""):
        parser.error("owner must use a direct Neon host")
    if url.query.get("sslmode") not in ("require", "verify-ca", "verify-full"):
        parser.error("TLS is required")
    print(f"Target host={url.host} database={url.database}; environment=cloud")  # noqa: T201
    if args.operation == "bootstrap-passwords":
        engine = create_db_engine(settings.migration_database_url, pool_size=1, max_overflow=0)
        try:
            connection = engine.raw_connection()
            try:
                with connection.cursor() as cursor:
                    for role in ("gridcast_writer", "gridcast_reader"):
                        initialize_temporary_password(cursor, role)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
        finally:
            engine.dispose()
        print("Temporary passwords set. RESET BOTH roles in Neon Console before use.")  # noqa: T201
        return
    if args.operation == "psql":
        if shutil.which("psql") is None:
            parser.error(
                "PostgreSQL client 'psql' is not installed or is missing from PATH. "
                "Install the PostgreSQL client, then retry this command."
            )
        env = dict(os.environ)
        env.update(
            PGHOST=url.host or "",
            PGPORT=str(url.port or 5432),
            PGDATABASE=url.database or "",
            PGUSER=url.username or "",
            PGPASSWORD=url.password or "",
            PGSSLMODE=str(url.query["sslmode"]),
        )
        if "channel_binding" in url.query:
            env["PGCHANNELBINDING"] = str(url.query["channel_binding"])
        subprocess.run(["psql", "--no-psqlrc", "-v", "ON_ERROR_STOP=1"], env=env, check=True)
        return
    if args.operation == "migrate":
        if (args.confirm_host, args.confirm_database) != (url.host, url.database):
            parser.error("confirm exact target with --confirm-host and --confirm-database")
        config = Config("alembic.ini")
        config.attributes["database_url"] = url.render_as_string(hide_password=False)
        command.upgrade(config, "head")
        return
    roles = {"owner": settings.migration_database_url}
    if args.operation == "smoke":
        if not settings.database_url or not settings.api_database_url:
            parser.error("set writer DATABASE_URL and reader API_DATABASE_URL in .env.cloud")
        roles = {
            "gridcast_writer": settings.database_url,
            "gridcast_reader": settings.api_database_url,
        }
    for role, secret in roles.items():
        runtime = normalize_database_url(secret)
        if (runtime.host or "").replace(
            "-pooler.", "."
        ) != url.host or runtime.database != url.database:
            parser.error("runtime URL must target the same Neon database")
        if runtime.query.get("sslmode") not in ("require", "verify-ca", "verify-full"):
            parser.error("runtime TLS required")
        engine = create_db_engine(secret, pool_size=1, max_overflow=0)
        try:
            with transaction(engine, read_only=True, statement_timeout_ms=15000) as conn:
                user = conn.execute(text("SELECT current_user")).scalar_one()
                if role != "owner" and user != role:
                    raise RuntimeError("unexpected runtime role")
                size = conn.execute(
                    text("SELECT pg_database_size(current_database())")
                ).scalar_one()
                if args.operation == "smoke":
                    conn.execute(text("SELECT * FROM analytics.forecasts_published LIMIT 1"))
            if role == "gridcast_reader":
                # Disable read-only default locally to prove grants deny mutation.
                with engine.connect() as conn:
                    tx = conn.begin()
                    try:
                        conn.execute(text("SET TRANSACTION READ WRITE"))
                        conn.execute(text("DELETE FROM core.demand_versions WHERE false"))
                    except DBAPIError as exc:
                        if getattr(exc.orig, "sqlstate", None) != "42501":
                            raise
                    else:
                        raise RuntimeError("reader unexpectedly has DELETE privilege")
                    finally:
                        tx.rollback()
            print(f"{role}: connection verified; database_bytes={size}")  # noqa: T201
        finally:
            engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit(
            "Cloud operation failed; inspect provider status and configuration locally."
        ) from None
