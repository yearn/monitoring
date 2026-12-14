from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

import protocols.cap.agents as agents
import utils.alert_latch as latch
from utils.alert import Alert, AlertSeverity
from utils.multicall import Call

RAY = 10**27
USD = 10**8
BLOCK = 23_456_789
AGENT_A = "0x7F2165014A477f6ABA532000d8088Ed64dD1eBA1"
AGENT_B = "0x0D35D950FDb0741F11c4384dAd15A07EdB26E21A"
PARAMS = agents.LenderParams(target_health=125 * RAY // 100, grace=43_200)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], list[Alert]]:
    """Back the latch with an in-memory cache and capture sent alerts."""
    cache: dict[str, str] = {}
    alerts: list[Alert] = []
    monkeypatch.setattr(latch, "get_last_value_for_key_from_file", lambda _filename, key: cache.get(key, 0))
    monkeypatch.setattr(
        latch, "write_last_value_to_file", lambda _filename, key, value: cache.__setitem__(key, str(value))
    )
    monkeypatch.setattr(latch, "send_alert", alerts.append)
    return cache, alerts


def state(health: str, *, debt: int = 1_000_000, address: str = AGENT_A) -> agents.AgentState:
    """Build an agent with ``health`` given as a decimal string."""
    return agents.AgentState(
        address=address,
        total_delegation=2_000_000 * USD,
        total_debt=debt * USD,
        ltv=RAY // 2,
        liquidation_threshold=8 * RAY // 10,
        health=int(Decimal(health) * RAY),
    )


@pytest.mark.parametrize(
    ("health", "debt", "expected"),
    [
        ("0.999", 1_000_000, 3),
        ("1.0", 1_000_000, 2),
        ("1.099", 1_000_000, 2),
        ("1.10", 1_000_000, 1),
        ("1.249", 1_000_000, 1),
        ("1.25", 1_000_000, 0),
        ("0.5", 0, 0),
        ("0.087", 521, 1),
        ("0.087", 10_000, 3),
    ],
)
def test_health_rank_boundaries(health: str, debt: int, expected: int) -> None:
    assert agents.health_rank(state(health, debt=debt)) == expected


def test_health_alerts_once_per_level_without_dispatch(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    for health in ["1.30", "1.20", "1.05", "0.98", "1.40", "1.05"]:
        agents.check_agent_health(state(health), PARAMS)

    assert [a.severity for a in alerts] == [
        AlertSeverity.LOW,
        AlertSeverity.HIGH,
        AlertSeverity.CRITICAL,
        AlertSeverity.HIGH,
    ]
    assert all(a.dispatch is False and a.protocol == "cap" for a in alerts)
    assert f"[{AGENT_A}](https://etherscan.io/address/{AGENT_A})" in alerts[0].message
    assert "Health: 1.200" in alerts[0].message
    assert "Debt: $1,000,000" in alerts[0].message
    assert "open a liquidation" not in alerts[0].message
    assert "*CAP AGENT LIQUIDATABLE*" in alerts[2].message
    assert "Anyone can now open a liquidation. It becomes executable 12h after opening" in alerts[2].message


def test_health_latches_per_agent(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_health(state("1.05", address=AGENT_A), PARAMS)
    agents.check_agent_health(state("1.05", address=AGENT_B), PARAMS)
    agents.check_agent_health(state("1.05", address=AGENT_A), PARAMS)

    assert len(alerts) == 2


def test_agent_set_baseline_is_silent_then_changes_alert(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_set([AGENT_A, AGENT_B])
    agents.check_agent_set([AGENT_B.lower(), AGENT_A])
    agents.check_agent_set([AGENT_A])

    assert len(alerts) == 1
    assert alerts[0].severity == AlertSeverity.LOW
    assert "lists 1 agents" in alerts[0].message
    assert f"[{AGENT_B}](https://etherscan.io/address/{AGENT_B})" in alerts[0].message
    assert "Removed:" in alerts[0].message


def test_dust_debt_stays_low(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_health(state("0.087", debt=521), PARAMS)
    agents.check_agent_health(state("0.087", debt=521), PARAMS)

    assert [a.severity for a in alerts] == [AlertSeverity.LOW]
    assert "dust" in alerts[0].message
    assert alerts[0].dispatch is False


def test_failed_agent_read_names_the_agent_until_it_recovers(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_reads([AGENT_A])
    agents.check_agent_reads([AGENT_A])
    agents.check_agent_reads([])
    agents.check_agent_reads([AGENT_B])

    assert [a.severity for a in alerts] == [AlertSeverity.HIGH, AlertSeverity.HIGH]
    assert AGENT_A in alerts[0].message and AGENT_B not in alerts[0].message
    assert AGENT_B in alerts[1].message
    assert all(a.dispatch is False for a in alerts)


def test_load_agents_reads_everything_in_one_multicall(monkeypatch: pytest.MonkeyPatch) -> None:
    positions = {
        AGENT_A: (9 * USD, 9 * USD, 6 * USD, RAY // 2, 8 * RAY // 10, 12 * RAY // 10),
        AGENT_B: (0, 0, 0, 0, 8 * RAY // 10, 2**256 - 1),
    }
    multicalls: list[tuple[list[Call], int]] = []
    direct_calls: list[int] = []

    def fake_aggregate3(_client: object, calls: list[Call], block: int) -> list[Any]:
        multicalls.append((calls, block))
        values = {"targetHealth": PARAMS.target_health, "grace": PARAMS.grace}
        return [positions[str(c.args[0])] if c.function == "agent" else values[c.function] for c in calls]

    class AgentsCall:
        def call(self, *, block_identifier: int) -> list[str]:
            direct_calls.append(block_identifier)
            return [AGENT_A, AGENT_B]

    contract = SimpleNamespace(functions=SimpleNamespace(agents=AgentsCall))
    client = SimpleNamespace(eth=SimpleNamespace(block_number=BLOCK, contract=lambda **_kwargs: contract))
    monkeypatch.setattr(agents, "aggregate3", fake_aggregate3)

    params, states, failed = agents.load_agents(client)

    assert params == PARAMS
    assert failed == []
    assert [s.address for s in states] == [AGENT_A, AGENT_B]
    assert states[0].total_debt == 6 * USD and states[0].health == 12 * RAY // 10
    assert states[1].health == 2**256 - 1
    assert direct_calls == [BLOCK]
    assert len(multicalls) == 1
    calls, block = multicalls[0]
    assert block == BLOCK
    assert [(c.function, c.args) for c in calls] == [
        ("targetHealth", ()),
        ("grace", ()),
        ("agent", (AGENT_A,)),
        ("agent", (AGENT_B,)),
    ]
    assert [c.allow_failure for c in calls] == [False, False, True, True]


def test_load_agents_keeps_the_agents_whose_read_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    positions = {
        AGENT_A: (9 * USD, 9 * USD, 6 * USD, RAY // 2, 8 * RAY // 10, 12 * RAY // 10),
        AGENT_B: None,
    }

    def fake_aggregate3(_client: object, calls: list[Call], _block: int) -> list[Any]:
        values = {"targetHealth": PARAMS.target_health, "grace": PARAMS.grace}
        return [positions[str(c.args[0])] if c.function == "agent" else values[c.function] for c in calls]

    class AgentsCall:
        def call(self, *, block_identifier: int) -> list[str]:
            return [AGENT_A, AGENT_B]

    contract = SimpleNamespace(functions=SimpleNamespace(agents=AgentsCall))
    client = SimpleNamespace(eth=SimpleNamespace(block_number=BLOCK, contract=lambda **_kwargs: contract))
    monkeypatch.setattr(agents, "aggregate3", fake_aggregate3)

    _params, states, failed = agents.load_agents(client)

    assert failed == [AGENT_B]
    assert [agent.address for agent in states] == [AGENT_A]
