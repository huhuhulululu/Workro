"""Shared helpers, constants, and base fixture class for `workro-ship` tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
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
from workro import accept_core, accept_store, ship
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




class Clock:
    """Replace the clock and the pause of ship."""

    def __init__(self):
        self.now, self.pauses = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


class ShipTestBase(unittest.TestCase):
    """Shared ship harness without test_* methods."""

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
        self.merge_output = b""
        self.merge_stderr = b""
        self.merge_exit = 0
        self.merge_window = 0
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
        self.head_pulls = {}

    def evidence(self, pr, head, risk, *, base=BASE, diff=DIGEST, child_run=None):
        directory = self.root / child_run / "engine" if child_run else self.root / f"evidence-{pr}"
        prefix = f"{child_run}-rev" if child_run else "review"
        ledger = Ledger(str(directory))
        binding = dict(repo=REPO, commit=base, sha=head, diff_sha256=diff, risk=risk)
        ledger.append(dict(binding, type="accept", node="writer", node_type="implement",
                           status="accepted", family="openai", model="gpt-synthetic"))
        if risk == "high" and not any(e["type"] == "handover" for e in ledger.read_events()):
            _seed_review_split(ledger, REPO, "writer", [f"{prefix}-{family}" for family, _ in REVIEWERS])
        verdicts = []
        for family, model in REVIEWERS:
            node = f"{prefix}-{family}"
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

    def invoke(self, *, queue=False, task_file=False, check_only=False, poll_interval=0):
        task = self.task
        args = [str(COMMAND), "--repo", REPO, "--engine", str(self.engine), "--state-dir", str(self.state),
                "--pr", str(task["pr"]), "--head", task["head"], "--risk", task["risk"],
                "--engine-state-dir", task["engine_state_dir"], "--poll-interval", str(poll_interval), "--timeout", "1"]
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
                patch.object(ship, "MERGE_OUTCOME_SECONDS", self.merge_window), \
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
            self.interrupt("before_merge")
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
            if self.merge_exit is None:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            code = self.merge_exit or int(self.merge_result == "failed")
            return subprocess.CompletedProcess(argv, code, self.merge_output, self.merge_stderr)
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
        if args[0] == "diff-tree":
            self.assertIn(args[-2:], [[task["base_sha"], task["head"]] for task in (self.task, self.queued)])
            return DIFF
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
        if endpoint == "pulls":
            return []  # No batch is open.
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
        if endpoint.startswith("commits/") and endpoint.endswith("/pulls"):
            page = int(args[1].split("&page=")[1])
            return self.head_pulls.get(endpoint.split("/")[1], [])[(page - 1) * 100:page * 100]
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
                page = int(args[1].split("&page=")[1])
                return self.comments[(page - 1) * 100:page * 100]
            self.interrupt("before_comment")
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
        if preflight:
            before = self.state.exists(), set(self.state.rglob("*"))
            check = self.invoke(check_only=True, **options)
            self.assertEqual((self.state.exists(), set(self.state.rglob("*"))), before)
        result = self.invoke(**options)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(reason, result.stderr)
        self.assertNotIn("success", self.calls)
        if preflight:
            self.assertEqual((check.returncode, check.stderr), (result.returncode, result.stderr))
            self.assertEqual(self.calls, [])
            # A refused real run leaves its lock files and no record.
            self.assertEqual({path.name for path in self.state.rglob("*") if path.is_file()},
                             {"repo.lock", f"main-{self.main}.lock"})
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
        diff = self.git_command(*accept_core.diff_digest_args(base, head))
        self.task = self.evidence(7, head, "high", base=base, diff=hashlib.sha256(diff).hexdigest())
        self.gate_tree = self.merged_tree = self.git_merge(main, head)
        if queued is not None:
            self.prs[6] = queued
            diff = self.git_command(*accept_core.diff_digest_args(base, queued))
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

    def landed(self, *, tree=None, reset=None):
        """Bind a reviewed head whose batch can land. Return the function that lands it."""
        self.init_real_git()
        base = self.git_change(CHANGE, "original\n", "item")
        self.git_command("checkout", "--detach", base)
        head = self.git_change(CHANGE, "reviewed change\n", "task change")
        self.set_real_binding(base, base, head)
        tip = self.git_merge_commit(self.git_merge(base, head), base, head)
        squash = self.git_command("commit-tree", tree or f"{tip}^{{tree}}", "-p", base, "-m", "batch").decode().strip()
        batch = dict(number=90, state="closed", merged=True, merged_at="2025-01-01T00:00:00Z", merge_commit_sha=squash,
                     base=dict(ref="main", repo=dict(full_name=REPO)),
                     head=dict(ref=f"workro/batch-{tip}", sha=tip, repo=dict(full_name=REPO)))
        self.git_command("checkout", "-B", "main", squash)
        after = self.git_change(CHANGE, reset, "restore") if reset else squash
        gh = self.gh

        def with_batch(args, payload):
            if args[1] == f"repos/{REPO}/pulls/90":
                return batch
            if args[1] == f"repos/{REPO}/git/commits/{squash}":
                return dict(sha=squash, parents=[dict(sha=base)],
                            tree=dict(sha=self.git_command("rev-parse", f"{squash}^{{tree}}").decode().strip()))
            return gh(args, payload)

        def land(at=None):
            self.head_pulls[at or head] = [batch]
            self.main = after

        self.gh = with_batch
        return land

    def assert_landed(self, **options):
        result = self.invoke(**options)
        self.assertEqual((result.returncode, result.stderr.splitlines()[-1]), (1, "workro-ship: head_landed"))
        self.assertEqual(self.merges, [])
        self.assertNotIn("failure", self.calls)

    def corrupt_record(self, field, value):
        self.interrupt_at("gate")
        path, = self.state.rglob(f"ship-{HEAD}.json")
        record = json.loads(path.read_text(encoding="utf-8"))
        target = record if field == "run_id" else record["binding"]
        target[field] = value
        path.write_text(json.dumps(record), encoding="utf-8")

    def lost_answer(self):
        self.merge_result, self.merge_exit = "open", 9
        self.merge_window = ship.MERGE_OUTCOME_SECONDS
        clock = Clock()
        timer = patch.object(ship, "time", clock)
        timer.start()
        self.addCleanup(timer.stop)
        return clock

    def other_pr(self):
        self.task = self.evidence(8, OTHER, "normal")
        self.prs[8] = OTHER

