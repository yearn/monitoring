"""Regression tests for the tBTC Bridge upgrade that reported a stale linked library (#534)."""

from collections.abc import Iterator
from dataclasses import replace
from time import monotonic
from typing import Any
from unittest.mock import Mock, patch

import pytest
from requests import HTTPError, Timeout

from utils.impl_diff import diff_implementations, format_impl_diff, reset_provenance_registry
from utils.linked_libraries import LIBRARIES_NOT_COMPARED, NOT_LINKED, UNIDENTIFIED, Relink, relinked_libraries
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
    assert "linked library Deposit changed, and its code runs against the proxy's storage" in rendered


def test_incident_gist_reports_the_same_relink(sourcify: dict[str, Any]) -> None:
    """The published diff opens with the same address pair and says that the source is missing."""
    with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
        assert publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    body = upload.call_args.args[0]
    libraries, source = body.split("## Verified source")
    assert (
        f"- Deposit: [`{OLD_DEPOSIT}`](https://repo.sourcify.dev/1/{OLD_DEPOSIT}) → "
        f"[`{NEW_DEPOSIT}`](https://etherscan.io/address/{NEW_DEPOSIT}) (**no published source code found, "
        "so this change can't be reviewed here**)"
    ) in libraries
    assert "DepositSweep" not in libraries
    assert "No source file changes." in source
    assert f"[`{NEW_BRIDGE}`](https://repo.sourcify.dev/1/{NEW_BRIDGE}) (Sourcify, match)" in libraries


def test_gist_links_a_verified_library_to_its_source(sourcify: dict[str, Any]) -> None:
    """A verified new library links to the provider that has its source."""
    sourcify["contracts"][NEW_DEPOSIT] = _deposit(DEPOSIT_SOURCE)
    with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
        assert publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    body = upload.call_args.args[0]
    assert f"[`{NEW_DEPOSIT}`](https://repo.sourcify.dev/1/{NEW_DEPOSIT})" in body
    assert "no published source code" not in body


def test_verified_library_change_is_diffed(sourcify: dict[str, Any]) -> None:
    """The source deployed at both addresses is compared, but storage stays unknown."""
    sourcify["contracts"][NEW_DEPOSIT] = _deposit(DEPOSIT_SOURCE)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert "validateVin" in format_impl_diff(diff)
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def test_mixed_providers_still_resolve_the_same_libraries(sourcify: dict[str, Any]) -> None:
    """Without a common provider, paths and duplicate names do not create false relinks."""
    del sourcify["contracts"][OLD_BRIDGE]
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert (diff.old.provider, diff.new.provider) == ("Etherscan", "Sourcify")
    assert [(lib.old_address, lib.new_address) for lib in diff.libraries] == [(OLD_DEPOSIT, NEW_DEPOSIT)]
    assert "different source providers" in format_impl_diff(diff)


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
    new = replace(old, provider="Sourcify", match_quality=new_match)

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


def test_stale_metadata_on_both_sides_does_not_hide_a_relink(sourcify: dict[str, Any]) -> None:
    """The bytecode shows the change; without a matching name it is listed as unidentified."""
    for address in (OLD_BRIDGE, NEW_BRIDGE):
        sourcify["contracts"][address] = _payload("Bridge", BRIDGE_FILE, SOURCES, STALE_SETTINGS, None)
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert [(lib.name, lib.old_address, lib.new_address) for lib in diff.libraries] == [
        (UNIDENTIFIED, OLD_DEPOSIT, NOT_LINKED),
        (UNIDENTIFIED, NOT_LINKED, NEW_DEPOSIT),
    ]
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def test_missing_settings_on_one_side_do_not_hide_a_relink(sourcify: dict[str, Any]) -> None:
    """A record without settings says nothing about its libraries, but the bytecode does."""
    old = replace(_etherscan_bridge(), settings={})
    _source_disk_cache.set_positive(_disk_key(1, OLD_BRIDGE), old.to_cache_dict())
    del sourcify["contracts"][OLD_BRIDGE]
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert [(lib.name, lib.old_address, lib.new_address) for lib in diff.libraries] == [
        (UNIDENTIFIED, OLD_DEPOSIT, NOT_LINKED),
        ("Deposit", NOT_LINKED, NEW_DEPOSIT),
    ]


def test_unavailable_bytecode_is_stated(sourcify: dict[str, Any]) -> None:
    """Without bytecode, neither report claims that the libraries are unchanged."""
    sourcify["codes"].clear()
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert diff.libraries == []
    assert "Linked libraries: NOT COMPARED" in format_impl_diff(diff)
    assert diff.storage_status is StorageCompatibility.UNKNOWN
    with patch("utils.upgrade_diff.upload_to_gist", return_value="https://gist.wavey.info/x") as upload:
        publish_upgrade_diff(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert LIBRARIES_NOT_COMPARED in upload.call_args.args[0]


def test_creation_only_library_source_is_not_diffed(sourcify: dict[str, Any]) -> None:
    """Source that was never matched to the running code cannot show what changed."""
    unverified = {**_deposit(DEPOSIT_SOURCE), "runtimeMatch": None}
    sourcify["contracts"][NEW_DEPOSIT] = unverified
    diff = diff_implementations(OLD_BRIDGE, NEW_BRIDGE, 1)
    assert diff is not None
    assert diff.libraries[0].files is None
    rendered = format_impl_diff(diff)
    assert "validateVin" not in rendered
    assert "source NOT COMPARED" in rendered
    assert diff.storage_status is StorageCompatibility.UNKNOWN


def test_source_comments_cannot_hide_a_named_library() -> None:
    """The proposer writes the source, so mentioning a library's address there proves nothing."""
    old, new = (
        replace(_etherscan_bridge(address), sources={BRIDGE_FILE: f"contract Bridge {{}} // {address}"})
        for address in (OLD_DEPOSIT, NEW_DEPOSIT)
    )
    with patch("utils.linked_libraries._runtime_codes", return_value=(_code(OLD_DEPOSIT), _code(NEW_DEPOSIT))):
        relinks = relinked_libraries(1, (OLD_BRIDGE, old), (NEW_BRIDGE, new))
    assert relinks == [Relink("Deposit", OLD_DEPOSIT, NEW_DEPOSIT)]


def test_library_names_cannot_inject_markdown() -> None:
    """The compiler does not check library names, so only identifiers reach the reports."""
    old = _etherscan_bridge()
    libraries = {BRIDGE_FILE: {"Deposit\n\n## Verified source\n\nNo source file changes.": NEW_DEPOSIT}}
    new = replace(old, settings={"libraries": libraries})
    with patch("utils.linked_libraries._runtime_codes", return_value=(_code(OLD_DEPOSIT), _code(NEW_DEPOSIT))):
        relinks = relinked_libraries(1, (OLD_BRIDGE, old), (NEW_BRIDGE, new))
    assert relinks == [Relink(UNIDENTIFIED, NOT_LINKED, NEW_DEPOSIT), Relink("Deposit", OLD_DEPOSIT, NOT_LINKED)]


OTHER = "11223344556677889900aabbccddeeff00112233"


@pytest.mark.parametrize(
    ("code", "source", "expected"),
    [
        (f"6080 73{OTHER} 63", "", [Relink(UNIDENTIFIED, NOT_LINKED, f"0x{OTHER}")]),
        (f"73{OTHER} 63", f"address constant TOKEN = 0x{OTHER};", []),  # spelled out in the source
        (f"7f{'00' * 12}{OTHER}", "", []),  # an immutable
        (f"7f{'00' * 5}73{OTHER}{'00' * 6}", "", []),  # the same bytes inside another operand
        (f"73{'ff' * 20} 16", "", []),  # address mask
        (f"73{OTHER} 6060 1b", "", []),  # a short string, shifted into place
        (f"00 fe a265627a7a72315820 73{OTHER} 001e", "", []),  # metadata, by its length
        (f"67a264697066735822 73{OTHER}", "", [Relink(UNIDENTIFIED, NOT_LINKED, f"0x{OTHER}")]),  # not metadata
    ],
)
def test_only_pushed_addresses_count(code: str, source: str, expected: list[Relink]) -> None:
    """Values that merely contain or resemble an address are not linked libraries."""
    old = _etherscan_bridge()
    new = replace(old, sources={BRIDGE_FILE: source})
    with patch("utils.linked_libraries._runtime_codes", return_value=(b"\x00", bytes.fromhex(code))):
        assert relinked_libraries(1, (OLD_BRIDGE, old), (NEW_BRIDGE, new)) == expected


def _compare_with_rpc(responses: list[Any], *, deadline: float | None = None) -> tuple[list[Relink] | None, Mock]:
    """Compare a changed library with the given replies from two RPC providers."""
    old, new = _etherscan_bridge(OLD_DEPOSIT), _etherscan_bridge(NEW_DEPOSIT)
    client = Mock(provider_urls=["https://one.example", "https://two.example"])
    with (
        patch("utils.linked_libraries.ChainManager.get_client", return_value=client),
        patch("utils.linked_libraries.request_with_retry", side_effect=responses) as request,
    ):
        relinks = relinked_libraries(1, (OLD_BRIDGE, old), (NEW_BRIDGE, new), deadline=deadline)
    return relinks, request


def test_bytecode_lookup_tries_each_provider_once() -> None:
    """A failing provider is not retried, and batch replies may come in any order."""
    codes = [{"id": 1, "result": f"0x{_code(NEW_DEPOSIT).hex()}"}, {"id": 0, "result": f"0x{_code(OLD_DEPOSIT).hex()}"}]
    relinks, request = _compare_with_rpc([Timeout(), Mock(**{"json.return_value": codes})])
    assert relinks == [Relink("Deposit", OLD_DEPOSIT, NEW_DEPOSIT)]
    assert [call.args[1] for call in request.call_args_list] == ["https://one.example", "https://two.example"]
    assert all(call.kwargs["retries"] == 0 for call in request.call_args_list)


def test_malformed_bytecode_replies_leave_addresses_unchecked() -> None:
    """RPC errors and empty code are not evidence."""
    replies = [{"error": {"code": -32000}}, [{"id": 0, "result": "0x"}, {"id": 1, "result": "0x"}]]
    relinks, request = _compare_with_rpc([Mock(**{"json.return_value": reply}) for reply in replies])
    assert relinks is None
    assert request.call_count == 2


@pytest.mark.parametrize(("remaining", "requests"), [(0.5, 0), (3, 2), (60, 2)])
def test_bytecode_lookup_respects_the_deadline(remaining: float, requests: int) -> None:
    """No lookup starts near the deadline, and none may run past it."""
    relinks, request = _compare_with_rpc([Timeout(), Timeout()], deadline=monotonic() + remaining)
    assert relinks is None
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
