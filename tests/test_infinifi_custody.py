from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from protocols.infinifi import access, common, custody
from protocols.infinifi.access import role_hash, role_label, role_severity
from protocols.infinifi.common import CORE, GATEWAY, SIUSD
from protocols.infinifi.custody import RouterToken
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


MGLO = RouterToken(custody.ISSUER_CHECKS[0].token, "mGLO", 18, Decimal(2))


def _drop(previous: str, current: str, explained: str = "0") -> str | None:
    return balance_drop_message("GDADF", ESCROW, MGLO, Decimal(previous), Decimal(current), Decimal(explained))


def test_position_token_decrease_needs_a_baseline() -> None:
    """The first observation is a baseline, and a flat or rising balance says nothing."""
    assert _drop("0", "10") is None
    assert _drop("10", "10") is None


def test_position_token_decrease_reports_what_no_transaction_explains() -> None:
    """A drop a router transaction caused already has a custody summary of its own."""
    text = _drop("10000", "9000")
    assert text is not None
    assert "went from 10,000 to 9,000" in text
    assert "Unexplained: 1,000 mGLO, about $2,000.00." in text
    assert "No router transaction in the window accounts for it." in text
    # The text no longer blames a Midas redemption for any token's drop.
    assert "Midas" not in text

    partial = _drop("10000", "9000", explained="400")
    assert partial is not None
    assert "Unexplained: 600 mGLO, about $1,200.00." in partial
    assert "Router transactions in the window account for 400 mGLO leaving." in partial

    # Fully explained, and a remainder worth less than the floor, both stay quiet.
    assert _drop("10000", "9000", explained="1000") is None
    assert _drop("10000", "9000", explained="999.8") is None


def test_tokens_a_router_transaction_brought_in_cannot_mask_a_drain() -> None:
    """A negative net widens the unexplained part instead of cancelling it."""
    # The router gained 900 in its own transaction while an older allowance drained 1,000,
    # so the balance only fell by 100. Netting those off would hide $2,000 leaving.
    text = _drop("10000", "9900", explained="-900")
    assert text is not None
    assert "Unexplained: 1,000 mGLO, about $2,000.00." in text
    assert "brought 900 mGLO in" in text

    # The inflow can even leave the balance higher while tokens were drained.
    rose = _drop("10000", "10800", explained="-2000")
    assert rose is not None
    assert "Unexplained: 1,200 mGLO, about $2,400.00." in rose

    # Below the floor it still stays quiet: 200 mGLO is $400.
    assert _drop("10000", "10800", explained="-1000") is None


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
    logs = [
        {"event": "TotalAssetsUpdated"},
        # One redemption emits several router events; they share one summary.
        {"event": "CallSuccess", "transactionHash": b"\x01" * 32},
        {"event": "TokensWithdrawn", "transactionHash": b"\x01" * 32},
        {"event": "TokensSent", "transactionHash": b"\x02" * 32},
        {"event": "WhitelistUpdated", "transactionHash": b"\x02" * 32},
    ]
    indexed = MagicMock(return_value=logs)
    monkeypatch.setattr(escrow, "indexed_logs", indexed)
    built = MagicMock(return_value=None)
    monkeypatch.setattr(escrow, "build_custody_alert", built)
    client = MagicMock()

    escrow.check_escrow_books(client, 200, NOW, [EscrowBook(CORE, ESCROW, Decimal(10))])

    indexed.assert_called_once_with(client, ESCROW, custody.ESCROW_ABI, 151, 200)
    # Book reports are skipped, the second event of transaction 0x01 is dropped, and a
    # whitelist change keeps its own alert even when it shares a transaction.
    assert [call.args[2]["event"] for call in built.call_args_list] == [
        "CallSuccess",
        "TokensSent",
        "WhitelistUpdated",
    ]
    assert state[f"infinifi_escrow_events_{ESCROW.lower()}"] == 200


def test_skipped_issuer_price_alert_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from protocols.infinifi import escrow

    state: dict[str, object] = {}
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", custody.ISSUER_CHECKS[:1])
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


def test_router_balance_backstop_subtracts_the_summarised_outflow(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduled check only reports what the custody summaries did not cover."""
    from protocols.infinifi import escrow

    position = custody.ROUTER_POSITIONS[0]
    monkeypatch.setattr(escrow, "ROUTER_POSITIONS", (position,))
    token = custody.checksum(position[2])
    router = custody.checksum(position[1])
    state: dict[str, object] = {
        f"infinifi_escrow_balance_{router.lower()}_{token.lower()}": "10000",
        f"infinifi_escrow_balance_{router.lower()}_{token.lower()}_block": 100,
    }
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        escrow, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(escrow, "read_token", lambda *_: RouterToken(token, "mGLO", 18, Decimal(2)))
    client = MagicMock()
    client.get_contract.return_value.functions.balanceOf.return_value.call.return_value = 9_000 * 10**18
    deliver = MagicMock()
    monkeypatch.setattr(escrow, "require_delivery", deliver)

    # Without a cursor there is no window to attribute the drop to, so the run only records one.
    del state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}_block"]
    monkeypatch.setattr(escrow, "reported_outflow", lambda *_: 0)
    escrow.check_router_balances(client, 150, [])
    deliver.assert_not_called()
    assert state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}_block"] == 150

    # The whole drop is accounted for by router transactions since block 150.
    state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}"] = "10000"
    monkeypatch.setattr(escrow, "reported_outflow", lambda *_: 1_000 * 10**18)

    escrow.check_router_balances(client, 200, [])
    deliver.assert_not_called()
    assert state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}_block"] == 200

    # None of it is, so the backstop reports the whole drop.
    state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}"] = "10000"
    monkeypatch.setattr(escrow, "reported_outflow", lambda *_: 0)
    escrow.check_router_balances(client, 300, [])
    deliver.assert_called_once()
    alert = deliver.call_args.args[0]
    assert alert.severity == AlertSeverity.HIGH
    assert "Unexplained: 1,000 mGLO, about $2,000.00." in alert.message


def test_a_lagging_index_defers_the_backstop_instead_of_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    """A drop the index has not caught up with must not read as unexplained."""
    from protocols.infinifi import escrow
    from utils.subscriber.envio import EnvioQueryError

    position = custody.ROUTER_POSITIONS[0]
    monkeypatch.setattr(escrow, "ROUTER_POSITIONS", (position,))
    token = custody.checksum(position[2])
    router = custody.checksum(position[1])
    state: dict[str, object] = {
        f"infinifi_escrow_balance_{router.lower()}_{token.lower()}": "10000",
        f"infinifi_escrow_balance_{router.lower()}_{token.lower()}_block": 100,
    }
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        escrow, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(escrow, "read_token", lambda *_: RouterToken(token, "mGLO", 18, Decimal(2)))
    client = MagicMock()
    client.get_contract.return_value.functions.balanceOf.return_value.call.return_value = 9_000 * 10**18
    deliver = MagicMock()
    monkeypatch.setattr(escrow, "require_delivery", deliver)

    def lagging(*_args: object) -> int:
        raise EnvioQueryError("InfiniFi events have not been indexed through block 200")

    monkeypatch.setattr(escrow, "reported_outflow", lagging)

    with pytest.raises(EnvioQueryError):
        escrow.check_router_balances(client, 200, [])

    # Nothing is sent, and neither cursor moves, so the next run reads the same window again.
    deliver.assert_not_called()
    assert state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}"] == "10000"
    assert state[f"infinifi_escrow_balance_{router.lower()}_{token.lower()}_block"] == 100


def _custody_alert() -> Alert:
    return Alert(AlertSeverity.HIGH, "moved", "infinifi", channel=custody.CUSTODY_CHANNEL, dispatch=False)


@pytest.mark.parametrize("failure", [RuntimeError("Forbidden: bot is not a member of the chat"), False])
def test_rejected_custody_chat_falls_back_to_the_protocol_group(
    monkeypatch: pytest.MonkeyPatch, failure: Exception | bool
) -> None:
    """A custody chat that raises or skips must not hold the alert back."""
    attempts: list[str] = []

    def send(alert: Alert) -> bool:
        attempts.append(alert.channel)
        if not alert.channel:
            return True
        if isinstance(failure, Exception):
            raise failure
        return failure

    note = MagicMock()
    monkeypatch.setattr(common, "send_error_message", note)

    delivered = common.deliver_with_fallback(_custody_alert(), send)

    assert attempts == [custody.CUSTODY_CHANNEL, ""]
    assert delivered is not None
    assert delivered.channel == ""
    assert delivered.message == "moved"
    note.assert_called_once()
    assert "infinifi_custody chat did not take an alert" in note.call_args.args[0]
    assert note.call_args.args[1] == "infinifi"


def test_accepted_custody_chat_is_used_once_and_stays_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    note = MagicMock()
    monkeypatch.setattr(common, "send_error_message", note)
    send = MagicMock(return_value=True)

    delivered = common.deliver_with_fallback(_custody_alert(), send)

    assert delivered is not None
    assert delivered.channel == custody.CUSTODY_CHANNEL
    send.assert_called_once()
    note.assert_not_called()


def test_alert_without_a_dedicated_chat_is_sent_once(monkeypatch: pytest.MonkeyPatch) -> None:
    note = MagicMock()
    monkeypatch.setattr(common, "send_error_message", note)
    send = MagicMock(return_value=False)
    plain = Alert(AlertSeverity.MEDIUM, "stale", "infinifi")

    assert common.deliver_with_fallback(plain, send) is None
    send.assert_called_once_with(plain)
    note.assert_not_called()


def test_fallback_survives_a_failing_errors_chat_and_a_failing_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The errors-chat note is best-effort, and a group that also fails leaves the alert pending."""
    monkeypatch.setattr(common, "send_error_message", MagicMock(side_effect=RuntimeError("errors chat down")))
    monkeypatch.setattr(common, "send_alert", lambda alert: not alert.channel)
    common.require_delivery(_custody_alert())

    monkeypatch.setattr(common, "send_alert", lambda _alert: False)
    with pytest.raises(RuntimeError, match="Telegram skipped"):
        common.require_delivery(_custody_alert())


def test_rejected_custody_chat_does_not_stop_the_hourly_escrow_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stale-book checks and the cursor must not wait on the custody chat."""
    from protocols.infinifi import escrow
    from protocols.infinifi.junior import EscrowBook

    other = "0x88026cd3A7f9Ea4232db0Bc77dAEeeDe3e79C927"
    state: dict[str, object] = {
        f"infinifi_escrow_events_{ESCROW.lower()}": 150,
        f"infinifi_escrow_events_{other.lower()}": 150,
    }
    monkeypatch.setattr(escrow, "book_reports", lambda *_: ({ESCROW: NOW, other: NOW}, True))
    monkeypatch.setattr(escrow, "live_event_cutover_block", lambda: None)
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr(escrow, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        escrow, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(escrow, "indexed_logs", lambda *_: [{"event": "CallSuccess", "transactionHash": b"\x01" * 32}])
    monkeypatch.setattr(escrow, "build_custody_alert", lambda *_: _custody_alert())
    monkeypatch.setattr(common, "send_error_message", MagicMock())
    delivered: list[str] = []

    def send(alert: Alert) -> bool:
        if alert.channel:
            raise RuntimeError("Forbidden: bot is not a member of the chat")
        delivered.append(alert.message)
        return True

    monkeypatch.setattr(common, "send_alert", send)

    books = [EscrowBook(CORE, ESCROW, Decimal(10)), EscrowBook(GATEWAY, other, Decimal(10))]
    escrow.check_escrow_books(MagicMock(), 200, NOW, books)

    # Both escrows were scanned, both alerts reached the protocol group, both cursors moved.
    assert delivered == ["moved", "moved"]
    assert state[f"infinifi_escrow_events_{ESCROW.lower()}"] == 200
    assert state[f"infinifi_escrow_events_{other.lower()}"] == 200
