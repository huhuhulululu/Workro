"""Exercise the ship command with synthetic engine evidence and stubbed processes."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_accept_exec import _seed_review_split
from workro import accept_core, accept_remote, accept_store, ship
from workro.ledger import Ledger


ROOT = Path(__file__).resolve().parents[1]
COMMAND = ROOT / "bin/workro-ship"
REPO = "example/project"
BASE, HEAD, MAIN, QUEUED, OTHER = (digit * 40 for digit in "abcde")
STACK_BASE = "f" * 40
TREE, BATCH, SQUASH, INTERMEDIATE = (digit * 40 for digit in "1234")
DIFF = b"synthetic patch\n"
DIGEST = hashlib.sha256(DIFF).hexdigest()
CHANGE = "src/item.py"
OUTSIDE = "outside.txt"
RUN = 721
REVIEWERS = (("anthropic", "claude-synthetic"), ("google", "gemini-synthetic"), ("xai", "grok-synthetic"))


class Interrupted(BaseException):
    """Simulate process loss, bypassing normal error handling."""


class ShipTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        self.engine = self.root / "checkout"
        self.engine.mkdir()
        self.state = self.root / "ship"
        self.deploy_root = self.root / "deploy-root"
        gate_state = self.deploy_root / "state" / "deploy-main"
        gate_state.mkdir(parents=True)
        actors = gate_state / "trusted-actors"
        actors.write_text("operator\nreviewer\n", encoding="utf-8")
        actors.chmod(0o600)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self.home_dir = self.root / "home"
        self.home_dir.mkdir()
        self.env_overrides = None
        self.task = self.evidence(7, HEAD, "high")
        self.queued = self.evidence(6, QUEUED, "normal")
        self.prs = {7: HEAD, 6: QUEUED}
        self.ancestry = {(BASE, MAIN), (BASE, HEAD), (BASE, QUEUED), (BASE, OTHER)}
        self.merge_bases = {(MAIN, head): BASE for head in (HEAD, QUEUED, OTHER)}
        self.main = MAIN
        self.blind = "success"
        self.review = "success"
        self.gh_user = {"login": "operator", "type": "User"}
        self.head_statuses = None
        self.pr_files = {}
        self.gh_requests = []
        self.paths = [CHANGE]
        self.run = {"id": RUN, "head_sha": MAIN, "head_branch": "main", "run_attempt": 1,
                    "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
                    "path": ".github/workflows/merge-gate.yml", "event": "workflow_dispatch",
                    "status": "completed", "conclusion": "success"}
        self.checks = [{"__typename": "CheckRun", "name": f"test (ubuntu-latest, py{minor})",
                        "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True,
                        "startedAt": "2025-01-01T00:00:00Z", "completedAt": f"2025-01-01T00:00:{seconds}Z"}
                       for minor, seconds in (("3.9", 17), ("3.12", 23))]
        self.gate_tree = self.merged_tree = TREE
        self.parent = MAIN
        self.merged = False
        self.merge_result = "merged"
        self.stop_at = None
        self.on_comment = None
        self.automatic_merge = False
        self.gate_reads = self.check_reads = 0
        self.calls = []
        self.comments = []
        self.statuses = []
        self.dispatches = []
        self.merges = []
        self.merge_tiers = []

    def evidence(self, pr, head, risk, *, base=BASE, diff=DIGEST):
        directory = self.root / f"evidence-{pr}"
        ledger = Ledger(str(directory))
        binding = dict(repo=REPO, commit=base, sha=head, diff_sha256=diff, risk=risk)
        ledger.append(dict(binding, type="accept", node="writer", node_type="implement",
                           status="accepted", family="openai", model="gpt-synthetic"))
        if risk == "high" and not any(e["type"] == "handover" for e in ledger.read_events()):
            _seed_review_split(ledger, REPO, "writer", [f"review-{family}" for family, _ in REVIEWERS])
        verdicts = []
        for family, model in REVIEWERS:
            node = f"review-{family}"
            report = f"{node}.json"
            verdict = dict(repo=REPO, base=base, tip=head, diff_sha256=diff, verdict="approve")
            (directory / report).write_text(json.dumps(verdict), encoding="utf-8")
            digest = accept_core._canonical_sha256(verdict)
            self.assertIsNone(accept_store._store_accepted_review_record(
                ledger, node=node, session=node, repo=REPO, base_sha=base, tip_sha=head,
                diff_sha256=diff, verdict_doc=verdict, verdict_sha256=digest,
                audit_sha256="f" * 64, served_family=family, served_model=model))
            ledger.append(dict(type="receipt", node_type="review", node=node, status="completed", report_path=report))
            ledger.append(dict(binding, type="accept", node_type="review", node=node, status="accepted",
                               family=family, model=model, sample_ref=f"verdict:{digest}"))
            verdicts.append(report)
            if risk == "normal":
                break
        return dict(pr=pr, head=head, base_sha=base, risk=risk, allowed_files=[CHANGE],
                    engine_state_dir=str(directory), verdicts=verdicts)

    def invoke(self, *, queue=False, task_file=False, check_only=False):
        task = self.task
        args = [str(COMMAND), "--repo", REPO, "--engine", str(self.engine), "--state-dir", str(self.state),
                "--pr", str(task["pr"]), "--head", task["head"], "--risk", task["risk"],
                "--engine-state-dir", task["engine_state_dir"], "--poll-interval", "0", "--timeout", "1"]
        if check_only:
            args.append("--check-only")
        if task_file:
            path = self.root / "task.txt"
            path.write_text(f"Goal: update the item\nBase: {BASE}\nAllowed files: {CHANGE}\n", encoding="utf-8")
            args.extend(["--task-file", str(path)])
        else:
            args.extend(["--base-sha", task["base_sha"]])
            for allowed in task["allowed_files"]:
                args.extend(["--allowed-file", allowed])
        for report in task["verdicts"]:
            args.extend(["--verdict", report])
        if queue:
            path = self.root / "queued.json"
            path.write_text(json.dumps(self.queued), encoding="utf-8")
            args.extend(["--queued", str(path)])
        stdout, stderr = io.StringIO(), io.StringIO()
        env = dict(os.environ)
        env["HOME"] = str(self.home_dir)
        env["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        if self.deploy_root is not None:
            env["WORKRO_DEPLOY_ROOT"] = str(self.deploy_root)
        else:
            env.pop("WORKRO_DEPLOY_ROOT", None)
        if self.env_overrides:
            for key, val in self.env_overrides.items():
                if val is None:
                    env.pop(key, None)
                else:
                    env[key] = val
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", args), \
                patch.object(sys, "path", list(sys.path)), \
                patch.object(subprocess, "run", self.fake_run), redirect_stdout(stdout), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as result:
                runpy.run_path(str(COMMAND), run_name="__main__")
        return subprocess.CompletedProcess(args, result.exception.code, stdout.getvalue(), stderr.getvalue())

    def fake_run(self, argv, **kwargs):
        cmd, *args = map(str, argv)
        if cmd == "git":
            if hasattr(self, "real_git_run"):
                return self.real_git_run(argv, **kwargs)
            if "--is-ancestor" in args:
                self.assertEqual(args[:-2], ["-C", str(self.engine), "merge-base", "--is-ancestor"])
                ancestor = tuple(args[-2:]) in self.ancestry
                return subprocess.CompletedProcess(argv, int(not ancestor), b"", b"")
            data = self.git(args)
        elif cmd == "gh":
            data = self.gh(args, kwargs.get("input"))
        else:
            self.assertEqual(Path(cmd), ROOT / "scripts/ops/merge-pr.sh")
            self.assertEqual(kwargs["env"]["WORKRO_OPS_REPO"], REPO)
            self.assertEqual(kwargs["env"]["WORKRO_OPS_ENGINE"], str(self.engine))
            if args[2] == "--pre-check-only":
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            self.assertEqual(args[:1], ["--tier"], args)
            expected_tier = "high" if self.task["risk"] == "high" else "normal"
            self.assertEqual(args[1], expected_tier)
            self.merge_tiers.append(args[1])
            self.merges.append(args[2:])
            self.calls.append("merge")
            self.interrupt("merge")
            self.merged = self.merge_result == "merged"
            if self.merged:
                self.main = SQUASH
            self.interrupt("after_merge")
            return subprocess.CompletedProcess(argv, int(self.merge_result == "failed"), b"", b"")
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        return subprocess.CompletedProcess(argv, 0, data, b"")

    def interrupt(self, point):
        if self.stop_at == point:
            self.stop_at = None
            raise Interrupted()

    def git(self, args):
        self.assertEqual(args[:2], ["-C", str(self.engine)])
        args = args[2:]
        while args[0] == "-c":
            args = args[2:]
        if args[0] == "rev-parse":
            return str(self.engine / "objects").encode()
        if args[0] == "fetch":
            return b""
        if args[:2] == ["merge-base", "--all"]:
            return (self.merge_bases[tuple(args[2:])] + "\n").encode()
        if args[0] == "diff":
            self.assertIn(args[-1], [f"{task['base_sha']}..{task['head']}" for task in (self.task, self.queued)])
            if "--name-only" in args:
                self.assertIn("-z", args)
                self.assertIn("--no-renames", args)
                return b"".join(path.encode() + b"\0" for path in self.paths)
            self.assertIn("--no-ext-diff", args)
            return DIFF
        if args[0] == "merge-tree":
            return (BATCH if args[-2] == INTERMEDIATE else TREE).encode()
        if args[0] == "commit-tree":
            return INTERMEDIATE.encode()
        self.fail(f"unexpected git command {args}")

    def gh(self, args, payload):
        self.gh_requests.append(args)
        if args[:2] == ["run", "download"]:
            self.assertEqual(args[2], str(RUN))
            self.assertEqual(args[args.index("-n") + 1], "merge-gate-record")
            (Path(args[args.index("-D") + 1]) / "merge-gate-record").write_text(
                f"{self.gate_tree}\n7 passed in 1.00s\n3 passed in 2.00s\nleak=0\nsuite_seconds=3\n", encoding="utf-8")
            return b""
        self.assertEqual(args[0], "api")
        data = json.loads(payload) if payload else {}
        if args[1] == "graphql":
            if "pr" in data["variables"]:
                self.assertEqual(data["variables"]["pr"], 7)
                pull = {"id": "node-7", "headRefOid": self.prs[7], "isInMergeQueue": False,
                        "isMergeQueueEnabled": self.automatic_merge, "autoMergeRequest": None}
                return {"data": {"repository": {"pullRequest": pull}}}
            self.check_reads += 1
            self.assertIn("isRequired(pullRequestId:", data["query"])
            self.assertEqual(data["variables"], {"prId": "node-7", "after": None})
            contexts = {"nodes": self.checks, "pageInfo": {"hasNextPage": False}}
            commit = {"oid": self.prs[7], "statusCheckRollup": {"contexts": contexts}}
            pr = {"headRefOid": self.prs[7], "commits": {"nodes": [{"commit": commit}]}}
            return {"data": {"node": pr}}
        if args[1] == "user":
            return self.gh_user
        prefix = f"repos/{REPO}/"
        self.assertTrue(args[1].startswith(prefix))
        endpoint = args[1][len(prefix):].split("?")[0]
        if endpoint == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.main}}
        if endpoint.startswith("pulls/"):
            pr = int(endpoint.split("/")[1])
            files = self.pr_files.get(pr, [])
            if endpoint.endswith("/files"):
                page = int(args[1].split("&page=")[1])
                return files[(page - 1) * 100:page * 100]
            merged = self.merged and pr == 7
            if merged:
                self.calls.append("MERGED")
            return {"number": pr, "changed_files": len(files), "base": {"ref": "main", "repo": {"full_name": REPO}},
                    "head": {"sha": self.prs[pr]}, "merged": merged, "merge_commit_sha": SQUASH if merged else None,
                    "state": "closed" if merged or not self.prs[pr] else "open"}
        if endpoint.startswith("commits/") and endpoint.endswith("/statuses"):
            sha = endpoint.split("/")[1]
            if self.head_statuses is not None:
                return self.head_statuses.get(sha, [])
            entries = []
            if self.review is not None:
                entries.append({"context": "88/review", "state": self.review,
                                "creator": {"login": "reviewer", "type": "User"}})
            if sha == self.task["head"] and self.blind is not None:
                entries.append({"context": "88/blind", "state": self.blind,
                                "creator": {"login": "reviewer", "type": "User"}})
            return entries
        if endpoint.startswith("statuses/"):
            self.assertEqual(endpoint.split("/")[1], self.task["head"])
            self.assertEqual(data["context"], "workro/ship")
            self.statuses.append(data)
            self.calls.append(data["state"])
            self.interrupt(data["state"])
            return data
        if endpoint == "actions/workflows/merge-gate.yml/dispatches":
            self.assertIs(data["return_run_details"], True)
            self.assertEqual(data["ref"], "main")
            self.dispatches.append(data["inputs"])
            self.calls.append("dispatch")
            self.interrupt("dispatch")
            return {"workflow_run_id": RUN}
        if endpoint == f"actions/runs/{RUN}":
            self.gate_reads += 1
            self.interrupt("gate")
            return self.run
        if endpoint == "issues/7/comments":
            if not data:
                return self.comments
            self.comments.append(data)
            self.calls.append("comment")
            if self.on_comment:
                self.on_comment()
            self.interrupt("comment")
            return {"id": 25, **data}
        if endpoint == f"git/commits/{SQUASH}":
            self.calls.append("tree")
            return {"sha": SQUASH, "parents": [{"sha": self.parent}], "tree": {"sha": self.merged_tree}}
        self.fail(f"unexpected gh command {args}")

    def change_verdict(self, task, **changes):
        path = Path(task["engine_state_dir"]) / task["verdicts"][0]
        raw = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**raw, **changes}), encoding="utf-8")

    def refuse(self, reason, *, preflight=False, **options):
        result = self.invoke(**options)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(reason, result.stderr)
        self.assertNotIn("success", self.calls)
        if preflight:
            check = self.invoke(check_only=True, **options)
            self.assertEqual((check.returncode, check.stderr), (result.returncode, result.stderr))
            self.assertEqual(self.calls, [])
            self.assertFalse(self.state.exists())
        else:
            self.assertEqual(self.statuses[-1]["state"], "failure")
            self.assertIn(reason, self.statuses[-1]["description"])

    def success(self, **options):
        result = self.invoke(**options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def interrupt_at(self, point):
        self.stop_at = point
        with self.assertRaises(Interrupted):
            self.invoke()
        self.assertNotIn("success", self.calls)

    def test_s1_stale_tip(self):
        self.change_verdict(self.task, tip=OTHER)
        self.refuse("verdict_tip_mismatch", preflight=True)

    def test_s1_stale_base(self):
        self.change_verdict(self.task, base=OTHER)
        self.refuse("verdict_base_mismatch", preflight=True)

    def test_s1_target_base_not_in_main(self):
        self.task = self.evidence(7, HEAD, "high", base=STACK_BASE)
        self.ancestry.add((STACK_BASE, HEAD))
        self.refuse("task_base_not_in_main", preflight=True)

    def test_s1_queued_base_not_in_main(self):
        self.queued = self.evidence(6, QUEUED, "normal", base=STACK_BASE)
        self.ancestry.add((STACK_BASE, QUEUED))
        self.gate_tree = BATCH
        self.refuse("task_base_not_in_main", preflight=True, queue=True)

    def test_s1_base_not_in_recorded_main_does_not_write(self):
        self.task = self.evidence(7, HEAD, "high", base=STACK_BASE)
        self.ancestry.update({(STACK_BASE, HEAD), (STACK_BASE, MAIN)})
        self.merge_bases[MAIN, HEAD] = STACK_BASE
        self.interrupt_at("gate")
        # Simulate a pre-existing journal that accepted a stacked base.
        self.ancestry.remove((STACK_BASE, MAIN))
        before = self.calls[:]
        state = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        for check_only in (False, True):
            with self.subTest(check_only=check_only):
                result = self.invoke(check_only=check_only)
                self.assertEqual(result.returncode, 1)
                self.assertIn("task_base_not_in_main", result.stderr)
                self.assertEqual(self.calls, before)
        self.assertEqual({path: path.read_bytes() for path in state}, state)

    def init_real_git(self):
        self.real_git_run = subprocess.run
        self.origin = self.root / "origin"
        self.origin.mkdir()
        for directory in (self.origin, self.engine):
            self.git_command("init", "--object-format=sha1", "-b", "main", directory=directory)
        self.git_command("remote", "add", "origin", str(self.origin), directory=self.engine)
        return self.git_change(OUTSIDE, "original\n", "base")

    def git_command(self, *args, directory=None):
        env = dict(accept_core._clean_git_env(), GIT_AUTHOR_DATE="2025-01-01T00:00:00Z",
                   GIT_COMMITTER_DATE="2025-01-01T00:00:00Z")
        return self.real_git_run(
            ["git", "-C", str(directory or self.origin), "-c", "user.name=Workro", "-c", "user.email=workro", *args],
            env=env, check=True, capture_output=True).stdout

    def git_change(self, path, contents, message):
        file = self.origin / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(contents, encoding="utf-8")
        self.git_command("add", "--", path)
        self.git_command("commit", "-m", message)
        return self.git_command("rev-parse", "HEAD").decode().strip()

    def git_merge(self, main, head):
        return self.git_command("merge-tree", "--write-tree", main, head).decode().strip()

    def git_merge_commit(self, tree, left, right):
        return self.git_command("commit-tree", tree, "-p", left, "-p", right, "-m", "join").decode().strip()

    def set_real_binding(self, base, main, head, *, queued=None):
        self.main = self.parent = self.run["head_sha"] = main
        self.prs[7] = head
        diff = self.git_command("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{base}..{head}")
        self.task = self.evidence(7, head, "high", base=base, diff=hashlib.sha256(diff).hexdigest())
        self.gate_tree = self.merged_tree = self.git_merge(main, head)
        if queued is not None:
            self.prs[6] = queued
            diff = self.git_command("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{base}..{queued}")
            self.queued = self.evidence(6, queued, "normal", base=base, diff=hashlib.sha256(diff).hexdigest())
            first = self.git_merge_commit(self.merged_tree, main, head)
            self.gate_tree = self.git_merge(first, queued)

    def revert_main_outside_scope(self):
        base = self.init_real_git()
        main = self.git_change(OUTSIDE, "changed on main\n", "main change")
        self.git_command("checkout", "--detach", base)
        self.git_change(CHANGE, "reviewed change\n", "task change")
        self.git_command("merge", "--no-ff", "-m", "merge main", main)
        head = self.git_change(OUTSIDE, "original\n", "restore base contents")
        self.assertEqual(self.git_command("diff", "--name-only", base, head).decode().splitlines(), [CHANGE])
        self.assertEqual(self.git_command("merge-base", "--all", main, head).decode().splitlines(), [main])
        tree = self.git_merge(main, head)
        self.assertEqual(self.git_command("show", f"{tree}:{OUTSIDE}"), b"original\n")
        return base, main, head

    def test_s1_target_merge_base_mismatch_after_revert(self):
        base, main, head = self.revert_main_outside_scope()
        self.set_real_binding(base, main, head)
        self.refuse("task_merge_base_mismatch", preflight=True)

    def test_s1_queued_merge_base_mismatch_after_revert(self):
        base, main, queued = self.revert_main_outside_scope()
        self.git_command("checkout", "--detach", base)
        head = self.git_change("src/target.py", "independent change\n", "target change")
        self.set_real_binding(base, main, head, queued=queued)
        self.task["allowed_files"] = ["src/target.py"]
        self.refuse("task_merge_base_mismatch", preflight=True, queue=True)

    def test_s1_criss_cross_has_multiple_merge_bases(self):
        base = self.init_real_git()
        tree = self.git_command("rev-parse", f"{base}^{{tree}}").decode().strip()
        left, right = (self.git_command("commit-tree", tree, "-p", base, "-m", label).decode().strip()
                       for label in ("left", "right"))
        main = self.git_merge_commit(tree, left, right)
        self.git_command("checkout", "--detach", self.git_merge_commit(tree, right, left))
        head = self.git_change(CHANGE, "reviewed change\n", "task change")
        self.assertCountEqual(self.git_command("merge-base", "--all", main, head).decode().splitlines(), [left, right])
        self.set_real_binding(base, main, head)
        self.refuse("task_merge_base_mismatch", preflight=True)

    def test_s1_task_base_not_ancestor(self):
        self.ancestry.remove((BASE, HEAD))
        self.refuse("task_base_not_ancestor", preflight=True)

    def test_s1_head_already_in_main(self):
        self.ancestry.add((HEAD, MAIN))
        self.refuse("head_already_in_main", preflight=True)

    def test_s1_high_risk_on_writer_accept(self):
        self.task["risk"] = "normal"
        self.refuse("risk_mismatch", preflight=True)

    def test_s1_high_risk_on_writer_submit_with_remote_accept(self):
        self.task = self.evidence(7, HEAD, "normal")
        ledger = Ledger(self.task["engine_state_dir"])
        writer = dict(node="writer", node_type="implement", repo=REPO, attempt=1, fence=1)
        ledger.append_many([
            dict(writer, type="submit", status="submitted", risk="high", sha=BASE),
            dict(writer, type="receipt", status="completed", commit=HEAD, family="openai", model="gpt-synthetic"),
        ])
        accepted = accept_remote.record_remote_accept_decision(
            ledger, node="writer", repo=REPO, attempt=1, fence=1, timestamp=1,
            result=accept_remote.RemoteAcceptResult(True, "ok", dict(
                base_sha=BASE, tip_sha=HEAD, diff_sha256=DIGEST, changed_files=1)))
        self.assertIsNotNone(accepted)
        self.assertNotIn("risk", accepted)
        self.refuse("risk_mismatch", preflight=True)

    def test_s1_diff(self):
        self.change_verdict(self.task, diff_sha256="a" * 64)
        self.refuse("diff_hash_mismatch", preflight=True)

    def test_s1_reject(self):
        self.change_verdict(self.task, verdict="reject")
        self.refuse("verdict_not_approve", preflight=True)

    def test_s1_high_requires_three_families(self):
        self.task["verdicts"].pop()
        self.refuse("insufficient_families", preflight=True)

    def test_s1_repeated_review_does_not_supply_a_family(self):
        self.task["verdicts"][1] = self.task["verdicts"][0]
        self.refuse("insufficient_families", preflight=True)

    def test_s1_writer_family_is_excluded(self):
        ledger = Ledger(self.task["engine_state_dir"])
        ledger.append({**ledger.read_events()[0], "family": "google", "model": "gemini-synthetic"})
        self.refuse("insufficient_families", preflight=True)

    def test_s1_revoked_ledger_accept(self):
        ledger = Ledger(self.task["engine_state_dir"])
        ledger.append({**ledger.read_events()[-1], "type": "reject", "status": "rejected"})
        self.refuse("review_proof_mismatch", preflight=True)

    def test_s1_files(self):
        self.paths.append("src/other.py")
        self.refuse("out_of_scope_file", preflight=True)

    def test_s1_blind(self):
        self.blind = "failure"
        self.refuse("blind_not_success", preflight=True)

    def test_s1_head_moved(self):
        self.prs[7] = OTHER
        self.refuse("pr_head_mismatch", preflight=True)

    def test_s1_queued_closed_or_stale(self):
        for head in (None, OTHER):
            with self.subTest(head=head):
                self.prs[6] = head
                self.refuse("queued_head_not_open", preflight=True, queue=True)

    def test_s1_queued_own_verdict(self):
        self.change_verdict(self.queued, tip=HEAD)
        self.refuse("verdict_tip_mismatch", preflight=True, queue=True)

    def test_s2_resume_after_dispatch(self):
        self.interrupt_at("gate")
        self.success()
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(self.merges, [["7", HEAD, "--run", str(RUN)]])

    def test_s2_ambiguous_dispatch_does_not_redispatch(self):
        self.interrupt_at("dispatch")
        self.refuse("dispatch_unconfirmed")
        self.assertEqual(len(self.dispatches), 1)

    def test_s2_resume_from_durable_dispatch_receipt(self):
        from workro.ship import Journal

        save = Journal.save

        def interrupted_after_receipt(journal, **values):
            if values.get("phase") == "gating":
                raise Interrupted()
            save(journal, **values)

        with patch.object(Journal, "save", interrupted_after_receipt), self.assertRaises(Interrupted):
            self.invoke()
        self.success()
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(len(self.merges), 1)

    def test_s2_recorded_main(self):
        self.interrupt_at("gate")
        self.main = self.parent = OTHER
        self.merge_bases[OTHER, HEAD] = BASE
        gh, second = self.gh, RUN + 1

        def rebound_gate(args, payload):
            if args[:3] == ["run", "download", str(second)]:
                return gh([*args[:2], str(RUN), *args[3:]], payload)
            if args[0] == "api" and args[1] == f"repos/{REPO}/actions/workflows/merge-gate.yml/dispatches":
                gh(args, payload)
                return {"workflow_run_id": second}
            if args[0] == "api" and args[1] == f"repos/{REPO}/actions/runs/{second}":
                return dict(self.run, id=second, head_sha=OTHER)
            return gh(args, payload)

        self.gh = rebound_gate
        self.success()
        self.assertEqual(self.dispatches, [{"base_sha": base, "head_shas": HEAD} for base in (MAIN, OTHER)])
        self.assertEqual(self.merges, [["7", HEAD, "--run", str(second)]])

    def test_s2_recorded_heads(self):
        self.interrupt_at("gate")
        self.refuse("heads_mismatch", queue=True)
        self.assertEqual(len(self.dispatches), 1)

    def corrupt_record(self, field, value):
        self.interrupt_at("gate")
        path, = self.state.rglob(f"ship-{HEAD}.json")
        record = json.loads(path.read_text(encoding="utf-8"))
        target = record if field == "run_id" else record["binding"]
        target[field] = value
        path.write_text(json.dumps(record), encoding="utf-8")

    def test_s2_recorded_tree(self):
        self.corrupt_record("tree", OTHER)
        self.refuse("tree_mismatch")
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(self.merges, [])

    def test_s2_recorded_pr(self):
        self.corrupt_record("pr", 9)
        self.refuse("pr_mismatch")
        self.assertEqual(self.merges, [])

    def test_s2_recorded_run_id(self):
        self.corrupt_record("run_id", 722)
        self.refuse("run_binding_mismatch")
        self.assertEqual(self.merges, [])

    def test_s2_other_pr_dispatch_id_replayed(self):
        self.interrupt_at("gate")
        self.task = self.evidence(8, OTHER, "normal")
        self.prs[8] = OTHER
        self.refuse("run_id_reused")
        self.assertEqual(self.merges, [])

    def test_s2_hosted_run_wrong_main(self):
        self.run["head_sha"] = OTHER
        self.refuse("run_binding_mismatch")
        self.assertEqual(self.merges, [])

    def test_s2_hosted_tree_mismatch(self):
        self.gate_tree = OTHER
        self.refuse("gate_tree_mismatch")
        self.assertEqual(self.merges, [])

    def test_s3_red_gate(self):
        self.run["conclusion"] = "failure"
        self.refuse("gate_failed")
        self.assertEqual(self.merges, [])

    def test_s3_red_required_check(self):
        self.checks[1]["conclusion"] = "FAILURE"
        self.refuse("required_check_failed")
        self.assertEqual(self.merges, [])

    def test_s3_automatic_merge_is_refused(self):
        self.automatic_merge = True
        check = self.invoke(check_only=True)
        self.assertEqual(check.returncode, 1)
        self.assertIn("automatic_merge_enabled", check.stderr)
        self.assertEqual(self.calls, [])
        self.refuse("automatic_merge_enabled")
        self.assertEqual(self.merges, [])

    def test_s3_ship_status_cannot_be_a_prerequisite(self):
        self.checks.append({"__typename": "StatusContext", "context": "workro/ship",
                            "isRequired": True, "state": "PENDING"})
        self.refuse("ship_status_required_before_merge")
        self.assertEqual(self.merges, [])

    def test_s4_order_and_exactly_once(self):
        self.gate_tree = BATCH
        self.success(queue=True)
        self.assertEqual(self.dispatches, [{"base_sha": MAIN, "head_shas": f"{QUEUED} {HEAD}"}])
        self.assertEqual(self.merges, [["7", HEAD, "--run", str(RUN), QUEUED]])
        self.assertEqual(len(self.comments), 1)
        self.assertIn("model=gemini-synthetic", self.comments[0]["body"])
        self.assertEqual(self.calls, ["pending", "dispatch", "comment", "merge", "MERGED", "tree", "success"])

    def test_s5_mail(self):
        mail = self.success(task_file=True)
        for text in (f"gate_run={RUN}", f"merge_commit={SQUASH}", f"tree={TREE}",
                     "test (ubuntu-latest, py3.9) 17s", "test (ubuntu-latest, py3.12) 23s"):
            self.assertIn(text, mail)
        for family, model in REVIEWERS:
            line = f"family={family} range={BASE}..{HEAD} diff={DIGEST} verdict=review-{family}.json model={model}"
            self.assertIn(line, mail)
            self.assertIn(line, self.comments[0]["body"])
        path, = self.state.rglob("*.mail")
        self.assertEqual(path.read_text(encoding="utf-8"), mail)
        self.assertNotIn(str(self.root), mail)

    def test_s6_failed_merge(self):
        self.merge_result = "failed"
        self.refuse("merge_failed")

    def test_s6_open_after_merge(self):
        self.merge_result = "open"
        self.refuse("merge_unverified")

    def test_s6_wrong_merge_tree(self):
        self.merged_tree = OTHER
        self.refuse("merge_tree_mismatch")

    def test_s6_wrong_merge_parent(self):
        self.parent = OTHER
        self.refuse("merge_parent_mismatch")

    def test_s6_interrupted_after_pending_with_closed_pr(self):
        self.interrupt_at("gate")
        self.prs[7] = None
        self.refuse("pr_not_open")
        self.assertEqual(self.merges, [])

    def test_s6_interrupted_after_comment(self):
        self.interrupt_at("comment")
        self.success()
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(len(self.dispatches), 1)

    def test_s6_interrupted_merge_still_open(self):
        self.interrupt_at("merge")
        self.refuse("merge_unverified")
        self.assertEqual(len(self.merges), 1)

    def test_s6_interrupted_after_merge(self):
        self.interrupt_at("after_merge")
        mail = self.success()
        self.assertEqual(mail, self.success())
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.calls.count("success"), 1)

    def test_s7_main_moves(self):
        self.on_comment = lambda: setattr(self, "main", OTHER)
        self.refuse("main_moved")
        self.assertEqual(self.merges, [])

    def test_s7_head_moves(self):
        self.on_comment = lambda: self.prs.update({7: OTHER})
        self.refuse("pr_head_mismatch")
        self.assertEqual(self.merges, [])

    def test_s7_concurrent_invocation(self):
        def contender():
            result = self.invoke()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ship_busy", result.stderr)

        self.on_comment = contender
        self.success()
        self.assertEqual(len(self.dispatches), 1)
        self.assertEqual(len(self.merges), 1)
        self.assertEqual(self.calls.count("failure"), 0)

    def hold_lock(self):
        directory = self.state / accept_core._canonical_sha256(REPO)
        directory.mkdir(parents=True, exist_ok=True)
        holder = open(directory / "repo.lock", "w")
        self.addCleanup(holder.close)
        fcntl.flock(holder, fcntl.LOCK_EX)
        return holder

    def test_s7_lock_freed_after_a_wait_uses_the_new_main(self):
        holder, waits = self.hold_lock(), []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                # The holder merged something before it released the lock.
                self.main = self.parent = self.run["head_sha"] = OTHER
                self.ancestry.add((BASE, OTHER))
                self.merge_bases[OTHER, HEAD] = BASE
                holder.close()

        with patch.object(ship.time, "sleep", sleep):
            self.success()
        self.assertEqual(len(waits), 2)
        self.assertEqual(self.dispatches, [{"base_sha": OTHER, "head_shas": HEAD}])
        self.assertEqual([path.name for path in self.state.rglob("main-*.lock")], [f"main-{OTHER}.lock"])

    def test_s7_lock_wait_ends_at_the_timeout(self):
        self.hold_lock()
        clock = [0.0]

        def sleep(seconds):
            clock[0] += max(seconds, 0.25)

        with patch.object(ship.time, "sleep", sleep), patch.object(ship.time, "monotonic", lambda: clock[0]):
            result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn("ship_busy", result.stderr)
        self.assertEqual(clock[0], 1.0)
        self.assertEqual(self.calls, [])

    def test_s7_check_only_does_not_wait_for_the_lock(self):
        self.hold_lock()
        with patch.object(ship.time, "sleep", side_effect=AssertionError("waited")):
            result = self.invoke(check_only=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ship_busy", result.stderr)

    def unknown_merge(self, *, merged_on_read=None, line=True):
        """End merge-pr.sh without an answer. The squash lands before the given read, if any."""
        self.merge_result = "open"
        events, run, gh = [], self.fake_run, self.gh

        def fake_run(argv, **kwargs):
            result = run(argv, **kwargs)
            if str(argv[0]).endswith("merge-pr.sh") and "--run" in argv and self.merge_result == "open":
                events.append("merge")
                text = "merge-pr: squash merge outcome unknown for PR 7; inspect main and PR merge status\n"
                return subprocess.CompletedProcess(argv, 9, b"notice\n" + text.encode() if line else b"notice\n", b"")
            return result

        def read(args, payload):
            if events and args[1] == f"repos/{REPO}/pulls/7":
                events.append("read")
                if events.count("read") == merged_on_read:
                    self.merged, self.main = True, SQUASH
            return gh(args, payload)

        self.fake_run, self.gh = fake_run, read
        return events

    def sleeping(self, events):
        return patch.object(ship.time, "sleep", lambda seconds: events.append("sleep"))

    def journal(self):
        path, = self.state.rglob(f"ship-{HEAD}.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def test_s6_unknown_outcome_merged_on_either_read(self):
        for read, expected in ((1, ["merge", "read"]), (2, ["merge", "read", "sleep", "read"])):
            with self.subTest(read=read):
                self.state = self.root / f"ship-{read}"
                self.merged, self.main = False, MAIN
                self.merges.clear()
                run, gh = self.fake_run, self.gh
                events = self.unknown_merge(merged_on_read=read)
                with self.sleeping(events):
                    self.success()
                self.assertEqual(events[:len(expected)], expected)
                self.assertEqual((events.count("merge"), len(self.merges)), (1, 1))
                self.assertEqual(self.journal()["phase"], "complete")
                self.fake_run, self.gh = run, gh

    def test_s6_unknown_outcome_open_twice_allows_the_retry(self):
        events = self.unknown_merge()
        with self.sleeping(events):
            self.refuse("merge_failed")
        self.assertEqual(events, ["merge", "read", "sleep", "read"])
        self.assertEqual(self.journal()["phase"], "commented")
        self.merge_result = "merged"
        self.success()
        self.assertEqual((len(self.merges), len(self.dispatches)), (2, 1))

    def test_s6_unknown_outcome_interrupted_after_one_open_read(self):
        events = self.unknown_merge()
        with patch.object(ship.time, "sleep", side_effect=Interrupted()), self.assertRaises(Interrupted):
            self.invoke()
        self.assertEqual((self.journal()["phase"], events), ("merging", ["merge", "read"]))
        # The resumed run reads twice again before it calls the script.
        self.merge_result, order = "merged", []
        with patch.object(ship.time, "sleep", lambda seconds: order.append((events.count("read"), len(self.merges)))):
            self.success()
        self.assertEqual((order, len(self.merges)), ([(2, 1)], 2))

    def test_s6_exit_without_the_unknown_line_is_a_known_failure(self):
        events = self.unknown_merge(line=False)
        with self.sleeping(events):
            self.refuse("merge_failed")
        self.assertEqual(events, ["merge", "read"])
        self.assertEqual(self.journal()["phase"], "commented")

    def test_s8_check_only_would_merge(self):
        self.assertEqual(self.success(check_only=True), "would_merge\n")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.state.exists())

    def test_s8_check_only_checks_recorded_gate(self):
        self.interrupt_at("gate")
        calls = self.calls[:]
        before = {path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}
        self.assertEqual(self.success(check_only=True), "would_merge\n")
        self.gate_tree = OTHER
        result = self.invoke(check_only=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("gate_tree_mismatch", result.stderr)
        self.assertEqual(self.calls, calls)
        self.assertEqual({path: path.read_bytes() for path in self.state.rglob("*") if path.is_file()}, before)
