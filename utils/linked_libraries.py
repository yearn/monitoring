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
"""

import posixpath
from dataclasses import dataclass

from utils.solidity_text import declarations, import_paths_for
from utils.verified_contract import VerifiedContract

NOT_LINKED = "(not linked)"


@dataclass(frozen=True)
class LinkedLibrary:
    """An externally deployed library the contract was linked against."""

    file: str
    name: str
    address: str


def linked_libraries(contract: VerifiedContract) -> list[LinkedLibrary]:
    """Libraries linked into the bytecode, one entry per library declaration."""
    return _resolve(contract)[0]


def unconfirmed_libraries(contract: VerifiedContract) -> list[str]:
    """Names configured in the compiler input without evidence of the deployed address.

    solc ignores a key that names a file which does not declare the library, so in
    a Sourcify record such an entry proves nothing unless the observed link backs it.
    """
    return _resolve(contract)[1]


def relinked_libraries(old: VerifiedContract, new: VerifiedContract) -> list[tuple[str, str, str]]:
    """(name, old address, new address) for each linked library whose address differs.

    A library linked on one side only gets :data:`NOT_LINKED` for the other. Names
    unconfirmed on either side are left out: there is no address pair to compare.
    """
    old_entries, old_unconfirmed = _resolve(old)
    new_entries, new_unconfirmed = _resolve(new)
    skipped = {*old_unconfirmed, *new_unconfirmed}
    old_libs = {(lib.file, lib.name): lib.address for lib in old_entries if lib.name not in skipped}
    new_libs = {(lib.file, lib.name): lib.address for lib in new_entries if lib.name not in skipped}

    pairs = [(key[1], old_libs[key], new_libs[key]) for key in old_libs.keys() & new_libs.keys()]
    only_old = _addresses_by_name(old_libs, exclude=new_libs)
    only_new = _addresses_by_name(new_libs, exclude=old_libs)
    for name in only_old.keys() | only_new.keys():
        # The library's file moved, or one side's declaration is ambiguous.
        before, after = only_old.get(name, set()), only_new.get(name, set())
        before, after = before - after, after - before
        if len(before) == len(after) == 1:
            pairs.append((name, before.pop(), after.pop()))
            continue
        pairs.extend((name, address, NOT_LINKED) for address in before)
        pairs.extend((name, NOT_LINKED, address) for address in after)
    return sorted(pair for pair in pairs if pair[1].lower() != pair[2].lower())


def _addresses_by_name(libs: dict[tuple[str, str], str], exclude: dict[tuple[str, str], str]) -> dict[str, set[str]]:
    """Library name to its lowercase addresses, for keys absent from ``exclude``."""
    out: dict[str, set[str]] = {}
    for key, address in libs.items():
        if key not in exclude:
            out.setdefault(key[1], set()).add(address.lower())
    return out


def _resolve(contract: VerifiedContract) -> tuple[list[LinkedLibrary], list[str]]:
    """Split configured libraries into resolved links and unconfirmed names."""
    entries = _configured(contract)
    declared = _declaring_files(contract, {entry.name for entry in entries})
    links: dict[tuple[str, str], LinkedLibrary] = {}
    referring: list[LinkedLibrary] = []
    for entry in entries:
        if entry.file in declared[entry.name] or (entry.file and entry.file not in contract.sources):
            links[(entry.file, entry.name)] = entry
        else:
            referring.append(entry)

    declared_links = {name for _, name in links}
    unconfirmed: set[str] = set()
    for entry in referring:
        file = _declaration_for(contract, entry, declared[entry.name])
        if (file, entry.name) in links:
            continue
        if entry.name in declared_links and (file is None or contract.provider == "Sourcify"):
            continue
        # An empty file key applies to every file, so solc does honor it.
        if contract.provider == "Sourcify" and entry.file:
            unconfirmed.add(entry.name)
            continue
        key = file or entry.file
        links[(key, entry.name)] = LinkedLibrary(key, entry.name, entry.address)
    return list(links.values()), sorted(unconfirmed)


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
