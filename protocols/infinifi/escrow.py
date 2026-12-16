"""RWA escrow custody, report freshness, and issuer valuation checks."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext

from eth_utils import to_checksum_address
from web3.exceptions import BadFunctionCallOutput, ContractLogicError, Web3Exception
from web3.logs import DISCARD

from protocols.infinifi.common import (
    USD_STABLE_SYMBOLS,
    address_link,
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
from utils.config import Config
from utils.logger import get_logger
from utils.telegram import channel_configured, escape_markdown, send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.escrow")

STALE_SECONDS = 48 * 60 * 60
ROUTER_CUSTODY_THRESHOLD_USD = Config.get_env_int("INFINIFI_ROUTER_CUSTODY_THRESHOLD_USD", 100_000)
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
# Optional Telegram destination for routine custody movement alerts. Set
# TELEGRAM_CHAT_ID_INFINIFI_CUSTODY or TELEGRAM_TOPIC_ID_INFINIFI_CUSTODY to use it.
CUSTODY_CHANNEL = "infinifi_custody"
MAX_ALLOWANCE = 2**256 - 1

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


def custody_channel() -> str:
    """Return where routine custody movement alerts are delivered.

    Router transfers and approvals, escrow cash events, and position-token balance
    decreases go to the custody group while one is configured. Without it they go to
    the InfiniFi channel, like every other InfiniFi alert. Alert history stays under
    ``infinifi`` either way.

    Returns:
        ``CUSTODY_CHANNEL`` when it has a topic or chat id, otherwise an empty string,
        which makes ``send_alert`` use the protocol channel.
    """
    return CUSTODY_CHANNEL if channel_configured(CUSTODY_CHANNEL) else ""


def check_router_balances(client: Web3Client, block_number: int, books: list[EscrowBook]) -> None:
    """Track known position tokens on each registered router.

    The accounting asset is left to the cash-event alerts. A USDC decrease is a
    normal deposit or withdrawal, and the position-token text would describe it
    as a Midas redemption.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read balances at.
        books: Funded escrow farms. Unused: USDC on a router is not a position token.
    """
    del books
    positions = {(_checksum(escrow), _checksum(token)): name for name, escrow, token in ROUTER_POSITIONS}
    legacy_positions = set(positions)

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
            require_delivery(Alert(AlertSeverity.HIGH, message, PROTOCOL, channel=custody_channel(), dispatch=False))
        write_last_value_with_timestamp_to_file(cache_filename, key, str(current))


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
            address = _checksum(row["contractAddress"])
            reports[address] = max(reports.get(address, 0), int(row["blockTimestamp"]))
    return reports, covered


@dataclass(frozen=True)
class RouterToken:
    """Block-specific symbol, decimals, and estimated USD unit price for a token."""

    symbol: str
    decimals: int | None
    price: Decimal | None


_USDC_ROUTER_TOKEN = RouterToken(symbol="USDC", decimals=6, price=Decimal(1))


def _read_router_token(client: Web3Client, token: str, block: int) -> RouterToken:
    """Use known Ethereum USDC metadata or read a token's metadata at the event block."""
    if token == USDC:
        return _USDC_ROUTER_TOKEN

    erc20 = client.get_contract(token, _ERC20_ABI).functions
    # The symbol is display-only, and any contract can emit a matching log. An oversized
    # string length raises OverflowError, which web3 does not wrap.
    try:
        symbol = erc20.symbol().call(block_identifier=block).strip()
    except Web3Exception, UnicodeError, OverflowError:
        symbol = ""
    if not symbol.isprintable() or len(symbol) > 64:
        symbol = ""

    check = next((check for check in ISSUER_CHECKS if check.token.lower() == token.lower()), None)
    if check is None:
        # A token without a price always alerts, so failed decimals only cost display detail.
        try:
            return RouterToken(symbol, int(erc20.decimals().call(block_identifier=block)), None)
        except Web3Exception:
            return RouterToken(symbol, None, None)

    # RPC errors propagate so the caller retries instead of alerting on a missing price.
    try:
        decimals = int(erc20.decimals().call(block_identifier=block))
    except BadFunctionCallOutput, ContractLogicError:
        return RouterToken(symbol, None, None)
    try:
        price = _feed_price(client, check, block)
    except (BadFunctionCallOutput, ContractLogicError) as error:
        logger.warning("Cannot value router token %s at block %s: %s", token, block, error)
        return RouterToken(symbol, decimals, None)
    return RouterToken(symbol, decimals, price if price > 0 else None)


def router_movements(client: Web3Client, escrow: str, log: dict, receipt: dict) -> list[str]:
    """Render all movements when total outflow or an individual approval crosses the USD threshold.

    Unlimited approvals and movements with an unknown USD value also trigger the alert.
    """
    decoder = client.get_contract(escrow, _MOVEMENT_ABI)
    block = int(log["blockNumber"])
    tokens: dict[str, RouterToken] = {}
    lines: list[str] = []
    outflow_usd = Decimal(0)
    alert_on_approval = False
    has_unpriced_movement = False
    for event_name, owner, counterparty in (("Transfer", "from", "to"), ("Approval", "owner", "spender")):
        is_transfer = event_name == "Transfer"
        for movement in getattr(decoder.events, event_name)().process_receipt(receipt, errors=DISCARD):
            args = movement["args"]
            raw = int(args["value"])
            if _checksum(args[owner]) != escrow or not raw:
                continue
            recipient = _checksum(args[counterparty])
            if is_transfer and recipient == escrow:
                continue
            # ERC-721 has identical topics, but its third indexed parameter cannot be decoded by this ABI.
            token = _checksum(movement["address"])
            if token not in tokens:
                tokens[token] = _read_router_token(client, token, block)
            metadata = tokens[token]
            asset = address_link(token)
            if metadata.symbol:
                asset = f"{escape_markdown(metadata.symbol)} ({asset})"
            verb = "Sent" if is_transfer else "Approved"
            if not is_transfer and raw == MAX_ALLOWANCE:
                alert_on_approval = True
                lines.append(f"{verb} unlimited {asset} to {address_link(recipient)}")
                continue

            # Compare before rounding for display, including amounts just above the threshold.
            with localcontext(prec=78):
                amount = token_amount(raw, metadata.decimals) if metadata.decimals is not None else None
                value = amount * metadata.price if amount is not None and metadata.price is not None else None
                if value is not None and is_transfer:
                    outflow_usd += value
            if value is None:
                has_unpriced_movement = True
            elif not is_transfer and value > ROUTER_CUSTODY_THRESHOLD_USD:
                alert_on_approval = True
            quantity = f"{amount:,f}" if amount is not None else f"{raw:,} raw units"
            lines.append(f"{verb} {quantity} {asset} to {address_link(recipient)}")

    if outflow_usd > ROUTER_CUSTODY_THRESHOLD_USD or alert_on_approval or has_unpriced_movement:
        return lines
    return []


def build_custody_alert(client: Web3Client, escrow: str, log: dict, receipt: dict | None = None) -> Alert | None:
    """Render a verified cash, router movement, or whitelist event.

    Cash and router movements are routed to ``custody_channel()``. A whitelist change
    alters what the router may call, so it always goes to the InfiniFi channel.
    """
    name = log["event"]
    block = int(log["blockNumber"])
    if name == "CallSuccess":
        if receipt is None:
            receipt = client.eth.get_transaction_receipt(log["transactionHash"])
        movements = router_movements(client, escrow, log, receipt)
        if not movements:
            return None
        message = (
            "*Infinifi Escrow Router Custody*\n\n"
            f"Router: {address_link(escrow)}\n"
            + "\n".join(movements)
            + f"\nTransaction: {tx_link(transaction_hash(log))}"
        )
        return Alert(
            AlertSeverity.HIGH,
            message,
            PROTOCOL,
            channel=custody_channel(),
            dispatch=False,
            include_severity_emoji=False,
        )
    if name == "WhitelistUpdated":
        args = log["args"]
        action = "enabled" if args["enabled"] else "disabled"
        message = (
            "⚠️ *Infinifi Escrow Router Whitelist*\n\n"
            f"Router {address_link(escrow)} {action} {address_link(args['target'])}.\n"
            f"Transaction: {tx_link(transaction_hash(log))}"
        )
        return Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    asset = client.get_contract(escrow, _ESCROW_ABI).functions.assetToken().call(block_identifier=block)
    token = client.get_contract(asset, _ERC20_ABI).functions
    symbol = str(token.symbol().call(block_identifier=block))
    if symbol not in USD_STABLE_SYMBOLS:
        raise ValueError(f"Escrow {escrow} asset {symbol} is not a known USD stable")
    decimals = int(token.decimals().call(block_identifier=block))
    return Alert(
        AlertSeverity.MEDIUM,
        cash_message(escrow, log, decimals),
        PROTOCOL,
        channel=custody_channel(),
        dispatch=False,
    )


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
                for log in indexed_logs(client, book.escrow, _ESCROW_ABI, previous + 1, scan_end)
                if log["event"] in _CASH_EVENTS
            ]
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
    """Alert when an escrow book diverges from its issuer price, repeating every 24 hours.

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
