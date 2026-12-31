"""Remote review evidence, read-only merge checks and merge refusal recovery."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import unittest

from tests import test_s9_ship_gaps
from tests._helpers_accept_remote import _high_risk_evidence
from tests._helpers_ship import BASE, CHANGE, DIGEST, HEAD, MAIN, OTHER, OUTSIDE, REPO, ROOT, TREE
from workro import accept
from workro.ledger import Ledger


class ShipFix(unittest.TestCase):
    def setUp(self):
        self.remote = test_s9_ship_gaps.ShipGaps()
        self.addCleanup(self.remote.doCleanups)
        self.remote.setUp()
        self.cli = self.remote.cli
        self.prechecks = []
        self.merge_exit = 0
        self.after_merge = None
        self.fake_run = self.cli.fake_run
        self.run_process = subprocess.run
        self.cli.fake_run = self.run_with_merge_script

    def run_with_merge_script(self, argv, **kwargs):
        if Path(argv[0]) == ROOT / "scripts/ops/merge-pr.sh" and "--pre-check-only" in argv:
            env = kwargs["env"]
            env["PATH"] = str(self.cli.root) + os.pathsep + env["PATH"]
            env["WORKRO_CONFIG_DIR"] = str(self.cli.root)
            result = self.run_process(argv, **kwargs)
            self.prechecks.append(result)
            return result
        result = self.fake_run(argv, **kwargs)
        if Path(argv[0]) == ROOT / "scripts/ops/merge-pr.sh":
            result.returncode = self.merge_exit
            if self.after_merge:
                self.after_merge()
        return result

    def install_stubs(self, *, resolved=True, content="synthetic text", git_path=CHANGE, batch=None):
        root = self.cli.root
        pr = self.cli.gh(["api", f"repos/{REPO}/pulls/7"], None)
        threads = dict(totalCount=1, nodes=[dict(isResolved=resolved)])
        response = dict(data=dict(repository=dict(pullRequest=dict(reviewThreads=threads))))
        (root / "pr.json").write_text(json.dumps(pr), encoding="utf-8")
        (root / "threads.json").write_text(json.dumps(response), encoding="utf-8")
        if batch is None:
            batch = f"{BASE} blob {len(content.encode('utf-8'))}\n{content}\n"
        (root / "batch").write_text(batch, encoding="utf-8")
        (root / "denylist.txt").write_text("synthetic-marker\n", encoding="utf-8")
        gh = root / "gh"
        gh.write_text(f"""#!/bin/sh
case "$*" in
    "api repos/{REPO}/pulls/7 "*) cat "$WORKRO_CONFIG_DIR/pr.json" ;;
    "api graphql "*reviewThreads*) cat "$WORKRO_CONFIG_DIR/threads.json" ;;
    *) exit 1 ;;
esac
""", encoding="utf-8")
        gh.chmod(0o700)
        if hasattr(self.cli, "real_git_run"):
            return
        git = root / "git"
        git.write_text(f"""#!/bin/sh
case "$*" in
    *"merge-tree --write-tree {MAIN} {HEAD}") echo {TREE} ;;
    *"rev-list --reverse {MAIN}..{HEAD}") echo {HEAD} ;;
    *"log -1 --format=%B {HEAD}") echo sample ;;
    *"ls-tree -r -z {TREE}") printf '100644 blob {BASE}\\t%s\\0' {shlex.quote(git_path)} ;;
    *"cat-file --batch")
        python3 -I -B -c 'import sys; sys.exit(sys.stdin.buffer.read().rstrip(b"\\n") != b"{BASE}")' || exit 1
        cat "$WORKRO_CONFIG_DIR/batch" ;;
    *) exit 1 ;;
esac
""", encoding="utf-8")
        git.chmod(0o700)

    def phase(self):
        path, = self.cli.state.rglob(f"ship-{HEAD}.json")
        return json.loads(path.read_text(encoding="utf-8"))["phase"]

    def test_s1_small_remote_review_ships(self):
        self.install_stubs()
        opened = self.remote.open_remote(risk="small")
        self.assertTrue(opened.ok, opened.reason)
        ledger = self.remote.ledger
        store = Path(ledger.state_dir) / "evidence"
        self.assertEqual(len(list((store / "accepted_reviews").glob("*.json"))), 1)
        self.assertEqual(len(list((store / "audits").glob("*.json"))), 1)
        review, error, _ = accept._load_accepted_review_record(ledger, "review")
        self.assertIsNone(error)
        audit, digest, error, _ = accept._load_trusted_audit_record(ledger, "review")
        self.assertIsNone(error)
        for doc in (review, audit):
            self.assertEqual((doc["repo"], doc["base"], doc["tip"], doc["diff_sha256"]), (REPO, BASE, HEAD, DIGEST))
        self.assertEqual(review["audit_sha256"], digest)
        self.assertEqual(len(self.cli.task["verdicts"]), 1)
        self.assertEqual(self.cli.success(check_only=True), "would_merge\n")

    def test_s2_open_head_retries_from_commented(self):
        self.install_stubs()
        self.cli.merge_result = "open"
        self.cli.merge_output = b"merge-pr: cannot read review threads\n"
        self.merge_exit = 9
        self.cli.refuse("merge_failed")
        self.assertEqual(self.phase(), "commented")
        self.cli.merge_result = "merged"
        self.merge_exit = 0
        self.cli.success()
        self.assertEqual(self.phase(), "complete")
        self.assertEqual(len(self.cli.merges), 2)
        self.assertEqual(len(self.cli.dispatches), 1)
        self.assertEqual(len(self.cli.comments), 1)

    def test_s3_unresolved_threads_stop_dispatch(self):
        self.install_stubs(resolved=False)
        check = self.cli.invoke(check_only=True)
        self.assertIn("unresolved_threads", check.stderr)
        self.assertEqual((check.returncode, check.stdout), (1, ""))
        self.assertEqual(self.prechecks[-1].stderr, b"")
        result = self.cli.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn("unresolved_threads", result.stderr)
        self.assertEqual(self.cli.dispatches, [])
        self.assertEqual(self.cli.comments, [])
        self.assertEqual(self.cli.merges, [])

    def _non_notice_stderr(self, stderr: str) -> str:
        lines = [
            line for line in stderr.splitlines()
            if not (line.startswith("workro-ship: ") and " absent: " in line)
        ]
        return ("\n".join(lines) + "\n") if lines else ""

    def test_s4_denylist_reports_only_reason_and_path(self):
        self.install_stubs(content="first line\nmatch synthetic-marker here\nlast line\n")
        for check_only in (True, False):
            with self.subTest(check_only=check_only):
                result = self.cli.invoke(check_only=check_only)
                self.assertEqual(result.returncode, 1)
                self.assertEqual((result.stdout, self._non_notice_stderr(result.stderr)),
                                 ("", f"workro-ship: denylist_hit {CHANGE}\n"))
                self.assertNotIn("synthetic-marker", result.stderr)
                precheck = self.prechecks[-1]
                self.assertEqual(precheck.returncode, 9)
                self.assertEqual((precheck.stdout, precheck.stderr), (f"denylist_hit {CHANGE}\n".encode(), b""))
        self.assertEqual(len(self.prechecks), 2)
        self.assertEqual(self.cli.dispatches, [])
        self.assertEqual(self.cli.comments, [])
        self.assertEqual(self.cli.merges, [])

    def test_s4_denylisted_path_is_omitted(self):
        self.install_stubs(content="synthetic-marker\n", git_path="src/synthetic-marker.txt")
        result = self.cli.invoke(check_only=True)
        self.assertEqual((result.returncode, result.stdout, self._non_notice_stderr(result.stderr)),
                         (1, "", "workro-ship: denylist_hit\n"))
        self.assertNotIn("synthetic-marker", result.stderr)
        precheck = self.prechecks[-1]
        self.assertEqual((precheck.returncode, precheck.stdout, precheck.stderr), (9, b"denylist_hit\n", b""))

    def test_s4_malformed_batch_answer_refuses(self):
        content = "synthetic text"
        size = len(content)
        complete = f"{BASE} blob {size}\n{content}\n"
        answers = dict(
            missing=f"{BASE} missing\n",
            short_content=f"{BASE} blob {size + 2}\n{content}\n",
            no_line_feed=f"{BASE} blob {size}\n{content}",
            other_id=f"{OTHER} blob {size}\n{content}\n",
            type_tree=f"{BASE} tree {size}\n{content}\n",
            second_answer=complete + complete,
        )
        for case, batch in answers.items():
            with self.subTest(case=case):
                self.install_stubs(batch=batch)
                result = self.cli.invoke(check_only=True)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                precheck = self.prechecks[-1]
                self.assertEqual((precheck.returncode, precheck.stdout, precheck.stderr),
                                 (9, b"merge-pr: cannot scan merge tree for denylist\n", b""))
        self.assertEqual(len(self.prechecks), len(answers))

    def test_s4_precheck_reads_snapshot_without_writing_engine_objects(self):
        base = self.cli.init_real_git()
        main = self.cli.git_change(OUTSIDE, "main change\n", "advance main")
        self.cli.git_command("checkout", "--detach", base)
        head = self.cli.git_change(CHANGE, "synthetic-marker\n", "reviewed change")
        self.cli.set_real_binding(base, main, head)
        self.install_stubs()
        git_dir = self.cli.engine / ".git"
        before = set(git_dir.rglob("*"))
        result = self.cli.invoke(check_only=True)
        self.assertEqual((result.returncode, self._non_notice_stderr(result.stderr)),
                         (1, f"workro-ship: denylist_hit {CHANGE}\n"))
        self.assertNotIn("synthetic-marker", result.stderr)
        self.assertEqual(set(git_dir.rglob("*")), before)
        self.assertFalse(self.cli.state.exists())

    def test_s5_error_after_squash_verifies_existing_merge(self):
        self.install_stubs()
        self.merge_exit = 9
        self.cli.merge_output = b"merge-pr: cannot verify resulting squash for PR 7; inspect main and PR merge status\n"
        self.cli.success()
        self.assertEqual(self.phase(), "complete")
        self.assertEqual(self.cli.success(check_only=True), "already_merged\n")
        self.cli.success()
        self.assertEqual(self.phase(), "complete")
        self.assertEqual(len(self.cli.merges), 1)
        self.assertEqual(len(self.prechecks), 1)

    def test_s5_unknown_or_changed_head_keeps_merging(self):
        for case, new_head in (("closed", None), ("changed", OTHER), ("read_failed", HEAD)):
            with self.subTest(case=case):
                self.cli.state = self.cli.root / case
                self.cli.prs[7] = HEAD
                self.cli.merge_result = "open"
                self.cli.merge_output = b"merge-pr: squash merge outcome unknown for PR 7; inspect main and PR merge status\n"
                self.merge_exit = 9
                self.install_stubs()
                original_gh = self.cli.gh
                read_failed = False

                def after_merge():
                    nonlocal read_failed
                    self.cli.prs[7] = new_head
                    read_failed = case == "read_failed"

                def gh(args, payload):
                    if read_failed and args[1] == f"repos/{REPO}/pulls/7":
                        return b""
                    return original_gh(args, payload)

                self.after_merge = after_merge
                self.cli.gh = gh
                try:
                    start = len(self.cli.calls)
                    self.cli.refuse("merge_unknown" if case == "read_failed" else "merge_failed")
                    self.assertEqual(self.phase(), "merging")
                    if case == "read_failed":
                        self.cli.refuse("merge_unknown")
                        self.assertEqual(self.phase(), "merging")
                        self.assertFalse(self.cli.merged)
                        phases = {f"repos/{REPO}/commits/{HEAD}/statuses": set(),
                                  f"repos/{REPO}/actions/runs/{self.cli.run['id']}": set()}

                        def observe_checks(args, payload):
                            endpoint = args[1].partition("?")[0]
                            if endpoint in phases:
                                phases[endpoint].add(self.phase())
                            return original_gh(args, payload)

                        self.cli.gh = observe_checks
                        self.after_merge = None
                        self.merge_exit = 0
                        self.cli.merge_result = "merged"
                        self.cli.success()
                        for endpoint, observed in phases.items():
                            self.assertEqual(observed, {"commented"}, endpoint)
                        self.assertEqual(self.phase(), "complete")
                        actions = ("dispatch", "comment", "merge", "MERGED")
                        self.assertEqual([call for call in self.cli.calls[start:] if call in actions],
                                         ["dispatch", "comment", "merge", "merge", "MERGED"])
                        continue
                    read_failed = False
                    self.cli.refuse("merge_unverified")
                finally:
                    self.cli.gh = original_gh

    def test_s6_high_remote_requires_two_non_writer_families(self):
        opened = self.remote.open_remote(risk="high")
        self.assertEqual((opened.ok, opened.reason), (False, "insufficient_high_risk_reviews"))
        self.assertFalse(any(event["type"] == "pr_opened" for event in self.remote.ledger.read_events()))

    def test_s6_high_remote_excludes_duplicate_and_writer_families(self):
        repo = "owner/demo-repo"
        branch = "feature/sample"
        info = dict(base=BASE, tip=HEAD, diff_sha=DIGEST)
        body = self.cli.root / "body.md"
        body.write_text("Synthetic change\n", encoding="utf-8")
        for case, second in (("duplicate", ("claude-other", "anthropic")), ("writer", ("gpt-synthetic", "openai"))):
            with self.subTest(case=case):
                ledger = Ledger(str(self.cli.root / case))
                _high_risk_evidence(ledger, "writer", info, [("claude-synthetic", "anthropic"), second])
                decision = accept._remote_decision("ok", base_sha=BASE, tip_sha=HEAD, diff_sha256=DIGEST, changed_files=1)
                self.assertIsNotNone(accept.record_remote_accept_decision(
                    ledger, node="writer", repo=repo, attempt=1, fence=1, result=decision, timestamp=1))
                opened = accept.open_remote_pr(
                    ledger=ledger, node="writer", repo=repo, branch=branch, base_branch="main", base_sha=BASE,
                    tip_sha=HEAD, title="Sample", body_file=body, push_url=(self.cli.root / "remote.git").as_uri(),
                    runner=lambda *args, **kwargs: self.fail("PR open must refuse before Git or hosted calls"), now=2)
                self.assertEqual((opened.ok, opened.reason), (False, "duplicate_reviewer_family"))
