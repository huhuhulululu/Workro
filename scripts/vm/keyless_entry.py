#!/usr/bin/env python3
"""Keyless free-VM test-suite entry shim (Mode A, Python 3.9 stdlib only).

Implements `acquire`, `run`, `release`, and `reconcile` over an operator
provider command (`PROVIDER_CMD`) backed by a single SQLite WAL state database
and SEI CERT FIO02-C `dir_fd`-pinned path operations.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import partial
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

_REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")
if _REPO_SRC not in sys.path:
    sys.path.insert(0, _REPO_SRC)

from workro.keyallow import _is_strict_command
from workro.policy import read_config_object
from workro.vm_adapter import (
    DEFAULT_ACQUIRE_TIMEOUT_S,
    DENY_HTTP_CODES,
    FORBIDDEN_LEGACY_KEY_VARS,
    KEYLESS_ENV_ALLOWLIST,
    MAX_ACQUIRE_TIMEOUT_S,
    MAX_OUTPUT_LIMIT,
    MAX_SUITE_TIMEOUT_S,
    MAX_VM_TASK_ID_LEN,
    MIN_SUITE_TIMEOUT_S,
    QUIET_HTTP_CODES,
    VM_WRITER_TURN_BUDGETS,
    WRITER_RUN_ENV,
    WRITER_TEARDOWN_S,
    WRITER_DELETE_TIMEOUT_S,
    _SAFE_TASK_ID_RE,
    _decode_json_object,
    _kill_process_group,
    _run_proc_capped,
    _validate_run_output,
    decode_patch_b64,
    default_legacy_vm_dir,
    instabox_free_accounts,
    valid_vm_image,
)

MAX_DELETE_TIMEOUT_S = 120.0
DEFAULT_DELETE_TIMEOUT_S = 90.0
PUSH_TIMEOUT_CAP_S = 30.0
JOB_KILL_TIMEOUT_CAP_S = 15.0
REMOTE_CLEANUP_TIMEOUT_CAP_S = 15.0
JOB_WAIT_CHUNK_S = 60
JOB_WAIT_MAX_FAILURES = 3
JOB_KILL_CONFIRM_WAIT_S = 5
EXEC_OVERHEAD_S = 30.0
DEFAULT_MAX_RUNTIME_S = 1800
MIN_MAX_RUNTIME_S = 60
MAX_MAX_RUNTIME_S = 86400
INSTABOX_MAX_TTL_S = 7200
MIN_429_BACKOFF_S = 300
MAX_RETRY_AFTER_S = 86400
MAX_DB_BUSY_MS = 5000
CONTROL_MAX_STDOUT_BYTES = 262144
MAX_TAR_BYTES = 256 * 1024 * 1024
MAX_TAR_MEMBERS = 50000
MAX_TAR_EXTRACT_BYTES = 1024 * 1024 * 1024

_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$")
_VM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_INSTABOX_ID_RE = re.compile(r"m_[A-Za-z0-9_-]{1,126}")
_INSTABOX_ACCOUNT_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CORRELATION_ID_RE = re.compile(r"^workro-[0-9a-f]{32}$")
_DECIMAL_INT_RE = re.compile(r"^[0-9]+$")
_LOOPBACK_API_RE = re.compile(r"^http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})(?:/[^\s\x00]*)?$")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ACTIVE_PROVIDER_PROC: Optional[subprocess.Popen] = None

_SCHEMA_STMTS = (
    """CREATE TABLE IF NOT EXISTS slot (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        handle TEXT NOT NULL UNIQUE,
        correlation_id TEXT NOT NULL UNIQUE,
        provider TEXT NOT NULL,
        account TEXT NOT NULL,
        vm_id TEXT,
        mode TEXT NOT NULL CHECK (mode = 'A'),
        state TEXT NOT NULL CHECK (state IN ('creating', 'leased', 'retained', 'releasing', 'reconciling')),
        owner_pid INTEGER NOT NULL,
        owner_token TEXT NOT NULL,
        created_at_epoch INTEGER NOT NULL,
        max_runtime_s INTEGER NOT NULL,
        correlation_key_supported INTEGER NOT NULL CHECK (correlation_key_supported IN (0, 1)),
        quiet_stop INTEGER NOT NULL DEFAULT 0 CHECK (quiet_stop IN (0, 1)),
        quiet_stop_http_status INTEGER,
        claim_pid INTEGER,
        claim_token TEXT,
        provider_pgid INTEGER,
        image TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS cooldown (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        provider TEXT NOT NULL,
        account TEXT,
        http_status INTEGER NOT NULL CHECK (http_status IN (401, 403, 429)),
        recorded_at_epoch INTEGER NOT NULL,
        backoff_until_epoch INTEGER,
        handle TEXT,
        post_create INTEGER NOT NULL CHECK (post_create IN (0, 1)),
        reason TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS run_claim (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        handle TEXT NOT NULL,
        claim_pid INTEGER NOT NULL,
        claim_token TEXT NOT NULL,
        started_at_epoch INTEGER NOT NULL,
        teardown_reason TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS released_run (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        handle TEXT NOT NULL
    )""",
)

_REMOTE_EXTRACT_AND_RUN_PY = (
    "import os, shutil, signal, subprocess, sys, tarfile, tempfile\n"
    "tar_path, suite_cmd = sys.argv[1], sys.argv[2]\n"
    "cancel_path = sys.argv[3] if len(sys.argv) > 3 else None\n"
    "use_data_filter = hasattr(tarfile, 'data_filter')\n"
    "def unsafe_member():\n"
    "    sys.stderr.write('unsafe tar member\\n'); sys.exit(125)\n"
    "def make_dirs(base, dest):\n"
    "    # Create each missing component at exactly 0700; os.makedirs leaves umask-derived modes on parents.\n"
    "    path = base\n"
    "    for part in os.path.relpath(dest, base).split(os.sep):\n"
    "        if part in ('', '.'):\n"
    "            continue\n"
    "        path = os.path.join(path, part)\n"
    "        try:\n"
    "            os.mkdir(path, 0o700)\n"
    "        except FileExistsError:\n"
    "            if os.path.islink(path) or not os.path.isdir(path):\n"
    "                unsafe_member()\n"
    "            continue\n"
    "        os.chmod(path, 0o700)\n"
    "def manual_extract(tf, m, work):\n"
    "    # Fallback for Pythons without tarfile.data_filter: regular files and directories only.\n"
    "    name = m.name\n"
    "    if (not (m.isreg() or m.isdir()) or not name or '\\0' in name or name.startswith('/')\n"
    "            or '..' in name.split('/')):\n"
    "        unsafe_member()\n"
    "    base = os.path.realpath(work)\n"
    "    dest = os.path.realpath(os.path.join(base, name))\n"
    "    if not dest.startswith(base + os.sep) and not (dest == base and m.isdir()):\n"
    "        unsafe_member()\n"
    "    mode = m.mode & 0o755\n"
    "    try:\n"
    "        if m.isdir():\n"
    "            make_dirs(base, dest)\n"
    "            os.chmod(dest, mode | 0o700)\n"
    "            return\n"
    "        make_dirs(base, os.path.dirname(dest))\n"
    "        src = tf.extractfile(m)\n"
    "        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)\n"
    "        with os.fdopen(fd, 'wb') as out, src:\n"
    "            shutil.copyfileobj(src, out)\n"
    "            os.fchmod(out.fileno(), mode | 0o600)\n"
    "    except OSError:\n"
    "        sys.stderr.write('tar extraction failed\\n'); sys.exit(125)\n"
    "root = tempfile.mkdtemp(prefix='workro-run-')\n"
    "work, empty_home, vm_tmp = (os.path.join(root, d) for d in ('work', 'home', 'tmp'))\n"
    "for d in (work, empty_home, vm_tmp): os.makedirs(d, mode=0o700)\n"
    "try:\n"
    "    with tarfile.open(tar_path, 'r:*') as tf:\n"
    "        count, total = 0, 0\n"
    "        for m in tf:\n"
    "            count += 1\n"
    "            if count > 50000 or m.size < 0 or m.issym() or m.islnk() or m.isdev() or m.isfifo():\n"
    "                sys.stderr.write('unsafe tar member\\n'); sys.exit(125)\n"
    "            total += m.size\n"
    "            if total > 1073741824:\n"
    "                sys.stderr.write('tar size limit exceeded\\n'); sys.exit(125)\n"
    "            if use_data_filter:\n"
    "                tf.extract(m, path=work, filter='data')\n"
    "            else:\n"
    "                manual_extract(tf, m, work)\n"
    "    command = ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "               'LANG=C', 'TMPDIR=' + vm_tmp, 'sh', '-c', suite_cmd]\n"
    "    if cancel_path is None:\n"
    "        rc = subprocess.run(command, cwd=work).returncode\n"
    "    else:\n"
    "        proc = subprocess.Popen(command, cwd=work, start_new_session=True)\n"
    "        try:\n"
    "            while not os.path.exists(cancel_path):\n"
    "                try:\n"
    "                    rc = proc.wait(timeout=0.25)\n"
    "                    break\n"
    "                except subprocess.TimeoutExpired:\n"
    "                    pass\n"
    "            else:\n"
    "                rc = 124\n"
    "        finally:\n"
    "            try: os.killpg(proc.pid, signal.SIGKILL)\n"
    "            except ProcessLookupError: pass\n"
    "            proc.wait()\n"
    "finally:\n"
    "    shutil.rmtree(root, ignore_errors=True)\n"
    "    try: os.unlink(tar_path)\n"
    "    except OSError: pass\n"
    "if rc < 0:\n"
    "    sig = -rc\n"
    "    try: signal.signal(sig, signal.SIG_DFL)\n"
    "    except OSError: pass\n"
    "    os.kill(os.getpid(), sig)\n"
    "    sys.exit(128 + sig)\n"
    "sys.exit(rc)\n"
)


_REMOTE_CANCEL_SUITE_PY = "import sys; open(sys.argv[1], 'ab').close()"


_REMOTE_WRITER_SETUP_PY = (
    "import json, os, shutil, subprocess, sys, tarfile, tempfile\n"
    "tar_path = sys.argv[1]\n"
    "use_data_filter = hasattr(tarfile, 'data_filter')\n"
    "def unsafe_member():\n"
    "    sys.stderr.write('unsafe tar member\\n'); sys.exit(125)\n"
    "def make_dirs(base, dest):\n"
    "    path = base\n"
    "    for part in os.path.relpath(dest, base).split(os.sep):\n"
    "        if part in ('', '.'):\n"
    "            continue\n"
    "        path = os.path.join(path, part)\n"
    "        try:\n"
    "            os.mkdir(path, 0o700)\n"
    "        except FileExistsError:\n"
    "            if os.path.islink(path) or not os.path.isdir(path):\n"
    "                unsafe_member()\n"
    "            continue\n"
    "        os.chmod(path, 0o700)\n"
    "def manual_extract(tf, m, work):\n"
    "    name = m.name\n"
    "    if (not (m.isreg() or m.isdir()) or not name or '\\0' in name or name.startswith('/')\n"
    "            or '..' in name.split('/')):\n"
    "        unsafe_member()\n"
    "    base = os.path.realpath(work)\n"
    "    dest = os.path.realpath(os.path.join(base, name))\n"
    "    if not dest.startswith(base + os.sep) and not (dest == base and m.isdir()):\n"
    "        unsafe_member()\n"
    "    mode = m.mode & 0o755\n"
    "    try:\n"
    "        if m.isdir():\n"
    "            make_dirs(base, dest)\n"
    "            os.chmod(dest, mode | 0o700)\n"
    "            return\n"
    "        make_dirs(base, os.path.dirname(dest))\n"
    "        src = tf.extractfile(m)\n"
    "        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)\n"
    "        with os.fdopen(fd, 'wb') as out, src:\n"
    "            shutil.copyfileobj(src, out)\n"
    "            os.fchmod(out.fileno(), mode | 0o600)\n"
    "    except OSError:\n"
    "        sys.stderr.write('tar extraction failed\\n'); sys.exit(125)\n"
    "root = os.path.realpath(tempfile.mkdtemp(prefix='workro-run-'))\n"
    "os.chmod(root, 0o700)\n"
    "work, empty_home, vm_tmp, base_git = (os.path.join(root, d) for d in ('work', 'home', 'tmp', 'base.git'))\n"
    "for d in (work, empty_home, vm_tmp, base_git): os.makedirs(d, mode=0o700)\n"
    "ok = False\n"
    "try:\n"
    "    with tarfile.open(tar_path, 'r:*') as tf:\n"
    "        count, total = 0, 0\n"
    "        for m in tf:\n"
    "            count += 1\n"
    "            if count > 50000 or m.size < 0 or m.issym() or m.islnk() or m.isdev() or m.isfifo():\n"
    "                sys.stderr.write('unsafe tar member\\n'); sys.exit(125)\n"
    "            total += m.size\n"
    "            if total > 1073741824:\n"
    "                sys.stderr.write('tar size limit exceeded\\n'); sys.exit(125)\n"
    "            if use_data_filter:\n"
    "                tf.extract(m, path=work, filter='data')\n"
    "            else:\n"
    "                manual_extract(tf, m, work)\n"
    "    git_env = {\n"
    "        'PATH': os.environ.get('PATH') or '/usr/local/bin:/usr/bin:/bin',\n"
    "        'HOME': empty_home,\n"
    "        'TMPDIR': vm_tmp,\n"
    "        'LANG': 'C',\n"
    "        'LC_ALL': 'C',\n"
    "        'GIT_DIR': base_git,\n"
    "        'GIT_WORK_TREE': work,\n"
    "        'GIT_CONFIG_NOSYSTEM': '1',\n"
    "        'GIT_CONFIG_GLOBAL': '/dev/null',\n"
    "        'GIT_CONFIG_SYSTEM': '/dev/null',\n"
    "        'GIT_TERMINAL_PROMPT': '0',\n"
    "        'GIT_AUTHOR_NAME': 'workro',\n"
    "        'GIT_AUTHOR_EMAIL': 'workro.invalid',\n"
    "        'GIT_COMMITTER_NAME': 'workro',\n"
    "        'GIT_COMMITTER_EMAIL': 'workro.invalid',\n"
    "    }\n"
    "    init_res = subprocess.run(\n"
    "        ['git', '-c', 'core.hooksPath=/dev/null', 'init', '--quiet'],\n"
    "        env=git_env, cwd=work, stdin=subprocess.DEVNULL,\n"
    "        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,\n"
    "    )\n"
    "    if init_res.returncode != 0:\n"
    "        sys.stderr.write(init_res.stderr.decode('utf-8', 'replace'))\n"
    "        sys.exit(1)\n"
    "    info_dir = os.path.join(base_git, 'info')\n"
    "    os.makedirs(info_dir, mode=0o700, exist_ok=True)\n"
    "    afd = os.open(os.path.join(info_dir, 'attributes'), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)\n"
    "    with os.fdopen(afd, 'w', encoding='utf-8') as afh:\n"
    "        afh.write('* !diff !text !eol !crlf !ident !filter !working-tree-encoding\\n')\n"
    "    for gargs in (\n"
    "        ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.autocrlf=false', 'add', '-A', '-f'],\n"
    "        ['git', '-c', 'core.hooksPath=/dev/null', 'commit', '--quiet', '--allow-empty', '-m', 'base'],\n"
    "    ):\n"
    "        res = subprocess.run(gargs, env=git_env, cwd=work, stdin=subprocess.DEVNULL,\n"
    "                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)\n"
    "        if res.returncode != 0:\n"
    "            sys.stderr.write(res.stderr.decode('utf-8', 'replace'))\n"
    "            sys.exit(1)\n"
    "    ok = True\n"
    "    sys.stdout.write(json.dumps({'root': root}) + '\\n')\n"
    "    sys.stdout.flush()\n"
    "finally:\n"
    "    try: os.unlink(tar_path)\n"
    "    except OSError: pass\n"
    "    if not ok:\n"
    "        shutil.rmtree(root, ignore_errors=True)\n"
)


_REMOTE_WRITER_WATCH_PY = (
    # Member of the writer's process group that holds the only read end of a pipe whose write
    # end only the wrapper holds. If the wrapper dies without ending the group (e.g. SIGKILL
    # from job-kill), the read sees EOF and the watcher kills the whole group, itself included.
    "import os, signal, sys\n"
    "for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):\n"
    "    try: signal.signal(s, signal.SIG_IGN)\n"
    "    except (OSError, ValueError): pass\n"
    "fd = int(sys.argv[1])\n"
    "while True:\n"
    "    try:\n"
    "        if not os.read(fd, 1):\n"
    "            break\n"
    "    except InterruptedError:\n"
    "        continue\n"
    "    except OSError:\n"
    "        break\n"
    "os.killpg(os.getpgrp(), signal.SIGKILL)\n"
)


_REMOTE_WRITER_RUN_PY = (
    "import json, os, signal, subprocess, sys, threading, time\n"
    "root, writer_cmd = sys.argv[1], sys.argv[2]\n"
    + "watch_py = " + repr(_REMOTE_WRITER_WATCH_PY) + "\n"
    + "work = os.path.join(root, 'work')\n"
    "empty_home = os.path.join(root, 'home')\n"
    "vm_tmp = os.path.join(root, 'tmp')\n"
    "log_path = os.path.join(root, 'writer.log')\n"
    "status_path = os.path.join(root, 'writer.status.json')\n"
    # The exit sentinel (writer.status.json) is the proof that the writer ended: it is written
    # only after the writer exited AND its process group is proven empty (os.killpg(pgid, 0)
    # raises ProcessLookupError). The writer runs in its own process group, so the writer and
    # every descendant that stays in that group end with one os.killpg, on Linux and macOS
    # alike, with no /proc or prctl. Anything not proven empty is ambiguous: no sentinel.
    "def _group_kw(pgid):\n"
    "    if sys.version_info >= (3, 11):\n"
    "        return {'process_group': pgid}\n"
    "    return {'preexec_fn': lambda: os.setpgid(0, pgid)}\n"
    "terminated = []\n"
    "pgid = None\n"
    "children = []\n"
    "def _kill_group():\n"
    "    if pgid is None:\n"
    "        return\n"
    "    try: os.killpg(pgid, signal.SIGKILL)\n"
    "    except OSError: pass\n"
    "def _end_group(limit_s=10.0):\n"
    # True only once the group is proven empty; False if it is still not empty at the bound;
    # None if the probe cannot tell. Only True lets the sentinel be written.
    "    if pgid is None:\n"
    "        return None\n"
    "    end = time.monotonic() + limit_s\n"
    "    while True:\n"
    "        _kill_group()\n"
    "        for child in children:\n"
    "            try: child.poll()\n"
    "            except OSError: pass\n"
    "        try:\n"
    "            os.killpg(pgid, 0)\n"
    "        except ProcessLookupError:\n"
    "            return True\n"
    "        except PermissionError:\n"
    "            pass\n"
    "        except OSError:\n"
    "            return None\n"
    "        if time.monotonic() >= end:\n"
    "            return False\n"
    "        time.sleep(0.01)\n"
    "def _on_term(sig, _frame):\n"
    "    terminated.append(sig)\n"
    "    _kill_group()\n"
    "signal.signal(signal.SIGTERM, _on_term)\n"
    "rfd, wfd = os.pipe()\n"
    "watcher = subprocess.Popen(\n"
    "    [sys.executable, '-I', '-B', '-c', watch_py, str(rfd)], pass_fds=(rfd,),\n"
    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    "    **_group_kw(0),\n"
    ")\n"
    "os.close(rfd)\n"
    "children.append(watcher)\n"
    "pgid = watcher.pid\n"
    "proc = None\n"
    "start_err = None\n"
    "if terminated:\n"
    "    _kill_group()\n"
    "else:\n"
    "    try:\n"
    "        proc = subprocess.Popen(\n"
    "            ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "             'LANG=C', 'TMPDIR=' + vm_tmp, 'PYTHONDONTWRITEBYTECODE=1', 'sh', '-c', writer_cmd],\n"
    "            cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,\n"
    "            **_group_kw(pgid),\n"
    "        )\n"
    "        children.append(proc)\n"
    "    except (OSError, subprocess.SubprocessError) as exc:\n"
    "        start_err = exc\n"
    "    if terminated:\n"
    "        _kill_group()\n"
    "tail = [b'']\n"
    "def _read_out():\n"
    "    while True:\n"
    "        try:\n"
    "            chunk = proc.stdout.read(4096)\n"
    "        except (OSError, ValueError):\n"
    "            return\n"
    "        if not chunk:\n"
    "            return\n"
    "        tail[0] = (tail[0] + chunk)[-8192:]\n"
    "reader = None\n"
    "if proc is not None:\n"
    "    reader = threading.Thread(target=_read_out, daemon=True)\n"
    "    reader.start()\n"
    "    rc = proc.wait()\n"
    "else:\n"
    "    rc = None\n"
    # Every member of the writer's group (descendants included) is ended here, then the group
    # must be proven empty before anything below can claim that the writer ended.
    "group_gone = _end_group()\n"
    "if reader is not None:\n"
    "    reader.join(1.0)\n"
    "fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)\n"
    "with os.fdopen(fd, 'wb') as lfh:\n"
    "    lfh.write(tail[0])\n"
    "    if start_err is not None:\n"
    "        lfh.write(('writer start failed: %s\\n' % type(start_err).__name__).encode('ascii'))\n"
    "if group_gone is not True:\n"
    "    sys.exit(125)\n"
    "if terminated:\n"
    "    st = {'status': 'killed', 'signal': terminated[0]}\n"
    "elif rc is None:\n"
    "    sys.exit(125)\n"
    "elif rc < 0:\n"
    "    st = {'status': 'killed', 'signal': -rc}\n"
    "else:\n"
    "    st = {'status': 'exited', 'exit_code': rc}\n"
    "tmp_status = status_path + '.tmp'\n"
    "sfd = os.open(tmp_status, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)\n"
    "with os.fdopen(sfd, 'w', encoding='utf-8') as sfh:\n"
    "    json.dump(st, sfh)\n"
    "os.replace(tmp_status, status_path)\n"
    "if terminated:\n"
    "    sys.exit(128 + terminated[0])\n"
    "sys.exit(128 + (-rc) if rc < 0 else rc)\n"
)


_REMOTE_WRITER_FINISH_PY = (
    "import base64, json, os, shutil, signal, subprocess, sys\n"
    "root, suite_cmd, allow_suite = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "work = os.path.join(root, 'work')\n"
    "empty_home = os.path.join(root, 'home')\n"
    "vm_tmp = os.path.join(root, 'tmp')\n"
    "base_git = os.path.join(root, 'base.git')\n"
    "log_path = os.path.join(root, 'writer.log')\n"
    "status_path = os.path.join(root, 'writer.status.json')\n"
    "def read_tail(path, limit=8192):\n"
    "    try:\n"
    "        with open(path, 'rb') as fh:\n"
    "            fh.seek(0, os.SEEK_END)\n"
    "            size = fh.tell()\n"
    "            fh.seek(max(0, size - limit))\n"
    "            return fh.read(limit).decode('utf-8', 'replace')\n"
    "    except OSError:\n"
    "        return ''\n"
    "def write_err(text):\n"
    "    if text:\n"
    "        sys.stderr.write(text)\n"
    "        if not text.endswith('\\n'):\n"
    "            sys.stderr.write('\\n')\n"
    "status_read = []\n"
    "def run():\n"
    "    writer_tail = read_tail(log_path)\n"
    "    try:\n"
    "        with open(status_path, 'r', encoding='utf-8') as fh:\n"
    "            wstat = json.load(fh)\n"
    "    except (OSError, ValueError):\n"
    "        write_err(writer_tail)\n"
    "        sys.stderr.write('writer status missing\\n')\n"
    "        return (126, None)\n"
    "    if not isinstance(wstat, dict):\n"
    "        write_err(writer_tail)\n"
    "        sys.stderr.write('writer status malformed\\n')\n"
    "        return (126, None)\n"
    "    if wstat.get('status') == 'killed':\n"
    "        write_err(writer_tail)\n"
    "        sig = wstat.get('signal')\n"
    "        if type(sig) is int and sig > 0:\n"
    "            status_read.append(True)\n"
    "            return (None, sig)\n"
    "        return (126, None)\n"
    "    w_rc = wstat.get('exit_code')\n"
    "    if wstat.get('status') != 'exited' or type(w_rc) is not int:\n"
    "        write_err(writer_tail)\n"
    "        sys.stderr.write('writer status malformed\\n')\n"
    "        return (126, None)\n"
    "    status_read.append(True)\n"
    "    if w_rc != 0:\n"
    "        write_err(writer_tail)\n"
    "        return (w_rc, None)\n"
    "    if allow_suite != '1':\n"
    "        write_err(writer_tail)\n"
    "        sys.stderr.write('workro: job-wait failed\\n')\n"
    "        return (126, None)\n"
    "    git_env = {\n"
    "        'PATH': os.environ.get('PATH') or '/usr/local/bin:/usr/bin:/bin',\n"
    "        'HOME': empty_home,\n"
    "        'TMPDIR': vm_tmp,\n"
    "        'LANG': 'C',\n"
    "        'LC_ALL': 'C',\n"
    "        'GIT_DIR': base_git,\n"
    "        'GIT_WORK_TREE': work,\n"
    "        'GIT_CONFIG_NOSYSTEM': '1',\n"
    "        'GIT_CONFIG_GLOBAL': '/dev/null',\n"
    "        'GIT_CONFIG_SYSTEM': '/dev/null',\n"
    "        'GIT_TERMINAL_PROMPT': '0',\n"
    "    }\n"
    "    add_res = subprocess.run(\n"
    "        ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.autocrlf=false', 'add', '-A'],\n"
    "        env=git_env, cwd=work, stdin=subprocess.DEVNULL,\n"
    "        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,\n"
    "    )\n"
    "    if add_res.returncode != 0:\n"
    "        write_err(writer_tail)\n"
    "        write_err(add_res.stderr.decode('utf-8', 'replace'))\n"
    "        return (1, None)\n"
    "    suite_tail = b''\n"
    "    with subprocess.Popen(\n"
    "        ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "         'LANG=C', 'TMPDIR=' + vm_tmp, 'PYTHONDONTWRITEBYTECODE=1', 'sh', '-c', suite_cmd],\n"
    "        cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,\n"
    "    ) as proc:\n"
    "        while True:\n"
    "            chunk = proc.stdout.read(4096)\n"
    "            if not chunk:\n"
    "                break\n"
    "            suite_tail = (suite_tail + chunk)[-8192:]\n"
    "        s_rc = proc.wait()\n"
    "    write_err(writer_tail)\n"
    "    if suite_tail:\n"
    "        write_err(suite_tail.decode('utf-8', 'replace'))\n"
    "    if s_rc < 0:\n"
    "        return (None, -s_rc)\n"
    "    if s_rc != 0:\n"
    "        return (s_rc, None)\n"
    # The index holds the writer's work tree (git add -A above, before the suite ran);
    # git diffs it against the recorded base commit and its exact bytes travel base64-encoded.
    "    diff_res = subprocess.run(\n"
    "        ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.quotepath=off',\n"
    "         '-c', 'core.autocrlf=false', '-c', 'diff.noprefix=false', '-c', 'diff.mnemonicPrefix=false',\n"
    "         'diff', '--cached', '--binary', '--full-index', '-M',\n"
    "         '--no-color', '--no-ext-diff', '--no-textconv', 'HEAD', '--'],\n"
    "        env=git_env, cwd=work, stdin=subprocess.DEVNULL,\n"
    "        stdout=subprocess.PIPE, stderr=subprocess.PIPE,\n"
    "    )\n"
    "    if diff_res.returncode != 0:\n"
    "        write_err(diff_res.stderr.decode('utf-8', 'replace'))\n"
    "        return (1, None)\n"
    "    patch_b64 = base64.b64encode(diff_res.stdout).decode('ascii')\n"
    "    sys.stdout.write(json.dumps({'patch_b64': patch_b64}) + '\\n')\n"
    "    sys.stdout.flush()\n"
    "    return (0, None)\n"
    "rc, kill_sig = 1, None\n"
    "try:\n"
    "    rc, kill_sig = run()\n"
    "finally:\n"
    "    shutil.rmtree(root, ignore_errors=True)\n"
    "if status_read and (rc != 0 or kill_sig is not None):\n"
    "    sys.stdout.write(json.dumps({'writer_status_read': True}) + '\\n')\n"
    "    sys.stdout.flush()\n"
    "if kill_sig is not None:\n"
    "    sys.stderr.flush()\n"
    "    try: signal.signal(kill_sig, signal.SIG_DFL)\n"
    "    except (OSError, ValueError): pass\n"
    "    try: os.kill(os.getpid(), kill_sig)\n"
    "    except (OSError, ValueError): pass\n"
    "    sys.exit(128 + kill_sig)\n"
    "sys.exit(rc)\n"
)


_REMOTE_WRITER_CLEANUP_PY = (
    "import json, os, shutil, sys\n"
    "root, tar_path = sys.argv[1], sys.argv[2]\n"
    "if root:\n"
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


_REMOTE_VM_ACCEPT_SUITE = """\
import json, os, re, subprocess, time

with open("task.json", encoding="utf-8") as stream:
    task = json.load(stream)
if (not re.fullmatch(r"https://github[.]com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+[.]git", task["url"])
        or not re.fullmatch(r"[0-9a-f]{40}", task["sha"])):
    raise SystemExit("invalid checkout target")
os.mkdir("repo")
os.chdir("repo")
git_env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_ALLOW_PROTOCOL="https")
git = ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false"]
for args in (["init", "--quiet", "--template="],
             ["fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules", "--", task["url"], task["sha"]],
             ["checkout", "--quiet", "--detach", "FETCH_HEAD"]):
    subprocess.run(git + args, env=git_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
sha = subprocess.check_output(git + ["rev-parse", "HEAD"], env=git_env, text=True).strip()
if sha != task["sha"]:
    raise SystemExit("checkout SHA mismatch")
git_env.pop("GIT_ALLOW_PROTOCOL")
results = []
for command in task["commands"]:
    started = time.monotonic()
    tail = b""
    with subprocess.Popen(["sh", "-c", command], env=git_env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            tail = (tail + chunk)[-8192:]
        code = proc.wait()
    if len(tail) == 8192:
        tail = tail.partition(bytes([10]))[2]
    results.append(dict(exit_code=code, duration_ms=int((time.monotonic()-started)*1000),
                        output_tail=tail.decode("utf-8", "replace")))
print(json.dumps(dict(sha=sha, results=results)))
"""


class _RunInterrupted(BaseException):
    def __init__(self, signum: int) -> None:
        self.signum = signum


def _interrupt_run(signum: int, _frame: Any) -> None:
    # Further cancellation signals do not interrupt teardown.
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGUSR1):
        signal.signal(sig, signal.SIG_IGN)
    raise _RunInterrupted(signum)


class _CliError(Exception):
    pass


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliError(message)

    def exit(self, status: int = 0, message: Optional[str] = None) -> None:
        raise _CliError(message or "")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_ssh_path_component(raw: str) -> bool:
    norm = os.path.normpath(raw)
    return ".ssh" in Path(raw).parts or norm == "/etc/ssh" or norm.startswith("/etc/ssh/")


def _parse_int_range(raw: Optional[str], default: int, lo: int, hi: int) -> Optional[int]:
    if raw is None:
        return default
    if type(raw) is not str or len(raw) > 20 or not _DECIMAL_INT_RE.fullmatch(raw):
        return None
    val = int(raw)
    return val if lo <= val <= hi else None


def _emit(payload: Dict[str, Any], rc: int) -> int:
    data = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if len(data) > MAX_OUTPUT_LIMIT:
        data = (json.dumps(
            {"status": "error", "truncated": True, "error": "output_overflow", "ambiguous": True},
            separators=(",", ":"), sort_keys=True,
        ) + "\n").encode("utf-8")
        rc = 4
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
    return rc


def _emit_run_err(error: str, rc: int, *, http_status: Optional[int] = None, ambiguous: bool = False,
                  timed_out: bool = False, truncated: bool = False, raw_rc: Optional[int] = None,
                  emit: Any = None) -> int:
    doc: Dict[str, Any] = {"status": "error", "error": error}
    if type(http_status) is int:
        doc["http_status"] = http_status
    if ambiguous:
        doc["ambiguous"] = True
    if timed_out:
        doc["timed_out"] = True
    if truncated:
        doc["truncated"] = True
    if type(raw_rc) is int:
        doc["raw_rc"] = raw_rc
    return (emit or _emit)(doc, rc)


def _is_pid_dead(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH


def _is_pgid_dead(pgid: int) -> bool:
    if type(pgid) is not int or pgid <= 0:
        return False
    if os.name != "posix":
        return _is_pid_dead(pgid)
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError as exc:
        return exc.errno == errno.ESRCH


# --- SEI CERT FIO02-C: component-wise O_DIRECTORY | O_NOFOLLOW + pinned dir_fd ---

def _open_or_mkdir_at(parent_fd: int, name: str, *, create: bool) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd)


def _pinned_dir_path(dir_fd: int, fallback: Path) -> Path:
    """Return /proc/self/fd/<fd> when supported and samestat-verified, else verified fallback."""
    fd_stat = os.fstat(dir_fd)
    proc_dir = Path(f"/proc/self/fd/{dir_fd}")
    try:
        if os.path.samestat(fd_stat, os.stat(proc_dir)):
            return proc_dir
    except OSError:
        pass
    if not os.path.samestat(fd_stat, os.lstat(fallback)):
        raise OSError("pinned directory replaced")
    return fallback


def _reject_peer_rename_ancestor(st: os.stat_result) -> None:
    if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.geteuid()):
        raise OSError("ancestor type/owner invalid")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not st.st_mode & stat.S_ISVTX:
        raise OSError("ancestor writable by group or others")


def _publish_state_marker(parent_fd: int, marker: str, identity: bytes) -> None:
    temp = ".workro-vm-state-tmp-" + secrets.token_hex(16)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
    try:
        with os.fdopen(fd, "wb") as marker_file:
            os.fchmod(marker_file.fileno(), 0o600)
            marker_file.write(identity)
            marker_file.flush()
            os.fsync(marker_file.fileno())
        try:
            os.link(temp, marker, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        except FileExistsError:
            pass  # Another initializer published its identity. The caller verifies it.
    finally:
        os.unlink(temp, dir_fd=parent_fd)


def _open_pinned_state_at(parent_fd: int, name: str, *, create: bool) -> int:
    # Keep the marker beside VM_STATE, so renaming VM_STATE leaves its identity behind.
    marker = ".workro-vm-state-" + hashlib.sha256(os.fsencode(name)).hexdigest()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        marker_fd = os.open(marker, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        marker_fd = None
    try:
        state_fd = _open_or_mkdir_at(parent_fd, name, create=create and marker_fd is None)
        try:
            st = os.fstat(state_fd)
            if st.st_uid != os.geteuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise OSError("state directory owner/mode invalid")
            identity = f"{st.st_dev}:{st.st_ino}\n".encode("ascii")
            if marker_fd is None:
                _publish_state_marker(parent_fd, marker, identity)
                marker_fd = os.open(marker, flags, dir_fd=parent_fd)
            mst = os.fstat(marker_fd)
            if (not stat.S_ISREG(mst.st_mode) or mst.st_uid != os.geteuid()
                    or stat.S_IMODE(mst.st_mode) != 0o600 or os.read(marker_fd, len(identity) + 1) != identity):
                raise OSError("state directory identity mismatch")
            # A concurrent opener can see the marker before its publisher syncs the parent.
            os.fsync(parent_fd)
            return state_fd
        except BaseException:
            os.close(state_fd)
            raise
    finally:
        if marker_fd is not None:
            os.close(marker_fd)


def _open_dir_chain(raw_path: str, *, create_missing: bool, check_owner: bool) -> Tuple[int, Path]:
    if (type(raw_path) is not str or not raw_path or raw_path != raw_path.strip()
            or _has_control_chars(raw_path) or not os.path.isabs(raw_path)
            or ".." in Path(raw_path).parts or _has_ssh_path_component(raw_path)):
        raise OSError("unsafe directory path")
    norm = os.path.normpath(raw_path)
    parts = Path(norm).parts
    if len(parts) < 2:
        raise OSError("root path rejected")
    cur_fd = os.open(parts[0], _DIR_FLAGS)
    try:
        for comp in parts[1:-1]:
            if check_owner:
                _reject_peer_rename_ancestor(os.fstat(cur_fd))
            nxt = _open_or_mkdir_at(cur_fd, comp, create=create_missing)
            os.close(cur_fd)
            cur_fd = nxt
        if check_owner:
            _reject_peer_rename_ancestor(os.fstat(cur_fd))
            final_fd = _open_pinned_state_at(cur_fd, parts[-1], create=create_missing)
        else:
            final_fd = _open_or_mkdir_at(cur_fd, parts[-1], create=create_missing)
        return final_fd, Path(norm)
    finally:
        os.close(cur_fd)


def _open_regular_nofollow(raw_path: str, *, require_exec: bool = False) -> Tuple[int, os.stat_result]:
    if (type(raw_path) is not str or not raw_path or raw_path != raw_path.strip()
            or _has_control_chars(raw_path) or not os.path.isabs(raw_path)
            or ".." in Path(raw_path).parts or _has_ssh_path_component(raw_path)):
        raise OSError("unsafe file path")
    norm = os.path.normpath(raw_path)
    parent, name = os.path.dirname(norm), os.path.basename(norm)
    if not name or name in (".", ".."):
        raise OSError("invalid file name")
    parent_fd = os.open("/", _DIR_FLAGS) if parent == "/" else _open_dir_chain(parent, create_missing=False, check_owner=False)[0]
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if require_exec and (not os.path.samestat(st, os.lstat(norm)) or not os.access(norm, os.X_OK)):
            raise OSError("file is not executable")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _validate_provider_cmd(raw: Optional[str]) -> Optional[str]:
    if not _is_strict_command(raw) or _has_ssh_path_component(raw):
        return None
    try:
        fd, _ = _open_regular_nofollow(raw, require_exec=True)
        os.close(fd)
    except OSError:
        return None
    return raw


def _validate_provider_repo(raw: Optional[str]) -> Optional[str]:
    if (type(raw) is not str or not raw or raw != raw.strip() or _has_control_chars(raw)
            or ".." in Path(raw).parts or _has_ssh_path_component(raw)):
        return None
    return raw


def _open_sessions_dir(raw_state: Optional[str]) -> Tuple[int, Path]:
    state_fd, state_path = _open_dir_chain(raw_state or "", create_missing=True, check_owner=True)
    try:
        sess_fd = _open_or_mkdir_at(state_fd, "vm-sessions", create=True)
    finally:
        os.close(state_fd)
    try:
        st = os.fstat(sess_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            raise OSError("vm-sessions type/owner invalid")
        os.fchmod(sess_fd, 0o700)
        sess_path = state_path / "vm-sessions"
        if not os.path.samestat(st, os.lstat(sess_path)):
            raise OSError("vm-sessions replaced")
        return sess_fd, sess_path
    except BaseException:
        os.close(sess_fd)
        raise


def _remove_tree_at(parent_fd: int, name: str) -> None:
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError("symlink rejected")
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    sub_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        for entry in os.listdir(sub_fd):
            _remove_tree_at(sub_fd, entry)
    finally:
        os.close(sub_fd)
    os.rmdir(name, dir_fd=parent_fd)


def _wipe_run_tmp_at(sess_fd: int, handle: str) -> bool:
    try:
        st = os.stat("run_tmp", dir_fd=sess_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    try:
        rt_fd = os.open("run_tmp", _DIR_FLAGS, dir_fd=sess_fd)
    except OSError:
        return False
    try:
        _remove_tree_at(rt_fd, handle)
        return True
    except OSError:
        return False
    finally:
        os.close(rt_fd)


# --- SQLite WAL state store (pinned via dir_fd + post-connect inode verification) ---

def _validate_db_files(sess_fd: int, *, chmod_0600: bool = False) -> None:
    euid = os.geteuid()
    for fname in ("state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"):
        try:
            st = os.stat(fname, dir_fd=sess_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != euid:
            raise OSError(f"invalid state db file: {fname}")
        if not chmod_0600 or stat.S_IMODE(st.st_mode) == 0o600:
            continue
        try:
            fd = os.open(fname, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sess_fd)
        except FileNotFoundError:
            continue
        try:
            if not os.path.samestat(os.fstat(fd), st):
                raise OSError(f"state db file replaced: {fname}")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def _process_fd_snapshot() -> set:
    """Return fd numbers that are open now. Skip entries that die with the listing fd."""
    for base in ("/proc/self/fd", "/dev/fd"):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        open_fds = set()
        for name in names:
            if not name.isdigit():
                continue
            fd = int(name)
            try:
                os.fstat(fd)
            except OSError:
                continue
            open_fds.add(fd)
        return open_fds
    raise OSError("cannot enumerate process file descriptors")


def _new_fd_matches_stat(before: set, expected_stat: os.stat_result) -> bool:
    """True when a file descriptor opened after ``before`` still names ``expected_stat``."""
    for base in ("/proc/self/fd", "/dev/fd"):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            if not name.isdigit():
                continue
            fd = int(name)
            if fd in before:
                continue
            try:
                st = os.fstat(fd)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and os.path.samestat(st, expected_stat):
                return True
        return False
    raise OSError("cannot enumerate process file descriptors")


def _verify_db_inode(
    conn: sqlite3.Connection, sess_fd: int, sess_path: Path, expected_stat: os.stat_result, before_fds: set,
) -> None:
    """Verify the file SQLite holds open is the pre-open inode, not the path's current inode.

    ``PRAGMA database_list`` is only the pathname passed to ``sqlite3_open``. A swap can
    restore that path before ``lstat``, so the open fd is the identity that counts.
    """
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        raise OSError("sqlite database_list empty")
    opened_path = row[2]
    st_at = os.stat("state.sqlite3", dir_fd=sess_fd, follow_symlinks=False)
    if (not os.path.samestat(st_at, expected_stat)
            or not os.path.samestat(os.lstat(opened_path), expected_stat)
            or not os.path.samestat(os.fstat(sess_fd), os.lstat(sess_path))
            or not _new_fd_matches_stat(before_fds, expected_stat)):
        raise OSError("state db inode mismatch")


def _set_db_busy_timeout(conn: sqlite3.Connection, deadline: float) -> None:
    rem_s = deadline - time.monotonic()
    if rem_s <= 0:
        raise sqlite3.OperationalError("operation deadline exceeded")
    rem_ms = min(MAX_DB_BUSY_MS, max(1, int(rem_s * 1000)))
    conn.execute(f"PRAGMA busy_timeout = {rem_ms}")


def _open_state_db(sess_fd: int, sess_path: Path, deadline: float) -> sqlite3.Connection:
    _validate_db_files(sess_fd, chmod_0600=True)
    try:
        db_fd = os.open("state.sqlite3", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=sess_fd)
    except FileExistsError:
        db_fd = os.open("state.sqlite3", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sess_fd)
    try:
        expected_stat = os.fstat(db_fd)
        if not stat.S_ISREG(expected_stat.st_mode) or expected_stat.st_uid != os.geteuid():
            raise OSError("state.sqlite3 type/owner invalid")
        os.fchmod(db_fd, 0o600)

        rem_s = deadline - time.monotonic()
        if rem_s <= 0:
            raise sqlite3.OperationalError("operation deadline exceeded")
        rem_ms = min(MAX_DB_BUSY_MS, max(1, int(rem_s * 1000)))
        pinned_db = _pinned_dir_path(sess_fd, sess_path) / "state.sqlite3"
        before_fds = _process_fd_snapshot()
        conn = sqlite3.connect(str(pinned_db), timeout=rem_ms / 1000.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            _verify_db_inode(conn, sess_fd, sess_path, expected_stat, before_fds)
            # PRAGMA database_list reads connection metadata. Close the inode
            # check fd before the statements below take any SQLite locks.
            # Closing any fd for a database or -shm inode drops this process's
            # POSIX locks on that inode, including those held by SQLite.
            os.close(db_fd)
            db_fd = None
            while True:
                _set_db_busy_timeout(conn, deadline)
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = FULL")
                    _set_db_busy_timeout(conn, deadline)
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for stmt in _SCHEMA_STMTS:
                            conn.execute(stmt)
                        slot_cols = {r[1] for r in conn.execute("PRAGMA table_info(slot)").fetchall()}
                        if "provider_pgid" not in slot_cols:
                            conn.execute("ALTER TABLE slot ADD COLUMN provider_pgid INTEGER")
                        if "image" not in slot_cols:
                            conn.execute("ALTER TABLE slot ADD COLUMN image TEXT")
                        run_cols = {r[1] for r in conn.execute("PRAGMA table_info(run_claim)")}
                        if "teardown_reason" not in run_cols:
                            conn.execute("ALTER TABLE run_claim ADD COLUMN teardown_reason TEXT")
                        conn.execute("COMMIT")
                    except BaseException:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
                    break
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
                        continue
                    raise
            _validate_db_files(sess_fd)
            return conn
        except BaseException:
            conn.close()
            raise
    finally:
        if db_fd is not None:
            os.close(db_fd)


@contextmanager
def _tx(conn: sqlite3.Connection, deadline: float) -> Iterator[sqlite3.Connection]:
    _set_db_busy_timeout(conn, deadline)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _cooldown_status_in_tx(conn: sqlite3.Connection) -> Tuple[str, Optional[int]]:
    row = conn.execute("SELECT http_status, backoff_until_epoch FROM cooldown WHERE id = 1").fetchone()
    if row is None:
        return "none", None
    code, until = row["http_status"], row["backoff_until_epoch"]
    if code in (401, 403) or until is None or time.time() < until:
        return "active", code
    return "expired", code


def _persist_cooldown_in_tx(
    conn: sqlite3.Connection, *, provider: str, account: Optional[str], http_status: int,
    handle: Optional[str], post_create: bool, reason: str, retry_after_s: Optional[int] = None,
) -> None:
    now = int(time.time())
    if http_status == 429:
        wait_s = max(MIN_429_BACKOFF_S, retry_after_s) if (type(retry_after_s) is int and 0 <= retry_after_s <= MAX_RETRY_AFTER_S) else MIN_429_BACKOFF_S
        backoff_until: Optional[int] = now + wait_s
    else:
        backoff_until = None
    eff_code = http_status
    existing = conn.execute("SELECT http_status, backoff_until_epoch FROM cooldown WHERE id = 1").fetchone()
    if existing is not None:
        if existing["http_status"] in (401, 403) and http_status == 429:
            eff_code, backoff_until = existing["http_status"], None
        elif existing["http_status"] == 429 and http_status == 429 and type(existing["backoff_until_epoch"]) is int and type(backoff_until) is int:
            backoff_until = max(existing["backoff_until_epoch"], backoff_until)
    conn.execute(
        """INSERT INTO cooldown (id, provider, account, http_status, recorded_at_epoch, backoff_until_epoch, handle, post_create, reason)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET provider=excluded.provider, account=excluded.account,
             http_status=excluded.http_status, recorded_at_epoch=excluded.recorded_at_epoch,
             backoff_until_epoch=excluded.backoff_until_epoch, handle=excluded.handle,
             post_create=excluded.post_create, reason=excluded.reason""",
        (provider, account, eff_code, now, backoff_until, handle, int(bool(post_create)), reason),
    )
    if post_create and handle is not None:
        conn.execute("UPDATE slot SET quiet_stop = 1, quiet_stop_http_status = ? WHERE id = 1 AND handle = ?", (http_status, handle))


def _valid_slot_ids(row: sqlite3.Row) -> Optional[Tuple[str, str, str]]:
    pid, account, vm_id = row["provider"], row["account"], row["vm_id"]
    account_pattern = _INSTABOX_ACCOUNT_RE if pid == "instabox" else _ACCOUNT_RE
    machine_pattern = _INSTABOX_ID_RE if pid == "instabox" else _VM_ID_RE
    if (type(pid) is str and _PROVIDER_ID_RE.fullmatch(pid)
            and type(account) is str and account_pattern.fullmatch(account)
            and type(vm_id) is str and machine_pattern.fullmatch(vm_id)):
        return pid, account, vm_id
    return None


# --- Provider environment & invocation ---

def _build_provider_env(extra: Optional[Dict[str, str]] = None) -> Tuple[Optional[Dict[str, str]], str]:
    raw_path = os.environ.get("PATH") or os.defpath
    env: Dict[str, str] = {"PATH": raw_path if ("\x00" not in raw_path) else os.defpath}
    for key in KEYLESS_ENV_ALLOWLIST:
        val = os.environ.get(key)
        if type(val) is str and "\x00" not in val:
            env[key] = val
    test_mode = os.environ.get("WORKRO_VM_TEST_MODE")
    test_api = os.environ.get("VM_TEST_API")
    if test_api is not None and test_api != "":
        m = _LOOPBACK_API_RE.fullmatch(test_api)
        if test_mode != "1" or not m or not (1 <= int(m.group(1)) <= 65535):
            return None, "invalid_test_api"
        env["VM_TEST_API"] = test_api
        env["WORKRO_VM_TEST_MODE"] = "1"
    elif test_mode is not None and test_mode not in ("", "0", "1"):
        return None, "invalid_test_api"
    if extra:
        for k, v in extra.items():
            if k == "PROVIDER_CALL" and type(v) is str and _CORRELATION_ID_RE.fullmatch(v):
                env[k] = v
    return env, ""


def _set_active_provider(proc: Optional[subprocess.Popen]) -> None:
    global _ACTIVE_PROVIDER_PROC
    _ACTIVE_PROVIDER_PROC = proc


def _handle_term_signal(signum: int, _frame: Any) -> None:
    if _ACTIVE_PROVIDER_PROC is not None:
        _kill_process_group(_ACTIVE_PROVIDER_PROC, graceful_s=0.0, reap_timeout_s=0.3)
    os._exit(128 + signum)


def _run_provider(
    argv: Sequence[str], *, deadline: float, cap_s: Optional[float] = None,
    max_stdout_bytes: int = CONTROL_MAX_STDOUT_BYTES, extra_env: Optional[Dict[str, str]] = None,
    cwd: Optional[str] = None, on_provider_spawn: Optional[Any] = None,
) -> Tuple[Optional[int], bytes, Optional[str]]:
    rem = deadline - time.monotonic()
    if rem <= 0:
        return None, b"", "provider_timeout"
    child_env, env_err = _build_provider_env(extra=extra_env)
    if child_env is None:
        return None, b"", env_err

    def _on_spawn(proc: Optional[subprocess.Popen]) -> None:
        _set_active_provider(proc)
        if on_provider_spawn is not None:
            on_provider_spawn(proc)

    rc, out, _, fail = _run_proc_capped(
        argv, min(rem, cap_s) if cap_s is not None else rem, child_env, max_stdout_bytes,
        capture_stderr=False, on_spawn=_on_spawn, graceful_kill_s=0.0,
        cwd=cwd,
    )
    return rc, (out or b""), ("provider_timeout" if fail == "outer_timeout" else fail)


def _http_and_retry(doc: Optional[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    if not isinstance(doc, dict):
        return None, None
    hs, ra = doc.get("http_status"), doc.get("retry_after")
    return (hs if type(hs) is int else None), (ra if type(ra) is int and 0 <= ra <= MAX_RETRY_AFTER_S else None)


# --- Tarball: copy FIRST from open fd into pinned private stage, THEN validate staged copy ---

class _BoundedReader:
    """Wrap a binary stream with a hard byte cap and monotonic deadline for shutil.copyfileobj."""
    def __init__(self, fh: Any, max_bytes: int, deadline: float) -> None:
        self._fh = fh
        self._rem = max_bytes
        self._deadline = deadline

    def read(self, size: int = -1) -> bytes:
        if time.monotonic() >= self._deadline:
            raise TimeoutError("staging deadline exceeded")
        chunk = self._fh.read(size if (size and size > 0) else 65536)
        if not chunk:
            return chunk
        self._rem -= len(chunk)
        if self._rem < 0:
            raise ValueError("tar grew past cap")
        return chunk


def _validate_tar_stream(fh: Any, deadline: float) -> bool:
    try:
        with tarfile.open(fileobj=fh, mode="r:*") as tf:
            count, total_bytes = 0, 0
            for m in tf:
                count += 1
                if ((count & 0xFF) == 0 and time.monotonic() >= deadline) or count > MAX_TAR_MEMBERS:
                    return False
                if (m.issym() or m.islnk() or m.isdev() or m.isfifo()
                        or not (m.isreg() or m.isdir()) or m.size < 0
                        or not m.name or "\x00" in m.name or "\\" in m.name or m.name.startswith("/")
                        or any(p == ".." for p in PurePosixPath(m.name).parts)):
                    return False
                total_bytes += m.size
                if total_bytes > MAX_TAR_EXTRACT_BYTES:
                    return False
            return count > 0
    except (tarfile.TarError, OSError, EOFError, ValueError):
        return False


@contextmanager
def _validated_staged_tarball(raw_path: str, sess_fd: int, sess_path: Path, deadline: float) -> Iterator[Optional[Tuple[str, str]]]:
    """Copy source fd into private 0600 staged file via mkstemp, validate the staged copy, yield (cwd, name)."""
    stage_fd: Optional[int] = None
    staged_name: Optional[str] = None
    try:
        tar_fd, st = _open_regular_nofollow(raw_path, require_exec=False)
    except OSError:
        yield None
        return
    try:
        if st.st_size <= 0 or st.st_size > MAX_TAR_BYTES:
            yield None
            return
        stage_fd = _open_or_mkdir_at(sess_fd, "stage", create=True)
        os.fchmod(stage_fd, 0o700)
        stage_pinned = _pinned_dir_path(stage_fd, sess_path / "stage")
        out_fd, staged_full = tempfile.mkstemp(prefix="tar-", suffix=".tar", dir=str(stage_pinned))
        staged_name = os.path.basename(staged_full)
        try:
            os.fchmod(out_fd, 0o600)
            out_stat = os.fstat(out_fd)
            if not os.path.samestat(out_stat, os.stat(staged_name, dir_fd=stage_fd, follow_symlinks=False)):
                raise OSError("staged file mismatch")
            with os.fdopen(tar_fd, "rb") as src_fh:
                tar_fd = -1
                with os.fdopen(out_fd, "w+b") as dst_fh:
                    out_fd = -1
                    shutil.copyfileobj(_BoundedReader(src_fh, MAX_TAR_BYTES, deadline), dst_fh, length=65536)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
                    # Validate the private staged copy itself (immune to in-place source writes).
                    dst_fh.seek(0)
                    if not _validate_tar_stream(dst_fh, deadline):
                        yield None
                        return
        finally:
            if out_fd >= 0:
                os.close(out_fd)

        # Verify stage dir & staged file inode right before handing (cwd, filename) to push.
        push_cwd = str(_pinned_dir_path(stage_fd, sess_path / "stage"))
        if not os.path.samestat(out_stat, os.stat(staged_name, dir_fd=stage_fd, follow_symlinks=False)):
            yield None
            return
        yield push_cwd, staged_name
    except (OSError, TimeoutError, ValueError):
        yield None
    finally:
        if tar_fd >= 0:
            os.close(tar_fd)
        if stage_fd is not None:
            if staged_name is not None:
                try:
                    os.unlink(staged_name, dir_fd=stage_fd)
                except OSError:
                    pass
            os.close(stage_fd)


# --- Provider contract validators ---

def _repo_allowed(env: Dict[str, str], deadline: float) -> bool:
    repo = _validate_provider_repo(env.get("PROVIDER_REPO"))
    policy = env.get("WORKRO_REPO_POLICY", "")
    cloud = env.get("WORKRO_CLOUD_LANE_FILE", "")
    if not repo or not os.path.isabs(repo):
        return False
    try:
        for path in (policy, cloud):
            fd, _ = _open_regular_nofollow(path)
            os.close(fd)
        rules = read_config_object(policy)
        if any(not key or _has_control_chars(key) for key in rules):
            return False
    except (ValueError, OSError):
        return False
    script = default_legacy_vm_dir().parent / "legion" / "policy.sh"
    rc, out, _, _ = _run_proc_capped(
        ["/bin/bash", "-c", '. "$1" && repo_egress_verdict "$2"', "_", str(script), repo],
        deadline - time.monotonic(), env, 128, graceful_kill_s=0.0,
    )
    return rc == 0 and out == b"allow\n"


def _instabox_available(account: str, free: Dict[str, str]) -> bool:
    state = Path(os.environ["VM_STATE"])
    base = Path(os.environ.get("WORKRO_VM_STATE_BASE", ""))
    if base not in state.parents or ".." in str(state) or account not in free:
        return False
    for folder in ("cooldown", "quarantine"):
        try:
            fd, _ = _open_regular_nofollow(str(state / folder / account))
            with os.fdopen(fd, "rb") as marker:
                raw = marker.read(22).removesuffix(b"\n")
            if not re.fullmatch(rb"[0-9]{1,20}", raw) or int(raw) > time.time():
                return False
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return True


def _instabox_caps_valid(caps: Optional[Dict[str, Any]]) -> bool:
    return bool(caps and caps.get("tier") == "instabox" and caps.get("max_runtime") is False
                and caps.get("accept") is True and caps.get("labels") is True
                and type(caps.get("max_concurrent")) is int and caps["max_concurrent"] > 0
                and caps.get("route_order_ok", True) is True and caps.get("repo_allowed", True) is True
                and caps.get("egress_enforced", True) is True and caps.get("correlation_key", False) is False
                and caps.get("strict_manual_reconcile", True) is True)

def _validate_caps_doc(caps: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    if caps is None:
        return "denied", "provider_contract_unverified"
    if caps.get("max_runtime") is not True or caps.get("egress_enforced") is not True:
        return "denied", "provider_contract_unverified"
    if caps.get("repo_allowed") is not True:
        return "denied", "egress_denied" if caps.get("repo_allowed") is False else "provider_contract_unverified"
    corr, manual = caps.get("correlation_key"), caps.get("strict_manual_reconcile")
    if (corr is not None and type(corr) is not bool) or (manual is not None and type(manual) is not bool):
        return "denied", "provider_contract_unverified"
    if corr is not True and manual is not True:
        return "denied", "provider_contract_unverified"
    if caps.get("max_concurrent") is not None and (type(caps["max_concurrent"]) is not int or caps["max_concurrent"] < 1):
        return "denied", "provider_contract_unverified"
    issue_cert, accept = caps.get("issue_ssh_cert"), caps.get("accept")
    if (issue_cert is not None and type(issue_cert) is not bool) or type(accept) is not bool:
        return "denied", "provider_contract_unverified"
    if accept is True:
        return "mode_a", ""
    return ("mode_b", "mode_b_not_implemented") if issue_cert is True else ("denied", "provider_contract_unverified")


def _validate_slots_doc(doc: Optional[Dict[str, Any]]) -> Optional[int]:
    if doc is None:
        return None
    total, labeled, unlabeled = doc.get("total"), doc.get("labeled"), doc.get("unlabeled")
    if all(type(v) is int and v >= 0 for v in (total, labeled, unlabeled)) and labeled + unlabeled == total:
        return total
    return None


def _parse_token_list(raw: bytes, key: str, pattern: re.Pattern) -> Optional[List[str]]:
    doc = _decode_json_object(raw)
    if doc is None:
        try:
            items = raw.decode("ascii").removesuffix("\n").split("\n")
        except UnicodeDecodeError:
            return None
    else:
        items = doc.get(key)
    if type(items) is not list or not items:
        return None
    if all(type(x) is str and pattern.fullmatch(x) for x in items) and len(set(items)) == len(items):
        return items
    return None


def _parse_instabox_create(raw: bytes) -> Optional[str]:
    try:
        lines = raw.decode("ascii").removesuffix("\n").split("\n")
    except UnicodeDecodeError:
        return None
    if len(lines) == 2 and re.fullmatch(r"image_id=[A-Za-z0-9_-]{1,128}", lines[1]):
        lines.pop()
    return lines[0] if len(lines) == 1 and _INSTABOX_ID_RE.fullmatch(lines[0]) else None


def _parse_instabox_list(raw: bytes) -> Optional[List[Tuple[str, str, str]]]:
    """Parse inventory for manual inspection. Task labels cannot prove correlation."""
    rows = []
    seen = set()
    try:
        lines = raw.decode("ascii").removesuffix("\n").split("\n") if raw else []
    except UnicodeDecodeError:
        return None
    for line in lines:
        fields = line.split("\t")
        if len(fields) != 3:
            return None
        machine, label, ownership = fields
        if (not _INSTABOX_ID_RE.fullmatch(machine) or machine in seen
                or not re.fullmatch(r"[A-Za-z0-9._:-]{1,512}", label) or ownership not in ("own", "foreign")):
            return None
        seen.add(machine)
        rows.append((machine, label, ownership))
    return rows


def _parse_authoritative_list(raw: bytes) -> Optional[List[Tuple[str, str, str]]]:
    doc = _decode_json_object(raw)
    if doc is None or doc.get("authoritative") is not True or type(doc.get("machines")) is not list:
        return None
    rows: List[Tuple[str, str, str]] = []
    for item in doc["machines"]:
        if type(item) is not dict:
            return None
        vid, cid, own = item.get("vm_id"), item.get("correlation_id"), item.get("ownership")
        if (type(vid) is not str or not _VM_ID_RE.fullmatch(vid)
                or type(cid) is not str or not cid or cid != cid.strip()
                or own not in ("own", "foreign")):
            return None
        rows.append((vid, cid, own))
    return rows


# --- Verbs ---

def _instabox_lease_s(max_runtime_s: int) -> int:
    """Lease instabox records for ``max_runtime_s``: rounded-up minutes plus 15, capped."""
    minutes = (max_runtime_s + 59) // 60
    return min((minutes + 15) * 60, INSTABOX_MAX_TTL_S)


def _cmd_acquire(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, deadline: float, max_runtime_s: int) -> int:
    def _check_slot_and_cd() -> Optional[int]:
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"status": "cooling_down", "reason": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return _emit(p, 3)
        existing = conn.execute("SELECT state FROM slot WHERE id = 1").fetchone()
        if existing is not None:
            return _emit({"status": "denied", "reason": "slot_retained" if existing["state"] in ("retained", "creating") else "slot_busy"}, 2)
        return None

    with _tx(conn, deadline):
        blocked = _check_slot_and_cd()
        if blocked is not None:
            return blocked

    def _probe_cooldown(pid: str, account: Optional[str], doc: Optional[Dict[str, Any]], reason: str) -> Optional[int]:
        code, ra = _http_and_retry(doc)
        if code in QUIET_HTTP_CODES:
            with _tx(conn, deadline):
                _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=None, post_create=False, reason=reason, retry_after_s=ra)
            return _emit({"status": "cooling_down", "http_status": code, "reason": "provider_cooldown"}, 3)
        return None

    explicit = args.provider or os.environ.get("PROVIDER_ID")
    if explicit is not None:
        if not _PROVIDER_ID_RE.fullmatch(explicit):
            return _emit({"status": "denied", "reason": "invalid_provider_id"}, 2)
        providers = [explicit]
    else:
        rc, out, _ = _run_provider([provider_cmd, "--list"], deadline=deadline)
        cd_rc = _probe_cooldown("provider", None, _decode_json_object(out), "list_providers_cooldown")
        if cd_rc is not None:
            return cd_rc
        providers = _parse_token_list(out, "providers", _PROVIDER_ID_RE) if rc == 0 else None
        if not providers:
            return _emit({"status": "denied", "reason": "provider_contract_unverified"}, 2)

    chosen: Optional[Tuple[str, str, Dict[str, Any]]] = None
    saw_mode_b = saw_saturated = saw_egress = saw_contract_err = False

    def _probe_caps(pid: str, account: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
        nonlocal saw_mode_b, saw_egress, saw_contract_err
        argv = [provider_cmd, pid, "caps"] + ([account] if account is not None else [])
        c_rc, c_out, _ = _run_provider(argv, deadline=deadline)
        c_doc = _decode_json_object(c_out)
        cd_rc = _probe_cooldown(pid, account, c_doc, "caps_cooldown")
        if cd_rc is not None:
            return None, cd_rc
        if c_rc != 0:
            if c_rc == 2 and isinstance(c_doc, dict) and c_doc.get("egress_denied") is True:
                saw_egress = True
            else:
                saw_contract_err = True
            return None, None
        if pid == "instabox":
            if account is not None and _instabox_caps_valid(c_doc):
                return c_doc, None
            saw_contract_err = True
            return None, None
        m_status, m_reason = _validate_caps_doc(c_doc)
        if m_status == "mode_b":
            saw_mode_b = True
        elif m_reason == "egress_denied":
            saw_egress = True
        elif m_status == "mode_a" and c_doc is not None:
            return c_doc, None
        else:
            saw_contract_err = True
        return None, None

    for pid in providers:
        if pid == "instabox":
            free = instabox_free_accounts(os.environ)
            # Skip instabox when the lease it would actually record (requested minutes plus
            # the entry's 15 minute margin, capped at INSTABOX_MAX_TTL_S) is shorter than the
            # requested runtime; later eligible providers are still tried.
            if _instabox_lease_s(max_runtime_s) < max_runtime_s or not free:
                saw_contract_err = True
                continue
        else:
            p_caps, early_rc = _probe_caps(pid, None)
            if early_rc is not None:
                return early_rc
            if p_caps is None:
                continue

        rc, out, _ = _run_provider([provider_cmd, pid, "accounts"], deadline=deadline)
        doc = _decode_json_object(out)
        cd_rc = _probe_cooldown(pid, None, doc, "accounts_cooldown")
        if cd_rc is not None:
            return cd_rc
        if rc != 0:
            if rc == 2 and isinstance(doc, dict) and doc.get("egress_denied") is True:
                saw_egress = True
            else:
                saw_contract_err = True
            continue
        accounts = _parse_token_list(out, "accounts", _INSTABOX_ACCOUNT_RE if pid == "instabox" else _ACCOUNT_RE)
        if not accounts:
            saw_contract_err = True
            continue

        for account in accounts:
            if pid == "instabox" and not _instabox_available(account, free):
                continue
            c_doc, early_rc = _probe_caps(pid, account)
            if early_rc is not None:
                return early_rc
            if c_doc is None:
                continue

            s_rc, s_out, _ = _run_provider([provider_cmd, pid, "slots", account], deadline=deadline)
            s_doc = _decode_json_object(s_out)
            cd_rc = _probe_cooldown(pid, account, s_doc, "slots_cooldown")
            if cd_rc is not None:
                return cd_rc
            if s_rc != 0:
                saw_contract_err = True; continue
            total_slots = _validate_slots_doc(s_doc)
            if total_slots is None:
                saw_contract_err = True; continue
            max_conc = c_doc.get("max_concurrent")
            if type(max_conc) is int and total_slots >= max_conc:
                saw_saturated = True; continue
            chosen = (pid, account, c_doc)
            break
        if chosen is not None:
            break

    if chosen is None:
        if saw_saturated:
            return _emit({"status": "cooling_down", "reason": "pool_saturated"}, 3)
        if saw_egress and not saw_contract_err:
            return _emit({"status": "denied", "reason": "egress_denied"}, 2)
        if saw_mode_b and not saw_contract_err:
            return _emit({"status": "denied", "reason": "mode_b_not_implemented"}, 2)
        return _emit({"status": "denied", "reason": "provider_contract_unverified"}, 2)

    pid, account, caps_doc = chosen
    minutes = (max_runtime_s + 59) // 60
    if pid == "instabox":
        if not _instabox_available(account, instabox_free_accounts(os.environ)):
            return _emit({"status": "denied", "reason": "account_unavailable"}, 2)
        max_runtime_s = _instabox_lease_s(max_runtime_s)
    handle, correlation_id, owner_token = f"h-{secrets.token_hex(16)}", f"workro-{secrets.token_hex(16)}", secrets.token_hex(16)
    corr_supported = 1 if caps_doc.get("correlation_key") is True else 0
    image = args.image if args.image is not None else ("template:agent-browser" if pid == "instabox" else "")

    with _tx(conn, deadline):
        blocked = _check_slot_and_cd()
        if blocked is not None:
            return blocked
        conn.execute(
            """INSERT INTO slot (id, handle, correlation_id, provider, account, vm_id, mode, state,
               owner_pid, owner_token, created_at_epoch, max_runtime_s, correlation_key_supported, quiet_stop, image)
               VALUES (1, ?, ?, ?, ?, NULL, 'A', 'creating', ?, ?, ?, ?, ?, 0, ?)""",
            (handle, correlation_id, pid, account, os.getpid(), owner_token, int(time.time()), max_runtime_s, corr_supported, image),
        )

    task_label = args.task or args.task_id or (handle if pid == "instabox" else correlation_id)
    create_argv = [provider_cmd, pid, "create"] + (["--correlation-key", correlation_id] if corr_supported else []) + [
        account, args.spec, image, task_label, handle, str(minutes),
    ]
    extra_env = None if pid == "instabox" else {"PROVIDER_CALL": correlation_id}
    c_rc, c_out, c_fail = _run_provider(create_argv, deadline=deadline, extra_env=extra_env)
    resp_doc = _decode_json_object(c_out)
    http_status, retry_after = _http_and_retry(resp_doc)
    if pid == "instabox" and c_rc == 0:
        resp_doc = {"vm_id": _parse_instabox_create(c_out)}

    # Outcome write bounded strictly by operation deadline (Finding 5).
    with _tx(conn, deadline):
        if c_rc == 0 and isinstance(resp_doc, dict) and http_status not in QUIET_HTTP_CODES:
            vm_id = resp_doc.get("vm_id")
            if type(vm_id) is str and _VM_ID_RE.fullmatch(vm_id):
                if conn.execute("UPDATE slot SET vm_id = ?, state = 'leased' WHERE id = 1 AND owner_token = ? AND state = 'creating'", (vm_id, owner_token)).rowcount == 1:
                    return _emit({"status": "leased", "handle": handle}, 0)

        is_ambig = isinstance(resp_doc, dict) and (resp_doc.get("ambiguous") is True or resp_doc.get("post_create") is True)
        explicit_no_create = isinstance(resp_doc, dict) and resp_doc.get("no_create") is True and not is_ambig
        explicit_egress = isinstance(resp_doc, dict) and resp_doc.get("egress_denied") is True and not is_ambig

        if http_status in QUIET_HTTP_CODES:
            if c_rc in (3, 4) and explicit_no_create:
                _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=http_status, handle=None, post_create=False, reason="create_pre_cooldown", retry_after_s=retry_after)
                conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ?", (owner_token,))
                return _emit({"status": "cooling_down", "http_status": http_status, "reason": "provider_cooldown"}, 3)
            conn.execute("UPDATE slot SET state = 'retained' WHERE id = 1 AND owner_token = ?", (owner_token,))
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=http_status, handle=handle, post_create=True, reason="create_ambiguous_cooldown", retry_after_s=retry_after)
            return _emit({"ambiguous": True, "http_status": http_status, "reason": "create_ambiguous_cooldown"}, 4)

        if c_rc == 2 and (explicit_egress or explicit_no_create):
            conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ?", (owner_token,))
            return _emit({"status": "denied", "reason": "egress_denied" if explicit_egress else "create_denied"}, 2)
        if c_rc == 4 and explicit_no_create and (http_status is None or http_status in DENY_HTTP_CODES):
            conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ?", (owner_token,))
            p: Dict[str, Any] = {"status": "denied", "reason": "create_denied"}
            if http_status is not None:
                p["http_status"] = http_status
            return _emit(p, 4)

        conn.execute("UPDATE slot SET state = 'retained' WHERE id = 1 AND owner_token = ?", (owner_token,))
        out_p: Dict[str, Any] = {"ambiguous": True, "reason": c_fail or "create_unknown"}
        if type(http_status) is int:
            out_p["http_status"] = http_status
        return _emit(out_p, 5)


def _parse_job_id(raw: bytes) -> Optional[str]:
    doc = _decode_json_object(raw)
    if doc is not None:
        jid = doc.get("job_id") if "job_id" in doc else doc.get("jobId")
        return jid if (type(jid) is str and _JOB_ID_RE.fullmatch(jid)) else None
    try:
        lines = raw.decode("ascii").removesuffix("\n").split("\n")
    except UnicodeDecodeError:
        return None
    return lines[0] if len(lines) == 1 and _JOB_ID_RE.fullmatch(lines[0]) else None


def _valid_remote_root(raw: Any) -> bool:
    if (type(raw) is not str or not raw or raw != raw.strip()
            or not raw.startswith("/") or _has_control_chars(raw)):
        return False
    parts = PurePosixPath(raw).parts
    if len(parts) < 2 or ".." in parts:
        return False
    return parts[-1].startswith("workro-run-")


def _emit_run_result(
    *, status: str, exit_code: Optional[int] = None, signal_val: Any = None,
    timed_out: bool = False, oom_killed: bool = False, truncated: bool = False,
    invalid_utf8: bool = False, stdout: str = "", stderr: str = "", error: str = "",
    duration_ms: Optional[int] = None, raw_rc: Optional[int] = None,
    http_status: Optional[int] = None, emit: Any = None,
) -> int:
    return (emit or _emit)({
        "status": status, "exit_code": exit_code, "signal": signal_val,
        "timed_out": timed_out, "oom_killed": oom_killed,
        "truncated": truncated, "invalid_utf8": invalid_utf8,
        "stdout": stdout, "stderr": stderr, "error": error,
        "duration_ms": duration_ms, "raw_rc": raw_rc, "http_status": http_status,
        "ambiguous": False,
    }, 0)


def _classify_job_wait(w_rc: Optional[int], w_doc: Optional[Dict[str, Any]], job_id: str) -> str:
    """Classify one job-wait answer as "ended", "running", "denied" or "error".

    A writer job counts as ended only on positive proof: job-wait answered for THIS job id
    with a settled status (exited with a matching rc, or killed). rc 124 or a running/timeout
    status means still running; anything else is a query error, never death. This is the
    rule of scripts/legion/vmrun.sh run_writer/collect in the old repo and of the engine's
    orca-remote poll (src/workro/orca_remote.py poll, remote_dispatch._release_orca_worker
    release_pending): what is not proven settled stays unknown and the claim is kept.
    """
    is_doc = isinstance(w_doc, dict)
    status = w_doc.get("status") if is_doc else None
    explicit_err = is_doc and (
        status == "error" or w_doc.get("ambiguous") is True or bool(w_doc.get("error"))
    )
    timed_out = is_doc and not explicit_err and (
        w_doc.get("timed_out") is True or status in ("timeout", "running")
    )
    same_job = is_doc and w_doc.get("job_id") in (None, job_id) and w_doc.get("jobId") in (None, job_id)
    ec = w_doc.get("exit_code") if is_doc else None
    expected_rc = (ec if ec >= 0 else 128 + (-ec)) if type(ec) is int else None
    completed = (
        is_doc
        and same_job
        and not explicit_err
        and not timed_out
        and w_doc.get("egress_denied") is not True
        and w_rc is not None
        and (
            (status == "exited" and expected_rc is not None and w_rc in (0, expected_rc))
            or (status == "killed" and (w_rc == 0 or w_rc >= 128))
        )
    )
    if completed:
        return "ended"
    if w_rc == 2:
        return "denied"
    if timed_out or (not explicit_err and w_rc == 124):
        return "running"
    return "error"


def _run_writer_mode(
    *, args: argparse.Namespace, writer_cmd: str, provider_cmd: str,
    pid: str, vm_id: str, remote_tar: str, deadline: float, work_deadline: float, suite_timeout: int,
    emit: Any, record_cooldown: Any,
) -> int:
    run_error = partial(_emit_run_err, emit=emit)
    run_result = partial(_emit_run_result, emit=emit)
    run_start = time.monotonic()
    remote_root: Optional[str] = None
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
        return max(0, int((time.monotonic() - run_start) * 1000))

    def _job_settled() -> bool:
        return not job_unsettled and (status_read or not ended_by_wait)

    def _note_status_read(stdout_text: Any) -> None:
        nonlocal status_read
        if type(stdout_text) is str and _decode_json_object(stdout_text.encode("utf-8")) == {"writer_status_read": True}:
            status_read = True

    def _quiet_stop(code: int, ra: Optional[int], reason: str, *, emit: bool = True) -> int:
        # This provider cooldown applies to deletion as well as job calls.
        nonlocal quiet_stopped
        quiet_stopped = True
        return record_cooldown(code, ra, reason, report=emit)

    def _kill_active_job(*, emit_cooldown: bool = True) -> Tuple[bool, Optional[int], Optional[int], Optional[int]]:
        nonlocal active_job_id, job_unsettled, kill_acked
        kill_acked = False
        if active_job_id is None:
            return True, None, None, None
        jid = active_job_id
        jk_rc, jk_out, _ = _run_provider(
            [provider_cmd, pid, "job-kill", vm_id, jid],
            deadline=deadline, cap_s=JOB_KILL_TIMEOUT_CAP_S,
        )
        jk_doc = _decode_json_object(jk_out)
        jk_http, jk_ra = _http_and_retry(jk_doc)
        if jk_http in QUIET_HTTP_CODES:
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
        cw_s = int(JOB_KILL_CONFIRM_WAIT_S)
        cw_rc, cw_out, _ = _run_provider(
            [provider_cmd, pid, "job-wait", vm_id, jid, str(cw_s)],
            deadline=deadline, cap_s=float(cw_s) + JOB_KILL_TIMEOUT_CAP_S,
        )
        cw_doc = _decode_json_object(cw_out)
        cw_http, cw_ra = _http_and_retry(cw_doc)
        if cw_http in QUIET_HTTP_CODES:
            cd_rc = _quiet_stop(cw_http, cw_ra, "job_wait_cooldown", emit=emit_cooldown)
            return False, cd_rc, cw_rc, cw_http
        if _classify_job_wait(cw_rc, cw_doc, jid) == "ended":
            active_job_id = None
            job_unsettled = False
            return True, None, jk_rc, jk_http
        return False, None, cw_rc, cw_http

    def _cleanup_remote(*, emit_cooldown: bool = True) -> Optional[int]:
        nonlocal remote_cleaned
        if quiet_stopped or remote_cleaned or remote_root is None:
            return None
        cleanup_cmd = (
            f"exec python3 -I -B -c {shlex.quote(_REMOTE_WRITER_CLEANUP_PY)} "
            f"{shlex.quote(remote_root)} {shlex.quote(remote_tar)}"
        )
        c_rc, c_out, _ = _run_provider(
            [provider_cmd, pid, "exec-json", vm_id, str(int(REMOTE_CLEANUP_TIMEOUT_CAP_S)), cleanup_cmd],
            deadline=deadline, cap_s=REMOTE_CLEANUP_TIMEOUT_CAP_S,
        )
        c_doc = _decode_json_object(c_out)
        c_http, c_ra = _http_and_retry(c_doc)
        if c_http in QUIET_HTTP_CODES:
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
            return run_error(
                "job_kill_unconfirmed", 4,
                timed_out=True, raw_rc=jk_rc, http_status=jk_http, ambiguous=True,
            )
        cd_rc = _cleanup_remote()
        if cd_rc is not None:
            return cd_rc
        if not _job_settled():
            return run_error("writer_status_unproven", 4, timed_out=True, ambiguous=True)
        return run_result(
            status="timeout", timed_out=True, stdout="", stderr=stderr_msg,
            duration_ms=_elapsed_ms(),
        )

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
            return run_error(
                err_code, rc,
                truncated=truncated, raw_rc=raw_rc if raw_rc is not None else jk_rc,
                http_status=http_status if http_status is not None else jk_http,
                ambiguous=True,
            )
        if not kill_ok:
            return run_error(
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
        return run_error(
            err_code, rc,
            truncated=truncated, raw_rc=raw_rc, http_status=http_status,
            ambiguous=True,
        )

    try:
        # Phase 1: Extract tarball on the VM and record the extracted tree as the base.
        rem = work_deadline - time.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before setup\n")
        setup_t = max(1, min(suite_timeout, int(math.ceil(rem))))
        setup_cmd = (
            f"exec python3 -I -B -c {shlex.quote(_REMOTE_WRITER_SETUP_PY)} "
            f"{shlex.quote(remote_tar)}"
        )
        s_rc, s_out, s_fail = _run_provider(
            [provider_cmd, pid, "exec-json", vm_id, str(setup_t), setup_cmd],
            deadline=work_deadline, max_stdout_bytes=MAX_OUTPUT_LIMIT,
        )
        s_doc = _decode_json_object(s_out)
        s_http, s_ra = _http_and_retry(s_doc)
        if s_http in QUIET_HTTP_CODES:
            return _quiet_stop(s_http, s_ra, "exec_cooldown")
        if s_rc is None:
            if s_fail == "provider_timeout":
                return _finish_timeout("setup timed out\n")
            return run_error(s_fail or "exec_failed", 4, truncated=(s_fail == "output_overflow"), ambiguous=True)
        if s_rc == 2:
            return run_error("egress_denied" if (isinstance(s_doc, dict) and s_doc.get("egress_denied") is True) else "exec_denied", 2)
        if s_rc != 0:
            return run_error("exec_provider_error", 4, raw_rc=s_rc, http_status=s_http, ambiguous=True)
        s_parsed = _validate_run_output(s_doc)
        if s_parsed is None:
            return run_error("malformed_exec_json", 4, ambiguous=True)
        s_st = s_parsed["status"]
        if s_st == "error" or s_parsed.get("ambiguous") is True:
            return run_error("exec_provider_error", 4, http_status=s_http, ambiguous=True)
        if s_st == "timeout" or s_parsed.get("timed_out") is True:
            return _finish_timeout(s_parsed.get("stderr") or "setup timed out\n")
        if s_st != "exited" or s_parsed.get("exit_code") != 0:
            return run_result(
                status=s_st, exit_code=s_parsed.get("exit_code"), signal_val=s_parsed.get("signal"),
                oom_killed=bool(s_parsed.get("oom_killed", False)),
                truncated=bool(s_parsed.get("truncated", False)),
                invalid_utf8=bool(s_parsed.get("invalid_utf8", False)),
                stdout="", stderr=s_parsed.get("stderr") or "", error=s_parsed.get("error") or "",
                duration_ms=_elapsed_ms(), raw_rc=s_parsed.get("raw_rc"), http_status=s_parsed.get("http_status"),
            )
        setup_payload = _decode_json_object((s_parsed.get("stdout") or "").encode("utf-8"))
        if setup_payload is None or not _valid_remote_root(setup_payload.get("root")):
            return run_error("malformed_exec_json", 4, ambiguous=True)
        remote_root = setup_payload["root"]

        # Phase 2: Start writer command via job-start and wait via job-wait (job-kill on budget expiry).
        rem = work_deadline - time.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before writer\n")
        writer_wrapper = (
            f"exec python3 -I -B -c {shlex.quote(_REMOTE_WRITER_RUN_PY)} "
            f"{shlex.quote(remote_root)} {shlex.quote(writer_cmd)}"
        )
        # From here a writer job may exist until job-wait proves it ended.
        job_unsettled = True
        js_rc, js_out, js_fail = _run_provider(
            [provider_cmd, pid, "job-start", vm_id, writer_wrapper],
            deadline=work_deadline,
        )
        js_doc = _decode_json_object(js_out)
        js_http, js_ra = _http_and_retry(js_doc)
        if js_http in QUIET_HTTP_CODES:
            return _quiet_stop(js_http, js_ra, "job_start_cooldown")
        if js_rc is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return run_error(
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
            return run_error("egress_denied" if (isinstance(js_doc, dict) and js_doc.get("egress_denied") is True) else "job_start_denied", 2)
        job_id = _parse_job_id(js_out) if js_rc == 0 else None
        if job_id is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return run_error("job_start_failed", 4, raw_rc=js_rc, http_status=js_http, ambiguous=True)
        active_job_id = job_id

        wait_rc: Optional[int] = None
        wait_failures = 0
        while True:
            rem = work_deadline - time.monotonic()
            if rem <= 0:
                return _finish_timeout("writer timed out\n")
            total_rem_s = max(1, int(math.ceil(rem)))
            wait_s = min(JOB_WAIT_CHUNK_S, total_rem_s)
            w_rc, w_out, w_fail = _run_provider(
                [provider_cmd, pid, "job-wait", vm_id, job_id, str(wait_s)],
                deadline=work_deadline,
            )
            w_doc = _decode_json_object(w_out)
            w_http, w_ra = _http_and_retry(w_doc)
            if w_http in QUIET_HTTP_CODES:
                # No more provider calls under quiet_stop: the job stays unproven, the claim stays.
                return _quiet_stop(w_http, w_ra, "job_wait_cooldown")
            if w_fail == "provider_timeout":
                return _finish_timeout("writer timed out\n")
            w_state = _classify_job_wait(w_rc, w_doc, job_id)
            if w_state == "denied":
                err_code = "egress_denied" if (isinstance(w_doc, dict) and w_doc.get("egress_denied") is True) else "job_wait_denied"
                return _finish_wait_error(err_code, 2, raw_rc=w_rc, http_status=w_http)
            if w_state == "running":
                if wait_s < total_rem_s and (work_deadline - time.monotonic()) > 0.05:
                    continue
                return _finish_timeout("writer timed out\n")
            if w_state == "error":
                wait_failures += 1
                if wait_failures < JOB_WAIT_MAX_FAILURES:
                    continue
                return _finish_wait_error(
                    "job_wait_failed", 4, truncated=(w_fail == "output_overflow"),
                    raw_rc=w_rc, http_status=w_http,
                )
            wait_rc = w_rc
            active_job_id = None
            job_unsettled = False
            ended_by_wait = True
            break

        # Phase 3: Check writer status, run suite if writer exited 0, export the binary git diff, clean up root.
        rem = work_deadline - time.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before suite\n")
        finish_t = max(1, min(suite_timeout, int(math.ceil(rem))))
        allow_suite = "1" if wait_rc == 0 else "0"
        finish_cmd = (
            f"exec python3 -I -B -c {shlex.quote(_REMOTE_WRITER_FINISH_PY)} "
            f"{shlex.quote(remote_root)} {shlex.quote(args.suite_cmd)} {allow_suite}"
        )
        f_rc, f_out, f_fail = _run_provider(
            [provider_cmd, pid, "exec-json", vm_id, str(finish_t), finish_cmd],
            deadline=work_deadline, max_stdout_bytes=MAX_OUTPUT_LIMIT,
        )
        f_doc = _decode_json_object(f_out)
        f_http, f_ra = _http_and_retry(f_doc)
        if f_http in QUIET_HTTP_CODES:
            return _quiet_stop(f_http, f_ra, "exec_cooldown")
        if f_rc is None:
            if f_fail == "provider_timeout":
                return _finish_timeout("suite timed out\n")
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return run_error(f_fail or "exec_failed", 4, truncated=(f_fail == "output_overflow"), ambiguous=True)
        if f_rc == 2:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            released = _job_settled()
            return run_error(
                "egress_denied" if (isinstance(f_doc, dict) and f_doc.get("egress_denied") is True) else "exec_denied", 2,
                ambiguous=not released,
            )
        if f_rc != 0:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return run_error("exec_provider_error", 4, raw_rc=f_rc, http_status=f_http, ambiguous=True)
        f_parsed = _validate_run_output(f_doc)
        if f_parsed is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return run_error("malformed_exec_json", 4, ambiguous=True)
        f_st = f_parsed["status"]
        if f_st == "error" or f_parsed.get("ambiguous") is True:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return run_error("exec_provider_error", 4, http_status=f_http, ambiguous=True)
        if f_st == "timeout" or f_parsed.get("timed_out") is True:
            return _finish_timeout(f_parsed.get("stderr") or "suite timed out\n")

        # The finish wrapper reports on stdout that it read the writer's exit sentinel.
        _note_status_read(f_parsed.get("stdout"))
        # Phase 3 only guarantees its own finally block ran on normal exit; clean up defensively on signal/OOM termination.
        if f_st == "exited":
            remote_cleaned = True
        else:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
        if (f_st == "exited" and f_parsed.get("exit_code") == 126 and allow_suite == "0"
                and (f_parsed.get("stderr") or "").endswith("workro: job-wait failed\n")):
            # job-wait and the exit sentinel disagree: nothing is proven, the claim stays.
            return run_error("job_wait_failed", 4, raw_rc=wait_rc, ambiguous=True)
        if f_st != "exited" or f_parsed.get("exit_code") != 0:
            if not _job_settled():
                # No exit sentinel was read (e.g. "writer status missing"): the writer may still run.
                return run_error("writer_status_unproven", 4, raw_rc=wait_rc, ambiguous=True)
            return run_result(
                status=f_st, exit_code=f_parsed.get("exit_code"), signal_val=f_parsed.get("signal"),
                oom_killed=bool(f_parsed.get("oom_killed", False)),
                truncated=bool(f_parsed.get("truncated", False)),
                invalid_utf8=bool(f_parsed.get("invalid_utf8", False)),
                stdout="", stderr=f_parsed.get("stderr") or "", error=f_parsed.get("error") or "",
                duration_ms=_elapsed_ms(), raw_rc=f_parsed.get("raw_rc"), http_status=f_parsed.get("http_status"),
            )

        raw_patch_stdout = f_parsed.get("stdout") or ""
        patch_doc = _decode_json_object(raw_patch_stdout.encode("utf-8"))
        # The patch stays base64 end to end: validate it strictly, never decode it as text.
        if (patch_doc is None or set(patch_doc.keys()) != {"patch_b64"}
                or decode_patch_b64(patch_doc["patch_b64"]) is None):
            return run_error("malformed_patch_output", 4, ambiguous=True)
        # A patch is exported only after the finish wrapper read exit_code 0 from the sentinel.
        status_read = True
        return run_result(
            status="exited", exit_code=0,
            oom_killed=bool(f_parsed.get("oom_killed", False)),
            truncated=bool(f_parsed.get("truncated", False)),
            invalid_utf8=bool(f_parsed.get("invalid_utf8", False)),
            stdout=json.dumps({"patch_b64": patch_doc["patch_b64"]}) + "\n",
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


def _cmd_run(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, sess_fd: int, sess_path: Path, deadline: float, suite_timeout: int) -> int:
    run_token = secrets.token_hex(16)
    managed = getattr(args, "writer_cmd", None) is not None or os.environ.get(WRITER_RUN_ENV) == "1"
    work_deadline = deadline - WRITER_TEARDOWN_S if managed else deadline
    teardown_deadline = deadline - WRITER_DELETE_TIMEOUT_S - 4 if managed else deadline

    def _check_slot_runnable() -> Tuple[Optional[Tuple[str, str, str]], Optional[int]]:
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            return None, _emit_run_err("cooldown_active", 3, http_status=cd_code)
        row = conn.execute("SELECT * FROM slot WHERE id = 1 AND handle = ?", (args.handle,)).fetchone()
        if row is None:
            return None, _emit_run_err("unknown_handle", 2)
        if row["quiet_stop"] == 1:
            return None, _emit_run_err("quiet_stop_active", 3, http_status=row["quiet_stop_http_status"])
        if row["state"] != "leased" and not (row["state"] == "retained" and conn.execute(
            "SELECT 1 FROM run_claim WHERE handle = ?", (args.handle,),
        ).fetchone()):
            return None, _emit_run_err("slot_not_leased", 2)
        ids = _valid_slot_ids(row)
        return (ids, None) if ids is not None else (None, _emit_run_err("corrupt_session", 2))

    outcome: Dict[str, Any] = {}
    cooldown_seen = False
    run_claimed = False
    suite_in_flight = False
    cancel_path = f"/tmp/workro-{run_token}.cancel"

    def cancel_suite() -> None:
        # This request is best effort. Only provider deletion releases the claim.
        command = f"exec python3 -I -B -c {shlex.quote(_REMOTE_CANCEL_SUITE_PY)} {shlex.quote(cancel_path)}"
        try:
            _, raw, _ = _run_provider(
                [provider_cmd, pid, "exec-json", vm_id, str(int(JOB_KILL_TIMEOUT_CAP_S)), command],
                deadline=teardown_deadline, cap_s=JOB_KILL_TIMEOUT_CAP_S,
            )
        except Exception:
            return
        code, retry = _http_and_retry(_decode_json_object(raw))
        if code in QUIET_HTTP_CODES:
            record_cooldown(code, retry, "suite_cancel_cooldown")

    def emit(payload: Dict[str, Any], rc: int) -> int:
        outcome.update(payload)
        return rc

    run_error = partial(_emit_run_err, emit=emit)

    def record_cooldown(code: int, ra: Optional[int], reason: str, *, report: bool = True) -> int:
        nonlocal cooldown_seen
        cooldown_seen = True
        with _tx(conn, deadline):
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code,
                                    handle=args.handle, post_create=True, reason=reason, retry_after_s=ra)
        rc = 3 if code == 429 else 4
        if report:
            return run_error("provider_cooldown_triggered", rc, http_status=code, ambiguous=True)
        return rc

    def run() -> int:
        nonlocal suite_in_flight
        # 2. Copy-then-validate tarball inside pinned private stage dir, then push via pinned cwd.
        with _validated_staged_tarball(args.tarball, sess_fd, sess_path, work_deadline) as staged:
            if staged is None:
                return run_error("invalid_tarball", 2)
            push_cwd, staged_name = staged
            remote_tar = f"/tmp/workro-{args.handle}.tar"
            p_rc, p_out, p_fail = _run_provider(
                [provider_cmd, pid, "push", vm_id, staged_name, remote_tar],
                deadline=work_deadline, cap_s=PUSH_TIMEOUT_CAP_S, cwd=push_cwd,
            )
            p_doc = _decode_json_object(p_out)
            code, ra = _http_and_retry(p_doc)
            if code in QUIET_HTTP_CODES:
                return record_cooldown(code, ra, "push_cooldown")
            if p_rc != 0:
                if p_rc == 2:
                    return run_error("egress_denied" if (isinstance(p_doc, dict) and p_doc.get("egress_denied") is True) else "push_denied", 2)
                return run_error(p_fail or "push_failed", 4, http_status=code, ambiguous=True)

        # Recheck cooldown before any further provider call after the push.
        with _tx(conn, deadline):
            cd_state, cd_code = _cooldown_status_in_tx(conn)
            if cd_state == "active":
                return run_error("cooldown_active", 3, http_status=cd_code)

        # Run writer mode (if --writer-cmd provided) or existing isolated tarfile wrapper via exec-json.
        writer_cmd = getattr(args, "writer_cmd", None)
        if writer_cmd is not None:
            return _run_writer_mode(
                args=args, writer_cmd=writer_cmd, provider_cmd=provider_cmd,
                pid=pid, vm_id=vm_id, remote_tar=remote_tar,
                deadline=teardown_deadline, work_deadline=work_deadline, suite_timeout=suite_timeout,
                emit=emit, record_cooldown=record_cooldown,
            )
        suite_cmd = args.suite_cmd if args.suite_cmd is not None else f"exec python3 -c {shlex.quote(_REMOTE_VM_ACCEPT_SUITE)}"
        wrapper = f"exec python3 -c {shlex.quote(_REMOTE_EXTRACT_AND_RUN_PY)} {shlex.quote(remote_tar)} {shlex.quote(suite_cmd)}"
        if managed:
            wrapper += f" {shlex.quote(cancel_path)}"
        for _ in range(JOB_WAIT_MAX_FAILURES if managed else 1):
            remaining = work_deadline - time.monotonic()
            if managed and remaining <= 0:
                return run_error("provider_timeout", 4, timed_out=True)
            exec_timeout = min(suite_timeout, max(1, math.ceil(remaining))) if managed else suite_timeout
            suite_in_flight = managed
            e_rc, e_out, e_fail = _run_provider(
                [provider_cmd, pid, "exec-json", vm_id, str(exec_timeout), wrapper],
                deadline=work_deadline, max_stdout_bytes=MAX_OUTPUT_LIMIT,
            )
            if e_fail != "spawn_failed":
                break
            # A lost response can hide a running suite. Retry only a local spawn failure.
            suite_in_flight = False
        e_doc = _decode_json_object(e_out)
        top_http, top_ra = _http_and_retry(e_doc)

        if top_http in QUIET_HTTP_CODES:
            return record_cooldown(top_http, top_ra, "exec_cooldown")

        if e_rc is None:
            return run_error(e_fail or "exec_failed", 4, timed_out=(e_fail == "provider_timeout"), truncated=(e_fail == "output_overflow"), ambiguous=True)
        if e_rc == 2:
            return run_error("egress_denied" if (isinstance(e_doc, dict) and e_doc.get("egress_denied") is True) else "exec_denied", 2)
        if e_rc == 0:
            parsed = _validate_run_output(e_doc)
            if parsed is None:
                return run_error("malformed_exec_json", 4, ambiguous=True)
            st = parsed["status"]
            if st == "error" or parsed.get("ambiguous") is True:
                return run_error("exec_provider_error", 4, http_status=top_http, ambiguous=True)
            suite_in_flight = managed and (st == "timeout" or parsed.get("timed_out") is True)
            return emit({
                "status": st, "exit_code": parsed.get("exit_code"), "signal": parsed.get("signal"),
                "timed_out": bool(parsed.get("timed_out", st == "timeout")), "oom_killed": bool(parsed.get("oom_killed", False)),
                "truncated": bool(parsed.get("truncated", False)), "invalid_utf8": bool(parsed.get("invalid_utf8", False)),
                "stdout": parsed.get("stdout") or "", "stderr": parsed.get("stderr") or "", "error": parsed.get("error") or "",
                "duration_ms": parsed.get("duration_ms"), "raw_rc": parsed.get("raw_rc"), "http_status": parsed.get("http_status"), "ambiguous": False,
            }, 0)
        return run_error("exec_provider_error", 4, raw_rc=e_rc, http_status=top_http, ambiguous=True)

    try:
        with _tx(conn, deadline):
            ids, err_rc = _check_slot_runnable()
            if err_rc is not None or ids is None:
                return err_rc if err_rc is not None else 2
            existing_rc = conn.execute("SELECT claim_pid FROM run_claim WHERE id = 1").fetchone()
            if existing_rc is not None:
                if not _is_pid_dead(existing_rc["claim_pid"]):
                    return _emit_run_err("run_in_flight", 2)
                return _emit_run_err("prior_run_teardown_blocked", 4, ambiguous=True)
            pid, account, vm_id = ids
            run_claimed = True
            conn.execute(
                "INSERT INTO run_claim (id, handle, claim_pid, claim_token, started_at_epoch) VALUES (1, ?, ?, ?, ?)",
                (args.handle, os.getpid(), run_token, int(time.time())),
            )
        rc = run()
    finally:
        if managed and run_claimed:
            with _defer_run_signals():
                if conn.execute("SELECT 1 FROM run_claim WHERE claim_token = ?", (run_token,)).fetchone():
                    try:
                        if suite_in_flight and not cooldown_seen:
                            cancel_suite()
                    finally:
                        reason = "delete_cooldown" if cooldown_seen else _finish_run_delete(
                            conn, provider_cmd, pid, account, vm_id, args.handle, run_token, deadline,
                        )
                        if reason:
                            with _tx(conn, deadline):
                                conn.execute("UPDATE run_claim SET teardown_reason = ? WHERE claim_token = ?",
                                             (reason, run_token))
                        else:
                            outcome["vm_deleted"] = True
        elif outcome:
            # Standalone acceptance-suite leases retain their separate release verb.
            if not cooldown_seen or outcome.get("error") == "provider_cooldown_triggered":
                with _tx(conn, deadline):
                    conn.execute("DELETE FROM run_claim WHERE claim_token = ?", (run_token,))

    if managed and reason:
        if not cooldown_seen and outcome.get("error") != "cooldown_active":
            return _emit_run_err(reason, 4, ambiguous=True, timed_out=outcome.get("timed_out") is True,
                                 emit=lambda doc, rc: _emit({**doc, "teardown_pending": True}, rc))
        outcome["teardown_pending"] = True
    return _emit(outcome, rc) if outcome else rc


@contextmanager
def _defer_run_signals() -> Iterator[None]:
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGUSR1)
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in signals}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _delete_confirmed(rc: Optional[int], raw: bytes) -> bool:
    # The provider contract uses empty stdout with rc 0 for a synchronous delete.
    if rc != 0:
        return False
    if not raw.strip():
        return True
    doc = _decode_json_object(raw)
    return (doc is not None and doc.get("ambiguous", False) is False and not doc.get("error")
            and doc.get("status") in (None, "deleted", "released", "not_found")
            and doc.get("http_status") in (None, 200, 204, 404)
            and doc.get("deleted", True) is True
            and (doc.get("status") is not None or doc.get("http_status") is not None
                 or doc.get("deleted") is True))


def _finish_run_delete(conn, provider_cmd, pid, account, vm_id, handle, token, deadline) -> Optional[str]:
    with _tx(conn, deadline):
        cooldown, _ = _cooldown_status_in_tx(conn)
        if cooldown == "active":
            return "delete_cooldown"
        conn.execute("UPDATE slot SET state = 'retained' WHERE handle = ?", (handle,))
        conn.execute("UPDATE run_claim SET teardown_reason = 'delete_unconfirmed' WHERE claim_token = ?", (token,))

    def record_provider_group(proc: Optional[subprocess.Popen]) -> None:
        if proc is not None:
            with _tx(conn, deadline):
                conn.execute("UPDATE slot SET provider_pgid = ? WHERE handle = ?", (proc.pid, handle))

    try:
        rc, raw, failure = _run_provider([provider_cmd, pid, "delete", vm_id, account],
                                         deadline=deadline - 3, cap_s=WRITER_DELETE_TIMEOUT_S,
                                         on_provider_spawn=record_provider_group)
    except Exception:
        return "delete_unconfirmed"
    code, retry = _http_and_retry(_decode_json_object(raw))
    with _tx(conn, deadline):
        if code in QUIET_HTTP_CODES:
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=handle,
                                    post_create=True, reason="delete_cooldown", retry_after_s=retry)
            return "delete_cooldown"
        if not _delete_confirmed(rc, raw):
            return "delete_timeout" if failure == "provider_timeout" else "delete_unconfirmed"
        conn.execute("INSERT OR REPLACE INTO released_run (id, handle) VALUES (1, ?)", (handle,))
        conn.execute("DELETE FROM slot WHERE handle = ?", (handle,))
        conn.execute("DELETE FROM run_claim WHERE handle = ? AND claim_token = ?", (handle, token))
    return None


def _cmd_release(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, sess_fd: int, deadline: float) -> int:
    if not _wipe_run_tmp_at(sess_fd, args.handle):
        return _emit({"ambiguous": True, "handle": args.handle, "reason": "state_path_tampered"}, 5)

    claim_token = secrets.token_hex(16)
    with _tx(conn, deadline):
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"ambiguous": True, "handle": args.handle, "reason": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return _emit(p, 4)
        rc_row = conn.execute("SELECT * FROM run_claim WHERE handle = ?", (args.handle,)).fetchone()
        if rc_row is not None and not _is_pid_dead(rc_row["claim_pid"]):
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "run_in_flight"}, 5)
        row = conn.execute("SELECT * FROM slot WHERE id = 1 AND handle = ?", (args.handle,)).fetchone()
        if row is None:
            if conn.execute("SELECT 1 FROM released_run WHERE handle = ?", (args.handle,)).fetchone():
                return _emit({"status": "released", "handle": args.handle}, 0)
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "session_missing"}, 5)
        if row["quiet_stop"] == 1 and rc_row is None:
            p = {"ambiguous": True, "handle": args.handle, "reason": "quiet_stop_active"}
            if type(row["quiet_stop_http_status"]) is int:
                p["http_status"] = row["quiet_stop_http_status"]
            return _emit(p, 4)
        if row["state"] in ("releasing", "reconciling"):
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "teardown_already_claimed"}, 5)
        if row["provider_pgid"] is not None and not _is_pgid_dead(row["provider_pgid"]):
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "teardown_in_flight"}, 5)
        if row["state"] != "leased" and not (rc_row is not None and row["state"] == "retained"):
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "slot_not_leased"}, 5)
        ids = _valid_slot_ids(row)
        if ids is None:
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "corrupt_session"}, 5)
        pid, account, vm_id = ids
        conn.execute("UPDATE slot SET state = 'releasing', claim_pid = ?, claim_token = ?, provider_pgid = NULL WHERE id = 1 AND handle = ?", (os.getpid(), claim_token, args.handle))

    def _record_release_pgid(proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        with _tx(conn, deadline):
            conn.execute(
                "UPDATE slot SET provider_pgid = ? WHERE id = 1 AND handle = ? AND claim_token = ?",
                (proc.pid, args.handle, claim_token),
            )

    # Start delete in its own process group/session so timeout/cancel kills & reaps all delete helpers (Finding 5).
    d_rc, d_out, d_fail = _run_provider(
        [provider_cmd, pid, "delete", vm_id, account],
        deadline=deadline,
        on_provider_spawn=_record_release_pgid,
    )
    code, ra = _http_and_retry(_decode_json_object(d_out))

    with _tx(conn, deadline):
        if _delete_confirmed(d_rc, d_out):
            conn.execute("DELETE FROM slot WHERE id = 1 AND handle = ? AND claim_token = ?", (args.handle, claim_token))
            conn.execute("DELETE FROM run_claim WHERE handle = ?", (args.handle,))
            return _emit({"status": "released", "handle": args.handle}, 0)
        conn.execute("UPDATE slot SET state = 'retained', claim_pid = NULL, claim_token = NULL, provider_pgid = NULL WHERE id = 1 AND handle = ? AND claim_token = ?", (args.handle, claim_token))
        if code in QUIET_HTTP_CODES:
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=args.handle, post_create=True, reason="delete_cooldown", retry_after_s=ra)
            return _emit({"ambiguous": True, "http_status": code, "handle": args.handle, "reason": "delete_cooldown"}, 4)
        out_p: Dict[str, Any] = {"ambiguous": True, "handle": args.handle, "reason": d_fail or "delete_unconfirmed"}
        if type(code) is int:
            out_p["http_status"] = code
        return _emit(out_p, 5)


def _cmd_reconcile(provider_cmd: str, conn: sqlite3.Connection, deadline: float, *, inspect: bool = False) -> int:
    claim_token = secrets.token_hex(16)

    with _tx(conn, deadline):
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            p: Dict[str, Any] = {"status": "cooling_down", "reason": "cooldown_active"}
            if type(cd_code) is int:
                p["http_status"] = cd_code
            return _emit(p, 3)
        rc_row = conn.execute("SELECT claim_pid FROM run_claim WHERE id = 1").fetchone()
        if rc_row is not None and not _is_pid_dead(rc_row["claim_pid"]):
            return _emit({"ambiguous": True, "reason": "run_in_flight"}, 5)
        row = conn.execute("SELECT * FROM slot WHERE id = 1").fetchone()
        if row is None:
            return _emit({"status": "reconciled", "deleted": 0, "reason": "no_slot"}, 0)
        st = row["state"]
        if st == "leased" and rc_row is None:
            return _emit({"status": "denied", "reason": "slot_live"}, 2)
        if st == "creating" and not _is_pid_dead(row["owner_pid"]):
            return _emit({"status": "denied", "reason": "create_in_flight"}, 2)
        if row["provider_pgid"] is not None and not _is_pgid_dead(row["provider_pgid"]):
            return _emit({"status": "denied", "reason": "teardown_in_flight"}, 2)
        if st in ("releasing", "reconciling") and row["claim_pid"] is not None and not _is_pid_dead(row["claim_pid"]):
            return _emit({"status": "denied", "reason": "teardown_in_flight"}, 2)
        if inspect:
            if (row["provider"] != "instabox" or row["quiet_stop"]
                    or not _instabox_available(row["account"], instabox_free_accounts(os.environ))):
                return _emit({"status": "denied", "reason": "inspection_unavailable"}, 2)
        elif rc_row is None and (row["provider"] == "instabox" or row["correlation_key_supported"] != 1):
            return _emit({"status": "denied", "reason": "manual_reconcile_required"}, 2)
        pid, account, corr_id = row["provider"], row["account"], row["correlation_id"]
        handle, recorded_vm_id, owner_token = row["handle"], row["vm_id"], row["owner_token"]
        created_at, max_rt = row["created_at_epoch"], row["max_runtime_s"]
        if (type(pid) is not str or not _PROVIDER_ID_RE.fullmatch(pid)
                or type(account) is not str or not (_INSTABOX_ACCOUNT_RE if inspect else _ACCOUNT_RE).fullmatch(account)
                or type(corr_id) is not str or not _CORRELATION_ID_RE.fullmatch(corr_id)):
            return _emit({"ambiguous": True, "reason": "reservation_invalid"}, 5)
        conn.execute("UPDATE slot SET state = 'reconciling', claim_pid = ?, claim_token = ?, provider_pgid = NULL WHERE id = 1 AND owner_token = ?", (os.getpid(), claim_token, owner_token))

    def _revert_retained() -> None:
        conn.execute("UPDATE slot SET state = 'retained', claim_pid = NULL, claim_token = NULL, provider_pgid = NULL WHERE id = 1 AND owner_token = ? AND claim_token = ?", (owner_token, claim_token))

    def _record_reconcile_pgid(proc: Optional[subprocess.Popen]) -> None:
        if proc is None:
            return
        with _tx(conn, deadline):
            conn.execute(
                "UPDATE slot SET provider_pgid = ? WHERE id = 1 AND owner_token = ? AND claim_token = ?",
                (proc.pid, owner_token, claim_token),
            )

    # An interrupted run has a bound machine ID even with a provider that cannot
    # correlate ambiguous creates. Query its inventory without a label filter.
    list_args = [provider_cmd, pid, "list", account] + ([] if inspect or rc_row is not None else [corr_id])
    l_rc, l_out, l_fail = _run_provider(list_args, deadline=deadline)
    code, ra = _http_and_retry(_decode_json_object(l_out))
    if code in QUIET_HTTP_CODES:
        with _tx(conn, deadline):
            _revert_retained()
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=handle, post_create=True, reason="reconcile_list_cooldown", retry_after_s=ra)
            return _emit({"ambiguous": True, "http_status": code, "reason": "reconcile_cooldown"}, 4)
    if l_rc != 0:
        with _tx(conn, deadline):
            _revert_retained()
        return _emit({"ambiguous": True, "reason": l_fail or "reconcile_list_failed"}, 5)

    if inspect:
        inventory = _parse_instabox_list(l_out)
        with _tx(conn, deadline):
            _revert_retained()
        if inventory is None:
            return _emit({"ambiguous": True, "reason": "reconcile_list_malformed"}, 5)
        return _emit({"status": "denied", "reason": "manual_reconcile_required",
                      "own_count": sum(owner == "own" for _, _, owner in inventory)}, 2)

    rows = _parse_instabox_list(l_out) if pid == "instabox" else _parse_authoritative_list(l_out)
    if rows is None or (recorded_vm_id is not None and any(
        vid == recorded_vm_id and own != "own" for vid, _, own in rows
    )):
        with _tx(conn, deadline):
            _revert_retained()
        return _emit({"ambiguous": True, "reason": "reconcile_list_malformed"}, 5)

    matches = [vid for vid, rcid, own in rows if own == "own" and (rcid == corr_id or (recorded_vm_id is not None and vid == recorded_vm_id))]
    if not matches and recorded_vm_id is None and time.time() < (created_at + max_rt):
        with _tx(conn, deadline):
            _revert_retained()
        return _emit({"ambiguous": True, "reason": "create_ttl_not_elapsed"}, 5)

    deleted = 0
    for vid in matches:
        with _tx(conn, deadline):
            cd_state, cd_code = _cooldown_status_in_tx(conn)
            if cd_state == "active":
                _revert_retained()
                return _emit({"ambiguous": True, "http_status": cd_code, "reason": "reconcile_cooldown"}, 4)
        d_rc, d_out, d_fail = _run_provider(
            [provider_cmd, pid, "delete", vid, account],
            deadline=deadline,
            on_provider_spawn=_record_reconcile_pgid,
        )
        code, ra = _http_and_retry(_decode_json_object(d_out))
        if not _delete_confirmed(d_rc, d_out):
            with _tx(conn, deadline):
                _revert_retained()
                if code in QUIET_HTTP_CODES:
                    _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=handle, post_create=True, reason="reconcile_delete_cooldown", retry_after_s=ra)
                    return _emit({"ambiguous": True, "http_status": code, "reason": "reconcile_delete_cooldown"}, 4)
            return _emit({"ambiguous": True, "reason": d_fail or "reconcile_delete_unconfirmed"}, 5)
        deleted += 1

    with _tx(conn, deadline):
        if conn.execute("DELETE FROM slot WHERE id = 1 AND owner_token = ? AND claim_token = ?", (owner_token, claim_token)).rowcount != 1:
            return _emit({"ambiguous": True, "reason": "reconcile_claim_lost"}, 5)
        if rc_row is not None:
            conn.execute("INSERT OR REPLACE INTO released_run (id, handle) VALUES (1, ?)", (handle,))
            conn.execute("DELETE FROM run_claim WHERE handle = ?", (handle,))
    return _emit({"status": "reconciled", "deleted": deleted}, 0)


def _build_parser() -> _JsonArgumentParser:
    parser = _JsonArgumentParser(prog="keyless_entry", add_help=False)
    sub = parser.add_subparsers(dest="verb", required=True)
    p_acq = sub.add_parser("acquire", add_help=False)
    for opt, default in (("--provider", None), ("--spec", "-"), ("--image", None), ("--task", None), ("--max-runtime-s", None), ("--acquire-timeout", None)):
        p_acq.add_argument(opt, default=default)
    p_run = sub.add_parser("run", add_help=False)
    p_run.add_argument("handle")
    p_run.add_argument("--tarball", required=True)
    suite = p_run.add_mutually_exclusive_group(required=True)
    suite.add_argument("--suite-cmd")
    suite.add_argument("--vm-accept", action="store_true")
    p_run.add_argument("--writer-cmd", default=None)
    p_run.add_argument("--timeout", required=True)
    for command in (p_acq, p_run):
        command.add_argument("--task-id")
        command.add_argument("--max-turns")
    p_rel = sub.add_parser("release", add_help=False)
    p_rel.add_argument("handle")
    p_rel.add_argument("--delete-timeout", dest="delete_timeout", default=None)
    sub.add_parser("reconcile", add_help=False).add_argument("--inspect", action="store_true")
    return parser


def _compute_operation_budget(parsed: argparse.Namespace) -> Tuple[Optional[float], Optional[int], Optional[int]]:
    """Validate CLI args and return (budget_s, extra_int, err_rc) before DB setup."""
    verb = parsed.verb
    if verb in ("acquire", "run"):
        writer_cmd = getattr(parsed, "writer_cmd", None) if verb == "run" else None
        bad_writer_cmd = (
            writer_cmd is not None and (
                getattr(parsed, "vm_accept", False)
                or not writer_cmd
                or not writer_cmd.strip()
                or "\x00" in writer_cmd
            )
        )
        if ((parsed.task_id is not None and (len(parsed.task_id) > MAX_VM_TASK_ID_LEN
                or not _SAFE_TASK_ID_RE.fullmatch(parsed.task_id) or getattr(parsed, "task", None) is not None))
                or _parse_int_range(parsed.max_turns, 1, 1, max(VM_WRITER_TURN_BUDGETS.values())) is None
                or bad_writer_cmd):
            return None, None, (_emit_run_err("invalid_writer_args", 2) if verb == "run" else
                                _emit({"status": "denied", "reason": "invalid_writer_args"}, 2))
    if verb == "acquire":
        max_rt = _parse_int_range(parsed.max_runtime_s, DEFAULT_MAX_RUNTIME_S, MIN_MAX_RUNTIME_S, MAX_MAX_RUNTIME_S)
        if max_rt is None:
            return None, None, _emit({"status": "denied", "reason": "invalid_max_runtime"}, 2)
        acq_t = _parse_int_range(parsed.acquire_timeout, int(DEFAULT_ACQUIRE_TIMEOUT_S), 1, int(MAX_ACQUIRE_TIMEOUT_S))
        if acq_t is None:
            return None, None, _emit({"status": "denied", "reason": "invalid_acquire_timeout"}, 2)
        if any(opt is not None and (not opt or opt != opt.strip() or _has_control_chars(opt))
               for opt in (parsed.provider, parsed.spec, parsed.task)):
            return None, None, _emit({"status": "denied", "reason": "invalid_acquire_args"}, 2)
        if parsed.image is not None and not valid_vm_image(parsed.image):
            return None, None, _emit({"status": "denied", "reason": "invalid_vm_image"}, 2)
        return float(acq_t), max_rt, None
    if verb == "run":
        if not _HANDLE_RE.fullmatch(parsed.handle):
            return None, None, _emit_run_err("invalid_handle", 2)
        suite_t = _parse_int_range(parsed.timeout, -1, MIN_SUITE_TIMEOUT_S, MAX_SUITE_TIMEOUT_S)
        if suite_t is None:
            return None, None, _emit_run_err("invalid_timeout", 2)
        if not parsed.vm_accept and (not parsed.suite_cmd or "\x00" in parsed.suite_cmd):
            return None, None, _emit_run_err("invalid_suite_cmd", 2)
        managed = parsed.writer_cmd is not None or os.environ.get(WRITER_RUN_ENV) == "1"
        return float(suite_t) + (WRITER_TEARDOWN_S if managed else EXEC_OVERHEAD_S), suite_t, None
    if verb == "release":
        if not _HANDLE_RE.fullmatch(parsed.handle):
            return None, None, _emit({"status": "denied", "reason": "invalid_handle"}, 2)
        del_t = _parse_int_range(parsed.delete_timeout, int(DEFAULT_DELETE_TIMEOUT_S), 1, int(MAX_DELETE_TIMEOUT_S))
        if del_t is None:
            return None, None, _emit({"status": "denied", "reason": "invalid_release_args"}, 2)
        return float(del_t), None, None
    return DEFAULT_DELETE_TIMEOUT_S, None, None


def main(argv: Optional[Sequence[str]] = None) -> int:
    entry_start = time.monotonic()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    verb_hint = raw_args[0] if raw_args else ""

    if verb_hint == "release":
        for sig_name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, signal.SIG_IGN)
                except (OSError, ValueError):
                    pass
        sig_usr1 = getattr(signal, "SIGUSR1", None)
        if sig_usr1 is not None:
            try:
                signal.signal(sig_usr1, _handle_term_signal)
            except (OSError, ValueError):
                pass
    else:
        for sig_name in ("SIGINT", "SIGTERM", "SIGUSR1"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_term_signal)
                except (OSError, ValueError):
                    pass

    if any(k in os.environ for k in FORBIDDEN_LEGACY_KEY_VARS):
        return _emit({"status": "denied", "reason": "legacy_ssh_key_forbidden"}, 2)

    try:
        parsed = _build_parser().parse_args(raw_args)
    except _CliError:
        return _emit_run_err("invalid_run_args", 2) if verb_hint == "run" else _emit({"status": "denied", "reason": "invalid_args"}, 2)

    budget_s, extra_int, arg_err = _compute_operation_budget(parsed)
    if arg_err is not None or budget_s is None:
        return arg_err if arg_err is not None else 2

    # One single monotonic operation deadline covering DB open, schema, provider calls, and outcome writes!
    deadline = entry_start + budget_s
    verb = parsed.verb
    err_out = (lambda c: _emit_run_err(c, 2)) if verb == "run" else (lambda c: _emit({"status": "denied", "reason": c}, 2))

    provider_cmd = _validate_provider_cmd(os.environ.get("PROVIDER_CMD"))
    if provider_cmd is None:
        return err_out("invalid_provider_cmd")
    try:
        sess_fd, sess_path = _open_sessions_dir(os.environ.get("VM_STATE"))
    except OSError:
        return err_out("invalid_vm_state")

    conn: Optional[sqlite3.Connection] = None
    try:
        try:
            conn = _open_state_db(sess_fd, sess_path, deadline)
        except (OSError, sqlite3.Error):
            if verb == "run":
                return _emit_run_err("corrupt_state_db", 3, ambiguous=True)
            if verb == "release":
                return _emit({"ambiguous": True, "handle": parsed.handle, "reason": "corrupt_state_db"}, 4)
            return _emit({"status": "cooling_down", "reason": "corrupt_state_db"}, 3)
        try:
            env, env_err = _build_provider_env()
            if env is None:
                return err_out(env_err)
            if _validate_provider_repo(env.get("PROVIDER_REPO")) is None:
                return err_out("provider_repo_required")
            # Release and reconcile authorize cleanup from the bound slot.
            if verb in ("acquire", "run") and not _repo_allowed(env, deadline):
                return err_out("egress_denied")
            if verb == "acquire":
                return _cmd_acquire(parsed, provider_cmd, conn, deadline, extra_int or DEFAULT_MAX_RUNTIME_S)
            if verb == "run":
                if parsed.writer_cmd is not None or os.environ.get(WRITER_RUN_ENV) == "1":
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGUSR1):
                        signal.signal(sig, _interrupt_run)
                return _cmd_run(parsed, provider_cmd, conn, sess_fd, sess_path, deadline, extra_int or 1)
            if verb == "release":
                return _cmd_release(parsed, provider_cmd, conn, sess_fd, deadline)
            return _cmd_reconcile(provider_cmd, conn, deadline, inspect=parsed.inspect)
        except _RunInterrupted as exc:
            return _emit_run_err("run_interrupted", 128 + exc.signum)
        except sqlite3.Error:
            return _emit_run_err("state_db_error", 4, ambiguous=True) if verb == "run" else _emit({"ambiguous": True, "reason": "state_db_error"}, 5)
    finally:
        if conn is not None:
            conn.close()
        os.close(sess_fd)


if __name__ == "__main__":
    sys.exit(main())
