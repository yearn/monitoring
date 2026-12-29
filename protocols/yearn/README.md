# Yearn Monitoring

This folder contains monitoring scripts for Yearn vault activity, Safe multisig queues, and timelock operations.

## Alert Routing

Where each script in this folder sends its alerts. "Yearn" is the public channel (`TELEGRAM_TOPIC_ID_YEARN` or `TELEGRAM_CHAT_ID_YEARN`). The DB tag is the alert-history protocol key; `yearn-internal` and `YEARN_TIMELOCK_INTERNAL` never show on the public Yearn monitoring page.

| Script | Alerts | Telegram destination | Fallback when unset | DB tag |
|---|---|---|---|---|
| `lender_borrower.py` | LTV, spread, coverage warnings and monitor errors | Yearn maintenance (`TELEGRAM_CHAT_ID_YEARN_MAINTENANCE`) | Yearn | `yearn-internal` |
| `check_strategy_keepers.py` | Looper and lender-borrower keeper wallets low on gas, keeper contracts with no known wallet caller | Yearn maintenance (`TELEGRAM_CHAT_ID_YEARN_MAINTENANCE`) | Yearn | `yearn-internal` |
| `alert_small_parent_flows.py` | Aggregated small parent-vault flows | Yearn maintenance (`TELEGRAM_CHAT_ID_YEARN_MAINTENANCE`) | Yearn | `yearn-internal` |
| `check_keeper_gas.py` | Keeper bots low on gas or no longer authorized | Yearn maintenance (`TELEGRAM_CHAT_ID_YEARN_MAINTENANCE`) | Yearn | `yearn-internal` |
| `alert_large_flows.py` | Large deposits/withdrawals | Yearn | — | `yearn` |
| `check_shadow_debt.py` | Shadow debt | Yearn | — | `yearn` |
| `check_stuck_triggers.py` | Stuck TKS triggers | Yearn | — | `yearn` |
| `check_timelock_delay.py` | Timelock min delay below 7 days | Yearn timelock topic (`TELEGRAM_TOPIC_ID_YEARN_TIMELOCK`), mirrored to Yearn timelock internal (`TELEGRAM_CHAT_ID_YEARN_TIMELOCK_INTERNAL`) | — | `yearn` (mirror: `YEARN_TIMELOCK_INTERNAL`) |
| `check_indexer_freshness.py` | Envio indexer lag / unknown lag / outage | Envio (`TELEGRAM_CHAT_ID_ENVIO`) | Errors, then Yearn | `yearn-internal` |
| `check_vault_endorsement.py` | yearn.fi vault endorsement evidence, Kong freshness, list shape | Yearn web (`TELEGRAM_CHAT_ID_YEARN_WEB`) | Errors, never the public Yearn group | `yearn-internal` |

Envio errors raised inside the flow monitors follow the same Envio → errors → Yearn chain; the small-flows monitor stores them as `yearn-internal`. Unhandled crashes from any script go through `run_with_alert` to the errors channel, falling back to Yearn. Vault-endorsement alerts stop at the errors channel and are stored as `yearn-internal`.

## Vault Endorsement

`yearn/check_vault_endorsement.py` watches the Kong fields yearn.fi uses to decide whether a vault page shows the "not endorsed by Yearn" warning. It runs every 20 minutes on the `twenty_minute` profile, after the Safe task. It only reads public Kong endpoints.

A v3 vault's evidence is complete when `origin` is `yearn`, `inclusion.isYearn` is exactly true, and `type`, `kind` and `category` are all strings. That is when yearn.fi stops warning. Legacy v2 `governance` and `registry` come from `GET /api/rest/snapshot/{chainId}/{address}`, at most once an hour per vault (200 vaults per run). The script reports changes to those two fields and does not copy yearn.fi's governance allowlist. `YEARN_GOVERNANCE_MULTISIGS` lists the Yearn multisig (chad) per chain from `chief-multisig-officer` `yearn/v3_constants.py`: mainnet yChad `0xfeb4acf3df3cdea7399794d0869ef76a6efaff52`, plus Optimism, Polygon, Base, Arbitrum, and Katana. Governance handed to that chain's chad is stored and written to the log digest, with no Telegram alert. Governance moving to any other address is HIGH. Changes that share the same old and new address are one message, with the vault count and links.

- v3 evidence becomes complete, including a new vault that already is: HIGH. These do not trigger emergency withdrawal.
- evidence stops being complete, or a complete v3 vault stops being v3: MEDIUM
- a known v2 governance value changes to anything other than that chain's Yearn multisig: HIGH, one message per old and new address. These do not trigger emergency withdrawal. Acceptance by the multisig is a log digest
- a known v2 registry value changes: MEDIUM, one message per old and new address
- a new vault with incomplete evidence, a vault leaving the list, or a chain id not seen before: one log digest, no Telegram alert. A vault that leaves is remembered, so coming back unchanged is not treated as a new endorsement
- more than 20% of the vaults that were complete last run (legacy v2 included), or more than 20% of the complete v3 vaults alone, and at least two of them, lose that evidence: one HIGH alert, and those new values are not stored, so the recovery does not alert once per vault. One vault is always its own alert. The same mass-loss set is re-sent at most once every 24 hours
- more than 10 other per-vault alerts in one run (for example many vaults becoming complete at once): one summary alert, HIGH if any of them is HIGH. The new values are stored once it is delivered
- a monitored list field disappears or changes type on more than half of the vaults: one MEDIUM per field. Completeness is not compared until those fields are readable again. A missing field is not treated as unchanged or as null. A few malformed vaults do not pause the others: their unusable values are read as null, and items with no vault address are ignored. A bad `inceptTime` alone does not block the first baseline
- `x-last-refresh` on one snapshot per run is missing or older than 60 minutes, or the vault list fails twice in a row: MEDIUM. Unknown freshness is not treated as fresh

The first well-shaped list stores the baseline and does not alert, even if the snapshot header is already stale. An unchanged freshness, list, shape, mass-loss, or unreadable-state problem is re-sent at most once every 24 hours; a different problem alerts on the next run.

The task has a 300-second timeout. The list read gets one retry (45 seconds each), and no snapshot request starts after 150 seconds from the start of the run; vaults skipped for time are first in line on the next run.

Alerts go to `TELEGRAM_CHAT_ID_YEARN_WEB` (the default bot). If that chat is unset they go to the errors channel. If the errors channel is also unset they are not sent. They never fall back to the public Yearn group. History is stored as `yearn-internal`, and crashes use `run_with_alert` with that same key.

```bash
uv run protocols/yearn/check_vault_endorsement.py --dry-run
```

## Lender-Borrower Risk

The script `yearn/lender_borrower.py` monitors configured Morpho and Aave-compatible lender-borrower strategies. It currently covers Katana Morpho `vbWBTC/vbUSDC`, Ethereum Spark `wstETH/USDS` reached through its WETH accumulator, and Ethereum Spark `WETH/USDS`; each strategy supplies collateral, borrows a stablecoin, and lends the borrowed balance into a Yearn vault.

### Checks

1. **Liquidation risk**: applies `warningLTVMultiplier()` to the protocol liquidation threshold, then alerts when `getCurrentLTV()` exceeds it. Morpho prices come from the configured Morpho and borrow-token USD oracles; Spark prices and its live liquidation threshold come from Spark. The Morpho borrow-token USD feed must have updated within 26 hours. Runs every 30 minutes.
2. **Net spread**: derives the current borrow APR from Morpho's adaptive IRM or Spark's variable borrow rate and subtracts it from the lender vault APR returned by Yearn's APR oracle. A medium alert fires after at least three samples when the rolling 24-hour average is below `-1%`. A zero lender APR is treated as unavailable data, alerts, and is not stored as a rate sample. Runs every six hours.
3. **Debt coverage**: compares `balanceOfLentAssets() + balanceOfBorrowToken()` with `balanceOfDebt()`. A medium alert fires when the deficit is both at least 10 basis points of debt and worth at least $100. Runs every six hours with the net-spread check.

All breach, unavailable-data, and monitor-error alerts use `MEDIUM` severity and route to the internal Yearn maintenance Telegram chat (`TELEGRAM_CHAT_ID_YEARN_MAINTENANCE`), falling back to the Yearn channel when it is not configured. They are stored in alert history under the `yearn-internal` protocol key, so they do not appear on the public Yearn monitoring page. MEDIUM sends Telegram without invoking the HIGH/CRITICAL emergency-dispatch hook. Persistent breaches and errors are deduplicated and reminded once per 24 hours. The monitor is read-only and does not initiate deleveraging.

### Usage

```bash
uv run protocols/yearn/lender_borrower.py --checks=ltv --dry-run
uv run protocols/yearn/lender_borrower.py --checks=rates-and-coverage --dry-run
```

Omit `--dry-run` to persist rate samples and send configured alerts.

## Strategy Keeper Gas

The script `yearn/check_strategy_keepers.py` makes sure every funded looper and lender-borrower strategy has a funded wallet to keep it running. It runs hourly.

1. **Discovery**: one Kong request lists every strategy on every chain. A strategy is checked when its name contains "Looper" or "Lender Borrower" and it is not shut down. Only mainnet, Base and Katana are monitored; strategies on other chains are logged and skipped.
2. **Keepers**: `keeper()` and `totalAssets()` are read on-chain for every strategy; strategies with zero assets are skipped, since they need no keeper. A keeper with no code is a wallet and is checked directly. A keeper contract (`LooperKeeper`, `PublicAllocatorTendExecutor`, `yHaaSRelayer`, `TKSRelayer`) never holds ETH: its allow-listed wallets pass `msg.value` and pay gas. The wallets come from one `eth_getLogs` over all keeper contracts for `AllowedSet(address,bool)` (replayed in order, so revoked callers drop out), plus `EXTRA_KEEPER_CALLERS` for callers that emit no event (yHaaSRelayer and TKSRelayer keepers, governance allow-listed in the constructor). Callers with code (multisigs) are dropped.
3. **Balances**: every address is collected into one deduplicated map before any RPC call, so a wallet shared by many strategies is read once. `keeper()` with `totalAssets()`, `eth_getCode` and `eth_getBalance` each run as a single JSON-RPC batch per chain. Native token prices come from DeFiLlama in one request.

An alert fires when a wallet holds less than **$10** of the native gas token on mainnet or **$2** on Base/Katana, or when a keeper contract has no known wallet caller (add its bots to `EXTRA_KEEPER_CALLERS`); the no-caller check does not depend on prices, so it still fires during a DeFiLlama outage. All issues from a run go into one `MEDIUM` message to the internal Yearn maintenance chat, stored as `yearn-internal`; crashes go through `run_with_alert` with the same internal key. The same set of issues is re-sent only once every 24 hours; any change in the set alerts right away.

### Usage

```bash
uv run protocols/yearn/check_strategy_keepers.py --dry-run
```

## Large Flows

The script `yearn/alert_large_flows.py` checks new deposit and withdrawal events and sends a Telegram alert when a single flow exceeds a USD threshold. It runs hourly via the [monitoring runner](../automation/jobs.yaml).

### Data Sources

- **Events**: Envio indexer GraphQL API (configurable via `ENVIO_GRAPHQL_URL`). One request per run reads every chain's deposits and withdrawals, filtered in the query to the tracked vaults and to events after each stream's cursor. A stream with more than one page (`--page-size`) of new events is read again until it is drained, up to 20 pages per run.
- **Pricing**: DeFiLlama token prices for non-stables.
- **Fallback**: On-chain `totalSupply()` via ERC20 ABI when pricing fails.

### Alerts

An alert is emitted when a single deposit or withdrawal for a tracked vault is greater than the configured USD threshold (default: `500,000`, applied to mainnet). L2 vaults (Base, Katana) use a fixed threshold of `200,000` for both deposits and withdrawals. For stables, USD value is assumed to be the raw amount. For non-stables, if pricing fails, an alert triggers when the flow is >= 10% of the vault totalSupply. Alerts are sent in block order within each chain and include vault and tx links.

Tracked vaults are listed in `VAULTS`. Retired and shut-down vaults are left out, so no Arbitrum vault is tracked. Flows in transactions sent by the Yearn keeper bots [0x3a3a4d8fAEE61FdefEeab64Dc63e79b4E257A7Ca](https://etherscan.io/address/0x3a3a4d8fAEE61FdefEeab64Dc63e79b4E257A7Ca) and [0x55F24693f3faeE7de9b8e0ee425A28f54E1a08F9](https://etherscan.io/address/0x55F24693f3faeE7de9b8e0ee425A28f54E1a08F9) (listed in `keeper_bots.py`) are vault rebalances and never alert.

### State and failed runs

Each chain and flow type is one stream with its own cursor (block number, log index, block timestamp), stored in the monitor state database under the `yearn.large_flows` namespace. Block numbers are only comparable within a chain, so cursors are never compared across chains. A cursor moves past an event only after the event was judged and any alert for it was sent. A stream that has never seen an event keeps the lookback floor of its first run (`--since-seconds`).

Every run also re-reads the blocks just below each cursor: 64 on Mainnet, 600 on Base and 1,200 on Katana, the event subscriber's reorg overlap of 15 to 20 minutes. A reorg, or a row the indexer commits late, can add a flow at or before a position the cursor already passed, and a cursor alone would never read it. The flows processed in that overlap are stored next to the cursor (`<chain>:<flow>:seen`), each as its event id, transaction hash and amount, so a re-read flow is skipped and only one that is new there is judged. A reorg that puts another transaction at the same block and log index keeps the event id but changes the transaction, so that flow is judged too. Requests that only re-read processed flows do not count against the 20-page limit of a run. The stored flows are written before the cursor and trimmed only after it, so a run stopped between the writes repeats no alert. If the stored flows are lost, flows in the overlap can alert once more. A reorg that moves a flow to another block gives it a new id, so it can also alert twice.

A run ends in one of three ways, each named in its outcome log line:

- `complete`: every stream was read to its end.
- `skipped`: an Envio read failed after the retry budget, or the response carried GraphQL errors or lacked a stream. One error alert goes to the Envio chat, the process exits cleanly, and the streams keep their cursors, so the next successful run reads everything since the last completed one. Any number of failed runs in a row leaves no gap.
- `incomplete`: some events are left for the next run. The line counts each cause:
  - `unvalued`: a flow had no token price and no readable `totalSupply`. That stream stops at the flow and retries it next run, the other streams finish, and one error alert names the flows.
  - `undelivered`: Telegram skipped a flow's alert, which it does without an error in debug mode (`LOG_LEVEL=DEBUG`) or without credentials. The stream stops at the flow, so the cursor does not move past an alert nobody received, and one error alert names the flows.
  - `backlog_streams`: a stream still had events after 20 pages of unprocessed events. It continues from its cursor next run.

If Telegram rejects an alert, the run fails with a crash alert and the flow is retried on the next run.

The first run after this cursor state is introduced has no cursors and reads the last two hours, so a flow alerted in that window by the previous version can alert once more.

### Usage

```bash
uv run yearn/alert_large_flows.py
```

Optional flags:

- `--threshold-usd` (default: `500000`; mainnet only, L2s use a fixed `200000`)
- `--page-size` (default: `1000`; events read per stream and request)
- `--since-seconds` (default: `7200`; lookback of a stream with no saved cursor)
- `--chain-ids` (default: all vault chain IDs — `1,8453,747474`)
- `--no-cache` (ignore and do not save cursors or seen ids; reads the `--since-seconds` window)

## Keeper Bot Gas

The script `yearn/check_keeper_gas.py` checks the wallets that send Yearn's reports, tends and debt updates. It runs hourly. The bots and their chains are listed in `keeper_bots.py`, which the large-flow monitor also uses.

| Bot | Chains |
|---|---|
| [0x3a3a4d8fAEE61FdefEeab64Dc63e79b4E257A7Ca](https://etherscan.io/address/0x3a3a4d8fAEE61FdefEeab64Dc63e79b4E257A7Ca) | Mainnet, Base, Arbitrum, Katana |
| [0x55F24693f3faeE7de9b8e0ee425A28f54E1a08F9](https://etherscan.io/address/0x55F24693f3faeE7de9b8e0ee425A28f54E1a08F9) | Mainnet, Katana |

Each run makes one RPC batch per chain and reads no logs. An alert fires when:

- a bot holds less than **$10** of ETH on mainnet or **$2** on another chain. The ETH price comes from DeFiLlama.
- `keepers(bot)` is false on `TKSRelayerMulticall` ([0x4E440bbC8D0a63fb53791fCb0375DF8E58f41567](https://etherscan.io/address/0x4E440bbC8D0a63fb53791fCb0375DF8E58f41567)). The bot was probably replaced, so update `keeper_bots.py`. Its gas is not checked while it is unauthorized.

The contract has no keeper list to read, so a bot added on-chain is not found until it is entered in `keeper_bots.py`.

Alerts are `HIGH` without emergency dispatch. Each bot and issue alerts once and repeats every 24 hours while it lasts. A chain or price that cannot be read does not stop the other checks, and is reported to the errors channel at the end of the run.

```bash
uv run protocols/yearn/check_keeper_gas.py --dry-run
```

## Small Parent Vault Flows

The script `yearn/alert_small_parent_flows.py` alerts on deposits and withdrawals whose raw ERC-4626 `assets` value is strictly between 0 and 10,000 for an active Yearn v3 parent vault, except configured transaction initiators. The comparison happens before decimal normalization: 10,000 raw units equals 0.01 USDC, 0.0001 WBTC, or 0.00000000000001 WETH.

**Initiator exclusions:** `small_parent_flows_config.py` contains chain-scoped, lowercase transaction initiators to ignore. On Katana, [0xe9312419edc29E7784AC2F5AA2Fd2ac0f38fF2Af](https://katanascan.com/address/0xe9312419edc29E7784AC2F5AA2Fd2ac0f38fF2Af) is excluded from both small-deposit and small-withdrawal alerts. Matching uses Envio's `transactionFrom`, case-insensitively, not the event sender, owner, or receiver. Missing initiators are not excluded. Skipped events still advance the cursor, do not count toward aggregate limits, and do not generate an empty summary. This does not affect other chains or other monitors.

### Data Sources

- **Parent vault discovery**: Kong GraphQL, filtered to Yearn v3 `vaultType: 1` vaults and excluding retired entries. Hidden vaults stay monitored because `isHidden` only controls UI visibility; rows missing asset metadata are logged and skipped.
- **Flow events**: Envio `Deposit` and `Withdraw` entities. The aggregate includes the amount, asset, vault, direction, and transaction link for each shown flow.
- **Token decimals**: the parent vault's underlying asset metadata from Kong, used only to show a human-readable amount alongside the raw value.

Deposits and withdrawals are processed with independent per-chain `(blockNumber, logIndex)` cursors stored in the monitoring database. The run stages cursor updates in memory and saves them only after the aggregate alert is delivered. A failed send leaves the flows available for the next run. A new deployment starts each stream with a two-hour lookback; that starting timestamp is persisted, so a stream that has not yet seen any event never slides its window forward and a long run gap cannot drop events.

**Routing:** qualifying flows in a run are summarized in one Telegram message
(per chain and direction, sorted chronologically) and sent to the internal Yearn maintenance
chat, `TELEGRAM_CHAT_ID_YEARN_MAINTENANCE` (shared with lender-borrower alerts), so the
volume doesn't spam the protocol's main chat or the curation group. If that chat id is unset the aggregated message falls
back to the yearn group.

The aggregated message and this monitor's Envio error messages are stored in alert
history under the `yearn-internal` protocol key, so they do not appear on the public
Yearn monitoring page (which queries `yearn`). Telegram routing and the `[yearn]`
label on Envio errors are unchanged.

A run with no qualifying flows does not produce a Telegram message — a quiet day
shouldn't wake up the channel with an empty "0 flows" header.

The aggregated message includes up to `--max-flows` entries (default 500) and
fits within Telegram's message limit. Additional flows are counted in the
message as truncated, with the same count logged for the run audit trail.
The first Envio failure is reported once to the Envio channel
and stops the run; unprocessed events are picked up on the next run.

### Usage

```bash
uv run protocols/yearn/alert_small_parent_flows.py
```

Optional flags:

- `--threshold-raw` (default: `10000`)
- `--lookback-seconds` (default: `7200`, used only the first time a chain/flow stream runs)
- `--page-size` (default: `1000`)
- `--chain-ids` (default: `1,8453,42161,747474`, the chains indexed by [yearn-envio](https://github.com/yearn/yearn-envio) that have active parent vaults; Polygon is excluded)
- `--max-flows` (default: `500`, hard cap on flows rendered into the aggregated message)
- `--log-level` (default: `SMALL_PARENT_FLOWS_LOG_LEVEL`, then `LOG_LEVEL`, then `INFO`)

=======

## Shadow Debt Check

The script `yearn/check_shadow_debt.py` detects "shadow debt" issues in Yearn v3 vaults - when strategies have allocated debt but are NOT in the vault's default queue. This causes APR oracle calculations to be incomplete.

### The Problem

The `AprOracle.getWeightedAverageApr()` function only loops through strategies in the default queue:

```solidity
address[] memory strategies = IVault(_vault).get_default_queue();
```

If a vault has active strategies with debt that are NOT in this queue, the weighted average APR calculation will:
- **Miss these strategies** completely
- Report an **incomplete APR** (likely understated)
- Cause vault depositors to see **inaccurate APR**

### How It Works

For each vault on each supported chain (Mainnet, Polygon, Base, Arbitrum, Katana):

1. Fetches vault data from the [Kong API](https://kong.yearn.fi/api/gql), including all known strategies
2. Queries the vault's default queue via `get_default_queue()`
3. Batch-queries `strategies(address)` for each known strategy to get debt allocation
4. Identifies strategies with `current_debt > 0` that are **not** in the default queue
5. Alerts if any "shadow debt" is detected

### Alerts

A Telegram alert is sent when shadow debt is detected, including:
- Vault address and symbol
- Number of strategies with shadow debt
- Amount of shadow debt per strategy
- Percentage of total vault debt that is "in shadow"
- Links to vault and strategy addresses on block explorers

Example alert format:
```
🌑 Shadow Debt Alert
Found 1 vault(s) with shadow debt affecting 2 strateg(ies)

Mainnet
  • 0xbe53a109... (USDC): 2 strateg(ies) with 1.5M debt (15% of total)
    - 0x1234abcd...: 1.0M
    - 0x5678efgh...: 500K

⚠️ Impact: APR oracle calculations will be incomplete for these vaults
```

### Configuration

The script has a minimum debt threshold (default: 1 token) to avoid alerting on dust amounts. This threshold is automatically scaled based on each vault's decimal precision (e.g., 1 USDC for 6-decimal vaults, 1 WETH for 18-decimal vaults). This can be adjusted via the `--min-debt-threshold` flag.

=======

## Stuck TKS Trigger Check

The script `yearn/check_stuck_triggers.py` monitors the CommonReportTrigger contract to detect when strategy or vault triggers have been stuck in the "true" state for over 24 hours, which indicates potential keeper service issues or health check failures.

### The Problem

The CommonReportTrigger contract (`0xf8dF17a35c88AbB25e83C92f9D293B4368b9D52D`) determines when strategies and vaults should execute report or tend operations. If a trigger returns `true` but the operation isn't executed for an extended period (>24 hours), it indicates:

- **Keeper service not executing** - The automated keeper may be down or misconfigured
- **Health check failures** - The strategy's health check may be preventing execution
- **Gas prices too high** - Network fees may be making execution unprofitable
- **Configuration issues** - Strategy or vault settings may be preventing execution

### How It Works

For each supported chain (Mainnet, Polygon, Base, Arbitrum, Katana):

1. Fetches all v3 vaults and default-queue strategies from the [Kong API](https://kong.yearn.fi/api/gql)
2. Batch-queries the CommonReportTrigger contract for:
   - `vaultReportTrigger(vault, strategy)` - For all vault/strategy pairs
   - `strategyReportTrigger(strategy)` - For standalone strategies
   - `strategyTendTrigger(strategy)` - For tend operations
3. Stores trigger states with timestamps in a JSON cache file
4. Compares current state with cached state to track how long triggers have been true
5. Alerts when any trigger has been stuck for >24 hours (configurable threshold)

### Data Sources

- **On-chain RPC calls**: Queries CommonReportTrigger contract functions directly
- **Kong API**: Fetches vault and strategy addresses to monitor
- **Cache file**: JSON file (`tks-trigger-cache.json`) tracks trigger states over time

### Alerts

A Telegram alert is sent when stuck triggers are detected, including:
- Chain and number of stuck triggers
- Trigger type (vault report, strategy report, or strategy tend)
- How long the trigger has been stuck
- Vault and strategy addresses with block explorer links
- Possible causes for investigation

Example alert format:
```
⚠️ TKS Trigger Alert
Found 2 trigger(s) stuck for >24 hours

Mainnet (2 triggers)
  • Vault Report: stuck for 25.3 hours
    Vault: 0xbe53a109... (link)
    Strategy: 0x1234abcd... (link)
  • Strategy Report: stuck for 26.1 hours
    Strategy: 0x5678efgh... (link)

🔍 Possible causes:
  • Keeper service not executing
  • Health check failures
  • Gas prices too high
  • Strategy configuration issues
```

### Cache Management

The script maintains a JSON cache file that tracks:
- Whether each trigger is currently true/false
- When the trigger first became true (`first_seen`)
- When the trigger was last checked (`last_checked`)
- The reason returned by the trigger (if available)

Triggers are removed from the cache once they return to `false`, ensuring only active issues are tracked.

### Usage

```bash
uv run yearn/check_shadow_debt.py
```

Optional flags:

- `--chains` (default: `MAINNET,POLYGON,BASE,ARBITRUM,KATANA`) - Comma-separated chain names
- `--min-debt-threshold` (default: `1`) - Minimum debt in tokens to alert on (scaled per vault by decimals)

=======

### Usage

```bash
uv run yearn/check_stuck_triggers.py
```

Optional flags:

- `--threshold-hours` (default: `24.0`) - Minimum hours a trigger must be stuck to alert
- `--chains` (default: `MAINNET,POLYGON,BASE,ARBITRUM,KATANA`) - Comma-separated chain names
- `--cache-file` (default: `tks-trigger-cache.json`) - Path to cache file
- `--include-strategies` - Comma-separated list of standalone strategy addresses to monitor

### Examples

Check all chains with default 24-hour threshold:
```bash
uv run yearn/check_stuck_triggers.py
```

Check only Mainnet with 12-hour threshold:
```bash
uv run yearn/check_stuck_triggers.py --chains MAINNET --threshold-hours 12
```

Monitor specific standalone strategies:
```bash
uv run yearn/check_stuck_triggers.py --include-strategies 0x1234...,0x5678...
```

=======

## Safe Multisig Monitoring

Yearn Safe multisigs are monitored via the shared [Safe monitoring script](../safe/main.py). The script polls the [Safe Queue Service](https://docs.safe.global/core-api/safe-queue-service-overview) for queued transactions and sends Telegram alerts when unexpected pending txs appear. It runs every 20 minutes via the [monitoring runner](../automation/jobs.yaml).

Yearn multisig config lives in [`safe/addresses.py`](../safe/addresses.py) under `YEARN_MULTISIGS`. The same workflow also monitors non-Yearn protocol multisigs (LIDO, AAVE, etc.) configured in `ALL_SAFE_ADDRESSES`.

### How It Works

For each configured Safe on each chain:

1. Fetches unexecuted multisig transactions from the Safe Queue Service API.
2. Filters out already-alerted nonces (cached in `nonces.txt`) and dead slots where `nonce < safe.currentNonce`.
3. For Yearn safes, sends txs from known proposers (`YEARN_PROPOSER_BOTS`) silently and escalates any other proposer to a critical alert. A bot counts when it is the `proposer`, or the delegate in `proposedBy` when `proposedVia` is `DELEGATE` (see the [Safe monitor README](../safe/README.md)).
4. Sends a Telegram alert with Safe URL, target contract, nonce, and an optional AI calldata explanation.

=======

## Timelock Monitoring

Yearn TimelockController contracts are monitored across four chains via the shared [timelock monitoring script](../timelock/README.md). Alerts are routed to the `YEARN` Telegram channel.

### Monitored Addresses

All chains use the same contract address: `0x88ba032be87d5ef1fbe87336b7090767f367bf73`

| Chain | Explorer |
|-------|----------|
| Mainnet | [etherscan.io](https://etherscan.io/address/0x88ba032be87d5ef1fbe87336b7090767f367bf73) |
| Base | [basescan.org](https://basescan.org/address/0x88ba032be87d5ef1fbe87336b7090767f367bf73) |
| Arbitrum | [arbiscan.io](https://arbiscan.io/address/0x88ba032be87d5ef1fbe87336b7090767f367bf73) |
| Katana | [katanascan.com](https://katanascan.com/address/0x88ba032be87d5ef1fbe87336b7090767f367bf73) |

Envio stopped indexing Polygon on December 14, 2026. [Indexer change](https://github.com/yearn/yearn-envio/pull/83)

Separately, `yearn/check_timelock_delay.py` reads `getMinDelay()` on the same chains and sends a HIGH alert when it drops below 7 days. Like the event alerts, it goes to the public Yearn timelock topic (stored as `yearn`) and is mirrored to the internal chat (`TELEGRAM_CHAT_ID_YEARN_TIMELOCK_INTERNAL`, stored as `YEARN_TIMELOCK_INTERNAL`).

=======

## Indexer Freshness

The script `yearn/check_indexer_freshness.py` watches the [Envio indexer](https://github.com/yearn/yearn-envio) that feeds the large-flows, timelock and 3jane borrower monitors. It runs hourly, first in the [hourly profile](../../automation/jobs.yaml).

An indexer stall is invisible to the monitors that depend on it: GraphQL keeps answering, it just stops returning new rows, so an outage looks exactly like a quiet hour. This check makes the silence loud.

### How It Works

1. Queries `chain_metadata` at `ENVIO_GRAPHQL_URL` for each chain's `latest_processed_block`.
2. Fetches that block's timestamp via `ChainManager` and compares it to wall-clock time.
3. Alerts when a chain's newest indexed block is older than `--max-lag-minutes` (default `60`), or when an expected chain reports no sync state at all.

Step 2 is what makes the check trustworthy. Envio parks `chain_metadata.block_height` at the last processed block once a chain looks caught up, so a stalled indexer keeps reporting itself as zero blocks behind.

Step 3 covers the inverse trap: an empty result set is not good news. If a chain drops out of the indexer's config, or comes back from a restart with no processed block, it simply stops appearing in `chain_metadata` — and a check that only looks at what it was given would report every remaining chain fresh while that chain's monitors sit blind. `EXPECTED_CHAINS` is therefore the authority on what must be present, and anything absent from it alerts.

`EXPECTED_CHAINS` lists the chains whose indexed events feed monitors here (Mainnet, Base, Arbitrum, and Katana). It is deliberately spelled out rather than derived from the `Chain` enum, so adding an enum member for an unrelated protocol doesn't start alerting that the indexer is missing a chain it was never asked to index — **add a chain here when its events start feeding a monitor.** The freshness check logs and skips any other chains the indexer reports.

A chain whose block timestamp cannot be resolved has **unknown** lag, which is neither fresh nor stale: a broken provider is not a stale indexer, but it is not proof of a healthy one either. The raw `eth_getBlockByNumber` response is validated, so an RPC error, a `null` block (a provider that has not seen the block yet) or a malformed body produces a specific diagnostic rather than a generic exception. Those response-level failures are retried up to 3 times, moving to the next configured `PROVIDER_URL_<CHAIN>_<n>` between attempts; transport failures are not retried again because `make_request` has already cycled every provider. Provider URLs usually carry the API key, so logs reduce them to their host and alerts name only the exception type for a transport failure, leaving the per-provider detail in the logs. The other chains are checked regardless.

### Alerts

This monitor only ever reports Envio indexer problems, so all of its alerts go to the Envio chat (`TELEGRAM_CHAT_ID_ENVIO`) labelled `[yearn]`, alongside the other indexer failures (large flows, timelock). Every other yearn monitor's operational error still goes to the errors channel. If `TELEGRAM_CHAT_ID_ENVIO` is unset these fall back to the errors channel, and from there to the protocol's own chat. They are stored in alert history under the `yearn-internal` protocol key, so they do not appear on the public Yearn monitoring page.

- **Stale or missing chains** — one message listing every lagging chain with its lag and last indexed block, plus every expected chain the indexer reported no sync state for.
- **Indexer unavailable** — the GraphQL endpoint is unset, unreachable, returned errors, or reported no chains. Sent on every run for as long as it lasts, and — unlike the other Envio messages, which are silent — with a notification, since every Envio-backed monitor is blind until it recovers.
- **Lag unknown** — a chain's lag could not be measured for `--unknown-alert-after-runs` (default `2`) consecutive runs, i.e. about an hour of blind coverage. Lists each chain's streak, last indexed block and the redacted reason. A single failed run (a provider blip) is only logged, and a measured run resets the streak.
- **Recovered** — sent once when a previously alerting chain catches up.
- **Measurable again** — sent once when a chain that alerted as unknown has a measurable lag again, with that lag.

A re-sync can run for days, so each chain alerts on the way into trouble and then at most once per `--alert-cooldown-hours` (default `6`) instead of every hourly run. The cooldown is tracked per chain, so one lagging chain never suppresses another's first alert, and applies separately to stale/missing and unknown-lag alerts. The last-alert timestamp is cached under `YEARN_INDEXER_STALE_ALERT_<chain_id>`; the unknown streak and last unknown alert under `YEARN_INDEXER_UNKNOWN_RUNS_<chain_id>` and `YEARN_INDEXER_UNKNOWN_ALERT_<chain_id>`. An unmeasurable run leaves the stale state alone: a stale chain whose lag becomes unknown has not caught up, so it gets no recovery note until a measured run shows it fresh.

### Usage

```bash
uv run protocols/yearn/check_indexer_freshness.py
```

Optional flags (each also settable via env):

- `--max-lag-minutes` (default `60`, env `INDEXER_MAX_LAG_MINUTES`)
- `--alert-cooldown-hours` (default `6`, env `INDEXER_ALERT_COOLDOWN_HOURS`)
- `--unknown-alert-after-runs` (default `2`, env `INDEXER_UNKNOWN_ALERT_AFTER_RUNS`)
