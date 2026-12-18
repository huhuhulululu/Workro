"""Issue 361 writer lifecycle checks using the keyless CLI and local fakes."""

from __future__ import annotations

import base64
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests.test_keyless_entry import SHIM_PATH, _db_exec, _db_query, _default_provider_cfg, _make_tarball
from tests.test_vm_adapter import _init_test_git_repos, _write_fake_entry
from workro import remote_dispatch, vm_adapter

HANDLE = "lease-fixture"
JOB = "job-fixture"
PATCH = (
    b"diff --git a/value.txt b/value.txt\n--- a/value.txt\n+++ b/value.txt\n"
    b"@@ -1 +1 @@\n-base\n+candidate\n"
)
PATHS = (("job", "true", "job-kill"), ("suite", None, "suite-cancel"))


def _shim():
    spec = importlib.util.spec_from_file_location("lifecycle_entry", SHIM_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _json(doc):
    return json.dumps(doc).encode()


def _exited(code=0, stdout="", **extra):
    return 0, _json(dict(status="exited", exit_code=code, stdout=stdout, **extra)), None


class FakeProvider:
    def __init__(self, entry, root, mode="success", delete=(0, b"", None), *, wait=None, cooldown=None):
        self.entry = entry
        self.root = root
        self.state = root / "state"
        self.tar = _make_tarball(root / "base.tar", {"value.txt": b"base\n"})
        self.remote_tar = root / "staged.tar"
        self.remote_root = root / "workro-run-fixture"
        self.events = []
        self.delete = delete
        self.wait = wait
        self.cooldown = cooldown
        self.mode = mode
        self.clock = 100.0
        self.work_waits = 0
        self.suite_calls = 0
        self.verified = False
        self.child_running = False
        self.fixture = _default_provider_cfg()
        self.provider_path = root / "provider-fixture"
        self.provider_path.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        self.provider_path.chmod(0o700)

    def claims(self):
        return _db_query(self.state, "SELECT * FROM run_claim")

    def _record(self, event):
        self.events.append(event)
        with (self.root / "events").open("a", encoding="utf-8") as stream:
            print(event, file=stream)

    def __call__(self, argv, *, deadline, cap_s=None, cwd=None, **unused):
        if self.clock >= deadline:
            return None, b"", "provider_timeout"
        if argv[1] == "--list":
            return 0, b"fakeprov\n", None
        action, *args = argv[2:]
        if action == "accounts":
            return 0, b"fixture\n", None
        if action in ("caps", "slots"):
            return 0, _json(self.fixture[action]), None
        if action == "create":
            return 0, _json({"vm_id": "machine-fixture"}), None
        if action == "push":
            self._record(action)
            self.remote_tar.write_bytes((Path(cwd) / args[1]).read_bytes())
            return 0, b"", None
        if action == "exec-json":
            tokens = shlex.split(args[-1])
            if tokens[1:4] == ["python3", "-c", self.entry._REMOTE_EXTRACT_AND_RUN_PY]:
                self.suite_calls += 1
                self._record("suite")
                if self.mode == "signal":
                    os.kill(os.getpid(), signal.SIGTERM)
                    raise AssertionError("the shim did not handle SIGTERM")
                if self.mode == "exception":
                    raise RuntimeError("synthetic provider exception")
                if self.mode == "timeout":
                    self.clock = deadline
                    return 0, _json({"status": "timeout", "timed_out": True}), None
                if self.mode == "lost_response":
                    return None, b"", "exec_failed"
                if self.mode == "retry" or (self.mode == "transient" and self.suite_calls == 1):
                    return None, b"", "spawn_failed"
                if self.mode in ("verify_mutates", "exact_bytes", "oversize", "missing_patch", "empty_patch",
                                 "suite_output", "managed_suite_child"):
                    return self._local(tokens[3], str(self.remote_tar), *tokens[5:])
                return _exited({"writer_failure": 7, "verify_failure": 3}.get(self.mode, 0))
            code = tokens[5]
            if code == getattr(self.entry, "_REMOTE_CANCEL_SUITE_PY", None):
                self._record("suite-cancel")
                if self.cooldown and self.cooldown[0] == "suite-cancel":
                    return 4, _json({"http_status": self.cooldown[1]}), None
                self.clock += cap_s
                return _exited()
            if code == self.entry._REMOTE_WRITER_SETUP_PY:
                self._record("setup")
                if self.mode in ("verify_mutates", "exact_bytes", "oversize", "suite_child", "setsid_child"):
                    result = self._local(code, str(self.remote_tar))
                    self.remote_root = Path(json.loads(json.loads(result[1])["stdout"])["root"])
                    return result
                return _exited(stdout=json.dumps({"root": str(self.remote_root)}))
            if code == self.entry._REMOTE_WRITER_CLEANUP_PY:
                self._record("cleanup")
                if self.cooldown and self.cooldown[0] == "cleanup":
                    return 4, _json({"http_status": self.cooldown[1]}), None
                return _exited(stdout='{"writer_status_read": true}')
            if self.mode in ("status_hint", "exit_124", "writer_failure"):
                expected = {"status_hint": 7, "exit_124": 124, "writer_failure": 7}[self.mode]
                if tokens[-1] == str(expected):
                    return _exited(expected)
            self.verified = True
            self._record("verify")
            if self.mode in ("verify_mutates", "exact_bytes", "oversize", "suite_child", "setsid_child"):
                return self._local(code, *tokens[6:])
            if self.mode in ("verify_failure", "writer_failure"):
                return _exited(3 if self.mode == "verify_failure" else 7, '{"writer_status_read": true}')
            return _exited(stdout=json.dumps({"patch_b64": base64.b64encode(PATCH).decode()}))
        if action == "job-start":
            self._record(action)
            if self.mode in ("verify_mutates", "exact_bytes", "oversize", "child", "suite_child", "setsid_child"):
                code, *params = shlex.split(args[-1])[5:]
                result = self._child_wrapper(code, *params) if self.mode == "child" else self._local(code, *params)
                self.writer_exit = json.loads(result[1])["exit_code"]
            return 0, _json({"job_id": JOB}), None
        if action == "job-wait":
            if "job-kill" in self.events:
                self._record("kill-wait")
                return 0, _json({"status": "killed", "job_id": JOB}), None
            self._record(action)
            self.work_waits += 1
            if self.wait is not None:
                return self.wait
            if self.mode == "signal":
                os.kill(os.getpid(), signal.SIGTERM)
                raise AssertionError("the shim did not handle SIGTERM")
            if self.mode == "exception":
                raise RuntimeError("synthetic provider exception")
            if self.mode == "timeout":
                self.clock = deadline
                return None, b"", "provider_timeout"
            if self.mode == "retry" or (self.mode == "transient" and self.work_waits == 1):
                return 5, _json({"status": "error", "error": "synthetic provider detail"}), None
            if self.mode == "writer_failure":
                return 7, _json({"status": "exited", "job_id": JOB, "exit_code": 7}), None
            if self.mode in ("exit_124", "transport_124"):
                return (124 if self.mode == "transport_124" else 0), _json(
                    {"status": "exited", "job_id": JOB, "exit_code": 124},
                ), None
            if self.mode == "missing_job_id":
                return 0, _json({"status": "exited", "exit_code": 0}), None
            if self.mode == "status_hint":
                # The provider finished the job with an exit failure while the writer-side
                # result suggests success. CLI exit zero only means the query succeeded.
                return 0, _json({"status": "exited", "job_id": JOB, "exit_code": 7}), None
            code = getattr(self, "writer_exit", 0)
            return 0, _json({"status": "exited", "job_id": JOB, "exit_code": code}), None
        if action == "delete":
            self._record("delete_with_claim" if self.claims() else "delete_after_clear")
            rc, raw, failure = self.delete
            if self.mode == "timeout" and cap_s:
                self.clock += cap_s
            if rc == 0 and not raw:
                self.end_local_child()
                self.child_running = False
            return rc, raw, failure
        if action == "list":
            self._record(action)
            if argv[1] == "instabox":
                return 0, b"", None
            return 0, _json(self.fixture["list"]["doc"]), None
        if action == "job-kill":
            self._record(action)
            if self.mode == "timeout":
                self.clock += cap_s
            return 0, b"", None
        raise AssertionError(action)

    def _local(self, code, *args):
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, *args], capture_output=True, timeout=5,
            env={"PATH": os.defpath, "TMPDIR": str(self.root)},
        )
        if result.returncode < 0:
            return 0, _json({"status": "killed", "signal": -result.returncode}), None
        return _exited(result.returncode, result.stdout.decode(), stderr=result.stderr.decode())

    def end_local_child(self):
        marker = self.root / "remaining-child"
        if marker.exists():
            pid = int(marker.read_text())
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            marker.unlink()

    def _child_wrapper(self, code, *args):
        # Model a successful writer with a remaining process in its process group.
        # The test advances the wrapper clock without sleeping. VM deletion ends the child.
        for name in ("work", "home", "tmp"):
            (self.remote_root / name).mkdir(parents=True, exist_ok=True)
        self.child_running = True
        read_fd, child_stdout = os.pipe()
        try:
            with os.fdopen(read_fd, 'rb') as stream:
                processes = [SimpleNamespace(pid=4231, poll=lambda: 0, wait=lambda: 0),
                             SimpleNamespace(stdout=stream, stderr=None, wait=lambda: 0, poll=lambda: 0)]
                if not hasattr(self.entry, "_REMOTE_CAPTURE_PY"):
                    processes[1].stdout = io.BytesIO()
                clock = iter(range(10000))
                with patch.object(sys, "argv", ["wrapper", *args]), \
                        patch.object(subprocess, "Popen", side_effect=processes), \
                        patch.object(threading, "Thread", return_value=SimpleNamespace(start=lambda: None, join=lambda _: None)), \
                        patch.object(os, "killpg"), patch.object(signal, "signal"), \
                        patch("time.monotonic", side_effect=lambda: next(clock)), patch("time.sleep"):
                    try:
                        exec(compile(code, "<VM writer wrapper>", "exec"), {})
                    except SystemExit as done:
                        return _exited(done.code)
        finally:
            os.close(child_stdout)
        raise AssertionError("writer wrapper did not return a status")

    def cli(self, *argv, real_signals=False, managed=False):
        out = io.BytesIO()
        stream = io.TextIOWrapper(out, encoding="utf-8", write_through=True)
        env = {"PROVIDER_CMD": str(self.provider_path), "PROVIDER_REPO": str(self.root),
               "VM_STATE": str(self.state)}
        if managed:
            env["WORKRO_VM_WRITER_RUN"] = "1"
        with patch.object(signal, "signal", wraps=signal.signal if real_signals else None), \
                redirect_stdout(stream), patch.object(self.entry, "_run_provider", side_effect=self), \
                patch.object(self.entry, "_repo_allowed", return_value=True), \
                patch.dict(os.environ, env, clear=True), \
                patch("time.monotonic", side_effect=lambda: self.clock), patch("time.sleep"):
            rc = self.entry.main(argv)
        return rc, json.loads(out.getvalue())

    def acquire(self):
        rc, doc = self.cli("acquire")
        if rc != 0:
            raise AssertionError((rc, doc))
        self.handle = doc["handle"]

    def run(self, *, writer="true", suite="true", real_signals=False):
        self.acquire()
        args = ["--tarball", str(self.tar), "--suite-cmd", suite, "--timeout", "5"]
        if writer is not None:
            args += ["--writer-cmd", writer]
        return self.cli("run", self.handle, *args, real_signals=real_signals, managed=writer is None)


def _run_signal_child(root, path):
    provider = FakeProvider(_shim(), Path(root), mode="signal")
    raise SystemExit(provider.run(real_signals=True, writer=None if path == "suite" else "true")[0])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = config_test_dir()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.entry = _shim()

    def fake(self, label, **options):
        root = self.root / label
        root.mkdir(mode=0o700)
        return FakeProvider(self.entry, root, **options)

    def assert_deleted_before_clear(self, provider):
        self.assertIn("delete_with_claim", provider.events)
        self.assertNotIn("delete_after_clear", provider.events)
        self.assertEqual(provider.claims(), [])

    def test_l1_unconfirmed_delete_retains_claim_and_reason(self):
        for label, result, reason in (
            ("error", (5, b'{"error":"synthetic provider detail"}', None), "delete_unconfirmed"),
            ("timeout", (None, b"", "provider_timeout"), "delete_timeout"),
            ("unknown", (0, b'{"status":"unknown"}', None), "delete_unconfirmed"),
        ):
            for path, writer, _ in PATHS:
                with self.subTest(delete=label, path=path):
                    provider = self.fake(f"{label}-{path}", delete=result)
                    _, doc = provider.run(writer=writer)
                    self.assertIn("delete_with_claim", provider.events)
                    self.assertEqual(len(provider.claims()), 1)
                    self.assertEqual(doc.get("error"), reason)
                    self.assertNotIn("synthetic provider detail", json.dumps(doc))

    def test_l1_reconcile_checks_authoritative_provider_after_failed_delete(self):
        for path, writer, _ in PATHS:
            with self.subTest(path=path):
                provider = self.fake(path, delete=(5, b"", None))
                provider.run(writer=writer)
                # A dead owner permits inspection. Only the provider can establish absence.
                with patch.object(self.entry, "_is_pid_dead", return_value=True):
                    provider.fixture["list"]["doc"] = {"authoritative": False, "machines": []}
                    rc, doc = provider.cli("reconcile")
                    self.assertIn("list", provider.events)
                    self.assertNotEqual(rc, 0, doc)
                    self.assertEqual(len(provider.claims()), 1)
                    provider.fixture["list"]["doc"]["authoritative"] = True
                    rc, doc = provider.cli("reconcile")
                self.assertEqual((rc, doc["status"]), (0, "reconciled"))
                self.assertEqual(provider.claims(), [])

    def test_reconcile_run_claim_uses_provider_account_pattern(self):
        for label, account, expected in (
            ("valid", "_fixture", (0, "reconciled")),
            ("invalid", "f" * 33, (5, "reservation_invalid")),
        ):
            with self.subTest(label=label):
                provider = self.fake(label, delete=(5, b"", None))
                provider.run()
                _db_exec(provider.state, "UPDATE slot SET provider = ?, account = ?", ("instabox", account))
                with patch.object(self.entry, "_is_pid_dead", return_value=True):
                    rc, doc = provider.cli("reconcile")
                self.assertEqual((rc, doc.get("reason") or doc.get("status")), expected)
                self.assertEqual("list" in provider.events, label == "valid")

    def test_l2_every_regular_exit_deletes_before_clear(self):
        for mode, expected in (("success", ("exited", 0)), ("writer_failure", ("exited", 7)),
                               ("verify_failure", ("exited", 3)), ("timeout", ("timeout", None))):
            for path, writer, _ in PATHS:
                with self.subTest(path=path, outcome=mode):
                    provider = self.fake(f"{mode}-{path}", mode=mode)
                    _, doc = provider.run(writer=writer)
                    self.assert_deleted_before_clear(provider)
                    self.assertEqual((doc["status"], doc.get("exit_code")), expected)

    def test_suite_cancel_reports_cooldown_exit_status(self):
        for http, expected_rc in ((429, 3), (401, 4), (403, 4)):
            with self.subTest(http=http):
                provider = self.fake(str(http), mode="timeout", cooldown=("suite-cancel", http))
                rc, doc = provider.run(writer=None)
                self.assertEqual((rc, doc["error"], doc["http_status"]),
                                 (expected_rc, "provider_cooldown_triggered", http))
                self.assertEqual(provider.events, ["push", "suite", "suite-cancel"])
                self.assertTrue(doc["teardown_pending"])

    def test_run_delete_reports_cooldown_exit_status(self):
        for http, expected_rc in ((429, 3), (401, 4), (403, 4)):
            with self.subTest(http=http):
                provider = self.fake(str(http), delete=(4, _json({"http_status": http}), None))
                rc, doc = provider.run()
                self.assertEqual((rc, doc["error"], doc.get("http_status")),
                                 (expected_rc, "provider_cooldown_triggered", http))
                self.assertEqual(provider.events[-1], "delete_with_claim")
                self.assertEqual(provider.claims()[0]["teardown_reason"], "delete_cooldown")

    def test_l2_exception_deletes_before_clear(self):
        for path, writer, cancel in PATHS:
            with self.subTest(path=path):
                provider = self.fake(path, mode="exception")
                with self.assertRaisesRegex(RuntimeError, "synthetic provider exception"):
                    provider.run(writer=writer)
                self.assert_deleted_before_clear(provider)
                self.assertLess(provider.events.index(cancel), provider.events.index("delete_with_claim"))

    def test_l2_signal_in_child_deletes_before_clear(self):
        code = "from tests.test_s9_vm_lifecycle import _run_signal_child; import sys; _run_signal_child(*sys.argv[1:])"
        for path, _, cancel in PATHS:
            with self.subTest(path=path):
                root = self.root / path
                root.mkdir(mode=0o700)
                child = subprocess.run([sys.executable, "-B", "-c", code, str(root), path],
                                       capture_output=True, timeout=5)
                self.assertEqual(child.returncode, 128 + signal.SIGTERM, child.stderr)
                events = (root / "events").read_text().splitlines()
                self.assertIn("delete_with_claim", events)
                self.assertLess(events.index(cancel), events.index("delete_with_claim"))
                self.assertEqual(_db_query(root / "state", "SELECT * FROM run_claim"), [])

    def test_l3_verification_that_changes_candidate_is_refused(self):
        provider = self.fake("changed", mode="verify_mutates")
        _, doc = provider.run(writer="printf 'candidate\\n' > value.txt",
                              suite="grep -qx candidate value.txt && printf 'other\\n' > value.txt")
        self.assertEqual(doc.get("error"), "verified_patch_mismatch", doc)
        self.assertFalse(doc.get("stdout"))

    def test_l3_suite_stdout_must_match_its_tree_change(self):
        expected = self.expected_patch()
        for label, output in (("exact", expected), ("different", PATCH)):
            with self.subTest(output=label):
                provider = self.fake(label, mode="exact_bytes")
                payload = shlex.quote(json.dumps({"patch_b64": base64.b64encode(output).decode()}))
                _, doc = provider.run(writer=None, suite=f"printf 'candidate\\n' > value.txt; printf '%s\\n' {payload}")
                if label == "different":
                    self.assertEqual(doc.get("error"), "verified_patch_mismatch", doc)
                    self.assertFalse(doc.get("stdout"))
                else:
                    received = base64.b64decode(json.loads(doc["stdout"])["patch_b64"], validate=True)
                    self.assertEqual(received, expected)
                    self.assertEqual(hashlib.sha256(received).digest(), hashlib.sha256(expected).digest())

    @staticmethod
    def expected_patch():
        before = hashlib.sha1(b"blob 5\0base\n").hexdigest()
        after = hashlib.sha1(b"blob 10\0candidate\n").hexdigest()
        return PATCH.replace(b"--- a/value.txt", f"index {before}..{after} 100644\n--- a/value.txt".encode())

    def test_l3_exact_patch_bytes_and_digest(self):
        provider = self.fake("exact", mode="exact_bytes")
        _, doc = provider.run(writer="printf 'candidate\\n' > value.txt", suite="grep -qx candidate value.txt")
        self.assertEqual((doc["status"], doc["exit_code"]), ("exited", 0), doc)
        exported = base64.b64decode(json.loads(doc["stdout"])["patch_b64"], validate=True)
        # The file hashes in the index header are part of the exact binary diff.
        expected = self.expected_patch()
        self.assertEqual(exported, expected)
        self.assertEqual(hashlib.sha256(exported).digest(), hashlib.sha256(expected).digest())

    def test_l4_patch_size_cap_refuses_before_any_apply(self):
        patch_b64 = base64.b64encode(PATCH + b"x" * (512 * 1024)).decode()
        bare, base, sha = _init_test_git_repos(self.root)
        with patch.object(vm_adapter, "_apply_patch_to_stage", wraps=vm_adapter._apply_patch_to_stage) as apply_patch:
            result = vm_adapter.export_and_push_vm_commit(
                base_repo=base, base_sha=sha, branch_out="workro/lifecycle",
                push_url=str(bare), patch_b64=patch_b64,
            )
        self.assertEqual(result.reason, "patch_too_large")
        apply_patch.assert_not_called()

    def test_l4_oversize_tree_diff_is_refused_on_both_paths(self):
        mutate = "python3 -c \"open('value.txt', 'w').write('x' * 530000 + '\\n')\""
        for path, writer, _ in PATHS:
            with self.subTest(path=path):
                provider = self.fake(path, mode="oversize")
                _, doc = provider.run(writer=mutate if writer else None, suite="true" if writer else mutate)
                self.assertEqual(doc.get("error"), "patch_too_large", doc)
                self.assertFalse(doc.get("stdout"))

    def test_l4_managed_suite_stdout_uses_run_output_budget(self):
        for size in (800_000, vm_adapter.MAX_OUTPUT_LIMIT + 1):
            with self.subTest(size=size):
                provider = self.fake(str(size), mode="suite_output")
                code = f"import sys; sys.stdout.write('x' * {size})"
                _, doc = provider.run(writer=None, suite=f"python3 -c {shlex.quote(code)}")
                if size > vm_adapter.MAX_OUTPUT_LIMIT:
                    self.assertEqual(doc.get("error"), "output_overflow")
                    self.assertTrue(doc.get("truncated"))
                else:
                    self.assertEqual((doc["status"], doc.get("exit_code")), ("exited", 0), doc.get("error"))
                    self.assertEqual(len(doc["stdout"]), size)
                    self.assertEqual(doc["stdout"].count("x"), size)
                self.assert_deleted_before_clear(provider)

    def test_l4_managed_suite_rejects_oversize_claimed_patch_within_output_budget(self):
        provider = self.fake("claimed", mode="suite_output")
        code = """
import base64, json
patch = b'x' * (512 * 1024 + 1)
print(json.dumps({'patch_b64': base64.b64encode(patch).decode()}))
"""
        _, doc = provider.run(writer=None, suite=f"python3 -c {shlex.quote(code)}")
        self.assertEqual(doc.get("error"), "patch_too_large")
        self.assertFalse(doc.get("stdout"))
        self.assert_deleted_before_clear(provider)

    def test_l5_missing_or_empty_writer_patch_cannot_succeed(self):
        bare, base, sha = _init_test_git_repos(self.root)
        for label, stdout, path in (("absent", "", "suite"), ("empty", '{"patch_b64":""}', "job"),
                                    ("empty-text", '{"patch":""}', "suite")):
            with self.subTest(patch=label, path=path):
                root = self.root / label
                root.mkdir(mode=0o700)
                cfg, _, _ = _write_fake_entry(root, [
                    (0, json.dumps({"status": "leased", "handle": HANDLE})),
                    (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": stdout})),
                    (0, json.dumps({"status": "released"})),
                ])
                writer = vm_adapter.VMWriterAdapter(lease_adapter=vm_adapter.VMLeaseAdapter(config_dir=cfg))
                result = writer.execute(
                    vm_adapter.Attempt("instabox-vm", "job", 1, sha, 200, 100), task={"task_text": "Edit value"},
                    branch_out="workro/lifecycle", base_repo=base, push_url=str(bare), now_fn=lambda: 110,
                    extra_run_args=["--suite-cmd", "true"] + (["--writer-cmd", "true"] if path == "job" else []),
                )
                self.assertEqual(result.status, "failed")
                self.assertTrue(result.released)

    def test_l6_provider_job_exit_wins_over_writer_status_hint(self):
        provider = self.fake("hint", mode="status_hint")
        _, doc = provider.run()
        self.assertEqual((doc["status"], doc.get("exit_code")), ("exited", 7), doc)
        self.assertFalse(provider.verified)
        self.assertFalse(doc.get("stdout"))

    def test_l6_transport_timeout_and_missing_job_id_never_complete(self):
        for mode, error in (("transport_124", None), ("missing_job_id", "job_wait_failed")):
            with self.subTest(mode=mode):
                provider = self.fake(mode, mode=mode)
                _, doc = provider.run()
                self.assertFalse(provider.verified)
                self.assertIn("job-kill", provider.events)
                self.assertEqual(doc.get("error") or None, error)
                self.assert_deleted_before_clear(provider)

    def test_l6_reported_exit_124_is_distinct_from_transport_timeout(self):
        provider = self.fake("exit", mode="exit_124")
        _, doc = provider.run()
        self.assertEqual((doc["status"], doc.get("exit_code"), doc.get("timed_out")), ("exited", 124, False))
        self.assertFalse(provider.verified)
        self.assertNotIn("job-kill", provider.events)

    def test_job_wait_egress_denial_is_terminal(self):
        for label, payload in (("flag", {"egress_denied": True}), ("error", {"error": "synthetic denial"})):
            with self.subTest(payload=label):
                provider = self.fake(label, wait=(2, _json(payload), None))
                rc, doc = provider.run()
                self.assertEqual((provider.work_waits, rc, doc["error"]), (1, 2, "egress_denied"))
                self.assert_deleted_before_clear(provider)

    def test_job_wait_transport_timeout_with_explicit_error_is_retried_as_error(self):
        provider = self.fake("error", wait=(124, _json({"status": "error", "error": "synthetic detail"}), None))
        rc, doc = provider.run()
        self.assertEqual((provider.work_waits, rc, doc["error"]), (3, 4, "job_wait_failed"))
        self.assertFalse(doc.get("timed_out"))
        self.assert_deleted_before_clear(provider)

    def test_writer_sigkill_cleanup_reports_cooldown_exit_status(self):
        wait_result = 0, _json({"status": "exited", "job_id": JOB, "exit_code": -signal.SIGKILL}), None
        for http, expected_rc in ((429, 3), (401, 4), (403, 4)):
            with self.subTest(http=http):
                provider = self.fake(str(http), wait=wait_result, cooldown=("cleanup", http))
                rc, doc = provider.run()
                self.assertEqual((rc, doc["error"], doc["http_status"]),
                                 (expected_rc, "provider_cooldown_triggered", http))
                self.assertEqual(provider.events[-1], "cleanup")
                self.assertTrue(doc["teardown_pending"])

    def test_writer_finish_resets_ignored_signal_before_reraising(self):
        expected_stderr = b"synthetic writer diagnostic"
        (self.root / "writer.log").write_bytes(expected_stderr)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", self.entry._REMOTE_WRITER_FINISH_PY,
             str(self.root), "true", str(-signal.SIGPIPE)],
            capture_output=True, timeout=5,
        )
        self.assertEqual((proc.returncode, proc.stderr), (-signal.SIGPIPE, expected_stderr))

    def test_writer_finish_flushes_stderr_and_falls_back_to_signal_exit_code(self):
        expected_stderr = b"synthetic writer diagnostic"
        (self.root / "writer.log").write_bytes(expected_stderr)
        stderr = io.BytesIO()
        flushed = []
        args = ["wrapper", str(self.root), "true", str(-signal.SIGTERM)]
        with (
            io.TextIOWrapper(stderr, encoding="utf-8") as stream,
            patch.object(sys, "argv", args),
            patch.object(sys, "stderr", stream),
            patch.object(signal, "signal"),
            patch.object(os, "kill", side_effect=lambda *_: flushed.append(stderr.getvalue())),
        ):
            with self.assertRaises(SystemExit) as stopped:
                exec(compile(self.entry._REMOTE_WRITER_FINISH_PY, "<VM writer finish>", "exec"), {})
        with self.subTest(check="flush"):
            self.assertEqual(flushed, [expected_stderr])
        with self.subTest(check="exit status"):
            self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)

    def test_l7_remaining_child_does_not_hold_the_result_or_slot(self):
        provider = self.fake("child", mode="child")
        _, doc = provider.run()
        self.assertEqual((doc["status"], doc.get("exit_code")), ("exited", 0), doc)
        self.assertTrue(doc.get("stdout"))
        self.assert_deleted_before_clear(provider)
        self.assertFalse(provider.child_running)

    def test_l7_setsid_writer_child_and_suite_child_cannot_hold_output_open(self):
        child_code = """
import os, signal, sys
read_fd, ready_fd = os.pipe()
if os.fork() == 0:
    os.close(read_fd)
    os.setsid()
    with open(sys.argv[1], 'w') as fp:
        fp.write(str(os.getpid()))
    os.write(ready_fd, b'1')
    signal.pause()
    os._exit(0)
os.close(ready_fd)
assert os.read(read_fd, 1) == b'1'
"""
        for mode in ("setsid_child", "suite_child", "managed_suite_child"):
            with self.subTest(mode=mode):
                provider = self.fake(mode, mode=mode)
                marker = provider.root / "remaining-child"
                self.addCleanup(provider.end_local_child)
                fork = f"python3 -c {shlex.quote(child_code)} {shlex.quote(str(marker))}"
                writer = "printf 'candidate\\n' > value.txt"
                if mode == "setsid_child":
                    writer += f"; {fork}"
                if mode == "managed_suite_child":
                    _, doc = provider.run(writer=None, suite=f"{fork} && printf 'suite ok' && printf 'suite diagnostic' >&2")
                    self.assertEqual(doc.get("stdout"), "suite ok", doc)
                    self.assertEqual(doc.get("stderr"), "suite diagnostic", doc)
                else:
                    _, doc = provider.run(writer=writer, suite=fork if mode == "suite_child" else "true")
                self.assertEqual((doc["status"], doc.get("exit_code")), ("exited", 0), doc)
                self.assertTrue(doc.get("stdout"))
                self.assert_deleted_before_clear(provider)
                self.assertFalse(marker.exists())

    def test_l8_wait_error_retries_and_exhaustion_tears_down(self):
        for mode, count, exit_code in (("transient", 2, 0), ("retry", 3, None)):
            with self.subTest(mode=mode):
                provider = self.fake(mode, mode=mode)
                _, doc = provider.run()
                self.assertEqual(provider.work_waits, count)
                self.assertEqual(doc.get("exit_code"), exit_code)
                if mode == "retry":
                    self.assertEqual(doc.get("error"), "job_wait_failed")
                    self.assertLess(provider.events.index("job-kill"), provider.events.index("delete_with_claim"))
                self.assert_deleted_before_clear(provider)

    def test_l9_outer_timeout_leaves_time_for_entry_teardown(self):
        cfg, _, _ = _write_fake_entry(self.root, [])
        for path, writer, cancel in PATHS:
            with self.subTest(path=path):
                provider = self.fake(path, mode="timeout")
                provider.acquire()
                lease = remote_dispatch._VMWriterRunLease(config_dir=cfg)
                args = ["--tarball", str(provider.tar), "--suite-cmd", "true"]
                if writer is not None:
                    args += ["--writer-cmd", writer]

                def run_entry(argv, timeout, env, *unused, **kwargs):
                    self.assertEqual(argv[1:], ["run", provider.handle, *args, "--timeout", "5"])
                    start = provider.clock
                    rc, doc = provider.cli(*argv[1:], managed=env.get("WORKRO_VM_WRITER_RUN") == "1")
                    self.assertLess(provider.clock - start, timeout)
                    return rc, _json(doc), None

                options = {"writer": True} if self.entry.__dict__.get("WRITER_RUN_ENV") else {}
                with patch.object(vm_adapter, "_run_capped_detail", side_effect=run_entry):
                    result = lease.run(vm_adapter.LeaseResult("leased", handle=provider.handle), args,
                                       suite_timeout=5, run_overhead_s=0, **options)
                self.assertTrue(result.timed_out, result)
                self.assertLess(provider.events.index(cancel), provider.events.index("delete_with_claim"))
                self.assert_deleted_before_clear(provider)

    def test_l8_suite_only_retries_safe_failures_and_never_replays_a_lost_response(self):
        for mode, attempts, error in (("transient", 2, ""), ("retry", 3, "spawn_failed"),
                                      ("lost_response", 1, "exec_failed")):
            with self.subTest(mode=mode):
                provider = self.fake(mode, mode=mode)
                _, doc = provider.run(writer=None)
                self.assertEqual(provider.suite_calls, attempts)
                self.assertEqual(doc.get("error"), error)
                if mode == "lost_response":
                    self.assertIn("suite-cancel", provider.events)
                    self.assertLess(provider.events.index("suite-cancel"), provider.events.index("delete_with_claim"))
                self.assert_deleted_before_clear(provider)
