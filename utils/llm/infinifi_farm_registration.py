"""Read the current funding, limits, and deposit routes of farms being registered."""

from dataclasses import dataclass

from eth_utils import to_checksum_address

from utils.erc20_metadata import ERC20Metadata, fetch_erc20_metadata
from utils.eth_view import call_view
from utils.formatting import format_asset_amount
from utils.llm.yearn_v3_context import MAX_UINT256, YearnV3VaultContext, read_yearn_v3_vault_context
from utils.logger import get_logger
from utils.web3_wrapper import Web3Client

logger = get_logger("utils.llm.infinifi_farm_registration")

# Stated once per prompt, however many farms one addFarms registers.
REGISTRATION_SEMANTICS = (
    "FarmRegistry.addFarms only registers farms; the registration itself moves no funds. Summarize the verified "
    "deposit destination, practical caps and existing funding of each registered farm in the short summary. These "
    "readings describe current state and cannot establish past seed deposits or future allocation sizes. A MATURITY "
    "farm's duration()/maturity terms are given separately with the farm type."
)


def _amount(raw: int, asset: ERC20Metadata | None) -> str:
    """Format confirmed token units, preserving raw units when decimals are unavailable."""
    if raw == MAX_UINT256:
        return "unlimited (max uint256)"
    return format_asset_amount(raw, asset.decimals, asset.symbol) if asset else f"{raw:,} raw units"


def _limit(raw: int, asset: ERC20Metadata | None, supply: int | None) -> str:
    """Format a cap or capacity, naming one above the asset's whole supply as effectively unlimited.

    Args:
        raw: The limit in token units.
        asset: Token metadata, when readable.
        supply: The asset's ``totalSupply()``, when readable.

    Returns:
        The formatted limit; a placeholder such as ``10**29`` USDC reads as unlimited, not as a huge number.
    """
    if raw != MAX_UINT256 and supply and raw > supply:
        symbol = asset.symbol if asset else "asset"
        return f"effectively unlimited (above the entire {symbol} supply)"
    return _amount(raw, asset)


def _address(value: object) -> str | None:
    """Convert a decoded nonzero address to checksum form."""
    return to_checksum_address(value) if isinstance(value, str) and int(value, 16) else None


@dataclass(frozen=True)
class StrategyRoute:
    """A Yearn strategy's available capacity and reported downstream venue."""

    strategy: str
    capacity: int | None
    destination: str | None = None
    destination_name: str | None = None
    collateral: str | None = None
    collateral_symbol: str | None = None
    psm_wrapper: str | None = None
    lender_cap: int | None = None

    def describe(self, asset: ERC20Metadata | None, supply: int | None = None) -> str:
        """Describe only the routing and capacity supported by the reads.

        Args:
            asset: The vault asset's metadata, when readable.
            supply: The asset's total supply, to name placeholder limits as unlimited.

        Returns:
            Sentences joined by periods; empty when nothing was readable.
        """
        parts = []
        if self.destination:
            name = f"{self.destination_name} " if self.destination_name else ""
            parts.append(f"downstream destination {name}{self.destination}")
        if self.psm_wrapper:
            parts.append(f"conversion through LitePSM wrapper {self.psm_wrapper}")
        if self.collateral:
            name = f"{self.collateral_symbol} " if self.collateral_symbol else ""
            parts.append(f"lending collateral {name}{self.collateral}")
        if self.lender_cap is not None:
            parts.append(f"downstream lender deposit cap {_limit(self.lender_cap, asset, supply)}")
        if self.capacity is not None:
            parts.append(f"current room for this vault (strategy maxDeposit) {_limit(self.capacity, asset, supply)}")
        return ". ".join(parts)


@dataclass(frozen=True)
class FarmRegistrationContext:
    """State read before a FarmRegistry.addFarms call."""

    farm: str
    asset: str
    asset_meta: ERC20Metadata | None
    cap: int | None
    assets: int | None
    idle: int | None
    vault: str | None
    vault_meta: ERC20Metadata | None = None
    vault_assets: int | None = None
    vault_room: int | None = None
    yearn_vault: YearnV3VaultContext | None = None
    routes: tuple[StrategyRoute, ...] = ()
    # The asset's totalSupply(): a limit above it is a placeholder, not a cap.
    asset_supply: int | None = None

    @property
    def addresses(self) -> list[str]:
        """Addresses introduced for report links."""
        addresses = [self.farm, self.asset]
        if self.vault:
            addresses.append(self.vault)
        for route in self.routes:
            addresses.extend(a for a in (route.strategy, route.destination, route.collateral, route.psm_wrapper) if a)
        return addresses

    @property
    def labels(self) -> dict[str, str]:
        """Token, vault, and strategy names backed by on-chain reads."""
        labels = self.yearn_vault.labels if self.yearn_vault else {}
        if self.asset_meta:
            labels[self.asset] = self.asset_meta.symbol
        if self.vault and self.vault_meta:
            labels[self.vault] = self.vault_meta.name or self.vault_meta.symbol
        for route in self.routes:
            if route.destination and route.destination_name:
                labels[route.destination] = route.destination_name
            if route.collateral and route.collateral_symbol:
                labels[route.collateral] = route.collateral_symbol
            if route.psm_wrapper:
                # The wrapper has no name(); the strategy's LITE_PSM_WRAPPER() getter identifies it.
                labels[route.psm_wrapper] = "LitePSM wrapper"
        return labels

    def prompt_line(self) -> str:
        """Render the registration facts read for this farm."""
        token = f"{self.asset_meta.symbol} ({self.asset})" if self.asset_meta else self.asset
        lines = [f"FarmRegistry.addFarms registers {self.farm} for {token}."]
        if self.cap is not None:
            lines.append(f"Farm cap = {self._limit(self.cap)}.")
        for label, amount in (("Farm reported assets", self.assets), ("Farm idle balance", self.idle)):
            if amount is not None:
                lines.append(f"{label} = {_amount(amount, self.asset_meta)}.")
        if self.vault:
            name = f"{self.vault_meta.name or self.vault_meta.symbol} " if self.vault_meta else ""
            lines.append(f"Farm vault() points to {name}{self.vault}.")
        if self.vault_assets is not None:
            lines.append(f"Destination vault totalAssets = {_amount(self.vault_assets, self.asset_meta)}.")
        if self.vault_room is not None:
            lines.append(f"Destination vault current maxDeposit for the farm = {self._limit(self.vault_room)}.")
        vault = self.yearn_vault
        if vault:
            lines.extend(self._yearn_lines(vault))
        return "\n".join(lines)

    def _limit(self, raw: int) -> str:
        """Format a cap in the farm asset, naming placeholder values as effectively unlimited."""
        return _limit(raw, self.asset_meta, self.asset_supply)

    def _yearn_lines(self, vault: YearnV3VaultContext) -> list[str]:
        """Describe the Yearn V3 destination's limits, deposit route and queue strategies.

        Args:
            vault: The destination vault's state.

        Returns:
            Prompt lines; a shut-down vault gets no deposit route, since deposits into it revert.
        """
        lines = []
        if vault.deposit_limit == MAX_UINT256:
            # A deposit_limit_module requires deposit_limit at max uint256 and then sets the real cap.
            lines.append(
                "Yearn vault deposit_limit is max uint256, its value whenever a deposit_limit_module sets the cap; "
                "do not call the vault uncapped: the vault's maxDeposit is the effective limit."
            )
        elif vault.deposit_limit is not None:
            lines.append(f"Yearn vault configured deposit limit = {self._limit(vault.deposit_limit)}.")
        if vault.is_shutdown:
            lines.append("Yearn vault is SHUT DOWN: deposits into it revert.")
        elif vault.auto_allocate and vault.default_queue:
            first = vault.default_queue[0]
            lines.append(
                f"Yearn auto_allocate is enabled. Deposits go to first strategy {first.display} "
                f"({first.address}), subject to its max debt, maxDeposit and the vault's minimum idle. "
                "Any remainder stays idle."
            )
        elif vault.auto_allocate is False:
            lines.append("Yearn auto_allocate is disabled. Deposits stay idle until a debt allocation.")
        for strategy, route in zip(vault.default_queue, self.routes, strict=True):
            line = (
                f"Yearn queue strategy {strategy.display} ({strategy.address}) has current debt "
                f"{vault.amount(strategy.current_debt)} and configured max debt {self._limit(strategy.max_debt)}."
            )
            if details := route.describe(self.asset_meta, self.asset_supply):
                line += f" {details}."
            lines.append(line)
        return lines


def _strategy_route(client: Web3Client, strategy: str, vault: str, asset: str) -> StrategyRoute:
    """Read strategy capacity and recognize named downstream vault or lender getters.

    The getters are probed one by one: most strategies lack some of them, and a revert
    must only drop that one fact.

    Args:
        client: Chain client to read through.
        strategy: Strategy in the destination vault's default queue.
        vault: The Yearn V3 vault, the depositor whose room ``maxDeposit`` measures.
        asset: The farm's asset; a lender cap is reported only in this unit.

    Returns:
        The strategy's capacity and whatever downstream venue its getters expose.
    """
    capacity = call_view(client, strategy, "maxDeposit(address)", "uint256", (vault,))
    lender = _address(call_view(client, strategy, "LENDER()", "address"))
    destination = lender or _address(call_view(client, strategy, "VAULT()", "address"))
    name = call_view(client, destination, "name()", "string") if destination else None
    collateral = _address(call_view(client, strategy, "COLLATERAL()", "address")) if lender else None
    collateral_symbol = call_view(client, collateral, "symbol()", "string") if collateral else None
    lender_cap = None
    if lender and _address(call_view(client, lender, "asset()", "address")) == asset:
        lender_cap = call_view(client, lender, "depositLimit()", "uint256")
    wrapper = (
        _address(call_view(client, strategy, "LITE_PSM_WRAPPER()", "address")) if destination and not lender else None
    )
    return StrategyRoute(
        strategy=strategy,
        capacity=capacity if isinstance(capacity, int) else None,
        destination=destination,
        destination_name=name if isinstance(name, str) else None,
        collateral=collateral,
        collateral_symbol=collateral_symbol if isinstance(collateral_symbol, str) else None,
        psm_wrapper=wrapper,
        lender_cap=lender_cap if isinstance(lender_cap, int) else None,
    )


def read_farm_registration(client: Web3Client, chain_id: int, farm: str) -> FarmRegistrationContext | None:
    """Resolve farm state and look through compatible ERC-4626 deposit destinations.

    Args:
        client: Chain client to read through.
        chain_id: Chain the farm is on.
        farm: Farm being registered.

    Returns:
        The farm's current funding, caps and deposit route, or None when ``assetToken()``
        is unreadable (not an InfiniFi farm).
    """
    asset = _address(call_view(client, farm, "assetToken()", "address"))
    if asset is None:
        return None
    meta = fetch_erc20_metadata(chain_id, asset)
    cap = call_view(client, farm, "cap()", "uint256")
    assets = call_view(client, farm, "assets()", "uint256")
    idle = call_view(client, asset, "balanceOf(address)", "uint256", (farm,))
    supply = call_view(client, asset, "totalSupply()", "uint256")
    vault = _address(call_view(client, farm, "vault()", "address"))
    vault_meta = None
    vault_assets = vault_room = None
    yearn = None
    routes = ()
    if vault and _address(call_view(client, vault, "asset()", "address")) == asset:
        vault_meta = fetch_erc20_metadata(chain_id, vault)
        vault_assets = call_view(client, vault, "totalAssets()", "uint256")
        vault_room = call_view(client, vault, "maxDeposit(address)", "uint256", (farm,))
        try:
            # Returns None for any vault that is not Yearn V3; its batch reads apiVersion() itself.
            yearn = read_yearn_v3_vault_context(chain_id, vault, [])
        except Exception as error:  # noqa: BLE001 - retain the farm and vault reads if strategy enrichment fails
            logger.info("Yearn strategy context unavailable for InfiniFi farm %s: %s", farm, error)
        if yearn:
            routes = tuple(_strategy_route(client, strategy.address, vault, asset) for strategy in yearn.default_queue)
    return FarmRegistrationContext(
        farm=farm,
        asset=asset,
        asset_meta=meta,
        cap=cap if isinstance(cap, int) else None,
        assets=assets if isinstance(assets, int) else None,
        idle=idle if isinstance(idle, int) else None,
        vault=vault,
        vault_meta=vault_meta,
        vault_assets=vault_assets if isinstance(vault_assets, int) else None,
        vault_room=vault_room if isinstance(vault_room, int) else None,
        yearn_vault=yearn,
        routes=routes,
        asset_supply=supply if isinstance(supply, int) else None,
    )
