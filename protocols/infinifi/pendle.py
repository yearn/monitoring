"""PT-reUSD after its 10 December 2026 maturity.

The farm holds the principal token, not USDC. Redemption of the underlying
reUSD is KYC-gated and instant redemptions only pay what the vault already
holds, so USDC is not expected within a week of maturity. This monitor alerts
if the position is still held a week later.

TODO: a post-maturity unwind-loss check needs the farm's ``AssetsUpdated``
events to tell a loss from a booked withdrawal. yearn-envio does not index
them, and the monitors do not scan logs over RPC, so that check is not run.
"""

from datetime import UTC, datetime
from decimal import Decimal

from protocols.infinifi.common import USD_STABLE_SYMBOLS, token_amount, usd, view
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    cache_filename,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.formatting import address_link
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.pendle")

FARM = "0xe9E44C0A68C49aDe51CdA5e027909C5996B5c71a"
HOLD_AFTER_SECONDS = 7 * 24 * 60 * 60
# Ignore a leftover dust balance when deciding the position is still held.
HOLD_MIN_USD = Decimal(1_000)

_HOLD_KEY = f"{PROTOCOL}_pendle_reusd_held"

_FARM_ABI = [
    view("assets", ["uint256"]),
    view("maturity", ["uint256"]),
    view("PT", ["address"]),
    view("assetToken", ["address"]),
]
_ERC20_ABI = [
    view("decimals", ["uint8"]),
    view("symbol", ["string"]),
    view("balanceOf", ["uint256"], ["address"]),
]


def hold_message(assets: Decimal, pt_balance: Decimal, pt_symbol: str, maturity: int, now: int) -> str | None:
    """Describe a position still held a week after maturity.

    Args:
        assets: Farm ``assets()`` in the asset token. This stays up after PT is redeemed to reUSD.
        pt_balance: Farm's PT balance, in whole tokens.
        pt_symbol: PT symbol.
        maturity: Farm maturity as a Unix timestamp.
        now: Unix time of this check.

    Returns:
        Alert text when the booked assets or the PT balance are still material a week after maturity.
    """
    if now < maturity + HOLD_AFTER_SECONDS or (assets < HOLD_MIN_USD and pt_balance < HOLD_MIN_USD):
        return None
    when = datetime.fromtimestamp(maturity, UTC).strftime("%d/%m/%Y")
    age_days = (now - maturity) / 86_400
    return (
        "⚠️ *Infinifi PT-reUSD Still Held*\n\n"
        f"The farm's assets() are still {usd(assets)} and it holds {pt_balance:,.2f} {pt_symbol}, "
        f"{age_days:.0f} days after maturity {when}.\n"
        f"Farm: {address_link(FARM)}\n\n"
        "Redeeming PT into reUSD is not a return to USDC. reUSD redemption is KYC-gated."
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


def check_pendle(maturity: int, assets: Decimal, pt_balance: Decimal, pt_symbol: str, now: int) -> None:
    """Alert once while the position is still held a week after maturity."""
    if now < maturity:
        return
    held = hold_message(assets, pt_balance, pt_symbol, maturity, now)
    last = int(get_last_value_for_key_from_file(cache_filename, _HOLD_KEY) or 0)
    if held is not None and last == 0:
        if not send_alert(Alert(AlertSeverity.MEDIUM, held, PROTOCOL)):
            raise RuntimeError("Telegram skipped the PT-reUSD holding alert")
    write_last_value_with_timestamp_to_file(cache_filename, _HOLD_KEY, 1 if held is not None else 0)


def main() -> None:
    """Read the PT-reUSD farm and alert once maturity has passed."""
    client = ChainManager.get_client(Chain.MAINNET)
    block = client.eth.get_block("finalized")
    block_number = int(block["number"])
    try:
        maturity, assets, _decimals, pt_balance, pt_symbol = _read(client, block_number)
        logger.info("PT-reUSD maturity %s assets %s PT %s %s", maturity, usd(assets), f"{pt_balance:,.2f}", pt_symbol)
        check_pendle(maturity, assets, pt_balance, pt_symbol, int(block["timestamp"]))
    except Exception as error:
        logger.error("PT-reUSD check failed: %s", error)
        send_error_message(f"Infinifi PT-reUSD check failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
