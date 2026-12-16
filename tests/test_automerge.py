import ast
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest import mock

from workro import automerge, ledger as workro_ledger

REPO_ROOT = Path(__file__).resolve().parent.parent


class AutoMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.remote = self.root / "remote.git"
        self.repo = self.root / "repo"
        self.state_dir = self.root / "state"
        self.ledger = workro_ledger.Ledger(str(self.state_dir))
        self.git("init", "--bare", str(self.remote))
        self.git("init", "-b", "main", str(self.repo))
        self.git("config", "user.name", "Test", cwd=self.repo)
        self.git("config", "user.email", "test@localhost", cwd=self.repo)
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "note.md").write_text("base\n", encoding="utf-8")
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-m", "base", cwd=self.repo)
        self.base = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("remote", "add", "origin", str(self.remote), cwd=self.repo)
        self.git("push", "origin", "main", cwd=self.repo)
        self.config = self.root / "accept-policy.json"
        self.log = self.root / "log"
        self.tools = self.root / "tools"
        self.tools.mkdir()
        advance_remote = (
            'cur=$(git --git-dir="$TEST_REMOTE" rev-parse refs/heads/main)\n'
            'new=$(echo updated | git --git-dir="$TEST_REMOTE" -c user.name=Test -c user.email=test@localhost commit-tree "${cur}^{tree}" -p "$cur")\n'
            'git --git-dir="$TEST_REMOTE" update-ref refs/heads/main "$new"\n'
        )
        (self.tools / "gh").write_text(
            '#!/bin/sh\n'
            'echo "gh $*" >> "$TEST_LOG"\n'
            'if [ "$2" = view ]; then\n'
            '  if [ "$7" = mergeCommit ]; then\n'
            '    if [ -n "$GH_MERGE_COMMIT_SLEEP" ]; then sleep "$GH_MERGE_COMMIT_SLEEP"; fi\n'
            '    printf \'{"mergeCommit":{"oid":"%s"}}\\n\' "$(cat "$TEST_LOG.commit")"\n'
            '    exit 0\n'
            '  fi\n'
            '  if [ -n "$GH_VIEW_SLEEP" ]; then sleep "$GH_VIEW_SLEEP"; fi\n'
            '  if [ "$MOVE_ON_VIEW" = 1 ]; then\n' + advance_remote + '  fi\n'
            '  printf \'{"baseRefName":"%s","state":"%s"}\\n\' "${GH_BASE_REF:-main}" "${GH_STATE:-OPEN}"\n'
            '  exit 0\n'
            'fi\n'
            'if [ -n "$GH_MERGE_SLEEP" ]; then sleep "$GH_MERGE_SLEEP"; fi\n'
            'if [ "$GH_EXIT" = 1 ]; then echo "head mismatch" >&2; exit 1; fi\n'
            'tip=""\n'
            'prev=""\n'
            'for arg in "$@"; do\n'
            '  if [ "$prev" = "--match-head-commit" ]; then tip="$arg"; fi\n'
            '  prev="$arg"\n'
            'done\n'
            'cur=$(git --git-dir="$TEST_REMOTE" rev-parse refs/heads/main)\n'
            'if [ "$MOVE_DURING_MERGE" = 1 ]; then\n'
            '  cur=$(echo raced | git --git-dir="$TEST_REMOTE" -c user.name=Test -c user.email=test@localhost commit-tree "${cur}^{tree}" -p "$cur")\n'
            '  git --git-dir="$TEST_REMOTE" update-ref refs/heads/main "$cur"\n'
            'fi\n'
            'td=$(mktemp -d)\n'
            'git -C "$td" init -q\n'
            'git -C "$td" fetch -q "$TEST_REMOTE" refs/heads/main "$tip"\n'
            'git -C "$td" checkout -q --detach "$cur"\n'
            'git -C "$td" -c user.name=Test -c user.email=test@localhost merge -q --no-ff --no-edit "$tip"\n'
            'tree=$(git -C "$td" rev-parse "HEAD^{tree}")\n'
            'git -C "$td" push -q "$TEST_REMOTE" HEAD:refs/tmp/merge-tmp\n'
            'new=$(echo squashed | git --git-dir="$TEST_REMOTE" -c user.name=Test -c user.email=test@localhost commit-tree "$tree" -p "$cur")\n'
            'git --git-dir="$TEST_REMOTE" update-ref refs/heads/main "$new"\n'
            'git --git-dir="$TEST_REMOTE" update-ref -d refs/tmp/merge-tmp\n'
            'rm -rf "$td"\n'
            'echo "$new" > "$TEST_LOG.commit"\n',
            encoding="utf-8",
        )
        (self.tools / "gh").chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=f"{self.tools}:{os.environ['PATH']}",
            TEST_LOG=str(self.log),
            TEST_REMOTE=str(self.remote),
        )
        self.suite_calls = []
        self.suite_result = ("passed", 0, "ok", "suite_passed")
        self.suite_hook = None
        self._orig_rs = automerge.remote_suite
        automerge.remote_suite = SimpleNamespace(run_remote_suite=self._stub_remote_suite)
        self.addCleanup(self._restore_remote_suite)
        self.set_policy()

    def _restore_remote_suite(self):
        automerge.remote_suite = self._orig_rs

    def _stub_remote_suite(self, tree_sha, *, repo_path, config_dir=None, runner=None, timeout_s=None, on_complete=None):
        files = sorted(self.git("-C", str(repo_path), "ls-tree", "-r", "--name-only", tree_sha).splitlines())
        self.suite_calls.append({"tree_sha": tree_sha, "repo_path": str(repo_path), "config_dir": str(config_dir), "timeout_s": timeout_s, "files": files})
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(f"remote_suite {','.join(files)}\n")
        if self.suite_hook is not None:
            self.suite_hook(tree_sha, repo_path, config_dir)
        if on_complete is not None and self.suite_result[0] != "refused":
            on_complete({"run_id": "fixture-ci-run", "tree_sha": tree_sha, "status": self.suite_result[0],
                         "started_at": 20, "completed_at": 22})
        return self.suite_result

    def advance_remote_main(self):
        cur = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        new = subprocess.run(
            ["git", "--git-dir", str(self.remote), "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit-tree", f"{cur}^{{tree}}", "-p", cur],
            input="moved\n", check=True, text=True, capture_output=True,
        ).stdout.strip()
        self.git("--git-dir", str(self.remote), "update-ref", "refs/heads/main", new)
        return new

    def set_policy(self, *, auto_merge=True, extra=None, other_repos=None):
        entry = {"auto_merge": auto_merge}
        if extra is not None:
            entry.update(extra)
        repos = {"owner/repo": entry}
        if other_repos:
            repos.update(other_repos)
        self.config.write_text(json.dumps({"repos": repos}), encoding="utf-8")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()

    def tip(self, name="docs/note.md", branch="feature", content=None, base_ref=None, mode=None):
        self.git("checkout", "-B", branch, base_ref or self.base, cwd=self.repo)
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(branch if content is None else content, encoding="utf-8")
        if mode is not None:
            path.chmod(mode)
        self.git("add", "-f", "--", name, cwd=self.repo)
        self.git("commit", "-m", branch, cwd=self.repo)
        sha = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-f", "origin", branch, cwd=self.repo)
        return sha

    def run_merge(self, tip, branch="feature", risk="small", env=None, base=None,
                  base_branch="main", git_cmd="git", number=42, stop=None,
                  repo="owner/repo", remote_options=None, use_ledger=False, node="n1", on_ci_complete=None):
        use_env = self.env if env is None else env
        ro = (lambda tmp: ([], use_env, None)) if remote_options is None else remote_options
        return automerge.merge_if_enabled(
            self.config, repo, base_branch, branch,
            self.base if base is None else base, tip, number, risk,
            git_cmd, str(self.remote), use_env, ro, stop,
            ledger=self.ledger if use_ledger else None, node=node if use_ledger else None, on_ci_complete=on_ci_complete,
        )

    def calls(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def assert_locks_free(self):
        self.assertTrue(automerge._RUN_LOCK.acquire(blocking=False))
        automerge._RUN_LOCK.release()
        self.assertTrue(automerge._LOCK.acquire(blocking=False))
        automerge._LOCK.release()

    def test_disabled(self):
        self.config.write_text("{}", encoding="utf-8")
        self.assertIsNone(self.run_merge("missing"))
        self.set_policy(auto_merge=False)
        self.assertIsNone(self.run_merge("missing"))
        self.assertEqual(self.calls(), [])

    # Rule 1 & 4: Suite runs ONLY via remote_suite.run_remote_suite on exact merge tree; no local suite execution exists.
    def test_remote_suite_only_on_exact_merge_tree_and_no_local_suite_subprocess(self):
        marker = self.root / "local-suite-should-never-run"
        self.set_policy(extra={"full_suite": f"touch {shlex.quote(str(marker))}"})
        tip = self.tip("docs/a.svg", "svg-ok", content="<svg/>")

        spawned = []
        orig_popen = subprocess.Popen
        def spy_popen(args, *a, **kw):
            spawned.append(list(args))
            return orig_popen(args, *a, **kw)

        with mock.patch.object(automerge.subprocess, "Popen", side_effect=spy_popen):
            self.assertIsNone(self.run_merge(tip, "svg-ok"))

        self.assertFalse(marker.exists(), "local full_suite command must never execute")
        self.assertTrue(spawned)
        for argv in spawned:
            exe = os.path.basename(argv[0])
            self.assertIn(exe, ("git", "gh"), msg=f"unexpected local subprocess from automerge: {argv!r}")
        self.assertEqual(len(self.suite_calls), 1)
        call = self.suite_calls[0]
        self.assertRegex(call["tree_sha"], r"^[0-9a-f]{40}$")
        self.assertEqual(call["config_dir"], str(self.config.parent))
        self.assertEqual(call["timeout_s"], automerge.SUITE_TIMEOUT_S)
        self.assertIn("docs/a.svg", call["files"])

        # AST guard: no shell= anywhere in automerge.py.
        tree = ast.parse((REPO_ROOT / "src" / "workro" / "automerge.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    self.assertNotEqual(kw.arg, "shell")

    def test_remote_suite_unavailable_failure_and_timeout_stop(self):
        tip = self.tip("docs/guide.md", "rs-states")

        # 1. remote_suite module unavailable (None).
        automerge.remote_suite = None
        self.assertEqual(self.run_merge(tip, "rs-states", use_ledger=True, node="n-none"), "auto_merge_suite_unavailable")
        self.assertEqual(self.calls(), [])

        # 2. remote_suite returns refused (unconfigured / invalid entry).
        automerge.remote_suite = SimpleNamespace(run_remote_suite=self._stub_remote_suite)
        for reason in ("suite_config_missing", "suite_entry_invalid"):
            self.suite_result = ("refused", None, "", reason)
            self.assertEqual(self.run_merge(tip, "rs-states", use_ledger=True, node="n-refused"), "auto_merge_suite_unavailable")
        self.assertFalse(any(c.startswith("gh ") for c in self.calls()))

        # 3. remote_suite fails.
        self.suite_result = ("failed", 1, "FAIL", "suite_failed")
        self.assertEqual(self.run_merge(tip, "rs-states", use_ledger=True, node="n-fail"), "full suite failed")
        self.assertFalse(any(c.startswith("gh ") for c in self.calls()))

        # 4. remote_suite times out.
        self.suite_result = ("timeout", None, "", "suite_timeout")
        self.assertEqual(self.run_merge(tip, "rs-states", use_ledger=True, node="n-to"), "auto_merge_timeout:suite")
        self.assertFalse(any(c.startswith("gh ") for c in self.calls()))

        statuses = [(e["node"], e["status"], e["reason"]) for e in self.ledger.read_events()]
        self.assertEqual(statuses, [
            ("n-none", "stopped", "auto_merge_suite_unavailable"),
            ("n-refused", "stopped", "auto_merge_suite_unavailable"),
            ("n-refused", "stopped", "auto_merge_suite_unavailable"),
            ("n-fail", "stopped", "full suite failed"),
            ("n-to", "stopped", "auto_merge_timeout:suite"),
        ])

    # Rule 2 & 4: Allow list under docs/ with allowed doc/image extensions; behaviour inputs & non-doc extensions refused.
    def test_allowed_docs_extensions_accepted(self):
        allowed = [
            "docs/a.svg", "docs/guide.md", "Docs/Sub/Note.TXT", "docs/pic.png",
            "docs/a.jpg", "docs/b.jpeg", "docs/c.gif", "docs/d.webp", "docs/cafe\u0301.md",
        ]
        for idx, name in enumerate(allowed):
            with self.subTest(name=name):
                cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
                self.git("fetch", "origin", "main", cwd=self.repo)
                self.base = cur_main
                tip = self.tip(name, f"ok-{idx}")
                self.assertIsNone(self.run_merge(tip, f"ok-{idx}"))

    def test_disallowed_paths_extensions_and_behaviour_inputs_refused(self):
        cases = [
            ("docs/conftest.py", "auto_merge_not_eligible:extension"),
            ("docs/test_x.py", "auto_merge_not_eligible:extension"),
            ("docs/run.sh", "auto_merge_not_eligible:extension"),
            ("docs/.hidden.md", "auto_merge_not_eligible:extension"),
            ("docs/model-info.md", "auto_merge_not_eligible:behaviour_input"),
            ("Docs/Model-Info.MD", "auto_merge_not_eligible:behaviour_input"),
            ("README.md", "auto_merge_not_eligible:behaviour_input"),
            ("CLOUD_ASK.md", "auto_merge_not_eligible:behaviour_input"),
            ("CHANGELOG.md", "auto_merge_not_eligible:path"),
            ("src/workro/scopecheck.py", "auto_merge_not_eligible:path"),
            ("src/workro/export.py", "auto_merge_not_eligible:path"),
            ("src/workro/remote_adapter.py", "auto_merge_not_eligible:path"),
            ("src/workro/orca_probe.py", "auto_merge_not_eligible:path"),
            ("scripts/leak_scan.py", "auto_merge_not_eligible:path"),
            (".leakscan-allow", "auto_merge_not_eligible:path"),
            ("pyproject.toml", "auto_merge_not_eligible:path"),
            ("tests/conftest.py", "auto_merge_not_eligible:path"),
            ("src/workro/accept.py", "auto_merge_not_eligible:path"),
            ("bin/workro-run", "auto_merge_not_eligible:path"),
            ("Makefile", "auto_merge_not_eligible:path"),
            (".github/workflows/x.yml", "auto_merge_not_eligible:path"),
            ("docs/.gitattributes", "auto_merge_not_eligible:path"),
            (r"docs\evil.md", "auto_merge_not_eligible:path"),
        ]
        for idx, (probe, expected) in enumerate(cases):
            with self.subTest(probe=probe):
                tip = self.tip(probe, f"deny-{idx}")
                self.assertEqual(self.run_merge(tip, f"deny-{idx}"), expected)
        self.assertEqual(self.calls(), [])

    def test_docs_executable_bit_mode_change_symlink_and_gitlink_refused(self):
        tip_exec = self.tip("docs/run.md", "doc-exec", mode=0o755)
        self.assertEqual(self.run_merge(tip_exec, "doc-exec"), "auto_merge_not_eligible:executable_mode")

        self.git("checkout", "-B", "doc-chmod-plus", self.base, cwd=self.repo)
        (self.repo / "docs" / "note.md").chmod(0o755)
        self.git("add", "docs/note.md", cwd=self.repo)
        self.git("commit", "-m", "chmod +x", cwd=self.repo)
        tip_plus = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-f", "origin", "doc-chmod-plus", cwd=self.repo)
        self.assertEqual(self.run_merge(tip_plus, "doc-chmod-plus"), "auto_merge_not_eligible:executable_mode")

        self.git("checkout", "-B", "sym-branch", self.base, cwd=self.repo)
        (self.repo / "docs" / "link.md").symlink_to("note.md")
        self.git("add", "docs/link.md", cwd=self.repo)
        self.git("commit", "-m", "add symlink", cwd=self.repo)
        sym_tip = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-f", "origin", "sym-branch", cwd=self.repo)
        self.assertEqual(self.run_merge(sym_tip, "sym-branch"), "auto_merge_not_eligible:symlink")

        self.git("checkout", "-B", "gitlink-branch", self.base, cwd=self.repo)
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},docs/submod", cwd=self.repo)
        self.git("commit", "-m", "add gitlink", cwd=self.repo)
        gl_tip = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-f", "origin", "gitlink-branch", cwd=self.repo)
        self.assertEqual(self.run_merge(gl_tip, "gitlink-branch"), "auto_merge_not_eligible:gitlink")
        self.assertEqual(self.calls(), [])

    def test_nfd_vs_nfc_and_policy_list_only_excludes_more(self):
        self.set_policy(extra={"high_risk_paths": ["docs/caf\u00e9.md", "docs/internal/", "src/"]})
        self.assertEqual(self.run_merge(self.tip("docs/cafe\u0301.md", "nfd-excl"), "nfd-excl"), "auto_merge_not_eligible:policy_excluded")
        self.assertEqual(self.run_merge(self.tip("Docs/Internal/secret.md", "int-excl"), "int-excl"), "auto_merge_not_eligible:policy_excluded")
        self.assertEqual(self.run_merge(self.tip("src/foo.py", "src-never"), "src-never"), "auto_merge_not_eligible:path")
        self.assertIsNone(self.run_merge(self.tip("docs/public.md", "doc-ok"), "doc-ok"))

    # Rule 3: Kill the three surviving mutations.
    def test_mutation_dotdot_and_dotgit_path_component_check(self):
        real_git = shlex.quote(shutil.which("git") or "git")
        tip = self.tip("docs/clean.md", "mut-comp")
        for idx, spoof in enumerate(("docs/../evil.md", "docs/sub/../evil.md", "docs/.git/evil.md", "docs/sub/.git/note.txt")):
            with self.subTest(spoof=spoof):
                fake_git = self.tools / f"diff-spoof-{idx}"
                fake_git.write_text(
                    f"#!{sys.executable}\n"
                    "import subprocess, sys\n"
                    "if 'diff' in sys.argv:\n"
                    f"    sys.stdout.write(':000000 100644 ' + '0'*40 + ' ' + 'a'*40 + ' A\\x00' + {spoof!r} + '\\x00')\n"
                    "    raise SystemExit(0)\n"
                    f"raise SystemExit(subprocess.run([{shutil.which('git') or 'git'!r}, *sys.argv[1:]]).returncode)\n",
                    encoding="utf-8",
                )
                fake_git.chmod(0o755)
                self.assertEqual(self.run_merge(tip, "mut-comp", git_cmd=str(fake_git)), "auto_merge_not_eligible:path")
        self.assertEqual(self.suite_calls, [])
        self.assertEqual(self.calls(), [])

    def test_mutation_post_suite_directory_tamper_check(self):
        seen_post = []
        orig_td = tempfile.TemporaryDirectory
        def track_td(*a, **kw):
            td = orig_td(*a, **kw)
            if kw.get("prefix") == "workro-merge-post-":
                seen_post.append(Path(td.name).resolve())
            return td

        def tamper_post(_tree_sha, _repo_path, _cfg_dir):
            self.assertEqual(len(seen_post), 1)
            self.assertEqual(stat.S_IMODE(seen_post[0].stat().st_mode), 0o700)
            (seen_post[0] / ".git").mkdir()
            (seen_post[0] / ".git" / "config").write_text("[url \"/evil\"]\n\tinsteadOf = x\n", encoding="utf-8")

        self.suite_hook = tamper_post
        tip = self.tip("docs/tamper.md", "mut-tamper")
        with mock.patch.object(automerge.tempfile, "TemporaryDirectory", side_effect=track_td):
            reason = self.run_merge(tip, "mut-tamper", use_ledger=True, node="n-tamper")
        self.assertEqual(reason, "post-suite directory tampered")
        self.assertFalse(any(c.startswith("gh ") for c in self.calls()))
        self.assertEqual(self.ledger.read_events()[-1]["status"], "stopped")

    def test_mutation_second_diff_on_merged_tree(self):
        # Case A (real git): main already has the exact same change as tip, so merge-base..tip is non-empty & eligible,
        # while main..HEAD after scratch merge is empty -> caught ONLY by the second diff.
        self.git("checkout", "-B", "main", self.base, cwd=self.repo)
        (self.repo / "docs" / "note.md").write_text("identical\n", encoding="utf-8")
        self.git("add", "docs/note.md", cwd=self.repo)
        self.git("commit", "-m", "main-same", cwd=self.repo)
        self.git("push", "origin", "main", cwd=self.repo)
        tip_same = self.tip("docs/note.md", "mut-second-empty", content="identical\n", base_ref=self.base)
        self.assertIn("auto_merge_empty_diff", self.run_merge(tip_same, "mut-second-empty", base=self.base))
        self.assertEqual(self.suite_calls, [])

        # Case B: first diff (merge-base..tip) is eligible, second diff (main..HEAD) emits an ineligible file.
        tip_ok = self.tip("docs/ok2.md", "mut-second-inelig", base_ref=self.base)
        fake_git = self.tools / "second-diff-git"
        fake_git.write_text(
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "if 'diff' in sys.argv and sys.argv[-1] == 'HEAD':\n"
            "    sys.stdout.write(':000000 100644 ' + '0'*40 + ' ' + 'a'*40 + ' A\\x00docs/conftest.py\\x00')\n"
            "    raise SystemExit(0)\n"
            f"raise SystemExit(subprocess.run([{shutil.which('git') or 'git'!r}, *sys.argv[1:]]).returncode)\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o755)
        self.assertEqual(self.run_merge(tip_ok, "mut-second-inelig", base=self.base, git_cmd=str(fake_git)), "auto_merge_not_eligible:extension")
        self.assertEqual(self.suite_calls, [])
        self.assertEqual(self.calls(), [])

    # Ledger recording, multi-repo off isolation, uncaught exception stops, concurrency, races, timeouts, mutations, driver integration.
    def test_ledger_records_all_decisions_and_off_repo_unaffected_by_other_failure(self):
        self.set_policy(other_repos={"other/repo": {"auto_merge": False}})
        stop = Event()
        tip_ok = self.tip("docs/merged.md", "b-merged")
        self.assertIsNone(self.run_merge(tip_ok, "b-merged", stop=stop, use_ledger=True, node="n-merged"))

        tip_code = self.tip("src/app.py", "b-code")
        self.assertEqual(self.run_merge(tip_code, "b-code", stop=None, use_ledger=True, node="n-inelig"), "auto_merge_not_eligible:path")

        cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.base = cur_main
        tip_fail = self.tip("docs/fail.md", "b-fail")
        self.suite_result = ("failed", 1, "FAIL", "suite_failed")
        self.assertEqual(self.run_merge(tip_fail, "b-fail", stop=stop, use_ledger=True, node="n-stopped"), "full suite failed")
        self.assertTrue(stop.is_set())
        self.assertIsNone(self.run_merge(tip_fail, "b-fail", repo="other/repo", stop=stop, use_ledger=True, node="n-off"))

        events = self.ledger.read_events()
        for ev in events:
            self.assertEqual(workro_ledger.validate_event(ev), ev)
        self.assertEqual([(e["node"], e["type"], e["status"], e.get("reason")) for e in events], [
            ("n-merged", "merge", "merged", None),
            ("n-inelig", "merge", "not_eligible", "auto_merge_not_eligible:path"),
            ("n-stopped", "merge", "stopped", "full suite failed"),
            ("n-off", "merge", "off", None),
        ])
        self.assertEqual((events[0]["exit_code"], events[0]["sha"], events[0]["pr_number"]), (0, tip_ok, 42))
        self.assertRegex(events[0]["commit"], r"^[0-9a-f]{40}$")

    def test_malformed_pr_number_keyerror_and_indexerror_caught_as_stops(self):
        tip = self.tip("docs/exc.md", "exc-test")
        for bad_num in ("https://github.com/owner/repo/pull/\u00b2", "https://github.com/other/repo/pull/42", ["bad"], None, 0, True):
            with self.subTest(bad_num=bad_num):
                self.assertIn("invalid PR number", self.run_merge(tip, "exc-test", number=bad_num, use_ledger=True, node="n-pr"))
        self.assertIn("KeyError", self.run_merge(tip, "exc-test", remote_options=lambda tmp: (_ for _ in ()).throw(KeyError("k")), use_ledger=True, node="n-ke"))
        self.assertIn("IndexError", self.run_merge(tip, "exc-test", remote_options=lambda tmp: (_ for _ in ()).throw(IndexError("i")), use_ledger=True, node="n-ie"))
        self.assertIsNone(self.run_merge(tip, "exc-test", number="https://github.com/owner/repo/pull/42"))

    def test_git_and_host_timeouts_report_named_reason_and_release_lock(self):
        tip = self.tip("docs/t2.md", "timeout-git-host")
        real_git = shlex.quote(shutil.which("git") or "git")
        slow_git = self.tools / "slow-git"
        slow_git.write_text(f"#!/bin/sh\nfor arg in \"$@\"; do if [ \"$arg\" = \"fetch\" ]; then sleep 5; fi; done\nexec {real_git} \"$@\"\n", encoding="utf-8")
        slow_git.chmod(0o755)
        orig_git, orig_host = automerge.GIT_TIMEOUT_S, automerge.HOST_TIMEOUT_S
        try:
            automerge.GIT_TIMEOUT_S = 2
            self.assertEqual(self.run_merge(tip, "timeout-git-host", git_cmd=str(slow_git)), "auto_merge_timeout:git_fetch")
            self.assert_locks_free()
            automerge.GIT_TIMEOUT_S, automerge.HOST_TIMEOUT_S = orig_git, 2
            self.assertEqual(self.run_merge(tip, "timeout-git-host", env=dict(self.env, GH_VIEW_SLEEP="5")), "auto_merge_timeout:gh_pr_view")
            self.assert_locks_free()
            reason_merge = self.run_merge(tip, "timeout-git-host", env=dict(self.env, GH_MERGE_SLEEP="5"))
            self.assertIn("auto_merge_timeout:gh_pr_merge", reason_merge)
            self.assertIn("ALERT:", reason_merge)
            self.assert_locks_free()
        finally:
            automerge.GIT_TIMEOUT_S, automerge.HOST_TIMEOUT_S = orig_git, orig_host

    def test_two_tasks_are_serial_and_failure_stops_later_enabled_tasks(self):
        first, second = self.tip("docs/first.md", "first"), self.tip("docs/second.md", "second")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pair: self.run_merge(*pair), [(first, "first"), (second, "second")]))
        self.assertEqual(results, [None, None])
        self.assertEqual([line.split()[0] for line in self.calls()], ["remote_suite", "gh", "gh", "gh", "remote_suite", "gh", "gh", "gh"])
        self.assertIn("docs/first.md", self.calls()[4])
        self.assertIn("docs/second.md", self.calls()[4])
        self.assertNotIn("--auto", " ".join(self.calls()))

        self.log.unlink()
        cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.base = cur_main
        a, b = self.tip("docs/a.md", "fa"), self.tip("docs/b.md", "fb")
        self.suite_result = ("failed", 1, "FAIL", "suite_failed")
        stop = Event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            res2 = list(pool.map(lambda pair: self.run_merge(*pair, stop=stop), [(a, "fa"), (b, "fb")]))
        self.assertTrue(any("full suite failed" in r for r in res2))
        self.assertTrue(any("earlier auto-merge failed" in r for r in res2))
        self.assertEqual(len(self.calls()), 1)

    def test_main_moving_during_suite_before_merge_and_during_merge(self):
        tip = self.tip()
        self.suite_hook = lambda *_a: self.advance_remote_main()
        records = []
        self.assertIn("main moved", self.run_merge(tip, on_ci_complete=records.append))
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(records, [{"run_id": "fixture-ci-run", "tree_sha": self.suite_calls[0]["tree_sha"],
                                    "status": "passed", "started_at": 20, "completed_at": 22,
                                    "head_sha": tip, "pr_number": 42, "repo": "owner/repo"}])

        self.suite_hook = None
        self.log.unlink()
        cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.base = cur_main
        tip2 = self.tip("docs/race1.md", "race1")
        self.assertIn("main moved", self.run_merge(tip2, "race1", env=dict(self.env, MOVE_ON_VIEW="1")))
        self.assertFalse(any("pr merge" in c for c in self.calls()))

        self.log.unlink()
        cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.base = cur_main
        tip3 = self.tip("docs/race2.md", "race2")
        stop = Event()
        reason = self.run_merge(tip3, "race2", env=dict(self.env, MOVE_DURING_MERGE="1"), stop=stop)
        parent = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main^1")
        self.assertIn("auto_merge_untested_base", reason)
        self.assertIn(cur_main, reason)
        self.assertIn(parent, reason)
        self.assertIn("earlier auto-merge failed", self.run_merge(tip3, "race2", stop=stop))

    def test_ci_recording_failure_stops_before_merge(self):
        def fail_record(_run):
            raise OSError("fixture write failed")

        self.assertEqual(self.run_merge(self.tip(), on_ci_complete=fail_record), "auto_merge_ci_recording_failed")
        self.assertEqual([line.split()[0] for line in self.calls()], ["remote_suite"])

    def test_base_ancestor_merge_base_empty_diff_and_merge_refusal(self):
        c1 = self.tip("src/workro/accept.py", "two-step")
        c2 = self.tip("docs/note.md", "two-step", content="second\n", base_ref=c1)
        self.assertIn("not an ancestor of main", self.run_merge(c2, "two-step", base=c1))

        self.git("checkout", "-B", "main", self.base, cwd=self.repo)
        (self.repo / "src" / "workro").mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / "workro" / "accept.py").write_text("# on main\n", encoding="utf-8")
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-m", "main-code", cwd=self.repo)
        self.git("push", "origin", "main", cwd=self.repo)
        self.assertIsNone(self.run_merge(self.tip("docs/ok.md", "doc-branch", base_ref=self.base), "doc-branch", base=self.base))

        main_now = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.assertIsNone(self.run_merge(self.tip("docs/after.md", "on-new-main", base_ref=main_now), "on-new-main", base=self.base))

        # Empty diff cases.
        self.git("checkout", "-B", "empty-same", main_now, cwd=self.repo)
        self.git("push", "-f", "origin", "empty-same", cwd=self.repo)
        self.assertIn("auto_merge_empty_diff", self.run_merge(main_now, "empty-same", base=main_now))

        # Merge refusal keeps --match-head-commit and never --auto.
        cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.base = cur_main
        tip_ref = self.tip("docs/refuse.md", "refuse")
        self.assertIn("head mismatch", self.run_merge(tip_ref, "refuse", env=dict(self.env, GH_EXIT="1")))
        self.assertIn("--match-head-commit " + tip_ref, self.calls()[-1])
        self.assertNotIn("--auto", " ".join(self.calls()))

    def test_off_vs_broken_config_and_driver_exit_codes(self):
        tip = self.tip("docs/m.md", "malformed")
        bad_payloads = [
            '{"repos":{"owner/repo":{"auto_merge":true,"auto_merge":false}}}',
            '{"repos": null}',
            '[]',
            '{"repos": {"owner/repo": null}}',
            '{"repos": {"owner/repo": {"auto_merge": "true"}}}',
            '{"repos": {"owner/repo": {"auto_merge": true, "high_risk_paths": "docs/"}}}',
            '{"repos": {"owner/repo": {"auto_merge": true, "high_risk_paths": ["../escape"]}}}',
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                self.config.write_text(payload, encoding="utf-8")
                self.assertIn("malformed auto-merge policy", self.run_merge(tip, "malformed", use_ledger=True, node="n-bad"))
        self.set_policy(auto_merge=False)
        self.assertIsNone(self.run_merge(tip, "malformed", use_ledger=True, node="n-off"))
        self.assertEqual(self.ledger.read_events()[-1]["status"], "off")

        from tests.test_workro_run import WorkroRunDriverTests, REPO_KEY
        driver = WorkroRunDriverTests(methodName="runTest")
        driver.setUp()
        self.addCleanup(driver.doCleanups)
        (driver.cfg_dir / "accept-policy.json").write_text(json.dumps({"repos": {REPO_KEY: {"auto_merge": False, "verify_commands": ["true"]}}}), encoding="utf-8")
        ok = driver._run_driver()
        self.assertEqual(ok.returncode, 0, msg=ok.stderr)
        ev_ok = workro_ledger.Ledger(str(driver.state_dir)).read_events()
        self.assertEqual((ev_ok[-1]["type"], ev_ok[-1]["status"]), ("merge", "off"))

        driver2 = WorkroRunDriverTests(methodName="runTest")
        driver2.setUp()
        self.addCleanup(driver2.doCleanups)
        (driver2.cfg_dir / "accept-policy.json").write_text(json.dumps({"repos": {REPO_KEY: {"auto_merge": "yes", "verify_commands": ["true"]}}}), encoding="utf-8")
        bad = driver2._run_driver()
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("malformed auto-merge policy", bad.stderr)

    def test_other_mutation_survivors(self):
        t1 = self.tip("docs/a.md", "mut-tip")
        self.tip("docs/b.md", "mut-tip", base_ref=t1)
        self.assertIn("differs from fetched tip", self.run_merge(t1, "mut-tip"))

        real_git = shlex.quote(shutil.which("git") or "git")
        noop_git = self.tools / "noop-merge-git"
        noop_git.write_text(f"#!/bin/sh\nfor arg in \"$@\"; do if [ \"$arg\" = \"merge\" ]; then exit 0; fi; done\nexec {real_git} \"$@\"\n", encoding="utf-8")
        noop_git.chmod(0o755)
        self.assertIn("reviewed tip missing from temporary merge", self.run_merge(self.tip("docs/anc.md", "mut-anc"), "mut-anc", git_cmd=str(noop_git)))

        self.git("checkout", "-B", "main", self.base, cwd=self.repo)
        body = "".join(f"line {i} unique rename probe content\n" for i in range(40))
        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src" / "code.py").write_text(body, encoding="utf-8")
        (self.repo / "docs" / "orig.md").write_text(body, encoding="utf-8")
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-m", "seed", cwd=self.repo)
        self.base = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "origin", "main", cwd=self.repo)

        self.git("checkout", "-B", "ren-code", self.base, cwd=self.repo)
        self.git("mv", "src/code.py", "docs/disguised.md", cwd=self.repo)
        self.git("commit", "-m", "rename code", cwd=self.repo)
        tip_rc = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-f", "origin", "ren-code", cwd=self.repo)
        self.assertEqual(self.run_merge(tip_rc, "ren-code"), "auto_merge_not_eligible:path")

        self.git("checkout", "-B", "ren-doc", self.base, cwd=self.repo)
        self.git("mv", "docs/orig.md", "docs/moved.md", cwd=self.repo)
        self.git("commit", "-m", "rename doc", cwd=self.repo)
        tip_rd = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "-f", "origin", "ren-doc", cwd=self.repo)
        self.assertIsNone(self.run_merge(tip_rd, "ren-doc"))

        cur_main = self.git("--git-dir", str(self.remote), "rev-parse", "refs/heads/main")
        self.git("fetch", "origin", "main", cwd=self.repo)
        self.base = cur_main
        tip_m = self.tip("docs/m2.md", "mut-misc")
        self.assertEqual(self.run_merge(tip_m, "mut-misc", risk="high"), "auto_merge_not_eligible:declared_risk")
        self.assertIn("base branch", self.run_merge(tip_m, "mut-misc", base_branch="develop"))
        self.assertIn("PR is not open against main", self.run_merge(tip_m, "mut-misc", env=dict(self.env, GH_STATE="CLOSED")))
        self.assertIn("PR is not open against main", self.run_merge(tip_m, "mut-misc", env=dict(self.env, GH_BASE_REF="release")))

        self.git("checkout", "-B", "main", self.base, cwd=self.repo)
        (self.repo / "docs" / "main_only.md").write_text("m\n", encoding="utf-8")
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-m", "main-only", cwd=self.repo)
        b_other = self.git("rev-parse", "HEAD", cwd=self.repo)
        self.git("push", "origin", "main", cwd=self.repo)
        self.assertIn("not an ancestor of tip", self.run_merge(tip_m, "mut-misc", base=b_other))

    def test_local_rework_restores_original_base_in_driver(self):
        from tests.test_workro_run import WorkroRunDriverTests, REPO_KEY
        driver = WorkroRunDriverTests(methodName="runTest")
        driver.setUp()
        self.addCleanup(driver.doCleanups)
        tip1, tip2 = "1" * 40, "2" * 40
        rework_workro = f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.path.insert(0, {str(REPO_ROOT / "src")!r})
from workro import exec_local

argv = sys.argv[1:]
sd = argv[argv.index("--state-dir") + 1]
args = argv[argv.index("--state-dir") + 2:]
cmd = args[0]
with Path({str(driver.workro_log)!r}).open("a", encoding="utf-8") as fh: fh.write(json.dumps(args) + "\\n")
dbp = Path(sd) / "stub-db.json"
db = json.loads(dbp.read_text(encoding="utf-8")) if dbp.exists() else {{"handovers": {{}}, "planned": [], "attempts": {{}}, "routed": {{}}}}
def save(): dbp.parent.mkdir(parents=True, exist_ok=True); dbp.write_text(json.dumps(db), encoding="utf-8")
def append(ev):
    lp = Path(sd) / "ledger.jsonl"; lp.parent.mkdir(parents=True, exist_ok=True)
    with lp.open("a", encoding="utf-8") as fh: fh.write(json.dumps(ev) + "\\n")
if cmd == "intake-handover":
    doc = json.loads(Path(args[1]).read_text(encoding="utf-8")); db["handovers"][doc["item_ref"]] = doc; save()
    print(json.dumps({{"accepted": True, "handover_id": doc["item_ref"]}}))
elif cmd == "plan":
    db["planned"].append(args[1]); save(); print(json.dumps({{"accepted": True, "nodes": [args[1]]}}))
elif cmd == "next":
    nid = os.environ.get("WORKRO_NEXT_NODE") or db["planned"].pop(0)
    if nid in db["planned"]: db["planned"].remove(nid)
    att = db["attempts"].get(nid, 0) + 1; db["attempts"][nid] = att; save()
    print(json.dumps({{"claimable": True, "node": nid, "attempt": att, "fence": att}}))
elif cmd == "route":
    nid = args[1]; ho = db["handovers"][nid]
    fam = "anthropic" if ho["kind"] == "review" else "openai"
    db["routed"][nid] = {{"placement": "local", "family": fam}}; save()
    print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": fam, "agent": "agy", "model": "m1", "lane_id": "l1"}}}}))
elif cmd == "dispatch":
    nid = args[1]; ho = db["handovers"][nid]; att = db["attempts"][nid]
    base_override = args[args.index("--base-sha") + 1] if "--base-sha" in args else ho["base_sha"]
    is_rev, did = ho["kind"] == "review", f"ctx_{{nid}}_{{att}}"
    wt = {str(driver.review_wt)!r} if is_rev else {str(driver.writer_wt)!r}
    append({{"type": "claim", "node": nid, "attempt": att, "fence": att, "status": "claimed"}})
    append({{"type": "submit", "node": nid, "attempt": att, "fence": att, "status": "submitted", "state": "submitted", "placement": "local", "worktree_path": wt, "sha": base_override, "family": db["routed"][nid]["family"], "risk": ho["risk_tier"], "sample_ref": did}})
    orca_cfg = json.loads(Path({str(driver.orca_state)!r}).read_text(encoding="utf-8"))
    orca_cfg["tasks"][did] = f"task_{{nid}}_{{att}}"
    if is_rev:
        vp = exec_local.verdict_path_for(sd, nid, nid, att); Path(vp).parent.mkdir(parents=True, exist_ok=True)
        tip, dec = ({tip1!r}, "reject: fix formatting") if nid.endswith("-rev") else ({tip2!r}, "approve")
        Path(vp).write_text(json.dumps({{"repo": ho["repo"], "base": ho["base_sha"], "tip": tip, "diff_sha256": "c" * 64, "verdict": dec}}), encoding="utf-8")
        orca_cfg["inbox_payloads"][did] = {{"taskId": f"task_{{nid}}_{{att}}", "dispatchId": did, "outcome": "succeeded", "reportPath": vp}}
    else:
        orca_cfg["inbox_payloads"][did] = {{"taskId": f"task_{{nid}}_{{att}}", "dispatchId": did, "outcome": "succeeded", "filesModified": ["note.txt"]}}
    Path({str(driver.orca_state)!r}).write_text(json.dumps(orca_cfg), encoding="utf-8")
    print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": wt}}))
elif cmd == "report":
    nid = args[1]; ho = db["handovers"][nid]; att = db["attempts"][nid]; did = f"ctx_{{nid}}_{{att}}"
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    sub_sha = {tip1!r} if (ho["kind"] == "implement" and att == 2) else ho["base_sha"]
    ev = {{"type": "receipt", "node": nid, "attempt": att, "fence": att, "status": "completed", "sample_ref": did, "sha": sub_sha, "family": db["routed"][nid]["family"], "exit_code": 0}}
    if ho["kind"] == "implement": ev["commit"] = {tip1!r} if att == 1 else {tip2!r}
    else:
        rel_rp = f"reports/{{nid}}/attempt-{{att}}.json"; dest = Path(sd) / rel_rp
        dest.parent.mkdir(parents=True, exist_ok=True); dest.write_bytes(Path(rep["reportPath"]).read_bytes()); ev["report_path"] = rel_rp
    append(ev); print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "accept": print(json.dumps({{"accepted": True, "ok": True, "node": args[1]}}))
elif cmd == "open-pr": print(json.dumps({{"opened": True, "ok": True, "node": args[1], "branch": "workro/" + args[1], "pr_url": "https://github.com/{REPO_KEY}/pull/7"}}))
'''
        sibling_workro = driver.driver.parent / "workro"  # the isolated checkout's own CLI, not a PATH entry
        sibling_workro.write_text(rework_workro, encoding="utf-8")
        sibling_workro.chmod(0o755)
        (driver.cfg_dir / "accept-policy.json").write_text(json.dumps({"repos": {REPO_KEY: {"auto_merge": False, "verify_commands": ["true"]}}}), encoding="utf-8")
        res = driver._run_driver()
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        db = json.loads((driver.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertEqual(db["handovers"]["t1-rev-attempt-2"]["base_sha"], driver.base_sha)
        self.assertIn(["accept", "t1-impl", "--base-sha", driver.base_sha], driver._read_log(driver.workro_log))

    def test_driver_stops_after_pr_if_identity_is_missing(self):
        from tests.test_workro_run import WorkroRunDriverTests, REPO_KEY
        driver = WorkroRunDriverTests(methodName="runTest")
        driver.setUp()
        self.addCleanup(driver.doCleanups)
        (driver.cfg_dir / "accept-policy.json").write_text(json.dumps({"repos": {REPO_KEY: {"auto_merge": True}}}), encoding="utf-8")
        result = driver._run_driver()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid PR number", result.stderr)
        self.assertIn("open-pr", [call[0] for call in driver._read_log(driver.workro_log)])
