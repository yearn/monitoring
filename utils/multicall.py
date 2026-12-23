"""Read many contract views in one ``eth_call`` through Multicall3.

A JSON-RPC batch is one HTTP request, but providers bill every call inside it,
and it fails as a whole when one call reverts. ``aggregate3`` packs the calls into
one ``eth_call`` and decodes each result; ``try_aggregate`` returns the raw return
data and treats every revert as an answer.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from eth_abi import decode as decode_abi
from eth_typing import HexStr
from eth_utils.abi import get_abi_output_types
from web3 import Web3

from utils.web3_wrapper import Web3Client

# Same address on every chain Multicall3 is deployed to: https://www.multicall3.com/deployments
MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"
ABI_MULTICALL3 = [
    {
        "type": "function",
        "name": "aggregate3",
        "stateMutability": "payable",
        "inputs": [
            {
                "name": "calls",
                "type": "tuple[]",
                "components": [
                    {"name": "target", "type": "address"},
                    {"name": "allowFailure", "type": "bool"},
                    {"name": "callData", "type": "bytes"},
                ],
            }
        ],
        "outputs": [
            {
                "name": "returnData",
                "type": "tuple[]",
                "components": [{"name": "success", "type": "bool"}, {"name": "returnData", "type": "bytes"}],
            }
        ],
    },
    {
        "type": "function",
        "name": "getBlockNumber",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "blockNumber", "type": "uint256"}],
    },
    {
        "type": "function",
        "name": "getCurrentBlockTimestamp",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "timestamp", "type": "uint256"}],
    },
]


class MulticallError(RuntimeError):
    """A Multicall3 subcall that was not allowed to fail reverted, or returned malformed data."""


@dataclass(frozen=True)
class Call:
    """One view call to include in a multicall.

    Attributes:
        contract: web3 contract that holds the function's ABI and address.
        function: Function name, or full signature such as ``"paused(address)"`` for overloads.
        args: Positional arguments.
        allow_failure: When True, a revert returns None instead of raising.
        data: Raw calldata. When set, ``function`` is not encoded and is only a label.
        output_types: ABI types used to decode ``data``. A single type is unwrapped.
    """

    contract: Any
    function: str
    args: tuple[Any, ...] = field(default_factory=tuple)
    allow_failure: bool = False
    data: bytes | None = None
    output_types: tuple[str, ...] | None = None


def multicall3_contract(client: Any) -> Any:
    """Return the Multicall3 contract on the client's chain."""
    return client.eth.contract(address=MULTICALL3_ADDRESS, abi=ABI_MULTICALL3)


def block_number_call(client: Any) -> Call:
    """Return a call that reads the block number inside the same multicall.

    Put it first in a multicall at ``"latest"`` to learn which block was read
    without a separate ``eth_blockNumber`` request, then pin later calls to it.
    """
    return Call(multicall3_contract(client), "getBlockNumber")


def block_timestamp_call(client: Any) -> Call:
    """Return a call that reads the block timestamp inside the same multicall."""
    return Call(multicall3_contract(client), "getCurrentBlockTimestamp")


def _checksum_addresses(output_type: str, value: Any) -> Any:
    """Checksum decoded ``address`` and ``address[]`` values, as a normal web3 call does."""
    if output_type == "address":
        return Web3.to_checksum_address(value)
    if output_type == "address[]":
        return [Web3.to_checksum_address(item) for item in value]
    return value


def _calldata(call: Call) -> str:
    """Return the hex calldata for ``call``, using raw ``data`` when it is set."""
    if call.data is not None:
        return Web3.to_hex(call.data)
    return call.contract.encode_abi(call.function, args=call.args)


def _decode(call: Call, data: bytes) -> Any:
    """Decode a subcall's return data; a single output is returned unwrapped."""
    if call.output_types is not None:
        output_types = list(call.output_types)
        values = decode_abi(output_types, bytes(data))
    else:
        contract_function = (
            call.contract.get_function_by_signature(call.function)
            if "(" in call.function
            else call.contract.get_function_by_name(call.function)
        )
        output_types = get_abi_output_types(contract_function.abi)
        values = call.contract.w3.codec.decode(output_types, data)
    values = tuple(_checksum_addresses(t, v) for t, v in zip(output_types, values, strict=True))
    return values[0] if len(values) == 1 else values


def aggregate3(client: Any, calls: Sequence[Call], block_identifier: int | str) -> list[Any]:
    """Run ``calls`` in one Multicall3 ``eth_call`` and decode each result.

    Args:
        client: Web3 client for the chain.
        calls: Calls to run, in order.
        block_identifier: Block every call reads.

    Returns:
        One decoded value per call, in order. A single output is unwrapped; several
        come back as a tuple. A reverted call with ``allow_failure`` is None.

    Raises:
        MulticallError: A call without ``allow_failure`` reverted or returned undecodable data.
    """
    if not calls:
        return []
    encoded = [(call.contract.address, call.allow_failure, _calldata(call)) for call in calls]
    results = multicall3_contract(client).functions.aggregate3(encoded).call(block_identifier=block_identifier)
    if len(results) != len(calls):
        raise MulticallError(f"Expected {len(calls)} multicall results at block {block_identifier}, got {len(results)}")

    decoded: list[Any] = []
    for call, (success, data) in zip(calls, results):
        label = f"{call.function}{call.args} on {call.contract.address}"
        value = None
        if success:
            try:
                value = _decode(call, data)
            except Exception as exc:
                if not call.allow_failure:
                    raise MulticallError(f"Could not decode {label}: {exc}") from exc
        elif not call.allow_failure:
            raise MulticallError(f"Multicall subcall reverted: {label} at block {block_identifier}")
        decoded.append(value)
    return decoded


def try_aggregate(client: Web3Client, calls: list[tuple[str, HexStr]], block_number: int) -> list[bytes | None]:
    """Run view calls in one ``eth_call`` at one block, keeping reverts local.

    A JSON-RPC batch fails as a whole when one call reverts. Use this when a
    revert is an expected answer, such as probing for an optional function.

    Args:
        client: RPC client for a chain with Multicall3 deployed.
        calls: ``(target, calldata)`` pairs, with calldata from ``contract.encode_abi``.
        block_number: Block every call is read at.

    Returns:
        The raw return data per call, in order, or None where the call reverted.

    Raises:
        RuntimeError: Multicall3 returned a different number of results.
    """
    if not calls:
        return []
    multicall = client.get_contract(MULTICALL3_ADDRESS, ABI_MULTICALL3)
    results = multicall.functions.aggregate3([(target, True, data) for target, data in calls]).call(
        block_identifier=block_number
    )
    if len(results) != len(calls):
        raise RuntimeError(f"Expected {len(calls)} multicall results at block {block_number}, got {len(results)}")
    return [bytes(data) if success else None for success, data in results]
