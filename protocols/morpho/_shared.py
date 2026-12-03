"""Shared helpers used by both v1 and v2 Morpho monitors."""

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

import requests

from utils.abi import load_abi
from utils.chains import Chain
from utils.config import Config
from utils.formatting import format_duration, format_token_amount, format_with_suffix
from utils.http_client import request_with_retry
from utils.logger import get_logger

API_URL = "https://api.morpho.org/graphql"
MORPHO_URL = "https://app.morpho.org"
PROTOCOL = "morpho"

logger = get_logger("morpho.shared")


class MorphoMonitoringError(RuntimeError):
    """Raised when Morpho monitoring cannot produce a complete result."""


class MorphoV2MonitoringError(MorphoMonitoringError):
    """Raised when configured Morpho Vault V2 monitoring is incomplete."""


def _is_retryable_graphql_error(error: dict[str, Any]) -> bool:
    """Return True for transient GraphQL error statuses that may resolve on retry."""
    return error.get("status") == "INTERNAL_SERVER_ERROR"


def execute_graphql(
    query: str,
    variables: dict[str, Any],
    context: str,
    *,
    error_type: type[MorphoMonitoringError] = MorphoMonitoringError,
) -> dict[str, Any]:
    """Execute a strict Morpho GraphQL request and return its data object.

    Retries on transient GraphQL body-level errors (e.g. INTERNAL_SERVER_ERROR)
    in addition to the HTTP-level retries performed by ``request_with_retry``.
    """
    retries = Config.get_retry_count()
    backoff_factor = Config.get_backoff_factor()

    for attempt in range(retries + 1):
        try:
            response = request_with_retry("post", API_URL, json={"query": query, "variables": variables})
        except requests.RequestException as exc:
            raise error_type(f"Failed to fetch {context}: {exc}") from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise error_type(f"Morpho returned invalid JSON while fetching {context}") from exc

        errors = payload.get("errors")
        if errors:
            if all(_is_retryable_graphql_error(e) for e in errors) and attempt < retries:
                wait_time = backoff_factor * (2**attempt)
                logger.warning(
                    "Morpho GraphQL transient error (attempt %d/%d): %s. Retrying in %.1fs...",
                    attempt + 1,
                    retries + 1,
                    errors,
                    wait_time,
                )
                time.sleep(wait_time)
                continue
            raise error_type(f"Morpho GraphQL errors fetching {context}: {errors}")

        data = payload.get("data")
        if not isinstance(data, dict):
            raise error_type(f"Morpho GraphQL returned no data while fetching {context}")
        return data

    # Unreachable — loop always returns or raises.
    raise error_type(f"Morpho GraphQL failed after {retries + 1} attempts for {context}")


MORPHO_BLUE_ABI_PATH = "protocols/morpho/abi/morpho_blue.json"
ABI_VAULT_V1 = load_abi("protocols/morpho/abi/morpho.json")
ABI_VAULT_V2 = load_abi("protocols/morpho/abi/vault_v2.json")

# Morpho Blue SharesMathLib virtual offsets, used to convert supply shares to assets.
VIRTUAL_SHARES = 10**6
VIRTUAL_ASSETS = 1


def read_v1_vault_queues(client: Any, contract: Any, block_number: int, *, include_supply: bool = False) -> list[bytes]:
    """Batch-read the withdrawal queue and optionally the supply queue at one block."""
    functions = contract.functions
    queues = [(functions.withdrawQueueLength, functions.withdrawQueue)]
    if include_supply:
        queues.insert(0, (functions.supplyQueueLength, functions.supplyQueue))

    with client.batch_requests() as batch:
        for length, _ in queues:
            batch.add(length().call(block_identifier=block_number))
        lengths = client.execute_batch(batch)
    if len(lengths) != len(queues):
        raise MorphoMonitoringError(f"Incomplete Morpho V1 queue lengths for {contract.address}")

    reads = [(entry, index) for (_, entry), count in zip(queues, lengths, strict=True) for index in range(count)]
    if not reads:
        return []

    with client.batch_requests() as batch:
        for entry, index in reads:
            batch.add(entry(index).call(block_identifier=block_number))
        markets = client.execute_batch(batch)
    if len(markets) != len(reads):
        raise MorphoMonitoringError(f"Incomplete Morpho V1 queues for {contract.address}")
    return list(markets)


def to_assets_down(shares: int, total_assets: int, total_shares: int) -> int:
    """Convert Morpho Blue supply shares to assets, rounding down like ``SharesMathLib``.

    Uses the market's stored totals rather than an IRM-accrued view, so it can't
    revert on a market whose IRM reverts; it only omits interest since the last update.
    """
    return shares * (total_assets + VIRTUAL_ASSETS) // (total_shares + VIRTUAL_SHARES)


def format_ts(ts: int) -> str:
    """Render a unix timestamp as local ``YYYY-MM-DD HH:MM:SS``."""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_countdown(ts: int) -> str:
    """Human-friendly time remaining until ``ts``, e.g. ``(3 days)``."""
    seconds = ts - int(datetime.now().timestamp())
    if seconds <= 0:
        return "(now)"
    days = seconds / 86400
    if days >= 1:
        n = round(days)
        return f"({n} day{'s' if n != 1 else ''})"
    hours = seconds / 3600
    if hours >= 1:
        n = round(hours)
        return f"({n} hour{'s' if n != 1 else ''})"
    n = max(round(seconds / 60), 1)
    return f"({n} minute{'s' if n != 1 else ''})"


def format_timelock(seconds: int) -> str:
    """Render a timelock duration; a zero timelock reads ``0s`` rather than ``now``."""
    return format_duration(seconds) if seconds > 0 else "0s"


def format_amount_at_risk(raw: int, decimals: int | None, symbol: str | None, total_assets: int | None) -> str:
    """Render an at-risk amount with its share of the vault, e.g. ``1.20M USDC (12.50% of vault)``.

    Dust that would round to ``0.00`` is shown in raw units instead, because any
    non-zero amount at risk is worth seeing exactly.
    """
    if decimals is None:
        amount = f"{raw:,} (raw units)"
    else:
        human = format_token_amount(raw, decimals)
        amount = str(format_with_suffix(human)) if human >= 0.01 else f"{raw:,} raw units"
    if symbol:
        amount = f"{amount} {symbol}"
    if total_assets:
        amount = f"{amount} ({raw / total_assets:.2%} of vault)"
    return amount


def require_configured_keys(
    expected: Iterable[str],
    found: Iterable[str],
    context: str,
    *,
    error_type: type[MorphoMonitoringError] = MorphoMonitoringError,
) -> None:
    """Raise when a GraphQL collection omits any configured key."""
    missing = sorted({key.lower() for key in expected} - {key.lower() for key in found})
    if missing:
        raise error_type(f"Morpho API omitted configured {context}: " + ", ".join(missing))


def get_chain_name(chain: Chain) -> str:
    """Return the chain segment used in Morpho frontend URLs."""
    if chain == Chain.MAINNET:
        return "ethereum"
    if chain == Chain.ROBINHOOD:
        return "robinhood-chain"
    return str(chain.name).lower()


def get_market_url(market_id: str, chain: Chain) -> str:
    """Build the Morpho UI URL for a market by its marketId."""
    return f"{MORPHO_URL}/{get_chain_name(chain)}/market/{market_id}/"


def get_vault_url(vault_address: str, chain: Chain) -> str:
    """Build the Morpho UI URL for a vault by address."""
    return f"{MORPHO_URL}/{get_chain_name(chain)}/vault/{vault_address}"


def format_low_liquidity_message(
    vault_name: str,
    vault_url: str,
    chain: Chain,
    total_assets_usd: float,
    liquidity_usd: float,
    threshold: float,
    *,
    version_label: str = "",
) -> str:
    """Format the common V1/V2 low-liquidity alert body."""
    liquidity_ratio = liquidity_usd / total_assets_usd
    prefix = f"{version_label} " if version_label else ""
    return (
        f"⚠️ Low liquidity in {prefix}[{vault_name}]({vault_url}) on {chain.name}\n"
        f"💰 Liquidity: ${liquidity_usd:,.2f} ({liquidity_ratio:.1%} of ${total_assets_usd:,.2f})\n"
        f"📊 Min threshold: {threshold:.1%}\n"
    )


def fetch_market_metadata(market_id: str, chain: Chain) -> dict[str, Any] | None:
    """Fetch symbols and loan decimals for a Morpho market.

    Returns None on error so alert rendering can fall back to decoded calldata.
    """
    query = """
    query GetMarket($marketId: String!, $chainId: Int!) {
        marketById(marketId: $marketId, chainId: $chainId) {
            lltv
            loanAsset { symbol, decimals }
            collateralAsset { symbol }
        }
    }
    """
    try:
        data = execute_graphql(
            query,
            {"marketId": market_id, "chainId": chain.chain_id},
            f"market metadata for {market_id} on {chain.name}",
        )
        market = data["marketById"]
        collateral_symbol = market["collateralAsset"]["symbol"] if market.get("collateralAsset") else "idle"
        loan_asset = market["loanAsset"]
        return {
            "name": f"{collateral_symbol}/{loan_asset['symbol']}",
            "loan_symbol": loan_asset["symbol"],
            "loan_decimals": int(loan_asset["decimals"]),
            "lltv": int(market.get("lltv") or 0),
        }
    except Exception as e:
        logger.warning("Failed to fetch market metadata for %s: %s", market_id, e)
        return None


def fetch_asset_metadata(address: str, chain: Chain) -> dict[str, Any] | None:
    """Fetch the symbol and decimals for an ERC-20 token by address.

    Uses Morpho's ``assetByAddress`` query. Returns None on error so alert
    rendering can fall back to the raw address.
    """
    query = """
    query GetAsset($address: String!, $chainId: Int!) {
        assetByAddress(address: $address, chainId: $chainId) {
            symbol
            decimals
        }
    }
    """
    try:
        data = execute_graphql(
            query,
            {"address": address, "chainId": chain.chain_id},
            f"asset metadata for {address} on {chain.name}",
        )
        asset = data.get("assetByAddress")
        if not asset:
            return None
        return {"symbol": asset["symbol"], "decimals": int(asset["decimals"])}
    except Exception as e:
        logger.warning("Failed to fetch asset metadata for %s: %s", address, e)
        return None


@dataclass(frozen=True)
class Asset:
    """Token metadata as returned by Morpho GraphQL."""

    address: str
    symbol: str
    decimals: Optional[int] = None


@dataclass(frozen=True)
class MarketState:
    """Per-market borrow/supply balances at the time of query."""

    utilization: float
    borrow_assets: int
    supply_assets: int
    borrow_assets_usd: float
    supply_assets_usd: float


@dataclass(frozen=True)
class BadDebt:
    """Bad debt accrued on a market."""

    underlying: int
    usd: float


@dataclass(frozen=True)
class MarketMetrics:
    """State + bad debt for a single Morpho Blue market."""

    market_id: str
    loan_asset: Asset
    collateral_asset: Optional[Asset]
    state: MarketState
    bad_debt: BadDebt


def _parse_asset(raw: Optional[Dict[str, Any]]) -> Optional[Asset]:
    if not raw:
        return None
    return Asset(
        address=raw.get("address", ""),
        symbol=raw.get("symbol", ""),
        decimals=raw.get("decimals"),
    )


def _parse_market_metrics(raw: Dict[str, Any]) -> MarketMetrics:
    state_raw = raw.get("state") or {}
    bad_debt_raw = raw.get("badDebt") or {}
    loan_asset = _parse_asset(raw.get("loanAsset")) or Asset(address="", symbol="")
    return MarketMetrics(
        market_id=raw["marketId"],
        loan_asset=loan_asset,
        collateral_asset=_parse_asset(raw.get("collateralAsset")),
        state=MarketState(
            utilization=float(state_raw.get("utilization") or 0),
            borrow_assets=int(state_raw.get("borrowAssets") or 0),
            supply_assets=int(state_raw.get("supplyAssets") or 0),
            borrow_assets_usd=float(state_raw.get("borrowAssetsUsd") or 0),
            supply_assets_usd=float(state_raw.get("supplyAssetsUsd") or 0),
        ),
        bad_debt=BadDebt(
            underlying=int(bad_debt_raw.get("underlying") or 0),
            usd=float(bad_debt_raw.get("usd") or 0),
        ),
    )


def fetch_market_metrics(market_ids: List[str], chain: Chain) -> Dict[str, MarketMetrics]:
    """Fetch state + bad debt for a batch of market IDs.

    Returns a dict keyed by lowercase market_id mapping to a ``MarketMetrics``
    dataclass. Raises if Morpho returns errors or omits a requested market.
    """
    if not market_ids:
        return {}

    query = """
    query GetMarkets($keys: [String!]!, $chainId: Int!) {
        markets(where: { uniqueKey_in: $keys, chainId_in: [$chainId] }) {
            items {
                marketId
                loanAsset { address, symbol, decimals }
                collateralAsset { address, symbol }
                state {
                    utilization
                    borrowAssets
                    supplyAssets
                    borrowAssetsUsd
                    supplyAssetsUsd
                }
                badDebt { underlying, usd }
            }
        }
    }
    """
    keys = [mid.lower() for mid in market_ids]
    data = execute_graphql(
        query,
        {"keys": keys, "chainId": chain.chain_id},
        f"market metrics on {chain.name}",
        error_type=MorphoV2MonitoringError,
    )
    items = data.get("markets", {}).get("items", []) or []
    metrics = {item["marketId"].lower(): _parse_market_metrics(item) for item in items}
    missing_market_ids = sorted(set(keys) - set(metrics))
    if missing_market_ids:
        raise MorphoV2MonitoringError("Morpho API omitted configured market IDs: " + ", ".join(missing_market_ids))
    return metrics
