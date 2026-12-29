"""Tests for the Yearn keeper bot gas monitor."""

import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest
from web3 import Web3

from protocols.yearn import alert_large_flows
from protocols.yearn import check_keeper_gas as monitor
from protocols.yearn.keeper_bots import KEEPER_BOTS
from utils import alert_reminder
from utils.alert import Alert, AlertSeverity
from utils.chains import Chain

BOT, SECOND_BOT = KEEPER_BOTS
ETH = 10**18
HOUR = 3600


class FakeBatch:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client
        self.calls: list[object] = []

    def __enter__(self) -> "FakeBatch":
        self.client.in_batch = True
        return self

    def __exit__(self, *_args: object) -> None:
        self.client.in_batch = False

    def add(self, call: object) -> None:
        self.calls.append(call)


class FakeClient:
    """Resolves calls eagerly and asserts each one is built inside a batch, as web3 requires."""

    def __init__(self) -> None:
        self.in_batch = False
        self.down = False
        self.batches = 0
        self.balances = dict.fromkeys(KEEPER_BOTS, ETH)
        self.unauthorized: set[str] = set()
        self.eth = SimpleNamespace(get_balance=lambda address: self._batched(self.balances[address]))

    def _batched(self, value: object) -> object:
        assert self.in_batch
        return value

    def get_contract(self, address: str, _abi: list) -> SimpleNamespace:
        assert address == monitor.TKS_RELAYER_MULTICALL
        return SimpleNamespace(
            functions=SimpleNamespace(keepers=lambda bot: self._batched(bot not in self.unauthorized))
        )

    def batch_requests(self) -> FakeBatch:
        return FakeBatch(self)

    def execute_batch(self, batch: FakeBatch) -> list[object]:
        if self.down:
            raise ConnectionError("rpc down")
        self.batches += 1
        return batch.calls


class Harness:
    """Fake chains, a movable clock and every alert sent, over the real per-test cache."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.now = 1_800_000_000
        self.delivered = True
        self.sent: list[Alert] = []
        self.clients = {chain: FakeClient() for chain in monitor.monitored_chains()}
        self.prices = {monitor.ETH_PRICE_KEY: Decimal("2000")}
        monkeypatch.setattr("time.time", lambda: self.now)
        monkeypatch.setattr(monitor.ChainManager, "get_client", lambda chain: self.clients[chain])
        monkeypatch.setattr(monitor, "fetch_prices", lambda _keys: self.prices)
        monkeypatch.setattr(monitor, "send_alert", self.send)
        monkeypatch.setattr(alert_reminder, "send_alert", self.send)

    def send(self, alert: Alert) -> bool:
        if self.delivered:
            self.sent.append(alert)
        return self.delivered

    def run(self, *args: str) -> None:
        self.monkeypatch.setattr(sys, "argv", ["check_keeper_gas.py", *args])
        monitor.main()


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


def test_bot_list_is_checksummed_and_shared_with_large_flows() -> None:
    assert all(address == Web3.to_checksum_address(address) for address in KEEPER_BOTS)
    assert {address.lower() for address in KEEPER_BOTS} == alert_large_flows.IGNORED_FROM_ADDRESSES


def test_funded_bots_send_nothing_and_use_one_batch_per_chain(harness: Harness) -> None:
    harness.run()

    assert harness.sent == []
    assert set(harness.clients) == {Chain.MAINNET, Chain.BASE, Chain.ARBITRUM, Chain.KATANA}
    assert [client.batches for client in harness.clients.values()] == [1, 1, 1, 1]
    assert monitor.bots_on(Chain.BASE) == [BOT]


@pytest.mark.parametrize(("chain", "minimum_wei"), [(Chain.MAINNET, ETH // 200), (Chain.KATANA, ETH // 1000)])
def test_low_gas_uses_ten_dollars_on_mainnet_and_two_on_l2(harness: Harness, chain: Chain, minimum_wei: int) -> None:
    harness.clients[chain].balances[SECOND_BOT] = minimum_wei
    harness.run()
    assert harness.sent == []

    harness.clients[chain].balances[SECOND_BOT] = minimum_wei - 10**12
    harness.run()

    (alert,) = harness.sent
    assert "low on gas" in alert.message and chain.network_name in alert.message
    assert f"[{SECOND_BOT}]({chain.explorer_url}/address/{SECOND_BOT})" in alert.message
    assert alert.severity == AlertSeverity.HIGH and alert.dispatch is False
    assert alert.protocol == "yearn-internal"


def test_low_gas_alerts_once_repeats_daily_and_resets_after_top_up(harness: Harness) -> None:
    client = harness.clients[Chain.BASE]
    client.balances[BOT] = 0
    for _ in range(25):
        harness.run()
        harness.now += HOUR
    assert len(harness.sent) == 2
    assert harness.sent[1].message.startswith(alert_reminder.REMINDER_PREFIX)

    client.balances[BOT] = ETH
    harness.run()
    client.balances[BOT] = 0
    harness.run()
    assert len(harness.sent) == 3
    assert not harness.sent[2].message.startswith(alert_reminder.REMINDER_PREFIX)


def test_unauthorized_bot_alerts_without_a_gas_alert(harness: Harness) -> None:
    client = harness.clients[Chain.ARBITRUM]
    client.unauthorized.add(BOT)
    client.balances[BOT] = 0

    harness.run()

    (alert,) = harness.sent
    assert "not authorized" in alert.message and monitor.TKS_RELAYER_MULTICALL in alert.message


def test_undelivered_alert_is_sent_on_the_next_run(harness: Harness) -> None:
    harness.clients[Chain.MAINNET].balances[BOT] = 0
    harness.delivered = False
    harness.run()
    harness.delivered = True
    harness.run()

    assert len(harness.sent) == 1
    assert not harness.sent[0].message.startswith(alert_reminder.REMINDER_PREFIX)


def test_failed_chain_keeps_its_state_and_does_not_hide_the_others(harness: Harness) -> None:
    harness.clients[Chain.MAINNET].balances[BOT] = 0
    harness.run()
    harness.clients[Chain.MAINNET].down = True
    harness.clients[Chain.KATANA].balances[BOT] = 0

    with pytest.raises(monitor.KeeperGasCheckError, match="mainnet: rpc down"):
        harness.run()
    harness.clients[Chain.MAINNET].down = False
    harness.run()

    assert ["mainnet" in alert.message for alert in harness.sent] == [True, False]


def test_missing_price_still_checks_authorization(harness: Harness) -> None:
    harness.prices = {}
    harness.clients[Chain.MAINNET].balances[BOT] = 0
    harness.clients[Chain.BASE].unauthorized.add(BOT)

    with pytest.raises(monitor.KeeperGasCheckError, match="ETH price"):
        harness.run()

    assert ["not authorized" in alert.message for alert in harness.sent] == [True]


def test_dry_run_sends_and_stores_nothing(harness: Harness) -> None:
    harness.clients[Chain.MAINNET].balances[BOT] = 0
    harness.run("--dry-run")
    assert harness.sent == []

    harness.run()
    assert len(harness.sent) == 1
