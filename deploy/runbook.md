# Operations Runbook — monitoring cron runner

`monitoring` is the single point of execution for the monitoring scripts on
the VPS. If it goes down the scheduled checks do not run and alerts go silent.
This runbook covers the operations on-call needs to recover from common
failures.

All command examples assume you are SSH'd into the VPS as the deploy user (the
same account the systemd unit runs as), with the repository checked out at
`/srv/monitoring`.

No Docker or compose. One systemd unit runs
[supercronic](https://github.com/aptible/supercronic), which executes
`python -m automation run <profile>` on each cron tick per
`automation/jobs.yaml`.
An optional `monitoring-api` unit exposes persisted alert history on localhost;
public authentication and rate limiting belong at the reverse proxy.

---

## What's running

```sh
systemctl status monitoring
systemctl status monitoring-api
```

See the schedule supercronic is actually running (rendered from `jobs.yaml`):

```sh
cd /srv/monitoring
uv run python -m automation list           # profiles + cron + task counts
uv run python -m automation render-crontab # the exact crontab supercronic runs
```

supercronic logs every job start and exit to journald (see below) — that's the
record of what ran and when.

---

## View logs

```sh
journalctl -u monitoring -f --since '15 min ago'
journalctl -u monitoring-api -f
```

supercronic prints a structured line per job (`channel=stdout`, `job.position`,
exit status). Filter to a single profile run by grepping the lock command:

```sh
journalctl -u monitoring --since 1h | grep 'automation run hourly'
```

The Python tasks themselves log at `LOG_LEVEL` (default INFO). A profile with
failing tasks also posts one Telegram digest (see Failure handling below), so
you usually learn about a failure there before reading journald.

---

## Manually rerun a profile

Useful when a tick was skipped, or to validate a hand-edited config. Replaces
`workflow_dispatch`.

```sh
cd /srv/monitoring
# Print what would run without executing:
uv run python -m automation run hourly --dry-run
# Actually run it (sends real alerts / Telegram on failure):
uv run python -m automation run hourly
```

Available profiles: `half_hourly`, `six_hourly`, `hourly`, `daily`, `ten_minute`, `twenty_minute`
(see `automation/jobs.yaml`).

---

## Propagating code or config edits

Contributors merge to `main` through PRs; nobody normally SSHes in to ship code.
The scheduled sync brings `main` onto the host and activates the new revision.

**Auto-sync.** The `ten_minute` profile fetches
`origin main` and runs `git reset --hard origin/main` before its tasks every 10
minutes (`sync_before_run: true` in `jobs.yaml`). Since supercronic re-spawns
every profile fresh against the on-disk tree, that one sync keeps the whole
checkout current for *all* profiles within ~10 minutes — every other profile
rides along for free. Tracked local edits are intentionally discarded in favor
of reviewed `main`, so the VPS does not get stuck on a divergent local branch or
operator hotfix. The sync is best-effort: a failure is logged (`journalctl -u
monitoring | grep 'pre-run git sync'`) and the profile's checks run against the
existing checkout anyway, so a git hiccup never silences an alert. This covers
**scripts, config modules, data, and `jobs.yaml` task bodies** — anything read
fresh by a subprocess.

So for the common case — a script tweak, a new task in a profile — **merge the
PR and the next ~10-min `ten_minute` tick syncs it in; no SSH needed.**

Both the pre-run sync and the crontab rewrite only happen under the scheduler
(`CRONTAB_PATH` set by the unit). Running `python -m automation run ten_minute`
by hand runs the tasks without touching the checkout.

**Schedule changes.** Adding, removing or renaming a profile, or
changing its `cron:` cadence, also lands on the next sync. After each successful
sync the runner re-renders the crontab from the pulled `jobs.yaml` and rewrites
`$CRONTAB_PATH` (`/tmp/crontab`) when it differs; supercronic runs with
`-inotify` and reloads it. Look for `jobs.yaml schedule changed; rewrote` in the
journal. If the crontab still calls a profile that no longer exists, that call
syncs anyway before exiting with `unknown profile` (only under the scheduler,
i.e. when `CRONTAB_PATH` is set, so a local typo never hard-resets a checkout), so a rename of the
`sync_before_run` profile cannot stop the box from pulling code (this happened
on 2026-09-24 and stalled syncs for two days).

**Dependencies.** After each successful sync the runner also runs
`uv sync --frozen --extra ai`, so a `pyproject.toml` / `uv.lock` change —
including a `requires-python` bump, which makes uv recreate `.venv` — lands in
the venv on the same tick as the code that needs it. It is a ~40ms no-op when
the venv already matches the lockfile, and a failure is logged (`journalctl -u
monitoring | grep 'pre-run uv sync'`) and retried on the next tick. Because the
unit runs with `ProtectHome=read-only`, uv's cache and any managed-Python
downloads go to `$CACHE_DIR/uv/` (`/srv/cache/uv/`) instead of `~`.
Once the source, dependencies, and crontab are ready, the scheduler publishes
the synced revision in `$CACHE_DIR/monitoring-code-revision`.
`monitoring-code-restart.path` then triggers a restart of the running
`monitoring-api.service` and `monitoring-timelock-subscriber.service` — the two
long-running processes that keep their old imports. An unchanged revision keeps
the same marker. `monitoring.service` is deliberately not restarted: supercronic
re-spawns every profile fresh against the on-disk tree, so it already runs the
synced code, and stopping it would wait for in-flight jobs to drain (firing no
ticks meanwhile) and then kill whatever was still running. To inspect the
restart, run `journalctl -u monitoring-code-restart.service`.

On an existing host, rerun `sudo bash /srv/monitoring/deploy/install.sh` once
after this change lands. The installer enables the restart watcher. The first
successful sync publishes the initial revision.

To rebuild dependencies by hand:

```sh
cd /srv/monitoring
uv sync --frozen --extra ai   # --extra ai: openai client for the AI explainer
```

**uv version.** `pyproject.toml` sets `required-version` for uv. An older uv
on the box makes that pre-run `uv sync` fail (the code updates but the
dependencies don't). To upgrade, re-run `sudo bash deploy/install.sh`. It
installs the pinned, checksum-verified `UV_VERSION` whenever the installed uv
differs. Bump `UV_VERSION`/`UV_SHA256` there, the CI `setup-uv` pin and
`required-version` together.

---

## Rotate a secret (Telegram token, RPC URL, API key)

Secrets live in `/etc/monitoring/.env` (mode 0640, root:<deploy-user>),
loaded by the unit via `EnvironmentFile`. They are **not** in git. Edit in place
and restart:

```sh
sudo $EDITOR /etc/monitoring/.env
sudo systemctl restart monitoring
```

The restart re-reads the env and re-renders the crontab. Anyone who could read
the file has seen the old values, so a leaked credential should be rotated at
the provider, not just edited here.

`monitoring-api` does not load this file (it needs no credentials, and the unit
makes `/etc/monitoring` inaccessible to it), so it needs no restart on rotation.

Outbound text (logs, Telegram alerts, crash alerts, the automation digest and
alert history) passes through `utils/redact.py`, which masks the values of
`PROVIDER_URL_*` and every `*_KEY` / `*_TOKEN` / `*_SECRET` / `*_PASSWORD` env
var, including suffixed names such as `TELEGRAM_BOT_TOKEN_DEFAULT` or
`SAFE_API_KEY_2`. Masked values appear as `REDACTED`.

---

## Security baseline

The box hard-resets to `origin/main` every 10 minutes and runs it with every
secret in `/etc/monitoring/.env`, so write access to `main` is effectively code
execution on the VPS. Keep these in place:

- **Branch protection on `main`:** required PR review, required CI, no force
  pushes or deletions, and ideally signed commits. Limit who can merge.
- **Read-only repo credentials on the box:** a fine-grained token scoped to this
  repo with `Contents: read` only, or a read-only SSH deploy key. `install.sh`
  no longer copies a personal `gh` login token.
- **Caddy:** tokens are 64-hex (`openssl rand -hex 32`); add the
  `ExecStartPre` check from `deploy/Caddyfile` so Caddy refuses to start without
  `ALERTS_API_TOKENS`.
- **Emergency dispatch receivers:** keep both webhooks bound to `127.0.0.1`.
  Retries resend the exact signed bytes (see `utils/dispatch.md`), so the body
  carries no send timestamp. Vaults-mommy can dedupe on the signed `event_id`.
  The liquidity envelope has no ID, so a captured request can be replayed by
  anyone with local access. Only unconfirmed signals (`Alert.dispatch=False`) are
  held back from dispatch. Messages are redacted before they are written to the
  outbox database.

---

## Test / staging run (route every alert to one dummy group)

To validate the whole fleet without spamming production chats — e.g. comparing
this VPS's output against the old GitHub Actions runs — set
`TELEGRAM_TEST_CHAT_ID` in the env. While it is set, **every** alert from every
protocol is sent to that single chat via the default bot, prefixed with a
`[protocol]` label and with no topic threading, so production routing
(`TELEGRAM_TOPIC_ID_*` / per-protocol chats) is bypassed entirely:

```sh
sudo $EDITOR /etc/monitoring/.env
#   TELEGRAM_TEST_CHAT_ID=-1001234567890   # the dummy group
#   (the default bot, TELEGRAM_BOT_TOKEN_DEFAULT, must be a member of it)
sudo systemctl restart monitoring
```

Keep `LOG_LEVEL=INFO` (the default) — `LOG_LEVEL=DEBUG` skips all Telegram sends,
so nothing would arrive. Comment the line out and restart to restore normal
per-protocol routing.

---

## Host failover

Single-node failover (cattle, not pets):

1. Provision a fresh VPS: `sudo bash deploy/install.sh` (installs uv/Python/
   supercronic, clones the repo, creates the venv, installs the systemd unit).
   It can also be curled — see the header of `install.sh`.
2. Drop the production env at `/etc/monitoring/.env` (mode 0640,
   root:<deploy-user>) — copy it from the old host or recreate from
   `.env.example`.
3. Start it:
   ```sh
   sudo systemctl enable --now monitoring
   systemctl status monitoring
   ```
4. Confirm the schedule and the first ticks:
   ```sh
   cd /srv/monitoring && uv run python -m automation render-crontab
   journalctl -u monitoring -f
   ```
5. Stop the old host so alerts aren't sent twice:
   ```sh
   sudo systemctl disable --now monitoring
   ```

---

## Watchdog

systemd restarts the unit on crash (`Restart=on-failure`, capped at 5
restarts/60s). There is no HTTP healthcheck (and no daemon to wedge): supercronic
is a foreground process whose death systemd observes directly. If supercronic is
running, the crontab is being ticked. If a single job hangs it blocks only its
own profile (each is wrapped in `flock -n`, so the next tick of that profile is
skipped, not queued) — the others keep ticking.

---

## Alerts API

The alerts API is a separate service. It reads the SQLite alert database under
`/srv/cache` and binds to `127.0.0.1:8923` by default, so stopping it does not
stop scheduled monitoring. See [`alerts-api.md`](./alerts-api.md) for endpoint
examples and response shapes.

```sh
sudo systemctl enable --now monitoring-api
systemctl status monitoring-api
journalctl -u monitoring-api -f
curl http://127.0.0.1:8923/healthz
curl 'http://127.0.0.1:8923/v1/alerts?limit=10&source=protocol'
```

Forward public traffic through a reverse proxy to `127.0.0.1:8923`. The proxy
must require bearer token or basic auth, apply rate limiting, and set request
and response timeouts. Do not expose `/srv/cache` or the SQLite database file
directly.

---

## Timelock event subscriber (pilot)

`monitoring-timelock-subscriber` is the continuous timelock event worker from
[#438](https://github.com/yearn/monitoring/issues/438). It stores events in a SQLite
inbox per stream and logs to journald. The scheduled `timelock-alerts` task sends
timelock alerts every 30 minutes. Morpho and InfiniFi can deliver production
alerts through the subscriber.

With `TIMELOCK_SUBSCRIBER_NOTIFY=errors`, the worker posts diagnostics to the
internal errors chat. Set `TELEGRAM_CHAT_ID_SUBSCRIBER_EVENTS` to send first-seen
Timelock and Morpho events, their burst summaries where enabled, and changes to
indexed events (reorgs) from every stream to a separate group. InfiniFi records
first sightings in its inbox and logs. `TELEGRAM_TOPIC_ID_SUBSCRIBER_EVENTS`
selects a topic in the shared topics group instead. Add the configured Telegram bot
to that group. A notice the group does not take is posted to the errors chat with
the reason, so a wrong id or a missing bot shows up there.

With `TELEGRAM_CHAT_ID_ENVIO` set, the worker's indexer-health notices (WebSocket
down and reconnected, a stalled indexed head, reconciliation failing and recovered)
go to the Envio chat, next to the scheduled jobs' Envio failures. WS misses and the
daily summary stay in the errors chat. Design notes are in
[`protocols/timelock/README.md`](../protocols/timelock/README.md#continuous-subscriber-pilot).

```sh
sudo systemctl enable --now monitoring-timelock-subscriber
systemctl status monitoring-timelock-subscriber
journalctl -u monitoring-timelock-subscriber -f
```

The code sync restarts the running subscriber through the restart watcher.
After editing the subscriber environment, run
`sudo systemctl restart monitoring-timelock-subscriber`.

Check health and read the coverage/latency report:

```sh
cd /srv/monitoring
CACHE_DIR=/srv/cache uv run python protocols/timelock/event_subscriber.py health      # exit 1 when unhealthy
CACHE_DIR=/srv/cache uv run python protocols/timelock/event_subscriber.py report --hours 168
CACHE_DIR=/srv/cache uv run python protocols/timelock/event_subscriber.py report --hours 168 --json
```

`health` and `report` cover every stream in `EVENT_SUBSCRIBER_STREAMS` (or
`--streams timelock,morpho` before the subcommand). `health` fails when any
stream's heartbeat is older than three intervals, its last reconcile failed, its
WebSocket is down, or one of its chains' indexed head has not advanced for
`TIMELOCK_SUBSCRIBER_STALL_SECONDS` (default 900).

### Enabling the Morpho governance stream

The `morpho` stream ([#447](https://github.com/yearn/monitoring/issues/447)) observes
`MorphoGovernanceEvent` in the same process, and its live consumer delivers according
to `MORPHO_LIVE_DELIVERY` (below). The indexer and vault subscriptions are
maintained in [yearn/yearn-envio](https://github.com/yearn/yearn-envio).
The [hosted GraphQL endpoint](https://indexer.hyperindex.xyz/5a089e4/v1/graphql) serves the Morpho entity.
The hosted endpoint rejects requests without `Authorization: Bearer <ENVIO_PASSWORD>`,
so set `ENVIO_PASSWORD` in `/etc/monitoring/.env` and restart the units.
Before enabling the stream, check that the monitoring host's `ENVIO_GRAPHQL_URL`
points to a deployment serving the entity on all five chains. Pass
`CACHE_DIR=/srv/cache` so the commands open the service's inbox.

```sh
cd /srv/monitoring
# 1. The entity exists and every chain is indexed (Mainnet, Base, Katana, HyperEVM 999, Robinhood 4663):
CACHE_DIR=/srv/cache uv run python protocols/timelock/event_subscriber.py --streams morpho reconcile-once
# 2. Add the stream and restart:
echo 'EVENT_SUBSCRIBER_STREAMS=timelock,morpho' | sudo tee -a /etc/monitoring/.env
sudo systemctl restart monitoring-timelock-subscriber
CACHE_DIR=/srv/cache uv run python protocols/timelock/event_subscriber.py health
```

`reconcile-once` exits 1 while the entity is missing (`field 'MorphoGovernanceEvent'
not found`) or a chain has no `chain_metadata` row. A first run only sets checkpoints
at each chain's indexed head; rerun it to confirm the range queries succeed. To
disable the stream, drop it from `EVENT_SUBSCRIBER_STREAMS` and restart; its inbox is
kept.

The stream's live consumer starts in `shadow` mode: for each new event it posts what
the daily governance jobs would alert to the internal errors chat as
`[morpho-live-shadow]` (`report` shows the summary), for comparison with the daily
alerts. Without an errors chat it only records them (`observe`, also selectable with
`MORPHO_LIVE_DELIVERY=observe`). The daily jobs keep alerting the Morpho group in both
modes. Events from before the consumer's first run are recorded as history and never
alerted.

**Audit** ([#449](https://github.com/yearn/monitoring/issues/449)): the daily jobs record
each alert that implies an indexed event, and the consumer checks every five minutes
that the live path decided that event. `report` shows the counts and `health` fails on a
divergence from the last seven days or a finding waiting over 24h. New divergences are
also posted to the errors chat as `[morpho-live-audit]`. Verdicts start three days after
the stream's first run, because earlier findings may be about events from before it.
Guardian, sentinel, and allocator changes are daily-only by design and are not audited.

**Cutover to production** ([#450](https://github.com/yearn/monitoring/issues/450)): once a
shadow period has no `divergent` audit findings, verify that at least one
`[morpho-live-shadow]` message actually arrived in the errors chat and agrees
with the daily alert for the same event. A `matched` verdict alone can also
mean the live consumer evaluated the event after the daily alert. Once delivery
and parity are verified and the WebSocket p95 in `report` is within the
5-second target, set `MORPHO_LIVE_DELIVERY=production` and restart. Live alerts then go to the Morpho channel
within seconds of the event.
The daily jobs keep running: both paths take the same per-vault lock in
`/srv/cache` and share the cache that records what was alerted, so each change is
alerted once, by whichever path sees it first. To roll back, set `shadow` and restart.
If a reorg removes an event behind a sent alert, one LOW correction follows in the
Morpho channel.

Supervision: the unit is `Type=notify` with `WatchdogSec=120`. The heartbeat pings
the watchdog only while HTTP reconciliation keeps completing, so a wedged worker
is killed and restarted. `Restart=always` also covers a crash, after which
`run_with_alert` posts to the internal errors feed and exits 0.

### InfiniFi live risk alerts

[yearn-envio#79](https://github.com/yearn/yearn-envio/pull/79) indexes
`InfinifiRiskEvent` from mainnet block 26594127, the default for
`INFINIFI_EVENT_START_BLOCK`. Set that variable only if the indexer is redeployed
with another start block. The indexer config hard-codes the emitters at block
26594126 and registers later maturity escrows from `FarmsAdded`. A new Outland
vault or a replaced iUSD oracle needs a config edit there. The hourly jobs send
a one-time alert when either happens. The hourly loss, Outland, junior, custody
and access scans read their events from Envio and never scan logs over RPC.
Until the config lists a new Outland vault, nothing sees its assets updates.

Add `infinifi` to the existing `EVENT_SUBSCRIBER_STREAMS` list and restart
`monitoring-timelock-subscriber`. In `INFINIFI_LIVE_DELIVERY=shadow`, use the
subscriber's `health` and `report` for the `infinifi` stream to verify
transport, checkpoint progress, and pending deliveries.

For production, retain the shadow inbox and choose a future mainnet cutover
block at or after the first indexed block. Set `INFINIFI_LIVE_DELIVERY=production`
and `INFINIFI_LIVE_FROM_BLOCK=<cutover block>`, then restart the subscriber and
scheduled runner before cutover. The scheduled event alerts cover blocks below
the cutover. The live consumer starts at the cutover with independent shadow
and production delivery state. Hourly state checks continue, including the
finalized PPS and iUSD oracle emergency rules. Inclusion notifications have
emergency dispatch disabled.

To return delivery to the hourly scans, set the shared mode to `shadow`
and restart both units. The parked cursors catch up through the live interval,
which can repeat messages that already went out. A live Telegram response lost
after acceptance can also cause a retry. Preserve the inbox and cache files
for either transition.

### InfiniFi custody chat

The router custody alerts can go to their own Telegram chat while their wording is
being verified on real transactions. The chat takes three alerts, from both the
hourly jobs and the live subscriber:

- the per-transaction custody summary, LOW when the transaction is routine and
  HIGH when it raises a concern;
- router whitelist changes (HIGH);
- the hourly position-token backstop (HIGH).

Stale books and issuer-price gaps stay in the InfiniFi group. Severities, alert
history, and the public protocol page do not change. Shadow delivery still goes to
the errors chat.

To use the custody chat:

1. Create the chat and add the default monitoring bot to it.
2. Set `TELEGRAM_CHAT_ID_INFINIFI_CUSTODY=<chat id>` in `/etc/monitoring/.env`
   (or `TELEGRAM_TOPIC_ID_INFINIFI_CUSTODY` for a topic in the shared topics group).
3. Restart the scheduled runner and the subscriber so both read the new value:

   ```sh
   sudo systemctl restart monitoring monitoring-timelock-subscriber
   ```

To switch the alerts to production, which is the InfiniFi group, remove both
variables from `/etc/monitoring/.env` and restart the same two units. Do this once
the summaries have read correctly for real redemptions, subscriptions, and cash
returns. Nothing is replayed: the change only affects alerts sent after the restart.

If Telegram rejects a send to the custody chat, for example because the bot is not
in it, the alert goes to the InfiniFi group instead and the errors chat gets a note
with the reason. A broken custody chat therefore never holds back an alert or the
checks that run after it. A reorg correction is sent to whichever chat took the
original alert.


### Controlled recovery tests

Run each test, then confirm with `report` that the events from the test window
are present, each once, with `changed: 0` unless a reorg happened.

- **Restart:** `sudo systemctl restart monitoring-timelock-subscriber`. The worker
  resumes from its per-chain checkpoints; the outage appears in the report.
- **Backlog:** `sudo systemctl stop monitoring-timelock-subscriber`, wait at least
  an hour (ideally across a known timelock event), then start it. HTTP
  reconciliation drains the gap in chunks of at most `MAX_BLOCK_SPAN` blocks.
- **Disconnect:** kill the WebSocket without stopping the worker:
  `sudo ss -K dst "$(getent hosts indexer.hyperindex.xyz | awk '{print $1}')" dport = 443`.
  The journal shows `WebSocket disconnected ... reconnecting`, then
  `WebSocket subscription live`.

### Settings

Set in `/etc/monitoring/.env`, then restart the unit:

| Variable | Default | Meaning |
|---|---|---|
| `EVENT_SUBSCRIBER_STREAMS` | `timelock` | Streams to follow: `timelock`, `morpho`, `infinifi`, comma-separated |
| `MORPHO_LIVE_DELIVERY` | `shadow` | Live Morpho governance decisions: `shadow` posts them to the internal errors chat (records only without one); `observe` records them only; `production` sends them to the Morpho channel |
| `TIMELOCK_SUBSCRIBER_TRANSPORT` | `both` | `both`, `ws`, or `http` (every stream) |
| `TIMELOCK_SUBSCRIBER_NOTIFY` | `none` | `errors` enables subscriber diagnostics and event notices (needs `TELEGRAM_TOPIC_ID_ERRORS` or `TELEGRAM_CHAT_ID_ERRORS`) |
| `TELEGRAM_CHAT_ID_ENVIO` | errors chat | Chat for indexer-health notices from every subscriber stream: WebSocket outages, stalled heads, and reconcile failure streaks. Shared with the scheduled jobs' Envio failures |
| `TELEGRAM_CHAT_ID_SUBSCRIBER_EVENTS` | errors chat | Telegram group for first-seen event notices and burst summaries where enabled, and change notices from every subscriber stream. `TELEGRAM_TOPIC_ID_SUBSCRIBER_EVENTS` selects a topic instead. Failed sends fall back to the errors chat |
| `TIMELOCK_SUBSCRIBER_RECONCILE_SECONDS` | `60` | HTTP reconcile interval |
| `TIMELOCK_SUBSCRIBER_STALL_SECONDS` | `900` | Indexed head age that counts as stalled |
| `TIMELOCK_SUBSCRIBER_START_LOOKBACK_SECONDS` | `0` | History to backfill on a chain's first run |
| `ENVIO_PASSWORD` | required for the hosted endpoint | Sent as `Authorization: Bearer` on every Envio HTTP request and on the WebSocket upgrade. Without it the endpoint answers 401 |
| `ENVIO_GRAPHQL_WS_URL` | derived | WebSocket URL; defaults to `ENVIO_GRAPHQL_URL` with `wss://` |

To start the pilot over, stop the unit and delete
`/srv/cache/timelock_subscriber.db*` (or `/srv/cache/morpho_subscriber.db*` for
the Morpho stream alone). Checkpoints start again at the indexed head.

---

## SQLite state and cache migration

Alert history and migrated monitor state live in `/srv/cache/monitoring.db`.
SQLite may also create `/srv/cache/monitoring.db-wal` and
`/srv/cache/monitoring.db-shm`; keep all three files local to the VPS and owned
by the deploy user. `deploy/install.sh` installs the `sqlite3` CLI, creates the
database schema, and imports existing text cache files into the `monitor_state`
table.

For the current live host, freeze writes briefly and run the migration once:

```sh
cd /srv/monitoring
git pull --ff-only
uv sync --frozen --extra ai
sudo systemctl stop monitoring
sudo REPO_DIR=/srv/monitoring CACHE_DIR=/srv/cache ./deploy/migrate-file-cache-to-db.sh
sudo systemctl daemon-reload
sudo systemctl start monitoring
sudo systemctl enable --now monitoring-api
```

The migration imports known cache files from `automation/jobs.yaml`, including
`cache-id.txt`, `cache-id-daily.txt`, and `nonces.txt`. It preserves existing
SQLite values by default, so rerunning it is safe. Use `--overwrite` only when
the legacy text files are known to be the source of truth.

Inspect migrated state with:

```sh
sqlite3 /srv/cache/monitoring.db \
  'select namespace, key, value from monitor_state order by namespace, key limit 20;'
```

If rollback is needed, set `CACHE_BACKEND=file` in `/etc/monitoring/.env` and
restart `monitoring`. That makes `utils.cache` use the legacy text files again.
Remove the variable and restart to return to SQLite-backed cache state.

---

## Common failure modes

| Symptom | First thing to check | Likely cause |
|---|---|---|
| `Active: failed` on start | `journalctl -u monitoring -n 50` | Malformed `automation/jobs.yaml` (render-crontab aborts the start), or `/etc/monitoring/.env` missing (the unit refuses to start without it). |
| Telegram suddenly silent | Is `TELEGRAM_BOT_TOKEN_DEFAULT` valid? `LOG_LEVEL=DEBUG` skips sends. | Bot revoked, chat removed bot, or LOG_LEVEL left at DEBUG. |
| One profile never runs | `uv run python -m automation render-crontab` — is its line present? | Profile/task `enabled: false` in jobs.yaml, or its `flock` lock is stuck held by a hung run (restart clears it). |
| `ModuleNotFoundError` / `SyntaxError` after a deploy | `journalctl -u monitoring \| grep 'pre-run uv sync'` | Auto `uv sync` failed or hasn't ticked yet; run `uv sync --frozen --extra ai` by hand. |
| Timelock subscriber restarting in a loop | `journalctl -u monitoring-timelock-subscriber -n 100` | Envio GraphQL unreachable is logged, not fatal; a loop usually means a missing `ENVIO_GRAPHQL_URL` or a watchdog timeout from a hung reconcile. |
| Cache/dedupe acting up | `ls -l /srv/cache` | Wrong perms (must be writable by the runner user) or a corrupt cache file — safe to delete; it re-seeds. |

---

## Where things live

- Source tree: `/srv/monitoring` (owned by the deploy user).
- Python venv: `/srv/monitoring/.venv` (created by `uv sync`).
- Cache / dedupe state: `/srv/cache` (owned by the deploy user; the unit grants
  it via `ReadWritePaths` and sets `CACHE_DIR=/srv/cache`, which `utils.cache`
  resolves every cache file against). A profile only overrides a cache *basename*
  in `automation/jobs.yaml` when it needs an isolated file (e.g. daily).
- SQLite database: `/srv/cache/monitoring.db` plus WAL/shm sidecars.
- Env file: `/etc/monitoring/.env` (mode 0640, root:<deploy-user>;
  operator-supplied, not in git).
- systemd units: `/etc/systemd/system/monitoring.service`,
  `/etc/systemd/system/monitoring-api.service`, and
  `/etc/systemd/system/monitoring-timelock-subscriber.service`, plus the
  `monitoring-code-restart.path` and `monitoring-code-restart.service` units.
- Timelock subscriber inbox: `/srv/cache/timelock_subscriber.db` plus WAL/shm
  sidecars.
- Rendered crontab: `/tmp/crontab` (per-service `PrivateTmp`; regenerated on
  every start).
- Code sync: no separate unit — the `ten_minute` profile's pre-run `git fetch
  origin main` + `git reset --hard origin/main` (`sync_before_run` in
  `jobs.yaml`) every 10 min. The unit grants
  the repo write access via `ReadWritePaths=/srv/cache /srv/monitoring` so the
  sync can update `.git/` under `ProtectSystem=strict`.
