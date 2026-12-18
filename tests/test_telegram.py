"""Tests for telegram."""

import os
import socket
import unittest
from unittest import mock
from unittest.mock import patch

import requests
from urllib3.exceptions import MaxRetryError, NameResolutionError, NewConnectionError, ProtocolError

from utils.telegram import TelegramError, send_envio_error_message, send_error_message, send_telegram_message


class TestTelegram(unittest.TestCase):
    """Tests for Telegram utility functions."""

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_success(self, mock_post):
        # Setup mock response
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        # Test with environment variables
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN_TEST": "test_token",
                "TELEGRAM_CHAT_ID_TEST": "test_chat_id",
                "LOG_LEVEL": "INFO",
            },
        ):
            # Should not raise any exceptions
            send_telegram_message("Test message", "test")

            # Verify the request was made with the correct parameters
            mock_post.assert_called_once()
            args, kwargs = mock_post.call_args
            self.assertEqual(kwargs["json"]["text"], "Test message")
            self.assertEqual(kwargs["json"]["parse_mode"], "Markdown")

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_plain_text_omits_parse_mode(self, mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN_TEST": "test_token",
                "TELEGRAM_CHAT_ID_TEST": "test_chat_id",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test message", "test", plain_text=True)

            kwargs = mock_post.call_args[1]
            self.assertEqual(kwargs["json"]["text"], "Test message")
            self.assertNotIn("parse_mode", kwargs["json"])

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_missing_credentials(self, mock_post):
        # Test with missing environment variables
        with patch.dict(os.environ, {}, clear=True):
            # Should not raise exceptions but log a warning
            with patch("utils.telegram.logger") as mock_logger:
                send_telegram_message("Test message", "test")
                mock_logger.warning.assert_any_call("Missing Telegram credentials for %s", "test")

            # Verify no request was made
            mock_post.assert_not_called()

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_failure(self, mock_post):
        # Setup mock response for failure
        mock_post.side_effect = requests.RequestException("Connection error")

        # Test with environment variables
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN_TEST": "test_token",
                "TELEGRAM_CHAT_ID_TEST": "test_chat_id",
                "LOG_LEVEL": "INFO",
            },
        ):
            # Should raise TelegramError
            with self.assertRaises(TelegramError):
                send_telegram_message("Test message", "test")

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_with_topic(self, mock_post):
        """When TELEGRAM_TOPIC_ID is set, message goes to topics chat with message_thread_id."""
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "TELEGRAM_CHAT_ID_TOPICS": "topics_chat_id",
                "TELEGRAM_TOPIC_ID_AAVE": "42",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test message", "aave")

            mock_post.assert_called_once()
            url = mock_post.call_args[0][0]
            kwargs = mock_post.call_args[1]
            self.assertEqual(kwargs["json"]["chat_id"], "topics_chat_id")
            self.assertEqual(kwargs["json"]["message_thread_id"], 42)
            self.assertIn("default_token", url)

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_topic_uses_default_bot(self, mock_post):
        """Topic routing always uses the default bot, even if protocol-specific bot exists."""
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "TELEGRAM_BOT_TOKEN_AAVE": "aave_specific_token",
                "TELEGRAM_CHAT_ID_TOPICS": "topics_chat_id",
                "TELEGRAM_TOPIC_ID_AAVE": "7",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test", "aave")
            url = mock_post.call_args[0][0]
            self.assertIn("default_token", url)
            self.assertNotIn("aave_specific_token", url)

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_no_topic_falls_back(self, mock_post):
        """Without topic ID, uses legacy per-protocol chat routing."""
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN_AAVE": "aave_token",
                "TELEGRAM_CHAT_ID_AAVE": "aave_chat_id",
                "TELEGRAM_CHAT_ID_TOPICS": "topics_chat_id",
                "TELEGRAM_TOPIC_ID_AAVE": "",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test", "aave")
            kwargs = mock_post.call_args[1]
            self.assertEqual(kwargs["json"]["chat_id"], "aave_chat_id")
            self.assertNotIn("message_thread_id", kwargs["json"])

    @patch("utils.telegram.requests.post")
    def test_send_telegram_message_test_override(self, mock_post):
        """TELEGRAM_TEST_CHAT_ID forces every message to one chat via the default bot.

        It overrides both topic and legacy routing, prepends a [protocol] label
        (Markdown-escaped so protocol names with `_` and the brackets don't trip a
        400 parse error), and never applies topic threading.
        """
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "dummy_group",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                # Production routing that must be ignored while the override is set:
                "TELEGRAM_BOT_TOKEN_AAVE": "aave_token",
                "TELEGRAM_CHAT_ID_TOPICS": "topics_chat_id",
                "TELEGRAM_TOPIC_ID_AAVE": "42",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test message", "aave")

            url = mock_post.call_args[0][0]
            kwargs = mock_post.call_args[1]
            self.assertIn("default_token", url)
            self.assertNotIn("aave_token", url)
            self.assertEqual(kwargs["json"]["chat_id"], "dummy_group")
            self.assertEqual(kwargs["json"]["text"], "\\[aave] Test message")
            self.assertNotIn("message_thread_id", kwargs["json"])

        # A protocol name with an underscore is the case the escaping protects:
        # unescaped, `[yearn_timelock]` is parsed as Markdown and 400s.
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "dummy_group",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test message", "yearn_timelock")
            self.assertEqual(
                mock_post.call_args[1]["json"]["text"],
                "\\[yearn\\_timelock] Test message",
            )

        # plain_text sends keep the label literal (no parse_mode → nothing to escape).
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "dummy_group",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_telegram_message("Test message", "yearn_timelock", plain_text=True)
            self.assertEqual(
                mock_post.call_args[1]["json"]["text"],
                "[yearn_timelock] Test message",
            )


class TestSendErrorMessage(unittest.TestCase):
    """Tests for utils.telegram.send_error_message (dedicated errors channel)."""

    @patch("utils.telegram.requests.post")
    def test_routes_to_errors_chat_with_label_silent_plain(self, mock_post):
        """With an errors chat configured, the message goes there labelled, silent, plain."""
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "",
                "TELEGRAM_TOPIC_ID_ERRORS": "",
                "TELEGRAM_CHAT_ID_ERRORS": "errors_chat_id",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                # Aave's own routing must be ignored — the error goes to the errors chat.
                "TELEGRAM_BOT_TOKEN_AAVE": "aave_token",
                "TELEGRAM_CHAT_ID_AAVE": "aave_chat_id",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_error_message("GraphQL boom", "aave")

        url = mock_post.call_args[0][0]
        json_body = mock_post.call_args[1]["json"]
        self.assertIn("default_token", url)
        self.assertEqual(json_body["chat_id"], "errors_chat_id")
        self.assertEqual(json_body["text"], "[aave] GraphQL boom")
        self.assertTrue(json_body["disable_notification"])
        self.assertNotIn("parse_mode", json_body)  # plain text

    @patch("utils.telegram.requests.post")
    def test_errors_topic_takes_precedence(self, mock_post):
        """TELEGRAM_TOPIC_ID_ERRORS routes to the topics group on the errors thread."""
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "",
                "TELEGRAM_TOPIC_ID_ERRORS": "99",
                "TELEGRAM_CHAT_ID_ERRORS": "errors_chat_id",
                "TELEGRAM_CHAT_ID_TOPICS": "topics_chat_id",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_error_message("boom", "morpho")

        json_body = mock_post.call_args[1]["json"]
        self.assertEqual(json_body["chat_id"], "topics_chat_id")
        self.assertEqual(json_body["message_thread_id"], 99)
        self.assertEqual(json_body["text"], "[morpho] boom")

    @patch("utils.telegram.requests.post")
    def test_falls_back_to_protocol_channel_when_unconfigured(self, mock_post):
        """With no errors destination set, the error routes to the protocol's own chat (no label)."""
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "",
                "TELEGRAM_TOPIC_ID_ERRORS": "",
                "TELEGRAM_CHAT_ID_ERRORS": "",
                "TELEGRAM_TOPIC_ID_AAVE": "",
                "TELEGRAM_BOT_TOKEN_AAVE": "aave_token",
                "TELEGRAM_CHAT_ID_AAVE": "aave_chat_id",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_error_message("GraphQL boom", "aave")

        url = mock_post.call_args[0][0]
        json_body = mock_post.call_args[1]["json"]
        self.assertIn("aave_token", url)
        self.assertEqual(json_body["chat_id"], "aave_chat_id")
        self.assertEqual(json_body["text"], "GraphQL boom")  # no [label] prefix on fallback
        self.assertTrue(json_body["disable_notification"])
        self.assertNotIn("parse_mode", json_body)  # plain text


class TestSendEnvioErrorMessage(unittest.TestCase):
    """Tests for utils.telegram.send_envio_error_message (dedicated envio channel)."""

    @staticmethod
    def _ok_response(mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

    @patch("utils.telegram.requests.post")
    def test_routes_to_envio_chat_with_label_silent_plain(self, mock_post):
        """With an envio chat configured, the message goes there labelled, silent, plain."""
        self._ok_response(mock_post)

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "",
                "TELEGRAM_CHAT_ID_ENVIO": "envio_chat_id",
                # The errors channel must not win — envio problems have their own chat.
                "TELEGRAM_CHAT_ID_ERRORS": "errors_chat_id",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_envio_error_message("Indexer stale on Mainnet", "yearn")

        url = mock_post.call_args[0][0]
        json_body = mock_post.call_args[1]["json"]
        self.assertIn("default_token", url)
        self.assertEqual(json_body["chat_id"], "envio_chat_id")
        self.assertNotIn("message_thread_id", json_body)  # standalone chat, no topic
        self.assertEqual(json_body["text"], "[yearn] Indexer stale on Mainnet")
        self.assertTrue(json_body["disable_notification"])
        self.assertNotIn("parse_mode", json_body)  # plain text

    def test_alert_protocol_changes_stored_key_only(self):
        """alert_protocol overrides the stored key; label and chat stay the same."""
        for env in (
            {"TELEGRAM_CHAT_ID_ENVIO": "envio_chat_id", "TELEGRAM_CHAT_ID_ERRORS": ""},
            {"TELEGRAM_CHAT_ID_ENVIO": "", "TELEGRAM_CHAT_ID_ERRORS": "errors_chat_id"},
            {"TELEGRAM_CHAT_ID_ENVIO": "", "TELEGRAM_CHAT_ID_ERRORS": ""},
        ):
            with (
                self.subTest(env=env),
                patch.dict(os.environ, env),
                patch("utils.telegram.send_telegram_message") as mock_send,
            ):
                send_envio_error_message("GraphQL boom", "yearn", alert_protocol="yearn-internal")

                kwargs = mock_send.call_args.kwargs
                self.assertEqual(kwargs["origin_protocol"], "yearn-internal")
                if env["TELEGRAM_CHAT_ID_ENVIO"] or env["TELEGRAM_CHAT_ID_ERRORS"]:
                    self.assertEqual(mock_send.call_args.args[0], "[yearn] GraphQL boom")
                else:
                    self.assertEqual(kwargs["channel"], "yearn")

    @patch("utils.telegram.requests.post")
    def test_labels_originating_protocol(self, mock_post):
        """Every monitor's envio problems land in one chat, labelled by origin."""
        self._ok_response(mock_post)

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "",
                "TELEGRAM_CHAT_ID_ENVIO": "envio_chat_id",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_envio_error_message("GraphQL boom", "timelock")

        json_body = mock_post.call_args[1]["json"]
        self.assertEqual(json_body["chat_id"], "envio_chat_id")
        self.assertEqual(json_body["text"], "[timelock] GraphQL boom")

    @patch("utils.telegram.requests.post")
    def test_falls_back_to_errors_channel_when_unconfigured(self, mock_post):
        """With TELEGRAM_CHAT_ID_ENVIO unset, the alert routes to the errors channel."""
        self._ok_response(mock_post)

        with patch.dict(
            os.environ,
            {
                "TELEGRAM_TEST_CHAT_ID": "",
                "TELEGRAM_CHAT_ID_ENVIO": "",
                "TELEGRAM_TOPIC_ID_ERRORS": "",
                "TELEGRAM_CHAT_ID_ERRORS": "errors_chat_id",
                "TELEGRAM_BOT_TOKEN_DEFAULT": "default_token",
                "LOG_LEVEL": "INFO",
            },
        ):
            send_envio_error_message("GraphQL boom", "yearn")

        json_body = mock_post.call_args[1]["json"]
        self.assertEqual(json_body["chat_id"], "errors_chat_id")
        self.assertEqual(json_body["text"], "[yearn] GraphQL boom")


class TestTelegramHardening(unittest.TestCase):
    """Rate-limit retry, secret redaction, and UTF-16 truncation."""

    _ENV = {"TELEGRAM_BOT_TOKEN_TEST": "123:tok", "TELEGRAM_CHAT_ID_TEST": "chat", "LOG_LEVEL": "INFO"}

    @staticmethod
    def _rate_limited(retry_after: int) -> mock.Mock:
        response = mock.Mock(status_code=429, text="Too Many Requests")
        response.json.return_value = {"ok": False, "parameters": {"retry_after": retry_after}}
        response.raise_for_status.side_effect = requests.HTTPError("429", response=response)
        return response

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_rate_limit_is_retried_once_after_retry_after(self, mock_post, mock_sleep):
        ok = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        mock_post.side_effect = [self._rate_limited(3), ok]

        with patch.dict(os.environ, self._ENV):
            send_telegram_message("msg", "test")

        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(3)

    @patch("utils.telegram.store.record_alert", return_value=1)
    @patch("utils.telegram.requests.post")
    def test_history_message_replaces_the_stored_text_on_every_path(self, mock_post, mock_record):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        test_chat = {"TELEGRAM_TEST_CHAT_ID": "t"}
        environments = [
            self._ENV,
            {**self._ENV, "LOG_LEVEL": "DEBUG"},
            {**self._ENV, "TELEGRAM_CHAT_ID_TEST": ""},
            {**self._ENV, **test_chat, "TELEGRAM_BOT_TOKEN_DEFAULT": "123:tok"},
            {**self._ENV, **test_chat, "TELEGRAM_BOT_TOKEN_DEFAULT": ""},
        ]
        for env in environments:
            with self.subTest(env=env), patch.dict(os.environ, env):
                mock_record.reset_mock()
                send_telegram_message("private figures", "test", plain_text=True, history_message="public")
                mock_record.assert_called_once()
                self.assertEqual(mock_record.call_args.kwargs["message"], "public")
        self.assertIn("private figures", mock_post.call_args_list[0].kwargs["json"]["text"])

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_long_retry_after_is_not_waited(self, mock_post, mock_sleep):
        mock_post.return_value = self._rate_limited(600)

        with patch.dict(os.environ, self._ENV), self.assertRaises(TelegramError):
            send_telegram_message("msg", "test")

        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    @staticmethod
    def _http_error(status_code: int, text: str) -> mock.Mock:
        response = mock.Mock(status_code=status_code, text=text)
        response.json.return_value = {"ok": False}
        response.raise_for_status.side_effect = requests.HTTPError(str(status_code), response=response)
        return response

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_server_error_is_retried(self, mock_post, mock_sleep):
        ok = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        mock_post.side_effect = [self._http_error(502, "Bad Gateway"), ok]

        with patch.dict(os.environ, self._ENV):
            self.assertTrue(send_telegram_message("msg", "test"))

        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(1)

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_client_error_is_not_retried(self, mock_post, mock_sleep):
        mock_post.return_value = self._http_error(400, "Bad Request: chat not found")

        with patch.dict(os.environ, self._ENV), self.assertRaises(TelegramError):
            send_telegram_message("msg", "test")

        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_connect_timeout_retry_is_not_flagged_as_duplicate(self, mock_post, mock_sleep):
        ok = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        mock_post.side_effect = [requests.ConnectTimeout("connect timed out"), ok]

        with patch.dict(os.environ, self._ENV), patch("utils.telegram.store.update_alert_delivery") as update:
            send_telegram_message("msg", "test")

        self.assertEqual(mock_post.call_count, 2)
        self.assertIsNone(update.call_args.kwargs["error"])

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_refused_connection_and_dns_failure_retries_are_not_flagged_as_duplicate(self, mock_post, mock_sleep):
        # requests wraps both as ConnectionError(MaxRetryError(reason=NewConnectionError)):
        # the TCP connection never opened, so Telegram cannot have the first attempt.
        url = "https://api.telegram.org/bot123:tok/sendMessage"
        reasons = {
            "refused": NewConnectionError(
                mock.Mock(), "Failed to establish a new connection: [Errno 61] Connection refused"
            ),
            "dns": NameResolutionError(
                "api.telegram.org", mock.Mock(), socket.gaierror(8, "nodename nor servname provided")
            ),
        }
        ok = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        for label, reason in reasons.items():
            with self.subTest(label):
                mock_post.reset_mock()
                error = requests.ConnectionError(MaxRetryError(mock.Mock(), url, reason))
                mock_post.side_effect = [error, ok]

                with patch.dict(os.environ, self._ENV), patch("utils.telegram.store.update_alert_delivery") as update:
                    send_telegram_message("msg", "test")

                self.assertEqual(mock_post.call_count, 2)
                self.assertIsNone(update.call_args.kwargs["error"])

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_body_cut_off_after_headers_is_retried_as_possible_duplicate(self, mock_post, mock_sleep):
        # A reset while reading the response body raises ChunkedEncodingError, which is
        # not a ConnectionError. Telegram may already have accepted the message.
        ok = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        cut_off = requests.exceptions.ChunkedEncodingError(
            ProtocolError("Response ended prematurely"),
        )
        mock_post.side_effect = [cut_off, ok]

        with patch.dict(os.environ, self._ENV), patch("utils.telegram.store.update_alert_delivery") as update:
            self.assertTrue(send_telegram_message("msg", "test"))

        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(1)
        self.assertIn("possible duplicate", update.call_args.kwargs["error"])
        self.assertIn("ChunkedEncodingError", update.call_args.kwargs["error"])

    @patch("utils.telegram.time.sleep")
    @patch("utils.telegram.requests.post")
    def test_retry_failure_text_redacts_bot_token(self, mock_post, mock_sleep):
        url = "https://api.telegram.org/bot123:tok/sendMessage"
        mock_post.side_effect = requests.ConnectionError(f"Max retries exceeded with url: {url}")

        with patch.dict(os.environ, self._ENV), self.assertRaises(TelegramError) as raised:
            send_telegram_message("msg", "test")

        self.assertEqual(mock_post.call_count, 3)
        self.assertNotIn("123:tok", str(raised.exception))

    @patch("utils.telegram.requests.post")
    def test_secrets_are_redacted_before_send(self, mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        url = "https://eth-mainnet.g.alchemy.com/v2/supersecretkey12345"

        with patch.dict(os.environ, {**self._ENV, "PROVIDER_URL_MAINNET": url}):
            send_telegram_message(f"crashed: 429 for url: {url}", "test", plain_text=True)

        text = mock_post.call_args.kwargs["json"]["text"]
        self.assertNotIn("supersecretkey12345", text)
        self.assertIn("eth-mainnet.g.alchemy.com/REDACTED", text)

    @patch("utils.telegram.requests.post")
    def test_truncation_counts_utf16_units(self, mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(os.environ, self._ENV):
            send_telegram_message("🚨" * 3000, "test")

        payload = mock_post.call_args.kwargs["json"]
        self.assertLessEqual(len(payload["text"].encode("utf-16-le")) // 2, 4096)
        self.assertTrue(payload["text"].endswith("..."))
        self.assertNotIn("parse_mode", payload)

    @patch("utils.telegram.requests.post")
    def test_lone_surrogate_is_replaced_and_still_sent(self, mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))

        with patch.dict(os.environ, self._ENV):
            self.assertTrue(send_telegram_message("cut mid-emoji \ud83d here 🚨", "test"))

        text = mock_post.call_args.kwargs["json"]["text"]
        self.assertEqual(text, "cut mid-emoji \ufffd here 🚨")
        text.encode("utf-8")

    @patch("utils.telegram.requests.post")
    def test_test_chat_label_is_counted_in_the_limit(self, mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        env = {"TELEGRAM_BOT_TOKEN_DEFAULT": "123:tok", "TELEGRAM_TEST_CHAT_ID": "dummy", "LOG_LEVEL": "INFO"}

        for body in ("x" * 5000, "y" * 4096, "🚨" * 2048):
            with self.subTest(length=len(body)), patch.dict(os.environ, env):
                send_telegram_message(body, "yearn_timelock")

                payload = mock_post.call_args.kwargs["json"]
                self.assertLessEqual(len(payload["text"].encode("utf-16-le")) // 2, 4096)
                self.assertTrue(payload["text"].startswith("[yearn_timelock] "))
                self.assertNotIn("parse_mode", payload)

    @patch("utils.telegram.requests.post")
    def test_test_chat_label_stays_escaped_when_it_fits(self, mock_post):
        mock_post.return_value = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        env = {"TELEGRAM_BOT_TOKEN_DEFAULT": "123:tok", "TELEGRAM_TEST_CHAT_ID": "dummy", "LOG_LEVEL": "INFO"}

        with patch.dict(os.environ, env):
            send_telegram_message("short", "yearn_timelock")

        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["text"], "\\[yearn\\_timelock] short")
        self.assertEqual(payload["parse_mode"], "Markdown")

    @patch("utils.telegram.requests.post")
    def test_test_chat_override_retries_parse_errors_as_plain_text(self, mock_post):
        bad = mock.Mock(status_code=400, text="Bad Request: can't parse entities")
        bad.json.return_value = {}
        bad.raise_for_status.side_effect = requests.HTTPError("400", response=bad)
        ok = mock.Mock(status_code=200, raise_for_status=mock.Mock(return_value=None))
        mock_post.side_effect = [bad, ok]

        env = {"TELEGRAM_BOT_TOKEN_DEFAULT": "123:tok", "TELEGRAM_TEST_CHAT_ID": "dummy", "LOG_LEVEL": "INFO"}
        with patch.dict(os.environ, env):
            send_telegram_message("*unbalanced", "test")

        self.assertEqual(mock_post.call_count, 2)
        self.assertNotIn("parse_mode", mock_post.call_args.kwargs["json"])


class TestTelegramCredentialsConfigured(unittest.TestCase):
    """The predicate must agree with whether send_telegram_message attempts delivery."""

    CASES: dict[str, dict[str, str]] = {
        "nothing configured": {},
        "default token, no chat": {"TELEGRAM_BOT_TOKEN_DEFAULT": "t"},
        "chat, no token": {"TELEGRAM_CHAT_ID_PENDLE": "-1"},
        "default token and chat": {"TELEGRAM_BOT_TOKEN_DEFAULT": "t", "TELEGRAM_CHAT_ID_PENDLE": "-1"},
        "protocol token and chat": {"TELEGRAM_BOT_TOKEN_PENDLE": "t", "TELEGRAM_CHAT_ID_PENDLE": "-1"},
        "topic without topics chat": {"TELEGRAM_TOPIC_ID_PENDLE": "7", "TELEGRAM_BOT_TOKEN_DEFAULT": "t"},
        "topic without default token": {"TELEGRAM_TOPIC_ID_PENDLE": "7", "TELEGRAM_CHAT_ID_TOPICS": "-2"},
        "topic configured": {
            "TELEGRAM_TOPIC_ID_PENDLE": "7",
            "TELEGRAM_CHAT_ID_TOPICS": "-2",
            "TELEGRAM_BOT_TOKEN_DEFAULT": "t",
        },
        "topic ignores protocol chat": {
            "TELEGRAM_TOPIC_ID_PENDLE": "7",
            "TELEGRAM_BOT_TOKEN_PENDLE": "t",
            "TELEGRAM_CHAT_ID_PENDLE": "-1",
        },
        "test chat without default token": {"TELEGRAM_TEST_CHAT_ID": "-3", "TELEGRAM_BOT_TOKEN_PENDLE": "t"},
        "test chat configured": {"TELEGRAM_TEST_CHAT_ID": "-3", "TELEGRAM_BOT_TOKEN_DEFAULT": "t"},
    }

    def test_matches_send_telegram_message(self) -> None:
        from utils import telegram

        for name, env in self.CASES.items():
            with (
                self.subTest(name),
                patch.dict(os.environ, {"LOG_LEVEL": "INFO", **env}, clear=True),
                patch.object(telegram, "_deliver"),
                patch.object(telegram, "_record_alert_safe", return_value=None),
            ):
                self.assertEqual(
                    telegram.telegram_credentials_configured("PENDLE"),
                    telegram.send_telegram_message("msg", "PENDLE"),
                )

    def test_debug_log_level_does_not_count_as_missing(self) -> None:
        from utils import telegram

        env = {"LOG_LEVEL": "DEBUG", "TELEGRAM_BOT_TOKEN_DEFAULT": "t", "TELEGRAM_CHAT_ID_PENDLE": "-1"}
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(telegram.telegram_credentials_configured("PENDLE"))
