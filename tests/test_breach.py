"""Tests for utils.breach."""

from decimal import Decimal
from functools import partial

import pytest

from utils import alert_reminder, breach
from utils.alert import Alert, AlertSeverity

LOW, HIGH, CRITICAL = AlertSeverity.LOW, AlertSeverity.HIGH, AlertSeverity.CRITICAL
D = Decimal
KEY = "TEST_BREACH"


class Telegram:
    """In-memory cache and Telegram."""

    def __init__(self) -> None:
        self.cache: dict[str, str] = {}
        self.sent: list[Alert] = []
        self.deliver = True

    def send(self, alert: Alert) -> bool:
        if self.deliver:
            self.sent.append(alert)
        return self.deliver

    def severities(self) -> list[AlertSeverity]:
        """Return and clear the severities sent so far."""
        result = [alert.severity for alert in self.sent]
        self.sent.clear()
        return result


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> Telegram:
    fake = Telegram()
    for module in (breach, alert_reminder):
        monkeypatch.setattr(module, "get_last_value_for_key_from_file", lambda _file, key: fake.cache.get(key, 0))
        monkeypatch.setattr(
            module, "write_last_value_to_file", lambda _file, key, value: fake.cache.__setitem__(key, str(value))
        )
        monkeypatch.setattr(module, "send_alert", fake.send)
    return fake


def alert(severity: AlertSeverity) -> Alert:
    return Alert(severity, "breach", "test")


def test_breach_alerts_once_then_on_escalation_and_after_recovery(telegram: Telegram) -> None:
    breach.update_breach(KEY, alert(HIGH))
    breach.update_breach(KEY, alert(HIGH))
    assert telegram.severities() == [HIGH]

    breach.update_breach(KEY, alert(CRITICAL))
    breach.update_breach(KEY, alert(HIGH))  # easing off is not a new alert
    assert telegram.severities() == [CRITICAL]
    assert breach.latched(KEY) == (HIGH, "")

    breach.update_breach(KEY, None)
    assert breach.latched(KEY) == (None, "")
    breach.update_breach(KEY, alert(HIGH))
    assert telegram.severities() == [HIGH]


def test_medium_ranks_between_low_and_high(telegram: Telegram) -> None:
    breach.update_breach(KEY, alert(AlertSeverity.MEDIUM))
    breach.update_breach(KEY, alert(LOW))  # easing off is not a new alert
    breach.update_breach(KEY, alert(AlertSeverity.MEDIUM))
    breach.update_breach(KEY, alert(HIGH))

    assert telegram.severities() == [AlertSeverity.MEDIUM, AlertSeverity.MEDIUM, HIGH]


def test_changed_detail_alerts_again_at_the_same_severity(telegram: Telegram) -> None:
    breach.update_breach(KEY, alert(HIGH), "a")
    breach.update_breach(KEY, alert(HIGH), "a")
    breach.update_breach(KEY, alert(HIGH), "a, b")

    assert telegram.severities() == [HIGH, HIGH]
    assert breach.latched(KEY) == (HIGH, "a, b")


def test_undelivered_alert_is_not_latched(telegram: Telegram) -> None:
    telegram.deliver = False
    with pytest.raises(RuntimeError, match="test alert"):
        breach.update_breach(KEY, alert(HIGH))
    assert breach.latched(KEY) == (None, "")

    telegram.deliver = True
    breach.update_breach(KEY, alert(HIGH))
    assert telegram.severities() == [HIGH]


def test_band_severity_holds_a_level_until_it_recovers_by_the_margin() -> None:
    ratio = partial(breach.band_severity, high=D("1.20"), critical=D("1.05"), margin=D("0.02"))

    assert ratio(D("1.21"), None) is None
    assert ratio(D("1.19"), None) is HIGH
    assert ratio(D("1.21"), HIGH) is HIGH
    assert ratio(D("1.22"), HIGH) is None
    assert ratio(D("1.06"), CRITICAL) is CRITICAL
    assert ratio(D("1.07"), CRITICAL) is HIGH


def test_band_severity_above_treats_high_values_as_bad() -> None:
    share = partial(breach.band_severity, low=D("0.90"), high=D("0.95"), margin=D("0.01"), above=True)

    assert share(D("0.90"), None) is None
    assert share(D("0.91"), None) is LOW
    assert share(D("0.96"), None) is HIGH
    assert share(D("0.945"), HIGH) is HIGH
    assert share(D("0.94"), HIGH) is LOW
