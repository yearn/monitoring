"""Tests for the f(x) Protocol monitor."""

from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from protocols.fx import main, state
from utils import alert_reminder, breach
from utils.alert import Alert, AlertSeverity
from utils.runner import CheckFailuresError

LOW, HIGH, CRITICAL = AlertSeverity.LOW, AlertSeverity.HIGH, AlertSeverity.CRITICAL
D = Decimal
PAUSES = {pause.name: pause for pause in state.PAUSES}


class Harness:
    """In-memory cache, clock and Telegram for the monitor."""

    def __init__(self) -> None:
        self.cache: dict[str, str] = {}
        self.sent: list[Alert] = []
        self.now = 1_800_000_000
        self.deliver = True

    def read(self, _filename: str, key: str) -> str | int:
        return self.cache.get(key, 0)

    def write(self, _filename: str, key: str, value: Any) -> None:
        self.cache[key] = str(value)

    def send(self, alert: Alert) -> bool:
        if self.deliver:
            self.sent.append(alert)
        return self.deliver

    def severities(self) -> list[AlertSeverity]:
        """Return and clear the severities sent so far."""
        result = [alert.severity for alert in self.sent]
        self.sent.clear()
        return result


@pytest.fixture
def fx(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    harness = Harness()
    for module in (main, breach, alert_reminder):
        monkeypatch.setattr(module, "get_last_value_for_key_from_file", harness.read)
        monkeypatch.setattr(module, "write_last_value_to_file", harness.write)
    monkeypatch.setattr(breach, "send_alert", harness.send)
    monkeypatch.setattr(alert_reminder, "send_alert", harness.send)
    clock = SimpleNamespace(time=lambda: harness.now)
    monkeypatch.setattr(main, "time", clock)
    monkeypatch.setattr(alert_reminder, "time", clock)
    yield harness


def healthy() -> state.FxState:
    return state.FxState(
        oracles={pool.address: pool.expected_oracle for pool in state.POOLS},
        paused=(),
        long_pools=(
            state.LongPool(state.WSTETH_POOL, D(4000), D(1500), D(3_500_000)),
            state.LongPool(state.WBTC_POOL, D(200), D(50_000), D(6_000_000)),
        ),
        fxusd_supply=D("9500073.7"),
        legacy_supply=D("73.7"),
        fxsave_rate=1_124_000_000_000_000_000,
        pool_fxusd_share=D("0.2"),
        curve_ema=D("1.0004"),
        curve_usdc=D(3_900_000),
    )


def run_state_checks(current: state.FxState) -> None:
    main.check_oracles(current)
    main.check_supply(current)
    main.check_collateral_ratios(current)
    main.check_pool_mix(current)
    main.check_curve(current)
    main.check_pauses(current)


def test_healthy_state_is_silent(fx: Harness) -> None:
    run_state_checks(healthy())
    assert fx.sent == []


def test_replaced_oracle_alerts_once_per_new_address_and_reminds(fx: Harness) -> None:
    def with_oracle(address: str) -> state.FxState:
        return replace(healthy(), oracles={**healthy().oracles, state.WBTC_POOL.address: address})

    first, second = "0x" + "11" * 20, "0x" + "22" * 20
    main.check_oracles(with_oracle(first))
    assert [alert.severity for alert in fx.sent] == [CRITICAL]
    assert first in fx.sent[0].message and state.WBTC_POOL.expected_oracle in fx.sent[0].message
    main.check_oracles(with_oracle(first))
    assert len(fx.sent) == 1
    main.check_oracles(with_oracle(second))
    assert len(fx.sent) == 2
    fx.now += 6 * 3600
    main.check_oracles(with_oracle(second))
    assert fx.sent[-1].message.startswith(alert_reminder.REMINDER_PREFIX)


def test_oracle_comparison_ignores_address_case(fx: Harness) -> None:
    current = healthy()
    main.check_oracles(replace(current, oracles={key: value.lower() for key, value in current.oracles.items()}))
    assert fx.sent == []


def test_legacy_mint_is_critical_and_not_unexplained(fx: Harness) -> None:
    main.check_supply(replace(healthy(), legacy_supply=D("1073.7"), fxusd_supply=D("9501073.7")))
    assert len(fx.sent) == 1
    assert "Legacy Supply" in fx.sent[0].message
    assert fx.sent[0].severity == CRITICAL


@pytest.mark.parametrize(("extra", "alerts"), [("1", 0), ("1.01", 1), ("-50", 0)])
def test_supply_beyond_debt_is_critical(fx: Harness, extra: str, alerts: int) -> None:
    main.check_supply(replace(healthy(), fxusd_supply=healthy().fxusd_supply + D(extra)))
    assert fx.severities() == [CRITICAL] * alerts


def test_collateral_ratio_escalates_and_holds_until_recovery(fx: Harness) -> None:
    def check(ratio: str) -> list[AlertSeverity]:
        pool = state.LongPool(state.WBTC_POOL, D(ratio), D(1000), D(1000))
        main.check_collateral_ratios(replace(healthy(), long_pools=(pool,)))
        return fx.severities()

    assert check("1.20") == []
    assert check("1.19") == [HIGH]
    assert check("1.21") == []  # still latched: recovery needs 122%
    assert check("1.19") == []
    assert check("1.04") == [CRITICAL]
    assert check("1.30") == []
    assert check("1.19") == [HIGH]


def test_pool_without_debt_has_no_ratio(fx: Harness) -> None:
    pool = state.LongPool(state.WBTC_POOL, D(0), D(1000), D(0))
    main.check_collateral_ratios(replace(healthy(), long_pools=(pool,)))
    assert fx.sent == []


def test_stale_price_fails_the_check_and_keeps_the_latch(fx: Harness) -> None:
    low = state.LongPool(state.WSTETH_POOL, D("1.19"), D(1000), D(1000))
    other = state.LongPool(state.WBTC_POOL, D("1.19"), D(1000), D(1000))
    main.check_collateral_ratios(replace(healthy(), long_pools=(low, other)))
    assert fx.severities() == [HIGH, HIGH]

    # xstETH looks recovered, but from a stale price: it is not judged and stays latched.
    stale = replace(low, collateral=D("1.50"), unusable_feeds=(state.ETH_USD_FEED,))
    with pytest.raises(main.CollateralPriceError, match=state.ETH_USD_FEED):
        main.check_collateral_ratios(replace(healthy(), long_pools=(stale, replace(other, collateral=D("1.04")))))
    assert fx.severities() == [CRITICAL]  # the pool after the stale one is still checked
    assert fx.cache[f"FX_COLLATERAL_RATIO_{state.WSTETH_POOL.address.lower()}"] == "HIGH|"


def test_breach_keeps_reminding_while_its_price_is_unusable(fx: Harness) -> None:
    low = state.LongPool(state.WSTETH_POOL, D("1.00"), D(1000), D(1000))
    main.check_collateral_ratios(replace(healthy(), long_pools=(low,)))
    assert fx.severities() == [CRITICAL]
    unusable = replace(healthy(), long_pools=(replace(low, unusable_feeds=(state.ETH_USD_FEED,)),))
    for _ in range(12):
        fx.now += 3600
        with pytest.raises(main.CollateralPriceError, match="ETH/USD"):
            main.check_collateral_ratios(unusable)
    assert "Ratio Unknown" in fx.sent[0].message
    assert fx.severities() == [CRITICAL, CRITICAL]


def test_unusable_price_without_a_breach_only_fails_the_check(fx: Harness) -> None:
    pool = replace(healthy().long_pools[0], unusable_feeds=(state.ETH_USD_FEED,))
    with pytest.raises(main.CollateralPriceError):
        main.check_collateral_ratios(replace(healthy(), long_pools=(pool,)))
    assert fx.sent == []


def test_pool_mix_levels_and_hysteresis(fx: Harness) -> None:
    def check(share: str) -> list[AlertSeverity]:
        main.check_pool_mix(replace(healthy(), pool_fxusd_share=D(share)))
        return fx.severities()

    assert check("0.90") == []
    assert check("0.91") == [LOW]
    assert check("0.96") == [HIGH]
    assert check("0.985") == [CRITICAL]
    assert check("0.975") == []  # still CRITICAL: recovery needs 97%
    assert check("0.985") == []
    assert check("0.96") == []  # back to HIGH, no new alert
    assert check("0.985") == [CRITICAL]
    assert check("0.50") == []
    assert check("0.96") == [HIGH]


@pytest.mark.parametrize(("share", "reminders"), [("0.92", 0), ("0.96", 2), ("0.99", 8)])
def test_pool_mix_hourly_runs_only_remind(fx: Harness, share: str, reminders: int) -> None:
    breached = replace(healthy(), pool_fxusd_share=D(share))
    for _ in range(49):  # two days of hourly runs
        main.check_pool_mix(breached)
        fx.now += 3600
    assert len(fx.sent) == 1 + reminders
    assert all(alert.message.startswith(alert_reminder.REMINDER_PREFIX) for alert in fx.sent[1:])


def test_curve_checks(fx: Harness) -> None:
    main.check_curve(replace(healthy(), curve_ema=D("0.9949")))
    assert fx.severities() == [HIGH]
    main.check_curve(replace(healthy(), curve_ema=D("1.0051"), curve_usdc=D(1_999_999)))
    assert fx.severities() == [HIGH]  # the EMA breach is latched, the USDC one is new


def test_new_pause_alerts_again(fx: Harness) -> None:
    main.check_pauses(replace(healthy(), paused=(PAUSES["PoolManager"],)))
    main.check_pauses(replace(healthy(), paused=(PAUSES["PoolManager"],)))
    main.check_pauses(replace(healthy(), paused=(PAUSES["xWBTC borrowing"], PAUSES["PoolManager"])))
    assert fx.severities() == [CRITICAL, CRITICAL]


def test_pause_alert_names_only_what_is_paused(fx: Harness) -> None:
    main.check_pauses(replace(healthy(), paused=(PAUSES["stETH short borrowing"], PAUSES["WBTC short borrowing"])))
    steth_short, wbtc_short = state.POOLS[2:]
    assert fx.sent[0].message == (
        "*f(x) Protocol Paused*\n"
        f"- [stETH short borrowing](https://etherscan.io/address/{steth_short.address}): "
        "blocks opening positions and borrowing more\n"
        f"- [WBTC short borrowing](https://etherscan.io/address/{wbtc_short.address}): "
        "blocks opening positions and borrowing more\n"
        "Repaying, closing positions, rebalances and liquidations still work."
    )
    # The key the previous version stored, so a pause it already alerted does not alert again.
    assert fx.cache["FX_PAUSED"] == "HIGH|stETH short borrowing, WBTC short borrowing"


@pytest.mark.parametrize("manager", ["PoolManager", "ShortPoolManager"])
def test_manager_pause_is_critical_because_liquidations_stop(fx: Harness, manager: str) -> None:
    borrowing = PAUSES["xWBTC borrowing"]
    for paused in ((borrowing,), (borrowing, PAUSES[manager]), (borrowing,)):
        main.check_pauses(replace(healthy(), paused=paused))
    assert "actions, including liquidations" in fx.sent[1].message
    assert "still work" not in fx.sent[1].message
    assert fx.severities() == [HIGH, CRITICAL, HIGH]


def test_fxsave_rate_drop_severity(fx: Harness) -> None:
    main.check_fxsave_rate(10**18)
    main.check_fxsave_rate(10**18 + 5)
    assert fx.severities() == []
    main.check_fxsave_rate(10**18)
    assert fx.severities() == [HIGH]
    main.check_fxsave_rate(98 * 10**16)
    assert fx.severities() == [CRITICAL]


def test_fxsave_small_drops_escalate_once_they_add_up(fx: Harness) -> None:
    for rate in (1000, 996, 992, 988, 984):
        main.check_fxsave_rate(rate * 10**15)
    assert fx.severities() == [HIGH, HIGH, CRITICAL, HIGH]


def test_fxsave_failed_delivery_is_retried_at_the_same_severity(fx: Harness) -> None:
    main.check_fxsave_rate(10**18)
    fx.deliver = False
    with pytest.raises(RuntimeError):
        main.check_fxsave_rate(98 * 10**16)
    fx.deliver = True
    main.check_fxsave_rate(98 * 10**16)
    assert fx.severities() == [CRITICAL]


def test_nav_compares_with_the_rolling_24h_high(fx: Harness) -> None:
    def check(nav: str) -> list[AlertSeverity]:
        fx.now += 3600
        main.check_nav(D(nav))
        return fx.severities()

    assert check("1.1380") == []
    assert check("1.1370") == []
    assert check("1.1351") == [HIGH]  # 0.25% below the first sample, 0.17% below the last
    assert len(fx.cache[main.KEY_NAV_SAMPLES].split(";")) <= 25


def test_nav_breach_outlasts_the_window_until_nav_recovers(fx: Harness) -> None:
    def check(nav: str) -> list[AlertSeverity]:
        fx.now += 3600
        main.check_nav(D(nav))
        return fx.severities()

    assert check("1.1380") == []
    assert check("1.1000") == [HIGH]
    for _ in range(23):
        assert check("1.1000") == []
    fx.now += 3600
    main.check_nav(D("1.1000"))  # 24h after the alert: the old high has left the window
    assert fx.sent[0].message.startswith(alert_reminder.REMINDER_PREFIX)
    assert "1.138000" in fx.sent[0].message
    assert fx.severities() == [HIGH]
    for _ in range(30):
        assert check("1.1000") in ([], [HIGH])
    assert fx.cache["FX_FXSAVE_NAV_DROP"] == "HIGH|"
    assert check("1.1379") == []  # recovered: the latch and the stored high clear
    assert fx.cache["FX_FXSAVE_NAV_DROP"] == ""
    assert fx.cache[main.KEY_NAV_BREACH_HIGH] == ""
    assert check("1.1370") == []  # measured from the window again, not from the old high


def test_nav_hovering_at_the_limit_alerts_once(fx: Harness) -> None:
    def check(nav: str) -> list[AlertSeverity]:
        fx.now += 3600
        main.check_nav(D(nav))
        return fx.severities()

    assert check("1.1380") == []
    assert check("1.1351") == [HIGH]  # 0.255% below the high
    assert check("1.1353") == []  # 0.237%: under the limit but not recovered by the margin
    assert check("1.1351") == []
    assert check("1.1353") == []
    assert check("1.1360") == []  # 0.176%: recovered
    assert fx.cache["FX_FXSAVE_NAV_DROP"] == ""
    assert check("1.1353") == []  # 0.237% from a clear latch is no breach
    assert check("1.1351") == [HIGH]


def test_nav_failed_delivery_keeps_the_high_past_the_window(fx: Harness) -> None:
    fx.deliver = False
    main.check_nav(D("1.1380"))
    for _ in range(30):
        fx.now += 3600
        with pytest.raises(RuntimeError):
            main.check_nav(D("1.1000"))
    fx.deliver = True
    fx.now += 3600
    main.check_nav(D("1.1000"))
    assert fx.severities() == [HIGH]


def test_undelivered_breach_stays_pending(fx: Harness) -> None:
    breached = replace(healthy(), pool_fxusd_share=D("0.99"))
    fx.deliver = False
    with pytest.raises(RuntimeError):
        main.check_pool_mix(breached)
    fx.deliver = True
    main.check_pool_mix(breached)
    assert fx.severities() == [CRITICAL]


def test_main_runs_remaining_checks_when_nav_reverts(fx: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    def reverted(*_args: object) -> Decimal:
        raise ValueError("stale feed")

    client = SimpleNamespace(eth=SimpleNamespace(block_number=1))
    monkeypatch.setattr(main.ChainManager, "get_client", lambda _chain: client)
    monkeypatch.setattr(main, "load_state", lambda *_args: replace(healthy(), paused=(PAUSES["PoolManager"],)))
    monkeypatch.setattr(main, "load_nav", reverted)
    with pytest.raises(CheckFailuresError, match="fxSAVE NAV .ValueError: stale feed"):
        main.main()
    assert fx.severities() == [CRITICAL]


def test_load_state_decodes_a_batch_at_one_block(monkeypatch: pytest.MonkeyPatch) -> None:
    results: dict[str, Any] = {
        "isBorrowPaused": False,
        "isRedeemPaused": False,
        "paused": False,
        "getPoolInfo": [1, 2, 200 * 10**18, 4, 5_000_000 * 10**18],
        "totalSupply": 10_000_000 * 10**18,
        "legacyTotalSupply": 73 * 10**18,
        "convertToAssets": 11 * 10**17,
        "previewRedeem": [25 * 10**16, 750_000],
        "price_oracle": 10**18,
        "balances": 3_000_000 * 10**6,
    }
    blocks: list[int] = []

    def get_contract(address: str, _abi: list[dict]) -> Any:
        def function(name: str) -> Any:
            def call(*, block_identifier: int) -> Any:
                blocks.append(block_identifier)
                if name == "priceOracle":
                    return next(pool.expected_oracle for pool in state.POOLS if pool.address == address)
                if name == "paused":
                    return address == state.SHORT_POOL_MANAGER
                return results[name]

            return lambda *_args: SimpleNamespace(call=call)

        names = [entry["name"] for entry in state._ABI]
        return SimpleNamespace(functions={name: function(name) for name in names})

    class Batch(list):
        add = list.append

        def __enter__(self) -> "Batch":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    prices = {state.ETH_USD_FEED: D(1500), state.BTC_USD_FEED: D(50_000), state.WBTC_BTC_FEED: D("0.99")}
    block_time = 1_800_000_000
    # ETH/USD is past its 1h heartbeat plus buffer; WBTC/BTC is inside its 24h one.
    ages = {state.ETH_USD_FEED: 4201, state.BTC_USD_FEED: 4200, state.WBTC_BTC_FEED: 80_000}

    answers: dict[str, int] = {}

    def read_feeds(_client: Any, feeds: list[str], block_identifier: int) -> dict[str, Any]:
        return {
            feed: SimpleNamespace(
                price=prices[feed],
                round_data=SimpleNamespace(answer=answers.get(feed, 1), updated_at=block_time - ages[feed]),
            )
            for feed in feeds
        }

    def get_block(block_identifier: int) -> dict[str, int]:
        blocks.append(block_identifier)
        return {"timestamp": block_time}

    monkeypatch.setattr(state, "read_feeds", read_feeds)
    client: Any = SimpleNamespace(
        get_contract=get_contract,
        batch_requests=Batch,
        execute_batch=list,
        eth=SimpleNamespace(get_block=get_block),
    )
    current = state.load_state(client, 123)

    assert set(blocks) == {123}
    assert current.long_pools[0].unusable_feeds == (state.ETH_USD_FEED,)
    assert current.long_pools[1].unusable_feeds == ()
    assert current.paused == (PAUSES["ShortPoolManager"],)
    assert current.oracles == healthy().oracles
    assert current.long_pools[1].collateral_ratio == D(200) * D(49_500) / D(5_000_000)
    assert current.pool_fxusd_share == D("0.25")
    assert current.curve_usdc == D(3_000_000)

    answers[state.BTC_USD_FEED] = 0
    assert state.load_state(client, 123).long_pools[1].unusable_feeds == (state.BTC_USD_FEED,)

    def reverted(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise ValueError("No data present")

    monkeypatch.setattr(state, "read_feeds", reverted)
    unpriced = state.load_state(client, 123)
    assert [pool.unusable_feeds for pool in unpriced.long_pools] == list(state.COLLATERAL_FEEDS.values())
    assert unpriced.oracles == current.oracles  # everything that needs no price is still read
