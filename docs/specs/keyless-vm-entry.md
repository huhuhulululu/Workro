# Keyless Free-VM Test-Suite Entry

## Implemented Instabox contract

Configure `vm_lease_entry` and `vm_provider_cmd` as described in [the operator guide](../grok-vm.md). `scripts/vm/keyless_entry.py` implements Mode A only. The vendored dispatcher uses `push` and `exec-json` and requires no SSH transport. The JSON contract for other providers still requires a provider-level capability probe.

`VMLeaseAdapter` callers select `KEYLESS_ENV_ALLOWLIST` explicitly. Both process boundaries pass `PATH` and only these operator settings for production Instabox runs.

| Settings | Use |
|---|---|
| `WORKRO_VM_STATE_BASE`, `VM_STATE` | Registry root and private state directory below it |
| `WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX`, `HOME` | macOS Keychain service lookup by the provider |
| `WORKRO_INSTABOX_BIN` | Optional Instabox CLI path |
| `PROVIDER_REPO`, `WORKRO_REPO_POLICY`, `WORKRO_CLOUD_LANE_FILE` | Absolute local repository, legacy policy JSON and cloud-lane table paths |

The adapter supplies `PROVIDER_CMD` from trusted configuration. Neither layer forwards SSH agent variables. Presence of either legacy VM SSH key variable blocks entry. The remote suite runs with a separate empty home.

1. Before contacting the dispatcher, the entry checks the local repository with the vendored `repo_egress_verdict`. Missing or unreadable inputs, local-only matches and unlisted repositories block discovery. The dispatcher independently rechecks mutations and execution.
2. Discovery and `accounts` return one token per line. Intersect the account list with unique `tier == "free"` records from `$WORKRO_VM_STATE_BASE/console/shared.json` under `instabox.accounts`. Exclude accounts with active or malformed epoch markers in `$VM_STATE/cooldown` or `$VM_STATE/quarantine`. Probe `caps <account>` and `slots <account>` only for eligible candidates. Recheck eligibility before reservation.
3. The vendored free-tier contract requires `tier="instabox"`, `accept=true`, `labels=true`, positive integer `max_concurrent` and `max_runtime=false`. Explicit negative egress or routing assertions fail closed. The local policy gate supplies the missing egress attestations. The provider sets server-side `deleteAfterSeconds` to `min((ceil(requested_seconds / 60) + 15) * 60, 7200)`. Requests above 7200 seconds are refused. The default 1800-second request therefore has a 2700-second deletion bound.
4. Commit a `creating` row in `$VM_STATE/vm-sessions/state.sqlite3` with a random local correlation ID, the deletion bound and `correlation_key_supported=0` before `create`. Pass positional account, spec, image, task label, handle and minutes. Omit `--image` unless the lane sets `image` to `template:<id>` or a snapshot ID; Instabox then uses its standard `agent-browser` template instead of a snapshot. Accept a single `m_…` machine ID with optional `image_id=…` snapshot metadata. Hold ambiguous reservations for manual review.
5. `acquire` and `run` accept `--task-id` (a token of up to 48 characters). The task ID supplies the create label. `run` takes `--tarball`, `--timeout` (1–600 seconds) and either `--suite-cmd` or `--vm-accept` for the fixed verification program. `release` deletes the recorded machine once.
6. Instabox `list` emits TSV machine ID, task label and `own` or `foreign`. A label cannot establish correlation. `reconcile` refuses automatic recovery. For an eligible retained reservation, `reconcile --inspect` can report the number of locally owned machines without disclosing identifiers. Even an empty inventory leaves the reservation blocked. The operator must verify the outcome independently.

## Routing

`vm_accept` runs on the live `instabox-vm` lane with `placement: "vm_pro"`, `key: "none"` and `account_lane: "instabox"`. It requires `data_level: "normal"`, an egress-allowed public GitHub repository and a commit reachable from that repository. The keyless entry checks Instabox capacity and selects from free accounts. Routing skips model ratings and gateway readings. `vm_pro` rejects every other node kind.

Use `kind: "vm_accept"` in a handover, put the full 40-character Git SHA in `base_sha` and put the verification shell commands in `acceptance`. Run `intake-handover`, `plan`, `next`, `route` and `dispatch` for that node. Supply the handover path to `dispatch --spec-file`. The driver packages the checkout target and the commands recorded at intake in the existing tar envelope. The entry runs a fixed program that fetches the SHA anonymously over HTTPS, confirms detached `HEAD`, and runs each command from the checkout in the keyless environment.

For `workro-run --task-spec`, set `"type": "vm_accept"` with an `id` and a `verify` list. Set `sha` for a pushed commit or PR head. To verify the commit published by the batch, omit `sha` and declare one normal-data implement predecessor with `depends_on` and its usual dependency evidence. The dependency runner schedules verification after the implement task succeeds and passes its published SHA. An explicit `sha` also supports a standalone verification spec.

The terminal receipt records the pinned `sha`, a pass or fail status, total duration and `verification_results` in command order. Each result has an exit code, duration in milliseconds and a redacted output tail capped at 1,024 bytes. A checkout failure or suite timeout yields an empty result list. Unconfirmed lease cleanup retains the lane reservation for reconciliation.
