"""Repeat latched alerts while the condition lasts: CRITICAL every 6 hours, HIGH every 24.

Checks that alert once per breach stay silent until the condition recovers. That
hides a long-running HIGH or CRITICAL condition, so every such check follows one rule::

    if newly_breached:
        send_alert(alert)
        mark_alert_sent(key)
    elif still_breached:
        remind_if_due(key, alert)

LOW and MEDIUM alerts never repeat. Checks that already alert on every run do not
need this module.
"""

import time
from dataclasses import replace

from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.logger import get_logger

logger = get_logger("utils.alert_reminder")

REMINDER_SECONDS = {
    AlertSeverity.HIGH: 24 * 60 * 60,
    AlertSeverity.CRITICAL: 6 * 60 * 60,
}
# Runs do not start at the exact same second. Without slack, a daily job would
# land just short of 24 hours and remind only every second day.
SCHEDULE_SLACK_SECONDS = 30 * 60
REMINDER_PREFIX = "🔁 Reminder: still active"


def _sent_at_key(cache_key: str) -> str:
    return f"{cache_key}_alert_sent_at"


def mark_alert_sent(cache_key: str) -> None:
    """Start the reminder clock for a latched alert. Call after delivery.

    Args:
        cache_key: The key the check uses to dedupe this alert.
    """
    write_last_value_to_file(cache_filename, _sent_at_key(cache_key), int(time.time()))


def reminder_due(cache_key: str, severity: AlertSeverity) -> bool:
    """Return whether a latched alert of ``severity`` should repeat now.

    An unknown delivery time counts as due: the alert was latched before this rule existed.
    """
    interval = REMINDER_SECONDS.get(severity)
    if interval is None:
        return False
    try:
        sent_at = int(get_last_value_for_key_from_file(cache_filename, _sent_at_key(cache_key)))
    except TypeError, ValueError:
        sent_at = 0
    return time.time() - sent_at >= interval - SCHEDULE_SLACK_SECONDS


def remind_if_due(cache_key: str, alert: Alert) -> bool:
    """Repeat a latched HIGH or CRITICAL alert once its reminder interval has passed.

    Reminders never emergency-dispatch: the first alert already did, and a second
    dispatch could undo what operators changed since. A failed delivery is logged
    and retried on the next run. It does not raise, because the caller must still
    refresh its latch; an expired latch would count as a new breach and dispatch.

    Args:
        cache_key: The key passed to :func:`mark_alert_sent`.
        alert: The alert for the current state of the condition.

    Returns:
        True when a reminder was delivered.
    """
    if not reminder_due(cache_key, alert.severity):
        return False
    reminder = replace(alert, message=f"{REMINDER_PREFIX}\n{alert.message}", dispatch=False, dispatch_id=None)
    try:
        delivered = send_alert(reminder)
    except Exception:  # noqa: BLE001 - see docstring: a failed reminder must not stop the caller
        logger.exception("Failed to send reminder for %s", cache_key)
        return False
    if delivered:
        mark_alert_sent(cache_key)
    return delivered
