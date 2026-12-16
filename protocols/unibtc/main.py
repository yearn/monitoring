"""Bedrock uniBTC hourly state polling (no event subscriptions).

Detects unbacked minting, reserve-gate changes, pauses, PoR shortfalls, a zero
or wrong supply feeder, underfunded redemptions, and a BTC peg break. Queued
Safe actions are covered by the Safe monitor; this script only polls current
state.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import requests
from web3 import Web3

from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_to_file
from utils.chains import Chain
from utils.defillama import fetch_prices
from utils.formatting import format_decimal_amount, format_duration, normalize_token_amount
from utils.logger import get_logger
from utils.telegram import send_error_message
from utils.web3_wrapper import ChainManager

PROTOCOL = "unibtc"
logger = get_logger(PROTOCOL)

UNIBTC = Web3.to_checksum_address("0x004E9C3EF86bc1ca1f0bB5C7662861Ee93350568")
VAULT = Web3.to_checksum_address("0x047D41F2544B7F63A8e991aF2068a363d210d6Da")
ROUTER = Web3.to_checksum_address("0xAA732c9c110A84d090a72da230eAe1E779f89246")
POR_FEED = Web3.to_checksum_address("0xc590D9fb8eE78a0909dFF341ccf717000b7b7fF2")
SUPPLY_FEEDER = Web3.to_checksum_address("0xE542919E4b281f10b437F947c8Ba224DdfaBc716")
WBTC = Web3.to_checksum_address("0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599")

UNIBTC_DECIMALS = 8
WBTC_DECIMALS = 8
POR_DECIMALS = 18

EXPECTED_ADEQUACY_RATIO = 900
EXPECTED_POR_FEEDER = POR_FEED
EXPECTED_SUPPLY_FEEDER = SUPPLY_FEEDER
EXPECTED_HEARTBEAT = 86_400

MINT_1H_CRITICAL_RAW = 5 * 10**UNIBTC_DECIMALS
MINT_24H_HIGH_RAW = 5 * 10**UNIBTC_DECIMALS
MINT_1H_MAX_BASELINE_AGE = 3 * 60 * 60
MINT_24H_MIN_BASELINE_AGE = 20 * 60 * 60
MINT_24H_MAX_BASELINE_AGE = 36 * 60 * 60
SNAPSHOT_RETENTION = MINT_24H_MAX_BASELINE_AGE

POR_CRITICAL_RATIO = Decimal("1.00")
POR_HIGH_RATIO = Decimal("1.01")
POR_STALE_SECONDS = 86_400
# A healthy feeder tracks the API total supply (ratio ~1.00 through 2026-09-12).
FEEDER_GAP_THRESHOLD = Decimal("0.02")
# A chain whose supply is within this fraction of the feeder gap is named as the likely omission.
FEEDER_CHAIN_MATCH_TOLERANCE = Decimal("0.05")
REDEMPTION_UNDERFUNDED_SECONDS = 24 * 60 * 60
# uniBTC/WBTC over 2025-09 → 2026-09 (4h samples): median 0.9945, <0.99 9% of the time
# (~130 dips/yr, routine), <0.985 ~36 dips/yr, <0.97 4 dips (Dec-16, Apr-26, May-9/10 stress).
PEG_HIGH_FLOOR = Decimal("0.985")
PEG_CRITICAL_FLOOR = Decimal("0.97")

# Undocumented backend of Bedrock's own dashboard (app.bedrock.technology). It is the
# issuer's figure, not independent, and has been observed dropping whole chains from
# ``supplies`` (BOB, ~700 uniBTC, on 2026-09-16), so every response is validated before use.
RESERVE_API_URL = "https://affiliate-api-eosin.vercel.app/api/v1/third/stats/unibtc"
# The backend recomputes every 5 minutes (at :x0:08 and :x5:08, so the hourly run at
# :05 often lands mid-recompute). A recompute takes 20-45s, requests hang meanwhile, and
# one recompute can drop a chain (BOB, Berachain on 2026-09-23) while the next is
# complete. A failed request is retried shortly; a rejected snapshot is served until
# the next recompute, so it is retried after one refresh period plus recompute time.
API_TIMEOUT_SECONDS = 30
API_FETCH_ATTEMPTS = 3
API_REQUEST_RETRY_DELAY_SECONDS = 30
API_REJECTED_RETRY_DELAY_SECONDS = 5 * 60 + 30
# Skipping PoR coverage for a run is harmless (the PoR feed updates daily), so only a
# failure streak this long is reported.
API_FAILURE_ALERT_RUNS = 3
API_MAX_AGE_SECONDS = 60 * 60
# The API's Ethereum entry must match our block-pinned totalSupply within this fraction.
API_MAINNET_SUPPLY_TOLERANCE = Decimal("0.01")
# total_supply must equal the per-chain sum up to rounding (observed difference: 4.2e-7 uniBTC).
API_TOTAL_SUM_TOLERANCE = Decimal("0.01")
MAINNET_CHAIN_ID = 1
# Chains holding >= ~100 uniBTC (99.4% of supply on 2026-09-16). A response missing any
# of these, or reporting zero for one, understates total supply and is rejected.
API_REQUIRED_CHAINS = {
    MAINNET_CHAIN_ID: "Ethereum",
    56: "BSC",
    8453: "Base",
    60808: "BOB",
    80094: "Berachain",
}
UNIBTC_PRICE_KEYS = (
    "coingecko:universal-btc",
    f"ethereum:{UNIBTC}",
)
WBTC_PRICE_KEY = f"ethereum:{WBTC}"

CACHE_KEY_SNAPSHOTS = "UNIBTC_SUPPLY_SNAPSHOTS"
CACHE_KEY_MINT_1H_ALERTED = "UNIBTC_MINT_1H_ALERTED_SUPPLY"
CACHE_KEY_MINT_24H_ALERTED = "UNIBTC_MINT_24H_ALERTED_SUPPLY"
CACHE_KEY_RESERVE_GATE = "UNIBTC_RESERVE_GATE_ALERTED"
CACHE_KEY_PAUSED = "UNIBTC_PAUSED_ALERTED"
CACHE_KEY_POR_BAND = "UNIBTC_POR_BAND"
CACHE_KEY_POR_STALE = "UNIBTC_POR_STALE_ALERTED"
CACHE_KEY_FEEDER_GAP = "UNIBTC_FEEDER_GAP_ALERTED"
CACHE_KEY_FEEDER_ZERO = "UNIBTC_FEEDER_ZERO_ALERTED"
CACHE_KEY_REDEEM_SINCE = "UNIBTC_REDEEM_UNDERFUNDED_SINCE"
CACHE_KEY_REDEEM_UNCLEARED = "UNIBTC_REDEEM_UNCLEARED"
CACHE_KEY_REDEEM_ALERTED = "UNIBTC_REDEEM_ALERTED"
CACHE_KEY_PEG_BAND = "UNIBTC_PEG_BAND"
CACHE_KEY_API_FAILURE_STREAK = "UNIBTC_API_FAILURE_STREAK"

ABI_ERC20 = load_abi("common-abi/ERC20.json")
ABI_CHAINLINK = load_abi("common-abi/ChainlinkAggregator.json")
ABI_VAULT = [
    {
        "inputs": [],
        "name": "adequacyRatio",
        "outputs": [{"type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "chainlinkReserveFeeder",
        "outputs": [{"type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "uniBTCSupplyFeeder",
        "outputs": [{"type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "feederHeartbeat",
        "outputs": [{"type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "outOfService",
        "outputs": [{"type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {"inputs": [], "name": "paused", "outputs": [{"type": "bool"}], "stateMutability": "view", "type": "function"},
]
ABI_ROUTER = [
    {"inputs": [], "name": "paused", "outputs": [{"type": "bool"}], "stateMutability": "view", "type": "function"},
    {
        "inputs": [{"name": "token", "type": "address"}],
        "name": "tokenDebts",
        "outputs": [
            {"name": "totalDebts", "type": "uint256"},
            {"name": "totalCleared", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
]
# Number of calls added to the batch in load_state; keep in step with that block.
BATCH_CALL_COUNT = 13

ABI_FEEDER = [
    {
        "inputs": [],
        "name": "totalTokenSupply",
        "outputs": [{"type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]


class ApiStatsError(Exception):
    """Raised when the Bedrock reserve API cannot be fetched or parsed."""


@dataclass(frozen=True)
class UnibtcState:
    """Pinned on-chain snapshot for one monitoring run."""

    block_number: int
    block_timestamp: int
    total_supply: int
    adequacy_ratio: int
    chainlink_reserve_feeder: str
    unibtc_supply_feeder: str
    feeder_heartbeat: int
    vault_out_of_service: bool
    vault_paused: bool
    router_paused: bool
    por_answer: int
    por_decimals: int
    por_updated_at: int
    feeder_supply: int
    wbtc_total_debts: int
    wbtc_total_cleared: int
    vault_wbtc_balance: int


@dataclass(frozen=True)
class ChainSupply:
    """One per-chain uniBTC supply entry from the Bedrock API."""

    name: str
    chain_id: int
    supply: Decimal


@dataclass(frozen=True)
class ApiStats:
    """Parsed Bedrock API supply figures."""

    total_supply: Decimal
    updated_at: int
    chain_supplies: tuple[ChainSupply, ...]


# ---------------------------------------------------------------------------
# Formatting / cache
# ---------------------------------------------------------------------------


def _etherscan(address: str) -> str:
    """Return a Markdown etherscan link for a full address."""
    return f"[{address}](https://etherscan.io/address/{address})"


def _fmt_btc(raw: int, decimals: int = UNIBTC_DECIMALS) -> str:
    """Format a satoshi-scale amount as a BTC-unit token string."""
    return format_decimal_amount(normalize_token_amount(raw, decimals))


def _cache_raw(key: str) -> str | int:
    """Read a cache value, returning 0 when unset."""
    return get_last_value_for_key_from_file(cache_filename, key)


def _cache_int(key: str) -> int:
    """Read a cache value as int, defaulting to 0."""
    try:
        return int(_cache_raw(key))
    except TypeError, ValueError:
        return 0


def _set_cache(key: str, value: int | str) -> None:
    """Write a cache value."""
    write_last_value_to_file(cache_filename, key, value)


def _fingerprint(parts: list[str]) -> str:
    """Return a stable short digest of ``parts``, or "" when there is nothing to report.

    ``hash()`` is salted per process, so alerts deduped across runs need an explicit
    stable digest.
    """
    if not parts:
        return ""
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def _alert_on_change(key: str, fingerprint: str, alert: Alert) -> None:
    """Send ``alert`` whenever ``fingerprint`` changes to a new non-empty value.

    Unlike a plain boolean latch this re-fires when the *contents* of a condition
    change (a second reserve-gate field is tampered with, a different component is
    paused) instead of silently holding the first alert's state. An unchanged
    condition repeats on the ``utils.alert_reminder`` schedule.
    """
    previous = str(_cache_raw(key))
    if previous in ("0", ""):
        previous = ""
    if fingerprint and fingerprint != previous:
        send_alert(alert)
        mark_alert_sent(key)
    elif fingerprint:
        remind_if_due(key, alert)
    if fingerprint != previous:
        _set_cache(key, fingerprint or 0)


def _alert_while_true(key: str, active: bool, alert: Alert) -> None:
    """Send ``alert`` when ``active`` turns true, then as reminders; recovery re-arms."""
    _alert_on_change(key, "1" if active else "", alert)


BAND_RANK = {"ok": 0, "high": 1, "critical": 2}


def severity_band(value: Decimal, critical_below: Decimal, high_below: Decimal) -> str:
    """Return ``"critical"``, ``"high"`` or ``"ok"`` for a value with lower-is-worse floors."""
    if value < critical_below:
        return "critical"
    if value < high_below:
        return "high"
    return "ok"


def _alert_on_band_escalation(key: str, band: str, alerts: dict[str, Alert]) -> None:
    """Send the alert for ``band`` when it is worse than the cached band.

    Moving to a better band updates the cache silently, so HIGH → CRITICAL alerts
    again but CRITICAL → HIGH does not; recovering to ``"ok"`` re-arms both. While
    the band is not ``"ok"``, its alert also repeats as a reminder.

    Args:
        key: Cache key holding the last band.
        band: Current band.
        alerts: Alert to send for ``"high"`` and ``"critical"``.
    """
    previous = str(_cache_raw(key))
    if previous not in BAND_RANK:
        previous = "ok"
    if BAND_RANK[band] > BAND_RANK[previous]:
        send_alert(alerts[band])
        mark_alert_sent(key)
    elif band != "ok":
        remind_if_due(key, alerts[band])
    if band != previous:
        _set_cache(key, band)


def _to_int(value: Any, label: str) -> int:
    """Convert an RPC response to int and fail with field context when absent."""
    if value is None:
        raise RuntimeError(f"uniBTC RPC returned no value for {label}")
    return int(value)


def _to_bool(value: Any, label: str) -> bool:
    """Convert an RPC response to bool and fail with field context when absent."""
    if value is None:
        raise RuntimeError(f"uniBTC RPC returned no value for {label}")
    return bool(value)


def _to_address(value: Any, label: str) -> str:
    """Checksum an RPC address and fail with field context when absent."""
    if value is None:
        raise RuntimeError(f"uniBTC RPC returned no value for {label}")
    return Web3.to_checksum_address(value)


def _token_debts(value: Any) -> tuple[int, int]:
    """Decode ``tokenDebts`` as ``(totalDebts, totalCleared)``."""
    if value is None:
        raise RuntimeError("uniBTC RPC returned no value for router.tokenDebts(WBTC)")
    return _to_int(value[0], "tokenDebts.totalDebts"), _to_int(value[1], "tokenDebts.totalCleared")


# ---------------------------------------------------------------------------
# Supply snapshots
# ---------------------------------------------------------------------------


def load_supply_snapshots() -> list[tuple[int, int]]:
    """Load ``(timestamp, total_supply)`` snapshots from cache."""
    raw = _cache_raw(CACHE_KEY_SNAPSHOTS)
    if raw in (0, "0", ""):
        return []
    try:
        parsed = json.loads(str(raw))
    except TypeError, json.JSONDecodeError:
        logger.warning("Ignoring invalid uniBTC supply snapshot cache: %s", raw)
        return []
    snapshots: list[tuple[int, int]] = []
    for item in parsed:
        try:
            snapshots.append((int(item["ts"]), int(item["supply"])))
        except KeyError, TypeError, ValueError:
            continue
    return snapshots


def store_supply_snapshots(snapshots: list[tuple[int, int]]) -> None:
    """Persist supply snapshots to cache."""
    payload = [{"ts": ts, "supply": supply} for ts, supply in snapshots]
    _set_cache(CACHE_KEY_SNAPSHOTS, json.dumps(payload, separators=(",", ":")))


def prune_snapshots(snapshots: list[tuple[int, int]], now: int) -> list[tuple[int, int]]:
    """Drop snapshots older than the 24h lookback window.

    Snapshots dated after ``now`` are kept rather than dropped: ``block_timestamp``
    can move backwards when the RPC pool rotates to a lagging provider, and
    discarding the newest snapshot there would throw away the only baseline the
    next run has. The delta helpers ignore future-dated entries on their own.
    """
    return [(ts, supply) for ts, supply in snapshots if now - ts <= SNAPSHOT_RETENTION]


def mint_delta_1h(current_supply: int, now: int, snapshots: list[tuple[int, int]]) -> tuple[int, int] | None:
    """Return ``(supply increase, baseline age)`` versus the latest snapshot under 3 hours old."""
    recent = [(ts, supply) for ts, supply in snapshots if 0 < now - ts <= MINT_1H_MAX_BASELINE_AGE]
    if not recent:
        return None
    ts, baseline = max(recent, key=lambda item: item[0])
    return current_supply - baseline, now - ts


def mint_delta_24h(current_supply: int, now: int, snapshots: list[tuple[int, int]]) -> tuple[int, int] | None:
    """Return ``(supply increase, baseline age)`` versus the snapshot closest to 24 hours ago."""
    window = [
        (ts, supply) for ts, supply in snapshots if MINT_24H_MIN_BASELINE_AGE <= now - ts <= MINT_24H_MAX_BASELINE_AGE
    ]
    if not window:
        return None
    ts, baseline = min(window, key=lambda item: abs((now - item[0]) - 86_400))
    return current_supply - baseline, now - ts


# ---------------------------------------------------------------------------
# On-chain + off-chain reads
# ---------------------------------------------------------------------------


def load_state(client: Any) -> UnibtcState:
    """Load uniBTC state at one Mainnet block in an RPC batch.

    Args:
        client: Mainnet Web3 client supporting batch requests.

    Returns:
        Current on-chain uniBTC state pinned to a single block.
    """
    block_number = _to_int(client.eth.block_number, "latest block number")
    block_timestamp = _to_int(client.eth.get_block(block_number)["timestamp"], "block timestamp")
    unibtc = client.eth.contract(address=UNIBTC, abi=ABI_ERC20)
    vault = client.eth.contract(address=VAULT, abi=ABI_VAULT)
    router = client.eth.contract(address=ROUTER, abi=ABI_ROUTER)
    feeder = client.eth.contract(address=SUPPLY_FEEDER, abi=ABI_FEEDER)
    wbtc = client.eth.contract(address=WBTC, abi=ABI_ERC20)
    por = client.eth.contract(address=POR_FEED, abi=ABI_CHAINLINK)
    logger.info("Loading uniBTC state at block=%s", block_number)

    with client.batch_requests() as batch:
        batch.add(unibtc.functions.totalSupply().call(block_identifier=block_number))
        batch.add(vault.functions.adequacyRatio().call(block_identifier=block_number))
        batch.add(vault.functions.chainlinkReserveFeeder().call(block_identifier=block_number))
        batch.add(vault.functions.uniBTCSupplyFeeder().call(block_identifier=block_number))
        batch.add(vault.functions.feederHeartbeat().call(block_identifier=block_number))
        batch.add(vault.functions.outOfService().call(block_identifier=block_number))
        batch.add(vault.functions.paused().call(block_identifier=block_number))
        batch.add(router.functions.paused().call(block_identifier=block_number))
        batch.add(por.functions.latestRoundData().call(block_identifier=block_number))
        batch.add(por.functions.decimals().call(block_identifier=block_number))
        batch.add(feeder.functions.totalTokenSupply().call(block_identifier=block_number))
        batch.add(router.functions.tokenDebts(WBTC).call(block_identifier=block_number))
        batch.add(wbtc.functions.balanceOf(VAULT).call(block_identifier=block_number))
        responses = client.execute_batch(batch)

    # A truncated batch would otherwise surface as a bare IndexError below, with no
    # indication of which call the RPC dropped.
    if responses is None or len(responses) < BATCH_CALL_COUNT:
        raise RuntimeError(
            f"uniBTC RPC batch returned {0 if responses is None else len(responses)} "
            f"of {BATCH_CALL_COUNT} expected responses"
        )

    por_round = responses[8]
    if por_round is None or len(por_round) < 4:
        raise RuntimeError("uniBTC RPC returned no value for PoR latestRoundData")
    total_debts, total_cleared = _token_debts(responses[11])

    return UnibtcState(
        block_number=block_number,
        block_timestamp=block_timestamp,
        total_supply=_to_int(responses[0], "uniBTC.totalSupply"),
        adequacy_ratio=_to_int(responses[1], "vault.adequacyRatio"),
        chainlink_reserve_feeder=_to_address(responses[2], "vault.chainlinkReserveFeeder"),
        unibtc_supply_feeder=_to_address(responses[3], "vault.uniBTCSupplyFeeder"),
        feeder_heartbeat=_to_int(responses[4], "vault.feederHeartbeat"),
        vault_out_of_service=_to_bool(responses[5], "vault.outOfService"),
        vault_paused=_to_bool(responses[6], "vault.paused"),
        router_paused=_to_bool(responses[7], "router.paused"),
        por_answer=_to_int(por_round[1], "PoR.answer"),
        por_decimals=_to_int(responses[9], "PoR.decimals"),
        por_updated_at=_to_int(por_round[3], "PoR.updatedAt"),
        feeder_supply=_to_int(responses[10], "feeder.totalTokenSupply"),
        wbtc_total_debts=total_debts,
        wbtc_total_cleared=total_cleared,
        vault_wbtc_balance=_to_int(responses[12], "WBTC.balanceOf(Vault)"),
    )


def _parse_chain_supplies(raw: Any) -> tuple[ChainSupply, ...] | None:
    """Parse ``data.supplies``, skipping malformed entries; None when the list is absent."""
    if not isinstance(raw, list):
        return None
    supplies: list[ChainSupply] = []
    for item in raw:
        try:
            supplies.append(ChainSupply(str(item["name"]), int(item["chain_id"]), Decimal(str(item["supply"]))))
        except KeyError, TypeError, ValueError, ArithmeticError:
            logger.warning("Ignoring malformed Bedrock API supply entry: %s", item)
    return tuple(supplies)


def _request_api_payload() -> Any:
    """GET the Bedrock reserve API and decode its JSON body.

    Raises:
        ApiStatsError: On timeout, connection error, non-2xx status, or invalid JSON.
    """
    try:
        response = requests.get(RESERVE_API_URL, timeout=API_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        raise ApiStatsError(f"request failed: {exc}") from exc


def fetch_api_stats() -> ApiStats:
    """Fetch and parse Bedrock API supply figures.

    Parsing only; use :func:`api_stats_problems` before trusting the figures.

    Raises:
        ApiStatsError: When the request fails or the response is malformed.
    """
    payload = _request_api_payload()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ApiStatsError(f"response has no data object: {payload!r}"[:300])
    try:
        total_supply = Decimal(str(data["total_supply"]))
        updated_at = int(data["time"]) // 1000
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ApiStatsError("response missing total_supply or time") from exc
    chain_supplies = _parse_chain_supplies(data.get("supplies"))
    if total_supply <= 0 or chain_supplies is None:
        raise ApiStatsError(f"response has total_supply={total_supply} and supplies={data.get('supplies')!r}"[:300])
    return ApiStats(total_supply=total_supply, updated_at=updated_at, chain_supplies=chain_supplies)


def api_stats_problems(stats: ApiStats, state: UnibtcState) -> list[str]:
    """Return reasons the API figures cannot be trusted this run; empty when usable.

    Args:
        stats: Parsed API figures.
        state: Current on-chain snapshot, used as the independent reference.

    Returns:
        Human-readable problems, one per failed safeguard.
    """
    problems: list[str] = []
    age = state.block_timestamp - stats.updated_at
    if age > API_MAX_AGE_SECONDS:
        problems.append(f"data is {format_duration(age)} old (max {format_duration(API_MAX_AGE_SECONDS)})")

    by_chain = {entry.chain_id: entry for entry in stats.chain_supplies}
    for chain_id, name in API_REQUIRED_CHAINS.items():
        entry = by_chain.get(chain_id)
        if entry is None:
            problems.append(f"{name} (chain {chain_id}) missing from supplies")
        elif entry.supply <= 0:
            problems.append(f"{name} (chain {chain_id}) supply is {entry.supply}")

    # The checks consume total_supply, but the safeguards above inspect supplies; they
    # only protect the total if the two agree.
    chain_sum = sum((entry.supply for entry in stats.chain_supplies), Decimal("0"))
    if abs(stats.total_supply - chain_sum) > API_TOTAL_SUM_TOLERANCE:
        problems.append(
            f"total_supply {format_decimal_amount(stats.total_supply)} differs from per-chain sum "
            f"{format_decimal_amount(chain_sum)} by {format_decimal_amount(abs(stats.total_supply - chain_sum))}"
        )

    mainnet = by_chain.get(MAINNET_CHAIN_ID)
    onchain = normalize_token_amount(state.total_supply, UNIBTC_DECIMALS)
    if mainnet is not None and mainnet.supply > 0 and onchain > 0:
        mismatch = abs(mainnet.supply - onchain) / onchain
        if mismatch > API_MAINNET_SUPPLY_TOLERANCE:
            problems.append(
                f"Ethereum supply {format_decimal_amount(mainnet.supply)} differs from on-chain totalSupply "
                f"{format_decimal_amount(onchain)} by {mismatch:.2%}"
            )
    return problems


def _api_attempt(state: UnibtcState) -> tuple[ApiStats | None, list[str], int]:
    """Fetch the API once.

    Returns:
        ``(stats, [], 0)`` when usable, else ``(None, problems, retry delay in seconds)``.
    """
    try:
        stats = fetch_api_stats()
    except ApiStatsError as exc:
        return None, [str(exc)], API_REQUEST_RETRY_DELAY_SECONDS
    problems = api_stats_problems(stats, state)
    if problems:
        return None, problems, API_REJECTED_RETRY_DELAY_SECONDS
    return stats, [], 0


def record_api_failure(problems: list[str]) -> None:
    """Count a run without usable API figures; report once the streak is long enough.

    Args:
        problems: Reasons from the last attempt of this run.
    """
    streak = _cache_int(CACHE_KEY_API_FAILURE_STREAK) + 1
    _set_cache(CACHE_KEY_API_FAILURE_STREAK, streak)
    logger.warning("Bedrock reserve API unusable (%d consecutive runs): %s", streak, problems)
    if streak != API_FAILURE_ALERT_RUNS:
        return
    send_error_message(
        f"Bedrock reserve API unusable for {streak} consecutive runs; PoR coverage and feeder gap checks skipped:\n"
        + "\n".join(f"- {problem}" for problem in problems),
        PROTOCOL,
    )


def load_api_stats(state: UnibtcState) -> ApiStats | None:
    """Return validated Bedrock API figures, retrying transient failures; None when unusable.

    An unusable response skips the PoR-coverage and feeder-gap checks for this run.
    Using a rejected one instead would be worse than skipping: a dropped chain
    understates total supply, which inflates PoR coverage and hides a feeder that
    omits the same chain.

    Args:
        state: Current on-chain snapshot, used to validate the figures.

    Returns:
        The validated figures, or None.
    """
    problems: list[str] = []
    for attempt in range(1, API_FETCH_ATTEMPTS + 1):
        stats, problems, retry_delay = _api_attempt(state)
        if stats is not None:
            if _cache_int(CACHE_KEY_API_FAILURE_STREAK):
                _set_cache(CACHE_KEY_API_FAILURE_STREAK, 0)
            return stats
        if attempt < API_FETCH_ATTEMPTS:
            logger.info(
                "Bedrock reserve API attempt %d/%d unusable, retrying in %ss: %s",
                attempt,
                API_FETCH_ATTEMPTS,
                retry_delay,
                problems,
            )
            time.sleep(retry_delay)
    record_api_failure(problems)
    return None


def fetch_price_in_wbtc() -> Decimal | None:
    """Return the market price of uniBTC in WBTC via DeFiLlama, or None on failure."""
    keys = [*UNIBTC_PRICE_KEYS, WBTC_PRICE_KEY]
    try:
        prices = fetch_prices(keys)
    except Exception as exc:
        logger.error("Failed to fetch uniBTC/WBTC prices: %s", exc)
        send_error_message(f"Failed to fetch uniBTC/WBTC prices: {exc}", PROTOCOL)
        return None
    wbtc_usd = prices.get(WBTC_PRICE_KEY)
    if wbtc_usd is None or wbtc_usd <= 0:
        send_error_message("WBTC/USD price unavailable from DeFiLlama", PROTOCOL)
        return None
    for key in UNIBTC_PRICE_KEYS:
        usd = prices.get(key)
        # A zero or negative quote is a bad feed, not a depeg: returning it would
        # raise a false peg alert.
        if usd is not None and usd > 0:
            return usd / wbtc_usd
    send_error_message("uniBTC USD price unavailable from DeFiLlama", PROTOCOL)
    return None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def mint_alert_due(key: str, delta: int | None, current_supply: int, threshold: int) -> bool:
    """Return whether a mint alert should fire, deduping repeats of the same mint.

    A single large mint stays inside the lookback window for many hourly runs. The
    supply level that last alerted is cached, so the alert repeats only once supply
    has grown by another full threshold; falling back under the threshold re-arms.

    A missing baseline (``delta is None``) also re-arms. The cached level is only
    meaningful relative to an unbroken series of observations: after a polling gap
    supply may have fallen back well below it, and holding the stale marker would
    silently suppress the next genuine mint.

    This only decides; it never records a send. The caller writes ``current_supply``
    under ``key`` after ``send_alert`` returns, so a failed delivery (which raises)
    leaves the marker unset and the alert is retried on the next run.

    Args:
        key: Cache key holding the ``totalSupply`` at the last delivered alert.
        delta: Window supply delta, or None when no baseline is available.
        current_supply: Current ``totalSupply``.
        threshold: Raw mint threshold for this window.

    Returns:
        True when the alert should be sent now.
    """
    last_alert_supply = _cache_int(key)
    if delta is None or delta < threshold:
        if last_alert_supply:
            _set_cache(key, 0)
        return False
    return not (last_alert_supply and current_supply < last_alert_supply + threshold)


def baseline_warming_up(
    delta_1h: tuple[int, int] | None,
    delta_24h: tuple[int, int] | None,
    now: int,
    snapshots: list[tuple[int, int]],
) -> bool:
    """Return whether missing baselines are only due to a young snapshot history.

    True on a first run (no snapshots) and when the 1h baseline exists but no
    snapshot is yet old enough for the 24h window. A gap in an established
    history is not warm-up.
    """
    if not snapshots:
        return True
    oldest_age = now - min(ts for ts, _ in snapshots)
    return delta_1h is not None and delta_24h is None and oldest_age < MINT_24H_MIN_BASELINE_AGE


def check_unexpected_minting(state: UnibtcState) -> None:
    """Alert on large uniBTC ``totalSupply`` increases over 1h and 24h windows.

    Args:
        state: Current on-chain snapshot.
    """
    now = state.block_timestamp
    snapshots = prune_snapshots(load_supply_snapshots(), now)
    delta_1h = mint_delta_1h(state.total_supply, now, snapshots)
    delta_24h = mint_delta_24h(state.total_supply, now, snapshots)
    logger.info(
        "uniBTC supply=%s delta_1h=%s delta_24h=%s",
        state.total_supply,
        delta_1h,
        delta_24h,
    )
    if delta_1h is None or delta_24h is None:
        # Expected on a first run and while history is shorter than the 24h window;
        # otherwise the window is blind (missed runs, or a gap longer than the
        # retention window) and the mint check cannot fire.
        log = logger.info if baseline_warming_up(delta_1h, delta_24h, now, snapshots) else logger.warning
        log(
            "uniBTC mint baseline missing (1h=%s 24h=%s) from %s cached snapshots",
            delta_1h is not None,
            delta_24h is not None,
            len(snapshots),
        )

    # Called unconditionally: a missing baseline must re-arm the marker, not leave
    # a stale one standing.
    due_1h = mint_alert_due(
        CACHE_KEY_MINT_1H_ALERTED,
        delta_1h[0] if delta_1h is not None else None,
        state.total_supply,
        MINT_1H_CRITICAL_RAW,
    )
    due_24h = mint_alert_due(
        CACHE_KEY_MINT_24H_ALERTED,
        delta_24h[0] if delta_24h is not None else None,
        state.total_supply,
        MINT_24H_HIGH_RAW,
    )

    if due_1h and delta_1h is not None:
        send_alert(
            Alert(
                AlertSeverity.CRITICAL,
                "*uniBTC unexpected minting (1h)*\n"
                f"Supply increased by {_fmt_btc(delta_1h[0])} uniBTC over the last "
                f"{format_duration(delta_1h[1])} (threshold {_fmt_btc(MINT_1H_CRITICAL_RAW)}).\n"
                f"Current totalSupply: {_fmt_btc(state.total_supply)}\n"
                "No mint attribution — check the token txs manually.\n"
                f"🔗 Token {_etherscan(UNIBTC)}",
                PROTOCOL,
            )
        )
        # Recorded per alert and only after delivery: send_alert raises on failure.
        _set_cache(CACHE_KEY_MINT_1H_ALERTED, state.total_supply)
    if due_24h and delta_24h is not None:
        send_alert(
            Alert(
                AlertSeverity.HIGH,
                "*uniBTC unexpected minting (24h)*\n"
                f"Supply increased by {_fmt_btc(delta_24h[0])} uniBTC over the last "
                f"{format_duration(delta_24h[1])} (threshold {_fmt_btc(MINT_24H_HIGH_RAW)}).\n"
                f"Current totalSupply: {_fmt_btc(state.total_supply)}\n"
                "No mint attribution — check the token txs manually.\n"
                f"🔗 Token {_etherscan(UNIBTC)}",
                PROTOCOL,
            )
        )
        _set_cache(CACHE_KEY_MINT_24H_ALERTED, state.total_supply)

    snapshots.append((now, state.total_supply))
    store_supply_snapshots(prune_snapshots(snapshots, now))


def reserve_gate_diffs(state: UnibtcState) -> list[str]:
    """Return human-readable diffs when the Vault reserve gate left its baseline."""
    diffs: list[str] = []
    if state.adequacy_ratio != EXPECTED_ADEQUACY_RATIO:
        diffs.append(f"adequacyRatio: {EXPECTED_ADEQUACY_RATIO} → {state.adequacy_ratio}")
    if state.chainlink_reserve_feeder.lower() != EXPECTED_POR_FEEDER.lower():
        diffs.append(
            f"chainlinkReserveFeeder: {_etherscan(EXPECTED_POR_FEEDER)} → {_etherscan(state.chainlink_reserve_feeder)}"
        )
    if state.unibtc_supply_feeder.lower() != EXPECTED_SUPPLY_FEEDER.lower():
        diffs.append(
            f"uniBTCSupplyFeeder: {_etherscan(EXPECTED_SUPPLY_FEEDER)} → {_etherscan(state.unibtc_supply_feeder)}"
        )
    if state.feeder_heartbeat != EXPECTED_HEARTBEAT:
        diffs.append(f"feederHeartbeat: {EXPECTED_HEARTBEAT} → {state.feeder_heartbeat}")
    return diffs


def check_reserve_gate(state: UnibtcState) -> None:
    """Alert while the Vault PoR gate differs from the known-good baseline.

    Keyed on the diff contents, so a second tampered field re-alerts instead of
    being swallowed by the first alert's latch.

    Args:
        state: Current on-chain snapshot.
    """
    diffs = reserve_gate_diffs(state)
    logger.info("uniBTC reserve gate diffs=%s", diffs)
    message = (
        "*uniBTC reserve gate changed*\n"
        "Operational EOA with Vault MANAGER_ROLE can change these without a Safe tx.\n"
        + "\n".join(f"- {line}" for line in diffs)
        + f"\n🔗 Vault {_etherscan(VAULT)}"
    )
    _alert_on_change(
        CACHE_KEY_RESERVE_GATE,
        _fingerprint(diffs),
        Alert(AlertSeverity.CRITICAL, message, PROTOCOL),
    )


def check_paused(state: UnibtcState) -> None:
    """Alert while the Vault or live router is stopped or paused.

    Keyed on which components are flagged, so a shift in the pause set re-alerts
    instead of leaving the first alert's text standing.

    Args:
        state: Current on-chain snapshot.
    """
    flags = []
    if state.vault_out_of_service:
        flags.append(f"Vault.outOfService() = true {_etherscan(VAULT)}")
    if state.vault_paused:
        flags.append(f"Vault.paused() = true {_etherscan(VAULT)}")
    if state.router_paused:
        flags.append(f"Router.paused() = true {_etherscan(ROUTER)}")
    logger.info("uniBTC pause flags=%s", flags)
    message = "*uniBTC Vault or router paused*\n" + "\n".join(f"- {line}" for line in flags)
    _alert_on_change(CACHE_KEY_PAUSED, _fingerprint(flags), Alert(AlertSeverity.HIGH, message, PROTOCOL))


def por_coverage_ratio(por_answer: int, por_decimals: int, api_total_supply: Decimal) -> Decimal:
    """Return Chainlink PoR BTC reserves divided by Bedrock API total supply."""
    reserves = normalize_token_amount(por_answer, por_decimals)
    return reserves / api_total_supply


def check_por_coverage(state: UnibtcState, api_total_supply: Decimal | None) -> None:
    """Alert when Chainlink PoR reserves fall below API supply.

    Args:
        state: Current on-chain snapshot.
        api_total_supply: Bedrock dashboard total supply, or None to skip.
    """
    if api_total_supply is None:
        return
    ratio = por_coverage_ratio(state.por_answer, state.por_decimals, api_total_supply)
    reserves = normalize_token_amount(state.por_answer, state.por_decimals)
    logger.info("uniBTC PoR coverage ratio=%s reserves=%s api_supply=%s", ratio, reserves, api_total_supply)

    body = (
        f"PoR / API supply = {ratio:.4%} "
        f"(CRITICAL < {POR_CRITICAL_RATIO:.0%}, HIGH < {POR_HIGH_RATIO:.0%})\n"
        f"Chainlink PoR: {format_decimal_amount(reserves)} BTC\n"
        f"API total supply: {format_decimal_amount(api_total_supply)} uniBTC\n"
        f"🔗 PoR {_etherscan(POR_FEED)}"
    )
    _alert_on_band_escalation(
        CACHE_KEY_POR_BAND,
        severity_band(ratio, POR_CRITICAL_RATIO, POR_HIGH_RATIO),
        {
            "critical": Alert(AlertSeverity.CRITICAL, f"*uniBTC reserves below supply*\n{body}", PROTOCOL),
            "high": Alert(AlertSeverity.HIGH, f"*uniBTC reserves thin versus supply*\n{body}", PROTOCOL),
        },
    )


def por_stale_threshold(state: UnibtcState) -> int:
    """Return the PoR staleness threshold actually enforced by the Vault.

    Tracks the live ``feederHeartbeat`` so the alert follows the window in which
    ``mint()`` really reverts, but never above ``POR_STALE_SECONDS``: a heartbeat
    widened by a compromised MANAGER_ROLE must not also blind this check. The
    widening itself is reported by :func:`check_reserve_gate`.

    Args:
        state: Current on-chain snapshot.

    Returns:
        Staleness threshold in seconds.
    """
    if state.feeder_heartbeat <= 0:
        return POR_STALE_SECONDS
    return min(state.feeder_heartbeat, POR_STALE_SECONDS)


def check_por_stale(state: UnibtcState) -> None:
    """Alert once while the Chainlink PoR feed is older than the Vault heartbeat.

    Args:
        state: Current on-chain snapshot.
    """
    age = state.block_timestamp - state.por_updated_at
    threshold = por_stale_threshold(state)
    stale = age > threshold
    logger.info("uniBTC PoR age=%ss threshold=%ss stale=%s", age, threshold, stale)
    message = (
        "*uniBTC PoR stale*\n"
        f"latestRoundData.updatedAt is {format_duration(age)} old "
        f"(Vault mint() reverts after {format_duration(threshold)}).\n"
        f"🔗 PoR {_etherscan(POR_FEED)}"
    )
    _alert_while_true(CACHE_KEY_POR_STALE, stale, Alert(AlertSeverity.HIGH, message, PROTOCOL))


def feeder_shortfall(feeder_supply_raw: int, api_total_supply: Decimal) -> Decimal:
    """Return API total supply minus feeder supply; positive when the feeder under-reports."""
    return api_total_supply - normalize_token_amount(feeder_supply_raw, UNIBTC_DECIMALS)


def chain_matching_gap(gap: Decimal, chain_supplies: tuple[ChainSupply, ...]) -> ChainSupply | None:
    """Return the chain whose supply best explains ``gap``, if within tolerance.

    The feeder has been observed omitting exactly one chain's supply (BOB), so naming
    the matching chain turns a bare percentage into an actionable alert.
    """
    size = abs(gap)
    if size <= 0 or not chain_supplies:
        return None
    best = min(chain_supplies, key=lambda entry: abs(entry.supply - size))
    if abs(best.supply - size) <= size * FEEDER_CHAIN_MATCH_TOLERANCE:
        return best
    return None


def check_feeder_gap(state: UnibtcState, api: ApiStats) -> None:
    """Alert once while the supply feeder differs from validated API total supply by >2%.

    Args:
        state: Current on-chain snapshot.
        api: Validated Bedrock API figures.
    """
    shortfall = feeder_shortfall(state.feeder_supply, api.total_supply)
    gap = abs(shortfall) / api.total_supply
    wrong = gap > FEEDER_GAP_THRESHOLD
    match = chain_matching_gap(shortfall, api.chain_supplies) if wrong else None
    logger.info(
        "uniBTC feeder gap=%s shortfall=%s feeder=%s api=%s match=%s",
        gap,
        shortfall,
        state.feeder_supply,
        api.total_supply,
        match,
    )
    direction = "below" if shortfall > 0 else "above"
    if match is not None:
        hint = (
            f"Gap matches {match.name} (chain {match.chain_id}) supply of "
            f"{format_decimal_amount(match.supply)} uniBTC; the feeder likely "
            f"{'omits' if shortfall > 0 else 'double-counts'} that chain.\n"
        )
    else:
        hint = "No single chain's supply matches the gap.\n"
    message = (
        "*uniBTC supply feeder wrong*\n"
        f"Feeder is {format_decimal_amount(abs(shortfall))} uniBTC ({gap:.2%}) {direction} Bedrock API "
        f"total supply (threshold {FEEDER_GAP_THRESHOLD:.0%}).\n"
        f"{hint}"
        f"Feeder totalTokenSupply: {_fmt_btc(state.feeder_supply)} uniBTC\n"
        f"API total supply: {format_decimal_amount(api.total_supply)} uniBTC\n"
        f"🔗 Feeder {_etherscan(SUPPLY_FEEDER)}"
    )
    _alert_while_true(CACHE_KEY_FEEDER_GAP, wrong, Alert(AlertSeverity.HIGH, message, PROTOCOL))


def check_feeder_zero(state: UnibtcState) -> None:
    """Alert once while the supply feeder reports a zero ``totalTokenSupply``.

    A zero supply satisfies the Vault reserve check for any mint amount, so this
    fires on the first run and needs no Bedrock API, unlike the gap check.

    Args:
        state: Current on-chain snapshot.
    """
    zero = state.feeder_supply == 0
    logger.info("uniBTC feeder zero=%s", zero)
    message = (
        "*uniBTC supply feeder reports zero*\n"
        "totalTokenSupply() is 0, so the Vault reserve check passes for any mint amount.\n"
        f"🔗 Feeder {_etherscan(SUPPLY_FEEDER)}\n"
        f"🔗 Vault {_etherscan(VAULT)}"
    )
    _alert_while_true(CACHE_KEY_FEEDER_ZERO, zero, Alert(AlertSeverity.CRITICAL, message, PROTOCOL))


def check_supply_feeder(state: UnibtcState, api: ApiStats | None) -> None:
    """Alert when the supply feeder reports zero or diverges from the API.

    A flat ``totalTokenSupply`` is not treated as stale: real supply can sit still
    for days, and the updater has no on-chain timestamp to tell those cases apart.

    Args:
        state: Current on-chain snapshot.
        api: Validated Bedrock API figures, or None to skip the gap check.
    """
    check_feeder_zero(state)
    if api is not None:
        check_feeder_gap(state, api)


def uncleared_wbtc_debt(state: UnibtcState) -> int:
    """Return live-router WBTC debt that has not been cleared."""
    return max(state.wbtc_total_debts - state.wbtc_total_cleared, 0)


def check_redemptions_underfunded(state: UnibtcState) -> None:
    """Alert when uncleared WBTC redemptions exceed Vault WBTC for >24h and grow.

    Once alerted, repeats every 24 hours until the Vault covers the debt.

    Args:
        state: Current on-chain snapshot.
    """
    uncleared = uncleared_wbtc_debt(state)
    underfunded = uncleared > state.vault_wbtc_balance
    logger.info(
        "uniBTC redemptions uncleared=%s vault_wbtc=%s underfunded=%s",
        uncleared,
        state.vault_wbtc_balance,
        underfunded,
    )
    if not underfunded:
        if _cache_int(CACHE_KEY_REDEEM_SINCE) or _cache_int(CACHE_KEY_REDEEM_ALERTED):
            _set_cache(CACHE_KEY_REDEEM_SINCE, 0)
            _set_cache(CACHE_KEY_REDEEM_UNCLEARED, 0)
            _set_cache(CACHE_KEY_REDEEM_ALERTED, 0)
        return

    since = _cache_int(CACHE_KEY_REDEEM_SINCE)
    last_uncleared = _cache_int(CACHE_KEY_REDEEM_UNCLEARED)
    if since <= 0:
        _set_cache(CACHE_KEY_REDEEM_SINCE, state.block_timestamp)
        _set_cache(CACHE_KEY_REDEEM_UNCLEARED, uncleared)
        return

    duration = state.block_timestamp - since
    growing = uncleared > last_uncleared
    should_alert = duration > REDEMPTION_UNDERFUNDED_SECONDS and growing
    already = _cache_int(CACHE_KEY_REDEEM_ALERTED) == 1
    alert = Alert(
        AlertSeverity.HIGH,
        "*uniBTC redemptions underfunded*\n"
        f"Uncleared WBTC debt {_fmt_btc(uncleared, WBTC_DECIMALS)} exceeds Vault WBTC "
        f"{_fmt_btc(state.vault_wbtc_balance, WBTC_DECIMALS)} for {format_duration(duration)}"
        f"{' and is growing' if growing else ''}.\n"
        f"Includes requests still inside the 8-day delay.\n"
        f"🔗 Router {_etherscan(ROUTER)}\n"
        f"🔗 Vault {_etherscan(VAULT)}",
        PROTOCOL,
    )
    if already:
        remind_if_due(CACHE_KEY_REDEEM_ALERTED, alert)
    elif should_alert:
        send_alert(alert)
        _set_cache(CACHE_KEY_REDEEM_ALERTED, 1)
        mark_alert_sent(CACHE_KEY_REDEEM_ALERTED)
    _set_cache(CACHE_KEY_REDEEM_UNCLEARED, uncleared)


def check_peg(price_in_wbtc: Decimal | None) -> None:
    """Alert when uniBTC trades below 0.985 WBTC (HIGH) or 0.97 WBTC (CRITICAL).

    Alerts on entering a worse band, like PoR coverage.

    Args:
        price_in_wbtc: uniBTC/WBTC ratio, or None to skip.
    """
    if price_in_wbtc is None:
        return
    band = severity_band(price_in_wbtc, PEG_CRITICAL_FLOOR, PEG_HIGH_FLOOR)
    logger.info("uniBTC/WBTC peg=%s band=%s", price_in_wbtc, band)
    body = (
        f"Price: {format_decimal_amount(price_in_wbtc)} WBTC "
        f"(CRITICAL < {PEG_CRITICAL_FLOOR}, HIGH < {PEG_HIGH_FLOOR})\n"
        f"🔗 Token {_etherscan(UNIBTC)}"
    )
    _alert_on_band_escalation(
        CACHE_KEY_PEG_BAND,
        band,
        {
            "critical": Alert(
                AlertSeverity.CRITICAL, f"*uniBTC peg below {PEG_CRITICAL_FLOOR} WBTC*\n{body}", PROTOCOL
            ),
            "high": Alert(AlertSeverity.HIGH, f"*uniBTC peg below {PEG_HIGH_FLOOR} WBTC*\n{body}", PROTOCOL),
        },
    )


def main() -> None:
    """Run all Bedrock uniBTC state-polling checks."""
    client = ChainManager.get_client(Chain.MAINNET)
    state = load_state(client)
    api = load_api_stats(state)
    price_in_wbtc = fetch_price_in_wbtc()

    check_unexpected_minting(state)
    check_reserve_gate(state)
    check_paused(state)
    check_por_coverage(state, api.total_supply if api is not None else None)
    check_por_stale(state)
    check_supply_feeder(state, api)
    check_redemptions_underfunded(state)
    check_peg(price_in_wbtc)

    logger.info(
        "uniBTC monitoring complete at block=%s supply=%s",
        state.block_number,
        _fmt_btc(state.total_supply),
    )


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
