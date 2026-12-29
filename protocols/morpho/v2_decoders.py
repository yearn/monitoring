"""Decode Morpho VaultV2 / adapter Submit calldata into human-readable strings.

Morpho V2 timelocks are keyed by raw calldata (`executableAt[bytes data]`), so the
only practical way to surface pending changes is to listen to `Submit` events and
decode the embedded calldata. This module provides:

* ``SELECTOR_TO_SIG`` — selector hex → solidity signature for every timelocked
  function on VaultV2 and on MorphoMarketV1AdapterV2.
* ``decode_submit(data)`` — turn raw calldata bytes into a friendly string.
* ``decode_id_data(idData)`` — decode the ``bytes idData`` argument of cap
  setters; this is how we recover the underlying Morpho Blue marketId / token /
  adapter being capped.
"""

from typing import Any, Optional

from eth_abi import decode as abi_decode
from eth_abi.exceptions import DecodingError
from eth_utils import to_checksum_address
from web3 import Web3

from protocols.morpho._market_data import fetch_asset_metadata, fetch_market_metadata
from protocols.morpho._shared import get_market_url
from protocols.morpho._vault_data import MIDNIGHT_FAMILY_TAG, MIDNIGHT_FAMILY_TYPES
from utils.calldata.decoder import resolve_selector
from utils.chains import Chain
from utils.formatting import address_link, format_token_amount, format_with_suffix
from utils.logger import get_logger

logger = get_logger("morpho.v2_decoders")

WAD = 10**18
SECONDS_PER_DAY = 86_400
# Leading string of a Midnight adapter's duration cap ``idData``.
MIDNIGHT_DURATION_TAG = "this/duration"
# What decoding malformed ``idData`` raises.
_ID_DATA_ERRORS = (DecodingError, OverflowError, ValueError)

# V2 caps are uint128, so type(uint128).max means "no cap". Rendering it through
# the decimals formatter produces a meaningless 340-undecillion figure.
UNCAPPED = 2**128 - 1

# Timelocked selectors on VaultV2 (per VaultV2.sol). All require curator submit.
_VAULT_V2_SIGS: list[str] = [
    "setIsAllocator(address,bool)",
    "setReceiveSharesGate(address)",
    "setSendSharesGate(address)",
    "setReceiveAssetsGate(address)",
    "setSendAssetsGate(address)",
    "setAdapterRegistry(address)",
    "addAdapter(address)",
    "removeAdapter(address)",
    "increaseTimelock(bytes4,uint256)",
    "decreaseTimelock(bytes4,uint256)",
    "abdicate(bytes4)",
    "setPerformanceFee(uint256)",
    "setManagementFee(uint256)",
    "setPerformanceFeeRecipient(address)",
    "setManagementFeeRecipient(address)",
    "increaseAbsoluteCap(bytes,uint256)",
    "increaseRelativeCap(bytes,uint256)",
    "setForceDeallocatePenalty(address,uint256)",
]

# Timelocked selectors on MorphoMarketV1AdapterV2.
_ADAPTER_SIGS: list[str] = [
    "setSkimRecipient(address)",
    "burnShares(bytes32)",
    "increaseTimelock(bytes4,uint256)",
    "decreaseTimelock(bytes4,uint256)",
    "abdicate(bytes4)",
]


def _build_selector_map(sigs: list[str]) -> dict[str, str]:
    return {bytes(Web3.keccak(text=sig)[:4]).hex().lower(): sig for sig in sigs}


# Lower-case hex selector (no 0x prefix) → signature.
SELECTOR_TO_SIG: dict[str, str] = {**_build_selector_map(_VAULT_V2_SIGS), **_build_selector_map(_ADAPTER_SIGS)}


def _selector_hex(data: bytes) -> str:
    return bytes(data[:4]).hex().lower()


def _function_name(sig: str) -> str:
    return sig.split("(", 1)[0]


def _resolve_inner_selector(selector_bytes: bytes) -> str:
    """Look up a 4-byte selector argument, e.g. for increaseTimelock/abdicate."""
    sel_hex = bytes(selector_bytes).hex().lower()
    sig = SELECTOR_TO_SIG.get(sel_hex)
    if sig:
        return _function_name(sig)
    fallback = resolve_selector("0x" + sel_hex)
    return _function_name(fallback) if fallback else f"0x{sel_hex}"


def _format_address(addr: str) -> str:
    return to_checksum_address(addr)


def _address_link(addr: str, chain: Chain | None) -> str:
    """Render a checksummed address as a Markdown link to the chain's explorer.

    Falls back to the bare checksummed address when no explorer is configured or
    the chain is unknown (e.g. when decoding without chain context).
    """
    checksummed = _format_address(addr)
    return address_link(checksummed, chain) if chain else checksummed


def _token_link(addr: str, chain: Chain | None) -> str:
    """Render a token as ``[SYMBOL](explorer/address)``, resolving the symbol.

    Fetches the ERC-20 symbol via Morpho's asset API when a chain is available;
    falls back to the bare checksummed-address link (``_address_link``) when the
    symbol can't be resolved or no chain is provided.
    """
    checksummed = _format_address(addr)
    base = chain.explorer_url if chain else None
    if chain is None or not base:
        return _address_link(addr, chain)
    metadata = fetch_asset_metadata(addr, chain)
    symbol = metadata["symbol"] if metadata and metadata.get("symbol") else None
    if not symbol:
        return _address_link(addr, chain)
    return f"[{symbol}]({base}/address/{checksummed})"


def _format_wad_pct(value: int) -> str:
    return f"{value / WAD * 100:.4f}%"


def _format_cap_amount(cap: int, decimals: int | None, symbol: str | None = None) -> str:
    if decimals is None:
        amount = f"{cap:,}"
    else:
        amount = format_with_suffix(format_token_amount(cap, decimals))
    return f"{amount} {symbol}" if symbol else amount


def _market_id_from_params(loan: str, collateral: str, oracle: str, irm: str, lltv: int) -> str:
    return "0x" + bytes(Web3.keccak(_encode_market_params(loan, collateral, oracle, irm, lltv))).hex()


def decode_id_data(id_data: bytes, chain: Chain | None = None) -> str:
    """Decode a cap-setter ``bytes idData`` argument.

    The Morpho V2 cap system uses three id-tag prefixes, ABI-encoded as a leading
    string:

    * ``"this"`` → ``abi.encode(string,address)`` → adapter id
    * ``"collateralToken"`` → ``abi.encode(string,address)`` → collateral token
    * ``"this/marketParams"`` → ``abi.encode(string,address,(address,address,address,address,uint256))``
      → adapter + MarketParams

    A Midnight adapter adds two more, see ``_decode_midnight_id_data``.
    """
    if not id_data:
        return "<empty idData>"

    midnight = _decode_midnight_id_data(id_data, chain)
    if midnight is not None:
        return midnight

    # Try the (string, address, MarketParams) form first because it's the most
    # specific. If decoding fails, fall back to (string, address).
    market_params_type = "(address,address,address,address,uint256)"
    try:
        tag, adapter, market_params = abi_decode(["string", "address", market_params_type], id_data)
    except Exception:
        tag = None
    else:
        if tag == "this/marketParams":
            loan, collateral, oracle, irm, lltv = market_params
            market_id = _market_id_from_params(loan, collateral, oracle, irm, lltv)
            if chain is not None:
                metadata = fetch_market_metadata(market_id, chain)
                if metadata:
                    return f"market [{metadata['name']}]({get_market_url(market_id, chain)})"
            return (
                f"market `{market_id}` "
                f"(loan {_address_link(loan, chain)}, collateral {_address_link(collateral, chain)}, "
                f"lltv {lltv / WAD * 100:.2f}%) on adapter {_address_link(adapter, chain)}"
            )

    try:
        tag, addr = abi_decode(["string", "address"], id_data)
    except Exception:
        return f"<unparseable idData 0x{id_data.hex()}>"

    if tag == "this":
        return f"adapterId for adapter {_address_link(addr, chain)}"
    if tag == "collateralToken":
        return f"collateral token {_token_link(addr, chain)}"
    return f"id tag '{tag}' addr {_address_link(addr, chain)}"


def _decode_midnight_id_data(id_data: bytes, chain: Chain | None) -> str | None:
    """Decode the ``idData`` of a Midnight adapter's caps.

    * ``"this/duration"`` → ``abi.encode(string,address,uint256)`` → the adapter's credit
      with at least that long to maturity. Read as ``(string,address)`` it would lose
      the duration.
    * ``"collateralParams/rcfThreshold/liquidatorGate/enterGate"`` →
      ``abi.encode(string,(address,uint256,uint256,address)[],uint256,address,address)``
      → a market family: every maturity with those collaterals, RCF threshold and gates.
      Read as ``(string,address)`` its second word, an offset, would show as an address.

    Returns:
        The description, or None when ``id_data`` is not a well-formed Midnight id.
    """
    try:
        (tag,) = abi_decode(["string"], id_data)
        if tag == MIDNIGHT_DURATION_TAG:
            _, adapter, duration = abi_decode(["string", "address", "uint256"], id_data)
            days, rest = divmod(duration, SECONDS_PER_DAY)
            term = f"{days} days" if rest == 0 else f"{duration} seconds"
            return f"Midnight credit with {term} or more to maturity on adapter {_address_link(adapter, chain)}"
        if tag == MIDNIGHT_FAMILY_TAG:
            _, collaterals, rcf_threshold, liquidator_gate, enter_gate = abi_decode(MIDNIGHT_FAMILY_TYPES, id_data)
            listed = ", ".join(
                f"{_token_link(token, chain)} (lltv {lltv / WAD * 100:.2f}%)" for token, lltv, _, _ in collaterals
            )
            gates = "".join(
                f", {name} {_address_link(gate, chain)}"
                for name, gate in (("liquidator gate", liquidator_gate), ("enter gate", enter_gate))
                if int(gate, 16) != 0
            )
            return f"Midnight market family with collateral {listed}; RCF threshold {rcf_threshold}{gates}"
    except _ID_DATA_ERRORS:
        return None
    return None


def _format_cap_value(
    new_cap: int,
    *,
    is_relative: bool,
    decimals: int | None = None,
    symbol: str | None = None,
) -> str:
    """Render a cap value.

    Relative caps (``increaseRelativeCap``) are WAD-scaled ratios of the vault's
    total assets (``1e18`` = 100%), so they render as a percentage. Absolute caps
    are token amounts and render with the asset's decimals/symbol when known.
    """
    if is_relative:
        return _format_wad_pct(new_cap)
    if new_cap >= UNCAPPED:
        return "unlimited"
    return _format_cap_amount(new_cap, decimals, symbol)


def _format_cap_change(
    id_data: bytes,
    new_cap: int,
    chain: Chain | None = None,
    *,
    is_relative: bool = False,
    asset_decimals: int | None = None,
    asset_symbol: str | None = None,
) -> str:
    market_params_type = "(address,address,address,address,uint256)"
    if chain is not None:
        try:
            tag, _adapter, market_params = abi_decode(["string", "address", market_params_type], id_data)
        except Exception:
            tag = None
        else:
            if tag == "this/marketParams":
                loan, collateral, oracle, irm, lltv = market_params
                market_id = _market_id_from_params(loan, collateral, oracle, irm, lltv)
                metadata = fetch_market_metadata(market_id, chain)
                if metadata:
                    cap = _format_cap_value(
                        new_cap,
                        is_relative=is_relative,
                        decimals=metadata["loan_decimals"],
                        symbol=metadata["loan_symbol"],
                    )
                    return f"market [{metadata['name']}]({get_market_url(market_id, chain)}) → cap {cap}"

    # Fallback path (collateralToken / adapter id, or missing market metadata).
    # Every V2 cap — whatever the id it is keyed by — limits the vault's own
    # allocation, so it is denominated in the vault's asset rather than in the
    # collateral token the id names. Without that asset we can only show the raw
    # integer, which reads as a nonsense number for a 6-decimal vault.
    cap = _format_cap_value(
        new_cap,
        is_relative=is_relative,
        decimals=asset_decimals,
        symbol=asset_symbol,
    )
    return f"{decode_id_data(id_data, chain)} → cap {cap}"


def _encode_market_params(loan: str, collateral: str, oracle: str, irm: str, lltv: int) -> bytes:
    """Re-encode MarketParams in the canonical Morpho Blue form for hashing."""
    from eth_abi import encode as abi_encode

    return abi_encode(
        ["address", "address", "address", "address", "uint256"],
        [loan, collateral, oracle, irm, lltv],
    )


def _format_args(  # noqa: PLR0911,PLR0912
    sig: str,
    args: tuple[Any, ...],
    chain: Chain | None = None,
    *,
    asset_decimals: int | None = None,
    asset_symbol: str | None = None,
) -> str:
    """Render a decoded argument tuple per signature."""
    name = _function_name(sig)

    if name in ("addAdapter", "removeAdapter"):
        return _address_link(args[0], chain)
    if name == "setIsAllocator":
        addr, flag = args
        return f"{_format_address(addr)} = {bool(flag)}"
    if name in (
        "setReceiveSharesGate",
        "setSendSharesGate",
        "setReceiveAssetsGate",
        "setSendAssetsGate",
        "setAdapterRegistry",
    ):
        addr = args[0]
        zero = "0x" + "00" * 20
        if addr.lower() == zero:
            return "disable (0x0)"
        return _format_address(addr)
    if name in ("increaseAbsoluteCap", "increaseRelativeCap"):
        id_data, new_cap = args
        return _format_cap_change(
            id_data,
            new_cap,
            chain,
            is_relative=(name == "increaseRelativeCap"),
            asset_decimals=asset_decimals,
            asset_symbol=asset_symbol,
        )
    if name in ("increaseTimelock", "decreaseTimelock"):
        sel_bytes, duration = args
        return f"{_resolve_inner_selector(sel_bytes)} → {duration}s"
    if name == "abdicate":
        return f"{_resolve_inner_selector(args[0])} (irreversibly disabled)"
    if name in ("setPerformanceFee", "setManagementFee"):
        return f"new fee {_format_wad_pct(args[0])}"
    if name in ("setPerformanceFeeRecipient", "setManagementFeeRecipient"):
        return f"recipient {_format_address(args[0])}"
    if name == "setForceDeallocatePenalty":
        adapter, penalty = args
        return f"adapter {_format_address(adapter)} → penalty {_format_wad_pct(penalty)}"
    if name == "setSkimRecipient":
        return f"recipient {_format_address(args[0])}"
    if name == "burnShares":
        market_id = args[0]
        if isinstance(market_id, (bytes, bytearray)):
            market_id = "0x" + market_id.hex()
        return f"market {market_id}"
    return ", ".join(repr(a) for a in args)


def _arg_types(sig: str) -> list[str]:
    """Extract the argument list from a solidity signature."""
    inner = sig[sig.index("(") + 1 : sig.rindex(")")]
    if not inner:
        return []
    return [t.strip() for t in inner.split(",")]


def decode_submit(
    data: bytes,
    chain: Chain | None = None,
    *,
    asset_decimals: int | None = None,
    asset_symbol: str | None = None,
) -> str:
    """Render a Submit/Accept/Revoke ``data`` payload as a function call string.

    ``asset_decimals`` / ``asset_symbol`` describe the submitting vault's own
    asset. They denominate absolute caps whose id is not a market (e.g. a
    ``collateralToken`` id), which otherwise render as a raw integer.

    Falls back to a Sourcify 4byte lookup for unknown selectors so we never
    crash on novel selectors.
    """
    if len(data) < 4:
        return f"<malformed data 0x{data.hex()}>"
    sel = _selector_hex(data)
    sig = SELECTOR_TO_SIG.get(sel)
    if sig is None:
        # Unknown selector — try the global 4byte database, but we won't be able
        # to ABI-decode the args without the signature, so return just the name.
        fallback = resolve_selector("0x" + sel)
        if fallback:
            return f"{_function_name(fallback)}(<undecoded args 0x{data[4:].hex()}>)"
        return f"<unknown selector 0x{sel}> data 0x{data.hex()}"

    types = _arg_types(sig)
    try:
        args = abi_decode(types, data[4:])
    except Exception as e:
        logger.warning("Failed to ABI-decode %s payload: %s", sig, e)
        return f"{_function_name(sig)}(<undecoded args 0x{data[4:].hex()}>)"

    formatted = _format_args(sig, args, chain, asset_decimals=asset_decimals, asset_symbol=asset_symbol)
    return f"{_function_name(sig)}({formatted})"


def decode_call(data: bytes) -> tuple[str, tuple[Any, ...]] | None:
    """ABI-decode a known timelocked call into ``(function name, args)``, or None.

    Unlike ``decode_submit`` this returns raw arguments, so callers can make
    severity decisions (e.g. which adapter a ``removeAdapter`` targets).
    """
    if len(data) < 4:
        return None
    sig = SELECTOR_TO_SIG.get(_selector_hex(data))
    if sig is None:
        return None
    try:
        args = abi_decode(_arg_types(sig), data[4:])
    except Exception:
        return None
    return _function_name(sig), tuple(args)


def selector_of(sig: str) -> bytes:
    """Return the 4-byte selector for a solidity signature."""
    return bytes(Web3.keccak(text=sig)[:4])


def submit_data_key(data: bytes) -> str:
    """Stable cache key derived from Submit ``data`` (keccak hex, no 0x prefix)."""
    return bytes(Web3.keccak(data)).hex().lower()


def selector_function_name(selector_bytes: bytes) -> Optional[str]:
    """Reverse-resolve a 4-byte selector to its function name, or None."""
    sig = SELECTOR_TO_SIG.get(bytes(selector_bytes).hex().lower())
    return _function_name(sig) if sig else None
