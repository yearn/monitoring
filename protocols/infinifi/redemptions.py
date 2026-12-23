"""On-chain InfiniFi redemption queue and collateral needed to fund it."""

from dataclasses import dataclass
from decimal import Decimal

from protocols.infinifi.common import REDEEM_CONTROLLER, batch_call, token_amount, usd, view
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    get_fresh_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.formatting import address_link
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
_KEY = f"{PROTOCOL}_redemption_queue_breach"
_ABI = [
    view("queueLength", ["uint256"]),
    view("totalPendingClaims", ["uint256"]),
    view("totalEnqueuedRedemptions", ["uint256"]),
    view("assetToken", ["address"]),
    view("receiptToAsset", ["uint256"], ["uint256"]),
]


@dataclass(frozen=True)
class RedemptionQueue:
    """Queued iUSD, funded claims, and the collateral still needed to fund the queue."""

    length: int
    pending_claims: int
    enqueued: int
    asset_decimals: int
    unfunded_assets: int

    @property
    def unfunded_usd(self) -> Decimal:
        """Return the collateral needed to fund the queue, in normalized USD units."""
        return token_amount(self.unfunded_assets, self.asset_decimals)


def fetch_redemption_queue(client: Web3Client, block_number: int) -> RedemptionQueue:
    """Read the redemption queue and convert unfunded iUSD to collateral at the same block."""
    redeem = client.get_contract(REDEEM_CONTROLLER, _ABI).functions
    asset, enqueued_raw, length, pending_claims = batch_call(
        client,
        [redeem.assetToken(), redeem.totalEnqueuedRedemptions(), redeem.queueLength(), redeem.totalPendingClaims()],
        block_number,
    )
    enqueued = int(enqueued_raw)
    token = client.get_contract(asset, [view("decimals", ["uint8"])]).functions
    # The conversion depends on the enqueued amount, so it rides with the decimals read.
    conversion = [redeem.receiptToAsset(enqueued)] if enqueued else []
    decimals, *unfunded = batch_call(client, [token.decimals(), *conversion], block_number)
    return RedemptionQueue(
        int(length),
        int(pending_claims),
        enqueued,
        int(decimals),
        int(unfunded[0]) if unfunded else 0,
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
        f"Funded, unclaimed collateral: {usd(token_amount(pending_claims, claim_decimals))}\n"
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
        if not send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL)):
            return
    write_last_value_with_timestamp_to_file(cache_filename, _KEY, 1 if message is not None else 0)
