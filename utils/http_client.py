"""Simple HTTP helper for fetching JSON from APIs."""

import os
import random
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import requests

from utils.config import Config
from utils.logger import get_logger

logger = get_logger("utils.http_client")

# Longest server-requested ``Retry-After`` wait that is honored. A longer one fails
# the request at once: retrying before the server allows it only adds load, and the
# caller's next scheduled run or cycle is the better retry.
MAX_RETRY_AFTER_SECONDS = 30.0
# The same limit for a read on a live delivery loop, which has its own backoff
# and must keep reporting progress.
LIVE_MAX_RETRY_AFTER_SECONDS = 5.0
# Each wait grows by up to this share, so clients throttled together do not retry together.
RETRY_JITTER_RATIO = 0.25


def envio_auth_headers() -> dict[str, str]:
    """Return the ``Authorization: Bearer`` header the hosted Envio indexer requires (empty if unset)."""
    password = os.getenv("ENVIO_PASSWORD")
    return {"Authorization": f"Bearer {password}"} if password else {}


def envio_retry_options() -> dict[str, Any]:
    """Return the ``request_with_retry`` retry budget for the hosted Envio indexer.

    Envio throttles for longer than the default budget lasts (three retries over
    seven seconds), which skipped hourly checks. Scheduled monitors pass these;
    the event subscriber keeps the default so its cycles stay short.
    """
    return {"retries": Config.get_envio_retry_count(), "backoff_factor": Config.get_envio_backoff_factor()}


def envio_live_retry_options() -> dict[str, Any]:
    """Return the ``request_with_retry`` retry budget for Envio reads on a live delivery loop.

    The default short retries, and a throttling wait above
    ``LIVE_MAX_RETRY_AFTER_SECONDS`` fails the read at once. A throttled read
    then ends within seconds and the loop retries the event with its own backoff.
    """
    return {"max_retry_after": LIVE_MAX_RETRY_AFTER_SECONDS}


def describe_request_error(exc: Exception) -> str:
    """Return a short failure description that leaves out the request URL."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"HTTP {exc.response.status_code} {exc.response.reason or ''}".strip()
    if isinstance(exc, requests.Timeout):
        return "timed out"
    if isinstance(exc, requests.ConnectionError):
        return "connection error"
    return str(exc)


def retry_after_seconds(response: requests.Response | None) -> float | None:
    """Return the wait a throttled or unavailable server asked for, in seconds.

    Reads ``Retry-After`` on a 429 or 503 response, as either a number of seconds
    or an HTTP date.

    Args:
        response: The failed response, if the request got one.

    Returns:
        The requested wait, or None when the header is absent or not valid.
    """
    if response is None or response.status_code not in (429, 503):
        return None
    raw = (response.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    if raw.isdecimal():
        return float(raw)
    try:
        retry_at = parsedate_to_datetime(raw)
    except ValueError:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


def request_with_retry(
    method: str,
    url: str,
    retries: int | None = None,
    backoff_factor: float | None = None,
    timeout: float | None = None,
    log_errors: bool = True,
    session: requests.Session | None = None,
    max_retry_after: float | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Make an HTTP request with exponential backoff retry on transient errors.

    Retries on rate limiting (429), 5xx server errors, connection errors, and
    timeouts. Raises immediately on other 4xx client errors.

    A valid ``Retry-After`` on a 429 or 503 replaces a shorter backoff wait, and one
    above ``max_retry_after`` raises at once. Every wait gets up to
    ``RETRY_JITTER_RATIO`` of random jitter on top.

    Args:
        method: HTTP method (get, post, etc.).
        url: The URL to request.
        retries: Number of retry attempts. Defaults to Config.get_retry_count().
        backoff_factor: Multiplier for exponential backoff. Defaults to Config.get_backoff_factor().
        timeout: Request timeout in seconds. Defaults to Config.get_request_timeout().
        log_errors: Log terminal failures. Disable when the caller reports its own failure.
        session: Send through this session to reuse its pooled connections. A session
            must not be shared across threads.
        max_retry_after: Longest ``Retry-After`` wait honored, in seconds. Defaults to
            ``MAX_RETRY_AFTER_SECONDS``.
        **kwargs: Additional arguments passed to requests.request().

    Returns:
        The successful Response object (with status already verified).

    Raises:
        requests.RequestException: After all retries are exhausted or on non-retryable errors.
    """
    if retries is None:
        retries = Config.get_retry_count()
    if backoff_factor is None:
        backoff_factor = Config.get_backoff_factor()
    if timeout is None:
        timeout = Config.get_request_timeout()
    if max_retry_after is None:
        max_retry_after = MAX_RETRY_AFTER_SECONDS

    last_exception: Exception | None = None
    for attempt in range(retries + 1):
        retry_after: float | None = None
        try:
            response = (session or requests).request(method, url, timeout=timeout, **kwargs)
            response.raise_for_status()
            return response
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else None
            if status_code is not None and status_code < 500 and status_code != 429:
                if log_errors:
                    logger.error("HTTP %s for %s: %s", status_code, url, e.response.text[:200])
                raise  # Do not retry permanent client errors.
            last_exception = e
            retry_after = retry_after_seconds(e.response)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_exception = e

        if retry_after is not None and retry_after > max_retry_after:
            if log_errors:
                logger.error(
                    "Request to %s asked to retry after %.0fs, above the %.0fs limit: %s",
                    url,
                    retry_after,
                    max_retry_after,
                    last_exception,
                )
            raise last_exception

        if attempt < retries:
            wait_time = max(backoff_factor * (2**attempt), retry_after or 0.0)
            wait_time += random.uniform(0, RETRY_JITTER_RATIO * wait_time)
            logger.warning(
                "Request to %s failed (attempt %d/%d): %s. Retrying in %.1fs...",
                url,
                attempt + 1,
                retries + 1,
                last_exception,
                wait_time,
            )
            time.sleep(wait_time)

    if log_errors:
        logger.error("Request to %s failed after %d attempts: %s", url, retries + 1, last_exception)
    # Failed attempts record an exception; preserve the existing invalid-budget behavior.
    raise last_exception  # ty: ignore[invalid-raise]


def fetch_json(
    url: str,
    method: str = "get",
    timeout: float | None = None,
    **kwargs: Any,
) -> dict | None:
    """Fetch JSON from a URL with retry and error handling.

    Returns the parsed JSON dict on success, or None on failure.
    """
    try:
        resp = request_with_retry(method, url, timeout=timeout, **kwargs)
        return resp.json()
    except Exception as e:
        logger.error("Request failed for %s: %s", url, e)
        return None
