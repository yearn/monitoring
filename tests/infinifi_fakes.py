"""JSON-RPC batch fakes shared by the InfiniFi tests."""

from collections.abc import Mapping
from unittest.mock import MagicMock

from utils.multicall import MULTICALL3_ADDRESS


class FakeBatch:
    """Collect the values added to a batch and hand them back on execute."""

    def __init__(self) -> None:
        self.items: list[object] = []

    def __enter__(self) -> "FakeBatch":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def add(self, payload: object) -> None:
        """Record one call's mocked result."""
        self.items.append(payload)


def use_batches(client: MagicMock) -> None:
    """Make ``client`` return each batched call's mocked value, in order.

    Args:
        client: Mocked ``Web3Client``.
    """
    client.batch_requests.side_effect = FakeBatch
    client.execute_batch.side_effect = lambda batch: list(batch.items)


def _multicall(contracts: dict[str, MagicMock]) -> MagicMock:
    """Multicall3 whose sub-calls run against ``contracts``; a raising call is a failed result.

    Calldata is the ``(address, function name)`` pair the contract fakes encode.
    An address result is ABI-encoded; ``bytes`` are returned as the raw return data.
    """

    def aggregate3(calls: list[tuple[str, bool, tuple[str, str]]]) -> MagicMock:
        def run(block_identifier: int) -> list[tuple[bool, bytes]]:
            results: list[tuple[bool, bytes]] = []
            for target, _allow_failure, (_address, name) in calls:
                try:
                    value = getattr(contracts[target].functions, name)().call(block_identifier=block_identifier)
                    raw = value if isinstance(value, bytes) else bytes(12) + bytes.fromhex(str(value)[2:])
                    results.append((True, raw))
                except Exception:  # noqa: BLE001 - a revert is a failed sub-call
                    results.append((False, b""))
            return results

        bound = MagicMock()
        bound.call.side_effect = run
        return bound

    multicall = MagicMock()
    multicall.functions.aggregate3.side_effect = aggregate3
    return multicall


def contract_client(contracts: Mapping[str, Mapping[str, object]], multicall: bool = True) -> MagicMock:
    """Build a client whose contracts answer from a table.

    Args:
        contracts: Address to function name to result. An exception as the result
            is raised by the call, which fails the batch the call is part of.
        multicall: Deploy a Multicall3 fake. Without it, a multicall read fails.

    Returns:
        A mocked ``Web3Client`` with batching enabled. ``client.contracts`` maps
        each address to its contract mock, for call-count assertions.
    """
    built: dict[str, MagicMock] = {}
    for address, functions in contracts.items():
        contract = MagicMock()
        for name, result in functions.items():
            call = getattr(contract.functions, name).return_value.call
            if isinstance(result, Exception):
                call.side_effect = result
            else:
                call.return_value = result
        contract.address = address
        contract.encode_abi.side_effect = lambda name, _address=address: (_address, name)
        built[address] = contract
    if multicall:
        built[MULTICALL3_ADDRESS] = _multicall(built)
    client = MagicMock()
    client.get_contract.side_effect = lambda address, _abi: built[address]
    client.contracts = built
    use_batches(client)
    return client
