from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from protocols.lido.steth import main as monitor
from protocols.lido.steth.quotes import CURVE, CURVE_NG, UNISWAP, WEI_PER_ETH, Quotes
from utils.alert import AlertSeverity


@pytest.fixture
def send_alert(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    """Capture alerts while using a real cache isolated from other monitors."""
    monkeypatch.setenv("CACHE_BACKEND", "file")
    monkeypatch.setattr(monitor, "cache_filename", str(tmp_path / "cache-id.txt"))
    send = Mock(return_value=True)
    monkeypatch.setattr(monitor, "send_alert", send)
    return send


def _sell_quotes(curve_exit: str | None = "998.53221", curve_ng_exit: str | None = "997.86151") -> Quotes:
    """Build the 16:05 quote sample with optional replacement exit quotes."""
    return {
        (CURVE, 1): int(Decimal("0.99869") * WEI_PER_ETH),
        (CURVE, 100): int(Decimal("99.86726") * WEI_PER_ETH),
        (CURVE, 1000): int(Decimal(curve_exit) * WEI_PER_ETH) if curve_exit is not None else None,
        (CURVE_NG, 1000): int(Decimal(curve_ng_exit) * WEI_PER_ETH) if curve_ng_exit is not None else None,
        (UNISWAP, 100): int(Decimal("99.87016") * WEI_PER_ETH),
    }


def test_small_trade_discount_alert_is_silent_and_deduplicated(send_alert: Mock) -> None:
    """Send one silent alert with every quote when both venues cross 10 bp."""
    quotes = _sell_quotes()
    quotes[UNISWAP, 100] = 100 * WEI_PER_ETH
    monitor.update_alert_state(quotes, 1, 50)
    send_alert.assert_not_called()

    monitor.update_alert_state(_sell_quotes(), 2, 50)
    monitor.update_alert_state(_sell_quotes(), 3, 50)
    send_alert.assert_called_once()
    alert = send_alert.call_args.args[0]
    assert alert.severity is AlertSeverity.LOW
    assert len([line for line in alert.message.splitlines() if "→" in line]) == 5

    monitor.update_alert_state(quotes, 4, 50)
    monitor.update_alert_state(_sell_quotes(), 5, 50)
    assert send_alert.call_count == 2


def test_best_exit_controls_breach_and_recovery(send_alert: Mock) -> None:
    """Keep the breach active during outages and until the recovery threshold is reached."""
    monitor.update_alert_state(_sell_quotes("990", "997"), 1, 50)
    monitor.update_alert_state(_sell_quotes("990", "994"), 2, 50)
    monitor.update_alert_state(_sell_quotes("988", "993"), 3, 50)
    with pytest.raises(RuntimeError, match="No 1,000 stETH exit quote"):
        monitor.update_alert_state(_sell_quotes(None, None), 4, 50)
    monitor.update_alert_state(_sell_quotes("990", "995"), 5, 50)
    monitor.update_alert_state(_sell_quotes("990", "994"), 6, 50)
    monitor.update_alert_state(_sell_quotes(None, "995.4"), 7, 50)
    monitor.update_alert_state(_sell_quotes(None, "995.5"), 8, 50)
    monitor.update_alert_state(_sell_quotes("994", "993"), 9, 50)

    alerts = [call.args[0] for call in send_alert.call_args_list]
    assert [alert.severity for alert in alerts] == [
        AlertSeverity.LOW,
        AlertSeverity.HIGH,
        AlertSeverity.LOW,
        AlertSeverity.HIGH,
    ]
    assert "Best 1,000 stETH exit · Curve stETH-ng · +60.00 bp vs 50 bp budget" in alerts[1].message
    assert "back within budget" in alerts[2].message
    assert "quote unavailable" in alerts[2].message


def test_missing_exit_quote_cannot_confirm_new_breach(send_alert: Mock) -> None:
    """A missing exit quote could still be better than the quote above budget."""
    monitor.update_alert_state(_sell_quotes("994", None), 1, 50)
    monitor.update_alert_state(_sell_quotes(None, "994"), 2, 50)
    monitor.update_alert_state(_sell_quotes("994", "995"), 3, 50)
    send_alert.assert_called_once()
    assert send_alert.call_args.args[0].severity is AlertSeverity.LOW

    monitor.update_alert_state(_sell_quotes("994", "994"), 4, 50)
    assert send_alert.call_count == 2
    assert send_alert.call_args.args[0].severity is AlertSeverity.HIGH


def test_exit_recovery_with_missing_cross_check_keeps_discount_latched(send_alert: Mock) -> None:
    """A missing small quote on exit recovery does not start a second discount episode."""
    monitor.update_alert_state(_sell_quotes(), 1, 50)
    monitor.update_alert_state(_sell_quotes("990", "994"), 2, 50)
    recovering = _sell_quotes()
    recovering[UNISWAP, 100] = None
    monitor.update_alert_state(recovering, 3, 50)
    monitor.update_alert_state(_sell_quotes(), 4, 50)
    assert send_alert.call_count == 3
    assert "back within budget" in send_alert.call_args.args[0].message


def test_failed_alert_delivery_retries(send_alert: Mock) -> None:
    """Only acknowledge a breach after delivery succeeds."""
    send_alert.side_effect = [False, True]
    for block_number in range(1, 4):
        monitor.update_alert_state(_sell_quotes("990", "994"), block_number, 50)

    assert send_alert.call_count == 2
    assert all(call.args[0].severity is AlertSeverity.HIGH for call in send_alert.call_args_list)
