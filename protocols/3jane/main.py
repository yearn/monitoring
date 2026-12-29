"""
3Jane USD3/sUSD3 monitoring script.

3Jane is a credit-based money market on Ethereum built as a modified Morpho Blue fork.
USD3 is the senior tranche ERC-4626 vault backed by USDC deposits.
sUSD3 is the junior (first-loss) tranche created by staking USD3.

Monitors:
- PPS (Price Per Share) for USD3 and sUSD3 — alerts on any decrease
- TVL (Total Value Locked) via totalAssets() — alerts on >15% change
- USD3 protection — alerts when senior-tranche OC / equivalent junior buffer drops below thresholds
- Insurance fund — alerts on waUSDC outflows of at least $50k
- Idle liquidity — alerts when USD3's unlent cash (Morpho market idle + local waUSDC/USDC)
  falls below 5% of USD3 TVL
- Withdrawable liquidity — alerts when USD3 availableWithdrawLimit falls below $1M.
  The vault deducts ring-fenced liquidity during normal operation and bypasses the fence
  during shutdown
- Vault shutdown status — alerts once if either vault enters emergency shutdown
- Debt cap changes — alerts when ProtocolConfig debt cap is modified
- Nominal sUSD3 backing floor — alerts on change and when floor > sUSD3 backing
- Protocol-wide pause — alerts once when ProtocolConfig IS_PAUSED flips to true
- Borrower default watch — Envio-backed delinquency/default milestones
- DefiLlama Verified — report availability and originator/cash source freshness

Threshold alerts (USD3 protection, idle and withdrawable liquidity) are deduped via cache:
the alerted value is stored and no new alert is sent until the value worsens by
at least a minimum step or crosses an escalation level. Recovering to the
threshold re-arms the alert.
"""

import json
import math
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from web3 import Web3
from web3.contract import Contract
from web3.exceptions import Web3Exception

from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.alert_reminder import mark_alert_sent, remind_if_due
from utils.cache import (
    HOURLY_CACHE_STALE_AFTER_SECONDS,
    cache_path,
    get_fresh_last_value_for_key_from_file,
    get_last_value_for_key_from_file,
    write_last_value_to_file,
    write_last_value_with_timestamp_to_file,
)
from utils.chains import Chain
from utils.defillama_verified import (
    DefiLlamaVerifiedError,
    VerifiedFeedConfig,
    VerifiedLoanReport,
    fetch_report,
    is_stale_issue,
    report_issues,
)
from utils.drawdown import peak_drawdown_dispatch_eligible
from utils.formatting import format_duration, format_usd, format_with_suffix
from utils.http_client import envio_auth_headers
from utils.logger import get_logger
from utils.telegram import TelegramError, escape_markdown
from utils.web3_wrapper import ChainManager, Web3Client

PROTOCOL = "3jane"
logger = get_logger(PROTOCOL)

CACHE_FILENAME = cache_path("cache-id.txt")

# --- ABIs ---
ABI_VAULT = load_abi("protocols/3jane/abi/ERC4626Vault.json")
ABI_PROTOCOL_CONFIG = load_abi("protocols/3jane/abi/ProtocolConfig.json")
ABI_ERC20 = load_abi("common-abi/ERC20.json")

# --- Contract Addresses ---
USD3_ADDRESS = "0x056B269Eb1f75477a8666ae8C7fE01b64dD55eCc"
SUSD3_ADDRESS = "0xf689555121e529Ff0463e191F9Bd9d1E496164a7"
PROTOCOL_CONFIG_ADDRESS = "0x6b276A2A7dd8b629adBA8A06AD6573d01C84f34E"
WAUSDC_ADDRESS = "0xD4fa2D31b7968E448877f69A96DE69f5de8cD23E"
INSURANCE_FUND_ADDRESS = "0x4507B5B23340D248457d955a211C8B0634D29935"
USDC_ADDRESS = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# --- External data sources ---
ENVIO_GRAPHQL_URL = os.getenv("ENVIO_GRAPHQL_URL")
ENVIO_PAGE_SIZE = int(os.getenv("THREE_JANE_ENVIO_PAGE_SIZE", "1000"))

# DefiLlama supplies dates without publication times for loan documents.
# These are operational limits with grace, since the API omits source cadences.
VERIFIED_FEED = VerifiedFeedConfig(
    slug=PROTOCOL,
    endpoint_url=os.getenv("THREE_JANE_DEFILLAMA_VERIFIED_URL"),
    report_max_age=timedelta(hours=3),
    loan_max_ages={
        ("Warehouse Loans", "LendSwift"): timedelta(days=10),
        ("Warehouse Loans", "GigFi"): timedelta(days=10),
        ("Warehouse Loans", "WTDS"): timedelta(days=10),
        ("Forward Flows", "Slope"): timedelta(days=10),
        ("Forward Flows", "Settle"): timedelta(days=38),
    },
    balance_max_ages={("Bank Cash", "Erebor Bank"): timedelta(hours=3)},
)
VERIFIED_AVAILABILITY_ALERTS = {2: AlertSeverity.LOW, 6: AlertSeverity.MEDIUM}
# Distinct reportDates kept per originator, so the real document cadence can be
# measured before the loan_max_ages estimates above are tightened.
VERIFIED_DATE_HISTORY_LENGTH = 12

# USDC has 6 decimals, USD3 and sUSD3 inherit this
DECIMALS = 6
ONE_SHARE = 10**DECIMALS
RATE_SCALE = 10**18
SECONDS_PER_DAY = 86_400

# --- Cache Keys ---
CACHE_KEY_USD3_PPS = "3JANE_USD3_PPS"
CACHE_KEY_SUSD3_PPS = "3JANE_SUSD3_PPS"
CACHE_KEY_USD3_TVL = "3JANE_USD3_TVL"
CACHE_KEY_SUSD3_TVL = "3JANE_SUSD3_TVL"
CACHE_KEY_SHUTDOWN_USD3 = "3JANE_SHUTDOWN_USD3"
CACHE_KEY_SHUTDOWN_SUSD3 = "3JANE_SHUTDOWN_SUSD3"
# A PPS drawdown smaller than this (basis points) still alerts but does not trigger
# the emergency withdrawal dispatch: float PPS and share-rounding noise can
# produce tiny decreases that are not losses. The drawdown is measured from the
# peak PPS since the last dispatch-eligible alert, so a loss spread over many
# small steps still dispatches once it adds up.
PPS_DISPATCH_MIN_DECREASE_BPS = 1
CACHE_KEY_USD3_PPS_PEAK = "3JANE_USD3_PPS_PEAK"
CACHE_KEY_SUSD3_PPS_PEAK = "3JANE_SUSD3_PPS_PEAK"

CACHE_KEY_DEBT_CAP = "3JANE_DEBT_CAP"
CACHE_KEY_NOMINAL_FLOOR = "3JANE_NOMINAL_FLOOR"
CACHE_KEY_FLOOR_BREACH = "3JANE_FLOOR_BREACH"
CACHE_KEY_IS_PAUSED = "3JANE_IS_PAUSED"
CACHE_KEY_INSURANCE_FUND_SHARES = "3JANE_INSURANCE_FUND_SHARES"
CACHE_KEY_BORROWER_DEFAULT_WATCH_PREFIX = "3JANE_BORROWER_DEFAULT_WATCH"
# Holds the alerted junior buffer. Renamed from 3JANE_USD3_OC_ALERTED, which held an OC ratio.
CACHE_KEY_USD3_BUFFER_ALERTED = "3JANE_USD3_BUFFER_ALERTED"
CACHE_KEY_WITHDRAW_LIMIT_ALERTED = "3JANE_WITHDRAW_LIMIT_ALERTED"
CACHE_KEY_IDLE_LIQUIDITY_ALERTED = "3JANE_IDLE_LIQUIDITY_ALERTED"
CACHE_KEY_VERIFIED_FAILURE_STREAK = "3JANE_DEFILLAMA_VERIFIED_FAILURE_STREAK"
# Highest VERIFIED_AVAILABILITY_ALERTS level delivered during the current outage.
CACHE_KEY_VERIFIED_ALERTED_STREAK = "3JANE_DEFILLAMA_VERIFIED_ALERTED_STREAK"
# Provider-state and missing-source issues (MEDIUM), deduplicated apart from
# stale-data issues (LOW) so a change in one group does not re-send the other.
CACHE_KEY_VERIFIED_ISSUES = "3JANE_DEFILLAMA_VERIFIED_ISSUES"
CACHE_KEY_VERIFIED_STALE_ISSUES = "3JANE_DEFILLAMA_VERIFIED_STALE_ISSUES"
CACHE_KEY_VERIFIED_REPORT_DATES = "3JANE_DEFILLAMA_VERIFIED_REPORT_DATES"

# --- ProtocolConfig keys (keccak256 of the string label) ---
CFG_KEY_SUSD3_NOMINAL_BACKING_FLOOR = Web3.keccak(text="SUSD3_NOMINAL_BACKING_FLOOR")
CFG_KEY_IS_PAUSED = Web3.keccak(text="IS_PAUSED")
CFG_KEY_GRACE_PERIOD = Web3.keccak(text="GRACE_PERIOD")
CFG_KEY_DELINQUENCY_PERIOD = Web3.keccak(text="DELINQUENCY_PERIOD")

# --- Thresholds ---
TVL_CHANGE_THRESHOLD = 0.15  # 15% TVL change alert
# USD3 protection bands on the junior buffer (sUSD3 backing / deployed credit).
# Equivalent OC = 1 / (1 - buffer): 6% ≈ 106.38%, 5% ≈ 105.26%, 2.5% ≈ 102.56%.
USD3_BUFFER_MEDIUM_THRESHOLD = 0.06
USD3_BUFFER_HIGH_THRESHOLD = 0.05
USD3_BUFFER_CRITICAL_THRESHOLD = 0.025
INSURANCE_FUND_OUTFLOW_THRESHOLD = 50_000  # USDC
WITHDRAW_LIMIT_THRESHOLD = 1_000_000  # USDC, alert when USD3 availableWithdrawLimit falls below
# Alert when USD3's unlent cash falls below this share of USD3 totalAssets.
IDLE_LIQUIDITY_RATIO_THRESHOLD = 0.05
# Minimum worsening before a still-breached threshold alert re-fires. Without a
# step, interest accrual and dust movements re-alert on every sub-basis-point dip.
USD3_BUFFER_REALERT_STEP = 0.005  # 0.5 percentage points of junior buffer
WITHDRAW_LIMIT_REALERT_STEP = 250_000  # USDC
IDLE_LIQUIDITY_REALERT_STEP = 0.01  # 1 percentage point of USD3 TVL
# Below this the vault is effectively drained. Reaching it always alerts, so a
# limit alerted under $1M cannot drain to $0 silently just because the
# remaining drop is smaller than the step.
WITHDRAW_LIMIT_DRAINED_THRESHOLD = 10_000  # USDC

THREE_JANE_BORROWER_DEFAULT_WATCH_QUERY = """
query GetThreeJaneBorrowerDefaultWatch($limit: Int!, $offset: Int!) {
  ThreeJaneBorrowerMarket(
    where: { settled: { _neq: true } }
    order_by: { lastSeenBlock: asc }
    limit: $limit
    offset: $offset
  ) {
    id
    marketId
    borrower
    credit
    amountDue
    cycleId
    cycleEnd
    endingBalance
    defaultStarted
    settled
    lastSeenBlock
  }
}
"""


@dataclass(frozen=True)
class Usd3Liquidity:
    """USD3 cash position, all values in USDC.

    Attributes:
        tvl: USD3 totalAssets.
        idle: Unlent cash: Morpho market idle liquidity plus waUSDC and USDC held by USD3.
        ring_fenced: ringFencedLiquidity reserved from LCC conduit deposits.
        withdrawable: availableWithdrawLimit, what USD3 holders can withdraw now.
    """

    tvl: float
    idle: float
    ring_fenced: float
    withdrawable: float

    @property
    def idle_ratio(self) -> float:
        """Idle cash as a share of USD3 TVL (0 when TVL is 0)."""
        return self.idle / self.tvl if self.tvl > 0 else 0.0


@dataclass(frozen=True)
class BorrowerRepaymentSnapshot:
    market_id: str
    borrower: str
    cycle_id: int
    cycle_end: int
    amount_due_raw: int
    ending_balance_raw: int
    credit_raw: int
    default_started: bool
    repayment_status: str
    default_at: int
    seconds_to_default: int
    seconds_since_default: int
    default_bucket: str | None


def get_cache_value(key: str) -> float:
    """Read a cached float value, returns 0.0 if not found."""
    val = get_last_value_for_key_from_file(CACHE_FILENAME, key)
    try:
        return float(val)
    except ValueError, TypeError:
        return 0.0


def get_cache_int(key: str) -> int:
    """Read an integer cache value without passing it through float."""
    val = get_last_value_for_key_from_file(CACHE_FILENAME, key)
    try:
        return int(val)
    except ValueError, TypeError:
        # Accept values written by the previous implementation as "123.0".
        try:
            return int(float(val))
        except ValueError, TypeError:
            return 0


def set_cache_value(key: str, value: int | float | str) -> None:
    """Write a value to cache (numeric, or a label such as an alert band)."""
    write_last_value_to_file(CACHE_FILENAME, key, value)


def get_fresh_cache_value(key: str) -> float:
    """Read an hourly cache value, returning zero when its observation is stale."""
    val = get_fresh_last_value_for_key_from_file(CACHE_FILENAME, key, HOURLY_CACHE_STALE_AFTER_SECONDS)
    try:
        return float(val)
    except ValueError, TypeError:
        return 0.0


def set_fresh_cache_value(key: str, value: int | float) -> None:
    """Write an hourly cache value and its observation timestamp."""
    write_last_value_with_timestamp_to_file(CACHE_FILENAME, key, value)


def _get_alerted_value(cache_key: str) -> float:
    """Read the last alerted value for a threshold alert (-1 = none outstanding)."""
    raw_cached = get_fresh_last_value_for_key_from_file(CACHE_FILENAME, cache_key, HOURLY_CACHE_STALE_AFTER_SECONDS)
    try:
        return float(raw_cached) if isinstance(raw_cached, str) else -1.0
    except ValueError:
        return -1.0


def _meets_alert_step(change: float, min_step: float) -> bool:
    """Include exact step boundaries despite rounding in the calculated change."""
    return change >= min_step or math.isclose(change, min_step, rel_tol=1e-12)


def should_alert_value_drop(
    cache_key: str,
    value: float,
    threshold: float,
    min_step: float = 0.0,
    escalate_below: float | tuple[float, ...] | None = None,
) -> bool:
    """Decide whether a lower-is-worse threshold alert should be sent.

    Repeat runs stay silent until the metric drops at least ``min_step`` below
    the last alerted value, so slow drift and dust movements cannot re-alert
    every run. Crossing an ``escalate_below`` level always alerts, so a severity
    escalation is never swallowed by the step. Once alerted below a level, that
    escalation re-arms only after the metric recovers to at least
    ``level + min_step`` (hysteresis, so a value flapping around the boundary
    cannot re-fire every run); re-arming resets the baseline to the highest
    re-armed level rather than the current value, so a later dip that stays
    above that level cannot re-alert at a lower severity while the metric is
    still better than when it was last alerted. Recovering to or
    above the threshold clears the cache so the next breach alerts again. The
    caller must record the value with mark_alerted_value() only after
    send_alert() returns, so a failed Telegram send retries on the next run.

    Args:
        cache_key: Cache key holding the last alerted value (-1 = none outstanding).
        value: Current metric value; lower is worse.
        threshold: Alert when the value drops below this.
        min_step: Minimum further drop below the last alerted value that re-alerts;
            also the recovery margin above ``escalate_below`` needed to re-arm it.
        escalate_below: Optional stricter level, or levels, whose crossing always
            alerts, even when the drop is smaller than ``min_step``.

    Returns:
        True when a new alert should be sent.
    """
    if value >= threshold:
        clear_alerted_value(cache_key)
        return False

    cached = _get_alerted_value(cache_key)
    # A cached alert from an older threshold only counts if it would still be a breach.
    if cached < 0 or cached >= threshold:
        return True
    if escalate_below is None:
        levels: tuple[float, ...] = ()
    elif isinstance(escalate_below, tuple):
        levels = escalate_below
    else:
        levels = (escalate_below,)
    escalated = any(value < level <= cached for level in levels)
    worsened = _meets_alert_step(cached - value, min_step) if min_step > 0 else value < cached
    should_alert = escalated or worsened
    if not should_alert:
        # Recovered clear of an escalation band (by at least one step): re-arm it
        # by resetting the baseline to the highest such level. Smaller rebounds
        # keep the old baseline.
        rearmed = [level for level in levels if cached < level and _meets_alert_step(value - level, min_step)]
        if rearmed:
            cached = max(rearmed)
        set_fresh_cache_value(cache_key, cached)
    return should_alert


def mark_alerted_value(cache_key: str, value: float) -> None:
    """Record the value a threshold alert fired for; call after send_alert() returns."""
    set_fresh_cache_value(cache_key, value)
    mark_alert_sent(cache_key)


def clear_alerted_value(cache_key: str) -> None:
    """Clear an outstanding threshold alert so the next breach alerts again."""
    set_fresh_cache_value(cache_key, -1)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in {"1", "true", "yes"}
    return bool(value)


def _normalize_market_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    market_id = value.lower()
    if market_id.startswith("0x") and len(market_id) == 66:
        return market_id
    return None


def _normalize_borrower(value: Any) -> str | None:
    if not isinstance(value, str) or not Web3.is_address(value):
        return None
    return Web3.to_checksum_address(value)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        return default


def _is_actionable_repayment_status(status: str) -> bool:
    return status in {"Delinquent", "Default"}


def current_unix_timestamp() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp())


def select_default_watch_bucket(repayment_status: str, seconds_to_default: int) -> str | None:
    if repayment_status == "Default":
        return "default"
    if repayment_status != "Delinquent":
        return None
    if seconds_to_default <= SECONDS_PER_DAY:
        return "1d"
    if seconds_to_default <= 3 * SECONDS_PER_DAY:
        return "3d"
    if seconds_to_default <= 7 * SECONDS_PER_DAY:
        return "7d"
    if seconds_to_default <= 14 * SECONDS_PER_DAY:
        return "14d"
    return "delinquent"


def compute_default_watch_status(
    amount_due_raw: int,
    cycle_end: int,
    grace_period: int,
    delinquency_period: int,
    default_started: bool,
    now_timestamp: int,
) -> tuple[str, int, int, str | None] | None:
    if amount_due_raw <= 0 or cycle_end <= 0:
        return None

    grace_end = cycle_end + grace_period
    default_at = grace_end + delinquency_period
    seconds_to_default = default_at - now_timestamp

    if default_started or now_timestamp >= default_at:
        repayment_status = "Default"
        seconds_since_default = max(0, now_timestamp - default_at)
    elif now_timestamp > grace_end:
        repayment_status = "Delinquent"
        seconds_since_default = 0
    else:
        return None

    return (
        repayment_status,
        seconds_to_default,
        seconds_since_default,
        select_default_watch_bucket(repayment_status, seconds_to_default),
    )


def http_json(url: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """POST JSON and return parsed JSON, or None on transient/indexer errors."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json", **envio_auth_headers()},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        logger.warning("3Jane Envio request failed; skipping borrower default watch this run: %s", exc)
        return None


def gql_request(query: str, variables: dict[str, Any]) -> dict[str, Any] | None:
    if not ENVIO_GRAPHQL_URL:
        logger.warning("ENVIO_GRAPHQL_URL is not set; skipping borrower default watch")
        return None
    return http_json(ENVIO_GRAPHQL_URL, {"query": query, "variables": variables})


def _extract_envio_borrower_default_watch_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    rows = (
        data.get("ThreeJaneBorrowerMarket")
        or data.get("threeJaneBorrowerMarkets")
        or data.get("threeJaneBorrowerMarket")
    )
    return rows if isinstance(rows, list) else []


def parse_envio_borrower_default_watch_rows(
    rows: list[dict[str, Any]],
    grace_period_seconds: int,
    delinquency_period_seconds: int,
    now_timestamp: int | None = None,
) -> list[BorrowerRepaymentSnapshot]:
    """Parse Envio rows and compute risk using live on-chain timing."""
    if now_timestamp is None:
        now_timestamp = current_unix_timestamp()

    parsed: list[BorrowerRepaymentSnapshot] = []
    seen: set[tuple[str, str]] = set()

    for row in rows:
        if not isinstance(row, dict) or _as_bool(row.get("settled")):
            continue
        market_id = _normalize_market_id(row.get("marketId"))
        borrower = _normalize_borrower(row.get("borrower") or row.get("onBehalf"))
        amount_due_raw = _as_int(row.get("amountDue"))
        cycle_end = _as_int(row.get("cycleEnd"))
        default_started = _as_bool(row.get("defaultStarted"))
        default_watch_status = compute_default_watch_status(
            amount_due_raw,
            cycle_end,
            grace_period_seconds,
            delinquency_period_seconds,
            default_started,
            now_timestamp,
        )
        if market_id is None or borrower is None or default_watch_status is None:
            continue

        repayment_status, seconds_to_default, seconds_since_default, bucket = default_watch_status
        if bucket is None or not _is_actionable_repayment_status(repayment_status):
            continue
        key = (market_id, borrower.lower())
        if key in seen:
            continue
        seen.add(key)
        parsed.append(
            BorrowerRepaymentSnapshot(
                market_id=market_id,
                borrower=borrower,
                cycle_id=_as_int(row.get("cycleId")),
                cycle_end=cycle_end,
                amount_due_raw=amount_due_raw,
                ending_balance_raw=_as_int(row.get("endingBalance")),
                credit_raw=_as_int(row.get("credit")),
                default_started=default_started,
                repayment_status=repayment_status,
                default_at=cycle_end + grace_period_seconds + delinquency_period_seconds,
                seconds_to_default=seconds_to_default,
                seconds_since_default=seconds_since_default,
                default_bucket=bucket,
            )
        )

    return parsed


def load_borrower_default_watch_snapshots_from_envio(
    grace_period_seconds: int,
    delinquency_period_seconds: int,
) -> list[BorrowerRepaymentSnapshot]:
    """Load Envio 3Jane borrower rows and compute current default watch candidates."""
    snapshots: list[BorrowerRepaymentSnapshot] = []
    seen: set[tuple[str, str]] = set()
    offset = 0
    now_timestamp = current_unix_timestamp()

    while True:
        payload = gql_request(THREE_JANE_BORROWER_DEFAULT_WATCH_QUERY, {"limit": ENVIO_PAGE_SIZE, "offset": offset})
        if payload is None:
            return snapshots
        if payload.get("errors"):
            logger.warning("3Jane Envio GraphQL errors; skipping borrower default watch: %s", payload["errors"])
            return snapshots

        rows = _extract_envio_borrower_default_watch_rows(payload)
        page = parse_envio_borrower_default_watch_rows(
            rows,
            grace_period_seconds,
            delinquency_period_seconds,
            now_timestamp,
        )
        for snapshot in page:
            key = (snapshot.market_id, snapshot.borrower.lower())
            if key not in seen:
                seen.add(key)
                snapshots.append(snapshot)

        if len(rows) < ENVIO_PAGE_SIZE:
            return snapshots
        offset += ENVIO_PAGE_SIZE


def format_utc_timestamp(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _borrower_default_cache_key(snapshot: BorrowerRepaymentSnapshot, bucket: str) -> str:
    """Build the dedupe key for one borrower/cycle/milestone.

    Deliberately excludes default_at: it is derived from the live GRACE_PERIOD
    and DELINQUENCY_PERIOD config, so including it would invalidate every stored
    marker whenever governance changes either period and re-send milestones that
    were already delivered. The cycle id already scopes the key to one obligation.
    """
    return (
        f"{CACHE_KEY_BORROWER_DEFAULT_WATCH_PREFIX}:"
        f"{snapshot.market_id}:{snapshot.borrower.lower()}:"
        f"{snapshot.cycle_id}:{bucket}"
    )


def _default_watch_bucket_was_sent(snapshot: BorrowerRepaymentSnapshot, bucket: str) -> bool:
    return str(get_last_value_for_key_from_file(CACHE_FILENAME, _borrower_default_cache_key(snapshot, bucket))) == "1"


def _mark_default_watch_bucket_sent(snapshot: BorrowerRepaymentSnapshot, bucket: str) -> None:
    write_last_value_to_file(CACHE_FILENAME, _borrower_default_cache_key(snapshot, bucket), 1)


def check_borrower_default_watch_snapshot(snapshot: BorrowerRepaymentSnapshot) -> None:
    """Send a MEDIUM-only borrower default countdown alert when a new bucket is reached."""
    bucket = snapshot.default_bucket
    if bucket is None or _default_watch_bucket_was_sent(snapshot, bucket):
        return

    amount_due = snapshot.amount_due_raw / ONE_SHARE
    ending_balance = snapshot.ending_balance_raw / ONE_SHARE
    credit = snapshot.credit_raw / ONE_SHARE
    time_left = format_duration(snapshot.seconds_to_default)
    time_since_default = format_duration(snapshot.seconds_since_default)
    default_at = format_utc_timestamp(snapshot.default_at)
    cycle_end = format_utc_timestamp(snapshot.cycle_end)
    default_timing_line = (
        f"⏳ Defaulted at: {default_at} ({time_since_default} ago)"
        if snapshot.repayment_status == "Default"
        else f"⏳ Default at: {default_at} ({time_left})"
    )

    message = (
        f"⚠️ *3Jane Borrower Default Watch*\n"
        f"📊 Status: {snapshot.repayment_status} ({bucket})\n"
        f"👤 Borrower: `{snapshot.borrower}`\n"
        f"🏦 Market: `{snapshot.market_id}`\n"
        f"💰 Amount due: {format_usd(amount_due)} | Ending balance: {format_usd(ending_balance)}\n"
        f"📏 Credit line: {format_usd(credit)}\n"
        f"🗓️ Cycle end: {cycle_end}\n"
        f"{default_timing_line}\n"
        f"🔗 [Borrower](https://etherscan.io/address/{snapshot.borrower})"
    )
    send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))
    _mark_default_watch_bucket_sent(snapshot, bucket)


def check_borrower_default_watch(grace_period_seconds: int, delinquency_period_seconds: int) -> None:
    """Alert on 3Jane borrower default buckets computed from Envio rows."""
    snapshots = load_borrower_default_watch_snapshots_from_envio(
        grace_period_seconds,
        delinquency_period_seconds,
    )
    if not snapshots:
        return

    logger.info("3Jane borrower default watch — Envio alert candidates: %d", len(snapshots))
    for snapshot in snapshots:
        check_borrower_default_watch_snapshot(snapshot)


def _pps_dispatch_eligible(peak_key: str, previous_pps: float, current_pps: float) -> bool:
    """Return whether a PPS decrease warrants dispatch, and advance the stored peak.

    Args:
        peak_key: Cache key holding the peak PPS since the last dispatch-eligible alert.
        previous_pps: PPS from the previous run (0 when unknown).
        current_pps: PPS from this run.

    Returns:
        True when the drawdown from the peak reaches ``PPS_DISPATCH_MIN_DECREASE_BPS``.
    """
    return peak_drawdown_dispatch_eligible(
        previous_pps,
        current_pps,
        PPS_DISPATCH_MIN_DECREASE_BPS,
        read_peak=lambda: get_cache_value(peak_key),
        write_peak=lambda peak: set_cache_value(peak_key, peak),
    )


def check_pps(usd3_pps_float: float, susd3_pps_float: float) -> None:
    """Check Price Per Share for USD3 and sUSD3, alert on any decrease.

    A PPS decrease indicates loan markdowns, defaults, or losses being socialized
    through the vault. This is the most critical signal for 3Jane since loans are unsecured.

    Args:
        usd3_pps_float: Current USD3 price per share as a float.
        susd3_pps_float: Current sUSD3 price per share as a float.
    """
    # --- USD3 PPS ---
    previous_usd3_pps = get_cache_value(CACHE_KEY_USD3_PPS)
    logger.info("USD3 PPS: %.8f (previous: %.8f)", usd3_pps_float, previous_usd3_pps)
    usd3_dispatch = _pps_dispatch_eligible(CACHE_KEY_USD3_PPS_PEAK, previous_usd3_pps, usd3_pps_float)

    if previous_usd3_pps > 0 and usd3_pps_float < previous_usd3_pps:
        decrease_pct = (previous_usd3_pps - usd3_pps_float) / previous_usd3_pps * 100
        message = (
            f"🚨 *3Jane USD3 PPS Decrease*\n"
            f"📉 PPS dropped from {previous_usd3_pps:.8f} to {usd3_pps_float:.8f}\n"
            f"📊 Decrease: {decrease_pct:.4f}%\n"
            f"⚠️ Possible loan markdown or default\n"
            f"🔗 [USD3](https://etherscan.io/address/{USD3_ADDRESS})"
        )
        send_alert(Alert(AlertSeverity.CRITICAL, message, PROTOCOL, dispatch=usd3_dispatch))

    if usd3_pps_float != previous_usd3_pps:
        set_cache_value(CACHE_KEY_USD3_PPS, usd3_pps_float)

    # --- sUSD3 PPS ---
    previous_susd3_pps = get_cache_value(CACHE_KEY_SUSD3_PPS)
    logger.info("sUSD3 PPS: %.8f (previous: %.8f)", susd3_pps_float, previous_susd3_pps)
    susd3_dispatch = _pps_dispatch_eligible(CACHE_KEY_SUSD3_PPS_PEAK, previous_susd3_pps, susd3_pps_float)

    if previous_susd3_pps > 0 and susd3_pps_float < previous_susd3_pps:
        decrease_pct = (previous_susd3_pps - susd3_pps_float) / previous_susd3_pps * 100
        message = (
            f"🚨 *3Jane sUSD3 PPS Decrease*\n"
            f"📉 PPS dropped from {previous_susd3_pps:.8f} to {susd3_pps_float:.8f}\n"
            f"📊 Decrease: {decrease_pct:.4f}%\n"
            f"⚠️ Junior tranche absorbing losses — first-loss buffer impacted\n"
            f"🔗 [sUSD3](https://etherscan.io/address/{SUSD3_ADDRESS})"
        )
        send_alert(Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=susd3_dispatch))

    if susd3_pps_float != previous_susd3_pps:
        set_cache_value(CACHE_KEY_SUSD3_PPS, susd3_pps_float)


def check_tvl(usd3_tvl: float, susd3_tvl: float) -> None:
    """Check Total Value Locked for USD3 and sUSD3, alert on large changes.

    Significant TVL changes can indicate large deposits/withdrawals or
    protocol-level events that affect backing.

    Args:
        usd3_tvl: Current USD3 totalAssets in USDC terms.
        susd3_tvl: Current sUSD3 totalAssets in USD3 terms.
    """
    # --- USD3 TVL ---
    previous_usd3_tvl = get_fresh_cache_value(CACHE_KEY_USD3_TVL)
    logger.info("USD3 TVL: %s (previous: %s)", format_usd(usd3_tvl), format_usd(previous_usd3_tvl))

    if previous_usd3_tvl > 0:
        change_pct = abs(usd3_tvl - previous_usd3_tvl) / previous_usd3_tvl
        if change_pct >= TVL_CHANGE_THRESHOLD:
            direction = "increased" if usd3_tvl > previous_usd3_tvl else "decreased"
            message = (
                f"🚨 *3Jane USD3 TVL Change*\n"
                f"💰 TVL {direction} by {change_pct:.2%}\n"
                f"📊 {format_usd(previous_usd3_tvl)} → {format_usd(usd3_tvl)}\n"
                f"🔗 [USD3](https://etherscan.io/address/{USD3_ADDRESS})"
            )
            send_alert(Alert(AlertSeverity.LOW, message, PROTOCOL))

    set_fresh_cache_value(CACHE_KEY_USD3_TVL, usd3_tvl)

    # --- sUSD3 TVL ---
    previous_susd3_tvl = get_fresh_cache_value(CACHE_KEY_SUSD3_TVL)
    logger.info(
        "sUSD3 TVL: %s USD3 (previous: %s USD3)",
        format_with_suffix(susd3_tvl),
        format_with_suffix(previous_susd3_tvl),
    )

    if previous_susd3_tvl > 0:
        change_pct = abs(susd3_tvl - previous_susd3_tvl) / previous_susd3_tvl
        if change_pct >= TVL_CHANGE_THRESHOLD:
            direction = "increased" if susd3_tvl > previous_susd3_tvl else "decreased"
            message = (
                f"🚨 *3Jane sUSD3 TVL Change*\n"
                f"💰 TVL {direction} by {change_pct:.2%}\n"
                f"📊 {format_with_suffix(previous_susd3_tvl)} → {format_with_suffix(susd3_tvl)} USD3\n"
                f"⚠️ Junior tranche buffer size changed significantly\n"
                f"🔗 [sUSD3](https://etherscan.io/address/{SUSD3_ADDRESS})"
            )
            send_alert(Alert(AlertSeverity.LOW, message, PROTOCOL))

    set_fresh_cache_value(CACHE_KEY_SUSD3_TVL, susd3_tvl)


def check_usd3_oc(susd3_backing: float, deployed_credit: float) -> None:
    """Check USD3 protection using the junior buffer and its equivalent OC.

    The junior buffer is sUSD3 backing as a share of deployed credit, the first
    loss sUSD3 absorbs before USD3. The equivalent OC is deployed credit divided
    by senior at-risk credit: deployed / (deployed - sUSD3) = 1 / (1 - buffer).
    Bands: MEDIUM below 6%, HIGH below 5%, CRITICAL below 2.5% buffer. Deduped
    via cache: re-alerts only when the buffer drops at least
    USD3_BUFFER_REALERT_STEP further, or on the first crossing into HIGH or
    CRITICAL. While breached, HIGH also repeats every 24 hours and CRITICAL every 6.

    Args:
        susd3_backing: USD3 held by sUSD3, valued in USDC.
        deployed_credit: Borrowed waUSDC in the credit market, converted to USDC.
    """
    if deployed_credit <= 0:
        # No deployed credit means nothing at risk: clear any outstanding alert.
        clear_alerted_value(CACHE_KEY_USD3_BUFFER_ALERTED)
        return

    senior_at_risk = deployed_credit - susd3_backing
    if senior_at_risk <= 0:
        logger.info(
            "USD3 OC: fully covered by sUSD3 backing (sUSD3: %s / deployed credit: %s)",
            format_usd(susd3_backing),
            format_usd(deployed_credit),
        )
        # Fully covered counts as recovered: clear any outstanding alert.
        clear_alerted_value(CACHE_KEY_USD3_BUFFER_ALERTED)
        return

    buffer_ratio = susd3_backing / deployed_credit
    oc_ratio = deployed_credit / senior_at_risk
    oc_excess = oc_ratio - 1
    logger.info(
        "USD3 protection: %.2f%% junior buffer / %.2f%% OC (deployed: %s / senior at-risk: %s)",
        buffer_ratio * 100,
        oc_ratio * 100,
        format_usd(deployed_credit),
        format_usd(senior_at_risk),
    )

    newly_breached = should_alert_value_drop(
        CACHE_KEY_USD3_BUFFER_ALERTED,
        buffer_ratio,
        USD3_BUFFER_MEDIUM_THRESHOLD,
        min_step=USD3_BUFFER_REALERT_STEP,
        escalate_below=(USD3_BUFFER_HIGH_THRESHOLD, USD3_BUFFER_CRITICAL_THRESHOLD),
    )
    if buffer_ratio >= USD3_BUFFER_MEDIUM_THRESHOLD:
        return

    if buffer_ratio < USD3_BUFFER_CRITICAL_THRESHOLD:
        severity = AlertSeverity.CRITICAL
        title = "3Jane USD3 Protection Critical"
        threshold = USD3_BUFFER_CRITICAL_THRESHOLD
    elif buffer_ratio < USD3_BUFFER_HIGH_THRESHOLD:
        severity = AlertSeverity.HIGH
        title = "3Jane USD3 Protection Low"
        threshold = USD3_BUFFER_HIGH_THRESHOLD
    else:
        severity = AlertSeverity.MEDIUM
        title = "3Jane USD3 Protection Warning"
        threshold = USD3_BUFFER_MEDIUM_THRESHOLD

    threshold_oc = 1 / (1 - threshold)

    message = (
        f"*{title}*\n"
        f"🛡️ Junior buffer: {buffer_ratio:.2%} of deployed credit\n"
        f"📊 USD3 OC: {oc_ratio:.2%} ({oc_ratio:.4f}x; {oc_excess:.2%} excess)\n"
        f"💰 Deployed: {format_usd(deployed_credit)} | Senior at-risk: {format_usd(senior_at_risk)}\n"
        f"🛡️ sUSD3 subordination: {format_usd(susd3_backing)}\n"
        f"⚠️ Threshold: {threshold:.2%} junior buffer / {threshold_oc:.2%} OC\n"
        f"🔗 [USD3](https://etherscan.io/address/{USD3_ADDRESS})"
    )
    alert = Alert(severity, message, PROTOCOL)
    if newly_breached:
        send_alert(alert)
        mark_alerted_value(CACHE_KEY_USD3_BUFFER_ALERTED, buffer_ratio)
    else:
        remind_if_due(CACHE_KEY_USD3_BUFFER_ALERTED, alert)


def check_insurance_fund(
    previous_shares: int,
    current_shares: int,
    current_assets: float,
    outflow_assets: float,
) -> None:
    """Alert when the insurance fund loses at least $50k of waUSDC shares.

    The raw share balance is cached so normal waUSDC appreciation cannot hide an
    outflow. The caller values both the current balance and share delta in USDC.
    """
    logger.info(
        "Insurance fund — balance: %s USDC, shares: %d (previous: %d)",
        format_usd(current_assets),
        current_shares,
        previous_shares,
    )

    if outflow_assets >= INSURANCE_FUND_OUTFLOW_THRESHOLD:
        message = (
            f"🚨 *3Jane Insurance Fund Outflow*\n"
            f"📉 Outflow: {format_usd(outflow_assets)}\n"
            f"💰 Remaining balance: {format_usd(current_assets)}\n"
            f"⚠️ First-loss insurance available for debt settlement decreased\n"
            f"🔗 [Insurance Fund](https://etherscan.io/address/{INSURANCE_FUND_ADDRESS})"
        )
        send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))

    if current_shares != previous_shares:
        set_cache_value(CACHE_KEY_INSURANCE_FUND_SHARES, current_shares)


def format_liquidity_breakdown(liquidity: Usd3Liquidity, show_withdrawable: bool = True) -> str:
    """Format USD3 idle, ring-fenced and withdrawable cash for an alert message.

    Args:
        liquidity: USD3 cash position.
        show_withdrawable: Include the withdrawable line; off when the alert headline already shows it.

    Returns:
        Multi-line Markdown breakdown.
    """
    withdrawable_line = (
        f"🏧 Withdrawable by USD3 holders: {format_usd(liquidity.withdrawable)}\n" if show_withdrawable else ""
    )
    return (
        f"💧 Idle cash: {format_usd(liquidity.idle)} ({liquidity.idle_ratio:.2%} of "
        f"{format_usd(liquidity.tvl)} TVL)\n"
        f"🔒 Ring-fenced (LCC): {format_usd(liquidity.ring_fenced)}\n"
        f"{withdrawable_line}"
        "ℹ️ The fence limits holder withdrawals during normal operation. Management can release it via the "
        "24h timelock. Shutdown bypasses the fence. Borrowers can still draw fenced cash when lending is open.\n"
        f"🔗 [USD3](https://etherscan.io/address/{USD3_ADDRESS})"
    )


def check_withdraw_limit(withdraw_limit: float, liquidity: Usd3Liquidity | None = None) -> None:
    """Alert when USD3 withdrawable liquidity drops below the safety threshold.

    availableWithdrawLimit is the USDC the USD3 vault can immediately honor for
    withdrawals. When it falls below the threshold, withdrawals may queue or
    stall, signalling a liquidity squeeze on the senior tranche.
    Deduped via cache: re-alerts only when the limit drops at least
    WITHDRAW_LIMIT_REALERT_STEP further, or when it first falls below
    WITHDRAW_LIMIT_DRAINED_THRESHOLD (effectively drained). While the limit stays
    low the alert also repeats every 24 hours.

    The alert is HIGH but does not emergency-dispatch: blocked exits are not a
    loss, and a vault with no withdrawable cash cannot be exited anyway.

    Args:
        withdraw_limit: USD3 availableWithdrawLimit in USDC.
        liquidity: Optional cash breakdown from the same block.
    """
    if liquidity is None:
        logger.info("USD3 available withdraw limit: %s", format_usd(withdraw_limit))
    else:
        logger.info(
            "USD3 liquidity — idle: %s (%.2f%% of TVL), ring-fenced: %s, withdrawable: %s",
            format_usd(liquidity.idle),
            liquidity.idle_ratio * 100,
            format_usd(liquidity.ring_fenced),
            format_usd(withdraw_limit),
        )

    newly_breached = should_alert_value_drop(
        CACHE_KEY_WITHDRAW_LIMIT_ALERTED,
        withdraw_limit,
        WITHDRAW_LIMIT_THRESHOLD,
        min_step=WITHDRAW_LIMIT_REALERT_STEP,
        escalate_below=WITHDRAW_LIMIT_DRAINED_THRESHOLD,
    )
    if withdraw_limit >= WITHDRAW_LIMIT_THRESHOLD:
        return

    breakdown = (
        format_liquidity_breakdown(liquidity, show_withdrawable=False)
        if liquidity is not None
        else f"ℹ️ Idle and ring-fenced liquidity unavailable\n🔗 [USD3](https://etherscan.io/address/{USD3_ADDRESS})"
    )
    message = (
        f"*3Jane USD3 Withdrawable Liquidity Low*\n"
        f"📉 Available withdraw limit: {format_usd(withdraw_limit)} "
        f"(threshold {format_usd(WITHDRAW_LIMIT_THRESHOLD)})\n"
        f"⚠️ Senior-tranche withdrawals may queue or stall\n"
        f"{breakdown}"
    )
    alert = Alert(AlertSeverity.HIGH, message, PROTOCOL, dispatch=False)
    if newly_breached:
        send_alert(alert)
        mark_alerted_value(CACHE_KEY_WITHDRAW_LIMIT_ALERTED, withdraw_limit)
    else:
        remind_if_due(CACHE_KEY_WITHDRAW_LIMIT_ALERTED, alert)


def check_idle_liquidity(liquidity: Usd3Liquidity) -> None:
    """Alert when USD3's unlent cash drops below a share of its TVL.

    Idle cash counts ring-fenced liquidity: borrowers are not bound by the
    fence, so a falling idle ratio means the market is being lent out whether
    or not that cash was reserved. Deduped via cache: re-alerts only when the
    ratio drops at least IDLE_LIQUIDITY_REALERT_STEP further; recovering to the
    threshold re-arms.

    Args:
        liquidity: USD3 cash position.
    """
    if liquidity.tvl <= 0:
        return

    if should_alert_value_drop(
        CACHE_KEY_IDLE_LIQUIDITY_ALERTED,
        liquidity.idle_ratio,
        IDLE_LIQUIDITY_RATIO_THRESHOLD,
        min_step=IDLE_LIQUIDITY_REALERT_STEP,
    ):
        message = (
            f"*3Jane USD3 Idle Liquidity Low*\n"
            f"📉 Idle cash is {liquidity.idle_ratio:.2%} of TVL "
            f"(threshold {IDLE_LIQUIDITY_RATIO_THRESHOLD:.0%})\n"
            f"⚠️ Borrowers have drawn most of the market's cash\n"
            f"{format_liquidity_breakdown(liquidity)}"
        )
        try:
            send_alert(Alert(AlertSeverity.LOW, message, PROTOCOL))
        except TelegramError as exc:
            logger.warning("USD3 idle liquidity alert delivery failed: %s", exc)
            return
        mark_alerted_value(CACHE_KEY_IDLE_LIQUIDITY_ALERTED, liquidity.idle_ratio)


def read_usd3_local_liquidity(client: Web3Client, usd3_vault: Contract, block_number: int) -> tuple[int, int, int]:
    """Read the ring fence, local waUSDC and local USDC in raw units at the pinned block."""
    usdc = client.eth.contract(address=USDC_ADDRESS, abi=ABI_ERC20)
    with client.batch_requests() as batch:
        batch.add(usd3_vault.functions.ringFencedLiquidity().call(block_identifier=block_number))
        batch.add(usd3_vault.functions.balanceOfWaUSDC().call(block_identifier=block_number))
        batch.add(usdc.functions.balanceOf(USD3_ADDRESS).call(block_identifier=block_number))
        responses = client.execute_batch(batch)
        if len(responses) != 3:
            raise ValueError(f"Expected 3 local liquidity responses, got {len(responses)}")
    ring_fenced, local_wausdc, local_usdc = responses
    return int(ring_fenced), int(local_wausdc), int(local_usdc)


def read_vault_shutdown(client: Any, usd3_vault: Any, susd3_vault: Any, block_number: int) -> tuple[bool, bool]:
    """Read both vaults' isShutdown() at the run's pinned block in one batch.

    Kept out of the core batch: Web3 fails a whole batch when any call errors,
    so a shutdown-read failure would otherwise skip every core check.

    Args:
        client: Web3Client instance.
        usd3_vault: USD3 contract instance.
        susd3_vault: sUSD3 contract instance.
        block_number: Block the core reads were pinned to.

    Returns:
        USD3 and sUSD3 shutdown flags.
    """
    with client.batch_requests() as batch:
        batch.add(usd3_vault.functions.isShutdown().call(block_identifier=block_number))
        batch.add(susd3_vault.functions.isShutdown().call(block_identifier=block_number))
        responses = client.execute_batch(batch)
        if len(responses) != 2:
            raise ValueError(f"Expected 2 shutdown responses, got {len(responses)}")
    return bool(responses[0]), bool(responses[1])


def _alert_flag(cache_key: str, newly_set: bool, message: str) -> None:
    """Send a CRITICAL alert for a flag that is set: at once when new, then every 6 hours."""
    alert = Alert(AlertSeverity.CRITICAL, message, PROTOCOL)
    if newly_set:
        send_alert(alert)
        mark_alert_sent(cache_key)
    else:
        remind_if_due(cache_key, alert)


def check_vault_shutdown(usd3_shutdown: bool, susd3_shutdown: bool) -> None:
    """Check if either vault has been emergency shut down.

    Alerts when shutdown state transitions from False to True, then every 6
    hours while the vault stays shut down.

    Args:
        usd3_shutdown: USD3 isShutdown() read at the run's pinned block.
        susd3_shutdown: sUSD3 isShutdown() read at the run's pinned block.
    """
    logger.info("Vault shutdown — USD3: %s, sUSD3: %s", usd3_shutdown, susd3_shutdown)

    previous_usd3_shutdown = get_fresh_cache_value(CACHE_KEY_SHUTDOWN_USD3)
    if usd3_shutdown:
        message = (
            f"🚨 *3Jane USD3 Vault SHUTDOWN*\n"
            f"⚠️ USD3 vault has entered emergency shutdown\n"
            f"🔗 [USD3](https://etherscan.io/address/{USD3_ADDRESS})"
        )
        _alert_flag(CACHE_KEY_SHUTDOWN_USD3, previous_usd3_shutdown == 0, message)
    set_fresh_cache_value(CACHE_KEY_SHUTDOWN_USD3, float(usd3_shutdown))

    previous_susd3_shutdown = get_fresh_cache_value(CACHE_KEY_SHUTDOWN_SUSD3)
    if susd3_shutdown:
        message = (
            f"🚨 *3Jane sUSD3 Vault SHUTDOWN*\n"
            f"⚠️ sUSD3 vault has entered emergency shutdown\n"
            f"🔗 [sUSD3](https://etherscan.io/address/{SUSD3_ADDRESS})"
        )
        _alert_flag(CACHE_KEY_SHUTDOWN_SUSD3, previous_susd3_shutdown == 0, message)
    set_fresh_cache_value(CACHE_KEY_SHUTDOWN_SUSD3, float(susd3_shutdown))


def check_debt_cap(debt_cap_raw: int, wausdc_assets_per_scale: int) -> None:
    """Check ProtocolConfig debt cap for changes.

    The debt cap limits how much can be borrowed via unsecured credit lines.
    Changes to the debt cap signal governance decisions to scale the protocol
    up or down.

    Args:
        debt_cap_raw: Governed debt cap in raw waUSDC share units.
        wausdc_assets_per_scale: Raw USDC assets represented by RATE_SCALE waUSDC shares.
    """
    debt_cap_wausdc = debt_cap_raw / ONE_SHARE
    debt_cap_usdc = debt_cap_wausdc * wausdc_assets_per_scale / RATE_SCALE

    previous_debt_cap_wausdc = get_cache_value(CACHE_KEY_DEBT_CAP)
    previous_debt_cap_usdc = previous_debt_cap_wausdc * wausdc_assets_per_scale / RATE_SCALE
    logger.info(
        "Debt cap: %s waUSDC shares / %s USDC equivalent (previous: %s waUSDC shares)",
        format_with_suffix(debt_cap_wausdc),
        format_usd(debt_cap_usdc),
        format_with_suffix(previous_debt_cap_wausdc),
    )

    if previous_debt_cap_wausdc > 0 and debt_cap_wausdc != previous_debt_cap_wausdc:
        direction = "increased" if debt_cap_wausdc > previous_debt_cap_wausdc else "decreased"
        message = (
            f"⚠️ *3Jane Debt Cap Change*\n"
            f"📊 Debt cap {direction}\n"
            f"🏦 waUSDC shares: {format_with_suffix(previous_debt_cap_wausdc)} → "
            f"{format_with_suffix(debt_cap_wausdc)}\n"
            f"💰 USDC equivalent at current rate: {format_usd(previous_debt_cap_usdc)} → "
            f"{format_usd(debt_cap_usdc)}\n"
            f"🔗 [ProtocolConfig](https://etherscan.io/address/{PROTOCOL_CONFIG_ADDRESS})"
        )
        send_alert(Alert(AlertSeverity.LOW, message, PROTOCOL))

    if debt_cap_wausdc != previous_debt_cap_wausdc:
        set_cache_value(CACHE_KEY_DEBT_CAP, debt_cap_wausdc)


def check_nominal_backing_floor(nominal_floor: float, susd3_backing: float) -> None:
    """Check ProtocolConfig SUSD3_NOMINAL_BACKING_FLOOR.

    The nominal floor is an absolute USDC amount of sUSD3 backing the protocol
    requires (in addition to the ratio-based floor). When set above current
    sUSD3 backing valued in USDC, sUSD3 redemptions can be blocked.

    Sends two distinct alerts:
    - Any change to the floor value (governance lever).
    - Transition from "floor <= backing" to "floor > backing" (active breach).

    Args:
        nominal_floor: Current SUSD3_NOMINAL_BACKING_FLOOR in USDC.
        susd3_backing: Current sUSD3 backing value in USDC.
    """
    # --- Alert on any change (treat first-run as a non-alert init) ---
    raw_previous = get_last_value_for_key_from_file(CACHE_FILENAME, CACHE_KEY_NOMINAL_FLOOR)
    first_run = not isinstance(raw_previous, str)
    previous_floor = float(raw_previous) if isinstance(raw_previous, str) else 0.0

    logger.info(
        "sUSD3 nominal backing floor: %s (previous: %s)",
        format_usd(nominal_floor),
        format_usd(previous_floor),
    )

    if not first_run and nominal_floor != previous_floor:
        direction = "increased" if nominal_floor > previous_floor else "decreased"
        message = (
            f"⚠️ *3Jane sUSD3 Nominal Backing Floor Change*\n"
            f"📊 Floor {direction}\n"
            f"💰 {format_usd(previous_floor)} → {format_usd(nominal_floor)}\n"
            f"ℹ️ Withdrawals blocked while sUSD3 backing < floor\n"
            f"🔗 [ProtocolConfig](https://etherscan.io/address/{PROTOCOL_CONFIG_ADDRESS})"
        )
        send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))

    if nominal_floor != previous_floor or first_run:
        set_cache_value(CACHE_KEY_NOMINAL_FLOOR, nominal_floor)

    # --- Alert-once on breach transition (floor > backing) ---
    breach = nominal_floor > susd3_backing and nominal_floor > 0
    previous_breach = get_fresh_cache_value(CACHE_KEY_FLOOR_BREACH)
    if breach and previous_breach == 0:
        shortfall = nominal_floor - susd3_backing
        message = (
            f"🚨 *3Jane sUSD3 Backing Below Nominal Floor*\n"
            f"📊 Floor: {format_usd(nominal_floor)} | sUSD3 backing: {format_usd(susd3_backing)}\n"
            f"💰 Shortfall: {format_usd(shortfall)}\n"
            f"⚠️ sUSD3 redemptions may be blocked until backing recovers\n"
            f"🔗 [sUSD3](https://etherscan.io/address/{SUSD3_ADDRESS})"
        )
        send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL))
    set_fresh_cache_value(CACHE_KEY_FLOOR_BREACH, float(breach))


def check_protocol_paused(is_paused: bool) -> None:
    """Check ProtocolConfig IS_PAUSED flag.

    Separate from per-vault isShutdown(). A protocol-wide pause stops the
    underlying credit market regardless of vault shutdown state.

    Args:
        is_paused: Current IS_PAUSED value from ProtocolConfig.
    """
    logger.info("Protocol IS_PAUSED: %s", is_paused)

    previous_paused = get_fresh_cache_value(CACHE_KEY_IS_PAUSED)
    if is_paused:
        message = (
            f"🚨 *3Jane Protocol PAUSED*\n"
            f"⚠️ ProtocolConfig IS_PAUSED flipped to true\n"
            f"🔗 [ProtocolConfig](https://etherscan.io/address/{PROTOCOL_CONFIG_ADDRESS})"
        )
        _alert_flag(CACHE_KEY_IS_PAUSED, previous_paused == 0, message)
    set_fresh_cache_value(CACHE_KEY_IS_PAUSED, float(is_paused))


def _record_verified_failure(reason: str) -> None:
    """Count one run without a usable DefiLlama report and escalate the outage.

    The streak is persisted before any alert is sent, so it advances exactly once
    per run. An escalation is marked delivered only after send_alert() returns; a
    failed send is logged and retried on the next failed run instead of being
    lost because the streak has moved past its level.

    Args:
        reason: Why this run had no usable report.
    """
    streak = get_cache_int(CACHE_KEY_VERIFIED_FAILURE_STREAK) + 1
    set_cache_value(CACHE_KEY_VERIFIED_FAILURE_STREAK, streak)
    logger.warning("DefiLlama Verified unavailable for %d consecutive runs: %s", streak, reason)
    level = max((level for level in VERIFIED_AVAILABILITY_ALERTS if level <= streak), default=0)
    if level <= get_cache_int(CACHE_KEY_VERIFIED_ALERTED_STREAK):
        return
    try:
        send_alert(
            Alert(
                VERIFIED_AVAILABILITY_ALERTS[level],
                "*3Jane DefiLlama Verified unavailable*\n"
                f"{streak} consecutive runs without a usable report\n"
                f"{escape_markdown(reason)}\n"
                f"[DefiLlama Verified]({VERIFIED_FEED.dashboard_url})",
                PROTOCOL,
            )
        )
    except Exception:
        logger.exception("Failed to send DefiLlama Verified outage alert; retrying next run")
        return
    set_cache_value(CACHE_KEY_VERIFIED_ALERTED_STREAK, level)


def _reset_verified_failures() -> None:
    """Clear the outage streak and its delivered escalation after a usable report."""
    for key in (CACHE_KEY_VERIFIED_FAILURE_STREAK, CACHE_KEY_VERIFIED_ALERTED_STREAK):
        if get_cache_int(key):
            set_cache_value(key, 0)


def _load_verified_report_dates() -> dict[str, list[str]]:
    """Read the stored reportDate history, discarding anything malformed."""
    raw = get_last_value_for_key_from_file(CACHE_FILENAME, CACHE_KEY_VERIFIED_REPORT_DATES)
    try:
        stored = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        return {}
    if not isinstance(stored, dict):
        return {}
    return {
        label: [day for day in days if isinstance(day, str)]
        for label, days in stored.items()
        if isinstance(label, str) and isinstance(days, list)
    }


def record_verified_report_dates(report: VerifiedLoanReport) -> None:
    """Keep a short history of each originator's document dates and log new ones.

    DefiLlama publishes only the latest record, so this history is the only way
    to measure how often each originator actually uploads documents. Every
    originator in the report is tracked, not just the required ones.

    Args:
        report: Validated DefiLlama Verified loan record.
    """
    history = _load_verified_report_dates()
    changed = False
    for (category, name), loan in sorted(report.loans.items()):
        label = f"{name} ({category})"
        days = history.get(label, [])
        new_day = loan.report_date.isoformat()
        if days and days[-1] == new_day:
            continue
        if days:
            try:
                gap = (loan.report_date - date.fromisoformat(days[-1])).days
            except ValueError:
                gap = None
            logger.info(
                "DefiLlama Verified %s reportDate %s -> %s (%s days)",
                label,
                days[-1],
                new_day,
                gap if gap is not None else "?",
            )
        else:
            logger.info("DefiLlama Verified %s first reportDate seen: %s", label, new_day)
        history[label] = [*days, new_day][-VERIFIED_DATE_HISTORY_LENGTH:]
        changed = True
    if changed:
        set_cache_value(CACHE_KEY_VERIFIED_REPORT_DATES, json.dumps(history, sort_keys=True))


def _evaluate_verified_report() -> dict[str, str] | None:
    """Fetch, validate and evaluate the loan record, counting one failure if that fails.

    Any exception here, not just a feed error, counts toward the outage streak,
    so a persistent bug escalates like an outage instead of silently disabling
    the check. Alert delivery happens afterwards, so a Telegram failure is never
    mistaken for a feed outage.

    Returns:
        The current source issues, or None when the run had no usable report.
    """
    try:
        report = fetch_report(VERIFIED_FEED)
        logger.info(
            "DefiLlama Verified: $%s offchain principal across %d originators, verified %s",
            f"{report.total_principal_usd:,.2f}",
            len(report.loans),
            report.timestamp.isoformat(),
        )
        record_verified_report_dates(report)
        issues = report_issues(report, VERIFIED_FEED, datetime.now(tz=timezone.utc))
    except DefiLlamaVerifiedError as exc:
        reason = str(exc)
    except Exception as exc:
        logger.exception("DefiLlama Verified check failed")
        reason = f"unexpected {type(exc).__name__}: {exc}"[:300]
    else:
        _reset_verified_failures()
        return issues
    _record_verified_failure(reason)
    return None


def _alert_verified_issues(issues: dict[str, str], cache_key: str, severity: AlertSeverity, title: str) -> None:
    """Send one alert when a group of Verified issues changes, then remember the group.

    Clearing a group sends nothing. The group is stored only after the alert is
    accepted, so a failed send retries on the next run.

    Args:
        issues: Issue key to description for this group.
        cache_key: Monitor state key holding the last alerted group.
        severity: Alert severity for this group.
        title: Alert heading.
    """
    current = json.dumps(sorted(issues)) if issues else ""
    previous = get_last_value_for_key_from_file(CACHE_FILENAME, cache_key) or ""
    if current == previous:
        return
    if issues:
        details = "\n".join(f"- {escape_markdown(detail)}" for detail in issues.values())
        send_alert(
            Alert(severity, f"*{title}*\n{details}\n[DefiLlama Verified]({VERIFIED_FEED.dashboard_url})", PROTOCOL)
        )
    set_cache_value(cache_key, current)


def check_defillama_verified() -> None:
    """Check the offchain loan record in isolation from the core 3Jane checks.

    DefiLlama reporting a record as not up to date, or a required source missing,
    is a MEDIUM alert. Old documents and timestamps are LOW: DefiLlama keeps
    counting them, so they are disclosure lag, not a failed verification.
    """
    try:
        issues = _evaluate_verified_report()
    except Exception:
        logger.exception("DefiLlama Verified check failed")
        return
    if issues is None:
        return
    groups = (
        (
            {key: detail for key, detail in issues.items() if not is_stale_issue(key)},
            CACHE_KEY_VERIFIED_ISSUES,
            AlertSeverity.MEDIUM,
            "3Jane DefiLlama Verified source issues",
        ),
        (
            {key: detail for key, detail in issues.items() if is_stale_issue(key)},
            CACHE_KEY_VERIFIED_STALE_ISSUES,
            AlertSeverity.LOW,
            "3Jane DefiLlama Verified stale data",
        ),
    )
    for group, cache_key, severity, title in groups:
        try:
            _alert_verified_issues(group, cache_key, severity, title)
        except Exception:
            # Failure boundary: the other group and the onchain checks in main()
            # must still run. Feed and evaluation failures were already counted;
            # this only catches alert delivery and cache errors, which retry on
            # the next run.
            logger.exception("DefiLlama Verified %s alerting failed", severity.value)


def main() -> None:
    """Run all 3Jane monitoring checks."""
    logger.info("Starting 3Jane monitoring...")

    # Runs before the onchain reads and inside its own failure boundary, so the
    # offchain loan record is checked even when RPC access is degraded.
    check_defillama_verified()

    client = ChainManager.get_client(Chain.MAINNET)
    usd3_vault = client.eth.contract(address=USD3_ADDRESS, abi=ABI_VAULT)
    susd3_vault = client.eth.contract(address=SUSD3_ADDRESS, abi=ABI_VAULT)
    wausdc_vault = client.eth.contract(address=WAUSDC_ADDRESS, abi=ABI_VAULT)
    protocol_config = client.eth.contract(address=PROTOCOL_CONFIG_ADDRESS, abi=ABI_PROTOCOL_CONFIG)

    try:
        block_number = int(client.eth.block_number)
        # Batch all core vault reads in a single RPC call
        with client.batch_requests() as batch:
            batch.add(usd3_vault.functions.totalAssets().call(block_identifier=block_number))
            batch.add(usd3_vault.functions.totalSupply().call(block_identifier=block_number))
            batch.add(usd3_vault.functions.convertToAssets(ONE_SHARE).call(block_identifier=block_number))
            batch.add(susd3_vault.functions.totalAssets().call(block_identifier=block_number))
            batch.add(susd3_vault.functions.totalSupply().call(block_identifier=block_number))
            batch.add(susd3_vault.functions.convertToAssets(ONE_SHARE).call(block_identifier=block_number))
            batch.add(usd3_vault.functions.balanceOf(SUSD3_ADDRESS).call(block_identifier=block_number))
            batch.add(usd3_vault.functions.getMarketLiquidity().call(block_identifier=block_number))
            batch.add(
                protocol_config.functions.config(CFG_KEY_SUSD3_NOMINAL_BACKING_FLOOR).call(
                    block_identifier=block_number
                )
            )
            batch.add(protocol_config.functions.config(CFG_KEY_IS_PAUSED).call(block_identifier=block_number))
            batch.add(wausdc_vault.functions.balanceOf(INSURANCE_FUND_ADDRESS).call(block_identifier=block_number))
            batch.add(usd3_vault.functions.availableWithdrawLimit(ZERO_ADDRESS).call(block_identifier=block_number))
            batch.add(protocol_config.functions.config(CFG_KEY_GRACE_PERIOD).call(block_identifier=block_number))
            batch.add(protocol_config.functions.config(CFG_KEY_DELINQUENCY_PERIOD).call(block_identifier=block_number))
            batch.add(protocol_config.functions.getDebtCap().call(block_identifier=block_number))
            responses = client.execute_batch(batch)
            if len(responses) != 15:
                raise ValueError(f"Expected 15 responses, got {len(responses)}")

        usd3_total_assets = responses[0]
        usd3_total_supply = responses[1]
        usd3_pps_raw = responses[2]
        susd3_total_assets = responses[3]
        susd3_total_supply = responses[4]
        susd3_pps_raw = responses[5]
        susd3_usd3_balance = responses[6]
        market_liquidity = responses[7]
        nominal_floor_raw = responses[8]
        is_paused = bool(responses[9])
        insurance_fund_shares = responses[10]
        withdraw_limit_raw = responses[11]
        grace_period_seconds = int(responses[12])
        delinquency_period_seconds = int(responses[13])
        debt_cap_raw = int(responses[14])

        if len(market_liquidity) != 4:
            raise ValueError(f"Expected 4 market liquidity values, got {len(market_liquidity)}")
        total_borrow_wausdc = market_liquidity[2]
        market_idle_wausdc = market_liquidity[3]
        previous_insurance_shares = get_cache_int(CACHE_KEY_INSURANCE_FUND_SHARES)
        insurance_outflow_shares = max(previous_insurance_shares - insurance_fund_shares, 0)

        # Value the USD3 shares held by sUSD3 and fetch one high-precision waUSDC
        # conversion rate. All waUSDC values below use that same rate and block.
        with client.batch_requests() as batch:
            batch.add(usd3_vault.functions.convertToAssets(susd3_usd3_balance).call(block_identifier=block_number))
            batch.add(wausdc_vault.functions.convertToAssets(RATE_SCALE).call(block_identifier=block_number))
            backing_responses = client.execute_batch(batch)
            if len(backing_responses) != 2:
                raise ValueError(f"Expected 2 backing responses, got {len(backing_responses)}")

        susd3_backing_raw = backing_responses[0]
        wausdc_assets_per_scale = backing_responses[1]
        deployed_credit_raw = total_borrow_wausdc * wausdc_assets_per_scale // RATE_SCALE
        insurance_fund_assets_raw = insurance_fund_shares * wausdc_assets_per_scale // RATE_SCALE
        insurance_outflow_assets_raw = insurance_outflow_shares * wausdc_assets_per_scale // RATE_SCALE

        # Convert to human-readable floats
        usd3_tvl = usd3_total_assets / ONE_SHARE
        usd3_supply = usd3_total_supply / ONE_SHARE
        usd3_pps = usd3_pps_raw / ONE_SHARE
        susd3_tvl = susd3_total_assets / ONE_SHARE
        susd3_supply = susd3_total_supply / ONE_SHARE
        susd3_pps = susd3_pps_raw / ONE_SHARE
        susd3_backing = susd3_backing_raw / ONE_SHARE
        deployed_credit = deployed_credit_raw / ONE_SHARE
        insurance_fund_assets = insurance_fund_assets_raw / ONE_SHARE
        insurance_outflow_assets = insurance_outflow_assets_raw / ONE_SHARE
        withdraw_limit = withdraw_limit_raw / ONE_SHARE
        nominal_floor = nominal_floor_raw / ONE_SHARE

        logger.info(
            "USD3 — TVL: %s, Supply: %s, PPS: %.8f",
            format_usd(usd3_tvl),
            format_usd(usd3_supply),
            usd3_pps,
        )
        logger.info(
            "sUSD3 — TVL: %s USD3, Supply: %s, PPS: %.8f",
            format_with_suffix(susd3_tvl),
            format_with_suffix(susd3_supply),
            susd3_pps,
        )
        logger.info(
            "Junior backing — sUSD3: %s USDC, deployed credit: %s USDC",
            format_usd(susd3_backing),
            format_usd(deployed_credit),
        )
        logger.info(
            "Borrower timing — grace: %s, delinquency: %s",
            format_duration(grace_period_seconds),
            format_duration(delinquency_period_seconds),
        )

        # Run all checks
        check_pps(usd3_pps, susd3_pps)
        check_tvl(usd3_tvl, susd3_tvl)
        check_usd3_oc(susd3_backing, deployed_credit)
        check_insurance_fund(
            previous_insurance_shares,
            insurance_fund_shares,
            insurance_fund_assets,
            insurance_outflow_assets,
        )
        liquidity = None
        try:
            ring_fenced_raw, local_wausdc, local_usdc_raw = read_usd3_local_liquidity(client, usd3_vault, block_number)
        except (Web3Exception, TypeError, ValueError) as exc:
            logger.warning("USD3 liquidity breakdown unavailable: %s", exc)
        else:
            idle_raw = local_usdc_raw + (market_idle_wausdc + local_wausdc) * wausdc_assets_per_scale // RATE_SCALE
            liquidity = Usd3Liquidity(
                tvl=usd3_tvl,
                idle=idle_raw / ONE_SHARE,
                ring_fenced=ring_fenced_raw / ONE_SHARE,
                withdrawable=withdraw_limit,
            )
        check_withdraw_limit(withdraw_limit, liquidity)
        # Separate batch (same pinned block) so a failing shutdown read cannot
        # take down the core reads above and skip PPS/OC/liquidity checks.
        check_vault_shutdown(*read_vault_shutdown(client, usd3_vault, susd3_vault, block_number))
        check_debt_cap(debt_cap_raw, wausdc_assets_per_scale)
        check_nominal_backing_floor(nominal_floor, susd3_backing)
        check_protocol_paused(is_paused)
        check_borrower_default_watch(grace_period_seconds, delinquency_period_seconds)
        if liquidity is not None:
            check_idle_liquidity(liquidity)

        logger.info(
            "Monitoring complete — USD3 PPS: %.8f, TVL: %s | sUSD3 PPS: %.8f, TVL: %s USD3",
            usd3_pps,
            format_usd(usd3_tvl),
            susd3_pps,
            format_with_suffix(susd3_tvl),
        )
    except Exception as e:
        logger.error("Error during 3Jane monitoring: %s", e)
        send_alert(Alert(AlertSeverity.LOW, f"🚨 *3Jane Monitoring Error*\n❌ {escape_markdown(str(e))}", PROTOCOL))


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
