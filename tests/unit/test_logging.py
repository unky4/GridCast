import io
import json
import logging
from collections.abc import Iterator

import pytest

from gridcast.logging import bind_run_id, configure_logging, current_run_id, new_run_id
from gridcast.redaction import redact, redact_url

FAKE_PASSWORD = "s3cr3t-fake-pw"  # synthetic test value


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    """Capture JSON log output from the project handler; restore root logger afterwards."""
    root = logging.getLogger()
    old_handlers, old_level = list(root.handlers), root.level
    stream = io.StringIO()
    configure_logging("DEBUG", secrets=[FAKE_PASSWORD], stream=stream)
    yield stream
    root.handlers[:] = old_handlers
    root.setLevel(old_level)


def read_lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "postgresql+psycopg://writer:pa55word@localhost:5432/gridcast",
            "postgresql+psycopg://writer:***@localhost:5432/gridcast",
        ),
        ("https://user:tok@example.invalid/path", "https://user:***@example.invalid/path"),
        ("connect to postgresql://u:p@h/db now", "connect to postgresql://u:***@h/db now"),
        # no credentials: unchanged
        ("http://localhost:8000/v1/status", "http://localhost:8000/v1/status"),
    ],
)
def test_redact_url_masks_only_the_password(text: str, expected: str) -> None:
    assert redact_url(text) == expected


def test_redact_masks_key_value_pairs_and_known_secrets() -> None:
    text = f"retry with password={FAKE_PASSWORD}&sslmode=require token: abc123; raw {FAKE_PASSWORD}"
    result = redact(text, secrets=[FAKE_PASSWORD])
    assert FAKE_PASSWORD not in result
    assert "abc123" not in result
    assert "sslmode=require" in result  # non-secret parameters are preserved


def test_log_lines_are_json_with_run_id(log_stream: io.StringIO) -> None:
    log = logging.getLogger("gridcast.test")
    run_id = new_run_id()

    with bind_run_id(run_id):
        log.info("rows loaded", extra={"rows": 48})
    log.info("outside run")

    inside, outside = read_lines(log_stream)
    assert inside["message"] == "rows loaded"
    assert inside["level"] == "INFO"
    assert inside["rows"] == 48
    assert inside["run_id"] == run_id
    assert str(inside["ts"]).endswith("Z")
    assert outside["run_id"] is None
    assert current_run_id() is None  # context restored after the with-block


def test_logs_never_contain_url_credentials(log_stream: io.StringIO) -> None:
    log = logging.getLogger("gridcast.test")
    url = f"postgresql://writer:{FAKE_PASSWORD}@db.example.invalid/gridcast"

    log.warning("cannot connect to %s", url)
    log.info("config", extra={"target": url, "password": "anything", "nested": {"token": "x"}})
    try:
        raise RuntimeError(f"connection failed for {url}")
    except RuntimeError:
        log.exception("failure")

    output = log_stream.getvalue()
    assert FAKE_PASSWORD not in output
    assert "anything" not in output
    first, second, third = read_lines(log_stream)
    assert (
        first["message"] == "cannot connect to postgresql://writer:***@db.example.invalid/gridcast"
    )
    assert second["password"] == "***"
    assert second["nested"] == {"token": "***"}
    assert "RuntimeError" in str(third["exception"])


def test_configure_logging_is_idempotent(log_stream: io.StringIO) -> None:
    configure_logging("INFO", stream=log_stream)
    configure_logging("INFO", stream=log_stream)
    logging.getLogger("gridcast.test").info("once")
    assert len(read_lines(log_stream)) == 1
