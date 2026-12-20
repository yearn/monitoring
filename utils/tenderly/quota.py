"""Warn before the organization runs out of its monthly Tenderly TU quota."""

import argparse
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum

from dotenv import load_dotenv

from utils import store
from utils.alert import AlertSeverity
from utils.alert_reminder import REMINDER_PREFIX, mark_alert_sent, reminder_due
from utils.logger import get_logger
from utils.tenderly.usage import (
    ALERT_PROTOCOL,
    HOUR_SECONDS,
    PROTOCOL,
    SETTLE_SECONDS,
    fetch_usage,
    parse_history,
    send_private_alert,
    top_projects,
    usage_dashboard_url,
)

load_dotenv()

logger = get_logger("tenderly.quota")
STATE_NAMESPACE = "tenderly_quota"
DAY_SECONDS = 24 * HOUR_SECONDS
# The organization's plan allowance. Override with TENDERLY_MONTHLY_TU_QUOTA if the plan changes.
DEFAULT_MONTHLY_TU_QUOTA = 1_000_000_000
WARNING_RATIO = 0.8
# Three days smooth out daily swings while still catching a sustained jump early.
RATE_HOURS = 72
# An alert clears only below this share of its threshold, so a value hovering
# around the limit does not alert again on every crossing.
RECOVERY_RATIO = 0.95
SEVERITY = AlertSeverity.HIGH


class QuotaLevel(IntEnum):
    """How close the month is to its quota, in ascending urgency."""

    OK = 0
    PROJECTED = 1
    WARNING = 2
    EXCEEDED = 3


HEADLINES = {
    QuotaLevel.PROJECTED: "Tenderly monthly TU quota is projected to run out",
    QuotaLevel.WARNING: f"Tenderly monthly TU quota is over {WARNING_RATIO:.0%} used",
    QuotaLevel.EXCEEDED: "Tenderly monthly TU quota is used up",
}


@dataclass(frozen=True)
class QuotaCheck:
    """Month-to-date TUs and the month-end projection against the quota."""

    month_start: int
    month_end: int
    used: float
    projected: float
    quota: int

    @property
    def level(self) -> QuotaLevel:
        """The most urgent condition that currently holds."""
        if self.used >= self.quota:
            return QuotaLevel.EXCEEDED
        if self.used >= self.quota * WARNING_RATIO:
            return QuotaLevel.WARNING
        if self.projected > self.quota:
            return QuotaLevel.PROJECTED
        return QuotaLevel.OK


def _monthly_quota() -> int:
    """Read the TU quota, or the default when unset. The error never quotes the value."""
    raw = os.getenv("TENDERLY_MONTHLY_TU_QUOTA")
    if not raw:
        return DEFAULT_MONTHLY_TU_QUOTA
    try:
        quota = int(raw)
    except ValueError:
        quota = 0
    if quota <= 0:
        raise ValueError("TENDERLY_MONTHLY_TU_QUOTA must be a positive whole number of TUs")
    return quota


def _month_bounds(now: int) -> tuple[int, int]:
    """Return the UTC start of the current and next calendar month."""
    start = datetime.fromtimestamp(now, UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return int(start.timestamp()), int(start.replace(year=year, month=month).timestamp())


def evaluate_quota(month: dict[int, float], hourly: dict[int, float], quota: int, now: int) -> QuotaCheck:
    """Project month-end usage from the average of the last 72 settled hours.

    Args:
        month: Daily TUs for the current month by bucket start.
        hourly: Hourly TUs covering at least the last 72 settled hours.
        quota: Monthly TU quota.
        now: Current Unix timestamp.

    Raises:
        ValueError: When either history is stale or incomplete, which would understate usage.
    """
    start, end = _month_bounds(now)
    today = now // DAY_SECONDS * DAY_SECONDS
    if any(day not in month for day in range(start, today, DAY_SECONDS)):
        raise ValueError("Tenderly monthly usage history is stale or missing a day")
    latest_hour = (now - SETTLE_SECONDS) // HOUR_SECONDS * HOUR_SECONDS - HOUR_SECONDS
    hours = [latest_hour - offset * HOUR_SECONDS for offset in range(RATE_HOURS)]
    if any(hour not in hourly for hour in hours):
        raise ValueError(f"Tenderly usage history is stale or missing one of the last {RATE_HOURS} hourly buckets")
    # Today's daily bucket can be missing or lag behind the settled hours.
    used_today = max(month.get(today, 0), sum(hourly[hour] for hour in hours if hour >= today))
    used = sum(tus for timestamp, tus in month.items() if start <= timestamp < today) + used_today
    rate = sum(hourly[hour] for hour in hours) / (RATE_HOURS * HOUR_SECONDS)
    return QuotaCheck(start, end, used, used + rate * (end - now), quota)


def build_message(account: str, check: QuotaCheck, projects: str = "") -> str:
    """Build the detailed alert. It holds usage figures, so it is for the private chat only."""
    month = datetime.fromtimestamp(check.month_start, UTC).strftime("%B %Y")
    return (
        f"🚨 {HEADLINES[check.level]} — {account}\n"
        f"Month: {month} (UTC)\n"
        f"Used: {check.used:,.0f} of {check.quota:,} TUs ({check.used / check.quota:.0%})\n"
        f"Projected month end: {check.projected:,.0f} TUs ({check.projected / check.quota:.0%}, "
        f"at the last {RATE_HOURS} hours' rate)\n"
        f"{projects}"
        f"{usage_dashboard_url(account)}"
    )


def _send(account: str, check: QuotaCheck, *, reminder: bool) -> bool:
    """Deliver an alert for the current level without figures in public surfaces."""
    projects = top_projects(account, "current_month", check.month_start, check.month_end, check.used)
    prefix = f"{REMINDER_PREFIX}\n" if reminder else ""
    public = f"{prefix}{HEADLINES[check.level]}. Details are in the Yearn maintenance chat or Tenderly dashboard."
    message = prefix + build_message(account, check, projects)
    return send_private_alert(message, public, source="tenderly_quota", severity=SEVERITY.value)


def _process(account: str, check: QuotaCheck) -> None:
    """Alert when the level rises, remind while it lasts, and re-arm on recovery.

    Uses the reminder clock directly rather than ``remind_if_due``, whose
    ``send_alert`` would store the detailed message in alert history.
    """
    month = datetime.fromtimestamp(check.month_start, UTC).strftime("%Y-%m")
    state_key = f"{account}:{month}"
    reminder_key = f"{STATE_NAMESPACE}_{account}"
    saved = int(store.state_get(STATE_NAMESPACE, state_key) or 0)
    if check.level > saved:
        if not _send(account, check, reminder=False):
            return
        mark_alert_sent(reminder_key)
        store.state_set(STATE_NAMESPACE, state_key, str(int(check.level)))
    elif check.level:
        # A raised quota can lower the level; a later rise must alert again.
        if check.level < saved:
            store.state_set(STATE_NAMESPACE, state_key, str(int(check.level)))
        if reminder_due(reminder_key, SEVERITY) and _send(account, check, reminder=True):
            mark_alert_sent(reminder_key)
    elif saved:
        # Actual usage clears on its own threshold, so a quota increase re-arms
        # projection alerts even with projected usage near the new limit.
        if saved == QuotaLevel.PROJECTED:
            recovered = check.projected < check.quota * RECOVERY_RATIO
        else:
            recovered = check.used < check.quota * WARNING_RATIO * RECOVERY_RATIO
        if recovered:
            store.state_set(STATE_NAMESPACE, state_key, "0")


def check_quota(*, dry_run: bool = False) -> None:
    """Compare this month's usage and projection with the configured quota.

    Args:
        dry_run: Log the result without sending alerts or touching state.
    """
    quota = _monthly_quota()
    now = int(time.time())
    if now - _month_bounds(now)[0] < DAY_SECONDS:
        logger.info("Skipping the Tenderly quota check during the first day of the month")
        return
    account = os.getenv("TENDERLY_ACCOUNT", "yearn")
    month = parse_history(fetch_usage(account, "current_month"))
    check = evaluate_quota(month, parse_history(fetch_usage(account)), quota, now)
    logger.info(
        "Tenderly quota: level=%s used=%.0f%% projected=%.0f%%",
        check.level.name,
        check.used / quota * 100,
        check.projected / quota * 100,
    )
    if not dry_run:
        _process(account, check)


def main() -> None:
    """Run the scheduled quota check, optionally without delivery or state writes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without sending alerts or writing state")
    args = parser.parse_args()
    if not args.dry_run:
        check_quota()
        return
    try:
        check_quota(dry_run=True)
    except Exception:  # noqa: BLE001 - dry runs must not send crash alerts either
        logger.exception("Tenderly quota dry run failed")
        raise SystemExit(1) from None


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL, alert_protocol=ALERT_PROTOCOL)
