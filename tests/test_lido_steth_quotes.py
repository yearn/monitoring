from unittest.mock import Mock

import pytest
from web3 import Web3
from web3.exceptions import ProviderConnectionError

from protocols.lido.steth import quotes as reader
from utils.web3_wrapper import Web3Client

BLOCK = 26_550_395
WRAPPED_AMOUNT = 80 * reader.WEI_PER_ETH


@pytest.fixture
def quote_rpc(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, Web3]:
    """Capture eth_call while using Web3's real contract encoders and decoders."""
    web3 = Web3()
    rpc = Mock()
    monkeypatch.setattr(web3.eth, "call", rpc)
    client = Mock(spec=Web3Client)
    client.get_contract.side_effect = lambda address, abi: web3.eth.contract(address=address, abi=abi)
    return client, rpc, web3


def _encoded_batch(web3: Web3, *results: tuple[bool, bytes]) -> bytes:
    """Encode the aggregate3 response returned by a provider."""
    return web3.codec.encode(["(bool,bytes)[]"], [results])


@pytest.mark.parametrize("partial", [False, True])
def test_read_quotes_batches_independent_reads_and_checks_full_fill(
    quote_rpc: tuple[Mock, Mock, Web3], partial: bool
) -> None:
    """Ignore individual reverts and only use a Uniswap quote above the price limit."""
    client, rpc, web3 = quote_rpc
    valid = (True, reader.WEI_PER_ETH.to_bytes(32, "big"))
    wrapped = (True, WRAPPED_AMOUNT.to_bytes(32, "big"))
    price_after = reader.UNISWAP_MIN_PRICE_LIMIT + (0 if partial else 1)
    uniswap_output = 99 * reader.WEI_PER_ETH
    rpc.side_effect = [
        _encoded_batch(web3, valid, (False, b"revert"), valid, (True, b""), wrapped),
        web3.codec.encode(["uint256", "uint160", "uint32", "uint256"], [uniswap_output, price_after, 0, 0]),
    ]

    assert reader.read_quotes(client, BLOCK) == {
        (reader.CURVE, 1): reader.WEI_PER_ETH,
        (reader.CURVE, 100): None,
        (reader.CURVE, 1000): reader.WEI_PER_ETH,
        (reader.CURVE_NG, 1000): None,
        (reader.UNISWAP, 100): None if partial else uniswap_output,
    }

    first, second = rpc.call_args_list
    assert first.kwargs["block_identifier"] == second.kwargs["block_identifier"] == BLOCK
    assert first.args[0]["to"] == reader.MULTICALL3_ADDRESS
    batch = web3.eth.contract(abi=reader.ABI_MULTICALL3)
    _, batch_args = batch.decode_function_input(first.args[0]["data"])
    calls = batch_args["calls"]
    assert [call["target"] for call in calls] == [
        reader.CURVE_POOL_ADDRESS,
        reader.CURVE_POOL_ADDRESS,
        reader.CURVE_POOL_ADDRESS,
        reader.CURVE_NG_POOL_ADDRESS,
        reader.WSTETH_ADDRESS,
    ]
    assert all(call["allowFailure"] for call in calls)
    assert second.args[0]["to"] == reader.UNISWAP_QUOTER_ADDRESS
    quoter = web3.eth.contract(abi=reader.ABI_UNISWAP_QUOTER)
    _, swap_args = quoter.decode_function_input(second.args[0]["data"])
    assert swap_args["params"]["amountIn"] == WRAPPED_AMOUNT


def test_read_quotes_skips_uniswap_when_wrapper_fails(quote_rpc: tuple[Mock, Mock, Web3]) -> None:
    """Keep Curve quotes when wstETH conversion is unavailable."""
    client, rpc, web3 = quote_rpc
    valid = (True, reader.WEI_PER_ETH.to_bytes(32, "big"))
    rpc.return_value = _encoded_batch(web3, valid, valid, valid, valid, (False, b"revert"))

    results = reader.read_quotes(client, BLOCK)
    assert results[reader.CURVE, 1000] == reader.WEI_PER_ETH
    assert results[reader.UNISWAP, 100] is None
    rpc.assert_called_once()


def test_read_quotes_does_not_fan_out_after_rpc_outage(quote_rpc: tuple[Mock, Mock, Web3]) -> None:
    """Propagate the failure after provider retries without issuing more reads."""
    client, rpc, _ = quote_rpc
    rpc.side_effect = ProviderConnectionError("All providers failed")

    with pytest.raises(ProviderConnectionError, match="All providers failed"):
        reader.read_quotes(client, BLOCK)
    rpc.assert_called_once()
