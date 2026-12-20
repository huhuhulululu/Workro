"""Scenario-table tests for workro.vm_adapter (task wk-vm-cases).

Rows exercised here: lease acquire/release, concurrency cap signaling, unknown
occupancy (rc=5 / ambiguous), cooldown after 401/403/429, and refusal after an
ambiguous create path that must not be mapped to denied/cooling_down (slot release
semantics stay with the external entry). Shell lease-script internals (flock,
reconcile, free-breaker, effective_cap math) are out of scope for this thin adapter.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest

from tests import config_test_dir
from tests.test_keyless_entry import (
    REPO_ROOT,
    _default_provider_cfg,
    _make_tarball,
    _read_provider_calls,
    _repo_env,
    _write_adapter_config,
    _write_fake_provider,
)
from tests.test_vm_adapter import _read_calls, _write_fake_entry
from workro.vm_adapter import KEYLESS_ENV_ALLOWLIST, LeaseResult, RunResult, VMLeaseAdapter


class CapSimulatingEntry:
    """Minimal external entry stub that enforces a synthetic live cap."""

    @staticmethod
    def install(root: Path, *, cap: int, name: str = "cap-entry") -> Path:
        state = root / f"{name}-state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "cap").write_text(f"{cap}\n", encoding="utf-8")
        entry = root / name
        (state / "slots").mkdir(parents=True, exist_ok=True)
        claim_slot = f"{shlex.quote(sys.executable)} -c 'import os, sys; os.mkdir(sys.argv[1])'"
        entry.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            f'ST="{state}"\n'
            'cmd="${1:-}"\n'
            'shift || true\n'
            'printf \'%s\\n\' "$cmd $*" >> "$ST/calls.log"\n'
            'cap=$(cat "$ST/cap")\n'
            'case "$cmd" in\n'
            "  acquire)\n"
            '    i=1\n'
            '      found=""\n'
            '    while [ "$i" -le "$cap" ]; do\n'
            f'      if {claim_slot} "$ST/slots/$i" 2>/dev/null; then\n'
            '        found="$i"\n'
            "        break\n"
            "      fi\n"
            '      i=$((i + 1))\n'
            "    done\n"
            '    if [ -z "$found" ]; then\n'
            '      printf \'%s\\n\' \'{"status":"cooling_down","reason":"pool_saturated"}\'\n'
            "      exit 3\n"
            "    fi\n"
            '    h="lease-slot-$found"\n'
            '    printf \'%s\\n\' "$h" > "$ST/slots/$found.handle"\n'
            '    printf \'%s\\n\' "{\\"status\\":\\"leased\\",\\"handle\\":\\"$h\\",\\"http_status\\":202}"\n'
            "    exit 0\n"
            "    ;;\n"
            "  release)\n"
            '    h="${1:-}"\n'
            '    i=1\n'
            '    while [ "$i" -le "$cap" ]; do\n'
            '      if [ -f "$ST/slots/$i.handle" ] && [ "$(cat "$ST/slots/$i.handle")" = "$h" ]; then\n'
            '        rm -rf "$ST/slots/$i"\n'
            "        break\n"
            "      fi\n"
            '      i=$((i + 1))\n'
            "    done\n"
            '    printf \'%s\\n\' \'{\\"status\\":\\"released\\",\\"http_status\\":204}\'\n'
            "    exit 0\n"
            "    ;;\n"
            "  *) exit 2 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        entry.chmod(0o755)
        cfg = root / f"{name}-cfg"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.json").write_text(
            json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8"
        )
        return cfg


class VmLeaseScenarioTableTests(unittest.TestCase):
    def test_scenario_acquire_leased_202_then_release_released(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [
                    (0, json.dumps({"status": "leased", "handle": "lease-s01", "http_status": 202})),
                    (0, json.dumps({"status": "released", "http_status": 204})),
                ],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            got = adapter.acquire(args=["--task", "synth-long"])
            self.assertEqual(got, LeaseResult("leased", handle="lease-s01", http_status=202))
            rel = adapter.release(got)
            self.assertEqual(rel.status, "released")
            self.assertEqual(rel.handle, "lease-s01")
            # Knock-out: treating 202 acquire as unknown would skip release and leave one acquire call.
            self.assertEqual(_read_calls(state_dir), [
                "[acquire][--task][synth-long]",
                "[release][lease-s01]",
            ])

    def test_scenario_entry_cap_rc3_maps_cooling_down_not_leased(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir = CapSimulatingEntry.install(root, cap=2)
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            self.assertEqual(adapter.acquire().status, "leased")
            self.assertEqual(adapter.acquire().status, "leased")
            saturated = adapter.acquire()
            # Knock-out: mapping pool saturation to leased would let a third handle slip through.
            self.assertEqual(saturated.status, "cooling_down")
            self.assertIsNone(saturated.handle)

    def test_scenario_concurrent_acquires_never_exceed_entry_cap(self) -> None:
        with config_test_dir() as tmp:
            self._assert_concurrent_acquire_cap(Path(tmp))

    def test_scenario_concurrent_acquires_ignore_mkdir_false_success(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            mkdir = bin_dir / "mkdir"
            mkdir.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "try:\n"
                "    os.mkdir(sys.argv[1])\n"
                "except FileExistsError:\n"
                "    if not os.path.isdir(sys.argv[1]):\n"
                "        raise\n",
                encoding="utf-8",
            )
            mkdir.chmod(0o755)
            env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}"}
            for round_index in range(5):
                with self.subTest(round=round_index):
                    self._assert_concurrent_acquire_cap(root / f"round-{round_index}", env=env)

    def _assert_concurrent_acquire_cap(self, root: Path, *, env=None) -> None:
        cfg_dir = CapSimulatingEntry.install(root, cap=2)
        adapters = [VMLeaseAdapter(config_dir=cfg_dir, env=env) for _ in range(5)]
        barrier = threading.Barrier(5)
        outcomes: list[LeaseResult] = []
        lock = threading.Lock()

        def worker(adapter: VMLeaseAdapter) -> None:
            barrier.wait()
            result = adapter.acquire()
            with lock:
                outcomes.append(result)

        threads = [threading.Thread(target=worker, args=(adapter,)) for adapter in adapters]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        statuses = [result.status for result in outcomes]
        self.assertEqual(sorted(statuses), ["cooling_down"] * 3 + ["leased"] * 2)
        self.assertEqual({result.handle for result in outcomes if result.status == "leased"}, {"lease-slot-1", "lease-slot-2"})

    def test_scenario_unknown_rc5_not_denied_or_cooling(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, _ = _write_fake_entry(
                Path(tmp),
                [(5, json.dumps({"status": "unknown", "reason": "sent_unknown"}))],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            res = adapter.acquire()
            self.assertEqual(res.status, "unknown")
            # Knock-out: mis-labeling unknown occupancy as denied/cooling_down hides retained slots.
            self.assertNotIn(res.status, ("denied", "cooling_down"))

    def test_scenario_repeat_acquire_after_unknown_delegates_to_entry(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [
                    (5, json.dumps({"reason": "post_sent_unknown"})),
                    (0, json.dumps({"status": "leased", "handle": "lease-after-unknown"})),
                ],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            self.assertEqual(adapter.acquire().status, "unknown")
            self.assertEqual(
                adapter.acquire(),
                LeaseResult("leased", handle="lease-after-unknown"),
            )
            # Knock-out: adapter remembering a synthetic free slot would not call acquire twice.
            self.assertEqual(_read_calls(state_dir), ["[acquire]", "[acquire]"])

    def test_scenario_http_408_and_409_acquire_unknown_not_denied(self) -> None:
        cases = (
            ("408", (5, json.dumps({"http_status": 408}))),
            ("409", (5, json.dumps({"http_status": 409}))),
        )
        for label, resp in cases:
            with self.subTest(http=label), config_test_dir() as tmp:
                cfg_dir, _, _ = _write_fake_entry(Path(tmp), [resp])
                res = VMLeaseAdapter(config_dir=cfg_dir).acquire()
                self.assertEqual(res.status, "unknown")
                # Knock-out: classifying 408/409 as denied would imply the slot was released.
                self.assertNotEqual(res.status, "denied")

    def test_scenario_clean_first_429_acquire_cooling_down_without_handle(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [(3, json.dumps({"http_status": 429, "status": "cooling_down", "reason": "rate_limit"}))],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            res = adapter.acquire()
            self.assertEqual(res.status, "cooling_down")
            self.assertIsNone(res.handle)
            self.assertEqual(res.http_status, 429)
            self.assertEqual(_read_calls(state_dir), ["[acquire]"])

    def test_scenario_cooldown_window_acquire_stays_cooling_until_entry_recovers(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [
                    (3, json.dumps({"http_status": 429, "status": "cooling_down"})),
                    (3, json.dumps({"status": "cooling_down", "reason": "still_cooling"})),
                    (0, json.dumps({"status": "leased", "handle": "lease-post-cool"})),
                ],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            self.assertEqual(adapter.acquire().status, "cooling_down")
            self.assertEqual(adapter.acquire().status, "cooling_down")
            self.assertEqual(adapter.acquire().status, "leased")
            # Knock-out: adapter-local cooldown would block the third call without touching entry.
            self.assertEqual(len(_read_calls(state_dir)), 3)

    def test_scenario_clean_401_403_acquire_cooling_down(self) -> None:
        for code in (401, 403):
            with self.subTest(http=code), config_test_dir() as tmp:
                cfg_dir, _, _ = _write_fake_entry(
                    Path(tmp),
                    [(4, json.dumps({"http_status": code, "status": "cooling_down"}))],
                )
                res = VMLeaseAdapter(config_dir=cfg_dir).acquire()
                self.assertEqual(res.status, "cooling_down")
                self.assertEqual(res.http_status, code)

    def test_scenario_ambiguous_refusal_401_429_not_cooling_or_denied(self) -> None:
        cases = (
            ("401", (4, json.dumps({"ambiguous": True, "http_status": 401}))),
            ("429", (3, json.dumps({"ambiguous": True, "http_status": 429}))),
        )
        for label, resp in cases:
            with self.subTest(http=label), config_test_dir() as tmp:
                res = VMLeaseAdapter(
                    config_dir=_write_fake_entry(Path(tmp), [resp])[0],
                ).acquire()
                self.assertEqual(res.status, "unknown")
                # Knock-out: mapping ambiguous refusal to cooling_down/denied implies lease released.
                self.assertNotIn(res.status, ("cooling_down", "denied"))

    def test_scenario_clean_vs_ambiguous_401_contrast(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            clean_cfg, _, _ = _write_fake_entry(
                root,
                [(4, json.dumps({"http_status": 401, "status": "cooling_down"}))],
                name="clean-401",
            )
            ambig_cfg, _, _ = _write_fake_entry(
                root,
                [(4, json.dumps({"ambiguous": True, "http_status": 401}))],
                name="ambig-401",
            )
            clean = VMLeaseAdapter(config_dir=clean_cfg).acquire()
            ambig = VMLeaseAdapter(config_dir=ambig_cfg).acquire()
            self.assertEqual(clean.status, "cooling_down")
            self.assertEqual(ambig.status, "unknown")

    def test_scenario_after_unknown_post_refusal_sequence_stays_unknown(self) -> None:
        """503×3 then auth refusal with ambiguous must not look like a clean release."""
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [
                    (5, json.dumps({"http_status": 503})),
                    (5, json.dumps({"http_status": 503})),
                    (5, json.dumps({"http_status": 503})),
                    (4, json.dumps({"ambiguous": True, "http_status": 401})),
                ],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            for _ in range(3):
                self.assertEqual(adapter.acquire().status, "unknown")
            late = adapter.acquire()
            self.assertEqual(late.status, "unknown")
            self.assertNotEqual(late.status, "cooling_down")
            self.assertEqual(len(_read_calls(state_dir)), 4)

    def test_scenario_unknown_acquire_release_guard_skips_entry(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [(5, json.dumps({"http_status": 503, "reason": "slot_retained"}))],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            unknown = adapter.acquire()
            self.assertEqual(unknown.status, "unknown")
            self.assertEqual(adapter.release(unknown).status, "unknown")
            # Knock-out: attempting release on unknown must not tell entry to drop the slot.
            self.assertEqual(_read_calls(state_dir), ["[acquire]"])

    def test_scenario_release_after_leased_ambiguous_refusal_stays_unknown(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(
                Path(tmp),
                [
                    (0, json.dumps({"status": "leased", "handle": "lease-hold"})),
                    (4, json.dumps({"ambiguous": True, "http_status": 401})),
                ],
            )
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            lease = adapter.acquire()
            self.assertEqual(lease.status, "leased")
            rel = adapter.release(lease)
            self.assertEqual(rel.status, "unknown")
            self.assertNotEqual(rel.status, "cooling_down")
            self.assertEqual(_read_calls(state_dir), ["[acquire]", "[release][lease-hold]"])

    def test_scenario_queue_timeout_rc3_denied_status_maps_unknown_not_leased(self) -> None:
        with config_test_dir() as tmp:
            cfg_dir, _, _ = _write_fake_entry(
                Path(tmp),
                [(3, json.dumps({"status": "denied", "reason": "wait_timeout"}))],
            )
            res = VMLeaseAdapter(config_dir=cfg_dir).acquire()
            self.assertEqual(res.status, "unknown")
            self.assertIsNone(res.handle)

    def test_scenario_keyless_mode_a_acquire_run_release_end_to_end(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            tarball = _make_tarball(root / "suite.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                **_repo_env(root),
                "VM_STATE": str(root / "vm-state"),
            }
            adapter = VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            lease = adapter.acquire()
            self.assertEqual(lease.status, "leased")
            run_res = adapter.run(
                lease,
                ["--tarball", str(tarball), "--suite-cmd", "echo ok"],
                suite_timeout=60,
            )
            self.assertEqual(run_res.status, "exited")
            self.assertEqual(run_res.exit_code, 0)
            rel = adapter.release(lease)
            self.assertEqual(rel.status, "released")
            actions = [c["argv"][1] for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2]
            self.assertEqual(actions, ["caps", "accounts", "caps", "slots", "create", "push", "exec-json", "delete"])

    def test_scenario_keyless_run_429_persists_cooldown_and_skips_release_delete(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            tarball = _make_tarball(root / "suite.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                **_repo_env(root),
                "VM_STATE": str(root / "vm-state"),
            }
            adapter = VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            lease = adapter.acquire()
            self.assertEqual(lease.status, "leased")

            cfg["exec_json"] = {"rc": 3, "doc": {"status": "error", "http_status": 429}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30)
            self.assertEqual(res.status, "error")
            self.assertEqual(res.http_status, 429)

            rel = VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST).release(lease)
            self.assertEqual(rel.status, "unknown")
            self.assertEqual(rel.http_status, 429)
            actions = [c["argv"][1] for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2]
            self.assertNotIn("delete", actions)
            self.assertEqual(VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST).acquire().status, "cooling_down")

    def test_scenario_keyless_legacy_key_refused_with_zero_provider_calls(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            cfg_dir = _write_adapter_config(root, provider_cmd=provider)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                **_repo_env(root),
                "VM_STATE": str(root / "vm-state"),
                "WORKRO_VM_SSH_KEY": "/tmp/forbid-me",
            }
            adapter = VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
            self.assertEqual(adapter.acquire(), LeaseResult("denied", reason="legacy_ssh_key_forbidden"))
            self.assertEqual(
                adapter.run(LeaseResult("leased", handle="h-1"), suite_timeout=30),
                RunResult(status="error", error="legacy_ssh_key_forbidden"),
            )
            self.assertEqual(_read_provider_calls(p_state), [])

    def test_scenario_lanes_json_registers_instabox_vm_and_grok_vm_unprobed(self) -> None:
        from workro import schema
        lanes_doc = json.loads((REPO_ROOT / "config" / "lanes.json").read_text(encoding="utf-8"))
        self.assertTrue(schema.validate(lanes_doc, schema.LANES))
        by_id = {lane["id"]: lane for lane in lanes_doc["lanes"]}

        self.assertIn("instabox-vm", by_id)
        ib = by_id["instabox-vm"]
        self.assertEqual(ib["status"], "entry_present_unprobed")
        self.assertEqual(ib["placement"], "vm_pro")
        self.assertEqual(ib["entry"], "scripts/vm/keyless_entry.py")
        self.assertNotEqual(ib["status"], "live")
        self.assertNotEqual(ib["key"], "direct")

        self.assertIn("grok-vm", by_id)
        gv = by_id["grok-vm"]
        self.assertEqual(gv["agent"], "grok")
        self.assertEqual(gv["account_lane"], "grok")
        self.assertEqual(gv["placement"], "vm_pro")
        self.assertEqual(gv["status"], "entry_present_unprobed")
        self.assertEqual(gv["entry"], "scripts/vm/keyless_entry.py")
        self.assertNotEqual(gv["status"], "live")
        self.assertNotEqual(gv["key"], "direct")
        self.assertIn("normal only", gv["probe"])
        self.assertIn("cap 2", gv["probe"])
        self.assertIn("no long-lived GitHub or owner credentials", gv["probe"])

    def test_scenario_provider_rc5_trips_vm_plane_breaker_only_other_planes_route_no_exit_23(self) -> None:
        from tests.test_vm_adapter import _init_test_git_repos, _write_writer_config
        from workro.lane_contract import Attempt
        from workro.vm_adapter import VM_PLANE, VMPlaneBreaker, VMWriterAdapter

        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            state_base = root / "vm-breaker-state"
            breaker = VMPlaneBreaker(state_base=state_base, cooldown_s=300, threshold=1)

            # Before any rc=5, all planes route cleanly.
            for plane in ("vm", "cloud", "remote", "local"):
                self.assertTrue(breaker.can_route_plane(plane, now=1000))

            # rc=3 and rc=4 (skip_account) must NOT trip the VM-plane breaker.
            st_rc3 = breaker.record_provider_rc(3, now=1000)
            self.assertEqual(st_rc3.classification, "skip_account")
            self.assertFalse(st_rc3.open)
            self.assertTrue(breaker.can_route_plane(VM_PLANE, now=1000))
            st_rc4 = breaker.record_provider_rc(4, now=1001)
            self.assertEqual(st_rc4.classification, "skip_account")
            self.assertFalse(st_rc4.open)
            self.assertTrue(breaker.can_route_plane(VM_PLANE, now=1001))

            # rc=5 from VM entry during execute trips VM plane breaker ONLY (no global abort / no exit 23).
            cfg_dir, _, state_dir = _write_fake_entry(
                root,
                [
                    (5, json.dumps({"status": "unknown", "http_status": 503})),
                    (0, json.dumps({"status": "leased", "handle": "h-should-not-run"})),
                ],
            )
            _write_writer_config(cfg_dir)
            writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir), breaker=breaker)
            a1 = Attempt("instabox-vm", "task-rc5", 1, base_sha, 1200.0, 1000.0, "tok-rc5-1")
            res1 = writer.execute(
                a1,
                task={"task_text": "Edit src/app.py", "verify_commands": []},
                branch_out="workro/task-rc5-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 1010.0,
            )
            self.assertEqual(res1.status, "breaker_tripped")
            self.assertEqual(res1.reason, "vm_plane_breaker_open")
            self.assertTrue(res1.fallthrough)
            self.assertFalse(res1.global_abort)
            self.assertIsNotNone(res1.breaker_status)
            self.assertTrue(res1.breaker_status.open)
            self.assertEqual(res1.breaker_status.plane, "vm")
            self.assertEqual(res1.breaker_status.tripped_by_rc, 5)

            # Confirm vendored free-breaker.sh actually wrote its 2-line state file on disk.
            self.assertTrue(breaker.state_file.is_file())
            lines = breaker.state_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertGreaterEqual(int(lines[0]), 1310)

            # VM plane is closed while cloud/remote/local planes keep routing!
            self.assertFalse(breaker.can_route_plane("vm", now=1020))
            for other_plane in ("cloud", "remote", "local"):
                self.assertTrue(breaker.can_route_plane(other_plane, now=1020))

            sample_lanes = [
                {"id": "instabox-vm", "placement": "vm_pro"},
                {"id": "grok-vm", "placement": "vm_pro"},
                {"id": "cursor-cloud", "placement": "cursor_cloud"},
                {"id": "codex-remote", "placement": "remote-a"},
                {"id": "codex-local", "placement": "local"},
            ]
            routable, skipped = breaker.filter_routable_lanes(sample_lanes, now=1020)
            self.assertEqual([x["id"] for x in routable], ["cursor-cloud", "codex-remote", "codex-local"])
            self.assertEqual([x["lane_id"] for x in skipped], ["instabox-vm", "grok-vm"])
            self.assertTrue(all(x["reason"] == "vm_plane_breaker_open" for x in skipped))

            # Second VM execute while breaker open makes ZERO additional entry calls.
            a2 = Attempt("instabox-vm", "task-rc5-next", 1, base_sha, 1200.0, 1000.0, "tok-rc5-2")
            res2 = writer.execute(
                a2,
                task={"task_text": "Edit src/app.py", "verify_commands": []},
                branch_out="workro/task-rc5-next-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 1020.0,
            )
            self.assertEqual(res2.status, "breaker_open")
            self.assertTrue(res2.fallthrough)
            self.assertFalse(res2.global_abort)
            self.assertEqual(len(_read_calls(state_dir)), 1)

            # After cooldown expires, free-breaker.sh auto-recovers the VM plane.
            self.assertTrue(breaker.can_route_plane("vm", now=1320))

            # rc=5 during run also trips VM-plane breaker only, releases lease, and never triggers global abort.
            run_cfg, _, run_state = _write_fake_entry(
                root,
                [
                    (0, json.dumps({"status": "leased", "handle": "h-run-rc5"})),
                    (5, json.dumps({"status": "error", "error": "provider_5xx"})),
                    (0, json.dumps({"status": "released"})),
                ],
                name="run-rc5-entry",
            )
            _write_writer_config(run_cfg)
            run_writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=run_cfg), breaker=breaker)
            a3 = Attempt("instabox-vm", "task-run-rc5", 1, base_sha, 1500.0, 1320.0, "tok-rc5-3")
            res3 = run_writer.execute(
                a3,
                task={"task_text": "Edit src/app.py", "verify_commands": []},
                branch_out="workro/task-run-rc5-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 1330.0,
            )
            self.assertEqual(res3.status, "breaker_tripped")
            self.assertTrue(res3.released)
            self.assertFalse(res3.global_abort)
            self.assertFalse(breaker.can_route_plane("vm", now=1335))
            self.assertTrue(breaker.can_route_plane("cloud", now=1335))
            self.assertEqual(len(_read_calls(run_state)), 3)


INSTABOX_PROVIDER = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "providers" / "instabox.sh"


class InstaboxCapsRouteOrderTests(unittest.TestCase):
    """`instabox.sh caps` route_rank / route_order_ok against a synthetic shared registry."""

    ACCT = "acct-synth"

    def _caps(self, instabox_section) -> dict:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "state").mkdir()
            section = dict(instabox_section) if isinstance(instabox_section, dict) else instabox_section
            if isinstance(section, dict):
                section.setdefault("accounts", [{"id": self.ACCT, "tier": "pro", "manual_cap": 1}])
            shared = root / "shared.json"
            shared.write_text(json.dumps({"instabox": section}), encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH") or "/usr/bin:/bin",
                "HOME": str(root),
                "TMPDIR": str(root),
                "LANG": "C",
                "VM_TEST_API": "http://127.0.0.1:9",
                "VM_STATE": str(root / "state"),
                "VM_SHARED": str(shared),
            }
            proc = subprocess.run(
                ["bash", str(INSTABOX_PROVIDER), "caps", self.ACCT],
                cwd=str(root), env=env, capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_null_quota_route_is_treated_as_missing(self) -> None:
        caps = self._caps({"quota_route": None})
        self.assertIsNone(caps["route_rank"])
        self.assertIs(caps["route_order_ok"], True)

    def test_missing_quota_route_is_ok_without_rank(self) -> None:
        caps = self._caps({})
        self.assertIsNone(caps["route_rank"])
        self.assertIs(caps["route_order_ok"], True)

    def test_valid_quota_route_reports_rank(self) -> None:
        caps = self._caps({"quota_route": ["acct-other", self.ACCT]})
        self.assertEqual(caps["route_rank"], 1)
        self.assertIs(caps["route_order_ok"], True)
        caps = self._caps({"quota_route": ["acct-other"]})
        self.assertIsNone(caps["route_rank"])
        self.assertIs(caps["route_order_ok"], True)

    def test_malformed_quota_route_stays_not_ok(self) -> None:
        cases = {
            "string": {"quota_route": self.ACCT},
            "number": {"quota_route": 3},
            "object": {"quota_route": {"0": self.ACCT}},
            "false": {"quota_route": False},
            "null_entry": {"quota_route": [None]},
            "bad_entry": {"quota_route": ["bad id!"]},
            "numeric_entry": {"quota_route": [self.ACCT, 7]},
        }
        for name, section in cases.items():
            with self.subTest(case=name):
                caps = self._caps(section)
                self.assertIsNone(caps["route_rank"])
                self.assertIs(caps["route_order_ok"], False)

    def test_non_object_instabox_stays_not_ok(self) -> None:
        for section in (None, [], "x"):
            with self.subTest(instabox=section):
                caps = self._caps(section)
                self.assertIsNone(caps["route_rank"])
                self.assertIs(caps["route_order_ok"], False)


if __name__ == "__main__":
    unittest.main()
