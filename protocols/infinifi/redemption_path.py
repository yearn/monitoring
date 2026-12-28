"""Whether an iUSD redemption can pull collateral out of the farms.

``RedeemController.redeem`` calls its ``beforeRedeemHook``, which walks its own
farm list and moves USDC through the ``ManualRebalancer``. That list is separate
from the registry's liquid farms and the team can change it. A pause on any of
the three contracts stops the flow while every farm still reports liquidity.
"""

from dataclasses import dataclass
from decimal import Decimal

from protocols.infinifi.common import FARM_REGISTRY, REDEEM_CONTROLLER, usd, view
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.formatting import address_link
from utils.logger import get_logger
from utils.multicall import Call, aggregate3
from utils.telegram import send_error_message
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.redemption_path")

# farms(uint256) has no length getter, so read this many slots and stop at the first revert.
MAX_HOOK_FARMS = 32
# Below this, liquidity that redemptions cannot use is dust.
EXCLUDED_LIQUIDITY_MIN_USD = Decimal(10_000)

_ZERO_ADDRESS = "0x" + "0" * 40
_PAUSED = view("paused", ["bool"])
_CONTROLLER_ABI = [_PAUSED, view("beforeRedeemHook", ["address"])]
_HOOK_ABI = [_PAUSED, view("manualRebalancer", ["address"]), view("farms", ["address"], ["uint256"])]
_REGISTRY_ABI = [view("isFarm", ["bool"], ["address"])]


@dataclass(frozen=True)
class RedemptionPath:
    """The contracts a redemption goes through, read at one block."""

    controller_paused: bool = False
    # None when the controller has no hook.
    hook: str | None = None
    # A pause is None when its getter could not be read.
    hook_paused: bool | None = False
    rebalancer: str | None = None
    rebalancer_paused: bool | None = False
    # Registered, unpaused farms on the hook's list. None when there is no list to read.
    farms: tuple[str, ...] | None = None
    # Registered farms on the list that are paused. The hook skips them.
    paused_farms: tuple[str, ...] = ()
    # Members of farms whose pause could not be read.
    unknown_farms: tuple[str, ...] = ()
    # Contract and getter of every failed read, for the errors channel.
    unreadable: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExcludedFarm:
    """A farm that reports liquidity a redemption cannot reach."""

    farm: str
    liquidity_usd: Decimal
    paused: bool

    @property
    def description(self) -> str:
        """Farm, amount, and the reason it is not counted."""
        reason = "paused" if self.paused else "not on the redemption hook's list"
        return f"{address_link(self.farm)}: {usd(self.liquidity_usd)}, {reason}"


def fetch_redemption_path(client: Web3Client, block_number: int) -> RedemptionPath:
    """Read the pauses and the farm list that govern redemptions.

    Args:
        client: Ethereum RPC client.
        block_number: Block used for every read.

    Returns:
        The redemption path. ``farms`` is None when the controller has no hook, or
        when the hook's list is empty or does not have the expected getters. A
        failed getter on the hook or behind it is named in ``unreadable`` and does
        not stop the other reads. A registered farm whose pause cannot be read
        stays in ``farms``.

    Raises:
        MulticallError: A RedeemController or FarmRegistry read reverted.
        ValueError: The hook lists more farms than this check reads.
    """
    controller = client.get_contract(REDEEM_CONTROLLER, _CONTROLLER_ABI)
    controller_paused, hook = aggregate3(
        client, [Call(controller, "paused"), Call(controller, "beforeRedeemHook")], block_number
    )
    if hook == _ZERO_ADDRESS:
        return RedemptionPath(controller_paused=controller_paused)

    hook_contract = client.get_contract(hook, _HOOK_ABI)
    hook_paused, rebalancer, *slots = aggregate3(
        client,
        [
            Call(hook_contract, "paused", allow_failure=True),
            Call(hook_contract, "manualRebalancer", allow_failure=True),
            *(Call(hook_contract, "farms", (index,), allow_failure=True) for index in range(MAX_HOOK_FARMS)),
        ],
        block_number,
    )
    if None not in slots:
        raise ValueError(f"redemption hook {hook} lists {MAX_HOOK_FARMS} farms or more")
    listed = list(dict.fromkeys(slots[: slots.index(None)]))

    registry = client.get_contract(FARM_REGISTRY, _REGISTRY_ABI)
    calls = [Call(registry, "isFarm", (farm,)) for farm in listed]
    # The hook never calls paused() on an unregistered entry, which may have no code.
    pausable = [*listed, rebalancer] if rebalancer else listed
    calls += [Call(client.get_contract(address, [_PAUSED]), "paused", allow_failure=True) for address in pausable]
    flags = aggregate3(client, calls, block_number)
    registered, paused = flags[: len(listed)], dict(zip(pausable, flags[len(listed) :], strict=True))
    states = [(farm, paused[farm]) for farm, known in zip(listed, registered, strict=True) if known]
    rebalancer_paused = paused[rebalancer] if rebalancer else None

    unknown_farms = tuple(farm for farm, stopped in states if stopped is None)
    unreadable = [f"{farm} paused()" for farm in unknown_farms]
    if hook_paused is None:
        unreadable.append(f"{hook} paused()")
    if not rebalancer:
        unreadable.append(f"{hook} manualRebalancer()")
    elif rebalancer_paused is None:
        unreadable.append(f"{rebalancer} paused()")
    return RedemptionPath(
        controller_paused=controller_paused,
        hook=hook,
        hook_paused=hook_paused,
        rebalancer=rebalancer,
        rebalancer_paused=rebalancer_paused,
        farms=tuple(farm for farm, stopped in states if not stopped) if listed else None,
        paused_farms=tuple(farm for farm, stopped in states if stopped),
        unknown_farms=unknown_farms,
        unreadable=tuple(unreadable),
    )


def _alert_while(key: str, breached: bool | None, alert: Alert) -> None:
    """Alert once per breach and remind while it lasts.

    An unknown state (None) sends nothing and keeps an open breach from expiring.
    A failed send is logged and retried on the next run. It must not stop the
    coverage check that follows.
    """
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, key, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if breached is None:
        write_last_value_with_timestamp_to_file(cache_filename, key, last)
        return
    if breached and last == 0:
        try:
            delivered = send_alert(alert)
        except Exception:  # noqa: BLE001 - see docstring
            logger.exception("Failed to send alert for %s", key)
            return
        if not delivered:
            return
        mark_alert_sent(key)
    elif breached:
        remind_if_due(key, alert)
    write_last_value_with_timestamp_to_file(cache_filename, key, int(breached))


def check_redemption_path(path: RedemptionPath, block_number: int) -> None:
    """Alert HIGH while a pause or a missing farm list stops redemptions reaching the farms.

    These alerts do not emergency-dispatch, and they do not change the coverage
    figure: a pause alone should not trigger a cap reduction. A pause that cannot
    be read goes to the errors channel and leaves its alert state unchanged.

    Args:
        path: The redemption path from one block.
        block_number: Block the path was read at.
    """
    hook = address_link(path.hook) if path.hook else "none"
    rebalancer = address_link(path.rebalancer) if path.rebalancer else "unknown"
    held = "Coverage, 5% of TVL, and redemption pressure alerts are on hold until the farm list can be read."
    not_reflected = "The liquid coverage figure does not reflect this."
    queued = "Redemptions are paid only from idle USDC in the RedeemController, and the rest joins the queue."
    problems = [
        (
            "controller_paused",
            path.controller_paused,
            "The RedeemController is paused. New redemptions and claims revert.",
        ),
        (
            "rebalancer_paused",
            path.rebalancer_paused,
            f"The ManualRebalancer is paused. Redemptions that need farm liquidity revert.\nRebalancer: {rebalancer}",
        ),
        ("hook_paused", path.hook_paused, f"The redemption hook is paused. {queued}"),
        ("hook_missing", path.hook is None, f"The RedeemController has no redemption hook. {queued}"),
        (
            "farms_missing",
            path.hook is not None and path.farms is None,
            "The redemption hook's farm list is empty or cannot be read. An empty list means redemptions are paid "
            "only from idle USDC. A replaced hook means this monitor needs an update.",
        ),
    ]
    for name, breached, text in problems:
        message = (
            "🚨 *Infinifi Redemptions Impaired*\n\n"
            f"{text}\n"
            f"RedeemController: {address_link(REDEEM_CONTROLLER)}\n"
            f"Hook: {hook}\n"
            f"Block: {block_number}\n\n"
            f"{held if path.farms is None else not_reflected}"
        )
        _alert_while(
            f"{PROTOCOL}_redemption_{name}", breached, Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
        )
    if path.unreadable:
        send_error_message(
            f"Infinifi redemption path reads failed at block {block_number}, alert state left unchanged: "
            + "; ".join(path.unreadable),
            PROTOCOL,
        )


def _excluded_key(farm: str) -> str:
    return f"{PROTOCOL}_redemption_excluded_{farm.lower()}"


def check_excluded_farms(excluded: tuple[ExcludedFarm, ...], reachable: tuple[str, ...], block_number: int) -> None:
    """Alert MEDIUM, once per breach, when redemptions cannot reach a farm's liquidity.

    MEDIUM alerts have no reminders, so a farm that recovers re-arms at once.

    Args:
        excluded: Farms left out of withdrawable liquidity.
        reachable: Farms confirmed to be usable or empty.
        block_number: Block the farms were read at.
    """
    for farm in reachable:
        write_last_value_with_timestamp_to_file(cache_filename, _excluded_key(farm), 0)
    for item in excluded:
        message = (
            "⚠️ *Infinifi Farm Not Usable by Redemptions*\n\n"
            f"{item.description}\n"
            "It is left out of withdrawable liquidity.\n"
            f"Block: {block_number}"
        )
        _alert_while(
            _excluded_key(item.farm),
            item.liquidity_usd >= EXCLUDED_LIQUIDITY_MIN_USD,
            Alert(AlertSeverity.MEDIUM, message, PROTOCOL, dispatch=False),
        )
