"""Parallel reads for the scheduled jobs.

Nearly all of a run is spent waiting for the network, so independent reads run at the
same time: ``load_chains`` starts every chain, and each chain sends its Morpho API reads
through the one pool behind ``read_parallel``. Checks and alerts stay on the main thread.
"""

from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait

from protocols.morpho._shared import FailureLog
from utils.chains import Chain

# More connections do not help: opening them then takes longer than the reads.
MAX_PARALLEL_READS = 8

# Lives as long as the process, so each thread's API connection stays open between batches.
_api_pool = ThreadPoolExecutor(MAX_PARALLEL_READS, thread_name_prefix="morpho-api")


def read_parallel[T, R](read: Callable[[T], R], items: Iterable[T]) -> list[Future[R]]:
    """Call ``read`` for every item, up to ``MAX_PARALLEL_READS`` at a time, and wait for all.

    ``read`` must not call ``read_parallel`` itself: waiting inside the pool for a free
    thread of the same pool can block forever.

    Returns:
        One finished future per item, in the order of ``items``. ``result()`` returns what
        ``read`` returned or raises what it raised, so the caller can handle each on its own.
    """
    futures = [_api_pool.submit(read, item) for item in items]
    wait(futures)
    return futures


def load_chains[R](
    load: Callable[[Chain, FailureLog], R], chains: Iterable[Chain], failures: FailureLog
) -> Iterator[tuple[Chain, R]]:
    """Start loading every chain at once, each on its own thread, and return the results in order.

    A chain is yielded as soon as it and the ones before it are loaded, so a slow chain
    does not hold back the alerts of earlier ones.

    Args:
        load: Loads one chain, recording what it cannot read on the log it is given.
        chains: Chains to load, in the order to return them.
        failures: Receives each chain's failures when the chain is reached. A chain whose
            ``load`` raises is recorded and left out.
    """
    logs = {chain: FailureLog() for chain in chains}
    pool = ThreadPoolExecutor(max(len(logs), 1), thread_name_prefix="morpho-chain")
    loads = {chain: pool.submit(load, chain, log) for chain, log in logs.items()}
    pool.shutdown(wait=False)  # the threads end once their chain is loaded

    def in_order() -> Iterator[tuple[Chain, R]]:
        for chain, loading in loads.items():
            result: list[R] = []
            with failures.guard(chain.name):
                result.append(loading.result())
            failures.failures.extend(logs[chain].failures)
            for loaded in result:
                yield chain, loaded

    return in_order()
