"""Tests for listing the other timelock operations scheduled in the same transaction."""

import unittest
from unittest.mock import MagicMock, patch

from tests.cap_access_fixtures import ACCESS, MULTISIG, ORACLE, SET_STALENESS, access_call, calldata
from utils.llm import sibling_operations
from utils.llm.sibling_operations import SiblingOperation, format_sibling_operations


@patch.object(sibling_operations, "get_contract_label", return_value="")
class TestSiblingOperations(unittest.TestCase):
    def test_lists_sibling_calls_with_selector_names(self, _label: MagicMock) -> None:
        data = calldata(
            "revokeAccess(bytes4,address,address)", ["bytes4", "address", "address"], [SET_STALENESS, ORACLE, MULTISIG]
        )
        decoded = access_call("revokeAccess", SET_STALENESS, ORACLE, MULTISIG, "setStaleness(address,uint256)")
        with patch.object(sibling_operations, "decode_calldata", return_value=decoded):
            text = format_sibling_operations(1, [SiblingOperation("0x4b0f", ((ACCESS, data),))])
        self.assertIn("- Operation 0x4b0f:", text)
        self.assertIn(f"revokeAccess(0xf7322013 = setStaleness(address,uint256), {ORACLE}, {MULTISIG})", text)

    def test_no_siblings_is_empty(self, _label: MagicMock) -> None:
        self.assertEqual(format_sibling_operations(1, []), "")


if __name__ == "__main__":
    unittest.main()
