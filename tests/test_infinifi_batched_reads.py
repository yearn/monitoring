"""InfiniFi readers fetch their on-chain values in batches, not call by call."""

from collections.abc import Mapping
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from eth_utils import to_checksum_address
from web3.exceptions import ContractLogicError

from protocols.infinifi import pendle
from protocols.infinifi.common import (
    FARM_REGISTRY,
    LOCKING_CONTROLLER,
    REDEEM_CONTROLLER,
    UNWINDING_MODULE,
    batch_call,
)
from protocols.infinifi.junior import EscrowBook, read_books, read_junior_total, read_junior_totals
from protocols.infinifi.redemptions import RedemptionQueue, fetch_redemption_queue
from tests.infinifi_fakes import FakeBatch, contract_client
from utils.multicall import MULTICALL3_ADDRESS

BLOCK = 26_000_000
FARM_A = to_checksum_address("0x" + "a1" * 20)
FARM_B = to_checksum_address("0x" + "b2" * 20)
FARM_C = to_checksum_address("0x" + "c3" * 20)
ESCROW_A = to_checksum_address("0x" + "e1" * 20)
ESCROW_B = to_checksum_address("0x" + "e2" * 20)
USDC = to_checksum_address("0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48")
OTHER = to_checksum_address("0x88887bE419578051FF9F4eb6C858A951921D8888")
PT = to_checksum_address("0x" + "d4" * 20)
NO_ESCROW = ContractLogicError("execution reverted")

USDC_TOKEN = {"symbol": "USDC", "decimals": 6}
OTHER_TOKEN = {"symbol": "stcUSD", "decimals": 18}


def _farm(escrow: object, asset: str, assets: object) -> dict[str, object]:
    return {"escrow": escrow, "assetToken": asset, "assets": assets}


def _books_client(farms: Mapping[str, Mapping[str, object]], multicall: bool = True) -> MagicMock:
    return contract_client(
        {FARM_REGISTRY: {"getTypeFarms": list(farms)}, USDC: USDC_TOKEN, OTHER: OTHER_TOKEN, **farms},
        multicall=multicall,
    )


def test_books_take_one_multicall_and_two_batches_and_read_a_shared_asset_once() -> None:
    client = _books_client(
        {
            FARM_A: _farm(ESCROW_A, USDC, 2_000_000 * 10**6),
            FARM_B: _farm(ESCROW_B, USDC, 500_000 * 10**6),
        }
    )

    books, secondary = read_books(client, BLOCK)

    assert books == [
        EscrowBook(FARM_A, ESCROW_A, Decimal(2_000_000)),
        EscrowBook(FARM_B, ESCROW_B, Decimal(500_000)),
    ]
    assert secondary == Decimal(0)
    # assetToken() + assets(), then symbol() + decimals(); escrow() goes through Multicall3.
    assert client.execute_batch.call_count == 2
    client.contracts[MULTICALL3_ADDRESS].functions.aggregate3.assert_called_once()
    for farm in (FARM_A, FARM_B):
        client.contracts[farm].functions.escrow.return_value.call.assert_called_once_with(block_identifier=BLOCK)
        client.contracts[farm].functions.assets.return_value.call.assert_called_once_with(block_identifier=BLOCK)
    client.contracts[USDC].functions.symbol.return_value.call.assert_called_once_with(block_identifier=BLOCK)


def test_farm_without_escrow_counts_as_secondary_or_is_skipped_when_unpriced() -> None:
    client = _books_client(
        {
            FARM_A: _farm(ESCROW_A, USDC, 2_000_000 * 10**6),
            FARM_B: _farm(NO_ESCROW, USDC, 300_000 * 10**6),
            FARM_C: _farm(NO_ESCROW, OTHER, 7 * 10**24),
        }
    )

    books, secondary = read_books(client, BLOCK)

    assert books == [EscrowBook(FARM_A, ESCROW_A, Decimal(2_000_000))]
    assert secondary == Decimal(300_000)


def test_escrows_are_read_per_farm_when_the_multicall_fails() -> None:
    client = _books_client(
        {
            FARM_A: _farm(ESCROW_A, USDC, 2_000_000 * 10**6),
            FARM_B: _farm(NO_ESCROW, USDC, 300_000 * 10**6),
        },
        multicall=False,
    )

    books, secondary = read_books(client, BLOCK)

    assert books == [EscrowBook(FARM_A, ESCROW_A, Decimal(2_000_000))]
    assert secondary == Decimal(300_000)


def test_escrow_failure_that_is_not_a_revert_surfaces_the_multicall_error() -> None:
    client = _books_client({FARM_A: _farm(RuntimeError("rpc down"), USDC, 1)}, multicall=False)

    # The fake has no Multicall3, so the multicall's own error is a KeyError. A farm
    # that then fails for a reason other than a revert must not read as "no escrow".
    with pytest.raises(KeyError):
        read_books(client, BLOCK)


@pytest.mark.parametrize(
    ("return_data", "has_escrow"),
    [
        (bytes(12) + bytes.fromhex(ESCROW_A[2:]), True),
        # web3 decodes the first word and ignores what follows it.
        (bytes(12) + bytes.fromhex(ESCROW_A[2:]) + bytes(32), True),
        # Non-zero padding is not an address: web3 raises BadFunctionCallOutput.
        (b"\x01" + bytes(11) + bytes.fromhex(ESCROW_A[2:]), False),
        (bytes(11) + bytes.fromhex(ESCROW_A[2:]), False),
        (b"", False),
    ],
)
def test_escrow_return_data_is_abi_decoded(return_data: bytes, has_escrow: bool) -> None:
    client = _books_client({FARM_A: _farm(return_data, USDC, 2_000_000 * 10**6)})

    books, secondary = read_books(client, BLOCK)

    if has_escrow:
        assert books == [EscrowBook(FARM_A, ESCROW_A, Decimal(2_000_000))]
        assert secondary == Decimal(0)
    else:
        assert books == []
        assert secondary == Decimal(2_000_000)


@pytest.mark.parametrize("short_batch", [1, 2])
def test_short_batch_response_reads_each_farm_on_its_own(short_batch: int) -> None:
    client = _books_client(
        {
            FARM_A: _farm(ESCROW_A, USDC, 2_000_000 * 10**6),
            FARM_B: _farm(ESCROW_B, USDC, 500_000 * 10**6),
        }
    )
    executed: list[int] = []

    def drop_last_result(batch: FakeBatch) -> list[object]:
        executed.append(len(batch.items))
        return batch.items[:-1] if len(executed) == short_batch else list(batch.items)

    client.execute_batch.side_effect = drop_last_result

    books, secondary = read_books(client, BLOCK)

    assert books == [
        EscrowBook(FARM_A, ESCROW_A, Decimal(2_000_000)),
        EscrowBook(FARM_B, ESCROW_B, Decimal(500_000)),
    ]
    assert secondary == Decimal(0)


def test_batch_call_rejects_a_short_response() -> None:
    client = contract_client({USDC: USDC_TOKEN})
    client.execute_batch.side_effect = lambda batch: batch.items[:-1]
    token = client.contracts[USDC].functions

    with pytest.raises(RuntimeError, match="Expected 2 batch results at block 26000000, got 1"):
        batch_call(client, [token.symbol(), token.decimals()], BLOCK)


def test_escrow_farm_with_an_unknown_asset_fails_the_read() -> None:
    client = _books_client({FARM_A: _farm(ESCROW_A, OTHER, 7 * 10**24)})

    with pytest.raises(ValueError, match="stcUSD .* is not a known USD stable"):
        read_books(client, BLOCK)


def test_failed_batch_reads_each_farm_on_its_own() -> None:
    client = _books_client(
        {
            FARM_A: _farm(ESCROW_A, USDC, 2_000_000 * 10**6),
            FARM_B: _farm(NO_ESCROW, USDC, ContractLogicError("assets reverted")),
        }
    )

    books, secondary = read_books(client, BLOCK)

    assert books == [EscrowBook(FARM_A, ESCROW_A, Decimal(2_000_000))]
    assert secondary == Decimal(0)


def test_failed_batch_still_raises_for_an_unreadable_escrow_farm() -> None:
    client = _books_client({FARM_A: _farm(ESCROW_A, USDC, ContractLogicError("assets reverted"))})

    with pytest.raises(ContractLogicError, match="assets reverted"):
        read_books(client, BLOCK)


def test_junior_totals_share_one_batch() -> None:
    client = contract_client(
        {LOCKING_CONTROLLER: {"globalReceiptToken": 3 * 10**18}, UNWINDING_MODULE: {"totalReceiptTokens": 4 * 10**18}}
    )

    assert read_junior_totals(client, BLOCK) == (3 * 10**18, 4 * 10**18)
    assert client.execute_batch.call_count == 1
    assert read_junior_total(client, BLOCK) == 7 * 10**18


def test_redemption_queue_is_read_in_two_batches() -> None:
    enqueued = 5_000_000 * 10**18
    client = contract_client(
        {
            REDEEM_CONTROLLER: {
                "assetToken": USDC,
                "totalEnqueuedRedemptions": enqueued,
                "queueLength": 2,
                "totalPendingClaims": 100 * 10**6,
                "receiptToAsset": 4_900_000 * 10**6,
            },
            USDC: USDC_TOKEN,
        }
    )

    queue = fetch_redemption_queue(client, BLOCK)

    assert queue == RedemptionQueue(2, 100 * 10**6, enqueued, 6, 4_900_000 * 10**6)
    assert queue.unfunded_usd == Decimal(4_900_000)
    assert client.execute_batch.call_count == 2
    client.contracts[REDEEM_CONTROLLER].functions.receiptToAsset.assert_called_once_with(enqueued)


def test_empty_redemption_queue_skips_the_conversion() -> None:
    client = contract_client(
        {
            REDEEM_CONTROLLER: {
                "assetToken": USDC,
                "totalEnqueuedRedemptions": 0,
                "queueLength": 0,
                "totalPendingClaims": 0,
            },
            USDC: USDC_TOKEN,
        }
    )

    assert fetch_redemption_queue(client, BLOCK) == RedemptionQueue(0, 0, 0, 6, 0)
    client.contracts[REDEEM_CONTROLLER].functions.receiptToAsset.assert_not_called()


def _pendle_client(asset: str) -> MagicMock:
    return contract_client(
        {
            pendle.FARM: {"assetToken": asset, "PT": PT, "maturity": 1_796_860_800, "assets": 9_000_000 * 10**6},
            USDC: USDC_TOKEN,
            OTHER: OTHER_TOKEN,
            PT: {"decimals": 18, "balanceOf": 8_500_000 * 10**18, "symbol": "PT-reUSD-10DEC2026"},
        }
    )


def test_pendle_position_is_read_in_two_batches() -> None:
    client = _pendle_client(USDC)

    assert pendle._read(client, BLOCK) == (
        1_796_860_800,
        Decimal(9_000_000),
        6,
        Decimal(8_500_000),
        "PT-reUSD-10DEC2026",
    )
    assert client.execute_batch.call_count == 2
    client.contracts[PT].functions.balanceOf.assert_called_once_with(pendle.FARM)


def test_pendle_farm_with_an_unknown_asset_fails_the_read() -> None:
    with pytest.raises(ValueError, match="stcUSD is not a known USD stable"):
        pendle._read(_pendle_client(OTHER), BLOCK)
