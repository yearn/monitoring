"""Persisted per-chain cursors for monitors that read ordered Envio events.

A monitor that reads a rolling time window loses events when runs fail for longer
than the window. A cursor is only moved past events that were processed, so a
failed run leaves it in place and the next run resumes from the same event.
"""

import json
from dataclasses import dataclass, field

from utils import store


@dataclass(frozen=True, order=True)
class EventCursor:
    """Position of the last processed event on one chain.

    ``block_timestamp`` is not part of the ordering; it lets queries filter on the
    ``blockTimestamp`` index, which is comparable across chains. Block numbers are not,
    so a ``blockNumber`` range alone scans other chains' rows and Envio times out.
    """

    block_number: int
    log_index: int
    block_timestamp: int | None = field(default=None, compare=False)


def cursor_from_event(event: dict) -> EventCursor:
    """Return the sortable cursor represented by an Envio event."""
    return EventCursor(int(event["blockNumber"]), int(event["logIndex"]), int(event["blockTimestamp"]))


def load_cursor(namespace: str, key: str) -> EventCursor | None:
    """Load a cursor from persistent monitor state.

    Args:
        namespace: The monitor's state namespace.
        key: The stream's key within the namespace.

    Returns:
        The stored cursor, or None when the stream has never processed an event.

    Raises:
        RuntimeError: The stored value is not a cursor.
    """
    raw = store.state_get(namespace, key)
    if raw is None:
        return None
    try:
        payload = json.loads(raw)
        block_timestamp = payload.get("block_timestamp")
        return EventCursor(
            int(payload["block_number"]),
            int(payload["log_index"]),
            None if block_timestamp is None else int(block_timestamp),
        )
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Invalid Envio cursor for {namespace} {key}: {raw}") from exc


def save_cursor(namespace: str, key: str, cursor: EventCursor) -> None:
    """Persist the cursor of the last successfully processed event."""
    store.state_set(
        namespace,
        key,
        json.dumps(
            {
                "block_number": cursor.block_number,
                "log_index": cursor.log_index,
                "block_timestamp": cursor.block_timestamp,
            }
        ),
    )


def load_seen_ids(namespace: str, key: str) -> dict[str, int]:
    """Return the event ids a stream already processed near its cursor, each with its block number.

    A monitor that re-reads blocks below its cursor uses them to process an event once.

    Raises:
        RuntimeError: The stored value is not an id-to-block mapping.
    """
    raw = store.state_get(namespace, f"{key}:seen")
    if raw is None:
        return {}
    try:
        return {str(event_id): int(block) for event_id, block in json.loads(raw).items()}
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Invalid Envio seen ids for {namespace} {key}: {raw[:200]}") from exc


def save_seen_ids(namespace: str, key: str, seen: dict[str, int]) -> None:
    """Persist the event ids a stream processed near its cursor."""
    store.state_set(namespace, f"{key}:seen", json.dumps(seen))


def load_or_init_start_ts(namespace: str, key: str, default_ts: int) -> int:
    """Return the persisted first-run lookback floor, storing ``default_ts`` if none exists.

    Streams that have never seen an event have no block cursor. Persisting the
    first run's lookback floor keeps later runs from sliding the window forward,
    so a run gap longer than the lookback cannot silently drop events.

    Raises:
        RuntimeError: The stored value is not a timestamp.
    """
    start_key = f"{key}:start_ts"
    raw = store.state_get(namespace, start_key)
    if raw is None:
        store.state_set(namespace, start_key, str(default_ts))
        return default_ts
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid Envio start timestamp for {namespace} {start_key}: {raw}") from exc
