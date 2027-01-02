"""Tests for the daily search for escrow tokens the issuer value leaves out."""

from collections.abc import Mapping
from unittest.mock import MagicMock

import pytest
from eth_abi import encode
from eth_utils import to_checksum_address
from web3.exceptions import ContractLogicError

from protocols.infinifi import escrow_holdings as holdings
from protocols.infinifi.escrow import ISSUER_CHECKS
from tests.infinifi_fakes import contract_client
from utils import telegram

GDADF = ISSUER_CHECKS[0]
ESCROW = to_checksum_address(GDADF.escrow)
USDC = to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")
NEW_TOKEN = to_checksum_address("0x58FF64966a89d62FfAA1b58876dd91a8eE307740")
HEAD = holdings.REVIEWED_BLOCK + 100


def _word(value: int) -> bytes:
    return encode(["uint256"], [value])


def _transfer(token: str, escrow: str = ESCROW) -> dict[str, object]:
    return {"address": token, "topics": [b"", b"", bytes(12) + bytes.fromhex(escrow[2:])]}


def _client(tokens: Mapping[str, Mapping[str, object]]) -> MagicMock:
    client = contract_client({ESCROW: {"assetToken": USDC}, **tokens})
    for contract in client.contracts.values():
        encode_call = contract.encode_abi.side_effect
        contract.encode_abi.side_effect = lambda name, args=None, _encode=encode_call: _encode(name)
    client.eth.get_logs.return_value = [_transfer(token) for token in tokens]
    return client


@pytest.fixture
def errors(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(holdings, "send_error_message", lambda message, _protocol: sent.append(message))
    return sent


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    stored: dict[str, object] = {}
    monkeypatch.setattr(holdings, "get_last_value_for_key_from_file", lambda _file, key: stored.get(key, 0))
    monkeypatch.setattr(holdings, "write_last_value_to_file", lambda _file, key, value: stored.update({key: value}))
    return stored


def test_uncounted_token_is_reported_daily_until_it_leaves(errors: list[str], state: dict[str, object]) -> None:
    client = _client({NEW_TOKEN: {"balanceOf": _word(3_002_777 * 10**12), "decimals": _word(12)}})

    holdings.check_holdings(client, HEAD)
    holdings.check_holdings(client, HEAD + 7_200)

    assert len(errors) == 2
    assert "GDADF: 3,002,777.00" in errors[0]
    assert f"https://etherscan.io/token/{NEW_TOKEN}" in errors[0]
    assert state == {}

    client.contracts[NEW_TOKEN].functions.balanceOf.return_value.call.return_value = _word(0)
    holdings.check_holdings(client, HEAD + 14_400)
    assert len(errors) == 2
    assert state == {holdings.CURSOR_KEY: HEAD + 14_400}


def test_counted_tokens_and_dust_are_not_reported(errors: list[str], state: dict[str, object]) -> None:
    counted = [USDC, GDADF.token, *GDADF.position_managers]
    tokens = {to_checksum_address(token): {"balanceOf": _word(10**24), "decimals": _word(18)} for token in counted}
    client = _client(tokens | {NEW_TOKEN: {"balanceOf": _word(39_042_293_135), "decimals": _word(18)}})

    holdings.check_holdings(client, HEAD)

    assert errors == []
    assert state == {holdings.CURSOR_KEY: HEAD}


def test_tokens_without_usable_decimals_are_reported_as_units(errors: list[str], state: dict[str, object]) -> None:
    other = to_checksum_address("0xC3AaCb558aFB635307B66FDb405188138576fc4c")
    client = _client(
        {
            NEW_TOKEN: {"balanceOf": _word(1), "decimals": ContractLogicError("execution reverted")},
            other: {"balanceOf": _word(2), "decimals": _word(2**255)},
        }
    )
    holdings.check_holdings(client, HEAD)
    assert f"1.00 of {NEW_TOKEN}" in errors[0]
    assert f"2.00 of {other}" in errors[0]


def test_long_report_is_split_so_telegram_cuts_nothing(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, object]
) -> None:
    tokens = [to_checksum_address(f"0x{number:040x}") for number in range(0x1000, 0x1000 + 35)]
    # The largest balance with no decimals makes the longest possible line.
    client = _client({token: {"balanceOf": _word(2**256 - 1), "decimals": _word(0)} for token in tokens})
    sent: list[str] = []
    monkeypatch.setenv("TELEGRAM_CHAT_ID_ERRORS", "1")
    monkeypatch.setattr(telegram, "send_telegram_message", lambda message, *_args, **_kwargs: sent.append(message))

    holdings.check_holdings(client, HEAD)

    assert len(sent) == 3
    assert all(message.startswith("[infinifi] ") for message in sent)
    assert max(len(message) for message in sent) < telegram.MAX_MESSAGE_LENGTH - 100
    assert all(sum(f"/token/{token}" in message for message in sent) == 1 for token in tokens)
    assert state == {}


def test_log_ranges_are_contiguous_and_resume_after_the_cursor(errors: list[str], state: dict[str, object]) -> None:
    client = _client({})
    cursor = holdings.REVIEWED_BLOCK + 5
    state[holdings.CURSOR_KEY] = str(cursor)
    last = cursor + holdings.LOG_RANGE_BLOCKS + 1

    holdings.check_holdings(client, last)

    filters = [call.args[0] for call in client.eth.get_logs.call_args_list]
    assert [(f["fromBlock"], f["toBlock"]) for f in filters] == [
        (cursor + 1, cursor + holdings.LOG_RANGE_BLOCKS),
        (last, last),
    ]
    assert "0x" + "0" * 24 + ESCROW[2:].lower() in filters[0]["topics"][2]

    holdings.check_holdings(client, last)  # no new blocks, no new reads
    assert client.eth.get_logs.call_count == 2


def test_failed_read_is_reported_and_keeps_the_cursor(
    monkeypatch: pytest.MonkeyPatch, errors: list[str], state: dict[str, object]
) -> None:
    client = _client({})
    client.eth.get_block.return_value = {"number": HEAD}
    client.eth.get_logs.side_effect = ValueError("range too large")
    monkeypatch.setattr(holdings.ChainManager, "get_client", lambda _chain: client)

    holdings.main()

    assert len(errors) == 1 and "range too large" in errors[0]
    assert state == {}
