import json
from unittest import mock

from tests import test_entry_copies, test_go_scan
from workro import cli, entry, ship


class BranchTests(test_go_scan.ScanFixture):
    def test_landed_run_loses_only_branches_that_are_kept_elsewhere(self):
        self.launch.side_effect, remote, run = self.case.popen, self.case.root / "remote.git", self.directory
        git = lambda *args: test_entry_copies.git("-C", remote, "-c", "user.name=t", "-c", "user.email=t", *args)
        test_entry_copies.git("init", "-q", "--bare", remote)
        commit = lambda *parents: git("commit-tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904", "-m", str(parents), *(f"-p{p}" for p in parents))
        head, lost = commit(old := commit(main := commit())), commit(main, main)
        gone = {"workro/x": old, "claude/x": head, "workro/y": (other := commit(main)), "workro/rev-x": lost, "workro/revu-x": lost, "workro/x-pr": head}
        used = {**(stay := {"workro/lost": lost, "workro/rv-x": lost, "main": old, "workro/moved": head, "workro/failed": head, "workro/person": head}), "workro/base": old, "workro/head": old}
        for name, tip in {**gone, **used, "../pull/7/head": head, "../pull/8/head": other}.items():
            git("update-ref", f"refs/heads/{name}".replace("heads/../", ""), tip)
        rows = [dict(type="receipt", status="failed" if name == "workro/failed" else "completed", branch=name, commit=main if name == "workro/moved" else tip)
                for name, tip in {**gone, **used}.items() if name not in ("workro/x-pr", "workro/person")] + [dict(type="pr_opened", node="x", sha=head)]
        for folder, part in (("engine", rows[::2]), ("engine-w2", rows[1::2]), ("branches-git", [])):  # A killed scan left the last one.
            (run / folder).mkdir(exist_ok=True)
            (run / folder / "ledger.jsonl").write_text("".join(json.dumps(row) + "\n" for row in part))
        entry._write_json(self.cfg / "local-exec.json", dict(repos={}, repo_push_urls={test_go_scan.REPO: remote.as_uri()}))
        pages, every = self.case.patch(mock.patch.object(ship.Hosted, "pages")), {**gone, **used}
        self.case.doc.update(status="done", merges={"7": main, "8": main, "9": main}, children=[dict(pr=7), dict(pr=8)])
        # Not done, one not merged, no such head, a remote that fails, one that refuses, a branch in use, success, and nothing left to ask.
        for change, deny, base, left, calls, lines in (
                (dict(status="refused"), "false", "o", every, 0, 0), (dict(merges={"7": main}), "false", "o", every, 0, 0),
                (dict(children=[dict(pr=7), dict(pr=9)]), "false", "o", every, 1, 1), ({}, "bad", "o", every, 2, 1), ({}, "true", "o", every, 3, 1),
                ({}, "false", "workro/base", used, 4, 1), ({}, "false", "o", stay, 5, 0), ({}, "false", "o", stay, 5, 0)):
            git("config", "receive.denyDeletes", deny)
            self.case.save(**change)
            pages.side_effect = lambda *_: cli.sys.stdout.getvalue() and [dict(head=dict(ref=base.replace("base", "head")), base=dict(ref=base))]
            self.assertEqual(self.command("go", "--sweep"), (0, {}, ""), "a caller that waits is not delayed")
            rc, results, err = self.command("go", "--sweep", "--detached")
            self.assertEqual((rc, results, err.count("could not delete remote"), pages.mock_calls.count(mock.call("pulls?state=open", mock.ANY)),
                              {*git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").split()}, (run / "branches-git").exists()),
                             (0, {}, lines, calls, {*left}, not calls), err)
