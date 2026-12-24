"""Transport for the Morpho Read API (https://docs.morpho.org/api/).

Every request goes through one per-process guard, because Morpho limits each IP
to 750 requests per minute and blocks an IP for 7 days above 834 requests in 10
minutes. A 429 stops all further requests until its ``Retry-After`` has passed:
it is never retried, since asking again only deepens the block.

The limits count requests, not connections, so threads may send at the same time
(see ``_parallel.py``). Each keeps its connection open.
"""

import threading
import time
from collections import deque
from collections.abc import Iterator
from typing import Any

import requests

from protocols.morpho._shared import MorphoMonitoringError
from utils.chains import Chain
from utils.config import Config
from utils.http_client import request_with_retry
from utils.logger import get_logger

API_URL = "https://api.morpho.org"
PAGE_SIZE = 1000  # API maximum; the default of 100 costs ten times the requests

RATE_WINDOW_SECONDS = 600
# Per process. markets.py and markets_v2.py run back to back, so two full budgets
# must stay below the 834 requests per window that block the IP for 7 days.
MAX_REQUESTS_PER_WINDOW = 350
# Used when a 429 carries no readable Retry-After; the documented minimum is 600.
DEFAULT_RETRY_AFTER_SECONDS = 600
# After this many consecutive requests failed every retry, stop asking for a while,
# so an outage does not cost a full set of timeouts for each vault and market.
MAX_CONSECUTIVE_FAILURES = 3
OUTAGE_PAUSE_SECONDS = 300
# For all threads of the process. More connections do not help: opening them then takes
# longer than the reads.
MAX_PARALLEL_REQUESTS = 8

logger = get_logger("morpho.read_api")


class MorphoApiError(MorphoMonitoringError):
    """Raised when a Morpho Read API request fails or returns an unusable response."""


class MorphoNotFoundError(MorphoApiError):
    """Raised when the Read API does not know the requested resource."""


class MorphoRateLimitError(MorphoApiError):
    """Raised when a request was refused by, or withheld to respect, the API rate limit."""


class RequestGuard:
    """Counts requests in a rolling window and refuses them while the API is off limits.

    Shared by every thread of the process.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sent: deque[float] = deque()
        self._failures = 0
        self._paused_until = 0.0
        self._pause_reason = ""

    def acquire(self, context: str) -> None:
        """Count one request, or raise without sending it.

        Raises:
            MorphoRateLimitError: While paused, or when the window's budget is spent.
        """
        with self._lock:
            now = time.monotonic()
            if now < self._paused_until:
                raise MorphoRateLimitError(f"Skipped {context}: {self._pause_reason}")
            while self._sent and now - self._sent[0] >= RATE_WINDOW_SECONDS:
                self._sent.popleft()
            if len(self._sent) >= MAX_REQUESTS_PER_WINDOW:
                raise MorphoRateLimitError(
                    f"Skipped {context}: budget of {MAX_REQUESTS_PER_WINDOW} requests "
                    f"per {RATE_WINDOW_SECONDS}s is spent"
                )
            self._sent.append(now)

    def pause(self, seconds: float, reason: str) -> None:
        """Refuse every request for ``seconds``; never shortens a pause already in force."""
        with self._lock:
            until = time.monotonic() + seconds
            if until > self._paused_until:
                self._paused_until, self._pause_reason = until, reason

    def record_success(self) -> None:
        """Reset the consecutive-failure count."""
        with self._lock:
            self._failures = 0

    def record_failure(self) -> None:
        """Count a request that failed every retry, pausing after too many in a row."""
        with self._lock:
            self._failures += 1
            if self._failures >= MAX_CONSECUTIVE_FAILURES:
                self._failures = 0
                self.pause(OUTAGE_PAUSE_SECONDS, f"Morpho API failed {MAX_CONSECUTIVE_FAILURES} requests in a row")

    @property
    def requests_in_window(self) -> int:
        """Number of requests counted in the current window."""
        return len(self._sent)


guard = RequestGuard()

_request_slots = threading.BoundedSemaphore(MAX_PARALLEL_REQUESTS)

# One session per thread, because a session must not be shared.
_thread = threading.local()


def _session() -> requests.Session:
    """Return this thread's session: opening a connection takes longer than a read."""
    if not hasattr(_thread, "session"):
        _thread.session = requests.Session()
    return _thread.session


def selector(chain: Chain, identifier: str) -> str:
    """Return the ``{chainId}:{address or marketId}`` resource selector."""
    return f"{chain.chain_id}:{identifier}"


def _retry_after(response: requests.Response) -> int:
    """Return the 429's ``Retry-After`` seconds, never below the documented minimum."""
    raw = response.headers.get("Retry-After") or ""
    return max(int(raw), DEFAULT_RETRY_AFTER_SECONDS) if raw.isdigit() else DEFAULT_RETRY_AFTER_SECONDS


def get_payload(path: str, context: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET one Read API resource and return its JSON object, which always has ``data``.

    Retries 5xx responses, network errors, and invalid JSON. Every attempt counts
    against the request budget.

    Args:
        path: Route path, starting with its version, e.g. ``/v0/blue/markets``.
        context: What is being read, for error messages.
        params: Query parameters.

    Raises:
        MorphoNotFoundError: On a 404.
        MorphoRateLimitError: On a 429, or when the guard refuses the request.
        MorphoApiError: On any other failure.
    """
    retries = Config.get_retry_count()
    error: Exception | None = None
    for attempt in range(retries + 1):
        if attempt:
            wait_time = Config.get_backoff_factor() * 2 ** (attempt - 1)
            logger.warning("Fetching %s failed (%s). Retrying in %.1fs...", context, error, wait_time)
            time.sleep(wait_time)
        # Held until a 429 has paused the guard, so a waiting thread sees the pause before it sends.
        with _request_slots:
            guard.acquire(context)
            try:
                # One attempt per call: request_with_retry would also retry a 429.
                response = request_with_retry(
                    "get", f"{API_URL}{path}", retries=0, log_errors=False, session=_session(), params=params
                )
                payload = response.json()
            except requests.HTTPError as exc:
                status = exc.response.status_code
                if status == 429:
                    retry_after = _retry_after(exc.response)
                    guard.pause(retry_after, f"Morpho API rate limit hit, retry after {retry_after}s")
                    raise MorphoRateLimitError(
                        f"Morpho API rate limit hit fetching {context}; no requests for {retry_after}s"
                    ) from exc
                if status < 500:
                    guard.record_success()  # The API is up; only this request is wrong.
                    error_type = MorphoNotFoundError if status == 404 else MorphoApiError
                    raise error_type(f"HTTP {status} fetching {context}: {exc.response.text[:200]}") from exc
                error = exc
            except requests.RequestException as exc:
                error = exc
            else:
                guard.record_success()
                if not isinstance(payload, dict) or payload.get("data") is None:
                    raise MorphoApiError(f"Morpho API returned no data fetching {context}")
                return payload

    guard.record_failure()
    raise MorphoApiError(f"Failed to fetch {context} after {retries + 1} attempts: {error}") from error


def get_object(path: str, context: str) -> dict[str, Any]:
    """GET a single resource and return its ``data`` object."""
    data = get_payload(path, context)["data"]
    if not isinstance(data, dict):
        raise MorphoApiError(f"Expected an object fetching {context}, got {type(data).__name__}")
    return data


def get_list(path: str, context: str) -> list[dict[str, Any]]:
    """GET an unpaginated list route and return its ``data`` rows."""
    return _rows(get_payload(path, context), context)


def iter_pages(path: str, context: str, params: dict[str, Any] | None = None) -> Iterator[list[dict[str, Any]]]:
    """Yield the rows of each page of a cursor-paginated route, lazily.

    A caller that stops iterating sends no further requests.

    Raises:
        MorphoApiError: If a page fails or its cursor is missing or does not advance,
            so a truncated list is never mistaken for a complete one.
    """
    cursor: str | None = None
    while True:
        query = {"limit": PAGE_SIZE, **(params or {}), **({"cursor": cursor} if cursor else {})}
        payload = get_payload(path, context, query)
        yield _rows(payload, context)
        next_cursor = require_key(payload, "cursor", context)
        if next_cursor is None:
            return
        if next_cursor == cursor:
            raise MorphoApiError(f"Morpho API repeated a page cursor fetching {context}")
        cursor = next_cursor


def _rows(payload: dict[str, Any], context: str) -> list[dict[str, Any]]:
    rows = payload["data"]
    if not isinstance(rows, list):
        raise MorphoApiError(f"Expected a list fetching {context}, got {type(rows).__name__}")
    return rows


def require_key(row: dict[str, Any], key: str, context: str) -> Any:
    """Return ``row[key]``, which may be null, or raise when the API omitted it."""
    if key not in row:
        raise MorphoApiError(f"Morpho API omitted {key} fetching {context}")
    return row[key]


def require_int(row: dict[str, Any], key: str, context: str) -> int:
    """Return ``row[key]`` as an integer, or raise when it is missing or null.

    An amount the API cannot provide must never count as zero.
    """
    value = require_key(row, key, context)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise MorphoApiError(f"Morpho API returned {key}={value!r} fetching {context}") from exc
