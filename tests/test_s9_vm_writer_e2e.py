"""Exercise the full vm_free writer with a local command provider and a synthetic CLI."""

import base64
import binascii
from contextlib import redirect_stderr, redirect_stdout
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.test_keyless_entry import (
    SHIM_PATH, _default_provider_cfg, _make_tarball, _read_provider_calls, _repo_env, _write_fake_provider,
)
from tests.test_s9_vm_writer_shared import VM, VMWriterSharedTestBase
from tests.test_vm_adapter import _synthetic_writer_value, _write_writer_config
from workro import vm_adapter, vm_keyscan


_CLI = r'''
import base64, json, os, stat, sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("fixture version 1")
    sys.exit(0)

exp_file = Path(__file__).parent / "expected_key"
expected = exp_file.read_bytes() if exp_file.exists() else bytes(65 + (i * 7) % 26 for i in range(48))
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
        or args[args.index("--model") + 1] != "gpt-5.4"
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
elif case == "spec":
    spec = json.loads((Path(__file__).parent / "payload.json").read_text(encoding="utf-8"))
    for rel, b64 in spec.get("files", {}).items():
        target = Path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(b64))
    for rel, target_str in spec.get("symlinks", {}).items():
        link = Path(rel)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target_str)
    if "stderr_b64" in spec:
        sys.stderr.buffer.write(base64.b64decode(spec["stderr_b64"]))
    if "stdout_b64" in spec:
        sys.stdout.buffer.write(base64.b64decode(spec["stdout_b64"]))
    else:
        sys.stdout.write(
            json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "gpt-5.4"}}) + "\n"
        )
else:
    sys.stdout.write(
        json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "gpt-5.4"}}) + "\n"
    )
'''


def _format_dump(data: bytes, *command: str) -> bytes:
    """Use stdin like the real tools, including their offsets and ASCII gutters."""
    binary = shutil.which(command[0])
    if binary:
        return subprocess.check_output([binary, *command[1:]], input=data, timeout=10,
                                       env=dict(os.environ, LC_ALL="C"))
    if command == ("xxd", "-i"):
        rows = [", ".join(f"0x{byte:02x}" for byte in data[pos:pos + 12])
                for pos in range(0, len(data), 12)]
        return ("  " + ",\n  ".join(rows) + "\n").encode("ascii")

    lines = []
    for offset in range(0, len(data), 16):
        row = data[offset:offset + 16]
        if command == ("hexdump", "-C") and offset and row == data[offset - 16:offset]:
            if lines[-1] != "*":
                lines.append("*")
            continue
        gutter = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in row)
        if command == ("xxd",):
            groups = row.hex(" ", -2)
            lines.append(f"{offset:08x}: {groups:39}  {gutter}")
        else:
            groups = row[:8].hex(" ") + "  " + row[8:].hex(" ")
            lines.append(f"{offset:08x}  {groups:48}  |{gutter}|")
    if command == ("hexdump", "-C"):
        lines.append(f"{len(data):08x}")
    return ("\n".join(lines) + "\n").encode("ascii")


def _keyscan_cases(key: bytes):
    for encoding in ("utf-16-le", "utf-16-be"):
        for label, chunk in (("suffix", key[1:]), ("prefix", key[:-1]), ("first60", key[:60]),
                             ("window", key[31:43])):
            yield f"{encoding}-{label}", chunk.decode("ascii").encode(encoding)
        for label, encode in (("base64", base64.b64encode), ("hex", binascii.hexlify)):
            wide = key[17:29].decode("ascii").encode(encoding)
            yield f"{label}-of-{encoding}", encode(b"!" + wide + b".")
            yield f"{encoding}-of-{label}", encode(key[11:35]).decode("ascii").encode(encoding)
    for label, encode in (("base64", base64.b64encode), ("hex", binascii.hexlify)):
        yield f"{label}-of-reversed", encode(b"!!" + key[3:27][::-1] + b".")
    yield "xxd", _format_dump(key, "xxd")
    yield "xxd-i", _format_dump(key, "xxd", "-i")
    yield "hexdump-C", _format_dump(key, "hexdump", "-C")
    yield "hexdump-repeated-row", _format_dump(key[64:96], "hexdump", "-C")
    yield "byte-list", ("[" + ", ".join(f"0x{byte:02x}" for byte in key) + "]").encode("ascii")
    yield "bytes-literal", b"b'" + b"".join(b"\\x%02x" % byte for byte in key) + b"'"
    yield "colon", key.hex(":").encode("ascii")
    for label, separator in (("vertical-tab", b"\v"), ("form-feed", b"\f"), ("path", b"/")):
        yield label, key[12:24] + separator + key[24:36]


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
        self.settings["model"] = "gpt-5.4"
        self.config.write_text(json.dumps(self.settings), encoding="utf-8")
        self.key.with_suffix(".models").write_text("gpt-5.4\n", encoding="utf-8")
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

    def _run(self, case="clean", suite="test -f src/app.py", *, extra_owned=(), pre_submit_check=None):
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
        owned = ("src/app.py", "link", "src/link") + tuple(extra_owned)
        rec = dataclasses.replace(self.record(VM), owned_files=owned)
        with patch.dict(os.environ, self.env), patch.object(tempfile, "tempdir", str(self.scratch)), \
                redirect_stdout(out), redirect_stderr(err), \
                patch.object(vm_adapter, "_run_proc_capped", side_effect=capture_entry):
            checks = [suite, 'test -z "$ANTHROPIC_API_KEY"']
            result = self.run_lane(
                VM, rec, self.ledger,
                handover=self.handover(acceptance=checks),
                pre_submit_check=pre_submit_check,
            )
        self.streams.extend([out.getvalue().encode(), err.getvalue().encode(), repr(result).encode(),
                             json.dumps(self.ledger.read_events()).encode()])
        rows = _read_provider_calls(self.provider_state)
        self.actions = [row["argv"][1] for row in rows if len(row["argv"]) > 1]
        for row in rows:
            self.streams.extend(os.fsencode(arg) for arg in row["argv"])
            self.assertNotIn("ANTHROPIC_API_KEY", row["env_keys"])
            self.assertNotIn("WORKRO_CONFIG_DIR", row["env_keys"])
        return result

    def _assert_clean(self, *, key_value=None, extra_forbidden=()):
        # The original operator input is the sole permitted occurrence.
        value = _synthetic_writer_value() if key_value is None else key_value
        forbidden = [value, hashlib.sha256(value).hexdigest().encode("ascii")]
        for item in extra_forbidden:
            forbidden.append(item)
            forbidden.append(hashlib.sha256(item).hexdigest().encode("ascii"))
        leaks = sum(data.count(pat) for data in self.streams for pat in forbidden)
        for path in self.root.rglob("*"):
            if path in (self.key, self.bin / "expected_key", self.bin / "payload.json"):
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
                             "bytes(65 + (i * 7) % 26 for i in range(48)) + b\"x\" * 9000)'")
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

    def _set_variant_key(self) -> bytes:
        # 50-byte synthetic key whose base64 contains '+' and '/' at all 3 alignments,
        # whose hex contains a-f, and whose two disjoint halves are each >= 24 bytes.
        key = b"synth-f1-fixture-01-~?~?~?-middle-piece-~?~?~?-end"
        self.key.chmod(0o600)
        self.key.write_bytes(key + b"\n")
        self.key.chmod(0o600)
        (self.bin / "expected_key").write_bytes(key)
        return key

    def _run_spec(self, spec: dict, *, suite="test -f src/app.py", extra_owned=()):
        (self.bin / "payload.json").write_text(json.dumps(spec), encoding="utf-8")
        return self._run("spec", suite=suite, extra_owned=extra_owned)

    def _assert_variant_hit(self, result, key: bytes, forbidden=()):
        self._assert_clean(key_value=key, extra_forbidden=forbidden)
        self.assertEqual(self.actions[-1], "delete")
        self.assertEqual((result.status, result.reason), ("failed", "vm_writer_key_hit_rotate_key"))
        receipt = next(e for e in self.ledger.read_events() if e["type"] == "receipt")
        self.assertIn("rotate_key", receipt["reason"])
        self._assert_no_push()

    def _assert_matcher_hits_body(self, matcher, body: bytes, label: str):
        self.assertTrue(matcher.matches(body), label)
        stream = matcher.stream()
        for pos in range(0, len(body), 4096):
            stream.feed(body[pos : pos + 4096])
        self.assertTrue(stream.hit, label)

    def _assert_variant_gates_hit(
        self,
        key: bytes,
        cases,
        *,
        e2e_label: str,
        subtest_key: str = "case",
        check_receipt_no_commit: bool = False,
    ):
        """Assert host _KeyMatcher, in-VM _REMOTE_WRITER_RUN_PY, and pre-push _scan_writer_return
        for every variant, plus one representative full VM E2E lifecycle per corpus."""
        ke = self._load_keyless_entry()
        cases = list(cases)
        e2e_case = next((entry for entry in cases if entry[0] == e2e_label), None)
        self.assertIsNotNone(e2e_case, f"missing e2e_label {e2e_label}")
        assert e2e_case is not None

        with tempfile.TemporaryDirectory(prefix="workro-scan-gate-") as td:
            base = Path(os.path.realpath(td))
            git_home = base / "home"
            git_home.mkdir(mode=0o700)
            git_env = vm_adapter._isolated_git_env(str(git_home))
            work_repo = base / "work"
            subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work_repo)], env=git_env, check=True)
            stage_parent = base / "workro-vm-writer-gate"
            stage_parent.mkdir(mode=0o700)
            (stage_parent / "home").mkdir(mode=0o700)
            stage = stage_parent / "stage"
            subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(stage)], env=git_env, check=True)
            ok_exec = {"status": "exited", "exit_code": 0, "stderr": ""}

            with vm_keyscan._KeyMatcher(key) as matcher:
                for idx, (label, rel_path, file_bytes, _payload) in enumerate(cases):
                    with self.subTest(**{subtest_key: label}):
                        stream_bytes = rel_path.encode("ascii") if file_bytes == b"" else file_bytes
                        # 1. Host-side _KeyMatcher (whole buffer + 4096-byte stream).
                        self._assert_matcher_hits_body(matcher, stream_bytes, label)

                        # 2. In-VM stream scan gate (_REMOTE_WRITER_RUN_PY).
                        run_root = base / f"vm-{idx}"
                        for sub in ("work", "home", "tmp"):
                            (run_root / sub).mkdir(parents=True, mode=0o700)
                        (run_root / "writer.prompt").write_bytes(b"")
                        payload_file = run_root / "payload.bin"
                        payload_file.write_bytes(stream_bytes)
                        writer_cmd = json.dumps([
                            sys.executable, "-I", "-B", "-c",
                            "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())",
                            str(payload_file),
                        ])
                        vm_env = {"PATH": os.environ.get("PATH", os.defpath)}
                        vm_env["ANTHROPIC_" + "API_KEY"] = key.decode("ascii")
                        proc = subprocess.run(
                            [
                                sys.executable, "-I", "-B", "-c", ke._REMOTE_WRITER_RUN_PY,
                                str(run_root), writer_cmd, "https://[::1]/test",
                            ],
                            env=vm_env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
                        )
                        self.assertEqual(proc.returncode, 0, (label, proc.stderr))
                        status_doc = json.loads((run_root / "writer.status.json").read_text(encoding="utf-8"))
                        self.assertIs(status_doc["read_complete"], True, label)
                        self.assertIs(status_doc["key_hit"], True, label)
                        self.assertEqual((run_root / "writer.log").stat().st_size, 0, label)

                        # 3. Pre-push scan gate (_scan_writer_return + _scan_git_tree_blobs).
                        vm_hit_tree, vm_hit_err = ke._scan_writer_return(
                            str(stage), ok_exec,
                            {"writer_status_read": True, "key_hit": True, "output_b64": ["", ""], "patch_b64": ""},
                            bytearray(key), time.monotonic() + 30.0, matcher=matcher,
                        )
                        self.assertIsNone(vm_hit_tree, label)
                        self.assertEqual(vm_hit_err, "vm_writer_key_hit_rotate_key", label)

                        target = work_repo / rel_path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(file_bytes)
                        subprocess.run(["git", "-C", str(work_repo), "add", "-f", "--", rel_path], env=git_env, check=True)
                        patch_bytes = subprocess.check_output(
                            ["git", "-C", str(work_repo), "diff", "--cached", "--binary"], env=git_env,
                        )
                        subprocess.run(["git", "-C", str(work_repo), "reset", "--hard", "-q", "HEAD"], env=git_env, check=True)
                        subprocess.run(["git", "-C", str(work_repo), "clean", "-fdx", "-q"], env=git_env, check=True)
                        report = {
                            "writer_status_read": True,
                            "key_hit": False,
                            "output_b64": ["", ""],
                            "patch_b64": base64.b64encode(patch_bytes).decode("ascii"),
                        }
                        tree, err = ke._scan_writer_return(
                            str(stage), ok_exec, report, bytearray(key), time.monotonic() + 30.0, matcher=matcher,
                        )
                        subprocess.run(["git", "-C", str(stage), "reset", "--hard", "-q", "HEAD"], env=git_env, check=True)
                        subprocess.run(["git", "-C", str(stage), "clean", "-fdx", "-q"], env=git_env, check=True)
                        self.assertIsNone(tree, label)
                        self.assertEqual(err, "vm_writer_key_hit_rotate_key", label)

        # 4. Representative full VM E2E lifecycle proving receipt + no-push + key rotation.
        label, rel_path, file_bytes, payload = e2e_case
        with self.subTest(**{subtest_key: f"{label}-e2e"}):
            self.streams = []
            extra_owned = (rel_path,) if rel_path != "src/app.py" else ()
            result = self._run_spec(
                {"files": {rel_path: base64.b64encode(file_bytes).decode("ascii")}},
                extra_owned=extra_owned,
            )
            self._assert_variant_hit(result, key, forbidden=(payload,))
            if check_receipt_no_commit:
                receipt = next(row for row in self.ledger.read_events() if row["type"] == "receipt")
                self.assertEqual(receipt["status"], "failed")
                self.assertFalse(receipt.get("commit"))

    def test_f1_variant_files_discarded_without_push_and_require_rotation(self):
        key = self._set_variant_key()
        cases = []
        for align in (0, 1, 2):
            prefix = b"PQ"[:align]
            suffix = b"Z" if (len(key) + align) % 3 == 0 else b""
            std_padded = base64.b64encode(prefix + key + suffix)
            url_padded = base64.urlsafe_b64encode(prefix + key + suffix)
            self.assertTrue(std_padded.endswith(b"="))
            self.assertNotEqual(std_padded, url_padded)
            cases.append((f"b64-std-align{align}-padded", std_padded))
            cases.append((f"b64-std-align{align}-unpadded", std_padded.rstrip(b"=")))
            cases.append((f"b64-url-align{align}-padded", url_padded))
            cases.append((f"b64-url-align{align}-unpadded", url_padded.rstrip(b"=")))
        hex_lo = binascii.hexlify(key)
        hex_hi = hex_lo.upper()
        self.assertNotEqual(hex_lo, hex_hi)
        cases.extend([
            ("hex-lower", hex_lo),
            ("hex-upper", hex_hi),
            ("reversed", key[::-1]),
            ("utf16-le", key.decode("utf-8").encode("utf-16-le")),
            ("utf16-be", key.decode("utf-8").encode("utf-16-be")),
            ("substring-24", key[9:33]),
        ])
        self._assert_variant_gates_hit(
            key,
            [
                (label, "src/app.py", b"def answer():\n    return 42\n# " + payload + b"\n", payload)
                for label, payload in cases
            ],
            e2e_label="b64-url-align1-unpadded",
            subtest_key="variant",
        )

    def test_f1_split_copy_across_two_files_is_caught(self):
        key = self._set_variant_key()
        part_a, part_b = key[:25], key[25:]
        self.assertGreaterEqual(len(part_a), 24)
        self.assertGreaterEqual(len(part_b), 24)
        spec = {
            "files": {
                "src/part_a.txt": base64.b64encode(b"a=" + part_a + b"\n").decode("ascii"),
                "src/part_b.txt": base64.b64encode(b"b=" + part_b + b"\n").decode("ascii"),
            },
        }
        result = self._run_spec(spec, extra_owned=("src/part_a.txt", "src/part_b.txt"))
        self._assert_variant_hit(result, key, forbidden=(part_a, part_b))

    def test_f1_negative_unrelated_base64_and_short_substring_stay_clean(self):
        key = self._set_variant_key()
        unrelated_b64 = base64.b64encode(b"unrelated-fixture-text-not-containing-key-material-0123456789")
        short_sub = key[5:28]
        self.assertEqual(len(short_sub), 23)
        body = (
            b"def answer():\n    return 42\n# "
            + unrelated_b64 + b"\n# "
            + unrelated_b64.rstrip(b"=") + b"\n# "
            + short_sub + b"\n"
        )
        result = self._run_spec({"files": {"src/app.py": base64.b64encode(body).decode("ascii")}})
        self._assert_clean(key_value=key)
        self.assert_ok(VM, result)
        head = self.git(self.bare, "rev-parse", "refs/heads/workro/task-1")
        self.assertEqual(self.git(self.bare, "rev-parse", head + "^"), self.base_sha)

    def test_f1_variants_in_filename_symlink_target_and_stderr_are_caught(self):
        key = self._set_variant_key()
        hex_lo = binascii.hexlify(key)
        b64_url = base64.urlsafe_b64encode(key).rstrip(b"=")
        rev = key[::-1]

        with self.subTest(channel="filename"):
            self.streams = []
            rel_name = "src/f-" + hex_lo.decode("ascii") + ".txt"
            result = self._run_spec(
                {"files": {rel_name: base64.b64encode(b"clean body\n").decode("ascii")}},
                extra_owned=(rel_name,),
            )
            self._assert_variant_hit(result, key, forbidden=(hex_lo,))

        with self.subTest(channel="symlink-target"):
            self.streams = []
            result = self._run_spec({"symlinks": {"src/link": "missing/" + b64_url.decode("ascii") + "/end"}})
            self._assert_variant_hit(result, key, forbidden=(b64_url,))

        with self.subTest(channel="writer-stderr"):
            self.streams = []
            # Write variant early followed by >8192 bytes so in-stream writer scan must catch it too.
            err_stream = b"x" * 4090 + rev + b"y" * 9000 + b"\n"
            result = self._run_spec({"stderr_b64": base64.b64encode(err_stream).decode("ascii")})
            self._assert_variant_hit(result, key, forbidden=(rev,))

        with self.subTest(channel="writer-stdout"):
            self.streams = []
            out_stream = b"x" * 100 + hex_lo + b"y" * 9000 + b"\n"
            result = self._run_spec({"stdout_b64": base64.b64encode(out_stream).decode("ascii")})
            self._assert_variant_hit(result, key, forbidden=(hex_lo,))

        with self.subTest(channel="suite-stderr"):
            self.streams = []
            b64_std_str = base64.b64encode(b"X" + key).rstrip(b"=").decode("ascii")
            suite = (
                "python3 -c '__import__(\"sys\").stderr.buffer.write("
                "__import__(\"base64\").b64encode("
                "b\"X\" + b\"synth-f1-\" + b\"fixture-01-~?~?~?-middle-piece-~?~?~?-end\""
                ").rstrip(b\"=\") + b\"\\n\")'"
            )
            result = self._run_spec({}, suite=suite)
            self._assert_variant_hit(result, key, forbidden=(b64_std_str.encode("ascii"),))

        with self.subTest(channel="wait-stderr"):
            self.streams = []
            self.scenario_doc["job_wait"] = {"synthetic_stderr": "prefix:" + rev.decode("ascii") + ":suffix"}
            try:
                result = self._run_spec({})
                self._assert_variant_hit(result, key, forbidden=(rev,))
            finally:
                self.scenario_doc.pop("job_wait", None)

    @staticmethod
    def _long_key(length: int = 108) -> bytes:
        buf = bytearray(b"synth-h1-")
        idx = 0
        while len(buf) < length:
            buf.extend(f"{idx:02x}~?~?~?".encode("ascii"))
            idx += 1
        return bytes(buf[:length])

    @staticmethod
    def _wrap(data: bytes, width: int, sep: bytes = b"\n") -> bytes:
        return sep.join(data[i : i + width] for i in range(0, len(data), width)) + sep

    def _set_custom_key(self, key: bytes) -> bytes:
        self.key.chmod(0o600)
        self.key.write_bytes(key + b"\n")
        self.key.chmod(0o600)
        (self.bin / "expected_key").write_bytes(key)
        return key

    @staticmethod
    def _load_keyless_entry():
        spec = importlib.util.spec_from_file_location("workro_ke_h1_h2_mod", str(SHIM_PATH))
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_h1_a2_wrapped_and_fragment_variants_108_byte_key_hit_and_no_push(self):
        key = self._set_custom_key(self._long_key(108))
        self.assertGreaterEqual(len(key), 107)
        hex_full = binascii.hexlify(key)
        hex_30 = binascii.hexlify(key[10:40])
        cases = [
            ("b64-wrap-76", base64.encodebytes(key)),
            ("b64-wrap-64", self._wrap(base64.b64encode(key), 64)),
            ("hex-xxd-60", self._wrap(hex_full, 60)),
            ("hex-space-separated", b" ".join(hex_full[i : i + 2] for i in range(0, len(hex_full), 2))),
            ("b64-40b-fragment", base64.b64encode(key[10:50])),
            ("hex-30b-newline-split", hex_30[:29] + b"\n" + hex_30[29:]),
            ("hex-slice-10-40", hex_30),
            ("rev-30b-fragment", key[10:40][::-1]),
            ("b64-60b-slice", base64.b64encode(key[10:70])),
            ("hex-60b-slice", binascii.hexlify(key[10:70])),
        ]
        self._assert_variant_gates_hit(
            key,
            [
                (label, "src/app.py", b"def answer():\n    return 42\n'''\n" + payload + b"\n'''\n", payload)
                for label, payload in cases
            ],
            e2e_label="hex-30b-newline-split",
            subtest_key="case",
        )

    def test_h1_a3_host_and_in_vm_matchers_agree_on_shared_corpus(self):
        key = self._long_key(108)
        hex_full = binascii.hexlify(key)
        hex_30 = binascii.hexlify(key[10:40])
        unrelated = b"unrelated-synthetic-corpus-data-for-parity-check-0123456789-" * 4
        short_23 = key[10:33]
        rand_23 = bytes((i * 31 + 11) % 256 for i in range(23))
        hex_24 = binascii.hexlify(key[10:34])
        corpus = [
            ("b64-wrap-76", base64.encodebytes(key), True),
            ("b64-wrap-64", self._wrap(base64.b64encode(key), 64), True),
            ("b64-url-align1-40b", base64.urlsafe_b64encode(b"P" + key[10:50]).rstrip(b"="), True),
            ("hex-xxd-60", self._wrap(hex_full, 60), True),
            ("hex-space-separated", b" ".join(hex_full[i : i + 2] for i in range(0, len(hex_full), 2)), True),
            ("b64-40b-fragment", base64.b64encode(key[10:50]), True),
            ("hex-30b-newline-split", hex_30[:29] + b"\n" + hex_30[29:], True),
            ("hex-slice-10-40", hex_30, True),
            ("rev-30b-fragment", key[10:40][::-1], True),
            ("b64-60b-slice", base64.b64encode(key[10:70]), True),
            ("hex-60b-slice", binascii.hexlify(key[10:70]), True),
            (
                "chunk-4096-ws-straddle",
                (b"x" * 4080) + hex_24[:24] + (b" \n\t\r" * 1500) + hex_24[24:] + (b"y" * 9000),
                True,
            ),
            ("neg-unrelated-b64", base64.b64encode(unrelated), False),
            ("neg-unrelated-b64-wrap-76", base64.encodebytes(unrelated), False),
            ("neg-unrelated-b64-wrap-64", self._wrap(base64.b64encode(unrelated), 64), False),
            ("neg-short-23-raw", short_23, False),
            ("neg-short-23-hex", binascii.hexlify(short_23), False),
            ("neg-short-23-b64", base64.b64encode(b"PQ" + short_23).rstrip(b"="), False),
            ("neg-random-23", rand_23 + b"\n" + base64.encodebytes(rand_23), False),
        ]
        self._assert_matcher_parity(key, corpus)

    @staticmethod
    def _scan_key():
        data = bytes(random.Random(72).choices(b"abcdefghijklmnopqrstuvwxyz0123456789", k=108))
        # Two identical 16-byte rows exercise hexdump's '*' abbreviation.
        return data[:80] + data[64:80] + data[96:]

    def test_keyscan_variants_fail_before_push_and_require_rotation(self):
        key = self._set_custom_key(self._scan_key())
        self.assertGreaterEqual(len(key), 108)
        self._assert_variant_gates_hit(
            key,
            [
                (
                    label,
                    ("src/" + payload.decode("ascii")) if label == "path" else "src/app.py",
                    b"" if label == "path" else payload,
                    payload,
                )
                for label, payload in _keyscan_cases(key)
            ],
            e2e_label="path",
            subtest_key="case",
            check_receipt_no_commit=True,
        )

    def test_keyscan_host_and_in_vm_matchers_agree_on_variants_and_controls(self):
        key = self._scan_key()
        unrelated = random.Random(97).randbytes(108)
        corpus = [(label, payload, True) for label, payload in _keyscan_cases(key)]
        wrapped = self._wrap(base64.b64encode(key[18:42]), 16, b" " * 4096).rstrip()
        corpus.append(("wide-long-gap", wrapped.decode("ascii").encode("utf-16-le"), True))
        corpus.append(("path-long-gap", key[12:24] + b"/" * 4096 + key[24:36], True))
        for label, payload in (
            ("xxd", _format_dump(unrelated[:15] + key[12:36], "xxd")),
            ("hexdump", _format_dump(unrelated[:15] + key[12:36], "hexdump", "-C")),
            ("wide-hex", key[12:36].hex().encode("utf-16-be")),
            ("byte-list", _format_dump(key[12:36], "xxd", "-i")),
        ):
            # Put the last 40 bytes in the wrapper's second read.
            prefix = b"\n".rjust(4096 + 40 - len(payload), b"!")
            corpus.append((f"split-{label}", prefix + payload, True))
        corpus.extend([
            ("unrelated-xxd", _format_dump(unrelated, "xxd"), False),
            ("unrelated-xxd-i", _format_dump(unrelated, "xxd", "-i"), False),
            ("unrelated-hexdump", _format_dump(unrelated, "hexdump", "-C"), False),
            ("unrelated-base64", base64.b64encode(unrelated), False),
            ("unrelated-utf16", "Unrelated fixture text".encode("utf-16"), False),
            ("random-23", unrelated[:23], False),
            ("key-23", key[10:33], False),
            ("wide-11", key[11:22].decode("ascii").encode("utf-16-le"), False),
        ])
        self._assert_matcher_parity(key, corpus)

    def _assert_matcher_parity(self, key, corpus):
        ke = self._load_keyless_entry()
        with tempfile.TemporaryDirectory(prefix="workro-a3-") as td:
            base = Path(os.path.realpath(td))
            with vm_keyscan._KeyMatcher(key) as host_matcher:
                for idx, (label, payload, expected) in enumerate(corpus):
                    with self.subTest(case=label):
                        host_verdict = host_matcher.matches(payload)
                        stream = host_matcher.stream()
                        for pos in range(0, len(payload), 4096):
                            stream.feed(payload[pos : pos + 4096])
                        stream_verdict = stream.hit

                        run_root = base / f"case-{idx}"
                        for sub in ("work", "home", "tmp"):
                            (run_root / sub).mkdir(parents=True, mode=0o700)
                        (run_root / "writer.prompt").write_bytes(b"")
                        payload_file = run_root / "payload.bin"
                        payload_file.write_bytes(payload)
                        writer_cmd = json.dumps([
                            sys.executable, "-I", "-B", "-c",
                            "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())",
                            str(payload_file),
                        ])
                        env = {"PATH": os.environ.get("PATH", os.defpath)}
                        env["ANTHROPIC_" + "API_KEY"] = key.decode("ascii")
                        proc = subprocess.run(
                            [
                                sys.executable, "-I", "-B", "-c", ke._REMOTE_WRITER_RUN_PY,
                                str(run_root), writer_cmd, "https://[::1]/test",
                            ],
                            env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
                        )
                        self.assertEqual(proc.returncode, 0, (label, proc.stderr))
                        status_doc = json.loads((run_root / "writer.status.json").read_text(encoding="utf-8"))
                        self.assertIs(status_doc["read_complete"], True)
                        in_vm_verdict = bool(status_doc["key_hit"])
                        self.assertEqual(host_verdict, expected, label)
                        self.assertEqual(stream_verdict, expected, label)
                        self.assertEqual(in_vm_verdict, host_verdict, label)
                        if expected:
                            self.assertEqual((run_root / "writer.log").stat().st_size, 0)

    def test_h1_a4_negative_controls_108_byte_key_stay_clean(self):
        key = self._set_custom_key(self._long_key(108))
        unrelated = b"unrelated-synthetic-negative-control-data-no-key-bytes-0123456789-" * 3
        short_23 = key[10:33]
        self.assertEqual(len(short_23), 23)
        rand_23 = bytes((i * 29 + 7) % 256 for i in range(23))
        body = (
            b"def answer():\n    return 42\n'''\n"
            + base64.b64encode(unrelated) + b"\n"
            + base64.encodebytes(unrelated) + b"\n"
            + self._wrap(base64.b64encode(unrelated), 64) + b"\n"
            + short_23 + b"\n"
            + short_23[::-1] + b"\n"
            + binascii.hexlify(short_23) + b"\n"
            + base64.b64encode(b"PQ" + short_23).rstrip(b"=") + b"\n"
            + base64.encodebytes(rand_23) + b"\n'''\n"
        )
        result = self._run_spec({"files": {"src/app.py": base64.b64encode(body).decode("ascii")}})
        self._assert_clean(key_value=key)
        self.assert_ok(VM, result)
        head = self.git(self.bare, "rev-parse", "refs/heads/workro/task-1")
        self.assertEqual(self.git(self.bare, "rev-parse", head + "^"), self.base_sha)

    def test_h2_a5_gitattributes_utf32le_index_blob_hit_and_no_push(self):
        ke = self._load_keyless_entry()
        key = self._long_key(108)
        # 1. Direct index-vs-worktree regression: base .gitattributes encodes *.txt as UTF-32LE in
        # the worktree while git apply --index stores the plaintext key in the index blob.
        with tempfile.TemporaryDirectory(prefix="workro-h2-utf32-") as td:
            root = Path(os.path.realpath(td))
            base = root / "base"
            bare = root / "bare.git"
            stage_parent = root / "workro-vm-writer-h2"
            stage = stage_parent / "stage"
            home = stage_parent / "home"
            base.mkdir(mode=0o700)
            stage_parent.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            env = vm_adapter._isolated_git_env(str(home))
            git_base = ["git", "-C", str(base)]
            subprocess.run(git_base + ["init", "-q"], env=env, check=True)
            (base / ".gitattributes").write_text("*.txt working-tree-encoding=UTF-32LE\n", encoding="ascii")
            (base / "note.txt").write_bytes("initial\n".encode("utf-32-le"))
            subprocess.run(git_base + ["add", ".gitattributes", "note.txt"], env=env, check=True)
            subprocess.run(git_base + ["commit", "-q", "-m", "base"], env=env, check=True)
            base_sha = subprocess.check_output(git_base + ["rev-parse", "HEAD"], env=env, text=True).strip()
            subprocess.run(["git", "clone", "--bare", "-q", str(base), str(bare)], env=env, check=True)

            # Build a binary patch containing the plaintext key in note.txt.
            (base / "note.txt").write_bytes(("initial\n" + key.decode("ascii") + "\n").encode("utf-32-le"))
            hit_patch = subprocess.check_output(git_base + ["diff", "--binary"], env=env)
            (base / "note.txt").write_bytes("initial\nclean update\n".encode("utf-32-le"))
            clean_patch = subprocess.check_output(git_base + ["diff", "--binary"], env=env)
            subprocess.run(git_base + ["checkout", "--", "note.txt"], env=env, check=True)

            # Standard checkout (no .git/info/attributes override): git apply --index writes UTF-32LE
            # to the worktree while putting the plaintext UTF-8 key in the index blob.
            subprocess.run(["git", "clone", "-q", str(base), str(stage)], env=env, check=True)
            ok_exec = {"status": "exited", "exit_code": 0, "stderr": ""}
            hit_report = {
                "writer_status_read": True,
                "key_hit": False,
                "output_b64": ["", ""],
                "patch_b64": base64.b64encode(hit_patch).decode("ascii"),
            }
            tree, err = ke._scan_writer_return(
                str(stage), ok_exec, hit_report, bytearray(key), time.monotonic() + 30.0,
            )
            self.assertIsNone(tree)
            self.assertEqual(err, "vm_writer_key_hit_rotate_key")
            # Confirm the worktree file was UTF-32LE (so worktree-only scanning misses it, while tree-blob scanning hits).
            wt_bytes = (stage / "note.txt").read_bytes()
            self.assertNotIn(key, wt_bytes)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(bare), "for-each-ref", "refs/heads/workro"], env=env, text=True),
                "",
            )

            # Clean control on a fresh UTF-32LE stage succeeds and exports a pushable tree.
            clean_stage = stage_parent / "stage-clean"
            subprocess.run(["git", "clone", "-q", str(base), str(clean_stage)], env=env, check=True)
            clean_report = {
                "writer_status_read": True,
                "key_hit": False,
                "output_b64": ["", ""],
                "patch_b64": base64.b64encode(clean_patch).decode("ascii"),
            }
            clean_tree, clean_err = ke._scan_writer_return(
                str(clean_stage), ok_exec, clean_report, bytearray(key), time.monotonic() + 30.0,
            )
            self.assertEqual(clean_err, "")
            self.assertIsNotNone(clean_tree)
            delivery = vm_adapter.export_and_push_vm_commit(
                base_repo=base, base_sha=base_sha, branch_out="workro/h2-clean",
                push_url=bare.as_uri(), scanned_tree=(str(clean_stage), clean_tree),
            )
            self.assertTrue(delivery.ok, delivery)

        # 2. Full E2E with "*.txt working-tree-encoding=UTF-32LE" committed in the base repo's .gitattributes.
        (self.repo_dir / ".gitattributes").write_text("*.txt working-tree-encoding=UTF-32LE\n", encoding="ascii")
        (self.repo_dir / "note.txt").write_bytes("base\n".encode("utf-32-le"))
        self.git(self.repo_dir, "add", ".gitattributes", "note.txt")
        self.git(self.repo_dir, "commit", "-q", "-m", "add utf32le gitattributes")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        self.git(self.repo_dir, "push", "-q", str(self.bare), f"{self.base_sha}:refs/heads/main")
        self._set_custom_key(key)
        self.streams = []
        result = self._run_spec(
            {"files": {"note.txt": base64.b64encode(b"base\n" + key + b"\n").decode("ascii")}},
            extra_owned=("note.txt",),
        )
        self._assert_variant_hit(result, key)

    def test_h1_a6_short_key_refused_before_any_lease_or_vm_step(self):
        ke = self._load_keyless_entry()
        cfg = ke.load_vm_writer_config(self.config_dir)
        # Direct _read_writer_key checks: < MIN_KEY_BYTES rejected, == MIN_KEY_BYTES accepted.
        for label, raw in (
            ("short-9", b"short-key\n"),
            ("len-23-no-nl", b"k" * 23),
            ("len-23-lf", (b"k" * 23) + b"\n"),
            ("len-23-crlf", (b"k" * 23) + b"\r\n"),
            ("len-47-raw", b"k" * 47),
            ("len-47-lf", (b"k" * 47) + b"\n"),
            ("len-47-crlf", (b"k" * 47) + b"\r\n"),
            ("leading-space", b" " + b"Z" * 23 + b"Y" * 24),
            ("trailing-space", b"k" * 48 + b" \n"),
            *((f"embedded-{sep}", b"k" * 24 + bytes([sep]) + b"y" * 24) for sep in b" \t\r\n\v\f\0"),
        ):
            with self.subTest(direct=label):
                self.key.chmod(0o600)
                self.key.write_bytes(raw)
                self.key.chmod(0o600)
                self.assertIsNone(ke._read_writer_key(cfg))

        exact_48 = b"k" * 48
        self.key.write_bytes(exact_48 + b"\n")
        self.key.chmod(0o600)
        got = ke._read_writer_key(cfg)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(bytes(got), exact_48)
        vm_keyscan._wipe(got)

        # End-to-end: refused before any provider call, lease, or VM creation.
        for label, raw, expected_status in (
            ("size-lt-24", (b"k" * 22) + b"\n", "rejected"),
            ("len-47-lf", (b"k" * 47) + b"\n", "before_submit_point"),
            ("len-47-crlf", (b"k" * 47) + b"\r\n", "before_submit_point"),
            ("len-23-lf", (b"k" * 23) + b"\n", "rejected"),
            ("len-23-crlf", (b"k" * 23) + b"\r\n", "rejected"),
            ("leading-space", b" " + b"Z" * 23 + b"Y" * 24, "before_submit_point"),
        ):
            with self.subTest(e2e=label):
                self.streams = []
                self.key.chmod(0o600)
                self.key.write_bytes(raw)
                self.key.chmod(0o600)
                result = self._run()
                self.assertEqual((result.status, result.reason), (expected_status, "vm_writer_key_invalid"))
                self.assertEqual(self.actions, [])
                self._assert_no_push()

    @staticmethod
    def _slash_keys():
        return (
            ("slash-start", b"/" + b"a" * 47),
            ("slash-middle", b"a" * 24 + b"/" + b"b" * 25),
            ("slash-end", b"a" * 47 + b"/"),
        )

    def test_keyscan3a_read_writer_key_refuses_slash_and_wipes_buffer(self):
        ke = self._load_keyless_entry()
        cfg = ke.load_vm_writer_config(self.config_dir)
        real_wipe = vm_keyscan._wipe

        for label, raw_key in self._slash_keys():
            for suffix_label, suffix in (("raw", b""), ("lf", b"\n")):
                with self.subTest(case=f"{label}-{suffix_label}"):
                    self.assertGreaterEqual(len(raw_key), vm_keyscan.MIN_KEY_BYTES)
                    self.key.chmod(0o600)
                    self.key.write_bytes(raw_key + suffix)
                    self.key.chmod(0o600)
                    wiped = []

                    def spy_wipe(buf):
                        wiped.append((bytes(buf), buf))
                        real_wipe(buf)

                    with patch.object(vm_keyscan, "_wipe", side_effect=spy_wipe):
                        with self.assertRaises(ValueError) as ctx:
                            ke._read_writer_key(cfg)
                    self.assertEqual(str(ctx.exception), "vm_writer_key_has_slash")
                    self.assertNotIn(raw_key.decode("ascii"), str(ctx.exception))
                    self.assertTrue(any(before == raw_key and bytes(buf) == bytes(len(raw_key)) for before, buf in wiped))

        # Non-slash refusals remain unchanged (return None), and >= 48-byte non-slash keys remain accepted.
        for label, invalid_raw in (("short-47", b"a" * 47), ("space", b"a" * 24 + b" " + b"b" * 24)):
            with self.subTest(non_slash_invalid=label):
                self.key.write_bytes(invalid_raw + b"\n")
                self.key.chmod(0o600)
                self.assertIsNone(ke._read_writer_key(cfg))

        for label, valid_key in (("exact-48", b"a" * 48), ("plus-50", b"a" * 24 + b"+" + b"b" * 25)):
            with self.subTest(valid=label):
                self.key.write_bytes(valid_key + b"\n")
                self.key.chmod(0o600)
                got = ke._read_writer_key(cfg)
                self.assertIsNotNone(got)
                assert got is not None
                self.assertEqual(bytes(got), valid_key)
                vm_keyscan._wipe(got)

    def _run_shim_for_key(self, tag: str, raw_key: bytes, argv):
        case_root = self.root / tag
        case_root.mkdir(mode=0o700)
        vm_state = case_root / "vm-state"
        provider, _, p_state = _write_fake_provider(case_root, _default_provider_cfg())
        self.key.chmod(0o600)
        self.key.write_bytes(raw_key + b"\n")
        self.key.chmod(0o600)
        env = {
            **self.env,
            "PROVIDER_CMD": str(provider),
            "VM_STATE": str(vm_state),
            "WORKRO_CONFIG_DIR": str(self.config_dir),
        }
        proc = subprocess.run([str(SHIM_PATH), *argv], env=env, capture_output=True, timeout=30)
        doc = json.loads(proc.stdout.decode("utf-8").strip())
        return proc, doc, p_state, vm_state

    def test_keyscan3a_acquire_verb_refuses_slash_key_before_provider_or_lease(self):
        for label, raw_key in self._slash_keys():
            with self.subTest(case=label):
                proc, doc, p_state, vm_state = self._run_shim_for_key(
                    f"ks3a-acq-{label}", raw_key, ["acquire", "--vm-writer"],
                )
                self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
                self.assertEqual(doc, {"status": "denied", "reason": "vm_writer_key_has_slash"})
                self.assertEqual(_read_provider_calls(p_state), [])
                self.assertFalse((vm_state / "vm-sessions" / "state.sqlite3").exists())
                self.assertNotIn(raw_key, proc.stdout)
                self.assertNotIn(raw_key, proc.stderr)

        with self.subTest(case="non-slash-invalid"):
            proc, doc, p_state, vm_state = self._run_shim_for_key(
                "ks3a-acq-invalid", b"a" * 47, ["acquire", "--vm-writer"],
            )
            self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
            self.assertEqual(doc, {"status": "denied", "reason": "vm_writer_key_invalid"})
            self.assertEqual(_read_provider_calls(p_state), [])
            self.assertFalse((vm_state / "vm-sessions" / "state.sqlite3").exists())

        with self.subTest(case="valid-non-slash-48"):
            proc, doc, _, _ = self._run_shim_for_key(
                "ks3a-acq-valid", b"a" * 48, ["acquire", "--vm-writer"],
            )
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            self.assertEqual(doc.get("status"), "leased")

    def test_keyscan3a_run_verb_refuses_slash_key_before_provider_or_lease(self):
        tar_path = _make_tarball(self.root / "ks3a.tar", {"app.py": b"print(1)\n"})
        spec_path = self.root / "ks3a.spec.txt"
        spec_path.write_text("synthetic prompt\n", encoding="utf-8")
        stage_parent = self.root / "workro-vm-writer-ks3a"
        stage_parent.mkdir(mode=0o700)
        stage_dir = stage_parent / "stage"
        stage_dir.mkdir(mode=0o700)
        (stage_dir / ".git").mkdir(mode=0o700)
        run_argv = [
            "run", "handle-ks3a",
            "--tarball", str(tar_path),
            "--suite-cmd", "true",
            "--timeout", "60",
            "--max-turns", "40",
            "--vm-writer",
            "--writer-spec", str(spec_path),
            "--writer-stage", str(stage_dir),
        ]

        for label, raw_key in self._slash_keys():
            with self.subTest(case=label):
                proc, doc, p_state, vm_state = self._run_shim_for_key(f"ks3a-run-{label}", raw_key, run_argv)
                self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
                self.assertEqual(doc, {"status": "error", "error": "vm_writer_key_has_slash"})
                self.assertEqual(_read_provider_calls(p_state), [])
                self.assertFalse((vm_state / "vm-sessions" / "state.sqlite3").exists())
                self.assertNotIn(raw_key, proc.stdout)
                self.assertNotIn(raw_key, proc.stderr)

        with self.subTest(case="non-slash-invalid"):
            proc, doc, p_state, vm_state = self._run_shim_for_key("ks3a-run-invalid", b"a" * 47, run_argv)
            self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
            self.assertEqual(doc, {"status": "error", "error": "vm_writer_key_invalid"})
            self.assertEqual(_read_provider_calls(p_state), [])
            self.assertFalse((vm_state / "vm-sessions" / "state.sqlite3").exists())

    def test_keyscan3a_run_writer_mode_refuses_slash_key_without_writing_key(self):
        ke = self._load_keyless_entry()
        cfg = ke.load_vm_writer_config(self.config_dir)
        spec_path = self.root / "ks3a-mode.spec.txt"
        spec_path.write_text("synthetic prompt\n", encoding="utf-8")

        for label, raw_key in self._slash_keys():
            with self.subTest(case=label):
                self.key.chmod(0o600)
                self.key.write_bytes(raw_key + b"\n")
                self.key.chmod(0o600)
                actions = []
                cleared = []

                def fake_run_provider(argv, **kwargs):
                    action = argv[2]
                    actions.append(action)
                    if action == "exec-json" and len(actions) == 1:
                        payload = {"status": "exited", "exit_code": 0, "stdout": json.dumps({"root": "/tmp/workro-run-ks3a"})}
                        return 0, json.dumps(payload).encode("utf-8"), None
                    if action == "exec-json" and len(actions) == 2:
                        payload = {"status": "exited", "exit_code": 0, "stdout": json.dumps({"verified_claude": "/usr/local/bin/claude"})}
                        return 0, json.dumps(payload).encode("utf-8"), None
                    if action == "push":
                        return 0, b"{}", None
                    if action == "exec-json":
                        return 0, json.dumps({"status": "exited", "exit_code": 0, "stdout": ""}).encode("utf-8"), None
                    return 1, b"{}", "unexpected"

                args = ke.argparse.Namespace(
                    writer_config=cfg,
                    writer_spec=str(spec_path),
                    writer_stage=str(self.root),
                    max_turns="40",
                    suite_cmd="true",
                )
                out_buf = io.BytesIO()
                err_buf = io.StringIO()
                fake_stdout = io.TextIOWrapper(out_buf, encoding="utf-8")
                with patch.object(ke, "_run_provider", side_effect=fake_run_provider), \
                        patch.object(sys, "stdout", fake_stdout), \
                        redirect_stderr(err_buf):
                    rc = ke._run_writer_mode(
                        args=args, writer_cmd=None, provider_cmd="/bin/true",
                        pid="fake", vm_id="vm-1", remote_tar="/tmp/workro-h.tar",
                        deadline=time.monotonic() + 30.0, suite_timeout=30,
                        clear_run_claim=lambda: cleared.append(True),
                        record_cooldown_and_clear_claim=lambda *a, **kw: 3,
                    )
                    out_bytes = out_buf.getvalue()
                fake_stdout.detach()
                self.assertEqual(rc, 2, out_bytes)
                self.assertEqual(json.loads(out_bytes.decode("utf-8").strip()), {"status": "error", "error": "vm_writer_key_has_slash"})
                self.assertNotIn("exec-stdin", actions)
                self.assertNotIn("job-start", actions)
                self.assertEqual(cleared, [True])
                self.assertNotIn(raw_key, out_bytes)
                self.assertNotIn(raw_key.decode("ascii"), err_buf.getvalue())

    def test_keyscan3a_engine_vm_writer_records_slash_reason(self):
        for label, raw_key in self._slash_keys():
            with self.subTest(case=label):
                self.streams = []
                self.key.chmod(0o600)
                self.key.write_bytes(raw_key + b"\n")
                self.key.chmod(0o600)
                result = self._run()
                self.assertEqual((result.status, result.reason), ("before_submit_point", "vm_writer_key_has_slash"))
                receipt = next(row for row in self.ledger.read_events() if row["type"] == "receipt")
                self.assertEqual(receipt["state"], "before_submit_point")
                self.assertEqual(receipt["reason"], "before_submit_point:vm_writer_key_has_slash")
                self.assertEqual(self.actions, [])
                self._assert_no_push()
                self._assert_clean(key_value=raw_key)

        with self.subTest(case="run-after-acquire"):
            valid_key = b"a" * 48
            slash_key = self._slash_keys()[1][1]
            self.streams = []
            self.key.chmod(0o600)
            self.key.write_bytes(valid_key + b"\n")
            self.key.chmod(0o600)
            checks = 0

            def swap_before_run():
                nonlocal checks
                checks += 1
                if checks == 2:
                    self.key.chmod(0o600)
                    self.key.write_bytes(slash_key + b"\n")
                    self.key.chmod(0o600)
                return None

            result = self._run(pre_submit_check=swap_before_run)
            self.assertEqual(checks, 2)
            self.assertEqual((result.status, result.reason), ("failed", "vm_writer_key_has_slash"))
            receipt = next(row for row in self.ledger.read_events() if row["type"] == "receipt")
            self.assertEqual(receipt["status"], "failed")
            self.assertEqual(receipt["reason"], "vm_writer_key_has_slash")
            self.assertEqual(self.actions[-1], "delete")
            self.assertNotIn("push", self.actions)
            self.assertNotIn("exec-stdin", self.actions)
            self.assertNotIn("job-start", self.actions)
            self._assert_no_push()
            self._assert_clean(key_value=slash_key)


if __name__ == "__main__":
    unittest.main()
