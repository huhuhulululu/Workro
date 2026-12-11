"""Regression tests for vendored Claude cloud dispatch, precheck, and subscription guard."""

import json
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_vendor_legacy_smoke import _assert_vendor_manifest_valid


REPO = Path(__file__).resolve().parents[1]
VENDOR = REPO / "vendor" / "legacy"
CLOUD = VENDOR / "scripts" / "cloud"
LIB = VENDOR / "scripts" / "lib"
DISPATCH = CLOUD / "dispatch.sh"
PRECHECK = CLOUD / "precheck.sh"
GUARD = LIB / "guard-claude-subscription.sh"
SOURCE_COMMIT = "20d0b3614d803a08c4439eebb516e8ae8371b4e7"
SHARDS = {
    DISPATCH: VENDOR / "manifest.d" / "scripts__cloud__dispatch.sh.md",
    PRECHECK: VENDOR / "manifest.d" / "scripts__cloud__precheck.sh.md",
    GUARD: VENDOR / "manifest.d" / "scripts__lib__guard-claude-subscription.sh.md",
}
_MIN_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
_HOME_PATH = re.compile(r"/(?:Users|home)/[^/\s\x00\"'<>]+/?")
_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+[A-Za-z]{2,}"
)


class ClaudeCloudExtractTests(unittest.TestCase):
    def test_bash_n_each_script(self):
        for path in (DISPATCH, PRECHECK, GUARD):
            proc = subprocess.run(
                ["/bin/bash", "-n", str(path)],
                capture_output=True,
                text=True,
                env=_MIN_ENV,
            )
            self.assertEqual(proc.returncode, 0, f"{path.name}: {proc.stderr}")

    def test_guard_refuses_when_api_key_set(self):
        env = dict(_MIN_ENV)
        env["ANTHROPIC_API_KEY"] = "dummy"
        proc = subprocess.run(
            ["/bin/bash", "-c", '. "$1"; guard_claude_subscription', "guard", str(GUARD)],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(proc.stderr.startswith("LEGION-GUARD-REJECT:claude-subscription\n"))
        self.assertIn("ANTHROPIC_API_KEY", proc.stderr)
        self.assertNotIn("dummy", proc.stderr)
        self.assertNotIn("dummy", proc.stdout)

    def test_guard_xtrace_hides_both_secret_values(self):
        key = "synth-api-key-value"
        token = "synth-auth-token-value"
        env = dict(_MIN_ENV)
        env["ANTHROPIC_API_KEY"] = key
        env["ANTHROPIC_AUTH_TOKEN"] = token
        proc = subprocess.run(
            ["/bin/bash", "-x", "-c", '. "$1"; guard_claude_subscription', "guard", str(GUARD)],
            capture_output=True,
            text=True,
            env=env,
        )
        combined = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn(key, combined)
        self.assertNotIn(token, combined)
        self.assertIn("LEGION-GUARD-REJECT:claude-subscription", proc.stderr)
        self.assertIn("ANTHROPIC_API_KEY", proc.stderr)
        self.assertIn("ANTHROPIC_AUTH_TOKEN", proc.stderr)

    def test_guard_allows_empty_metered_vars(self):
        env = dict(_MIN_ENV)
        env["ANTHROPIC_API_KEY"] = ""
        env["ANTHROPIC_AUTH_TOKEN"] = ""
        proc = subprocess.run(
            ["/bin/bash", "-c", '. "$1"; guard_claude_subscription', "guard", str(GUARD)],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr, "")

    def test_guard_allows_without_metered_vars(self):
        proc = subprocess.run(
            ["/bin/bash", "-c", '. "$1"; guard_claude_subscription', "guard", str(GUARD)],
            capture_output=True,
            text=True,
            env=dict(_MIN_ENV),
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(proc.stdout, "")

    def test_relative_script_refs_resolve_inside_vendor(self):
        vendor = VENDOR.resolve()
        cloud = CLOUD.resolve()
        vendored = (
            cloud / "agy-dispatch.sh",
            cloud / "cursor-dispatch.sh",
            (LIB / "egress-gate.sh").resolve(),
            (LIB / "with-timeout.sh").resolve(),
        )
        for path in vendored:
            self.assertTrue(path.is_file(), path)
            self.assertTrue(path.resolve().is_relative_to(vendor))
        dispatch = DISPATCH.read_text(encoding="utf-8")
        precheck = PRECHECK.read_text(encoding="utf-8")
        guard = GUARD.read_text(encoding="utf-8")
        self.assertIn('os.path.join(here, "../lib/egress-gate.sh")', dispatch)
        self.assertIn("os.path.join(here, dsh_name)", dispatch)
        self.assertIn('env.get("DISPATCH_POLICY_REQUIRED", "")', dispatch)
        self.assertIn('"${HERE}/../lib"', precheck)
        self.assertIn("${ROOT_LIB}/with-timeout.sh", precheck)
        check_spec = (cloud / "../../bots/profiles/88/skills/88-dispatch-template/check-spec.sh").resolve()
        self.assertTrue(check_spec.is_relative_to(vendor))
        for label, text in (("dispatch", dispatch), ("precheck", precheck), ("guard", guard)):
            self.assertIsNone(_HOME_PATH.search(text), label)
            self.assertIsNone(_EMAIL.search(text), label)

    def test_dispatch_usage_exits_before_claude(self):
        proc = subprocess.run(
            ["/bin/bash", str(DISPATCH)],
            capture_output=True,
            text=True,
            env=dict(_MIN_ENV),
        )
        self.assertEqual(proc.returncode, 64)
        self.assertIn("用法: dispatch.sh", proc.stderr)
        self.assertNotIn("claude --cloud", proc.stderr + proc.stdout)

    def test_manifest_shards_valid(self):
        _assert_vendor_manifest_valid(REPO)
        for script, shard in SHARDS.items():
            text = shard.read_text(encoding="utf-8")
            rel = f"vendor/legacy/{script.relative_to(VENDOR).as_posix()}"
            self.assertTrue(text.startswith(f"# `{rel}`\n"), shard.name)
            self.assertIn(f"来源提交：`{SOURCE_COMMIT}`", text)
            self.assertIn("来源路径：", text)

    def test_claude_cloud_argv_order_and_child_env(self):
        sample = "argv order fixture"
        cases = (
            ("default", None),
            ("sonnet", "sonnet"),
            ("claude-sonnet-4-6", None),
        )
        for model, alias in cases:
            with self.subTest(model=model):
                proc, record = _run_claude_dispatch(model=model, sample=sample)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                argv = record["argv"]
                self.assertGreaterEqual(len(argv), 3, argv)
                self.assertTrue(argv[0].endswith("/claude"), argv)
                self.assertEqual(argv[1], "--cloud", argv)
                cloud_at = argv.index("--cloud")
                self.assertGreater(len(argv), cloud_at + 1, argv)
                self.assertFalse(argv[cloud_at + 1].startswith("-"), argv)
                prompt = argv[2]
                self.assertTrue(prompt.startswith("真实样本："), prompt)
                self.assertIn(sample, prompt)
                self.assertIn("example/fixture", prompt)
                if alias is None:
                    self.assertNotIn("--model", argv)
                    self.assertEqual(argv[3:], [])
                else:
                    self.assertEqual(argv[3:], ["--model", alias])
                child = record["env"]
                self.assertEqual(child.get("DISPATCH_SENTINEL"), "present")
                for key in child:
                    self.assertNotEqual(key, "CLAUDECODE")
                    self.assertNotEqual(key, "CLAUDE_CONFIG_DIR")
                    self.assertFalse(key.startswith("CLAUDE_CODE_"), key)
                    self.assertFalse(key.startswith("ANTHROPIC_"), key)
                receipt = json.loads(proc.stdout)
                self.assertEqual(receipt["lane"], "claude-cloud")
                self.assertEqual(receipt["dispatch_id"], "sessfixture01")

    def test_claude_cloud_timeout_keeps_log(self):
        proc, _record = _run_claude_dispatch(
            model="default",
            sample="timeout fixture",
            extra_env={
                "CLAUDE_FAKE_MODE": "hang",
                "DISPATCH_CLAUDE_TIMEOUT_SEC": "1",
            },
        )
        self.assertEqual(proc.returncode, 124, proc.stderr + proc.stdout)
        self.assertIn("dispatch: claude log:", proc.stderr)
        self.assertTrue(getattr(proc, "kept_log_exists", False), proc.stderr)
        self.assertIn("超时", proc.stderr)

    def test_fake_claude_rejects_missing_or_option_prompt(self):
        with tempfile.TemporaryDirectory(prefix="claude-cloud-argv-") as raw:
            exe = Path(raw) / "claude"
            _write_exec(exe, _FAKE_CLAUDE)
            env = dict(_MIN_ENV)
            missing = subprocess.run(
                [str(exe), "--cloud"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(missing.returncode, 0, missing.stderr)
            self.assertNotIn("sessfixture01", missing.stdout)
            option = subprocess.run(
                [str(exe), "--cloud", "--model", "sonnet"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(option.returncode, 0, option.stderr)
            self.assertNotIn("sessfixture01", option.stdout)

    def test_util_linux_script_pins_shell_and_scrubs_startup_env(self):
        sample = "multi line fixture"
        proc, record = _run_claude_dispatch(
            model="default",
            sample=sample,
            shell_attack=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        argv = record["argv"]
        cloud_at = argv.index("--cloud")
        self.assertGreater(len(argv), cloud_at + 1, argv)
        prompt = argv[cloud_at + 1]
        self.assertFalse(prompt.startswith("-"), argv)
        self.assertIn("\n", prompt)
        self.assertIn(sample, prompt)
        self.assertIn("example/fixture", prompt)
        child = record["env"]
        self.assertEqual(child.get("SHELL"), "/bin/sh")
        self.assertNotIn("BASH_ENV", child)
        self.assertNotIn("ENV", child)
        self.assertNotIn("ZDOTDIR", child)
        self.assertNotIn("ANTHROPIC_API_KEY", child)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", child)
        self.assertFalse(any(key.startswith("ANTHROPIC_") for key in child))


_FAKE_CLAUDE = """#!/usr/bin/python3
import json, os, sys, time
record = os.environ.get("CLAUDE_RECORD", "")
if record:
    with open(record, "w", encoding="utf-8") as fh:
        json.dump({"argv": sys.argv, "env": dict(os.environ)}, fh)
cloud_at = sys.argv.index("--cloud") if "--cloud" in sys.argv else -1
if cloud_at < 0 or cloud_at + 1 >= len(sys.argv) or sys.argv[cloud_at + 1].startswith("-"):
    sys.stderr.write("prompt token after --cloud is missing or an option\\n")
    raise SystemExit(2)
if os.environ.get("CLAUDE_FAKE_MODE") == "hang":
    time.sleep(8)
    raise SystemExit(0)
sys.stdout.write("https://claude.ai/code/sessfixture01\\n")
raise SystemExit(0)
"""


def _write_exec(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


_UTIL_LINUX_SCRIPT = """#!/usr/bin/python3
import os, sys
args = sys.argv[1:]
if "-c" not in args:
    if "-V" in args or "--version" in args:
        sys.stdout.write("script from util-linux 2.39\\n")
        raise SystemExit(0)
    sys.stderr.write("script stub: expected -V or -c\\n")
    raise SystemExit(2)
idx = args.index("-c")
if idx + 1 >= len(args):
    raise SystemExit(2)
shell = os.environ.get("SHELL") or "/bin/sh"
os.execv(shell, [shell, "-c", args[idx + 1]])
"""

_HOSTILE_SHELL = """#!/bin/sh
if [ -n "${BASH_ENV:-}" ] && [ -f "$BASH_ENV" ]; then
  . "$BASH_ENV"
fi
if [ "$1" = "-c" ]; then
  set -- $2
  exec "$@"
fi
exec /bin/sh "$@"
"""


def _run_claude_dispatch(model, sample, extra_env=None, shell_attack=False):
    """Run claude-cloud dispatch against local stubs. No network and no watcher."""
    with tempfile.TemporaryDirectory(prefix="claude-cloud-argv-") as raw:
        root = Path(raw)
        bindir = root / "bin"
        home = root / "home"
        watch = root / "watch"
        bindir.mkdir()
        home.mkdir()
        watch.mkdir()
        record_path = root / "claude-record.json"
        _write_exec(bindir / "claude", _FAKE_CLAUDE)
        _write_exec(
            bindir / "git",
            """#!/bin/sh
if [ "$1" = "ls-remote" ]; then
  printf 'ref: refs/heads/main\\tHEAD\\n'
  printf '0123456789abcdef0123456789abcdef01234567\\trefs/heads/main\\n'
  exit 0
fi
printf 'git stub refused\\n' >&2
exit 99
""",
        )
        _write_exec(
            bindir / "check-spec",
            """#!/usr/bin/python3
import json, sys
args = sys.argv[1:]
if args and args[0] == "--dispatched":
    raise SystemExit(0)
if len(args) != 1:
    raise SystemExit(2)
raw = open(args[0], encoding="utf-8").read()
pos = raw.find("{")
if pos < 0:
    raise SystemExit(2)
try:
    json.JSONDecoder().raw_decode(raw[pos:])
except json.JSONDecodeError:
    raise SystemExit(2)
raise SystemExit(0)
""",
        )
        _write_exec(root / "register.sh", "#!/bin/sh\nexit 0\n")
        policy = root / "repo-policy.json"
        policy.write_text(
            '{"example/fixture":{"local_only":false}}\n',
            encoding="utf-8",
        )
        lane = root / "cloud-lane.md"
        lane.write_text("| example/fixture | fixture |\n", encoding="utf-8")
        spec = root / "spec.json"
        spec.write_text(
            json.dumps(
                {
                    "repo": "example/fixture",
                    "model": model,
                    "sample": sample,
                    "feature": "argvfix",
                    "goal": "record argv",
                }
            ),
            encoding="utf-8",
        )
        env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(home),
            "TMPDIR": str(root),
            "LC_ALL": "C",
            "LANG": "C",
            "CLAUDE_RECORD": str(record_path),
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SSE_PORT": "9",
            "CLAUDE_CONFIG_DIR": str(root / "cfg"),
            "ANTHROPIC_API_KEY": "dummy",
            "ANTHROPIC_AUTH_TOKEN": "dummy",
            "ANTHROPIC_BASE_URL": "dummy",
            "DISPATCH_SENTINEL": "present",
            "DISPATCH_CHECK_SPEC": str(bindir / "check-spec"),
            "DISPATCH_REPO_POLICY": str(policy),
            "DISPATCH_CLOUD_LANE": str(lane),
            "DISPATCH_CAPACITY_SH": str(root / "missing-capacity.sh"),
            "DISPATCH_CLAUDE_PAUSED": str(root / "not-paused"),
            "DISPATCH_CLOUD_REGISTER_SH": str(root / "register.sh"),
            "WATCH_STATE_DIR": str(watch),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        }
        if extra_env:
            env.update(extra_env)
        if shell_attack:
            _write_exec(bindir / "script", _UTIL_LINUX_SCRIPT)
            bash_env = root / "bash-env.sh"
            bash_env.write_text(
                "export ANTHROPIC_API_KEY=dummy\nexport ANTHROPIC_AUTH_TOKEN=dummy\n",
                encoding="utf-8",
            )
            env_file = root / "posix-env.sh"
            env_file.write_text("export ANTHROPIC_BASE_URL=dummy\n", encoding="utf-8")
            zdot = root / "zdot"
            zdot.mkdir()
            hostile = root / "hostile-shell"
            _write_exec(hostile, _HOSTILE_SHELL)
            env["SHELL"] = str(hostile)
            env["BASH_ENV"] = str(bash_env)
            env["ENV"] = str(env_file)
            env["ZDOTDIR"] = str(zdot)
        proc = subprocess.run(
            ["/bin/bash", str(DISPATCH), "--spec-file", str(spec), "--lane", "claude-cloud"],
            capture_output=True,
            text=True,
            env=env,
        )
        record = None
        if record_path.is_file():
            record = json.loads(record_path.read_text(encoding="utf-8"))
        if proc.returncode == 124:
            kept = re.search(r"dispatch: claude log: (\S+)", proc.stderr)
            if kept:
                log_path = Path(kept.group(1))
                proc.kept_log_exists = log_path.is_file()
                proc.kept_log = str(log_path)
        return proc, record


if __name__ == "__main__":
    unittest.main()
