"""Tests for shared HTTP retry behavior."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import Mock

import pytest
import requests

from utils import http_client


def _response(status_code: int) -> requests.Response:
    """Build a minimal response whose ``raise_for_status`` behaves normally."""
    response = requests.Response()
    response.status_code = status_code
    response.url = "https://example.com/data"
    return response


def test_request_with_retry_retries_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: Iterator[requests.Response] = iter((_response(429), _response(200)))
    calls: list[str] = []

    def request(method: str, url: str, **_kwargs: object) -> requests.Response:
        calls.append(f"{method}:{url}")
        return next(responses)

    monkeypatch.setattr(http_client.requests, "request", request)
    monkeypatch.setattr(http_client.time, "sleep", lambda _seconds: None)

    response = http_client.request_with_retry(
        "get",
        "https://example.com/data",
        retries=1,
        backoff_factor=0,
        timeout=1,
    )

    assert response.status_code == 200
    assert len(calls) == 2


def test_request_with_retry_retries_tls_error(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: Iterator[requests.Response | requests.exceptions.SSLError] = iter(
        (requests.exceptions.SSLError("unexpected EOF"), _response(200))
    )
    calls: list[str] = []

    def request(method: str, url: str, **_kwargs: object) -> requests.Response:
        calls.append(f"{method}:{url}")
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(http_client.requests, "request", request)
    monkeypatch.setattr(http_client.time, "sleep", lambda _seconds: None)

    response = http_client.request_with_retry(
        "get",
        "https://example.com/data",
        retries=1,
        backoff_factor=0,
        timeout=1,
    )

    assert response.status_code == 200
    assert len(calls) == 2


def test_request_with_retry_does_not_retry_permanent_client_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def request(method: str, url: str, **_kwargs: object) -> requests.Response:
        calls.append(f"{method}:{url}")
        return _response(400)

    monkeypatch.setattr(http_client.requests, "request", request)

    log_error = Mock()
    monkeypatch.setattr(http_client.logger, "error", log_error)

    with pytest.raises(requests.HTTPError):
        http_client.request_with_retry(
            "get",
            "https://example.com/data",
            backoff_factor=0,
            timeout=1,
        )

    assert len(calls) == 1
    log_error.assert_called()


def test_request_with_retry_stops_after_rate_limit_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def request(method: str, url: str, **_kwargs: object) -> requests.Response:
        calls.append(f"{method}:{url}")
        return _response(429)

    monkeypatch.setattr(http_client.requests, "request", request)
    monkeypatch.setattr(http_client.time, "sleep", lambda _seconds: None)

    with pytest.raises(requests.HTTPError):
        http_client.request_with_retry(
            "get",
            "https://example.com/data",
            retries=2,
            backoff_factor=0,
            timeout=1,
        )

    assert len(calls) == 3


def _throttled(retry_after: str | None, status_code: int = 429) -> requests.Response:
    """Build a throttled response, with ``Retry-After`` when given."""
    response = _response(status_code)
    response.reason = "Too Many Requests"
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


def _run_with_sleeps(
    monkeypatch: pytest.MonkeyPatch, responses: list[requests.Response], backoff_factor: float
) -> tuple[list[float], int]:
    """Run a request against ``responses`` and return the waits and the number of attempts."""
    remaining = list(responses)
    sleeps: list[float] = []
    attempts = 0

    def request(_method: str, _url: str, **_kwargs: object) -> requests.Response:
        nonlocal attempts
        attempts += 1
        return remaining.pop(0)

    monkeypatch.setattr(http_client.requests, "request", request)
    monkeypatch.setattr(http_client.time, "sleep", sleeps.append)
    try:
        http_client.request_with_retry(
            "get", "https://example.com/data", retries=3, backoff_factor=backoff_factor, timeout=1, log_errors=False
        )
    except requests.HTTPError:
        pass
    return sleeps, attempts


def test_retry_after_replaces_a_shorter_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps, attempts = _run_with_sleeps(monkeypatch, [_throttled("7"), _response(200)], backoff_factor=1.0)

    assert attempts == 2
    assert len(sleeps) == 1
    assert 7 <= sleeps[0] <= 7 * (1 + http_client.RETRY_JITTER_RATIO)


def test_backoff_longer_than_retry_after_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps, _attempts = _run_with_sleeps(monkeypatch, [_throttled("1"), _response(200)], backoff_factor=5.0)

    assert 5 <= sleeps[0] <= 5 * (1 + http_client.RETRY_JITTER_RATIO)


def test_retry_after_above_the_limit_fails_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    too_long = str(int(http_client.MAX_RETRY_AFTER_SECONDS) + 1)

    sleeps, attempts = _run_with_sleeps(monkeypatch, [_throttled(too_long), _response(200)], backoff_factor=1.0)

    assert attempts == 1
    assert sleeps == []


def test_live_budget_fails_on_a_wait_the_default_budget_honors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(http_client.time, "sleep", lambda _seconds: None)
    live = http_client.envio_live_retry_options()
    assert live == {"max_retry_after": http_client.LIVE_MAX_RETRY_AFTER_SECONDS}

    for options, expected_attempts in ((live, 1), ({}, 2)):
        responses = [_throttled("10"), _response(200)]
        attempts: list[str] = []

        def request(method: str, _url: str, **_kwargs: object) -> requests.Response:
            attempts.append(method)
            return responses[len(attempts) - 1]

        monkeypatch.setattr(http_client.requests, "request", request)
        try:
            http_client.request_with_retry("get", "https://example.com/data", retries=3, backoff_factor=1.0, **options)
        except requests.HTTPError:
            pass
        assert len(attempts) == expected_attempts


@pytest.mark.parametrize("header", [None, "", "soon", "-5", "1.5"])
def test_invalid_retry_after_falls_back_to_backoff(monkeypatch: pytest.MonkeyPatch, header: str | None) -> None:
    sleeps, attempts = _run_with_sleeps(
        monkeypatch, [_throttled(header), _throttled(header), _response(200)], backoff_factor=1.0
    )

    assert attempts == 3
    ratio = 1 + http_client.RETRY_JITTER_RATIO
    assert 1 <= sleeps[0] <= 1 * ratio
    assert 2 <= sleeps[1] <= 2 * ratio


def test_retry_after_is_read_from_an_http_date_and_a_503() -> None:
    in_ten_seconds = format_datetime(datetime.now(UTC) + timedelta(seconds=10), usegmt=True)

    wait = http_client.retry_after_seconds(_throttled(in_ten_seconds, status_code=503))

    assert wait is not None and 8 <= wait <= 10
    assert http_client.retry_after_seconds(_throttled(format_datetime(datetime.now(UTC) - timedelta(hours=1)))) == 0


def test_retry_after_is_ignored_outside_throttling_responses() -> None:
    assert http_client.retry_after_seconds(None) is None
    assert http_client.retry_after_seconds(_throttled("5", status_code=500)) is None


def test_describe_request_error_leaves_out_the_url() -> None:
    error = requests.HTTPError("429 Client Error for url: https://example.com/data", response=_throttled(None))

    assert http_client.describe_request_error(error) == "HTTP 429 Too Many Requests"
    assert http_client.describe_request_error(requests.Timeout("https://example.com/data")) == "timed out"
    assert http_client.describe_request_error(requests.ConnectionError("https://example.com")) == "connection error"


def test_envio_retry_budget_outlasts_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENVIO_RETRY_COUNT", raising=False)
    monkeypatch.delenv("ENVIO_BACKOFF_FACTOR", raising=False)
    assert http_client.envio_retry_options() == {"retries": 4, "backoff_factor": 2.0}

    monkeypatch.setenv("ENVIO_RETRY_COUNT", "6")
    monkeypatch.setenv("ENVIO_BACKOFF_FACTOR", "0.5")
    assert http_client.envio_retry_options() == {"retries": 6, "backoff_factor": 0.5}
