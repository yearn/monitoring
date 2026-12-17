"""Morpho VaultV2 markets / allocation / risk monitor.

Fetches every configured V2 vault from Morpho GraphQL in one query (TVL,
liquidity, ``MorphoMarketV1`` adapter positions), then batches market state /
bad debt per chain. No RPC.

Applies the shared [risk.py](./risk.py) policy against each market's
``supplyAssetsUsd``. Withdrawable liquidity is derived from the vault's active
liquidity adapter: idle assets plus the vault's position in the adapter's market,
capped by that market's free cash, checked against ``V2_LIQUIDITY_THRESHOLD`` for
every monitored vault (YV-collateral vaults also get the combined v1/v2 coverage
check in ``markets.py``).
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from web3 import Web3

from protocols.morpho._shared import (
    PROTOCOL,
    MarketMetrics,
    MorphoV2MonitoringError,
    execute_graphql,
    fetch_market_metrics,
    format_low_liquidity_message,
    get_market_url,
    get_vault_url,
    require_configured_keys,
)
from protocols.morpho.config import (
    VAULTS_V2_BY_CHAIN,
    get_vault_query_config,
)
from protocols.morpho.risk import (
    MAX_RISK_THRESHOLDS,
    MIN_VAULT_ASSETS_USD,
    V2_LIQUIDITY_THRESHOLD,
    assess_exposure,
    get_market_risk_level,
    is_low_liquidity,
)
from utils.alert import Alert, AlertSeverity, send_alert
from utils.chains import Chain
from utils.logger import get_logger
from utils.telegram import TelegramError

logger = get_logger("morpho.markets_v2")

ADAPTER_TYPE_MARKET = "MorphoMarketV1"
# GraphQL complexity scales with these `first` args — keep headroom under 1M.
MAX_ADAPTERS_PER_VAULT = 3
MAX_POSITIONS_PER_ADAPTER = 20


@dataclass(frozen=True)
class LiquidityMarket:
    """Morpho Blue market the vault's liquidity adapter withdraws from."""

    label: str
    available_usd: float
    utilization: float
    vault_supply_usd: float

    @property
    def withdrawable_usd(self) -> float:
        """Vault supply the adapter can pull now: capped by the market's free cash."""
        return min(self.vault_supply_usd, self.available_usd)


@dataclass
class V2Vault:
    """Yearn-curated V2 vault declared in ``VAULTS_V2_BY_CHAIN``."""

    name: str
    address: str
    chain: Chain
    asset_address: str
    asset_symbol: str
    risk_level: int
    total_assets_usd: float = 0.0
    idle_assets_usd: float = 0.0
    liquidity_adapter: Optional[str] = None
    liquidity_market: Optional[LiquidityMarket] = None
    # market_id (lowercase) -> vault supply USD from MorphoMarketV1Adapter positions
    market_allocations_usd: Dict[str, float] = field(default_factory=dict)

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
# Vault state fetch (static list → GraphQL)
# ----------------------------------------------------------------------------


_STATE_QUERY = f"""
query VaultV2State($addresses: [String!]!) {{
  vaultV2s(first: 200, where: {{ address_in: $addresses }}) {{
    items {{
      address
      name
      chain {{ id }}
      asset {{ address symbol }}
      totalAssetsUsd
      idleAssetsUsd
      liquidityAdapter {{ address }}
      liquidityData {{
        ... on MarketV1LiquidityData {{
          market {{
            marketId
            loanAsset {{ symbol }}
            collateralAsset {{ symbol }}
            state {{ liquidityAssetsUsd utilization }}
          }}
        }}
      }}
      adapters(first: {MAX_ADAPTERS_PER_VAULT}) {{
        items {{
          address
          type
          ... on MorphoMarketV1Adapter {{
            positions(first: {MAX_POSITIONS_PER_ADAPTER}) {{
              items {{
                state {{ supplyAssetsUsd }}
                market {{ marketId }}
              }}
            }}
          }}
        }}
      }}
    }}
  }}
}}
"""


def discover_v2_vaults_by_chain() -> Dict[Chain, List[V2Vault]]:
    """Load state + market allocations for every vault in ``VAULTS_V2_BY_CHAIN``.

    Issues a single GraphQL ``vaultV2s`` query with adapter positions, then joins
    back to the static list for risk level. Vaults with ``monitor_markets=False``
    are skipped. Raises if the API omits a configured vault, returns a non-market
    adapter, or hits the positions page size.
    """
    market_vaults_by_chain = {
        chain: tuple(vault for vault in vaults if vault.monitor_markets) for chain, vaults in VAULTS_V2_BY_CHAIN.items()
    }
    addr_to_meta, addresses, _chain_ids = get_vault_query_config(market_vaults_by_chain)

    if not addresses:
        return {}

    data = execute_graphql(
        _STATE_QUERY,
        {"addresses": addresses},
        "Vault V2 state",
        error_type=MorphoV2MonitoringError,
    )
    items = data.get("vaultV2s", {}).get("items") or []
    by_addr: dict[str, dict[str, Any]] = {item["address"].lower(): item for item in items}
    require_configured_keys(
        addr_to_meta,
        by_addr,
        "Vault V2 addresses",
        error_type=MorphoV2MonitoringError,
    )

    result: Dict[Chain, List[V2Vault]] = {chain: [] for chain, vaults in market_vaults_by_chain.items() if vaults}
    for addr_lc, (chain, config) in addr_to_meta.items():
        item = by_addr[addr_lc]
        result.setdefault(chain, []).append(
            V2Vault(
                name=config.name,
                address=Web3.to_checksum_address(item["address"]),
                chain=chain,
                asset_address=item["asset"]["address"],
                asset_symbol=item["asset"]["symbol"],
                risk_level=config.risk_level,
                total_assets_usd=float(item.get("totalAssetsUsd") or 0),
                idle_assets_usd=float(item.get("idleAssetsUsd") or 0),
                liquidity_adapter=(item.get("liquidityAdapter") or {}).get("address"),
                liquidity_market=_parse_liquidity_market(item, config.name, chain),
                market_allocations_usd=_parse_market_allocations(item, config.name, chain),
            )
        )

    for chain, chain_vaults in result.items():
        logger.info("Loaded %d V2 vault(s) on %s", len(chain_vaults), chain.name)
    return result


def _parse_liquidity_market(item: Dict[str, Any], vault_name: str, chain: Chain) -> Optional[LiquidityMarket]:
    """Resolve the active liquidity adapter's market and the vault's position in it.

    Returns None when no liquidity adapter is set (only idle assets are withdrawable).
    Raises if an adapter is set but its market or adapter positions cannot be resolved,
    since treating unknown liquidity as zero would page on a data gap.
    """
    adapter_address = ((item.get("liquidityAdapter") or {}).get("address") or "").lower()
    if not adapter_address:
        return None

    market = (item.get("liquidityData") or {}).get("market")
    if not market:
        raise MorphoV2MonitoringError(
            f"Vault V2 {vault_name} on {chain.name} liquidity adapter {adapter_address} has no recognized market"
        )
    adapters = (item.get("adapters") or {}).get("items") or []
    adapter = next((a for a in adapters if (a.get("address") or "").lower() == adapter_address), None)
    if adapter is None:
        raise MorphoV2MonitoringError(
            f"Vault V2 {vault_name} on {chain.name} liquidity adapter {adapter_address} missing from adapters"
        )

    market_id = market["marketId"]
    vault_supply_usd = sum(
        float((position.get("state") or {}).get("supplyAssetsUsd") or 0)
        for position in (adapter.get("positions") or {}).get("items") or []
        if ((position.get("market") or {}).get("marketId") or "").lower() == market_id.lower()
    )
    loan = (market.get("loanAsset") or {}).get("symbol") or "?"
    coll = (market.get("collateralAsset") or {}).get("symbol") or "idle"
    state = market.get("state") or {}
    return LiquidityMarket(
        label=f"[{coll}/{loan}]({get_market_url(market_id, chain)})",
        available_usd=float(state.get("liquidityAssetsUsd") or 0),
        utilization=float(state.get("utilization") or 0),
        vault_supply_usd=vault_supply_usd,
    )


def _parse_market_allocations(item: Dict[str, Any], vault_name: str, chain: Chain) -> Dict[str, float]:
    """Aggregate MorphoMarketV1 position supply USD by market id."""
    adapters = (item.get("adapters") or {}).get("items") or []
    if len(adapters) >= MAX_ADAPTERS_PER_VAULT:
        raise MorphoV2MonitoringError(
            f"Vault V2 {vault_name} on {chain.name} returned {len(adapters)} adapters; "
            f"raise MAX_ADAPTERS_PER_VAULT (currently {MAX_ADAPTERS_PER_VAULT})"
        )

    allocations: Dict[str, float] = {}
    for adapter in adapters:
        adapter_type = adapter.get("type")
        if adapter_type != ADAPTER_TYPE_MARKET:
            raise MorphoV2MonitoringError(
                f"Vault V2 {vault_name} on {chain.name} has unsupported adapter type "
                f"{adapter_type!r} at {adapter.get('address')} (expected {ADAPTER_TYPE_MARKET})"
            )

        positions = (adapter.get("positions") or {}).get("items") or []
        if len(positions) >= MAX_POSITIONS_PER_ADAPTER:
            raise MorphoV2MonitoringError(
                f"Vault V2 {vault_name} on {chain.name} adapter {adapter.get('address')} "
                f"returned {len(positions)} positions; raise MAX_POSITIONS_PER_ADAPTER "
                f"(currently {MAX_POSITIONS_PER_ADAPTER})"
            )

        for position in positions:
            market_id = ((position.get("market") or {}).get("marketId") or "").lower()
            supply_usd = float((position.get("state") or {}).get("supplyAssetsUsd") or 0)
            # Skip dust/idle positions (same idea as v1's >$10k active-market filter):
            # zero vault supply means no allocation/risk contribution and no vault-level
            # bad-debt alert for that market.
            if not market_id or supply_usd <= 0:
                continue
            allocations[market_id] = allocations.get(market_id, 0.0) + supply_usd

    return allocations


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
    metrics: Dict[str, MarketMetrics],
) -> List[str]:
    """Score every market allocation on a vault and emit consolidated alerts.

    Returns:
        Alerts that could not be delivered (see ``_send_vault_alert``).
    """
    # TVL floor is enforced in analyze_v2_vault; empty allocations are a no-op.
    if not vault.market_allocations_usd:
        return []

    total_risk_score = 0.0
    allocation_violations: list[str] = []
    bad_debt_alerts: list[str] = []

    for market_id, allocation_usd in vault.market_allocations_usd.items():
        assessment = _assess_market(vault, market_id, allocation_usd, metrics)
        if assessment is None:
            continue
        total_risk_score += assessment.risk_score
        if assessment.allocation_violation is not None:
            allocation_violations.append(assessment.allocation_violation)
        if assessment.bad_debt_alert is not None:
            bad_debt_alerts.append(assessment.bad_debt_alert)

    undelivered = _send_market_assessment_alerts(vault, allocation_violations, bad_debt_alerts)
    total_risk_score = round(total_risk_score, 2)
    logger.info("V2 vault %s on %s — total risk score %.2f", vault.name, vault.chain.name, total_risk_score)
    undelivered += _alert_vault_risk(vault, total_risk_score)
    return undelivered


def _assess_market(
    vault: V2Vault,
    market_id: str,
    allocation_usd: float,
    metrics: Dict[str, MarketMetrics],
) -> Optional[MarketAssessment]:
    """Calculate risk and alert details for one market exposure."""
    market = metrics.get(market_id)
    if market is None:
        logger.info("No GraphQL data for market %s; skipping", market_id)
        return None

    allocation_ratio = min(allocation_usd / vault.total_assets_usd, 1.0)
    risk_level = get_market_risk_level(market_id, vault.chain)
    assessment = assess_exposure(
        allocation_ratio,
        risk_level,
        vault.risk_level,
        bad_debt_usd=market.bad_debt.usd,
        borrow_assets_usd=market.state.borrow_assets_usd,
    )
    market_label = _market_label(market, market_id, vault.chain)
    allocation_violation = None
    if assessment.allocation_exceeded:
        allocation_violation = (
            f"- {market_label} (risk {risk_level}): {assessment.allocation_ratio:.1%} "
            f"(max: {assessment.allocation_threshold:.1%})"
        )

    bad_debt_usd = market.bad_debt.usd
    bad_debt_alert = None
    if assessment.bad_debt_exceeded:
        bad_debt_alert = f"- {market_label}: ${bad_debt_usd:,.2f} ({assessment.bad_debt_ratio:.2%} of borrowed)"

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


def _market_label(market: MarketMetrics, market_id: str, chain: Chain) -> str:
    """Render a clickable Markdown label for a Morpho Blue market."""
    loan = market.loan_asset.symbol or "?"
    coll = market.collateral_asset.symbol if market.collateral_asset else "idle"
    return f"[{coll}/{loan}]({get_market_url(market_id, chain)})"


def analyze_v2_vault(vault: V2Vault, metrics: Dict[str, MarketMetrics]) -> None:
    """Run all v2 monitoring checks for a single vault.

    An alert that cannot be delivered does not stop the remaining checks.

    Raises:
        MorphoV2MonitoringError: After every check has run, if any alert could not
            be delivered, so ``main`` reports the vault as failed.
    """
    if vault.total_assets_usd < MIN_VAULT_ASSETS_USD:
        logger.info(
            "Skipping V2 vault %s on %s: TVL $%s below $%s min",
            vault.name,
            vault.chain.name,
            f"{vault.total_assets_usd:,.2f}",
            f"{MIN_VAULT_ASSETS_USD:,.0f}",
        )
        return

    undelivered = score_market_allocations(vault, metrics)
    undelivered += check_low_liquidity(vault)
    if undelivered:
        raise MorphoV2MonitoringError(f"Undelivered alerts for {vault.address}: " + "; ".join(undelivered))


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
    if vault.liquidity_adapter is None or market is None:
        return lines + "🔌 No liquidity adapter set: only idle assets are withdrawable\n"

    adapter_url = f"{vault.chain.explorer_url}/address/{vault.liquidity_adapter}"
    return lines + (
        f"🔌 Liquidity adapter: [{vault.liquidity_adapter}]({adapter_url})\n"
        f"🏦 Liquidity market: {market.label}: vault supply ${market.vault_supply_usd:,.2f}, "
        f"market cash ${market.available_usd:,.2f} ({market.utilization:.1%} utilized)\n"
    )


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


def main() -> None:
    """Discover Yearn-relevant V2 vaults and run allocation/risk monitoring on each."""
    logger.info("Checking Morpho V2 vaults...")
    vaults_by_chain = discover_v2_vaults_by_chain()
    if not any(vaults_by_chain.values()):
        logger.info("No matching V2 vaults found yet.")
        return

    failures: List[str] = []
    for chain, vaults in vaults_by_chain.items():
        if not vaults:
            continue

        market_ids = sorted({market_id for vault in vaults for market_id in vault.market_allocations_usd})
        try:
            metrics = fetch_market_metrics(market_ids, chain)
        except Exception as e:
            logger.exception("Failed to fetch market metrics on %s", chain.name)
            failures.append(f"markets on {chain.name}: {type(e).__name__}: {e}")
            continue

        for vault in vaults:
            try:
                analyze_v2_vault(vault, metrics)
            except Exception as e:
                logger.exception("Failed to analyze V2 vault %s on %s", vault.address, chain.name)
                failures.append(f"{vault.name} on {chain.name}: {type(e).__name__}: {e}")

    if failures:
        raise MorphoV2MonitoringError("Failed Morpho Vault V2 analyses: " + "; ".join(failures))


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
