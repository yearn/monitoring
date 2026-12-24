"""
Morpho V1 markets monitoring script.

This module checks the configured Morpho V1 vaults for:
1. Bad debt
2. High allocation levels
3. Low liquidity

It also checks that Yearn vault shares used as Morpho collateral can be redeemed fast
enough to cover liquidations, which concerns both V1 and V2 vaults.

A vault, market, or chain that cannot be read does not stop the other checks: the run
raises once they are done.
"""

import math
from collections import defaultdict
from dataclasses import dataclass

from web3 import Web3

from protocols.morpho._market_data import (
    Market,
    MarketConfigs,
    PricedToken,
    fetch_market_state,
    fetch_markets,
    fetch_priced_token,
    fetch_token,
    format_market_link,
    take_metadata_failures,
)
from protocols.morpho._parallel import load_chains, read_parallel
from protocols.morpho._positions import (
    ORACLE_PRICE_SCALE,
    BadDebt,
    fetch_collateral_at_risk,
    load_bad_debt,
    read_oracle_prices,
    require_price,
)
from protocols.morpho._read_api import guard
from protocols.morpho._shared import (
    PROTOCOL,
    FailureLog,
    MorphoMonitoringError,
    format_low_liquidity_message,
    get_vault_url,
)
from protocols.morpho._vault_data import V1Vault, fetch_v1_vault
from protocols.morpho.config import (
    MORPHO_BLUE_BY_CHAIN,
    VAULTS_V1_BY_CHAIN,
    YV_COLLATERAL_MARKETS_BY_ASSET,
    get_collateral_vaults_by_asset,
    is_collateral_vault,
)
from protocols.morpho.markets_v2 import load_v2_vault
from protocols.morpho.risk import (
    LIQUIDITY_THRESHOLD,
    MAX_RISK_THRESHOLDS,
    MIN_BAD_DEBT_POSITION_USD,
    MIN_VAULT_ASSETS_USD,
    assess_exposure,
    get_market_risk_level,
    is_bad_debt_excessive,
    is_low_liquidity,
)
from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.chains import Chain
from utils.logger import get_logger
from utils.telegram import CURATION_CHANNEL, resolve_channel
from utils.web3_wrapper import ChainManager

# Configuration constants
logger = get_logger(PROTOCOL)
YV_COLLATERAL_LIQUIDATION_BUFFER = 1.25  # require 25% more withdrawable liquidity than collateral at risk
YV_COLLATERAL_MIN_BORROW_USD = 10_000  # skip dust markets
YV_COLLATERAL_MIN_AT_RISK_USD = 10_000  # skip markets with negligible collateral at risk
YV_COLLATERAL_STABLE_PRICE_SHOCK = 0.02
YV_COLLATERAL_VOLATILE_PRICE_SHOCK = 0.15
YV_COLLATERAL_FALLBACK_PRICE_SHOCK = 0.10
YV_COLLATERAL_MAX_REDEEM_LOSS_BPS = 1  # tolerate strategy rounding, not a real loss
ABI_YEARN_V3_VAULT = load_abi("common-abi/YearnV3Vault.json")


# ----------------------------------------------------------------------------
# V1 vault checks
# ----------------------------------------------------------------------------


def _vault_link(vault: V1Vault) -> str:
    return f"[{vault.config.name}]({get_vault_url(vault.config.address, vault.chain)})"


def check_bad_debt(vault: V1Vault, bad_debts: dict[str, BadDebt], alerted_markets: set[str]) -> None:
    """Alert on each of the vault's markets whose bad debt exceeds the threshold.

    Args:
        vault: Vault to check.
        bad_debts: Bad debt by market ID, for the vault's chain.
        alerted_markets: Market IDs already alerted, so markets shared by several vaults alert once.
    """
    for market_id in get_material_market_ids(vault):
        bad_debt = bad_debts.get(market_id)
        if bad_debt is None or market_id in alerted_markets:
            continue
        if not is_bad_debt_excessive(bad_debt.assets, bad_debt.borrow_assets):
            continue
        message = (
            f"🚨 Bad debt detected in {_vault_link(vault)} on {vault.chain.name}\n"
            f"💹 Market: {format_market_link(market_id, vault.chain)}\n"
            f"💸 Bad debt: {bad_debt.describe(vault.asset)}\n"
        )
        send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL))
        alerted_markets.add(market_id)


def check_allocation_and_risk(vault: V1Vault, markets: MarketConfigs) -> None:
    """
    Check per-market allocation and total vault risk level.
    Sends a consolidated alert if any markets exceed allocation thresholds.
    Sends a separate alert if total risk level exceeds the vault's maximum.
    Callers must skip vaults below ``MIN_VAULT_ASSETS_USD`` (see ``load_vaults``).
    """
    chain = vault.chain
    risk_level = vault.config.risk_level
    total_risk_level = 0.0
    allocation_violations: list[str] = []

    for allocation in vault.allocations:
        # supply_cap == 0 means the curator has not enabled this market for active supply.
        if allocation.supply_cap == 0 or allocation.supply_assets == 0 or markets[allocation.market_id].is_idle:
            continue
        market_risk_level = get_market_risk_level(allocation.market_id, chain)
        assessment = assess_exposure(allocation.supply_assets / vault.total_assets, market_risk_level, risk_level)

        if assessment.allocation_exceeded:
            allocation_violations.append(
                f"- {format_market_link(allocation.market_id, chain)} (risk {market_risk_level}): "
                f"{assessment.allocation_ratio:.1%} (max: {assessment.allocation_threshold:.1%})"
            )

        total_risk_level += assessment.risk_score

    # Send consolidated allocation alert if any markets exceed thresholds
    if allocation_violations:
        violations_text = "\n".join(allocation_violations)
        message = f"🔺 High allocation in {_vault_link(vault)} (risk {risk_level}) on {chain.name}\n{violations_text}\n"
        send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL))

    logger.info("Total risk level: %s, vault: %s", f"{total_risk_level:.2f}", vault.label)
    # round total_risk_level to 2 decimal places
    total_risk_level = round(total_risk_level, 2)
    if total_risk_level > MAX_RISK_THRESHOLDS[risk_level]:
        message = (
            f"⚠️ High risk level in {_vault_link(vault)} (risk {risk_level}) on {chain.name}\n"
            f"🔢 Risk level: {total_risk_level:.2f} (max: {MAX_RISK_THRESHOLDS[risk_level]:.2f})\n"
            f"🔢 Total assets: ${vault.total_assets_usd:,.2f}\n"
        )
        send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))


def check_low_liquidity(vault: V1Vault) -> None:
    """Alert when too little of a vault's assets can be withdrawn now."""
    liquidity_usd = vault.asset.usd(vault.withdrawable_assets)
    if not is_low_liquidity(vault.total_assets_usd, liquidity_usd):
        return

    message = format_low_liquidity_message(
        vault.config.name,
        get_vault_url(vault.config.address, vault.chain),
        vault.chain,
        vault.total_assets_usd,
        liquidity_usd,
        LIQUIDITY_THRESHOLD,
    )
    send_alert(Alert(AlertSeverity.LOW, message, PROTOCOL))


def get_material_market_ids(vault: V1Vault) -> list[str]:
    """Return enabled markets where the vault's own position is worth checking for bad debt."""
    return [
        allocation.market_id
        for allocation in vault.allocations
        if allocation.supply_cap > 0 and vault.asset.usd(allocation.supply_assets) >= MIN_BAD_DEBT_POSITION_USD
    ]


# ----------------------------------------------------------------------------
# YV collateral unwind liquidity
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class YvCollateralMarket:
    """A Morpho market with Yearn vault shares as collateral, valued at its oracle's price."""

    market: Market
    loan: PricedToken
    price: int  # oracle price() of the collateral in loan token, scaled by 1e36

    def collateral_usd(self, shares: int) -> float:
        """Value raw collateral shares the way a liquidation would: by the market's oracle."""
        return self.loan.usd(shares * self.price // ORACLE_PRICE_SCALE)


@dataclass(frozen=True)
class MarketAtRisk:
    """A YV-collateral market with a material amount of collateral at risk."""

    market: YvCollateralMarket
    price_shock: float
    at_risk_usd: float
    required_usd: float


def parse_lltv(lltv: int) -> float:
    """Convert Morpho's WAD-scaled LLTV into a decimal ratio."""
    return lltv / 1e18


def get_yv_collateral_price_shock(lltv: int) -> float:
    """Pick the adverse price move used for collateral-at-risk checks from LLTV."""
    lltv_ratio = parse_lltv(lltv)
    if lltv_ratio >= 0.86:
        return YV_COLLATERAL_STABLE_PRICE_SHOCK
    if lltv_ratio <= 0.77:
        return YV_COLLATERAL_VOLATILE_PRICE_SHOCK
    return YV_COLLATERAL_FALLBACK_PRICE_SHOCK


def load_yv_collateral_markets(
    chain: Chain, market_ids: tuple[str, ...], failures: FailureLog
) -> list[YvCollateralMarket]:
    """Load configured YV-collateral markets that have material borrows, valued on-chain.

    A market that cannot be read is recorded on ``failures`` and left out.
    """
    markets = fetch_markets(chain, market_ids)
    active = []
    for market_id in market_ids:
        with failures.guard(f"YV collateral market {market_id} on {chain.name}"):
            market = markets[market_id.lower()]
            loan = fetch_priced_token(chain, market.loan_token)
            borrow_usd = loan.usd(fetch_market_state(chain, market.market_id).borrow_assets)
            if borrow_usd >= YV_COLLATERAL_MIN_BORROW_USD:
                active.append((market, loan))
    prices = read_oracle_prices(chain, (market.oracle for market, _ in active))
    valued = []
    for market, loan in active:
        with failures.guard(f"YV collateral market {market.market_id} on {chain.name}"):
            valued.append(YvCollateralMarket(market, loan, require_price(prices, market)))
    return valued


def assess_yv_collateral_market(yv_market: YvCollateralMarket) -> MarketAtRisk | None:
    """Return the market's collateral at risk, or None when it is negligible."""
    market = yv_market.market
    price_shock = get_yv_collateral_price_shock(market.lltv)
    collateral = fetch_collateral_at_risk(market, yv_market.price, price_shock)
    at_risk_usd = yv_market.collateral_usd(collateral.at_risk)
    if at_risk_usd < YV_COLLATERAL_MIN_AT_RISK_USD:
        logger.info(
            "Skipping YV liquidity check of market %s on %s: collateral at risk $%s below threshold",
            market.market_id,
            market.chain.name,
            f"{at_risk_usd:,.2f}",
        )
        return None
    return MarketAtRisk(
        market=yv_market,
        price_shock=price_shock,
        at_risk_usd=at_risk_usd,
        # The buffer cannot require redeeming more than the borrowers' whole collateral.
        required_usd=min(
            at_risk_usd * YV_COLLATERAL_LIQUIDATION_BUFFER,
            yv_market.collateral_usd(collateral.total),
        ),
    )


def load_redeemable_collateral_usd(chain: Chain, yv_market: YvCollateralMarket) -> float | None:
    """Read how much Yearn vault collateral held by Morpho can be redeemed right now.

    ``maxRedeem`` counts the vault's own idle plus what its strategies can release,
    which is what a liquidator can turn into the underlying asset. Shares are valued at
    the market's oracle price, the same basis as collateral at risk.

    Returns:
        Redeemable USD, or None when the read fails, so the caller falls back to the
        Morpho vault liquidity estimate.
    """
    morpho_address = MORPHO_BLUE_BY_CHAIN.get(chain)
    if morpho_address is None:
        raise MorphoMonitoringError(f"No Morpho Blue address configured for YV collateral markets on {chain.name}")
    try:
        client = ChainManager.get_client(chain)
        vault = client.get_contract(
            Web3.to_checksum_address(yv_market.market.collateral_token or ""), ABI_YEARN_V3_VAULT
        )
        shares = vault.functions.maxRedeem(morpho_address, YV_COLLATERAL_MAX_REDEEM_LOSS_BPS).call()
        return yv_market.collateral_usd(int(shares))
    except Exception:  # noqa: BLE001 - a failed read falls back to the Morpho vault estimate
        logger.warning(
            "Failed to read redeemable YV collateral on %s; using Morpho vault liquidity", chain.name, exc_info=True
        )
        return None


def load_morpho_vault_liquidity_usd(chain: Chain, asset_address: str) -> float:
    """Estimate the withdrawable liquidity of the YV-collateral strategy vaults for one asset.

    Only the fallback for ``load_redeemable_collateral_usd``: it misses the idle assets
    and other strategies of the Yearn collateral vault. Liquidity of a market shared by
    several vaults counts once.

    Raises:
        MorphoMonitoringError: If any of the vaults cannot be read. A partial sum would
            page on a data gap.
    """
    unshared_usd = 0.0
    supplied_usd: dict[str, float] = defaultdict(float)
    market_cash_usd: dict[str, float] = {}

    for config in get_collateral_vaults_by_asset(chain, version=2).get(asset_address, []):
        v2_vault = load_v2_vault(chain, config)
        if v2_vault.total_assets_usd < MIN_VAULT_ASSETS_USD:
            continue
        unshared_usd += v2_vault.idle_assets_usd
        if v2_vault.liquidity_market:
            market_id = v2_vault.liquidity_market.market_id
            supplied_usd[market_id] += v2_vault.liquidity_market.withdrawable_usd
            market_cash_usd[market_id] = v2_vault.liquidity_market.available_usd

    for config in get_collateral_vaults_by_asset(chain, version=1).get(asset_address, []):
        vault = fetch_v1_vault(chain, config)
        if vault.total_assets_usd < MIN_VAULT_ASSETS_USD:
            continue
        # A V1 vault withdraws only through its withdrawal queue.
        queued = [a for a in vault.allocations if a.in_withdraw_queue and a.supply_assets > 0]
        markets = fetch_markets(chain, (allocation.market_id for allocation in queued))
        for allocation in queued:
            if markets[allocation.market_id].is_idle:
                unshared_usd += vault.asset.usd(allocation.supply_assets)
                continue
            cash = fetch_market_state(chain, allocation.market_id).liquidity
            supplied_usd[allocation.market_id] += vault.asset.usd(min(allocation.supply_assets, cash))
            market_cash_usd[allocation.market_id] = vault.asset.usd(cash)

    return unshared_usd + sum(min(usd, market_cash_usd[market_id]) for market_id, usd in supplied_usd.items())


def check_yv_collateral_vault(chain: Chain, asset_address: str, markets: list[MarketAtRisk]) -> None:
    """Alert when a Yearn collateral vault cannot redeem enough to cover its markets' risky positions.

    Args:
        chain: Chain the markets are on.
        asset_address: Lowercase underlying asset of the Yearn collateral vault.
        markets: Markets at risk that share the collateral vault.
    """
    yv_market = markets[0].market
    collateral_address = yv_market.market.collateral_token or ""
    collateral_symbol = fetch_token(chain, collateral_address).symbol
    asset_symbol = fetch_token(chain, str(Web3.to_checksum_address(asset_address))).symbol
    at_risk_usd = sum(market.at_risk_usd for market in markets)
    required_usd = sum(market.required_usd for market in markets)

    available_usd = load_redeemable_collateral_usd(chain, yv_market)
    liquidity_source = f"redeemable from {collateral_symbol}"
    if available_usd is None:
        available_usd = load_morpho_vault_liquidity_usd(chain, asset_address)
        liquidity_source = f"Morpho vaults only, {collateral_symbol} read failed"
    coverage = available_usd / required_usd

    logger.info(
        "YV collateral liquidity check for %s on %s: $%s liquidity (%s), $%s collateral at risk, %sx coverage",
        asset_symbol,
        chain.name,
        f"{available_usd:,.2f}",
        liquidity_source,
        f"{at_risk_usd:,.2f}",
        f"{coverage:.2f}",
    )

    # maxRedeem can round one share below a fully redeemable balance.
    if available_usd >= required_usd or math.isclose(available_usd, required_usd, rel_tol=1e-6):
        return

    configs = [
        (config, suffix)
        for version, suffix in ((1, ""), (2, " (V2)"))
        for config in get_collateral_vaults_by_asset(chain, version=version).get(asset_address, [])
    ]
    vault_list = ", ".join(f"{config.name}{suffix}" for config, suffix in configs)
    market_lines = "\n".join(
        f"- {format_market_link(item.market.market.market_id, chain)}: ${item.at_risk_usd:,.2f} at risk "
        f"({item.price_shock:.0%} shock, LLTV {parse_lltv(item.market.market.lltv):.1%})"
        for item in markets
    )
    message = (
        f"⚠️ Insufficient {asset_symbol} unwind liquidity for YV collateral markets on {chain.name}\n"
        f"🏦 Vaults: {vault_list}\n"
        f"💰 Withdrawable {asset_symbol}: ${available_usd:,.2f} ({liquidity_source})\n"
        f"🔥 Total collateral at risk: ${at_risk_usd:,.2f}\n"
        f"📊 Required with buffer: ${required_usd:,.2f} ({coverage:.2f}x coverage)\n"
        f"💹 Markets:\n{market_lines}\n"
    )
    # Unwind liquidity is a curation decision (rebalance the vaults, adjust the
    # market caps), not something the public morpho group can act on — so it
    # goes to the internal curation chat instead. `protocol` stays morpho so the
    # emergency-withdrawal dispatch hook still sees it.
    send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL, channel=resolve_channel(CURATION_CHANNEL, PROTOCOL)))


def check_yv_collateral_liquidity(failures: FailureLog) -> None:
    """Check every configured YV-collateral market, grouped by the Yearn vault that backs it.

    A market that cannot be read is recorded on ``failures``. The others of its vault are
    still checked: they need less liquidity without it, so an alert is never a false one.
    """
    for chain, markets_by_asset in YV_COLLATERAL_MARKETS_BY_ASSET.items():
        for asset, market_ids in markets_by_asset.items():
            with failures.guard(f"YV collateral markets of {asset} on {chain.name}"):
                markets_by_vault: dict[str, list[MarketAtRisk]] = defaultdict(list)
                for yv_market in load_yv_collateral_markets(chain, market_ids, failures):
                    with failures.guard(f"YV collateral market {yv_market.market.market_id} on {chain.name}"):
                        at_risk = assess_yv_collateral_market(yv_market)
                        if at_risk is not None:
                            markets_by_vault[(yv_market.market.collateral_token or "").lower()].append(at_risk)
                for markets in markets_by_vault.values():
                    check_yv_collateral_vault(chain, asset.lower(), markets)


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainData:
    """Everything the checks of one chain's V1 vaults need."""

    vaults: list[V1Vault]
    markets: MarketConfigs
    bad_debts: dict[str, BadDebt]


def load_vaults(chain: Chain, failures: FailureLog) -> list[V1Vault]:
    """Load a chain's V1 vaults above the TVL minimum, recording those that cannot be read."""
    configs = VAULTS_V1_BY_CHAIN[chain]
    reads = read_parallel(lambda config: fetch_v1_vault(chain, config), configs)
    vaults: list[V1Vault] = []
    for config, read in zip(configs, reads, strict=True):
        with failures.guard(f"{config.name} on {chain.name}"):
            vault = read.result()
            if vault.total_assets_usd < MIN_VAULT_ASSETS_USD:
                logger.info(
                    "Skipping vault %s: TVL $%s below $%s min",
                    vault.label,
                    f"{vault.total_assets_usd:,.2f}",
                    f"{MIN_VAULT_ASSETS_USD:,.0f}",
                )
                continue
            vaults.append(vault)
    return vaults


def load_chain(chain: Chain, failures: FailureLog) -> ChainData:
    """Load one chain's V1 vaults and their markets, reading each shared market once."""
    vaults = load_vaults(chain, failures)
    markets = MarketConfigs()
    bad_debts: dict[str, BadDebt] = {}
    with failures.guard(f"markets on {chain.name}"):
        markets = fetch_markets(chain, (a.market_id for vault in vaults for a in vault.allocations if a.supply_assets))
        material = sorted({market_id for vault in vaults for market_id in get_material_market_ids(vault)})
        # A market without configuration fails the vaults that hold it, in check_allocation_and_risk.
        bad_debts = load_bad_debt(chain, (markets[m] for m in material if m in markets), failures)
    return ChainData(vaults, markets, bad_debts)


def check_chain(chain: Chain, data: ChainData, failures: FailureLog) -> None:
    """Run every check for one chain's V1 vaults."""
    alerted_markets: set[str] = set()
    for vault in data.vaults:
        if not is_collateral_vault(vault.config.address, chain, version=1):
            with failures.guard(f"{vault.label} liquidity"):
                check_low_liquidity(vault)
        with failures.guard(f"{vault.label} allocations"):
            check_allocation_and_risk(vault, data.markets)
        with failures.guard(f"{vault.label} bad debt"):
            check_bad_debt(vault, data.bad_debts, alerted_markets)


def main() -> None:
    """Check markets for low liquidity, high allocation, risk, and bad debt."""
    logger.info("Checking Morpho markets...")
    failures = FailureLog()
    chains = load_chains(load_chain, VAULTS_V1_BY_CHAIN, failures)  # loads while the next check runs
    check_yv_collateral_liquidity(failures)
    for chain, data in chains:
        check_chain(chain, data, failures)

    logger.info("Morpho markets run used %d API requests", guard.requests_in_window)
    failures.failures.extend(take_metadata_failures())
    failures.raise_if_any("Failed Morpho market checks")


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
