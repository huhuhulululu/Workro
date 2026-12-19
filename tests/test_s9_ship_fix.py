"""Exercise remote review capture, merge retries and the read-only merge checks."""

import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests import test_accept_remote_guard, test_s9_ship_gaps
from tests.test_ship import BASE, CHANGE, DIFF, DIGEST, HEAD, MAIN, REPO, ROOT, TREE
from workro import accept
from workro.ledger import Ledger


MERGE_PR = ROOT / "scripts/ops/merge-pr.sh"


class ShipFix(unittest.TestCase):
    def setUp(self):
        # Share the synthetic PR-open and ship CLI fixtures, including their realpath workspace.
        self.remote = test_s9_ship_gaps.ShipGaps()
        self.addCleanup(self.remote.doCleanups)
        self.remote.setUp()
        self.cli = self.remote.cli
        self.root = self.cli.root
        self.denylist = self.root / "denylist.txt"
        self.denylist.write_text("", encoding="utf-8")
        self.install_commands()
        self.system_path = os.environ["PATH"]
        environment = patch.dict(os.environ, WORKRO_CONFIG_DIR=str(self.root),
                                 PATH=str(self.root) + os.pathsep + self.system_path)
        environment.start()
        self.addCleanup(environment.stop)
        self.run_process = subprocess.run
        self.stub = self.cli.fake_run
        self.cli.fake_run = self.fake_run
        self.merge_fails = False

    def install_commands(self):
        # The real pre-check script runs in a child process with its own gh and git.
        pr = dict(number=7, state="open", merged=False, head=dict(sha=HEAD),
                  base=dict(ref="main", repo=dict(full_name=REPO)))
        gh = self.root / "gh"
        gh.write_text(f'''#!/usr/bin/env python3
import json
from pathlib import Path
import sys

args = sys.argv[1:]
if args[:2] == ["api", "repos/{REPO}/pulls/7"]:
    print(json.dumps({pr!r}))
elif args[:2] == ["api", "graphql"] and any("reviewThreads(" in arg for arg in args):
    resolved = not Path(__file__).with_name("unresolved").exists()
    threads = dict(totalCount=1, nodes=[dict(isResolved=resolved)])
    print(json.dumps(dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=threads))))))
else:
    sys.exit(2)
''', encoding="utf-8")
        git = self.root / "git"
        git.write_text(f'''#!/usr/bin/env python3
import sys

args = sys.argv[3:]
if args == ["rev-list", "--reverse", "{MAIN}..{HEAD}"]:
    print("{HEAD}")
elif args == ["log", "-1", "--format=%B", "{HEAD}"]:
    print("Sample change")
elif args == ["-c", "core.quotepath=off", "ls-tree", "-r", "-z", "{TREE}"]:
    sys.stdout.buffer.write(b"100644 blob {BASE}\\t{CHANGE}\\0")
elif args == ["cat-file", "-p", "{BASE}"]:
    sys.stdout.buffer.write(b"surrounding content\\n" + {DIFF!r})
else:
    sys.exit(2)
''', encoding="utf-8")
        for executable in (gh, git):
            executable.chmod(0o700)

    def fake_run(self, argv, **kwargs):
        if "--pre-check-only" in argv:
            return self.run_process(argv, **kwargs)
        result = self.stub(argv, **kwargs)
        if self.merge_fails and "--run" in argv:
            result.returncode = 9
        return result

    def phase(self):
        journal, = self.cli.state.rglob(f"ship-{HEAD}.json")
        return json.loads(journal.read_text(encoding="utf-8"))["phase"]

    def test_s1_small_remote_review_ships(self):
        opened = self.remote.open_remote(risk="small")
        self.assertTrue(opened.ok, opened)
        ledger = self.remote.ledger
        store = Path(ledger.state_dir) / "evidence"
        self.assertEqual(len(list((store / "accepted_reviews").glob("*.json"))), 1)
        self.assertEqual(len(list((store / "audits").glob("*.json"))), 1)
        record, error, _ = accept._load_accepted_review_record(ledger, "review")
        self.assertIsNone(error)
        audit, digest, error, _ = accept._load_trusted_audit_record(ledger, "review")
        self.assertIsNone(error)
        for doc in (record, audit):
            self.assertEqual((doc["repo"], doc["base"], doc["tip"], doc["diff_sha256"]), (REPO, BASE, HEAD, DIGEST))
        self.assertEqual(record["audit_sha256"], digest)
        review, pr = ledger.read_events()[-2:]
        self.assertEqual((review["type"], review["risk"], review["family"], pr["type"]),
                         ("accept", "small", record["served_family"], "pr_opened"))
        self.assertEqual(self.cli.task["verdicts"], ["review.json"])
        self.assertEqual(self.cli.success(check_only=True), "would_merge\n")

    def test_s2_failed_merge_retries_from_comment(self):
        self.merge_fails = True
        self.cli.merge_result = "failed"
        self.cli.refuse("merge_failed")
        self.assertEqual(self.phase(), "commented")
        self.merge_fails = False
        self.cli.merge_result = "merged"
        self.cli.success()
        self.assertEqual(self.phase(), "complete")
        self.assertEqual(len(self.cli.merges), 2)
        self.assertEqual(len(self.cli.dispatches), 1)
        self.assertEqual(len(self.cli.comments), 1)

    def test_s3_unresolved_threads_before_dispatch(self):
        (self.root / "unresolved").touch()
        for check_only in (True, False):
            result = self.cli.invoke(check_only=check_only)
            self.assertIn("unresolved_threads", result.stderr)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
        self.assertEqual(self.cli.dispatches, [])
        self.assertEqual(self.cli.comments, [])
        self.assertEqual(self.cli.merges, [])

    def test_s4_denylist_refusal_only_identifies_file(self):
        self.denylist.write_text("patch\n", encoding="utf-8")
        result = subprocess.run([MERGE_PR, "7", HEAD, "--pre-check-only", MAIN, TREE],
                                env=dict(os.environ, WORKRO_OPS_ENGINE=str(self.cli.engine), WORKRO_OPS_REPO=REPO),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 9)
        report = json.dumps(dict(reason="denylist_hit", paths=[CHANGE])) + "\n"
        self.assertEqual((result.stdout, result.stderr), (report, ""))
        for check_only in (True, False):
            result = self.cli.invoke(check_only=check_only)
            self.assertEqual(result.returncode, 1)
            self.assertEqual((result.stdout, result.stderr), ("", f"workro-ship: denylist_hit {CHANGE}\n"))
        self.assertEqual(self.cli.dispatches, [])
        self.assertEqual(self.cli.comments, [])
        self.assertEqual(self.cli.merges, [])

    def test_s5_failed_merge_already_merged(self):
        self.merge_fails = True
        self.cli.refuse("merge_failed")
        self.assertEqual(self.phase(), "merging")
        self.assertEqual(self.cli.success(check_only=True), "already_merged\n")
        self.cli.success()
        self.assertEqual(self.phase(), "complete")
        self.assertEqual(len(self.cli.merges), 1)

    def test_s6_high_remote_requires_two_non_writer_families(self):
        with patch.dict(os.environ, PATH=self.system_path):
            harness = test_accept_remote_guard.OpenRemotePRTests()
            self.addCleanup(harness.doCleanups)
            harness.setUp()
            for case, models, options, reason in test_accept_remote_guard._HIGH_RISK_CASES:
                if case in ("one", "duplicate", "writer", "distinct"):
                    with self.subTest(case=case):
                        self.check_high_remote(harness, case, models, options, reason)

    def check_high_remote(self, harness, case, models, options, reason):
        harness.ledger = Ledger(str(harness.root / case))
        writer, repo = "writer", "owner/demo-repo"
        info = harness.info
        test_accept_remote_guard._high_risk_evidence(harness.ledger, writer, info, models, **options)
        decision = accept._remote_decision("ok", base_sha=info["base"], tip_sha=info["tip"],
                                           diff_sha256=info["diff_sha"], changed_files=1)
        self.assertIsNotNone(accept.record_remote_accept_decision(
            harness.ledger, node=writer, repo=repo, attempt=1, fence=1, result=decision, timestamp=2))
        opened = accept.open_remote_pr(
            ledger=harness.ledger, node=writer, repo=repo, branch=info["branch"], base_branch="main",
            base_sha=info["base"], tip_sha=info["tip"], title="Sample", body_file=harness.body,
            push_url=info["bare_url"], runner=harness._runner(info["tip"]), now=3)
        self.assertEqual((opened.ok, opened.reason), (reason is None, reason))
        events = harness.ledger.read_events()
        self.assertEqual(sum(event["type"] == "pr_opened" for event in events), int(reason is None))
