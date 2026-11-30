"""Who controls a LayerZero OApp's messaging config before and after ``setDelegate``.

An OApp's owner is not the only account that can change how its cross-chain
messages are verified. LayerZero's EndpointV2 keeps one *delegate* per OApp,
and the delegate calls the endpoint directly to swap send/receive libraries,
change DVN and executor config, and skip, clear, nilify or burn inbound
messages, without going through the OApp's owner.

A report on Cap's ``setDelegate(timelock)`` for its cUSD and stcUSD lockboxes
called it correct but routine. The real effect was that the multisig, still the
delegate although the timelock already owned both lockboxes, lost the ability
to change their messaging config outside the timelock. This adapter reads, on
the OApp's own ``endpoint()``, the current delegate and the OApp's owner, and
states the before → after with what each holder is.

It keys on call shape (``setDelegate(address)`` on a contract with an
``endpoint()`` that answers ``delegates(address)``), not protocol. Several
setters on one OApp are modelled in batch order: the endpoint is read once and
each call's "current" delegate is what the previous call left. Setting the zero
address clears the delegate.
"""

from dataclasses import dataclass

from eth_utils import to_checksum_address

from utils.calldata.decoder import DecodedCall
from utils.chains import Chain
from utils.eth_view import call_view
from utils.llm.control_transfer_context import ZERO_ADDRESS, ControllerInfo, describe_controller
from utils.logger import get_logger
from utils.source_context import get_contract_label
from utils.web3_wrapper import ChainManager, Web3Client

logger = get_logger("utils.llm.layerzero_delegate_context")

_SET_DELEGATE = "setDelegate(address)"

_DELEGATE_POWERS = (
    "EndpointV2 keeps one delegate per OApp, so the new delegate replaces the current one. The delegate can call "
    "the endpoint directly to change this OApp's send/receive libraries and their DVN/executor config "
    "(setSendLibrary, setReceiveLibrary, setConfig) and to skip, clear, nilify or burn inbound messages — "
    "without going through the OApp's owner. setDelegate itself changes no library or config."
)
_CLEARED = (
    "With no delegate, the endpoint accepts config changes for this OApp only from the OApp itself, so only what "
    "the OApp's own code exposes (usually to its owner) can change them."
)


@dataclass(frozen=True)
class LayerZeroDelegateContext:
    """One ``setDelegate`` call on a LayerZero OApp."""

    oapp: str
    oapp_label: str
    endpoint: str
    new: ControllerInfo
    current: ControllerInfo | None
    owner: ControllerInfo | None
    # 1-based position among this alert's setDelegate calls on the same OApp, and their count.
    step: int = 1
    steps: int = 1

    @property
    def addresses(self) -> list[str]:
        """Addresses this context introduces to the report."""
        found = [self.oapp, self.endpoint]
        for info in (self.current, self.new, self.owner):
            while info is not None:
                if info.kind != "none":
                    found.append(info.address)
                info = info.controlled_by
        return list(dict.fromkeys(found))

    @property
    def labels(self) -> dict[str, str]:
        """Labels for Safes and timelocks involved."""
        labels: dict[str, str] = {self.endpoint: "LayerZero EndpointV2"}
        for info in (self.current, self.new, self.owner):
            while info is not None:
                if info.short_label():
                    labels.setdefault(info.address, info.short_label())
                info = info.controlled_by
        return labels

    def lines(self) -> list[str]:
        """Plain-text facts for the prompt."""
        oapp = f"{self.oapp} ({self.oapp_label})" if self.oapp_label else self.oapp
        lines = [f"{_SET_DELEGATE} on {oapp} sets its LayerZero delegate on endpoint {self.endpoint}."]
        if self.steps > 1:
            lines.append(
                f"This is setDelegate call {self.step} of {self.steps} on this OApp in this alert; its current "
                "delegate is the one the earlier calls leave (read on-chain before the first)."
            )
        lines.append(f"Current delegate: {_delegate_text(self.current)}.")
        lines.append(f"New delegate: {_delegate_text(self.new)}.")
        if self.owner is not None:
            lines.append(f"OApp owner: {self.owner.describe()}.")
        lines.append(_DELEGATE_POWERS)
        lines.extend(self._verdict())
        return lines

    def _verdict(self) -> list[str]:
        """How the change relates the delegate to the owner."""
        new, owner = self.new.address.lower(), self.owner
        current = self.current if self.current is not None and self.current.kind != "none" else None
        if self.current is not None and self.current.address.lower() == new:
            if self.new.kind == "none":
                return ["The OApp already has no delegate: no change."]
            return ["The new delegate is already the delegate: no change."]
        if self.new.kind == "none":
            lost = f"{current.address} loses direct access to the endpoint config. " if current is not None else ""
            return [f"This CLEARS the delegate. {lost}{_CLEARED}"]
        if owner is None:
            return []
        if new == owner.address.lower():
            if current is not None and current.address.lower() != owner.address.lower():
                return [
                    f"After this the delegate is the owner. Until it executes, {current.address} can change this "
                    "OApp's messaging config without the owner."
                ]
            return ["After this the delegate is the owner."]
        return [f"After this the delegate ({self.new.address}) differs from the owner and acts outside its control."]


def _delegate_text(info: ControllerInfo | None) -> str:
    """A delegate for the prompt; the zero address reads as no delegate."""
    if info is None:
        return "unread"
    if info.kind == "none":
        return f"none ({ZERO_ADDRESS}, no delegate set)"
    return info.describe()


def _resolve_oapp(
    chain_id: int, client: Web3Client, target: str, new_delegates: list[str]
) -> list[LayerZeroDelegateContext]:
    """One context per ``setDelegate`` on one OApp, in batch order; [] when the target is not an OApp."""
    oapp = to_checksum_address(target)
    endpoint = call_view(client, oapp, "endpoint()", "address")
    if not isinstance(endpoint, str) or int(endpoint, 16) == 0:
        return []
    endpoint = to_checksum_address(endpoint)
    current = call_view(client, endpoint, "delegates(address)", "address", (oapp,))
    if not isinstance(current, str):
        return []  # not an EndpointV2
    owner = call_view(client, oapp, "owner()", "address")
    involved = [a for a in (current, owner, *new_delegates) if isinstance(a, str) and int(a, 16) != 0]
    described: dict[str, ControllerInfo] = {}

    def describe(address: str) -> ControllerInfo:
        key = address.lower()
        if key not in described:
            described[key] = describe_controller(
                chain_id, client, address, proposer_candidates=[a for a in involved if a.lower() != key]
            )
        return described[key]

    oapp_label = get_contract_label(chain_id, oapp)
    owner_info = describe(owner) if isinstance(owner, str) else None
    contexts: list[LayerZeroDelegateContext] = []
    modelled = describe(current)
    for step, new_delegate in enumerate(new_delegates, start=1):
        new_info = describe(new_delegate)
        contexts.append(
            LayerZeroDelegateContext(
                oapp=oapp,
                oapp_label=oapp_label,
                endpoint=endpoint,
                new=new_info,
                current=modelled,
                owner=owner_info,
                step=step,
                steps=len(new_delegates),
            )
        )
        modelled = new_info
    return contexts


def resolve_layerzero_delegate_context(
    protocol: str,
    chain_id: int,
    targets_and_calls: list[tuple[str, DecodedCall]],
) -> list[LayerZeroDelegateContext]:
    """Describe the delegate change for every ``setDelegate(address)`` on a LayerZero OApp.

    ``protocol`` is unused: the call shape decides.
    """
    del protocol
    candidates = [
        (target, call)
        for target, call in targets_and_calls
        if call.signature == _SET_DELEGATE and call.params and isinstance(call.params[0][1], str)
    ]
    if not candidates:
        return []
    client = ChainManager.get_client(Chain.from_chain_id(chain_id))
    # Every setter on one OApp, in batch order: each one's "current" is what the previous left.
    by_oapp: dict[str, list[str]] = {}
    for target, call in candidates:
        by_oapp.setdefault(to_checksum_address(target), []).append(to_checksum_address(call.params[0][1]))
    contexts: list[LayerZeroDelegateContext] = []
    for oapp, new_delegates in by_oapp.items():
        try:
            contexts.extend(_resolve_oapp(chain_id, client, oapp, new_delegates))
        except Exception as error:  # noqa: BLE001 - enrichment must never block an alert
            logger.info("LayerZero delegate context failed for %s: %s", oapp, error)
    return contexts


def format_layerzero_delegate_prompt(contexts: list[LayerZeroDelegateContext]) -> str:
    """Render verified LayerZero delegate facts for the LLM prompt."""
    return "\n\n".join("\n".join(context.lines()) for context in contexts)
