"""Tests for bad debt and collateral at risk calculated from borrow positions."""

import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from protocols.morpho import _positions
from protocols.morpho._market_data import Market, fetch_markets
from protocols.morpho._read_api import MorphoApiError
from protocols.morpho._shared import FailureLog
from tests.morpho_api_fakes import ZERO_ADDRESS, FakeMorphoApi, http_error
from utils.chains import Chain

MARKET = "0x" + "ab" * 32
PAR = 10**36  # one raw unit of collateral is worth one raw unit of loan token


class TestBadDebt(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())

    def _market(self, borrow: int, pages: list[list[tuple[int, int]]], **kwargs: Any) -> Market:
        self.api.add_market(1, MARKET, supply=borrow, borrow=borrow, positions=pages, **kwargs)
        return fetch_markets(Chain.MAINNET, [MARKET])[MARKET]

    def _position_reads(self) -> int:
        return sum(path.endswith("/borrow-positions") for path in self.api.requests)

    def test_only_uncovered_debt_counts_and_surplus_collateral_does_not_offset_it(self) -> None:
        market = self._market(1_000, [[(600, 100), (400, 5_000)]])
        self.assertEqual(_positions.fetch_bad_debt(market, PAR), _positions.BadDebt(500, 1_000))

    def test_material_bad_debt_at_a_real_oracle_scale(self) -> None:
        """Katana yUSD/vbUSDC on 2026-12-22: worthless collateral leaves the whole debt uncovered."""
        price = 998454 * 10**18  # 18-decimal collateral, 6-decimal loan token
        market = self._market(17_701_724_377, [[(17_701_724_377, 8_069_475_409_000_000)]])
        self.assertEqual(_positions.fetch_bad_debt(market, price).assets, 17_701_716_320)

    def test_paging_stops_once_unread_debt_cannot_reach_the_threshold(self) -> None:
        market = self._market(100_000, [[(99_600, 200_000)], [(400, 0)]])
        self.assertEqual(_positions.fetch_bad_debt(market, PAR).assets, 0)
        self.assertEqual(self._position_reads(), 1)

    def test_bad_debt_already_found_counts_towards_the_stop(self) -> None:
        # 0.3% found + 0.4% unread could still exceed 0.5%, so the second page is needed.
        market = self._market(100_000, [[(99_600, 99_300)], [(400, 0)]])
        self.assertEqual(_positions.fetch_bad_debt(market, PAR).assets, 700)
        self.assertEqual(self._position_reads(), 2)

    def test_every_page_is_read_when_the_threshold_is_crossed(self) -> None:
        market = self._market(100_000, [[(99_900, 0)], [(60, 0)], [(40, 0)]])
        self.assertEqual(_positions.fetch_bad_debt(market, PAR).assets, 100_000)
        self.assertEqual(self._position_reads(), 3)

    def test_failed_page_keeps_bad_debt_that_already_crossed_the_threshold(self) -> None:
        market = self._market(100_000, [[(60_000, 0)], [(40_000, 0)]])
        self.api.pages[f"/v0/blue/markets/1:{MARKET}/borrow-positions"][1] = http_error(503)
        self.assertEqual(_positions.fetch_bad_debt(market, PAR), _positions.BadDebt(60_000, 100_000, is_complete=False))

    def test_failed_page_raises_while_the_threshold_is_undecided(self) -> None:
        market = self._market(100_000, [[(60_000, 90_000)], [(40_000, 0)]])
        self.api.pages[f"/v0/blue/markets/1:{MARKET}/borrow-positions"][1] = http_error(503)
        with self.assertRaisesRegex(MorphoApiError, "Failed to fetch borrow positions"):
            _positions.fetch_bad_debt(market, PAR)

    def test_positions_that_do_not_cover_the_debt_raise(self) -> None:
        for pages in ([[]], [[(500, 5_000)]]):
            with self.subTest(pages=pages):
                self.setUp()
                _positions.fetch_market_state.cache_clear()
                market = self._market(1_000, pages)
                with self.assertRaisesRegex(MorphoApiError, "cover only"):
                    _positions.fetch_bad_debt(market, PAR)

    def test_market_without_borrows_reads_no_positions(self) -> None:
        self.assertEqual(_positions.fetch_bad_debt(self._market(0, [[]]), PAR), _positions.BadDebt(0, 0))
        self.assertEqual(self._position_reads(), 0)

    def test_failed_markets_are_recorded_and_the_rest_are_still_calculated(self) -> None:
        good, bad_positions, bad_oracle, idle = ("0x" + byte * 32 for byte in ("01", "02", "03", "04"))
        for market_id in (good, bad_positions, bad_oracle):
            self.api.add_market(1, market_id, borrow=100, positions=[[(100, 0)]])
        self.api.add_market(1, idle, collateral=ZERO_ADDRESS)
        path = f"/v0/blue/markets/1:{bad_positions}/borrow-positions"
        del self.api.pages[path]
        self.api.routes[path] = http_error(503)
        for row in self.api.pages["/v0/blue/markets"][0]:
            row["oracle_address"] = "0xbad" if row["market_id"] == bad_oracle else "0xgood"
        markets = fetch_markets(Chain.MAINNET, [good, bad_positions, bad_oracle, idle])
        failures = FailureLog()

        prices = {"0xgood": PAR, "0xbad": ValueError("execution reverted")}
        with patch("protocols.morpho._positions.read_oracle_prices", return_value=prices):
            result = _positions.load_bad_debt(Chain.MAINNET, markets.values(), failures)

        self.assertEqual(result, {good: _positions.BadDebt(100, 100)})
        self.assertEqual(len(failures.failures), 2)
        self.assertIn(bad_positions, failures.failures[0])
        self.assertIn("price() failed: ValueError: execution reverted", failures.failures[1])

    def test_unavailable_rpc_is_one_failure_for_the_chain(self) -> None:
        market = self._market(100, [[(100, 0)]])
        failures = FailureLog()
        with patch("protocols.morpho._positions.ChainManager.get_client", side_effect=ValueError("no providers")):
            self.assertEqual(_positions.load_bad_debt(Chain.MAINNET, [market], failures), {})
        self.assertEqual(failures.failures, ["oracle prices on MAINNET: ValueError: no providers"])


class TestOraclePrices(unittest.TestCase):
    def test_reverting_oracle_does_not_hide_the_others(self) -> None:
        def contract(address: str, _abi: object) -> MagicMock:
            oracle = MagicMock()
            call = oracle.functions.price.return_value.call
            call.side_effect = ValueError("execution reverted") if address == "0xb" else [int(address, 16)]
            return oracle

        client = MagicMock()
        client.get_contract.side_effect = contract
        client.execute_batch.side_effect = ValueError("execution reverted")
        with patch("protocols.morpho._positions.ChainManager.get_client", return_value=client):
            prices = _positions.read_oracle_prices(Chain.MAINNET, ["0xc", "0xb", "0xa", "0xa"])

        self.assertEqual((prices["0xa"], prices["0xc"]), (10, 12))
        self.assertIsInstance(prices["0xb"], ValueError)


class TestCollateralAtRisk(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())

    def _collateral(self, pages: list[list[tuple[int, int]]], borrow: int, shock: float) -> Any:
        self.api.add_market(1, MARKET, borrow=borrow, positions=pages, lltv=80 * 10**16)
        market = fetch_markets(Chain.MAINNET, [MARKET])[MARKET]
        return _positions.fetch_collateral_at_risk(market, PAR, shock)

    def test_counts_positions_the_shock_makes_liquidatable_across_pages(self) -> None:
        # At LLTV 80% and a 10% shock, 1,000 collateral supports at most 720 of debt.
        result = self._collateral([[(790, 1_000), (721, 1_000)], [(720, 1_000), (100, 1_000)]], 2_331, 0.10)
        self.assertEqual(result, _positions.CollateralAtRisk(total=4_000, at_risk=2_000))

    def test_missing_positions_raise(self) -> None:
        with self.assertRaisesRegex(MorphoApiError, "cover only 50.00%"):
            self._collateral([[(500, 1_000)]], 1_000, 0.02)


if __name__ == "__main__":
    unittest.main()
