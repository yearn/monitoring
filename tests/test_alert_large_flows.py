"""Tests for the Yearn large-flow monitor: Envio failures, cursors and recovery."""

import json
import sys
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from eth_utils import to_checksum_address

from protocols.yearn import alert_large_flows as monitor
from utils.alert import Alert
from utils.envio_cursor import EventCursor, cursor_from_event, load_cursor
from utils.subscriber.envio import EnvioQueryError, GraphQLPost
from utils.telegram import TelegramError

USDC_MAINNET = "0xbe53a109b494e5c9f97b9cd39fe969be68bf6204"
WETH_MAINNET = "0xc56413869c6cdf96496f2b1ef801fedbdfa7ddb0"
USDC_KATANA = "0x80c34bd3a3569e126e7055831036aa7b212cb159"
ENVIO_URL = "https://envio.example/graphql"
NOW = 1_800_000_000
HOUR = 3600
ALL_STREAMS = [(chain_id, flow) for chain_id in (1, 8453, 747474) for flow in monitor.FLOW_ENTITY]


def make_event(
    tx: str,
    *,
    vault: str = USDC_MAINNET,
    flow_type: str = "deposit",
    usd: int = 600_000,
    block_number: int = 100,
    log_index: int = 0,
    timestamp: int = NOW - 600,
) -> dict:
    """Build an Envio flow row for a monitored vault. ``flow`` is test-only routing."""
    config = monitor.VAULTS[vault]
    return {
        "id": f"{config['chain_id']}_{block_number}_{log_index}",
        "flow": flow_type,
        "assets": str(usd * 10 ** config["decimals"]),
        "vaultAddress": vault,
        "chainId": config["chain_id"],
        "blockNumber": block_number,
        "blockTimestamp": timestamp,
        "logIndex": log_index,
        "transactionHash": tx,
        "transactionFrom": "0x00000000000000000000000000000000000000f1",
    }


class FakeEnvio:
    """Serves events after each stream's cursor, the way the Envio query does."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.calls: list[dict[monitor.StreamKey, EventCursor]] = []
        self.down = False

    def load(
        self, _post: GraphQLPost, cursors: dict[monitor.StreamKey, EventCursor], page_size: int
    ) -> dict[monitor.StreamKey, list[dict]]:
        self.calls.append(dict(cursors))
        if self.down:
            raise EnvioQueryError("GraphQL request failed: HTTP 429 Too Many Requests")
        pages = {}
        for key, cursor in cursors.items():
            rows = [
                event
                for event in self.events
                if (event["chainId"], event["flow"]) == key
                and event["blockTimestamp"] >= (cursor.block_timestamp or 0)
                and cursor_from_event(event) > cursor
            ]
            pages[key] = [dict(event) for event in sorted(rows, key=cursor_from_event)[:page_size]]
        return pages


class Harness:
    """Runs ``main`` against captured alerts and a controllable clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.now = NOW
        self.alerts: list[str] = []
        self.envio_errors: list[str] = []
        self.errors: list[str] = []
        monkeypatch.setattr(monitor, "ENVIO_GRAPHQL_URL", ENVIO_URL)
        monkeypatch.setattr(monitor.time, "time", lambda: self.now)
        monkeypatch.setattr(monitor, "send_alert", self._send_alert)
        monkeypatch.setattr(
            monitor, "send_envio_error_message", lambda message, _protocol: self.envio_errors.append(message)
        )
        monkeypatch.setattr(monitor, "send_error_message", lambda message, _protocol: self.errors.append(message))
        monkeypatch.setattr(monitor, "prefetch_prices", lambda _events: None)
        monkeypatch.setattr("utils.http_client.time.sleep", lambda _seconds: None)

    def _send_alert(self, alert: Alert) -> bool:
        self.alerts.append(alert.message)
        return True

    def run(self, *args: str) -> None:
        self.monkeypatch.setattr(sys, "argv", ["alert_large_flows.py", *args])
        monitor.main()

    def alerted_txs(self) -> list[str]:
        return [tx for message in self.alerts for tx in ("0xA", "0xB", "0xC", "0xD", "0xE") if f"[{tx}]" in message]


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


@pytest.fixture
def envio(monkeypatch: pytest.MonkeyPatch) -> FakeEnvio:
    fake = FakeEnvio()
    monkeypatch.setattr(monitor, "load_flow_pages", fake.load)
    return fake


def _http_response(status: int, payload: Any = None, headers: dict[str, str] | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.reason = {200: "OK", 429: "Too Many Requests"}.get(status, "Error")
    response._content = b"" if payload is None else json.dumps(payload).encode()
    response.url = ENVIO_URL
    response.headers.update(headers or {})
    return response


def _page(**rows: list[dict]) -> dict:
    """Build a full GraphQL response: every stream's alias, empty unless given."""
    data: dict[str, list[dict]] = {monitor.stream_alias(key): [] for key in ALL_STREAMS}
    data.update(rows)
    return {"data": data}


def _serve(monkeypatch: pytest.MonkeyPatch, responses: list[requests.Response]) -> list[dict]:
    """Answer Envio HTTP requests from ``responses``; the last one repeats."""
    calls: list[dict] = []

    def fake_request(_session: requests.Session, _method: str, _url: str, **kwargs: Any) -> requests.Response:
        calls.append(kwargs["json"])
        return responses.pop(0) if len(responses) > 1 else responses[0]

    monkeypatch.setattr(requests.Session, "request", fake_request)
    return calls


def test_retry_exhaustion_sends_one_alert_and_exits_cleanly(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _serve(monkeypatch, [_http_response(429)])

    harness.run()

    assert len(calls) == 5
    assert len(harness.envio_errors) == 1
    assert "HTTP 429 Too Many Requests" in harness.envio_errors[0]
    assert "skipped" in harness.envio_errors[0]
    assert "envio.example" not in harness.envio_errors[0]
    assert harness.alerts == [] and harness.errors == []
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") is None


@pytest.mark.parametrize(
    "payload",
    [
        {"errors": [{"message": "field 'Deposit' not found"}]},
        {"data": None},
        {"data": {"deposit_1": []}},
        None,
    ],
    ids=["graphql-errors", "null-data", "missing-stream", "empty-body"],
)
def test_broken_response_sends_one_alert_and_exits_cleanly(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, payload: dict | None
) -> None:
    _serve(monkeypatch, [_http_response(200, payload)])

    harness.run()

    assert len(harness.envio_errors) == 1
    assert "skipped" in harness.envio_errors[0]
    assert harness.alerts == []
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") is None


def test_rate_limit_followed_by_success_completes_the_check(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    event = make_event("0xA")
    calls = _serve(
        monkeypatch,
        [_http_response(429, headers={"Retry-After": "1"}), _http_response(200, _page(deposit_1=[event]))],
    )

    harness.run()

    assert len(calls) == 2
    assert harness.envio_errors == []
    assert harness.alerted_txs() == ["0xA"]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(100, 0)


def test_one_request_reads_every_stream_filtered_to_monitored_vaults(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _serve(monkeypatch, [_http_response(200, _page())])

    harness.run()

    assert len(calls) == 1
    query, variables = calls[0]["query"], calls[0]["variables"]
    for key in ALL_STREAMS:
        assert f"{monitor.stream_alias(key)}:" in query
    assert "vaultAddress: { _in: $addresses_1 }" in query
    assert f"blockTimestamp: {{ _gte: {NOW - 2 * HOUR} }}" in query
    assert USDC_MAINNET in variables["addresses_1"]
    assert USDC_KATANA not in variables["addresses_1"]


def test_skipped_runs_are_recovered_without_duplicates(harness: Harness, envio: FakeEnvio) -> None:
    envio.events.append(make_event("0xA", block_number=100, timestamp=NOW - 600))
    harness.run()
    assert harness.alerted_txs() == ["0xA"]

    # Three hourly runs fail while a large flow lands: longer than the old two-hour window.
    envio.events.append(make_event("0xB", block_number=200, timestamp=NOW + 600))
    envio.down = True
    for _ in range(3):
        harness.now += HOUR
        harness.run()
    assert len(harness.envio_errors) == 3
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(100, 0)

    envio.down = False
    harness.now += HOUR
    harness.run()
    assert harness.alerted_txs() == ["0xA", "0xB"]

    harness.now += HOUR
    harness.run()
    assert harness.alerted_txs() == ["0xA", "0xB"]


def test_stream_without_events_keeps_its_first_lookback_floor(harness: Harness, envio: FakeEnvio) -> None:
    harness.run()
    harness.now += 5 * HOUR
    harness.run()

    floors = {call[(1, "deposit")].block_timestamp for call in envio.calls}
    assert floors == {NOW - 2 * HOUR}


def test_alert_on_one_chain_does_not_hide_a_flow_on_another(harness: Harness, envio: FakeEnvio) -> None:
    envio.events.append(make_event("0xA", vault=USDC_KATANA, block_number=50_000_000))
    harness.run()

    # Mainnet block numbers are far below Katana's; the flow is still new.
    envio.events.append(make_event("0xB", block_number=24_000_000, timestamp=NOW + 600))
    harness.now += HOUR
    harness.run()

    assert harness.alerted_txs() == ["0xA", "0xB"]


def test_backlog_is_paged_and_only_unfinished_streams_are_read_again(harness: Harness, envio: FakeEnvio) -> None:
    for index, tx in enumerate(("0xA", "0xB", "0xC", "0xD", "0xE")):
        envio.events.append(make_event(tx, block_number=100 + index))

    harness.run("--page-size=2")

    assert harness.alerted_txs() == ["0xA", "0xB", "0xC", "0xD", "0xE"]
    assert [len(call) for call in envio.calls] == [6, 1, 1]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(104, 0)


def test_flows_below_threshold_and_ignored_senders_advance_without_alerting(harness: Harness, envio: FakeEnvio) -> None:
    for block_number, sender in enumerate(sorted(monitor.IGNORED_FROM_ADDRESSES), start=99):
        ignored = make_event("0xA", block_number=block_number)
        ignored["transactionFrom"] = to_checksum_address(sender)
        envio.events.append(ignored)
    envio.events.append(make_event("0xB", usd=499_999, block_number=101))
    # L2 vaults alert from 200k.
    envio.events.append(make_event("0xC", vault=USDC_KATANA, usd=200_000, flow_type="withdraw"))

    harness.run()

    assert harness.alerted_txs() == ["0xC"]
    assert "Large Withdraw detected" in harness.alerts[0]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(101, 0)


def test_flow_that_cannot_be_valued_is_retried_not_skipped(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_price(*_args: object) -> Decimal:
        raise RuntimeError("Missing price")

    monkeypatch.setattr(monitor, "get_token_price_usd", no_price)
    monkeypatch.setattr(monitor, "get_vault_total_supply", lambda *_args: None)
    envio.events.append(make_event("0xA", vault=WETH_MAINNET, usd=500, block_number=100))
    envio.events.append(make_event("0xB", block_number=101, flow_type="withdraw"))

    harness.run()

    # The WETH deposit stream stops; other streams still complete.
    assert harness.alerted_txs() == ["0xB"]
    assert len(harness.errors) == 1 and "0xA" in harness.errors[0]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") is None

    monkeypatch.setattr(monitor, "get_token_price_usd", lambda *_args: Decimal("3000"))
    harness.now += HOUR
    harness.run()

    assert harness.alerted_txs() == ["0xB", "0xA"]
    assert len(harness.errors) == 1


def test_unpriced_flow_uses_the_total_supply_ratio(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_price(*_args: object) -> Decimal:
        raise RuntimeError("Missing price")

    monkeypatch.setattr(monitor, "get_token_price_usd", no_price)
    monkeypatch.setattr(monitor, "get_vault_total_supply", lambda *_args: Decimal(1000))
    envio.events.append(make_event("0xA", vault=WETH_MAINNET, usd=99, block_number=100))
    envio.events.append(make_event("0xB", vault=WETH_MAINNET, usd=100, block_number=101))

    harness.run()

    assert harness.alerted_txs() == ["0xB"]
    assert harness.errors == []


def test_failed_alert_send_leaves_the_flow_for_the_next_run(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch
) -> None:
    envio.events.append(make_event("0xA", block_number=100))
    envio.events.append(make_event("0xB", block_number=101))

    def flaky_send(alert: Alert) -> bool:
        if "[0xB]" in alert.message:
            raise TelegramError("Failed to send telegram message")
        harness.alerts.append(alert.message)
        return True

    monkeypatch.setattr(monitor, "send_alert", flaky_send)
    with pytest.raises(TelegramError):
        harness.run()
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(100, 0)

    monkeypatch.setattr(monitor, "send_alert", harness._send_alert)
    harness.now += HOUR
    harness.run()

    assert harness.alerted_txs() == ["0xA", "0xB"]


def test_no_cache_reads_the_lookback_window_and_saves_nothing(harness: Harness, envio: FakeEnvio) -> None:
    envio.events.append(make_event("0xA"))

    harness.run("--no-cache")
    harness.run("--no-cache")

    assert harness.alerted_txs() == ["0xA", "0xA"]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") is None


def test_skipped_telegram_send_leaves_the_flow_for_the_next_run(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    envio.events.append(make_event("0xA", block_number=100))
    envio.events.append(make_event("0xB", block_number=101))
    envio.events.append(make_event("0xC", block_number=102, flow_type="withdraw"))

    def skipping_send(alert: Alert) -> bool:
        # What send_alert does in debug mode or without credentials: no error, no delivery.
        if "[0xB]" in alert.message:
            return False
        return harness._send_alert(alert)

    monkeypatch.setattr(monitor, "send_alert", skipping_send)
    with caplog.at_level("INFO", logger="alert_large_flows"):
        harness.run()

    # The deposit stream stops at the undelivered flow; the withdraw stream still completes.
    assert harness.alerted_txs() == ["0xA", "0xC"]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(100, 0)
    assert len(harness.errors) == 1 and "Telegram skipped 1 alert" in harness.errors[0] and "0xB" in harness.errors[0]
    assert "incomplete:" in caplog.text and "complete: processed" not in caplog.text.replace("incomplete:", "")

    monkeypatch.setattr(monitor, "send_alert", harness._send_alert)
    harness.now += HOUR
    harness.run()

    assert harness.alerted_txs() == ["0xA", "0xC", "0xB"]


def test_flow_indexed_late_below_the_cursor_is_alerted_once(
    harness: Harness, envio: FakeEnvio, caplog: pytest.LogCaptureFixture
) -> None:
    envio.events.append(make_event("0xA", block_number=1000, timestamp=NOW - 600))
    envio.events.append(make_event("0xB", usd=10, block_number=1010, timestamp=NOW - 480))
    harness.run()
    assert harness.alerted_txs() == ["0xA"]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(1010, 0)

    # A large deposit shows up in an earlier block after the cursor passed it: a late
    # commit by the indexer, or a reorg that replaced the block.
    envio.events.append(make_event("0xC", block_number=1005, timestamp=NOW - 540))
    harness.now += HOUR
    with caplog.at_level("WARNING", logger="alert_large_flows"):
        harness.run()

    assert harness.alerted_txs() == ["0xA", "0xC"]
    assert "appeared at or before the cursor" in caplog.text
    # The cursor never moves back, and the re-read flows are not alerted again.
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(1010, 0)

    harness.now += HOUR
    harness.run()
    assert harness.alerted_txs() == ["0xA", "0xC"]


def test_rescan_covers_the_chain_overlap_and_forgets_older_ids() -> None:
    cursor = EventCursor(10_000, 3, NOW)

    assert monitor.rescan_start(1, cursor) == EventCursor(10_000 - 64, -1)
    assert monitor.rescan_start(1, cursor).block_timestamp == NOW - monitor.OVERLAP_FLOOR_SECONDS
    assert monitor.rescan_start(8453, cursor).block_number == 10_000 - 600
    # A first run has no block cursor: its lookback floor is the start.
    assert monitor.rescan_start(1, EventCursor(0, -1, NOW - 7200)) == EventCursor(0, -1)
    assert monitor.rescan_start(1, EventCursor(0, -1, NOW - 7200)).block_timestamp == NOW - 7200

    seen = {"old": 9_935, "edge": 9_936, "new": 10_000}
    assert monitor.seen_in_window(1, seen, cursor) == {"edge": 9_936, "new": 10_000}


def test_flow_older_than_the_overlap_is_not_read_again(harness: Harness, envio: FakeEnvio) -> None:
    envio.events.append(make_event("0xA", usd=10, block_number=5000, timestamp=NOW - 600))
    harness.run()

    envio.calls.clear()
    harness.now += HOUR
    harness.run()

    start = envio.calls[0][(1, "deposit")]
    assert (start.block_number, start.log_index) == (5000 - 64, -1)
    assert start.block_timestamp == NOW - 600 - monitor.OVERLAP_FLOOR_SECONDS


def test_total_supply_is_read_with_a_checksummed_address(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    class Client:
        def get_contract(self, address: str, _abi: list) -> Any:
            if address != to_checksum_address(address):
                raise ValueError("web3 rejects a non-checksum address")
            asked.append(address)
            return MagicMock()

        def execute(self, _call: Any) -> int:
            return 5 * 10**18

    monkeypatch.setattr(monitor.ChainManager, "get_client", lambda _chain: Client())
    monkeypatch.setattr(monitor, "_total_supply_cache", {})

    # Envio may return the vault address lowercased.
    assert monitor.get_vault_total_supply(1, WETH_MAINNET.lower(), 18) == Decimal(5)
    assert asked == [to_checksum_address(WETH_MAINNET)]


def test_backlog_left_for_the_next_run_is_not_reported_complete(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(monitor, "MAX_PAGES", 2)
    for index, tx in enumerate(("0xA", "0xB", "0xC")):
        envio.events.append(make_event(tx, block_number=100 + index))

    with caplog.at_level("INFO", logger="alert_large_flows"):
        harness.run("--page-size", "1")

    assert harness.alerted_txs() == ["0xA", "0xB"]
    assert "backlog_streams=1" in caplog.text and "incomplete:" in caplog.text
    assert "complete: processed" not in caplog.text.replace("incomplete:", "")
    assert harness.errors == []

    caplog.clear()
    harness.now += HOUR
    with caplog.at_level("INFO", logger="alert_large_flows"):
        harness.run("--page-size", "5")

    assert harness.alerted_txs() == ["0xA", "0xB", "0xC"]
    assert "complete: processed=1 alerted=1" in caplog.text


def test_rereading_the_overlap_does_not_use_up_the_page_budget(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(3):
        envio.events.append(make_event(f"0xsmall{index}", usd=10, block_number=1000 + index))
    harness.run()
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(1002, 0)

    # More already-processed events sit in the overlap than the run has pages for.
    monkeypatch.setattr(monitor, "MAX_PAGES", 2)
    envio.events.append(make_event("0xA", block_number=1003))
    harness.now += HOUR
    harness.run("--page-size", "1")

    assert harness.alerted_txs() == ["0xA"]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(1003, 0)


def test_reorg_replacement_with_the_same_event_id_is_judged(harness: Harness, envio: FakeEnvio) -> None:
    original = make_event("0xA", block_number=1000, log_index=0)
    envio.events.append(original)
    harness.run()
    assert harness.alerted_txs() == ["0xA"]

    # A reorg puts another transaction at the same block and log index: same id, different flow.
    envio.events.remove(original)
    replacement = make_event("0xB", usd=700_000, block_number=1000, log_index=0)
    assert replacement["id"] == original["id"]
    envio.events.append(replacement)
    harness.now += HOUR
    harness.run()

    assert harness.alerted_txs() == ["0xA", "0xB"]

    harness.now += HOUR
    harness.run()
    assert harness.alerted_txs() == ["0xA", "0xB"]


def test_run_stopped_between_state_writes_does_not_repeat_alerts(
    harness: Harness, envio: FakeEnvio, monkeypatch: pytest.MonkeyPatch
) -> None:
    envio.events.append(make_event("0xA", block_number=1000))
    harness.run()
    assert harness.alerted_txs() == ["0xA"]

    # 0xB is far past 0xA's overlap. The run dies after the seen ids are written, before the cursor is.
    envio.events.append(make_event("0xB", block_number=5000))
    save_cursor = monitor.save_cursor

    def interrupted(*_args: object) -> None:
        raise RuntimeError("process killed")

    monkeypatch.setattr(monitor, "save_cursor", interrupted)
    harness.now += HOUR
    with pytest.raises(RuntimeError, match="process killed"):
        harness.run()
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(1000, 0)

    monkeypatch.setattr(monitor, "save_cursor", save_cursor)
    harness.now += HOUR
    harness.run()

    # The next run reads from the old cursor again and must still know both flows.
    assert harness.alerted_txs() == ["0xA", "0xB"]
    assert load_cursor(monitor.STATE_NAMESPACE, "1:deposit") == EventCursor(5000, 0)
