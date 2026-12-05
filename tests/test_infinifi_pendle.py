from decimal import Decimal

from protocols.infinifi.pendle import HOLD_AFTER_SECONDS, check_pendle, hold_message, loss_message

MATURITY = 1_796_860_800  # 10 December 2026 00:00 UTC
BLOCK = 26_000_000


def test_loss_requires_both_floors() -> None:
    assert loss_message(Decimal(100_000), Decimal(98_000), Decimal(0), Decimal(0), MATURITY, BLOCK) is None
    assert loss_message(Decimal(1_000_000), Decimal(990_000), Decimal(0), Decimal(0), MATURITY, BLOCK) is None
    text = loss_message(Decimal(1_000_000), Decimal(980_000), Decimal(0), Decimal(0), MATURITY, BLOCK)
    assert text is not None
    assert "$1,000,000.00 to $980,000.00" in text
    assert "−2.00%" in text


def test_loss_ignores_an_increase_and_a_missing_baseline() -> None:
    assert loss_message(Decimal(0), Decimal(100_000), Decimal(0), Decimal(0), MATURITY, BLOCK) is None
    assert loss_message(Decimal(100_000), Decimal(100_000), Decimal(0), Decimal(0), MATURITY, BLOCK) is None


def test_usdc_withdrawal_is_not_a_loss() -> None:
    # Assets and withdrawable USDC fall by the same million.
    assert (
        loss_message(Decimal(9_000_000), Decimal(8_000_000), Decimal(2_000_000), Decimal(1_000_000), MATURITY, BLOCK)
        is None
    )
    text = loss_message(Decimal(9_000_000), Decimal(8_000_000), Decimal(1_000_000), Decimal(800_000), MATURITY, BLOCK)
    assert text is not None
    assert "$800,000.00 of that drop is not explained" in text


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
    monkeypatch.setattr("protocols.infinifi.pendle.get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        "protocols.infinifi.pendle.write_last_value_with_timestamp_to_file",
        lambda _f, key, value: state.__setitem__(key, value),
    )
    monkeypatch.setattr("protocols.infinifi.pendle.send_alert", alerts.append)

    check_pendle(
        MATURITY, Decimal(9_000_000), Decimal(0), Decimal(9_000_000), "PT-reUSD-10DEC2026", BLOCK, now=MATURITY - 10
    )
    assert alerts == []

    check_pendle(
        MATURITY, Decimal(8_000_000), Decimal(0), Decimal(9_000_000), "PT-reUSD-10DEC2026", BLOCK, now=MATURITY + 1
    )
    assert len(alerts) == 1
    assert alerts[0].dispatch is False

    check_pendle(
        MATURITY,
        Decimal(8_000_000),
        Decimal(0),
        Decimal(9_000_000),
        "PT-reUSD-10DEC2026",
        BLOCK,
        now=MATURITY + HOLD_AFTER_SECONDS,
    )
    assert len(alerts) == 2
    assert alerts[1].severity.name == "MEDIUM"
