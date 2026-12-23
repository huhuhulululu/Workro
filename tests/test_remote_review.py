import dataclasses
import hashlib
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests import test_orca_remote, test_remote_dispatch, test_route
from tests._helpers_remote_dispatch import install_agy_orca_stub, parse_fake_log
from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import mail_address
from tests.test_remote_dispatch import FAKE_SCRIPT
from workro import accept, dispatch, exec_local, orca_remote, remote_dispatch, route, scheduler
from workro.ledger import Ledger
from workro.scheduler_graph import HIGH_RISK_REVIEW_ROLES


class RemoteReviewTest(CliFlowMixin, unittest.TestCase):
    _write_orca_local_exec = test_remote_dispatch.RemoteAOrcaDispatchTests._write_orca_local_exec
    _set_repo_policy = test_remote_dispatch.RemoteAOrcaDispatchTests._set_repo_policy
    _make_record = test_remote_dispatch.RemoteAOrcaDispatchTests._make_record
    _push_branch_commit = test_remote_dispatch.RemoteAOrcaDispatchTests._push_branch_commit

    def setUp(self):
        super().setUp()
        install_agy_orca_stub(self)

    def test_routing_prefers_only_configured_cross_family_remote_reviews(self):
        fixture = test_route.ReviewPlacementDeliveryTest()
        node, config, snapshot = fixture._build_env(local_state="enough")
        for lane in list(config["lanes"]["lanes"]):
            if lane["placement"] == "local" and lane["agent"] in ("grok", "codex"):
                config["lanes"]["lanes"].append(dict(lane, id=f"{lane['agent']}-remote", placement="remote-a", priority=99))
        for enabled, agents, level, placement, family in (
            # agy-cloud rating priority 0 beats configured grok-remote (lane priority 99).
            (True, ["codex", "grok"], "normal", "agy_cloud", "google"),
            (True, ["codex"], "normal", "agy_cloud", "google"),
            (False, ["grok"], "normal", "agy_cloud", "google"),
            (True, ["grok"], "local_only", "local", "xai"),
        ):
            with self.subTest(enabled=enabled, agents=agents, level=level):
                config["orca_remote"] = test_orca_remote._valid_orca_dict(enabled=enabled, agents=agents)
                decision = route.route(dict(node, data_level=level), config, snapshot, fixture.NOW)
                self.assertEqual((decision["placement"], decision["family"]), (placement, family), decision)
        with self.subTest(enabled=True, agents=["grok"], level="phi"):
            config["orca_remote"] = test_orca_remote._valid_orca_dict(enabled=True, agents=["grok"])
            decision = route.route(dict(node, data_level="phi"), config, snapshot, fixture.NOW)
            self.assertIsNone(decision["placement"], decision)
            self.assertEqual(decision["reason"], "data_level_phi_no_model", decision)
        # The cases above all expect agy_cloud or local, so they stay green if remote-a
        # review delivery is broken. With agy-cloud paused, grok remote-a is the winner.
        with self.subTest(enabled=True, agents=["grok"], level="normal", placement="remote-a"):
            for lane in config["lanes"]["lanes"]:
                if lane["id"] == "agy-cloud":
                    lane["paused"] = True
            config["orca_remote"] = test_orca_remote._valid_orca_dict(enabled=True, agents=["grok"])
            decision = route.route(dict(node, data_level="normal"), config, snapshot, fixture.NOW)
            self.assertEqual(
                (decision.get("placement"), decision.get("lane_id"), decision.get("family")),
                ("remote-a", "grok-remote", "xai"),
                decision,
            )

    def test_collect_git_verdict_and_recheck_writer_diff(self):
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        writer_branch = "workro/writer"
        tip = self._push_branch_commit(writer_branch)
        worker = self.root / "push-work-workro_writer"
        digest, _, err = accept.compute_diff_sha256(worker, self.base_sha, tip)
        self.assertIsNone(err)
        ledger = Ledger(self.state)
        now, did = 1700000000, "ctx_review001"
        writer = dict(node="writer", graph="writer", feature="writer", node_type="implement", attempt=1, fence=1,
                      placement="remote-a", sample_ref="ctx_writer001", repo=self.REPO, sha=self.base_sha,
                      branch=writer_branch, agent="codex", model="gpt-5.4", effort="high", account="acct-a1",
                      family="openai", timestamp=now)
        ledger.append_many([dict(writer, type="submit", state="submitted", status="submitted"),
                            dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip)])

        def run(argv, **kwargs):
            if argv[0] == "git":
                self.assertFalse(Path(kwargs["cwd"]).is_relative_to(self.repo_dir))
                if "-C" in argv:
                    self.assertFalse(Path(argv[argv.index("-C") + 1]).is_relative_to(self.repo_dir))
                return exec_local.default_runner(argv, **kwargs)
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {
                "dispatchId": did, "state": "succeeded", "waitingOnHuman": False,
            }}), "")

        for name, verdict_digest, decision, expected in (
            ("approve", digest, "approve", "pushed"),
            ("reject", digest, "Reject: incorrect boundary condition", "pushed"),
            ("mismatch", "0" * 64, "approve", "review_diff_hash_mismatch"),
            ("extra-key", digest, "approve", "invalid_review_verdict"),
            ("unpublished", None, None, "remote_writer_revision_unavailable"),
        ):
            with self.subTest(name=name):
                node = f"review-{name}"
                ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
                record = dataclasses.replace(self._make_record(agent="grok", model="grok-4", family="xai", node_id=node,
                                                              task_id="review-task"), node_type="review", owned_files=())
                if verdict_digest is None:
                    self.git(worker, "push", "origin", "--delete", writer_branch)
                execution = remote_dispatch.execute_remote(record, placement="remote-a", ledger=ledger,
                    config_dir=self.config_dir, runner=run, git_runner=run, now=now)
                if verdict_digest is None:
                    self.assertEqual((execution.status, execution.reason), ("before_submit_point", expected))
                    self.assertFalse(any(e["type"] == "submit" and e["node"] == node for e in ledger.read_events()))
                    continue
                self.assertEqual((execution.status, execution.branch), ("submitted", f"workro/rev-{node}"), execution)
                self.assertIn(orca_remote.REVIEW_VERDICT_FILE, Path(execution.spec_file).read_text())
                self.git(worker, "checkout", "--detach", tip)
                doc = dict(repo=self.REPO, base=self.base_sha, tip=tip, diff_sha256=verdict_digest, verdict=decision)
                if name == "extra-key":
                    doc["summary"] = "unexpected field"
                (worker / orca_remote.REVIEW_VERDICT_FILE).write_text(json.dumps(doc), encoding="utf-8")
                self.git(worker, "add", orca_remote.REVIEW_VERDICT_FILE)
                self.git(worker, "commit", "-m", "Review verdict")
                self.git(worker, "push", "origin", f"HEAD:refs/heads/{execution.branch}")
                code, (result,), _ = self.invoke("collect", node, runner=run)
                self.assertEqual((code, result["reason"]), (0 if expected == "pushed" else 1, expected), result)
                _, receipt, bad = dispatch.latest_node(ledger.read_events(), node)
                if code == 0:
                    collected, _ = dispatch.driver_review(self.state, node, receipt, bad, self.REPO, self.base_sha, tip, diff_sha256=digest)
                    self.assertEqual(collected, doc)
                else:
                    self.assertNotIn("report_path", receipt)

    def test_agy_cloud_review_collects_branch_return_verdict(self):
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        doc["remote_dispatch_by_lane"] = {
            "agy-cloud": {
                "script": str(FAKE_SCRIPT),
                "host": None,
                "worktree": str(self.repo_dir),
                "where": "cloud",
                "wait_timeout_s": 60,
            },
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")
        writer_branch = "workro/writer"
        tip = self._push_branch_commit(writer_branch)
        worker = self.root / "push-work-workro_writer"
        digest, _, err = accept.compute_diff_sha256(worker, self.base_sha, tip)
        self.assertIsNone(err)
        ledger = Ledger(self.state)
        now = 1700000000
        writer = dict(
            node="writer", graph="writer", feature="writer", node_type="implement", attempt=1, fence=1,
            placement="agy_cloud", sample_ref="ctx_writerxai", repo=self.REPO, sha=self.base_sha,
            branch=writer_branch, agent="grok", model="grok-4", effort="high", account="acct-b1",
            family="xai", timestamp=now,
        )
        ledger.append_many([
            dict(writer, type="submit", state="submitted", status="submitted"),
            dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
        ])
        cases = (
            ("approve", digest, "approve", False, "pushed"),
            ("mismatch", "0" * 64, "approve", False, "review_diff_hash_mismatch"),
            ("extra-key", digest, "approve", False, "invalid_review_verdict"),
            ("missing-key", digest, "approve", False, "invalid_review_verdict"),
            ("same-family", digest, "approve", True, "same_family_reviewer"),
            ("absent", digest, "approve", False, "orca_worker_stopped"),
            ("retry-approve", digest, "approve", False, "pushed"),
            ("s2b2-1-rev-blind_primary", digest, "approve", False, "pushed"),
            # Hyphenated sibling of an already-published underscored node must still get its own branch.
            ("s2b2-1-rev-blind-primary", digest, "approve", False, "pushed"),
            ("retry-s2b2-1-rev-blind_secondary", digest, "approve", False, "pushed"),
        )
        log = self.root / "agy-review.log"
        with patch.dict(os.environ, {"FAKE_LOG": str(log), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}):
            for name, verdict_digest, decision, same_family, expected in cases:
                with self.subTest(name=name):
                    node = f"rev-{name}"
                    attempt = 2 if name.startswith("retry-") else 1
                    ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
                    record = dataclasses.replace(
                        self._make_record(
                            agent="agy", model="grok-4" if same_family else "gemini-2.5-pro",
                            family="xai" if same_family else "google",
                            node_id=node, task_id="review-task", attempt_id=attempt,
                        ),
                        node_type="review", owned_files=(), lane="agy-cloud",
                    )
                    execution = remote_dispatch.execute_remote(
                        record, placement="agy_cloud", ledger=ledger,
                        config_dir=self.config_dir, now=now,
                    )
                    task = remote_dispatch._agy_review_task(node, attempt)
                    branch = f"workro/{task}"
                    if attempt == 2:
                        self.assertRegex(task, r"^[a-z0-9][a-z0-9-]{0,47}$")
                        self.assertNotEqual(task, f"rev-{node}")
                    self.assertEqual((execution.status, execution.branch), ("submitted", branch), execution)
                    spec = Path(execution.spec_file).read_text(encoding="utf-8")
                    self.assertIn(orca_remote.REVIEW_VERDICT_FILE, spec)
                    self.assertIn("exactly five JSON keys", spec)
                    self.assertIn(f"git push origin HEAD:refs/heads/{branch}", spec)
                    self.assertIn(f"--task\n{task}\n", log.read_text(encoding="utf-8").replace("ARG=", ""))
                    if name == "absent":
                        code, (result,), _ = self.invoke("collect", node)
                        self.assertEqual((code, result["status"], result["reason"]), (1, "failed", expected), result)
                        _, receipt, _ = dispatch.latest_node(ledger.read_events(), node)
                        self.assertEqual(receipt.get("status"), "failed")
                        self.assertNotIn("report_path", receipt)
                        continue
                    self.git(worker, "checkout", "--detach", tip)
                    verdict_doc = dict(repo=self.REPO, base=self.base_sha, tip=tip, diff_sha256=verdict_digest, verdict=decision)
                    if name == "extra-key":
                        verdict_doc["summary"] = "unexpected field"
                    if name == "missing-key":
                        del verdict_doc["verdict"]
                    (worker / orca_remote.REVIEW_VERDICT_FILE).write_text(json.dumps(verdict_doc), encoding="utf-8")
                    self.git(worker, "add", orca_remote.REVIEW_VERDICT_FILE)
                    self.git(worker, "commit", "-m", "Review verdict")
                    self.git(worker, "push", "origin", f"HEAD:refs/heads/{execution.branch}")
                    code, (result,), _ = self.invoke("collect", node)
                    self.assertEqual((code, result["reason"]), (0 if expected == "pushed" else 1, expected), result)
                    _, receipt, bad = dispatch.latest_node(ledger.read_events(), node)
                    if code == 0:
                        collected, _ = dispatch.driver_review(
                            self.state, node, receipt, bad, self.REPO, self.base_sha, tip, diff_sha256=digest,
                        )
                        self.assertEqual(collected, verdict_doc)
                    else:
                        self.assertEqual(receipt.get("status"), "failed")
                        self.assertNotIn("report_path", receipt)
                        self.assertNotEqual(result["status"], "completed")

    def test_agy_review_task_names_for_underscored_blind_roles(self):
        pattern = r"^[a-z0-9][a-z0-9-]{0,47}$"
        nodes = ("s2b2-1-rev-blind_primary", "s2b2-1-rev-blind_secondary")
        names = {}
        for node in nodes:
            for attempt in (1, 2, 3):
                with self.subTest(node=node, attempt=attempt):
                    task = remote_dispatch._agy_review_task(node, attempt)
                    self.assertIsNotNone(task)
                    self.assertRegex(task, pattern)
                    self.assertEqual(task, remote_dispatch._agy_review_task(node, attempt))
                    names[(node, attempt)] = task
        self.assertEqual(names[(nodes[0], 1)], "revu-s2b2-1-rev-blind-primary-655067924f")
        self.assertEqual(names[(nodes[1], 1)], "revu-s2b2-1-rev-blind-secondary-d56852e93c")
        self.assertEqual(len(set(names.values())), len(names), names)
        # Underscored ids must not collide with their hyphenated spelling or with each other.
        others = ("s2b2-1-rev-blind-primary", "s2b2-1-rev-blind-secondary", "s2b2-1-rev-blind_primary-x",
                  "s2b2-1_rev-blind-primary", "s2b2_1-rev-blind_primary", "x" * 42 + "_y", "x" * 42 + "-y")
        self.assertEqual(remote_dispatch._agy_review_task(others[0], 1), "rev-s2b2-1-rev-blind-primary")
        every = set(names.values())
        for node in others:
            for attempt in (1, 2):
                task = remote_dispatch._agy_review_task(node, attempt)
                self.assertRegex(task, pattern)
                self.assertNotIn(task, every, (node, attempt))
                every.add(task)
        # An id refused only for its length before gets the shortened name.
        self.assertRegex(remote_dispatch._agy_review_task("x" * 45 + "_y", 1), r"^revu-x{32}-[0-9a-f]{10}$")
        long_id = "0123456789abcdef-1-rev-attempt-2-blind_primary"
        for node in ("Rev_Upper", "a:b_c", long_id + ":x", long_id + "X", long_id + "/x", "-" + long_id,
                     "_" + long_id, long_id + "\n"):
            with self.subTest(rejected=node):
                self.assertIsNone(remote_dispatch._agy_review_task(node, 1))
                self.assertIsNone(remote_dispatch._agy_review_task(node, 2))

    def test_agy_review_task_names_at_the_length_limit(self):
        for node, name in (
            ("x" * 44, "rev-" + "x" * 44),
            ("x" * 45, "revu-" + "x" * 32 + "-" + hashlib.sha256(b"x" * 45).hexdigest()[:10]),
            # A name that fitted before keeps its double hyphen; a newly shortened one has none.
            ("x" * 31 + "-_y", "revu-" + "x" * 31 + "--" + hashlib.sha256(b"x" * 31 + b"-_y").hexdigest()[:10]),
            ("x" * 31 + "-" + "y" * 13, "revu-" + "x" * 31 + "-" + hashlib.sha256(b"x" * 31 + b"-" + b"y" * 13).hexdigest()[:10]),
        ):
            with self.subTest(node=node):
                self.assertEqual(remote_dispatch._agy_review_task(node, 1), name)

    def test_agy_review_task_names_for_every_high_risk_seat_and_round(self):
        run = "0123456789abcdef"
        names = {}
        for task_id in (f"{run}-1", f"{run}-123", "a" * 128):
            for review_round in (1, 2, 3):
                stem = f"{task_id}-rev" + (f"-attempt-{review_round}" if review_round > 1 else "")
                for role in HIGH_RISK_REVIEW_ROLES:
                    for attempt in (1, 2, 3):
                        node = f"{stem}-{role}"
                        with self.subTest(node=node, attempt=attempt):
                            task = remote_dispatch._agy_review_task(node, attempt)
                            self.assertRegex(task or "", r"\A[a-z0-9][a-z0-9-]{0,47}\Z")
                            names[(node, attempt)] = task
        self.assertEqual(len(names), 81)
        self.assertEqual(len(set(names.values())), len(names), names)

    def test_agy_review_of_second_go_round_is_dispatched_and_collected(self):
        ledger, tip, digest, worker, now = self._prepare_agy_review_repo()
        log = self.root / "agy.log"
        with patch.dict(os.environ, {"FAKE_LOG": str(log), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}):
            for role in ("blind_primary", "blind_secondary"):
                with self.subTest(role=role):
                    node = f"0123456789abcdef-1-rev-attempt-2-{role}"
                    execution = self._submit_agy_review(ledger, node, now)
                    task = "revu-0123456789abcdef-1-rev-attempt-2-" + hashlib.sha256(node.encode()).hexdigest()[:10]
                    self.assertEqual(execution.branch, f"workro/{task}")
                    self.assertIn(f"--task\n{task}\n", log.read_text(encoding="utf-8").replace("ARG=", ""))
                    self._push_review_verdict(worker, tip, execution, digest=digest)
                    code, (result,), _ = self.invoke("collect", node)
                    self.assertEqual((code, result["reason"]), (0, "pushed"), result)
                    _, receipt, bad = dispatch.latest_node(ledger.read_events(), node)
                    collected, _ = dispatch.driver_review(
                        self.state, node, receipt, bad, self.REPO, self.base_sha, tip, diff_sha256=digest,
                    )
                    self.assertEqual(collected["verdict"], "approve")

    def _prepare_agy_review_repo(self):
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        doc["remote_dispatch_by_lane"] = {
            "agy-cloud": {
                "script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir),
                "where": "cloud", "wait_timeout_s": 60,
            },
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")
        tip = self._push_branch_commit("workro/writer")
        worker = self.root / "push-work-workro_writer"
        digest, _, err = accept.compute_diff_sha256(worker, self.base_sha, tip)
        self.assertIsNone(err)
        ledger = Ledger(self.state)
        now = 1700000000
        writer = dict(
            node="writer", graph="writer", feature="writer", node_type="implement", attempt=1, fence=1,
            placement="agy_cloud", sample_ref="ctx_writerxai", repo=self.REPO, sha=self.base_sha,
            branch="workro/writer", agent="grok", model="grok-4", effort="high", account="acct-b1",
            family="xai", timestamp=now,
        )
        ledger.append_many([
            dict(writer, type="submit", state="submitted", status="submitted"),
            dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
        ])
        return ledger, tip, digest, worker, now

    def _agy_review_record(self, node, **kwargs):
        fields = dict(agent="agy", model="gemini-2.5-pro", family="google", node_id=node, task_id="review-task")
        fields.update(kwargs)
        return dataclasses.replace(self._make_record(**fields), node_type="review", owned_files=(), lane="agy-cloud")

    def _push_review_verdict(self, worker, tip, execution, *, decision="approve", digest):
        self.git(worker, "checkout", "--detach", tip)
        doc = dict(repo=self.REPO, base=self.base_sha, tip=tip, diff_sha256=digest, verdict=decision)
        (worker / orca_remote.REVIEW_VERDICT_FILE).write_text(json.dumps(doc), encoding="utf-8")
        self.git(worker, "add", orca_remote.REVIEW_VERDICT_FILE)
        self.git(worker, "commit", "-m", "Review verdict")
        self.git(worker, "push", "origin", f"HEAD:refs/heads/{execution.branch}")

    def _submit_agy_review(self, ledger, node, now, **kwargs):
        ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
        execution = remote_dispatch.execute_remote(
            self._agy_review_record(node, **kwargs), placement="agy_cloud", ledger=ledger,
            config_dir=self.config_dir, now=now,
        )
        self.assertEqual(execution.status, "submitted", execution)
        return execution

    def test_agy_review_stops_and_fails_over_without_a_pushed_verdict(self):
        self.intake_plan_claim(item_ref="writer")
        ledger, tip, digest, _, now = self._prepare_agy_review_repo()
        fixture = test_route.ReviewPlacementDeliveryTest()
        route_node, config, snapshot = fixture._build_env(writer_family="xai", local_state="enough")

        for node, wait_exit in (("review-unpublished", 22), ("review-needs-human", 20)):
            with self.subTest(node=node):
                review = {
                    "item_ref": node, "repo": self.REPO, "acceptance": ["review passes"], "data_level": "normal",
                    "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z", "kind": "review", "base_sha": self.base_sha,
                    "writer_node": {"id": "writer", "type": "implement", "risk": "small", "actual_family": "xai", "mainline": "writer"},
                }
                self.handover_file.write_text(json.dumps(review), encoding="utf-8")
                self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
                self.assertEqual(self.invoke("plan", node)[0], 0)
                with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node}):
                    first = self.invoke("next")[1][0]
                self.assertEqual((first["node"], first["attempt"]), (node, 1))

                dispatch_log, close_log = self.root / f"{node}-dispatch", self.root / f"{node}-close"
                env = {"FAKE_LOG": str(dispatch_log), "FAKE_WAIT_RC": str(wait_exit), "FAKE_WAIT_STDOUT": "",
                       "FAKE_ORCA_CLOSE_LOG": str(close_log), "FAKE_TERMINAL": f"term-{node}"}
                with patch.dict(os.environ, env):
                    execution = remote_dispatch.execute_remote(
                        dataclasses.replace(self._agy_review_record(node), fence=first["fence"]),
                        placement="agy_cloud", ledger=ledger, config_dir=self.config_dir, now=now,
                    )
                    self.assertEqual(execution.status, "submitted", execution)
                    if wait_exit == 22:
                        args = parse_fake_log(dispatch_log)[0]["argv"]
                        selector = args[args.index("--worktree") + 1]
                        verdict_path = Path(selector.split("::", 1)[1]) / orca_remote.REVIEW_VERDICT_FILE
                        verdict = dict(repo=self.REPO, base=self.base_sha, tip=tip, diff_sha256=digest, verdict="approve")
                        verdict_path.write_text(json.dumps(verdict), encoding="utf-8")
                    else:
                        with patch.dict(os.environ, {"FAKE_ORCA_STOP_UNCONFIRMED": "1"}):
                            _, (unconfirmed,), _ = self.invoke("collect", node)
                        self.assertEqual(unconfirmed["reason"], "agy_review_stop_unconfirmed")
                        self.assertFalse(any(e["type"] == "worker_release" and e.get("node") == node for e in ledger.read_events()))
                        self.assertEqual(dispatch.failed_lanes(ledger.read_events(), node, 2), set())
                        # Retrying the stop does not need another successful wait.
                        os.environ["FAKE_WAIT_RC"] = "124"
                    code, (result,), _ = self.invoke("collect", node)

                self.assertEqual((code, result["status"], result["exit_code"]), (1, "failed", wait_exit), result)
                self.assertIn(result["reason"], dispatch._REVIEW_DEAD_REASONS)
                self.assertEqual(close_log.read_text().splitlines(), [execution.dispatch_id] * (2 if wait_exit == 20 else 1))
                events = ledger.read_events()
                submit, receipt, _ = dispatch.latest_node(events, node)
                self.assertTrue(scheduler.is_confirmed_released_failed_writer(receipt, submit, [e for e in events if e.get("node") == node]))
                self.assertNotIn("report_path", receipt)
                self.assertNotIn("commit", receipt)
                self.assertFalse(Path(exec_local.verdict_path_for(self.state, execution.task_id, node, 1)).exists())
                with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node}):
                    retry = self.invoke("next")[1][0]
                self.assertEqual((retry["node"], retry["attempt"]), (node, 2))
                decision = dispatch.route_after_dispatch_failures(
                    route.route, route_node, config, snapshot, fixture.NOW, events=events,
                    fence=retry["fence"], attempt=retry["attempt"], node_id=node,
                )
                self.assertEqual(decision.get("lane_id"), "codex-local", decision)

    def test_agy_review_stale_terminal_stop_lets_retry_start_attempt_two(self):
        self.intake_plan_claim(item_ref="writer")
        ledger, _tip, _digest, _worker, now = self._prepare_agy_review_repo()
        node = "review-stale-terminal"
        review = {
            "item_ref": node, "repo": self.REPO, "acceptance": ["review passes"], "data_level": "normal",
            "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z", "kind": "review", "base_sha": self.base_sha,
            "writer_node": {"id": "writer", "type": "implement", "risk": "small", "actual_family": "xai", "mainline": "writer"},
        }
        self.handover_file.write_text(json.dumps(review), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", node)[0], 0)
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node}):
            first = self.invoke("next")[1][0]
        self.assertEqual((first["node"], first["attempt"]), (node, 1))
        close_log = self.root / f"{node}-close"
        env = {"FAKE_LOG": str(self.root / f"{node}-dispatch"), "FAKE_WAIT_RC": "20", "FAKE_WAIT_STDOUT": "",
               "FAKE_ORCA_CLOSE_LOG": str(close_log), "FAKE_TERMINAL": f"term-{node}", "FAKE_ORCA_STOP_MODE": "stale"}
        with patch.dict(os.environ, env):
            execution = remote_dispatch.execute_remote(
                dataclasses.replace(self._agy_review_record(node), fence=first["fence"]),
                placement="agy_cloud", ledger=ledger, config_dir=self.config_dir, now=now,
            )
            self.assertEqual(execution.status, "submitted", execution)
            code, (result,), _ = self.invoke("collect", node)
        self.assertEqual((code, result["status"], result["reason"]), (1, "failed", "orca_worker_stopped"), result)
        self.assertEqual(close_log.read_text().splitlines(), [execution.dispatch_id])
        events = ledger.read_events()
        self.assertFalse(any(e.get("reason") == "agy_review_stop_unconfirmed" for e in events))
        self.assertTrue(any(e["type"] == "worker_release" and e.get("node") == node and e["status"] == "stopped_and_released" for e in events))
        self.assertTrue(any(e["type"] == "release" and e.get("node") == node and e["status"] == "attempt_failed" for e in events))
        with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node}):
            retry = self.invoke("next")[1][0]
        self.assertEqual((retry["node"], retry["attempt"]), (node, 2))

    def test_agy_review_refuses_when_submit_is_missing(self):
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        doc = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        doc["remote_dispatch_by_lane"] = {
            "agy-cloud": {
                "script": str(FAKE_SCRIPT), "host": None, "worktree": str(self.repo_dir),
                "where": "cloud", "wait_timeout_s": 60,
            },
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(doc), encoding="utf-8")
        ledger = Ledger(self.state)
        execution = exec_local.ExecutionResult(
            status="submitted", submitted=True, retryable=False, slot_kept=True, lane="agy-cloud",
            node_id="rev-missing", task_id="review-task", attempt_id=1, dispatch_id="ctx_missing01",
            base_sha=self.base_sha, target_repo_key=self.REPO, node_type="review", agent="agy",
            model="gemini-2.5-pro", family="google", fence=1, branch="workro/review-task",
        )
        result = remote_dispatch.collect_remote(
            execution, ledger=ledger, placement="agy_cloud", config_dir=self.config_dir, now=1700000000,
        )
        self.assertEqual((result.outcome, result.reason), ("refused", "missing_submit"))
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("node") == "rev-missing" for ev in ledger.read_events()))

    def test_agy_review_refuses_fence_mismatch_without_receipt(self):
        ledger, tip, digest, worker, now = self._prepare_agy_review_repo()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.root / "agy.log"), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}):
            execution = self._submit_agy_review(ledger, "rev-fence", now)
            self._push_review_verdict(worker, tip, execution, digest=digest)
            mismatched = dataclasses.replace(execution, fence=(execution.fence or 1) + 1)
            result = remote_dispatch.collect_remote(
                mismatched, ledger=ledger, placement="agy_cloud", config_dir=self.config_dir, now=now,
            )
        self.assertEqual((result.outcome, result.reason), ("refused", "invalid_review_dispatch_record"))
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("node") == "rev-fence" for ev in ledger.read_events()))

    def test_agy_review_refuses_model_family_lie_and_writer_tip_mismatch(self):
        ledger, tip, digest, worker, now = self._prepare_agy_review_repo()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.root / "agy.log"), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}):
            lie = self._submit_agy_review(ledger, "rev-lie", now, model="grok-4", family="google")
            self._push_review_verdict(worker, tip, lie, digest=digest)
            code, (result,), _ = self.invoke("collect", "rev-lie")
            self.assertEqual(code, 1)
            self.assertNotEqual(result["status"], "completed")
            self.assertEqual(result["reason"], "unknown_reviewer_family")
            _, receipt, _ = dispatch.latest_node(ledger.read_events(), "rev-lie")
            self.assertEqual(receipt.get("status"), "failed")
            self.assertNotIn("report_path", receipt)
            bound = self._submit_agy_review(ledger, "rev-tip", now)
            self._push_review_verdict(worker, tip, bound, digest=digest)
            moved = dict(next(ev for ev in reversed(ledger.read_events()) if ev.get("node") == "writer" and ev.get("type") == "receipt"))
            moved["commit"] = "b" * 40
            ledger.append(moved)
            code, (result,), _ = self.invoke("collect", "rev-tip")
            self.assertEqual(code, 1)
            self.assertEqual(result["reason"], "review_tip_mismatch")
            self.assertNotEqual(result["status"], "completed")

    def test_recorded_rejection_is_not_overwritten_by_later_approve(self):
        ledger, tip, digest, worker, now = self._prepare_agy_review_repo()
        with patch.dict(os.environ, {"FAKE_LOG": str(self.root / "agy.log"), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}):
            execution = self._submit_agy_review(ledger, "rev-race", now)
            self._push_review_verdict(worker, tip, execution, decision="Reject: boundary", digest=digest)
            recorded = b'{"recorded":"reject"}\n'
            path = Path(exec_local.verdict_path_for(ledger.state_dir, execution.task_id, execution.node_id, execution.attempt_id))
            real_read = remote_dispatch._read_orca_review_verdict

            def plant_then_read(*args, **kwargs):
                raw, err = real_read(*args, **kwargs)
                if raw is not None:
                    exec_local._atomic_write_bytes(str(path), recorded)
                    ledger.append(remote_dispatch._event(
                        execution, "agy_cloud", now, "receipt", state="failed", status="failed",
                        reason="invalid_review_verdict", exit_code=1,
                    ))
                return raw, err

            with patch.object(remote_dispatch, "_read_orca_review_verdict", plant_then_read):
                result = remote_dispatch.collect_remote(
                    execution, ledger=ledger, placement="agy_cloud", config_dir=self.config_dir, now=now,
                )
        self.assertEqual(path.read_bytes(), recorded)
        self.assertEqual((result.outcome, result.reason), ("refused", "already_collected"))
        receipts = [ev for ev in ledger.read_events() if ev.get("type") == "receipt" and ev.get("node") == "rev-race"]
        self.assertEqual([ev.get("reason") for ev in receipts], ["invalid_review_verdict"])

    def _lane(self, lane_id, agent, account_lane, placement, priority):
        return {
            "id": lane_id, "agent": agent, "account_lane": account_lane, "placement": placement,
            "priority": priority, "key": "direct", "status": "live",
            "entry": "orca orchestration worker-start", "submit_point": "orca_remote_worker_start_invoked",
            "reject_codes": [17], "probe": "fixture probe",
        }

    def _submit_review(self, ledger, node, did, now, *, state):
        record = dataclasses.replace(
            self._make_record(agent="grok", model="grok-4", family="xai", node_id=node, task_id="review-task"),
            node_type="review", owned_files=(),
        )
        shows = []

        def run(argv, **kwargs):
            if argv and argv[0] == "git":
                return exec_local.default_runner(argv, **kwargs)
            shows.append(list(argv))
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            body = {"ok": True, "result": {"dispatchId": did, "state": state, "waitingOnHuman": False, "detail": "provider status 401"}}
            return exec_local.CommandResult(0, json.dumps(body), "")

        execution = remote_dispatch.execute_remote(
            record, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=run, git_runner=run, now=now,
        )
        self.assertEqual(execution.status, "submitted", execution)
        return execution, run, shows

    def test_dead_and_stopped_review_workers_fail_fast(self):
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        tip = self._push_branch_commit("workro/writer")
        ledger, now = Ledger(self.state), 1700000000.0
        writer = dict(
            node="writer", graph="writer", feature="writer", node_type="implement", attempt=1, fence=1,
            placement="remote-a", sample_ref="ctx_writer001", repo=self.REPO, sha=self.base_sha,
            branch="workro/writer", agent="codex", model="gpt-5.4", effort="high", account="acct-a1",
            family="openai", timestamp=now,
        )
        ledger.append_many([
            dict(writer, type="submit", state="submitted", status="submitted"),
            dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
        ])
        for state in ("dead", "stopped"):
            with self.subTest(state=state):
                node, did = f"review-{state}", f"ctx_review{state}"
                ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
                execution, run, shows = self._submit_review(ledger, node, did, now, state=state)
                shows.clear()
                result = remote_dispatch.collect_remote(
                    execution, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=run,
                    git_runner=lambda argv, **kw: exec_local.CommandResult(0, "", ""),
                    now=now, timeout_s=300, sleep=lambda _s: (_ for _ in ()).throw(AssertionError("must not poll")),
                    monotonic=lambda: 0.0,
                )
                self.assertEqual((result.outcome, result.reason), ("failed", f"orca_worker_{state}"))
                self.assertEqual(sum("worker-show" in argv for argv in shows), 1)
                self.assertIn("grok-remote", dispatch.failed_lanes(ledger.read_events(), node, 1, fence=1))

    def test_dead_review_worker_fails_fast_and_reroutes_through_failed_lanes(self):
        """A review worker that is already errored/dead/stopped records the lane and reroutes; it does not poll until collect_timeout."""
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        writer_branch, did, node = "workro/writer", "ctx_reviewdead", "review-dead"
        tip = self._push_branch_commit(writer_branch)
        ledger, now = Ledger(self.state), 1700000000.0
        writer = dict(
            node="writer", graph="writer", feature="writer", node_type="implement", attempt=1, fence=1,
            placement="remote-a", sample_ref="ctx_writer001", repo=self.REPO, sha=self.base_sha,
            branch=writer_branch, agent="codex", model="gpt-5.4", effort="high", account="acct-a1",
            family="openai", timestamp=now,
        )
        ledger.append_many([
            dict(writer, type="submit", state="submitted", status="submitted"),
            dict(writer, type="receipt", state="completed", status="completed", exit_code=0, commit=tip),
            {"type": "graph_accepted", "node": node, "writer_node_id": "writer"},
        ])
        record = dataclasses.replace(
            self._make_record(agent="grok", model="grok-4", family="xai", node_id=node, task_id="review-task"),
            node_type="review", owned_files=(),
        )
        shows = []

        def run(argv, **kwargs):
            if argv and argv[0] == "git":
                return exec_local.default_runner(argv, **kwargs)
            shows.append(list(argv))
            if "worker-release" in argv:
                return exec_local.CommandResult(0, "", "")
            # The provider text is a decoy. Failover must key off worker state, not this string.
            body = {"ok": True, "result": {"dispatchId": did, "state": "errored", "waitingOnHuman": False, "detail": "provider status 401"}}
            return exec_local.CommandResult(0, json.dumps(body), "")

        execution = remote_dispatch.execute_remote(
            record, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=run, git_runner=run, now=now,
        )
        self.assertEqual((execution.status, execution.lane), ("submitted", "grok-remote"), execution)
        shows.clear()

        def refuse_poll(_seconds):
            raise AssertionError("dead review worker must not keep polling")

        result = remote_dispatch.collect_remote(
            execution, ledger=ledger, placement="remote-a", config_dir=self.config_dir, runner=run,
            git_runner=lambda argv, **kw: exec_local.CommandResult(0, "", ""),
            now=now, timeout_s=300, sleep=refuse_poll, monotonic=lambda: 0.0,
        )
        self.assertEqual((result.outcome, result.reason), ("failed", "orca_worker_errored"), result)
        self.assertNotIn("401", result.reason or "")
        self.assertNotEqual(result.reason, "collect_timeout")
        self.assertEqual(sum("worker-show" in argv for argv in shows), 1)
        self.assertTrue(any("worker-release" in argv for argv in shows))
        events = ledger.read_events()
        self.assertFalse(any(ev.get("type") == "unknown_submitted" and ev.get("reason") == "collect_timeout" for ev in events))
        self.assertEqual(dispatch.failed_lanes(events, node, 2, fence=2), {"grok-remote"})

        fixture = test_route.ReviewPlacementDeliveryTest()
        route_node, config, snapshot = fixture._build_env(writer_family="openai", local_state="enough", include_local_review_lanes=False)
        for lane in config["lanes"]["lanes"]:
            if lane["id"] == "agy-cloud":
                lane["priority"] = 9
        config["lanes"]["lanes"].extend([
            self._lane("grok-remote", "grok", "grok", "remote-a", 0),
            self._lane("codex-remote", "codex", "codex", "remote-a", 0),
            self._lane("cursor-grok", "grok", "grok", "cursor_cloud", 0),
            self._lane("paid-cloud", "agy", "agy-paid", "agy_cloud", 0),
            self._lane("low-cloud", "agy", "agy-low", "agy_cloud", 0),
        ])
        config["orca_remote"] = test_orca_remote._valid_orca_dict(enabled=True, agents=["codex", "grok"])
        config["readings_map"]["lanes"]["agy-paid"] = {"group": "google", "required_windows": ["5h", "7d"]}
        config["readings_map"]["lanes"]["agy-low"] = {"group": "google", "required_windows": ["5h", "7d"]}
        config["routing"]["group_members"]["google"] = ["acct-c1", "acct-paid", "acct-low"]
        windows = {"5h": 80, "7d": 80}
        snapshot["accounts"].extend([
            {"lane": "agy-paid", "account": "acct-paid", "family": "google", "group": "google", "paid": True, "state": "enough", "windows": dict(windows), "cooldown_until": None, "reset_at": None},
            {"lane": "agy-low", "account": "acct-low", "family": "google", "group": "google", "paid": False, "state": "enough", "windows": {"5h": 90, "7d": 10}, "cooldown_until": None, "reset_at": None},
        ])
        decision = dispatch.route_after_dispatch_failures(
            route.route, route_node, config, snapshot, fixture.NOW, events=events, fence=2, attempt=2, node_id=node,
        )
        self.assertEqual((decision.get("lane_id"), decision.get("family"), decision.get("account"), decision.get("placement")), ("agy-cloud", "google", "acct-c1", "agy_cloud"), decision)
        excluded = decision.get("excluded") or []
        reasons = [item.get("reason") for item in excluded]
        self.assertIn({"cand": "grok-remote", "reason": "lane_excluded:grok-remote:dispatch_failed"}, excluded)
        self.assertTrue(any(str(reason).startswith("writer_family") for reason in reasons), excluded)
        self.assertIn("review_placement_not_deliverable", reasons)
        self.assertIn("subscription_not_exhausted", reasons)
        self.assertNotEqual(decision.get("account"), "acct-low")

        exhausted = [*events, *(
            {"type": "dispatch_failed", "status": "pre_submit_failure", "node": node, "lane": lane, "attempt": 2, "fence": 2, "reason": "lane_dead"}
            for lane in ("agy-cloud", "low-cloud")
        )]
        done = dispatch.route_after_dispatch_failures(
            route.route, route_node, config, snapshot, fixture.NOW, events=exhausted, fence=2, attempt=2, node_id=node,
        )
        self.assertFalse(done.get("placement"))
        self.assertEqual(done.get("reason"), "all_lanes_failed")

    def test_review_with_no_remaining_lane_is_needs_human_immediately(self):
        self.intake_plan_claim(item_ref="writer-1", owned_files=["src/app.py"])
        history = Ledger(self.state)
        claim = next(ev for ev in reversed(history.read_events()) if ev.get("type") == "claim" and ev.get("node") == "writer-1")
        common = {"node": "writer-1", "attempt": claim["attempt"], "fence": claim["fence"], "timestamp": 10, "placement": "local", "family": "openai", "model": "gpt-5.4", "sample_ref": "ctx_writer1", "node_type": "implement"}
        history.append_many([
            {"type": "submit", "status": "submitted", "state": "submitted", **common},
            {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "commit": self.base_sha, **common},
        ])
        review = {
            "item_ref": "rev-1", "repo": self.REPO, "acceptance": ["review passes"], "data_level": "normal",
            "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z", "kind": "review", "base_sha": self.base_sha,
            "writer_node": {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "writer-1"},
        }
        self.handover_file.write_text(json.dumps(review), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-1")[0], 0)
        nxt = self.invoke("next")[1][0]
        self.assertEqual((nxt.get("claimable"), nxt.get("node")), (True, "rev-1"), nxt)
        bound = {"node": "rev-1", "attempt": nxt["attempt"], "fence": nxt["fence"], "timestamp": 20, "lane": "local_audit", "placement": "local", "family": "anthropic", "model": "claude-sonnet-4-6", "sample_ref": "ctx_revdead", "node_type": "review"}
        history.append_many([
            {"type": "submit", "status": "submitted", "state": "submitted", **bound},
            {"type": "receipt", "status": "failed", "state": "failed", "exit_code": 1, "reason": "orca_worker_errored", **bound},
        ])
        again = self.invoke("next")[1][0]
        self.assertEqual((again.get("claimable"), again.get("node"), again.get("attempt")), (True, "rev-1", nxt["attempt"] + 1), again)
        code, rows, err = self.route_node("rev-1")
        self.assertEqual(code, 1, rows)
        self.assertEqual((rows[0].get("status"), rows[0].get("reason")), ("needs_human", "needs_human: no_eligible_review_lane"), rows)
        self.assertNotIn("collect_timeout", rows[0].get("reason", "") + err)
        _, status_rows, _ = self.invoke("status")
        self.assertTrue(status_rows[0]["nodes"]["rev-1"]["unknown_submitted"])

    def test_review_pre_submit_exhaustion_stays_non_terminal(self):
        self.intake_plan_claim(item_ref="writer-1", owned_files=["src/app.py"])
        history = Ledger(self.state)
        claim = next(ev for ev in reversed(history.read_events()) if ev.get("type") == "claim" and ev.get("node") == "writer-1")
        common = {"node": "writer-1", "attempt": claim["attempt"], "fence": claim["fence"], "timestamp": 10, "placement": "local", "family": "openai", "model": "gpt-5.4", "sample_ref": "ctx_writer1", "node_type": "implement"}
        history.append_many([
            {"type": "submit", "status": "submitted", "state": "submitted", **common},
            {"type": "receipt", "status": "completed", "state": "completed", "exit_code": 0, "commit": self.base_sha, **common},
        ])
        review = {
            "item_ref": "rev-1", "repo": self.REPO, "acceptance": ["review passes"], "data_level": "normal",
            "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z", "kind": "review", "base_sha": self.base_sha,
            "writer_node": {"id": "writer-1", "type": "implement", "risk": "small", "actual_family": "openai", "mainline": "writer-1"},
        }
        self.handover_file.write_text(json.dumps(review), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)
        self.assertEqual(self.invoke("plan", "rev-1")[0], 0)
        nxt = self.invoke("next")[1][0]
        self.assertEqual((nxt.get("claimable"), nxt.get("node")), (True, "rev-1"), nxt)
        history.append({
            "type": "dispatch_failed", "status": "pre_submit_failure", "node": "rev-1", "lane": "local_audit",
            "attempt": nxt["attempt"], "fence": nxt["fence"], "reason": "rc17",
        })
        code, rows, err = self.route_node("rev-1")
        self.assertEqual(code, 1, rows)
        self.assertEqual((rows[0].get("routed"), rows[0].get("status"), rows[0].get("reason")), (False, None, "all_lanes_failed"), rows)
        self.assertNotIn("needs_human", rows[0].get("reason", "") + err)
        self.assertFalse(any(ev.get("type") == "unknown_submitted" for ev in history.read_events()))
        _, status_rows, _ = self.invoke("status")
        self.assertFalse(status_rows[0]["nodes"]["rev-1"]["unknown_submitted"])

    def test_trusted_verdict_wrapper_checks_both_refs_and_exact_repo_binding(self):
        ledger, tip, digest, worker, now = self._prepare_agy_review_repo()
        env_base = {"FAKE_LOG": str(self.root / "agy-wrap.log"), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}
        with patch.dict(os.environ, env_base):
            # 1. Review instructions pin exact repo, base, tip, diff_sha256, and wrapper; approve collects cleanly.
            ex_ok = self._submit_agy_review(ledger, "rev-wrap-ok", now)
            spec = Path(ex_ok.spec_file).read_text(encoding="utf-8")
            self.assertIn(self.REPO, spec)
            self.assertIn(self.base_sha, spec)
            self.assertIn(tip, spec)
            self.assertIn(digest, spec)
            self.assertIn("Trusted verdict wrapper", spec)
            sub_ok = next(ev for ev in reversed(ledger.read_events()) if ev.get("node") == "rev-wrap-ok" and ev.get("type") == "submit")
            self.assertEqual(sub_ok.get("diff_sha256"), digest)
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Workro Bot", "GIT_AUTHOR_EMAIL": self.worker_email,
                "GIT_COMMITTER_NAME": "Workro Bot", "GIT_COMMITTER_EMAIL": self.worker_email,
            }

            def git_id_runner(argv, **kw):
                merged = {**(kw.get("env") or os.environ), **git_env}
                p = subprocess.run(argv, cwd=kw.get("cwd"), env=merged, capture_output=True, text=True, timeout=kw.get("timeout"))
                return p.returncode, p.stdout, p.stderr

            child_sha, push_err = orca_remote.write_and_push_review_verdict(
                worker, repo=self.REPO, expected_repo=self.REPO, base_ref=self.base_sha, tip=tip,
                diff_sha256=digest, verdict_branch=ex_ok.branch, verdict="approve", runner=git_id_runner,
            )
            self.assertIsNone(push_err)
            code, (result,), _ = self.invoke("collect", "rev-wrap-ok")
            self.assertEqual((code, result["status"], result["commit"]), (0, "completed", child_sha), result)

            # 2. Misspelled repo pushed directly stays incomplete (never invalid_review_verdict, never approve).
            ex_typo = self._submit_agy_review(ledger, "rev-wrap-typo", now)
            self.git(worker, "checkout", "--detach", tip)
            typo_doc = dict(repo=f"{self.REPO}x", base=self.base_sha, tip=tip, diff_sha256=digest, verdict="approve")
            (worker / orca_remote.REVIEW_VERDICT_FILE).write_text(json.dumps(typo_doc), encoding="utf-8")
            self.git(worker, "add", orca_remote.REVIEW_VERDICT_FILE)
            self.git(worker, "commit", "-m", "Misspelled repo verdict")
            self.git(worker, "push", "origin", f"HEAD:refs/heads/{ex_typo.branch}")
            code_typo, (res_typo,), _ = self.invoke("collect", "rev-wrap-typo")
            self.assertEqual(code_typo, 1)
            self.assertEqual(res_typo["reason"], "review_verdict_incomplete")
            self.assertNotEqual(res_typo["reason"], "invalid_review_verdict")
            self.assertNotEqual(res_typo["status"], "completed")
            _, rec_typo, _ = dispatch.latest_node(ledger.read_events(), "rev-wrap-typo")
            self.assertNotIn("report_path", rec_typo)

            # 3. Unpushed approve stays incomplete (never invalid_review_verdict, never approve).
            ex_unpushed = self._submit_agy_review(ledger, "rev-wrap-unpushed", now)
            self.git(worker, "checkout", "--detach", tip)
            (worker / orca_remote.REVIEW_VERDICT_FILE).write_text(
                json.dumps(dict(repo=self.REPO, base=self.base_sha, tip=tip, diff_sha256=digest, verdict="approve")),
                encoding="utf-8",
            )
            code_unp, (res_unp,), _ = self.invoke("collect", "rev-wrap-unpushed")
            self.assertEqual(code_unp, 1)
            self.assertNotEqual(res_unp["reason"], "invalid_review_verdict")
            self.assertNotEqual(res_unp["status"], "completed")
            _, rec_unp, _ = dispatch.latest_node(ledger.read_events(), "rev-wrap-unpushed")
            self.assertNotIn("report_path", rec_unp)

            # 4. Writer ref moved on origin before collect -> rejected via ls-remote writer ref check.
            ex_moved = self._submit_agy_review(ledger, "rev-wrap-moved", now)
            self._push_review_verdict(worker, tip, ex_moved, digest=digest)
            self.git(worker, "checkout", "--detach", tip)
            (worker / "src" / "app.py").write_text("moved = True\n", encoding="utf-8")
            self.git(worker, "add", "src/app.py")
            self.git(worker, "commit", "-m", "Writer moved tip")
            self.git(worker, "push", "origin", "HEAD:refs/heads/workro/writer")
            code_mv, (res_mv,), _ = self.invoke("collect", "rev-wrap-moved")
            self.assertEqual((code_mv, res_mv["reason"]), (1, "review_tip_mismatch"), res_mv)
            self.assertNotEqual(res_mv["status"], "completed")

    def test_review_targets_adopted_claude_branch_and_rejects_non_claude_mismatch(self):
        self.bare_remote = self.root / "origin.git"
        self.worker_email = mail_address("workro-bot", "example.invalid")
        subprocess.run(["git", "clone", "--bare", "-q", self.repo_dir, self.bare_remote], check=True)
        self._write_orca_local_exec()
        # Push stale base commit on submit branch workro/writer-c1 and actual work on adopted claude/fix-42.
        adopted_branch = "claude/fix-42"
        tip = self._push_branch_commit(adopted_branch)
        worker = self.root / "push-work-claude_fix-42"
        self.git(worker, "push", "origin", f"{self.base_sha}:refs/heads/workro/writer-c1")
        self.assertNotEqual(self.base_sha, tip)
        digest, _, err = accept.compute_diff_sha256(worker, self.base_sha, tip)
        self.assertIsNone(err)
        ledger, now, did = Ledger(self.state), 1700000000.0, "ctx_revclaude1"
        writer_sub = dict(
            type="submit", state="submitted", status="submitted",
            node="writer-claude", graph="writer-claude", feature="writer-claude",
            node_type="implement", attempt=1, fence=1, placement="claude_cloud",
            sample_ref="cs_writer1", repo=self.REPO, sha=self.base_sha,
            branch="workro/writer-c1", agent="claude", model="claude-sonnet-4-6",
            effort="high", account="acct-c1", family="anthropic", timestamp=now,
        )
        writer_rec = dict(
            writer_sub, type="receipt", state="completed", status="completed",
            exit_code=0, commit=tip, branch=adopted_branch,
        )
        self.assertEqual(exec_local._remote_writer_branch(writer_sub, writer_rec), adopted_branch)
        ledger.append_many([writer_sub, writer_rec, {"type": "graph_accepted", "node": "rev-claude", "writer_node_id": "writer-claude"}])

        def run(argv, **kwargs):
            if argv[0] == "git":
                return exec_local.default_runner(argv, **kwargs)
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {
                "dispatchId": did, "state": "succeeded", "waitingOnHuman": False,
            }}), "")

        record = dataclasses.replace(
            self._make_record(agent="grok", model="grok-4", family="xai", node_id="rev-claude", task_id="review-task"),
            node_type="review", owned_files=(),
        )
        ex = remote_dispatch.execute_remote(
            record, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=run, git_runner=run, now=now,
        )
        self.assertEqual(ex.status, "submitted", ex)
        spec_text = Path(ex.spec_file).read_text(encoding="utf-8")
        self.assertIn(f"refs/heads/{adopted_branch}", spec_text)
        self.assertNotIn("refs/heads/workro/writer-c1", spec_text)
        self.assertIn(digest, spec_text)

        self._push_review_verdict(worker, tip, ex, digest=digest)
        code, (res,), _ = self.invoke("collect", "rev-claude", runner=run)
        self.assertEqual((code, res["status"], res["reason"]), (0, "completed", "pushed"), res)

        # If the adopted claude/* branch vanishes while stale submit branch still exists, fail closed (never review stale ref).
        self.git(worker, "push", "origin", "--delete", adopted_branch)
        ledger.append({"type": "graph_accepted", "node": "rev-claude-gone", "writer_node_id": "writer-claude"})
        rec_gone = dataclasses.replace(record, node_id="rev-claude-gone")
        ex_gone = remote_dispatch.execute_remote(
            rec_gone, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=run, git_runner=run, now=now,
        )
        self.assertEqual((ex_gone.status, ex_gone.reason), ("before_submit_point", "remote_writer_revision_unavailable"))

        # Non-claude_cloud branch mismatch fails closed with writer_branch_mismatch.
        bad_sub = dict(writer_sub, node="writer-bad", placement="remote-a", branch="workro/locked")
        bad_rec = dict(bad_sub, type="receipt", state="completed", status="completed", exit_code=0, commit=tip, branch="workro/other")
        self.assertIsNone(exec_local._remote_writer_branch(bad_sub, bad_rec))
        ledger.append_many([bad_sub, bad_rec, {"type": "graph_accepted", "node": "rev-bad-br", "writer_node_id": "writer-bad"}])
        rec_bad = dataclasses.replace(record, node_id="rev-bad-br")
        ex_bad = remote_dispatch.execute_remote(
            rec_bad, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=run, git_runner=run, now=now,
        )
        self.assertEqual((ex_bad.status, ex_bad.reason), ("before_submit_point", "writer_branch_mismatch"))

    def test_review_target_ls_remote_error_fails_closed_distinctly(self):
        ledger, tip, _, _, now = self._prepare_agy_review_repo()
        ledger.append({"type": "graph_accepted", "node": "rev-ls-err", "writer_node_id": "writer"})
        record = dataclasses.replace(
            self._make_record(agent="grok", model="grok-4", family="xai", node_id="rev-ls-err", task_id="review-task"),
            node_type="review", owned_files=(),
        )
        ex = remote_dispatch.execute_remote(
            record, placement="remote-a", ledger=ledger, config_dir=self.config_dir,
            runner=lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_r1"}}), ""),
            git_runner=lambda argv, **kw: exec_local.CommandResult(128, "", "fatal: Authentication failed"),
            now=now,
        )
        self.assertEqual((ex.status, ex.reason), ("before_submit_point", "ls_remote_failed"))

    def test_agy_review_failed_validation_reaps_clean_pushed_worktree_and_keeps_dirty(self):
        ledger, tip, digest, _, now = self._prepare_agy_review_repo()

        def push_typo_from_child(child_path: Path, branch: str) -> None:
            self.git(child_path, "config", "user.name", "Workro Bot")
            self.git(child_path, "config", "user.email", self.worker_email)
            self.git(child_path, "fetch", "-q", str(self.bare_remote), "refs/heads/workro/writer")
            self.git(child_path, "checkout", "--detach", "-q", tip)
            typo_doc = dict(repo=f"{self.REPO}x", base=self.base_sha, tip=tip, diff_sha256=digest, verdict="approve")
            (child_path / orca_remote.REVIEW_VERDICT_FILE).write_text(json.dumps(typo_doc), encoding="utf-8")
            self.git(child_path, "add", orca_remote.REVIEW_VERDICT_FILE)
            self.git(child_path, "commit", "-qm", "Misspelled repo verdict")
            self.git(child_path, "push", "-q", str(self.bare_remote), f"HEAD:refs/heads/{branch}")

        # 1. Clean, already-pushed worktree whose verdict validation fails is still reaped.
        clean_log = self.root / "agy-clean-fail.log"
        clean_rm = self.root / "agy-clean-fail-rm.log"
        env_clean = {
            "FAKE_LOG": str(clean_log), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0",
            "FAKE_ORCA_WORKTREE_RM_LOG": str(clean_rm),
        }
        with patch.dict(os.environ, env_clean):
            ex_clean = self._submit_agy_review(ledger, "rev-clean-fail", now)
            args_clean = parse_fake_log(clean_log)[0]["argv"]
            sel_clean = args_clean[args_clean.index("--worktree") + 1]
            wt_clean = Path(sel_clean.split("::", 1)[1])
            push_typo_from_child(wt_clean, ex_clean.branch)
            self.assertEqual(self.git(wt_clean, "status", "--porcelain"), "")
            code, (res,), _ = self.invoke("collect", "rev-clean-fail")
        self.assertEqual((code, res["status"], res["reason"]), (1, "failed", "review_verdict_incomplete"), res)
        self.assertFalse(wt_clean.exists(), "clean pushed remote worktree should be reaped even when verdict validation fails")
        self.assertIn(sel_clean, clean_rm.read_text(encoding="utf-8").splitlines())

        # 2. Dirty worktree (untracked file) with the same failed verdict validation stays kept and reported.
        dirty_log = self.root / "agy-dirty-fail.log"
        dirty_rm = self.root / "agy-dirty-fail-rm.log"
        env_dirty = {
            "FAKE_LOG": str(dirty_log), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0",
            "FAKE_ORCA_WORKTREE_RM_LOG": str(dirty_rm),
        }
        with patch.dict(os.environ, env_dirty):
            ex_dirty = self._submit_agy_review(ledger, "rev-dirty-fail", now)
            args_dirty = parse_fake_log(dirty_log)[0]["argv"]
            sel_dirty = args_dirty[args_dirty.index("--worktree") + 1]
            wt_dirty = Path(sel_dirty.split("::", 1)[1])
            push_typo_from_child(wt_dirty, ex_dirty.branch)
            (wt_dirty / "notes.tmp").write_text("dirty\n", encoding="utf-8")
            code_d, (res_d,), _ = self.invoke("collect", "rev-dirty-fail")
        self.assertEqual((code_d, res_d["status"], res_d["reason"]), (1, "failed", "review_verdict_incomplete"), res_d)
        self.assertTrue(wt_dirty.is_dir())
        self.assertFalse(dirty_rm.exists())
        _, rec_d = remote_dispatch._load_remote_worktree_record(ledger.state_dir, ex_dirty.task_id, "rev-dirty-fail", 1)
        self.assertEqual((rec_d["status"], rec_d["reason"]), ("kept_dirty", "uncommitted_changes"))
