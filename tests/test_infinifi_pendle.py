from decimal import Decimal
from unittest.mock import MagicMock

from protocols.infinifi import pendle
from protocols.infinifi.pendle import HOLD_AFTER_SECONDS, check_pendle, hold_message

MATURITY = 1_796_860_800  # 10 December 2026 00:00 UTC
BLOCK = 26_000_000


def test_hold_waits_a_week_and_ignores_dust() -> None:
    assert (
        hold_message(Decimal(5_000), Decimal(5_000), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS - 1)
        is None
    )
    assert (
        hold_message(Decimal(999), Decimal(999), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS) is None
    )
    text = hold_message(Decimal(0), Decimal(1_000), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS)
    assert text is not None
    assert "1,000.00 PT-reUSD-10DEC2026" in text
    assert "7 days" in text
    redeemed = hold_message(
        Decimal(9_000_000), Decimal(0), "PT-reUSD-10DEC2026", MATURITY, MATURITY + HOLD_AFTER_SECONDS
    )
    assert redeemed is not None
    assert "$9,000,000.00" in redeemed


def test_check_is_quiet_before_maturity_and_alerts_once_after_a_week(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    monkeypatch.setattr(pendle, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        pendle, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(pendle, "send_alert", lambda alert: alerts.append(alert) or True)
    assets, pt_balance, pt_symbol = Decimal(9_000_000), Decimal(9_000_000), "PT-reUSD-10DEC2026"

    check_pendle(MATURITY, assets, pt_balance, pt_symbol, MATURITY - 10)
    check_pendle(MATURITY, assets, pt_balance, pt_symbol, MATURITY + 1)
    assert alerts == []

    check_pendle(MATURITY, assets, pt_balance, pt_symbol, MATURITY + HOLD_AFTER_SECONDS)
    check_pendle(MATURITY, Decimal(9_000_000), Decimal(0), pt_symbol, MATURITY + HOLD_AFTER_SECONDS + 3600)
    assert len(alerts) == 1
    assert alerts[0].severity.name == "MEDIUM"


def test_main_reads_no_logs(monkeypatch) -> None:
    client = MagicMock()
    client.eth.get_block.return_value = {"number": BLOCK, "timestamp": MATURITY + 1}
    monkeypatch.setattr(pendle.ChainManager, "get_client", lambda _chain: client)
    monkeypatch.setattr(pendle, "_read", lambda *_: (MATURITY, Decimal(1), 6, Decimal(1), "PT"))
    monkeypatch.setattr(pendle, "check_pendle", MagicMock())
    pendle.main()
    client.get_contract.return_value.events.AssetsUpdated.return_value.get_logs.assert_not_called()
