"""Regression tests for the tBTC Bridge upgrade that reported a stale linked library (#534)."""

from collections.abc import Iterator
from dataclasses import replace
from time import monotonic
from typing import Any
from unittest.mock import Mock, patch

import pytest
from requests import HTTPError, Timeout

from utils.impl_diff import diff_implementations, format_impl_diff, reset_provenance_registry
from utils.linked_libraries import (
    NOT_LINKED,
    Relink,
    compare_deployed_libraries,
    compare_libraries,
    linked_libraries,
    unconfirmed_libraries,
)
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


def _code(*addresses: str) -> bytes:
    """Return runtime bytecode that calls the given libraries."""
    return b"".join(b"\x73" + bytes.fromhex(address[2:]) + b"\xf4" for address in addresses)


@pytest.fixture
def sourcify(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Serve Sourcify payloads and bytecode by address, with the old Bridge cached from Etherscan."""
    contracts: dict[str, Any] = {
        OLD_BRIDGE: _bridge(OLD_DEPOSIT),
        NEW_BRIDGE: _bridge(NEW_DEPOSIT),
        OLD_DEPOSIT: _deposit(VALIDATING_DEPOSIT),
        STALE_DEPOSIT: _deposit(DEPOSIT_SOURCE),
    }
    codes = {
        OLD_BRIDGE: _code(OLD_DEPOSIT, SWEEP, WALLETS),
        NEW_BRIDGE: _code(NEW_DEPOSIT, SWEEP, WALLETS),
        OLD_DEPOSIT: _code(WALLETS),
        NEW_DEPOSIT: _code(WALLETS),
    }
    requested: list[str] = []

    def runtime_codes(_chain: int, old: str, new: str, _deadline: float | None = None) -> tuple[bytes, bytes] | None:
        return (codes[old], codes[new]) if old in codes and new in codes else None

    def lookup(_method: str, url: str, **_kwargs: Any) -> Mock:
        address = url.rsplit("/", 1)[-1]
        requested.append(address)
        if address not in contracts:
            raise HTTPError(response=Mock(status_code=404))
        return Mock(**{"json.return_value": contracts[address]})

    monkeypatch.setenv("WAVEY_GIST_API_KEY", "test-key")
    monkeypatch.setattr("utils.sourcify_contract.request_with_retry", lookup)
    monkeypatch.setattr("utils.linked_libraries._runtime_codes", runtime_codes)
    # Etherscan has no source for anything that is not already cached.
    unverified = {"status": "1", "result": [{"SourceCode": ""}]}
    monkeypatch.setenv("ETHERSCAN_TOKEN", "test-key")
    monkeypatch.setattr("utils.source_context.fetch_json", Mock(return_value=unverified))
    monkeypatch.setattr("utils.sourcify_layout.fetch_json", Mock(return_value=LAYOUT))
    reset_cache()
    reset_provenance_registry()
    _source_disk_cache.set_positive(_disk_key(1, OLD_BRIDGE), _etherscan_bridge().to_cache_dict())
    yield {"contracts": contracts, "requested": requested, "codes": codes}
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
    sourcify["codes"].clear()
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


def test_configured_but_unused_library_is_not_a_change(sourcify: dict[str, Any]) -> None:
    """Projects list all their libraries for every contract; only those in the bytecode count."""
    for address, unused in ((OLD_BRIDGE, "0x" + "11" * 20), (NEW_BRIDGE, "0x" + "22" * 20)):
        settings = {"evmVersion": "london", "libraries": {WALLETS_FILE: {"Wallets": unused}}}
        links = {f"{SWEEP_FILE}:DepositSweep": SWEEP}
        sourcify["contracts"][address] = _payload("Bridge", BRIDGE_FILE, SOURCES, settings, links)
        sourcify["codes"][address] = _code(SWEEP)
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
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.libraries == []
    assert diff.settings.unconfirmed_libraries == ["Deposit", "DepositSweep"]
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def _declared_stale_bridge() -> dict:
    """Return a Bridge whose settings name a stale address under the declaring file."""
    libraries = {
        DEPOSIT_FILE: {"Deposit": STALE_DEPOSIT},
        SWEEP_FILE: {"DepositSweep": SWEEP},
        WALLETS_FILE: {"Wallets": WALLETS},
    }
    settings = {"evmVersion": "london", "libraries": libraries}
    return _payload("Bridge", BRIDGE_FILE, SOURCES, settings, None)


def test_metadata_alone_supports_no_source_diff(sourcify: dict[str, Any]) -> None:
    """Without bytecode, a changed address may be stale, so its source is not even fetched."""
    sourcify["codes"].clear()
    sourcify["contracts"][NEW_BRIDGE] = _declared_stale_bridge()
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert [lib.files for lib in diff.libraries] == [None]
    rendered = format_impl_diff(diff)
    assert "validateVin" not in rendered
    assert "may be stale; the runtime bytecode was unavailable" in rendered
    assert STALE_DEPOSIT not in sourcify["requested"]
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
        publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert "may be stale; the runtime bytecode was unavailable" in upload.call_args.args[0]


def test_address_missing_from_one_bytecode_is_not_a_removal(sourcify: dict[str, Any]) -> None:
    """A library used on one side and absent under its configured address on the other is unconfirmed."""
    sourcify["contracts"][NEW_BRIDGE] = _declared_stale_bridge()
    sourcify["contracts"][OLD_DEPOSIT] = _deposit(DEPOSIT_SOURCE)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.libraries == []
    assert diff.settings.unconfirmed_libraries == ["Deposit"]
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def test_records_sharing_a_stale_address_do_not_hide_a_relink(sourcify: dict[str, Any]) -> None:
    """Agreement between two records is not evidence: both can name the same old deployment."""
    for address in (OLD_BRIDGE, NEW_BRIDGE):
        sourcify["contracts"][address] = _declared_stale_bridge()
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.settings.unconfirmed_libraries == ["Deposit"]
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
        publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert "linked library Deposit: deployed address unconfirmed" in upload.call_args.args[0]


def test_records_that_agree_stay_unchecked_without_bytecode(sourcify: dict[str, Any]) -> None:
    """When the bytecode is unavailable, matching addresses do not support COMPATIBLE."""
    sourcify["codes"].clear()
    sourcify["contracts"][NEW_BRIDGE] = _bridge(OLD_DEPOSIT)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert diff.libraries == []
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    assert "may be stale; the runtime bytecode was unavailable" in format_impl_diff(diff)


@pytest.mark.parametrize("constant", [False, True])
def test_stale_address_used_as_a_value_is_not_a_link(sourcify: dict[str, Any], constant: bool) -> None:
    """An immutable or a constant holding the stale address does not show that it is linked."""
    payload = _declared_stale_bridge()
    value = b"\x7f" + bytes(12) + bytes.fromhex(STALE_DEPOSIT[2:])
    if constant:
        value = _code(STALE_DEPOSIT)
        source = BRIDGE_SOURCE + f"address constant PREVIOUS = {STALE_DEPOSIT};"
        payload["sources"] = {**payload["sources"], BRIDGE_FILE: {"content": source}}
    sourcify["contracts"][NEW_BRIDGE] = payload
    sourcify["codes"][NEW_BRIDGE] += value
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert diff.libraries == []
    assert diff.settings.unconfirmed_libraries == ["Deposit"]
    assert STALE_DEPOSIT not in sourcify["requested"]
    assert "validateVin" not in format_impl_diff(diff)
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def test_proven_removal_is_reported(sourcify: dict[str, Any]) -> None:
    """With every pushed address accounted for, a configured library that is absent is unused."""
    sourcify["contracts"][NEW_BRIDGE] = _declared_stale_bridge()
    sourcify["codes"][NEW_BRIDGE] = _code(SWEEP, WALLETS)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None and diff.settings is not None
    assert [(lib.name, lib.old_address, lib.new_address) for lib in diff.libraries] == [
        ("Deposit", OLD_DEPOSIT, NOT_LINKED)
    ]
    assert diff.settings.unconfirmed_libraries == []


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
    sourcify["codes"][NEW_DEPOSIT] = _code(nested)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    changed = nested != WALLETS
    assert diff.storage_status is (StorageCompatibility.UNKNOWN if changed else StorageCompatibility.COMPATIBLE)
    assert ("its own linked libraries changed or are unconfirmed (Wallets)" in format_impl_diff(diff)) == changed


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
    sourcify["codes"][NEW_BRIDGE] = sourcify["codes"][OLD_BRIDGE]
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
    sourcify["codes"][OLD_BRIDGE], sourcify["codes"][NEW_BRIDGE] = _code(OLD_DEPOSIT), _code(STALE_DEPOSIT)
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


@pytest.mark.parametrize("nested_verified", [True, False])
def test_newly_reached_function_of_a_nested_library(sourcify: dict[str, Any], nested_verified: bool) -> None:
    """An upgraded library calling a new function of its unchanged library needs that source."""
    wallets = "library Wallets { function close() external {} function open() external {} }"
    for bridge, deposit, call in ((OLD_BRIDGE, OLD_DEPOSIT, "close"), (NEW_BRIDGE, NEW_DEPOSIT, "open")):
        sources = {
            DEPOSIT_FILE: f'import "./Wallets.sol"; library Deposit {{ function reveal() external {{ Wallets.{call}(); }} }}',
            WALLETS_FILE: wallets,
        }
        links = {f"{WALLETS_FILE}:Wallets": WALLETS}
        sourcify["contracts"][deposit] = _payload("Deposit", DEPOSIT_FILE, sources, {"evmVersion": "london"}, links)
        payload = _bridge(deposit)
        payload["sources"] = {path: {"content": text} for path, text in {**SOURCES, **sources}.items()}
        sourcify["contracts"][bridge] = payload
    if nested_verified:
        sourcify["contracts"][WALLETS] = _payload(
            "Wallets", WALLETS_FILE, {WALLETS_FILE: wallets}, {"evmVersion": "london"}, None
        )
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    expected = StorageCompatibility.COMPATIBLE if nested_verified else StorageCompatibility.UNKNOWN
    assert diff.storage_status is expected
    assert ("linked library Deposit newly reaches open()" in format_impl_diff(diff)) != nested_verified


def test_two_ambiguous_records_stay_ambiguous() -> None:
    """Sharing the referring file's key does not show that both sides mean the same library."""
    record = _etherscan_bridge()
    sources = {**record.sources, BRIDGE_FILE: "contract Bridge {}"}
    old, new = (
        replace(record, sources=sources, settings={"libraries": {BRIDGE_FILE: {"Wallets": address}}})
        for address in (OLD_DEPOSIT, STALE_DEPOSIT)
    )
    assert compare_libraries(old, new).relinked == [Relink("Wallets", OLD_DEPOSIT, STALE_DEPOSIT, ambiguous=True)]


def _compare_with_rpc(responses: list[Any], *, deadline: float | None = None) -> tuple[Any, Mock]:
    """Compare a changed library with the given replies from two RPC providers."""
    old, new = (_sourcify_bridge({DEPOSIT_FILE: {"Deposit": address}}) for address in (OLD_DEPOSIT, NEW_DEPOSIT))
    client = Mock(provider_urls=["https://one.example", "https://two.example"])
    with (
        patch("utils.linked_libraries.ChainManager.get_client", return_value=client),
        patch("utils.linked_libraries.request_with_retry", side_effect=responses) as request,
    ):
        links = compare_deployed_libraries(1, (OLD_BRIDGE, old), (NEW_BRIDGE, new), deadline=deadline)
    return links, request


def test_bytecode_lookup_tries_each_provider_once() -> None:
    """A failing provider is not retried, and batch replies may come in any order."""
    codes = [{"id": 1, "result": f"0x{_code(NEW_DEPOSIT).hex()}"}, {"id": 0, "result": f"0x{_code(OLD_DEPOSIT).hex()}"}]
    links, request = _compare_with_rpc([Timeout(), Mock(**{"json.return_value": codes})])
    assert links.checked_on_chain
    assert links.relinked == [Relink("Deposit", OLD_DEPOSIT, NEW_DEPOSIT)]
    assert [call.args[1] for call in request.call_args_list] == ["https://one.example", "https://two.example"]
    assert all(call.kwargs["retries"] == 0 for call in request.call_args_list)


def test_malformed_bytecode_replies_leave_addresses_unchecked() -> None:
    """RPC errors and empty code are not evidence."""
    replies = [{"error": {"code": -32000}}, [{"id": 0, "result": "0x"}, {"id": 1, "result": "0x"}]]
    links, request = _compare_with_rpc([Mock(**{"json.return_value": reply}) for reply in replies])
    assert not links.checked_on_chain
    assert request.call_count == 2


@pytest.mark.parametrize(("remaining", "requests"), [(0.5, 0), (3, 2), (60, 2)])
def test_bytecode_lookup_respects_the_deadline(remaining: float, requests: int) -> None:
    """No lookup starts near the deadline, and none may run past it."""
    links, request = _compare_with_rpc([Timeout(), Timeout()], deadline=monotonic() + remaining)
    assert not links.checked_on_chain
    assert request.call_count == requests
    assert all(0 < call.kwargs["timeout"] <= min(5, remaining) for call in request.call_args_list)


def test_gist_passes_its_deadline_to_the_bytecode_lookup(sourcify: dict[str, Any]) -> None:
    """The published diff shares one deadline across every request."""
    deadline = monotonic() + 30
    with (
        patch("utils.linked_libraries._runtime_codes", return_value=None) as lookup,
        patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x"),
    ):
        publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1, deadline=deadline)
    assert lookup.call_args.args[-1] == deadline
