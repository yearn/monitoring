"""Monitor the health of CAP borrowers and the underwriter collateral behind them.

Alerts and docs use the names of Cap's app: a borrower borrows cUSD reserve
assets, and an underwriter delegates the collateral that is slashed if the
borrower does not repay. Cap's contracts call a borrower address an agent
(``Lender.agent()``, ``Delegation.agents()``) and an underwriter a delegator or
restaker, and the code keeps "agent" where it reads those contracts. One
borrower can have several agent addresses, each backed by one underwriter.

The Lender reports each agent's debt, coverage and health (liquidation
threshold times coverage over debt, in ray). The Lender only lets anyone open or
execute a liquidation while health is below 1.0, so the CRITICAL health alert is
also the liquidation alert; reading ``liquidationStart`` would add nothing earlier.

Coverage is the smallest of several limits, one of which is the agent's
slashable collateral, so it never exceeds it. A liquidation pays the liquidator
out of slashable collateral, not coverage. Coverage below debt and slashable
collateral below debt are therefore alerted as two states: only the second
means a liquidation can no longer repay the loan.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from web3 import Web3

from protocols.cap.agent_directory import agent_info, agent_label
from protocols.cap.common import alert_on_list_change
from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity
from utils.breach import band_severity, latched, update_breach
from utils.chains import Chain
from utils.formatting import address_link
from utils.logger import get_logger
from utils.multicall import Call, aggregate3, block_number_call
from utils.runner import run_checks
from utils.web3_wrapper import ChainManager

PROTOCOL = "cap"
LENDER = "0x15622c3dbbc5614E6DFa9446603c1779647f01FC"
DELEGATION = "0xF3E3Eae671000612CE3Fd15e1019154C1a4d693F"

RAY = 10**27
# Lender.agent() values are USD with the oracle's 8 decimals.
USD_DECIMALS = 8
# The risk report asks for a watch below Cap's target health of 1.25. Live
# agents sit just under that, so the LOW tier starts a little lower.
HEALTH_WATCH_THRESHOLD = Decimal("1.20")
# Health below this sends a HIGH alert, leaving room under target health.
HEALTH_HIGH_THRESHOLD = Decimal("1.10")
# Below 1.0 anyone can open a liquidation against the agent.
HEALTH_CRITICAL_THRESHOLD = Decimal("1.0")
# A level already alerted holds until health recovers past its limit by this
# much, so an agent hovering at a limit does not alert on every dip.
HEALTH_RECOVERY_MARGIN = Decimal("0.02")
# A shortfall holds until coverage, or slashable collateral, exceeds debt by this share.
COVERAGE_RECOVERY_MARGIN = Decimal("0.02")
# Whether slashable collateral below debt on a non-dust position triggers
# emergency withdrawal. Off: every other agent alert only notifies, and the
# collateral is priced by the Cap oracle. This is the one agent state where
# the underwriter's collateral no longer absorbs the whole loss, so turn this on to exit on it.
DISPATCH_ON_SLASHABLE_SHORTFALL = False
# Debt under this floor stays LOW at any health: a residual position is watched
# without a liquidation page.
DUST_DEBT = 10_000 * 10**USD_DECIMALS

DETAIL_DUST = "dust"
# Coverage is below debt, but slashable collateral still covers a liquidation.
DETAIL_SHORTFALL = "shortfall"
# Slashable collateral is below debt: a liquidation cannot repay the loan.
DETAIL_UNBACKED = "unbacked"

CACHE_KEY_AGENT_PREFIX = "CAP_AGENT_"
CACHE_KEY_AGENT_SET = "CAP_AGENT_SET"
CACHE_KEY_AGENT_READ = "CAP_AGENT_READ"

logger = get_logger("cap_agents")


@dataclass(frozen=True)
class AgentState:
    """One agent's position as reported by the Lender."""

    address: str
    total_delegation: int
    total_slashable_collateral: int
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


def health_level(
    agent: AgentState, previous: AlertSeverity | None = None, previous_detail: str = ""
) -> tuple[AlertSeverity | None, str]:
    """Return the severity and state of an agent's position.

    Agents without debt are healthy. Debt below ``DUST_DEBT`` is at most LOW. A
    liquidatable agent is CRITICAL with the ``DETAIL_UNBACKED`` state when its
    slashable collateral is below its debt, or else ``DETAIL_SHORTFALL`` when its
    coverage is, so each alerts again after the liquidation alert.

    Args:
        agent: Current agent position.
        previous: Severity currently latched for this agent.
        previous_detail: State currently latched for this agent.

    Returns:
        The severity, or None when healthy, and ``""``, ``DETAIL_DUST``,
        ``DETAIL_SHORTFALL`` or ``DETAIL_UNBACKED``.
    """
    if agent.total_debt == 0:
        return None, ""
    health = _ray(agent.health)
    if agent.total_debt < DUST_DEBT:
        limit = HEALTH_WATCH_THRESHOLD + (HEALTH_RECOVERY_MARGIN if previous is not None else Decimal(0))
        return (AlertSeverity.LOW, DETAIL_DUST) if health < limit else (None, "")
    severity = band_severity(
        health,
        previous,
        high=HEALTH_HIGH_THRESHOLD,
        critical=HEALTH_CRITICAL_THRESHOLD,
        low=HEALTH_WATCH_THRESHOLD,
        margin=HEALTH_RECOVERY_MARGIN,
    )
    if severity is AlertSeverity.CRITICAL:
        debt = Decimal(agent.total_debt)
        margin = COVERAGE_RECOVERY_MARGIN if previous_detail == DETAIL_UNBACKED else Decimal(0)
        if Decimal(agent.total_slashable_collateral) < debt * (1 + margin):
            return severity, DETAIL_UNBACKED
        # An unbacked agent was below debt on coverage too, so it holds this state as well.
        margin = COVERAGE_RECOVERY_MARGIN if previous_detail in {DETAIL_SHORTFALL, DETAIL_UNBACKED} else Decimal(0)
        if Decimal(agent.total_delegation) < debt * (1 + margin):
            return severity, DETAIL_SHORTFALL
    return severity, ""


def _health_alert(agent: AgentState, params: LenderParams, severity: AlertSeverity, detail: str) -> Alert:
    """Build the alert for an agent at ``severity`` in state ``detail``."""
    dispatch = False
    if detail == DETAIL_DUST:
        title = "CAP borrower dust debt"
        floor = HEALTH_WATCH_THRESHOLD
        note = f"Debt is below the {_usd(DUST_DEBT)} floor, so this stays LOW until the position is closed or grows.\n"
    elif detail == DETAIL_UNBACKED:
        title = "CAP BORROWER SLASHABLE COLLATERAL BELOW DEBT"
        floor = HEALTH_CRITICAL_THRESHOLD
        shortfall = max(agent.total_debt - agent.total_slashable_collateral, 0)
        note = (
            f"Slashable collateral is {_usd(shortfall)} short of debt. A liquidation recovers at most the "
            "slashable collateral, so cUSD reserves carry the rest.\n"
        )
        dispatch = DISPATCH_ON_SLASHABLE_SHORTFALL
    elif detail == DETAIL_SHORTFALL:
        title = "CAP BORROWER COVERAGE BELOW DEBT"
        floor = HEALTH_CRITICAL_THRESHOLD
        shortfall = max(agent.total_debt - agent.total_delegation, 0)
        note = (
            f"Coverage is {_usd(shortfall)} short of debt. Slashable collateral still exceeds debt, "
            "so a liquidation can repay this loan.\n"
        )
    elif severity is AlertSeverity.CRITICAL:
        title = "CAP BORROWER LIQUIDATABLE"
        floor = HEALTH_CRITICAL_THRESHOLD
        note = (
            f"Anyone can now open a liquidation. It becomes executable {params.grace / 3600:g}h after opening, "
            "or at once in an emergency liquidation.\n"
        )
    elif severity is AlertSeverity.HIGH:
        title = "CAP borrower health low"
        floor = HEALTH_HIGH_THRESHOLD
        note = ""
    else:
        title = "CAP borrower health below target"
        floor = HEALTH_WATCH_THRESHOLD
        note = ""
    info = agent_info(agent.address)
    backing = f"Underwriter: {info.underwriter}\nCollateral: {info.collateral}\n" if info else ""
    cap_page = f"🔗 Cap [{info.name}]({info.page})\n" if info else ""
    message = (
        f"*{title}*\n"
        f"Borrower: {agent_label(agent.address)}\n"
        f"{backing}"
        f"Health: {_ray(agent.health):.3f}\n"
        f"Debt: {_usd(agent.total_debt)}\n"
        f"Coverage: {_usd(agent.total_delegation)}\n"
        f"Slashable collateral: {_usd(agent.total_slashable_collateral)}\n"
        f"LTV: {_ray(agent.ltv):.2%} (liquidation threshold {_ray(agent.liquidation_threshold):.0%})\n"
        f"{note}"
        f"Alert floor: {floor}; Cap target health: {_ray(params.target_health):.2f}\n"
        f"{cap_page}"
        f"🔗 Lender {address_link(LENDER)}"
    )
    # The underwriter's collateral absorbs a borrower default before cUSD holders do, so
    # these notify without triggering emergency withdrawal. Slashable collateral
    # below debt follows DISPATCH_ON_SLASHABLE_SHORTFALL.
    return Alert(severity, message, PROTOCOL, dispatch=dispatch)


def check_agent_health(agent: AgentState, params: LenderParams) -> None:
    """Alert when an agent's health falls through a floor, or its coverage or slashable collateral falls below debt.

    Each agent alerts once per level and again when its state changes. HIGH and
    CRITICAL repeat while they last (see ``utils.alert_reminder``).

    Args:
        agent: Current agent position.
        params: Lender liquidation settings.
    """
    key = f"{CACHE_KEY_AGENT_PREFIX}{agent.address.lower()}"
    severity, detail = health_level(agent, *latched(key))
    alert = None if severity is None else _health_alert(agent, params, severity, detail)
    update_breach(key, alert, detail)


def check_agent_set(agents: list[str]) -> None:
    """Alert when Delegation's agent list changes, naming each added and removed address.

    The first run stores the list silently.

    Args:
        agents: Agent addresses from ``Delegation.agents()``, including reads that reverted.
    """

    def build_alert(added: list[str], removed: list[str]) -> Alert:
        lines = ["*CAP borrower list changed*", f"Delegation now lists {len(set(agents))} borrower addresses."]
        for title, changed in ("Added:", added), ("Removed:", removed):
            if changed:
                lines.append(title)
                lines.extend(f"- {agent_label(Web3.to_checksum_address(agent))}" for agent in changed)
        lines.append(f"🔗 Delegation {address_link(DELEGATION)}")
        return Alert(AlertSeverity.LOW, "\n".join(lines), PROTOCOL)

    alert_on_list_change(CACHE_KEY_AGENT_SET, agents, build_alert)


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
            "*CAP borrower read failed*\n"
            + "\n".join(f"- {agent_label(display[agent])}" for agent in names)
            + "\nLender.agent() reverted, so these borrowers were not health-checked. The others were still checked.\n"
            f"🔗 Lender {address_link(LENDER)}"
        )
        # A stale collateral or reserve price reverts the view. That is a signal,
        # not by itself a cUSD solvency event.
        alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    update_breach(CACHE_KEY_AGENT_READ, alert, ",".join(names))


def load_agents(client: Any) -> tuple[LenderParams, list[AgentState], list[str]]:
    """Read Lender settings and every agent's position at one Mainnet block.

    Costs two RPC calls whatever the number of agents: one multicall for the
    block number and ``Delegation.agents()``, and one at that block for everything else.
    A reverting ``agent()`` is returned in the failed list and does not drop the others.
    ``ViewLogic.agent`` calls ``Oracle.getPrice`` for the borrowed reserve and, through
    the network middleware, for the collateral, and that call reverts when the feed is stale.

    Args:
        client: Mainnet Web3 client.

    Returns:
        Lender settings, one state per agent whose read succeeded, and the agents whose read reverted.
    """
    lender = client.eth.contract(address=LENDER, abi=load_abi("protocols/cap/abi/Lender.json"))
    delegation = client.eth.contract(address=DELEGATION, abi=load_abi("protocols/cap/abi/Delegation.json"))
    block_number, agents = aggregate3(client, [block_number_call(client), Call(delegation, "agents")], "latest")
    block_number, agents = int(block_number), list(agents)
    logger.info("Loading %s CAP borrower addresses at block=%s", len(agents), block_number)

    calls = [Call(lender, "targetHealth"), Call(lender, "grace")]
    calls += [Call(lender, "agent", (agent,), allow_failure=True) for agent in agents]
    target_health, grace, *positions = aggregate3(client, calls, block_number)

    states = []
    failed = []
    for agent, position in zip(agents, positions, strict=True):
        if position is None:
            failed.append(agent)
            continue
        delegation_value, slashable, debt, ltv, liquidation_threshold, health = (int(value) for value in position)
        states.append(
            AgentState(
                address=agent,
                total_delegation=delegation_value,
                total_slashable_collateral=slashable,
                total_debt=debt,
                ltv=ltv,
                liquidation_threshold=liquidation_threshold,
                health=health,
            )
        )
    if failed:
        logger.warning("CAP Lender.agent() reverted for borrowers %s", ", ".join(failed))
    return LenderParams(target_health=int(target_health), grace=int(grace)), states, failed


def main() -> None:
    """Check every CAP agent's health on Mainnet."""
    client = ChainManager.get_client(Chain.MAINNET)
    params, agents, failed = load_agents(client)

    borrowers = [agent for agent in agents if agent.total_debt > 0]
    total_debt = sum(agent.total_debt for agent in borrowers)
    total_coverage = sum(agent.total_delegation for agent in borrowers)
    lowest = min(borrowers, key=lambda agent: agent.health, default=None)
    logger.info(
        "CAP borrowers: %s addresses listed, %s borrowing, debt=%s coverage=%s debt/coverage=%s lowest health=%s (%s)",
        len(agents),
        len(borrowers),
        _usd(total_debt),
        _usd(total_coverage),
        f"{Decimal(total_debt) / Decimal(total_coverage):.3f}" if total_coverage else "n/a",
        f"{_ray(lowest.health):.3f}" if lowest else "n/a",
        lowest.address if lowest else "n/a",
    )

    checks: list[tuple[str, Callable[[], None]]] = [
        ("borrower reads", lambda: check_agent_reads(failed)),
        # A failed read is still a listed agent. Dropping it here would look like removal.
        ("borrower list", lambda: check_agent_set([agent.address for agent in agents] + failed)),
    ]
    checks += [(f"health {agent.address}", lambda agent=agent: check_agent_health(agent, params)) for agent in agents]
    run_checks(checks, "CAP borrowers")


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
