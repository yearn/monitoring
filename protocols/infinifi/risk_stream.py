"""Envio scope for the InfiniFi loss, junior, custody and access event stream."""

from protocols.infinifi.common import (
    ACCOUNTING,
    CORE,
    EMERGENCY_WITHDRAWAL,
    FARM_REGISTRY,
    GATEWAY,
    GOVERNANCE_TOKEN,
    LOCKING_CONTROLLER,
    SIUSD,
    UNWINDING_MODULE,
)
from protocols.infinifi.l2_vaults import PORTAL_HUB
from utils.subscriber.stream import EventStream, StreamLabel, StreamScope

INFINIFI_RISK_STREAM = EventStream(
    name="infinifi",
    noun="InfiniFi risk",
    entity="InfinifiRiskEvent",
    address_field="scopeAddress",
    address_label="Contract or registry",
    fields="""
        id chainId blockNumber blockTimestamp blockHash logIndex transactionHash
        eventName scopeAddress contractAddress amount epoch oldAssets newAssets price
    """,
    db_filename="infinifi_subscriber.db",
    table_prefix="infinifi_sub",
)


def infinifi_risk_scope() -> StreamScope:
    """Filter by loss contracts and the registries tracking replaceable emitters."""
    contracts = {
        LOCKING_CONTROLLER: "InfiniFi LockingController",
        UNWINDING_MODULE: "InfiniFi UnwindingModule",
        SIUSD: "InfiniFi siUSD",
        ACCOUNTING: "InfiniFi iUSD oracle",
        PORTAL_HUB: "InfiniFi OutlandVaults",
        CORE: "InfiniFi Core",
        GATEWAY: "InfiniFi Gateway",
        GOVERNANCE_TOKEN: "InfiniFi INFI token",
        EMERGENCY_WITHDRAWAL: "InfiniFi EmergencyWithdrawal",
        FARM_REGISTRY: "InfiniFi FarmRegistry",
    }
    return StreamScope(
        addresses={1: {address.lower() for address in contracts}},
        labels={(address.lower(), 1): StreamLabel(label, "infinifi") for address, label in contracts.items()},
    )
