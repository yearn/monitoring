"""Behavior tests for Morpho v1/v2 market and liquidity monitoring."""

import os
import threading
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import MagicMock, patch

from eth_abi import encode as abi_encode
from web3 import Web3

from protocols.morpho import _midnight, markets, markets_v2, risk
from protocols.morpho._market_data import Market, MarketConfigs, PricedToken, Token
from protocols.morpho._positions import BadDebt
from protocols.morpho._read_api import MorphoApiError
from protocols.morpho._shared import (
    PROTOCOL,
    FailureLog,
    MorphoMonitoringError,
    MorphoV2MonitoringError,
    get_vault_url,
)
from protocols.morpho._vault_data import fetch_v2_allocations
from protocols.morpho.config import (
    MORPHO_BLUE_BY_CHAIN,
    YV_COLLATERAL_MARKETS_BY_ASSET,
    VaultConfig,
    get_collateral_vaults_by_asset,
)
from protocols.morpho.markets_v2 import FixedRateExposure, LiquidityMarket, V2Vault, load_v2_vault
from protocols.morpho.risk import MARKETS_RISK_2, get_market_risk_level, get_midnight_risk_level
from tests.morpho_api_fakes import (
    ADAPTER,
    MIDNIGHT_ADAPTER,
    NOW,
    USDC,
    WETH,
    ZERO_ADDRESS,
    FakeMorphoApi,
    http_error,
    midnight_family_cap,
)
from utils.alert import AlertSeverity
from utils.chains import Chain
from utils.telegram import CURATION_CHANNEL, TelegramError

PAR = 10**36
M = 10**6  # one USDC
VAULT_A = "0x" + "11" * 20
VAULT_B = "0x" + "55" * 20
MARKET_A = "0x" + "aa" * 32
MARKET_B = "0x" + "bb" * 32
IDLE = "0x" + "dd" * 32
CBBTC = "0x" + "cb" * 20
MARKET_REF = "0x" + "ee" * 32
ASSET = PricedToken(Token(USDC, "USDC", 6), 1.0)


def _collateral_token_cap() -> dict[str, Any]:
    """A cap of another kind, which the API lists next to the family caps."""
    id_data = abi_encode(["string", "address"], ["collateralToken", USDC])
    return {
        "cap_id": "0x" + Web3.keccak(id_data).hex().removeprefix("0x"),
        "cap_data": "0x" + id_data.hex(),
        "cap_type": "collateral",
        "allocated_assets": "0",
        "absolute_cap": str(10**13),
        "relative_cap_wad": str(10**18),
    }


def _config(name: str = "Example", address: str = VAULT_A, risk_level: int = 1, **kwargs: Any) -> VaultConfig:
    return VaultConfig(name, address, risk_level, **kwargs)


def _messages(send: MagicMock) -> list[str]:
    return [call.args[0].message for call in send.call_args_list]


class MorphoApiTestCase(unittest.TestCase):
    """Serves a fake Read API with USDC and WETH, and oracles that price collateral at par."""

    chain = Chain.MAINNET

    def setUp(self) -> None:
        self.api = FakeMorphoApi()
        self.enterContext(self.api.serve())
        self.api.add_token(self.chain.chain_id, USDC, "USDC", 6)
        self.api.add_token(self.chain.chain_id, WETH, "WETH", 18)
        self.enterContext(
            patch(
                "protocols.morpho._positions.read_oracle_prices",
                side_effect=lambda _chain, oracles: dict.fromkeys(oracles, PAR),
            )
        )

    def _healthy_market(self, market_id: str, borrow: int = 1_000 * M, supply: int = 10**15) -> None:
        self.api.add_market(
            self.chain.chain_id, market_id, supply=supply, borrow=borrow, positions=[[(borrow, 2 * borrow)]]
        )


class TestMorphoV1Markets(MorphoApiTestCase):
    def _run(self, *configs: VaultConfig) -> tuple[list[str], str]:
        """Run the V1 job for mainnet vaults; return the alerts sent and the error raised at its end."""
        error = ""
        with (
            patch.object(markets, "VAULTS_V1_BY_CHAIN", {Chain.MAINNET: configs}),
            patch.object(markets, "YV_COLLATERAL_MARKETS_BY_ASSET", {}),
            patch.object(markets, "send_alert") as send,
        ):
            try:
                markets.main()
            except MorphoMonitoringError as e:
                error = str(e)
        return _messages(send), error

    def test_healthy_vault_is_silent(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={MARKET_A: 10**9})
        self.assertEqual(self._run(_config()), ([], ""))

    def test_allocation_and_risk_alert_for_an_unrated_market(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={MARKET_A: 8 * 10**11})
        messages, error = self._run(_config())
        self.assertEqual(error, "")
        self.assertEqual(len(messages), 2)
        self.assertIn("High allocation in [Example]", messages[0])
        self.assertIn(f"[WETH/USDC](https://app.morpho.org/ethereum/market/{MARKET_A}", messages[0])
        self.assertIn("80.0%", messages[0])
        self.assertIn("High risk level", messages[1])

    def test_alert_with_an_unreadable_market_name_is_sent_and_fails_the_run(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={MARKET_A: 8 * 10**11})
        self.api.routes[f"/v0/tokens/1:{WETH}"] = http_error(503)
        messages, error = self._run(_config())
        self.assertEqual(len(messages), 2)
        self.assertIn(f"[{MARKET_A}](https://app.morpho.org", messages[0])
        self.assertIn(f"metadata of market {MARKET_A} on MAINNET", error)

    def test_market_without_a_cap_is_not_checked(self) -> None:
        self.api.add_market(1, MARKET_A, supply=10**12, borrow=10**12, positions=[[(10**12, 0)]])
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={MARKET_A: 8 * 10**11}, cap=0)
        self.assertEqual(self._run(_config()), ([], ""))

    def test_idle_market_carries_no_risk_and_needs_no_oracle(self) -> None:
        self.api.add_market(1, IDLE, collateral=ZERO_ADDRESS, supply=10**12)
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={IDLE: 10**12})
        self.assertEqual(self._run(_config()), ([], ""))
        self.assertFalse(any("borrow-positions" in path for path in self.api.requests))

    def test_low_liquidity_alert(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**9, allocations={MARKET_A: 10**9})
        (message,), error = self._run(_config())
        self.assertIn("Low liquidity", message)
        self.assertEqual(error, "")

    def test_bad_debt_in_a_shared_market_alerts_once(self) -> None:
        self.api.add_market(1, MARKET_A, supply=1_000 * M, borrow=1_000 * M, positions=[[(1_000 * M, 900 * M)]])
        for address in (VAULT_A, VAULT_B):
            self.api.add_v1_vault(1, address, total=10**12, withdrawable=10**12, allocations={MARKET_A: 10**9})
        messages, error = self._run(_config("A"), _config("B", VAULT_B))
        self.assertEqual(error, "")
        self.assertEqual(len(messages), 1)
        self.assertIn("Bad debt detected in [A]", messages[0])
        self.assertIn("Bad debt: $100.00 (10.00% of borrowed)", messages[0])

    def test_bad_debt_still_alerts_when_reading_the_full_amount_fails(self) -> None:
        self.api.add_market(1, MARKET_A, supply=1_000 * M, borrow=1_000 * M, positions=[[(600 * M, 500 * M)], []])
        self.api.pages[f"/v0/blue/markets/1:{MARKET_A}/borrow-positions"][1] = http_error(503)
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={MARKET_A: 10**9})
        (message,), _ = self._run(_config())
        self.assertIn("Bad debt: at least $100.00 (10.00% of borrowed)", message)

    def test_dust_position_skips_bad_debt_but_not_the_market_checks(self) -> None:
        self.api.add_market(1, MARKET_A, supply=99 * M, borrow=99 * M, positions=[[(99 * M, 0)]])
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**12, allocations={MARKET_A: 99 * M})
        self.assertEqual(self._run(_config()), ([], ""))
        self.assertFalse(any("borrow-positions" in path for path in self.api.requests))
        self.assertIn("/v0/blue/markets", self.api.requests)

    def test_failed_vault_does_not_stop_the_next_and_fails_the_run(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.add_v1_vault(1, VAULT_B, total=10**12, withdrawable=10**9, allocations={MARKET_A: 10**9})
        self.api.routes[f"/v0/vaults-v1/1:{VAULT_A}"] = http_error(503)
        (message,), error = self._run(_config("Broken"), _config("Working", VAULT_B))
        self.assertIn("Low liquidity", message)
        self.assertIn("Broken on MAINNET: MorphoApiError", error)
        self.assertNotIn("Working", error)

    def test_failed_bad_debt_read_fails_the_run_after_the_other_checks(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.pages[f"/v0/blue/markets/1:{MARKET_A}/borrow-positions"] = [[]]
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**9, allocations={MARKET_A: 8 * 10**11})
        messages, error = self._run(_config())
        self.assertEqual(len(messages), 3)  # low liquidity, high allocation, high risk
        self.assertIn(f"bad debt of market {MARKET_A} on MAINNET", error)

    def test_missing_market_configuration_is_not_scored(self) -> None:
        """An idle market without configuration would look like an unrated risk-5 market."""
        self.api.pages["/v0/blue/markets"] = [[]]
        self.api.add_v1_vault(1, VAULT_A, total=10**12, withdrawable=10**9, allocations={IDLE: 10**12})
        (message,), error = self._run(_config())
        self.assertIn("Low liquidity", message)
        self.assertIn(f"no configuration for market {IDLE}", error)

    def test_rate_limit_stops_requests_and_fails_the_run(self) -> None:
        # Vaults are read in parallel. With one request slot, the second read waits for the
        # first 429 instead of already being in flight, whichever vault goes first.
        for address in (VAULT_A, VAULT_B):
            self.api.routes[f"/v0/vaults-v1/1:{address}"] = http_error(429, {"Retry-After": "60"})
        with patch("protocols.morpho._read_api._request_slots", threading.BoundedSemaphore(1)):
            messages, error = self._run(_config("A"), _config("B", VAULT_B))
        self.assertEqual(messages, [])
        self.assertEqual(len(self.api.requests), 1)
        self.assertIn("A on MAINNET: MorphoRateLimitError", error)
        self.assertIn("B on MAINNET: MorphoRateLimitError", error)


class TestMorphoV2Markets(MorphoApiTestCase):
    def _run(self, *configs: VaultConfig, side_effect: Any = None) -> tuple[list[str], str]:
        """Run the V2 job for mainnet vaults; return the alerts sent and the error raised at its end."""
        error = ""
        with (
            patch.object(markets_v2, "VAULTS_V2_BY_CHAIN", {Chain.MAINNET: configs}),
            patch.object(markets_v2, "send_alert", side_effect=side_effect) as send,
        ):
            try:
                markets_v2.main()
            except MorphoV2MonitoringError as e:
                error = str(e)
        return _messages(send), error

    def _risky_vault(self) -> None:
        """A vault with 80% in an unrated market that has 10% bad debt, and 1% withdrawable."""
        self.api.add_market(1, MARKET_A, supply=10**12, borrow=10**12, positions=[[(10**12, 9 * 10**11)]])
        self.api.add_v2_vault(1, VAULT_A, total=10**12, idle=10**10, allocations={MARKET_A: 8 * 10**11})

    def test_every_check_alerts(self) -> None:
        self._risky_vault()
        messages, error = self._run(_config())
        self.assertEqual(error, "")
        self.assertEqual(len(messages), 4)
        self.assertIn("V2 high allocation", messages[0])
        self.assertIn("V2 bad debt", messages[1])
        self.assertIn("$100,000.00 (10.00% of borrowed)", messages[1])
        self.assertIn("V2 high risk", messages[2])
        self.assertIn("Low liquidity", messages[3])

    def test_alert_with_an_unreadable_market_name_is_sent_and_fails_the_run(self) -> None:
        self._risky_vault()
        self.api.routes[f"/v0/tokens/1:{WETH}"] = http_error(503)
        messages, error = self._run(_config())
        self.assertEqual(len(messages), 4)
        self.assertIn(f"[{MARKET_A}](https://app.morpho.org", messages[0])
        self.assertIn(f"metadata of market {MARKET_A} on MAINNET", error)

    def test_position_without_a_value_fails_the_vault(self) -> None:
        self._risky_vault()
        (row,) = self.api.routes[f"/v0/vaults-v2/1:{VAULT_A}/allocations"]["data"]["allocations"]
        row["caps"][0]["expected_supply_assets"] = None
        messages, error = self._run(_config())
        self.assertEqual(messages, [])
        self.assertIn(f"no expected_supply_assets for adapter {ADAPTER} in market {MARKET_A}", error)

    def test_undelivered_alert_does_not_skip_remaining_checks(self) -> None:
        self._risky_vault()
        reset = TelegramError("Failed to send telegram message after 3 attempts: Connection reset by peer")
        messages, error = self._run(_config(), side_effect=[reset, True, True, True])
        self.assertEqual(len(messages), 4)
        self.assertRegex(error, "V2 high allocation.*Connection reset by peer")

    def test_vaults_without_market_monitoring_are_not_read(self) -> None:
        self.assertEqual(self._run(_config("Wrapper", monitor_markets=False)), ([], ""))
        self.assertEqual(self.api.requests, [])

    def test_failed_vault_does_not_stop_the_next_and_fails_the_run(self) -> None:
        self._risky_vault()
        messages, error = self._run(_config("Missing", VAULT_B), _config("Working"))
        self.assertEqual(len(messages), 4)
        self.assertIn("Missing on MAINNET: MorphoNotFoundError", error)

    def test_failed_market_configurations_still_check_liquidity_without_scoring(self) -> None:
        self._risky_vault()
        self.api.pages["/v0/blue/markets"] = [[]]
        (message,), error = self._run(_config())
        self.assertIn("Low liquidity", message)
        self.assertIn(f"no configuration for market {MARKET_A}", error)

    def test_shared_market_and_price_are_read_once(self) -> None:
        self._healthy_market(MARKET_A)
        for address in (VAULT_A, VAULT_B):
            self.api.add_v2_vault(
                1, address, total=10**12, idle=10**12, allocations={MARKET_A: 10**9}, liquidity_market=MARKET_A
            )
        self.assertEqual(self._run(_config("A"), _config("B", VAULT_B)), ([], ""))
        for path in (f"/v0/blue/markets/1:{MARKET_A}/state", f"/v0/tokens/1:{USDC}/price", "/v0/blue/markets"):
            self.assertEqual(self.api.requests.count(path), 1, path)

    def test_non_market_adapters_are_rejected(self) -> None:
        for kind in ("morpho_vault_v1", "something_new"):
            with self.subTest(kind):
                self.api.add_v2_vault(1, VAULT_A, total=10**12, kind=kind)
                with self.assertRaises(MorphoApiError):
                    load_v2_vault(Chain.MAINNET, _config())

    def _add_midnight_adapter(self, real_assets: int | None, families: list[dict[str, Any]] | None = None) -> None:
        """Give the vault a second adapter of kind ``midnight`` and its family caps, as the Read API lists them."""
        data = self.api.routes[f"/v0/vaults-v2/1:{VAULT_A}/allocations"]["data"]
        cap = {
            "cap_type": "adapter",
            "real_assets": None if real_assets is None else str(real_assets),
            "allocated_assets": "0",
        }
        data["allocations"].append({"adapter_address": MIDNIGHT_ADAPTER, "adapter_kind": "midnight", "caps": [cap]})
        # The API lists caps of every kind here; only the family caps matter.
        data["unscoped_caps"] = [_collateral_token_cap(), *(families or [])]
        # No Midnight market has credit, and the adapter holds none, unless a test adds some.
        self.api.pages.setdefault("/v0/midnight/markets", [[]])
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {})

    def _vault_with_midnight(self, real_assets: int | None, families: list[dict[str, Any]] | None = None) -> None:
        """A $1M vault that is all idle but $1,000 in a healthy market, plus a Midnight adapter."""
        self._healthy_market(MARKET_A)
        self.api.add_v2_vault(
            1, VAULT_A, total=10**12, idle=10**12, allocations={MARKET_A: 10**9}, liquidity_market=MARKET_A
        )
        self._add_midnight_adapter(real_assets, families)

    def _rate_cbbtc(self, risk_level: int) -> None:
        """Make ``MARKET_REF`` the variable-rate cbBTC/USDC market, at the given tier."""
        self.api.add_token(1, Web3.to_checksum_address(CBBTC), "cbBTC", 8)
        references = {Chain.MAINNET: {(USDC.lower(), CBBTC): MARKET_REF}}
        self.enterContext(patch.object(risk, "MIDNIGHT_REFERENCE_MARKETS", references))
        self.enterContext(patch.dict(risk._MARKET_RISK_LEVELS, {(Chain.MAINNET, MARKET_REF): risk_level}))

    def test_midnight_credit_is_split_by_family_and_left_out_of_the_market_checks(self) -> None:
        self._rate_cbbtc(1)
        self._healthy_market(MARKET_A, borrow=900 * M, supply=1_000 * M)
        self.api.add_v2_vault(1, VAULT_A, total=10**12, allocations={MARKET_A: 500 * M}, liquidity_market=MARKET_A)
        # The accounting holds 200 in the family; with interest the adapter is worth 250.
        held = midnight_family_cap([CBBTC], allocated=200 * M)
        self._add_midnight_adapter(250 * M, [held, midnight_family_cap([WETH])])

        vault = load_v2_vault(Chain.MAINNET, _config())

        self.assertEqual(vault.market_allocations_usd, {MARKET_A: 500.0})
        self.assertEqual(vault.fixed_rate_usd, 250.0)
        self.assertEqual(
            vault.fixed_rate_exposures, (FixedRateExposure("Midnight cbBTC/USDC", 250.0, 1, held["cap_id"]),)
        )
        # Credit is locked until maturity: it is not withdrawable liquidity.
        self.assertEqual(vault.liquidity_usd, 100.0)

    def test_vault_with_an_empty_midnight_adapter_passes_its_checks(self) -> None:
        # The adapter and its caps are set up before the first purchase.
        self._vault_with_midnight(0, [midnight_family_cap([CBBTC])])

        self.assertEqual(self._run(_config()), ([], ""))

    def test_midnight_credit_scores_at_the_tier_of_its_collaterals_variable_market(self) -> None:
        # 30% of the vault in cbBTC credit, in a risk-1 vault: fine at tier 1, as the
        # same share of the variable cbBTC market would be.
        self._rate_cbbtc(1)
        self._vault_with_midnight(3 * 10**11, [midnight_family_cap([CBBTC], allocated=3 * 10**11)])

        with self.assertLogs("morpho.markets_v2", level="INFO") as logs:
            self.assertEqual(self._run(_config()), ([], ""))

        self.assertTrue(
            any(
                "holds $300,000.00 (30.0% of assets) of Midnight cbBTC/USDC credit, scored as risk 1" in line
                for line in logs.output
            ),
            logs.output,
        )
        self.assertTrue(any("total risk score 0.30" in line for line in logs.output), logs.output)

    def test_midnight_credit_follows_its_reference_market_to_a_higher_tier(self) -> None:
        self._rate_cbbtc(3)
        self._vault_with_midnight(3 * 10**11, [midnight_family_cap([CBBTC], allocated=3 * 10**11)])

        (message,), error = self._run(_config())

        self.assertEqual(error, "")
        self.assertIn("V2 high allocation", message)
        self.assertIn("- Midnight cbBTC/USDC (risk 3): 30.0% (max: 10.0%)", message)

    def test_midnight_credit_against_an_unlisted_collateral_is_tier_five(self) -> None:
        self.api.add_token(1, Web3.to_checksum_address(CBBTC), "cbBTC", 8)
        self._vault_with_midnight(3 * 10**11, [midnight_family_cap([CBBTC], allocated=3 * 10**11)])

        messages, error = self._run(_config())

        self.assertEqual(error, "")
        self.assertIn("- Midnight cbBTC/USDC (risk 5): 30.0% (max: 1.0%)", messages[0])
        self.assertIn("Risk level: 1.50 (max: 1.30)", messages[1])

    def test_midnight_collateral_morpho_does_not_know_is_named_by_its_address(self) -> None:
        # No token route for cbBTC: the API answers 404. The vault is still scored.
        self._vault_with_midnight(3 * 10**11, [midnight_family_cap([CBBTC], allocated=3 * 10**11)])

        messages, error = self._run(_config())

        self.assertEqual(error, "")
        self.assertIn(f"- Midnight {Web3.to_checksum_address(CBBTC)}/USDC (risk 5): 30.0% (max: 1.0%)", messages[0])
        self.assertIn("Risk level: 1.50 (max: 1.30)", messages[1])

    def test_midnight_collateral_without_a_symbol_is_named_by_its_address(self) -> None:
        self.api.add_token(1, Web3.to_checksum_address(CBBTC), "", 8)
        self._vault_with_midnight(3 * 10**11, [midnight_family_cap([CBBTC], allocated=3 * 10**11)])

        vault = load_v2_vault(Chain.MAINNET, _config())

        self.assertEqual(vault.fixed_rate_exposures[0].label, f"Midnight {Web3.to_checksum_address(CBBTC)}/USDC")

    def test_failed_midnight_collateral_symbol_request_keeps_the_vaults_checks_and_fails_the_run(self) -> None:
        self.api.routes[f"/v0/tokens/1:{Web3.to_checksum_address(CBBTC)}"] = http_error(503)
        # 1% withdrawable, so the liquidity check has something to say too.
        self._healthy_market(MARKET_A)
        self.api.add_v2_vault(
            1, VAULT_A, total=10**12, idle=10**10, allocations={MARKET_A: 10**9}, liquidity_market=MARKET_A
        )
        self._add_midnight_adapter(3 * 10**11, [midnight_family_cap([CBBTC], allocated=3 * 10**11)])

        messages, error = self._run(_config())

        self.assertIn(f"- Midnight {Web3.to_checksum_address(CBBTC)}/USDC (risk 5): 30.0% (max: 1.0%)", messages[0])
        self.assertTrue(any("Low liquidity" in message for message in messages), messages)
        self.assertIn(f"metadata of token {CBBTC}", error)

    def test_midnight_credit_in_no_family_is_tier_five(self) -> None:
        # The adapter is worth something, but no family cap accounts for it.
        self._vault_with_midnight(10**11, [midnight_family_cap([CBBTC])])

        vault = load_v2_vault(Chain.MAINNET, _config())

        self.assertEqual(
            vault.fixed_rate_exposures, (FixedRateExposure("Midnight credit in no known market family", 100_000.0, 5),)
        )

    def test_midnight_adapter_without_a_value_fails_the_vault(self) -> None:
        self._vault_with_midnight(None, [midnight_family_cap([CBBTC])])

        messages, error = self._run(_config())

        self.assertEqual(messages, [])
        self.assertIn(f"no real_assets for Midnight adapter {MIDNIGHT_ADAPTER}", error)

    def test_midnight_adapter_without_its_family_caps_fails_the_vault(self) -> None:
        self._vault_with_midnight(10**11)
        del self.api.routes[f"/v0/vaults-v2/1:{VAULT_A}/allocations"]["data"]["unscoped_caps"]

        messages, error = self._run(_config())

        self.assertEqual(messages, [])
        self.assertIn("Morpho API omitted unscoped_caps", error)

    def test_cap_without_readable_data_fails_the_vault(self) -> None:
        # It could be a family's cap: ignoring it would score its credit at the tier of the others.
        for cap_data in (None, "0xnothex"):
            with self.subTest(cap_data=cap_data):
                unreadable = {**midnight_family_cap([WETH], allocated=10**11), "cap_data": cap_data}
                self._vault_with_midnight(2 * 10**11, [midnight_family_cap([CBBTC], allocated=10**11), unreadable])

                messages, error = self._run(_config())

                self.assertEqual(messages, [])
                self.assertIn(f"Morpho API returned cap_data={cap_data!r}", error)

    def test_family_is_enabled_only_when_both_caps_are_above_zero(self) -> None:
        open_family = midnight_family_cap([CBBTC])
        no_absolute = midnight_family_cap([WETH], absolute_cap=0)
        no_relative = {**midnight_family_cap([CBBTC, WETH]), "relative_cap_wad": "0"}
        self._vault_with_midnight(0, [open_family, no_absolute, no_relative])

        families = fetch_v2_allocations(Chain.MAINNET, VAULT_A).midnight_families

        self.assertEqual([family.is_enabled for family in families], [True, False, False])

    def test_midnight_family_cap_that_cannot_be_decoded_fails_the_vault(self) -> None:
        cap = midnight_family_cap([CBBTC])
        cap["cap_data"] = cap["cap_data"][:-64]  # the enter gate is cut off
        self._vault_with_midnight(10**11, [cap])

        _, error = self._run(_config())

        self.assertIn("cannot be decoded", error)

    def test_midnight_adapter_cannot_be_the_liquidity_adapter(self) -> None:
        # Withdrawals deallocate from a Morpho Blue market; Midnight credit has none.
        self.api.add_v2_vault(1, VAULT_A, total=10**12, kind="midnight", liquidity_market=MARKET_A)
        self.api.routes[f"/v0/vaults-v2/1:{VAULT_A}/allocations"]["data"]["unscoped_caps"] = []
        with self.assertRaisesRegex(MorphoApiError, "of kind midnight has no Morpho Blue markets"):
            load_v2_vault(Chain.MAINNET, _config())

    def test_liquidity_market_uses_the_active_adapters_position(self) -> None:
        self._healthy_market(MARKET_A, borrow=900 * M, supply=1_000 * M)
        allocations = {MARKET_A: 500 * M, MARKET_B: 9_999 * M}
        self.api.add_v2_vault(1, VAULT_A, total=10**12, allocations=allocations, liquidity_market=MARKET_A)
        vault = load_v2_vault(Chain.MAINNET, _config())
        self.assertEqual(vault.liquidity_market, LiquidityMarket(MARKET_A, 100.0, 0.9, 500.0))
        self.assertEqual(vault.liquidity_usd, 100.0)
        self.assertEqual(vault.market_allocations_usd, {MARKET_A: 500.0, MARKET_B: 9_999.0})

    def test_unresolvable_liquidity_adapter_raises(self) -> None:
        self.api.add_v2_vault(1, VAULT_A, total=10**12, liquidity_market=MARKET_A)  # market has no cap
        with self.assertRaisesRegex(MorphoApiError, "no recognized market"):
            load_v2_vault(Chain.MAINNET, _config())
        self.api.routes[f"/v0/vaults-v2/1:{VAULT_A}/allocations"] = {"data": {"allocations": []}}
        with self.assertRaisesRegex(MorphoApiError, "missing from the vault's adapters"):
            load_v2_vault(Chain.MAINNET, _config())


class TestMidnightBadDebt(MorphoApiTestCase):
    """Bad debt of the Midnight markets a vault has a family cap for, or holds credit in."""

    MARKET = "0x" + "a1" * 32
    OTHER = "0x" + "b2" * 32
    CREDIT = 10**12  # $1M of credit; the alert threshold is 0.5% of it, $5,000

    def setUp(self) -> None:
        super().setUp()
        self.api.add_token(1, Web3.to_checksum_address(CBBTC), "cbBTC", 8)
        # cbBTC credit is tier 1, so holding some raises no allocation alert of its own.
        references = {Chain.MAINNET: {(USDC.lower(), CBBTC): MARKET_REF}}
        self.enterContext(patch.object(risk, "MIDNIGHT_REFERENCE_MARKETS", references))
        self.enterContext(patch.dict(risk._MARKET_RISK_LEVELS, {(Chain.MAINNET, MARKET_REF): 1}))

    def _vault(self, families: list[dict[str, Any]] | None = None, real_assets: int = 0) -> None:
        """A healthy $1M vault with a Midnight adapter and a cap for the cbBTC family."""
        self._healthy_market(MARKET_A)
        self.api.add_v2_vault(
            1, VAULT_A, total=10**12, idle=10**12, allocations={MARKET_A: 10**9}, liquidity_market=MARKET_A
        )
        data = self.api.routes[f"/v0/vaults-v2/1:{VAULT_A}/allocations"]["data"]
        cap = {"cap_type": "adapter", "real_assets": str(real_assets), "allocated_assets": "0"}
        data["allocations"].append({"adapter_address": MIDNIGHT_ADAPTER, "adapter_kind": "midnight", "caps": [cap]})
        data["unscoped_caps"] = [midnight_family_cap([CBBTC])] if families is None else families
        self.api.pages.setdefault("/v0/midnight/markets", [[]])
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {})

    def _run(self, side_effect: Any = None, configs: tuple[VaultConfig, ...] | None = None) -> tuple[list[Any], str]:
        """Run the V2 job; return the alerts sent and the error raised at its end."""
        error = ""
        with (
            patch.object(markets_v2, "VAULTS_V2_BY_CHAIN", {Chain.MAINNET: configs or (_config(),)}),
            patch.object(markets_v2, "send_alert", side_effect=side_effect) as send,
        ):
            try:
                markets_v2.main()
            except MorphoV2MonitoringError as e:
                error = str(e)
        return [call.args[0] for call in send.call_args_list], error

    def _positions_read(self, market_id: str) -> int:
        return self.api.requests.count(f"/v0/midnight/markets/{market_id}/positions")

    def test_covered_debt_does_not_alert(self) -> None:
        self._vault()
        self.api.add_midnight_market(
            1, self.MARKET, [CBBTC], units=self.CREDIT, positions=[[(self.CREDIT, {CBBTC: 2 * self.CREDIT})]]
        )

        self.assertEqual(self._run(), ([], ""))
        self.assertEqual(self._positions_read(self.MARKET), 1)

    def test_uncovered_debt_above_the_threshold_alerts(self) -> None:
        self._vault()
        # One borrower owes $100,000 against $90,000 of collateral: 1% of the credit.
        positions = [[(9 * 10**11, {CBBTC: 2 * 10**12}), (10**11, {CBBTC: 9 * 10**10})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=positions, maturity=NOW)

        (alert,), error = self._run()

        self.assertEqual(error, "")
        # The vault holds no credit there yet: a warning before the next purchase.
        self.assertEqual(alert.severity, AlertSeverity.MEDIUM)
        self.assertIn("V2 bad debt in Midnight markets of [Example]", alert.message)
        self.assertIn(
            f"[Midnight cbBTC/USDC, matures 2027-01-15](https://markets.morpho.org/markets/ethereum/0x{'fa' * 32}/{NOW})"
            f" (`{self.MARKET}`): $10,000.00 of debt not covered by collateral (1.00% of credit), "
            "0.00% of credit written off; vault holds $0.00 in this market family",
            alert.message,
        )

    def test_bad_debt_in_a_family_the_vault_holds_is_high(self) -> None:
        self._vault([midnight_family_cap([CBBTC], allocated=10**11)], real_assets=10**11)
        positions = [[(10**11, {CBBTC: 9 * 10**10})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=positions)

        (alert,), _ = self._run()

        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn("vault holds $100,000.00 in this market family", alert.message)

    def test_debt_at_the_threshold_does_not_alert(self) -> None:
        self._vault()
        # Exactly 0.5% of the credit is uncovered.
        positions = [[(10**11, {CBBTC: 10**11 - 5 * 10**9})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=positions)

        self.assertEqual(self._run(), ([], ""))

    def test_written_off_credit_alerts_after_the_borrower_is_gone(self) -> None:
        self._vault()
        # A liquidation wrote off 2% of the credit; only lenders are left in the market.
        loss_factor = _midnight.MAX_LOSS_FACTOR // 50
        self.api.add_midnight_market(
            1, self.MARKET, [CBBTC], units=self.CREDIT, positions=[[(0, {})]], loss_factor=loss_factor
        )

        (alert,), _ = self._run()

        self.assertIn(
            "$0.00 of debt not covered by collateral (0.00% of credit), 2.00% of credit written off", alert.message
        )

    def test_debt_is_covered_by_the_sum_of_its_collaterals(self) -> None:
        self._vault([midnight_family_cap([CBBTC, WETH])])
        # $100,000 of debt against $60,000 of cbBTC and $50,000 of the loan token itself.
        positions = [[(10**11, {CBBTC: 6 * 10**10, USDC: 5 * 10**10})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC, WETH], units=self.CREDIT, positions=positions)

        self.assertEqual(self._run(), ([], ""))

    def test_each_collateral_is_valued_at_its_own_oracle(self) -> None:
        self._vault()
        cheap = Web3.to_checksum_address("0x0c" + CBBTC[4:])
        prices = lambda _chain, oracles: {oracle: PAR // 2 if oracle == cheap else PAR for oracle in oracles}  # noqa: E731
        positions = [[(10**11, {CBBTC: 10**11, USDC: 4 * 10**10})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=positions)

        with patch("protocols.morpho._positions.read_oracle_prices", side_effect=prices):
            (alert,), _ = self._run()

        # cbBTC is worth $50,000 at half price; with $40,000 of USDC, $10,000 is uncovered.
        self.assertIn("$10,000.00 of debt not covered by collateral (1.00% of credit)", alert.message)

    def test_markets_without_a_cap_or_without_credit_are_not_read(self) -> None:
        self._vault([midnight_family_cap([CBBTC]), midnight_family_cap([WETH], absolute_cap=0)])
        bad = [[(10**11, {CBBTC: 1})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=0, positions=bad)  # no credit
        self.api.add_midnight_market(1, self.OTHER, [WETH], units=self.CREDIT, positions=bad)  # zero cap
        self.api.add_midnight_market(1, MARKET_B, [CBBTC, WETH], units=self.CREDIT, positions=bad)  # no cap

        self.assertEqual(self._run(), ([], ""))
        for market_id in (self.MARKET, self.OTHER, MARKET_B):
            self.assertEqual(self._positions_read(market_id), 0, market_id)

    def test_matured_market_the_adapter_still_holds_is_checked(self) -> None:
        self._vault([midnight_family_cap([CBBTC], allocated=10**11)], real_assets=10**11)
        positions = [[(10**11, {CBBTC: 9 * 10**10})]]
        self.api.add_midnight_market(
            1, self.MARKET, [CBBTC], units=self.CREDIT, positions=positions, maturity=NOW - 86_400, active=False
        )
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {self.MARKET: 10**11})

        (alert,), error = self._run()

        self.assertEqual(error, "")
        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn(f"(`{self.MARKET}`): $10,000.00 of debt not covered", alert.message)

    def test_held_market_without_a_family_cap_is_reported(self) -> None:
        # The API lists no cap for the family the adapter holds credit in.
        self._vault([midnight_family_cap([WETH])], real_assets=10**11)
        self._market_with_bad_debt(self.MARKET)
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {self.MARKET: 10**11})

        # The unattributed credit is scored at tier 5, which raises alerts of its own.
        alerts, _ = self._run()

        alert = next(alert for alert in alerts if "bad debt in Midnight markets" in alert.message)
        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn(f"(`{self.MARKET}`): $10,000.00 of debt not covered", alert.message)
        self.assertIn("vault holds credit in this market, which none of its family caps covers", alert.message)

    def test_vault_that_disabled_a_family_is_not_warned_about_another_vaults_market(self) -> None:
        self._vault()
        self._market_with_bad_debt(self.MARKET)
        self.api.add_v2_vault(
            1, VAULT_B, total=10**12, idle=10**12, allocations={MARKET_A: 10**9}, liquidity_market=MARKET_A
        )
        other_adapter = "0x" + "78" * 20
        data = self.api.routes[f"/v0/vaults-v2/1:{VAULT_B}/allocations"]["data"]
        cap = {"cap_type": "adapter", "real_assets": "0", "allocated_assets": "0"}
        data["allocations"].append({"adapter_address": other_adapter, "adapter_kind": "midnight", "caps": [cap]})
        data["unscoped_caps"] = [midnight_family_cap([CBBTC], absolute_cap=0)]
        self.api.add_midnight_credit(1, other_adapter, {})

        (alert,), error = self._run(configs=(_config(), _config("Other", VAULT_B)))

        self.assertEqual(error, "")
        self.assertIn("[Example]", alert.message)

    def test_credit_in_a_family_disabled_since_still_alerts(self) -> None:
        self._vault([midnight_family_cap([CBBTC], allocated=10**11, absolute_cap=0)], real_assets=10**11)
        self._market_with_bad_debt(self.MARKET)
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {self.MARKET: 10**11})

        (alert,), _ = self._run()

        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn("vault holds $100,000.00 in this market family", alert.message)

    def test_market_with_credit_but_no_positions_fails_the_run(self) -> None:
        self._vault()
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=[[]])

        alerts, error = self._run()

        self.assertEqual(alerts, [])
        self.assertIn(f"Morpho API returned no positions of Midnight market {self.MARKET}", error)

    def test_reading_stops_once_the_threshold_cannot_be_reached(self) -> None:
        self._vault()
        # The first page holds 99.9% of the credit, all covered: the rest cannot reach 0.5%.
        pages = [[(999 * 10**9, {CBBTC: 2 * 10**12})], [(10**9, {CBBTC: 1})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=pages)

        self.assertEqual(self._run(), ([], ""))
        self.assertEqual(self._positions_read(self.MARKET), 1)

    def test_every_page_is_read_while_the_threshold_can_be_reached(self) -> None:
        self._vault()
        pages = [[(9 * 10**11, {CBBTC: 2 * 10**12})], [(10**11, {CBBTC: 9 * 10**10})]]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=pages)

        (alert,), _ = self._run()

        self.assertEqual(self._positions_read(self.MARKET), 2)
        self.assertIn("$10,000.00 of debt not covered", alert.message)

    def test_failed_page_after_the_threshold_reports_at_least_what_was_found(self) -> None:
        self._vault()
        pages: list[Any] = [[(10**11, {CBBTC: 9 * 10**10})], http_error(503)]
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=[pages[0]])
        self.api.pages[f"/v0/midnight/markets/{self.MARKET}/positions"].append(pages[1])

        (alert,), error = self._run()

        self.assertEqual(error, "")
        self.assertIn("at least $10,000.00 of debt not covered", alert.message)

    def test_unreadable_market_fails_the_run_without_hiding_the_others(self) -> None:
        self._vault()
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT)
        self.api.pages[f"/v0/midnight/markets/{self.MARKET}/positions"] = [http_error(503)]
        self.api.add_midnight_market(
            1, self.OTHER, [CBBTC], units=self.CREDIT, positions=[[(10**11, {CBBTC: 9 * 10**10})]]
        )

        (alert,), error = self._run()

        self.assertIn(f"(`{self.OTHER}`)", alert.message)
        self.assertIn(f"bad debt of Midnight market {self.MARKET} on MAINNET", error)

    def test_collateral_the_market_does_not_list_fails_the_market(self) -> None:
        self._vault()
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=[[(10**11, {WETH: 10**11})]])

        messages, error = self._run()

        self.assertEqual(messages, [])
        self.assertIn("which the market does not accept as collateral", error)

    def test_failed_oracle_fails_the_market(self) -> None:
        self._vault()
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT, positions=[[(10**11, {CBBTC: 1})]])
        broken = lambda _chain, oracles: dict.fromkeys(oracles, ValueError("execution reverted"))  # noqa: E731

        with patch("protocols.morpho._positions.read_oracle_prices", side_effect=broken):
            messages, error = self._run()

        self.assertEqual(messages, [])
        self.assertIn("price() failed: ValueError: execution reverted", error)

    def _market_with_bad_debt(self, market_id: str, **market: Any) -> None:
        """Serve a cbBTC market in which $10,000 of debt, 1% of the credit, is not covered."""
        positions = [[(10**11, {CBBTC: 9 * 10**10})]]
        self.api.add_midnight_market(1, market_id, [CBBTC], units=self.CREDIT, positions=positions, **market)

    def test_failed_adapter_positions_request_still_checks_the_markets_found(self) -> None:
        self._vault()
        self._market_with_bad_debt(self.MARKET)
        self.api.pages[f"/v0/midnight/users/{MIDNIGHT_ADAPTER}/positions"] = [http_error(503)]

        (alert,), error = self._run()

        self.assertIn(f"(`{self.MARKET}`): $10,000.00 of debt not covered", alert.message)
        self.assertIn(f"Midnight positions of adapter {MIDNIGHT_ADAPTER} on MAINNET", error)

    def test_failed_market_list_still_checks_the_markets_the_adapter_holds(self) -> None:
        self._vault([midnight_family_cap([CBBTC], allocated=10**11)], real_assets=10**11)
        self._market_with_bad_debt(self.MARKET, active=False)
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {self.MARKET: 10**11})
        self.api.pages["/v0/midnight/markets"] = [http_error(503)]

        (alert,), error = self._run()

        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn(f"(`{self.MARKET}`): $10,000.00 of debt not covered", alert.message)
        self.assertIn(f"Midnight markets of {USDC.lower()} on MAINNET", error)

    def test_failed_page_of_the_market_list_keeps_the_markets_of_the_pages_before(self) -> None:
        self._vault()
        self._market_with_bad_debt(self.MARKET)
        self.api.pages["/v0/midnight/markets"].append(http_error(503))

        (alert,), error = self._run()

        self.assertIn(f"(`{self.MARKET}`)", alert.message)
        self.assertIn(f"Midnight markets of {USDC.lower()} on MAINNET", error)

    def test_one_unreadable_held_market_does_not_hide_the_others(self) -> None:
        self._vault([midnight_family_cap([CBBTC], allocated=10**11)], real_assets=10**11)
        self._market_with_bad_debt(self.MARKET, active=False)
        # The adapter also holds credit in a matured market the API no longer serves.
        self.api.add_midnight_credit(1, MIDNIGHT_ADAPTER, {self.MARKET: 10**11, self.OTHER: 10**11})

        (alert,), error = self._run()

        self.assertIn(f"(`{self.MARKET}`)", alert.message)
        self.assertIn(f"Midnight market {self.OTHER} on MAINNET", error)

    def test_market_with_a_malformed_family_does_not_hide_the_others(self) -> None:
        self._vault()
        self._market_with_bad_debt(self.MARKET)
        self.api.add_midnight_market(1, self.OTHER, [CBBTC], units=self.CREDIT)
        listed = self.api.pages["/v0/midnight/markets"][0]
        # Listed before the market with bad debt, with a collateral token that is not an address.
        broken = listed.pop()
        broken["collaterals"] = [{**broken["collaterals"][0], "token": "0x1234"}]
        listed.insert(0, broken)

        (alert,), error = self._run()

        self.assertIn(f"(`{self.MARKET}`)", alert.message)
        self.assertIn(f"Midnight market {self.OTHER} on MAINNET", error)

    def test_held_credit_is_matched_to_its_family_by_cap_id_not_by_name(self) -> None:
        # Two cbBTC/USDC families that differ only in their RCF threshold, so they share a name.
        other_rcf = 5 * 10**9
        held = midnight_family_cap([CBBTC], allocated=10**11)
        empty = midnight_family_cap([CBBTC], rcf_threshold=other_rcf)
        self._vault([held, empty], real_assets=10**11)
        # The bad debt is in the family the vault holds nothing in.
        self._market_with_bad_debt(self.MARKET, rcf_threshold=other_rcf)

        (alert,), error = self._run()

        self.assertEqual(error, "")
        self.assertEqual(alert.severity, AlertSeverity.MEDIUM)
        self.assertIn("vault holds $0.00 in this market family", alert.message)

    def test_bad_debt_with_credit_no_family_accounts_for_is_high(self) -> None:
        # The adapter is worth $100,000, but no family cap says where: it may be in the affected family.
        self._vault(real_assets=10**11)
        self._market_with_bad_debt(self.MARKET)

        # The unattributed credit is scored at tier 5, which raises alerts of its own.
        alerts, _ = self._run()

        alert = next(alert for alert in alerts if "bad debt in Midnight markets" in alert.message)
        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn("vault holds $0.00 in this market family", alert.message)
        self.assertIn("$100,000.00 of Midnight credit that no market family accounts for", alert.message)

    def test_vault_without_a_midnight_adapter_reads_no_midnight_route(self) -> None:
        self._healthy_market(MARKET_A)
        self.api.add_v2_vault(
            1, VAULT_A, total=10**12, idle=10**12, allocations={MARKET_A: 10**9}, liquidity_market=MARKET_A
        )

        self.assertEqual(self._run(), ([], ""))
        self.assertFalse([path for path in self.api.requests if "midnight" in path])

    def test_market_cap_id_matches_the_vaults_family_cap(self) -> None:
        self._vault()
        self.api.add_midnight_market(1, self.MARKET, [CBBTC], units=self.CREDIT)

        (market,) = _midnight.fetch_active_markets(Chain.MAINNET, USDC)

        self.assertEqual(market.cap_id, midnight_family_cap([CBBTC])["cap_id"])
        self.assertNotEqual(market.cap_id, midnight_family_cap([WETH])["cap_id"])


class TestMorphoV2Liquidity(MorphoApiTestCase):
    @staticmethod
    def _vault(idle_usd: float = 0, market: LiquidityMarket | None = None) -> V2Vault:
        return V2Vault(
            name="Example",
            address=VAULT_A,
            chain=Chain.MAINNET,
            asset=ASSET,
            risk_level=1,
            total_assets_usd=100_000,
            idle_assets_usd=idle_usd,
            liquidity_adapter=ADAPTER if market else None,
            liquidity_market=market,
        )

    @staticmethod
    def _market(vault_supply_usd: float, available_usd: float) -> LiquidityMarket:
        return LiquidityMarket(MARKET_A, available_usd, utilization=0.98, vault_supply_usd=vault_supply_usd)

    def _alerts(self, vault: V2Vault) -> list[str]:
        with patch.object(markets_v2, "send_alert") as send:
            markets_v2.check_low_liquidity(vault)
        return _messages(send)

    def test_liquidity_is_idle_plus_adapter_supply_capped_by_market_cash(self) -> None:
        # Market cash is the bottleneck.
        self.assertEqual(self._vault(1_000, self._market(90_000, 2_000)).liquidity_usd, 3_000)
        # The vault's own position in the liquidity market is the bottleneck.
        self.assertEqual(self._vault(0, self._market(4_000, 1_000_000)).liquidity_usd, 4_000)
        # No liquidity adapter: only idle assets.
        self.assertEqual(self._vault(700).liquidity_usd, 700)

    def test_low_liquidity_threshold_is_two_percent(self) -> None:
        self.assertEqual(self._alerts(self._vault(0, self._market(90_000, 2_000))), [])
        self.assertEqual(len(self._alerts(self._vault(0, self._market(90_000, 1_999)))), 1)

    def test_low_liquidity_alerts_on_adapter_position_despite_ample_market_cash(self) -> None:
        # The adapter can only pull its own 1% position even though the market holds
        # 100x the vault in free cash; market cash alone must not suppress the alert.
        (message,) = self._alerts(self._vault(0, self._market(1_000, 1_000_000)))
        self.assertIn("$1,000.00 (1.0% of $100,000.00)", message)

    def test_low_liquidity_alert_names_liquidity_adapter_market(self) -> None:
        self._healthy_market(MARKET_A)
        (message,) = self._alerts(self._vault(1_000, self._market(90_000, 900)))
        self.assertIn("$1,900.00 (1.9% of $100,000.00)", message)
        self.assertIn("Min threshold: 2.0%", message)
        self.assertIn("Idle: $1,000.00 | via liquidity adapter: $900.00", message)
        self.assertIn(f"https://etherscan.io/address/{ADAPTER}", message)
        self.assertIn(f"[WETH/USDC](https://app.morpho.org/ethereum/market/{MARKET_A}", message)
        self.assertIn("vault supply $90,000.00, market cash $900.00 (98.0% utilized)", message)

    def test_low_liquidity_alert_shows_locked_midnight_credit(self) -> None:
        vault = self._vault(1_000)
        self.assertNotIn("Midnight", self._alerts(vault)[0])
        vault.fixed_rate_usd = 40_000
        self.assertIn("Midnight fixed-rate credit, locked until maturity: $40,000.00", self._alerts(vault)[0])

    def test_low_liquidity_alert_flags_missing_liquidity_adapter(self) -> None:
        self.assertIn("No liquidity adapter set", self._alerts(self._vault(1_000))[0])


class TestYvCollateral(MorphoApiTestCase):
    """The unwind check, on a Katana market backed by a Yearn vault."""

    chain = Chain.KATANA
    YV_VAULT = "0x" + "99" * 20
    MARKET = "0x6691cdcadd5d23ac68d2c1cf54dc97ab8242d2a888230de411094480252c2ed3"
    V1_CONFIG = VaultConfig("Yearn V1", VAULT_A, 1, USDC)
    V2_CONFIG = VaultConfig("Yearn V2", VAULT_B, 1, USDC)

    def setUp(self) -> None:
        super().setUp()
        self.api.add_token(self.chain.chain_id, self.YV_VAULT, "yvUSDC", 6)
        self.enterContext(
            patch(
                "protocols.morpho.markets.read_oracle_prices",
                side_effect=lambda _chain, oracles: dict.fromkeys(oracles, PAR),
            )
        )

    def _serve_market(self, positions: list[tuple[int, int]]) -> None:
        """Serve the market with ``(debt, collateral)`` positions in whole USDC."""
        self.api.add_market(
            self.chain.chain_id,
            self.MARKET,
            collateral=self.YV_VAULT,
            borrow=sum(debt for debt, _ in positions) * M,
            positions=[[(debt * M, held * M) for debt, held in positions]],
        )

    def _run(
        self, redeemable_usd: int | None, *, fallback_usd: float = 0, other_markets: tuple[str, ...] = ()
    ) -> tuple[list[Any], str]:
        """Run the unwind check; ``None`` makes the ``maxRedeem`` read fail."""
        client = MagicMock()
        call = client.get_contract.return_value.functions.maxRedeem.return_value.call
        call.side_effect = ValueError("rpc unavailable") if redeemable_usd is None else [redeemable_usd * M]
        failures = FailureLog()
        with (
            patch.object(
                markets, "YV_COLLATERAL_MARKETS_BY_ASSET", {self.chain: {USDC: (*other_markets, self.MARKET)}}
            ),
            patch("protocols.morpho.markets.ChainManager.get_client", return_value=client),
            patch.object(markets, "load_morpho_vault_liquidity_usd", return_value=fallback_usd) as fallback,
            patch.object(markets, "send_alert") as send,
        ):
            markets.check_yv_collateral_liquidity(failures)
        self.assertEqual(fallback.called, redeemable_usd is None and bool(client.get_contract.called))
        self.max_redeem = client.get_contract.return_value.functions.maxRedeem
        return [call.args[0] for call in send.call_args_list], "; ".join(failures.failures)

    def test_enough_redeemable_collateral_is_silent(self) -> None:
        # The 2% shock makes $100k of collateral liquidatable; $125k is required.
        self._serve_market([(85_000, 100_000), (10_000, 100_000)])
        self.assertEqual(self._run(125_000), ([], ""))
        self.assertEqual(self.max_redeem.call_args.args[0], MORPHO_BLUE_BY_CHAIN[self.chain])

    def test_too_little_redeemable_collateral_alerts(self) -> None:
        self._serve_market([(85_000, 100_000), (10_000, 100_000)])
        (alert,), error = self._run(124_000)
        self.assertEqual(error, "")
        self.assertIn("Insufficient USDC unwind liquidity", alert.message)
        self.assertIn("$124,000.00 (redeemable from yvUSDC)", alert.message)
        self.assertIn("Required with buffer: $125,000.00", alert.message)
        self.assertIn(
            f"- [yvUSDC/USDC](https://app.morpho.org/katana/market/{self.MARKET}/): $100,000.00 at risk", alert.message
        )

    def test_failed_redeemable_read_falls_back_to_morpho_vault_liquidity(self) -> None:
        self._serve_market([(85_000, 100_000), (10_000, 100_000)])
        self.assertEqual(self._run(None, fallback_usd=200_000), ([], ""))
        (alert,), _ = self._run(None, fallback_usd=50_000)
        self.assertIn("$50,000.00 (Morpho vaults only, yvUSDC read failed)", alert.message)

    def test_requirement_is_capped_at_the_markets_whole_collateral(self) -> None:
        # $100k at risk needs $125k with the buffer, but Morpho only holds $100k.
        self._serve_market([(85_000, 100_000)])
        self.assertEqual(self._run(100_000), ([], ""))
        self.assertEqual(len(self._run(99_000)[0]), 1)

    def test_small_markets_and_small_risk_are_skipped(self) -> None:
        self._serve_market([(9_999, 10_000)])
        self.assertEqual(self._run(0), ([], ""))
        self.setUp()
        markets.fetch_market_state.cache_clear()
        self._serve_market([(8_500, 9_999), (10_000, 100_000)])
        self.assertEqual(self._run(0), ([], ""))

    def test_failed_positions_are_reported_not_skipped(self) -> None:
        self._serve_market([(85_000, 100_000)])
        self.api.pages[f"/v0/blue/markets/747474:{self.MARKET}/borrow-positions"] = [[]]
        alerts, error = self._run(0)
        self.assertEqual(alerts, [])
        self.assertIn(f"YV collateral market {self.MARKET} on KATANA: MorphoApiError", error)

    def test_failed_market_does_not_stop_the_others_of_its_vault(self) -> None:
        self._serve_market([(85_000, 100_000), (10_000, 100_000)])
        unknown, broken_oracle, broken_positions = MARKET_A, MARKET_B, "0x" + "cd" * 32
        for market_id, oracle in ((broken_oracle, "0xbad"), (broken_positions, "0xgood")):
            self.api.add_market(747474, market_id, collateral=self.YV_VAULT, borrow=20_000 * M)
            self.api.pages["/v0/blue/markets"][0][-1]["oracle_address"] = oracle
        prices = lambda _chain, oracles: {o: ValueError("reverted") if o == "0xbad" else PAR for o in oracles}  # noqa: E731
        with patch("protocols.morpho.markets.read_oracle_prices", side_effect=prices):
            alerts, error = self._run(124_000, other_markets=(unknown, broken_oracle, broken_positions))
        self.assertEqual(len(alerts), 1)
        self.assertEqual(error.count("YV collateral market "), 3)
        for market_id in (unknown, broken_oracle, broken_positions):
            self.assertIn(f"YV collateral market {market_id} on KATANA: MorphoApiError", error)

    def test_alert_goes_to_curation_chat_or_falls_back_to_morpho(self) -> None:
        self._serve_market([(85_000, 100_000)])
        for chat, channel in (("curation_chat_id", CURATION_CHANNEL), ("", PROTOCOL)):
            with self.subTest(chat), patch.dict(os.environ, {"TELEGRAM_CHAT_ID_CURATION": chat}):
                (alert,), _ = self._run(1)
                self.assertEqual(alert.channel, channel)
                # protocol stays morpho so the emergency-withdrawal dispatch hook still fires.
                self.assertEqual(alert.protocol, PROTOCOL)

    def test_redeemable_read_requires_a_configured_morpho_address(self) -> None:
        market = Market(self.MARKET, Chain.BASE, USDC, self.YV_VAULT, "0x0a", 86 * 10**16)
        with self.assertRaisesRegex(MorphoMonitoringError, "No Morpho Blue address"):
            markets.load_redeemable_collateral_usd(Chain.BASE, markets.YvCollateralMarket(market, ASSET, PAR))

    def _fallback(self, **v1: Any) -> float:
        """Liquidity of a V1 vault and a V2 vault that both supply $80k to one market with $100k of cash."""
        chain_id = self.chain.chain_id
        self._healthy_market(MARKET_A, borrow=900_000 * M, supply=1_000_000 * M)
        self.api.add_v2_vault(
            chain_id,
            VAULT_B,
            total=100_000 * M,
            idle=20_000 * M,
            allocations={MARKET_A: 80_000 * M},
            liquidity_market=MARKET_A,
        )
        allocations = {MARKET_A: 80_000 * M}
        self.api.add_v1_vault(chain_id, VAULT_A, total=100_000 * M, withdrawable=0, allocations=allocations, **v1)
        by_version: Mapping[int, dict[str, list[VaultConfig]]] = {
            1: {USDC: [self.V1_CONFIG]},
            2: {USDC: [self.V2_CONFIG]},
        }
        with patch.object(
            markets, "get_collateral_vaults_by_asset", side_effect=lambda _chain, version: by_version[version]
        ):
            return markets.load_morpho_vault_liquidity_usd(self.chain, USDC)

    def test_fallback_counts_shared_market_liquidity_once(self) -> None:
        self.assertEqual(self._fallback(), 120_000)

    def test_fallback_ignores_v1_allocations_outside_the_withdraw_queue(self) -> None:
        self.assertEqual(self._fallback(queued=False), 100_000)

    def test_fallback_raises_instead_of_summing_partial_data(self) -> None:
        with self.assertRaises(MorphoApiError):
            self.api.routes.pop(f"/v0/tokens/747474:{USDC}/price")
            self._fallback()


class TestMorphoConfiguration(unittest.TestCase):
    def test_collateral_markets_have_configured_liquidity_vaults(self) -> None:
        """Every watched collateral asset needs a vault to supply its liquidity group."""
        for chain, markets_by_asset in YV_COLLATERAL_MARKETS_BY_ASSET.items():
            v1_assets = get_collateral_vaults_by_asset(chain, version=1)
            v2_assets = get_collateral_vaults_by_asset(chain, version=2)
            configured_assets = v1_assets.keys() | v2_assets.keys()
            for asset_address in markets_by_asset:
                with self.subTest(chain=chain.name, asset=asset_address):
                    self.assertIn(asset_address.lower(), configured_assets)

    def test_missing_bad_debt_still_scores_the_allocation(self) -> None:
        vault = V2Vault("Example", VAULT_A, Chain.MAINNET, ASSET, 1, 100, market_allocations_usd={MARKET_A: 80})
        configs = MarketConfigs({MARKET_A: Market(MARKET_A, Chain.MAINNET, USDC, WETH, "0x0a", 86 * 10**16)})
        with (
            patch.object(markets_v2, "send_alert") as send,
            patch.object(markets_v2, "format_market_link", return_value="link"),
        ):
            markets_v2.score_market_allocations(vault, configs, {})
            self.assertEqual(len(_messages(send)), 2)
            send.reset_mock()
            markets_v2.score_market_allocations(vault, configs, {MARKET_A: BadDebt(1, 100)})
            self.assertEqual(len(_messages(send)), 3)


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


class TestMidnightRiskLevel(unittest.TestCase):
    LOAN = "0x" + "a1" * 20
    SAFE = "0x" + "b2" * 20
    RISKY = "0x" + "c3" * 20

    def setUp(self) -> None:
        references = {Chain.BASE: {(self.LOAN, self.SAFE): MARKET_A, (self.LOAN, self.RISKY): MARKET_B}}
        levels = {(Chain.BASE, MARKET_A): 1, (Chain.BASE, MARKET_B): 3}
        self.enterContext(patch.object(risk, "MIDNIGHT_REFERENCE_MARKETS", references))
        self.enterContext(patch.dict(risk._MARKET_RISK_LEVELS, levels))

    def _level(self, *collaterals: str, chain: Chain = Chain.BASE) -> int:
        return get_midnight_risk_level(chain, self.LOAN, collaterals)

    def test_credit_takes_the_tier_of_its_collaterals_variable_market(self) -> None:
        self.assertEqual(self._level(self.SAFE), 1)
        self.assertEqual(self._level(self.RISKY), 3)
        # Addresses compare without regard to case.
        self.assertEqual(get_midnight_risk_level(Chain.BASE, self.LOAN.upper(), [self.RISKY.upper()]), 3)

    def test_the_riskiest_collateral_sets_the_tier(self) -> None:
        self.assertEqual(self._level(self.SAFE, self.RISKY), 3)

    def test_the_loan_token_as_collateral_adds_no_risk(self) -> None:
        self.assertEqual(self._level(self.LOAN, self.SAFE), 1)
        self.assertEqual(self._level(self.LOAN), 1)

    def test_a_collateral_without_a_reference_market_is_tier_five(self) -> None:
        self.assertEqual(self._level(self.SAFE, "0x" + "d4" * 20), 5)
        # The same collateral against another loan token, or on another chain, is not listed.
        self.assertEqual(get_midnight_risk_level(Chain.BASE, self.SAFE, [self.RISKY]), 5)
        self.assertEqual(self._level(self.SAFE, chain=Chain.MAINNET), 5)
