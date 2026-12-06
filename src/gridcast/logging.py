"""Structured JSON logging with run IDs and secret redaction.

Every log line is one JSON object on stderr, e.g.::

    {"ts": "2026-12-06T10:00:00.123456Z", "level": "INFO", "logger": "gridcast.cli",
     "message": "smoke completed", "run_id": "3f0c...", "checks": 4}

Extra structured fields are passed with ``logger.info("msg", extra={"rows": 10})``.
The run ID is held in a context variable, so all code running inside
``bind_run_id(...)`` is tagged without passing the ID through every function.

Note: this module is ``gridcast.logging``; ``import logging`` below still refers to the
standard library because Python 3 imports are absolute.
"""

import contextvars
import json
import logging
import sys
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, TextIO

from gridcast.redaction import MASK, is_sensitive_key, redact

_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)

# Attributes present on every LogRecord; anything else was supplied via ``extra=``.
_STANDARD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "taskName",
}


def new_run_id() -> str:
    """Return a fresh random run identifier (UUID4 string)."""
    return str(uuid.uuid4())


def current_run_id() -> str | None:
    return _run_id.get()


@contextmanager
def bind_run_id(run_id: str) -> Iterator[str]:
    """Tag all log records emitted inside the ``with`` block with ``run_id``."""
    token = _run_id.set(run_id)
    try:
        yield run_id
    finally:
        _run_id.reset(token)


class JsonFormatter(logging.Formatter):
    """Format records as single-line JSON, redacting secrets in every string field."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(secrets)

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "run_id": _run_id.get(),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD_ATTRS and key not in payload:
                payload[key] = MASK if is_sensitive_key(key) else value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        # Redact before JSON encoding, so escaping cannot hide a secret from the matcher.
        safe = {key: self._redact_value(value) for key, value in payload.items()}
        return json.dumps(safe, default=str, ensure_ascii=False)

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return redact(value, self._secrets)
        if isinstance(value, dict):
            return {
                k: MASK if is_sensitive_key(str(k)) else self._redact_value(v)
                for k, v in value.items()
            }
        if isinstance(value, list | tuple):
            return [self._redact_value(v) for v in value]
        if value is None or isinstance(value, bool | int | float):
            return value
        return redact(str(value), self._secrets)  # unknown objects: log their redacted str()


_HANDLER_MARKER = "_gridcast_handler"


def configure_logging(
    level: str = "INFO", secrets: Iterable[str] = (), stream: TextIO | None = None
) -> None:
    """Install the JSON handler on the root logger (idempotent: replaces a previous one)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            root.removeHandler(handler)
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter(secrets))
    setattr(handler, _HANDLER_MARKER, True)
    root.addHandler(handler)
    root.setLevel(level)
    # httpx logs every request URL at INFO; GridCast logs its own structured line per
    # response (gridcast.ingestion.http), so keep only the library's warnings.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, root.level))
