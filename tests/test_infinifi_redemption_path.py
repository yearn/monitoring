"""Pauses and farm lists that decide whether an iUSD redemption reaches farm liquidity."""

from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from web3.exceptions import ContractLogicError

from protocols.infinifi import liquidity, redemption_path
from protocols.infinifi import main as infinifi
from protocols.infinifi.common import ACCOUNTING, FARM_REGISTRY, IUSD, REDEEM_CONTROLLER
from protocols.infinifi.redemption_path import ExcludedFarm, RedemptionPath
from tests.infinifi_fakes import contract_client
from utils.alert import Alert, AlertSeverity
from utils.multicall import Call, MulticallError

HOOK = "0x006E2897400da44CF772cD2664C1a9e712755909"
REBALANCER = "0x5fEaad299BF772505e79250Ec58E28fdfdc52777"
MINT = "0x49877d937B9a00d50557bdC3D87287b5c3a4C256"
SPARK = "0xd880D7C5CaFdbE2AEc281250995abF612235e563"
CAP = "0xAc21B22B5aEb11bc32De4ecF59E4538fCa48b694"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
BLOCK = 26_730_070
HEALTHY = RedemptionPath(hook=HOOK, rebalancer=REBALANCER, farms=(MINT, SPARK, CAP))

Reads = dict[tuple[str, str], object]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Alert]:
    alerts: list[Alert] = []
    for module in (redemption_path, liquidity, infinifi):
        monkeypatch.setattr(module, "send_alert", lambda alert: alerts.append(alert) or True)
    return alerts


@pytest.fixture
def errors(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(redemption_path, "send_error_message", lambda text, _protocol: messages.append(text))
    return messages


def _reads(farms: Sequence[str] = (MINT, SPARK, CAP), **changes: object) -> Reads:
    reads: Reads = {
        (REDEEM_CONTROLLER, "paused"): False,
        (REDEEM_CONTROLLER, "beforeRedeemHook"): HOOK,
        (HOOK, "paused"): False,
        (HOOK, "manualRebalancer"): REBALANCER,
        (REBALANCER, "paused"): False,
    }
    for index, farm in enumerate(farms):
        reads[HOOK, f"farms{index}"] = farm
        reads[farm, "paused"] = False
        reads[FARM_REGISTRY, f"isFarm{farm}"] = True
    names = {"controller": REDEEM_CONTROLLER, "hook": HOOK, "rebalancer": REBALANCER, "cap": CAP}
    for name, value in changes.items():
        contract, function = name.split("_", 1)
        reads[names[contract], function] = value
    return reads


def _fetch(monkeypatch: pytest.MonkeyPatch, reads: Reads) -> RedemptionPath:
    def aggregate3(_client: object, calls: Sequence[Call], block: int) -> list[object]:
        assert block == BLOCK
        results = []
        for call in calls:
            value = reads.get((call.contract.address, call.function + "".join(str(arg) for arg in call.args)))
            if value is None and not call.allow_failure:
                raise MulticallError(f"{call.function} reverted")
            results.append(value)
        return results

    monkeypatch.setattr(redemption_path, "aggregate3", aggregate3)
    client = MagicMock()
    client.get_contract.side_effect = lambda address, _abi: SimpleNamespace(address=address)
    return redemption_path.fetch_redemption_path(client, BLOCK)


def test_path_lists_the_farms_redemptions_can_use(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _fetch(monkeypatch, _reads()) == HEALTHY


def test_paused_and_deregistered_farms_are_not_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _reads(cap_paused=True) | {(FARM_REGISTRY, f"isFarm{MINT}"): False}
    path = _fetch(monkeypatch, reads)

    assert path.farms == (SPARK,)
    assert path.paused_farms == (CAP,)


def test_unregistered_entry_without_a_pause_getter_is_skipped(
    monkeypatch: pytest.MonkeyPatch, sent: list[Alert]
) -> None:
    reads = _reads(controller_paused=True, cap_paused=None) | {(FARM_REGISTRY, f"isFarm{CAP}"): False}
    path = _fetch(monkeypatch, reads)

    assert path.farms == (MINT, SPARK)
    assert path.unreadable == ()
    redemption_path.check_redemption_path(path, BLOCK)
    assert len(sent) == 1 and "The RedeemController is paused" in sent[0].message


def test_registered_farm_without_a_pause_getter_is_reported_and_still_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _fetch(monkeypatch, _reads(cap_paused=None))
    assert path.farms == (MINT, SPARK, CAP)
    assert path.unknown_farms == (CAP,)
    assert path.unreadable == (f"{CAP} paused()",)


@pytest.mark.parametrize(
    ("changes", "paused", "unreadable"),
    [
        ({"hook_paused": None}, {"hook_paused": True}, f"{HOOK} paused()"),
        ({"hook_manualRebalancer": None}, {"rebalancer_paused": True}, f"{HOOK} manualRebalancer()"),
        ({"rebalancer_paused": None}, {"rebalancer_paused": True}, f"{REBALANCER} paused()"),
    ],
)
def test_unreadable_getter_is_reported_and_keeps_the_open_alert(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[Alert],
    errors: list[str],
    changes: dict[str, object],
    paused: dict[str, object],
    unreadable: str,
) -> None:
    for state in (paused, changes, paused):
        path = _fetch(monkeypatch, _reads((MINT, SPARK, CAP), **state))
        assert path.farms == (MINT, SPARK, CAP)
        redemption_path.check_redemption_path(path, BLOCK)

    assert len(sent) == 1  # the blind run neither cleared nor repeated the alert
    assert len(errors) == 1 and unreadable in errors[0]


def test_unreadable_getter_does_not_open_an_alert(
    monkeypatch: pytest.MonkeyPatch, sent: list[Alert], errors: list[str]
) -> None:
    redemption_path.check_redemption_path(_fetch(monkeypatch, _reads(hook_paused=None)), BLOCK)
    assert sent == [] and len(errors) == 1


def test_all_listed_farms_paused_is_not_an_unreadable_list(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _fetch(monkeypatch, _reads((CAP,), cap_paused=True))
    assert path.farms == ()


def test_too_many_hook_farms_fails_instead_of_undercounting(monkeypatch: pytest.MonkeyPatch) -> None:
    farms = [f"0x{index:040x}" for index in range(1, redemption_path.MAX_HOOK_FARMS + 1)]
    with pytest.raises(ValueError, match="32 farms or more"):
        _fetch(monkeypatch, _reads(farms))


@pytest.mark.parametrize(
    ("farms", "changes", "expected"),
    [
        ((MINT,), {"controller_paused": True}, "New redemptions and claims revert"),
        ((MINT,), {"rebalancer_paused": True}, "The ManualRebalancer is paused"),
        ((MINT,), {"hook_paused": True}, "The redemption hook is paused"),
        ((MINT,), {"controller_beforeRedeemHook": "0x" + "0" * 40}, "has no redemption hook"),
        ((), {}, "farm list is empty or cannot be read"),
    ],
)
def test_impaired_path_alerts_high_without_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    sent: list[Alert],
    farms: tuple[str, ...],
    changes: dict[str, object],
    expected: str,
) -> None:
    path = _fetch(monkeypatch, _reads(farms, **changes))
    redemption_path.check_redemption_path(path, BLOCK)
    redemption_path.check_redemption_path(path, BLOCK)

    assert len(sent) == 1
    assert sent[0].severity is AlertSeverity.HIGH
    assert sent[0].dispatch is False
    assert expected in sent[0].message
    assert REDEEM_CONTROLLER in sent[0].message


def test_pause_rearms_after_recovery(sent: list[Alert]) -> None:
    paused = RedemptionPath(hook=HOOK, rebalancer=REBALANCER, farms=(MINT,), hook_paused=True)
    for path in (HEALTHY, paused, HEALTHY, paused):
        redemption_path.check_redemption_path(path, BLOCK)
    assert len(sent) == 2


@pytest.mark.parametrize("first", [False, RuntimeError("telegram down")])
def test_undelivered_pause_alert_is_retried(monkeypatch: pytest.MonkeyPatch, first: object) -> None:
    send = MagicMock(side_effect=[first, True])
    monkeypatch.setattr(redemption_path, "send_alert", send)
    paused = RedemptionPath(hook=HOOK, rebalancer=REBALANCER, farms=(MINT,), hook_paused=True)
    for _ in range(3):
        redemption_path.check_redemption_path(paused, BLOCK)
    assert send.call_count == 2


def _snapshot(path: RedemptionPath, cap: object = 3_000_000 * 10**6) -> liquidity.LiquidSnapshot:
    """Spark $4M and Cap $3M are registered as liquid; the Mint Controller holds $1M."""
    farms = {MINT: 1_000_000 * 10**6, SPARK: 4_000_000 * 10**6, CAP: cap}
    client = contract_client(
        {
            FARM_REGISTRY: {"getTypeFarms": [SPARK, CAP]},
            IUSD: {"totalSupply": 50_000_000 * 10**18, "balanceOf": 0},
            ACCOUNTING: {"totalAssetsValue": 60_000_000 * 10**18},
            USDC: {"symbol": "USDC", "decimals": 6},
            **{farm: {"liquidity": amount, "assetToken": USDC} for farm, amount in farms.items()},
        }
    )
    return liquidity.fetch_liquid_snapshot(client, BLOCK, path)


def test_snapshot_counts_every_farm_on_the_hook_list() -> None:
    snapshot = _snapshot(HEALTHY)
    assert snapshot.liquidity_usd == Decimal(8_000_000)
    assert snapshot.excluded == snapshot.unconfirmed == ()


def test_snapshot_without_a_farm_list_counts_registered_liquid_farms() -> None:
    snapshot = _snapshot(RedemptionPath())
    assert snapshot.liquidity_usd == Decimal(7_000_000)
    assert snapshot.farms_known is False


def test_unreadable_farm_list_does_not_dispatch_on_an_undercount(sent: list[Alert]) -> None:
    # The $1M Mint Controller is only on the hook's list: 8.89% of free iUSD with it, 7.78% without.
    known, unknown = (
        replace(_snapshot(path), free_supply_usd=Decimal(90_000_000)) for path in (HEALTHY, RedemptionPath(hook=HOOK))
    )
    assert known.coverage and unknown.coverage
    assert known.coverage > liquidity.COVERAGE_MIN > unknown.coverage
    for snapshot in (known, unknown, replace(unknown, liquidity_usd=Decimal(0))):
        liquidity.check_liquid_coverage(snapshot)
    assert sent == []


def test_farm_with_an_unknown_pause_is_counted_as_unconfirmed() -> None:
    snapshot = _snapshot(replace(HEALTHY, unknown_farms=(CAP,)))
    assert snapshot.liquidity_usd == Decimal(8_000_000)
    assert snapshot.unconfirmed == (CAP,)


@pytest.mark.parametrize(
    ("path", "paused", "reason"),
    [
        (RedemptionPath(hook=HOOK, farms=(MINT, SPARK)), False, "not on the redemption hook's list"),
        (RedemptionPath(hook=HOOK, farms=(MINT, SPARK), paused_farms=(CAP,)), True, "paused"),
    ],
)
def test_unusable_farm_is_excluded_and_reported_once(
    sent: list[Alert], path: RedemptionPath, paused: bool, reason: str
) -> None:
    snapshot = _snapshot(path)
    assert snapshot.liquidity_usd == Decimal(5_000_000)
    assert snapshot.excluded == (ExcludedFarm(CAP, Decimal(3_000_000), paused),)

    redemption_path.check_excluded_farms(snapshot.excluded, snapshot.reachable, BLOCK)
    redemption_path.check_excluded_farms(snapshot.excluded, snapshot.reachable, BLOCK)
    assert [(alert.severity, alert.dispatch) for alert in sent] == [(AlertSeverity.MEDIUM, False)]
    assert CAP in sent[0].message and f"$3,000,000.00, {reason}" in sent[0].message


UNLISTED = RedemptionPath(hook=HOOK, farms=(MINT, SPARK))


@pytest.mark.parametrize(
    ("between", "cap", "alerts"),
    [
        (HEALTHY, 3_000_000 * 10**6, 2),  # usable again
        (UNLISTED, 0, 2),  # emptied
        (UNLISTED, ContractLogicError("execution reverted"), 1),  # amount unknown
        (
            RedemptionPath(hook=HOOK, farms=(MINT, SPARK, CAP), unknown_farms=(CAP,)),
            3_000_000 * 10**6,
            1,
        ),  # pause unknown
        (RedemptionPath(hook=HOOK), 3_000_000 * 10**6, 1),  # list unreadable, so recovery is not confirmed
    ],
)
def test_farm_alert_rearms_only_after_a_confirmed_recovery(
    sent: list[Alert], between: RedemptionPath, cap: object, alerts: int
) -> None:
    for snapshot in (_snapshot(UNLISTED), _snapshot(between, cap), _snapshot(UNLISTED)):
        redemption_path.check_excluded_farms(snapshot.excluded, snapshot.reachable, BLOCK)
    assert len(sent) == alerts


def test_dust_in_an_excluded_farm_is_quiet(sent: list[Alert]) -> None:
    redemption_path.check_excluded_farms((ExcludedFarm(CAP, Decimal(9_999), False),), (), BLOCK)
    assert sent == []


def test_coverage_drops_and_names_the_excluded_farm(sent: list[Alert]) -> None:
    # $1M + $2.9M would be healthy with Cap's $3M, and is 7.8% of free iUSD without it.
    excluded = (ExcludedFarm(CAP, Decimal(3_000_000), False),)
    snapshot = liquidity.LiquidSnapshot(
        Decimal(3_900_000), Decimal(50_000_000), Decimal(60_000_000), BLOCK, excluded=excluded
    )
    liquidity.check_liquid_coverage(snapshot)

    assert [alert.severity for alert in sent] == [AlertSeverity.HIGH]
    assert "7.80% of iUSD" in sent[0].message
    assert f"Not usable by redemptions:\n- [{CAP}]" in sent[0].message
