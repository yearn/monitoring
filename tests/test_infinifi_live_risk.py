"""Regression tests for the InfiniFi live notification path."""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from protocols.infinifi.common import SIUSD, WAD
from protocols.infinifi.live_risk import LiveRiskConsumer, _waterfall_messages, build_risk_alert
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM, infinifi_risk_scope
from protocols.timelock.event_subscriber import parse_streams
from utils.alert import Alert, AlertSeverity
from utils.subscriber.inbox import SOURCE_HTTP, SOURCE_WS, EventInbox
from utils.subscriber.notices import NoticeConfig, PilotNotices
from utils.subscriber.notifier import Notifier
from utils.subscriber.reconcile import ChainReconcileResult, ReconcileReport


def _event(block: int, index: int, name: str = "VaultLoss") -> dict:
    """Return one indexed event with shared block and transaction provenance."""
    return {
        "id": f"1_{block}_{index}",
        "chainId": 1,
        "blockNumber": block,
        "blockHash": f"0x{block:064x}",
        "blockTimestamp": 1000 + block,
        "logIndex": index,
        "eventName": name,
        "transactionHash": f"0x{block + 1:064x}",
        "scopeAddress": SIUSD,
        "contractAddress": SIUSD,
    }


def test_worker_uses_registered_envio_stream_scope() -> None:
    """The live risk stream can run alongside Morpho in the existing worker."""
    assert parse_streams("morpho,infinifi") == ["morpho", "infinifi"]
    assert SIUSD.lower() in infinifi_risk_scope().addresses[1]


@pytest.mark.parametrize("event_count", [1, 11])
def test_infinifi_suppresses_receipt_notices_but_keeps_diagnostics(tmp_path: Path, event_count: int) -> None:
    """First sightings stay quiet over both transports, while misses and failures are reported."""
    inbox = EventInbox(INFINIFI_RISK_STREAM, str(tmp_path / "inbox.db"))
    diagnostics, events, health = (MagicMock(spec=Notifier) for _ in range(3))
    notices = PilotNotices(
        diagnostics,
        inbox,
        infinifi_risk_scope().labels,
        NoticeConfig(reconcile_failures=1),
        now=lambda: 0.0,
        event_notifier=events,
        health_notifier=health,
    )
    ws_rows = [_event(100, i, "TotalAssetsUpdated") for i in range(event_count)]
    http_rows = [_event(101, i, "VaultLoss") for i in range(event_count)]
    ws_result = inbox.observe(ws_rows, SOURCE_WS, 1200.0)
    http_result = inbox.observe(http_rows, SOURCE_HTTP, 1200.0)

    asyncio.run(notices.new_events(SOURCE_WS, ws_result.new_ids))
    asyncio.run(
        notices.reconcile(
            ReconcileReport(
                started_at=0,
                chains=[ChainReconcileResult(chain_id=1, new=event_count, new_ids=list(http_result.new_ids))],
            ),
            ws_expected=True,
        )
    )

    events.post.assert_not_called()
    diagnostics.post.assert_called_once()
    assert diagnostics.post.call_args.args[0].startswith(f"⚠️ WS miss: HTTP reconciliation found {event_count} event(s)")
    assert len(inbox.events_since(0)) == 2 * event_count

    notices.snapshot_changes([ws_rows[0]["id"]])
    assert events.post.call_args.args[0].startswith("🔀 Indexed InfiniFi risk events changed")
    notices.ws_disconnected(0.0, "closed")
    notices.check_ws(300.0)
    notices.stall_changed(1, True, 100, 1000.0)
    asyncio.run(notices.reconcile(ReconcileReport(started_at=0, error="HTTP unavailable"), True))
    assert [call.args[0].split(" ", 1)[0] for call in health.post.call_args_list] == ["🔌", "🐢", "❌"]


def test_retry_restart_grouping_and_reorg(tmp_path: Path, monkeypatch) -> None:
    """Skipped delivery survives restart and each included transaction alerts once."""
    monkeypatch.setenv("INFINIFI_LIVE_DELIVERY", "production")
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    monkeypatch.setenv("INFINIFI_LIVE_FROM_BLOCK", "100")
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    inbox = EventInbox(INFINIFI_RISK_STREAM, str(tmp_path / "inbox.db"))
    now = 1200.0
    build = MagicMock(return_value=Alert(AlertSeverity.CRITICAL, "waterfall", "infinifi", dispatch=False))
    sender = MagicMock(side_effect=[False, True, True])

    def make() -> LiveRiskConsumer:
        return LiveRiskConsumer(inbox, "production", build, sender, now=lambda: now)

    older = _event(99, 0)
    first, second = _event(100, 1), _event(100, 2)
    consumer = make()
    inbox.observe([older, first], SOURCE_WS, now)

    assert consumer.process_once() == 0
    inbox.observe([first, second], SOURCE_HTTP, now)
    assert make().process_once() == 1
    assert consumer.process_once() == 0
    assert sender.call_count == 2

    inbox.mark_missing(1, 100, 100, set(), SOURCE_HTTP, now)
    assert make().process_once() == 0
    assert "correction" in sender.call_args.args[0].message
    assert sender.call_args.args[0].dispatch is False
    assert make().process_once() == 0
    assert sender.call_count == 3


def _production_consumer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build, sender) -> tuple:
    monkeypatch.setenv("INFINIFI_LIVE_DELIVERY", "production")
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    monkeypatch.setenv("INFINIFI_LIVE_FROM_BLOCK", "100")
    inbox = EventInbox(INFINIFI_RISK_STREAM, str(tmp_path / "inbox.db"))
    return inbox, LiveRiskConsumer(inbox, "production", build, sender, now=lambda: 1200.0)


@pytest.mark.parametrize(("name", "corrections"), [("VaultLoss", 1), ("CallSuccess", 0)])
def test_only_events_that_still_alert_get_a_reorg_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, corrections: int
) -> None:
    """Dropping escrows from the scope removes their stored rows, which is not a reorg."""
    sent: list[str] = []

    def sender(alert: Alert, _mode: str) -> bool:
        sent.append(alert.message.splitlines()[0])
        return True

    alert = Alert(AlertSeverity.HIGH, "original", "infinifi", dispatch=False)
    inbox, consumer = _production_consumer(tmp_path, monkeypatch, MagicMock(return_value=alert), sender)
    inbox.observe([_event(100, 1, name)], SOURCE_WS, 1200.0)
    assert consumer.process_once() == 1

    inbox.mark_missing(1, 100, 100, set(), SOURCE_HTTP, 1200.0)
    consumer.process_once()
    consumer.process_once()
    assert sent == ["original", *["⚠️ *InfiniFi live alert correction*"] * corrections]


def test_inbox_with_the_retired_channel_column_still_records_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production inboxes keep the column the custody chat added; inserts must not depend on it."""
    inbox, _ = _production_consumer(tmp_path, monkeypatch, MagicMock(), MagicMock())
    with inbox._connect(write=True) as conn:
        conn.execute("ALTER TABLE infinifi_live_decisions ADD COLUMN channel TEXT NOT NULL DEFAULT ''")
    alert = Alert(AlertSeverity.HIGH, "loss", "infinifi", dispatch=False)
    consumer = LiveRiskConsumer(
        inbox, "production", MagicMock(return_value=alert), MagicMock(return_value=True), now=lambda: 1200.0
    )
    inbox.observe([_event(100, 1)], SOURCE_WS, 1200.0)
    assert consumer.process_once() == 1
    assert consumer.process_once() == 0


def test_non_alert_event_is_not_a_waterfall(monkeypatch) -> None:
    """An indexed log outside the alert set must not read a receipt or page the waterfall."""

    def fail(_chain: object) -> None:
        raise AssertionError("receipt read")

    monkeypatch.setattr("protocols.infinifi.live_risk.ChainManager.get_client", fail)
    assert build_risk_alert(_event(100, 6, "UnwindingCanceled")) is None
    assert build_risk_alert(_event(100, 7, "TotalAssetsUpdated")) is None


def test_siusd_pause_is_not_replayed_as_the_loss_waterfall(monkeypatch) -> None:
    """A pause in a loss transaction keeps its own page and does not rebuild the waterfall."""
    client = MagicMock()
    client.eth.get_transaction_receipt.return_value = {"blockHash": bytes.fromhex(f"{100:064x}"), "logs": []}
    monkeypatch.setattr("protocols.infinifi.live_risk.ChainManager.get_client", lambda _chain: client)
    log = {
        "event": "Paused",
        "logIndex": 4,
        "address": SIUSD,
        "args": {"account": SIUSD},
        "transactionHash": bytes.fromhex("ab" * 32),
    }
    monkeypatch.setattr("protocols.infinifi.live_risk.indexed_log", lambda *_args: log)

    alert = build_risk_alert(_event(100, 4, "Paused"))

    assert alert is not None
    assert "siUSD Vault Withdrawals Paused" in alert.message
    assert "Loss" not in alert.message
    assert alert.dispatch is False
    client.get_contract.assert_not_called()


def test_waterfall_ignores_zero_vault_loss_and_checks_emitter() -> None:
    """The two receipt logs that matter produce one set of nonzero, verified details."""
    client = MagicMock()
    events = client.get_contract.return_value.events
    events.LossesApplied.return_value.process_receipt.return_value = []
    events.CriticalLoss.return_value.process_receipt.return_value = []

    def loss(address: str, amount: int) -> dict:
        return {
            "event": "VaultLoss",
            "address": address,
            "transactionHash": bytes(32),
            "args": {"assets": amount, "epoch": 0, "timestamp": 1100},
        }

    events.VaultLoss.return_value.process_receipt.return_value = [
        loss(SIUSD, 0),
        loss("0x" + "00" * 20, WAD),
        loss(SIUSD, 2 * WAD),
    ]
    (message,) = _waterfall_messages(client, {"logs": []}, _event(100, 0))
    assert "$2.00" in message
