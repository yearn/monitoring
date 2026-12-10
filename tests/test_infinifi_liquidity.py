from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest

from protocols.infinifi import liquidity, redemptions
from protocols.infinifi import main as infinifi
from protocols.infinifi.liquidity import LiquidSnapshot, check_liquid_coverage
from utils.alert import AlertSeverity
from utils.cache import HOURLY_CACHE_STALE_AFTER_SECONDS

DAY = 24 * 60 * 60


def _snapshot(
    liquidity_usd: str, free_supply: str = "50000000", tvl: str = "100000000", block: int = 1
) -> LiquidSnapshot:
    return LiquidSnapshot(Decimal(liquidity_usd), Decimal(free_supply), Decimal(tvl), block)


@pytest.fixture
def reserve_state(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"values": {}, "stale": False, "alerts": [], "errors": []}

    def fresh(_filename: str, key: str, _age: int) -> int:
        return 0 if state["stale"] else int(state["values"].get(key, 0))

    def last(_filename: str, key: str) -> object:
        return state["values"].get(key, 0)

    def write(_filename: str, key: str, value: object) -> None:
        state["values"][key] = value

    for module in (infinifi, liquidity, redemptions):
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
        lambda: {"code": "OK", "data": {"stats": {"asset": asset_stats}}},
    )
    if isinstance(snapshot, Exception):

        def fail(_client: object, _block: int) -> LiquidSnapshot:
            raise snapshot

        monkeypatch.setattr(infinifi, "fetch_liquid_snapshot", fail)
    else:
        chosen = snapshot or _snapshot("20000000", "80000000", "100000000", 23_456_789)
        monkeypatch.setattr(infinifi, "fetch_liquid_snapshot", lambda _client, _block: chosen)
    fetch_queue = MagicMock(return_value=queue or redemptions.RedemptionQueue(0, 0, 0, 6, 0))
    if isinstance(queue, Exception):
        fetch_queue.side_effect = queue
    monkeypatch.setattr(infinifi, "fetch_redemption_queue", fetch_queue)
    infinifi.main()
    return client


def test_coverage_below_ten_percent_alerts_once(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("4000000"))
    check_liquid_coverage(_snapshot("4000000"))

    assert len(reserve_state["alerts"]) == 1
    alert = reserve_state["alerts"][0]
    assert alert.severity == AlertSeverity.HIGH
    assert alert.dispatch is True
    assert "below 10%" in alert.message
    assert "Liquidity: $4,000,000.00" in alert.message
    assert "Free iUSD: $50,000,000.00" in alert.message


def test_skipped_coverage_alert_is_sent_again(reserve_state: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(liquidity, "send_alert", lambda _alert: False)
    check_liquid_coverage(_snapshot("4000000"))
    assert reserve_state["values"][liquidity._COVERAGE_KEY] == 0

    monkeypatch.setattr(liquidity, "send_alert", lambda alert: reserve_state["alerts"].append(alert) or True)
    check_liquid_coverage(_snapshot("4000000"))
    assert len(reserve_state["alerts"]) == 1
    assert reserve_state["values"][liquidity._COVERAGE_KEY] == 1


def test_coverage_at_ten_percent_is_quiet(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("5000000"))
    assert reserve_state["alerts"] == []


def test_coverage_recovery_and_monitoring_gap_rearm(reserve_state: dict[str, Any]) -> None:
    check_liquid_coverage(_snapshot("4000000"))
    check_liquid_coverage(_snapshot("6000000"))
    check_liquid_coverage(_snapshot("4000000"))
    assert len(reserve_state["alerts"]) == 2

    reserve_state["stale"] = True
    check_liquid_coverage(_snapshot("4000000"))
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
    assert [alert.severity for alert in alerts] == [AlertSeverity.HIGH, AlertSeverity.MEDIUM, AlertSeverity.HIGH]
    assert "below 10%" in alerts[0].message
    assert "unbounded (no withdrawable liquidity)" in alerts[2].message


def test_main_zero_liquidity_without_pending_redemptions_clears_pressure(
    monkeypatch: pytest.MonkeyPatch, reserve_state: dict[str, Any]
) -> None:
    run_main(
        monkeypatch,
        {"pendingRedemptionsAssetNormalized": 0},
        snapshot=_snapshot("0", "80000000", "100000000"),
    )

    assert [alert.severity for alert in reserve_state["alerts"]] == [AlertSeverity.HIGH]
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
