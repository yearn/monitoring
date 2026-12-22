"""Regression tests for the tBTC Bridge upgrade that reported a stale linked library (#534)."""

from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest
from requests import HTTPError

from utils.impl_diff import diff_implementations, format_impl_diff, reset_provenance_registry
from utils.linked_libraries import NOT_LINKED, Relink, compare_libraries, linked_libraries, unconfirmed_libraries
from utils.source_context import _disk_key, _source_disk_cache, reset_cache
from utils.source_pair import align_source_providers
from utils.storage_layout import StorageCompatibility
from utils.upgrade_diff import publish_upgrade_diff
from utils.verified_contract import VerifiedContract

OLD_BRIDGE = "0xff889b9c66c41ec7943acd362177c381995a95a7"
NEW_BRIDGE = "0x89420a8f2cea4cfb3703274ded46d17311e8bb6e"
OLD_DEPOSIT = "0x8ebb866ec476d1ffb76c22e9cda92d34f06300ec"
NEW_DEPOSIT = "0xc6daace277c9348448bb38687711703c2c6e8f81"
STALE_DEPOSIT = "0xe83bcc22a723f693ef0feb7044f61aec8c79fe02"
SWEEP = "0xf00965ea2261bf4aac6619a941ce00e6d2d21ea5"
STALE_SWEEP = "0x392635646bc22fc13c86859d1f02b27974ac9b95"
WALLETS = "0xc989d3e486aae6355f65281b4d0bde08c8e32fbc"

BRIDGE_FILE = "contracts/bridge/Bridge.sol"
DEPOSIT_FILE = "contracts/bridge/Deposit.sol"
SWEEP_FILE = "contracts/bridge/DepositSweep.sol"
WALLETS_FILE = "contracts/bridge/Wallets.sol"
VENDORED_WALLETS_FILE = "@keep-network/ecdsa/contracts/libraries/Wallets.sol"
BRIDGE_SOURCE = """import "./Deposit.sol";
import "./DepositSweep.sol";
import "./Wallets.sol";
contract Bridge { uint256 public total; }
"""
DEPOSIT_SOURCE = "library Deposit { function reveal() external {} }"
VALIDATING_DEPOSIT = "library Deposit { function reveal() external { validateVin(); } }"
SOURCES = {
    BRIDGE_FILE: BRIDGE_SOURCE,
    DEPOSIT_FILE: DEPOSIT_SOURCE,
    SWEEP_FILE: "library DepositSweep { function sweep() external {} }",
    WALLETS_FILE: "library Wallets { function close() external {} }",
}
STALE_SETTINGS: dict[str, Any] = {
    "evmVersion": "london",
    "libraries": {BRIDGE_FILE: {"Deposit": STALE_DEPOSIT, "DepositSweep": STALE_SWEEP, "Wallets": WALLETS}},
}
ABI = [{"type": "function", "name": "total", "inputs": [], "outputs": [], "stateMutability": "view"}]
LAYOUT = {
    "match": "match",
    "runtimeMatch": "match",
    "storageLayout": {
        "storage": [{"slot": "0", "offset": 0, "label": "total", "type": "t_uint256"}],
        "types": {"t_uint256": {"label": "uint256", "encoding": "inplace", "numberOfBytes": "32"}},
    },
}


def _payload(name: str, file: str, sources: dict[str, str], settings: dict, links: dict[str, str] | None) -> dict:
    """Return a Sourcify lookup payload with the links observed in the runtime bytecode."""
    return {
        "match": "match",
        "runtimeMatch": "match",
        "creationMatch": "match",
        "sources": {path: {"content": content} for path, content in sources.items()},
        "abi": ABI,
        "compilation": {
            "language": "Solidity",
            "compilerVersion": "0.8.17+commit.8df45f5f",
            "compilerSettings": settings,
            "fullyQualifiedName": f"{file}:{name}",
        },
        "runtimeBytecode": {"transformationValues": {"libraries": links} if links else {}},
    }


def _bridge(deposit: str) -> dict:
    """Return a Bridge whose settings are stale and whose bytecode links ``deposit``."""
    links = {
        f"{DEPOSIT_FILE}:Deposit": deposit,
        f"{SWEEP_FILE}:DepositSweep": SWEEP,
        f"{WALLETS_FILE}:Wallets": WALLETS,
    }
    return _payload("Bridge", BRIDGE_FILE, SOURCES, STALE_SETTINGS, links)


def _deposit(source: str) -> dict:
    """Return a verified Deposit library deployment."""
    return _payload("Deposit", DEPOSIT_FILE, {DEPOSIT_FILE: source}, {"evmVersion": "london"}, None)


def _etherscan_bridge(deposit: str = OLD_DEPOSIT) -> VerifiedContract:
    """Return the Etherscan record, which keys real addresses by the referring file."""
    return VerifiedContract(
        contract_name="Bridge",
        compiler_version="v0.8.17+commit.8df45f5f",
        language="Solidity",
        sources={**SOURCES, VENDORED_WALLETS_FILE: "library Wallets { function add() internal {} }"},
        settings={
            "evmVersion": "london",
            "libraries": {BRIDGE_FILE: {"Deposit": deposit, "DepositSweep": SWEEP, "Wallets": WALLETS}},
        },
        abi=ABI,
        contract_file=BRIDGE_FILE,
        constructor_arguments="",
    )


def _sourcify_bridge(libraries: dict) -> VerifiedContract:
    """Return a Sourcify record with merged library settings, as older caches hold them."""
    return replace(_etherscan_bridge(), sources=SOURCES, settings={"libraries": libraries}, provider="Sourcify")


@pytest.fixture
def sourcify(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Serve Sourcify payloads by address with the old Bridge cached from Etherscan."""
    contracts: dict[str, Any] = {
        OLD_BRIDGE: _bridge(OLD_DEPOSIT),
        NEW_BRIDGE: _bridge(NEW_DEPOSIT),
        OLD_DEPOSIT: _deposit(VALIDATING_DEPOSIT),
        STALE_DEPOSIT: _deposit(DEPOSIT_SOURCE),
    }
    requested: list[str] = []

    def lookup(_method: str, url: str, **_kwargs: Any) -> Mock:
        address = url.rsplit("/", 1)[-1]
        requested.append(address)
        if address not in contracts:
            raise HTTPError(response=Mock(status_code=404))
        return Mock(**{"json.return_value": contracts[address]})

    monkeypatch.setenv("WAVEY_GIST_API_KEY", "test-key")
    monkeypatch.setattr("utils.sourcify_contract.request_with_retry", lookup)
    # Etherscan has no source for anything that is not already cached.
    unverified = {"status": "1", "result": [{"SourceCode": ""}]}
    monkeypatch.setenv("ETHERSCAN_TOKEN", "test-key")
    monkeypatch.setattr("utils.source_context.fetch_json", Mock(return_value=unverified))
    monkeypatch.setattr("utils.sourcify_layout.fetch_json", Mock(return_value=LAYOUT))
    reset_cache()
    reset_provenance_registry()
    _source_disk_cache.set_positive(_disk_key(1, OLD_BRIDGE), _etherscan_bridge().to_cache_dict())
    yield {"contracts": contracts, "requested": requested}
    reset_cache()


def test_incident_reports_only_the_real_relink(sourcify: dict[str, Any]) -> None:
    """A cached Etherscan side and a new Sourcify side yield the one library that changed."""
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert (diff.old.provider, diff.new.provider) == ("Sourcify", "Sourcify")
    assert [(lib.name, lib.old_address, lib.new_address) for lib in diff.libraries] == [
        ("Deposit", OLD_DEPOSIT, NEW_DEPOSIT)
    ]
    assert STALE_DEPOSIT not in sourcify["requested"]
    assert STALE_SWEEP not in sourcify["requested"]

    rendered = format_impl_diff(diff)
    assert "validateVin" not in rendered
    assert "how its behavior changed is unknown" in rendered
    assert "DepositSweep" not in rendered
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    assert diff.storage.status is StorageCompatibility.COMPATIBLE
    assert f"new deployment {NEW_DEPOSIT} has no verified source" in rendered


def test_incident_gist_reports_the_same_relink(sourcify: dict[str, Any]) -> None:
    """The published diff shows the same address pair and says the library is not compared."""
    with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
        assert publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    body = upload.call_args.args[0]
    assert body.count("linked library ") == 1
    assert f"linked library Deposit: {OLD_DEPOSIT} → {NEW_DEPOSIT}" in body
    assert "its behavior is unknown" in body


@pytest.mark.parametrize("bundled", [True, False])
def test_verified_library_change_is_diffed(sourcify: dict[str, Any], bundled: bool) -> None:
    """A real source change is still shown; storage is covered only by matching source."""
    source = DEPOSIT_SOURCE if bundled else DEPOSIT_SOURCE.replace("{}", "{ audit(); }")
    sourcify["contracts"][OLD_DEPOSIT] = _deposit(DEPOSIT_SOURCE)
    sourcify["contracts"][NEW_DEPOSIT] = _deposit(source)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    files = diff.libraries[0].files
    assert files is not None and files.is_empty == bundled
    expected = StorageCompatibility.COMPATIBLE if bundled else StorageCompatibility.UNKNOWN
    assert diff.storage_status is expected
    assert ("different source than the implementation's bundled copy" in format_impl_diff(diff)) != bundled


def test_mixed_providers_still_resolve_the_same_libraries(sourcify: dict[str, Any]) -> None:
    """Without a common provider, paths and duplicate names do not create false relinks."""
    del sourcify["contracts"][OLD_BRIDGE]
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert (diff.old.provider, diff.new.provider) == ("Etherscan", "Sourcify")
    assert [(lib.old_address, lib.new_address) for lib in diff.libraries] == [(OLD_DEPOSIT, NEW_DEPOSIT)]
    assert "different source providers" in format_impl_diff(diff)


def test_missing_runtime_links_leave_the_library_unconfirmed(sourcify: dict[str, Any]) -> None:
    """Configured addresses the compiler ignored are a gap, not a relink."""
    sourcify["contracts"][NEW_BRIDGE] = _payload("Bridge", BRIDGE_FILE, SOURCES, STALE_SETTINGS, None)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.libraries == []
    assert diff.settings.unconfirmed_libraries == ["Deposit", "DepositSweep", "Wallets"]
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    rendered = format_impl_diff(diff)
    assert STALE_DEPOSIT not in rendered
    assert "Some linked libraries were not compared" in rendered
    assert STALE_DEPOSIT not in sourcify["requested"]


def test_cached_merged_records_resolve_to_the_observed_link() -> None:
    """Records cached with both addresses need no refetch to give the right one."""
    record = _sourcify_bridge({**STALE_SETTINGS["libraries"], DEPOSIT_FILE: {"Deposit": NEW_DEPOSIT}})
    restored = VerifiedContract.from_cache_dict(record.to_cache_dict())
    assert restored is not None
    assert [(lib.file, lib.address) for lib in linked_libraries(restored)] == [(DEPOSIT_FILE, NEW_DEPOSIT)]
    assert unconfirmed_libraries(restored) == ["DepositSweep", "Wallets"]


@pytest.mark.parametrize(
    ("imports", "expected"),
    [
        ('import "./Wallets.sol";', WALLETS_FILE),
        (f'import {{Wallets}} from "{VENDORED_WALLETS_FILE}";', VENDORED_WALLETS_FILE),
        (f'import {{Other}} from "{VENDORED_WALLETS_FILE}"; import "./Wallets.sol";', WALLETS_FILE),
        ('import "./Wallets.sol"; import {Wallets as W} from "ecdsa/Wallets.sol";', BRIDGE_FILE),
        ("", BRIDGE_FILE),
    ],
)
def test_duplicate_names_resolve_through_direct_imports(imports: str, expected: str) -> None:
    """An ambiguous declaration keeps its original key instead of being guessed."""
    contract = _etherscan_bridge()
    contract = replace(
        contract,
        sources={**contract.sources, BRIDGE_FILE: f"{imports}\ncontract Bridge {{}}"},
        settings={"libraries": {BRIDGE_FILE: {"Wallets": WALLETS}}},
    )
    assert [lib.file for lib in linked_libraries(contract)] == [expected]


def test_distinct_libraries_with_one_name_stay_separate() -> None:
    """Two deployed libraries sharing a name are compared by declaration."""
    old = _sourcify_bridge({WALLETS_FILE: {"Wallets": "0x01"}, VENDORED_WALLETS_FILE: {"Wallets": "0x02"}})
    new = _sourcify_bridge({WALLETS_FILE: {"Wallets": "0x01"}, VENDORED_WALLETS_FILE: {"Wallets": "0x03"}})
    assert compare_libraries(old, new).relinked == [Relink("Wallets", "0x02", "0x03")]


def test_moved_library_file_is_paired_by_name() -> None:
    """A library whose file moved is one relink, and none when its address is the same."""
    old = _sourcify_bridge({"old/Lib.sol": {"Lib": "0x01", "Same": "0x05"}})
    new = _sourcify_bridge({"new/Lib.sol": {"Lib": "0x02", "Same": "0x05"}, "new/Added.sol": {"Added": "0x03"}})
    assert compare_libraries(old, new).relinked == [
        Relink("Added", NOT_LINKED, "0x03"),
        Relink("Lib", "0x01", "0x02"),
    ]


@pytest.mark.parametrize(
    ("new_match", "refetched_match", "providers"),
    [
        ("match", "match", ["Sourcify"]),
        ("match", "creation_only_match", ["Sourcify", "Etherscan"]),
        ("creation_only_match", "match", ["Etherscan"]),
    ],
)
def test_creation_only_matches_do_not_replace_runtime_evidence(
    new_match: str, refetched_match: str, providers: list[str]
) -> None:
    """Sourcify goes first only while it can supply runtime-matched records."""
    old = _etherscan_bridge()
    new = replace(_sourcify_bridge({}), match_quality=new_match)

    def fetch(_chain: int, _address: str, provider: str, **_kwargs: Any) -> VerifiedContract:
        return replace(old, provider=provider, match_quality=refetched_match if provider == "Sourcify" else None)

    with patch("utils.source_pair.fetch_contract_from_provider", side_effect=fetch) as refetch:
        aligned = align_source_providers(1, (OLD_BRIDGE, old), (NEW_BRIDGE, new))
    assert [call.args[2] for call in refetch.call_args_list] == providers
    assert {record.provider for record in aligned} == {providers[-1]}


def _code(*addresses: str) -> bytes:
    """Return runtime bytecode that calls the given libraries."""
    return b"".join(b"\x73" + bytes.fromhex(address[2:]) + b"\xf4" for address in addresses)


def _with_codes(old: bytes, new: bytes) -> Any:
    """Serve runtime bytecode for the two implementations."""
    client = MagicMock()
    client.execute_batch.return_value = [old, new]
    return patch("utils.linked_libraries.ChainManager.get_client", return_value=client)


def test_configured_but_unused_library_is_not_a_change(sourcify: dict[str, Any]) -> None:
    """Projects list all their libraries for every contract; only those in the bytecode count."""
    for address, unused in ((OLD_BRIDGE, "0x" + "11" * 20), (NEW_BRIDGE, "0x" + "22" * 20)):
        settings = {"evmVersion": "london", "libraries": {WALLETS_FILE: {"Wallets": unused}}}
        links = {f"{SWEEP_FILE}:DepositSweep": SWEEP}
        sourcify["contracts"][address] = _payload("Bridge", BRIDGE_FILE, SOURCES, settings, links)
    with _with_codes(_code(SWEEP), _code(SWEEP)):
        diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
        assert diff is not None
        assert diff.libraries == []
        assert "Wallets" not in format_impl_diff(diff)
        with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
            publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert "Wallets" not in upload.call_args.args[0].split("## Deployment changes")[-1]


def test_bytecode_confirms_configured_addresses(sourcify: dict[str, Any]) -> None:
    """Without observed links, only addresses found in the bytecode are compared."""
    sourcify["contracts"][NEW_BRIDGE] = _payload("Bridge", BRIDGE_FILE, SOURCES, STALE_SETTINGS, None)
    with _with_codes(_code(OLD_DEPOSIT, SWEEP, WALLETS), _code(NEW_DEPOSIT, SWEEP, WALLETS)):
        diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.libraries == []
    assert diff.settings.unconfirmed_libraries == ["Deposit", "DepositSweep"]
    assert diff.storage_status is StorageCompatibility.UNKNOWN


@pytest.mark.parametrize("checked", [True, False])
def test_unconfirmed_bytecode_is_stated(sourcify: dict[str, Any], checked: bool) -> None:
    """A relink resting on metadata alone says so."""
    codes = (_code(OLD_DEPOSIT, SWEEP, WALLETS), _code(NEW_DEPOSIT, SWEEP, WALLETS)) if checked else (b"", b"")
    with _with_codes(*codes):
        diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert [lib.new_address for lib in diff.libraries] == [NEW_DEPOSIT]
    assert ("runtime bytecode was unavailable" in format_impl_diff(diff)) != checked


def test_creation_only_library_source_is_not_diffed(sourcify: dict[str, Any]) -> None:
    """Source that was never matched to the running code cannot show what changed."""
    unverified = {**_deposit(DEPOSIT_SOURCE), "runtimeMatch": None}
    sourcify["contracts"][NEW_DEPOSIT] = unverified
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert diff.libraries[0].files is None
    rendered = format_impl_diff(diff)
    assert "validateVin" not in rendered
    assert "not verified against its runtime bytecode" in rendered
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def _nested_deposit(nested: str) -> dict:
    """Return a Deposit deployment that itself links Wallets."""
    sources = {DEPOSIT_FILE: DEPOSIT_SOURCE, WALLETS_FILE: SOURCES[WALLETS_FILE]}
    links = {f"{WALLETS_FILE}:Wallets": nested}
    return _payload("Deposit", DEPOSIT_FILE, sources, {"evmVersion": "london"}, links)


@pytest.mark.parametrize("nested", [WALLETS, "0x" + "33" * 20])
def test_library_linked_by_a_library_is_covered(sourcify: dict[str, Any], nested: str) -> None:
    """A verified library that delegates to a changed one leaves storage unchecked."""
    sourcify["contracts"][OLD_DEPOSIT] = _nested_deposit(WALLETS)
    sourcify["contracts"][NEW_DEPOSIT] = _nested_deposit(nested)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    changed = nested != WALLETS
    assert diff.storage_status is (StorageCompatibility.UNKNOWN if changed else StorageCompatibility.COMPATIBLE)
    assert ("own linked libraries changed or are unconfirmed (Wallets)" in format_impl_diff(diff)) == changed


@pytest.mark.parametrize(
    ("body", "verified", "status"),
    [
        ("Wallets.close();", False, StorageCompatibility.UNKNOWN),
        ("Wallets.close();", True, StorageCompatibility.COMPATIBLE),
        ("total;", False, StorageCompatibility.COMPATIBLE),
    ],
)
def test_newly_reached_function_of_an_unchanged_library(
    sourcify: dict[str, Any], body: str, verified: bool, status: StorageCompatibility
) -> None:
    """An unchanged address still needs verified source once new functions of it are called."""
    changed = BRIDGE_SOURCE.replace("total; }", f"total; function run() external {{ {body} }} }}")
    payload = _bridge(OLD_DEPOSIT)
    payload["sources"] = {**payload["sources"], BRIDGE_FILE: {"content": changed}}
    sourcify["contracts"][NEW_BRIDGE] = payload
    if verified:
        sourcify["contracts"][WALLETS] = _payload(
            "Wallets", WALLETS_FILE, {WALLETS_FILE: SOURCES[WALLETS_FILE]}, {"evmVersion": "london"}, None
        )
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert diff.libraries == []
    assert diff.storage_status is status
    assert ("newly reaches close()" in format_impl_diff(diff)) == (status is StorageCompatibility.UNKNOWN)


def test_ambiguous_library_addresses_are_reported_but_not_diffed(sourcify: dict[str, Any]) -> None:
    """Two addresses that may belong to different libraries are not compared as one."""
    old = _etherscan_bridge()
    old = replace(
        old,
        sources={**old.sources, BRIDGE_FILE: "contract Bridge { uint256 public total; }"},
        settings={"evmVersion": "london", "libraries": {BRIDGE_FILE: {"Wallets": OLD_DEPOSIT}}},
    )
    _source_disk_cache.set_positive(_disk_key(1, OLD_BRIDGE), old.to_cache_dict())
    del sourcify["contracts"][OLD_BRIDGE]
    links = {f"{VENDORED_WALLETS_FILE}:Wallets": STALE_DEPOSIT}
    sourcify["contracts"][NEW_BRIDGE] = _payload("Bridge", BRIDGE_FILE, old.sources, {"evmVersion": "london"}, links)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert [(lib.ambiguous, lib.files) for lib in diff.libraries] == [(True, None)]
    rendered = format_impl_diff(diff)
    assert "may be different libraries" in rendered
    assert "validateVin" not in rendered
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def test_missing_settings_leave_libraries_unconfirmed_in_both_reports(sourcify: dict[str, Any]) -> None:
    """A record without settings does not mean that no library was linked."""
    old = replace(_etherscan_bridge(), settings={})
    _source_disk_cache.set_positive(_disk_key(1, OLD_BRIDGE), old.to_cache_dict())
    del sourcify["contracts"][OLD_BRIDGE]
    with _with_codes(_code(OLD_DEPOSIT, SWEEP, WALLETS), _code(NEW_DEPOSIT, SWEEP, WALLETS)):
        diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
        with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
            publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.libraries == []
    assert diff.settings.unconfirmed_libraries == ["Deposit"]
    assert NOT_LINKED not in format_impl_diff(diff)
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    body = upload.call_args.args[0]
    assert body.count("linked library ") == 1
    assert "linked library Deposit: deployed address unconfirmed" in body
    assert "compiler settings unavailable" in body
