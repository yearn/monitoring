import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

import protocols.cap.agents as agents
from protocols.cap import agent_directory, common
from utils import alert_reminder, breach
from utils.alert import Alert, AlertSeverity
from utils.multicall import Call
from utils.runner import CheckFailuresError
from utils.telegram import TelegramError

LOW, HIGH, CRITICAL = AlertSeverity.LOW, AlertSeverity.HIGH, AlertSeverity.CRITICAL
RAY = 10**27
USD = 10**8
BLOCK = 23_456_789
AGENT_A = "0x7F2165014A477f6ABA532000d8088Ed64dD1eBA1"
AGENT_B = "0x0D35D950FDb0741F11c4384dAd15A07EdB26E21A"
PARAMS = agents.LenderParams(target_health=125 * RAY // 100, grace=43_200)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], list[Alert]]:
    """Back the latches with an in-memory cache and capture sent alerts."""
    cache: dict[str, str] = {}
    alerts: list[Alert] = []

    def send(alert: Alert) -> bool:
        alerts.append(alert)
        return True

    for module in (breach, alert_reminder, common):
        monkeypatch.setattr(module, "get_last_value_for_key_from_file", lambda _filename, key: cache.get(key, 0))
        monkeypatch.setattr(
            module, "write_last_value_to_file", lambda _filename, key, value: cache.__setitem__(key, str(value))
        )
    for module in (breach, alert_reminder):
        monkeypatch.setattr(module, "send_alert", send)
    return cache, alerts


def state(
    health: str,
    *,
    debt: int = 1_000_000,
    coverage: int = 2_000_000,
    slashable: int | None = None,
    address: str = AGENT_A,
) -> agents.AgentState:
    """Build an agent with ``health`` as a decimal string and USD amounts; slashable defaults to coverage."""
    return agents.AgentState(
        address=address,
        total_delegation=coverage * USD,
        total_slashable_collateral=(coverage if slashable is None else slashable) * USD,
        total_debt=debt * USD,
        ltv=RAY // 2,
        liquidation_threshold=8 * RAY // 10,
        health=int(Decimal(health) * RAY),
    )


@pytest.mark.parametrize(
    ("health", "debt", "coverage", "slashable", "expected"),
    [
        ("0.999", 1_000_000, 2_000_000, None, (CRITICAL, "")),
        ("1.0", 1_000_000, 2_000_000, None, (HIGH, "")),
        ("1.099", 1_000_000, 2_000_000, None, (HIGH, "")),
        ("1.10", 1_000_000, 2_000_000, None, (LOW, "")),
        ("1.199", 1_000_000, 2_000_000, None, (LOW, "")),
        ("1.20", 1_000_000, 2_000_000, None, (None, "")),
        ("0.5", 0, 2_000_000, None, (None, "")),
        ("0.087", 521, 57, None, (LOW, agents.DETAIL_DUST)),
        ("0.087", 10_000, 2_000_000, None, (CRITICAL, "")),
        ("0.8", 1_000_000, 1_000_000, None, (CRITICAL, "")),
        # Coverage is below debt, but a liquidation is paid from slashable collateral.
        ("0.72", 1_000_000, 900_000, 1_500_000, (CRITICAL, agents.DETAIL_SHORTFALL)),
        ("0.72", 1_000_000, 900_000, 1_000_000, (CRITICAL, agents.DETAIL_SHORTFALL)),
        ("0.72", 1_000_000, 900_000, 999_999, (CRITICAL, agents.DETAIL_UNBACKED)),
        ("0.72", 1_000_000, 900_000, None, (CRITICAL, agents.DETAIL_UNBACKED)),
    ],
)
def test_health_level_boundaries(
    health: str, debt: int, coverage: int, slashable: int | None, expected: tuple[AlertSeverity | None, str]
) -> None:
    assert agents.health_level(state(health, debt=debt, coverage=coverage, slashable=slashable)) == expected


def test_health_level_holds_until_it_recovers_by_the_margin() -> None:
    assert agents.health_level(state("1.21"), LOW) == (LOW, "")
    assert agents.health_level(state("1.22"), LOW) == (None, "")
    assert agents.health_level(state("1.21", debt=521), LOW, agents.DETAIL_DUST) == (LOW, agents.DETAIL_DUST)
    # A shortfall holds until coverage exceeds debt by the coverage margin.
    held = state("0.808", coverage=1_010_000, slashable=1_500_000)
    assert agents.health_level(held, CRITICAL, agents.DETAIL_SHORTFALL) == (CRITICAL, agents.DETAIL_SHORTFALL)
    assert agents.health_level(held, CRITICAL, "") == (CRITICAL, "")
    recovered = state("0.824", coverage=1_030_000, slashable=1_500_000)
    assert agents.health_level(recovered, CRITICAL, agents.DETAIL_SHORTFALL) == (CRITICAL, "")
    # So does slashable collateral below debt, which then still holds the coverage state.
    unbacked = state("0.72", coverage=900_000, slashable=1_010_000)
    assert agents.health_level(unbacked, CRITICAL, agents.DETAIL_UNBACKED) == (CRITICAL, agents.DETAIL_UNBACKED)
    assert agents.health_level(unbacked, CRITICAL, "") == (CRITICAL, agents.DETAIL_SHORTFALL)
    backed = state("0.808", coverage=1_010_000, slashable=1_030_000)
    assert agents.health_level(backed, CRITICAL, agents.DETAIL_UNBACKED) == (CRITICAL, agents.DETAIL_SHORTFALL)


def test_health_alerts_once_per_level_without_dispatch(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    for health in ["1.30", "1.15", "1.05", "0.98", "1.40", "1.05"]:
        agents.check_agent_health(state(health), PARAMS)

    assert [a.severity for a in alerts] == [LOW, HIGH, CRITICAL, HIGH]
    assert all(a.dispatch is False and a.protocol == "cap" for a in alerts)
    assert f"[{AGENT_A}](https://etherscan.io/address/{AGENT_A})" in alerts[0].message
    assert "Health: 1.150" in alerts[0].message
    assert "*CAP borrower health below target*" in alerts[0].message
    assert "Alert floor: 1.20; Cap target health: 1.25" in alerts[0].message
    assert "Debt: $1,000,000" in alerts[0].message
    assert "open a liquidation" not in alerts[0].message
    assert "*CAP BORROWER LIQUIDATABLE*" in alerts[2].message
    assert "Anyone can now open a liquidation. It becomes executable 12h after opening" in alerts[2].message


def test_alerts_name_the_borrower_when_cap_lists_the_agent(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness
    unlisted = "0x00000000000000000000000000000000000000A1"

    agents.check_agent_health(state("1.05"), PARAMS)
    agents.check_agent_health(state("1.05", address=unlisted), PARAMS)
    agents.check_agent_reads([AGENT_B, unlisted])

    assert f"Borrower: Odyssey [{AGENT_A}](https://etherscan.io/address/{AGENT_A})" in alerts[0].message
    assert "Underwriter: Vesper\nCollateral: wstETH\n" in alerts[0].message
    assert "🔗 Cap [Odyssey](https://cap.app/overview/borrowers/odyssey)" in alerts[0].message
    # An agent Cap does not list is shown by its full address alone.
    assert f"Borrower: [{unlisted}](https://etherscan.io/address/{unlisted})" in alerts[1].message
    assert "Underwriter:" not in alerts[1].message and "cap.app" not in alerts[1].message
    assert f"- Flow Traders [{AGENT_B}](" in alerts[2].message
    assert f"- [{unlisted}](" in alerts[2].message


def test_agent_directory_is_keyed_by_lowercase_addresses() -> None:
    assert len(agent_directory.AGENTS) == 39
    for address, info in agent_directory.AGENTS.items():
        assert address == address.lower() and len(address) == 42 and int(address, 16) > 0
        assert info.name and info.collateral and info.underwriter
        assert info.page == f"https://cap.app/overview/borrowers/{info.slug}"
    assert agent_directory.agent_info(AGENT_A.upper().replace("0X", "0x")) == agent_directory.AGENTS[AGENT_A.lower()]


def test_health_hovering_at_a_floor_alerts_once(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    for health in ["1.19", "1.21", "1.19", "1.21", "1.19"]:
        agents.check_agent_health(state(health), PARAMS)

    assert [a.severity for a in alerts] == [LOW]


def test_coverage_below_debt_alerts_again_after_the_liquidation_alert(
    harness: tuple[dict[str, str], list[Alert]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, alerts = harness

    agents.check_agent_health(state("0.98"), PARAMS)
    agents.check_agent_health(state("0.72", coverage=900_000, slashable=1_500_000), PARAMS)
    agents.check_agent_health(state("0.70", coverage=880_000, slashable=1_500_000), PARAMS)

    assert [a.severity for a in alerts] == [CRITICAL, CRITICAL]
    assert "*CAP BORROWER COVERAGE BELOW DEBT*" in alerts[1].message
    assert "Coverage is $100,000 short of debt" in alerts[1].message
    assert "Slashable collateral: $1,500,000" in alerts[1].message
    assert "a liquidation can repay this loan" in alerts[1].message
    assert alerts[1].dispatch is False

    # Coverage below debt never dispatches: the liquidation is still fully paid.
    monkeypatch.setattr(agents, "DISPATCH_ON_SLASHABLE_SHORTFALL", True)
    agents.check_agent_health(state("0.72", coverage=900_000, slashable=1_500_000, address=AGENT_B), PARAMS)
    assert alerts[2].dispatch is False


def test_slashable_collateral_below_debt_alerts_as_its_own_state(
    harness: tuple[dict[str, str], list[Alert]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, alerts = harness

    agents.check_agent_health(state("0.72", coverage=900_000, slashable=1_500_000), PARAMS)
    agents.check_agent_health(state("0.72", coverage=900_000, slashable=950_000), PARAMS)
    agents.check_agent_health(state("0.72", coverage=900_000, slashable=940_000), PARAMS)

    assert [a.severity for a in alerts] == [CRITICAL, CRITICAL]
    assert "*CAP BORROWER SLASHABLE COLLATERAL BELOW DEBT*" in alerts[1].message
    assert "Slashable collateral is $50,000 short of debt" in alerts[1].message
    assert "cUSD reserves carry the rest" in alerts[1].message
    assert alerts[1].dispatch is False

    monkeypatch.setattr(agents, "DISPATCH_ON_SLASHABLE_SHORTFALL", True)
    agents.check_agent_health(state("0.72", coverage=900_000, slashable=950_000, address=AGENT_B), PARAMS)
    assert alerts[2].dispatch is True


def test_lasting_critical_health_is_repeated(harness: tuple[dict[str, str], list[Alert]]) -> None:
    cache, alerts = harness
    key = f"{agents.CACHE_KEY_AGENT_PREFIX}{AGENT_A.lower()}"

    agents.check_agent_health(state("0.98"), PARAMS)
    agents.check_agent_health(state("0.98"), PARAMS)
    assert len(alerts) == 1

    cache[f"{key}_alert_sent_at"] = str(int(time.time()) - 7 * 60 * 60)
    agents.check_agent_health(state("0.97"), PARAMS)

    assert [a.severity for a in alerts] == [CRITICAL, CRITICAL]
    assert alerts[1].message.startswith(alert_reminder.REMINDER_PREFIX)
    assert "Health: 0.970" in alerts[1].message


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
    assert alerts[0].severity == LOW
    assert "lists 1 borrower addresses" in alerts[0].message
    assert f"- Flow Traders [{AGENT_B}](https://etherscan.io/address/{AGENT_B})" in alerts[0].message
    assert "Removed:" in alerts[0].message

    # An emptied list is a change too, and so is the list that follows it.
    agents.check_agent_set([])
    agents.check_agent_set([AGENT_B])
    assert len(alerts) == 3
    assert "lists 0 borrower addresses" in alerts[1].message
    assert "Added:" in alerts[2].message


def test_dust_debt_stays_low(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_health(state("0.087", debt=521, coverage=57), PARAMS)
    agents.check_agent_health(state("0.087", debt=521, coverage=57), PARAMS)

    assert [a.severity for a in alerts] == [LOW]
    assert "dust" in alerts[0].message
    assert alerts[0].dispatch is False


def test_failed_agent_read_names_the_agent_until_it_recovers(harness: tuple[dict[str, str], list[Alert]]) -> None:
    _, alerts = harness

    agents.check_agent_reads([AGENT_A])
    agents.check_agent_reads([AGENT_A])
    agents.check_agent_reads([])
    agents.check_agent_reads([AGENT_B])

    assert [a.severity for a in alerts] == [HIGH, HIGH]
    assert AGENT_A in alerts[0].message and AGENT_B not in alerts[0].message
    assert AGENT_B in alerts[1].message
    assert all(a.dispatch is False for a in alerts)


def test_one_failed_delivery_does_not_skip_the_other_agents(
    harness: tuple[dict[str, str], list[Alert]], monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, alerts = harness
    listed = [state("1.05", address=AGENT_A), state("0.98", address=AGENT_B)]
    monkeypatch.setattr(agents.ChainManager, "get_client", lambda _chain: object())
    monkeypatch.setattr(agents, "load_agents", lambda _client: (PARAMS, listed, []))

    def send(alert: Alert) -> bool:
        alerts.append(alert)
        if alert.severity is HIGH:
            raise TelegramError("telegram down")
        return True

    monkeypatch.setattr(breach, "send_alert", send)
    with pytest.raises(CheckFailuresError, match=f"health {AGENT_A}"):
        agents.main()

    assert [a.severity for a in alerts] == [HIGH, CRITICAL]
    # The undelivered alert is not latched, so it is sent again next run.
    assert f"{agents.CACHE_KEY_AGENT_PREFIX}{AGENT_A.lower()}" not in cache


def test_load_agents_reads_everything_in_two_multicalls(monkeypatch: pytest.MonkeyPatch) -> None:
    positions = {
        AGENT_A: (9 * USD, 11 * USD, 6 * USD, RAY // 2, 8 * RAY // 10, 12 * RAY // 10),
        AGENT_B: (0, 0, 0, 0, 8 * RAY // 10, 2**256 - 1),
    }
    multicalls: list[tuple[list[Call], int | str]] = []

    def fake_aggregate3(_client: object, calls: list[Call], block: int | str) -> list[Any]:
        multicalls.append((calls, block))
        values = {
            "getBlockNumber": BLOCK,
            "agents": [AGENT_A, AGENT_B],
            "targetHealth": PARAMS.target_health,
            "grace": PARAMS.grace,
        }
        return [positions[str(c.args[0])] if c.function == "agent" else values[c.function] for c in calls]

    # No eth.block_number: the block comes from the first multicall, not a separate request.
    client = SimpleNamespace(eth=SimpleNamespace(contract=lambda **_kwargs: SimpleNamespace()))
    monkeypatch.setattr(agents, "aggregate3", fake_aggregate3)

    params, states, failed = agents.load_agents(client)

    assert params == PARAMS
    assert failed == []
    assert [s.address for s in states] == [AGENT_A, AGENT_B]
    assert states[0].total_debt == 6 * USD and states[0].health == 12 * RAY // 10
    assert states[0].total_delegation == 9 * USD and states[0].total_slashable_collateral == 11 * USD
    assert states[1].health == 2**256 - 1
    assert len(multicalls) == 2
    first, first_block = multicalls[0]
    assert first_block == "latest"
    assert [(c.function, c.args) for c in first] == [("getBlockNumber", ()), ("agents", ())]
    calls, block = multicalls[1]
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

    def fake_aggregate3(_client: object, calls: list[Call], _block: int | str) -> list[Any]:
        values = {
            "getBlockNumber": BLOCK,
            "agents": [AGENT_A, AGENT_B],
            "targetHealth": PARAMS.target_health,
            "grace": PARAMS.grace,
        }
        return [positions[str(c.args[0])] if c.function == "agent" else values[c.function] for c in calls]

    client = SimpleNamespace(eth=SimpleNamespace(contract=lambda **_kwargs: SimpleNamespace()))
    monkeypatch.setattr(agents, "aggregate3", fake_aggregate3)

    _params, states, failed = agents.load_agents(client)

    assert failed == [AGENT_B]
    assert [agent.address for agent in states] == [AGENT_A]
