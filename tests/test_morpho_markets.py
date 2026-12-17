"""Behavior tests for Morpho v1/v2 market and liquidity monitoring."""

import os
import unittest
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock, patch

from protocols.morpho._shared import (
    PROTOCOL,
    Asset,
    BadDebt,
    MarketMetrics,
    MarketState,
    MorphoMonitoringError,
    MorphoV2MonitoringError,
    get_vault_url,
)
from protocols.morpho.config import (
    MORPHO_BLUE_BY_CHAIN,
    YV_COLLATERAL_MARKETS_BY_ASSET,
    VaultConfig,
    get_collateral_vaults_by_asset,
)
from protocols.morpho.markets import (
    YV_COLLATERAL_AT_RISK_POINTS,
    YV_COLLATERAL_STABLE_PRICE_SHOCK,
    LiquidityGroup,
    calculate_combined_metrics,
    check_yv_collateral_market_liquidity,
    collect_yv_collateral_markets,
    fetch_configured_vaults,
    get_markets_collateral_at_risk_usd,
    get_yv_collateral_liquidity_by_asset,
    load_redeemable_collateral_usd,
    load_v1_withdraw_queues,
)
from protocols.morpho.markets_v2 import (
    LiquidityMarket,
    V2Vault,
    _parse_liquidity_market,
    _parse_market_allocations,
    analyze_v2_vault,
    check_low_liquidity,
    discover_v2_vaults_by_chain,
    main,
    score_market_allocations,
)
from protocols.morpho.risk import MARKETS_RISK_2, get_market_risk_level
from utils.chains import Chain
from utils.telegram import CURATION_CHANNEL, TelegramError


def _sample_metrics(market_id: str, asset_address: str = "0x" + "22" * 20) -> MarketMetrics:
    return MarketMetrics(
        market_id=market_id,
        loan_asset=Asset(address=asset_address, symbol="USDC"),
        collateral_asset=Asset(address="0x" + "44" * 20, symbol="WETH"),
        state=MarketState(
            utilization=0.5,
            borrow_assets=100,
            supply_assets=100,
            borrow_assets_usd=100,
            supply_assets_usd=100,
        ),
        bad_debt=BadDebt(underlying=0, usd=0),
    )


class TestMorphoV2Configuration(unittest.TestCase):
    def test_collateral_markets_have_configured_liquidity_vaults(self) -> None:
        """Every watched collateral asset needs a vault to supply its liquidity group."""
        for chain, markets_by_asset in YV_COLLATERAL_MARKETS_BY_ASSET.items():
            v1_assets = get_collateral_vaults_by_asset(chain, version=1)
            v2_assets = get_collateral_vaults_by_asset(chain, version=2)
            configured_assets = v1_assets.keys() | v2_assets.keys()
            for asset_address in markets_by_asset:
                with self.subTest(chain=chain.name, asset=asset_address):
                    self.assertIn(asset_address.lower(), configured_assets)

    def test_discovery_fails_if_api_omits_configured_vaults(self) -> None:
        response = MagicMock()
        response.json.return_value = {"data": {"vaultV2s": {"items": []}}}

        with (
            patch("protocols.morpho._shared.request_with_retry", return_value=response),
            self.assertRaisesRegex(MorphoV2MonitoringError, "omitted configured Vault V2"),
        ):
            discover_v2_vaults_by_chain()

    def test_discovery_skips_vaults_without_market_monitoring(self) -> None:
        wrapper = VaultConfig("Wrapper", "0x" + "55" * 20, 2, monitor_markets=False)
        response = MagicMock()
        response.json.return_value = {"data": {"vaultV2s": {"items": []}}}

        with (
            patch("protocols.morpho.markets_v2.VAULTS_V2_BY_CHAIN", {Chain.HYPEREVM: (wrapper,)}),
            patch("protocols.morpho._shared.request_with_retry", return_value=response) as request,
        ):
            self.assertEqual(discover_v2_vaults_by_chain(), {})
        request.assert_not_called()

    def test_discovery_rejects_non_market_adapters(self) -> None:
        item = {
            "adapters": {
                "items": [
                    {
                        "address": "0x" + "33" * 20,
                        "type": "MetaMorpho",
                        "assetsUsd": 100_000,
                    }
                ]
            }
        }

        with self.assertRaisesRegex(MorphoV2MonitoringError, "unsupported adapter type"):
            _parse_market_allocations(item, "Example", Chain.MAINNET)

    def test_parse_market_allocations_aggregates_morpho_market_v1_positions(self) -> None:
        market_a = "0x" + "aa" * 32
        market_b = "0x" + "bb" * 32
        item = {
            "adapters": {
                "items": [
                    {
                        "address": "0x" + "33" * 20,
                        "type": "MorphoMarketV1",
                        "positions": {
                            "items": [
                                {
                                    "market": {"marketId": market_a},
                                    "state": {"supplyAssetsUsd": 10_000},
                                },
                                {
                                    "market": {"marketId": market_a},
                                    "state": {"supplyAssetsUsd": 5_000},
                                },
                                {
                                    "market": {"marketId": market_b},
                                    "state": {"supplyAssetsUsd": 0},
                                },
                            ]
                        },
                    }
                ]
            }
        }

        self.assertEqual(
            _parse_market_allocations(item, "Example", Chain.MAINNET),
            {market_a: 15_000.0},
        )

    def test_market_scoring_consolidates_all_v2_risk_alerts(self) -> None:
        market_id = "0x" + "ab" * 32
        vault = V2Vault(
            name="Example",
            address="0x" + "11" * 20,
            chain=Chain.MAINNET,
            asset_address="0x" + "22" * 20,
            asset_symbol="USDC",
            risk_level=1,
            total_assets_usd=100,
            market_allocations_usd={market_id: 80},
        )
        metrics = {
            market_id: MarketMetrics(
                market_id=market_id,
                loan_asset=Asset(address=vault.asset_address, symbol="USDC"),
                collateral_asset=Asset(address="0x" + "44" * 20, symbol="WETH"),
                state=MarketState(
                    utilization=0.5,
                    borrow_assets=100,
                    supply_assets=100,
                    borrow_assets_usd=100,
                    supply_assets_usd=100,
                ),
                bad_debt=BadDebt(underlying=1, usd=1),
            )
        }

        with patch("protocols.morpho.markets_v2.send_alert") as send:
            score_market_allocations(vault, metrics)

        messages = [call.args[0].message for call in send.call_args_list]
        self.assertEqual(len(messages), 3)
        self.assertTrue(any("V2 high allocation" in message for message in messages))
        self.assertTrue(any("V2 bad debt" in message for message in messages))
        self.assertTrue(any("V2 high risk" in message for message in messages))

    def test_undelivered_v2_alert_does_not_skip_remaining_checks(self) -> None:
        market_id = "0x" + "ab" * 32
        vault = V2Vault(
            name="Example",
            address="0x" + "11" * 20,
            chain=Chain.BASE,
            asset_address="0x" + "22" * 20,
            asset_symbol="USDC",
            risk_level=1,
            total_assets_usd=100_000,
            market_allocations_usd={market_id: 80_000},
        )
        metrics = {market_id: replace(_sample_metrics(market_id, vault.asset_address), bad_debt=BadDebt(1, 1))}
        reset = TelegramError("Failed to send telegram message after 3 attempts: Connection reset by peer")

        with (
            patch("protocols.morpho.markets_v2.send_alert", side_effect=[reset, True, True, True]) as send,
            self.assertRaisesRegex(MorphoV2MonitoringError, "V2 high allocation.*Connection reset by peer"),
        ):
            analyze_v2_vault(vault, metrics)

        messages = [call.args[0].message for call in send.call_args_list]
        self.assertEqual(len(messages), 4)
        self.assertIn("V2 high allocation", messages[0])
        self.assertIn("V2 bad debt", messages[1])
        self.assertIn("V2 high risk", messages[2])
        self.assertIn("Low liquidity", messages[3])

    def test_main_batches_metrics_per_chain_and_continues_after_failure(self) -> None:
        market_a = "0x" + "aa" * 32
        market_b = "0x" + "bb" * 32
        market_c = "0x" + "cc" * 32
        vault_mainnet_a = V2Vault(
            name="Mainnet A",
            address="0x" + "11" * 20,
            chain=Chain.MAINNET,
            asset_address="0x" + "22" * 20,
            asset_symbol="USDC",
            risk_level=1,
            total_assets_usd=100_000,
            market_allocations_usd={market_a: 40_000, market_b: 60_000},
        )
        vault_mainnet_b = V2Vault(
            name="Mainnet B",
            address="0x" + "33" * 20,
            chain=Chain.MAINNET,
            asset_address="0x" + "22" * 20,
            asset_symbol="USDC",
            risk_level=1,
            total_assets_usd=50_000,
            market_allocations_usd={market_b: 50_000},
        )
        vault_base = V2Vault(
            name="Base Vault",
            address="0x" + "55" * 20,
            chain=Chain.BASE,
            asset_address="0x" + "66" * 20,
            asset_symbol="USDC",
            risk_level=1,
            total_assets_usd=100_000,
            market_allocations_usd={market_c: 100_000},
        )
        base_metrics = {market_c: _sample_metrics(market_c, vault_base.asset_address)}

        def fetch_side_effect(market_ids: list[str], chain: Chain) -> dict[str, MarketMetrics]:
            if chain == Chain.MAINNET:
                self.assertEqual(market_ids, sorted({market_a, market_b}))
                raise MorphoV2MonitoringError("mainnet metrics unavailable")
            self.assertEqual(chain, Chain.BASE)
            self.assertEqual(market_ids, [market_c])
            return base_metrics

        with (
            patch(
                "protocols.morpho.markets_v2.discover_v2_vaults_by_chain",
                return_value={
                    Chain.MAINNET: [vault_mainnet_a, vault_mainnet_b],
                    Chain.BASE: [vault_base],
                },
            ),
            patch("protocols.morpho.markets_v2.fetch_market_metrics", side_effect=fetch_side_effect) as fetch,
            patch("protocols.morpho.markets_v2.analyze_v2_vault") as analyze,
            self.assertRaisesRegex(MorphoV2MonitoringError, "markets on MAINNET"),
        ):
            main()

        self.assertEqual(fetch.call_count, 2)
        analyze.assert_called_once_with(vault_base, base_metrics)


class TestMorphoCollateralLiquidity(unittest.TestCase):
    def test_collateral_curve_can_resolve_stable_price_shock(self) -> None:
        self.assertGreaterEqual(YV_COLLATERAL_AT_RISK_POINTS, round(1 / YV_COLLATERAL_STABLE_PRICE_SHOCK))

    def test_collateral_risk_api_failure_is_not_silently_skipped(self) -> None:
        response = MagicMock()
        response.json.return_value = {"errors": [{"message": "unavailable"}]}

        with (
            patch("protocols.morpho._shared.request_with_retry", return_value=response),
            self.assertRaisesRegex(MorphoMonitoringError, "errors fetching collateral at risk"),
        ):
            get_markets_collateral_at_risk_usd({"0x" + "ab" * 32: 0.02}, Chain.KATANA)

    def test_configured_data_fetch_fails_if_v1_vaults_are_omitted(self) -> None:
        response = MagicMock()
        response.json.return_value = {
            "data": {
                "vaults": {"items": []},
                "vaultV2s": {"items": []},
                "markets": {"items": []},
            }
        }

        with (
            patch("protocols.morpho._shared.request_with_retry", return_value=response),
            self.assertRaisesRegex(MorphoMonitoringError, "omitted configured Vault V1"),
        ):
            fetch_configured_vaults()

    def test_collateral_markets_do_not_depend_on_v1_vault_allocations(self) -> None:
        market_id = "0x6691cdcadd5d23ac68d2c1cf54dc97ab8242d2a888230de411094480252c2ed3"
        asset_address = "0x203a662b0bd271a6ed5a60edfbd04bfce608fd36"
        market = {
            "marketId": market_id,
            "collateralAsset": {"chain": {"id": Chain.KATANA.chain_id}},
            "state": {"borrowAssetsUsd": 100_000},
        }
        liquidity_group = LiquidityGroup("USDC", asset_address, 0.0, 0.0, [])

        result = collect_yv_collateral_markets(
            Chain.KATANA,
            [market],
            {asset_address: liquidity_group},
        )

        self.assertEqual(result, {market_id: (market, liquidity_group)})

    YV_VAULT = "0x" + "99" * 20

    def _run_unwind_check(
        self,
        redeemable: Mapping[str, float],
        *,
        at_risk_usd: float = 516_853.61,
        collateral_usd: float = 2_000_000,
    ) -> MagicMock:
        """Run the YV unwind check with $425,077.48 withdrawable from the Morpho vaults."""
        market_id = "0x6691cdcadd5d23ac68d2c1cf54dc97ab8242d2a888230de411094480252c2ed3"
        asset_address = "0x203a662b0bd271a6ed5a60edfbd04bfce608fd36"
        market = {
            "marketId": market_id,
            "collateralAsset": {
                "address": self.YV_VAULT,
                "symbol": "yvvbUSDT",
                "chain": {"id": Chain.KATANA.chain_id},
            },
            "loanAsset": {"symbol": "vbUSDC"},
            "lltv": str(int(0.86 * 1e18)),
            "state": {"borrowAssetsUsd": 1_000_000, "collateralAssetsUsd": collateral_usd},
        }
        liquidity_by_asset = {
            asset_address: LiquidityGroup(
                asset_symbol="vbUSDT",
                asset_address=asset_address,
                combined_total_assets=1_000_000,
                combined_liquidity=425_077.48,
                vault_names=["Gauntlet USDT", "Yearn OG USDT (V2)"],
            )
        }

        with (
            patch(
                "protocols.morpho.markets.get_markets_collateral_at_risk_usd",
                return_value={market_id: at_risk_usd},
            ),
            patch("protocols.morpho.markets.load_redeemable_collateral_usd", return_value=redeemable),
            patch("protocols.morpho.markets.send_alert") as send,
        ):
            check_yv_collateral_market_liquidity(Chain.KATANA, [market], liquidity_by_asset)
        return send

    def _run_underfunded_unwind_check(self) -> Any:
        """Return the alert for a market whose redeemable collateral cannot cover it."""
        send = self._run_unwind_check({self.YV_VAULT: 300_000})
        send.assert_called_once()
        return send.call_args.args[0]

    def test_redeemable_collateral_overrides_low_morpho_vault_liquidity(self) -> None:
        self._run_unwind_check({self.YV_VAULT: 700_000}).assert_not_called()

    def test_low_redeemable_collateral_alerts_despite_morpho_vault_liquidity(self) -> None:
        send = self._run_unwind_check({self.YV_VAULT: 100_000}, at_risk_usd=200_000)

        send.assert_called_once()
        self.assertIn("$100,000.00 (redeemable from yvvbUSDT)", send.call_args.args[0].message)

    def test_unwind_check_falls_back_to_morpho_vault_liquidity(self) -> None:
        self._run_unwind_check({}, at_risk_usd=200_000).assert_not_called()

        send = self._run_unwind_check({})
        send.assert_called_once()
        self.assertIn("$425,077.48 (Morpho vaults only, yvvbUSDT read failed)", send.call_args.args[0].message)

    def test_unwind_requirement_is_capped_at_market_collateral(self) -> None:
        # $90k at risk needs $112.5k with the buffer, but Morpho only holds $100k.
        # A fully redeemable balance can read one share low.
        fully_redeemable = {self.YV_VAULT: 100_000 * (1 - 1e-9)}
        self._run_unwind_check(fully_redeemable, at_risk_usd=90_000, collateral_usd=100_000).assert_not_called()

        partly_redeemable = {self.YV_VAULT: 99_000}
        self._run_unwind_check(partly_redeemable, at_risk_usd=90_000, collateral_usd=100_000).assert_called_once()

    def _redeemable_market(self) -> dict[str, Any]:
        return {
            "collateralAsset": {"address": self.YV_VAULT},
            "state": {"collateralAssets": str(200 * 10**18), "collateralAssetsUsd": 300_000},
        }

    def test_redeemable_shares_are_valued_at_the_market_collateral_price(self) -> None:
        client = MagicMock()
        client.execute_batch.return_value = [80 * 10**18]
        with patch("protocols.morpho.markets.ChainManager.get_client", return_value=client):
            redeemable = load_redeemable_collateral_usd(Chain.KATANA, [self._redeemable_market()])

        self.assertEqual(redeemable.keys(), {self.YV_VAULT})
        self.assertAlmostEqual(redeemable[self.YV_VAULT], 120_000)
        max_redeem = client.get_contract.return_value.functions.maxRedeem
        self.assertEqual(max_redeem.call_args.args[0], MORPHO_BLUE_BY_CHAIN[Chain.KATANA])

    def test_redeemable_read_failure_returns_empty_for_fallback(self) -> None:
        client = MagicMock()
        client.execute_batch.side_effect = ValueError("rpc unavailable")
        with patch("protocols.morpho.markets.ChainManager.get_client", return_value=client):
            self.assertEqual(load_redeemable_collateral_usd(Chain.KATANA, [self._redeemable_market()]), {})

    def test_redeemable_read_requires_a_configured_morpho_address(self) -> None:
        with self.assertRaisesRegex(MorphoMonitoringError, "No Morpho Blue address"):
            load_redeemable_collateral_usd(Chain.BASE, [self._redeemable_market()])

    def test_unwind_alert_goes_to_curation_chat(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID_CURATION": "curation_chat_id"}):
            alert = self._run_underfunded_unwind_check()

        self.assertEqual(alert.channel, CURATION_CHANNEL)
        # protocol stays morpho so the emergency-withdrawal dispatch hook still fires.
        self.assertEqual(alert.protocol, PROTOCOL)
        self.assertIn("Insufficient vbUSDT unwind liquidity", alert.message)
        self.assertIn(
            "- [yvvbUSDT/vbUSDC](https://app.morpho.org/katana/market/"
            "0x6691cdcadd5d23ac68d2c1cf54dc97ab8242d2a888230de411094480252c2ed3/): $516,853.61 at risk",
            alert.message,
        )

    def test_unwind_alert_falls_back_to_morpho_chat_when_curation_unset(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID_CURATION": ""}):
            alert = self._run_underfunded_unwind_check()

        self.assertEqual(alert.channel, PROTOCOL)

    def test_combines_v1_and_v2_withdrawable_liquidity(self) -> None:
        vaults: list[dict[str, Any]] = [
            {
                "__typename": "Vault",
                "name": "Yearn OG USDC",
                "state": {"totalAssetsUsd": 100_000},
                "liquidity": {"usd": 30_000},
            },
            {
                "__typename": "VaultV2",
                "name": "Yearn OG USDC",
                "totalAssetsUsd": 200_000,
                "liquidityUsd": 80_000,
            },
            {
                "__typename": "VaultV2",
                "name": "Dust",
                "totalAssetsUsd": 9_999,
                "liquidityUsd": 9_999,
            },
        ]

        total_assets, liquidity, names = calculate_combined_metrics(vaults, {})

        self.assertEqual(total_assets, 300_000)
        self.assertEqual(liquidity, 110_000)
        self.assertEqual(names, ["Yearn OG USDC", "Yearn OG USDC (V2)"])

    def test_shared_market_liquidity_is_counted_once_across_v1_and_v2(self) -> None:
        market_id = "0x" + "ab" * 32
        market = {
            "marketId": market_id,
            "collateralAsset": {"symbol": "WETH"},
            "state": {"liquidityAssetsUsd": 100_000},
        }
        vaults: list[dict[str, Any]] = [
            {
                "__typename": "Vault",
                "name": "V1",
                "address": "0x" + "11" * 20,
                "chain": {"id": Chain.MAINNET.chain_id},
                "state": {
                    "totalAssetsUsd": 100_000,
                    "block": {"number": 123},
                    "allocation": [
                        {
                            "supplyAssetsUsd": 80_000,
                            "market": market,
                        }
                    ],
                },
                "liquidity": {"usd": 80_000},
            },
            {
                "__typename": "VaultV2",
                "name": "V2",
                "totalAssetsUsd": 100_000,
                "idleAssetsUsd": 0,
                "liquidityUsd": 80_000,
                "liquidityData": {"market": market},
            },
        ]

        v1_address = vaults[0]["address"]
        _, liquidity, _ = calculate_combined_metrics(vaults, {v1_address: {market_id}})
        self.assertEqual(liquidity, 100_000)

        # An allocation outside the withdrawal queue does not share the V2 market's liquidity.
        _, liquidity, _ = calculate_combined_metrics(vaults, {v1_address: {"0x" + "cd" * 32}})
        self.assertEqual(liquidity, 160_000)

        # Without a queue read, every collateral allocation is treated as shared.
        _, liquidity, _ = calculate_combined_metrics(vaults, {})
        self.assertEqual(liquidity, 100_000)

    def test_withdraw_queues_are_batched_per_chain_and_capped_at_rpc_head(self) -> None:
        market_id = "0x" + "ab" * 32
        vaults = [
            {"address": "0x" + "11" * 20, "state": {"block": {"number": 120}}},
            {"address": "0x" + "22" * 20, "state": {"block": {"number": 130}}},
        ]
        client = MagicMock()
        client.eth.block_number = 125
        with (
            patch("protocols.morpho.markets.ChainManager.get_client", return_value=client),
            patch(
                "protocols.morpho.markets.read_v1_vault_queues",
                return_value=[[bytes.fromhex(market_id[2:])], []],
            ) as queue,
        ):
            queues = load_v1_withdraw_queues(Chain.MAINNET, vaults)

        queue.assert_called_once()
        self.assertEqual([block for _, block in queue.call_args.args[1]], [120, 125])
        self.assertEqual(queues, {"0x" + "11" * 20: {market_id}, "0x" + "22" * 20: set()})

    def test_withdraw_queue_read_failure_falls_back_to_allocations(self) -> None:
        vaults = [{"address": "0x" + "11" * 20, "state": {"block": {"number": 120}}}]
        with (
            patch("protocols.morpho.markets.ChainManager.get_client"),
            patch("protocols.morpho.markets.read_v1_vault_queues", side_effect=ValueError("header not found")),
        ):
            self.assertEqual(load_v1_withdraw_queues(Chain.MAINNET, vaults), {})

    ADAPTER = "0x" + "33" * 20

    @staticmethod
    def _v2_vault(idle_usd: float = 0, market: LiquidityMarket | None = None) -> V2Vault:
        return V2Vault(
            name="Example",
            address="0x" + "11" * 20,
            chain=Chain.MAINNET,
            asset_address="0x" + "22" * 20,
            asset_symbol="USDC",
            risk_level=1,
            total_assets_usd=100_000,
            idle_assets_usd=idle_usd,
            liquidity_adapter=TestMorphoCollateralLiquidity.ADAPTER if market else None,
            liquidity_market=market,
        )

    @staticmethod
    def _market(vault_supply_usd: float, available_usd: float) -> LiquidityMarket:
        return LiquidityMarket(
            label="[WETH/USDC](url)",
            available_usd=available_usd,
            utilization=0.98,
            vault_supply_usd=vault_supply_usd,
        )

    def test_v2_liquidity_is_idle_plus_adapter_supply_capped_by_market_cash(self) -> None:
        # Market cash is the bottleneck.
        self.assertEqual(self._v2_vault(1_000, self._market(90_000, 2_000)).liquidity_usd, 3_000)
        # The vault's own position in the liquidity market is the bottleneck.
        self.assertEqual(self._v2_vault(0, self._market(4_000, 1_000_000)).liquidity_usd, 4_000)
        # No liquidity adapter: only idle assets.
        self.assertEqual(self._v2_vault(700).liquidity_usd, 700)

    def test_v2_low_liquidity_threshold_is_two_percent(self) -> None:
        with patch("protocols.morpho.markets_v2.send_alert") as send:
            check_low_liquidity(self._v2_vault(0, self._market(90_000, 2_000)))
            send.assert_not_called()
            check_low_liquidity(self._v2_vault(0, self._market(90_000, 1_999)))
            send.assert_called_once()

    def test_v2_low_liquidity_alerts_on_adapter_position_despite_ample_market_cash(self) -> None:
        # The adapter can only pull its own 1% position even though the market holds
        # 100x the vault in free cash; market cash alone must not suppress the alert.
        with patch("protocols.morpho.markets_v2.send_alert") as send:
            check_low_liquidity(self._v2_vault(0, self._market(1_000, 1_000_000)))

        send.assert_called_once()
        self.assertIn("$1,000.00 (1.0% of $100,000.00)", send.call_args.args[0].message)

    def test_v2_low_liquidity_alert_names_liquidity_adapter_market(self) -> None:
        vault = self._v2_vault(1_000, self._market(90_000, 900))

        with patch("protocols.morpho.markets_v2.send_alert") as send:
            check_low_liquidity(vault)

        message = send.call_args.args[0].message
        self.assertIn("$1,900.00 (1.9% of $100,000.00)", message)
        self.assertIn("Min threshold: 2.0%", message)
        self.assertIn("Idle: $1,000.00 | via liquidity adapter: $900.00", message)
        self.assertIn(f"https://etherscan.io/address/{self.ADAPTER}", message)
        self.assertIn("[WETH/USDC](url): vault supply $90,000.00, market cash $900.00 (98.0% utilized)", message)

    def test_v2_low_liquidity_alert_flags_missing_liquidity_adapter(self) -> None:
        with patch("protocols.morpho.markets_v2.send_alert") as send:
            check_low_liquidity(self._v2_vault(1_000))

        self.assertIn("No liquidity adapter set", send.call_args.args[0].message)

    def test_analyze_v2_vault_runs_low_liquidity_check(self) -> None:
        vault = self._v2_vault(0, self._market(90_000, 1_000))

        with (
            patch("protocols.morpho.markets_v2.score_market_allocations", return_value=[]),
            patch("protocols.morpho.markets_v2.send_alert") as send,
        ):
            analyze_v2_vault(vault, {})

        send.assert_called_once()

    @staticmethod
    def _liquidity_item(adapter_address: str, market_id: str) -> dict[str, Any]:
        return {
            "liquidityAdapter": {"address": adapter_address},
            "liquidityData": {
                "market": {
                    "marketId": market_id,
                    "loanAsset": {"symbol": "USDC"},
                    "collateralAsset": {"symbol": "cbBTC"},
                    "state": {"liquidityAssetsUsd": 1_234.5, "utilization": 0.9},
                }
            },
            "adapters": {
                "items": [
                    {
                        "address": adapter_address,
                        "type": "MorphoMarketV1",
                        "positions": {
                            "items": [
                                {"market": {"marketId": market_id.upper()}, "state": {"supplyAssetsUsd": 50_000}},
                                {"market": {"marketId": "0x" + "ef" * 32}, "state": {"supplyAssetsUsd": 9_999}},
                            ]
                        },
                    }
                ]
            },
        }

    def test_parse_liquidity_market_uses_active_adapter_position(self) -> None:
        market_id = "0x" + "cd" * 32
        item = self._liquidity_item(self.ADAPTER, market_id)

        market = _parse_liquidity_market(item, "Example", Chain.MAINNET)

        assert market is not None
        self.assertTrue(market.label.startswith("[cbBTC/USDC]("))
        self.assertIn(market_id, market.label)
        self.assertEqual(market.available_usd, 1_234.5)
        self.assertEqual(market.vault_supply_usd, 50_000)
        self.assertEqual(market.withdrawable_usd, 1_234.5)

    def test_parse_liquidity_market_without_adapter_returns_none(self) -> None:
        self.assertIsNone(_parse_liquidity_market({"liquidityAdapter": None}, "Example", Chain.MAINNET))

    def test_parse_liquidity_market_fails_on_unresolvable_adapter(self) -> None:
        item = self._liquidity_item(self.ADAPTER, "0x" + "cd" * 32)
        unknown_market = {**item, "liquidityData": None}
        missing_adapter = {**item, "adapters": {"items": []}}

        for broken in (unknown_market, missing_adapter):
            with self.assertRaises(MorphoV2MonitoringError):
                _parse_liquidity_market(broken, "Example", Chain.MAINNET)

    def test_zero_asset_group_is_retained_for_collateral_risk_check(self) -> None:
        vault_address = "0x" + "77" * 20
        asset_address = "0x" + "88" * 20
        v1_vaults = [
            {
                "__typename": "Vault",
                "address": vault_address,
                "name": "Yearn OG WBTC",
                "chain": {"id": Chain.KATANA.chain_id},
                "asset": {"address": asset_address, "symbol": "vbWBTC"},
                "state": {"totalAssetsUsd": 0},
                "liquidity": {"usd": 0},
            }
        ]
        vault_config = VaultConfig("Yearn OG WBTC", vault_address, 1, asset_address)

        with patch.dict("protocols.morpho.config.VAULTS_V1_BY_CHAIN", {Chain.KATANA: (vault_config,)}):
            groups = get_yv_collateral_liquidity_by_asset(Chain.KATANA, v1_vaults, [])
        wbtc_group = groups[asset_address]

        self.assertEqual(wbtc_group.combined_total_assets, 0)
        self.assertEqual(wbtc_group.combined_liquidity, 0)


class TestMorphoRiskLookup(unittest.TestCase):
    def test_market_risk_level_is_case_insensitive_and_defaults_to_5(self) -> None:
        market_id = MARKETS_RISK_2[Chain.HYPEREVM][0]

        self.assertEqual(get_market_risk_level(market_id.upper().replace("0X", "0x"), Chain.HYPEREVM), 2)
        self.assertEqual(get_market_risk_level(market_id, Chain.MAINNET), 5)
        self.assertEqual(get_market_risk_level("0x" + "00" * 32, Chain.HYPEREVM), 5)


class TestMorphoUrls(unittest.TestCase):
    def test_robinhood_uses_morpho_chain_slug(self) -> None:
        vault = "0x8c258F25fc6fBe3f01ccC828E2C3840A46a4a9A2"

        self.assertEqual(get_vault_url(vault, Chain.ROBINHOOD), f"https://app.morpho.org/robinhood-chain/vault/{vault}")


if __name__ == "__main__":
    unittest.main()
