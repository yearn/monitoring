"""Monitor CAP cUSD reserve liquidity, pauses, oracle freshness and large mints."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from web3 import Web3

from utils import alert_latch
from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import (
    DAILY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    cache_key_is_stale,
    get_fresh_last_value_for_key_from_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.config import Config
from utils.logger import get_logger
from utils.multicall import Call, aggregate3, block_timestamp_call
from utils.web3_wrapper import ChainManager

CUSD = "0xcCcc62962d17b8914c62D74FfB843d73B2a3cccC"
LENDER = "0x15622c3dbbc5614E6DFa9446603c1779647f01FC"
ORACLE = "0xcD7f45566bc0E7303fB92A93969BB4D3f6e662bb"
PROTOCOL = "cap"
logger = get_logger(PROTOCOL)

CUSD_DECIMALS = 18
MINT_THRESHOLD_PERCENT = Decimal(Config.get_env("CUSD_LARGE_MINT_THRESHOLD_PERCENT", "0.05"))
CACHE_KEY_LAST_SUPPLY = f"{PROTOCOL}_large_mints_last_supply"
# The supply baseline is kept for a day, so hourly runs compare against roughly a
# day of minting rather than one hour.
LARGE_MINT_BASELINE_SECONDS = 24 * 60 * 60

HIGH_LIQUIDITY_THRESHOLD = Decimal("0.10")
CRITICAL_LIQUIDITY_THRESHOLD = Decimal("0.03")

CACHE_KEY_LIQUIDITY_RANK = "CAP_LIQUIDITY_RANK"
CACHE_KEY_ASSET_SET = "CAP_ASSET_SET"
CACHE_KEY_PAUSED = "CAP_PAUSED"
CACHE_KEY_ORACLE_STALE = "CAP_ORACLE_STALE"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


@dataclass(frozen=True)
class AssetReserve:
    """One cUSD reserve asset's liquidity and status at the pinned block."""

    address: str
    symbol: str
    decimals: int
    withdrawable: int
    total_supplied: int
    cusd_paused: bool
    lender_paused: bool

    @property
    def withdrawable_units(self) -> Decimal:
        """Withdrawable amount in whole tokens."""
        return Decimal(self.withdrawable) / (Decimal(10) ** self.decimals)

    @property
    def supplied_units(self) -> Decimal:
        """Total supplied amount, including borrowed funds, in whole tokens."""
        return Decimal(self.total_supplied) / (Decimal(10) ** self.decimals)


@dataclass(frozen=True)
class OracleFeed:
    """One primary or backup oracle adapter at the pinned block."""

    configured: bool
    failed: bool
    price: int
    updated: int


@dataclass(frozen=True)
class AssetOracle:
    """Primary and backup prices for one reserve asset."""

    symbol: str
    staleness: int
    primary: OracleFeed
    backup: OracleFeed


@dataclass(frozen=True)
class ReserveDirectory:
    """Asset list, vaults and oracle adapter config, read before the per-asset calls."""

    block_number: int
    assets: list[str]
    vaults: list[str]
    staleness: list[int]
    primary: list[tuple[str, bytes]]
    backup: list[tuple[str, bytes]]


@dataclass(frozen=True)
class ReserveSnapshot:
    """Everything the liquidity checks read, pinned to one block."""

    assets: list[str]
    protocol_paused: bool
    reserves: list[AssetReserve]
    oracles: list[AssetOracle]
    block_timestamp: int
    total_supply: int


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        return 0


def _format_units(raw_value: int) -> Decimal:
    return Decimal(raw_value) / (Decimal(10) ** CUSD_DECIMALS)


def _link(address: str) -> str:
    """Return a Markdown Etherscan link showing the full address."""
    return f"[{address}](https://etherscan.io/address/{address})"


def liquidity_rank(withdrawable: Decimal, supplied: Decimal) -> int:
    """Return 2 below the CRITICAL share, 1 below the HIGH share, else 0. Zero supply is 0."""
    if supplied <= 0:
        return 0
    if withdrawable < supplied * CRITICAL_LIQUIDITY_THRESHOLD:
        return 2
    if withdrawable < supplied * HIGH_LIQUIDITY_THRESHOLD:
        return 1
    return 0


def _cached_rank(key: str) -> int:
    """Return the latched rank for ``key``, or 0 when it has never been stored."""
    value = str(alert_latch.get_last_value_for_key_from_file(alert_latch.cache_filename, key))
    return int(value) if value.isdigit() else 0


def _store_rank(key: str, rank: int) -> None:
    """Store ``rank`` on the liquidity latch."""
    alert_latch.write_last_value_to_file(alert_latch.cache_filename, key, rank)


def check_liquidity(reserves: list[AssetReserve]) -> None:
    """Alert once when total or any single asset's withdrawable share breaches a threshold.

    Each asset has its own latch, so a second asset crossing the same threshold
    alerts even while the first asset's rank is unchanged. A drop is stored
    without alerting and re-arms that asset. Ranks are written only after a
    successful send, so a failed delivery retries next run.

    Args:
        reserves: Every cUSD reserve asset read at one block.
    """
    # Keep uint256 amounts precise even when other monitors lower the global Decimal precision.
    with localcontext(prec=100):
        lines = []
        total_withdrawable = Decimal(0)
        total_supplied = Decimal(0)
        asset_ranks: list[tuple[str, int]] = []
        worst_asset_rank = 0
        for reserve in reserves:
            withdrawable, supplied = reserve.withdrawable_units, reserve.supplied_units
            rank = liquidity_rank(withdrawable, supplied)
            asset_ranks.append((f"{CACHE_KEY_LIQUIDITY_RANK}_{reserve.address.lower()}", rank))
            worst_asset_rank = max(worst_asset_rank, rank)
            share = f"{withdrawable / supplied:.2%}" if supplied > 0 else "n/a"
            flag = " ⚠️" if rank else ""
            line = f"{reserve.symbol}: {withdrawable:,.6f} of {supplied:,.6f} ({share}){flag}"
            logger.info("%s", line)
            lines.append(line)
            total_withdrawable += withdrawable
            total_supplied += supplied

        if total_supplied <= 0:
            logger.warning("CAP total TVL is zero; skipping withdrawable liquidity ratio check")
            return

        total_rank = liquidity_rank(total_withdrawable, total_supplied)
        rank = max(total_rank, worst_asset_rank)
        ranks = asset_ranks + [(CACHE_KEY_LIQUIDITY_RANK, total_rank)]
        escalated = any(current > _cached_rank(key) for key, current in ranks)
        liquidity_percent = total_withdrawable / total_supplied * Decimal(100)
        logger.info("CAP withdrawable liquidity: %.2f%% of total TVL %s", liquidity_percent, total_supplied)
        if escalated and rank:
            severity = AlertSeverity.CRITICAL if rank == 2 else AlertSeverity.HIGH
            threshold = CRITICAL_LIQUIDITY_THRESHOLD if rank == 2 else HIGH_LIQUIDITY_THRESHOLD
            scope = "total" if total_rank == rank else "a single asset"
            message = (
                "🔻 CAP Withdrawable Liquidity (Mainnet)\n"
                "Withdrawable of supplied, per asset:\n"
                + "\n".join(lines)
                + f"\nTotal withdrawable: {total_withdrawable:,.6f}\n"
                f"Total TVL: {total_supplied:,.6f}\n"
                f"Withdrawable / TVL: {liquidity_percent:,.2f}%\n"
                f"Threshold: {threshold:.0%} of supplied, breached by {scope}"
                f" (total threshold {total_supplied * threshold:,.6f})\n"
                f"🔗 cUSD {_link(CUSD)}"
            )
            send_alert(Alert(severity, message, PROTOCOL))
        for key, current in ranks:
            if current != _cached_rank(key):
                _store_rank(key, current)


def check_asset_set(assets: list[str]) -> None:
    """Alert when cUSD's reserve asset list changes; the first run stores a silent baseline.

    Args:
        assets: Addresses from ``cUSD.assets()``.
    """
    fingerprint = ",".join(sorted(asset.lower() for asset in assets))
    message = (
        "*CAP cUSD reserve assets changed*\n"
        + "\n".join(f"- {_link(asset)}" for asset in assets)
        + f"\n🔗 cUSD {_link(CUSD)}"
    )
    alert_latch.alert_on_change(
        CACHE_KEY_ASSET_SET,
        fingerprint,
        Alert(AlertSeverity.MEDIUM, message, PROTOCOL),
        alert_on_first=False,
    )


def check_paused(protocol_paused: bool, reserves: list[AssetReserve]) -> None:
    """Alert when cUSD or a Lender reserve is paused, and again when the paused set changes.

    A cUSD pause blocks mints and redemptions (HIGH). A Lender reserve pause only
    blocks new borrowing (MEDIUM).

    Args:
        protocol_paused: Result of ``cUSD.paused()``.
        reserves: Every cUSD reserve asset read at one block.
    """
    cusd_items = (["cUSD (all assets)"] if protocol_paused else []) + [
        f"cUSD {reserve.symbol}" for reserve in reserves if reserve.cusd_paused
    ]
    lender_items = [f"Lender {reserve.symbol}" for reserve in reserves if reserve.lender_paused]
    items = cusd_items + lender_items
    alert = None
    if items:
        severity = AlertSeverity.HIGH if cusd_items else AlertSeverity.MEDIUM
        message = (
            "*CAP paused*\n"
            + "\n".join(f"- {item}" for item in items)
            + f"\n🔗 cUSD {_link(CUSD)}\n🔗 Lender {_link(LENDER)}"
        )
        alert = Alert(severity, message, PROTOCOL, dispatch=False)
    alert_latch.alert_on_change(CACHE_KEY_PAUSED, ",".join(items), alert)


def _feed_problem(symbol: str, label: str, feed: OracleFeed, staleness: int, now: int) -> tuple[str, str] | None:
    """Return a latch token and a detail line when ``feed`` is stale or unreadable.

    ``PriceOracle.getPrice`` hides a stale primary behind a fresh backup and reverts
    when both are stale, so each adapter is judged on its own. An unconfigured backup
    is not a problem. The comparison matches ``_isStale``: age strictly above the limit,
    including a limit of zero.
    """
    if not feed.configured:
        return None
    if feed.failed:
        return f"{symbol}:{label}:failed", f"{symbol} {label}: read failed"
    age = now - feed.updated
    if age > staleness:
        detail = f"{symbol} {label}: price {feed.price}, updated {age:,}s ago (limit {staleness:,}s)"
        return f"{symbol}:{label}:stale", detail
    return None


def check_oracle_staleness(oracles: list[AssetOracle], now: int) -> None:
    """Alert when a reserve asset's primary feed, or a configured backup, is stale or unreadable.

    Args:
        oracles: Per-asset primary and backup adapter results at the pinned block.
        now: Timestamp of the pinned block.
    """
    stale, details = [], []
    for oracle in oracles:
        for label, feed in ("primary", oracle.primary), ("backup", oracle.backup):
            problem = _feed_problem(oracle.symbol, label, feed, oracle.staleness, now)
            if problem is not None:
                token, detail = problem
                stale.append(token)
                details.append(detail)
    alert = None
    if stale:
        message = (
            "*CAP oracle price stale*\n" + "\n".join(f"- {line}" for line in details) + f"\n🔗 Oracle {_link(ORACLE)}"
        )
        alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    alert_latch.alert_on_change(CACHE_KEY_ORACLE_STALE, ",".join(stale), alert)


def check_large_mint(current_supply_raw: int) -> None:
    """Alert when cUSD totalSupply grew by the threshold since a baseline up to a day old.

    The baseline refreshes once it is a day old or right after an alert, so one
    large mint alerts once. No events are scanned.

    Args:
        current_supply_raw: cUSD ``totalSupply()`` at the pinned block.
    """
    baseline = _to_int(
        get_fresh_last_value_for_key_from_file(cache_filename, CACHE_KEY_LAST_SUPPLY, DAILY_CACHE_STALE_AFTER_SECONDS)
    )
    alerted = False
    if baseline > 0:
        delta_raw = current_supply_raw - baseline
        threshold_raw = int(baseline * MINT_THRESHOLD_PERCENT)
        if delta_raw >= threshold_raw:
            msg = (
                "*cUSD Large Mint Alert (Supply Delta)*\n\n"
                f"Threshold: {MINT_THRESHOLD_PERCENT * Decimal(100):,.2f}% of totalSupply "
                f"(~{_format_units(threshold_raw):,.2f} cUSD at previous supply)\n"
                f"Supply increase: {_format_units(delta_raw):,.2f} cUSD\n"
                f"Previous totalSupply: {_format_units(baseline):,.2f}\n"
                f"Current totalSupply: {_format_units(current_supply_raw):,.2f}\n\n"
                "This monitor intentionally uses only totalSupply deltas (no event scanning)."
            )
            send_alert(Alert(AlertSeverity.LOW, msg, PROTOCOL))
            alerted = True

    if (
        baseline <= 0
        or alerted
        or cache_key_is_stale(cache_filename, CACHE_KEY_LAST_SUPPLY, LARGE_MINT_BASELINE_SECONDS)
    ):
        write_last_value_with_timestamp_to_file(cache_filename, CACHE_KEY_LAST_SUPPLY, current_supply_raw)


def _is_zero_address(address: str) -> bool:
    """Return True for the zero address in any casing."""
    return int(address, 16) == 0


def _oracle_config(value: Any) -> tuple[str, bytes]:
    """Normalize ``priceOracleData`` into an adapter address and its calldata payload."""
    adapter, payload = value[0], value[1]
    if isinstance(payload, str):
        payload = bytes.fromhex(payload.removeprefix("0x"))
    return Web3.to_checksum_address(adapter), bytes(payload)


def _oracle_feed(configured: bool, result: Any) -> OracleFeed:
    """Build a feed from an adapter staticcall, which is None when it reverted."""
    if not configured:
        return OracleFeed(configured=False, failed=False, price=0, updated=0)
    if result is None:
        return OracleFeed(configured=True, failed=True, price=0, updated=0)
    return OracleFeed(configured=True, failed=False, price=int(result[0]), updated=int(result[1]))


def load_directory(client: Any) -> ReserveDirectory:
    """Read the asset list, vault addresses and oracle adapter config at one block.

    Costs three RPC calls: the block number, ``cUSD.assets()``, and one multicall.
    The asset list is available before that multicall so a list change can alert
    even when a later vault read fails.

    Args:
        client: Mainnet Web3 client.

    Returns:
        The directory used to build the per-asset calls.
    """
    block_number = int(client.eth.block_number)
    ctoken = client.eth.contract(address=CUSD, abi=load_abi("protocols/cap/abi/CToken.json"))
    oracle = client.eth.contract(address=ORACLE, abi=load_abi("protocols/cap/abi/Oracle.json"))
    assets = list(ctoken.functions.assets().call(block_identifier=block_number))
    calls = []
    for asset in assets:
        calls += [
            Call(ctoken, "fractionalReserveVault", (asset,)),
            Call(oracle, "priceOracleData", (asset,)),
            Call(oracle, "priceBackupOracleData", (asset,)),
            Call(oracle, "staleness", (asset,)),
        ]
    rows = aggregate3(client, calls, block_number) if calls else []
    vaults, primary, backup, staleness = [], [], [], []
    for index in range(len(assets)):
        vault, primary_data, backup_data, max_age = rows[index * 4 : (index + 1) * 4]
        vaults.append(vault)
        primary.append(_oracle_config(primary_data))
        backup.append(_oracle_config(backup_data))
        staleness.append(int(max_age))
    return ReserveDirectory(block_number, assets, vaults, staleness, primary, backup)


def load_snapshot(client: Any, directory: ReserveDirectory) -> ReserveSnapshot:
    """Read balances, pauses, supply and each configured oracle adapter at ``directory``'s block.

    An asset whose fractional reserve vault is unset contributes only cUSD's direct
    token balance. Adapter staticcalls may revert without hiding the other reads.
    ``getPrice`` is not used: it returns the backup timestamp once the primary is stale.

    Args:
        client: Mainnet Web3 client.
        directory: Asset, vault and adapter config from ``load_directory``.

    Returns:
        The reserve snapshot.
    """
    block_number = directory.block_number
    ctoken = client.eth.contract(address=CUSD, abi=load_abi("protocols/cap/abi/CToken.json"))
    lender = client.eth.contract(address=LENDER, abi=load_abi("protocols/cap/abi/Lender.json"))
    vault_abi = load_abi("protocols/cap/abi/YearnV3Vault.json")
    erc20_abi = load_abi("common-abi/ERC20.json")

    calls = [block_timestamp_call(client), Call(ctoken, "paused()"), Call(ctoken, "totalSupply")]
    vault_assets = []
    for asset, vault_address in zip(directory.assets, directory.vaults, strict=True):
        token = client.eth.contract(address=asset, abi=erc20_abi)
        if not _is_zero_address(vault_address):
            vault = client.eth.contract(address=vault_address, abi=vault_abi)
            calls.append(Call(vault, "maxWithdraw(address)", (CUSD,)))
            vault_assets.append(asset)
        calls += [
            Call(token, "balanceOf", (CUSD,)),
            Call(token, "decimals", allow_failure=True),
            Call(token, "symbol", allow_failure=True),
            Call(ctoken, "totalSupplies", (asset,)),
            Call(ctoken, "paused(address)", (asset,)),
            Call(lender, "reservesData", (asset,)),
        ]
    feed_slots: list[tuple[int, str]] = []
    for index, (primary, backup) in enumerate(zip(directory.primary, directory.backup, strict=True)):
        for label, (adapter, payload) in ("primary", primary), ("backup", backup):
            if _is_zero_address(adapter):
                continue
            target = client.eth.contract(address=adapter, abi=[])
            calls.append(
                Call(
                    target,
                    "oracleAdapter",
                    (directory.assets[index], label),
                    allow_failure=True,
                    data=payload,
                    output_types=("uint256", "uint256"),
                )
            )
            feed_slots.append((index, label))
    rows = aggregate3(client, calls, block_number)
    cursor = 0

    def take() -> Any:
        nonlocal cursor
        value = rows[cursor]
        cursor += 1
        return value

    block_timestamp, protocol_paused, total_supply = take(), take(), take()
    reserves = []
    symbols: list[str] = []
    for asset, vault_address in zip(directory.assets, directory.vaults, strict=True):
        withdrawable = int(take()) if asset in vault_assets else 0
        balance, decimals, symbol, supplied, asset_paused, reserve_data = (take() for _ in range(6))
        symbols.append(symbol or "UNKNOWN")
        reserves.append(
            AssetReserve(
                address=asset,
                symbol=symbol or "UNKNOWN",
                decimals=int(decimals) if decimals is not None else 18,
                withdrawable=withdrawable + int(balance),
                total_supplied=int(supplied),
                cusd_paused=bool(asset_paused),
                # reservesData: (id, vault, debtToken, interestReceiver, decimals, paused, minBorrow)
                lender_paused=bool(reserve_data[5]),
            )
        )
    feed_results: dict[tuple[int, str], Any] = {}
    for slot in feed_slots:
        feed_results[slot] = take()
    oracles = []
    for index, symbol in enumerate(symbols):
        primary = _oracle_feed(not _is_zero_address(directory.primary[index][0]), feed_results.get((index, "primary")))
        backup = _oracle_feed(not _is_zero_address(directory.backup[index][0]), feed_results.get((index, "backup")))
        if primary.failed or backup.failed:
            logger.warning("CAP oracle adapter read failed for %s", symbol)
        oracles.append(AssetOracle(symbol, directory.staleness[index], primary, backup))
    return ReserveSnapshot(
        assets=directory.assets,
        protocol_paused=bool(protocol_paused),
        reserves=reserves,
        oracles=oracles,
        block_timestamp=int(block_timestamp),
        total_supply=int(total_supply),
    )


def main() -> None:
    """Read cUSD reserves at one Mainnet block and run every liquidity check."""
    client = ChainManager.get_client(Chain.MAINNET)
    directory = load_directory(client)
    # Before the vault and adapter reads, so a new asset with no vault still alerts
    # and a failed send here does not skip the liquidity dispatch.
    alert_latch.run_alert_check(lambda: check_asset_set(directory.assets))
    snapshot = load_snapshot(client, directory)
    alert_latch.run_alert_check(lambda: check_liquidity(snapshot.reserves))
    alert_latch.run_alert_check(lambda: check_paused(snapshot.protocol_paused, snapshot.reserves))
    alert_latch.run_alert_check(lambda: check_oracle_staleness(snapshot.oracles, snapshot.block_timestamp))
    alert_latch.run_alert_check(lambda: check_large_mint(snapshot.total_supply))


if __name__ == "__main__":
    from utils.runner import run_with_alert

    logger.info("Running liquidity checks for CAP protocol")
    run_with_alert(main, PROTOCOL)
