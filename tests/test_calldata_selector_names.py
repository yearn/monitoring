"""bytes4 arguments are named from the verified ABI of an address argument in the same call."""

import unittest
from unittest.mock import patch

from tests.cap_access_fixtures import ACCESS, DELEGATION, REGISTER_NETWORK, TIMELOCK, calldata, sel
from utils.calldata import decoder
from utils.calldata.decoder import decode_calldata, format_call_lines


class TestSelectorNames(unittest.TestCase):
    """bytes4 arguments are named from the ABI of an address argument in the same call."""

    GRANT = calldata(
        "grantAccess(bytes4,address,address)",
        ["bytes4", "address", "address"],
        [REGISTER_NETWORK, DELEGATION, TIMELOCK],
    )

    def _abi(self, _chain_id: int, address: str, selector: str) -> str | None:
        if address.lower() == ACCESS.lower() and selector == sel("grantAccess(bytes4,address,address)"):
            return "grantAccess(bytes4,address,address)"
        if address.lower() == DELEGATION.lower() and selector == "0x184aa723":
            return "registerNetwork(address)"
        return None

    def test_selector_named_from_contract_argument(self) -> None:
        with patch.object(decoder, "_resolve_signature_via_abi", side_effect=self._abi):
            call = decode_calldata(self.GRANT, chain_id=1, target=ACCESS)
        assert call is not None
        name = call.selector_name(REGISTER_NETWORK)
        assert name is not None
        self.assertEqual((name.signature, name.contract), ("registerNetwork(address)", DELEGATION))
        self.assertEqual(name.source, "verified ABI")

    def test_telegram_line_shows_function(self) -> None:
        with patch.object(decoder, "_resolve_signature_via_abi", side_effect=self._abi):
            lines = format_call_lines(self.GRANT, chain_id=1, target=ACCESS)
        self.assertIn("├ bytes4: `0x184aa723` → `registerNetwork(address)`", lines[1])

    def test_grantee_abi_never_names_the_selector(self) -> None:
        """When the permission target's ABI misses, the grantee's ABI must not name the function."""

        def grantee_only(_chain_id: int, address: str, selector: str) -> str | None:
            if address.lower() == TIMELOCK.lower() and selector == "0x184aa723":
                return "registerNetwork(address)"
            return self._abi(_chain_id, address, selector) if address.lower() == ACCESS.lower() else None

        with (
            patch.object(decoder, "_resolve_signature_via_abi", side_effect=grantee_only),
            patch.object(decoder, "is_selector_resolvable_offline", return_value=False),
        ):
            call = decode_calldata(self.GRANT, chain_id=1, target=ACCESS)
        assert call is not None
        self.assertIsNone(call.selector_name(REGISTER_NETWORK))

    def test_selector_table_name_is_marked_unverified(self) -> None:
        def target_only(_chain_id: int, address: str, selector: str) -> str | None:
            return self._abi(_chain_id, address, selector) if address.lower() == ACCESS.lower() else None

        with (
            patch.object(decoder, "_resolve_signature_via_abi", side_effect=target_only),
            patch.object(decoder, "is_selector_resolvable_offline", return_value=True),
            patch.object(decoder, "resolve_selector", return_value="registerNetwork(address)"),
        ):
            lines = format_call_lines(self.GRANT, chain_id=1, target=ACCESS)
        self.assertIn("→ `registerNetwork(address)` (unverified)", lines[1])

    def test_no_chain_means_no_lookup(self) -> None:
        with (
            patch.object(decoder, "_resolve_signature_via_abi") as abi,
            patch.object(decoder, "resolve_selector", return_value="grantAccess(bytes4,address,address)"),
        ):
            call = decode_calldata(self.GRANT)
        assert call is not None
        self.assertEqual(call.selector_names, ())
        abi.assert_not_called()

    def test_lone_bytes4_is_not_named(self) -> None:
        """supportsInterface(bytes4) carries an interface id, not a selector."""
        data = calldata("supportsInterface(bytes4)", ["bytes4"], [bytes.fromhex("01ffc9a7")])
        with patch.object(decoder, "_resolve_signature_via_abi", return_value="supportsInterface(bytes4)"):
            call = decode_calldata(data, chain_id=1, target=ACCESS)
        assert call is not None
        self.assertEqual(call.selector_names, ())


if __name__ == "__main__":
    unittest.main()
