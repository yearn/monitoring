from decimal import Decimal
from math import isfinite
from uuid import uuid4

from web3 import Web3

from protocols.infinifi.liquidity import check_liquid_coverage, fetch_liquid_snapshot
from protocols.infinifi.redemption_path import check_excluded_farms, check_redemption_path, fetch_redemption_path
from protocols.infinifi.redemptions import check_redemption_queue, fetch_redemption_queue
from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    cache_key_is_stale,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.config import Config
from utils.http_client import fetch_json
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager

# Constants
PROTOCOL = "infinifi"
logger = get_logger(PROTOCOL)

IUSD_ADDRESS = Web3.to_checksum_address("0x48f9e38f3070AD8945DFEae3FA70987722E3D89c")
IUSD_DECIMALS = 18
# Accounting.totalAssetsValue() is the USD value (WAD) of all farms, including L2 deposits
# mirrored by mainnet OutlandVaults. The API TVL is this same value, read at an unknown block.
ACCOUNTING_ADDRESS = Web3.to_checksum_address("0x7A5C5dbA4fbD0e1e1A2eCDBe752fAe55f6E842B3")
ACCOUNTING_ABI = [
    {
        "name": "totalAssetsValue",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]

BACKING_PER_IUSD_MIN = 0.999
MINT_THRESHOLD_PERCENT = Decimal(Config.get_env("IUSD_LARGE_MINT_THRESHOLD_PERCENT", "0.05"))
REDEMPTION_TO_LIQUID_RATIO_MAX = Decimal("0.8")
FARM_RATIO_CHANGE_ALERT_THRESHOLD = 0.30
FARM_RATIO_ACTIVATION_ALERT_THRESHOLD = 0.03
FARM_RATIO_MIN_TVL_ALERT = 0.01

# API Configuration
API_BASE_URL = "https://api.infinifi.xyz"
API_PROTOCOL_DATA = "/api/protocol/data"


def fetch_api_data():
    """Fetches data from the Infinifi API."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
    }
    return fetch_json(f"{API_BASE_URL}{API_PROTOCOL_DATA}", headers=headers, timeout=10)


def to_float(value, default=0.0):
    try:
        number = float(value)
    except TypeError, ValueError:
        return default
    return number if isfinite(number) else default


def parse_amount(value: object) -> float | None:
    """Parse a finite, non-negative API amount.

    Args:
        value: Raw API value.

    Returns:
        The amount, or None when it is missing or invalid.
    """
    amount = to_float(value, default=float("nan"))
    return amount if isfinite(amount) and amount >= 0 else None


def _reuse_dispatch_id(cache_key: str) -> str:
    """Return the emergency id stored for this breach, creating it before the send."""
    key = f"{cache_key}_dispatch_id"
    stored = get_last_value_for_key_from_file(cache_filename, key)
    if isinstance(stored, str) and stored not in {"", "0"}:
        return stored
    dispatch_id = uuid4().hex
    write_last_value_with_timestamp_to_file(cache_filename, key, dispatch_id)
    return dispatch_id


def _clear_dispatch_id(cache_key: str) -> None:
    """Drop a stored emergency id once the breach is delivered or has recovered."""
    key = f"{cache_key}_dispatch_id"
    stored = get_last_value_for_key_from_file(cache_filename, key)
    if isinstance(stored, str) and stored not in {"", "0"}:
        write_last_value_with_timestamp_to_file(cache_filename, key, 0)


def send_breach_alert_once(cache_key, alert_message, severity=AlertSeverity.HIGH):
    """Alert per breach, then remind while it lasts (see ``utils.alert_reminder``).

    A skipped Telegram send of the first alert retries with the same emergency id.
    """
    last_state = int(
        get_fresh_last_value_for_key_from_file(cache_filename, cache_key, HOURLY_CACHE_STALE_AFTER_SECONDS)
    )
    if last_state == 0:
        dispatch_id = _reuse_dispatch_id(cache_key)
        if not send_alert(Alert(severity, alert_message, PROTOCOL, dispatch_id=dispatch_id)):
            return
        _clear_dispatch_id(cache_key)
        mark_alert_sent(cache_key)
    else:
        remind_if_due(cache_key, Alert(severity, alert_message, PROTOCOL))
    write_last_value_with_timestamp_to_file(cache_filename, cache_key, 1)


def clear_breach_state(cache_key):
    write_last_value_with_timestamp_to_file(cache_filename, cache_key, 0)
    _clear_dispatch_id(cache_key)


def _refresh_breach(cache_key: str) -> None:
    """Keep an open latch from expiring while the liquidity sum is only a bound."""
    stored = get_last_value_for_key_from_file(cache_filename, cache_key)
    write_last_value_with_timestamp_to_file(cache_filename, cache_key, 0 if stored == 0 else stored)


def _format_iusd_units(raw_value: int) -> Decimal:
    return Decimal(raw_value) / (Decimal(10) ** IUSD_DECIMALS)


def main():
    client = ChainManager.get_client(Chain.MAINNET)
    erc20_abi = load_abi("common-abi/ERC20.json")

    iusd_contract = client.get_contract(IUSD_ADDRESS, erc20_abi)
    accounting_contract = client.get_contract(ACCOUNTING_ADDRESS, ACCOUNTING_ABI)

    try:
        # --- 1. iUSD Supply and On-chain Backing ---
        # Both sides of the backing ratio are read at the same block. The API TVL can
        # lag a mint by several blocks, which made API TVL / live supply drop by the
        # minted amount (false backing alert at block 26205879).
        supply_block_number = int(client.eth.block_number)
        iusd_supply_raw = int(iusd_contract.functions.totalSupply().call(block_identifier=supply_block_number))

        iusd_supply = iusd_supply_raw / (10**IUSD_DECIMALS)

        onchain_backing: float | None = None
        try:
            onchain_backing = (
                int(accounting_contract.functions.totalAssetsValue().call(block_identifier=supply_block_number)) / 1e18
            )
        except Exception as e:
            logger.warning("Accounting.totalAssetsValue() failed at block %s: %s", supply_block_number, e)
            send_error_message(
                f"Infinifi Accounting.totalAssetsValue() failed at block {supply_block_number}; backing check skipped: {e}",
                PROTOCOL,
            )

        # --- 2. Fetch API Data ---
        liquid_reserves: float | None = None
        total_backing = 0.0
        farms = []
        # target_reserve_ratio = 0
        # target_illiquid_ratio = 0
        api_data = fetch_api_data()

        if not api_data:
            logger.warning("No API data received.")
        elif api_data.get("code") != "OK" or "data" not in api_data:
            logger.warning("API Data format unexpected. Code: %s", api_data.get("code"))
        else:
            stats = api_data["data"]["stats"]
            # Extract Liquid Reserves & TVL (using 'asset' key for USDC)
            asset_stats = stats.get("asset")

            if asset_stats:
                liquid_reserves = parse_amount(asset_stats.get("totalLiquidAssetNormalized"))
                total_backing = parse_amount(asset_stats.get("totalTVLAssetNormalized")) or 0.0

            farms = api_data["data"].get("farms", [])

            # params = api_data["data"].get("params", {})
            # target_reserve_ratio = to_float(params.get("reserveRatio"))
            # target_illiquid_ratio = to_float(params.get("illiquidTargetRatio"))

        logger.info(
            "--- Infinifi Stats ---\niUSD Supply:     $%s\nSupply Block:    %s",
            f"{iusd_supply:,.2f}",
            supply_block_number,
        )

        if liquid_reserves is not None:
            logger.info("Liquid Reserves: $%s", f"{liquid_reserves:,.2f}")
        else:
            logger.info("Liquid Reserves: [Data Not Available]")

        if total_backing > 0:
            logger.info("Total Backing:   $%s", f"{total_backing:,.2f}")
        else:
            logger.info("Total Backing:   [Data Not Available]")

        if liquid_reserves is not None and total_backing > 0:
            # Calculate strategy assets implied if not fetched directly
            implied_strategies = total_backing - liquid_reserves
            if implied_strategies > 0:
                logger.info("Implied Strategy Assets: $%s", f"{implied_strategies:,.2f}")
            reserve_ratio = liquid_reserves / total_backing
            logger.info(
                "Liquid Ratio:    %.2f%%\nIlliquid Ratio:  %.2f%%", reserve_ratio * 100, (1 - reserve_ratio) * 100
            )

        if onchain_backing is not None and onchain_backing > 0 and iusd_supply > 0:
            backing_per_iusd = onchain_backing / iusd_supply
            logger.info("On-chain Assets: $%s\nBacking / iUSD:  %.6f", f"{onchain_backing:,.2f}", backing_per_iusd)
        else:
            backing_per_iusd = 0

        # --- Alerts ---

        # Alert 0: Large iUSD mint by supply delta (no event scanning)
        cache_key_large_mints = f"{PROTOCOL}_large_mints_last_supply"
        last_supply_cached = int(
            get_fresh_last_value_for_key_from_file(
                cache_filename, cache_key_large_mints, HOURLY_CACHE_STALE_AFTER_SECONDS
            )
        )
        if last_supply_cached > 0:
            delta_raw = iusd_supply_raw - last_supply_cached
            threshold_raw = int(last_supply_cached * MINT_THRESHOLD_PERCENT)
            if delta_raw >= threshold_raw:
                delta = _format_iusd_units(delta_raw)
                previous = _format_iusd_units(last_supply_cached)
                current = _format_iusd_units(iusd_supply_raw)
                threshold_tokens = _format_iusd_units(int(last_supply_cached * MINT_THRESHOLD_PERCENT))
                threshold_percent_display = MINT_THRESHOLD_PERCENT * Decimal(100)

                send_alert(
                    Alert(
                        AlertSeverity.LOW,
                        (
                            "*iUSD Large Mint Alert (Supply Delta)*\n\n"
                            f"Threshold: {threshold_percent_display:,.2f}% of totalSupply "
                            f"(~{threshold_tokens:,.2f} iUSD at previous supply)\n"
                            f"Supply increase: {delta:,.2f} iUSD\n"
                            f"Previous totalSupply: {previous:,.2f}\n"
                            f"Current totalSupply: {current:,.2f}\n\n"
                            "This monitor intentionally uses only totalSupply deltas (no event scanning)."
                        ),
                        PROTOCOL,
                    )
                )
        write_last_value_with_timestamp_to_file(cache_filename, cache_key_large_mints, iusd_supply_raw)

        # Alert 1: withdrawable liquidity, not the API's booked liquid figure.
        # The API counts farms whose liquidity() is zero. Only farms the redemption
        # hook can use are summed. Redemption pressure uses the
        # same on-chain sum so the ratio is not diluted by that book value.
        onchain_liquidity: Decimal | None = None
        liquidity_overstated = False
        try:
            path = fetch_redemption_path(client, supply_block_number)
            check_redemption_path(path, supply_block_number)
            snapshot = fetch_liquid_snapshot(client, supply_block_number, path)
            check_excluded_farms(snapshot.excluded, snapshot.reachable, supply_block_number)
            if snapshot.unpriced:
                send_error_message(
                    "Infinifi liquid snapshot excluded farms with an unknown asset: "
                    + "; ".join(snapshot.unpriced)
                    + ". Their liquidity is not priced as dollars. Coverage and redemption "
                    "pressure will not emergency-dispatch while the sum is only a lower bound.",
                    PROTOCOL,
                )
            if snapshot.unpriced or not snapshot.farms_known:
                # Redemption pressure uses this sum as the denominator. It may be an
                # undercount, which raises the ratio, so leave an open breach unchanged.
                onchain_liquidity = None
                _refresh_breach(f"{PROTOCOL}_redemption_pressure_breach")
            else:
                onchain_liquidity = snapshot.liquidity_usd
                liquidity_overstated = bool(snapshot.unconfirmed)
            if snapshot.unreadable:
                send_error_message(
                    "Infinifi liquid snapshot counted farms as zero because liquidity() reverted: "
                    + "; ".join(snapshot.unreadable),
                    PROTOCOL,
                )
            logger.info(
                "Withdrawable liquidity: $%s (%.2f%% of free iUSD)",
                f"{snapshot.liquidity_usd:,.2f}",
                (snapshot.coverage or 0) * 100,
            )
            check_liquid_coverage(snapshot)
        except Exception as error:
            logger.error("Liquid snapshot failed: %s", error)
            send_error_message(
                f"Infinifi liquid snapshot failed at block {supply_block_number}; "
                f"redemption path, coverage, and redemption pressure checks may be incomplete: {error}",
                PROTOCOL,
            )

        # Alert 2 and Alert 3 intentionally disabled:
        # reserveRatio and illiquidTargetRatio have been persistently violated since inception,
        # so they are not useful for actionable alerting.
        #
        # # Alert 2: Reserve ratio below protocol target
        # if target_reserve_ratio > 0 and total_backing > 0:
        #     send_breach_alert_once(
        #         cache_key=f"{PROTOCOL}_reserve_ratio_breach",
        #         alert_message=(
        #             "⚠️ *Infinifi Reserve Ratio Breach*\n\n"
        #             f"Liquid ratio is {reserve_ratio:.2%}, below target {target_reserve_ratio:.2%}.\n"
        #             f"Liquid: ${liquid_reserves:,.2f}\nTotal backing: ${total_backing:,.2f}"
        #         ),
        #     )
        #
        # # Alert 3: Illiquid allocation above protocol target
        # if target_illiquid_ratio > 0 and total_backing > 0:
        #     send_breach_alert_once(
        #         cache_key=f"{PROTOCOL}_illiquid_ratio_breach",
        #         alert_message=(
        #             "⚠️ *Infinifi Illiquid Allocation Breach*\n\n"
        #             f"Illiquid ratio is {illiquid_ratio:.2%}, above target {target_illiquid_ratio:.2%}.\n"
        #             f"Illiquid assets: ${max(total_backing - liquid_reserves, 0):,.2f}"
        #         ),
        #     )

        # Alert 4: Backing per iUSD below expected level (loss signal)
        if backing_per_iusd > 0:
            cache_key_backing = f"{PROTOCOL}_backing_per_iusd_breach"
            if backing_per_iusd < BACKING_PER_IUSD_MIN:
                send_breach_alert_once(
                    cache_key=cache_key_backing,
                    severity=AlertSeverity.CRITICAL,
                    alert_message=(
                        "🚨 *Infinifi Backing Alert*\n\n"
                        f"Backing per iUSD is {backing_per_iusd:.6f}, below {BACKING_PER_IUSD_MIN:.3f}.\n"
                        f"Accounting assets: ${onchain_backing:,.2f}\n"
                        f"iUSD supply: {iusd_supply:,.2f}\n"
                        f"Block: {supply_block_number}"
                    ),
                )
            else:
                clear_breach_state(cache_key_backing)

        # Alert 5: Only unfunded queued redemptions compete for withdrawable liquidity.
        pending_redemptions: Decimal | None = None
        try:
            queue = fetch_redemption_queue(client, supply_block_number)
            pending_redemptions = queue.unfunded_usd
            check_redemption_queue(queue.length, queue.pending_claims, queue.enqueued, queue.asset_decimals)
        except Exception as error:
            logger.error("Redemption queue read failed: %s", error)
            send_error_message(
                f"Infinifi redemption queue read failed at block {supply_block_number}: {error}",
                PROTOCOL,
            )

        if onchain_liquidity is not None and pending_redemptions is None:
            logger.warning("Pending redemptions unavailable; redemption pressure breach left unchanged")
        elif onchain_liquidity is not None and pending_redemptions is not None:
            cache_key_redemption = f"{PROTOCOL}_redemption_pressure_breach"
            if onchain_liquidity > 0:
                redemption_to_liquid = pending_redemptions / onchain_liquidity
                ratio_display = f"{redemption_to_liquid:.2%}"
            else:
                redemption_to_liquid = Decimal("Infinity") if pending_redemptions > 0 else Decimal(0)
                ratio_display = "unbounded (no withdrawable liquidity)"
            if redemption_to_liquid > REDEMPTION_TO_LIQUID_RATIO_MAX:
                send_breach_alert_once(
                    cache_key=cache_key_redemption,
                    alert_message=(
                        "⚠️ *Infinifi Redemption Pressure Alert*\n\n"
                        f"Pending/Liquid ratio is {ratio_display}, above {REDEMPTION_TO_LIQUID_RATIO_MAX:.0%}.\n"
                        f"Unfunded redemptions: ${pending_redemptions:,.2f}\n"
                        f"Withdrawable liquidity: ${onchain_liquidity:,.2f}"
                    ),
                )
            elif liquidity_overstated:
                # The true ratio may be higher, so this reading does not show a recovery.
                _refresh_breach(cache_key_redemption)
            else:
                clear_breach_state(cache_key_redemption)

        # Alert 6: Farm allocation ratio changed by more than FARM_RATIO_CHANGE_ALERT_THRESHOLD since last run.
        # ratio = farm assets / total TVL
        if total_backing > 0 and farms:
            moved_farms = []
            activated_farms = []

            for farm in farms:
                farm_assets = to_float(farm.get("assetsNormalized"))
                farm_ratio = farm_assets / total_backing if total_backing > 0 else 0
                farm_address = farm.get("address", "unknown")
                farm_label = farm.get("label", farm.get("name", farm_address))
                cache_key_farm_ratio = f"{PROTOCOL}_farm_ratio_{farm_address.lower()}"

                last_ratio_raw = get_last_value_for_key_from_file(cache_filename, cache_key_farm_ratio)
                last_ratio = to_float(last_ratio_raw)
                if last_ratio > 0 and cache_key_is_stale(
                    cache_filename, cache_key_farm_ratio, HOURLY_CACHE_STALE_AFTER_SECONDS
                ):
                    write_last_value_with_timestamp_to_file(cache_filename, cache_key_farm_ratio, farm_ratio)
                    continue

                if last_ratio > 0:
                    ratio_change_pct = abs(farm_ratio - last_ratio) / last_ratio
                    # skip farm if ratio change is less than 1% of TVL
                    if (
                        ratio_change_pct > FARM_RATIO_CHANGE_ALERT_THRESHOLD
                        and max(last_ratio, farm_ratio) >= FARM_RATIO_MIN_TVL_ALERT
                    ):
                        moved_farms.append(
                            {
                                "label": farm_label,
                                "last_ratio": last_ratio,
                                "new_ratio": farm_ratio,
                                "change_pct": ratio_change_pct,
                            }
                        )
                else:
                    # Farm had no previous ratio (or previously zero). Alert if now materially active.
                    if farm_ratio > FARM_RATIO_ACTIVATION_ALERT_THRESHOLD:
                        activated_farms.append(
                            {
                                "label": farm_label,
                                "new_ratio": farm_ratio,
                            }
                        )
                write_last_value_with_timestamp_to_file(cache_filename, cache_key_farm_ratio, farm_ratio)

            if moved_farms:
                moved_farms.sort(key=lambda x: x["change_pct"], reverse=True)
                moved_lines = [
                    (f"- {f['label']}: {f['last_ratio']:.2%} -> {f['new_ratio']:.2%} ({f['change_pct']:.2%} change)")
                    for f in moved_farms
                ]
                more_count = len(moved_farms) - 10
                if more_count > 0:
                    moved_lines.append(f"- ...and {more_count} more farms")

                send_alert(
                    Alert(
                        AlertSeverity.LOW,
                        "*Infinifi Farm Allocation Shift Alert*\n\n"
                        f"Farm allocation ratio changed by more than {FARM_RATIO_CHANGE_ALERT_THRESHOLD:.0%} "
                        "vs previous run:\n" + "\n".join(moved_lines),
                        PROTOCOL,
                    )
                )

            if activated_farms:
                activated_farms.sort(key=lambda x: x["new_ratio"], reverse=True)
                activated_lines = [f"- {f['label']}: {f['new_ratio']:.2%}" for f in activated_farms]
                more_count = len(activated_farms) - 10
                if more_count > 0:
                    activated_lines.append(f"- ...and {more_count} more farms")

                send_alert(
                    Alert(
                        AlertSeverity.LOW,
                        "*Infinifi Farm Activation Alert*\n\n"
                        f"Farms previously at 0 ratio are now above {FARM_RATIO_ACTIVATION_ALERT_THRESHOLD:.0%} "
                        "of TVL:\n" + "\n".join(activated_lines),
                        PROTOCOL,
                    )
                )

    except Exception as e:
        logger.error("Error: %s", e)
        send_error_message(f"Infinifi monitoring failed: {e}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
