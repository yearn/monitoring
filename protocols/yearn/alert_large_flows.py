#!/usr/bin/env python3
"""Alert on large deposits and withdrawals for monitored Yearn vaults."""

import argparse
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal, getcontext
from typing import TypedDict

from dotenv import load_dotenv
from eth_utils import to_checksum_address

from utils.abi import load_abi
from utils.alert import Alert, AlertSeverity, send_alert
from utils.chains import EXPLORER_URLS, Chain
from utils.defillama import fetch_prices
from utils.envio_cursor import (
    EventCursor,
    cursor_from_event,
    load_cursor,
    load_or_init_start_ts,
    load_seen_ids,
    save_cursor,
    save_seen_ids,
)
from utils.http_client import envio_retry_options
from utils.subscriber.envio import EnvioQueryError, GraphQLPost, address_variants, entity_rows, http_poster
from utils.subscriber.reconcile import DEFAULT_REORG_OVERLAP_BLOCKS, REORG_OVERLAP_BLOCKS
from utils.telegram import send_envio_error_message, send_error_message
from utils.web3_wrapper import ChainManager

load_dotenv()

getcontext().prec = 40

ENVIO_GRAPHQL_URL = os.getenv("ENVIO_GRAPHQL_URL")
# Per-attempt timeout; the Envio retry budget covers 5xx, timeouts and rate limits.
ENVIO_REQUEST_TIMEOUT_SECONDS = 10
DEFAULT_LOG_LEVEL = os.getenv("ALERT_LARGE_FLOWS_LOG_LEVEL", "INFO")
IGNORED_FROM_ADDRESS = "0x283132390ea87d6ecc20255b59ba94329ee17961"
PROTOCOL = "yearn"
STATE_NAMESPACE = "yearn.large_flows"
FLOW_ENTITY = {"deposit": "Deposit", "withdraw": "Withdraw"}
EVENT_FIELDS = "id assets vaultAddress chainId blockNumber blockTimestamp logIndex transactionHash transactionFrom"
# Lookback of a stream's first run. Later runs resume from the stream's cursor.
DEFAULT_LOOKBACK_SECONDS = 7200
DEFAULT_PAGE_SIZE = 1000
# Requests per run that may bring unprocessed events. A longer backlog continues from the
# saved cursors on the next run. Requests that only re-read processed events are not counted.
MAX_PAGES = 20
# Every run re-reads the blocks just below a stream's cursor (the subscriber's reorg
# overlap, 15 to 20 minutes per chain): a reorg, or a row Envio commits late, can add
# a flow at or before a position the cursor already passed. The query's timestamp
# floor moves back this far with it, well past the time those blocks span.
OVERLAP_FLOOR_SECONDS = 3600

# One ordered event stream: (chain ID, flow type).
StreamKey = tuple[int, str]

FALLBACK_LARGE_FLOW_RATIO = Decimal("0.1")
# L2s (Base, Arbitrum, Katana) use a lower threshold than the mainnet default for both deposits and withdrawals.
L2_CHAIN_IDS = frozenset({8453, 42161, 747474})
L2_THRESHOLD_USD = Decimal("200000")

ERC20_ABI = load_abi("common-abi/ERC20.json")
_total_supply_cache: dict[tuple[int, str], Decimal] = {}


class VaultConfig(TypedDict):
    """Token and chain information for a monitored vault."""

    symbol: str
    decimals: int
    chain_id: int
    token_address: str


VAULTS: dict[str, VaultConfig] = {
    "0xbe53a109b494e5c9f97b9cd39fe969be68bf6204": {
        "symbol": "USDC",
        "decimals": 6,
        "chain_id": 1,
        "token_address": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    },
    "0x028ec7330ff87667b6dfb0d94b954c820195336c": {
        "symbol": "DAI",
        "decimals": 18,
        "chain_id": 1,
        "token_address": "0x6b175474e89094c44da98b954eedeac495271d0f",
    },
    "0x310b7ea7475a0b449cfd73be81522f1b88efafaa": {
        "symbol": "USDT",
        "decimals": 6,
        "chain_id": 1,
        "token_address": "0xdac17f958d2ee523a2206206994597c13d831ec7",
    },
    "0x182863131f9a4630ff9e27830d945b1413e347e8": {
        "symbol": "USDS",
        "decimals": 18,
        "chain_id": 1,
        "token_address": "0xdc035d45d973e3ec169d2276ddab16f1e407384f",
    },
    "0xbf319ddc2edc1eb6fdf9910e39b37be221c8805f": {
        "symbol": "CRVUSD",
        "decimals": 18,
        "chain_id": 1,
        "token_address": "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e",
    },
    "0xc56413869c6cdf96496f2b1ef801fedbdfa7ddb0": {
        "symbol": "WETH",
        "decimals": 18,
        "chain_id": 1,
        "token_address": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    },
    "0xb13cf163d916917d9cd6e836905ca5f12a1def4b": {
        "symbol": "USDC",
        "decimals": 6,
        "chain_id": 8453,
        "token_address": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    },
    "0xc3bd0a2193c8f027b82dde3611d18589ef3f62a9": {
        "symbol": "USDC",
        "decimals": 6,
        "chain_id": 8453,
        "token_address": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
    },
    "0x4d81c7d534d703e0a0aecadf668c0e0253e1f1c3": {
        "symbol": "WETH",
        "decimals": 18,
        "chain_id": 8453,
        "token_address": "0x4200000000000000000000000000000000000006",
    },
    "0x25f32ec89ce7732a4e9f8f3340a09259f823b7d3": {
        "symbol": "cbBTC",
        "decimals": 8,
        "chain_id": 8453,
        "token_address": "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",
    },
    "0x989381f7efb45f97e46be9f390a69c5d94bf9e17": {
        "symbol": "cbETH",
        "decimals": 18,
        "chain_id": 8453,
        "token_address": "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22",
    },
    # Arbitrum (chain_id: 42161)
    "0x252b965400862d94bda35fecf7ee0f204a53cc36": {
        "symbol": "USND",
        "decimals": 18,
        "chain_id": 42161,
        "token_address": "0x4ecf61a6c2fab8a047ceb3b3b263b401763e9d49",
    },
    "0xb739ae19620f7ecb4fb84727f205453aa5bc1ad2": {
        "symbol": "USDC",
        "decimals": 6,
        "chain_id": 42161,
        "token_address": "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8",
    },
    "0x9fa306b1f4a6a83fec98d8ebbabedff78c407f6b": {
        "symbol": "USDC",
        "decimals": 6,
        "chain_id": 42161,
        "token_address": "0xff970a61a04b1ca14834a43f5de4533ebddb5cc8",
    },
    "0x6faf8b7ffee3306efcfc2ba9fec912b4d49834c1": {
        "symbol": "USDC",
        "decimals": 6,
        "chain_id": 42161,
        "token_address": "0xaf88d065e77c8cc2239327c5edb3a432268e5831",
    },
    "0xc0ba9bfed28ab46da48d2b69316a3838698ef3f5": {
        "symbol": "USDT",
        "decimals": 6,
        "chain_id": 42161,
        "token_address": "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9",
    },
    "0x7deb119b92b76f78c212bc54fbbb34cea75f4d4a": {
        "symbol": "ARB",
        "decimals": 18,
        "chain_id": 42161,
        "token_address": "0x912ce59144191c1204e64559fe8253a0e49e6548",
    },
    # Katana (chain_id: 747474)
    "0x80c34bd3a3569e126e7055831036aa7b212cb159": {
        "symbol": "vbUSDC",
        "decimals": 6,
        "chain_id": 747474,
        "token_address": "0x203a662b0bd271a6ed5a60edfbd04bfce608fd36",
    },
    "0xe007ca01894c863d7898045ed5a3b4abf0b18f37": {
        "symbol": "vbETH",
        "decimals": 18,
        "chain_id": 747474,
        "token_address": "0xee7d8bcfb72bc1880d0cf19822eb0a2e6577ab62",
    },
    "0x9a6bd7b6fd5c4f87eb66356441502fc7dcdd185b": {
        "symbol": "vbUSDT",
        "decimals": 6,
        "chain_id": 747474,
        "token_address": "0x2dca96907fde857dd3d816880a0df407eeb2d2f2",
    },
    "0xaa0362ecc584b985056e47812931270b99c91f9d": {
        "symbol": "vbWBTC",
        "decimals": 8,
        "chain_id": 747474,
        "token_address": "0x0913da6da4b42f538b445599b46bb4622342cf52",
    },
}

DEFILLAMA_CHAIN = {
    1: "ethereum",
    8453: "base",
    42161: "arbitrum",
    747474: "katana",
}

STABLES = {"USDC", "USDT", "DAI", "USDS", "CRVUSD", "vbUSDC", "vbUSDT"}

_price_cache: dict[tuple[int, str], tuple[float, Decimal]] = {}
_logger = logging.getLogger("alert_large_flows")


class FlowValuationError(Exception):
    """A flow has no token price and no readable vault totalSupply, so it cannot be judged."""


class FlowAlertSkippedError(Exception):
    """Telegram skipped a flow's alert (debug mode or missing credentials), so nobody received it."""


@dataclass
class RunResult:
    """What one run read and alerted on."""

    processed: int = 0
    alerted: int = 0
    # Flows first seen at or before a saved cursor: indexed late, or added by a reorg.
    recovered: int = 0
    unvalued: list[str] = field(default_factory=list)
    undelivered: list[str] = field(default_factory=list)
    # Streams that still had events to read after MAX_PAGES.
    backlog: int = 0


@dataclass
class RunState:
    """What a run persists per stream, filled as events are processed so a failed run keeps it."""

    cursors: dict[StreamKey, EventCursor] = field(default_factory=dict)
    seen: dict[StreamKey, dict[str, int]] = field(default_factory=dict)


def state_key(chain_id: int, flow_type: str) -> str:
    """Return the persistent-state key for one chain and flow type."""
    return f"{chain_id}:{flow_type}"


def stream_alias(key: StreamKey) -> str:
    """Return the GraphQL alias that carries one stream's page."""
    chain_id, flow_type = key
    return f"{flow_type}_{chain_id}"


def vault_addresses(chain_id: int) -> list[str]:
    """Return the monitored vault addresses on a chain, in both forms Envio may store."""
    return address_variants({address for address, vault in VAULTS.items() if vault["chain_id"] == chain_id})


def initial_cursor(chain_id: int, flow_type: str, floor_ts: int, use_state: bool) -> EventCursor:
    """Return where a stream resumes: its saved cursor, else its first-run lookback floor.

    Args:
        chain_id: EVM chain ID of the stream.
        flow_type: ``deposit`` or ``withdraw``.
        floor_ts: Unix time a stream without saved state starts from.
        use_state: False ignores saved state and always starts at ``floor_ts``.

    Returns:
        A cursor whose ``block_timestamp`` is the query's timestamp floor.
    """
    if not use_state:
        return EventCursor(0, -1, floor_ts)
    key = state_key(chain_id, flow_type)
    cursor = load_cursor(STATE_NAMESPACE, key)
    if cursor is not None:
        return cursor
    return EventCursor(0, -1, load_or_init_start_ts(STATE_NAMESPACE, key, floor_ts))


def rescan_start(chain_id: int, cursor: EventCursor) -> EventCursor:
    """Return where a run starts reading: the stream's cursor moved back by the chain's overlap.

    A stream on its first run has no block cursor and starts at its lookback floor.
    """
    if cursor.block_number <= 0:
        return cursor
    overlap = REORG_OVERLAP_BLOCKS.get(chain_id, DEFAULT_REORG_OVERLAP_BLOCKS)
    floor = None if cursor.block_timestamp is None else max(0, cursor.block_timestamp - OVERLAP_FLOOR_SECONDS)
    return EventCursor(max(0, cursor.block_number - overlap), -1, floor)


def seen_key(event: dict) -> str:
    """Return what identifies a processed flow: its event id, transaction and amount.

    The id alone is a position (chain, block, log index). After a reorg another
    transaction can take the same position, and that flow has not been judged.
    """
    return f"{event['id']}|{str(event['transactionHash']).lower()}|{event['assets']}"


def seen_in_window(chain_id: int, seen: dict[str, int], cursor: EventCursor) -> dict[str, int]:
    """Keep the seen flows a run starting from ``cursor`` can still re-read: those in its overlap."""
    lowest = rescan_start(chain_id, cursor).block_number
    return {key: block for key, block in seen.items() if block >= lowest}


def format_units(value: str, decimals: int) -> Decimal:
    return Decimal(value) / (Decimal(10) ** Decimal(decimals))


def prefetch_prices(events: list[dict]) -> None:
    """Pre-fetch all non-stable token prices in a single DeFiLlama batch call.

    Populates _price_cache for all unique non-stable tokens referenced in events,
    so subsequent per-event lookups are served from cache without extra API calls.

    Args:
        events: List of deposit/withdraw event dicts.
    """
    token_keys: list[str] = []
    key_to_cache_key: dict[str, tuple[int, str]] = {}
    now = time.time()

    for event in events:
        vault = VAULTS.get(event["vaultAddress"].lower())
        if not vault or vault["symbol"] in STABLES:
            continue
        chain_id = vault["chain_id"]
        token_address = vault["token_address"].lower()
        chain = DEFILLAMA_CHAIN.get(chain_id)
        if not chain:
            continue
        cache_key = (chain_id, token_address)
        cached = _price_cache.get(cache_key)
        if cached and now - cached[0] < 60:
            continue
        token_key = f"{chain}:{token_address}"
        if token_key not in key_to_cache_key:
            token_keys.append(token_key)
            key_to_cache_key[token_key] = cache_key

    if not token_keys:
        return

    try:
        prices = fetch_prices(token_keys)
        fetched_now = time.time()
        for token_key, price in prices.items():
            cache_key = key_to_cache_key.get(token_key)
            if cache_key:
                _price_cache[cache_key] = (fetched_now, price)
        _logger.info("prefetched %d/%d prices from DeFiLlama", len(prices), len(token_keys))
    except Exception as exc:
        _logger.warning("prefetch_prices failed: %s", exc)


def get_token_price_usd(chain_id: int, token_address: str, symbol: str) -> Decimal:
    """Get the current USD price for a token, using cache when fresh.

    Args:
        chain_id: EVM chain ID.
        token_address: Token contract address.
        symbol: Token symbol (stablecoins return 1 without an API call).

    Returns:
        Price in USD as Decimal.
    """
    if symbol in STABLES:
        return Decimal("1")

    cache_key = (chain_id, token_address.lower())
    cached = _price_cache.get(cache_key)
    if cached and time.time() - cached[0] < 60:
        return cached[1]

    chain = DEFILLAMA_CHAIN.get(chain_id)
    if not chain:
        raise RuntimeError(f"Unsupported chain for pricing: {chain_id}")
    token_key = f"{chain}:{token_address.lower()}"

    prices = fetch_prices([token_key])
    price = prices.get(token_key)
    if price is None:
        raise RuntimeError(f"Missing price for {token_key}")
    _price_cache[cache_key] = (time.time(), price)
    return price


def flows_query(cursors: dict[StreamKey, EventCursor], page_size: int) -> str:
    """Build one query that reads the next page of every stream in ``cursors``.

    All chains and both flow types share a single request, so a run costs one
    Envio call unless a stream has more than a page of new events. Each stream
    filters to the monitored vaults and to events after its own cursor. Block
    numbers are only comparable within a chain, so the cursor is per chain.
    Numbers are inlined: they are ints this monitor generates.
    """
    chain_ids = sorted({chain_id for chain_id, _ in cursors})
    variables = ", ".join(f"$addresses_{chain_id}: [String!]!" for chain_id in chain_ids)
    selections = []
    for key, cursor in cursors.items():
        chain_id, flow_type = key
        selections.append(f"""
      {stream_alias(key)}: {FLOW_ENTITY[flow_type]}(
        where: {{
          chainId: {{ _eq: {int(chain_id)} }}
          vaultAddress: {{ _in: $addresses_{int(chain_id)} }}
          blockTimestamp: {{ _gte: {int(cursor.block_timestamp or 0)} }}
          _or: [
            {{ blockNumber: {{ _gt: {int(cursor.block_number)} }} }}
            {{ blockNumber: {{ _eq: {int(cursor.block_number)} }}, logIndex: {{ _gt: {int(cursor.log_index)} }} }}
          ]
        }}
        order_by: [{{ blockNumber: asc }}, {{ logIndex: asc }}]
        limit: {int(page_size)}
      ) {{ {EVENT_FIELDS} }}""")
    return f"query LargeFlows({variables}) {{{''.join(selections)}\n    }}"


def load_flow_pages(
    post: GraphQLPost, cursors: dict[StreamKey, EventCursor], page_size: int
) -> dict[StreamKey, list[dict]]:
    """Read the next page of every stream in one Envio request.

    Args:
        post: GraphQL POST function for the Envio endpoint.
        cursors: Last processed position of each stream to read.
        page_size: Most events returned per stream.

    Returns:
        Each stream's events after its cursor, oldest first.

    Raises:
        EnvioQueryError: The request failed, or the response carries GraphQL
            errors or lacks a stream's list. No stream may advance on it.
    """
    variables = {f"addresses_{chain_id}": vault_addresses(chain_id) for chain_id in {chain for chain, _ in cursors}}
    payload = post(flows_query(cursors, page_size), variables)
    return {key: entity_rows(payload, stream_alias(key)) for key in cursors}


def get_vault_total_supply(chain_id: int, vault_address: str, decimals: int) -> Decimal | None:
    cache_key = (chain_id, vault_address.lower())
    cached = _total_supply_cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        chain = Chain.from_chain_id(chain_id)
        client = ChainManager.get_client(chain)
        # Envio may store the address lowercased; web3 only accepts the checksummed form.
        contract = client.get_contract(to_checksum_address(vault_address), ERC20_ABI)
        total_supply_raw = client.execute(contract.functions.totalSupply().call)
    except Exception as exc:
        _logger.warning("failed to fetch totalSupply for %s: %s", vault_address, exc)
        return None

    total_supply = format_units(str(total_supply_raw), decimals)
    _total_supply_cache[cache_key] = total_supply
    return total_supply


def send_large_flow_alert(
    event: dict,
    vault: VaultConfig,
    amount: Decimal,
    value: Decimal | None,
) -> None:
    """Send the alert for one large flow.

    Raises:
        FlowAlertSkippedError: Telegram skipped the message. The caller must not
            record the flow as handled.
    """
    chain = Chain.from_chain_id(vault["chain_id"])
    explorer_base = EXPLORER_URLS.get(vault["chain_id"])
    tx_hash = event["transactionHash"]
    tx_url = f"{explorer_base}/tx/{tx_hash}" if explorer_base else None
    vault_address = event["vaultAddress"]
    vault_url = f"{explorer_base}/address/{vault_address}" if explorer_base else None
    from_address = event.get("transactionFrom")
    from_url = f"{explorer_base}/address/{from_address}" if explorer_base and from_address else None

    flow_type = event["type"].capitalize()
    message_lines = [
        f"🚨 Large {flow_type} detected",
        f"🏦 Vault: [{vault_address}]({vault_url}) ({vault['symbol']}) on {chain.name}",
        f"💰 Amount: {amount:,.6f} {vault['symbol']}",
        f"💵 Value: ${value:,.2f}" if value is not None else None,
        f"🔗 Tx: [{tx_hash}]({tx_url})" if tx_url else f"🔗 Tx: {tx_hash}",
    ]
    message_lines = [line for line in message_lines if line]
    if from_address:
        message_lines.append(f"👤 From: [{from_address}]({from_url})" if from_url else f"👤 From: {from_address}")

    message = "\n".join(message_lines)
    if not send_alert(Alert(AlertSeverity.LOW, message, PROTOCOL)):
        raise FlowAlertSkippedError(f"{vault['symbol']} {event['type']} in tx {tx_hash} on chain {vault['chain_id']}")


def resolve_threshold_usd(event: dict, vault: VaultConfig, default_threshold_usd: Decimal) -> Decimal:
    """Return the USD alert threshold for a flow event.

    L2 deposits and withdrawals use a lower fixed threshold; mainnet uses the
    caller-provided default (typically CLI ``--threshold-usd``).

    Args:
        event: Deposit/withdraw event dict (must include ``type``).
        vault: Vault config from ``VAULTS``.
        default_threshold_usd: Default USD threshold.

    Returns:
        USD threshold to apply for this event.
    """
    if vault["chain_id"] in L2_CHAIN_IDS:
        return L2_THRESHOLD_USD
    return default_threshold_usd


def evaluate_event(event: dict, threshold_usd: Decimal) -> bool:
    """Alert on one flow if it is large.

    Args:
        event: Deposit/withdraw event dict (must include ``type``).
        threshold_usd: Default USD threshold (mainnet).

    Returns:
        Whether an alert was sent.

    Raises:
        FlowValuationError: Neither a token price nor the vault totalSupply could
            be read. The caller must not move the cursor past this event.
        FlowAlertSkippedError: The flow is large but Telegram skipped its alert.
            The caller must not move the cursor past this event.
    """
    tx_from = (event.get("transactionFrom") or "").lower()
    if tx_from == IGNORED_FROM_ADDRESS:
        _logger.debug("skip ignored tx.from %s", tx_from)
        return False
    vault = VAULTS.get(event["vaultAddress"].lower())
    if not vault:
        _logger.warning("skip unknown vault %s", event["vaultAddress"])
        return False
    event_threshold = resolve_threshold_usd(event, vault, threshold_usd)
    amount = format_units(event["assets"], vault["decimals"])
    if vault["symbol"] in STABLES:
        if amount < event_threshold:
            return False
        send_large_flow_alert(event, vault, amount, amount)
        return True

    price = None
    try:
        price = get_token_price_usd(vault["chain_id"], vault["token_address"], vault["symbol"])
    except Exception as exc:
        _logger.warning("price unavailable for %s on %s: %s", vault["symbol"], vault["chain_id"], exc)

    if price is not None:
        value = amount * price
        if value < event_threshold:
            return False
        send_large_flow_alert(event, vault, amount, value)
        return True

    total_supply = get_vault_total_supply(vault["chain_id"], event["vaultAddress"], vault["decimals"])
    if total_supply is None:
        raise FlowValuationError(
            f"{vault['symbol']} {event['type']} in tx {event['transactionHash']} on chain {vault['chain_id']}"
        )
    if total_supply == 0 or amount / total_supply < FALLBACK_LARGE_FLOW_RATIO:
        return False
    send_large_flow_alert(event, vault, amount, None)
    return True


def monitor_flows(
    post: GraphQLPost,
    chain_ids: list[int],
    threshold_usd: Decimal,
    floor_ts: int,
    page_size: int,
    use_state: bool,
    state: RunState,
) -> RunResult:
    """Read every stream's events in order and alert on the large ones.

    A stream is read from its overlap below the saved cursor (``rescan_start``).
    Flows already processed there are skipped (``seen_key``), so one that appears
    late is judged once and nothing is alerted twice. Requests that bring only
    such flows do not count against ``MAX_PAGES``, so re-reading the overlap never
    keeps a run from reaching new events. A stream's cursor and seen flows are
    staged in ``state`` only after an event was judged and any alert for it was
    delivered, so a failure leaves the event for the next run.

    Args:
        post: GraphQL POST function for the Envio endpoint.
        chain_ids: Chains to read. Chains without monitored vaults are skipped.
        threshold_usd: Default USD threshold (mainnet).
        floor_ts: Unix time a stream without saved state starts from.
        page_size: Most events read per stream and request.
        use_state: False ignores saved cursors and seen ids.
        state: Filled with the cursor and seen ids of each stream that progressed.

    Returns:
        Counts of processed and alerted events, and the flows that were deferred.

    Raises:
        EnvioQueryError: An Envio read failed. ``state`` holds the progress made before it.
    """
    saved = {
        (chain_id, flow_type): initial_cursor(chain_id, flow_type, floor_ts, use_state)
        for chain_id in chain_ids
        if vault_addresses(chain_id)
        for flow_type in FLOW_ENTITY
    }
    cursors = {key: rescan_start(key[0], cursor) for key, cursor in saved.items()}
    seen = {
        key: seen_in_window(key[0], load_seen_ids(STATE_NAMESPACE, state_key(*key)), cursor) if use_state else {}
        for key, cursor in saved.items()
    }
    result = RunResult()
    budget = MAX_PAGES
    while cursors and budget > 0:
        processed_before = result.processed
        pages = load_flow_pages(post, cursors, page_size)
        prefetch_prices([event for rows in pages.values() for event in rows])
        unfinished: dict[StreamKey, EventCursor] = {}
        for key, rows in pages.items():
            cursor = cursors[key]
            try:
                for event in rows:
                    event_cursor = cursor_from_event(event)
                    if event_cursor <= cursor:
                        continue
                    event_id = seen_key(event)
                    if event_id not in seen[key]:
                        event["type"] = key[1]
                        if evaluate_event(event, threshold_usd):
                            result.alerted += 1
                        seen[key][event_id] = event_cursor.block_number
                        state.seen[key] = seen[key]
                        result.processed += 1
                        if event_cursor <= saved[key]:
                            result.recovered += 1
                            _logger.warning(
                                "%s event %s in tx %s appeared at or before the cursor (indexed late or reorg)",
                                stream_alias(key),
                                event_id,
                                event["transactionHash"],
                            )
                    cursor = event_cursor
                    if event_cursor > saved[key]:
                        state.cursors[key] = event_cursor
            except FlowValuationError as exc:
                # The stream stops here and keeps its cursor, so the next run retries this flow.
                _logger.error("cannot value %s; stream %s stops until the next run", exc, stream_alias(key))
                result.unvalued.append(str(exc))
                continue
            except FlowAlertSkippedError as exc:
                _logger.error("alert for %s was not delivered; stream %s stops until the next run", exc, key)
                result.undelivered.append(str(exc))
                continue
            if len(rows) >= page_size:
                unfinished[key] = cursor
        cursors = unfinished
        # A request that only re-read processed flows is free. Such requests are
        # bounded by the stored seen flows, so the loop still ends.
        if result.processed > processed_before:
            budget -= 1
    if cursors:
        _logger.warning("backlog exceeds %d pages for %d stream(s); continuing next run", MAX_PAGES, len(cursors))
        result.backlog = len(cursors)
    return result


def save_state(state: RunState) -> None:
    """Persist each stream's seen flows and cursor so that a stop between writes repeats no alert.

    The seen flows are written whole before the cursor. Until the cursor is
    stored the next run starts from the old one, and it needs every flow in the
    old overlap to skip them. Only once the new cursor is stored are the flows
    below its overlap dropped.
    """
    for key, seen in state.seen.items():
        save_seen_ids(STATE_NAMESPACE, state_key(*key), seen)
    for key, cursor in state.cursors.items():
        save_cursor(STATE_NAMESPACE, state_key(*key), cursor)
        seen = state.seen.get(key, {})
        current = seen_in_window(key[0], seen, cursor)
        if len(current) < len(seen):
            save_seen_ids(STATE_NAMESPACE, state_key(*key), current)


def main() -> None:
    """Run the large-flow monitor."""
    parser = argparse.ArgumentParser(description="Alert on large deposit/withdraw events.")
    parser.add_argument("--threshold-usd", type=Decimal, default=Decimal("500000"))  # 500k USD
    parser.add_argument(
        "--since-seconds",
        type=int,
        default=DEFAULT_LOOKBACK_SECONDS,
        help="Lookback for a stream with no saved cursor. Later runs resume from the cursor.",
    )
    parser.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE, help="Events read per stream and request.")
    default_chain_ids = ",".join(str(c) for c in sorted({v["chain_id"] for v in VAULTS.values()}))
    parser.add_argument("--chain-ids", type=str, default=default_chain_ids)
    parser.add_argument("--no-cache", action="store_true", help="Ignore and do not save stream cursors")
    parser.add_argument(
        "--log-level",
        type=str,
        default=DEFAULT_LOG_LEVEL,
        help="Logging level (DEBUG, INFO, WARNING, ERROR).",
    )
    args = parser.parse_args()
    if args.page_size <= 0:
        parser.error("--page-size must be positive")
    if args.since_seconds < 0:
        parser.error("--since-seconds must be non-negative")
    logging.basicConfig(
        level=args.log_level.upper(),
        format="[%(name)s] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    # Keep web3/urllib3 chatter out; DEP_LOG_LEVEL re-enables it when debugging.
    from utils.logger import quiet_dependency_loggers

    quiet_dependency_loggers()
    if not ENVIO_GRAPHQL_URL:
        raise RuntimeError(
            "ENVIO_GRAPHQL_URL is not set. Set it to the Envio GraphQL endpoint, "
            "e.g. export ENVIO_GRAPHQL_URL='https://.../graphql'."
        )
    _logger.info(
        "start threshold_usd=%s since_seconds=%s page_size=%s chain_ids=%s",
        args.threshold_usd,
        args.since_seconds,
        args.page_size,
        args.chain_ids,
    )

    chain_ids = [int(x.strip()) for x in args.chain_ids.split(",") if x.strip()]
    use_state = not args.no_cache
    state = RunState()
    post = http_poster(ENVIO_GRAPHQL_URL, timeout=ENVIO_REQUEST_TIMEOUT_SECONDS, **envio_retry_options())
    try:
        result = monitor_flows(
            post,
            chain_ids,
            args.threshold_usd,
            int(time.time()) - args.since_seconds,
            args.page_size,
            use_state,
            state,
        )
    except EnvioQueryError as exc:
        # Reported once here. The run ends cleanly and unread streams keep their cursors.
        _logger.error("skipped: Envio read failed (%s); the next run resumes from the saved cursors", exc)
        send_envio_error_message(
            f"⚠️ Large Flow Alert: Envio read failed ({exc}). "
            "This run's check was skipped; the next run resumes from the saved cursors.",
            PROTOCOL,
        )
        return
    finally:
        if use_state:
            save_state(state)

    if result.recovered:
        _logger.warning("%d flow(s) appeared at or before a saved cursor and were processed", result.recovered)
    if not (result.unvalued or result.undelivered or result.backlog):
        _logger.info("complete: processed=%d alerted=%d", result.processed, result.alerted)
        return
    _logger.error(
        "incomplete: processed=%d alerted=%d unvalued=%d undelivered=%d backlog_streams=%d",
        result.processed,
        result.alerted,
        len(result.unvalued),
        len(result.undelivered),
        result.backlog,
    )
    if result.unvalued:
        send_error_message(
            f"⚠️ Large Flow Alert: {len(result.unvalued)} flow(s) had no token price and no readable "
            "totalSupply. They and later flows on the same chain are retried on the next run:\n"
            + "\n".join(result.unvalued),
            PROTOCOL,
        )
    if result.undelivered:
        send_error_message(
            f"⚠️ Large Flow Alert: Telegram skipped {len(result.undelivered)} alert(s) (debug mode or missing "
            "credentials). They and later flows on the same chain are retried on the next run:\n"
            + "\n".join(result.undelivered),
            PROTOCOL,
        )


if __name__ == "__main__":
    from utils.runner import run_with_alert

    run_with_alert(main, PROTOCOL)
