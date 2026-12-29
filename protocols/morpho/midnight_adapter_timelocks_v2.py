"""On-chain checks of a Vault V2 ``MidnightAdapter``'s own timelock.

The adapter holds fixed-rate credit in Midnight markets. These functions are
timelocked on the adapter itself, which the Morpho API does not expose:

* ``forceRemove(marketId)`` drops a market from the adapter's valuation for good,
  without moving its credit: the vault writes the credit off, and buys, sales,
  withdrawals and redemptions of that market revert afterwards.
* ``setForceSellable(marketId)`` lets the allocator sell the market's credit at a
  loss at once, down to ``minNetForceSellPrice``, which is zero until the curator
  sets it. Anyone can execute the queued call once its timelock expires.
* ``increaseMaxTtm(uint256)`` and ``increaseMaxMarkets(uint256)`` loosen what the
  adapter may buy.
* ``decreaseMinNetBuyRate(uint256)``, ``increaseMaxNetSellRate(uint256)`` and
  ``increaseShortfallAllowance(uint256)`` loosen the guardrails on the allocator's
  trades: buying at a lower rate, selling at a higher one, and selling below the
  credit's amortized value, which costs the vault future interest.

``setSkimRecipient`` is timelocked too and is not watched: it moves only tokens sent
to the adapter as rewards.

Only batched ``eth_call`` reads are used (never ``eth_getLogs``), as for
``adapter_timelocks_v2``:

* **Pending market calls**: ``executableAt(calldata)`` of ``forceRemove`` and
  ``setForceSellable`` for every market the adapter holds. Their calldata is the
  selector and a market id, so it can be listed. The adapter drops a market from
  ``marketIds`` as soon as its credit reaches zero, while a call queued for it
  stays pending and matters again when credit returns. So a call seen pending is
  read on every later run, whether or not its market is still listed, until
  ``executableAt`` is back to zero. Only then is it reported as executed or revoked,
  told apart by the market's ``forceRemoved`` or ``forceSellable`` flag.
* **Timelocks**: ``timelock(selector)`` of these functions, to see a shortened
  reaction window after the fact.
* **Limits**: ``maxTtm``, ``maxMarkets``, ``minNetBuyRate``, ``maxNetSellRate`` and
  ``shortfallAllowance``, to see a loosened one after the fact. A pending change
  cannot be seen: its argument is a free number, so its calldata cannot be listed.
  That needs the adapter's ``Submit`` events from an indexer. Sales with a shortfall
  use up ``shortfallAllowance``, so an increase used up between two runs is not seen.

TODO: a call submitted with non-canonical calldata (canonical + trailing bytes) is
not detected, for the reason given in ``adapter_timelocks_v2``. Neither is a call
queued for a market the adapter has no credit in and that was never seen pending:
it is found once the adapter buys there, which is when it puts credit at risk.

Amounts are the adapter's stored net credit, in raw units of the vault's asset at
maturity. Midnight's loss factor is not applied to it, so after bad debt the stored
value is slightly above what the vault reports.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Iterable, List

from web3 import Web3

from protocols.morpho._alerts import VaultDiff, due_loss_notice
from protocols.morpho._shared import format_amount_at_risk, format_countdown, format_timelock, format_ts
from protocols.morpho.adapter_timelocks_v2 import _execute, _key, _read_int, _read_str, _write
from protocols.morpho.v2_decoders import selector_of
from utils.abi import load_abi
from utils.alert import AlertSeverity
from utils.chains import Chain
from utils.formatting import address_link
from utils.logger import get_logger
from utils.web3_wrapper import ChainManager

logger = get_logger("morpho.midnight_adapter_timelocks_v2")

ABI_MIDNIGHT_ADAPTER = load_abi("protocols/morpho/abi/midnight_adapter.json")

FORCE_REMOVE = "forceRemove"
SET_FORCE_SELLABLE = "setForceSellable"
INCREASE_MAX_TTM = "increaseMaxTtm"
INCREASE_MAX_MARKETS = "increaseMaxMarkets"
DECREASE_MIN_NET_BUY_RATE = "decreaseMinNetBuyRate"
INCREASE_MAX_NET_SELL_RATE = "increaseMaxNetSellRate"
INCREASE_SHORTFALL_ALLOWANCE = "increaseShortfallAllowance"
# Watched timelocked functions of the adapter, by name.
SELECTORS: dict[str, bytes] = {
    FORCE_REMOVE: selector_of("forceRemove(bytes32)"),
    SET_FORCE_SELLABLE: selector_of("setForceSellable(bytes32)"),
    INCREASE_MAX_TTM: selector_of("increaseMaxTtm(uint256)"),
    INCREASE_MAX_MARKETS: selector_of("increaseMaxMarkets(uint256)"),
    DECREASE_MIN_NET_BUY_RATE: selector_of("decreaseMinNetBuyRate(uint256)"),
    INCREASE_MAX_NET_SELL_RATE: selector_of("increaseMaxNetSellRate(uint256)"),
    INCREASE_SHORTFALL_ALLOWANCE: selector_of("increaseShortfallAllowance(uint256)"),
}
# The adapter's rates are WAD-scaled simple rates per second.
WAD = 10**18
SECONDS_PER_YEAR = 365 * 86_400
# Functions whose calldata is the selector and a market id.
MARKET_FUNCTIONS = (FORCE_REMOVE, SET_FORCE_SELLABLE)
# Field of ``marketData`` that each function sets when it executes.
EFFECT_FIELD = {SET_FORCE_SELLABLE: 4, FORCE_REMOVE: 5}
# What each pending market call does to the credit, for the alert.
CONSEQUENCES = {
    FORCE_REMOVE: (
        "Force-removing a market drops its credit from the adapter's valuation for good: the vault writes it "
        "off and can no longer sell or redeem it."
    ),
    SET_FORCE_SELLABLE: (
        "A force-sellable market's credit can be sold at a loss at once, down to `minNetForceSellPrice`, which "
        "is zero until the curator sets it. Anyone can execute the call once its timelock expires."
    ),
}

# Cache value-type tags used with utils.cache.morpho_key.
TIMELOCK_TYPE = "v2_midnight_adapter_timelock"
LIMIT_TYPE = "v2_midnight_adapter_limit"
PENDING_TYPE = "v2_midnight_adapter_pending"
PENDING_LOSS_TYPE = "v2_midnight_adapter_pending_loss"
PENDING_REMINDER_TYPE = "v2_midnight_adapter_pending_reminder"
PENDING_INDEX_TYPE = "v2_midnight_adapter_pending_index"


@dataclass(frozen=True)
class PendingMarketCall:
    """A submitted, not yet executed canonical ``forceRemove`` or ``setForceSellable`` for one market."""

    function: str  # FORCE_REMOVE or SET_FORCE_SELLABLE
    market_id: str  # 0x-prefixed hex
    executable_at: int
    net_credit: int  # the adapter's stored credit in the market, raw asset units at maturity
    maturity: int  # 0 while the adapter holds no credit in the market

    @property
    def item(self) -> str:
        """Return the cache item of this call: its function and market."""
        return call_item(self.function, self.market_id)


@dataclass(frozen=True)
class MidnightAdapterState:
    """On-chain timelock state of one ``MidnightAdapter``."""

    adapter: str  # checksummed
    timelocks: dict[str, int]  # seconds, by function name
    max_ttm: int  # seconds
    max_markets: int
    min_net_buy_rate: int  # WAD per second
    max_net_sell_rate: int  # WAD per second
    shortfall_allowance: int  # raw asset units that sales may still lose
    pending: List[PendingMarketCall] = field(default_factory=list)
    # Calls seen pending on an earlier run whose ``executableAt`` was read as zero on
    # this one, by cache item: whether the function's effect is in place on the market
    # (``forceRemoved`` or ``forceSellable``). A call that is in neither ``pending``
    # nor here was not read, so nothing is known about it.
    settled: dict[str, bool] = field(default_factory=dict)


def call_item(function: str, market_id: str) -> str:
    """Return the cache item of ``function`` on a market, given as 0x-prefixed hex."""
    return f"{function}:{market_id}"


def parse_item(item: str) -> tuple[str, bytes] | None:
    """Return the function and market id of a cache item, or None when it is not one."""
    function, _, market_id = item.partition(":")
    if function not in MARKET_FUNCTIONS or not market_id.startswith("0x"):
        return None
    try:
        market = bytes.fromhex(market_id[2:])
    except ValueError:
        return None
    return (function, market) if len(market) == 32 else None


def market_calldata(function: str, market_id: bytes) -> bytes:
    """Canonical calldata of ``function(marketId)``, the key of the adapter's ``executableAt`` mapping."""
    return SELECTORS[function] + market_id


# ----------------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------------


def load_adapter_state(
    client: Any, adapter_address: str, block_number: int, tracked: Iterable[tuple[str, bytes]] = ()
) -> MidnightAdapterState:
    """Read the timelocks, limits and canonical pending market calls of one adapter.

    Args:
        client: Web3 client of the adapter's chain.
        adapter_address: The adapter.
        block_number: Block every read is made at.
        tracked: Calls seen pending on an earlier run, as (function, market id). They
            are read even when the adapter no longer lists their market: see the
            module docstring.

    Returns:
        The adapter's state. Each tracked call is either in ``pending`` or in ``settled``.
    """
    adapter = client.eth.contract(address=Web3.to_checksum_address(adapter_address), abi=ABI_MIDNIGHT_ADAPTER)
    fns = adapter.functions
    names = list(SELECTORS)
    length, max_ttm, max_markets, min_net_buy_rate, max_net_sell_rate, shortfall_allowance, *timelocks = _execute(
        client,
        [
            fns.marketIdsLength(),
            fns.maxTtm(),
            fns.maxMarkets(),
            fns.minNetBuyRate(),
            fns.maxNetSellRate(),
            fns.shortfallAllowance(),
            *(fns.timelock(SELECTORS[name]) for name in names),
        ],
        block_number,
    )
    markets: List[bytes] = _execute(client, [fns.marketIds(i) for i in range(length)], block_number)
    followed = dict.fromkeys((function, bytes(market)) for function, market in tracked)
    # Held markets first, then the tracked calls whose market the adapter no longer lists.
    calls = list(
        dict.fromkeys([(function, bytes(market)) for market in markets for function in MARKET_FUNCTIONS] + [*followed])
    )
    executable_at = _execute(
        client, [fns.executableAt(market_calldata(function, market)) for function, market in calls], block_number
    )
    queued = [(function, market, at) for (function, market), at in zip(calls, executable_at, strict=True) if at > 0]
    ended = [call for call, at in zip(calls, executable_at, strict=True) if at == 0 and call in followed]
    # Market data is read only for the (rare) markets with a pending call, or with one that just ended.
    read = list(dict.fromkeys([market for _, market, _ in queued] + [market for _, market in ended]))
    # netCredit, netRate, maturity, index, forceSellable, forceRemoved, minNetForceSellPrice
    data = dict(zip(read, _execute(client, [fns.marketData(market) for market in read], block_number), strict=True))
    pending = [
        PendingMarketCall(function, Web3.to_hex(market), at, net_credit=data[market][0], maturity=data[market][2])
        for function, market, at in queued
    ]
    settled = {
        call_item(function, Web3.to_hex(market)): bool(data[market][EFFECT_FIELD[function]])
        for function, market in ended
    }
    return MidnightAdapterState(
        adapter=adapter.address,
        timelocks=dict(zip(names, timelocks, strict=True)),
        max_ttm=max_ttm,
        max_markets=max_markets,
        min_net_buy_rate=min_net_buy_rate,
        max_net_sell_rate=max_net_sell_rate,
        shortfall_allowance=shortfall_allowance,
        pending=pending,
        settled=settled,
    )


def tracked_calls(adapter: str) -> List[tuple[str, bytes]]:
    """Return the calls of an adapter that an earlier run saw pending and has not seen end.

    They come from the cached index that ``_diff_pending`` writes. An entry that is
    not a call is skipped with a warning; ``_diff_pending`` then drops it.
    """
    calls: List[tuple[str, bytes]] = []
    for item in _tracked_items(adapter):
        call = parse_item(item)
        if call is None:
            logger.warning("Ignoring unreadable pending call %r cached for Midnight adapter %s", item, adapter)
            continue
        calls.append(call)
    return calls


def _tracked_items(adapter: str) -> List[str]:
    """Return the cached index of an adapter's pending calls, sorted."""
    index = _read_str(_key(adapter, "pending", PENDING_INDEX_TYPE))
    return sorted({item for item in index.split(",") if item})


def load_adapter_states(chain: Chain, adapters: List[str]) -> List[MidnightAdapterState]:
    """Load the timelock state of every ``MidnightAdapter`` of one vault."""
    if not adapters:
        return []
    client = ChainManager.get_client(chain)
    block_number = int(client.eth.block_number)
    return [load_adapter_state(client, adapter, block_number, tracked_calls(adapter)) for adapter in adapters]


# ----------------------------------------------------------------------------
# Diff and alerting
# ----------------------------------------------------------------------------


def _market_label(call: PendingMarketCall) -> str:
    """Name a Midnight market by its id and maturity date; it has no page keyed by market id.

    The adapter stores a market's maturity only while it holds credit there.
    """
    if call.maturity <= 0:
        return f"`{call.market_id}`"
    matures = datetime.fromtimestamp(call.maturity, UTC).strftime("%Y-%m-%d")
    return f"`{call.market_id}` (matures {matures})"


def _call_body(
    chain: Chain,
    adapter: str,
    call: PendingMarketCall,
    total_assets: int | None,
    decimals: int | None,
    symbol: str | None,
    *,
    reminder: bool,
) -> str:
    title = "⏳ Reminder: Midnight adapter call is close" if reminder else "🔴 Midnight adapter call submitted"
    return (
        f"{title}: `{call.function}` on market {_market_label(call)}\n"
        f"🧩 Adapter: {address_link(adapter, chain)}\n"
        f"💸 At risk: {format_amount_at_risk(call.net_credit, decimals, symbol, total_assets)}\n"
        f"⏰ Executable at: {format_ts(call.executable_at)} {format_countdown(call.executable_at)}\n"
        f"{CONSEQUENCES[call.function]} "
        "If unintended, the curator or a sentinel can call `revoke(data)` on the adapter."
    )


def _diff_timelocks(chain: Chain, state: MidnightAdapterState, diff: VaultDiff) -> None:
    """Alert MEDIUM when a function's timelock drops; the first run seeds the cache silently."""
    for function, timelock in state.timelocks.items():
        cache_key = _key(state.adapter, function, TIMELOCK_TYPE)
        last = _read_str(cache_key)
        if last and timelock < int(last):
            diff.alert(
                AlertSeverity.MEDIUM,
                f"🚨 Midnight adapter {address_link(state.adapter, chain)} `{function}` timelock decreased: "
                f"{format_timelock(int(last))} → {format_timelock(timelock)}",
            )
        if last != str(timelock):
            diff.defer(_write, cache_key, timelock)


def _format_rate(rate: int) -> str:
    """Render a WAD-per-second simple rate as a yearly percentage."""
    return f"{rate * SECONDS_PER_YEAR / WAD:.2%} a year"


def _diff_limits(
    chain: Chain, decimals: int | None, symbol: str | None, state: MidnightAdapterState, diff: VaultDiff
) -> None:
    """Alert MEDIUM when a limit on the adapter's trades was loosened; the first run seeds the cache silently.

    Every limit is loosened by an increase but ``minNetBuyRate``, a floor. The change is
    seen only once executed: see the module docstring.
    """

    def amount(raw: int) -> str:
        return format_amount_at_risk(raw, decimals, symbol, None) if raw else "0"

    limits: tuple[tuple[str, int, Callable[[int], str], str], ...] = (
        ("maxTtm", state.max_ttm, format_timelock, "the longest time to maturity it may buy"),
        ("maxMarkets", state.max_markets, str, "the number of markets it may hold"),
        ("minNetBuyRate", state.min_net_buy_rate, _format_rate, "the lowest rate it may buy at"),
        ("maxNetSellRate", state.max_net_sell_rate, _format_rate, "the highest rate it may sell at"),
        ("shortfallAllowance", state.shortfall_allowance, amount, "what sales may lose against amortized value"),
    )
    for name, value, render, meaning in limits:
        cache_key = _key(state.adapter, name, LIMIT_TYPE)
        last = _read_str(cache_key)
        is_floor = name == "minNetBuyRate"
        if last and (value < int(last) if is_floor else value > int(last)):
            diff.alert(
                AlertSeverity.MEDIUM,
                f"{'📉' if is_floor else '📈'} Midnight adapter {address_link(state.adapter, chain)} `{name}` "
                f"{'decreased' if is_floor else 'increased'}, {meaning}: {render(int(last))} → {render(value)}",
            )
        if last != str(value):
            diff.defer(_write, cache_key, value)


def _check_loss(
    chain: Chain,
    total_assets: int | None,
    decimals: int | None,
    symbol: str | None,
    adapter: str,
    call: PendingMarketCall,
    diff: VaultDiff,
) -> None:
    """Alert once on a pending call for held credit, then once more near ``executableAt``."""
    loss_key = _key(adapter, call.item, PENDING_LOSS_TYPE)
    reminder_key = _key(adapter, call.item, PENDING_REMINDER_TYPE)
    notice = due_loss_notice(call.executable_at, _read_int(loss_key), _read_int(reminder_key))
    if notice is None:
        return
    diff.loss(_call_body(chain, adapter, call, total_assets, decimals, symbol, reminder=notice.reminder))
    diff.defer(_write, loss_key, call.executable_at)
    if notice.in_window:
        diff.defer(_write, reminder_key, call.executable_at)


def _diff_pending(
    chain: Chain,
    total_assets: int | None,
    decimals: int | None,
    symbol: str | None,
    state: MidnightAdapterState,
    diff: VaultDiff,
) -> None:
    """Alert on new pending market calls (HIGH if the adapter holds credit), remind near the deadline, note resolutions.

    The loss alert is tracked on its own key, so a call first seen with no credit
    (LOW) escalates as soon as the adapter holds credit in that market.

    A call seen pending before is reported as resolved only when this run read its
    ``executableAt`` as zero (``state.settled``). One that was not read stays tracked
    and silent: the adapter no longer listing its market says nothing about the call.
    """
    current: set[str] = set()
    for call in state.pending:
        current.add(call.item)
        cache_key = _key(state.adapter, call.item, PENDING_TYPE)
        seen = _read_int(cache_key) == call.executable_at
        if call.net_credit > 0:
            _check_loss(chain, total_assets, decimals, symbol, state.adapter, call, diff)
        elif not seen:
            diff.alert(
                AlertSeverity.LOW,
                f"🧹 Midnight adapter {address_link(state.adapter, chain)} submitted `{call.function}` on market "
                f"{_market_label(call)} with no credit in it; "
                f"executable at {format_ts(call.executable_at)} {format_countdown(call.executable_at)}",
            )
        if not seen:
            diff.defer(_write, cache_key, call.executable_at)

    unverified: set[str] = set()
    for item in sorted(set(_tracked_items(state.adapter)) - current):
        call = parse_item(item)
        if call is None:
            continue  # not a call: ``tracked_calls`` warned about it, and it leaves the index here
        if item not in state.settled:
            unverified.add(item)
            continue
        function, market_id = call[0], Web3.to_hex(call[1])
        diff.alert(
            AlertSeverity.LOW,
            f"{_resolution(function, state.settled[item])}: pending `{function}` on market `{market_id}` of "
            f"Midnight adapter {address_link(state.adapter, chain)}.",
        )
        # Clear the cursors so a later re-submit with the same executableAt still alerts.
        for value_type in (PENDING_TYPE, PENDING_LOSS_TYPE, PENDING_REMINDER_TYPE):
            diff.defer(_write, _key(state.adapter, item, value_type), 0)
    if unverified:
        logger.warning(
            "Midnight adapter %s: %d pending call(s) were not read and stay tracked: %s",
            state.adapter,
            len(unverified),
            ", ".join(sorted(unverified)),
        )
    diff.defer(_write, _key(state.adapter, "pending", PENDING_INDEX_TYPE), ",".join(sorted(current | unverified)))


def _resolution(function: str, in_effect: bool) -> str:
    """Say how a call that is no longer pending ended, from the market's flag for that function.

    ``forceRemoved`` is never unset, so without it a ``forceRemove`` was revoked.
    ``forceSellable`` can be unset by the curator or a sentinel, so without it a
    ``setForceSellable`` was revoked, or executed and unset between two runs.
    """
    if in_effect:
        flag = "force-removed" if function == FORCE_REMOVE else "force-sellable"
        return f"✅ Executed, the market is now {flag}"
    if function == FORCE_REMOVE:
        return "🛑 Revoked"
    return "🛑 Revoked, or executed and unset since (the market is not force-sellable)"


def diff_adapter(
    chain: Chain,
    total_assets: int | None,
    decimals: int | None,
    symbol: str | None,
    state: MidnightAdapterState,
    diff: VaultDiff,
) -> None:
    """Diff one Midnight adapter's on-chain timelock state against the cache into the vault's ``diff``.

    Args:
        chain: The vault's chain.
        total_assets: The vault's total assets in raw units, or None when unknown.
        decimals: Decimals of the vault's asset, which credit is denominated in.
        symbol: Symbol of the vault's asset.
        state: The adapter's state from ``load_adapter_state``.
        diff: The vault's buffered findings and cache writes.
    """
    _diff_timelocks(chain, state, diff)
    _diff_limits(chain, decimals, symbol, state, diff)
    _diff_pending(chain, total_assets, decimals, symbol, state, diff)
