"""RWA escrow custody, report freshness, and issuer valuation checks."""

import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal

from eth_utils import to_checksum_address
from web3.exceptions import BadFunctionCallOutput, ContractLogicError
from web3.logs import DISCARD

from protocols.infinifi.common import (
    UNWINDING_DEPLOY_BLOCK,
    USD_STABLE_SYMBOLS,
    address_link,
    chunk_ranges,
    event,
    indexed_event_start_block,
    live_event_cutover_block,
    require_delivery,
    token_amount,
    transaction_hash,
    tx_link,
    usd,
    view,
)
from protocols.infinifi.junior import EscrowBook, read_books
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM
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
from utils.subscriber.envio import EnvioQueryError, fetch_chain_heads, fetch_range, http_poster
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
    view("receiver", ["address"]),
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
    event(
        "TotalAssetsUpdated",
        [
            ("_timestamp", "uint256", True),
            ("_receiver", "address", False),
            ("_old", "uint256", False),
            ("_new", "uint256", False),
        ],
    ),
    event("CallSuccess", [("timestamp", "uint256", True), ("target", "address", False), ("data", "bytes", False)]),
    event(
        "WhitelistUpdated",
        [("timestamp", "uint256", True), ("target", "address", False), ("enabled", "bool", False)],
    ),
]

_MOVEMENT_ABI = [
    event("Transfer", [("from", "address", True), ("to", "address", True), ("value", "uint256", False)]),
    event("Approval", [("owner", "address", True), ("spender", "address", True), ("value", "uint256", False)]),
]
_CUSTODY_STREAM = replace(
    INFINIFI_RISK_STREAM,
    address_field="contractAddress",
    fields="id blockNumber blockTimestamp logIndex eventName contractAddress",
)
_CASH_EVENTS = ("TokensSent", "TokensWithdrawn", "CallSuccess", "WhitelistUpdated")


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
    return f"⚠️ *Infinifi RWA Escrow Book Stale*\n\nEscrow {address_link(escrow)} {detail}\nBook: {usd(book_usd)}"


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


def check_router_balances(client: Web3Client, block_number: int, books: list[EscrowBook]) -> None:
    """Track known position tokens and the accounting asset of each registered router."""
    legacy_positions = {(_checksum(escrow), _checksum(token)): name for name, escrow, token in ROUTER_POSITIONS}
    positions = legacy_positions.copy()
    for book in books:
        router = client.get_contract(book.escrow, _ESCROW_ABI).functions
        if _checksum(router.receiver().call(block_identifier=block_number)) == book.escrow:
            asset = _checksum(router.assetToken().call(block_identifier=block_number))
            positions.setdefault((book.escrow, asset), "RWA")

    for (escrow, token), name in positions.items():
        token_contract = client.get_contract(token, _ERC20_ABI).functions
        raw = int(token_contract.balanceOf(escrow).call(block_identifier=block_number))
        decimals = int(token_contract.decimals().call(block_identifier=block_number))
        symbol = str(token_contract.symbol().call(block_identifier=block_number))
        current = token_amount(raw, decimals)
        key = f"{PROTOCOL}_escrow_balance_{escrow.lower()}_{token.lower()}"
        previous = get_last_value_for_key_from_file(cache_filename, key)
        if previous == 0 and (escrow, token) in legacy_positions:
            previous = get_last_value_for_key_from_file(cache_filename, f"{PROTOCOL}_escrow_balance_{escrow.lower()}")
        message = balance_drop_message(name, escrow, symbol, Decimal(str(previous or 0)), current)
        if message is not None:
            require_delivery(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False))
        write_last_value_with_timestamp_to_file(cache_filename, key, str(current))


def book_reports(client: Web3Client, books: list[EscrowBook], block_number: int, now: int) -> dict[str, int]:
    """Read recent book reports, independently of transfers or router calls."""
    funded = {book.escrow for book in books if book.book_usd > 0}
    if not funded:
        return {}
    first = max(UNWINDING_DEPLOY_BLOCK, block_number - 20_000)
    while first > UNWINDING_DEPLOY_BLOCK and int(client.eth.get_block(first)["timestamp"]) >= now - STALE_SECONDS:
        first = max(UNWINDING_DEPLOY_BLOCK, first - 10_000)

    reports: dict[str, int] = {}
    index_start = indexed_event_start_block() if live_event_cutover_block() else None
    if index_start and block_number >= index_start:
        post = http_poster(os.environ["ENVIO_GRAPHQL_URL"])
        head = fetch_chain_heads(post).get(1)
        if head is None or head.latest_processed_block < block_number:
            raise EnvioQueryError(f"InfiniFi escrow reports have not reached block {block_number}")
        rows, _ = fetch_range(post, _CUSTODY_STREAM, 1, funded, max(first, index_start) - 1, block_number, 500, 60)
        reports = {
            _checksum(row["contractAddress"]): int(row["blockTimestamp"])
            for row in rows
            if row["eventName"] == "TotalAssetsUpdated"
        }

    # The first 48 hours after Envio deployment can depend on the last report
    # before the index starts. Read that bounded window only for freshness.
    last_rpc_block = min(block_number, index_start - 1) if index_start else block_number
    if first <= last_rpc_block:
        for address in funded:
            contract = client.get_contract(address, _ESCROW_ABI)
            for start, end in chunk_ranges(first, last_rpc_block):
                logs = contract.events.TotalAssetsUpdated().get_logs(from_block=start, to_block=end)
                if logs:
                    reports[address] = max(reports.get(address, 0), *(int(log["args"]["_timestamp"]) for log in logs))
    return reports


def router_movements(client: Web3Client, escrow: str, log: dict, receipt: dict) -> list[str]:
    """Render the receipt's ERC-20 outflows and positive approvals owned by the router."""
    decoder = client.get_contract(escrow, _MOVEMENT_ABI)
    movements = []
    for name, sender, recipient in (("Transfer", "from", "to"), ("Approval", "owner", "spender")):
        for movement in getattr(decoder.events, name)().process_receipt(receipt, errors=DISCARD):
            args = movement["args"]
            if _checksum(args[sender]) != escrow or not int(args["value"]):
                continue
            if name == "Transfer" and _checksum(args[recipient]) == escrow:
                continue
            # ERC-721 has identical topics, but its third indexed parameter cannot be decoded by this ABI.
            token = movement["address"]
            raw = int(args["value"])
            try:
                erc20 = client.get_contract(token, _ERC20_ABI).functions
                block = int(log["blockNumber"])
                decimals = int(erc20.decimals().call(block_identifier=block))
                amount = f"{token_amount(raw, decimals):,.6g}"
            except BadFunctionCallOutput, ContractLogicError:
                amount = f"{raw} raw units"
            verb = "Sent" if name == "Transfer" else "Approved"
            movements.append(f"{verb} {amount} of {address_link(token)} to {address_link(args[recipient])}")
    return movements


def build_custody_alert(client: Web3Client, escrow: str, log: dict, receipt: dict | None = None) -> Alert | None:
    """Render a verified cash, router movement, or whitelist event."""
    name = log["event"]
    block = int(log["blockNumber"])
    if name == "CallSuccess":
        if receipt is None:
            receipt = client.eth.get_transaction_receipt(log["transactionHash"])
        movements = router_movements(client, escrow, log, receipt)
        if not movements:
            return None
        message = (
            "⚠️ *Infinifi Escrow Router Custody*\n\n"
            f"Router: {address_link(escrow)}\n"
            + "\n".join(movements)
            + f"\nTransaction: {tx_link(transaction_hash(log))}"
        )
        severity = AlertSeverity.HIGH
    elif name == "WhitelistUpdated":
        args = log["args"]
        action = "enabled" if args["enabled"] else "disabled"
        message = (
            "⚠️ *Infinifi Escrow Router Whitelist*\n\n"
            f"Router {address_link(escrow)} {action} {address_link(args['target'])}.\n"
            f"Transaction: {tx_link(transaction_hash(log))}"
        )
        severity = AlertSeverity.HIGH
    else:
        asset = client.get_contract(escrow, _ESCROW_ABI).functions.assetToken().call(block_identifier=block)
        token = client.get_contract(asset, _ERC20_ABI).functions
        symbol = str(token.symbol().call(block_identifier=block))
        if symbol not in USD_STABLE_SYMBOLS:
            raise ValueError(f"Escrow {escrow} asset {symbol} is not a known USD stable")
        decimals = int(token.decimals().call(block_identifier=block))
        message, severity = cash_message(escrow, log, decimals), AlertSeverity.MEDIUM
    return Alert(severity, message, PROTOCOL, dispatch=False)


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
    contract = client.get_contract(escrow, _ESCROW_ABI)
    try:
        return int(contract.functions.totalAssets().call(block_identifier=block_number)) > 0
    except BadFunctionCallOutput:
        if client.eth.get_code(escrow, block_identifier=block_number):
            raise
        return False


def check_escrow_books(client: Web3Client, block_number: int, now: int, books: list[EscrowBook]) -> None:
    """Alert on stale reports and scan custody events through the block before live cutover."""
    reports = book_reports(client, books, block_number, now)
    cutover = live_event_cutover_block()
    scan_end = min(block_number, cutover - 1) if cutover else block_number
    cutoff_block: int | None = None
    for book in books:
        stale_key = f"{PROTOCOL}_escrow_stale_{book.escrow.lower()}"
        message = (
            stale_message(book.escrow, reports.get(book.escrow), now, book.book_usd) if book.book_usd > 0 else None
        )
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
            contract = client.get_contract(book.escrow, _ESCROW_ABI)
            logs: list[dict] = []
            for start, end in chunk_ranges(previous + 1, scan_end):
                for name in _CASH_EVENTS:
                    logs.extend(getattr(contract.events, name)().get_logs(from_block=start, to_block=end))
            logs.sort(key=lambda entry: (entry["blockNumber"], entry["logIndex"]))
            seen_router_calls = set()
            for log in logs:
                tx = transaction_hash(log)
                if log["event"] == "CallSuccess":
                    if tx in seen_router_calls:
                        continue
                    seen_router_calls.add(tx)
                if alert := build_custody_alert(client, book.escrow, log):
                    require_delivery(alert)
        write_last_value_with_timestamp_to_file(cache_filename, cursor_key, scan_end)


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
