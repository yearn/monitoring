"""Read InfiniFi events for the scheduled scans from Envio instead of ``eth_getLogs``.

yearn-envio indexes the InfiniFi risk events from ``indexed_event_start_block()``.
The scheduled scans fetch the rows for one emitter, then decode each event from
its canonical receipt, so the alert builders get the same decoded log as an RPC
log scan would return. Envio skips some rows (zero losses, above-par prices,
timelock role changes); the alert builders already ignore those.
"""

import os
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from eth_utils import to_checksum_address
from web3.logs import DISCARD

from protocols.infinifi.common import indexed_event_start_block
from protocols.infinifi.risk_stream import INFINIFI_RISK_STREAM
from utils.alert import Alert, AlertSeverity, send_alert
from utils.cache import cache_filename, get_last_value_for_key_from_file, write_last_value_with_timestamp_to_file
from utils.http_client import envio_live_retry_options, envio_retry_options
from utils.logger import get_logger
from utils.subscriber.envio import EnvioQueryError, fetch_chain_heads, fetch_range, http_poster
from utils.telegram import send_error_message
from utils.web3_wrapper import Web3Client

PROTOCOL = "infinifi"
logger = get_logger(f"{PROTOCOL}.indexed")

_PAGE_SIZE = 500
_MAX_PAGES = 60
# Rows keyed by emitter, so one query covers an emitter whatever registry scopes it.
_EMITTER_STREAM = replace(INFINIFI_RISK_STREAM, address_field="contractAddress")


def indexed_range(first: int, last: int, emitter: str) -> tuple[int, int] | None:
    """Clamp a scan to the indexed blocks and report any part the index does not hold.

    Scheduled cursors start at a finalized block on their first run, so a range
    before the index only appears when a cursor predates the Envio deployment.

    Args:
        first: First block, inclusive.
        last: Last block, inclusive.
        emitter: Contract being scanned, for the error message.

    Returns:
        The indexed part of ``[first, last]``, or None when nothing is left.
    """
    start = indexed_event_start_block()
    if first < start:
        skipped_end = min(last, start - 1)
        logger.warning("Blocks %s-%s for %s predate the InfiniFi index", first, skipped_end, emitter)
        send_error_message(
            f"Infinifi events for {emitter} in blocks {first}-{skipped_end} predate the Envio index "
            f"(first indexed block {start}) and were not scanned.",
            PROTOCOL,
        )
        first = start
    return (first, last) if first <= last else None


def fetch_indexed_rows(
    addresses: set[str],
    first: int,
    last: int,
    stream: Any = _EMITTER_STREAM,
    since: int | None = None,
    fail_fast: bool = False,
) -> list[dict]:
    """Return Envio rows for ``addresses`` in ``[first, last]``, in execution order.

    Args:
        addresses: Values of ``stream.address_field`` to match.
        first: First block, inclusive.
        last: Last block, inclusive.
        stream: The InfiniFi stream variant to query.
        since: Only rows with ``blockTimestamp`` at or after this Unix time.
        fail_fast: True on the live delivery loop, which retries an event itself and
            must keep reporting progress: a throttled read ends within seconds.
            False, for scheduled scripts, waits out Envio rate limiting.

    Raises:
        EnvioQueryError: Envio has not processed ``last`` yet, or a page failed.
            The caller must not move its cursor.
    """
    retry_options = envio_live_retry_options() if fail_fast else envio_retry_options()
    post = http_poster(os.environ["ENVIO_GRAPHQL_URL"], **retry_options)
    head = fetch_chain_heads(post).get(1)
    if head is None or head.latest_processed_block < last:
        raise EnvioQueryError(f"InfiniFi events have not been indexed through block {last}")
    rows, _ = fetch_range(post, stream, 1, addresses, first - 1, last, _PAGE_SIZE, _MAX_PAGES, since)
    return rows


def indexed_log(client: Web3Client, receipt: Any, row: dict[str, Any], abi: list[dict]) -> dict:
    """Decode the exact emitter and log index Envio reported from a canonical receipt.

    Raises:
        ValueError: The receipt is from another block or lacks the indexed log.
    """
    if bytes(receipt["blockHash"]).hex() != str(row["blockHash"]).lower().removeprefix("0x"):
        raise ValueError("RPC and Envio disagree on the transaction block hash")
    address = to_checksum_address(row["contractAddress"])
    contract = client.get_contract(address, abi)
    for log in getattr(contract.events, row["eventName"])().process_receipt(receipt, errors=DISCARD):
        if int(log["logIndex"]) == int(row["logIndex"]) and log["address"].lower() == address.lower():
            return dict(log)
    raise ValueError(f"RPC receipt does not contain indexed {row['eventName']}")


def indexed_logs(client: Web3Client, emitter: str, abi: list[dict], first: int, last: int) -> list[dict]:
    """Return the decoded events in ``abi`` that ``emitter`` logged in ``[first, last]``.

    Args:
        client: Ethereum RPC client, used only for receipts of indexed events.
        emitter: Contract that emitted the events.
        abi: ABI containing the events to return.
        first: First block, inclusive.
        last: Last block, inclusive.

    Returns:
        Decoded logs sorted by block and log index.
    """
    names = {item["name"] for item in abi if item.get("type") == "event"}
    window = indexed_range(first, last, emitter)
    if window is None:
        return []
    receipts: dict[str, Any] = {}
    logs = []
    for row in fetch_indexed_rows({emitter}, *window):
        if row["eventName"] not in names or row["contractAddress"].lower() != emitter.lower():
            continue
        tx = row["transactionHash"]
        if tx not in receipts:
            receipts[tx] = client.eth.get_transaction_receipt(tx)
        logs.append(indexed_log(client, receipts[tx], row, abi))
    logs.sort(key=lambda entry: (entry["blockNumber"], entry["logIndex"]))
    return logs


def check_unindexed(cache_key: str, missing: Sequence[str], message: str) -> None:
    """Alert once per change when an active emitter is missing from the indexer config.

    Args:
        cache_key: Stores the missing set already reported.
        missing: Active emitters the indexer does not watch. Empty clears the alert.
        message: Alert text, used only when ``missing`` is not empty.

    Raises:
        RuntimeError: Telegram skipped the alert. The set stays unreported.
    """
    current = ",".join(sorted(address.lower() for address in missing))
    reported = str(get_last_value_for_key_from_file(cache_filename, cache_key) or "")
    if current and current != reported:
        if not send_alert(Alert(AlertSeverity.MEDIUM, message, PROTOCOL, dispatch=False)):
            raise RuntimeError("Telegram skipped the InfiniFi indexer coverage alert")
    if current != reported:
        write_last_value_with_timestamp_to_file(cache_filename, cache_key, current)
