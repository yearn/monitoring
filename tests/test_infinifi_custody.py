from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from web3.exceptions import BadFunctionCallOutput, Web3RPCError

from protocols.infinifi import access, escrow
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
from utils.alert import Alert, AlertSeverity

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


@pytest.mark.parametrize("event_name", ["AddressSet", "RoleAdminChanged", "Transfer"])
def test_retired_events_in_the_inbox_do_not_trigger_rpc_or_alerts(event_name: str) -> None:
    assert build_risk_alert({"eventName": event_name}) is None


@pytest.mark.parametrize(
    ("outflows", "approval", "alerts"),
    [
        ([100_000_000], 100_000_000, False),
        ([60_000_000_000], 60_000_000_000, False),
        ([60_000_000_000, 60_000_000_000], 0, True),
        ([], 150_000_000_000, True),
        ([], escrow.MAX_ALLOWANCE, True),
    ],
)
def test_router_custody_threshold(outflows: list[int], approval: int, alerts: bool) -> None:
    """Apply the USD threshold to USDC without fetching token metadata."""
    client = MagicMock()
    decoder = client.get_contract.return_value.events
    decoder.Transfer.return_value.process_receipt.return_value = [
        {"address": escrow.USDC, "args": {"from": ESCROW, "to": GATEWAY, "value": amount}} for amount in outflows
    ]
    decoder.Approval.return_value.process_receipt.return_value = [
        {"address": escrow.USDC, "args": {"owner": ESCROW, "spender": CORE, "value": approval}}
    ]

    log = {"event": "CallSuccess", "blockNumber": 100, "transactionHash": b"\x01" * 32}
    alert = escrow.build_custody_alert(client, ESCROW, log, {"logs": []})

    assert (alert is not None) == alerts
    client.get_contract.assert_called_once_with(ESCROW, escrow._MOVEMENT_ABI)
    if alert:
        assert f"USDC ([{escrow.USDC}]" in alert.message
        assert alert.severity == AlertSeverity.HIGH
        if approval == escrow.MAX_ALLOWANCE:
            assert "Approved unlimited USDC" in alert.message


def _custody_alerts(monkeypatch: pytest.MonkeyPatch) -> dict[str, Alert]:
    """Build one alert of each custody kind with whatever channel variables are set."""
    monkeypatch.setattr(escrow, "router_movements", lambda *_args: ["Sent 600,000 USDC"])
    monkeypatch.setattr(escrow, "USD_STABLE_SYMBOLS", frozenset({"USDC"}))
    client = MagicMock()
    token = client.get_contract.return_value.functions
    token.symbol.return_value.call.return_value = "USDC"
    token.decimals.return_value.call.return_value = 6
    base = {"blockNumber": 100, "transactionHash": b"\x01" * 32}
    cash_args = {"_timestamp": NOW, "_farm": CORE, "_receiver": GATEWAY, "_amount": 5_000_000}
    logs = {
        "router": {**base, "event": "CallSuccess"},
        "cash": {**base, "event": "TokensWithdrawn", "args": cash_args},
        "whitelist": {**base, "event": "WhitelistUpdated", "args": {"enabled": True, "target": GATEWAY}},
    }
    alerts: dict[str, Alert] = {}
    for name, log in logs.items():
        alert = escrow.build_custody_alert(client, ESCROW, log, {"logs": []})
        assert alert is not None
        alerts[name] = alert
    return alerts


def test_custody_movements_stay_in_the_infinifi_channel_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # An empty channel makes send_alert use the protocol channel.
    assert escrow.custody_channel() == ""
    assert {name: alert.channel for name, alert in _custody_alerts(monkeypatch).items()} == {
        "router": "",
        "cash": "",
        "whitelist": "",
    }


@pytest.mark.parametrize("variable", ["TELEGRAM_CHAT_ID_INFINIFI_CUSTODY", "TELEGRAM_TOPIC_ID_INFINIFI_CUSTODY"])
def test_custody_movements_move_to_the_custody_group_when_configured(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "-100123")
    alerts = _custody_alerts(monkeypatch)
    assert alerts["router"].channel == alerts["cash"].channel == "infinifi_custody"
    # A whitelist change alters what the router may call, so it stays in the main group.
    assert alerts["whitelist"].channel == ""
    assert {alert.protocol for alert in alerts.values()} == {"infinifi"}
    assert all(alert.dispatch is False for alert in alerts.values())


def test_position_token_decrease_uses_the_custody_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID_INFINIFI_CUSTODY", "-100123")
    monkeypatch.setattr(escrow, "ROUTER_POSITIONS", escrow.ROUTER_POSITIONS[:1])
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda *_args: "10")
    monkeypatch.setattr(escrow, "write_last_value_with_timestamp_to_file", lambda *_args: None)
    sent: list = []
    monkeypatch.setattr(escrow, "require_delivery", sent.append)
    client = MagicMock()
    token = client.get_contract.return_value.functions
    token.balanceOf.return_value.call.return_value = 4 * 10**18
    token.decimals.return_value.call.return_value = 18
    token.symbol.return_value.call.return_value = "mGLO"

    escrow.check_router_balances(client, 100, [])

    (alert,) = sent
    assert alert.channel == "infinifi_custody"
    assert alert.severity == AlertSeverity.HIGH
    assert "Position Token Decrease" in alert.message


@pytest.mark.parametrize("symbol_error", [BadFunctionCallOutput(), OverflowError()])
def test_router_custody_alerts_when_value_is_unavailable(symbol_error: Exception) -> None:
    """A missing symbol or decimals cannot hide a custody movement."""
    client = MagicMock()
    decoder = client.get_contract.return_value.events
    erc20 = client.get_contract.return_value.functions
    erc20.decimals.return_value.call.side_effect = BadFunctionCallOutput()
    erc20.symbol.return_value.call.side_effect = symbol_error
    decoder.Transfer.return_value.process_receipt.return_value = [
        {"address": SIUSD, "args": {"from": ESCROW, "to": GATEWAY, "value": 10}}
    ]
    decoder.Approval.return_value.process_receipt.return_value = []

    log = {"event": "CallSuccess", "blockNumber": 100, "transactionHash": b"\x01" * 32}
    alert = escrow.build_custody_alert(client, ESCROW, log, {"logs": []})

    assert alert is not None
    assert f"Sent 10 raw units [{SIUSD}]" in alert.message
    assert "USD value unavailable" not in alert.message


@pytest.mark.parametrize(("amount", "alerts"), [(25_000, False), (75_000, True)])
def test_router_custody_values_position_token_at_issuer_price(amount: int, alerts: bool) -> None:
    """An existing issuer feed determines the USD value of a position token."""
    client = MagicMock()
    decoder = client.get_contract.return_value.events
    erc20 = client.get_contract.return_value.functions
    erc20.decimals.return_value.call.return_value = 18
    erc20.symbol.return_value.call.return_value = "mGLO"
    erc20.getDataInBase18.return_value.call.return_value = 2 * 10**18
    decoder.Transfer.return_value.process_receipt.return_value = [
        {"address": escrow.ISSUER_CHECKS[0].token, "args": {"from": ESCROW, "to": GATEWAY, "value": amount * 10**18}}
    ]
    decoder.Approval.return_value.process_receipt.return_value = []

    log = {"event": "CallSuccess", "blockNumber": 100, "transactionHash": b"\x01" * 32}
    alert = escrow.build_custody_alert(client, ESCROW, log, {"logs": []})

    erc20.decimals.return_value.call.assert_called_once_with(block_identifier=100)
    erc20.symbol.return_value.call.assert_called_once_with(block_identifier=100)
    erc20.getDataInBase18.return_value.call.assert_called_once_with(block_identifier=100)
    assert (alert is not None) == alerts
    if alert:
        assert "75,000 mGLO" in alert.message
        assert "$" not in alert.message


@pytest.mark.parametrize("failing_read", ["decimals", "getDataInBase18"])
def test_router_custody_retries_priced_token_after_rpc_error(failing_read: str) -> None:
    """An RPC failure reaches the retry loop instead of alerting without a price."""
    client = MagicMock()
    decoder = client.get_contract.return_value.events
    erc20 = client.get_contract.return_value.functions
    erc20.symbol.return_value.call.return_value = "mGLO"
    erc20.decimals.return_value.call.return_value = 18
    getattr(erc20, failing_read).return_value.call.side_effect = Web3RPCError("header not found")
    decoder.Transfer.return_value.process_receipt.return_value = [
        {"address": escrow.ISSUER_CHECKS[0].token, "args": {"from": ESCROW, "to": GATEWAY, "value": 10**18}}
    ]
    decoder.Approval.return_value.process_receipt.return_value = []

    log = {"event": "CallSuccess", "blockNumber": 100, "transactionHash": b"\x01" * 32}
    with pytest.raises(Web3RPCError):
        escrow.build_custody_alert(client, ESCROW, log, {"logs": []})


def test_newly_funded_escrow_has_time_to_report(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook

    client = MagicMock()
    book = EscrowBook(CORE, ESCROW, Decimal(10))
    monkeypatch.setattr(escrow, "book_reports", lambda *_: ({ESCROW: NOW - STALE_SECONDS - 1}, True))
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


def test_escrow_freshness_reads_indexed_reports_in_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook

    index_start = 22_599_000
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", str(index_start))
    rows = [
        {"eventName": "TotalAssetsUpdated", "contractAddress": ESCROW.lower(), "blockTimestamp": NOW - 20},
        {"eventName": "TotalAssetsUpdated", "contractAddress": ESCROW.lower(), "blockTimestamp": NOW - 10},
        {"eventName": "TokensSent", "contractAddress": ESCROW.lower(), "blockTimestamp": NOW - 5},
    ]
    fetch = MagicMock(return_value=rows)
    monkeypatch.setattr(escrow, "fetch_indexed_rows", fetch)
    client = MagicMock()
    client.eth.get_block.return_value = {"timestamp": NOW - STALE_SECONDS - 1}

    reports = escrow.book_reports(client, [EscrowBook(CORE, ESCROW, Decimal(10))], 22_600_000, NOW)

    assert reports == ({ESCROW: NOW - 10}, True)
    assert fetch.call_args.args[1:3] == (index_start, 22_600_000)
    assert fetch.call_args.args[4] == NOW - STALE_SECONDS
    client.eth.get_block.assert_called_once_with(index_start)
    client.get_contract.assert_not_called()


def test_young_index_defers_stale_verdict_without_a_report(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook

    monkeypatch.setattr(escrow, "book_reports", lambda *_: ({}, False))
    monkeypatch.setattr(escrow, "live_event_cutover_block", lambda: None)
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr(escrow, "write_last_value_with_timestamp_to_file", lambda *_: None)
    deliver = MagicMock()
    monkeypatch.setattr(escrow, "require_delivery", deliver)
    monkeypatch.setattr(escrow, "was_funded_at", lambda *_: True)
    monkeypatch.setattr(escrow, "funding_cutoff_block", lambda *_: 100)
    escrow.check_escrow_books(MagicMock(), 200, NOW, [EscrowBook(CORE, ESCROW, Decimal(10))])
    deliver.assert_not_called()


def test_escrow_cash_scan_reads_envio_and_skips_book_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook

    state: dict[str, object] = {f"infinifi_escrow_events_{ESCROW.lower()}": 150}
    monkeypatch.setattr(escrow, "book_reports", lambda *_: ({ESCROW: NOW}, True))
    monkeypatch.setattr(escrow, "live_event_cutover_block", lambda: None)
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        escrow, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    logs = [{"event": "TotalAssetsUpdated"}, {"event": "TokensSent", "transactionHash": b"\x01" * 32}]
    indexed = MagicMock(return_value=logs)
    monkeypatch.setattr(escrow, "indexed_logs", indexed)
    built = MagicMock(return_value=None)
    monkeypatch.setattr(escrow, "build_custody_alert", built)
    client = MagicMock()

    escrow.check_escrow_books(client, 200, NOW, [EscrowBook(CORE, ESCROW, Decimal(10))])

    indexed.assert_called_once_with(client, ESCROW, escrow._ESCROW_ABI, 151, 200)
    assert [call.args[2]["event"] for call in built.call_args_list] == ["TokensSent"]
    assert state[f"infinifi_escrow_events_{ESCROW.lower()}"] == 200


def test_skipped_issuer_price_alert_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow

    state: dict[str, object] = {}
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[:1])
    monkeypatch.setattr(escrow, "price_gap", lambda *_: Decimal("0.5"))
    monkeypatch.setattr(escrow, "_feed_price", lambda *_: Decimal(1))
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
