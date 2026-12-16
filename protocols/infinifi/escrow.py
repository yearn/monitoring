"""RWA escrow report freshness, balance backstop, and issuer valuation checks.

What a single router transaction did is worked out in
:mod:`protocols.infinifi.custody`. This module runs the scheduled checks that sit
behind it: the hourly position-token backstop, book-report freshness, and the
daily comparison of each escrow book with its issuer price.
"""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from web3.exceptions import BadFunctionCallOutput

from protocols.infinifi.common import (
    address_link,
    indexed_event_start_block,
    live_event_cutover_block,
    require_delivery,
    token_amount,
    transaction_hash,
    usd,
)
from protocols.infinifi.custody import (
    CONSERVED_FLOOR_USD,
    ERC20_ABI,
    ESCROW_ABI,
    ISSUER_CHECKS,
    ROUTER_POSITIONS,
    TRANSACTION_EVENTS,
    UNPRICED_MIN_TOKENS,
    IssuerCheck,
    RouterToken,
    build_custody_alert,
    checksum,
    custody_channel,
    feed_price,
    quantity,
    read_token,
    token_outflow,
)
from protocols.infinifi.indexed import fetch_indexed_rows, indexed_logs
from protocols.infinifi.junior import EscrowBook, read_books
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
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
from utils.telegram import escape_markdown, send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.escrow")

STALE_SECONDS = 48 * 60 * 60

_CUSTODY_STREAM = replace(
    INFINIFI_RISK_STREAM,
    address_field="contractAddress",
    fields="id blockNumber blockTimestamp logIndex eventName contractAddress",
)
_OUTFLOW_STREAM = replace(
    INFINIFI_RISK_STREAM,
    address_field="contractAddress",
    fields="id blockNumber logIndex eventName contractAddress transactionHash",
)
_CASH_EVENTS = (*TRANSACTION_EVENTS, "WhitelistUpdated")


def reported_outflow(client: Web3Client, escrow: str, token: str, first: int, last: int) -> int:
    """Sum the position-token outflows a router transaction already accounted for.

    The hourly balance check is a backstop. A drop a router transaction caused has
    its own summary, so this reads the router's transaction events in the window and
    adds up what left through them. Whatever is left over moved some other way, such
    as a ``transferFrom`` through an allowance granted in an earlier transaction.

    Args:
        client: Ethereum RPC client.
        escrow: Router escrow address.
        token: Position token being accounted for.
        first: First block of the window, inclusive.
        last: Last block of the window, inclusive.

    Returns:
        The raw units that left the router through its own transactions. Zero when
        the window is empty or the index does not cover it.
    """
    first = max(first, indexed_event_start_block())
    if first > last:
        return 0
    rows = fetch_indexed_rows({escrow}, first, last, _OUTFLOW_STREAM)
    transactions = {
        row["transactionHash"]
        for row in rows
        if row["eventName"] in TRANSACTION_EVENTS and row["contractAddress"].lower() == escrow.lower()
    }
    raw = 0
    for transaction in sorted(transactions):
        receipt = client.eth.get_transaction_receipt(transaction)
        raw += token_outflow(client, escrow, token, receipt)
    return raw


def balance_drop_message(
    name: str, escrow: str, token: RouterToken, previous: Decimal, current: Decimal, explained: Decimal
) -> str | None:
    """Describe a position-token balance drop that no router transaction explains.

    Args:
        name: Issuer label.
        escrow: Escrow address.
        token: The position token, for its symbol, link, and price.
        previous: Previous balance, in whole tokens.
        current: Current balance, in whole tokens.
        explained: Net whole tokens that left through the router's own transactions,
            which already have a custody summary of their own. Negative when those
            transactions brought more in than they sent out.

    Returns:
        Alert text when an unexplained part of the movement is worth reporting. The
        first observation, where ``previous`` is zero, is a baseline and stays quiet.
    """
    if previous <= 0:
        return None
    # What left by some other route. A router transaction that brought tokens in makes
    # `explained` negative, so an outflow its inflow masks still surfaces here, and the
    # balance can even have risen while tokens were drained.
    unexplained = (previous - current) - explained
    if unexplained <= 0:
        return None
    value = token.price * unexplained if token.price is not None else None
    if value is not None:
        if value < CONSERVED_FLOOR_USD:
            return None
        worth = f", about {usd(value)}"
    else:
        if unexplained < UNPRICED_MIN_TOKENS:
            return None
        worth = ""
    if explained > 0:
        covered = f"Router transactions in the window account for {quantity(explained)} {token.label()} leaving."
    elif explained < 0:
        covered = (
            f"Router transactions in the window brought {quantity(-explained)} {token.label()} in, "
            "which this outflow would otherwise have been netted against."
        )
    else:
        covered = "No router transaction in the window accounts for it."
    return (
        f"*Infinifi {escape_markdown(name)}: unexplained position token outflow*\n\n"
        f"{token.label()} in the escrow went from {quantity(previous)} to {quantity(current)}.\n"
        f"Unexplained: {quantity(unexplained)} {token.label()}{worth}.\n"
        f"{covered}\n"
        f"Token: {token.footer()}\n"
        f"Escrow: {address_link(escrow)}\n\n"
        "A drop with no router transaction behind it moved through an allowance granted earlier. "
        "Check the token's transfers out of the escrow."
    )


def stale_message(escrow: str, updated_at: int | None, now: int, book_usd: Decimal) -> str | None:
    """Describe an escrow book that has not been updated for 48 hours.

    Args:
        escrow: Escrow address.
        updated_at: Unix time of a book report, or None when no recent report exists.
        now: Unix time of the block being read.
        book_usd: Escrow book, for the alert.

    Returns:
        Alert text when the book is older than 48 hours.
    """
    if updated_at is not None and now - updated_at <= STALE_SECONDS:
        return None
    detail = "has no TotalAssetsUpdated report in the last 48 hours."
    if updated_at is not None:
        when = datetime.fromtimestamp(updated_at, UTC).strftime("%d/%m/%Y %H:%M UTC")
        detail = f"last reported its book at {when} ({(now - updated_at) / 3600:.0f}h ago, threshold 48h)."
    return f"*Infinifi RWA Escrow Book Stale*\n\nEscrow {address_link(escrow)} {detail}\nBook: {usd(book_usd)}"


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
        f"*Infinifi {check.name} Book Versus Issuer Price*\n\n"
        f"The escrow book is {abs(gap):.2%} {direction} the issuer price, "
        f"past {check.threshold:.0%}.\n"
        f"Book: {usd(book)}\n"
        f"Issuer value: {usd(fair)}\n"
        f"Escrow: {address_link(check.escrow)}\n"
        f"Feed: {address_link(check.feed)}"
    )


def check_router_balances(client: Web3Client, block_number: int, books: list[EscrowBook]) -> None:
    """Back up the custody summaries with a scheduled position-token balance check.

    A drop a router transaction caused already has its own summary, so only the
    part no transaction in the window explains is reported. The accounting asset is
    left out: a USDC decrease is a normal deposit or withdrawal.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read balances at.
        books: Funded escrow farms. Unused: USDC on a router is not a position token.
    """
    del books
    positions = {(checksum(escrow), checksum(token)): name for name, escrow, token in ROUTER_POSITIONS}
    legacy_positions = set(positions)

    for (escrow, token), name in positions.items():
        metadata = read_token(client, token, block_number)
        raw = int(client.get_contract(token, ERC20_ABI).functions.balanceOf(escrow).call(block_identifier=block_number))
        current = metadata.amount(raw)
        if current is None:
            logger.warning("Cannot scale %s on router %s; balance check skipped", token, escrow)
            continue
        key = f"{PROTOCOL}_escrow_balance_{escrow.lower()}_{token.lower()}"
        block_key = f"{key}_block"
        previous = get_last_value_for_key_from_file(cache_filename, key)
        if previous == 0 and (escrow, token) in legacy_positions:
            previous = get_last_value_for_key_from_file(cache_filename, f"{PROTOCOL}_escrow_balance_{escrow.lower()}")
        since = int(get_last_value_for_key_from_file(cache_filename, block_key) or 0)
        message = None
        if previous and since:
            # Without a block cursor there is no window to attribute the drop to, so the
            # first run after this check was added records one and judges nothing.
            raw_explained = reported_outflow(client, escrow, token, since + 1, block_number)
            explained = metadata.amount(raw_explained) or Decimal(0)
            message = balance_drop_message(name, escrow, metadata, Decimal(str(previous)), current, explained)
        elif not since:
            logger.info("Router %s has no block cursor for %s yet; drop check deferred", escrow, token)
        if message is not None:
            require_delivery(Alert(AlertSeverity.HIGH, message, PROTOCOL, channel=custody_channel(), dispatch=False))
        write_last_value_with_timestamp_to_file(cache_filename, key, str(current))
        write_last_value_with_timestamp_to_file(cache_filename, block_key, block_number)


def book_reports(
    client: Web3Client, books: list[EscrowBook], block_number: int, now: int
) -> tuple[dict[str, int], bool]:
    """Read the latest book report of each funded escrow in the freshness window.

    Args:
        client: Ethereum RPC client.
        books: Escrow farms.
        block_number: Finalized block to read through.
        now: Unix time of that block.

    Returns:
        Escrow to its latest ``TotalAssetsUpdated`` time in the window, and whether
        the index covers the whole window. In the first 48 hours after the index
        starts, an escrow without an indexed report may still have reported earlier.
    """
    funded = {book.escrow for book in books if book.book_usd > 0}
    if not funded:
        return {}, True
    index_start = indexed_event_start_block()
    cutoff = now - STALE_SECONDS
    covered = int(client.eth.get_block(index_start)["timestamp"]) <= cutoff
    rows = fetch_indexed_rows(funded, index_start, block_number, _CUSTODY_STREAM, cutoff)
    reports: dict[str, int] = {}
    for row in rows:
        if row["eventName"] == "TotalAssetsUpdated":
            address = checksum(row["contractAddress"])
            reports[address] = max(reports.get(address, 0), int(row["blockTimestamp"]))
    return reports, covered


def funding_cutoff_block(client: Web3Client, block_number: int, cutoff: int) -> int:
    """Find the last Ethereum block at or before the freshness cutoff."""
    low = max(0, block_number - 20_000)
    while low and int(client.eth.get_block(low)["timestamp"]) > cutoff:
        low = max(0, low - 10_000)
    high = block_number
    while low + 1 < high:
        mid = (low + high) // 2
        if int(client.eth.get_block(mid)["timestamp"]) <= cutoff:
            low = mid
        else:
            high = mid
    return low


def was_funded_at(client: Web3Client, escrow: str, block_number: int) -> bool:
    """Check whether the escrow already carried a book at the start of the freshness window."""
    contract = client.get_contract(escrow, ESCROW_ABI)
    try:
        return int(contract.functions.totalAssets().call(block_identifier=block_number)) > 0
    except BadFunctionCallOutput:
        if client.eth.get_code(escrow, block_identifier=block_number):
            raise
        return False


def check_escrow_books(client: Web3Client, block_number: int, now: int, books: list[EscrowBook]) -> None:
    """Alert on stale reports and scan custody events through the block before live cutover."""
    reports, covered = book_reports(client, books, block_number, now)
    cutover = live_event_cutover_block()
    scan_end = min(block_number, cutover - 1) if cutover else block_number
    cutoff_block: int | None = None
    for book in books:
        stale_key = f"{PROTOCOL}_escrow_stale_{book.escrow.lower()}"
        message = (
            stale_message(book.escrow, reports.get(book.escrow), now, book.book_usd) if book.book_usd > 0 else None
        )
        if message is not None and not covered and book.escrow not in reports:
            # The last report may predate the index. Wait until the index spans 48 hours.
            logger.info("Escrow %s has no indexed report yet; staleness check deferred", book.escrow)
            message = None
        if message is not None:
            if cutoff_block is None:
                cutoff_block = funding_cutoff_block(client, block_number, now - STALE_SECONDS)
            if not was_funded_at(client, book.escrow, cutoff_block):
                message = None
        last = int(get_fresh_last_value_for_key_from_file(cache_filename, stale_key, HOURLY_CACHE_STALE_AFTER_SECONDS))
        if message is not None and last == 0:
            require_delivery(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))
        write_last_value_with_timestamp_to_file(cache_filename, stale_key, 1 if message is not None else 0)

        cursor_key = f"{PROTOCOL}_escrow_events_{book.escrow.lower()}"
        previous = int(get_last_value_for_key_from_file(cache_filename, cursor_key) or 0)
        if previous > block_number:
            raise ValueError(f"Escrow {book.escrow} cursor {previous} is ahead of block {block_number}")
        if previous >= scan_end:
            continue
        if previous:
            logs = [
                log
                for log in indexed_logs(client, book.escrow, ESCROW_ABI, previous + 1, scan_end)
                if log["event"] in _CASH_EVENTS
            ]
            # Every transaction event describes the same transaction, so one of them
            # carries the summary and the rest are dropped.
            summarised = set()
            for log in logs:
                if log["event"] in TRANSACTION_EVENTS:
                    tx = transaction_hash(log)
                    if tx in summarised:
                        continue
                    summarised.add(tx)
                if alert := build_custody_alert(client, book.escrow, log):
                    require_delivery(alert)
        write_last_value_with_timestamp_to_file(cache_filename, cursor_key, scan_end)


def check_issuer_prices(client: Web3Client, block_number: int) -> None:
    """Alert when an escrow book diverges from its issuer price, repeating every 24 hours.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.
    """
    for check in ISSUER_CHECKS:
        escrow = checksum(check.escrow)
        escrow_contract = client.get_contract(escrow, ESCROW_ABI).functions
        asset = escrow_contract.assetToken().call(block_identifier=block_number)
        asset_token = client.get_contract(asset, ERC20_ABI).functions
        asset_decimals = int(asset_token.decimals().call(block_identifier=block_number))
        book = token_amount(int(escrow_contract.totalAssets().call(block_identifier=block_number)), asset_decimals)
        position = client.get_contract(checksum(check.token), ERC20_ABI).functions
        position_decimals = int(position.decimals().call(block_identifier=block_number))
        balance = token_amount(int(position.balanceOf(escrow).call(block_identifier=block_number)), position_decimals)
        price = feed_price(client, check, block_number)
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
        latched = breached
        if breached:
            alert = Alert(AlertSeverity.HIGH, price_message(check, book, fair, gap), PROTOCOL, dispatch=False)
            if last:
                remind_if_due(key, alert)
            elif latched := send_alert(alert):
                # A skipped alert leaves the latch open, so the next run sends it again.
                mark_alert_sent(key)
        write_last_value_with_timestamp_to_file(cache_filename, key, 1 if latched else 0)


def main() -> None:
    """Read router balances, escrow staleness, and escrow cash events."""
    client = ChainManager.get_client(Chain.MAINNET)
    block = client.eth.get_block("finalized")
    block_number = int(block["number"])
    try:
        books, _ = read_books(client, block_number, include_empty=True)
        check_router_balances(client, block_number, books)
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
