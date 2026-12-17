from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from utils import paths, store
from utils.alert import Alert, AlertSeverity, send_alert
from utils.telegram import TelegramError, send_error_message, send_telegram_message


def _use_cache_dir(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(paths, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(store, "_initialized", False)
    monkeypatch.setattr(store, "_initialized_path", None)


def test_raw_send_records_protocol(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")
    with patch("utils.telegram._post_message", return_value=None) as post:
        send_telegram_message("hello", "aave")
    post.assert_called_once()
    row = store.query_alerts()[0]
    assert row["source"] == "protocol"
    assert row["protocol"] == "aave"
    assert row["severity"] is None
    assert row["delivery_status"] == "delivered"


def test_send_alert_records_severity_and_origin(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ROUTED", "chat")
    with patch("utils.telegram._post_message", return_value=None):
        send_alert(Alert(AlertSeverity.HIGH, "boom", "aave", channel="routed"))
    row = store.query_alerts()[0]
    assert row["protocol"] == "aave"
    assert row["channel"] == "routed"
    assert row["severity"] == "HIGH"


def test_error_message_records_ops_source(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ERRORS", "chat")
    with patch("utils.telegram._post_message", return_value=None):
        send_error_message("boom", "aave")
    row = store.query_alerts()[0]
    assert row["source"] == "ops_error"
    assert row["protocol"] == "aave"
    assert row["channel"] == "errors"


def test_capture_failures_are_swallowed(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")
    with patch("utils.telegram.store.record_alert", side_effect=RuntimeError("db down")):
        with patch("utils.telegram._post_message", return_value=None) as post:
            send_telegram_message("hello", "aave")
    post.assert_called_once()


def test_delivery_update_failure_is_swallowed(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")
    with patch("utils.telegram.store.update_alert_delivery", side_effect=RuntimeError("db down")):
        with patch("utils.telegram._post_message", return_value=None):
            send_telegram_message("hello", "aave")


def test_telegram_failure_marks_failed_and_reraises(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")
    with patch("utils.telegram._post_message", side_effect=TelegramError("bad")):
        with pytest.raises(TelegramError):
            send_telegram_message("hello", "aave")
    row = store.query_alerts()[0]
    assert row["delivery_status"] == "failed"
    assert row["delivery_error"] == "bad"


def test_parse_entities_error_retries_as_plain_text(monkeypatch, tmp_path):
    """A 400 'can't parse entities' must fall back to a plain-text resend.

    Without this, a malformed-Markdown alert can never deliver, and monitors that
    gate their dedupe cursor on delivery re-send the whole batch every run.
    """
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")

    parse_error = TelegramError("Failed to send telegram message: 400 ... can't parse entities: ...")

    def fake_post(bot_token, chat_id, message, plain_text, disable_notification, topic_id=None):
        if not plain_text:
            raise parse_error  # Markdown attempt fails

    with patch("utils.telegram._post_message", side_effect=fake_post) as post:
        send_telegram_message("`broken", "aave")

    # First call Markdown (raises), second call plain text (succeeds).
    assert post.call_count == 2
    assert post.call_args_list[0].args[3] is False
    assert post.call_args_list[1].args[3] is True
    assert store.query_alerts()[0]["delivery_status"] == "delivered"


def test_parse_entities_error_plain_retry_failure_marks_failed(monkeypatch, tmp_path):
    """If even the plain-text retry fails, the alert is marked failed and re-raises."""
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")

    def fake_post(bot_token, chat_id, message, plain_text, disable_notification, topic_id=None):
        if not plain_text:
            raise TelegramError("can't parse entities")
        raise TelegramError("chat not found")

    with patch("utils.telegram._post_message", side_effect=fake_post):
        with pytest.raises(TelegramError):
            send_telegram_message("`broken", "aave")
    row = store.query_alerts()[0]
    assert row["delivery_status"] == "failed"
    assert row["delivery_error"] is not None
    assert "chat not found" in row["delivery_error"]


def test_missing_credentials_and_debug_are_recorded(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    send_telegram_message("missing", "aave")
    assert store.query_alerts()[0]["delivery_status"] == "skipped_missing_credentials"

    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    send_telegram_message("debug", "aave")
    assert store.query_alerts()[0]["delivery_status"] == "skipped_debug"


def _connection_reset() -> requests.ConnectionError:
    return requests.ConnectionError(
        ConnectionResetError(104, "Connection reset by peer"),
    )


def test_connection_reset_then_success_is_delivered_with_duplicate_note(monkeypatch, tmp_path):
    """A reset is retried; history records delivery and that Telegram may have it twice."""
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "123:token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")
    ok = MagicMock(status_code=200)
    with (
        patch("utils.telegram.requests.post", side_effect=[_connection_reset(), ok]) as post,
        patch("utils.telegram.time.sleep") as sleep,
    ):
        assert send_telegram_message("hello", "aave") is True

    assert post.call_count == 2
    sleep.assert_called_once_with(1)
    row = store.query_alerts()[0]
    assert row["delivery_status"] == "delivered"
    note = row["delivery_error"]
    assert note is not None
    assert "possible duplicate" in note
    assert "Connection reset by peer" in note


def test_persistent_connection_reset_marks_failed_after_bounded_retries(monkeypatch, tmp_path):
    _use_cache_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN_DEFAULT", "123:token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_AAVE", "chat")
    with (
        patch("utils.telegram.requests.post", side_effect=_connection_reset()) as post,
        patch("utils.telegram.time.sleep") as sleep,
        pytest.raises(TelegramError, match="after 3 attempts"),
    ):
        send_telegram_message("hello", "aave")

    assert post.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [1, 3]
    row = store.query_alerts()[0]
    assert row["delivery_status"] == "failed"
    assert row["delivery_error"] is not None
    assert "Connection reset by peer" in row["delivery_error"]
