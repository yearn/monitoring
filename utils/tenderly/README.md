# Tenderly Monitoring

Monitors Tenderly usage spikes, the monthly TU quota, and unexpected changes to SAM alert configurations.

## Hourly Usage Check

`usage.py` runs in the hourly profile in [automation/jobs.yaml](../../automation/jobs.yaml).
It checks organization-wide Tenderly Unit (TU) consumption using `TENDERLY_API_KEY`
and `TENDERLY_ACCOUNT` (default: `yearn`). It makes one read-only usage API request per
run, plus two per spike to name the reported projects and one more when a recent spike's
weekly breakdown is incomplete.

```bash
uv run utils/tenderly/usage.py --dry-run
```

The monitor compares the last UTC hour that ended at least five minutes ago with
the **busiest hour in the preceding 24 hours**. It alerts only when consumption is
both **at least 3× that peak** and **at least 100,000 TUs above it**. This tolerates
normal hourly and daily cron bursts. Weekly jobs or unusually expensive legitimate
runs can still trigger an alert; a spike alone does not establish a leaked key.

Partial hours are excluded. Missing, stale, malformed, or duplicate hourly data
fails the check and is reported through the normal crash-alert path. Whole-valued
float timestamps are accepted and normalized to integer hourly timestamps. The monitor
uses the dashboard's undocumented usage endpoint with `timespan=1w` to obtain
hourly buckets; a Tenderly API change may require updating the parser.

Spike messages go to `TELEGRAM_CHAT_ID_YEARN_MAINTENANCE` and list up to three projects
from the grouped usage response (see [Private Details](#private-details)). The provider
returns at most ten grouped rows across the requested period. For recent spikes with
incomplete weekly attribution, the monitor also tries the one-day, 15-minute history
and uses it if it accounts for more of the hour's TUs. When grouped rows still miss
some usage, the alert reports the missing amount and labels the ranking incomplete.
Grouped usage up to 2% above the total is accepted, because it is fetched slightly later.

On first startup the monitor checkpoints the latest settled hour before requesting data. It then
processes pending hours chronologically, advancing the checkpoint after a normal
hour or a successfully delivered spike. API failures, missing data, and skipped
or failed sends leave that hour pending for the next hourly run, even after the
clock moves to a later hour. Catch-up uses one weekly history response per run.

If a pending hour or its 24-hour baseline falls outside Tenderly's available
history, the monitor reports an error and retains the checkpoint. Investigate
the missing coverage before manually resetting the account's cursor in the
`tenderly_usage` monitor-state namespace; hours are never silently skipped.

`--dry-run` evaluates only the latest settled hour, without reading or writing
monitor state or sending messages. Failures exit nonzero and are logged locally
instead of sending a crash alert.

This is an organization-wide check: a small leak may be hidden by normal traffic,
and sustained high usage becomes part of the next hour's baseline. It detects
sudden changes; the quota check below covers slow growth.

## Hourly Quota Check

`quota.py` compares month-to-date usage with `TENDERLY_MONTHLY_TU_QUOTA`, the TU
allowance on Tenderly's billing page. It defaults to 1,000,000,000 TUs when unset, so
set it if the plan changes. Months are UTC calendar months.

```bash
uv run utils/tenderly/quota.py --dry-run
```

It sends a HIGH alert when the month first reaches each of these levels:

1. **Projected:** usage so far plus the average rate of the last 72 settled hours
   would exceed the quota by month end.
2. **Warning:** at least 80% of the quota is used.
3. **Exceeded:** the quota is used up.

While a level lasts, the alert repeats every 24 hours (`utils/alert_reminder.py`).
A projection alert re-arms once the projection falls below 95% of the quota. Warning and
exceeded alerts are sent once per month for a given quota, so small corrections in
reported usage do not repeat them. Changing the quota re-arms every level, and a level
that still applies under the new quota alerts again. The check is skipped on the first
day of the month. Missing previous daily or settled hourly buckets fail it. For today, the monitor uses the larger of the daily total and the
sum of settled hourly usage. Project breakdowns report incomplete attribution in
the same way as spike alerts.

## Private Details

Usage figures and project names are only sent to the maintenance chat.
Alert history is served by the alerts API and the website's overview feed, so it
stores a generic line under `yearn-internal` instead. If the maintenance chat is not
configured, the public Yearn channel gets that same generic line. So does any chat that
`TELEGRAM_TEST_CHAT_ID` or `TELEGRAM_TOPIC_ID_YEARN_MAINTENANCE` reroutes the alert to. Keep real usage
figures out of this repository.

## Overview

This script verifies that Tenderly alerts match a stored snapshot (`alerts.json`). It runs daily via the [monitoring runner](../../automation/jobs.yaml) and will fail if alerts are added, removed, or modified without updating the snapshot.

## Files

- `usage.py` - Hourly organization-wide TU spike check
- `quota.py` - Hourly monthly TU quota check
- `tenderly.py` - Daily SAM alert configuration check
- `alerts.json` - Stored snapshot of alerts (backup for recovery)

## Usage

### Daily Verification (Default)

```bash
uv run utils/tenderly/tenderly.py
```

Compares current alerts from Tenderly API with stored snapshot. Fails if they don't match.

### Update Snapshot

After making intentional changes to alerts in Tenderly:

```bash
uv run utils/tenderly/tenderly.py --update
```

Fetches current alerts and saves them to `alerts.json`.

## How It Works

1. **Hash Comparison**: Generates SHA256 hash of entire JSON response (sorted by alert ID)
2. **Count Verification**: Ensures alert count matches stored snapshot
3. **Failure on Mismatch**: Raises exception with both hashes if alerts changed

## Recovery

If alerts are accidentally deleted or modified, use `alerts.json` to recreate them. The file contains the complete alert configuration including:
- Alert expressions
- Delivery channels
- Enabled status
- All metadata

## CI/CD Integration

Runs automatically daily via the [monitoring runner](../../automation/jobs.yaml). The run will fail if alerts change unexpectedly, alerting you to investigate.
