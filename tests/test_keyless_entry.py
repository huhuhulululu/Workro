"""Tests for the Mode A keyless VM entry shim (`scripts/vm/keyless_entry.py`).

All tests run strictly offline using a fake provider script in a temporary
directory, temporary `VM_STATE`/`HOME`/`TMPDIR`, and zero network/SSH calls.
"""

from __future__ import annotations

import ast
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import threading
import time
import unittest

from tests import config_test_dir
from workro.vm_adapter import (
    KEYLESS_ENV_ALLOWLIST,
    LeaseResult,
    RunResult,
    VMLeaseAdapter,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_PATH = REPO_ROOT / "scripts" / "vm" / "keyless_entry.py"


def _make_tarball(path: Path, files: dict[str, bytes] | None = None, *, extra_members=None) -> Path:
    items = files if files is not None else {"hello.txt": b"ok\n"}
    with tarfile.open(path, "w") as tf:
        for name, data in items.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
        if extra_members:
            for info, payload in extra_members:
                if payload is None:
                    tf.addfile(info)
                else:
                    tf.addfile(info, io.BytesIO(payload))
    return path


def _default_provider_cfg() -> dict:
    return {
        "providers": ["fakeprov"],
        "accounts": ["acct-1"],
        "caps": {
            "max_runtime": True,
            "egress_enforced": True,
            "correlation_key": True,
            "accept": True,
            "max_concurrent": 2,
        },
        "slots": {"total": 0, "labeled": 0, "unlabeled": 0},
        "create": {"rc": 0, "vm_id": "vm-001"},
        "push": {"rc": 0},
        "exec_json": {
            "rc": 0,
            "doc": {
                "status": "exited",
                "exit_code": 0,
                "stdout": "suite passed\n",
                "stderr": "",
                "duration_ms": 42,
            },
        },
        "delete": {"rc": 0},
        "list": {"rc": 0, "rows": []},
    }


def _write_fake_provider(root: Path, cfg: dict, *, name: str = "fake-provider") -> tuple[Path, Path, Path]:
    """Create a fake executable provider script controlled by a JSON config file."""
    state_dir = root / f"{name}-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = state_dir / "provider_cfg.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    script = root / name
    body = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path

STATE = Path({str(state_dir)!r})
CFG = json.loads((STATE / "provider_cfg.json").read_text(encoding="utf-8"))

argv = sys.argv[1:]
with (STATE / "calls.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "argv": argv,
        "env_keys": sorted(os.environ.keys()),
        "PROVIDER_REPO": os.environ.get("PROVIDER_REPO"),
        "PROVIDER_CALL": os.environ.get("PROVIDER_CALL"),
    }}) + "\\n")

if argv == ["--list"]:
    for p in CFG.get("providers", []):
        sys.stdout.write(p + "\\n")
    sys.exit(CFG.get("list_providers_rc", 0))

if len(argv) < 2:
    sys.exit(2)

pid, act, rest = argv[0], argv[1], argv[2:]

if act == "accounts":
    a_rc = CFG.get("accounts_rc", 0)
    if a_rc != 0:
        out = CFG.get("accounts_out", "")
        if out:
            sys.stdout.write(out)
        sys.exit(a_rc)
    for a in CFG.get("accounts", []):
        sys.stdout.write(a + "\\n")
    sys.exit(0)

if act == "caps":
    if "caps_raw" in CFG:
        sys.stdout.write(CFG["caps_raw"])
        sys.exit(CFG.get("caps_rc", 0))
    sys.stdout.write(json.dumps(CFG["caps"]) + "\\n")
    sys.exit(CFG.get("caps_rc", 0))

if act == "slots":
    if "slots_raw" in CFG:
        sys.stdout.write(CFG["slots_raw"])
        sys.exit(CFG.get("slots_rc", 0))
    sys.stdout.write(json.dumps(CFG["slots"]) + "\\n")
    sys.exit(CFG.get("slots_rc", 0))

if act == "create":
    c = CFG.get("create", {{}})
    vm_state = os.environ.get("VM_STATE")
    if vm_state:
        slot = Path(vm_state) / "vm-sessions" / "slot"
        obs = {{
            "slot_exists": slot.is_dir(),
            "retained_exists": (slot / "retained").is_file(),
            "reservation_exists": (slot / "reservation.json").is_file(),
        }}
        if obs["reservation_exists"]:
            obs["reservation"] = json.loads((slot / "reservation.json").read_text(encoding="utf-8"))
        (STATE / "create_observed.json").write_text(json.dumps(obs), encoding="utf-8")
    if c.get("delay_s"):
        time.sleep(float(c["delay_s"]))
    if c.get("sigkill"):
        os.kill(os.getpid(), 9)
    if "raw" in c:
        sys.stdout.write(c["raw"])
        sys.exit(c.get("rc", 0))
    if c.get("rc", 0) == 0:
        sys.stdout.write(c.get("vm_id", "vm-001") + "\\n")
        sys.exit(0)
    if "doc" in c:
        sys.stdout.write(json.dumps(c["doc"]) + "\\n")
    if "stderr" in c:
        sys.stderr.write(c["stderr"])
    sys.exit(c["rc"])

if act == "push":
    p = CFG.get("push", {{}})
    if "doc" in p:
        sys.stdout.write(json.dumps(p["doc"]) + "\\n")
    if "stderr" in p:
        sys.stderr.write(p["stderr"])
    sys.exit(p.get("rc", 0))

if act == "exec-json":
    e = CFG.get("exec_json", {{}})
    if e.get("run_wrapper_locally") and len(rest) >= 3:
        # Execute the shim-generated wrapper locally against the pushed tarball to verify tarfile data filter & env -i.
        import subprocess
        wrapper = rest[2]
        # Replace remote_tar with the local tarball path passed in push call.
        calls = [json.loads(line) for line in (STATE / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        push_call = [x for x in calls if len(x["argv"]) >= 5 and x["argv"][1] == "push"][-1]
        local_tar, remote_tar = push_call["argv"][3], push_call["argv"][4]
        wrapper_local = wrapper.replace(remote_tar, local_tar)
        # Copy local_tar so wrapper cleanup unlink does not delete caller's tar.
        import shutil
        tar_copy = str(STATE / "pushed.tar")
        shutil.copyfile(local_tar, tar_copy)
        wrapper_local = wrapper.replace(remote_tar, tar_copy)
        proc = subprocess.run(["sh", "-c", wrapper_local], capture_output=True, text=True)
        sys.stdout.write(json.dumps({{
            "status": "exited",
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "duration_ms": 10,
        }}) + "\\n")
        sys.exit(0)
    if "raw" in e:
        sys.stdout.write(e["raw"])
        sys.exit(e.get("rc", 0))
    if "doc" in e:
        sys.stdout.write(json.dumps(e["doc"]) + "\\n")
    if "stderr" in e:
        sys.stderr.write(e["stderr"])
    sys.exit(e.get("rc", 0))

if act == "delete":
    d = CFG.get("delete", {{}})
    if "doc" in d:
        sys.stdout.write(json.dumps(d["doc"]) + "\\n")
    if "stderr" in d:
        sys.stderr.write(d["stderr"])
    sys.exit(d.get("rc", 0))

if act == "list":
    l = CFG.get("list", {{}})
    if l.get("rc", 0) != 0:
        if "doc" in l:
            sys.stdout.write(json.dumps(l["doc"]) + "\\n")
        if "stderr" in l:
            sys.stderr.write(l["stderr"])
        sys.exit(l["rc"])
    if "raw" in l:
        sys.stdout.write(l["raw"])
        sys.exit(0)
    for row in l.get("rows", []):
        sys.stdout.write("\\t".join(row) + "\\n")
    sys.exit(0)

sys.exit(2)
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(0o755)
    return script, cfg_path, state_dir


def _read_provider_calls(state_dir: Path) -> list[dict]:
    path = state_dir / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_adapter_config(root: Path, entry: Path = SHIM_PATH) -> Path:
    cfg_dir = root / "workro-cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")
    return cfg_dir


def _run_shim_cli(argv: list[str], env: dict[str, str]) -> tuple[int, dict | None, str]:
    proc = subprocess.run(
        [str(SHIM_PATH)] + argv,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    doc = None
    if proc.stdout.strip():
        doc = json.loads(proc.stdout.strip())
    return proc.returncode, doc, proc.stderr


class KeylessEntryTests(unittest.TestCase):
    def test_no_ssh_dir_or_owner_key_access(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            cfg_dir = _write_adapter_config(root)
            vm_state = root / "vm-state"
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            tarball = _make_tarball(root / "repo.tar")

            # Empty temp HOME with chmod 000 decoy .ssh and .config plus poisoned SSH_AUTH_SOCK.
            fake_home = root / "empty-home"
            fake_home.mkdir(mode=0o700)
            decoy_ssh = fake_home / ".ssh"
            decoy_ssh.mkdir(mode=0o700)
            (decoy_ssh / "id_ed25519").write_text("decoy", encoding="utf-8")
            decoy_config = fake_home / ".config"
            decoy_config.mkdir(mode=0o700)
            decoy_ssh.chmod(0o000)
            decoy_config.chmod(0o000)

            # PATH with trapping ssh/scp/ssh-agent/ssh-add binaries.
            trap_bin = root / "trap-bin"
            trap_bin.mkdir()
            trap_hit = root / "ssh-trap.hit"
            for tool in ("ssh", "scp", "ssh-agent", "ssh-add"):
                t = trap_bin / tool
                t.write_text(
                    f"#!/bin/sh\necho {tool} >> {str(trap_hit)!r}\nexit 99\n",
                    encoding="utf-8",
                )
                t.chmod(0o755)

            poisoned_env = {
                "PATH": f"{trap_bin}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
                "TMPDIR": str(tmp_dir),
                "LANG": "C",
                "LC_ALL": "C",
                "HOME": str(fake_home),
                "SSH_AUTH_SOCK": str(root / "fake-agent.sock"),
                "SSH_AGENT_PID": "99999",
            }
            try:
                adapter = VMLeaseAdapter(
                    env=poisoned_env,
                    timeout=30.0,
                    env_allowlist=KEYLESS_ENV_ALLOWLIST,
                )
                lease = adapter.acquire()
                self.assertEqual(lease.status, "leased")
                res = adapter.run(
                    lease,
                    ["--tarball", str(tarball), "--suite-cmd", "echo ok"],
                    suite_timeout=30,
                )
                self.assertEqual(res.status, "exited")
                self.assertEqual(res.exit_code, 0)
                rel = adapter.release(lease)
                self.assertEqual(rel.status, "released")

                # Direct CLI invocation with poisoned HOME/SSH_AUTH_SOCK also strips them before provider.
                rc, doc, _ = _run_shim_cli(["acquire"], env=poisoned_env)
                self.assertEqual(rc, 0)
                self.assertEqual(doc["status"], "leased")
                rc_rel, doc_rel, _ = _run_shim_cli(["release", doc["handle"]], env=poisoned_env)
                self.assertEqual(rc_rel, 0)
                self.assertEqual(doc_rel["status"], "released")

                self.assertFalse(trap_hit.exists(), "ssh/scp/ssh-agent/ssh-add must never be invoked")
                calls = _read_provider_calls(p_state)
                self.assertTrue(calls)
                for call in calls:
                    for forbidden in ("HOME", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
                        self.assertNotIn(forbidden, call["env_keys"])
            finally:
                decoy_ssh.chmod(0o700)
                decoy_config.chmod(0o700)

            # Static AST check: shim executable code never reads owner key files or invokes ssh-agent.
            tree = ast.parse(SHIM_PATH.read_text(encoding="utf-8"))
            doc_nodes = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant):
                        doc_nodes.add(node.body[0].value)
            code_tokens = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in doc_nodes:
                    code_tokens.append(node.value)
                elif isinstance(node, ast.Name):
                    code_tokens.append(node.id)
                elif isinstance(node, ast.Attribute):
                    code_tokens.append(node.attr)
            joined_code = "\n".join(code_tokens)
            for forbidden_tok in ("id_rsa", "id_ed25519", "id_ecdsa", "ssh-agent", "ssh-add", "expanduser", "home"):
                # Allow 'empty_home' inside remote wrapper python snippet; forbid Path.home / expanduser / ssh-agent / owner keys.
                if forbidden_tok == "home":
                    self.assertNotIn("Path.home", SHIM_PATH.read_text(encoding="utf-8"))
                else:
                    self.assertNotIn(forbidden_tok, joined_code)

    def test_legacy_ssh_key_env_rejected_fail_closed(self):
        for var_name in ("WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
            with self.subTest(var=var_name), config_test_dir() as tmp:
                root = Path(tmp)
                provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
                cfg_dir = _write_adapter_config(root)
                tarball = _make_tarball(root / "repo.tar")
                base_env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "WORKRO_CONFIG_DIR": str(cfg_dir),
                    "PROVIDER_CMD": str(provider),
                    "PROVIDER_REPO": "example/repo",
                    "VM_STATE": str(root / "state"),
                    var_name: str(root / "owner-key"),
                }

                # Layer 1: VMLeaseAdapter refuses acquire and run with 0 child/provider calls.
                adapter = VMLeaseAdapter(env=base_env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                self.assertEqual(adapter.acquire(), LeaseResult("denied", reason="legacy_ssh_key_forbidden"))
                self.assertEqual(
                    adapter.run(LeaseResult("leased", handle="h-1"), ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30),
                    RunResult(status="error", error="legacy_ssh_key_forbidden"),
                )

                # Layer 2: direct shim CLI refuses every verb with rc 2, denied, 0 provider calls.
                for verb_argv in (
                    ["acquire"],
                    ["run", "h-1", "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                    ["release", "h-1"],
                    ["reconcile"],
                ):
                    rc, doc, _ = _run_shim_cli(verb_argv, env=base_env)
                    self.assertEqual(rc, 2)
                    self.assertEqual(doc, {"status": "denied", "reason": "legacy_ssh_key_forbidden"})

                self.assertEqual(_read_provider_calls(p_state), [])

    def test_fail_closed_caps_probe_mode_b_and_path_guards(self):
        bad_caps_cases = [
            ("missing_max_runtime", {"egress_enforced": True, "correlation_key": True, "accept": True}),
            ("false_max_runtime", {"max_runtime": False, "egress_enforced": True, "correlation_key": True, "accept": True}),
            ("missing_egress", {"max_runtime": True, "correlation_key": True, "accept": True}),
            ("false_egress", {"max_runtime": True, "egress_enforced": False, "correlation_key": True, "accept": True}),
            ("missing_corr_and_manual", {"max_runtime": True, "egress_enforced": True, "accept": True}),
            ("false_corr_and_manual", {"max_runtime": True, "egress_enforced": True, "correlation_key": False, "strict_manual_reconcile": False, "accept": True}),
            ("missing_accept", {"max_runtime": True, "egress_enforced": True, "correlation_key": True}),
            ("nonbool_accept", {"max_runtime": True, "egress_enforced": True, "correlation_key": True, "accept": "yes"}),
            ("bad_max_concurrent", {"max_runtime": True, "egress_enforced": True, "correlation_key": True, "accept": True, "max_concurrent": 0}),
        ]
        for label, caps in bad_caps_cases:
            with self.subTest(caps_case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg = _default_provider_cfg()
                cfg["caps"] = caps
                provider, _, p_state = _write_fake_provider(root, cfg)
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(provider),
                    "PROVIDER_REPO": "example/repo",
                    "VM_STATE": str(root / "state"),
                }
                rc, doc, _ = _run_shim_cli(["acquire"], env=env)
                self.assertEqual(rc, 2)
                self.assertEqual(doc, {"status": "denied", "reason": "provider_contract_unverified"})
                create_calls = [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"]
                self.assertEqual(create_calls, [])

        # Duplicate JSON keys & malformed JSON in caps fail closed with 0 creates.
        for label, raw in (
            ("malformed_caps", "{not-json"),
            ("duplicate_caps_key", '{"max_runtime":false,"max_runtime":true,"egress_enforced":true,"correlation_key":true,"accept":true}'),
        ):
            with self.subTest(raw_case=label), config_test_dir() as tmp:
                root = Path(tmp)
                cfg = _default_provider_cfg()
                cfg["caps_raw"] = raw
                provider, _, p_state = _write_fake_provider(root, cfg)
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "PROVIDER_CMD": str(provider),
                    "PROVIDER_REPO": "example/repo",
                    "VM_STATE": str(root / "state"),
                }
                rc, doc, _ = _run_shim_cli(["acquire"], env=env)
                self.assertEqual(rc, 2)
                self.assertEqual(doc, {"status": "denied", "reason": "provider_contract_unverified"})
                self.assertEqual([c for c in _read_provider_calls(p_state) if "create" in c["argv"]], [])

        # Mode B (accept: false) fails closed with mode_b_not_implemented and 0 creates.
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["caps"]["accept"] = False
            cfg["caps"]["issue_ssh_cert"] = True
            provider, _, p_state = _write_fake_provider(root, cfg)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(root / "state"),
            }
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 2)
            self.assertEqual(doc, {"status": "denied", "reason": "mode_b_not_implemented"})
            self.assertEqual([c for c in _read_provider_calls(p_state) if "create" in c["argv"]], [])

        # Bad slots math, saturated pool, missing PROVIDER_REPO, bad PROVIDER_CMD / VM_STATE.
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["slots"] = {"total": 2, "labeled": 1, "unlabeled": 0}  # inconsistent sum
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(root / "state"),
            }
            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 2)
            self.assertEqual(doc["reason"], "provider_contract_unverified")

            # Saturated pool -> cooling_down, 0 creates.
            cfg["slots"] = {"total": 2, "labeled": 2, "unlabeled": 0}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_sat, doc_sat, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_sat, 3)
            self.assertEqual(doc_sat, {"status": "cooling_down", "reason": "pool_saturated"})

            # Missing PROVIDER_REPO -> denied, 0 creates.
            env_no_repo = dict(env)
            del env_no_repo["PROVIDER_REPO"]
            rc_nr, doc_nr, _ = _run_shim_cli(["acquire"], env=env_no_repo)
            self.assertEqual(rc_nr, 2)
            self.assertEqual(doc_nr, {"status": "denied", "reason": "provider_repo_required"})

            # Symlinked PROVIDER_CMD, relative PROVIDER_CMD, shell launcher, bad VM_STATE.
            sym_prov = root / "sym-provider"
            sym_prov.symlink_to(provider)
            for bad_cmd in ("relative/provider", str(sym_prov), "/bin/sh", str(root / "missing")):
                e2 = dict(env, PROVIDER_CMD=bad_cmd)
                rc_b, doc_b, _ = _run_shim_cli(["acquire"], env=e2)
                self.assertEqual(rc_b, 2)
                self.assertEqual(doc_b["reason"], "invalid_provider_cmd")

            sym_state = root / "sym-state"
            real_state = root / "real-state"
            real_state.mkdir()
            sym_state.symlink_to(real_state)
            for bad_state in ("relative/state", "/", f"{root}/a/../b", str(sym_state)):
                e3 = dict(env, VM_STATE=bad_state)
                rc_s, doc_s, _ = _run_shim_cli(["acquire"], env=e3)
                self.assertEqual(rc_s, 2)
                self.assertEqual(doc_s["reason"], "invalid_vm_state")

            self.assertEqual([c for c in _read_provider_calls(p_state) if "create" in c["argv"]], [])

    def test_mode_a_lifecycle_permissions_wrapper_and_run_outcomes(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["exec_json"] = {"run_wrapper_locally": True}
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            cfg_dir = _write_adapter_config(root)
            vm_state = root / "vm-state"
            tarball = _make_tarball(root / "suite.tar", {"marker.txt": b"from-tar\n"})
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "WORKRO_CONFIG_DIR": str(cfg_dir),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
                "TMPDIR": str(root),
                "LANG": "C",
                "LC_ALL": "C",
            }
            adapter = VMLeaseAdapter(env=env, timeout=30.0, env_allowlist=KEYLESS_ENV_ALLOWLIST)

            # 1. Acquire
            lease = adapter.acquire()
            self.assertEqual(lease.status, "leased")
            self.assertTrue(lease.handle and lease.handle.startswith("h-"))

            # Verify 0700 dirs and 0600 files.
            sessions_dir = vm_state / "vm-sessions"
            slot_dir = sessions_dir / "slot"
            handle_dir = sessions_dir / lease.handle
            self.assertEqual(stat.S_IMODE(sessions_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(slot_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(handle_dir.stat().st_mode), 0o700)
            for fname in (slot_dir / "pid", slot_dir / "reservation.json", slot_dir / "retained", handle_dir / "session.json"):
                self.assertEqual(stat.S_IMODE(fname.stat().st_mode), 0o600)

            # Verify reserve-then-create ordering: retained & reservation.json (create_sent:true) existed DURING create!
            obs = json.loads((p_state / "create_observed.json").read_text(encoding="utf-8"))
            self.assertTrue(obs["slot_exists"])
            self.assertTrue(obs["retained_exists"])
            self.assertTrue(obs["reservation_exists"])
            self.assertTrue(obs["reservation"]["create_sent"])
            corr_id = obs["reservation"]["correlation_id"]
            self.assertRegex(corr_id, r"^workro-[0-9a-f]{32}$")

            create_call = [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"][0]
            self.assertIn("--correlation-key", create_call["argv"])
            self.assertEqual(create_call["argv"][create_call["argv"].index("--correlation-key") + 1], corr_id)
            self.assertEqual(create_call["PROVIDER_CALL"], corr_id)

            # 2. Run executing wrapper locally (verifies tarfile data filter extract + env -i isolation).
            res = adapter.run(
                lease,
                ["--tarball", str(tarball), "--suite-cmd", "cat marker.txt && env"],
                suite_timeout=45,
            )
            self.assertEqual(res.status, "exited")
            self.assertEqual(res.exit_code, 0)
            self.assertIn("from-tar", res.stdout)
            self.assertIn("LANG=C", res.stdout)
            self.assertNotIn("PROVIDER_CMD=", res.stdout)

            # 3. Verify timeout, killed, and > 64 KiB stdout mapping via exec-json.
            big_out = "z" * (80 * 1024)
            cfg["exec_json"] = {"rc": 0, "doc": {"status": "exited", "exit_code": 0, "stdout": big_out, "duration_ms": 5}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            r_big = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=45)
            self.assertEqual(r_big.status, "exited")
            self.assertEqual(len(r_big.stdout), 80 * 1024)

            cfg["exec_json"] = {"rc": 0, "doc": {"status": "timeout", "timed_out": True, "duration_ms": 45000}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            r_to = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "sleep 99"], suite_timeout=45)
            self.assertEqual(r_to.status, "timeout")
            self.assertTrue(r_to.timed_out)

            cfg["exec_json"] = {"rc": 0, "doc": {"status": "killed", "signal": 9, "oom_killed": True}}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            r_kill = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "oom"], suite_timeout=45)
            self.assertEqual(r_kill.status, "killed")
            self.assertTrue(r_kill.oom_killed)

            # 4. Release clears slot/retained and handle dir.
            rel = adapter.release(lease)
            self.assertEqual(rel, LeaseResult("released", handle=lease.handle))
            self.assertFalse(slot_dir.exists())
            self.assertFalse(handle_dir.exists())

            # Verify lease.sh was never called.
            for call in _read_provider_calls(p_state):
                self.assertNotIn("lease.sh", " ".join(call["argv"]))

    def test_run_rejects_bad_timeout_and_malicious_tarballs_with_zero_provider_calls(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            handle = acq["handle"]
            calls_before = len(_read_provider_calls(p_state))

            good_tar = _make_tarball(root / "good.tar")
            for bad_to in ("0", "-1", "601", "9999", "10.5", "abc", ""):
                with self.subTest(timeout=bad_to):
                    rc_r, doc_r, _ = _run_shim_cli(
                        ["run", handle, "--tarball", str(good_tar), "--suite-cmd", "true", "--timeout", bad_to],
                        env=env,
                    )
                    self.assertEqual(rc_r, 2)
                    self.assertEqual(doc_r, {"status": "error", "error": "invalid_timeout"})

            # Malicious tarballs: path traversal, absolute path, symlink member, symlink tarball file, corrupt tar.
            trav_tar = _make_tarball(root / "trav.tar", {"../escape.txt": b"bad"})
            abs_tar = _make_tarball(root / "abs.tar", {"/etc/evil": b"bad"})
            sym_info = tarfile.TarInfo(name="link")
            sym_info.type = tarfile.SYMTYPE
            sym_info.linkname = "/etc/passwd"
            sym_member_tar = _make_tarball(root / "sym_member.tar", {"ok.txt": b"1"}, extra_members=[(sym_info, None)])
            symlink_tar = root / "symlink.tar"
            symlink_tar.symlink_to(good_tar)
            corrupt_tar = root / "corrupt.tar"
            corrupt_tar.write_bytes(b"not a tar archive at all")

            for label, bad_tar in (
                ("traversal", trav_tar),
                ("absolute", abs_tar),
                ("sym_member", sym_member_tar),
                ("symlink_file", symlink_tar),
                ("corrupt", corrupt_tar),
                ("missing", root / "nope.tar"),
            ):
                with self.subTest(tar=label):
                    rc_t, doc_t, _ = _run_shim_cli(
                        ["run", handle, "--tarball", str(bad_tar), "--suite-cmd", "true", "--timeout", "30"],
                        env=env,
                    )
                    self.assertEqual(rc_t, 2)
                    self.assertEqual(doc_t, {"status": "error", "error": "invalid_tarball"})

            # Zero push/exec calls made during any rejected run.
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

    def test_reserve_then_create_correlation_and_reconcile(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 0, "vm_id": "vm-race-1", "delay_s": 0.25}
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
            }

            # 1. Concurrent acquire: exactly 1 succeeds and 1 total create call.
            barrier = threading.Barrier(4)
            results = []
            lock = threading.Lock()

            def worker():
                barrier.wait()
                res = _run_shim_cli(["acquire"], env=env)
                with lock:
                    results.append(res)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

            leased = [doc for rc, doc, _ in results if rc == 0 and doc and doc.get("status") == "leased"]
            denied = [doc for rc, doc, _ in results if rc == 2 and doc and doc.get("status") == "denied"]
            self.assertEqual(len(leased), 1)
            self.assertEqual(len(denied), 3)
            self.assertTrue(all(d["reason"] in ("slot_busy", "slot_retained") for d in denied))
            create_calls = [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"]
            self.assertEqual(len(create_calls), 1)

            # Release the winner cleanly.
            rc_rel, _, _ = _run_shim_cli(["release", leased[0]["handle"]], env=env)
            self.assertEqual(rc_rel, 0)

            # 2. Simulated crash (SIGKILL) during create leaves slot/retained + correlation_id blocking next acquire.
            cfg["create"] = {"sigkill": True}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_crash, doc_crash, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_crash, 5)
            self.assertTrue(doc_crash["ambiguous"])

            slot_dir = vm_state / "vm-sessions" / "slot"
            self.assertTrue((slot_dir / "retained").is_file())
            res_doc = json.loads((slot_dir / "reservation.json").read_text(encoding="utf-8"))
            corr_id = res_doc["correlation_id"]
            self.assertRegex(corr_id, r"^workro-[0-9a-f]{32}$")

            creates_before_block = len([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"])
            rc_blk, doc_blk, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_blk, 2)
            self.assertEqual(doc_blk, {"status": "denied", "reason": "slot_retained"})
            creates_after_block = len([c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "create"])
            self.assertEqual(creates_after_block, creates_before_block)

            # 3. Reconcile refuses while cooldown is active (0 provider calls).
            cooldown_path = vm_state / "vm-sessions" / "cooldown.json"
            cooldown_path.write_text(
                json.dumps({
                    "provider": "fakeprov",
                    "account": "acct-1",
                    "http_status": 429,
                    "recorded_at_epoch": int(time.time()),
                    "backoff_until_epoch": int(time.time()) + 600,
                    "handle": None,
                    "post_create": True,
                    "reason": "test_cd",
                }),
                encoding="utf-8",
            )
            calls_before_rec_cd = len(_read_provider_calls(p_state))
            rc_rcd, doc_rcd, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_rcd, 3)
            self.assertEqual(doc_rcd["status"], "cooling_down")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before_rec_cd)
            cooldown_path.unlink()

            # 4. Reconcile with delete rc 5 keeps slot/retained intact.
            cfg["list"] = {
                "rc": 0,
                "rows": [
                    ["vm-foreign-9", corr_id, "foreign"],
                    ["vm-orphan-7", corr_id, "own"],
                ],
            }
            cfg["delete"] = {"rc": 5}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_r5, doc_r5, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_r5, 5)
            self.assertTrue(doc_r5["ambiguous"])
            self.assertTrue((slot_dir / "retained").is_file())

            # Verify foreign VM was NEVER deleted; only own VM was targeted.
            del_calls = [c["argv"] for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "delete"]
            self.assertEqual(del_calls[-1], ["fakeprov", "delete", "vm-orphan-7", "acct-1"])
            self.assertFalse(any("vm-foreign-9" in argv for argv in del_calls))

            # 5. Reconcile with delete rc 0 clears slot/retained and unblocks acquire.
            cfg["delete"] = {"rc": 0}
            cfg["create"] = {"rc": 0, "vm_id": "vm-after-reconcile"}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_r0, doc_r0, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_r0, 0)
            self.assertEqual(doc_r0, {"status": "reconciled", "deleted": 1})
            self.assertFalse(slot_dir.exists())

            rc_new, doc_new, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_new, 0)
            self.assertEqual(doc_new["status"], "leased")
            _run_shim_cli(["release", doc_new["handle"]], env=env)

    def test_stale_unretained_slot_reclaim_vs_busy_slot_and_manual_reconcile(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            vm_state = root / "state"
            sessions_dir = vm_state / "vm-sessions"
            slot_dir = sessions_dir / "slot"
            slot_dir.mkdir(parents=True, mode=0o700)
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
            }

            # Missing pid file -> slot_busy, 0 creates.
            (slot_dir / "reservation.json").write_text(
                json.dumps({"create_sent": False, "correlation_id": "workro-" + "a" * 32}),
                encoding="utf-8",
            )
            rc_mp, doc_mp, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_mp, 2)
            self.assertEqual(doc_mp, {"status": "denied", "reason": "slot_busy"})

            # Live pid (current process) -> slot_busy, 0 creates.
            (slot_dir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
            rc_lp, doc_lp, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_lp, 2)
            self.assertEqual(doc_lp, {"status": "denied", "reason": "slot_busy"})

            # create_sent: true with dead pid (no retained file) -> STILL slot_busy, 0 creates.
            (slot_dir / "pid").write_text("999999999\n", encoding="utf-8")
            (slot_dir / "reservation.json").write_text(
                json.dumps({
                    "create_sent": True,
                    "provider": "fakeprov",
                    "account": "acct-1",
                    "correlation_id": "workro-" + "a" * 32,
                    "correlation_key_supported": False,
                }),
                encoding="utf-8",
            )
            rc_cs, doc_cs, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_cs, 2)
            self.assertEqual(doc_cs, {"status": "denied", "reason": "slot_busy"})
            self.assertEqual([c for c in _read_provider_calls(p_state) if "create" in c["argv"]], [])

            # Reconcile when correlation_key_supported is False -> manual_reconcile_required, 0 provider calls.
            calls_before = len(_read_provider_calls(p_state))
            rc_man, doc_man, _ = _run_shim_cli(["reconcile"], env=env)
            self.assertEqual(rc_man, 2)
            self.assertEqual(doc_man, {"status": "denied", "reason": "manual_reconcile_required"})
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

            # Unretained pre-create slot (create_sent: false + confirmed dead pid) IS reclaimed.
            (slot_dir / "reservation.json").write_text(
                json.dumps({"create_sent": False, "correlation_id": "workro-" + "a" * 32}),
                encoding="utf-8",
            )
            rc_ok, doc_ok, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_ok, 0)
            self.assertEqual(doc_ok["status"], "leased")
            _run_shim_cli(["release", doc_ok["handle"]], env=env)

    def test_persisted_cooldown_skips_release_delete_and_handles_denied(self):
        for stage in ("push", "exec_json"):
            for code in (429, 401, 403):
                with self.subTest(stage=stage, http_status=code), config_test_dir() as tmp:
                    root = Path(tmp)
                    cfg = _default_provider_cfg()
                    provider, cfg_path, p_state = _write_fake_provider(root, cfg)
                    cfg_dir = _write_adapter_config(root)
                    vm_state = root / "state"
                    tarball = _make_tarball(root / "repo.tar")
                    env = {
                        "PATH": os.environ.get("PATH", os.defpath),
                        "WORKRO_CONFIG_DIR": str(cfg_dir),
                        "PROVIDER_CMD": str(provider),
                        "PROVIDER_REPO": "example/repo",
                        "VM_STATE": str(vm_state),
                    }
                    adapter = VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                    lease = adapter.acquire()
                    self.assertEqual(lease.status, "leased")

                    # Create decoy run_tmp file to verify release wipes local run_tmp with zero network calls.
                    run_tmp = vm_state / "vm-sessions" / lease.handle / "run_tmp"
                    run_tmp.mkdir(mode=0o700)
                    (run_tmp / "ephemeral.tmp").write_text("wipe-me", encoding="utf-8")

                    # Inject 429/401/403 on push or exec-json.
                    if stage == "push":
                        cfg["push"] = {"rc": 3 if code == 429 else 4, "doc": {"http_status": code, "retry_after": 450}}
                    else:
                        cfg["exec_json"] = {"rc": 3 if code == 429 else 4, "doc": {"status": "error", "http_status": code, "retry_after": 450}}
                    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

                    run_res = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30)
                    self.assertEqual(run_res.status, "error")
                    self.assertEqual(run_res.http_status, code)

                    # Verify cooldown.json (0600) and session quiet_stop:true persisted.
                    cd_path = vm_state / "vm-sessions" / "cooldown.json"
                    self.assertTrue(cd_path.is_file())
                    self.assertEqual(stat.S_IMODE(cd_path.stat().st_mode), 0o600)
                    cd_doc = json.loads(cd_path.read_text(encoding="utf-8"))
                    self.assertEqual(cd_doc["http_status"], code)
                    self.assertTrue(cd_doc["post_create"])
                    if code == 429:
                        self.assertGreaterEqual(cd_doc["backoff_until_epoch"] - cd_doc["recorded_at_epoch"], 450)
                    else:
                        self.assertIsNone(cd_doc["backoff_until_epoch"])

                    sess_doc = json.loads((vm_state / "vm-sessions" / lease.handle / "session.json").read_text(encoding="utf-8"))
                    self.assertTrue(sess_doc["quiet_stop"])

                    # Subsequent run sends 0 provider calls.
                    calls_before_run2 = len(_read_provider_calls(p_state))
                    run2 = adapter.run(lease, ["--tarball", str(tarball), "--suite-cmd", "true"], suite_timeout=30)
                    self.assertEqual(run2.status, "error")
                    self.assertEqual(len(_read_provider_calls(p_state)), calls_before_run2)

                    # Separate release process wipes run_tmp, sends ZERO delete calls, keeps slot/retained, returns unknown!
                    adapter2 = VMLeaseAdapter(env=env, env_allowlist=KEYLESS_ENV_ALLOWLIST)
                    rel = adapter2.release(lease)
                    self.assertEqual(rel.status, "unknown")
                    self.assertEqual(rel.http_status, code)
                    self.assertFalse(run_tmp.exists())
                    self.assertTrue((vm_state / "vm-sessions" / "slot" / "retained").is_file())
                    del_calls = [c for c in _read_provider_calls(p_state) if len(c["argv"]) >= 2 and c["argv"][1] == "delete"]
                    self.assertEqual(del_calls, [])

                    # Next acquire sees persisted cooldown -> cooling_down with 0 provider calls.
                    calls_before_acq2 = len(_read_provider_calls(p_state))
                    acq2 = adapter2.acquire()
                    self.assertEqual(acq2.status, "cooling_down")
                    self.assertEqual(acq2.http_status, code)
                    self.assertEqual(len(_read_provider_calls(p_state)), calls_before_acq2)

        # Even if 429 cooldown expires, quiet_stop on session STILL skips release delete; and release denied keeps slot/retained.
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider, _, p_state = _write_fake_provider(root, _default_provider_cfg())
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            handle = acq["handle"]

            # Invalid handle release returns rc 2 (denied) and leaves slot/retained intact.
            rc_bad, doc_bad, _ = _run_shim_cli(["release", "--invalid-handle"], env=env)
            self.assertEqual(rc_bad, 2)
            self.assertEqual(doc_bad["status"], "denied")
            self.assertTrue((vm_state / "vm-sessions" / "slot" / "retained").is_file())

            # Active cooldown.json alone (even with quiet_stop=False on session) MUST skip release delete.
            (vm_state / "vm-sessions" / "cooldown.json").write_text(
                json.dumps({
                    "provider": "fakeprov",
                    "account": "acct-1",
                    "http_status": 429,
                    "recorded_at_epoch": int(time.time()),
                    "backoff_until_epoch": int(time.time()) + 600,
                    "handle": None,
                    "post_create": True,
                    "reason": "active_429_only",
                }),
                encoding="utf-8",
            )
            calls_before_cd_only = len(_read_provider_calls(p_state))
            rc_cd_only, doc_cd_only, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_cd_only, 4)
            self.assertTrue(doc_cd_only["ambiguous"])
            self.assertEqual(doc_cd_only["reason"], "cooldown_active")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before_cd_only)
            self.assertTrue((vm_state / "vm-sessions" / "slot" / "retained").is_file())

            # Mark quiet_stop on session with expired cooldown.json -> release STILL sends 0 delete calls.
            sess_path = vm_state / "vm-sessions" / handle / "session.json"
            sess = json.loads(sess_path.read_text(encoding="utf-8"))
            sess["quiet_stop"] = True
            sess["quiet_stop_http_status"] = 429
            sess_path.write_text(json.dumps(sess), encoding="utf-8")
            (vm_state / "vm-sessions" / "cooldown.json").write_text(
                json.dumps({
                    "provider": "fakeprov",
                    "account": "acct-1",
                    "http_status": 429,
                    "recorded_at_epoch": 1000,
                    "backoff_until_epoch": 1300,
                    "handle": handle,
                    "post_create": True,
                    "reason": "expired_429",
                }),
                encoding="utf-8",
            )
            calls_before_rel = len(_read_provider_calls(p_state))
            tarball = _make_tarball(root / "qs.tar")
            rc_qr, doc_qr, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                env=env,
            )
            self.assertEqual(rc_qr, 3)
            self.assertEqual(doc_qr["error"], "quiet_stop_active")
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before_rel)

            rc_q, doc_q, _ = _run_shim_cli(["release", handle], env=env)
            self.assertEqual(rc_q, 4)
            self.assertTrue(doc_q["ambiguous"])
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before_rel)
            self.assertTrue((vm_state / "vm-sessions" / "slot" / "retained").is_file())

    def test_pre_create_cooldown_clears_slot_and_corrupt_cooldown_fails_closed(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 3, "doc": {"http_status": 429, "retry_after": 60}}
            provider, cfg_path, p_state = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
            }

            rc, doc, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 3)
            self.assertEqual(doc["status"], "cooling_down")
            self.assertEqual(doc["http_status"], 429)
            # Pre-create 429 clears slot/retained while persisting cooldown.json (>= 300s minimum backoff).
            self.assertFalse((vm_state / "vm-sessions" / "slot").exists())
            cd_path = vm_state / "vm-sessions" / "cooldown.json"
            cd_doc = json.loads(cd_path.read_text(encoding="utf-8"))
            self.assertFalse(cd_doc["post_create"])
            self.assertGreaterEqual(cd_doc["backoff_until_epoch"] - cd_doc["recorded_at_epoch"], 300)

            # Corrupt cooldown.json fails closed with 0 provider calls.
            cd_path.write_text("{corrupt", encoding="utf-8")
            calls_before = len(_read_provider_calls(p_state))
            rc_c, doc_c, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_c, 3)
            self.assertEqual(doc_c, {"status": "cooling_down", "reason": "corrupt_cooldown_state"})
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

            # 401/403 stays blocked indefinitely until manually removed.
            cd_path.write_text(
                json.dumps({
                    "provider": "fakeprov",
                    "account": "acct-1",
                    "http_status": 401,
                    "recorded_at_epoch": 1,
                    "backoff_until_epoch": None,
                    "handle": None,
                    "post_create": False,
                    "reason": "auth_rejected",
                }),
                encoding="utf-8",
            )
            rc_401, doc_401, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc_401, 3)
            self.assertEqual(doc_401["status"], "cooling_down")
            self.assertEqual(doc_401["http_status"], 401)
            self.assertEqual(len(_read_provider_calls(p_state)), calls_before)

    def test_refusal_and_error_redaction_strips_vm_id_account_and_urls(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = _default_provider_cfg()
            cfg["create"] = {"rc": 0, "vm_id": "vm-secret-id-99"}
            provider, cfg_path, _ = _write_fake_provider(root, cfg)
            vm_state = root / "state"
            tarball = _make_tarball(root / "repo.tar")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "PROVIDER_CMD": str(provider),
                "PROVIDER_REPO": "example/repo",
                "VM_STATE": str(vm_state),
            }
            rc, acq, _ = _run_shim_cli(["acquire"], env=env)
            self.assertEqual(rc, 0)
            handle = acq["handle"]

            cfg["exec_json"] = {
                "rc": 4,
                "doc": {
                    "status": "error",
                    "error": "failed on vm-secret-id-99 for acct-1 at https://api.example.invalid/v1/box",
                },
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            rc_r, doc_r, _ = _run_shim_cli(
                ["run", handle, "--tarball", str(tarball), "--suite-cmd", "true", "--timeout", "30"],
                env=env,
            )
            self.assertEqual(rc_r, 4)
            self.assertEqual(doc_r["status"], "error")
            serialized = json.dumps(doc_r)
            self.assertNotIn("vm-secret-id-99", serialized)
            self.assertNotIn("acct-1", serialized)
            self.assertNotIn("https://api.example.invalid", serialized)


if __name__ == "__main__":
    unittest.main()
