"""Detect organization-wide Tenderly TU spikes using settled hourly usage."""

import argparse
import math
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from dotenv import load_dotenv

from utils import store
from utils.http_client import request_with_retry
from utils.logger import get_logger
from utils.telegram import YEARN_MAINTENANCE_CHANNEL, resolve_channel, send_telegram_message

load_dotenv()

logger = get_logger("tenderly.usage")
PROTOCOL = "yearn"
ALERT_PROTOCOL = "yearn-internal"
STATE_NAMESPACE = "tenderly_usage"
HOUR_SECONDS = 3600
QUARTER_HOUR_SECONDS = HOUR_SECONDS // 4
SETTLE_SECONDS = 5 * 60
BASELINE_HOURS = 24
SPIKE_MULTIPLIER = 3
MIN_EXTRA_TUS = 100_000
TOP_PROJECTS = 3
# Grouped usage is fetched after the total, so it can run slightly ahead of it.
BREAKDOWN_TOLERANCE = 0.02
# Alert history is served by the alerts API and the website, so it gets no usage figures.
SPIKE_PUBLIC_MESSAGE = "Tenderly usage spike detected. Details are in the Yearn maintenance chat or Tenderly dashboard."


@dataclass(frozen=True)
class UsageCheck:
    """A settled hour and the peak usage in the preceding 24 hours."""

    hour: int
    tus: float
    baseline_peak: float

    @property
    def threshold(self) -> float:
        """Minimum usage satisfying both the relative and absolute thresholds."""
        return max(self.baseline_peak * SPIKE_MULTIPLIER, self.baseline_peak + MIN_EXTRA_TUS)

    @property
    def is_spike(self) -> bool:
        """Whether the hour crosses both spike thresholds."""
        return self.tus >= self.threshold


def _fetch(account: str, path: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    """GET a JSON object from the Tenderly account API with the configured token."""
    api_key = os.getenv("TENDERLY_API_KEY")
    if not api_key:
        raise ValueError("Set TENDERLY_API_KEY to enable the Tenderly usage monitor")
    account_slug = quote(account, safe="")
    response = request_with_retry(
        "get",
        f"https://api.tenderly.co/api/v1/account/{account_slug}/{path}",
        headers={"X-Access-Key": api_key},
        params=params,
    )
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Tenderly usage response must be a JSON object")
    return payload


def fetch_usage(account: str, timespan: str = "1w", group_by: str | None = None) -> dict[str, Any]:
    """Fetch TU history, organization-wide unless grouped.

    Weekly history provides hourly buckets and enough data for a 24-hour baseline.
    The dashboard usage endpoint is not part of Tenderly's public API reference.

    Args:
        account: Tenderly account slug.
        timespan: ``1w`` for hourly buckets, ``1d`` for 15-minute buckets, or
            ``current_month`` for daily ones.
        group_by: Optional label to split usage by. Grouped responses hold only
            the ten largest rows, so never use them as the organization's total.
    """
    params = {"timespan": timespan, "cumulative": "false"}
    if group_by:
        params["group_by"] = group_by
    return _fetch(account, "usage/containers/timeseries", params)


def _usage_points(payload: dict[str, Any]) -> list[Any]:
    """Require one organization-wide TU series rather than a partial breakdown."""
    series = payload.get("timeseries")
    if not isinstance(series, list) or len(series) != 1:
        raise ValueError("Tenderly must return exactly one organization-wide usage series")
    row = series[0]
    if not isinstance(row, dict) or row.get("labels") != {}:
        raise ValueError("Tenderly returned grouped usage instead of organization-wide usage")
    usages = row.get("usages")
    if not isinstance(usages, dict) or not isinstance(usages.get("TUsConsumed"), list):
        raise ValueError("Tenderly usage response is missing the TUsConsumed history")
    return usages["TUsConsumed"]


def _parse_timestamp(value: Any, bucket_seconds: int = HOUR_SECONDS) -> int:
    """Normalize integer or whole-valued float timestamps without rounding."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or value % bucket_seconds:
        raise ValueError("Tenderly usage history must contain aligned UTC bucket timestamps")
    return int(value)


def _parse_point(point: Any, bucket_seconds: int = HOUR_SECONDS) -> tuple[int, float]:
    """Validate a TU value and its UTC bucket timestamp."""
    if not isinstance(point, dict):
        raise ValueError("Tenderly usage history contains a malformed point")
    timestamp, tus = _parse_timestamp(point.get("timestamp"), bucket_seconds), point.get("value")
    if type(tus) not in (int, float) or not math.isfinite(tus) or tus < 0:
        raise ValueError("Tenderly usage history must contain finite, non-negative TU values")
    return timestamp, tus


def parse_history(payload: dict[str, Any]) -> dict[int, float]:
    """Return organization-wide TUs by bucket start, rejecting duplicate buckets."""
    history: dict[int, float] = {}
    for point in _usage_points(payload):
        timestamp, tus = _parse_point(point)
        if timestamp in history:
            raise ValueError("Tenderly usage history contains duplicate hourly buckets")
        history[timestamp] = tus
    return history


def evaluate_usage(payload: dict[str, Any], hour: int) -> UsageCheck:
    """Compare a selected hour with the preceding 24 complete hours.

    Missing or duplicate buckets fail the check rather than lowering its baseline.

    Args:
        payload: The organization-wide hourly usage API response.
        hour: UTC bucket start timestamp, selected after the settling delay.

    Returns:
        The selected hour's usage and its preceding hourly peak.
    """
    history = parse_history(payload)
    required = [hour - offset * HOUR_SECONDS for offset in range(BASELINE_HOURS + 1)]
    if any(timestamp not in history for timestamp in required):
        start = datetime.fromtimestamp(hour, UTC).isoformat()
        raise ValueError(
            f"Tenderly usage history is stale or missing one of the required 25 hourly buckets for {start}; "
            "the pending hour is retained for retry. Check Tenderly history before resetting its cursor."
        )
    return UsageCheck(hour, history[hour], max(history[timestamp] for timestamp in required[1:]))


def _project_totals(account: str, timespan: str, start: int, end: int) -> dict[str, float]:
    """Sum the returned project rows over the requested window."""
    bucket_seconds = QUARTER_HOUR_SECONDS if timespan == "1d" else HOUR_SECONDS
    totals: dict[str, float] = {}
    for row in fetch_usage(account, timespan, group_by="project_id")["timeseries"]:
        project = str(row["labels"]["project_id"])
        points = [_parse_point(point, bucket_seconds) for point in row["usages"]["TUsConsumed"]]
        # One project has a row per RPC type.
        totals[project] = totals.get(project, 0) + sum(tus for ts, tus in points if start <= ts < end)
    return totals


def top_projects(account: str, timespan: str, start: int, end: int, total: float) -> str:
    """Summarize reported projects and missing usage in a window, for private alerts only.

    Best effort: the breakdown is context, so a failure must not block the alert.

    Args:
        account: Tenderly account slug.
        timespan: The :func:`fetch_usage` timespan covering the window.
        start: First bucket timestamp to include.
        end: Bucket timestamp to stop before.
        total: Organization-wide TUs in the window, the base for each share unless
            the grouped usage is slightly ahead of it.

    Returns:
        A text block ending in a newline, or an empty string without a breakdown.
    """
    if total <= 0:
        return ""
    max_reported = total * (1 + BREAKDOWN_TOLERANCE)
    try:
        totals = _project_totals(account, timespan, start, end)
        reported = math.fsum(totals.values())
        if timespan == "1w" and reported < total and start >= time.time() - 24 * HOUR_SECONDS:
            # A project responsible for a recent spike can be outside the weekly
            # top ten rows. The daily response ranks over a much shorter window.
            try:
                daily_totals = _project_totals(account, "1d", start, end)
                daily_reported = math.fsum(daily_totals.values())
                if reported < daily_reported <= max_reported:
                    totals, reported = daily_totals, daily_reported
            except Exception as exc:  # noqa: BLE001 - keep the weekly breakdown on failure
                logger.warning("Tenderly daily project breakdown unavailable: %s", type(exc).__name__)
        if reported > max_reported:
            return "Project breakdown differs from total usage. Check the Tenderly dashboard.\n"
        names = {str(project["id"]): str(project["slug"]) for project in _fetch(account, "projects")["projects"]}
        ranked = sorted(((tus, project) for project, tus in totals.items() if tus > 0), reverse=True)[:TOP_PROJECTS]
        base = max(total, reported)
        lines = [f"- {names.get(project, 'unknown project')}: {tus:,.0f} ({tus / base:.0%})" for tus, project in ranked]
        heading = "Top projects (TUs):"
        if reported < total and not math.isclose(reported, total):
            heading = "Top reported projects (TUs; incomplete breakdown):"
            missing = total - reported
            lines.append(f"Usage absent from returned rows: {missing:,.0f} TUs ({missing / total:.0%}).")
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.warning("Tenderly project breakdown unavailable: %s", type(exc).__name__)
        return ""
    return heading + "\n" + "\n".join(lines) + "\n"


def usage_dashboard_url(account: str) -> str:
    """Link to the login-protected usage page, split by project and RPC."""
    return (
        f"https://dashboard.tenderly.co/organization/{quote(account, safe='')}/billing/usage"
        "?breakdown=project_id,rpc_type,container_id&cumulative=true&dataSource=tuUsage&chartType=stacked-line"
    )


def send_private_alert(message: str, public_message: str, *, source: str, severity: str) -> bool:
    """Send details to the maintenance chat only, keeping them out of public surfaces.

    Alert history always stores ``public_message``. Any other destination gets it too:
    the public Yearn channel when no maintenance chat is configured, the
    ``TELEGRAM_TEST_CHAT_ID`` override, and a forum topic in the shared topics chat.

    Returns:
        True when Telegram accepted the message.
    """
    channel = resolve_channel(YEARN_MAINTENANCE_CHANNEL, PROTOCOL)
    rerouted = os.getenv("TELEGRAM_TEST_CHAT_ID") or os.getenv(f"TELEGRAM_TOPIC_ID_{channel.upper()}")
    is_private = channel == YEARN_MAINTENANCE_CHANNEL and not rerouted
    return send_telegram_message(
        message if is_private else public_message,
        channel,
        plain_text=True,
        origin_protocol=ALERT_PROTOCOL,
        source=source,
        severity=severity,
        history_message=public_message,
    )


def build_message(account: str, check: UsageCheck, projects: str = "") -> str:
    """Build a credential-free Telegram alert with the window and comparison."""
    start = datetime.fromtimestamp(check.hour, UTC).strftime("%Y-%m-%d %H:%M")
    end = datetime.fromtimestamp(check.hour + HOUR_SECONDS, UTC).strftime("%H:%M")
    return (
        f"Tenderly usage spike — {account}\n"
        f"Hour: {start}–{end} UTC\n"
        f"Usage: {check.tus:,.0f} TUs\n"
        f"Previous 24-hour peak: {check.baseline_peak:,.0f} TUs/hour\n"
        f"Threshold: {check.threshold:,.0f} TUs/hour "
        f"({SPIKE_MULTIPLIER}× peak and at least {MIN_EXTRA_TUS:,} extra TUs)\n"
        f"{projects}"
        "Check Tenderly Usage for unexpected projects, RPCs, or methods.\n"
        f"{usage_dashboard_url(account)}"
    )


def _pending_hour(account: str, latest_hour: int) -> int:
    """Checkpoint the first pending hour before fetching data so failures can retry."""
    saved = store.state_get(STATE_NAMESPACE, account)
    if saved is None:
        store.state_set(STATE_NAMESPACE, account, str(latest_hour))
        return latest_hour
    try:
        hour = int(saved)
    except ValueError:
        raise ValueError(f"Invalid Tenderly usage cursor for {account}; inspect the monitor state") from None
    if hour < 0 or hour % HOUR_SECONDS or hour > latest_hour + HOUR_SECONDS:
        raise ValueError(f"Invalid Tenderly usage cursor for {account}; check the monitor state and system clock")
    return hour


def _process_hour(account: str, check: UsageCheck, *, dry_run: bool) -> bool:
    """Report an evaluated hour and return whether its cursor may advance."""
    logger.info(
        "Tenderly %s: hour=%s usage=%.0f TUs previous_peak=%.0f threshold=%.0f spike=%s",
        account,
        datetime.fromtimestamp(check.hour, UTC).isoformat(),
        check.tus,
        check.baseline_peak,
        check.threshold,
        check.is_spike,
    )
    if not check.is_spike:
        return True
    projects = top_projects(account, "1w", check.hour, check.hour + HOUR_SECONDS, check.tus)
    message = build_message(account, check, projects)
    if dry_run:
        logger.warning("Dry run would alert: %s", message.replace("\n", " | "))
        return True
    return send_private_alert(message, SPIKE_PUBLIC_MESSAGE, source="tenderly_usage", severity="MEDIUM")


def check_usage(*, dry_run: bool = False) -> None:
    """Process pending settled hours in order, retaining failed hours for retry.

    First startup begins with the latest settled hour. Later runs catch up from
    the persistent cursor using a single weekly history response. Dry runs only
    evaluate the latest settled hour and do not access persistent state.
    """
    account = os.getenv("TENDERLY_ACCOUNT", "yearn")
    latest_hour = (int(time.time()) - SETTLE_SECONDS) // HOUR_SECONDS * HOUR_SECONDS - HOUR_SECONDS
    next_hour = latest_hour if dry_run else _pending_hour(account, latest_hour)
    if next_hour > latest_hour:
        logger.info("Already processed all settled Tenderly usage hours")
        return
    payload = fetch_usage(account)
    for hour in range(next_hour, latest_hour + HOUR_SECONDS, HOUR_SECONDS):
        if not _process_hour(account, evaluate_usage(payload, hour), dry_run=dry_run):
            return
        if not dry_run:
            store.state_set(STATE_NAMESPACE, account, str(hour + HOUR_SECONDS))


def main() -> None:
    """Run the scheduled usage check, optionally without delivery or state writes."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without sending alerts or writing state")
    args = parser.parse_args()
    if not args.dry_run:
        check_usage()
        return
    try:
        check_usage(dry_run=True)
    except Exception:  # noqa: BLE001 - dry runs must not send crash alerts either
        logger.exception("Tenderly usage dry run failed")
        raise SystemExit(1) from None


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL, alert_protocol=ALERT_PROTOCOL)
