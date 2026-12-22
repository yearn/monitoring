"""Which externally deployed libraries a verified contract is really linked to.

Standard-json ``settings.libraries`` is keyed by ``file -> name -> address``, but
the file key means different things in practice. solc only honors the file that
*declares* the library, and Sourcify reports the addresses it observed in the
bytecode under that same file. Deployment tools often write the *referring*
contract's file instead: Etherscan records carry the real address there, while a
Sourcify record keeps whatever the compiler input said, which can be an address
from an older deployment (yearn/monitoring#534).

Every entry is therefore resolved to the declaring file first, and an entry under
the declaring file wins. Records cached before this rule existed hold both
entries, so resolving on read corrects them too.

Metadata can also list libraries the contract never uses: projects configure all
of theirs for every contract. An apparent change is therefore checked against the
runtime bytecode, which contains the address of every library it calls.
"""

import posixpath
from dataclasses import dataclass, field, replace
from time import monotonic

from requests import RequestException

from utils.chains import Chain
from utils.http_client import request_with_retry
from utils.logger import get_logger
from utils.solidity_text import declarations, import_paths_for
from utils.verified_contract import VerifiedContract
from utils.web3_wrapper import ChainManager

logger = get_logger("utils.linked_libraries")

NOT_LINKED = "(not linked)"

# Per provider, so an unresponsive RPC cannot hold up the alert.
_CODE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class LinkedLibrary:
    """An externally deployed library the contract was linked against."""

    file: str
    name: str
    address: str
    ambiguous: bool = False  # several bundled libraries share the name and none could be singled out


@dataclass(frozen=True)
class Relink:
    """A linked library whose address differs; one side is NOT_LINKED when only the other links it."""

    name: str
    old_address: str
    new_address: str
    ambiguous: bool = False  # the two addresses may belong to different libraries sharing a name


@dataclass(frozen=True)
class LibraryLinks:
    """How the linked libraries of two contracts compare.

    ``unconfirmed`` names libraries whose deployed address is not established on
    one side, so there is no address pair to compare. ``checked_on_chain`` is
    False when changes rest on verified metadata alone.
    """

    relinked: list[Relink] = field(default_factory=list)
    unchanged: list[LinkedLibrary] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)
    checked_on_chain: bool = False


def linked_libraries(contract: VerifiedContract, code: bytes | None = None) -> list[LinkedLibrary]:
    """Libraries linked into the bytecode, one entry per library declaration.

    Args:
        contract: Verified record with the configured libraries.
        code: Runtime bytecode, when available, to drop libraries it does not use.
    """
    return _resolve(contract, code)[0]


def unconfirmed_libraries(contract: VerifiedContract, code: bytes | None = None) -> list[str]:
    """Names configured in the compiler input without evidence of the deployed address.

    solc ignores a key that names a file which does not declare the library, so in
    a Sourcify record such an entry proves nothing unless the observed link or the
    runtime bytecode backs it.
    """
    return _resolve(contract, code)[1]


def compare_deployed_libraries(
    chain_id: int,
    old: tuple[str, VerifiedContract],
    new: tuple[str, VerifiedContract],
    *,
    deadline: float | None = None,
) -> LibraryLinks:
    """Compare linked libraries, confirming any difference against runtime bytecode.

    Args:
        chain_id: Chain on which both contracts are deployed.
        old: Current contract address and its verified record.
        new: Proposed contract address and its verified record.
        deadline: Monotonic deadline for reading the bytecode.

    Returns:
        The comparison. It rests on metadata alone when the bytecode is unavailable.
    """
    links = compare_libraries(old[1], new[1])
    if not links.relinked and not links.unconfirmed:
        return links
    codes = _runtime_codes(chain_id, old[0], new[0], deadline)
    if codes is None:
        return links
    return replace(compare_libraries(old[1], new[1], *codes), checked_on_chain=True)


def compare_libraries(
    old: VerifiedContract, new: VerifiedContract, old_code: bytes | None = None, new_code: bytes | None = None
) -> LibraryLinks:
    """Compare the linked libraries of two verified records without any lookup."""
    old_entries, old_unconfirmed, old_absent = _resolve(old, old_code)
    new_entries, new_unconfirmed, new_absent = _resolve(new, new_code)
    # A configured address missing from the bytecode means that the library is unused
    # there. When the other side does use it, that is too weak to claim it was added or
    # removed: the record may name the wrong address.
    unconfirmed = {
        *old_unconfirmed,
        *new_unconfirmed,
        *(old_absent & {lib.name for lib in new_entries}),
        *(new_absent & {lib.name for lib in old_entries}),
    }
    # A record without settings says nothing about its libraries, which is not "none linked".
    if not old.settings:
        unconfirmed.update(lib.name for lib in new_entries if not _contains(old_code, lib.address))
        old_entries = new_entries
    elif not new.settings:
        unconfirmed.update(lib.name for lib in old_entries if not _contains(new_code, lib.address))
        new_entries = old_entries

    old_libs = {(lib.file, lib.name): lib for lib in old_entries if lib.name not in unconfirmed}
    new_libs = {(lib.file, lib.name): lib for lib in new_entries if lib.name not in unconfirmed}
    pairs = [
        Relink(key[1], old_libs[key].address, new_libs[key].address, old_libs[key].ambiguous or new_libs[key].ambiguous)
        for key in old_libs.keys() & new_libs.keys()
    ]
    only_old = _by_name([lib for key, lib in old_libs.items() if key not in new_libs])
    only_new = _by_name([lib for key, lib in new_libs.items() if key not in old_libs])
    for name in only_old.keys() | only_new.keys():
        # The library's file moved, or one side's declaration is ambiguous.
        before, after = only_old.get(name, {}), only_new.get(name, {})
        shared = before.keys() & after.keys()
        removed = [lib for address, lib in before.items() if address not in shared]
        added = [lib for address, lib in after.items() if address not in shared]
        ambiguous = any(lib.ambiguous for lib in (*removed, *added))
        if len(removed) == len(added) == 1:
            pairs.append(Relink(name, removed[0].address, added[0].address, ambiguous))
            continue
        pairs.extend(Relink(name, lib.address, NOT_LINKED, ambiguous) for lib in removed)
        pairs.extend(Relink(name, NOT_LINKED, lib.address, ambiguous) for lib in added)

    old_addresses = {lib.address.lower() for lib in old_libs.values()}
    return LibraryLinks(
        relinked=sorted(
            (pair for pair in pairs if pair.old_address.lower() != pair.new_address.lower()),
            key=lambda pair: (pair.name, pair.old_address, pair.new_address),
        ),
        unchanged=[lib for lib in new_libs.values() if lib.address.lower() in old_addresses],
        unconfirmed=sorted(unconfirmed),
    )


def _by_name(libraries: list[LinkedLibrary]) -> dict[str, dict[str, LinkedLibrary]]:
    """Library name to its entries keyed by lowercase address."""
    out: dict[str, dict[str, LinkedLibrary]] = {}
    for lib in libraries:
        out.setdefault(lib.name, {})[lib.address.lower()] = lib
    return out


def _runtime_codes(
    chain_id: int, old_address: str, new_address: str, deadline: float | None = None
) -> tuple[bytes, bytes] | None:
    """Runtime bytecode of both contracts, or None when either cannot be read.

    Each provider gets one short attempt. The shared client's retries and backoff can
    take minutes, longer than an alert waits for its source diff.
    """
    addresses = (old_address, new_address)
    payload = [
        {"jsonrpc": "2.0", "id": index, "method": "eth_getCode", "params": [address, "latest"]}
        for index, address in enumerate(addresses)
    ]
    try:
        urls = ChainManager.get_client(Chain.from_chain_id(chain_id)).provider_urls
    except ValueError as error:
        logger.info("No RPC provider to read bytecode on chain %s: %s", chain_id, error)
        return None
    for url in urls:
        remaining = _CODE_TIMEOUT_SECONDS if deadline is None else deadline - monotonic()
        if remaining < 1:
            break
        try:
            response = request_with_retry(
                "post", url, json=payload, timeout=min(_CODE_TIMEOUT_SECONDS, remaining), retries=0, log_errors=False
            )
            codes = {item["id"]: bytes.fromhex(item["result"].removeprefix("0x")) for item in response.json()}
            if codes[0] and codes[1]:
                return codes[0], codes[1]
        except (RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
            # Only the type: the message can contain the provider URL and its key.
            logger.info("Reading bytecode failed on chain %s: %s", chain_id, type(error).__name__)
    return None


def _contains(code: bytes | None, address: str) -> bool:
    """Return whether runtime bytecode embeds an address."""
    digits = address.lower().removeprefix("0x")
    return bool(code) and len(digits) == 40 and bytes.fromhex(digits) in (code or b"")


def _resolve(contract: VerifiedContract, code: bytes | None) -> tuple[list[LinkedLibrary], list[str], set[str]]:
    """Split configured libraries into resolved links, unconfirmed names and names absent from the bytecode."""
    entries = _configured(contract)
    declared = _declaring_files(contract, {entry.name for entry in entries})
    links: dict[tuple[str, str], LinkedLibrary] = {}
    referring: list[LinkedLibrary] = []
    unconfirmed: set[str] = set()
    absent: set[str] = set()
    for entry in entries:
        if entry.file in declared[entry.name]:
            # solc compiles this address in wherever the library is used, so its
            # absence from the runtime bytecode means that the library is unused.
            if not code or _contains(code, entry.address):
                links[(entry.file, entry.name)] = entry
            else:
                absent.add(entry.name)
        elif entry.file and entry.file not in contract.sources and (not code or _contains(code, entry.address)):
            links[(entry.file, entry.name)] = entry
        else:
            referring.append(entry)

    declared_links = {name for _, name in links}
    for entry in referring:
        file = _declaration_for(contract, entry, declared[entry.name])
        if (file, entry.name) in links:
            continue
        if entry.name in declared_links and (file is None or contract.provider == "Sourcify"):
            continue
        # An empty file key applies to every file, so solc does honor it.
        trusted = _contains(code, entry.address) if code else contract.provider != "Sourcify" or not entry.file
        if not trusted:
            unconfirmed.add(entry.name)
            continue
        key = file or entry.file
        ambiguous = file is None and len(declared[entry.name]) > 1
        links[(key, entry.name)] = LinkedLibrary(key, entry.name, entry.address, ambiguous)
    return list(links.values()), sorted(unconfirmed), absent - {name for _, name in links}


def _configured(contract: VerifiedContract) -> list[LinkedLibrary]:
    """The well-formed entries of standard-json ``settings.libraries``, as written."""
    libraries = contract.settings.get("libraries")
    if not isinstance(libraries, dict):
        return []
    return [
        LinkedLibrary(file=str(file), name=str(name), address=address)
        for file, entries in libraries.items()
        if isinstance(entries, dict)
        for name, address in entries.items()
        if isinstance(address, str) and address
    ]


def _declaring_files(contract: VerifiedContract, names: set[str]) -> dict[str, list[str]]:
    """Library name to every bundle file that declares it."""
    out: dict[str, list[str]] = {name: [] for name in names}
    for path, source in contract.sources.items():
        if not any(name in source for name in names):
            continue
        for name, kind in declarations(source):
            if kind == "library" and name in out:
                out[name].append(path)
    return out


def _declaration_for(contract: VerifiedContract, entry: LinkedLibrary, declaring: list[str]) -> str | None:
    """The file declaring the library that ``entry.file`` refers to, or None if ambiguous.

    With several same-named libraries, only the referring file's direct imports can
    tell them apart. An import that cannot be placed but might reach one of them
    (a remapped path) keeps the answer ambiguous.
    """
    if len(declaring) == 1:
        return declaring[0]
    found: set[str] = set()
    for imported in import_paths_for(contract.sources.get(entry.file, ""), entry.name):
        path = (
            posixpath.normpath(posixpath.join(posixpath.dirname(entry.file), imported))
            if imported.startswith(".")
            else imported
        )
        if path in declaring:
            found.add(path)
        elif path not in contract.sources and any(
            posixpath.basename(path) == posixpath.basename(file) for file in declaring
        ):
            return None
    return found.pop() if len(found) == 1 else None
