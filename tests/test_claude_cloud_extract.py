"""Regression tests for vendored Claude cloud dispatch, precheck, and subscription guard."""

import re
import subprocess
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


if __name__ == "__main__":
    unittest.main()
