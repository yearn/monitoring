"""Cache-backed latches that keep repeating monitors from re-sending the same alert.

Each helper stores its state under one key in ``utils.cache.cache_filename``, so a
condition alerts once when it starts or worsens and re-arms after it clears.
"""

from collections.abc import Callable

from utils.alert import Alert, send_alert
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.logger import get_logger
from utils.telegram import TelegramError

logger = get_logger("alert_latch")


def _read(key: str) -> str:
    """Return the cached string for ``key``, or an empty string when unset."""
    value = str(get_last_value_for_key_from_file(cache_filename, key))
    return "" if value == "0" else value


def alert_on_escalation(key: str, rank: int, alert: Alert | None) -> None:
    """Send ``alert`` when ``rank`` rises above the cached rank, then store ``rank``.

    A drop in rank is stored without alerting, so a later rise alerts again.

    Args:
        key: Cache key that holds the last rank.
        rank: Current severity rank; 0 means healthy.
        alert: Alert to send on escalation. Must be set when ``rank`` is above 0.
    """
    cached = _read(key)
    previous = int(cached) if cached.isdigit() else 0
    if rank > previous:
        if alert is None:
            raise ValueError(f"alert_on_escalation({key!r}) needs an alert for rank {rank}")
        send_alert(alert)
    if rank != previous:
        write_last_value_to_file(cache_filename, key, rank)


def alert_on_change(key: str, fingerprint: str, alert: Alert | None, *, alert_on_first: bool = True) -> None:
    """Send ``alert`` when ``fingerprint`` changes to a new non-empty value, then store it.

    Keying on the condition's contents re-alerts when a different item is affected,
    instead of the first alert holding the latch. An empty fingerprint means the
    condition cleared and re-arms the latch silently.

    Args:
        key: Cache key that holds the last fingerprint.
        fingerprint: Stable text describing the current condition; empty when clear.
        alert: Alert to send on a change. Must be set when ``fingerprint`` is non-empty.
        alert_on_first: When False, the first fingerprint ever stored is a silent baseline.
    """
    previous = _read(key)
    if fingerprint and fingerprint != previous and (previous or alert_on_first):
        if alert is None:
            raise ValueError(f"alert_on_change({key!r}) needs an alert for a non-empty fingerprint")
        send_alert(alert)
    if fingerprint != previous:
        write_last_value_to_file(cache_filename, key, fingerprint or 0)


def run_alert_check(check: Callable[[], None]) -> None:
    """Run ``check`` and keep going when Telegram delivery fails.

    The latch is written only after ``send_alert`` returns, so a failed delivery
    is retried next run instead of being marked done. Later checks in the same
    run still execute.

    Args:
        check: One monitor check. A ``TelegramError`` is logged and swallowed.
    """
    try:
        check()
    except TelegramError:
        logger.exception("Alert delivery failed")
