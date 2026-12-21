from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from protocols.infinifi import access, common, escrow
from protocols.infinifi.access import role_hash, role_label, role_severity
from protocols.infinifi.common import CORE, GATEWAY, SIUSD
from protocols.infinifi.escrow import (
    STALE_SECONDS,
    price_breach,
    price_gap,
    stale_message,
)
from protocols.infinifi.junior import EscrowBook
from protocols.infinifi.live_risk import build_risk_alert
from protocols.infinifi.redemptions import queue_message
from utils.alert import Alert, AlertSeverity

ESCROW = "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E"
NOW = 1_700_000_000


def test_stale_book_boundary() -> None:
    assert stale_message(ESCROW, NOW - STALE_SECONDS, NOW, Decimal(1)) is None
    text = stale_message(ESCROW, NOW - STALE_SECONDS - 1, NOW, Decimal(1000))
    assert text is not None
    assert "48h" in text
    assert "$1,000.00" in text


def test_issuer_gap_directions() -> None:
    assert price_gap(Decimal(105), Decimal(100)) == Decimal("0.05")
    assert price_gap(Decimal(1), Decimal(0)) is None
    assert price_breach(Decimal("0.05"), Decimal("0.05"), one_sided=True) is False
    assert price_breach(Decimal("0.051"), Decimal("0.05"), one_sided=True) is True
    assert price_breach(Decimal("-0.06"), Decimal("0.05"), one_sided=True) is False
    assert price_breach(Decimal("-0.021"), Decimal("0.02"), one_sided=False) is True
    assert price_breach(Decimal("0.02"), Decimal("0.02"), one_sided=False) is False


def test_critical_roles_are_the_loss_path_roles() -> None:
    assert role_severity(role_hash("GOVERNOR")) == AlertSeverity.CRITICAL
    assert role_severity(role_hash("OUTLAND_KEEPER")) == AlertSeverity.CRITICAL
    assert role_severity(role_hash("RECEIPT_TOKEN_MINTER")) == AlertSeverity.CRITICAL
    assert role_severity(bytes(32)) == AlertSeverity.CRITICAL
    assert role_severity(role_hash("PAUSE")) == AlertSeverity.HIGH
    assert role_label(role_hash("FARM_SWAP_CALLER")) == "FARM_SWAP_CALLER"
    assert role_label(bytes(32)) == "DEFAULT_ADMIN_ROLE"


@pytest.mark.parametrize("event_name", ["RoleGranted", "RoleRevoked"])
def test_direct_role_changes_alert_but_timelocked_changes_are_skipped(event_name: str) -> None:
    log = {
        "event": event_name,
        "args": {"role": role_hash("PAUSE"), "account": ESCROW},
        "transactionHash": bytes.fromhex("ab" * 32),
    }
    for sender in access._TIMELOCK_ROLE_SENDERS:
        log["args"]["sender"] = sender.upper()
        assert access.build_access_alert(MagicMock(), CORE, log) is None

    log["args"]["sender"] = "0x80608f852D152024c0a2087b16939235fEc2400c"
    alert = access.build_access_alert(MagicMock(), CORE, log)
    assert alert is not None
    assert alert.severity == AlertSeverity.HIGH
    assert "PAUSE" in alert.message
    assert alert.dispatch is False


@pytest.mark.parametrize("event_name", ["RoleGranted", "RoleRevoked"])
def test_direct_infi_roles_are_skipped_but_iusd_roles_alert(event_name: str) -> None:
    log = {
        "event": event_name,
        "args": {"account": ESCROW, "sender": "0x80608f852D152024c0a2087b16939235fEc2400c", "role": bytes(32)},
        "transactionHash": bytes.fromhex("ab" * 32),
    }
    for role in ("GOVERNANCE_TOKEN_ADMIN", "GOVERNANCE_TOKEN_MINTER", "GOVERNANCE_TOKEN_BURNER"):
        log["args"]["role"] = role_hash(role)
        assert access.build_access_alert(MagicMock(), CORE, log) is None

    for role in ("RECEIPT_TOKEN_MINTER", "RECEIPT_TOKEN_BURNER"):
        log["args"]["role"] = role_hash(role)
        alert = access.build_access_alert(MagicMock(), CORE, log)
        assert alert is not None
        assert alert.severity == AlertSeverity.CRITICAL


@pytest.mark.parametrize("event_name", ["Paused", "Unpaused"])
def test_pause_alert_is_scoped_to_the_vault_and_gateway(event_name: str) -> None:
    log = {"event": event_name, "args": {"account": ESCROW}, "transactionHash": bytes.fromhex("ab" * 32)}
    for address, route in ((SIUSD, "siUSD Vault Withdrawals"), (GATEWAY, "Gateway siUSD Unstaking")):
        alert = access.build_access_alert(MagicMock(), address, log)
        assert alert is not None
        assert f"{route} {event_name}" in alert.message
        assert alert.dispatch is False

    assert access.build_access_alert(MagicMock(), ESCROW, log) is None
    assert build_risk_alert({"eventName": event_name, "contractAddress": ESCROW}) is None


def test_access_cursor_advances_only_after_every_log_is_handled(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, object] = {}
    monkeypatch.setattr(access, "get_last_value_for_key_from_file", lambda _file, key: state.get(key, 0))
    monkeypatch.setattr(
        access, "write_last_value_with_timestamp_to_file", lambda _file, key, value: state.__setitem__(key, value)
    )
    client = MagicMock()
    access.scan_events(client, CORE, access._ROLE_ABI, 50, "roles", lambda _log: None)
    key = f"infinifi_access_block_{CORE.lower()}_roles"
    assert state[key] == 50
    client.get_contract.assert_not_called()

    monkeypatch.setattr(access, "indexed_logs", lambda *_: [{"event": "RoleGranted", "blockNumber": 55, "logIndex": 0}])

    def fail(_log: dict) -> None:
        raise RuntimeError("alert failed")

    with pytest.raises(RuntimeError, match="alert failed"):
        access.scan_events(client, CORE, access._ROLE_ABI, 60, "roles", fail)
    assert state[key] == 50


def test_queue_alerts_only_when_something_is_waiting() -> None:
    assert queue_message(0, 0, 0, 6) is None
    text = queue_message(2, 5_000_000, 5 * 10**18, 6)
    assert text is not None
    assert "Queue length: 2" in text
    assert "Enqueued: $5.00" in text
    assert "Funded, unclaimed collateral: $5.00" in text


@pytest.mark.parametrize(
    "event_name",
    ["AddressSet", "RoleAdminChanged", "Transfer", "CallSuccess", "TokensSent", "TokensWithdrawn", "WhitelistUpdated"],
)
def test_retired_events_in_the_inbox_do_not_trigger_rpc_or_alerts(event_name: str) -> None:
    assert build_risk_alert({"eventName": event_name}) is None


def test_stale_escrow_alerts_once_and_rearms_after_an_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """One MEDIUM alert per stale book, read from ``lastUpdatedAt`` at the checked block."""
    state: dict[str, object] = {}
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda _f, key, _age: state.get(key, 0))
    monkeypatch.setattr(
        escrow, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    deliver = MagicMock()
    monkeypatch.setattr(escrow, "require_delivery", deliver)
    client = MagicMock()
    books = [EscrowBook(CORE, ESCROW, Decimal(10)), EscrowBook(GATEWAY, SIUSD, Decimal(20))]

    def run(*updates: int) -> None:
        client.execute_batch.return_value = list(updates)
        escrow.check_escrow_books(client, 200, NOW, books)

    stale = NOW - STALE_SECONDS - 1
    run(stale, NOW)
    run(stale, NOW)
    deliver.assert_called_once()
    alert = deliver.call_args.args[0]
    assert alert.severity == AlertSeverity.MEDIUM
    assert ESCROW in alert.message
    client.get_contract.return_value.functions.lastUpdatedAt.return_value.call.assert_called_with(block_identifier=200)

    run(NOW, NOW)
    run(stale, NOW)
    assert deliver.call_count == 2


def test_escrow_check_without_funded_books_makes_no_calls() -> None:
    client = MagicMock()
    escrow.check_escrow_books(client, 200, NOW, [])
    client.batch_requests.assert_not_called()


def test_skipped_issuer_price_alert_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, object] = {}
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[:1])
    monkeypatch.setattr(escrow, "price_gap", lambda *_: Decimal("0.5"))
    monkeypatch.setattr(escrow, "feed_price", lambda *_: Decimal(1))
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda _f, key, _age: state.get(key, 0))
    monkeypatch.setattr(
        escrow, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    client = MagicMock()
    client.get_contract.return_value.functions.decimals.return_value.call.return_value = 6
    client.get_contract.return_value.functions.totalAssets.return_value.call.return_value = 10**6
    client.get_contract.return_value.functions.balanceOf.return_value.call.return_value = 10**6
    sent: list = []
    monkeypatch.setattr(escrow, "send_alert", lambda _alert: False)
    escrow.check_issuer_prices(client, 100)
    monkeypatch.setattr(escrow, "send_alert", lambda alert: sent.append(alert) or True)
    escrow.check_issuer_prices(client, 101)
    escrow.check_issuer_prices(client, 102)
    assert len(sent) == 1


def test_skipped_telegram_send_leaves_the_alert_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    alert = Alert(AlertSeverity.MEDIUM, "stale", "infinifi")
    monkeypatch.setattr(common, "send_alert", lambda _alert: True)
    common.require_delivery(alert)
    monkeypatch.setattr(common, "send_alert", lambda _alert: False)
    with pytest.raises(RuntimeError, match="Telegram skipped"):
        common.require_delivery(alert)
