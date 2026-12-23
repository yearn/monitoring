"""Render the full transaction report published to Wavey Gist.

The Telegram alert only carries the short AI summary; the linked gist is the
full artifact a reviewer opens. It pairs the LLM's analysis with a
deterministic, code-built **call flow** and **reference table** — the exact
function each call hits, its arguments, and every address rendered as a
block-explorer hyperlink.

The call flow is built here rather than asked of the LLM on purpose: it is
ground truth straight from the decoded calldata, so it can't be hallucinated,
mis-ordered, or summarized away.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape

from eth_utils import to_checksum_address

from utils.calldata.decoder import (
    MAX_BYTES_RECURSION_DEPTH,
    DecodedCall,
    ScriptCall,
    decode_calldata,
    split_top_level_types,
    try_decode_inner_calldata,
)
from utils.calldata.role_names import normalize_role_hash
from utils.calldata.wrappers import InnerCall, unwrap_call_values
from utils.chains import EXPLORER_URLS, Chain
from utils.llm.durations import duration_length, is_duration_param
from utils.logger import get_logger
from utils.related_tokens import RelatedToken

logger = get_logger("utils.llm.report")

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# Heading for the other operations a transaction scheduled, in both the prompt
# and the report. Not "Execution Context": that names how this operation runs
# (e.g. Safe DELEGATECALL), and read above the analysis it passed the siblings'
# calls off as this operation's own.
SIBLING_OPERATIONS_HEADING = "Other Operations in This Transaction"

# The report already opens the section with "## Analysis", so a detail that
# starts with its own "Detailed Analysis" heading would double up.
_REDUNDANT_ANALYSIS_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?\**\s*(?:detailed|full|in-depth)?\s*analysis\s*\**\s*:?\s*\n+",
    re.IGNORECASE,
)
# A space or parenthesis ends a markdown link destination early. Drop those
# URLs rather than publish a broken header line.
_MARKDOWN_URL_RE = re.compile(r"https://[^\s()<>]+")


# Standard ERC20 movement functions: signature -> (label, recipient_param_index,
# amount_param_index, is_flow). Shared with the explainer so report amount hints
# and Token Flows classify the same parameters. `is_flow` marks calls that
# actually move a balance (summed into the per-token total); approve only sets
# an allowance, so it's listed but not summed.
TOKEN_MOVE_SIGS: dict[str, tuple[str, int | None, int, bool]] = {
    "transfer(address,uint256)": ("transfer", 0, 1, True),
    "transferFrom(address,address,uint256)": ("transferFrom", 1, 2, True),
    "mint(address,uint256)": ("mint", 0, 1, True),
    "burn(address,uint256)": ("burn", 0, 1, True),
    "approve(address,uint256)": ("approve", 0, 1, False),
}

# ABI names that are never token amounts, even when a related token is known.
_NON_AMOUNT_PARAM_NAMES = frozenset(
    {
        "deadline",
        "timestamp",
        "time",
        "expiry",
        "expiration",
        "epoch",
        "id",
        "marketid",
        "index",
        "nonce",
        "rate",
        "fee",
        "bps",
        "duration",
        "delay",
        "slippage",
        "ltv",
        "shares",
        "share",
    }
)

# Names that can support amount classification only when the target itself is
# the token (related-token getter ``self``). They never pick a token on their own.
_AMOUNT_PARAM_NAMES = frozenset({"amount", "amounts", "assets", "value"})


def token_amount_index(signature: str) -> int | None:
    """Amount-parameter index for a known ERC20 movement signature, else None."""
    spec = TOKEN_MOVE_SIGS.get(signature)
    return spec[2] if spec else None


def is_token_amount_param(
    signature: str,
    param_index: int,
    param_name: str | None,
    token: RelatedToken | None = None,
) -> bool:
    """True when existing evidence says this parameter is a token amount.

    Prefer the exact ERC20 movement signature → amount-index mapping. ABI names
    can exclude (timestamp, marketId, shares) or, when the target *is* the token,
    support ``amount``/``assets``. Names alone never choose a token or scale, and
    share quantities must not inherit an underlying asset's decimals.
    """
    if param_name:
        normalized = param_name.lstrip("_").lower()
        if normalized in _NON_AMOUNT_PARAM_NAMES:
            return False
    amount_index = token_amount_index(signature)
    if amount_index is not None and param_index == amount_index:
        # Movement sigs describe the target's own token. A related ``asset()``
        # token must not scale share/vault amounts.
        return token is None or token.getter == "self"
    if not param_name:
        return False
    normalized = param_name.lstrip("_").lower()
    if token is None or token.getter != "self":
        return False
    return normalized in _AMOUNT_PARAM_NAMES


def is_vault_assets_param(param_name: str | None, asset_token: RelatedToken | None) -> bool:
    """True for an ERC-4626 ``assets`` argument on a target whose ``asset()`` is known.

    ERC-4626 names underlying-token quantities ``assets`` and share quantities
    ``shares``, so the name ties the value to ``asset()``. Only that exact name
    qualifies: ``amount`` or ``value`` on a vault may mean either unit.
    """
    if asset_token is None or asset_token.getter != "asset" or not param_name:
        return False
    return param_name.lstrip("_").lower() == "assets"


@dataclass(frozen=True)
class CallEntry:
    """One call in the transaction, with the context needed to render it.

    ``call`` is None when the payload could not be decoded. Those entries still
    belong in the call flow: dropping them hides an action and renumbers later
    calls. ``original_index`` is the 1-based input order and must be preserved
    even when neighbors fail to decode.
    """

    target: str
    call: DecodedCall | None = None
    value: int = 0
    param_names: list[str] | None = None
    # Role hash → role name for this call's bytes32 role arguments, so the call
    # flow shows `GOVERNOR` next to the digest instead of the digest alone.
    role_names: dict[str, str] = field(default_factory=dict)
    # The single ERC20 this call's target is denominated in, when exactly one
    # resolved. Applied only to parameters that ``is_token_amount_param`` accepts.
    amount_token: RelatedToken | None = None
    # The token the target's ``asset()`` returns, for ERC-4626 ``assets``
    # arguments (see ``is_vault_assets_param``). Set even when other tokens resolve.
    asset_token: RelatedToken | None = None
    raw_calldata: str = ""
    original_index: int | None = None
    # ``decoded``, ``unknown_selector``, or ``empty_calldata``.
    decode_status: str = "decoded"
    # Deterministic simulation note for this call. Failed sims may appear here
    # as diagnostics; they must not be copied into the LLM risk prompt.
    simulation_note: str = ""


@dataclass(frozen=True)
class ReportContext:
    """Everything the gist report needs beyond the LLM's summary and detail."""

    entries: list[CallEntry] = field(default_factory=list)
    chain_id: int = 0
    labels: dict[str, str] = field(default_factory=dict)
    protocol: str = ""
    label: str = ""
    from_address: str = ""
    # Address the ``label`` names — usually the executing timelock/Safe, but a
    # Safe multisend batch labels the utility contract instead. Linked from the
    # report's Contract header line.
    label_address: str = ""
    # Addresses introduced by protocol-specific context. These may not occur in
    # calldata but still belong in the report's deterministic reference table.
    related_addresses: list[str] = field(default_factory=list)
    # Deterministic before-state notes (unavailable keys, omitted-key cap).
    state_read_notes: str = ""
    # Execution context the LLM can't infer from calldata (e.g. Safe DELEGATECALL).
    context_note: str = ""
    # Other operations the same transaction scheduled (timelock alerts). Listed
    # after this operation's own sections so the report reads as this operation first.
    sibling_operations: str = ""
    # Proposer-supplied description of intent.
    description: str = ""
    # Seatbelt-style checks (unverified target, ETH to nonpayable).
    safety_notes: list[str] = field(default_factory=list)
    # Nested calls must use the names resolved for their own target.
    role_names_by_target: dict[str, dict[str, str]] = field(default_factory=dict)
    # Safe queue facts. Printed in the gist header and kept out of the prompt.
    # ``None`` omits the nonce — ``0`` is a real Safe nonce and must be shown.
    nonce: int | None = None
    safe_url: str = ""


@dataclass
class _ReferenceEntry:
    """One address and the roles it plays in the transaction."""

    address: str
    label: str
    roles: list[str] = field(default_factory=list)


def checksum_or_none(addr: object) -> str | None:
    """Return the checksummed address, or None if ``addr`` isn't a hex address."""
    if not isinstance(addr, str) or not addr.startswith("0x"):
        return None
    try:
        return str(to_checksum_address(addr))
    except ValueError:
        return None


def explorer_address_url(chain_id: int, address: str) -> str:
    """Block-explorer address URL, or "" when the chain has no configured explorer."""
    explorer = EXPLORER_URLS.get(chain_id)
    checksum = checksum_or_none(address)
    if not explorer or checksum is None:
        return ""
    return f"{explorer}/address/{checksum}"


def address_link(address: str, chain_id: int, labels: dict[str, str] | None = None) -> str:
    """Render an address as a markdown explorer link, suffixed with its label.

    Full addresses are always shown (never truncated) so the reader can copy
    and verify them. Falls back to plain text on chains with no explorer, and
    returns the input unchanged when it isn't a parseable address.
    """
    checksum = checksum_or_none(address)
    if checksum is None:
        return str(address)
    label = (labels or {}).get(checksum)
    url = explorer_address_url(chain_id, checksum)
    rendered = f"[`{checksum}`]({url})" if url else f"`{checksum}`"
    return f"{rendered} ({label})" if label else rendered


def format_address_links_block(addresses: list[str], chain_id: int, labels: dict[str, str] | None = None) -> str:
    """Prompt section listing the exact markdown link to use for each address.

    Handing the LLM ready-made links is what makes the "always hyperlink
    addresses" rule reliable — it copies a line instead of assembling an
    explorer URL from memory (and picking the wrong chain's explorer).
    Returns "" when there is nothing to link.
    """
    lines: list[str] = []
    for addr in addresses:
        rendered = address_link(addr, chain_id, labels)
        if rendered.startswith("["):  # only useful when an explorer link was produced
            lines.append(f"- {rendered}")
    return "\n".join(lines)


def _amount_hint(type_str: str, value: object, token: RelatedToken | None) -> str:
    """Human-readable suffix for a raw token amount, or "" when it doesn't apply.

    Whole-token values are truncated to an integer. Values from 0.1 to under 1
    token retain one truncated decimal place; smaller values are left unannotated
    so they never render as a misleading ``0.0 TOKEN`` hint.
    """
    if token is None or not type_str.startswith("uint"):
        return ""
    if not isinstance(value, int) or isinstance(value, bool):
        return ""
    token_scale = 10**token.decimals
    whole_tokens = value // token_scale
    if whole_tokens >= 1:
        amount = f"{whole_tokens:,}"
    else:
        tenths = (value * 10) // token_scale
        if tenths < 1:
            return ""
        amount = f"0.{tenths}"
    return f" (≈ {amount} {token.symbol})"


def _groups_digits(type_str: str) -> bool:
    """True for integer types wide enough that digit grouping aids reading.

    Narrow widths carry identifiers — LayerZero EIDs, chain ids, nonces — where
    ``30,183`` reads as a quantity rather than the endpoint id it is. ERC20
    amounts are uint256, so nothing that needs grouping is excluded.
    """
    match = re.fullmatch(r"u?int(\d*)", type_str)
    if not match:
        return False
    return int(match.group(1) or 256) >= 128


def _format_param_value(
    type_str: str,
    value: object,
    chain_id: int,
    labels: dict[str, str],
    token: RelatedToken | None = None,
    role_names: dict[str, str] | None = None,
) -> str:
    """Render a single scalar parameter value for the markdown call flow."""
    if role_names and type_str == "bytes32":
        role_hash = normalize_role_hash(value)
        if role := role_names.get(role_hash):
            return f"`{role_hash}` — role **{role}**"
    if type_str == "address" and isinstance(value, str):
        return address_link(value, chain_id, labels)
    if isinstance(value, bytes):
        return f"`0x{value.hex()}`"
    if isinstance(value, int) and not isinstance(value, bool):
        rendered = f"{value:,}" if _groups_digits(type_str) else str(value)
        return f"`{rendered}`{_amount_hint(type_str, value, token)}"
    return f"`{value}`"


def _param_label(type_str: str, name: str | None) -> str:
    """Render a Solidity-style ``type name`` declaration, falling back to bare type."""
    return f"`{type_str} {name}`" if name else f"`{type_str}`"


def array_element_type(type_str: str) -> str | None:
    """``T[]`` / ``T[3]`` → ``T``; None when the type isn't an array."""
    if not type_str.endswith("]"):
        return None
    open_idx = type_str.rfind("[")
    return type_str[:open_idx] if open_idx > 0 else None


def tuple_component_types(type_str: str) -> list[str] | None:
    """``(address,uint256)`` → ``["address", "uint256"]``; None when not a tuple."""
    if not (type_str.startswith("(") and type_str.endswith(")")):
        return None
    inner = type_str[1:-1].strip()
    return split_top_level_types(inner) if inner else []


def _is_composite(type_str: str) -> bool:
    """True for array and tuple types, which render as nested bullets."""
    return array_element_type(type_str) is not None or tuple_component_types(type_str) is not None


def iter_typed_values(type_str: str, value: object, leaf_type: str) -> Iterator[object]:
    """Yield leaves of one ABI type through arrays and tuples of any nesting."""
    element = array_element_type(type_str)
    if element is not None and isinstance(value, (list, tuple)):
        for item in value:
            yield from iter_typed_values(element, item, leaf_type)
        return
    components = tuple_component_types(type_str)
    if components is not None and isinstance(value, (list, tuple)) and len(components) == len(value):
        for component, item in zip(components, value):
            yield from iter_typed_values(component, item, leaf_type)
        return
    if type_str == leaf_type:
        yield value


def iter_address_values(type_str: str, value: object) -> Iterator[str]:
    """Yield string address leaves from decoded arrays, tuples, or scalars."""
    for address in iter_typed_values(type_str, value, "address"):
        if isinstance(address, str):
            yield address


def _render_param(
    label: str,
    type_str: str,
    value: object,
    chain_id: int,
    labels: dict[str, str],
    indent: str,
    depth: int = 0,
    token: "RelatedToken | None" = None,
    role_names: dict[str, str] | None = None,
    nested_calls: Iterator[InnerCall] | None = None,
    role_names_by_target: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Render one parameter, expanding arrays and tuples into nested bullets.

    Composites recurse so addresses nested in a struct or an array of structs
    still come out as explorer links rather than a stringified Python tuple.
    Recursion terminates on the type string, which is finite. ``token`` is the
    call target's sole ERC20 and is only passed for parameters already identified
    as token amounts.
    """
    element = array_element_type(type_str)
    if element is not None and isinstance(value, (list, tuple)):
        if not value:
            return [f"{indent}- {label}: _(empty)_"]
        lines = [f"{indent}- {label}:"]
        for i, item in enumerate(value):
            if _is_composite(element) or element == "bytes":
                # Nested tuples/structs must not inherit a parent amount token.
                lines.extend(
                    _render_param(
                        f"`[{i}]`",
                        element,
                        item,
                        chain_id,
                        labels,
                        indent + "  ",
                        depth,
                        None,
                        role_names,
                        nested_calls,
                        role_names_by_target,
                    )
                )
            else:
                lines.append(f"{indent}  - {_format_param_value(element, item, chain_id, labels, token, role_names)}")
        return lines

    components = tuple_component_types(type_str)
    if components is not None and isinstance(value, (list, tuple)) and len(components) == len(value):
        if not components:
            return [f"{indent}- {label}: _(empty)_"]
        lines = [f"{indent}- {label}:"]
        for component, item in zip(components, value):
            lines.extend(
                _render_param(
                    f"`{component}`",
                    component,
                    item,
                    chain_id,
                    labels,
                    indent + "  ",
                    depth,
                    None,
                    role_names,
                    nested_calls,
                    role_names_by_target,
                )
            )
        return lines

    if type_str == "bytes" and depth < MAX_BYTES_RECURSION_DEPTH:
        nested = next(nested_calls, None) if nested_calls is not None else None
        try:
            inner = (
                decode_calldata(nested.data, chain_id=chain_id, target=nested.target)
                if nested is not None
                else try_decode_inner_calldata(value)
            )
        except Exception as error:  # noqa: BLE001 - preserve raw payload when enrichment fails
            logger.info("Nested report calldata decoding failed: %s", error)
            inner = None
        if inner is not None:
            lines = [f"{indent}- {label}: ↳ `{inner.signature}`"]
            inner_roles = (role_names_by_target or {}).get(nested.target.lower(), {}) if nested is not None else {}
            lines.extend(
                _format_params(
                    inner,
                    chain_id,
                    labels,
                    None,
                    indent + "  ",
                    depth + 1,
                    role_names=inner_roles,
                    role_names_by_target=role_names_by_target,
                )
            )
            return lines

    return [f"{indent}- {label}: {_format_param_value(type_str, value, chain_id, labels, token, role_names)}"]


def _format_params(
    call: DecodedCall,
    chain_id: int,
    labels: dict[str, str],
    param_names: list[str] | None,
    indent: str,
    depth: int = 0,
    token: "RelatedToken | None" = None,
    role_names: dict[str, str] | None = None,
    role_names_by_target: dict[str, dict[str, str]] | None = None,
    asset_token: "RelatedToken | None" = None,
) -> list[str]:
    """Render a call's parameters as an indented markdown bullet list.

    A ``bytes32`` that ``role_names`` resolves is annotated with its role name,
    including each element of a role array.
    """
    lines: list[str] = []
    # A role resolved elsewhere on this target does not make a salt/id a role.
    if "role" not in (call.function_name or "").lower():
        role_names = None
    nested_calls = iter(unwrap_call_values(call.signature, tuple(value for _, value in call.params)))
    for i, (type_str, value) in enumerate(call.params):
        name = param_names[i] if param_names is not None and i < len(param_names) else None
        if is_token_amount_param(call.signature, i, name, token):
            hint_token = token
        elif is_vault_assets_param(name, asset_token):
            hint_token = asset_token
        else:
            hint_token = None
        if call.script_calls and type_str == "bytes":
            lines.extend(
                _render_script_calls(
                    call, _param_label(type_str, name), chain_id, labels, indent, depth, role_names_by_target
                )
            )
            continue
        rendered = _render_param(
            _param_label(type_str, name),
            type_str,
            value,
            chain_id,
            labels,
            indent,
            depth,
            hint_token,
            role_names,
            nested_calls,
            role_names_by_target,
        )
        if is_duration_param(call.signature, i, name, type_str) and (length := duration_length(value)):
            # A scalar uint renders as one line; say it counts seconds and how long that is.
            rendered[-1] += f" seconds ({length})"
        lines.extend(rendered)
        lines.extend(_selector_name_lines(call, type_str, value, chain_id, labels, indent))
    return lines


def _selector_name_lines(
    call: DecodedCall, type_str: str, value: object, chain_id: int, labels: dict[str, str], indent: str
) -> list[str]:
    """Sub-bullets naming the functions behind a ``bytes4`` / ``bytes4[]`` argument."""
    if type_str == "bytes4":
        items: list[object] = [value]
    elif type_str.startswith("bytes4[") and isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    lines: list[str] = []
    for item in items:
        name = call.selector_name(item)
        if name is None:
            continue
        where = f" on {address_link(name.contract, chain_id, labels)}" if name.contract else ""
        lines.append(f"{indent}  - `{name.selector}` = `{name.signature}`{where} _({name.source})_")
    return lines


def _script_call_what(script_call: ScriptCall) -> str:
    """Short description of one Executor script call's function."""
    if script_call.decoded is not None:
        return f"`{script_call.decoded.signature}`"
    if script_call.data == "0x":
        return "empty calldata (no function selector)"
    if len(script_call.data) < 10:
        return f"undecoded short payload `{script_call.data}` (no full selector)"
    return f"undecoded selector `{script_call.data[:10]}`"


def _render_script_calls(
    call: DecodedCall,
    label: str,
    chain_id: int,
    labels: dict[str, str],
    indent: str,
    depth: int,
    role_names_by_target: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """Render a Yearn Executor script as its inner calls instead of packed hex."""
    count = len(call.script_calls)
    noun = "call" if count == 1 else "calls"
    lines = [f"{indent}- {label}: ↳ Executor script, {count} {noun} made by the Executor"]
    for k, script_call in enumerate(call.script_calls, start=1):
        target = address_link(script_call.target, chain_id, labels)
        lines.append(f"{indent}  - Script call {k}: {_script_call_what(script_call)} on {target}")
        if script_call.decoded is not None and depth < MAX_BYTES_RECURSION_DEPTH:
            lines.extend(
                _format_params(
                    script_call.decoded,
                    chain_id,
                    labels,
                    None,
                    indent + "    ",
                    depth + 1,
                    role_names=(role_names_by_target or {}).get(script_call.target.lower(), {}),
                    role_names_by_target=role_names_by_target,
                )
            )
    return lines


def format_call_flow(ctx: ReportContext) -> str:
    """Render the decoded calls as a numbered markdown flow with explorer links.

    Returns "" when there is nothing to render.
    """
    if not ctx.entries:
        return ""

    lines: list[str] = []
    sender = checksum_or_none(ctx.from_address)
    if sender and sender != ZERO_ADDRESS:
        lines.append(f"**From:** {address_link(sender, ctx.chain_id, ctx.labels)}")
        lines.append("")

    for i, entry in enumerate(ctx.entries, start=1):
        number = entry.original_index if entry.original_index is not None else i
        target = address_link(entry.target, ctx.chain_id, ctx.labels) if entry.target else "_unknown target_"
        if entry.call is None:
            if entry.decode_status == "empty_calldata":
                lines.append(f"{number}. **Empty calldata** on {target} — no function selector")
            else:
                selector = entry.raw_calldata[:10] if len(entry.raw_calldata) >= 10 else entry.raw_calldata or "0x"
                lines.append(f"{number}. **Undecoded calldata** on {target} — unknown selector `{selector}`")
            if entry.value > 0:
                lines.append(f"   - **ETH value:** `{entry.value / 1e18:.6f}` ETH")
            if entry.raw_calldata:
                lines.append(f"   - **Calldata:** `{entry.raw_calldata}`")
            lines.append(f"   - **Decode status:** `{entry.decode_status}`")
        else:
            lines.append(f"{number}. **`{entry.call.signature}`** on {target}")
            if entry.value > 0:
                lines.append(f"   - **ETH value:** `{entry.value / 1e18:.6f}` ETH")
            param_lines = _format_params(
                entry.call,
                ctx.chain_id,
                ctx.labels,
                entry.param_names,
                indent="   ",
                token=entry.amount_token,
                role_names=ctx.role_names_by_target.get(entry.target.lower(), entry.role_names),
                role_names_by_target=ctx.role_names_by_target,
                asset_token=entry.asset_token,
            )
            lines.extend(param_lines or ["   - _no inputs_"])
        if entry.simulation_note:
            lines.append(f"   - {entry.simulation_note}")
        lines.append("")

    return "\n".join(lines).rstrip()


def _reference_label(ctx: ReportContext, address: str) -> str:
    """Return the best deterministic label available for a reference row."""
    if checksum_or_none(ctx.label_address) == address and ctx.label:
        return ctx.label
    return ctx.labels.get(address, "")


def _add_reference(entries: dict[str, _ReferenceEntry], ctx: ReportContext, raw_address: str, role: str) -> None:
    """Add one checksummed reference entry, or record another role for it."""
    address = checksum_or_none(raw_address)
    if address is None or address == ZERO_ADDRESS:
        return
    entry = entries.setdefault(address.lower(), _ReferenceEntry(address, _reference_label(ctx, address)))
    if role not in entry.roles:
        entry.roles.append(role)


def _table_cell(value: str) -> str:
    """Escape dynamic text for one GitHub-flavored Markdown table cell."""
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _iter_inner_calldata(type_str: str, value: object) -> Iterator[DecodedCall]:
    """Yield decodable calldata from bytes leaves inside arrays and tuples."""
    element = array_element_type(type_str)
    if element is not None and isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_inner_calldata(element, item)
        return
    components = tuple_component_types(type_str)
    if components is not None and isinstance(value, (list, tuple)) and len(components) == len(value):
        for component, item in zip(components, value):
            yield from _iter_inner_calldata(component, item)
        return
    if type_str == "bytes":
        inner = try_decode_inner_calldata(value)
        if inner is not None:
            yield inner


def _iter_reference_arguments(call: DecodedCall, depth: int = 0) -> Iterator[str]:
    """Yield address arguments, including those inside nested calldata."""
    for type_str, value in call.params:
        yield from iter_address_values(type_str, value)
        if depth < MAX_BYTES_RECURSION_DEPTH:
            for inner in _iter_inner_calldata(type_str, value):
                yield from _iter_reference_arguments(inner, depth + 1)
    for script_call in call.script_calls:
        yield script_call.target
        if script_call.decoded is not None and depth < MAX_BYTES_RECURSION_DEPTH:
            yield from _iter_reference_arguments(script_call.decoded, depth + 1)


def format_reference_table(ctx: ReportContext, shown: str = "") -> str:
    """Render the addresses the rest of the report does not already link, as a deterministic table.

    Every call target and address argument is already linked and labelled in
    the Call Flow, so repeating them — with a Description column restating the
    call flow ("Passed as `_asset` to `setOracle`") — doubled the report for no
    information. Only addresses absent from ``shown`` (the report body) get a
    row; an empty table is omitted.

    Args:
        ctx: Report context.
        shown: Markdown already in the report; addresses found in it are skipped.
    """
    references: dict[str, _ReferenceEntry] = {}
    _add_reference(references, ctx, ctx.from_address, "Executor")

    label_address = checksum_or_none(ctx.label_address)
    sender = checksum_or_none(ctx.from_address)
    if label_address is not None and label_address != sender:
        _add_reference(references, ctx, label_address, "Alert contract")

    for entry in ctx.entries:
        _add_reference(references, ctx, entry.target, "Call target")
        if entry.call is not None:
            for address in _iter_reference_arguments(entry.call):
                _add_reference(references, ctx, address, "Calldata argument")

    for address in ctx.related_addresses:
        _add_reference(references, ctx, address, "Protocol context")

    shown_lower = shown.lower()
    rows = [reference for reference in references.values() if reference.address.lower() not in shown_lower]
    if not rows:
        return ""

    lines = ["| Address | Label | Role |", "|---|---|---|"]
    for reference in rows:
        address = address_link(reference.address, ctx.chain_id)
        label = _table_cell(reference.label) or "—"
        roles = _table_cell("; ".join(reference.roles))
        lines.append(f"| {address} | {label} | {roles} |")
    return "\n".join(lines)


def _chain_name(chain_id: int) -> str:
    try:
        return str(Chain.from_chain_id(chain_id).network_name).capitalize()
    except ValueError:
        return f"Chain {chain_id}"


def _model_label(model: str) -> str:
    """Escape model identifiers as single-line Markdown text, including HTML."""
    model = escape(" ".join(model.split()), quote=False)
    return re.sub(r"([\\`*_\[\]])", r"\\\1", model)


def _markdown_link(url: str) -> str:
    """Return ``url`` as a markdown link, or "" when it would break link syntax."""
    if _MARKDOWN_URL_RE.fullmatch(url):
        return f"[{url}]({url})"
    return ""


def _format_metadata(ctx: ReportContext, risk_tag: str, model_names: tuple[str, ...], elapsed_s: float | None) -> str:
    """Header bullet list: protocol, contract, chain, Safe nonce and queue, risk, models and time."""
    lines: list[str] = []
    if ctx.protocol:
        lines.append(f"- **Protocol:** {ctx.protocol}")
    if ctx.label:
        # Link the label to the contract it names, so the header itself is
        # clickable rather than a bare name the reader has to go look up.
        linked = address_link(ctx.label_address, ctx.chain_id) if ctx.label_address else ""
        lines.append(
            f"- **Contract:** {ctx.label} — {linked}" if linked.startswith("[") else f"- **Contract:** {ctx.label}"
        )
    if ctx.chain_id:
        lines.append(f"- **Chain:** {_chain_name(ctx.chain_id)} (chain id {ctx.chain_id})")
    if ctx.nonce is not None:
        lines.append(f"- **Nonce:** {ctx.nonce}")
    safe_link = _markdown_link(ctx.safe_url)
    if safe_link:
        lines.append(f"- **Safe URL:** {safe_link}")
    if risk_tag:
        lines.append(f"- **Risk:** {risk_tag}")
    if model_names:
        lines.append(f"- **Model:** {' / '.join(_model_label(model) for model in dict.fromkeys(model_names))}")
    if elapsed_s is not None:
        lines.append(f"- **Time:** {elapsed_s:.1f}s")
    return "\n".join(lines)


def build_title(ctx: ReportContext, risk_tag: str = "", now: datetime | None = None, fallback: str = "") -> str:
    """Gist title: ``<contract> - <DD/MM/YYYY HH:MM> - <RISK>``.

    Naming the contract and the time makes a list of gists scannable — the
    previous constant title left every report looking identical. The timestamp
    is UTC (the runners' clock); ``now`` is injectable for tests.

    Args:
        ctx: Report context; its ``label`` (else ``protocol``) names the report.
        risk_tag: LOW / MEDIUM / HIGH / CRITICAL, appended when known.
        now: Timestamp to render. Defaults to the current UTC time.
        fallback: Name to use when the context has neither label nor protocol.

    Returns:
        The title string; never empty as long as ``fallback`` is set.
    """
    stamp = (now or datetime.now(timezone.utc)).strftime("%d/%m/%Y %H:%M")
    parts = [ctx.label or ctx.protocol or fallback, stamp]
    if risk_tag:
        parts.append(risk_tag)
    return " - ".join(part for part in parts if part)


def build_report(
    summary: str,
    detail: str,
    ctx: ReportContext,
    risk_tag: str = "",
    *,
    model_names: tuple[str, ...] = (),
    elapsed_s: float | None = None,
) -> str:
    """Assemble the full markdown gist body.

    Sections: metadata header, the Telegram-visible summary (so the gist is
    self-contained), the LLM's analysis, the deterministic call flow, optional
    protocol context, the other operations of the same transaction, and a
    deterministic address reference.

    Args:
        summary: The authoritative TLDR, risk tag already stripped by the caller.
        detail: The LLM's detailed analysis.
        ctx: Decoded calls, labels, and alert metadata.
        risk_tag: LOW / MEDIUM / HIGH / CRITICAL, when known.
        model_names: Models that answered during generation, in call order.
        elapsed_s: Total generation time including retries, when measured.

    Returns:
        Markdown body, or "" when there is nothing worth publishing.
    """
    call_flow = format_call_flow(ctx)
    if not detail and not summary and not call_flow:
        return ""

    sections: list[str] = []
    metadata = _format_metadata(ctx, risk_tag, model_names, elapsed_s)
    if metadata:
        sections.append(metadata)
    if summary:
        sections.append(f"## Summary\n\n{summary}")
    if ctx.context_note:
        sections.append(f"## Execution Context\n\n{ctx.context_note}")
    if ctx.description:
        sections.append(f"## Stated Intent\n\n{ctx.description}")
    if detail:
        sections.append(f"## Analysis\n\n{_REDUNDANT_ANALYSIS_HEADING_RE.sub('', detail)}")
    if call_flow:
        sections.append(f"## Call Flow\n\n{call_flow}")
    if ctx.state_read_notes:
        sections.append(f"## Current State\n\n{ctx.state_read_notes}")
    if ctx.safety_notes:
        notes = "\n".join(f"- {note}" for note in ctx.safety_notes)
        sections.append(f"## Safety Checks\n\n{notes}")
    if ctx.sibling_operations:
        sections.append(f"## {SIBLING_OPERATIONS_HEADING}\n\n{ctx.sibling_operations}")
    reference = format_reference_table(ctx, shown="\n\n".join(sections))
    if reference:
        sections.append(f"## Reference\n\n{reference}")
    return "\n\n".join(sections)
