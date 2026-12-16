"""Regression tests for the InfiniFi live notification path."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from protocols.infinifi.common import SIUSD, WAD
from protocols.infinifi.live_risk import LiveRiskConsumer, _publish, _waterfall_messages, build_risk_alert
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM, infinifi_risk_scope
from protocols.timelock.event_subscriber import parse_streams
from utils.alert import Alert, AlertSeverity
from utils.subscriber.inbox import SOURCE_HTTP, SOURCE_WS, EventInbox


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


def test_router_custody_title_has_no_emoji_in_telegram(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the live custody notification high severity with a plain title."""
    event = _event(100, 4, "CallSuccess")
    client = MagicMock()
    client.eth.get_transaction_receipt.return_value = {"blockHash": bytes.fromhex(f"{100:064x}"), "logs": []}
    monkeypatch.setattr("protocols.infinifi.live_risk.ChainManager.get_client", lambda _chain: client)
    log = {"event": "CallSuccess", "blockNumber": 100, "transactionHash": b"\x01" * 32}
    monkeypatch.setattr("protocols.infinifi.live_risk.indexed_log", lambda *_args: log)
    monkeypatch.setattr("protocols.infinifi.escrow.router_movements", lambda *_args: ["Sent 600,000 USDC"])
    telegram = MagicMock(return_value=True)
    monkeypatch.setattr("utils.alert.send_telegram_message", telegram)

    alert = build_risk_alert(event)

    assert alert is not None
    assert _publish(alert, "production")
    message, channel, silent, _plain_text = telegram.call_args.args
    assert message.splitlines()[0] == "*Infinifi Escrow Router Custody*"
    assert message.endswith("Observed at block inclusion. Finality pending.")
    assert channel == "infinifi"
    assert silent is False
    assert telegram.call_args.kwargs["severity"] == "HIGH"


def test_live_custody_alert_goes_to_the_custody_group_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production delivery keeps the channel the escrow monitor chose."""
    monkeypatch.setenv("TELEGRAM_CHAT_ID_INFINIFI_CUSTODY", "-100123")
    client = MagicMock()
    client.eth.get_transaction_receipt.return_value = {"blockHash": bytes.fromhex(f"{100:064x}"), "logs": []}
    monkeypatch.setattr("protocols.infinifi.live_risk.ChainManager.get_client", lambda _chain: client)
    log = {"event": "CallSuccess", "blockNumber": 100, "transactionHash": b"\x01" * 32}
    monkeypatch.setattr("protocols.infinifi.live_risk.indexed_log", lambda *_args: log)
    monkeypatch.setattr("protocols.infinifi.escrow.router_movements", lambda *_args: ["Sent 600,000 USDC"])
    telegram = MagicMock(return_value=True)
    monkeypatch.setattr("utils.alert.send_telegram_message", telegram)

    alert = build_risk_alert(_event(100, 4, "CallSuccess"))

    assert alert is not None
    assert _publish(alert, "production")
    assert telegram.call_args.args[1] == "infinifi_custody"
    assert telegram.call_args.kwargs["channel"] == "infinifi_custody"
    # History stays under the protocol, so the public page still lists the alert.
    assert telegram.call_args.kwargs["origin_protocol"] == "infinifi"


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
