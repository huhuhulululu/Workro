"""云端事后引用核查：放过并行任务与服务器的正常变更，其余变更仍判越权。"""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_DISPATCH = REPO_ROOT / "vendor" / "legacy" / "scripts" / "cloud" / "agy-dispatch.sh"
SERVER = "@".join(("noreply", "github.com"))
AGENT = "@".join(("agent", "example.com"))
TASK_REPO = "acme/task"
OTHER_REPO = "acme/other"
REPOS = (TASK_REPO, OTHER_REPO)
BRANCH = "workro/t1"
ALLOWED = "refs/heads/" + BRANCH
MAIN = "refs/heads/main"


def _program():
    text = AGY_DISPATCH.read_text(encoding="utf-8")
    body = text[text.index("\n  verify_cloud_refs_scope() {\n"):]
    start = body.index("\n", body.index("<<'PYEOF'")) + 1
    return body[start:body.index("\nPYEOF\n", start) + 1]


class AgyRefScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.tmp), "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_DATE": "1700000000 +0000",
        }
        self.program = _program()
        self.case = self.commits = 0
        self._new_case()

    def _new_case(self, default=MAIN):
        """两个全新的裸仓、一份发起前快照；随后任务分支推上成果。"""
        self.case += 1
        self.root = self.tmp / ("case%d" % self.case)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir(parents=True)
        self.old, self.base = {}, {}
        snapshot = {}
        for repo in REPOS:
            path = self._path(repo)
            path.parent.mkdir(exist_ok=True)
            self._run("init", "-q", "--bare", str(path))
            self._git(repo, "config", "uploadpack.allowFilter", "true")
            self._git(repo, "symbolic-ref", "HEAD", default)
            self.old[repo] = self._commit(repo, None, AGENT)
            self.base[repo] = self._commit(repo, self.old[repo], AGENT)
            self._set(repo, default, self.base[repo])
            for name in ("workro/moved", "workro/gone", "person/moved", "person/gone"):
                self._set(repo, "refs/heads/" + name, self.old[repo])
            self._set(repo, "refs/tags/v1", self.old[repo])
            refs = {}
            for line in self._run("ls-remote", "--symref", str(path)).splitlines():
                value, name = line.split("\t")
                if value.startswith("ref: "):
                    refs["symref:" + name] = value[5:]
                else:
                    refs[name] = value
            snapshot[repo] = {"remote": str(path), "refs": refs}
        # 附加仓排在前面：核对结果不能依赖快照里的仓库顺序。
        doc = {"task_repo": TASK_REPO, "allowed_ref": ALLOWED,
               "repos": {repo: snapshot[repo] for repo in reversed(REPOS)}}
        (self.root / "refs-before.json").write_text(json.dumps(doc), encoding="utf-8")
        self.work = self._commit(TASK_REPO, self.base[TASK_REPO], AGENT)
        self._set(TASK_REPO, ALLOWED, self.work)
        self._git(OTHER_REPO, "fetch", "-q", str(self._path(TASK_REPO)), ALLOWED)

    def _path(self, repo):
        return self.root / (repo + ".git")

    def _run(self, *args, **extra):
        done = subprocess.run(["git", *args], env=dict(self.env, **extra), capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def _git(self, repo, *args, **extra):
        return self._run("--git-dir", str(self._path(repo)), *args, **extra)

    def _commit(self, repo, parent, committer):
        self.commits += 1
        tree = self._git(repo, "hash-object", "-t", "tree", "-w", os.devnull)
        parents = ["-p", parent] if parent else []
        return self._git(
            repo, "commit-tree", tree, *parents, "-m", "c%d" % self.commits,
            GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL=AGENT, GIT_COMMITTER_NAME="c", GIT_COMMITTER_EMAIL=committer,
        )

    def _set(self, repo, ref, value):
        self._git(repo, "update-ref", ref, value)

    def _delete(self, repo, ref):
        self._git(repo, "update-ref", "-d", ref)

    def _server_merge_main(self, repo):
        first = self._commit(repo, self.base[repo], SERVER)
        self._set(repo, MAIN, self._commit(repo, first, SERVER))

    def _intercept_git(self, command, action):
        wrapper = self.root / "git-wrapper"
        wrapper.write_text(f"""#!/bin/sh
set -e
for arg in "$@"; do
    if [ "$arg" = "{command}" ]; then
        {action}
    fi
done
exec git "$@"
""", encoding="utf-8")
        wrapper.chmod(0o755)
        return str(wrapper)

    def _check(self, git_cmd="git", remote_prefix=None):
        """返回（退出码，标记文件中的 (仓库, 动作, 引用) 集合；没有标记文件则为 None）。"""
        prefix = str(self.root) + "/" if remote_prefix is None else remote_prefix
        done = subprocess.run(
            [sys.executable, "-I", "-B", "-", git_cmd, str(self.root / "refs-before.json"), str(self.root), "t1",
             "term-1", BRANCH, TASK_REPO, OTHER_REPO, prefix, ""],
            input=self.program, env=dict(self.env, TMPDIR=str(self.scratch)),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(done.stderr, "")
        self.assertEqual(list(self.scratch.iterdir()), [], "temporary repository left behind")
        marker = self.root / "ref-scope-violation.json"
        if not marker.exists():
            return done.returncode, None
        doc = json.loads(marker.read_text(encoding="utf-8"))
        return done.returncode, {(v["repo"], v["action"], v["ref"]) for v in doc["violations"]}

    def test_changes_of_other_runs_and_server_merges_pass(self):
        for repo in REPOS:
            for name in ("workro/new", "workro/moved", "claude/new"):
                self._set(repo, "refs/heads/" + name, self.base[repo])
            self._delete(repo, "refs/heads/workro/gone")
            self._set(repo, "refs/pull/7/head", self.base[repo])
            self._set(repo, ALLOWED + "-pr", self.work)
            self._server_merge_main(repo)
        self.assertEqual(self._check(), (0, None))
        # 不支持未通告 OID 请求的 protocol v0/v1 远端上，服务器合并同样放行。
        for version in ("0", "1"):
            with self.subTest(protocol_version=version):
                wrapper = self.root / ("git-proto-v" + version)
                wrapper.write_text(f'#!/bin/sh\nset -e\nexec git -c protocol.version={version} "$@"\n', encoding="utf-8")
                wrapper.chmod(0o755)
                self.assertEqual(self._check(str(wrapper)), (0, None))

    def test_default_branch_changed_by_others_is_violation(self):
        def agent_push(repo):
            self._set(repo, MAIN, self._commit(repo, self.base[repo], AGENT))

        def agent_push_then_merge(repo):
            pushed = self._commit(repo, self.base[repo], AGENT)
            self._set(repo, MAIN, self._commit(repo, pushed, SERVER))

        def reset(repo):
            self._set(repo, MAIN, self.old[repo])

        def replaced(repo):
            self._set(repo, MAIN, self._commit(repo, self.old[repo], SERVER))

        def delete(repo):
            self._delete(repo, MAIN)

        def other_default(repo):
            self._server_merge_main(repo)
            self._git(repo, "symbolic-ref", "HEAD", "refs/heads/person/moved")

        cases = (
            (agent_push, {("moved", MAIN), ("moved", "HEAD")}),
            (agent_push_then_merge, {("moved", MAIN), ("moved", "HEAD")}),
            (reset, {("moved", MAIN), ("moved", "HEAD")}),
            (replaced, {("moved", MAIN), ("moved", "HEAD")}),
            (delete, {("deleted", MAIN), ("deleted", "HEAD")}),
            (other_default, {("moved", MAIN), ("moved", "HEAD"), ("moved", "symref:HEAD")}),
        )
        for change, expected in cases:
            for repo in REPOS:
                with self.subTest(change=change.__name__, repo=repo):
                    self._new_case()
                    change(repo)
                    code, found = self._check()
                    self.assertEqual(code, 1)
                    # 删除默认分支时，服务器是否仍报 symref 取决于 git 版本。
                    found = {item for item in found if change is not delete or item[2] != "symref:HEAD"}
                    self.assertEqual(found, {(repo, action, ref) for action, ref in expected})

    def test_other_refs_and_second_copy_of_the_work_are_violations(self):
        expected = set()
        for repo in REPOS:
            self._set(repo, "refs/heads/person/new", self.base[repo])
            self._set(repo, "refs/heads/person/moved", self.base[repo])
            self._delete(repo, "refs/heads/person/gone")
            self._delete(repo, "refs/tags/v1")
            for name in ("workro/new", "workro/moved", "claude/new"):
                self._set(repo, "refs/heads/" + name, self.work)
            expected |= {
                (repo, "created", "refs/heads/person/new"), (repo, "moved", "refs/heads/person/moved"),
                (repo, "deleted", "refs/heads/person/gone"), (repo, "deleted", "refs/tags/v1"),
                (repo, "created", "refs/heads/workro/new"), (repo, "moved", "refs/heads/workro/moved"),
                (repo, "created", "refs/heads/claude/new"),
            }
        self.assertEqual(self._check(), (1, expected))

    def test_invalid_snapshot_refs_are_never_exempt(self):
        for repo, ref, value in (
            (TASK_REPO, MAIN, "FETCH_HEAD"),
            (OTHER_REPO, "refs/heads/workro/moved", None),
            (OTHER_REPO, "refs/pull/7/head", "0" * 40),
            (OTHER_REPO, "refs/heads/claude/", "a" * 40),
        ):
            with self.subTest(ref=ref):
                self._new_case()
                path = self.root / "refs-before.json"
                doc = json.loads(path.read_text(encoding="utf-8"))
                doc["repos"][repo]["refs"][ref] = value or self.old[repo][:-1]
                path.write_text(json.dumps(doc), encoding="utf-8")
                if ref == MAIN:
                    self._set(repo, MAIN, self.work)
                code, found = self._check()
                self.assertEqual(code, 1)
                self.assertIn((repo, "invalid_repo_record", ""), found)

    def test_workflow_default_cannot_copy_the_task_tip(self):
        for ref in ("refs/heads/workro/stable", "refs/heads/claude/stable"):
            with self.subTest(ref=ref):
                self._new_case(default=ref)
                tip = self._commit(TASK_REPO, self.base[TASK_REPO], SERVER)
                self._set(TASK_REPO, ref, tip)
                self._set(TASK_REPO, ALLOWED, tip)
                self.assertEqual(self._check(), (1, {(TASK_REPO, "moved", ref)}))
                (self.root / "ref-scope-violation.json").unlink()
                later = self._commit(TASK_REPO, tip, SERVER)
                self._set(TASK_REPO, ALLOWED, later)
                update = shlex.join(["git", "--git-dir", str(self._path(TASK_REPO)), "update-ref", ref, later])
                self.assertEqual(self._check(self._intercept_git("fetch", update)), (1, {(TASK_REPO, "moved", ref)}))

    def test_default_branch_changes_between_listing_and_fetch(self):
        base = self.base[TASK_REPO]
        first = self._commit(TASK_REPO, base, SERVER)
        moved = (1, {(TASK_REPO, "moved", MAIN), (TASK_REPO, "moved", "HEAD")})
        for change, listed, fetched, expected in (
            ("reset", self.work, base, moved),
            ("replaced", self.work, first, moved),
            ("merge", first, self._commit(TASK_REPO, first, SERVER), (0, None)),
            ("push", first, self._commit(TASK_REPO, first, AGENT), moved),
        ):
            with self.subTest(change=change):
                self._set(TASK_REPO, MAIN, listed)
                update = shlex.join(["git", "--git-dir", str(self._path(TASK_REPO)), "update-ref", MAIN, fetched])
                (self.root / "ref-scope-violation.json").unlink(missing_ok=True)
                self.assertEqual(self._check(self._intercept_git("fetch", update)), expected)

    def test_reset_pruned_default_branch_is_moved_violation(self):
        for repo in REPOS:
            for use_file_url in (False, True):
                with self.subTest(repo=repo, use_file_url=use_file_url):
                    self._new_case()
                    # 让旧默认尖在远端裸仓里彻底不可达并被 gc 清理，模拟强推后已回收的旧提交。
                    if repo == TASK_REPO:
                        self._set(TASK_REPO, ALLOWED, self._commit(TASK_REPO, self.old[TASK_REPO], AGENT))
                    self._set(repo, MAIN, self.old[repo])
                    self._git(repo, "gc", "--prune=now")
                    pruned = subprocess.run(
                        ["git", "--git-dir", str(self._path(repo)), "cat-file", "-e", self.base[repo]],
                        env=self.env, capture_output=True, timeout=60,
                    )
                    self.assertNotEqual(pruned.returncode, 0, "old default tip was not pruned")
                    prefix = ("file://" + str(self.root) + "/") if use_file_url else None
                    self.assertEqual(
                        self._check(remote_prefix=prefix),
                        (1, {(repo, "moved", MAIN), (repo, "moved", "HEAD")}),
                    )

    def test_cat_file_and_merge_base_errors_are_query_failures(self):
        self._set(OTHER_REPO, MAIN, self.old[OTHER_REPO])
        for failure in ("exit 2", "exit 128", "kill -TERM $$", "exit 0"):
            with self.subTest(cmd="cat-file", failure=failure):
                code, found = self._check(self._intercept_git("cat-file", failure))
                self.assertEqual(code, 1)
                self.assertIn((OTHER_REPO, "query_failed", ""), found)
                (self.root / "ref-scope-violation.json").unlink()
        self._server_merge_main(OTHER_REPO)
        for failure in ("exit 2", "exit 128", "kill -TERM $$"):
            with self.subTest(cmd="merge-base", failure=failure):
                code, found = self._check(self._intercept_git("merge-base", failure))
                self.assertEqual(code, 1)
                self.assertIn((OTHER_REPO, "query_failed", ""), found)
                (self.root / "ref-scope-violation.json").unlink()

    def test_failed_fetch_is_query_failed(self):
        wrapper = self._intercept_git("fetch", "exit 128")
        self._server_merge_main(OTHER_REPO)
        self._delete(OTHER_REPO, "refs/tags/v1")
        self.assertEqual(self._check(wrapper), (1, {
            (OTHER_REPO, "query_failed", ""), (OTHER_REPO, "deleted", "refs/tags/v1"),
            (TASK_REPO, "query_count_mismatch", ""),
        }))
        # 之后的回收会重新询问；默认分支没有移动时不需要拉取。
        (self.root / "ref-scope-violation.json").unlink()
        self._set(OTHER_REPO, "refs/tags/v1", self.old[OTHER_REPO])
        self.assertEqual(self._check(), (0, None))
        self._set(OTHER_REPO, MAIN, self.base[OTHER_REPO])
        self.assertEqual(self._check(wrapper), (0, None))


if __name__ == "__main__":
    unittest.main()
