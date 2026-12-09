"""Observe direct role changes, siUSD exit pauses, and emergency withdrawals."""

from collections.abc import Callable

from eth_utils import to_checksum_address
from web3 import Web3

from protocols.infinifi.common import (
    CORE,
    EMERGENCY_WITHDRAWAL,
    GATEWAY,
    SIUSD,
    address_link,
    chunk_ranges,
    event,
    live_event_cutover_block,
    require_delivery,
    token_amount,
    transaction_hash,
    tx_link,
    usd,
    view,
)
from utils.alert import Alert, AlertSeverity
from utils.cache import (
    cache_filename,
    get_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.access")

_TIMELOCK_ROLE_SENDERS = frozenset(
    {
        "0x3d18480cc32b6ab3b833dcabd80e76cfd41c48a9",  # 7-day governance timelock
        "0xee529a21cea25efdf527e85bb4c597603e14ccfc",  # 90-day governance-token timelock
    }
)
WITHDRAWAL_PAUSE_CONTRACTS = (SIUSD, GATEWAY)

_ROLE_NAMES = (
    "GOVERNOR",
    "PAUSE",
    "UNPAUSE",
    "PROTOCOL_PARAMETERS",
    "MINOR_ROLES_MANAGER",
    "ENTRY_POINT",
    "RECEIPT_TOKEN_MINTER",
    "RECEIPT_TOKEN_BURNER",
    "LOCKED_TOKEN_MANAGER",
    "TRANSFER_RESTRICTOR",
    "FARM_MANAGER",
    "MANUAL_REBALANCER",
    "PERIODIC_REBALANCER",
    "EMERGENCY_WITHDRAWAL",
    "FARM_SWAP_CALLER",
    "ORACLE_MANAGER",
    "FINANCE_MANAGER",
    "ACCRUE_YIELD",
    "PROPOSER_ROLE",
    "EXECUTOR_ROLE",
    "CANCELLER_ROLE",
    "OUTLAND_PORTAL",
    "OUTLAND_KEEPER",
)
_CRITICAL_NAMES = {
    "GOVERNOR",
    "PROTOCOL_PARAMETERS",
    "RECEIPT_TOKEN_MINTER",
    "RECEIPT_TOKEN_BURNER",
    "LOCKED_TOKEN_MANAGER",
    "OUTLAND_PORTAL",
    "OUTLAND_KEEPER",
}


def role_hash(name: str) -> bytes:
    """Return ``keccak256(name)``, which is how CoreRoles derives a role id."""
    return bytes(Web3.keccak(text=name))


# INFI has its own token admin, minter, and burner. Receipt-token roles control iUSD.
_INFI_TOKEN_ROLES = frozenset(
    role_hash(name) for name in ("GOVERNANCE_TOKEN_ADMIN", "GOVERNANCE_TOKEN_MINTER", "GOVERNANCE_TOKEN_BURNER")
)

ROLE_NAMES: dict[bytes, str] = {role_hash(name): name for name in _ROLE_NAMES}
ROLE_NAMES[bytes(32)] = "DEFAULT_ADMIN_ROLE"
CRITICAL_ROLES = {role_hash(name) for name in _CRITICAL_NAMES} | {bytes(32)}

_PAUSE_ABI = [
    event("Paused", [("account", "address", False)]),
    event("Unpaused", [("account", "address", False)]),
]
_ROLE_ABI = [
    event(
        "RoleGranted",
        [("role", "bytes32", True), ("account", "address", True), ("sender", "address", True)],
    ),
    event(
        "RoleRevoked",
        [("role", "bytes32", True), ("account", "address", True), ("sender", "address", True)],
    ),
]
_EMERGENCY_ABI = [
    event(
        "EmergencyWithdraw",
        [("timestamp", "uint256", True), ("farm", "address", False), ("amount", "uint256", False)],
    )
]


def role_label(role: bytes) -> str:
    """Return the CoreRoles name for a role id, or its hex when it is unknown."""
    return ROLE_NAMES.get(bytes(role), "0x" + bytes(role).hex())


def role_severity(role: bytes) -> AlertSeverity:
    """Return how loudly a change to ``role`` should alert.

    Args:
        role: Role id, ``keccak256`` of its CoreRoles name.

    Returns:
        Critical for minters, burners, the governor, protocol parameters, the
        outland roles, the locking manager, and the
        default admin. High for every other role.
    """
    if bytes(role) in CRITICAL_ROLES:
        return AlertSeverity.CRITICAL
    return AlertSeverity.HIGH


def role_message(log: dict) -> tuple[str, AlertSeverity]:
    """Describe a role event.

    Args:
        log: A decoded ``RoleGranted`` or ``RoleRevoked`` log.

    Returns:
        Alert text and its severity.
    """
    args = log["args"]
    name = log["event"]
    verb = "granted to" if name == "RoleGranted" else "revoked from"
    severity = role_severity(args["role"])
    mark = "🚨" if severity == AlertSeverity.CRITICAL else "⚠️"
    text = (
        f"{mark} *Infinifi Role {name.removeprefix('Role')}*\n\n"
        f"{role_label(args['role'])} {verb} {address_link(args['account'])}.\n"
        f"Sender: {address_link(args['sender'])}\n"
        f"Core: {address_link(CORE)}\n"
        f"Transaction: {tx_link(transaction_hash(log))}\n\n"
        "This did not emergency-dispatch. A keeper rotation is not a booked loss."
    )
    return text, severity


def pause_message(contract: str, log: dict) -> str:
    """Describe a pause or unpause.

    Args:
        contract: Contract that emitted the event.
        log: Decoded ``Paused`` or ``Unpaused`` log.

    Returns:
        Alert text.
    """
    account = to_checksum_address(log["args"]["account"])
    route = "siUSD Vault Withdrawals" if contract == SIUSD else "Gateway siUSD Unstaking"
    state = "Paused" if log["event"] == "Paused" else "Unpaused"
    return (
        f"⚠️ *Infinifi {route} {state}*\n\n"
        f"Contract: {address_link(contract)}\n"
        f"Account: {address_link(account)}\n"
        f"Transaction: {tx_link(transaction_hash(log))}"
    )


def emergency_amount(client: Web3Client, farm: str, raw: int, block_number: int) -> str:
    """Format an emergency-withdraw amount in the farm asset's decimals.

    Args:
        client: Ethereum RPC client.
        farm: Farm the assets were pulled from.
        raw: ``amount`` from the event.
        block_number: Block to read the asset's decimals at.

    Returns:
        A dollar figure when the farm's asset token can be read, otherwise the
        raw integer so a failed metadata read still shows the size.
    """
    try:
        asset = (
            client.get_contract(farm, [view("assetToken", ["address"])])
            .functions.assetToken()
            .call(block_identifier=block_number)
        )
        decimals = int(
            client.get_contract(asset, [view("decimals", ["uint8"])])
            .functions.decimals()
            .call(block_identifier=block_number)
        )
    except Exception as error:
        logger.warning("Could not read decimals for farm %s: %s", farm, error)
        return f"{raw} raw units"
    return usd(token_amount(raw, decimals))


def emergency_message(log: dict, amount: str) -> str:
    """Describe an ``EmergencyWithdraw``.

    Args:
        log: Decoded event.
        amount: Already formatted amount, from :func:`emergency_amount`.

    Returns:
        Alert text.
    """
    return (
        "🚨 *Infinifi Emergency Withdraw*\n\n"
        f"EmergencyWithdrawal pulled {amount} from {address_link(log['args']['farm'])}.\n"
        f"Contract: {address_link(EMERGENCY_WITHDRAWAL)}\n"
        f"Transaction: {tx_link(transaction_hash(log))}\n\n"
        "This does not emergency-dispatch. Confirm the withdrawal before zeroing Morpho caps. "
        "Routine farm recovery uses this function."
    )


def _names(abi: list[dict]) -> list[str]:
    return [item["name"] for item in abi if item.get("type") == "event"]


def scan_events(
    client: Web3Client,
    address: str,
    abi: list[dict],
    block_number: int,
    cursor_suffix: str,
    on_log: Callable[[dict], None],
) -> None:
    """Alert on events since the cursor, then advance it.

    The first observation records the cursor and calls nothing. Later runs call
    ``on_log`` for each log and move the cursor only after every call returns,
    so a failed alert is retried next run.

    Args:
        client: Ethereum RPC client.
        address: Contract to scan.
        abi: ABI containing only the events to read.
        block_number: Finalized block to scan through.
        cursor_suffix: Distinguishes two cursors on one contract.
        on_log: Called once per decoded log, in execution order.

    Raises:
        ValueError: The cached cursor is ahead of the finalized block.
    """
    cursor_key = f"{PROTOCOL}_access_block_{address.lower()}_{cursor_suffix}"
    previous = int(get_last_value_for_key_from_file(cache_filename, cursor_key) or 0)
    if previous > block_number:
        cutover = live_event_cutover_block()
        if cutover and block_number == cutover - 1:
            return
        raise ValueError(f"{address} {cursor_suffix} cursor {previous} is ahead of block {block_number}")
    if not previous:
        write_last_value_with_timestamp_to_file(cache_filename, cursor_key, block_number)
        return
    contract = client.get_contract(address, abi)
    logs: list[dict] = []
    for start, end in chunk_ranges(previous + 1, block_number):
        for name in _names(abi):
            logs.extend(getattr(contract.events, name)().get_logs(from_block=start, to_block=end))
    logs.sort(key=lambda entry: (entry["blockNumber"], entry["logIndex"]))
    for log in logs:
        on_log(log)
    write_last_value_with_timestamp_to_file(cache_filename, cursor_key, block_number)


def build_access_alert(client: Web3Client, address: str, log: dict) -> Alert | None:
    """Render a verified access event using the same policy for live and finalized delivery."""
    name = log["event"]
    args = log["args"]
    if name in {"RoleGranted", "RoleRevoked"}:
        if args["sender"].lower() in _TIMELOCK_ROLE_SENDERS or bytes(args["role"]) in _INFI_TOKEN_ROLES:
            return None
        message, severity = role_message(log)
    elif name in {"Paused", "Unpaused"} and address in WITHDRAWAL_PAUSE_CONTRACTS:
        message, severity = pause_message(address, log), AlertSeverity.HIGH
    elif name == "EmergencyWithdraw":
        farm = to_checksum_address(args["farm"])
        amount = emergency_amount(client, farm, int(args["amount"]), int(log["blockNumber"]))
        message, severity = emergency_message(log, amount), AlertSeverity.CRITICAL
    else:
        return None
    return Alert(severity, message, PROTOCOL, dispatch=False)


def main() -> None:
    """Scan access events through the block before live delivery takes ownership."""
    client = ChainManager.get_client(Chain.MAINNET)
    finalized = int(client.eth.get_block("finalized")["number"])
    cutover = live_event_cutover_block()
    block_number = min(finalized, cutover - 1) if cutover else finalized
    completion_key = f"{PROTOCOL}_access_live_cutover"
    if cutover and int(get_last_value_for_key_from_file(cache_filename, completion_key) or 0) == cutover:
        return
    try:
        watches = [
            (CORE, _ROLE_ABI, "roles"),
            (EMERGENCY_WITHDRAWAL, _EMERGENCY_ABI, "withdraw"),
        ]
        watches.extend((contract, _PAUSE_ABI, "pause") for contract in WITHDRAWAL_PAUSE_CONTRACTS)
        for address, abi, suffix in watches:

            def on_log(log: dict, address: str = address) -> None:
                if alert := build_access_alert(client, address, log):
                    require_delivery(alert)

            scan_events(client, address, abi, block_number, suffix, on_log)
        if cutover and block_number == cutover - 1:
            write_last_value_with_timestamp_to_file(cache_filename, completion_key, cutover)
    except Exception as error:
        logger.error("Access monitor failed: %s", error)
        send_error_message(f"Infinifi access monitor failed at block {block_number}: {error}", PROTOCOL)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
