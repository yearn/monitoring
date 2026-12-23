"""Envio GraphQL queries for the event subscriber: chain heads, ranges, and the live subscription."""

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests
from eth_utils import to_checksum_address

from utils.http_client import describe_request_error, envio_auth_headers, request_with_retry
from utils.subscriber.stream import EventStream

CHAIN_METADATA_QUERY = "{ chain_metadata { chain_id latest_processed_block block_height } }"


class EnvioQueryError(Exception):
    """The Envio endpoint was unreachable or answered with GraphQL errors."""


class EnvioResponseError(EnvioQueryError):
    """Envio answered, but with GraphQL errors or without the expected rows.

    Unlike a failed request, this can be specific to one root field of a batched
    query, so a caller may retry the fields one by one.
    """


@dataclass(frozen=True)
class ChainHead:
    """Indexer progress for one chain, as reported by ``chain_metadata``."""

    chain_id: int
    latest_processed_block: int
    block_height: int

    @property
    def lag_blocks(self) -> int:
        """Blocks between the chain head Envio knows about and what it has processed."""
        return max(0, self.block_height - self.latest_processed_block)


# (query, variables) -> response payload. Injected so tests can stand in for Envio.
GraphQLPost = Callable[[str, dict[str, Any]], dict[str, Any]]

# 4xx statuses that reject the request whatever it asked for (credentials, throttling).
# Their body is never read as an answer to the query.
_REQUEST_REJECTED_STATUSES = frozenset({401, 403, 429})


def graphql_error_answer(exc: BaseException | None) -> dict[str, Any] | None:
    """Return the GraphQL error body of a 4xx response, or None when the request itself failed.

    Some GraphQL servers report a rejected query with HTTP 400 and the usual
    ``errors`` body. That is an answer to the query, not a failed request, so
    callers get it as a payload and ``entity_rows`` raises ``EnvioResponseError``.
    """
    response = getattr(exc, "response", None)
    if not isinstance(exc, requests.HTTPError) or response is None:
        return None
    if not 400 <= response.status_code < 500 or response.status_code in _REQUEST_REJECTED_STATUSES:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) and payload.get("errors") else None


def http_poster(
    url: str,
    timeout: int = 30,
    retries: int | None = None,
    backoff_factor: float | None = None,
    max_retry_after: float | None = None,
) -> GraphQLPost:
    """Return a GraphQL POST function bound to ``url`` with retries on transient errors.

    Requests go through one persistent ``requests.Session`` per calling thread, so
    every stream's reconcile cycle reuses pooled TCP/TLS connections without
    sharing a session across threads.

    Args:
        url: The Envio GraphQL endpoint.
        timeout: Per-attempt timeout in seconds.
        retries: Retry attempts. Defaults to the shared HTTP budget. Scheduled
            monitors pass ``envio_retry_options()`` to outlast Envio rate limiting;
            the subscriber keeps the short default so a throttled reconcile cycle
            ends well inside its watchdog deadline and the next cycle retries.
        backoff_factor: Multiplier for exponential backoff. Defaults as ``retries``.
        max_retry_after: Longest ``Retry-After`` wait honored, in seconds. Defaults
            to the shared limit; live delivery loops pass ``envio_live_retry_options()``.
    """
    local = threading.local()

    def post(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        session = getattr(local, "session", None)
        if session is None:
            session = local.session = requests.Session()
        try:
            response = request_with_retry(
                "post",
                url,
                timeout=timeout,
                log_errors=False,
                session=session,
                headers=envio_auth_headers(),
                json={"query": query, "variables": variables},
                retries=retries,
                backoff_factor=backoff_factor,
                max_retry_after=max_retry_after,
            )
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            # The description leaves the endpoint URL out of the alerts built from it.
            raise EnvioQueryError(f"GraphQL request failed: {describe_request_error(exc)}") from exc

    return _answering_graphql_errors(post)


def _answering_graphql_errors(post: GraphQLPost) -> GraphQLPost:
    """Wrap ``post`` so a 4xx answer that carries GraphQL errors comes back as a payload."""

    def answering(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        try:
            return post(query, variables)
        except EnvioQueryError as exc:
            answer = graphql_error_answer(exc.__cause__)
            if answer is None:
                raise
            return answer

    return answering


def entity_rows(payload: Any, field: str) -> list[dict[str, Any]]:
    """Return ``payload["data"][field]``, failing closed on anything but a list of rows.

    Reconciliation treats a returned page as the complete content of its block
    range: rows missing from it are marked removed and the checkpoint moves past
    it. So only an explicit list (``[]`` included) may count as a page. A missing
    or null ``data``, a missing or null ``field``, or a non-object row is a broken
    response, not an empty range, and raises before anything is changed.

    Raises:
        EnvioResponseError: GraphQL ``errors``, or a response without the expected list.
    """
    if not isinstance(payload, dict):
        raise EnvioResponseError(f"GraphQL response is not an object: {str(payload)[:200]}")
    if payload.get("errors"):
        raise EnvioResponseError(f"GraphQL errors: {json.dumps(payload['errors'])[:500]}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise EnvioResponseError(f"GraphQL response has no data object: {json.dumps(payload)[:200]}")
    rows = data.get(field)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise EnvioResponseError(f"GraphQL response has no {field} list: {json.dumps(data)[:200]}")
    return rows


def address_variants(addresses: set[str]) -> list[str]:
    """Return lowercase and checksummed forms; some Envio deployments store either."""
    return sorted({form for a in addresses for form in (a.lower(), to_checksum_address(a))})


def fetch_chain_heads(post: GraphQLPost) -> dict[int, ChainHead]:
    """Fetch ``chain_metadata`` and key it by chain id."""
    rows = entity_rows(post(CHAIN_METADATA_QUERY, {}), "chain_metadata")
    heads: dict[int, ChainHead] = {}
    for row in rows:
        if row.get("latest_processed_block") is None:
            continue
        chain_id = int(row["chain_id"])
        heads[chain_id] = ChainHead(
            chain_id=chain_id,
            latest_processed_block=int(row["latest_processed_block"]),
            block_height=int(row.get("block_height") or row["latest_processed_block"]),
        )
    return heads


class SharedChainHeads:
    """``fetch_chain_heads`` shared by every stream's reconcile cycle.

    Streams reconcile on the same cadence, so a read younger than ``max_age``
    seconds is reused instead of querying ``chain_metadata`` once per stream. A
    slightly old head only means a cycle stops a few blocks short; the next one
    catches up.
    """

    def __init__(self, post: GraphQLPost, max_age: float = 10.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.post = post
        self.max_age = max_age
        self.clock = clock
        self._lock = threading.Lock()
        self._heads: dict[int, ChainHead] | None = None
        self._fetched_at = 0.0

    def __call__(self) -> dict[int, ChainHead]:
        """Return chain heads, fetching them when the cached read is too old.

        Raises:
            EnvioQueryError: The fetch failed; the next call retries.
        """
        with self._lock:
            if self._heads is None or self.clock() - self._fetched_at > self.max_age:
                self._heads = fetch_chain_heads(self.post)
                self._fetched_at = self.clock()
            return self._heads


@dataclass(frozen=True)
class RangeRequest:
    """One page of one chain's events in the block range ``(from_block, to_block]``."""

    chain_id: int
    addresses: frozenset[str]
    from_block: int
    to_block: int
    offset: int = 0
    since_ts: int | None = None


def _range_field(stream: EventStream, request: RangeRequest, limit: int, variable: str, alias: str = "") -> str:
    """Build one root field selecting a page of ``request``'s range.

    Numbers are inlined rather than passed as ``Int!`` variables: Hasura rejects an
    ``Int`` variable for a ``numeric``/``bigint`` column, and these are ints we
    generate. The order (block, logIndex, id) is total within a chain and the range
    never exceeds the indexer's processed head, so offset pagination is stable.
    """
    since = f", blockTimestamp: {{ _gte: {int(request.since_ts)} }}" if request.since_ts is not None else ""
    name = f"{alias}: {stream.entity}" if alias else stream.entity
    return f"""
      {name}(
        where: {{
          chainId: {{ _eq: {int(request.chain_id)} }}
          {stream.address_field}: {{ _in: ${variable} }}
          blockNumber: {{ _gt: {int(request.from_block)}, _lte: {int(request.to_block)} }}{since}
        }}
        order_by: [{{ blockNumber: asc }}, {{ logIndex: asc }}, {{ id: asc }}]
        limit: {int(limit)}
        offset: {int(request.offset)}
      ) {{{stream.fields}      }}"""


def range_query(
    stream: EventStream, chain_id: int, from_block: int, to_block: int, limit: int, offset: int, since_ts: int | None
) -> str:
    """Build a page query for one chain's events in the block range ``(from_block, to_block]``."""
    request = RangeRequest(chain_id, frozenset(), from_block, to_block, offset, since_ts)
    return f"""
    query {stream.entity}Range($addresses: [String!]!) {{{_range_field(stream, request, limit, "addresses")}
    }}
    """


def range_alias(chain_id: int) -> str:
    """Return the root-field alias of ``chain_id`` in a batched range query."""
    return f"chain_{int(chain_id)}"


def batch_range_query(stream: EventStream, requests: list[RangeRequest], limit: int) -> str:
    """Build one query holding a page of every request, one aliased root field per chain.

    Each chain keeps its own block range, offset and address list, so the result
    of a field is the same page ``range_query`` returns for that chain alone.

    Raises:
        ValueError: ``requests`` is empty or names a chain twice.
    """
    chain_ids = [request.chain_id for request in requests]
    if not chain_ids or len(set(chain_ids)) != len(chain_ids):
        raise ValueError(f"a batched range query needs one request per chain, got {chain_ids}")
    variables = ", ".join(f"$addresses_{int(c)}: [String!]!" for c in chain_ids)
    fields = "".join(
        _range_field(stream, r, limit, f"addresses_{int(r.chain_id)}", range_alias(r.chain_id)) for r in requests
    )
    return f"""
    query {stream.entity}Ranges({variables}) {{{fields}
    }}
    """


def fetch_range_pages(
    post: GraphQLPost, stream: EventStream, requests: list[RangeRequest], page_size: int
) -> dict[int, list[dict[str, Any]]]:
    """Fetch one page per request in a single GraphQL request.

    Returns:
        Chain id to that chain's page, in (block, logIndex) order.

    Raises:
        EnvioResponseError: Envio answered without a list for some chain. No page
            of the batch may be used then.
        EnvioQueryError: The request failed.
    """
    variables = {f"addresses_{int(r.chain_id)}": address_variants(set(r.addresses)) for r in requests}
    payload = post(batch_range_query(stream, requests, page_size), variables)
    return {r.chain_id: entity_rows(payload, range_alias(r.chain_id)) for r in requests}


def fetch_range(
    post: GraphQLPost,
    stream: EventStream,
    chain_id: int,
    addresses: set[str],
    from_block: int,
    to_block: int,
    page_size: int,
    max_pages: int,
    since_ts: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch every event in ``(from_block, to_block]`` for one chain, page by page.

    Returns:
        The rows in (block, logIndex) order and the number of pages fetched.

    Raises:
        EnvioQueryError: A page failed, or the range needs more than ``max_pages``
            pages. The caller must then not advance its checkpoint for this range.
    """
    variables = {"addresses": address_variants(addresses)}
    rows: list[dict[str, Any]] = []
    for page in range(max_pages):
        query = range_query(stream, chain_id, from_block, to_block, page_size, page * page_size, since_ts)
        batch = entity_rows(post(query, variables), stream.entity)
        rows.extend(batch)
        if len(batch) < page_size:
            return rows, page + 1
    raise EnvioQueryError(
        f"chain {chain_id} range ({from_block}, {to_block}] exceeds {max_pages} pages of {page_size}; "
        "lower --max-block-span"
    )


def fetch_range_page(
    post: GraphQLPost, stream: EventStream, request: RangeRequest, page_size: int
) -> list[dict[str, Any]]:
    """Fetch the page of one request on its own, with the same result as its field in a batch.

    Raises:
        EnvioQueryError: The request failed or the response holds no list.
    """
    query = range_query(
        stream, request.chain_id, request.from_block, request.to_block, page_size, request.offset, request.since_ts
    )
    return entity_rows(post(query, {"addresses": address_variants(set(request.addresses))}), stream.entity)


def live_subscription(stream: EventStream, limit: int, chain_ids: list[int]) -> str:
    """Live query over the newest monitored events across chains.

    Hasura re-sends the full snapshot whenever the result changes, so every message
    repeats rows already seen; the inbox deduplicates them. Anything that falls out
    of the window between snapshots is recovered by HTTP reconciliation. Chain ids
    are inlined for the same reason as in ``range_query``.
    """
    chains = ", ".join(str(int(c)) for c in sorted(chain_ids))
    return f"""
    subscription {stream.entity}Live($addresses: [String!]!) {{
      {stream.entity}(
        where: {{ {stream.address_field}: {{ _in: $addresses }}, chainId: {{ _in: [{chains}] }} }}
        order_by: [{{ blockTimestamp: desc }}, {{ blockNumber: desc }}, {{ logIndex: desc }}]
        limit: {int(limit)}
      ) {{{stream.fields}      }}
    }}
    """
