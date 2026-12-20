"""Behavioral tests for the Tenderly monthly quota monitor."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from utils.tenderly import quota, usage

MONTH_START = int(datetime(2030, 12, 1, tzinfo=UTC).timestamp())
MONTH_END = int(datetime(2031, 1, 1, tzinfo=UTC).timestamp())
# Ten full days into a 31-day month.
NOW = MONTH_START + 10 * quota.DAY_SECONDS
QUOTA = 3_100
SECRET_DETAILS = ("secret-project", "2,500", "2500", "81%", "3,100", "3100")


def daily(used: float) -> dict[int, float]:
    """Spread month-to-date usage evenly over the ten elapsed days."""
    return {MONTH_START + day * quota.DAY_SECONDS: used / 10 for day in range(10)}


def hourly(per_day: float, now: int = NOW) -> dict[int, float]:
    """Build a week of hourly buckets at a constant daily rate."""
    return {now - offset * quota.HOUR_SECONDS: per_day / 24 for offset in range(1, 24 * 7)}


def payload(history: dict[int, float]) -> dict[str, Any]:
    """Wrap a history in the provider's organization-wide response shape."""
    points = [{"timestamp": timestamp, "value": value} for timestamp, value in history.items()]
    return {"timeseries": [{"labels": {}, "usages": {"TUsConsumed": points}}]}


class Monitor:
    """In-memory replacement for usage data, time, delivery and state."""

    def __init__(self) -> None:
        self.now = NOW
        self.used = 1_000.0
        self.per_day = 50.0
        self.state: dict[str, str] = {}
        self.reminder_due = False
        self.send = MagicMock(return_value=True)
        self.mark = MagicMock()
        self.fetch = MagicMock(side_effect=self._fetch)

    def _fetch(self, account: str, timespan: str = "1w", group_by: str | None = None) -> dict[str, Any]:
        return payload(daily(self.used) if timespan == "current_month" else hourly(self.per_day, self.now))

    def run(self, used: float, per_day: float = 50) -> int:
        """Check the quota at the given usage and return how many alerts it sent."""
        self.used, self.per_day = used, per_day
        self.send.reset_mock()
        quota.check_quota()
        return self.send.call_count


@pytest.fixture
def monitor(monkeypatch: pytest.MonkeyPatch) -> Monitor:
    """Replace every network, clock and persistence boundary."""
    fake = Monitor()
    monkeypatch.setenv("TENDERLY_ACCOUNT", "test-account")
    monkeypatch.setenv("TENDERLY_MONTHLY_TU_QUOTA", str(QUOTA))
    monkeypatch.setenv("TELEGRAM_CHAT_ID_YEARN_MAINTENANCE", "test-chat")
    monkeypatch.delenv("TELEGRAM_TEST_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_TOPIC_ID_YEARN_MAINTENANCE", raising=False)
    monkeypatch.setattr(quota.time, "time", lambda: fake.now)
    monkeypatch.setattr(quota, "fetch_usage", fake.fetch)
    monkeypatch.setattr(quota, "top_projects", lambda *args: "Top projects (TUs):\n- secret-project: 2,000 (80%)\n")
    monkeypatch.setattr(usage, "send_telegram_message", fake.send)
    monkeypatch.setattr(quota, "reminder_due", lambda key, severity: fake.reminder_due)
    monkeypatch.setattr(quota, "mark_alert_sent", fake.mark)
    monkeypatch.setattr(quota.store, "state_get", lambda namespace, key: fake.state.get(key))
    monkeypatch.setattr(quota.store, "state_set", lambda namespace, key, value: fake.state.update({key: value}))
    return fake


@pytest.mark.parametrize(
    ("used", "per_day", "level"),
    [
        (1_000, 99, quota.QuotaLevel.OK),
        (1_000, 101, quota.QuotaLevel.PROJECTED),
        (2_479, 0, quota.QuotaLevel.OK),
        (2_480, 0, quota.QuotaLevel.WARNING),
        (3_100, 0, quota.QuotaLevel.EXCEEDED),
    ],
)
def test_levels(used: float, per_day: float, level: quota.QuotaLevel) -> None:
    """Usage and the projection each map to the most urgent level."""
    check = quota.evaluate_quota(daily(used), hourly(per_day), QUOTA, NOW)
    assert check.projected == pytest.approx(used + 21 * per_day)
    assert check.level is level


def test_projection_uses_only_the_last_72_hours() -> None:
    """Older traffic neither hides nor prolongs a change in usage."""
    history = hourly(50)
    # NOW is on the hour, so the newest bucket has not settled and is not used either.
    for timestamp in sorted(history)[:-73]:
        history[timestamp] = 1_000_000
    assert quota.evaluate_quota(daily(1_000), history, QUOTA, NOW).projected == pytest.approx(2_050)


def test_month_bounds_across_year_end() -> None:
    """December ends at the start of January."""
    assert quota._month_bounds(NOW) == (MONTH_START, MONTH_END)


@pytest.mark.parametrize("missing", ["day", "hour"])
def test_incomplete_history_fails(missing: str) -> None:
    """Missing buckets would understate usage, so they are errors."""
    month, hours = daily(1_000), hourly(50)
    if missing == "day":
        del month[MONTH_START + 3 * quota.DAY_SECONDS]
    else:
        del hours[NOW - 5 * quota.HOUR_SECONDS]
    with pytest.raises(ValueError, match="stale or missing"):
        quota.evaluate_quota(month, hours, QUOTA, NOW)


@pytest.mark.parametrize("today", [None, 10.0])
def test_missing_or_lagging_current_day_uses_settled_hours(today: float | None) -> None:
    """A late daily bucket must not hide usage the hourly history already shows."""
    now = NOW + 12 * quota.HOUR_SECONDS + quota.SETTLE_SECONDS
    month = daily(1_000)
    if today is not None:
        month[NOW] = today
    check = quota.evaluate_quota(month, hourly(4_800, now - quota.SETTLE_SECONDS), QUOTA, now)
    assert check.used == pytest.approx(1_000 + 12 * 200)
    assert check.level is quota.QuotaLevel.EXCEEDED


def test_alerts_once_per_level(monitor: Monitor) -> None:
    """Each rise alerts once, and an unchanged level stays quiet between reminders."""
    assert monitor.run(1_000) == 0
    assert monitor.run(1_000, per_day=150) == 1
    assert monitor.run(1_000, per_day=150) == 0
    assert monitor.run(2_500) == 1
    assert monitor.run(2_500) == 0
    assert monitor.run(3_200) == 1
    assert monitor.mark.call_count == 3


def test_reminds_while_the_breach_lasts(monitor: Monitor) -> None:
    """A lasting breach repeats when its reminder is due and is marked as one."""
    monitor.run(2_500)
    monitor.reminder_due = True
    assert monitor.run(2_500) == 1
    message = monitor.send.call_args.args[0]
    assert message.startswith(quota.REMINDER_PREFIX)
    assert monitor.send.call_args.kwargs["history_message"].startswith(quota.REMINDER_PREFIX)


def test_projection_near_the_limit_does_not_flap(monitor: Monitor) -> None:
    """A projection must fall clearly below the quota before it can alert again."""
    assert monitor.run(1_000, per_day=101) == 1
    assert monitor.run(1_000, per_day=99) == 0
    assert monitor.run(1_000, per_day=101) == 0
    assert monitor.run(1_000, per_day=50) == 0
    assert monitor.run(1_000, per_day=101) == 1


@pytest.mark.parametrize(("used", "raised"), [(2_500, 6_000), (3_200, 6_000), (2_635, 3_409)])
def test_raised_quota_rearms_projection(
    monitor: Monitor, monkeypatch: pytest.MonkeyPatch, used: float, raised: int
) -> None:
    """A raised quota starts over, even when usage stays just below its warning level."""
    assert monitor.run(used, per_day=0) == 1
    monkeypatch.setenv("TENDERLY_MONTHLY_TU_QUOTA", str(raised))
    assert monitor.run(used, per_day=(raised * 0.97 - used) / 21) == 0
    assert monitor.run(used, per_day=(raised * 1.02 - used) / 21) == 1
    assert quota.HEADLINES[quota.QuotaLevel.PROJECTED] in monitor.send.call_args.args[0]
    assert monitor.mark.call_count == 2


@pytest.mark.parametrize("per_day", [0, 50])
@pytest.mark.parametrize(("breach", "dip"), [(2_490, 2_470), (3_110, 3_090)])
def test_usage_near_a_threshold_does_not_flap(monitor: Monitor, breach: float, dip: float, per_day: float) -> None:
    """A downward correction in reported usage does not repeat the alert, whatever the projection."""
    assert monitor.run(breach, per_day) == 1
    assert monitor.run(dip, per_day) == 0
    assert monitor.run(breach, per_day) == 0


def test_failed_delivery_is_retried(monitor: Monitor) -> None:
    """A skipped or failed send does not latch the level."""
    monitor.send.return_value = False
    assert monitor.run(2_500) == 1
    assert not monitor.state
    monitor.mark.assert_not_called()
    monitor.send.return_value = True
    assert monitor.run(2_500) == 1


def test_alert_details_stay_private(monitor: Monitor) -> None:
    """Only the maintenance chat gets figures and project names."""
    monitor.run(2_500)
    message, channel = monitor.send.call_args.args
    kwargs = monitor.send.call_args.kwargs
    assert channel == "yearn_maintenance"
    assert "secret-project" in message and "2,500 of 3,100 TUs (81%)" in message
    assert kwargs["origin_protocol"] == "yearn-internal"
    assert kwargs["severity"] == "HIGH"
    assert not any(detail in kwargs["history_message"] for detail in SECRET_DETAILS)


@pytest.mark.parametrize("override", ["TELEGRAM_TEST_CHAT_ID", "TELEGRAM_TOPIC_ID_YEARN_MAINTENANCE"])
def test_rerouted_alert_gets_no_details(monitor: Monitor, monkeypatch: pytest.MonkeyPatch, override: str) -> None:
    """Both settings make Telegram deliver somewhere other than the maintenance chat."""
    monkeypatch.setenv(override, "123")
    monitor.run(2_500)
    assert not any(detail in monitor.send.call_args.args[0] for detail in SECRET_DETAILS)


def test_public_fallback_gets_no_details(monitor: Monitor, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a maintenance chat the public Yearn channel gets only the headline."""
    monkeypatch.delenv("TELEGRAM_CHAT_ID_YEARN_MAINTENANCE")
    monitor.run(2_500)
    message, channel = monitor.send.call_args.args
    assert channel == "yearn"
    assert not any(detail in message for detail in SECRET_DETAILS)


@pytest.mark.parametrize("value", [None, ""])
def test_unset_quota_uses_the_default(monitor: Monitor, monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """A deployment without a configured quota is still monitored."""
    if value is None:
        monkeypatch.delenv("TENDERLY_MONTHLY_TU_QUOTA")
    else:
        monkeypatch.setenv("TENDERLY_MONTHLY_TU_QUOTA", value)
    assert monitor.run(quota.DEFAULT_MONTHLY_TU_QUOTA * 0.79, per_day=0) == 0
    assert monitor.run(quota.DEFAULT_MONTHLY_TU_QUOTA * 0.81, per_day=0) == 1


@pytest.mark.parametrize("value", ["abc-private", "0", "-5"])
def test_invalid_quota_error_hides_the_value(monitor: Monitor, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Crash alerts quote exception text, so the configured value stays out of it."""
    monkeypatch.setenv("TENDERLY_MONTHLY_TU_QUOTA", value)
    with pytest.raises(ValueError, match="positive whole number") as error:
        quota.check_quota()
    assert value not in str(error.value)


def test_first_day_of_month_is_skipped(monitor: Monitor) -> None:
    """Early in the month the provider may have no buckets yet."""
    monitor.now = MONTH_START + quota.DAY_SECONDS - 1
    quota.check_quota()
    monitor.fetch.assert_not_called()


def test_dry_run_has_no_side_effects(monitor: Monitor) -> None:
    """A dry run neither sends nor latches a breach."""
    monitor.used = 2_500
    quota.check_quota(dry_run=True)
    monitor.send.assert_not_called()
    assert not monitor.state
