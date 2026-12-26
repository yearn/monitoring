"""Tests for the combined daily check over every subscriber stream."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from protocols.morpho.governance_stream import MORPHO_GOVERNANCE_STREAM
from protocols.timelock import event_subscriber
from protocols.timelock.event_stream import TIMELOCK_STREAM
from tests.timelock_subscriber_fakes import TIMELOCK, FakeEnvio, make_event
from utils.subscriber.daily_check import LAST_CHECK_STATUS_KEY, DailyCheck, DailyCheckConfig, report_problems
from utils.subscriber.inbox import SOURCE_HTTP, SOURCE_WS, EventInbox
from utils.subscriber.notices import BASELINE_STATUS_KEY
from utils.subscriber.report import LatencyStats, PilotReport, build_report
from utils.subscriber.worker import Worker, WorkerConfig, run_workers

DAY = 86_400.0
START = 1_700_000_000.0
CONFIG = DailyCheckConfig()


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def timelock(tmp_path: Path) -> EventInbox:
    return EventInbox(TIMELOCK_STREAM, str(tmp_path / "timelock.db"))


@pytest.fixture
def morpho(tmp_path: Path) -> EventInbox:
    return EventInbox(MORPHO_GOVERNANCE_STREAM, str(tmp_path / "morpho.db"))


def _log_cycles(inbox: EventInbox, at: float, total: int, failed: int) -> None:
    for i in range(total):
        inbox.log("reconcile", at + i, 100.0, error="HTTP 429" if i < failed else None, chains=[])


# ── what counts as a problem ───────────────────────────────────────────


def test_normal_day_has_no_problems() -> None:
    # Figures from a healthy day in production: a few reconnects and rate-limited cycles.
    report = PilotReport(
        window_start=0,
        window_end=DAY,
        events=8,
        confirmed_by_http=8,
        seen_by_ws=8,
        seen_by_both=8,
        pending_http=1,
        first_seen_latency=LatencyStats(count=8, p50=3.46, p95=4.98, max=4.98),
        ws_downtime_seconds=6.0,
        reconcile_cycles=1442,
        reconcile_errors=33,
    )
    assert report_problems(report, "both", CONFIG) == []


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"http_only": 2, "confirmed_by_http": 9}, "WebSocket missed 2 of 9 events"),
        ({"ws_only": 1}, "HTTP reconciliation did not return 1 event(s)"),
        ({"first_seen_latency": LatencyStats(count=1, max=720.0)}, "slowest event first seen 12m after its block"),
        ({"ws_downtime_seconds": 301.0}, "subscription down 5m"),
        ({"reconcile_cycles": 100, "reconcile_errors": 6, "last_reconcile_error": "HTTP 429"}, "last error: HTTP 429"),
        ({"changed": 1}, "1 changed, 0 removed, 0 restored"),
        ({"removed": 1}, "0 changed, 1 removed, 0 restored"),
        ({"restored": 1}, "0 changed, 0 removed, 1 restored"),
    ],
)
def test_each_problem_is_reported(fields: dict, expected: str) -> None:
    (problem,) = report_problems(PilotReport(window_start=0, window_end=DAY, **fields), "both", CONFIG)
    assert expected in problem


@pytest.mark.parametrize("transport", ["ws", "http"])
def test_single_transport_is_not_a_miss(transport: str) -> None:
    report = PilotReport(window_start=0, window_end=DAY, http_only=3, ws_only=3)
    assert report_problems(report, transport, CONFIG) == []


def test_http_only_worker_restart_is_a_short_outage(timelock: EventInbox) -> None:
    timelock.log("worker_started", START, transport="http")
    timelock.log("worker_stopped", START + 100)
    timelock.log("worker_started", START + 110, transport="http")
    report = build_report(timelock, hours=24, now=START + DAY)
    assert report.ws_downtime_seconds == 10.0


# ── schedule and delivery ──────────────────────────────────────────────


def test_healthy_streams_send_nothing(timelock: EventInbox, morpho: EventInbox, clock: Clock) -> None:
    sent: list[str] = []
    check = DailyCheck([timelock, morpho], sent.append, "both", now=clock)
    check.check()  # first run only starts the schedule
    event = make_event(1, 10, ts=int(START) + 50)
    timelock.observe([event], SOURCE_WS, START + 53)
    timelock.observe([event], SOURCE_HTTP, START + 70)
    _log_cycles(timelock, START, total=100, failed=2)
    clock.now += DAY
    check.check()
    assert sent == []
    assert timelock.status()[LAST_CHECK_STATUS_KEY][0] == clock.now


def test_one_message_covers_every_stream_once_and_survives_restart(
    timelock: EventInbox, morpho: EventInbox, clock: Clock
) -> None:
    sent: list[str] = []
    DailyCheck([timelock, morpho], sent.append, "both", now=clock).check()
    _log_cycles(morpho, START + 10, total=10, failed=5)
    clock.now += DAY - 1
    DailyCheck([timelock, morpho], sent.append, "both", now=clock).check()
    assert sent == []  # not due yet

    clock.now += 1
    restarted = DailyCheck([timelock, morpho], sent.append, "both", now=clock)
    restarted.check()
    restarted.check()
    assert sent == [
        "⚠️ Daily subscriber check: problems in 1 of 2 streams\n\n"
        "Morpho governance\n"
        "- 5 of 10 reconcile cycles failed (50.0%); last error: HTTP 429\n\n"
        "No problems: Timelock"
    ]


def test_streams_with_different_schedules_join_the_earliest_without_a_gap(
    timelock: EventInbox, morpho: EventInbox, clock: Clock
) -> None:
    """The replaced summaries ran per stream at different times."""
    sent: list[str] = []
    timelock.set_status(LAST_CHECK_STATUS_KEY, START, START)
    morpho.set_status(LAST_CHECK_STATUS_KEY, START + 3_000, START + 3_000)
    _log_cycles(morpho, START + 3_100, total=10, failed=10)
    clock.now = START + DAY
    DailyCheck([timelock, morpho], sent.append, "both", now=clock).check()
    assert len(sent) == 1 and "10 of 10 reconcile cycles failed" in sent[0]
    assert {i.status()[LAST_CHECK_STATUS_KEY][0] for i in (timelock, morpho)} == {clock.now}


def test_window_reaches_back_to_the_last_check(timelock: EventInbox, clock: Clock) -> None:
    """A check delayed by downtime still covers everything since the previous one."""
    sent: list[str] = []
    timelock.set_status(LAST_CHECK_STATUS_KEY, START, START)
    timelock.log("ws_disconnected", START + 60, error="gone")
    timelock.log("ws_connected", START + 1_260)
    clock.now = START + 2 * DAY
    DailyCheck([timelock], sent.append, "both", now=clock).check()
    assert "subscription down 20m in 1 outage(s)" in sent[0]


def _healthy_first_day(inbox: EventInbox, sent: list[str], clock: Clock) -> DailyCheck:
    """Run the first check a day after notices were enabled and leave the clock there."""
    inbox.set_status(BASELINE_STATUS_KEY, START, START)
    inbox.set_status(LAST_CHECK_STATUS_KEY, START, START)
    clock.now += DAY
    check = DailyCheck([inbox], sent.append, "both", now=clock)
    check.check()
    assert sent == []
    return check


def test_event_from_before_a_check_that_arrives_after_it_is_reported(timelock: EventInbox, clock: Clock) -> None:
    sent: list[str] = []
    check = _healthy_first_day(timelock, sent, clock)
    timelock.observe([make_event(1, 10, ts=int(clock.now) - 10)], SOURCE_HTTP, clock.now + 600)
    clock.now += DAY
    check.check()
    assert "slowest event first seen 10m after its block" in sent[0]
    assert "WebSocket missed 1 of 1 events" in sent[0]


def test_history_from_before_the_baseline_is_not_reported(timelock: EventInbox, clock: Clock) -> None:
    """A fresh inbox's first snapshot, or a backfill, holds old events that are not late."""
    sent: list[str] = []
    timelock.set_status(BASELINE_STATUS_KEY, START, START)
    check = DailyCheck([timelock], sent.append, "both", now=clock)
    check.check()
    timelock.observe([make_event(1, 10, ts=int(START) - 9_000)], SOURCE_HTTP, START + 5)
    clock.now += DAY
    check.check()
    assert sent == []


def test_removal_of_an_event_from_an_earlier_window_is_reported(timelock: EventInbox, clock: Clock) -> None:
    sent: list[str] = []
    event = make_event(1, 10, ts=int(START) + 50)
    timelock.observe([event], SOURCE_WS, START + 53)
    timelock.observe([event], SOURCE_HTTP, START + 70)
    check = _healthy_first_day(timelock, sent, clock)
    timelock.mark_missing(1, 1, 20, set(), SOURCE_HTTP, clock.now + 5)
    clock.now += DAY
    check.check()
    assert "0 changed, 1 removed, 0 restored" in sent[0]


def test_failed_send_is_retried(timelock: EventInbox, clock: Clock) -> None:
    sent: list[str] = []
    attempts = 0

    def send(text: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("telegram down")
        sent.append(text)

    timelock.set_status(LAST_CHECK_STATUS_KEY, START, START)
    _log_cycles(timelock, START + 10, total=10, failed=10)
    clock.now += DAY

    async def scenario() -> None:
        check = DailyCheck([timelock], send, "both", DailyCheckConfig(poll_seconds=0.01), now=clock)
        task = asyncio.create_task(check.run())
        while not sent:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), 5))
    assert len(sent) == 1 and attempts == 2


def test_a_check_that_fails_is_reported(timelock: EventInbox, morpho: EventInbox, clock: Clock) -> None:
    sent: list[str] = []
    for inbox in (timelock, morpho):
        inbox.set_status(LAST_CHECK_STATUS_KEY, START, START)
    clock.now += DAY

    def build(inbox: EventInbox, hours: float, now: float) -> PilotReport:
        if inbox is timelock:
            raise ValueError("bad row")
        return build_report(inbox, hours, now)

    with patch("utils.subscriber.daily_check.build_report", build):
        DailyCheck([timelock, morpho], sent.append, "both", now=clock).check()
    assert "- check failed: ValueError: bad row" in sent[0] and "No problems: Morpho governance" in sent[0]


# ── wiring ─────────────────────────────────────────────────────────────


def test_run_workers_runs_the_check_beside_the_workers(timelock: EventInbox) -> None:
    sent: list[str] = []

    async def scenario() -> None:
        envio = FakeEnvio()
        envio.set_head(1, 1)
        worker = Worker(envio.post, None, timelock, {1: {TIMELOCK}}, WorkerConfig(transport="http"))
        timelock.set_status(LAST_CHECK_STATUS_KEY, START, START)
        timelock.log("reconcile", START + 1, 100.0, error="HTTP 429", chains=[])
        check = DailyCheck([timelock], sent.append, "http", now=lambda: START + DAY)
        task = asyncio.create_task(run_workers([worker], daily_check=check))
        while not sent:
            await asyncio.sleep(0.01)
        worker.stop()
        await task

    asyncio.run(asyncio.wait_for(scenario(), 5))
    # The worker's own first cycle may or may not be counted, so match the seeded failure only.
    assert len(sent) == 1 and "last error: HTTP 429" in sent[0]


@pytest.mark.parametrize("notify", ["errors", "none"])
def test_run_command_builds_one_check_for_all_streams_when_notices_are_on(
    notify: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ENVIO_GRAPHQL_URL", "https://envio.example/v1/graphql")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ERRORS", "-1")
    monkeypatch.setattr(
        sys, "argv", ["event_subscriber.py", "--streams", "timelock,infinifi", "run", "--notify", notify]
    )
    calls: list[DailyCheck | None] = []

    async def fake_run_workers(workers: list[Worker], watchdog_interval: float, daily_check: DailyCheck | None) -> None:
        calls.append(daily_check)

    monkeypatch.setattr(event_subscriber, "run_workers", fake_run_workers)
    event_subscriber.main()
    (check,) = calls
    if notify == "none":
        assert check is None
    else:
        assert check is not None
        assert [inbox.stream.name for inbox in check.inboxes] == ["timelock", "infinifi"]
