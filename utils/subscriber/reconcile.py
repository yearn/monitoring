"""Bounded, paginated HTTP reconciliation with independent per-chain checkpoints.

Each cycle reads ``chain_metadata`` once, then for every monitored chain fetches
``(checkpoint - overlap, head]`` in chunks of at most ``max_block_span`` blocks,
each chunk paginated. Block numbers, not timestamps, bound the ranges: two events
in one block (or in different blocks with the same timestamp) can never be skipped
by a strict ``_gt`` cursor, and one chain's progress never gates another's.

The chains of a stream share their requests: a round asks for the next page of
every unfinished chain in one GraphQL query, one aliased field per chain. A cycle
with nothing to catch up on is therefore one range request per stream, whatever
the number of chains. Each field carries its chain's own range, so the pages,
checkpoints and results are those of per-chain requests. When Envio answers a
batch with an error, the round is retried chain by chain, so a chain whose query
is rejected does not hold back the others. When the request itself fails (no
answer, HTTP 429), every chain of the round fails and the next cycle retries:
more requests would not get through either.

The overlap re-reads recent blocks every cycle. That catches rows Envio indexed
late, rows a reorg replaced (same id, new fingerprint), and rows a reorg dropped
(missing from a fully fetched range). The checkpoint advances only past chunks
that were fetched completely.

Every stream reconciles against its own inbox and checkpoints. Streams in one
process pass a shared ``heads`` reader so ``chain_metadata`` is read once per
cycle, not once per stream.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from utils.logger import get_logger
from utils.subscriber.envio import (
    ChainHead,
    EnvioQueryError,
    EnvioResponseError,
    GraphQLPost,
    RangeRequest,
    fetch_chain_heads,
    fetch_range_page,
    fetch_range_pages,
)
from utils.subscriber.inbox import SOURCE_HTTP, EventInbox
from utils.subscriber.stream import EventStream

_logger = get_logger("subscriber.reconcile")

# Blocks re-read below the checkpoint on every cycle, about 15-20 minutes per
# chain: deeper than any reorg seen on these chains, and long enough to cover an
# indexer that commits a block's rows slightly after advancing its head.
REORG_OVERLAP_BLOCKS: dict[int, int] = {
    1: 64,
    137: 512,
    999: 1200,  # HyperEVM, ~1s blocks
    4663: 10_000,  # Robinhood Chain, ~0.1s blocks
    8453: 600,
    42161: 4800,
    747474: 1200,
}
DEFAULT_REORG_OVERLAP_BLOCKS = 1000

# Largest block range fetched in one chunk (roughly a week of blocks per chain).
# Timelock events are rare, so a chunk is normally one page; a backlog after a long
# outage drains in several bounded chunks instead of one unbounded scan.
MAX_BLOCK_SPAN: dict[int, int] = {
    1: 50_000,
    137: 300_000,
    999: 600_000,
    4663: 6_000_000,
    8453: 300_000,
    42161: 2_400_000,
    747474: 600_000,
}
DEFAULT_MAX_BLOCK_SPAN = 500_000


@dataclass(frozen=True)
class ReconcileConfig:
    """Paging and backlog bounds for one reconcile cycle."""

    page_size: int = 200
    max_pages: int = 50
    # Chunks per chain per cycle; the rest of a backlog waits for the next cycle so
    # the worker keeps heart-beating during a long catch-up.
    max_chunks_per_cycle: int = 20
    # On a chain's first reconcile (no checkpoint yet), backfill this many seconds
    # of history. 0 starts at the indexer's current head.
    start_lookback_seconds: int = 0
    overlap_blocks: dict[int, int] = field(default_factory=lambda: dict(REORG_OVERLAP_BLOCKS))
    max_block_span: dict[int, int] = field(default_factory=lambda: dict(MAX_BLOCK_SPAN))


@dataclass
class ChainReconcileResult:
    """What one chain's reconcile did."""

    chain_id: int
    from_block: int = 0
    to_block: int = 0
    head: int = 0
    lag_blocks: int = 0
    pages: int = 0
    rows: int = 0
    new: int = 0
    duplicate: int = 0
    changed: int = 0
    restored: int = 0
    removed: int = 0
    caught_up: bool = False
    initialized: bool = False
    error: str | None = None
    new_ids: list[str] = field(default_factory=list)


@dataclass
class ReconcileReport:
    """One reconcile cycle across every monitored chain."""

    started_at: float
    duration_ms: float = 0.0
    error: str | None = None
    chains: list[ChainReconcileResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when chain heads were read and no chain failed."""
        return self.error is None and all(c.error is None for c in self.chains)


def build_scope(contracts: Iterable[Any]) -> dict[int, set[str]]:
    """Map chain id to the lowercase addresses monitored on it (objects with ``address`` and ``chain_id``)."""
    scope: dict[int, set[str]] = {}
    for contract in contracts:
        scope.setdefault(int(contract.chain_id), set()).add(str(contract.address).lower())
    return scope


def in_scope(event: dict[str, Any], scope: dict[int, set[str]], stream: EventStream) -> bool:
    """True when the row's (chain, contract) pair is monitored.

    The same address is monitored on some chains only, so a query filtered by
    address and chain separately can return pairs outside the scope.
    """
    return str(event.get(stream.address_field, "")).lower() in scope.get(int(event.get("chainId", -1)), set())


@dataclass
class _ChainRun:
    """One chain's position in a reconcile cycle: the chunk being fetched and its pages so far."""

    addresses: frozenset[str]
    head: ChainHead
    result: ChainReconcileResult
    # The chunk being fetched is the block range (lower, upper].
    lower: int = 0
    upper: int = 0
    # First-run backfill: one range bounded by time, and nothing in it is marked missing.
    backfill_since: int | None = None
    chunks: int = 0
    pages: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False

    def request(self, page_size: int) -> RangeRequest:
        """Return the next page to fetch for this chain."""
        return RangeRequest(
            self.result.chain_id, self.addresses, self.lower, self.upper, self.pages * page_size, self.backfill_since
        )


def _start_chain(
    inbox: EventInbox,
    chain_id: int,
    addresses: set[str],
    head: ChainHead,
    config: ReconcileConfig,
    now: Callable[[], float],
) -> _ChainRun:
    """Work out one chain's first chunk from its checkpoint; a chain with nothing to fetch comes back done."""
    result = ChainReconcileResult(chain_id=chain_id, head=head.latest_processed_block, lag_blocks=head.lag_blocks)
    run = _ChainRun(frozenset(addresses), head, result)
    head_block = head.latest_processed_block
    checkpoint = inbox.get_checkpoint(chain_id)

    if checkpoint is None:
        result.initialized = True
        result.from_block = result.to_block = head_block
        if config.start_lookback_seconds > 0:
            run.lower, run.upper = -1, head_block
            run.backfill_since = int(now()) - config.start_lookback_seconds
            return run
        inbox.set_checkpoint(chain_id, head_block, head_block, now())
        result.caught_up = True
        run.done = True
        return run

    if head_block < checkpoint.block_number:
        # Indexer rewound (resync) or reports a stale head; nothing new is final yet.
        _logger.warning("chain %s head %s is behind checkpoint %s", chain_id, head_block, checkpoint.block_number)
        inbox.set_checkpoint(chain_id, checkpoint.block_number, head_block, now())
        result.from_block = result.to_block = checkpoint.block_number
        run.done = True
        return run

    overlap = config.overlap_blocks.get(chain_id, DEFAULT_REORG_OVERLAP_BLOCKS)
    span = config.max_block_span.get(chain_id, DEFAULT_MAX_BLOCK_SPAN)
    run.lower = result.from_block = max(-1, checkpoint.block_number - overlap)
    run.upper = min(head_block, checkpoint.block_number + span)
    # A zero chunk budget fetches nothing and leaves the checkpoint where it is.
    run.done = config.max_chunks_per_cycle <= 0
    return run


def _take_page(
    run: _ChainRun, page: list[dict[str, Any]], inbox: EventInbox, config: ReconcileConfig, now: Callable[[], float]
) -> None:
    """Add one fetched page to the chain's chunk; a short page completes the chunk and commits it.

    Raises:
        EnvioQueryError: The chunk needs more than ``max_pages`` pages. Chunks
            completed before it stay committed.
    """
    result = run.result
    chain_id = result.chain_id
    head_block = run.head.latest_processed_block
    run.rows.extend(page)
    run.pages += 1
    if len(page) >= config.page_size:
        if run.pages >= config.max_pages:
            raise EnvioQueryError(
                f"chain {chain_id} range ({run.lower}, {run.upper}] exceeds {config.max_pages} pages of "
                f"{config.page_size}; lower --max-block-span"
            )
        return

    observed_at = now()
    seen = _fold(inbox, run.rows, result, run.pages, observed_at)
    if run.backfill_since is not None:
        inbox.set_checkpoint(chain_id, head_block, head_block, observed_at)
        result.caught_up = True
        run.done = True
        return

    removed = inbox.mark_missing(chain_id, run.lower + 1, run.upper, seen, SOURCE_HTTP, observed_at)
    if removed:
        _logger.warning("chain %s: %s events no longer indexed (reorg?): %s", chain_id, len(removed), removed)
    result.removed += len(removed)
    inbox.set_checkpoint(chain_id, run.upper, head_block, observed_at)
    result.to_block = run.upper
    run.chunks += 1
    run.rows = []
    run.pages = 0
    if run.upper >= head_block:
        result.caught_up = True
        run.done = True
    elif run.chunks >= config.max_chunks_per_cycle:
        run.done = True
    else:
        span = config.max_block_span.get(chain_id, DEFAULT_MAX_BLOCK_SPAN)
        run.lower = run.upper
        run.upper = min(head_block, run.upper + span)


def _fetch_round(
    post: GraphQLPost, stream: EventStream, requests: list[RangeRequest], page_size: int
) -> dict[int, list[dict[str, Any]] | EnvioQueryError]:
    """Fetch one page per chain in a single request and return each chain's page or its error.

    A batch Envio answers with an error is retried chain by chain, so only the
    chain whose query is rejected fails. A request that got no answer fails
    every chain without further requests.
    """
    try:
        return dict(fetch_range_pages(post, stream, requests, page_size))
    except EnvioResponseError as exc:
        if len(requests) == 1:
            return {requests[0].chain_id: exc}
        _logger.warning("%s batched range query was rejected (%s); retrying each chain alone", stream.name, exc)
    except EnvioQueryError as exc:
        return {request.chain_id: exc for request in requests}

    outcome: dict[int, list[dict[str, Any]] | EnvioQueryError] = {}
    for request in requests:
        try:
            outcome[request.chain_id] = fetch_range_page(post, stream, request, page_size)
        except EnvioQueryError as exc:
            outcome[request.chain_id] = exc
    return outcome


def _drain(
    post: GraphQLPost, inbox: EventInbox, runs: list[_ChainRun], config: ReconcileConfig, now: Callable[[], float]
) -> None:
    """Fetch round after round until every chain is caught up, out of chunk budget, or failed.

    A chain that fails keeps what its completed chunks committed and reported.
    """
    while active := [run for run in runs if not run.done]:
        outcome = _fetch_round(post, inbox.stream, [run.request(config.page_size) for run in active], config.page_size)
        for run in active:
            page = outcome[run.result.chain_id]
            try:
                if isinstance(page, EnvioQueryError):
                    raise page
                _take_page(run, page, inbox, config, now)
            except EnvioQueryError as exc:
                run.result.error = str(exc)
                run.done = True


def _fold(
    inbox: EventInbox, rows: list[dict[str, Any]], result: ChainReconcileResult, pages: int, at: float
) -> set[str]:
    """Observe fetched rows and add their counts to ``result``; return the ids seen."""
    observed = inbox.observe(rows, SOURCE_HTTP, at)
    result.pages += pages
    result.rows += len(rows)
    result.new += observed.new
    result.duplicate += observed.duplicate
    result.changed += observed.changed
    result.restored += observed.restored
    result.new_ids.extend(observed.new_ids)
    return {str(row["id"]) for row in rows}


def reconcile_all(
    post: GraphQLPost,
    inbox: EventInbox,
    scope: dict[int, set[str]],
    config: ReconcileConfig,
    now: Callable[[], float] = time.time,
    heads: Callable[[], dict[int, ChainHead]] | None = None,
) -> ReconcileReport:
    """Run one reconcile cycle over every monitored chain of ``inbox``'s stream and log its timing.

    The chains share their range requests (see the module docstring). A failure
    on one chain is recorded and the others still run, so each chain's checkpoint
    advances on its own.

    Args:
        heads: Chain-head reader shared with other streams (``SharedChainHeads``);
            defaults to reading ``chain_metadata`` for this cycle alone.
    """
    report = ReconcileReport(started_at=now())
    clock = time.perf_counter()
    try:
        chain_heads = heads() if heads is not None else fetch_chain_heads(post)
    except EnvioQueryError as exc:
        report.error = str(exc)
        chain_heads = {}

    if report.error is None:
        runs: list[_ChainRun] = []
        for chain_id in sorted(scope):
            head = chain_heads.get(chain_id)
            if head is None:
                report.chains.append(ChainReconcileResult(chain_id=chain_id, error="no chain_metadata row"))
                continue
            run = _start_chain(inbox, chain_id, scope[chain_id], head, config, now)
            runs.append(run)
            report.chains.append(run.result)
        _drain(post, inbox, runs, config, now)

    report.duration_ms = (time.perf_counter() - clock) * 1000
    inbox.log(
        "reconcile",
        now(),
        report.duration_ms,
        error=report.error,
        chains=[
            {
                "chain_id": c.chain_id,
                "from": c.from_block,
                "to": c.to_block,
                "head": c.head,
                "lag_blocks": c.lag_blocks,
                "pages": c.pages,
                "rows": c.rows,
                "new": c.new,
                "changed": c.changed,
                "restored": c.restored,
                "removed": c.removed,
                "caught_up": c.caught_up,
                "error": c.error,
            }
            for c in report.chains
        ],
    )
    return report
