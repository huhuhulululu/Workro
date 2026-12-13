import json
import unittest

from tests.cli_harness import CliFlowMixin


class LocalBaseTests(CliFlowMixin, unittest.TestCase):
    def test_missing_origin_base_does_not_launch_or_change_refs(self):
        remote = self.root / "upstream.git"
        self.git(self.root, "clone", "--bare", str(self.repo_dir), str(remote))
        config = self.config_dir / "local-exec.json"
        doc = json.loads(config.read_text())
        doc["repo_push_urls"][self.REPO] = remote.as_uri()
        config.write_text(json.dumps(doc))
        self.intake_plan_claim()
        self.assertEqual(self.route_node()[0], 0)
        runner, calls = self.make_runner()
        before = self.ledger_bytes(), self.git(self.repo_dir, "show-ref")
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), "--base-sha", "b" * 40, runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "base_commit_not_found"))
        self.assertEqual((self.ledger_bytes(), self.git(self.repo_dir, "show-ref")), before)
        self.assertFalse(any("worker-start" in call[0] for call in calls))
