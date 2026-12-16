"""Deliver indexed InfiniFi risk events using the continuous subscriber's durable inbox."""

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from eth_utils import keccak, to_checksum_address
from web3.logs import DISCARD

from protocols.infinifi import access, custody, junior, l2_vaults, losses
from protocols.infinifi.common import (
    ACCOUNTING,
    CORE,
    EMERGENCY_WITHDRAWAL,
    IUSD,
    LOCKING_CONTROLLER,
    SIUSD,
    UNWINDING_MODULE,
    WAD,
    address_link,
    deliver_with_fallback,
    live_event_cutover_block,
    token_amount,
    tx_link,
    view,
)
from protocols.infinifi.indexed import indexed_log
from utils.alert import Alert, AlertSeverity, send_alert
from utils.chains import Chain
from utils.logger import get_logger
from utils.subscriber.inbox import EventInbox
from utils.subscriber.worker import backoff_delay
from utils.telegram import ERROR_CHANNEL, error_channel_configured, send_telegram_message
from utils.web3_wrapper import ChainManager, Web3Client

logger = get_logger("infinifi.live_risk")

DELIVERY_MODES = ("observe", "shadow", "production")
_BASELINE_KEY = "live_baseline_at"
HEALTH_KEY = "live_risk_consumer"
_PRICE_TOPIC = keccak(text="PriceSet(uint256,uint256)")
_CHAIN_ABI = [view("chainId", ["uint256"])]
_CORRECTION_WINDOW = 24 * 3600
_POLL_INTERVAL = 5

_SCHEMA = """
CREATE TABLE IF NOT EXISTS infinifi_live_decisions (
  block_hash TEXT NOT NULL,
  transaction_hash TEXT NOT NULL,
  event_group TEXT NOT NULL,
  mode TEXT NOT NULL,
  event_id TEXT NOT NULL,
  decided_at REAL NOT NULL,
  sent INTEGER NOT NULL,
  corrected INTEGER NOT NULL DEFAULT 0,
  channel TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (block_hash, transaction_hash, event_group, mode)
)
"""
# Telegram channel that took the alert, so a reorg correction reaches the same chat.
# Empty means the InfiniFi group. Added to inboxes created before the column existed.
_CHANNEL_MIGRATION = "ALTER TABLE infinifi_live_decisions ADD COLUMN channel TEXT NOT NULL DEFAULT ''"

# Loss waterfall legs share a transaction-level alert. Every router event that
# describes a transaction shares one too, keyed per router so one router's movement
# does not close another's decision, and so a redemption that emits CallSuccess and
# TokensWithdrawn together yields a single summary instead of three pages.
_WATERFALL_EVENTS = frozenset({"LossesApplied", "CriticalLoss", "VaultLoss", "PriceSet"})
_WATERFALL_SQL = ", ".join(f"'{name}'" for name in sorted(_WATERFALL_EVENTS))
_ROUTER_SQL = ", ".join(f"'{name}'" for name in sorted(custody.TRANSACTION_EVENTS))
_EVENT_GROUP = (
    f"CASE WHEN e.event_name IN ({_WATERFALL_SQL}) "
    f"THEN 'waterfall' WHEN e.event_name IN ({_ROUTER_SQL}) "
    "THEN 'router:' || lower(json_extract(e.payload_json, '$.contractAddress')) ELSE e.event_id END"
)
_ACCESS_EVENTS = {
    "RoleGranted": ((CORE,), access._ROLE_ABI),
    "RoleRevoked": ((CORE,), access._ROLE_ABI),
    "Paused": (access.WITHDRAWAL_PAUSE_CONTRACTS, access._PAUSE_ABI),
    "Unpaused": (access.WITHDRAWAL_PAUSE_CONTRACTS, access._PAUSE_ABI),
    "EmergencyWithdraw": ((EMERGENCY_WITHDRAWAL,), access._EMERGENCY_ABI),
}
_ALERT_EVENTS = (
    frozenset(_ACCESS_EVENTS)
    | frozenset(custody.CASH_EVENTS)
    | _WATERFALL_EVENTS
    | {"PortalUpdate", "UnwindingStarted"}
)
_INCLUSION_NOTE = "Observed at block inclusion. Finality pending."
_AlertSource = Callable[[dict[str, Any]], Alert | None]
_Publisher = Callable[[Alert, str], bool]


def _outland_message(client: Web3Client, receipt: Any, event: dict[str, Any]) -> str | None:
    """Evaluate the booked change and confirm the emitter was a registered vault."""
    address = to_checksum_address(event["contractAddress"])
    block = int(event["blockNumber"])
    contract = client.get_contract(address, l2_vaults._VAULT_ABI)
    logs = contract.events.PortalUpdate().process_receipt(receipt, errors=DISCARD)
    log = next(
        (
            log
            for log in logs
            if int(log["logIndex"]) == int(event["logIndex"]) and log["address"].lower() == address.lower()
        ),
        None,
    )
    if log is None:
        raise ValueError("RPC receipt does not contain the indexed PortalUpdate")
    args = log["args"]
    update = l2_vaults.VaultUpdate(
        int(args["timestamp"]),
        token_amount(int(args["oldAssets"]), 18),
        token_amount(int(args["newAssets"]), 18),
        event["transactionHash"],
    )
    vault = client.get_contract(address, _CHAIN_ABI)
    chain_id = int(vault.functions.chainId().call(block_identifier=block))
    hub = client.get_contract(l2_vaults.PORTAL_HUB, l2_vaults._HUB_ABI)
    registered = hub.functions.getVault(chain_id).call(block_identifier=block)
    if registered.lower() != address.lower():
        return None
    report = l2_vaults.VaultReport(chain_id, address, update.value, update.timestamp)
    return l2_vaults.drop_message(report, update) or l2_vaults.inflate_message(report, update)


def _waterfall_messages(client: Web3Client, receipt: Any, event: dict[str, Any]) -> list[str]:
    """Decode all waterfall legs in one canonical transaction, even if Envio split the snapshot."""
    messages = []
    for address, abi, name in (
        (LOCKING_CONTROLLER, losses._LOCK_ABI, "LossesApplied"),
        (UNWINDING_MODULE, losses._UNWIND_ABI, "CriticalLoss"),
        (SIUSD, losses._SIUSD_ABI, "VaultLoss"),
    ):
        contract = client.get_contract(address, abi)
        logs = getattr(contract.events, name)().process_receipt(receipt, errors=DISCARD)
        for log in logs:
            if log["address"].lower() == address.lower() and (message := losses.loss_alert(address, log)):
                messages.append(message)
    if any(entry["topics"] and bytes(entry["topics"][0]) == _PRICE_TOPIC for entry in receipt["logs"]):
        accounting = client.get_contract(ACCOUNTING, losses._ACCOUNTING_ABI)
        oracle = accounting.functions.oracle(IUSD).call(block_identifier=int(event["blockNumber"]))
        contract = client.get_contract(oracle, losses._ORACLE_ABI)
        logs = contract.events.PriceSet().process_receipt(receipt, errors=DISCARD)
        prices = [int(log["args"]["price"]) for log in logs if log["address"].lower() == oracle.lower()]
        if prices and prices[-1] < WAD:
            messages.append(
                "🚨 *Infinifi iUSD Oracle Below Par*\n\n"
                f"The active iUSD oracle set its price to {losses._pps(prices[-1])}.\n"
                f"Oracle: {address_link(oracle)}\nTransaction: {tx_link(event['transactionHash'])}"
            )
    return messages


def build_risk_alert(event: dict[str, Any]) -> Alert | None:
    """Check receipt provenance and render an inclusion-time alert with dispatch disabled.

    A pause, cash movement, or other indexed log in a loss transaction keeps its
    own alert. It does not rebuild the waterfall page.
    """
    name = event["eventName"]
    if name not in _ALERT_EVENTS:
        return None
    address = to_checksum_address(event["contractAddress"])
    access_source = _ACCESS_EVENTS.get(name)
    if access_source and address not in access_source[0]:
        return None
    client = ChainManager.get_client(Chain.MAINNET)
    receipt = client.eth.get_transaction_receipt(event["transactionHash"])
    if bytes(receipt["blockHash"]).hex() != event["blockHash"].lower().removeprefix("0x"):
        raise ValueError("RPC and Envio disagree on the transaction block hash")

    if access_source:
        log = indexed_log(client, receipt, event, access_source[1])
        if alert := access.build_access_alert(client, address, log):
            return Alert(alert.severity, f"{alert.message}\n\n{_INCLUSION_NOTE}", "infinifi", dispatch=False)
        return None
    if name in custody.CASH_EVENTS:
        log = indexed_log(client, receipt, event, custody.ESCROW_ABI)
        if alert := custody.build_custody_alert(client, address, log, receipt):
            return replace(alert, message=f"{alert.message}\n\n{_INCLUSION_NOTE}", dispatch=False)
        return None
    if name == "UnwindingStarted":
        if address != UNWINDING_MODULE:
            return None
        log = indexed_log(client, receipt, event, junior._UNWIND_ABI)
        message = junior.live_unwind_message(client, event, log)
        severity = AlertSeverity.HIGH
    elif name == "PortalUpdate":
        message = _outland_message(client, receipt, event)
        severity = AlertSeverity.MEDIUM
    elif name in _WATERFALL_EVENTS:
        message = "\n\n".join(_waterfall_messages(client, receipt, event))
        severity = AlertSeverity.CRITICAL
    else:
        return None
    if not message:
        return None
    return Alert(severity, f"{message}\n\n{_INCLUSION_NOTE}", "infinifi", dispatch=False)


def _publish(alert: Alert, mode: str) -> bool:
    """Use the InfiniFi channel in production and the internal errors chat in shadow."""
    if mode == "production":
        return send_alert(alert)
    return send_telegram_message(
        f"[infinifi-live-shadow] {alert.severity.value}\n\n{alert.message}",
        ERROR_CHANNEL,
        True,
        plain_text=True,
        source="infinifi_live_shadow",
        origin_protocol="yearn-internal",
        channel=ERROR_CHANNEL,
    )


class LiveRiskConsumer:
    """Process durable event rows off the ingestion loop and retry skipped or failed deliveries."""

    def __init__(
        self,
        inbox: EventInbox,
        mode: str,
        build: _AlertSource = build_risk_alert,
        publish: _Publisher = _publish,
        now: Callable[[], float] = time.time,
    ) -> None:
        """Attach decisions to this inbox and select the delivery boundary."""
        if mode not in DELIVERY_MODES:
            raise ValueError(f"Unknown InfiniFi live delivery mode: {mode}")
        self.inbox = inbox
        self.mode = mode
        self.cutover = live_event_cutover_block() if mode == "production" else None
        if mode == "production" and self.cutover is None:
            raise ValueError("InfiniFi production delivery requires a cutover block")
        if mode == "shadow" and not error_channel_configured():
            logger.warning("InfiniFi live shadow needs the internal errors chat. Using observe mode.")
            self.mode = "observe"
        self.build = build
        self.publish = publish
        self.now = now
        self._wake = asyncio.Event()
        self._retry: dict[tuple[str, str, str], tuple[int, float]] = {}
        self.baseline = int(now())
        self._health_at = 0.0
        self._events = inbox.stream.table("events")
        with self.inbox._connect(write=True) as conn:
            conn.execute(_SCHEMA)
            columns = {column["name"] for column in conn.execute("PRAGMA table_info(infinifi_live_decisions)")}
            if "channel" not in columns:
                conn.execute(_CHANNEL_MIGRATION)
            status = inbox.stream.table("status")
            conn.execute(
                f"INSERT OR IGNORE INTO {status} (key, value, updated_at) VALUES (?, ?, ?)",
                (_BASELINE_KEY, str(self.baseline), now()),
            )
            self.baseline = int(
                conn.execute(f"SELECT value FROM {status} WHERE key = ?", (_BASELINE_KEY,)).fetchone()[0]
            )

    def wake(self) -> None:
        """Wake after the worker persists new inbox rows."""
        self._wake.set()

    async def run(self) -> None:
        """Evaluate and send independently of the WebSocket and reconciliation loops."""
        while True:
            self._wake.clear()
            try:
                await asyncio.to_thread(self.process_once)
            except Exception:
                logger.exception("InfiniFi live event processing failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=_POLL_INTERVAL)
            except TimeoutError:
                pass

    def _pending(self) -> list[sqlite3.Row]:
        """Return active rows whose delivery or decision has yet to complete."""
        with self.inbox._connect() as conn:
            return conn.execute(
                f"""
                SELECT e.*, {_EVENT_GROUP} AS event_group FROM {self._events} e
                WHERE e.status = 'active'
                  AND {("e.block_number" if self.cutover else "e.block_timestamp")} >= ?
                  AND NOT EXISTS (
                    SELECT 1 FROM infinifi_live_decisions d
                    WHERE d.block_hash = e.block_hash AND d.transaction_hash = e.transaction_hash
                      AND d.event_group = ({_EVENT_GROUP}) AND d.mode = ? AND d.corrected = 0
                  )
                ORDER BY e.block_number, e.log_index
                LIMIT 200
                """,
                (self.cutover or self.baseline, self.mode),
            ).fetchall()

    def process_once(self) -> int:
        """Persist decisions only after any required delivery succeeds."""
        decided = 0
        seen: set[tuple[str, str, str]] = set()
        for row in self._pending():
            key = (row["block_hash"], row["transaction_hash"], row["event_group"])
            if key in seen:
                continue
            seen.add(key)
            failures, retry_at = self._retry.get(key, (0, 0.0))
            if self.now() < retry_at:
                continue
            try:
                alert = self.build(json.loads(row["payload_json"]))
                sent = alert is not None and self.mode != "observe"
                delivered = self._deliver(alert) if sent and alert else None
                if sent and delivered is None:
                    raise RuntimeError("Telegram skipped the InfiniFi live alert")
                channel = delivered.channel if delivered else ""
                with self.inbox._connect(write=True) as conn:
                    conn.execute(
                        """
                        INSERT INTO infinifi_live_decisions
                            (block_hash, transaction_hash, event_group, mode, event_id, decided_at, sent, channel)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(block_hash, transaction_hash, event_group, mode) DO UPDATE SET
                            event_id = excluded.event_id, decided_at = excluded.decided_at,
                            sent = excluded.sent, corrected = 0, channel = excluded.channel
                        """,
                        (*key, self.mode, row["event_id"], self.now(), int(sent), channel),
                    )
                self._retry.pop(key, None)
                decided += 1
            except Exception as error:
                delay = backoff_delay(failures + 1, _POLL_INTERVAL, 300.0)
                self._retry[key] = (failures + 1, self.now() + delay)
                logger.warning("InfiniFi transaction %s retry in %.0fs: %s", row["transaction_hash"], delay, error)
        if self.mode == "production":
            self._correct_reorgs()
        if self.now() - self._health_at >= 30:
            oldest = min((row["first_seen_at"] for row in self._pending()), default=None)
            self.inbox.set_status(HEALTH_KEY, {"mode": self.mode, "oldest_pending_at": oldest}, self.now())
            self._health_at = self.now()
        return decided

    def _deliver(self, alert: Alert) -> Alert | None:
        """Publish in this mode and return the alert as delivered, or None when it was skipped.

        In production a dedicated chat that does not take the alert falls back to the
        InfiniFi group. Shadow delivery always goes to the errors chat, so it has no
        second destination to try.
        """
        if self.mode != "production":
            return alert if self.publish(alert, self.mode) else None
        return deliver_with_fallback(alert, lambda candidate: self.publish(candidate, self.mode))

    def _correct_reorgs(self) -> None:
        """Send a single correction, to the chat that took the alert, when its event is removed."""
        with self.inbox._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT d.* FROM infinifi_live_decisions d
                LEFT JOIN {self._events} e ON d.event_id = e.event_id
                WHERE d.mode = 'production' AND d.sent = 1 AND d.corrected = 0 AND d.decided_at >= ?
                  AND (e.event_id IS NULL OR e.status != 'active'
                       OR e.block_hash != d.block_hash OR e.transaction_hash != d.transaction_hash)
                """,
                (self.now() - _CORRECTION_WINDOW,),
            ).fetchall()
        for row in rows:
            key = (row["block_hash"], row["transaction_hash"], row["event_group"])
            failures, retry_at = self._retry.get(key, (0, 0.0))
            if self.now() < retry_at:
                continue
            text = (
                "⚠️ *InfiniFi live alert correction*\n\n"
                "A chain reorg removed the event behind the original alert.\n"
                f"Transaction: {tx_link(row['transaction_hash'])}"
            )
            try:
                correction = Alert(AlertSeverity.LOW, text, "infinifi", channel=row["channel"], dispatch=False)
                if self._deliver(correction) is None:
                    raise RuntimeError("Telegram skipped the InfiniFi reorg correction")
                with self.inbox._connect(write=True) as conn:
                    conn.execute(
                        "UPDATE infinifi_live_decisions SET corrected = 1 "
                        "WHERE block_hash = ? AND transaction_hash = ? AND event_group = ? AND mode = ?",
                        (row["block_hash"], row["transaction_hash"], row["event_group"], self.mode),
                    )
                self._retry.pop(key, None)
            except Exception as error:
                delay = backoff_delay(failures + 1, _POLL_INTERVAL, 300.0)
                self._retry[key] = (failures + 1, self.now() + delay)
                logger.warning("InfiniFi reorg correction retry in %.0fs: %s", delay, error)
