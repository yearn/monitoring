import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from eth_abi import encode as abi_encode
from hexbytes import HexBytes
from web3 import Web3

from protocols.morpho import governance_v2
from protocols.morpho._alerts import LOSS_PREFIX
from protocols.morpho._shared import ABI_VAULT_V2, MorphoV2MonitoringError
from protocols.morpho.config import VaultConfig
from protocols.morpho.governance_v2 import PendingConfig, V2GovernanceSnapshot
from protocols.morpho.v2_decoders import submit_data_key
from utils.alert import AlertSeverity
from utils.chains import Chain
from utils.telegram import MAX_MESSAGE_LENGTH

A1 = "0x" + "11" * 20
VAULT = "0x" + "aa" * 20


def _selector(sig: str) -> bytes:
    return bytes(Web3.keccak(text=sig)[:4])


def _build(sig: str, types: list[str], values: list[Any]) -> bytes:
    return _selector(sig) + bytes(abi_encode(types, values))


def _snapshot(pending_configs: list[PendingConfig]) -> V2GovernanceSnapshot:
    return V2GovernanceSnapshot(
        name="Sentora PaypalUSD Main",
        address=Web3.to_checksum_address(VAULT),
        chain=Chain.MAINNET,
        owner="",
        curator="",
        sentinels=[],
        allocators=[],
        adapters=[],
        pending_configs=pending_configs,
    )


VAULT2 = "0x" + "bb" * 20
DEADLINE = 1_800_000_000
BLOCK = 99
TX1 = "0x" + "12" * 32
TX2 = "0x" + "34" * 32


def _submit_log(address: str, data: bytes, deadline: int, index: int, tx_hash: str) -> dict[str, Any]:
    """Build a raw vault ``Submit`` log as found in a transaction receipt."""
    return {
        "address": Web3.to_checksum_address(address),
        "topics": [Web3.keccak(text="Submit(bytes4,bytes,uint256)"), HexBytes(data[:4].ljust(32, b"\x00"))],
        "data": HexBytes(abi_encode(["bytes", "uint256"], [data, deadline])),
        "logIndex": index,
        "transactionIndex": 0,
        "transactionHash": HexBytes(tx_hash),
        "blockHash": HexBytes("0x" + "23" * 32),
        "blockNumber": BLOCK,
    }


def _pending(*tx_hashes: str, deadline: int = DEADLINE) -> dict[str, Any]:
    items = [{"validAt": deadline, "txHash": tx_hash} for tx_hash in tx_hashes]
    return {"items": items, "pageInfo": {"countTotal": len(items)}}


def _rpc_client() -> MagicMock:
    client = MagicMock()
    client.eth.contract.return_value.events = (
        Web3().eth.contract(address=Web3.to_checksum_address(VAULT), abi=ABI_VAULT_V2).events
    )
    client.eth.block_number = BLOCK
    return client


def _fetch_snapshots(items: list[dict[str, Any]], client: MagicMock) -> dict[str, V2GovernanceSnapshot]:
    """Run ``fetch_governance_snapshots`` for mainnet vaults built from GraphQL ``items``."""
    configs = tuple(VaultConfig(f"Vault {index}", item["address"], 1) for index, item in enumerate(items))
    with (
        patch.object(governance_v2, "VAULTS_V2_BY_CHAIN", {Chain.MAINNET: configs}),
        patch.object(governance_v2, "execute_graphql", return_value={"vaultV2s": {"items": items}}),
        patch.object(governance_v2.ChainManager, "get_client", return_value=client),
    ):
        snapshots = governance_v2.fetch_governance_snapshots()
    return {snapshot.address.lower(): snapshot for snapshot in snapshots[Chain.MAINNET]}


class TestMorphoV2GovernancePendingLabels(unittest.TestCase):
    def test_resolved_pending_alert_uses_cached_function_name(self) -> None:
        state: dict[str, str] = {}

        def read_value(_filename: str, key: str) -> str | int:
            return state.get(key, 0)

        def write_value(_filename: str, key: str, value: object) -> None:
            state[key] = str(value)

        data = _build("addAdapter(address)", ["address"], [A1])
        data_hash = submit_data_key(data)
        pc = PendingConfig(valid_at=1, function_name="addAdapter", data=data, tx_hash="0x" + "12" * 32)

        sent: list[Any] = []

        with (
            patch("protocols.morpho.governance_v2.get_last_value_for_key_from_file", side_effect=read_value),
            patch("protocols.morpho.governance_v2.write_last_value_to_file", side_effect=write_value),
            patch("protocols.morpho._alerts.send_alert", side_effect=sent.append),
        ):
            # First run: the pending config appears and is alerted as a Submit.
            governance_v2.diff_and_alert(_snapshot([pc]))
            # Second run: the cached pending op is gone, so the resolved branch fires.
            governance_v2.diff_and_alert(_snapshot([]))

        function_key = governance_v2.morpho_key(VAULT.lower(), data_hash, governance_v2.PENDING_FUNCTION_TYPE)
        self.assertEqual(state[function_key], "addAdapter")

        self.assertEqual(len(sent), 2)
        # sent[0] is the original Submit; the resolved alert is the second one.
        message = sent[1].message
        self.assertIn("Pending operation `addAdapter()` was executed", message)
        self.assertNotIn(Web3.to_checksum_address(A1), message)
        self.assertNotIn(f"`{data_hash[:10]}…`", message)
        self.assertIn("was executed", message)

    def test_resolved_pending_alert_without_cached_function_keeps_hash_only_message(self) -> None:
        data_hash = "3d6d72861e" + "0" * 54
        snapshot = _snapshot([])
        diff = governance_v2.VaultDiff()
        governance_v2._alert_pending_resolved(data_hash, 1, "", diff)

        sent: list[Any] = []
        with patch("protocols.morpho._alerts.send_alert", side_effect=sent.append):
            governance_v2.send_vault_alerts(governance_v2.vault_header(snapshot), diff.alerts, governance_v2.PROTOCOL)

        self.assertEqual(len(sent), 1)
        message = sent[0].message
        self.assertIn(f"Pending operation `{data_hash[:10]}…` was executed", message)
        self.assertNotIn(f"(`{data_hash[:10]}…`)", message)


class TestMorphoV2GovernancePendingGrouping(unittest.TestCase):
    def test_multiple_new_pending_grouped_into_single_alert(self) -> None:
        state: dict[str, str] = {}

        def read_value(_filename: str, key: str) -> str | int:
            return state.get(key, 0)

        def write_value(_filename: str, key: str, value: object) -> None:
            state[key] = str(value)

        tx = "0x" + "12" * 32
        data_a = _build("addAdapter(address)", ["address"], [A1])
        data_b = _build("removeAdapter(address)", ["address"], [A1])
        pcs = [
            PendingConfig(valid_at=100, function_name="addAdapter", data=data_a, tx_hash=tx),
            PendingConfig(valid_at=100, function_name="removeAdapter", data=data_b, tx_hash=tx),
        ]

        with (
            patch("protocols.morpho.governance_v2.get_last_value_for_key_from_file", side_effect=read_value),
            patch("protocols.morpho.governance_v2.write_last_value_to_file", side_effect=write_value),
            patch("protocols.morpho._alerts.send_alert") as send,
        ):
            governance_v2.diff_and_alert(_snapshot(pcs))

        # Both submissions collapse into one Telegram message.
        self.assertEqual(send.call_count, 1)
        message = send.call_args.args[0].message
        self.assertIn("Submitted 2 operations:", message)
        self.assertIn("addAdapter", message)
        self.assertIn("removeAdapter", message)
        # Shared execution time / tx are rendered once in the footer.
        self.assertEqual(message.count("⏰ Executable at:"), 1)
        self.assertEqual(message.count("🔗 Tx:"), 1)

    def test_single_new_pending_uses_unnumbered_format(self) -> None:
        state: dict[str, str] = {}

        with (
            patch(
                "protocols.morpho.governance_v2.get_last_value_for_key_from_file",
                side_effect=lambda _f, key: state.get(key, 0),
            ),
            patch(
                "protocols.morpho.governance_v2.write_last_value_to_file",
                side_effect=lambda _f, key, value: state.__setitem__(key, str(value)),
            ),
            patch("protocols.morpho._alerts.send_alert") as send,
        ):
            pc = PendingConfig(
                valid_at=100,
                function_name="addAdapter",
                data=_build("addAdapter(address)", ["address"], [A1]),
                tx_hash="0x" + "12" * 32,
            )
            governance_v2.diff_and_alert(_snapshot([pc]))

        self.assertEqual(send.call_count, 1)
        message = send.call_args.args[0].message
        self.assertIn("📥 Submitted: addAdapter", message)
        self.assertNotIn("operations:", message)


class TestMorphoV2GovernanceVaultGrouping(unittest.TestCase):
    """One Telegram message per vault, covering every diff category."""

    def _run(self, snapshot: V2GovernanceSnapshot, state: dict[str, Any]) -> list[Any]:
        sent: list[Any] = []
        with (
            patch(
                "protocols.morpho.governance_v2.get_last_value_for_key_from_file",
                side_effect=lambda _f, key: state.get(key, 0),
            ),
            patch("protocols.morpho.governance_v2.write_last_value_to_file"),
            patch("protocols.morpho._alerts.send_alert", side_effect=sent.append),
        ):
            governance_v2.diff_and_alert(snapshot)
        return sent

    def test_every_category_collapses_into_one_message(self) -> None:
        snapshot = V2GovernanceSnapshot(
            name="Test Vault",
            address=Web3.to_checksum_address(VAULT),
            chain=Chain.MAINNET,
            owner="0x" + "bb" * 20,
            curator="0x" + "cc" * 20,
            sentinels=[],
            allocators=[],
            adapters=["0x" + "dd" * 20],
            pending_configs=[
                PendingConfig(valid_at=100, function_name="addAdapter", data=b"\x01" * 4, tx_hash="0x" + "11" * 32),
                PendingConfig(valid_at=200, function_name="addAdapter", data=b"\x02" * 4, tx_hash="0x" + "22" * 32),
            ],
        )
        # Seed a non-empty "before" for every set/role so each category diffs.
        old = "0x" + "ee" * 20
        state = {
            governance_v2.morpho_key(VAULT.lower(), "owner", governance_v2.ROLE_TYPE): "0x" + "ff" * 20,
            governance_v2.morpho_key(VAULT.lower(), "curator", governance_v2.ROLE_TYPE): snapshot.curator.lower(),
            governance_v2.morpho_key(VAULT.lower(), "sentinels", governance_v2.SET_TYPE): old.lower(),
            governance_v2.morpho_key(VAULT.lower(), "allocators", governance_v2.SET_TYPE): old.lower(),
            governance_v2.morpho_key(VAULT.lower(), "adapters", governance_v2.SET_TYPE): old.lower(),
        }

        sent = self._run(snapshot, state)

        self.assertEqual(len(sent), 1, f"expected 1 grouped alert, got {len(sent)}")
        alert = sent[0]
        # Highest severity of the group wins: owner change (HIGH) over pending
        # (MEDIUM) and set diffs (LOW).
        self.assertEqual(alert.severity, governance_v2.AlertSeverity.HIGH)
        message = alert.message
        self.assertEqual(message.count("V2 [Test Vault]"), 1)
        self.assertIn("Submitted 2 operations:", message)
        self.assertIn("Owner changed", message)
        self.assertIn("sentinels changed", message)
        self.assertIn("allocators changed", message)
        self.assertIn("adapters changed", message)

    def test_no_diffs_emit_no_message(self) -> None:
        snapshot = V2GovernanceSnapshot(
            name="Quiet Vault",
            address=Web3.to_checksum_address(VAULT),
            chain=Chain.MAINNET,
            owner="0x" + "ff" * 20,
            curator="0x" + "ff" * 20,
            sentinels=[],
            allocators=[],
            adapters=[],
            pending_configs=[],
        )
        state = {
            governance_v2.morpho_key(VAULT.lower(), "owner", governance_v2.ROLE_TYPE): snapshot.owner.lower(),
            governance_v2.morpho_key(VAULT.lower(), "curator", governance_v2.ROLE_TYPE): snapshot.curator.lower(),
        }

        self.assertEqual(self._run(snapshot, state), [])

    def test_low_severity_only_group_stays_low(self) -> None:
        snapshot = V2GovernanceSnapshot(
            name="Low Vault",
            address=Web3.to_checksum_address(VAULT),
            chain=Chain.MAINNET,
            owner="0x" + "ff" * 20,
            curator="0x" + "ff" * 20,
            sentinels=[],
            allocators=["0x" + "aa" * 20],
            adapters=[],
            pending_configs=[],
        )
        state = {
            governance_v2.morpho_key(VAULT.lower(), "owner", governance_v2.ROLE_TYPE): snapshot.owner.lower(),
            governance_v2.morpho_key(VAULT.lower(), "curator", governance_v2.ROLE_TYPE): snapshot.curator.lower(),
            # Non-empty baseline so the allocator diff is not silent seeding.
            governance_v2.morpho_key(VAULT.lower(), "allocators", governance_v2.SET_TYPE): "0x" + "ee" * 20,
        }

        sent = self._run(snapshot, state)

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].severity, governance_v2.AlertSeverity.LOW)

    def test_oversized_group_splits_into_numbered_parts(self) -> None:
        """Sections beyond one Telegram message split instead of being truncated.

        Each pending op carries its own executable-at and tx line when the batch
        does not share them, so enough of them exceed the 4096-char cap.
        """
        pending = [
            PendingConfig(
                valid_at=1800000000 + i,
                function_name="increaseTimelock",
                data=bytes([i]) * 4,
                tx_hash="0x" + f"{i:02x}" * 32,
            )
            for i in range(30)
        ]
        # One section per op: distinct validAt/tx keeps them from collapsing, and
        # a separate diff category per op is not needed to exceed the cap.
        diff = governance_v2.VaultDiff()
        snapshot = _snapshot(pending)
        for pc in pending:
            governance_v2.alert_pending_new(snapshot, [(pc, "increaseTimelock(setSendAssetsGate → 604800s)")], diff)

        sent: list[Any] = []
        with patch("protocols.morpho._alerts.send_alert", side_effect=sent.append):
            governance_v2.send_vault_alerts(governance_v2.vault_header(snapshot), diff.alerts, governance_v2.PROTOCOL)

        self.assertGreater(len(sent), 1, "oversized group should split into multiple messages")
        for index, alert in enumerate(sent, start=1):
            self.assertLessEqual(len(alert.message), 4096)
            self.assertIn(f"V2 [{snapshot.name}]", alert.message)
            self.assertIn(f"({index}/{len(sent)})", alert.message)
        combined = "".join(a.message for a in sent)
        self.assertEqual(combined.count("📥 Submitted:"), len(pending))
        for pc in pending:
            self.assertIn(pc.tx_hash, combined)

    def test_oversized_pending_section_splits_without_losing_operations(self) -> None:
        """One batched pending section must not be truncated by Telegram."""
        pending = [
            PendingConfig(
                valid_at=1800000000 + i,
                function_name="increaseTimelock",
                data=bytes([i]) * 4,
                tx_hash="0x" + f"{i:02x}" * 32,
            )
            for i in range(30)
        ]
        snapshot = _snapshot(pending)
        diff = governance_v2.VaultDiff()
        operations: list[tuple[PendingConfig, str]] = []
        for i, pc in enumerate(pending):
            label = f"increaseTimelock(setSendAssetsGate → {604800 + i}s)"
            operations.append((pc, label))
        governance_v2.alert_pending_new(snapshot, operations, diff)

        self.assertEqual(len(diff.alerts), 1, "the regression requires one oversized section")
        self.assertGreater(len(diff.alerts[0].body), MAX_MESSAGE_LENGTH)

        sent: list[Any] = []
        with patch("protocols.morpho._alerts.send_alert", side_effect=sent.append):
            governance_v2.send_vault_alerts(governance_v2.vault_header(snapshot), diff.alerts, governance_v2.PROTOCOL)

        self.assertGreater(len(sent), 1)
        for alert in sent:
            self.assertLessEqual(len(alert.message), MAX_MESSAGE_LENGTH)
        combined = "".join(alert.message for alert in sent)
        self.assertEqual(combined.count("  • increaseTimelock"), len(pending))
        for pc in pending:
            self.assertIn(pc.tx_hash, combined)

    def test_cache_writes_are_deferred_until_the_send_succeeds(self) -> None:
        """A failed send must leave the cache untouched so the next run retries.

        Writing cursors during the diff pass would mark the change as alerted
        even though nothing was delivered, and ``main`` reports the failure
        without ever re-sending it.
        """
        pc = PendingConfig(
            valid_at=1800000000,
            function_name="addAdapter",
            data=_build("addAdapter(address)", ["address"], [A1]),
            tx_hash="0x" + "12" * 32,
        )
        snapshot = _snapshot([pc])

        with (
            patch(
                "protocols.morpho.governance_v2.get_last_value_for_key_from_file",
                side_effect=lambda _f, _key: 0,
            ),
            patch("protocols.morpho.governance_v2.write_last_value_to_file") as write,
            patch("protocols.morpho._alerts.send_alert", side_effect=RuntimeError("telegram down")),
        ):
            with self.assertRaises(RuntimeError):
                governance_v2.diff_and_alert(snapshot)
            write.assert_not_called()

        # Same snapshot, working Telegram: the cursors are committed this time.
        sent: list[Any] = []
        with (
            patch(
                "protocols.morpho.governance_v2.get_last_value_for_key_from_file",
                side_effect=lambda _f, _key: 0,
            ),
            patch("protocols.morpho.governance_v2.write_last_value_to_file") as write,
            patch("protocols.morpho._alerts.send_alert", side_effect=sent.append),
        ):
            governance_v2.diff_and_alert(snapshot)

        self.assertEqual(len(sent), 1)
        written_keys = {call.args[1] for call in write.call_args_list}
        self.assertIn(governance_v2.morpho_key(VAULT.lower(), pc.data_hash, governance_v2.PENDING_TYPE), written_keys)


class TestMorphoV2GovernanceFetch(unittest.TestCase):
    def test_fetch_fails_if_api_omits_configured_vaults(self) -> None:
        response = MagicMock()
        response.json.return_value = {"data": {"vaultV2s": {"items": []}}}

        with (
            patch("protocols.morpho._shared.request_with_retry", return_value=response),
            self.assertRaisesRegex(MorphoV2MonitoringError, "omitted configured Vault V2 governance"),
        ):
            governance_v2.fetch_governance_snapshots()


class TestMorphoV2PendingVerification(unittest.TestCase):
    ADD = _build("addAdapter(address)", ["address"], [A1])

    def test_recovers_exact_calldata_for_pending_operations_in_one_transaction(self) -> None:
        """Keep same-deadline operations distinct and ignore resolved submissions and other vaults."""
        remove = _build("removeAdapter(address)", ["address"], [A1]) + b"\x00"
        resolved = _build("removeAdapter(address)", ["address"], [VAULT])
        logs = [
            _submit_log(address, data, DEADLINE, index, TX1)
            for index, (address, data) in enumerate(
                [(VAULT, self.ADD), (VAULT, remove), (VAULT, resolved), (A1, self.ADD)]
            )
        ]
        client = _rpc_client()
        client.execute_batch.side_effect = [[{"logs": logs, "blockNumber": BLOCK}], [DEADLINE, DEADLINE, 0]]

        snapshot = _fetch_snapshots([{"address": VAULT, "pendingConfigs": _pending(TX1, TX1)}], client)[VAULT]

        client.eth.get_transaction_receipt.assert_called_once_with(TX1)
        self.assertEqual(snapshot.pending_error, "")
        self.assertEqual(
            snapshot.pending_configs,
            [
                PendingConfig(DEADLINE, "addAdapter", self.ADD, TX1),
                PendingConfig(DEADLINE, "removeAdapter", remove, TX1),
            ],
        )

    def test_one_vault_failure_leaves_other_vaults_on_the_chain_verified(self) -> None:
        """Receipts for every vault share one batch; a vault without its Submit log fails alone."""
        client = _rpc_client()
        receipts = [{"logs": [_submit_log(VAULT, self.ADD, DEADLINE, 0, TX1)], "blockNumber": BLOCK}]
        receipts.append({"logs": [], "blockNumber": BLOCK})
        client.execute_batch.side_effect = [receipts, [DEADLINE]]
        items = [
            {"address": VAULT, "pendingConfigs": _pending(TX1)},
            {"address": VAULT2, "pendingConfigs": _pending(TX2)},
        ]

        snapshots = _fetch_snapshots(items, client)

        self.assertEqual(client.execute_batch.call_count, 2)
        self.assertEqual(snapshots[VAULT].pending_configs, [PendingConfig(DEADLINE, "addAdapter", self.ADD, TX1)])
        self.assertEqual(snapshots[VAULT].pending_error, "")
        self.assertEqual(snapshots[VAULT2].pending_configs, [])
        self.assertIn(f"Missing Submit logs for {VAULT2}", snapshots[VAULT2].pending_error)

    def test_rpc_failure_marks_only_vaults_with_submissions(self) -> None:
        client = _rpc_client()
        client.execute_batch.side_effect = ValueError("receipt batch timed out")
        items = [
            {"address": VAULT, "pendingConfigs": _pending(TX1)},
            {"address": VAULT2, "pendingConfigs": _pending()},
        ]

        snapshots = _fetch_snapshots(items, client)

        self.assertIn("ValueError: receipt batch timed out", snapshots[VAULT].pending_error)
        self.assertEqual(snapshots[VAULT2].pending_error, "")
        self.assertEqual(snapshots[VAULT2].pending_configs, [])

    def test_rpc_head_behind_a_receipt_fails_the_vault(self) -> None:
        client = _rpc_client()
        client.eth.block_number = BLOCK - 1
        client.execute_batch.side_effect = [
            [{"logs": [_submit_log(VAULT, self.ADD, DEADLINE, 0, TX1)], "blockNumber": BLOCK}]
        ]

        snapshot = _fetch_snapshots([{"address": VAULT, "pendingConfigs": _pending(TX1)}], client)[VAULT]

        self.assertIn("RPC head precedes a Submit receipt", snapshot.pending_error)
        self.assertEqual(client.execute_batch.call_count, 1)

    def test_invalid_pending_lists_fail_the_vault_without_rpc(self) -> None:
        cases = {
            "null list": None,
            "incomplete page": {"items": [{"validAt": DEADLINE, "txHash": TX1}], "pageInfo": {"countTotal": 2}},
            "missing count": {"items": [], "pageInfo": None},
            "null txHash": {"items": [{"validAt": DEADLINE, "txHash": None}], "pageInfo": {"countTotal": 1}},
        }
        for name, pending in cases.items():
            with self.subTest(name):
                client = _rpc_client()
                snapshot = _fetch_snapshots([{"address": VAULT, "pendingConfigs": pending}], client)[VAULT]
                self.assertIn(VAULT, snapshot.pending_error)
                client.execute_batch.assert_not_called()

    def test_unverified_pending_list_does_not_resolve_cached_operations(self) -> None:
        state: dict[str, str] = {}
        pc = PendingConfig(valid_at=DEADLINE, function_name="addAdapter", data=self.ADD, tx_hash=TX1)
        sent: list[Any] = []
        with (
            patch(
                "protocols.morpho.governance_v2.get_last_value_for_key_from_file",
                side_effect=lambda _filename, key: state.get(key, 0),
            ),
            patch(
                "protocols.morpho.governance_v2.write_last_value_to_file",
                side_effect=lambda _filename, key, value: state.__setitem__(key, str(value)),
            ),
            patch("protocols.morpho._alerts.send_alert", side_effect=sent.append),
        ):
            governance_v2.diff_and_alert(_snapshot([pc]))
            cached = dict(state)
            failed = _snapshot([])
            failed.pending_error = "receipt batch timed out"
            governance_v2.diff_and_alert(failed)

        self.assertEqual(len(sent), 1)
        self.assertEqual(state, cached)

    def test_pending_error_fails_the_run_after_diffing_other_categories(self) -> None:
        snapshot = _snapshot([])
        snapshot.pending_error = "receipt batch timed out"
        diffed: list[Any] = []
        with (
            patch(
                "protocols.morpho.governance_v2.fetch_governance_snapshots",
                return_value={Chain.MAINNET: [snapshot]},
            ),
            patch("protocols.morpho.governance_v2.adapter_timelocks_v2.load_adapter_states", return_value=[]),
            patch(
                "protocols.morpho.governance_v2.diff_and_alert",
                side_effect=lambda vault, states: diffed.append(vault),
            ),
            self.assertRaisesRegex(MorphoV2MonitoringError, "pending operations on MAINNET: receipt batch timed out"),
        ):
            governance_v2.main()

        self.assertEqual(diffed, [snapshot])


if __name__ == "__main__":
    unittest.main()


ADAPTER = Web3.to_checksum_address("0x" + "22" * 20)


def _loss_snapshot(pending_configs: list[PendingConfig], adapter_assets: int) -> V2GovernanceSnapshot:
    snapshot = _snapshot(pending_configs)
    snapshot.asset_symbol = "USDC"
    snapshot.asset_decimals = 6
    snapshot.total_assets = 4_000_000 * 10**6
    snapshot.adapter_assets = {ADAPTER: adapter_assets}
    snapshot.adapter_types = {ADAPTER: "MorphoMarketV1"}
    return snapshot


def _pc(sig: str, types: list[str], values: list[Any], valid_at: int = 2_000_000_000) -> PendingConfig:
    return PendingConfig(
        valid_at=valid_at,
        function_name=sig.split("(", 1)[0],
        data=_build(sig, types, values),
        tx_hash="0x" + "12" * 32,
    )


class TestMorphoV2LossClassification(unittest.TestCase):
    def test_remove_adapter_holding_assets_is_a_loss_with_amount(self) -> None:
        pc = _pc("removeAdapter(address)", ["address"], [ADAPTER])
        loss = governance_v2.pending_loss(_loss_snapshot([pc], 1), pc)
        assert loss is not None
        self.assertEqual(loss[0], 1)

    def test_remove_empty_adapter_is_not_a_loss(self) -> None:
        pc = _pc("removeAdapter(address)", ["address"], [ADAPTER])
        self.assertIsNone(governance_v2.pending_loss(_loss_snapshot([pc], 0), pc))

    def test_decrease_remove_adapter_timelock_with_held_assets_is_a_loss(self) -> None:
        pc = _pc("decreaseTimelock(bytes4,uint256)", ["bytes4", "uint256"], [_selector("removeAdapter(address)"), 0])
        loss = governance_v2.pending_loss(_loss_snapshot([pc], 5), pc)
        assert loss is not None
        self.assertEqual(loss[0], 5)
        self.assertIn("Shortens the timelock", loss[1])

    def test_other_timelock_decrease_and_abdicate_are_not_losses(self) -> None:
        decrease = _pc("decreaseTimelock(bytes4,uint256)", ["bytes4", "uint256"], [_selector("addAdapter(address)"), 0])
        abdicate = _pc("abdicate(bytes4)", ["bytes4"], [_selector("setIsAllocator(address,bool)")])
        snapshot = _loss_snapshot([], 5)
        self.assertIsNone(governance_v2.pending_loss(snapshot, decrease))
        self.assertIsNone(governance_v2.pending_loss(snapshot, abdicate))


class TestMorphoV2LossDelivery(unittest.TestCase):
    def _run(self, snapshot: V2GovernanceSnapshot, state: dict[str, str], now: int) -> list[Any]:
        from datetime import datetime as real_datetime

        sent: list[Any] = []
        with (
            patch(
                "protocols.morpho.governance_v2.get_last_value_for_key_from_file",
                side_effect=lambda _f, key: state.get(key, 0),
            ),
            patch(
                "protocols.morpho.governance_v2.write_last_value_to_file",
                side_effect=lambda _f, key, value: state.__setitem__(key, str(value)),
            ),
            patch("protocols.morpho._alerts.send_alert", side_effect=sent.append),
            patch("protocols.morpho.governance_v2.datetime") as fake_datetime,
            patch("protocols.morpho._alerts.datetime") as alerts_datetime,
        ):
            fake_datetime.now.return_value = real_datetime.fromtimestamp(now)
            alerts_datetime.now.return_value = real_datetime.fromtimestamp(now)
            governance_v2.diff_and_alert(snapshot)
        return sent

    def test_loss_operation_is_sent_alone_and_reminded_once_near_deadline(self) -> None:
        valid_at = 2_000_000_000
        remove = _pc("removeAdapter(address)", ["address"], [ADAPTER], valid_at)
        add = _pc("addAdapter(address)", ["address"], [A1], valid_at)
        snapshot = _loss_snapshot([remove, add], 1_000_000 * 10**6)
        state: dict[str, str] = {}

        first = self._run(snapshot, state, now=valid_at - 3 * 86400)
        quiet = self._run(snapshot, state, now=valid_at - 2 * 86400)
        reminder = self._run(snapshot, state, now=valid_at - 3600)
        after = self._run(snapshot, state, now=valid_at - 60)

        # The loss goes out on its own, ahead of the grouped routine message.
        self.assertEqual(len(first), 2)
        self.assertEqual(first[0].severity, AlertSeverity.HIGH)
        self.assertTrue(first[0].message.startswith(LOSS_PREFIX))
        self.assertIn(f"removeAdapter([{ADAPTER}]", first[0].message)
        self.assertIn("1.00M USDC (25.00% of vault)", first[0].message)
        self.assertEqual(first[1].severity, AlertSeverity.MEDIUM)
        self.assertNotIn("removeAdapter", first[1].message)
        self.assertEqual(quiet, [])
        self.assertEqual(len(reminder), 1)
        self.assertIn("Reminder", reminder[0].message)
        self.assertEqual(after, [])

    def test_remove_adapter_escalates_when_the_adapter_gets_funded(self) -> None:
        """An operation first sent as MEDIUM (empty adapter) must escalate once the
        adapter holds assets, not wait for the reminder window (PR #436 review)."""
        valid_at = 2_000_000_000
        remove = _pc("removeAdapter(address)", ["address"], [ADAPTER], valid_at)
        state: dict[str, str] = {}

        first = self._run(_loss_snapshot([remove], 0), state, now=valid_at - 3 * 86400)
        escalated = self._run(_loss_snapshot([remove], 10**6), state, now=valid_at - 2 * 86400)
        repeat = self._run(_loss_snapshot([remove], 10**6), state, now=valid_at - 2 * 86400 + 60)

        self.assertEqual([a.severity for a in first], [AlertSeverity.MEDIUM])
        self.assertEqual(len(escalated), 1)
        self.assertEqual(escalated[0].severity, AlertSeverity.HIGH)
        self.assertTrue(escalated[0].message.startswith(LOSS_PREFIX))
        self.assertNotIn("Reminder", escalated[0].message)
        self.assertEqual(repeat, [])

    def test_abdicate_is_grouped_at_medium(self) -> None:
        abdicate = _pc("abdicate(bytes4)", ["bytes4"], [_selector("setIsAllocator(address,bool)")])
        sent = self._run(_loss_snapshot([abdicate], 0), {}, now=1_000_000_000)

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].severity, AlertSeverity.MEDIUM)
        self.assertNotIn("POTENTIAL VAULT LOSS", sent[0].message)


class TestMorphoV2GovernanceMainAdapters(unittest.TestCase):
    def test_adapter_read_failure_still_runs_graphql_diff_and_fails_the_run(self) -> None:
        snapshot = _loss_snapshot([], 1)
        diffed: list[Any] = []

        with (
            patch(
                "protocols.morpho.governance_v2.fetch_governance_snapshots",
                return_value={Chain.MAINNET: [snapshot]},
            ),
            patch(
                "protocols.morpho.governance_v2.adapter_timelocks_v2.load_adapter_states",
                side_effect=ValueError("No providers found for chain MAINNET"),
            ) as load,
            patch(
                "protocols.morpho.governance_v2.diff_and_alert",
                side_effect=lambda vault, states: diffed.append((vault, states)),
            ),
            self.assertRaisesRegex(MorphoV2MonitoringError, "adapters on MAINNET: ValueError"),
        ):
            governance_v2.main()

        load.assert_called_once_with(Chain.MAINNET, [ADAPTER])
        # The GraphQL diff still ran, with the adapter diff skipped.
        self.assertEqual(diffed, [(snapshot, None)])


class TestMorphoV2GovernanceQuery(unittest.TestCase):
    def test_configured_vaults_fit_in_one_page(self) -> None:
        """The query fetches a single page; outgrowing it would fail every run."""
        from protocols.morpho.config import VAULTS_V2_BY_CHAIN, iter_vaults

        self.assertLessEqual(len(list(iter_vaults(VAULTS_V2_BY_CHAIN))), governance_v2.GOVERNANCE_PAGE_SIZE)
