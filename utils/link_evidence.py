"""What runtime bytecode proves about the library addresses a record configures.

solc emits the address of every linked library as a ``PUSH20`` operand. Finding the
address that way is evidence of a link, unlike finding the same 20 bytes in an
immutable (padded to 32 bytes) or as a constant that the source spells out.

A missing address is weaker evidence: the library may be unused, or the record may
name the wrong address. The two differ in what else the bytecode pushes. If every
pushed address is accounted for, there is no room for a library linked elsewhere.
"""

from collections.abc import Iterable

from utils.verified_contract import VerifiedContract

_PUSH1, _PUSH20, _PUSH32 = 0x60, 0x73, 0x7F
_ADDRESS, _SHL = 0x30, 0x1B
# CBOR metadata, as written by current solc, solc before 0.6, and with the hash disabled.
# The contract's own code precedes it; what follows is data that decodes to noise.
_METADATA_PREFIXES = tuple(
    bytes.fromhex(prefix) for prefix in ("a264697066735822", "a165627a7a72305820", "a164736f6c6343")
)


def link_evidence(contract: VerifiedContract, addresses: Iterable[str], code: bytes) -> dict[str, bool | None]:
    """Say for each configured library address whether the bytecode is linked to it.

    Args:
        contract: Verified record the addresses come from.
        addresses: Every library address the record configures.
        code: The contract's runtime bytecode.

    Returns:
        The lowercase address mapped to True when it is linked, False when no library
        is linked in its place, and None when the bytecode does not settle it.
    """
    source = "\n".join(contract.sources.values()).lower()
    known = {address.lower() for address in addresses}
    unexplained = any(
        address not in known and address.removeprefix("0x") not in source for address in _pushed_addresses(code)
    )
    evidence: dict[str, bool | None] = {}
    for address in known:
        if not _pushes(code, address):
            evidence[address] = None if unexplained else False
        else:
            evidence[address] = None if address.removeprefix("0x") in source else True
    return evidence


def _pushes(code: bytes, address: str) -> bool:
    """Return whether the bytecode holds a PUSH20 of the address, embedded contracts included."""
    digits = address.removeprefix("0x")
    return len(digits) == 40 and bytes([_PUSH20]) + bytes.fromhex(digits) in code


def _pushed_addresses(code: bytes) -> set[str]:
    """PUSH20 operands of the contract's own code that could be addresses."""
    ends = [index for prefix in _METADATA_PREFIXES if (index := code.find(prefix)) >= 0]
    end = min(ends, default=len(code))
    found: set[str] = set()
    index = 0
    while index < end:
        opcode = code[index]
        following = index + 1 + (opcode - _PUSH1 + 1 if _PUSH1 <= opcode <= _PUSH32 else 0)
        if opcode == _PUSH20:
            operand = code[index + 1 : following]
            is_mask = set(operand) <= {0x00, 0xFF}
            # Short strings and other left-aligned constants are shifted into place.
            is_shifted = code[following : following + 1] == bytes([_PUSH1]) and code[following + 2 : following + 3] == (
                bytes([_SHL])
            )
            # A library starts by comparing its own address with ADDRESS.
            is_self = index == 0 and code[following : following + 1] == bytes([_ADDRESS])
            if not (is_mask or is_shifted or is_self):
                found.add("0x" + operand.hex())
        index = following
    return found
