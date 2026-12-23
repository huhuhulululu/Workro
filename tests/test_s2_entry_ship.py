import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from workro import entry, entry_ship, notify
from workro.accept_policy import HIGH_RISK_REVIEW_ROLES
from workro.deploy_hosts import checked_answer
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = entry.GO_REPOS[0], "b" * 40, "c" * 40, "d" * 40, "e" * 40


def pull(merge=None, *, head=HEAD, closed=False):
    return {"head": {"sha": head}, "state": "closed" if closed or merge else "open",
            "merged": bool(merge), "merge_commit_sha": merge}


class EntryShipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(os.path.realpath(temp.name))
        config = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.run_dir / "config")})
        config.start()
        self.addCleanup(config.stop)
        self.engine = self.run_dir / "engine"
        self.ledger = Ledger(str(self.engine))
        spec = self.run_dir / "spec.json"
        spec.write_text(json.dumps({"allowed_files": ["src/a", "src/b"]}), encoding="utf-8")
        self.child = dict(task="a", child_run="c1", spec=str(spec), pr=7, base_sha=BASE, head=HEAD, risk="normal")
        self.journal = dict(repo=REPO, state_dir=str(self.engine), children=[self.child], deferred=[],
                            merges={}, hosts=[], origin=None)
        self.deps = Mock()
        self.deps.pull.return_value = pull()
        self.deps.request_signature.return_value = {"state": "signed"}
        self.deps.ship.return_value = (0, "")
        self.deps.deploy.return_value = "ok"
        self.deps.resume_command.return_value = "workro resume --run r1"
        self.deps.deploy_command.side_effect = lambda commit: f"deploy {commit}"
        self.deps.notify.side_effect = lambda directory, fields, *_: notify.write_report(directory, fields)

    def review(self, node="c1-rev", *, repo=REPO, head=HEAD, attempt=1, accepted=True):
        path = f"{node}-{attempt}.json"
        (self.engine / path).write_text("{}", encoding="utf-8")
        row = dict(node=node, node_type="review", repo=repo, attempt=attempt, fence=attempt)
        self.ledger.append_many([dict(row, type="submit", status="submitted"),
                                 dict(row, type="receipt", status="completed", exit_code=0, report_path=path)])
        if accepted:
            self.ledger.append(dict(row, type="accept", status="accepted", commit=BASE, sha=head))
        return path

    def phase(self, status, reason):
        count = self.deps.notify.call_count
        deferred = list(self.journal["deferred"])
        result = entry_ship.run(self.run_dir, self.journal, deps=self.deps)
        self.assertEqual(set(result), {"phase", "status", "reason", "next_command", "updates"})
        self.assertEqual((result["phase"], result["status"], result["reason"]), ("ship", status, reason))
        self.assertEqual(set(result["updates"]), {"merges", "hosts"})
        self.assertEqual(self.deps.notify.call_count, count + 1)
        directory, fields, origin, kind = self.deps.notify.call_args.args
        self.assertEqual((directory, origin, kind, fields["reason"]), (self.run_dir, None, "status", reason))
        self.assertEqual(fields["state"], "succeeded" if status == "done" else status)
        self.assertEqual(self.journal["deferred"], deferred)
        return result

    def test_signature_resume_exact_args_and_merge_recovery(self):
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        self.assertEqual(self.phase("waiting", "awaiting_signature")["next_command"], "workro resume --run r1")
        self.deps.ship.assert_not_called()
        self.review(accepted=False)
        verdict = self.review(attempt=2)
        self.deps.pull.side_effect = [pull(), InterruptedError(), pull(MERGE)]
        with self.assertRaises(InterruptedError):  # Process lost after ship merged, before the phase could return.
            entry_ship.run(self.run_dir, self.journal, deps=self.deps)
        result = self.phase("done", "ok")
        self.assertEqual(result["updates"]["merges"], {"7": MERGE})
        self.deps.ship.assert_called_once_with(["--repo", REPO, "--pr", "7", "--head", HEAD,
            "--base-sha", BASE, "--risk", "normal", "--engine-state-dir", str(self.engine),
            "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", verdict])
        self.assertEqual(self.deps.request_signature.call_args_list, [call(REPO, 7, HEAD, "normal")] * 2)
        self.deps.deploy.assert_called_once()

    def test_ship_failure_reconciles_remote_result(self):
        self.review()
        self.deps.ship.return_value = (1, "notice\nworkro-ship: gate_failed\n")
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(MERGE)]
        self.phase("refused", "ship_refused: workro-ship: gate_failed")
        self.assertIn("workro-ship: gate_failed", (self.run_dir / "report.md").read_text())
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.phase("done", "ok")["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.deps.ship.call_count, 2)

    def test_closed_and_moved_pr(self):
        self.journal["merges"] = {"7": MERGE}
        for pr, reason in [(pull(closed=True), "pr_not_open"), (pull(MERGE, head=LAST), "head_moved")]:
            self.deps.pull.return_value = pr
            self.phase("refused", reason)
        self.deps.request_signature.assert_not_called()
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_signature_refusals(self):
        for state in ("rejected", "signature_request_unverified"):
            self.deps.request_signature.return_value = {"state": state}
            self.phase("refused", state)
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_review_selection(self):
        self.child["risk"] = "high"
        self.review("c2-rev")
        self.review("c1-rev-verdict-retry", repo="org/other")
        self.review("c1-rev-attempt-3", head=LAST)
        self.review()
        self.review(attempt=2, accepted=False)
        for role in HIGH_RISK_REVIEW_ROLES[:2]:
            self.review(f"c1-rev-{role}")
        self.phase("refused", "missing_verdict_file")
        self.deps.ship.assert_not_called()

    def test_second_child_controls_deployment(self):
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        self.review("c2-rev")
        self.deps.pull.side_effect = [pull(MERGE), pull(), pull(MERGE), pull(), pull(), pull(MERGE), pull(LAST)]
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        self.assertEqual(self.phase("waiting", "awaiting_signature")["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.phase("refused", "missing_merge")["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.phase("done", "ok")["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, LAST))

    def test_deploy_results_and_notify_failure(self):
        self.deps.pull.return_value = pull(MERGE)
        self.deps.deploy.return_value = "stops_at_merge"
        self.assertEqual(self.phase("waiting", "deploy_by_hand")["next_command"], f"deploy {MERGE}")
        answer = checked_answer(MERGE, 1, "")

        def refuse(repo, commit, record):
            record("target", answer)
            return answer["reason"]

        self.deps.deploy.side_effect = refuse
        self.assertEqual(self.phase("refused", "host_unconfirmed")["updates"]["hosts"], [dict(name="target", **answer)])
        self.assertIn("release_hash=unknown", (self.run_dir / "report.md").read_text())
        success = dict(answer, ok=True, reason="ok", drift=False, pointer=MERGE,
                       start_check_enforced=True, release_sha256="a" * 64)

        def deploy(repo, commit, record):
            record("target", success)
            return "ok"

        self.deps.deploy.side_effect = deploy
        self.deps.notify.side_effect = RuntimeError("notify down")
        self.phase("done", "ok")
        count = self.deps.deploy.call_count
        self.assertEqual(self.phase("done", "ok")["updates"]["hosts"], [dict(name="target", **success)])
        self.assertEqual(self.deps.deploy.call_count, count)

    def test_interrupted_deployment_requires_reconciliation(self):
        self.deps.pull.return_value = pull(MERGE)
        self.deps.deploy.side_effect = OSError("reply lost")
        self.phase("refused", "deploy_unconfirmed")
        self.phase("refused", "deploy_unconfirmed")
        self.deps.deploy.assert_called_once()

    def test_deferred_skips_deploy_and_refused_child_keeps_resume(self):
        self.journal["deferred"] = ["later"]
        self.deps.pull.return_value = pull(MERGE)
        res = self.phase("done", "wave_merged")
        self.assertEqual(res["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()
        self.deps.deploy_command.assert_not_called()

        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        for side_effect, expected in (
            ([pull(MERGE), pull(closed=True)], "pr_not_open"),
            ([pull(MERGE), pull()], "missing_verdict_file"),
        ):
            self.deps.pull.side_effect = side_effect
            refused = self.phase("refused", expected)
            self.assertEqual(refused["next_command"], "workro resume --run r1")
            self.assertEqual(refused["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()

    def test_wave_child_engine_state_dir_and_old_journal_fallback(self):
        # Acceptance K: ship reads wave-2 child verdicts from its engine_state_dir; child without it falls back to journal state_dir.
        engine_w2 = self.run_dir / "engine-w2"
        engine_w2.mkdir(mode=0o700)
        ledger_w2 = Ledger(str(engine_w2))
        v1 = self.review("c1-rev")
        v2 = "c2-rev-1.json"
        (engine_w2 / v2).write_text("{}", encoding="utf-8")
        row2 = dict(node="c2-rev", node_type="review", repo=REPO, attempt=1, fence=1)
        ledger_w2.append_many([dict(row2, type="submit", status="submitted"),
                               dict(row2, type="receipt", status="completed", exit_code=0, report_path=v2),
                               dict(row2, type="accept", status="accepted", commit=BASE, sha=HEAD)])
        child2 = dict(self.child, child_run="c2", task="b", pr=8, engine_state_dir=str(engine_w2))
        self.journal["children"] = [self.child, child2]
        self.deps.pull.side_effect = [pull(), pull(MERGE), pull(), pull(LAST)]
        result = self.phase("done", "ok")
        self.assertEqual(result["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.assertEqual(self.deps.ship.call_args_list, [
            call(["--repo", REPO, "--pr", "7", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                  "--engine-state-dir", str(self.engine), "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", v1]),
            call(["--repo", REPO, "--pr", "8", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                  "--engine-state-dir", str(engine_w2), "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", v2]),
        ])
        # Negative check: child2 pointing to an empty directory does not pick up verdicts from self.engine.
        empty_w3 = self.run_dir / "engine-w3"
        empty_w3.mkdir(mode=0o700)
        self.journal["children"] = [dict(self.child, engine_state_dir=str(empty_w3))]
        self.deps.pull.side_effect = None
        self.deps.pull.return_value = pull()
        self.phase("refused", "missing_verdict_file")
