import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
REPO = "example-org/demo"
GH = '''#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as log:
    print(json.dumps(args), file=log)
actor = {"type": os.getenv("MERGER_TYPE", "User"), "login": "operator"}
reviewer = {"type": os.getenv("TYPE", "User"), "login": os.getenv("LOGIN", "reviewer")}
merged = os.getenv("MERGED") == "yes"
pr = {"number": 7, "head": {"sha": "a" * 40}, "base": {"ref": "main",
      "repo": {"full_name": os.environ["REPO"]}}, "merged": merged,
      "state": "closed" if merged else "open", "merged_at": "2026-01-01" if merged else None,
      "merge_commit_sha": os.environ["TARGET"], "merged_by": actor, "changed_files": 1}
if args[:2] == ["pr", "merge"]:
    sys.exit(0)
assert args[0] == "api" and args[2:] == ["--hostname", "github.com"]
endpoint = args[1]
if endpoint == "user":
    print(json.dumps(actor))
else:
    assert endpoint.startswith("repos/" + os.environ["REPO"] + "/")
    if endpoint.endswith("/pulls/7"):
        print(json.dumps(pr))
    elif endpoint.startswith("repos/" + os.environ["REPO"] + "/pulls/7/files?"):
        print(json.dumps([{"filename": "bin/sample", "status": "modified"}]))
    elif endpoint.endswith("/pulls"):
        print(json.dumps([pr]))
    elif endpoint.endswith("/statuses?per_page=100") and os.getenv("STATUSES"):
        print(os.environ["STATUSES"])
    elif endpoint.endswith("/" + "a" * 40 + "/statuses?per_page=100"):
        print(json.dumps([{"context": "88/review", "creator": reviewer, "state": state}
                          for state in [os.getenv("STATE", "success"), "success"]]))
    else:
        sys.exit(1)
'''


class DeployGateTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.src = self.root / "source"
        self.dest = self.root / "deployment"
        self.dest.mkdir(mode=0o700)
        self.src.mkdir()
        self.calls = self.root / "calls"
        self.calls.touch()
        self.env = dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                        HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", REPO=REPO,
                        CALLS=str(self.calls), DEST_ROOT=str(self.dest),
                        WORKRO_CONFIG_DIR=str(self.root), MERGED="yes")
        (self.root / "deploy.json").write_text(json.dumps({"repo": REPO}))
        gh = self.root / "gh"
        gh.write_text(GH)
        gh.chmod(0o700)
        wrapper = self.root / "git"
        wrapper.write_text('''#!/usr/bin/env bash
set -eu
if [[ $1 == -C && $3 == fetch ]]; then
  set -- -C "$2" fetch -q --no-tags . refs/heads/main
fi
exec "$REAL_GIT" "$@"
''')
        wrapper.chmod(0o700)
        self.env["REAL_GIT"] = shutil.which("git")
        for folder in ("bin", "catalog", "config", "skills", "src", "vendor"):
            (self.src / folder).mkdir()
            (self.src / folder / "sample").write_text("one")
        for name in ("deploy-main.sh", "drift-check.sh", "lib/deploy-gate.sh", "lib/deploy_gate.py"):
            path = self.src / "scripts" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / "scripts" / name, path)
        library = self.src / "scripts/lib/deploy_gate.py"
        text = library.read_text()
        start = text.index("PRODUCTION_GH_PATHS =")
        end = text.index("SHA_RE =", start)
        library.write_text(text[:start] + f"PRODUCTION_GH_PATHS = ({str(gh)!r},)\n" + text[end:])
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://github.com/" + REPO + ".git")
        self.commit()

    def git(self, *args):
        return subprocess.check_output([self.env["REAL_GIT"], "-C", self.src, *args],
                                       env=self.env, text=True).strip()

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture.invalid", "commit", "-qm", "fixture")
        self.env["TARGET"] = self.git("rev-parse", "HEAD")

    def deploy(self, *args, expected=0):
        entry = self.dest / "scripts/deploy-main.sh"
        if not entry.exists():
            entry = ROOT / "scripts/deploy-main.sh"
        result = subprocess.run(["bash", entry, *args, self.src], env=self.env,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def install(self):
        self.deploy("--install-gate", self.env["TARGET"])
        state = self.dest / "state/deploy-main"
        state.mkdir(parents=True)
        self.actors = state / "trusted-actors"
        self.actors.write_text("operator\nreviewer\n")
        self.actors.chmod(0o600)
        self.cursor = state / "last-deployed"

    def test_refuse_invalid_arguments_and_untrusted_bootstrap(self):
        for args in [("--merge-pr", "7"), ("--match-head-commit", SHA),
                     ("--merge-pr", "7", "--match-head-commit", "abcd"),
                     ("--repo", "../demo"), ("--repo", "another/team"),
                     ("--install-gate", SHA), ("--allow-ancestor",), ()]:
            with self.subTest(args=args):
                self.deploy(*args, expected=3)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertEqual(self.calls.read_text(), "")
        self.install()
        self.deploy("--install-gate", self.env["TARGET"], expected=3)

    def test_merge_pins_reviewed_head_and_explicit_repo(self):
        self.install()
        self.env["MERGED"] = "no"
        (self.root / "deploy.json").unlink()
        args = ("--repo", REPO, "--merge-pr", "7", "--match-head-commit")
        self.deploy(*args, "b" * 40, expected=3)
        for key, value in [("LOGIN", "unknown"), ("TYPE", "Bot"), ("STATE", "failure")]:
            self.env[key] = value
            self.deploy(*args, SHA, expected=3)
            del self.env[key]
        self.deploy(*args, SHA)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual([call for call in calls if call[0] == "pr"], [
            ["pr", "merge", "7", "--squash", "--match-head-commit", SHA, "--repo", "github.com/" + REPO]])
        self.assertFalse(self.cursor.exists())

    def test_installed_gate_and_private_allowlist_required(self):
        self.install()
        self.actors.chmod(0o644)
        self.deploy(expected=3)
        self.actors.chmod(0o600)
        gate = self.dest / "scripts/lib/deploy-gate.sh"
        gate.unlink()
        gate.symlink_to(self.src / "scripts/lib/deploy-gate.sh")
        self.deploy(expected=3)
        self.assertFalse(self.cursor.exists())
        self.assertEqual(self.calls.read_text(), "")

    def test_repository_binding_and_first_parent_history(self):
        self.install()
        self.git("remote", "set-url", "origin", "https://github.com/another/team")
        self.deploy("--repo", "another/team", expected=3)
        self.assertEqual(self.calls.read_text(), "")
        self.git("remote", "set-url", "origin", "https://github.com/" + REPO)
        self.env["MERGER_TYPE"] = "Bot"
        self.deploy(expected=3)
        self.assertFalse(self.cursor.exists())
        del self.env["MERGER_TYPE"]
        self.deploy()
        first = self.env["TARGET"]
        (self.src / "scripts/lib/deploy-gate.sh").write_text("exit 0\n")
        self.commit()
        intermediate = self.env["TARGET"]
        (self.src / "bin/sample").write_text("changed")
        self.commit()
        self.deploy(expected=3)
        self.assertIn(f"/commits/{intermediate}/pulls", self.calls.read_text())
        self.assertEqual(self.cursor.read_text().strip(), first)
        self.assertEqual((self.dest / "release/bin/sample").read_text(), "one")

    def test_deploy_drift_and_rollback(self):
        self.install()
        first = self.env["TARGET"]
        result = self.deploy()
        self.assertIn("deploy-main: drift rc=0", result.stdout)
        self.assertEqual(self.cursor.read_text().strip(), first)
        self.assertEqual(self.cursor.stat().st_mode & 0o777, 0o600)
        check = ["bash", self.dest / "scripts/drift-check.sh"]
        env = dict(self.env, SRC_ROOT=str(self.src))
        self.assertEqual(subprocess.call(check + ["--apply"], env=env), 3)
        sample = self.dest / "release/bin/sample"
        sample.write_text("two")
        self.assertEqual(subprocess.call(check, env=env), 1)
        sample.write_text("one")
        sample.chmod(0o755)
        self.assertEqual(subprocess.call(check, env=env), 1)
        sample.chmod(0o644)
        extra = self.dest / "release/extra"
        extra.touch()
        self.assertEqual(subprocess.call(check, env=env), 1)
        extra.unlink()
        (self.src / "bin/sample").write_text("new")
        self.commit()
        checker = self.dest / "scripts/drift-check.sh"
        original = checker.read_text()
        checker.write_text('if [ "$#" = 0 ]; then exit 1; fi\n' + original)
        self.deploy(expected=1)
        self.assertEqual(self.cursor.read_text().strip(), first)
        self.assertEqual(sample.read_text(), "one")
        checker.write_text(original)
        self.deploy()
        self.assertEqual(sample.read_text(), "new")
        self.assertEqual(self.cursor.read_text().strip(), self.env["TARGET"])
        self.assertIn("drift=0", subprocess.check_output(check, env=env, text=True))

    def configure(self, **extra):
        (self.root / "deploy.json").write_text(json.dumps(dict(repo=REPO, **extra)))

    def statuses(self, *entries):
        """entries: (context, state, login, type) 按 GitHub 倒序（首条最新）。"""
        self.env["STATUSES"] = json.dumps([
            {"context": c, "state": st, "creator": {"login": lg, "type": tp}}
            for c, st, lg, tp in entries])

    def test_configured_review_context_publish(self):
        self.install()
        self.configure(review_contexts=["workro/review"])
        ok = ("workro/review", "success", "reviewer", "User")
        refusals = {
            "missing": [("88/review", "success", "reviewer", "User")],
            "latest_failure": [("workro/review", "failure", "reviewer", "User"), ok],
            "latest_pending": [("workro/review", "pending", "reviewer", "User"), ok],
            "untrusted": [("workro/review", "success", "stranger", "User")],
            "bot_type": [("workro/review", "success", "reviewer", "Bot")],
            "bot_login": [("workro/review", "success", "reviewer[bot]", "User")],
            "org_type": [("workro/review", "success", "reviewer", "Organization")],
            "case": [("Workro/Review", "success", "reviewer", "User")],
            "leading_space": [(" workro/review", "success", "reviewer", "User")],
            "trailing_space": [("workro/review ", "success", "reviewer", "User")],
            "trailing_newline": [("workro/review\n", "success", "reviewer", "User")],
        }
        for name, entries in refusals.items():
            with self.subTest(name=name):
                self.statuses(*entries)
                self.deploy(expected=3)
                self.assertFalse(self.cursor.exists())
        self.statuses(("workro/review", "success", "reviewer", "User"),
                      ("workro/review", "failure", "stranger", "Bot"))
        self.deploy()
        self.assertEqual(self.cursor.read_text().strip(), self.env["TARGET"])
        self.assertIn("/statuses?per_page=100", self.calls.read_text())

    def test_configured_review_context_merge(self):
        self.install()
        self.env["MERGED"] = "no"
        self.configure(review_contexts=["workro/review"])
        args = ("--merge-pr", "7", "--match-head-commit", SHA)
        self.deploy(*args, expected=3)  # 默认 fake 仅提供 88/review
        self.statuses(("workro/review", "success", "stranger", "User"))
        self.deploy(*args, expected=3)
        self.statuses(("workro/review", "success", "reviewer", "User"))
        self.deploy(*args)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(len([call for call in calls if call[0] == "pr"]), 1)

    def test_absent_key_still_requires_88_review(self):
        self.install()
        self.statuses(("workro/review", "success", "reviewer", "User"))
        self.deploy(expected=3)
        self.assertFalse(self.cursor.exists())
        self.statuses(("88/review", "failure", "reviewer", "User"),
                      ("88/review", "success", "reviewer", "User"))
        self.deploy(expected=3)
        self.statuses(("88/review", "success", "reviewer", "User"))
        self.deploy()
        self.assertEqual(self.cursor.read_text().strip(), self.env["TARGET"])

    def test_malformed_config_refuses_before_gate(self):
        self.install()
        path = self.root / "deploy.json"
        bad = ["{not json", json.dumps([REPO]), "",
               json.dumps({"repo": REPO, "review_contexts": []}),
               json.dumps({"repo": REPO, "review_contexts": "workro/review"}),
               json.dumps({"repo": REPO, "review_contexts": None}),
               json.dumps({"repo": REPO, "review_contexts": [1]}),
               json.dumps({"repo": REPO, "review_contexts": [""]}),
               json.dumps({"repo": REPO, "review_contexts": [" workro/review"]}),
               json.dumps({"repo": REPO, "review_contexts": ["workro/review\n"]}),
               json.dumps({"repo": REPO, "review_contexts": ["workro/review", "workro/review"]}),
               json.dumps({"repo": REPO, "review_contexts": [["workro/review"]]})]
        self.statuses(("workro/review", "success", "reviewer", "User"),
                      ("88/review", "success", "reviewer", "User"))
        for text in bad:
            with self.subTest(config=text):
                path.write_text(text)
                self.deploy(expected=3)
                self.deploy("--repo", REPO, expected=3)
                self.deploy("--repo", REPO, "--merge-pr", "7", "--match-head-commit", SHA, expected=3)
        self.assertEqual(self.calls.read_text(), "")
        self.assertFalse(self.cursor.exists())
        self.configure(review_contexts=["workro/review"])
        path.chmod(0)
        if not os.access(path, os.R_OK):  # root 可绕过文件权限，此时跳过不可读场景
            self.deploy("--repo", REPO, expected=3)
            self.assertEqual(self.calls.read_text(), "")
        bad_link = self.root / "deploy.json"
        bad_link.unlink()
        bad_link.symlink_to(self.root / "missing.json")
        self.deploy("--repo", REPO, expected=3)
        self.assertEqual(self.calls.read_text(), "")

    def test_uninspectable_config_refuses_instead_of_default(self):
        """deploy.json 无法检查（ENOTDIR/ELOOP/EACCES）不得被当作缺失而回退到 88/review。"""
        self.install()
        self.statuses(("88/review", "success", "reviewer", "User"))
        merge = ("--repo", REPO, "--merge-pr", "7", "--match-head-commit", SHA)
        not_a_dir = self.root / "config-file"
        not_a_dir.write_text(json.dumps({"repo": REPO, "review_contexts": ["workro/review"]}))
        loop = self.root / "config-loop"
        loop.symlink_to(loop)
        cases = [("enotdir", not_a_dir), ("eloop", loop)]
        locked = self.root / "config-locked"
        locked.mkdir()
        (locked / "deploy.json").write_text(
            json.dumps({"repo": REPO, "review_contexts": ["workro/review"]}))
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        if not os.access(locked / "deploy.json", os.R_OK):  # root 可绕过目录权限
            cases.append(("eacces", locked))
        for name, config_dir in cases:
            with self.subTest(name=name):
                self.env["WORKRO_CONFIG_DIR"] = str(config_dir)
                self.deploy("--repo", REPO, expected=3)
                self.env["MERGED"] = "no"
                self.deploy(*merge, expected=3)
                self.env["MERGED"] = "yes"
                self.assertEqual(self.calls.read_text(), "")
                self.assertFalse(self.cursor.exists())
        self.env["WORKRO_CONFIG_DIR"] = str(self.root / "no-such-config")
        self.deploy("--repo", REPO)
        self.assertEqual(self.cursor.read_text().strip(), self.env["TARGET"])

    def test_dash_prefixed_context_forwarded_intact(self):
        self.install()
        self.configure(review_contexts=["-review"])
        self.statuses(("88/review", "success", "reviewer", "User"))
        self.deploy(expected=3)
        self.env["MERGED"] = "no"
        args = ("--merge-pr", "7", "--match-head-commit", SHA)
        self.deploy(*args, expected=3)
        self.statuses(("-review", "success", "reviewer", "User"))
        self.deploy(*args)
        self.env["MERGED"] = "yes"
        self.deploy()
        self.assertEqual(self.cursor.read_text().strip(), self.env["TARGET"])
        self.configure(review_contexts=["--dest-root", "-review"])
        self.statuses(("--dest-root", "failure", "reviewer", "User"),
                      ("-review", "success", "stranger", "User"))
        self.env["MERGED"] = "no"
        self.deploy(*args, expected=3)
        self.statuses(("--dest-root", "success", "reviewer", "User"))
        self.deploy(*args, expected=3)
        self.statuses(("--dest-root", "success", "reviewer", "User"),
                      ("-review", "success", "reviewer", "User"))
        self.deploy(*args)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(len([call for call in calls if call[0] == "pr"]), 2)

    def test_installed_gate_rejects_invalid_context_arguments(self):
        self.install()
        gate = self.dest / "scripts/lib/deploy_gate.py"
        base = ["python3", "-I", "-B", str(gate), "verify", "--repo", REPO, "--repo-dir",
                str(self.src), "--target", self.env["TARGET"], "--dest-root", str(self.dest)]
        for extra in (["--review-context", ""], ["--review-context", " workro/review"],
                      ["--review-context", "a", "--review-context", "a"],
                      ["--review-context", "workro/review\t"]):
            with self.subTest(extra=extra):
                result = subprocess.run(base + extra, env=self.env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.calls.read_text(), "")

    def test_multiple_contexts_any_one_trusted_success(self):
        self.install()
        self.configure(review_contexts=["88/review", "workro/review"])
        refusals = {
            "none": [("other/review", "success", "reviewer", "User")],
            "both_failed": [("workro/review", "failure", "reviewer", "User"),
                            ("88/review", "error", "reviewer", "User"),
                            ("workro/review", "success", "reviewer", "User")],
            "untrusted_and_bot": [("workro/review", "success", "stranger", "User"),
                                  ("88/review", "success", "reviewer", "Bot")],
            "only_one_satisfied": [("88/review", "failure", "reviewer", "User"),
                                   ("workro/review", "success", "reviewer", "User")],
            "one_missing": [("88/review", "success", "reviewer", "User")],
        }
        for name, entries in refusals.items():
            with self.subTest(name=name):
                self.statuses(*entries)
                self.deploy(expected=3)
                self.assertFalse(self.cursor.exists())
        self.statuses(("88/review", "success", "reviewer", "User"),
                      ("workro/review", "success", "reviewer", "User"))
        self.deploy()
        self.assertEqual(self.cursor.read_text().strip(), self.env["TARGET"])


if __name__ == "__main__":
    unittest.main()
