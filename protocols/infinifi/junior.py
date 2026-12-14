"""Projected junior floor, from lock buckets and open unwinding positions.

A loss is taken in full by every lock bucket and every unwinding position.
Unwinding does not release principal early: a position stays slashable until
``toEpoch``, which for someone who starts unwinding now is about one week
more than the bucket they locked into. The floor at a horizon is the junior
that would still be slashable then if every locked holder started unwinding
immediately.

Exposure is the RWA escrow farms, grouped into issuers by escrow address.
Pendle, outland, and other maturity farms stay out of that book. The old
name-matched "safe farm" list is not used.
"""

import json
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from eth_utils import to_checksum_address
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from protocols.infinifi.common import (
    FARM_REGISTRY,
    LOCKING_CONTROLLER,
    MATURITY_FARM_TYPE,
    UNWINDING_MODULE,
    USD_STABLE_SYMBOLS,
    address_link,
    event,
    indexed_event_start_block,
    live_event_cutover_block,
    token_amount,
    tx_link,
    usd,
    view,
)
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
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
logger = get_logger(f"{PROTOCOL}.junior")

EPOCH_SECONDS = 7 * 24 * 60 * 60
EPOCH_OFFSET = 3 * 24 * 60 * 60
FLOOR_HORIZON_WEEKS = 4
RWA_COVERAGE_MIN = Decimal("0.30")
ISSUER_COVERAGE_MIN = Decimal("0.50")
SINGLE_UNWIND_WEI = 500_000 * 10**18
WAVE_FRACTION = Decimal("0.10")
WAVE_SECONDS = 7 * 24 * 60 * 60

# Escrows that are one issuer. Every other funded escrow is its own issuer.
FASANARA_ESCROWS = frozenset(
    {
        to_checksum_address("0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E"),  # GDADF
        to_checksum_address("0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927"),  # mF-ONE
        to_checksum_address("0x868C82b7BAa3675f9Da1404510DB60c1f6A7741A"),  # Genesis
    }
)
NEW_SILVER_ESCROWS = frozenset(
    {
        to_checksum_address("0x1532f095F8daa79d22a2475FD50c7109add394bB"),
        to_checksum_address("0x6439eb9DADC7977BC1ADC027B10Fb1749AF869A5"),  # New Silver 2 Senior
    }
)
ISSUER_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    ("Fasanara", FASANARA_ESCROWS),
    ("New Silver", NEW_SILVER_ESCROWS),
)

_STATE_KEY = f"{PROTOCOL}_junior_state"
_FLOOR_RWA_KEY = f"{PROTOCOL}_junior_floor_rwa_breach"
_FLOOR_ISSUER_KEY = f"{PROTOCOL}_junior_floor_issuer_breach"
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


def issuer_books(books: list[EscrowBook]) -> list[tuple[str, Decimal]]:
    """Group escrow books into issuers, largest first.

    Args:
        books: Funded RWA escrow farms.

    Returns:
        ``(label, book)`` pairs. Fasanara's three escrows are one issuer, and
        both New Silver escrows are one issuer. Every other escrow is its own
        issuer, labeled by address.
    """
    grouped: dict[str, Decimal] = {}
    for book in books:
        label = book.escrow
        for name, group in ISSUER_GROUPS:
            if book.escrow in group:
                label = name
                break
        grouped[label] = grouped.get(label, Decimal(0)) + book.book_usd
    return sorted(grouped.items(), key=lambda item: item[1], reverse=True)


def _issuer_text(label: str) -> str:
    """Return a named issuer as text and an address issuer as an Etherscan link."""
    return label if not label.startswith("0x") else address_link(label)


def floor_message(
    floor_usd: Decimal,
    rwa_book: Decimal,
    issuers: list[tuple[str, Decimal]],
    secondary_usd: Decimal,
    when: int,
) -> str | None:
    """Describe a 4-week floor that fails a coverage line.

    Args:
        floor_usd: Junior still slashable at the horizon, in dollars.
        rwa_book: Sum of funded RWA escrow books.
        issuers: Issuer books, largest first.
        secondary_usd: Maturity farms that are not RWA escrows.
        when: Unix time the horizon falls on.

    Returns:
        Alert text when the floor is under 30% of the RWA book or under 50% of
        the largest issuer. None when the book is empty or both lines hold.
    """
    if rwa_book <= 0 or not issuers:
        return None
    largest_label, largest_book = issuers[0]
    rwa_ratio = floor_usd / rwa_book
    issuer_ratio = floor_usd / largest_book if largest_book > 0 else Decimal(0)
    failed = []
    if rwa_ratio < RWA_COVERAGE_MIN:
        failed.append(f"{rwa_ratio:.1%} of the RWA book, below {RWA_COVERAGE_MIN:.0%}")
    if largest_book > 0 and issuer_ratio < ISSUER_COVERAGE_MIN:
        failed.append(f"{issuer_ratio:.1%} of {largest_label}, below {ISSUER_COVERAGE_MIN:.0%}")
    if not failed:
        return None
    date = datetime.fromtimestamp(when, UTC).strftime("%d/%m/%Y")
    largest = _issuer_text(largest_label)
    lines = "\n".join(f"- {_issuer_text(label)}: {usd(book)}" for label, book in issuers)
    return (
        "🚨 *Infinifi Junior Floor*\n\n"
        f"If every locked holder started unwinding now, {usd(floor_usd)} of junior would still "
        f"be slashable on {date}.\n" + "\n".join(f"- {line}" for line in failed) + f"\nRWA book: {usd(rwa_book)}\n"
        f"Largest issuer: {largest} at {usd(largest_book)}\n"
        f"Other maturity farms, excluded from the book: {usd(secondary_usd)}\n\n"
        f"Issuers:\n{lines}\n\n"
        "Losses hit locked and unwinding iUSD in full. This floor does not emergency-dispatch."
    )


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


def indexed_positions(from_block: int, to_block: int, since: int | None = None) -> list[dict]:
    """Read unwinding history from Envio once it has indexed the requested block."""
    post = http_poster(os.environ["ENVIO_GRAPHQL_URL"])
    head = fetch_chain_heads(post).get(1)
    if head is None or head.latest_processed_block < to_block:
        raise EnvioQueryError(f"InfiniFi unwinding history has not reached block {to_block}")
    rows, _ = fetch_range(post, _UNWIND_STREAM, 1, {UNWINDING_MODULE}, from_block - 1, to_block, 500, 60, since)
    return rows


def indexed_unwind_log(row: dict) -> dict:
    """Map the indexed lifecycle fields to the existing position reducer."""
    name = row["eventName"]
    args = {"timestamp": int(row["blockTimestamp"]), "user": row["account"]}
    if name == "UnwindingStarted":
        args.update(receiptTokens=int(row["amount"]), unwindingEpochs=int(row["epoch"]))
    else:
        args["startUnwindingTimestamp"] = int(row["positionTimestamp"])
    return {"event": name, "args": args}


def read_junior_total(client: Web3Client, block_number: int) -> int:
    """Return all locked and unwinding iUSD at a single block."""
    locking = client.get_contract(LOCKING_CONTROLLER, _LOCK_ABI).functions
    unwinding = client.get_contract(UNWINDING_MODULE, _UNWIND_ABI).functions
    return int(locking.globalReceiptToken().call(block_identifier=block_number)) + int(
        unwinding.totalReceiptTokens().call(block_identifier=block_number)
    )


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
    history = indexed_positions(index_start, block, cutoff)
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


def _batch_call(client: Web3Client, functions: list, block_number: int) -> list:
    """Read contract calls at one block in a single JSON-RPC batch."""
    if not functions:
        return []
    with client.batch_requests() as batch:
        for fn in functions:
            batch.add(fn.call(block_identifier=block_number))
        return list(client.execute_batch(batch))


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
    rows = _batch_call(client, [locking.functions.buckets(week) for week in weeks], block_number)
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
    raw = _batch_call(
        client,
        [module.functions.balanceOf(position.user, position.start) for _key, position in items],
        block_number,
    )
    return {key: int(value) for (key, _position), value in zip(items, raw, strict=True)}


def _escrow_addresses(client: Web3Client, contracts: list, block_number: int) -> list[str | None]:
    """Return each farm's escrow, or None when ``escrow()`` reverts."""
    try:
        raw = _batch_call(client, [contract.functions.escrow() for contract in contracts], block_number)
        return [to_checksum_address(value) for value in raw]
    except Exception as batch_error:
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


def read_books(client: Web3Client, block_number: int) -> tuple[list[EscrowBook], Decimal]:
    """Split maturity farms into funded RWA escrows and everything else.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.

    Returns:
        Funded escrow farms, and the booked assets of maturity farms that have
        no escrow. A farm whose ``escrow()`` reverts is in the second group.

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
    for farm, farm_contract, escrow in zip(farms, contracts, escrows, strict=True):
        try:
            book = _asset_usd(client, farm_contract, block_number)
        except Exception as error:
            if escrow is None:
                logger.warning("Skipping maturity farm %s: %s", farm, error)
                continue
            raise
        if escrow is None:
            secondary += book
        elif book > 0:
            books.append(EscrowBook(to_checksum_address(farm), escrow, book))
    return books, secondary


def _line_messages(
    floor_usd: Decimal,
    rwa_book: Decimal,
    issuers: list[tuple[str, Decimal]],
    secondary_usd: Decimal,
    when: int,
    untracked_usd: Decimal = Decimal(0),
) -> tuple[str | None, str | None]:
    """Return the RWA-book alert and the largest-issuer alert, each or neither.

    Args:
        floor_usd: Junior still slashable at the horizon, in dollars.
        rwa_book: Sum of funded RWA escrow books.
        issuers: Issuer books, largest first.
        secondary_usd: Maturity farms that are not RWA escrows.
        when: Unix time the horizon falls on.
        untracked_usd: Unwinding iUSD in positions opened before the index, left out of the floor.

    Returns:
        The book-line message and the issuer-line message. A line that holds is None.
    """
    if rwa_book <= 0 or not issuers:
        return None, None
    largest_label, largest_book = issuers[0]
    rwa_ratio = floor_usd / rwa_book
    issuer_ratio = floor_usd / largest_book if largest_book > 0 else Decimal(0)
    date = datetime.fromtimestamp(when, UTC).strftime("%d/%m/%Y")
    header = (
        f"If every locked holder started unwinding now, {usd(floor_usd)} of junior would still be slashable on {date}."
    )
    if untracked_usd > 0:
        header += (
            f"\nUnwinding iUSD in positions opened before the Envio index, left out of the floor: {usd(untracked_usd)}"
        )
    rwa_message = None
    if rwa_ratio < RWA_COVERAGE_MIN:
        rwa_message = (
            "🚨 *Infinifi Junior Floor*\n\n"
            f"{header}\n"
            f"- {rwa_ratio:.1%} of the RWA book, below {RWA_COVERAGE_MIN:.0%}\n"
            f"RWA book: {usd(rwa_book)}\n"
            f"Other maturity farms, excluded from the book: {usd(secondary_usd)}"
        )
    issuer_message = None
    if largest_book > 0 and issuer_ratio < ISSUER_COVERAGE_MIN:
        issuer_message = (
            "🚨 *Infinifi Junior Issuer Floor*\n\n"
            f"{header}\n"
            f"- {issuer_ratio:.1%} of {_issuer_text(largest_label)}, below {ISSUER_COVERAGE_MIN:.0%}\n"
            f"Largest issuer: {_issuer_text(largest_label)} at {usd(largest_book)}"
        )
    return rwa_message, issuer_message


def _latch_breach(cache_key: str, message: str | None) -> None:
    """Alert the first time ``message`` is set, and clear the latch when it is not.

    Each coverage line has its own key, so a book breach that is already open
    does not hide a later issuer breach.

    Args:
        cache_key: Dedupe key for this line.
        message: Alert text while the line is breached, otherwise None.
    """
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, cache_key, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if message is not None and last == 0:
        require_delivery(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False))
    write_last_value_with_timestamp_to_file(cache_filename, cache_key, 1 if message is not None else 0)


def check_floor(
    floor_usd: Decimal,
    books: list[EscrowBook],
    secondary_usd: Decimal,
    when: int,
    untracked_usd: Decimal = Decimal(0),
) -> None:
    """Alert once per coverage line while the 4-week floor is under that line.

    The RWA-book line and the largest-issuer line keep separate latches. A book
    breach that is already open still lets a newly breached issuer line alert.

    Args:
        floor_usd: Junior still slashable at the horizon.
        books: Funded RWA escrows.
        secondary_usd: Maturity assets excluded from the book.
        when: Unix time the horizon falls on.
        untracked_usd: Unwinding iUSD in positions opened before the index.
    """
    rwa_book = sum((book.book_usd for book in books), start=Decimal(0))
    issuers = issuer_books(books)
    rwa_message, issuer_message = _line_messages(floor_usd, rwa_book, issuers, secondary_usd, when, untracked_usd)
    _latch_breach(_FLOOR_RWA_KEY, rwa_message)
    _latch_breach(_FLOOR_ISSUER_KEY, issuer_message)


def require_delivery(alert: Alert) -> None:
    """Leave the cursor or latch available for retry when delivery is skipped."""
    if not send_alert(alert):
        raise RuntimeError("Telegram skipped the InfiniFi junior alert")


def check_flights(opened: list[tuple[str, Start]], starts: list[Start], junior_wei: int, now: int) -> None:
    """Alert on a large new unwind and on a wave of unwinds over seven days.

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
    if breached and last == 0:
        require_delivery(Alert(AlertSeverity.HIGH, wave_message(waved, junior_wei), PROTOCOL, dispatch=False))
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
        junior_wei = read_junior_total(client, block_number)
        unwinding = client.get_contract(UNWINDING_MODULE, _UNWIND_ABI).functions.totalReceiptTokens()
        untracked_wei = max(0, int(unwinding.call(block_identifier=block_number)) - sum(balances.values()))
        books, secondary = read_books(client, block_number)
        logger.info(
            "Junior floor %s, junior %s, %s open unwinds, %s unwinding untracked, RWA book %s",
            usd(token_amount(floor_wei, 18)),
            usd(token_amount(junior_wei, 18)),
            len(state.positions),
            usd(token_amount(untracked_wei, 18)),
            usd(sum((book.book_usd for book in books), start=Decimal(0))),
        )
        # Alerts go out before the cursor moves. A crash during send leaves the
        # cursor in place, so the next run scans the same events again.
        check_floor(
            token_amount(floor_wei, 18),
            books,
            secondary,
            epoch_start(current + FLOOR_HORIZON_WEEKS),
            token_amount(untracked_wei, 18),
        )
        cutover = live_event_cutover_block()
        if has_baseline and (not cutover or block_number < cutover):
            check_flights(opened, state.starts, junior_wei, now)
        elif has_baseline and opened and cutover:
            before_cutover = int(client.eth.get_block(cutover - 1)["timestamp"])
            check_flights(
                opened, [start for start in state.starts if start.timestamp <= before_cutover], junior_wei, now
            )
        write_last_value_with_timestamp_to_file(cache_filename, _STATE_KEY, encode_state(state))
    except Exception as error:
        logger.error("Junior floor failed: %s", error)
        send_error_message(f"Infinifi junior floor failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
