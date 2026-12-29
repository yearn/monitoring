# Morpho Monitoring

## Governance

For roles on Morpho vaults, refer to the following [document](https://github.com/morpho-org/metamorpho/blob/main/README.md).

Morpho governance monitoring is defined in the [Python script](./governance.py) that is executed daily via the [monitoring runner](../automation/jobs.yaml) because minimum timelock is 3 days to get vaults whitelisted, and 1 day is mimimum value in the contract.

The script checks if there are any new values pending in the timelock for a given vault. It detects the following changes:

- Decreasing the timelock (increases apply instantly, so only decreases are ever pending), minimal value is 1 day. The HIGH alert shows the current → new value and when it becomes executable.
- Changing guardian address.
- Changing supply caps, only to higher value than the current one, for both supply and withdraw markets.
- Removing of a market from the vault (`submitMarketRemoval`). Once `removableAt` passes, `updateWithdrawQueue` can drop the market **even if the vault still supplies it**, writing that supply off. The monitor reads the vault's Morpho Blue position in the market:
  - any non-zero supply → **HIGH** potential-loss alert with the amount at risk and its share of `totalAssets` (omitted if `totalAssets()` reverts, e.g. on a broken IRM — the check itself still runs), re-alerted once within 24h of `removableAt`. A removal first seen on an empty market escalates to this alert as soon as the vault supplies it;
  - no supply → MEDIUM (routine cleanup).

### How to Add a New Vault

Add a `VaultConfig` to `VAULTS_V1_BY_CHAIN` in [config.py](./config.py). Every configured V1 vault receives both market and governance monitoring. `governance.py` iterates every chain in that mapping, so a new chain needs no script change; a failed check, vault, or chain is logged and everything else is still checked before the run fails. Markets that only have a pending cap are found through the Morpho API; if that read fails, the caps and removals of the vault's queued markets, its timelock, and its guardian are still checked on-chain.

Monitored chains: Mainnet, Base, Katana, HyperEVM, and Robinhood Chain (V2 only). HyperEVM uses `PROVIDER_URL_HYPEREVM` when set; if no `PROVIDER_URL_HYPEREVM*` variable exists it falls back to the public `https://rpc.hyperliquid.xyz/evm` (`PUBLIC_RPC_URLS` in [utils/chains.py](../../utils/chains.py)). Robinhood Chain likewise falls back to its official `https://rpc.mainnet.chain.robinhood.com`, used by the V2 oracle price and adapter timelock reads. RPC requests time out after 60 seconds so a stalled public endpoint cannot hang the daily profile.

## Vaults & Markets

Morpho Vaults consist of multiple markets, each defining key parameters such as LTV, interest rate models, and oracle data.

Market monitoring is configured through [config.py](./config.py), while shared market and liquidity policy lives in [risk.py](./risk.py). Vaults with TVL below `MIN_VAULT_ASSETS_USD` ($10k) are skipped. The script fetches all markets for each vault from the [Morpho Read API](#morpho-read-api) and checks the following metrics:

- **Bad Debt Ratio:** If the bad debt ratio exceeds 0.5% of total borrowed assets, a Telegram message is sent.
- **Vault Risk Level:** If the computed risk level of a vault exceeds its maximum threshold, a Telegram message is sent.
- **Market Allocation Ratio:** If any market's allocation ratio exceeds its risk-adjusted threshold, a Telegram message is sent.

Additional insights on Morpho vault risks are available at [Llama Risk blog](https://www.llamarisk.com/research/morpho-vaults-risk-disclaimer).

### Risk Levels

The overall risk level of a Morpho Vault is determined by the risk levels of its markets. Markets and thresholds are defined in [risk.py](./risk.py); vault scores are defined in [config.py](./config.py). Both are mutable operating configuration and are intentionally not fixed by tests. Level 1 represents the safest configuration.

### Oracle validation

When adding or checking market rows in [risk.py](./risk.py), use [morpho-oracle-validation.md](./morpho-oracle-validation.md): resolve the market's oracle address via the Morpho Read API, validate feeds on-chain (typically `MorphoChainlinkOracleV2` getters and `description()`), then classify feeds (Chainlink, RedStone, Chronicle, API3, or unknown) using on-chain hints plus official listings — [Chainlink](https://docs.chain.link/data-feeds/price-feeds/addresses) / [data.chain.link](https://data.chain.link), [RedStone](https://docs.redstone.finance/), [Chronicle Oracles](https://chroniclelabs.org/dashboard/oracles), [Api3 Market](https://market.api3.org/) (see §4 in that doc).

### How to Add a New Vault

To monitor a new Morpho vault, add a `VaultConfig` to `VAULTS_V1_BY_CHAIN` or `VAULTS_V2_BY_CHAIN` in [config.py](./config.py). This is the single source used by market and governance monitoring.

**For YV Collateral Vaults:** Set `collateral_asset` on each V1 or V2 `VaultConfig` used by the Yearn strategy. Vaults with the same underlying asset are grouped automatically for combined liquidity monitoring.

### Bad Debt

The API does not report bad debt, so [`_positions.py`](./_positions.py) calculates it for both vault generations from every borrower's debt and collateral, at the price the market's oracle returns on-chain now:

```math
\text{Bad debt} = \sum_{\text{borrowers}} \max\left(0,\ \text{borrow} - \frac{\text{collateral} \times \text{price()}}{10^{36}}\right)
```

An alert is sent when it exceeds 0.5% of the market's borrowed assets (`BAD_DEBT_RATIO`). The check runs hourly.

- **Oracle prices only.** Collateral is worth what the oracle says. A depeg that the oracle does not reflect does not show up as bad debt.
- **Early stop.** Positions come largest first. Reading stops once the bad debt found plus all debt not read yet cannot exceed 0.5%. When the threshold is crossed every position is read, so an alert shows the full amount. If a read fails after that, the alert still goes out with what was found, as "at least".
- **Dust.** Markets where the vault's own position is below `MIN_BAD_DEBT_POSITION_USD` ($100) are skipped for bad debt only; their allocation and risk are still checked.
- **Unknown is not zero.** An oracle that reverts, positions that do not add up to the market's debt, or a failed request is recorded for that market, and the run fails after the other checks.

### Liquidity

The standard check alerts when immediately withdrawable vault liquidity falls below a share of vault assets set in [risk.py](./risk.py): 2% for both V1 (`LIQUIDITY_THRESHOLD`) and V2 (`V2_LIQUIDITY_THRESHOLD`).

**V2 liquidity adapter check.** A Vault V2 serves withdrawals only from idle assets plus its single **liquidity adapter**: `withdraw` deallocates from the adapter's market (`liquidityData`), not from every allocation. `markets_v2.py` therefore:

1. Fetches the vault's active `liquidity_adapter` and its market (`liquidity_data`).
2. Takes the vault's position in that market from the adapter's positions and caps it by the market's free cash: `idle + min(adapter supply, market cash)`.
3. Alerts when that is below 2% of vault total assets.

This applies to every monitored V2 vault, including YV-collateral strategy vaults (which additionally get the coverage check below). Alerts show the idle/adapter split, the adapter, and the liquidity market's vault supply, cash and utilization. A vault with no liquidity adapter can only pay out idle assets. An adapter whose market or positions cannot be resolved fails the run instead of being treated as zero liquidity.

V1 YV-collateral strategy vaults use the market-aware coverage check below instead of the standard percentage threshold.

#### YV Collateral Vault Liquidity Monitoring

For vaults that are used as collateral in Yearn v3 strategies (YV collateral vaults), the system implements market-aware unwind liquidity monitoring. It compares the collateral a price shock would put at risk with the amount Morpho can redeem from the Yearn collateral vault right now.

**Configuration:** YV collateral strategy vaults set `collateral_asset` in [config.py](./config.py). Keep both generations configured while liquidity migrates from V1 to V2. Watched direct YV-collateral markets are defined in `YV_COLLATERAL_MARKETS_BY_ASSET` in the same file, and the Morpho Blue contract that holds the collateral in `MORPHO_BLUE_BY_CHAIN`.

Each watched collateral asset must have at least one configured V1 or V2 strategy vault on the same chain. When removing the last vault for an asset, also remove its direct collateral market entries. Katana unwind coverage currently watches USDC, USDT, and WETH; WBTC was removed with its strategy vaults.

**Thresholds:**

- **Regular vaults:** `LIQUIDITY_THRESHOLD` (V1, 2%) and `V2_LIQUIDITY_THRESHOLD` (V2, 2%; also applied to YV-collateral V2 vaults) in [risk.py](./risk.py).
- **YV collateral vaults:** Require enough redeemable collateral to cover collateral at risk in direct YV-collateral Morpho markets, plus a liquidation buffer (`YV_COLLATERAL_*` constants in [markets.py](./markets.py)). The requirement is capped at the market's total collateral. Price shock is selected from market LLTV: 2% for LLTV >= 86%, 15% for LLTV <= 77%, otherwise 10%.

**Logic:** For each Yearn collateral vault (e.g., `yvvbETH` on Katana), the system:

1. Queries configured direct Yearn vault collateral markets such as `yvvbUSDC/vbUSDT` independently of vault allocations, so a v1 allocation removal cannot disable the check
2. Reads every borrow position and the market's oracle price, and sums the collateral of positions that would exceed the LLTV after the configured adverse price shock, per collateral vault
3. Reads `maxRedeem(Morpho Blue)` on the collateral vault, which counts the vault's own idle plus what its strategies can release, and values the shares at the market's oracle price
4. Sends alerts only if redeemable collateral is below total collateral at risk plus buffer

**Fallback:** if the on-chain read fails, the check uses the combined withdrawable liquidity of the configured v1 and v2 strategy vaults with the same underlying asset, and the alert says so. This misses the collateral vault's own idle and other strategies, so it can understate liquidity. Shared Morpho market liquidity is capped once per market. A V1 vault counts only allocations in its withdrawal queue. A V2 vault counts idle assets plus its liquidity adapter, not force-deallocatable liquidity. If any of these vaults cannot be read the check fails instead of alerting on a partial sum.

**Routing:** unwind liquidity alerts go to the internal curation chat (`TELEGRAM_CHAT_ID_CURATION`), not the public morpho group — the fix is a curation decision (rebalance the vaults, adjust market caps). If that chat id is unset they fall back to the morpho group. Every other morpho alert is unaffected.

This approach alerts on liquidation coverage risk instead of low liquidity as a percentage of all assets, which avoids noise when a vault group is highly utilized but still has enough liquidity to unwind risky positions.

### Vault Risk Level

The total risk level of a vault is computed as the weighted sum of the risk levels of its individual market allocations:

```math
\text{Total Risk Level} = \sum_{i=1}^{n} (\text{Market Risk Level}_i \times \text{Allocation}_i)
```

Where:

- **Market Risk Level:** A value between 1 and 5, with 1 representing the lowest risk. This value acts as a multiplier (e.g., a market with risk level 1 contributes a multiplier of 1, level 2 contributes 2, etc.).
- **Allocation:** The percentage of the vault's assets allocated to that market.
- **Total Risk Level:** The sum of the weighted risks across all markets.

This computed risk level is compared against the mutable `MAX_RISK_THRESHOLDS` configuration in [risk.py](./risk.py).

The current maximum total-risk thresholds are:

- **Risk Level 1:** 1.30
- **Risk Level 2:** 2.30
- **Risk Level 3:** 3.50
- **Risk Level 4:** 4.60
- **Risk Level 5:** 5.00

For example, a Risk Level 2 vault alerts when its weighted total risk exceeds 2.30. These values are a snapshot for readability; [risk.py](./risk.py) remains the source of truth and may be updated as risk assessments change.

The Risk Level 1 ceiling of 1.30 applies to both V1 and V2 vaults. It allows 70% in Risk Level 1 markets plus 30% in Risk Level 2 markets (`0.70 × 1 + 0.30 × 2 = 1.30`). Per-market allocation limits still apply independently. Multiple markets can each stay within their allocation limit while their combined weighted risk exceeds the vault ceiling.

If a vault's total risk level exceeds its threshold, an alert is triggered via a Telegram message.

### Market Allocation Ratio

The system monitors each market's allocation within a vault to ensure it does not exceed its risk-adjusted threshold. Each market has a maximum allocation threshold based on its inherent risk tier and the vault's overall risk level.

The mutable base allocation limits and vault-level adjustment are defined by `ALLOCATION_TIERS` and `get_market_allocation_threshold` in [risk.py](./risk.py). Higher-risk vault configurations can accept more exposure to a given market tier.

The current base limits are:

- **Risk Level 1 market:** 101% configured, effectively allowing a full allocation
- **Risk Level 2 market:** 30%
- **Risk Level 3 market:** 10%
- **Risk Level 4 market:** 5%
- **Risk Level 5 or unknown market:** 1%

The vault risk level reduces the market tier used to select the limit by one step for each level above Risk Level 1, with a floor of Risk Level 1. For example:

- A Risk Level 1 vault may allocate up to 30% to a Risk Level 2 market.
- A Risk Level 2 vault may allocate fully to a Risk Level 2 market because its adjusted market tier is Risk Level 1.
- A Risk Level 2 vault may allocate up to 10% to a Risk Level 4 market.
- A Risk Level 3 vault may allocate up to 30% to a Risk Level 4 market.

Allocation ratios are capped at 100% by the monitor, so the configured 101% Risk Level 1 limit acts as a full-allocation allowance. As with the total-risk thresholds, [risk.py](./risk.py) is the source of truth for these mutable values.

The system monitors the allocation ratio for each market hourly:

```math
\text{Allocation\_ratio} = \frac{\text{Market Supply USD}}{\text{Total Vault Assets USD}}
```

If any market's allocation exceeds its adjusted threshold, an alert is triggered with a corresponding Telegram message. This mechanism ensures that vaults maintain proper diversification and are not overly concentrated in higher-risk markets.

## Vault V2 Monitoring

Morpho's [Vault V2](https://github.com/morpho-org/vault-v2) replaces the v1 single-vault timelock with a **per-function timelock** keyed by arbitrary calldata, plus a richer adapter system. Yearn-curated v2 vaults are monitored separately:

- [`governance_v2.py`](./governance_v2.py) — daily, pulls vault roles, adapters, and pending submission hashes from the Morpho Read API. It recovers the original calldata from the vault's `Submit` logs in batched transaction receipts and checks `executableAt(data)` on-chain before diffing. If that RPC read fails, the vault's pending-operation diff is skipped so cached operations are not reported as resolved, the other diffs still run, and the job then fails. Alerts on new, executed, or revoked operations and changes to owners, curators, sentinels, allocators, and adapters. A role or list that cannot be read is left out of the diff with its cached value kept, and pending operations are not diffed while adapter assets are unknown (the API returned none and `realAssets()` failed on-chain), because removing a funded adapter would look routine.
- [`markets_v2.py`](./markets_v2.py) — hourly: loads TVL, idle assets, the liquidity adapter, and adapter positions of every configured vault, then the configuration, state, and [bad debt](#bad-debt) of each market once per run. Applies the shared [risk.py](./risk.py) policy using each position's accrued supply (`expected_supply_assets`), and checks withdrawable liquidity (idle plus the vault's position in the liquidity adapter's market, capped by market cash) against the 2% V2 threshold for every vault, including YV-collateral ones, which `markets.py` also covers with the combined collateral-at-risk check. A `midnight` adapter lends at a fixed rate outside Morpho Blue, so it has no Blue market. Its credit (`real_assets`) is split by market family, using the vault's allocation of each family cap as the weight, and each family is scored with the tier of the variable-rate market that has the same loan token and collateral (`MIDNIGHT_REFERENCE_MARKETS` in [risk.py](./risk.py)): cbBTC credit has the tier of the cbBTC market. A family with several collaterals takes its riskiest one, the loan token as collateral adds no risk, and a collateral without a reference market is tier 5. The credit counts in the allocation and total-risk alerts, is shown as locked in the low-liquidity alert, and never counts as withdrawable. A Midnight adapter the API cannot value, or one whose family caps are missing, fails the vault's checks. A collateral the API cannot name is shown by its full address, and does not fail them. Any other adapter that is not `morpho_market_v1` or `morpho_market_v1_v2` fails them too. **Midnight bad debt:** for every vault with a Midnight adapter, the job also checks the unmatured Midnight markets with credit in each family the vault can buy (both its absolute and relative cap above zero), whether or not the vault holds credit there, plus any market the adapter holds credit in, matured or not and with or without a family cap ([_midnight.py](./_midnight.py)). Bad debt is the debt a borrower's collaterals do not cover at their oracles' on-chain `price()`, plus the share of credit Midnight has already written off (the market's loss factor), both as a share of the market's outstanding credit. Above 0.5% the alert is HIGH when the vault holds credit in that market or family and MEDIUM otherwise. A market with credit for which the API returns no positions fails the run. Credit is matched to a family by its cap id, since families that differ only in LLTV, RCF threshold or gates share a name; credit that no family accounts for also makes the alert HIGH. Borrowers are read largest debt first, and reading stops once the threshold cannot be reached. Each request that finds the markets (the market list of a loan token, an adapter's positions, a held market) fails on its own: it is reported at the end of the run, and the markets the other requests found are still checked. An alert that Telegram does not accept does not stop the vault's other checks: the remaining alerts still go out, and the vault is then reported as failed so the run's crash notice names the undelivered alert.
- [`adapter_timelocks_v2.py`](./adapter_timelocks_v2.py) — run by `governance_v2.py`, reads each `MorphoMarketV1AdapterV2`'s own timelock on-chain with batched `eth_call`s (no `eth_getLogs`), since the Morpho API has no adapter-level timelock data. A pending `burnShares(marketId)` writes off the adapter's supply in that market (the V2 analogue of a V1 market removal): `executableAt(burnShares(marketId))` is read for every held market → HIGH with the amount at risk (stored shares at Morpho Blue market totals, never the IRM, which may revert); a burn on a market with no shares is LOW. The adapter drops a market from `marketIds` once the vault's allocation to it is zero while a queued burn stays pending, so a burn seen pending keeps being read until `executableAt` is zero again; only then is it noted as resolved. The adapter keeps no record of an executed burn, so the note says what is certain: revoked when it ended before `executableAt`, otherwise revoked or executed according to whether the adapter still holds shares, with the other possibility named. A drop in `timelock(burnShares)` → MEDIUM. A failed RPC read still lets the snapshot diff run, then fails the job.
  - **TODO:** a burn submitted with non-canonical calldata (canonical + trailing bytes; Solidity ignores them, but `executableAt` is keyed by the exact bytes) is not detected. It needs the adapter's `Submit` events, which the Morpho API does not expose.
- [`midnight_adapter_timelocks_v2.py`](./midnight_adapter_timelocks_v2.py) — run by `governance_v2.py` for every `midnight` adapter, with batched `eth_call`s only. `forceRemove(marketId)` drops a market from the adapter's valuation for good, so the vault writes its credit off; `setForceSellable(marketId)` lets the credit be sold at a loss at once, down to `minNetForceSellPrice`. `executableAt` of both is read for every market the adapter holds → HIGH with the stored credit at risk and a reminder near the deadline; a call on a market with no credit is LOW. The adapter drops a market from `marketIds` once its credit is zero while a queued call stays pending, so a call seen pending keeps being read until `executableAt` is zero again; only then is it noted as executed or revoked, told apart by the market's `forceRemoved` / `forceSellable` flag. A drop in the timelock of either, or of a function that loosens one of the adapter's limits → MEDIUM. The limits are compared with the last run, and a loosened one → MEDIUM, after it executed: a higher `maxTtm`, `maxMarkets`, `maxNetSellRate` or `shortfallAllowance`, or a lower `minNetBuyRate`. The last three guard the allocator's trades: loosening them lets the adapter buy at a lower rate, or sell credit below its amortized value, which costs the vault future interest. A pending change is not detected, because its argument is a free number and `executableAt` is keyed by the exact calldata; that needs the adapter's `Submit` events, which no indexer provides yet. A failed RPC read still lets the snapshot diff run, then fails the job.
- [`v2_decoders.py`](./v2_decoders.py) — selector→signature map and decoders for every v2 timelocked function (and the `idData` tag prefixes used by `increaseAbsoluteCap`/`increaseRelativeCap`: adapter, collateral token and market, plus a Midnight adapter's duration and market family caps). Absolute caps are denominated in the *vault's* asset whatever id they are keyed by, so the decoder takes the vault's asset decimals/symbol; `type(uint128).max` renders as `unlimited`.

### Potential vault loss alerts

Operations that can write off vault funds are **HIGH** for any non-zero amount, sent as their own message prefixed `🚨 POTENTIAL VAULT LOSS` (never bundled into the grouped diff), and re-alerted once when within 24 hours of execution. The loss alert is tracked separately from the "pending operation seen" cursor, so an operation first seen with nothing at risk escalates as soon as funds arrive instead of waiting for the reminder:

| Vault | Operation | Condition |
|---|---|---|
| V1 | `submitMarketRemoval` | the vault still supplies the market |
| V2 | `removeAdapter(adapter)` | the adapter holds assets (`totalAssets` is the sum of adapter `realAssets`) |
| V2 | `decreaseTimelock(removeAdapter, …)` | any adapter holds assets |
| V2 adapter | `burnShares(marketId)` | the adapter holds assets in the market |

Other pending V2 operations, including other timelock decreases and `abdicate`, stay MEDIUM. Pending V2 operations can be cancelled by the curator or a sentinel with `revoke(data)`; V1 removals by the curator or guardian with `revokePendingMarketRemoval`.

### Grouped alerts

Both governance monitors buffer their findings per vault in [`_alerts.py`](./_alerts.py) and send them as **one Telegram message per vault** — one header naming the vault and chain, one severity (the highest of the group), sections separated by `---`. A vault with several simultaneous changes no longer produces a burst of near-identical messages. Groups too long for a single message split into numbered `(i/N)` parts rather than being truncated, and the cache cursors that record "we alerted on this" are committed only after the send succeeds, so a Telegram failure is retried on the next run instead of being lost.

### Vault list

Monitored V1 and V2 vaults live in [`config.py`](./config.py) as typed `VaultConfig` rows. The V2 list is sourced from [Yearn's curator page on Morpho](https://app.morpho.org/curator/yearn?v2=true) and remains explicit so a third party using a similar name is not monitored automatically.

To add a new v2 vault, append a row to the chain's list and pick a risk tier (1–5).

A V2 vault that allocates only through a `MetaMorpho` adapter into a V1 vault (e.g. OUSD V2 on HyperEVM) sets `monitor_markets=False`: `governance_v2.py` still watches it, while `markets_v2.py` skips it because the wrapped V1 vault must be in `VAULTS_V1_BY_CHAIN`, where its markets are checked.

V2 monitoring reads market oracles, pending submissions, and adapter timelocks on-chain, so a new chain needs a `Chain` entry with its explorer URL in [utils/chains.py](../../utils/chains.py), an RPC (`PROVIDER_URL_*` or a public default), and, if Morpho's URL slug differs from the enum name (e.g. `robinhood-chain`), a case in `get_chain_name` in [_shared.py](./_shared.py).

### Cache

Both scripts share `MORPHO_FILENAME` (default `cache-id.txt`). New key types added by v2:

| Key suffix | Segment | Value | Meaning |
| --- | --- | --- | --- |
| `v2_pending` | `keccak(data)` | `validAt` ts, `-1`, or `0` | Pending timelock operation: pending / executed / revoked |
| `v2_pending_function` | `keccak(data)` | function name | Human-readable operation name used when a pending operation later executes or is revoked |
| `v2_pending_index` | `pending_keys` | comma-joined `keccak(data)` | Reverse index used to detect operations that are no longer pending |
| `v2_role` | `owner` / `curator` | lowercase address | Last-known instant-role address |
| `v2_set` | `sentinels` / `allocators` / `adapters` | comma-joined lowercase addresses | Last-known role set |

### Continuous governance event stream (pilot)

[`governance_stream.py`](./governance_stream.py) defines the `morpho` stream of the continuous event subscriber ([#447](https://github.com/yearn/monitoring/issues/447), part of [#437](https://github.com/yearn/monitoring/issues/437)). It reads `MorphoGovernanceEvent` for the vaults in [`config.py`](./config.py). The live rules cover V1 `SubmitCap`, `SubmitMarketRemoval`, and `SubmitTimelock`, plus V2 `Submit`, `Accept`, `SetOwner`, `SetCurator`, `AddAdapter`, and `RemoveAdapter`. Adapter-internal timelocks such as `burnShares` stay with the daily jobs. [Indexer repository](https://github.com/yearn/yearn-envio) · [Governance indexing PR](https://github.com/yearn/yearn-envio/pull/71)

It runs in the timelock subscriber's process with `EVENT_SUBSCRIBER_STREAMS=timelock,morpho` and uses the same WebSocket + HTTP reconciliation, per-chain checkpoints, reorg tracking, health, and report (see the [timelock README](../timelock/README.md#continuous-subscriber-pilot)); its inbox is `$CACHE_DIR/morpho_subscriber.db`. The live consumer routes alerts according to `MORPHO_LIVE_DELIVERY`. The daily `governance.py` and `governance_v2.py` jobs continue to send to the Morpho channel. With notices enabled, each new event is posted to the internal errors chat as `[morpho-subscriber]` with the vault, its generation, the sender, and the ABI-named arguments. Comparing with the daily snapshots is [#449](https://github.com/yearn/monitoring/issues/449).

#### Live decisions ([#448](https://github.com/yearn/monitoring/issues/448))

[`live_governance.py`](./live_governance.py) runs inside the `morpho` stream's worker and decides, for every newly indexed event, what the daily jobs would alert. The indexer has no V1 revoke/accept events and no V2 `Revoke`, so an event is only a trigger: [`live_rules.py`](./live_rules.py) reads the vault's current state on-chain, at a block at or after the event (an RPC node behind the event is retried), and runs the daily jobs' own checks on it:

| Event | Check (same function as the daily job) |
|---|---|
| V1 `SubmitCap`, `SubmitMarketRemoval` | that market's pending cap and removal checks, including the potential-loss alert |
| V1 `SubmitTimelock` | the timelock (and guardian) check |
| V2 `Submit` | `executableAt(data)` must still be set, then the pending-operation diff (loss alerts, grouping of new submissions) |
| V2 `SetOwner`, `SetCurator` | the owner/curator diff |
| V2 `AddAdapter`, `RemoveAdapter` | the adapter set diff |
| V2 `Accept` | none: executed/revoked notes stay with the daily job |

So content, severity, per-vault grouping, and dedup match the daily jobs, and an operation revoked or executed before the read is no longer pending and is not alerted. The checks read the daily jobs' cache (an operation they already alerted is not alerted again) but write it only in `production` mode, so in the other modes the daily jobs keep alerting exactly as before. That cache is the daily profile's namespace (`MORPHO_FILENAME` from `automation/jobs.yaml`, applied by [`daily_governance_cache.py`](./daily_governance_cache.py) before `utils.cache` loads); the subscriber refuses to start the Morpho consumer if it resolved another one. An adapter whose `realAssets()` cannot be read fails the evaluation and is retried, never treated as empty.

Decisions and alert requests are stored durably next to the inbox (`morpho_live_decisions`, `morpho_live_alerts` in `morpho_subscriber.db`, see [`live_store.py`](./live_store.py)), one decision per event revision: a restart resumes undecided events, and a reorg that rewrites an event re-evaluates it. Events from blocks before the consumer's first run on the inbox (`live_baseline_at`) are recorded as `historical` and never evaluated. A failing vault retries with capped backoff, and is left out of the batch meanwhile so it cannot crowd out other vaults.

`MORPHO_LIVE_DELIVERY` picks the delivery mode:

- `shadow` (default): each request is posted to the internal errors chat as `[morpho-live-shadow]`, as plain text split to Telegram's limit, in order, retrying a failed or skipped send (e.g. a missing bot token) until Telegram accepts it. A request whose source events a reorg removed or rewrote before delivery is `invalidated` instead. Shadow requires the errors chat (`TELEGRAM_TOPIC_ID_ERRORS` or `TELEGRAM_CHAT_ID_ERRORS`) and falls back to `observe` without it, so its output never reaches the Morpho group.
- `observe`: requests are recorded as `observed`; nothing is sent.
- `production`: alerts go to the Morpho channel, like the daily jobs. Per vault, under a `governance_lock` that the daily `governance.py` / `governance_v2.py` jobs also take, the consumer evaluates, sends every message, and only then commits the daily jobs' cache writes. So each change is alerted once, by whichever path sees it first, and the daily jobs keep catching anything the live path missed (indexer gaps, outages) plus resolutions and guardian, sentinel, and allocator changes, which are daily-only by design. A failed send, or one Telegram skips for missing credentials, commits nothing and leaves the events undecided; they are re-evaluated and re-sent on retry (a duplicate beats a missed alert, as in the daily jobs). If a reorg removes an event behind a sent message, the consumer sends one LOW correction for the affected message. The consumer checks whether the same transaction still emits the same event after the reorg.

Switch to `production` only after a shadow period matched the daily alerts ([#450](https://github.com/yearn/monitoring/issues/450)). The lock is a file in `CACHE_DIR` (`morpho_governance_<vault>.lock`), so both processes must share it, as the `monitoring` and `monitoring-timelock-subscriber` units do. `event_subscriber.py --streams morpho report` adds a live-decision summary (outcomes, block-to-decision, decision-to-Telegram, and block-to-Telegram delays, request statuses); `health` also fails when events stay undecided or shadow alerts stay undelivered for more than 10 minutes.

### Daily vs live audit

The live path re-reads on-chain state rather than rebuilding it from events, so [`live_audit.py`](./live_audit.py) compares outcomes ([#449](https://github.com/yearn/monitoring/issues/449)). Each daily alert that implies a specific indexed event (matched on its market id, calldata, new role holder, or adapter) is recorded in `morpho_live_audit` and settled as:

- `matched`: the live path alerted that event, or evaluated it after the daily job had alerted it.
- `divergent`: reconciliation passed the block the daily job read with no such event, or the live path had already decided not to alert it. Reported to the internal errors chat as `[morpho-live-audit]`, in `report`, and by `health` for seven days.
- `waiting`: the indexer has not reached that block or the event is undecided, so lag never counts as agreement. `health` fails after 24 hours.
- `out_of_window`: the event predates, or may predate, the stream following its vault, so the inbox cannot be expected to hold it.

A pending V2 operation can be reported long after its submission, so its finding stores the submission block's time (`submitted_at`, one batched block read per vault with new submissions). It is `out_of_window` only when submitted before the vault's coverage started; otherwise its event is looked up from the submission on, however old. Other findings (V1 submissions, role and adapter changes, and submissions whose block could not be read) carry no such time: their event must lie within three days of the finding, and findings in the first three days of the vault's coverage are `out_of_window`.

Coverage is recorded per vault when the consumer starts: from the consumer's first run for the vaults followed when it was introduced, and from the next start for a vault added to `config.py` later, because reconciliation does not read a new vault's history. A finding for a vault the running subscriber does not follow yet waits for its restart, and is `divergent` after 24 hours. When a vault leaves `config.py`, the restarted consumer first settles its open findings against the inbox and closes the rest as `out_of_window`.

Reminders, resolutions, escalations of an operation already seen, and guardian, sentinel, and allocator changes have no event to expect and are not audited. A daily job only records findings when the stream's inbox exists, and a failure to record never affects the job.

Before enabling the stream, run the deployment preflight against the monitoring host's configured Envio endpoint. The first reconciliation starts at each chain's indexed head, so historical events are skipped. [Deployment runbook](../../deploy/runbook.md#enabling-the-morpho-governance-stream)

### Limitations

`MorphoMarketV1AdapterV2` has its own internal timelock system (`setSkimRecipient`, `burnShares`, `increaseTimelock`, etc.). The Morpho API does **not** expose adapter-internal pending operations, and replaying `Submit` events on each adapter would reintroduce the RPC cost we're explicitly avoiding. Phase-2 candidate.

### How to run locally

```bash
# Hourly (allocation + risk)
python protocols/morpho/markets_v2.py
# Daily (timelocks + role changes)
python protocols/morpho/governance_v2.py
```

Set `MORPHO_FILENAME=/tmp/morpho-cache.txt` to use an isolated cache while testing.

## Morpho Read API

All monitors read [`https://api.morpho.org`](https://docs.morpho.org/api/) through [`_read_api.py`](./_read_api.py). It replaces the GraphQL API, which Morpho shuts down on January 31, 2027 ([#537](https://github.com/yearn/monitoring/issues/537), [API changelog](https://docs.morpho.org/developers/api/changelog/)).

| Module | Reads |
|---|---|
| [`_read_api.py`](./_read_api.py) | Requests, pagination, retries, and the rate-limit guard |
| [`_parallel.py`](./_parallel.py) | Parallel reads for the scheduled jobs |
| [`_market_data.py`](./_market_data.py) | Tokens, prices, market configuration and state |
| [`_vault_data.py`](./_vault_data.py) | V1 and V2 vault state, allocations, and adapters |
| [`_positions.py`](./_positions.py) | Borrow positions and oracle prices: bad debt and collateral at risk |

**Rate limit.** Morpho allows 750 requests per minute per IP, and blocks an IP for 7 days above 834 requests in 10 minutes. The two hourly jobs run back to back from one IP and used about 265 requests together in December 2026 (149 for `markets.py`, 115 for `markets_v2.py`); the daily jobs need about 100. Each process stops at 350 requests per 10 minutes. A 429 is never retried: all further requests are withheld until `Retry-After` has passed, and the run fails. Each job logs its request count, so check it when adding vaults or markets.

**Parallel reads.** The limits count requests, not connections, so [`_parallel.py`](./_parallel.py) sends up to 8 API reads at once, over connections that stay open, and the two hourly jobs load all their chains at the same time. A price, market, or token that several threads need is still requested once. Checks and alerts run one after the other, in the configured order; a slow chain delays only the chains after it.

**Unusable data raises.** A null, zero, or stale price, a missing field, an absent list, or an unknown adapter kind fails the check that needs it. Nothing is read as zero or as "no findings". The rest of the run continues, and the job fails at the end with every failure listed.

For fetching a market oracle and validating it against RPC (including Chainlink, RedStone, Chronicle, and API3), see [morpho-oracle-validation.md](./morpho-oracle-validation.md).
