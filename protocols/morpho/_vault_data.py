"""Vault V1 and V2 state and allocations from the Morpho Read API."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from eth_abi import decode as abi_decode
from eth_abi.exceptions import DecodingError

from protocols.morpho._market_data import PricedToken, price_vault_asset
from protocols.morpho._read_api import MorphoApiError, get_object, require_int, require_key, selector
from protocols.morpho.config import VaultConfig
from utils.chains import Chain


class AdapterKind(StrEnum):
    """Vault V2 adapter implementations, as the Read API names them."""

    MARKET_V1 = "morpho_market_v1"
    MARKET_V1_V2 = "morpho_market_v1_v2"
    VAULT_V1 = "morpho_vault_v1"
    VAULT_V2 = "morpho_vault_v2"
    MIDNIGHT = "midnight"


# Adapters that supply to Morpho Blue markets and have their own ``burnShares`` timelock.
MARKET_ADAPTER_KINDS = frozenset({AdapterKind.MARKET_V1, AdapterKind.MARKET_V1_V2})

# Leading string of a Midnight market family's cap ``idData``, followed by the
# collateral parameters, RCF threshold, liquidator gate and enter gate.
MIDNIGHT_FAMILY_TAG = "collateralParams/rcfThreshold/liquidatorGate/enterGate"
MIDNIGHT_FAMILY_TYPES = ["string", "(address,uint256,uint256,address)[]", "uint256", "address", "address"]


@dataclass(frozen=True)
class V1Allocation:
    """One market's allocation in a Vault V1, in raw units of the vault's asset."""

    market_id: str  # lowercase
    supply_assets: int
    supply_cap: int
    in_withdraw_queue: bool
    has_pending_change: bool  # a submitted cap increase or market removal


@dataclass(frozen=True)
class V1Vault:
    """State and allocations of one configured Vault V1, in raw units of its asset."""

    config: VaultConfig
    chain: Chain
    asset: PricedToken
    total_assets: int
    withdrawable_assets: int
    allocations: tuple[V1Allocation, ...]

    @property
    def total_assets_usd(self) -> float:
        """Vault TVL in USD."""
        return self.asset.usd(self.total_assets)

    @property
    def label(self) -> str:
        """Vault name and chain, for logs and errors."""
        return f"{self.config.name} on {self.chain.name}"


@dataclass(frozen=True)
class V2MarketPosition:
    """An adapter's supply to one Morpho Blue market, or None when the API cannot value it."""

    market_id: str  # lowercase
    supply_assets: int | None


@dataclass(frozen=True)
class V2Adapter:
    """One Vault V2 adapter with what it holds, in raw units of the vault's asset."""

    address: str
    raw_kind: str
    real_assets: int | None  # None when the API cannot value the adapter
    positions: tuple[V2MarketPosition, ...]

    @property
    def kind(self) -> AdapterKind:
        """Return the adapter's implementation.

        Raises:
            MorphoApiError: On a kind this code does not know, whose checks it would
                otherwise skip without a trace.
        """
        try:
            return AdapterKind(self.raw_kind)
        except ValueError as exc:
            raise MorphoApiError(f"adapter {self.address} has unsupported kind {self.raw_kind!r}") from exc


@dataclass(frozen=True)
class MidnightCollateral:
    """One collateral a Midnight market accepts, with the parameters fixed at its creation."""

    token: str  # lowercase
    lltv: int  # WAD
    liquidation_cursor: int  # WAD
    oracle: str  # lowercase


@dataclass(frozen=True)
class MidnightFamily:
    """Midnight markets a vault has a cap for: the same collaterals and gates, at any maturity.

    The vault caps a family, not a market, so one cap covers each new maturity. Amounts
    are raw units of the vault's asset.
    """

    cap_id: str  # lowercase
    collaterals: tuple[MidnightCollateral, ...]
    rcf_threshold: int
    liquidator_gate: str  # lowercase
    enter_gate: str  # lowercase
    allocated_assets: int  # what the vault's accounting holds in the family
    absolute_cap: int
    relative_cap_wad: int  # share of the vault's assets, WAD

    @property
    def is_enabled(self) -> bool:
        """Whether the vault can buy credit in the family: either cap at zero blocks every purchase."""
        return self.absolute_cap > 0 and self.relative_cap_wad > 0


@dataclass(frozen=True)
class V2Allocations:
    """A Vault V2's adapters and the Midnight market families it has caps for."""

    adapters: tuple[V2Adapter, ...]
    midnight_families: tuple[MidnightFamily, ...]


def fetch_v1_allocations(chain: Chain, vault_address: str) -> tuple[V1Allocation, ...]:
    """Fetch every market with a current or pending relationship to a Vault V1."""
    context = f"allocations of vault {vault_address} on {chain.name}"
    data = get_object(f"/v0/vaults-v1/{selector(chain, vault_address)}/allocations", context)
    allocations = []
    for row in _require_rows(data, "allocations", context):
        pending = require_key(row, "pending", context)
        allocations.append(
            V1Allocation(
                market_id=require_key(row, "market_id", context).lower(),
                supply_assets=require_int(row, "supply_assets", context),
                supply_cap=require_int(row, "supply_cap", context),
                in_withdraw_queue=require_key(row, "withdraw_queue_index", context) is not None,
                has_pending_change=any(
                    require_key(pending, change, context) is not None for change in ("supply_cap", "removal")
                ),
            )
        )
    return tuple(allocations)


def fetch_v1_vault(chain: Chain, config: VaultConfig) -> V1Vault:
    """Fetch state, allocations, and asset price of a Vault V1."""
    context = f"vault {config.address} on {chain.name}"
    path = f"/v0/vaults-v1/{selector(chain, config.address)}"
    asset = price_vault_asset(chain, get_object(path, context), context)
    state = get_object(f"{path}/state", f"state of {context}")
    return V1Vault(
        config=config,
        chain=chain,
        asset=asset,
        total_assets=require_int(state, "total_assets", context),
        withdrawable_assets=require_int(state, "withdrawable_assets", context),
        allocations=fetch_v1_allocations(chain, config.address),
    )


def fetch_v2_config(chain: Chain, vault_address: str) -> dict[str, Any]:
    """Fetch a Vault V2's roles, asset, and liquidity adapter."""
    return get_object(f"/v0/vaults-v2/{selector(chain, vault_address)}", f"vault V2 {vault_address} on {chain.name}")


def fetch_v2_state(chain: Chain, vault_address: str) -> dict[str, Any]:
    """Fetch a Vault V2's totals. This route is v1: its v0 path does not exist."""
    context = f"state of vault V2 {vault_address} on {chain.name}"
    return get_object(f"/v1/vaults-v2/{selector(chain, vault_address)}/state", context)


def fetch_v2_adapters(chain: Chain, vault_address: str) -> tuple[V2Adapter, ...]:
    """Fetch a Vault V2's adapters with the assets they hold.

    Raises:
        MorphoApiError: If the adapter list is absent, which is not the same as empty.
    """
    context = f"allocations of vault V2 {vault_address} on {chain.name}"
    data = get_object(f"/v0/vaults-v2/{selector(chain, vault_address)}/allocations", context)
    return tuple(_parse_adapter(row, context) for row in _require_rows(data, "allocations", context))


def fetch_v2_allocations(chain: Chain, vault_address: str) -> V2Allocations:
    """Fetch a Vault V2's adapters and, if one is a Midnight adapter, its market family caps.

    The family caps are not tied to an adapter, so the API lists them apart, as
    ``unscoped_caps``. They are read only for a vault with a Midnight adapter.

    Raises:
        MorphoApiError: If the adapter list is absent, or a vault with a Midnight adapter
            has no ``unscoped_caps`` or a family cap that cannot be decoded.
    """
    context = f"allocations of vault V2 {vault_address} on {chain.name}"
    data = get_object(f"/v0/vaults-v2/{selector(chain, vault_address)}/allocations", context)
    adapters = tuple(_parse_adapter(row, context) for row in _require_rows(data, "allocations", context))
    families: tuple[MidnightFamily, ...] = ()
    if any(adapter.kind == AdapterKind.MIDNIGHT for adapter in adapters):
        caps = _require_rows(data, "unscoped_caps", context)
        families = tuple(family for cap in caps if (family := _parse_midnight_family(cap, context)) is not None)
    return V2Allocations(adapters=adapters, midnight_families=families)


def _parse_midnight_family(cap: dict[str, Any], context: str) -> MidnightFamily | None:
    """Return the Midnight family a cap is for, or None when the cap is of another kind.

    Raises:
        MorphoApiError: If the cap's data is absent or not hex, or is a family's but cannot
            be decoded. Its kind is then unknown, and skipping a family would score its
            credit at the tier of the others.
    """
    cap_data = require_key(cap, "cap_data", context)
    try:
        id_data = bytes.fromhex(str(cap_data).removeprefix("0x"))
    except ValueError as exc:
        raise MorphoApiError(f"Morpho API returned cap_data={cap_data!r} fetching {context}") from exc
    try:
        (tag,) = abi_decode(["string"], id_data)
    except DecodingError, OverflowError, ValueError:
        # Not every cap's idData starts with a string.
        return None
    if tag != MIDNIGHT_FAMILY_TAG:
        return None
    try:
        _, collaterals, rcf_threshold, liquidator_gate, enter_gate = abi_decode(MIDNIGHT_FAMILY_TYPES, id_data)
    except (DecodingError, OverflowError, ValueError) as exc:
        raise MorphoApiError(f"Midnight family cap {cap_data} cannot be decoded fetching {context}") from exc
    return MidnightFamily(
        cap_id=require_key(cap, "cap_id", context).lower(),
        collaterals=tuple(
            MidnightCollateral(token.lower(), int(lltv), int(cursor), oracle.lower())
            for token, lltv, cursor, oracle in collaterals
        ),
        rcf_threshold=int(rcf_threshold),
        liquidator_gate=liquidator_gate.lower(),
        enter_gate=enter_gate.lower(),
        allocated_assets=require_int(cap, "allocated_assets", context),
        absolute_cap=require_int(cap, "absolute_cap", context),
        relative_cap_wad=require_int(cap, "relative_cap_wad", context),
    )


def _parse_adapter(row: dict[str, Any], context: str) -> V2Adapter:
    real_assets = None
    positions = []
    for cap in _require_rows(row, "caps", context):
        cap_type = require_key(cap, "cap_type", context)
        # real_assets exists only on the adapter-level cap. allocated_assets is no
        # substitute for it: it leaves out interest and losses since the last allocation.
        if cap_type == "adapter" and require_key(cap, "real_assets", context) is not None:
            real_assets = require_int(cap, "real_assets", context)
        elif cap_type == "market_v1":
            positions.append(_parse_position(cap, context))
    return V2Adapter(
        address=require_key(row, "adapter_address", context),
        raw_kind=require_key(row, "adapter_kind", context),
        real_assets=real_assets,
        positions=tuple(positions),
    )


def _parse_position(cap: dict[str, Any], context: str) -> V2MarketPosition:
    supply = None
    if require_key(cap, "expected_supply_assets", context) is not None:
        # Zero can also mean the API's accrual state predates the position;
        # allocated_assets is then the documented estimate.
        supply = require_int(cap, "expected_supply_assets", context) or require_int(cap, "allocated_assets", context)
    return V2MarketPosition(market_id=require_key(cap, "market_id", context).lower(), supply_assets=supply)


def _require_rows(data: dict[str, Any], key: str, context: str) -> list[dict[str, Any]]:
    rows = require_key(data, key, context)
    if not isinstance(rows, list):
        raise MorphoApiError(f"Morpho API returned {key}={rows!r} fetching {context}")
    return rows
