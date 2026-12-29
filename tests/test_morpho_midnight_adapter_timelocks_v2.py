"""Behavior tests for on-chain MidnightAdapter timelock monitoring."""

import unittest
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch

from web3 import Web3

from protocols.morpho import governance_v2
from protocols.morpho import midnight_adapter_timelocks_v2 as midnight
from protocols.morpho._alerts import VaultDiff
from protocols.morpho._shared import MorphoV2MonitoringError
from protocols.morpho._vault_data import AdapterKind
from protocols.morpho.governance_v2 import V2GovernanceSnapshot
from protocols.morpho.midnight_adapter_timelocks_v2 import (
    FORCE_REMOVE,
    SET_FORCE_SELLABLE,
    MidnightAdapterState,
    PendingMarketCall,
)
from utils.alert import AlertSeverity
from utils.chains import Chain

ADAPTER = Web3.to_checksum_address("0x" + "77" * 20)
VAULT = Web3.to_checksum_address("0x" + "11" * 20)
MARKET_A = bytes.fromhex("ab" * 32)
MARKET_B = bytes.fromhex("cd" * 32)
MARKET_A_HEX = Web3.to_hex(MARKET_A)
EXECUTABLE_AT = 2_000_000_000
MATURITY = 1_801_234_800  # 2027-01-29
DAY = 86_400
TIMELOCKS = dict.fromkeys(midnight.SELECTORS, 3 * DAY)


def _state(
    pending: list[PendingMarketCall] | None = None,
    *,
    timelocks: dict[str, int] | None = None,
    max_ttm: int = 95 * DAY,
    max_markets: int = 100,
) -> MidnightAdapterState:
    return MidnightAdapterState(
        adapter=ADAPTER,
        timelocks={**TIMELOCKS, **(timelocks or {})},
        max_ttm=max_ttm,
        max_markets=max_markets,
        pending=pending or [],
    )


def _call(function: str = FORCE_REMOVE, net_credit: int = 0, executable_at: int = EXECUTABLE_AT) -> PendingMarketCall:
    return PendingMarketCall(function, MARKET_A_HEX, executable_at, net_credit, MATURITY)


class _Cache:
    """In-memory stand-in for the morpho cache file, which the adapter modules share."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def patches(self) -> Any:
        return (
            patch(
                "protocols.morpho.adapter_timelocks_v2.get_last_value_for_key_from_file",
                side_effect=lambda _f, key: self.values.get(key, 0),
            ),
            patch(
                "protocols.morpho.adapter_timelocks_v2.write_last_value_to_file",
                side_effect=lambda _f, key, value: self.values.__setitem__(key, str(value)),
            ),
        )


class TestMidnightAdapterDiff(unittest.TestCase):
    def setUp(self) -> None:
        self.cache = _Cache()

    def _run(self, state: MidnightAdapterState, now: int = 1_000_000_000) -> VaultDiff:
        diff = VaultDiff()
        read, write = self.cache.patches()
        with (
            read,
            write,
            patch("protocols.morpho.midnight_adapter_timelocks_v2.datetime", wraps=datetime) as fake_datetime,
            patch("protocols.morpho._alerts.datetime") as alerts_datetime,
        ):
            fake_datetime.now.return_value = datetime.fromtimestamp(now)
            alerts_datetime.now.return_value = datetime.fromtimestamp(now)
            midnight.diff_adapter(Chain.BASE, 10_000_000 * 10**6, 6, "USDC", state, diff)
            diff.commit()
        return diff

    def test_pending_force_remove_of_held_credit_is_high_then_reminded_once(self) -> None:
        state = _state([_call(net_credit=2_500_000 * 10**6)])

        first = self._run(state, now=EXECUTABLE_AT - 3 * DAY)
        quiet = self._run(state, now=EXECUTABLE_AT - 2 * DAY)
        reminder = self._run(state, now=EXECUTABLE_AT - 3600)
        after = self._run(state, now=EXECUTABLE_AT - 60)

        self.assertEqual(len(first.alerts), 1)
        alert = first.alerts[0]
        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertTrue(alert.standalone)
        self.assertIn(f"`forceRemove` on market `{MARKET_A_HEX}` (matures 2027-01-29)", alert.body)
        self.assertIn("2.50M USDC (25.00% of vault)", alert.body)
        self.assertIn(f"[{ADAPTER}](", alert.body)
        self.assertIn("the vault writes it off", alert.body)
        self.assertIn("`revoke(data)`", alert.body)
        self.assertEqual(quiet.alerts, [])
        self.assertEqual(len(reminder.alerts), 1)
        self.assertIn("Reminder", reminder.alerts[0].body)
        self.assertEqual(after.alerts, [])

    def test_pending_force_sellable_of_held_credit_is_high_and_says_what_it_allows(self) -> None:
        diff = self._run(_state([_call(SET_FORCE_SELLABLE, net_credit=10**9)]))

        (alert,) = diff.alerts
        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertIn("`setForceSellable` on market", alert.body)
        self.assertIn("can be sold at a loss at once", alert.body)
        self.assertIn("Anyone can execute the call once its timelock expires", alert.body)

    def test_both_calls_on_one_market_alert_separately(self) -> None:
        state = _state([_call(FORCE_REMOVE, net_credit=10**9), _call(SET_FORCE_SELLABLE, net_credit=10**9)])

        first = self._run(state)
        again = self._run(state)

        self.assertEqual([a.severity for a in first.alerts], [AlertSeverity.HIGH, AlertSeverity.HIGH])
        self.assertEqual(again.alerts, [])

    def test_pending_call_without_credit_is_low(self) -> None:
        diff = self._run(_state([_call(net_credit=0)]))

        self.assertEqual([a.severity for a in diff.alerts], [AlertSeverity.LOW])
        self.assertFalse(diff.alerts[0].standalone)
        self.assertIn("with no credit in it", diff.alerts[0].body)

    def test_pending_call_escalates_when_credit_arrives(self) -> None:
        first = self._run(_state([_call(net_credit=0)]), now=EXECUTABLE_AT - 3 * DAY)
        escalated = self._run(_state([_call(net_credit=10**12)]), now=EXECUTABLE_AT - 2 * DAY)
        repeat = self._run(_state([_call(net_credit=10**12)]), now=EXECUTABLE_AT - 2 * DAY + 60)

        self.assertEqual([a.severity for a in first.alerts], [AlertSeverity.LOW])
        self.assertEqual([a.severity for a in escalated.alerts], [AlertSeverity.HIGH])
        self.assertNotIn("Reminder", escalated.alerts[0].body)
        self.assertEqual(repeat.alerts, [])

    def test_resolved_call_reports_executed_or_revoked_and_clears_its_cursor(self) -> None:
        self._run(_state([_call(net_credit=5)]), now=EXECUTABLE_AT - 3 * DAY)
        executed = self._run(_state(), now=EXECUTABLE_AT + 60)

        (alert,) = executed.alerts
        self.assertEqual(alert.severity, AlertSeverity.LOW)
        self.assertIn(f"Pending `forceRemove` on market `{MARKET_A_HEX}`", alert.body)
        self.assertIn("was executed", alert.body)
        # A re-submit with the same executableAt alerts again, and one that disappears early was revoked.
        again = self._run(_state([_call(net_credit=5)]), now=EXECUTABLE_AT - 3 * DAY)
        revoked = self._run(_state(), now=EXECUTABLE_AT - 2 * DAY)
        self.assertEqual(again.alerts[0].severity, AlertSeverity.HIGH)
        self.assertIn("was revoked", revoked.alerts[0].body)

    def test_timelocks_seed_silently_then_alert_medium_on_a_decrease(self) -> None:
        seed = self._run(_state())
        increase = self._run(_state(timelocks={FORCE_REMOVE: 7 * DAY}))
        decrease = self._run(_state(timelocks={FORCE_REMOVE: 0}))

        self.assertEqual(seed.alerts, [])
        self.assertEqual(increase.alerts, [])
        (alert,) = decrease.alerts
        self.assertEqual(alert.severity, AlertSeverity.MEDIUM)
        self.assertIn("`forceRemove` timelock decreased: 7d → 0s", alert.body)

    def test_each_function_has_its_own_timelock_cursor(self) -> None:
        self._run(_state())
        diff = self._run(_state(timelocks={SET_FORCE_SELLABLE: DAY, midnight.INCREASE_MAX_TTM: DAY}))

        self.assertEqual(len(diff.alerts), 2)
        self.assertIn("`setForceSellable` timelock decreased", diff.alerts[0].body)
        self.assertIn("`increaseMaxTtm` timelock decreased", diff.alerts[1].body)

    def test_limits_seed_silently_then_alert_medium_on_an_increase(self) -> None:
        seed = self._run(_state())
        lowered = self._run(_state(max_ttm=30 * DAY, max_markets=10))
        raised = self._run(_state(max_ttm=180 * DAY, max_markets=20))
        unchanged = self._run(_state(max_ttm=180 * DAY, max_markets=20))

        self.assertEqual(seed.alerts, [])
        # Tightening a limit is not a risk.
        self.assertEqual(lowered.alerts, [])
        self.assertEqual([a.severity for a in raised.alerts], [AlertSeverity.MEDIUM, AlertSeverity.MEDIUM])
        self.assertIn("`maxTtm` increased, the longest time to maturity it may buy: 30d → 180d", raised.alerts[0].body)
        self.assertIn("`maxMarkets` increased, the number of markets it may hold: 10 → 20", raised.alerts[1].body)
        self.assertEqual(unchanged.alerts, [])


class _FakeBatch:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def add(self, call: Any) -> None:
        self.calls.append(call)


class _FakeClient:
    """Minimal batching client whose contract calls only resolve inside a batch context.

    Only the listed functions exist, so ``get_logs`` or any other read fails the test.
    """

    def __init__(self, values: dict[tuple[str, Any], Any]) -> None:
        self.values = values
        self.in_batch = False
        self.read: list[tuple[str, Any]] = []
        names = ("marketIdsLength", "maxTtm", "maxMarkets", "timelock", "marketIds", "executableAt", "marketData")
        functions = MagicMock(spec=list(names))
        for name in names:
            setattr(functions, name, self._bound(name))
        self.eth = MagicMock(spec=["contract"])
        self.eth.contract.return_value = MagicMock(functions=functions, address=ADAPTER)

    def _bound(self, name: str) -> Any:
        def bind(*args: Any) -> Any:
            def call(**_kwargs: Any) -> Any:
                if not self.in_batch:
                    raise AssertionError(f"{name}.call() ran outside a batch context")
                key = (name, args[0] if args else None)
                self.read.append(key)
                return self.values[key]

            return MagicMock(call=call)

        return bind

    @contextmanager
    def batch_requests(self) -> Generator[_FakeBatch]:
        self.in_batch = True
        try:
            yield _FakeBatch()
        finally:
            self.in_batch = False

    def execute_batch(self, batch: _FakeBatch) -> list[Any]:
        return batch.calls


def _values(held: list[bytes], executable_at: dict[tuple[str, bytes], int], credit: dict[bytes, int]) -> dict:
    values: dict[tuple[str, Any], Any] = {
        ("marketIdsLength", None): len(held),
        ("maxTtm", None): 95 * DAY,
        ("maxMarkets", None): 100,
    }
    for function, selector in midnight.SELECTORS.items():
        values[("timelock", selector)] = 3 * DAY if function != midnight.INCREASE_MAX_MARKETS else DAY
    for index, market in enumerate(held):
        values[("marketIds", index)] = market
    for market in (MARKET_A, MARKET_B):
        for function in midnight.MARKET_FUNCTIONS:
            at = executable_at.get((function, market), 0)
            values[("executableAt", midnight.market_calldata(function, market))] = at
        # netCredit, netRate, maturity, index, forceSellable, forceRemoved, minNetForceSellPrice
        values[("marketData", market)] = (credit.get(market, 0), 0, MATURITY, 0, False, False, 0)
    return values


class TestLoadMidnightAdapterState(unittest.TestCase):
    def test_reads_timelocks_limits_and_canonical_pending_calls(self) -> None:
        pending = {(FORCE_REMOVE, MARKET_A): EXECUTABLE_AT, (SET_FORCE_SELLABLE, MARKET_B): EXECUTABLE_AT + 1}
        client = _FakeClient(_values([MARKET_A, MARKET_B], pending, {MARKET_A: 7 * 10**9, MARKET_B: 3}))

        state = midnight.load_adapter_state(client, ADAPTER, block_number=1)

        self.assertEqual(state.adapter, ADAPTER)
        self.assertEqual(state.timelocks, {**TIMELOCKS, midnight.INCREASE_MAX_MARKETS: DAY})
        self.assertEqual((state.max_ttm, state.max_markets), (95 * DAY, 100))
        self.assertEqual(
            state.pending,
            [
                PendingMarketCall(FORCE_REMOVE, MARKET_A_HEX, EXECUTABLE_AT, 7 * 10**9, MATURITY),
                PendingMarketCall(SET_FORCE_SELLABLE, Web3.to_hex(MARKET_B), EXECUTABLE_AT + 1, 3, MATURITY),
            ],
        )

    def test_credit_is_read_only_for_markets_with_a_pending_call(self) -> None:
        client = _FakeClient(_values([MARKET_A, MARKET_B], {(FORCE_REMOVE, MARKET_B): EXECUTABLE_AT}, {}))

        midnight.load_adapter_state(client, ADAPTER, block_number=1)

        self.assertEqual([key for key in client.read if key[0] == "marketData"], [("marketData", MARKET_B)])

    def test_adapter_without_markets_reads_no_pending_call(self) -> None:
        client = _FakeClient(_values([], {}, {}))

        state = midnight.load_adapter_state(client, ADAPTER, block_number=1)

        self.assertEqual(state.pending, [])
        self.assertFalse([key for key in client.read if key[0] in ("executableAt", "marketData")])

    def test_market_calldata_matches_abi_encoding(self) -> None:
        for function in midnight.MARKET_FUNCTIONS:
            self.assertEqual(
                midnight.market_calldata(function, MARKET_A),
                bytes(Web3.keccak(text=f"{function}(bytes32)")[:4]) + MARKET_A,
            )

    def test_no_adapters_needs_no_client(self) -> None:
        with patch.object(midnight.ChainManager, "get_client", side_effect=AssertionError("no RPC read expected")):
            self.assertEqual(midnight.load_adapter_states(Chain.BASE, []), [])


class TestGovernanceWiring(unittest.TestCase):
    """The daily governance job reads Midnight adapters apart from the market adapters."""

    def _snapshot(self) -> V2GovernanceSnapshot:
        snapshot = V2GovernanceSnapshot(name="Example", address=VAULT, chain=Chain.BASE)
        market_adapter = Web3.to_checksum_address("0x" + "33" * 20)
        snapshot.adapter_kinds = {market_adapter: AdapterKind.MARKET_V1_V2, ADAPTER: AdapterKind.MIDNIGHT}
        return snapshot

    def test_snapshot_lists_midnight_adapters_apart_from_market_adapters(self) -> None:
        snapshot = self._snapshot()

        self.assertEqual(snapshot.midnight_adapters, [ADAPTER])
        self.assertNotIn(ADAPTER, snapshot.market_v1_adapters)

    def test_diff_and_alert_sends_a_midnight_adapter_finding_with_the_vaults_asset(self) -> None:
        snapshot = self._snapshot()
        snapshot.asset_symbol, snapshot.asset_decimals, snapshot.total_assets = "USDC", 6, 10_000_000 * 10**6
        # Unverified pending operations are not diffed, which keeps this to the adapter.
        snapshot.pending_error = "not read in this test"
        state = _state([_call(net_credit=2_500_000 * 10**6)])
        cache: dict[str, str] = {}
        sent: list[Any] = []
        read = lambda _f, key: cache.get(key, 0)  # noqa: E731
        write = lambda _f, key, value: cache.__setitem__(key, str(value))  # noqa: E731
        with (
            patch("protocols.morpho.governance_v2.get_last_value_for_key_from_file", side_effect=read),
            patch("protocols.morpho.governance_v2.write_last_value_to_file", side_effect=write),
            patch("protocols.morpho.adapter_timelocks_v2.get_last_value_for_key_from_file", side_effect=read),
            patch("protocols.morpho.adapter_timelocks_v2.write_last_value_to_file", side_effect=write),
            patch("protocols.morpho.governance_v2.record_daily_findings"),
            patch("protocols.morpho._alerts.send_alert", side_effect=sent.append),
        ):
            governance_v2.diff_and_alert(snapshot, [], [state])
            governance_v2.diff_and_alert(snapshot, [], [state])

        # One HIGH message for the pending call; the second run finds it already alerted.
        losses = [alert for alert in sent if "`forceRemove` on market" in alert.message]
        self.assertEqual(len(losses), 1)
        self.assertEqual(losses[0].severity, AlertSeverity.HIGH)
        self.assertIn("2.50M USDC (25.00% of vault)", losses[0].message)

    def _main(self, midnight_load: Any) -> tuple[list[Any], str]:
        diffed: list[Any] = []
        error = ""
        with (
            patch(
                "protocols.morpho.governance_v2.fetch_governance_snapshots",
                return_value={Chain.BASE: [self._snapshot()]},
            ),
            patch("protocols.morpho.governance_v2.adapter_timelocks_v2.load_adapter_states", return_value=[]),
            patch("protocols.morpho.governance_v2.midnight_adapter_timelocks_v2.load_adapter_states", midnight_load),
            patch(
                "protocols.morpho.governance_v2.diff_and_alert",
                side_effect=lambda vault, states, midnight_states: diffed.append((states, midnight_states)),
            ),
        ):
            try:
                governance_v2.main()
            except MorphoV2MonitoringError as e:
                error = str(e)
        return diffed, error

    def test_main_reads_the_vaults_midnight_adapters_and_diffs_them(self) -> None:
        state = _state()
        load = MagicMock(return_value=[state])

        diffed, error = self._main(load)

        load.assert_called_once_with(Chain.BASE, [ADAPTER])
        self.assertEqual((diffed, error), ([([], [state])], ""))

    def test_failed_midnight_read_still_runs_the_other_diffs_and_fails_the_job(self) -> None:
        load = MagicMock(side_effect=ValueError("No providers found for chain BASE"))

        diffed, error = self._main(load)

        # The Midnight diff is skipped, so its cache is left untouched.
        self.assertEqual(diffed, [([], None)])
        self.assertIn("Example Midnight adapters on BASE: ValueError", error)


if __name__ == "__main__":
    unittest.main()
