# Alerts API

The alerts API exposes persisted monitoring alerts from the local SQLite
database at `$CACHE_DIR/monitoring.db`. It is read-only.

Production runs it as `monitoring-api.service`, bound to localhost:

```sh
sudo systemctl enable --now monitoring-api
curl http://127.0.0.1:8923/healthz
```

For local testing:

```sh
CACHE_DIR=/tmp/monitoring-cache uv run python -m api
```

## Endpoints

### `GET /healthz`

Returns:

```json
{"status":"ok"}
```

### `GET /v1/alerts`

Returns alert rows ordered newest first.

Common examples:

```sh
curl 'http://127.0.0.1:8923/v1/alerts?limit=10'
curl 'http://127.0.0.1:8923/v1/alerts?source=protocol&limit=50'
curl 'http://127.0.0.1:8923/v1/alerts?protocol=aave&severity=HIGH'
curl 'http://127.0.0.1:8923/v1/alerts?from=2026-06-11T00:00:00Z&to=2026-06-12T00:00:00Z'
```

Query parameters:

- `limit`: rows to return, default `100`, max `500`.
- `cursor`: pagination cursor from the previous response.
- `from`: inclusive timestamp with timezone.
- `to`: exclusive timestamp with timezone.
- `since`: alias for `from`.
- `protocol`: exact protocol filter, for example `aave`.
- `severity`: one of `LOW`, `MEDIUM`, `HIGH`, `CRITICAL`.
- `source`: alert source, commonly `protocol`, `ops_error`, `crash`, or `automation_digest`.

`protocol` and `source` must be 1-64 characters of `A-Z a-z 0-9 _ . : -`. Invalid
values, a malformed `cursor`, or a query string over 2048 characters return `400`.

Example response:

```json
{
  "data": [
    {
      "id": 5021,
      "created_at": "2026-06-11T10:23:45.123456Z",
      "source": "protocol",
      "protocol": "aave",
      "channel": "aave",
      "severity": "LOW",
      "message": "message text",
      "plain_text": false,
      "silent": true,
      "delivery_status": "delivered",
      "delivered_at": "2026-06-11T10:23:45.456789Z",
      "delivery_error": null,
      "metadata": {}
    }
  ],
  "next_cursor": "5021",
  "limit": 100
}
```

For the next page, pass `cursor=<next_cursor>`:

```sh
curl 'http://127.0.0.1:8923/v1/alerts?cursor=5021&limit=100'
```

### `GET /v1/alerts/{id}`

Returns one alert:

```sh
curl http://127.0.0.1:8923/v1/alerts/5021
```

Missing alerts, and ids outside SQLite's 64-bit range, return `404`.

### Request limits

The server applies its own guards behind the proxy:

- **Direct API clients** have a 60-request burst and refill one request per
  second. `/healthz` has its own per-IP bucket at the same rate. Caddy overwrites
  `X-Monitoring-Client-IP` with its resolved client IP. Direct local calls use
  the socket peer when the header is absent.
- **The monitoring website Worker** has a separate shared budget of 600 requests
  per minute with a burst of 600. Caddy assigns this budget only to the Worker
  bearer token. This treats the Worker as one service even when its outbound IPs
  change. Both rate limits return `429` with `Retry-After`.
- **Concurrency** defaults to 16 active API requests. `/healthz` runs outside
  this cap. Caddy limits upstream connections to 24 for the API and 4 for health
  checks. Python admits at most 32 connections before starting handler threads.
  The application responds to overload at either of its caps with `503` and
  `Retry-After: 1`.
- **Socket timeout** is 10 seconds of inactivity per read or write.

Tune the application limits in the systemd unit with
`MONITORING_API_RATE_LIMIT_PER_MINUTE`,
`MONITORING_API_WORKER_RATE_LIMIT_PER_MINUTE`, and
`MONITORING_API_MAX_IN_FLIGHT`. A value of `0` disables the corresponding
request guard. The connection cap still applies.

If a CDN fronts Caddy, configure the CDN's proxy ranges under the global
`servers { trusted_proxies ... }` option. For a proxy that appends to
`X-Forwarded-For`, also enable `trusted_proxies_strict`. Caddy will resolve the
viewer IP and put it in `X-Monitoring-Client-IP` for the API.

### `GET /v1/protocols`

Returns enabled protocol objects from `automation/jobs.yaml`, with the tasks
that monitor each protocol.

```sh
curl http://127.0.0.1:8923/v1/protocols
```

Example response:

```json
{
  "data": [
    {
      "name": "aave",
      "tasks": [
        {
          "name": "aave",
          "script": "protocols/aave/main.py",
          "args": {},
          "profile": "hourly",
          "cron": "5 * * * *"
        }
      ]
    }
  ],
  "count": 1
}
```

### `GET /v1/monitoring`

Returns the structured protocol card metadata from `monitoring.yaml`, used by
the curation website to render what each protocol monitors.

```sh
curl http://127.0.0.1:8923/v1/monitoring
```

Example response:

```json
{
  "version": "1.0",
  "data": [
    {
      "slug": "3jane",
      "display_name": "3Jane",
      "description": "USD3/sUSD3 credit market monitoring on Mainnet",
      "cadence": "Hourly",
      "monitor_count": 11,
      "disabled": false,
      "tasks": ["protocols/3jane/main.py"],
      "monitors": [
        {
          "name": "Price Per Share",
          "description": "USD3 PPS decrease (any drop vs cached prior, CRITICAL) and sUSD3 PPS decrease (HIGH)"
        }
      ]
    }
  ],
  "count": 1
}
```

## Delivery Status

An alert row means a monitor generated an alert. Telegram delivery is tracked
separately:

- `generated`: row inserted before Telegram delivery completed.
- `delivered`: Telegram API call succeeded.
- `failed`: Telegram API call failed.
- `skipped_debug`: `LOG_LEVEL=DEBUG` skipped Telegram delivery.
- `skipped_missing_credentials`: Telegram credentials were missing.
- `not_attempted`: no Telegram attempt was made.

A connection reset, timeout or Telegram 5xx is retried up to twice (after 1s,
then 3s). The Bot API has no idempotency key, so when a retry succeeds after a
failure that may have reached Telegram, the row is `delivered` and
`delivery_error` says the message may have been posted twice. A row that is
`failed` after the retries keeps the last error in `delivery_error`.

## Public Access

Do not expose the Python service directly. Keep it bound to `127.0.0.1` and put
a reverse proxy in front of it. The proxy enforces TLS, authentication, and
request/response timeouts. The stdlib server adds rate limits, concurrency caps,
and an idle timeout (see [Request limits](#request-limits)). It trusts
proxy identity headers from loopback peers, so restrict local access to trusted
processes.

### Caddy (Hetzner VPS)

[`Caddyfile`](./Caddyfile) is a ready-to-use config: it terminates TLS
(auto-provisioned by Caddy), exposes `GET /healthz` publicly for uptime checks,
and gates everything else behind an `Authorization: Bearer <token>` header.

**Minimum version: Caddy 2.11.3.** Older builds bundle a quic-go vulnerable to
the QPACK amplification DoS against HTTP/3 (CVE-2025-64702 / GHSA-g754-hx8w-x2g6,
plus the trailer variant GHSA-vvgj-x9jq-8cj9, fixed in quic-go 0.59.1). The
Caddyfile also turns HTTP/3 off (`servers { protocols h1 h2 }`), so Caddy only
listens on TCP 443.

```sh
# 1. DNS: point an A record (e.g. alerts.example.com) at the VPS public IP.

# 2. Install Caddy >= 2.11.3 (official apt repo; distro packages lag) and drop in the config:
caddy version                    # must be v2.11.3 or later (quic-go >= 0.59.1)
sudo cp /srv/monitoring/deploy/Caddyfile /etc/caddy/Caddyfile

# 3. Provide domain + tokens + ACME email to the caddy service:
sudo systemctl edit caddy        # add, then save:
#   [Service]
#   Environment=ALERTS_API_DOMAIN=alerts.example.com
#   Environment=ALERTS_API_TOKENS=<token1>|<token2>     # pipe-separated, one per consumer
#   Environment=ALERTS_API_WORKER_TOKEN=<token1>        # the monitoring site's existing token
#   Environment=ACME_EMAIL=you@example.com
sudo systemctl restart caddy

# 4. Verify:
curl https://alerts.example.com/healthz                                   # public -> {"status":"ok"}
curl https://alerts.example.com/v1/alerts?limit=5                         # 401 (no token)
curl -H "Authorization: Bearer <token>" https://alerts.example.com/v1/alerts?limit=5
```

When upgrading an existing deployment, install the new Caddyfile and restart
Caddy before restarting the API. Set `ALERTS_API_WORKER_TOKEN` to the same value
as the monitoring website's `MONITORING_API_TOKEN` and keep it in
`ALERTS_API_TOKENS` too. A deployment without the website Worker can leave
`ALERTS_API_WORKER_TOKEN` unset.

### Generating and storing API tokens

`/v1/*` is gated by a bearer token. Any value in the pipe-separated
`ALERTS_API_TOKENS` list is accepted, so each consumer gets its own token and
you revoke one by dropping it from the list.

```sh
openssl rand -hex 32     # generate one token per consumer (run once each)
```

Use exactly `openssl rand -hex 32` — 64 lowercase hex characters. The Caddyfile
rejects any bearer value that isn't 64 hex characters before comparing tokens, so
an empty or unset `ALERTS_API_TOKENS` fails closed; tokens in another format
are refused. Hex also needs no escaping inside Caddy's matcher regex.

**Where to store them:**

- **Source of truth**: your team password manager / secrets vault, one entry per
  consumer labelled with who holds it. Never commit a token to git or write it
  into `deploy/Caddyfile`.
- **On the box**: the pipe-joined list lives only in the caddy systemd override
  (`sudo systemctl edit caddy` → `Environment=ALERTS_API_TOKENS=...`), which is
  root-owned. It is visible via `systemctl show caddy` to root, which is fine for
  an admin-only host. For stricter isolation, put it in a `0600 root:root`
  `EnvironmentFile=` instead.
- **To each consumer**: hand over only their single token, over a secure channel.

**Add / rotate / revoke** — edit the list, then restart Caddy:

```sh
sudo systemctl edit caddy        # add or remove a token in ALERTS_API_TOKENS
sudo systemctl daemon-reload
sudo systemctl restart caddy
```

A `restart` (not `reload`) is required because the tokens live in Caddy's process
environment, which is only read at start — `reload` just re-reads the Caddyfile
from disk. The restart is sub-second; this is a read API and clients retry, so
the blip is harmless. Removing a token invalidates it immediately; the others
keep working. When rotating the website's token, update
`ALERTS_API_WORKER_TOKEN` and the Worker secret as well.

### Firewall (Hetzner)

Hetzner includes baseline L3/L4 DDoS protection at its network edge for free, so
volumetric floods are largely absorbed before reaching the box. Layer the rest:

- **Hetzner Cloud Firewall** (console): allow inbound `22` (SSH), `80` + `443`
  (Caddy/ACME) only, TCP. HTTP/3 is disabled, so leave UDP `443` closed. Never open `8923` — the API must stay localhost-only so the
  only path in is through Caddy's auth.
- On-box `ufw` as defense-in-depth: `ufw allow 22,80,443/tcp && ufw enable`.
- **Rate limiting**: the API rate-limits each client itself (see
  [Request limits](#request-limits)). That runs after Caddy's token check, so
  unauthenticated floods are still Caddy's to absorb. For limits at the edge too,
  enable the commented `rate_limit` blocks in the Caddyfile (needs the
  `caddy-ratelimit` plugin, see the file header), and/or add
  `fail2ban` on `/var/log/caddy/alerts.log` to ban IPs that repeatedly 401 or
  flood.
- Optional: front it with Cloudflare (proxied DNS) for L7 WAF + IP hiding if you
  expect hostile traffic; then restrict the firewall to Cloudflare IP ranges and
  configure Caddy's trusted proxy ranges as described under
  [Request limits](#request-limits).
