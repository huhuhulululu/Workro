import dataclasses
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests import test_orca_remote, test_remote_dispatch, test_route
from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import mail_address
from tests.test_remote_dispatch import FAKE_SCRIPT
from workro import accept, dispatch, exec_local, orca_remote, remote_dispatch, route
from workro.ledger import Ledger


class RemoteReviewTest(CliFlowMixin, unittest.TestCase):
    _write_orca_local_exec = test_remote_dispatch.RemoteAOrcaDispatchTests._write_orca_local_exec
    _set_repo_policy = test_remote_dispatch.RemoteAOrcaDispatchTests._set_repo_policy
    _make_record = test_remote_dispatch.RemoteAOrcaDispatchTests._make_record
    _push_branch_commit = test_remote_dispatch.RemoteAOrcaDispatchTests._push_branch_commit

    def test_routing_prefers_only_configured_cross_family_remote_reviews(self):
        fixture = test_route.ReviewPlacementDeliveryTest()
        node, config, snapshot = fixture._build_env(local_state="enough")
        for lane in list(config["lanes"]["lanes"]):
            if lane["placement"] == "local" and lane["agent"] in ("grok", "codex"):
                config["lanes"]["lanes"].append(dict(lane, id=f"{lane['agent']}-remote", placement="remote-a", priority=99))
        for enabled, agents, level, placement, family in (
            (True, ["codex", "grok"], "normal", "remote-a", "xai"),
            (True, ["codex"], "normal", "agy_cloud", "google"),
            (False, ["grok"], "normal", "agy_cloud", "google"),
            (True, ["grok"], "phi", "local", "xai"),
        ):
            with self.subTest(enabled=enabled, agents=agents, level=level):
                config["orca_remote"] = test_orca_remote._valid_orca_dict(enabled=enabled, agents=agents)
                decision = route.route(dict(node, data_level=level), config, snapshot, fixture.NOW)
                self.assertEqual((decision["placement"], decision["family"]), (placement, family), decision)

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
            ("absent", digest, "approve", False, "remote_commit_not_found"),
        )
        log = self.root / "agy-review.log"
        with patch.dict(os.environ, {"FAKE_LOG": str(log), "FAKE_WAIT_STDOUT": "", "FAKE_WAIT_RC": "0"}):
            for name, verdict_digest, decision, same_family, expected in cases:
                with self.subTest(name=name):
                    node = f"rev-{name}"
                    ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
                    record = dataclasses.replace(
                        self._make_record(
                            agent="agy", model="gemini-2.5-pro",
                            family="xai" if same_family else "google",
                            node_id=node, task_id="review-task",
                        ),
                        node_type="review", owned_files=(), lane="agy-cloud",
                    )
                    execution = remote_dispatch.execute_remote(
                        record, placement="agy_cloud", ledger=ledger,
                        config_dir=self.config_dir, now=now,
                    )
                    branch = f"workro/rev-{node}"
                    self.assertEqual((execution.status, execution.branch), ("submitted", branch), execution)
                    spec = Path(execution.spec_file).read_text(encoding="utf-8")
                    self.assertIn(orca_remote.REVIEW_VERDICT_FILE, spec)
                    self.assertIn("exactly five JSON keys", spec)
                    self.assertIn(f"git push origin HEAD:refs/heads/{branch}", spec)
                    self.assertIn(f"--task\nrev-{node}\n", log.read_text(encoding="utf-8").replace("ARG=", ""))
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
