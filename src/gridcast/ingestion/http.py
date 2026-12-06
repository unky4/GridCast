"""A small, bounded JSON-over-HTTP client with explicit retry rules.

Retry policy (why each case is or is not retried):

- **Retried** (transient: trying again later can succeed): connect/read timeouts, network
  errors, HTTP 429 Too Many Requests, 500, 502, 503 and 504.
- **Not retried** (permanent: the same request would fail again): any other 4xx such as
  400 Bad Request (invalid parameters) or 404, malformed JSON, an oversized response.

Waiting between attempts uses exponential backoff with jitter: ``base * 2**(attempt-1)``
seconds (capped), multiplied by a random factor in [0.5, 1.0] so that many clients do not
retry in lock-step. A 429/503 ``Retry-After`` header (seconds or HTTP date) is honoured
when it is within ``max_retry_after_s``; a longer demand is treated as a failure rather than
blocking a batch job for an unbounded time.

Every attempt, including retries, counts against a shared :class:`RequestBudget`, so one
command can never send more than a fixed number of requests in total.

Nothing here touches the database: responses are returned as :class:`FetchResult` objects
and loaded later, so no database transaction is ever held open during a network call.
"""

import hashlib
import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from gridcast import __version__
from gridcast.timeutils import utc_now

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 28 days of INDO is ~270 kB
# Identifies the software only; no personal or contact details are sent to providers.
USER_AGENT = f"gridcast/{__version__} (non-commercial personal project)"


class SourceError(Exception):
    """A source request or response could not be used.

    ``reason`` is a short machine-readable code stored in run details, e.g. ``http_400``,
    ``timeout``, ``malformed_json``, ``schema_mismatch``, ``empty_response``.
    """

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        retryable: bool = False,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable
        self.retry_after_s = retry_after_s  # server-requested wait (Retry-After), if any


class RequestBudgetExceeded(SourceError):
    def __init__(self, limit: int) -> None:
        super().__init__("request_budget_exceeded", f"request budget of {limit} exhausted")


class RequestBudget:
    """Counts HTTP attempts across all clients of one command invocation."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("request budget must be at least 1")
        self.limit = limit
        self.used = 0

    def take(self) -> None:
        if self.used >= self.limit:
            raise RequestBudgetExceeded(self.limit)
        self.used += 1


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    backoff_base_s: float = 1.0
    backoff_cap_s: float = 30.0
    max_retry_after_s: float = 60.0

    def backoff_s(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """Delay after failed attempt number ``attempt`` (1-based), with jitter."""
        delay = min(self.backoff_cap_s, self.backoff_base_s * 2 ** (attempt - 1))
        return delay * (0.5 + 0.5 * rng())


@dataclass(frozen=True)
class FetchResult:
    """A successfully received (2xx) response with its provenance."""

    url: str  # without query string
    params: dict[str, Any]
    status_code: int
    body: bytes = field(repr=False)
    data: Any = field(repr=False)
    retrieved_at: datetime
    attempts: int
    elapsed_ms: int
    content_type: str | None

    @property
    def checksum_sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date), else None."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, (when - now).total_seconds())


class JsonHttpClient:
    """GET JSON from one base URL with timeouts, bounded retries and a request budget."""

    def __init__(
        self,
        base_url: str,
        *,
        budget: RequestBudget,
        timeout_s: float = 30.0,
        retry: RetryPolicy | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = utc_now,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        source: str = "http",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.budget = budget
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.clock = clock
        self.max_response_bytes = max_response_bytes
        self.source = source
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_s, connect=min(10.0, timeout_s)),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            transport=transport,
            follow_redirects=False,
            trust_env=transport is None,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "JsonHttpClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def get_json(self, path: str, params: Mapping[str, Any]) -> FetchResult:
        """GET ``path`` and decode JSON, retrying transient failures; raise SourceError."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        attempt = 0
        while True:
            attempt += 1
            self.budget.take()
            started = time.monotonic()
            try:
                return self._attempt(url, path, dict(params), attempt, started)
            except SourceError as error:
                if not error.retryable or attempt >= self.retry.max_attempts:
                    logger.warning(
                        "source request failed",
                        extra={
                            "source": self.source,
                            "path": path,
                            "attempt": attempt,
                            "reason": error.reason,
                            "error": str(error),
                        },
                    )
                    raise
                delay = error.retry_after_s
                if delay is None:
                    delay = self.retry.backoff_s(attempt)
                logger.info(
                    "retrying source request",
                    extra={
                        "source": self.source,
                        "path": path,
                        "attempt": attempt,
                        "reason": error.reason,
                        "wait_s": round(delay, 2),
                    },
                )
                self.sleep(delay)

    def _attempt(
        self, url: str, path: str, params: dict[str, Any], attempt: int, started: float
    ) -> FetchResult:
        try:
            with self._client.stream("GET", path, params=params) as response:
                body = self._read_bounded(response)
        except httpx.TimeoutException as error:
            raise SourceError(
                "timeout", f"timed out: {type(error).__name__}", retryable=True
            ) from error
        except httpx.TransportError as error:
            raise SourceError(
                "transport", f"network error: {type(error).__name__}", retryable=True
            ) from error
        retrieved_at = self.clock()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status = response.status_code
        logger.info(
            "source response",
            extra={
                "source": self.source,
                "path": path,
                "params": params,
                "status": status,
                "attempt": attempt,
                "elapsed_ms": elapsed_ms,
                "bytes": len(body),
            },
        )
        if status in RETRYABLE_STATUS:
            retry_after = parse_retry_after(response.headers.get("Retry-After"), retrieved_at)
            if retry_after is not None and retry_after > self.retry.max_retry_after_s:
                raise SourceError(
                    f"http_{status}",
                    f"HTTP {status}: Retry-After {retry_after:.0f}s exceeds the "
                    f"{self.retry.max_retry_after_s:.0f}s limit",
                )
            raise SourceError(
                f"http_{status}",
                f"HTTP {status} from {path}",
                retryable=True,
                retry_after_s=retry_after,
            )
        if not 200 <= status < 300:
            raise SourceError(f"http_{status}", f"HTTP {status} from {path}: {_error_hint(body)}")
        try:
            data = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise SourceError("malformed_json", f"response is not valid JSON: {error}") from None
        return FetchResult(
            url=url,
            params=params,
            status_code=status,
            body=body,
            data=data,
            retrieved_at=retrieved_at,
            attempts=attempt,
            elapsed_ms=elapsed_ms,
            content_type=response.headers.get("Content-Type"),
        )

    def _read_bounded(self, response: httpx.Response) -> bytes:
        declared = response.headers.get("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_response_bytes:
            raise SourceError("response_too_large", f"Content-Length {declared} exceeds limit")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > self.max_response_bytes:
                raise SourceError(
                    "response_too_large", f"response exceeds {self.max_response_bytes} bytes"
                )
            chunks.append(chunk)
        return b"".join(chunks)


def _error_hint(body: bytes, limit: int = 300) -> str:
    """A short, single-line excerpt of an error body (validation messages, not data)."""
    text = body[:limit].decode("utf-8", errors="replace")
    return " ".join(text.split())
