"""Morpho VaultV2 governance monitor — GraphQL snapshot diff.

Like v1's ``governance.py`` (which polls ``pendingTimelock``/``pendingGuardian``/
``pendingCap`` on-chain), this monitor pulls the *current* governance state on
every run and diffs it against the cached snapshot. GraphQL provides the
pending submission hashes. Batched RPC reads recover exact calldata from their
receipts and check that each operation is still pending.

Detected and alerted:

* **Pending timelocked operations** (``vaultV2s.pendingConfigs``) — appearance,
  execution, and revocation. Each pending config is identified by
  ``keccak256(data)`` within each vault.
* **Owner / curator changes** — instant, no timelock.
* **Sentinels / allocators / adapters** — added or removed.

Pending operations that can write off vault funds are HIGH and sent as their
own message (see ``_alerts.LOSS_PREFIX``), then re-alerted once near their
execution time: ``removeAdapter`` of an adapter that still holds assets, and
``decreaseTimelock(removeAdapter)`` while any adapter holds assets. An operation
first seen with nothing at risk escalates once funds arrive.

``MorphoMarketV1AdapterV2``'s own timelock (``burnShares``) is not exposed by the
GraphQL API; ``adapter_timelocks_v2`` reads it on-chain with a few batched calls.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List

from web3 import Web3

from protocols.morpho import adapter_timelocks_v2
from protocols.morpho._alerts import LiveExpectation, VaultDiff, due_loss_notice, governance_lock, send_vault_alerts
from protocols.morpho._shared import (
    ABI_VAULT_V2,
    PROTOCOL,
    MorphoV2MonitoringError,
    execute_graphql,
    format_amount_at_risk,
    format_countdown,
    format_ts,
    get_vault_url,
    require_configured_keys,
)
from protocols.morpho.adapter_timelocks_v2 import AdapterTimelockState
from protocols.morpho.config import VAULTS_V2_BY_CHAIN, get_vault_query_config
from protocols.morpho.live_audit import record_daily_findings
from protocols.morpho.v2_decoders import (
    decode_call,
    decode_submit,
    selector_function_name,
    selector_of,
    submit_data_key,
)
from utils.alert import AlertSeverity
from utils.cache import (
    get_last_value_for_key_from_file,
    morpho_filename,
    morpho_key,
    write_last_value_to_file,
)
from utils.chains import Chain
from utils.logger import get_logger
from utils.web3_wrapper import ChainManager

logger = get_logger("morpho.governance_v2")

# Cache value-type tags used with utils.cache.morpho_key.
PENDING_TYPE = "v2_pending"
PENDING_INDEX_TYPE = "v2_pending_index"
PENDING_FUNCTION_TYPE = "v2_pending_function"
ROLE_TYPE = "v2_role"
SET_TYPE = "v2_set"
PENDING_LOSS_TYPE = "v2_pending_loss"
PENDING_REMINDER_TYPE = "v2_pending_reminder"

REMOVE_ADAPTER_SELECTOR = selector_of("removeAdapter(address)")

# Sentinel cache values for pending operations:
# * positive int: validAt of the latest pending submission we've alerted on
# * -1: pending config was executed (Accept), don't re-alert if it reappears
# * 0: pending config was revoked (Revoke), allow new Submit alerts to fire
EXECUTED = -1
REVOKED = 0

# Morpho caps query complexity at 1,000,000 and the page size multiplies the cost
# of every nested field: first: 200 measured 1,151,000, first: 100 measures 575,500.
GOVERNANCE_PAGE_SIZE = 100

_GOVERNANCE_QUERY = """
query GovernanceV2($addresses: [String!]!, $chainIds: [Int!]!, $first: Int!) {
  vaultV2s(first: $first, where: { address_in: $addresses, chainId_in: $chainIds }) {
    items {
      address
      name
      chain { id }
      totalAssets
      asset { symbol decimals }
      owner { address }
      curator { address }
      sentinels { sentinel { address } }
      allocators { allocator { address } }
      adapters { items { address type assets } }
      pendingConfigs {
        items { validAt txHash }
        pageInfo { countTotal }
      }
    }
  }
}
"""


# ----------------------------------------------------------------------------
# Snapshot dataclasses
# ----------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingConfig:
    """One pending timelocked operation with its original submission calldata."""

    valid_at: int
    function_name: str
    data: bytes
    tx_hash: str

    @property
    def data_hash(self) -> str:
        """Stable cache-key hash for this pending operation."""
        return str(submit_data_key(self.data))


@dataclass
class V2GovernanceSnapshot:
    """Per-vault governance state snapshot used for diffing against cache."""

    name: str
    address: str  # checksummed
    chain: Chain
    owner: str  # checksummed
    curator: str
    sentinels: List[str]  # checksummed, sorted
    allocators: List[str]
    adapters: List[str]
    pending_configs: List[PendingConfig] = field(default_factory=list)
    # The vault's own asset — denominates absolute caps in decoded operations.
    asset_symbol: str = ""
    asset_decimals: int | None = None
    total_assets: int | None = None
    # Checksummed adapter address → assets it holds / GraphQL adapter type.
    adapter_assets: Dict[str, int] = field(default_factory=dict)
    adapter_types: Dict[str, str] = field(default_factory=dict)

    @property
    def market_v1_adapters(self) -> List[str]:
        """Adapters with their own timelock (``MorphoMarketV1AdapterV2``)."""
        return sorted(a for a, t in self.adapter_types.items() if t == "MorphoMarketV1")


# ----------------------------------------------------------------------------
# GraphQL fetch
# ----------------------------------------------------------------------------


def _read_pending_configs(chain: Chain, address: str, pending: dict[str, Any]) -> list[PendingConfig]:
    """Recover pending calldata from vault Submit logs and verify it at a single block."""
    items = pending["items"] or []
    if len(items) != pending["pageInfo"]["countTotal"]:
        raise MorphoV2MonitoringError(f"Incomplete pending configs for {address} on {chain.name}")
    if not items:
        return []

    deadlines_by_tx: dict[str, set[int]] = defaultdict(set)
    for item in items:
        deadlines_by_tx[item["txHash"].lower()].add(int(item["validAt"]))

    client = ChainManager.get_client(chain)
    contract = client.eth.contract(address=Web3.to_checksum_address(address), abi=ABI_VAULT_V2)
    submit = contract.events.Submit()
    topic = Web3.to_bytes(hexstr=submit.topic)
    with client.batch_requests() as batch:
        for tx_hash in deadlines_by_tx:
            batch.add(client.eth.get_transaction_receipt(tx_hash))
        receipts = client.execute_batch(batch)

    candidates: list[PendingConfig] = []
    for (tx_hash, deadlines), receipt in zip(deadlines_by_tx.items(), receipts, strict=True):
        found_deadlines = set()
        for log in receipt["logs"]:
            if log["address"].lower() != address.lower() or not log["topics"] or log["topics"][0] != topic:
                continue
            args = submit.process_log(log)["args"]
            deadline = int(args["executableAt"])
            if deadline in deadlines:
                calldata = bytes(args["data"])
                candidates.append(
                    PendingConfig(deadline, selector_function_name(calldata[:4]) or "", calldata, tx_hash)
                )
                found_deadlines.add(deadline)
        if found_deadlines != deadlines:
            raise MorphoV2MonitoringError(f"Missing Submit logs for {address} on {chain.name} in transaction {tx_hash}")

    block_number = int(client.eth.block_number)
    if any(receipt["blockNumber"] > block_number for receipt in receipts):
        raise MorphoV2MonitoringError(f"RPC head precedes a Submit receipt for {address} on {chain.name}")
    calldata_items = list(dict.fromkeys(config.data for config in candidates))
    with client.batch_requests() as batch:
        for calldata in calldata_items:
            batch.add(contract.functions.executableAt(calldata).call(block_identifier=block_number))
        executable_at = dict(zip(calldata_items, client.execute_batch(batch), strict=True))

    return [config for config in dict.fromkeys(candidates) if executable_at[config.data] == config.valid_at]


def _asset_decimals(item: Dict[str, Any]) -> int | None:
    """Return the vault asset's decimals, or None when the API omits them."""
    raw = (item.get("asset") or {}).get("decimals")
    return int(raw) if raw is not None else None


def _optional_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def _checksum_or_empty(value: str) -> str:
    if not value:
        return ""
    return str(Web3.to_checksum_address(value))


def fetch_governance_snapshots() -> Dict[Chain, List[V2GovernanceSnapshot]]:
    """Fetch governance state for every vault in ``VAULTS_V2_BY_CHAIN``.

    Joins one ``vaultV2s`` query to the configured vaults and fills in pending
    calldata from receipts for vaults with pending submissions.
    """
    addr_to_meta, addresses, chain_ids = get_vault_query_config(VAULTS_V2_BY_CHAIN)

    if not addresses:
        return {}

    data = execute_graphql(
        _GOVERNANCE_QUERY,
        {"addresses": addresses, "chainIds": chain_ids, "first": GOVERNANCE_PAGE_SIZE},
        "Vault V2 governance",
        error_type=MorphoV2MonitoringError,
    )
    items = data.get("vaultV2s", {}).get("items") or []
    by_addr: dict[str, dict[str, Any]] = {item["address"].lower(): item for item in items}
    require_configured_keys(
        addr_to_meta,
        by_addr,
        "Vault V2 governance addresses",
        error_type=MorphoV2MonitoringError,
    )

    result: Dict[Chain, List[V2GovernanceSnapshot]] = {chain: [] for chain in VAULTS_V2_BY_CHAIN}

    for addr_lc, (chain, config) in addr_to_meta.items():
        item = by_addr[addr_lc]

        sentinels = [_checksum_or_empty(s["sentinel"]["address"]) for s in (item.get("sentinels") or [])]
        allocators = [_checksum_or_empty(a["allocator"]["address"]) for a in (item.get("allocators") or [])]
        adapter_items = (item.get("adapters") or {}).get("items") or []
        adapters = [_checksum_or_empty(a["address"]) for a in adapter_items]
        pending = _read_pending_configs(chain, config.address, item["pendingConfigs"])

        result.setdefault(chain, []).append(
            V2GovernanceSnapshot(
                name=config.name,
                address=_checksum_or_empty(item["address"]),
                chain=chain,
                owner=_checksum_or_empty((item.get("owner") or {}).get("address") or ""),
                curator=_checksum_or_empty((item.get("curator") or {}).get("address") or ""),
                sentinels=sorted(sentinels),
                allocators=sorted(allocators),
                adapters=sorted(adapters),
                pending_configs=pending,
                asset_symbol=(item.get("asset") or {}).get("symbol") or "",
                asset_decimals=_asset_decimals(item),
                total_assets=_optional_int(item.get("totalAssets")),
                adapter_assets={_checksum_or_empty(a["address"]): int(a.get("assets") or 0) for a in adapter_items},
                adapter_types={_checksum_or_empty(a["address"]): a.get("type") or "" for a in adapter_items},
            )
        )

    for chain, snapshots in result.items():
        logger.info("Loaded governance snapshot for %d V2 vault(s) on %s", len(snapshots), chain.name)
    return result


# ----------------------------------------------------------------------------
# Cache helpers
# ----------------------------------------------------------------------------


def _read_int(key: str) -> int:
    raw = get_last_value_for_key_from_file(morpho_filename, key)
    try:
        return int(raw)
    except TypeError, ValueError:
        return 0


def _read_str(key: str) -> str:
    raw = get_last_value_for_key_from_file(morpho_filename, key)
    return str(raw) if raw else ""


def _write(key: str, value: Any) -> None:
    write_last_value_to_file(morpho_filename, key, value)


# ----------------------------------------------------------------------------
# Alerting
# ----------------------------------------------------------------------------


def _explorer_link(chain: Chain, tx_hash: str) -> str:
    base = chain.explorer_url
    if not base or not tx_hash:
        return tx_hash
    return f"[{tx_hash}…]({base}/tx/{tx_hash})"


def _operation_label(snapshot: V2GovernanceSnapshot, pc: PendingConfig) -> str:
    decoded = decode_submit(
        pc.data,
        snapshot.chain,
        asset_decimals=snapshot.asset_decimals,
        asset_symbol=snapshot.asset_symbol or None,
    )
    if decoded:
        return str(decoded)
    return pc.function_name or f"`{pc.data_hash[:10]}…`"


def _operation_function_name(pc: PendingConfig, operation_label: str) -> str:
    if pc.function_name:
        return pc.function_name.split("(", 1)[0]
    if "(" in operation_label:
        return operation_label.split("(", 1)[0]
    return "" if operation_label.startswith("<") else operation_label


def _pending_function_key(snapshot: V2GovernanceSnapshot, data_hash: str) -> str:
    return str(morpho_key(snapshot.address.lower(), data_hash, PENDING_FUNCTION_TYPE))


def vault_header(snapshot: V2GovernanceSnapshot) -> str:
    """One-line header for the grouped alert: ``V2 [name](url) on chain``."""
    return f"V2 [{snapshot.name}]({get_vault_url(snapshot.address, snapshot.chain)}) on {snapshot.chain.name}"


def _held_assets(snapshot: V2GovernanceSnapshot) -> int:
    return sum(snapshot.adapter_assets.values())


def pending_loss(snapshot: V2GovernanceSnapshot, pc: PendingConfig) -> tuple[int, str] | None:
    """Return ``(assets at risk, reason)`` for a pending operation that can write off funds, else None.

    * ``removeAdapter(a)`` while ``a`` holds assets: ``totalAssets`` is the sum of
      adapter ``realAssets``, so removing it writes those assets off.
    * ``decreaseTimelock(removeAdapter, …)`` while any adapter holds assets: it
      shrinks the window to react to such a removal.
    """
    decoded = decode_call(pc.data)
    if decoded is None:
        return None
    name, args = decoded
    if name == "removeAdapter":
        assets = snapshot.adapter_assets.get(str(Web3.to_checksum_address(args[0])), 0)
        if assets > 0:
            return assets, "Removing an adapter that still holds assets writes them off; deallocate first."
    if name == "decreaseTimelock" and bytes(args[0]) == REMOVE_ADAPTER_SELECTOR:
        held = _held_assets(snapshot)
        if held > 0:
            return held, "Shortens the timelock on `removeAdapter` while adapters hold assets."
    return None


def _loss_body(
    snapshot: V2GovernanceSnapshot,
    pc: PendingConfig,
    operation_label: str,
    loss: tuple[int, str],
    *,
    reminder: bool,
) -> str:
    """Render the potential-loss section for a pending operation."""
    at_risk, reason = loss
    title = "⏳ Reminder: loss-causing operation is close" if reminder else "🔴 Submitted loss-causing operation"
    amount = format_amount_at_risk(
        at_risk, snapshot.asset_decimals, snapshot.asset_symbol or None, snapshot.total_assets
    )
    return (
        f"{title}: {operation_label}\n"
        f"💸 At risk: {amount}\n"
        f"⏰ Executable at: {format_ts(pc.valid_at)} {format_countdown(pc.valid_at)}\n"
        f"🔗 Tx: {_explorer_link(snapshot.chain, pc.tx_hash)}\n"
        f"{reason} If unintended, the curator or a sentinel can call `revoke(data)`."
    )


def _submit_expectation(pc: PendingConfig, lines: range | None = None) -> LiveExpectation:
    """Return the indexed ``Submit`` event behind one pending operation."""
    return LiveExpectation(
        "Submit", {"data": "0x" + pc.data.hex(), "executableAt": pc.valid_at}, pc.tx_hash, lines=lines
    )


def _check_pending_loss(
    snapshot: V2GovernanceSnapshot,
    pc: PendingConfig,
    operation_label: str,
    loss: tuple[int, str],
    diff: VaultDiff,
    first_seen: bool = False,
) -> None:
    """Alert once on a pending operation that puts funds at risk, then once more near ``validAt``.

    ``first_seen`` marks an operation this pass is the first to see, which is the
    only time a ``Submit`` event should sit behind the alert.
    """
    addr = snapshot.address.lower()
    loss_key = morpho_key(addr, pc.data_hash, PENDING_LOSS_TYPE)
    reminder_key = morpho_key(addr, pc.data_hash, PENDING_REMINDER_TYPE)
    notice = due_loss_notice(pc.valid_at, _read_int(loss_key), _read_int(reminder_key))
    if notice is None:
        return
    expected = (_submit_expectation(pc),) if first_seen and not notice.reminder else ()
    diff.loss(_loss_body(snapshot, pc, operation_label, loss, reminder=notice.reminder), expected)
    diff.defer(_write, loss_key, pc.valid_at)
    if notice.in_window:
        diff.defer(_write, reminder_key, pc.valid_at)


def alert_pending_new(
    snapshot: V2GovernanceSnapshot,
    pending: List[tuple[PendingConfig, str]],
    diff: VaultDiff,
) -> None:
    """Buffer a section for newly-submitted timelocked operation(s) on one vault.

    Multiple operations submitted on the same vault (e.g. a batched multicall
    submit) share one section. When every operation shares the same execution
    time and tx hash, those are shown once in the footer; otherwise they are
    rendered per operation.
    """
    if not pending:
        return

    if len(pending) == 1:
        pc, operation_label = pending[0]
        diff.alert(
            AlertSeverity.MEDIUM,
            f"📥 Submitted: {operation_label}\n"
            f"⏰ Executable at: {format_ts(pc.valid_at)} {format_countdown(pc.valid_at)}\n"
            f"🔗 Tx: {_explorer_link(snapshot.chain, pc.tx_hash)}",
            (_submit_expectation(pc),),
        )
        return

    lines = [f"📥 Submitted {len(pending)} operations:"]
    shared_valid_at = len({pc.valid_at for pc, _ in pending}) == 1
    shared_tx = len({pc.tx_hash for pc, _ in pending}) == 1
    shared_details = shared_valid_at and shared_tx
    expected = []
    for pc, operation_label in pending:
        start = len(lines)
        lines.extend(f"  • {operation_label}".split("\n"))
        if not shared_details:
            lines.append(f"     ⏰ Executable at: {format_ts(pc.valid_at)} {format_countdown(pc.valid_at)}")
            lines.append(f"     🔗 Tx: {_explorer_link(snapshot.chain, pc.tx_hash)}")
        expected.append(_submit_expectation(pc, range(start, len(lines))))
    if shared_details:
        pc0 = pending[0][0]
        lines.append(f"⏰ Executable at: {format_ts(pc0.valid_at)} {format_countdown(pc0.valid_at)}")
        lines.append(f"🔗 Tx: {_explorer_link(snapshot.chain, pc0.tx_hash)}")

    diff.alert(AlertSeverity.MEDIUM, "\n".join(lines), tuple(expected))


def _alert_pending_resolved(
    data_hash: str,
    last_valid_at: int,
    function_name: str,
    diff: VaultDiff,
) -> None:
    """Buffer a section for a pending operation that left ``pendingConfigs``.

    We can't always distinguish ``Accept`` from ``Revoke`` from a snapshot diff,
    but ``validAt`` gives a strong hint: if it has elapsed, the operation was
    almost certainly executed; otherwise it was almost certainly revoked.
    """
    now = int(datetime.now().timestamp())
    verb = "executed" if last_valid_at <= now else "revoked"
    icon = "✅" if verb == "executed" else "🛑"
    operation = f"`{function_name}()`" if function_name else f"`{data_hash[:10]}…`"
    diff.alert(
        AlertSeverity.LOW,
        f"{icon} Pending operation {operation} was {verb} (was due {format_ts(last_valid_at)}).",
    )


def _alert_role_change(role: str, before: str, after: str, diff: VaultDiff) -> None:
    icon = "👑" if role == "owner" else "🎩"
    name, argument = ("SetOwner", "newOwner") if role == "owner" else ("SetCurator", "newCurator")
    diff.alert(
        AlertSeverity.HIGH,
        f"🚨 {icon} {role.capitalize()} changed: `{before}` → `{after}`",
        (LiveExpectation(name, {argument: after}),),
    )


def _alert_set_diff(set_name: str, added: set[str], removed: set[str], diff: VaultDiff) -> None:
    icon = {"sentinels": "🛡️", "allocators": "🎯", "adapters": "🧩"}.get(set_name, "ℹ️")
    lines: list[str] = []
    for addr in sorted(added):
        lines.append(f"  + `{addr}`")
    for addr in sorted(removed):
        lines.append(f"  − `{addr}`")
    # Sentinel and allocator changes are daily-only, so only adapters are audited.
    expected = ()
    if set_name == "adapters":
        events = [("AddAdapter", a) for a in sorted(added)] + [("RemoveAdapter", a) for a in sorted(removed)]
        expected = tuple(
            LiveExpectation(event, {"account": address}, lines=range(index, index + 1))
            for index, (event, address) in enumerate(events, start=1)
        )
    diff.alert(AlertSeverity.LOW, f"{icon} {set_name} changed\n" + "\n".join(lines), expected)


# ----------------------------------------------------------------------------
# Diff logic
# ----------------------------------------------------------------------------


def diff_pending_config(
    snapshot: V2GovernanceSnapshot, pc: PendingConfig, diff: VaultDiff
) -> tuple[PendingConfig, str] | None:
    """Diff one pending operation against the cache.

    A potential loss is buffered on ``diff`` directly (as its own message). Any
    other operation not alerted yet is returned as ``(pc, label)`` for the caller
    to group with the vault's other new submissions via ``alert_pending_new``.
    Shared by the daily snapshot diff and the live event consumer, so both alert
    the same operations with the same content and severity.
    """
    operation_label = _operation_label(snapshot, pc)
    diff.defer(_write, _pending_function_key(snapshot, pc.data_hash), _operation_function_name(pc, operation_label))
    cache_key = morpho_key(snapshot.address.lower(), pc.data_hash, PENDING_TYPE)
    last = _read_int(cache_key)
    if last == EXECUTED:
        return None
    new = None
    # A loss is tracked on its own key, so an operation first seen with nothing
    # at risk still escalates once funds arrive.
    loss = pending_loss(snapshot, pc)
    if loss is not None:
        _check_pending_loss(snapshot, pc, operation_label, loss, diff, first_seen=last != pc.valid_at)
    elif last != pc.valid_at:
        new = (pc, operation_label)
    if last != pc.valid_at:
        diff.defer(_write, cache_key, pc.valid_at)
    return new


def _diff_pending(snapshot: V2GovernanceSnapshot, diff: VaultDiff) -> None:
    """Diff every pending operation and detect the ones that left ``pendingConfigs``."""
    addr = snapshot.address.lower()

    current_keys: set[str] = set()
    new_pending: List[tuple[PendingConfig, str]] = []
    for pc in snapshot.pending_configs:
        current_keys.add(pc.data_hash)
        new = diff_pending_config(snapshot, pc, diff)
        if new is not None:
            new_pending.append(new)

    # Group all other newly-submitted operations for this vault into one section.
    alert_pending_new(snapshot, new_pending, diff)

    # Detect resolved entries: anything in last-run's index that isn't in the
    # current pending list. Reading a function-name key here is safe despite the
    # buffered writes above: resolved hashes are absent from current_keys, so
    # nothing this pass buffered can shadow the value on disk.
    index_key = morpho_key(addr, "pending_keys", PENDING_INDEX_TYPE)
    previous_index = _read_str(index_key)
    previous_keys = {h for h in previous_index.split(",") if h} if previous_index else set()
    resolved = previous_keys - current_keys
    for data_hash in resolved:
        cache_key = morpho_key(addr, data_hash, PENDING_TYPE)
        last = _read_int(cache_key)
        if last <= 0:
            # Already marked executed/revoked.
            continue
        _alert_pending_resolved(data_hash, last, _read_str(_pending_function_key(snapshot, data_hash)), diff)
        diff.defer(_write, cache_key, EXECUTED if last <= int(datetime.now().timestamp()) else REVOKED)
        for value_type in (PENDING_LOSS_TYPE, PENDING_REMINDER_TYPE):
            diff.defer(_write, morpho_key(addr, data_hash, value_type), 0)

    diff.defer(_write, index_key, ",".join(sorted(current_keys)))


def diff_single_role(snapshot: V2GovernanceSnapshot, role: str, current: str, diff: VaultDiff) -> None:
    """Alert HIGH when ``role`` (owner/curator) differs from the cached holder; the first run seeds silently."""
    cache_key = morpho_key(snapshot.address.lower(), role, ROLE_TYPE)
    last = _read_str(cache_key)
    cur_lc = current.lower()
    if last and last != cur_lc:
        _alert_role_change(role, last, current, diff)
    diff.defer(_write, cache_key, cur_lc)


def diff_set(snapshot: V2GovernanceSnapshot, set_name: str, current: List[str], diff: VaultDiff) -> None:
    """Alert LOW on members added to or removed from ``set_name`` since the cached set; the first run seeds silently."""
    cache_key = morpho_key(snapshot.address.lower(), set_name, SET_TYPE)
    last_str = _read_str(cache_key)
    last_set = {a for a in last_str.split(",") if a} if last_str else set()
    current_set = {addr.lower() for addr in current}
    added = current_set - last_set
    removed = last_set - current_set
    # Only alert if we have a baseline — first run seeds the cache silently.
    if last_str and (added or removed):
        added_cs: set[str] = {str(Web3.to_checksum_address(a)) for a in added}
        removed_cs: set[str] = {str(Web3.to_checksum_address(a)) for a in removed}
        _alert_set_diff(set_name, added_cs, removed_cs, diff)
    diff.defer(_write, cache_key, ",".join(sorted(current_set)))


def diff_and_alert(
    snapshot: V2GovernanceSnapshot,
    adapter_states: List[AdapterTimelockState] | None = None,
) -> None:
    """Diff a vault's snapshot against persisted state and emit one grouped alert.

    Every diff category (pending, owner/curator, sentinels/allocators/adapters)
    appends to a per-vault buffer, which is then sent as a single Telegram
    message with one header and the highest severity of the group. Only a group
    too long for one message is split into numbered parts.

    Cache cursors are committed after the send, not during the diff: if Telegram
    is down, the next run re-detects the same changes and alerts again rather
    than treating them as delivered. A partial send (part 1 of 2 lands, part 2
    fails) therefore repeats the whole group next run — duplicates beat a
    governance change nobody ever sees.

    ``adapter_states`` are the on-chain adapter timelock reads; ``None`` skips the
    adapter diff (e.g. when the RPC read failed) so its cache is left untouched.
    """
    # The lock keeps the live consumer from alerting the same change in between.
    with governance_lock(snapshot.address):
        diff = VaultDiff()
        _diff_pending(snapshot, diff)
        diff_single_role(snapshot, "owner", snapshot.owner, diff)
        diff_single_role(snapshot, "curator", snapshot.curator, diff)
        diff_set(snapshot, "sentinels", snapshot.sentinels, diff)
        diff_set(snapshot, "allocators", snapshot.allocators, diff)
        diff_set(snapshot, "adapters", snapshot.adapters, diff)
        for state in adapter_states or []:
            adapter_timelocks_v2.diff_adapter(snapshot.chain, snapshot.total_assets, state, diff)
        send_vault_alerts(vault_header(snapshot), diff.alerts, PROTOCOL)
        diff.commit()
        record_daily_findings(snapshot.chain, snapshot.address, diff.alerts)


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


def main() -> None:
    """Pull governance snapshots from GraphQL and alert on diffs vs. the cache."""
    logger.info("Checking Morpho V2 governance...")
    snapshots_by_chain = fetch_governance_snapshots()
    if not any(snapshots_by_chain.values()):
        logger.info("No matching V2 vaults found; nothing to monitor yet.")
        return

    failures: List[str] = []
    for chain, vaults in snapshots_by_chain.items():
        if not vaults:
            continue
        for vault in vaults:
            adapter_states: List[AdapterTimelockState] | None = None
            try:
                adapter_states = adapter_timelocks_v2.load_adapter_states(vault.chain, vault.market_v1_adapters)
            except Exception as e:
                # Still run the GraphQL diff; the adapter cache is left untouched until a read succeeds.
                logger.exception("Failed to read adapter timelocks for %s on %s", vault.address, chain.name)
                failures.append(f"{vault.name} adapters on {chain.name}: {type(e).__name__}: {e}")
            try:
                diff_and_alert(vault, adapter_states)
            except Exception as e:
                logger.exception("Failed to process governance for %s on %s", vault.address, chain.name)
                failures.append(f"{vault.name} on {chain.name}: {type(e).__name__}: {e}")

    if failures:
        raise MorphoV2MonitoringError("Failed Morpho Vault V2 governance checks: " + "; ".join(failures))


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
