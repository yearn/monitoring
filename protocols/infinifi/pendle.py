"""PT-reUSD after its 10 December 2026 maturity.

The farm holds the principal token, not USDC. Redemption of the underlying
reUSD is KYC-gated and instant redemptions only pay what the vault already
holds, so USDC is not expected within a week of maturity. This monitor alerts
if the position is still held a week later, or if the farm's ``assets()`` fall
once maturity has passed.
"""

from datetime import UTC, datetime
from decimal import Decimal

from protocols.infinifi.common import USD_STABLE_SYMBOLS, address_link, token_amount, usd, view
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

_ASSETS_KEY = f"{PROTOCOL}_pendle_reusd_assets"
_LIQUIDITY_KEY = f"{PROTOCOL}_pendle_reusd_liquidity"
_HOLD_KEY = f"{PROTOCOL}_pendle_reusd_held"

_FARM_ABI = [
    view("assets", ["uint256"]),
    view("liquidity", ["uint256"]),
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
    previous_liquidity: Decimal,
    liquidity: Decimal,
    maturity: int,
    block_number: int,
) -> str | None:
    """Describe a post-maturity drop in booked assets that USDC leaving the farm does not explain.

    Withdrawing USDC lowers ``assets()`` and ``liquidity()`` together. That is a
    withdrawal, not a loss. A loss is the part of the asset drop that remains
    after subtracting the USDC that left.

    Args:
        previous: Last ``assets()`` reading, in dollars.
        current: Current ``assets()`` reading, in dollars.
        previous_liquidity: Last ``liquidity()`` reading, in dollars.
        liquidity: Current ``liquidity()`` reading, in dollars.
        maturity: Farm maturity as a Unix timestamp.
        block_number: Block of the current reading.

    Returns:
        Alert text when the unexplained drop exceeds both the dollar and percentage floors.
    """
    if previous <= 0 or current >= previous:
        return None
    withdrawn = previous_liquidity - liquidity
    if withdrawn < 0:
        withdrawn = Decimal(0)
    unexplained = (previous - current) - withdrawn
    if unexplained < LOSS_MIN_USD or unexplained / previous <= LOSS_FRACTION:
        return None
    when = datetime.fromtimestamp(maturity, UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        "🚨 *Infinifi PT-reUSD Unwind Loss*\n\n"
        f"Farm assets fell from {usd(previous)} to {usd(current)}. "
        f"{usd(unexplained)} of that drop is not explained by USDC leaving the farm "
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


def _read(client: Web3Client, block_number: int) -> tuple[int, Decimal, Decimal, Decimal, str]:
    """Return maturity, assets, liquidity, PT balance, and the PT symbol."""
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
        token_amount(int(farm.liquidity().call(block_identifier=block_number)), decimals),
        token_amount(int(pt_token.balanceOf(FARM).call(block_identifier=block_number)), pt_decimals),
        str(pt_token.symbol().call(block_identifier=block_number)),
    )


def check_pendle(
    maturity: int,
    assets: Decimal,
    liquidity: Decimal,
    pt_balance: Decimal,
    pt_symbol: str,
    block_number: int,
    now: int | None = None,
) -> None:
    """Alert on a post-maturity loss or a position still held a week later.

    Readings before maturity only refresh the baselines. The baselines do not
    expire, so a drop across a monitoring gap is still visible. A fall in
    ``assets()`` that matches USDC leaving ``liquidity()`` is a withdrawal.

    Args:
        maturity: Farm maturity as a Unix timestamp.
        assets: Current ``assets()`` in dollars.
        liquidity: Current ``liquidity()`` in dollars.
        pt_balance: Farm PT balance in whole tokens.
        pt_symbol: PT symbol.
        block_number: Block of this reading.
        now: Unix time. Defaults to the current time.
    """
    if now is None:
        now = int(datetime.now(UTC).timestamp())
    previous = Decimal(str(get_last_value_for_key_from_file(cache_filename, _ASSETS_KEY) or 0))
    previous_liquidity = Decimal(str(get_last_value_for_key_from_file(cache_filename, _LIQUIDITY_KEY) or 0))
    if now >= maturity:
        message = loss_message(previous, assets, previous_liquidity, liquidity, maturity, block_number)
        if message is not None:
            send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False))
        held = hold_message(pt_balance, pt_symbol, maturity, now)
        last = int(get_last_value_for_key_from_file(cache_filename, _HOLD_KEY) or 0)
        if held is not None and last == 0:
            send_alert(Alert(AlertSeverity.MEDIUM, held, PROTOCOL))
        write_last_value_with_timestamp_to_file(cache_filename, _HOLD_KEY, 1 if held is not None else 0)
    write_last_value_with_timestamp_to_file(cache_filename, _ASSETS_KEY, str(assets))
    write_last_value_with_timestamp_to_file(cache_filename, _LIQUIDITY_KEY, str(liquidity))


def main() -> None:
    """Read the PT-reUSD farm and alert once maturity has passed."""
    client = ChainManager.get_client(Chain.MAINNET)
    block_number = int(client.eth.block_number)
    try:
        maturity, assets, liquidity, pt_balance, pt_symbol = _read(client, block_number)
    except Exception as error:
        logger.error("PT-reUSD read failed: %s", error)
        send_error_message(f"Infinifi PT-reUSD read failed at block {block_number}: {error}", PROTOCOL)
        return
    logger.info(
        "PT-reUSD maturity %s assets %s liquidity %s PT %s %s",
        maturity,
        usd(assets),
        usd(liquidity),
        f"{pt_balance:,.2f}",
        pt_symbol,
    )
    check_pendle(maturity, assets, liquidity, pt_balance, pt_symbol, block_number)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
