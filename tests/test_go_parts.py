"""Each part of a split order is a run of its own. Real folders and locks, with stand-ins for the part processes."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from tests._helpers_cli_run import policy_docs, write_json_docs
from tests._helpers_s1b_entry import write_plan_specs
from workro import cli, entry, entry_parts, entry_sweep, entry_wait, host_reservations, notify
from workro.policy import policy_digest

REPO, PRODUCT = entry.GO_REPOS[0], "org/product"
FAN = [{"id": "a"}, {"id": "b"}, {"id": "c", "depends_on": ["a"]}]
CHAIN = [{"id": "a"}, {"id": "b", "depends_on": ["a"]}]
TWO = [{"id": "a"}, {"id": "b"}]
HEAD, OTHER_HEAD, MERGE, MAIN = "b" * 40, "c" * 40, "a" * 40, "1" * 40
GOAL = "Deliver äll parts.\r\nSecond line without an end"
PRS = {"a": 7, "b": 8, "c": 9}
REAL_SPLIT, WRITE_FOLDER = cli._GoDeps.split, entry_parts._write_folder


class Process:
    """A stand-in for a detached part. It holds the run lock until the test ends it."""
    def __init__(self, directory):
        self.code, self.lock = None, cli._GoRunLock(directory, create=False)

    def poll(self):
        return self.code

    def end(self):
        self.code = 0
        self.lock.__exit__()


class PartsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.cfg = self.root / "cfg"
        self.cfg.mkdir()
        self.specs, self.repo = FAN, REPO
        self.started, self.processes, self.steps, self.sent, self.splits, self.drives = [], {}, [], [], [], []
        self.sessions, self.subjects = {}, []
        self.pulls, self.contains, self.base_reads, self.on_start = {}, True, 0, lambda name: None
        done = dict(phase="handoff", status="done", reason="", next_command="", updates={})
        stubs = dict(
            checkout=lambda deps, repo: str(self.root), _handoff=lambda go, *a, **kw: dict(done),
            prepare_engine=lambda deps, *a, **kw: ("e" * 40, True), engine_commit=lambda deps, journal: "", base_sha=self.base_sha,
            base_contains=lambda deps, repo, base, commits: self.contains, split=lambda deps, *a: self.split(deps, *a), drive=self.drive,
            pull=lambda deps, repo, pr: self.pulls[pr], landing=lambda deps, repo, head: None,
            deploy=self.deploy, sleep=self.sleep, _ship=self.ship)
        policy_env = dict(WORKRO_CONFIG_DIR=str(self.cfg), WORKRO_STATE_DIR=str(self.root / "state"), ORCA_CLI_COMMAND="orca",
                          ORCA_AGENT_SESSION_ID="worker-1", ORCA_AGENT_SESSION_SPAWN_TOKEN="synthetic", HOME=str(self.root))
        for patch in (mock.patch.multiple(cli._GoDeps, **stubs), mock.patch.object(cli, "_scan_soon"),
                      mock.patch.object(cli._GoDeps, "_note_session_bot"),
                      # A run with parts waits for no files. That rule has an order of its own.
                      mock.patch.object(entry_wait, "_find_blockers", return_value={}),
                      mock.patch.object(notify, "subprocess", SimpleNamespace(
                          run=self.orca, TimeoutExpired=subprocess.TimeoutExpired)),
                      mock.patch.object(entry_sweep, "subprocess", SimpleNamespace(
                          Popen=self.popen, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT)),
                      mock.patch.object(cli.ship, "Hosted", return_value=mock.Mock(
                          host="example.invalid", api=lambda path, *, reason: self.pulls[int(path.split("/")[1])])),
                      mock.patch.dict(os.environ, policy_env)):
            patch.start()
            self.addCleanup(patch.stop)
        self.admit(True)

    def admit(self, flag):
        legacy, policy = policy_docs(PRODUCT)
        policy["repos"][PRODUCT]["no_self_merge"] = flag
        policy["sha256"] = policy_digest(policy)
        write_json_docs(self.cfg, {"config.json": {"legacy_repo_policy_path": "legacy-policy.json"},
                                   "legacy-policy.json": legacy, "repo-policy.json": policy})

    # Stand-ins for the engine, GitHub, Orca and time.
    def base_sha(self, repo):
        self.base_reads += 1
        return MAIN

    def split(self, deps, goal, repo, checkout, base, plan_dir, risk):
        run_dir = Path(goal).parent
        if "parent" in json.loads((run_dir / "journal.json").read_text()):
            return REAL_SPLIT(deps, goal, repo, checkout, base, plan_dir, risk)
        self.splits.append(run_dir.name)
        return write_plan_specs(plan_dir, [dict(spec, allowed_files=[f"src/{spec['id']}.py"]) for spec in self.specs])

    def drive(self, run, specs, journal):
        (spec,) = specs
        task = json.loads(Path(spec).read_text())["id"]
        self.drives.append(task)
        return [self.child(task, spec=spec, child_run=f"{run}-1", base_sha=journal["base_sha"], risk="normal")]

    def ship(self, run_dir, journal, *, deps):
        """End like entry_ship: a merge in the workflow repo, an open pull request in a product repo."""
        reason, merges = ("prs_open", {}) if journal["repo"] == PRODUCT else ("ok", {str(c["pr"]): MERGE for c in journal["children"]})
        deps.notify(run_dir, dict(phase="ship", repo=journal["repo"], state="succeeded", reason=reason,
                                        next_step=self.link(journal["children"][0]["pr"])), journal["origin"], "status")
        return dict(phase="ship", status="done", reason=reason, next_command="", updates=dict(merges=merges))

    def deploy(self, *args):
        raise AssertionError("deploy")

    def sleep(self, seconds):
        self.assertEqual(seconds, entry_parts.POLL_SECONDS)
        if not self.steps:
            raise AssertionError("the split order has nothing to wait for")
        self.steps.pop(0)()

    def popen(self, cmd, **options):
        run = cmd[cmd.index("--resume") + 1]
        name = next((name for name, directory in self.parts().items() if directory.name == run), "order")
        self.on_start(name)
        self.cmd, self.options = cmd, options
        self.started.append(name)
        if name == "order":
            return None  # The test resumes the order itself.
        self.sessions[name] = options["env"]["ORCA_AGENT_SESSION_ID"]
        self.processes[name] = Process(self.order.parent / run)
        self.addCleanup(self.processes[name].end)
        return self.processes[name]

    def orca(self, argv, **kwargs):
        value = lambda flag: argv[argv.index(flag) + 1]
        self.subjects.append(value("--subject"))
        self.sent.append(Path(value("--body-file")).read_text(encoding="utf-8"))
        return SimpleNamespace(returncode=0, stdout=b'{"ok": true}', stderr=b"")

    # What a test does.
    @staticmethod
    def link(pr, repo=PRODUCT):
        return f"https://example.invalid/{repo}/pull/{pr}"

    @staticmethod
    def child(name, **extra):
        return dict(task=name, pr=PRS[name], head=HEAD, **extra)

    def pull(self, name, **changes):
        self.pulls[PRS[name]] = dict(dict(state="open", merged=False, head=dict(sha=HEAD), base=dict(ref="main"),
                                          merge_commit_sha=None), **changes)

    def merge(self, name, head=HEAD, ref="main"):
        self.pull(name, state="closed", merged=True, head=dict(sha=head), base=dict(ref=ref), merge_commit_sha=MERGE)

    def go(self, *argv, session="worker-1"):
        out, self.err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, ORCA_AGENT_SESSION_ID=session), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err):
            cli.main(["go", *argv])
        return json.loads(out.getvalue().splitlines()[-1])

    def begin(self, origin="starter-1"):
        """Start the split order for `origin`. The later resumes run in another session."""
        doc = self.go(GOAL, "--repo", self.repo, session=origin)
        self.assertEqual(self.steps, [])
        return doc

    def killed(self, *argv):
        with self.assertRaises(KeyboardInterrupt):
            self.go(*argv or (GOAL, "--repo", self.repo))

    def resume(self, *options):
        doc = self.go("--resume", self.order.name, *options)
        self.assertEqual(self.steps, [])
        return doc

    @property
    def order(self):
        return next(path.parent for path in (self.root / "state" / "entry").glob("*/journal.json")
                    if "parent" not in json.loads(path.read_text()))

    def journal(self, directory=None):
        return json.loads(((directory or self.order) / "journal.json").read_text())

    def parts(self):
        return entry_parts.folders(self.journal())

    def write(self, name, **changes):
        directory = self.parts()[name]
        entry._write_json(directory / "journal.json", dict(self.journal(directory), **changes))
        if name in self.processes and changes["status"] != "running":
            self.processes[name].end()

    def land(self, name):
        self.write(name, phase="ship", status="done", reason="ok", children=[self.child(name)],
                   merges={str(PRS[name]): MERGE})

    def open(self, name):
        self.pull(name)
        self.write(name, phase="ship", status="done", reason="prs_open", children=[self.child(name)])

    def refuse(self, name, reason="checks_failed: ci"):
        self.write(name, phase="ship", status="refused", reason=reason)

    def run_part(self, name):
        """Do what the detached process does, in this process."""
        self.processes[name].lock.__exit__()
        try:
            return self.go("--resume", self.parts()[name].name, "--part", session=self.sessions[name])
        finally:
            self.processes[name].end()

    def sweep(self):
        old = time.time() - 400
        for path in (self.root / "state" / "entry").glob("*/*.json"):
            os.utime(path, (old, old))
        return self.go("--sweep", session="scan-1")

    def auto(self):
        return self.resume("--auto-resume", self.repo)

    @contextlib.contextmanager
    def registry_timeout(self, name, phase):
        announce = cli._GoDeps.announce_state_dir

        def busy(deps, path):
            directory = Path(path).parent
            if directory == self.parts().get(name) and self.journal(directory)["phase"] == phase:
                raise entry.PhaseRefused("awaiting_files", deps.resume_command())
            return announce(deps, path)

        with mock.patch.object(cli._GoDeps, "announce_state_dir", busy):
            yield

    def assert_open(self, doc):
        self.assertEqual((doc["phase"], doc["status"], doc["reason"]), ("drive", "waiting", "parts_open"), self.err.getvalue())

    def assert_done(self, doc):
        self.assertEqual((doc["phase"], doc["status"], doc["reason"]), ("ship", "done", "parts_done"), self.err.getvalue())

    def product(self, specs):
        self.repo, self.specs = PRODUCT, specs

    # Starting and landing.
    def test_third_part_starts_after_its_prerequisite_while_another_works(self):
        seen = []
        self.steps = [lambda: seen.append(list(self.started)), lambda: self.land("a"),
                      lambda: seen.append(list(self.started)), lambda: self.land("c"), lambda: self.land("b")]
        self.assert_done(self.begin())
        self.assertEqual(seen, [["a", "b"], ["a", "b", "c"]])
        order, part = self.journal(), self.journal(self.parts()["c"])
        self.assertEqual((order["children"], order["merges"], order["wave"], order["specs"]), ([], {}, 1, []))
        self.assertEqual((part["parent"], part["repo"], part["base_sha"], part["auto_resume"], part["origin"]),
                         (order["run"], REPO, "", True, "starter-1"))
        plan = json.loads((self.parts()["c"] / "plan" / "c.json").read_text())
        self.assertEqual((plan["depends_on"], "hard_deps" in plan), ([], False))
        self.assertEqual(self.cmd[-2:], [self.parts()["c"].name, "--part"])
        self.assertTrue(self.options["start_new_session"])
        self.assertEqual(self.options["stdout"].name, str(self.parts()["c"] / "resume.log"))
        self.assertEqual(self.options["env"]["ORCA_AGENT_SESSION_ID"], "starter-1")

    def test_finished_part_lands_beside_a_failed_one_and_resume_starts_only_that_one(self):
        self.steps = [lambda: (self.land("a"), self.refuse("b"))]
        doc = self.begin()
        self.assert_open(doc)
        self.assertEqual(self.started, ["a", "b", "c"])
        report = (self.order / "report.md").read_text()
        for name, directory in self.parts().items():
            self.assertIn(f"{name} (run {directory.name})", report)
        self.assertIn("ship refused checks_failed: ci, ended", report)
        self.assertEqual(doc["prs"], [self.link(7, REPO)])
        # The same need does not end the command again while another part works.
        self.steps = [lambda: self.refuse("b"), lambda: self.land("c")]
        self.assert_open(self.resume())
        self.steps = [lambda: self.land("b")]
        self.assert_done(self.resume())
        self.assertEqual((self.started, len(self.splits)), (["a", "b", "c", "b", "b"], 1))

    def assert_outcome(self, doc, text, reason, links):
        self.assertEqual(doc["outcome"], text)
        self.assertEqual(self.subjects[-1], f"{self.repo} {text}")
        first = self.sent[-1].splitlines()[0]
        self.assertTrue(first.startswith(f"{self.repo} {text} ({reason}); next: "), first)
        for pr in links:
            self.assertIn(self.link(pr, self.repo), first)

    def test_done_split_order_says_whether_every_part_is_live(self):
        handed_in = "handed in, NOT merged: the bot of this repository must check and merge the open pull requests"

        def land_open(name):
            self.open(name)
            self.merge(name)

        for repo, finish_b, text in ((REPO, self.land, "live"), (PRODUCT, self.open, handed_in),
                                     (PRODUCT, land_open, "merged, not deployed by this run")):
            with self.subTest(text=text):
                shutil.rmtree(self.root / "state", ignore_errors=True)
                self.repo, self.specs = repo, TWO
                finish_a = self.land if repo == REPO else land_open
                self.steps = [lambda: self.refuse("b")]
                doc = self.begin()
                self.assert_open(doc)
                self.assertNotIn("outcome", doc)
                finish_a("a")
                self.steps = [lambda: finish_b("b")]
                doc = self.resume()
                self.assert_done(doc)
                self.assert_outcome(doc, text, "parts_done", (7, 8))

    def test_single_run_in_the_workflow_repo_says_live(self):
        self.specs = [{"id": "a"}]
        doc = self.begin()
        self.assertEqual((doc["phase"], doc["status"], doc["reason"], doc["outcome"]), ("ship", "done", "ok", "live"))
        report = (self.order / "report.md").read_text()
        self.assertEqual(report.splitlines()[0], f"{REPO} live (ok); next: {self.link(7)}.")

    def test_goal_and_risk_of_a_part(self):
        self.specs = [{"id": "a", "risk": "high"}, {"id": "b", "risk": "small"}]
        self.steps = [lambda: (self.land("a"), self.land("b"))]
        self.assert_done(self.begin())
        for name, risk in (("a", "high"), ("b", "normal")):
            directory = self.parts()[name]
            self.assertEqual((directory / "goal.md").read_bytes(), (self.order / "goal.md").read_bytes())
            self.assertEqual((directory / "goal.md").read_bytes(), GOAL.encode("utf-8"))
            self.assertEqual(self.journal(directory)["risk"], risk)

    def test_state_between_the_release_of_the_lock_and_the_start(self):
        seen = []

        def look(name):
            directory = self.parts()[name]
            doc = self.journal(directory)
            seen.append((doc["phase"], doc["status"], doc["auto_resume"], entry_wait._probe_run_lock(directory),
                         entry_sweep.will_retry(directory, doc, REPO)))
            self.assertIn(str(directory / "engine"), host_reservations._read_registry_locked(self.cfg)["state_dirs"])

        self.on_start = look
        self.steps = [lambda: (self.land("a"), self.land("b")), lambda: self.land("c")]
        self.assert_done(self.begin())
        self.assertEqual(seen, [("split", "running", True, "not_held", True)] * 3)

    def test_main_without_the_merge_is_looked_at_again(self):
        self.specs, self.contains = CHAIN, False
        self.steps = [lambda: self.land("a"), lambda: self.assertEqual(self.started, ["a"]),
                      lambda: setattr(self, "contains", True), lambda: self.land("b")]
        self.assert_done(self.begin())
        self.assertEqual((self.started, self.base_reads), (["a", "b"], 4))  # One read belongs to the split.

    # Kills.
    def assert_recovers(self, count):
        """Both parts start once each, and nobody asks a model again."""
        self.steps = [lambda: (self.land("a"), self.land("b"))]
        self.assert_done(self.resume())
        self.assertEqual((sorted(self.started), len(self.splits)), (["a", "b"], 1))
        registered = host_reservations._read_registry_locked(self.cfg)["state_dirs"]
        self.assertLessEqual({str(path / "engine") for path in self.parts().values()}, set(registered))
        self.assertEqual(len(list(self.order.parent.iterdir())), count)

    def test_kill_after_the_first_folder(self):
        self.specs = TWO
        with mock.patch.object(entry_parts, "_write_folder", side_effect=lambda journal, name, *rest: (
                WRITE_FOLDER(journal, name, *rest) if name == "a" else self.interrupt())):
            self.killed()
        self.assertEqual(self.started, ["a"])
        self.assert_recovers(3)

    def test_kill_between_folder_and_registration(self):
        self.specs = TWO
        announce = cli._GoDeps.announce_state_dir
        with mock.patch.object(cli._GoDeps, "announce_state_dir", autospec=True, side_effect=lambda deps, path: (
                announce(deps, path) if str(self.order) in path else self.interrupt())):
            self.killed()
        self.assertTrue((self.parts()["a"] / "journal.json").exists())
        self.assert_recovers(3)

    def test_kill_between_registration_and_start(self):
        self.specs = TWO
        for resume in (self.resume, self.auto):
            with self.subTest(resume=resume.__name__):
                self.on_start = lambda name: self.interrupt()
                self.killed()
                first = (self.parts()["a"] / "journal.json").read_bytes()
                self.on_start = lambda name: self.assertEqual((self.parts()["a"] / "journal.json").read_bytes(), first)
                self.age()
                self.steps = [lambda: (self.land("a"), self.land("b"))]
                self.assert_done(resume())
                self.assertEqual((self.started, len(self.splits)), (["a", "b"], 1))
                for path in list(self.order.parent.iterdir()):
                    path.rename(self.root / f"{resume.__name__}-{path.name}")
                self.started.clear()
                self.splits.clear()

    def test_folder_without_journal_is_no_warning_and_is_made_again(self):
        self.specs = TWO
        write = entry._write_json
        with mock.patch.object(entry, "_write_json", side_effect=lambda path, doc: (
                self.interrupt() if path.name == "journal.json" and "parent" in doc else write(path, doc))):
            self.killed()
        self.assertEqual(self.sweep(), {self.order.name: "resume"})
        self.started.clear()
        self.assert_recovers(3)

    def interrupt(self):
        raise KeyboardInterrupt

    def age(self):
        for path in self.order.parent.glob("*/journal.json"):
            os.utime(path, (time.time() - 400,) * 2)

    # Product repos.
    def test_two_independent_product_parts(self):
        self.product(TWO)
        self.steps = [lambda: self.open("a")]
        doc = self.begin()
        self.assert_open(doc)
        self.assertEqual(doc["prs"], [self.link(7)])
        report = (self.order / "report.md").read_text()
        self.assertIn(f"ship done prs_open, pull request open {self.link(7)}", report)
        self.assertEqual(self.sent, [])
        self.pull("b")
        self.assertEqual(self.run_part("b")["reason"], "prs_open")
        record = json.loads((self.parts()["b"] / "notify.json").read_text())
        self.assertEqual((record["outcome"], record["error"], self.sent), ("failed", notify._ORIGIN_IS_CALLER, []))
        for _ in range(2):
            self.assertEqual(self.sweep(), {self.order.name: "resume"})  # Every part is done.
        (message,) = self.sent
        self.assertIn(self.link(8), message)
        doc = self.auto()
        self.assert_done(doc)
        self.assertEqual(doc["prs"], [self.link(7), self.link(8)])

    def test_resume_by_hand_watches_until_the_next_news(self):
        self.product([*TWO, {"id": "c"}])
        self.steps = [lambda: self.open("a")]
        self.assert_open(self.begin())
        scans = []
        watch = lambda: scans.append(cli._scan_soon.call_count)
        self.steps = [*[watch] * 25, lambda: (watch(), self.open("b"))]
        doc = self.go("--resume", self.order.name, session="starter-1")
        self.assert_open(doc)
        self.assertEqual((self.steps, len(scans), len(set(scans))), ([], 26, 1))
        self.assertEqual((doc["prs"], self.started), ([self.link(7), self.link(8)], ["a", "b", "c"]))

    def test_withdrawn_policy_ends_the_command_and_a_later_scan_goes_on(self):
        self.product(CHAIN)
        self.steps = [lambda: (self.open("a"), self.merge("a"), self.admit(False))]
        doc = self.begin()
        self.assertEqual((doc["phase"], doc["status"], doc["reason"]), ("drive", "refused", "bot_repo_flag_false"))
        self.assertIn(self.order.name, doc["next_command"])
        self.assertIn(f"ship done prs_open, landed {self.link(7)}", (self.order / "report.md").read_text())
        self.assertEqual((self.started, self.parts()["b"].exists()), (["a"], False))
        self.assertEqual(self.sweep(), {self.order.name: "bot_repo_flag_false"})
        self.admit(True)
        self.assertEqual(self.sweep(), {self.order.name: "resume"})
        self.steps = [lambda: self.open("b")]
        self.assert_done(self.auto())
        self.assertEqual(self.started, ["a", "order", "b"])

    def test_waiting_product_part_starts_after_the_merge(self):
        self.product(CHAIN)
        self.steps = [lambda: self.open("a")]
        doc = self.begin()
        self.assert_open(doc)
        self.assertEqual((doc["prs"], self.started), ([self.link(7)], ["a"]))
        self.assertIn("waited for by b", (self.order / "report.md").read_text())
        self.assertEqual(self.sweep(), {})
        self.merge("a")
        self.assertEqual(self.sweep(), {self.order.name: "resume"})
        self.steps = [lambda: self.open("b")]
        self.assert_done(self.auto())
        self.assertEqual(self.started, ["a", "order", "b"])

    def test_changed_pull_request_is_told_once_more(self):
        for change, text in ((lambda: self.pull("a", state="closed"), "pull request closed"),
                             (lambda: self.merge("a", head=OTHER_HEAD), "pull request merged with another head"),
                             (lambda: self.merge("a", ref="other"), "pull request merged into another branch")):
            with self.subTest(text=text):
                self.product(CHAIN)
                self.steps = [lambda: self.open("a")]
                self.assert_open(self.begin())
                change()
                self.assertEqual(self.sweep(), {self.order.name: "resume"})
                self.sent.clear()
                self.assert_open(self.auto())
                (message,) = self.sent
                self.assertIn(text, message)
                self.assertEqual(self.sweep(), {})
                self.assertNotIn("b", self.started)
                self.assertFalse(self.parts()["b"].exists())
                for path in list(self.order.parent.iterdir()):
                    path.rename(self.root / f"{len(list(self.root.iterdir()))}-{path.name}")

    def test_unreadable_pull_request_is_looked_at_again(self):
        self.product(CHAIN)
        self.steps = [lambda: (self.open("a"), self.pulls.clear()), lambda: self.merge("a"), lambda: self.open("b")]
        self.assert_done(self.begin())

    # Reports.
    def test_part_that_ends_while_its_parent_works_is_told_once(self):
        self.product(TWO)
        self.steps = [lambda: self.run_part("a")]
        self.pull("a")
        self.assert_open(self.begin())
        directory = self.parts()["a"]
        record = json.loads((directory / "notify.json").read_text())
        self.assertEqual((record["outcome"], record["error"], self.sent), ("sent", entry_parts.HELD_REPORT, []))
        self.sweep()
        self.assertEqual(self.sent, [])
        self.assertIn(self.link(7), (self.order / "report.md").read_text())

    def test_last_plan_read_failure_keeps_the_parts_and_links_in_the_report(self):
        self.product([*CHAIN, {"id": "c", "depends_on": ["a"]}])
        self.steps = [lambda: self.open("a")]
        self.assert_open(self.begin())
        self.merge("a")
        self.assertEqual(self.sweep(), {self.order.name: "resume"})
        needs = entry_parts._needs

        def read_plan(journal):
            if journal["phase"] == "ship":
                raise OSError("plan unavailable")
            return needs(journal)

        def finish():
            for name in "bc":
                self.pull(name)
                self.run_part(name)

        self.steps = [finish]
        with mock.patch.object(entry_parts, "_needs", read_plan):
            self.assert_done(self.auto())
        for _ in range(2):
            self.sweep()
        (message,) = self.sent
        for name, directory in self.parts().items():
            self.assertIn(f"{name} (run {directory.name}): ship done prs_open", message)
            self.assertIn(self.link(PRS[name]), message)
            if name in "bc":
                self.assertEqual(json.loads((directory / "notify.json").read_text())["outcome"], "sent")

    def test_unreadable_part_during_reporting_leaves_held_reports_to_the_scan(self):
        self.product(TWO)
        for name in "ab":
            self.pull(name)
        summary, read = entry_parts.summary, entry_parts._read_journal

        def report(journal):
            def unavailable(directory):
                if directory == self.parts()["b"]:
                    raise OSError("journal unavailable")
                return read(directory)

            with mock.patch.object(entry_parts, "_read_journal", unavailable):
                return summary(journal)

        self.steps = [lambda: (self.run_part("a"), self.run_part("b"))]
        with mock.patch.object(entry_parts, "summary", report):
            self.assert_done(self.begin())
        for directory in self.parts().values():
            self.assertEqual(json.loads((directory / "notify.json").read_text())["outcome"], "failed")
        for _ in range(2):
            self.sweep()
        self.assertEqual(len(self.sent), 2)
        for pr in (7, 8):
            self.assertEqual(sum(self.link(pr) in message for message in self.sent), 1)

    def test_part_that_ends_after_the_last_look_is_told_by_the_next_scan(self):
        self.product(TWO)
        self.steps = [lambda: self.open("a")]
        self.pull("b")
        told = entry._tell

        def late(run_dir, journal, result, deps):
            if journal.get("parts"):
                self.run_part("b")
            return told(run_dir, journal, result, deps)

        with mock.patch.object(entry, "_tell", side_effect=late):
            self.assert_open(self.begin())
        self.assertEqual(json.loads((self.parts()["b"] / "notify.json").read_text())["outcome"], "failed")
        self.assertEqual(self.sent, [])
        for _ in range(2):
            self.sweep()
        (message,) = [message for message in self.sent if self.link(8) in message]

    def test_failed_part_of_a_report_gets_no_second_warning_from_the_sweep(self):
        self.specs = TWO
        self.steps = [lambda: self.refuse("a", "head_moved")]
        self.assert_open(self.begin())
        self.assertEqual(self.sweep(), {self.parts()["a"].name: "head_moved"})
        self.assertEqual(self.sent, [])

    def check_wait_in_vain(self, method, phase, reason):
        self.specs = TWO
        end = lambda *args, **kwargs: dict(phase=phase, status="waiting", reason=reason, next_command="", updates={})

        def wait():
            directory = self.parts()["b"]  # Its lock stays held.
            entry._write_json(directory / "journal.json", dict(
                self.journal(directory), phase="drive", status="waiting", reason="awaiting_files"))
            # The checkout of this test is no repository, so the check of the plan after a wait cannot pass.
            with mock.patch.object(cli._GoDeps, method, end), mock.patch.object(entry_wait, "_recheck_after_wait", return_value=None):
                self.assertEqual(self.run_part("a")["reason"], reason)

        self.steps = [wait]
        self.assert_open(self.begin())
        report = (self.order / "report.md").read_text()
        for name, line in (("a", f"{phase} waiting {reason}, still waiting"), ("b", "drive waiting awaiting_files, working")):
            self.assertIn(f"{name} (run {self.parts()[name].name}): {line}", report)
        self.assertEqual(json.loads((self.parts()["a"] / "notify.json").read_text())["outcome"], "sent")
        self.steps = [wait, lambda: None, lambda: (self.land("a"), self.land("b"))]
        self.assert_done(self.resume())
        self.assertEqual(self.started, ["a", "b", "a"])

    def test_part_that_waited_in_vain_for_files_is_told_once(self):
        self.check_wait_in_vain("drive", "drive", "awaiting_files")

    def test_part_that_waited_in_vain_for_a_signature_is_told_once(self):
        self.check_wait_in_vain("_ship", "ship", "awaiting_signature")

    def test_registry_timeout_in_a_part_is_news_even_when_refused(self):
        self.specs = TWO
        self.steps = [lambda: self.run_part("a")]
        with self.registry_timeout("a", "drive"):
            self.assert_open(self.begin())
        directory = self.parts()["a"]
        self.assertTrue(entry_sweep.will_retry(directory, self.journal(directory), REPO))
        self.assertIn("drive refused awaiting_files, still waiting", (self.order / "report.md").read_text())
        self.assertEqual(json.loads((directory / "notify.json").read_text())["outcome"], "sent")

    def test_another_parts_news_does_not_repeat_or_hide_a_wait(self):
        self.product([*TWO, {"id": "c"}])

        def timeout(name):
            self.write(name, phase="drive", status="waiting", reason="awaiting_files")

        def open_b():
            # Both locks are held. Only A has timed out before.
            directory = self.parts()["c"]
            entry._write_json(directory / "journal.json", dict(
                self.journal(directory), phase="drive", status="waiting", reason="awaiting_files"))
            self.open("b")

        self.steps = [lambda: timeout("a")]
        self.assert_open(self.begin())
        self.steps = [open_b]
        self.assert_open(self.resume())
        report = (self.order / "report.md").read_text()
        self.assertIn(self.link(8), report)
        self.assertIn("drive waiting awaiting_files, working", report)
        self.merge("b")
        self.steps = [lambda: timeout("a"), lambda: timeout("c")]
        self.assert_open(self.resume())
        self.assertIn(f"c (run {self.parts()['c'].name}): drive waiting awaiting_files, still waiting",
                      (self.order / "report.md").read_text())

    def test_resume_by_hand_allows_the_same_warning_again(self):
        self.specs = [{"id": "a"}]
        refused = lambda *args, **kwargs: dict(phase="ship", status="refused", reason="head_moved", next_command="", updates={})
        with mock.patch.object(cli._GoDeps, "_ship", refused):
            self.assertEqual(self.begin()["reason"], "head_moved")
        run, markers = self.order.name, [self.order / "stuck", self.order / "sweep-notified"]

        def warned():
            self.sent.clear()
            for _ in range(2):
                self.assertEqual(self.sweep(), {run: "head_moved"})
            (message,) = self.sent
            self.assertIn("needs_human (head_moved)", message)
            markers[0].touch()
            self.assertTrue(markers[1].exists())

        warned()
        with mock.patch.object(cli._GoDeps, "_ship", side_effect=KeyboardInterrupt):
            for options in ((), ("--part",)):
                with self.subTest(options=options):
                    self.killed("--resume", run, *options)
                    self.assertEqual([marker.exists() for marker in markers], [False, False])
                    warned()
            entry._write_json(self.order / "journal.json", dict(self.journal(), status="running", reason=""))
            self.age()
            self.killed("--resume", run, "--auto-resume", REPO)
        self.assertEqual([marker.exists() for marker in markers], [False, True])

    def test_death_inside_the_last_report_is_made_good_by_the_next_scan(self):
        self.specs = TWO
        self.steps = [lambda: (self.land("a"), self.land("b"))]
        with mock.patch.object(notify, "notify", side_effect=KeyboardInterrupt):
            self.killed(GOAL, "--repo", REPO)
        entry._write_json(self.order / "journal.json", dict(self.journal(), origin="starter-1"))
        self.assertEqual(self.sweep(), {self.order.name: "resume"})
        self.assert_done(self.auto())
        self.assertEqual(self.sweep(), {})
        (message,) = self.sent
        self.assertIn("parts_done", message)

    def test_unwritten_report_of_the_order_leaves_the_reports_to_the_scan(self):
        self.check_full_disk("report.md")

    def test_unwritten_record_of_the_order_leaves_the_reports_to_the_scan(self):
        self.check_full_disk("notify.json")

    def check_full_disk(self, name):
        self.product(TWO)
        write = notify._atomic_write

        def full_disk(path, text):
            if path == self.order / name:
                raise OSError("no space")
            write(path, text)

        def end():
            entry._write_json(self.order / "notify.json", dict(outcome="sent", report_sha256="0" * 64))
            for name in "ab":
                self.pull(name)
                self.run_part(name)

        self.steps = [end]
        with mock.patch.object(notify, "_atomic_write", side_effect=full_disk):
            self.assert_done(self.begin())
        self.assertEqual(self.sent, [])
        for _ in range(2):
            self.sweep()
        self.assertEqual(len(self.sent), 2)
        for pr in (7, 8):
            self.assertEqual(sum(self.link(pr) in message for message in self.sent), 1)

    # Stops.
    def test_stop_before_the_folder(self):
        self.specs = CHAIN
        self.steps = [lambda: (self.land("a"), self.go("--stop", self.order.name))]
        self.assert_open(self.begin())
        self.assertEqual((self.started, self.parts()["b"].exists()), (["a"], False))

    def test_stop_between_folder_and_start(self):
        self.specs = CHAIN
        announce = cli._GoDeps.announce_state_dir

        def stop(deps, path):
            announce(deps, path)
            if self.parts() and path == str(self.parts()["b"] / "engine"):
                (self.order / "stop").touch()

        self.steps = [lambda: self.land("a")]
        with mock.patch.object(cli._GoDeps, "announce_state_dir", stop):
            self.assert_open(self.begin())
        self.assertEqual((self.started, (self.parts()["b"] / "stop").exists()), (["a"], True))

    def test_stop_before_the_first_phase_of_the_part(self):
        self.specs = TWO
        results = []
        self.on_start = lambda name: name == "b" and self.go("--stop", self.order.name)
        self.steps = [lambda: results.extend(self.run_part(name) for name in "ab")]
        self.assert_open(self.begin())
        self.assertEqual([(doc["phase"], doc["status"], doc["reason"]) for doc in results],
                         [("split", "refused", "stop_requested")] * 2)
        self.assertEqual((self.drives, self.sweep()), ([], {}))

    def test_stop_of_the_order_counts_for_a_part_without_a_stop_file(self):
        self.specs = TWO
        self.steps = [lambda: self.refuse("a")]
        self.assert_open(self.begin())
        directory = self.parts()["b"]
        (self.order / "stop").touch()
        self.assertFalse((directory / "stop").exists())
        self.assertEqual(self.sweep(), {})
        self.assertFalse(entry_sweep.will_retry(directory, self.journal(directory), REPO))
        self.assertEqual((self.run_part("b")["reason"], self.drives), ("stop_requested", []))
        self.assertIn("has a stop file", self.resume_part_warning(directory))

    def resume_part_warning(self, directory):
        self.go("--resume", directory.name)
        return self.err.getvalue()

    def test_stop_marks_every_folder_and_lists_the_writers_of_all(self):
        self.specs = TWO
        self.steps = [lambda: self.refuse("a")]
        self.assert_open(self.begin())
        with mock.patch.object(entry_wait, "_writer_activity", side_effect=lambda engine: ([], True, True, {engine.parent.name})):
            doc = self.go("--stop", self.order.name)
        names = [self.order, *self.parts().values()]
        self.assertEqual(doc["live_writers"], sorted(path.name for path in names))
        self.assertTrue(all((path / "stop").exists() for path in names))

    def test_a_working_part_checks_the_stop_file_before_ship(self):
        self.specs = TWO
        results, drive = [], self.drive
        self.steps = [lambda: results.append(self.run_part("a"))]

        def stop(deps, *args):
            (self.order / "stop").touch()
            return drive(*args)

        with mock.patch.object(cli._GoDeps, "drive", stop):
            self.assert_open(self.begin())
        self.assertEqual((results[0]["phase"], results[0]["reason"], self.drives), ("ship", "stop_requested", ["a"]))

    # The sweep and old runs.
    def test_automatic_resume_starts_no_failed_part_again(self):
        self.steps = [lambda: self.refuse("b")]
        self.assert_open(self.begin())
        self.land("a")
        self.assertEqual(self.sweep(), {self.order.name: "resume"})
        self.started.clear()
        self.steps = [lambda: self.land("c")]
        self.assert_open(self.auto())
        self.assertEqual(self.started, ["c"])

    def test_part_with_a_free_lock_causes_a_scan_in_each_twentieth_round(self):
        self.specs = TWO
        self.steps = [self.interrupt]
        self.killed()
        self.write("a", phase="drive", status="running", base_sha=MAIN)
        self.processes["a"].end()
        self.age()
        cli._scan_soon.reset_mock()
        counts = []
        look = lambda: counts.append(cli._scan_soon.call_count)
        again = []
        # A held lock in round 42 starts the count again, so round 61 causes no scan.
        self.steps = [*[look] * 40, lambda: (look(), again.append(Process(self.parts()["a"]))),
                      lambda: (look(), again[0].end()), *[look] * 19, lambda: (self.land("a"), self.land("b"))]
        self.assert_done(self.go("--resume", self.order.name, "--auto-resume", REPO, session="scan-1"))
        self.assertEqual(counts, [0] * 19 + [1] * 20 + [2] * 22)
        self.assertEqual([call.args[0]["ORCA_AGENT_SESSION_ID"] for call in cli._scan_soon.call_args_list[:2]], ["scan-1"] * 2)
        self.assertEqual(self.started, ["a", "b"])

    def test_registry_failure_after_the_last_part_does_not_refuse_the_order(self):
        self.specs, broken = TWO, []
        announce = cli._GoDeps.announce_state_dir

        def register(deps, path):
            if broken:
                raise entry.PhaseRefused("awaiting_files")
            announce(deps, path)

        self.steps = [lambda: (self.land("a"), self.land("b"), broken.append(True))]
        with mock.patch.object(cli._GoDeps, "announce_state_dir", register):
            self.assert_done(self.begin())

    def test_scan_continues_the_chain_after_registry_timeout_starting_a_part(self):
        self.specs = [*CHAIN, {"id": "c", "depends_on": ["b"]}]
        self.steps = [lambda: self.land("a")]
        with self.registry_timeout("b", "split"):
            result = self.begin()
        self.assertEqual((result["phase"], result["reason"], self.started), ("drive", "awaiting_files", ["a"]))
        self.assertEqual(self.sweep(), {self.order.name: "resume", self.parts()["b"].name: "resume"})
        self.assertFalse(self.parts()["c"].exists())
        self.steps = [lambda: self.land("b"), lambda: self.land("c")]
        self.assert_done(self.auto())
        self.assertCountEqual(self.started, ["a", "b", "order", "c"])
        self.assertEqual(self.started[-1], "c")

    def test_killed_order_is_taken_up_and_compares_the_parts(self):
        self.specs = TWO
        self.steps = [self.interrupt]
        self.killed()
        self.age()
        decide = lambda: entry_sweep._decision(self.order, self.journal(), REPO)
        action, record = decide()
        self.assertEqual((action, record["progress"]["parts"]), ("resume", {name: ["split", "running", ""] for name in "ab"}))
        entry._write_json(self.order / "resumes.json", dict(record, count=3))
        self.assertEqual(decide()[0], "paused")
        self.land("a")
        self.assertEqual(decide()[0], "resume")

    def test_old_journal_in_the_second_wave_goes_on(self):
        self.specs = CHAIN
        with mock.patch.object(cli._GoDeps, "parts_as_runs", False):
            drive = self.drive
            with mock.patch.object(cli._GoDeps, "drive", lambda deps, run, specs, journal: (
                    self.interrupt() if journal["wave"] == 2 else drive(run, specs, journal))):
                self.killed()
        self.assertEqual((self.journal()["wave"], "parts" in self.journal()), (2, False))
        doc = self.resume()
        self.assertEqual((doc["phase"], doc["status"], self.drives, self.started), ("ship", "done", ["a", "b"], []))

    def test_part_flag_needs_a_resume(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["go", "x", "--repo", REPO, "--part"]), 2)
            self.assertEqual(cli.main(["go", "--resume", "x", "--part", "--auto-resume", REPO]), 2)


if __name__ == "__main__":
    unittest.main()
