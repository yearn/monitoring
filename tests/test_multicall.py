import json
from types import SimpleNamespace
from typing import Any

import pytest
from eth_abi import encode
from web3 import Web3

import utils.multicall as multicall

CUSD = "0xcCcc62962d17b8914c62D74FfB843d73B2a3cccC"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
BLOCK = 23_456_789


type Encoded = list[tuple[str, bool, str]]


def make_client(
    results: list[tuple[bool, bytes]], sent: list[Encoded] | None = None, blocks: list[int] | None = None
) -> SimpleNamespace:
    """Fake client whose Multicall3 returns ``results`` and records what was sent."""

    class Aggregate:
        def __init__(self, calls: Encoded) -> None:
            if sent is not None:
                sent.append(calls)

        def call(self, *, block_identifier: int) -> list[tuple[bool, bytes]]:
            if blocks is not None:
                blocks.append(block_identifier)
            return results

    fake_multicall = SimpleNamespace(functions=SimpleNamespace(aggregate3=Aggregate))
    return SimpleNamespace(eth=SimpleNamespace(contract=lambda **_kwargs: fake_multicall))


@pytest.fixture
def ctoken() -> Any:
    """Offline cUSD contract that can encode and decode its ABI."""
    with open("protocols/cap/abi/CToken.json") as handle:
        return Web3().eth.contract(address=Web3.to_checksum_address(CUSD), abi=json.load(handle))


def test_aggregate3_encodes_overloads_and_decodes_results(ctoken: Any) -> None:
    sent: list[Encoded] = []
    blocks: list[int] = []
    client = make_client(
        [
            (True, encode(["bool"], [True])),
            (True, encode(["address[]"], [[USDC.lower()]])),
            (True, encode(["uint256"], [7])),
        ],
        sent,
        blocks,
    )
    calls = [
        multicall.Call(ctoken, "paused(address)", (USDC,)),
        multicall.Call(ctoken, "assets"),
        multicall.Call(ctoken, "totalSupplies", (USDC,)),
    ]

    assert multicall.aggregate3(client, calls, BLOCK) == [True, [USDC], 7]
    [encoded] = sent
    assert blocks == [BLOCK]
    assert [(target, allow) for target, allow, _ in encoded] == [(CUSD, False)] * 3
    assert encoded[0][2].startswith("0x" + Web3.keccak(text="paused(address)")[:4].hex())
    assert encoded[1][2] == "0x" + Web3.keccak(text="assets()")[:4].hex()


def test_aggregate3_returns_tuple_for_several_outputs(ctoken: Any) -> None:
    client = make_client([(True, encode(["uint256", "uint256"], [3, 4]))])

    assert multicall.aggregate3(client, [multicall.Call(ctoken, "getMintAmount(address,uint256)", (USDC, 1))], 1) == [
        (3, 4)
    ]


def test_allowed_failure_returns_none_and_other_failures_raise(ctoken: Any) -> None:
    allowed = multicall.Call(ctoken, "totalSupply", allow_failure=True)
    required = multicall.Call(ctoken, "totalSupply")

    assert multicall.aggregate3(make_client([(False, b"")]), [allowed], 1) == [None]
    assert multicall.aggregate3(make_client([(True, b"")]), [allowed], 1) == [None]
    with pytest.raises(multicall.MulticallError, match="reverted: totalSupply"):
        multicall.aggregate3(make_client([(False, b"")]), [required], 1)
    with pytest.raises(multicall.MulticallError, match="Could not decode totalSupply"):
        multicall.aggregate3(make_client([(True, b"")]), [required], 1)


def test_result_count_mismatch_raises(ctoken: Any) -> None:
    with pytest.raises(multicall.MulticallError, match="Expected 1 multicall results"):
        multicall.aggregate3(make_client([]), [multicall.Call(ctoken, "totalSupply")], 1)


def test_empty_call_list_makes_no_request() -> None:
    assert multicall.aggregate3(SimpleNamespace(), [], 1) == []


def test_aggregate3_sends_raw_calldata_and_decodes_output_types(ctoken: Any) -> None:
    sent: list[Encoded] = []
    client = make_client([(True, encode(["uint256", "uint256"], [9, 8]))], sent)
    raw = multicall.Call(
        ctoken,
        "oracleAdapter",
        data=bytes.fromhex("01020304"),
        output_types=("uint256", "uint256"),
        allow_failure=True,
    )

    assert multicall.aggregate3(client, [raw], BLOCK) == [(9, 8)]
    assert sent[0][0][1] is True
    assert sent[0][0][2] == "0x01020304"


def test_block_number_call_reads_the_block_inside_the_multicall() -> None:
    call = multicall.block_number_call(SimpleNamespace(eth=Web3().eth))

    assert call.contract.address == multicall.MULTICALL3_ADDRESS
    assert multicall._calldata(call) == "0x" + Web3.keccak(text="getBlockNumber()")[:4].hex()
    assert multicall._decode(call, encode(["uint256"], [BLOCK])) == BLOCK
