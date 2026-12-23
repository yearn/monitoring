"""siUSD share price, loss-waterfall events, and the iUSD oracle price.

A loss that has already been applied to junior and then to siUSD leaves
``Accounting.totalAssetsValue() / iUSD supply`` near 1 again. The share price
of siUSD (``convertToAssets``) is the reading that stays down. Loss events
cover the same waterfall at the moment it runs: junior (``LossesApplied``,
``CriticalLoss``), siUSD (``VaultLoss``), and the iUSD oracle if the residual
reaches it.
"""

import json
from datetime import UTC, datetime
from uuid import uuid4

from eth_utils import to_checksum_address

from protocols.infinifi.common import (
    ACCOUNTING,
    IUSD,
    LOCKING_CONTROLLER,
    ORACLE_IUSD,
    SIUSD,
    UNWINDING_MODULE,
    WAD,
    event,
    live_event_cutover_block,
    transaction_hash,
    tx_link,
    view,
)
from protocols.infinifi.indexed import check_unindexed, indexed_logs
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.drawdown import peak_drawdown_dispatch_eligible
from utils.formatting import address_link
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.losses")

# Dust share-price decreases still alert. Emergency dispatch waits for a 1bp
# drawdown from the peak, matching the 3Jane PPS monitor, so rounding cannot
# zero Morpho caps by itself.
PPS_DISPATCH_MIN_DECREASE_BPS = 1
_PPS_KEY = f"{PROTOCOL}_siusd_pps"
_PPS_PEAK_KEY = f"{PROTOCOL}_siusd_pps_peak"
_PPS_PENDING_KEY = f"{PROTOCOL}_siusd_pps_pending"
_ORACLE_KEY = f"{PROTOCOL}_iusd_oracle_breach"
_ORACLE_DISPATCH_KEY = f"{PROTOCOL}_iusd_oracle_dispatch_id"
_ORACLE_INDEXED_KEY = f"{PROTOCOL}_iusd_oracle_unindexed"

_SIUSD_ABI = [
    view("convertToAssets", ["uint256"], ["uint256"]),
    event("VaultLoss", [("timestamp", "uint256", True), ("epoch", "uint256", False), ("assets", "uint256", False)]),
]
_LOCK_ABI = [event("LossesApplied", [("timestamp", "uint256", True), ("amount", "uint256", False)])]
_UNWIND_ABI = [event("CriticalLoss", [("timestamp", "uint256", True), ("amount", "uint256", False)])]
_ACCOUNTING_ABI = [view("oracle", ["address"], ["address"])]
_ORACLE_ABI = [
    view("price", ["uint256"]),
    event("PriceSet", [("timestamp", "uint256", True), ("price", "uint256", False)]),
]


def _pps(raw: int) -> str:
    return f"{raw / WAD:.8f}"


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


def check_share_price(current: int) -> None:
    """Alert on any decrease of siUSD ``convertToAssets(1e18)``.

    The stored baseline does not expire: a loss that lands during a monitoring
    gap is still compared with the last price. Dispatch follows the peak
    drawdown, so several sub-basis-point steps still dispatch once they add up.
    Keep the observed decrease pending until Telegram accepts it. Emergency
    retries use the same event ID and only dispatch for the current drawdown.

    Args:
        current: ``convertToAssets(1e18)`` as an 18-decimal integer.
    """
    previous = int(get_last_value_for_key_from_file(cache_filename, _PPS_KEY) or 0)
    logger.info("siUSD convertToAssets: %s (previous %s)", _pps(current), _pps(previous) if previous else "none")

    stored_peak = int(get_last_value_for_key_from_file(cache_filename, _PPS_PEAK_KEY) or 0)
    next_peak = stored_peak

    def stage_peak(peak: int) -> None:
        nonlocal next_peak
        next_peak = peak

    dispatch = peak_drawdown_dispatch_eligible(
        previous, current, PPS_DISPATCH_MIN_DECREASE_BPS, lambda: stored_peak, stage_peak
    )
    pending = str(get_last_value_for_key_from_file(cache_filename, _PPS_PENDING_KEY) or "0")
    has_pending = pending != "0"
    has_decrease = has_pending or (previous > 0 and current < previous)
    if has_decrease:
        start, low, dispatch_id = json.loads(pending) if has_pending else (previous, current, uuid4().hex)
        low = min(low, current)
        state = json.dumps((start, low, dispatch_id))
        if pending != state:
            write_last_value_with_timestamp_to_file(cache_filename, _PPS_PENDING_KEY, state)

        message = (
            "🚨 *Infinifi siUSD Share Price Decrease*\n\n"
            f"convertToAssets(1e18) fell from {_pps(start)} to {_pps(low)} ({(start - low) / start:.4%}).\n"
            f"siUSD: {address_link(SIUSD)}"
        )
        if current != low:
            message += f"\nLatest share price: {_pps(current)}."
        message += (
            "\n\nLosses applied to the locking tranche and then to siUSD leave backing per iUSD near 1. "
            "This share price reflects the loss borne by siUSD."
        )
        if not send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL, dispatch=dispatch, dispatch_id=dispatch_id)):
            return
    if next_peak != stored_peak:
        write_last_value_with_timestamp_to_file(cache_filename, _PPS_PEAK_KEY, next_peak)
    if current != previous:
        write_last_value_with_timestamp_to_file(cache_filename, _PPS_KEY, current)
    if has_decrease:
        write_last_value_with_timestamp_to_file(cache_filename, _PPS_PENDING_KEY, 0)


def check_oracle_price(price: int, block_number: int, oracle: str = ORACLE_IUSD) -> None:
    """Alert when the iUSD oracle is below one dollar.

    A skipped Telegram send leaves the breach unlatched and retries with the
    same emergency id. Recovery drops that id so the next breach can dispatch.
    A breach that lasts repeats every 6 hours without dispatching.

    Args:
        price: Active iUSD oracle's price as an 18-decimal integer.
        block_number: Block the price was read at.
        oracle: Active iUSD oracle address.
    """
    logger.info("iUSD oracle price: %s", _pps(price))
    breached = price < WAD
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, _ORACLE_KEY, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if breached:
        message = (
            "🚨 *Infinifi iUSD Oracle Below Par*\n\n"
            f"ORACLE_IUSD.price() is {_pps(price)}, below 1.\n"
            f"Oracle: {address_link(oracle)}\n"
            f"Block: {block_number}\n\n"
            "Yield sharing writes this price down only after the safety buffer, junior, and siUSD "
            "have taken the loss."
        )
        if last:
            remind_if_due(_ORACLE_KEY, Alert(AlertSeverity.CRITICAL, message, PROTOCOL))
        else:
            dispatch_id = _reuse_dispatch_id(_ORACLE_DISPATCH_KEY)
            if not send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL, dispatch_id=dispatch_id)):
                raise RuntimeError("Telegram skipped the iUSD oracle alert")
            _clear_dispatch_id(_ORACLE_DISPATCH_KEY)
            mark_alert_sent(_ORACLE_KEY)
    else:
        _clear_dispatch_id(_ORACLE_DISPATCH_KEY)
    write_last_value_with_timestamp_to_file(cache_filename, _ORACLE_KEY, 1 if breached else 0)


def check_indexed_oracle(oracle: str) -> None:
    """Alert once when Accounting uses an iUSD oracle the indexer does not watch.

    Args:
        oracle: Active iUSD oracle from ``Accounting.oracle(iUSD)``.
    """
    missing = [] if to_checksum_address(oracle) == ORACLE_IUSD else [to_checksum_address(oracle)]
    message = (
        "⚠️ *Infinifi iUSD Oracle Not Indexed*\n\n"
        f"Accounting now uses iUSD oracle {address_link(oracle)}, but yearn-envio indexes "
        f"PriceSet only on {address_link(ORACLE_IUSD)}.\n\n"
        "Live below-par oracle alerts are off until InfinifiPriceOracle in the yearn-envio config "
        "lists the new oracle. The hourly oracle price check still runs."
    )
    check_unindexed(_ORACLE_INDEXED_KEY, missing, message)


def _loss_message(title: str, detail: str, contract: str, log: dict) -> str:
    when = datetime.fromtimestamp(int(log["args"]["timestamp"]), UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        f"🚨 *Infinifi {title}*\n\n"
        f"{detail}\n"
        f"When: {when}\n"
        f"Contract: {address_link(contract)}\n"
        f"Transaction: {tx_link(transaction_hash(log))}"
    )


def loss_alert(contract: str, log: dict) -> str | None:
    """Describe one waterfall event, or return None for an event this monitor ignores.

    Args:
        contract: Address that emitted the log.
        log: A decoded web3 log with an ``event`` name and ``args``.

    Returns:
        Alert text for a loss event.
    """
    name = log["event"]
    args = log["args"]
    amount = int(args.get("amount", args.get("assets", 0)))
    if amount <= 0:
        return None
    dollars = f"${amount / WAD:,.2f}"
    if contract == LOCKING_CONTROLLER and name == "LossesApplied":
        return _loss_message(
            "Junior Losses Applied",
            f"LockingController.applyLosses recorded a requested loss of {dollars} across locked and unwinding iUSD.",
            contract,
            log,
        )
    if contract == UNWINDING_MODULE and name == "CriticalLoss":
        return _loss_message(
            "Unwinding Critical Loss",
            f"A loss larger than the unwinding balance was capped at {dollars}.",
            contract,
            log,
        )
    if contract == SIUSD and name == "VaultLoss":
        return _loss_message(
            "siUSD Vault Loss",
            f"siUSD.applyLosses removed {dollars} of assets at epoch {int(args['epoch'])}.",
            contract,
            log,
        )
    return None


def fetch_logs(client: Web3Client, address: str, abi: list[dict], from_block: int, to_block: int) -> list[dict]:
    """Read one contract's indexed events, in execution order.

    Args:
        client: Ethereum RPC client, used for receipts of indexed events.
        address: Contract that emits the events.
        abi: ABI containing the events to decode.
        from_block: First block, inclusive.
        to_block: Last block, inclusive.

    Returns:
        Decoded logs sorted by block and log index.
    """
    return indexed_logs(client, address, abi, from_block, to_block)


def scan_contract(client: Web3Client, address: str, abi: list[dict], block_number: int) -> None:
    """Alert on loss events since the cursor, then advance it.

    The first observation records the cursor and does not replay history.

    Args:
        client: Ethereum RPC client.
        address: Contract to scan.
        abi: ABI of the events to alert on.
        block_number: Finalized block to scan through.

    Raises:
        ValueError: The cached cursor is ahead of the finalized block.
    """
    cursor_key = f"{PROTOCOL}_loss_block_{address.lower()}"
    cutover = live_event_cutover_block()
    previous = int(get_last_value_for_key_from_file(cache_filename, cursor_key) or 0)
    if previous > block_number:
        raise ValueError(
            f"{address}: cached block {previous} exceeds finalized block {block_number}; "
            "check whether the Ethereum RPC is behind."
        )
    scan_end = min(block_number, cutover - 1) if cutover else block_number
    if previous >= scan_end:
        return
    if previous:
        for log in fetch_logs(client, address, abi, previous + 1, scan_end):
            message = loss_alert(address, log)
            if message is not None and not send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL, dispatch=False)):
                raise RuntimeError(f"Telegram skipped loss event {transaction_hash(log)}")
    write_last_value_with_timestamp_to_file(cache_filename, cursor_key, scan_end)


def main() -> None:
    """Read the siUSD share price, the iUSD oracle, and new loss events."""
    client = ChainManager.get_client(Chain.MAINNET)
    block_number = int(client.eth.get_block("finalized")["number"])
    try:
        share_price = int(
            client.get_contract(SIUSD, _SIUSD_ABI).functions.convertToAssets(WAD).call(block_identifier=block_number)
        )
        check_share_price(share_price)
    except Exception as error:
        send_error_message(f"Infinifi siUSD price check failed at block {block_number}: {error}", PROTOCOL)
    try:
        oracle = (
            client.get_contract(ACCOUNTING, _ACCOUNTING_ABI).functions.oracle(IUSD).call(block_identifier=block_number)
        )
        oracle_price = int(
            client.get_contract(oracle, _ORACLE_ABI).functions.price().call(block_identifier=block_number)
        )
        check_oracle_price(oracle_price, block_number, oracle)
        check_indexed_oracle(oracle)
    except Exception as error:
        send_error_message(f"Infinifi iUSD oracle check failed at block {block_number}: {error}", PROTOCOL)

    for address, abi in ((LOCKING_CONTROLLER, _LOCK_ABI), (UNWINDING_MODULE, _UNWIND_ABI), (SIUSD, _SIUSD_ABI)):
        try:
            scan_contract(client, address, abi, block_number)
        except Exception as error:
            logger.error("Infinifi loss scan failed for %s: %s", address, error)
            send_error_message(f"Infinifi loss scan failed for {address} at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
