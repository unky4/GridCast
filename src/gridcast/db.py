"""Database access helpers: URL normalisation, engine creation and transaction scope.

GridCast uses SQLAlchemy *Core* (``text()`` SQL with bound parameters), not the ORM. A
``Connection`` opened by :func:`transaction` is therefore the unit of work: everything inside
the ``with`` block commits together or rolls back together.

Credentials: URLs are accepted as ``SecretStr`` or ``str`` and converted straight into a
SQLAlchemy ``URL`` object, whose ``repr``/``str`` mask the password. Engines are created with
``hide_parameters=True`` so bound values (which could be sensitive) are not echoed in errors.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from pydantic import SecretStr
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

DRIVERNAME = "postgresql+psycopg"
_ACCEPTED_DRIVERNAMES = frozenset({"postgres", "postgresql", DRIVERNAME})
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "db", "postgres"})

DEFAULT_CONNECT_TIMEOUT_S = 10
DEFAULT_POOL_SIZE = 2
DEFAULT_MAX_OVERFLOW = 2
DEFAULT_POOL_TIMEOUT_S = 10
DEFAULT_POOL_RECYCLE_S = 1800


class DatabaseConfigError(ValueError):
    """A database URL is missing or malformed. The message never contains the URL itself."""


def normalize_database_url(raw: str | SecretStr) -> URL:
    """Return a SQLAlchemy URL that uses the psycopg 3 driver.

    Providers such as Neon hand out ``postgresql://...`` (and some tools ``postgres://``);
    SQLAlchemy would interpret ``postgresql://`` as psycopg2. Only the driver name changes:
    user, password, host, port, database and every query parameter (``sslmode=require``,
    ``channel_binding``, ...) are preserved exactly.
    """
    value = raw.get_secret_value() if isinstance(raw, SecretStr) else raw
    value = value.strip()
    if not value:
        raise DatabaseConfigError("database URL is empty")
    try:
        url = make_url(value)
    except ArgumentError:
        # Do not chain or echo: the original exception text contains the URL.
        raise DatabaseConfigError("database URL could not be parsed") from None
    if url.drivername not in _ACCEPTED_DRIVERNAMES:
        raise DatabaseConfigError(
            f"unsupported database driver {url.drivername!r}; use postgresql:// or {DRIVERNAME}://"
        )
    if not url.database:
        raise DatabaseConfigError("database URL must name a database")
    return url.set(drivername=DRIVERNAME)


def is_local_url(url: URL) -> bool:
    """True when the URL points at this machine or a Compose service name."""
    return (url.host or "localhost") in LOCAL_HOSTS


def create_db_engine(
    raw_url: str | SecretStr | URL,
    *,
    application_name: str = "gridcast",
    pool_size: int = DEFAULT_POOL_SIZE,
    max_overflow: int = DEFAULT_MAX_OVERFLOW,
    connect_timeout_s: int = DEFAULT_CONNECT_TIMEOUT_S,
) -> Engine:
    """Create a small, bounded connection pool.

    - ``pool_size + max_overflow`` caps concurrent connections (free tiers have low limits);
    - ``pool_timeout`` fails fast instead of queueing forever when the pool is exhausted;
    - ``pool_pre_ping`` replaces connections a server or proxy closed while idle (e.g. Neon
      scale-to-zero);
    - ``connect_timeout`` bounds the TCP/TLS handshake;
    - ``application_name`` makes sessions identifiable in ``pg_stat_activity``.

    Statement timeouts are set per transaction (see :func:`transaction`) rather than as a
    connection ``options`` startup parameter, which some connection poolers reject.
    """
    if isinstance(raw_url, URL):
        raw_url = raw_url.render_as_string(hide_password=False)
    url = normalize_database_url(raw_url)
    engine = create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=DEFAULT_POOL_TIMEOUT_S,
        pool_recycle=DEFAULT_POOL_RECYCLE_S,
        pool_pre_ping=True,
        hide_parameters=True,
        connect_args={
            "connect_timeout": connect_timeout_s,
            "application_name": application_name,
        },
    )
    _force_utc_sessions(engine)
    return engine


def _force_utc_sessions(engine: Engine) -> None:
    """Make every new connection use UTC, whatever the role or server default is.

    Python receives aware datetimes either way; this keeps ``timestamptz`` text output and
    calendar arithmetic (``+ interval '1 day'``) consistent across environments.
    """

    @event.listens_for(engine, "connect")
    def _set_timezone(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
        dbapi_connection.commit()


@contextmanager
def transaction(
    engine: Engine,
    *,
    read_only: bool = False,
    statement_timeout_ms: int | None = None,
) -> Iterator[Connection]:
    """Run a block in one database transaction: commit on success, roll back on any error.

    ``read_only=True`` issues ``SET TRANSACTION READ ONLY`` so PostgreSQL itself rejects
    writes. ``statement_timeout_ms`` uses ``SET LOCAL``, which lasts only until this
    transaction ends and so cannot leak to the next user of a pooled connection.
    """
    with engine.begin() as connection:
        if read_only:
            connection.execute(text("SET TRANSACTION READ ONLY"))
        if statement_timeout_ms is not None:
            if statement_timeout_ms <= 0:
                raise ValueError("statement_timeout_ms must be positive")
            # SET does not accept bind parameters; set_config(..., is_local => true) does.
            connection.execute(
                text("SELECT set_config('statement_timeout', :value, true)"),
                {"value": f"{int(statement_timeout_ms)}ms"},
            )
        yield connection
