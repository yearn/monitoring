"""RWA escrow cash movement, staleness, and position-token balances.

Router escrows can move their position token through ``externalCall`` without
changing the stored ``totalAssets()``. A Midas redemption lowers the same
balance, so a decrease asks a person to look; it does not emergency-dispatch.
``TokensSent`` and ``TokensWithdrawn`` cover the escrow's own deposit and
withdraw. ``lastUpdatedAt`` older than 48 hours means the book has not been
refreshed.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from eth_utils import to_checksum_address

from protocols.infinifi.common import (
    USD_STABLE_SYMBOLS,
    address_link,
    chunk_ranges,
    event,
    token_amount,
    transaction_hash,
    tx_link,
    usd,
    view,
)
from protocols.infinifi.junior import read_books
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    DAILY_CACHE_STALE_AFTER_SECONDS,
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.escrow")

STALE_SECONDS = 48 * 60 * 60

# Position tokens the team Safe can move through router externalCall.
ROUTER_POSITIONS: tuple[tuple[str, str, str], ...] = (
    ("GDADF", "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E", "0x1dd91a111606382b77a917633ed90feaf25e0f76"),
    ("mF-ONE", "0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927", "0x238a700ed6165261cf8b2e544ba797bc11e466ba"),
    ("New Silver 2", "0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5", "0xe4c72b4de5b0f9accea880ad0b1f944f85a9daa0"),
    ("JetStream", "0x4a17ed3Fb3D8768B2A05Db6F1d1CFAE108c6Be44", "0x58ff64966a89d62ffaa1b58876dd91a8ee307740"),
)

_ERC20_ABI = [
    view("balanceOf", ["uint256"], ["address"]),
    view("decimals", ["uint8"]),
    view("symbol", ["string"]),
]
_ESCROW_ABI = [
    view("lastUpdatedAt", ["uint256"]),
    view("totalAssets", ["uint256"]),
    view("assetToken", ["address"]),
    event(
        "TokensSent",
        [
            ("_timestamp", "uint256", True),
            ("_farm", "address", False),
            ("_receiver", "address", False),
            ("_amount", "uint256", False),
        ],
    ),
    event(
        "TokensWithdrawn",
        [
            ("_timestamp", "uint256", True),
            ("_farm", "address", False),
            ("_receiver", "address", False),
            ("_amount", "uint256", False),
        ],
    ),
]


@dataclass(frozen=True)
class IssuerCheck:
    """One escrow whose book is compared with an issuer price."""

    name: str
    escrow: str
    token: str
    feed: str
    scale: int
    threshold: Decimal
    one_sided: bool


# GDADF is one-sided: only a book above the issuer price alerts. The others alert on either side.
ISSUER_CHECKS: tuple[IssuerCheck, ...] = (
    IssuerCheck(
        "GDADF",
        "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E",
        "0x1dd91a111606382b77a917633ed90feaf25e0f76",
        "0x98bd3a24d3998EF96b12d896045EaCA7955Ea963",
        10**18,
        Decimal("0.05"),
        True,
    ),
    IssuerCheck(
        "mF-ONE",
        "0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927",
        "0x238a700ed6165261cf8b2e544ba797bc11e466ba",
        "0xCF4e49f5e750Af8F2f9Aa1642B68E5839D9c1C00",
        10**18,
        Decimal("0.02"),
        False,
    ),
    IssuerCheck(
        "New Silver 2",
        "0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5",
        "0xe4c72b4de5b0f9accea880ad0b1f944f85a9daa0",
        "0x83E2369A33104120746B589Cc90180ed776fFb91",
        10**27,
        Decimal("0.02"),
        False,
    ),
)


def balance_drop_message(name: str, escrow: str, symbol: str, previous: Decimal, current: Decimal) -> str | None:
    """Describe a fall in a router escrow's position-token balance.

    Args:
        name: Issuer label.
        escrow: Escrow address.
        symbol: Position-token symbol.
        previous: Previous balance, in whole tokens.
        current: Current balance, in whole tokens.

    Returns:
        Alert text when the balance fell. The first observation, where
        ``previous`` is zero, is a baseline and stays quiet.
    """
    if previous <= 0 or current >= previous:
        return None
    return (
        f"⚠️ *Infinifi {name} Position Token Decrease*\n\n"
        f"{symbol} in the escrow fell from {previous:,.4f} to {current:,.4f}.\n"
        f"Escrow: {address_link(escrow)}\n\n"
        "The team Safe can move this token through router externalCall without changing "
        "the escrow's stored assets. A Midas redemption lowers the balance too, so check which it was."
    )


def stale_message(escrow: str, updated_at: int, now: int, book_usd: Decimal) -> str | None:
    """Describe an escrow book that has not been updated for 48 hours.

    Args:
        escrow: Escrow address.
        updated_at: ``lastUpdatedAt`` as a Unix time.
        now: Unix time of the block being read.
        book_usd: Escrow book, for the alert.

    Returns:
        Alert text when the book is older than 48 hours.
    """
    age = now - updated_at
    if age <= STALE_SECONDS:
        return None
    when = datetime.fromtimestamp(updated_at, UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        "⚠️ *Infinifi RWA Escrow Book Stale*\n\n"
        f"Escrow {address_link(escrow)} was last updated {when} ({age / 3600:.0f}h ago, threshold 48h).\n"
        f"Book: {usd(book_usd)}"
    )


def cash_message(escrow: str, log: dict, decimals: int) -> str:
    """Describe a ``TokensSent`` or ``TokensWithdrawn`` event.

    Args:
        escrow: Escrow that emitted the event.
        log: Decoded log.
        decimals: Asset-token decimals. These events report the asset token.

    Returns:
        Alert text.
    """
    args = log["args"]
    amount = token_amount(int(args["_amount"]), decimals)
    kind = "sent out" if log["event"] == "TokensSent" else "withdrawn back"
    when = datetime.fromtimestamp(int(args["_timestamp"]), UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        f"⚠️ *Infinifi Escrow Tokens {log['event']}*\n\n"
        f"{usd(amount)} {kind}.\n"
        f"Escrow: {address_link(escrow)}\n"
        f"Receiver: {address_link(args['_receiver'])}\n"
        f"When: {when}\n"
        f"Transaction: {tx_link(transaction_hash(log))}"
    )


def price_gap(book: Decimal, fair: Decimal) -> Decimal | None:
    """Return ``(book - fair) / fair``.

    Args:
        book: Escrow ``totalAssets`` in dollars.
        fair: Position-token balance valued at the issuer price.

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
        fair: Token balance at the issuer price.
        gap: Relative gap from :func:`price_gap`.

    Returns:
        Alert text.
    """
    direction = "above" if gap > 0 else "below"
    return (
        f"⚠️ *Infinifi {check.name} Book Versus Issuer Price*\n\n"
        f"The escrow book is {abs(gap):.2%} {direction} the issuer price, "
        f"past {check.threshold:.0%}.\n"
        f"Book: {usd(book)}\n"
        f"Issuer value: {usd(fair)}\n"
        f"Escrow: {address_link(check.escrow)}\n"
        f"Feed: {address_link(check.feed)}"
    )


def _checksum(value: str) -> str:
    return to_checksum_address(value)


def check_router_balances(client: Web3Client, block_number: int) -> None:
    """Alert when a router escrow's position-token balance falls.

    The baseline does not expire, so a decrease across a monitoring gap is still
    reported. The first reading only stores the balance.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.
    """
    for name, escrow, token in ROUTER_POSITIONS:
        escrow = _checksum(escrow)
        token_contract = client.get_contract(_checksum(token), _ERC20_ABI).functions
        raw = int(token_contract.balanceOf(escrow).call(block_identifier=block_number))
        decimals = int(token_contract.decimals().call(block_identifier=block_number))
        symbol = str(token_contract.symbol().call(block_identifier=block_number))
        current = token_amount(raw, decimals)
        key = f"{PROTOCOL}_escrow_balance_{escrow.lower()}"
        previous = Decimal(str(get_last_value_for_key_from_file(cache_filename, key) or 0))
        message = balance_drop_message(name, escrow, symbol, previous, current)
        if message is not None:
            send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False))
        write_last_value_with_timestamp_to_file(cache_filename, key, str(current))


def _event_names() -> list[str]:
    return [item["name"] for item in _ESCROW_ABI if item.get("type") == "event"]


def check_escrow_books(client: Web3Client, block_number: int, now: int) -> None:
    """Alert on stale books and on new sent or withdrawn token events.

    The first observation of an escrow records its cursor and does not replay
    history.

    Args:
        client: Ethereum RPC client.
        block_number: Finalized block to read and scan through.
        now: Unix time of that block.

    Raises:
        ValueError: A cached cursor is ahead of the finalized block, or an
            escrow's asset is not a known USD stable.
    """
    # Keep zero-book escrows. The withdrawal that empties one is the event we need,
    # and a later transfer must not wait for the book to be funded again.
    books, _secondary = read_books(client, block_number, include_empty=True)
    for book in books:
        escrow = client.get_contract(book.escrow, _ESCROW_ABI)
        updated = int(escrow.functions.lastUpdatedAt().call(block_identifier=block_number))
        asset = escrow.functions.assetToken().call(block_identifier=block_number)
        token = client.get_contract(asset, _ERC20_ABI).functions
        symbol = str(token.symbol().call(block_identifier=block_number))
        if symbol not in USD_STABLE_SYMBOLS:
            raise ValueError(f"Escrow {book.escrow} asset {symbol} is not a known USD stable")
        decimals = int(token.decimals().call(block_identifier=block_number))
        stale_key = f"{PROTOCOL}_escrow_stale_{book.escrow.lower()}"
        message = stale_message(book.escrow, updated, now, book.book_usd) if book.book_usd > 0 else None
        last = int(get_fresh_last_value_for_key_from_file(cache_filename, stale_key, HOURLY_CACHE_STALE_AFTER_SECONDS))
        if message is not None and last == 0:
            send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))
        write_last_value_with_timestamp_to_file(cache_filename, stale_key, 1 if message is not None else 0)

        cursor_key = f"{PROTOCOL}_escrow_events_{book.escrow.lower()}"
        previous = int(get_last_value_for_key_from_file(cache_filename, cursor_key) or 0)
        if previous > block_number:
            raise ValueError(f"Escrow {book.escrow} cursor {previous} is ahead of block {block_number}")
        if previous:
            logs: list[dict] = []
            for start, end in chunk_ranges(previous + 1, block_number):
                for name in _event_names():
                    logs.extend(getattr(escrow.events, name)().get_logs(from_block=start, to_block=end))
            logs.sort(key=lambda entry: (entry["blockNumber"], entry["logIndex"]))
            for log in logs:
                send_alert(Alert(AlertSeverity.MEDIUM, cash_message(book.escrow, log, decimals), PROTOCOL))
        write_last_value_with_timestamp_to_file(cache_filename, cursor_key, block_number)


def _feed_price(client: Web3Client, check: IssuerCheck, block_number: int) -> Decimal:
    if check.scale == 10**27:
        abi = [view("calcSeniorTokenPrice", ["uint256"])]
        raw = int(
            client.get_contract(_checksum(check.feed), abi)
            .functions.calcSeniorTokenPrice()
            .call(block_identifier=block_number)
        )
    else:
        abi = [view("getDataInBase18", ["uint256"])]
        raw = int(
            client.get_contract(_checksum(check.feed), abi)
            .functions.getDataInBase18()
            .call(block_identifier=block_number)
        )
    return Decimal(raw) / Decimal(check.scale)


def check_issuer_prices(client: Web3Client, block_number: int) -> None:
    """Alert when an escrow book diverges from its issuer price.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.
    """
    for check in ISSUER_CHECKS:
        escrow = _checksum(check.escrow)
        escrow_contract = client.get_contract(escrow, _ESCROW_ABI).functions
        asset = escrow_contract.assetToken().call(block_identifier=block_number)
        asset_token = client.get_contract(asset, _ERC20_ABI).functions
        asset_decimals = int(asset_token.decimals().call(block_identifier=block_number))
        book = token_amount(int(escrow_contract.totalAssets().call(block_identifier=block_number)), asset_decimals)
        position = client.get_contract(_checksum(check.token), _ERC20_ABI).functions
        position_decimals = int(position.decimals().call(block_identifier=block_number))
        balance = token_amount(int(position.balanceOf(escrow).call(block_identifier=block_number)), position_decimals)
        price = _feed_price(client, check, block_number)
        fair = balance * price
        gap = price_gap(book, fair)
        if gap is None:
            send_error_message(f"Infinifi {check.name} issuer value is zero; price check skipped", PROTOCOL)
            continue
        logger.info("%s book %s fair %s gap %.2f%%", check.name, usd(book), usd(fair), gap * 100)
        key = f"{PROTOCOL}_issuer_price_{check.name.lower().replace(' ', '_')}"
        breached = price_breach(gap, check.threshold, check.one_sided)
        # Daily cache uses a 36h freshness window, so a missed day re-arms the alert.
        last = int(get_fresh_last_value_for_key_from_file(cache_filename, key, DAILY_CACHE_STALE_AFTER_SECONDS))
        if breached and last == 0:
            send_alert(Alert(AlertSeverity.HIGH, price_message(check, book, fair, gap), PROTOCOL, dispatch=False))
        write_last_value_with_timestamp_to_file(cache_filename, key, 1 if breached else 0)


def main() -> None:
    """Read router balances, escrow staleness, and escrow cash events."""
    client = ChainManager.get_client(Chain.MAINNET)
    block = client.eth.get_block("finalized")
    block_number = int(block["number"])
    try:
        check_router_balances(client, block_number)
        check_escrow_books(client, block_number, int(block["timestamp"]))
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
