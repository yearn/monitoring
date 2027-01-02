# Infinifi Protocol Monitoring

This folder contains monitoring scripts for the Infinifi protocol.

## Structure

- `main.py`: Monitors protocol reserves, backing, and liquid USDC reserves.
  Run this script hourly using github actions.
- `l2_vaults.py`: Watches the value each L2 vault (OutlandVault) reports for its chain. Runs hourly.

[Risk Score Report](https://github.com/yearn/risk-score/blob/master/reports/report/infinifi.md)

## Coverage at a glance

### Events

Live delivery begins at the Envio cutover. Scheduled state checks continue.

| Events | What they cover |
| --- | --- |
| `LossesApplied`, `CriticalLoss`, `VaultLoss` | Booked junior, unwinding, and siUSD losses. |
| `PriceSet` | Active iUSD oracle written below $1. |
| `PortalUpdate` | Outland vault write-downs or unusually large asset increases. |
| `UnwindingStarted` | A single unwind of at least $500k or a seven-day unwind wave over 10% of junior. |
| `EmergencyWithdraw`, `RoleGranted`, `RoleRevoked`, `Paused`, `Unpaused` | Emergency farm withdrawals, direct fund-related role changes, and siUSD vault withdrawal or Gateway unstaking pauses and resumptions. |
| `UnwindingCanceled`, `Withdrawal` | Inputs to junior position tracking. |
| `CallScheduled` | Proposed short- and long-timelock changes. |

### Scheduled checks

| Area | What triggers an alert |
| --- | --- |
| Backing and price | iUSD backing below 0.999, iUSD oracle below $1, or any siUSD share-price drop. |
| Liquidity and redemptions | Withdrawable liquidity falls below 8% (HIGH) or 3% (CRITICAL) of free iUSD (supply outside locks and unwinds), or below 5% of TVL for seven days. Unfunded redemptions exceed 80% of liquidity (any demand at zero liquidity), or the on-chain queue or funded claims are nonempty. A liquid farm whose asset is not USDC, USDT, DAI, or USDS and that still holds liquidity is excluded and named on the errors channel. Coverage and redemption pressure do not emergency-dispatch while that sum is only a lower bound. |
| Redemption path | The RedeemController, its hook, or the ManualRebalancer is paused, or the hook or its farm list is missing (HIGH). A farm reports at least $10k of liquidity that redemptions cannot use (MEDIUM). Neither emergency-dispatches. |
| Junior cover | Four-week slashable junior falls below 20% of the RWA book (LOW, silent, no emergency dispatch). |
| Supply and allocation | iUSD supply grows over 5%, an eligible farm's allocation moves over 30%, or a farm with zero previous allocation rises above 3% of TVL. |
| Escrow and Outland | A funded escrow goes over 48 hours without an update, an Outland report is stale over 50 hours, or a watched escrow's book diverges from its issuer price. |

## RWA Monitoring Scope

Underlying RWA valuation and settlement are delegated to infiniFi. We monitor its reported
backing, liquidity, redemption pressure, farm allocations, and junior coverage. These checks
depend on infiniFi's reported asset values; they do not independently verify the off-chain
portfolio or unpaid settlement claims.

The Midas escrow valuation monitor was removed on 2026-10-02. Wallet balances and the latest
published NAV can omit accrued yield and deferred settlement entitlements. A discrepancy with
infiniFi's carrying value is therefore insufficient evidence of impairment. Midas settlement
terms would need to be verified for each position before such a comparison could support an alert.

infiniFi's [slashing mechanics](https://docs.infinifi.xyz/slashing-mechanics) describe locked
iUSD as the first-loss tranche protecting senior siUSD until that junior capital is depleted.
The junior floor tracks how much of that tranche is still slashable after holders start
unwinding. It does not establish the recoverable value of any individual RWA position.

## Junior floor

`junior.py` reads lock buckets and rebuilds open unwinding positions from
`UnwindingStarted`, `UnwindingCanceled`, and `Withdrawal`, starting at the
first indexed block. A position's live balance comes from `balanceOf`,
so accrued rewards and applied losses are included. Bucket `n` is still
slashable `h` weeks out while `n + 1 > h`: a holder who starts unwinding now
stays slashable for about `n + 1` weeks. An open position counts while its
`toEpoch` is still ahead of the horizon.

The RWA book is every maturity farm that exposes `escrow()` and has a non-zero
`assets()`, priced in its USD stable. Pendle, outland, and other maturity farms
are reported beside the book and are not part of the ratio.

- **Floor**: LOW alert, silent, without emergency dispatch, when junior still
  slashable in 4 weeks is below 20% of the RWA book. The latch stays shut until
  the floor reaches 21%, and it also re-arms after a monitoring gap over 3 hours.
  This is looser than the risk-report trigger of 30% of RWA exposure or 50% of
  Fasanara ([yearn/risk-score#510](https://github.com/yearn/risk-score/pull/510)).
- **Single unwind**: HIGH alert, without emergency dispatch, when one
  `UnwindingStarted` in the last 7 days is at least $500,000 of iUSD.
- **Wave**: HIGH alert, without emergency dispatch, when starts over the last
  7 days exceed 10% of junior (locked plus unwinding). It repeats every 24 hours
  while the wave lasts.

The cursor and open positions are stored together. The hourly monitor reads
lifecycle events only from Envio, which indexes them from block 26594127. It
does not scan logs over RPC. In live production, the subscriber alerts at
inclusion on large starts and waves that cross the threshold on a start from
the cutover block onward. The hourly check still reads balances and computes the
coverage floor. The first hourly run establishes a baseline.

Positions opened before block 26594127 (9 December 2026) are not tracked. Their
unwinding iUSD (`totalReceiptTokens()` minus the tracked positions' balances) is
left out of the floor and named in the floor alert, so the floor can read low.
The gap closes by 14 February 2027, when the last of those positions drops below
the four-week horizon.

## L2 Vault Reports

Each `OutlandVault` on mainnet mirrors infiniFi's deposits on one L2 (`PortalHub.getVaultChainIds()` / `getVault(chainId)`). Its value, `portalAssetsReport().totalAssetsValue`, is the vault's farm shares minus its current local liquidity. Assets updates reconcile the farm shares and can book profit or loss; token transfers also change the reported value as local liquidity moves. Only assets updates refresh `lastPortalUpdate`. Messages normally arrive over the bridge, but governance can inject any message with `Connector.govReceive`. On 23/09/2026 an injected all-zero update wrote the old Base vault down to 0.

The hourly monitor or live event stream sends MEDIUM alerts for booked updates. The hourly monitor also checks staleness:

- **Booked loss**: an executed `PortalUpdate` reduces the vault's farm-share value by more than `INFINIFI_L2_VAULT_DROP_THRESHOLD` (default `0.5`), including a fall to 0, and the loss is at least `INFINIFI_L2_VAULT_MIN_VALUE` (default `10000`) USD. Each event's `oldAssets` and `newAssets` values determine the loss. Transfers that only move liquidity do not trigger this alert, even if an assets update executes between readings.
- **Asset jump**: an executed `PortalUpdate` raises farm-share value by more than `INFINIFI_L2_VAULT_INFLATE_THRESHOLD` (default `0.2`) and at least the same minimum. The jump is a signal to investigate the report. OutlandVault computes the iUSD it mints separately from this asset change, so the increase is not itself a mint. A first report, with `oldAssets` of 0, is not an increase of an existing book.
- **Stale report**: a vault holding at least the minimum value has had no assets update for more than `INFINIFI_L2_VAULT_STALE_HOURS` (default `50` hours for all chains, including Base and Monad). Base had three intervals of roughly 48h 22m–48h 32m between November 1–15, 2026; the shared 50-hour threshold allows for those observed intervals plus delivery, processing and finality delays.

The hourly monitor discovers every registered chain from PortalHub, including Base (8453) and Monad (143). It reads assets updates for the vaults in the yearn-envio config from Envio. A vault PortalHub lists but the config does not, such as a new chain, gets a one-time MEDIUM alert to add it to the indexer config and to `INDEXED_OUTLAND_VAULTS`. Until then only its report staleness is checked: the monitors do not scan logs over RPC. For Monad, it monitors the mainnet OutlandVault's processed reports and booked losses. It does not track individual CCIP accounting messages or CCTP USDC transfers through to completion.

This monitor reads only mainnet contracts. The API mismatch check was removed because outbound bridge transfers raise the mirrored L2 value before the assets reach L2 farms. On October 12, 2026, an $800,000 transfer produced a mismatch while CCTP awaited Ethereum finality. The API matched live Monad accounting before settlement and lagged after the funds arrived. Replacing the API with L2 RPC reads would still produce a temporary gap during settlement. A reliable cross-chain comparison would need to reconcile transfers in flight and snapshot timing. The reserves and allocation monitor in `main.py` still uses the API.

All vault reads and event cursors use finalized Ethereum blocks. On the first run for a vault, the monitor initializes a cursor at the current finalized block without replaying historical losses. Later runs scan every `PortalUpdate` since that cursor in bounded block ranges. Cursors never expire, so monitoring gaps and a loss followed by recovery between runs do not hide a booked loss. The cursor advances only after event reads and loss alerts succeed. Alert dedupe for stale reports uses the 3h fresh window. Cursors are keyed by vault address, so a planned vault migration starts fresh.

These checks detect booked losses, inflated assets updates, and stale reporting. They do not independently validate L2 backing or track whether an outbound bridge transfer completes.

## siUSD Share Price and the Loss Waterfall

`losses.py` runs hourly.

- **Share price**: CRITICAL alert on any decrease of siUSD `convertToAssets(1e18)`. The baseline does not expire, so a drop during a monitoring gap is still reported. Emergency dispatch waits for a 1bp drawdown from the peak since the last dispatch, the same rule as the 3Jane PPS monitor. A smaller decrease still alerts.
- **Loss events**: CRITICAL notification on nonzero `LossesApplied` (LockingController), `CriticalLoss` (UnwindingModule), and `VaultLoss` (siUSD). Emergency dispatch uses the finalized share-price and oracle checks. The hourly fallback records a cursor on its first run.
- **iUSD oracle**: CRITICAL alert when the active iUSD oracle's `price()` is below 1e18. Yield sharing writes that price down only after the safety buffer, junior, and siUSD have absorbed the loss. The alert repeats every 6 hours while the breach lasts and re-arms after recovery or a monitoring gap over 3 hours. If `Accounting.oracle(iUSD)` is no longer the oracle the indexer watches, a one-time MEDIUM alert asks for the yearn-envio config edit. Live below-par alerts stay off until then.

The loss-event scan reads Envio rows and decodes each event from its transaction receipt, not from `eth_getLogs`.

## Live loss and Outland alerts

The continuous subscriber uses Envio's `InfinifiRiskEvent` stream with WebSocket delivery,
HTTP reconciliation and a durable SQLite inbox. It validates the receipt's block hash and
groups loss-waterfall and below-par oracle events by transaction. Another indexed
event in that transaction, such as siUSD `Paused`, is not paged again as the same
waterfall. Outland updates use the
same drop and increase thresholds as the scheduled monitor. Reconciled reorgs can issue
a correction for a previously delivered alert.

As on every subscriber stream, received events are recorded in the subscriber's
logs and inbox without Telegram notifications. Telegram delivers evaluated risk
alerts according to the live delivery mode. With subscriber diagnostics enabled, WebSocket misses and outages,
stalled heads, reconciliation failures and recoveries, indexed row changes, and
daily coverage reports continue to be sent.

[yearn-envio#79](https://github.com/yearn/yearn-envio/pull/79) indexes the events from mainnet block 26594127. Add `infinifi` to `EVENT_SUBSCRIBER_STREAMS`.
The default delivery mode is `shadow`, which sends to the internal errors chat when
configured. `observe` records decisions only. Compare the live and scheduled results
before enabling production. See the [subscriber runbook](../../deploy/runbook.md#infinifi-live-risk-alerts)
for the cutover boundary and rollback.

## Large Mint Monitoring (No Event Scanning)

`main.py` includes large iUSD mint monitoring and intentionally does **not** scan events.

It compares cached `totalSupply` deltas and alerts when the increase is above:

- `IUSD_LARGE_MINT_THRESHOLD_PERCENT` (default: `0.05`, i.e. `5%` of previous `totalSupply`)

## Cache Freshness

Skipped share-price, 8% and 3% coverage, below-par oracle, backing, and redemption-pressure alerts retry with one emergency event ID, so a missed Telegram send does not open a second withdrawal after the destination cooldown. A skipped seven-day liquidity alert keeps its streak and retries on the next qualifying reading. It does not dispatch.

Hourly delta baselines expire after 3 hours and initialize from the next valid observation. The 8% and 3% coverage breaches and the iUSD oracle breach re-arm after that same gap. The seven-day liquidity streak restarts when the latest reading is more than 3 hours old, so downtime does not count as time below 5% of TVL. The siUSD share-price baseline does not expire. A redemption-pressure breach clears after a successful on-chain reading within the limit.

While a breach lasts, HIGH alerts repeat every 24 hours and CRITICAL alerts every 6 hours. Reminders never trigger the emergency dispatch. Single unwinds and losses are one-time events and do not repeat.

### Emergency dispatch

HIGH and CRITICAL alerts trigger a signed webhook to
[liquidity-monitoring](https://github.com/tapired/liquidity-monitoring)
for siUSD collateral, except where a check sets `dispatch=False`:

- **8% liquid coverage** (HIGH) opens a PR with zeroed Morpho caps for review.
- **3% liquid coverage** (CRITICAL) dispatches as a CRITICAL alert, so it bypasses the HIGH cooldown. While it lasts, it replaces the 8% alert and its reminders.
- **Backing per iUSD below 0.999** and **finalized iUSD oracle price below 1** (CRITICAL) dispatch cap reductions and reallocation.
- **Loss-waterfall logs** and **live event notifications** reach Telegram without emergency dispatch.
- **siUSD share price** (CRITICAL) dispatches only after a 1bp drawdown from the peak. A smaller decrease still alerts.
- **Seven-day liquidity under 5% of TVL** (HIGH) does not dispatch.
- **L2 asset jump** (MEDIUM) does not dispatch. It asks for an investigation. The vault mints iUSD separately from the reported asset change.

The dispatcher uses a per-destination cooldown for HIGH alerts. CRITICAL alerts bypass that cooldown. The dispatcher
sends the exact JSON body to `http://127.0.0.1:8080/webhook/emergency` with
`X-Hub-Signature-256: sha256=<hmac>` using `LIQUIDITY_WEBHOOK_SECRET`. See
`utils/dispatch.py` for details.

### Alerts disabled ⚠️

- **Reserve Ratio Breach**: Alert if liquid ratio falls below protocol `reserveRatio` target.
- **Illiquid Ratio Breach**: Alert if illiquid ratio rises above protocol `illiquidTargetRatio`.

## Escrow, Roles, and the Redemption Queue

`escrow.py` runs hourly.

- **Stale book**: MEDIUM alert when a funded escrow's `lastUpdatedAt()` is more
  than 48 hours old. Keeper book reports move it, and so do deposits,
  withdrawals, and router calls, so any of those restarts the 48 hours. Books
  are normally reported several times a day.

Individual router transactions, whitelist changes, and position-token balances
are not alerted. The per-transaction summaries were removed on 2026-12-21: the
team Safe moves escrow assets between venues routinely, and new tokens have no
price here, so the alerts could not tell a rebalance from a loss. Farm funding
still shows up in the allocation-shift alert, and `setWhitelist` goes through the
timelocks, which the timelock monitor reports when a call is scheduled. The gap
is value leaving an escrow while its reported book stays the same. Only the
issuer-price check below covers that, for GDADF, mF-ONE, New Silver 2, and OnRe Senior.

`issuer_prices.py` runs daily. It values each escrow's position-token balance at the issuer feed and compares it with `totalAssets()`. Idle USDC in the escrow counts at $1. GDADF holds mGLO, priced at Midas's unadjusted mGLO/USD feed, and shares of two 3F leveraged mGLO positions (6.5x `0xA457aeAA567acf38Fe915E384Ae81bbBE38f78Bc` and 5x `0x5C771c5bfC76cDfb305A863ac9B8F07B40648168`), valued at each position's collateral minus debt. GDADF alerts when the book is more than 5% above that value. Tokens sent to a redemption vault leave the balance before the USDC arrives, so a large pending redemption can alert until it settles. mF-ONE, New Silver 2, and OnRe Senior alert when the two differ by more than 2% in either direction. OnRe Senior uses msOnRe's own `pricePerShare()`, which is in MZUSD; the check takes MZUSD as $1 and does not detect it losing its peg. HIGH, without emergency dispatch. An escrow that cannot be valued is reported on the errors channel and keeps its alert state; the others are still checked.

Only approved tokens count: those listed for each escrow in `ISSUER_CHECKS`, and the escrow's own asset. Any other token counts as zero, so an unsolicited or inflated one cannot hide a shortfall. infiniFi's on-chain whitelist is not used as the list, because it limits which contracts an escrow can call, not which tokens it can receive: the 5x shares were never on it. When infiniFi adds a token, the book looks too high until the token is approved. The alert lists the value of each approved token and links the escrow's holdings, so the two can be compared. A new token worth less than the threshold can go unnoticed. Verify a 3F share address by hand before approving it, because its value comes from its own `totalAssets()`.

Before the live cutover, the hourly access job reads finalized events from Envio and decodes them from their receipts.
After cutover, the Envio subscriber delivers access events at
inclusion. The hourly escrow and redemption checks continue.

- **Roles**: Core `RoleGranted` and `RoleRevoked` alert for direct changes,
  including team Safe changes to roles administered by `MINOR_ROLES_MANAGER`.
  iUSD receipt-token minters and burners, the governor, and other roles that
  control protocol funds retain their alerts. The INFI governance-token admin,
  minter, and burner are excluded. The seven-day governance and 90-day INFI
  timelock senders are also filtered.
- **siUSD exit pause**: HIGH alert on `Paused` or `Unpaused` from the siUSD
  vault or the active Gateway. The vault pause blocks withdrawals and redemptions,
  and the Gateway pause blocks user unstaking.
- **Emergency withdraw**: CRITICAL alert on `EmergencyWithdraw`, without emergency dispatch.
  The amount is scaled by the farm asset's decimals.

Gateway controller and Core role-admin changes use the existing governance
timelock monitor. INFI mints use their own 90-day timelock and are outside the
access event stream.

`main.py` also alerts MEDIUM, once per breach, when `RedeemController.queueLength()` or `totalPendingClaims()` is non-zero. The 80% pressure ratio compares unfunded queued iUSD, converted with `receiptToAsset`, to withdrawable liquidity at the same block. Funded but unclaimed collateral is shown separately.

### Redemption path

`redemption_path.py` runs inside the hourly `main.py` job. `RedeemController.redeem` calls its
`beforeRedeemHook`, which walks its own farm list and moves USDC through the `ManualRebalancer`.
Holders of `FARM_SWAP_CALLER` can change that list, and it is not the registry's list of liquid farms.

- **Withdrawable liquidity** sums `liquidity()` over the registered, unpaused farms on the hook's
  list. It feeds the 8% and 3% coverage lines, the 5% of TVL line, and redemption pressure. A paused
  farm counts as zero because `withdraw` reverts for every caller.
- **Excluded farm**: MEDIUM alert, once per breach, when a paused farm or a liquid farm missing from the
  list reports at least $10k. It re-arms once a reading shows the farm usable or empty. The coverage
  alerts also name it.
- **Pauses**: HIGH alert, repeated every 24 hours, without emergency dispatch. A paused
  `RedeemController` blocks redemptions and claims. A paused `ManualRebalancer` makes redemptions that
  need farm liquidity revert. A paused or missing hook leaves only idle USDC, and the rest queues.
  Coverage keeps its value in these cases, so a pause alone does not zero Morpho caps.
- **Unreadable pause**: reported on the errors channel. The alert state does not change, and coverage
  still runs on the available farm list.
- **Unconfirmed farm**: when a farm's pause cannot be read, the farm still counts, so liquidity is an
  upper bound. A low reading alerts as usual. A healthy one does not clear an open
  coverage, 5% of TVL, or redemption pressure alert.
- **No readable farm list**: HIGH alert. The registered liquid farms can hold more or less than
  redemptions can use, so the coverage, 5% of TVL, and redemption pressure alerts neither open nor
  clear until the list can be read. No emergency dispatch is sent from them meanwhile.

## Governance Monitoring

Timelocked calls are watched by the timelock monitor. The team Safe queue is not watched.

**Team Multisig** (not monitored):

- `0x80608f852D152024c0a2087b16939235fEc2400c`

**Timelock Contracts** — monitored by [internal timelock monitoring](../timelock/README.md) for CallScheduled events:

- `TIMELOCK_SHORT`: [`0x4B174afbeD7b98BA01F50E36109EEE5e6d327c32`](https://etherscan.io/address/0x4B174afbeD7b98BA01F50E36109EEE5e6d327c32)
- `TIMELOCK_LONG`: [`0x3D18480CC32B6AB3B833dCabD80E76CfD41c48a9`](https://etherscan.io/address/0x3D18480CC32B6AB3B833dCabD80E76CfD41c48a9)

For RWA escrow governance calls, the linked AI report resolves the owning farm, accounting asset, normalized `totalAssets`, custody (the off-chain receiver, or a router's `externalCall` whitelist) and keeper into a deterministic `Protocol Context` section. `setRate` is rendered as annual percentages, `governanceUpdateTotalAssets` as the profit or loss it books, and `setWhitelist` with the router's balance of any whitelisted token. Outland `govReceive` / `processMessage` messages are decoded against the source chain's vault report.

For `FarmRegistry.addFarms`, alert summaries include the farm's deposit asset, current funding and caps when readable. For ERC-4626 farms, the context also reads the destination vault and its deposit capacity. Yearn V3 destinations include their configured strategy order, current debt and practical deposit limits. These are current balances and settings. The registration call itself moves no funds.

**Deployer Address**:

- `0xdecaDAc8778D088A30eE811b8Cc4eE72cED9Bf22`

## Resources

- [Docs](https://docs.infinifi.xyz/)
- iUSD Token: 0x48f9e38f3070AD8945DFEae3FA70987722E3D89c (Ethereum)
- [Protocol Analytics](https://stats.infinifi.xyz/)
