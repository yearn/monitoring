from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from eth_utils import to_checksum_address
from web3.exceptions import ContractLogicError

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
from tests.infinifi_fakes import contract_client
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


def _gdadf_client(
    book: int,
    shares: int = 727_172 * 10**18,
    feed_age: int = 0,
    mglo: int = 8_875_259 * 10**18,
    five_x_shares: int = 0,
    idle_usdc: int = 0,
) -> MagicMock:
    """GDADF escrow, by default at its 28 December 2026 holdings: mGLO plus 3F leveraged shares."""
    check = escrow.ISSUER_CHECKS[0]
    usdc = to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")
    client = contract_client(
        {
            to_checksum_address(check.escrow): {
                "assetToken": usdc,
                "totalAssets": book,
                "lastUpdatedAt": 1_798_884_131,
            },
            usdc: {"decimals": 6, "balanceOf": idle_usdc},
            to_checksum_address(check.token): {"decimals": 18, "balanceOf": mglo},
            to_checksum_address(check.feed): {
                "latestRoundData": (8, 102_277_588, NOW - feed_age, NOW - feed_age, 8),
                "decimals": 8,
            },
            check.position_managers[0][1]: {
                "totalSupply": 1_100_627 * 10**18,
                "totalAssets": 1_109_845 * 10**6,
                "balanceOf": shares,
            },
            check.position_managers[1][1]: {
                "totalSupply": 601_727 * 10**18,
                "totalAssets": 598_468 * 10**6,
                "balanceOf": five_x_shares,
            },
        }
    )
    client.eth.get_block.return_value = {"timestamp": NOW}
    return client


def test_gdadf_counts_leveraged_shares_and_the_unadjusted_price(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Alert] = []
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[:1])
    monkeypatch.setattr(escrow, "send_alert", lambda alert: sent.append(alert) or True)

    # $9.97M book against $9.08M of mGLO and $0.73M of leveraged shares: a 1.6% gap.
    client = _gdadf_client(9_967_985 * 10**6)
    escrow.check_issuer_prices(client, 1)
    assert sent == []
    # The book's update time is only for the alert, so it is not read without one.
    client.contracts[ESCROW].functions.lastUpdatedAt.assert_not_called()

    # The same book without the shares is 9.8% above the mGLO alone.
    escrow.check_issuer_prices(_gdadf_client(9_967_985 * 10**6, shares=0), 1)
    assert len(sent) == 1
    assert sent[0].message == (
        "*Infinifi GDADF Book Versus Issuer Price*\n\n"
        "The escrow book is 9.81% ($890,584.17) above the issuer price, past 5%.\n"
        "Book: $9,967,985.00, updated 02/01/2027 10:02 UTC\n"
        "Issuer value: $9,077,400.83\n"
        "• mGLO: 8,875,259.00 × $1.0228 = $9,077,400.83\n"
        "• 3F 6.5x: $0.00\n"
        "• 3F 5x: $0.00\n"
        "• USDC: $0.00\n\n"
        f"Escrow: GDADF [{ESCROW}](https://etherscan.io/address/{ESCROW})\n"
        "Feed: mGLO price, updated 14/11/2023 22:13 UTC "
        "[0x59313b6ae481e39B8E7710C8C26dC0ada3C532Ca]"
        "(https://etherscan.io/address/0x59313b6ae481e39B8E7710C8C26dC0ada3C532Ca)\n"
        "A token that is not approved yet counts as zero. "
        f"Check the [escrow holdings](https://etherscan.io/tokenholdings?a={ESCROW})."
    )


@pytest.mark.parametrize("latch", [0, 1])
def test_breach_is_sent_when_the_book_update_time_cannot_be_read(monkeypatch: pytest.MonkeyPatch, latch: int) -> None:
    """The time is only context, so losing it must not stop the alert or its daily reminder."""
    alerts: list[Alert] = []
    reminders: list[Alert] = []
    errors: list[str] = []
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[:1])
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda *_: latch)
    monkeypatch.setattr(escrow, "send_alert", lambda alert: alerts.append(alert) or True)
    monkeypatch.setattr(escrow, "remind_if_due", lambda _key, alert: reminders.append(alert))
    monkeypatch.setattr(escrow, "send_error_message", lambda message, _protocol: errors.append(message))
    client = _gdadf_client(9_967_985 * 10**6, shares=0)
    read = client.contracts[ESCROW].functions.lastUpdatedAt.return_value.call
    read.side_effect = ContractLogicError("execution reverted")

    escrow.check_issuer_prices(client, 1)

    assert (len(alerts), len(reminders)) == ((0, 1) if latch else (1, 0))
    message = (alerts + reminders)[0].message
    assert "9.81% ($890,584.17) above" in message
    assert "Book: $9,967,985.00, update time unavailable" in message
    assert errors == []


def test_gdadf_counts_the_five_x_shares_and_idle_usdc(monkeypatch: pytest.MonkeyPatch) -> None:
    """On 31 December 2026 the escrow swapped 2.445M mGLO for 2.0M USDC and 3F 5x shares."""
    sent: list[Alert] = []
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[:1])
    monkeypatch.setattr(escrow, "send_alert", lambda alert: sent.append(alert) or True)
    check, mglo, five_x = escrow.ISSUER_CHECKS[0], 6_430_259 * 10**18, 503_294 * 10**18

    client = _gdadf_client(7_974_910 * 10**6, mglo=mglo, five_x_shares=five_x)
    valuation = escrow.issuer_valuation(client, check, 1)
    assert price_gap(valuation.book, valuation.fair) == pytest.approx(Decimal("0.021"), abs=Decimal("0.001"))

    # The swap's USDC sits in the escrow, and in its book, until the farm withdraws it.
    client = _gdadf_client(9_974_500 * 10**6, mglo=mglo, five_x_shares=five_x, idle_usdc=1_999_590 * 10**6)
    escrow.check_issuer_prices(client, 1)
    assert sent == []


def test_unapproved_token_hint_is_only_shown_when_the_book_is_too_high() -> None:
    def message(book: int) -> str:
        valuation = escrow.Valuation(Decimal(book), Decimal(100), escrow.IssuerPrice(Decimal(1)), ())
        gap = price_gap(valuation.book, valuation.fair)
        assert gap is not None
        return escrow.price_message(escrow.ISSUER_CHECKS[1], valuation, gap, NOW)

    assert "not approved" in message(110)
    assert "10.00% ($10.00) below" in message(90)
    assert "not approved" not in message(90)
    # This feed reports no update time.
    assert "Feed: mF-ONE price [0x" in message(90)


def test_onre_is_valued_at_its_own_share_price(monkeypatch: pytest.MonkeyPatch) -> None:
    check = next(check for check in escrow.ISSUER_CHECKS if check.name == "OnRe Senior")
    usdc = to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")
    contracts: dict[str, dict[str, object]] = {
        to_checksum_address(check.escrow): {"assetToken": usdc, "totalAssets": 5_018_162 * 10**6},
        usdc: {"decimals": 6, "balanceOf": 0},
        # msOnRe has 21 decimals and an 18-decimal share price.
        to_checksum_address(check.token): {
            "decimals": 21,
            "balanceOf": 4_980_923 * 10**21,
            "pricePerShare": 1_007_780_488_273_740_223,
        },
    }
    sent: list[Alert] = []
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", (check,))
    monkeypatch.setattr(escrow, "send_alert", lambda alert: sent.append(alert) or True)

    escrow.check_issuer_prices(contract_client(contracts), 1)
    assert sent == []

    contracts[to_checksum_address(check.token)]["pricePerShare"] = 95 * 10**16
    escrow.check_issuer_prices(contract_client(contracts), 1)
    assert len(sent) == 1
    assert "OnRe Senior" in sent[0].message
    assert "6.05% ($286,285.15) above" in sent[0].message


def test_position_is_not_read_when_the_escrow_holds_no_shares() -> None:
    manager = escrow.ISSUER_CHECKS[0].position_managers[0][1]
    client = contract_client({manager: {"balanceOf": 0, "totalAssets": ContractLogicError("execution reverted")}})
    assert escrow.position_manager_value(client, manager, ESCROW, 6, 1) == 0


@pytest.mark.parametrize("latch", [0, 1])
def test_failed_valuation_keeps_its_latch_and_the_next_issuer_still_alerts(
    monkeypatch: pytest.MonkeyPatch, latch: int
) -> None:
    gdadf, mf_one = escrow.ISSUER_CHECKS[:2]
    gdadf_key, mf_one_key = "infinifi_issuer_price_gdadf", "infinifi_issuer_price_mf-one"
    client = _gdadf_client(9_967_985 * 10**6)
    manager = client.contracts[gdadf.position_managers[0][1]].functions
    manager.totalAssets.return_value.call.side_effect = ContractLogicError("execution reverted")
    # mF-ONE's book is 10% above its issuer value.
    client.contracts |= contract_client(
        {
            to_checksum_address(mf_one.escrow): {
                "assetToken": to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"),
                "totalAssets": 1_100_000 * 10**6,
            },
            to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"): {"decimals": 6, "balanceOf": 0},
            to_checksum_address(mf_one.token): {"decimals": 18, "balanceOf": 1_000_000 * 10**18},
            to_checksum_address(mf_one.feed): {"getDataInBase18": 10**18},
        }
    ).contracts
    state = {gdadf_key: latch}
    written: list[str] = []
    sent: list[Alert] = []
    errors: list[str] = []

    def write(_filename: str, key: str, value: int) -> None:
        written.append(key)
        state[key] = value

    monkeypatch.setattr(escrow, "ISSUER_CHECKS", (gdadf, mf_one))
    monkeypatch.setattr(escrow, "get_fresh_last_value_for_key_from_file", lambda _f, key, _age: state.get(key, 0))
    monkeypatch.setattr(escrow, "write_last_value_with_timestamp_to_file", write)
    monkeypatch.setattr(escrow, "send_alert", lambda alert: sent.append(alert) or True)
    monkeypatch.setattr(escrow, "send_error_message", lambda message, _protocol: errors.append(message))

    escrow.check_issuer_prices(client, 1)

    assert len(errors) == 1
    assert "GDADF" in errors[0] and "execution reverted" in errors[0]
    assert len(sent) == 1
    assert "mF-ONE" in sent[0].message
    # An open breach is rewritten so it does not expire; a closed one is left alone.
    assert state == {gdadf_key: latch, mf_one_key: 1}
    assert written == ([gdadf_key] if latch else []) + [mf_one_key]


def test_stale_aggregator_price_is_rejected() -> None:
    limit = escrow.AGGREGATOR_MAX_AGE_SECONDS
    check = escrow.ISSUER_CHECKS[0]
    assert escrow.feed_price(_gdadf_client(1, feed_age=limit), check, 1).price == Decimal("1.02277588")
    with pytest.raises(ValueError, match="GDADF feed .* is unusable"):
        escrow.feed_price(_gdadf_client(1, feed_age=limit + 1), check, 1)


def test_skipped_issuer_price_alert_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, object] = {}
    monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[1:2])
    monkeypatch.setattr(escrow, "price_gap", lambda *_: Decimal("0.5"))
    monkeypatch.setattr(escrow, "feed_price", lambda *_: escrow.IssuerPrice(Decimal(1)))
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
