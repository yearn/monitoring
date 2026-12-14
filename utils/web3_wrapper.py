import functools
import os
import time
from typing import Any, Callable, Dict, List, TypeVar, cast
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from eth_typing import ChecksumAddress
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import ProviderConnectionError
from web3.providers.rpc import HTTPProvider
from web3.providers.rpc.utils import ExceptionRetryConfiguration
from web3.types import RPCEndpoint, RPCResponse

from utils.chains import PUBLIC_RPC_URLS, Chain
from utils.formatting import redact_urls
from utils.logger import get_logger
from utils.redact import redact_secrets

load_dotenv()

logger = get_logger("utils.web3")

# chain_id -> public RPC, used only when no PROVIDER_URL_{CHAIN}* env var is set.
DEFAULT_PROVIDER_URLS: Dict[int, str] = PUBLIC_RPC_URLS

# Per-request HTTP timeout in seconds. Bounds a stalled connection (e.g. a
# rate-limited public RPC that accepts but never answers) so retries can rotate.
REQUEST_TIMEOUT_SECONDS = 60

# HTTPProvider's quick same-URL retry, kept for blips (429/5xx, dropped
# connections) so a chain with a single RPC URL rides them out. Timeouts are
# left out: each one already waited REQUEST_TIMEOUT_SECONDS, and web3's default
# would wait 5 more times on the same stalled URL before rotation gets a turn.
TRANSIENT_HTTP_RETRY = ExceptionRetryConfiguration(errors=(ConnectionError, requests.HTTPError))

T = TypeVar("T")  # Generic type for return values

# Cap on the per-attempt backoff sleep so exponential growth cannot stall a run
# for hours (a single uncapped attempt could otherwise sleep for over an hour).
MAX_BACKOFF_SECONDS = 30

# Substrings identifying deterministic contract errors. These return identically
# from every provider, so retrying or rotating providers is pointless and only
# wastes time on backoff sleeps.
#   - "execution reverted": the call reverted on-chain.
#   - "could not decode contract function call": the contract returned empty/
#     malformed data (e.g. symbol() on a non-ERC20 address). The shape mismatch
#     is a property of the contract, not the provider, so it can never succeed
#     elsewhere.
NON_RETRYABLE_ERROR_MARKERS = (
    "execution reverted",
    "could not decode contract function call",
)


def _is_non_retryable(error: Exception) -> bool:
    """Return True for deterministic errors that won't change across providers/retries."""
    msg = str(error).lower()
    return any(marker in msg for marker in NON_RETRYABLE_ERROR_MARKERS)


def retry_with_provider_rotation(func):
    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        errors = {}
        total_attempts = self.max_retries * len(self.provider_urls)
        for attempt in range(total_attempts):
            try:
                return func(self, *args, **kwargs)
            except Exception as e:
                # Deterministic contract errors (e.g. reverts) can never succeed
                # on retry, so fail fast and let the caller handle it.
                if _is_non_retryable(e):
                    raise
                # Keyed by the full URL so providers sharing a host keep separate entries;
                # only the host is ever logged or raised.
                current_url = self.endpoint_uri
                errors[current_url] = redact_secrets(redact_urls(str(e)))
                logger.warning("Failed on %s: %s", redact_urls(current_url), errors[current_url])
                if attempt == total_attempts - 1:
                    break
                time.sleep(min(self.backoff_factor * (2**attempt), MAX_BACKOFF_SECONDS))
                self._rotate_provider()

        raise ProviderConnectionError(
            "All providers failed. Errors:\n" + "\n".join(f"{redact_urls(url)}: {err}" for url, err in errors.items())
        )

    return wrapper


class RetryProviders:
    """Base class for provider retry functionality"""

    def __init__(self, provider_urls: List[str], max_retries: int = 3, backoff_factor: float = 1):
        self.provider_urls = provider_urls
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.endpoint_uri = provider_urls[0]

    def _rotate_provider(self) -> None:
        """Switch to the next provider in the list"""
        current_index = self.provider_urls.index(self.endpoint_uri)
        next_index = (current_index + 1) % len(self.provider_urls)
        self.endpoint_uri = self.provider_urls[next_index]
        logger.warning("Switching to provider: %s", redact_urls(self.endpoint_uri))


class MultiHTTPProvider(HTTPProvider, RetryProviders):
    def __init__(
        self,
        providers: List[str],
        request_kwargs: Dict[str, Any] | None = None,
        max_retries: int = 3,
        backoff_factor: float = 1,
    ):
        providers = self._validate_urls(providers)
        RetryProviders.__init__(self, providers, max_retries, backoff_factor)
        # Copied so the caller's dict does not gain our timeout.
        self.request_kwargs = dict(request_kwargs or {})
        self.request_kwargs.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
        super().__init__(
            endpoint_uri=self.endpoint_uri,
            request_kwargs=self.request_kwargs,
            exception_retry_configuration=TRANSIENT_HTTP_RETRY,
        )

    def _validate_urls(self, urls: List[str]) -> List[str]:
        """Validate and filter provider URLs"""
        valid_urls = []
        for url in urls:
            if not url:
                continue
            try:
                parsed = urlparse(url)
                if not parsed.scheme or not parsed.netloc:
                    # Not logged: without a scheme, redact_urls can't recognise it and the key would leak.
                    logger.warning("Ignoring a provider URL with an invalid format")
                    continue
                if url not in valid_urls:
                    # A repeated URL would make rotation return to itself and skip the rest.
                    valid_urls.append(url)
            except Exception as e:
                logger.warning("Ignoring a provider URL that failed validation: %s", type(e).__name__)
        return valid_urls

    @retry_with_provider_rotation
    def make_request(self, method: str, params: List[Any]) -> RPCResponse:
        return super().make_request(method, params)


class Web3Client(RetryProviders):
    def __init__(self, chain: Chain):
        self.chain = chain
        provider_urls = self._get_provider_urls()
        RetryProviders.__init__(self, provider_urls)
        self.w3 = self._initialize_web3()

    def _initialize_web3(self) -> Web3:
        """Initialize Web3 with multi-provider setup"""
        provider_urls = self._get_provider_urls()
        provider = MultiHTTPProvider(providers=provider_urls, max_retries=3, backoff_factor=2)
        w3 = Web3(provider)
        # ValidationMiddleware sends eth_chainId around every eth_call, outnumbering
        # the real calls, only to check the chainId of outgoing transactions. These
        # scripts are read-only and never send one, so the check never applies.
        w3.middleware_onion.remove("validation")
        return w3

    def _rotate_provider(self) -> None:
        """Rotate the provider used by the underlying Web3 instance."""
        provider = self.w3.provider
        if not isinstance(provider, MultiHTTPProvider):
            raise ProviderConnectionError(f"Cannot rotate unsupported provider type {type(provider).__name__}")
        provider._rotate_provider()
        endpoint_uri = provider.endpoint_uri
        if endpoint_uri is None:
            raise ProviderConnectionError("Rotated provider has no endpoint URI")
        self.endpoint_uri = endpoint_uri

    def rotate_provider(self) -> None:
        """Move to the next configured provider, if there is more than one.

        `make_request` only rotates on transport errors. A provider that answers
        with a well-formed but useless body (`"result": null` for a block it has
        not seen yet) never trips that, so callers validating the body use this
        to try another provider before giving up.
        """
        if len(self.provider_urls) > 1:
            self._rotate_provider()

    def _get_provider_urls(self) -> List[str]:
        """Get provider URLs for the chain from environment variables, or its public RPC if none are set."""
        urls = []
        # Get default provider
        env_key = f"PROVIDER_URL_{self.chain.name.upper()}"
        url = os.getenv(env_key)
        if url:
            urls.append(url)

        # Get additional providers
        for i in range(1, 4):
            env_key = f"PROVIDER_URL_{self.chain.name.upper()}_{i}"
            url = os.getenv(env_key)
            if url:
                urls.append(url)

        if not urls:
            # Only fall back to a public RPC when nothing is configured, so a broken env RPC
            # fails loudly instead of being masked (and retries don't multiply per extra URL).
            default = DEFAULT_PROVIDER_URLS.get(self.chain.chain_id)
            if default:
                urls.append(default)

        if not urls:
            raise ValueError(f"No providers found for chain {self.chain.name}")
        # Same URL under two env vars would count twice towards the retry budget.
        return list(dict.fromkeys(urls))

    def execute(self, operation: Callable[..., T], *args, **kwargs) -> T:
        """Execute any Web3 operation with retry logic"""
        try:
            return operation(*args, **kwargs)
        except Exception as e:
            raise ProviderConnectionError(f"Operation failed on {self.chain.name}: {redact_secrets(str(e))}")

    @property
    def eth(self):
        """Access to eth namespace"""
        return self.w3.eth

    def get_contract(self, address: str, abi: List[Dict]) -> Contract:
        """Get contract instance"""
        return self.w3.eth.contract(address=cast(ChecksumAddress, address), abi=abi)

    def make_request(self, method: str, params: List[Any]) -> RPCResponse:
        """Send a raw JSON-RPC request, bypassing web3's response formatters.

        Use this when web3's typed accessors reject an otherwise valid response.
        `eth.get_block` on Polygon or pre-Bedrock Optimism, for example, raises
        on the 97-byte PoA `extraData` field unless the PoA middleware is
        injected. Provider rotation and retries still apply.
        """
        return self.w3.provider.make_request(RPCEndpoint(method), params)

    def batch_requests(self):
        return self.w3.batch_requests()

    # The only retry layer for batches: MultiHTTPProvider does not wrap
    # make_batch_request, so a failing batch is not retried at two levels.
    @retry_with_provider_rotation
    def execute_batch(self, batch):
        return batch.execute()


class ChainManager:
    _instances: Dict[Chain, Web3Client] = {}

    @classmethod
    def get_client(cls, chain: Chain) -> Web3Client:
        """Get or create Web3Client instance for specified chain"""
        if chain not in cls._instances:
            cls._instances[chain] = Web3Client(chain)
        return cls._instances[chain]
