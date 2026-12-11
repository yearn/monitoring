from unittest.mock import MagicMock, patch

import pytest
from hexbytes import HexBytes

from protocols.infinifi import losses
from protocols.infinifi.common import LOCKING_CONTROLLER, SIUSD, UNWINDING_MODULE, WAD
from utils.alert import AlertSeverity

TX = "ab" * 32


def _log(event: str, **args: object) -> dict:
    return {
        "event": event,
        "args": {"timestamp": 1_700_000_000, **args},
        "transactionHash": HexBytes(TX),
        "blockNumber": 10,
        "logIndex": 0,
    }


def test_share_price_decrease_alerts_and_small_drop_does_not_dispatch(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(losses, "send_alert", lambda alert: alerts.append(alert) or True)

    losses.check_share_price(WAD)
    losses.check_share_price(WAD - 1)

    assert len(alerts) == 1
    assert alerts[0].severity == AlertSeverity.CRITICAL
    assert alerts[0].dispatch is False
    assert state[losses._PPS_KEY] == WAD - 1


def test_share_price_one_basis_point_drop_dispatches(monkeypatch) -> None:
    state: dict[str, object] = {losses._PPS_KEY: WAD}
    alerts: list = []
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(losses, "send_alert", lambda alert: alerts.append(alert) or True)

    losses.check_share_price(WAD - WAD // 10_000)

    assert alerts[0].dispatch is True


@pytest.mark.parametrize("skipped", [False, RuntimeError("Telegram unavailable")])
def test_share_price_retries_without_consuming_baseline_or_dispatch_id(monkeypatch, skipped: object) -> None:
    state = {losses._PPS_KEY: str(WAD), losses._PPS_PEAK_KEY: str(WAD)}
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, str(value))
    )
    send = MagicMock(side_effect=[skipped, True])
    monkeypatch.setattr(losses, "send_alert", send)
    price = WAD - WAD // 10_000

    if isinstance(skipped, Exception):
        with pytest.raises(RuntimeError, match="Telegram unavailable"):
            losses.check_share_price(price)
    else:
        losses.check_share_price(price)

    first = send.call_args.args[0]
    assert first.dispatch and first.dispatch_id
    assert state[losses._PPS_KEY] == state[losses._PPS_PEAK_KEY] == str(WAD)
    assert state[losses._PPS_PENDING_KEY] != "0"

    losses.check_share_price(price)
    retry = send.call_args.args[0]
    assert retry.dispatch and retry.dispatch_id == first.dispatch_id
    assert state[losses._PPS_KEY] == state[losses._PPS_PEAK_KEY] == str(price)
    assert state[losses._PPS_PENDING_KEY] == "0"

    losses.check_share_price(price)
    assert send.call_count == 2


def test_recovered_share_price_still_notifies_without_dispatch(monkeypatch) -> None:
    state = {losses._PPS_KEY: str(WAD), losses._PPS_PEAK_KEY: str(WAD)}
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, str(value))
    )
    send = MagicMock(side_effect=[False, True])
    monkeypatch.setattr(losses, "send_alert", send)

    losses.check_share_price(WAD - WAD // 10_000)
    losses.check_share_price(WAD)

    first, retry = [call.args[0] for call in send.call_args_list]
    assert first.dispatch and not retry.dispatch
    assert retry.dispatch_id == first.dispatch_id
    assert "0.99990000" in retry.message and "Latest share price: 1.00000000" in retry.message
    assert state[losses._PPS_KEY] == str(WAD)
    assert state[losses._PPS_PENDING_KEY] == "0"


def _patch_loss_cache(monkeypatch, state: dict[str, object]) -> None:
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses,
        "get_fresh_last_value_for_key_from_file",
        lambda _f, key, _age: state.get(key, 0),
    )
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )


def test_oracle_below_par_alerts_once_until_recovery(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    _patch_loss_cache(monkeypatch, state)
    monkeypatch.setattr(losses, "send_alert", lambda alert: alerts.append(alert) or True)

    losses.check_oracle_price(WAD - 1, 10)
    losses.check_oracle_price(WAD - 1, 11)
    losses.check_oracle_price(WAD, 12)
    losses.check_oracle_price(WAD - 1, 13)

    assert len(alerts) == 2
    assert "below 1" in alerts[0].message
    assert alerts[0].severity == AlertSeverity.CRITICAL
    assert alerts[0].dispatch_id and alerts[0].dispatch_id != alerts[1].dispatch_id
    assert state[losses._ORACLE_DISPATCH_KEY] == 0


def test_skipped_oracle_alert_reuses_one_dispatch_id(monkeypatch) -> None:
    state: dict[str, object] = {}
    _patch_loss_cache(monkeypatch, state)
    send = MagicMock(side_effect=[False, True])
    monkeypatch.setattr(losses, "send_alert", send)

    with pytest.raises(RuntimeError, match="Telegram skipped the iUSD oracle alert"):
        losses.check_oracle_price(WAD - 1, 10)
    assert losses._ORACLE_KEY not in state
    first = send.call_args.args[0]
    assert first.dispatch is True and first.dispatch_id

    losses.check_oracle_price(WAD - 1, 11)
    retry = send.call_args.args[0]
    assert retry.dispatch_id == first.dispatch_id
    assert state[losses._ORACLE_KEY] == 1
    assert state[losses._ORACLE_DISPATCH_KEY] == 0


def test_loss_events_name_the_waterfall_step() -> None:
    junior = losses.loss_alert(LOCKING_CONTROLLER, _log("LossesApplied", amount=500 * WAD))
    assert junior is not None and "Junior Losses Applied" in junior and "$500.00" in junior
    critical = losses.loss_alert(UNWINDING_MODULE, _log("CriticalLoss", amount=WAD))
    assert critical is not None and "Critical Loss" in critical
    vault = losses.loss_alert(SIUSD, _log("VaultLoss", assets=2 * WAD, epoch=4))
    assert vault is not None and "epoch 4" in vault and "$2.00" in vault
    assert losses.loss_alert(SIUSD, _log("SomethingElse", amount=1)) is None
    assert losses.loss_alert(SIUSD, _log("VaultLoss", assets=0, epoch=4)) is None


def test_scan_initializes_cursor_without_replaying_then_alerts(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )

    def send(alert: object) -> bool:
        alerts.append(alert)
        return True

    monkeypatch.setattr(losses, "send_alert", send)
    client = MagicMock()

    losses.scan_contract(client, LOCKING_CONTROLLER, losses._LOCK_ABI, 100)
    assert alerts == []
    client.get_contract.assert_not_called()

    log = _log("LossesApplied", amount=10 * WAD)
    with patch.object(losses, "fetch_logs", return_value=[log]):
        losses.scan_contract(client, LOCKING_CONTROLLER, losses._LOCK_ABI, 110)

    assert len(alerts) == 1
    assert alerts[0].dispatch is False
    assert state[f"infinifi_loss_block_{LOCKING_CONTROLLER.lower()}"] == 110


def test_loss_cursor_keeps_skipped_events_pending() -> None:
    log = _log("VaultLoss", assets=WAD, epoch=0)
    with (
        patch.object(losses, "get_last_value_for_key_from_file", return_value=100),
        patch.object(losses, "fetch_logs", return_value=[log]),
        patch.object(losses, "send_alert", return_value=False),
        patch.object(losses, "write_last_value_with_timestamp_to_file") as write,
        pytest.raises(RuntimeError, match="Telegram skipped"),
    ):
        losses.scan_contract(MagicMock(), SIUSD, losses._SIUSD_ABI, 110)
    write.assert_not_called()


def test_loss_cursor_stops_before_live_cutover(monkeypatch) -> None:
    monkeypatch.setenv("INFINIFI_LIVE_DELIVERY", "production")
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    monkeypatch.setenv("INFINIFI_LIVE_FROM_BLOCK", "105")
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    with (
        patch.object(losses, "get_last_value_for_key_from_file", return_value=100),
        patch.object(losses, "fetch_logs", return_value=[]) as fetch,
        patch.object(losses, "write_last_value_with_timestamp_to_file") as write,
    ):
        client = MagicMock()
        losses.scan_contract(client, SIUSD, losses._SIUSD_ABI, 110)
    fetch.assert_called_once_with(client, SIUSD, losses._SIUSD_ABI, 101, 104)
    assert write.call_args.args[-1] == 104


def test_loss_scan_reads_envio_rows_not_rpc_logs() -> None:
    client = MagicMock()
    log = _log("LossesApplied", amount=WAD)
    with patch.object(losses, "indexed_logs", return_value=[log]) as indexed:
        assert losses.fetch_logs(client, LOCKING_CONTROLLER, losses._LOCK_ABI, 101, 110) == [log]
    indexed.assert_called_once_with(client, LOCKING_CONTROLLER, losses._LOCK_ABI, 101, 110)
    client.get_contract.return_value.events.LossesApplied.return_value.get_logs.assert_not_called()


def test_skipped_oracle_alert_stays_pending(monkeypatch) -> None:
    state: dict[str, object] = {}
    monkeypatch.setattr(losses, "get_fresh_last_value_for_key_from_file", lambda _f, key, _age: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(losses, "send_alert", lambda _alert: False)
    with pytest.raises(RuntimeError, match="Telegram skipped"):
        losses.check_oracle_price(WAD - 1, 10)
    assert losses._ORACLE_KEY not in state


def test_replaced_oracle_reports_indexer_gap() -> None:
    other = "0x" + "12" * 20
    with patch.object(losses, "check_unindexed") as check:
        losses.check_indexed_oracle(losses.ORACLE_IUSD)
        losses.check_indexed_oracle(other)
    assert check.call_args_list[0].args[1] == []
    missing, message = check.call_args_list[1].args[1:]
    assert [address.lower() for address in missing] == [other]
    assert "InfinifiPriceOracle" in message
