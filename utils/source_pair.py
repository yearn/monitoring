"""Read two verified contracts from one source provider before comparing them.

Providers lay out file paths, compiler versions and linked libraries differently,
so a pair read from two providers reports formatting as changes. The AI prompt and
the published gist both align their records here, so they compare the same evidence.
"""

from dataclasses import replace

from utils.logger import get_logger
from utils.source_context import fetch_contract_from_provider
from utils.verified_contract import VerifiedContract, is_creation_only_match

logger = get_logger("utils.source_pair")

MIXED_PROVIDERS_NOTE = (
    "The implementations come from different source providers. File paths, flattening and "
    "compiler version strings can differ even where the deployed code does not."
)


def align_source_providers(
    chain_id: int,
    old: tuple[str, VerifiedContract],
    new: tuple[str, VerifiedContract],
    *,
    timeout: float | None = None,
    deadline: float | None = None,
) -> tuple[VerifiedContract, VerifiedContract]:
    """Refetch one side when the two records came from different providers.

    Sourcify is tried first because it reports the library addresses observed in the
    bytecode. A creation-only match is never accepted as the refetched side, and a
    provider already holding one is tried last, since it leaves runtime behavior
    unconfirmed.

    Args:
        chain_id: Chain on which both contracts are deployed.
        old: Current contract address and its verified record.
        new: Proposed contract address and its verified record.
        timeout: Longest a single request may take, in seconds.
        deadline: Monotonic deadline for starting and bounding the requests.

    Returns:
        The old and new records, from one provider when a refetch succeeded.
    """
    (old_address, old_record), (new_address, new_record) = old, new
    if old_record.provider == new_record.provider:
        return old_record, new_record

    # Each candidate keeps one record and refetches the other from its provider.
    candidates = [(old_record, new_address, new_record), (new_record, old_address, old_record)]
    candidates.sort(key=lambda item: (is_creation_only_match(item[0].match_quality), item[0].provider != "Sourcify"))
    for kept, address, original in candidates:
        aligned = fetch_contract_from_provider(chain_id, address, kept.provider, timeout=timeout, deadline=deadline)
        if not aligned or not aligned.sources or is_creation_only_match(aligned.match_quality):
            continue
        if original.constructor_arguments is not None:
            aligned = replace(aligned, constructor_arguments=original.constructor_arguments)
        return (kept, aligned) if kept is old_record else (aligned, kept)
    logger.info("Source comparison for chain=%s old=%s new=%s mixes providers", chain_id, old_address, new_address)
    return old_record, new_record
