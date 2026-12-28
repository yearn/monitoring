"""Lasting HIGH alerts repeat every 24 hours and CRITICAL alerts every 6."""

import importlib
from collections.abc import Callable
from decimal import Decimal
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from protocols.infinifi import escrow, junior, liquidity, losses, redemption_path
from protocols.lido.steth.quotes import CROSS_CHECK_SIZE, CURVE, EXIT_SIZE, UNISWAP, WEI_PER_ETH, Quotes
from protocols.unibtc import main as unibtc
from tests.test_3jane import load_3jane_module
from tests.test_unibtc import make_state
from utils import alert_reminder
from utils.alert import Alert, AlertSeverity

HOUR = 3600
START = 1_800_000_000
KEY = "test_breach"

Run = Callable[[int], None]


class Harness:
    """A movable clock and every alert sent, over the real per-test SQLite cache."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.now = START
        self.delivered = True
        self.sent: list[tuple[int, Alert]] = []
        monkeypatch.setattr("time.time", lambda: self.now)
        self.capture(alert_reminder)

    def send(self, alert: Alert) -> bool:
        if self.delivered:
            self.sent.append(((self.now - START) // HOUR, alert))
        return self.delivered

    def capture(self, module: ModuleType | str) -> None:
        target = importlib.import_module(module) if isinstance(module, str) else module
        self.monkeypatch.setattr(target, "send_alert", self.send)

    def run_hourly(self, run: Run, hours: int = 26, step: int = HOUR) -> None:
        for tick in range(0, hours * HOUR, step):
            self.now = START + tick
            run(self.now)

    @property
    def hours(self) -> list[int]:
        return [hour for hour, _ in self.sent]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


def _three_jane(check: str, *args: object) -> Callable[[Harness], Run]:
    def build(harness: Harness) -> Run:
        module = load_3jane_module()
        harness.capture(module)
        return lambda _now: getattr(module, check)(*args)

    return build


def _latch(module_name: str) -> Callable[[Harness], Run]:
    def build(harness: Harness) -> Run:
        harness.capture(module_name)
        module = importlib.import_module(module_name)
        return lambda _now: module.send_breach_alert_once(KEY, "breach")

    return build


def _coverage(amount: str, free: str) -> Callable[[Harness], Run]:
    def build(harness: Harness) -> Run:
        harness.capture(liquidity)
        snapshot = liquidity.LiquidSnapshot(Decimal(amount), Decimal(free), Decimal(100_000_000), 1)
        return lambda now: liquidity.check_liquid_coverage(snapshot, now)

    return build


def _thin_tvl(harness: Harness) -> Run:
    """4% of TVL, already seen below 5% for over seven days; free-iUSD coverage is healthy."""
    run = _coverage("4000000", "10000000")(harness)
    for key, value in ((liquidity._TVL_SINCE_KEY, START - 8 * 24 * HOUR), (liquidity._TVL_SEEN_KEY, START - HOUR)):
        liquidity.write_last_value_with_timestamp_to_file(liquidity.cache_filename, key, value)
    return run


def _redemption_pause(harness: Harness) -> Run:
    harness.capture(redemption_path)
    path = redemption_path.RedemptionPath(hook="0xhook", farms=(), hook_paused=True)
    return lambda _now: redemption_path.check_redemption_path(path, 1)


def _oracle(harness: Harness) -> Run:
    harness.capture(losses)
    return lambda _now: losses.check_oracle_price(losses.WAD - 1, 1)


def _wave(harness: Harness) -> Run:
    harness.capture("protocols.infinifi.common")
    harness.monkeypatch.setattr(junior, "wave_amount", lambda _starts, _now: 20 * 10**18)
    return lambda now: junior.check_flights([], [], 100 * 10**18, now)


def _cap_backing(harness: Harness) -> Run:
    harness.capture("protocols.cap.status")
    status = importlib.import_module("protocols.cap.status")
    return lambda _now: status.check_stcusd_backing(status.StcUsdState(1, 2, 0, 1))


def _lido(harness: Harness) -> Run:
    harness.capture("protocols.lido.steth.main")
    lido = importlib.import_module("protocols.lido.steth.main")
    quotes: Quotes = {(CURVE, EXIT_SIZE): EXIT_SIZE * WEI_PER_ETH * 98 // 100}
    quotes["second venue", EXIT_SIZE] = EXIT_SIZE * WEI_PER_ETH * 98 // 100
    for venue in (CURVE, UNISWAP):
        quotes[venue, CROSS_CHECK_SIZE] = CROSS_CHECK_SIZE * WEI_PER_ETH
    return lambda _now: lido.update_alert_state(quotes, 1, 50)


def _unibtc(check: str, *args: object) -> Callable[[Harness], Run]:
    def build(harness: Harness) -> Run:
        harness.capture(unibtc)
        harness.capture("utils.breach")
        return lambda _now: getattr(unibtc, check)(*args)

    return build


HIGH_CHECKS = {
    "3jane-withdrawable": _three_jane("check_withdraw_limit", 0),
    "3jane-protection": _three_jane("check_usd3_oc", 4.0, 100.0),
    "usdai-invariant": _latch("protocols.usdai.main"),
    "infinifi-breach": _latch("protocols.infinifi.main"),
    "infinifi-coverage": _coverage("6000000", "100000000"),
    "infinifi-tvl": _thin_tvl,
    "infinifi-redemption-pause": _redemption_pause,
    "infinifi-wave": _wave,
    "lido-exit": _lido,
    "unibtc-paused": _unibtc("check_paused", make_state(vault_paused=True)),
    "unibtc-peg": _unibtc("check_peg", Decimal("0.98")),
}
CRITICAL_CHECKS = {
    "3jane-protection": _three_jane("check_usd3_oc", 1.0, 100.0),
    "3jane-shutdown": _three_jane("check_vault_shutdown", True, False),
    "3jane-paused": _three_jane("check_protocol_paused", True),
    "infinifi-oracle": _oracle,
    "cap-backing": _cap_backing,
    "unibtc-feeder-zero": _unibtc("check_feeder_zero", make_state(feeder_supply=0)),
    "unibtc-peg": _unibtc("check_peg", Decimal("0.96")),
}


@pytest.mark.parametrize("build", HIGH_CHECKS.values(), ids=HIGH_CHECKS.keys())
def test_lasting_high_alert_repeats_daily(harness: Harness, build: Callable[[Harness], Run]) -> None:
    harness.run_hourly(build(harness), hours=50)

    assert harness.hours == [0, 24, 48]
    assert all(alert.severity is AlertSeverity.HIGH for _, alert in harness.sent)
    assert alert_reminder.REMINDER_PREFIX not in harness.sent[0][1].message
    assert all(alert_reminder.REMINDER_PREFIX in alert.message for _, alert in harness.sent[1:])
    assert not any(alert.dispatch for _, alert in harness.sent[1:])


@pytest.mark.parametrize("build", CRITICAL_CHECKS.values(), ids=CRITICAL_CHECKS.keys())
def test_lasting_critical_alert_repeats_every_six_hours(harness: Harness, build: Callable[[Harness], Run]) -> None:
    harness.run_hourly(build(harness), hours=14)

    assert harness.hours == [0, 6, 12]
    assert all(alert.severity is AlertSeverity.CRITICAL for _, alert in harness.sent)
    assert harness.sent[0][1].dispatch
    assert not any(alert.dispatch for _, alert in harness.sent[1:])


def test_infinifi_critical_coverage_reminds_without_a_second_high_alert(harness: Harness) -> None:
    """Coverage under 3% also breaches the 8% line; only CRITICAL repeats."""
    run = _coverage("1000000", "100000000")(harness)
    harness.monkeypatch.setattr(liquidity, "TVL_RATIO_DURATION_SECONDS", 365 * 24 * HOUR)

    harness.run_hourly(run, hours=26)

    assert harness.hours == [0, 6, 12, 18, 24]
    assert {alert.severity for _, alert in harness.sent} == {AlertSeverity.CRITICAL}


def test_unibtc_underfunded_redemptions_remind_after_debt_stops_growing(harness: Harness) -> None:
    harness.capture(unibtc)

    def run(now: int) -> None:
        debt = 100_000_000 + min(now - START, 30 * HOUR)
        unibtc.check_redemptions_underfunded(
            make_state(block_timestamp=now, wbtc_total_debts=debt, vault_wbtc_balance=1)
        )

    harness.run_hourly(run, hours=51)

    assert harness.hours == [25, 49]
    assert "and is growing" in harness.sent[0][1].message
    assert "and is growing" not in harness.sent[1][1].message


def test_issuer_price_gap_reminds_on_every_daily_run_despite_jitter(harness: Harness) -> None:
    """A daily job that starts a few seconds early must not slip to every second day."""
    harness.capture(escrow)
    functions = MagicMock()
    functions.assetToken.return_value.call.return_value = escrow.ISSUER_CHECKS[1].token
    functions.decimals.return_value.call.return_value = 6
    functions.totalAssets.return_value.call.return_value = 2_000_000 * 10**6
    functions.balanceOf.return_value.call.return_value = 1_000_000 * 10**6
    client = MagicMock()
    client.get_contract.return_value.functions = functions
    harness.monkeypatch.setattr(escrow, "ISSUER_CHECKS", escrow.ISSUER_CHECKS[1:2])
    harness.monkeypatch.setattr(escrow, "feed_price", lambda *_args: Decimal(1))

    harness.run_hourly(lambda _now: escrow.check_issuer_prices(client, 1), hours=72, step=24 * HOUR - 20)

    assert len(harness.sent) == 4  # days 0 to 3, each 20 seconds early


def test_recovery_restarts_with_a_new_dispatching_alert(harness: Harness) -> None:
    module = load_3jane_module()
    harness.capture(module)

    for paused in (True, False, True):
        harness.now += HOUR
        module.check_protocol_paused(paused)

    assert [alert.dispatch for _, alert in harness.sent] == [True, True]


@pytest.mark.parametrize("severity", [AlertSeverity.LOW, AlertSeverity.MEDIUM])
def test_low_and_medium_never_repeat(harness: Harness, severity: AlertSeverity) -> None:
    assert alert_reminder.remind_if_due(KEY, Alert(severity, "still breached", "test")) is False
    assert harness.sent == []


def test_alert_latched_before_the_rule_existed_reminds_at_once(harness: Harness) -> None:
    """A withdrawable alert latched as MEDIUM by the previous version is repeated as HIGH."""
    module = load_3jane_module()
    harness.capture(module)
    module.set_fresh_cache_value(module.CACHE_KEY_WITHDRAW_LIMIT_ALERTED, 0)

    harness.run_hourly(lambda _now: module.check_withdraw_limit(0), hours=3)

    assert harness.hours == [0]
    assert harness.sent[0][1].severity is AlertSeverity.HIGH


def test_failed_reminder_retries_and_does_not_expire_the_latch(harness: Harness) -> None:
    """A long Telegram outage must not turn a reminder into a new, dispatching breach."""
    module = load_3jane_module()
    harness.capture(module)

    def failing_send(_alert: Alert) -> bool:
        raise RuntimeError("telegram down")

    def run(now: int) -> None:
        down = 6 * HOUR <= now - START < 11 * HOUR
        harness.monkeypatch.setattr(alert_reminder, "send_alert", failing_send if down else harness.send)
        module.check_protocol_paused(True)

    harness.run_hourly(run, hours=13)

    assert harness.hours == [0, 11]
    assert [alert.dispatch for _, alert in harness.sent] == [True, False]


def test_skipped_reminder_stays_due(harness: Harness) -> None:
    alert = Alert(AlertSeverity.HIGH, "still breached", "test")
    harness.delivered = False
    assert alert_reminder.remind_if_due(KEY, alert) is False

    harness.delivered = True
    assert alert_reminder.remind_if_due(KEY, alert) is True
    assert alert_reminder.remind_if_due(KEY, alert) is False
