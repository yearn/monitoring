# f(x) Protocol: fxUSD and fxSAVE

Monitors backing, price oracles, exit liquidity and governance of fxUSD and fxSAVE on Ethereum.
Reference report: https://curation.yearn.fi/report/fx-fxusd/

## Hourly checks

[main.py](./main.py) reads one block with batched `eth_call`s and scans no events. Alerts go to the `fx` channel and do not trigger emergency dispatch, because `fx` is not in `DISPATCHABLE_PROTOCOLS`.

| Check | Alert |
|---|---|
| `priceOracle()` of the xstETH, xWBTC, stETH short and WBTC short pools differs from the reviewed address | CRITICAL |
| fxUSD `legacyTotalSupply()` above 74 (73.7 today) | CRITICAL |
| fxUSD `totalSupply()` exceeds long-pool debt plus legacy supply by more than 1 fxUSD | CRITICAL |
| Collateral ratio of the xstETH or xWBTC pool | HIGH below 120%, CRITICAL below 105% |
| fxSAVE `convertToAssets(1e18)` falls | HIGH, CRITICAL at 1% or more below its peak |
| fxSAVE `nav()` at least 0.25% below its 24-hour high | HIGH, until it is back within 0.20% of that high |
| fxUSD share of the Stability Pool behind fxSAVE | LOW above 90%, HIGH above 95%, CRITICAL above 98% |
| Curve USDC/fxUSD EMA price outside 0.995–1.005, or USDC side below 2M | HIGH |
| PoolManager or ShortPoolManager paused, which stops liquidations | CRITICAL |
| Pool borrowing or pool redemptions paused | HIGH |

Each breach alerts once, again if it gets worse, and then repeats while it lasts: every 24 hours for HIGH and every 6 hours for CRITICAL. LOW does not repeat. Checks with a limit need a small recovery past it before they re-arm. Each fall in the fxSAVE share rate is its own alert and does not repeat.

Notes:

- **A pause alert says what each flag blocks.** Paused borrowing stops only opening positions and borrowing more. Liquidations stop only when PoolManager (xstETH, xWBTC) or ShortPoolManager (short pools) is paused.
- **Oracles bypass the timelock.** `updatePriceOracle` is gated by `EMERGENCY_ROLE`, which the Emergency Safe (3/4) and the Operational Safe (6/9) hold directly. After a reviewed replacement, update `expected_oracle` in [state.py](./state.py); the alert repeats until then.
- **Collateral ratios use Chainlink** ETH/USD, BTC/USD and WBTC/BTC, not the pools' own oracles, so a replaced oracle cannot hide a shortfall. stETH is priced as ETH.
- **An unusable Chainlink feed fails only the collateral-ratio check.** A feed is unusable when it reverts, its answer is not positive, or its last round is older than its heartbeat (1 hour, or 24 hours for WBTC/BTC) plus 10 minutes. The pool it prices is not judged and keeps its alert state, and a breach already alerted keeps repeating. All other checks still run, and the errors channel gets the pool and feed.
- **A NAV drop lasts until NAV recovers.** The high that set off the alert is kept after it leaves the 24-hour window, so a loss that does not recover keeps repeating every 24 hours instead of clearing a day later.
- **The supply check cannot see an oracle attack.** fxUSD minted against a false price is recorded as debt. The oracle and collateral-ratio checks cover that case.
- **The Stability Pool mix is often high.** In 301 daily samples to December 22, 2026 the fxUSD share was above 90% on 140 days, above 95% on 111 and above 98% on 36.
- **`nav()` reverts when Chainlink USDC/USD is stale.** It is read separately so the other checks still run.

## Shared monitors

- **Price:** [stables](../stables/README.md) sends CRITICAL when DeFiLlama prices fxUSD below $0.99, every 10 minutes.
- **Safes:** [safe](../safe/README.md) alerts on every queued transaction of the [Emergency Safe](https://etherscan.io/address/0x28c921adAC4c1072658eB01a28DA06b5F651eF62) and the [fxSAVE-admin Safe](https://etherscan.io/address/0xA0FB1b11ccA5871fb0225B64308e249B97804E99). This covers oracle replacements by the Emergency Safe, fxSAVE role grants and signer changes of both. The [Operational Safe](https://etherscan.io/address/0x26B2ec4E02ebe2F54583af25b647b1D619e67BbF) is not monitored: it executes about 26 transactions a month, mostly token transfers. An oracle it replaces or fxUSD it mints through the legacy treasuries is caught by the hourly checks after execution, and calls it schedules by the timelock monitor. Its other actions, such as Router changes, are not alerted.
- **Timelock:** [timelock](../timelock/README.md) alerts on calls scheduled in the [3-day timelock](https://etherscan.io/address/0x68863fb8855b04509a835082478D6E3D0bE4E61a), which covers upgrades, its own delay, and the Stability Pool exit fee and cooldown.
