"""Observe executed InfiniFi control changes and governance-token mints.

These notifications leave emergency dispatch disabled. A mint event records the
mint itself, and its transaction provides the governance execution context.
"""

from collections.abc import Callable

from eth_utils import keccak, to_checksum_address
from web3 import Web3

from protocols.infinifi.common import (
    CORE,
    EMERGENCY_WITHDRAWAL,
    FARM_REGISTRY,
    GATEWAY,
    GOVERNANCE_TOKEN,
    LOCKING_CONTROLLER,
    ORACLE_IUSD,
    REDEEM_CONTROLLER,
    SIUSD,
    UNWINDING_MODULE,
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

ZERO = "0x0000000000000000000000000000000000000000"
MINT_CONTROLLER = to_checksum_address("0x49877d937B9a00d50557bdC3D87287b5c3a4C256")
YIELD_SHARING = to_checksum_address("0x0D5DBF208A9A7540018D204A9A0Ad08A091407E5")
# Proxy in front of YIELD_SHARING. Pause events emit from whichever address was called.
YIELD_SHARING_PROXY = to_checksum_address("0x90E91f5bfD9a0a4d925BF30b512add8cD2bbAE3b")

_ROLE_NAMES = (
    "GOVERNOR",
    "PAUSE",
    "UNPAUSE",
    "PROTOCOL_PARAMETERS",
    "MINOR_ROLES_MANAGER",
    "ENTRY_POINT",
    "RECEIPT_TOKEN_MINTER",
    "RECEIPT_TOKEN_BURNER",
    "GOVERNANCE_TOKEN_MINTER",
    "GOVERNANCE_TOKEN_BURNER",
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
    "GOVERNANCE_TOKEN_MINTER",
    "GOVERNANCE_TOKEN_BURNER",
    "LOCKED_TOKEN_MANAGER",
    "OUTLAND_PORTAL",
    "OUTLAND_KEEPER",
}


def role_hash(name: str) -> bytes:
    """Return ``keccak256(name)``, which is how CoreRoles derives a role id."""
    return bytes(Web3.keccak(text=name))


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
    event(
        "RoleAdminChanged",
        [
            ("role", "bytes32", True),
            ("previousAdminRole", "bytes32", True),
            ("newAdminRole", "bytes32", True),
        ],
    ),
]
_EMERGENCY_ABI = [
    event(
        "EmergencyWithdraw",
        [("timestamp", "uint256", True), ("farm", "address", False), ("amount", "uint256", False)],
    )
]
_TRANSFER_ABI = [
    event(
        "Transfer",
        [("from", "address", True), ("to", "address", True), ("value", "uint256", False)],
    )
]
_GATEWAY_ABI = [
    event("AddressSet", [("timestamp", "uint256", False), ("name", "string", True), ("_address", "address", False)])
]
_LOCKING_CONTROLLER_TOPIC = keccak(text="lockingController")
_REGISTRY_ABI = [view("getFarms", ["address[]"])]

# Contracts whose pause state matters and that are not themselves farms.
_SYSTEM_CONTRACTS = (
    LOCKING_CONTROLLER,
    UNWINDING_MODULE,
    SIUSD,
    ORACLE_IUSD,
    REDEEM_CONTROLLER,
    EMERGENCY_WITHDRAWAL,
    FARM_REGISTRY,
    GATEWAY,
    MINT_CONTROLLER,
    YIELD_SHARING,
    YIELD_SHARING_PROXY,
)


def role_label(role: bytes) -> str:
    """Return the CoreRoles name for a role id, or its hex when it is unknown."""
    return ROLE_NAMES.get(bytes(role), "0x" + bytes(role).hex())


def role_severity(role: bytes) -> AlertSeverity:
    """Return how loudly a change to ``role`` should alert.

    Args:
        role: Role id, ``keccak256`` of its CoreRoles name.

    Returns:
        Critical for minters, burners, the governor, protocol parameters, the
        outland roles, the locking and governance-token managers, and the
        default admin. High for every other role.
    """
    if bytes(role) in CRITICAL_ROLES:
        return AlertSeverity.CRITICAL
    return AlertSeverity.HIGH


def role_message(log: dict) -> tuple[str, AlertSeverity]:
    """Describe a role event.

    Args:
        log: A decoded ``RoleGranted``, ``RoleRevoked``, or ``RoleAdminChanged`` log.

    Returns:
        Alert text and its severity. Changing a role's admin is always critical.
    """
    args = log["args"]
    name = log["event"]
    if name == "RoleAdminChanged":
        text = (
            "🚨 *Infinifi Role Admin Changed*\n\n"
            f"Role {role_label(args['role'])} admin changed from {role_label(args['previousAdminRole'])} "
            f"to {role_label(args['newAdminRole'])}.\n"
            f"Core: {address_link(CORE)}\n"
            f"Transaction: {tx_link(transaction_hash(log))}"
        )
        return text, AlertSeverity.CRITICAL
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
    account = args_account(log)
    return (
        f"⚠️ *Infinifi {log['event']}*\n\n"
        f"{address_link(contract)} was {log['event'].lower()} by {address_link(account)}.\n"
        f"Transaction: {tx_link(transaction_hash(log))}"
    )


def args_account(log: dict) -> str:
    """Return the account argument of a pause event."""
    return to_checksum_address(log["args"]["account"])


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


def mint_message(log: dict) -> str:
    """Describe an INFI mint, which is a transfer from the zero address.

    Args:
        log: Decoded ``Transfer`` log.

    Returns:
        Alert text.
    """
    amount = int(log["args"]["value"]) / 10**18
    return (
        "⚠️ *Infinifi Governance Token Mint*\n\n"
        f"{amount:,.4f} INFI minted to {address_link(log['args']['to'])}.\n"
        f"Token: {address_link(GOVERNANCE_TOKEN)}\n"
        f"Transaction: {tx_link(transaction_hash(log))}\n\n"
        "Review the transaction to confirm the governance approval for this mint."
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


def pause_contracts(client: Web3Client, block_number: int) -> list[str]:
    """Return farms plus the system contracts whose pause events are watched.

    Args:
        client: Ethereum RPC client.
        block_number: Block at which the farm registry is read.

    Returns:
        Deduplicated checksum addresses.
    """
    farms = client.get_contract(FARM_REGISTRY, _REGISTRY_ABI).functions.getFarms().call(block_identifier=block_number)
    seen: dict[str, None] = {}
    for address in (*farms, *_SYSTEM_CONTRACTS):
        seen.setdefault(to_checksum_address(address), None)
    return list(seen)


def build_access_alert(client: Web3Client, address: str, log: dict) -> Alert | None:
    """Render a verified access event using the same policy for live and finalized delivery."""
    name = log["event"]
    args = log["args"]
    if name.startswith("Role"):
        message, severity = role_message(log)
    elif name in {"Paused", "Unpaused"}:
        message, severity = pause_message(address, log), AlertSeverity.HIGH
    elif name == "EmergencyWithdraw":
        farm = to_checksum_address(args["farm"])
        amount = emergency_amount(client, farm, int(args["amount"]), int(log["blockNumber"]))
        message, severity = emergency_message(log, amount), AlertSeverity.CRITICAL
    elif name == "AddressSet":
        if args["name"] != _LOCKING_CONTROLLER_TOPIC:
            return None
        message = (
            "🚨 *Infinifi Gateway Locking Controller Changed*\n\n"
            f"Gateway: {address_link(GATEWAY)}\nNew controller: {address_link(args['_address'])}\n"
            f"Transaction: {tx_link(transaction_hash(log))}"
        )
        severity = AlertSeverity.CRITICAL
    elif name == "Transfer" and to_checksum_address(args["from"]) == ZERO:
        message, severity = mint_message(log), AlertSeverity.HIGH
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
            (GOVERNANCE_TOKEN, _TRANSFER_ABI, "mint"),
            (GATEWAY, _GATEWAY_ABI, "gateway"),
        ]
        watches.extend((contract, _PAUSE_ABI, "pause") for contract in pause_contracts(client, block_number))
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
