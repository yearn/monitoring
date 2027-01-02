"""RWA escrow freshness and issuer valuation checks.

The hourly check alerts when a funded escrow has not been updated for 48 hours.
The daily check compares escrow books with their issuer prices. Individual router
transactions are not reported: they are routine rebalancing, and the escrow book
does not show whether one lost value.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from eth_utils import to_checksum_address

from protocols.infinifi.common import require_delivery, token_amount, usd, view
from protocols.infinifi.junior import EscrowBook, read_books
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    DAILY_CACHE_STALE_AFTER_SECONDS,
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chainlink import read_feeds
from utils.chains import Chain
from utils.formatting import address_link
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.escrow")

STALE_SECONDS = 48 * 60 * 60
# Midas's own mGLO feed wrapper rejects prices older than this.
AGGREGATOR_MAX_AGE_SECONDS = 60 * 24 * 60 * 60
# Price getters that return one fixed-point number, and their scale.
_GETTER_SCALE = {"getDataInBase18": 10**18, "pricePerShare": 10**18, "calcSeniorTokenPrice": 10**27}

_ERC20_ABI = [view("balanceOf", ["uint256"], ["address"]), view("decimals", ["uint8"])]
_ESCROW_ABI = [
    view("assetToken", ["address"]),
    view("lastUpdatedAt", ["uint256"]),
    view("totalAssets", ["uint256"]),
]
_POSITION_MANAGER_ABI = [
    view("balanceOf", ["uint256"], ["address"]),
    view("totalAssets", ["uint256"]),
    view("totalSupply", ["uint256"]),
]


@dataclass(frozen=True)
class IssuerCheck:
    """One escrow whose book is compared with an issuer price.

    Attributes:
        price_getter: ``latestRoundData`` for an aggregator, or a key of ``_GETTER_SCALE``.
        position_managers: 3F leveraged share tokens the escrow holds beside ``token``.
            Their ``totalAssets()`` is collateral minus debt, in the escrow's asset.
    """

    name: str
    escrow: str
    token: str
    feed: str
    price_getter: str
    threshold: Decimal
    one_sided: bool
    position_managers: tuple[str, ...] = ()


# The approved tokens of each strategy. Only these, and the escrow's own asset, count towards
# the issuer value. Anyone can send an escrow a token, and a position manager reports its own
# value, so verify an address by hand before adding it.
# GDADF is one-sided: only a book above the issuer price alerts. The others alert on either side.
ISSUER_CHECKS: tuple[IssuerCheck, ...] = (
    IssuerCheck(
        "GDADF",
        "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E",
        "0x1dd91a111606382b77a917633ed90feaf25e0f76",
        # mGLO/USD. 0x98bd3a24d3998EF96b12d896045EaCA7955Ea963 is the same price lowered by 2%.
        "0x59313b6ae481e39B8E7710C8C26dC0ada3C532Ca",
        "latestRoundData",
        Decimal("0.05"),
        True,
        (
            # Midas - 3F - 6.5x, received on 21 December 2026 for 4.63M mGLO.
            "0xA457aeAA567acf38Fe915E384Ae81bbBE38f78Bc",
            # Midas - 3F - 5x, received with 2.0M USDC on 31 December 2026 for 2.445M mGLO.
            "0x5C771c5bfC76cDfb305A863ac9B8F07B40648168",
        ),
    ),
    IssuerCheck(
        "mF-ONE",
        "0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927",
        "0x238a700ed6165261cf8b2e544ba797bc11e466ba",
        "0xCF4e49f5e750Af8F2f9Aa1642B68E5839D9c1C00",
        "getDataInBase18",
        Decimal("0.02"),
        False,
    ),
    IssuerCheck(
        "New Silver 2",
        "0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5",
        "0xe4c72b4de5b0f9accea880ad0b1f944f85a9daa0",
        "0x83E2369A33104120746B589Cc90180ed776fFb91",
        "calcSeniorTokenPrice",
        Decimal("0.02"),
        False,
    ),
    # msOnRe is its own feed. Its share price is in MZUSD, which is taken as $1.
    IssuerCheck(
        "OnRe Senior",
        "0x2c74C1766254Cf9ec3acbE1768A0021CD6e14e8E",
        "0xe17cc37756030953702b6be1191d5d392a4a4bb0",
        "0xe17cc37756030953702b6be1191d5d392a4a4bb0",
        "pricePerShare",
        Decimal("0.02"),
        False,
    ),
)


def feed_price(client: Web3Client, check: IssuerCheck, block_number: int) -> Decimal:
    """Read an issuer's price per position token at a block.

    Raises:
        ValueError: An aggregator's price is not positive or is over 60 days old.
    """
    feed = to_checksum_address(check.feed)
    if check.price_getter == "latestRoundData":
        reading = read_feeds(client, [feed], block_identifier=block_number)[feed]
        age = int(client.eth.get_block(block_number)["timestamp"]) - reading.round_data.updated_at
        if reading.round_data.answer <= 0 or age > AGGREGATOR_MAX_AGE_SECONDS:
            raise ValueError(f"{check.name} feed {feed} is unusable: price {reading.price}, {age}s old")
        return reading.price
    contract = client.get_contract(feed, [view(check.price_getter, ["uint256"])])
    raw = int(getattr(contract.functions, check.price_getter)().call(block_identifier=block_number))
    return Decimal(raw) / Decimal(_GETTER_SCALE[check.price_getter])


def position_manager_value(
    client: Web3Client, manager: str, escrow: str, asset_decimals: int, block_number: int
) -> Decimal:
    """Return the escrow's share of a leveraged position's collateral minus debt.

    Args:
        client: Ethereum RPC client.
        manager: Position manager, which is also its share token.
        escrow: Escrow holding the shares.
        asset_decimals: Decimals of the escrow's asset, which the position is quoted in.
        block_number: Block to read at.

    Returns:
        The value in whole asset tokens. Zero when the escrow holds no shares,
        without reading the position.
    """
    functions = client.get_contract(to_checksum_address(manager), _POSITION_MANAGER_ABI).functions
    shares = int(functions.balanceOf(escrow).call(block_identifier=block_number))
    if shares == 0:
        return Decimal(0)
    supply = int(functions.totalSupply().call(block_identifier=block_number))
    net = token_amount(int(functions.totalAssets().call(block_identifier=block_number)), asset_decimals)
    return net * shares / supply


def stale_message(escrow: str, updated_at: int, now: int, book_usd: Decimal) -> str | None:
    """Describe an escrow book that has not been updated for 48 hours.

    Args:
        escrow: Escrow address.
        updated_at: Unix time of the escrow's last update.
        now: Unix time of the block being read.
        book_usd: Escrow book, for the alert.

    Returns:
        Alert text when the last update is more than 48 hours old.
    """
    if now - updated_at <= STALE_SECONDS:
        return None
    when = datetime.fromtimestamp(updated_at, UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        "*Infinifi RWA Escrow Book Stale*\n\n"
        f"Escrow {address_link(escrow)} was last updated at {when} "
        f"({(now - updated_at) / 3600:.0f}h ago, threshold 48h).\n"
        f"Book: {usd(book_usd)}"
    )


def price_gap(book: Decimal, fair: Decimal) -> Decimal | None:
    """Return ``(book - fair) / fair``.

    Args:
        book: Escrow ``totalAssets`` in dollars.
        fair: Escrow holdings valued at the issuer price.

    Returns:
        The relative gap, or None when there is no issuer value to compare with.
    """
    if fair <= 0:
        return None
    return (book - fair) / fair


def price_breach(gap: Decimal, threshold: Decimal, one_sided: bool) -> bool:
    """Return whether a book-versus-issuer gap should alert.

    Args:
        gap: ``(book - fair) / fair``. Positive means the book is richer.
        threshold: Maximum tolerated absolute or one-sided gap.
        one_sided: When True, only a book above the issuer price alerts.
            GDADF uses this. The others alert on either direction.

    Returns:
        True when the gap exceeds the threshold.
    """
    if one_sided:
        return gap > threshold
    return abs(gap) > threshold


def price_message(check: IssuerCheck, book: Decimal, fair: Decimal, gap: Decimal) -> str:
    """Describe an issuer-price gap that has already breached.

    Args:
        check: The issuer being compared.
        book: Escrow book in dollars.
        fair: Token balance at the issuer price, plus idle asset and any leveraged positions.
        gap: Relative gap from :func:`price_gap`.

    Returns:
        Alert text.
    """
    direction = "above" if gap > 0 else "below"
    holdings = f"https://etherscan.io/tokenholdings?a={check.escrow}"
    # A token the check leaves out can only make the book look too high.
    hint = (
        f"\nA token that is not approved yet counts as zero. Check the [escrow holdings]({holdings})."
        if gap > 0
        else ""
    )
    return (
        f"*Infinifi {check.name} Book Versus Issuer Price*\n\n"
        f"The escrow book is {abs(gap):.2%} {direction} the issuer price, "
        f"past {check.threshold:.0%}.\n"
        f"Book: {usd(book)}\n"
        f"Issuer value: {usd(fair)}\n"
        f"Escrow: {address_link(check.escrow)}\n"
        f"Feed: {address_link(check.feed)}"
        f"{hint}"
    )


def check_escrow_books(client: Web3Client, block_number: int, now: int, books: list[EscrowBook]) -> None:
    """Alert once when a funded escrow has gone 48 hours without an update.

    ``lastUpdatedAt`` moves on keeper book reports, and also on deposits,
    withdrawals, and router calls, so any of those restarts the 48 hours.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.
        now: Unix time of that block.
        books: Funded escrow farms.
    """
    if not books:
        return
    with client.batch_requests() as batch:
        for book in books:
            contract = client.get_contract(book.escrow, _ESCROW_ABI)
            batch.add(contract.functions.lastUpdatedAt().call(block_identifier=block_number))
        updates = client.execute_batch(batch)
    for book, updated_at in zip(books, updates, strict=True):
        key = f"{PROTOCOL}_escrow_stale_{book.escrow.lower()}"
        message = stale_message(book.escrow, int(updated_at), now, book.book_usd)
        last = int(get_fresh_last_value_for_key_from_file(cache_filename, key, HOURLY_CACHE_STALE_AFTER_SECONDS))
        if message is not None and last == 0:
            require_delivery(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))
        write_last_value_with_timestamp_to_file(cache_filename, key, 1 if message is not None else 0)


def issuer_valuation(client: Web3Client, check: IssuerCheck, block_number: int) -> tuple[Decimal, Decimal]:
    """Read an escrow's book and the issuer value of what it holds.

    Args:
        client: Ethereum RPC client.
        check: The issuer being compared.
        block_number: Block to read at.

    Returns:
        The escrow book and the issuer value, both in dollars.
    """
    escrow = to_checksum_address(check.escrow)
    escrow_contract = client.get_contract(escrow, _ESCROW_ABI).functions
    asset = escrow_contract.assetToken().call(block_identifier=block_number)
    asset_token = client.get_contract(asset, _ERC20_ABI).functions
    asset_decimals = int(asset_token.decimals().call(block_identifier=block_number))
    book = token_amount(int(escrow_contract.totalAssets().call(block_identifier=block_number)), asset_decimals)
    position = client.get_contract(to_checksum_address(check.token), _ERC20_ABI).functions
    position_decimals = int(position.decimals().call(block_identifier=block_number))
    balance = token_amount(int(position.balanceOf(escrow).call(block_identifier=block_number)), position_decimals)
    fair = balance * feed_price(client, check, block_number)
    # Deposits and redemption proceeds wait in the escrow as its asset, which the book includes.
    fair += token_amount(int(asset_token.balanceOf(escrow).call(block_identifier=block_number)), asset_decimals)
    for manager in check.position_managers:
        fair += position_manager_value(client, manager, escrow, asset_decimals, block_number)
    return book, fair


def check_issuer_price(client: Web3Client, check: IssuerCheck, block_number: int, key: str, last: int) -> None:
    """Compare one escrow with its issuer price and update its alert latch.

    Args:
        client: Ethereum RPC client.
        check: The issuer being compared.
        block_number: Block to read at.
        key: Cache key of the alert latch.
        last: Current latch, non-zero while a breach has been alerted.

    Raises:
        ValueError: There is no issuer value to compare with.
    """
    book, fair = issuer_valuation(client, check, block_number)
    gap = price_gap(book, fair)
    if gap is None:
        raise ValueError("issuer value is zero")
    logger.info("%s book %s fair %s gap %.2f%%", check.name, usd(book), usd(fair), gap * 100)
    breached = price_breach(gap, check.threshold, check.one_sided)
    latched = breached
    if breached:
        alert = Alert(AlertSeverity.HIGH, price_message(check, book, fair, gap), PROTOCOL, dispatch=False)
        if last:
            remind_if_due(key, alert)
        elif latched := send_alert(alert):
            # A skipped alert leaves the latch open, so the next run sends it again.
            mark_alert_sent(key)
    write_last_value_with_timestamp_to_file(cache_filename, key, 1 if latched else 0)


def check_issuer_prices(client: Web3Client, block_number: int) -> None:
    """Alert when an escrow book diverges from its issuer price, repeating every 24 hours.

    Each issuer is checked on its own. One that cannot be valued is reported on the
    errors channel and keeps its alert state, and the others are still checked.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.
    """
    for check in ISSUER_CHECKS:
        key = f"{PROTOCOL}_issuer_price_{check.name.lower().replace(' ', '_')}"
        # Daily cache uses a 36h freshness window, so a missed day re-arms the alert.
        last = int(get_fresh_last_value_for_key_from_file(cache_filename, key, DAILY_CACHE_STALE_AFTER_SECONDS))
        try:
            check_issuer_price(client, check, block_number, key, last)
        except Exception as error:
            logger.error("%s issuer price check failed: %s", check.name, error)
            if last:
                # Keep an open breach from expiring while it cannot be measured.
                write_last_value_with_timestamp_to_file(cache_filename, key, last)
            send_error_message(
                f"Infinifi {check.name} issuer price check failed at block {block_number}: {error}", PROTOCOL
            )


def main() -> None:
    """Check that every funded escrow is still being updated."""
    client = ChainManager.get_client(Chain.MAINNET)
    block = client.eth.get_block("finalized")
    block_number = int(block["number"])
    try:
        books, _ = read_books(client, block_number)
        check_escrow_books(client, block_number, int(block["timestamp"]), books)
    except Exception as error:
        logger.error("Escrow monitor failed: %s", error)
        send_error_message(f"Infinifi escrow monitor failed at block {block_number}: {error}", PROTOCOL)


def main_prices() -> None:
    """Compare escrow books with issuer prices. Run daily."""
    client = ChainManager.get_client(Chain.MAINNET)
    block_number = int(client.eth.block_number)
    try:
        check_issuer_prices(client, block_number)
    except Exception as error:
        logger.error("Issuer price monitor failed: %s", error)
        send_error_message(f"Infinifi issuer prices failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
