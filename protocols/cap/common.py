"""Helpers shared by the CAP monitors."""

from collections.abc import Callable

from utils.alert import Alert
from utils.breach import deliver
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file

# Stored for an empty list, so it differs from a key that was never written.
_EMPTY_LIST = "none"


def _stored_list(key: str) -> list[str] | None:
    """Return the cached address list for ``key``, or None when there is no usable baseline."""
    stored = str(get_last_value_for_key_from_file(cache_filename, key) or "")
    if stored == _EMPTY_LIST:
        return []
    parts = stored.split(",")
    if all(len(part) == 42 and part.startswith("0x") for part in parts):
        return parts
    return None


def alert_on_list_change(key: str, addresses: list[str], build_alert: Callable[[list[str], list[str]], Alert]) -> None:
    """Alert when an on-chain address list changes; the first run stores a silent baseline.

    The new list is stored only after Telegram takes the alert, so a failed send is retried.

    Args:
        key: Cache key that holds the last list.
        addresses: Current addresses, in any casing.
        build_alert: Builds the alert from the lowercase added and removed addresses.
    """
    current = sorted({address.lower() for address in addresses})
    previous = _stored_list(key)
    if previous == current:
        return
    if previous is not None:
        added = [address for address in current if address not in previous]
        removed = [address for address in previous if address not in current]
        deliver(build_alert(added, removed))
    write_last_value_to_file(cache_filename, key, ",".join(current) or _EMPTY_LIST)
