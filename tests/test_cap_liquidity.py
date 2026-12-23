import time
from dataclasses import dataclass, field
from decimal import localcontext
from types import SimpleNamespace

import pytest

import protocols.cap.liquidity as liquidity
from protocols.cap import common
from utils import alert_reminder, breach
from utils.alert import Alert, AlertSeverity
from utils.multicall import Call, MulticallError
from utils.runner import CheckFailuresError
from utils.telegram import TelegramError

type RpcCall = tuple[str, tuple[object, ...], int | str]

BLOCK = 23_456_789
NOW = 1_800_000_000
DAY = 24 * 60 * 60


@dataclass
class AssetSpec:
    """One reserve asset's mocked RPC values."""

    withdrawable: int
    tvl: int | None
    decimals: int = 18
    symbol: str = "USDC"
    direct_balance: int = 0
    cusd_paused: bool = False
    lender_paused: bool = False
    price_age: int = 60
    backup_age: int | None = 60
    price: int = 10**8
    backup_price: int = 10**8
    staleness: int = 86_400
    has_vault: bool = True
    has_primary: bool = True
    primary_fails: bool = False
    backup_fails: bool = False


@dataclass
class Harness:
    """Captured state from one or more monitor runs."""

    alerts: list[Alert] = field(default_factory=list)
    calls: list[RpcCall] = field(default_factory=list)
    cache: dict[str, str] = field(default_factory=dict)
    # Supply cache rows written with a timestamp: key -> (value, timestamp)
    supply: dict[str, tuple[int, int]] = field(default_factory=dict)
    now: int = NOW
    multicalls: int = 0
    # Severities whose Telegram send raises, to exercise retries.
    failing: set[AlertSeverity] = field(default_factory=set)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    """Back latches and the supply baseline with in-memory caches and capture alerts."""
    state = Harness()

    def send(alert: Alert) -> bool:
        state.alerts.append(alert)
        if alert.severity in state.failing:
            raise TelegramError("telegram down")
        return True

    for module in (breach, alert_reminder, common, liquidity):
        monkeypatch.setattr(module, "get_last_value_for_key_from_file", lambda _f, key: state.cache.get(key, 0))
        monkeypatch.setattr(
            module, "write_last_value_to_file", lambda _f, key, value: state.cache.__setitem__(key, str(value))
        )
    for module in (breach, alert_reminder, liquidity):
        monkeypatch.setattr(module, "send_alert", send)

    def fresh(_f: str, key: str, max_age: int) -> int:
        value, ts = state.supply.get(key, (0, 0))
        return value if ts and state.now - ts <= max_age else 0

    def stale(_f: str, key: str, max_age: int) -> bool:
        _value, ts = state.supply.get(key, (0, 0))
        return not ts or state.now - ts > max_age

    monkeypatch.setattr(liquidity, "get_fresh_last_value_for_key_from_file", fresh)
    monkeypatch.setattr(liquidity, "cache_key_is_stale", stale)
    monkeypatch.setattr(
        liquidity,
        "write_last_value_with_timestamp_to_file",
        lambda _f, key, value: state.supply.__setitem__(key, (int(value), state.now)),
    )
    return state


def run_monitor(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    specs: list[AssetSpec],
    *,
    current_supply: int = 1_000_000 * 10**18,
    protocol_paused: bool = False,
    oracle_reverts: bool = False,
    failing_reads: frozenset[str] = frozenset(),
) -> None:
    """Run the monitor once against mocked direct calls and multicalls.

    A function named in ``failing_reads`` reverts: None when the call allows
    failure, as Multicall3 reports it, and an error otherwise.
    """
    assets = [f"0x{i:040x}" for i in range(1, len(specs) + 1)]
    by_asset = dict(zip(assets, specs, strict=True))
    by_vault = {f"0x{(300 + i):040x}": spec for i, spec in enumerate(specs)}
    multicall3 = SimpleNamespace(address="multicall3")

    def answer(call: Call) -> object:
        address, name = call.contract.address, call.function
        arg = str(call.args[0]) if call.args else ""
        if name in failing_reads:
            if not call.allow_failure:
                raise MulticallError(f"Multicall subcall reverted: {name}({arg})")
            return None
        if name == "fractionalReserveVault":
            spec = by_asset[arg]
            index = assets.index(arg)
            return "0x" + "0" * 40 if not spec.has_vault else f"0x{(300 + index):040x}"
        if name == "getBlockNumber":
            return BLOCK
        if name == "assets":
            return assets
        if name == "getCurrentBlockTimestamp":
            return harness.now
        if name == "paused()":
            return protocol_paused
        if name == "totalSupply":
            return current_supply
        if name == "maxWithdraw(address)":
            return by_vault[address].withdrawable
        if name in {"balanceOf", "decimals", "symbol"}:
            spec = by_asset[address]
            return {"balanceOf": spec.direct_balance, "decimals": spec.decimals, "symbol": spec.symbol}[name]
        if name == "oracleAdapter":
            asset, label = call.args
            spec = by_asset[str(asset)]
            fails = spec.primary_fails if label == "primary" else spec.backup_fails
            age = spec.price_age if label == "primary" else spec.backup_age
            if oracle_reverts or fails or age is None:
                return None
            return (spec.price if label == "primary" else spec.backup_price, harness.now - age)
        spec = by_asset[arg]
        if name == "totalSupplies":
            if spec.tvl is None:
                raise MulticallError(f"Multicall subcall reverted: totalSupplies({arg})")
            return spec.tvl
        if name == "paused(address)":
            return spec.cusd_paused
        if name == "reservesData":
            return (0, "vault", "debt", "receiver", spec.decimals, spec.lender_paused, 0)
        if name == "priceOracleData":
            if not spec.has_primary:
                return ("0x" + "0" * 40, b"")
            return (f"0x{(100 + assets.index(arg)):040x}", b"\x01")
        if name == "priceBackupOracleData":
            if spec.backup_age is None:
                return ("0x" + "0" * 40, b"")
            return (f"0x{(200 + assets.index(arg)):040x}", b"\x02")
        if name == "staleness":
            return spec.staleness
        raise AssertionError(f"unexpected call {name}")

    def fake_aggregate3(_client: object, calls: list[Call], block: int | str) -> list[object]:
        harness.multicalls += 1
        harness.calls += [(call.function, call.args, block) for call in calls]
        return [answer(call) for call in calls]

    def contract(*, address: str, abi: object) -> SimpleNamespace:
        return SimpleNamespace(address=address)

    # No eth.block_number: the block comes from the first multicall, not a separate request.
    client = SimpleNamespace(eth=SimpleNamespace(contract=contract))
    monkeypatch.setattr(liquidity.ChainManager, "get_client", lambda _chain: client)
    monkeypatch.setattr(liquidity, "aggregate3", fake_aggregate3)
    monkeypatch.setattr(liquidity, "block_timestamp_call", lambda _client: Call(multicall3, "getCurrentBlockTimestamp"))

    liquidity.main()


def severities(harness: Harness) -> list[AlertSeverity]:
    return [alert.severity for alert in harness.alerts]


@pytest.mark.parametrize("precision", [18, 28])
@pytest.mark.parametrize(
    ("withdrawable_raw", "expected_severity"),
    [
        (0, AlertSeverity.CRITICAL),
        (3 * 10**18 - 1, AlertSeverity.CRITICAL),
        (3 * 10**18, AlertSeverity.HIGH),
        (3 * 10**18 + 1, AlertSeverity.HIGH),
        (10 * 10**18 - 1, AlertSeverity.HIGH),
        (10 * 10**18, None),
        (10 * 10**18 + 1, None),
        (100 * 10**18, None),
    ],
)
def test_liquidity_severity_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    withdrawable_raw: int,
    expected_severity: AlertSeverity | None,
    precision: int,
) -> None:
    with localcontext(prec=precision) as context:
        run_monitor(monkeypatch, harness, [AssetSpec(withdrawable_raw, 100 * 10**18)])
        assert context.prec == precision

    assert severities(harness) == ([] if expected_severity is None else [expected_severity])
    assert all(alert.protocol == "cap" for alert in harness.alerts)
    if expected_severity is not None:
        threshold = "3%" if expected_severity == AlertSeverity.CRITICAL else "10%"
        assert f"Threshold: {threshold} of TVL (" in harness.alerts[0].message
        assert harness.alerts[0].dispatch is True


def test_liquidity_aggregates_assets_with_different_decimals_at_one_block(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    run_monitor(
        monkeypatch,
        harness,
        [
            AssetSpec(2_000_000, 40_000_000, decimals=6, symbol="USDC", direct_balance=1_000_000),
            AssetSpec(2 * 10**18, 60 * 10**18, symbol="wWTGXX", direct_balance=10**18),
        ],
    )

    # The total alert, then one notification per breached asset.
    assert severities(harness) == [AlertSeverity.HIGH] * 3
    assert [alert.dispatch for alert in harness.alerts] == [True, False, False]
    message = harness.alerts[0].message
    assert "USDC: 3.000000 of 40.000000 (7.50%) ⚠️" in message
    assert "wWTGXX: 3.000000 of 60.000000 (5.00%) ⚠️" in message
    assert "Total withdrawable: 6.000000" in message
    assert "Total TVL: 100.000000" in message
    assert "Withdrawable / TVL: 6.00%" in message
    # The block number and asset list are read at latest; everything else is pinned to that block.
    assert [call for call in harness.calls if call[2] == "latest"] == [
        ("getBlockNumber", (), "latest"),
        ("assets", (), "latest"),
    ]
    assert {call[2] for call in harness.calls} == {"latest", BLOCK}
    assert harness.multicalls == 3
    assert [call[1] for call in harness.calls if call[0] == "totalSupplies"] == [
        ("0x0000000000000000000000000000000000000001",),
        ("0x0000000000000000000000000000000000000002",),
    ]


def test_single_asset_breach_notifies_without_dispatch_when_total_is_healthy(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    specs = [AssetSpec(50 * 10**18, 100 * 10**18, symbol="USDC"), AssetSpec(10**18, 100 * 10**18, symbol="USDT")]
    run_monitor(monkeypatch, harness, specs)
    run_monitor(monkeypatch, harness, specs)

    assert severities(harness) == [AlertSeverity.CRITICAL]
    message = harness.alerts[0].message
    assert "CAP Reserve Asset Liquidity" in message
    assert "USDT [0x0000000000000000000000000000000000000002](https://etherscan.io/address/" in message
    assert "Withdrawable: 1.000000 of 100.000000 (1.00%)" in message
    assert "Share of reserves: 50.00%" in message
    assert harness.alerts[0].dispatch is False


def test_small_asset_is_not_alerted_on_its_own(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    run_monitor(
        monkeypatch,
        harness,
        [AssetSpec(500 * 10**18, 1000 * 10**18, symbol="USDC"), AssetSpec(0, 5 * 10**18, symbol="DUST")],
    )

    assert harness.alerts == []


def test_milder_breach_of_another_asset_does_not_resend_the_latched_critical(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    big = AssetSpec(500 * 10**18, 1000 * 10**18, symbol="DAI")
    first = [AssetSpec(10**18, 100 * 10**18, symbol="USDC"), AssetSpec(50 * 10**18, 100 * 10**18, symbol="USDT"), big]
    second = [AssetSpec(10**18, 100 * 10**18, symbol="USDC"), AssetSpec(9 * 10**18, 100 * 10**18, symbol="USDT"), big]

    run_monitor(monkeypatch, harness, first)
    run_monitor(monkeypatch, harness, second)

    assert severities(harness) == [AlertSeverity.CRITICAL, AlertSeverity.HIGH]
    assert "USDT [" in harness.alerts[1].message
    assert all(alert.dispatch is False for alert in harness.alerts)


def test_liquidity_alert_latches_until_it_worsens_or_recovers(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    for withdrawable in [5, 4, 2, 5, 50, 5]:
        run_monitor(monkeypatch, harness, [AssetSpec(withdrawable * 10**18, 100 * 10**18)])

    assert severities(harness) == [AlertSeverity.HIGH, AlertSeverity.CRITICAL, AlertSeverity.HIGH]
    dispatch_ids = [alert.dispatch_id for alert in harness.alerts]
    assert all(dispatch_ids) and len(set(dispatch_ids)) == 3


def test_liquidity_hovering_at_a_threshold_alerts_once(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    for withdrawable in [99, 101, 99, 104, 99]:
        run_monitor(monkeypatch, harness, [AssetSpec(withdrawable * 10**17, 100 * 10**18)])
    assert severities(harness) == [AlertSeverity.HIGH]

    # Recovering past the limit by the margin re-arms the alert.
    for withdrawable in [105, 99]:
        run_monitor(monkeypatch, harness, [AssetSpec(withdrawable * 10**17, 100 * 10**18)])
    assert severities(harness) == [AlertSeverity.HIGH, AlertSeverity.HIGH]


def test_lasting_liquidity_breach_is_repeated_without_dispatch(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    specs = [AssetSpec(5 * 10**18, 100 * 10**18)]
    run_monitor(monkeypatch, harness, specs)
    run_monitor(monkeypatch, harness, specs)
    assert severities(harness) == [AlertSeverity.HIGH]

    sent_at_key = f"{liquidity.CACHE_KEY_LIQUIDITY}_alert_sent_at"
    harness.cache[sent_at_key] = str(int(time.time()) - 25 * 60 * 60)
    run_monitor(monkeypatch, harness, specs)

    assert severities(harness) == [AlertSeverity.HIGH, AlertSeverity.HIGH]
    assert harness.alerts[1].message.startswith(alert_reminder.REMINDER_PREFIX)
    assert harness.alerts[1].dispatch is False


def test_failed_liquidity_alert_retries_with_the_same_dispatch_id(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    specs = [AssetSpec(5 * 10**18, 100 * 10**18)]
    harness.failing = {AlertSeverity.HIGH}
    for _ in range(2):
        with pytest.raises(CheckFailuresError, match="total liquidity"):
            run_monitor(monkeypatch, harness, specs)
    harness.failing = set()
    run_monitor(monkeypatch, harness, specs)
    run_monitor(monkeypatch, harness, specs)

    assert severities(harness) == [AlertSeverity.HIGH] * 3
    assert harness.alerts[0].dispatch_id
    assert len({alert.dispatch_id for alert in harness.alerts}) == 1


def test_telegram_outage_dispatches_once_while_liquidity_hovers_at_the_critical_limit(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    harness.failing = {AlertSeverity.HIGH, AlertSeverity.CRITICAL}
    for withdrawable in [29, 31, 29]:
        with pytest.raises(CheckFailuresError, match="total liquidity"):
            run_monitor(monkeypatch, harness, [AssetSpec(withdrawable * 10**17, 100 * 10**18)])

    # The level held 3.1% inside the recovery margin, and every retry carries the first id.
    assert severities(harness) == [AlertSeverity.CRITICAL] * 3
    assert all(alert.dispatch for alert in harness.alerts)
    assert len({alert.dispatch_id for alert in harness.alerts}) == 1

    # Leaving CRITICAL while Telegram is still down notifies at HIGH without a second dispatch.
    with pytest.raises(CheckFailuresError, match="total liquidity"):
        run_monitor(monkeypatch, harness, [AssetSpec(5 * 10**18, 100 * 10**18)])
    assert harness.alerts[-1].severity is AlertSeverity.HIGH
    assert harness.alerts[-1].dispatch is False

    # Falling back into CRITICAL is a new rise and gets its own id.
    with pytest.raises(CheckFailuresError, match="total liquidity"):
        run_monitor(monkeypatch, harness, [AssetSpec(2 * 10**18, 100 * 10**18)])
    assert harness.alerts[-1].severity is AlertSeverity.CRITICAL
    assert harness.alerts[-1].dispatch_id not in {None, harness.alerts[0].dispatch_id}


def test_zero_tvl_rearms_the_liquidity_breach(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    breached = [AssetSpec(2 * 10**18, 100 * 10**18)]
    run_monitor(monkeypatch, harness, breached)
    run_monitor(monkeypatch, harness, [AssetSpec(0, 0)])
    run_monitor(monkeypatch, harness, breached)

    assert severities(harness) == [AlertSeverity.CRITICAL, AlertSeverity.CRITICAL]
    assert all(alert.dispatch for alert in harness.alerts)
    assert len({alert.dispatch_id for alert in harness.alerts}) == 2


@pytest.mark.parametrize(
    ("withdrawable", "tvl", "expected_severity"),
    [
        (6_000_000, 20_000_000, None),
        (20_000_000, 1_000_000_000, AlertSeverity.CRITICAL),
    ],
)
def test_liquidity_threshold_scales_with_tvl(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    withdrawable: int,
    tvl: int,
    expected_severity: AlertSeverity | None,
) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(withdrawable * 10**6, tvl * 10**6, decimals=6)])

    assert severities(harness) == ([] if expected_severity is None else [expected_severity])


@pytest.mark.parametrize("specs", [[], [AssetSpec(0, 0, decimals=6)]])
def test_zero_tvl_skips_liquidity_alert_and_updates_supply(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, specs: list[AssetSpec]
) -> None:
    run_monitor(monkeypatch, harness, specs)

    assert harness.alerts == []
    assert harness.supply == {liquidity.CACHE_KEY_LAST_SUPPLY: (1_000_000 * 10**18, NOW)}


def test_missing_total_supplies_is_rejected(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    with pytest.raises(MulticallError, match="totalSupplies"):
        run_monitor(monkeypatch, harness, [AssetSpec(1_000_000, None, decimals=6)])


def test_asset_list_baseline_is_silent_then_change_alerts(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    healthy = AssetSpec(50 * 10**18, 100 * 10**18)
    run_monitor(monkeypatch, harness, [healthy])
    run_monitor(monkeypatch, harness, [healthy])
    run_monitor(monkeypatch, harness, [healthy, AssetSpec(50 * 10**18, 100 * 10**18, symbol="USDT")])

    assert severities(harness) == [AlertSeverity.MEDIUM]
    assert "reserve assets changed" in harness.alerts[0].message
    assert "[0x0000000000000000000000000000000000000002](https://etherscan.io/address/" in harness.alerts[0].message


@pytest.mark.parametrize(
    ("protocol_paused", "cusd_paused", "lender_paused", "expected", "item"),
    [
        (True, False, False, AlertSeverity.HIGH, "- cUSD (all assets)"),
        (False, True, False, AlertSeverity.HIGH, "- cUSD USDC"),
        (False, False, True, AlertSeverity.MEDIUM, "- Lender USDC"),
    ],
)
def test_pause_alerts(
    monkeypatch: pytest.MonkeyPatch,
    harness: Harness,
    protocol_paused: bool,
    cusd_paused: bool,
    lender_paused: bool,
    expected: AlertSeverity,
    item: str,
) -> None:
    spec = AssetSpec(50 * 10**18, 100 * 10**18, cusd_paused=cusd_paused, lender_paused=lender_paused)
    run_monitor(monkeypatch, harness, [spec], protocol_paused=protocol_paused)
    run_monitor(monkeypatch, harness, [spec], protocol_paused=protocol_paused)

    assert severities(harness) == [expected]
    assert item in harness.alerts[0].message
    assert harness.alerts[0].dispatch is False


@pytest.mark.parametrize(
    ("price_age", "staleness", "expect_alert"),
    [(86_400, 86_400, False), (86_401, 86_400, True), (10**9, 0, True)],
)
def test_oracle_staleness(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, price_age: int, staleness: int, expect_alert: bool
) -> None:
    spec = AssetSpec(50 * 10**18, 100 * 10**18, price_age=price_age, staleness=staleness)
    run_monitor(monkeypatch, harness, [spec])
    run_monitor(monkeypatch, harness, [spec])

    assert severities(harness) == ([AlertSeverity.HIGH] if expect_alert else [])
    if price_age == 86_401:
        assert "USDC primary: price 100000000, updated 86,401s ago (limit 86,400s)" in harness.alerts[0].message


def test_zero_price_alerts_like_the_oracle_rejects_it(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(50 * 10**18, 100 * 10**18, price=0)])

    assert severities(harness) == [AlertSeverity.HIGH]
    assert "USDC primary: price is zero" in harness.alerts[0].message
    assert "backup" not in harness.alerts[0].message


def test_unset_primary_adapter_alerts_even_with_a_fresh_backup(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(50 * 10**18, 100 * 10**18, has_primary=False)])

    assert severities(harness) == [AlertSeverity.HIGH]
    assert "USDC primary: no adapter is set, so getPrice reverts" in harness.alerts[0].message
    assert "backup" not in harness.alerts[0].message
    assert not any(call[0] == "oracleAdapter" and call[1][1] == "primary" for call in harness.calls)


@pytest.mark.parametrize(("price_age", "expect_alert"), [(0, False), (-1, True), (-600, True)])
def test_price_dated_after_the_block_alerts(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, price_age: int, expect_alert: bool
) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(50 * 10**18, 100 * 10**18, price_age=price_age)])

    assert severities(harness) == ([AlertSeverity.HIGH] if expect_alert else [])
    if price_age == -600:
        assert "USDC primary: price 100000000, timestamp 600s after the block" in harness.alerts[0].message


def test_zero_price_dated_after_the_block_is_reported_as_zero(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    # getPrice checks the price first and never reaches the age for a zero price.
    run_monitor(monkeypatch, harness, [AssetSpec(50 * 10**18, 100 * 10**18, price=0, price_age=-600)])

    assert "USDC primary: price is zero" in harness.alerts[0].message


@pytest.mark.parametrize("failing", ["priceOracleData", "priceBackupOracleData", "staleness"])
def test_failed_oracle_config_read_alerts_without_blocking_the_liquidity_check(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, failing: str
) -> None:
    specs = [AssetSpec(2 * 10**18, 100 * 10**18)]
    run_monitor(monkeypatch, harness, specs, failing_reads=frozenset({failing}))
    run_monitor(monkeypatch, harness, specs, failing_reads=frozenset({failing}))

    assert severities(harness) == [AlertSeverity.CRITICAL, AlertSeverity.HIGH]
    assert harness.alerts[0].dispatch is True
    assert "USDC: oracle config read failed, so its prices were not checked" in harness.alerts[1].message
    assert harness.alerts[1].dispatch is False


@pytest.mark.parametrize(
    ("failing", "named"),
    [
        ("paused()", "cUSD.paused()"),
        ("paused(address)", "cUSD.paused(USDC)"),
        ("reservesData", "Lender.reservesData(USDC)"),
    ],
)
def test_failed_pause_read_fails_only_the_pause_check(
    monkeypatch: pytest.MonkeyPatch, harness: Harness, failing: str, named: str
) -> None:
    paused = AssetSpec(2 * 10**18, 100 * 10**18, cusd_paused=True)
    run_monitor(monkeypatch, harness, [paused])
    latch = harness.cache[liquidity.CACHE_KEY_PAUSE]
    harness.alerts.clear()

    with pytest.raises(CheckFailuresError, match="pauses") as error:
        run_monitor(monkeypatch, harness, [paused], failing_reads=frozenset({failing}))

    assert f"reads failed: {named}" in str(error.value)
    # The unknown pause state neither alerts nor clears what was latched.
    assert harness.alerts == []
    assert harness.cache[liquidity.CACHE_KEY_PAUSE] == latch
    assert liquidity.CACHE_KEY_LAST_SUPPLY in harness.supply


def test_failed_total_supply_read_fails_only_the_large_mint_check(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    with pytest.raises(CheckFailuresError, match="large mint"):
        run_monitor(
            monkeypatch, harness, [AssetSpec(2 * 10**18, 100 * 10**18)], failing_reads=frozenset({"totalSupply"})
        )

    assert severities(harness) == [AlertSeverity.CRITICAL]
    assert harness.supply == {}


def test_stale_primary_alerts_while_backup_is_fresh(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    spec = AssetSpec(50 * 10**18, 100 * 10**18, price_age=86_401, backup_age=60)
    run_monitor(monkeypatch, harness, [spec])

    assert severities(harness) == [AlertSeverity.HIGH]
    assert "USDC primary:" in harness.alerts[0].message
    assert "backup" not in harness.alerts[0].message


def test_stale_backup_alerts_while_primary_is_fresh(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    spec = AssetSpec(50 * 10**18, 100 * 10**18, price_age=60, backup_age=86_401)
    run_monitor(monkeypatch, harness, [spec])

    assert severities(harness) == [AlertSeverity.HIGH]
    assert "USDC backup:" in harness.alerts[0].message
    assert "primary" not in harness.alerts[0].message


def test_missing_backup_is_silent_while_primary_is_fresh(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(50 * 10**18, 100 * 10**18, backup_age=None)])

    assert harness.alerts == []


def test_oracle_revert_names_the_asset_without_blocking_other_checks(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(2 * 10**18, 100 * 10**18)], oracle_reverts=True)

    assert severities(harness) == [AlertSeverity.CRITICAL, AlertSeverity.HIGH]
    assert "USDC primary: read failed" in harness.alerts[1].message
    assert liquidity.CACHE_KEY_LAST_SUPPLY in harness.supply


def test_large_mint_compares_against_day_old_baseline_and_alerts_once(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    healthy = [AssetSpec(50 * 10**18, 100 * 10**18)]

    run_monitor(monkeypatch, harness, healthy, current_supply=100 * 10**18)
    harness.now += 3600
    run_monitor(monkeypatch, harness, healthy, current_supply=103 * 10**18)
    harness.now += 3600
    run_monitor(monkeypatch, harness, healthy, current_supply=105 * 10**18)
    harness.now += 3600
    run_monitor(monkeypatch, harness, healthy, current_supply=106 * 10**18)

    assert severities(harness) == [AlertSeverity.LOW]
    assert "Supply increase: 5.00 cUSD" in harness.alerts[0].message
    assert harness.supply[liquidity.CACHE_KEY_LAST_SUPPLY] == (105 * 10**18, NOW + 2 * 3600)


def test_large_mint_baseline_refreshes_after_a_day(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    healthy = [AssetSpec(50 * 10**18, 100 * 10**18)]

    run_monitor(monkeypatch, harness, healthy, current_supply=100 * 10**18)
    harness.now += DAY - 1
    run_monitor(monkeypatch, harness, healthy, current_supply=103 * 10**18)
    assert harness.supply[liquidity.CACHE_KEY_LAST_SUPPLY] == (100 * 10**18, NOW)
    harness.now += 2
    run_monitor(monkeypatch, harness, healthy, current_supply=104 * 10**18)
    assert harness.supply[liquidity.CACHE_KEY_LAST_SUPPLY] == (104 * 10**18, NOW + DAY + 1)
    harness.now += 3600
    run_monitor(monkeypatch, harness, healthy, current_supply=106 * 10**18)

    assert harness.alerts == []


def test_large_mint_monitoring_still_runs_with_zero_tvl(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    harness.supply[liquidity.CACHE_KEY_LAST_SUPPLY] = (100 * 10**18, NOW - 3600)
    run_monitor(monkeypatch, harness, [AssetSpec(0, 0, decimals=6)], current_supply=105 * 10**18)

    assert severities(harness) == [AlertSeverity.LOW]
    assert "Supply increase: 5.00 cUSD" in harness.alerts[0].message
    assert harness.supply[liquidity.CACHE_KEY_LAST_SUPPLY] == (105 * 10**18, NOW)


def test_second_asset_breach_alerts_on_its_own_latch(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> None:
    first = [AssetSpec(5 * 10**18, 100 * 10**18, symbol="USDC"), AssetSpec(50 * 10**18, 100 * 10**18, symbol="USDT")]
    second = [AssetSpec(5 * 10**18, 100 * 10**18, symbol="USDC"), AssetSpec(5 * 10**18, 100 * 10**18, symbol="USDT")]

    run_monitor(monkeypatch, harness, first)
    run_monitor(monkeypatch, harness, second)

    # USDC alone, then the total (which dispatches) and USDT. USDC is not sent again.
    assert severities(harness) == [AlertSeverity.HIGH] * 3
    assert [alert.dispatch for alert in harness.alerts] == [False, True, False]
    assert "USDT: 5.000000 of 100.000000 (5.00%)" in harness.alerts[1].message
    assert "USDT [" in harness.alerts[2].message


def test_asset_without_a_vault_counts_only_the_direct_balance(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    run_monitor(
        monkeypatch,
        harness,
        [AssetSpec(0, 100 * 10**18, direct_balance=50 * 10**18, has_vault=False)],
    )

    assert harness.alerts == []
    assert not any(call[0] == "maxWithdraw(address)" for call in harness.calls)


def test_failed_asset_list_alert_does_not_block_the_other_checks(
    monkeypatch: pytest.MonkeyPatch, harness: Harness
) -> None:
    run_monitor(monkeypatch, harness, [AssetSpec(50 * 10**18, 100 * 10**18)])
    baseline = harness.cache[liquidity.CACHE_KEY_ASSET_SET]

    harness.failing = {AlertSeverity.MEDIUM}
    with pytest.raises(CheckFailuresError, match="asset list"):
        run_monitor(
            monkeypatch,
            harness,
            [AssetSpec(1 * 10**18, 100 * 10**18), AssetSpec(50 * 10**18, 100 * 10**18, symbol="USDT")],
        )

    assert severities(harness) == [AlertSeverity.MEDIUM, AlertSeverity.CRITICAL]
    # The list is stored only after delivery, so the change alerts again next run.
    assert harness.cache[liquidity.CACHE_KEY_ASSET_SET] == baseline
