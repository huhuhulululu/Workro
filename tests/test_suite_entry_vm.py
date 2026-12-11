"""Tests for vendor/legacy/scripts/vm/suite-entry.sh using fakes only (no real lease pool, VM or host)."""

import io
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

from tests.synthetic_shapes import private_ipv4


REPO_ROOT = Path(__file__).resolve().parents[1]
SUITE_ENTRY = REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "suite-entry.sh"
ONE_MIB = 1024 * 1024
FAKE_HOST = "vm-host-synth"
FAKE_USER = "synthuser"


def _has_data_filter(exe):
    if not exe:
        return False
    try:
        r = subprocess.run([exe, "-I", "-c", "import tarfile,sys; sys.exit(0 if hasattr(tarfile,'data_filter') else 1)"],
                           capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _find_vm_python():
    """The fake VM's python3: any local interpreter with tarfile data filter (the VM is a separate host)."""
    cands = [os.environ.get("WORKRO_TEST_VM_PYTHON"), sys.executable]
    cands += [shutil.which(n) for n in ("python3.14", "python3.13", "python3.12", "python3.11", "python3")]
    for c in cands:
        if c and _has_data_filter(c):
            return c
    return None


VM_PYTHON = _find_vm_python()

FAKE_LEASE = r'''
_ST="__ST__"
. "__API__"
# Fast-test stub only; the real vm_repo_guard is exercised in test_suite_entry_vm_real_helper.py.
vm_repo_guard() { _log guard; return 0; }
_log() { printf '%s\n' "$1" >> "$_ST/lease.log"; }
_mode() { cat "$_ST/$1.mode" 2>/dev/null || printf 'ok'; }
lease_acquire() {
  _log acquire
  [ "$(_mode acquire)" = fail ] && return 3
  LEASE_ACCOUNT=$(cat "$_ST/account.val" 2>/dev/null || echo acct-free-1); LEASE_SLOT=1; LEASE_OWNER="own-$$"
  LEASE_DIR="$_ST/lease-dir"; mkdir -p "$LEASE_DIR"; printf '%s\n' "$$" > "$LEASE_DIR/pid"
  return 0
}
lease_vm_create() {
  local m n
  env | grep '^VM_' | sort > "$_ST/vmop.create"
  m=$(_mode create)
  _log "create"
  case "$m" in
    http401|http403|http429) VM_CODE="${m#http}"; return 4 ;;
    hang) sleep 30; return 0 ;;
    twice) vm_call acct-free-1 POST /machines; vm_call acct-free-1 POST /machines; return 5 ;;
    noisy)
      printf 'm_synth_7\n' > "$LEASE_DIR/vm_id"; printf '1\n' > "$LEASE_DIR/sent"
      head -c 20000 /dev/zero | tr '\0' 'x' >&2; echo >&2
      echo "fake-lease: late line for m_synth_7 account acct-free-1" >&2
      VM_CODE=500; return 5 ;;
    unknown) printf '1\n' > "$LEASE_DIR/sent"; VM_CODE=500; return 5 ;;
    api)
      vm_call acct-free-1 POST /machines; printf 'm_synth_1\n' > "$LEASE_DIR/vm_id"
      vm_wait_op acct-free-1 op_synth_1 queued m_synth_1
      [ "${VM_OP_STATE:-}" = succeeded ] && { LEASE_SSH_HOST="__HOST__"; return 0; }
      [ "${VM_OP_STATE:-}" = failed ] && { _lease_create_cleanup; return $?; }
      return 5 ;;
  esac
  n=$(( $(cat "$_ST/seq" 2>/dev/null || echo 0) + 1 )); printf '%s\n' "$n" > "$_ST/seq"
  _vmid=$(cat "$_ST/vmid.val" 2>/dev/null || printf 'm_synth_%s' "$n")
  _host=$(cat "$_ST/host.val" 2>/dev/null || printf '%s' "__HOST__")
  printf '%s\n' "$_vmid" > "$LEASE_DIR/vm_id"
  echo "fake-lease: created $_vmid reachable at $_host" >&2
  VM_CODE=202
  case "$(_mode host)" in
    none|body|vmid) LEASE_SSH_HOST="" ;;
    *) LEASE_SSH_HOST="$_host" ;;
  esac
  return 0
}
vm_call() {
  local f n line
  f="$_ST/resp.$2"
  if [ -f "$f" ]; then
    _log "req:$2"
    n=$(( $(cat "$_ST/n.$2" 2>/dev/null || echo 0) + 1 )); printf '%s\n' "$n" > "$_ST/n.$2"
    line=$(sed -n "${n}p" "$f"); [ -n "$line" ] || line=$(tail -n 1 "$f")
    VM_CODE="${line%% *}"; VM_BODY="${line#* }"; VM_RETRY_AFTER=1
    return 0
  fi
  # The DELETE request of the non-api delete modes: not logged, so lease.log keeps its old shape.
  if [ "$2" = DELETE ]; then VM_CODE=202; VM_BODY='{}'; return 0; fi
  _log "get"
  VM_CODE=200
  case "$(_mode host)" in
    body) VM_BODY='{"sshHost":"''' + private_ipv4(10, 9, 8, 7) + r'''","sshUser":"__USER__"}' ;;
    vmid) VM_BODY="{\"sshHost\":\"$(cat "$LEASE_DIR/vm_id")\"}" ;;
    *) VM_BODY='{}' ;;
  esac
  return 0
}
lease_vm_delete() {
  local m
  env | grep '^VM_' | sort > "$_ST/vmop.delete"
  m=$(_mode delete)
  # Like the real helper, every non-api delete goes out as a request first (so the go-silent check sees it).
  if [ "$m" != api ]; then
    vm_call "$LEASE_ACCOUNT" DELETE "/machines/$(cat "$LEASE_DIR/vm_id" 2>/dev/null)" || return 2
  fi
  if [ "$m" = api ]; then
    # Mirrors _lease_vm_delete_body in lease.sh: one DELETE, one more only after a 409 conflict wait ends.
    local id rc drc
    id=$(cat "$LEASE_DIR/vm_id")
    vm_mutate "$LEASE_ACCOUNT" DELETE "/machines/$id" "" idem-1 "$id"; rc=$?
    [ "$rc" = 2 ] && return 2
    vm_apply_delete "$LEASE_ACCOUNT" "$id" 1; drc=$?
    if [ "$drc" = 9 ]; then
      vm_mutate "$LEASE_ACCOUNT" DELETE "/machines/$id" "" idem-2 "$id"; rc=$?
      [ "$rc" = 2 ] && return 2
      vm_apply_delete "$LEASE_ACCOUNT" "$id" 0; drc=$?
    fi
    [ "$drc" = 0 ] && rm -rf "$LEASE_DIR"
    return "$drc"
  fi
  case "$m" in
    slow_fail) _log delete_start; sleep 2; _log delete; return 5 ;;
    hang) _log delete_start; sleep 30; return 0 ;;
    slow_ok) _log delete_start; sleep 2; _log delete; rm -rf "$LEASE_DIR"; return 0 ;;
    http429) _log delete; VM_CODE=429; echo "fake-lease: 429 deleting $(cat "$LEASE_DIR/vm_id" 2>/dev/null)" >&2; return 5 ;;
    fail) _log delete; return 5 ;;
  esac
  _log delete
  rm -rf "$LEASE_DIR"
  return 0
}
lease_release() { _log release; rm -rf "$LEASE_DIR"; return 0; }
# Mirrors lease.sh _lease_create_cleanup: on a failed create op the helper deletes by itself.
_lease_create_cleanup() { _log create_cleanup; lease_vm_delete && return 4; return 5; }
'''

FAKE_SCP = r'''#!/bin/sh
printf '%s\n' "$*" >> "__ST__/scp.log"
printf '%s\0' "$@" > "__ST__/scp.argv"
env > "__ST__/scp-env.log"
while [ $# -gt 0 ]; do
  case "$1" in -o|-P|-i|-F) shift 2 ;; --) shift; break ;; -*) shift ;; *) break ;; esac
done
if [ "$(cat __ST__/scp.mode 2>/dev/null)" = fail ]; then
  echo "fake-scp: lost connection to __USER__@__HOST__" >&2
  exit 1
fi
cp "$1" "__VMHOME__/${2#*:}"
'''

FAKE_SSH = r'''#!/bin/sh
printf '%s\n' "$*" >> "__ST__/ssh.log"
printf '%s\0' "$@" > "__ST__/ssh.argv"
env > "__ST__/ssh-env.log"
while [ $# -gt 0 ]; do
  case "$1" in -o|-p|-i|-F) shift 2 ;; -n|-T) shift ;; --) shift; break ;; -*) shift ;; *) break ;; esac
done
_cmd="$2"
case "$(cat __ST__/ssh.mode 2>/dev/null)" in
  silent_zero) exit 0 ;;
  connect_fail) echo "ssh: connect to host __HOST__ as __USER__ (m_synth_1): Connection refused" >&2; exit 255 ;;
  hang) : > "__ST__/ssh.started"; sleep 30; exit 0 ;;
  split_host)
    # One newline-free stderr block over 8 KiB ending in the first 9 bytes of the host; the rest comes later.
    _h="__HOST__"; _a=$(head -c 9000 /dev/zero | tr '\0' A)
    printf '%s%s' "$_a" "$(printf %s "$_h" | cut -c1-9)" >&2; sleep 0.5
    printf '%sB\n' "$(printf %s "$_h" | cut -c10-)" >&2; exit 255 ;;
  gated_stderr)
    exec python3 "__ST__/ssh_script.py" ;;
esac
cd "__VMHOME__" || exit 255
PATH="__VMPATH__" HOME="__VMHOME__" TMPDIR="__VMTMP__" CLOUD_TOKEN=synth-vm-val /bin/sh -c "$_cmd"
'''


class SuiteEntryVMTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-suite-entry-")
        self.root = Path(os.path.realpath(self._td.name))
        self.st = self.root / "stub"
        self.bin = self.root / "bin"
        self.vm_bin = self.root / "vm-bin"
        self.vm_home = self.root / "vm-home"
        self.vm_tmp = self.root / "vm-tmp"
        self.state = self.root / "state"
        for d in (self.st, self.bin, self.vm_bin, self.vm_home, self.vm_tmp, self.state,
                  self.root / "home", self.root / "tmp"):
            d.mkdir(parents=True)
        self.slot = self.state / "suite-entry" / "slot"
        self.marker = self.slot / "retained"
        self.key = self.root / "id_synth"
        self.key.write_text("synthetic-not-a-key\n")
        self.key.chmod(0o600)
        (self.bin / "python3").symlink_to(sys.executable)
        if VM_PYTHON:
            (self.vm_bin / "python3").symlink_to(VM_PYTHON)
        sys_path = os.environ.get("PATH") or "/usr/bin:/bin"
        subs = {"__ST__": str(self.st), "__HOST__": FAKE_HOST, "__USER__": FAKE_USER,
                "__VMHOME__": str(self.vm_home), "__VMTMP__": str(self.vm_tmp),
                "__VMPATH__": f"{self.vm_bin}:{sys_path}",
                "__API__": str(REPO_ROOT / "vendor" / "legacy" / "scripts" / "vm" / "instabox-api.sh")}
        self.lease_sh = self.root / "fake-lease.sh"
        for path, text in ((self.lease_sh, FAKE_LEASE), (self.bin / "scp", FAKE_SCP), (self.bin / "ssh", FAKE_SSH)):
            for k, v in subs.items():
                text = text.replace(k, v)
            path.write_text(text)
            path.chmod(0o755)
        self.tarball = self.make_tar("tree.tar", {"marker.txt": b"synthetic-exported-tree\n"})

    def tearDown(self):
        self._td.cleanup()

    # ---------- helpers ----------
    def need_vm_python(self):
        if not VM_PYTHON:
            self.skipTest("no local python with tarfile data filter to act as the fake VM python")

    def mode(self, name, value):
        (self.st / f"{name}.mode").write_text(value)

    def make_tar(self, name, files, extra=()):
        path = self.root / name
        with tarfile.open(path, "w") as tf:
            for rel, data in files.items():
                info = tarfile.TarInfo(rel)
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))
            for info in extra:
                tf.addfile(info)
        return path

    def env(self, extra=None):
        env = {
            "PATH": f"{self.bin}:{os.environ.get('PATH') or '/usr/bin:/bin'}",
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root / "tmp"),
            "LANG": "C",
            "VM_STATE": str(self.state),
            "WORKRO_VM_SSH_KEY": str(self.key),
            "WORKRO_VM_SSH_USER": FAKE_USER,
            "WORKRO_VM_PRECREATE_WAIT_SECS": "0",
            "WORKRO_SUITE_TEST_ONLY_LEASE_SH": str(self.lease_sh),
            "WORKRO_VM_REPO": str(self.root),
            "VM_TEST_API": "http://127.0.0.1:9",
            "SSH_AUTH_SOCK": str(self.root / "agent.sock"),
        }
        env.update(extra or {})
        return {k: v for k, v in env.items() if v is not None}

    def run_entry(self, cmd="cat marker.txt", tarball=None, extra_env=None, timeout_arg=None, binary=False):
        args = ["bash", str(SUITE_ENTRY), "--tarball", str(tarball or self.tarball), "--suite-cmd", cmd]
        if timeout_arg:
            args += ["--timeout", timeout_arg]
        return subprocess.run(args, cwd=str(self.root), env=self.env(extra_env),
                              capture_output=True, text=not binary, timeout=60)

    def popen_entry(self, cmd="cat marker.txt", extra_env=None, binary=False):
        return subprocess.Popen(["bash", str(SUITE_ENTRY), "--tarball", str(self.tarball), "--suite-cmd", cmd],
                                cwd=str(self.root), env=self.env(extra_env), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=not binary, start_new_session=True)

    def _run_gated_stderr_steps(self, chunks, extra_env=None, chunk_size=4096):
        """Stream chunks on FAKE_SSH stderr with zero-sleep FIFO barriers between steps.

        Returns (per_step_stderr, full_stderr, returncode). Each step's stderr is captured after
        suite-entry has processed every sub-chunk of that step and before the next step is written."""
        go_fifo = self.st / "go.fifo"
        if go_fifo.exists():
            go_fifo.unlink()
        os.mkfifo(go_fifo)
        chunks_path = self.st / "ssh_chunks.bin"
        with open(chunks_path, "wb") as f:
            for c in chunks:
                f.write(len(c).to_bytes(4, "big"))
                f.write(c)
        (self.st / "ssh_script.py").write_text(
            "import os, sys\n"
            f"with open({str(chunks_path)!r}, 'rb') as cf, open({str(go_fifo)!r}, 'rb', buffering=0) as go:\n"
            "    def write_all(fd, data):\n"
            "        view = memoryview(data)\n"
            "        while view:\n"
            "            view = view[os.write(fd, view):]\n"
            "    while True:\n"
            "        hdr = cf.read(4)\n"
            "        if not hdr:\n"
            "            break\n"
            "        data = cf.read(int.from_bytes(hdr, 'big'))\n"
            f"        for i in range(0, len(data), {chunk_size}):\n"
            f"            write_all(2, data[i : i + {chunk_size}])\n"
            "            write_all(1, b'c')\n"
            "            if go.read(1) != b'g':\n"
            "                sys.exit(2)\n"
            "        write_all(1, b'd')\n"
            "        if go.read(1) != b'g':\n"
            "            sys.exit(2)\n"
            "sys.exit(255)\n"
        )
        self.mode("ssh", "gated_stderr")
        go_r = os.open(go_fifo, os.O_RDONLY | os.O_NONBLOCK)
        go_w = os.open(go_fifo, os.O_WRONLY)
        proc = self.popen_entry(extra_env=extra_env, binary=True)
        step_errs = []
        seen_err = bytearray()
        try:
            for _ in chunks:
                err = self._recv_gated_step(proc, go_w)
                step_errs.append(err)
                seen_err.extend(err)
                os.write(go_w, b"g")
            _out, err_tail = proc.communicate(timeout=30)
            seen_err.extend(err_tail)
        finally:
            os.close(go_w)
            os.close(go_r)
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate(timeout=10)
        return step_errs, bytes(seen_err), proc.returncode

    def _recv_gated_step(self, proc, go_w, timeout_s=20.0):
        out_fd = proc.stdout.fileno()
        err_fd = proc.stderr.fileno()
        err_chunks = []
        deadline = time.monotonic() + timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.fail(f"timed out waiting for sync byte; stderr bytes={len(b''.join(err_chunks))}")
            rlist, _, _ = select.select([out_fd, err_fd], [], [], rem)
            if err_fd in rlist:
                chunk = os.read(err_fd, 65536)
                if chunk:
                    err_chunks.append(chunk)
            if out_fd in rlist:
                b = os.read(out_fd, 1)
                if not b:
                    while True:
                        r2, _, _ = select.select([err_fd], [], [], 0.2)
                        if not r2:
                            break
                        c = os.read(err_fd, 65536)
                        if not c:
                            break
                        err_chunks.append(c)
                    self.fail(f"stdout EOF during gated sync; stderr={b''.join(err_chunks)!r}")
                if b == b"c":
                    os.write(go_w, b"g")
                elif b == b"d":
                    while True:
                        r2, _, _ = select.select([err_fd], [], [], 0)
                        if not r2:
                            break
                        c = os.read(err_fd, 65536)
                        if not c:
                            break
                        err_chunks.append(c)
                    return b"".join(err_chunks)
                else:
                    self.fail(f"unexpected sync byte {b!r}")

    def lease_log(self):
        p = self.st / "lease.log"
        return p.read_text().split() if p.exists() else []

    def wait_for(self, pred, timeout_s=15.0):
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.05)
        return pred()

    def assert_clean_end(self):
        self.assertFalse(self.slot.exists(), "slot must be released after a confirmed delete")

    # ---------- transfer / sentinel / exit codes ----------
    def test_pass_runs_suite_and_deletes_vm(self):
        self.need_vm_python()
        proc = self.run_entry("cat marker.txt && echo suite-passed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("synthetic-exported-tree", proc.stdout)
        self.assertIn("suite-passed", proc.stdout)
        self.assertNotIn("__WORKRO_SUITE_RC_", proc.stdout + proc.stderr)
        self.assertEqual(self.lease_log(), ["acquire", "create", "delete"])
        self.assertEqual(list(self.vm_home.iterdir()), [])
        self.assert_clean_end()

    def test_suite_exit_code_propagates(self):
        self.need_vm_python()
        for code in (1, 7):
            with self.subTest(code=code):
                proc = self.run_entry(f"echo out; echo err >&2; exit {code}")
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertIn("err", proc.stdout)
                self.assert_clean_end()

    def test_suite_code_equal_to_infra_code_reported_as_32(self):
        self.need_vm_python()
        for code in (30, 33, 124):
            with self.subTest(code=code):
                if (self.st / "lease.log").exists():
                    (self.st / "lease.log").unlink()
                proc = self.run_entry(f"exit {code}")
                self.assertEqual(proc.returncode, 32, proc.stderr)
                self.assertIn(f"suite exited {code}", proc.stderr)
                self.assertEqual(self.lease_log(), ["acquire", "create", "delete"], "the VM was still deleted")
                self.assert_clean_end()

    def test_stdout_capped_at_1_mib(self):
        self.need_vm_python()
        proc = self.run_entry("python3 -c 'import sys; sys.stdout.write(\"A\" * (1536 * 1024))'", binary=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(proc.stdout), ONE_MIB)

    def test_missing_or_forged_sentinel_never_exits_0(self):
        self.need_vm_python()
        self.mode("ssh", "silent_zero")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.mode("ssh", "exec")
        forged = "printf '__WORKRO_SUITE_RC_0000=0__\\n' >&2; exit 5"
        proc = self.run_entry(forged)
        self.assertEqual(proc.returncode, 5, proc.stderr)

    def test_timeout_exits_124_and_deletes(self):
        self.need_vm_python()
        ready = self.root / "suite-started"
        proc = self.run_entry(f"touch '{ready}'; sleep 60", timeout_arg="8")
        self.assertEqual(proc.returncode, 124, proc.stderr)
        self.assertTrue(ready.exists(), "the deadline must have hit while the suite was running")
        self.assertEqual(self.lease_log(), ["acquire", "create", "delete"])
        self.assert_clean_end()

    def test_overall_deadline_spans_steps(self):
        self.mode("create", "hang")
        start = time.monotonic()
        proc = self.run_entry(extra_env={"WORKRO_VM_PRECREATE_WAIT_SECS": "2"}, timeout_arg="4")
        elapsed = time.monotonic() - start
        self.assertEqual(proc.returncode, 124, proc.stderr)
        # Deterministic: the create step was handed only what was left after the 2 s wait (not the full 4 s).
        self.assertLessEqual(int(self.vmop("create")["VM_OP_DEADLINE"]), 2)
        self.assertLess(elapsed, 30, "a hung create must still end at the single deadline")

    def test_precreate_wait_inside_deadline(self):
        proc = self.run_entry(extra_env={"WORKRO_VM_PRECREATE_WAIT_SECS": "30"}, timeout_arg="1")
        self.assertEqual(proc.returncode, 124, proc.stderr)
        self.assertEqual(self.lease_log(), [])
        self.assert_clean_end()

    def test_upload_failure_exits_31_and_redacts(self):
        self.mode("scp", "fail")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 31, proc.stderr)
        self.assertNotIn(FAKE_HOST, proc.stderr)
        self.assertNotIn(FAKE_USER, proc.stderr)
        self.assertEqual(self.lease_log()[-1], "delete")
        self.assert_clean_end()

    # ---------- state model ----------
    def test_marker_present_at_start_exits_30_without_create(self):
        self.slot.mkdir(parents=True)
        (self.slot / "pid").write_text("999999\n")
        self.marker.write_text("retained\n")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertIn("1 个占位处于保留状态", proc.stderr)
        self.assertEqual(self.lease_log(), [])
        self.assertTrue(self.marker.exists())

    def test_dead_pid_slot_without_marker_is_reclaimed_live_one_is_busy(self):
        self.need_vm_python()
        self.slot.mkdir(parents=True)
        (self.slot / "pid").write_text(f"{os.getpid()}\n")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertIn("占位忙", proc.stderr)
        self.assertEqual(self.lease_log(), [])
        dead = subprocess.Popen(["true"])
        dead.wait()
        (self.slot / "pid").write_text(f"{dead.pid}\n")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assert_clean_end()

    def test_create_http_codes_exit_30_without_retry(self):
        for code in ("401", "403", "429"):
            with self.subTest(code=code):
                log = self.st / "lease.log"
                if log.exists():
                    log.unlink()
                self.mode("create", f"http{code}")
                proc = self.run_entry()
                self.assertEqual(proc.returncode, 30, proc.stderr)
                self.assertIn(f"http={code}", proc.stderr)
                self.assertEqual(self.lease_log(), ["acquire", "create", "release"])
                self.assert_clean_end()

    def test_create_unconfirmed_delete_keeps_marker_exit_33(self):
        self.mode("create", "unknown")
        self.mode("delete", "fail")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertTrue(self.marker.exists())

    def api(self, method, *responses):
        (self.st / f"resp.{method}").write_text("".join(r + "\n" for r in responses))

    def requests(self):
        return [x for x in self.lease_log() if x.startswith("req:")]

    def test_create_poll_401_403_429_is_terminal(self):
        for code in ("401", "403", "429"):
            with self.subTest(code=code):
                for f in self.st.glob("*"):
                    if f.is_file():
                        f.unlink()
                shutil.rmtree(self.slot, ignore_errors=True)
                self.mode("create", "api")
                self.api("POST", '202 {"id":"op_synth_1","state":"queued","machineId":"m_synth_1"}')
                self.api("GET", f"{code} {{}}", '200 {"state":"succeeded"}')
                t0 = time.monotonic()
                proc = self.run_entry()
                self.assertLess(time.monotonic() - t0, 20, "refusal ends the run without backing off")
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertIn(f"HTTP {code}", proc.stderr)
                self.assertIn("退避", proc.stderr)
                self.assertEqual(self.requests(), ["req:POST", "req:GET"], "no request after a terminal poll code")
                self.assertNotIn("delete", self.lease_log())
                self.assertTrue(self.marker.exists())

    def test_create_poll_noticing_deadline_exits_124(self):
        self.mode("create", "api")
        self.api("POST", '202 {"id":"op_synth_1","state":"queued","machineId":"m_synth_1"}')
        self.api("GET", '200 {"state":"running"}')
        proc = self.run_entry(timeout_arg="10")
        self.assertEqual(proc.returncode, 124, proc.stderr)
        self.assertEqual(self.lease_log()[-1], "delete")
        self.assert_clean_end()

    def test_get_phase_401_403_429_sends_nothing_more(self):
        for code in ("401", "403", "429"):
            with self.subTest(code=code):
                for f in self.st.glob("*"):
                    if f.is_file():
                        f.unlink()
                shutil.rmtree(self.slot, ignore_errors=True)
                self.mode("host", "none")
                self.api("GET", f"{code} {{}}", f'200 {{"sshHost":"{private_ipv4(10, 9, 8, 7)}"}}')
                t0 = time.monotonic()
                proc = self.run_entry()
                self.assertLess(time.monotonic() - t0, 20, "refusal ends the run without backing off")
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertEqual(self.requests(), ["req:GET"])
                self.assertNotIn("delete", self.lease_log())
                self.assertTrue(self.marker.exists())
                self.assertIn("退避", proc.stderr)

    def test_backoff_flag_blocks_the_very_next_request(self):
        self.mode("create", "twice")
        self.api("POST", "429 {}", '202 {"id":"op_synth_1"}')
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertEqual(self.requests(), ["req:POST"], "no request of any kind after a 429")
        self.assertNotIn("delete", self.lease_log())
        self.assertTrue(self.marker.exists())

    OVERRIDDEN = {"instabox-api.sh": ("vm_call", "vm_mutate", "vm_wait_op"), "lease.sh": ("_lease_create_cleanup",)}

    def _defines(self, path, name):
        import re
        return re.search(rf"(?m)^\s*{re.escape(name)}\(\)\s*\{{", path.read_text()) is not None

    def test_vendored_helpers_still_define_every_overridden_function(self):
        vm_dir = SUITE_ENTRY.parent
        entry = SUITE_ENTRY.read_text()
        for helper, names in self.OVERRIDDEN.items():
            for name in names:
                with self.subTest(fn=name):
                    self.assertTrue(self._defines(vm_dir / helper, name), f"{helper} no longer defines {name}")
                    self.assertIn(name, entry)
        # the check itself must fail on a helper that lost a function
        mutated = self.root / "mutated.sh"
        mutated.write_text((vm_dir / "lease.sh").read_text().replace("_lease_create_cleanup() {", "_gone() {"))
        self.assertFalse(self._defines(mutated, "_lease_create_cleanup"))

    def test_entry_refuses_helper_missing_an_overridden_function(self):
        broken = self.root / "broken-lease.sh"
        broken.write_text(self.lease_sh.read_text().replace("_lease_create_cleanup() {", "_gone_cleanup() {"))
        # An executable of the same name on PATH must not count as the helper defining the function.
        decoy = self.bin / "_lease_create_cleanup"
        decoy.write_text("#!/bin/sh\nexit 0\n")
        decoy.chmod(0o755)
        proc = self.run_entry(extra_env={"WORKRO_SUITE_TEST_ONLY_LEASE_SH": str(broken)})
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertIn("_lease_create_cleanup", proc.stderr)
        self.assertNotIn("create", self.lease_log())

    def test_create_poll_429_with_unconfirmed_delete_keeps_marker(self):
        self.mode("create", "api")
        self.mode("delete", "fail")
        self.api("POST", '202 {"id":"op_synth_1","state":"queued","machineId":"m_synth_1"}')
        self.api("GET", "429 {}")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertEqual(self.requests(), ["req:POST", "req:GET"])
        self.assertTrue(self.marker.exists())

    def _api_delete_run(self, delete_responses, get_responses=()):
        self.need_vm_python()
        self.mode("delete", "api")
        self.api("DELETE", *delete_responses)
        if get_responses:
            self.api("GET", *get_responses)
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertTrue(self.marker.exists())
        # The real vm_delete_unexpected / _vm_op_diag lines carry the machine id; it must reach stderr scrubbed.
        self.assertNotIn("m_synth_1", proc.stderr)
        self.assertNotIn(FAKE_HOST, proc.stderr)
        return self.requests()

    def test_delete_http_429_401_403_sends_exactly_one_delete(self):
        for code in ("429", "401", "403"):
            with self.subTest(code=code):
                for f in self.st.glob("n.*"):
                    f.unlink()
                for f in (self.st / "lease.log",):
                    if f.exists():
                        f.unlink()
                shutil.rmtree(self.slot, ignore_errors=True)
                self.assertEqual(self._api_delete_run([f"{code} {{}}"]), ["req:DELETE"])

    def test_delete_conflict_retry_ends_on_terminal_codes(self):
        conflict = '409 {"error":{"code":"operation_conflict","operationId":"op_c1"}}'
        # 401/403/429 while waiting for the conflicting operation: no second DELETE, no further poll.
        for code in ("429", "401", "403"):
            with self.subTest(code=code):
                for f in list(self.st.glob("n.*")) + [self.st / "lease.log"]:
                    if f.exists():
                        f.unlink()
                shutil.rmtree(self.slot, ignore_errors=True)
                self.assertEqual(self._api_delete_run([conflict], [f"{code} {{}}", '200 {"state":"succeeded"}']),
                                 ["req:DELETE", "req:GET"])

    def test_delete_second_request_429_ends_retry(self):
        conflict = '409 {"error":{"code":"operation_conflict","operationId":"op_c1"}}'
        reqs = self._api_delete_run([conflict, "429 {}", '202 {"id":"op_d","state":"succeeded"}'],
                                    ['200 {"state":"succeeded"}'])
        self.assertEqual(reqs, ["req:DELETE", "req:GET", "req:DELETE"])

    def test_delete_5xx_or_network_error_never_resends_delete(self):
        for first in ("503 {}", "000 "):
            with self.subTest(first=first):
                for f in list(self.st.glob("n.*")) + [self.st / "lease.log"]:
                    if f.exists():
                        f.unlink()
                shutil.rmtree(self.slot, ignore_errors=True)
                self.assertEqual(self._api_delete_run([first, '202 {"id":"op_d","state":"succeeded"}']),
                                 ["req:DELETE"])

    def test_delete_poll_429_is_terminal(self):
        reqs = self._api_delete_run(['202 {"id":"op_d1","state":"queued"}'], ["429 {}", '200 {"state":"succeeded"}'])
        self.assertEqual(reqs, ["req:DELETE", "req:GET"])

    def test_delete_429_sends_exactly_one_delete_and_exits_33(self):
        self.need_vm_python()
        self.mode("delete", "http429")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertEqual(self.lease_log().count("delete"), 1)
        self.assertTrue(self.marker.exists())
        self.assertNotIn("m_synth_1", proc.stderr)
        again = self.run_entry()
        self.assertEqual(again.returncode, 30, again.stderr)
        self.assertEqual(self.lease_log().count("create"), 1)

    def test_signal_during_cleanup_delete_keeps_marker_and_slot(self):
        self.need_vm_python()
        self.mode("delete", "slow_fail")
        self.mode("ssh", "hang")
        proc = self.popen_entry()
        try:
            self.assertTrue(self.wait_for(lambda: (self.st / "ssh.started").exists()))
            os.killpg(proc.pid, signal.SIGTERM)
            self.assertTrue(self.wait_for(lambda: "delete_start" in self.lease_log()))
            os.killpg(proc.pid, signal.SIGTERM)
            os.killpg(proc.pid, signal.SIGINT)
            _out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        self.assertEqual(proc.returncode, 33, err)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.lease_log().count("delete"), 1, "delete must finish once despite signals")
        again = self.run_entry()
        self.assertEqual(again.returncode, 30, again.stderr)
        self.assertEqual(self.lease_log().count("create"), 1)

    def test_signals_during_cleanup_do_not_cut_confirmed_delete_short(self):
        self.need_vm_python()
        self.mode("delete", "slow_ok")
        self.mode("ssh", "hang")
        proc = self.popen_entry()
        try:
            self.assertTrue(self.wait_for(lambda: (self.st / "ssh.started").exists()))
            os.killpg(proc.pid, signal.SIGTERM)
            self.assertTrue(self.wait_for(lambda: "delete_start" in self.lease_log()))
            os.killpg(proc.pid, signal.SIGTERM)
            os.killpg(proc.pid, signal.SIGHUP)
            _out, err = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        self.assertEqual(proc.returncode, 143, err)
        self.assertEqual(self.lease_log().count("delete"), 1)
        self.assertFalse(self.marker.exists(), "confirmed delete must clear the marker")
        self.assert_clean_end()

    def test_sigkill_after_create_next_run_refuses(self):
        self.need_vm_python()
        self.mode("ssh", "hang")
        proc = self.popen_entry()
        try:
            self.assertTrue(self.wait_for(lambda: (self.st / "ssh.started").exists()))
        finally:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=30)
        self.assertTrue(self.marker.exists())
        self.mode("ssh", "exec")
        again = self.run_entry()
        self.assertEqual(again.returncode, 30, again.stderr)
        self.assertIn("保留", again.stderr)
        self.assertEqual(self.lease_log().count("create"), 1)

    def test_lease_helper_only_from_script_dir(self):
        self.need_vm_python()
        copy_dir = self.root / "copy"
        copy_dir.mkdir()
        shutil.copy(SUITE_ENTRY, copy_dir / "suite-entry.sh")
        shutil.copy(self.lease_sh, copy_dir / "lease.sh")
        trap_log = self.st / "path-lease.log"
        (self.bin / "lease.sh").write_text(f"echo path >> '{trap_log}'\nexit 1\n")
        (self.bin / "lease.sh").chmod(0o755)
        proc = subprocess.run(["bash", str(copy_dir / "suite-entry.sh"), "--tarball", str(self.tarball),
                               "--suite-cmd", "cat marker.txt"], cwd=str(self.root),
                              env=self.env({"WORKRO_SUITE_TEST_ONLY_LEASE_SH": None}),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(trap_log.exists())
        os.unlink(copy_dir / "lease.sh")
        proc = subprocess.run(["bash", str(copy_dir / "suite-entry.sh"), "--tarball", str(self.tarball),
                               "--suite-cmd", "true"], cwd=str(self.root),
                              env=self.env({"WORKRO_SUITE_TEST_ONLY_LEASE_SH": None}),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertFalse(trap_log.exists())

    # ---------- ssh / host / key ----------
    def test_test_only_helper_override_needs_test_transport(self):
        proc = self.run_entry(extra_env={"VM_TEST_API": None})
        self.assertEqual(proc.returncode, 64, proc.stderr)
        self.assertIn("WORKRO_SUITE_TEST_ONLY_LEASE_SH", proc.stderr)
        self.assertEqual(self.lease_log(), [])
        self.assertFalse((self.state / "suite-entry").exists())

    def test_state_dir_follows_helper_rule(self):
        outside = {"VM_TEST_API": None, "WORKRO_SUITE_TEST_ONLY_LEASE_SH": None}
        # Without WORKRO_VM_STATE_BASE in non-test mode, fail closed (rc 30).
        proc_nobase = self.run_entry(extra_env=outside)
        self.assertEqual(proc_nobase.returncode, 30, proc_nobase.stderr)
        self.assertIn("WORKRO_VM_STATE_BASE", proc_nobase.stderr)
        self.assertEqual(self.lease_log(), [])
        self.assertFalse((self.state / "suite-entry").exists())

        state_base = self.root / "vm-state-base"
        with_base = dict(outside, WORKRO_VM_STATE_BASE=str(state_base))
        proc = self.run_entry(extra_env=with_base)
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertIn("VM_STATE", proc.stderr)
        self.assertEqual(self.lease_log(), [])
        self.assertFalse((self.state / "suite-entry").exists())
        inside = state_base / "vm"
        if VM_PYTHON:
            copy_dir = self.root / "copy"
            copy_dir.mkdir()
            shutil.copy(SUITE_ENTRY, copy_dir / "suite-entry.sh")
            shutil.copy(self.lease_sh, copy_dir / "lease.sh")
            proc = subprocess.run(["bash", str(copy_dir / "suite-entry.sh"), "--tarball", str(self.tarball),
                                   "--suite-cmd", "true"], cwd=str(self.root),
                                  env=self.env(dict(with_base, VM_STATE=str(inside))),
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((inside / "suite-entry" / "slot.lock").exists())
        proc = self.run_entry(extra_env=dict(with_base, VM_STATE=str(inside) + "/../x"))
        self.assertEqual(proc.returncode, 30, proc.stderr)

    def test_missing_repo_exits_30_before_lease(self):
        proc = self.run_entry(extra_env={"WORKRO_VM_REPO": None})
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertEqual(self.lease_log(), [])

    def vmop(self, which):
        p = self.st / f"vmop.{which}"
        return dict(line.split("=", 1) for line in p.read_text().splitlines()) if p.exists() else None

    PINNED = {"VM_OP_WAIT": "25", "VM_OP_MIN_INTERVAL": "2", "VM_OP_RETRIES": "5",
              "VM_BACKOFF": "1", "VM_HTTP_TIMEOUT": "30", "VM_RETRIES": "1"}
    HOSTILE = ("VM_OP_WAIT", "VM_OP_MIN_INTERVAL", "VM_OP_RETRIES", "VM_OP_DEADLINE", "VM_OP_POLLS",
               "VM_BACKOFF", "VM_HTTP_TIMEOUT", "VM_RETRIES", "VM_FREE_STAGGER_SECS", "VM_FREE_STAGGER_MIN",
               "VM_FREE_STAGGER_MAX", "VM_FREE_COOLDOWN_SECS", "VM_FREE_QUARANTINE_SECS", "VM_FREE_MAX_LIVE",
               "VM_FREE_RECONCILE_MIN_AGE", "VM_FREE_RECONCILE_TTL", "VM_LEASE_POLL", "VM_LOCK_TRIES",
               "VM_MACHINE_STALE_SECS", "VM_DELETE_RETRY", "VM_RETRY_AFTER", "VM_SYNTH_EXTRA")

    def test_operator_vm_tuning_variables_never_reach_the_helper(self):
        self.need_vm_python()
        hostile = {name: "0" for name in self.HOSTILE}
        proc = self.run_entry(timeout_arg="40", extra_env=hostile)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        allowed_config = {"VM_STATE", "VM_TEST_API", "VM_DELETE_AFTER", "VM_OP_DEADLINE"} | set(self.PINNED)
        for which in ("create", "delete"):
            with self.subTest(which=which):
                env = self.vmop(which)
                self.assertTrue(set(env) <= allowed_config, set(env) - allowed_config)
                for k, v in self.PINNED.items():
                    self.assertEqual(env.get(k), v, k)
                self.assertNotEqual(env["VM_OP_DEADLINE"], "0")
                self.assertNotEqual(env["VM_DELETE_AFTER"], "0")
        self.assertLessEqual(int(self.vmop("create")["VM_OP_DEADLINE"]), 40)
        self.assertEqual(self.vmop("delete")["VM_OP_DEADLINE"], "90")

    def test_cleanup_delete_bound_is_capped(self):
        self.need_vm_python()
        for asked, used in (("100000", "120"), ("120", "120"), ("7", "7")):
            with self.subTest(asked=asked):
                proc = self.run_entry(extra_env={"WORKRO_VM_DELETE_TIMEOUT": asked})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.vmop("delete")["VM_OP_DEADLINE"], used)
        self.mode("delete", "hang")
        start = time.monotonic()
        proc = self.run_entry(extra_env={"WORKRO_VM_DELETE_TIMEOUT": "2"})
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertLess(time.monotonic() - start, 15)
        self.assertTrue(self.marker.exists())

    def test_suite_cmd_quotes_are_not_reparsed(self):
        self.need_vm_python()
        proc = self.run_entry('echo hi"; echo BROKE; true')
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("BROKE", proc.stdout)
        proc = self.run_entry('echo "q\\"x" `echo bt` "$HOME"; env')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('q"x bt ', proc.stdout)
        names = {l.split("=", 1)[0] for l in proc.stdout.splitlines()[1:] if "=" in l}
        self.assertTrue(names <= {"PATH", "HOME", "LANG", "TMPDIR", "PWD", "SHLVL", "_"}, names)

    def test_missing_key_exits_32_before_lease(self):
        proc = self.run_entry(extra_env={"WORKRO_VM_SSH_KEY": None})
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.assertEqual(self.lease_log(), [])

    def test_reported_host_equal_to_machine_id_is_refused(self):
        self.mode("host", "vmid")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.assertIn("机器标识相同", proc.stderr)
        self.assertFalse((self.st / "ssh.log").exists())
        self.assertFalse((self.st / "scp.log").exists())
        self.assertEqual(self.lease_log(), ["acquire", "create", "guard", "get", "delete"])
        self.assert_clean_end()

    def test_whole_helper_stderr_is_scrubbed_not_dropped(self):
        self.mode("create", "noisy")
        self.mode("delete", "fail")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 33, proc.stderr)
        self.assertIn("late line for <redacted> account <redacted>", proc.stderr,
                      "output past 16 KiB must still be shown, scrubbed")
        for token in ("m_synth_7", "acct-free-1"):
            self.assertNotIn(token, proc.stderr)

    def test_remote_stderr_token_across_chunk_boundary_is_redacted(self):
        self.mode("ssh", "split_host")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 32, proc.stderr)
        flat = proc.stderr.replace("\n", "")
        self.assertIn("A<redacted>B", flat, "the split host must be put back together and redacted")
        self.assertNotIn(FAKE_HOST[:5], flat.replace("<redacted>", ""))

    def test_remote_stderr_token_split_at_every_offset_is_redacted(self):
        host = FAKE_HOST.encode()
        user = FAKE_USER.encode()
        n = len(host)
        self.assertEqual(8193 - n, 8180)
        # Groups keep each run under the 64 KiB forwarded-stderr cap; k = n is the exact 8180 + token case.
        for group in (list(range(1, 7)), list(range(7, n + 1))):
            with self.subTest(offsets=group):
                shutil.rmtree(self.slot, ignore_errors=True)
                chunks = []
                for k in group:
                    chunks.append(b"A" * (8193 - k) + host[: k - 1])  # first 8192 bytes of write 1
                    chunks.append(host[k - 1 : k])                    # 8193rd (k-th token) byte of write 1
                    chunks.append(host[k:] + b"B " + user + b"\n")    # write 2 completing token + newline
                steps, full_err, rc = self._run_gated_stderr_steps(chunks)
                self.assertEqual(rc, 32, full_err.decode(errors="replace"))
                for idx, k in enumerate(group):
                    before_8193, pre_w2, post_w2 = steps[idx * 3 : idx * 3 + 3]
                    with self.subTest(k=k):
                        self.assertEqual(
                            before_8193,
                            b"",
                            f"offset {k}: nothing may flush before the 8193rd (k-th token) byte is read",
                        )
                        self.assertEqual(
                            len(pre_w2),
                            8193 - k,
                            f"offset {k}: pre-write-2 flush must end on token's first byte (8193 - {k})",
                        )
                        self.assertEqual(pre_w2, b"A" * (8193 - k))
                        self.assertEqual(post_w2, b"<redacted>B <redacted>\n")
                        self.assertNotIn(host, post_w2)
                        self.assertNotIn(user, post_w2)
                self.assertNotIn(host, full_err)
                self.assertNotIn(user, full_err)

    def _assert_chunked_redacted_stream(
        self,
        pre_eof,
        post_tail,
        *,
        expected_full,
        expected_tail,
        forbidden,
        segment_forbidden=(),
        full_err=None,
        placeholder=b"<redacted>",
        require_pre_flush=True,
        raw_run_len=None,
        token_len=None,
        max_held_bytes=None,
    ):
        """Assert chunk-invariant redaction properties across a pre-tail flush and completing tail."""
        self.assertGreater(len(placeholder), 0)
        combined = pre_eof + post_tail
        for tok in forbidden:
            self.assertNotIn(tok, pre_eof, f"secret {tok!r} leaked in pre_eof")
            self.assertNotIn(tok, post_tail, f"secret {tok!r} leaked in post_tail")
            self.assertNotIn(tok, combined, f"secret {tok!r} leaked across pre_eof + post_tail")
            if full_err is not None:
                self.assertNotIn(tok, full_err, f"secret {tok!r} leaked in full stderr")
        for tok in segment_forbidden:
            self.assertNotIn(tok, pre_eof, f"forbidden bytes {tok!r} leaked in pre_eof")
            self.assertNotIn(tok, post_tail, f"forbidden bytes {tok!r} leaked in post_tail")
            self.assertNotIn(tok, combined, f"forbidden bytes {tok!r} leaked across pre_eof + post_tail")
        self.assertEqual(
            combined,
            expected_full,
            f"concatenated stream mismatch: len(pre_eof)={len(pre_eof)}, len(post_tail)={len(post_tail)}",
        )
        self.assertTrue(expected_full.startswith(pre_eof), "pre_eof must be a prefix of the expected redacted stream")
        if require_pre_flush:
            self.assertGreater(len(pre_eof), 0, "repeating run must flush before EOF")
        self.assertEqual(
            len(pre_eof) % len(placeholder),
            0,
            f"pre_eof must end on a whole {placeholder!r} token boundary (len={len(pre_eof)})",
        )
        pre_tokens = len(pre_eof) // len(placeholder)
        self.assertEqual(
            pre_eof,
            placeholder * pre_tokens,
            "pre_eof must consist solely of whole redacted tokens",
        )
        self.assertEqual(post_tail, expected_full[len(pre_eof):], "post_tail must be the remaining suffix")
        self.assertTrue(
            post_tail.endswith(expected_tail),
            f"post_tail must end with redacted completing tail {expected_tail!r}",
        )
        post_prefix = post_tail[: len(post_tail) - len(expected_tail)]
        self.assertEqual(
            len(post_prefix) % len(placeholder),
            0,
            f"post_tail prefix before completing tail must be whole {placeholder!r} tokens",
        )
        self.assertEqual(
            post_prefix,
            placeholder * (len(post_prefix) // len(placeholder)),
            "post_tail before completing tail must consist solely of whole redacted tokens",
        )
        if raw_run_len is not None and token_len is not None:
            held_raw = raw_run_len - pre_tokens * token_len
            self.assertGreaterEqual(
                held_raw,
                raw_run_len % token_len,
                "pre_eof cannot flush more complete tokens than exist in the pre-tail run",
            )
            if max_held_bytes is not None:
                self.assertLessEqual(
                    held_raw,
                    max_held_bytes,
                    f"held buffer exceeded bound: {held_raw} > {max_held_bytes}",
                )

    def test_chunked_redacted_stream_assertion_catches_partial_token_leaks(self):
        rep_tok = ("ab" * 8).encode()
        run_len = len(b"ab" * (18 * 2049))
        expected_full = b"<redacted>" * 4611 + b"Z\n"
        expected_tail = b"<redacted>Z\n"
        forbidden = (FAKE_HOST.encode(), rep_tok, b"ababab", b"m_synth_1", b"acct-free-1")
        common = dict(
            expected_full=expected_full,
            expected_tail=expected_tail,
            forbidden=forbidden,
            raw_run_len=run_len,
            token_len=len(rep_tok),
            max_held_bytes=8192 + len(rep_tok),
        )

        # Legal chunkings pass, including the 2560-byte (256-token) shift observed under parallel load.
        for pre_tokens in (4610, 4354, 4098):
            pre_eof = b"<redacted>" * pre_tokens
            post_tail = b"<redacted>" * (4610 - pre_tokens) + expected_tail
            with self.subTest(legal_pre_tokens=pre_tokens):
                self._assert_chunked_redacted_stream(pre_eof, post_tail, full_err=expected_full, **common)

        # Synthetic splits where a partial token or secret leaks must fail.
        bad_splits = (
            ("partial_secret_in_pre_eof", b"<redacted>" * 4610 + b"ab", b"ab" * 7 + b"Z\n", None),
            ("partial_secret_with_redacted_tail", b"<redacted>" * 4609 + b"abab", b"<redacted>Z\n", None),
            ("partial_secret_placeholder_len", b"<redacted>" * 4609 + b"ab" * 5, b"ab" * 3 + b"<redacted>Z\n", None),
            ("split_placeholder_across_boundary", b"<redacted>" * 4609 + b"<red", b"acted><redacted>Z\n", None),
            ("host_leaked_in_full_err", b"<redacted>" * 4610, expected_tail, expected_full + FAKE_HOST.encode()),
            ("missing_completing_tail", b"<redacted>" * 4611, b"Z\n", None),
            ("no_pre_eof_flush", b"", expected_full, None),
            ("held_buffer_exceeds_bound", b"<redacted>" * 100, b"<redacted>" * 4510 + expected_tail, None),
        )
        for name, pre_eof, post_tail, full_err in bad_splits:
            with self.subTest(bad_split=name):
                with self.assertRaises(AssertionError):
                    self._assert_chunked_redacted_stream(
                        pre_eof,
                        post_tail,
                        full_err=pre_eof + post_tail if full_err is None else full_err,
                        **common,
                    )

        # Sibling cap-boundary case: legal whole-token splits pass; leaking 'ab' or a partial byte fails.
        for want_post in (b"<redacted>\n", b"a<redacted>\n"):
            cap_full = b"<redacted>" * 4096 + want_post
            for pre_tokens in (4096, 2048):
                pre_eof = b"<redacted>" * pre_tokens
                post_tail = b"<redacted>" * (4096 - pre_tokens) + want_post
                with self.subTest(cap_legal=(want_post, pre_tokens)):
                    self._assert_chunked_redacted_stream(
                        pre_eof,
                        post_tail,
                        expected_full=cap_full,
                        expected_tail=want_post,
                        forbidden=(b"aa", b"aab", b"cc", b"dd"),
                        segment_forbidden=(b"ab",),
                        full_err=cap_full,
                        raw_run_len=8193,
                        token_len=2,
                        max_held_bytes=8192,
                    )

        for name, pre_eof, post_tail, want_post in (
            ("cap_boundary_ab_leak", b"<redacted>" * 4096, b"ab\n", b"<redacted>\n"),
            ("cap_boundary_trailing_partial_byte", b"<redacted>" * 4096 + b"a", b"<redacted>\n", b"a<redacted>\n"),
        ):
            with self.subTest(bad_split=name):
                with self.assertRaises(AssertionError):
                    self._assert_chunked_redacted_stream(
                        pre_eof,
                        post_tail,
                        expected_full=b"<redacted>" * 4096 + want_post,
                        expected_tail=want_post,
                        forbidden=(b"aa", b"aab", b"cc", b"dd"),
                        segment_forbidden=(b"ab",),
                        full_err=pre_eof + post_tail,
                        raw_run_len=8193,
                        token_len=2,
                        max_held_bytes=8192,
                    )

    def test_remote_stderr_repeating_token_stream_bounds_held_buffer(self):
        account_val = self.st / "account.val"

        # 1) Newline-free repeating-token run > 64 KiB followed by a completing tail.
        #    16-byte repeating token ("ab" * 8) with 4098-byte chunks (73764 B > 64 KiB): every flush
        #    ends on a token boundary with held buffer bounded, and 4611 tokens redact to 46110 B
        #    (< 65536 B stderr_cap), keeping the completing tail visible under stderr_cap.
        with self.subTest(case="repeating_gt_64kib_with_completing_tail"):
            shutil.rmtree(self.slot, ignore_errors=True)
            if account_val.exists():
                account_val.unlink()
            rep_tok = "ab" * 8
            max_tok = max(len(FAKE_HOST), len(rep_tok), len("m_synth_1"), len("acct-free-1"))
            self.assertEqual(max_tok, 16)
            run_bytes = b"ab" * (18 * 2049)  # 73764 B (> 64 KiB): 4610 * rep_tok + b"abab"
            self.assertGreater(len(run_bytes), 65536)
            tail_bytes = b"ab" * 6 + b"Z\n"  # completes rep_tok with held b"abab"
            (pre_eof, post_tail), full_err, rc = self._run_gated_stderr_steps(
                [run_bytes, tail_bytes], extra_env={"WORKRO_VM_SSH_USER": rep_tok}, chunk_size=4098
            )
            self.assertEqual(rc, 32, full_err.decode(errors="replace"))
            self.assertEqual(len(run_bytes) % len(rep_tok), 4)
            self.assertLess(len(run_bytes) % len(rep_tok), max_tok)
            self._assert_chunked_redacted_stream(
                pre_eof,
                post_tail,
                expected_full=b"<redacted>" * 4611 + b"Z\n",
                expected_tail=b"<redacted>Z\n",
                forbidden=(FAKE_HOST.encode(), rep_tok.encode(), b"ababab", b"m_synth_1", b"acct-free-1"),
                full_err=full_err,
                raw_run_len=len(run_bytes),
                token_len=len(rep_tok),
                max_held_bytes=8192 + max_tok,
            )

        # 2) Short 2-byte repeating token ("aa") that is also a prefix of longer token ("aa-longtail"):
        #    both even and odd runs flush before EOF with held suffix < max_tok and no leftover tail.
        with self.subTest(case="short_repeating_prefix_of_longer_token"):
            for raw_len in (12288, 12287):
                with self.subTest(raw_len=raw_len):
                    shutil.rmtree(self.slot, ignore_errors=True)
                    account_val.write_text("aa-longtail")
                    (pre_eof, post_tail), full_err, rc = self._run_gated_stderr_steps(
                        [b"a" * raw_len, b"-longtailZ\n"], extra_env={"WORKRO_VM_SSH_USER": "aa"}
                    )
                    self.assertEqual(rc, 32, full_err.decode(errors="replace"))
                    self.assertGreater(len(pre_eof), 0, "repeating run must flush before EOF")
                    self.assertNotIn(b"aa", pre_eof)
                    self.assertLess(raw_len - pre_eof.count(b"<redacted>") * 2, len(FAKE_HOST))
                    self.assertIn(b"<redacted>Z\n", post_tail)
                    self.assertNotIn(b"aa", full_err)
                    self.assertNotIn(b"aa-longtail", full_err)
                    self.assertNotIn(b"-longtail", full_err)

        # 3) Tokens that are part ("ted") and suffix ("ed>") of "<redacted>": placeholder must avoid both.
        with self.subTest(case="placeholder_collision_part_and_suffix_of_redacted"):
            shutil.rmtree(self.slot, ignore_errors=True)
            account_val.write_text("ed>")
            line = b"X " + FAKE_HOST.encode() + b" Y ted Z ed> W\n"
            rep_run = b"ted" * 22000  # 66000 B (> 64 KiB)
            (first_line, pre_eof, _post), full_err, rc = self._run_gated_stderr_steps(
                [line, rep_run, b"Q\n"], extra_env={"WORKRO_VM_SSH_USER": "ted"}
            )
            self.assertEqual(rc, 32, full_err.decode(errors="replace"))
            self.assertIn(b"X ", first_line)
            self.assertIn(b" W\n", first_line)
            self.assertGreater(len(pre_eof), 0, "repeating 'ted' run > 64 KiB must flush before EOF")
            for tok in (FAKE_HOST.encode(), b"ted", b"ed>", b"<redacted>"):
                self.assertNotIn(tok, full_err)

        # 4) Shorter-token prefix ("tokpref", argv[16]) preceding longer token ("tokpref-tail99", argv[18]):
        #    longer token must be replaced first so "-tail99" never escapes.
        with self.subTest(case="shorter_token_prefix_of_longer_token_order"):
            shutil.rmtree(self.slot, ignore_errors=True)
            account_val.write_text("tokpref-tail99")
            (out_line,), full_err, rc = self._run_gated_stderr_steps(
                [b"A tokpref-tail99 B tokpref C\n"], extra_env={"WORKRO_VM_SSH_USER": "tokpref"}
            )
            self.assertEqual(rc, 32, full_err.decode(errors="replace"))
            self.assertEqual(out_line, b"A <redacted> B <redacted> C\n")
            self.assertNotIn(b"tokpref", full_err)
            self.assertNotIn(b"-tail99", full_err)

        # 5) Exact cap boundary: tokens {aa, aab, cc, dd} (max_tok=3); reads 8192 x 'a', then 'a', then
        #    'b\n' (and also 'ab\n'). At the cap, the raw prefix 'aa' that can still complete 'aab' must be
        #    held intact so the shorter token 'aa' does not swallow it and leak 'ab' (nor 'aa' across flush).
        host_val = self.st / "host.val"
        vmid_val = self.st / "vmid.val"
        with self.subTest(case="cap_boundary_aa_aab_cc_dd"):
            try:
                host_val.write_text("aab")
                vmid_val.write_text("cc")
                account_val.write_text("dd")
                for tail_chunk, want_post in ((b"b\n", b"<redacted>\n"), (b"ab\n", b"a<redacted>\n")):
                    with self.subTest(tail=tail_chunk):
                        shutil.rmtree(self.slot, ignore_errors=True)
                        (after_8192, after_8193, post_tail), full_err, rc = self._run_gated_stderr_steps(
                            [b"a" * 8192, b"a", tail_chunk],
                            extra_env={"WORKRO_VM_SSH_USER": "aa"},
                            chunk_size=8192,
                        )
                        self.assertEqual(rc, 32, full_err.decode(errors="replace"))
                        self.assertEqual(after_8192, b"")
                        self._assert_chunked_redacted_stream(
                            after_8193,
                            post_tail,
                            expected_full=b"<redacted>" * 4096 + want_post,
                            expected_tail=want_post,
                            forbidden=(b"aa", b"aab", b"cc", b"dd"),
                            segment_forbidden=(b"ab",),
                            full_err=full_err,
                            raw_run_len=8193,
                            token_len=2,
                            max_held_bytes=8192,
                        )
            finally:
                for p in (host_val, vmid_val, account_val):
                    if p.exists():
                        p.unlink()

    def test_timeout_that_needs_delete_after_beyond_service_max_is_rejected(self):
        proc = self.run_entry(timeout_arg="85801")
        self.assertEqual(proc.returncode, 64, proc.stderr)
        self.assertIn("86400", proc.stderr)
        self.assertEqual(self.lease_log(), [])
        self.mode("acquire", "fail")
        proc = self.run_entry(timeout_arg="85800")
        self.assertEqual(proc.returncode, 30, proc.stderr)
        self.assertEqual(self.lease_log(), ["acquire"])

    def test_delete_after_floored_at_timeout_plus_margin_and_capped(self):
        self.mode("create", "unknown")
        self.mode("delete", "fail")
        for given, want in (("60", "1800"), ("1799", "1800"), ("5000", "5000"), ("999999", "86400"), ("0", "1800")):
            with self.subTest(given=given):
                shutil.rmtree(self.slot, ignore_errors=True)
                proc = self.run_entry(extra_env={"VM_DELETE_AFTER": given})
                self.assertEqual(proc.returncode, 33, proc.stderr)
                self.assertEqual(self.vmop("create")["VM_DELETE_AFTER"], want)

    def test_test_only_override_needs_loopback_test_transport(self):
        for api in ("https://api.example.invalid/v1", "http://127.0.0.1:0", f"http://{private_ipv4(10, 0, 0, 1)}:9", "false",
                    "http://127.0.0.1.attacker.example:9", "http://localhost.attacker.example:9",
                    # userinfo forms are assembled at runtime so the leak scanner does not read them as addresses
                    "http://user" + "@" + "127.0.0.1:9", "http://127.0.0.1" + "@" + "attacker.example:9",
                    "http://127.0.0.1.:9", "http://localhost.:9",
                    "http://2130706433:9", "http://[::1]:9"):
            with self.subTest(api=api):
                proc = self.run_entry(extra_env={"VM_TEST_API": api})
                self.assertEqual(proc.returncode, 64, proc.stderr)
                self.assertIn("回环", proc.stderr)
                self.assertEqual(self.lease_log(), [])

    def test_vm_scrub_survives_non_utf8_environment(self):
        self.need_vm_python()
        hostile = {name: "0" for name in self.HOSTILE}
        # Invalid UTF-8 inside VM_ values themselves (and elsewhere), under a UTF-8 locale.
        bad = "\udcff\udcfe"
        hostile.update({"VM_FREE_STAGGER_SECS": bad, "VM_OP_RETRIES": "9" + bad, "VM_SYNTH_EXTRA": bad,
                        "AAAA_BAD": bad, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"})
        proc = self.run_entry(timeout_arg="40", extra_env=hostile)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        allowed = {"VM_STATE", "VM_TEST_API", "VM_DELETE_AFTER", "VM_OP_DEADLINE"} | set(self.PINNED)
        unpinned_hostile = set(self.HOSTILE) - set(self.PINNED) - {"VM_OP_DEADLINE"}
        for which in ("create", "delete"):
            with self.subTest(which=which):
                env = self.vmop(which)
                self.assertTrue(set(env) <= allowed, set(env) - allowed)
                self.assertFalse(unpinned_hostile & set(env), unpinned_hostile & set(env))
                for k, v in self.PINNED.items():
                    self.assertEqual(env.get(k), v, k)
                self.assertNotEqual(env["VM_OP_DEADLINE"], "0")

    def test_no_reported_host_exits_32_and_never_uses_id(self):
        self.mode("host", "none")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.assertFalse((self.st / "ssh.log").exists())
        self.assertFalse((self.st / "scp.log").exists())
        self.assertEqual(self.lease_log(), ["acquire", "create", "guard", "get", "delete"])
        self.assert_clean_end()

    def test_host_taken_from_machine_body(self):
        self.need_vm_python()
        self.mode("host", "body")
        proc = self.run_entry(extra_env={"WORKRO_VM_SSH_USER": None})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"{FAKE_USER}@{private_ipv4(10, 9, 8, 7)}", (self.st / "ssh.log").read_text())

    def test_ssh_argv_hardened_explicit_key_and_clean_env(self):
        self.need_vm_python()
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for log in ("ssh.log", "scp.log"):
            argv = (self.st / log).read_text()
            for opt in ("-F /dev/null", "BatchMode=yes", "IdentitiesOnly=yes", "IdentityAgent=none",
                        "LogLevel=ERROR", "ForwardAgent=no", "ControlMaster=no", "ControlPath=none",
                        "GlobalKnownHostsFile=/dev/null", f"-i {self.key}"):
                self.assertIn(opt, argv, log)
        env_text = (self.st / "ssh-env.log").read_text()
        self.assertNotIn("SSH_AUTH_SOCK", env_text)
        self.assertNotIn("WORKRO_", env_text)
        script = (self.st / "ssh.log").read_text()
        self.assertNotIn(str(self.key) + "\n", script.split("-i", 1)[0])

    def test_real_ssh_accepts_the_exact_ssh_and_scp_option_lists(self):
        real_ssh = None
        for d in ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin"):
            if os.access(os.path.join(d, "ssh"), os.X_OK):
                real_ssh = os.path.join(d, "ssh")
                break
        if not real_ssh:
            self.skipTest("ssh is not installed")
        self.need_vm_python()
        proc = self.run_entry(extra_env={"WORKRO_VM_SSH_PORT": "2222"})
        self.assertEqual(proc.returncode, 0, proc.stderr)

        def options_and_target(argv, scp):
            out, i = [], 0
            while i < len(argv) and argv[i] != "--":
                a = argv[i]
                if a in ("-o", "-F", "-i", "-p", "-P"):
                    out += ["-p" if a == "-P" else a, argv[i + 1]]
                    i += 2
                else:
                    out.append(a)
                    i += 1
            rest = argv[i + 1:]
            target = rest[1].rsplit(":", 1)[0] if scp else rest[0]
            return out, target

        for name, scp in (("ssh.argv", False), ("scp.argv", True)):
            with self.subTest(argv=name):
                argv = (self.st / name).read_bytes().split(b"\0")[:-1]
                opts, target = options_and_target([a.decode() for a in argv], scp)
                # ssh -G only parses and prints the resolved configuration; it never connects.
                g = subprocess.run([real_ssh, "-G", *opts, "--", target], capture_output=True, text=True,
                                   timeout=20, env={"PATH": "/usr/bin:/bin", "HOME": str(self.root / "home")})
                self.assertEqual(g.returncode, 0, g.stderr)
                cfg = g.stdout.lower()
                for line in ("identitiesonly yes", "batchmode yes", "forwardagent no", "loglevel error",
                             "identityagent none", "port 2222"):
                    self.assertIn(line, cfg)

    def test_remote_suite_env_is_isolated(self):
        self.need_vm_python()
        proc = self.run_entry("env")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        names = {line.split("=", 1)[0] for line in proc.stdout.splitlines() if "=" in line}
        self.assertTrue(names <= {"PATH", "HOME", "LANG", "TMPDIR", "PWD", "SHLVL", "_"}, names)

    def test_forwarded_stderr_redacts_host_user_id(self):
        self.mode("ssh", "connect_fail")
        proc = self.run_entry()
        self.assertEqual(proc.returncode, 32, proc.stderr)
        for token in (FAKE_HOST, FAKE_USER, "m_synth_1"):
            self.assertNotIn(token, proc.stderr)
        self.assertIn("<redacted>", proc.stderr)

    # ---------- extraction ----------
    def test_no_data_filter_exits_32_without_running_suite(self):
        self.need_vm_python()
        shim = self.vm_bin / "python3"
        shim.unlink()
        shim.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = -I ] && [ \"$2\" = -B ] && [ \"$3\" = -c ]; then\n"
            "  code=\"$4\"; shift 4\n"
            f"  exec '{VM_PYTHON}' -I -B -c \"import tarfile\ntry:\n    del tarfile.data_filter\nexcept AttributeError:\n    pass\n$code\" \"$@\"\n"
            "fi\n"
            f"exec '{VM_PYTHON}' \"$@\"\n")
        shim.chmod(0o755)
        ran = self.root / "suite-ran"
        proc = self.run_entry(f"touch '{ran}'")
        self.assertEqual(proc.returncode, 32, proc.stderr)
        self.assertIn("data filter", proc.stderr)
        self.assertFalse(ran.exists())
        self.assert_clean_end()

    def _bad_member(self, kind):
        if kind == "escape":
            i = tarfile.TarInfo("../escape.txt")
        elif kind == "abs-symlink":
            i = tarfile.TarInfo("abs-link")
            i.type, i.linkname = tarfile.SYMTYPE, "/etc"
        elif kind == "dotdot-symlink":
            i = tarfile.TarInfo("sub/rel-link")
            i.type, i.linkname = tarfile.SYMTYPE, "../marker.txt"
        elif kind == "device":
            i = tarfile.TarInfo("dev")
            i.type = tarfile.CHRTYPE
        elif kind == "hardlink-escape":
            i = tarfile.TarInfo("hl")
            i.type, i.linkname = tarfile.LNKTYPE, "../../outside"
        else:
            i = tarfile.TarInfo("chain")
            i.type, i.linkname = tarfile.SYMTYPE, "chain"
        return i

    def test_unsafe_tarballs_refused_before_suite_runs(self):
        self.need_vm_python()
        ran = self.root / "suite-ran"
        for kind in ("escape", "abs-symlink", "dotdot-symlink", "device", "hardlink-escape", "loop"):
            with self.subTest(kind=kind):
                tb = self.make_tar(f"bad-{kind}.tar", {"marker.txt": b"x\n"}, extra=(self._bad_member(kind),))
                proc = self.run_entry(f"touch '{ran}'", tarball=tb)
                self.assertEqual(proc.returncode, 32, proc.stderr)
                self.assertIn("unsafe tarball", proc.stderr)
                self.assertFalse(ran.exists())
                self.assertFalse((self.root / "escape.txt").exists())

    def test_tarball_caps_enforced(self):
        self.need_vm_python()
        ran = self.root / "suite-ran"
        tb = self.make_tar("many.tar", {"a": b"1", "b": b"2", "c": b"3"})
        for env, msg in (({"WORKRO_VM_MAX_TAR_MEMBERS": "2"}, "member count"),
                         ({"WORKRO_VM_MAX_TAR_EXTRACT_BYTES": "2"}, "declared extract size"),
                         ({"WORKRO_VM_MAX_TAR_BYTES": "100"}, "tarball size")):
            with self.subTest(msg=msg):
                proc = self.run_entry(f"touch '{ran}'", tarball=tb, extra_env=env)
                self.assertEqual(proc.returncode, 32, proc.stderr)
                self.assertIn(msg, proc.stderr)
                self.assertFalse(ran.exists())

    def test_setuid_bits_cleared(self):
        self.need_vm_python()
        info = tarfile.TarInfo("suid.sh")
        info.size, info.mode = 3, 0o4755
        with tarfile.open(self.root / "suid.tar", "w") as tf:
            tf.addfile(info, io.BytesIO(b"x\n\n"))
        proc = self.run_entry("python3 -c 'import os; print(oct(os.stat(\"suid.sh\").st_mode & 0o7777))'",
                              tarball=self.root / "suid.tar")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("0o755", proc.stdout)

    def test_usage_errors_exit_64(self):
        for args in ([], ["--tarball"], ["--tarball", "x"], ["--suite-cmd", "x", "--tarball", "y", "--timeout", "0"]):
            with self.subTest(args=args):
                proc = subprocess.run(["bash", str(SUITE_ENTRY), *args], env=self.env(),
                                      capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 64, proc.stderr)
        self.assertEqual(self.lease_log(), [])


if __name__ == "__main__":
    unittest.main()
