"""Monitor CAP cUSD reserve liquidity, pauses, oracle freshness and large mints."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_latch import alert_on_change, alert_on_escalation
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

# Calls per asset in the second multicall, in order.
ASSET_FIELDS = 9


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
class ReserveSnapshot:
    """Everything the liquidity checks read, pinned to one block."""

    assets: list[str]
    protocol_paused: bool
    reserves: list[AssetReserve]
    # (price, lastUpdated, staleness) per asset; None when an oracle read reverted.
    prices: list[tuple[int, int, int]] | None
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


def check_liquidity(reserves: list[AssetReserve]) -> None:
    """Alert once when total or any single asset's withdrawable share breaches a threshold.

    The alert fires again only when the breach worsens, or after recovery.

    Args:
        reserves: Every cUSD reserve asset read at one block.
    """
    # Keep uint256 amounts precise even when other monitors lower the global Decimal precision.
    with localcontext(prec=100):
        lines = []
        total_withdrawable = Decimal(0)
        total_supplied = Decimal(0)
        asset_rank = 0
        for reserve in reserves:
            withdrawable, supplied = reserve.withdrawable_units, reserve.supplied_units
            rank = liquidity_rank(withdrawable, supplied)
            asset_rank = max(asset_rank, rank)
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
        rank = max(total_rank, asset_rank)
        liquidity_percent = total_withdrawable / total_supplied * Decimal(100)
        logger.info("CAP withdrawable liquidity: %.2f%% of total TVL %s", liquidity_percent, total_supplied)
        alert = None
        if rank:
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
            alert = Alert(severity, message, PROTOCOL)
        alert_on_escalation(CACHE_KEY_LIQUIDITY_RANK, rank, alert)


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
    alert_on_change(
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
    alert_on_change(CACHE_KEY_PAUSED, ",".join(items), alert)


def check_oracle_staleness(prices: list[tuple[int, int, int]] | None, reserves: list[AssetReserve], now: int) -> None:
    """Alert when Cap's oracle price for a reserve asset is older than its staleness limit.

    Args:
        prices: ``(price, lastUpdated, staleness)`` per reserve, or None when the oracle read reverted.
        reserves: Every cUSD reserve asset, in the same order as ``prices``.
        now: Timestamp of the pinned block.
    """
    if prices is None:
        stale = ["oracle read failed"]
        details = ["Cap oracle getPrice/staleness reverted for a reserve asset"]
    else:
        stale, details = [], []
        for reserve, (price, updated, max_age) in zip(reserves, prices):
            age = now - updated
            if max_age and age > max_age:
                stale.append(reserve.symbol)
                details.append(f"{reserve.symbol}: price {price}, updated {age:,}s ago (limit {max_age:,}s)")
    alert = None
    if stale:
        message = (
            "*CAP oracle price stale*\n" + "\n".join(f"- {line}" for line in details) + f"\n🔗 Oracle {_link(ORACLE)}"
        )
        alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    alert_on_change(CACHE_KEY_ORACLE_STALE, ",".join(stale), alert)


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


def _oracle_prices(rows: list[Any]) -> list[tuple[int, int, int]] | None:
    """Return ``(price, lastUpdated, staleness)`` per asset, or None if any oracle read reverted.

    Args:
        rows: Alternating ``getPrice`` and ``staleness`` results, None where a subcall reverted.
    """
    prices = []
    for price_data, max_age in zip(rows[::2], rows[1::2], strict=True):
        if price_data is None or max_age is None:
            return None
        prices.append((int(price_data[0]), int(price_data[1]), int(max_age)))
    return prices


def load_reserves(client: Any) -> ReserveSnapshot:
    """Read every cUSD reserve at one Mainnet block.

    Costs four RPC calls whatever the number of assets: the block number,
    ``cUSD.assets()``, and two Multicall3 calls (vault addresses, then everything else).

    Args:
        client: Mainnet Web3 client.

    Returns:
        The reserve snapshot.
    """
    block_number = int(client.eth.block_number)
    ctoken = client.eth.contract(address=CUSD, abi=load_abi("protocols/cap/abi/CToken.json"))  # aka cusd
    lender = client.eth.contract(address=LENDER, abi=load_abi("protocols/cap/abi/Lender.json"))
    oracle = client.eth.contract(address=ORACLE, abi=load_abi("protocols/cap/abi/Oracle.json"))
    vault_abi = load_abi("protocols/cap/abi/YearnV3Vault.json")
    erc20_abi = load_abi("common-abi/ERC20.json")

    assets = list(ctoken.functions.assets().call(block_identifier=block_number))

    # Multicall 1: vault addresses for each asset.
    vaults = aggregate3(client, [Call(ctoken, "fractionalReserveVault", (asset,)) for asset in assets], block_number)

    # Multicall 2: liquidity, pauses and supply, plus oracle reads that may revert
    # without hiding the rest.
    calls = [block_timestamp_call(client), Call(ctoken, "paused()"), Call(ctoken, "totalSupply")]
    for asset, vault_address in zip(assets, vaults, strict=True):
        vault = client.eth.contract(address=vault_address, abi=vault_abi)
        token = client.eth.contract(address=asset, abi=erc20_abi)
        calls += [
            Call(vault, "maxWithdraw(address)", (CUSD,)),
            Call(token, "balanceOf", (CUSD,)),
            Call(token, "decimals", allow_failure=True),
            Call(token, "symbol", allow_failure=True),
            Call(ctoken, "totalSupplies", (asset,)),
            Call(ctoken, "paused(address)", (asset,)),
            Call(lender, "reservesData", (asset,)),
            Call(oracle, "getPrice", (asset,), allow_failure=True),
            Call(oracle, "staleness", (asset,), allow_failure=True),
        ]
    block_timestamp, protocol_paused, total_supply, *rows = aggregate3(client, calls, block_number)

    reserves = []
    oracle_rows: list[Any] = []
    for index, asset in enumerate(assets):
        (withdrawable, balance, decimals, symbol, supplied, asset_paused, reserve_data, price, max_age) = rows[
            index * ASSET_FIELDS : (index + 1) * ASSET_FIELDS
        ]
        reserves.append(
            AssetReserve(
                address=asset,
                symbol=symbol or "UNKNOWN",
                decimals=int(decimals) if decimals is not None else 18,
                withdrawable=int(withdrawable) + int(balance),
                total_supplied=int(supplied),
                cusd_paused=bool(asset_paused),
                # reservesData: (id, vault, debtToken, interestReceiver, decimals, paused, minBorrow)
                lender_paused=bool(reserve_data[5]),
            )
        )
        oracle_rows += [price, max_age]
    if any(row is None for row in oracle_rows):
        logger.warning("CAP oracle read reverted for at least one reserve asset")
    return ReserveSnapshot(
        assets=assets,
        protocol_paused=bool(protocol_paused),
        reserves=reserves,
        prices=_oracle_prices(oracle_rows),
        block_timestamp=int(block_timestamp),
        total_supply=int(total_supply),
    )


def main() -> None:
    """Read cUSD reserves at one Mainnet block and run every liquidity check."""
    client = ChainManager.get_client(Chain.MAINNET)
    snapshot = load_reserves(client)
    check_asset_set(snapshot.assets)
    check_liquidity(snapshot.reserves)
    check_paused(snapshot.protocol_paused, snapshot.reserves)
    check_oracle_staleness(snapshot.prices, snapshot.reserves, snapshot.block_timestamp)
    check_large_mint(snapshot.total_supply)


if __name__ == "__main__":
    from utils.runner import run_with_alert

    logger.info("Running liquidity checks for CAP protocol")
    run_with_alert(main, PROTOCOL)
