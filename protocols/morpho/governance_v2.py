"""Morpho VaultV2 governance monitor — Read API snapshot diff.

Like v1's ``governance.py`` (which polls ``pendingTimelock``/``pendingGuardian``/
``pendingCap`` on-chain), this monitor pulls the *current* governance state on
every run and diffs it against the cached snapshot. The Morpho Read API provides
the pending submission hashes. Batched RPC reads recover exact calldata from their
receipts and check that each operation is still pending.

Detected and alerted:

* **Pending timelocked operations** (``pending-governance-actions``) — appearance,
  execution, and revocation. Each pending config is identified by
  ``keccak256(data)`` within each vault.
* **Owner / curator changes** — instant, no timelock.
* **Sentinels / allocators / adapters** — added or removed.

Pending operations that can write off vault funds are HIGH and sent as their
own message (see ``_alerts.LOSS_PREFIX``), then re-alerted once near their
execution time: ``removeAdapter`` of an adapter that still holds assets, and
``decreaseTimelock(removeAdapter)`` while any adapter holds assets. An operation
first seen with nothing at risk escalates once funds arrive.

Each part of a snapshot is read by its own request. A part that cannot be read is
left out of the diff, the others are still diffed, and the run raises at the end.

``MorphoMarketV1AdapterV2``'s own timelock (``burnShares``) is not exposed by the
Morpho API; ``adapter_timelocks_v2`` reads it on-chain with a few batched calls.
``midnight_adapter_timelocks_v2`` does the same for a ``MidnightAdapter``
(``forceRemove``, ``setForceSellable`` and its buying limits).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List

from web3 import Web3

from protocols.morpho import adapter_timelocks_v2, midnight_adapter_timelocks_v2
from protocols.morpho._alerts import LiveExpectation, VaultDiff, due_loss_notice, governance_lock, send_vault_alerts
from protocols.morpho._market_data import take_metadata_failures
from protocols.morpho._parallel import read_parallel
from protocols.morpho._read_api import MorphoApiError, get_list, iter_pages, require_int, require_key, selector
from protocols.morpho._shared import (
    ABI_ADAPTER,
    ABI_VAULT_V2,
    PROTOCOL,
    FailureLog,
    MorphoV2MonitoringError,
    format_amount_at_risk,
    format_countdown,
    format_ts,
    get_vault_url,
)
from protocols.morpho._vault_data import (
    MARKET_ADAPTER_KINDS,
    AdapterKind,
    V2Adapter,
    fetch_v2_adapters,
    fetch_v2_config,
    fetch_v2_state,
)
from protocols.morpho.adapter_timelocks_v2 import AdapterTimelockState
from protocols.morpho.config import VAULTS_V2_BY_CHAIN, VaultConfig, iter_vaults
from protocols.morpho.live_audit import record_daily_findings
from protocols.morpho.midnight_adapter_timelocks_v2 import MidnightAdapterState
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
    # Block of the Submit log, when read from its receipt.
    submitted_block: int | None = field(default=None, compare=False)

    @property
    def data_hash(self) -> str:
        """Stable cache-key hash for this pending operation."""
        return str(submit_data_key(self.data))


@dataclass
class V2GovernanceSnapshot:
    """Per-vault governance state snapshot used for diffing against cache.

    A role or role set is None when it could not be read, which skips its diff.
    """

    name: str
    address: str  # checksummed
    chain: Chain
    owner: str | None = None  # checksummed, empty when unset
    curator: str | None = None
    sentinels: List[str] | None = None  # checksummed, sorted
    allocators: List[str] | None = None
    adapters: List[str] | None = None
    pending_configs: List[PendingConfig] = field(default_factory=list)
    # The vault's own asset — denominates absolute caps in decoded operations.
    asset_symbol: str = ""
    asset_decimals: int | None = None
    total_assets: int | None = None
    # Checksummed adapter address → assets it holds / its implementation.
    adapter_assets: Dict[str, int] = field(default_factory=dict)
    adapter_kinds: Dict[str, AdapterKind] = field(default_factory=dict)
    # Set when pending operations could not be verified; the pending diff is then skipped.
    pending_error: str = ""
    # Failed reads of the other parts of the snapshot.
    read_failures: List[str] = field(default_factory=list)

    @property
    def market_v1_adapters(self) -> List[str]:
        """Adapters with their own timelock (``MorphoMarketV1AdapterV2``)."""
        return sorted(a for a, kind in self.adapter_kinds.items() if kind in MARKET_ADAPTER_KINDS)

    @property
    def midnight_adapters(self) -> List[str]:
        """Midnight adapters, which have their own timelock too (``MidnightAdapter``)."""
        return sorted(a for a, kind in self.adapter_kinds.items() if kind == AdapterKind.MIDNIGHT)


# ----------------------------------------------------------------------------
# Snapshot fetch
# ----------------------------------------------------------------------------


def _fetch_pending_submissions(chain: Chain, address: str) -> Dict[str, set[int]]:
    """Fetch the pending operations of one vault, grouped by submission transaction.

    Returns:
        Lowercase transaction hash to the deadlines submitted in it.

    Raises:
        MorphoApiError: If the list cannot be read in full, or lacks a hash or deadline.
    """
    context = f"pending operations of {address} on {chain.name}"
    path = f"/v0/vaults-v2/{selector(chain, address)}/pending-governance-actions"
    deadlines_by_tx: Dict[str, set[int]] = defaultdict(set)
    for rows in iter_pages(path, context):
        for row in rows:
            tx_hash = require_key(row, "submitted_transaction_hash", context)
            if not tx_hash:
                raise MorphoApiError(f"Morpho API returned no transaction hash fetching {context}")
            deadlines_by_tx[tx_hash.lower()].add(require_int(row, "executable_at_timestamp", context))
    return dict(deadlines_by_tx)


def _read_pending_configs(
    chain: Chain, submissions: Dict[str, Dict[str, set[int]]]
) -> tuple[Dict[str, List[PendingConfig]], Dict[str, str]]:
    """Recover pending calldata from Submit logs and verify it on-chain for one chain's vaults.

    One batch fetches every submission receipt and one batch checks every
    recovered operation with ``executableAt(data)`` at a single block. Only
    operations whose on-chain deadline still matches are returned.

    Args:
        chain: Chain the vaults are on.
        submissions: Lowercase vault address to its submission transactions and deadlines,
            from ``_fetch_pending_submissions``.

    Returns:
        Pending operations per vault, and an error message per vault whose
        submissions could not be matched to receipts.

    Raises:
        Exception: Any RPC failure, which affects every vault in ``submissions``.
    """
    pending_by_vault: Dict[str, List[PendingConfig]] = {address: [] for address in submissions}
    errors: Dict[str, str] = {}
    tx_hashes = list(dict.fromkeys(tx_hash for txs in submissions.values() for tx_hash in txs))
    if not tx_hashes:
        return pending_by_vault, errors

    client = ChainManager.get_client(chain)
    contracts = {
        address: client.eth.contract(address=Web3.to_checksum_address(address), abi=ABI_VAULT_V2)
        for address in submissions
    }
    submit = next(iter(contracts.values())).events.Submit()
    topic = Web3.to_bytes(hexstr=submit.topic)
    with client.batch_requests() as batch:
        for tx_hash in tx_hashes:
            batch.add(client.eth.get_transaction_receipt(tx_hash))
        receipts = dict(zip(tx_hashes, client.execute_batch(batch), strict=True))
    block_number = int(client.eth.block_number)

    candidates: Dict[str, List[PendingConfig]] = {}
    for address, deadlines_by_tx in submissions.items():
        try:
            candidates[address] = _match_submit_logs(chain, address, deadlines_by_tx, receipts, submit, topic)
            if any(receipts[tx_hash]["blockNumber"] > block_number for tx_hash in deadlines_by_tx):
                raise MorphoV2MonitoringError(f"RPC head precedes a Submit receipt for {address} on {chain.name}")
        except MorphoV2MonitoringError as e:
            candidates.pop(address, None)
            errors[address] = str(e)

    calls = list(dict.fromkeys((address, config.data) for address, configs in candidates.items() for config in configs))
    if calls:
        with client.batch_requests() as batch:
            for address, calldata in calls:
                batch.add(contracts[address].functions.executableAt(calldata).call(block_identifier=block_number))
            executable_at = dict(zip(calls, client.execute_batch(batch), strict=True))
        for address, configs in candidates.items():
            pending_by_vault[address] = [
                config for config in dict.fromkeys(configs) if executable_at[(address, config.data)] == config.valid_at
            ]
    return pending_by_vault, errors


def _match_submit_logs(
    chain: Chain,
    address: str,
    deadlines_by_tx: Dict[str, set[int]],
    receipts: Dict[str, Any],
    submit: Any,
    topic: bytes,
) -> List[PendingConfig]:
    """Return the vault's Submit operations whose deadlines the Morpho API reports as pending.

    Args:
        chain: Chain the vault is on.
        address: Lowercase vault address.
        deadlines_by_tx: Submission transaction hash to the pending deadlines in it.
        receipts: Transaction hash to receipt, covering every hash in ``deadlines_by_tx``.
        submit: The vault's ``Submit`` event, used to decode logs.
        topic: The ``Submit`` event topic.

    Returns:
        Candidate pending operations, before the on-chain ``executableAt`` check.

    Raises:
        MorphoV2MonitoringError: If a receipt is missing or lacks a reported deadline.
    """
    candidates: List[PendingConfig] = []
    for tx_hash, deadlines in deadlines_by_tx.items():
        receipt = receipts.get(tx_hash)
        if receipt is None:
            raise MorphoV2MonitoringError(f"Missing receipt for {address} on {chain.name} in transaction {tx_hash}")
        found_deadlines = set()
        for log in receipt["logs"]:
            if log["address"].lower() != address or not log["topics"] or log["topics"][0] != topic:
                continue
            args = submit.process_log(log)["args"]
            deadline = int(args["executableAt"])
            if deadline in deadlines:
                calldata = bytes(args["data"])
                candidates.append(
                    PendingConfig(
                        deadline,
                        selector_function_name(calldata[:4]) or "",
                        calldata,
                        tx_hash,
                        submitted_block=int(receipt["blockNumber"]),
                    )
                )
                found_deadlines.add(deadline)
        if found_deadlines != deadlines:
            raise MorphoV2MonitoringError(f"Missing Submit logs for {address} on {chain.name} in transaction {tx_hash}")
    return candidates


def _checksum_or_empty(value: str | None) -> str:
    if not value:
        return ""
    return str(Web3.to_checksum_address(value))


def _fetch_role_set(chain: Chain, address: str, role: str) -> List[str]:
    """Fetch the holders of a role (``allocators`` or ``sentinels``), checksummed and sorted."""
    context = f"{role} of {address} on {chain.name}"
    rows = get_list(f"/v0/vaults-v2/{selector(chain, address)}/{role}", context)
    return sorted(_checksum_or_empty(require_key(row, "role_address", context)) for row in rows)


def _read_real_assets(chain: Chain, adapter: V2Adapter) -> int:
    """Return what an adapter holds, read on-chain when the Morpho API cannot value it yet."""
    if adapter.real_assets is not None:
        return adapter.real_assets
    contract = ChainManager.get_client(chain).get_contract(_checksum_or_empty(adapter.address), ABI_ADAPTER)
    return int(contract.functions.realAssets().call())


def _load_adapters(snapshot: V2GovernanceSnapshot, reads: FailureLog) -> None:
    """Fill in the vault's adapters, what they hold, and which have their own timelock.

    An adapter whose assets are unknown skips the pending diff: counting it as empty
    would report its removal as routine instead of as a potential loss.
    """
    try:
        adapters = fetch_v2_adapters(snapshot.chain, snapshot.address)
    except MorphoApiError as e:
        reads.record("adapters", e)
        snapshot.pending_error = "adapter assets are unknown"
        return
    snapshot.adapters = sorted(_checksum_or_empty(adapter.address) for adapter in adapters)
    for adapter in adapters:
        address = _checksum_or_empty(adapter.address)
        with reads.guard("adapter kinds"):
            snapshot.adapter_kinds[address] = adapter.kind
        try:
            snapshot.adapter_assets[address] = _read_real_assets(snapshot.chain, adapter)
        except Exception as e:  # noqa: BLE001 - reported as the vault's pending error
            snapshot.pending_error = f"assets of adapter {address} are unknown: {type(e).__name__}: {e}"


def _fetch_snapshot(chain: Chain, config: VaultConfig) -> V2GovernanceSnapshot:
    """Fetch everything but the pending operations of one vault, keeping what can be read."""
    address = _checksum_or_empty(config.address)
    snapshot = V2GovernanceSnapshot(name=config.name, address=address, chain=chain)
    reads = FailureLog()
    with reads.guard("owner and curator"):
        context = f"vault V2 {address} on {chain.name}"
        vault = fetch_v2_config(chain, address)
        asset = require_key(vault, "asset", context)
        snapshot.asset_symbol = asset.get("symbol") or ""
        snapshot.asset_decimals = asset.get("decimals")
        snapshot.owner = _checksum_or_empty(require_key(vault, "owner", context))
        snapshot.curator = _checksum_or_empty(require_key(vault, "curator", context))
    with reads.guard("total assets"):
        snapshot.total_assets = require_int(fetch_v2_state(chain, address), "total_assets", f"state of {address}")
    with reads.guard("sentinels"):
        snapshot.sentinels = _fetch_role_set(chain, address, "sentinels")
    with reads.guard("allocators"):
        snapshot.allocators = _fetch_role_set(chain, address, "allocators")
    _load_adapters(snapshot, reads)
    snapshot.read_failures = reads.failures
    return snapshot


def _read_vault(target: tuple[Chain, VaultConfig]) -> tuple[V2GovernanceSnapshot, Dict[str, set[int]] | None]:
    """Fetch one vault's snapshot and its pending submissions, or None when they are unknown."""
    chain, config = target
    snapshot = _fetch_snapshot(chain, config)
    if snapshot.pending_error:
        return snapshot, None
    try:
        return snapshot, _fetch_pending_submissions(chain, snapshot.address)
    except MorphoApiError as e:
        snapshot.pending_error = str(e)
        return snapshot, None


def fetch_governance_snapshots() -> Dict[Chain, List[V2GovernanceSnapshot]]:
    """Fetch governance state for every vault in ``VAULTS_V2_BY_CHAIN``, reading the vaults in parallel.

    Pending calldata is filled in from receipts for vaults with pending submissions.
    A vault whose pending operations cannot be verified keeps an empty list and a
    ``pending_error``, and any other part that cannot be read stays None and is named
    in ``read_failures``, so the vault's other diffs still run.

    Returns:
        Snapshots per configured chain, in configuration order.
    """
    result: Dict[Chain, List[V2GovernanceSnapshot]] = {chain: [] for chain in VAULTS_V2_BY_CHAIN}
    submissions_by_chain: Dict[Chain, Dict[str, Dict[str, set[int]]]] = defaultdict(dict)
    snapshots_by_addr: Dict[tuple[Chain, str], V2GovernanceSnapshot] = {}

    for read in read_parallel(_read_vault, iter_vaults(VAULTS_V2_BY_CHAIN)):
        snapshot, submissions = read.result()
        result[snapshot.chain].append(snapshot)
        address = snapshot.address.lower()
        snapshots_by_addr[(snapshot.chain, address)] = snapshot
        if submissions is not None:
            submissions_by_chain[snapshot.chain][address] = submissions

    for chain, submissions in submissions_by_chain.items():
        try:
            pending_by_vault, errors = _read_pending_configs(chain, submissions)
        except Exception as e:  # noqa: BLE001 - an RPC failure skips only this chain's pending diffs
            logger.exception("Failed to verify pending V2 operations on %s", chain.name)
            errors = {address: f"{type(e).__name__}: {e}" for address, txs in submissions.items() if txs}
            pending_by_vault = {}
        for address, configs in pending_by_vault.items():
            snapshots_by_addr[(chain, address)].pending_configs = configs
        for address, error in errors.items():
            snapshots_by_addr[(chain, address)].pending_error = error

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
        "Submit",
        {"data": "0x" + pc.data.hex(), "executableAt": pc.valid_at},
        pc.tx_hash,
        lines=lines,
        submitted_block=pc.submitted_block,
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
    """Buffer a section for a pending operation that is no longer pending.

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
    """Diff every pending operation and detect the ones that are no longer pending."""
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


def diff_single_role(snapshot: V2GovernanceSnapshot, role: str, current: str | None, diff: VaultDiff) -> None:
    """Alert HIGH when ``role`` (owner/curator) differs from the cached holder; the first run seeds silently.

    ``None`` means the holder could not be read: nothing is alerted and the cache is kept.
    """
    if current is None:
        return
    cache_key = morpho_key(snapshot.address.lower(), role, ROLE_TYPE)
    last = _read_str(cache_key)
    cur_lc = current.lower()
    if last and last != cur_lc:
        _alert_role_change(role, last, current, diff)
    diff.defer(_write, cache_key, cur_lc)


def diff_set(snapshot: V2GovernanceSnapshot, set_name: str, current: List[str] | None, diff: VaultDiff) -> None:
    """Alert LOW on members added to or removed from ``set_name`` since the cached set; the first run seeds silently.

    ``None`` means the set could not be read: nothing is alerted and the cache is kept.
    """
    if current is None:
        return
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
    midnight_states: List[MidnightAdapterState] | None = None,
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
    ``midnight_states`` are the same for the vault's Midnight adapters.
    """
    # The lock keeps the live consumer from alerting the same change in between.
    with governance_lock(snapshot.address):
        diff = VaultDiff()
        if not snapshot.pending_error:
            # An unverified pending list would report every cached operation as resolved.
            _diff_pending(snapshot, diff)
        diff_single_role(snapshot, "owner", snapshot.owner, diff)
        diff_single_role(snapshot, "curator", snapshot.curator, diff)
        diff_set(snapshot, "sentinels", snapshot.sentinels, diff)
        diff_set(snapshot, "allocators", snapshot.allocators, diff)
        diff_set(snapshot, "adapters", snapshot.adapters, diff)
        for state in adapter_states or []:
            adapter_timelocks_v2.diff_adapter(snapshot.chain, snapshot.total_assets, state, diff)
        for midnight_state in midnight_states or []:
            midnight_adapter_timelocks_v2.diff_adapter(
                snapshot.chain,
                snapshot.total_assets,
                snapshot.asset_decimals,
                snapshot.asset_symbol or None,
                midnight_state,
                diff,
            )
        send_vault_alerts(vault_header(snapshot), diff.alerts, PROTOCOL)
        diff.commit()
        record_daily_findings(snapshot.chain, snapshot.address, diff.alerts)


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


def main() -> None:
    """Pull governance snapshots from the Morpho API and alert on diffs vs. the cache."""
    logger.info("Checking Morpho V2 governance...")
    failures = FailureLog()
    for chain, vaults in fetch_governance_snapshots().items():
        for vault in vaults:
            label = f"{vault.name} on {chain.name}"
            for failure in vault.read_failures:
                failures.record(label, failure)
            if vault.pending_error:
                failures.record(f"{vault.name} pending operations on {chain.name}", vault.pending_error)
            adapter_states: List[AdapterTimelockState] | None = None
            # A failed read still runs the snapshot diff; the adapter cache is left untouched until one succeeds.
            with failures.guard(f"{vault.name} adapters on {chain.name}"):
                adapter_states = adapter_timelocks_v2.load_adapter_states(vault.chain, vault.market_v1_adapters)
            midnight_states: List[MidnightAdapterState] | None = None
            with failures.guard(f"{vault.name} Midnight adapters on {chain.name}"):
                midnight_states = midnight_adapter_timelocks_v2.load_adapter_states(
                    vault.chain, vault.midnight_adapters
                )
            with failures.guard(label):
                diff_and_alert(vault, adapter_states, midnight_states)

    failures.failures.extend(take_metadata_failures())
    failures.raise_if_any("Failed Morpho Vault V2 governance checks", MorphoV2MonitoringError)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
