# 3Jane USD3/sUSD3 Monitoring

## What it monitors

3Jane is a credit-based money market on Ethereum (modified Morpho Blue fork) with unsecured lending. USD3 is the senior tranche ERC-4626 vault backed by USDC deposits. sUSD3 is the junior (first-loss) tranche created by staking USD3.

- **PPS (Price Per Share):** `convertToAssets(1e6)` on USD3 and sUSD3 vs cached prior run. Alerts on any decrease — indicates loan markdowns or defaults (critical since loans are unsecured). Emergency dispatch needs a drawdown of at least **0.01%** (`PPS_DISPATCH_MIN_DECREASE_BPS`) from the peak PPS since the last dispatch-eligible alert, so float noise alerts without moving funds while a loss spread over several small drops still dispatches.
- **TVL (Total Value Locked):** `totalAssets()` on both vaults vs cached prior run. Alerts when absolute change is **≥15%**. USD3 TVL is in USDC; sUSD3 TVL is in USD3 and is labelled as such.
- **USD3 Protection (Junior Buffer + OC):** A single protection check derived from sUSD3 backing and deployed credit. The junior buffer is `sUSD3 / Deployed` (first loss absorbed before USD3); the equivalent OC is `Deployed / (Deployed - sUSD3)` = `1 / (1 - buffer)`. Alerts on the buffer: below **6%** (≈106.38% OC) MEDIUM, below **5%** (≈105.26% OC) HIGH, below **2.5%** (≈102.56% OC) CRITICAL. Both values appear in one alert. Deduped: while breached, re-alerts only when the buffer drops at least **0.5 percentage points** (`USD3_BUFFER_REALERT_STEP`) below the last alerted value, or on a crossing into HIGH or CRITICAL (never suppressed by the step). After an escalated alert, that band re-arms only once the buffer recovers at least 0.5pp above its level, so a buffer flapping around 2.5% or 5% cannot re-fire every run; that recovery resets the baseline to the highest re-armed level, so a rebound followed by a dip that stays above it does not send an extra lower-severity alert. Recovery to 6% re-arms everything. HIGH and CRITICAL keep the default emergency dispatch. This excludes the insurance fund and indirect enhancement from underlying credit-line assets and warehouse equity slices.
- **Insurance Fund:** Tracks the fund's raw waUSDC share balance and alerts when an outflow is worth **≥$50k USDC**. Caching shares instead of asset value prevents waUSDC yield from masking withdrawals.
- **Idle Liquidity:** USD3's unlent cash = Morpho market idle liquidity (`getMarketLiquidity()`) plus waUSDC (`balanceOfWaUSDC()`) and USDC held by USD3, all valued in USDC. Alerts LOW (informational, silent) when it falls below **5% of USD3 TVL** (`IDLE_LIQUIDITY_RATIO_THRESHOLD`). Ring-fenced cash counts as idle because borrowers are not bound by the fence: `MorphoCredit._beforeBorrow` checks only pause, freeze, repayment status, debt cap and minimum borrow, so a falling ratio means the market is being lent out. Deduped: while breached, re-alerts only on a further **1 percentage point** drop (`IDLE_LIQUIDITY_REALERT_STEP`); recovery to 5% re-arms.
- **Withdrawable Liquidity:** `availableWithdrawLimit()` on the USD3 vault, the vault-wide form of ERC-4626 `maxWithdraw` (which also caps by the holder's balance). Aave's redeemable USDC and the pending-loss guard constrain the limit. During normal operation the vault also deducts `ringFencedLiquidity` (LCC conduit self-deposits that management can release through the 24h timelock) and applies the redemption floors. Shutdown bypasses the fence and the floors. Alerts HIGH below **$1M**, without emergency dispatch: blocked exits are not a loss, and a vault with no withdrawable cash cannot be exited anyway. Both liquidity alerts show idle cash, ring-fenced amount and withdrawable amount when the breakdown is available. If its separate RPC batch fails, the monitor still checks and reports the on-chain withdrawal limit. While breached, the alert repeats after a further drop of at least **$250k** (`WITHDRAW_LIMIT_REALERT_STEP`) or when the limit falls below **$10k** (`WITHDRAW_LIMIT_DRAINED_THRESHOLD`). Recovery to $260k re-arms the $10k crossing. Recovery to $1M clears the alert baseline.
- **Vault Shutdown:** `isShutdown()` on both vaults, read at the same pinned block as the other onchain values, in its own batch so a failing shutdown read cannot skip the core checks. Alerts when either vault enters emergency shutdown.
- **Debt Cap:** `ProtocolConfig.getDebtCap()` vs cached prior. The governed value is shown in waUSDC shares alongside its USDC equivalent at the current waUSDC conversion rate. Alerts on any change — signals governance scaling the protocol up or down.
- **Nominal sUSD3 Backing Floor:** `ProtocolConfig.config(keccak256("SUSD3_NOMINAL_BACKING_FLOOR"))` vs cached prior. Alerts on any change (governance lever). Separate alert-once when the floor exceeds sUSD3's USD3 holdings valued in USDC — sUSD3 redemptions can be blocked while floor > backing.
- **Protocol Pause:** `ProtocolConfig.config(keccak256("IS_PAUSED"))`. Alerts on transition to true. Distinct from per-vault `isShutdown()` — pauses the underlying credit market.
- **Borrower Default Watch:** optional Envio-backed borrower default risk feed. The Envio indexer maintains `ThreeJaneBorrowerMarket` rows from MorphoCredit events, and the monitor computes the current delinquent/default status at runtime. Alerts are **MEDIUM only** and deduped per borrower/cycle/default milestone.

## Key Contracts

| Contract | Address | Purpose |
|----------|---------|---------|
| USD3 Vault | [`0x056B269Eb1f75477a8666ae8C7fE01b64dD55eCc`](https://etherscan.io/address/0x056B269Eb1f75477a8666ae8C7fE01b64dD55eCc) | Senior tranche ERC-4626 vault |
| sUSD3 Vault | [`0xf689555121e529Ff0463e191F9Bd9d1E496164a7`](https://etherscan.io/address/0xf689555121e529Ff0463e191F9Bd9d1E496164a7) | Junior (first-loss) tranche |
| ProtocolConfig | [`0x6b276A2A7dd8b629adBA8A06AD6573d01C84f34E`](https://etherscan.io/address/0x6b276A2A7dd8b629adBA8A06AD6573d01C84f34E) | Governance config: debt cap, pause, sUSD3 floor |
| Insurance Fund | [`0x4507B5B23340D248457d955a211C8B0634D29935`](https://etherscan.io/address/0x4507B5B23340D248457d955a211C8B0634D29935) | waUSDC reserve used for debt settlement |

## Alert Thresholds

| Metric | Threshold | Severity |
|--------|-----------|----------|
| USD3 PPS decrease | Any decrease vs cached prior (dispatch at ≥0.01% drawdown from peak) | CRITICAL |
| sUSD3 PPS decrease | Any decrease vs cached prior (dispatch at ≥0.01% drawdown from peak) | HIGH |
| TVL change | ≥15% absolute change vs prior run | LOW |
| USD3 protection warning | Junior buffer < 6% (OC < 106.38%) | MEDIUM |
| USD3 protection low | Junior buffer < 5% (OC < 105.26%) | HIGH |
| USD3 protection critical | Junior buffer < 2.5% (OC < 102.56%) | CRITICAL |
| Insurance fund outflow | ≥$50k USDC since prior run | MEDIUM |
| Idle liquidity low | Unlent USD3 cash < 5% of USD3 TVL | LOW |
| Withdrawable liquidity low | `availableWithdrawLimit()` < $1M | HIGH (no dispatch) |
| Vault shutdown | `isShutdown()` transitions to true | CRITICAL |
| Debt cap change | Any change to `getDebtCap()` | LOW |
| Nominal backing floor change | Any change to `SUSD3_NOMINAL_BACKING_FLOOR` | MEDIUM |
| Nominal floor breach | Floor > sUSD3 backing valued in USDC (alert-once) | MEDIUM |
| Protocol paused | `IS_PAUSED` transitions to true | CRITICAL |
| Borrower delinquent/default watch | New milestone: delinquent, ≤14d, ≤7d, ≤3d, ≤1d, default | MEDIUM |
| DefiLlama Verified source issue | DefiLlama reports `state.upToDate: false` (with its `state.error`), or a required source is missing | MEDIUM |
| DefiLlama Verified stale data | Verification run, bank balance, or originator document older than its age limit | LOW |
| DefiLlama Verified unavailable | 2 consecutive runs without a usable JSON report | LOW |
| DefiLlama Verified outage continues | 6 consecutive runs without a usable JSON report | MEDIUM |
| Monitoring run failure | Uncaught exception in `main()` | LOW |

## Reminders

While a breach lasts, HIGH alerts (USD3 protection, withdrawable liquidity) repeat every 24 hours and CRITICAL alerts
(USD3 protection, vault shutdown, protocol pause) every 6 hours. Reminders never trigger the emergency dispatch. PPS
decreases are one-time events and do not repeat. See [`utils/alert_reminder.py`](../../utils/alert_reminder.py).

## Cache Freshness

TVL delta baselines expire after 3 hours and initialize from the next valid observation. Current-state and threshold
dedupe for USD3 protection, idle and withdrawable liquidity, vault shutdown, nominal-floor breach, and protocol pause is
re-armed after the same monitoring gap. PPS, insurance-fund, governance-value, and borrower-event history does not
expire.

## Borrower default watch

Set `ENVIO_GRAPHQL_URL` to the 3Jane Envio GraphQL endpoint to enable proactive borrower monitoring. Without this env var, the borrower default watch is skipped and all other 3Jane checks continue normally.

Borrowers move through repayment states based on the active repayment obligation:

- `Current`: no unpaid obligation, or the payment cycle is still open.
- `GracePeriod`: the cycle ended and `amountDue > 0`, but the borrower is still inside the grace window. This does not alert.
- `Delinquent`: the grace window has passed and `amountDue > 0`, but the default timestamp has not been reached yet. This is the proactive warning period, and the monitor alerts at `delinquent`, `14d`, `7d`, `3d`, and `1d` buckets.
- `Default`: the default timestamp has passed, or the protocol emitted `DefaultStarted`. The monitor sends a MEDIUM alert and includes how long the borrower has been defaulted.

`defaultAt = cycleEnd + GRACE_PERIOD + DELINQUENCY_PERIOD`. The monitor reads both periods directly from `ProtocolConfig` at the same Ethereum block as the core vault snapshot on every run, matching `MorphoCredit.getRepaymentStatus()`. Envio supplies borrower obligations and cycle timestamps, but its stored timing fields are not used for status calculations.

The monitor expects Envio to expose a `ThreeJaneBorrowerMarket` entity with at least:

| Field | Purpose |
|-------|---------|
| `marketId` | MorphoCredit market id (`bytes32`) |
| `borrower` | Borrower address |
| `credit` | Latest indexed credit line |
| `amountDue` | Latest indexed repayment amount due |
| `cycleId` | Payment cycle id for the current obligation |
| `cycleEnd` | Indexed cycle end timestamp |
| `endingBalance` | Borrower balance at cycle close |
| `defaultStarted` | Whether `DefaultStarted` has been emitted for the borrower |
| `settled` | Whether the account was settled and should be skipped |
| `lastSeenBlock` | Ordering/pagination |

The indexer should populate/update that entity from `SetCreditLine`, `Borrow`, `Repay`, `PaymentCycleCreated`, `RepaymentObligationPosted`, `RepaymentTracked`, `DefaultStarted`, `DefaultCleared`, and `AccountSettled` events on `MorphoCredit`.

The current countdown and alert bucket are intentionally computed in this monitoring script, not in Envio, because they depend on wall-clock time and governance-controlled timing. This also prevents an indexer environment value from drifting away from the live contract configuration.

## DefiLlama Verified

The monitor reads [DefiLlama's public JSON route](https://defillama.com/api/public/verified/3jane) for the
[3Jane verification record](https://defillama.com/verified/3jane). It checks the protocol slug and
recomputes total principal from the originator rows, with one cent of tolerance for floating-point
rounding. The fixture in [tests/fixtures](../../tests/fixtures/defillama_verified_3jane.json)
is a captured API response with explanatory prose omitted.

This is a partial-scope disclosure. It contains offchain outstanding principal excluding interest,
eligible collateral for warehouse loans, and an Erebor Bank cash balance. The API exposes no
complete reserves and liabilities, borrower addresses or individual loan IDs, or cryptographic
attestation. The 99% and 95% Accountable coverage bands cannot be applied to these figures, and
MorphoCredit total borrow and Envio borrower rows cannot be reconciled to this disclosure.

The monitor uses the following age limits. The cadences are the ones the record's methodology
states; the grace is our own, since the record publishes no lateness limit. Document ages count
UTC calendar days.
DefiLlama publishes only the latest record, so the monitor keeps the last 12 distinct
`reportDate` values per originator in monitor state (`3JANE_DEFILLAMA_VERIFIED_REPORT_DATES`,
a JSON object keyed by originator) and logs each new date with the gap since the previous one.
Use that history to replace these estimates with the observed cadence.

| Source | Cadence + grace | Maximum age |
|--------|-----------------|-------------|
| Verification run (`timestampOnRun`) and Erebor Bank balance | Hourly + 2 hours | 3 hours |
| LendSwift and GigFi documents ("weekly surveillance report") | Weekly + 3 days | 10 days |
| WTDS documents ("weekly report") | Weekly + 3 days | 10 days |
| Slope documents (remittance reports, stated "twice a week") | Weekly + 3 days | 10 days |
| Settle documents (sale tapes, payment schedules, "monthly servicer reports") | Monthly (up to 31 days) + 7 days | 38 days |

The Slope limit is looser than its stated cadence: in December 2026 its latest remittance report
was 25 days old, so the twice-weekly cadence is not observed in practice.

Magellan has no age limit: it is counted from its latest draw request, and the record states no
cadence for those.

`state.upToDate` does not measure document age. It is `false` when DefiLlama's last run failed to
read a source, usually with a reason in `state.error`; the record otherwise counts each originator
"from its latest document until a newer one replaces it, however old it is". So the two kinds of
issue alert separately, each when its own set of issues changes:

- **MEDIUM:** `state.upToDate: false` (the alert includes `state.error`), or a required source
  missing from the record.
- **LOW:** a stale verification run, bank balance, or originator document. This is disclosure
  lag: DefiLlama keeps counting the old figure.

A usable report clears the availability failure streak even if its data is stale. Redirects, non-JSON responses, HTTP failures, invalid JSON or
schema, and unexpected errors while fetching or evaluating the report count as unavailable. Each
run counts once, and an availability alert is marked sent only after Telegram accepts it, so a
failed send retries on the next failed run. A failed source-issue or stale-data alert retries on
the next run and does not count as a feed outage. Availability alerts stay at LOW and MEDIUM because they
reflect feed health. The feed check runs first, in its own failure
boundary, so it still runs when RPC access fails, and its failures cannot skip the onchain and
Envio checks. Document dates may be up to one calendar day ahead of the UTC verification run,
since documents dated in a time zone east of UTC are not malformed.

The Verified client sends the desktop Firefox user agent with `Accept: application/json`.
Direct Python requests with these headers returned valid JSON. Plain Python requests and curl
received a Cloudflare challenge. The official SDK and published Free and Pro API specs omit
this website route.

To check access from the monitoring VPS without running alert checks, use Python:

```bash
python3 - <<'PROBE'
from urllib.request import Request, urlopen

request = Request(
    "https://defillama.com/api/public/verified/3jane",
    headers={
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:160.0) Gecko/20100101 Firefox/160.0",
    },
)
with urlopen(request, timeout=15) as response:
    print(response.status, response.headers.get("Content-Type"))
PROBE
```

Expect HTTP 200 and an `application/json` content type. If the VPS still receives a challenge,
set `THREE_JANE_DEFILLAMA_VERIFIED_URL` when DefiLlama provides an alternate trusted HTTPS
endpoint serving the same JSON.

## Alert dispatch

Alerts use the structured `send_alert` path. HIGH and CRITICAL alerts invoke the default emergency-dispatch hook before the Telegram send, so a slow or failed Telegram delivery cannot delay or block it, and `3jane` is enabled in `utils.dispatch.DISPATCHABLE_PROTOCOLS`.

The sender posts a signed `emergency_withdrawal` webhook using protocol key `3jane`. Dispatch requires `LIQUIDITY_WEBHOOK_SECRET`, is skipped in `LOG_LEVEL=DEBUG`, and has a 60-minute per-protocol cooldown. The receiving liquidity-monitoring deployment must independently map `3jane` to the vaults, collateral names, and markets whose caps should be zeroed.

Only HIGH and CRITICAL alerts dispatch, and PPS alerts below the 0.01% drawdown gate, withdrawable-liquidity alerts, and reminders are sent with dispatch disabled. LOW and MEDIUM alerts—including insurance-fund outflows—remain Telegram/database alerts only.

## Governance

[Internal timelock monitoring](../timelock/README.md) covers CallScheduled events from the [3Jane 24-hour timelock](https://etherscan.io/address/0x1dccd4628d48a50c1a7adea3848bcc869f08f8c2) and [7-day upgrade timelock](https://etherscan.io/address/0x3d3c41419ab401cd25055e8f9421d7d96d887885) on Mainnet.

Those alerts carry a 3Jane `Protocol Context` section built by
[`utils/llm/threejane_context.py`](../../utils/llm/threejane_context.py) and
[`utils/llm/threejane_account_context.py`](../../utils/llm/threejane_account_context.py):

- `bytes32` arguments are reversed to their `keccak256` pre-image, so a `setConfig` call names the parameter (`MAX_LTV`, `IS_PAUSED`, `DEBT_CAP`, …) and a `grantRole` names the role, each with what it controls. `ProtocolConfig` keys also carry the value stored on-chain right now.
- `RewardsDistributor` calls carry the distribution mode (`useMint`), whether the distributor holds `MINTER_ROLE` on JANE, JANE supply and whether transfers are globally enabled, `maxClaimable` / `totalClaimed` / outstanding, the current `merkleRoot` and epoch, the emissions stored for the three preceding epochs, and how the proposed allocation compares to the epoch before it.
- A key that caps a quantity is rendered next to that quantity — `USD3_SUPPLY_CAP` alongside USD3 `totalAssets`, batched into the same request — so a ceiling raise reads as slack or as unblocking deposits. Cap, proposed cap and `totalAssets` render in USDC with the headroom against each, plus how `USD3.availableDepositLimit` enforces the cap and that exempt accounts skip it. Register more in `_USAGE_READS`, but only where both sides are denominated the same way.
- `LCCVault.bounceCommitment` (per-facility vaults behind a beacon proxy) carries the commitment in the vault's funding asset, the user's active commitment and margin, whether the bounce is full or partial, the margin returned, the share of the vault's active commitment it withdraws, and whether it would revert against current state, including the vault-phase reverts during a pending auction or an unsettled capital call.
- `USD3.setSupplyCapExempt` calls are grouped into one section per alert: counts by direction and account type, everything the exemption bypasses (cap headroom, first-deposit minimum, the waUSDC-paused block) and what still applies, and USD3 supply against the cap — each once — then a line per account with its type (EOA, EOA with an EIP-7702 delegation, or contract), the flag change, `ringFenceConduit`, its USD3 balance and its last change from USD3's `SupplyCapExemptUpdated` log. A re-grant of a revoked exemption is named as one. The context also counts the accounts already exempt and how many are ring-fence conduits. Only a revocation that leaves `ringFenceConduit` set is flagged as out of step. The context also states the exemption's documented purpose (protocol-controlled receivers such as LCC vaults), so a grant to a wallet reads as an unlimited per-wallet right past the cap.

Add a key or role to `_HASHED_LABELS` in that module when 3Jane introduces one; the hash is derived from the name, so the table cannot drift.

## Running

```bash
uv run protocols/3jane/main.py
```

## Frequency

Runs hourly via the [monitoring runner](../automation/jobs.yaml).
