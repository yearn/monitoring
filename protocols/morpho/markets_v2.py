"""Morpho VaultV2 markets / allocation / risk monitor.

Reads each configured V2 vault from the Morpho Read API (TVL, liquidity adapter,
market adapter positions). Bad debt is calculated from borrow positions and the
market oracle's on-chain price, see ``_positions.py``.

Applies the shared [risk.py](./risk.py) policy against the vault's supply to each
market. Withdrawable liquidity is derived from the vault's active liquidity
adapter: idle assets plus the vault's position in the adapter's market, capped by
that market's free cash, checked against ``V2_LIQUIDITY_THRESHOLD`` for every
monitored vault (YV-collateral vaults also get the coverage check in
``markets.py``).

Bad debt of the Midnight markets a vault can buy (its family caps), or holds credit
in, is checked whether or not the vault holds any: see ``_midnight.py``.

A Midnight adapter lends at a fixed rate outside Morpho Blue, so it has no market
for the Blue checks. Its credit is split by market family and scored with the tier
of the variable-rate market that has the same collateral (see
``get_midnight_risk_level``). It counts toward the vault's total assets and is not
withdrawable before maturity.

A vault, market, or chain that cannot be read does not stop the other checks: the
run raises once they are done.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from web3 import Web3

from protocols.morpho import _midnight
from protocols.morpho._market_data import (
    MarketConfigs,
    PricedToken,
    fetch_asset_metadata,
    fetch_market_state,
    fetch_markets,
    format_market_link,
    price_vault_asset,
    take_metadata_failures,
)
from protocols.morpho._parallel import load_chains, read_parallel
from protocols.morpho._positions import BadDebt, load_bad_debt
from protocols.morpho._read_api import MorphoApiError, guard, require_int, require_key
from protocols.morpho._shared import (
    PROTOCOL,
    FailureLog,
    MorphoV2MonitoringError,
    format_low_liquidity_message,
    get_vault_url,
)
from protocols.morpho._vault_data import (
    MARKET_ADAPTER_KINDS,
    AdapterKind,
    MidnightFamily,
    V2Adapter,
    fetch_v2_allocations,
    fetch_v2_config,
    fetch_v2_state,
)
from protocols.morpho.config import VAULTS_V2_BY_CHAIN, VaultConfig
from protocols.morpho.risk import (
    MAX_RISK_THRESHOLDS,
    MIN_BAD_DEBT_POSITION_USD,
    MIN_VAULT_ASSETS_USD,
    V2_LIQUIDITY_THRESHOLD,
    assess_exposure,
    get_market_risk_level,
    get_midnight_risk_level,
    is_low_liquidity,
)
from utils.alert import Alert, AlertSeverity, send_alert
from utils.chains import Chain
from utils.logger import get_logger
from utils.telegram import TelegramError

logger = get_logger("morpho.markets_v2")


@dataclass(frozen=True)
class LiquidityMarket:
    """Morpho Blue market the vault's liquidity adapter withdraws from."""

    market_id: str
    available_usd: float
    utilization: float
    vault_supply_usd: float

    @property
    def withdrawable_usd(self) -> float:
        """Vault supply the adapter can pull now: capped by the market's free cash."""
        return min(self.vault_supply_usd, self.available_usd)


@dataclass(frozen=True)
class FixedRateExposure:
    """The vault's credit in one Midnight market family, with the family's risk tier."""

    label: str
    usd: float
    risk_level: int
    # The family's cap id, lowercase: what identifies it. The label is for display, and
    # families that differ only in their LLTVs, RCF threshold or gates share one.
    # None for credit that no family accounts for.
    cap_id: Optional[str] = None


@dataclass
class V2Vault:
    """Yearn-curated V2 vault declared in ``VAULTS_V2_BY_CHAIN``.

    Every USD amount is a raw amount of the vault's asset at one price, so ratios
    between them do not depend on the price.
    """

    name: str
    address: str
    chain: Chain
    asset: PricedToken
    risk_level: int
    total_assets_usd: float = 0.0
    idle_assets_usd: float = 0.0
    liquidity_adapter: Optional[str] = None
    liquidity_market: Optional[LiquidityMarket] = None
    # market_id (lowercase) -> vault supply USD across its market adapters
    market_allocations_usd: Dict[str, float] = field(default_factory=dict)
    # Credit held through Midnight adapters, locked until maturity, and its split by
    # market family. The split adds up to ``fixed_rate_usd``.
    fixed_rate_usd: float = 0.0
    fixed_rate_exposures: tuple[FixedRateExposure, ...] = ()
    # The vault's Midnight adapters and the market families it has a cap for.
    midnight_adapters: tuple[str, ...] = ()
    midnight_families: tuple[MidnightFamily, ...] = ()
    # Midnight markets the adapters hold credit in, filled in by ``load_chain``.
    midnight_market_ids: set[str] = field(default_factory=set)

    @property
    def liquidity_usd(self) -> float:
        """Immediately withdrawable assets: idle first, then the liquidity adapter's market."""
        adapter_usd = self.liquidity_market.withdrawable_usd if self.liquidity_market else 0.0
        return self.idle_assets_usd + adapter_usd


@dataclass(frozen=True)
class MarketAssessment:
    """Risk contribution and optional alert lines for one Morpho market."""

    risk_score: float
    allocation_violation: Optional[str] = None
    bad_debt_alert: Optional[str] = None


# ----------------------------------------------------------------------------
# Vault state fetch
# ----------------------------------------------------------------------------


def load_v2_vault(chain: Chain, config: VaultConfig) -> V2Vault:
    """Load totals, liquidity adapter, and market allocations of one configured vault.

    Raises:
        MorphoApiError: If any part cannot be read or valued, or if the vault uses an
            adapter that is neither a Morpho Blue market adapter nor a Midnight adapter.
    """
    context = f"vault V2 {config.address} on {chain.name}"
    vault = fetch_v2_config(chain, config.address)
    state = fetch_v2_state(chain, config.address)
    allocations = fetch_v2_allocations(chain, config.address)
    adapters = allocations.adapters
    asset = price_vault_asset(chain, vault, context)
    credit = _fixed_rate_assets(adapters)
    liquidity_adapter = require_key(vault, "liquidity_adapter", context)
    return V2Vault(
        name=config.name,
        address=str(Web3.to_checksum_address(config.address)),
        chain=chain,
        asset=asset,
        risk_level=config.risk_level,
        total_assets_usd=asset.usd(require_int(state, "total_assets", context)),
        idle_assets_usd=asset.usd(require_int(state, "idle_assets", context)),
        liquidity_adapter=liquidity_adapter,
        liquidity_market=_load_liquidity_market(
            chain, asset, adapters, liquidity_adapter, require_key(vault, "liquidity_data", context)
        ),
        market_allocations_usd=_market_allocations_usd(asset, adapters),
        fixed_rate_usd=asset.usd(credit),
        fixed_rate_exposures=_fixed_rate_exposures(chain, asset, credit, allocations.midnight_families),
        midnight_adapters=tuple(a.address for a in adapters if a.kind == AdapterKind.MIDNIGHT),
        midnight_families=allocations.midnight_families,
    )


def _market_positions(adapter: V2Adapter) -> Dict[str, int]:
    """Return a market adapter's supply by market ID, in raw units.

    Raises:
        MorphoApiError: If the adapter does not supply to Morpho Blue markets, or a
            position has no value. Treating it as zero would hide its exposure.
    """
    if adapter.kind not in MARKET_ADAPTER_KINDS:
        raise MorphoApiError(f"adapter {adapter.address} of kind {adapter.kind} has no Morpho Blue markets to check")
    positions: Dict[str, int] = {}
    for position in adapter.positions:
        if position.supply_assets is None:
            raise MorphoApiError(
                f"Morpho API returned no expected_supply_assets for adapter {adapter.address} "
                f"in market {position.market_id}"
            )
        positions[position.market_id] = positions.get(position.market_id, 0) + position.supply_assets
    return positions


def _market_allocations_usd(asset: PricedToken, adapters: tuple[V2Adapter, ...]) -> Dict[str, float]:
    """Aggregate the vault's non-zero supply by market ID across its market adapters.

    A Midnight adapter is left out: it holds no Morpho Blue market, and
    ``_fixed_rate_usd`` values what it holds.

    Raises:
        MorphoApiError: On any other adapter that does not supply to Morpho Blue markets.
    """
    allocations: Dict[str, float] = {}
    for adapter in adapters:
        if adapter.kind == AdapterKind.MIDNIGHT:
            continue
        for market_id, supply in _market_positions(adapter).items():
            if supply > 0:
                allocations[market_id] = allocations.get(market_id, 0.0) + asset.usd(supply)
    return allocations


def _fixed_rate_assets(adapters: tuple[V2Adapter, ...]) -> int:
    """Return the credit the vault holds through its Midnight adapters, in raw asset units.

    Raises:
        MorphoApiError: If the API cannot value a Midnight adapter. Treating it as
            zero would hide its exposure.
    """
    total = 0
    for adapter in adapters:
        if adapter.kind != AdapterKind.MIDNIGHT:
            continue
        if adapter.real_assets is None:
            raise MorphoApiError(f"Morpho API returned no real_assets for Midnight adapter {adapter.address}")
        total += adapter.real_assets
    return total


def _family_label(chain: Chain, asset: PricedToken, family: MidnightFamily | _midnight.MidnightMarket) -> str:
    """Name a Midnight family by its collaterals, such as ``Midnight cbBTC/USDC``.

    The loan token is left out of the collaterals: posting it adds no risk.
    """
    loan = asset.token.address.lower()
    names = [_token_name(chain, c.token) for c in family.collaterals if c.token.lower() != loan]
    return f"Midnight {'+'.join(names) or asset.token.symbol}/{asset.token.symbol}"


def _token_name(chain: Chain, address: str) -> str:
    """Return a token's symbol, or its full checksummed address when Morpho cannot name it.

    A name is only for display, so a token the API does not know, or a failed
    request, must not stop the vault's checks. ``fetch_asset_metadata`` keeps a failed
    request for ``take_metadata_failures``, which fails the run after its checks.
    """
    metadata = fetch_asset_metadata(address, chain)
    symbol = metadata.get("symbol") if metadata else None
    # "?" is what ``fetch_token`` returns for a token the API lists without a symbol.
    return symbol if symbol and symbol != "?" else str(Web3.to_checksum_address(address))


def _fixed_rate_exposures(
    chain: Chain, asset: PricedToken, credit: int, families: tuple[MidnightFamily, ...]
) -> tuple[FixedRateExposure, ...]:
    """Split the vault's Midnight credit by market family, each with its risk tier.

    The adapters are valued as a whole (``real_assets``). The vault's accounting gives
    each family's share of that value: ``allocated_assets`` leaves out the interest
    earned since the last trade, so it is used as a weight, not as an amount.

    Args:
        chain: The vault's chain.
        asset: The vault's asset.
        credit: Value of the vault's Midnight adapters, in raw asset units.
        families: The vault's Midnight market family caps.

    Returns:
        One exposure per family the vault holds credit in. Credit that no family
        accounts for is one tier-5 exposure, like an unlisted market.
    """
    if credit == 0:
        return ()
    held = [family for family in families if family.allocated_assets > 0]
    allocated = sum(family.allocated_assets for family in held)
    if allocated == 0:
        return (FixedRateExposure("Midnight credit in no known market family", asset.usd(credit), 5),)
    return tuple(
        FixedRateExposure(
            label=_family_label(chain, asset, family),
            usd=asset.usd(credit * family.allocated_assets // allocated),
            risk_level=get_midnight_risk_level(chain, asset.token.address, (c.token for c in family.collaterals)),
            cap_id=family.cap_id,
        )
        for family in held
    )


def _load_liquidity_market(
    chain: Chain,
    asset: PricedToken,
    adapters: tuple[V2Adapter, ...],
    liquidity_adapter: Optional[str],
    liquidity_data: Optional[str],
) -> Optional[LiquidityMarket]:
    """Resolve the active liquidity adapter's market and the vault's position in it.

    ``liquidity_data`` is the ID of the market the adapter withdraws from.

    Returns None when no liquidity adapter is set (only idle assets are withdrawable).
    Raises if an adapter is set but it or its market cannot be resolved, since
    treating unknown liquidity as zero would page on a data gap.
    """
    if liquidity_adapter is None:
        return None
    adapter = next((a for a in adapters if a.address.lower() == liquidity_adapter.lower()), None)
    if adapter is None:
        raise MorphoApiError(f"liquidity adapter {liquidity_adapter} is missing from the vault's adapters")
    market_id = (liquidity_data or "").lower()
    positions = _market_positions(adapter)
    if market_id not in positions:
        raise MorphoApiError(f"liquidity adapter {liquidity_adapter} has no recognized market: {liquidity_data}")

    state = fetch_market_state(chain, market_id)
    return LiquidityMarket(
        market_id=market_id,
        available_usd=asset.usd(state.liquidity),
        utilization=state.utilization,
        vault_supply_usd=asset.usd(positions[market_id]),
    )


# ----------------------------------------------------------------------------
# Risk / allocation analysis
# ----------------------------------------------------------------------------


def _send_vault_alert(alert: Alert) -> Optional[str]:
    """Send one vault alert without letting a failed delivery skip the vault's other checks.

    ``send_telegram_message`` has already retried transient failures and marked the
    alert ``failed`` in alert history, so the failure is logged and returned for the
    caller to raise once every check has run.

    Returns:
        None when the alert was sent or skipped; otherwise the failure, labelled
        with the alert's first line.
    """
    try:
        send_alert(alert)
    except TelegramError as exc:
        headline = alert.message.split("\n", 1)[0]
        logger.exception("Failed to deliver Morpho V2 alert: %s", headline)
        return f"{headline}: {exc}"
    return None


def score_market_allocations(
    vault: V2Vault,
    markets: MarketConfigs,
    bad_debts: Dict[str, BadDebt],
) -> List[str]:
    """Score every market allocation on a vault and emit consolidated alerts.

    Args:
        vault: The vault to score.
        markets: Configuration of every allocated market. Idle markets carry no risk.
        bad_debts: Bad debt by market ID. A market is absent when the vault's position
            is negligible or the read failed; its allocation is scored all the same.

    Returns:
        Alerts that could not be delivered (see ``_send_vault_alert``).

    Raises:
        MorphoApiError: If a market's configuration is missing: idle funds would be
            scored as an unknown risk-5 market.
    """
    # TVL floor is enforced in load_vaults; empty allocations are a no-op.
    if not vault.market_allocations_usd and not vault.fixed_rate_exposures:
        return []

    total_risk_score = 0.0
    allocation_violations: list[str] = []
    bad_debt_alerts: list[str] = []

    for market_id, allocation_usd in vault.market_allocations_usd.items():
        if markets[market_id].is_idle:
            continue
        assessment = _assess_market(vault, market_id, allocation_usd, bad_debts.get(market_id))
        total_risk_score += assessment.risk_score
        if assessment.allocation_violation is not None:
            allocation_violations.append(assessment.allocation_violation)
        if assessment.bad_debt_alert is not None:
            bad_debt_alerts.append(assessment.bad_debt_alert)

    # Midnight credit is scored like a market of its collateral's tier.
    for exposure in vault.fixed_rate_exposures:
        scored = assess_exposure(exposure.usd / vault.total_assets_usd, exposure.risk_level, vault.risk_level)
        total_risk_score += scored.risk_score
        if scored.allocation_exceeded:
            allocation_violations.append(
                f"- {exposure.label} (risk {exposure.risk_level}): {scored.allocation_ratio:.1%} "
                f"(max: {scored.allocation_threshold:.1%})"
            )

    undelivered = _send_market_assessment_alerts(vault, allocation_violations, bad_debt_alerts)
    total_risk_score = round(total_risk_score, 2)
    logger.info("V2 vault %s on %s — total risk score %.2f", vault.name, vault.chain.name, total_risk_score)
    undelivered += _alert_vault_risk(vault, total_risk_score)
    return undelivered


def _assess_market(
    vault: V2Vault,
    market_id: str,
    allocation_usd: float,
    bad_debt: Optional[BadDebt],
) -> MarketAssessment:
    """Calculate risk and alert details for one market exposure."""
    risk_level = get_market_risk_level(market_id, vault.chain)
    assessment = assess_exposure(
        allocation_usd / vault.total_assets_usd,
        risk_level,
        vault.risk_level,
        bad_debt=bad_debt.assets if bad_debt else 0,
        borrow_assets=bad_debt.borrow_assets if bad_debt else 0,
    )
    allocation_violation = None
    if assessment.allocation_exceeded:
        allocation_violation = (
            f"- {format_market_link(market_id, vault.chain)} (risk {risk_level}): {assessment.allocation_ratio:.1%} "
            f"(max: {assessment.allocation_threshold:.1%})"
        )

    bad_debt_alert = None
    if bad_debt and assessment.bad_debt_exceeded:
        bad_debt_alert = f"- {format_market_link(market_id, vault.chain)}: {bad_debt.describe(vault.asset)}"

    return MarketAssessment(
        risk_score=assessment.risk_score,
        allocation_violation=allocation_violation,
        bad_debt_alert=bad_debt_alert,
    )


def _send_market_assessment_alerts(
    vault: V2Vault,
    allocation_violations: List[str],
    bad_debt_alerts: List[str],
) -> List[str]:
    """Send consolidated allocation and bad-debt alerts for one vault.

    Returns:
        Alerts that could not be delivered.
    """
    vault_url = get_vault_url(vault.address, vault.chain)
    alerts: List[Alert] = []
    if allocation_violations:
        message = (
            f"🔺 V2 high allocation in [{vault.name}]({vault_url}) (risk {vault.risk_level}) "
            f"on {vault.chain.name}\n" + "\n".join(allocation_violations)
        )
        alerts.append(Alert(AlertSeverity.HIGH, message, PROTOCOL))

    if bad_debt_alerts:
        message = f"🚨 V2 bad debt in [{vault.name}]({vault_url}) on {vault.chain.name}\n" + "\n".join(bad_debt_alerts)
        alerts.append(Alert(AlertSeverity.HIGH, message, PROTOCOL))

    return [failure for alert in alerts if (failure := _send_vault_alert(alert)) is not None]


def _alert_vault_risk(vault: V2Vault, total_risk_score: float) -> List[str]:
    """Alert when a Vault V2 weighted risk score exceeds its tier limit.

    Returns:
        The alert, if it could not be delivered.
    """
    max_risk = MAX_RISK_THRESHOLDS[vault.risk_level]
    if total_risk_score <= max_risk:
        return []

    vault_url = get_vault_url(vault.address, vault.chain)
    message = (
        f"⚠️ V2 high risk in [{vault.name}]({vault_url}) (risk {vault.risk_level}) on {vault.chain.name}\n"
        f"🔢 Risk level: {total_risk_score:.2f} (max: {max_risk:.2f})\n"
        f"🔢 Total assets: ${vault.total_assets_usd:,.2f}"
    )
    failure = _send_vault_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL))
    return [failure] if failure else []


def analyze_v2_vault(
    vault: V2Vault,
    markets: MarketConfigs,
    bad_debts: Dict[str, BadDebt],
    failures: FailureLog,
    midnight_bad_debts: tuple[_midnight.MidnightBadDebt, ...] = (),
) -> None:
    """Run all v2 monitoring checks for a single vault above the TVL minimum.

    A check that fails, or an alert that cannot be delivered, is recorded on
    ``failures`` and does not stop the remaining checks.
    """
    label = f"{vault.name} on {vault.chain.name}"
    for exposure in vault.fixed_rate_exposures:
        logger.info(
            "V2 vault %s holds $%s (%.1f%% of assets) of %s credit, scored as risk %d",
            label,
            f"{exposure.usd:,.2f}",
            100 * exposure.usd / vault.total_assets_usd,
            exposure.label,
            exposure.risk_level,
        )
    undelivered: List[str] = []
    with failures.guard(f"{label} allocations"):
        undelivered += score_market_allocations(vault, markets, bad_debts)
    with failures.guard(f"{label} liquidity"):
        undelivered += check_low_liquidity(vault)
    with failures.guard(f"{label} Midnight bad debt"):
        undelivered += check_midnight_bad_debt(vault, midnight_bad_debts)
    for failure in undelivered:
        failures.record(f"{label} undelivered alert", failure)


def check_midnight_bad_debt(vault: V2Vault, bad_debts: Iterable[_midnight.MidnightBadDebt]) -> List[str]:
    """Alert on bad debt in the Midnight markets a vault can buy or holds credit in.

    ``bad_debts`` covers every vault of the chain. A market counts for this one when it
    can buy there (its family's caps are above zero), holds credit in the family, or its
    adapters hold credit in the market itself, with or without a family cap. Bad debt in
    a market the vault may buy next is worth knowing before the purchase. The alert is
    HIGH when the vault holds credit in an affected market or family and MEDIUM
    otherwise. Credit is matched to a family by its cap id, never by its name, which
    several families can share. Credit that no family accounts for may be in an affected
    one, so it makes the alert HIGH too.

    Args:
        vault: The vault, with its Midnight family caps.
        bad_debts: Bad debt of the chain's Midnight markets, from ``load_chain``.

    Returns:
        The alert, if it could not be delivered.
    """
    families = {family.cap_id: family for family in vault.midnight_families}
    held_usd: dict[str, float] = {}
    unattributed_usd = 0.0
    for exposure in vault.fixed_rate_exposures:
        if exposure.cap_id is None:
            unattributed_usd += exposure.usd
        else:
            held_usd[exposure.cap_id] = held_usd.get(exposure.cap_id, 0.0) + exposure.usd
    lines: list[str] = []
    holds_credit = False
    for bad_debt in bad_debts:
        market = bad_debt.market
        if not bad_debt.is_excessive:
            continue
        family = families.get(market.cap_id)
        held = held_usd.get(market.cap_id, 0.0)
        in_market = market.market_id in vault.midnight_market_ids
        can_buy = family is not None and family.is_enabled
        if not (can_buy or held > 0 or in_market):
            continue
        label = _family_label(vault.chain, vault.asset, market)
        holds_credit = holds_credit or held > 0 or in_market
        holding = f"vault holds ${held:,.2f} in this market family"
        if in_market and family is None:
            holding = "vault holds credit in this market, which none of its family caps covers"
        qualifier = "" if bad_debt.is_complete else "at least "
        lines.append(
            f"- [{label}, matures {market.maturity_date}]({market.url}) (`{market.market_id}`): "
            f"{qualifier}${vault.asset.usd(bad_debt.assets):,.2f} of debt not covered by collateral "
            f"({bad_debt.unrealized_ratio:.2%} of credit), {bad_debt.realized_ratio:.2%} of credit written off; "
            f"{holding}"
        )
    if not lines:
        return []
    if unattributed_usd > 0:
        lines.append(
            f"The vault also holds ${unattributed_usd:,.2f} of Midnight credit that no market family accounts for, "
            "which may be in a market above."
        )

    vault_url = get_vault_url(vault.address, vault.chain)
    message = f"🚨 V2 bad debt in Midnight markets of [{vault.name}]({vault_url}) on {vault.chain.name}\n"
    severity = AlertSeverity.HIGH if holds_credit or unattributed_usd > 0 else AlertSeverity.MEDIUM
    failure = _send_vault_alert(Alert(severity, message + "\n".join(lines), PROTOCOL))
    return [failure] if failure else []


def check_low_liquidity(vault: V2Vault) -> List[str]:
    """Alert when a Vault V2 has less than 2% of its assets withdrawable.

    Vault V2 serves withdrawals from idle assets first, then deallocates only through
    its liquidity adapter, so withdrawable liquidity is capped by that adapter's market cash.

    Returns:
        The alert, if it could not be delivered.
    """
    if not is_low_liquidity(vault.total_assets_usd, vault.liquidity_usd, V2_LIQUIDITY_THRESHOLD):
        return []

    vault_url = get_vault_url(vault.address, vault.chain)
    message = format_low_liquidity_message(
        vault.name,
        vault_url,
        vault.chain,
        vault.total_assets_usd,
        vault.liquidity_usd,
        V2_LIQUIDITY_THRESHOLD,
        version_label="V2",
    )
    message += _format_liquidity_source(vault)
    failure = _send_vault_alert(Alert(AlertSeverity.LOW, message, PROTOCOL))
    return [failure] if failure else []


def _format_liquidity_source(vault: V2Vault) -> str:
    """Explain where withdrawable liquidity comes from so the bottleneck is visible."""
    market = vault.liquidity_market
    adapter_usd = market.withdrawable_usd if market else 0.0
    lines = f"💵 Idle: ${vault.idle_assets_usd:,.2f} | via liquidity adapter: ${adapter_usd:,.2f}\n"
    if vault.fixed_rate_usd > 0:
        lines += f"🔒 Midnight fixed-rate credit, locked until maturity: ${vault.fixed_rate_usd:,.2f}\n"
    if vault.liquidity_adapter is None or market is None:
        return lines + "🔌 No liquidity adapter set: only idle assets are withdrawable\n"

    adapter_url = f"{vault.chain.explorer_url}/address/{vault.liquidity_adapter}"
    return lines + (
        f"🔌 Liquidity adapter: [{vault.liquidity_adapter}]({adapter_url})\n"
        f"🏦 Liquidity market: {format_market_link(market.market_id, vault.chain)}: vault supply ${market.vault_supply_usd:,.2f}, "
        f"market cash ${market.available_usd:,.2f} ({market.utilization:.1%} utilized)\n"
    )


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainData:
    """Everything the checks of one chain's vaults need."""

    vaults: List[V2Vault]
    markets: MarketConfigs
    bad_debts: Dict[str, BadDebt]
    midnight_bad_debts: tuple[_midnight.MidnightBadDebt, ...] = ()


def load_vaults(chain: Chain, failures: FailureLog) -> List[V2Vault]:
    """Load a chain's monitored vaults above the TVL minimum, recording those that cannot be read.

    Vaults with ``monitor_markets=False`` are skipped.
    """
    configs = [config for config in VAULTS_V2_BY_CHAIN[chain] if config.monitor_markets]
    reads = read_parallel(lambda config: load_v2_vault(chain, config), configs)
    vaults: List[V2Vault] = []
    for config, read in zip(configs, reads, strict=True):
        with failures.guard(f"{config.name} on {chain.name}"):
            vault = read.result()
            if vault.total_assets_usd < MIN_VAULT_ASSETS_USD:
                logger.info(
                    "Skipping V2 vault %s on %s: TVL $%s below $%s min",
                    vault.name,
                    chain.name,
                    f"{vault.total_assets_usd:,.2f}",
                    f"{MIN_VAULT_ASSETS_USD:,.0f}",
                )
                continue
            vaults.append(vault)
    return vaults


def load_chain(chain: Chain, failures: FailureLog) -> ChainData:
    """Load one chain's vaults and their markets, reading each shared market once."""
    vaults = load_vaults(chain, failures)
    supplied = [allocation for vault in vaults for allocation in vault.market_allocations_usd.items()]
    markets = MarketConfigs()
    bad_debts: Dict[str, BadDebt] = {}
    with failures.guard(f"markets on {chain.name}"):
        markets = fetch_markets(chain, (market_id for market_id, _ in supplied))
        material = {market_id for market_id, supply_usd in supplied if supply_usd >= MIN_BAD_DEBT_POSITION_USD}
        # A market without configuration fails the vaults that hold it, in score_market_allocations.
        bad_debts = load_bad_debt(chain, (markets[m] for m in sorted(material) if m in markets), failures)
    midnight_bad_debts: list[_midnight.MidnightBadDebt] = []
    with failures.guard(f"Midnight markets on {chain.name}"):
        midnight_bad_debts = _midnight.load_bad_debt(chain, _load_midnight_markets(chain, vaults, failures), failures)
    return ChainData(vaults, markets, bad_debts, tuple(midnight_bad_debts))


def _load_midnight_markets(chain: Chain, vaults: List[V2Vault], failures: FailureLog) -> List[_midnight.MidnightMarket]:
    """Return the Midnight markets with credit that the chain's vaults can buy or hold credit in.

    Each loan token's unmatured markets are read once and kept when a vault has an
    enabled cap for their family. A market a Midnight adapter still holds credit in is
    added even when matured, since that credit is at risk until it is redeemed. It is
    also noted on the vault (``midnight_market_ids``), so its bad debt is reported there
    whatever the vault's caps are.

    Every request is guarded on its own: a failed one is recorded on ``failures`` and
    the markets the other requests found are still returned, so their bad debt is
    checked. One failed request must not silence the chain's bad debt alerts.
    """
    enabled: dict[str, set[str]] = {}  # loan token -> cap ids of the enabled families
    for vault in vaults:
        cap_ids = {family.cap_id for family in vault.midnight_families if family.is_enabled}
        if cap_ids:
            enabled.setdefault(vault.asset.token.address.lower(), set()).update(cap_ids)

    markets: dict[str, _midnight.MidnightMarket] = {}
    for loan_token, cap_ids in sorted(enabled.items()):
        # The markets of the pages read before a failed one are kept.
        with failures.guard(f"Midnight markets of {loan_token} on {chain.name}"):
            for market in _midnight.iter_active_markets(chain, loan_token):
                if market.total_units <= 0:
                    continue
                # A market whose family cannot be hashed is recorded without hiding the rest.
                with failures.guard(f"Midnight market {market.market_id} on {chain.name}"):
                    if market.cap_id in cap_ids:
                        markets[market.market_id] = market
    for vault in vaults:
        for adapter in vault.midnight_adapters:
            with failures.guard(f"Midnight positions of adapter {adapter} on {chain.name}"):
                vault.midnight_market_ids |= _midnight.fetch_held_market_ids(chain, adapter)
        for market_id in sorted(vault.midnight_market_ids - markets.keys()):
            with failures.guard(f"Midnight market {market_id} on {chain.name}"):
                markets[market_id] = _midnight.fetch_market(chain, market_id)
    return list(markets.values())


def main() -> None:
    """Run allocation, risk, bad debt, and liquidity monitoring on every configured V2 vault."""
    logger.info("Checking Morpho V2 vaults...")
    failures = FailureLog()
    for _, data in load_chains(load_chain, VAULTS_V2_BY_CHAIN, failures):
        for vault in data.vaults:
            analyze_v2_vault(vault, data.markets, data.bad_debts, failures, data.midnight_bad_debts)

    logger.info("Morpho V2 markets run used %d API requests", guard.requests_in_window)
    failures.failures.extend(take_metadata_failures())
    failures.raise_if_any("Failed Morpho Vault V2 analyses", MorphoV2MonitoringError)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
