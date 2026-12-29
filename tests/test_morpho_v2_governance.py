import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from eth_abi import encode as abi_encode
from hexbytes import HexBytes
from web3 import Web3

from protocols.morpho import governance_v2
from protocols.morpho._alerts import LOSS_PREFIX
from protocols.morpho._market_data import fetch_market_metadata
from protocols.morpho._shared import ABI_VAULT_V2, MorphoV2MonitoringError
from protocols.morpho._vault_data import AdapterKind
from protocols.morpho.config import VaultConfig
from protocols.morpho.governance_v2 import PendingConfig, V2GovernanceSnapshot
from protocols.morpho.v2_decoders import submit_data_key
from tests.morpho_api_fakes import FakeMorphoApi, http_error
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


def _pending(*tx_hashes: str, deadline: int = DEADLINE) -> list[dict[str, Any]]:
    """Build the Read API's rows for operations submitted in ``tx_hashes``."""
    return [{"submitted_transaction_hash": tx_hash, "executable_at_timestamp": str(deadline)} for tx_hash in tx_hashes]


def _rpc_client() -> MagicMock:
    client = MagicMock()
    client.eth.contract.return_value.events = (
        Web3().eth.contract(address=Web3.to_checksum_address(VAULT), abi=ABI_VAULT_V2).events
    )
    client.eth.block_number = BLOCK
    return client


def _serve_vaults(pending: dict[str, list[dict[str, Any]]]) -> FakeMorphoApi:
    """Serve mainnet vaults with the given pending operations by vault address."""
    api = FakeMorphoApi()
    for address, rows in pending.items():
        checksummed = Web3.to_checksum_address(address)
        api.add_v2_vault(1, checksummed)
        api.pages[f"/v0/vaults-v2/1:{checksummed}/pending-governance-actions"] = [rows]
    return api


def _fetch_snapshots(api: FakeMorphoApi, client: MagicMock, *addresses: str) -> dict[str, V2GovernanceSnapshot]:
    """Run ``fetch_governance_snapshots`` for mainnet vaults served by ``api``."""
    configs = tuple(VaultConfig(f"Vault {index}", address, 1) for index, address in enumerate(addresses or (VAULT,)))
    with (
        api.serve(),
        patch.object(governance_v2, "VAULTS_V2_BY_CHAIN", {Chain.MAINNET: configs}),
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
            governance_v2.morpho_key(VAULT.lower(), "curator", governance_v2.ROLE_TYPE): str(snapshot.curator).lower(),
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
            governance_v2.morpho_key(VAULT.lower(), "owner", governance_v2.ROLE_TYPE): str(snapshot.owner).lower(),
            governance_v2.morpho_key(VAULT.lower(), "curator", governance_v2.ROLE_TYPE): str(snapshot.curator).lower(),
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
            governance_v2.morpho_key(VAULT.lower(), "owner", governance_v2.ROLE_TYPE): str(snapshot.owner).lower(),
            governance_v2.morpho_key(VAULT.lower(), "curator", governance_v2.ROLE_TYPE): str(snapshot.curator).lower(),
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
    PATH = f"/v0/vaults-v2/1:{Web3.to_checksum_address(VAULT)}"

    def setUp(self) -> None:
        self.api = _serve_vaults({VAULT: []})

    def _snapshot(self) -> V2GovernanceSnapshot:
        return _fetch_snapshots(self.api, _rpc_client())[VAULT]

    def test_reads_roles_adapters_and_assets(self) -> None:
        self.api.add_v2_vault(1, Web3.to_checksum_address(VAULT), total=9, allocations={"0x" + "ab" * 32: 7})
        self.api.routes[f"{self.PATH}/allocators"] = {"data": [{"role_address": VAULT2}, {"role_address": A1}]}
        snapshot = self._snapshot()
        adapter = Web3.to_checksum_address("0x" + "33" * 20)
        self.assertEqual(snapshot.owner, Web3.to_checksum_address("0x" + "44" * 20))
        self.assertEqual(snapshot.curator, "")
        self.assertEqual(snapshot.sentinels, [])
        self.assertEqual(snapshot.allocators, [A1, Web3.to_checksum_address(VAULT2)])
        self.assertEqual(snapshot.adapters, [adapter])
        self.assertEqual(snapshot.adapter_assets, {adapter: 7})
        self.assertEqual(snapshot.market_v1_adapters, [adapter])
        self.assertEqual((snapshot.asset_symbol, snapshot.asset_decimals, snapshot.total_assets), ("USDC", 6, 9))
        self.assertEqual((snapshot.read_failures, snapshot.pending_error), ([], ""))

    def test_failed_part_is_unknown_and_the_others_are_still_read(self) -> None:
        for suffix, attribute in (("", "owner"), ("/sentinels", "sentinels"), ("/allocators", "allocators")):
            with self.subTest(attribute):
                self.setUp()
                self.api.routes[self.PATH + suffix] = http_error(400)
                snapshot = self._snapshot()
                self.assertIsNone(getattr(snapshot, attribute))
                self.assertEqual(len(snapshot.read_failures), 1)
                self.assertIsNotNone(snapshot.adapters)
                self.assertEqual(snapshot.pending_error, "")

    def _snapshot_without_api_assets(self, **real_assets: Any) -> V2GovernanceSnapshot:
        """Fetch a snapshot whose adapter the API cannot value; ``realAssets()`` is mocked on-chain."""
        (row,) = self.api.routes[f"{self.PATH}/allocations"]["data"]["allocations"]
        row["caps"][-1]["real_assets"] = None
        client = _rpc_client()
        client.get_contract.return_value.functions.realAssets.return_value.call.configure_mock(**real_assets)
        return _fetch_snapshots(self.api, client, VAULT)[VAULT]

    def test_adapter_the_api_cannot_value_is_read_on_chain(self) -> None:
        snapshot = self._snapshot_without_api_assets(return_value=5_000_000)
        self.assertEqual(list(snapshot.adapter_assets.values()), [5_000_000])
        self.assertEqual((snapshot.read_failures, snapshot.pending_error), ([], ""))

    def test_unknown_adapters_skip_the_pending_diff(self) -> None:
        """Without adapter assets, removing a funded adapter would look routine."""
        self.api.routes[f"{self.PATH}/allocations"] = {"data": {}}
        snapshot = self._snapshot()
        self.assertIsNone(snapshot.adapters)
        self.assertIn("adapter assets are unknown", snapshot.pending_error)
        self.assertEqual(len(snapshot.read_failures), 1)

        self.api.add_v2_vault(1, Web3.to_checksum_address(VAULT))
        snapshot = self._snapshot_without_api_assets(side_effect=ValueError("execution reverted"))
        self.assertEqual(len(snapshot.adapters or []), 1)
        self.assertIn("are unknown: ValueError: execution reverted", snapshot.pending_error)

    def test_unknown_adapter_kind_is_reported_and_still_diffed(self) -> None:
        self.api.add_v2_vault(1, Web3.to_checksum_address(VAULT), kind="unknown")
        snapshot = self._snapshot()
        self.assertEqual(len(snapshot.adapters or []), 1)
        self.assertEqual(snapshot.market_v1_adapters, [])
        self.assertIn("unsupported kind 'unknown'", snapshot.read_failures[0])

    def test_unread_roles_keep_the_cache_and_do_not_alert(self) -> None:
        state: dict[str, str] = {}
        sent: list[Any] = []
        known = _snapshot([])
        known.owner, known.allocators = A1, [A1]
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
            governance_v2.diff_and_alert(known)
            cached = dict(state)
            governance_v2.diff_and_alert(V2GovernanceSnapshot(known.name, known.address, known.chain))
            self.assertEqual((sent, state), ([], cached))
            changed = _snapshot([])
            changed.owner, changed.allocators = Web3.to_checksum_address(VAULT2), [A1]
            governance_v2.diff_and_alert(changed)
        self.assertEqual(len(sent), 1)
        self.assertIn("Owner changed", sent[0].message)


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

        snapshot = _fetch_snapshots(_serve_vaults({VAULT: _pending(TX1, TX1)}), client)[VAULT]

        client.eth.get_transaction_receipt.assert_called_once_with(TX1)
        self.assertEqual(snapshot.pending_error, "")
        self.assertEqual(
            snapshot.pending_configs,
            [
                PendingConfig(DEADLINE, "addAdapter", self.ADD, TX1),
                PendingConfig(DEADLINE, "removeAdapter", remove, TX1),
            ],
        )
        # The audit dates each operation by its receipt's block.
        self.assertEqual([pc.submitted_block for pc in snapshot.pending_configs], [BLOCK, BLOCK])

    def test_one_vault_failure_leaves_other_vaults_on_the_chain_verified(self) -> None:
        """Receipts for every vault share one batch; a vault without its Submit log fails alone."""
        client = _rpc_client()
        receipts = [{"logs": [_submit_log(VAULT, self.ADD, DEADLINE, 0, TX1)], "blockNumber": BLOCK}]
        receipts.append({"logs": [], "blockNumber": BLOCK})
        client.execute_batch.side_effect = [receipts, [DEADLINE]]

        api = _serve_vaults({VAULT: _pending(TX1), VAULT2: _pending(TX2)})
        snapshots = _fetch_snapshots(api, client, VAULT, VAULT2)

        self.assertEqual(client.execute_batch.call_count, 2)
        self.assertEqual(snapshots[VAULT].pending_configs, [PendingConfig(DEADLINE, "addAdapter", self.ADD, TX1)])
        self.assertEqual(snapshots[VAULT].pending_error, "")
        self.assertEqual(snapshots[VAULT2].pending_configs, [])
        self.assertIn(f"Missing Submit logs for {VAULT2}", snapshots[VAULT2].pending_error)

    def test_rpc_failure_marks_only_vaults_with_submissions(self) -> None:
        client = _rpc_client()
        client.execute_batch.side_effect = ValueError("receipt batch timed out")

        snapshots = _fetch_snapshots(_serve_vaults({VAULT: _pending(TX1), VAULT2: []}), client, VAULT, VAULT2)

        self.assertIn("ValueError: receipt batch timed out", snapshots[VAULT].pending_error)
        self.assertEqual(snapshots[VAULT2].pending_error, "")
        self.assertEqual(snapshots[VAULT2].pending_configs, [])

    def test_rpc_head_behind_a_receipt_fails_the_vault(self) -> None:
        client = _rpc_client()
        client.eth.block_number = BLOCK - 1
        client.execute_batch.side_effect = [
            [{"logs": [_submit_log(VAULT, self.ADD, DEADLINE, 0, TX1)], "blockNumber": BLOCK}]
        ]

        snapshot = _fetch_snapshots(_serve_vaults({VAULT: _pending(TX1)}), client)[VAULT]

        self.assertIn("RPC head precedes a Submit receipt", snapshot.pending_error)
        self.assertEqual(client.execute_batch.call_count, 1)

    def test_invalid_pending_lists_fail_the_vault_without_rpc(self) -> None:
        checksummed = Web3.to_checksum_address(VAULT)
        path = f"/v0/vaults-v2/1:{checksummed}/pending-governance-actions"
        cases: dict[str, Any] = {
            "failed read": http_error(400),
            "null list": {"data": None, "cursor": None},
            "missing cursor": {"data": _pending(TX1)},
            "null hash": {"data": [{**_pending(TX1)[0], "submitted_transaction_hash": None}], "cursor": None},
            "null deadline": {"data": [{**_pending(TX1)[0], "executable_at_timestamp": None}], "cursor": None},
        }
        for name, response in cases.items():
            with self.subTest(name):
                api = _serve_vaults({VAULT: []})
                del api.pages[path]
                api.routes[path] = response
                client = _rpc_client()
                snapshot = _fetch_snapshots(api, client)[VAULT]
                self.assertIn(checksummed, snapshot.pending_error)
                client.execute_batch.assert_not_called()

    def test_operations_on_every_page_are_verified(self) -> None:
        api = _serve_vaults({VAULT: []})
        path = f"/v0/vaults-v2/1:{Web3.to_checksum_address(VAULT)}/pending-governance-actions"
        api.pages[path] = [_pending(TX1), _pending(TX2)]
        remove = _build("removeAdapter(address)", ["address"], [A1])
        client = _rpc_client()
        client.execute_batch.side_effect = [
            [
                {"logs": [_submit_log(VAULT, data, DEADLINE, 0, tx_hash)], "blockNumber": BLOCK}
                for data, tx_hash in ((self.ADD, TX1), (remove, TX2))
            ],
            [DEADLINE, DEADLINE],
        ]
        snapshot = _fetch_snapshots(api, client)[VAULT]
        self.assertEqual([pc.function_name for pc in snapshot.pending_configs], ["addAdapter", "removeAdapter"])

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
                side_effect=lambda vault, states, midnight_states: diffed.append(vault),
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
    snapshot.adapter_kinds = {ADAPTER: AdapterKind.MARKET_V1_V2}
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
    def test_unreadable_market_name_fails_the_run(self) -> None:
        with (
            FakeMorphoApi().serve(),
            patch.object(governance_v2, "fetch_governance_snapshots", return_value={}),
            self.assertRaisesRegex(MorphoV2MonitoringError, "metadata of market 0xab on MAINNET"),
        ):
            fetch_market_metadata("0xab", Chain.MAINNET)
            governance_v2.main()

    def test_adapter_read_failure_still_runs_the_snapshot_diff_and_fails_the_run(self) -> None:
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
                side_effect=lambda vault, states, midnight_states: diffed.append((vault, states)),
            ),
            self.assertRaisesRegex(MorphoV2MonitoringError, "adapters on MAINNET: ValueError"),
        ):
            governance_v2.main()

        load.assert_called_once_with(Chain.MAINNET, [ADAPTER])
        # The snapshot diff still ran, with the adapter diff skipped.
        self.assertEqual(diffed, [(snapshot, None)])
