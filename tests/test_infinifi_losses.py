from unittest.mock import MagicMock, patch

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
    monkeypatch.setattr(losses, "send_alert", alerts.append)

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
    monkeypatch.setattr(losses, "send_alert", alerts.append)

    losses.check_share_price(WAD - WAD // 10_000)

    assert alerts[0].dispatch is True


def test_oracle_below_par_alerts_once_until_recovery(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    monkeypatch.setattr(
        losses,
        "get_fresh_last_value_for_key_from_file",
        lambda _f, key, _age: state.get(key, 0),
    )
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(losses, "send_alert", alerts.append)

    losses.check_oracle_price(WAD - 1, 10)
    losses.check_oracle_price(WAD - 1, 11)
    losses.check_oracle_price(WAD, 12)
    losses.check_oracle_price(WAD - 1, 13)

    assert len(alerts) == 2
    assert "below 1" in alerts[0].message
    assert alerts[0].severity == AlertSeverity.CRITICAL


def test_loss_events_name_the_waterfall_step() -> None:
    junior = losses.loss_alert(LOCKING_CONTROLLER, _log("LossesApplied", amount=500 * WAD))
    assert junior is not None and "Junior Losses Applied" in junior and "$500.00" in junior
    critical = losses.loss_alert(UNWINDING_MODULE, _log("CriticalLoss", amount=WAD))
    assert critical is not None and "Critical Loss" in critical
    vault = losses.loss_alert(SIUSD, _log("VaultLoss", assets=2 * WAD, epoch=4))
    assert vault is not None and "epoch 4" in vault and "$2.00" in vault
    assert losses.loss_alert(SIUSD, _log("SomethingElse", amount=1)) is None


def test_scan_initializes_cursor_without_replaying_then_alerts(monkeypatch) -> None:
    state: dict[str, object] = {}
    alerts: list = []
    monkeypatch.setattr(losses, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        losses, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(losses, "send_alert", alerts.append)
    client = MagicMock()

    losses.scan_contract(client, LOCKING_CONTROLLER, losses._LOCK_ABI, 100)
    assert alerts == []
    client.get_contract.assert_not_called()

    log = _log("LossesApplied", amount=10 * WAD)
    with patch.object(losses, "fetch_logs", return_value=[log]):
        losses.scan_contract(client, LOCKING_CONTROLLER, losses._LOCK_ABI, 110)

    assert len(alerts) == 1
    assert isinstance(alerts[0], object)
    assert state[f"infinifi_loss_block_{LOCKING_CONTROLLER.lower()}"] == 110
