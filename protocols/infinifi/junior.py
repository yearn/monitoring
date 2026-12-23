"""Projected junior floor, from lock buckets and open unwinding positions.

A loss is taken in full by every lock bucket and every unwinding position.
Unwinding does not release principal early: a position stays slashable until
``toEpoch``, which for someone who starts unwinding now is about one week
more than the bucket they locked into. The floor at a horizon is the junior
that would still be slashable then if every locked holder started unwinding
immediately.

Exposure is the RWA escrow farms. Pendle, outland, and other maturity farms
stay out of that book. The old name-matched "safe farm" list is not used.
"""

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from eth_abi import decode
from eth_abi.exceptions import DecodingError
from eth_utils import to_checksum_address
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from protocols.infinifi.common import (
    FARM_REGISTRY,
    LOCKING_CONTROLLER,
    MATURITY_FARM_TYPE,
    UNWINDING_MODULE,
    USD_STABLE_SYMBOLS,
    batch_call,
    event,
    indexed_event_start_block,
    live_event_cutover_block,
    require_delivery,
    token_amount,
    tx_link,
    usd,
    view,
)
from protocols.infinifi.indexed import fetch_indexed_rows
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM
from utils.alert import Alert, AlertSeverity
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.formatting import address_link
from utils.logger import get_logger
from utils.multicall import try_aggregate
from utils.subscriber.envio import EnvioQueryError
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.junior")

EPOCH_SECONDS = 7 * 24 * 60 * 60
EPOCH_OFFSET = 3 * 24 * 60 * 60
FLOOR_HORIZON_WEEKS = 4
RWA_COVERAGE_MIN = Decimal("0.20")
RWA_COVERAGE_CLEAR = Decimal("0.21")
SINGLE_UNWIND_WEI = 500_000 * 10**18
WAVE_FRACTION = Decimal("0.10")
WAVE_SECONDS = 7 * 24 * 60 * 60

_STATE_KEY = f"{PROTOCOL}_junior_state"
_FLOOR_RWA_KEY = f"{PROTOCOL}_junior_floor_rwa_breach"
_WAVE_KEY = f"{PROTOCOL}_junior_wave_breach"
_UNWIND_STREAM = replace(INFINIFI_RISK_STREAM, fields=INFINIFI_RISK_STREAM.fields + " account positionTimestamp")

_LOCK_ABI = [
    view("getEnabledBuckets", ["uint32[]"]),
    view("buckets", ["address", "uint256", "uint256"], ["uint32"]),
    view("globalReceiptToken", ["uint256"]),
]
_UNWIND_ABI = [
    view("totalReceiptTokens", ["uint256"]),
    view("balanceOf", ["uint256"], ["address", "uint256"]),
    event(
        "UnwindingStarted",
        [
            ("timestamp", "uint256", True),
            ("user", "address", False),
            ("receiptTokens", "uint256", False),
            ("unwindingEpochs", "uint32", False),
            ("rewardWeight", "uint256", False),
        ],
    ),
    event(
        "UnwindingCanceled",
        [
            ("timestamp", "uint256", True),
            ("user", "address", False),
            ("startUnwindingTimestamp", "uint256", False),
            ("newUnwindingEpochs", "uint32", False),
        ],
    ),
    event(
        "Withdrawal",
        [
            ("timestamp", "uint256", True),
            ("startUnwindingTimestamp", "uint256", False),
            ("user", "address", False),
        ],
    ),
]
_REGISTRY_ABI = [view("getTypeFarms", ["address[]"], ["uint256"])]
_FARM_ABI = [
    view("escrow", ["address"]),
    view("assets", ["uint256"]),
    view("assetToken", ["address"]),
]
_ERC20_ABI = [view("decimals", ["uint8"]), view("symbol", ["string"])]


@dataclass(frozen=True)
class Position:
    """One open unwinding position, identified by its holder and start time."""

    user: str
    start: int
    to_epoch: int


@dataclass(frozen=True)
class Start:
    """Receipt tokens that began unwinding, from the event rather than the live balance."""

    timestamp: int
    amount: int


@dataclass(frozen=True)
class EscrowBook:
    """An RWA escrow farm's booked assets."""

    farm: str
    escrow: str
    book_usd: Decimal


@dataclass
class JuniorState:
    """Cursor and the unwinding positions rebuilt from events."""

    cursor: int
    positions: dict[str, Position]
    starts: list[Start]


def epoch_of(timestamp: int) -> int:
    """Return the InfiniFi epoch containing ``timestamp``.

    Epochs last one week and begin on Sunday 00:00 UTC, matching ``EpochLib``.

    Args:
        timestamp: Unix time.

    Returns:
        The epoch number.
    """
    return (timestamp - EPOCH_OFFSET) // EPOCH_SECONDS


def epoch_start(epoch: int) -> int:
    """Return the Unix time at which an epoch begins."""
    return epoch * EPOCH_SECONDS + EPOCH_OFFSET


def position_key(user: str, start: int) -> str:
    """Identify a position the way ``UnwindingModule`` does, by holder and start time."""
    return f"{to_checksum_address(user).lower()}:{start}"


def to_epoch_of(start: int, unwinding_epochs: int) -> int:
    """Return the epoch at which a position that started unwinding at ``start`` can exit.

    Args:
        start: ``UnwindingStarted`` timestamp.
        unwinding_epochs: The bucket length, in weeks.

    Returns:
        ``epoch(start) + 1 + unwinding_epochs``. The position is slashable while
        the current epoch is still below this.
    """
    return epoch_of(start) + 1 + unwinding_epochs


def locked_floor(buckets: dict[int, int], horizon_weeks: int) -> int:
    """Receipt tokens in buckets still slashable ``horizon_weeks`` from now.

    A holder in the N-week bucket who starts unwinding now remains slashable for
    N + 1 weeks, so bucket ``n`` counts while ``n + 1 > horizon``.

    Args:
        buckets: Unwinding-epoch length to ``totalReceiptTokens``.
        horizon_weeks: Weeks ahead. Zero is the current balance.

    Returns:
        Receipt tokens, 18 decimals.
    """
    return sum(amount for weeks, amount in buckets.items() if weeks + 1 > horizon_weeks)


def unwinding_floor(
    positions: dict[str, Position], balances: dict[str, int], current_epoch: int, horizon_weeks: int
) -> int:
    """Receipt tokens in unwinding positions still slashable at the horizon.

    Args:
        positions: Open positions keyed by :func:`position_key`.
        balances: Live ``balanceOf`` for those keys, in receipt tokens.
        current_epoch: Epoch of the block being read.
        horizon_weeks: Weeks ahead.

    Returns:
        Receipt tokens still slashable, 18 decimals.
    """
    return sum(
        balances.get(key, 0) for key, position in positions.items() if position.to_epoch > current_epoch + horizon_weeks
    )


def reduce_logs(logs: list[dict]) -> tuple[dict[str, Position], list[Start]]:
    """Rebuild open positions and unwinding starts from decoded events.

    Args:
        logs: ``UnwindingStarted``, ``UnwindingCanceled``, and ``Withdrawal`` logs
            in execution order.

    Returns:
        Open positions, and every start including ones that later closed.
    """
    positions: dict[str, Position] = {}
    starts: list[Start] = []
    for log in logs:
        name = log["event"]
        args = log["args"]
        if name == "UnwindingStarted":
            start = int(args["timestamp"])
            user = to_checksum_address(args["user"])
            positions[position_key(user, start)] = Position(
                user, start, to_epoch_of(start, int(args["unwindingEpochs"]))
            )
            starts.append(Start(start, int(args["receiptTokens"])))
        elif name in ("UnwindingCanceled", "Withdrawal"):
            user = to_checksum_address(args["user"])
            positions.pop(position_key(user, int(args["startUnwindingTimestamp"])), None)
    return positions, starts


def wave_amount(starts: list[Start], now: int) -> int:
    """Receipt tokens that started unwinding inside the trailing window.

    Args:
        starts: Start events, including ones that later closed.
        now: Unix time of the block being read.

    Returns:
        Sum of event amounts whose timestamp is inside the window.
    """
    cutoff = now - WAVE_SECONDS
    return sum(start.amount for start in starts if start.timestamp >= cutoff)


def single_unwind_message(start: Start, user: str) -> str | None:
    """Describe one unwinding start at or above $500k of iUSD.

    Args:
        start: The event amount and time.
        user: Holder who started unwinding.

    Returns:
        Alert text, or None below the threshold. Callers drop starts older than the window.
    """
    if start.amount < SINGLE_UNWIND_WEI:
        return None
    amount = token_amount(start.amount, 18)
    when = datetime.fromtimestamp(start.timestamp, UTC).strftime("%d/%m/%Y %H:%M UTC")
    return (
        "⚠️ *Infinifi Junior Unwind*\n\n"
        f"{address_link(user)} started unwinding {usd(amount)} of iUSD at {when}.\n\n"
        "A position stays slashable until it finishes unwinding, so this is not an escape from a "
        "loss booked in the meantime. It is an early sign that holders expect one."
    )


def apply_logs(state: JuniorState, logs: list[dict]) -> list[tuple[str, Start]]:
    """Fold new events into open positions and return the starts they contain.

    Args:
        state: Positions rebuilt so far. Mutated in place.
        logs: New decoded events, in execution order.

    Returns:
        ``(user, start)`` for each ``UnwindingStarted`` in ``logs``.
    """
    opened: list[tuple[str, Start]] = []
    for log in logs:
        positions, starts = reduce_logs([log])
        if log["event"] == "UnwindingStarted":
            user = to_checksum_address(log["args"]["user"])
            opened.append((user, starts[0]))
            state.positions.update(positions)
        else:
            # A cancel or withdrawal removes the position reduce_logs would have dropped.
            name = log["event"]
            if name in ("UnwindingCanceled", "Withdrawal"):
                user = to_checksum_address(log["args"]["user"])
                state.positions.pop(position_key(user, int(log["args"]["startUnwindingTimestamp"])), None)
        state.starts.extend(starts)
    return opened


def encode_state(state: JuniorState) -> str:
    """Serialize the cursor, open positions, and recent starts.

    Amounts are strings because a receipt-token quantity does not fit in a
    53-bit integer.

    Args:
        state: State to store.

    Returns:
        A JSON string.
    """
    return json.dumps(
        {
            "cursor": state.cursor,
            "positions": [[position.user, position.start, position.to_epoch] for position in state.positions.values()],
            "starts": [[start.timestamp, str(start.amount)] for start in state.starts],
        },
        separators=(",", ":"),
    )


def decode_state(raw: object) -> JuniorState:
    """Read :func:`encode_state` output, or an empty state when nothing is stored.

    Args:
        raw: Cached JSON, ``0``, or an empty value.

    Returns:
        The stored state. A malformed cache raises ``ValueError`` rather than
        silently starting over and alerting on old unwinds.
    """
    if raw in (0, "0", None, ""):
        return JuniorState(0, {}, [])
    try:
        payload = json.loads(str(raw))
        positions = {
            position_key(user, int(start)): Position(to_checksum_address(user), int(start), int(to_epoch))
            for user, start, to_epoch in payload["positions"]
        }
        starts = [Start(int(timestamp), int(amount)) for timestamp, amount in payload["starts"]]
        return JuniorState(int(payload["cursor"]), positions, starts)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError(f"InfiniFi junior cache is unreadable: {error}") from error


def indexed_positions(from_block: int, to_block: int, since: int | None = None, fail_fast: bool = False) -> list[dict]:
    """Read unwinding history from Envio once it has indexed the requested block.

    ``fail_fast`` is for the live delivery loop; see ``fetch_indexed_rows``.
    """
    return fetch_indexed_rows({UNWINDING_MODULE}, from_block, to_block, _UNWIND_STREAM, since, fail_fast)


def indexed_unwind_log(row: dict) -> dict:
    """Map the indexed lifecycle fields to the existing position reducer."""
    name = row["eventName"]
    args = {"timestamp": int(row["blockTimestamp"]), "user": row["account"]}
    if name == "UnwindingStarted":
        args.update(receiptTokens=int(row["amount"]), unwindingEpochs=int(row["epoch"]))
    else:
        args["startUnwindingTimestamp"] = int(row["positionTimestamp"])
    return {"event": name, "args": args}


def read_junior_totals(client: Web3Client, block_number: int) -> tuple[int, int]:
    """Return locked iUSD and unwinding iUSD at a single block, in one batch."""
    locking = client.get_contract(LOCKING_CONTROLLER, _LOCK_ABI).functions
    unwinding = client.get_contract(UNWINDING_MODULE, _UNWIND_ABI).functions
    locked, unwound = batch_call(client, [locking.globalReceiptToken(), unwinding.totalReceiptTokens()], block_number)
    return int(locked), int(unwound)


def read_junior_total(client: Web3Client, block_number: int) -> int:
    """Return all locked and unwinding iUSD at a single block."""
    return sum(read_junior_totals(client, block_number))


def wave_message(waved: int, junior_wei: int) -> str:
    """Render a rolling seven-day gross unwind threshold crossing."""
    return (
        "⚠️ *Infinifi Junior Flight*\n\n"
        f"{usd(token_amount(waved, 18))} of iUSD started unwinding in the last 7 days, "
        f"more than {WAVE_FRACTION:.0%} of junior ({usd(token_amount(junior_wei, 18))})."
    )


def live_unwind_message(client: Web3Client, event_row: dict, log: dict) -> str | None:
    """Alert on a big start or the first start to cross the rolling wave threshold."""
    timestamp = int(log["args"]["timestamp"])
    start = Start(timestamp, int(log["args"]["receiptTokens"]))
    block = int(event_row["blockNumber"])
    index = int(event_row["logIndex"])
    cutoff = timestamp - WAVE_SECONDS
    index_start = indexed_event_start_block()
    history = indexed_positions(index_start, block, cutoff, fail_fast=True)
    previous = sum(
        int(row["amount"])
        for row in history
        if row["eventName"] == "UnwindingStarted" and (int(row["blockNumber"]), int(row["logIndex"])) < (block, index)
    )
    # TODO: starts before the index are not counted, so for its first seven days
    # (to 16/12/2026) the wave can cross later than it did on chain.
    junior = read_junior_total(client, block)
    threshold = junior * WAVE_FRACTION
    messages = [single_unwind_message(start, log["args"]["user"])]
    if junior > 0 and previous <= threshold < previous + start.amount:
        messages.append(wave_message(previous + start.amount, junior))
    if message := "\n\n".join(filter(None, messages)):
        return f"{message}\nTransaction: {tx_link(event_row['transactionHash'])}"
    return None


def read_buckets(client: Web3Client, block_number: int) -> dict[int, int]:
    """Read each enabled lock bucket's receipt-token balance.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.

    Returns:
        Bucket length in weeks to ``totalReceiptTokens``.
    """
    locking = client.get_contract(LOCKING_CONTROLLER, _LOCK_ABI)
    weeks = list(locking.functions.getEnabledBuckets().call(block_identifier=block_number))
    if not weeks:
        return {}
    rows = batch_call(client, [locking.functions.buckets(week) for week in weeks], block_number)
    return {int(week): int(row[1]) for week, row in zip(weeks, rows, strict=True)}


def read_balances(client: Web3Client, positions: dict[str, Position], block_number: int) -> dict[str, int]:
    """Read the live receipt-token balance of each open unwinding position.

    Args:
        client: Ethereum RPC client.
        positions: Open positions.
        block_number: Block to read at.

    Returns:
        Position key to ``balanceOf``, including accrued rewards and applied losses.
    """
    items = list(positions.items())
    if not items:
        return {}
    module = client.get_contract(UNWINDING_MODULE, _UNWIND_ABI)
    raw = batch_call(
        client,
        [module.functions.balanceOf(position.user, position.start) for _key, position in items],
        block_number,
    )
    return {key: int(value) for (key, _position), value in zip(items, raw, strict=True)}


def _decode_escrow(data: bytes | None) -> str | None:
    """Decode one ``escrow()`` result the way web3 decodes the single call.

    Args:
        data: Raw return data, or None when the call reverted.

    Returns:
        The escrow address. None when the call reverted or the data is not an
        ABI-encoded address, which web3 reports as ``BadFunctionCallOutput``.
    """
    if data is None:
        return None
    try:
        (escrow,) = decode(["address"], data)
    except DecodingError:
        return None
    return to_checksum_address(escrow)


def _escrow_addresses(client: Web3Client, contracts: list, block_number: int) -> list[str | None]:
    """Return each farm's escrow, or None when ``escrow()`` reverts.

    Most maturity farms have no escrow, and a JSON-RPC batch fails as a whole on
    the first revert, so every farm is probed in one Multicall3 read instead.
    """
    try:
        raw = try_aggregate(
            client, [(contract.address, contract.encode_abi("escrow")) for contract in contracts], block_number
        )
        return [_decode_escrow(data) for data in raw]
    except Exception as batch_error:
        logger.warning("Escrow multicall failed (%s); reading farms one by one", batch_error)
        found: list[str | None] = []
        for contract in contracts:
            try:
                found.append(to_checksum_address(contract.functions.escrow().call(block_identifier=block_number)))
            except ContractLogicError, BadFunctionCallOutput:
                found.append(None)
            except Exception:
                raise batch_error from None
        return found


def _asset_usd(client: Web3Client, farm_contract: Any, block_number: int) -> Decimal:
    asset = farm_contract.functions.assetToken().call(block_identifier=block_number)
    token = client.get_contract(asset, _ERC20_ABI).functions
    symbol = str(token.symbol().call(block_identifier=block_number))
    if symbol not in USD_STABLE_SYMBOLS:
        raise ValueError(f"Farm asset {symbol} ({asset}) is not a known USD stable")
    decimals = int(token.decimals().call(block_identifier=block_number))
    raw = int(farm_contract.functions.assets().call(block_identifier=block_number))
    return token_amount(raw, decimals)


def _asset_books(client: Web3Client, contracts: list, block_number: int) -> list[Decimal | Exception]:
    """Return each farm's booked assets in dollars, or the error that kept it from being read.

    Two batches cover every farm. When either fails, each farm is read on its own,
    so one unreadable farm cannot hide the others.
    """
    try:
        raw = batch_call(
            client,
            [fn for contract in contracts for fn in (contract.functions.assetToken(), contract.functions.assets())],
            block_number,
        )
        assets, amounts = raw[0::2], raw[1::2]
        unique = list(dict.fromkeys(assets))
        tokens = [client.get_contract(asset, _ERC20_ABI).functions for asset in unique]
        metadata = batch_call(
            client, [fn for token in tokens for fn in (token.symbol(), token.decimals())], block_number
        )
    except Exception as batch_error:
        logger.warning("Maturity farm batch failed (%s); reading farms one by one", batch_error)
        found: list[Decimal | Exception] = []
        for contract in contracts:
            try:
                found.append(_asset_usd(client, contract, block_number))
            except Exception as error:
                found.append(error)
        return found
    tokens_by_asset = {
        asset: (str(symbol), int(decimals))
        for asset, symbol, decimals in zip(unique, metadata[0::2], metadata[1::2], strict=True)
    }
    books: list[Decimal | Exception] = []
    for asset, amount in zip(assets, amounts, strict=True):
        symbol, decimals = tokens_by_asset[asset]
        if symbol in USD_STABLE_SYMBOLS:
            books.append(token_amount(int(amount), decimals))
        else:
            books.append(ValueError(f"Farm asset {symbol} ({asset}) is not a known USD stable"))
    return books


def read_books(client: Web3Client, block_number: int) -> tuple[list[EscrowBook], Decimal]:
    """Split maturity farms into RWA escrows and everything else.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.

    Returns:
        Funded escrow farms, and the booked assets of maturity farms that have no
        escrow. A farm whose ``escrow()`` reverts is in the second group.

    Raises:
        ValueError: An escrow farm's asset is not a known USD stable, or its
            assets cannot be read. An understated book would hide a thin floor.
    """
    registry = client.get_contract(FARM_REGISTRY, _REGISTRY_ABI)
    farms = list(registry.functions.getTypeFarms(MATURITY_FARM_TYPE).call(block_identifier=block_number))
    contracts = [client.get_contract(farm, _FARM_ABI) for farm in farms]
    escrows = _escrow_addresses(client, contracts, block_number)
    books: list[EscrowBook] = []
    secondary = Decimal(0)
    values = _asset_books(client, contracts, block_number)
    for farm, escrow, book in zip(farms, escrows, values, strict=True):
        if isinstance(book, Exception):
            if escrow is None:
                logger.warning("Skipping maturity farm %s: %s", farm, book)
                continue
            raise book
        if escrow is None:
            secondary += book
        elif book > 0:
            books.append(EscrowBook(to_checksum_address(farm), escrow, book))
    return books, secondary


def _floor_message(
    floor_usd: Decimal,
    rwa_book: Decimal,
    secondary_usd: Decimal,
    when: int,
    untracked_usd: Decimal = Decimal(0),
) -> str | None:
    """Return the RWA-book alert, or None when the four-week floor covers 20%.

    Args:
        floor_usd: Junior still slashable at the horizon, in dollars.
        rwa_book: Sum of funded RWA escrow books.
        secondary_usd: Maturity farms that are not RWA escrows.
        when: Unix time the horizon falls on.
        untracked_usd: Unwinding iUSD in positions opened before the index, left out of the floor.

    Returns:
        Alert text when the floor is under 20% of the RWA book. None when the book is empty or the line holds.
    """
    if rwa_book <= 0:
        return None
    rwa_ratio = floor_usd / rwa_book
    if rwa_ratio >= RWA_COVERAGE_MIN:
        return None
    date = datetime.fromtimestamp(when, UTC).strftime("%d/%m/%Y")
    header = (
        f"If every locked holder started unwinding now, {usd(floor_usd)} of junior would still be slashable on {date}."
    )
    if untracked_usd > 0:
        header += (
            f"\nUnwinding iUSD in positions opened before the Envio index, left out of the floor: {usd(untracked_usd)}"
        )
    return (
        "*Infinifi Junior Floor*\n\n"
        f"{header}\n"
        f"- {rwa_ratio:.1%} of the RWA book, below {RWA_COVERAGE_MIN:.0%}\n"
        f"RWA book: {usd(rwa_book)}\n"
        f"Other maturity farms, excluded from the book: {usd(secondary_usd)}"
    )


def _latch_breach(cache_key: str, message: str | None, *, recovered: bool) -> None:
    """Send an info alert the first time ``message`` is set.

    The latch stays shut through the band between 20% and 21%. ``recovered`` clears it.
    A stale cache also re-arms the alert. The floor does not emergency-dispatch.

    Args:
        cache_key: Dedupe key for the floor.
        message: Alert text while the floor is under 20% of the RWA book, otherwise None.
        recovered: True when the floor is at or above 21%, or the RWA book is empty.
    """
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, cache_key, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if message is not None and last == 0:
        require_delivery(Alert(AlertSeverity.LOW, message, PROTOCOL, dispatch=False))
    if message is not None:
        value = 1
    elif recovered:
        value = 0
    else:
        value = 1 if last else 0
    write_last_value_with_timestamp_to_file(cache_filename, cache_key, value)


def check_floor(
    floor_usd: Decimal,
    books: list[EscrowBook],
    secondary_usd: Decimal,
    when: int,
    untracked_usd: Decimal = Decimal(0),
) -> None:
    """Alert once while the 4-week floor is under 20% of the RWA book.

    A breach stays latched until the floor reaches 21%, so a reading that crosses
    20% and comes back does not alert again.

    Args:
        floor_usd: Junior still slashable at the horizon.
        books: Funded RWA escrows.
        secondary_usd: Maturity assets excluded from the book.
        when: Unix time the horizon falls on.
        untracked_usd: Unwinding iUSD in positions opened before the index.
    """
    rwa_book = sum((book.book_usd for book in books), start=Decimal(0))
    recovered = rwa_book <= 0 or floor_usd / rwa_book >= RWA_COVERAGE_CLEAR
    _latch_breach(
        _FLOOR_RWA_KEY,
        _floor_message(floor_usd, rwa_book, secondary_usd, when, untracked_usd),
        recovered=recovered,
    )


def check_flights(opened: list[tuple[str, Start]], starts: list[Start], junior_wei: int, now: int) -> None:
    """Alert on a large new unwind and on a wave of unwinds over seven days.

    The wave alert repeats every 24 hours while the wave lasts.

    Args:
        opened: Starts seen in this scan. Historical starts from the backfill
            are included once, the first time the cursor passes them.
        starts: All starts still inside the stored window, including ``opened``.
        junior_wei: Locked plus unwinding receipt tokens at this block.
        now: Unix time of the block.
    """
    cutoff = now - WAVE_SECONDS
    for user, start in opened:
        if start.timestamp < cutoff:
            continue
        message = single_unwind_message(start, user)
        if message is not None:
            key = f"{PROTOCOL}_unwind_alert_{user.lower()}_{start.timestamp}"
            if not get_fresh_last_value_for_key_from_file(cache_filename, key, WAVE_SECONDS):
                require_delivery(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False))
                write_last_value_with_timestamp_to_file(cache_filename, key, 1)

    waved = wave_amount(starts, now)
    breached = junior_wei > 0 and Decimal(waved) > Decimal(junior_wei) * WAVE_FRACTION
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, _WAVE_KEY, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if breached:
        alert = Alert(AlertSeverity.HIGH, wave_message(waved, junior_wei), PROTOCOL, dispatch=False)
        if last == 0:
            require_delivery(alert)
            mark_alert_sent(_WAVE_KEY)
        else:
            remind_if_due(_WAVE_KEY, alert)
    write_last_value_with_timestamp_to_file(cache_filename, _WAVE_KEY, 1 if breached else 0)


def sync_positions(client: Web3Client, state: JuniorState, block_number: int) -> list[tuple[str, Start]]:
    """Scan new unwinding events and advance the cursor.

    Args:
        client: Ethereum RPC client.
        state: Persisted positions. Mutated in place.
        block_number: Finalized block to scan through.

    Returns:
        Starts found in this scan.

    Raises:
        ValueError: The cached cursor is ahead of the finalized block.
    """
    if state.cursor > block_number:
        raise ValueError(
            f"Junior cursor {state.cursor} exceeds finalized block {block_number}; "
            "check whether the Ethereum RPC is behind."
        )
    # TODO: yearn-envio indexes UnwindingModule only from the index start, so positions
    # opened earlier are not tracked. Their receipt tokens are reported as untracked and
    # left out of the floor. Starting InfinifiUnwindingModule at the UnwindingModule
    # deployment block (22540451) in the yearn-envio config would track them.
    start_block = state.cursor + 1 if state.cursor else indexed_event_start_block()
    cutover = live_event_cutover_block()
    names = {"UnwindingStarted", "UnwindingCanceled", "Withdrawal"}
    rows = [row for row in indexed_positions(start_block, block_number) if row["eventName"] in names]
    # Starts from the live cutover on are alerted at inclusion by the subscriber.
    before = [row for row in rows if not cutover or int(row["blockNumber"]) < cutover]
    after = [row for row in rows if cutover and int(row["blockNumber"]) >= cutover]
    opened = apply_logs(state, [indexed_unwind_log(row) for row in before])
    apply_logs(state, [indexed_unwind_log(row) for row in after])
    state.cursor = block_number
    return opened


def main() -> None:
    """Read the junior floor and alert when four-week coverage or a flight breaches."""
    client = ChainManager.get_client(Chain.MAINNET)
    block = client.eth.get_block("finalized")
    block_number = int(block["number"])
    now = int(block["timestamp"])
    try:
        state = decode_state(get_last_value_for_key_from_file(cache_filename, _STATE_KEY))
        has_baseline = state.cursor > 0
        opened = sync_positions(client, state, block_number)
        state.starts = [start for start in state.starts if start.timestamp >= now - WAVE_SECONDS]
        buckets = read_buckets(client, block_number)
        balances = read_balances(client, state.positions, block_number)
        current = epoch_of(now)
        floor_wei = locked_floor(buckets, FLOOR_HORIZON_WEEKS) + unwinding_floor(
            state.positions, balances, current, FLOOR_HORIZON_WEEKS
        )
        locked_wei, unwinding_wei = read_junior_totals(client, block_number)
        junior_wei = locked_wei + unwinding_wei
        untracked_wei = max(0, unwinding_wei - sum(balances.values()))
        books, secondary = read_books(client, block_number)
        logger.info(
            "Junior floor %s, junior %s, %s open unwinds, %s unwinding untracked, RWA book %s",
            usd(token_amount(floor_wei, 18)),
            usd(token_amount(junior_wei, 18)),
            len(state.positions),
            usd(token_amount(untracked_wei, 18)),
            usd(sum((book.book_usd for book in books), start=Decimal(0))),
        )
        # Exit alerts go out before the floor. A skipped info alert must not block
        # a HIGH unwind. A failed send leaves the cursor in place, so the next run
        # scans the same events again.
        cutover = live_event_cutover_block()
        if has_baseline and (not cutover or block_number < cutover):
            check_flights(opened, state.starts, junior_wei, now)
        elif has_baseline and opened and cutover:
            before_cutover = int(client.eth.get_block(cutover - 1)["timestamp"])
            check_flights(
                opened, [start for start in state.starts if start.timestamp <= before_cutover], junior_wei, now
            )
        check_floor(
            token_amount(floor_wei, 18),
            books,
            secondary,
            epoch_start(current + FLOOR_HORIZON_WEEKS),
            token_amount(untracked_wei, 18),
        )
        write_last_value_with_timestamp_to_file(cache_filename, _STATE_KEY, encode_state(state))
        logger.info("Junior floor check completed at block %s", block_number)
    except EnvioQueryError as error:
        # Nothing was written, so the cursor still points at the last completed scan.
        logger.error("Junior floor skipped at block %s: %s", block_number, error)
        send_error_message(
            f"Infinifi junior floor skipped at block {block_number}, Envio read failed: {error}. "
            "The floor was not checked. The cursor is unchanged, so the next run rescans the same blocks.",
            PROTOCOL,
        )
    except Exception as error:
        logger.error("Junior floor failed: %s", error)
        send_error_message(f"Infinifi junior floor failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
