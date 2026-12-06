import pytest
from pydantic import SecretStr

from gridcast.db import (
    DatabaseConfigError,
    create_db_engine,
    is_local_url,
    normalize_database_url,
)

FAKE_PASSWORD = "fake-pw-123"  # synthetic test value, not a real credential


@pytest.mark.parametrize(
    "raw",
    [
        f"postgresql://writer:{FAKE_PASSWORD}@db.example.invalid:5432/gridcast",
        f"postgres://writer:{FAKE_PASSWORD}@db.example.invalid:5432/gridcast",
        f"postgresql+psycopg://writer:{FAKE_PASSWORD}@db.example.invalid:5432/gridcast",
    ],
)
def test_normalises_to_psycopg_driver_keeping_everything_else(raw: str) -> None:
    url = normalize_database_url(raw)
    assert url.drivername == "postgresql+psycopg"
    assert (url.username, url.password, url.host, url.port, url.database) == (
        "writer",
        FAKE_PASSWORD,
        "db.example.invalid",
        5432,
        "gridcast",
    )


def test_tls_and_provider_query_parameters_are_preserved() -> None:
    raw = (
        f"postgresql://owner:{FAKE_PASSWORD}@ep-x.example.invalid/gridcast"
        "?sslmode=require&channel_binding=require"
    )
    url = normalize_database_url(SecretStr(raw))
    assert dict(url.query) == {"sslmode": "require", "channel_binding": "require"}


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "empty"),
        ("   ", "empty"),
        (f"mysql://u:{FAKE_PASSWORD}@h/db", "unsupported database driver"),
        (f"postgresql+psycopg2://u:{FAKE_PASSWORD}@h/db", "unsupported database driver"),
        (f"postgresql://u:{FAKE_PASSWORD}@h:5432", "must name a database"),
        ("not a url at all", "could not be parsed"),
    ],
)
def test_rejects_bad_urls_without_echoing_them(raw: str, message: str) -> None:
    with pytest.raises(DatabaseConfigError, match=message) as caught:
        normalize_database_url(raw)
    assert FAKE_PASSWORD not in str(caught.value)
    assert caught.value.__cause__ is None


def test_engine_does_not_reveal_password_and_is_bounded() -> None:
    # create_engine does not connect, so no server is needed here.
    engine = create_db_engine(
        f"postgresql://writer:{FAKE_PASSWORD}@db.example.invalid/gridcast", pool_size=3
    )
    try:
        assert FAKE_PASSWORD not in repr(engine)
        assert FAKE_PASSWORD not in str(engine.url)
        assert engine.url.drivername == "postgresql+psycopg"
        assert engine.pool.size() == 3
        assert engine.hide_parameters is True
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("127.0.0.1", True),
        ("db", True),
        ("ep-cool-name.eu-west-2.aws.neon.tech", False),
        ("db.example.invalid", False),
    ],
)
def test_is_local_url(host: str, expected: bool) -> None:
    assert is_local_url(normalize_database_url(f"postgresql://u@{host}/gridcast")) is expected
