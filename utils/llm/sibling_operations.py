"""Summarise the other timelock operations scheduled in the same transaction.

A Safe transaction can schedule several timelock operations at once, and each
gets its own alert and its own AI summary. Explained alone, a revocation reads
like a loss of access: Cap's multisig scheduled three operations in one
transaction to move permissions to its timelock, and the operation that only
revoked the multisig's ``setStaleness`` was summarised as "potential disruption
to Oracle operations". Listing the sibling operations lets the model see the
coordinated change while still rating only its own operation.
"""

from dataclasses import dataclass

from eth_utils import to_checksum_address

from utils.calldata.decoder import DecodedCall, decode_calldata
from utils.logger import get_logger
from utils.source_context import get_contract_label

logger = get_logger("utils.llm.sibling_operations")

# Bounds so a transaction that schedules a huge batch can't flood the prompt.
MAX_SIBLING_OPERATIONS = 10
MAX_CALLS_PER_SIBLING = 10


@dataclass(frozen=True)
class SiblingOperation:
    """Another operation from the same transaction: its id and (target, calldata) calls."""

    operation_id: str
    calls: tuple[tuple[str, str], ...]


def _named(chain_id: int, address: str) -> str:
    """``0xFull (Label)`` or the bare checksummed address."""
    address = to_checksum_address(address)
    try:
        label = get_contract_label(chain_id, address)
    except Exception:  # noqa: BLE001 - labels are optional
        label = ""
    return f"{address} ({label})" if label else address


def _render_args(chain_id: int, call: DecodedCall) -> str:
    """Arguments with addresses labelled and ``bytes4`` selectors named."""
    parts: list[str] = []
    for type_str, value in call.params:
        if type_str == "address" and isinstance(value, str):
            parts.append(_named(chain_id, value))
        elif type_str == "bytes4" and isinstance(value, bytes):
            name = call.selector_name(value)
            parts.append(f"0x{value.hex()} = {name.signature}" if name else f"0x{value.hex()}")
        elif isinstance(value, bytes):
            hex_value = "0x" + value.hex()
            parts.append(hex_value if len(hex_value) <= 66 else hex_value[:66] + "…")
        else:
            parts.append(str(value))
    return ", ".join(parts)


def _render_call(chain_id: int, target: str, data: str) -> str:
    """One sibling call as ``fn(args) on target``."""
    decoded = decode_calldata(data, chain_id=chain_id, target=target) if len(data) >= 10 else None
    where = _named(chain_id, target)
    if decoded is None:
        return f"selector {data[:10] or '(none)'} on {where} (undecoded)"
    return f"{decoded.function_name}({_render_args(chain_id, decoded)}) on {where}"


def format_sibling_operations(chain_id: int, siblings: list[SiblingOperation]) -> str:
    """Execution-context text listing the other operations of the same transaction; "" when none."""
    if not siblings:
        return ""
    lines = [
        "The same transaction also scheduled these other operations on this timelock. They have their own "
        "alerts; they are listed only so this operation can be read as part of the whole change:"
    ]
    for sibling in siblings[:MAX_SIBLING_OPERATIONS]:
        lines.append(f"- Operation {sibling.operation_id}:")
        for target, data in sibling.calls[:MAX_CALLS_PER_SIBLING]:
            try:
                lines.append(f"  - {_render_call(chain_id, target, data)}")
            except Exception as error:  # noqa: BLE001 - context only
                logger.info("Sibling call rendering failed for %s: %s", target, error)
                lines.append(f"  - selector {data[:10]} on {target}")
        if len(sibling.calls) > MAX_CALLS_PER_SIBLING:
            lines.append(f"  - … {len(sibling.calls) - MAX_CALLS_PER_SIBLING} more calls")
    if len(siblings) > MAX_SIBLING_OPERATIONS:
        lines.append(f"- … {len(siblings) - MAX_SIBLING_OPERATIONS} more operations")
    return "\n".join(lines)
