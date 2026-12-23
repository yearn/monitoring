"""Monitor CAP cUSD reserve liquidity, pauses, oracle freshness and large mints."""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any
from uuid import uuid4

from web3 import Web3

from protocols.cap.common import alert_on_list_change
from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.breach import band_severity, latched, update_breach
from utils.cache import (
    DAILY_CACHE_STALE_AFTER_SECONDS,
    cache_filename,
    cache_key_is_stale,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_to_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.config import Config
from utils.formatting import address_link
from utils.logger import get_logger
from utils.multicall import Call, aggregate3, block_number_call, block_timestamp_call
from utils.runner import run_checks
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
# A level already alerted holds until the withdrawable share recovers past its
# limit by this much, so a share hovering at a limit does not alert, and
# dispatch, on every dip.
LIQUIDITY_RECOVERY_MARGIN = Decimal("0.005")
# An asset below this share of total reserves is not alerted on its own.
MIN_ASSET_SHARE = Decimal("0.01")

CACHE_KEY_LIQUIDITY = "CAP_LIQUIDITY"
CACHE_KEY_LIQUIDITY_ASSET_PREFIX = "CAP_LIQUIDITY_ASSET_"
CACHE_KEY_ASSET_SET = "CAP_ASSET_SET"
CACHE_KEY_PAUSE = "CAP_PAUSE"
CACHE_KEY_ORACLE = "CAP_ORACLE"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


class CapReadError(RuntimeError):
    """A read one check needs failed. The other checks still run."""


@dataclass(frozen=True)
class AssetReserve:
    """One cUSD reserve asset's liquidity and status at the pinned block."""

    address: str
    symbol: str
    decimals: int
    withdrawable: int
    total_supplied: int
    # None when the pause read failed.
    cusd_paused: bool | None
    lender_paused: bool | None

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
    # True when the adapter config or the staleness limit could not be read.
    config_failed: bool = False


@dataclass(frozen=True)
class ReserveDirectory:
    """Asset list, vaults and oracle adapter config, read before the per-asset calls.

    An oracle entry is None when its read failed.
    """

    block_number: int
    assets: list[str]
    vaults: list[str]
    staleness: list[int | None]
    primary: list[tuple[str, bytes] | None]
    backup: list[tuple[str, bytes] | None]


@dataclass(frozen=True)
class ReserveSnapshot:
    """Everything the liquidity checks read, pinned to one block.

    ``protocol_paused`` and ``total_supply`` are None when their read failed.
    """

    assets: list[str]
    protocol_paused: bool | None
    reserves: list[AssetReserve]
    oracles: list[AssetOracle]
    block_timestamp: int
    total_supply: int | None


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        return 0


def _format_units(raw_value: int) -> Decimal:
    return Decimal(raw_value) / (Decimal(10) ** CUSD_DECIMALS)


def _dispatch_state(key: str) -> tuple[AlertSeverity | None, str]:
    """Return the level the current breach is held at and the emergency id sent for it.

    This is kept apart from the Telegram latch in ``utils.breach``, which moves
    only after Telegram takes the alert. While Telegram is down that latch stays
    empty, and a share crossing a limit back and forth would otherwise look like
    a new breach, and dispatch, each time.
    """
    stored = str(get_last_value_for_key_from_file(cache_filename, f"{key}_dispatch") or "")
    level, _, dispatch_id = stored.partition("|")
    return (AlertSeverity(level) if level else None), dispatch_id


def _set_dispatch_state(key: str, severity: AlertSeverity | None, dispatch_id: str = "") -> None:
    """Store the level the breach is held at, or clear it once the breach is over."""
    if (severity, dispatch_id) != _dispatch_state(key):
        value = f"{severity.value}|{dispatch_id}" if severity is not None else ""
        write_last_value_to_file(cache_filename, f"{key}_dispatch", value)


def _rearm(key: str) -> None:
    """End the current breach, so the next one alerts and dispatches as new."""
    update_breach(key, None)
    _set_dispatch_state(key, None)


def _liquidity_severity(ratio: Decimal, previous: AlertSeverity | None) -> AlertSeverity | None:
    """Return the severity of a withdrawable share, holding a latched level until it recovers by the margin."""
    return band_severity(
        ratio,
        previous,
        high=HIGH_LIQUIDITY_THRESHOLD,
        critical=CRITICAL_LIQUIDITY_THRESHOLD,
        margin=LIQUIDITY_RECOVERY_MARGIN,
    )


def _threshold(severity: AlertSeverity) -> Decimal:
    """Return the withdrawable share that ``severity`` alerts below."""
    return CRITICAL_LIQUIDITY_THRESHOLD if severity is AlertSeverity.CRITICAL else HIGH_LIQUIDITY_THRESHOLD


def _summarize(reserves: list[AssetReserve]) -> tuple[list[str], Decimal, Decimal]:
    """Return one line per asset, total withdrawable and total supplied, in whole tokens at par."""
    lines = []
    total_withdrawable = Decimal(0)
    total_supplied = Decimal(0)
    for reserve in reserves:
        withdrawable, supplied = reserve.withdrawable_units, reserve.supplied_units
        share = f"{withdrawable / supplied:.2%}" if supplied > 0 else "n/a"
        flag = " ⚠️" if supplied > 0 and withdrawable < supplied * HIGH_LIQUIDITY_THRESHOLD else ""
        lines.append(f"{reserve.symbol}: {withdrawable:,.6f} of {supplied:,.6f} ({share}){flag}")
        total_withdrawable += withdrawable
        total_supplied += supplied
    return lines, total_withdrawable, total_supplied


def check_total_liquidity(reserves: list[AssetReserve]) -> None:
    """Alert when total withdrawable liquidity falls below 10% (HIGH) or 3% (CRITICAL) of supplied.

    This is the alert that triggers emergency withdrawal. It alerts once per
    level, repeats while it lasts (see ``utils.alert_reminder``), and holds a
    level until the share recovers past the limit by ``LIQUIDITY_RECOVERY_MARGIN``.
    Emergency withdrawal is dispatched once each time the level rises, whether
    or not Telegram takes the alert.

    Args:
        reserves: Every cUSD reserve asset read at one block.
    """
    # Keep uint256 amounts precise even when other monitors lower the global Decimal precision.
    with localcontext(prec=100):
        lines, total_withdrawable, total_supplied = _summarize(reserves)
        for line in lines:
            logger.info("%s", line)
        if total_supplied <= 0:
            logger.warning("CAP total TVL is zero; skipping withdrawable liquidity ratio check")
            # Nothing is left to withdraw, so a breach after reserves return is a new one.
            _rearm(CACHE_KEY_LIQUIDITY)
            return

        ratio = total_withdrawable / total_supplied
        logger.info("CAP withdrawable liquidity: %.2f%% of total TVL %s", ratio * Decimal(100), total_supplied)
        held, dispatch_id = _dispatch_state(CACHE_KEY_LIQUIDITY)
        severity = _liquidity_severity(ratio, held)
        if severity is None:
            _rearm(CACHE_KEY_LIQUIDITY)
            return

        threshold = _threshold(severity)
        message = (
            "🔻 CAP Withdrawable Liquidity (Mainnet)\n"
            "Withdrawable of supplied, per asset:\n"
            + "\n".join(lines)
            + f"\nTotal withdrawable: {total_withdrawable:,.6f}\n"
            f"Total TVL: {total_supplied:,.6f}\n"
            f"Withdrawable / TVL: {ratio * Decimal(100):,.2f}%\n"
            f"Threshold: {threshold:.0%} of TVL ({total_supplied * threshold:,.6f})\n"
            f"🔗 cUSD {address_link(CUSD)}"
        )
        # A rise gets a new emergency id, stored before the send. A later run at the
        # same level carries the same id, so a retry after a failed Telegram send is
        # dropped by the dispatch queue. A fall to a lower level does not dispatch:
        # the worse level already did.
        if held is None or (severity is AlertSeverity.CRITICAL and held is not AlertSeverity.CRITICAL):
            dispatch_id = uuid4().hex
        elif severity is not held:
            dispatch_id = ""
        _set_dispatch_state(CACHE_KEY_LIQUIDITY, severity, dispatch_id)
        alert = Alert(severity, message, PROTOCOL, dispatch=bool(dispatch_id), dispatch_id=dispatch_id or None)
        update_breach(CACHE_KEY_LIQUIDITY, alert)


def check_asset_liquidity(reserve: AssetReserve, reserves: list[AssetReserve]) -> None:
    """Alert when one reserve asset's withdrawable share falls below a threshold.

    This notifies without triggering emergency withdrawal: the total check
    decides that. An asset that is the only funded one is the total, and an
    asset below ``MIN_ASSET_SHARE`` of reserves is too small to page on.

    Args:
        reserve: The asset to check.
        reserves: Every cUSD reserve asset read at one block.
    """
    key = f"{CACHE_KEY_LIQUIDITY_ASSET_PREFIX}{reserve.address.lower()}"
    with localcontext(prec=100):
        _lines, total_withdrawable, total_supplied = _summarize(reserves)
        withdrawable, supplied = reserve.withdrawable_units, reserve.supplied_units
        funded = sum(1 for other in reserves if other.supplied_units > 0)
        if funded < 2 or supplied <= 0 or supplied < total_supplied * MIN_ASSET_SHARE:
            update_breach(key, None)
            return

        ratio = withdrawable / supplied
        severity = _liquidity_severity(ratio, latched(key)[0])
        if severity is None:
            update_breach(key, None)
            return

        message = (
            "🔻 CAP Reserve Asset Liquidity (Mainnet)\n"
            f"{reserve.symbol} {address_link(reserve.address)}\n"
            f"Withdrawable: {withdrawable:,.6f} of {supplied:,.6f} ({ratio:.2%})\n"
            f"Threshold: {_threshold(severity):.0%} of this asset's supplied amount\n"
            f"Share of reserves: {supplied / total_supplied:.2%}\n"
            f"Total withdrawable / TVL: {total_withdrawable / total_supplied:.2%}\n"
            "One asset alone does not trigger emergency withdrawal; the total does.\n"
            f"🔗 cUSD {address_link(CUSD)}"
        )
        update_breach(key, Alert(severity, message, PROTOCOL, dispatch=False))


def check_asset_set(assets: list[str]) -> None:
    """Alert when cUSD's reserve asset list changes; the first run stores a silent baseline.

    Args:
        assets: Addresses from ``cUSD.assets()``.
    """

    def build_alert(added: list[str], removed: list[str]) -> Alert:
        lines = ["*CAP cUSD reserve assets changed*"]
        for title, changed in ("Added:", added), ("Removed:", removed), ("Now:", [a.lower() for a in assets]):
            if changed:
                lines.append(title)
                lines.extend(f"- {address_link(Web3.to_checksum_address(asset))}" for asset in changed)
        lines.append(f"🔗 cUSD {address_link(CUSD)}")
        return Alert(AlertSeverity.MEDIUM, "\n".join(lines), PROTOCOL)

    alert_on_list_change(CACHE_KEY_ASSET_SET, assets, build_alert)


def check_paused(protocol_paused: bool | None, reserves: list[AssetReserve]) -> None:
    """Alert when cUSD or a Lender reserve is paused, and again when the paused set changes.

    A cUSD pause blocks mints and redemptions (HIGH, repeated daily while it
    lasts). A Lender reserve pause only blocks new borrowing (MEDIUM).

    Args:
        protocol_paused: Result of ``cUSD.paused()``, or None when the read failed.
        reserves: Every cUSD reserve asset read at one block.

    Raises:
        CapReadError: A pause read failed. The latch is left as it was.
    """
    unread = (
        (["cUSD.paused()"] if protocol_paused is None else [])
        + [f"cUSD.paused({reserve.symbol})" for reserve in reserves if reserve.cusd_paused is None]
        + [f"Lender.reservesData({reserve.symbol})" for reserve in reserves if reserve.lender_paused is None]
    )
    if unread:
        raise CapReadError(f"CAP pause state was not checked, reads failed: {', '.join(unread)}")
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
            + f"\n🔗 cUSD {address_link(CUSD)}\n🔗 Lender {address_link(LENDER)}"
        )
        alert = Alert(severity, message, PROTOCOL, dispatch=False)
    update_breach(CACHE_KEY_PAUSE, alert, ", ".join(items))


def _feed_problem(symbol: str, label: str, feed: OracleFeed, staleness: int, now: int) -> tuple[str, str] | None:
    """Return a latch token and a detail line when ``feed`` cannot give ``getPrice`` a usable price.

    ``PriceOracle.getPrice`` hides a bad primary behind a good backup and reverts
    when both are bad, so each adapter is judged on its own. The checks match
    ``getPrice``: a zero price is rejected, and so is an age strictly above the
    limit, including a limit of zero. Two cases make ``getPrice`` revert even
    with a good backup: an unset primary adapter, whose empty answer cannot be
    decoded, and a timestamp after the block, which underflows the age. An
    unset backup is not a problem.
    """
    if not feed.configured:
        if label == "primary":
            return f"{symbol}:{label}:unset", f"{symbol} {label}: no adapter is set, so getPrice reverts"
        return None
    if feed.failed:
        return f"{symbol}:{label}:failed", f"{symbol} {label}: read failed"
    if feed.price == 0:
        return f"{symbol}:{label}:zero", f"{symbol} {label}: price is zero"
    if feed.updated > now:
        ahead = feed.updated - now
        detail = f"{symbol} {label}: price {feed.price}, timestamp {ahead:,}s after the block, so getPrice reverts"
        return f"{symbol}:{label}:future", detail
    age = now - feed.updated
    if age > staleness:
        detail = f"{symbol} {label}: price {feed.price}, updated {age:,}s ago (limit {staleness:,}s)"
        return f"{symbol}:{label}:stale", detail
    return None


def check_oracle_staleness(oracles: list[AssetOracle], now: int) -> None:
    """Alert when a reserve asset's primary feed, or a configured backup, cannot give a usable price.

    That is a feed that is stale, zero, unreadable or dated after the block, a
    primary adapter that is not set, or oracle config that could not be read.

    Args:
        oracles: Per-asset primary and backup adapter results at the pinned block.
        now: Timestamp of the pinned block.
    """
    problems, details = [], []
    for oracle in oracles:
        if oracle.config_failed:
            problems.append(f"{oracle.symbol}:config:failed")
            details.append(f"{oracle.symbol}: oracle config read failed, so its prices were not checked")
            continue
        for label, feed in ("primary", oracle.primary), ("backup", oracle.backup):
            problem = _feed_problem(oracle.symbol, label, feed, oracle.staleness, now)
            if problem is not None:
                token, detail = problem
                problems.append(token)
                details.append(detail)
    alert = None
    if problems:
        message = (
            "*CAP oracle price unusable*\n"
            + "\n".join(f"- {line}" for line in details)
            + f"\n🔗 Oracle {address_link(ORACLE)}"
        )
        alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    update_breach(CACHE_KEY_ORACLE, alert, ",".join(problems))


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


def _oracle_config(value: Any) -> tuple[str, bytes] | None:
    """Normalize ``priceOracleData`` into an adapter address and its calldata payload, or None when the read failed."""
    if value is None:
        return None
    adapter, payload = value[0], value[1]
    if isinstance(payload, str):
        payload = bytes.fromhex(payload.removeprefix("0x"))
    return Web3.to_checksum_address(adapter), bytes(payload)


def _oracle_feed(config: tuple[str, bytes] | None, result: Any) -> OracleFeed:
    """Build a feed from its adapter config and staticcall result, which is None when it reverted."""
    configured = config is not None and not _is_zero_address(config[0])
    if not configured:
        return OracleFeed(configured=False, failed=False, price=0, updated=0)
    if result is None:
        return OracleFeed(configured=True, failed=True, price=0, updated=0)
    return OracleFeed(configured=True, failed=False, price=int(result[0]), updated=int(result[1]))


def load_directory(client: Any) -> ReserveDirectory:
    """Read the asset list, vault addresses and oracle adapter config at one block.

    Costs two RPC calls: one multicall for the block number and ``cUSD.assets()``,
    and one at that block for the vaults and oracle config.
    The asset list is available before that multicall so a list change can alert
    even when a later vault read fails. The oracle reads may fail without
    stopping the liquidity check; a failed one is None in the directory.

    Args:
        client: Mainnet Web3 client.

    Returns:
        The directory used to build the per-asset calls.
    """
    ctoken = client.eth.contract(address=CUSD, abi=load_abi("protocols/cap/abi/CToken.json"))
    oracle = client.eth.contract(address=ORACLE, abi=load_abi("protocols/cap/abi/Oracle.json"))
    block_number, assets = aggregate3(client, [block_number_call(client), Call(ctoken, "assets")], "latest")
    block_number, assets = int(block_number), list(assets)
    calls = []
    for asset in assets:
        calls += [
            Call(ctoken, "fractionalReserveVault", (asset,)),
            Call(oracle, "priceOracleData", (asset,), allow_failure=True),
            Call(oracle, "priceBackupOracleData", (asset,), allow_failure=True),
            Call(oracle, "staleness", (asset,), allow_failure=True),
        ]
    rows = aggregate3(client, calls, block_number) if calls else []
    vaults, primary, backup, staleness = [], [], [], []
    for index in range(len(assets)):
        vault, primary_data, backup_data, max_age = rows[index * 4 : (index + 1) * 4]
        vaults.append(vault)
        primary.append(_oracle_config(primary_data))
        backup.append(_oracle_config(backup_data))
        staleness.append(int(max_age) if max_age is not None else None)
        if primary[-1] is None or backup[-1] is None or max_age is None:
            logger.warning("CAP oracle config read failed for %s", assets[index])
    return ReserveDirectory(block_number, assets, vaults, staleness, primary, backup)


def load_snapshot(client: Any, directory: ReserveDirectory) -> ReserveSnapshot:
    """Read balances, pauses, supply and each configured oracle adapter at ``directory``'s block.

    An asset whose fractional reserve vault is unset contributes only cUSD's direct
    token balance. Only the balance reads the liquidity check needs are required:
    a pause, supply or adapter read may fail without hiding the others.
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
    vault_abi = load_abi("common-abi/YearnV3Vault.json")
    erc20_abi = load_abi("common-abi/ERC20.json")

    calls = [
        block_timestamp_call(client),
        Call(ctoken, "paused()", allow_failure=True),
        Call(ctoken, "totalSupply", allow_failure=True),
    ]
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
            Call(ctoken, "paused(address)", (asset,), allow_failure=True),
            Call(lender, "reservesData", (asset,), allow_failure=True),
        ]
    feed_slots: list[tuple[int, str]] = []
    for index, (primary, backup) in enumerate(zip(directory.primary, directory.backup, strict=True)):
        for label, config in ("primary", primary), ("backup", backup):
            if config is None or _is_zero_address(config[0]):
                continue
            adapter, payload = config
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
                cusd_paused=bool(asset_paused) if asset_paused is not None else None,
                # reservesData: (id, vault, debtToken, interestReceiver, decimals, paused, minBorrow)
                lender_paused=bool(reserve_data[5]) if reserve_data is not None else None,
            )
        )
    feed_results: dict[tuple[int, str], Any] = {}
    for slot in feed_slots:
        feed_results[slot] = take()
    oracles = []
    for index, symbol in enumerate(symbols):
        primary = _oracle_feed(directory.primary[index], feed_results.get((index, "primary")))
        backup = _oracle_feed(directory.backup[index], feed_results.get((index, "backup")))
        if primary.failed or backup.failed:
            logger.warning("CAP oracle adapter read failed for %s", symbol)
        max_age = directory.staleness[index]
        config_failed = max_age is None or directory.primary[index] is None or directory.backup[index] is None
        oracles.append(AssetOracle(symbol, max_age or 0, primary, backup, config_failed))
    return ReserveSnapshot(
        assets=directory.assets,
        protocol_paused=bool(protocol_paused) if protocol_paused is not None else None,
        reserves=reserves,
        oracles=oracles,
        block_timestamp=int(block_timestamp),
        total_supply=int(total_supply) if total_supply is not None else None,
    )


def _check_large_mint(total_supply: int | None) -> None:
    """Run the large-mint check, failing on its own when ``totalSupply`` could not be read."""
    if total_supply is None:
        raise CapReadError("CAP large mint was not checked: cUSD.totalSupply() read failed")
    check_large_mint(total_supply)


def main() -> None:
    """Read cUSD reserves at one Mainnet block and run every liquidity check."""
    client = ChainManager.get_client(Chain.MAINNET)
    directory = load_directory(client)
    label = f"CAP block {directory.block_number}"
    checks: list[tuple[str, Callable[[], None]]] = [("asset list", lambda: check_asset_set(directory.assets))]
    try:
        snapshot = load_snapshot(client, directory)
    except Exception:
        # A new asset whose vault or token reads revert must still alert as a list change.
        run_checks(checks, label)
        raise
    reserves = snapshot.reserves
    checks.append(("total liquidity", lambda: check_total_liquidity(reserves)))
    checks += [
        (f"{reserve.symbol} liquidity", lambda reserve=reserve: check_asset_liquidity(reserve, reserves))
        for reserve in reserves
    ]
    checks += [
        ("pauses", lambda: check_paused(snapshot.protocol_paused, reserves)),
        ("oracles", lambda: check_oracle_staleness(snapshot.oracles, snapshot.block_timestamp)),
        ("large mint", lambda: _check_large_mint(snapshot.total_supply)),
    ]
    run_checks(checks, label)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    logger.info("Running liquidity checks for CAP protocol")
    run_with_alert(main, PROTOCOL)
