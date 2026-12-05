"""On-chain InfiniFi redemption queue.

The hourly reserves script still uses the API's pending figure for the 80%
pressure ratio. This check alerts when the contract's queue or its unclaimed
redemptions are non-zero, which the API total can miss.
"""

from protocols.infinifi.common import REDEEM_CONTROLLER, address_link, token_amount, usd, view
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
_KEY = f"{PROTOCOL}_redemption_queue_breach"
_ABI = [
    view("queueLength", ["uint256"]),
    view("totalPendingClaims", ["uint256"]),
    view("totalEnqueuedRedemptions", ["uint256"]),
    view("assetToken", ["address"]),
]


def fetch_redemption_queue(client: Web3Client, block_number: int) -> tuple[int, int, int, int]:
    """Read the redemption queue at one block.

    Args:
        client: Ethereum RPC client.
        block_number: Block to read at.

    Returns:
        Queue length, pending claims in asset-token units, enqueued receipt
        tokens, and the asset token's decimals. Pending claims are collateral
        (USDC), not 18-decimal iUSD.
    """
    redeem = client.get_contract(REDEEM_CONTROLLER, _ABI).functions
    asset = redeem.assetToken().call(block_identifier=block_number)
    decimals = int(
        client.get_contract(asset, [view("decimals", ["uint8"])])
        .functions.decimals()
        .call(block_identifier=block_number)
    )
    return (
        int(redeem.queueLength().call(block_identifier=block_number)),
        int(redeem.totalPendingClaims().call(block_identifier=block_number)),
        int(redeem.totalEnqueuedRedemptions().call(block_identifier=block_number)),
        decimals,
    )


def queue_message(length: int, pending_claims: int, enqueued: int, claim_decimals: int) -> str | None:
    """Describe a non-empty redemption queue.

    Args:
        length: ``queueLength()``.
        pending_claims: ``totalPendingClaims()``, in the asset token's units.
        enqueued: ``totalEnqueuedRedemptions()``, 18-decimal receipt tokens.
        claim_decimals: Decimals of the asset token backing pending claims.

    Returns:
        Alert text when the queue or the pending claims are non-zero.
    """
    if length <= 0 and pending_claims <= 0:
        return None
    return (
        "⚠️ *Infinifi Redemption Queue*\n\n"
        f"Queue length: {length}\n"
        f"Enqueued: {usd(token_amount(enqueued, 18))}\n"
        f"Pending claims: {usd(token_amount(pending_claims, claim_decimals))}\n"
        f"RedeemController: {address_link(REDEEM_CONTROLLER)}"
    )


def check_redemption_queue(length: int, pending_claims: int, enqueued: int, claim_decimals: int) -> None:
    """Alert once while the on-chain redemption queue is non-empty.

    Args:
        length: ``queueLength()``.
        pending_claims: Pending claims in asset-token units.
        enqueued: Enqueued receipt tokens, included in the message.
        claim_decimals: Decimals of the asset token backing pending claims.
    """
    message = queue_message(length, pending_claims, enqueued, claim_decimals)
    last = int(get_fresh_last_value_for_key_from_file(cache_filename, _KEY, HOURLY_CACHE_STALE_AFTER_SECONDS))
    if message is not None and last == 0:
        send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))
    write_last_value_with_timestamp_to_file(cache_filename, _KEY, 1 if message is not None else 0)
