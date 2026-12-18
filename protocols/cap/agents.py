"""Monitor the health of CAP borrowing agents and their restaker coverage.

Agents borrow cUSD reserve assets against collateral that restakers delegate to
them. The Lender reports each agent's debt, coverage and health (liquidation
threshold times coverage over debt, in ray). The Lender only lets anyone open or
execute a liquidation while health is below 1.0, so the CRITICAL health alert is
also the liquidation alert; reading ``liquidationStart`` would add nothing earlier.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from web3 import Web3

from utils import alert_latch
from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity
from utils.chains import Chain
from utils.logger import get_logger
from utils.multicall import Call, aggregate3
from utils.web3_wrapper import ChainManager

PROTOCOL = "cap"
LENDER = "0x15622c3dbbc5614E6DFa9446603c1779647f01FC"
DELEGATION = "0xF3E3Eae671000612CE3Fd15e1019154C1a4d693F"

RAY = 10**27
# Lender.agent() values are USD with the oracle's 8 decimals.
USD_DECIMALS = 8
# The risk report asks for a watch below Cap's target health. This tier is LOW
# because live agents sit near 1.25 and the rank latch alerts once per level.
HEALTH_WATCH_THRESHOLD = Decimal("1.25")
# Health below this sends a HIGH alert, leaving room under target health.
HEALTH_HIGH_THRESHOLD = Decimal("1.10")
# Below 1.0 anyone can open a liquidation against the agent.
HEALTH_CRITICAL_THRESHOLD = Decimal("1.0")
# The October 2026 residual was $521 and too small to page as a liquidation.
# Debt under this floor stays LOW even when health is below 1.
DUST_DEBT = 10_000 * 10**USD_DECIMALS

CACHE_KEY_AGENT_HEALTH_PREFIX = "CAP_AGENT_HEALTH_"
CACHE_KEY_AGENT_SET = "CAP_AGENT_SET"
CACHE_KEY_AGENT_READS = "CAP_AGENT_READS"

logger = get_logger("cap_agents")


@dataclass(frozen=True)
class AgentState:
    """One agent's position as reported by the Lender."""

    address: str
    total_delegation: int
    total_debt: int
    ltv: int
    liquidation_threshold: int
    health: int


@dataclass(frozen=True)
class LenderParams:
    """Lender-wide liquidation settings."""

    target_health: int
    grace: int


def _ray(value: int) -> Decimal:
    """Convert a ray (1e27) value to Decimal."""
    return Decimal(value) / Decimal(RAY)


def _usd(raw_value: int) -> str:
    """Format an 8-decimal USD amount."""
    return f"${Decimal(raw_value) / Decimal(10**USD_DECIMALS):,.0f}"


def _link(address: str) -> str:
    """Return a Markdown Etherscan link showing the full address."""
    return f"[{address}](https://etherscan.io/address/{address})"


def health_rank(agent: AgentState) -> int:
    """Return 3 when liquidatable, 2 below 1.10, 1 below 1.25, else 0.

    Agents without debt are 0. Debt below ``DUST_DEBT`` is at most 1, so a
    residual position is watched without a liquidation page.

    Args:
        agent: Current agent position.

    Returns:
        The severity rank.
    """
    if agent.total_debt == 0:
        return 0
    health = _ray(agent.health)
    if agent.total_debt < DUST_DEBT:
        return 1 if health < HEALTH_WATCH_THRESHOLD else 0
    if health < HEALTH_CRITICAL_THRESHOLD:
        return 3
    if health < HEALTH_HIGH_THRESHOLD:
        return 2
    if health < HEALTH_WATCH_THRESHOLD:
        return 1
    return 0


def check_agent_health(agent: AgentState, params: LenderParams) -> None:
    """Alert once per agent when its health falls through a watch, HIGH, or CRITICAL floor.

    Args:
        agent: Current agent position.
        params: Lender liquidation settings.
    """
    rank = health_rank(agent)
    alert = None
    if rank:
        dust = agent.total_debt < DUST_DEBT
        if dust:
            severity = AlertSeverity.LOW
            title = "CAP agent dust debt"
            floor = HEALTH_WATCH_THRESHOLD
            note = (
                f"Debt is below the {_usd(DUST_DEBT)} floor, so this stays LOW until the position is closed or grows.\n"
            )
        elif rank == 3:
            severity = AlertSeverity.CRITICAL
            title = "CAP AGENT LIQUIDATABLE"
            floor = HEALTH_CRITICAL_THRESHOLD
            note = (
                f"Anyone can now open a liquidation. It becomes executable {params.grace / 3600:g}h after opening, "
                "or at once in an emergency liquidation.\n"
            )
        elif rank == 2:
            severity = AlertSeverity.HIGH
            title = "CAP agent health low"
            floor = HEALTH_HIGH_THRESHOLD
            note = ""
        else:
            severity = AlertSeverity.LOW
            title = "CAP agent health below target"
            floor = HEALTH_WATCH_THRESHOLD
            note = ""
        message = (
            f"*{title}*\n"
            f"Agent: {_link(agent.address)}\n"
            f"Health: {_ray(agent.health):.3f}\n"
            f"Debt: {_usd(agent.total_debt)}\n"
            f"Coverage: {_usd(agent.total_delegation)}\n"
            f"LTV: {_ray(agent.ltv):.2%} (liquidation threshold {_ray(agent.liquidation_threshold):.0%})\n"
            f"{note}"
            f"Alert floor: {floor}; Cap target health: {_ray(params.target_health):.2f}\n"
            f"🔗 Lender {_link(LENDER)}"
        )
        # Restaker collateral absorbs an agent default before cUSD holders do, so
        # this notifies without triggering emergency withdrawal.
        alert = Alert(severity, message, PROTOCOL, dispatch=False)
    alert_latch.alert_on_escalation(f"{CACHE_KEY_AGENT_HEALTH_PREFIX}{agent.address.lower()}", rank, alert)


def _is_agent_list(value: str) -> bool:
    """Return True when ``value`` is a comma-separated list of addresses."""
    parts = value.split(",")
    return all(len(part) == 42 and part.startswith("0x") for part in parts)


def check_agent_set(agents: list[str]) -> None:
    """Alert when Delegation's agent list changes, naming each added and removed address.

    The first run stores the sorted list silently. A cached count-and-digest from
    the previous format is replaced silently, because it cannot be diffed.

    Args:
        agents: Agent addresses from ``Delegation.agents()``, including reads that reverted.
    """
    display = {agent.lower(): agent for agent in agents}
    fingerprint = ",".join(sorted(display))
    previous = str(alert_latch.get_last_value_for_key_from_file(alert_latch.cache_filename, CACHE_KEY_AGENT_SET))
    if previous in {"", "0"} or not _is_agent_list(previous):
        if previous in {"", "0"}:
            alert_latch.alert_on_change(CACHE_KEY_AGENT_SET, fingerprint, None, alert_on_first=False)
        else:
            alert_latch.write_last_value_to_file(alert_latch.cache_filename, CACHE_KEY_AGENT_SET, fingerprint)
        return

    previous_agents = set(previous.split(","))
    added = sorted(set(display) - previous_agents)
    removed = sorted(previous_agents - set(display))
    lines = ["*CAP agent list changed*", f"Delegation now lists {len(agents)} agents."]
    if added:
        lines.append("Added:")
        lines.extend(f"- {_link(display[agent])}" for agent in added)
    if removed:
        lines.append("Removed:")
        lines.extend(f"- {_link(Web3.to_checksum_address(agent))}" for agent in removed)
    lines.append(f"🔗 Delegation {_link(DELEGATION)}")
    alert_latch.alert_on_change(
        CACHE_KEY_AGENT_SET,
        fingerprint,
        Alert(AlertSeverity.LOW, "\n".join(lines), PROTOCOL),
        alert_on_first=False,
    )


def check_agent_reads(failed: list[str]) -> None:
    """Alert when ``Lender.agent()`` reverts, naming each agent and clearing after recovery.

    Args:
        failed: Agents whose read reverted at the pinned block.
    """
    display = {agent.lower(): agent for agent in failed}
    names = sorted(display)
    alert = None
    if names:
        message = (
            "*CAP agent read failed*\n"
            + "\n".join(f"- {_link(display[agent])}" for agent in names)
            + "\nLender.agent() reverted, so these agents were not health-checked. The others were still checked.\n"
            f"🔗 Lender {_link(LENDER)}"
        )
        # A stale collateral or reserve price reverts the view. That is a signal,
        # not by itself a cUSD solvency event.
        alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    alert_latch.alert_on_change(CACHE_KEY_AGENT_READS, ",".join(names), alert)


def load_agents(client: Any) -> tuple[LenderParams, list[AgentState], list[str]]:
    """Read Lender settings and every agent's position at one Mainnet block.

    Costs three RPC calls whatever the number of agents: the block number,
    ``Delegation.agents()``, and one Multicall3 call for everything else.
    A reverting ``agent()`` is returned in the failed list and does not drop the others.
    ``ViewLogic.agent`` calls ``Oracle.getPrice`` for the borrowed reserve and, through
    the network middleware, for the collateral, and that call reverts when the feed is stale.

    Args:
        client: Mainnet Web3 client.

    Returns:
        Lender settings, one state per agent whose read succeeded, and the agents whose read reverted.
    """
    block_number = int(client.eth.block_number)
    lender = client.eth.contract(address=LENDER, abi=load_abi("protocols/cap/abi/Lender.json"))
    delegation = client.eth.contract(address=DELEGATION, abi=load_abi("protocols/cap/abi/Delegation.json"))
    agents = list(delegation.functions.agents().call(block_identifier=block_number))
    logger.info("Loading %s CAP agents at block=%s", len(agents), block_number)

    calls = [Call(lender, "targetHealth"), Call(lender, "grace")]
    calls += [Call(lender, "agent", (agent,), allow_failure=True) for agent in agents]
    target_health, grace, *positions = aggregate3(client, calls, block_number)

    states = []
    failed = []
    for agent, position in zip(agents, positions, strict=True):
        if position is None:
            failed.append(agent)
            continue
        delegation_value, _slashable, debt, ltv, liquidation_threshold, health = (int(value) for value in position)
        states.append(
            AgentState(
                address=agent,
                total_delegation=delegation_value,
                total_debt=debt,
                ltv=ltv,
                liquidation_threshold=liquidation_threshold,
                health=health,
            )
        )
    if failed:
        logger.warning("CAP agent() reverted for %s", ", ".join(failed))
    return LenderParams(target_health=int(target_health), grace=int(grace)), states, failed


def main() -> None:
    """Check every CAP agent's health on Mainnet."""
    client = ChainManager.get_client(Chain.MAINNET)
    params, agents, failed = load_agents(client)
    # A failed read is still a listed agent. Dropping it here would look like removal.
    alert_latch.run_alert_check(lambda: check_agent_reads(failed))
    alert_latch.run_alert_check(lambda: check_agent_set([agent.address for agent in agents] + failed))

    borrowers = [agent for agent in agents if agent.total_debt > 0]
    total_debt = sum(agent.total_debt for agent in borrowers)
    total_coverage = sum(agent.total_delegation for agent in borrowers)
    lowest = min(borrowers, key=lambda agent: agent.health, default=None)
    logger.info(
        "CAP agents: %s listed, %s borrowing, debt=%s coverage=%s debt/coverage=%s lowest health=%s (%s)",
        len(agents),
        len(borrowers),
        _usd(total_debt),
        _usd(total_coverage),
        f"{Decimal(total_debt) / Decimal(total_coverage):.3f}" if total_coverage else "n/a",
        f"{_ray(lowest.health):.3f}" if lowest else "n/a",
        lowest.address if lowest else "n/a",
    )

    for agent in agents:
        alert_latch.run_alert_check(lambda agent=agent: check_agent_health(agent, params))


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
