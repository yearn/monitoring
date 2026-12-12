"""Monitor the health of CAP borrowing agents and their restaker coverage.

Agents borrow cUSD reserve assets against collateral that restakers delegate to
them. The Lender reports each agent's debt, coverage and health (liquidation
threshold times coverage over debt, in ray). The Lender only lets anyone open or
execute a liquidation while health is below 1.0, so the CRITICAL health alert is
also the liquidation alert; reading ``liquidationStart`` would add nothing earlier.
"""

import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity
from utils.alert_latch import alert_on_change, alert_on_escalation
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
# Health below this sends a HIGH alert. Cap's own targetHealth (1.25 at launch)
# is where a liquidation restores an agent, and live agents sit just under it,
# so the alert floor leaves room below that.
HEALTH_HIGH_THRESHOLD = Decimal("1.10")
# Below 1.0 anyone can open a liquidation against the agent.
HEALTH_CRITICAL_THRESHOLD = Decimal("1.0")

CACHE_KEY_AGENT_HEALTH_PREFIX = "CAP_AGENT_HEALTH_"
CACHE_KEY_AGENT_SET = "CAP_AGENT_SET"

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
    """Return 2 when liquidatable, 1 below the HIGH floor, else 0. Agents without debt are 0."""
    if agent.total_debt == 0:
        return 0
    health = _ray(agent.health)
    if health < HEALTH_CRITICAL_THRESHOLD:
        return 2
    if health < HEALTH_HIGH_THRESHOLD:
        return 1
    return 0


def check_agent_health(agent: AgentState, params: LenderParams) -> None:
    """Alert once per agent when its health falls below the HIGH or CRITICAL floor.

    Args:
        agent: Current agent position.
        params: Lender liquidation settings.
    """
    rank = health_rank(agent)
    alert = None
    if rank:
        severity = AlertSeverity.CRITICAL if rank == 2 else AlertSeverity.HIGH
        title = "CAP AGENT LIQUIDATABLE" if rank == 2 else "CAP agent health low"
        floor = HEALTH_CRITICAL_THRESHOLD if rank == 2 else HEALTH_HIGH_THRESHOLD
        liquidation_note = (
            f"Anyone can now open a liquidation. It becomes executable {params.grace / 3600:g}h after opening, "
            "or at once in an emergency liquidation.\n"
            if rank == 2
            else ""
        )
        message = (
            f"*{title}*\n"
            f"Agent: {_link(agent.address)}\n"
            f"Health: {_ray(agent.health):.3f}\n"
            f"Debt: {_usd(agent.total_debt)}\n"
            f"Coverage: {_usd(agent.total_delegation)}\n"
            f"LTV: {_ray(agent.ltv):.2%} (liquidation threshold {_ray(agent.liquidation_threshold):.0%})\n"
            f"{liquidation_note}"
            f"Alert floor: {floor}; Cap target health: {_ray(params.target_health):.2f}\n"
            f"🔗 Lender {_link(LENDER)}"
        )
        # Restaker collateral absorbs an agent default before cUSD holders do, so
        # this notifies without triggering emergency withdrawal.
        alert = Alert(severity, message, PROTOCOL, dispatch=False)
    alert_on_escalation(f"{CACHE_KEY_AGENT_HEALTH_PREFIX}{agent.address.lower()}", rank, alert)


def check_agent_set(agents: list[str]) -> None:
    """Alert when Delegation's agent list changes; the first run stores a silent baseline.

    The cache keeps the agent count and a digest of the sorted list. A new agent's
    position is then covered by the per-agent health checks.

    Args:
        agents: Agent addresses from ``Delegation.agents()``.
    """
    normalized = sorted(agent.lower() for agent in agents)
    digest = hashlib.sha256(",".join(normalized).encode()).hexdigest()[:16]
    message = f"*CAP agent list changed*\nDelegation now lists {len(agents)} agents.\n🔗 Delegation {_link(DELEGATION)}"
    alert_on_change(
        CACHE_KEY_AGENT_SET,
        f"{len(agents)}:{digest}",
        Alert(AlertSeverity.LOW, message, PROTOCOL),
        alert_on_first=False,
    )


def load_agents(client: Any) -> tuple[LenderParams, list[AgentState]]:
    """Read Lender settings and every agent's position at one Mainnet block.

    Costs three RPC calls whatever the number of agents: the block number,
    ``Delegation.agents()``, and one Multicall3 call for everything else.

    Args:
        client: Mainnet Web3 client.

    Returns:
        Lender settings and one state per agent listed by Delegation.
    """
    block_number = int(client.eth.block_number)
    lender = client.eth.contract(address=LENDER, abi=load_abi("protocols/cap/abi/Lender.json"))
    delegation = client.eth.contract(address=DELEGATION, abi=load_abi("protocols/cap/abi/Delegation.json"))
    agents = list(delegation.functions.agents().call(block_identifier=block_number))
    logger.info("Loading %s CAP agents at block=%s", len(agents), block_number)

    calls = [Call(lender, "targetHealth"), Call(lender, "grace")]
    calls += [Call(lender, "agent", (agent,)) for agent in agents]
    target_health, grace, *positions = aggregate3(client, calls, block_number)

    states = []
    for agent, position in zip(agents, positions, strict=True):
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
    return LenderParams(target_health=int(target_health), grace=int(grace)), states


def main() -> None:
    """Check every CAP agent's health on Mainnet."""
    client = ChainManager.get_client(Chain.MAINNET)
    params, agents = load_agents(client)
    check_agent_set([agent.address for agent in agents])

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
        check_agent_health(agent, params)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
