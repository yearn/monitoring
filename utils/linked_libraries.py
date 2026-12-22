"""Find linked libraries whose address changed between two contracts.

solc writes the address of every linked library into the bytecode as a ``PUSH20``
operand, so the addresses come from there. Verified metadata only supplies the names:
it can hold addresses from an older deployment (yearn/monitoring#534), and projects
often configure libraries that a contract never uses.
"""

from dataclasses import dataclass
from time import monotonic

from requests import RequestException

from utils.chains import Chain
from utils.http_client import request_with_retry
from utils.logger import get_logger
from utils.verified_contract import VerifiedContract
from utils.web3_wrapper import ChainManager

logger = get_logger("utils.linked_libraries")

NOT_LINKED = "(not linked)"
UNIDENTIFIED = "(unidentified, may be a constant)"
LIBRARIES_NOT_COMPARED = "linked libraries: not compared, because the runtime bytecode was unavailable"

# Per provider, so an unresponsive RPC cannot hold up the alert.
_CODE_TIMEOUT_SECONDS = 5.0
_PUSH1, _PUSH20, _PUSH32, _SHL = 0x60, 0x73, 0x7F, 0x1B
# CBOR metadata, as written by current solc, solc before 0.6, and with the hash disabled.
_METADATA_PREFIXES = tuple(
    bytes.fromhex(prefix) for prefix in ("a264697066735822", "a165627a7a72305820", "a164736f6c6343")
)


@dataclass(frozen=True)
class Relink:
    """A linked library whose address changed; one side is NOT_LINKED when only the other has it."""

    name: str
    old_address: str
    new_address: str


def relinked_libraries(
    chain_id: int,
    old: tuple[str, VerifiedContract],
    new: tuple[str, VerifiedContract],
    *,
    deadline: float | None = None,
) -> list[Relink] | None:
    """Compare the library addresses in the runtime bytecode of two contracts.

    Args:
        chain_id: Chain on which both contracts are deployed.
        old: Current contract address and its verified record.
        new: Proposed contract address and its verified record.
        deadline: Monotonic deadline for reading the bytecode.

    Returns:
        The changed libraries, or None when the bytecode is unavailable. An address that
        neither the source nor the metadata explains is listed as UNIDENTIFIED.
    """
    names = {**_library_names(new[1]), **_library_names(old[1])}
    if not names:
        return []
    codes = _runtime_codes(chain_id, old[0], new[0], deadline)
    if codes is None:
        return None
    before, after = _external_addresses(codes[0], old[1]), _external_addresses(codes[1], new[1])
    removed, added = _by_name(before - after, names), _by_name(after - before, names)
    relinks: list[Relink] = []
    for name in sorted(removed.keys() | added.keys()):
        gone, came = removed.get(name, []), added.get(name, [])
        if name != UNIDENTIFIED and len(gone) == len(came) == 1:
            relinks.append(Relink(name, gone[0], came[0]))
            continue
        relinks.extend(Relink(name, address, NOT_LINKED) for address in gone)
        relinks.extend(Relink(name, NOT_LINKED, address) for address in came)
    return relinks


def _library_names(contract: VerifiedContract) -> dict[str, str]:
    """Lowercase address to library name, from standard-json ``settings.libraries``."""
    libraries = contract.settings.get("libraries")
    if not isinstance(libraries, dict):
        return {}
    return {
        address.lower(): str(name)
        for entries in libraries.values()
        if isinstance(entries, dict)
        for name, address in entries.items()
        if isinstance(address, str)
    }


def _by_name(addresses: set[str], names: dict[str, str]) -> dict[str, list[str]]:
    """Group addresses by library name."""
    out: dict[str, list[str]] = {}
    for address in sorted(addresses):
        out.setdefault(names.get(address, UNIDENTIFIED), []).append(address)
    return out


def _external_addresses(code: bytes, contract: VerifiedContract) -> set[str]:
    """Addresses pushed by the bytecode, except constants that the source spells out."""
    source = "\n".join(contract.sources.values()).lower()
    return {address for address in _pushed_addresses(code) if address not in source}


def _pushed_addresses(code: bytes) -> set[str]:
    """PUSH20 operands that could be addresses, up to the metadata that follows the code."""
    end = min((index for prefix in _METADATA_PREFIXES if (index := code.find(prefix)) >= 0), default=len(code))
    found: set[str] = set()
    index = 0
    while index < end:
        opcode = code[index]
        following = index + 1 + (opcode - _PUSH1 + 1 if _PUSH1 <= opcode <= _PUSH32 else 0)
        if opcode == _PUSH20:
            operand = code[index + 1 : following]
            is_mask = set(operand) <= {0x00, 0xFF}
            # Short strings are pushed and then shifted into place: PUSH1 <bits> SHL.
            shift = code[following : following + 3]
            is_shifted = len(shift) == 3 and shift[0] == _PUSH1 and shift[2] == _SHL
            if not is_mask and not is_shifted:
                found.add("0x" + operand.hex())
        index = following
    return found


def _runtime_codes(
    chain_id: int, old_address: str, new_address: str, deadline: float | None = None
) -> tuple[bytes, bytes] | None:
    """Runtime bytecode of both contracts, or None when either cannot be read.

    Each provider gets one short attempt. The shared client's retries and backoff can
    take minutes, longer than an alert waits for its source diff.
    """
    addresses = (old_address, new_address)
    payload = [
        {"jsonrpc": "2.0", "id": index, "method": "eth_getCode", "params": [address, "latest"]}
        for index, address in enumerate(addresses)
    ]
    try:
        urls = ChainManager.get_client(Chain.from_chain_id(chain_id)).provider_urls
    except ValueError as error:
        logger.info("No RPC provider to read bytecode on chain %s: %s", chain_id, error)
        return None
    for url in urls:
        remaining = _CODE_TIMEOUT_SECONDS if deadline is None else deadline - monotonic()
        if remaining < 1:
            break
        try:
            response = request_with_retry(
                "post", url, json=payload, timeout=min(_CODE_TIMEOUT_SECONDS, remaining), retries=0, log_errors=False
            )
            codes = {item["id"]: bytes.fromhex(item["result"].removeprefix("0x")) for item in response.json()}
            if codes[0] and codes[1]:
                return codes[0], codes[1]
        except (RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
            # Only the type: the message can contain the provider URL and its key.
            logger.info("Reading bytecode failed on chain %s: %s", chain_id, type(error).__name__)
    return None
