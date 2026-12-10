from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from protocols.infinifi.common import token_amount
from protocols.infinifi.junior import (
    FASANARA_ESCROWS,
    NEW_SILVER_ESCROWS,
    EscrowBook,
    JuniorState,
    Position,
    Start,
    apply_logs,
    check_flights,
    check_floor,
    decode_state,
    encode_state,
    epoch_of,
    epoch_start,
    floor_message,
    issuer_books,
    live_unwind_message,
    locked_floor,
    position_key,
    reduce_logs,
    single_unwind_message,
    sync_positions,
    to_epoch_of,
    unwinding_floor,
    wave_amount,
)

USER = "0x00000000000000000000000000000000000000a1"
OTHER = "0x00000000000000000000000000000000000000b2"
# Sunday 6 December 2026 00:00 UTC. 4 December 2026 was a Friday.
SUNDAY = int(datetime(2026, 12, 6, tzinfo=UTC).timestamp())


def _started(user: str, timestamp: int, epochs: int, amount: int) -> dict:
    return {
        "event": "UnwindingStarted",
        "args": {
            "timestamp": timestamp,
            "user": user,
            "receiptTokens": amount,
            "unwindingEpochs": epochs,
            "rewardWeight": 0,
        },
    }


def test_epochs_begin_on_sunday() -> None:
    assert epoch_start(epoch_of(SUNDAY)) == SUNDAY
    assert epoch_of(SUNDAY - 1) == epoch_of(SUNDAY) - 1
    assert epoch_of(SUNDAY + 7 * 24 * 60 * 60 - 1) == epoch_of(SUNDAY)


def test_locked_floor_matches_the_reassessment_buckets() -> None:
    buckets = {1: 300_000, 2: 30_000, 4: 1_690_000, 6: 10_000, 8: 2_580_000, 13: 4_430_000}
    assert locked_floor(buckets, 0) == 9_040_000
    assert locked_floor(buckets, 4) == 8_710_000
    assert locked_floor(buckets, 5) == 7_020_000
    assert locked_floor(buckets, 8) == 7_010_000
    assert locked_floor(buckets, 9) == 4_430_000
    assert locked_floor(buckets, 14) == 0


def test_unwinding_floor_drops_positions_that_can_exit() -> None:
    current = 100
    soon = Position(USER, 1, current + 4)
    later = Position(OTHER, 2, current + 5)
    positions = {position_key(USER, 1): soon, position_key(OTHER, 2): later}
    balances = {position_key(USER, 1): 10, position_key(OTHER, 2): 25}
    assert unwinding_floor(positions, balances, current, 4) == 25
    assert unwinding_floor(positions, balances, current, 3) == 35


def test_to_epoch_is_one_past_the_bucket() -> None:
    assert to_epoch_of(SUNDAY, 13) == epoch_of(SUNDAY) + 1 + 13


def test_reduce_logs_drops_canceled_and_withdrawn_positions() -> None:
    start = _started(USER, SUNDAY, 4, 1_000)
    cancel = {
        "event": "UnwindingCanceled",
        "args": {"timestamp": SUNDAY + 10, "user": USER, "startUnwindingTimestamp": SUNDAY, "newUnwindingEpochs": 8},
    }
    kept = _started(OTHER, SUNDAY + 20, 8, 500)
    withdrawn = {
        "event": "Withdrawal",
        "args": {"timestamp": SUNDAY + 30, "startUnwindingTimestamp": SUNDAY + 20, "user": OTHER},
    }
    positions, starts = reduce_logs([start, cancel, kept, withdrawn])
    assert positions == {}
    assert [item.amount for item in starts] == [1_000, 500]


def test_apply_logs_reports_only_the_new_starts() -> None:
    state = JuniorState(0, {}, [])
    opened = apply_logs(state, [_started(USER, SUNDAY, 4, 750_000 * 10**18)])
    assert len(opened) == 1
    assert len(state.positions) == 1
    opened_again = apply_logs(
        state,
        [
            {
                "event": "Withdrawal",
                "args": {"timestamp": SUNDAY + 1, "startUnwindingTimestamp": SUNDAY, "user": USER},
            }
        ],
    )
    assert opened_again == []
    assert state.positions == {}


def test_fasanara_is_one_issuer_and_the_largest() -> None:
    escrows = list(FASANARA_ESCROWS)
    books = [
        EscrowBook("0x" + "11" * 20, escrows[0], Decimal(10)),
        EscrowBook("0x" + "22" * 20, escrows[1], Decimal(5)),
        EscrowBook("0x" + "33" * 20, escrows[2], Decimal(6)),
        EscrowBook("0x" + "44" * 20, "0x" + "55" * 20, Decimal(12)),
    ]
    issuers = issuer_books(books)
    assert issuers[0] == ("Fasanara", Decimal(21))
    assert issuers[1][1] == Decimal(12)


def test_both_new_silver_escrows_are_one_issuer() -> None:
    silver = list(NEW_SILVER_ESCROWS)
    books = [
        EscrowBook("0x" + "11" * 20, silver[0], Decimal(5)),
        EscrowBook("0x" + "22" * 20, silver[1], Decimal(10)),
        EscrowBook("0x" + "33" * 20, next(iter(FASANARA_ESCROWS)), Decimal(21)),
    ]
    issuers = issuer_books(books)
    assert ("New Silver", Decimal(15)) in issuers
    assert issuers[0][0] == "Fasanara"


def test_floor_alert_names_the_line_that_failed() -> None:
    escrows = list(FASANARA_ESCROWS)
    books = [
        EscrowBook("0x" + "11" * 20, escrows[0], Decimal(20)),
        EscrowBook("0x" + "22" * 20, escrows[1], Decimal(20)),
        EscrowBook("0x" + "33" * 20, escrows[2], Decimal(10)),
        EscrowBook("0x" + "44" * 20, "0x" + "55" * 20, Decimal(50)),
    ]
    issuers = issuer_books(books)
    # 29 / 100 is under 30% of the book. 29 / 50 is over 50% of the largest issuer.
    rwa_only = floor_message(Decimal(29), Decimal(100), issuers, Decimal(9), SUNDAY)
    assert rwa_only is not None
    assert "29.0% of the RWA book" in rwa_only
    assert "below 50%" not in rwa_only
    # Largest issuer is 80 of a 100 book. 35 holds the 30% book line and fails half of that issuer.
    concentrated = issuer_books(
        [
            EscrowBook("0x" + "11" * 20, escrows[0], Decimal(80)),
            EscrowBook("0x" + "44" * 20, "0x" + "55" * 20, Decimal(20)),
        ]
    )
    issuer_only = floor_message(Decimal(35), Decimal(100), concentrated, Decimal(0), SUNDAY)
    assert issuer_only is not None
    assert "below 30%" not in issuer_only
    assert "below 50%" in issuer_only
    assert floor_message(Decimal(60), Decimal(100), issuers, Decimal(0), SUNDAY) is None


def test_single_unwind_threshold_and_wave_window() -> None:
    small = Start(SUNDAY, 499_999 * 10**18)
    large = Start(SUNDAY, 500_000 * 10**18)
    assert single_unwind_message(small, USER) is None
    text = single_unwind_message(large, USER)
    assert text is not None and "$500,000.00" in text
    starts = [Start(SUNDAY - 8 * 24 * 60 * 60, 10**24), large]
    assert wave_amount(starts, SUNDAY) == large.amount


def test_state_round_trip_preserves_amounts_above_53_bits() -> None:
    amount = 5 * 10**23
    state = JuniorState(123, {position_key(USER, SUNDAY): Position(USER, SUNDAY, 9)}, [Start(SUNDAY, amount)])
    restored = decode_state(encode_state(state))
    assert restored.cursor == 123
    assert restored.starts[0].amount == amount
    assert restored.positions[position_key(USER, SUNDAY)].to_epoch == 9


def test_malformed_cache_is_refused() -> None:
    with pytest.raises(ValueError, match="unreadable"):
        decode_state("{")
    with pytest.raises(ValueError, match="unreadable"):
        decode_state('{"positions":[],"starts":[]}')
    assert decode_state(0).cursor == 0


def test_issuer_breach_alerts_while_the_book_breach_is_already_open(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    monkeypatch.setattr(
        "protocols.infinifi.junior.get_fresh_last_value_for_key_from_file",
        lambda _file, key, _age: state.get(key, 0),
    )
    monkeypatch.setattr(
        "protocols.infinifi.junior.write_last_value_with_timestamp_to_file",
        lambda _file, key, value: state.__setitem__(key, value),
    )
    monkeypatch.setattr("protocols.infinifi.junior.send_alert", lambda alert: alerts.append(alert) or True)
    books = [
        EscrowBook("0x" + "11" * 20, next(iter(FASANARA_ESCROWS)), Decimal(50)),
        EscrowBook("0x" + "22" * 20, "0x" + "55" * 20, Decimal(50)),
    ]
    # 29% of the book and 58% of the largest issuer: only the book line fails.
    check_floor(Decimal(29), books, Decimal(0), SUNDAY)
    assert len(alerts) == 1
    assert "Issuer Floor" not in alerts[0].message
    # The book line stays open. The issuer line crosses 50% on its own.
    alerts.clear()
    check_floor(Decimal(20), books, Decimal(0), SUNDAY)
    assert len(alerts) == 1
    assert "Issuer Floor" in alerts[0].message


def test_floor_amount_is_whole_dollars() -> None:
    assert token_amount(500_000 * 10**18, 18) == Decimal(500_000)


def test_skipped_unwind_delivery_does_not_acknowledge_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("protocols.infinifi.junior.send_alert", lambda _: False)
    monkeypatch.setattr("protocols.infinifi.junior.get_fresh_last_value_for_key_from_file", lambda *_: 0)
    writes: list[int] = []
    monkeypatch.setattr(
        "protocols.infinifi.junior.write_last_value_with_timestamp_to_file", lambda *args: writes.append(args[-1])
    )
    start = Start(SUNDAY, 500_000 * 10**18)
    with pytest.raises(RuntimeError, match="Telegram skipped"):
        check_flights([(USER, start)], [start], 10_000_000 * 10**18, SUNDAY)
    assert writes == []


def test_live_wave_uses_event_order_within_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    unit = 10**18
    monkeypatch.setattr("protocols.infinifi.junior.read_junior_total", lambda *_: 1_000_000 * unit)
    monkeypatch.setattr(
        "protocols.infinifi.junior.indexed_positions",
        lambda *_: [
            {"eventName": "UnwindingStarted", "blockNumber": 10, "logIndex": 0, "amount": str(90_000 * unit)},
            {"eventName": "UnwindingStarted", "blockNumber": 10, "logIndex": 2, "amount": str(15_000 * unit)},
        ],
    )
    log = _started(USER, SUNDAY, 4, 15_000 * unit)
    row = {"blockNumber": 10, "logIndex": 1, "transactionHash": "0xab"}
    assert "$105,000" in (live_unwind_message(MagicMock(), row, log) or "")
    row["logIndex"] = 3
    assert live_unwind_message(MagicMock(), row, log) is None


def test_live_wave_counts_only_indexed_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    unit = 10**18
    start_block = 22_600_000
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", str(start_block))
    monkeypatch.setattr("protocols.infinifi.junior.read_junior_total", lambda *_: 1_000_000 * unit)
    indexed = MagicMock(return_value=[])
    monkeypatch.setattr("protocols.infinifi.junior.indexed_positions", indexed)
    client = MagicMock()
    log = _started(USER, SUNDAY, 4, 15_000 * unit)
    row = {"blockNumber": start_block + 1_000, "logIndex": 1, "transactionHash": "0xab"}

    assert live_unwind_message(client, row, log) is None
    indexed.assert_called_once_with(start_block, row["blockNumber"], SUNDAY - 7 * 24 * 3600)
    client.get_contract.return_value.events.UnwindingStarted.return_value.get_logs.assert_not_called()


def _row(name: str, block: int, timestamp: int, **fields: object) -> dict:
    return {"eventName": name, "blockNumber": block, "blockTimestamp": timestamp, "account": USER, **fields}


def test_sync_reads_envio_after_the_index_start_without_rpc_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "1000")
    monkeypatch.setenv("INFINIFI_LIVE_DELIVERY", "production")
    monkeypatch.setenv("INFINIFI_LIVE_FROM_BLOCK", "1050")
    unit = 10**18
    rows = [
        _row("UnwindingStarted", 1010, SUNDAY, amount=str(600_000 * unit), epoch="4"),
        _row("UnwindingStarted", 1060, SUNDAY + 1, amount=str(700_000 * unit), epoch="2"),
        _row("Withdrawal", 1070, SUNDAY + 2, positionTimestamp=str(SUNDAY)),
    ]
    indexed = MagicMock(return_value=rows)
    monkeypatch.setattr("protocols.infinifi.junior.indexed_positions", indexed)
    client = MagicMock()
    state = JuniorState(1005, {}, [])

    opened = sync_positions(client, state, 1100)

    indexed.assert_called_once_with(1006, 1100)
    client.get_contract.assert_not_called()
    # The start after the cutover is the live subscriber's to alert.
    assert [start.amount for _user, start in opened] == [600_000 * unit]
    assert list(state.positions) == [position_key(USER, SUNDAY + 1)]
    assert state.cursor == 1100


def test_first_sync_starts_at_the_index_without_rpc_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "1000")
    monkeypatch.delenv("INFINIFI_LIVE_DELIVERY", raising=False)
    indexed = MagicMock(return_value=[_row("UnwindingStarted", 1010, SUNDAY, amount=str(10**18), epoch="4")])
    monkeypatch.setattr("protocols.infinifi.junior.indexed_positions", indexed)
    client = MagicMock()
    state = JuniorState(0, {}, [])

    sync_positions(client, state, 1020)

    indexed.assert_called_once_with(1000, 1020)
    client.get_contract.assert_not_called()
    assert list(state.positions) == [position_key(USER, SUNDAY)]


def test_floor_alert_names_untracked_unwinding(monkeypatch: pytest.MonkeyPatch) -> None:
    alerts: list = []
    monkeypatch.setattr("protocols.infinifi.junior.get_fresh_last_value_for_key_from_file", lambda *_: 0)
    monkeypatch.setattr("protocols.infinifi.junior.write_last_value_with_timestamp_to_file", lambda *_: None)
    monkeypatch.setattr("protocols.infinifi.junior.send_alert", lambda alert: alerts.append(alert) or True)
    books = [EscrowBook("0x" + "11" * 20, "0x" + "55" * 20, Decimal(100))]
    check_floor(Decimal(10), books, Decimal(0), SUNDAY, Decimal(3_560_000))
    assert "left out of the floor: $3,560,000.00" in alerts[0].message
