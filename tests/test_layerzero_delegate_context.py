"""Tests for the LayerZero ``setDelegate`` adapter."""

import unittest
from unittest.mock import MagicMock, patch

from eth_abi import encode as abi_encode

from tests.cap_access_fixtures import (
    CODE,
    ENDPOINT,
    LOCKBOX,
    MULTISIG,
    TIMELOCK,
    calldata,
    mock_chain,
    safe,
    sel,
    timelock,
)
from utils.calldata.decoder import DecodedCall
from utils.llm import control_transfer_context, layerzero_delegate_context
from utils.llm.control_transfer_context import ZERO_ADDRESS
from utils.llm.layerzero_delegate_context import resolve_layerzero_delegate_context


@patch.object(layerzero_delegate_context, "get_contract_label", return_value="")
@patch.object(control_transfer_context, "get_contract_label", return_value="")
@patch.object(layerzero_delegate_context, "ChainManager")
class TestLayerZeroDelegate(unittest.TestCase):
    CALL = DecodedCall("setDelegate", "setDelegate(address)", [("address", TIMELOCK)])

    def _client(self, current: str, owner: str) -> MagicMock:
        delegates = calldata("delegates(address)", ["address"], [LOCKBOX])
        responses = {
            (LOCKBOX, sel("endpoint()")): abi_encode(["address"], [ENDPOINT]),
            (LOCKBOX, sel("owner()")): abi_encode(["address"], [owner]),
            (ENDPOINT, delegates): abi_encode(["address"], [current]),
            **safe(MULTISIG, 3, 5),
            **timelock(TIMELOCK, 86400, MULTISIG),
        }
        return mock_chain(responses, CODE)

    def test_delegate_moves_to_owner_timelock(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = self._client(current=MULTISIG, owner=TIMELOCK)

        (context,) = resolve_layerzero_delegate_context("cap", 1, [(LOCKBOX, self.CALL)])

        assert context.current is not None
        self.assertEqual(context.current.kind, "safe")
        self.assertEqual(context.new.kind, "timelock")
        prompt = "\n".join(context.lines())
        self.assertIn("After this the delegate is the owner", prompt)
        self.assertIn(f"Until it executes, {MULTISIG} can change", prompt)
        self.assertEqual(context.labels[ENDPOINT], "LayerZero EndpointV2")

    def test_delegate_away_from_owner_is_flagged(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = self._client(current=MULTISIG, owner=MULTISIG)

        (context,) = resolve_layerzero_delegate_context("cap", 1, [(LOCKBOX, self.CALL)])

        self.assertIn("differs from the owner", "\n".join(context.lines()))

    def test_batch_is_modelled_in_order(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = self._client(current=MULTISIG, owner=TIMELOCK)
        to_multisig = DecodedCall("setDelegate", "setDelegate(address)", [("address", MULTISIG)])
        calls = [(LOCKBOX, self.CALL), (LOCKBOX, to_multisig), (LOCKBOX, self.CALL)]

        contexts = resolve_layerzero_delegate_context("cap", 1, calls)

        self.assertEqual([c.new.address for c in contexts], [TIMELOCK, MULTISIG, TIMELOCK])
        self.assertEqual([c.current.address for c in contexts if c.current], [MULTISIG, TIMELOCK, MULTISIG])
        self.assertNotIn("no change", "\n".join(contexts[1].lines()))
        self.assertIn("setDelegate call 3 of 3", "\n".join(contexts[2].lines()))

    def test_zero_delegate_is_cleared(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = self._client(current=MULTISIG, owner=TIMELOCK)
        clear = DecodedCall("setDelegate", "setDelegate(address)", [("address", ZERO_ADDRESS)])

        (context,) = resolve_layerzero_delegate_context("cap", 1, [(LOCKBOX, clear)])

        prompt = "\n".join(context.lines())
        self.assertIn("This CLEARS the delegate", prompt)
        self.assertIn(f"{MULTISIG} loses direct access", prompt)
        self.assertNotIn("acts outside its control", prompt)
        self.assertNotIn(ZERO_ADDRESS, context.addresses)

    def test_zero_to_zero_is_no_change(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = self._client(current=ZERO_ADDRESS, owner=TIMELOCK)
        clear = DecodedCall("setDelegate", "setDelegate(address)", [("address", ZERO_ADDRESS)])

        (context,) = resolve_layerzero_delegate_context("cap", 1, [(LOCKBOX, clear)])

        self.assertIn("already has no delegate", "\n".join(context.lines()))

    def test_non_oapp_is_skipped(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = mock_chain({}, CODE)
        self.assertEqual(resolve_layerzero_delegate_context("cap", 1, [(LOCKBOX, self.CALL)]), [])


if __name__ == "__main__":
    unittest.main()
