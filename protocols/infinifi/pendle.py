"""PT-reUSD after its 10 December 2026 maturity.

The farm holds the principal token, not USDC. Redemption of the underlying
reUSD is KYC-gated and instant redemptions only pay what the vault already
holds, so USDC is not expected within a week of maturity. This monitor alerts
if the position is still held a week later, or if the farm's ``assets()`` fall
once maturity has passed.
"""

from datetime import UTC, datetime
from decimal import Decimal

from protocols.infinifi.common import USD_STABLE_SYMBOLS, address_link, chunk_ranges, event, token_amount, usd, view
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    cache_filename,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.pendle")

FARM = "0xe9E44C0A68C49aDe51CdA5e027909C5996B5c71a"
HOLD_AFTER_SECONDS = 7 * 24 * 60 * 60
# A post-maturity drop smaller than either bound is accrual noise.
LOSS_MIN_USD = Decimal(10_000)
LOSS_FRACTION = Decimal("0.01")
# Ignore a leftover dust balance when deciding the position is still held.
HOLD_MIN_USD = Decimal(1_000)

_SNAPSHOT_KEY = f"{PROTOCOL}_pendle_reusd_snapshot"
_HOLD_KEY = f"{PROTOCOL}_pendle_reusd_held"

_FARM_ABI = [
    view("assets", ["uint256"]),
    event(
        "AssetsUpdated",
        [("timestamp", "uint256", False), ("assetsBefore", "uint256", False), ("assetsAfter", "uint256", False)],
    ),
    view("maturity", ["uint256"]),
    view("PT", ["address"]),
    view("assetToken", ["address"]),
]
_ERC20_ABI = [
    view("decimals", ["uint8"]),
    view("symbol", ["string"]),
    view("balanceOf", ["uint256"], ["address"]),
]


def loss_message(
    previous: Decimal,
    current: Decimal,
    withdrawn: Decimal,
    maturity: int,
    block_number: int,
) -> str | None:
    """Describe a post-maturity drop in booked assets after accounting for idle token movements.

    Subtract booked withdrawals in USDC or any supported secondary token.

    Args:
        previous: Last ``assets()`` reading, in dollars.
        current: Current ``assets()`` reading, in dollars.
        withdrawn: Aggregate value withdrawn over the measurement interval.
        maturity: Farm maturity as a Unix timestamp.
        block_number: Block of the current reading.

    Returns:
        Alert text when the unexplained drop exceeds both the dollar and percentage floors.
    """
    if previous <= 0 or current >= previous:
        return None
    unexplained = (previous - current) - withdrawn
    if unexplained < LOSS_MIN_USD or unexplained / previous <= LOSS_FRACTION:
        return None
    when = datetime.fromtimestamp(maturity, UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        "🚨 *Infinifi PT-reUSD Unwind Loss*\n\n"
        f"Farm assets fell from {usd(previous)} to {usd(current)}. "
        f"{usd(unexplained)} of that drop is unexplained by booked USDC or secondary-token withdrawals "
        f"(−{unexplained / previous:.2%}) after maturity {when}.\n"
        f"Farm: {address_link(FARM)}\n"
        f"Block: {block_number}"
    )


def hold_message(pt_balance: Decimal, pt_symbol: str, maturity: int, now: int) -> str | None:
    """Describe a principal-token balance still held a week after maturity.

    Args:
        pt_balance: Farm's PT balance, in whole tokens.
        pt_symbol: PT symbol.
        maturity: Farm maturity as a Unix timestamp.
        now: Unix time of this check.

    Returns:
        Alert text when the balance is still material a week after maturity.
    """
    if now < maturity + HOLD_AFTER_SECONDS or pt_balance < HOLD_MIN_USD:
        return None
    when = datetime.fromtimestamp(maturity, UTC).strftime("%d/%m/%Y")
    age_days = (now - maturity) / 86_400
    return (
        "⚠️ *Infinifi PT-reUSD Still Held*\n\n"
        f"The farm still holds {pt_balance:,.2f} {pt_symbol}, {age_days:.0f} days after maturity {when}.\n"
        f"Farm: {address_link(FARM)}\n\n"
        "reUSD redemption is KYC-gated and instant redemptions pay only from the vault, "
        "so USDC within a week was not expected. The position has not unwound."
    )


def _read(client: Web3Client, block_number: int) -> tuple[int, Decimal, int, Decimal, str]:
    """Return maturity, booked assets, asset decimals, PT balance, and the PT symbol."""
    farm = client.get_contract(FARM, _FARM_ABI).functions
    asset = farm.assetToken().call(block_identifier=block_number)
    asset_token = client.get_contract(asset, _ERC20_ABI).functions
    symbol = str(asset_token.symbol().call(block_identifier=block_number))
    if symbol not in USD_STABLE_SYMBOLS:
        raise ValueError(f"PT-reUSD farm asset {symbol} is not a known USD stable")
    decimals = int(asset_token.decimals().call(block_identifier=block_number))
    pt = farm.PT().call(block_identifier=block_number)
    pt_token = client.get_contract(pt, _ERC20_ABI).functions
    pt_decimals = int(pt_token.decimals().call(block_identifier=block_number))
    return (
        int(farm.maturity().call(block_identifier=block_number)),
        token_amount(int(farm.assets().call(block_identifier=block_number)), decimals),
        decimals,
        token_amount(int(pt_token.balanceOf(FARM).call(block_identifier=block_number)), pt_decimals),
        str(pt_token.symbol().call(block_identifier=block_number)),
    )


def booked_withdrawals(client: Web3Client, start: int, end: int, decimals: int) -> Decimal:
    """Sum emitted withdrawals, including reUSD withdrawn after conversion in the same interval."""
    # TODO: yearn-envio does not index this farm's AssetsUpdated, so this reads eth_getLogs.
    # It runs only after maturity, when booked assets fell since the last reading.
    updates = client.get_contract(FARM, _FARM_ABI).events.AssetsUpdated()
    withdrawn = 0
    for first, last in chunk_ranges(start, end, size=2_000):
        for log in updates.get_logs(from_block=first, to_block=last):
            args = log["args"]
            # This farm emits equal before/after amounts on deposit and negative changes
            # on primary or secondary withdrawal. PT conversions emit separate events.
            withdrawn += max(0, int(args["assetsBefore"]) - int(args["assetsAfter"]))
    return token_amount(withdrawn, decimals)


def previous_snapshot() -> tuple[int, Decimal] | None:
    """Read the block and its booked assets from the same cache entry."""
    raw = get_last_value_for_key_from_file(cache_filename, _SNAPSHOT_KEY)
    if not raw:
        return None
    block, assets = str(raw).split("|", 1)
    return int(block), Decimal(assets)


def check_pendle(
    maturity: int,
    assets: Decimal,
    pt_balance: Decimal,
    pt_symbol: str,
    block_number: int,
    now: int,
    previous: tuple[int, Decimal] | None,
    withdrawn: Decimal,
) -> None:
    """Alert on post-maturity book losses or a position still held a week later."""
    if now >= maturity:
        if previous is not None:
            message = loss_message(previous[1], assets, withdrawn, maturity, block_number)
            if message is not None and not send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)):
                raise RuntimeError("Telegram skipped the PT-reUSD unwind alert")
        held = hold_message(pt_balance, pt_symbol, maturity, now)
        last = int(get_last_value_for_key_from_file(cache_filename, _HOLD_KEY) or 0)
        if held is not None and last == 0:
            if not send_alert(Alert(AlertSeverity.MEDIUM, held, PROTOCOL)):
                raise RuntimeError("Telegram skipped the PT-reUSD holding alert")
        write_last_value_with_timestamp_to_file(cache_filename, _HOLD_KEY, 1 if held is not None else 0)
    write_last_value_with_timestamp_to_file(cache_filename, _SNAPSHOT_KEY, f"{block_number}|{assets}")


def main() -> None:
    """Read the PT-reUSD farm and alert once maturity has passed."""
    client = ChainManager.get_client(Chain.MAINNET)
    block = client.eth.get_block("finalized")
    block_number = int(block["number"])
    try:
        maturity, assets, decimals, pt_balance, pt_symbol = _read(client, block_number)
        previous = previous_snapshot()
        if previous is not None and previous[0] > block_number:
            raise ValueError(f"Cached PT-reUSD block {previous[0]} is ahead of finalized block {block_number}")
        now = int(block["timestamp"])
        withdrawn = Decimal(0)
        if now >= maturity and previous is not None and assets < previous[1] and previous[0] < block_number:
            withdrawn = booked_withdrawals(client, previous[0] + 1, block_number, decimals)
        logger.info("PT-reUSD maturity %s assets %s PT %s %s", maturity, usd(assets), f"{pt_balance:,.2f}", pt_symbol)
        check_pendle(maturity, assets, pt_balance, pt_symbol, block_number, now, previous, withdrawn)
    except Exception as error:
        logger.error("PT-reUSD check failed: %s", error)
        send_error_message(f"Infinifi PT-reUSD check failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
