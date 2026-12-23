"""Multicall3 reads whose sub-calls may revert without failing the others."""

from eth_typing import HexStr

from utils.web3_wrapper import Web3Client

# Same address on every chain Multicall3 is deployed to.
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
    }
]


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
