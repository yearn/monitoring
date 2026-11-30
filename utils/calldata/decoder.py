"""Decode raw calldata into human-readable function calls.

Uses a local lookup table for common selectors and falls back to the
Sourcify 4byte signature database API for unknown ones. The Sourcify
results are persisted between runs in a file-backed cache so each
selector pays the lookup cost only once across all workflow invocations.
"""

import os
from dataclasses import dataclass, field
from typing import Any

from eth_abi import decode
from eth_utils import to_checksum_address

from utils.cache import cache_path
from utils.calldata.known_selectors import KNOWN_SELECTORS
from utils.calldata.wrappers import PACKED_SCRIPT_SIGNATURE, split_packed_script, split_top_level_types
from utils.http_client import fetch_json
from utils.logger import get_logger

logger = get_logger("calldata_decoder")

# Sourcify 4byte signature database (successor to openchain.xyz)
_SELECTOR_LOOKUP_URL = "https://api.4byte.sourcify.dev/signature-database/v1/lookup"

# Persistent selector cache: append-only file backing the in-memory dict so we
# don't re-query Sourcify for the same selector on every cron run. Negative
# results are stored too (Sourcify miss → __NONE__ sentinel) so we don't retry
# selectors that aren't in any database. Format: one `selector|signature` per
# line, pipe-delimited because ABI signatures don't contain pipes.
_SELECTOR_CACHE_FILE = cache_path(os.getenv("SELECTOR_CACHE_FILENAME", "selector-cache.txt"))
_NEGATIVE_SENTINEL = "__NONE__"


def _load_selector_cache() -> dict[str, str | None]:
    cache: dict[str, str | None] = {}
    if not os.path.exists(_SELECTOR_CACHE_FILE):
        return cache
    try:
        with open(_SELECTOR_CACHE_FILE, "r") as f:
            for raw in f:
                line = raw.rstrip("\n")
                if "|" not in line:
                    continue
                sel, sig = line.split("|", 1)
                cache[sel.lower()] = None if sig == _NEGATIVE_SENTINEL else sig
    except OSError as e:
        logger.warning("Failed to load selector cache %s: %s", _SELECTOR_CACHE_FILE, e)
    return cache


def _persist_selector(selector: str, signature: str | None) -> None:
    """Append one selector→signature pair to the on-disk cache (best-effort)."""
    try:
        with open(_SELECTOR_CACHE_FILE, "a") as f:
            f.write(f"{selector.lower()}|{signature or _NEGATIVE_SENTINEL}\n")
    except OSError as e:
        logger.debug("Failed to persist selector %s: %s", selector, e)


# In-memory cache: selector hex -> function signature or None.
# Bootstrapped from the on-disk cache so each workflow starts warm.
_selector_cache: dict[str, str | None] = _load_selector_cache()


@dataclass(frozen=True)
class ScriptCall:
    """One call packed inside a Yearn Executor ``execute(bytes)`` script."""

    target: str  # checksummed
    data: str  # 0x-prefixed calldata
    decoded: "DecodedCall | None"


@dataclass(frozen=True)
class SelectorName:
    """The function a ``bytes4`` argument names.

    Selector-scoped access control (``grantAccess(bytes4 selector, address
    contract, address account)``) identifies the permission only by selector.
    ``contract`` is the address argument whose verified ABI defines it; empty
    when the name came from the offline selector table instead.
    """

    selector: str  # 0x-prefixed lowercase
    signature: str
    contract: str = ""

    @property
    def source(self) -> str:
        """Where the name came from, for the reader to weigh it."""
        return "verified ABI" if self.contract else "selector database, not checked against a contract ABI"


@dataclass(frozen=True)
class DecodedCall:
    """Result of decoding a calldata hex string.

    ``script_calls`` holds the calls packed in a Yearn Executor
    ``execute(bytes)`` script, in execution order; empty for every other call.
    The script is not ABI-encoded calldata, so the generic nested-``bytes``
    decoding can't see inside it.

    ``selector_names`` names the functions behind the call's ``bytes4``
    arguments (see :class:`SelectorName`); empty when there are none or the
    call was decoded without a chain.
    """

    function_name: str
    signature: str
    params: list[tuple[str, Any]] = field(default_factory=list)
    script_calls: tuple[ScriptCall, ...] = ()
    selector_names: tuple[SelectorName, ...] = ()

    def selector_name(self, value: object) -> SelectorName | None:
        """The resolved name for one ``bytes4`` argument value, if any."""
        selector = _selector_hex(value)
        return next((name for name in self.selector_names if name.selector == selector), None)


def _selector_hex(value: object) -> str | None:
    """A ``bytes4`` value as 0x-prefixed lowercase hex; None for anything else."""
    if isinstance(value, bytes) and len(value) == 4:
        return "0x" + value.hex()
    if isinstance(value, str) and len(value) == 10 and value.startswith("0x"):
        return value.lower()
    return None


def is_selector_resolvable_offline(selector_hex: str) -> bool:
    """True if this selector is known without making a network call.

    Used by callers that want to attempt decoding only when it's free —
    e.g. recursive bytes-parameter decoding, where blindly calling the
    remote 4byte API on every blob would be both slow and likely wrong.
    """
    sel = selector_hex.lower()
    return sel in KNOWN_SELECTORS or _selector_cache.get(sel) is not None


def resolve_selector(selector_hex: str) -> str | None:
    """Resolve a 4-byte function selector to its text signature.

    Checks the local known_selectors table first, then the in-memory cache,
    and finally falls back to the Sourcify 4byte API.

    Args:
        selector_hex: The 4-byte selector including 0x prefix, e.g. "0xabaa1988".

    Returns:
        Function signature like "saveAssets()" or None if lookup fails.
    """
    selector_hex = selector_hex.lower()

    # 1. Local lookup table (no API call needed)
    if selector_hex in KNOWN_SELECTORS:
        return KNOWN_SELECTORS[selector_hex]

    # 2. In-memory cache from previous API calls
    if selector_hex in _selector_cache:
        return _selector_cache[selector_hex]

    # 3. Remote API fallback. Persist *only* when the response is structurally
    # well-formed — a transient Sourcify failure (timeout, 5xx, 429, network
    # blip) must NOT be written to the on-disk cache, because that file is
    # shared across every workflow run via actions/cache. A single bad minute
    # would otherwise blacklist a selector permanently across the CI fleet.
    data = fetch_json(_SELECTOR_LOOKUP_URL, params={"function": selector_hex})
    if not isinstance(data, dict):
        # `fetch_json` returns None on HTTP error / timeout / network failure.
        # Cache the miss in-memory (so we don't re-query within this run) but
        # don't persist — let the next run retry.
        _selector_cache[selector_hex] = None
        return None

    result_section = data.get("result")
    function_section = result_section.get("function") if isinstance(result_section, dict) else None
    if not isinstance(function_section, dict):
        # Response didn't match Sourcify's documented shape. Treat as transient.
        _selector_cache[selector_hex] = None
        return None

    results = function_section.get(selector_hex)
    if results:
        try:
            sig = results[0].get("name") if isinstance(results[0], dict) else None
        except IndexError, AttributeError:
            sig = None
        if sig:
            _selector_cache[selector_hex] = sig
            _persist_selector(selector_hex, sig)
            return sig

    # Well-formed response with no signature for this selector — Sourcify
    # explicitly says "we don't know this one". Safe to persist so we skip
    # the lookup on future runs.
    _selector_cache[selector_hex] = None
    _persist_selector(selector_hex, None)
    return None


def _parse_param_types(signature: str) -> list[str]:
    """Extract parameter types from a function signature.

    Handles nested tuple types, e.g. ``configure((address,uint256),uint256)``
    yields ``["(address,uint256)", "uint256"]`` rather than splitting on the
    inner comma. Naive comma-splitting would corrupt tuple types and make
    ``eth_abi.decode`` drop every parameter.

    Args:
        signature: Function signature like "grantRole(bytes32,address)".

    Returns:
        List of type strings. Empty list for no-arg functions.
    """
    start = signature.find("(")
    if start == -1:
        return []

    # Find the ")" that matches the opening "(" of the argument list.
    depth = 0
    end = -1
    for i in range(start, len(signature)):
        if signature[i] == "(":
            depth += 1
        elif signature[i] == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end == -1:
        return []

    inner = signature[start + 1 : end].strip()
    return split_top_level_types(inner) if inner else []


def _no_backticks(text: str) -> str:
    """Replace backticks, which would close the Telegram Markdown code span around a value."""
    return text.replace("`", "'")


def _bytes32_text(value: bytes) -> str | None:
    """The ASCII string a ``bytes32`` holds, when it is a right-padded short string.

    Keys such as ``bytes32("USDC")`` are stored left-aligned and zero-padded;
    hashes (role ids, keccak keys) essentially never are, so they stay hex-only.
    A single character is not decoded: a lone printable leading byte is as
    likely a packed flag as a one-letter string, and a wrong label is worse
    than none.
    """
    text = value.rstrip(b"\x00")
    if len(text) < 2 or len(text) == len(value) or not all(0x20 <= byte < 0x7F for byte in text):
        return None
    return text.decode("ascii")


def _format_untyped(value: Any) -> str:
    """Render a value whose ABI type is unknown, never falling back to a Python bytes repr."""
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if isinstance(value, (list, tuple)):
        return "(" + ", ".join(_format_untyped(item) for item in value) + ")"
    return _no_backticks(str(value))


def _format_param_value(type_str: str, value: Any) -> str:
    """Format a decoded parameter value for display.

    Arrays (``bytes32[]``, ``address[3]``) and tuples (``(address,uint256)``) are
    rendered element by element, so their bytes show as hex and their addresses
    checksummed rather than as a Python ``repr`` — whose ``b'...'`` escapes can
    contain backticks that break the alert's Markdown.

    Args:
        type_str: The ABI type, e.g. "address", "uint256", "bytes32[]".
        value: The decoded value from eth_abi.

    Returns:
        Human-readable string representation.
    """
    if type_str.endswith("]") and isinstance(value, (list, tuple)):
        element_type = type_str[: type_str.rfind("[")]
        return "[" + ", ".join(_format_param_value(element_type, item) for item in value) + "]"
    if type_str.startswith("(") and type_str.endswith(")") and isinstance(value, (list, tuple)):
        component_types = split_top_level_types(type_str[1:-1])
        if len(component_types) == len(value):
            parts = (_format_param_value(t, item) for t, item in zip(component_types, value))
            return "(" + ", ".join(parts) + ")"
        return _format_untyped(value)
    if type_str == "address":
        return to_checksum_address(value)
    if type_str == "bytes32":
        if isinstance(value, bytes):
            text = _bytes32_text(value)
            hex_str = "0x" + value.hex()
            return f'{hex_str} ("{_no_backticks(text)}")' if text else hex_str
        return _format_untyped(value)
    if type_str.startswith("bytes"):
        if isinstance(value, bytes):
            hex_str = "0x" + value.hex()
            if len(hex_str) > 66:
                return hex_str[:66] + "..."
            return hex_str
        return _format_untyped(value)
    if type_str.startswith("uint") or type_str.startswith("int"):
        return str(value)
    if type_str == "bool":
        return str(value)
    if type_str == "string":
        return f'"{_no_backticks(str(value))}"'
    # Fallback
    return _format_untyped(value)


def _resolve_signature_via_abi(chain_id: int, target: str, selector: str) -> str | None:
    """Look up the selector's signature in the target's verified ABI (best-effort)."""
    try:
        from utils.source_context import get_function_signature_by_selector

        sig: str | None = get_function_signature_by_selector(chain_id, target, selector)
        return sig
    except Exception as e:  # noqa: BLE001 - enrichment only; fall back to Sourcify
        logger.debug("ABI signature lookup failed for %s on %s: %s", selector, target, e)
        return None


def decode_calldata(data_hex: str, chain_id: int | None = None, target: str | None = None) -> DecodedCall | None:
    """Decode raw calldata into a structured representation.

    Args:
        data_hex: Full calldata hex string including 0x prefix.
        chain_id: Optional chain ID. When given with ``target``, the target's
            verified ABI is consulted first to resolve the signature — more
            reliable than the Sourcify 4byte database, which can't disambiguate
            selector collisions.
        target: Optional target address (see ``chain_id``).

    Returns:
        DecodedCall with function name, signature, and decoded params, or None if decoding fails.
    """
    if not data_hex or len(data_hex) < 10:
        return None

    selector = data_hex[:10]
    signature = None
    if chain_id is not None and target:
        signature = _resolve_signature_via_abi(chain_id, target, selector)
    if not signature:
        signature = resolve_selector(selector)
    if not signature:
        return None

    # Extract function name (everything before the first parenthesis)
    func_name = signature.split("(")[0]
    param_types = _parse_param_types(signature)

    params: list[tuple[str, Any]] = []
    if param_types:
        raw_data = bytes.fromhex(data_hex[10:])
        if raw_data:
            try:
                decoded_values = decode(param_types, raw_data)
                params = list(zip(param_types, decoded_values))
            except Exception:
                logger.debug("Failed to decode params for %s with types %s", selector, param_types)

    script_calls = _decode_script_calls(signature, params, chain_id)
    selector_names = _resolve_selector_params(params, chain_id) if chain_id is not None else ()
    return DecodedCall(
        function_name=func_name,
        signature=signature,
        params=params,
        script_calls=script_calls,
        selector_names=selector_names,
    )


def _bytes4_values(params: list[tuple[str, Any]]) -> list[str]:
    """Distinct ``bytes4`` / ``bytes4[]`` argument values, in argument order."""
    found: list[str] = []
    for type_str, value in params:
        if type_str == "bytes4":
            values: list[object] = [value]
        elif type_str.startswith("bytes4[") and isinstance(value, (list, tuple)):
            values = list(value)
        else:
            continue
        for item in values:
            selector = _selector_hex(item)
            if selector and selector not in found:
                found.append(selector)
    return found


# ``(bytes4 selector, address contract, address account)``: a per-function permission such as Cap's
# ``grantAccess``. Only ``contract`` defines the selector; ``account`` is the grantee.
SELECTOR_ACCESS_SHAPE = ("bytes4", "address", "address")


def _resolve_selector_params(params: list[tuple[str, Any]], chain_id: int) -> tuple[SelectorName, ...]:
    """Name each ``bytes4`` argument from the verified ABI of an address argument of the same call.

    A selector-scoped permission (``grantAccess(0x184aa723, Delegation, account)``)
    reached the model as bare hex, and reports listed "which method 0x184aa723
    is" as unverified although Delegation's verified ABI defines it. The
    address arguments are tried in order, so the contract that defines the
    selector wins over an account that happens to be a contract too. For the
    :data:`SELECTOR_ACCESS_SHAPE` only the permission target is tried: when its
    ABI misses, a match in the grantee's ABI would name a function the target
    does not have. A selector none of them defines falls back to the offline
    selector table, flagged as such, and only when the call names an address:
    a lone ``bytes4`` is as likely an interface id as a selector.
    """
    selectors = _bytes4_values(params)
    if not selectors:
        return ()
    addresses = [value for type_str, value in params if type_str == "address" and isinstance(value, str)]
    if not addresses:
        return ()
    if tuple(type_str for type_str, _ in params) == SELECTOR_ACCESS_SHAPE:
        addresses = addresses[:1]
    names: list[SelectorName] = []
    for selector in selectors:
        name = None
        for address in addresses:
            signature = _resolve_signature_via_abi(chain_id, address, selector)
            if signature:
                name = SelectorName(selector, signature, to_checksum_address(address))
                break
        if name is None and is_selector_resolvable_offline(selector):
            signature = resolve_selector(selector)
            if signature:
                name = SelectorName(selector, signature)
        if name is not None:
            names.append(name)
    return tuple(names)


def _decode_script_calls(signature: str, params: list[tuple[str, Any]], chain_id: int | None) -> tuple[ScriptCall, ...]:
    """Split and decode a Yearn Executor script; () for anything else.

    Each inner call is decoded against its own target's verified ABI when
    ``chain_id`` is known. Without it, only offline-resolvable selectors are
    decoded so an unknown selector never costs a 4byte round trip.
    """
    if signature != PACKED_SCRIPT_SIGNATURE or len(params) != 1 or not isinstance(params[0][1], bytes):
        return ()
    try:
        pairs = split_packed_script(params[0][1])
    except ValueError as e:
        logger.debug("execute(bytes) argument is not an Executor script: %s", e)
        return ()

    calls: list[ScriptCall] = []
    for target, data in pairs:
        target = to_checksum_address(target)
        data_hex = "0x" + data.hex()
        decoded: DecodedCall | None = None
        if len(data) >= 4 and (chain_id is not None or is_selector_resolvable_offline(data_hex[:10])):
            decoded = decode_calldata(data_hex, chain_id=chain_id, target=target)
        calls.append(ScriptCall(target=target, data=data_hex, decoded=decoded))
    return tuple(calls)


# How many levels of `bytes` parameters holding inner calldata we unwrap. Two is
# enough for the shapes we see (governor execute → upgradeToAndCall → initializer)
# and bounds the work on adversarial or self-referential payloads.
MAX_BYTES_RECURSION_DEPTH = 2


def looks_like_calldata(byte_len: int) -> bool:
    """True if a `bytes` blob's length matches the calldata shape (selector + ABI words).

    Real calldata is either a bare 4-byte selector (e.g. `pause()`) or
    selector + N 32-byte words. Anything else — packed Safe `signatures`
    blobs, EIP-712 hashes, Universal-Router-style packed paths — fails
    this check and is left as opaque hex.
    """
    return byte_len == 4 or (byte_len >= 36 and (byte_len - 4) % 32 == 0)


def try_decode_inner_calldata(value: object) -> DecodedCall | None:
    """If ``value`` looks like calldata for an offline-known function, decode it.

    Gated on (1) length matching the calldata shape and (2) the selector
    being resolvable without a network call. Without these guards we'd
    spam the Sourcify 4byte API on every `signatures`/hash/packed-bytes
    parameter, paying a 30s timeout each miss to maybe get a false positive.

    Args:
        value: A decoded ``bytes`` parameter, either as ``bytes`` or hex string.

    Returns:
        The decoded inner call, or None when the blob isn't recognizable calldata.
    """
    if isinstance(value, bytes):
        if not looks_like_calldata(len(value)):
            return None
        hex_str = "0x" + value.hex()
    elif isinstance(value, str):
        hex_str = value if value.startswith("0x") else "0x" + value
        # Each hex char is 4 bits, so byte_len = (len(hex_str) - 2) // 2.
        if len(hex_str) < 10 or not looks_like_calldata((len(hex_str) - 2) // 2):
            return None
    else:
        return None

    if not is_selector_resolvable_offline(hex_str[:10]):
        return None

    try:
        return decode_calldata(hex_str)
    except ValueError, TypeError:
        return None


def _selector_suffix(call: DecodedCall, type_str: str, value: Any) -> str:
    """`` \u2192 registerNetwork(address)`` after a ``bytes4`` / ``bytes4[]`` argument whose function is known.

    A name from the offline selector table rather than a verified ABI is marked ``(unverified)``.
    """

    def render(name: SelectorName) -> str:
        return f"`{_no_backticks(name.signature)}`" + ("" if name.contract else " (unverified)")

    if type_str == "bytes4":
        name = call.selector_name(value)
        return f" \u2192 {render(name)}" if name else ""
    if type_str.startswith("bytes4[") and isinstance(value, (list, tuple)):
        named = [call.selector_name(item) for item in value]
        if any(named):
            return " \u2192 " + ", ".join(render(n) if n else "`?`" for n in named)
    return ""


def format_call_lines(data_hex: str, chain_id: int | None = None, target: str | None = None) -> list[str]:
    """Decode calldata and return formatted lines for an alert message.

    Args:
        data_hex: Full calldata hex string including 0x prefix.
        chain_id: Optional chain ID. With ``target``, the signature is resolved
            from the target's verified ABI and ``bytes4`` arguments are named
            from the ABI of the call's address arguments.
        target: Optional target address (see ``chain_id``).

    Returns:
        List of formatted strings. Falls back to raw selector display on failure.
    """
    if not data_hex or len(data_hex) < 10:
        return []

    result = decode_calldata(data_hex, chain_id=chain_id, target=target)
    if not result:
        return [f"\U0001f4dd Function: `{data_hex[:10]}`"]

    lines = [f"\U0001f4dd Function: `{result.signature}`"]
    for type_str, value in result.params:
        formatted = _format_param_value(type_str, value)
        lines.append(f"    \u251c {type_str}: `{formatted}`{_selector_suffix(result, type_str, value)}")
    return lines
