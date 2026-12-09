"""Tests for web3_wrapper."""

import json
import os
import unittest
from unittest.mock import patch

import requests
from web3 import Web3

from utils.chains import Chain
from utils.web3_wrapper import (
    MAX_BACKOFF_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    MultiHTTPProvider,
    ProviderConnectionError,
    RetryProviders,
    Web3Client,
    retry_with_provider_rotation,
)


class _FakeProvider:
    """Minimal stand-in exposing the attributes retry_with_provider_rotation needs."""

    def __init__(self, side_effects):
        self.provider_urls = ["http://a", "http://b", "http://c", "http://d"]
        self.max_retries = 3
        self.backoff_factor = 2
        self.endpoint_uri = self.provider_urls[0]
        self._side_effects = list(side_effects)
        self.call_count = 0

    def _rotate_provider(self):
        idx = self.provider_urls.index(self.endpoint_uri)
        self.endpoint_uri = self.provider_urls[(idx + 1) % len(self.provider_urls)]

    @retry_with_provider_rotation
    def make_request(self):
        result = self._side_effects[self.call_count]
        self.call_count += 1
        if isinstance(result, Exception):
            raise result
        return result


class TestRetryWithProviderRotation(unittest.TestCase):
    """Tests for the provider-rotation retry decorator in utils.web3_wrapper."""

    def test_revert_fails_fast_without_retry(self):
        """Deterministic reverts must raise immediately, not retry across providers."""
        provider = _FakeProvider([ValueError("execution reverted: 0x")])
        with patch("utils.web3_wrapper.time.sleep") as mock_sleep:
            with self.assertRaises(ValueError):
                provider.make_request()
        self.assertEqual(provider.call_count, 1)
        mock_sleep.assert_not_called()

    def test_revert_marker_is_case_insensitive(self):
        provider = _FakeProvider([RuntimeError("('Execution Reverted', '0x')")])
        with patch("utils.web3_wrapper.time.sleep"):
            with self.assertRaises(RuntimeError):
                provider.make_request()
        self.assertEqual(provider.call_count, 1)

    def test_decode_failure_fails_fast_without_retry(self):
        """Empty/malformed return data (e.g. symbol() on a non-ERC20) is a
        contract-shape mismatch, deterministic across providers, so it must
        raise immediately instead of rotating through every RPC."""
        provider = _FakeProvider(
            [
                ValueError(
                    "Could not decode contract function call to symbol() with return data: b'', output_types: ['string']"
                )
            ]
        )
        with patch("utils.web3_wrapper.time.sleep") as mock_sleep:
            with self.assertRaises(ValueError):
                provider.make_request()
        self.assertEqual(provider.call_count, 1)
        mock_sleep.assert_not_called()

    def test_transient_error_retries_then_succeeds(self):
        provider = _FakeProvider([ConnectionError("boom"), ConnectionError("boom"), "ok"])
        with patch("utils.web3_wrapper.time.sleep"):
            self.assertEqual(provider.make_request(), "ok")
        self.assertEqual(provider.call_count, 3)

    def test_backoff_is_capped(self):
        """Exponential backoff must never exceed MAX_BACKOFF_SECONDS per attempt."""
        # All 12 attempts (3 retries * 4 providers) fail with a transient error.
        provider = _FakeProvider([ConnectionError("boom")] * 12)
        with patch("utils.web3_wrapper.time.sleep") as mock_sleep:
            with self.assertRaises(ProviderConnectionError):
                provider.make_request()
        slept = [call.args[0] for call in mock_sleep.call_args_list]
        self.assertTrue(slept)
        self.assertTrue(all(s <= MAX_BACKOFF_SECONDS for s in slept))

    def test_batch_rpc_error_rotates_underlying_web3_provider(self):
        """Batch-level retries must switch the provider that sends the request."""

        class _FailOnceBatch:
            def __init__(self):
                self.call_count = 0

            def execute(self):
                self.call_count += 1
                if self.call_count == 1:
                    raise RuntimeError("header not found")
                return ["ok"]

        provider_urls = ["https://rpc-a.example", "https://rpc-b.example"]
        provider = MultiHTTPProvider(provider_urls, max_retries=1, backoff_factor=0)
        client = Web3Client.__new__(Web3Client)
        RetryProviders.__init__(client, provider_urls, max_retries=1, backoff_factor=0)
        client.w3 = Web3(provider)
        batch = _FailOnceBatch()

        with patch("utils.web3_wrapper.time.sleep"):
            self.assertEqual(client.execute_batch(batch), ["ok"])

        self.assertEqual(batch.call_count, 2)
        self.assertEqual(provider.endpoint_uri, provider_urls[1])
        self.assertEqual(client.endpoint_uri, provider_urls[1])


class TestDefaultProviderUrls(unittest.TestCase):
    """Public RPC fallbacks used only when no PROVIDER_URL_{CHAIN}* env var is set."""

    def _client(self, chain: Chain) -> Web3Client:
        client = Web3Client.__new__(Web3Client)
        client.chain = chain
        return client

    def _env_without_providers(self) -> dict[str, str]:
        return {key: value for key, value in os.environ.items() if not key.startswith("PROVIDER_URL_")}

    PUBLIC_URLS = {Chain.HYPEREVM.chain_id: "https://public.example/evm"}

    def test_falls_back_to_public_rpc(self):
        with (
            patch.dict(os.environ, self._env_without_providers(), clear=True),
            patch("utils.web3_wrapper.DEFAULT_PROVIDER_URLS", self.PUBLIC_URLS),
        ):
            self.assertEqual(self._client(Chain.HYPEREVM)._get_provider_urls(), ["https://public.example/evm"])

    def test_env_provider_disables_public_fallback(self):
        env = {**self._env_without_providers(), "PROVIDER_URL_HYPEREVM": "https://custom.example/evm"}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("utils.web3_wrapper.DEFAULT_PROVIDER_URLS", self.PUBLIC_URLS),
        ):
            self.assertEqual(self._client(Chain.HYPEREVM)._get_provider_urls(), ["https://custom.example/evm"])

    def test_chain_without_default_still_requires_env(self):
        with (
            patch.dict(os.environ, self._env_without_providers(), clear=True),
            patch("utils.web3_wrapper.DEFAULT_PROVIDER_URLS", self.PUBLIC_URLS),
        ):
            with self.assertRaisesRegex(ValueError, "No providers found for chain MAINNET"):
                self._client(Chain.MAINNET)._get_provider_urls()

    def test_http_provider_uses_bounded_timeout(self):
        provider = MultiHTTPProvider(["https://custom.example/evm"])
        self.assertEqual(provider.request_kwargs["timeout"], REQUEST_TIMEOUT_SECONDS)
        self.assertLessEqual(REQUEST_TIMEOUT_SECONDS, 120)


class TestProviderErrorRedaction(unittest.TestCase):
    def test_all_providers_failed_error_hides_keys(self):
        url = "https://eth-mainnet.g.alchemy.com/v2/rpcsecretkey123456789"
        provider = MultiHTTPProvider([url], max_retries=1, backoff_factor=0)
        error = RuntimeError(f"429 Client Error: Too Many Requests for url: {url}")

        with (
            patch.dict(os.environ, {"PROVIDER_URL_MAINNET": url}),
            patch("web3.providers.rpc.HTTPProvider.make_request", side_effect=error),
            patch("utils.web3_wrapper.time.sleep"),
            self.assertRaises(ProviderConnectionError) as ctx,
        ):
            provider.make_request("eth_blockNumber", [])

        self.assertNotIn("rpcsecretkey123456789", str(ctx.exception))
        self.assertIn("eth-mainnet.g.alchemy.com", str(ctx.exception))


class TestProviderCredentialsStayOutOfDiagnostics(unittest.TestCase):
    """Provider URLs carry API keys, so logs and errors may only name the host."""

    URLS = ["https://rpc-a.example/v2/KEY_A", "https://rpc-b.example/v2/KEY_B"]

    def _assert_no_keys(self, text: str) -> None:
        self.assertNotIn("KEY_A", text)
        self.assertNotIn("KEY_B", text)

    def test_rotation_logs_only_the_host(self):
        provider = MultiHTTPProvider(self.URLS)

        with self.assertLogs("utils.web3", level="WARNING") as logs:
            provider._rotate_provider()

        self._assert_no_keys("\n".join(logs.output))
        self.assertIn("https://rpc-b.example/<redacted>", logs.output[0])

    def test_exhausted_retries_redact_logs_and_the_raised_error(self):
        """urllib3 repeats the key in a scheme-less path, on top of the URL itself."""
        provider = _FakeProvider(
            [
                ConnectionError(
                    f"HTTPSConnectionPool(host='rpc.example', port=443): Max retries exceeded with url: /v2/{key}"
                )
                for key in ["KEY_A", "KEY_B"]
            ]
        )
        provider.provider_urls = self.URLS
        provider.endpoint_uri = self.URLS[0]
        provider.max_retries = 1

        with (
            patch("utils.web3_wrapper.time.sleep"),
            self.assertLogs("utils.web3", level="WARNING") as logs,
            self.assertRaises(ProviderConnectionError) as raised,
        ):
            provider.make_request()

        self._assert_no_keys("\n".join(logs.output))
        self._assert_no_keys(str(raised.exception))
        self.assertIn("https://rpc-a.example/<redacted>", str(raised.exception))

    def test_providers_on_the_same_host_keep_separate_errors(self):
        provider = _FakeProvider([RuntimeError("429 rate limited"), RuntimeError("401 invalid key")])
        provider.provider_urls = ["https://rpc.example/v2/KEY_A", "https://rpc.example/v2/KEY_B"]
        provider.endpoint_uri = provider.provider_urls[0]
        provider.max_retries = 1

        with patch("utils.web3_wrapper.time.sleep"), self.assertRaises(ProviderConnectionError) as raised:
            provider.make_request()

        message = str(raised.exception)
        self.assertIn("429 rate limited", message)
        self.assertIn("401 invalid key", message)
        self._assert_no_keys(message)

    def test_malformed_url_in_an_error_does_not_replace_the_error(self):
        provider = _FakeProvider([RuntimeError("bad https://[broken/v2/KEY_A"), RuntimeError("bad again")])
        provider.provider_urls = ["https://rpc-a.example/v2/KEY_A", "https://rpc-b.example/v2/KEY_B"]
        provider.endpoint_uri = provider.provider_urls[0]
        provider.max_retries = 1

        with patch("utils.web3_wrapper.time.sleep"), self.assertRaises(ProviderConnectionError) as raised:
            provider.make_request()

        self._assert_no_keys(str(raised.exception))

    def test_invalid_url_is_not_logged(self):
        """Without a scheme the URL can't be redacted, so it must not be logged at all."""
        with self.assertLogs("utils.web3", level="WARNING") as logs:
            valid = MultiHTTPProvider(["rpc-a.example/v2/KEY_A", self.URLS[1]])._validate_urls(
                ["rpc-a.example/v2/KEY_A"]
            )

        self.assertEqual(valid, [])
        self._assert_no_keys("\n".join(logs.output))


class TestNoChainIdOverhead(unittest.TestCase):
    """web3's validation middleware sends eth_chainId around every eth_call; Web3Client drops it."""

    URLS = ["https://rpc-a.example", "https://rpc-b.example"]
    ABI = [
        {
            "name": "decimals",
            "type": "function",
            "stateMutability": "view",
            "inputs": [],
            "outputs": [{"type": "uint8", "name": ""}],
        }
    ]

    def _client(self) -> tuple[Web3Client, list[str]]:
        """Build a Web3Client whose HTTP posts are answered locally; return it and the methods sent."""
        sent: list[str] = []

        def post(_uri: object, data: bytes | dict, **_kwargs: object) -> bytes:
            body = json.loads(data) if isinstance(data, bytes) else data
            replies = []
            for request in body if isinstance(body, list) else [body]:
                sent.append(request["method"])
                result = {"eth_chainId": "0x1", "eth_call": "0x" + "00" * 31 + "06"}[request["method"]]
                replies.append({"jsonrpc": "2.0", "id": request["id"], "result": result})
            return json.dumps(replies if isinstance(body, list) else replies[0]).encode()

        with patch.object(Web3Client, "_get_provider_urls", return_value=self.URLS):
            client = Web3Client(Chain.MAINNET)
        provider = client.w3.provider
        assert isinstance(provider, MultiHTTPProvider)
        setattr(provider._request_session_manager, "make_post_request", post)
        return client, sent

    def test_calls_send_no_chain_id(self):
        client, sent = self._client()
        token = client.get_contract(Web3.to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"), self.ABI)

        results = [token.functions.decimals().call() for _ in range(3)]
        with client.batch_requests() as batch:
            batch.add(token.functions.decimals())
            batch.add(token.functions.decimals())
            results.extend(client.execute_batch(batch))

        self.assertEqual(results, [6] * 5)
        self.assertEqual(sent, ["eth_call"] * 5)


class TestRetryLayers(unittest.TestCase):
    """Each request has exactly one retry layer, so a dead provider is left quickly."""

    def test_timeout_goes_straight_to_rotation(self):
        """A stalled URL already waited the full timeout; retrying it in place only delays rotation."""
        provider = MultiHTTPProvider(["https://rpc-a.example", "https://rpc-b.example"], max_retries=1)
        posts: list[object] = []

        def stall(uri: object, *_args: object, **_kwargs: object) -> bytes:
            posts.append(uri)
            if uri == "https://rpc-a.example":
                raise requests.ReadTimeout("read timed out")
            return b'{"jsonrpc": "2.0", "id": 0, "result": "0x1"}'

        setattr(provider._request_session_manager, "make_post_request", stall)
        with patch("utils.web3_wrapper.time.sleep"), patch("web3.providers.rpc.rpc.time.sleep"):
            self.assertEqual(provider.make_request("eth_blockNumber", [])["result"], "0x1")
        self.assertEqual(posts, ["https://rpc-a.example", "https://rpc-b.example"])

    def test_rate_limit_is_retried_on_the_same_url(self):
        """A single-URL chain must still ride out a brief 429 burst."""
        provider = MultiHTTPProvider(["https://rpc-a.example"], max_retries=1)
        responses = [requests.HTTPError("429 Too Many Requests")] * 2 + [
            b'{"jsonrpc": "2.0", "id": 0, "result": "0x1"}'
        ]

        def rate_limited(*_args: object, **_kwargs: object) -> bytes:
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        setattr(provider._request_session_manager, "make_post_request", rate_limited)
        with patch("web3.providers.rpc.rpc.time.sleep"):
            self.assertEqual(provider.make_request("eth_blockNumber", [])["result"], "0x1")
        self.assertEqual(responses, [])

    def test_batch_is_retried_only_by_the_client(self):
        provider = MultiHTTPProvider(["https://rpc-a.example", "https://rpc-b.example"], max_retries=1)
        with patch("web3.providers.rpc.HTTPProvider.make_batch_request", side_effect=ConnectionError("down")) as sent:
            with self.assertRaises(ConnectionError):
                provider.make_batch_request([])
        self.assertEqual(sent.call_count, 1)

    def test_no_sleep_after_the_last_attempt(self):
        provider = _FakeProvider([ConnectionError("boom")] * 12)
        with patch("utils.web3_wrapper.time.sleep") as mock_sleep, self.assertRaises(ProviderConnectionError):
            provider.make_request()
        self.assertEqual(provider.call_count, 12)
        self.assertEqual(mock_sleep.call_count, 11)

    def test_caller_request_kwargs_are_not_mutated(self):
        kwargs = {"headers": {"x": "y"}}
        MultiHTTPProvider(["https://rpc-a.example"], request_kwargs=kwargs)
        self.assertEqual(kwargs, {"headers": {"x": "y"}})


class TestDuplicateProviderUrls(unittest.TestCase):
    def test_rotation_reaches_every_distinct_url(self):
        provider = MultiHTTPProvider(["https://rpc-a.example", "https://rpc-a.example", "https://rpc-b.example"])
        self.assertEqual(provider.provider_urls, ["https://rpc-a.example", "https://rpc-b.example"])
        provider._rotate_provider()
        self.assertEqual(provider.endpoint_uri, "https://rpc-b.example")

    def test_env_duplicates_are_dropped(self):
        client = Web3Client.__new__(Web3Client)
        client.chain = Chain.MAINNET
        env = {k: v for k, v in os.environ.items() if not k.startswith("PROVIDER_URL_")}
        env |= {"PROVIDER_URL_MAINNET": "https://a.example", "PROVIDER_URL_MAINNET_1": "https://a.example"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(client._get_provider_urls(), ["https://a.example"])
