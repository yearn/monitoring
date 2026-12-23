"""Latched alerts: alert once per breach, again when it gets worse or changes, then as reminders.

Builds on :mod:`utils.alert_reminder`. A check passes :func:`update_breach` the alert
for its current state, or None when healthy, on every run.
"""

from decimal import Decimal

from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file

_RANK = {None: 0, AlertSeverity.LOW: 1, AlertSeverity.MEDIUM: 2, AlertSeverity.HIGH: 3, AlertSeverity.CRITICAL: 4}


def deliver(alert: Alert) -> None:
    """Send an alert, failing when Telegram skips it so the caller keeps it pending.

    Raises:
        RuntimeError: Telegram did not take the alert.
    """
    if not send_alert(alert):
        raise RuntimeError(f"Telegram skipped the {alert.protocol} alert")


def latched(key: str) -> tuple[AlertSeverity | None, str]:
    """Return the severity and detail last alerted for ``key``."""
    name, _, detail = str(get_last_value_for_key_from_file(cache_filename, key) or "").partition("|")
    return (AlertSeverity(name) if name else None), detail


def update_breach(key: str, alert: Alert | None, detail: str = "") -> None:
    """Alert on a new, worse or different breach, and remind while it lasts.

    The latch moves only after Telegram takes the alert, so a failed send is retried.

    Args:
        key: Cache key of the check.
        alert: Alert for the current state, or None when it is healthy.
        detail: What exactly is wrong. A change alerts again at the same severity.
    """
    severity, previous_detail = latched(key)
    if alert is None:
        if severity is not None:
            write_last_value_to_file(cache_filename, key, "")
        return

    if _RANK[alert.severity] > _RANK[severity] or detail != previous_detail:
        deliver(alert)
        mark_alert_sent(key)
    else:
        remind_if_due(key, alert)
    if (alert.severity, detail) != (severity, previous_detail):
        write_last_value_to_file(cache_filename, key, f"{alert.severity.value}|{detail}")


def band_severity(
    value: Decimal,
    previous: AlertSeverity | None,
    *,
    high: Decimal,
    critical: Decimal | None = None,
    low: Decimal | None = None,
    margin: Decimal = Decimal(0),
    above: bool = False,
) -> AlertSeverity | None:
    """Return the severity of ``value`` against its limits.

    A level already alerted holds until the value recovers past its limit by
    ``margin``, so hovering at a limit does not alert on every crossing.

    Args:
        value: Observed value.
        previous: Severity currently latched for this check.
        high: HIGH limit.
        critical: CRITICAL limit, if any.
        low: LOW (informational) limit, if any.
        margin: Recovery needed to leave a level.
        above: True when values above the limit are bad, False when values below are.
    """
    limits = ((AlertSeverity.CRITICAL, critical), (AlertSeverity.HIGH, high), (AlertSeverity.LOW, low))
    for severity, limit in limits:
        if limit is None:
            continue
        slack = margin if _RANK[previous] >= _RANK[severity] else Decimal(0)
        if value > limit - slack if above else value < limit + slack:
            return severity
    return None
