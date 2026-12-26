"""The detached scan deletes the remote branches of a landed run, and only those that are kept elsewhere."""
import fcntl
import os
import subprocess
import sys
from unittest import mock

from tests import test_go_scan
from workro import cli, entry, entry_branches, entry_sweep, ship
from workro.ledger import Ledger

REPO = test_go_scan.REPO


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
        scan_out = sys.stdout.getvalue() if hasattr(sys.stdout, "getvalue") else ""
        self.reads.append((hosted.repo, endpoint, scan_out, scan_lock_free, run_free))
        return self.pulls

    def check(self, *, reads, lines, deleted=(), hosted_repo=REPO, **changes):
        self.case.save(**changes)
        self.command("go", "--sweep")  # The first scan of all makes its lock file.
        before, present, self.reads = self.files(), self.branches(), []
        self.assertEqual(self.command("go", "--sweep"), (0, {}, ""))
        self.assertEqual(self.files(), before)
        rc, results, err = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, results, len(err.splitlines())), (0, {}, lines), err)
        self.assertEqual(self.reads, [(hosted_repo, "pulls?state=open", "{}\n", True, False)] * reads)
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
                (0, "workro/moved", early, "completed"), (0, "workro/gone", early, "completed"),
                (1, "workro/failed", early, "failed")):
            engines[engine].append(dict(type="receipt", node="task", attempt=1, fence=1, status=status, state=status,
                                        branch=branch, commit=commit))
            if branch != "workro/gone":
                self.git("update-ref", f"refs/heads/{branch}", first if branch == "workro/moved" else commit)
        engines[1].append(dict(type="pr_opened", node="two", status="opened", sha=second, pr_number=8))
        self.git("update-ref", "refs/heads/workro/two-pr", second)
        self.git("update-ref", "refs/heads/workro/person", early)
        kept = {"main", "workro/rv-one", "workro/stray", "workro/moved", "workro/failed", "workro/person"}

        merges = {"7": "a" * 40, "8": "b" * 40}
        self.case.doc.update(status="done", reason="ok", auto_resume=False, merges=merges, children=[dict(pr=7), dict(pr=8)])
        for name, changes in (("refused", dict(status="refused")), ("one is not merged", dict(merges={"7": "a" * 40})),
                              ("merges is a string", dict(merges="178")), ("merges is a list", dict(merges=["7", "8"])),
                              ("no pull request", dict(children=[])),
                              ("product without push url", dict(repo=test_go_scan.OTHER)),
                              ("refused repository", dict(repo="example/refused"))):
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
                self.check(reads=1, lines=1, deleted={"workro/two", "workro/two-pr", "workro/rev-one", "workro/revu-two"})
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

    def test_product_repository_with_merges_recorded_loses_branches(self):
        self.launch.side_effect = self.case.popen
        self.remote, self.folder, self.pulls = self.case.root / "remote-product.git", None, []
        self.remote.mkdir()
        subprocess.run(["git", "-C", str(self.remote), "init", "-q", "--bare"], check=True, stdin=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main"], check=True,
                       stdin=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(self.remote), "config", "uploadpack.allowFilter", "true"], check=True,
                       stdin=subprocess.DEVNULL)
        base = self.git("hash-object", "-w", "-t", "tree", os.devnull)
        head = self.git("commit-tree", base, "-m", "head")
        self.git("update-ref", "refs/pull/7/head", head)
        self.git("update-ref", "refs/pull/8/head", head)
        self.git("update-ref", "refs/heads/workro/one", head)
        self.git("update-ref", "refs/heads/claude/one-again", head)
        entry._write_json(
            self.cfg / "local-exec.json",
            dict(repos={test_go_scan.OTHER: str(self.case.root)},
                 repo_push_urls={test_go_scan.OTHER: self.remote.as_uri()}),
        )
        product = self.add("product", repo=test_go_scan.OTHER, register=True, status="done", reason="ok",
                           auto_resume=False, merges={"7": "a" * 40, "8": "b" * 40},
                           children=[dict(pr=7), dict(pr=8)], phase="ship")
        Ledger(str(product / "engine")).append(
            dict(type="receipt", node="task", attempt=1, fence=1, status="completed", state="completed",
                 branch="workro/one", commit=head))
        Ledger(str(product / "engine")).append(
            dict(type="receipt", node="task", attempt=1, fence=1, status="completed", state="completed",
                 branch="claude/one-again", commit=head))
        self.folder = product / "branches-git"
        self.reads = []
        with mock.patch.object(ship.Hosted, "pages", autospec=True, side_effect=self.read_pulls):
            with mock.patch.object(cli.entry_sweep, "sweep", return_value={}), mock.patch.object(cli.entry_sweep, "delete_scratch"):
                rc, results, err = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, results, err), (0, {}, ""))
        self.assertEqual(len(self.reads), 1)
        self.assertEqual(self.reads[0][:3], (test_go_scan.OTHER, "pulls?state=open", "{}\n"))
        self.assertEqual(self.branches(), set())
        self.assertTrue((product / "branches-deleted").exists())

    def test_one_failing_landed_run_does_not_stop_cleanup_of_the_rest(self):
        self.launch.side_effect = self.case.popen
        self.remote, self.pulls = self.case.root / "remote-six.git", []
        self.remote.mkdir()
        subprocess.run(["git", "-C", str(self.remote), "init", "-q", "--bare"], check=True, stdin=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main"], check=True,
                       stdin=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(self.remote), "config", "uploadpack.allowFilter", "true"], check=True,
                       stdin=subprocess.DEVNULL)
        base = self.git("hash-object", "-w", "-t", "tree", os.devnull)
        head = self.git("commit-tree", base, "-m", "head")
        self.git("update-ref", "refs/pull/7/head", head)
        self.git("update-ref", "refs/pull/8/head", head)
        entry._write_json(self.cfg / "local-exec.json",
                          dict(repos={REPO: str(self.case.root)}, repo_push_urls={REPO: self.remote.as_uri()}))
        merges = {"7": "a" * 40, "8": "b" * 40, "9": "c" * 40}
        done = dict(status="done", reason="ok", auto_resume=False, merges=merges, children=[dict(pr=7), dict(pr=8)])
        self.case.save(**done, phase="ship")
        fail = self.add("fail", register=True, status="done", reason="ok", auto_resume=False, phase="ship",
                        children=[dict(pr=7), dict(pr=9)], merges={"7": merges["7"], "9": merges["9"]})
        goods = [self.add(f"good-{label}", register=True, **done) for label in "abcde"]
        order = [fail, *goods]
        self.folder, self.reads = fail / "branches-git", []

        def pull_pages(hosted, endpoint, reason):
            self.reads.append((hosted.repo, endpoint, "", True, True))
            return list(self.pulls)

        with mock.patch.object(ship.Hosted, "pages", autospec=True, side_effect=pull_pages):
            with mock.patch.object(entry_branches.random, "sample", side_effect=lambda seq, k: order):
                with mock.patch.object(cli.entry_sweep, "sweep", return_value={}), mock.patch.object(cli.entry_sweep, "delete_scratch"):
                    rc, results, err = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, results), (0, {}))
        branch_lines = [line for line in err.splitlines() if " branches not deleted" in line]
        self.assertEqual(len(branch_lines), 1)
        self.assertEqual(len(list(self.case.state.glob("entry/*/branches-deleted"))), 4)
        with mock.patch.object(ship.Hosted, "pages", autospec=True, side_effect=pull_pages):
            with mock.patch.object(entry_branches.random, "sample", side_effect=lambda seq, k: order):
                with mock.patch.object(cli.entry_sweep, "sweep", return_value={}), mock.patch.object(cli.entry_sweep, "delete_scratch"):
                    rc, results, err2 = self.command("go", "--sweep", "--detached")
        self.assertEqual((rc, results), (0, {}))
        self.assertEqual(len(list(self.case.state.glob("entry/*/branches-deleted"))), 5)
