"""Isolated Module 2 routing acceptance fixtures against the current routing API.

Purely synthetic configs, snapshots, ledgers, git repositories, and stubs; zero
production edits, zero network calls, zero real VMs or credentials. All temporary
directories are resolved with ``os.path.realpath`` and ``HOME``, ``TMPDIR``,
``WORKRO_CONFIG_DIR``, and ``WORKRO_STATE_DIR`` are isolated inside each test's
own directory.

Expectations expressed:
1. A restricted repo routed to cloud or VM yields zero starts.
2. With a concurrency cap of 1, two simultaneous claims admit one and the other
   is rerouted or waits.
3. A high-risk review with no independent second family is blocked.
4. An uncertain VM result keeps its slot.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests._helpers_route import (
    ROUTE_NOW,
    build_env as _build_env,
    limits as _limits,
    make_account as _make_account,
    make_lane as _make_lane,
    make_node as _make_node,
    make_rating as _make_rating,
    repo_policy as _repo_policy,
    verified_writer as _verified_writer,
)
from tests.cli_harness import CliFlowMixin
from workro import cli
from workro import dispatch as workro_dispatch
from workro import exec_local
from workro import host_reservations
from workro import load_telemetry
from workro import plane_status
from workro.ledger import Ledger
from workro.policy import policy_digest
from workro.route import preflight_lanes_config, route
from workro.vm_adapter import LeaseResult, VMLeaseAdapter


_LANE_CAP_KEY = workro_dispatch.LANE_INFLIGHT_CAP_KEY
_PLACEMENT_CAP_KEY = workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY
_SYNTH_SHA = "a" * 40
_SYNTH_LOCAL_LOAD = {"loadavg": [0.25, 0.5, 0.75], "writer_processes": 0}


def _local_orca_lane(lane_id: str = "local_orca_worker", *, agent: str = "codex", priority: int = 1) -> dict:
    return {
        "id": lane_id,
        "agent": agent,
        "account_lane": agent,
        "placement": "local",
        "priority": priority,
        "key": "direct",
        "status": "live",
        "entry": "orca orchestration worker-start",
        "submit_point": "orca_worker_start_invoked",
        "reject_codes": [17, "REJECTED_PREFLIGHT"],
        "probe": "fixture probe",
        "source": "fixture",
    }


def _vm_accept_lane(lane_id: str = "instabox-vm") -> dict:
    return {
        "id": lane_id,
        "agent": "vm",
        "account_lane": "instabox",
        "placement": "vm_pro",
        "priority": 0,
        "key": "none",
        "status": "live",
        "entry": "scripts/vm/keyless_entry.py",
        "submit_point": "lease acquired",
        "reject_codes": [2, 3, 4, 5, "REJECTED_PREFLIGHT"],
        "probe": "fixture probe",
        "source": "fixture",
    }


def _write_vm_stub_script(
    root: Path,
    responses,
    *,
    name: str = "fake-vm-entry",
) -> tuple[Path, Path]:
    """Create a portable POSIX sh VM lease entry stub logging every invocation."""
    state_dir = root / f"{name}-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    for idx, (rc, payload) in enumerate(responses, 1):
        (state_dir / f"rc_{idx}").write_text(f"{rc}\n", encoding="utf-8")
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (state_dir / f"out_{idx}").write_text(text + "\n", encoding="utf-8")
    entry = root / name
    entry.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        f'DIR="{state_dir}"\n'
        'line=""\n'
        'for a in "$@"; do\n'
        '  line="${line}[${a}]"\n'
        "done\n"
        'printf \'%s\\n\' "$line" >> "$DIR/calls.log"\n'
        "n=1\n"
        'if [ -f "$DIR/idx" ]; then read -r n < "$DIR/idx"; fi\n'
        'printf \'%s\\n\' "$((n + 1))" > "$DIR/idx"\n'
        'if [ -s "$DIR/out_$n" ]; then cat "$DIR/out_$n"; fi\n'
        'if [ ! -f "$DIR/rc_$n" ]; then exit 99; fi\n'
        'read -r rc < "$DIR/rc_$n"\n'
        'exit "$rc"\n',
        encoding="utf-8",
    )
    entry.chmod(0o755)
    return Path(os.path.realpath(str(entry))), state_dir / "calls.log"


def _read_call_lines(calls_log: Path) -> list[str]:
    if not calls_log.exists():
        return []
    return [line for line in calls_log.read_text(encoding="utf-8").splitlines() if line]


class _IsolatedM2FixtureMixin(CliFlowMixin):
    """CliFlowMixin with realpath-resolved temp dirs and isolated HOME/TMPDIR/state."""

    def setUp(self) -> None:
        self._env_tmp = tempfile.TemporaryDirectory(prefix="workro-m2-env-")
        self._env_root = Path(os.path.realpath(self._env_tmp.name))
        self.home_dir = self._env_root / "home"
        self.tmp_dir = self._env_root / "tmp"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "TMPDIR": str(self.tmp_dir),
            },
        )
        self._env_patch.start()
        self._load_telemetry_patch = patch.object(
            load_telemetry,
            "sample_local_load",
            side_effect=lambda: copy.deepcopy(_SYNTH_LOCAL_LOAD),
        )
        self._load_telemetry_patch.start()
        self.addCleanup(self._load_telemetry_patch.stop)
        try:
            super().setUp()
        except BaseException:
            self._env_patch.stop()
            self._env_tmp.cleanup()
            raise

        self.root = Path(os.path.realpath(str(self.root)))
        self.state = os.path.realpath(self.state)
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self._workro_env_patch = patch.dict(
            os.environ,
            {
                "WORKRO_CONFIG_DIR": str(self.config_dir),
                "WORKRO_STATE_DIR": self.state,
            },
        )
        self._workro_env_patch.start()
        self.ledger = Ledger(self.state)
        self._fake_cloud_script = self.root / "bin" / "fake-cloud-dispatch.sh"
        self._fake_cloud_script.parent.mkdir(parents=True, exist_ok=True)
        self._fake_cloud_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self._fake_cloud_script.chmod(0o755)
        self._fake_cloud_script = Path(os.path.realpath(str(self._fake_cloud_script)))

    def tearDown(self) -> None:
        self._workro_env_patch.stop()
        try:
            super().tearDown()
        finally:
            self._env_patch.stop()
            self._env_tmp.cleanup()

    def _update_config(self, filename: str, **fields) -> dict:
        path = self.config_dir / filename
        doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        doc.update(fields)
        path.write_text(json.dumps(doc), encoding="utf-8")
        return doc

    def _commit_worktree_change(self, worktree_path: str, rel_path: str, content: str) -> str:
        wt = Path(os.path.realpath(str(worktree_path)))
        target = wt / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def _write_egress_policy(self, repos: dict) -> None:
        legacy = {"repos": {name: dict(entry) for name, entry in repos.items()}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        self._update_config("config.json", legacy_repo_policy_path="legacy-policy.json")
        pol = {
            "version": 1,
            "repos": {name: dict(entry) for name, entry in repos.items()},
            "legacy_policy_path": "legacy-policy.json",
        }
        pol["sha256"] = policy_digest(pol)
        (self.config_dir / "repo-policy.json").write_text(json.dumps(pol), encoding="utf-8")

    def _route_with_snapshot(self, node_id: str, *extra_args: str, snapshot=None):
        snap = self.fresh_snapshot() if snapshot is None else snapshot
        snap["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                               "taken_at": snap["taken_at"], "reason": None}
        with patch("workro.cli.readings.snapshot", return_value=snap):
            return self.invoke("route", node_id, *extra_args)

    def _configure_cloud_remote_exec(self) -> None:
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["repos"] = {self.REPO: str(self.repo_dir)}
        local_exec["remote_dispatch"] = {
            "script": str(self._fake_cloud_script),
            "host": "synth-remote-host",
            "worktree": f"id:wt-1::{self.repo_dir}",
            "where": "cloud",
            "wait_timeout_s": 60,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

    def _make_cloud_and_local_runner(
        self,
        *,
        dispatch_id: str = "ctx_m2_0001",
        remote_term: str = "term_m2_0001",
        remote_branch: str = "workro/m2-cloud-1",
    ):
        base_runner, calls = self.make_runner(dispatch_id=dispatch_id)

        def runner(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd and cmd[0] == "ssh":
                calls.append((cmd, cwd))
                proc = subprocess.run(
                    ["/bin/sh", "-c", cmd[-1]],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)
            if cmd and cmd[0] == str(self._fake_cloud_script):
                calls.append((cmd, cwd))
                return exec_local.CommandResult(0, f"terminal={remote_term} branch={remote_branch}\n", "")
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        return runner, calls


class RestrictedRepoZeroStartsFixtureTests(_IsolatedM2FixtureMixin, unittest.TestCase):
    """Expectation 1: a restricted repo routed to cloud or VM yields zero starts."""

    def test_restricted_repo_route_api_blocks_cloud_and_vm_for_implement_and_vm_accept(self) -> None:
        ratings = [
            _make_rating("impl-agy", task_type="implement", agent="agy", family="google", group="google", model="gemini-2.5-pro", priority=0),
            _make_rating("impl-cursor", task_type="implement", agent="cursor", family="cursor", group="cursor", model="composer-2.5", priority=1),
            _make_rating("impl-grok", task_type="implement", agent="grok", family="xai", group="xai", model="grok-4", priority=2),
        ]
        lanes = [
            _make_lane("agy-cloud", agent="agy", placement="agy_cloud", priority=0),
            _make_lane("cursor-cloud", agent="cursor", placement="cursor_cloud", priority=1),
            _make_lane("grok-vm", agent="grok", placement="vm_pro", priority=2),
            _vm_accept_lane("instabox-vm"),
        ]
        accounts = [
            _make_account("acct-g1", lane="agy", family="google", group="google"),
            _make_account("acct-u1", lane="cursor", family="cursor", group="cursor"),
            _make_account("acct-x1", lane="grok", family="xai", group="xai"),
        ]
        config, snapshot = _build_env(
            ratings,
            lanes,
            accounts,
            repos={
                "org-a/repo-restricted": {"local_only": True},
                "org-a/repo-open": {"local_only": False},
            },
        )

        # Policy-restricted, unlisted, and data_level-restricted repos cannot route to cloud or VM.
        restricted_nodes = (
            ("policy_local_only", _make_node(repo="org-a/repo-restricted")),
            ("unlisted_repo", _make_node(repo="org-a/repo-unlisted")),
            ("data_level_local_only", _make_node(repo="org-a/repo-open", data_level="local_only")),
            ("data_level_phi", _make_node(repo="org-a/repo-open", data_level="phi")),
        )
        for label, impl_node in restricted_nodes:
            for target_placement in ("agy_cloud", "cursor_cloud", "vm_pro"):
                with self.subTest(case=label, placement=target_placement):
                    res = route(impl_node, config, snapshot, ROUTE_NOW, placement_constraint=target_placement)
                    self.assertIsNone(res["placement"], res)
                    self.assertIsNone(res["lane_id"], res)
                    expected = ("data_level_phi_no_model",) if label == "data_level_phi" else ("no_legal_candidate", "data_level_local_only")
                    self.assertIn(res["reason"], expected)

        for label, vm_node in (
            ("policy_local_only", _make_node(node_id="vm-1", task_type="vm_accept", repo="org-a/repo-restricted")),
            ("unlisted_repo", _make_node(node_id="vm-2", task_type="vm_accept", repo="org-a/repo-unlisted")),
            ("data_level_local_only", _make_node(node_id="vm-3", task_type="vm_accept", repo="org-a/repo-open", data_level="local_only")),
            ("data_level_phi", _make_node(node_id="vm-4", task_type="vm_accept", repo="org-a/repo-open", data_level="phi")),
        ):
            with self.subTest(vm_accept_case=label):
                res = route(vm_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_pro")
                self.assertIsNone(res["placement"], res)
                self.assertIsNone(res["lane_id"], res)
                self.assertEqual(res["reason"], "data_level_phi_no_model" if label == "data_level_phi" else "data_level_local_only")

        # Preflight also blocks restricted repos pinned to cloud or VM.
        self._update_config("lanes.json", stages=[{"name": "work", "placement_constraint": "any"}], lanes=lanes)
        self._write_egress_policy({"org-a/repo-restricted": {"local_only": True}})
        for target_placement in ("agy_cloud", "cursor_cloud", "vm_pro"):
            with self.subTest(preflight_placement=target_placement):
                err = preflight_lanes_config(
                    self.config_dir,
                    repo="org-a/repo-restricted",
                    placement_constraint=target_placement,
                )
                self.assertIsNotNone(err)
                self.assertIn("local_only", err)

        # Knock-out control: an unrestricted normal repo DOES route to cloud (implement) and VM (vm_accept).
        open_cloud = route(
            _make_node(repo="org-a/repo-open"),
            config,
            snapshot,
            ROUTE_NOW,
            placement_constraint="agy_cloud",
        )
        self.assertEqual((open_cloud["placement"], open_cloud["lane_id"]), ("agy_cloud", "agy-cloud"))
        open_vm = route(
            _make_node(node_id="vm-open", task_type="vm_accept", repo="org-a/repo-open"),
            config,
            snapshot,
            ROUTE_NOW,
            placement_constraint="vm_pro",
        )
        self.assertEqual((open_vm["placement"], open_vm["lane_id"]), ("vm_pro", "instabox-vm"))

    def test_restricted_repo_cli_route_and_dispatch_to_cloud_yields_zero_starts(self) -> None:
        self._configure_cloud_remote_exec()
        self._update_config(
            "routing.json",
            ratings=[
                {
                    "id": "impl-agy", "source": "owner line", "task_type": "implement",
                    "agent": "agy", "family": "google", "group": "google",
                    "model": "gemini-4-neon", "effort": "high", "priority": 0,
                },
                {
                    "id": "impl-cursor", "source": "owner line", "task_type": "implement",
                    "agent": "cursor", "family": "cursor", "group": "cursor",
                    "model": "composer-2.5", "effort": "high", "priority": 1,
                },
            ],
            groups={"google": ["google"], "cursor": ["cursor"]},
            group_members={"google": ["acct-g1"], "cursor": ["acct-u1"]},
            model_tiers={"gemini-4-neon": "L", "composer-2.5": "L"},
        )
        self._update_config(
            "lanes.json",
            stages=[{"name": "build", "placement_constraint": "any"}],
            lanes=[
                _make_lane("agy-cloud", agent="agy", placement="agy_cloud", priority=0),
                _make_lane("cursor-cloud", agent="cursor", placement="cursor_cloud", priority=1),
            ],
        )
        self._update_config(
            "readings-map.json",
            lanes={
                "agy": {"group": "google", "required_windows": ["5h", "7d"]},
                "cursor": {"group": "cursor", "required_windows": ["5h", "7d"]},
            },
            providers={},
        )
        snap = {
            "taken_at": datetime.now(timezone.utc).isoformat(),
            "accounts": [
                _make_account("acct-g1", lane="agy", family="google", group="google"),
                _make_account("acct-u1", lane="cursor", family="cursor", group="cursor"),
            ],
            "key_allow": [],
            "local": {"active_workers": 0, "external_procs": 2, "state": "enough"},
        }

        cases = (
            ("policy_local_only", "impl-pol", "normal", True),
            ("data_level_local_only", "impl-dl", "local_only", False),
            ("data_level_phi", "impl-phi", "phi", False),
        )
        for label, item_ref, data_level, policy_local_only in cases:
            with self.subTest(case=label):
                self._write_egress_policy({self.REPO: {"local_only": policy_local_only, "repo_class": "normal"}})
                handover = {
                    "item_ref": item_ref,
                    "repo": self.REPO,
                    "acceptance": ["checks pass"],
                    "data_level": data_level,
                    "risk_tier": "small",
                    "handed_at": "2026-12-09T10:00:00Z",
                    "kind": "implement",
                    "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                    "base_sha": self.base_sha,
                    "owned_files": [f"src/{item_ref}.py"],
                }
                self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
                self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
                self.assertEqual(self.invoke("plan", item_ref)[0], 0)
                ncode, nrows, _ = self.invoke("next")
                self.assertEqual((ncode, nrows[0]["node"]), (0, item_ref))

                for cloud_target in ("agy_cloud", "cursor_cloud"):
                    rcode, rrows, _ = self._route_with_snapshot(item_ref, "--placement", cloud_target, snapshot=snap)
                    self.assertEqual((rcode, rrows[0]["routed"]), (1, False), rrows)

                runner, calls = self._make_cloud_and_local_runner()
                dcode, drows, _ = self.invoke(
                    "dispatch", item_ref, "--spec-file", str(self.spec_file), runner=runner,
                )
                expected_disp_reason = "data_level_phi_no_model" if data_level == "phi" else "missing_route"
                self.assertEqual((dcode, drows[0]["dispatched"], drows[0]["reason"]), (1, False, expected_disp_reason))
                self.assertEqual(calls, [])
                node_events = [ev for ev in self.ledger.read_events() if ev.get("node") == item_ref]
                self.assertFalse(any(ev.get("type") in ("route", "submit") for ev in node_events))

                # Release claim cleanly before next subtest node.
                self.assertEqual(self.invoke("release", item_ref, "--reason", "fixture cleanup")[0], 0)

        # Knock-out control: normal data_level + egress-allowed policy routes to agy_cloud cleanly.
        self._write_egress_policy({self.REPO: {"local_only": False, "repo_class": "normal"}})
        self.intake_plan_claim(item_ref="impl-open", owned_files=["src/impl-open.py"])
        rcode, rrows, _ = self._route_with_snapshot("impl-open", "--placement", "agy_cloud", snapshot=snap)
        self.assertEqual((rcode, rrows[0]["routed"], rrows[0]["decision"]["placement"]), (0, True, "agy_cloud"))

    def test_restricted_repo_cli_route_and_dispatch_to_vm_yields_zero_starts(self) -> None:
        entry, calls_log = _write_vm_stub_script(
            self.root,
            [
                (0, {"status": "leased", "handle": "lease-should-not-start"}),
                (0, {"status": "exited", "exit_code": 0, "stdout": json.dumps({"sha": _SYNTH_SHA, "results": [{"exit_code": 0, "duration_ms": 5, "output_tail": ""}]})}),
                (0, {"status": "released"}),
            ],
            name="vm-restricted-stub",
        )
        self._update_config("config.json", vm_lease_entry=str(entry))
        self._update_config(
            "lanes.json",
            stages=[{"name": "build", "placement_constraint": "any"}],
            lanes=[_vm_accept_lane("instabox-vm")],
        )
        self._write_egress_policy({self.REPO: {"local_only": True, "repo_class": "normal"}})

        handover = {
            "item_ref": "verify-restricted",
            "repo": self.REPO,
            "kind": "vm_accept",
            "base_sha": _SYNTH_SHA,
            "acceptance": ["true"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "verify-restricted")[0], 0)
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, "verify-restricted"))
        claim = nrows[0]

        # Routing to vm_pro is refused for restricted repo.
        rcode, rrows, _ = self.invoke("route", "verify-restricted", "--placement", "vm_pro")
        self.assertEqual((rcode, rrows[0]["routed"], rrows[0]["reason"]), (1, False, "data_level_local_only"))

        # Dispatch without a route yields zero VM starts.
        dcode, drows, _ = self.invoke("dispatch", "verify-restricted", "--spec-file", str(self.handover_file))
        self.assertEqual((dcode, drows[0]["dispatched"], drows[0]["reason"]), (1, False, "missing_route"))
        self.assertEqual(_read_call_lines(calls_log), [])

        # Defense-in-depth: even with a pre-existing vm_pro route event, dispatch rechecks policy and yields zero starts.
        self.ledger.append({
            "type": "route",
            "node": "verify-restricted",
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "lane": "instabox-vm",
            "placement": "vm_pro",
            "agent": "vm",
            "reason": "routed",
        })
        dcode2, drows2, _ = self.invoke("dispatch", "verify-restricted", "--spec-file", str(self.handover_file))
        self.assertEqual((dcode2, drows2[0]["dispatched"], drows2[0]["reason"]), (1, False, "data_level_local_only"))
        self.assertEqual(_read_call_lines(calls_log), [])

        # Also verify data_level="local_only" is refused with zero VM starts even when repo policy allows egress.
        self._write_egress_policy({self.REPO: {"local_only": False, "repo_class": "normal"}})
        dl_handover_path = self.root / "verify-dl-handover.json"
        dl_handover = {
            "item_ref": "verify-dl-local",
            "repo": self.REPO,
            "kind": "vm_accept",
            "base_sha": _SYNTH_SHA,
            "acceptance": ["true"],
            "data_level": "local_only",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:02:00Z",
        }
        dl_handover_path.write_text(json.dumps(dl_handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(dl_handover_path))[0], 0)
        self.assertEqual(self.invoke("plan", "verify-dl-local")[0], 0)
        ncode_dl, nrows_dl, _ = self.invoke("next")
        self.assertEqual((ncode_dl, nrows_dl[0]["node"]), (0, "verify-dl-local"))
        rcode_dl, rrows_dl, _ = self.invoke("route", "verify-dl-local", "--placement", "vm_pro")
        self.assertEqual((rcode_dl, rrows_dl[0]["routed"], rrows_dl[0]["reason"]), (1, False, "data_level_local_only"))
        dcode_dl, drows_dl, _ = self.invoke("dispatch", "verify-dl-local", "--spec-file", str(dl_handover_path))
        self.assertEqual((dcode_dl, drows_dl[0]["dispatched"], drows_dl[0]["reason"]), (1, False, "missing_route"))
        self.assertEqual(_read_call_lines(calls_log), [])

        # Knock-out control: once policy permits egress on a normal handover, dispatch runs against the VM stub cleanly.
        dcode_ok, drows_ok, _ = self.invoke("dispatch", "verify-restricted", "--spec-file", str(self.handover_file))
        self.assertEqual((dcode_ok, drows_ok[0]["dispatched"], drows_ok[0]["status"]), (0, True, "completed"), drows_ok)
        self.assertEqual(len(_read_call_lines(calls_log)), 3)

    def test_restricted_repo_with_vm_free_lane_yields_zero_starts(self) -> None:
        vm_free_lane = dict(_vm_accept_lane("instabox-vm"), placement="vm_free")
        grok_free_lane = _make_lane("grok-vm-free", agent="grok", placement="vm_free", priority=1)
        ratings = [
            _make_rating("impl-grok", task_type="implement", agent="grok", family="xai", group="xai", model="grok-4", priority=0),
        ]
        accounts = [
            _make_account("acct-x1", lane="grok", family="xai", group="xai"),
        ]
        config, snapshot = _build_env(
            ratings,
            [vm_free_lane, grok_free_lane],
            accounts,
            repos={
                "org-a/repo-restricted": {"local_only": True},
                "org-a/repo-open": {"local_only": False},
            },
        )

        # Pure routing API: restricted / unlisted / non-normal data_level repos cannot route to vm_free (vm_accept or implement).
        for label, vm_node in (
            ("policy_local_only", _make_node(node_id="vmf-1", task_type="vm_accept", repo="org-a/repo-restricted")),
            ("unlisted_repo", _make_node(node_id="vmf-2", task_type="vm_accept", repo="org-a/repo-unlisted")),
            ("data_level_local_only", _make_node(node_id="vmf-3", task_type="vm_accept", repo="org-a/repo-open", data_level="local_only")),
            ("data_level_phi", _make_node(node_id="vmf-4", task_type="vm_accept", repo="org-a/repo-open", data_level="phi")),
        ):
            with self.subTest(vm_accept_free_case=label):
                res = route(vm_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_free")
                self.assertIsNone(res["placement"], res)
                self.assertIsNone(res["lane_id"], res)
                self.assertEqual(res["reason"], "data_level_phi_no_model" if label == "data_level_phi" else "data_level_local_only", res)

        for label, impl_node in (
            ("policy_local_only", _make_node(node_id="implf-1", repo="org-a/repo-restricted")),
            ("unlisted_repo", _make_node(node_id="implf-2", repo="org-a/repo-unlisted")),
            ("data_level_local_only", _make_node(node_id="implf-3", repo="org-a/repo-open", data_level="local_only")),
            ("data_level_phi", _make_node(node_id="implf-4", repo="org-a/repo-open", data_level="phi")),
        ):
            with self.subTest(impl_free_case=label):
                res = route(impl_node, config, snapshot, ROUTE_NOW, placement_constraint="vm_free")
                self.assertIsNone(res["placement"], res)
                self.assertIsNone(res["lane_id"], res)
                expected = ("data_level_phi_no_model",) if label == "data_level_phi" else ("no_legal_candidate", "data_level_local_only")
                self.assertIn(res["reason"], expected, res)

        # Preflight also blocks restricted repo pinned to vm_free.
        self._update_config("lanes.json", stages=[{"name": "work", "placement_constraint": "any"}], lanes=[vm_free_lane, grok_free_lane])
        self._write_egress_policy({"org-a/repo-restricted": {"local_only": True}})
        err = preflight_lanes_config(
            self.config_dir,
            repo="org-a/repo-restricted",
            placement_constraint="vm_free",
        )
        self.assertIsNotNone(err)
        self.assertIn("local_only", err)

        # CLI route and dispatch with a vm_free lane yield zero VM starts for restricted repos.
        entry, calls_log = _write_vm_stub_script(
            self.root,
            [
                (0, {"status": "leased", "handle": "lease-free-should-not-start"}),
                (0, {"status": "exited", "exit_code": 0, "stdout": json.dumps({"sha": _SYNTH_SHA, "results": [{"exit_code": 0, "duration_ms": 5, "output_tail": ""}]})}),
                (0, {"status": "released"}),
            ],
            name="vm-free-restricted-stub",
        )
        self._update_config("config.json", vm_lease_entry=str(entry))
        self._update_config(
            "lanes.json",
            stages=[{"name": "build", "placement_constraint": "any"}],
            lanes=[vm_free_lane],
        )
        self._write_egress_policy({self.REPO: {"local_only": True, "repo_class": "normal"}})

        handover = {
            "item_ref": "verify-free-restricted",
            "repo": self.REPO,
            "kind": "vm_accept",
            "base_sha": _SYNTH_SHA,
            "acceptance": ["true"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
        }
        self.handover_file.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "verify-free-restricted")[0], 0)
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, "verify-free-restricted"))
        claim = nrows[0]

        rcode, rrows, _ = self.invoke("route", "verify-free-restricted", "--placement", "vm_free")
        self.assertEqual((rcode, rrows[0]["routed"], rrows[0]["reason"]), (1, False, "data_level_local_only"))

        dcode, drows, _ = self.invoke("dispatch", "verify-free-restricted", "--spec-file", str(self.handover_file))
        self.assertEqual((dcode, drows[0]["dispatched"], drows[0]["reason"]), (1, False, "missing_route"))
        self.assertEqual(_read_call_lines(calls_log), [])

        # Defense-in-depth: even with a pre-existing vm_free route event, dispatch rechecks policy and yields zero starts.
        self.ledger.append({
            "type": "route",
            "node": "verify-free-restricted",
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "lane": "instabox-vm",
            "placement": "vm_free",
            "agent": "vm",
            "reason": "routed",
        })
        dcode2, drows2, _ = self.invoke("dispatch", "verify-free-restricted", "--spec-file", str(self.handover_file))
        self.assertEqual((dcode2, drows2[0]["dispatched"], drows2[0]["reason"]), (1, False, "data_level_local_only"))
        self.assertEqual(_read_call_lines(calls_log), [])

        # Knock-out control: an unrestricted normal repo DOES route vm_accept to vm_free.
        open_vm_free = route(
            _make_node(node_id="vm-open-free", task_type="vm_accept", repo="org-a/repo-open"),
            config,
            snapshot,
            ROUTE_NOW,
            placement_constraint="vm_free",
        )
        self.assertEqual((open_vm_free["placement"], open_vm_free["lane_id"]), ("vm_free", "instabox-vm"))
        self._write_egress_policy({self.REPO: {"local_only": False, "repo_class": "normal"}})
        rcode_ok, rrows_ok, _ = self.invoke("route", "verify-free-restricted", "--placement", "vm_free")
        self.assertEqual((rcode_ok, rrows_ok[0]["routed"], rrows_ok[0]["decision"]["placement"], rrows_ok[0]["decision"]["lane_id"]),
                         (0, True, "vm_free", "instabox-vm"), rrows_ok)


class ConcurrencyCapOneSimultaneousClaimsFixtureTests(_IsolatedM2FixtureMixin, unittest.TestCase):
    """Expectation 2: cap of 1 with two simultaneous claims admits one; the other reroutes or waits."""

    def _split_two_nodes(self, ids=("n-1", "n-2")) -> list:
        return [
            {
                "id": nid,
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": [f"src/{nid}.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            }
            for nid in ids
        ]

    def _race_two_dispatches(self, node_ids, runners_by_node):
        """Synchronize two threads right before dispatch's exclusive lock check (zero sleep)."""
        barrier = threading.Barrier(2, timeout=10)
        real_read = workro_dispatch.read_regular_text
        results = {}
        errors = []
        res_lock = threading.Lock()

        def gated_read(path: str) -> str:
            text = real_read(path)
            barrier.wait()
            return text

        def worker(nid: str) -> None:
            try:
                thread_ledger = Ledger(self.state)
                code, payload = workro_dispatch.dispatch_node(
                    ledger=thread_ledger,
                    node_id=nid,
                    spec_file=str(self.spec_file),
                    find_node_context=cli._find_node_context,
                    handover_record_loader=cli._handover_record,
                    runner=runners_by_node[nid],
                )
                with res_lock:
                    results[nid] = (code, payload)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                with res_lock:
                    errors.append((nid, exc))

        with patch("workro.dispatch.read_regular_text", side_effect=gated_read):
            threads = [threading.Thread(target=worker, args=(nid,)) for nid in node_ids]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), f"dispatch thread stuck for {node_ids}")

        self.assertEqual(errors, [])
        return results

    def test_cap_one_route_api_reroutes_to_fallback_or_waits_without_fallback(self) -> None:
        ratings = [
            _make_rating("impl-codex", task_type="implement", agent="codex", family="openai", group="openai", model="gpt-5.4", priority=0),
        ]
        cloud_lane = _make_lane("agy-cloud", agent="codex", placement="agy_cloud", priority=0)
        local_lane = _make_lane("local-fallback", agent="codex", placement="local", priority=1)
        accounts = [_make_account("acct-a1", lane="codex", family="openai", group="openai")]

        config_with_fallback, snapshot = _build_env(
            ratings,
            [cloud_lane, local_lane],
            accounts,
            repos={"org-a/repo-open": {"local_only": False}},
        )
        config_with_fallback["limits"] = _limits(
            local_workers=[1, 2],
            plane_caps={"cloud": 1, "remote": 2, "vm": 1, "local": 2},
            extra={_LANE_CAP_KEY: {"agy-cloud": 1}},
        )

        # Claim 1 admitted on agy-cloud at inflight=0.
        first = workro_dispatch.route_after_dispatch_failures(
            route, _make_node(node_id="n-1"), config_with_fallback, snapshot, ROUTE_NOW,
            events=[], fence=1, attempt=1,
        )
        self.assertEqual((first["lane_id"], first["placement"]), ("agy-cloud", "agy_cloud"))

        # Once claim 1 submits, claim 2 is rerouted to local-fallback.
        inflight_events = [
            {"type": "route", "node": "n-1", "attempt": 1, "fence": 1, "lane": "agy-cloud", "placement": "agy_cloud"},
            {"type": "submit", "node": "n-1", "attempt": 1, "fence": 1, "lane": "agy-cloud", "placement": "agy_cloud",
             "state": "submitted", "status": "submitted", "sample_ref": "term_1"},
        ]
        rerouted = workro_dispatch.route_after_dispatch_failures(
            route, _make_node(node_id="n-2"), config_with_fallback, snapshot, ROUTE_NOW,
            events=inflight_events, fence=1, attempt=1,
        )
        self.assertEqual((rerouted["lane_id"], rerouted["placement"]), ("local-fallback", "local"))
        self.assertIn({"cand": "agy-cloud/gpt-5.4", "reason": "lane_inflight_cap"}, rerouted["excluded"])

        # Without a fallback lane, claim 2 waits (blocked by cap) until claim 1 finishes.
        config_no_fallback = copy.deepcopy(config_with_fallback)
        config_no_fallback["lanes"]["lanes"] = [cloud_lane]
        waiting = workro_dispatch.route_after_dispatch_failures(
            route, _make_node(node_id="n-2"), config_no_fallback, snapshot, ROUTE_NOW,
            events=inflight_events, fence=1, attempt=1,
        )
        self.assertIsNone(waiting["placement"])
        self.assertEqual(waiting["reason"], "no_legal_candidate")
        self.assertIn({"cand": "agy-cloud/gpt-5.4", "reason": "lane_inflight_cap"}, waiting["excluded"])

        # Terminal receipt frees the slot so claim 2 is admitted.
        completed_events = [
            *inflight_events,
            {"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "lane": "agy-cloud",
             "placement": "agy_cloud", "state": "completed", "status": "completed", "exit_code": 0,
             "sample_ref": "term_1"},
        ]
        admitted_after = workro_dispatch.route_after_dispatch_failures(
            route, _make_node(node_id="n-2"), config_no_fallback, snapshot, ROUTE_NOW,
            events=completed_events, fence=1, attempt=1,
        )
        self.assertEqual((admitted_after["lane_id"], admitted_after["placement"]), ("agy-cloud", "agy_cloud"))

    def test_cap_one_two_simultaneous_claims_admit_one_and_other_reroutes(self) -> None:
        self._configure_cloud_remote_exec()
        self._write_egress_policy({self.REPO: {"local_only": False, "repo_class": "normal"}})
        self._update_config(
            "lanes.json",
            stages=[{"name": "build", "placement_constraint": "any"}],
            lanes=[
                _make_lane("agy-cloud", agent="codex", placement="agy_cloud", priority=0),
                _local_orca_lane("local_orca_worker", agent="codex", priority=1),
            ],
        )
        self._update_config(
            "limits.json",
            local_workers={"value": [4, 6], "source": "fixture"},
            plane_caps={"value": {"cloud": 1, "remote": 2, "vm": 1, "local": 6}},
            **{_LANE_CAP_KEY: {"agy-cloud": 1}, "max_inflight_dispatches": 4},
        )
        self.intake_plan_claim(item_ref="item-reroute", draft_split=self._split_two_nodes(("n-1", "n-2")))
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, "n-2"))

        # Both simultaneous claims route to the preferred cloud lane before either submits.
        for nid in ("n-1", "n-2"):
            rcode, rrows, _ = self._route_with_snapshot(nid)
            self.assertEqual((rcode, rrows[0]["decision"]["lane_id"]), (0, "agy-cloud"), rrows)

        r1, calls1 = self._make_cloud_and_local_runner(dispatch_id="ctx_r1", remote_term="term_r1", remote_branch="workro/n-1")
        r2, calls2 = self._make_cloud_and_local_runner(dispatch_id="ctx_r2", remote_term="term_r2", remote_branch="workro/n-2")
        race = self._race_two_dispatches(("n-1", "n-2"), {"n-1": r1, "n-2": r2})

        admitted = [nid for nid, (code, payload) in race.items() if code == 0 and payload["dispatched"]]
        refused = [nid for nid, (code, payload) in race.items() if code == 1 and not payload["dispatched"]]
        self.assertEqual(len(admitted), 1, race)
        self.assertEqual(len(refused), 1, race)
        winner, loser = admitted[0], refused[0]
        self.assertEqual(race[loser][1]["reason"], "workro_inflight_cap")
        loser_calls = calls1 if loser == "n-1" else calls2
        self.assertEqual(loser_calls, [])
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(self.ledger.read_events()), {"agy-cloud": 1})

        # Re-routing the non-admitted claim immediately reroutes it to the local fallback lane.
        rcode_reroute, rrows_reroute, _ = self._route_with_snapshot(loser)
        self.assertEqual(rcode_reroute, 0, rrows_reroute)
        self.assertEqual(
            (rrows_reroute[0]["decision"]["lane_id"], rrows_reroute[0]["decision"]["placement"]),
            ("local_orca_worker", "local"),
        )
        self.assertTrue(
            any(item["reason"] in ("lane_inflight_cap", "plane_inflight_cap")
                for item in rrows_reroute[0]["decision"]["excluded"]),
            rrows_reroute,
        )

        # Dispatching the rerouted claim on local succeeds while winner still holds the single cloud slot.
        fallback_runner, fallback_calls = self._make_cloud_and_local_runner(dispatch_id="ctx_rerouted")
        dcode_fb, drows_fb, _ = self.invoke("dispatch", loser, "--spec-file", str(self.spec_file), runner=fallback_runner)
        self.assertEqual((dcode_fb, drows_fb[0]["dispatched"]), (0, True), drows_fb)
        self.assertEqual(
            len([c for c, _ in fallback_calls if c[:3] == ["orca", "orchestration", "worker-start"]]),
            1,
        )
        events = self.ledger.read_events()
        self.assertEqual(
            workro_dispatch.count_inflight_dispatches_by_lane(events),
            {"agy-cloud": 1, "local_orca_worker": 1},
        )
        submit_events = [ev for ev in events if ev.get("type") == "submit"]
        self.assertEqual(len(submit_events), 2, submit_events)
        self.assertEqual(
            [ev.get("local_load_before") for ev in submit_events],
            [_SYNTH_LOCAL_LOAD, _SYNTH_LOCAL_LOAD],
        )
        self.assertNotEqual(winner, loser)

    def test_cap_one_two_simultaneous_claims_admit_one_and_other_waits_without_fallback(self) -> None:
        self._update_config(
            "lanes.json",
            stages=[{"name": "build", "placement_constraint": "any"}],
            lanes=[_local_orca_lane("local_orca_worker", agent="codex", priority=0)],
        )
        self._update_config(
            "limits.json",
            local_workers={"value": [1, 1], "source": "fixture"},
            plane_caps={"value": {"cloud": 1, "remote": 1, "vm": 1, "local": 1}},
            **{_LANE_CAP_KEY: {"local_orca_worker": 1}, _PLACEMENT_CAP_KEY: {"local": 1}, "max_inflight_dispatches": 1},
        )
        self.intake_plan_claim(item_ref="item-wait", draft_split=self._split_two_nodes(("w-1", "w-2")))
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, "w-2"))

        for nid in ("w-1", "w-2"):
            rcode, rrows, _ = self._route_with_snapshot(nid)
            self.assertEqual((rcode, rrows[0]["decision"]["lane_id"]), (0, "local_orca_worker"), rrows)

        r1, calls1 = self.make_runner(dispatch_id="ctx_wait_1")
        r2, calls2 = self.make_runner(dispatch_id="ctx_wait_2")
        race = self._race_two_dispatches(("w-1", "w-2"), {"w-1": r1, "w-2": r2})

        admitted = [nid for nid, (code, payload) in race.items() if code == 0 and payload["dispatched"]]
        refused = [nid for nid, (code, payload) in race.items() if code == 1 and not payload["dispatched"]]
        self.assertEqual(len(admitted), 1, race)
        self.assertEqual(len(refused), 1, race)
        winner, waiter = admitted[0], refused[0]
        self.assertEqual(race[waiter][1]["reason"], "workro_inflight_cap")
        waiter_calls = calls1 if waiter == "w-1" else calls2
        self.assertEqual(waiter_calls, [])

        # Re-routing the waiter blocks (waits) because no fallback lane exists.
        rcode_wait, rrows_wait, _ = self._route_with_snapshot(waiter)
        self.assertEqual((rcode_wait, rrows_wait[0]["routed"], rrows_wait[0]["reason"]), (1, False, "no_legal_candidate"))
        self.assertTrue(
            any(item["reason"] == "lane_inflight_cap" for item in rrows_wait[0]["excluded"]),
            rrows_wait,
        )

        # Completing the winner releases the single slot so the waiter routes and dispatches.
        winner_did = "ctx_wait_1" if winner == "w-1" else "ctx_wait_2"
        self._commit_worktree_change(race[winner][1]["worktree_path"], f"src/{winner}.py", f"VALUE = {winner!r}\n")
        self.report_file.write_text(json.dumps({"dispatch_id": winner_did, "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", winner, "--file", str(self.report_file))[0], 0)

        rcode_go, rrows_go, _ = self._route_with_snapshot(waiter)
        self.assertEqual((rcode_go, rrows_go[0]["routed"], rrows_go[0]["decision"]["lane_id"]), (0, True, "local_orca_worker"))
        r_go, calls_go = self.make_runner(dispatch_id="ctx_wait_go")
        dcode_go, drows_go, _ = self.invoke("dispatch", waiter, "--spec-file", str(self.spec_file), runner=r_go)
        self.assertEqual((dcode_go, drows_go[0]["dispatched"]), (0, True), drows_go)
        self.assertEqual(
            len([c for c, _ in calls_go if c[:3] == ["orca", "orchestration", "worker-start"]]),
            1,
        )
        events = self.ledger.read_events()
        submit_events = [ev for ev in events if ev.get("type") == "submit"]
        receipt_events = [ev for ev in events if ev.get("type") == "receipt"]
        self.assertEqual(
            [ev.get("local_load_before") for ev in submit_events],
            [_SYNTH_LOCAL_LOAD, _SYNTH_LOCAL_LOAD],
        )
        self.assertEqual(
            [ev.get("local_load_delta") for ev in receipt_events],
            [{"loadavg": [0.0, 0.0, 0.0], "writer_processes": 0}],
        )

    def test_cap_one_two_simultaneous_host_reservations_under_symlink_admit_exactly_one(self) -> None:
        # Simulate macOS symlinked temp directory resolved through os.path.realpath.
        real_base = self.root / "real-res"
        real_base.mkdir()
        link_base = self.root / "link-res"
        os.symlink(str(real_base), str(link_base))
        resolved_base = Path(os.path.realpath(str(link_base)))
        cfg_dir = resolved_base / "cfg"
        state_a = resolved_base / "state-a"
        state_b = resolved_base / "state-b"
        for directory in (cfg_dir, state_a, state_b):
            directory.mkdir()

        barrier = threading.Barrier(2, timeout=10)
        outcomes = []
        out_lock = threading.Lock()

        def claim(token: str, sd: Path) -> None:
            barrier.wait()
            ok, reason = host_reservations.reserve(
                "local", "local", token, 1, sd, cap=1, config_dir=cfg_dir, now=1000.0,
            )
            with out_lock:
                outcomes.append((token, ok, reason))

        threads = [
            threading.Thread(target=claim, args=("tok-1", state_a)),
            threading.Thread(target=claim, args=("tok-2", state_b)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive())

        winners = [tok for tok, ok, reason in outcomes if ok and reason is None]
        waiters = [(tok, reason) for tok, ok, reason in outcomes if not ok]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertEqual(len(waiters), 1, outcomes)
        self.assertEqual(waiters[0][1], "pool_cap_reached")
        self.assertEqual(host_reservations.counts("local", config_dir=cfg_dir, now=1001.0), {"local": {"local": 1}})

        # Releasing the winner frees the single slot for the waiting claim.
        rel_ok, rel_err = host_reservations.release(winners[0], 1, config_dir=cfg_dir, now=1002.0)
        self.assertEqual((rel_ok, rel_err), (True, None))
        retry_ok, retry_err = host_reservations.reserve(
            "local", "local", waiters[0][0], 1, state_b, cap=1, config_dir=cfg_dir, now=1003.0,
        )
        self.assertEqual((retry_ok, retry_err), (True, None))


class HighRiskReviewIndependentSecondFamilyFixtureTests(_IsolatedM2FixtureMixin, unittest.TestCase):
    """Expectation 3: a high-risk review with no independent second family is blocked."""

    def test_high_risk_review_route_api_blocks_without_independent_second_family(self) -> None:
        writer = _verified_writer("openai")
        node = _make_node(node_id="rev-hr", task_type="review", risk="high", writer=writer)

        # Case A: only one non-writer family available (even with two distinct lanes and accounts).
        cfg_one_fam, snap_one_fam = _build_env(
            [
                _make_rating("rev-claude-1", task_type="review", agent="claude", family="anthropic", group="anthropic", model="claude-sonnet-4-6", priority=0),
                _make_rating("rev-claude-2", task_type="review", agent="claude", family="anthropic", group="anthropic", model="claude-opus-4-6", priority=1),
            ],
            [
                _make_lane("claude-local-1", agent="claude", placement="local", priority=0),
                _make_lane("claude-local-2", agent="claude", placement="local", priority=1),
            ],
            [
                _make_account("acct-b1", lane="claude", family="anthropic", group="anthropic"),
                _make_account("acct-b2", lane="claude", family="anthropic", group="anthropic"),
            ],
        )
        blocked_one = route(node, cfg_one_fam, snap_one_fam, ROUTE_NOW)
        self.assertIsNone(blocked_one["placement"])
        self.assertIsNone(blocked_one["lane_id"])
        self.assertEqual(blocked_one["reason"], "two_reviewer_families_unavailable")

        # Case B: two non-writer families sharing one account are NOT independent -> blocked.
        cfg_shared_acct, snap_shared_acct = _build_env(
            [
                _make_rating("rev-agy-gem", task_type="review", agent="agy", family="google", group="Gemini Models", model="gemini-2.5-pro", priority=0),
                _make_rating("rev-agy-cl", task_type="review", agent="claude", family="anthropic", group="Claude and GPT models", model="claude-sonnet-4-6", priority=1),
            ],
            [
                _make_lane("agy-local", agent="agy", account_lane="agy", placement="local", priority=0),
                _make_lane("agy-claude", agent="claude", account_lane="agy", placement="local", priority=1),
            ],
            [
                _make_account("acct-shared", lane="agy", family="google", group="Gemini Models", windows={"5h": 80, "7d": 80}),
                _make_account("acct-shared", lane="agy", family="anthropic", group="Claude and GPT models", windows={"5h": 80, "7d": 80}),
            ],
            groups={"Gemini Models": ["google"], "Claude and GPT models": ["anthropic"]},
            group_members={"Gemini Models": ["acct-shared"], "Claude and GPT models": ["acct-shared"]},
            readings_map={"lanes": {"agy": {"required_windows": ["5h", "7d"]}}, "providers": {}, "valid": True},
        )
        cfg_shared_acct["limits"] = _limits(extra={"agy_claude_5h_percent": {"value": 30}})
        blocked_shared = route(node, cfg_shared_acct, snap_shared_acct, ROUTE_NOW)
        self.assertIsNone(blocked_shared["placement"])
        self.assertEqual(blocked_shared["reason"], "two_reviewer_families_unavailable")

        # Case C: only the writer's own family is available -> blocked with writer_family.
        cfg_writer_only, snap_writer_only = _build_env(
            [_make_rating("rev-codex", task_type="review", agent="codex", family="openai", group="openai", model="gpt-5.4", priority=0)],
            [_make_lane("codex-local", agent="codex", placement="local", priority=0)],
            [_make_account("acct-a1", lane="codex", family="openai", group="openai")],
        )
        blocked_same = route(node, cfg_writer_only, snap_writer_only, ROUTE_NOW)
        self.assertIsNone(blocked_same["placement"])
        self.assertEqual(blocked_same["reason"], "no_legal_candidate")
        self.assertIn({"cand": "codex-local/gpt-5.4", "reason": "writer_family"}, blocked_same["excluded"])

        # Case D: second non-writer family only on a non-deliverable placement (vm_pro) -> blocked.
        cfg_nondeliv, snap_nondeliv = _build_env(
            [
                _make_rating("rev-claude", task_type="review", agent="claude", family="anthropic", group="anthropic", model="claude-sonnet-4-6", priority=0),
                _make_rating("rev-grok", task_type="review", agent="grok", family="xai", group="xai", model="grok-4", priority=1),
            ],
            [
                _make_lane("claude-local", agent="claude", placement="local", priority=0),
                _make_lane("grok-vm", agent="grok", placement="vm_pro", priority=1),
            ],
            [
                _make_account("acct-b1", lane="claude", family="anthropic", group="anthropic"),
                _make_account("acct-c1", lane="grok", family="xai", group="xai"),
            ],
        )
        blocked_nondeliv = route(node, cfg_nondeliv, snap_nondeliv, ROUTE_NOW)
        self.assertIsNone(blocked_nondeliv["placement"])
        self.assertEqual(blocked_nondeliv["reason"], "two_reviewer_families_unavailable")
        self.assertIn({"cand": "grok-vm/grok-4", "reason": "review_placement_not_deliverable"}, blocked_nondeliv["excluded"])

        # Knock-out control: adding a second independent non-writer family on a deliverable lane succeeds.
        cfg_ok, snap_ok = _build_env(
            [
                _make_rating("rev-claude", task_type="review", agent="claude", family="anthropic", group="anthropic", model="claude-sonnet-4-6", priority=0),
                _make_rating("rev-grok", task_type="review", agent="grok", family="xai", group="xai", model="grok-4", priority=1),
            ],
            [
                _make_lane("claude-local", agent="claude", placement="local", priority=0),
                _make_lane("grok-local", agent="grok", placement="local", priority=1),
            ],
            [
                _make_account("acct-b1", lane="claude", family="anthropic", group="anthropic"),
                _make_account("acct-c1", lane="grok", family="xai", group="xai"),
            ],
        )
        admitted = route(node, cfg_ok, snap_ok, ROUTE_NOW)
        self.assertEqual(admitted["placement"], "local")
        self.assertIn("second_reviewer", admitted)
        fams = {admitted["family"], admitted["second_reviewer"]["family"]}
        self.assertEqual(fams, {"anthropic", "xai"})
        self.assertNotIn("openai", fams)
        self.assertNotEqual(admitted["account"], admitted["second_reviewer"]["account"])

    def test_high_risk_review_cli_route_blocked_without_second_family_yields_zero_starts(self) -> None:
        # High-risk writer followed by a bound high-risk review node (no independent second family configured).
        writer_handover = {
            "item_ref": "impl-1",
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "risk_tier": "high",
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "owned_files": ["src/app.py"],
        }
        self.handover_file.write_text(json.dumps(writer_handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "impl-1")[0], 0)
        self.assertEqual(self.invoke("next")[0], 0)
        self.assertEqual(self._route_with_snapshot("impl-1")[0], 0)
        writer_runner, _ = self.make_runner(dispatch_id="ctx_hr_writer")
        wd_code, wd_rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=writer_runner)
        self.assertEqual(wd_code, 0, wd_rows)
        self._commit_worktree_change(wd_rows[0]["worktree_path"], "src/app.py", "def answer():\n    return 42\n")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_hr_writer", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "impl-1", "--file", str(self.report_file))[0], 0)

        # Intake and bind a high-risk review handover to impl-1; config has only anthropic (1 non-writer family).
        rev_handover_path = self.root / "rev-handover.json"
        rev_handover = {
            "item_ref": "rev-1",
            "repo": self.REPO,
            "acceptance": ["checks pass"],
            "data_level": "normal",
            "risk_tier": "high",
            "handed_at": "2026-12-09T10:05:00Z",
            "kind": "review",
            "base_sha": self.base_sha,
            "stages": [{"name": "review"}],
            "writer_node": {
                "id": "impl-1",
                "type": "implement",
                "risk": "high",
                "actual_family": "openai",
                "mainline": "impl-1",
            },
        }
        rev_handover_path.write_text(json.dumps(rev_handover), encoding="utf-8")
        icode, irows, ierr = self.invoke("intake-handover", str(rev_handover_path))
        self.assertEqual(icode, 0, (irows, ierr))
        pcode, prows, perr = self.invoke("plan", "rev-1")
        self.assertEqual(pcode, 0, (prows, perr))
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, "rev-1"))

        rcode, rrows, _ = self._route_with_snapshot("rev-1")
        self.assertEqual((rcode, rrows[0]["routed"], rrows[0]["reason"]), (1, False, "two_reviewer_families_unavailable"))
        self.assertFalse(
            any(ev.get("type") == "route" and ev.get("node") == "rev-1" for ev in self.ledger.read_events())
        )
        rev_runner, rev_calls = self.make_runner(dispatch_id="ctx_hr_rev")
        dcode, drows, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file), runner=rev_runner)
        self.assertEqual((dcode, drows[0]["dispatched"], drows[0]["reason"]), (1, False, "missing_route"))
        self.assertEqual(rev_calls, [])

        # Knock-out control: adding an independent xai reviewer family unblocks routing.
        routing_doc = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing_doc["ratings"].append({
            "id": "rev-grok", "source": "owner line", "task_type": "review",
            "agent": "grok", "family": "xai", "group": "xai",
            "model": "grok-4", "effort": "high", "priority": 1,
        })
        routing_doc["groups"]["xai"] = ["xai"]
        routing_doc["group_members"]["xai"] = ["acct-x1"]
        routing_doc["model_tiers"]["grok-4"] = "L"
        (self.config_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")

        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        lanes_doc["lanes"].append(_local_orca_lane("grok-local", agent="grok", priority=1))
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")

        snap_two = self.fresh_snapshot()
        snap_two["accounts"].append(
            _make_account("acct-x1", lane="grok", family="xai", group="xai", windows={"5h": 85, "7d": 85})
        )
        rcode_ok, rrows_ok, _ = self._route_with_snapshot("rev-1", snapshot=snap_two)
        self.assertEqual((rcode_ok, rrows_ok[0]["routed"]), (0, True), rrows_ok)
        decision = rrows_ok[0]["decision"]
        self.assertEqual({decision["family"], decision["second_reviewer"]["family"]}, {"anthropic", "xai"})
        self.assertNotEqual(decision["account"], decision["second_reviewer"]["account"])


class UncertainVMResultKeepsSlotFixtureTests(_IsolatedM2FixtureMixin, unittest.TestCase):
    """Expectation 4: an uncertain VM result keeps its slot."""

    def _setup_vm_cap_one_env(self, responses, *, name: str) -> Path:
        entry, calls_log = _write_vm_stub_script(self.root, responses, name=name)
        self._update_config("config.json", vm_lease_entry=str(entry))
        self._update_config(
            "lanes.json",
            stages=[{"name": "build", "placement_constraint": "any"}],
            lanes=[_vm_accept_lane("instabox-vm")],
        )
        self._update_config(
            "limits.json",
            local_workers={"value": [2, 3], "source": "fixture"},
            plane_caps={"value": {"cloud": 2, "remote": 2, "vm": 1, "local": 3}},
            **{_LANE_CAP_KEY: {"instabox-vm": 1}, _PLACEMENT_CAP_KEY: {"vm_pro": 1}, "max_inflight_dispatches": 4},
        )
        self._write_egress_policy({self.REPO: {"local_only": False, "repo_class": "normal"}})
        return calls_log

    def _intake_and_claim_vm_node(self, item_ref: str) -> tuple[Path, dict]:
        handover_path = self.root / f"{item_ref}-handover.json"
        handover = {
            "item_ref": item_ref,
            "repo": self.REPO,
            "kind": "vm_accept",
            "base_sha": _SYNTH_SHA,
            "acceptance": ["true"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
        }
        handover_path.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(handover_path))[0], 0)
        self.assertEqual(self.invoke("plan", item_ref)[0], 0)
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["node"]), (0, item_ref))
        return handover_path, nrows[0]

    def _assert_vm_slot_held(self, first_node: str, second_node: str, second_handover: Path, calls_log: Path, expected_calls: int) -> None:
        events = self.ledger.read_events()
        self.assertTrue(
            any(ev.get("type") == "unknown_submitted" and ev.get("node") == first_node and ev.get("placement") == "vm_pro"
                for ev in events),
            events,
        )
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events, placement="vm_pro"), 1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events), {"instabox-vm": 1})
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_plane(events), {"vm": 1})
        self.assertEqual(plane_status.plane_counts(events)["vm"], 1)

        # Pure routing API sees the held slot and blocks a second VM claim.
        vm_cfg = {
            "lanes": {
                "stages": [{"name": "build", "placement_constraint": "any"}],
                "lanes": [_vm_accept_lane("instabox-vm")],
            },
            "repo_policy": _repo_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}),
            "limits": _limits(
                local_workers=[2, 3],
                plane_caps={"cloud": 2, "remote": 2, "vm": 1, "local": 3},
                extra={_LANE_CAP_KEY: {"instabox-vm": 1}},
            ),
        }
        routed2 = workro_dispatch.route_after_dispatch_failures(
            route,
            _make_node(node_id=second_node, task_type="vm_accept", repo=self.REPO, stage="build"),
            vm_cfg,
            {},
            ROUTE_NOW,
            events=events,
            fence=1,
            attempt=1,
            placement_constraint="vm_pro",
        )
        self.assertIsNone(routed2["placement"])
        self.assertEqual(routed2["reason"], "no_legal_candidate")
        self.assertTrue(
            any(item["reason"] in ("lane_inflight_cap", "plane_inflight_cap") for item in routed2["excluded"]),
            routed2,
        )

        # CLI route also blocks the second VM claim.
        rcode2, rrows2, _ = self.invoke("route", second_node, "--placement", "vm_pro")
        self.assertEqual((rcode2, rrows2[0]["routed"]), (1, False), rrows2)

        # Even if the second claim already had a route event, dispatch refuses with zero new VM calls.
        second_claim = next(
            ev for ev in reversed(events)
            if ev.get("type") == "claim" and ev.get("node") == second_node and ev.get("status") != "write_ahead"
        )
        self.ledger.append({
            "type": "route",
            "node": second_node,
            "attempt": second_claim["attempt"],
            "fence": second_claim["fence"],
            "lane": "instabox-vm",
            "placement": "vm_pro",
            "agent": "vm",
            "reason": "routed",
        })
        dcode2, drows2, _ = self.invoke("dispatch", second_node, "--spec-file", str(second_handover))
        self.assertEqual((dcode2, drows2[0]["dispatched"]), (1, False), drows2)
        self.assertIn(drows2[0]["reason"], ("workro_inflight_cap", "lane_cooldown"))
        self.assertEqual(len(_read_call_lines(calls_log)), expected_calls)

        # Host reservations also refuse a new VM slot while the ledger holds the uncertain VM attempt.
        res_ok, res_reason = host_reservations.reserve(
            "vm_pro", "vm", "tok-vm-next", 1, self.state, cap=1, config_dir=self.config_dir, now=1000.0,
        )
        self.assertEqual((res_ok, res_reason), (False, "pool_cap_reached"))

        # Normal CLI release cannot clear an unknown_submitted VM slot.
        rel_code, rel_rows, _ = self.invoke("release", first_node, "--reason", "attempt clear uncertain")
        self.assertEqual((rel_code, rel_rows[0]["released"], rel_rows[0]["reason"]), (1, False, "unknown_submitted"))

    def test_uncertain_vm_acquire_keeps_slot_and_blocks_second_vm_claim(self) -> None:
        calls_log = self._setup_vm_cap_one_env(
            [(5, {"status": "unknown", "reason": "sent_unknown"})],
            name="vm-uncertain-acquire",
        )
        h1, _ = self._intake_and_claim_vm_node("verify-1")
        h2, _ = self._intake_and_claim_vm_node("verify-2")

        rcode1, rrows1, _ = self.invoke("route", "verify-1", "--placement", "vm_pro")
        self.assertEqual((rcode1, rrows1[0]["routed"], rrows1[0]["decision"]["lane_id"]), (0, True, "instabox-vm"))

        dcode1, drows1, _ = self.invoke("dispatch", "verify-1", "--spec-file", str(h1))
        self.assertEqual(
            (dcode1, drows1[0]["dispatched"], drows1[0]["status"], drows1[0]["reason"]),
            (1, False, "unknown_submitted", "vm_acquire_unconfirmed"),
            drows1,
        )
        self.assertEqual(len(_read_call_lines(calls_log)), 1)
        self._assert_vm_slot_held("verify-1", "verify-2", h2, calls_log, expected_calls=1)

    def test_uncertain_vm_release_keeps_slot_and_blocks_second_vm_claim(self) -> None:
        ok_stdout = json.dumps({
            "sha": _SYNTH_SHA,
            "results": [{"exit_code": 0, "duration_ms": 11, "output_tail": "ok"}],
        })
        calls_log = self._setup_vm_cap_one_env(
            [
                (0, {"status": "leased", "handle": "lease-u1"}),
                (0, {"status": "exited", "exit_code": 0, "stdout": ok_stdout}),
                (5, {"ambiguous": True, "reason": "delete_unconfirmed"}),
            ],
            name="vm-uncertain-release",
        )
        h1, _ = self._intake_and_claim_vm_node("verify-rel-1")
        h2, _ = self._intake_and_claim_vm_node("verify-rel-2")

        self.assertEqual(self.invoke("route", "verify-rel-1", "--placement", "vm_pro")[0], 0)
        dcode1, drows1, _ = self.invoke("dispatch", "verify-rel-1", "--spec-file", str(h1))
        self.assertEqual(
            (dcode1, drows1[0]["dispatched"], drows1[0]["status"], drows1[0]["reason"]),
            (1, False, "unknown_submitted", "vm_release_unconfirmed"),
            drows1,
        )
        self.assertEqual(len(_read_call_lines(calls_log)), 3)
        self._assert_vm_slot_held("verify-rel-1", "verify-rel-2", h2, calls_log, expected_calls=3)

    def test_confirmed_vm_release_frees_slot_for_next_vm_claim(self) -> None:
        # Knock-out control: when VM release IS confirmed, the slot is freed and the next VM claim succeeds.
        ok_stdout = json.dumps({
            "sha": _SYNTH_SHA,
            "results": [{"exit_code": 0, "duration_ms": 7, "output_tail": "ok"}],
        })
        calls_log = self._setup_vm_cap_one_env(
            [
                (0, {"status": "leased", "handle": "lease-ok-1"}),
                (0, {"status": "exited", "exit_code": 0, "stdout": ok_stdout}),
                (0, {"status": "released"}),
                (0, {"status": "leased", "handle": "lease-ok-2"}),
                (0, {"status": "exited", "exit_code": 0, "stdout": ok_stdout}),
                (0, {"status": "released"}),
            ],
            name="vm-confirmed-release",
        )
        h1, _ = self._intake_and_claim_vm_node("verify-ok-1")
        h2, _ = self._intake_and_claim_vm_node("verify-ok-2")

        self.assertEqual(self.invoke("route", "verify-ok-1", "--placement", "vm_pro")[0], 0)
        d1, rows1, _ = self.invoke("dispatch", "verify-ok-1", "--spec-file", str(h1))
        self.assertEqual((d1, rows1[0]["dispatched"], rows1[0]["status"]), (0, True, "completed"), rows1)
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_plane(self.ledger.read_events()), {})
        self.assertEqual(plane_status.plane_counts(self.ledger.read_events())["vm"], 0)

        r2, rrows2, _ = self.invoke("route", "verify-ok-2", "--placement", "vm_pro")
        self.assertEqual((r2, rrows2[0]["routed"], rrows2[0]["decision"]["lane_id"]), (0, True, "instabox-vm"))
        d2, rows2, _ = self.invoke("dispatch", "verify-ok-2", "--spec-file", str(h2))
        self.assertEqual((d2, rows2[0]["dispatched"], rows2[0]["status"]), (0, True, "completed"), rows2)
        self.assertEqual(len(_read_call_lines(calls_log)), 6)

    def test_vm_lease_adapter_uncertain_results_keep_slot_without_duplicate_release(self) -> None:
        # Exercise VMLeaseAdapter directly through a symlinked temp root resolved via os.path.realpath.
        real_dir = self.root / "real-adapter"
        real_dir.mkdir()
        link_dir = self.root / "link-adapter"
        os.symlink(str(real_dir), str(link_dir))
        resolved_dir = Path(os.path.realpath(str(link_dir)))

        entry_unk, calls_unk = _write_vm_stub_script(
            resolved_dir,
            [(5, {"status": "unknown", "ambiguous": True, "reason": "create_ambiguous"})],
            name="adapter-unk-acq",
        )
        cfg_unk = resolved_dir / "cfg-unk"
        cfg_unk.mkdir()
        (cfg_unk / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry_unk)}), encoding="utf-8")
        adapter_unk = VMLeaseAdapter(config_dir=cfg_unk)
        acq = adapter_unk.acquire()
        self.assertEqual(acq.status, "unknown")
        self.assertNotIn(acq.status, ("denied", "cooling_down", "leased"))
        # Refusing release on an uncertain acquire leaves slot retention intact with zero extra entry calls.
        rel = adapter_unk.release(acq)
        self.assertEqual(rel, LeaseResult("unknown", handle=None, reason="not_definitively_leased"))
        self.assertEqual(_read_call_lines(calls_unk), ["[acquire]"])

        entry_rel, calls_rel = _write_vm_stub_script(
            resolved_dir,
            [
                (0, {"status": "leased", "handle": "lease-hold-1"}),
                (5, {"ambiguous": True, "reason": "delete_ambiguous"}),
            ],
            name="adapter-unk-rel",
        )
        cfg_rel = resolved_dir / "cfg-rel"
        cfg_rel.mkdir()
        (cfg_rel / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry_rel)}), encoding="utf-8")
        adapter_rel = VMLeaseAdapter(config_dir=cfg_rel)
        leased = adapter_rel.acquire()
        self.assertEqual(leased.status, "leased")
        first_rel = adapter_rel.release(leased)
        self.assertEqual(first_rel.status, "unknown")
        second_rel = adapter_rel.release(leased)
        self.assertEqual(second_rel, LeaseResult("unknown", handle="lease-hold-1", reason="lease_already_consumed"))
        self.assertEqual(_read_call_lines(calls_rel), ["[acquire]", "[release][lease-hold-1]"])


if __name__ == "__main__":
    unittest.main()
