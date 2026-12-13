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
      "merge_commit_sha": os.environ["TARGET"], "merged_by": actor}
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
    elif endpoint.endswith("/pulls"):
        print(json.dumps([pr]))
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


if __name__ == "__main__":
    unittest.main()
