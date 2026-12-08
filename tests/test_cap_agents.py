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
        ("0.999", 1, 2),
        ("1.0", 1, 1),
        ("1.099", 1, 1),
        ("1.10", 1, 0),
        ("1.187", 1, 0),
        ("0.5", 0, 0),
    ],
)
def test_health_rank_boundaries(health: str, debt: int, expected: int) -> None:
    assert agents.health_rank(state(health, debt=debt)) == expected


def test_health_alerts_once_per_level_without_dispatch(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    for health in ["1.2", "1.05", "1.04", "0.98", "0.97", "1.3", "1.05"]:
        agents.check_agent_health(state(health), PARAMS)

    assert [a.severity for a in alerts] == [AlertSeverity.HIGH, AlertSeverity.CRITICAL, AlertSeverity.HIGH]
    assert all(a.dispatch is False and a.protocol == "cap" for a in alerts)
    assert f"[{AGENT_A}](https://etherscan.io/address/{AGENT_A})" in alerts[0].message
    assert "Health: 1.050" in alerts[0].message
    assert "Debt: $1,000,000" in alerts[0].message
    assert "open a liquidation" not in alerts[0].message
    assert "*CAP AGENT LIQUIDATABLE*" in alerts[1].message
    assert "Anyone can now open a liquidation. It becomes executable 12h after opening" in alerts[1].message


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

    params, states = agents.load_agents(client)

    assert params == PARAMS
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
