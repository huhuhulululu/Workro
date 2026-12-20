"""Exercise the full vm_free writer with a local command provider and a synthetic CLI."""

from contextlib import redirect_stderr, redirect_stdout
import dataclasses
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_keyless_entry import (
    SHIM_PATH, _default_provider_cfg, _read_provider_calls, _repo_env, _write_fake_provider,
)
from tests.test_s9_vm_writer_shared import VM, VMWriterSharedTestBase
from tests.test_vm_adapter import _synthetic_writer_value, _write_writer_config
from workro import vm_adapter


_CLI = r'''
import os, stat, sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("fixture version 1")
    sys.exit(0)

expected = bytes(65 + (i * 7) % 26 for i in range(37))
args = sys.argv[1:]
config = Path(os.environ["CLAUDE_CONFIG_DIR"])
work = Path.cwd()
if (os.environb.get(b"ANTHROPIC_API_KEY") != expected
        or os.environ.get("ANTHROPIC_BASE_URL") != "https://[::1]/test"
        or set(k for k in os.environ if k.startswith("ANTHROPIC_")) != {"ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"}
        or config.parent != work.parent or config == work or list(config.iterdir())
        or stat.S_IMODE(config.stat().st_mode) != 0o700 or (work.parent / "writer.key").exists()
        or args[0] != "-p" or "--strict-mcp-config" not in args
        or args[args.index("--setting-sources") + 1] != ""
        or args[args.index("--max-turns") + 1] != "40"
        or args[args.index("--model") + 1] != "synthetic-model"
        or "make answer() return 42" not in sys.stdin.read()):
    sys.exit(72)

case = (Path(__file__).parent / "case").read_text()
app = Path("src/app.py")
app.write_text(app.read_text().replace("return 41", "return 42"))
if case == "text":
    app.write_bytes(app.read_bytes() + b"# " + expected + b"\n")
elif case == "binary":
    app.write_bytes(b"data\0" + expected + b"\0end")
elif case in ("nested", "top"):
    link = Path("link") if case == "top" else Path("src/link")
    link.symlink_to("missing/" + expected.decode() + "/other")
elif case in ("stderr", "failed-stderr"):
    sys.stderr.buffer.write(b"x" * 4090 + expected + b"\n")
    if case == "failed-stderr":
        sys.exit(7)
elif case == "failure":
    sys.exit(8)
'''


class VMWriterEndToEndTests(VMWriterSharedTestBase):
    REPO = "example/repo"

    def setUp(self):
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.scratch = self.root / "tmp"
        self.scratch.mkdir(mode=0o700)
        self.bin = self.root / "tools"
        self.bin.mkdir()
        self.cli = self.bin / "claude"
        self.cli.write_text(f"#!{sys.executable}\n" + _CLI, encoding="utf-8")
        self.cli.chmod(0o700)
        prefix = hashlib.sha256(self.cli.read_bytes()).hexdigest()[:16]
        self.key = _write_writer_config(self.config_dir, prefix=prefix)
        self.config = self.config_dir / "vm-writer.json"
        self.settings = json.loads(self.config.read_text())
        self.scenario_doc = _default_provider_cfg()
        self.scenario_doc["exec_json"] = {"run_wrapper_locally": True}
        self.provider, self.provider_cfg, self.provider_state = _write_fake_provider(self.root, self.scenario_doc)
        config = self.config_dir / "config.json"
        config.write_text(json.dumps({**json.loads(config.read_text()), "vm_lease_entry": str(SHIM_PATH),
                                      "vm_provider_cmd": str(self.provider)}))
        self.env = {
            **_repo_env(self.root, existing_repo=True),
            "VM_STATE": str(self.root / "vm"), "HOME": str(self.root), "TMPDIR": str(self.scratch),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", os.defpath),
        }
        self.streams = []

    def _run(self, case="clean", suite="test -f src/app.py"):
        (self.bin / "case").write_text(case)
        self.provider_cfg.write_text(json.dumps(self.scenario_doc))
        real_run = vm_adapter._run_proc_capped

        def capture_entry(argv, *args, **kwargs):
            if argv[0] != str(SHIM_PATH):
                return real_run(argv, *args, **kwargs)
            rc, out, err, fault = real_run(argv, *args, **kwargs, capture_stderr=True)
            self.streams.extend([os.fsencode(str(argv)), out or b"", err])
            return rc, out, err, fault

        out, err = io.StringIO(), io.StringIO()
        self.ledger = self.new_ledger()
        rec = dataclasses.replace(self.record(VM), owned_files=("src/app.py", "link", "src/link"))
        with patch.dict(os.environ, self.env), patch.object(tempfile, "tempdir", str(self.scratch)), \
                redirect_stdout(out), redirect_stderr(err), \
                patch.object(vm_adapter, "_run_proc_capped", side_effect=capture_entry):
            checks = [suite, 'test -z "$ANTHROPIC_API_KEY"']
            result = self.run_lane(VM, rec, self.ledger, handover=self.handover(acceptance=checks))
        self.streams.extend([out.getvalue().encode(), err.getvalue().encode(), repr(result).encode(),
                             json.dumps(self.ledger.read_events()).encode()])
        rows = _read_provider_calls(self.provider_state)
        self.actions = [row["argv"][1] for row in rows if len(row["argv"]) > 1]
        for row in rows:
            self.streams.extend(os.fsencode(arg) for arg in row["argv"])
            self.assertNotIn("ANTHROPIC_API_KEY", row["env_keys"])
            self.assertNotIn("WORKRO_CONFIG_DIR", row["env_keys"])
        return result

    def _assert_clean(self):
        # The original operator input is the sole permitted occurrence.
        value = _synthetic_writer_value()
        leaks = sum(data.count(value) for data in self.streams)
        for path in self.root.rglob("*"):
            if path == self.key:
                continue
            leaks += os.fsencode(path.name).count(value)
            if path.is_symlink():
                leaks += os.fsencode(os.readlink(path)).count(value)
            elif path.is_file():
                leaks += path.read_bytes().count(value)
        self.assertEqual(leaks, 0)
        self.assertFalse(any(self.root.rglob("writer.key")))
        self.assertFalse(any(self.scratch.iterdir()))
        self.assertFalse(any(self.provider_state.rglob("workro-run-*")))

    def _assert_no_push(self):
        self.assertEqual(self.git(self.bare, "for-each-ref", "refs/heads/workro"), "")
        self.assertFalse(any(row.get("status") == "completed" for row in self.ledger.read_events()))

    def test_verified_cli_edits_and_pushes_the_scanned_tree(self):
        result = self._run(suite="grep -q 'return 42' src/app.py")
        self._assert_clean()
        self.assert_ok(VM, result)
        self.assertEqual(self.actions, ["caps", "accounts", "caps", "slots", "create", "push", "exec-json", "exec-json",
                                        "push", "exec-stdin", "job-start", "job-wait", "exec-json", "delete"])
        self.assertTrue((self.provider_state / "key-mode-ok").exists())
        head = self.git(self.bare, "rev-parse", "refs/heads/workro/task-1")
        self.assertEqual(self.git(self.bare, "rev-parse", head + "^"), self.base_sha)
        self.assertEqual(self.git(self.bare, "show", head + ":src/app.py"), "def answer():\n    return 42")
        self.assertEqual(self.git(self.bare, "diff", "--name-only", self.base_sha, head), "src/app.py")
        self.assertEqual(next(e for e in self.ledger.read_events() if e["type"] == "receipt")["commit"], head)

    def test_refuses_invalid_config_key_or_cache_before_create(self):
        for case, reason in (("file-mode", "vm_writer_key_invalid"), ("link", "vm_writer_key_invalid"),
                             ("dir-mode", "vm_writer_key_invalid"), ("cache", "vm_writer_model_not_allowed"),
                             ("missing", "vm_writer_config_invalid"), ("bad-url", "vm_writer_config_invalid"),
                             ("bad-prefix", "vm_writer_config_invalid"), ("malformed", "vm_writer_config_invalid")):
            with self.subTest(case=case):
                self.key.chmod(0o600)
                self.key.parent.chmod(0o700)
                self.key.with_suffix(".models").write_text(self.settings["model"] + "\n")
                self.config.write_text(json.dumps(self.settings))
                if case == "file-mode":
                    self.key.chmod(0o644)
                elif case == "link":
                    link = self.key.parent / "link"
                    link.symlink_to(self.key)
                    self.config.write_text(json.dumps(dict(self.settings, key_file=str(link))))
                elif case == "dir-mode":
                    self.key.parent.chmod(0o755)
                elif case == "cache":
                    self.key.with_suffix(".models").write_text(self.settings["model"] + "-other\n")
                elif case == "missing":
                    self.config.unlink()
                elif case == "bad-url":
                    self.config.write_text(json.dumps(dict(self.settings, gateway_base_url="file:///test")))
                elif case == "bad-prefix":
                    self.config.write_text(json.dumps(dict(self.settings, claude_sha256_prefix="")))
                else:
                    self.config.write_text("{")
                result = self._run()
                self.assertEqual((result.status, result.reason), ("rejected", reason))
                self.assertEqual(self.actions, [])
                self.assertEqual(self.ledger.read_events(), [])
                self._assert_no_push()
                self._assert_clean()

    def test_pin_mismatches_release_without_key_or_job(self):
        for field, value in (("claude_sha256_prefix", "0" * 64), ("claude_version", "fixture version")):
            with self.subTest(field=field):
                self.config.write_text(json.dumps({**self.settings, field: value}))
                result = self._run()
                self.assertEqual((result.status, result.reason), ("failed", "vm_writer_cli_unverified"))
                self.assertNotIn("exec-stdin", self.actions)
                self.assertNotIn("job-start", self.actions)
                self.assertEqual(self.actions[-1], "delete")
                self._assert_no_push()
                self._assert_clean()

    def test_missing_write_sentinel_discards_key_and_releases(self):
        self.scenario_doc["drop_key_sentinel"] = True
        result = self._run()
        self.assertEqual((result.status, result.reason), ("failed", "vm_writer_key_write_failed"))
        self.assertTrue((self.provider_state / "key-mode-ok").exists())
        self.assertNotIn("job-start", self.actions)
        self.assertEqual(self.actions[-2:], ["exec-json", "delete"])
        self._assert_no_push()
        self._assert_clean()

    def test_start_denial_after_write_removes_key_and_releases(self):
        self.scenario_doc["job_start"] = {"rc": 2, "doc": {"status": "denied"}}
        result = self._run()
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.actions[-4:], ["exec-stdin", "job-start", "exec-json", "delete"])
        self._assert_no_push()
        self._assert_clean()

    def test_hits_are_discarded_before_push_and_require_rotation(self):
        for case in ("text", "binary", "nested", "top", "stderr", "failed-stderr", "suite-stderr", "wait-stderr"):
            with self.subTest(case=case):
                suite = "true"
                if case == "suite-stderr":
                    suite = ("python3 -c '__import__(\"sys\").stderr.buffer.write("
                             "bytes(65 + (i * 7) % 26 for i in range(37)) + b\"x\" * 9000)'")
                self.scenario_doc["job_wait"] = {"synthetic_stderr": case == "wait-stderr"}
                result = self._run(case, suite)
                self._assert_clean()
                self.assertEqual(self.actions[-1], "delete")
                self.assertEqual((result.status, result.reason), ("failed", "vm_writer_key_hit_rotate_key"))
                receipt = next(e for e in self.ledger.read_events() if e["type"] == "receipt")
                self.assertIn("rotate_key", receipt["reason"])
                self._assert_no_push()

    def test_incomplete_suite_output_cannot_be_declared_clean(self):
        result = self._run(suite="python3 -c 'print(\"x\" * 262144)'")
        self.assertEqual((result.status, result.reason), ("failed", "vm_writer_scan_unconfirmed"))
        self._assert_no_push()
        self._assert_clean()

    def test_failed_writer_leaves_no_key_and_skips_suite(self):
        marker = self.root / "suite-ran"
        result = self._run("failure", f'touch "{marker}"')
        self.assertEqual(result.status, "failed")
        self.assertFalse(marker.exists())
        self.assertEqual(self.actions[-1], "delete")
        self._assert_no_push()
        self._assert_clean()


if __name__ == "__main__":
    unittest.main()
