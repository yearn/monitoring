import os
import time

import requests
from dotenv import load_dotenv
from urllib3.exceptions import MaxRetryError, NewConnectionError

from utils import store
from utils.logger import get_logger
from utils.redact import redact_secrets

load_dotenv()

logger = get_logger("utils.telegram")

# Maximum message length allowed by Telegram API
MAX_MESSAGE_LENGTH = 4096

# Channel key for operational errors/diagnostics (GraphQL/fetch failures, retries,
# crashes). Routed to a dedicated chat so transient noise doesn't spam the
# per-protocol alert groups. Resolves via the same env-var scheme as any other
# channel: TELEGRAM_TOPIC_ID_ERRORS (topics group) or TELEGRAM_CHAT_ID_ERRORS +
# optional TELEGRAM_BOT_TOKEN_ERRORS (falls back to the DEFAULT bot).
ERROR_CHANNEL = "errors"

# Channel key for Envio indexer problems (staleness, unreachable GraphQL endpoint,
# GraphQL errors). The indexer is a shared dependency of several monitors, and its
# outages are actioned by whoever runs the indexer rather than by protocol owners,
# so they get their own chat instead of being mixed into the general errors feed.
# Destination is a standalone chat, TELEGRAM_CHAT_ID_ENVIO, served by the DEFAULT
# bot — no topic thread and no dedicated bot token.
ENVIO_CHANNEL = "envio"

# Channel key for internal curation alerts — risk findings that are acted on by
# the curation team rather than announced in a protocol's public group. Destination
# is a standalone chat, TELEGRAM_CHAT_ID_CURATION, served by the DEFAULT bot — no
# topic thread and no dedicated bot token. Route with `resolve_channel` so an unset
# chat id falls back to the protocol's own group instead of dropping the alert.
CURATION_CHANNEL = "curation"

# Channel key for internal Yearn maintenance alerts — small parent-vault flows (see
# ``protocols/yearn/alert_small_parent_flows.py``) and lender-borrower strategy risk
# (see ``protocols/yearn/lender_borrower.py``). Operational noise for the Yearn team,
# not public announcements, so they go to a dedicated standalone chat,
# ``TELEGRAM_CHAT_ID_YEARN_MAINTENANCE``, served by the DEFAULT bot. Senders store these
# alerts under the page-less ``yearn-internal`` key so they stay off the public Yearn
# page. When the chat id is unset the channel falls back to the protocol's own chat,
# matching ``CURATION_CHANNEL``'s "fail-open to the protocol group" semantics.
YEARN_MAINTENANCE_CHANNEL = "yearn_maintenance"

# Channel key for yearn.fi web-team alerts (which vaults the site will present as
# Yearn-endorsed). A standalone chat, ``TELEGRAM_CHAT_ID_YEARN_WEB``, served by the
# DEFAULT bot. Fail closed: ``yearn_web_delivery_channel`` uses the errors channel
# when this chat is unset, and returns None when that is unset too. Unlike curation
# and maintenance, this channel must never fall back to a public protocol group.
YEARN_WEB_CHANNEL = "yearn_web"

# Longest wait honored from a Telegram 429 `retry_after` before giving up. Alert
# bursts during an incident hit the per-chat rate limit; one bounded retry keeps
# the alert instead of dropping it.
MAX_RETRY_AFTER_SECONDS = 30

# Waits before each retry of a transient transport failure: a connection reset or
# refused connection, a timeout, a response body cut off mid-read, or a Telegram
# 5xx. Two retries, so one POST becomes
# at most three. The Bot API has no idempotency key, so a retry after the request
# reached Telegram can post the message twice; a duplicate alert beats a lost one.
TRANSIENT_RETRY_DELAYS_SECONDS = (1, 3)


def _replace_lone_surrogates(text: str) -> str:
    """Swap unpaired UTF-16 surrogates for U+FFFD.

    Text cut mid-emoji by an upstream API arrives through ``json.loads`` with a lone
    surrogate, which can't be encoded as UTF-8 or UTF-16 and would otherwise crash
    the send or be rejected when stored.
    """
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _utf16_len(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units, so most emoji count as 2)."""
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, limit: int, suffix: str = "...") -> str:
    """Trim ``text`` so it plus ``suffix`` fits in ``limit`` UTF-16 code units."""
    budget = limit - _utf16_len(suffix)
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xFFFF else 1
        if used > budget:
            return text[:index] + suffix
    return text


def escape_markdown(text: str) -> str:
    """Escape special characters for Telegram Markdown V1.

    Telegram Markdown V1 treats _ * ` [ as formatting characters.
    This function escapes them so they render as literal text.
    """
    for ch in r"\_*`[":
        text = text.replace(ch, f"\\{ch}")
    return text


class TelegramError(Exception):
    """Exception raised for errors in Telegram API interactions."""

    pass


def _is_parse_entities_error(exc: TelegramError) -> bool:
    """Return True if a send failed because Telegram couldn't parse Markdown entities.

    Telegram returns 400 "can't parse entities" when a message contains an
    unbalanced formatting token (e.g. a truncated `code` span or [link]). Such a
    message can never be delivered as-is, so callers should retry it as plain text
    rather than fail permanently.
    """
    return "can't parse entities" in str(exc).lower()


def _retry_after_seconds(response: requests.Response | None) -> int | None:
    """Return Telegram's ``retry_after`` for a 429 response, or None."""
    if response is None or response.status_code != 429:
        return None
    try:
        retry_after = response.json().get("parameters", {}).get("retry_after")
    except ValueError, AttributeError:
        return None
    return int(retry_after) if isinstance(retry_after, (int, float)) else None


def _is_transient(exc: requests.RequestException) -> bool:
    """Return True for a failure a later attempt may not hit: transport errors and 5xx.

    A reset while the response body is read raises ``ChunkedEncodingError``, which
    is not a ``ConnectionError``, so it is listed on its own.
    """
    if isinstance(exc, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)):
        return True
    response = getattr(exc, "response", None)
    return response is not None and response.status_code >= 500


def _may_have_reached_telegram(exc: requests.RequestException) -> bool:
    """Return True unless the failure proves the request was never sent.

    A connect timeout, refused connection or DNS failure happens before any bytes go
    out: requests wraps the last two as a ``ConnectionError`` around a
    ``MaxRetryError`` whose reason is a ``NewConnectionError``. A reset, read timeout,
    cut-off response body or 5xx can follow a request Telegram already accepted.
    """
    if isinstance(exc, requests.ConnectTimeout):
        return False
    cause = exc.args[0] if exc.args else None
    return not (isinstance(cause, MaxRetryError) and isinstance(cause.reason, NewConnectionError))


def _post_message(
    bot_token: str,
    chat_id: str,
    message: str,
    plain_text: bool,
    disable_notification: bool,
    topic_id: str | None = None,
) -> str | None:
    """Send a single message to Telegram, raising TelegramError on failure.

    A 429 is retried once after Telegram's ``retry_after`` (capped at
    ``MAX_RETRY_AFTER_SECONDS``). A transient failure (see ``_is_transient``) is
    retried after each delay in ``TRANSIENT_RETRY_DELAYS_SECONDS``.

    Returns:
        None for a clean delivery. When a retry succeeded after a failure that may
        have reached Telegram, a note saying the message may have been posted twice,
        for the alert's delivery record.
    """
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload: dict[str, object] = {
        "chat_id": chat_id,
        "text": message,
        "disable_notification": disable_notification,
    }
    if not plain_text:
        payload["parse_mode"] = "Markdown"
    if topic_id:
        payload["message_thread_id"] = int(topic_id)

    rate_limit_retried = False
    transient_failures: list[str] = []
    possible_duplicate = False
    attempts = 0
    while True:
        attempts += 1
        try:
            response = requests.post(url, json=payload, timeout=10)
            response.raise_for_status()
        except requests.RequestException as e:
            err_response = getattr(e, "response", None)
            retry_after = _retry_after_seconds(err_response)
            if not rate_limit_retried and retry_after is not None and retry_after <= MAX_RETRY_AFTER_SECONDS:
                rate_limit_retried = True
                logger.warning("Telegram rate limited; retrying in %ds", retry_after)
                time.sleep(retry_after)
                continue
            if _is_transient(e) and len(transient_failures) < len(TRANSIENT_RETRY_DELAYS_SECONDS):
                delay = TRANSIENT_RETRY_DELAYS_SECONDS[len(transient_failures)]
                # requests quotes the URL, which embeds the bot token.
                failure = redact_secrets(f"{type(e).__name__}: {e}")
                transient_failures.append(failure)
                possible_duplicate = possible_duplicate or _may_have_reached_telegram(e)
                logger.warning(
                    "Transient Telegram failure (attempt %d): %s; retrying in %ds",
                    len(transient_failures),
                    failure,
                    delay,
                )
                time.sleep(delay)
                continue
            # Telegram's response body carries the real failure reason
            # (e.g. "can't parse entities", invalid message_thread_id). Surface it
            # so callers don't have to debug from just an HTTP status.
            body = ""
            if err_response is not None:
                try:
                    body = f" body={err_response.text}"
                except Exception:
                    pass
            tries = f" after {attempts} attempts" if attempts > 1 else ""
            # requests quotes the URL, which embeds the bot token.
            raise TelegramError(redact_secrets(f"Failed to send telegram message{tries}: {e}{body}"))

        if response.status_code != 200:
            raise TelegramError(
                redact_secrets(f"Failed to send telegram message: {response.status_code} - {response.text}")
            )
        if not possible_duplicate:
            return None
        logger.warning("Telegram accepted a retry; an earlier attempt may also have been posted")
        return (
            f"Delivered on attempt {attempts}; an earlier attempt may also have been "
            f"posted (possible duplicate). Earlier failures: {'; '.join(transient_failures)}"
        )


def _deliver(
    alert_id: int | None,
    bot_token: str,
    chat_id: str,
    message: str,
    plain_text: bool,
    disable_notification: bool,
    protocol: str,
    topic_id: str | None = None,
) -> None:
    """Post ``message`` and record the delivery outcome on ``alert_id``.

    A malformed-Markdown message (e.g. a truncated `code`/[link] entity)
    triggers a 400 "can't parse entities" and can never be delivered as-is.
    Callers that gate their dedupe cursor on delivery (e.g. timelock_alerts)
    would then re-send the whole batch every run forever, so it is retried once
    as plain text.

    A delivery that needed a transient retry keeps the "may have been posted
    twice" note in the alert's ``delivery_error``, so alert history shows it.

    Raises:
        TelegramError: If delivery fails.
    """
    try:
        note = _post_message(bot_token, chat_id, message, plain_text, disable_notification, topic_id)
    except TelegramError as exc:
        if plain_text or not _is_parse_entities_error(exc):
            _update_alert_delivery_safe(alert_id, status="failed", error=str(exc))
            raise
        logger.warning("Markdown parse error from Telegram; retrying as plain text for %s", protocol)
        try:
            note = _post_message(bot_token, chat_id, message, True, disable_notification, topic_id)
        except TelegramError as retry_exc:
            _update_alert_delivery_safe(alert_id, status="failed", error=str(retry_exc))
            raise
    _update_alert_delivery_safe(alert_id, status="delivered", delivered_at=store.utc_now_iso(), error=note)


def send_telegram_message(
    message: str,
    protocol: str,
    disable_notification: bool = False,
    plain_text: bool = False,
    *,
    severity: str | None = None,
    source: str = "protocol",
    origin_protocol: str | None = None,
    channel: str | None = None,
    metadata: dict[str, object] | None = None,
    history_message: str | None = None,
) -> bool:
    """
    Send a message to a Telegram chat using a bot.

    Args:
        message: The message to send
        protocol: Protocol identifier used to select bot token and chat ID
        disable_notification: If True, sends the message silently
        history_message: Text stored in alert history in place of ``message``. The
            alerts API and the website's overview feed serve that history, so set
            this when ``message`` has details meant only for the Telegram chat.

    Returns:
        True when Telegram accepted the message; False when it was skipped
        (``LOG_LEVEL=DEBUG`` or missing credentials). Callers that record a
        message as delivered must check this.

    Raises:
        TelegramError: If the message fails to send
    """
    # Last line of defense: alerts quote exception text, which can carry RPC/API
    # keys. Redact before the message is stored, exposed by the API, or sent.
    message = redact_secrets(_replace_lone_surrogates(message))
    if history_message is not None:
        history_message = redact_secrets(_replace_lone_surrogates(history_message))
    logger.debug("Sending telegram message:\n%s", message if history_message is None else history_message)

    # Truncate long messages; disable Markdown to avoid broken entities. Telegram
    # counts UTF-16 code units, so emoji-heavy text is measured that way.
    if _utf16_len(message) > MAX_MESSAGE_LENGTH:
        message = _truncate_utf16(message, MAX_MESSAGE_LENGTH)
        plain_text = True

    recorded_message = message if history_message is None else history_message
    logical_protocol = origin_protocol or protocol
    delivery_channel = channel or protocol

    if os.getenv("LOG_LEVEL", "INFO").upper() == "DEBUG":
        # Terminal status recorded in the single insert; no delivery update needed.
        _record_alert_safe(
            message=recorded_message,
            protocol=logical_protocol,
            channel=delivery_channel,
            severity=severity,
            source=source,
            plain_text=plain_text,
            silent=disable_notification,
            delivery_status="skipped_debug",
            metadata=metadata,
        )
        logger.debug("Skipping Telegram send (LOG_LEVEL=DEBUG)")
        return False

    # Test/staging override: route every message to one chat for comparison runs.
    # Set TELEGRAM_TEST_CHAT_ID to a dummy group id; unset to restore prod routing.
    # The DEFAULT bot must be a member of that group. The per-protocol label is
    # prepended so the merged feed shows which monitor produced each message, and
    # no topic threading is applied (the dummy group has no per-protocol topics).
    test_chat_id = os.getenv("TELEGRAM_TEST_CHAT_ID")
    if test_chat_id:
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN_DEFAULT")
        if not bot_token:
            _record_alert_safe(
                message=recorded_message,
                protocol=logical_protocol,
                channel=delivery_channel,
                severity=severity,
                source=source,
                plain_text=plain_text,
                silent=disable_notification,
                delivery_status="skipped_missing_credentials",
                metadata=metadata,
            )
            logger.warning("TELEGRAM_TEST_CHAT_ID set but TELEGRAM_BOT_TOKEN_DEFAULT missing")
            return False
        # Escape the label for Markdown sends — protocol names contain `_`
        # (e.g. yearn_timelock) and the brackets are link syntax in V1, either of
        # which would trip a 400 parse error and drop the comparison alert. The
        # message body is left as-is (it's already valid Markdown or plain).
        label = f"[{protocol}] "
        sent_message = f"{label if plain_text else escape_markdown(label)}{message}"
        if _utf16_len(sent_message) > MAX_MESSAGE_LENGTH:
            # Truncated text goes out plain, so the label needs no escaping.
            sent_message = _truncate_utf16(f"{label}{message}", MAX_MESSAGE_LENGTH)
            plain_text = True
        alert_id = _record_alert_safe(
            message=sent_message if history_message is None else history_message,
            protocol=logical_protocol,
            channel=delivery_channel,
            severity=severity,
            source=source,
            plain_text=plain_text,
            silent=disable_notification,
            metadata=metadata,
        )
        _deliver(alert_id, bot_token, test_chat_id, sent_message, plain_text, disable_notification, protocol)
        return True

    # Check if this protocol has a topic ID configured (forum-style group)
    topic_id = os.getenv(f"TELEGRAM_TOPIC_ID_{protocol.upper()}")

    if topic_id:
        # Topics always use the default bot and the shared topics chat
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN_DEFAULT")
        chat_id = os.getenv("TELEGRAM_CHAT_ID_TOPICS")
    else:
        # Legacy per-protocol chat routing
        bot_token = os.getenv(f"TELEGRAM_BOT_TOKEN_{protocol.upper()}")
        if not bot_token:
            bot_token = os.getenv("TELEGRAM_BOT_TOKEN_DEFAULT")
        chat_id = os.getenv(f"TELEGRAM_CHAT_ID_{protocol.upper()}")

    if not bot_token or not chat_id:
        _record_alert_safe(
            message=recorded_message,
            protocol=logical_protocol,
            channel=delivery_channel,
            severity=severity,
            source=source,
            plain_text=plain_text,
            silent=disable_notification,
            delivery_status="skipped_missing_credentials",
            metadata=metadata,
        )
        logger.warning("Missing Telegram credentials for %s", protocol)
        return False

    alert_id = _record_alert_safe(
        message=recorded_message,
        protocol=logical_protocol,
        channel=delivery_channel,
        severity=severity,
        source=source,
        plain_text=plain_text,
        silent=disable_notification,
        metadata=metadata,
    )
    _deliver(alert_id, bot_token, chat_id, message, plain_text, disable_notification, protocol, topic_id)
    return True


def _record_alert_safe(
    *,
    message: str,
    protocol: str,
    channel: str,
    severity: str | None,
    source: str,
    plain_text: bool,
    silent: bool,
    delivery_status: str = "generated",
    metadata: dict[str, object] | None = None,
) -> int | None:
    """Best-effort alert insert; never raises."""
    try:
        return store.record_alert(
            message=message,
            protocol=protocol,
            channel=channel,
            severity=severity,
            source=source,
            plain_text=plain_text,
            silent=silent,
            delivery_status=delivery_status,
            metadata=metadata,
        )
    except Exception:
        logger.debug("Failed to record alert event", exc_info=True)
        return None


def _update_alert_delivery_safe(
    alert_id: int | None,
    *,
    status: str,
    delivered_at: str | None = None,
    error: str | None = None,
) -> None:
    """Best-effort delivery update; never raises."""
    if alert_id is None:
        return
    try:
        store.update_alert_delivery(alert_id, status=status, delivered_at=delivered_at, error=error)
    except Exception:
        logger.debug("Failed to update alert delivery", exc_info=True)


def _channel_configured(channel: str) -> bool:
    """Return True if a dedicated destination (topic or chat id) is set for a channel."""
    return bool(os.getenv(f"TELEGRAM_TOPIC_ID_{channel.upper()}") or os.getenv(f"TELEGRAM_CHAT_ID_{channel.upper()}"))


def channel_configured(channel: str) -> bool:
    """Return True if ``channel`` has its own topic or chat id.

    ``send_telegram_message`` routes to a topic first and to a chat id otherwise, so a
    caller choosing between a dedicated channel and a fallback must check both.

    Args:
        channel: Channel key, as passed to ``send_telegram_message``.
    """
    return _channel_configured(channel)


def error_channel_configured() -> bool:
    """Return True if the dedicated errors chat or topic is configured.

    ``send_error_message`` falls back to the protocol's own channel otherwise; callers
    that must never reach a protocol group check this first.
    """
    return _channel_configured(ERROR_CHANNEL)


def telegram_credentials_configured(protocol: str) -> bool:
    """Whether ``send_telegram_message`` has a bot token and chat to deliver ``protocol`` alerts to.

    Mirrors its routing: the ``TELEGRAM_TEST_CHAT_ID`` override, then a forum topic, then
    the per-protocol chat. ``LOG_LEVEL=DEBUG`` is deliberately ignored, so local runs still
    build and log the message. Callers that retry undelivered alerts check this before
    costly work (LLM explanations, simulations) for an alert that cannot be delivered.

    Args:
        protocol: Protocol identifier, as passed to ``send_telegram_message``.
    """
    if os.getenv("TELEGRAM_TEST_CHAT_ID"):
        return bool(os.getenv("TELEGRAM_BOT_TOKEN_DEFAULT"))
    if os.getenv(f"TELEGRAM_TOPIC_ID_{protocol.upper()}"):
        return bool(os.getenv("TELEGRAM_BOT_TOKEN_DEFAULT") and os.getenv("TELEGRAM_CHAT_ID_TOPICS"))
    bot_token = os.getenv(f"TELEGRAM_BOT_TOKEN_{protocol.upper()}") or os.getenv("TELEGRAM_BOT_TOKEN_DEFAULT")
    return bool(bot_token and os.getenv(f"TELEGRAM_CHAT_ID_{protocol.upper()}"))


def resolve_channel(channel: str, fallback: str) -> str:
    """Return `channel` when its chat id is configured, else `fallback`.

    Shared chats (curation, envio) are configured per deployment. Sending to one
    whose `TELEGRAM_CHAT_ID_<CHANNEL>` is unset would drop the message with only a
    log line, so callers route through here and keep landing in their own group
    until the chat is configured.

    Args:
        channel: Preferred channel key, e.g. ``CURATION_CHANNEL``.
        fallback: Channel to use when the preferred one has no chat id.
    """
    return channel if os.getenv(f"TELEGRAM_CHAT_ID_{channel.upper()}") else fallback


def yearn_web_delivery_channel() -> str | None:
    """Return where yearn.fi vault-endorsement alerts may be sent.

    Prefers ``TELEGRAM_CHAT_ID_YEARN_WEB``. If that chat is unset, uses the errors
    channel when one is configured. Returns None when neither exists so the caller
    does not fall back to a public protocol group.

    Returns:
        ``yearn_web``, ``errors``, or None.
    """
    if os.getenv(f"TELEGRAM_CHAT_ID_{YEARN_WEB_CHANNEL.upper()}"):
        return YEARN_WEB_CHANNEL
    if error_channel_configured():
        return ERROR_CHANNEL
    return None


def _send_labelled(
    message: str,
    protocol: str,
    channel: str,
    disable_notification: bool,
    source: str,
    alert_protocol: str | None = None,
) -> None:
    """Send a `[protocol]`-labelled plain-text message to a shared channel."""
    send_telegram_message(
        f"[{protocol}] {escape_markdown(message)}",
        channel,
        disable_notification,
        plain_text=True,
        source=source,
        origin_protocol=alert_protocol or protocol,
        channel=channel,
    )


def send_error_message(
    message: str,
    protocol: str,
    disable_notification: bool = True,
    *,
    source: str = "ops_error",
    alert_protocol: str | None = None,
) -> None:
    """Route an operational error/diagnostic to the dedicated errors channel.

    Keeps transient failures (GraphQL/fetch errors, retries, crashes) out of the
    per-protocol alert groups. The originating ``protocol`` is prefixed as a
    ``[label]`` so the merged errors feed shows which monitor produced each line.

    Falls back to the protocol's own channel when no errors destination is
    configured, so error visibility is never silently lost. Always sent as plain
    text (error strings routinely contain Markdown-breaking characters) and
    silently by default.

    Args:
        message: The error/diagnostic text.
        protocol: Originating protocol/channel, used as the ``[label]`` prefix
            and as the fallback channel when no errors destination is configured.
        disable_notification: If True (default), send silently.
        source: Alert source tag recorded with the alert.
        alert_protocol: Protocol key stored in alert history. Defaults to
            ``protocol``; set it to keep an alert off a public protocol page
            without changing its label or Telegram routing.
    """
    if _channel_configured(ERROR_CHANNEL):
        _send_labelled(message, protocol, ERROR_CHANNEL, disable_notification, source, alert_protocol)
    else:
        send_telegram_message(
            escape_markdown(message),
            protocol,
            disable_notification,
            plain_text=True,
            source=source,
            origin_protocol=alert_protocol or protocol,
            channel=protocol,
        )


def send_envio_error_message(
    message: str,
    protocol: str,
    disable_notification: bool = True,
    *,
    source: str = "envio_error",
    alert_protocol: str | None = None,
) -> None:
    """Route an Envio indexer problem to the dedicated envio channel.

    Indexer staleness, an unreachable GraphQL endpoint and GraphQL errors are all
    the same operational problem for whoever runs the indexer, so they land in one
    chat instead of being spread across the per-protocol groups and the general
    errors feed. The originating ``protocol`` is prefixed as a ``[label]`` so the
    merged feed shows which monitor hit the problem.

    Falls back to :func:`send_error_message` (and from there to the protocol's own
    channel) when ``TELEGRAM_CHAT_ID_ENVIO`` is unset, so visibility is never lost.

    Args:
        message: The error/diagnostic text.
        protocol: Originating protocol, used as the ``[label]`` prefix and for the
            fallback routing.
        disable_notification: If True (default), send silently.
        source: Alert source tag recorded with the alert.
        alert_protocol: Protocol key stored in alert history. Defaults to
            ``protocol``; label and Telegram routing are unaffected.
    """
    if os.getenv(f"TELEGRAM_CHAT_ID_{ENVIO_CHANNEL.upper()}"):
        _send_labelled(message, protocol, ENVIO_CHANNEL, disable_notification, source, alert_protocol)
    else:
        send_error_message(message, protocol, disable_notification, source=source, alert_protocol=alert_protocol)


def get_github_run_url() -> str:
    """Build a GitHub Actions run URL from environment variables, if available."""
    run_url = os.getenv("GITHUB_RUN_URL", "")
    if not run_url:
        server = os.getenv("GITHUB_SERVER_URL", "https://github.com")
        repo = os.getenv("GITHUB_REPOSITORY", "")
        run_id = os.getenv("GITHUB_RUN_ID", "")
        if repo and run_id:
            run_url = f"{server}/{repo}/actions/runs/{run_id}"
    return run_url


def send_telegram_message_with_fallback(
    message: str,
    protocol: str,
    fallback_message: str,
    max_length: int = 3000,
) -> None:
    """Send a Telegram message, falling back to a shorter message with a log link if too long.

    Args:
        message: The full message to send.
        protocol: Protocol identifier used to select bot token and chat ID.
        fallback_message: Short message to send if the full message exceeds max_length.
            A link to the GitHub Actions run will be appended if available.
        max_length: Maximum character length before switching to fallback_message.
    """
    if len(message) > max_length:
        run_url = get_github_run_url()
        message = fallback_message
        if run_url:
            message += f"\n[Check the full logs]({run_url})"

    send_telegram_message(message, protocol)
