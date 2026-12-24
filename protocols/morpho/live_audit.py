"""Audit of the live Morpho governance path against the daily jobs (#449).

The live path re-reads on-chain state instead of rebuilding it from events, so
there is no event-derived state to compare with the daily snapshots. What can be
compared is the outcome: every daily alert that implies a specific indexed event
should have a live decision for that event. In production the live path commits
the daily cache first, so a daily alert for such an event means the live path
missed it; in shadow both paths alert, and the audit still reports any gap.

The daily jobs record each such finding in ``morpho_live_audit``, next to the
stream's inbox. The consumer then settles each one:

- ``matched``: the live path alerted the event, or evaluated it after the daily
  job had already alerted it (it was catching up after an outage).
- ``divergent``: no indexed event once reconciliation has passed the block the
  daily job read, or the live path decided earlier that there was nothing to alert.
- ``waiting``: the indexer has not reached that block, or the event is undecided.
  Indexer lag is never counted as agreement or as divergence.
- ``out_of_window``: the event may predate the stream following its vault, so the
  inbox cannot be expected to hold it.

A pending V2 operation can be reported long after its submission, so its finding
carries the submission time: the event is out of window only when it was submitted
before the vault's coverage started, and is looked up from that time on. Findings
without one must have their event within ``WINDOW_SECONDS``.

Coverage starts per vault: at the consumer's baseline for the vaults it followed
then, and at the consumer's next start for a vault added to ``config.py`` later,
because reconciliation resumes from the chain's checkpoint without reading the
new vault's history.

Guardian, sentinel, and allocator changes, resolutions, and reminders are
daily-only by design and carry no expectation, so they are never audited.
"""

import json
import os
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from protocols.morpho._alerts import LiveExpectation, VaultAlert
from protocols.morpho.governance_stream import MORPHO_GOVERNANCE_STREAM
from protocols.morpho.live_store import (
    OUTCOME_ALERTED,
    OUTCOME_HISTORICAL,
    LiveStore,
)
from utils.chains import Chain
from utils.logger import get_logger
from utils.paths import cache_path
from utils.subscriber.inbox import EventInbox
from utils.web3_wrapper import ChainManager

logger = get_logger("morpho.live_audit")

STATUS_WAITING = "waiting"
STATUS_MATCHED = "matched"
STATUS_DIVERGENT = "divergent"
STATUS_OUT_OF_WINDOW = "out_of_window"

AUDIT_LABEL = "morpho-live-audit"
# Inbox status key: when the stream started following each vault, by ``_coverage_key``.
COVERAGE_STATUS_KEY = "live_vault_coverage"
# How far back of a daily finding its event may lie when its submission time is
# unknown: the daily job runs once a day, so this tolerates two missed runs. Such
# findings this close to the start of the vault's coverage are out of window,
# because the event may predate it.
WINDOW_SECONDS = 3 * 24 * 60 * 60
# A finding still waiting after this long makes `health` fail.
WAITING_STALE_SECONDS = 24 * 60 * 60
# Divergent findings fail `health` for this long, so one is seen but does not fail it forever.
DIVERGENT_HEALTH_SECONDS = 7 * 24 * 60 * 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS morpho_live_audit (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_id       INTEGER NOT NULL,
    vault_address  TEXT NOT NULL,
    event_name     TEXT NOT NULL,
    expected_args  TEXT NOT NULL,
    observed_block INTEGER NOT NULL,
    observed_at    REAL NOT NULL,
    status         TEXT NOT NULL,
    detail         TEXT,
    resolved_at    REAL,
    notified_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_morpho_live_audit_status ON morpho_live_audit(status, id);
"""


class AuditStore(LiveStore):
    """The live store plus the daily findings waiting to be compared with its decisions."""

    def __init__(self, inbox: EventInbox) -> None:
        super().__init__(inbox)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def add_coverage(self, scope: dict[int, set[str]], baseline: float, now: float) -> None:
        """Record since when the stream follows each vault of ``scope``, keeping what is already recorded.

        The first call dates every vault to ``baseline``, later calls date new vaults to ``now``.

        Args:
            scope: Chain id to the vault addresses the stream follows.
            baseline: When the consumer first ran on this inbox.
            now: The consumer's start time.
        """
        known = self.coverage()
        coverage = {key: baseline if known is None else now for key in _scope_keys(scope)} | (known or {})
        if coverage != known:
            self.inbox.set_status(COVERAGE_STATUS_KEY, coverage, now)

    def drop_coverage(self, scope: dict[int, set[str]], now: float) -> int:
        """Forget vaults that left ``scope``, so their coverage starts over if they return.

        Their open findings are closed as out of window, because the stream can no
        longer confirm them. Call ``resolve_findings`` first, to settle what the inbox
        already answers.

        Returns:
            The number of findings closed.
        """
        known = self.coverage() or {}
        removed = known.keys() - _scope_keys(scope)
        if not removed:
            return 0
        closed = 0
        for finding in self.open_findings():
            if _coverage_key(finding["chain_id"], finding["vault_address"]) in removed:
                self.settle(finding["id"], STATUS_OUT_OF_WINDOW, "the stream stopped following this vault", now)
                closed += 1
        # Last, so a failure above keeps the coverage for the retry.
        self.inbox.set_status(COVERAGE_STATUS_KEY, {k: v for k, v in known.items() if k not in removed}, now)
        return closed

    def coverage(self) -> dict[str, float] | None:
        """Return when each vault's coverage started, or None before the consumer first recorded it."""
        stored: dict[str, float] | None = self.inbox.status().get(COVERAGE_STATUS_KEY, (None, 0.0))[0]
        return stored

    def add_findings(
        self,
        chain_id: int,
        vault: str,
        expected: list[LiveExpectation],
        block: int,
        now: float,
        block_times: dict[int | None, int] | None = None,
    ) -> None:
        """Record one finding per expected event, as waiting.

        Args:
            chain_id: The vault's chain.
            vault: The vault.
            expected: The events the daily alerts imply.
            block: Block the daily job read at.
            now: When the daily job reported them.
            block_times: Timestamps of the expectations' submission blocks, where known.
        """
        times = block_times or {}
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO morpho_live_audit (
                    chain_id, vault_address, event_name, expected_args, observed_block, observed_at, status
                ) VALUES (
                    :chain_id, :vault_address, :event_name, :expected_args, :observed_block, :observed_at, :status
                )
                """,
                [
                    {
                        "chain_id": chain_id,
                        "vault_address": vault.lower(),
                        "event_name": expectation.event,
                        "expected_args": _expectation_json(expectation, times.get(expectation.submitted_block)),
                        "observed_block": block,
                        "observed_at": now,
                        "status": STATUS_WAITING,
                    }
                    for expectation in expected
                ],
            )

    def open_findings(self) -> list[sqlite3.Row]:
        """Return findings not settled yet, oldest first."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM morpho_live_audit WHERE status = ? ORDER BY id", (STATUS_WAITING,)
            ).fetchall()

    def events_with_decisions(self, finding: sqlite3.Row, since: int) -> list[sqlite3.Row]:
        """Return the finding's candidate active events from ``since`` on, newest first, with any decision."""
        with self._connect() as conn:
            return conn.execute(
                f"""
                SELECT e.payload_json, d.outcome, d.reason, d.decided_at
                FROM {self._events} e
                LEFT JOIN morpho_live_decisions d ON d.event_id = e.event_id AND d.revision = e.revision
                WHERE e.chain_id = :chain_id AND lower(e.contract_address) = :vault_address
                  AND e.event_name = :event_name AND e.status = 'active'
                  AND e.block_timestamp >= :since AND e.block_number <= :observed_block
                ORDER BY e.block_number DESC, e.log_index DESC
                """,
                {
                    "chain_id": finding["chain_id"],
                    "vault_address": finding["vault_address"],
                    "event_name": finding["event_name"],
                    "since": since,
                    "observed_block": finding["observed_block"],
                },
            ).fetchall()

    def settle(self, finding_id: int, status: str, detail: str, now: float) -> None:
        """Record a finding's verdict."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE morpho_live_audit
                SET status = :status, detail = :detail, resolved_at = :resolved_at
                WHERE id = :finding_id
                """,
                {"status": status, "detail": detail, "resolved_at": now, "finding_id": finding_id},
            )

    def unnotified_divergent(self) -> list[sqlite3.Row]:
        """Return divergent findings nobody has been told about yet."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM morpho_live_audit WHERE status = ? AND notified_at IS NULL ORDER BY id",
                (STATUS_DIVERGENT,),
            ).fetchall()

    def mark_notified(self, finding_id: int, now: float) -> None:
        """Record that a divergent finding's notice went out."""
        with self._connect() as conn:
            conn.execute("UPDATE morpho_live_audit SET notified_at = ? WHERE id = ?", (now, finding_id))

    def findings_since(self, since: float) -> list[sqlite3.Row]:
        """Return findings observed at or after ``since``, oldest first."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM morpho_live_audit WHERE observed_at >= ? ORDER BY id", (since,)
            ).fetchall()


def record_daily_findings(
    chain: Chain,
    vault_address: str,
    alerts: list[VaultAlert],
    observed_block: int | None = None,
    now: Callable[[], float] = time.time,
) -> None:
    """Record the indexed events a daily job's alerts imply, for the audit to settle.

    Best effort: the alerts are already sent, so a failure here is logged and never
    reaches the daily job. Nothing is recorded when the Morpho stream has no inbox.

    Args:
        chain: The vault's chain.
        vault_address: The vault.
        alerts: The sections the daily job just sent.
        observed_block: Block the job read at; the chain head is read when omitted.
        now: Clock.
    """
    expected = [expectation for alert in alerts for expectation in alert.expected]
    if not expected:
        return
    try:
        path = cache_path(MORPHO_GOVERNANCE_STREAM.db_filename)
        if not os.path.exists(path):
            return
        block = int(ChainManager.get_client(chain).eth.block_number) if observed_block is None else observed_block
        AuditStore(EventInbox(MORPHO_GOVERNANCE_STREAM, path)).add_findings(
            chain.chain_id, vault_address, expected, block, now(), _submission_times(chain, expected)
        )
    except Exception:  # noqa: BLE001 - the audit must never fail a daily job that already alerted
        logger.warning("could not record daily findings for %s on %s", vault_address, chain.name, exc_info=True)


def _submission_times(chain: Chain, expected: list[LiveExpectation]) -> dict[int | None, int]:
    """Return the timestamps of the blocks the expected events were submitted in.

    A failed read returns none: the findings are still recorded, and are then judged
    by ``WINDOW_SECONDS`` like those that never had a submission block.
    """
    blocks = sorted({e.submitted_block for e in expected if e.submitted_block is not None})
    if not blocks:
        return {}
    try:
        client = ChainManager.get_client(chain)
        with client.batch_requests() as batch:
            for block in blocks:
                batch.add(client.eth.get_block(block))
            headers = client.execute_batch(batch)
        return {block: int(header["timestamp"]) for block, header in zip(blocks, headers, strict=True)}
    except Exception:  # noqa: BLE001 - a finding without its submission time is better than none
        logger.warning("could not read submission times on %s", chain.name, exc_info=True)
        return {}


def _coverage_key(chain_id: int, vault: str) -> str:
    """Return the vault's key in the stored coverage."""
    return f"{chain_id}:{vault.lower()}"


def _scope_keys(scope: dict[int, set[str]]) -> set[str]:
    """Return the coverage key of every vault in ``scope``."""
    return {_coverage_key(chain_id, vault) for chain_id, vaults in scope.items() for vault in vaults}


def _expectation_json(expected: LiveExpectation, submitted_at: int | None) -> str:
    """Persist the expected arguments, optional exact transaction, and submission time when known."""
    stored: dict[str, Any] = {"args": expected.args, "transaction_hash": expected.transaction_hash}
    if submitted_at is not None:
        stored["submitted_at"] = submitted_at
    return json.dumps(stored, default=str)


def _matches(payload_json: str, expected: LiveExpectation) -> bool:
    """True when the stored event carries every expected argument."""
    try:
        payload = json.loads(payload_json)
        args = json.loads(payload.get("argsJson") or "{}")
    except TypeError, ValueError:
        return False
    return isinstance(args, dict) and expected.matches(payload["eventName"], args, payload.get("transactionHash", ""))


def _verdict(
    store: AuditStore, finding: sqlite3.Row, covered_since: float | None, reconciled_to: int | None, now: float
) -> tuple[str, str] | None:
    """Return ``(status, detail)`` for a finding, or None while it must keep waiting."""
    if covered_since is None:
        # A daily job can see a new vault before the subscriber restarts with it.
        if now - finding["observed_at"] <= WAITING_STALE_SECONDS:
            return None
        return STATUS_DIVERGENT, "the stream does not follow this vault"
    stored = json.loads(finding["expected_args"])
    submitted_at = stored.get("submitted_at")
    since = int(finding["observed_at"] - WINDOW_SECONDS)
    if submitted_at is None:
        if finding["observed_at"] < covered_since + WINDOW_SECONDS:
            return STATUS_OUT_OF_WINDOW, "the event may predate the stream following this vault"
    elif submitted_at < int(covered_since):  # block timestamps are whole seconds
        return STATUS_OUT_OF_WINDOW, "the event was submitted before the stream followed this vault"
    else:
        since = min(since, submitted_at)
    if reconciled_to is None or reconciled_to < finding["observed_block"]:
        return None
    # Earlier findings stored only the argument dictionary.
    expected = LiveExpectation(finding["event_name"], stored.get("args", stored), stored.get("transaction_hash", ""))
    newest = next(
        (row for row in store.events_with_decisions(finding, since) if _matches(row["payload_json"], expected)), None
    )
    if newest is None:
        return STATUS_DIVERGENT, f"no indexed event through block {finding['observed_block']}"
    if newest["outcome"] == OUTCOME_ALERTED:
        return STATUS_MATCHED, "the live path alerted this event"
    if newest["outcome"] is None:
        return None
    if newest["outcome"] == OUTCOME_HISTORICAL:
        return STATUS_OUT_OF_WINDOW, "the event predates the live baseline"
    if newest["decided_at"] >= finding["observed_at"]:
        return STATUS_MATCHED, "the live path evaluated it after the daily job alerted"
    return STATUS_DIVERGENT, f"the live path decided not to alert: {newest['reason']}"


def resolve_findings(store: AuditStore, now: float) -> int:
    """Settle every open finding that can be settled; return how many were."""
    coverage = store.coverage()
    if coverage is None:
        return 0
    reconciled = {checkpoint.chain_id: checkpoint.block_number for checkpoint in store.inbox.checkpoints()}
    settled = 0
    for finding in store.open_findings():
        chain_id = finding["chain_id"]
        covered_since = coverage.get(_coverage_key(chain_id, finding["vault_address"]))
        verdict = _verdict(store, finding, covered_since, reconciled.get(chain_id), now)
        if verdict is not None:
            store.settle(finding["id"], verdict[0], verdict[1], now)
            settled += 1
    return settled


def divergence_text(finding: sqlite3.Row) -> str:
    """Render one divergent finding for logs and the internal errors chat."""
    chain = Chain.from_chain_id(finding["chain_id"])
    vault = finding["vault_address"]
    link = f"{chain.explorer_url}/address/{vault}" if chain.explorer_url else vault
    return (
        f"[{AUDIT_LABEL}] a daily Morpho alert has no matching live alert\n"
        f"Chain: {chain.name}\n"
        f"Vault: {link}\n"
        f"Event: {finding['event_name']} {finding['expected_args']}\n"
        f"Daily job read block {finding['observed_block']}\n"
        f"Detail: {finding['detail']}"
    )


def notify_divergences(store: AuditStore, notify: Callable[[str], None], now: float) -> int:
    """Report each new divergence once.

    A failing ``notify`` raises and leaves that finding, and the later ones, for the
    next pass.
    """
    sent = 0
    for finding in store.unnotified_divergent():
        text = divergence_text(finding)
        logger.warning("%s", text)
        notify(text)
        store.mark_notified(finding["id"], now)
        sent += 1
    return sent


def audit_health(store: AuditStore, now: float) -> list[str]:
    """Return audit problems: recent divergences, or findings stuck waiting."""
    findings = store.findings_since(now - DIVERGENT_HEALTH_SECONDS)
    problems = []
    divergent = sum(1 for row in findings if row["status"] == STATUS_DIVERGENT)
    if divergent:
        problems.append(f"audit: {divergent} divergent finding(s) in the last {DIVERGENT_HEALTH_SECONDS // 86400} days")
    stuck = sum(1 for row in store.open_findings() if now - row["observed_at"] > WAITING_STALE_SECONDS)
    if stuck:
        problems.append(f"audit: {stuck} finding(s) waiting for over {WAITING_STALE_SECONDS // 3600}h")
    return problems


def audit_summary(store: AuditStore, hours: float, now: float) -> str:
    """Summarize daily-versus-live findings observed in the last ``hours``."""
    findings = store.findings_since(now - hours * 3600)
    by_status: dict[str, int] = {}
    for row in findings:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    lines = [f"Daily vs live audit, last {hours:g}h", f"  findings: {len(findings)} {dict(sorted(by_status.items()))}"]
    for row in [r for r in findings if r["status"] == STATUS_DIVERGENT][-10:]:
        lines.append(f"  - chain {row['chain_id']} {row['vault_address']} {row['event_name']}: {row['detail']}")
    return "\n".join(lines)
