from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from hexbytes import HexBytes

from protocols.infinifi import indexed
from protocols.infinifi.common import INDEXED_EVENT_START_BLOCK, LOCKING_CONTROLLER, indexed_event_start_block
from protocols.infinifi.losses import _LOCK_ABI

BLOCK_HASH = "0x" + "cd" * 32
TX = "0x" + "ab" * 32


def _row(log_index: int, event: str = "LossesApplied", emitter: str = LOCKING_CONTROLLER, tx: str = TX) -> dict:
    return {
        "eventName": event,
        "contractAddress": emitter.lower(),
        "transactionHash": tx,
        "blockHash": BLOCK_HASH,
        "blockNumber": 200,
        "logIndex": log_index,
    }


def _client(decoded: list[dict]) -> MagicMock:
    client = MagicMock()
    client.eth.get_transaction_receipt.return_value = {"blockHash": HexBytes(BLOCK_HASH), "logs": []}
    event = client.get_contract.return_value.events.LossesApplied.return_value
    event.process_receipt.return_value = decoded
    return client


def _decoded(log_index: int) -> dict:
    return {"address": LOCKING_CONTROLLER, "logIndex": log_index, "blockNumber": 200, "event": "LossesApplied"}


def test_start_block_defaults_to_the_merged_indexer(monkeypatch) -> None:
    monkeypatch.delenv("INFINIFI_EVENT_START_BLOCK", raising=False)
    assert indexed_event_start_block() == INDEXED_EVENT_START_BLOCK == 26_594_127


def test_indexed_logs_decode_receipts_once_per_transaction(monkeypatch) -> None:
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    rows = [_row(3), _row(4), _row(5, event="CriticalLoss"), _row(6, emitter="0x" + "11" * 20)]
    client = _client([_decoded(3), _decoded(4)])
    with patch.object(indexed, "fetch_indexed_rows", return_value=rows) as fetch:
        logs = indexed.indexed_logs(client, LOCKING_CONTROLLER, _LOCK_ABI, 150, 250)
    fetch.assert_called_once_with({LOCKING_CONTROLLER}, 150, 250)
    assert [log["logIndex"] for log in logs] == [3, 4]
    client.eth.get_transaction_receipt.assert_called_once_with(TX)


def test_indexed_logs_reject_a_receipt_from_another_block(monkeypatch) -> None:
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    client = _client([_decoded(3)])
    client.eth.get_transaction_receipt.return_value = {"blockHash": HexBytes("0x" + "ee" * 32), "logs": []}
    with (
        patch.object(indexed, "fetch_indexed_rows", return_value=[_row(3)]),
        pytest.raises(ValueError, match="block hash"),
    ):
        indexed.indexed_logs(client, LOCKING_CONTROLLER, _LOCK_ABI, 150, 250)


def test_range_before_the_index_is_reported_and_clamped(monkeypatch) -> None:
    monkeypatch.setenv("INFINIFI_EVENT_START_BLOCK", "100")
    errors: list[str] = []
    monkeypatch.setattr(indexed, "send_error_message", lambda message, _protocol: errors.append(message))
    assert indexed.indexed_range(90, 120, LOCKING_CONTROLLER) == (100, 120)
    assert indexed.indexed_range(90, 99, LOCKING_CONTROLLER) is None
    assert indexed.indexed_range(100, 120, LOCKING_CONTROLLER) == (100, 120)
    assert len(errors) == 2
    assert "90-99" in errors[0]


def test_fetch_waits_for_envio_to_reach_the_block(monkeypatch) -> None:
    monkeypatch.setenv("ENVIO_GRAPHQL_URL", "https://envio.example/v1/graphql")
    monkeypatch.setattr(indexed, "http_poster", lambda _url, **_retry: object())
    monkeypatch.setattr(indexed, "fetch_chain_heads", lambda _post: {1: SimpleNamespace(latest_processed_block=199)})
    with pytest.raises(indexed.EnvioQueryError, match="block 200"):
        indexed.fetch_indexed_rows({LOCKING_CONTROLLER}, 150, 200)


def test_scheduled_reads_wait_out_throttling_and_live_reads_fail_fast(monkeypatch) -> None:
    monkeypatch.setenv("ENVIO_GRAPHQL_URL", "https://envio.example/v1/graphql")
    monkeypatch.delenv("ENVIO_RETRY_COUNT", raising=False)
    monkeypatch.delenv("ENVIO_BACKOFF_FACTOR", raising=False)
    budgets: list[dict] = []
    monkeypatch.setattr(indexed, "http_poster", lambda _url, **retry: budgets.append(retry))
    monkeypatch.setattr(indexed, "fetch_chain_heads", lambda _post: {1: SimpleNamespace(latest_processed_block=200)})
    monkeypatch.setattr(indexed, "fetch_range", lambda *_args: ([], 1))

    indexed.fetch_indexed_rows({LOCKING_CONTROLLER}, 150, 200)
    indexed.fetch_indexed_rows({LOCKING_CONTROLLER}, 150, 200, fail_fast=True)

    # The live loop keeps the short default retries and gives up on a long Retry-After.
    assert budgets == [{"retries": 4, "backoff_factor": 2.0}, {"max_retry_after": 5.0}]


def test_unindexed_alert_once_per_change_and_retry_when_skipped(monkeypatch) -> None:
    state: dict[str, object] = {}
    sent: list = []
    monkeypatch.setattr(indexed, "get_last_value_for_key_from_file", lambda _f, key: state.get(key, 0))
    monkeypatch.setattr(
        indexed, "write_last_value_with_timestamp_to_file", lambda _f, key, value: state.__setitem__(key, value)
    )
    monkeypatch.setattr(indexed, "send_alert", lambda _alert: False)
    with pytest.raises(RuntimeError, match="Telegram skipped"):
        indexed.check_unindexed("key", ["0xA"], "gap")
    assert "key" not in state

    monkeypatch.setattr(indexed, "send_alert", lambda alert: sent.append(alert) or True)
    indexed.check_unindexed("key", ["0xA"], "gap")
    indexed.check_unindexed("key", ["0xA"], "gap")
    indexed.check_unindexed("key", ["0xA", "0xB"], "gap")
    indexed.check_unindexed("key", [], "gap")
    indexed.check_unindexed("key", ["0xA"], "gap")
    assert len(sent) == 3
    assert sent[0].dispatch is False
