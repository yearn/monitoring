"""Tests for the Morpho Read API client, its request budget, and its typed readers."""

import contextlib
import threading
import unittest
from typing import Any
from unittest.mock import patch

import requests

from protocols.morpho import _market_data, _parallel, _read_api
from protocols.morpho._read_api import MorphoApiError, MorphoNotFoundError, MorphoRateLimitError
from protocols.morpho._shared import FailureLog
from protocols.morpho._vault_data import AdapterKind, fetch_v1_allocations, fetch_v2_adapters
from tests.morpho_api_fakes import NOW, USDC, WETH, ZERO_ADDRESS, FakeMorphoApi, http_error
from utils.chains import Chain

VAULT = "0x" + "11" * 20
MARKET = "0x" + "ab" * 32


class TestTransport(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())

    def test_retries_server_errors_and_counts_every_attempt(self) -> None:
        self.api.routes["/x"] = http_error(503)
        with self.assertRaisesRegex(MorphoApiError, "Failed to fetch x after 4 attempts"):
            _read_api.get_payload("/x", "x")
        self.assertEqual(len(self.api.requests), 4)
        self.assertEqual(_read_api.guard.requests_in_window, 4)

    def test_rate_limit_is_not_retried_and_stops_every_later_request(self) -> None:
        self.api.routes["/x"] = http_error(429, {"Retry-After": "604800"})
        with self.assertRaisesRegex(MorphoRateLimitError, "604800s"):
            _read_api.get_payload("/x", "x")
        with self.assertRaisesRegex(MorphoRateLimitError, "Skipped y"):
            _read_api.get_payload("/y", "y")
        self.assertEqual(self.api.requests, ["/x"])

    def test_requests_resume_after_retry_after(self) -> None:
        self.api.routes |= {"/x": http_error(429, {"Retry-After": "soon"}), "/y": {"data": {}}}
        with patch("protocols.morpho._read_api.time.monotonic", return_value=1000.0) as clock:
            with self.assertRaises(MorphoRateLimitError):
                _read_api.get_payload("/x", "x")
            clock.return_value += _read_api.DEFAULT_RETRY_AFTER_SECONDS - 1
            with self.assertRaises(MorphoRateLimitError):
                _read_api.get_payload("/y", "y")
            clock.return_value += 1
            _read_api.get_payload("/y", "y")

    def test_budget_refuses_requests_until_the_window_moves_on(self) -> None:
        self.api.routes["/x"] = {"data": {}}
        with (
            patch.object(_read_api, "MAX_REQUESTS_PER_WINDOW", 2),
            patch("protocols.morpho._read_api.time.monotonic", return_value=1000.0) as clock,
        ):
            _read_api.get_payload("/x", "x")
            _read_api.get_payload("/x", "x")
            with self.assertRaisesRegex(MorphoRateLimitError, "budget of 2 requests"):
                _read_api.get_payload("/x", "x")
            clock.return_value += _read_api.RATE_WINDOW_SECONDS
            _read_api.get_payload("/x", "x")
        self.assertEqual(len(self.api.requests), 3)

    def test_two_full_budgets_stay_below_the_seven_day_block(self) -> None:
        """markets.py and markets_v2.py run back to back from one IP."""
        self.assertLess(2 * _read_api.MAX_REQUESTS_PER_WINDOW, 834)

    def test_outage_pauses_requests_after_consecutive_failures(self) -> None:
        self.api.routes["/x"] = requests.ConnectionError("down")
        for _ in range(_read_api.MAX_CONSECUTIVE_FAILURES):
            with self.assertRaisesRegex(MorphoApiError, "Failed to fetch"):
                _read_api.get_payload("/x", "x")
        sent = len(self.api.requests)
        with self.assertRaisesRegex(MorphoRateLimitError, "failed 3 requests in a row"):
            _read_api.get_payload("/x", "x")
        self.assertEqual(len(self.api.requests), sent)

    def test_a_shorter_pause_does_not_lift_a_longer_one(self) -> None:
        """Parallel requests can each get a 429, and the last answer must not win."""
        with patch("protocols.morpho._read_api.time.monotonic", return_value=1000.0) as clock:
            _read_api.guard.pause(604_800, "blocked")
            _read_api.guard.pause(600, "slow down")
            clock.return_value += 601
            with self.assertRaisesRegex(MorphoRateLimitError, "blocked"):
                _read_api.guard.acquire("x")

    def test_unknown_resource_raises_not_found(self) -> None:
        with self.assertRaises(MorphoNotFoundError):
            _read_api.get_payload("/missing", "missing")
        self.assertEqual(len(self.api.requests), 1)

    def test_unusable_payloads_raise(self) -> None:
        for payload in ({}, {"data": None}, []):
            with self.subTest(payload=payload):
                self.api.routes["/x"] = payload
                with self.assertRaisesRegex(MorphoApiError, "returned no data"):
                    _read_api.get_payload("/x", "x")

    def test_pages_follow_the_cursor_lazily(self) -> None:
        self.api.pages["/x"] = [[{"n": 1}], [{"n": 2}], [{"n": 3}]]
        self.assertEqual(list(_read_api.iter_pages("/x", "x")), [[{"n": 1}], [{"n": 2}], [{"n": 3}]])
        self.api.requests.clear()
        next(_read_api.iter_pages("/x", "x"))
        self.assertEqual(len(self.api.requests), 1)

    def test_a_page_without_a_usable_cursor_is_not_a_complete_list(self) -> None:
        self.api.routes["/x"] = {"data": []}
        with self.assertRaisesRegex(MorphoApiError, "omitted cursor"):
            list(_read_api.iter_pages("/x", "x"))
        self.api.routes["/x"] = {"data": [], "cursor": "same"}
        with self.assertRaisesRegex(MorphoApiError, "repeated a page cursor"):
            list(_read_api.iter_pages("/x", "x"))


class TestParallelReads(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())

    def test_parallel_reads_keep_their_order_and_their_own_errors(self) -> None:
        self.api.routes |= {f"/{n}": {"data": {"n": n}} for n in range(20)}
        self.api.routes["/7"] = http_error(404)
        reads = _parallel.read_parallel(lambda n: _read_api.get_object(f"/{n}", str(n))["n"], range(20))
        self.assertIsInstance(reads.pop(7).exception(), MorphoNotFoundError)
        self.assertEqual([read.result() for read in reads], [n for n in range(20) if n != 7])
        self.assertEqual(_read_api.guard.requests_in_window, 20)

    def test_parallel_reads_run_at_the_same_time(self) -> None:
        # Every read waits for all the others, so running them in turn would time out.
        barrier = threading.Barrier(_read_api.MAX_PARALLEL_REQUESTS, timeout=5)
        reads = _parallel.read_parallel(lambda _: barrier.wait(), range(_read_api.MAX_PARALLEL_REQUESTS))
        self.assertEqual(sorted(read.result() for read in reads), list(range(_read_api.MAX_PARALLEL_REQUESTS)))

    def _request_from_pool_and_other_threads(self) -> int:
        """Send one request from every pool thread and from 4 others at once, and return the peak overlap."""

        def request(*args: Any, **kwargs: Any) -> Any:
            nonlocal in_flight, peak
            with lock:
                in_flight += 1
                peak = max(peak, in_flight)
            threading.Event().wait(0.05)  # time.sleep is patched
            try:
                return self.api.request(*args, **kwargs)
            finally:
                with lock:
                    in_flight -= 1

        def read(_: int) -> None:
            start.wait()
            with contextlib.suppress(MorphoRateLimitError):
                _read_api.get_payload("/x", "x")

        in_flight = peak = 0
        lock = threading.Lock()
        start = threading.Barrier(_read_api.MAX_PARALLEL_REQUESTS + 4, timeout=5)
        others = [threading.Thread(target=read, args=(0,)) for _ in range(4)]
        with patch("protocols.morpho._read_api.request_with_retry", side_effect=request):
            for thread in others:
                thread.start()
            for done in _parallel.read_parallel(read, range(_read_api.MAX_PARALLEL_REQUESTS)):
                done.result()
            for thread in others:
                thread.join(5)
        return peak

    def test_the_request_cap_covers_threads_outside_the_pool(self) -> None:
        """Chain loaders and the main thread also send requests while the pool is busy."""
        self.api.routes["/x"] = {"data": {}}
        self.assertEqual(self._request_from_pool_and_other_threads(), _read_api.MAX_PARALLEL_REQUESTS)
        self.assertEqual(len(self.api.requests), _read_api.MAX_PARALLEL_REQUESTS + 4)

    def test_requests_waiting_for_a_slot_are_not_sent_after_a_429(self) -> None:
        self.api.routes["/x"] = http_error(429)
        self._request_from_pool_and_other_threads()
        self.assertLessEqual(len(self.api.requests), _read_api.MAX_PARALLEL_REQUESTS)

    def test_chains_are_returned_in_order_with_their_failures(self) -> None:
        def load(chain: Chain, log: FailureLog) -> str:
            if chain == Chain.MAINNET:
                base_done.wait(5)  # finishes last, but comes first
            log.record(chain.name, "unread vault")
            if chain == Chain.KATANA:
                raise ValueError("broken chain")
            if chain == Chain.BASE:
                base_done.set()
            return chain.name.lower()

        base_done = threading.Event()
        failures = FailureLog()
        chains = [Chain.MAINNET, Chain.KATANA, Chain.BASE]
        loaded = [data for _, data in _parallel.load_chains(load, chains, failures)]
        self.assertEqual(loaded, ["mainnet", "base"])
        self.assertEqual(
            failures.failures,
            [
                "MAINNET: unread vault",
                "KATANA: ValueError: broken chain",
                "KATANA: unread vault",
                "BASE: unread vault",
            ],
        )

    def test_a_slow_chain_does_not_hold_back_the_ones_before_it(self) -> None:
        def load(chain: Chain, _log: FailureLog) -> bool:
            # Times out, returning False, if Katana had to finish before Mainnet was returned.
            return chain == Chain.MAINNET or mainnet_checked.wait(5)

        mainnet_checked = threading.Event()
        chains = _parallel.load_chains(load, [Chain.MAINNET, Chain.KATANA], FailureLog())
        self.assertEqual(next(chains), (Chain.MAINNET, True))
        mainnet_checked.set()
        self.assertEqual(next(chains), (Chain.KATANA, True))


class TestMarketData(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())

    def test_price_is_read_once_per_run(self) -> None:
        self.api.add_token(1, USDC, "USDC", 6, 0.5)
        for _ in range(2):
            self.assertEqual(_market_data.fetch_priced_token(Chain.MAINNET, USDC).usd(3_000_000), 1.5)
        self.assertEqual(len(self.api.requests), 2)

    def test_threads_asking_for_the_same_resource_share_one_request(self) -> None:
        requested, answer = threading.Event(), threading.Event()

        def read(key: str) -> str:
            reads.append(key)
            requested.set()
            answer.wait(5)
            return key.upper()

        reads: list[str] = []
        cached = _market_data.cached_read(read)
        results: list[str] = []
        threads = [threading.Thread(target=lambda: results.append(cached("a"))) for _ in range(4)]
        for thread in threads:
            thread.start()
        requested.wait(5)
        answer.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual((reads, results), (["a"], ["A"] * 4))

    def test_a_failed_read_is_not_cached(self) -> None:
        self.api.add_token(1, USDC, "USDC", 6)
        price = self.api.routes.pop(f"/v0/tokens/1:{USDC}/price")
        with self.assertRaises(MorphoNotFoundError):
            _market_data.fetch_priced_token(Chain.MAINNET, USDC)
        self.api.routes[f"/v0/tokens/1:{USDC}/price"] = price
        self.assertEqual(_market_data.fetch_priced_token(Chain.MAINNET, USDC).price_usd, 1.0)

    def test_unusable_prices_raise_instead_of_valuing_a_vault_at_zero(self) -> None:
        stale = NOW - _market_data.MAX_PRICE_AGE_SECONDS - 1
        for price, timestamp in ((None, None), (0, str(NOW)), (1.0, None), (1.0, str(stale))):
            with self.subTest(price=price, timestamp=timestamp):
                self.api.routes[f"/v0/tokens/1:{USDC}/price"] = {"data": {"price": price, "timestamp": timestamp}}
                with self.assertRaisesRegex(MorphoApiError, "price of"):
                    _market_data.fetch_priced_token(Chain.MAINNET, USDC)

    def test_zero_address_collateral_is_an_idle_market(self) -> None:
        idle = "0x" + "cd" * 32
        self.api.add_market(1, MARKET)
        self.api.add_market(1, idle, collateral=ZERO_ADDRESS)
        markets = _market_data.fetch_markets(Chain.MAINNET, [MARKET, idle])
        self.assertFalse(markets[MARKET].is_idle)
        self.assertTrue(markets[idle].is_idle)

    def test_market_missing_from_the_bulk_response_raises_on_use(self) -> None:
        self.api.add_market(1, MARKET)
        markets = _market_data.fetch_markets(Chain.MAINNET, [MARKET, "0x" + "ef" * 32])
        with self.assertRaisesRegex(MorphoApiError, "no configuration for market 0xefef"):
            markets["0x" + "ef" * 32]

    def test_market_metadata_names_the_market(self) -> None:
        self.api.add_market(1, MARKET)
        self.api.add_token(1, USDC, "USDC", 6)
        self.api.add_token(1, WETH, "WETH", 18)
        self.assertEqual(
            _market_data.fetch_market_metadata(MARKET.upper().replace("0X", "0x"), Chain.MAINNET),
            {"name": "WETH/USDC", "loan_symbol": "USDC", "loan_decimals": 6, "lltv": 86 * 10**16},
        )
        self.assertEqual(_market_data.take_metadata_failures(), [])

    def test_failed_metadata_read_is_reported_once_at_the_end(self) -> None:
        self.api.routes[f"/v0/blue/markets/1:{MARKET}"] = http_error(400)
        self.assertIsNone(_market_data.fetch_market_metadata(MARKET, Chain.MAINNET))
        self.assertIsNone(_market_data.fetch_market_metadata(MARKET, Chain.MAINNET))
        (failure,) = _market_data.take_metadata_failures()
        self.assertIn(MARKET, failure)
        self.assertEqual(_market_data.take_metadata_failures(), [])

    def test_unknown_token_is_not_a_failure(self) -> None:
        self.assertIsNone(_market_data.fetch_asset_metadata(VAULT, Chain.MAINNET))
        self.assertEqual(_market_data.take_metadata_failures(), [])
        self.api.routes[f"/v0/tokens/1:{USDC}"] = http_error(400)
        self.assertIsNone(_market_data.fetch_asset_metadata(USDC.lower(), Chain.MAINNET))
        self.assertEqual(len(_market_data.take_metadata_failures()), 1)


def v2_allocation(kind: str = "morpho_market_v1_v2", **overrides: object) -> dict[str, object]:
    """Build one adapter row with an adapter-level cap and one market cap."""
    market_cap = {
        "cap_type": "market_v1",
        "market_id": MARKET.upper().replace("0X", "0x"),
        "expected_supply_assets": "7",
        "allocated_assets": "5",
    } | overrides
    adapter_cap = {"cap_type": "adapter", "real_assets": overrides.get("real_assets", "7"), "allocated_assets": "5"}
    return {"adapter_address": VAULT, "adapter_kind": kind, "caps": [market_cap, adapter_cap]}


class TestVaultData(unittest.TestCase):
    V1_PATH = f"/v0/vaults-v1/1:{VAULT}/allocations"
    V2_PATH = f"/v0/vaults-v2/1:{VAULT}/allocations"

    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())

    def _v2_adapters(self, row: dict[str, object]):  # noqa: ANN202
        self.api.routes[self.V2_PATH] = {"data": {"allocations": [row]}}
        return fetch_v2_adapters(Chain.MAINNET, VAULT)

    def test_v1_allocations_flag_pending_changes(self) -> None:
        def row(market: str, cap: object, removal: object, index: int | None) -> dict[str, object]:
            return {
                "market_id": market,
                "supply_assets": "1",
                "supply_cap": "2",
                "withdraw_queue_index": index,
                "pending": {"supply_cap": cap, "removal": removal},
            }

        rows = [row("0xA", None, None, 0), row("0xB", {"value": "1"}, None, None), row("0xC", None, {"at": 1}, 1)]
        self.api.routes[self.V1_PATH] = {"data": {"allocations": rows}}
        allocations = fetch_v1_allocations(Chain.MAINNET, VAULT)
        self.assertEqual([a.has_pending_change for a in allocations], [False, True, True])
        self.assertEqual([a.in_withdraw_queue for a in allocations], [True, False, True])

    def test_v2_adapter_is_valued_with_accrued_interest(self) -> None:
        (adapter,) = self._v2_adapters(v2_allocation())
        self.assertEqual(adapter.kind, AdapterKind.MARKET_V1_V2)
        self.assertEqual(adapter.real_assets, 7)
        self.assertEqual([(p.market_id, p.supply_assets) for p in adapter.positions], [(MARKET, 7)])

    def test_zero_expected_supply_falls_back_to_the_allocated_amount(self) -> None:
        (adapter,) = self._v2_adapters(v2_allocation(expected_supply_assets="0"))
        self.assertEqual(adapter.positions[0].supply_assets, 5)

    def test_unknown_values_are_not_zero(self) -> None:
        (adapter,) = self._v2_adapters(v2_allocation(expected_supply_assets=None, real_assets=None))
        self.assertIsNone(adapter.positions[0].supply_assets)
        self.assertIsNone(adapter.real_assets)

    def test_unknown_adapter_kind_raises(self) -> None:
        for kind in ("unknown", "MorphoMarketV1"):
            (adapter,) = self._v2_adapters(v2_allocation(kind))
            with self.assertRaisesRegex(MorphoApiError, "unsupported kind"):
                _ = adapter.kind

    def test_absent_adapter_list_raises_but_an_empty_one_does_not(self) -> None:
        self.api.routes[self.V2_PATH] = {"data": {"allocations": []}}
        self.assertEqual(fetch_v2_adapters(Chain.MAINNET, VAULT), ())
        for data in ({}, {"allocations": None}):
            self.api.routes[self.V2_PATH] = {"data": data}
            with self.assertRaises(MorphoApiError):
                fetch_v2_adapters(Chain.MAINNET, VAULT)


if __name__ == "__main__":
    unittest.main()
