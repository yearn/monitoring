"""Hourly risk checks for f(x) Protocol's fxUSD and fxSAVE on Ethereum."""

import time
from collections.abc import Callable
from decimal import Decimal

from protocols.fx.state import (
    CURVE_USDC_FXUSD,
    FEED_NAMES,
    FXSAVE,
    FXUSD,
    POOLS,
    PROTOCOL,
    STABILITY_POOL,
    WAD_DECIMALS,
    FxState,
    load_nav,
    load_state,
)
from utils.alert import Alert, AlertSeverity
from utils.breach import band_severity, deliver, latched, update_breach
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.chains import Chain
from utils.drawdown import peak_drawdown_dispatch_eligible
from utils.formatting import address_link, normalize_token_amount
from utils.logger import get_logger
from utils.web3_wrapper import ChainManager

logger = get_logger(PROTOCOL)

# Legacy V1 supply is 73.7 fxUSD and public legacy minting is closed, so any rise is
# the Operational Safe minting through the legacy treasuries.
LEGACY_SUPPLY_MAX = Decimal(74)
UNEXPLAINED_SUPPLY_MAX = Decimal(1)

COLLATERAL_RATIO_HIGH = Decimal("1.20")
COLLATERAL_RATIO_CRITICAL = Decimal("1.05")
COLLATERAL_RATIO_MARGIN = Decimal("0.02")

FXSAVE_RATE_CRITICAL_DROP_BPS = 100
NAV_MAX_DAILY_DROP = Decimal("0.0025")
NAV_DROP_MARGIN = Decimal("0.0005")
NAV_WINDOW_SECONDS = 24 * 60 * 60

POOL_FXUSD_SHARE_LOW = Decimal("0.90")
POOL_FXUSD_SHARE_HIGH = Decimal("0.95")
POOL_FXUSD_SHARE_CRITICAL = Decimal("0.98")
POOL_FXUSD_SHARE_MARGIN = Decimal("0.01")

CURVE_EMA_MAX_DEVIATION = Decimal("0.005")
CURVE_EMA_MARGIN = Decimal("0.0005")
CURVE_USDC_MIN = Decimal(2_000_000)
CURVE_USDC_MARGIN = Decimal(100_000)

KEY_RATE = "FX_FXSAVE_RATE"
KEY_RATE_PEAK = "FX_FXSAVE_RATE_PEAK"
KEY_NAV_SAMPLES = "FX_FXSAVE_NAV_SAMPLES"
KEY_NAV_BREACH_HIGH = "FX_FXSAVE_NAV_BREACH_HIGH"


# An RPC error can carry a whole response body; the full text is in the log.
MAX_ERROR_LENGTH = 300


class FxCheckError(Exception):
    """At least one f(x) check failed; the others still ran."""


class CollateralPriceError(Exception):
    """A Chainlink feed behind a collateral ratio is stale, not positive or unreadable."""


def check_oracles(state: FxState) -> None:
    """Alert when a pool reads an oracle other than the reviewed one."""
    for pool in POOLS:
        current = state.oracles[pool.address]
        alert = None
        if current.lower() != pool.expected_oracle.lower():
            alert = Alert(
                AlertSeverity.CRITICAL,
                f"*f(x) {pool.name} Price Oracle Replaced*\n"
                "A false price can mint unbacked fxUSD or liquidate healthy positions. "
                "The Emergency and Operational Safes can do this with no delay.\n"
                f"Pool: {address_link(pool.address)}\n"
                f"Expected: {address_link(pool.expected_oracle)}\n"
                f"Current: {address_link(current)}",
                PROTOCOL,
            )
        update_breach(f"FX_ORACLE_{pool.address.lower()}", alert, current.lower() if alert else "")


def check_supply(state: FxState) -> None:
    """Alert on legacy mints and on supply that no pool debt explains."""
    legacy_alert = None
    if state.legacy_supply > LEGACY_SUPPLY_MAX:
        legacy_alert = Alert(
            AlertSeverity.CRITICAL,
            "*fxUSD Legacy Supply Increased*\n"
            "fxUSD was minted through the legacy V1 treasuries, which can mint without collateral.\n"
            f"Legacy supply: {state.legacy_supply:,.2f} fxUSD (limit {LEGACY_SUPPLY_MAX:,.0f})\n"
            f"Total supply: {state.fxusd_supply:,.2f} fxUSD\n"
            f"Token: {address_link(FXUSD)}",
            PROTOCOL,
        )
    update_breach("FX_LEGACY_SUPPLY", legacy_alert)

    debt = sum((pool.debt for pool in state.long_pools), Decimal(0))
    unexplained = state.fxusd_supply - debt - state.legacy_supply
    logger.info("fxUSD supply=%s debt=%s legacy=%s", state.fxusd_supply, debt, state.legacy_supply)
    supply_alert = None
    if unexplained > UNEXPLAINED_SUPPLY_MAX:
        supply_alert = Alert(
            AlertSeverity.CRITICAL,
            "*fxUSD Supply Exceeds Recorded Debt*\n"
            f"Total supply: {state.fxusd_supply:,.2f} fxUSD\n"
            f"Long pool debt: {debt:,.2f} fxUSD\n"
            f"Legacy supply: {state.legacy_supply:,.2f} fxUSD\n"
            f"Unexplained: {unexplained:,.2f} fxUSD\n"
            f"Token: {address_link(FXUSD)}",
            PROTOCOL,
        )
    update_breach("FX_UNEXPLAINED_SUPPLY", supply_alert)


def check_collateral_ratios(state: FxState) -> None:
    """Alert when a long pool's Chainlink-priced collateral ratio is low.

    A pool priced from an unusable feed is not judged and keeps its latch: an old
    price can hide a shortfall or fake a recovery. A breach already alerted is still
    reminded. The check fails after the other pools are done.

    Raises:
        CollateralPriceError: A feed behind a pool's price cannot be used.
    """
    unpriced: list[str] = []
    for long_pool in state.long_pools:
        ratio = long_pool.collateral_ratio
        key = f"FX_COLLATERAL_RATIO_{long_pool.pool.address.lower()}"
        if long_pool.unusable_feeds:
            unpriced.append(
                f"{long_pool.pool.name} ({', '.join(f'{FEED_NAMES[feed]} {feed}' for feed in long_pool.unusable_feeds)})"
            )
            previous = latched(key)[0]
            if previous is not None:
                feeds = ", ".join(address_link(feed, label=FEED_NAMES[feed]) for feed in long_pool.unusable_feeds)
                breach = Alert(
                    previous,
                    f"*f(x) {long_pool.pool.name} Collateral Ratio Unknown*\n"
                    f"It was last below its {previous.value} limit and cannot be checked now, "
                    "because a Chainlink price is unusable.\n"
                    f"Feeds: {feeds}\n"
                    f"Debt: {long_pool.debt:,.0f} fxUSD\n"
                    f"Pool: {address_link(long_pool.pool.address)}",
                    PROTOCOL,
                )
                update_breach(key, breach)
            continue
        if ratio is None:
            update_breach(key, None)
            continue
        logger.info("%s collateral ratio: %.4f", long_pool.pool.name, ratio)
        severity = band_severity(
            ratio,
            latched(key)[0],
            high=COLLATERAL_RATIO_HIGH,
            critical=COLLATERAL_RATIO_CRITICAL,
            margin=COLLATERAL_RATIO_MARGIN,
        )
        alert = severity and Alert(
            severity,
            f"*f(x) {long_pool.pool.name} Collateral Ratio Low*\n"
            f"Ratio: {ratio:.2%} (HIGH below {COLLATERAL_RATIO_HIGH:.0%}, "
            f"CRITICAL below {COLLATERAL_RATIO_CRITICAL:.0%})\n"
            f"Collateral: ${long_pool.collateral * long_pool.price_usd:,.0f} at Chainlink prices\n"
            f"Debt: {long_pool.debt:,.0f} fxUSD\n"
            f"Pool: {address_link(long_pool.pool.address)}",
            PROTOCOL,
        )
        update_breach(key, alert or None)
    if unpriced:
        raise CollateralPriceError(f"unusable Chainlink price for {'; '.join(unpriced)}")


def check_fxsave_rate(rate: int) -> None:
    """Alert when fxSAVE's share rate falls: HIGH, or CRITICAL at 1% below its peak.

    The peak resets after each CRITICAL alert, so a loss spread over many small
    drops still escalates once.
    """
    previous = int(get_last_value_for_key_from_file(cache_filename, KEY_RATE) or 0)
    stored_peak = int(get_last_value_for_key_from_file(cache_filename, KEY_RATE_PEAK) or 0)
    logger.info("fxSAVE rate: current=%s previous=%s", rate, previous)
    new_peaks: list[int] = []
    critical = peak_drawdown_dispatch_eligible(
        previous,
        rate,
        FXSAVE_RATE_CRITICAL_DROP_BPS,
        read_peak=lambda: stored_peak,
        write_peak=new_peaks.append,
    )
    if rate < previous:
        peak = max(stored_peak, previous)
        deliver(
            Alert(
                AlertSeverity.CRITICAL if critical else AlertSeverity.HIGH,
                "*fxSAVE Share Rate Decreased*\n"
                f"Previous: {normalize_token_amount(previous, WAD_DECIMALS):.8f}\n"
                f"Current: {normalize_token_amount(rate, WAD_DECIMALS):.8f}\n"
                f"Below peak: {Decimal(peak - rate) / peak:.4%}\n"
                f"Vault: {address_link(FXSAVE)}",
                PROTOCOL,
            )
        )
    # Stored only after delivery, so a failed alert is measured the same way next run.
    for peak in new_peaks:
        write_last_value_to_file(cache_filename, KEY_RATE_PEAK, peak)
    if rate != previous:
        write_last_value_to_file(cache_filename, KEY_RATE, rate)


def _nav_samples(now: int) -> list[tuple[int, Decimal]]:
    """Return the NAV samples from the last 24 hours."""
    raw = str(get_last_value_for_key_from_file(cache_filename, KEY_NAV_SAMPLES) or "")
    samples = [entry.split("=") for entry in raw.split(";") if entry]
    return [(int(ts), Decimal(nav)) for ts, nav in samples if 0 <= now - int(ts) <= NAV_WINDOW_SECONDS]


def check_nav(nav: Decimal) -> None:
    """Alert when fxSAVE's NAV is 0.25% below its highest sample of the last 24 hours.

    The high that set off a breach is kept after it leaves the 24-hour window, so
    the breach lasts, and is reminded, until NAV is back within 0.20% of that high.
    A window that moved on would clear a loss that never recovered.
    """
    now = int(time.time())
    key = "FX_FXSAVE_NAV_DROP"
    samples = [*_nav_samples(now), (now, nav)]
    stored_high = str(get_last_value_for_key_from_file(cache_filename, KEY_NAV_BREACH_HIGH) or "")
    high = max(Decimal(stored_high or 0), *(value for _, value in samples))
    drop = (high - nav) / high
    # Once alerted, the breach holds until the drop is clearly back under the limit.
    limit = NAV_MAX_DAILY_DROP - (NAV_DROP_MARGIN if latched(key)[0] else 0)
    logger.info("fxSAVE NAV: %s (reference high %s)", nav, high)
    alert = None
    if drop >= limit:
        alert = Alert(
            AlertSeverity.HIGH,
            "*fxSAVE NAV Dropped*\n"
            f"Reference high: ${high:.6f}\n"
            f"Current: ${nav:.6f}\n"
            f"Drop: {drop:.3%} (limit {NAV_MAX_DAILY_DROP:.2%})\n"
            f"Vault: {address_link(FXSAVE)}",
            PROTOCOL,
        )
    write_last_value_to_file(cache_filename, KEY_NAV_SAMPLES, ";".join(f"{ts}={value}" for ts, value in samples))
    # Stored before the send, so an alert that fails for a day is still measured from this high.
    breach_high = str(high) if alert else ""
    if breach_high != stored_high:
        write_last_value_to_file(cache_filename, KEY_NAV_BREACH_HIGH, breach_high)
    update_breach(key, alert)


def check_pool_mix(state: FxState) -> None:
    """Alert when the Stability Pool behind fxSAVE is mostly fxUSD."""
    key = "FX_POOL_FXUSD_SHARE"
    share = state.pool_fxusd_share
    logger.info("Stability Pool fxUSD share: %.4f", share)
    severity = band_severity(
        share,
        latched(key)[0],
        high=POOL_FXUSD_SHARE_HIGH,
        critical=POOL_FXUSD_SHARE_CRITICAL,
        low=POOL_FXUSD_SHARE_LOW,
        margin=POOL_FXUSD_SHARE_MARGIN,
        above=True,
    )
    alert = severity and Alert(
        severity,
        "*fxSAVE Stability Pool Mostly fxUSD*\n"
        "fxSAVE redemptions pay out this mix, so exits to USDC depend on the Curve pool.\n"
        f"fxUSD share: {share:.1%} (info above {POOL_FXUSD_SHARE_LOW:.0%}, HIGH above {POOL_FXUSD_SHARE_HIGH:.0%}, "
        f"CRITICAL above {POOL_FXUSD_SHARE_CRITICAL:.0%})\n"
        f"Curve USDC side: {state.curve_usdc:,.0f} USDC\n"
        f"Stability Pool: {address_link(STABILITY_POOL)}",
        PROTOCOL,
    )
    update_breach(key, alert or None)


def check_curve(state: FxState) -> None:
    """Alert on an off-peg Curve EMA and on a thin USDC side."""
    logger.info("Curve EMA=%s USDC=%s", state.curve_ema, state.curve_usdc)
    ema_key, usdc_key = "FX_CURVE_EMA", "FX_CURVE_USDC"
    severity = band_severity(
        abs(state.curve_ema - 1),
        latched(ema_key)[0],
        high=CURVE_EMA_MAX_DEVIATION,
        margin=CURVE_EMA_MARGIN,
        above=True,
    )
    ema_alert = severity and Alert(
        severity,
        "*fxUSD Curve Price Off Peg*\n"
        f"EMA price: {state.curve_ema:.5f} USDC (limit ±{CURVE_EMA_MAX_DEVIATION:.1%})\n"
        "This price gates redemptions and feeds fxSAVE's NAV.\n"
        f"Curve pool: {address_link(CURVE_USDC_FXUSD)}",
        PROTOCOL,
    )
    update_breach(ema_key, ema_alert or None)

    severity = band_severity(state.curve_usdc, latched(usdc_key)[0], high=CURVE_USDC_MIN, margin=CURVE_USDC_MARGIN)
    usdc_alert = severity and Alert(
        severity,
        "*fxUSD Exit Liquidity Low*\n"
        f"Curve USDC side: {state.curve_usdc:,.0f} USDC (limit {CURVE_USDC_MIN:,.0f})\n"
        f"fxUSD supply: {state.fxusd_supply:,.0f}\n"
        f"Curve pool: {address_link(CURVE_USDC_FXUSD)}",
        PROTOCOL,
    )
    update_breach(usdc_key, usdc_alert or None)


def check_pauses(state: FxState) -> None:
    """Alert when a manager, borrowing or redemptions are paused."""
    alert = None
    if state.paused:
        alert = Alert(
            AlertSeverity.HIGH,
            "*f(x) Protocol Paused*\n"
            + "\n".join(f"- {name}" for name in state.paused)
            + "\nPools: "
            + ", ".join(address_link(pool.address, label=pool.name) for pool in POOLS),
            PROTOCOL,
        )
    update_breach("FX_PAUSED", alert, ", ".join(state.paused))


def main() -> None:
    """Run every check, then fail if any of them failed."""
    client = ChainManager.get_client(Chain.MAINNET)
    block_number = int(client.eth.block_number)
    state = load_state(client, block_number)
    checks: list[tuple[str, Callable[[], None]]] = [
        ("oracles", lambda: check_oracles(state)),
        ("supply", lambda: check_supply(state)),
        ("collateral ratios", lambda: check_collateral_ratios(state)),
        ("fxSAVE rate", lambda: check_fxsave_rate(state.fxsave_rate)),
        ("Stability Pool mix", lambda: check_pool_mix(state)),
        ("Curve", lambda: check_curve(state)),
        ("pauses", lambda: check_pauses(state)),
        ("fxSAVE NAV", lambda: check_nav(load_nav(client, block_number))),
    ]
    failed: list[str] = []
    for name, check in checks:
        try:
            check()
        except Exception as error:  # noqa: BLE001 - one failed check must not hide the others
            logger.exception("f(x) %s check failed", name)
            failed.append(f"{name} ({type(error).__name__}: {str(error)[:MAX_ERROR_LENGTH]})")
    if failed:
        raise FxCheckError(f"f(x) checks failed at block {block_number}: {', '.join(failed)}")


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
