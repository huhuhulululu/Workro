"""The REAL vendored providers/instabox.sh and lease.sh / instabox-api.sh (unmodified).

The service is replaced by a stub HTTP server on 127.0.0.1 started here, reached through the
scripts' own documented test transport: VM_TEST_API (loopback only) plus VM_TEST_KEY_DIR.
State and accounts live in a temporary folder. No real pool, VM or remote host.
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


REPO_ROOT = Path(__file__).resolve().parents[1]
VM_DIR = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm"
PROVIDER = VM_DIR / "providers" / "instabox.sh"
LABEL = "task-synth"
KEY = "synthkey"
REFUSALS = (401, 403, 429)
OP_CREATE = '{"id":"op_c1","state":"queued","machineId":"m_c1"}'
OP_DONE = '{"state":"succeeded","machineId":"m_c1"}'
OP_FAILED = '{"state":"failed","machineId":"m_c1"}'
MACHINE = json.dumps({"id": "m_c1", "metadata": {"legion_task": LABEL}})
NO_SECRETS = '{"secrets":[],"envSecrets":[],"directSecrets":[]}'
DEL_QUEUED = '{"id":"op_d1","state":"queued"}'
DEL_DONE = '{"id":"op_d1","state":"succeeded"}'
CONFLICT = '{"error":{"code":"operation_conflict","operationId":"op_x1"}}'
POST = "POST /machines"
GET_OP = "GET /operations/op_c1"
GET_MACHINE = "GET /machines/m_c1"
GET_SECRETS = "GET /machines/m_c1/secrets"
DELETE = "DELETE /machines/m_c1"
GET_DEL_OP = "GET /operations/op_d1"
GET_CONFLICT_OP = "GET /operations/op_x1"
CREATED = [POST, GET_OP, GET_MACHINE, GET_SECRETS]


class _Stub:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.sent = []  # (method and path, Idempotency-Key, body), same order as requests
        self.routes = {}
        self.delays = {}
        self.seen = threading.Event()
        self.release = threading.Event()

    def set(self, method, path, *responses, delay=0.0):
        self.routes[(method, path)] = list(responses)
        self.delays[(method, path)] = delay

    def answer(self, method, raw_path, idem=None, body=b""):
        path = raw_path.split("?", 1)[0]
        with self.lock:
            self.requests.append(f"{method} {path}")
            self.sent.append((f"{method} {path}", idem, body))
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
            sent = self.rfile.read(n) if n else b""
            delay, code, body = stub.answer(self.command, self.path, self.headers.get("Idempotency-Key"), sent)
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
class InstaboxProviderRealHelperTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-provider-real-")
        self.addCleanup(self._td.cleanup)
        self.root = r = Path(os.path.realpath(self._td.name))
        for d in ("home", "tmp", "state", "bin", "repo"):
            (r / d).mkdir()
        self.state = r / "state"
        self.machine_file = self.state / "machines" / "m_c1"
        keys = r / "keys"
        keys.mkdir(mode=0o700)
        keys.chmod(0o700)
        (keys / "acct1").write_text(KEY)
        (keys / "acct1").chmod(0o600)
        self.set_tier("pro")
        self.set_policy(local_only=False)
        self.set_lane("synth/repo")
        subprocess.run(["git", "init", "-q", str(r / "repo")], check=True)
        subprocess.run(["git", "-C", str(r / "repo"), "remote", "add", "origin", "https://example.invalid/synth/repo.git"],
                       check=True)
        (r / "bin" / "python3").symlink_to(sys.executable)
        self._stub_server_closed = False
        self.stub = _Stub()
        self.server = _StubServer(("127.0.0.1", 0), _handler(self.stub))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close_stub_server)
        self.env = {
            "PATH": f"{r / 'bin'}:{os.environ.get('PATH') or '/usr/bin:/bin'}",
            "HOME": str(r / "home"),
            "TMPDIR": str(r / "tmp"),
            "LANG": "C",
            "VM_TEST_API": f"http://127.0.0.1:{self.server.server_address[1]}",
            "VM_TEST_KEY_DIR": str(keys),
            "VM_STATE": str(self.state),
            "VM_SHARED": str(r / "shared.json"),
            "WORKRO_REPO_POLICY": str(r / "policy.json"),
            "WORKRO_CLOUD_LANE_FILE": str(r / "lane.md"),
            "WORKRO_INSTABOX_BIN": str(r / "no-such-cli"),
            "PROVIDER_REPO": str(r / "repo"),
            "VM_BACKOFF": "0",
            "VM_OP_MIN_INTERVAL": "0",
            "VM_OP_RETRIES": "1",
            "VM_FREE_STAGGER_SECS": "0",
        }

    def _close_stub_server(self):
        if self._stub_server_closed:
            return
        self.stub.release.set()
        self.server.shutdown()
        self.server.server_close()
        self._stub_server_closed = True

    # ---------- fixtures ----------
    def set_tier(self, tier):
        (self.root / "shared.json").write_text(json.dumps(
            {"instabox": {"accounts": [{"id": "acct1", "tier": tier, "manual_cap": 1, "key_source": "file"}]}}))

    def set_policy(self, local_only):
        (self.root / "policy.json").write_text(json.dumps({"synth/repo": {"local_only": local_only}}))

    def set_lane(self, repo):
        (self.root / "lane.md").write_text(f"| repo | note |\n|---|---|\n| {repo} | synthetic |\n")

    def reset(self):
        self.stub.requests.clear()
        self.stub.sent.clear()
        self.stub.routes.clear()
        shutil.rmtree(self.state)
        self.state.mkdir()

    def happy_create(self):
        self.stub.set("POST", "/machines", (202, OP_CREATE))
        self.stub.set("GET", "/operations/op_c1", (200, OP_DONE))
        self.stub.set("GET", "/machines/m_c1", (200, MACHINE))
        self.stub.set("GET", "/machines/m_c1/secrets", (200, NO_SECRETS))

    def run_bash(self, *args, **env):
        return subprocess.run(["bash", *args], cwd=str(self.root), env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def create(self, **env):
        return self.run_bash(str(PROVIDER), "create", "acct1", "-", "template:synth", LABEL, **env)

    def delete(self, **env):
        return self.run_bash(str(PROVIDER), "delete", "m_c1", **env)

    def lease(self, steps, **env):
        """Source the real lease.sh and run steps; the exit code is that of the last one."""
        return self.run_bash("-c", f'. "$1" || exit 99\n{steps}', "lease-test", str(VM_DIR / "lease.sh"), **env)

    def lease_create(self, **env):
        return self.lease('lease_acquire synth 0 || exit 98\nlease_vm_create "$PROVIDER_REPO"', **env)

    def slots(self):
        return sorted((self.state / "leases").glob("*/*"))

    def cooldown_until(self):
        f = self.state / "cooldown" / "acct1"
        return int(f.read_text().strip()) if f.exists() else 0

    def idem_keys(self, request):
        return [idem for name, idem, _body in self.stub.sent if name == request]

    def check(self, proc, rc, requests, machine_file=None):
        self.assertEqual(proc.returncode, rc, proc.stderr)
        self.assertEqual(self.stub.requests, requests)
        self.assertNotIn(KEY, proc.stdout + proc.stderr)
        if machine_file is not None:
            self.assertEqual(self.machine_file.exists(), machine_file)

    def assert_unknown_slot_blocks_next_acquire(self):
        slot = self.state / "leases" / "acct1" / "1.d"
        self.assertEqual(self.slots(), [slot], "the machine may exist: its slot must stay")
        self.assertEqual((slot / "sent").read_text(), "1\n")
        self.assertEqual((slot / "state").read_text(), "unknown\n")
        self.stub.requests.clear()
        self.check(self.lease("lease_acquire synth 0"), 3, [])

    # ---------- create ----------
    def test_happy_path_create_and_delete(self):
        self.happy_create()
        proc = self.create()
        self.check(proc, 0, CREATED, machine_file=True)
        self.assertEqual(proc.stdout, "m_c1\n")
        self.assertEqual(self.machine_file.read_text(), "acct1\n")
        self.assertEqual(json.loads(self.stub.sent[0][2])["metadata"]["legion_task"], LABEL)
        self.stub.requests.clear()
        self.stub.set("DELETE", "/machines/m_c1", (202, DEL_QUEUED))
        self.stub.set("GET", "/operations/op_d1", (200, '{"state":"succeeded"}'))
        self.check(self.delete(), 0, [DELETE, GET_DEL_OP], machine_file=False)

    def test_create_post_refused_leaves_no_machine_and_no_slot(self):
        for code, rc in ((429, 3), (401, 4), (403, 4)):
            for run in (self.create, self.lease_create):
                with self.subTest(code=code, run=run.__name__):
                    self.reset()
                    self.stub.set("POST", "/machines", (code, '{"error":{"code":"refused"}}'))
                    self.check(run(), rc, [POST], machine_file=False)
                    self.assertEqual(self.slots(), [])

    def test_create_poll_refusal_sends_nothing_more(self):
        for code in REFUSALS:
            with self.subTest(code=code):
                self.reset()
                self.happy_create()
                self.stub.set("GET", "/operations/op_c1", (code, "{}"), (200, OP_DONE))
                self.stub.set("DELETE", "/machines/m_c1", (202, DEL_DONE))
                self.check(self.create(), 5, [POST, GET_OP], machine_file=True)
                self.assertEqual(self.cooldown_until(), 0, "only a refused POST or DELETE cools down")

    def test_failed_check_after_create_sends_exactly_one_delete(self):
        machine = "/machines/m_c1"
        secrets = machine + "/secrets"
        held = (200, '{"secrets":["synthetic"]}')
        cases = [(machine, (code, "{}"), (202, DEL_DONE), 4) for code in REFUSALS]
        cases += [(secrets, held, (202, DEL_DONE), 4)]
        cases += [(secrets, held, (code, "{}"), 5) for code in REFUSALS]
        cases += [(machine, (403, "{}"), (code, "{}"), 5) for code in REFUSALS]
        for path, answer, deleted, rc in cases:
            with self.subTest(path=path, answer=answer[0], delete=deleted[0]):
                self.reset()
                self.happy_create()
                self.stub.set("GET", path, answer)
                self.stub.set("DELETE", machine, deleted, (202, DEL_DONE))
                before = CREATED if path == secrets else CREATED[:3]
                self.check(self.create(), rc, before + [DELETE], machine_file=rc == 5)

    def test_cooldown_after_429_blocks_next_create(self):
        self.happy_create()
        self.stub.set("POST", "/machines", (429, '{"error":{"code":"rate_limited"}}'), (202, OP_CREATE))
        before = int(time.time())
        self.check(self.create(), 3, [POST], machine_file=False)
        self.assertGreater(self.cooldown_until(), before + 5, "a 429 must leave the account cooling down")
        self.stub.requests.clear()
        self.check(self.create(), 3, [], machine_file=False)

    def test_failed_create_op_sends_exactly_one_delete(self):
        for deleted, rc in (((202, DEL_DONE), 4), ((429, "{}"), 5), ((503, "{}"), 5)):
            with self.subTest(delete=deleted[0]):
                self.reset()
                self.happy_create()
                self.stub.set("GET", "/operations/op_c1", (200, OP_FAILED))
                self.stub.set("DELETE", "/machines/m_c1", deleted, (202, DEL_DONE))
                self.check(self.create(VM_RETRIES="1"), rc, [POST, GET_OP, DELETE], machine_file=rc == 5)

    def test_unknown_create_outcomes_keep_slot(self):
        for name, answer, posts in (("500", (500, "{}"), 1), ("202_without_id", (202, '{"state":"queued"}'), 1),
                                    ("503", (503, "{}"), 3)):
            for run in (self.create, self.lease_create):
                with self.subTest(case=name, run=run.__name__):
                    self.reset()
                    self.stub.set("POST", "/machines", answer)
                    self.check(run(), 5, [POST] * posts, machine_file=False)
                    keys = self.idem_keys(POST)
                    self.assertTrue(keys[0])
                    self.assertEqual(keys, [keys[0]] * posts, "a resend must carry the same key")
                    if run == self.lease_create:
                        self.assert_unknown_slot_blocks_next_acquire()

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

    def test_post_timeout_keeps_slot(self):
        self.stub.set("POST", "/machines", (202, OP_CREATE), delay=60.0)
        for run in (self.create, self.lease_create):
            with self.subTest(run=run.__name__):
                self.stub.requests.clear()
                self.check(run(VM_HTTP_TIMEOUT="2", VM_RETRIES="1"), 5, [POST], machine_file=False)
        self.assert_unknown_slot_blocks_next_acquire()

    def test_free_tier_path_and_cooldown_after_delete(self):
        self.set_tier("free")
        self.happy_create()
        self.stub.set("DELETE", "/machines/m_c1", (202, DEL_DONE))
        before = int(time.time())
        proc = self.lease('lease_acquire synth 0 || exit 98\nlease_vm_create "$PROVIDER_REPO" || exit 97\n'
                          'cat "$VM_STATE/machines/m_c1"\nlease_vm_delete')
        after = int(time.time())
        self.check(proc, 0, [POST, GET_OP, DELETE], machine_file=False)
        self.assertTrue(json.loads(self.stub.sent[0][2])["name"].startswith("dev-"))
        self.assertTrue((self.state / "locks" / "free-stagger.ts").is_file())
        account, expiry = proc.stdout.splitlines()
        self.assertEqual(account, "acct1")
        self.assertGreater(int(expiry), after, "second line: when the machine expires")
        self.assertEqual(self.slots(), [])
        self.assertTrue(before + 600 <= self.cooldown_until() <= after + 600, self.cooldown_until())
        self.stub.requests.clear()
        self.check(self.create(), 3, [], machine_file=False)

    # ---------- delete ----------
    def run_delete(self, *answers, op="op_d1", gets=()):
        self.reset()
        self.machine_file.parent.mkdir()
        self.machine_file.write_text("acct1\n")
        self.stub.set("DELETE", "/machines/m_c1", *answers)
        if gets:
            self.stub.set("GET", f"/operations/{op}", *gets)
        return self.delete()

    def test_delete_429_sends_exactly_one_request(self):
        before = int(time.time())
        self.check(self.run_delete((429, "{}"), (202, DEL_DONE)), 5, [DELETE], machine_file=True)
        self.assertGreater(self.cooldown_until(), before)

    def test_delete_poll_429_is_terminal(self):
        proc = self.run_delete((202, DEL_QUEUED), gets=[(429, "{}"), (200, '{"state":"succeeded"}')])
        self.check(proc, 5, [DELETE, GET_DEL_OP], machine_file=True)

    def test_delete_409_conflict_then_success(self):
        proc = self.run_delete((409, CONFLICT), (202, '{"id":"op_d2","state":"succeeded"}'),
                               op="op_x1", gets=[(200, '{"state":"succeeded"}')])
        self.check(proc, 0, [DELETE, GET_CONFLICT_OP, DELETE], machine_file=False)
        keys = self.idem_keys(DELETE)
        self.assertTrue(all(keys))
        self.assertNotEqual(keys[0], keys[1], "the second delete is a new attempt")

    def test_delete_409_conflict_wait_refusal_sends_no_second_delete(self):
        for code in REFUSALS:
            with self.subTest(code=code):
                proc = self.run_delete((409, CONFLICT), (202, DEL_DONE), op="op_x1",
                                       gets=[(code, "{}"), (200, '{"state":"succeeded"}')])
                self.check(proc, 5, [DELETE, GET_CONFLICT_OP], machine_file=True)

    def test_delete_5xx_keeps_machine_file(self):
        for code, count in ((500, 1), (503, 3)):
            with self.subTest(code=code):
                self.check(self.run_delete((code, "{}")), 5, [DELETE] * count, machine_file=True)
                keys = self.idem_keys(DELETE)
                self.assertTrue(keys[0])
                self.assertEqual(keys, [keys[0]] * count, "a resend must carry the same key")

    def test_sigterm_to_process_group_during_delete_leaves_no_call_folder(self):
        self.machine_file.parent.mkdir()
        self.machine_file.write_text("acct1\n")
        self.stub.set("DELETE", "/machines/m_c1", (202, DEL_DONE), delay=60.0)
        proc = subprocess.Popen(["bash", str(PROVIDER), "delete", "m_c1"], cwd=str(self.root), env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            self.assertTrue(self.stub.seen.wait(30))
            self.assertEqual(len(list((self.root / "tmp").glob("vm-call.*"))), 1)
            os.killpg(proc.pid, signal.SIGTERM)
            _out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
        self.assertNotEqual(proc.returncode, 0, err)
        self.assertEqual(list((self.root / "tmp").glob("vm-call.*")), [])
        self.assertEqual(self.stub.requests, [DELETE])
        self.assertTrue(self.machine_file.exists(), "the delete was never confirmed")

    def test_repo_guard_refuses_without_request(self):
        self.happy_create()
        for name, local_only, lane in (("local_only", True, "synth/repo"), ("not_listed", False, "synth/other")):
            with self.subTest(case=name):
                self.set_policy(local_only)
                self.set_lane(lane)
                self.check(self.create(), 2, [], machine_file=False)


if __name__ == "__main__":
    unittest.main()
