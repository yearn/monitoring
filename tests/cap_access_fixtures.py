"""On-chain fixtures modelled on Cap's 2026-11-30 transaction.

It moved function permissions and LayerZero delegates from Cap's multisig to
its TimelockController in three operations. Shared by the selector-name,
selector-access, timelock-controller, LayerZero-delegate and sibling-operation tests.
"""

from collections.abc import Mapping
from unittest.mock import MagicMock

from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector, keccak

from utils.calldata.decoder import DecodedCall, SelectorName

ACCESS = "0x7731129a10d51e18cDE607C5C115F26503D2c683"
DELEGATION = "0xF3E3Eae671000612CE3Fd15e1019154C1a4d693F"
ORACLE = "0xcD7f45566bc0E7303fB92A93969BB4D3f6e662bb"
TIMELOCK = "0xD8236031d8279d82E615aF2BFab5FC0127A329ab"
MULTISIG = "0xb8FC49402dF3ee4f8587268FB89fda4d621a8793"
LOCKBOX = "0xA62571EbdFfAbC3051a2e5B9e1f57b23D830c8Fd"
ENDPOINT = "0x1a44076050125825900e736c501f859c50fE728c"

REGISTER_NETWORK = bytes.fromhex("184aa723")
SET_STALENESS = bytes.fromhex("f7322013")
PROPOSER_ROLE = keccak(text="PROPOSER_ROLE")
# The block number every mock chain reports.
PINNED_BLOCK = 24_000_000


def sel(signature: str) -> str:
    return "0x" + function_signature_to_4byte_selector(signature).hex()


def calldata(signature: str, types: list[str], args: list[object]) -> str:
    return sel(signature) + abi_encode(types, args).hex()


def mock_chain(
    responses: Mapping[tuple[str, str], bytes],
    code: Mapping[str, bytes],
    role_grants: Mapping[tuple[str, bytes], list[str]] | None = None,
    at_pinned_block: Mapping[tuple[str, str], bytes | None] | None = None,
) -> MagicMock:
    """Mock client answering exact (address, calldata) pairs; anything else reverts.

    ``role_grants`` maps (contract, role) to the accounts its ``RoleGranted(role, …)`` logs
    name. Without it, ``get_logs`` fails, as on an RPC that refuses the range.
    ``at_pinned_block`` overrides answers for calls made at a block (None: reverts there),
    to model state that changed after ``latest`` was read.
    """
    by_data = {(address.lower(), data.lower()): raw for (address, data), raw in responses.items()}
    grants = {(address.lower(), role): accounts for (address, role), accounts in (role_grants or {}).items()}

    pinned = {(address.lower(), data.lower()): raw for (address, data), raw in (at_pinned_block or {}).items()}

    def call(tx: dict, block: int | None = None) -> bytes:
        key = (tx["to"].lower(), tx["data"].lower())
        if block is not None and key in pinned:
            raw = pinned[key]
            if raw is None:
                raise ValueError("execution reverted")
            return raw
        if key not in by_data:
            raise ValueError("execution reverted")
        return by_data[key]

    def get_logs(params: dict) -> list[dict]:
        if role_grants is None:
            raise ValueError("log range too large")
        role = bytes.fromhex(params["topics"][1][2:])
        accounts = grants.get((params["address"].lower(), role), [])
        return [{"topics": [b"", role, b"\x00" * 12 + bytes.fromhex(a[2:])]} for a in accounts]

    client = MagicMock()
    client.eth.call.side_effect = call
    client.eth.get_code.side_effect = lambda address: code.get(address.lower(), b"")
    client.eth.get_logs.side_effect = get_logs
    client.eth.block_number = PINNED_BLOCK
    return client


def role_id(selector: bytes, contract: str) -> bytes:
    """Cap's role id: selector in the top 4 bytes, contract in the low 20."""
    return selector + b"\x00" * 8 + bytes.fromhex(contract[2:])


def safe(address: str, threshold: int, owners: int) -> dict[tuple[str, str], bytes]:
    return {
        (address, sel("getThreshold()")): abi_encode(["uint256"], [threshold]),
        (address, sel("getOwners()")): abi_encode(["address[]"], [[f"0x{i + 1:040x}" for i in range(owners)]]),
    }


def timelock(address: str, delay: int, proposer: str) -> dict[tuple[str, str], bytes]:
    """A stock (non-enumerable) TimelockController with one known proposer."""
    has_role = calldata("hasRole(bytes32,address)", ["bytes32", "address"], [PROPOSER_ROLE, proposer])
    return {
        (address, sel("getMinDelay()")): abi_encode(["uint256"], [delay]),
        (address, sel("PROPOSER_ROLE()")): PROPOSER_ROLE,
        (address, has_role): abi_encode(["bool"], [True]),
    }


def role_members(role: bytes, members: list[str]) -> dict[tuple[str, str], bytes]:
    data = calldata("getRoleMembers(bytes32)", ["bytes32"], [role])
    return {(ACCESS, data): abi_encode(["address[]"], [members])}


def role_getter(selector: bytes, contract: str) -> dict[tuple[str, str], bytes]:
    data = calldata("role(bytes4,address)", ["bytes4", "address"], [selector, contract])
    return {(ACCESS, data): role_id(selector, contract)}


def access_call(name: str, selector: bytes, contract: str, account: str, signature: str) -> DecodedCall:
    return DecodedCall(
        name,
        f"{name}(bytes4,address,address)",
        [("bytes4", selector), ("address", contract), ("address", account)],
        selector_names=(SelectorName("0x" + selector.hex(), signature, contract),),
    )


CODE: dict[str, bytes] = {
    a.lower(): b"\x60\x80" for a in (ACCESS, DELEGATION, ORACLE, TIMELOCK, MULTISIG, LOCKBOX, ENDPOINT)
}
