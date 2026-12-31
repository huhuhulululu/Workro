# live-board

A read-only board for the operator machine. It shows Workro runs, seat occupancy, and bot items
on one page, and it only listens on the loopback interface.

| File | Purpose |
| --- | --- |
| `live_board_server.py` | The HTTP server (Python 3.9+, standard library only). |
| `index.html` | Default single-page UI served on `/` and `/index.html` (override with `--ui-file`). |
| `live-board-ctl.sh` | Start, stop, status, smoke test, and LaunchAgent plist output. |
| `routing_config_store.py` | Atomic store behind the optional routing config API. |

`GET /` and `GET /index.html` serve `scripts/live-board/index.html` by default (or the path passed to `--ui-file`); `smoke --ephemeral` uses a small synthetic page for its own run. If the configured UI file is missing, `GET /` answers 404 while every API route still works.

## Configuration

Every setting comes from `live-board.json` in the Workro config directory (`WORKRO_CONFIG_DIR`,
or `--workro-config`). Copy `config/live-board.example.json`, edit it, and keep the directory at
mode 0700 and the file at 0600.

The start fails closed. A missing file, wrong mode, symbolic link, invalid JSON, unknown or
missing key, or a bind host that is not loopback stops the server with exit code 2. The message
names only the file, the field, and a reason code; it never repeats a config value. There are no
built-in defaults to fall back to.

Server options override single values for one run: `--host`/`--bind`, `--port`,
`--allowed-hosts`, `--workro-bin`, `--orca-cmd`, `--ui-file`, `--cache-ttl`,
`--collection-budget`, `--catalog-file`, `--workro-src`, `--once-json` (print one snapshot and
exit), and `--enable-routing-write`. Overrides pass the same checks as the file.

## Control script

```
live-board-ctl.sh <start|stop|restart|status|smoke|print-plist> [options]
```

| Option | Environment | Meaning |
| --- | --- | --- |
| `--host` | `LIVE_BOARD_HOST` | Loopback bind host. Anything else is refused. |
| `--port` | `LIVE_BOARD_PORT` | Port, 1..65535. |
| `--state-dir` | `LIVE_BOARD_STATE_DIR` | Holds `server.pid`, `server.log`, and `ctl.lock`. |
| `--workro-config` | `LIVE_BOARD_WORKRO_CONFIG` | Config directory with `live-board.json`. |
| `--enable-routing-write` / `--disable-routing-write` | `LIVE_BOARD_ENABLE_ROUTING_WRITE` | Routing config API, off by default. |
| `--ephemeral` | | `smoke` only: test a throwaway server. |
| | `LIVE_BOARD_SERVER_SCRIPT` | Another path to the server script. |

Options win over the environment, which wins over `live-board.json`. The script loads the file
through the same loader as the server and stops if it is rejected.

- The state directory is 0700; the pid file, log, and lock pid file are 0600.
- `ctl.lock` is a directory lock. A lock whose holder no longer exists is cleared.
- `server.pid` records the pid, port, and process start time. `stop` signals the process only
  when its command line still names `live_board_server.py` with that port and its start time
  matches. Otherwise it removes the stale file and sends nothing.
- `status` exits 0 when running (also when launchd runs the configured label) and 3 when stopped.
- `smoke` checks the running service. `smoke --ephemeral` builds a private temporary directory
  with a synthetic config, stub commands, and a synthetic page, checks `--once-json`, starts a
  server on a free loopback port, checks the routes, guards, and headers, and removes everything.

### LaunchAgent

`print-plist` writes a LaunchAgent plist to standard output and touches nothing else. It uses the
label, host, port, and state directory from the config and writes home-relative paths with a
literal `$HOME`. The routing config API stays off unless `--enable-routing-write` is given.

macOS launchd does not expand `$HOME`. Install in two steps: load the output with `plistlib`,
replace every literal `$HOME` with the real absolute home path, write the result into the
LaunchAgents folder, then load it with `launchctl`. The `PATH` entry must reach `agy`, `claude`,
`cursor-agent`, `grok`, `codex`, and `orca`, or `workro doctor` cannot find them under launchd.

With a `grok-vm` lane, also add the non-secret doctor prerequisite locations to
`EnvironmentVariables`: `PROVIDER_CMD`, `LEGION_CLOUD_LANE_FILE` or `WORKRO_CLOUD_LANE_FILE`,
`WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX` or `WORKRO_INSTABOX_KEY_DIR`, and
`WORKRO_VM_STATE_BASE`. During a staged check the store still points `WORKRO_CONFIG_DIR` at its
private stage.

## API v1 (frozen)

| Route | Result |
| --- | --- |
| `GET`/`HEAD` `/`, `/index.html` | The page file, or 404 JSON when it is absent. |
| `GET`/`HEAD` `/api/health` | `ok`, `read_only`, `schema_version`, `routing_config_api`, `uptime_s`, `host`. |
| `GET`/`HEAD` `/api/snapshot` | The snapshot. `?refresh=1` (`true`, `yes`) forces a new one, at most every 500 ms. |
| `GET` `/api/routing-config`, `/api/routing-config/catalog` | Only with the routing config API on; otherwise 404. |
| `POST` `/api/routing-config/save`, `/rollback` | Only with the routing config API on; otherwise 403. |
| Any other method or `POST` path | 405 with `Allow: GET, HEAD`. |

The snapshot has `schema_version`, `generated_at`, `cached`, `cache_age_ms`, `read_only`, `host`,
`summary`, `planes`, `anomalies`, `mainline`, `routing`, and `sources`. Planes follow the fixed
canonical order: `local`, `claude_cloud`, `codex_cloud` (default label `GPT 云端`),
`cursor_cloud`, `agy_cloud`, `agy_native_cloud` (default label `AGY 原生云端`), `remote-a`,
`vm_free`, and `vm_pro`. Pure vendor cloud planes (`claude_cloud`, `codex_cloud`, `cursor_cloud`,
`agy_native_cloud`) report `uncapped: true` when live without an explicit lane or cloud cap, and
`disabled` when no live lane is configured. `summary.anomalies_count` equals the length of
`anomalies`, and `summary.needs_you_total` equals the length of `mainline.needs_you`. Anomaly
kinds are `seat_full_starvation`, `awaiting_files_lock`, `rework_churn`, `stale_waiting`,
`needs_you_overdue`, and `source_degraded`.

Each source (run files, `workro occupancy show`, and one item list per bot) is collected in its
own slot under the configured budget. A remote bot gets at most 2.5 seconds. A slow or failing
source is reported in `sources.errors` and as `source_degraded`; the rest of the snapshot is
still served. Snapshots are cached for the configured time, and concurrent requests share one
collection.

## Security

- **Loopback only.** The server binds `127.0.0.1`, `::1`, or `localhost` and refuses any other
  address before opening a socket.
- **Five headers on every response**, including errors: `Content-Security-Policy`,
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`,
  and `Cache-Control: no-store`.
- **Host guard.** Exactly one `Host` header, which must be loopback, an exact `allowed_hosts`
  entry, or a strict subdomain of an `allowed_host_suffixes` entry. A bare suffix or a wildcard
  is refused with 403.
- **Cross-site reads.** A request marked `Sec-Fetch-Site: cross-site` gets 403. The one
  exception is a top-level navigation to the page itself.
- **Redaction.** Text from runs and items has control characters removed and token, key block,
  bearer, mail address, account id, record number, home and temporary path, private address, and
  private host name shapes replaced. A pull request link is shown only when it is a plain GitHub
  pull request URL. The board never reads `goal.md` or an item description, and it drops the
  ledger `account` field.

### Routing config API

The API is off by default. With `--enable-routing-write`, a write must pass six gates in order:

1. One `Host` header that passes the host guard.
2. One `Sec-Fetch-Site: same-origin`, and at most one `Sec-Fetch-Mode` of `cors` or `same-origin`.
3. One `Origin` with no path, query, fragment, or user part, equal to `Host`. Any host that is
   not loopback must use `https`.
4. No `Transfer-Encoding`; one `Content-Type: application/json` (UTF-8 only); one numeric
   `Content-Length` from 1 to 262144.
5. One `X-Live-Board-CSRF` header matching the in-memory token from `GET /api/routing-config`.
6. A strict JSON object body: no duplicate keys, no NaN or Infinity.

A write also needs a precondition: `If-Match` with the target's strong ETag,
`expected_version_sha256`, or `expected_revision`. Without one the answer is 428; a stale one
gives 409.

`save` takes `target` (`routing` or `lanes`) and either a complete `doc` or a patch: `ratings`
and `disabled_models` (full replacement lists) for routing, or `lane_status` (lane id to status)
for lanes. `rollback` takes `target` and optionally `backup_name` or `backup_ts`; with neither it
restores the newest backup.

Each change is a single-file atomic transaction and passes three checks against a private staged
copy before the live file is replaced: built-in rules, a bounded `workro doctor`, and the real
routing preflight. Adding or removing a rating, or changing a locked rating field, is refused by
design with 422 `immutable_rating_field`. The stage receives only an allowlist of config files
(including `legacy-repo-policy.json` when referenced). `config.json` is never copied whole: only
allowlisted non-secret keys (`vm_provider_cmd`, gateway snapshot settings, `agy_quota_*`, and
`legacy_repo_policy_path`) are staged, so `workro doctor` can validate lanes and policies without
seeing secrets.

### Threat model

The board runs on a trusted operator machine and follows `docs/SECURITY.md`. It defends against
other web pages in the operator's browser (cross-site reads, forged writes, DNS rebinding through
the host guard), against accidental exposure on a network interface, and against leaking secrets
or private paths through displayed text. It does not defend against a hostile local user or a
modified local file system.
