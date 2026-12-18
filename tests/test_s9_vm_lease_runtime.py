"""Tests that VM writer and vm_accept lease runtime follows the dispatch deadline.

All tests run strictly offline against the real scripts/vm/keyless_entry.py with a
fake instabox provider, a temporary state directory, and synthetic git fixtures.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_remote_dispatch import write_repo_policy
from tests.test_keyless_entry import _default_provider_cfg, _write_fake_provider
from tests.test_vm_adapter import _init_test_git_repos
from workro import exec_local, remote_dispatch, rule_bundle, vm_adapter
from workro.lane_contract import Attempt
from workro.ledger import Ledger
from workro.vm_adapter import (
    KEYLESS_ENV_ALLOWLIST,
    VMLeaseAdapter,
    VMWriterAdapter,
    prepare_vm_accept,
    run_vm_accept,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_PATH = REPO_ROOT / "scripts" / "vm" / "keyless_entry.py"

_PATCH_TEXT = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def greet():\n"
    "-    return 'hi'\n"
    "+    return 'hello'\n"
)

_FAKE_INSTABOX_PROVIDER = r'''
import json, os, sqlite3, sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
with (root / "calls.jsonl").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\n")

if args == ["--list"]:
    print("instabox")
elif args == ["instabox", "accounts"]:
    print("ready")
elif args == ["instabox", "caps", "ready"]:
    print(json.dumps({
        "tier": "instabox",
        "max_runtime": False,
        "accept": True,
        "labels": True,
        "max_concurrent": 1,
        "route_order_ok": True,
    }))
elif args == ["instabox", "slots", "ready"]:
    print(json.dumps({"total": 0, "labeled": 0, "unlabeled": 0}))
elif len(args) >= 2 and args[1] == "create":
    db_path = root / "vm" / "vm-sessions" / "state.sqlite3"
    with sqlite3.connect(db_path) as db:
        row = db.execute("SELECT state, max_runtime_s FROM slot WHERE id = 1").fetchone()
    if row is not None:
        (root / "reserved.json").write_text(
            json.dumps({"state": row[0], "max_runtime_s": row[1]}),
            encoding="utf-8",
        )
    print("m_synthetic")
elif len(args) >= 2 and args[1] == "exec-json":
    stdout_file = root / "exec_stdout.txt"
    stdout_text = stdout_file.read_text(encoding="utf-8") if stdout_file.exists() else ""
    print(json.dumps({
        "v": 1,
        "status": "exited",
        "exit_code": 0,
        "stdout": stdout_text,
        "stderr": "",
        "error": None,
        "oom_killed": None,
    }))
elif len(args) >= 2 and args[1] in ("push", "delete"):
    pass
else:
    sys.exit(2)
'''


def _make_tarball(path: Path) -> Path:
    data = b"synthetic\n"
    with tarfile.open(path, "w") as tf:
        info = tarfile.TarInfo(name="hello.txt")
        info.size = len(data)
        info.mode = 0o644
        tf.addfile(info, io.BytesIO(data))
    return path


class VMLeaseRuntimeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        temp = config_test_dir()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(os.path.realpath(temp.name))
        self.vm_state = root / "vm"
        self.vm_state.mkdir(mode=0o700)

        registry = root / "console" / "shared.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(
            json.dumps({"instabox": {"accounts": [{"id": "ready", "tier": "free"}]}}),
            encoding="utf-8",
        )

        self.provider = root / "fake-instabox-provider"
        self.provider.write_text(f"#!{sys.executable}\n" + _FAKE_INSTABOX_PROVIDER, encoding="utf-8")
        self.provider.chmod(0o700)

        self.bare, self.base, self.base_sha = _init_test_git_repos(root)
        subprocess.run(
            ["git", "-C", str(self.base), "remote", "set-url", "origin", "https://example.invalid/example/repo.git"],
            check=True,
        )

        self.policy_path = root / "repo-policy.json"
        self.policy_path.write_text('{"example/repo":{"local_only":false}}', encoding="utf-8")
        self.cloud_lane_path = root / "cloud.md"
        self.cloud_lane_path.write_text("| example/repo | synthetic |\n", encoding="utf-8")

        self.cfg_dir = root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        (self.cfg_dir / "config.json").write_text(
            json.dumps({
                "vm_lease_entry": str(SHIM_PATH),
                "vm_provider_cmd": str(self.provider),
            }),
            encoding="utf-8",
        )

        self.env = {
            "PROVIDER_REPO": str(self.base),
            "WORKRO_REPO_POLICY": str(self.policy_path),
            "WORKRO_CLOUD_LANE_FILE": str(self.cloud_lane_path),
            "WORKRO_VM_STATE_BASE": str(root),
            "VM_STATE": str(self.vm_state),
            "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX": "synthetic",
            "WORKRO_INSTABOX_BIN": str(root / "stub"),
            "HOME": str(root),
            "PATH": os.environ.get("PATH", os.defpath),
        }
        self.tarball = _make_tarball(root / "repo.tar")

    def reset_provider_logs(self) -> None:
        for name in ("calls.jsonl", "reserved.json", "exec_stdout.txt"):
            (self.root / name).unlink(missing_ok=True)

    def make_lease_adapter(self) -> VMLeaseAdapter:
        return VMLeaseAdapter(
            config_dir=self.cfg_dir,
            env=self.env,
            env_allowlist=KEYLESS_ENV_ALLOWLIST,
        )

    def make_writer(self, *, lease_adapter: VMLeaseAdapter | None = None) -> VMWriterAdapter:
        return VMWriterAdapter(lease_adapter=lease_adapter or self.make_lease_adapter())

    def provider_calls(self) -> list[list[str]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def create_call(self) -> tuple[list[str], int]:
        creates = [argv for argv in self.provider_calls() if len(argv) >= 2 and argv[1] == "create"]
        self.assertEqual(len(creates), 1, f"expected one create call, saw {creates!r}")
        argv = creates[0]
        return argv, int(argv[-1])

    def reserved_slot(self) -> dict[str, object]:
        path = self.root / "reserved.json"
        self.assertTrue(path.is_file(), "provider create did not observe a slot row")
        return json.loads(path.read_text(encoding="utf-8"))

    def slot_rows(self) -> list[dict[str, object]]:
        db_path = self.vm_state / "vm-sessions" / "state.sqlite3"
        if not db_path.is_file():
            return []
        with sqlite3.connect(db_path) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("SELECT * FROM slot").fetchall()]


class VMLeaseRuntimeTests(VMLeaseRuntimeTestBase):
    def test_l1_writer_3600s_deadline_replays_real_acquire_and_covers_deadline(self) -> None:
        writer = self.make_writer()
        attempt = Attempt("instabox-vm", "task-3600", 1, self.base_sha, 3700.0, 100.0, "tok-3600")
        result = writer.execute(
            attempt,
            task={"task_text": "Edit greeting"},
            branch_out="workro/task-3600",
            base_repo=self.base,
            push_url=str(self.bare),
            now_fn=lambda: 100.0,
            extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
            patch_text=_PATCH_TEXT,
        )
        self.assertEqual(result.status, "succeeded", result)
        self.assertTrue(result.released)
        reserved = self.reserved_slot()
        _, create_minutes = self.create_call()
        self.assertGreaterEqual(reserved["max_runtime_s"], 3600)
        self.assertGreaterEqual(create_minutes * 60, 3600)
        self.assertLessEqual(reserved["max_runtime_s"], 7200)
        self.assertEqual(self.slot_rows(), [])

    def test_l2_deadline_exceeding_provider_max_refuses_before_acquire(self) -> None:
        for label, rem_s, explicit_provider in (
            ("7000s", 7000.0, None),
            ("just_above_instabox_cap", 6241.0, None),
            ("7500s", 7500.0, None),
            ("explicit_instabox_7000s", 7000.0, "instabox"),
        ):
            with self.subTest(case=label):
                self.reset_provider_logs()
                adapter = self.make_lease_adapter()
                writer = self.make_writer(lease_adapter=adapter)
                attempt = Attempt(
                    "instabox-vm", f"task-{label}", 1, self.base_sha, 100.0 + rem_s, 100.0, f"tok-{label}"
                )
                with patch.object(adapter, "acquire", side_effect=AssertionError("acquire must not run")):
                    result = writer.execute(
                        attempt,
                        task={"task_text": "Edit greeting"},
                        branch_out=f"workro/task-{label}",
                        base_repo=self.base,
                        push_url=str(self.bare),
                        now_fn=lambda: 100.0,
                        extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
                        patch_text=_PATCH_TEXT,
                        provider=explicit_provider,
                    )
                self.assertEqual(result.status, "refused", result)
                self.assertEqual(result.reason, vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON)
                self.assertTrue(result.fallthrough)
                self.assertIsNone(result.contract_lease)
                self.assertFalse(result.released)
                calls = self.provider_calls()
                if explicit_provider is not None:
                    self.assertEqual(calls, [])
                else:
                    self.assertEqual(calls, [["--list"]])
                self.assertEqual([argv for argv in calls if len(argv) >= 2 and argv[1] == "create"], [])
                self.assertFalse((self.root / "reserved.json").exists())
                self.assertEqual(self.slot_rows(), [])

        # run_vm_accept also refuses a budget above the instabox ceiling before acquire.
        self.reset_provider_logs()
        archive = prepare_vm_accept(self.root, "example/repo", self.base_sha, ["true"])
        run, reason, released, detail = run_vm_accept(
            self.make_lease_adapter(), "accept-over-a1-f1", archive, 7000.0, lambda: None, image="snapshot_1"
        )
        self.assertEqual((run, reason, released, detail), (None, vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON, False, {}))
        self.assertEqual(self.provider_calls(), [])
        self.assertEqual(self.slot_rows(), [])

    def test_l3_run_vm_accept_budget_passes_matching_max_runtime_and_keeps_image_last(self) -> None:
        archive = prepare_vm_accept(self.root, "example/repo", self.base_sha, ["true"])
        adapter = self.make_lease_adapter()
        seen_acquire_args: list[list[str]] = []
        orig_acquire = adapter.acquire

        def spy_acquire(args=(), **kwargs):
            seen_acquire_args.append(list(args))
            return orig_acquire(args, **kwargs)

        with patch.object(adapter, "acquire", side_effect=spy_acquire):
            run, reason, released, detail = run_vm_accept(
                adapter, "accept-3600-a1-f1", archive, 3600.0, lambda: None, image="snapshot_1"
            )
        self.assertIsNotNone(run)
        self.assertEqual((run.status, run.exit_code, released, detail), ("exited", 0, True, {}))
        self.assertEqual(len(seen_acquire_args), 1)
        self.assertEqual(seen_acquire_args[0][-2:], ["--image", "snapshot_1"])
        self.assertIn("--max-runtime-s", seen_acquire_args[0])
        passed_rt = int(seen_acquire_args[0][seen_acquire_args[0].index("--max-runtime-s") + 1])
        self.assertGreaterEqual(passed_rt, 3600)

        create_argv, create_minutes = self.create_call()
        self.assertEqual(create_argv[4], "snapshot_1")
        reserved = self.reserved_slot()
        self.assertGreaterEqual(create_minutes * 60, 3600)
        self.assertGreaterEqual(reserved["max_runtime_s"], 3600)
        self.assertEqual(self.slot_rows(), [])

    def test_l4_short_deadline_leases_and_records_at_least_that_runtime(self) -> None:
        for label, rem_s in (("300s", 300.0), ("30s_below_entry_min", 30.0)):
            with self.subTest(case=label):
                self.reset_provider_logs()
                writer = self.make_writer()
                attempt = Attempt(
                    "instabox-vm", f"task-{label}", 1, self.base_sha, 100.0 + rem_s, 100.0, f"tok-{label}"
                )
                result = writer.execute(
                    attempt,
                    task={"task_text": "Edit greeting"},
                    branch_out=f"workro/task-{label}",
                    base_repo=self.base,
                    push_url=str(self.bare),
                    now_fn=lambda: 100.0,
                    extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
                    patch_text=_PATCH_TEXT,
                )
                self.assertEqual(result.status, "succeeded", result)
                self.assertTrue(result.released)
                _, create_minutes = self.create_call()
                reserved = self.reserved_slot()
                self.assertGreaterEqual(create_minutes * 60, int(rem_s))
                self.assertLess(create_minutes * 60, 1800)
                self.assertGreaterEqual(reserved["max_runtime_s"], int(rem_s))
                self.assertLess(reserved["max_runtime_s"], 2700)
                self.assertEqual(self.slot_rows(), [])

    def test_unknown_deadline_direct_acquire_keeps_default_behavior(self) -> None:
        adapter = self.make_lease_adapter()
        lease = adapter.acquire(["--task-id", "direct-a1-f1", "--max-turns", "40"])
        self.assertEqual(lease.status, "leased", lease)
        try:
            _, create_minutes = self.create_call()
            reserved = self.reserved_slot()
            self.assertEqual(create_minutes, 30)
            self.assertEqual(reserved["max_runtime_s"], 2700)
        finally:
            self.assertEqual(adapter.release(lease).status, "released")

    def test_writer_execute_keeps_image_last_with_provider_and_max_runtime(self) -> None:
        adapter = self.make_lease_adapter()
        seen_acquire_args: list[list[str]] = []
        orig_acquire = adapter.acquire

        def spy_acquire(args=(), **kwargs):
            seen_acquire_args.append(list(args))
            return orig_acquire(args, **kwargs)

        writer = self.make_writer(lease_adapter=adapter)
        attempt = Attempt("instabox-vm", "task-img", 1, self.base_sha, 1900.0, 100.0, "tok-img")
        with patch.object(adapter, "acquire", side_effect=spy_acquire):
            result = writer.execute(
                attempt,
                task={"task_text": "Edit greeting"},
                branch_out="workro/task-img",
                base_repo=self.base,
                push_url=str(self.bare),
                now_fn=lambda: 100.0,
                extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
                patch_text=_PATCH_TEXT,
                provider="instabox",
                image="template:base",
            )
        self.assertEqual(result.status, "succeeded", result)
        self.assertEqual(len(seen_acquire_args), 1)
        self.assertEqual(seen_acquire_args[0][-2:], ["--image", "template:base"])
        self.assertIn("--max-runtime-s", seen_acquire_args[0])
        self.assertIn("--provider", seen_acquire_args[0])

    def test_remote_dispatch_vm_free_writer_3600s_forwards_lease_runtime(self) -> None:
        (self.base / "AGENTS.md").write_text("# Synthetic rules\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.base), "add", "AGENTS.md"], check=True)
        subprocess.run(["git", "-C", str(self.base), "commit", "-q", "-m", "add rules"], check=True)
        base_sha = subprocess.check_output(
            ["git", "-C", str(self.base), "rev-parse", "HEAD"], text=True
        ).strip()
        subprocess.run(["git", "-C", str(self.base), "push", "-q", str(self.bare), "HEAD:refs/heads/main"], check=True)

        (self.root / "exec_stdout.txt").write_text(json.dumps({"patch": _PATCH_TEXT}) + "\n", encoding="utf-8")
        write_repo_policy(self.cfg_dir, "example/repo", local_only=False)
        (self.cfg_dir / "config.json").write_text(
            json.dumps({
                "legacy_repo_policy_path": "legacy-policy.json",
                "vm_lease_entry": str(SHIM_PATH),
                "vm_provider_cmd": str(self.provider),
            }),
            encoding="utf-8",
        )
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps({
                "repos": {"example/repo": str(self.base)},
                "repo_push_urls": {"example/repo": self.bare.as_uri()},
                "entries": {"git_cmd": "git"},
            }),
            encoding="utf-8",
        )
        ledger = Ledger(str(self.root / "ledger-state"))
        rec = exec_local.DispatchRecord(
            node_id="impl-3600",
            task_id="task-rd-3600",
            attempt_id=1,
            lane="instabox-vm",
            agent="codex",
            model="gpt-5.4",
            effort="high",
            account_handle="acct-a1",
            target_repo_key="example/repo",
            base_sha=base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: update greeting.",
            node_type="implement",
            family="openai",
            fence=1,
            rules_digest=rule_bundle.rules_digest(self.base),
        )
        with patch.dict(os.environ, self.env, clear=False):
            res = remote_dispatch.execute_remote(
                rec,
                placement="vm_free",
                ledger=ledger,
                handover={"node": "impl-3600", "data_level": "normal", "acceptance": ["python3 -c 'print(1)'"]},
                config_dir=self.cfg_dir,
                now=1700000000.0,
                timeout_s=3600.0,
            )
        self.assertEqual((res.status, res.submitted), ("completed", True), res)
        _, create_minutes = self.create_call()
        reserved = self.reserved_slot()
        self.assertGreaterEqual(create_minutes * 60, 3600)
        self.assertGreaterEqual(reserved["max_runtime_s"], 3600)
        self.assertEqual(self.slot_rows(), [])

    def test_exact_instabox_ceiling_succeeds_without_clamping_and_outcome_preserves_refusal_reason(self) -> None:
        # 6240s + 60s margin = 6300s (105 min); with entry's 15-min margin = 7200s exact cap.
        writer = self.make_writer()
        attempt = Attempt("instabox-vm", "task-exact-cap", 1, self.base_sha, 6340.0, 100.0, "tok-exact-cap")
        result = writer.execute(
            attempt,
            task={"task_text": "Edit greeting"},
            branch_out="workro/task-exact-cap",
            base_repo=self.base,
            push_url=str(self.bare),
            now_fn=lambda: 100.0,
            extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
            patch_text=_PATCH_TEXT,
        )
        self.assertEqual(result.status, "succeeded", result)
        _, create_minutes = self.create_call()
        reserved = self.reserved_slot()
        self.assertEqual(create_minutes, 105)
        self.assertEqual(reserved["max_runtime_s"], 7200)

        # remote_dispatch outcome recording preserves the lease-runtime refusal reason rather than vm_unsuitable.
        ledger = Ledger(str(self.root / "ledger-refused"))
        lease = remote_dispatch._VMWriterRunLease(
            config_dir=self.cfg_dir, env=self.env, env_allowlist=KEYLESS_ENV_ALLOWLIST,
        )
        disp = exec_local.DispatchRecord(
            node_id="impl-over",
            task_id="task-over",
            attempt_id=1,
            lane="instabox-vm",
            agent="codex",
            model="gpt-5.4",
            effort="high",
            account_handle="acct-a1",
            target_repo_key="example/repo",
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec.",
            node_type="implement",
            family="openai",
            fence=1,
        )
        refused = vm_adapter.VMWriterResult(
            status="refused",
            reason=vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON,
            fallthrough=True,
            vm_task_id="task-over-a1-f1",
        )
        out = remote_dispatch._record_vm_writer_outcome(
            refused,
            lease=lease,
            dispatch=disp,
            sub=disp,
            submitted=False,
            ledger_error=None,
            ledger=ledger,
            placement="vm_free",
            ts=1700000000.0,
            vm_task_id="task-over-a1-f1",
            branch_out="workro/task-over",
            spec_file=str(self.root / "spec.md"),
        )
        self.assertEqual((out.status, out.reason, out.slot_kept), (
            "before_submit_point", vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON, False
        ))
        receipt = ledger.read_events()[-1]
        self.assertEqual(receipt["type"], "receipt")
        self.assertIn(vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON, receipt["reason"])

    def _configure_mode_a_provider(self, cfg: dict, *, name: str = "fake-mode-a-provider") -> Path:
        provider_script, _, p_state = _write_fake_provider(self.root, cfg, name=name)
        (self.cfg_dir / "config.json").write_text(
            json.dumps({
                "vm_lease_entry": str(SHIM_PATH),
                "vm_provider_cmd": str(provider_script),
            }),
            encoding="utf-8",
        )
        return p_state

    def test_auto_provider_selection_allows_non_instabox_provider_above_instabox_ttl(self) -> None:
        for label, explicit_provider in (("omitted_provider", None), ("explicit_provider", "fakeprov")):
            with self.subTest(case=label):
                p_state = self._configure_mode_a_provider(_default_provider_cfg(), name=f"fake-prov-{label}")
                writer = self.make_writer()
                attempt = Attempt("vm-lane", f"task-mode-a-{label}", 1, self.base_sha, 7100.0, 100.0, f"tok-{label}")
                result = writer.execute(
                    attempt,
                    task={"task_text": "Edit greeting"},
                    branch_out=f"workro/task-mode-a-{label}",
                    base_repo=self.base,
                    push_url=str(self.bare),
                    now_fn=lambda: 100.0,
                    extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
                    patch_text=_PATCH_TEXT,
                    provider=explicit_provider,
                )
                self.assertEqual(result.status, "succeeded", result)
                self.assertTrue(result.released)
                calls = [
                    json.loads(line)["argv"]
                    for line in (p_state / "calls.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                creates = [argv for argv in calls if len(argv) >= 2 and argv[1] == "create"]
                self.assertEqual(len(creates), 1, calls)
                self.assertEqual(creates[0][0], "fakeprov")
                self.assertEqual(int(creates[0][-1]), 118)
                observed = json.loads((p_state / "create_observed.json").read_text(encoding="utf-8"))
                self.assertEqual(observed["slot"]["provider"], "fakeprov")
                self.assertEqual(observed["slot"]["max_runtime_s"], 7060)
                self.assertEqual(self.slot_rows(), [])

    def test_auto_provider_selection_mixed_list_bypasses_instabox_and_refuses_above_entry_max(self) -> None:
        # Mixed list with instabox first and non-instabox second: 7000s remaining must use fakeprov, not clamp instabox.
        cfg = _default_provider_cfg()
        cfg["providers"] = ["instabox", "fakeprov"]
        p_state = self._configure_mode_a_provider(cfg, name="fake-prov-mixed")
        writer = self.make_writer()
        attempt = Attempt("vm-lane", "task-mixed-7000", 1, self.base_sha, 7100.0, 100.0, "tok-mixed")
        result = writer.execute(
            attempt,
            task={"task_text": "Edit greeting"},
            branch_out="workro/task-mixed-7000",
            base_repo=self.base,
            push_url=str(self.bare),
            now_fn=lambda: 100.0,
            extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
            patch_text=_PATCH_TEXT,
        )
        self.assertEqual(result.status, "succeeded", result)
        self.assertTrue(result.released)
        observed = json.loads((p_state / "create_observed.json").read_text(encoding="utf-8"))
        self.assertEqual(observed["slot"]["provider"], "fakeprov")
        self.assertEqual(observed["slot"]["max_runtime_s"], 7060)
        self.assertEqual(self.slot_rows(), [])

        # Above keyless_entry MAX_MAX_RUNTIME_S (86400s): refused before acquire even for non-instabox providers.
        p_state_over = self._configure_mode_a_provider(_default_provider_cfg(), name="fake-prov-over-86400")
        adapter_over = self.make_lease_adapter()
        writer_over = self.make_writer(lease_adapter=adapter_over)
        over_attempt = Attempt("vm-lane", "task-over-86400", 1, self.base_sha, 86500.0, 100.0, "tok-over-86400")
        with patch.object(adapter_over, "acquire", side_effect=AssertionError("acquire must not run")):
            over_res = writer_over.execute(
                over_attempt,
                task={"task_text": "Edit greeting"},
                branch_out="workro/task-over-86400",
                base_repo=self.base,
                push_url=str(self.bare),
                now_fn=lambda: 100.0,
                extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
                patch_text=_PATCH_TEXT,
            )
        self.assertEqual(over_res.status, "refused", over_res)
        self.assertEqual(over_res.reason, vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON)
        self.assertTrue(over_res.fallthrough)
        self.assertFalse((p_state_over / "calls.jsonl").exists())
        self.assertEqual(self.slot_rows(), [])

    def test_auto_provider_list_cooldown_not_masked_as_runtime_exceeded(self) -> None:
        cfg = _default_provider_cfg()
        cfg["list_providers_rc"] = 3
        cfg["list_providers_doc"] = {"http_status": 429}
        self._configure_mode_a_provider(cfg, name="fake-prov-list-429")
        writer = self.make_writer()
        attempt = Attempt("vm-lane", "task-list-429", 1, self.base_sha, 7100.0, 100.0, "tok-list-429")
        result = writer.execute(
            attempt,
            task={"task_text": "Edit greeting"},
            branch_out="workro/task-list-429",
            base_repo=self.base,
            push_url=str(self.bare),
            now_fn=lambda: 100.0,
            extra_run_args=["--tarball", str(self.tarball), "--suite-cmd", "true"],
            patch_text=_PATCH_TEXT,
        )
        self.assertEqual(result.status, "cooling_down", result)
        self.assertNotEqual(result.reason, vm_adapter.VM_LEASE_RUNTIME_EXCEEDED_REASON)
        self.assertEqual(self.slot_rows(), [])


if __name__ == "__main__":
    unittest.main()
