"""VM writer-mode lifecycle and return-scanning subsystem for `scripts/vm/keyless_entry.py`.

Extracted as a sibling stdlib-only module (Python 3.9+) loaded cleanly by
`keyless_entry.py` under both direct CLI execution and `importlib.util.spec_from_file_location`.
All shared facade lookups resolve through `_ke_attr()` against the bound
`keyless_entry` module so monkeypatching `keyless_entry` attributes in tests
retains 100% behavioral parity.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

_REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")
if _REPO_SRC not in sys.path:
    sys.path.insert(0, _REPO_SRC)

from workro import vm_keyscan
from workro.types import is_group_launch_model
from workro.vm_adapter import (
    MAX_OUTPUT_LIMIT,
    QUIET_HTTP_CODES,
    _decode_json_object,
    _isolated_git_env,
    _validate_run_output,
    decode_patch_b64,
)
from workro.vm_writer_cmd import (
    VM_WRITER_IDENTITY_MISMATCH,
    VM_WRITER_IDENTITY_MISSING,
    VMWriterConfig,
    build_vm_writer_launch_argv,
    resolve_vm_writer_observed_identity,
    verify_vm_writer_identity,
)

_MISSING = object()
_FACADE: Any = None
_LOCAL_DEFAULTS: Dict[str, Any] = {}


def _bind_facade(facade: Any) -> Any:
    """Bind the active keyless_entry module (or its globals dict) for monkeypatch parity."""
    global _FACADE
    _FACADE = facade
    return facade


def _ke_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve ``name`` through the bound keyless_entry facade so monkeypatches apply."""
    if default is _MISSING:
        default = globals().get(name, _MISSING)
    candidates = (_FACADE,) if _FACADE is not None else (
        sys.modules.get("keyless_entry"),
        sys.modules.get("__main__"),
    )
    orig = _LOCAL_DEFAULTS.get(name, _MISSING)
    for facade in candidates:
        if facade is None:
            continue
        val = facade.get(name, _MISSING) if isinstance(facade, dict) else getattr(facade, name, _MISSING)
        if val is not _MISSING:
            if orig is not _MISSING and val is orig and default is not orig:
                return default
            return val
    if default is _MISSING:
        raise AttributeError(f"keyless_entry facade has no attribute {name!r}")
    return default


_REMOTE_CLAUDE_PROBE_PY = r"""
import hashlib, json, os, shutil, subprocess, sys
root, prefix, version = sys.argv[1:]
path = shutil.which('claude')
if not path or not os.path.isabs(path):
    sys.exit(1)
path = os.path.realpath(path)
if not os.path.isfile(path) or not os.access(path, os.X_OK):
    sys.exit(1)
digest = hashlib.sha256()
with open(path, 'rb') as binary:
    pinned = os.fstat(binary.fileno())
    for chunk in iter(lambda: binary.read(1024 * 1024), b''):
        digest.update(chunk)
if not digest.hexdigest().startswith(prefix.lower()):
    sys.exit(1)
env = dict(PATH='/usr/local/bin:/usr/bin:/bin', HOME=root + '/home', TMPDIR=root + '/tmp')
result = subprocess.run([path, '--version'], cwd=root, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
expected = version.encode('utf-8')
current = os.stat(path)
if (result.returncode or result.stdout not in (expected, expected + b'\n')
        or not os.path.samestat(pinned, current) or pinned.st_ctime_ns != current.st_ctime_ns):
    sys.exit(1)
print(json.dumps({'verified_claude': path}))
"""


_REMOTE_WRITE_KEY_PY = r"""
import os, sys
path = os.path.join(sys.argv[1], 'writer.key')
line = sys.stdin.buffer.read(1024 * 1024 + 2)
if len(line) < 2 or not line.endswith(b'\n') or line.count(b'\n') != 1:
    sys.exit(1)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
try:
    with os.fdopen(fd, 'wb') as stream:
        os.fchmod(fd, 0o600)
        stream.write(line)
        stream.flush()
        os.fsync(fd)
    print('WORKRO_KEY_WRITTEN', flush=True)
except BaseException:
    os.unlink(path)
    raise
"""


_REMOTE_REMOVE_KEY_PY = (
    "import os, sys\n"
    "try: os.unlink(os.path.join(sys.argv[1], 'writer.key'))\n"
    "except FileNotFoundError: pass\n"
)


# This shell runs under env -i. Only the VM job gets the credential. The wrapper
# removes it from its environment before spawning the watcher or any other child.
_REMOTE_CLAUDE_START = r"""
set -eu
key_file=$1/writer.key
trap 'rm -f "$key_file"' EXIT
trap 'exit 125' HUP INT TERM
IFS= read -r writer_key < "$key_file"
rm -f "$key_file"
test -n "$writer_key"
shift
ANTHROPIC_API_KEY="$writer_key" exec "$@"
"""


_REMOTE_WRITER_CLEANUP_PY = (
    "import json, os, shutil, sys\n"
    "root, tar_path = sys.argv[1], sys.argv[2]\n"
    "if root:\n"
    "    try: os.unlink(os.path.join(root, 'writer.key'))\n"
    "    except FileNotFoundError: pass\n"
    "    try:\n"
    # The sentinel name is split so this cleanup command never looks like the finish command.
    "        with open(os.path.join(root, 'writer.status' + '.json'), 'r', encoding='utf-8') as fh:\n"
    "            st = json.load(fh)\n"
    "    except (OSError, ValueError):\n"
    "        st = None\n"
    "    if isinstance(st, dict) and (\n"
    "        (st.get('status') == 'exited' and type(st.get('exit_code')) is int)\n"
    "        or (st.get('status') == 'killed' and type(st.get('signal')) is int and st.get('signal') > 0)\n"
    "    ):\n"
    "        sys.stdout.write(json.dumps({'writer_status_read': True}) + '\\n')\n"
    "    shutil.rmtree(root, ignore_errors=True)\n"
    "if tar_path:\n"
    "    try: os.unlink(tar_path)\n"
    "    except OSError: pass\n"
)


def _parse_job_id(raw: bytes) -> Optional[str]:
    job_id_re = _ke_attr("_JOB_ID_RE")
    doc = _ke_attr("_decode_json_object")(raw)
    if doc is not None:
        jid = doc.get("job_id") if "job_id" in doc else doc.get("jobId")
        return jid if (type(jid) is str and job_id_re.fullmatch(jid)) else None
    try:
        lines = raw.decode("ascii").removesuffix("\n").split("\n")
    except UnicodeDecodeError:
        return None
    return lines[0] if len(lines) == 1 and job_id_re.fullmatch(lines[0]) else None


def _valid_remote_root(raw: Any) -> bool:
    if (type(raw) is not str or not raw or raw != raw.strip()
            or not raw.startswith("/") or _ke_attr("_has_control_chars")(raw)):
        return False
    parts = _ke_attr("PurePosixPath")(raw).parts
    if len(parts) < 2 or ".." in parts:
        return False
    return parts[-1].startswith("workro-run-")


def _emit_run_result(
    *, status: str, exit_code: Optional[int] = None, signal_val: Any = None,
    timed_out: bool = False, oom_killed: bool = False, truncated: bool = False,
    invalid_utf8: bool = False, stdout: str = "", stderr: str = "", error: str = "",
    duration_ms: Optional[int] = None, raw_rc: Optional[int] = None,
    http_status: Optional[int] = None,
    actual_model: Optional[str] = None, actual_family: Optional[str] = None,
) -> int:
    payload: Dict[str, Any] = {
        "status": status, "exit_code": exit_code, "signal": signal_val,
        "timed_out": timed_out, "oom_killed": oom_killed,
        "truncated": truncated, "invalid_utf8": invalid_utf8,
        "stdout": stdout, "stderr": stderr, "error": error,
        "duration_ms": duration_ms, "raw_rc": raw_rc, "http_status": http_status,
        "ambiguous": False,
    }
    if actual_model is not None:
        payload["actual_model"] = actual_model
    if actual_family is not None:
        payload["actual_family"] = actual_family
    return _ke_attr("_emit")(payload, 0)


def _decode_job_wait(raw: bytes, provider: str) -> Optional[Dict[str, Any]]:
    """Map CLI fields once, retaining stream and cooldown data even on a conflict."""
    doc = _ke_attr("_decode_json_object")(raw)
    if doc is None:
        return None
    require_id = provider == "instabox"
    for alias, field in (("jobId", "job_id"), ("exitCode", "exit_code"), ("oomKilled", "oom_killed")):
        if alias not in doc:
            continue
        require_id = True
        value = doc.pop(alias)
        existing = doc.setdefault(field, value)
        # JSON false and 0 compare equal in Python, but are different evidence.
        if type(existing) is not type(value) or existing != value:
            doc["ambiguous"] = True
    if require_id and "job_id" not in doc:
        doc["ambiguous"] = True
    return doc


def _classify_job_wait(
    w_rc: Optional[int], w_doc: Optional[Dict[str, Any]], job_id: str, *, confirming_kill: bool = False,
) -> str:
    """Instabox reports every completed job, including a killed one, as exited with its rc."""
    if w_rc == 2 and (not w_doc or w_doc.get("egress_denied") is True or w_doc.get("status") == "error"):
        return "denied"
    if (not w_doc or w_rc is None or w_rc < 0 or w_doc.get("job_id", job_id) != job_id
            or w_doc.get("ambiguous") or w_doc.get("error") or w_doc.get("egress_denied")):
        return "error"
    status = w_doc.get("status")
    if status == "running":
        return "running" if w_rc == 124 and "exit_code" not in w_doc else "error"

    # Older engine providers omit the ID, return 0 for a successful query, and
    # use timeout and killed for a poll timeout and a confirmed kill respectively.
    legacy = "job_id" not in w_doc
    if legacy and status == "timeout" and w_rc == 124 and w_doc.get("timed_out") is True:
        return "running"
    if not _ke_attr("_validate_run_output")(w_doc) or w_doc.get("timed_out"):
        return "error"
    if legacy and confirming_kill and status == "killed" and w_rc == 0:
        return "ended"
    ec = w_doc.get("exit_code")
    if status == "exited" and type(ec) is int and (ec == w_rc or (legacy and w_rc == 0)):
        return "ended"
    return "error"


def _successful_exec(result: Dict[str, Any]) -> bool:
    return (
        result["status"] == "exited" and result.get("exit_code") == 0
        and result.get("http_status") in (None, 200) and result.get("raw_rc") in (None, 0)
        and not any(result.get(k) for k in ("ambiguous", "truncated", "timed_out", "invalid_utf8",
                                           "oom_killed", "signal", "error", "egress_denied"))
    )


def _verified_cli(rc: Optional[int], doc: Optional[Dict[str, Any]]) -> Optional[str]:
    os_mod = _ke_attr("os")
    result = _ke_attr("_validate_run_output")(doc)
    if rc != 0 or not result or not _ke_attr("_successful_exec")(result) or result.get("stderr"):
        return None
    payload = _ke_attr("_decode_json_object")((result.get("stdout") or "").encode("utf-8"))
    if not payload or set(payload) != {"verified_claude"}:
        return None
    path = payload["verified_claude"]
    if (type(path) is str and os_mod.path.isabs(path) and os_mod.path.normpath(path) == path
            and path != "/" and not _ke_attr("_has_control_chars")(path)):
        return path
    return None


def _read_writer_key(cfg: VMWriterConfig) -> Optional[bytearray]:
    """Open the key and validate permissions, minimum length, and disallowed bytes."""
    os_mod = _ke_attr("os")
    stat_mod = _ke_attr("stat")
    keyscan_mod = _ke_attr("vm_keyscan")
    try:
        parent = os_mod.stat(os_mod.path.dirname(cfg.key_file), follow_symlinks=False)
        if parent.st_uid != os_mod.geteuid() or stat_mod.S_IMODE(parent.st_mode) != 0o700:
            return None
        fd, st = _ke_attr("_open_regular_nofollow")(cfg.key_file)
        if st.st_uid != os_mod.geteuid() or stat_mod.S_IMODE(st.st_mode) != 0o600:
            os_mod.close(fd)
            return None
        key, _ = keyscan_mod._read_key_fd(fd)  # consumes fd, removes one optional line ending
    except (OSError, ValueError):
        return None
    if (key is None or len(key) < keyscan_mod.MIN_KEY_BYTES
            or any(char in key for char in b"\x00" + keyscan_mod._ASCII_WS)):
        if key is not None:
            keyscan_mod._wipe(key)
        return None
    if b"/" in key:
        keyscan_mod._wipe(key)
        raise ValueError("vm_writer_key_has_slash")
    return key


def _write_writer_key(argv: Sequence[str], key: bytearray, deadline: float) -> Tuple[bool, Optional[int], Optional[int]]:
    os_mod = _ke_attr("os")
    offset = 0

    def write_chunk(fd: int) -> bool:
        nonlocal offset
        if offset == len(key):
            return os_mod.write(fd, b"\n") == 1
        offset += os_mod.write(fd, memoryview(key)[offset:])
        return False

    rc, out, _ = _ke_attr("_run_provider")(argv, deadline=deadline, write_stdin=write_chunk)
    if rc == 0 and out == b"WORKRO_KEY_WRITTEN\n":
        return True, None, None
    http, retry = _ke_attr("_http_and_retry")(_ke_attr("_decode_json_object")(out))
    return False, http, retry


def _claude_job(root: str, path: str, cfg: VMWriterConfig, turns: str, *, json_output: bool = False) -> str:
    command = _ke_attr("build_vm_writer_launch_argv")(path, cfg, turns, json_output=json_output)
    return "exec " + _ke_attr("shlex").join([
        "env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "sh", "-c", _ke_attr("_REMOTE_CLAUDE_START"), "writer", root,
        "python3", "-I", "-B", "-c", _ke_attr("_REMOTE_WRITER_RUN_PY"), root, _ke_attr("json").dumps(command), cfg.gateway_base_url,
    ])


def _scan_git_tree_blobs(
    stage: str, tree_sha: str, matcher: vm_keyscan._KeyMatcher,
    git: Sequence[str], env: Dict[str, str], deadline: float,
) -> str:
    """Scan every path and raw blob object of ``tree_sha`` via ls-tree and cat-file --batch."""
    os_mod = _ke_attr("os")
    re_mod = _ke_attr("re")
    subprocess_mod = _ke_attr("subprocess")
    tempfile_mod = _ke_attr("tempfile")
    threading_mod = _ke_attr("threading")
    time_mod = _ke_attr("time")
    keyscan_mod = _ke_attr("vm_keyscan")
    failed = "vm_writer_scan_unconfirmed"
    rem = deadline - time_mod.monotonic()
    if rem <= 0:
        return failed
    ls_proc = subprocess_mod.run(
        list(git) + ["ls-tree", "-r", "-z", tree_sha], env=env,
        stdin=subprocess_mod.DEVNULL, stdout=subprocess_mod.PIPE, stderr=subprocess_mod.DEVNULL,
        timeout=rem,
    )
    if ls_proc.returncode != 0:
        return failed
    ls_out = ls_proc.stdout
    if ls_out and not ls_out.endswith(b"\x00"):
        return failed
    blob_oids: List[str] = []
    seen_oids = set()
    if ls_out:
        for rec in ls_out[:-1].split(b"\x00"):
            if b"\t" not in rec:
                return failed
            meta, raw_path = rec.split(b"\t", 1)
            parts = meta.split(b" ")
            if len(parts) != 3 or not raw_path:
                return failed
            _, obj_type_b, oid_b = parts
            if not re_mod.fullmatch(rb"[0-9a-f]{40}", oid_b):
                return failed
            if matcher.matches(raw_path):
                return "vm_writer_key_hit_rotate_key"
            if obj_type_b == b"blob":
                oid = oid_b.decode("ascii")
                if oid not in seen_oids:
                    seen_oids.add(oid)
                    blob_oids.append(oid)
            elif obj_type_b == b"commit":
                continue
            else:
                return failed
    if not blob_oids:
        return ""
    rem = deadline - time_mod.monotonic()
    if rem <= 0:
        return failed
    proc: Optional[subprocess.Popen] = None
    timer: Optional[threading.Timer] = None
    timed_out = threading_mod.Event()
    try:
        with tempfile_mod.TemporaryFile(dir=os_mod.path.dirname(stage)) as oid_fh:
            for oid in blob_oids:
                oid_fh.write((oid + "\n").encode("ascii"))
            oid_fh.flush()
            oid_fh.seek(0)
            proc = subprocess_mod.Popen(
                list(git) + ["cat-file", "--batch"],
                stdin=oid_fh, stdout=subprocess_mod.PIPE, stderr=subprocess_mod.DEVNULL,
                env=env, shell=False,
            )

            def _kill_on_timeout() -> None:
                timed_out.set()
                assert proc is not None
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading_mod.Timer(rem, _kill_on_timeout)
            timer.daemon = True
            timer.start()

            assert proc.stdout is not None
            for expected_oid in blob_oids:
                if timed_out.is_set() or (deadline - time_mod.monotonic()) <= 0:
                    return failed
                hdr = proc.stdout.readline(256)
                if not hdr.endswith(b"\n"):
                    return failed
                hdr_parts = hdr[:-1].split(b" ")
                if len(hdr_parts) != 3:
                    return failed
                try:
                    got_oid = hdr_parts[0].decode("ascii")
                    got_type = hdr_parts[1]
                    size = int(hdr_parts[2].decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    return failed
                if got_oid != expected_oid or got_type != b"blob" or size < 0:
                    return failed
                stream = matcher.stream()
                remaining = size
                while remaining > 0:
                    if timed_out.is_set() or (deadline - time_mod.monotonic()) <= 0:
                        return failed
                    want = keyscan_mod.CHUNK_SIZE if remaining > keyscan_mod.CHUNK_SIZE else remaining
                    chunk = proc.stdout.read(want)
                    if not chunk:
                        return failed
                    remaining -= len(chunk)
                    if stream.feed(chunk):
                        return "vm_writer_key_hit_rotate_key"
                if proc.stdout.read(1) != b"\n":
                    return failed
            if proc.stdout.read(1) != b"":
                return failed
            proc.stdout.close()
            wait_rem = deadline - time_mod.monotonic()
            if wait_rem <= 0 or proc.wait(timeout=wait_rem) != 0 or timed_out.is_set():
                return failed
            return ""
    finally:
        if timer is not None:
            timer.cancel()
        if proc is not None:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait()
                except OSError:
                    pass


_WRITER_FAIL_FLAGS: Tuple[str, ...] = (
    "timed_out",
    "truncated",
    "oom_killed",
    "signal",
    "egress_denied",
    "error",
    "invalid_utf8",
    "ambiguous",
)


def _format_writer_failure_reason(result: Dict[str, Any]) -> str:
    ec = result.get("exit_code")
    exit_label = str(ec) if type(ec) is int else "none"
    flags = [flag for flag in _ke_attr("_WRITER_FAIL_FLAGS") if result.get(flag)]
    prefix = f"vm_writer_failed:exit={exit_label}"
    if flags:
        return f"{prefix},{','.join(flags)}"
    return prefix


_REQUIRED_WRITER_REPORT_KEYS = frozenset({"writer_status_read", "key_hit", "output_b64", "patch_b64"})
_OPTIONAL_WRITER_REPORT_KEYS = frozenset({
    "observed_models", "observed_result_usage_models", "observed_families", "actual_model", "actual_family",
    "assistant_model_seen", "identity_truncated", "identity_conflict",
})


def _scan_writer_return(
    stage: str, result: Dict[str, Any], report: Dict[str, Any], key: bytearray, deadline: float,
    matcher: Optional[vm_keyscan._KeyMatcher] = None,
) -> Tuple[Optional[str], str]:
    """Apply the binary diff privately and scan the exact git tree objects that will be pushed."""
    os_mod = _ke_attr("os")
    re_mod = _ke_attr("re")
    subprocess_mod = _ke_attr("subprocess")
    time_mod = _ke_attr("time")
    keyscan_mod = _ke_attr("vm_keyscan")
    decode_patch = _ke_attr("decode_patch_b64")
    required_keys = _ke_attr("_REQUIRED_WRITER_REPORT_KEYS")
    optional_keys = _ke_attr("_OPTIONAL_WRITER_REPORT_KEYS")
    failed = "vm_writer_scan_unconfirmed"
    if not key or len(key) < keyscan_mod.MIN_KEY_BYTES:
        return None, failed
    own_matcher = matcher is None
    active_matcher = keyscan_mod._KeyMatcher(key) if own_matcher else matcher
    assert active_matcher is not None
    try:
        if report.get("key_hit") is True or active_matcher.matches((result.get("stderr") or "").encode("utf-8")):
            return None, "vm_writer_key_hit_rotate_key"
        outputs = report.get("output_b64")
        if type(outputs) is not list or report.get("key_hit") is not False:
            return None, failed
        for encoded in outputs:
            data = decode_patch(encoded)
            if data is None:
                return None, failed
            if active_matcher.matches(data):
                return None, "vm_writer_key_hit_rotate_key"
        for opt_list_key in ("observed_models", "observed_result_usage_models", "observed_families"):
            if opt_list_key in report:
                val = report[opt_list_key]
                if type(val) is not list or len(val) > 16 or any(type(item) is not str for item in val):
                    return None, failed
                for item in val:
                    if active_matcher.matches(item.encode("utf-8")):
                        return None, "vm_writer_key_hit_rotate_key"
        for opt_str_key in ("actual_model", "actual_family"):
            if opt_str_key in report:
                val = report[opt_str_key]
                if type(val) is not str:
                    return None, failed
                if active_matcher.matches(val.encode("utf-8")):
                    return None, "vm_writer_key_hit_rotate_key"
        if "assistant_model_seen" in report and type(report["assistant_model_seen"]) is not bool:
            return None, failed
        if "identity_truncated" in report and type(report["identity_truncated"]) is not bool:
            return None, failed
        if "identity_conflict" in report and type(report["identity_conflict"]) is not bool:
            return None, failed
        if report.get("output_overflow"):
            return None, failed
        if not _ke_attr("_successful_exec")(result):
            return None, _ke_attr("_format_writer_failure_reason")(result)
        report_keys = set(report)
        if (len(outputs) != 2
                or not required_keys.issubset(report_keys)
                or not report_keys.issubset(required_keys | optional_keys)):
            return None, failed
        patch = decode_patch(report["patch_b64"])
        if not patch:
            return None, "empty_patch" if patch == b"" else "malformed_patch_output"
        env = _ke_attr("_isolated_git_env")(os_mod.path.join(os_mod.path.dirname(stage), "home"))
        git = ["git", "--no-replace-objects", "-C", stage, "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false"]
        try:
            applied = subprocess_mod.run(
                git + ["apply", "--index", "--whitespace=nowarn", "-"], input=patch, env=env,
                stdout=subprocess_mod.DEVNULL, stderr=subprocess_mod.DEVNULL, timeout=deadline - time_mod.monotonic(),
            )
            if applied.returncode:
                return None, "patch_apply_failed"
            tree = subprocess_mod.run(
                git + ["write-tree"], env=env, stdin=subprocess_mod.DEVNULL, stdout=subprocess_mod.PIPE,
                stderr=subprocess_mod.DEVNULL, timeout=deadline - time_mod.monotonic(),
            )
            if tree.returncode != 0 or not re_mod.fullmatch(rb"[0-9a-f]{40}\n", tree.stdout):
                return None, failed
            tree_sha = tree.stdout.strip().decode("ascii")
            scan_err = _ke_attr("_scan_git_tree_blobs")(stage, tree_sha, active_matcher, git, env, deadline)
            if scan_err:
                return None, scan_err
            return tree_sha, ""
        except (OSError, ValueError, subprocess_mod.TimeoutExpired):
            pass
        return None, failed
    finally:
        if own_matcher:
            active_matcher.close()


def _resolve_report_identity(
    report: Dict[str, Any],
    *,
    expected_launch_model: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extract and validate observed writer (model, family) strictly from unclipped VM report fields.

    Requires at least one assistant event with a valid gateway message.model
    (``assistant_model_seen`` is True) before identity can pass while preserving
    conflict detection across observed models/families. Never falls back to
    reparsing clipped diagnostic log tails (output_b64).
    """
    identity_mismatch = _ke_attr("VM_WRITER_IDENTITY_MISMATCH")
    identity_missing = _ke_attr("VM_WRITER_IDENTITY_MISSING")
    if report.get("identity_conflict") is True:
        return None, None, identity_mismatch
    if report.get("identity_truncated") is True:
        return None, None, identity_missing
    base_models: List[str] = []
    families: List[str] = []
    if "actual_model" in report and type(report["actual_model"]) is str:
        base_models.append(report["actual_model"])
    if "observed_models" in report and type(report["observed_models"]) is list:
        for item in report["observed_models"]:
            if type(item) is str and item not in base_models:
                base_models.append(item)
    models: List[str] = list(base_models)
    can_exempt = (
        report.get("assistant_model_seen") is True
        and bool(base_models)
        and _ke_attr("is_group_launch_model")(expected_launch_model)
    )
    if "observed_result_usage_models" in report:
        usage_models = report["observed_result_usage_models"]
        if type(usage_models) is not list:
            return None, None, identity_missing
        for raw_uk in usage_models:
            if can_exempt and type(raw_uk) is str and raw_uk == expected_launch_model:
                continue
            if type(raw_uk) is not str:
                return None, None, identity_missing
            if raw_uk not in models:
                models.append(raw_uk)
    if len(models) > 16:
        return None, None, identity_missing
    if "actual_family" in report and type(report["actual_family"]) is str:
        families.append(report["actual_family"])
    if "observed_families" in report and type(report["observed_families"]) is list:
        for item in report["observed_families"]:
            if type(item) is str and item not in families:
                families.append(item)
    canon_model, canon_family, err = _ke_attr("resolve_vm_writer_observed_identity")(models, families)
    if err is not None:
        return canon_model, canon_family, err
    if report.get("assistant_model_seen") is not True:
        return None, None, identity_missing
    return canon_model, canon_family, None


def _run_writer_mode(
    *, args: argparse.Namespace, writer_cmd: Optional[str], provider_cmd: str,
    pid: str, vm_id: str, remote_tar: str, deadline: float, suite_timeout: int,
    clear_run_claim: Any, record_cooldown_and_clear_claim: Any,
) -> int:
    json_mod = _ke_attr("json")
    math_mod = _ke_attr("math")
    shlex_mod = _ke_attr("shlex")
    time_mod = _ke_attr("time")
    keyscan_mod = _ke_attr("vm_keyscan")
    run_provider = _ke_attr("_run_provider")
    decode_json_object = _ke_attr("_decode_json_object")
    http_and_retry = _ke_attr("_http_and_retry")
    validate_run_output = _ke_attr("_validate_run_output")
    emit_run_err = _ke_attr("_emit_run_err")
    emit_run_result = _ke_attr("_emit_run_result")
    decode_job_wait = _ke_attr("_decode_job_wait")
    classify_job_wait = _ke_attr("_classify_job_wait")
    successful_exec = _ke_attr("_successful_exec")
    quiet_http_codes = _ke_attr("QUIET_HTTP_CODES")
    max_output_limit = _ke_attr("MAX_OUTPUT_LIMIT")
    job_kill_timeout_cap_s = _ke_attr("JOB_KILL_TIMEOUT_CAP_S")
    job_kill_confirm_wait_s = _ke_attr("JOB_KILL_CONFIRM_WAIT_S")
    remote_cleanup_timeout_cap_s = _ke_attr("REMOTE_CLEANUP_TIMEOUT_CAP_S")
    push_timeout_cap_s = _ke_attr("PUSH_TIMEOUT_CAP_S")
    job_wait_chunk_s = _ke_attr("JOB_WAIT_CHUNK_S")

    run_start = time_mod.monotonic()
    work_deadline = min(deadline, run_start + float(suite_timeout))
    remote_root: Optional[str] = None
    config: Optional[VMWriterConfig] = getattr(args, "writer_config", None)
    key: Optional[bytearray] = None
    key_matcher: Optional[vm_keyscan._KeyMatcher] = None
    remote_cleaned = False
    active_job_id: Optional[str] = None
    quiet_stopped = False
    # True while a writer job may exist without proof that it ended (see _classify_job_wait).
    # While it holds, the run claim is kept and the outcome is reported ambiguous.
    job_unsettled = False
    kill_acked = False
    # Proof that the writer ended, after the rule of scripts/legion/vmrun.sh in the old repo
    # (run_writer: job-wait rc 0 for that job id; collect: the exit sentinel must be read) and
    # of the engine's orca-remote poll (src/workro/orca_remote.py poll; remote_dispatch
    # _release_orca_worker release_pending). When job-wait alone proved the end
    # (ended_by_wait), the run claim is released only once the writer's exit sentinel
    # (writer.status.json) was also read on the VM (status_read). A kill path instead needs
    # job-wait to confirm the kill. Every other path keeps the claim for reconcile.
    ended_by_wait = False
    status_read = False

    def _elapsed_ms() -> int:
        return max(0, int((time_mod.monotonic() - run_start) * 1000))

    def _claim_releasable() -> bool:
        return not job_unsettled and (status_read or not ended_by_wait)

    def _release_claim_if_proven() -> bool:
        if not _claim_releasable():
            return False
        clear_run_claim()
        return True

    def _note_status_read(stdout_text: Any) -> None:
        nonlocal status_read
        if type(stdout_text) is str and decode_json_object(stdout_text.encode("utf-8")) == {"writer_status_read": True}:
            status_read = True

    def _quiet_stop(code: int, ra: Optional[int], reason: str, *, emit: bool = True) -> int:
        # Cooldown and quiet_stop are persisted on every 429; the claim is cleared only when
        # the writer job is proven ended (or never started), never by the cooldown itself.
        nonlocal quiet_stopped
        quiet_stopped = True
        return record_cooldown_and_clear_claim(code, ra, reason, emit=emit, clear_claim=_claim_releasable())

    def _kill_active_job(*, emit_cooldown: bool = True) -> Tuple[bool, Optional[int], Optional[int], Optional[int]]:
        nonlocal active_job_id, job_unsettled, kill_acked
        kill_acked = False
        if active_job_id is None:
            return True, None, None, None
        jid = active_job_id
        jk_rc, jk_out, _ = run_provider(
            [provider_cmd, pid, "job-kill", vm_id, jid],
            deadline=deadline, cap_s=job_kill_timeout_cap_s,
        )
        jk_doc = decode_json_object(jk_out)
        jk_http, jk_ra = http_and_retry(jk_doc)
        if jk_http in quiet_http_codes:
            cd_rc = _quiet_stop(jk_http, jk_ra, "job_kill_cooldown", emit=emit_cooldown)
            return False, cd_rc, jk_rc, jk_http
        jk_stripped = jk_out.strip()
        kill_confirmed = (
            jk_rc == 0
            and (
                (jk_doc is None and not jk_stripped.startswith(b"{"))
                or (
                    isinstance(jk_doc, dict)
                    and jk_doc.get("ambiguous") is not True
                    and jk_doc.get("egress_denied") is not True
                    and not jk_doc.get("error")
                    and jk_doc.get("status") in (None, "killed", "exited", "ok", "stopped")
                    and jk_doc.get("job_id") in (None, jid)
                    and jk_doc.get("jobId") in (None, jid)
                )
            )
        )
        if not kill_confirmed:
            return False, None, jk_rc, jk_http
        # A job-kill acknowledgement is not proof: confirm with job-wait that the job ended.
        kill_acked = True
        cw_s = int(job_kill_confirm_wait_s)
        cw_rc, cw_out, _ = run_provider(
            [provider_cmd, pid, "job-wait", vm_id, jid, str(cw_s)],
            deadline=deadline, cap_s=float(cw_s) + job_kill_timeout_cap_s,
        )
        cw_doc = decode_job_wait(cw_out, pid)
        cw_http, cw_ra = http_and_retry(cw_doc)
        if cw_http in quiet_http_codes:
            cd_rc = _quiet_stop(cw_http, cw_ra, "job_wait_cooldown", emit=emit_cooldown)
            return False, cd_rc, cw_rc, cw_http
        if classify_job_wait(cw_rc, cw_doc, jid, confirming_kill=True) == "ended":
            active_job_id = None
            job_unsettled = False
            return True, None, jk_rc, jk_http
        return False, None, cw_rc, cw_http

    def _remove_remote_key_best_effort() -> None:
        if remote_root is None:
            return
        rm_cmd = "exec " + shlex_mod.join(["python3", "-I", "-B", "-c", _ke_attr("_REMOTE_REMOVE_KEY_PY"), remote_root])
        try:
            run_provider(
                [provider_cmd, pid, "exec-json", vm_id, str(int(remote_cleanup_timeout_cap_s)), rm_cmd],
                deadline=deadline, cap_s=remote_cleanup_timeout_cap_s,
            )
        except OSError:
            pass

    def _cleanup_remote(*, emit_cooldown: bool = True) -> Optional[int]:
        nonlocal remote_cleaned
        if quiet_stopped or remote_cleaned or remote_root is None:
            return None
        cleanup_cmd = (
            f"exec python3 -I -B -c {shlex_mod.quote(_ke_attr('_REMOTE_WRITER_CLEANUP_PY'))} "
            f"{shlex_mod.quote(remote_root)} {shlex_mod.quote(remote_tar)}"
        )
        c_rc, c_out, _ = run_provider(
            [provider_cmd, pid, "exec-json", vm_id, str(int(remote_cleanup_timeout_cap_s)), cleanup_cmd],
            deadline=deadline, cap_s=remote_cleanup_timeout_cap_s,
        )
        c_doc = decode_json_object(c_out)
        c_http, c_ra = http_and_retry(c_doc)
        if c_http in quiet_http_codes:
            return _quiet_stop(c_http, c_ra, "cleanup_cooldown", emit=emit_cooldown)
        if c_rc == 0 and isinstance(c_doc, dict) and c_doc.get("status") == "exited" and c_doc.get("exit_code") == 0:
            remote_cleaned = True
            _note_status_read(c_doc.get("stdout"))
        return None

    def _finish_timeout(stderr_msg: str = "writer timed out\n") -> int:
        kill_ok, cd_rc, jk_rc, jk_http = _kill_active_job()
        if cd_rc is not None:
            return cd_rc
        if not kill_ok and kill_acked:
            # job-kill was acknowledged: clean the work tree best effort, but without a
            # job-wait proof the writer is not treated as stopped and the claim is kept.
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
        if not kill_ok or job_unsettled:
            return emit_run_err(
                "job_kill_unconfirmed", 4,
                timed_out=True, raw_rc=jk_rc, http_status=jk_http, ambiguous=True,
            )
        cd_rc = _cleanup_remote()
        if cd_rc is not None:
            return cd_rc
        if not _release_claim_if_proven():
            return emit_run_err("writer_status_unproven", 4, timed_out=True, ambiguous=True)
        return emit_run_result(
            status="timeout", timed_out=True, stdout="", stderr=stderr_msg,
            duration_ms=_elapsed_ms(),
        )

    def _refuse_start(reason: str) -> int:
        cleanup_rc = _cleanup_remote()
        if cleanup_rc is not None:
            return cleanup_rc
        clear_run_claim()
        return emit_run_err(reason, 2)

    def _finish_wait_error(
        err_code: str,
        rc: int,
        *,
        truncated: bool = False,
        raw_rc: Optional[int] = None,
        http_status: Optional[int] = None,
    ) -> int:
        kill_ok, cd_rc, jk_rc, jk_http = _kill_active_job()
        if cd_rc is not None:
            return cd_rc
        if not kill_ok and kill_acked:
            # job-kill was acknowledged but job-wait cannot prove the job ended: clean the work
            # tree best effort, keep the claim, and report the wait error as ambiguous.
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return emit_run_err(
                err_code, rc,
                truncated=truncated, raw_rc=raw_rc if raw_rc is not None else jk_rc,
                http_status=http_status if http_status is not None else jk_http,
                ambiguous=True,
            )
        if not kill_ok:
            return emit_run_err(
                "job_kill_unconfirmed", 4,
                truncated=truncated,
                raw_rc=jk_rc if jk_rc is not None else raw_rc,
                http_status=jk_http if jk_http is not None else http_status,
                ambiguous=True,
            )
        cd_rc = _cleanup_remote()
        if cd_rc is not None:
            return cd_rc
        # The wait error itself stays ambiguous; the claim is left for the reconcile path.
        return emit_run_err(
            err_code, rc,
            truncated=truncated, raw_rc=raw_rc, http_status=http_status,
            ambiguous=True,
        )

    try:
        # Phase 1: Extract tarball on the VM and record the extracted tree as the base.
        rem = work_deadline - time_mod.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before setup\n")
        setup_t = max(1, min(suite_timeout, int(math_mod.ceil(rem))))
        setup_cmd = (
            f"exec python3 -I -B -c {shlex_mod.quote(_ke_attr('_REMOTE_WRITER_SETUP_PY'))} "
            f"{shlex_mod.quote(remote_tar)}"
        )
        s_rc, s_out, s_fail = run_provider(
            [provider_cmd, pid, "exec-json", vm_id, str(setup_t), setup_cmd],
            deadline=work_deadline, max_stdout_bytes=max_output_limit,
        )
        s_doc = decode_json_object(s_out)
        s_http, s_ra = http_and_retry(s_doc)
        if s_http in quiet_http_codes:
            return _quiet_stop(s_http, s_ra, "exec_cooldown")
        if s_rc is None:
            if s_fail == "provider_timeout":
                return _finish_timeout("setup timed out\n")
            clear_run_claim()
            return emit_run_err(s_fail or "exec_failed", 4, truncated=(s_fail == "output_overflow"), ambiguous=True)
        if s_rc == 2:
            clear_run_claim()
            return emit_run_err("egress_denied" if (isinstance(s_doc, dict) and s_doc.get("egress_denied") is True) else "exec_denied", 2)
        if s_rc != 0:
            clear_run_claim()
            return emit_run_err("exec_provider_error", 4, raw_rc=s_rc, http_status=s_http, ambiguous=True)
        s_parsed = validate_run_output(s_doc)
        if s_parsed is None:
            clear_run_claim()
            return emit_run_err("malformed_exec_json", 4, ambiguous=True)
        s_st = s_parsed["status"]
        if s_st == "error" or s_parsed.get("ambiguous") is True:
            clear_run_claim()
            return emit_run_err("exec_provider_error", 4, http_status=s_http, ambiguous=True)
        if s_st == "timeout" or s_parsed.get("timed_out") is True:
            return _finish_timeout("setup timed out\n" if config else s_parsed.get("stderr") or "setup timed out\n")
        if s_st != "exited" or s_parsed.get("exit_code") != 0:
            clear_run_claim()
            if config:
                return emit_run_err("vm_writer_setup_failed", 4)
            return emit_run_result(
                status=s_st, exit_code=s_parsed.get("exit_code"), signal_val=s_parsed.get("signal"),
                oom_killed=bool(s_parsed.get("oom_killed", False)),
                truncated=bool(s_parsed.get("truncated", False)),
                invalid_utf8=bool(s_parsed.get("invalid_utf8", False)),
                stdout="", stderr=s_parsed.get("stderr") or "", error=s_parsed.get("error") or "",
                duration_ms=_elapsed_ms(), raw_rc=s_parsed.get("raw_rc"), http_status=s_parsed.get("http_status"),
            )
        setup_payload = decode_json_object((s_parsed.get("stdout") or "").encode("utf-8"))
        if setup_payload is None or not _ke_attr("_valid_remote_root")(setup_payload.get("root")):
            clear_run_claim()
            return emit_run_err("malformed_exec_json", 4, ambiguous=True)
        remote_root = setup_payload["root"]
        if config and not successful_exec(s_parsed):
            return _refuse_start("exec_provider_error")

        # Phase 2: Start writer command via job-start and wait via job-wait (job-kill on budget expiry).
        rem = work_deadline - time_mod.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before writer\n")
        if config is not None:
            probe = "exec " + shlex_mod.join([
                "python3", "-I", "-B", "-c", _ke_attr("_REMOTE_CLAUDE_PROBE_PY"), remote_root,
                config.claude_sha256_prefix, config.claude_version,
            ])
            probe_rc, probe_out, _ = run_provider(
                [provider_cmd, pid, "exec-json", vm_id, str(math_mod.ceil(rem)), probe], deadline=work_deadline,
            )
            probe_doc = decode_json_object(probe_out)
            code, retry = http_and_retry(probe_doc)
            if code in quiet_http_codes:
                return _quiet_stop(code, retry, "exec_cooldown")
            cli = _ke_attr("_verified_cli")(probe_rc, probe_doc)
            if not cli:
                return _refuse_start("vm_writer_cli_unverified")
            prompt_rc, prompt_out, _ = run_provider(
                [provider_cmd, pid, "push", vm_id, args.writer_spec, remote_root + "/writer.prompt"],
                deadline=work_deadline, cap_s=push_timeout_cap_s,
            )
            code, retry = http_and_retry(decode_json_object(prompt_out))
            if code in quiet_http_codes:
                return _quiet_stop(code, retry, "push_cooldown")
            if prompt_rc != 0:
                return _refuse_start("writer_prompt_failed")
            expected_model = getattr(args, "expected_model", None)
            expected_family = getattr(args, "expected_family", None)
            writer_wrapper = _ke_attr("_claude_job")(
                remote_root, cli, config, args.max_turns,
                json_output=(expected_model is not None or expected_family is not None),
            )
            try:
                key = _ke_attr("_read_writer_key")(config)
            except ValueError as exc:
                return _refuse_start(str(exc))
            if key is None:
                return _refuse_start("vm_writer_key_invalid")
            key_matcher = keyscan_mod._KeyMatcher(key)
            write_cmd = "exec " + shlex_mod.join(["python3", "-I", "-B", "-c", _ke_attr("_REMOTE_WRITE_KEY_PY"), remote_root])
            write_t = max(1, math_mod.ceil(work_deadline - time_mod.monotonic()))
            written, code, retry = _ke_attr("_write_writer_key")(
                [provider_cmd, pid, "exec-stdin", vm_id, str(write_t), write_cmd], key, work_deadline,
            )
            if code in quiet_http_codes:
                _remove_remote_key_best_effort()
                return _quiet_stop(code, retry, "exec_cooldown")
            if not written:
                return _refuse_start("vm_writer_key_write_failed")
        else:
            writer_wrapper = (
                f"exec python3 -I -B -c {shlex_mod.quote(_ke_attr('_REMOTE_WRITER_RUN_PY'))} "
                f"{shlex_mod.quote(remote_root)} {shlex_mod.quote(writer_cmd)}"
            )
        # From here a writer job may exist until job-wait proves it ended.
        job_unsettled = True
        js_rc, js_out, js_fail = run_provider(
            [provider_cmd, pid, "job-start", vm_id, writer_wrapper],
            deadline=work_deadline,
        )
        js_doc = decode_json_object(js_out)
        js_http, js_ra = http_and_retry(js_doc)
        if js_http in quiet_http_codes:
            if key is not None:
                _remove_remote_key_best_effort()
            return _quiet_stop(js_http, js_ra, "job_start_cooldown")
        if js_rc is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return emit_run_err(
                js_fail or "job_start_failed", 4,
                timed_out=(js_fail == "provider_timeout"),
                truncated=(js_fail == "output_overflow"),
                ambiguous=True,
            )
        if js_rc == 2:
            # An explicit provider denial is positive proof that no writer job was started.
            job_unsettled = False
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            clear_run_claim()
            return emit_run_err("egress_denied" if (isinstance(js_doc, dict) and js_doc.get("egress_denied") is True) else "job_start_denied", 2)
        job_id = _ke_attr("_parse_job_id")(js_out) if js_rc == 0 else None
        if job_id is None or (key_matcher is not None and key_matcher.matches(job_id.encode("ascii"))):
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return emit_run_err("job_start_failed", 4, raw_rc=js_rc, http_status=js_http, ambiguous=True)
        active_job_id = job_id

        wait_rc: Optional[int] = None
        wait_key_hit = False
        while True:
            rem = work_deadline - time_mod.monotonic()
            if rem <= 0:
                return _finish_timeout("writer timed out\n")
            total_rem_s = max(1, int(math_mod.ceil(rem)))
            wait_s = min(job_wait_chunk_s, total_rem_s)
            w_rc, w_out, w_fail = run_provider(
                [provider_cmd, pid, "job-wait", vm_id, job_id, str(wait_s)],
                deadline=work_deadline,
            )
            w_doc = decode_job_wait(w_out, pid)
            if key_matcher is not None and w_doc:
                for stream_field in ("stdout", "stderr"):
                    if isinstance(w_doc.get(stream_field), str):
                        wait_key_hit |= key_matcher.matches(w_doc[stream_field].encode("utf-8"))
            w_http, w_ra = http_and_retry(w_doc)
            if w_http in quiet_http_codes:
                # No more provider calls under quiet_stop: the job stays unproven, the claim stays.
                return _quiet_stop(w_http, w_ra, "job_wait_cooldown")
            if w_fail == "provider_timeout":
                return _finish_timeout("writer timed out\n")
            if w_rc is None:
                return _finish_wait_error(
                    w_fail or "job_wait_failed", 4,
                    truncated=(w_fail == "output_overflow"),
                )
            w_state = classify_job_wait(w_rc, w_doc, job_id)
            if w_state == "denied":
                err_code = "egress_denied" if (isinstance(w_doc, dict) and w_doc.get("egress_denied") is True) else "job_wait_denied"
                return _finish_wait_error(err_code, 2, raw_rc=w_rc, http_status=w_http)
            if w_state == "running":
                if wait_s < total_rem_s and (work_deadline - time_mod.monotonic()) > 0.05:
                    continue
                return _finish_timeout("writer timed out\n")
            if w_state != "ended":
                return _finish_wait_error("job_wait_failed", 4, raw_rc=w_rc, http_status=w_http)
            wait_rc = w_rc
            active_job_id = None
            job_unsettled = False
            ended_by_wait = True
            break

        # Phase 3: Check writer status, run suite if writer exited 0, export the binary git diff, clean up root.
        rem = work_deadline - time_mod.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before suite\n")
        finish_t = max(1, min(suite_timeout, int(math_mod.ceil(rem))))
        wait_ok = wait_rc == 0
        if config is not None:
            wait_ok = wait_ok and bool(validate_run_output(w_doc)) and successful_exec(w_doc)
        allow_suite = "1" if wait_ok and not wait_key_hit else "0"
        finish_cmd = (
            f"exec python3 -I -B -c {shlex_mod.quote(_ke_attr('_REMOTE_WRITER_FINISH_PY'))} "
            f"{shlex_mod.quote(remote_root)} {shlex_mod.quote(args.suite_cmd)} {allow_suite}"
        )
        if config is not None:
            finish_cmd += " gateway"
        f_rc, f_out, f_fail = run_provider(
            [provider_cmd, pid, "exec-json", vm_id, str(finish_t), finish_cmd],
            deadline=work_deadline, max_stdout_bytes=max_output_limit,
        )
        f_doc = decode_json_object(f_out)
        f_http, f_ra = http_and_retry(f_doc)
        if f_http in quiet_http_codes:
            return _quiet_stop(f_http, f_ra, "exec_cooldown")
        if f_rc is None:
            if f_fail == "provider_timeout":
                return _finish_timeout("suite timed out\n")
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return emit_run_err(f_fail or "exec_failed", 4, truncated=(f_fail == "output_overflow"), ambiguous=True)
        if f_rc == 2:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            released = _release_claim_if_proven()
            return emit_run_err(
                "egress_denied" if (isinstance(f_doc, dict) and f_doc.get("egress_denied") is True) else "exec_denied", 2,
                ambiguous=not released,
            )
        if f_rc != 0:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return emit_run_err("exec_provider_error", 4, raw_rc=f_rc, http_status=f_http, ambiguous=True)
        f_parsed = validate_run_output(f_doc)
        if f_parsed is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return emit_run_err("malformed_exec_json", 4, ambiguous=True)
        f_st = f_parsed["status"]
        if f_st == "error" or f_parsed.get("ambiguous") is True:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return emit_run_err("exec_provider_error", 4, http_status=f_http, ambiguous=True)
        if f_st == "timeout" or f_parsed.get("timed_out") is True:
            return _finish_timeout("suite timed out\n" if config else f_parsed.get("stderr") or "suite timed out\n")

        # The finish wrapper reports on stdout that it read the writer's exit sentinel.
        _note_status_read(f_parsed.get("stdout"))
        # Phase 3 only guarantees its own finally block ran on normal exit; clean up defensively on signal/OOM termination.
        if f_st == "exited":
            remote_cleaned = True
        else:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
        if (f_st == "exited" and f_parsed.get("exit_code") == 126 and not wait_ok
                and (f_parsed.get("stderr") or "").endswith("workro: job-wait failed\n")):
            # job-wait and the exit sentinel disagree: nothing is proven, the claim stays.
            return emit_run_err("job_wait_failed", 4, raw_rc=wait_rc, ambiguous=True)
        if config is not None:
            # A gateway run never forwards VM text or patch data to the adapter.
            # Keep end proof independent of both the scan verdict and suite status.
            report = decode_json_object((f_parsed.get("stdout") or "").encode("utf-8")) or {}
            status_read = status_read or report.get("writer_status_read") is True
            if wait_key_hit:
                disagrees = not wait_ok and report.get("wait_disagrees") is True
                return emit_run_err("vm_writer_key_hit_rotate_key", 4, ambiguous=disagrees or not _release_claim_if_proven())
            if report.get("wait_disagrees") is True or (not wait_ok and "patch_b64" in report):
                return emit_run_err("job_wait_failed", 4, raw_rc=wait_rc, ambiguous=True)
            if not _claim_releasable():
                return emit_run_err("writer_status_unproven", 4, ambiguous=True)
            assert key is not None
            tree, error = _ke_attr("_scan_writer_return")(args.writer_stage, f_parsed, report, key, deadline, matcher=key_matcher)
            clear_run_claim()
            if not tree:
                return emit_run_err(error, 4)
            expected_model = getattr(args, "expected_model", None)
            expected_family = getattr(args, "expected_family", None)
            require_identity = expected_model is not None or expected_family is not None
            actual_model, actual_family, id_err = _ke_attr("_resolve_report_identity")(
                report,
                expected_launch_model=getattr(args, "launch_model", None),
            )
            if require_identity:
                if id_err is not None:
                    return emit_run_err(id_err, 4)
                ok, verify_err, canon_model, canon_family = _ke_attr("verify_vm_writer_identity")(
                    expected_model=expected_model,
                    expected_family=expected_family,
                    actual_model=actual_model,
                    actual_family=actual_family,
                )
                if not ok or not canon_model or not canon_family:
                    return emit_run_err(verify_err or _ke_attr("VM_WRITER_IDENTITY_MISMATCH"), 4)
                proof: Dict[str, Any] = {
                    "scanned_tree": tree,
                    "actual_model": canon_model,
                    "actual_family": canon_family,
                }
                return emit_run_result(
                    status="exited",
                    exit_code=0,
                    stdout=json_mod.dumps(proof),
                    duration_ms=_elapsed_ms(),
                    actual_model=canon_model,
                    actual_family=canon_family,
                )
            if id_err is None and actual_model and actual_family:
                proof = {
                    "scanned_tree": tree,
                    "actual_model": actual_model,
                    "actual_family": actual_family,
                }
                return emit_run_result(
                    status="exited",
                    exit_code=0,
                    stdout=json_mod.dumps(proof),
                    duration_ms=_elapsed_ms(),
                    actual_model=actual_model,
                    actual_family=actual_family,
                )
            return emit_run_result(status="exited", exit_code=0, stdout=json_mod.dumps({"scanned_tree": tree}),
                                   duration_ms=_elapsed_ms())
        if f_st != "exited" or f_parsed.get("exit_code") != 0:
            if not _release_claim_if_proven():
                # No exit sentinel was read (e.g. "writer status missing"): the writer may still run.
                return emit_run_err("writer_status_unproven", 4, raw_rc=wait_rc, ambiguous=True)
            return emit_run_result(
                status=f_st, exit_code=f_parsed.get("exit_code"), signal_val=f_parsed.get("signal"),
                oom_killed=bool(f_parsed.get("oom_killed", False)),
                truncated=bool(f_parsed.get("truncated", False)),
                invalid_utf8=bool(f_parsed.get("invalid_utf8", False)),
                stdout="", stderr=f_parsed.get("stderr") or "", error=f_parsed.get("error") or "",
                duration_ms=_elapsed_ms(), raw_rc=f_parsed.get("raw_rc"), http_status=f_parsed.get("http_status"),
            )

        raw_patch_stdout = f_parsed.get("stdout") or ""
        patch_doc = decode_json_object(raw_patch_stdout.encode("utf-8"))
        # The patch stays base64 end to end: validate it strictly, never decode it as text.
        if (patch_doc is None or set(patch_doc.keys()) != {"patch_b64"}
                or _ke_attr("decode_patch_b64")(patch_doc["patch_b64"]) is None):
            return emit_run_err("malformed_patch_output", 4, ambiguous=True)
        # A patch is exported only after the finish wrapper read exit_code 0 from the sentinel.
        status_read = True
        clear_run_claim()
        return emit_run_result(
            status="exited", exit_code=0,
            oom_killed=bool(f_parsed.get("oom_killed", False)),
            truncated=bool(f_parsed.get("truncated", False)),
            invalid_utf8=bool(f_parsed.get("invalid_utf8", False)),
            stdout=json_mod.dumps({"patch_b64": patch_doc["patch_b64"]}) + "\n",
            stderr=f_parsed.get("stderr") or "", error=f_parsed.get("error") or "",
            duration_ms=_elapsed_ms(), raw_rc=f_parsed.get("raw_rc"), http_status=f_parsed.get("http_status"),
        )
    except BaseException:
        if not quiet_stopped:
            kill_ok = True
            try:
                kill_ok, _, _, _ = _kill_active_job(emit_cooldown=False)
            except BaseException:
                kill_ok = False
            if kill_ok and not quiet_stopped:
                try:
                    _cleanup_remote(emit_cooldown=False)
                except BaseException:
                    pass
        raise
    finally:
        if key_matcher is not None:
            key_matcher.close()
        if key is not None:
            keyscan_mod._wipe(key)


def _writer_inputs_valid(args: argparse.Namespace, cfg: VMWriterConfig) -> bool:
    os_mod = _ke_attr("os")
    stat_mod = _ke_attr("stat")
    path_cls = _ke_attr("Path")
    try:
        key_stat = os_mod.lstat(cfg.key_file)
        for path in (args.writer_spec, args.tarball):
            st = os_mod.lstat(path)
            if (os_mod.path.realpath(path) != path or not stat_mod.S_ISREG(st.st_mode)
                    or os_mod.path.samestat(st, key_stat) or not st.st_size):
                return False
        stage = path_cls(args.writer_stage)
        if (stage.name != "stage" or not stage.parent.name.startswith("workro-vm-writer-")
                or os_mod.path.realpath(stage) != args.writer_stage or not (stage / ".git").is_dir()):
            return False
        for directory in (stage, stage.parent):
            st = directory.lstat()
            if st.st_uid != os_mod.geteuid() or stat_mod.S_IMODE(st.st_mode) != 0o700:
                return False
        return True
    except (ValueError, OSError):
        return False


_LOCAL_DEFAULTS.update({
    name: globals()[name]
    for name in (
        "json", "math", "os", "re", "shlex", "stat", "subprocess", "tempfile", "threading", "time",
        "Path", "PurePosixPath", "vm_keyscan", "is_group_launch_model",
        "MAX_OUTPUT_LIMIT", "QUIET_HTTP_CODES", "_decode_json_object", "_isolated_git_env",
        "_validate_run_output", "decode_patch_b64",
        "VM_WRITER_IDENTITY_MISMATCH", "VM_WRITER_IDENTITY_MISSING", "VMWriterConfig",
        "build_vm_writer_launch_argv", "resolve_vm_writer_observed_identity", "verify_vm_writer_identity",
        "_parse_job_id", "_valid_remote_root", "_emit_run_result", "_decode_job_wait",
        "_classify_job_wait", "_successful_exec", "_verified_cli", "_read_writer_key",
        "_write_writer_key", "_claude_job", "_scan_git_tree_blobs", "_WRITER_FAIL_FLAGS",
        "_format_writer_failure_reason", "_REQUIRED_WRITER_REPORT_KEYS",
        "_OPTIONAL_WRITER_REPORT_KEYS", "_scan_writer_return", "_resolve_report_identity",
        "_run_writer_mode", "_writer_inputs_valid",
        "_REMOTE_CLAUDE_PROBE_PY", "_REMOTE_WRITE_KEY_PY", "_REMOTE_REMOVE_KEY_PY",
        "_REMOTE_CLAUDE_START", "_REMOTE_WRITER_CLEANUP_PY",
    )
})
