"""Compare the deployed code of an implementation's linked libraries.

A linked library is separate code at its own address, run by ``delegatecall``
against the proxy's storage. The copy in the implementation's verified bundle only
shows what the compiler was given, so every claim here comes from the library's own
verified record, and anything that record cannot support is reported as a gap.
"""

from dataclasses import dataclass, field, replace

from utils.linked_libraries import (
    NOT_LINKED,
    LibraryLinks,
    compare_deployed_libraries,
    linked_libraries,
    unconfirmed_libraries,
)
from utils.source_context import fetch_verified_contract
from utils.source_diff import (
    SettingsDiff,
    SourceFilesDiff,
    diff_compiler_settings,
    diff_source_files,
    format_source_files,
)
from utils.source_pair import align_source_providers
from utils.storage_scope import storage_scope
from utils.verified_contract import VerifiedContract, is_creation_only_match

UNCHECKED_ADDRESSES_NOTE = (
    "linked library addresses come from verified metadata and may be stale; the runtime bytecode was unavailable to "
    "confirm them"
)
_RUNS_ON_PROXY = "linked library {} runs against the proxy's storage, but"


@dataclass(frozen=True)
class LibraryChange:
    """A linked library whose address differs between the implementations.

    ``files`` and ``settings`` are None unless both addresses were found in the
    implementations' bytecode, both deployments have source verified against their own
    runtime bytecode, and they are known to be the same library.
    """

    name: str
    old_address: str
    new_address: str
    files: SourceFilesDiff | None = None
    settings: SettingsDiff | None = None
    mixed_providers: bool = False  # the two sources could not be read from one provider
    storage_gaps: list[str] = field(default_factory=list)  # code the storage check can't see
    ambiguous: bool = False  # the addresses may belong to different libraries sharing a name


def diff_linked_libraries(
    links: LibraryLinks, old: VerifiedContract, new: VerifiedContract, chain_id: int
) -> list[LibraryChange]:
    """Diff the verified source of every linked library whose address changed.

    Args:
        links: Linked-library comparison of the two implementations.
        old: Verified record of the current implementation.
        new: Verified record of the proposed implementation.
        chain_id: Chain on which the libraries are deployed.
    """
    changes: list[LibraryChange] = []
    for link in links.relinked:
        old_addr, new_addr = link.old_address, link.new_address
        if not links.checked_on_chain:
            # The addresses may be stale, so what is deployed there proves nothing.
            gaps = [_unchecked_gap(link.name)]
            changes.append(LibraryChange(link.name, old_addr, new_addr, storage_gaps=gaps, ambiguous=link.ambiguous))
            continue
        old_lib = None if old_addr == NOT_LINKED else fetch_verified_contract(chain_id, old_addr)
        new_lib = None if new_addr == NOT_LINKED else fetch_verified_contract(chain_id, new_addr)
        if old_lib and new_lib:
            old_lib, new_lib = align_source_providers(chain_id, (old_addr, old_lib), (new_addr, new_lib))
        sides = (("old", old_addr, old_lib, old), ("new", new_addr, new_lib, new))
        gaps = [
            f"{_RUNS_ON_PROXY.format(link.name)} its {side} deployment {address} {problem}"
            for side, address, library, implementation in sides
            if address != NOT_LINKED and (problem := _source_problem(library, implementation))
        ]
        change = LibraryChange(link.name, old_addr, new_addr, ambiguous=link.ambiguous)
        if old_lib and new_lib and _is_runtime_verified(old_lib) and _is_runtime_verified(new_lib):
            nested = compare_deployed_libraries(chain_id, (old_addr, old_lib), (new_addr, new_lib))
            unsettled = [*nested.relinked, *(nested.unchanged if nested.unchecked else [])]
            names = sorted({*(item.name for item in unsettled), *nested.unconfirmed})
            if names:
                gaps.append(
                    f"{_RUNS_ON_PROXY.format(link.name)} its own linked libraries changed or are unconfirmed "
                    f"({', '.join(names)})"
                )
            gaps.extend(_newly_reached_gaps(nested, old_lib, new_lib, chain_id, caller=f"linked library {link.name}"))
            if not link.ambiguous:
                change = replace(
                    change,
                    files=diff_source_files(old_lib.sources, new_lib.sources),
                    settings=diff_compiler_settings(old_lib, new_lib, nested),
                    mixed_providers=old_lib.provider != new_lib.provider,
                )
        elif new_lib and (names := _own_libraries(new_lib)):
            gaps.append(
                f"{_RUNS_ON_PROXY.format(link.name)} its own linked libraries were not checked ({', '.join(names)})"
            )
        changes.append(replace(change, storage_gaps=gaps))
    return changes


def library_storage_gaps(
    links: LibraryLinks, libraries: list[LibraryChange], old: VerifiedContract, new: VerifiedContract, chain_id: int
) -> list[str]:
    """Linked-library code that can touch the proxy's storage but was not checked.

    Args:
        links: Linked-library comparison of the two implementations.
        libraries: The libraries whose address changed.
        old: Verified record of the current implementation.
        new: Verified record of the proposed implementation.
        chain_id: Chain on which the libraries are deployed.
    """
    gaps = [gap for lib in libraries for gap in lib.storage_gaps]
    gaps.extend(f"{_RUNS_ON_PROXY.format(name)} its deployed address is unconfirmed" for name in links.unconfirmed)
    if links.unchecked:
        # Records that agree can both be stale, so even an unchanged address proves nothing.
        gaps.extend(_unchecked_gap(lib.name) for lib in links.unchanged)
    gaps.extend(_newly_reached_gaps(links, old, new, chain_id, caller="the new implementation"))
    return gaps


def _unchecked_gap(name: str) -> str:
    """The storage gap left by a library whose address rests on metadata alone."""
    return f"{_RUNS_ON_PROXY.format(name)} its address could not be confirmed against the runtime bytecode"


def unvalidated_libraries(links: LibraryLinks, libraries: list[LibraryChange]) -> list[str]:
    """What the linked-library comparison could not establish, for the reviewer."""
    notes: list[str] = []
    for lib in libraries:
        if lib.ambiguous:
            notes.append(
                f"linked library {lib.name}: several bundled libraries share this name, so {lib.old_address} and "
                f"{lib.new_address} may be different libraries and their source was not compared"
            )
        elif links.checked_on_chain and lib.files is None and NOT_LINKED not in (lib.old_address, lib.new_address):
            notes.append(
                f"linked library {lib.name}: source of {lib.old_address} or {lib.new_address} is not verified against "
                "its runtime bytecode, so how its behavior changed is unknown; a copy in the implementation's bundle "
                "is not proof of what is deployed"
            )
        if lib.mixed_providers:
            notes.append(
                f"linked library {lib.name}: its two sources come from different providers, so some differences may "
                "be formatting"
            )
    notes.extend(
        f"linked library {name}: the verified records do not establish its deployed address on both sides, so it was "
        "not compared"
        for name in links.unconfirmed
    )
    if links.unchecked:
        notes.append(UNCHECKED_ADDRESSES_NOTE)
    return notes


def format_library_change(lib: LibraryChange) -> list[str]:
    """Render one relinked library, with its own source diff when it was compared."""
    head = f"Linked library {lib.name}: {lib.old_address} → {lib.new_address}"
    if lib.files is None:
        return [f"{head} — source NOT COMPARED (unlinked on one side, unverified, ambiguous or unconfirmed)."]
    lines = format_source_files(lib.files, f"{head} — source changes")
    if lib.settings and lib.settings.changes:
        lines.append("  Compiler settings changed:")
        lines.extend(f"    ~ {change}" for change in lib.settings.changes)
    if lib.settings and not lib.settings.complete:
        lines.append("  Compiler settings other than the compiler version: NOT AVAILABLE.")
    return lines


def _newly_reached_gaps(
    links: LibraryLinks, old: VerifiedContract, new: VerifiedContract, chain_id: int, *, caller: str
) -> list[str]:
    """Unchanged libraries in which the new contract reaches functions the old one did not.

    Code at an unchanged address is not new, but a function called for the first
    time has not run against this proxy's storage before.
    """
    if links.unchecked or not links.unchanged or old.sources == new.sources:
        return []
    before, after = _reached_functions(old), _reached_functions(new)
    gaps: list[str] = []
    for lib in links.unchanged:
        added = sorted(after.get(lib.name, set()) - before.get(lib.name, set()))
        if not added:
            continue
        deployed = fetch_verified_contract(chain_id, lib.address)
        problem = _source_problem(deployed, new)
        if not problem and deployed and (names := _own_libraries(deployed)):
            problem = f"links to further libraries that were not checked ({', '.join(names)})"
        if problem:
            gaps.append(
                f"linked library {lib.name} is unchanged, but {caller} newly reaches "
                f"{', '.join(added)} in it and its deployment {lib.address} {problem}"
            )
    return gaps


def _reached_functions(contract: VerifiedContract) -> dict[str, set[str]]:
    """Library name to the signatures of its functions the implementation can reach."""
    out: dict[str, set[str]] = {}
    for scoped in storage_scope(contract) or []:
        if scoped.owner_kind == "library":
            out.setdefault(scoped.owner, set()).add(scoped.fn.signature)
    return out


def _own_libraries(library: VerifiedContract) -> list[str]:
    """Names of the libraries a library is itself linked to, confirmed or not."""
    return sorted({*(item.name for item in linked_libraries(library)), *unconfirmed_libraries(library)})


def _is_runtime_verified(contract: VerifiedContract) -> bool:
    """Return whether the source was matched against the runtime bytecode."""
    return not is_creation_only_match(contract.match_quality)


def _source_problem(library: VerifiedContract | None, implementation: VerifiedContract) -> str:
    """Why the storage check could not see a linked library's deployed code, or "".

    The storage check reads the library copy in the implementation's own bundle, so
    it covers the deployed library only when that library's verified files match it.
    """
    if library is None:
        return "has no verified source"
    if not _is_runtime_verified(library):
        return "has unverified runtime bytecode"
    bundled = {tuple(source.splitlines()) for source in implementation.sources.values()}
    if any(tuple(source.splitlines()) not in bundled for source in library.sources.values()):
        return "was built from different source than the implementation's bundled copy"
    return ""
