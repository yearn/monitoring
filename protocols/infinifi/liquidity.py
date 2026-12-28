"""Withdrawable InfiniFi liquidity, read from liquid farms rather than the API.

The sum covers the farms a redemption draws on: the redemption hook's list, less
any that are paused. Summing ``liquidity()`` excludes positions the API still
books as liquid, such as a Morpho vault whose ``liquidity()`` is zero. A farm in
``FarmRegistry.getTypeFarms(1)`` that redemptions cannot use is reported apart.
Coverage is that sum divided by
iUSD that is neither locked nor unwinding: the iUSD that can actually ask to
be redeemed. A second line watches liquidity staying under 5% of on-chain TVL
for seven days, which is the reassessment trigger from the December 2026
risk review.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from protocols.infinifi.common import (
    ACCOUNTING,
    FARM_REGISTRY,
    IUSD,
    LIQUID_FARM_TYPE,
    LOCKING_CONTROLLER,
    UNWINDING_MODULE,
    USD_STABLE_SYMBOLS,
    batch_call,
    token_amount,
    usd,
    view,
)
from protocols.infinifi.redemption_path import ExcludedFarm, RedemptionPath
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.formatting import address_link
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.liquidity")

COVERAGE_MIN = Decimal("0.08")
COVERAGE_CRITICAL_MIN = Decimal("0.03")
TVL_RATIO_MIN = Decimal("0.05")
TVL_RATIO_DURATION_SECONDS = 7 * 24 * 60 * 60

_COVERAGE_KEY = f"{PROTOCOL}_liquid_coverage_breach"
_COVERAGE_DISPATCH_KEY = f"{PROTOCOL}_liquid_coverage_dispatch_id"
_CRITICAL_KEY = f"{PROTOCOL}_liquid_coverage_critical_breach"
_CRITICAL_DISPATCH_KEY = f"{PROTOCOL}_liquid_coverage_critical_dispatch_id"
_CALL_REVERT = (ContractLogicError, BadFunctionCallOutput)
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
    # Farms whose liquidity() reverted. Counted as zero and named in the alert.
    unreadable: tuple[str, ...] = ()
    # Farms with liquidity that redemptions cannot use. Not part of liquidity_usd.
    excluded: tuple[ExcludedFarm, ...] = ()
    # Farms confirmed to be empty or usable by redemptions at this block.
    reachable: tuple[str, ...] = ()
    # Farms in liquidity_usd whose pause could not be read. Redemptions may not be
    # able to use them, so they make it an upper bound.
    unconfirmed: tuple[str, ...] = ()
    # False when the hook's farm list could not be read. liquidity_usd is then the
    # registered liquid farms, which can be above or below what redemptions can use.
    farms_known: bool = True

    @property
    def coverage(self) -> Decimal | None:
        """Liquidity divided by iUSD outside the locking and unwinding contracts."""
        if self.free_supply_usd <= 0:
            return None
        return self.liquidity_usd / self.free_supply_usd


def _liquidity_by_farm(
    client: Web3Client, farms: list[str], contracts: list, block_number: int
) -> dict[str, int | None]:
    """Return each farm's raw liquidity. A reverting farm is ``None`` and counts as zero.

    A transport failure still propagates, so an RPC hiccup cannot look like empty liquidity.
    """
    calls = [contract.functions.liquidity() for contract in contracts]
    try:
        raw = batch_call(client, calls, block_number)
        return {farm: int(value) for farm, value in zip(farms, raw, strict=True)}
    except _CALL_REVERT:
        pass
    except Exception as error:
        logger.warning("Liquid farm batch failed (%s); reading farms one by one", error)
    found: dict[str, int | None] = {}
    for farm, contract in zip(farms, contracts, strict=True):
        try:
            found[farm] = int(contract.functions.liquidity().call(block_identifier=block_number))
        except _CALL_REVERT:
            found[farm] = None
    return found


def fetch_liquid_snapshot(client: Web3Client, block_number: int, path: RedemptionPath) -> LiquidSnapshot:
    """Sum the ``liquidity()`` redemptions can use and read free iUSD and TVL at one block.

    Args:
        client: Ethereum RPC client.
        block_number: Block used for every read.
        path: Farms redemptions draw on, read at the same block. Without a readable
            list, every registered liquid farm is counted and ``farms_known`` is False.

    Returns:
        Liquidity, free iUSD supply, and accounting TVL in dollars. Farms whose
        asset is not a known USD stable are omitted from the sum and named on
        ``unpriced`` when they still hold liquidity. A zero balance is ignored,
        so one unknown asset cannot hide the other farms' withdrawable liquidity.
    """
    registry = client.get_contract(FARM_REGISTRY, _REGISTRY_ABI)
    iusd = client.get_contract(IUSD, _ERC20_ABI)
    accounting = client.get_contract(ACCOUNTING, _ACCOUNTING_ABI)
    raw_farms, supply, locked, unwinding, tvl = batch_call(
        client,
        [
            registry.functions.getTypeFarms(LIQUID_FARM_TYPE),
            iusd.functions.totalSupply(),
            iusd.functions.balanceOf(LOCKING_CONTROLLER),
            iusd.functions.balanceOf(UNWINDING_MODULE),
            accounting.functions.totalAssetsValue(),
        ],
        block_number,
    )
    counted = set(raw_farms if path.farms is None else path.farms)
    farms = list(dict.fromkeys([*(path.farms or ()), *path.paused_farms, *raw_farms]))
    contracts = [client.get_contract(farm, _FARM_ABI) for farm in farms]
    raw_liquidity = _liquidity_by_farm(client, farms, contracts, block_number)
    liquidity = Decimal(0)
    unpriced: list[str] = []
    excluded: list[ExcludedFarm] = []
    unconfirmed: list[str] = []
    unreadable = [farm for farm, raw in raw_liquidity.items() if raw is None and farm in counted]
    # A farm counted without a readable list or pause is not known to be usable.
    usable = set(path.farms or ()) - set(path.unknown_farms)
    reachable = [farm for farm, raw in raw_liquidity.items() if raw == 0 or (raw is not None and farm in usable)]
    readable = [
        (farm, contract, raw)
        for farm, contract, raw in (
            (farm, contract, raw_liquidity[farm]) for farm, contract in zip(farms, contracts, strict=True)
        )
        if raw is not None and raw > 0
    ]
    if readable:
        assets = batch_call(
            client, [contract.functions.assetToken() for _farm, contract, _raw in readable], block_number
        )
        tokens = [client.get_contract(asset, _ERC20_ABI) for asset in assets]
        symbols = batch_call(client, [token.functions.symbol() for token in tokens], block_number)
        priced = [
            (farm, raw, asset, token)
            for (farm, _contract, raw), asset, token, symbol in zip(readable, assets, tokens, symbols, strict=True)
            if str(symbol) in USD_STABLE_SYMBOLS
        ]
        for (farm, _contract, raw), asset, symbol in zip(readable, assets, symbols, strict=True):
            if str(symbol) not in USD_STABLE_SYMBOLS and farm in counted:
                unpriced.append(f"{symbol} farm {farm} asset {asset}")
        if priced:
            decimals = batch_call(
                client, [token.functions.decimals() for _farm, _raw, _asset, token in priced], block_number
            )
            for (farm, raw, _asset, _token), places in zip(priced, decimals, strict=True):
                amount = token_amount(int(raw), int(places))
                if farm in counted:
                    liquidity += amount
                    if farm in path.unknown_farms:
                        unconfirmed.append(farm)
                else:
                    excluded.append(ExcludedFarm(farm, amount, farm in path.paused_farms))

    return LiquidSnapshot(
        liquidity_usd=liquidity,
        free_supply_usd=token_amount(int(supply) - int(locked) - int(unwinding), 18),
        tvl_usd=token_amount(int(tvl), 18),
        block_number=block_number,
        unpriced=tuple(unpriced),
        unreadable=tuple(unreadable),
        excluded=tuple(excluded),
        reachable=tuple(reachable),
        unconfirmed=tuple(unconfirmed),
        farms_known=path.farms is not None,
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
        f"Farms: {address_link(FARM_REGISTRY)}" + _farm_notes(snapshot)
    )


def _critical_message(snapshot: LiquidSnapshot, coverage: Decimal) -> str:
    return (
        "🚨 *Infinifi Liquid Coverage Critical*\n\n"
        f"Withdrawable liquidity is {coverage:.2%} of iUSD outside the locking and unwinding "
        f"contracts, below {COVERAGE_CRITICAL_MIN:.0%}.\n"
        f"Liquidity: {usd(snapshot.liquidity_usd)}\n"
        f"Free iUSD: {usd(snapshot.free_supply_usd)}\n"
        f"TVL: {usd(snapshot.tvl_usd)}\n"
        f"Block: {snapshot.block_number}\n"
        f"Farms: {address_link(FARM_REGISTRY)}"
        + _farm_notes(snapshot)
        + f"\n\nThis is the collapse line. It replaces the {COVERAGE_MIN:.0%} coverage alert while it lasts."
    )


def _farm_notes(snapshot: LiquidSnapshot) -> str:
    """Name the farms left out of the liquidity figure, or counted without confirmation."""
    lines = ""
    if snapshot.unreadable:
        names = ", ".join(address_link(farm) for farm in snapshot.unreadable)
        lines += f"\nFarms counted as zero because liquidity() reverted: {names}"
    if snapshot.unconfirmed:
        names = ", ".join(address_link(farm) for farm in snapshot.unconfirmed)
        lines += f"\nCounted, but redemptions may not reach them: {names}"
    if snapshot.excluded:
        lines += "\nNot usable by redemptions:\n" + "\n".join(f"- {item.description}" for item in snapshot.excluded)
    return lines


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


def _refresh_stored(key: str) -> None:
    """Rewrite a latch so a gap does not look like a recovery."""
    stored = get_last_value_for_key_from_file(cache_filename, key)
    write_last_value_with_timestamp_to_file(cache_filename, key, 0 if stored == 0 else stored)


def _raise_latched(key: str, dispatch_key: str, breached: bool, alert: Alert | None = None) -> bool:
    """Alert per breach, then remind while it lasts. A skipped first send keeps the same emergency id."""
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, key, HOURLY_CACHE_STALE_AFTER_SECONDS))
    latched = breached
    if breached and last == 0:
        if alert is None:
            raise ValueError(f"missing alert for {key}")
        dispatch_id = _reuse_dispatch_id(dispatch_key)
        latched = send_alert(
            Alert(
                alert.severity,
                alert.message,
                alert.protocol,
                dispatch=alert.dispatch,
                dispatch_id=dispatch_id,
            )
        )
        if latched:
            _clear_dispatch_id(dispatch_key)
            mark_alert_sent(key)
    elif breached and alert is not None:
        remind_if_due(key, alert)
    elif not breached:
        _clear_dispatch_id(dispatch_key)
    write_last_value_with_timestamp_to_file(cache_filename, key, 1 if latched else 0)
    return latched


def check_liquid_coverage(snapshot: LiquidSnapshot, now: int | None = None) -> None:
    """Alert when withdrawable liquidity fails either coverage line.

    The 8% free-iUSD line alerts once per breach and re-arms after recovery or
    a monitoring gap. Coverage below 3% of free iUSD sends a CRITICAL alert,
    including after the 8% alert has already latched. A skipped Telegram send
    leaves that latch open and retries with the same emergency id, so a failed
    delivery does not open a second withdrawal after the destination cooldown.
    The 5%-of-TVL line alerts once the
    breach has been observed for seven days of readings at most three hours apart.
    A longer gap restarts that clock. It does not emergency-dispatch: a week of
    thin liquidity is a reassessment, not a confirmed loss. While a breach lasts,
    HIGH repeats every 24 hours and CRITICAL every 6, without dispatching. An
    unpriced farm makes the liquidity figure a lower bound, so a low reading is not
    dispatched and does not latch; a healthy lower bound still clears an open
    coverage breach. An unconfirmed farm makes it an upper bound, so a low reading
    alerts as usual and a healthy one leaves every open breach as it is. Without
    the hook's farm list the figure is not a bound either way, so nothing changes.

    Args:
        snapshot: Liquidity, free supply, and TVL from one block.
        now: Unix time used for the seven-day clock. Defaults to the current time.
    """
    if now is None:
        now = int(datetime.now(UTC).timestamp())

    overstated = bool(snapshot.unconfirmed)
    coverage = snapshot.coverage
    if coverage is None:
        send_error_message(
            "Infinifi free iUSD supply is zero; liquid coverage check skipped",
            PROTOCOL,
        )
    elif not snapshot.farms_known:
        logger.warning("Liquid coverage left unchanged; the redemption farm list could not be read")
        _refresh_stored(_COVERAGE_KEY)
        _refresh_stored(_CRITICAL_KEY)
    elif snapshot.unpriced and coverage >= COVERAGE_MIN and not overstated:
        # Excluded liquidity can only raise coverage, so this lower bound is healthy.
        write_last_value_with_timestamp_to_file(cache_filename, _COVERAGE_KEY, 0)
        _clear_dispatch_id(_COVERAGE_DISPATCH_KEY)
    elif snapshot.unpriced or (overstated and coverage >= COVERAGE_MIN):
        logger.warning(
            "Liquid coverage left unchanged; unpriced or unconfirmed farms: %s",
            "; ".join(snapshot.unpriced + snapshot.unconfirmed),
        )
        _refresh_stored(_COVERAGE_KEY)
        _refresh_stored(_CRITICAL_KEY)
    else:
        logger.info(
            "Liquid coverage %.2f%% ($%s / $%s free iUSD)",
            coverage * 100,
            f"{snapshot.liquidity_usd:,.2f}",
            f"{snapshot.free_supply_usd:,.2f}",
        )
        breached = coverage < COVERAGE_MIN
        critical = coverage < COVERAGE_CRITICAL_MIN
        if critical:
            if _raise_latched(
                _CRITICAL_KEY,
                _CRITICAL_DISPATCH_KEY,
                True,
                Alert(AlertSeverity.CRITICAL, _critical_message(snapshot, coverage), PROTOCOL),
            ):
                write_last_value_with_timestamp_to_file(cache_filename, _COVERAGE_KEY, 1)
                # The CRITICAL alert and its reminders cover this line too.
                mark_alert_sent(_COVERAGE_KEY)
                _clear_dispatch_id(_COVERAGE_DISPATCH_KEY)
        else:
            _raise_latched(
                _COVERAGE_KEY,
                _COVERAGE_DISPATCH_KEY,
                breached,
                Alert(AlertSeverity.HIGH, _coverage_message(snapshot, coverage), PROTOCOL),
            )
            if overstated:
                _refresh_stored(_CRITICAL_KEY)
            else:
                _raise_latched(_CRITICAL_KEY, _CRITICAL_DISPATCH_KEY, False)

    if snapshot.unpriced or not snapshot.farms_known:
        return

    below_tvl = snapshot.tvl_usd > 0 and snapshot.liquidity_usd < snapshot.tvl_usd * TVL_RATIO_MIN
    since = int(get_last_value_for_key_from_file(cache_filename, _TVL_SINCE_KEY) or 0)
    last_seen = int(get_last_value_for_key_from_file(cache_filename, _TVL_SEEN_KEY) or 0)
    alerted = int(get_last_value_for_key_from_file(cache_filename, _TVL_BREACH_KEY) or 0)
    if not below_tvl and overstated:
        return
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
    alert = Alert(AlertSeverity.HIGH, _tvl_message(snapshot, since), PROTOCOL, dispatch=False)
    if now - since < TVL_RATIO_DURATION_SECONDS:
        return
    if alerted:
        remind_if_due(_TVL_BREACH_KEY, alert)
    elif send_alert(alert):
        write_last_value_with_timestamp_to_file(cache_filename, _TVL_BREACH_KEY, 1)
        mark_alert_sent(_TVL_BREACH_KEY)
