# CAP

For more info about CAP protocol check [the docs](https://docs.cap.app/).

## Governance

[cUSD](https://etherscan.io/address/0xcCcc62962d17b8914c62D74FfB843d73B2a3cccC#code) is an upgradeable proxy on Mainnet. Its roles are stored in `AccessStorageLocation` at `0xb413d65cb88f23816c329284a0d3eb15a99df7963ab7402ade4c5da22bff6b00`, which points to the [AccessControl](https://etherscan.io/address/0x7731129a10d51e18cde607c5c115f26503d2c683#code) proxy. The sole default admin is the [Timelock contract](https://etherscan.io/address/0xD8236031d8279d82E615aF2BFab5FC0127A329ab#readContract), which has a minimum [24-hour delay](https://etherscan.io/address/0xD8236031d8279d82E615aF2BFab5FC0127A329ab#readContract#F5).

[Internal timelock monitoring](../timelock/README.md) alerts on transactions queued to the [Mainnet Timelock](https://etherscan.io/address/0xD8236031d8279d82E615aF2BFab5FC0127A329ab#code).

## stcUSD Monitoring

The hourly [status.py](./status.py) monitor checks the [stcUSD contract](https://etherscan.io/address/0x88887bE419578051FF9F4eb6C858A951921D8888):

1. The contract's cUSD balance must cover `totalAssets() + lockedProfit()`. All values are pinned to the same block so profit unlocking between RPC calls cannot create a false deficit. A deficit sends a critical alert, repeated every 6 hours while it lasts; recovery re-arms the monitor.
2. `convertToAssets(1e18)` must not decrease between runs. It is read at the same pinned block as the backing values. Any decrease sends a critical alert. Emergency dispatch needs a drawdown of at least **1 bp** (`ASSETS_PER_SHARE_DISPATCH_MIN_DECREASE_BPS`) from the peak since the last dispatch-eligible alert, so ERC-4626 rounding alerts without moving funds while a loss spread over several small drops still dispatches.

stcUSD has no withdrawal pause, cooldown, queue, allowlist, or withdrawal-cap override. Its 86,400-second `lockDuration` only vests newly received profit. The duration is set during the one-time initializer and has no setter. Changing it requires a UUPS upgrade, whose sole live upgrade-role holder is the monitored CAP TimelockController.

## Data Monitoring

The script [liquidity.py](./liquidity.py) runs hourly via the [monitoring runner](../../automation/jobs.yaml). All reads are pinned to one block.

It monitors the reserves of the cUSD contract [`0xcCcc62962d17b8914c62D74FfB843d73B2a3cccC`](https://etherscan.io/address/0xcCcc62962d17b8914c62D74FfB843d73B2a3cccC#code):

1. **Withdrawable liquidity.** For each reserve asset, withdrawable liquidity is the fractional reserve vault's `maxWithdraw` for cUSD plus cUSD's direct token balance. An asset with no vault counts only the direct balance. Supplied is cUSD's `totalSupplies(asset)`, which includes funds lent to borrowers. Both are normalized for token decimals and valued at par. An alert fires when withdrawable liquidity is **below 10% of supplied** (HIGH) or **below 3%** (CRITICAL). Exactly 10% does not alert; exactly 3% sends HIGH. A zero TVL skips the check and ends any breach, so a breach after reserves return alerts as new.
   - **Total.** This is the alert that triggers emergency withdrawal. It alerts once per level. Emergency withdrawal is dispatched once each time the level rises, and that state is stored apart from Telegram delivery: while Telegram is down, a retry reuses the same emergency ID and the recovery margin still applies, so the webhook is not sent twice for one breach.
   - **Single asset.** Each asset has its own latch and only notifies: one asset alone does not trigger emergency withdrawal. An asset that is the only funded one is already covered by the total, and an asset below 1% of reserves is not alerted on its own.
   - **Recovery margin.** A level that has alerted holds until the share recovers past its limit by 0.5 percentage points (10.5% or 3.5%), so a share hovering at a limit does not alert on every dip.
2. **Reserve asset list.** A change to `cUSD.assets()` sends a MEDIUM alert naming each added and removed asset. The first run stores the list silently. This check runs before the vault reads, so a new asset without a vault still alerts.
3. **Pauses.** `cUSD.paused()` or `cUSD.paused(asset)` blocks mints and redemptions (HIGH). A paused [Lender](https://etherscan.io/address/0x15622c3dbbc5614E6DFa9446603c1779647f01FC) reserve only blocks new borrowing (MEDIUM). The alert is sent again when the set of paused items changes. If a pause read fails, the pause check fails on its own with a crash alert and keeps its last state.
4. **Oracle prices.** For each reserve asset, the [Cap Oracle](https://etherscan.io/address/0xcD7f45566bc0E7303fB92A93969BB4D3f6e662bb) primary adapter and, when one is configured, the backup adapter are read directly. `getPrice` is not used: it returns the backup timestamp once the primary is stale, and reverts when both are. A feed older than `staleness(asset)`, a zero price, or a failed read sends a HIGH alert naming the asset and the feed. These match what `getPrice` rejects: a zero price, and an age above the limit, including a limit of zero. Two cases make `getPrice` revert even with a good backup and alert too: a primary adapter that is not set, and a price timestamp after the block. An unconfigured backup is not an alert. If an asset's oracle config cannot be read, the alert names the asset and its prices are not checked.
5. **RedStone Price Feed for cUSD_FUNDAMENTAL** if the value falls below 99980000, telegram alert is sent. [Tenderly alert](https://dashboard.tenderly.co/yearn/sam/alerts/rules/316f440e-457b-4cfa-a69e-f7f54230bf44)

Pause, asset-list, single-asset and oracle alerts do not trigger emergency withdrawal. The total liquidity check needs only the vault, balance and supplied reads: a failed oracle, pause or `totalSupply` read does not stop it.

HIGH and CRITICAL alerts that last are repeated while the condition holds: CRITICAL every 6 hours and HIGH every 24 (see [alert_reminder.py](../../utils/alert_reminder.py)). Reminders never trigger emergency withdrawal.

## Large Mint Monitoring (No Event Scanning)

Large mint monitoring is integrated into [liquidity.py](./liquidity.py).

It intentionally does **not** scan events. Instead, it compares `totalSupply` with a cached baseline and alerts when the increase is above:

- `CUSD_LARGE_MINT_THRESHOLD_PERCENT` (default: `0.05`, i.e. `5%` of the baseline `totalSupply`)

The baseline is refreshed once it is 24 hours old, or right after an alert, so hourly runs compare against about a day of minting and one large mint alerts once. A baseline older than 36 hours is discarded and re-initialized from the next observation.

## Borrower Monitoring

Naming follows Cap's app. A **borrower** borrows cUSD reserve assets, and an **underwriter** delegates the collateral that is slashed if the borrower does not repay. Cap's contracts call a borrower address an agent (`Lender.agent()`, `Delegation.agents()`) and an underwriter a delegator or restaker. One borrower can have several agent addresses, each backed by one underwriter and one collateral token, so the chain lists more addresses than the app lists borrowers.

The hourly [agents.py](./agents.py) monitor reads every borrower address listed by the [Delegation contract](https://etherscan.io/address/0xF3E3Eae671000612CE3Fd15e1019154C1a4d693F) and its position from the [Lender](https://etherscan.io/address/0x15622c3dbbc5614E6DFa9446603c1779647f01FC) `agent()` view: underwriter coverage, slashable collateral, debt, LTV, liquidation threshold and health. Health is the liquidation threshold times coverage over debt. Coverage is priced by the Cap oracle, so health moves with the delegated collateral's price. Coverage is the smallest of several limits, one of which is slashable collateral, so it never exceeds it.

1. **Health.** A borrower address with debt and health **below 1.20** sends a LOW alert, **below 1.10** a HIGH alert, and **below 1.0** a CRITICAL one. Each address alerts once per level; HIGH and CRITICAL are repeated while they last. A level holds until health recovers past its limit by 0.02, so a borrower hovering at a limit does not alert on every dip. Debt below **$10,000** stays LOW at every health level, so a residual position is watched without a liquidation page.
2. **Liquidations.** The Lender only lets anyone open or execute a liquidation while health is below 1.0 (`ValidationLogic.validateOpenLiquidation` and `validateLiquidation`), so the CRITICAL alert is the liquidation alert. It notes that a liquidation becomes executable after the Lender's `grace` period (12 hours), or at once in an emergency liquidation. `liquidationStart` is not read: it can only be set while health is below 1.0, and it stays set after a liquidation expires or is repaid.
3. **Coverage or slashable collateral below debt.** A liquidation pays the liquidator out of slashable collateral, capped at its total (`LiquidationLogic.liquidate`), so these are two states, each sending a further CRITICAL alert after the liquidation alert with the shortfall in USD:
   - **Coverage below debt.** Slashable collateral still exceeds debt, so a liquidation can repay the loan. This never triggers emergency withdrawal.
   - **Slashable collateral below debt.** A liquidation can no longer repay the loan and cUSD reserves carry the rest. It does not trigger emergency withdrawal unless `DISPATCH_ON_SLASHABLE_SHORTFALL` in [agents.py](./agents.py) is turned on.

   Each state holds until the amount exceeds debt by 2%.
4. **Failed reads.** `Lender.agent()` reverts when the collateral or reserve `getPrice` reverts. That borrower is named in a HIGH alert and the other borrowers are still checked.
5. **Borrower list.** A change to `Delegation.agents()` sends a LOW alert naming each added and removed address. The first run stores the list silently.

Alerts name the borrower behind an address, its underwriter and its collateral token, and link the borrower's page on Cap's app. These come from [agent_directory.py](./agent_directory.py), a copy of what Cap's API (`api.cap.app/v1/operators/1/metrics/<slug>`) returned on 2026-12-23. The API is undocumented and cannot list borrowers or look one up by address, so the monitor does not call it. A borrower address missing from the table is shown by address only; add new ones when the borrower list alert reports them.

Total debt over total coverage and the lowest health are logged each run. Borrower alerts do not trigger emergency withdrawal: the underwriter's collateral absorbs a borrower default before cUSD holders do, until slashable collateral falls below debt (item 3).

## RPC Cost

Both hourly scripts read through [Multicall3](../../utils/multicall.py), so the number of calls does not grow with borrowers or assets and no events are scanned:

- `agents.py`: 2 calls per run (one multicall for the block number and `Delegation.agents()`, one at that block for every borrower's position).
- `liquidity.py`: 3 calls per run (one multicall for the block number and `cUSD.assets()`, one for vault addresses and oracle adapter config, one for balances, pauses, supply and the adapter reads).

A failed Telegram send does not skip the remaining checks in either script. The alert is not latched, so it is sent again on the next run, and the run reports the failed check.
