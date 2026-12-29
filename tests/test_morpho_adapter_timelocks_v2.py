"""Behavior tests for on-chain MorphoMarketV1AdapterV2 timelock monitoring."""

import unittest
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch

from web3 import Web3

from protocols.morpho import adapter_timelocks_v2 as adapters
from protocols.morpho._alerts import VaultDiff
from protocols.morpho.adapter_timelocks_v2 import AdapterTimelockState, PendingBurn
from utils.alert import AlertSeverity
from utils.chains import Chain

ADAPTER = Web3.to_checksum_address("0x" + "22" * 20)
MORPHO = Web3.to_checksum_address("0x" + "33" * 20)
MARKET_A = bytes.fromhex("ab" * 32)
MARKET_B = bytes.fromhex("cd" * 32)
MARKET_A_HEX = Web3.to_hex(MARKET_A)
EXECUTABLE_AT = 2_000_000_000
METADATA = {"name": "WETH/USDC", "loan_symbol": "USDC", "loan_decimals": 6, "lltv": 860000000000000000}


def _state(
    burns: list[PendingBurn] | None = None, burn_timelock: int = 3 * 86400, *, ended_with_shares: int | None = None
) -> AdapterTimelockState:
    """An adapter's state; ``ended_with_shares`` reports the burn on ``MARKET_A`` as no longer queued."""
    settled: dict[str, int] = {} if ended_with_shares is None else {MARKET_A_HEX: ended_with_shares}
    return AdapterTimelockState(
        adapter=ADAPTER, burn_timelock=burn_timelock, pending_burns=burns or [], settled_burns=settled
    )


def _burn(shares: int, assets: int = 0, executable_at: int = EXECUTABLE_AT) -> PendingBurn:
    return PendingBurn(market_id=MARKET_A_HEX, executable_at=executable_at, shares=shares, assets=assets)


class _Cache:
    """In-memory stand-in for the morpho cache file."""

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


class TestAdapterDiff(unittest.TestCase):
    def setUp(self) -> None:
        self.cache = _Cache()

    def _run(self, state: AdapterTimelockState, now: int = 1_000_000_000) -> VaultDiff:
        diff = VaultDiff()
        read, write = self.cache.patches()
        with (
            read,
            write,
            patch("protocols.morpho.adapter_timelocks_v2.fetch_market_metadata", return_value=METADATA),
            patch("protocols.morpho.adapter_timelocks_v2.datetime") as fake_datetime,
            patch("protocols.morpho._alerts.datetime") as alerts_datetime,
        ):
            fake_datetime.now.return_value = datetime.fromtimestamp(now)
            alerts_datetime.now.return_value = datetime.fromtimestamp(now)
            adapters.diff_adapter(Chain.MAINNET, 10_000_000 * 10**6, state, diff)
            diff.commit()
        return diff

    def test_pending_burn_with_shares_is_high_then_reminded_once(self) -> None:
        state = _state([_burn(shares=10**12, assets=2_500_000 * 10**6)])

        first = self._run(state, now=EXECUTABLE_AT - 3 * 86400)
        quiet = self._run(state, now=EXECUTABLE_AT - 2 * 86400)
        reminder = self._run(state, now=EXECUTABLE_AT - 3600)
        after = self._run(state, now=EXECUTABLE_AT - 60)

        self.assertEqual(len(first.alerts), 1)
        alert = first.alerts[0]
        self.assertEqual(alert.severity, AlertSeverity.HIGH)
        self.assertTrue(alert.standalone)
        self.assertIn("`burnShares` on market [WETH/USDC]", alert.body)
        self.assertIn("2.50M USDC (25.00% of vault)", alert.body)
        self.assertIn(f"[{ADAPTER}](", alert.body)
        self.assertEqual(quiet.alerts, [])
        self.assertEqual(len(reminder.alerts), 1)
        self.assertIn("Reminder", reminder.alerts[0].body)
        self.assertEqual(after.alerts, [])

    def test_shares_worth_zero_assets_are_still_a_loss(self) -> None:
        """The loss alert follows shares, so a stale/zero valuation can't downgrade a real burn."""
        diff = self._run(_state([_burn(shares=1, assets=0)]))

        self.assertEqual(diff.alerts[0].severity, AlertSeverity.HIGH)

    def test_pending_burn_without_shares_is_low(self) -> None:
        diff = self._run(_state([_burn(shares=0)]))

        self.assertEqual([a.severity for a in diff.alerts], [AlertSeverity.LOW])
        self.assertFalse(diff.alerts[0].standalone)

    def test_pending_burn_escalates_when_shares_go_from_zero_to_positive(self) -> None:
        """A burn first seen without shares must escalate as soon as the adapter holds shares,
        not wait for the reminder window (PR #436 review)."""
        first = self._run(_state([_burn(shares=0)]), now=EXECUTABLE_AT - 3 * 86400)
        escalated = self._run(_state([_burn(shares=10**12, assets=2_500_000 * 10**6)]), now=EXECUTABLE_AT - 2 * 86400)
        repeat = self._run(_state([_burn(shares=10**12, assets=2_500_000 * 10**6)]), now=EXECUTABLE_AT - 2 * 86400 + 60)
        reminder = self._run(_state([_burn(shares=10**12, assets=2_500_000 * 10**6)]), now=EXECUTABLE_AT - 3600)

        self.assertEqual([a.severity for a in first.alerts], [AlertSeverity.LOW])
        self.assertEqual(len(escalated.alerts), 1)
        self.assertEqual(escalated.alerts[0].severity, AlertSeverity.HIGH)
        self.assertTrue(escalated.alerts[0].standalone)
        self.assertNotIn("Reminder", escalated.alerts[0].body)
        self.assertEqual(repeat.alerts, [])
        self.assertEqual(len(reminder.alerts), 1)
        self.assertIn("Reminder", reminder.alerts[0].body)

    def test_resolved_burn_reports_executed_and_clears_its_cursor(self) -> None:
        self._run(_state([_burn(shares=5)]), now=EXECUTABLE_AT - 86400 * 3)
        diff = self._run(_state(ended_with_shares=0), now=EXECUTABLE_AT + 60)
        quiet = self._run(_state(), now=EXECUTABLE_AT + 120)

        self.assertEqual(len(diff.alerts), 1)
        self.assertEqual(diff.alerts[0].severity, AlertSeverity.LOW)
        self.assertIn("✅ Executed, or revoked after the position was withdrawn", diff.alerts[0].body)
        self.assertIn(f"pending `burnShares` on market [{MARKET_A_HEX}](", diff.alerts[0].body)
        self.assertEqual(quiet.alerts, [])
        # A re-submit with the same executableAt alerts again.
        again = self._run(_state([_burn(shares=5)]), now=EXECUTABLE_AT - 86400 * 3)
        self.assertEqual(again.alerts[0].severity, AlertSeverity.HIGH)

    def test_burn_that_ends_before_it_could_run_was_revoked(self) -> None:
        # Whatever the shares: the burn could not execute yet.
        for shares in (0, 5):
            with self.subTest(shares=shares):
                self.cache = _Cache()
                self._run(_state([_burn(shares=5)]), now=EXECUTABLE_AT - 86400 * 3)
                diff = self._run(_state(ended_with_shares=shares), now=EXECUTABLE_AT - 86400)

                self.assertIn("🛑 Revoked before it could run", diff.alerts[0].body)

    def test_burn_that_ends_late_with_shares_left_is_not_called_executed(self) -> None:
        # An executed burn zeroes the shares, so these were kept: revoked after the deadline.
        self._run(_state([_burn(shares=5)]), now=EXECUTABLE_AT - 86400 * 3)
        diff = self._run(_state(ended_with_shares=5), now=EXECUTABLE_AT + 86400)

        self.assertIn("🛑 Revoked, or executed and supplied again since", diff.alerts[0].body)
        self.assertNotIn("✅", diff.alerts[0].body)

    def test_burn_that_was_not_read_is_never_reported_as_resolved(self) -> None:
        # The adapter no longer lists the market, and the burn was not read either.
        self._run(_state([_burn(shares=5)]), now=EXECUTABLE_AT - 86400 * 3)
        with self.assertLogs("morpho.adapter_timelocks_v2", level="WARNING") as logs:
            before = self._run(_state(), now=EXECUTABLE_AT - 86400 * 2)
            after = self._run(_state(), now=EXECUTABLE_AT + 86400)

        self.assertEqual((before.alerts, after.alerts), ([], []))
        self.assertIn("were not read and stay tracked", logs.output[0])
        # It is still tracked, with its cursors, so the loader keeps reading it.
        self.assertEqual(self._tracked(), [MARKET_A])
        resolved = self._run(_state(ended_with_shares=0), now=EXECUTABLE_AT + 86400 * 2)
        self.assertEqual(len(resolved.alerts), 1)
        self.assertEqual(self._tracked(), [])

    def test_burn_stays_pending_and_silent_while_the_market_is_not_listed(self) -> None:
        held = _state([_burn(shares=10**12, assets=2_500_000 * 10**6)])
        # The vault's allocation fell to zero: the market left marketIds, the burn is still queued.
        empty = _state([_burn(shares=0)])

        first = self._run(held, now=EXECUTABLE_AT - 3 * 86400)
        emptied = self._run(empty, now=EXECUTABLE_AT - 2 * 86400 - 3600)
        back = self._run(held, now=EXECUTABLE_AT - 2 * 86400)
        reminder = self._run(held, now=EXECUTABLE_AT - 3600)

        self.assertEqual([a.severity for a in first.alerts], [AlertSeverity.HIGH])
        self.assertEqual(emptied.alerts, [])
        self.assertEqual(back.alerts, [])
        # Its reminder was kept too.
        self.assertEqual(len(reminder.alerts), 1)
        self.assertIn("Reminder", reminder.alerts[0].body)

    def test_unreadable_cached_burn_is_dropped_without_an_alert(self) -> None:
        key = adapters._key(ADAPTER, "pending_burns", adapters.PENDING_BURN_INDEX_TYPE)
        self.cache.values[key] = "0x1234,nothex"

        with self.assertLogs("morpho.adapter_timelocks_v2", level="WARNING"):
            self.assertEqual(self._tracked(), [])
        diff = self._run(_state())

        self.assertEqual(diff.alerts, [])
        self.assertEqual(self.cache.values[key], "")

    def _tracked(self) -> list[bytes]:
        """Return the markets whose burn the loader would keep reading, from the cache."""
        read, write = self.cache.patches()
        with read, write:
            return adapters.tracked_burns(ADAPTER)

    def test_burn_timelock_seeds_silently_then_alerts_medium_on_decrease(self) -> None:
        seed = self._run(_state(burn_timelock=3 * 86400))
        increase = self._run(_state(burn_timelock=7 * 86400))
        decrease = self._run(_state(burn_timelock=0))

        self.assertEqual(seed.alerts, [])
        self.assertEqual(increase.alerts, [])
        self.assertEqual(len(decrease.alerts), 1)
        self.assertEqual(decrease.alerts[0].severity, AlertSeverity.MEDIUM)
        self.assertIn("7d → 0s", decrease.alerts[0].body)


class _FakeBatch:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def add(self, call: Any) -> None:
        self.calls.append(call)


class _FakeClient:
    """Minimal batching client whose contract calls only resolve inside a batch context.

    Mirrors web3's batching: a ``.call()`` made before entering ``batch_requests()``
    would run eagerly, so the fake rejects it. Only the listed functions exist, so
    a call to ``expectedSupplyAssets`` (IRM-dependent, may revert) or ``get_logs``
    fails the test.
    """

    def __init__(self, values: dict[tuple[str, Any], Any]) -> None:
        self.values = values
        self.in_batch = False
        self.read: list[tuple[str, Any]] = []
        names = ("marketIdsLength", "timelock", "morpho", "marketIds", "executableAt", "supplyShares")
        functions = MagicMock(spec=list(names))
        for name in names:
            setattr(functions, name, self._bound(name))
        blue_functions = MagicMock(spec=["market"])
        blue_functions.market = self._bound("market")
        adapter = MagicMock(functions=functions, address=ADAPTER)
        blue = MagicMock(functions=blue_functions)
        self.eth = MagicMock(spec=["contract"])
        self.eth.contract.side_effect = lambda address, abi: adapter if address == ADAPTER else blue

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


def _values(held: list[bytes], executable_at: dict[bytes, int], adapter_shares: dict[bytes, int]) -> dict:
    values: dict[tuple[str, Any], Any] = {
        ("marketIdsLength", None): len(held),
        ("timelock", adapters.BURN_SHARES_SELECTOR): 259200,
        ("morpho", None): MORPHO,
    }
    for index, market in enumerate(held):
        values[("marketIds", index)] = market
    for market in (MARKET_A, MARKET_B):
        values[("executableAt", adapters.burn_shares_calldata(market))] = executable_at.get(market, 0)
        values[("supplyShares", market)] = adapter_shares.get(market, 0)
        values[("market", market)] = (2 * 10**6, 2 * 10**12, 0, 0, 0, 0)
    return values


class TestLoadAdapterState(unittest.TestCase):
    def setUp(self) -> None:
        self.cache = _Cache()

    def _load(self, client: _FakeClient, tracked: list[bytes] | None = None) -> AdapterTimelockState:
        read, write = self.cache.patches()
        with read, write:
            return adapters.load_adapter_state(client, ADAPTER, 1, tracked or [])

    def test_reads_canonical_pending_burns_and_values_only_those(self) -> None:
        client = _FakeClient(
            _values([MARKET_A, MARKET_B], {MARKET_A: EXECUTABLE_AT}, {MARKET_A: 2 * 10**12, MARKET_B: 2 * 10**12})
        )

        state = self._load(client)

        self.assertEqual(state.burn_timelock, 259200)
        self.assertEqual(state.pending_burns, [PendingBurn(MARKET_A_HEX, EXECUTABLE_AT, 2 * 10**12, 2_000_000)])

    def test_no_pending_burn_needs_no_valuation_calls(self) -> None:
        values = _values([MARKET_A], {}, {})
        del values[("morpho", None)]
        client = _FakeClient(values)

        state = self._load(client)

        self.assertEqual(state.pending_burns, [])

    def test_tracked_burn_is_still_read_after_the_adapter_drops_its_market(self) -> None:
        # MARKET_A's allocation fell to zero, so marketIds no longer lists it; its burn is still queued.
        client = _FakeClient(_values([MARKET_B], {MARKET_A: EXECUTABLE_AT}, {MARKET_B: 2 * 10**12}))

        state = self._load(client, [MARKET_A])

        self.assertEqual(state.pending_burns, [PendingBurn(MARKET_A_HEX, EXECUTABLE_AT, 0, 0)])
        self.assertEqual(state.settled_burns, {})

    def test_tracked_burn_that_ended_reports_the_shares_left(self) -> None:
        values = _values([MARKET_B], {}, {MARKET_A: 0, MARKET_B: 7})
        # Nothing is pending, so nothing is valued.
        del values[("morpho", None)]
        client = _FakeClient(values)

        state = self._load(client, [MARKET_A, MARKET_B])

        self.assertEqual(state.pending_burns, [])
        self.assertEqual(state.settled_burns, {MARKET_A_HEX: 0, Web3.to_hex(MARKET_B): 7})

    def test_tracked_burn_on_a_listed_market_is_read_once(self) -> None:
        client = _FakeClient(_values([MARKET_A], {MARKET_A: EXECUTABLE_AT}, {MARKET_A: 2 * 10**12}))

        state = self._load(client, [MARKET_A])

        self.assertEqual(client.read.count(("executableAt", adapters.burn_shares_calldata(MARKET_A))), 1)
        self.assertEqual(state.pending_burns, [PendingBurn(MARKET_A_HEX, EXECUTABLE_AT, 2 * 10**12, 2_000_000)])

    def test_untracked_market_the_adapter_does_not_list_is_not_read(self) -> None:
        client = _FakeClient(_values([MARKET_A], {MARKET_B: EXECUTABLE_AT}, {}))

        state = self._load(client)

        self.assertEqual((state.pending_burns, state.settled_burns), ([], {}))
        self.assertNotIn(("executableAt", adapters.burn_shares_calldata(MARKET_B)), client.read)

    def test_burn_shares_calldata_matches_abi_encoding(self) -> None:
        self.assertEqual(
            adapters.burn_shares_calldata(MARKET_A),
            bytes(Web3.keccak(text="burnShares(bytes32)")[:4]) + MARKET_A,
        )


class TestPendingBurnAcrossRuns(unittest.TestCase):
    """Runs of the loader and the diff over one cache, as the daily job chains them."""

    DAY = 86400

    def setUp(self) -> None:
        self.cache = _Cache()

    def _run(self, values: dict, now: int) -> list[Any]:
        client = _FakeClient(values)
        client.eth.block_number = 1
        diff = VaultDiff()
        read, write = self.cache.patches()
        with (
            read,
            write,
            patch.object(adapters.ChainManager, "get_client", return_value=client),
            patch("protocols.morpho.adapter_timelocks_v2.fetch_market_metadata", return_value=METADATA),
            patch("protocols.morpho.adapter_timelocks_v2.datetime") as fake_datetime,
            patch("protocols.morpho._alerts.datetime") as alerts_datetime,
        ):
            fake_datetime.now.return_value = datetime.fromtimestamp(now)
            alerts_datetime.now.return_value = datetime.fromtimestamp(now)
            (state,) = adapters.load_adapter_states(Chain.MAINNET, [ADAPTER])
            adapters.diff_adapter(Chain.MAINNET, 10_000_000 * 10**6, state, diff)
            diff.commit()
        return diff.alerts

    def test_burn_survives_the_allocation_falling_to_zero_and_coming_back(self) -> None:
        queued = {MARKET_A: EXECUTABLE_AT}
        held = _values([MARKET_A], queued, {MARKET_A: 2 * 10**12})
        # With no allocation left the adapter drops MARKET_A from marketIds; the burn stays queued.
        emptied = _values([], queued, {})

        submitted = self._run(held, now=EXECUTABLE_AT - 3 * self.DAY)
        while_empty = self._run(emptied, now=EXECUTABLE_AT - 2 * self.DAY - 3600)
        allocation_back = self._run(held, now=EXECUTABLE_AT - 2 * self.DAY)

        executed = self._run(_values([MARKET_A], {}, {}), now=EXECUTABLE_AT + 60)
        afterwards = self._run(_values([MARKET_A], {}, {}), now=EXECUTABLE_AT + self.DAY)

        self.assertEqual([a.severity for a in submitted], [AlertSeverity.HIGH])
        self.assertEqual(while_empty, [])  # not "revoked": it is still pending
        self.assertEqual(allocation_back, [])  # not a second "submitted"
        self.assertEqual(len(executed), 1)
        self.assertIn("✅ Executed, or revoked after the position was withdrawn", executed[0].body)
        self.assertEqual(afterwards, [])

    def test_revocation_is_reported_once_it_is_read_on_chain(self) -> None:
        shares = {MARKET_A: 2 * 10**12}

        self._run(_values([MARKET_A], {MARKET_A: EXECUTABLE_AT}, shares), now=EXECUTABLE_AT - 3 * self.DAY)
        revoked = self._run(_values([MARKET_A], {}, shares), now=EXECUTABLE_AT - 2 * self.DAY)

        self.assertEqual(len(revoked), 1)
        self.assertIn("🛑 Revoked before it could run", revoked[0].body)


if __name__ == "__main__":
    unittest.main()
