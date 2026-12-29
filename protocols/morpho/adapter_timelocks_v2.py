"""On-chain checks of ``MorphoMarketV1AdapterV2``'s own timelock.

The adapter's ``burnShares(marketId)`` is the V2 equivalent of a V1
``submitMarketRemoval``: once executed it zeroes the adapter's supply shares in
that market, so ``realAssets`` drops and the vault takes the loss. It is
timelocked on the adapter itself, which the Morpho API does not expose.

Only batched ``eth_call`` reads are used (never ``eth_getLogs``):

* **Pending burns** — ``executableAt(abi.encodeCall(burnShares, (id)))`` for every
  held market. The adapter drops a market from ``marketIds`` as soon as the vault's
  allocation to it is zero, while a burn queued for it stays pending and applies
  again when the allocator supplies there. So a burn seen pending is read on every
  later run, whether or not its market is still listed, until ``executableAt`` is
  back to zero. Only then is it reported as resolved.
* ``timelock(burnShares)`` — a shortened reaction window, after the fact.

The adapter keeps no record of an executed burn, so how one ended is told from what
is left: a burn that ends before ``executableAt`` was revoked, since it could not
run yet. After that, shares still held mean it was revoked (an executed burn zeroes
them), unless the allocator supplied again since; no shares mean it was executed,
unless the position was withdrawn before a revocation. The alert says which case
is certain. Telling the others apart needs the adapter's events.

TODO: a burn submitted with non-canonical calldata (canonical + trailing bytes)
is not detected. ``executableAt`` is keyed by the exact calldata and Solidity
ignores trailing bytes, so such a burn executes under a key we can't derive.
Finding it needs the adapter's ``Submit`` events, which the Morpho API does not
expose (no adapter-level timelock data at all); add it once an indexer provides them.
Neither is a burn queued for a market the adapter does not list and that was never
seen pending: it is found once the vault allocates there, which is when it puts
assets at risk.

Amounts use the adapter's stored shares and Morpho Blue's stored market totals,
never ``expectedSupplyAssets``: that goes through the market's IRM, which may
revert, and burning shares of such a market is explicitly supported.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, List

from web3 import Web3

from protocols.morpho._alerts import VaultDiff, due_loss_notice
from protocols.morpho._market_data import fetch_market_metadata
from protocols.morpho._shared import (
    MORPHO_BLUE_ABI_PATH,
    format_amount_at_risk,
    format_countdown,
    format_timelock,
    format_ts,
    get_market_url,
    to_assets_down,
)
from protocols.morpho.v2_decoders import selector_of
from utils.abi import load_abi
from utils.alert import AlertSeverity
from utils.cache import get_last_value_for_key_from_file, morpho_filename, morpho_key, write_last_value_to_file
from utils.chains import Chain
from utils.formatting import address_link
from utils.logger import get_logger
from utils.web3_wrapper import ChainManager

logger = get_logger("morpho.adapter_timelocks_v2")

ABI_MARKET_V1_ADAPTER_V2 = load_abi("protocols/morpho/abi/morpho_market_v1_adapter_v2.json")
ABI_MORPHO_BLUE = load_abi(MORPHO_BLUE_ABI_PATH)
BURN_SHARES_SELECTOR = selector_of("burnShares(bytes32)")

# Cache value-type tags used with utils.cache.morpho_key.
BURN_TIMELOCK_TYPE = "v2_adapter_burn_timelock"
PENDING_BURN_TYPE = "v2_adapter_pending_burn"
PENDING_BURN_LOSS_TYPE = "v2_adapter_pending_burn_loss"
PENDING_BURN_REMINDER_TYPE = "v2_adapter_pending_burn_reminder"
PENDING_BURN_INDEX_TYPE = "v2_adapter_pending_burn_index"


@dataclass(frozen=True)
class PendingBurn:
    """A submitted, not yet executed canonical ``burnShares`` for one market."""

    market_id: str  # 0x-prefixed hex
    executable_at: int
    shares: int  # the adapter's stored supply shares in the market
    assets: int  # those shares valued at Morpho Blue's stored market totals


@dataclass(frozen=True)
class AdapterTimelockState:
    """On-chain timelock state of one ``MorphoMarketV1AdapterV2``."""

    adapter: str  # checksummed
    burn_timelock: int
    pending_burns: List[PendingBurn] = field(default_factory=list)
    # Burns seen pending on an earlier run whose ``executableAt`` was read as zero on
    # this one: market id (0x-prefixed hex) -> the adapter's stored supply shares now.
    # A burn that is in neither ``pending_burns`` nor here was not read, so nothing is
    # known about it.
    settled_burns: dict[str, int] = field(default_factory=dict)


def burn_shares_calldata(market_id: bytes) -> bytes:
    """Canonical calldata of ``burnShares(marketId)``, the key of the adapter's ``executableAt`` mapping."""
    return BURN_SHARES_SELECTOR + market_id


def _execute(client: Any, functions: List[Any], block_number: int) -> List[Any]:
    """Call contract functions as one JSON-RPC batch and check every call answered.

    ``functions`` are bound but not yet called (``contract.functions.x(args)``):
    ``.call()`` must run inside the batch context, or it executes eagerly.
    """
    if not functions:
        return []
    with client.batch_requests() as batch:
        for function in functions:
            batch.add(function.call(block_identifier=block_number))
        responses = client.execute_batch(batch)
    if len(responses) != len(functions):
        raise ValueError(f"Expected {len(functions)} batch responses, got {len(responses)}")
    return list(responses)


# ----------------------------------------------------------------------------
# Cache helpers
# ----------------------------------------------------------------------------


def _read_str(key: str) -> str:
    raw = get_last_value_for_key_from_file(morpho_filename, key)
    return str(raw) if raw else ""


def _read_int(key: str) -> int:
    try:
        return int(get_last_value_for_key_from_file(morpho_filename, key))
    except TypeError, ValueError:
        return 0


def _write(key: str, value: Any) -> None:
    write_last_value_to_file(morpho_filename, key, value)


def _key(adapter: str, item: str, value_type: str) -> str:
    return str(morpho_key(adapter.lower(), item, value_type))


# ----------------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------------


def load_adapter_state(
    client: Any, adapter_address: str, block_number: int, tracked: Iterable[bytes] = ()
) -> AdapterTimelockState:
    """Read the burn timelock and canonical pending burns of one adapter.

    Args:
        client: Web3 client of the adapter's chain.
        adapter_address: The adapter.
        block_number: Block every read is made at.
        tracked: Market ids of the burns seen pending on an earlier run. They are read
            even when the adapter no longer lists their market: see the module docstring.

    Returns:
        The adapter's state. Each tracked burn is either in ``pending_burns`` or in
        ``settled_burns``.
    """
    adapter = client.eth.contract(address=Web3.to_checksum_address(adapter_address), abi=ABI_MARKET_V1_ADAPTER_V2)
    fns = adapter.functions
    length, burn_timelock = _execute(client, [fns.marketIdsLength(), fns.timelock(BURN_SHARES_SELECTOR)], block_number)
    listed: List[bytes] = _execute(client, [fns.marketIds(i) for i in range(length)], block_number)
    followed = dict.fromkeys(bytes(market) for market in tracked)
    # Listed markets first, then the tracked burns whose market the adapter no longer lists.
    markets = list(dict.fromkeys([bytes(market) for market in listed] + [*followed]))
    executable_at = _execute(client, [fns.executableAt(burn_shares_calldata(m)) for m in markets], block_number)
    burned = [(m, at) for m, at in zip(markets, executable_at, strict=True) if at > 0]
    ended = [m for m, at in zip(markets, executable_at, strict=True) if at == 0 and m in followed]
    # The shares of a burn that just ended say how it ended.
    left = _execute(client, [fns.supplyShares(m) for m in ended], block_number)
    settled: dict[str, int] = {str(Web3.to_hex(m)): int(shares) for m, shares in zip(ended, left, strict=True)}
    if not burned:
        return AdapterTimelockState(adapter=adapter.address, burn_timelock=burn_timelock, settled_burns=settled)

    # Valuation only for the (rare) markets with a pending burn.
    blue = client.eth.contract(address=_execute(client, [fns.morpho()], block_number)[0], abi=ABI_MORPHO_BLUE)
    values = _execute(
        client, [f for m, _ in burned for f in (fns.supplyShares(m), blue.functions.market(m))], block_number
    )
    pending = []
    for index, (market_id, at) in enumerate(burned):
        shares, market = values[index * 2], values[index * 2 + 1]
        pending.append(PendingBurn(Web3.to_hex(market_id), at, shares, to_assets_down(shares, market[0], market[1])))
    return AdapterTimelockState(
        adapter=adapter.address, burn_timelock=burn_timelock, pending_burns=pending, settled_burns=settled
    )


def parse_market_id(market_id: str) -> bytes | None:
    """Return a cached market id as its 32 bytes, or None when it is not one."""
    if not market_id.startswith("0x"):
        return None
    try:
        market = bytes.fromhex(market_id[2:])
    except ValueError:
        return None
    return market if len(market) == 32 else None


def _tracked_items(adapter: str) -> List[str]:
    """Return the cached index of an adapter's pending burns, sorted."""
    index = _read_str(_key(adapter, "pending_burns", PENDING_BURN_INDEX_TYPE))
    return sorted({item for item in index.split(",") if item})


def tracked_burns(adapter: str) -> List[bytes]:
    """Return the markets of an adapter's burns that an earlier run saw pending and has not seen end.

    They come from the cached index that ``_diff_pending_burns`` writes. An entry that
    is not a market id is skipped with a warning; ``_diff_pending_burns`` then drops it.
    """
    markets: List[bytes] = []
    for item in _tracked_items(adapter):
        market = parse_market_id(item)
        if market is None:
            logger.warning("Ignoring unreadable pending burn %r cached for adapter %s", item, adapter)
            continue
        markets.append(market)
    return markets


def load_adapter_states(chain: Chain, adapters: List[str]) -> List[AdapterTimelockState]:
    """Load the timelock state of every ``MorphoMarketV1AdapterV2`` of one vault."""
    if not adapters:
        return []
    client = ChainManager.get_client(chain)
    block_number = int(client.eth.block_number)
    return [load_adapter_state(client, adapter, block_number, tracked_burns(adapter)) for adapter in adapters]


# ----------------------------------------------------------------------------
# Diff and alerting
# ----------------------------------------------------------------------------


def _market_label(market_id: str, chain: Chain) -> tuple[str, int | None, str | None]:
    """Return ``(markdown market link, loan decimals, loan symbol)``."""
    metadata = fetch_market_metadata(market_id, chain)
    if metadata:
        return (
            f"[{metadata['name']}]({get_market_url(market_id, chain)})",
            metadata["loan_decimals"],
            metadata["loan_symbol"],
        )
    return f"[{market_id}]({get_market_url(market_id, chain)})", None, None


def _burn_body(
    chain: Chain,
    adapter: str,
    burn: PendingBurn,
    total_assets: int | None,
    *,
    reminder: bool,
) -> str:
    market, decimals, symbol = _market_label(burn.market_id, chain)
    title = "⏳ Reminder: adapter share burn is close" if reminder else "🔴 Adapter share burn submitted"
    return (
        f"{title}: `burnShares` on market {market}\n"
        f"🧩 Adapter: {address_link(adapter, chain)}\n"
        f"💸 At risk: {format_amount_at_risk(burn.assets, decimals, symbol, total_assets)}\n"
        f"⏰ Executable at: {format_ts(burn.executable_at)} {format_countdown(burn.executable_at)}\n"
        "Burning the shares writes off the adapter's supply in this market. "
        "If unintended, the curator or a sentinel can call `revoke(data)` on the adapter."
    )


def _diff_burn_timelock(chain: Chain, state: AdapterTimelockState, diff: VaultDiff) -> None:
    """Alert MEDIUM when ``timelock(burnShares)`` drops; the first run seeds the cache silently."""
    cache_key = _key(state.adapter, "burn_timelock", BURN_TIMELOCK_TYPE)
    last = _read_str(cache_key)
    if last and state.burn_timelock < int(last):
        diff.alert(
            AlertSeverity.MEDIUM,
            f"🚨 Adapter {address_link(state.adapter, chain)} `burnShares` timelock decreased: "
            f"{format_timelock(int(last))} → {format_timelock(state.burn_timelock)}",
        )
    if last != str(state.burn_timelock):
        diff.defer(_write, cache_key, state.burn_timelock)


def _check_burn_loss(chain: Chain, total_assets: int | None, adapter: str, burn: PendingBurn, diff: VaultDiff) -> None:
    """Alert once on a pending burn of held shares, then once more near ``executableAt``."""
    loss_key = _key(adapter, burn.market_id, PENDING_BURN_LOSS_TYPE)
    reminder_key = _key(adapter, burn.market_id, PENDING_BURN_REMINDER_TYPE)
    notice = due_loss_notice(burn.executable_at, _read_int(loss_key), _read_int(reminder_key))
    if notice is None:
        return
    diff.loss(_burn_body(chain, adapter, burn, total_assets, reminder=notice.reminder))
    diff.defer(_write, loss_key, burn.executable_at)
    if notice.in_window:
        diff.defer(_write, reminder_key, burn.executable_at)


def _diff_pending_burns(chain: Chain, total_assets: int | None, state: AdapterTimelockState, diff: VaultDiff) -> None:
    """Alert on new pending burns (HIGH if the adapter holds shares), remind near the deadline, note resolutions.

    The loss alert is tracked on its own key, so a burn first seen with no shares
    (LOW) escalates as soon as the adapter holds shares in that market.

    A burn seen pending before is reported as resolved only when this run read its
    ``executableAt`` as zero (``state.settled_burns``). One that was not read stays
    tracked and silent: the adapter no longer listing its market says nothing about
    the burn.
    """
    now = int(datetime.now().timestamp())
    current: set[str] = set()
    for burn in state.pending_burns:
        current.add(burn.market_id)
        cache_key = _key(state.adapter, burn.market_id, PENDING_BURN_TYPE)
        seen = _read_int(cache_key) == burn.executable_at
        if burn.shares > 0:
            _check_burn_loss(chain, total_assets, state.adapter, burn, diff)
        elif not seen:
            diff.alert(
                AlertSeverity.LOW,
                f"🔥 Adapter {address_link(state.adapter, chain)} submitted `burnShares` on market "
                f"[{burn.market_id}]({get_market_url(burn.market_id, chain)}) with no shares in it; "
                f"executable at {format_ts(burn.executable_at)} {format_countdown(burn.executable_at)}",
            )
        if not seen:
            diff.defer(_write, cache_key, burn.executable_at)

    unverified: set[str] = set()
    for market_id in sorted(set(_tracked_items(state.adapter)) - current):
        if parse_market_id(market_id) is None:
            continue  # not a market id: ``tracked_burns`` warned about it, and it leaves the index here
        if market_id not in state.settled_burns:
            unverified.add(market_id)
            continue
        executable_at = _read_int(_key(state.adapter, market_id, PENDING_BURN_TYPE))
        diff.alert(
            AlertSeverity.LOW,
            f"{_resolution(executable_at, now, state.settled_burns[market_id])}: pending `burnShares` on market "
            f"[{market_id}]({get_market_url(market_id, chain)}) of adapter {address_link(state.adapter, chain)}.",
        )
        # Clear the cursors so a later re-submit with the same executableAt still alerts.
        for value_type in (PENDING_BURN_TYPE, PENDING_BURN_LOSS_TYPE, PENDING_BURN_REMINDER_TYPE):
            diff.defer(_write, _key(state.adapter, market_id, value_type), 0)
    if unverified:
        logger.warning(
            "Adapter %s: %d pending burn(s) were not read and stay tracked: %s",
            state.adapter,
            len(unverified),
            ", ".join(sorted(unverified)),
        )
    index_key = _key(state.adapter, "pending_burns", PENDING_BURN_INDEX_TYPE)
    diff.defer(_write, index_key, ",".join(sorted(current | unverified)))


def _resolution(executable_at: int, now: int, shares: int) -> str:
    """Say how a burn that is no longer pending ended: see the module docstring.

    Args:
        executable_at: When the burn could first run, from the cache; 0 when unknown.
        now: Current time, as a Unix timestamp.
        shares: The adapter's stored supply shares in the market after the burn ended.
    """
    if now < executable_at:
        return "🛑 Revoked before it could run"
    if shares > 0:
        return "🛑 Revoked, or executed and supplied again since (the adapter holds shares in the market)"
    return "✅ Executed, or revoked after the position was withdrawn (the adapter holds no shares in the market)"


def diff_adapter(chain: Chain, total_assets: int | None, state: AdapterTimelockState, diff: VaultDiff) -> None:
    """Diff one adapter's on-chain timelock state against the cache into the vault's ``diff``."""
    _diff_burn_timelock(chain, state, diff)
    _diff_pending_burns(chain, total_assets, state, diff)
