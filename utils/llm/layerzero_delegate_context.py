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
``endpoint()`` that answers ``delegates(address)``), not protocol.
"""

from dataclasses import dataclass

from eth_utils import to_checksum_address

from utils.calldata.decoder import DecodedCall
from utils.chains import Chain
from utils.eth_view import call_view
from utils.llm.control_transfer_context import ControllerInfo, describe_controller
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


@dataclass(frozen=True)
class LayerZeroDelegateContext:
    """One ``setDelegate`` call on a LayerZero OApp."""

    oapp: str
    oapp_label: str
    endpoint: str
    new: ControllerInfo
    current: ControllerInfo | None
    owner: ControllerInfo | None

    @property
    def addresses(self) -> list[str]:
        """Addresses this context introduces to the report."""
        found = [self.oapp, self.endpoint]
        for info in (self.current, self.new, self.owner):
            while info is not None:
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
        lines.append(f"Current delegate (endpoint.delegates): {self.current.describe() if self.current else 'unread'}.")
        lines.append(f"New delegate: {self.new.describe()}.")
        if self.owner is not None:
            lines.append(f"OApp owner: {self.owner.describe()}.")
        lines.append(_DELEGATE_POWERS)
        lines.extend(self._verdict())
        return lines

    def _verdict(self) -> list[str]:
        """How the change relates the delegate to the owner."""
        new, current, owner = self.new.address.lower(), self.current, self.owner
        if current is not None and current.address.lower() == new:
            return ["The new delegate is already the delegate: no change."]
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


def _resolve_one(chain_id: int, client: Web3Client, target: str, new_delegate: str) -> LayerZeroDelegateContext | None:
    """Build the context for one ``setDelegate``; None when the target is not an OApp."""
    oapp = to_checksum_address(target)
    endpoint = call_view(client, oapp, "endpoint()", "address")
    if not isinstance(endpoint, str) or int(endpoint, 16) == 0:
        return None
    endpoint = to_checksum_address(endpoint)
    current = call_view(client, endpoint, "delegates(address)", "address", (oapp,))
    if not isinstance(current, str):
        return None  # not an EndpointV2
    owner = call_view(client, oapp, "owner()", "address")
    involved = [a for a in (current, owner, new_delegate) if isinstance(a, str) and int(a, 16) != 0]

    def describe(address: str) -> ControllerInfo:
        return describe_controller(
            chain_id, client, address, proposer_candidates=[a for a in involved if a.lower() != address.lower()]
        )

    return LayerZeroDelegateContext(
        oapp=oapp,
        oapp_label=get_contract_label(chain_id, oapp),
        endpoint=endpoint,
        new=describe(new_delegate),
        current=describe(current),
        owner=describe(owner) if isinstance(owner, str) else None,
    )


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
    contexts: list[LayerZeroDelegateContext] = []
    seen: set[tuple[str, str]] = set()
    for target, call in candidates:
        new_delegate = to_checksum_address(call.params[0][1])
        key = (target.lower(), new_delegate.lower())
        if key in seen:
            continue
        seen.add(key)
        try:
            context = _resolve_one(chain_id, client, target, new_delegate)
        except Exception as error:  # noqa: BLE001 - enrichment must never block an alert
            logger.info("LayerZero delegate context failed for %s: %s", target, error)
            continue
        if context is not None:
            contexts.append(context)
    return contexts


def format_layerzero_delegate_prompt(contexts: list[LayerZeroDelegateContext]) -> str:
    """Render verified LayerZero delegate facts for the LLM prompt."""
    return "\n\n".join("\n".join(context.lines()) for context in contexts)
