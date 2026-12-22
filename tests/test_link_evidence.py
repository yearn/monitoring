"""Tests for telling linked, unused and stale library addresses apart in bytecode."""

import pytest

from utils.link_evidence import link_evidence
from utils.verified_contract import VerifiedContract

LIBRARY = "0xAbcdef0123456789abcdef0123456789abcdef01"
OTHER = "11223344556677889900aabbccddeeff00112233"
LINKED = b"\x73" + bytes.fromhex(LIBRARY[2:]) + b"\x63"


def _evidence(code: bytes, source: str = "contract Vault {}") -> bool | None:
    """Return the evidence for LIBRARY in a contract with the given bytecode and source."""
    contract = VerifiedContract("Vault", "v0.8.30", "Solidity", {"Vault.sol": source})
    return link_evidence(contract, [LIBRARY], code)[LIBRARY.lower()]


def test_push20_operand_is_a_link() -> None:
    """A library call pushes the address itself."""
    assert _evidence(b"\x60\x80" + LINKED) is True


@pytest.mark.parametrize("code", [b"\x7f" + bytes(12) + bytes.fromhex(LIBRARY[2:]), bytes.fromhex(LIBRARY[2:])])
def test_same_bytes_elsewhere_are_not_a_link(code: bytes) -> None:
    """Immutables are padded to 32 bytes, and data has no opcode in front."""
    assert _evidence(code) is False


def test_address_written_in_the_source_is_undecided() -> None:
    """A constant with the library's address compiles to the same operand as a link."""
    assert _evidence(LINKED, f"contract Vault {{ address constant A = {LIBRARY}; }}") is None


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (f"6080 73{OTHER} 63", None),  # may be the library's real address
        (f"73{OTHER} 30 14", False),  # a library comparing its own address
        (f"73{'ff' * 20} 16", False),  # address mask
        (f"73{OTHER} 6060 1b", False),  # shifted constant, such as a short string
        (f"6b73{OTHER[:22]} {OTHER[22:]}", False),  # 0x73 inside another operand
        (f"00 fe a264697066735822 73{OTHER}", False),  # metadata
    ],
)
def test_absent_library_is_unused_only_when_nothing_else_could_be_linked(code: str, expected: bool | None) -> None:
    """An unexplained address leaves an absent library undecided."""
    assert _evidence(bytes.fromhex(code)) is expected


def test_constants_from_the_source_explain_an_operand() -> None:
    """A hardcoded token address does not make unused libraries look stale."""
    assert _evidence(bytes.fromhex(f"73{OTHER}63"), f"address constant TOKEN = 0x{OTHER};") is False
