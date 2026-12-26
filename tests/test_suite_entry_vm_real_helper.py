"""suite-entry.sh against the REAL vendored lease.sh / instabox-api.sh (unmodified).

The service is replaced by a stub HTTP server on 127.0.0.1 started here, reached through the
helper's own documented test transport: VM_TEST_API (loopback only) plus VM_TEST_KEY_DIR.
Only ssh/scp are fakes (shared with test_suite_entry_vm). No real pool, VM or remote host.
"""

import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tests.test_suite_entry_vm import FAKE_SCP, FAKE_SSH, VM_PYTHON


REPO_ROOT = Path(__file__).resolve().parents[1]
SUITE_ENTRY = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "suite-entry.sh"
OP_CREATE = '{"id":"op_c1","state":"queued","machineId":"m_c1"}'
OP_DONE = '{"state":"succeeded","machineId":"m_c1"}'
MACHINE = '{"id":"m_c1","sshHost":"vm-host-synth","sshUser":"synthuser"}'
DEL_QUEUED = '{"id":"op_d1","state":"queued"}'
CONFLICT = '{"error":{"code":"operation_conflict","operationId":"op_x1"}}'


class _Stub:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.routes = {}
        self.delays = {}
        self.seen = threading.Event()
        self.release = threading.Event()

    def set(self, method, path, *responses, delay=0.0):
        self.routes[(method, path)] = list(responses)
        self.delays[(method, path)] = delay

    def answer(self, method, raw_path):
        path = raw_path.split("?", 1)[0]
        with self.lock:
            self.requests.append(f"{method} {path}")
            queue = self.routes.get((method, path))
            if not queue:
                return 0.0, 500, "{}"
            resp = queue.pop(0) if len(queue) > 1 else queue[0]
            delay = self.delays.get((method, path), 0.0)
        if method == "DELETE":
            self.seen.set()
        code, body = resp
        return delay, code, body


def _handler(stub):
    class H(BaseHTTPRequestHandler):
        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            delay, code, body = stub.answer(self.command, self.path)
            if delay:
                stub.release.wait(timeout=delay)
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = _do

        def log_message(self, *_a):
            pass

    return H


class _StubServer(ThreadingHTTPServer):
    daemon_threads = False  # server_close() joins the request threads

    def handle_error(self, request, client_address):
        # Every request error passes here, also one raised while the request is still being read.
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


@unittest.skipUnless(shutil.which("curl") and shutil.which("jq") and shutil.which("git"),
                     "real helper needs curl, jq and git")
class SuiteEntryRealHelperTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-suite-real-")
        self.root = Path(os.path.realpath(self._td.name))
        r = self.root
        for d in ("home", "tmp", "state", "bin", "vm-bin", "vm-home", "vm-tmp", "stub", "repo"):
            (r / d).mkdir()
        self.st = r / "stub"
        self.slot = r / "state" / "suite-entry" / "slot"
        self.marker = self.slot / "retained"
        keys = r / "keys"
        keys.mkdir(mode=0o700)
        keys.chmod(0o700)
        (keys / "acct1").write_text("synthkey")
        (keys / "acct1").chmod(0o600)
        (r / "shared.json").write_text(json.dumps(
            {"instabox": {"accounts": [{"id": "acct1", "tier": "pro", "manual_cap": 1, "key_source": "file"}]}}))
        (r / "policy.json").write_text(json.dumps({"synth/repo": {"local_only": False}}))
        (r / "lane.md").write_text("| repo | note |\n|---|---|\n| synth/repo | synthetic |\n")
        subprocess.run(["git", "init", "-q", str(r / "repo")], check=True)
        subprocess.run(["git", "-C", str(r / "repo"), "remote", "add", "origin", "https://example.invalid/synth/repo.git"],
                       check=True)
        self.key = r / "id_synth"
        self.key.write_text("synthetic-not-a-key\n")
        self.key.chmod(0o600)
        (r / "bin" / "python3").symlink_to(sys.executable)
        if VM_PYTHON:
            (r / "vm-bin" / "python3").symlink_to(VM_PYTHON)
        sys_path = os.environ.get("PATH") or "/usr/bin:/bin"
        subs = {"__ST__": str(self.st), "__HOST__": "vm-host-synth", "__USER__": "synthuser",
                "__VMHOME__": str(r / "vm-home"), "__VMTMP__": str(r / "vm-tmp"),
                "__VMPATH__": f"{r / 'vm-bin'}:{sys_path}"}
        for name, text in (("scp", FAKE_SCP), ("ssh", FAKE_SSH)):
            for k, v in subs.items():
                text = text.replace(k, v)
            (r / "bin" / name).write_text(text)
            (r / "bin" / name).chmod(0o755)
        self.tarball = r / "tree.tar"
        subprocess.run(["tar", "-cf", str(self.tarball), "-C", str(r / "repo"), "."], check=True)
        self._stub_server_closed = False
        self.stub = _Stub()
        self.server = _StubServer(("127.0.0.1", 0), _handler(self.stub))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.env = {
            "PATH": f"{r / 'bin'}:{sys_path}",
            "HOME": str(r / "home"),
            "TMPDIR": str(r / "tmp"),
            "LANG": "C",
            "VM_TEST_API": f"http://127.0.0.1:{self.server.server_address[1]}",
            "VM_TEST_KEY_DIR": str(keys),
            "VM_STATE": str(r / "state"),
            "VM_SHARED": str(r / "shared.json"),
            "WORKRO_REPO_POLICY": str(r / "policy.json"),
            "WORKRO_CLOUD_LANE_FILE": str(r / "lane.md"),
            "WORKRO_VM_REPO": str(r / "repo"),
            "WORKRO_VM_SSH_KEY": str(self.key),
            "WORKRO_VM_PRECREATE_WAIT_SECS": "0",
        }

    def _close_stub_server(self):
        if self._stub_server_closed:
            return
        self.stub.release.set()
        self.server.shutdown()
        self.server.server_close()
        self._stub_server_closed = True

    def tearDown(self):
        self._close_stub_server()
        self._td.cleanup()

    def happy_create(self):
        self.stub.set("POST", "/machines", (202, OP_CREATE))
        self.stub.set("GET", "/operations/op_c1", (200, OP_DONE))
        self.stub.set("GET", "/machines/m_c1", (200, MACHINE))

    def run_entry(self, cmd="true", timeout_arg=None):
        args = ["bash", str(SUITE_ENTRY), "--tarball", str(self.tarball), "--suite-cmd", cmd]
        if timeout_arg:
            args += ["--timeout", timeout_arg]
        return subprocess.run(args, cwd=str(self.root), env=self.env, capture_output=True, text=True, timeout=150)

    def reset_state(self):
        self.stub.requests.clear()
        shutil.rmtree(self.root / "state", ignore_errors=True)
        (self.root / "state").mkdir()

    def cooldown_until(self):
        f = self.root / "state" / "cooldown" / "acct1"
        return int(f.read_text().strip()) if f.exists() else 0

    def need_vm_python(self):
        if not VM_PYTHON:
            self.skipTest("no local python with tarfile data filter to act as the fake VM python")

    def assert_no_ids(self, stderr):
        for token in ("m_c1", "vm-host-synth", "synthuser"):
            self.assertNotIn(token, stderr)

    # ---------- happy path ----------
    def test_happy_path_real_create_poll_get_delete(self):
        self.need_vm_python()
        self.happy_create()
        self.stub.set("DELETE", "/machines/m_c1", (202, DEL_QUEUED))
        self.stub.set("GET", "/operations/op_d1", (200, '{"state":"succeeded"}'))
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.stub.requests, ["POST /machines", "GET /operations/op_c1", "GET /machines/m_c1",
                                              "DELETE /machines/m_c1", "GET /operations/op_d1"])
        self.assertFalse(self.slot.exists())

    # ---------- create ----------
    def test_create_post_refused_clears_marker_without_delete(self):
        for code in (429, 403, 401):
            with self.subTest(code=code):
                self.stub.requests.clear()
                shutil.rmtree(self.root / "state", ignore_errors=True)
                (self.root / "state").mkdir()
                self.stub.set("POST", "/machines", (code, '{"error":{"code":"refused"}}'))
                proc = self.run_entry()
                self.assertEqual(proc.returncode, 30, proc.stderr)
                self.assertEqual(self.stub.requests, ["POST /machines"])
                self.assertFalse(self.marker.exists())
                self.assertFalse(self.slot.exists())

    def test_create_poll_refusal_stops_all_requests(self):
        """Ruling: after any 401/403/429 nothing more is sent, not even the cleanup DELETE."""
        for code in (429, 403, 401):
            with self.subTest(code=code):
                self.reset_state()
                self.stub.set("POST", "/machines", (202, OP_CREATE))
                self.stub.set("GET", "/operations/op_c1", (code, "{}"), (200, OP_DONE))
                self.stub.set("DELETE", "/machines/m_c1", (202, '{"id":"op_d1","state":"succeeded"}'))
                t0 = time.monotonic()
                proc = self.run_entry()
                self.assertLess(time.monotonic() - t0, 20, "a refusal must end the run, not back off and retry")
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertEqual(self.stub.requests, ["POST /machines", "GET /operations/op_c1"])
                self.assertIn("留给服务端到期自动删除", proc.stderr)
                self.assertTrue(self.marker.exists(), "machine left to server-side expiry, marker kept")
                self.assert_no_ids(proc.stderr)

    def test_get_phase_refusal_stops_all_requests(self):
        for code in (429, 403, 401):
            with self.subTest(code=code):
                self.reset_state()
                self.stub.set("POST", "/machines", (202, OP_CREATE))
                self.stub.set("GET", "/operations/op_c1", (200, OP_DONE))
                self.stub.set("GET", "/machines/m_c1", (code, "{}"), (200, MACHINE))
                self.stub.set("DELETE", "/machines/m_c1", (202, '{"id":"op_d1","state":"succeeded"}'))
                proc = self.run_entry()
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertEqual(self.stub.requests, ["POST /machines", "GET /operations/op_c1", "GET /machines/m_c1"])
                self.assertTrue(self.marker.exists())
                self.assertIn("留给服务端到期自动删除", proc.stderr)
                self.assert_no_ids(proc.stderr)

    def test_cooldown_written_after_429(self):
        self.stub.set("POST", "/machines", (429, '{"error":{"code":"rate_limited"}}'))
        before = int(time.time())
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertGreater(self.cooldown_until(), before, "a 429 must leave the account cooling down")
        self.stub.requests.clear()
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertEqual(self.stub.requests, [], "cooling account is not asked again")
        self.assertIn("冷却", proc.stderr)

    def test_failed_create_op_sends_exactly_one_delete(self):
        """Item 1: the helper's own create cleanup must not DELETE inside the create runner."""
        cases = (((429, "{}"), 33, True), ((503, "{}"), 33, True),
                 ((202, '{"id":"op_d1","state":"succeeded"}'), 30, False))
        for resp, rc, kept in cases:
            with self.subTest(delete=resp[0]):
                self.reset_state()
                self.stub.set("POST", "/machines", (202, OP_CREATE))
                self.stub.set("GET", "/operations/op_c1", (200, '{"state":"failed","machineId":"m_c1"}'))
                self.stub.set("DELETE", "/machines/m_c1", resp, (202, '{"id":"op_d1","state":"succeeded"}'))
                proc = self.run_entry()
                self.assertEqual(proc.returncode, rc, proc.stderr)
                self.assertEqual(self.stub.requests.count("DELETE /machines/m_c1"), 1, self.stub.requests)
                self.assertEqual(self.marker.exists(), kept)
                self.assert_no_ids(proc.stderr)

    def test_unknown_create_outcomes_keep_marker(self):
        cases = {"post_503": [(503, "{}")], "post_500": [(500, "{}")],
                 "202_without_id": [(202, '{"state":"queued"}')]}
        for name, post in cases.items():
            with self.subTest(case=name):
                self.reset_state()
                self.stub.set("POST", "/machines", *post)
                proc = self.run_entry()
                self.assertIn(proc.returncode, (30, 33), proc.stderr)
                self.assertEqual(self.stub.requests, ["POST /machines"], "no blind second POST")
                self.assertTrue(self.marker.exists(), "create outcome unknown: marker must stay")

    def connect_stub(self, data):
        sock = socket.create_connection(self.server.server_address, timeout=10)
        self.addCleanup(sock.close)
        # Closing sends a reset, so the stand-in's next read or write fails every time.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        sock.sendall(data)
        return sock

    def test_delayed_request_disconnect_cleans_up_without_stderr(self):
        self.stub.set("GET", "/broken", (200, None))
        self.stub.set("POST", "/machines", (202, OP_CREATE), delay=60.0)
        # Any other request error is still printed; the stand-in hangs up only after printing it.
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.connect_stub(b"GET /broken HTTP/1.1\r\n\r\n").recv(1), b"")
        self.assertIn("AttributeError", err.getvalue())

        before = set(threading.enumerate())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            # Gone before the headers are complete. Connections are accepted in order, so this one
            # has reached its request thread once the next request is recorded.
            self.connect_stub(b"POST /machines HTTP/1.1\r\n").close()
            client = self.connect_stub(b"POST /machines HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
            deadline = time.monotonic() + 10
            while "POST /machines" not in self.stub.requests and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn("POST /machines", self.stub.requests)
            # Held here: server_close() forgets the threads it joined and never lists daemon ones.
            request_threads = set(threading.enumerate()) - before
            self.assertTrue(request_threads, "the delayed request must still be waiting")
            client.close()
            t0 = time.monotonic()
            self._close_stub_server()
            self.assertLess(time.monotonic() - t0, 5.0, "stub server close must finish quickly")
            self.assertEqual([t for t in request_threads if t.is_alive()], [])
        self.assertEqual(err.getvalue(), "")

    def test_post_timeout_keeps_marker(self):
        self.stub.set("POST", "/machines", (202, OP_CREATE), delay=60.0)
        t0 = time.monotonic()
        proc = self.run_entry(timeout_arg="20")
        self.assertLess(time.monotonic() - t0, 50)
        # deadline hit during create; the delete cannot be confirmed without a machine id, so 33 wins
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertIn("超过总时限", proc.stderr)
        self.assertEqual(self.stub.requests, ["POST /machines"])
        self.assertTrue(self.marker.exists(), "POST may have taken effect: marker must stay")

    def test_free_tier_path_and_back_to_back_cooldown(self):
        self.need_vm_python()
        (self.root / "shared.json").write_text(json.dumps(
            {"instabox": {"accounts": [{"id": "acct1", "tier": "free", "manual_cap": 1, "key_source": "file"}]}}))
        self.happy_create()
        self.stub.set("DELETE", "/machines/m_c1", (202, '{"id":"op_d1","state":"succeeded"}'))
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.stub.requests[-1], "DELETE /machines/m_c1")
        self.assertFalse(self.slot.exists())
        self.assertGreater(self.cooldown_until(), int(time.time()) + 60, "free tier cools down after a delete")
        self.stub.requests.clear()
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertEqual(self.stub.requests, [])
        self.assertIn("冷却", proc.stderr)
        self.assertNotIn("acct1", proc.stderr)

    # ---------- delete ----------
    def run_with_delete(self, *delete, gets=(), op="op_d1"):
        self.need_vm_python()
        self.happy_create()
        self.stub.set("DELETE", "/machines/m_c1", *delete)
        if gets:
            self.stub.set("GET", f"/operations/{op}", *gets)
        proc = self.run_entry()
        self.assert_no_ids(proc.stderr)
        return proc, self.stub.requests[3:]

    def test_delete_429_sends_exactly_one_request(self):
        proc, reqs = self.run_with_delete((429, "{}"), (202, DEL_QUEUED))
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertEqual(reqs, ["DELETE /machines/m_c1"])
        self.assertTrue(self.marker.exists())

    def test_delete_poll_429_is_terminal(self):
        proc, reqs = self.run_with_delete((202, DEL_QUEUED), gets=[(429, "{}"), (200, '{"state":"succeeded"}')])
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertEqual(reqs, ["DELETE /machines/m_c1", "GET /operations/op_d1"])
        self.assertTrue(self.marker.exists())

    def test_delete_409_conflict_then_success(self):
        proc, reqs = self.run_with_delete((409, CONFLICT), (202, '{"id":"op_d2","state":"succeeded"}'),
                                          gets=[(200, '{"state":"succeeded"}')], op="op_x1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(reqs, ["DELETE /machines/m_c1", "GET /operations/op_x1", "DELETE /machines/m_c1"])
        self.assertFalse(self.slot.exists())

    def test_delete_409_conflict_wait_refusal_sends_no_second_delete(self):
        for code in (429, 401, 403):
            with self.subTest(code=code):
                self.reset_state()
                proc, reqs = self.run_with_delete((409, CONFLICT), gets=[(code, "{}"), (200, '{"state":"succeeded"}')],
                                                  op="op_x1")
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertEqual(reqs, ["DELETE /machines/m_c1", "GET /operations/op_x1"])
                self.assertTrue(self.marker.exists())

    def test_delete_failure_is_not_resent(self):
        for first in ((500, "{}"), (503, "{}")):
            with self.subTest(code=first[0]):
                self.stub.requests.clear()
                shutil.rmtree(self.root / "state", ignore_errors=True)
                (self.root / "state").mkdir()
                proc, reqs = self.run_with_delete(first, (202, '{"id":"op_d1","state":"succeeded"}'))
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertEqual(reqs, ["DELETE /machines/m_c1"])
                self.assertTrue(self.marker.exists())

    def test_signal_to_process_group_during_delete_does_not_cancel_it(self):
        self.need_vm_python()
        self.happy_create()
        self.stub.set("DELETE", "/machines/m_c1", (202, '{"id":"op_d1","state":"succeeded"}'), delay=2.0)
        proc = subprocess.Popen(["bash", str(SUITE_ENTRY), "--tarball", str(self.tarball), "--suite-cmd", "true"],
                                cwd=str(self.root), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
        try:
            self.assertTrue(self.stub.seen.wait(60))
            os.killpg(proc.pid, signal.SIGTERM)
            os.killpg(proc.pid, signal.SIGINT)
            _out, err = proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self.stub.requests.count("DELETE /machines/m_c1"), 1)
        self.assertFalse(self.marker.exists(), "delete completed and was confirmed despite the signals")


if __name__ == "__main__":
    unittest.main()
