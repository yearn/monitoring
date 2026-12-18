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

1. **Withdrawable liquidity.** For each reserve asset, withdrawable liquidity is the fractional reserve vault's `maxWithdraw` for cUSD plus cUSD's direct token balance. An asset with no vault counts only the direct balance. Supplied is cUSD's `totalSupplies(asset)`, which includes funds borrowed by agents. Both are normalized for token decimals and valued at par. An alert fires when the total **or any single asset** has withdrawable liquidity **below 10% of supplied** (HIGH) or **below 3%** (CRITICAL). Exactly 10% does not alert; exactly 3% sends HIGH. Each asset and the total have their own latch, so a second asset crossing the same threshold still alerts. A zero TVL skips the check.
2. **Reserve asset list.** A change to `cUSD.assets()` sends a MEDIUM alert. The first run stores the list silently. This check runs before the vault reads, so a new asset without a vault still alerts.
3. **Pauses.** `cUSD.paused()` or `cUSD.paused(asset)` blocks mints and redemptions (HIGH). A paused [Lender](https://etherscan.io/address/0x15622c3dbbc5614E6DFa9446603c1779647f01FC) reserve only blocks new borrowing (MEDIUM). The alert repeats when the set of paused items changes.
4. **Oracle staleness.** For each reserve asset, the [Cap Oracle](https://etherscan.io/address/0xcD7f45566bc0E7303fB92A93969BB4D3f6e662bb) primary adapter and, when one is configured, the backup adapter are read directly. `getPrice` is not used: it returns the backup timestamp once the primary is stale, and reverts when both are. A feed older than `staleness(asset)`, or a failed read, sends a HIGH alert naming the asset and the feed. A limit of zero is stale for any earlier block, matching the contract. An unconfigured backup is not an alert.
5. **RedStone Price Feed for cUSD_FUNDAMENTAL** if the value falls below 99980000, telegram alert is sent. [Tenderly alert](https://dashboard.tenderly.co/yearn/sam/alerts/rules/316f440e-457b-4cfa-a69e-f7f54230bf44)

Pause, asset-list and oracle alerts do not trigger emergency withdrawal.

## Large Mint Monitoring (No Event Scanning)

Large mint monitoring is integrated into [liquidity.py](./liquidity.py).

It intentionally does **not** scan events. Instead, it compares `totalSupply` with a cached baseline and alerts when the increase is above:

- `CUSD_LARGE_MINT_THRESHOLD_PERCENT` (default: `0.05`, i.e. `5%` of the baseline `totalSupply`)

The baseline is refreshed once it is 24 hours old, or right after an alert, so hourly runs compare against about a day of minting and one large mint alerts once. A baseline older than 36 hours is discarded and re-initialized from the next observation.

## Agent Monitoring

The hourly [agents.py](./agents.py) monitor reads every agent listed by the [Delegation contract](https://etherscan.io/address/0xF3E3Eae671000612CE3Fd15e1019154C1a4d693F) and its position from the [Lender](https://etherscan.io/address/0x15622c3dbbc5614E6DFa9446603c1779647f01FC) `agent()` view: restaker coverage, debt, LTV, liquidation threshold and health. Health is the liquidation threshold times coverage over debt. Coverage is priced by the Cap oracle, so health moves with the delegated collateral's price.

1. **Health.** An agent with debt and health **below 1.25** sends a LOW alert, **below 1.10** a HIGH alert, and **below 1.0** a CRITICAL one. Each agent alerts once per level and re-arms after recovery. Debt below **$10,000** stays LOW at every health level, so the ~$521 residual is watched until it is closed without a liquidation page.
2. **Liquidations.** The Lender only lets anyone open or execute a liquidation while health is below 1.0 (`ValidationLogic.validateOpenLiquidation` and `validateLiquidation`), so the CRITICAL alert is the liquidation alert. It notes that a liquidation becomes executable after the Lender's `grace` period (12 hours), or at once in an emergency liquidation. `liquidationStart` is not read: it can only be set while health is below 1.0, and it stays set after a liquidation expires or is repaid.
3. **Failed reads.** `Lender.agent()` reverts when the collateral or reserve `getPrice` reverts. That agent is named in a HIGH alert and the other agents are still checked.
4. **Agent list.** A change to `Delegation.agents()` sends a LOW alert naming each added and removed address. The first run stores the list silently.

Total debt over total coverage and the lowest health are logged each run. Agent alerts do not trigger emergency withdrawal: restaker collateral absorbs an agent default before cUSD holders do.

## RPC Cost

Both hourly scripts read through [Multicall3](../../utils/multicall.py), so the number of calls does not grow with agents or assets and no events are scanned:

- `agents.py`: 3 calls per run (block number, `Delegation.agents()`, one multicall).
- `liquidity.py`: 4 calls per run (block number, `cUSD.assets()`, one multicall for vault addresses and oracle adapter config, one for balances, pauses, supply and the adapter reads). A failed Telegram send does not skip the remaining checks.
