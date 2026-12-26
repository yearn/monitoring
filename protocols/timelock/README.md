# Timelock Monitoring

Monitors all timelock contract types (TimelockController, Aave, Compound, Lido, Maple) and sends Telegram alerts to protocol-specific channels.

## How It Works

1. Queries the Envio GraphQL indexer (`ENVIO_GRAPHQL_URL`) for new `TimelockEvent` events across all monitored timelocks (all types).
2. Groups events by `operationId` so batch operations (`scheduleBatch`) are sent as a single alert.
3. Routes each alert to the correct Telegram channel based on the protocol mapping.
4. Stores the latest processed `blockTimestamp` in the SQLite state store (namespace `cache-id.txt`, key `TIMELOCK_LAST_TS`) to avoid duplicate alerts between runs.

The script runs every 30 minutes (the `half_hourly` profile) via the [monitoring runner](../../automation/jobs.yaml). Every monitored timelock delays operations by at least 24h (Infinifi's short timelock has been at 24h since 2026-08-16), so detection takes a small share of the reaction window.

Proxy upgrade alerts link to the same [Wavey Gist source diff as Safe alerts](../safe/README.md).

## Continuous Subscriber Pilot

`event_subscriber.py` is a continuously running worker that observes the same `TimelockEvent` rows as `timelock_alerts.py` with lower latency ([#438](https://github.com/yearn/monitoring/issues/438), the first step of [#437](https://github.com/yearn/monitoring/issues/437)). It is an observation pilot: **it sends no alerts and changes nothing about current delivery**. The scheduled `timelock-alerts` task remains the only sender to protocol groups. Optionally it posts diagnostic notices to the internal errors chat (see [Pilot notices](#pilot-notices)). It runs as the `monitoring-timelock-subscriber` systemd unit; operations are in the [runbook](../../deploy/runbook.md#timelock-event-subscriber-pilot).

The worker follows **named event streams** ([#447](https://github.com/yearn/monitoring/issues/447)). The shared code lives in [`utils/subscriber/`](../../utils/subscriber/); each stream is an `EventStream` that names its Envio entity, the field holding the monitored contract, its field selection, and its own SQLite file and table prefix:

| Stream | Entity | Defined in | Inbox |
|---|---|---|---|
| `timelock` (default) | `TimelockEvent` | [`event_stream.py`](./event_stream.py) | `timelock_subscriber.db`, tables `timelock_sub_*` |
| `morpho` | `MorphoGovernanceEvent` | [`protocols/morpho/governance_stream.py`](../morpho/governance_stream.py) | `morpho_subscriber.db`, tables `morpho_sub_*` |

`EVENT_SUBSCRIBER_STREAMS` (or `--streams`, before the subcommand) picks the streams, e.g. `timelock,morpho`; the default is `timelock` alone, so an existing deployment keeps its behavior. All selected streams run in one process (`run_workers`): one HTTP poster with a persistent session per thread, one `chain_metadata` read per cycle shared by every stream (`SharedChainHeads`), one WebSocket connection and one reconcile loop per stream, and a systemd watchdog ping only while every stream is alive. A stream's failure (for example an entity the Envio deployment does not serve yet) shows in its own log, checkpoints, and health, and never blocks another stream. The `run`, `reconcile-once`, `report`, and `health` subcommands cover every selected stream.

Each stream runs two transports side by side and records which one saw each event first:

- **WebSocket**: a `graphql-transport-ws` live query (`utils/graphql_ws.py`) over the newest 50 monitored events, filtered by monitored chains and addresses. Hasura resends the whole snapshot on every change, so most rows are repeats; the inbox deduplicates them. On disconnect the worker reconnects with capped exponential backoff (1s to 60s).
- **HTTP reconciliation**, every 60s and also while the WebSocket is connected: for each chain, read `chain_metadata.latest_processed_block`, then fetch `(checkpoint - overlap, head]` in chunks of at most `MAX_BLOCK_SPAN` blocks, paginated in pages of 200 ordered by `(blockNumber, logIndex, id)`. This is the completeness guarantee. The chains of a stream share their requests: one GraphQL query carries the next page of every chain that still has blocks to read, one aliased field per chain with its own block range and address list. A cycle with nothing to catch up on is one range request per stream, whatever the number of chains, on top of the shared `chain_metadata` read. If Envio answers a batch with a GraphQL error, that round is retried chain by chain, so one chain's rejected query does not hold back the others. If the request itself fails (no answer, HTTP 429), every chain of the stream fails for that cycle and the next cycle retries.

State lives in the stream's file under `$CACHE_DIR` (SQLite, WAL), separate from the scheduled monitors' state. The tables below are named for the timelock stream; other streams use their own prefix. The schema is versioned (`PRAGMA user_version`); a database from an earlier revision is migrated in place on open, keeping observations, changes, and checkpoints (v1 → v2 renamed `timelock_address` to `contract_address`). A row stored before the event selection grew (e.g. before `blockHash`) is upgraded silently on its next observation, not recorded as a change.

- **Per-chain checkpoints** (`timelock_sub_checkpoints`): the highest block fully fetched over HTTP, never moved backwards. They are independent per chain and do not use `TIMELOCK_LAST_TS`, so a failing or lagging chain never holds back the others. A chain's first run starts at the indexed head unless `TIMELOCK_SUBSCRIBER_START_LOOKBACK_SECONDS` is set.
- **Event provenance** (`timelock_sub_events`): one row per Envio event id (`<chainId>_<blockNumber>_<logIndex>`) with its block hash, a content fingerprint, the first transport and time it was seen, first-seen times and observation counts per transport.
- **Changes** (`timelock_sub_changes`): `changed` when a known id comes back with different content, `removed` when a fully fetched range no longer returns it, and `restored` when it reappears. The previous payload is kept.
- **Worker log** (`timelock_sub_log`): WebSocket connects and disconnects, each reconcile with its duration and per-chain counts, and snapshot ingestion times.

Edge cases:

- **Duplicate snapshots** and the overlapping re-scan only increment observation counters.
- **Equal timestamps**: ranges are bounded by block number per chain, not by a `blockTimestamp > last` cursor, so rows sharing a block or a timestamp are never skipped.
- **Late indexing and reorgs**: each cycle re-reads about 15-20 minutes of blocks below the checkpoint (`REORG_OVERLAP_BLOCKS`). The fingerprint includes `blockHash`, so a replaced block shows as a changed row at the same id (with the old payload kept), and a dropped log shows as a removed id.
- **Restarts** resume from the stored checkpoints. A backlog drains in bounded chunks, at most 20 chunks per chain per cycle.

Supervision: a heartbeat every 30s stores worker status, flags any chain whose indexed head has not advanced for 15 minutes, and pings the systemd watchdog only while reconciliation keeps completing. `event_subscriber.py health` exits 1 on a stale heartbeat, failed reconcile, WebSocket outage, or stalled chain.

`event_subscriber.py report --hours N` prints each selected stream's coverage/latency report over the events first seen in that window, used to choose the production transport:

- WebSocket coverage of HTTP-confirmed events, plus WebSocket-only and HTTP-only counts.
- Delay from block timestamp to first sighting per transport (p50/p95/max), and how far the WebSocket leads HTTP. Envio exposes no per-row index time, so the faster transport's delay is an upper bound on indexing delay.
- WebSocket outages with the events that fell inside them, which transport recovered them, and how long it took.
- Reconcile timing and errors, absorbed duplicates, and changed/removed rows.
- A recommendation: `both` when the WebSocket saw at least 99% of confirmed events and was faster at p95, `http` otherwise, `undecided` with fewer than 5 events. Envio [fully supports hosted WebSockets only on Dedicated plans](https://docs.envio.dev/docs/HyperIndex/websockets), which the final decision must weigh.

### Pilot notices

With `TIMELOCK_SUBSCRIBER_NOTIFY=errors` (or `run --notify errors`), the worker posts plain-text diagnostics to the internal errors chat (`TELEGRAM_TOPIC_ID_ERRORS` or `TELEGRAM_CHAT_ID_ERRORS`), labelled `[timelock-subscriber]` and stored in alert history under `yearn-internal`. Each stream posts under its own label (`[timelock-subscriber]`, `[morpho-subscriber]`, `[infinifi-subscriber]`). They are diagnostics, not alerts themselves. Received events are not posted to Telegram: every stream records first sightings in its inbox (`<prefix>_events`) and logs each new event id, so Telegram carries only alerts and diagnostics. An errors chat must be configured to enable notices. Set `TELEGRAM_CHAT_ID_SUBSCRIBER_EVENTS` (or `TELEGRAM_TOPIC_ID_SUBSCRIBER_EVENTS` for a topic in the shared topics group) to route "events changed" notices from every stream to a separate Telegram group. Operational notices still go to the errors chat. Add the default monitoring bot to the event group when setting it up: a notice the group does not take is posted to the errors chat with the reason. With `TELEGRAM_CHAT_ID_ENVIO` set, the WebSocket, Envio head, and reconciliation notices go to the Envio chat, where the scheduled jobs already report indexer failures; WS misses and the daily check stay in the errors chat.

| Notice | When |
|---|---|
| ⚠️ WS miss | HTTP reconciliation found events first although the WebSocket was connected. |
| 🔀 Events changed | Indexed rows changed, were removed, or came back (a reorg or indexer rewrite). |
| 🔌 / ✅ WebSocket | Down for more than 5 minutes, then reconnected. |
| 🐢 / ✅ Envio head | A chain's indexed head stalled for `TIMELOCK_SUBSCRIBER_STALL_SECONDS`, then advanced again. |
| ❌ / ✅ Reconciliation | HTTP reconciliation failed 3 cycles in a row, then recovered. |
| ⚠️ Daily check | Every 24h, only if a stream had a problem since its last check (see below). |

The **notice baseline** is the time notices were first enabled on this inbox, stored in `timelock_sub_status`. Events from earlier blocks are history and never reported as WS misses: the first WebSocket snapshot of a fresh pilot (the newest 50 historical events), a backfill, or enabling notices on an existing pilot. A stream defined with `announce_new_events=True` (none is) also posts a first-seen notice for each event after the baseline, even when first seen after a restart.

The **daily check** (`utils/subscriber/daily_check.py`) runs once for all streams and sends one message, labelled `[event-subscriber]`, that lists each failing stream's problems. When every stream is healthy it only writes a log line. A stream has a problem when, since its last check:

- one transport missed events the other saw (only when both run);
- an event was first seen more than 5 minutes after its block;
- its WebSocket (or the worker) was down for more than 5 minutes in total;
- more than 5% of its reconcile cycles failed; isolated failures are caught up by the next cycle;
- indexed events were changed, removed, or restored;
- the check itself failed.

The limits are in `DailyCheckConfig`. The schedule survives restarts, and a message Telegram does not take is retried every 5 minutes. For the full numbers at any time, including on healthy days, run `event_subscriber.py report`.

Notices go through a bounded background queue, never through the ingestion path, so a slow or failing Telegram call cannot delay event intake. Notices queued while a send is in flight are combined into one message; a failed send is logged and dropped.

## Stale Ready Operations

`stale_operations.py` runs daily. An OpenZeppelin TimelockController operation never expires: once its delay passes, it stays executable until someone executes or cancels it. A forgotten operation can therefore land weeks later, and `timelock_alerts.py` reported it only once, when it was scheduled.

1. Reads the `CallScheduled` events Envio indexed for the monitored timelocks over the last `TIMELOCK_STALE_LOOKBACK_DAYS` (default 180), and groups them by operation.
2. Reads each operation's state on-chain with `getTimestamp(id)`, batched per chain. Envio indexes only `CallScheduled`, so it cannot tell whether an operation ran. 0 means unset or cancelled, 1 executed, and anything else is the time the operation became ready.
3. Sends one silent alert per operation that has been ready for more than `TIMELOCK_STALE_DAYS` (default 7), grouped per protocol channel, with each call's target and decoded function. The cache key `TIMELOCK_STALE_<chain>_<timelock>_<operationId>` keeps it to one alert; it has no colons because the file cache backend stores rows as `key:value`. Alerts are split into messages under Telegram's 4096-character limit, and an operation is cached only after the message carrying it is sent. A batch lists up to its first 10 calls that fit the message budget, with an omitted-call count and a link to the schedule transaction for the complete batch. Yearn alerts are also mirrored to the internal Yearn chat, as in `timelock_alerts.py`.

Only `TimelockController` timelocks are checked. Compound-style queues expire after a grace period, and governor proposals have their own lifecycle.

Alerts show the timelock, full operation ID in inline code for copying into `getTimestamp(id)` or other state queries, schedule transaction link, readiness date, and call details.

Each alert also includes the AI summary and a "Full details" report link, generated the same way as in the scheduled alert. The analysis is run again, so it reflects the chain state at the time of the reminder. It is skipped for the same protocols (`SKIP_AI_SUMMARY_PROTOCOLS`). If the explainer fails, the alert goes out without the summary. The summary is never truncated; when space runs short, call lines are dropped first. If the summary is too long to fit even after every call line is dropped, the alert goes out without it and a warning is logged.

## GraphQL Schema

The script queries the unified `TimelockEvent` type from the Envio indexer. The query fetches all timelock types (TimelockController, Aave, Compound, Lido, Maple) for monitored addresses and chains.

### Query Structure

```graphql
query GetTimelockEvents($limit: Int!, $sinceTs: Int!, $addresses: [String!]!, $chainIds: [Int!]!) {
  TimelockEvent(
    where: {
      timelockAddress: { _in: $addresses }
      chainId: { _in: $chainIds }
      blockTimestamp: { _gt: $sinceTs }
    }
    order_by: { blockTimestamp: asc, blockNumber: asc, logIndex: asc }
    limit: $limit
  ) {
    id
    timelockAddress
    timelockType
    eventName
    chainId
    blockNumber
    blockTimestamp
    transactionHash
    operationId
    index
    target
    value
    data
    predecessor
    delay
    signature
    creator
    metadata
    votesFor
    votesAgainst
  }
}
```

### Schema Fields

The `TimelockEvent` type includes fields that vary by timelock type:

**Common fields (all types):**
- **`id`** - Unique identifier: `${chainId}_${blockNumber}_${logIndex}`
- **`timelockAddress`** - Address of the timelock contract
- **`timelockType`** - Type discriminator: `"TimelockController"`, `"Aave"`, `"Compound"`, `"Lido"`, or `"Maple"`
- **`eventName`** - Original event name (e.g., `"CallScheduled"`, `"ProposalQueued"`, `"QueueTransaction"`, etc.)
- **`chainId`** - Chain ID (1 for Mainnet, 8453 for Base, etc.)
- **`blockNumber`** - Block number where the event was emitted
- **`blockTimestamp`** - Unix timestamp of the block
- **`transactionHash`** - Transaction hash
- **`operationId`** - Unified identifier for the queued operation

**Type-specific fields:**
- **TimelockController**: `target`, `value`, `data`, `delay` (relative seconds), `predecessor`, `index`
- **Aave**: `votesFor`, `votesAgainst`, `operationId` (proposalId)
- **Compound**: `target`, `value`, `data`, `delay` (absolute timestamp/eta), `signature`, `operationId` (txHash)
- **Lido**: `creator`, `metadata`, `operationId` (voteId)
- **Maple**: `delay` (absolute timestamp/delayedUntil), `operationId` (proposalId)

## Monitored Timelocks

The list of monitored timelocks (address, chain, protocol, label) is `TIMELOCK_LIST` in [`timelock_alerts.py`](./timelock_alerts.py). The event alerts, stale-operation check, and subscriber use this list. Yearn timelock coverage includes Ethereum mainnet, Base, Arbitrum, and Katana.

## How to Add a New Timelock

Follow [`SKILL.md`](./SKILL.md). It covers the Envio indexer change, the `TimelockConfig` entry, and the deployment order.

## Alert Format

The alert format varies by timelock type:

**TimelockController/Compound:**
```
⏰ TIMELOCK: New Operation Scheduled
🅿️ Protocol: LRT
📋 Timelock: EtherFi Timelock
🔗 Chain: Mainnet
📌 Type: TimelockController
📝 Event: CallScheduled
⏳ Delay: 2d
🆔 Operation ID: 0x5f3a...
🎯 Target: 0x1234...
📝 Function: 0xabcdef12
🔗 Tx: https://etherscan.io/tx/0x...
```

**Aave:**
```
⏰ TIMELOCK: New Operation Scheduled
🅿️ Protocol: AAVE
📋 Aave Governance V3: 0x9AEE0B04504CeF83A65AC3f0e838D0593BCb2BC7
🔗 Chain: Mainnet
✅ Votes For: 12345
❌ Votes Against: 6789
🆔 Proposal: 42
🔗 Governance: [Aave Governance](https://app.aave.com/governance/v3/proposal/?proposalId=42)
🔗 Tx: https://etherscan.io/tx/0x...
```

**Lido:**
```
🗳️ *New Governance Vote*
🅿️ Protocol: LIDO
📋 Lido Aragon Voting: [0x2e59a20f205bb85a89c53f1936454680651e618e](https://etherscan.io/address/0x2e59a20f205bb85a89c53f1936454680651e618e)
🔗 Chain: Mainnet
🆔 Vote: 206
🔗 Governance: [Lido Vote #206](https://dao.lido.fi/vote/206)
👤 Creator: [0xf73a1260d222f447210581ddf212d915c09a3249](https://etherscan.io/address/0xf73a1260d222f447210581ddf212d915c09a3249)
📄 Metadata: Omnibus vote: activate 0x02 CSM
🔗 Tx: [0x4950850f9e617242ec701d73e61861797cf8002711dfa14f93102b6a29f177bc](https://etherscan.io/tx/0x4950850f9e617242ec701d73e61861797cf8002711dfa14f93102b6a29f177bc)
```

Lido `StartVote` events announce a new governance vote. Metadata is escaped as literal text and shortened to a preview with a truncation marker to fit Telegram's message limit. The vote ID and governance link remain visible and are omitted together if the ID is missing.

TimelockController and Compound alerts show the full operation ID in inline code, in the same `Operation ID` format as the stale-operation alert, so you can match the two and copy the ID into TimelockController's `getTimestamp(id)` or `cancel(id)`. For Compound it is the `queuedTransactions` hash.

For batch operations (`scheduleBatch`), all calls are included in a single message with `--- Call N ---` separators. Calls are numbered from 1 (the on-chain batch index + 1) so they match the numbering in the AI report's call flow.

When one transaction schedules several operations on the same timelock, each still gets its own alert, but each AI summary is told about the others (see `utils/llm/README.md`, Sibling Operations), so a revoke in one operation is read alongside the grant in another. A `bytes4` selector argument is shown with the function it names when a verified ABI defines it (`├ bytes4: 0x184aa723 → registerNetwork(address)`).

## Usage

```bash
uv run protocols/timelock/timelock_alerts.py
```

Optional flags:

- `--limit` — max events to fetch per run (default: `100`)
- `--since-seconds` — fallback lookback window when no cache exists (default: `43200` / 12h)
- `--no-cache` — disable caching, always use `--since-seconds` lookback
- `--protocol` — filter to a specific protocol, case-insensitive (e.g. `--protocol MAPLE`)
- `--log-level` — set log verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` (default: `WARNING`)

## Caching

The script stores the latest processed `blockTimestamp` via `utils/cache.py` (namespace `cache-id.txt`, key `TIMELOCK_LAST_TS`). This value is universal across chains (unlike block numbers) so a single cache entry covers all monitored timelocks. On the first run (or with `--no-cache`), it falls back to querying events from the last 12 hours.
