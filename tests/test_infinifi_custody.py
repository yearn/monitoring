from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from protocols.infinifi import access
from protocols.infinifi.access import role_hash, role_label, role_severity
from protocols.infinifi.common import CORE, GATEWAY, SIUSD
from protocols.infinifi.escrow import (
    STALE_SECONDS,
    balance_drop_message,
    price_breach,
    price_gap,
    stale_message,
)
from protocols.infinifi.live_risk import build_risk_alert
from protocols.infinifi.redemptions import queue_message
from utils.alert import AlertSeverity

ESCROW = "0x7912Eaff92B2f5Bc64Cdd21C76d79FFC12eA855E"
NOW = 1_700_000_000


def test_position_token_decrease_needs_a_baseline() -> None:
    assert balance_drop_message("GDADF", ESCROW, "mGLO", Decimal(0), Decimal(10)) is None
    assert balance_drop_message("GDADF", ESCROW, "mGLO", Decimal(10), Decimal(10)) is None
    text = balance_drop_message("GDADF", ESCROW, "mGLO", Decimal(10), Decimal("9.5"))
    assert text is not None
    assert "9.5000" in text
    assert "Midas redemption" in text


def test_stale_book_boundary() -> None:
    assert stale_message(ESCROW, NOW - STALE_SECONDS, NOW, Decimal(1)) is None
    text = stale_message(ESCROW, NOW - STALE_SECONDS - 1, NOW, Decimal(1000))
    assert text is not None
    assert "48h" in text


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

    events = client.get_contract.return_value.events
    events.RoleGranted.return_value.get_logs.return_value = [{"event": "RoleGranted", "blockNumber": 55, "logIndex": 0}]
    events.RoleRevoked.return_value.get_logs.return_value = []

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


@pytest.mark.parametrize("event_name", ["AddressSet", "RoleAdminChanged", "Transfer"])
def test_retired_events_in_the_inbox_do_not_trigger_rpc_or_alerts(event_name: str) -> None:
    assert build_risk_alert({"eventName": event_name}) is None


def test_newly_funded_escrow_has_time_to_report(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook

    client = MagicMock()
    book = EscrowBook(CORE, ESCROW, Decimal(10))
    monkeypatch.setattr(escrow, "book_reports", lambda *_: {ESCROW: NOW - STALE_SECONDS - 1})
    monkeypatch.setattr(escrow, "funding_cutoff_block", lambda *_: 100)
    monkeypatch.setattr(escrow, "live_event_cutover_block", lambda: None)
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr(escrow, "write_last_value_with_timestamp_to_file", lambda *_: None)
    deliver = MagicMock()
    monkeypatch.setattr(escrow, "require_delivery", deliver)
    monkeypatch.setattr(escrow, "was_funded_at", lambda *_: False)
    escrow.check_escrow_books(client, 200, NOW, [book])
    deliver.assert_not_called()
    monkeypatch.setattr(escrow, "was_funded_at", lambda *_: True)
    escrow.check_escrow_books(client, 200, NOW, [book])
    deliver.assert_called_once()


def test_escrow_freshness_combines_reports_at_the_index_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook
    from utils.subscriber.envio import ChainHead

    block_number = 22_600_000
    index_start = block_number - 1_000
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", str(index_start))
    monkeypatch.setenv("ENVIO_GRAPHQL_URL", "https://example.test")
    monkeypatch.setattr(escrow, "live_event_cutover_block", lambda: index_start)
    monkeypatch.setattr(escrow, "fetch_chain_heads", lambda _: {1: ChainHead(1, block_number, block_number)})
    indexed = MagicMock(
        return_value=(
            [
                {
                    "eventName": "TotalAssetsUpdated",
                    "contractAddress": ESCROW,
                    "blockTimestamp": NOW - 10,
                }
            ],
            1,
        )
    )
    monkeypatch.setattr(escrow, "fetch_range", indexed)
    client = MagicMock()
    client.eth.get_block.return_value = {"timestamp": NOW - STALE_SECONDS - 1}
    history = client.get_contract.return_value.events.TotalAssetsUpdated.return_value.get_logs
    history.return_value = [{"args": {"_timestamp": NOW - 20_000}}]

    assert escrow.book_reports(client, [EscrowBook(CORE, ESCROW, Decimal(10))], block_number, NOW) == {ESCROW: NOW - 10}
    assert indexed.call_args.args[4] == index_start - 1
    assert history.call_args.kwargs["to_block"] == index_start - 1
