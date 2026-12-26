"""The detached scan deletes the remote branches of a landed run, and only those that are kept elsewhere."""
import fcntl
import os
import subprocess
import sys
from unittest import mock

from tests import test_go_scan
from workro import cli, entry, entry_bot_repo, entry_branches, ship
from workro.ledger import Ledger

REPO, OTHER, REFUSED = test_go_scan.REPO, test_go_scan.OTHER, "example/refused"


class BranchTests(test_go_scan.ScanFixture):
    def git(self, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for role in ("AUTHOR", "COMMITTER"):
            env.update({f"GIT_{role}_NAME": "Example", f"GIT_{role}_EMAIL": "example",
                        f"GIT_{role}_DATE": "2000-01-01T00:00:00+0000"})
        return subprocess.run(["git", "-C", str(self.remote), *args], env=env, check=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, text=True).stdout.strip()

    def commit(self, name, *parents):
        tree = self.git("hash-object", "-w", "-t", "tree", os.devnull)
        return self.git("commit-tree", tree, "-m", name, *(arg for parent in parents for arg in ("-p", parent)))

    def branches(self):
        return set(self.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").split())

    def read_pulls(self, hosted, endpoint, reason):
        with cli._scan_lock() as scan_lock_free, open(self.case.journal) as journal:
            try:
                fcntl.flock(journal, fcntl.LOCK_EX | fcntl.LOCK_NB)
                run_free = True
            except BlockingIOError:
                run_free = False
        self.reads.append((hosted.repo, endpoint, sys.stdout.getvalue(), scan_lock_free, run_free))
        return self.pulls

    def check(self, *, reads, lines, deleted=(), **changes):
        self.case.save(**changes)
        self.command("go", "--sweep")  # The first scan of all makes its lock file.
        before, present, self.reads = self.files(), self.branches(), []
        self.assertEqual(self.command("go", "--sweep"), (0, {}, ""))
        self.assertEqual(self.files(), before)
        rc, results, err = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, results, len(err.splitlines())), (0, {}, lines), err)
        self.assertEqual(self.reads, [(REPO, "pulls?state=open", "{}\n", True, False)] * reads)
        self.assertEqual(present - self.branches(), set(deleted))
        if reads:
            self.assertFalse(self.folder.exists())
        self.assertEqual((self.directory / "branches-deleted").exists(), bool(reads and not lines))

    def test_landed_run_loses_only_branches_that_are_kept_elsewhere(self):
        self.launch.side_effect = self.case.popen  # Every run here is finished, so only git is started.
        self.remote, self.folder, self.pulls = self.case.root / "remote.git", self.directory / "branches-git", []
        self.remote.mkdir()
        self.git("init", "-q", "--bare")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "uploadpack.allowFilter", "true")
        base = self.commit("base")
        early = self.commit("early", base)
        first, second = self.commit("first", early), self.commit("second", base)
        stray, *verdicts = (self.commit(name, early) for name in ("stray", "rev", "revu", "rv"))
        for number, head in ((7, first), (8, second)):
            self.git("update-ref", f"refs/pull/{number}/head", head)
        self.folder.mkdir()
        (self.folder / "HEAD").write_text("ref: refs/heads/main\n")
        entry._write_json(self.cfg / "local-exec.json",
                          dict(repos={REPO: str(self.case.root)}, repo_push_urls={REPO: self.remote.as_uri()}))

        engines = [Ledger(str(self.case.engine)), Ledger(str(self.directory / "engine-w2"))]
        for engine, branch, commit, status in (
                (0, "workro/one", early.upper(), "completed"), (0, "claude/one-again", first, "completed"),
                (1, "workro/two", second, "completed"), (0, "workro/rev-one", verdicts[0], "completed"),
                (1, "workro/revu-two", verdicts[1], "completed"), (0, "workro/rv-one", verdicts[2], "completed"),
                (0, "workro/stray", stray, "completed"), (1, "main", base, "completed"),
                (0, "workro/moved", early, "completed"), (0, "workro/rv-moved", verdicts[2], "completed"),
                (0, "workro/gone", early, "completed"),
                (1, "workro/failed", early, "failed")):
            engines[engine].append(dict(type="receipt", node="task", attempt=1, fence=1, status=status, state=status,
                                        branch=branch, commit=commit))
            if branch != "workro/gone":
                self.git("update-ref", f"refs/heads/{branch}", first if branch.endswith("moved") else commit)
        engines[1].append(dict(type="pr_opened", node="two", status="opened", sha=second, pr_number=8))
        self.git("update-ref", "refs/heads/workro/two-pr", second)
        self.git("update-ref", "refs/heads/workro/person", early)
        kept = {"main", "workro/rv-moved", "workro/stray", "workro/moved", "workro/failed", "workro/person"}

        merges = {"7": "a" * 40, "8": "b" * 40}
        self.case.doc.update(status="done", reason="ok", auto_resume=False, merges=merges, children=[dict(pr=7), dict(pr=8)])
        for name, changes in (("refused", dict(status="refused")), ("one is not merged", dict(merges={"7": "a" * 40})),
                              ("merges is a string", dict(merges="178")), ("merges is a list", dict(merges=["7", "8"])),
                              ("no pull request", dict(children=[])),
                              ("product without push url", dict(repo=OTHER)),
                              ("refused repository", dict(repo=REFUSED))):
            with self.subTest(name), mock.patch.object(ship.Hosted, "pages", autospec=True, side_effect=self.read_pulls):
                self.check(reads=0, lines=0, **changes)
                self.assertTrue(self.folder.exists())

        with mock.patch.object(ship.Hosted, "pages", autospec=True, side_effect=self.read_pulls) as pages:
            with self.subTest("stopped split order"):
                order = self.add("order", status="waiting", parts={"one": self.directory.name}, children=[], merges={})
                self.case.save(parent=order.name)
                self.assertEqual(self.command("--state-dir", str(self.case.state), "go", "--stop", order.name)[0], 0)
                self.check(reads=0, lines=0, parent=order.name)
                (self.directory / "stop").unlink()  # The order's own stop file still covers this part.
                self.check(reads=0, lines=0, parent=order.name)
                self.assertTrue(self.folder.exists())
            with self.subTest("no such pull request head"):
                self.check(reads=1, lines=1, children=[dict(pr=7), dict(pr=9)], merges=dict(merges, **{"9": "c" * 40}))
            with self.subTest("stop during cleanup"):
                def stop_on_read(*args):
                    (self.directory / "stop").touch()
                    return self.read_pulls(*args)

                pages.side_effect = stop_on_read
                self.check(reads=1, lines=1)
                pages.side_effect = self.read_pulls
                (self.directory / "stop").unlink()
            for value in ("broken", "true"):
                with self.subTest(denyDeletes=value):
                    self.git("config", "receive.denyDeletes", value)
                    self.check(reads=1, lines=1)
            self.git("config", "--unset", "receive.denyDeletes")
            with self.subTest("push cut on the way"):
                run, pushes = entry_branches.default_runner, []

                def cut_push(command, **options):
                    if "push" not in command:
                        return run(command, **options)
                    pushes.append(command)
                    return subprocess.CompletedProcess(command, 1, "To remote\nDone\n", "error: RPC failed\n")

                with mock.patch.object(entry_branches, "default_runner", side_effect=cut_push):
                    for count in (1, 2):  # The second scan asks again.
                        self.check(reads=1, lines=1)
                        self.assertEqual(len(pushes), count)
            with self.subTest("open pull requests"):
                self.pulls = [dict(head=dict(ref="workro/one"), base=dict(ref="claude/one-again")),
                              dict(head=dict(ref="workro/stray"), base=dict(ref="main"))]
                self.check(reads=1, lines=1, deleted={"workro/two", "workro/two-pr", "workro/rev-one", "workro/revu-two",
                                                      "workro/rv-one"})
            with self.subTest("success"):
                # Neither main nor a branch that never landed would go, so their pull request holds nothing up.
                del self.pulls[0]
                self.check(reads=1, lines=0, deleted={"workro/one", "claude/one-again"})
                self.assertEqual(self.branches(), kept)
            with self.subTest("nothing left to do"):
                self.reads = []
                self.assertEqual(self.command("go", "--sweep", "--detached"), (0, {}, ""))
                self.assertEqual(self.reads, [])
            with self.subTest("five landed runs per scan"):
                for name in ("third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth"):
                    self.add(name)
                self.assertEqual(self.command("go", "--sweep", "--detached"), (0, {}, ""))
                self.assertEqual(len(list(self.case.state.glob("entry/*/branches-deleted"))), 6)
                self.assertEqual(self.command("go", "--sweep", "--detached"), (0, {}, ""))
                self.assertEqual(len(list(self.case.state.glob("entry/*/branches-deleted"))), 8)

    def landed_remote(self):
        """Make a remote with two pull request heads, which is the address of every repository here."""
        self.launch.side_effect = self.case.popen
        self.remote, self.pulls, self.reads = self.case.root / "remote.git", [], []
        self.remote.mkdir()
        self.git("init", "-q", "--bare")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("config", "uploadpack.allowFilter", "true")
        self.head = self.commit("head")
        for number in (7, 8):
            self.git("update-ref", f"refs/pull/{number}/head", self.head)
        self.case.doc.update(status="done", reason="ok", auto_resume=False, phase="ship",
                             merges={"7": "a" * 40, "8": "b" * 40}, children=[dict(pr=7), dict(pr=8)])
        self.case.save()  # The run of the fixture is finished too, so the scan resumes nothing.
        self.addresses(REPO, OTHER, REFUSED)

    def addresses(self, *repos):
        entry._write_json(self.cfg / "local-exec.json", dict(repos={repo: str(self.case.root) for repo in repos},
                                                             repo_push_urls={repo: self.remote.as_uri() for repo in repos}))

    def add_landed(self, name, **changes):
        """Add a landed run whose ledger names one branch, which the remote has."""
        directory = self.add(name, register=True, **changes)
        self.git("update-ref", f"refs/heads/workro/{name}", self.head)
        Ledger(str(directory / "engine")).append(
            dict(type="receipt", node="task", attempt=1, fence=1, status="completed", state="completed",
                 branch=f"workro/{name}", commit=self.head))
        return directory

    def clean(self, *order):
        """Scan the runs in this order. Return the lines on stderr and the names of the runs with a marker."""
        self.reads = []
        with mock.patch.object(ship.Hosted, "pages", autospec=True, side_effect=self.read_pulls), \
                mock.patch.object(entry_branches.random, "sample", return_value=list(order)):
            rc, results, err = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, results), (0, {}), err)
        return err.splitlines(), {path.parent.name for path in self.case.state.glob("entry/*/branches-deleted")}

    def test_product_run_loses_its_branches_after_the_bot_merged(self):
        self.landed_remote()
        run = self.add_landed("product", repo=OTHER)
        partly = self.add_landed("partly", repo=OTHER, merges={"7": "a" * 40})
        refused = self.add_landed("refused", repo=REFUSED)
        self.assertIsNotNone(entry_bot_repo.decide(REFUSED)[1])
        present, config = self.branches(), self.cfg / "local-exec.json"
        for name, prepare in (("no address", lambda: self.addresses(REPO)), ("damaged config", lambda: config.write_text("{")),
                              ("no config", config.unlink)):
            with self.subTest(name):
                prepare()
                self.assertEqual(self.clean(run, partly, refused), ([], set()))
                self.assertEqual((self.reads, self.branches()), ([], present))
        self.addresses(REPO, OTHER, REFUSED)
        self.assertEqual(self.clean(refused, partly, run), ([], {"product"}))
        self.assertEqual([read[0] for read in self.reads], [OTHER])
        self.assertEqual(present - self.branches(), {"workro/product"})

    def test_product_review_branches_require_a_commit_kept_by_a_run_pull_request(self):
        self.landed_remote()
        runs = [self.add_landed(f"{prefix}-product", repo=OTHER) for prefix in ("rev", "revu", "rv")]
        retained = {}
        for run in runs:
            # The original branch points at a PR head. Only this review branch keeps its child.
            branch = f"workro/{run.name}-1-rev"
            verdict = self.commit(branch, self.head)
            self.git("update-ref", f"refs/heads/{branch}", verdict)
            Ledger(str(run / "engine")).append(
                dict(type="receipt", node="review", attempt=1, fence=1, status="completed", state="completed",
                     branch=branch, commit=verdict))
            retained[branch] = verdict

        self.assertEqual(self.clean(*runs), ([], {run.name for run in runs}))
        self.assertEqual(self.branches(), set(retained))
        for branch, verdict in retained.items():
            self.assertEqual(self.git("rev-parse", f"refs/heads/{branch}"), verdict)

    def test_skipped_runs_use_none_of_the_five_places(self):
        self.landed_remote()
        self.addresses(REPO, REFUSED)
        refused = [self.add_landed(f"refused-{n}", repo=REFUSED) for n in range(5)]
        no_address = [self.add_landed(f"product-{n}", repo=OTHER) for n in range(5)]
        landed = [self.add_landed(f"landed-{n}") for n in range(5)]
        for name, skipped in (("refused", refused), ("no address", no_address)):
            with self.subTest(name):
                self.assertEqual(self.clean(*skipped, *landed), ([], {run.name for run in landed}))
                self.assertEqual([read[0] for read in self.reads], [REPO] * 5)
                for run in landed:
                    (run / "branches-deleted").unlink()

    def test_failed_run_gets_its_line_and_the_scan_goes_on(self):
        self.landed_remote()
        fail = self.add_landed("fail", children=[dict(pr=7), dict(pr=9)], merges={"7": "a" * 40, "9": "c" * 40})
        goods = [self.add_landed(f"good-{n}") for n in range(5)]
        names = [run.name for run in goods]
        for count in (4, 5):  # The failed run uses one of the five places.
            lines, cleaned = self.clean(fail, *goods)
            self.assertEqual((len(lines), cleaned), (1, set(names[:count])), lines)
            self.assertIn("fail branches not deleted", lines[0])
        self.assertEqual(self.branches(), {"workro/fail"})

    def test_workflow_runs_without_an_address_get_a_line_each(self):
        self.landed_remote()
        runs = [self.add_landed(name) for name in ("one", "two")]
        config = self.cfg / "local-exec.json"
        for name, prepare in (("no address", lambda: self.addresses(OTHER)), ("no config", config.unlink)):
            with self.subTest(name):
                prepare()
                lines, cleaned = self.clean(*runs)
                self.assertEqual(cleaned, set())
                self.assertEqual([line.split(" (")[0] for line in lines],
                                 [f"workro go: {run.name} branches not deleted" for run in runs])
