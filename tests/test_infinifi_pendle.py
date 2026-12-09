from decimal import Decimal
from unittest.mock import MagicMock

from protocols.infinifi import pendle
from protocols.infinifi.pendle import HOLD_AFTER_SECONDS, check_pendle, hold_message, loss_message

MATURITY = 1_796_860_800  # 10 December 2026 00:00 UTC
BLOCK = 26_000_000


def test_loss_requires_both_floors() -> None:
    assert loss_message(Decimal(100_000), Decimal(98_000), Decimal(0), MATURITY, BLOCK) is None
    assert loss_message(Decimal(1_000_000), Decimal(990_000), Decimal(0), MATURITY, BLOCK) is None
    text = loss_message(Decimal(1_000_000), Decimal(980_000), Decimal(0), MATURITY, BLOCK)
    assert text is not None
    assert "$1,000,000.00 to $980,000.00" in text
    assert "−2.00%" in text


def test_loss_ignores_an_increase_and_a_missing_baseline() -> None:
    assert loss_message(Decimal(0), Decimal(100_000), Decimal(0), MATURITY, BLOCK) is None
    assert loss_message(Decimal(100_000), Decimal(100_000), Decimal(0), MATURITY, BLOCK) is None


def test_booked_withdrawal_is_excluded_from_the_loss() -> None:
    assert loss_message(Decimal(9_000_000), Decimal(8_000_000), Decimal(1_000_000), MATURITY, BLOCK) is None
    text = loss_message(Decimal(9_000_000), Decimal(8_000_000), Decimal(200_000), MATURITY, BLOCK)
    assert text is not None
    assert "$800,000.00 of that drop is unexplained" in text


def test_booked_withdrawals_include_reusd_converted_and_removed_between_samples() -> None:
    client = MagicMock()
    logs = client.get_contract.return_value.events.AssetsUpdated.return_value.get_logs
    logs.return_value = [
        {"args": {"assetsBefore": 9000000 * 10**6, "assetsAfter": 9000000 * 10**6}},
        {"args": {"assetsBefore": 9000000 * 10**6, "assetsAfter": 8800000 * 10**6}},
    ]
    withdrawn = pendle.booked_withdrawals(client, BLOCK, BLOCK + 1, 6)
    assert withdrawn == Decimal(200_000)
    assert loss_message(Decimal(9_000_000), Decimal(8_800_000), withdrawn, MATURITY, BLOCK + 1) is None


def test_hold_waits_a_week_and_ignores_dust() -> None:
    assert hold_message(Decimal(5_000), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS - 1) is None
    assert hold_message(Decimal(999), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS) is None
    text = hold_message(Decimal(1_000), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS)
    assert text is not None
    assert "1,000.00 PT-reUSD-10DEC2026" in text
    assert "7 days" in text


def test_check_is_quiet_before_maturity_and_alerts_after(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []

    def send(alert: object) -> bool:
        alerts.append(alert)
        return True

    monkeypatch.setattr(pendle, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        pendle, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(pendle, "send_alert", send)
    pt_balance, pt_symbol = Decimal(9_000_000), "PT-reUSD-10DEC2026"

    check_pendle(MATURITY, Decimal(9_000_000), pt_balance, pt_symbol, BLOCK, MATURITY - 10, None, Decimal(0))
    assert alerts == []
    previous = pendle.previous_snapshot()
    assert previous == (BLOCK, Decimal(9_000_000))

    check_pendle(MATURITY, Decimal(8_000_000), pt_balance, pt_symbol, BLOCK + 1, MATURITY + 1, previous, Decimal(0))
    assert len(alerts) == 1
    assert alerts[0].dispatch is False

    check_pendle(
        MATURITY,
        Decimal(8_000_000),
        pt_balance,
        pt_symbol,
        BLOCK + 2,
        MATURITY + HOLD_AFTER_SECONDS,
        pendle.previous_snapshot(),
        Decimal(0),
    )
    assert len(alerts) == 2
    assert alerts[1].severity.name == "MEDIUM"
