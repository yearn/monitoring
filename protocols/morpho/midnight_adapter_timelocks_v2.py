"""On-chain checks of a Vault V2 ``MidnightAdapter``'s own timelock.

The adapter holds fixed-rate credit in Midnight markets. Four of its functions are
timelocked on the adapter itself, which the Morpho API does not expose:

* ``forceRemove(marketId)`` drops a market from the adapter's valuation for good,
  without moving its credit: the vault writes the credit off, and buys, sales,
  withdrawals and redemptions of that market revert afterwards.
* ``setForceSellable(marketId)`` lets the allocator sell the market's credit at a
  loss at once, down to ``minNetForceSellPrice``, which is zero until the curator
  sets it. Anyone can execute the queued call once its timelock expires.
* ``increaseMaxTtm(uint256)`` and ``increaseMaxMarkets(uint256)`` loosen what the
  adapter may buy.

Only batched ``eth_call`` reads are used (never ``eth_getLogs``), as for
``adapter_timelocks_v2``:

* **Pending market calls**: ``executableAt(calldata)`` of ``forceRemove`` and
  ``setForceSellable`` for every market the adapter holds. Their calldata is the
  selector and a market id, so it can be listed.
* **Timelocks**: ``timelock(selector)`` of the four functions, to see a shortened
  reaction window after the fact.
* **Limits**: ``maxTtm`` and ``maxMarkets``, to see an increase after the fact. A
  pending increase cannot be seen: its argument is a free number, so its calldata
  cannot be listed. That needs the adapter's ``Submit`` events from an indexer.

TODO: a call submitted with non-canonical calldata (canonical + trailing bytes) is
not detected, for the reason given in ``adapter_timelocks_v2``.

Amounts are the adapter's stored net credit, in raw units of the vault's asset at
maturity. Midnight's loss factor is not applied to it, so after bad debt the stored
value is slightly above what the vault reports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, List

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
# Timelocked functions of the adapter, by name.
SELECTORS: dict[str, bytes] = {
    FORCE_REMOVE: selector_of("forceRemove(bytes32)"),
    SET_FORCE_SELLABLE: selector_of("setForceSellable(bytes32)"),
    INCREASE_MAX_TTM: selector_of("increaseMaxTtm(uint256)"),
    INCREASE_MAX_MARKETS: selector_of("increaseMaxMarkets(uint256)"),
}
# Functions whose calldata is the selector and a market id.
MARKET_FUNCTIONS = (FORCE_REMOVE, SET_FORCE_SELLABLE)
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
    maturity: int

    @property
    def item(self) -> str:
        """Return the cache item of this call: its function and market."""
        return f"{self.function}:{self.market_id}"


@dataclass(frozen=True)
class MidnightAdapterState:
    """On-chain timelock state of one ``MidnightAdapter``."""

    adapter: str  # checksummed
    timelocks: dict[str, int]  # seconds, by function name
    max_ttm: int  # seconds
    max_markets: int
    pending: List[PendingMarketCall] = field(default_factory=list)


def market_calldata(function: str, market_id: bytes) -> bytes:
    """Canonical calldata of ``function(marketId)``, the key of the adapter's ``executableAt`` mapping."""
    return SELECTORS[function] + market_id


# ----------------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------------


def load_adapter_state(client: Any, adapter_address: str, block_number: int) -> MidnightAdapterState:
    """Read the timelocks, limits and canonical pending market calls of one adapter."""
    adapter = client.eth.contract(address=Web3.to_checksum_address(adapter_address), abi=ABI_MIDNIGHT_ADAPTER)
    fns = adapter.functions
    names = list(SELECTORS)
    length, max_ttm, max_markets, *timelocks = _execute(
        client,
        [fns.marketIdsLength(), fns.maxTtm(), fns.maxMarkets(), *(fns.timelock(SELECTORS[name]) for name in names)],
        block_number,
    )
    markets: List[bytes] = _execute(client, [fns.marketIds(i) for i in range(length)], block_number)
    calls = [(function, market) for market in markets for function in MARKET_FUNCTIONS]
    executable_at = _execute(
        client, [fns.executableAt(market_calldata(function, market)) for function, market in calls], block_number
    )
    queued = [(function, market, at) for (function, market), at in zip(calls, executable_at, strict=True) if at > 0]
    # Credit is read only for the (rare) markets with a pending call.
    data = _execute(client, [fns.marketData(market) for _, market, _ in queued], block_number)
    pending = [
        PendingMarketCall(function, Web3.to_hex(market), at, net_credit=market_data[0], maturity=market_data[2])
        for (function, market, at), market_data in zip(queued, data, strict=True)
    ]
    return MidnightAdapterState(
        adapter=adapter.address,
        timelocks=dict(zip(names, timelocks, strict=True)),
        max_ttm=max_ttm,
        max_markets=max_markets,
        pending=pending,
    )


def load_adapter_states(chain: Chain, adapters: List[str]) -> List[MidnightAdapterState]:
    """Load the timelock state of every ``MidnightAdapter`` of one vault."""
    if not adapters:
        return []
    client = ChainManager.get_client(chain)
    block_number = int(client.eth.block_number)
    return [load_adapter_state(client, adapter, block_number) for adapter in adapters]


# ----------------------------------------------------------------------------
# Diff and alerting
# ----------------------------------------------------------------------------


def _market_label(call: PendingMarketCall) -> str:
    """Name a Midnight market by its id and maturity date; it has no page keyed by market id."""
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


def _diff_limits(chain: Chain, state: MidnightAdapterState, diff: VaultDiff) -> None:
    """Alert MEDIUM when ``maxTtm`` or ``maxMarkets`` was raised; the first run seeds the cache silently.

    The increase is seen only once executed: see the module docstring.
    """
    limits = (
        ("maxTtm", state.max_ttm, format_timelock, "the longest time to maturity it may buy"),
        ("maxMarkets", state.max_markets, str, "the number of markets it may hold"),
    )
    for name, value, render, meaning in limits:
        cache_key = _key(state.adapter, name, LIMIT_TYPE)
        last = _read_str(cache_key)
        if last and value > int(last):
            diff.alert(
                AlertSeverity.MEDIUM,
                f"📈 Midnight adapter {address_link(state.adapter, chain)} `{name}` increased, {meaning}: "
                f"{render(int(last))} → {render(value)}",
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
    """
    now = int(datetime.now().timestamp())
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

    index_key = _key(state.adapter, "pending", PENDING_INDEX_TYPE)
    previous = {item for item in _read_str(index_key).split(",") if item}
    for item in sorted(previous - current):
        function, market_id = item.split(":", 1)
        executable_at = _read_int(_key(state.adapter, item, PENDING_TYPE))
        verb = "executed" if 0 < executable_at <= now else "revoked"
        diff.alert(
            AlertSeverity.LOW,
            f"{'✅' if verb == 'executed' else '🛑'} Pending `{function}` on market `{market_id}` of Midnight adapter "
            f"{address_link(state.adapter, chain)} was {verb}.",
        )
        # Clear the cursors so a later re-submit with the same executableAt still alerts.
        for value_type in (PENDING_TYPE, PENDING_LOSS_TYPE, PENDING_REMINDER_TYPE):
            diff.defer(_write, _key(state.adapter, item, value_type), 0)
    diff.defer(_write, index_key, ",".join(sorted(current)))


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
    _diff_limits(chain, state, diff)
    _diff_pending(chain, total_assets, decimals, symbol, state, diff)
