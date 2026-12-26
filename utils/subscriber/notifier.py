"""Best-effort Telegram notices for the subscriber pilot, kept off the ingestion path.

The worker only calls ``Notifier.post``, which never blocks: messages go onto a
bounded queue and a background task sends them. Messages queued while a send is
in flight are coalesced into one Telegram message, so a backlog does not become a
burst. A failed send is logged and dropped. Ingestion never waits on Telegram.
"""

import asyncio
from collections.abc import Callable
from functools import partial

from utils.logger import get_logger
from utils.telegram import (
    ENVIO_CHANNEL,
    ERROR_CHANNEL,
    MAX_MESSAGE_LENGTH,
    channel_configured,
    error_channel_configured,
    resolve_channel,
    send_envio_error_message,
    send_error_message,
    send_telegram_message,
)

_logger = get_logger("subscriber.notifier")

# Alert-history key: internal-only, so pilot notices stay off public protocol pages.
ALERT_PROTOCOL = "yearn-internal"
NOTIFY_MODES = ("none", "errors")
EVENT_CHANNEL = "subscriber_events"
# Telegram label of notices that cover every stream, such as the daily check.
ALL_STREAMS_LABEL = "event-subscriber"

_SEPARATOR = "\n\n"
# Room for the "[<stream>-subscriber] " prefix and Markdown escaping of the text.
_MAX_BATCH_CHARS = MAX_MESSAGE_LENGTH // 2
# Keeps a Telegram error readable when it is appended to a fallback notice.
_MAX_REASON_CHARS = 200

SendFn = Callable[[str], None]


def notice_label(stream_name: str) -> str:
    """Return the Telegram label for a stream's notices, e.g. ``[timelock-subscriber]``."""
    return f"{stream_name}-subscriber"


def send_to_errors_chat(text: str, label: str) -> None:
    """Send one plain-text notice to the internal errors chat under ``[label]``, silently."""
    send_error_message(text, label, source=label.replace("-", "_"), alert_protocol=ALERT_PROTOCOL)


def send_to_event_chat(text: str, label: str) -> None:
    """Send a labelled event notice silently to the event group, keeping its history internal.

    A notice the event group does not take goes to the errors chat with the reason,
    which is where it went before the group existed. A wrong chat id or a bot that
    was never added to the group must not lose event notices.

    Args:
        text: Notice text, without the label.
        label: Stream label from ``notice_label``.
    """
    try:
        delivered = send_telegram_message(
            f"[{label}] {text}",
            EVENT_CHANNEL,
            disable_notification=True,
            plain_text=True,
            source=label.replace("-", "_"),
            origin_protocol=ALERT_PROTOCOL,
        )
        reason = "send skipped, check its bot token and chat or topic id"
    except Exception as error:  # noqa: BLE001 - any failure falls back instead of losing the notice
        delivered = False
        reason = str(error)[:_MAX_REASON_CHARS]
    if delivered:
        return
    _logger.warning("subscriber event group did not take a notice (%s); using the errors chat", reason)
    send_to_errors_chat(f"{text}{_SEPARATOR}(Event group unavailable: {reason})", label)


def send_to_envio_chat(text: str, label: str) -> None:
    """Send an indexer-health notice to the Envio chat, or to the errors chat if that fails.

    WebSocket outages, stalled heads, and failing reconciliation are indexer problems,
    so they join the scheduled jobs' Envio failures in one chat.

    Args:
        text: Notice text, without the label.
        label: Stream label from ``notice_label``.
    """
    try:
        send_envio_error_message(text, label, source=label.replace("-", "_"), alert_protocol=ALERT_PROTOCOL)
    except Exception as error:  # noqa: BLE001 - any failure falls back instead of losing the notice
        reason = str(error)[:_MAX_REASON_CHARS]
        _logger.warning("Envio chat did not take a subscriber notice (%s); using the errors chat", reason)
        send_to_errors_chat(f"{text}{_SEPARATOR}(Envio chat unavailable: {reason})", label)


class Notifier:
    """Queue of notices drained by one background sender task."""

    def __init__(self, send: SendFn, max_queue: int = 200, min_interval: float = 1.0) -> None:
        self.send = send
        self.min_interval = min_interval
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=max_queue)
        self.sent = 0
        self.dropped = 0
        self.failed = 0
        # A queued notice that did not fit the previous batch; it starts the next one.
        self._carry: str | None = None

    def post(self, text: str) -> None:
        """Queue a notice without blocking; drop it if the queue is full."""
        try:
            self.queue.put_nowait(text)
        except asyncio.QueueFull:
            self.dropped += 1
            _logger.warning("notice queue full; dropped: %s", text[:120])

    def _batch(self, first: str) -> str:
        """Join ``first`` with whatever else is queued, up to one message's budget."""
        parts = [first]
        size = len(first)
        while not self.queue.empty():
            nxt = self.queue.get_nowait()
            if size + len(_SEPARATOR) + len(nxt) > _MAX_BATCH_CHARS:
                self._carry = nxt
                break
            parts.append(nxt)
            size += len(_SEPARATOR) + len(nxt)
        return _SEPARATOR.join(parts)

    async def run(self) -> None:
        """Send queued notices until cancelled."""
        while True:
            first = self._carry if self._carry is not None else await self.queue.get()
            self._carry = None
            text = self._batch(first[:_MAX_BATCH_CHARS])
            try:
                await asyncio.to_thread(self.send, text)
                self.sent += 1
            except Exception:  # noqa: BLE001 - notices are best-effort
                self.failed += 1
                _logger.warning("failed to send subscriber notice", exc_info=True)
            await asyncio.sleep(self.min_interval)


def build_notifier(mode: str, stream_name: str) -> Notifier | None:
    """Return a notifier for one stream's notices, or None when notices are off or cannot be routed safely.

    ``errors`` requires a configured errors chat: ``send_error_message`` would
    otherwise fall back to a protocol channel, and pilot notices must never reach one.
    """
    if mode not in NOTIFY_MODES:
        raise ValueError(f"notify mode must be one of {NOTIFY_MODES}, got {mode!r}")
    if mode == "none":
        return None
    if not error_channel_configured():
        _logger.warning("subscriber notices set to errors but no errors chat is configured; notices disabled")
        return None
    return Notifier(send=partial(send_to_errors_chat, label=notice_label(stream_name)))


def build_event_notifier(stream_name: str) -> Notifier | None:
    """Create a separate sender when a subscriber event group or topic is configured.

    Args:
        stream_name: Stream whose label prefixes each notice.

    Returns:
        A notifier for the event group, or None so event notices stay in the errors chat.
    """
    if not channel_configured(EVENT_CHANNEL):
        return None
    return Notifier(send=partial(send_to_event_chat, label=notice_label(stream_name)))


def build_health_notifier(stream_name: str) -> Notifier | None:
    """Create a separate sender for indexer-health notices when the Envio chat is configured.

    Args:
        stream_name: Stream whose label prefixes each notice.

    Returns:
        A notifier for the Envio chat, or None so these notices stay in the errors chat.
    """
    if resolve_channel(ENVIO_CHANNEL, ERROR_CHANNEL) != ENVIO_CHANNEL:
        return None
    return Notifier(send=partial(send_to_envio_chat, label=notice_label(stream_name)))
