"""Shared helpers and base fixture class for VM writer shared-lane tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional
import unittest

from tests._helpers_remote_dispatch import ok_runner, write_repo_policy
from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import mail_address
from workro import exec_local, remote_dispatch, rule_bundle
from workro.ledger import Ledger


def _synthetic_writer_value() -> bytes:
    return bytes(65 + (i * 7) % 26 for i in range(48))


def _write_writer_config(config_dir: Path, *, prefix: str = "0123456789abcdef") -> Path:
    directory = Path(os.path.realpath(config_dir)) / "private"
    directory.mkdir(mode=0o700, exist_ok=True)
    key = directory / "value"
    key.write_bytes(_synthetic_writer_value() + b"\n")
    key.chmod(0o600)
    model = "synthetic-model"
    key.with_suffix(".models").write_text(model + "\n", encoding="utf-8")
    (config_dir / "vm-writer.json").write_text(json.dumps({
        "key_file": str(key), "gateway_base_url": "https://[::1]/test", "model": model,
        "claude_sha256_prefix": prefix, "claude_version": "fixture version 1",
        "image": "synthetic-writer",
    }), encoding="utf-8")
    return key


ORCA, VM = "remote-a", "vm_free"
LANES = (ORCA, VM)
HANDLE = "vm-h1"
VERIFY = ["python3 tools/check_answer.py"]
NOW = 1700000000.0
PATCH = (
    "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n def answer():\n-    return 41\n+    return 42\n"
)

_ENTRY = """#!{python}
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
row = {{"argv": argv}}
if argv and argv[0] == "run" and "--tarball" in argv:
    tar = argv[argv.index("--tarball") + 1]
    row["tarball_gzip"] = os.path.isfile(tar) and open(tar, "rb").read(2) == b"\\x1f\\x8b"
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(row) + "\\n")
with open(os.path.join(here, "scenario.json")) as fh:
    scen = json.load(fh)
resp = scen.get(argv[0], {{}})
if argv[0] == "run" and "stage_patch" in resp:
    stage = argv[argv.index("--writer-stage") + 1]
    subprocess.run(["git", "-C", stage, "apply", "--index", "-"],
                   input=resp["stage_patch"].encode(), check=True)
    tree = subprocess.check_output(["git", "-C", stage, "write-tree"], text=True).strip()
    proof = {{"scanned_tree": tree}}
    if "--expected-model" in argv and "--expected-family" in argv:
        proof["actual_model"] = argv[argv.index("--expected-model") + 1]
        proof["actual_family"] = argv[argv.index("--expected-family") + 1]
    resp["out"]["stdout"] = json.dumps(proof)
sys.stdout.write(json.dumps(resp.get("out", {{}})))
sys.exit(resp.get("rc", 0))
"""


def _default_scenario() -> Dict[str, Any]:
    return {
        "acquire": {"rc": 0, "out": {"status": "leased", "handle": HANDLE}},
        "run": {"rc": 0, "stage_patch": PATCH, "out": {"status": "exited", "exit_code": 0}},
        "release": {"rc": 0, "out": {"status": "released"}},
    }


class _OsWithFailingFdopen:
    """Module proxy: os for exec_local_support whose fdopen fails once, after the exclusive create."""

    def __init__(self) -> None:
        self.failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def fdopen(self, fd, *args, **kwargs):
        if not self.failed:
            self.failed = True
            raise OSError("synthetic write failure")
        return os.fdopen(fd, *args, **kwargs)


class VMWriterSharedTestBase(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare)], check=True)
        self.entry_dir = self.root / "vmentry"
        self.entry_dir.mkdir()
        self.entry = self.entry_dir / "vm-entry"
        self.entry.write_text(_ENTRY.format(python=sys.executable), encoding="utf-8")
        self.entry.chmod(0o700)
        self.set_scenario(_default_scenario())
        self.write_local_exec()
        key = _write_writer_config(self.config_dir)
        key.with_suffix(".models").write_text("synthetic-model\ngpt-5.4\n", encoding="utf-8")
        self._n = 0

    # -- fixtures ---------------------------------------------------------------------------
    def write_local_exec(self, *, push_url: Optional[str] = None, push_credential: Optional[Dict[str, Any]] = None) -> None:
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: push_url or self.bare.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": {
                "enabled": True, "command": "orca", "environment": "remote-a-env",
                "repo_selectors": {self.REPO: "id:proj-remote-a"}, "agents": ["codex", "grok"],
                "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
                "poll_interval_s": 5, "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 300, "release_s": 15},
            },
        }
        if push_credential is not None:
            local_exec["push_credential"] = push_credential
        self.write_operator_configs(local_exec=local_exec)
        self.set_policy(local_only=False)

    def set_policy(self, *, local_only: bool) -> None:
        write_repo_policy(self.config_dir, self.REPO, local_only=local_only)
        # write_repo_policy owns config.json; keep the VM lease entry next to the policy pointer.
        (self.config_dir / "config.json").write_text(json.dumps({
            "legacy_repo_policy_path": "legacy-policy.json", "vm_lease_entry": str(self.entry),
        }), encoding="utf-8")

    def set_scenario(self, scenario: Dict[str, Any]) -> None:
        (self.entry_dir / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")

    def scenario(self, **overrides: Any) -> None:
        doc = _default_scenario()
        doc.update(overrides)
        self.set_scenario(doc)

    def vm_calls(self) -> List[Dict[str, Any]]:
        path = self.entry_dir / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def verbs(self) -> List[str]:
        return [c["argv"][0] for c in self.vm_calls()]

    def new_ledger(self) -> Ledger:
        self._n += 1
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        return Ledger(str(self.root / f"state-{self._n}"))

    def record(self, lane: str, *, node_id: str = "impl-1", task_id: str = "task-1", attempt_id: int = 1,
               base_sha: Optional[str] = None, node_type: str = "implement") -> exec_local.DispatchRecord:
        # Both lanes carry a real writer agent and family; only the lane id and placement differ.
        orca = lane == ORCA
        return exec_local.DispatchRecord(
            node_id=node_id, task_id=task_id, attempt_id=attempt_id,
            lane="codex-remote" if orca else "instabox-vm", agent="codex",
            model="gpt-5.4", effort="high", account_handle="acct-a1",
            target_repo_key=self.REPO, base_sha=base_sha or self.base_sha, owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: make answer() return 42.", node_type=node_type,
            family="openai", fence=1, rules_digest=rule_bundle.rules_digest(self.repo_dir),
        )

    def handover(self, node_id: str = "impl-1", *, acceptance: Optional[List[str]] = VERIFY) -> Dict[str, Any]:
        doc: Dict[str, Any] = {"node": node_id, "data_level": "normal"}
        if acceptance is not None:
            doc["acceptance"] = list(acceptance)
        return doc

    def run_lane(self, lane: str, rec: exec_local.DispatchRecord, ledger: Ledger, **kwargs: Any) -> exec_local.ExecutionResult:
        kwargs.setdefault("handover", self.handover(rec.node_id))
        kwargs.setdefault("runner", ok_runner("ctx_shared01"))
        return remote_dispatch.execute_remote(rec, placement=lane, ledger=ledger, config_dir=self.config_dir, now=NOW, **kwargs)

    def assert_ok(self, lane: str, res: exec_local.ExecutionResult) -> None:
        self.assertEqual((res.status, res.submitted), ("submitted" if lane == ORCA else "completed", True), res)

    def files_under(self, ledger: Ledger, category: str) -> List[Path]:
        base = Path(ledger.state_dir) / category
        return [p for p in base.rglob("*") if p.is_file()] if base.exists() else []

    def assert_clean_reject(self, ledger: Ledger, res: exec_local.ExecutionResult, reason: str, *, seeded: int = 0) -> None:
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, reason))
        self.assertEqual(self.files_under(ledger, "specs"), [])
        self.assertEqual(self.files_under(ledger, "vm_tarballs"), [])
        self.assertEqual(len(ledger.read_events()), seeded)
        self.assertEqual(self.vm_calls(), [])

    def git(self, repo: Path, *args: str) -> str:  # type: ignore[override]
        return super().git(repo, *args)

    def push_commit(self, *, keep_rules: bool) -> str:
        """Commit on the local repo (so the VM tarball can pin it) and push it to the bare remote."""
        branch = f"rework-{'rules' if keep_rules else 'norules'}"
        self.git(self.repo_dir, "checkout", "-q", "-b", branch, self.base_sha)
        (self.repo_dir / "src" / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
        if not keep_rules:
            self.git(self.repo_dir, "rm", "-q", "AGENTS.md")
        self.git(self.repo_dir, "add", "-A")
        self.git(self.repo_dir, "commit", "-q", "-m", "synthetic rework base")
        sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        self.git(self.repo_dir, "push", "-q", self.bare.as_uri(), f"HEAD:refs/heads/{branch}")
        self.git(self.repo_dir, "checkout", "-q", "-")
        return sha

    def seed_rework(self, ledger: Ledger, node_id: str, commit: str) -> None:
        ledger.append({"type": "reject", "node": node_id, "graph": "task-1", "attempt": 1, "reason": "review_rework",
                       "commit": commit, "timestamp": NOW - 10})

