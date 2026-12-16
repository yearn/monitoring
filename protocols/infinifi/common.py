"""Shared InfiniFi addresses and small chain helpers.

Farm liquidity and escrow book values are denominated in the farm's asset
token. Every funded farm today uses USDC, so a unit of that token is one
dollar. A farm whose asset is not one of these stables is left out of a
liquidity sum rather than priced as if it were.
"""

import os
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

from eth_utils import to_checksum_address

from utils.alert import Alert, send_alert
from utils.logger import get_logger
from utils.telegram import send_error_message

logger = get_logger("infinifi.common")

EXPLORER = "https://etherscan.io"
# Keeps a Telegram error readable in the errors-chat note about a skipped dedicated chat.
_MAX_REASON_CHARS = 200
WAD = 10**18

# Asset tokens whose unit is treated as one dollar.
USD_STABLE_SYMBOLS = frozenset({"USDC", "USDT", "DAI", "USDS"})

IUSD = to_checksum_address("0x48f9e38f3070AD8945DFEae3FA70987722E3D89c")
SIUSD = to_checksum_address("0xDBDC1Ef57537E34680B898E1FEBD3D68c7389bCB")
ACCOUNTING = to_checksum_address("0x7A5C5dbA4fbD0e1e1A2eCDBe752fAe55f6E842B3")
FARM_REGISTRY = to_checksum_address("0xF5f2718708f471e43968271956CC01aaA8c46119")
LOCKING_CONTROLLER = to_checksum_address("0x1d95cC100D6Cd9C7BbDbD7Cb328d99b3D6037fF7")
UNWINDING_MODULE = to_checksum_address("0x7092A43aE5407666C78dBEA657a1891f42b3dFcc")
# The indexer watches PriceSet only on this oracle. A replaced oracle needs an indexer config edit.
ORACLE_IUSD = to_checksum_address("0x8ABc952f91dB6695E765744ae340BC5eA4B344c1")
REDEEM_CONTROLLER = to_checksum_address("0xCb1747E89a43DEdcF4A2b831a0D94859EFeC7601")
CORE = to_checksum_address("0xF6d48735EcCf12bDC1DF2674b1ce3fcb3bD25490")
EMERGENCY_WITHDRAWAL = to_checksum_address("0xa406aFC7967C63C5c454AD1f0e0dB9a761fe26e9")
GATEWAY = to_checksum_address("0x3f04b65Ddbd87f9CE0A2e7Eb24d80e7fb87625b5")
PORTAL_HUB = to_checksum_address("0x13025F34C1ec2A16bF68f3a3c4e986a3E85CED61")

# yearn-envio#79 indexes InfiniFi risk events from this block. Its emitters are
# the ones registered at the block before, hard-coded in the indexer config.
INDEXED_EVENT_START_BLOCK = 26_594_127
# OutlandVaults in the indexer config (Base, Monad). A new chain needs an indexer config edit.
INDEXED_OUTLAND_VAULTS = frozenset(
    {
        to_checksum_address("0x4197F2ADFCe9fDeB36B02e96737Ddf646C841e45"),
        to_checksum_address("0x77776F422B7EB0A95ccD35fBd088A5957D4408eA"),
    }
)

# FarmRegistry farm types. 1 is instant-withdrawal farms.
LIQUID_FARM_TYPE = 1
MATURITY_FARM_TYPE = 2


def view(name: str, outputs: list[str], inputs: list[str] | None = None) -> dict:
    """Build a minimal read-only ABI entry.

    Args:
        name: Function name.
        outputs: Solidity output types.
        inputs: Solidity input types. Empty when the function takes none.

    Returns:
        An ABI function object accepted by web3.
    """
    return {
        "name": name,
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "", "type": kind} for kind in inputs or []],
        "outputs": [{"name": "", "type": kind} for kind in outputs],
    }


def event(name: str, inputs: list[tuple[str, str, bool]]) -> dict:
    """Build an ABI event entry.

    Args:
        name: Event name.
        inputs: ``(name, solidity type, indexed)`` for each argument.

    Returns:
        An ABI event object accepted by web3.
    """
    return {
        "name": name,
        "type": "event",
        "anonymous": False,
        "inputs": [{"name": field, "type": kind, "indexed": indexed} for field, kind, indexed in inputs],
    }


def address_link(address: str) -> str:
    """Markdown link to the address on Etherscan."""
    return f"[{address}]({EXPLORER}/address/{address})"


def tx_link(transaction_hash: str) -> str:
    """Markdown link to a transaction on Etherscan."""
    return f"[{transaction_hash}]({EXPLORER}/tx/{transaction_hash})"


def token_amount(raw: int, decimals: int) -> Decimal:
    """Scale an integer token amount into whole tokens.

    Args:
        raw: On-chain integer amount.
        decimals: Token decimals.

    Returns:
        The amount in whole tokens.
    """
    return Decimal(raw) / Decimal(10) ** decimals


def usd(amount: Decimal) -> str:
    """Format a dollar amount for an alert."""
    return f"${amount:,.2f}"


def transaction_hash(log: dict) -> str:
    """Return the 0x-prefixed hash of a web3 log entry."""
    raw = log["transactionHash"].hex()
    return raw if raw.startswith("0x") else f"0x{raw}"


def indexed_event_start_block() -> int:
    """Return the first mainnet block the Envio deployment indexes for InfiniFi.

    ``INFINIFI_EVENT_START_BLOCK`` overrides the block for a redeployed indexer.
    """
    raw = os.getenv("INFINIFI_EVENT_START_BLOCK")
    if not raw:
        return INDEXED_EVENT_START_BLOCK
    block = int(raw)
    if block <= 0:
        raise ValueError("INFINIFI_EVENT_START_BLOCK must be positive")
    return block


def live_event_cutover_block() -> int | None:
    """Return the first block assigned to live production delivery, when enabled."""
    if os.getenv("INFINIFI_LIVE_DELIVERY", "shadow") != "production":
        return None
    value = int(os.getenv("INFINIFI_LIVE_FROM_BLOCK", "0"))
    if value <= 0:
        raise ValueError("INFINIFI_LIVE_FROM_BLOCK must be positive for production delivery")
    if value < indexed_event_start_block():
        raise ValueError("INFINIFI_LIVE_FROM_BLOCK must not precede the first indexed InfiniFi block")
    return value


def deliver_with_fallback(alert: Alert, send: Callable[[Alert], bool] | None = None) -> Alert | None:
    """Send ``alert``, using the protocol group when its dedicated chat does not take it.

    A dedicated chat, such as the custody chat, is a second place a send can fail:
    the bot may not be in it, or its id may be wrong. That must not hold back the
    alert, or the checks queued behind it in the same run. The protocol group is
    where the alert went before the dedicated chat existed, and the errors chat is
    told why the dedicated chat was skipped.

    Args:
        alert: Alert to send.
        send: Sender returning True once Telegram accepted the message. Defaults to
            ``send_alert``.

    Returns:
        The alert as delivered, with its channel cleared when the protocol group
        took it, or None when Telegram skipped it.
    """
    send = send or send_alert
    if alert.channel and alert.channel != alert.protocol:
        try:
            if send(alert):
                return alert
            reason = "the send was skipped"
        except Exception as error:  # noqa: BLE001 - any failure falls back to the protocol group
            reason = str(error)[:_MAX_REASON_CHARS]
        logger.warning("%s chat did not take an alert (%s); using the %s group", alert.channel, reason, alert.protocol)
        try:
            send_error_message(
                f"Infinifi {alert.channel} chat did not take an alert ({reason}). "
                f"It was sent to the {alert.protocol} group instead.",
                alert.protocol,
            )
        except Exception:  # noqa: BLE001 - the note is best-effort; the alert still has to go out
            logger.warning("Could not report the skipped %s chat", alert.channel, exc_info=True)
        alert = replace(alert, channel="")
    return alert if send(alert) else None


def require_delivery(alert: Alert) -> None:
    """Leave the notification pending when Telegram skips delivery.

    Raises:
        RuntimeError: Neither the alert's dedicated chat nor the protocol group took it.
    """
    if deliver_with_fallback(alert) is None:
        raise RuntimeError("Telegram skipped the InfiniFi alert")
