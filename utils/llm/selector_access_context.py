"""Who can call a function before and after a selector-scoped access change.

Some access-control contracts grant permission per function rather than per
role name: Cap's ``AccessControl.grantAccess(bytes4 selector, address contract,
address account)`` lets ``account`` call one function on one contract. The
decoded call names that function only by selector and says nothing about who
else holds it. Reports on a Cap batch that moved ``registerNetwork`` and
``setServiceManager`` from the multisig to the timelock listed both functions
as "not verified", and a report on revoking the multisig's ``setStaleness``
warned of "potential disruption to Oracle operations" although the timelock
already held it.

For grant/revoke calls with this shape, this adapter reads, on-chain:

- the role id the contract derives from (selector, contract) through its own
  ``role(bytes4,address)`` getter,
- the role's holders before the alert (``getRoleMembers`` or
  ``getRoleMemberCount`` + ``getRoleMember``), falling back to ``hasRole`` for
  the accounts the alert names when the role is not enumerable,
- the holders after the alert's calls, applied in batch order, flagging a
  function that is left with no holder. Direct ``grantRole`` / ``revokeRole`` /
  ``renounceRole`` calls on the same manager for the same role id count too:
  Cap's AccessControl inherits them, so a batch can revoke one holder through
  ``revokeAccess`` and another through ``revokeRole``,
- what each holder is (EOA, Safe, TimelockController with its delay and
  proposer), and
- the permissioned function's verified source, so the report can say what the
  permission lets its holder do.

It keys on call shape, not protocol: ``(bytes4 selector, address contract,
address account)`` in that order, Cap's signature. Argument roles come from
those positions, never from which address's ABI happens to define the selector.
"""

from dataclasses import dataclass

from eth_utils import to_checksum_address

from utils.calldata.decoder import DecodedCall
from utils.chains import Chain
from utils.eth_view import call_view
from utils.llm.control_transfer_context import ControllerInfo, describe_controller
from utils.logger import get_logger
from utils.source_context import format_source_context, get_contract_label, get_source_context
from utils.web3_wrapper import ChainManager, Web3Client

logger = get_logger("utils.llm.selector_access_context")

_GRANT_PREFIXES = ("grant", "give", "allow", "enable", "add")
_SHAPE = ("bytes4", "address", "address")
# OpenZeppelin AccessControl calls that change one role directly; renounceRole drops the caller's own role.
_ROLE_CALLS = {
    "grantRole(bytes32,address)": True,
    "revokeRole(bytes32,address)": False,
    "renounceRole(bytes32,address)": False,
}
_REVOKE_PREFIXES = ("revoke", "remove", "disallow", "disable")
# Bound on enumerating a role's holders.
_MAX_HOLDERS = 20


@dataclass(frozen=True)
class AccessChange:
    """One grant or revoke of the permission, in alert order."""

    granted: bool
    account: str
    # The function that made the change, e.g. ``revokeAccess`` or ``revokeRole``.
    via: str = ""


@dataclass(frozen=True)
class SelectorAccessContext:
    """One (access manager, selector, contract) permission the alert changes."""

    manager: str
    manager_label: str
    selector: str
    signature: str  # "" when the selector could not be named
    # True when the contract's own verified ABI names the selector; False for the offline selector table.
    signature_verified: bool
    contract: str
    contract_label: str
    changes: tuple[AccessChange, ...]
    # Holders before the alert. Complete when enumerated, else only the checked accounts that hold it.
    holders_before: tuple[str, ...]
    complete: bool
    # Accounts checked with hasRole when the role is not enumerable.
    checked: tuple[str, ...] = ()
    holder_info: tuple[ControllerInfo, ...] = ()
    source: str = ""

    @property
    def function_text(self) -> str:
        """``registerNetwork(address) [0x184aa723]`` or the bare selector."""
        if not self.signature:
            return f"unnamed selector {self.selector}"
        if self.signature_verified:
            return f"{self.signature} [{self.selector}]"
        return f"{self.signature} [{self.selector}] (name from a selector database, not the contract's ABI)"

    def holders_after(self) -> tuple[str, ...]:
        """Holders once the alert's grants and revokes apply in order."""
        holders = list(self.holders_before)
        for change in self.changes:
            present = any(h.lower() == change.account.lower() for h in holders)
            if change.granted and not present:
                holders.append(change.account)
            elif not change.granted:
                holders = [h for h in holders if h.lower() != change.account.lower()]
        return tuple(holders)

    @property
    def addresses(self) -> list[str]:
        """Addresses this context introduces to the report."""
        found = [self.manager, self.contract, *self.holders_before, *(c.account for c in self.changes)]
        for info in self.holder_info:
            node: ControllerInfo | None = info
            while node is not None:
                found.append(node.address)
                node = node.controlled_by
        return list(dict.fromkeys(found))

    @property
    def labels(self) -> dict[str, str]:
        """Labels for Safes and timelocks among the holders."""
        labels: dict[str, str] = {}
        for info in self.holder_info:
            node: ControllerInfo | None = info
            while node is not None:
                if node.short_label():
                    labels.setdefault(node.address, node.short_label())
                node = node.controlled_by
        return labels

    def _name(self, address: str) -> str:
        info = next((i for i in self.holder_info if i.address.lower() == address.lower()), None)
        return f"{address} ({info.label})" if info is not None and info.label else address

    def _list(self, addresses: tuple[str, ...]) -> str:
        return ", ".join(self._name(a) for a in addresses) if addresses else "nobody"

    def lines(self) -> list[str]:
        """Plain-text facts for the prompt."""
        contract = f"{self.contract} ({self.contract_label})" if self.contract_label else self.contract
        manager = f"{self.manager} ({self.manager_label})" if self.manager_label else self.manager
        lines = [f"Permission to call {self.function_text} on {contract}, managed by {manager}."]
        steps = "; ".join(
            f"{'grants' if c.granted else 'revokes'} {self._name(c.account)}" + (f" ({c.via})" if c.via else "")
            for c in self.changes
        )
        lines.append(f"This alert, in order: {steps}.")
        after = self.holders_after()
        if self.complete:
            lines.append(f"Holders now (enumerated on-chain): {self._list(self.holders_before)}.")
            lines.append(f"Holders after this alert's calls: {self._list(after)}.")
            if not after:
                lines.append(
                    "NO HOLDER REMAINS: nobody can call this function through this access manager after the "
                    "alert, unless another path (an admin role, a later grant) restores it."
                )
        else:
            lines.append(
                "The role is not enumerable, so only the accounts this alert names were checked "
                f"({self._list(self.checked)}). Of those, holding it now: {self._list(self.holders_before)}; "
                f"after this alert: {self._list(after)}. Other holders may exist."
            )
        revoked = [c.account for c in self.changes if not c.granted]
        if revoked and after:
            lines.append(f"The function stays callable after the revocation, by {self._list(after)}.")
        for info in self.holder_info:
            lines.append(f"Holder: {info.describe()}.")
        if self.source:
            lines.append(f"What the permission lets a holder call (verified source of {self.contract_text}):")
            lines.append(self.source)
        return lines

    @property
    def contract_text(self) -> str:
        """The contract with its label, for prose."""
        return f"{self.contract} ({self.contract_label})" if self.contract_label else self.contract


@dataclass(frozen=True)
class _Call:
    """One grant/revoke call reduced to its permission key and change."""

    index: int  # position in the alert's calls
    manager: str
    selector: str
    signature: str
    signature_verified: bool
    contract: str
    change: AccessChange


@dataclass(frozen=True)
class _RoleCall:
    """A direct ``grantRole`` / ``revokeRole`` / ``renounceRole`` on a manager."""

    index: int
    manager: str
    role: bytes
    change: AccessChange


def _direction(function_name: str) -> bool | None:
    """True for a grant, False for a revoke, None for anything else."""
    name = function_name.lower()
    if name.startswith(_REVOKE_PREFIXES):
        return False
    if name.startswith(_GRANT_PREFIXES):
        return True
    return None


def _parse(index: int, target: str, call: DecodedCall) -> _Call | None:
    """Reduce a ``grantAccess(bytes4 selector, address contract, address account)`` call; None for anything else."""
    granted = _direction(call.function_name or "")
    if granted is None or tuple(type_str for type_str, _ in call.params) != _SHAPE:
        return None
    selector_value, contract_value, account_value = (value for _, value in call.params)
    if (
        not isinstance(selector_value, bytes)
        or not isinstance(contract_value, str)
        or not isinstance(account_value, str)
    ):
        return None
    contract = to_checksum_address(contract_value)
    account = to_checksum_address(account_value)
    if contract == account:
        return None
    name = call.selector_name(selector_value)
    # Keep a name only if the permission target's own ABI defines it, or it came from the selector table;
    # a match in the account's ABI says nothing about the function on the contract.
    if name is not None and name.contract and name.contract.lower() != contract.lower():
        name = None
    return _Call(
        index=index,
        manager=to_checksum_address(target),
        selector="0x" + selector_value.hex(),
        signature=name.signature if name is not None else "",
        signature_verified=bool(name is not None and name.contract),
        contract=contract,
        change=AccessChange(granted=granted, account=account, via=call.function_name),
    )


def _parse_role_call(index: int, target: str, call: DecodedCall) -> _RoleCall | None:
    """Reduce a direct ``grantRole`` / ``revokeRole`` / ``renounceRole``; None for anything else."""
    granted = _ROLE_CALLS.get(call.signature)
    if granted is None or len(call.params) != 2:
        return None
    role, account = call.params[0][1], call.params[1][1]
    if not isinstance(role, bytes) or not isinstance(account, str):
        return None
    return _RoleCall(
        index=index,
        manager=to_checksum_address(target),
        role=role,
        change=AccessChange(granted=granted, account=to_checksum_address(account), via=call.function_name),
    )


def _role_id(client: Web3Client, manager: str, selector: str, contract: str) -> bytes | None:
    """The role the manager derives from (selector, contract), via its own getter."""
    role = call_view(client, manager, "role(bytes4,address)", "bytes32", (bytes.fromhex(selector[2:]), contract))
    return role if isinstance(role, bytes) else None


def _enumerate(client: Web3Client, manager: str, role: bytes) -> tuple[str, ...] | None:
    """Every holder of ``role``, or None when the manager can't list them."""
    members = call_view(client, manager, "getRoleMembers(bytes32)", "address[]", (role,))
    if isinstance(members, (list, tuple)):
        return tuple(to_checksum_address(m) for m in members)
    count = call_view(client, manager, "getRoleMemberCount(bytes32)", "uint256", (role,))
    if not isinstance(count, int) or count > _MAX_HOLDERS:
        return None
    found = [call_view(client, manager, "getRoleMember(bytes32,uint256)", "address", (role, i)) for i in range(count)]
    if not all(isinstance(m, str) for m in found):
        return None
    return tuple(to_checksum_address(str(m)) for m in found)


def _source_for(chain_id: int, contract: str, signature: str) -> str:
    """The permissioned function's natspec and body, best-effort."""
    if not signature:
        return ""
    try:
        ctx = get_source_context(chain_id, contract, signature.split("(")[0], signature)
    except Exception as error:  # noqa: BLE001 - enrichment only
        logger.info("Source context for %s on %s failed: %s", signature, contract, error)
        return ""
    return format_source_context(ctx) if ctx is not None else ""


def _resolve_group(
    chain_id: int, client: Web3Client, calls: list[_Call], role_calls: list[_RoleCall], candidates: list[str]
) -> SelectorAccessContext | None:
    """Build the context for every call on one (manager, selector, contract) permission.

    Direct role calls on the same manager join the group when they name the same role id,
    and every change applies in the alert's call order.
    """
    first = calls[0]
    role = _role_id(client, first.manager, first.selector, first.contract)
    if role is None:
        return None
    direct = [r for r in role_calls if r.manager == first.manager and r.role == role]
    ordered = sorted([*calls, *direct], key=lambda item: item.index)
    changes = tuple(item.change for item in ordered)
    holders = _enumerate(client, first.manager, role)
    checked: tuple[str, ...] = ()
    complete = holders is not None
    if holders is None:
        checked = tuple(dict.fromkeys(candidates))
        has_role = {
            account: call_view(client, first.manager, "hasRole(bytes32,address)", "bool", (role, account))
            for account in checked
        }
        if all(result is None for result in has_role.values()):
            return None  # no readable hasRole: nothing verified to say
        holders = tuple(account for account, result in has_role.items() if result is True)

    involved = list(dict.fromkeys([*holders, *(c.account for c in changes)]))
    holder_info = tuple(
        describe_controller(chain_id, client, account, proposer_candidates=[a for a in involved if a != account])
        for account in involved
    )
    return SelectorAccessContext(
        manager=first.manager,
        manager_label=get_contract_label(chain_id, first.manager),
        selector=first.selector,
        signature=first.signature,
        signature_verified=first.signature_verified,
        contract=first.contract,
        contract_label=get_contract_label(chain_id, first.contract),
        changes=changes,
        holders_before=holders,
        complete=complete,
        checked=checked,
        holder_info=holder_info,
        source=_source_for(chain_id, first.contract, first.signature),
    )


def resolve_selector_access_context(
    protocol: str,
    chain_id: int,
    targets_and_calls: list[tuple[str, DecodedCall]],
) -> list[SelectorAccessContext]:
    """Describe holders before → after for every selector-scoped grant/revoke in one alert.

    ``protocol`` is unused: the call shape decides.
    """
    del protocol
    parsed = [p for i, (target, call) in enumerate(targets_and_calls) if (p := _parse(i, target, call)) is not None]
    if not parsed:
        return []
    role_calls = [
        r for i, (target, call) in enumerate(targets_and_calls) if (r := _parse_role_call(i, target, call)) is not None
    ]
    client = ChainManager.get_client(Chain.from_chain_id(chain_id))
    groups: dict[tuple[str, str, str], list[_Call]] = {}
    for item in parsed:
        groups.setdefault((item.manager.lower(), item.selector, item.contract.lower()), []).append(item)
    # Every account the alert names is a candidate holder, and a candidate timelock proposer.
    candidates = list(dict.fromkeys(item.change.account for item in [*parsed, *role_calls]))

    contexts: list[SelectorAccessContext] = []
    for calls in groups.values():
        try:
            context = _resolve_group(chain_id, client, calls, role_calls, candidates)
        except Exception as error:  # noqa: BLE001 - enrichment must never block an alert
            logger.info("Selector-access context failed for %s on %s: %s", calls[0].selector, calls[0].manager, error)
            continue
        if context is not None:
            contexts.append(context)
    return contexts


def format_selector_access_prompt(contexts: list[SelectorAccessContext]) -> str:
    """Render verified selector-permission facts for the LLM prompt."""
    return "\n\n".join("\n".join(context.lines()) for context in contexts)
