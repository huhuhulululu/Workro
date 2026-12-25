"""Tests for per-lane in-flight cap enforcement in dispatch_node (including under-lock recheck)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_route import ROUTE_NOW, build_env, make_account, make_lane, make_node, make_rating
from tests.cli_harness import CliFlowMixin
from workro import dispatch as workro_dispatch, exec_local, rework_writer
from workro.ledger import Ledger
from workro.policy import policy_digest
from workro.route import route

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FAKE_REMOTE_SCRIPT = os.path.join(_REPO_ROOT, "tests", "fixtures", "remote_dispatch", "fake_agy_dispatch.sh")


class DispatchLaneCapUnderLockTests(CliFlowMixin, unittest.TestCase):
    def _commit_worktree_change(self, worktree_path: str, rel_path: str = "src/app.py", content: str = "def answer():\n    return 42\n") -> str:
        wt = os.path.realpath(str(worktree_path))
        target = os.path.join(wt, rel_path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(content)
        self.git(wt, "add", rel_path)
        self.git(wt, "commit", "--no-gpg-sign", "-m", f"synthetic change for {rel_path}")
        return self.git(wt, "rev-parse", "HEAD")

    def test_failed_lanes_survive_empty_attempt_and_pre_submit_refusal(self):
        from workro.dispatch import failed_lanes
        binding = {"node": "writer", "attempt": 1, "fence": 1, "sample_ref": "ctx_first"}
        events = [dict(binding, type="route", lane="lane-a"), dict(binding, type="submit", status="submitted"),
                  dict(binding, type="receipt", status="failed", exit_code=1),
                  {"type": "route", "node": "writer", "attempt": 2, "lane": "lane-unused"}]
        self.assertEqual(failed_lanes(events, "writer", 3), {"lane-a"})
        events.extend([{"type": "route", "node": "writer", "attempt": 3, "lane": "lane-b"},
                       {"type": "receipt", "node": "writer", "attempt": 3, "state": "before_submit_point"}])
        self.assertEqual(failed_lanes(events, "writer", 3), {"lane-a", "lane-b"})
        self.assertEqual(failed_lanes(events, "writer", 4), {"lane-a", "lane-b"})

        events.extend([
            dict(binding, type="dispatch_failed", status="pre_submit_failure", lane="lane-c"),
            dict(binding, type="dispatch_failed", status="pre_submit_failure", lane="lane-d", attempt=4, fence=4),
        ])
        router = unittest.mock.Mock(return_value={"placement": "local"})
        workro_dispatch.route_after_dispatch_failures(
            router, {"id": "writer"}, {}, {}, "now", events=events, fence=4, attempt=4,
            review_excluded_families={"openai", "anthropic"},
        )
        self.assertEqual(router.call_args.kwargs["excluded_lanes"], {"lane-a", "lane-b", "lane-c", "lane-d"})
        self.assertEqual(router.call_args.kwargs["review_excluded_families"], {"openai", "anthropic"})

    """Verify dispatch_node enforces max_inflight_dispatches_by_lane on pre-check and under-lock recheck."""

    def setUp(self) -> None:
        super().setUp()
        self.spec_file.write_text("# Task\nSynthetic per-lane cap task.\n", encoding="utf-8")
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["group_members"]["openai"] = ["acct-a1", "acct-a2", "acct-a3"]
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        lanes = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        base_lane = dict(lanes["lanes"][0])
        lanes["lanes"] = [
            dict(base_lane, id="lane-a", priority=0),
            dict(base_lane, id="lane-b", priority=1),
        ]
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes), encoding="utf-8")
        local_exec = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        local_exec["remote_dispatch"] = {
            "script": _FAKE_REMOTE_SCRIPT,
            "host": "synth-remote-host",
            "worktree": f"id:wt-1::{self.repo_dir}",
            "where": "cloud",
            "wait_timeout_s": 5400,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits["local_workers"] = {"value": [6, 8], "source": "default-unsourced"}
        limits["plane_caps"]["value"]["local"] = 8
        limits["max_inflight_dispatches"] = 6
        limits[workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY] = {"local": 4, "agy_cloud": 4}
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _set_lane_caps(self, by_lane) -> None:
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        if by_lane is None:
            limits.pop(workro_dispatch.LANE_INFLIGHT_CAP_KEY, None)
        else:
            limits[workro_dispatch.LANE_INFLIGHT_CAP_KEY] = by_lane
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

    def _make_split(self, node_ids) -> list:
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
            for nid in node_ids
        ]

    def _claim_and_route(self, node_id: str, *, placement: str, lane: str, account: str = "acct-a1") -> None:
        ledger = Ledger(self.state)
        evs = ledger.read_events()
        claim = next(
            (
                e
                for e in reversed(evs)
                if e.get("type") == "claim"
                and e.get("node") == node_id
                and e.get("status") not in ("heartbeat", "write_ahead")
            ),
            None,
        )
        if claim is None:
            code, rows, _ = self.invoke("next")
            self.assertEqual((code, rows[0]["node"]), (0, node_id))
            fence, attempt = rows[0]["fence"], rows[0]["attempt"]
        else:
            fence, attempt = claim["fence"], claim["attempt"]
        ledger.append(
            {
                "type": "route",
                "node": node_id,
                "attempt": attempt,
                "fence": fence,
                "lane": lane,
                "placement": placement,
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": account,
                "family": "openai",
                "single_legal_candidate": True,
                "reason": "routed",
            }
        )

    def _make_dual_runner(
        self,
        *,
        dispatch_id: str = "ctx_lane_0001",
        remote_term: str = "term_lane_0001",
        remote_branch: str = "workro/remote-1",
    ):
        base_runner, calls = self.make_runner(dispatch_id=dispatch_id)

        def dual(cmd, **kwargs):
            if cmd and cmd[0] == "ssh":
                p = subprocess.run(["/bin/sh", "-c", cmd[-1]], capture_output=True, text=True, check=False)
                return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)
            if cmd and cmd[0] == _FAKE_REMOTE_SCRIPT:
                calls.append(list(cmd))
                out = json.dumps(
                    {
                        "state": "submitted",
                        "term_id": remote_term,
                        "branch": remote_branch,
                        "where": "cloud",
                        "reason": "submitted",
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
            return base_runner(cmd, **kwargs)

        return dual, calls

    def test_under_lock_recheck_enforces_per_lane_cap_on_concurrent_submit(self) -> None:
        real_read = workro_dispatch.read_regular_text
        for mode, placement, lane in (
            ("local_lane_race", "local", "lane-a"),
            ("remote_lane_race", "agy_cloud", "agy-lane-1"),
        ):
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                self._set_lane_caps({"value": {lane: 1}, "source": "ops"})
                self.intake_plan_claim(item_ref="item-lane-race", draft_split=self._make_split(["n-1", "n-2"]))
                self._claim_and_route("n-1", placement=placement, lane=lane, account="acct-a1")
                self._claim_and_route("n-2", placement=placement, lane=lane, account="acct-a2")
                ledger = Ledger(self.state)
                post_hook_bytes = []

                def hooked_read(path: str) -> str:
                    text = real_read(path)
                    # Concurrent submit on the same lane between initial read and under-lock recheck.
                    ev = {
                        "type": "submit",
                        "node": "n-2",
                        "attempt": 1,
                        "fence": 2,
                        "state": "submitted",
                        "status": "submitted",
                        "sample_ref": "ctx_lane_race_other",
                        "placement": lane if placement == "local" else placement,
                    }
                    if placement != "local":
                        ev["lane"] = lane
                    ledger.append(ev)
                    post_hook_bytes.append(self.ledger_bytes())
                    return text

                runner, calls = self._make_dual_runner(
                    dispatch_id="ctx_lane_race_1",
                    remote_term="term_lane_race_1",
                    remote_branch="workro/n-1",
                )
                with patch("workro.dispatch.read_regular_text", side_effect=hooked_read):
                    code, rows, _ = self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner)

                self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "workro_inflight_cap"))
                self.assertEqual(len(post_hook_bytes), 1)
                self.assertEqual(self.ledger_bytes(), post_hook_bytes[0])
                self.assertEqual(calls, [])

    def test_concurrent_submit_on_other_lane_does_not_block_and_zero_cap_refuses(self) -> None:
        real_read = workro_dispatch.read_regular_text
        self._set_lane_caps({"lane-a": 1, "lane-b": 1})
        self.intake_plan_claim(item_ref="item-lane-other", draft_split=self._make_split(["n-1", "n-2"]))
        self._claim_and_route("n-1", placement="local", lane="lane-a", account="acct-a1")
        self._claim_and_route("n-2", placement="local", lane="lane-b", account="acct-a2")
        ledger = Ledger(self.state)

        def hooked_read(path: str) -> str:
            text = real_read(path)
            # Concurrent submit fills lane-b, leaving lane-a at 0/1.
            ledger.append(
                {
                    "type": "submit",
                    "node": "n-2",
                    "attempt": 1,
                    "fence": 2,
                    "state": "submitted",
                    "status": "submitted",
                    "sample_ref": "ctx_other_lane",
                    "placement": "lane-b",
                }
            )
            return text

        runner, _ = self._make_dual_runner(dispatch_id="ctx_lane_a_ok")
        with patch("workro.dispatch.read_regular_text", side_effect=hooked_read):
            code, rows, _ = self.invoke("dispatch", "n-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"]), (0, True), rows)

        # A zero per-lane cap refuses immediately with zero writes.
        self.tearDown()
        self.setUp()
        self._set_lane_caps({"lane-a": 0})
        self.intake_plan_claim(item_ref="item-lane-zero", draft_split=self._make_split(["n-z"]))
        self._claim_and_route("n-z", placement="local", lane="lane-a", account="acct-a1")
        before = self.ledger_bytes()
        runner_z, calls_z = self._make_dual_runner(dispatch_id="ctx_lane_zero")
        code_z, rows_z, _ = self.invoke("dispatch", "n-z", "--spec-file", str(self.spec_file), runner=runner_z)
        self.assertEqual((code_z, rows_z[0]["dispatched"], rows_z[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_z, [])

    def test_cursor_cloud_review_not_reachable_from_dispatch_route(self) -> None:
        split = [
            {
                "id": "impl-1",
                "type": "implement",
                "risk": "small",
                "hard_deps": [],
                "owned_files": ["src/app.py"],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
            {
                "id": "rev-1",
                "type": "review",
                "risk": "small",
                "hard_deps": ["impl-1"],
                "review_of": "impl-1",
                "owned_files": [],
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "data": {},
            },
        ]
        self.intake_plan_claim(item_ref="item-rev-block", draft_split=split)
        ledger = Ledger(self.state)
        ledger.append_many(
            [
                {
                    "type": "submit",
                    "node": "impl-1",
                    "graph": "item-rev-block",
                    "attempt": 1,
                    "fence": 1,
                    "status": "submitted",
                    "state": "submitted",
                    "family": "openai",
                    "placement": "local",
                    "sample_ref": "ctx_impl1",
                },
                {
                    "type": "receipt",
                    "node": "impl-1",
                    "graph": "item-rev-block",
                    "attempt": 1,
                    "fence": 1,
                    "status": "completed",
                    "state": "completed",
                    "exit_code": 0,
                    "commit": "a" * 40,
                    "sample_ref": "ctx_impl1",
                },
            ]
        )
        code_n, rows_n, _ = self.invoke("next")
        self.assertEqual((code_n, rows_n[0]["node"]), (0, "rev-1"))
        rev_fence, rev_attempt = rows_n[0]["fence"], rows_n[0]["attempt"]
        ledger.append(
            {
                "type": "route",
                "node": "rev-1",
                "attempt": rev_attempt,
                "fence": rev_fence,
                "lane": "cursor-cloud",
                "placement": "cursor_cloud",
                "agent": "cursor",
                "model": "composer-2.5",
                "effort": "high",
                "account": "acct-c1",
                "family": "cursor",
            }
        )
        routing = json.loads((self.config_dir / "routing.json").read_text(encoding="utf-8"))
        routing["ratings"].append(
            {
                "id": "rev-cursor",
                "source": "owner line",
                "task_type": "review",
                "agent": "cursor",
                "family": "cursor",
                "group": "cursor",
                "model": "composer-2.5",
                "effort": "high",
                "priority": 0,
            }
        )
        (self.config_dir / "routing.json").write_text(json.dumps(routing), encoding="utf-8")
        before = self.ledger_bytes()
        runner, calls = self._make_dual_runner(dispatch_id="ctx_never")
        code, rows, _ = self.invoke("dispatch", "rev-1", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "cloud_review_not_routed"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls, [])

    def test_plane_caps_enforced_per_plane_at_dispatch_time(self) -> None:
        # Configure ONLY plane_caps (no max_inflight_dispatches or max_inflight_dispatches_by_placement).
        limits = json.loads((self.config_dir / "limits.json").read_text(encoding="utf-8"))
        limits.pop("max_inflight_dispatches", None)
        limits.pop(workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY, None)
        limits["local_workers"] = {"value": [1, 1]}
        limits["plane_caps"] = {"value": {"local": 1, "remote": 2, "cloud": 1, "vm": 1}, "source": "ops"}
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")

        self.intake_plan_claim(
            item_ref="item-plane-caps",
            draft_split=self._make_split(["loc-1", "loc-2", "cld-1", "vm-1", "cld-2"]),
        )
        self._claim_and_route("loc-1", placement="local", lane="lane-a", account="acct-a1")
        self._claim_and_route("loc-2", placement="local", lane="lane-b", account="acct-a2")
        self._claim_and_route("cld-1", placement="agy_cloud", lane="agy-lane-1", account="acct-a3")
        self._claim_and_route("vm-1", placement="vm_pro", lane="codex-vm", account="acct-a1")
        self._claim_and_route("cld-2", placement="agy_cloud", lane="agy-lane-1", account="acct-a2")

        def make_runner(dispatch_id: str = "ctx_p_1", term: str = "term_p_1"):
            base_runner, calls = self.make_runner(dispatch_id=dispatch_id)

            def runner(cmd, **kwargs):
                if cmd and cmd[0] == "ssh":
                    p = subprocess.run(["/bin/sh", "-c", cmd[-1]], capture_output=True, text=True, check=False)
                    return exec_local.CommandResult(p.returncode, p.stdout, p.stderr)
                if cmd and cmd[0] == _FAKE_REMOTE_SCRIPT:
                    calls.append(list(cmd))
                    task = cmd[cmd.index("--task") + 1]
                    return exec_local.CommandResult(0, f"terminal={term} branch=workro/{task}\n", "")
                return base_runner(cmd, **kwargs)

            return runner, calls

        # 1. Local 1/1 succeeds (total=1/5).
        r_l1, _ = make_runner(dispatch_id="ctx_pl_l1")
        code, rows, _ = self.invoke("dispatch", "loc-1", "--spec-file", str(self.spec_file), runner=r_l1)
        self.assertEqual(code, 0, rows)
        loc1_wt = rows[0]["worktree_path"]

        # 2. Second local dispatch is refused below the total cap.
        before = self.ledger_bytes()
        r_l2, calls_l2 = make_runner(dispatch_id="ctx_pl_l2")
        code2, rows2, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code2, rows2[0]["dispatched"], rows2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_l2, [])

        # 3. Remote 1/2 (agy_cloud) and 2/2 (vm_pro) both succeed (total=3/5).
        r_c1, _ = make_runner(term="term_pl_c1")
        self.assertEqual(self.invoke("dispatch", "cld-1", "--spec-file", str(self.spec_file), runner=r_c1)[0], 0)
        Ledger(self.state).append(dict(type="submit", node="vm-1", attempt=1, fence=1, placement="vm_pro",
                                       lane="codex-vm", status="submitted", state="submitted", sample_ref="term_pl_v1"))

        # 4. Complete loc-1 -> frees local slot (total=2/5, local=0/1, remote=2/2).
        self._commit_worktree_change(loc1_wt, "src/loc-1.py", "VALUE = 'loc-1'\n")
        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_pl_l1", "exit_code": 0}), encoding="utf-8")
        self.assertEqual(self.invoke("report", "loc-1", "--file", str(self.report_file))[0], 0)

        # 5. Third remote dispatch is refused below the total cap.
        before = self.ledger_bytes()
        r_c2, calls_c2 = make_runner(term="term_pl_c2")
        code_c2, rows_c2, _ = self.invoke("dispatch", "cld-2", "--spec-file", str(self.spec_file), runner=r_c2)
        self.assertEqual((code_c2, rows_c2[0]["dispatched"], rows_c2[0]["reason"]), (1, False, "workro_inflight_cap"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(calls_c2, [])

        # 6. Meanwhile loc-2 now succeeds (local=0/1, total=2/5).
        with patch.object(exec_local, "_count_ledger_submitted_unsettled", return_value=0):
            code_ok, rows_ok, _ = self.invoke("dispatch", "loc-2", "--spec-file", str(self.spec_file), runner=r_l2)
        self.assertEqual((code_ok, rows_ok[0]["dispatched"]), (0, True), rows_ok)


class VMAcceptFixtureMixin(CliFlowMixin):
    """Synthetic VM lease entry, vm_pro lane, and vm_accept claim helpers (no tests here)."""

    def setUp(self):
        super().setUp()
        self.entry = self.root / "fake-entry"
        self.calls = self.root / "calls"
        self.entry.write_text(r'''#!/usr/bin/env python3
import json, os, pathlib, sys, tarfile
root = pathlib.Path(__file__).parent
command = sys.argv[1]
with (root / 'calls').open('a') as log:
    print(command, file=log)
assert os.environ['PROVIDER_REPO'] == str(root / 'repo')
if command == 'acquire':
    assert sys.argv[sys.argv.index('--provider') + 1] == 'instabox'
    assert '--max-turns' not in sys.argv
    (root / 'acquire-args').write_text(json.dumps(sys.argv[2:]))
    if '--image' in sys.argv and sys.argv[sys.argv.index('--image') + 1] == 'unsupported_snapshot':
        print(json.dumps(dict(status='denied', reason='create_denied')))
        sys.exit(2)
    print(json.dumps(dict(status='leased', handle='synthetic_lease')))
elif command == 'run':
    assert '--vm-accept' in sys.argv and '--suite-cmd' not in sys.argv
    tarball = sys.argv[sys.argv.index('--tarball') + 1]
    if os.path.realpath(tarball) != tarball:
        print(json.dumps(dict(status='error', error='invalid_tarball')))
        sys.exit(2)
    if (root / 'run-error').exists():
        print(json.dumps(dict(status='error', error='suite crashed token=sk-' + 'placeholder1234567890 ' + 'x' * 600)))
        sys.exit(2)
    with tarfile.open(sys.argv[sys.argv.index('--tarball') + 1]) as archive:
        assert set(archive.getnames()) == {'task.json'}
        task = json.load(archive.extractfile('task.json'))
    assert task['url'] == 'https://github.com/example/synth-repo.git'
    assert task['sha'] == 'a' * 40 and task['commands'] == ['echo ok', 'true']
    if (root / 'timeout').exists():
        print(json.dumps(dict(status='timeout', timed_out=True)))
    else:
        diagnostic = 'retained output\n' + 'sk' + '-placeholder1234567890'
        failed = (root / 'run-failure').exists()
        results = [dict(exit_code=0, duration_ms=14, output_tail=diagnostic),
                   dict(exit_code=7 if failed else 0, duration_ms=9, output_tail='')]
        sha = 'b' * 40 if (root / 'wrong-sha').exists() else task['sha']
        print(json.dumps(dict(status='exited', exit_code=0, stdout=json.dumps(dict(sha=sha, results=results)))))
elif command == 'release':
    if (root / 'release-failure').exists():
        print(json.dumps(dict(status='denied', reason='synthetic_release_failure')))
        sys.exit(2)
    print(json.dumps(dict(status='released')))
''', encoding="utf-8")
        self.entry.chmod(0o700)
        self._update("config.json", vm_lease_entry=os.path.realpath(self.entry))
        self.vm_lanes = [dict(id="instabox-vm", agent="vm", placement="vm_pro", status="live", key="none",
                              account_lane="instabox", entry="fake-entry", submit_point="lease acquired",
                              reject_codes=[2], probe="fixture probe")]
        self._update("lanes.json", lanes=self.vm_lanes, stages=[dict(name="build", placement_constraint="any")])
        self._update("legacy-policy.json", repos={self.REPO: {"repo_class": "normal", "local_only": False}})
        self._set_egress(local_only=False)
        self.ledger = Ledger(self.state)

    def _set_egress(self, *, local_only):
        repos = {self.REPO: {"repo_class": "normal", "local_only": local_only}}
        policy = {"version": 1, "repos": repos, "legacy_policy_path": "legacy-policy.json"}
        self._update("repo-policy.json", **policy, sha256=policy_digest(policy))

    def _update(self, filename, **fields):
        path = self.config_dir / filename
        doc = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps(dict(doc, **fields)))

    def _claim_accept(self, *, placement="vm_pro", data_level="normal", sha="a" * 40):
        self.handover_file.write_text(json.dumps(dict(item_ref="verify-1", repo=self.REPO, kind="vm_accept",
            base_sha=sha, acceptance=["echo ok", "true"], data_level=data_level, risk_tier="small",
            handed_at="2026-01-01T00:00:00Z")))
        for args in (("intake-handover", str(self.handover_file)), ("plan", "verify-1")):
            code, rows, err = self.invoke(*args)
            self.assertEqual(code, 0, (rows, err))
        code, rows, err = self.invoke("next")
        self.assertEqual(code, 0, (rows, err))
        claim = rows[0]
        self.ledger.append(dict(type="route", node="verify-1", attempt=claim["attempt"], fence=claim["fence"],
                                lane="instabox-vm", placement=placement, agent="vm"))
        return claim

    def _dispatch_accept(self, *args):
        with patch.object(workro_dispatch, "_load_allowed_models_by_agent", side_effect=AssertionError("model lookup")), \
                patch.object(workro_dispatch.vm_adapter.VMWriterAdapter, "execute", side_effect=AssertionError("writer")):
            code, rows, err = self.invoke("dispatch", "verify-1", "--spec-file", str(self.handover_file), *args)
        self.assertTrue(rows, err)
        return code, rows[0]


class VMDispatchTests(VMAcceptFixtureMixin, unittest.TestCase):
    def _route(self, lane="grok-vm", agent="grok"):
        claim = self.intake_plan_claim()
        self.ledger.append(dict(type="route", node="impl-1", attempt=claim["attempt"], fence=claim["fence"],
            lane=lane, placement="vm_pro", agent=agent, account="acct-a1", family="xai", model="grok-4.7", effort="high"))

    def _dispatch(self):
        with patch("workro.dispatch.remote_dispatch.execute_remote", side_effect=AssertionError("remote fallback")):
            code, rows, errors = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertTrue(rows, errors)
        return code, rows[0]

    def test_vm_dispatch_refuses_existing_implement_route_without_state_changes(self):
        self._route("instabox-vm", "vm")
        before = self.ledger.read_events()
        with patch.object(workro_dispatch.exec_local, "prepare_local_base", side_effect=AssertionError("prepared base")):
            code, row = self._dispatch()
        self.assertEqual((code, row["dispatched"], row["reason"]), (1, False, "vm_implement_not_supported"))
        self.assertEqual(self.ledger.read_events(), before)
        self.assertFalse(self.calls.exists())

    def test_vm_review_refused_before_lease(self):
        from workro import cli
        self._route()
        original = cli._find_node_context
        def context(*args):
            handover, node, scheduler = original(*args)
            return handover, dict(node, type="review", owned_files=[]), scheduler
        with patch.object(cli, "_find_node_context", context):
            self.assertEqual(self._dispatch()[1]["reason"], "vm_review_not_routed")
        self.assertFalse(self.calls.exists())

    def test_accept_on_non_vm_refused(self):
        self._claim_accept(placement="local")
        self.assertEqual(self._dispatch_accept()[1]["reason"], "vm_accept_requires_vm_pro")
        self.assertFalse(self.calls.exists())

    def test_restricted_accept_refused(self):
        self._claim_accept(data_level="local_only")
        self.assertEqual(self._dispatch_accept()[1]["reason"], "data_level_local_only")
        self.assertFalse(self.calls.exists())

    def test_vm_cap_checked_before_acquire(self):
        self._claim_accept()
        self._update("limits.json", max_inflight_dispatches_by_placement={"vm_pro": 1})
        self.ledger.append(dict(type="submit", node="other", attempt=1, fence=1, placement="vm_pro",
                                lane="instabox-vm", state="submitted", status="submitted", sample_ref="vm_other"))
        self.assertEqual(self._dispatch_accept()[1]["reason"], "workro_inflight_cap")
        self.assertFalse(self.calls.exists())

    def test_a05_failed_lane_refuses_stale_route_before_acquire(self):
        claim = self._claim_accept()
        self.ledger.append(dict(type="dispatch_failed", status="pre_submit_failure", node="verify-1",
                                lane="instabox-vm", attempt=claim["attempt"], fence=claim["fence"], reason="fixture_failure"))
        self.assertEqual(self._dispatch_accept()[1]["reason"], "lane_already_failed")
        self.assertFalse(self.calls.exists())

    def test_a05_handover_change_conflicts_with_supplied_handover(self):
        self._claim_accept()
        events = self.ledger.read_events()
        handover = next(event for event in events if event["type"] == "handover")
        changed = ["echo changed", "true"]
        handover["graph"] = json.dumps(dict(json.loads(handover["graph"]), acceptance=changed))
        handover["acceptance"] = changed
        with open(self.ledger.path, "w", encoding="utf-8") as stream:
            stream.writelines(json.dumps(event) + "\n" for event in events)
        self.assertEqual(self._dispatch_accept()[1]["reason"], "vm_handover_digest_mismatch")
        self.assertFalse(self.calls.exists())

    def test_a05_supplied_handover_change_is_refused(self):
        self._claim_accept()
        changed = dict(json.loads(self.handover_file.read_text()), base_sha="b" * 40)
        self.handover_file.write_text(json.dumps(changed))
        self.assertEqual(self._dispatch_accept()[1]["reason"], "vm_handover_digest_mismatch")
        self.assertFalse(self.calls.exists())

    def test_a05_repo_egress_revoked_before_acquire(self):
        self._claim_accept()
        self._set_egress(local_only=True)
        self.assertEqual(self._dispatch_accept()[1]["reason"], "data_level_local_only")
        self.assertFalse(self.calls.exists())

    def test_a05_stage_egress_revoked_after_acquire(self):
        self._claim_accept()
        original = workro_dispatch.vm_adapter.VMLeaseAdapter.acquire

        def acquire(adapter, *args, **kwargs):
            lease = original(adapter, *args, **kwargs)
            self._update("lanes.json", stages=[dict(name="build", placement_constraint="local_only")])
            return lease

        with patch.object(workro_dispatch.vm_adapter.VMLeaseAdapter, "acquire", acquire):
            self.assertEqual(self._dispatch_accept()[1]["reason"], "data_level_local_only")
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "release"])

    def test_a05_repo_egress_revoked_after_acquire(self):
        self._claim_accept()
        original = workro_dispatch.vm_adapter.VMLeaseAdapter.acquire

        def acquire(adapter, *args, **kwargs):
            lease = original(adapter, *args, **kwargs)
            self._set_egress(local_only=True)
            return lease

        with patch.object(workro_dispatch.vm_adapter.VMLeaseAdapter, "acquire", acquire):
            self.assertEqual(self._dispatch_accept()[1]["reason"], "data_level_local_only")
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "release"])

    def test_a05_configured_image_is_forwarded(self):
        self._claim_accept()
        self._update("lanes.json", lanes=[dict(self.vm_lanes[0], image="snapshot_fixture")])
        code, doc = self._dispatch_accept()
        self.assertEqual(code, 0, doc)
        args = json.loads((self.root / "acquire-args").read_text())
        self.assertEqual(args[-2:], ["--image", "snapshot_fixture"])

    def test_a05_unsupported_image_does_not_retry_with_default(self):
        self._claim_accept()
        self._update("lanes.json", lanes=[dict(self.vm_lanes[0], image="unsupported_snapshot")])
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["reason"]), (1, "denied"))
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire"])
        self.assertEqual(doc["error"], "create_denied")
        self.assertEqual(doc["receipt"]["reason"], "denied: create_denied")
        self.assertEqual(self.ledger.read_events()[-1], doc["receipt"])

    def test_vm_run_error_is_kept_bounded_and_redacted_in_receipt(self):
        self._claim_accept()
        (self.root / "run-error").touch()
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["reason"]), (1, "vm_run_failed"))
        receipt = doc["receipt"]
        self.assertEqual(self.ledger.read_events()[-1], receipt)
        self.assertTrue(receipt["reason"].startswith("vm_run_failed: suite crashed"), receipt["reason"])
        self.assertNotIn("placeholder1234567890", receipt["reason"])
        self.assertLessEqual(len(receipt["reason"].encode()), 300)
        self.assertTrue(doc["error"].startswith("suite crashed"))
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_vm_accept_temp_dir_is_canonical_under_symlinked_tmp(self):
        self._claim_accept()
        real = self.root / "real-tmp"
        real.mkdir()
        link = self.root / "link-tmp"
        link.symlink_to(real, target_is_directory=True)
        with patch.object(tempfile, "tempdir", str(link)):
            code, doc = self._dispatch_accept()
        self.assertEqual(code, 0, doc)
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_a05_false_heartbeat_prevents_run_and_releases_lease(self):
        self._claim_accept()
        from workro.scheduler import Scheduler

        with patch.object(Scheduler, "heartbeat", return_value=False):
            self.assertEqual(self._dispatch_accept()[1]["reason"], "stale_fence_at_submit")
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "release"])
        self.assertFalse(any(event["type"] == "submit" for event in self.ledger.read_events()))

    def test_a05_late_result_cannot_finish_revoked_fence(self):
        claim = self._claim_accept()
        original = workro_dispatch.vm_adapter.VMLeaseAdapter.run

        def run(adapter, *args, **kwargs):
            result = original(adapter, *args, **kwargs)
            self.ledger.append(dict(type="release", status="released", node="verify-1", node_type="vm_accept",
                                    attempt=claim["attempt"], fence=claim["fence"], reason="fixture_revocation"))
            return result

        with patch.object(workro_dispatch.vm_adapter.VMLeaseAdapter, "run", run):
            self.assertEqual(self._dispatch_accept()[1]["reason"], "stale_fence_at_receipt")
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])
        self.assertFalse(any("verification_results" in event for event in self.ledger.read_events()))

    def test_verify_receipt_is_sha_bound_and_redacted(self):
        self._claim_accept()
        self.assertEqual(self._dispatch_accept("--tip-sha", "b" * 40)[1]["reason"], "invalid_vm_sha")
        self.assertFalse(self.calls.exists())
        code, doc = self._dispatch_accept()
        self.assertEqual(code, 0, doc)
        receipt = doc["receipt"]
        self.assertEqual(self.ledger.read_events()[-1], receipt)
        self.assertRegex(receipt["plan_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual((receipt["sha"], receipt["node_type"], receipt["status"]), ("a" * 40, "vm_accept", "completed"))
        self.assertEqual(receipt["verification_results"], [
            {"exit_code": 0, "duration_ms": 14, "output_tail": "retained output; [redacted]"},
            {"exit_code": 0, "duration_ms": 9, "output_tail": ""},
        ])
        self.assertFalse({"model", "family", "branch", "report_path"}.intersection(receipt))
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_failed_command_releases_and_keeps_exit_code(self):
        self._claim_accept()
        (self.root / "run-failure").touch()
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["reason"]), (1, "verify_failed"))
        self.assertEqual(doc["receipt"]["verification_results"][1]["exit_code"], 7)
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_timeout_releases(self):
        self._claim_accept()
        (self.root / "timeout").touch()
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["reason"]), (1, "vm_timeout"))
        self.assertEqual(doc["receipt"]["verification_results"], [])
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_wrong_checkout_receipt_fails_closed(self):
        self._claim_accept()
        (self.root / "wrong-sha").touch()
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["reason"]), (1, "vm_run_failed"))
        self.assertEqual(doc["receipt"]["verification_results"], [])

    def test_release_failure_holds_slot(self):
        self._claim_accept()
        (self.root / "release-failure").touch()
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["status"], doc["reason"]), (1, "unknown_submitted", "vm_release_unconfirmed"))
        self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(self.ledger.read_events()), {"instabox-vm": 1})

    def test_vm_agent_requires_exact_lane_and_placement(self):
        for lane, agent, placement in (("other", "vm", "vm_pro"), ("instabox-vm", "vm", "local"),
                                       ("grok-vm", "unknown", "vm_pro")):
            with self.subTest(lane=lane, agent=agent, placement=placement), self.assertRaises(exec_local.ExecLocalError):
                exec_local._parse_lanes_config_doc({"lanes": [dict(id=lane, agent=agent, placement=placement, status="off")]})


class DispatchRuleBindingAndLoadDeltaTests(CliFlowMixin, unittest.TestCase):
    def test_dispatch_missing_agents_md_refuses_zero_launches(self) -> None:
        # Remove AGENTS.md from commit while leaving an uncommitted copy on disk:
        # dispatch_node must refuse early (before invoking execute_local) based on committed base_sha.
        self.git(self.repo_dir, "rm", "-q", "AGENTS.md")
        self.git(self.repo_dir, "commit", "-q", "-m", "remove committed agents")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        (self.repo_dir / "AGENTS.md").write_text("# Uncommitted rules should not satisfy guard\n", encoding="utf-8")
        self.intake_plan_claim(item_ref="impl-no-rules", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-no-rules")[0], 0)
        before = self.ledger_bytes()
        runner, calls = self.make_runner(dispatch_id="ctx_no_rules")
        with patch("workro.dispatch.exec_local.execute_local", side_effect=AssertionError("launcher must not be invoked")) as spy_exec:
            code, rows, _ = self.invoke("dispatch", "impl-no-rules", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "rules_file_unreadable"))
        spy_exec.assert_not_called()
        self.assertFalse(any(argv[:3] == ["orca", "orchestration", "worker-start"] for argv, _ in calls))
        self.assertEqual(self.ledger_bytes(), before)

    def test_dispatch_rules_digest_mismatch_at_launch_refuses_zero_launches(self) -> None:
        import dataclasses

        self.intake_plan_claim(item_ref="impl-mismatch", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-mismatch")[0], 0)
        before = self.ledger_bytes()
        runner, calls = self.make_runner(dispatch_id="ctx_mismatch")
        real_exec = exec_local.execute_local

        def tamper_digest_before_exec(record, *args, **kwargs):
            return real_exec(dataclasses.replace(record, rules_digest="0" * 64), *args, **kwargs)

        with patch("workro.dispatch.exec_local.execute_local", side_effect=tamper_digest_before_exec):
            code, rows, _ = self.invoke("dispatch", "impl-mismatch", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual((code, rows[0]["dispatched"], rows[0]["reason"]), (1, False, "rules_digest_mismatch"))
        self.assertFalse(any(argv[:3] == ["orca", "orchestration", "worker-start"] for argv, _ in calls))
        self.assertEqual(self.ledger_bytes(), before)

    def test_dispatch_report_accept_binds_rules_digest_and_local_load_delta(self) -> None:
        from pathlib import Path
        from workro import load_telemetry, rule_bundle

        expected_digest = rule_bundle.rules_digest(self.repo_dir)
        before_sample = {"loadavg": [1.0, 2.0, 3.0], "writer_processes": 1}
        after_sample = {"loadavg": [2.25, 1.5, 3.0], "writer_processes": 3}
        self.intake_plan_claim(item_ref="impl-rules-ok", owned_files=["src/app.py"])
        self.assertEqual(self.route_node("impl-rules-ok")[0], 0)
        runner, _ = self.make_runner(dispatch_id="ctx_rules_ok")
        with patch.object(load_telemetry, "sample_local_load", return_value=before_sample):
            dcode, drows, _ = self.invoke("dispatch", "impl-rules-ok", "--spec-file", str(self.spec_file), runner=runner)
        self.assertEqual(dcode, 0, drows)
        self.assertEqual(drows[0]["rules_digest"], expected_digest)

        wt = Path(drows[0]["worktree_path"])
        (wt / "src/app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self.git(wt, "add", "src/app.py")
        self.git(wt, "commit", "-m", "implement impl-rules-ok")
        tip_sha = self.git(wt, "rev-parse", "HEAD")

        self.report_file.write_text(json.dumps({"dispatch_id": "ctx_rules_ok", "exit_code": 0}), encoding="utf-8")
        with patch.object(load_telemetry, "sample_local_load", return_value=after_sample):
            rcode, rrows, _ = self.invoke("report", "impl-rules-ok", "--file", str(self.report_file))
        self.assertEqual(rcode, 0, rrows)
        self.assertEqual(rrows[0]["rules_digest"], expected_digest)

        events = Ledger(self.state).read_events()
        sub_ev = next(e for e in reversed(events) if e["type"] == "submit" and e["node"] == "impl-rules-ok")
        rec_ev = next(e for e in reversed(events) if e["type"] == "receipt" and e["node"] == "impl-rules-ok")
        self.assertEqual(sub_ev["rules_digest"], expected_digest)
        self.assertEqual(sub_ev["local_load_before"], before_sample)
        self.assertEqual(rec_ev["rules_digest"], expected_digest)
        self.assertEqual(rec_ev["local_load_delta"], {"loadavg": [1.25, -0.5, 0.0], "writer_processes": 2})

        self.seed_trusted_review(wt, tip_sha, review_node="rev-rules-ok")
        acode, arows, _ = self.invoke("accept", "impl-rules-ok", "--review-node", "rev-rules-ok", runner=runner)
        self.assertEqual(acode, 0, arows)
        self.assertEqual(arows[0]["rules_digest"], expected_digest)
        self.assertEqual(arows[0]["ledger_event"]["rules_digest"], expected_digest)


class FailoverCapWaitTests(unittest.TestCase):
    """A failed review lane must not hide a backup that is only at an in-flight cap."""

    _CAP_REASONS = ("plane_inflight_cap", "lane_inflight_cap", "workro_inflight_cap")

    def _events(self):
        binding = {"node": "run-tc4i-2-rev", "attempt": 1, "fence": 1, "sample_ref": "term-1"}
        return [
            dict(binding, type="route", lane="codex-remote"),
            dict(binding, type="submit", status="submitted"),
            dict(binding, type="receipt", status="failed", exit_code=1, reason="orca_worker_stopped"),
        ]

    def _route(self, excluded):
        router = unittest.mock.Mock(return_value={"reason": "no_legal_candidate", "excluded": excluded})
        result = workro_dispatch.route_after_dispatch_failures(
            router, {"id": "run-tc4i-2-rev", "type": "review"}, {}, {}, "now",
            events=self._events(), fence=2, attempt=2, node_id="run-tc4i-2-rev",
        )
        self.assertEqual(router.call_args.kwargs["excluded_lanes"], {"codex-remote"})
        return result

    def test_cap_blocked_backup_stays_no_legal_candidate(self):
        failed = {"cand": "codex-remote/gpt-6.2-sol", "reason": "previous_attempt_failed"}
        burned = {"cand": "codex-remote", "reason": "lane_excluded:codex-remote:dispatch_failed"}
        for reason in self._CAP_REASONS:
            with self.subTest(reason=reason):
                backup = {"cand": "codex-remote-b/gpt-6.2-sol", "reason": reason}
                result = self._route([failed, backup])
                self.assertEqual(result.get("reason"), "no_legal_candidate")
                self.assertEqual(result.get("excluded"), [backup, burned])

    def test_failed_lanes_only_become_all_lanes_failed(self):
        burned = {"cand": "codex-remote", "reason": "lane_excluded:codex-remote:dispatch_failed"}
        failed = {"cand": "codex-remote/gpt-6.2-sol", "reason": "previous_attempt_failed"}
        only_failed = self._route([failed])
        self.assertEqual(only_failed.get("reason"), "all_lanes_failed")
        self.assertEqual(only_failed.get("excluded"), [burned])
        other = {"cand": "codex-remote-b/gpt-6.2-sol", "reason": "writer_family"}
        with_other = self._route([failed, other])
        self.assertEqual(with_other.get("reason"), "all_lanes_failed")
        self.assertEqual(with_other.get("excluded"), [other, burned])

    def test_reopened_lanes_forgive_only_earlier_settings_refusals_of_the_node(self):
        bound = {"node": "writer", "attempt": 1, "fence": 1}
        failed = lambda reason: dict(bound, type="dispatch_failed", status="pre_submit_failure", lane="lane-a", reason=reason)
        receipt = lambda reason: dict(bound, type="receipt", state="before_submit_point", status="submit_not_started",
                                      lane="lane-a", reason=f"before_submit_point:{reason}")
        row = dict(bound, type="supervisor_message", status="lanes_reopened")
        usage, gate = "cursor_cloud_usage", "cursor_cloud_egress_gate: refused by policy"
        cases = (
            ("usage", [failed(usage), row], False),
            ("egress gate", [failed(gate), row], False),
            ("usage receipt", [receipt(usage), row], False),
            ("egress gate receipt", [receipt(gate), row], False),
            ("second refusal before a second row", [receipt(gate), failed(gate), row, receipt(usage), failed(usage), row], False),
            ("no row", [failed(gate)], True),
            ("vendor refusal", [failed("cursor_cloud_refused"), row], True),
            ("vendor refusal receipt", [receipt("cursor_cloud_refused"), row], True),
            ("lane not ready", [failed("lane_not_ready"), row], True),
            ("row for another node", [failed(gate), dict(row, node="other")], True),
            ("other supervisor message", [failed(gate), dict(row, status="waiting")], True),
            ("refusal after the row", [failed(gate), row, failed(gate)], True),
            ("receipt after the row", [receipt(gate), row, receipt(gate)], True),
        )
        for label, events, burned in cases:
            with self.subTest(case=label):
                self.assertEqual(workro_dispatch.failed_lanes(events, "writer", 1, fence=1), {"lane-a"} if burned else set())

    def test_failed_lane_keeps_busy_local_writer_waiting_until_free(self):
        node = make_node("writer")
        config, snapshot = build_env(
            [make_rating("writer")],
            [make_lane("lane-failed"), make_lane("lane-local", priority=1)],
            [make_account("acct-test")],
        )
        binding = {"node": "writer", "attempt": 1, "fence": 1, "sample_ref": "ctx_test"}
        events = [
            dict(binding, type="route", lane="lane-failed"),
            dict(binding, type="submit", status="submitted"),
            dict(binding, type="receipt", status="failed", exit_code=1),
        ]

        def route_with_local_reading(reading):
            with patch.object(workro_dispatch.slots, "load_caps", return_value=None):
                return workro_dispatch.route_after_dispatch_failures(
                    route, node, config, {**snapshot, "local": reading}, ROUTE_NOW,
                    events=events, fence=2, attempt=2,
                )

        candidate = "lane-local/model-m1/acct-test"
        busy = route_with_local_reading({"state": "exhausted", "active_workers": 3, "external_procs": 0})
        self.assertIn({"cand": candidate, "reason": "local_busy"}, busy["excluded"])
        self.assertEqual(busy["reason"], "no_legal_candidate")
        self.assertTrue(rework_writer.capacity_exclusion_can_clear(busy["excluded"], None))

        free = route_with_local_reading({"state": "enough", "active_workers": 1, "external_procs": 0})
        self.assertEqual((free["lane_id"], free["placement"]), ("lane-local", "local"))

        unavailable = route_with_local_reading({"state": "unknown"})
        self.assertIn({"cand": candidate, "reason": "local_capacity"}, unavailable["excluded"])
        self.assertEqual(unavailable["reason"], "all_lanes_failed")


class RemotePlaneCapScopeTests(unittest.TestCase):
    """plane_caps.remote counts only remote-plane placements, never cloud ones."""

    _LIMITS = {
        "freshness_s": {"value": 600},
        "local_workers": {"value": [2, 3]},
        "plane_caps": {"value": {"cloud": 5, "remote": 3, "vm": 3, "local": 3}},
        "max_inflight_dispatches": 8,
        workro_dispatch.PLACEMENT_INFLIGHT_CAP_KEY: {"claude_cloud": 3},
    }

    @staticmethod
    def _submit(node, placement):
        return {"type": "submit", "node": node, "attempt": 1, "fence": 1, "state": "submitted",
                "status": "submitted", "sample_ref": f"ref-{node}", "placement": placement}

    def _caps(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            cfg_dir = os.path.realpath(raw_tmp)
            with open(os.path.join(cfg_dir, "limits.json"), "w", encoding="utf-8") as fh:
                json.dump(self._LIMITS, fh)
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": cfg_dir}):
                total, caps, lane_caps, err = workro_dispatch._load_all_inflight_caps()
        self.assertIsNone(err)
        self.assertEqual(total, 8)
        self.assertEqual(caps["remote"], 3)
        self.assertEqual(caps["cloud"], 5)
        self.assertEqual(caps["claude_cloud"], 3)
        return total, caps, lane_caps

    def _exceeded(self, events, placement):
        total, caps, lane_caps = self._caps()
        return workro_dispatch._inflight_cap_exceeded(events, placement, total, caps, None, lane_caps)

    def test_claude_cloud_admitted_with_two_agy_cloud_and_one_remote_a(self):
        events = [self._submit("a1", "agy_cloud"), self._submit("a2", "agy_cloud"), self._submit("r1", "remote-a")]
        self.assertFalse(self._exceeded(events, "claude_cloud"))

    def test_cloud_plane_cap_refuses_sixth_cloud_submit(self):
        events = [self._submit(f"c{i}", "claude_cloud") for i in range(3)]
        events += [self._submit(f"a{i}", "agy_cloud") for i in range(2)]
        for placement in ("agy_cloud", "claude_cloud", "cursor_cloud"):
            with self.subTest(placement=placement):
                self.assertTrue(self._exceeded(events, placement))
        # Four cloud in flight: claude_cloud still refused by its own per-placement cap of 3.
        self.assertTrue(self._exceeded(events[:3] + events[3:4], "claude_cloud"))
        self.assertFalse(self._exceeded(events[:3] + events[3:4], "agy_cloud"))

    def test_remote_plane_cap_still_refuses_fourth_remote_a(self):
        events = [self._submit(f"r{i}", "remote-a") for i in range(3)]
        self.assertTrue(self._exceeded(events, "remote-a"))
        self.assertFalse(self._exceeded(events[:2], "remote-a"))
        # Remote saturation does not block the cloud plane.
        self.assertFalse(self._exceeded(events, "claude_cloud"))

    def test_total_max_inflight_still_enforced_across_planes(self):
        events = [self._submit(f"r{i}", "remote-a") for i in range(3)]
        events += [self._submit(f"a{i}", "agy_cloud") for i in range(2)]
        events += [self._submit(f"c{i}", "claude_cloud") for i in range(2)]
        events += [self._submit("v1", "vm_pro")]
        self.assertTrue(self._exceeded(events, "claude_cloud"))
        self.assertFalse(self._exceeded(events[:-1], "claude_cloud"))


class RejectTimestampTests(unittest.TestCase):
    def _seed_completed_writer(self, history, node="impl-1", attempt=1, fence=1):
        submit = {
            "type": "submit",
            "node": node,
            "attempt": attempt,
            "fence": fence,
            "state": "submitted",
            "status": "submitted",
            "sample_ref": f"disp-{node}-{attempt}",
            "placement": "local",
            "family": "openai",
            "model": "gpt-6.2-sol",
            "timestamp": 1700000010.0,
        }
        history.append_many([
            {"type": "claim", "node": node, "attempt": attempt, "fence": fence, "timestamp": 1700000005.0},
            submit,
            {
                "type": "receipt",
                "node": node,
                "attempt": attempt,
                "fence": fence,
                "state": "completed",
                "status": "completed",
                "exit_code": 0,
                "commit": "a" * 40,
                "sample_ref": submit["sample_ref"],
                "placement": "local",
                "timestamp": 1700000020.0,
            },
        ])
        return submit

    def test_reject_for_rework_writes_numeric_timestamp_default_and_injected_clock(self):
        import time
        from workro import w4_verify
        from workro.ledger import Ledger

        with tempfile.TemporaryDirectory() as raw_tmp:
            sd = os.path.realpath(raw_tmp)
            history = Ledger(sd)
            verdict_path = os.path.join(sd, "verdict-1.json")
            with open(verdict_path, "w", encoding="utf-8") as fh:
                fh.write("{}\n")

            sub1 = self._seed_completed_writer(history, node="impl-default", attempt=1, fence=1)
            before = time.time()
            workro_dispatch.reject_for_rework(history, "impl-default", sub1, "a" * 40, verdict_path, "rev-1")
            after = time.time()

            rej_default = [
                ev for ev in history.read_events()
                if ev.get("node") == "impl-default" and ev.get("type") == "reject"
            ][-1]
            ts_default = rej_default.get("timestamp")
            self.assertIsInstance(ts_default, (int, float))
            self.assertNotIsInstance(ts_default, bool)
            self.assertGreaterEqual(ts_default, before - 1.0)
            self.assertLessEqual(ts_default, after + 1.0)
            self.assertEqual(w4_verify._parse_ts_seconds(ts_default), float(ts_default))

            sub2 = self._seed_completed_writer(history, node="impl-clock", attempt=1, fence=2)
            injected_now = 1700000123.5
            workro_dispatch.reject_for_rework(
                history, "impl-clock", sub2, "a" * 40, verdict_path, "rev-2", now=injected_now
            )
            rej_clock = [
                ev for ev in history.read_events()
                if ev.get("node") == "impl-clock" and ev.get("type") == "reject"
            ][-1]
            self.assertEqual(rej_clock.get("timestamp"), injected_now)
            self.assertEqual(w4_verify._parse_ts_seconds(rej_clock.get("timestamp")), injected_now)


if __name__ == "__main__":
    unittest.main()
