"""Ship evidence from a remote PR and from a branch that merged main."""

from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import unittest

from tests import _helpers_ship as test_ship
from tests._helpers_ship import BASE, CHANGE, DIFF, DIGEST, HEAD, OUTSIDE, REPO
from workro import accept, ship
from workro.ledger import Ledger


class ShipGaps(unittest.TestCase):
    def setUp(self):
        # Reuse the CLI and hosted-check doubles and the realpath-resolved Git workspace.
        self.cli = test_ship.ShipTestBase()
        self.addCleanup(self.cli.doCleanups)
        self.cli.setUp()

    def open_remote(self, *, risk="normal", receipt_model="grok-reported"):
        state = self.cli.root / "remote-state"
        self.ledger = Ledger(str(state))
        report = "review.json"
        self.cli.task.update(risk=risk, engine_state_dir=str(state), verdicts=[report])
        writer = dict(node="writer", node_type="implement", repo=REPO, attempt=1, fence=1,
                      sample_ref="writer-session", model="gpt-synthetic", family="openai")
        review = dict(node="review", node_type="review", repo=REPO, attempt=1, fence=1,
                      sample_ref="review-session", family="xai")
        graph = dict(item_ref="review", kind="review")
        if risk == "high":
            graph["review_role"] = "blind_primary"
        receipt = dict(review, type="receipt", status="completed", exit_code=0, report_path=report)
        if receipt_model is not None:
            receipt["model"] = receipt_model
        self.ledger.append_many([
            dict(type="handover", node="writer", node_type="implement", repo=REPO, risk=risk,
                 graph=json.dumps(dict(item_ref="writer", kind="implement",
                                       source=dict(plan_sha256="a" * 64, approval="synthetic")))),
            dict(type="graph_accepted", node="writer"),
            dict(writer, type="route"),
            dict(writer, type="submit", status="submitted", sha=BASE, risk=risk),
            dict(writer, type="receipt", status="completed", exit_code=0, commit=HEAD),
            dict(type="handover", node="review", node_type="review", repo=REPO, risk=risk, graph=json.dumps(graph)),
            dict(type="graph_accepted", node="review", writer_node_id="writer"),
            dict(review, type="route", model="grok-requested"),
            dict(review, type="submit", status="submitted", sha=BASE, model="grok-submitted"),
            receipt,
        ])
        verdict = dict(repo=REPO, base=BASE, tip=HEAD, diff_sha256=DIGEST, verdict="approve")
        (state / report).write_text(json.dumps(verdict), encoding="utf-8")
        decision = accept._remote_decision("ok", base_sha=BASE, tip_sha=HEAD, diff_sha256=DIGEST, changed_files=1)
        self.assertIsNotNone(accept.record_remote_accept_decision(
            self.ledger, node="writer", repo=REPO, attempt=1, fence=1, result=decision, timestamp=1))
        branch = "feature/sample"
        owner, name = REPO.split("/")
        url = f"https://{ship.Hosted(REPO).host}/{REPO}/pull/7"

        def runner(argv, **kwargs):
            if argv[:3] == ["gh", "pr", "create"]:
                return 0, url, ""
            if argv[:3] == ["gh", "pr", "view"]:
                return 0, json.dumps(dict(number=7, url=url, state="OPEN", headRefName=branch, headRefOid=HEAD,
                                          baseRefName="main", isCrossRepository=False, headRepository=dict(name=name),
                                          headRepositoryOwner=dict(login=owner))), ""
            self.assertEqual(argv[0], "git")
            if "ls-remote" in argv:
                return 0, f"{HEAD}\trefs/heads/{branch}\n", ""
            if "init" in argv or "fetch" in argv:
                return 0, "", ""
            if "rev-parse" in argv:
                return 0, HEAD, ""
            if "diff-tree" in argv:
                self.assertEqual(argv[-2:], [BASE, HEAD])
                return 0, DIFF.decode(), ""
            self.assertIn("diff", argv)
            self.assertEqual(argv[-1], f"{BASE}..{HEAD}")
            return 0, DIFF.decode(), ""

        body = self.cli.root / "body.md"
        body.write_text("Synthetic change\n", encoding="utf-8")
        return accept.open_remote_pr(
            ledger=self.ledger, node="writer", repo=REPO, branch=branch, base_branch="main",
            base_sha=BASE, tip_sha=HEAD, title="Sample", body_file=body, runner=runner,
            push_url=(self.cli.root / "remote.git").as_uri(), now=2)

    def test_s1_normal_remote_review_ships(self):
        opened = self.open_remote()
        self.assertTrue(opened.ok, opened)
        store = Path(self.ledger.state_dir) / "evidence"
        self.assertEqual(len(list((store / "accepted_reviews").glob("*.json"))), 1)
        self.assertEqual(len(list((store / "audits").glob("*.json"))), 1)
        record, error, _ = accept._load_accepted_review_record(self.ledger, "review")
        self.assertIsNone(error)
        audit, digest, error, _ = accept._load_trusted_audit_record(self.ledger, "review")
        self.assertIsNone(error)
        for doc in (record, audit):
            self.assertEqual((doc["repo"], doc["base"], doc["tip"], doc["diff_sha256"]), (REPO, BASE, HEAD, DIGEST))
        self.assertEqual(record["audit_sha256"], digest)
        self.assertEqual((record["served_family"], record["served_model"]), ("xai", "grok-reported"))
        self.assertEqual(audit["model_identity"], dict(requested="grok-requested", served="grok-reported", swapped=True))
        review, pr = self.ledger.read_events()[-2:]
        self.assertEqual((review["type"], review["risk"], review["model"], pr["type"]),
                         ("accept", "normal", "grok-reported", "pr_opened"))
        self.assertEqual(self.cli.success(check_only=True), "would_merge\n")

    def test_s2_no_served_model_skips_evidence(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            opened = self.open_remote(receipt_model=None)
        self.assertTrue(opened.ok, opened)
        self.assertEqual(stderr.getvalue().splitlines(), ["workro: remote review 'review' evidence skipped (no_receipt_model)"])
        for kind in ("accepted_reviews", "audits"):
            self.assertFalse(accept._store_file_path(self.ledger, kind, "review").exists())
        self.assertFalse(any(event["type"] == "accept" and event["node"] == "review" for event in self.ledger.read_events()))
        self.cli.refuse("invalid_engine_state", preflight=True)

    def test_s6_high_risk_requires_two_non_writer_families(self):
        opened = self.open_remote(risk="high")
        self.assertEqual((opened.ok, opened.reason), (False, "insufficient_high_risk_reviews"))
        self.assertFalse(any(event["type"] == "pr_opened" for event in self.ledger.read_events()))

    def prepare_branch(self, *, resolution=None, rebuild=False, side_base=False):
        cli = self.cli
        cli.init_real_git()
        # A main-only file and shifted line numbers make both the file list and the raw diff change.
        context = "".join(f"# context {i}\n" for i in range(10))
        original = context + "def item():\n    return 0\n"
        self.base = cli.git_change(CHANGE, original, "shared base")
        (cli.origin / OUTSIDE).write_text("main only\n", encoding="utf-8")
        cli.git_command("add", OUTSIDE)
        offset = "# unrelated\n"
        self.main = cli.git_change(CHANGE, offset + original, "advance main")
        cli.git_command("checkout", "-b", "reviewed", self.base)
        if side_base:
            cli.git_command("commit", "--allow-empty", "-m", "side base")
            self.base = cli.git_command("rev-parse", "HEAD").decode().strip()
        self.tip = cli.git_change(CHANGE, original.replace("return 0", "return 1"), "reviewed change")
        cli.set_real_binding(self.base, self.main, self.tip)
        if rebuild:
            # Keep the old object available so only the ancestry check blocks this identical patch.
            cli.git_command("fetch", "origin", self.tip, directory=cli.engine)
            cli.git_command("checkout", "--detach", self.main)
            cli.git_command("cherry-pick", self.tip)
        else:
            cli.git_command("merge", "--no-ff", "--no-commit", self.main)
            if resolution:
                (cli.origin / CHANGE).write_text(offset + context + "def item():\n" + resolution, encoding="utf-8")
                cli.git_command("add", CHANGE)
            cli.git_command("commit", "-m", "merge main")
        self.head = cli.git_command("rev-parse", "HEAD").decode().strip()
        cli.prs[7] = cli.task["head"] = self.head
        cli.gate_tree = cli.merged_tree = cli.git_merge(self.main, self.head)
        self.assertEqual(cli.git_command("merge-base", "--all", self.main, self.head).decode().splitlines(), [self.main])

    def patch_ids(self, mode="--verbatim"):
        def patch_id(base, head):
            diff = self.cli.git_command("diff", "--no-color", "--no-ext-diff", f"{base}..{head}")
            result = subprocess.run(["git", "patch-id", mode], cwd=self.cli.origin, env=accept._clean_git_env(),
                                    input=diff, check=True, capture_output=True)
            return result.stdout.decode().split()[0]

        return patch_id(self.base, self.tip), patch_id(self.main, self.head)

    def test_s3_merge_main_carries_reviewed_range(self):
        self.prepare_branch()
        reviewed, current = self.patch_ids()
        self.assertEqual(reviewed, current)
        result = self.cli.invoke(check_only=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], "would_merge")
        self.assertIn(f"{self.base}..{self.tip}", result.stdout)
        self.assertIn(f"{self.main}..{self.head}", result.stdout)
        self.assertIn(f"verdict_patch_id_verbatim={reviewed}", result.stdout)
        self.assertIn(f"head_patch_id_verbatim={current}", result.stdout)
        self.assertFalse(self.cli.state.exists())
        decision = result.stdout.splitlines()[1]
        self.assertIn(decision, self.cli.success())
        self.assertIn(decision, self.cli.comments[0]["body"])
        self.assertEqual(self.cli.merges, [["7", self.head, "--run", str(test_ship.RUN)]])

    def test_s4_merge_changes_reviewed_line(self):
        self.prepare_branch(resolution="    return 2\n")
        self.assertNotEqual(*self.patch_ids())
        self.cli.refuse("task_merge_base_mismatch", preflight=True)

    def test_s4b_merge_changes_indentation_only(self):
        self.prepare_branch(resolution="        return 1\n")
        self.assertEqual(*self.patch_ids("--stable"))
        self.assertNotEqual(*self.patch_ids())
        self.cli.refuse("task_merge_base_mismatch", preflight=True)

    def test_s4c_rebuilt_patch_lacks_reviewed_ancestor(self):
        self.prepare_branch(rebuild=True)
        self.assertEqual(*self.patch_ids())
        self.assertNotEqual(self.cli.git_command("merge-base", self.tip, self.head).decode().strip(), self.tip)
        self.cli.refuse("task_merge_base_mismatch", preflight=True)

    def test_s5_verdict_base_must_be_on_main(self):
        self.prepare_branch(side_base=True)
        self.assertEqual(*self.patch_ids())
        self.assertNotEqual(self.cli.git_command("merge-base", self.base, self.main).decode().strip(), self.base)
        self.cli.refuse("task_merge_base_mismatch", preflight=True)
