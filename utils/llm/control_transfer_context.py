"""Describe who gains control when a call hands over management, ownership, or a role.

A call like ``set_management(0xac7D…)`` names the new controller by address
only. Whether that is a 6-of-9 multisig, a 2-of-4 multisig behind an operator
contract, or a single EOA decides how serious the change is, and the LLM saw
none of it: a report once described moving a Funding Distributor from Yearn's
6-of-9 Safe to an Executor contract managed by a 2-of-4 Safe as merely a
"pending management handover".

For every call whose shape transfers control, this adapter reads, on-chain:

- the current controller (the target's own ``management()`` / ``owner()`` / …),
- the proposed controller, classified as EOA, EIP-7702 delegated EOA, Safe
  (threshold and owner count), or contract — following a contract one hop to
  its own controller, and noting an operator whitelist,
- whether the transfer is two-step: decided from the call itself (a
  nominate-only setter, BoringOwnable's ``direct`` flag, or which slot the
  setter's source writes), never from the mere existence of a pending slot,
  since some setters bypass it; and
- how the signing threshold behind control changes.

It keys on call shape, not protocol, so every governance alert benefits.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from eth_utils import keccak, to_checksum_address

from utils.calldata.decoder import DecodedCall
from utils.chains import Chain
from utils.eth_view import call_view
from utils.llm.abi_exposure import exposes
from utils.logger import get_logger
from utils.on_chain_state import resolve_function_source
from utils.source_context import find_state_var_writes, get_contract_label
from utils.web3_wrapper import ChainManager, Web3Client

logger = get_logger("utils.llm.control_transfer_context")

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
# EIP-7702 delegation designator: an EOA whose code is 0xef0100 || delegate.
_EIP7702_PREFIX = "ef0100"


@dataclass(frozen=True)
class _Role:
    """A controller role: the getter naming the current holder and any pending slot."""

    name: str
    getters: tuple[str, ...]
    pending_getters: tuple[str, ...]


_MANAGEMENT = _Role("management", ("management",), ("pending_management", "pendingManagement"))
_OWNER = _Role("owner", ("owner",), ("pendingOwner", "pending_owner"))
_GOVERNANCE = _Role("governance", ("governance",), ("pending_governance", "pendingGovernance"))
_ADMIN = _Role("admin", ("admin",), ("pendingAdmin", "pending_admin"))
_ROLE_MANAGER = _Role("role manager", ("role_manager", "roleManager"), ("future_role_manager", "pendingRoleManager"))

# Setter name with underscores removed and lowercased → the role it transfers.
_CONTROL_SETTERS: dict[str, _Role] = {
    "setmanagement": _MANAGEMENT,
    "transfermanagement": _MANAGEMENT,
    "setpendingmanagement": _MANAGEMENT,
    "transferownership": _OWNER,
    "setowner": _OWNER,
    "setpendingowner": _OWNER,
    "setgovernance": _GOVERNANCE,
    "transfergovernance": _GOVERNANCE,
    "setpendinggovernance": _GOVERNANCE,
    "setadmin": _ADMIN,
    "changeadmin": _ADMIN,
    "transferadmin": _ADMIN,
    "setpendingadmin": _ADMIN,
    "setrolemanager": _ROLE_MANAGER,
    "transferrolemanager": _ROLE_MANAGER,
}

# Setters that can only nominate: the role moves when the nominee accepts.
_NOMINATE_SETTERS = frozenset({"setpendingmanagement", "setpendingowner", "setpendinggovernance", "setpendingadmin"})

# BoringOwnable: `direct = true` sets the owner immediately and clears the pending slot.
_BORING_TRANSFER_OWNERSHIP = "transferOwnership(address,bool,bool)"

# Getters that name a contract's own controller, tried in order for the one-hop follow.
_CONTROLLER_GETTERS = ("management", "owner", "governance", "admin")

# OpenZeppelin TimelockController: who may queue operations.
PROPOSER_ROLE = keccak(text="PROPOSER_ROLE")
# Bound on enumerating proposers through AccessControlEnumerable.
_MAX_PROPOSERS = 10
# OpenZeppelin AccessControl RoleGranted(role, account, sender): the constructor emits it for
# every initial proposer too, so the grant history names every account that ever held the role.
_ROLE_GRANTED_TOPIC = "0x" + keccak(text="RoleGranted(bytes32,address,address)").hex()
# Bound on distinct accounts the grant history may name before it is not worth confirming.
_MAX_GRANT_HISTORY = 50
# Bound on following getRoleAdmin from PROPOSER_ROLE upward.
_MAX_ADMIN_HOPS = 5


def format_duration(seconds: int) -> str:
    """Render a delay compactly in its two largest units: ``1d``, ``2d 4h``, ``45m``, ``30s``."""
    if seconds <= 0:
        return "0s"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{value}{unit}" for value, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (secs, "s")) if value]
    return " ".join(parts[:2])


@dataclass(frozen=True)
class ControllerInfo:
    """What an address that holds (or would hold) control actually is."""

    address: str
    # "none" (zero address), "eoa", "eip7702", "safe", "timelock", or "contract".
    kind: str
    label: str = ""
    threshold: int | None = None
    owner_count: int | None = None
    # For a contract: the getter naming its own controller, and that controller.
    controller_getter: str = ""
    controlled_by: "ControllerInfo | None" = None
    # The contract lets an operator whitelist act through it.
    has_operators: bool = False
    # For a TimelockController: its minimum delay at the block its roles were read at (None
    # when that read failed), the proposers found, and whether that list is complete.
    min_delay: int | None = None
    proposers: tuple[str, ...] = ()
    proposers_complete: bool = False
    # Who can grant PROPOSER_ROLE (its admin role's holders; None when unread), and whether that list is complete.
    proposer_admins: tuple[str, ...] | None = None
    proposer_admins_complete: bool = False

    def short_label(self) -> str:
        """A label for the Address Links section: ``Safe 3-of-7`` / ``TimelockController, 1d delay``."""
        if self.kind == "safe" and self.threshold is not None:
            return f"Safe {self.threshold}-of-{self.owner_count}"
        if self.kind == "timelock" and self.min_delay is not None:
            return f"TimelockController, {format_duration(self.min_delay)} delay"
        return ""

    @property
    def safe_threshold(self) -> tuple[int, int] | None:
        """(threshold, owners) of the multisig that ultimately signs for this controller."""
        if self.kind == "safe" and self.threshold is not None and self.owner_count is not None:
            return self.threshold, self.owner_count
        if self.controlled_by is not None:
            return self.controlled_by.safe_threshold
        return None

    def describe(self) -> str:
        """One-line plain-text description, following a contract one hop."""
        name = f" ({self.label})" if self.label else ""
        if self.kind == "none":
            return f"{self.address} — the zero address: control is renounced"
        if self.kind == "eoa":
            return f"{self.address}{name} — an EOA (single private key)"
        if self.kind == "eip7702":
            return f"{self.address}{name} — an EOA with EIP-7702 delegated code (single private key)"
        if self.kind == "safe":
            return f"{self.address}{name} — Safe multisig, {self.threshold}-of-{self.owner_count} owners"
        if self.kind == "timelock":
            return self._describe_timelock(name)
        parts = [f"{self.address}{name} — contract"]
        if self.controlled_by is not None:
            parts.append(f"its {self.controller_getter}() is {self.controlled_by.describe()}")
        if self.has_operators:
            parts.append("it keeps an operator whitelist, so addresses it approves can act through it")
        return "; ".join(parts)

    def _describe_timelock(self, name: str) -> str:
        """A TimelockController with its delay, proposers and who can add proposers."""
        return self._describe_timelock_proposers(name) + self._describe_proposer_admins()

    def _describe_proposer_admins(self) -> str:
        """Whether anyone besides the timelock itself can add proposers without the delay."""
        if self.proposer_admins is None:
            return "; who can grant PROPOSER_ROLE could not be read"
        others = [a for a in self.proposer_admins if a.lower() != self.address.lower()]
        if others:
            text = (
                "; PROPOSER_ROLE can also be granted at once, without the delay, by "
                f"{', '.join(others)} (holders of PROPOSER_ROLE's admin role or of a role above it), "
                "so they can add proposers"
            )
            return text if self.proposer_admins_complete else f"{text}; other such accounts may exist"
        if not self.proposer_admins_complete:
            return "; who else can grant PROPOSER_ROLE could not be read in full, so an admin may add proposers at once"
        if self.proposer_admins:
            return (
                "; only the timelock itself can grant PROPOSER_ROLE, so changing its proposers also waits out the delay"
            )
        return "; nobody can grant PROPOSER_ROLE, so its proposer list is fixed"

    def _describe_timelock_proposers(self, name: str) -> str:
        """A TimelockController: every action it takes waits ``min_delay`` in a public queue first."""
        if self.min_delay is None:
            head = (
                f"{self.address}{name} — TimelockController whose minimum delay could not be read at the block its "
                "roles were read at, so the waiting period is UNKNOWN"
            )
        elif self.min_delay:
            head = (
                f"{self.address}{name} — TimelockController with a {format_duration(self.min_delay)} minimum delay "
                "(every call it makes is queued publicly and waits at least that long)"
            )
        else:
            head = (
                f"{self.address}{name} — TimelockController with a ZERO minimum delay "
                "(a queued call can execute at once, so it adds no waiting period)"
            )
        unknown = (
            "; its proposer list could not be read in full, so OTHER PROPOSERS MAY EXIST and could queue calls alone"
        )
        if self.controlled_by is not None:
            if self.proposers_complete:
                return f"{head}; its only proposer is {self.controlled_by.describe()}"
            return f"{head}; a proposer is {self.controlled_by.describe()}{unknown}"
        if self.proposers:
            if self.proposers_complete:
                return f"{head}; its proposers (complete list): {', '.join(self.proposers)}"
            return f"{head}; proposers among the addresses checked: {', '.join(self.proposers)}{unknown}"
        if self.proposers_complete:
            return f"{head}; it has no proposer, so nothing can be queued"
        return f"{head}; none of the addresses checked is a proposer{unknown}"


@dataclass(frozen=True)
class ControlTransferContext:
    """One call that transfers control of ``target``."""

    target: str
    target_label: str
    signature: str
    role: str
    proposed: ControllerInfo
    current: ControllerInfo | None = None
    # True: this call only nominates. False: it transfers immediately.
    # None: the target has a pending slot, but this call's effect is unknown.
    two_step: bool | None = False
    # The target exposes a pending slot for the role.
    pending_slot: bool = False
    # For grantRole: the role hash being granted.
    role_hash: str = ""

    @property
    def addresses(self) -> list[str]:
        """Addresses this context introduces to the report."""
        found = [self.target]
        for info in (self.current, self.proposed):
            while info is not None:
                found.append(info.address)
                info = info.controlled_by
        return found

    @property
    def labels(self) -> dict[str, str]:
        """Labels for Safes the transfer involves, e.g. ``Safe 2-of-4``."""
        labels: dict[str, str] = {}
        for info in (self.current, self.proposed):
            while info is not None:
                if info.short_label():
                    labels[info.address] = info.short_label()
                info = info.controlled_by
        return labels

    def threshold_change(self) -> str:
        """State how the signing threshold behind control changes, when both sides resolve to a Safe."""
        before = self.current.safe_threshold if self.current else None
        after = self.proposed.safe_threshold
        if before is None or after is None:
            return ""
        if after[0] < before[0]:
            verdict = "a LOWER signing threshold"
        elif after[0] > before[0]:
            verdict = "a higher signing threshold"
        else:
            verdict = "the same signing threshold"
        return (
            f"Signing threshold behind {self.role} goes from {before[0]}-of-{before[1]} to "
            f"{after[0]}-of-{after[1]} — {verdict}."
        )

    def lines(self) -> list[str]:
        """Plain-text facts for the prompt."""
        target = f"{self.target} ({self.target_label})" if self.target_label else self.target
        if self.role_hash:
            head = f"{self.signature} on {target} grants role {self.role_hash} to {self.proposed.address}."
        else:
            head = f"{self.signature} on {target} hands {self.role} to {self.proposed.address}."
        lines = [head]
        if self.current is not None:
            lines.append(f"Current {self.role}: {self.current.describe()}.")
        lines.append(f"{'Grantee' if self.role_hash else f'Proposed {self.role}'}: {self.proposed.describe()}.")
        timing = self.timing_note()
        if timing:
            lines.append(timing)
        change = self.threshold_change()
        if change:
            lines.append(change + (" Effective once accepted." if self.two_step else ""))
        return lines

    def timing_note(self) -> str:
        """When control moves: after acceptance, immediately, or undetermined."""
        if self.two_step:
            return "Two-step: this call only nominates; control moves when the nominee accepts."
        if self.two_step is None:
            return (
                f"The target keeps a pending {self.role} slot, but whether this call nominates or transfers "
                "immediately could not be determined."
            )
        if self.pending_slot:
            return "Immediate: this call transfers control directly, bypassing the target's pending slot."
        return ""


def _code_hex(client: Web3Client, address: str) -> str:
    """Deployed bytecode as bare lowercase hex ("" for an EOA)."""
    code = client.eth.get_code(address)
    return bytes(code).hex().lower()


def _role_grant_history(client: Web3Client, contract: str, role: bytes, block: int) -> list[str] | None:
    """Every account a ``RoleGranted(role, …)`` log names up to ``block``; None when the logs can't be read."""
    try:
        logs = client.eth.get_logs(
            {
                "address": to_checksum_address(contract),
                "topics": [_ROLE_GRANTED_TOPIC, "0x" + role.hex()],
                "fromBlock": 0,
                "toBlock": block,
            }
        )
    except Exception as error:  # noqa: BLE001 - enrichment only; fall back to candidates
        logger.info("Role grant history unavailable for %s: %s", contract, error)
        return None
    accounts: list[str] = list(dict.fromkeys(to_checksum_address(bytes(log["topics"][2])[-20:]) for log in logs))
    return accounts if len(accounts) <= _MAX_GRANT_HISTORY else None


def _role_holders(
    client: Web3Client,
    contract: str,
    role: bytes,
    candidates: Sequence[str],
    block: int | None,
    include_self: bool = False,
) -> tuple[list[str], bool]:
    """Holders of ``role`` on an OpenZeppelin AccessControl contract at ``block``, and whether the list is complete.

    AccessControlEnumerable contracts list them. The stock contract does not, so
    every account its ``RoleGranted`` history names for the role is re-checked
    with ``hasRole``; that list is complete because every grant, the
    constructor's included, emits the event. Only when the history can't be
    read are just ``candidates`` (addresses the alert names, plus the contract
    itself when ``include_self``) checked, and the list is then marked
    incomplete: an unseen holder could act alone.

    Every read uses the same ``block`` so a grant landing between two reads
    can't hide a holder. Without a block (it couldn't be read) the list is
    never marked complete.
    """

    def view(signature: str, output: str, args: tuple) -> object | None:
        return call_view(client, contract, signature, output, args, block=block)

    if block is not None:
        count = view("getRoleMemberCount(bytes32)", "uint256", (role,))
        if isinstance(count, int) and count <= _MAX_PROPOSERS:
            members = [view("getRoleMember(bytes32,uint256)", "address", (role, i)) for i in range(count)]
            if all(isinstance(member, str) for member in members):
                return [to_checksum_address(str(member)) for member in members], True
        granted = _role_grant_history(client, contract, role, block)
        if granted is not None:
            held = {account: view("hasRole(bytes32,address)", "bool", (role, account)) for account in granted}
            if all(isinstance(result, bool) for result in held.values()):
                return [account for account, result in held.items() if result], True
    checked = [to_checksum_address(c) for c in candidates]
    if include_self:
        checked.append(to_checksum_address(contract))
    found: list[str] = []
    for candidate in dict.fromkeys(checked):
        if candidate.lower() == contract.lower() and not include_self:
            continue
        if view("hasRole(bytes32,address)", "bool", (role, candidate)) is True:
            found.append(candidate)
    return found, False


def _proposer_admins(
    client: Web3Client, timelock: str, candidates: Sequence[str], block: int | None
) -> tuple[tuple[str, ...] | None, bool]:
    """Who can grant ``PROPOSER_ROLE`` without going through the delay; (None, False) when unreadable.

    ``PROPOSER_ROLE``'s admin role can add proposers at once, and the admin of
    that role can grant itself the admin role first, so the whole
    ``getRoleAdmin`` chain counts: it is followed until a role repeats (the
    stock timelock's ``DEFAULT_ADMIN_ROLE`` administers itself), and every
    holder of every role on it is listed. A timelock that is the only such
    holder makes proposer changes wait out its own delay; anyone else can
    bypass it. A link that can't be read leaves the list incomplete. When the
    chain loops back to ``PROPOSER_ROLE``, its holders count as well.
    """
    chain: list[bytes] = []
    role = PROPOSER_ROLE
    chain_complete = False
    for _ in range(_MAX_ADMIN_HOPS):
        admin = call_view(client, timelock, "getRoleAdmin(bytes32)", "bytes32", (role,), block=block)
        if not isinstance(admin, bytes):
            break
        if admin == PROPOSER_ROLE:
            # The chain loops back: proposers can grant themselves every role above, so they count too.
            chain.append(PROPOSER_ROLE)
            chain_complete = True
            break
        if admin in chain:
            chain_complete = True
            break
        chain.append(admin)
        role = admin
    if not chain:
        return None, False
    admins: list[str] = []
    complete = chain_complete
    for admin_role in chain:
        holders, holders_complete = _role_holders(client, timelock, admin_role, candidates, block, include_self=True)
        admins.extend(holders)
        complete = complete and holders_complete
    return tuple(dict.fromkeys(admins)), complete


def _pinned_block(client: Web3Client) -> int | None:
    """The current block number, to read a timelock's roles at one block; None when unreadable."""
    try:
        number = client.eth.block_number
    except Exception as error:  # noqa: BLE001 - reads fall back to latest, marked incomplete
        logger.info("Block number unavailable: %s", error)
        return None
    return number if isinstance(number, int) else None


def describe_controller(
    chain_id: int,
    client: Web3Client,
    address: str,
    hops: int = 1,
    proposer_candidates: Sequence[str] = (),
) -> ControllerInfo:
    """Classify ``address`` and, for a plain contract, follow its own controller ``hops`` deep.

    A TimelockController is recognised by ``getMinDelay()``. Its proposers are
    enumerated when the timelock allows it, otherwise ``proposer_candidates``
    are checked; a single proposer is followed like a contract's controller,
    so a Safe behind the timelock keeps its threshold in the comparison.
    """
    address = to_checksum_address(address)
    if address == ZERO_ADDRESS:
        return ControllerInfo(address=address, kind="none")
    label = get_contract_label(chain_id, address)
    code = _code_hex(client, address)
    if not code:
        return ControllerInfo(address=address, kind="eoa", label=label)
    if code.startswith(_EIP7702_PREFIX):
        return ControllerInfo(address=address, kind="eip7702", label=label)

    threshold = call_view(client, address, "getThreshold()", "uint256")
    owners = call_view(client, address, "getOwners()", "address[]")
    if isinstance(threshold, int) and isinstance(owners, (list, tuple)):
        return ControllerInfo(
            address=address, kind="safe", label=label, threshold=int(threshold), owner_count=len(owners)
        )

    min_delay = call_view(client, address, "getMinDelay()", "uint256")
    if isinstance(min_delay, int) and call_view(client, address, "PROPOSER_ROLE()", "bytes32") is not None:
        block = _pinned_block(client)
        if block is not None:
            # Re-read the delay at the block the roles are read at; a failed read leaves it unknown.
            pinned_delay = call_view(client, address, "getMinDelay()", "uint256", block=block)
            min_delay = pinned_delay if isinstance(pinned_delay, int) else None
        proposers, complete = _role_holders(client, address, PROPOSER_ROLE, proposer_candidates, block)
        admins, admins_complete = _proposer_admins(client, address, proposer_candidates, block)
        proposer = (
            describe_controller(chain_id, client, proposers[0], hops - 1) if hops > 0 and len(proposers) == 1 else None
        )
        return ControllerInfo(
            address=address,
            kind="timelock",
            label=label,
            controller_getter="PROPOSER_ROLE" if proposer else "",
            controlled_by=proposer,
            min_delay=int(min_delay) if min_delay is not None else None,
            proposers=tuple(proposers),
            proposers_complete=complete,
            proposer_admins=admins,
            proposer_admins_complete=admins_complete,
        )

    controlled_by: ControllerInfo | None = None
    controller_getter = ""
    if hops > 0:
        for getter in _CONTROLLER_GETTERS:
            holder = call_view(client, address, f"{getter}()", "address")
            if isinstance(holder, str) and int(holder, 16) != 0 and holder.lower() != address.lower():
                controlled_by = describe_controller(chain_id, client, holder, hops - 1)
                controller_getter = getter
                break
    has_operators = exposes(chain_id, address, {"operators"})
    return ControllerInfo(
        address=address,
        kind="contract",
        label=label,
        controller_getter=controller_getter,
        controlled_by=controlled_by,
        has_operators=has_operators,
    )


def _current_holder(client: Web3Client, target: str, role: _Role) -> str | None:
    """Address currently holding ``role`` on ``target``, read from its getter."""
    for getter in role.getters:
        holder = call_view(client, target, f"{getter}()", "address")
        if isinstance(holder, str):
            return holder
    return None


def _has_pending_slot(client: Web3Client, target: str, role: _Role) -> bool:
    """Whether ``target`` exposes a pending slot for ``role``."""
    return any(call_view(client, target, f"{getter}()", "address") is not None for getter in role.pending_getters)


def _slot_key(name: str) -> str:
    """Compare storage names across conventions: ``_pendingOwner`` ~ ``pending_owner`` ~ ``pendingOwner``."""
    return name.replace("_", "").lower()


def _two_step(chain_id: int, target: str, call: DecodedCall, role: _Role, pending_slot: bool) -> bool | None:
    """Whether this call only nominates (True), transfers immediately (False), or is undetermined (None).

    A pending slot on the target is not enough: BoringOwnable's
    ``transferOwnership(owner, direct, renounce)`` has one yet transfers
    immediately when ``direct`` is true. The call itself decides.
    """
    normalized = _slot_key(call.function_name or "")
    if normalized in _NOMINATE_SETTERS:
        return True
    if call.signature == _BORING_TRANSFER_OWNERSHIP and len(call.params) >= 2:
        return not bool(call.params[1][1])
    if not pending_slot:
        return False

    source = resolve_function_source(chain_id, target, call.function_name)
    writes = {_slot_key(name) for name in find_state_var_writes(source, call.function_name, True)} if source else set()
    writes_pending = bool(writes & {_slot_key(g) for g in role.pending_getters})
    writes_role = bool(writes & {_slot_key(g) for g in role.getters})
    if writes_pending and not writes_role:
        return True
    if writes_role and not writes_pending:
        return False
    return None


def _first_address(call: DecodedCall) -> str | None:
    """First address-typed argument of a call — the nominee for every setter handled here."""
    for type_str, value in call.params:
        if type_str == "address" and isinstance(value, str):
            return value
    return None


def _resolve_one(chain_id: int, client: Web3Client, target: str, call: DecodedCall) -> ControlTransferContext | None:
    """Build the context for one call, or None when it does not transfer control."""
    normalized = (call.function_name or "").replace("_", "").lower()
    target = to_checksum_address(target)
    if normalized == "grantrole" and call.signature == "grantRole(bytes32,address)":
        grantee = _first_address(call)
        role_value = call.params[0][1]
        role_hash = "0x" + role_value.hex() if isinstance(role_value, bytes) else str(role_value)
        if grantee is None:
            return None
        return ControlTransferContext(
            target=target,
            target_label=get_contract_label(chain_id, target),
            signature=call.signature,
            role="role",
            proposed=describe_controller(chain_id, client, grantee),
            role_hash=role_hash,
        )

    role = _CONTROL_SETTERS.get(normalized)
    new_holder = _first_address(call) if role else None
    if role is None or new_holder is None:
        return None
    current = _current_holder(client, target, role)
    pending_slot = _has_pending_slot(client, target, role)
    return ControlTransferContext(
        target=target,
        target_label=get_contract_label(chain_id, target),
        signature=call.signature,
        role=role.name,
        # A timelock taking over from the current holder is usually proposed to by it.
        proposed=describe_controller(chain_id, client, new_holder, proposer_candidates=[current] if current else []),
        current=describe_controller(chain_id, client, current) if current else None,
        two_step=_two_step(chain_id, target, call, role, pending_slot),
        pending_slot=pending_slot,
    )


def resolve_control_transfer_context(
    protocol: str,
    chain_id: int,
    targets_and_calls: list[tuple[str, DecodedCall]],
) -> list[ControlTransferContext]:
    """Describe the controllers behind every control-transferring call in one alert.

    ``protocol`` is unused: handing over control means the same thing whoever governs.
    """
    del protocol
    candidates = [
        (target, call)
        for target, call in targets_and_calls
        if (call.function_name or "").replace("_", "").lower() in {*_CONTROL_SETTERS, "grantrole"}
    ]
    if not candidates:
        return []
    client = ChainManager.get_client(Chain.from_chain_id(chain_id))

    contexts: list[ControlTransferContext] = []
    seen: set[tuple[str, str, str]] = set()
    for target, call in candidates:
        key = (target.lower(), call.signature, str(call.params))
        if key in seen:
            continue
        seen.add(key)
        try:
            context = _resolve_one(chain_id, client, target, call)
        except Exception as error:  # noqa: BLE001 - enrichment must never block an alert
            logger.info("Control-transfer context failed for %s.%s: %s", target, call.function_name, error)
            continue
        if context is not None:
            contexts.append(context)
    return contexts


def format_control_transfer_prompt(contexts: list[ControlTransferContext]) -> str:
    """Render verified control-transfer facts for the LLM prompt."""
    return "\n\n".join("\n".join(context.lines()) for context in contexts)
