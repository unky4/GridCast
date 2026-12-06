"""JsonHttpClient retry, timeout, budget and error behaviour, with a mock transport."""

from datetime import UTC, datetime

import httpx
import pytest

from gridcast.ingestion.http import (
    JsonHttpClient,
    RequestBudget,
    RetryPolicy,
    SourceError,
    parse_retry_after,
)
from tests.fakes import FixedClock, ScriptedTransport, json_response

NOW = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)


def make_client(
    transport: httpx.BaseTransport, *, budget: int = 20, attempts: int = 4, **kwargs
) -> tuple[JsonHttpClient, list[float]]:
    sleeps: list[float] = []
    client = JsonHttpClient(
        "https://api.example.invalid/v1",
        budget=RequestBudget(budget),
        retry=RetryPolicy(max_attempts=attempts),
        transport=transport,
        sleep=sleeps.append,
        clock=FixedClock(NOW),
        **kwargs,
    )
    return client, sleeps


def test_valid_json_returns_body_checksum_and_retrieval_time() -> None:
    transport = ScriptedTransport({"/thing": [json_response({"data": [1, 2]})]})
    client, sleeps = make_client(transport)

    result = client.get_json("thing", {"a": "1"})

    assert result.data == {"data": [1, 2]}
    assert result.status_code == 200
    assert result.retrieved_at == NOW
    assert result.attempts == 1
    assert len(result.checksum_sha256) == 64
    assert result.url == "https://api.example.invalid/v1/thing"
    assert transport.requests[0].url.params["a"] == "1"
    assert "gridcast/" in transport.requests[0].headers["User-Agent"]
    assert sleeps == []


def test_429_honours_retry_after_then_succeeds() -> None:
    transport = ScriptedTransport(
        {"/thing": [json_response({}, 429, {"Retry-After": "7"}), json_response({"ok": True})]}
    )
    client, sleeps = make_client(transport)

    result = client.get_json("thing", {})

    assert result.data == {"ok": True}
    assert result.attempts == 2
    assert sleeps == [7.0]


def test_retry_after_longer_than_limit_fails_without_waiting() -> None:
    transport = ScriptedTransport({"/thing": [json_response({}, 429, {"Retry-After": "3600"})]})
    client, sleeps = make_client(transport)

    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})

    assert excinfo.value.reason == "http_429"
    assert len(transport.requests) == 1
    assert sleeps == []


def test_500_is_retried_with_growing_backoff_until_attempts_run_out() -> None:
    transport = ScriptedTransport({"/thing": [500]})
    client, sleeps = make_client(transport, attempts=4)

    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})

    assert excinfo.value.reason == "http_500"
    assert len(transport.requests) == 4  # bounded: never more than max_attempts
    assert len(sleeps) == 3
    # jitter keeps each delay within [0.5, 1.0] x base * 2**(n-1)
    for attempt, delay in enumerate(sleeps, start=1):
        assert 0.5 * 2 ** (attempt - 1) <= delay <= 2 ** (attempt - 1)


def test_503_then_success() -> None:
    transport = ScriptedTransport({"/thing": [503, json_response({"ok": 1})]})
    client, sleeps = make_client(transport)
    assert client.get_json("thing", {}).attempts == 2
    assert len(sleeps) == 1


@pytest.mark.parametrize("status", [400, 404, 422])
def test_invalid_request_is_not_retried(status: int) -> None:
    body = {"title": "One or more validation errors occurred.", "errors": {"": ["bad range"]}}
    transport = ScriptedTransport({"/thing": [json_response(body, status)]})
    client, sleeps = make_client(transport)

    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})

    assert excinfo.value.reason == f"http_{status}"
    assert "bad range" in str(excinfo.value)  # the validation message is kept for diagnosis
    assert not excinfo.value.retryable
    assert len(transport.requests) == 1
    assert sleeps == []


def test_timeout_is_retried_then_reported() -> None:
    transport = ScriptedTransport({"/thing": [httpx.ReadTimeout("slow")]})
    client, sleeps = make_client(transport, attempts=2)

    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})

    assert excinfo.value.reason == "timeout"
    assert len(transport.requests) == 2
    assert len(sleeps) == 1


def test_connection_error_then_success() -> None:
    transport = ScriptedTransport(
        {"/thing": [httpx.ConnectError("refused"), json_response({"ok": 1})]}
    )
    client, _ = make_client(transport)
    assert client.get_json("thing", {}).attempts == 2


def test_malformed_json_is_not_retried() -> None:
    transport = ScriptedTransport({"/thing": [httpx.Response(200, content=b"{not json")]})
    client, sleeps = make_client(transport)

    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})

    assert excinfo.value.reason == "malformed_json"
    assert len(transport.requests) == 1


def test_oversized_response_is_rejected() -> None:
    transport = ScriptedTransport(
        {"/thing": [httpx.Response(200, content=b"[" + b"1," * 600 + b"1]")]}
    )
    client, _ = make_client(transport, max_response_bytes=1000)

    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})
    assert excinfo.value.reason == "response_too_large"


def test_request_budget_is_shared_and_counts_retries() -> None:
    transport = ScriptedTransport({"/thing": [500, json_response({"ok": 1})]})
    client, _ = make_client(transport, budget=3)

    client.get_json("thing", {})  # 2 attempts
    transport.scripts["/thing"] = [500]
    with pytest.raises(SourceError) as excinfo:
        client.get_json("thing", {})  # 1 more attempt allowed, then the budget is exhausted

    assert excinfo.value.reason == "request_budget_exceeded"
    assert len(transport.requests) == 3


def test_parse_retry_after_accepts_seconds_and_http_dates() -> None:
    assert parse_retry_after("12", NOW) == 12.0
    assert parse_retry_after("Sun, 06 Dec 2026 09:00:30 GMT", NOW) == 30.0
    assert parse_retry_after("Sun, 06 Dec 2026 08:00:00 GMT", NOW) == 0.0  # in the past
    assert parse_retry_after("soon", NOW) is None
    assert parse_retry_after(None, NOW) is None


def test_backoff_is_capped() -> None:
    policy = RetryPolicy(backoff_base_s=1, backoff_cap_s=5)
    assert policy.backoff_s(10, rng=lambda: 1.0) == 5
    assert policy.backoff_s(1, rng=lambda: 0.0) == 0.5
