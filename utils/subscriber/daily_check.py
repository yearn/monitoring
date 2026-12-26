"""One daily check over every event stream, sent only when something is wrong.

The worker's notices report failures as they happen, best effort: a failed send
drops the notice, and trouble below their thresholds stays quiet. This check looks
back at each stream's inbox once a day, covers all streams in one message, and says
nothing when every stream is healthy. The full numbers stay available on demand with
``event_subscriber.py report``.
"""

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from utils.formatting import format_duration
from utils.logger import get_logger
from utils.subscriber.inbox import EventInbox
from utils.subscriber.messages import format_daily_check
from utils.subscriber.report import PilotReport, build_report

_logger = get_logger("subscriber.daily_check")

# When a stream was last checked. The name predates the combined check: the per-stream
# summaries stored their schedule here, so existing inboxes keep it.
LAST_CHECK_STATUS_KEY = "last_summary_at"
_MAX_ERROR_CHARS = 300


@dataclass(frozen=True)
class DailyCheckConfig:
    """Schedule of the check and the limits above which a stream is reported."""

    interval: float = 86_400.0
    # How often to look whether the check is due; also the retry delay after a failed send.
    poll_seconds: float = 300.0
    # Isolated failed cycles (rate limits, timeouts) are caught up by the next cycle.
    max_reconcile_error_share: float = 0.05
    # Total over the window. Reconnects and deploys cost a few seconds each.
    max_ws_downtime_seconds: float = 300.0
    # Block timestamp to first sighting by either transport.
    max_first_seen_seconds: float = 300.0


def report_problems(report: PilotReport, transport: str, config: DailyCheckConfig) -> list[str]:
    """Return what went wrong in one stream's report window; empty when it was healthy.

    Args:
        report: The stream's report over the window.
        transport: The worker's transport (``both``, ``ws``, or ``http``). An event only
            one transport saw is a miss only when both were running.
        config: Limits for the measures that are never exactly zero.
    """
    problems: list[str] = []
    if transport == "both" and report.http_only:
        problems.append(f"WebSocket missed {report.http_only} of {report.confirmed_by_http} events")
    if transport == "both" and report.ws_only:
        problems.append(f"HTTP reconciliation did not return {report.ws_only} event(s) the WebSocket saw")
    slowest = report.first_seen_latency.max
    if slowest is not None and slowest > config.max_first_seen_seconds:
        problems.append(f"slowest event first seen {format_duration(int(slowest))} after its block")
    if report.ws_downtime_seconds > config.max_ws_downtime_seconds:
        problems.append(
            f"subscription down {format_duration(int(report.ws_downtime_seconds))} in {len(report.outages)} outage(s)"
        )
    if report.reconcile_errors > config.max_reconcile_error_share * report.reconcile_cycles:
        share = report.reconcile_errors / report.reconcile_cycles
        problems.append(
            f"{report.reconcile_errors} of {report.reconcile_cycles} reconcile cycles failed ({share:.1%}); "
            f"last error: {(report.last_reconcile_error or 'n/a')[:_MAX_ERROR_CHARS]}"
        )
    if report.changed or report.removed or report.restored:
        problems.append(
            f"indexed events changed: {report.changed} changed, {report.removed} removed, {report.restored} restored"
        )
    return problems


class DailyCheck:
    """Checks every stream's inbox once per interval and sends one message if any has a problem."""

    def __init__(
        self,
        inboxes: Sequence[EventInbox],
        send: Callable[[str], None],
        transport: str,
        config: DailyCheckConfig = DailyCheckConfig(),
        now: Callable[[], float] = time.time,
    ) -> None:
        self.inboxes = inboxes
        self.send = send
        self.transport = transport
        self.config = config
        self.now = now

    def check(self) -> None:
        """Run the check if any stream is due, covering every stream since its own last check.

        A stream is marked checked only after the message went out, so a failed send
        raises here and the next poll repeats the check.
        """
        now = self.now()
        windows: list[tuple[EventInbox, float]] = []
        for inbox in self.inboxes:
            last = inbox.status().get(LAST_CHECK_STATUS_KEY, (None, 0.0))[0]
            if last is None:
                # First run: nothing to look back on yet.
                inbox.set_status(LAST_CHECK_STATUS_KEY, now, now)
            else:
                windows.append((inbox, float(last)))
        if not any(now - last >= self.config.interval for _inbox, last in windows):
            return

        findings = {inbox.stream.noun: self._stream_problems(inbox, last, now) for inbox, last in windows}
        if any(findings.values()):
            self.send(format_daily_check(findings))
        else:
            _logger.info("daily check: no problems in %s", ", ".join(findings))
        for inbox, _last in windows:
            inbox.set_status(LAST_CHECK_STATUS_KEY, now, now)

    def _stream_problems(self, inbox: EventInbox, since: float, now: float) -> list[str]:
        """Return one stream's problems; a check that fails is itself a problem, since silence means healthy."""
        try:
            report = build_report(inbox, (now - since) / 3600, now)
            return report_problems(report, self.transport, self.config)
        except Exception as exc:  # noqa: BLE001 - one stream's failure must not hide the others
            _logger.exception("daily check of %s failed", inbox.stream.name)
            return [f"check failed: {type(exc).__name__}: {str(exc)[:_MAX_ERROR_CHARS]}"]

    async def run(self) -> None:
        """Poll until cancelled, off the event loop so neither SQLite nor Telegram delays ingestion."""
        while True:
            try:
                await asyncio.to_thread(self.check)
            except Exception:  # noqa: BLE001 - retried on the next poll
                _logger.warning("daily check failed; retrying in %.0fs", self.config.poll_seconds, exc_info=True)
            await asyncio.sleep(self.config.poll_seconds)
