"""siUSD share price, loss-waterfall events, and the iUSD oracle price.

A loss that has already been applied to junior and then to siUSD leaves
``Accounting.totalAssetsValue() / iUSD supply`` near 1 again. The share price
of siUSD (``convertToAssets``) is the reading that stays down. Loss events
cover the same waterfall at the moment it runs: junior (``LossesApplied``,
``CriticalLoss``), siUSD (``VaultLoss``), and the iUSD oracle if the residual
reaches it.
"""

from datetime import UTC, datetime

from protocols.infinifi.common import (
    LOCKING_CONTROLLER,
    ORACLE_IUSD,
    SIUSD,
    UNWINDING_MODULE,
    WAD,
    address_link,
    chunk_ranges,
    event,
    transaction_hash,
    tx_link,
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
from utils.chains import Chain
from utils.drawdown import peak_drawdown_dispatch_eligible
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
_ORACLE_KEY = f"{PROTOCOL}_iusd_oracle_breach"

_SIUSD_ABI = [
    view("convertToAssets", ["uint256"], ["uint256"]),
    event("VaultLoss", [("timestamp", "uint256", True), ("epoch", "uint256", False), ("assets", "uint256", False)]),
]
_LOCK_ABI = [event("LossesApplied", [("timestamp", "uint256", True), ("amount", "uint256", False)])]
_UNWIND_ABI = [event("CriticalLoss", [("timestamp", "uint256", True), ("amount", "uint256", False)])]
_ORACLE_ABI = [view("price", ["uint256"])]


def _pps(raw: int) -> str:
    return f"{raw / WAD:.8f}"


def check_share_price(current: int) -> None:
    """Alert on any decrease of siUSD ``convertToAssets(1e18)``.

    The stored baseline does not expire: a loss that lands during a monitoring
    gap is still compared with the last price. Dispatch follows the peak
    drawdown, so several sub-basis-point steps still dispatch once they add up.

    Args:
        current: ``convertToAssets(1e18)`` as an 18-decimal integer.
    """
    previous = int(get_last_value_for_key_from_file(cache_filename, _PPS_KEY) or 0)
    logger.info("siUSD convertToAssets: %s (previous %s)", _pps(current), _pps(previous) if previous else "none")

    def read_peak() -> int:
        return int(get_last_value_for_key_from_file(cache_filename, _PPS_PEAK_KEY) or 0)

    def write_peak(peak: int) -> None:
        write_last_value_with_timestamp_to_file(cache_filename, _PPS_PEAK_KEY, peak)

    dispatch = peak_drawdown_dispatch_eligible(previous, current, PPS_DISPATCH_MIN_DECREASE_BPS, read_peak, write_peak)
    if previous > 0 and current < previous:
        decrease = (previous - current) / previous
        message = (
            "🚨 *Infinifi siUSD Share Price Decrease*\n\n"
            f"convertToAssets(1e18) fell from {_pps(previous)} to {_pps(current)} ({decrease:.4%}).\n"
            f"siUSD: {address_link(SIUSD)}\n\n"
            "Losses applied to the locking tranche and then to siUSD leave backing per iUSD near 1. "
            "This share price is the reading that stays down."
        )
        send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL, dispatch=dispatch))
    if current != previous:
        write_last_value_with_timestamp_to_file(cache_filename, _PPS_KEY, current)


def check_oracle_price(price: int, block_number: int) -> None:
    """Alert when the iUSD oracle is below one dollar.

    Args:
        price: ``ORACLE_IUSD.price()`` as an 18-decimal integer.
        block_number: Block the price was read at.
    """
    logger.info("iUSD oracle price: %s", _pps(price))
    breached = price < WAD
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, _ORACLE_KEY, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if breached and last == 0:
        message = (
            "🚨 *Infinifi iUSD Oracle Below Par*\n\n"
            f"ORACLE_IUSD.price() is {_pps(price)}, below 1.\n"
            f"Oracle: {address_link(ORACLE_IUSD)}\n"
            f"Block: {block_number}\n\n"
            "Yield sharing writes this price down only after the safety buffer, junior, and siUSD "
            "have taken the loss."
        )
        send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL))
    write_last_value_with_timestamp_to_file(cache_filename, _ORACLE_KEY, 1 if breached else 0)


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
    dollars = f"${amount / WAD:,.2f}"
    if contract == LOCKING_CONTROLLER and name == "LossesApplied":
        return _loss_message(
            "Junior Losses Applied",
            f"LockingController.applyLosses burned {dollars} of locked and unwinding iUSD.",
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
    """Read one contract's events in bounded ranges, in execution order.

    Args:
        client: Ethereum RPC client.
        address: Contract that emits the events.
        abi: ABI containing the events to decode.
        from_block: First block, inclusive.
        to_block: Last block, inclusive.

    Returns:
        Decoded logs sorted by block and log index.
    """
    contract = client.get_contract(address, abi)
    # Every event in the ABI. web3 exposes them as attributes named after the event.
    names = [item["name"] for item in abi if item.get("type") == "event"]
    logs: list[dict] = []
    for start, end in chunk_ranges(from_block, to_block):
        for name in names:
            logs.extend(getattr(contract.events, name)().get_logs(from_block=start, to_block=end))
    logs.sort(key=lambda entry: (entry["blockNumber"], entry["logIndex"]))
    return logs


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
    previous = int(get_last_value_for_key_from_file(cache_filename, cursor_key) or 0)
    if previous > block_number:
        raise ValueError(
            f"{address}: cached block {previous} exceeds finalized block {block_number}; "
            "check whether the Ethereum RPC is behind."
        )
    if previous:
        for log in fetch_logs(client, address, abi, previous + 1, block_number):
            message = loss_alert(address, log)
            if message is not None:
                send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL))
    write_last_value_with_timestamp_to_file(cache_filename, cursor_key, block_number)


def main() -> None:
    """Read the siUSD share price, the iUSD oracle, and new loss events."""
    client = ChainManager.get_client(Chain.MAINNET)
    block_number = int(client.eth.get_block("finalized")["number"])
    try:
        share_price = int(
            client.get_contract(SIUSD, _SIUSD_ABI).functions.convertToAssets(WAD).call(block_identifier=block_number)
        )
        oracle_price = int(
            client.get_contract(ORACLE_IUSD, _ORACLE_ABI).functions.price().call(block_identifier=block_number)
        )
        check_share_price(share_price)
        check_oracle_price(oracle_price, block_number)
        scan_contract(client, LOCKING_CONTROLLER, _LOCK_ABI, block_number)
        scan_contract(client, UNWINDING_MODULE, _UNWIND_ABI, block_number)
        scan_contract(client, SIUSD, _SIUSD_ABI, block_number)
    except Exception as error:
        logger.error("Loss monitor failed: %s", error)
        send_error_message(f"Infinifi loss monitor failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
