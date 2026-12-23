"""Decides when to post subscriber events and operational diagnostics.

The worker calls these hooks at the points where things happen; this class turns
them into deduplicated notices on a ``Notifier``:

- new events at first sighting, when enabled for the stream (bursts are summarized or suppressed per stream);
- HTTP finding events first while the WebSocket was connected (a WS miss);
- changed, removed, or restored rows (reorgs);
- WebSocket down for longer than a threshold, and its recovery;
- a chain's indexed head stalling, and recovering;
- HTTP reconciliation failing several cycles in a row, and recovering;
- a daily report summary.

New events and changed rows go to the event notifier, which is the errors chat
unless a subscriber event group is configured. WebSocket outages, stalled heads,
and reconcile failure streaks are indexer problems and go to the health notifier,
which is the errors chat unless the Envio chat is configured. WS misses and the
daily summary always go to the errors chat.

Hooks that read the inbox run their queries in a thread; posting never blocks.
"""

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from utils.subscriber import messages
from utils.subscriber.inbox import EventInbox
from utils.subscriber.notifier import Notifier
from utils.subscriber.reconcile import ReconcileReport
from utils.subscriber.report import build_report

SUMMARY_STATUS_KEY = "last_summary_at"
# When notices were first enabled on this inbox. Events from blocks before it are
# history (startup snapshot, backfill, enabling notices on an existing pilot) and
# are never announced; events after it are, even if first seen after a restart.
BASELINE_STATUS_KEY = "notices_baseline_at"


@dataclass(frozen=True)
class NoticeConfig:
    """Thresholds for pilot notices."""

    # Above this many new events, summarize or suppress the batch according to the stream.
    max_event_notices: int = 10
    ws_down_seconds: float = 300.0
    reconcile_failures: int = 3
    summary_interval: float = 86_400.0


def _chain_of(event_id: str) -> int:
    """Return the chain id prefix of an Envio event id."""
    return int(event_id.split("_", 1)[0])


class PilotNotices:
    """Notice state and policy for one stream's worker run."""

    def __init__(
        self,
        notifier: Notifier,
        inbox: EventInbox,
        labels: Mapping[tuple[str, int], Any],
        config: NoticeConfig = NoticeConfig(),
        now: Callable[[], float] = time.time,
        *,
        event_notifier: Notifier | None = None,
        health_notifier: Notifier | None = None,
    ) -> None:
        self.notifier = notifier
        self.event_notifier = event_notifier or notifier
        self.health_notifier = health_notifier or notifier
        self.inbox = inbox
        self.stream = inbox.stream
        self.labels = labels
        self.config = config
        self.ws_down_since: float | None = None
        self.ws_last_error: str | None = None
        self.ws_down_notified = False
        self.reconcile_failures = 0
        self.reconcile_failure_notified = False
        self.now = now
        self.baseline: float | None = None

    def notifiers(self) -> list[tuple[str, Notifier]]:
        """Return each distinct notifier once, with the name of the task that drains it."""
        named = (
            ("notifier", self.notifier),
            ("event_notifier", self.event_notifier),
            ("health_notifier", self.health_notifier),
        )
        distinct: list[tuple[str, Notifier]] = []
        for name, notifier in named:
            if all(notifier is not seen for _name, seen in distinct):
                distinct.append((name, notifier))
        return distinct

    # ── events ────────────────────────────────────────────────────────

    async def start(self) -> float:
        """Load the notice baseline, recording it on the first run with notices enabled."""
        if self.baseline is None:
            status = await asyncio.to_thread(self.inbox.status)
            stored = status.get(BASELINE_STATUS_KEY, (None, 0.0))[0]
            if stored is None:
                stored = self.now()
                await asyncio.to_thread(self.inbox.set_status, BASELINE_STATUS_KEY, stored, stored)
            self.baseline = float(stored)
        return self.baseline

    async def _announceable(self, event_ids: list[str] | tuple[str, ...]) -> list[str]:
        """Return the ids whose block is at or after the baseline, in order."""
        if not event_ids:
            return []
        baseline = await self.start()
        rows = await asyncio.to_thread(self.inbox.get_events, event_ids)
        # Block timestamps are whole seconds; a block in the baseline's own second counts.
        return [row["event_id"] for row in rows if row["block_timestamp"] >= int(baseline)]

    async def new_events(self, source: str, event_ids: list[str] | tuple[str, ...]) -> None:
        """Post first-seen notices when enabled, following the stream's burst policy.

        Events from blocks before the baseline are skipped: the first snapshot of a
        fresh pilot holds the newest historical events, which are not news.
        """
        if not self.stream.announce_new_events:
            return
        event_ids = await self._announceable(event_ids)
        if not event_ids:
            return
        if len(event_ids) > self.config.max_event_notices:
            if not self.stream.summarize_event_bursts:
                return
            by_chain: dict[int, list[str]] = {}
            for event_id in event_ids:
                by_chain.setdefault(_chain_of(event_id), []).append(event_id)
            for chain_id, ids in sorted(by_chain.items()):
                self.event_notifier.post(messages.format_event_burst(chain_id, source, ids, self.stream))
            return
        for row in await asyncio.to_thread(self.inbox.get_events, event_ids):
            self.event_notifier.post(messages.format_new_event(row, self.labels, self.stream))

    def snapshot_changes(self, changed_ids: list[str] | tuple[str, ...]) -> None:
        """Post one notice per chain for rows a WebSocket snapshot showed changed or restored.

        Changes go to the event notifier even for streams that suppress
        first-seen notices.
        """
        by_chain: dict[int, int] = {}
        for event_id in changed_ids:
            by_chain[_chain_of(event_id)] = by_chain.get(_chain_of(event_id), 0) + 1
        for chain_id, count in sorted(by_chain.items()):
            self.event_notifier.post(
                messages.format_changes(chain_id, "ws", changed=count, restored=0, removed=0, stream=self.stream)
            )

    async def reconcile(self, report: ReconcileReport, ws_expected: bool) -> None:
        """Post notices for one reconcile cycle: new events, WS misses, reorgs, failure streaks."""
        for chain in report.chains:
            if chain.initialized:
                continue  # first run or backfill: history, not news
            if chain.new_ids:
                await self.new_events("http", chain.new_ids)
                missed = await self._announceable(chain.new_ids)
                if ws_expected and missed:
                    self.notifier.post(messages.format_ws_miss(chain.chain_id, missed))
            if chain.changed or chain.restored or chain.removed:
                self.event_notifier.post(
                    messages.format_changes(
                        chain.chain_id, "http", chain.changed, chain.restored, chain.removed, self.stream
                    )
                )

        if report.ok:
            if self.reconcile_failure_notified:
                self.health_notifier.post(messages.format_reconcile_recovered(self.reconcile_failures))
            self.reconcile_failures = 0
            self.reconcile_failure_notified = False
            return
        self.reconcile_failures += 1
        if self.reconcile_failures >= self.config.reconcile_failures and not self.reconcile_failure_notified:
            error = report.error or "; ".join(f"chain {c.chain_id}: {c.error}" for c in report.chains if c.error)
            self.health_notifier.post(messages.format_reconcile_failing(self.reconcile_failures, error))
            self.reconcile_failure_notified = True

    # ── WebSocket ─────────────────────────────────────────────────────

    def ws_disconnected(self, now: float, error: str | None) -> None:
        """Start (or continue) an outage."""
        if self.ws_down_since is None:
            self.ws_down_since = now
        self.ws_last_error = error

    def ws_connected(self, now: float) -> None:
        """End an outage; post the recovery if its start was announced."""
        if self.ws_down_notified and self.ws_down_since is not None:
            self.health_notifier.post(messages.format_ws_up(now - self.ws_down_since))
        self.ws_down_since = None
        self.ws_down_notified = False

    def check_ws(self, now: float) -> None:
        """Announce an outage once it outlasts the threshold."""
        if self.ws_down_since is None or self.ws_down_notified:
            return
        if now - self.ws_down_since >= self.config.ws_down_seconds:
            self.health_notifier.post(messages.format_ws_down(now - self.ws_down_since, self.ws_last_error))
            self.ws_down_notified = True

    # ── heartbeat ─────────────────────────────────────────────────────

    def stall_changed(self, chain_id: int, stalled: bool, head: int, age: float) -> None:
        """Announce a chain's indexed head stalling or advancing again."""
        if stalled:
            self.health_notifier.post(messages.format_stalled(chain_id, head, age))
        else:
            self.health_notifier.post(messages.format_unstalled(chain_id))

    async def maybe_daily_summary(self, now: float) -> None:
        """Post the report summary once per ``summary_interval``, surviving restarts."""
        status = await asyncio.to_thread(self.inbox.status)
        last = status.get(SUMMARY_STATUS_KEY, (None, 0.0))[0]
        if last is None:
            # First run: schedule the first summary one interval from now.
            await asyncio.to_thread(self.inbox.set_status, SUMMARY_STATUS_KEY, now, now)
            return
        if now - float(last) < self.config.summary_interval:
            return
        report = await asyncio.to_thread(build_report, self.inbox, self.config.summary_interval / 3600, now)
        self.notifier.post(messages.format_daily_summary(report, self.stream))
        await asyncio.to_thread(self.inbox.set_status, SUMMARY_STATUS_KEY, now, now)
