from decimal import Decimal
from types import SimpleNamespace

import pytest

import protocols.cap.agents as agents
import utils.alert_latch as latch
from utils.alert import Alert, AlertSeverity

RAY = 10**27
USD = 10**8
NOW = 1_800_000_000
BLOCK = 23_456_789
AGENT_A = "0x7F2165014A477f6ABA532000d8088Ed64dD1eBA1"
AGENT_B = "0x0D35D950FDb0741F11c4384dAd15A07EdB26E21A"
PARAMS = agents.LenderParams(target_health=125 * RAY // 100, grace=43_200, expiry=259_200)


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


def state(health: str, *, debt: int = 1_000_000, start: int = 0, address: str = AGENT_A) -> agents.AgentState:
    """Build an agent with ``health`` given as a decimal string."""
    return agents.AgentState(
        address=address,
        total_delegation=2_000_000 * USD,
        total_debt=debt * USD,
        ltv=RAY // 2,
        liquidation_threshold=8 * RAY // 10,
        health=int(Decimal(health) * RAY),
        liquidation_start=start,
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
    assert "*CAP AGENT LIQUIDATABLE*" in alerts[1].message
    assert f"[{AGENT_A}](https://etherscan.io/address/{AGENT_A})" in alerts[0].message
    assert "Health: 1.050" in alerts[0].message
    assert "Debt: $1,000,000" in alerts[0].message


def test_health_latches_per_agent(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_health(state("1.05", address=AGENT_A), PARAMS)
    agents.check_agent_health(state("1.05", address=AGENT_B), PARAMS)
    agents.check_agent_health(state("1.05", address=AGENT_A), PARAMS)

    assert len(alerts) == 2


@pytest.mark.parametrize(
    ("start", "debt", "expected"),
    [
        (0, 1, False),
        (NOW - 3600, 1, True),
        (NOW - 3600, 0, False),
        (NOW - PARAMS.expiry, 1, False),
        (NOW - PARAMS.expiry + 1, 1, True),
    ],
)
def test_liquidation_active(start: int, debt: int, expected: bool) -> None:
    assert agents.liquidation_active(state("0.9", debt=debt, start=start), PARAMS, NOW) is expected


def test_liquidation_alerts_once_per_start(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness
    start = NOW - 3600

    agents.check_liquidation_opened(state("0.9", start=start), PARAMS, NOW)
    agents.check_liquidation_opened(state("0.9", start=start), PARAMS, NOW + 60)
    agents.check_liquidation_opened(state("0.9", start=start), PARAMS, start + PARAMS.expiry)
    agents.check_liquidation_opened(state("0.9", start=NOW + 100), PARAMS, NOW + 200)

    assert len(alerts) == 2
    assert alerts[0].severity == AlertSeverity.HIGH and alerts[0].dispatch is False
    assert "Executable from: 2027-01-15 19:00 UTC" in alerts[0].message


def test_agent_set_baseline_is_silent_then_changes_alert(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_set([AGENT_A, AGENT_B])
    agents.check_agent_set([AGENT_B.lower(), AGENT_A])
    agents.check_agent_set([AGENT_A])

    assert len(alerts) == 1
    assert alerts[0].severity == AlertSeverity.LOW
    assert "lists 1 agents" in alerts[0].message


def test_load_agents_reads_one_block_in_one_batch() -> None:
    calls: list[tuple[str, tuple[object, ...], int]] = []
    positions = {
        AGENT_A: (9 * USD, 9 * USD, 6 * USD, RAY // 2, 8 * RAY // 10, 12 * RAY // 10),
        AGENT_B: (0, 0, 0, 0, 8 * RAY // 10, 2**256 - 1),
    }

    class ContractCall:
        def __init__(self, name: str, args: tuple[object, ...]) -> None:
            self.name, self.args = name, args

        def call(self, *, block_identifier: int) -> object:
            calls.append((self.name, self.args, block_identifier))
            values = {"agents": [AGENT_A, AGENT_B], "targetHealth": PARAMS.target_health, "grace": PARAMS.grace}
            values |= {"expiry": PARAMS.expiry}
            if self.name == "agent":
                return positions[str(self.args[0])]
            if self.name == "liquidationStart":
                return NOW - 10 if self.args[0] == AGENT_A else 0
            return values[self.name]

    class Batch:
        def __init__(self) -> None:
            self.items: list[object] = []

        def __enter__(self) -> "Batch":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def add(self, item: object) -> None:
            self.items.append(item)

        def execute(self) -> list[object]:
            return self.items

    functions = SimpleNamespace(
        **{
            name: lambda *args, name=name: ContractCall(name, args)
            for name in ["agents", "targetHealth", "grace", "expiry", "agent", "liquidationStart"]
        }
    )
    client = SimpleNamespace(
        eth=SimpleNamespace(
            block_number=BLOCK,
            get_block=lambda _block: {"timestamp": NOW},
            contract=lambda **_kwargs: SimpleNamespace(functions=functions),
        ),
        batch_requests=Batch,
    )

    now, params, states = agents.load_agents(client)

    assert now == NOW
    assert params == PARAMS
    assert [s.address for s in states] == [AGENT_A, AGENT_B]
    assert states[0].total_debt == 6 * USD and states[0].liquidation_start == NOW - 10
    assert states[1].health == 2**256 - 1 and states[1].liquidation_start == 0
    assert {call[2] for call in calls} == {BLOCK}
