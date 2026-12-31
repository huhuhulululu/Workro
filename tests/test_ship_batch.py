"""One call lands several pull requests as one batch. Git is real, GitHub is the fake of the landing tests."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests import _helpers_ship as test_ship
from tests.test_batch_proof import REPO, RUN, BatchWorld
from tests.test_ship_read_retry import Clock
from workro import accept_core, entry_ship, ship, ship_batch

FORBIDDEN = b"remote: Permission to the repository denied.\nfatal: The requested URL returned error: 403"


class Killed(BaseException):
    """The process is gone. Nothing of it runs any more."""


class Hub(BatchWorld):
    """The fake GitHub with the lists, checks, signatures, gates and merges that a whole call needs."""

    def __init__(self, case):
        super().__init__(case)
        self.count = dict.fromkeys(("push", "pull", "gate", "merge"), 0)
        self.signatures, self.checks, self.runs = {}, {}, {}
        self.threads = {}
        self.thread_reads = []
        self.sign_batch, self.conclusion, self.gate_tree, self.push_error = True, "success", None, None
        self.gate_status, self.closed_filler, self.after, self.kill = "completed", 0, {}, None

    def event(self, name):
        """Something has happened. Let the test change the world, or kill the call."""
        self.after.pop(name, lambda: None)()
        if self.kill == name:
            self.kill = None
            raise Killed

    def batch(self):
        return max(number for number in self.prs if number >= 90)

    def move(self, number, commit):
        self.git("update-ref", f"refs/pull/{number}/head", commit)
        self.prs[number]["head"]["sha"] = commit

    def run(self, argv, **kwargs):
        argv = [str(arg) for arg in argv]
        done = subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[0] == str(ship.MERGE_SCRIPT):
            if "--pre-check-only" not in argv:
                self.count["merge"] += 1
                self.event("before_merge")
                number, head = int(argv[3]), argv[4]
                tree, main = self.git("merge-tree", "--write-tree", "main", head), self.git("rev-parse", "main")
                merge = self.join(tree, main)
                self.main(merge)
                self.prs[number].update(state="closed", merged=True, merged_at="2025-01-01T00:00:00Z",
                                        merge_commit_sha=merge)
                self.event("merge")
            return done
        if argv[:3] == ["gh", "run", "download"]:
            main, head = self.runs[int(argv[3])]
            tree = self.gate_tree or self.git("merge-tree", "--write-tree", main, head)
            Path(argv[argv.index("-D") + 1], "merge-gate-record").write_text(
                f"{tree}\n7 passed in 1.00s\n3 passed in 2.00s\nleak=0\nsuite_seconds=3\n", encoding="utf-8")
            return done
        if argv[0] == "git" and "push" in argv:
            self.event("build")
            self.count["push"] += 1
            self.pushed = argv
            if self.push_error:
                return subprocess.CompletedProcess(argv, 128, b"", self.push_error)
            result = super().run(argv, **kwargs)
            self.event("push")
            return result
        return super().run(argv, **kwargs)

    def answer(self, path, body):
        page, plain = int(path.partition("&page=")[2] or 1), path.partition("?")[0]
        kind, _, rest = plain.partition("/")
        if path == "user":
            return dict(login="operator", type="User")
        if plain == "pulls" and body:
            self.count["pull"] += 1
            number = max([89, *self.prs]) + 1
            self.pull(number, self.git("rev-parse", f"refs/heads/{body['head']}"), ref=body["head"])
            self.prs[number].update(title=body["title"], body=body["body"], draft=body["draft"])
            self.event("pull")
            return self.prs[number]
        if plain == "pulls":
            state = path.partition("state=")[2].partition("&")[0]
            rows = [pr for pr in self.prs.values() if pr["state"] == state]
            other = dict(number=1, state=state, merged_at=None, head=dict(ref="topic", repo=dict(full_name=REPO)))
            return ([other] * (self.closed_filler if state == "closed" else 0) + rows)[(page - 1) * 100:page * 100]
        if kind == "commits" and plain.endswith("/statuses"):
            return [dict(context=name, state=state, creator=dict(login="reviewer", type="User"))
                    for name, state in self.signatures.get(rest[:40], {}).items()]
        if kind == "statuses":
            return body
        if plain.endswith("/dispatches"):
            self.count["gate"] += 1
            run = 700 + self.count["gate"]
            self.runs[run] = (body["inputs"]["base_sha"], body["inputs"]["head_shas"])
            self.event("dispatch")
            return dict(workflow_run_id=run)
        if plain.startswith("actions/runs/"):
            self.event("gate")
            run, name = int(plain.rpartition("/")[2]), dict(full_name=REPO)
            return dict(id=run, head_sha=self.runs[run][0], head_branch="main", run_attempt=1, repository=name,
                        head_repository=name, path=ship.WORKFLOW, event="workflow_dispatch", status=self.gate_status,
                        conclusion=self.conclusion)
        if plain == "graphql":
            values = body["variables"]
            number = values.get("pr") or int(values["prId"][5:])
            head = self.prs[number]["head"]["sha"]
            if "reviewThreads" in body["query"]:
                self.thread_reads.append(number)
                threads = self.threads.get(number, dict(totalCount=0, nodes=[]))
                return dict(data=dict(repository=dict(pullRequest=dict(
                    headRefOid=head, isDraft=self.prs[number].get("draft", False), reviewThreads=threads))))
            if "pr" in values:
                return dict(data=dict(repository=dict(pullRequest=dict(
                    id=f"node-{number}", headRefOid=head, isInMergeQueue=False, isMergeQueueEnabled=False,
                    autoMergeRequest=None))))
            state = self.checks.get("batch" if number >= 90 else number, "SUCCESS")
            nodes = [dict(__typename="CheckRun", name=f"test (ubuntu-latest, py{minor})", conclusion=state,
                          status="COMPLETED" if state else "IN_PROGRESS", isRequired=True,
                          startedAt="2025-01-01T00:00:00Z", completedAt="2025-01-01T00:00:17Z") for minor in ("3.9", "3.12")]
            contexts = dict(contexts=dict(nodes=nodes, pageInfo=dict(hasNextPage=False)))
            commit = dict(oid=head, statusCheckRollup=contexts)
            return dict(data=dict(node=dict(headRefOid=head, commits=dict(nodes=[dict(commit=commit)]))))
        if kind == "issues" and body:
            number = int(rest.split("/")[0])
            rows = self.comments.setdefault(number, [])
            rows.append(dict(body, id=len(rows) + 1, user=dict(login="operator")))
            if number >= 90 and self.sign_batch and "workro-signature-request" in body["body"]:
                self.sign(self.prs[number]["head"]["sha"], "88/review", "88/blind")
            return rows[-1]
        return super().answer(path, body)

    def sign(self, head, *names, state="success"):
        self.signatures.setdefault(head, {}).update(dict.fromkeys(names, state))


class ShipBatchTests(unittest.TestCase):
    evidence = test_ship.ShipTestBase.evidence

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.hub, self.clock = Hub(self), Clock()
        config, gate = self.root / "config", self.root / "deploy/state/deploy-main"
        config.mkdir()
        gate.mkdir(parents=True)
        (gate / "trusted-actors").write_text("operator\nreviewer\n", encoding="utf-8")
        (gate / "trusted-actors").chmod(0o600)
        (config / "local-exec.json").write_text(json.dumps(
            dict(repos={REPO: str(self.hub.engine)}, repo_push_urls={REPO: self.hub.origin.as_uri()})), encoding="utf-8")
        for item in (patch.object(test_ship, "REPO", REPO), patch.object(ship, "time", self.clock),
                     patch.object(ship_batch, "time", self.clock),
                     patch.dict(os.environ, HOME=str(self.root), WORKRO_CONFIG_DIR=str(config),
                                WORKRO_DEPLOY_ROOT=str(self.root / "deploy"))):
            item.start()
            self.addCleanup(item.stop)
        self.tasks, self.lines = {}, []
        for number, name, risk in ((7, "a", "high"), (8, "b", "normal")):
            self.member(number, name, risk)

    def member(self, number, name, risk="normal", files=None):
        head = self.hub.commit(files or {name: f"{name}\n"}, self.hub.start)
        self.hub.pull(number, head)
        self.hub.sign(head, "88/review", *(["88/blind"] if risk == "high" else []))
        diff = RUN(["git", "-C", str(self.hub.origin), *accept_core.diff_digest_args(self.hub.start, head)],
                   env=accept_core._clean_git_env(), check=True, capture_output=True).stdout
        self.tasks[number] = dict(self.evidence(number, head, risk, base=self.hub.start,
                                                diff=hashlib.sha256(diff).hexdigest()),
                                  allowed_files=sorted(files or [name]))
        return head

    def call(self, *arguments, timeout=7200):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ["--repo", REPO, "--engine", str(self.hub.engine), "--state-dir", str(self.root / "ship"),
                "--timeout", str(timeout), "--poll-interval", "10", *arguments]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = ship.main(argv)
        self.stdout, self.lines = stdout.getvalue(), stderr.getvalue().splitlines()
        return code

    def land(self, *numbers, **options):
        arguments = ["--check-only"] if options.pop("check_only", False) else []
        for number in numbers or (7, 8):
            path = self.root / f"task-{number}.json"
            path.write_text(json.dumps(self.tasks[number]), encoding="utf-8")
            arguments += ["--batch", str(path)]
        return self.call(*arguments, **options)

    def alone(self, number):
        task = self.tasks[number]
        arguments = ["--pr", str(number), "--head", task["head"], "--base-sha", task["base_sha"], "--risk", task["risk"],
                     "--engine-state-dir", task["engine_state_dir"]]
        for name, values in (("--allowed-file", task["allowed_files"]), ("--verdict", task["verdicts"])):
            for value in values:
                arguments += [name, value]
        return self.call(*arguments)

    def counts(self):
        return tuple(self.hub.count.values())  # Pushes, pull requests, gates and merges.

    def refused(self, reason, counts=(0, 0, 0, 0), numbers=(), **options):
        self.assertEqual(self.land(*numbers, **options), 1)
        self.assertEqual(self.lines[-1], f"workro-ship: {reason}")
        self.assertEqual(self.counts(), counts)

    def closed(self, reason, counts=(1, 1, 1, 0)):
        """The call ends with this reason and a closed batch, and the same members are refused before a push."""
        self.refused(reason, counts)
        number = self.hub.batch()
        self.assertEqual((self.hub.prs[number]["state"], self.hub.prs[number]["merged"]), ("closed", False))
        self.assertIn(f"原因：{reason.split()[0]}。", self.hub.comments[number][-1]["body"])
        self.assertEqual(self.land(), 1)
        self.assertEqual(self.counts(), counts)
        return number

    def assert_landed(self, *numbers):
        for number in numbers:
            landing = ship.find_landing(ship.Hosted(REPO), str(self.hub.engine), self.tasks[number]["head"])
            self.assertEqual(landing.commit, self.hub.git("rev-parse", "main"))
            self.assertEqual((self.hub.prs[number]["state"], self.hub.comments.get(number, [])), ("open", []))

    def test_two_members_land_with_one_gate(self):
        seen = []
        self.hub.after["dispatch"] = lambda: seen.append(self.hub.comments.get(90))
        self.assertEqual(self.land(), 0, self.lines)
        self.assertEqual((self.counts(), seen), ((1, 1, 1, 1), [None]))
        merge = self.hub.git("rev-parse", "main")
        for line in ("batch=90", "gate_run=701", f"merge_commit={merge}"):
            self.assertIn(line, self.stdout.splitlines())
        pull, tip = self.hub.prs[90], self.hub.prs[90]["head"]["sha"]
        self.assertEqual((pull["head"]["ref"], pull["draft"], pull["title"]), (f"workro/batch-{tip}", False, "合批上线：#7、#8"))
        for number in (7, 8):
            self.assertIn(f"#{number}，头提交 {self.tasks[number]['head']}", pull["body"])
        self.assertFalse({"--force", "-f"} & set(self.hub.pushed) or self.hub.pushed[-1].startswith("+"))
        self.assertEqual(self.hub.git("show", f"{merge}:a", f"{merge}:b"), "a\nb")
        self.assert_landed(7, 8)
        self.refused("head_landed #7", (1, 1, 1, 1))

    def test_four_members_and_the_same_commit_again(self):
        for number, name in ((9, "c"), (10, "d")):
            self.member(number, name)
        self.hub.kill = "push"
        with self.assertRaises(Killed):
            self.land(10, 7, 9, 8)
        branch = self.hub.pushed[-1]
        # The branch is there already with the same commit, so the next call uses it.
        self.assertEqual(self.land(10, 7, 9, 8), 0)
        self.assertEqual((self.hub.pushed[-1], self.counts()), (branch, (2, 1, 1, 1)))
        self.assert_landed(7, 8, 9, 10)

    def test_size_and_arguments(self):
        for numbers in ((7,), (7, 8, 9, 10, 11)):
            for number in numbers:
                self.tasks.setdefault(number, dict(self.tasks[7], pr=number))
            self.refused("invalid_batch_size", numbers=numbers)
        self.refused("duplicate_queued_head", numbers=(7, 7))
        self.assertEqual(self.hub.reads, [])
        for extra in (["--pr", "7"], ["--queued", "x"], ["--verdict", "x"], ["--task-file", "x"], ["--risk", "high"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                self.call("--batch", "x", "--batch", "y", *extra)
        with self.assertRaises(SystemExit):
            self.call()

    def run_member(self, number, name="b", risk="normal", files=None):
        """Member evidence under run-<n>/engine, like a signed run waiting in the queue."""
        head = self.hub.commit(files or {name: f"{name}\n"}, self.hub.start)
        self.hub.pull(number, head)
        self.hub.sign(head, "88/review", *(["88/blind"] if risk == "high" else []))
        diff = RUN(["git", "-C", str(self.hub.origin), *accept_core.diff_digest_args(self.hub.start, head)],
                   env=accept_core._clean_git_env(), check=True, capture_output=True).stdout
        self.tasks[number] = dict(self.evidence(number, head, risk, base=self.hub.start,
                                                diff=hashlib.sha256(diff).hexdigest(), child_run=f"run-{number}"),
                                  allowed_files=sorted(files or [name]))
        return head

    def test_member_stopped_before_push(self):
        self.run_member(8)
        (self.root / "run-8" / "stop").touch()
        self.refused("member_stopped #8")

    def test_stop_during_gate_closes_batch(self):
        self.run_member(8)
        self.hub.after["gate"] = lambda: (self.root / "run-8" / "stop").touch()
        self.closed("member_stopped #8")
        self.assertEqual(self.counts()[-1], 0)
        self.assertFalse(any(self.hub.prs[n]["merged"] for n in (7, 8)))

    def test_member_that_fails_ends_the_call_before_a_push(self):
        first, second = (self.tasks[number]["head"] for number in (7, 8))
        self.hub.signatures[second] = {}
        self.assertEqual(self.land(), 1)
        self.assertRegex(self.lines[-1], "^workro-ship: review_not_success #8 ")
        self.hub.sign(second, "88/review")
        for state, reason in (("FAILURE", "required_check_failed"), (None, "required_checks_not_green")):
            self.hub.checks[8] = state
            self.refused(f"{reason} #8")
        self.hub.checks.clear()
        self.hub.prs[7]["state"] = "closed"
        self.refused("queued_head_not_open #7")
        self.hub.prs[7]["state"] = "open"
        directory = Path(self.tasks[8]["engine_state_dir"])
        report = directory / self.tasks[8]["verdicts"][0]
        report.write_text(json.dumps(dict(json.loads(report.read_text(encoding="utf-8")), tip=first)), encoding="utf-8")
        self.refused("verdict_tip_mismatch #8")

    def test_conflict_names_the_pull_request(self):
        self.member(9, "a", files={"a": "other\n"})
        self.refused("batch_conflict #9", numbers=(7, 8, 9))

    def check_review_refusal(self, reason, *, draft=False, total=0, resolved=True):
        def change():
            self.hub.prs[8]["draft"] = draft
            self.hub.threads[8] = dict(totalCount=total, nodes=[dict(isResolved=resolved)] * min(total, 100))

        change()
        before = len(self.hub.thread_reads)
        self.refused(f"{reason} #8")
        self.hub.prs[8]["draft"] = False
        self.hub.threads[8] = dict(totalCount=100, nodes=[dict(isResolved=True)] * 100)
        self.hub.after["gate"] = change
        self.closed(f"{reason} #8")
        self.assertEqual(self.hub.thread_reads[before:].count(8), 3)

    def test_draft_member(self):
        self.check_review_refusal("pr_draft", draft=True)

    def test_unresolved_thread(self):
        self.check_review_refusal("unresolved_threads", total=1, resolved=False)

    def test_more_than_one_hundred_threads(self):
        self.check_review_refusal("too_many_threads", total=101)

    def test_unreadable_review_threads(self):
        for threads in (None, dict(totalCount=False, nodes=[]), dict(totalCount=1, nodes=[]),
                        dict(totalCount=1, nodes=[dict(isResolved=1)])):
            with self.subTest(threads=threads):
                self.hub.threads[7] = threads
                self.refused("threads_unverified #7 unreadable")

    def test_member_that_has_landed(self):
        self.hub.land(self.hub.chain(self.tasks[8]["head"]))
        self.refused("head_landed #8")

    def test_closed_batch_on_the_second_page(self):
        self.hub.closed_filler = 100
        tip = self.hub.chain(self.tasks[8]["head"])
        self.hub.pull(90, tip, ref=f"workro/batch-{tip}", state="closed")
        self.refused("in_closed_batch #8 batch #90")
        # A commit on top hides the members, but the batch still holds the head.
        self.hub.move(90, self.hub.commit({"extra": "x\n"}, tip))
        self.refused("in_closed_batch #8 batch #90")
        self.hub.faults = [("GET pulls.state=closed.*page=2", b"{}")]
        self.refused("pr_unverified unreadable")
        # Text and names prove nothing: another chain, a merged batch and an ordinary branch do not count.
        other = self.hub.chain(self.hub.member("x"))
        self.hub.pull(90, other, ref=f"workro/batch-{other}", state="closed")
        self.hub.pull(89, tip, ref="topic", state="closed")
        self.assertEqual(self.land(), 0, self.lines)

    def test_missing_right(self):
        self.hub.push_error = FORBIDDEN
        self.refused("batch_right_missing push", (1, 0, 0, 0))
        self.hub.push_error = b"fatal: the remote end hung up unexpectedly"
        self.refused("batch_push_failed", (2, 0, 0, 0))
        self.hub.push_error = None
        run = self.hub.run

        def no_right(argv, **kwargs):
            if argv[:3] == ["gh", "api", f"repos/{REPO}/pulls"]:
                return subprocess.CompletedProcess(argv, 1, b"", b"gh: Resource not accessible (HTTP 403)")
            return run(argv, **kwargs)

        with patch.object(subprocess, "run", no_right):
            self.refused("batch_right_missing pull_request", (3, 0, 0, 0))

    def test_lost_answer_of_the_new_pull_request(self):
        run = self.hub.run

        def lost(argv, **kwargs):
            result = run(argv, **kwargs)
            if argv[:3] == ["gh", "api", f"repos/{REPO}/pulls"]:
                return subprocess.CompletedProcess(argv, 1, b"", b"gh: Server Error (HTTP 502)")
            return result

        with patch.object(subprocess, "run", lost):
            self.assertEqual(self.land(), 0, self.lines)
        self.assertEqual(self.counts(), (1, 1, 1, 1))

    def test_check_only_changes_nothing(self):
        tip = self.hub.chain(self.hub.member("x"))
        self.hub.pull(90, tip, ref=f"workro/batch-{tip}")
        refs = self.hub.git("for-each-ref")
        self.assertEqual((self.land(check_only=True), self.stdout), (0, "would_merge\n"))
        self.assertEqual((self.counts(), self.hub.prs[90]["state"], self.hub.git("for-each-ref")), ((0, 0, 0, 0), "open", refs))
        self.assertEqual({path for _, path in self.hub.writes}, {"graphql"})
        self.assertFalse((self.root / "ship").exists())

    def test_kill_before_the_merge(self):
        for point, counts in (("build", (0, 0, 0)), ("push", (1, 0, 0)), ("pull", (1, 1, 0)), ("dispatch", (1, 1, 1)),
                              ("signature", (1, 1, 1)), ("before_merge", (1, 1, 1))):
            with self.subTest(point=point):
                self.setUp()
                self.hub.kill = point
                if point == "signature":
                    self.hub.sign_batch = False
                    self.clock.sleep = lambda seconds: self.hub.event("signature")
                with self.assertRaises(Killed):
                    self.land()
                self.assertEqual(self.counts()[:3], counts)
                self.assertEqual([pr["state"] for number, pr in self.hub.prs.items() if number >= 90], ["open"] * counts[1])
                self.clock.sleep = Clock.sleep.__get__(self.clock)
                self.assertEqual(self.alone(7), 0, self.lines)
                self.assertEqual([pr["state"] for number, pr in self.hub.prs.items() if number >= 90], ["closed"] * counts[1])
                self.assertEqual(self.alone(8), 0, self.lines)
                self.assertTrue(self.hub.prs[7]["merged"] and self.hub.prs[8]["merged"])

    def test_kill_after_the_merge(self):
        self.hub.kill = "merge"
        with self.assertRaises(Killed):
            self.land()
        self.assertEqual((self.alone(7), self.lines[-1]), (1, "workro-ship: head_landed"))
        self.refused("head_landed #7", (1, 1, 1, 1))
        self.assert_landed(7, 8)

    def test_failed_gate(self):
        self.hub.conclusion = "failure"
        self.closed("gate_failed")
        self.hub.conclusion = "success"
        self.assertEqual((self.alone(7), self.alone(8)), (0, 0), self.lines)

    def test_red_required_check(self):
        self.hub.checks["batch"] = "FAILURE"
        self.closed("required_check_failed")

    def test_refused_signature(self):
        self.hub.sign_batch = False
        self.hub.after["dispatch"] = lambda: self.hub.sign(self.hub.prs[90]["head"]["sha"], "88/review", state="failure")
        self.closed("signature_refused rejected")

    def test_no_signature_in_time(self):
        self.hub.sign_batch = False
        self.closed("signature_timeout")
        self.assertEqual(self.clock.now, ship_batch.SIGNATURE_SECONDS)
        self.assertEqual(sum("workro-signature-request" in row["body"] for row in self.hub.comments[90]), 1)

    def test_time_limit_of_the_call_is_the_shorter_one(self):
        self.hub.sign_batch = False
        self.refused("signature_timeout", (1, 1, 1, 0), timeout=50)
        self.assertEqual(self.clock.now, 50)

    def test_gate_that_does_not_end(self):
        self.hub.gate_status = "in_progress"
        self.refused("gate_timeout", (1, 1, 1, 0), timeout=50)
        self.assertEqual(self.hub.prs[90]["state"], "closed")

    def test_signature_in_the_last_moment(self):
        self.hub.sign_batch = False
        sleep = self.clock.sleep

        def signed_late(seconds):
            sleep(seconds)
            if self.clock.now >= 45:
                self.hub.sign(self.hub.prs[90]["head"]["sha"], "88/review", "88/blind")

        with patch.object(self.clock, "sleep", signed_late):
            self.assertEqual(self.land(timeout=50), 0, self.lines)

    def test_member_moves_during_the_gate(self):
        self.hub.after["gate"] = lambda: self.hub.move(8, self.hub.member("more", self.tasks[8]["head"]))
        self.closed("queued_head_not_open #8")

    def test_member_is_closed_during_the_gate(self):
        self.hub.after["gate"] = lambda: self.hub.prs[7].update(state="closed")
        self.closed("queued_head_not_open #7")

    def test_member_loses_its_signature_during_the_gate(self):
        self.hub.after["gate"] = lambda: self.hub.sign(self.tasks[7]["head"], "88/blind", state="failure")
        self.assertEqual(self.land(), 1)
        self.assertRegex(self.lines[-1], "^workro-ship: blind_not_success #7 ")
        self.assertEqual((self.counts(), self.hub.prs[90]["state"]), ((1, 1, 1, 0), "closed"))
        self.hub.sign(self.tasks[7]["head"], "88/blind")
        self.refused("in_closed_batch #7 batch #90", (1, 1, 1, 0))

    def test_main_moves_during_the_gate(self):
        self.hub.after["gate"] = lambda: self.hub.main(self.hub.commit({"later": "x\n"}, self.hub.start))
        self.closed("main_moved")

    def test_push_or_update_of_the_branch(self):
        for change in ("push", "update"):
            with self.subTest(change=change):
                self.setUp()

                def moved():
                    tip = self.hub.prs[90]["head"]["sha"]
                    later = self.hub.commit({"later": "x\n"}, self.hub.start)
                    if change == "update":
                        self.hub.main(later)
                    self.hub.move(90, self.hub.chain(later, start=tip) if change == "update"
                                  else self.hub.commit({"extra": "x\n"}, tip))

                self.hub.after["gate"] = moved
                self.closed("pr_head_mismatch")

    def test_link_with_another_change_or_another_gate_tree(self):
        self.hub.gate_tree = "1" * 40
        self.closed("gate_tree_mismatch")
        self.setUp()
        build = ship_batch.build

        def tampered(snapshot, main, tasks):
            tip, _ = build(snapshot, main, tasks)
            parents = snapshot.git("rev-parse", f"{tip}^@").split()
            tree = snapshot.git("rev-parse", f"{parents[0]}^{{tree}}").strip()  # The last link drops its member.
            commit = snapshot.git("-c", "user.name=t", "-c", "user.email=t", "commit-tree", tree,
                                  "-p", parents[0], "-p", parents[1], "-m", "x").strip()
            return commit, tree

        with patch.object(ship_batch, "build", tampered):
            self.refused("batch_link_tree", (1, 1, 1, 0))
        self.assertEqual(self.hub.prs[90]["state"], "closed")

    def test_unclear_merge_is_not_closed_until_it_is_settled(self):
        self.hub.after["before_merge"] = lambda: (_ for _ in ()).throw(OSError("lost"))
        pull_info = ship.Hosted.pull_info

        def unread(hosted, number, **options):
            if self.hub.count["merge"]:
                raise ship.ReadFailed("pr_unverified", "server_error")
            return pull_info(hosted, number, **options)

        with patch.object(ship.Hosted, "pull_info", unread):
            self.refused("merge_unknown", (1, 1, 1, 1))
            self.assertEqual(self.hub.prs[90]["state"], "open")
            self.refused("merge_unknown", (1, 1, 1, 1))
        # The merge did not happen, so the next call closes the batch and lands its own pull request.
        self.assertEqual(self.alone(8), 0, self.lines)
        self.assertEqual((self.hub.prs[90]["state"], self.hub.prs[90]["merged"]), ("closed", False))

    def test_single_call_finds_an_open_batch(self):
        tip = self.hub.chain(self.tasks[8]["head"])
        self.hub.pull(90, tip, ref=f"workro/batch-{tip}")
        self.hub.pull(91, tip, ref=f"workro/batch-{tip}", repo="other/project")
        self.hub.pull(92, tip, ref="workro/batch-proof-impl")
        self.hub.pull(93, tip, ref=f"workro/batch-{tip}")
        self.hub.prs[93]["base"]["ref"] = "other"
        for fault, line in ((("PATCH pulls/90", None), "server_error"), (("PATCH pulls/90", b"{}"), "unreadable"),
                            (("GET pulls/90", None), "server_error")):
            self.hub.faults = [fault] * 5
            self.assertEqual((self.alone(7), self.lines[-1]), (1, f"workro-ship: pr_unverified {line}"))
            self.assertEqual(entry_ship._repeat_mode(self.lines[-1] + "\n"), "wait")
        self.assertEqual((self.counts(), self.hub.prs[90]["state"]), ((0, 0, 0, 0), "open"))
        self.assertEqual(self.alone(7), 0, self.lines)
        self.assertEqual((self.hub.prs[90]["state"], self.hub.prs[91]["state"]), ("closed", "open"))
        self.assertEqual([self.hub.prs[n]["state"] for n in (92, 93)], ["open", "open"])
        self.assertEqual([line for line in self.lines if "batch_closed" in line], ["workro-ship: batch_closed #90"])
        self.assertEqual(self.counts(), (0, 0, 1, 1))

    def test_refused_close_can_be_waited_for(self):
        tip = self.hub.chain(self.tasks[8]["head"])
        self.hub.pull(90, tip, ref=f"workro/batch-{tip}")
        run = self.hub.run

        def no_right(argv, **kwargs):
            if "PATCH" in argv:
                return subprocess.CompletedProcess(argv, 1, b"", b"gh: Resource not accessible (HTTP 403)")
            return run(argv, **kwargs)

        with patch.object(subprocess, "run", no_right):
            self.assertEqual(self.alone(7), 1)
        self.assertEqual(self.lines, ["workro-ship: batch_still_open #90 refused_credentials",
                                      "workro-ship: pr_unverified no_answer"])
        self.assertEqual(entry_ship._repeat_mode(self.lines[-1] + "\n"), "wait")

    def test_failed_look_is_not_an_empty_list(self):
        for output, kind in ((None, "server_error"), (b"{}", "unreadable"), (b"<html>", "unreadable"), (b"[1]", "unreadable"),
                             (b'[{"number": 90}]', "unreadable"), (b'[{"number": 90, "state": "closed"}]', "unreadable")):
            with self.subTest(output=output):
                self.hub.faults = [("GET pulls.state=open", output)] * 5
                self.assertEqual((self.alone(7), self.lines[-1]), (1, f"workro-ship: pr_unverified {kind}"))
                self.assertEqual(entry_ship._repeat_mode(self.lines[-1] + "\n"), "wait")
                self.assertEqual(self.lines, self.lines[-1:])
                self.hub.faults = [("GET pulls.state=open", output)] * 5
                self.refused(f"pr_unverified {kind}")
                self.hub.faults = []
        self.assertEqual(self.counts(), (0, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
