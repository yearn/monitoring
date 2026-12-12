"""Withdrawable InfiniFi liquidity, read from liquid farms rather than the API.

``FarmRegistry.getTypeFarms(1)`` lists the instant-withdrawal farms. Summing
``liquidity()`` excludes positions the API still books as liquid, such as a
Morpho vault whose ``liquidity()`` is zero. Coverage is that sum divided by
iUSD that is neither locked nor unwinding: the iUSD that can actually ask to
be redeemed. A second line watches liquidity staying under 5% of on-chain TVL
for seven days, which is the reassessment trigger from the December 2026
risk review.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from protocols.infinifi.common import (
    ACCOUNTING,
    FARM_REGISTRY,
    IUSD,
    LIQUID_FARM_TYPE,
    LOCKING_CONTROLLER,
    UNWINDING_MODULE,
    USD_STABLE_SYMBOLS,
    address_link,
    token_amount,
    usd,
    view,
)
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.liquidity")

COVERAGE_MIN = Decimal("0.10")
TVL_RATIO_MIN = Decimal("0.05")
TVL_RATIO_DURATION_SECONDS = 7 * 24 * 60 * 60

_COVERAGE_KEY = f"{PROTOCOL}_liquid_coverage_breach"
_COVERAGE_DISPATCH_KEY = f"{PROTOCOL}_liquid_coverage_dispatch_id"
_TVL_SINCE_KEY = f"{PROTOCOL}_liquid_tvl_below_since"
_TVL_SEEN_KEY = f"{PROTOCOL}_liquid_tvl_below_seen"
_TVL_BREACH_KEY = f"{PROTOCOL}_liquid_tvl_breach"

_REGISTRY_ABI = [view("getTypeFarms", ["address[]"], ["uint256"])]
_FARM_ABI = [view("liquidity", ["uint256"]), view("assetToken", ["address"])]
_ERC20_ABI = [
    view("decimals", ["uint8"]),
    view("symbol", ["string"]),
    view("totalSupply", ["uint256"]),
    view("balanceOf", ["uint256"], ["address"]),
]
_ACCOUNTING_ABI = [view("totalAssetsValue", ["uint256"])]


@dataclass(frozen=True)
class LiquidSnapshot:
    """Withdrawable liquidity and the two denominators it is judged against."""

    liquidity_usd: Decimal
    free_supply_usd: Decimal
    tvl_usd: Decimal
    block_number: int
    # Farms with nonzero liquidity whose asset is not a known USD stable.
    # Their tokens are not counted, so liquidity_usd is a lower bound.
    unpriced: tuple[str, ...] = ()

    @property
    def coverage(self) -> Decimal | None:
        """Liquidity divided by iUSD outside the locking and unwinding contracts."""
        if self.free_supply_usd <= 0:
            return None
        return self.liquidity_usd / self.free_supply_usd


def fetch_liquid_snapshot(client: Web3Client, block_number: int) -> LiquidSnapshot:
    """Sum liquid-farm ``liquidity()`` and read free iUSD and TVL at one block.

    Args:
        client: Ethereum RPC client.
        block_number: Block used for every read.

    Returns:
        Liquidity, free iUSD supply, and accounting TVL in dollars. Farms whose
        asset is not a known USD stable are omitted from the sum and named on
        ``unpriced`` when they still hold liquidity. A zero balance is ignored,
        so one unknown asset cannot hide the other farms' withdrawable liquidity.
    """
    registry = client.get_contract(FARM_REGISTRY, _REGISTRY_ABI)
    farms = registry.functions.getTypeFarms(LIQUID_FARM_TYPE).call(block_identifier=block_number)
    liquidity = Decimal(0)
    unpriced: list[str] = []
    for farm in farms:
        farm_contract = client.get_contract(farm, _FARM_ABI)
        raw_liquidity = int(farm_contract.functions.liquidity().call(block_identifier=block_number))
        asset = farm_contract.functions.assetToken().call(block_identifier=block_number)
        token = client.get_contract(asset, _ERC20_ABI)
        symbol = str(token.functions.symbol().call(block_identifier=block_number))
        if symbol not in USD_STABLE_SYMBOLS:
            if raw_liquidity > 0:
                unpriced.append(f"{symbol} farm {farm} asset {asset}")
            continue
        decimals = int(token.functions.decimals().call(block_identifier=block_number))
        liquidity += token_amount(raw_liquidity, decimals)

    iusd = client.get_contract(IUSD, _ERC20_ABI).functions
    supply = int(iusd.totalSupply().call(block_identifier=block_number))
    locked = int(iusd.balanceOf(LOCKING_CONTROLLER).call(block_identifier=block_number))
    unwinding = int(iusd.balanceOf(UNWINDING_MODULE).call(block_identifier=block_number))
    accounting = client.get_contract(ACCOUNTING, _ACCOUNTING_ABI)
    tvl = int(accounting.functions.totalAssetsValue().call(block_identifier=block_number))
    return LiquidSnapshot(
        liquidity_usd=liquidity,
        free_supply_usd=token_amount(supply - locked - unwinding, 18),
        tvl_usd=token_amount(tvl, 18),
        block_number=block_number,
        unpriced=tuple(unpriced),
    )


def _reuse_dispatch_id(key: str) -> str:
    """Return the emergency id stored for this breach, creating it before the send."""
    stored = get_last_value_for_key_from_file(cache_filename, key)
    if isinstance(stored, str) and stored not in {"", "0"}:
        return stored
    dispatch_id = uuid4().hex
    write_last_value_with_timestamp_to_file(cache_filename, key, dispatch_id)
    return dispatch_id


def _clear_dispatch_id(key: str) -> None:
    """Drop a stored emergency id once the breach is delivered or has recovered."""
    stored = get_last_value_for_key_from_file(cache_filename, key)
    if isinstance(stored, str) and stored not in {"", "0"}:
        write_last_value_with_timestamp_to_file(cache_filename, key, 0)


def _coverage_message(snapshot: LiquidSnapshot, coverage: Decimal) -> str:
    return (
        "📉 *Infinifi Liquid Coverage Alert*\n\n"
        f"Withdrawable liquidity is {coverage:.2%} of iUSD outside the locking and unwinding "
        f"contracts, below {COVERAGE_MIN:.0%}.\n"
        f"Liquidity: {usd(snapshot.liquidity_usd)}\n"
        f"Free iUSD: {usd(snapshot.free_supply_usd)}\n"
        f"TVL: {usd(snapshot.tvl_usd)}\n"
        f"Block: {snapshot.block_number}\n"
        f"Farms: {address_link(FARM_REGISTRY)}"
    )


def _tvl_message(snapshot: LiquidSnapshot, since: int) -> str:
    started = datetime.fromtimestamp(since, UTC).strftime("%d/%m/%Y %H:%M UTC")
    ratio = snapshot.liquidity_usd / snapshot.tvl_usd if snapshot.tvl_usd > 0 else Decimal(0)
    return (
        "📉 *Infinifi Liquidity Below 5% of TVL*\n\n"
        f"Withdrawable liquidity has stayed under {TVL_RATIO_MIN:.0%} of TVL for seven days "
        f"(since {started}).\n"
        f"Liquidity: {usd(snapshot.liquidity_usd)} ({ratio:.2%} of TVL)\n"
        f"TVL: {usd(snapshot.tvl_usd)}\n"
        f"Block: {snapshot.block_number}\n\n"
        "This is the risk report's reassessment line. It does not by itself zero Morpho caps."
    )


def check_liquid_coverage(snapshot: LiquidSnapshot, now: int | None = None) -> None:
    """Alert when withdrawable liquidity fails either coverage line.

    The 10% free-iUSD line alerts once per breach and re-arms after recovery or
    a monitoring gap. A skipped Telegram send leaves that latch open and retries
    with the same emergency id, so a failed delivery does not open a second
    withdrawal after the destination cooldown. The 5%-of-TVL line alerts once the
    breach has been observed for seven days of readings at most three hours apart,
    and stays quiet until liquidity recovers. A longer gap restarts that clock.
    It does not emergency-dispatch: a week of thin liquidity is a reassessment,
    not a confirmed loss. An unpriced farm makes the liquidity figure a lower
    bound, so a low reading is not dispatched and does not latch; a healthy
    lower bound still clears an open coverage breach.

    Args:
        snapshot: Liquidity, free supply, and TVL from one block.
        now: Unix time used for the seven-day clock. Defaults to the current time.
    """
    if now is None:
        now = int(datetime.now(UTC).timestamp())

    coverage = snapshot.coverage
    if coverage is None:
        send_error_message(
            "Infinifi free iUSD supply is zero; liquid coverage check skipped",
            PROTOCOL,
        )
    elif snapshot.unpriced and coverage >= COVERAGE_MIN:
        # Excluded liquidity can only raise coverage, so this lower bound is healthy.
        write_last_value_with_timestamp_to_file(cache_filename, _COVERAGE_KEY, 0)
        _clear_dispatch_id(_COVERAGE_DISPATCH_KEY)
    elif snapshot.unpriced:
        logger.warning("Liquid coverage left unchanged; unpriced farms: %s", "; ".join(snapshot.unpriced))
    else:
        logger.info(
            "Liquid coverage %.2f%% ($%s / $%s free iUSD)",
            coverage * 100,
            f"{snapshot.liquidity_usd:,.2f}",
            f"{snapshot.free_supply_usd:,.2f}",
        )
        breached = coverage < COVERAGE_MIN
        last = int(
            get_fresh_last_value_for_key_from_file(cache_filename, _COVERAGE_KEY, HOURLY_CACHE_STALE_AFTER_SECONDS)
        )
        latched = breached
        if breached and last == 0:
            # A skipped alert leaves the latch open and reuses this emergency id.
            dispatch_id = _reuse_dispatch_id(_COVERAGE_DISPATCH_KEY)
            latched = send_alert(
                Alert(
                    AlertSeverity.HIGH,
                    _coverage_message(snapshot, coverage),
                    PROTOCOL,
                    dispatch_id=dispatch_id,
                )
            )
            if latched:
                _clear_dispatch_id(_COVERAGE_DISPATCH_KEY)
        elif not breached:
            _clear_dispatch_id(_COVERAGE_DISPATCH_KEY)
        write_last_value_with_timestamp_to_file(cache_filename, _COVERAGE_KEY, 1 if latched else 0)

    if snapshot.unpriced:
        return

    below_tvl = snapshot.tvl_usd > 0 and snapshot.liquidity_usd < snapshot.tvl_usd * TVL_RATIO_MIN
    since = int(get_last_value_for_key_from_file(cache_filename, _TVL_SINCE_KEY) or 0)
    last_seen = int(get_last_value_for_key_from_file(cache_filename, _TVL_SEEN_KEY) or 0)
    alerted = int(get_last_value_for_key_from_file(cache_filename, _TVL_BREACH_KEY) or 0)
    if not below_tvl:
        write_last_value_with_timestamp_to_file(cache_filename, _TVL_SINCE_KEY, 0)
        write_last_value_with_timestamp_to_file(cache_filename, _TVL_SEEN_KEY, 0)
        write_last_value_with_timestamp_to_file(cache_filename, _TVL_BREACH_KEY, 0)
        return
    # A gap longer than the hourly freshness window is time we did not observe.
    # It does not count toward the seven days.
    if last_seen <= 0 or since <= 0 or now - last_seen > HOURLY_CACHE_STALE_AFTER_SECONDS:
        since = now
    write_last_value_with_timestamp_to_file(cache_filename, _TVL_SINCE_KEY, since)
    write_last_value_with_timestamp_to_file(cache_filename, _TVL_SEEN_KEY, now)
    if now - since >= TVL_RATIO_DURATION_SECONDS and alerted == 0:
        if send_alert(Alert(AlertSeverity.HIGH, _tvl_message(snapshot, since), PROTOCOL, dispatch=False)):
            write_last_value_with_timestamp_to_file(cache_filename, _TVL_BREACH_KEY, 1)
