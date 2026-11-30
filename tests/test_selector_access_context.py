"""Tests for the selector-scoped access adapter (Cap ``grantAccess`` / ``revokeAccess``)."""

import unittest
from collections.abc import Mapping
from unittest.mock import MagicMock, patch

from eth_abi import encode as abi_encode

from tests.cap_access_fixtures import (
    ACCESS,
    CODE,
    DELEGATION,
    MULTISIG,
    ORACLE,
    REGISTER_NETWORK,
    SET_STALENESS,
    TIMELOCK,
    access_call,
    calldata,
    mock_chain,
    role_getter,
    role_id,
    role_members,
    safe,
    timelock,
)
from utils.calldata.decoder import DecodedCall, SelectorName
from utils.llm import control_transfer_context, selector_access_context
from utils.llm.selector_access_context import format_selector_access_prompt, resolve_selector_access_context


@patch.object(selector_access_context, "_source_for", return_value="")
@patch.object(selector_access_context, "get_contract_label", return_value="")
@patch.object(control_transfer_context, "get_contract_label", return_value="")
@patch.object(selector_access_context, "ChainManager")
class TestSelectorAccess(unittest.TestCase):
    def _client(self, extra: Mapping[tuple[str, str], bytes]) -> MagicMock:
        return mock_chain({**safe(MULTISIG, 3, 5), **timelock(TIMELOCK, 86400, MULTISIG), **extra}, CODE)

    def test_move_to_timelock_before_and_after(self, cm: MagicMock, *_: MagicMock) -> None:
        role = role_id(REGISTER_NETWORK, DELEGATION)
        cm.get_client.return_value = self._client(
            {**role_getter(REGISTER_NETWORK, DELEGATION), **role_members(role, [MULTISIG])}
        )
        calls = [
            (ACCESS, access_call("grantAccess", REGISTER_NETWORK, DELEGATION, TIMELOCK, "registerNetwork(address)")),
            (ACCESS, access_call("revokeAccess", REGISTER_NETWORK, DELEGATION, MULTISIG, "registerNetwork(address)")),
        ]

        (context,) = resolve_selector_access_context("cap", 1, calls)

        self.assertEqual(context.holders_before, (MULTISIG,))
        self.assertEqual(context.holders_after(), (TIMELOCK,))
        prompt = format_selector_access_prompt([context])
        self.assertIn("registerNetwork(address) [0x184aa723]", prompt)
        self.assertIn("TimelockController with a 1d minimum delay", prompt)
        self.assertIn("a proposer is 0xb8FC49402dF3ee4f8587268FB89fda4d621a8793", prompt)
        self.assertEqual(context.labels[TIMELOCK], "TimelockController, 1d delay")

    def test_revoke_keeps_other_holder(self, cm: MagicMock, *_: MagicMock) -> None:
        role = role_id(SET_STALENESS, ORACLE)
        cm.get_client.return_value = self._client(
            {**role_getter(SET_STALENESS, ORACLE), **role_members(role, [MULTISIG, TIMELOCK])}
        )
        call = access_call("revokeAccess", SET_STALENESS, ORACLE, MULTISIG, "setStaleness(address,uint256)")

        (context,) = resolve_selector_access_context("cap", 1, [(ACCESS, call)])

        self.assertEqual(context.holders_after(), (TIMELOCK,))
        self.assertIn("stays callable after the revocation", format_selector_access_prompt([context]))

    def test_last_holder_revoked_is_flagged(self, cm: MagicMock, *_: MagicMock) -> None:
        role = role_id(SET_STALENESS, ORACLE)
        cm.get_client.return_value = self._client(
            {**role_getter(SET_STALENESS, ORACLE), **role_members(role, [MULTISIG])}
        )
        call = access_call("revokeAccess", SET_STALENESS, ORACLE, MULTISIG, "setStaleness(address,uint256)")

        (context,) = resolve_selector_access_context("cap", 1, [(ACCESS, call)])

        self.assertEqual(context.holders_after(), ())
        self.assertIn("NO HOLDER REMAINS", format_selector_access_prompt([context]))

    def test_non_enumerable_checks_named_accounts(self, cm: MagicMock, *_: MagicMock) -> None:
        role = role_id(SET_STALENESS, ORACLE)
        has_role = {
            (ACCESS, calldata("hasRole(bytes32,address)", ["bytes32", "address"], [role, account])): abi_encode(
                ["bool"], [held]
            )
            for account, held in ((MULTISIG, True), (TIMELOCK, False))
        }
        cm.get_client.return_value = self._client({**role_getter(SET_STALENESS, ORACLE), **has_role})
        calls = [
            (ACCESS, access_call("grantAccess", SET_STALENESS, ORACLE, TIMELOCK, "setStaleness(address,uint256)")),
            (ACCESS, access_call("revokeAccess", SET_STALENESS, ORACLE, MULTISIG, "setStaleness(address,uint256)")),
        ]

        (context,) = resolve_selector_access_context("cap", 1, calls)

        self.assertFalse(context.complete)
        self.assertEqual(context.holders_before, (MULTISIG,))
        self.assertIn("Other holders may exist", format_selector_access_prompt([context]))

    def test_without_role_getter_returns_nothing(self, cm: MagicMock, *_: MagicMock) -> None:
        cm.get_client.return_value = self._client({})
        call = access_call("grantAccess", SET_STALENESS, ORACLE, TIMELOCK, "setStaleness(address,uint256)")
        self.assertEqual(resolve_selector_access_context("cap", 1, [(ACCESS, call)]), [])

    def test_direct_revoke_role_counts(self, cm: MagicMock, *_: MagicMock) -> None:
        role = role_id(SET_STALENESS, ORACLE)
        cm.get_client.return_value = self._client(
            {**role_getter(SET_STALENESS, ORACLE), **role_members(role, [MULTISIG, TIMELOCK])}
        )
        revoke_role = DecodedCall(
            "revokeRole", "revokeRole(bytes32,address)", [("bytes32", role), ("address", TIMELOCK)]
        )
        calls = [
            (ACCESS, access_call("revokeAccess", SET_STALENESS, ORACLE, MULTISIG, "setStaleness(address,uint256)")),
            (ACCESS, revoke_role),
        ]

        (context,) = resolve_selector_access_context("cap", 1, calls)

        self.assertEqual(context.holders_after(), ())
        prompt = format_selector_access_prompt([context])
        self.assertIn("NO HOLDER REMAINS", prompt)
        self.assertIn("(revokeRole)", prompt)
        self.assertNotIn("stays callable", prompt)

    def test_roles_come_from_positions_not_abi_match(self, cm: MagicMock, *_: MagicMock) -> None:
        # The selector was named from the grantee's ABI (the target's lookup missed).
        role = role_id(REGISTER_NETWORK, DELEGATION)
        cm.get_client.return_value = self._client(
            {**role_getter(REGISTER_NETWORK, DELEGATION), **role_members(role, [MULTISIG])}
        )
        call = DecodedCall(
            "grantAccess",
            "grantAccess(bytes4,address,address)",
            [("bytes4", REGISTER_NETWORK), ("address", DELEGATION), ("address", TIMELOCK)],
            selector_names=(SelectorName("0x184aa723", "registerNetwork(address)", TIMELOCK),),
        )

        (context,) = resolve_selector_access_context("cap", 1, [(ACCESS, call)])

        self.assertEqual(context.contract, DELEGATION)
        self.assertEqual(context.changes[0].account, TIMELOCK)
        self.assertEqual(context.signature, "")

    def test_selector_table_name_is_marked(self, cm: MagicMock, *_: MagicMock) -> None:
        role = role_id(REGISTER_NETWORK, DELEGATION)
        cm.get_client.return_value = self._client(
            {**role_getter(REGISTER_NETWORK, DELEGATION), **role_members(role, [MULTISIG])}
        )
        call = DecodedCall(
            "grantAccess",
            "grantAccess(bytes4,address,address)",
            [("bytes4", REGISTER_NETWORK), ("address", DELEGATION), ("address", TIMELOCK)],
            selector_names=(SelectorName("0x184aa723", "registerNetwork(address)"),),
        )

        (context,) = resolve_selector_access_context("cap", 1, [(ACCESS, call)])

        self.assertIn("not the contract's ABI", context.function_text)

    def test_unrelated_calls_skip_rpc(self, cm: MagicMock, *_: MagicMock) -> None:
        call = DecodedCall(
            "grantRole", "grantRole(bytes32,address)", [("bytes32", b"\x01" * 32), ("address", TIMELOCK)]
        )
        self.assertEqual(resolve_selector_access_context("cap", 1, [(ACCESS, call)]), [])
        cm.get_client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
