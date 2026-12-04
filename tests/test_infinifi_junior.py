from datetime import UTC, datetime
from decimal import Decimal

import pytest

from protocols.infinifi.common import token_amount
from protocols.infinifi.junior import (
    FASANARA_ESCROWS,
    EscrowBook,
    JuniorState,
    Position,
    Start,
    apply_logs,
    decode_state,
    encode_state,
    epoch_of,
    epoch_start,
    floor_message,
    issuer_books,
    locked_floor,
    position_key,
    reduce_logs,
    single_unwind_message,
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


def test_floor_amount_is_whole_dollars() -> None:
    assert token_amount(500_000 * 10**18, 18) == Decimal(500_000)
