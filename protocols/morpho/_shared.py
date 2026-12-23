"""Shared helpers used by both v1 and v2 Morpho monitors."""

from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Sequence

from utils.abi import load_abi
from utils.chains import Chain
from utils.formatting import format_duration, format_token_amount, format_with_suffix
from utils.logger import get_logger

MORPHO_URL = "https://app.morpho.org"
PROTOCOL = "morpho"

logger = get_logger("morpho.shared")


class MorphoMonitoringError(RuntimeError):
    """Raised when Morpho monitoring cannot produce a complete result."""


class MorphoV2MonitoringError(MorphoMonitoringError):
    """Raised when configured Morpho Vault V2 monitoring is incomplete."""


class FailureLog:
    """Collects failures so one broken read does not stop the unrelated checks after it.

    Nothing recorded here is reported until ``raise_if_any``, which every monitor
    must call once all of its checks have run.
    """

    def __init__(self) -> None:
        self.failures: list[str] = []

    def record(self, label: str, error: Exception | str) -> None:
        """Record one failure under a label naming what could not be checked."""
        detail = f"{type(error).__name__}: {error}" if isinstance(error, Exception) else error
        self.failures.append(f"{label}: {detail}")

    @contextmanager
    def guard(self, label: str) -> Generator[None]:
        """Record an exception raised in the block and continue after it."""
        try:
            yield
        except Exception as e:  # noqa: BLE001 - reported by raise_if_any after the other checks ran
            logger.exception("Failed Morpho check: %s", label)
            self.record(label, e)

    def raise_if_any(self, headline: str, error_type: type[MorphoMonitoringError] = MorphoMonitoringError) -> None:
        """Raise one error naming every recorded failure."""
        if self.failures:
            raise error_type(f"{headline}: " + "; ".join(self.failures))


MORPHO_BLUE_ABI_PATH = "protocols/morpho/abi/morpho_blue.json"
ABI_VAULT_V1 = load_abi("protocols/morpho/abi/morpho.json")
ABI_VAULT_V2 = load_abi("protocols/morpho/abi/vault_v2.json")
# Any V2 adapter exposes realAssets(); this ABI carries it.
ABI_ADAPTER = load_abi("protocols/morpho/abi/morpho_vault_v1_adapter.json")

# Morpho Blue SharesMathLib virtual offsets, used to convert supply shares to assets.
VIRTUAL_SHARES = 10**6
VIRTUAL_ASSETS = 1


def read_v1_vault_queues(
    client: Any, vaults: Sequence[tuple[Any, int]], *, include_supply: bool = False
) -> list[list[bytes]]:
    """Batch-read Morpho V1 vault queues, each vault at its own block.

    All queue lengths go in one batch and all queue entries in a second one,
    however many vaults are read.

    Args:
        client: Web3 client from ``ChainManager`` for the vaults' chain.
        vaults: ``(vault contract, block number)`` pairs to read.
        include_supply: Also read the supply queue.

    Returns:
        One list of market IDs per vault, in input order. Each list holds the
        supply queue (when requested) followed by the withdrawal queue.

    Raises:
        MorphoMonitoringError: If the RPC returns fewer results than requested.
    """
    length_reads: list[tuple[int, Any, Any, int]] = []  # (vault index, length fn, entry fn, block)
    for vault_index, (contract, block_number) in enumerate(vaults):
        functions = contract.functions
        if include_supply:
            length_reads.append((vault_index, functions.supplyQueueLength, functions.supplyQueue, block_number))
        length_reads.append((vault_index, functions.withdrawQueueLength, functions.withdrawQueue, block_number))
    if not length_reads:
        return []

    with client.batch_requests() as batch:
        for _, length, _, block_number in length_reads:
            batch.add(length().call(block_identifier=block_number))
        lengths = client.execute_batch(batch)
    if len(lengths) != len(length_reads):
        raise MorphoMonitoringError(f"Expected {len(length_reads)} Morpho V1 queue lengths, got {len(lengths)}")

    entry_reads = [
        (vault_index, entry, block_number, index)
        for (vault_index, _, entry, block_number), count in zip(length_reads, lengths, strict=True)
        for index in range(int(count))
    ]
    queues: list[list[bytes]] = [[] for _ in vaults]
    if not entry_reads:
        return queues

    with client.batch_requests() as batch:
        for _, entry, block_number, index in entry_reads:
            batch.add(entry(index).call(block_identifier=block_number))
        markets = client.execute_batch(batch)
    if len(markets) != len(entry_reads):
        raise MorphoMonitoringError(f"Expected {len(entry_reads)} Morpho V1 queue entries, got {len(markets)}")
    for (vault_index, _, _, _), market_id in zip(entry_reads, markets, strict=True):
        queues[vault_index].append(bytes(market_id))
    return queues


def to_assets_down(shares: int, total_assets: int, total_shares: int) -> int:
    """Convert Morpho Blue supply shares to assets, rounding down like ``SharesMathLib``.

    Uses the market's stored totals rather than an IRM-accrued view, so it can't
    revert on a market whose IRM reverts; it only omits interest since the last update.
    """
    return shares * (total_assets + VIRTUAL_ASSETS) // (total_shares + VIRTUAL_SHARES)


def format_ts(ts: int) -> str:
    """Render a unix timestamp as local ``YYYY-MM-DD HH:MM:SS``."""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_countdown(ts: int) -> str:
    """Human-friendly time remaining until ``ts``, e.g. ``(3 days)``."""
    seconds = ts - int(datetime.now().timestamp())
    if seconds <= 0:
        return "(now)"
    days = seconds / 86400
    if days >= 1:
        n = round(days)
        return f"({n} day{'s' if n != 1 else ''})"
    hours = seconds / 3600
    if hours >= 1:
        n = round(hours)
        return f"({n} hour{'s' if n != 1 else ''})"
    n = max(round(seconds / 60), 1)
    return f"({n} minute{'s' if n != 1 else ''})"


def format_timelock(seconds: int) -> str:
    """Render a timelock duration; a zero timelock reads ``0s`` rather than ``now``."""
    return format_duration(seconds) if seconds > 0 else "0s"


def format_amount_at_risk(raw: int, decimals: int | None, symbol: str | None, total_assets: int | None) -> str:
    """Render an at-risk amount with its share of the vault, e.g. ``1.20M USDC (12.50% of vault)``.

    Dust that would round to ``0.00`` is shown in raw units instead, because any
    non-zero amount at risk is worth seeing exactly.
    """
    if decimals is None:
        amount = f"{raw:,} (raw units)"
    else:
        human = format_token_amount(raw, decimals)
        amount = str(format_with_suffix(human)) if human >= 0.01 else f"{raw:,} raw units"
    if symbol:
        amount = f"{amount} {symbol}"
    if total_assets:
        amount = f"{amount} ({raw / total_assets:.2%} of vault)"
    return amount


def get_chain_name(chain: Chain) -> str:
    """Return the chain segment used in Morpho frontend URLs."""
    if chain == Chain.MAINNET:
        return "ethereum"
    if chain == Chain.ROBINHOOD:
        return "robinhood-chain"
    return str(chain.name).lower()


def get_market_url(market_id: str, chain: Chain) -> str:
    """Build the Morpho UI URL for a market by its marketId."""
    return f"{MORPHO_URL}/{get_chain_name(chain)}/market/{market_id}/"


def get_vault_url(vault_address: str, chain: Chain) -> str:
    """Build the Morpho UI URL for a vault by address."""
    return f"{MORPHO_URL}/{get_chain_name(chain)}/vault/{vault_address}"


def format_low_liquidity_message(
    vault_name: str,
    vault_url: str,
    chain: Chain,
    total_assets_usd: float,
    liquidity_usd: float,
    threshold: float,
    *,
    version_label: str = "",
) -> str:
    """Format the common V1/V2 low-liquidity alert body."""
    liquidity_ratio = liquidity_usd / total_assets_usd
    prefix = f"{version_label} " if version_label else ""
    return (
        f"⚠️ Low liquidity in {prefix}[{vault_name}]({vault_url}) on {chain.name}\n"
        f"💰 Liquidity: ${liquidity_usd:,.2f} ({liquidity_ratio:.1%} of ${total_assets_usd:,.2f})\n"
        f"📊 Min threshold: {threshold:.1%}\n"
    )
