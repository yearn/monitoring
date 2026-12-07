"""Monitor the health of CAP borrowing agents and their restaker coverage.

Agents borrow cUSD reserve assets against collateral that restakers delegate to
them. The Lender reports each agent's debt, coverage and health (liquidation
threshold times coverage over debt, in ray). Below 1.0 anyone can open a
liquidation; after the Lender's grace period it can be executed.
"""

import hashlib
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity
from utils.alert_latch import alert_on_change, alert_on_escalation
from utils.chains import Chain
from utils.logger import get_logger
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
# Below 1.0 the agent can be liquidated.
HEALTH_CRITICAL_THRESHOLD = Decimal("1.0")

CACHE_KEY_AGENT_HEALTH_PREFIX = "CAP_AGENT_HEALTH_"
CACHE_KEY_AGENT_LIQUIDATION_PREFIX = "CAP_AGENT_LIQUIDATION_"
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
    liquidation_start: int


@dataclass(frozen=True)
class LenderParams:
    """Lender-wide liquidation settings."""

    target_health: int
    grace: int
    expiry: int


def _to_int(value: Any, label: str) -> int:
    """Convert an RPC response to int and fail with field context when absent."""
    if value is None:
        raise RuntimeError(f"CAP agents RPC returned no value for {label}")
    return int(value)


def _ray(value: int) -> Decimal:
    """Convert a ray (1e27) value to Decimal."""
    return Decimal(value) / Decimal(RAY)


def _usd(raw_value: int) -> str:
    """Format an 8-decimal USD amount."""
    return f"${Decimal(raw_value) / Decimal(10**USD_DECIMALS):,.0f}"


def _link(address: str) -> str:
    """Return a Markdown Etherscan link showing the full address."""
    return f"[{address}](https://etherscan.io/address/{address})"


def _utc(timestamp: int) -> str:
    """Format a Unix timestamp as UTC."""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(timestamp))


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


def _position_lines(agent: AgentState) -> str:
    """Describe an agent's position for alert messages."""
    return (
        f"Agent: {_link(agent.address)}\n"
        f"Health: {_ray(agent.health):.3f}\n"
        f"Debt: {_usd(agent.total_debt)}\n"
        f"Coverage: {_usd(agent.total_delegation)}\n"
        f"LTV: {_ray(agent.ltv):.2%} (liquidation threshold {_ray(agent.liquidation_threshold):.0%})"
    )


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
        message = (
            f"*{title}*\n"
            f"{_position_lines(agent)}\n"
            f"Alert floor: {floor}; Cap target health: {_ray(params.target_health):.2f}\n"
            f"🔗 Lender {_link(LENDER)}"
        )
        # Restaker collateral absorbs an agent default before cUSD holders do, so
        # this notifies without triggering emergency withdrawal.
        alert = Alert(severity, message, PROTOCOL, dispatch=False)
    alert_on_escalation(f"{CACHE_KEY_AGENT_HEALTH_PREFIX}{agent.address.lower()}", rank, alert)


def liquidation_active(agent: AgentState, params: LenderParams, now: int) -> bool:
    """Return whether the agent has debt and an opened liquidation that has not expired.

    The Lender keeps ``liquidationStart`` after a liquidation expires or the debt is
    repaid, so a non-zero start alone is not an active liquidation.
    """
    start = agent.liquidation_start
    return start > 0 and agent.total_debt > 0 and now < start + params.expiry


def check_liquidation_opened(agent: AgentState, params: LenderParams, now: int) -> None:
    """Alert once per active liquidation, before its grace period ends.

    Args:
        agent: Current agent position.
        params: Lender liquidation settings.
        now: Timestamp of the pinned block.
    """
    start = agent.liquidation_start
    active = liquidation_active(agent, params, now)
    alert = None
    if active:
        message = (
            "*CAP agent liquidation opened*\n"
            f"{_position_lines(agent)}\n"
            f"Opened: {_utc(start)}\n"
            f"Executable from: {_utc(start + params.grace)}\n"
            f"Expires: {_utc(start + params.expiry)}\n"
            f"🔗 Lender {_link(LENDER)}"
        )
        alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    alert_on_change(
        f"{CACHE_KEY_AGENT_LIQUIDATION_PREFIX}{agent.address.lower()}",
        str(start) if active else "",
        alert,
    )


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


def load_agents(client: Any) -> tuple[int, LenderParams, list[AgentState]]:
    """Read Lender settings and every agent's position at one Mainnet block.

    Args:
        client: Mainnet Web3 client supporting batch requests.

    Returns:
        The block timestamp, Lender settings and one state per agent listed by Delegation.
    """
    block_number = _to_int(client.eth.block_number, "latest block number")
    block_timestamp = int(client.eth.get_block(block_number)["timestamp"])
    lender = client.eth.contract(address=LENDER, abi=load_abi("protocols/cap/abi/Lender.json"))
    delegation = client.eth.contract(address=DELEGATION, abi=load_abi("protocols/cap/abi/Delegation.json"))
    agents = list(delegation.functions.agents().call(block_identifier=block_number))
    logger.info("Loading %s CAP agents at block=%s", len(agents), block_number)

    with client.batch_requests() as batch:
        batch.add(lender.functions.targetHealth().call(block_identifier=block_number))
        batch.add(lender.functions.grace().call(block_identifier=block_number))
        batch.add(lender.functions.expiry().call(block_identifier=block_number))
        for agent in agents:
            batch.add(lender.functions.agent(agent).call(block_identifier=block_number))
            batch.add(lender.functions.liquidationStart(agent).call(block_identifier=block_number))
        responses = batch.execute()

    params = LenderParams(
        target_health=_to_int(responses[0], "Lender targetHealth"),
        grace=_to_int(responses[1], "Lender grace"),
        expiry=_to_int(responses[2], "Lender expiry"),
    )
    states = []
    for index, agent in enumerate(agents):
        position = responses[3 + 2 * index]
        if position is None:
            raise RuntimeError(f"CAP agents RPC returned no value for Lender.agent({agent})")
        delegation_value, _slashable, debt, ltv, liquidation_threshold, health = (int(value) for value in position)
        states.append(
            AgentState(
                address=agent,
                total_delegation=delegation_value,
                total_debt=debt,
                ltv=ltv,
                liquidation_threshold=liquidation_threshold,
                health=health,
                liquidation_start=_to_int(responses[4 + 2 * index], f"Lender.liquidationStart({agent})"),
            )
        )
    return block_timestamp, params, states


def main() -> None:
    """Check every CAP agent's health and liquidation state on Mainnet."""
    client = ChainManager.get_client(Chain.MAINNET)
    now, params, agents = load_agents(client)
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
        check_liquidation_opened(agent, params, now)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
