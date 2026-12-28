from dataclasses import replace
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest

from protocols.infinifi import liquidity, redemption_path, redemptions
from protocols.infinifi import main as infinifi
from protocols.infinifi.liquidity import LiquidSnapshot, check_liquid_coverage
from protocols.infinifi.redemption_path import RedemptionPath
from tests.infinifi_fakes import use_batches
from utils.alert import AlertSeverity
from utils.cache import HOURLY_CACHE_STALE_AFTER_SECONDS

DAY = 24 * 60 * 60
HEALTHY_PATH = RedemptionPath(hook="0xhook", rebalancer="0xrebalancer", farms=())


def _snapshot(
    liquidity_usd: str,
    free_supply: str = "50000000",
    tvl: str = "100000000",
    block: int = 1,
    unpriced: tuple[str, ...] = (),
) -> LiquidSnapshot:
    return LiquidSnapshot(Decimal(liquidity_usd), Decimal(free_supply), Decimal(tvl), block, unpriced)


@pytest.fixture
def reserve_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"values": {}, "stale": False, "alerts": [], "errors": []}

    def fresh(_filename: str, key: str, _age: int) -> int:
        return 0 if state["stale"] else int(state["values"].get(key, 0))

    def last(_filename: str, key: str) -> object:
        return state["values"].get(key, 0)

    def write(_filename: str, key: str, value: object) -> None:
        state["values"][key] = value

    for module in (infinifi, liquidity, redemption_path, redemptions):
        monkeypatch.setattr(module, "get_fresh_last_value_for_key_from_file", fresh, raising=False)
        monkeypatch.setattr(module, "get_last_value_for_key_from_file", last, raising=False)
        monkeypatch.setattr(module, "write_last_value_with_timestamp_to_file", write, raising=False)
        monkeypatch.setattr(module, "send_alert", lambda alert: state["alerts"].append(alert) or True, raising=False)
        monkeypatch.setattr(
            module, "send_error_message", lambda message, _protocol: state["errors"].append(message), raising=False
        )
    return state


def run_main(
    monkeypatch: pytest.MonkeyPatch,
    asset_stats: dict[str, Any],
    onchain_assets: Any = 100_000_000 * 10**18,
    snapshot: LiquidSnapshot | Exception | None = None,
    queue: redemptions.RedemptionQueue | Exception | None = None,
    path: RedemptionPath = HEALTHY_PATH,
    farms: list[dict[str, Any]] | None = None,
) -> MagicMock:
    client = MagicMock()
    client.eth.block_number = 23_456_789
    functions = client.get_contract.return_value.functions
    functions.totalSupply.return_value.call.return_value = 100_000_000 * 10**18
    if isinstance(onchain_assets, Exception):
        functions.totalAssetsValue.return_value.call.side_effect = onchain_assets
    else:
        functions.totalAssetsValue.return_value.call.return_value = onchain_assets
    monkeypatch.setattr(infinifi.ChainManager, "get_client", lambda _chain: client)
    monkeypatch.setattr(
        infinifi,
        "fetch_api_data",
        lambda: {"code": "OK", "data": {"stats": {"asset": asset_stats}, "farms": farms or []}},
    )
    monkeypatch.setattr(infinifi, "fetch_redemption_path", lambda _client, _block: path)
    if isinstance(snapshot, Exception):

        def fail(_client: object, _block: int, _path: object) -> LiquidSnapshot:
            raise snapshot

        monkeypatch.setattr(infinifi, "fetch_liquid_snapshot", fail)
    else:
        chosen = snapshot or _snapshot("20000000", "80000000", "100000000", 23_456_789)
        monkeypatch.setattr(infinifi, "fetch_liquid_snapshot", lambda _client, _block, _path: chosen)
    fetch_queue = MagicMock(return_value=queue or redemptions.RedemptionQueue(0, 0, 0, 6, 0))
    if isinstance(queue, Exception):
        fetch_queue.side_effect = queue
    monkeypatch.setattr(infinifi, "fetch_redemption_queue", fetch_queue)
    infinifi.main()
    return client


def test_coverage_below_eight_percent_alerts_once(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("3900000"))
    check_liquid_coverage(_snapshot("3900000"))

    assert len(reserve_state["alerts"]) == 1
    alert = reserve_state["alerts"][0]
    assert alert.severity == AlertSeverity.HIGH
    assert alert.dispatch is True
    assert alert.dispatch_id
    assert "below 8%" in alert.message
    assert "Liquidity: $3,900,000.00" in alert.message
    assert "Free iUSD: $50,000,000.00" in alert.message


def test_skipped_coverage_alert_is_sent_again(reserve_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list = []

    def send(alert: object) -> bool:
        sent.append(alert)
        return len(sent) > 1

    monkeypatch.setattr(liquidity, "send_alert", send)
    check_liquid_coverage(_snapshot("3900000"))
    assert reserve_state["values"][liquidity._COVERAGE_KEY] == 0
    assert sent[0].dispatch is True and sent[0].dispatch_id

    check_liquid_coverage(_snapshot("3900000"))
    assert len(sent) == 2
    assert sent[1].dispatch_id == sent[0].dispatch_id
    assert reserve_state["values"][liquidity._COVERAGE_KEY] == 1
    assert reserve_state["values"][liquidity._COVERAGE_DISPATCH_KEY] == 0


def test_coverage_at_eight_percent_is_quiet(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("4000000"))
    assert reserve_state["alerts"] == []


def test_critical_line_is_measured_against_free_iusd_not_tvl(reserve_state: dict[str, Any]) -> None:
    # 9% of free iUSD but 2.81% of TVL: neither coverage line is breached.
    check_liquid_coverage(_snapshot("4500000", tvl="160000000"))
    assert reserve_state["alerts"] == []

    # Exactly 3% of free iUSD is still HIGH, not CRITICAL.
    check_liquid_coverage(_snapshot("1500000"))
    # 2.98% of free iUSD is CRITICAL, although it is 4.97% of this TVL.
    check_liquid_coverage(_snapshot("1490000", tvl="30000000"))

    high, critical = reserve_state["alerts"]
    assert high.severity == AlertSeverity.HIGH
    assert critical.severity == AlertSeverity.CRITICAL
    assert critical.dispatch is True and critical.dispatch_id
    assert "2.98% of iUSD outside the locking and unwinding contracts, below 3%." in critical.message


def test_coverage_recovery_and_monitoring_gap_rearm(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("3900000"))
    check_liquid_coverage(_snapshot("6000000"))
    check_liquid_coverage(_snapshot("3900000"))
    assert len(reserve_state["alerts"]) == 2

    reserve_state["stale"] = True
    check_liquid_coverage(_snapshot("3900000"))
    assert len(reserve_state["alerts"]) == 3


def test_zero_free_supply_is_reported_and_skips_coverage(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("1000000", free_supply="0"))
    assert reserve_state["alerts"] == []
    assert reserve_state["errors"] == ["Infinifi free iUSD supply is zero; liquid coverage check skipped"]


def test_seven_day_tvl_line_waits_then_alerts_once_without_dispatch(reserve_state: dict[str, Any]) -> None:
    # 6M / 50M free = 12% coverage, so only the TVL line can fire. 6M / 130M TVL is under 5%.
    snapshot = _snapshot("6000000", tvl="130000000")
    start = 1_700_000_000
    step = 2 * 60 * 60
    now = start
    while now < start + 7 * DAY:
        check_liquid_coverage(snapshot, now=now)
        now += step
    assert reserve_state["alerts"] == []

    check_liquid_coverage(snapshot, now=start + 7 * DAY)
    check_liquid_coverage(snapshot, now=start + 7 * DAY + step)

    assert len(reserve_state["alerts"]) == 1
    alert = reserve_state["alerts"][0]
    assert alert.severity == AlertSeverity.HIGH
    assert alert.dispatch is False
    assert "seven days" in alert.message


def test_skipped_seven_day_alert_retries_with_the_original_streak(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    snapshot = _snapshot("6000000", tvl="130000000")
    start = 1_700_000_000
    now = start + 7 * DAY
    step = 60 * 60
    state = reserve_state["values"]
    state[liquidity._TVL_SINCE_KEY] = start
    state[liquidity._TVL_SEEN_KEY] = now - step
    send = MagicMock(side_effect=[False, True])
    monkeypatch.setattr(liquidity, "send_alert", send)

    check_liquid_coverage(snapshot, now=now)
    assert state.get(liquidity._TVL_BREACH_KEY, 0) == 0
    assert state[liquidity._TVL_SINCE_KEY] == start
    assert state[liquidity._TVL_SEEN_KEY] == now

    check_liquid_coverage(snapshot, now=now + step)
    check_liquid_coverage(snapshot, now=now + 2 * step)
    assert send.call_count == 2
    assert all(not call.args[0].dispatch for call in send.call_args_list)
    assert state[liquidity._TVL_BREACH_KEY] == 1
    assert state[liquidity._TVL_SINCE_KEY] == start


def test_monitoring_gap_restarts_the_seven_day_clock(reserve_state: dict[str, Any]) -> None:
    snapshot = _snapshot("6000000", tvl="130000000")
    start = 1_700_000_000
    check_liquid_coverage(snapshot, now=start)
    gap = start + HOURLY_CACHE_STALE_AFTER_SECONDS + 1
    check_liquid_coverage(snapshot, now=gap)
    check_liquid_coverage(snapshot, now=start + 7 * DAY)

    assert reserve_state["alerts"] == []
    assert reserve_state["values"][liquidity._TVL_SINCE_KEY] == start + 7 * DAY


def test_seven_day_clock_clears_on_recovery(reserve_state: dict[str, Any]) -> None:
    thin = _snapshot("6000000", tvl="130000000")
    start = 1_700_000_000
    check_liquid_coverage(thin, now=start)
    check_liquid_coverage(_snapshot("20000000", tvl="130000000"), now=start + 8 * DAY)
    check_liquid_coverage(thin, now=start + 8 * DAY)
    assert reserve_state["alerts"] == []
    assert reserve_state["values"][liquidity._TVL_SINCE_KEY] == start + 8 * DAY


def test_tvl_ratio_boundary_is_quiet(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("5000000", tvl="100000000"), now=1)
    check_liquid_coverage(_snapshot("5000000", tvl="100000000"), now=1 + 8 * DAY)
    assert reserve_state["alerts"] == []


def test_unpriced_farm_keeps_known_liquidity_and_does_not_dispatch(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    usdc_farm = "0x0000000000000000000000000000000000000001"
    other_farm = "0x0000000000000000000000000000000000000002"
    idle_farm = "0x0000000000000000000000000000000000000003"
    usdc = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    stc = "0x88887bE419578051FF9F4eb6C858A951921D8888"
    ausd = "0x00000000eFE302BEAA2b3e6e1b18d08D69a9012a"

    def contract(address: str, _abi: object) -> MagicMock:
        calls = MagicMock()
        if address == liquidity.FARM_REGISTRY:
            calls.functions.getTypeFarms.return_value.call.return_value = [usdc_farm, other_farm, idle_farm]
        elif address == usdc_farm:
            calls.functions.liquidity.return_value.call.return_value = 1_000_000 * 10**6
            calls.functions.assetToken.return_value.call.return_value = usdc
        elif address == other_farm:
            calls.functions.liquidity.return_value.call.return_value = 5 * 10**24
            calls.functions.assetToken.return_value.call.return_value = stc
        elif address == idle_farm:
            calls.functions.liquidity.return_value.call.return_value = 0
            calls.functions.assetToken.return_value.call.return_value = ausd
        elif address == usdc:
            calls.functions.symbol.return_value.call.return_value = "USDC"
            calls.functions.decimals.return_value.call.return_value = 6
        elif address == stc:
            calls.functions.symbol.return_value.call.return_value = "stcUSD"
        elif address == ausd:
            calls.functions.symbol.return_value.call.return_value = "AUSD"
        elif address == liquidity.IUSD:
            calls.functions.totalSupply.return_value.call.return_value = 50_000_000 * 10**18
            calls.functions.balanceOf.return_value.call.return_value = 0
        elif address == liquidity.ACCOUNTING:
            calls.functions.totalAssetsValue.return_value.call.return_value = 100_000_000 * 10**18
        return calls

    client = MagicMock()
    client.get_contract.side_effect = contract
    use_batches(client)
    snapshot = liquidity.fetch_liquid_snapshot(client, 10, RedemptionPath())

    assert snapshot.liquidity_usd == Decimal(1_000_000)
    assert snapshot.unpriced == (f"stcUSD farm {other_farm} asset {stc}",)
    assert snapshot.coverage == Decimal(1_000_000) / Decimal(50_000_000)

    check_liquid_coverage(snapshot)
    assert reserve_state["alerts"] == []
    assert reserve_state["values"][liquidity._COVERAGE_KEY] == 0
    assert reserve_state["values"][liquidity._CRITICAL_KEY] == 0

    run_main(
        monkeypatch,
        {},
        snapshot=_snapshot("0", "80000000", "100000000", unpriced=snapshot.unpriced),
        queue=redemptions.RedemptionQueue(1, 0, 1, 6, 5_000_000 * 10**6),
    )
    assert not any("Redemption Pressure" in alert.message for alert in reserve_state["alerts"])
    assert not any("below 8%" in alert.message for alert in reserve_state["alerts"])
    assert any("unknown asset" in error for error in reserve_state["errors"])


def test_healthy_lower_bound_clears_an_open_coverage_breach(reserve_state: dict[str, Any]) -> None:
    reserve_state["values"][liquidity._COVERAGE_KEY] = 1
    reserve_state["values"][liquidity._COVERAGE_DISPATCH_KEY] = "stable-coverage"
    check_liquid_coverage(_snapshot("20000000", unpriced=("stcUSD farm 0x1 asset 0x2",)))

    assert reserve_state["alerts"] == []
    assert reserve_state["values"][liquidity._COVERAGE_KEY] == 0
    assert reserve_state["values"][liquidity._COVERAGE_DISPATCH_KEY] == 0


def test_main_reports_a_failed_liquid_snapshot(monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]) -> None:
    run_main(monkeypatch, {"pendingRedemptionsAssetNormalized": 5}, snapshot=RuntimeError("rpc down"))

    assert reserve_state["alerts"] == []
    assert len(reserve_state["errors"]) == 1
    assert "liquid snapshot failed at block 23456789" in reserve_state["errors"][0]
    assert f"{infinifi.PROTOCOL}_redemption_pressure_breach" not in reserve_state["values"]


def test_main_zero_liquidity_alerts_coverage_and_redemption_pressure(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    run_main(
        monkeypatch,
        {"pendingRedemptionsAssetNormalized": 0},
        queue=redemptions.RedemptionQueue(1, 0, 5_000_000 * 10**18, 6, 5_000_000 * 10**6),
        snapshot=_snapshot("0", "80000000", "100000000"),
    )

    alerts = reserve_state["alerts"]
    assert reserve_state["errors"] == []
    assert [alert.severity for alert in alerts] == [AlertSeverity.CRITICAL, AlertSeverity.MEDIUM, AlertSeverity.HIGH]
    assert "contracts, below 3%." in alerts[0].message
    assert "unbounded (no withdrawable liquidity)" in alerts[2].message


def test_main_zero_liquidity_without_pending_redemptions_clears_pressure(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    run_main(
        monkeypatch,
        {"pendingRedemptionsAssetNormalized": 0},
        snapshot=_snapshot("0", "80000000", "100000000"),
    )

    assert [alert.severity for alert in reserve_state["alerts"]] == [AlertSeverity.CRITICAL]
    assert reserve_state["values"][f"{infinifi.PROTOCOL}_redemption_pressure_breach"] == 0


def test_failed_queue_read_does_not_clear_an_open_breach(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    key = f"{infinifi.PROTOCOL}_redemption_pressure_breach"
    reserve_state["values"][key] = 1
    run_main(monkeypatch, {}, snapshot=_snapshot("0", "80000000", "100000000"), queue=RuntimeError("queue unavailable"))

    assert reserve_state["values"][key] == 1
    assert not any("Redemption Pressure" in alert.message for alert in reserve_state["alerts"])


def test_infinifi_backing_uses_same_block_accounting_not_lagging_api_tvl(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    # API TVL lags a mint (99.7M vs 100M supply) but on-chain assets at the same block match supply.
    client = run_main(monkeypatch, {"totalTVLAssetNormalized": 99_700_000})

    functions = client.get_contract.return_value.functions
    functions.totalSupply.return_value.call.assert_called_once_with(block_identifier=23_456_789)
    functions.totalAssetsValue.return_value.call.assert_called_once_with(block_identifier=23_456_789)
    assert reserve_state["alerts"] == []
    assert reserve_state["values"][f"{infinifi.PROTOCOL}_backing_per_iusd_breach"] == 0


def test_skipped_backing_alert_reuses_one_dispatch_id(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    sent: list = []

    def send(alert: object) -> bool:
        sent.append(alert)
        return len(sent) > 1

    monkeypatch.setattr(infinifi, "send_alert", send)
    key = f"{infinifi.PROTOCOL}_backing_per_iusd_breach"
    run_main(monkeypatch, {}, onchain_assets=99_800_000 * 10**18)
    assert reserve_state["values"].get(key, 0) == 0
    assert sent[0].severity == AlertSeverity.CRITICAL
    assert sent[0].dispatch is True and sent[0].dispatch_id

    run_main(monkeypatch, {}, onchain_assets=99_800_000 * 10**18)
    assert sent[1].dispatch_id == sent[0].dispatch_id
    assert reserve_state["values"][key] == 1
    assert reserve_state["values"][f"{key}_dispatch_id"] == 0

    run_main(monkeypatch, {}, onchain_assets=100_000_000 * 10**18)
    assert reserve_state["values"][key] == 0
    assert reserve_state["values"][f"{key}_dispatch_id"] == 0
    assert len(sent) == 2


def test_infinifi_backing_below_threshold_alerts_critical(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    run_main(
        monkeypatch,
        {"totalTVLAssetNormalized": 100_000_000},
        onchain_assets=99_800_000 * 10**18,
    )

    alerts = reserve_state["alerts"]
    assert [alert.severity for alert in alerts] == [AlertSeverity.CRITICAL]
    assert "Backing per iUSD is 0.998000, below 0.999" in alerts[0].message
    assert "Accounting assets: $99,800,000.00" in alerts[0].message
    assert "Block: 23456789" in alerts[0].message


def test_infinifi_backing_skipped_when_accounting_read_fails(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    run_main(
        monkeypatch,
        {"totalTVLAssetNormalized": 100_000_000},
        onchain_assets=RuntimeError("execution reverted"),
    )

    assert reserve_state["alerts"] == []
    assert any("totalAssetsValue() failed at block 23456789" in error for error in reserve_state["errors"])
    assert f"{infinifi.PROTOCOL}_backing_per_iusd_breach" not in reserve_state["values"]


def _unconfirmed(liquidity_usd: str, tvl: str = "100000000") -> LiquidSnapshot:
    return replace(_snapshot(liquidity_usd, tvl=tvl), unconfirmed=("0xfarm",))


def test_healthy_upper_bound_keeps_open_breaches(reserve_state: dict[str, Any]) -> None:
    now = 1_700_000_000
    open_state = {
        liquidity._COVERAGE_KEY: 1,
        liquidity._CRITICAL_KEY: 1,
        liquidity._TVL_SINCE_KEY: now - 8 * DAY,
        liquidity._TVL_SEEN_KEY: now - 3600,
        liquidity._TVL_BREACH_KEY: 1,
    }
    reserve_state["values"].update(open_state)
    check_liquid_coverage(_unconfirmed("20000000"), now=now)

    assert reserve_state["alerts"] == []
    assert reserve_state["values"] == open_state


@pytest.mark.parametrize("amount", ["0", "20000000"])
def test_unknown_farm_list_neither_opens_nor_clears_alerts(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any], amount: str
) -> None:
    pressure = f"{infinifi.PROTOCOL}_redemption_pressure_breach"
    keys = (liquidity._COVERAGE_KEY, liquidity._CRITICAL_KEY, liquidity._TVL_BREACH_KEY, pressure)
    queue = redemptions.RedemptionQueue(0, 0, 0, 6, 5_000_000 * 10**6)
    snapshot = replace(_snapshot(amount), farms_known=False)
    for stored in (0, 1):
        reserve_state["values"].update(dict.fromkeys(keys, stored))
        run_main(monkeypatch, {}, snapshot=snapshot, queue=queue)
        assert [reserve_state["values"][key] for key in keys] == [stored] * 4
    assert reserve_state["alerts"] == []


def test_low_upper_bound_still_alerts_and_does_not_clear_critical(reserve_state: dict[str, Any]) -> None:
    reserve_state["values"][liquidity._CRITICAL_KEY] = 1
    check_liquid_coverage(_unconfirmed("2000000"))  # at most 4% of free iUSD

    (alert,) = reserve_state["alerts"]
    assert alert.severity == AlertSeverity.HIGH and alert.dispatch is True
    assert "redemptions may not reach them" in alert.message and "0xfarm" in alert.message
    assert reserve_state["values"][liquidity._CRITICAL_KEY] == 1

    check_liquid_coverage(_unconfirmed("1000000"))  # at most 2%, already open
    assert len(reserve_state["alerts"]) == 1


@pytest.mark.parametrize(("unconfirmed", "expected"), [((), 0), (("0xfarm",), 1)])
def test_redemption_pressure_clears_only_on_confirmed_liquidity(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any], unconfirmed: tuple[str, ...], expected: int
) -> None:
    key = f"{infinifi.PROTOCOL}_redemption_pressure_breach"
    reserve_state["values"][key] = 1
    run_main(monkeypatch, {}, snapshot=replace(_snapshot("20000000"), unconfirmed=unconfirmed))
    assert reserve_state["values"][key] == expected


def test_main_checks_coverage_after_a_redemption_pause(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    paused = RedemptionPath(hook="0xhook", rebalancer="0xrebalancer", farms=(), hook_paused=True)
    run_main(monkeypatch, {}, snapshot=_snapshot("2000000"), path=paused)

    assert reserve_state["errors"] == []
    pause, coverage = reserve_state["alerts"]
    assert "Redemptions Impaired" in pause.message and pause.dispatch is False
    assert "below 8%" in coverage.message and coverage.dispatch is True


def test_allocation_alerts_state_the_configured_thresholds(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    monkeypatch.setattr(infinifi, "cache_key_is_stale", lambda *_args: False)
    reserve_state["values"][f"{infinifi.PROTOCOL}_farm_ratio_0xa"] = 0.10
    farms = [
        {"address": "0xa", "label": "Moved", "assetsNormalized": 14_000_000},
        {"address": "0xb", "label": "New", "assetsNormalized": 4_000_000},
    ]
    run_main(monkeypatch, {"totalTVLAssetNormalized": 100_000_000}, farms=farms)

    shift, activation = reserve_state["alerts"]
    assert "changed by more than 30% vs previous run:\n- Moved: 10.00% -> 14.00%" in shift.message
    assert "are now above 3% of TVL:\n- New: 4.00%" in activation.message
