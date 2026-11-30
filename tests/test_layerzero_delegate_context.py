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

    def test_non_oapp_is_skipped(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = mock_chain({}, CODE)
        self.assertEqual(resolve_layerzero_delegate_context("cap", 1, [(LOCKBOX, self.CALL)]), [])


if __name__ == "__main__":
    unittest.main()
