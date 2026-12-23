"""Pytest fixtures shared across the test suite.

Tests are supposed to mock their own network dependencies. None of our tests
make real RPC calls or hit the contract source APIs. Code that touches ChainManager
or `fetch_source` patches the call site. The fixtures here are defense-in-
depth: they make sure that if a future test forgets a mock, the failure is a
clean "no token" / "no provider" rather than a slow live call that depends
on which env vars the developer happens to have set.
"""

import os
import warnings
from pathlib import Path

import pytest
from requests import HTTPError, Response


def _sourcify_miss(*args: object, **kwargs: object) -> Response:
    """Return a provider miss unless a test installs its own Sourcify response."""
    response = Response()
    response.status_code = 404
    raise HTTPError(response=response)


@pytest.fixture(autouse=True)
def _isolate_from_live_apis(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Block accidental live API/RPC calls and reset cross-test singletons.

    Strips `ETHERSCAN_TOKEN`, `TENDERLY_API_KEY`, every `PROVIDER_URL_*`, every `TELEGRAM_*`
    credential, and emergency webhook credentials so a missing mock short-circuits cheaply via
    the "no token / no provider / no credentials" code paths that already exist
    for production use. Also clears `DEFAULT_PROVIDER_URLS` so a public HyperEVM
    fallback cannot become a live RPC when a test forgets to mock ChainManager.
    Forces `LOG_LEVEL=INFO` so a developer's `.env`
    `LOG_LEVEL=DEBUG` (which skips Telegram sends) can't change tested behavior.
    Tests that intentionally exercise those code paths opt back in via
    monkeypatch / @patch.dict. This keeps local runs deterministic and matching
    CI, where none of these vars are set.

    Also clears `ChainManager._instances` so a real client object cached by
    one test can't leak into the next, and points `CACHE_DIR` at a per-test
    temp dir so the file-backed disk caches (utils.disk_cache) never litter the
    repo and never leak entries between tests. The in-memory proxy
    implementation cache is cleared for the same reason.
    """
    for key in list(os.environ):
        if key in {"ETHERSCAN_TOKEN", "LIQUIDITY_WEBHOOK_SECRET", "TENDERLY_API_KEY"} or key.startswith(
            ("PROVIDER_URL_", "TELEGRAM_", "LIQUIDITY_WEBHOOK_", "VAULTS_MOMMY_WEBHOOK_", "EMERGENCY_DISPATCH_")
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    # The public contract API has no credential gate, so block it at the transport.
    monkeypatch.setattr("utils.sourcify_contract.request_with_retry", _sourcify_miss)
    # `cache_path` reads this module global at call time when the env var is
    # unset, so keep both path entry points redirected for tests that patch env.
    monkeypatch.setattr("utils.paths.CACHE_DIR", str(tmp_path))
    monkeypatch.setattr("utils.cache.CACHE_DIR", str(tmp_path))
    try:
        # web3 7.16 imports websockets.legacy; keep this upstream import warning
        # from hiding warnings produced by tests in this repository.
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message="websockets.legacy is deprecated.*",
                category=DeprecationWarning,
                module="websockets.legacy",
            )
            from utils.web3_wrapper import ChainManager

        ChainManager._instances.clear()
        # HyperEVM (and any future public defaults) must not become live RPCs
        # when a test forgets to mock ChainManager.
        monkeypatch.setattr("utils.web3_wrapper.DEFAULT_PROVIDER_URLS", {})
    except Exception:  # noqa: BLE001 - test setup is best-effort
        pass
    # Tests mock RPC per test, often reusing addresses; a proxy implementation
    # cached by one test must not answer for the next.
    from utils.proxy import clear_implementation_cache

    clear_implementation_cache()

    # The Morpho Read API caches and its request budget last for one process.
    from protocols.morpho import _market_data, _read_api

    _market_data.reset_caches()
    monkeypatch.setattr(_read_api, "guard", _read_api.RequestGuard())
