import pytest

import utils.alert_latch as latch
from utils.alert import Alert, AlertSeverity
from utils.telegram import TelegramError


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], list[Alert]]:
    """Back the latch with an in-memory cache and capture sent alerts."""
    cache: dict[str, str] = {}
    alerts: list[Alert] = []
    monkeypatch.setattr(latch, "get_last_value_for_key_from_file", lambda _filename, key: cache.get(key, 0))
    monkeypatch.setattr(
        latch, "write_last_value_to_file", lambda _filename, key, value: cache.__setitem__(key, str(value))
    )
    monkeypatch.setattr(latch, "send_alert", alerts.append)
    return cache, alerts


def alert(message: str = "x") -> Alert:
    return Alert(AlertSeverity.HIGH, message, "cap")


def test_escalation_alerts_on_rise_only_and_rearms_after_drop(harness: tuple[dict[str, str], list[Alert]]) -> None:
    cache, alerts = harness

    for rank in [0, 1, 1, 2, 2, 1, 2, 0, 1]:
        latch.alert_on_escalation("k", rank, alert(str(rank)) if rank else None)

    assert [a.message for a in alerts] == ["1", "2", "2", "1"]
    assert cache["k"] == "1"


def test_escalation_requires_alert_for_positive_rank(harness: tuple[dict[str, str], list[Alert]]) -> None:
    with pytest.raises(ValueError, match="needs an alert"):
        latch.alert_on_escalation("k", 1, None)


def test_change_alerts_on_new_contents_and_rearms_when_cleared(harness: tuple[dict[str, str], list[Alert]]) -> None:
    cache, alerts = harness

    for fingerprint in ["", "a", "a", "a,b", "", "a"]:
        latch.alert_on_change("k", fingerprint, alert(fingerprint) if fingerprint else None)

    assert [a.message for a in alerts] == ["a", "a,b", "a"]
    assert cache["k"] == "a"


def test_change_can_store_first_fingerprint_silently(harness: tuple[dict[str, str], list[Alert]]) -> None:
    cache, alerts = harness

    latch.alert_on_change("k", "a", alert("a"), alert_on_first=False)
    latch.alert_on_change("k", "a", alert("a"), alert_on_first=False)
    latch.alert_on_change("k", "b", alert("b"), alert_on_first=False)

    assert [a.message for a in alerts] == ["b"]
    assert cache["k"] == "b"


def test_run_alert_check_continues_after_telegram_error() -> None:
    seen: list[str] = []

    def fail() -> None:
        seen.append("failed")
        raise TelegramError("down")

    latch.run_alert_check(fail)
    latch.run_alert_check(lambda: seen.append("next"))

    assert seen == ["failed", "next"]


def test_run_alert_check_reraises_other_errors() -> None:
    def fail() -> None:
        raise RuntimeError("rpc")

    with pytest.raises(RuntimeError, match="rpc"):
        latch.run_alert_check(fail)
