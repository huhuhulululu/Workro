"""The history of a merged batch proves which heads have landed. Every chain is built with real git."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from workro import accept_core, batch_proof, entry, ship

REPO, BATCH = entry.GO_REPOS[0], 90
RUN = subprocess.run


class BatchWorld:
    """A repository, its checkout and the pull requests that a stubbed gh answers for."""

    def __init__(self, case):
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        root = Path(os.path.realpath(temp.name))
        self.origin, self.engine = root / "origin", root / "engine"
        for path in (self.origin, self.engine):
            RUN(["git", "init", "-q", "-b", "main", str(path)], check=True, env=accept_core._clean_git_env())
        self.git("remote", "add", "origin", str(self.origin), at=self.engine)
        self.prs, self.comments, self.reads, self.writes, self.faults = {}, {}, [], [], []
        self.filler = 0  # Other pull requests that GitHub names before those of this world.
        self.start = self.commit({"base": "one\n"})
        self.main(self.start)
        run = patch.object(subprocess, "run", self.run)
        run.start()
        case.addCleanup(run.stop)

    def git(self, *args, at=None, data=None):
        return RUN(["git", "-C", str(at or self.origin), "-c", "user.name=Workro", "-c", "user.email=workro", *args],
                   env=accept_core._clean_git_env(), check=True, capture_output=True, text=True, input=data).stdout.strip()

    def commit(self, files, *parents):
        """Commit the tree of the first parent with these files changed."""
        self.git("read-tree", *([parents[0]] if parents else ["--empty"]))
        for name, text in files.items():
            blob = self.git("hash-object", "-w", "--stdin", data=text)
            self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        return self.join(self.git("write-tree"), *parents)

    def join(self, tree, *parents):
        return self.git("commit-tree", tree, *(arg for parent in parents for arg in ("-p", parent)), "-m", "change")

    def main(self, commit):
        self.git("update-ref", "refs/heads/main", commit)

    def member(self, name, base=None):
        return self.commit({name: f"{name}\n"}, base or self.start)

    def chain(self, *heads, start=None):
        tip = start or self.start
        for head in heads:
            tip = self.join(self.git("merge-tree", "--write-tree", tip, head), tip, head)
        return tip

    def pull(self, number, head, *, ref="workro/run-impl", repo=REPO, merge=None, state="open"):
        self.git("update-ref", f"refs/pull/{number}/head", head)
        self.prs[number] = dict(
            number=number, state="closed" if merge else state, merged=bool(merge), merge_commit_sha=merge,
            merged_at="2025-01-01T00:00:00Z" if merge else None, base=dict(ref="main", repo=dict(full_name=REPO)),
            head=dict(ref=ref, sha=head, repo=dict(full_name=repo)))

    def land(self, tip, *, parent=None, tree=None, **pull):
        """Squash the chain onto main as GitHub does. Return the merge commit."""
        merge = self.join(tree or f"{tip}^{{tree}}", parent or self.start)
        self.main(merge)
        self.pull(BATCH, tip, **{"ref": f"workro/batch-{tip}", "merge": merge, **pull})
        return merge

    def run(self, argv, **kwargs):
        if argv[0] != "gh":
            return RUN(argv, **kwargs)
        path, method = argv[2].removeprefix(f"repos/{REPO}/"), "GET"
        if "--method" in argv:
            method = argv[argv.index("--method") + 1]
            self.writes.append((method, path))
        else:
            self.reads.append(path)
        for fault in self.faults:
            pattern, output = fault
            if re.search(pattern, f"{method} {path}"):
                self.faults.remove(fault)
                if output is None:
                    return subprocess.CompletedProcess(argv, 1, b"", b"gh: Server Error (HTTP 502)")
                return subprocess.CompletedProcess(argv, 0, output, b"")
        body = json.loads(kwargs["input"]) if kwargs.get("input") else {}
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.answer(path, body)).encode(), b"")

    def answer(self, path, body):
        page = int(path.partition("&page=")[2] or 1)
        path = path.partition("?")[0]
        if path == "pulls":
            return []  # No batch is open.
        kind, _, rest = path.partition("/")
        if path == "git/ref/heads/main":
            return dict(ref="refs/heads/main", object=dict(type="commit", sha=self.git("rev-parse", "main")))
        if path.startswith("git/commits/"):
            tree, *parents = self.git("rev-parse", f"{path[12:]}^{{tree}}", f"{path[12:]}^@").split()
            return dict(sha=path[12:], tree=dict(sha=tree), parents=[dict(sha=sha) for sha in parents])
        if kind == "commits":
            holds = [pr for pr in self.prs.values()
                     if rest[:40] in self.git("rev-list", pr["head"]["sha"]).split()]
            other = dict(number=1, merged_at=None)
            return ([other] * self.filler + holds)[(page - 1) * 100:page * 100]
        if kind == "pulls":
            self.prs[int(rest)].update(body)
            return self.prs[int(rest)]
        comments = self.comments.setdefault(int(rest.split("/")[0]), [])
        if body:
            comments.append(body)
            return body
        return comments[(page - 1) * 100:page * 100]


class BatchProofTests(unittest.TestCase):
    def setUp(self):
        self.world = BatchWorld(self)
        self.head = self.world.member("a")

    def landing(self, head=None):
        return ship.find_landing(ship.Hosted(REPO), str(self.world.engine), head or self.head)

    def reason(self, tip):
        main = self.world.git("rev-parse", "main")
        chain, reason = batch_proof.read_chain(str(self.world.engine), main, tip, ship.Hosted(REPO).repeat)
        self.assertEqual(chain is None, reason is not None)
        return reason

    def no_batch(self, tip, reason):
        self.assertEqual(self.reason(tip), reason)
        self.world.land(tip)
        self.unread()

    def unread(self):
        with self.assertRaises(ship.ReadFailed) as failed:
            self.landing()
        self.assertEqual((str(failed.exception), failed.exception.detail), ("landing_unverified", "chain_unread"))

    def test_one_member(self):
        tip = self.world.chain(self.head)
        refs = self.world.git("for-each-ref", at=self.world.engine)
        merge = self.world.land(tip)
        self.assertEqual(self.landing(), ship.Landing(BATCH, merge))
        self.assertEqual(self.world.git("for-each-ref", at=self.world.engine), refs)
        self.assertEqual(self.world.git("count-objects", at=self.world.engine), "0 objects, 0 kilobytes")
        self.assertFalse((self.world.engine / ".git/FETCH_HEAD").exists())
        # Main goes on. The proof stays.
        self.world.main(self.world.commit({"later": "x\n"}, merge))
        self.assertEqual(self.landing(), ship.Landing(BATCH, merge))

    def test_four_members_in_order(self):
        heads = [self.head, *(self.world.member(name) for name in "bcd")]
        tip = self.world.chain(*heads)
        chain, reason = batch_proof.read_chain(str(self.world.engine), self.world.start, tip, ship.Hosted(REPO).repeat)
        self.assertEqual((chain.start, chain.members, reason), (self.world.start, tuple(heads), None))
        merge = self.world.land(tip)
        self.assertEqual([self.landing(head) for head in heads], [ship.Landing(BATCH, merge)] * 4)

    def test_ancestor_that_is_no_second_parent(self):
        later = self.world.member("b", self.head)
        merge = self.world.land(self.world.chain(later))
        self.assertIsNone(self.landing())
        self.assertEqual(self.landing(later), ship.Landing(BATCH, merge))

    def test_link_with_a_changed_tree(self):
        self.no_batch(self.world.commit({"a": "other\n"}, self.world.start, self.head), "batch_link_tree")

    def test_link_with_a_conflict(self):
        other = self.world.commit({"a": "other\n"}, self.world.start)
        first = self.world.chain(other)
        self.no_batch(self.world.join(f"{first}^{{tree}}", first, self.head), "batch_link_conflict")

    def test_link_with_one_parent(self):
        self.no_batch(self.head, "batch_link_parents")

    def test_link_with_three_parents(self):
        tree = f"{self.world.chain(self.head)}^{{tree}}"
        self.no_batch(self.world.join(tree, self.world.start, self.head, self.world.member("b")), "batch_link_parents")

    def test_five_members(self):
        self.no_batch(self.world.chain(self.head, *(self.world.member(name) for name in "bcde")), "batch_too_long")

    def test_fifth_link_on_top_of_four_members(self):
        tip = self.world.chain(self.head, *(self.world.member(name) for name in "bcd"))
        self.world.land(tip)
        self.assertEqual(self.landing().batch, BATCH)
        # "Update branch" takes a newer main into the branch of the batch.
        self.world.land(self.world.chain(self.world.member("later"), start=tip))
        self.unread()

    def test_ordinary_commit_on_top_of_a_landed_batch(self):
        tip = self.world.chain(self.head, self.world.member("b"))
        self.world.land(tip)
        self.assertEqual(self.landing().batch, BATCH)
        self.world.land(self.world.commit({"extra": "x\n"}, tip))
        self.unread()

    def test_commit_of_main_is_no_chain(self):
        self.assertEqual(self.reason(self.world.start), "batch_empty")

    def test_branch_of_another_repository_or_another_name(self):
        for pull in (dict(repo="other/project"), dict(ref="workro/batch-"), dict(ref="topic"),
                     dict(ref="workro/batch-proof-impl"), dict(ref="workro/batch-" + "a" * 39),
                     dict(ref="workro/batch-" + "a" * 41), dict(ref="workro/batch-" + "A" * 40)):
            with self.subTest(pull=pull):
                self.world.land(self.world.chain(self.head), **pull)
                self.assertIsNone(self.landing())
        self.world.land(self.world.chain(self.head))
        self.world.prs[BATCH]["base"]["ref"] = "other"
        self.assertIsNone(self.landing())
        self.world.prs[BATCH]["base"]["ref"] = "main"
        self.world.prs[BATCH]["head"]["repo"] = None
        self.assertIsNone(self.landing())

    def mismatch(self, **squash):
        self.world.land(self.world.chain(self.head), **squash)
        with self.assertRaises(ship.ReadFailed) as failed:
            self.landing()
        self.assertEqual((str(failed.exception), failed.exception.detail), ("landing_unverified", "squash_mismatch"))

    def test_merge_commit_with_another_parent(self):
        self.mismatch(parent=self.world.commit({"later": "x\n"}, self.world.start))

    def test_merge_commit_with_another_tree(self):
        self.mismatch(tree=f"{self.world.start}^{{tree}}")

    def test_open_batch_and_batch_closed_without_a_merge(self):
        tip = self.world.chain(self.head)
        for state in ("open", "closed"):
            with self.subTest(state=state):
                self.world.pull(BATCH, tip, ref=f"workro/batch-{tip}", state=state)
                self.assertIsNone(self.landing())

    def test_answer_that_cannot_be_understood_is_no_answer(self):
        self.world.land(self.world.chain(self.head))
        for path, output in ((r"commits/\w+/pulls", None), (r"commits/\w+/pulls", b"{}"), (r"commits/\w+/pulls", b"[1]"),
                             (r"commits/\w+/pulls", b"<html>"), (r"commits/\w+/pulls", b'[{"number": 90}]'),
                             (r"commits/\w+/pulls", b'[{"number": 90, "merged_at": false}]'),
                             (r"pulls/90", None), (r"pulls/90", b"{}"), (r"git/ref", None), (r"git/commits", None)):
            with self.subTest(path=path, output=output):
                self.world.faults = [(path, output)]
                with self.assertRaisesRegex(ship.ReadFailed, "^landing_unverified$"):
                    self.landing()
                self.assertEqual(self.world.faults, [])
        self.world.git("remote", "set-url", "origin", str(self.world.origin / "absent"), at=self.world.engine)
        with self.assertRaisesRegex(ship.ReadFailed, "^landing_unverified$"):
            self.landing()


if __name__ == "__main__":
    unittest.main()
