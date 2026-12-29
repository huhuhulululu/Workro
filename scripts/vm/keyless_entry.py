#!/usr/bin/env python3
"""Keyless free-VM test-suite entry shim (Mode A, Python 3.9 stdlib only).

Implements `acquire`, `run`, `release`, and `reconcile` over an operator
provider command (`PROVIDER_CMD`) backed by a single SQLite WAL state database
and SEI CERT FIO02-C `dir_fd`-pinned path operations.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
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
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

_REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")
if _REPO_SRC not in sys.path:
    sys.path.insert(0, _REPO_SRC)

from workro import vm_keyscan
from workro.keyallow import _is_strict_command
from workro.policy import read_config_object
from workro.types import is_group_launch_model
from workro.vm_writer_cmd import (
    VM_WRITER_IDENTITY_MISMATCH,
    VM_WRITER_IDENTITY_MISSING,
    VMWriterConfig,
    build_vm_writer_launch_argv,
    load_vm_writer_config,
    resolve_vm_writer_observed_identity,
    verify_vm_writer_identity,
)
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
    _SAFE_TASK_ID_RE,
    _decode_json_object,
    _isolated_git_env,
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
        started_at_epoch INTEGER NOT NULL
    )""",
)

_REMOTE_EXTRACT_AND_RUN_PY = (
    "import os, shutil, signal, subprocess, sys, tarfile, tempfile\n"
    "tar_path, suite_cmd = sys.argv[1], sys.argv[2]\n"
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
    "    rc = subprocess.run(\n"
    "        ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "         'LANG=C', 'TMPDIR=' + vm_tmp, 'sh', '-c', suite_cmd], cwd=work\n"
    "    ).returncode\n"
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
    "import atexit, base64, binascii, json, os, re, signal, subprocess, sys, tempfile, threading, time\n"
    "root, writer_cmd = sys.argv[1], sys.argv[2]\n"
    + "watch_py = " + repr(_REMOTE_WRITER_WATCH_PY) + "\n"
    + "work = os.path.join(root, 'work')\n"
    "empty_home = os.path.join(root, 'home')\n"
    "vm_tmp = os.path.join(root, 'tmp')\n"
    "log_path = os.path.join(root, 'writer.log')\n"
    "status_path = os.path.join(root, 'writer.status.json')\n"
    "gateway = len(sys.argv) > 3\n"
    "writer_env = None\n"
    "writer_input = subprocess.DEVNULL\n"
    "raw_wins = []\n"
    "rev_wins = []\n"
    "extra_pats = []\n"
    "anchored = []\n"
    "_ASCII_WS = b' \\t\\r\\n\\v\\f'\n"
    "_HEX_RE = re.compile(rb'[0-9A-Fa-f]{48,}')\n"
    "_B64_STD_RE = re.compile(rb'[A-Za-z0-9+/]{32,}')\n"
    "_B64_URL_RE = re.compile(rb'[A-Za-z0-9\\-_]{32,}')\n"
    "_DUMP_ROW_RE = re.compile(\n"
    "    rb'(?m)^[0-9A-Fa-f]{8,16}(?:: ([0-9A-Fa-f ]{39})  [^\\r\\n]{1,16}'\n"
    "    rb'|  ([0-9A-Fa-f ]{48})  \\|[^\\r\\n]{1,16}\\|(?:\\r?\\n(\\*))?)\\r?$'\n"
    ")\n"
    "_HEX_PREFIX_RE = re.compile(rb'[0\\\\][xX]')\n"
    "def _dump_column(row):\n"
    "    if row[3]: return row[2] * 2\n"
    "    return row[1] or row[2]\n"
    "def _wipe_ba(b):\n"
    "    b[:] = bytes(len(b))\n"
    "if gateway:\n"
    "    def remove_key():\n"
    "        for bucket in (raw_wins, rev_wins, extra_pats):\n"
    "            for p in bucket: _wipe_ba(p)\n"
    "            bucket.clear()\n"
    "        for pattern, offsets, _ in anchored:\n"
    "            _wipe_ba(pattern)\n"
    "            offsets.clear()\n"
    "        anchored.clear()\n"
    "        try: os.unlink(os.path.join(root, 'writer.key'))\n"
    "        except FileNotFoundError: pass\n"
    "    atexit.register(remove_key)\n"
    "    key = os.environb.pop(b'ANTHROPIC_API_KEY')\n"
    "    def _add_u(lst, b):\n"
    "        if not b: return\n"
    "        for e in lst:\n"
    "            if e == b: _wipe_ba(b); return\n"
    "        lst.append(b)\n"
    "    def _add_anchored(pattern, needs_nul=False):\n"
    "        if len(pattern) < 24:\n"
    "            _add_u(extra_pats, pattern)\n"
    "            return\n"
    "        offsets = list(range(len(pattern) - 11))\n"
    "        anchored.append((pattern, offsets, needs_nul))\n"
    "        offsets.sort(key=lambda pos: pattern[pos:pos+12])\n"
    "    kn = len(key)\n"
    "    rev = bytearray(key); rev.reverse()\n"
    "    try:\n"
    "        if kn < 24:\n"
    "            _add_u(raw_wins, bytearray(key)); _add_u(rev_wins, bytearray(rev))\n"
    "        elif kn <= 512:\n"
    "            for i in range(kn - 23):\n"
    "                _add_u(raw_wins, bytearray(key[i:i+24]))\n"
    "                _add_u(rev_wins, bytearray(rev[i:i+24]))\n"
    "        else:\n"
    "            _add_anchored(bytearray(key))\n"
    "            _add_anchored(bytearray(rev))\n"
    "        try: ktxt = key.decode('utf-8'); kutf8 = True\n"
    "        except UnicodeDecodeError: ktxt = key.decode('latin-1'); kutf8 = False\n"
    "        if kutf8:\n"
    "            ru = bytearray(ktxt[::-1].encode('utf-8'))\n"
    "            if ru != rev: _add_u(extra_pats, ru)\n"
    "            else: _wipe_ba(ru)\n"
    "        for encoding in ('utf-16-le', 'utf-16-be'):\n"
    "            _add_anchored(bytearray(ktxt.encode(encoding)), needs_nul=ktxt.isascii())\n"
    "    finally:\n"
    "        _wipe_ba(rev)\n"
    # Preserve three dump rows across a read boundary, as in vm_keyscan._KeyStream.
    "    ov_len = max([len(p) - 1 for p in raw_wins + rev_wins + extra_pats] + [256])\n"
    "    writer_input = open(os.path.join(root, 'writer.prompt'), 'rb')\n"
    "    config_dir = tempfile.mkdtemp(prefix='claude-', dir=root)\n"
    "    os.chmod(config_dir, 0o700)\n"
    "    writer_env = dict(PATH='/usr/local/bin:/usr/bin:/bin', HOME=empty_home, TMPDIR=vm_tmp, LANG='C',\n"
    "                      CLAUDE_CONFIG_DIR=config_dir, ANTHROPIC_BASE_URL=sys.argv[3],\n"
    "                      ANTHROPIC_API_KEY=os.fsdecode(key))\n"
    "    command = json.loads(writer_cmd)\n"
    "else:\n"
    "    command = ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "               'LANG=C', 'TMPDIR=' + vm_tmp, 'PYTHONDONTWRITEBYTECODE=1', 'sh', '-c', writer_cmd]\n"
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
    "            command, env=writer_env, cwd=work, stdin=writer_input,\n"
    "            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,\n"
    "            **_group_kw(pgid),\n"
    "        )\n"
    "        children.append(proc)\n"
    "    except (OSError, subprocess.SubprocessError) as exc:\n"
    "        start_err = exc\n"
    "    if terminated:\n"
    "        _kill_group()\n"
    "tail = [b'']\n"
    "key_hit = []\n"
    "read_complete = []\n"
    "obs_models = []\n"
    "obs_result_usage_models = []\n"
    "obs_families = []\n"
    "obs_assistant = []\n"
    "obs_truncated = []\n"
    "obs_conflict = []\n"
    "bad_json_line = []\n"
    "_OBS_LINE_CAP = 4 * 1024 * 1024\n"
    "_OBS_DOC_CAP = 4 * 1024 * 1024\n"
    "_EXEC_TYPES = frozenset(('assistant', 'result', 'response'))\n"
    "class _JPairs(list): pass\n"
    "def _rec_obs(bucket, val, cap, strip=True):\n"
    "    item = (val.strip() if strip else val) if type(val) is str else ''\n"
    "    if len(item) > cap: item = ''\n"
    "    if item not in bucket:\n"
    "        if len(bucket) < 16: bucket.append(item)\n"
    "        else: obs_truncated.append(True)\n"
    "def _obs_extract_all(obj, include_top_model, ev_type=None, allow_assistant=False, result_usage_bucket=None):\n"
    "    for k, v in obj:\n"
    "        if k == 'message' and type(v) is _JPairs:\n"
    "            roles = [mv for mk, mv in v if mk == 'role']\n"
    "            bad_role = any(r != 'assistant' for r in roles)\n"
    "            msg_asst = False\n"
    "            if allow_assistant:\n"
    "                if bad_role:\n"
    "                    if ev_type == 'assistant' or len(roles) > 1: obs_conflict.append(True)\n"
    "                elif ev_type == 'assistant' or len(roles) > 0:\n"
    "                    msg_asst = True\n"
    "            for mk, mv in v:\n"
    "                if mk in ('actual_model', 'served_model', 'model'):\n"
    "                    _rec_obs(obs_models, mv, 256)\n"
    "                    if mk == 'model' and msg_asst and type(mv) is str and 0 < len(mv.strip()) <= 256:\n"
    "                        obs_assistant.append(True)\n"
    "                elif mk in ('actual_family', 'family'): _rec_obs(obs_families, mv, 64)\n"
    "        elif k == 'modelUsage' and type(v) is _JPairs:\n"
    "            for uk, _uv in v:\n"
    "                if result_usage_bucket is not None: _rec_obs(result_usage_bucket, uk, 256, strip=False)\n"
    "                else: _rec_obs(obs_models, uk, 256)\n"
    "        elif k in ('actual_model', 'served_model'): _rec_obs(obs_models, v, 256)\n"
    "        elif include_top_model and k == 'model': _rec_obs(obs_models, v, 256)\n"
    "        elif k in ('actual_family', 'family'): _rec_obs(obs_families, v, 64)\n"
    "def _obs_pairs(obj):\n"
    "    if type(obj) is not _JPairs: return\n"
    "    types = [v for k, v in obj if k == 'type']\n"
    "    subtypes = [v for k, v in obj if k == 'subtype']\n"
    "    has_init = any(s == 'init' for s in subtypes)\n"
    "    has_exec = any(\n"
    "        k in ('actual_model', 'served_model')\n"
    "        or (k == 'modelUsage' and type(v) is _JPairs and len(v) > 0)\n"
    "        or (k == 'message' and type(v) is _JPairs and any(mk in ('actual_model', 'served_model', 'model') for mk, _mv in v))\n"
    "        for k, v in obj\n"
    "    )\n"
    "    if types:\n"
    "        if len(types) == 1 and types[0] == 'system' and not has_exec: return\n"
    "        if len(types) > 1:\n"
    "            obs_conflict.append(True)\n"
    "            _obs_extract_all(obj, True)\n"
    "            return\n"
    "        ev_type = types[0]\n"
    "        if type(ev_type) is str and ev_type in _EXEC_TYPES:\n"
    "            if has_init:\n"
    "                if has_exec:\n"
    "                    obs_conflict.append(True)\n"
    "                    _obs_extract_all(obj, True)\n"
    "                return\n"
    "            _obs_extract_all(obj, ev_type in ('result', 'response'), ev_type, ev_type in ('assistant', 'response'), obs_result_usage_models if ev_type == 'result' else None)\n"
    "            return\n"
    "        if has_exec:\n"
    "            obs_conflict.append(True)\n"
    "            _obs_extract_all(obj, True)\n"
    "        return\n"
    "    if has_init:\n"
    "        if has_exec:\n"
    "            obs_conflict.append(True)\n"
    "            _obs_extract_all(obj, True)\n"
    "        return\n"
    "    if not has_exec: return\n"
    "    _obs_extract_all(obj, False, None, not subtypes)\n"
    "def _obs_json(raw_b, record_bad=True):\n"
    "    s = raw_b.strip()\n"
    "    if not s or not s.startswith(b'{'): return False\n"
    "    if not s.endswith(b'}'):\n"
    "        if record_bad: bad_json_line.append(True)\n"
    "        return False\n"
    "    try: obj = json.loads(s.decode('utf-8'), object_pairs_hook=_JPairs)\n"
    "    except (UnicodeDecodeError, ValueError, RecursionError):\n"
    "        if record_bad: bad_json_line.append(True)\n"
    "        return False\n"
    "    if type(obj) is not _JPairs:\n"
    "        if record_bad: bad_json_line.append(True)\n"
    "        return False\n"
    "    _obs_pairs(obj)\n"
    "    return True\n"
    "def _has_large(blk, lkey, loffs):\n"
    "    if len(blk) < 24: return False\n"
    "    bl = len(blk)\n"
    "    for q in range(0, bl - 11, 12):\n"
    "        an = bytes(blk[q:q+12])\n"
    "        lo, hi = 0, len(loffs)\n"
    "        while lo < hi:\n"
    "            md = (lo + hi) // 2\n"
    "            if lkey[loffs[md]:loffs[md]+12] < an: lo = md + 1\n"
    "            else: hi = md\n"
    "        if lo < len(loffs) and lkey[loffs[lo]:loffs[lo]+12] == an:\n"
    "            for pos in range(max(0, q - 12), min(bl - 24, q) + 1):\n"
    "                if blk[pos:pos+24] in lkey: return True\n"
    "    return False\n"
    "def _match_raw_only(blk):\n"
    "    for bucket in (raw_wins, rev_wins, extra_pats):\n"
    "        for pattern in bucket:\n"
    "            if pattern in blk: return True\n"
    "    for pattern, offsets, needs_nul in anchored:\n"
    "        if needs_nul and b'\\x00' not in blk: continue\n"
    "        if _has_large(blk, pattern, offsets): return True\n"
    "    return False\n"
    "def _decode_b64_run(run, urlsafe):\n"
    "    dfn = base64.urlsafe_b64decode if urlsafe else base64.b64decode\n"
    "    rl = len(run)\n"
    "    for off in (0, 1, 2, 3):\n"
    "        rem = rl - off\n"
    "        if rem < 32: continue\n"
    "        mod = rem & 3\n"
    "        if mod == 1: sub = run[off:off + rem - 1]; pad = b''\n"
    "        elif mod == 2: sub = run[off:]; pad = b'=='\n"
    "        elif mod == 3: sub = run[off:]; pad = b'='\n"
    "        else: sub = run[off:]; pad = b''\n"
    "        if len(sub) < 32: continue\n"
    "        dec = bytearray(dfn(sub + pad))\n"
    "        try:\n"
    "            if _match_raw_only(dec): return True\n"
    "        finally:\n"
    "            _wipe_ba(dec)\n"
    "    return False\n"
    "def _has_hex_run(data):\n"
    "    for match in _HEX_RE.finditer(data):\n"
    "        run = match.group(0)\n"
    "        for off in (0, 1):\n"
    "            sub_len = (len(run) - off) & ~1\n"
    "            if sub_len < 48: continue\n"
    "            dec = bytearray(binascii.unhexlify(run[off:off + sub_len]))\n"
    "            try:\n"
    "                if _match_raw_only(dec): return True\n"
    "            finally:\n"
    "                _wipe_ba(dec)\n"
    "    return False\n"
    "def _has_decoded_run(nows):\n"
    "    if len(nows) < 32: return False\n"
    "    if _has_hex_run(nows): return True\n"
    "    for m in _B64_STD_RE.finditer(nows):\n"
    "        if _decode_b64_run(m.group(0), False): return True\n"
    "    for m in _B64_URL_RE.finditer(nows):\n"
    "        run = m.group(0)\n"
    "        if b'-' not in run and b'_' not in run: continue\n"
    "        if _decode_b64_run(run, True): return True\n"
    "    return False\n"
    "def _matches_views(raw, nows, nonul, path):\n"
    "    if _match_raw_only(raw) or (raw != nows and _match_raw_only(nows)):\n"
    "        return True\n"
    "    if path != nows and _match_raw_only(path):\n"
    "        return True\n"
    "    if nonul != nows and _has_decoded_run(nonul):\n"
    "        return True\n"
    "    if _has_decoded_run(nows): return True\n"
    "    if len(nows) < 48: return False\n"
    "    if b': ' in raw or b'  |' in raw:\n"
    "        columns = _DUMP_ROW_RE.sub(_dump_column, raw)\n"
    "        if columns != raw and _has_hex_run(columns.translate(None, _ASCII_WS)):\n"
    "            return True\n"
    "    compact = _HEX_PREFIX_RE.sub(b'', nows).translate(None, b':,')\n"
    "    return compact != nows and _has_hex_run(compact)\n"
    "def _read_out():\n"
    "    raw_tail = nows_tail = nonul_tail = path_tail = b''\n"
    "    line_buf = bytearray()\n"
    "    doc_buf = bytearray()\n"
    "    doc_over = False\n"
    "    line_over = False\n"
    "    while True:\n"
    "        try:\n"
    "            chunk = proc.stdout.read(4096)\n"
    "        except (OSError, ValueError):\n"
    "            return\n"
    "        if not chunk:\n"
    "            if gateway and not key_hit:\n"
    "                if line_over:\n"
    "                    obs_truncated.append(True)\n"
    "                elif line_buf:\n"
    "                    _obs_json(bytes(line_buf))\n"
    "                if bad_json_line and not obs_truncated:\n"
    "                    if doc_over or not doc_buf:\n"
    "                        obs_truncated.append(True)\n"
    "                    else:\n"
    "                        obs_models.clear()\n"
    "                        obs_result_usage_models.clear()\n"
    "                        obs_families.clear()\n"
    "                        obs_assistant.clear()\n"
    "                        obs_conflict.clear()\n"
    "                        if not _obs_json(bytes(doc_buf), record_bad=False):\n"
    "                            obs_truncated.append(True)\n"
    "            read_complete.append(True)\n"
    "            return\n"
    "        if gateway and not key_hit:\n"
    "            raw_buf = raw_tail + chunk\n"
    "            nows_chunk = chunk.translate(None, _ASCII_WS)\n"
    "            nows_buf = nows_tail + nows_chunk\n"
    "            nonul_buf = nonul_tail + nows_chunk.replace(b'\\x00', b'')\n"
    "            path_buf = path_tail + nows_chunk.replace(b'/', b'')\n"
    "            if _matches_views(raw_buf, nows_buf, nonul_buf, path_buf):\n"
    "                key_hit.append(True)\n"
    "                obs_models.clear()\n"
    "                obs_result_usage_models.clear()\n"
    "                obs_families.clear()\n"
    "                obs_assistant.clear()\n"
    "                obs_truncated.clear()\n"
    "                obs_conflict.clear()\n"
    "                bad_json_line.clear()\n"
    "                line_buf.clear()\n"
    "                doc_buf.clear()\n"
    "                raw_tail = nows_tail = nonul_tail = path_tail = b''\n"
    "            else:\n"
    "                raw_tail = raw_buf[-ov_len:]\n"
    "                nows_tail = nows_buf[-ov_len:]\n"
    "                nonul_tail = nonul_buf[-ov_len:]\n"
    "                path_tail = path_buf[-ov_len:]\n"
    "                if not doc_over:\n"
    "                    if len(doc_buf) + len(chunk) <= _OBS_DOC_CAP:\n"
    "                        doc_buf.extend(chunk)\n"
    "                    else:\n"
    "                        doc_over = True\n"
    "                        doc_buf.clear()\n"
    "                for part in chunk.splitlines(True):\n"
    "                    if part.endswith(b'\\n'):\n"
    "                        if not line_over and len(line_buf) + len(part) <= _OBS_LINE_CAP:\n"
    "                            line_buf.extend(part)\n"
    "                            _obs_json(bytes(line_buf))\n"
    "                        else:\n"
    "                            obs_truncated.append(True)\n"
    "                        line_buf.clear()\n"
    "                        line_over = False\n"
    "                    elif not line_over and len(line_buf) + len(part) <= _OBS_LINE_CAP:\n"
    "                        line_buf.extend(part)\n"
    "                    else:\n"
    "                        line_buf.clear()\n"
    "                        line_over = True\n"
    "                        obs_truncated.append(True)\n"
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
    "    if not key_hit: lfh.write(tail[0])\n"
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
    "if gateway:\n"
    "    st.update(key_hit=bool(key_hit), read_complete=bool(read_complete))\n"
    "    if not key_hit:\n"
    "        if obs_models: st['observed_models'] = obs_models\n"
    "        if obs_result_usage_models: st['observed_result_usage_models'] = obs_result_usage_models\n"
    "        if obs_families: st['observed_families'] = obs_families\n"
    "        if obs_assistant: st['assistant_model_seen'] = True\n"
    "        if obs_truncated: st['identity_truncated'] = True\n"
    "        if obs_conflict: st['identity_conflict'] = True\n"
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
    "gateway = len(sys.argv) > 4\n"
    "output = []\n"
    "report = {}\n"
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
    "            data = fh.read(limit)\n"
    "            return data if gateway else data.decode('utf-8', 'replace')\n"
    "    except OSError:\n"
    "        if gateway: raise\n"
    "        return ''\n"
    "def write_err(text):\n"
    "    if gateway:\n"
    "        data = text if isinstance(text, bytes) else text.encode('utf-8')\n"
    "        output.append(base64.b64encode(data).decode('ascii'))\n"
    "        return\n"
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
    "    if gateway:\n"
    "        report['key_hit'] = wstat.get('key_hit')\n"
    "        if not wstat.get('key_hit'):\n"
    "            if type(wstat.get('observed_models')) is list:\n"
    "                report['observed_models'] = wstat['observed_models']\n"
    "            if type(wstat.get('observed_result_usage_models')) is list:\n"
    "                report['observed_result_usage_models'] = wstat['observed_result_usage_models']\n"
    "            if type(wstat.get('observed_families')) is list:\n"
    "                report['observed_families'] = wstat['observed_families']\n"
    "            if wstat.get('assistant_model_seen') is True:\n"
    "                report['assistant_model_seen'] = True\n"
    "            if wstat.get('identity_truncated') is True:\n"
    "                report['identity_truncated'] = True\n"
    "            if wstat.get('identity_conflict') is True:\n"
    "                report['identity_conflict'] = True\n"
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
    "    if gateway and (wstat.get('key_hit') is not False or wstat.get('read_complete') is not True):\n"
    "        return (125, None)\n"
    "    if w_rc != 0:\n"
    "        write_err(writer_tail)\n"
    "        return (w_rc, None)\n"
    "    if allow_suite != '1':\n"
    "        write_err(writer_tail)\n"
    "        if gateway: report['wait_disagrees'] = True\n"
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
    "    suite_tail = bytearray()\n"
    "    with subprocess.Popen(\n"
    "        ['env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=' + empty_home,\n"
    "         'LANG=C', 'TMPDIR=' + vm_tmp, 'PYTHONDONTWRITEBYTECODE=1', 'sh', '-c', suite_cmd],\n"
    "        cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,\n"
    "    ) as proc:\n"
    "        while True:\n"
    "            chunk = proc.stdout.read(4096)\n"
    "            if not chunk:\n"
    "                break\n"
    "            if gateway:\n"
    "                # Keep the complete stream within the provider response budget.\n"
    "                remaining = 256 * 1024 - len(suite_tail)\n"
    "                suite_tail.extend(chunk[:remaining])\n"
    "                if len(chunk) > remaining: report['output_overflow'] = True\n"
    "            else:\n"
    "                suite_tail = (suite_tail + chunk)[-8192:]\n"
    "        s_rc = proc.wait()\n"
    "    write_err(writer_tail)\n"
    "    if gateway:\n"
    "        write_err(bytes(suite_tail))\n"
    "        if report.get('output_overflow'): return (125, None)\n"
    "    elif suite_tail:\n"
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
    "    if gateway:\n"
    "        report['patch_b64'] = patch_b64\n"
    "    else:\n"
    "        print(json.dumps({'patch_b64': patch_b64}), flush=True)\n"
    "    return (0, None)\n"
    "rc, kill_sig = 1, None\n"
    "try:\n"
    "    rc, kill_sig = run()\n"
    "finally:\n"
    "    shutil.rmtree(root, ignore_errors=True)\n"
    "if gateway and status_read:\n"
    "    report.update(writer_status_read=True, output_b64=output)\n"
    "    print(json.dumps(report), flush=True)\n"
    "elif status_read and (rc != 0 or kill_sig is not None):\n"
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
                  timed_out: bool = False, truncated: bool = False, raw_rc: Optional[int] = None) -> int:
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
    return _emit(doc, rc)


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
    cwd: Optional[str] = None, on_provider_spawn: Optional[Any] = None, write_stdin: Optional[Any] = None,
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
        cwd=cwd, write_stdin=write_stdin,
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
    return _emit(payload, 0)


def _decode_job_wait(raw: bytes, provider: str) -> Optional[Dict[str, Any]]:
    """Map CLI fields once, retaining stream and cooldown data even on a conflict."""
    doc = _decode_json_object(raw)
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
    if not _validate_run_output(w_doc) or w_doc.get("timed_out"):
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
    result = _validate_run_output(doc)
    if rc != 0 or not result or not _successful_exec(result) or result.get("stderr"):
        return None
    payload = _decode_json_object((result.get("stdout") or "").encode("utf-8"))
    if not payload or set(payload) != {"verified_claude"}:
        return None
    path = payload["verified_claude"]
    if (type(path) is str and os.path.isabs(path) and os.path.normpath(path) == path
            and path != "/" and not _has_control_chars(path)):
        return path
    return None


def _read_writer_key(cfg: VMWriterConfig) -> Optional[bytearray]:
    """Open the key and validate permissions, minimum length, and disallowed bytes."""
    try:
        parent = os.stat(os.path.dirname(cfg.key_file), follow_symlinks=False)
        if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            return None
        fd, st = _open_regular_nofollow(cfg.key_file)
        if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
            os.close(fd)
            return None
        key, _ = vm_keyscan._read_key_fd(fd)  # consumes fd, removes one optional line ending
    except (OSError, ValueError):
        return None
    if (key is None or len(key) < vm_keyscan.MIN_KEY_BYTES
            or any(char in key for char in b"\x00" + vm_keyscan._ASCII_WS)):
        if key is not None:
            vm_keyscan._wipe(key)
        return None
    if b"/" in key:
        vm_keyscan._wipe(key)
        raise ValueError("vm_writer_key_has_slash")
    return key


def _write_writer_key(argv: Sequence[str], key: bytearray, deadline: float) -> Tuple[bool, Optional[int], Optional[int]]:
    offset = 0

    def write_chunk(fd: int) -> bool:
        nonlocal offset
        if offset == len(key):
            return os.write(fd, b"\n") == 1
        offset += os.write(fd, memoryview(key)[offset:])
        return False

    rc, out, _ = _run_provider(argv, deadline=deadline, write_stdin=write_chunk)
    if rc == 0 and out == b"WORKRO_KEY_WRITTEN\n":
        return True, None, None
    http, retry = _http_and_retry(_decode_json_object(out))
    return False, http, retry


def _claude_job(root: str, path: str, cfg: VMWriterConfig, turns: str, *, json_output: bool = False) -> str:
    command = build_vm_writer_launch_argv(path, cfg, turns, json_output=json_output)
    return "exec " + shlex.join([
        "env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "sh", "-c", _REMOTE_CLAUDE_START, "writer", root,
        "python3", "-I", "-B", "-c", _REMOTE_WRITER_RUN_PY, root, json.dumps(command), cfg.gateway_base_url,
    ])


def _scan_git_tree_blobs(
    stage: str, tree_sha: str, matcher: vm_keyscan._KeyMatcher,
    git: Sequence[str], env: Dict[str, str], deadline: float,
) -> str:
    """Scan every path and raw blob object of ``tree_sha`` via ls-tree and cat-file --batch."""
    failed = "vm_writer_scan_unconfirmed"
    rem = deadline - time.monotonic()
    if rem <= 0:
        return failed
    ls_proc = subprocess.run(
        list(git) + ["ls-tree", "-r", "-z", tree_sha], env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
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
            if not re.fullmatch(rb"[0-9a-f]{40}", oid_b):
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
    rem = deadline - time.monotonic()
    if rem <= 0:
        return failed
    proc: Optional[subprocess.Popen] = None
    timer: Optional[threading.Timer] = None
    timed_out = threading.Event()
    try:
        with tempfile.TemporaryFile(dir=os.path.dirname(stage)) as oid_fh:
            for oid in blob_oids:
                oid_fh.write((oid + "\n").encode("ascii"))
            oid_fh.flush()
            oid_fh.seek(0)
            proc = subprocess.Popen(
                list(git) + ["cat-file", "--batch"],
                stdin=oid_fh, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=env, shell=False,
            )

            def _kill_on_timeout() -> None:
                timed_out.set()
                assert proc is not None
                try:
                    proc.kill()
                except OSError:
                    pass

            timer = threading.Timer(rem, _kill_on_timeout)
            timer.daemon = True
            timer.start()

            assert proc.stdout is not None
            for expected_oid in blob_oids:
                if timed_out.is_set() or (deadline - time.monotonic()) <= 0:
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
                    if timed_out.is_set() or (deadline - time.monotonic()) <= 0:
                        return failed
                    want = vm_keyscan.CHUNK_SIZE if remaining > vm_keyscan.CHUNK_SIZE else remaining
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
            wait_rem = deadline - time.monotonic()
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
    flags = [flag for flag in _WRITER_FAIL_FLAGS if result.get(flag)]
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
    failed = "vm_writer_scan_unconfirmed"
    if not key or len(key) < vm_keyscan.MIN_KEY_BYTES:
        return None, failed
    own_matcher = matcher is None
    active_matcher = vm_keyscan._KeyMatcher(key) if own_matcher else matcher
    assert active_matcher is not None
    try:
        if report.get("key_hit") is True or active_matcher.matches((result.get("stderr") or "").encode("utf-8")):
            return None, "vm_writer_key_hit_rotate_key"
        outputs = report.get("output_b64")
        if type(outputs) is not list or report.get("key_hit") is not False:
            return None, failed
        for encoded in outputs:
            data = decode_patch_b64(encoded)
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
        if not _successful_exec(result):
            return None, _format_writer_failure_reason(result)
        report_keys = set(report)
        if (len(outputs) != 2
                or not _REQUIRED_WRITER_REPORT_KEYS.issubset(report_keys)
                or not report_keys.issubset(_REQUIRED_WRITER_REPORT_KEYS | _OPTIONAL_WRITER_REPORT_KEYS)):
            return None, failed
        patch = decode_patch_b64(report["patch_b64"])
        if not patch:
            return None, "empty_patch" if patch == b"" else "malformed_patch_output"
        env = _isolated_git_env(os.path.join(os.path.dirname(stage), "home"))
        git = ["git", "--no-replace-objects", "-C", stage, "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false"]
        try:
            applied = subprocess.run(
                git + ["apply", "--index", "--whitespace=nowarn", "-"], input=patch, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=deadline - time.monotonic(),
            )
            if applied.returncode:
                return None, "patch_apply_failed"
            tree = subprocess.run(
                git + ["write-tree"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=deadline - time.monotonic(),
            )
            if tree.returncode != 0 or not re.fullmatch(rb"[0-9a-f]{40}\n", tree.stdout):
                return None, failed
            tree_sha = tree.stdout.strip().decode("ascii")
            scan_err = _scan_git_tree_blobs(stage, tree_sha, active_matcher, git, env, deadline)
            if scan_err:
                return None, scan_err
            return tree_sha, ""
        except (OSError, ValueError, subprocess.TimeoutExpired):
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
    if report.get("identity_conflict") is True:
        return None, None, VM_WRITER_IDENTITY_MISMATCH
    if report.get("identity_truncated") is True:
        return None, None, VM_WRITER_IDENTITY_MISSING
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
        and is_group_launch_model(expected_launch_model)
    )
    if "observed_result_usage_models" in report:
        usage_models = report["observed_result_usage_models"]
        if type(usage_models) is not list:
            return None, None, VM_WRITER_IDENTITY_MISSING
        for raw_uk in usage_models:
            if can_exempt and type(raw_uk) is str and raw_uk == expected_launch_model:
                continue
            if type(raw_uk) is not str:
                return None, None, VM_WRITER_IDENTITY_MISSING
            if raw_uk not in models:
                models.append(raw_uk)
    if len(models) > 16:
        return None, None, VM_WRITER_IDENTITY_MISSING
    if "actual_family" in report and type(report["actual_family"]) is str:
        families.append(report["actual_family"])
    if "observed_families" in report and type(report["observed_families"]) is list:
        for item in report["observed_families"]:
            if type(item) is str and item not in families:
                families.append(item)
    canon_model, canon_family, err = resolve_vm_writer_observed_identity(models, families)
    if err is not None:
        return canon_model, canon_family, err
    if report.get("assistant_model_seen") is not True:
        return None, None, VM_WRITER_IDENTITY_MISSING
    return canon_model, canon_family, None


def _run_writer_mode(
    *, args: argparse.Namespace, writer_cmd: Optional[str], provider_cmd: str,
    pid: str, vm_id: str, remote_tar: str, deadline: float, suite_timeout: int,
    clear_run_claim: Any, record_cooldown_and_clear_claim: Any,
) -> int:
    run_start = time.monotonic()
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
        return max(0, int((time.monotonic() - run_start) * 1000))

    def _claim_releasable() -> bool:
        return not job_unsettled and (status_read or not ended_by_wait)

    def _release_claim_if_proven() -> bool:
        if not _claim_releasable():
            return False
        clear_run_claim()
        return True

    def _note_status_read(stdout_text: Any) -> None:
        nonlocal status_read
        if type(stdout_text) is str and _decode_json_object(stdout_text.encode("utf-8")) == {"writer_status_read": True}:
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
        cw_doc = _decode_job_wait(cw_out, pid)
        cw_http, cw_ra = _http_and_retry(cw_doc)
        if cw_http in QUIET_HTTP_CODES:
            cd_rc = _quiet_stop(cw_http, cw_ra, "job_wait_cooldown", emit=emit_cooldown)
            return False, cd_rc, cw_rc, cw_http
        if _classify_job_wait(cw_rc, cw_doc, jid, confirming_kill=True) == "ended":
            active_job_id = None
            job_unsettled = False
            return True, None, jk_rc, jk_http
        return False, None, cw_rc, cw_http

    def _remove_remote_key_best_effort() -> None:
        if remote_root is None:
            return
        rm_cmd = "exec " + shlex.join(["python3", "-I", "-B", "-c", _REMOTE_REMOVE_KEY_PY, remote_root])
        try:
            _run_provider(
                [provider_cmd, pid, "exec-json", vm_id, str(int(REMOTE_CLEANUP_TIMEOUT_CAP_S)), rm_cmd],
                deadline=deadline, cap_s=REMOTE_CLEANUP_TIMEOUT_CAP_S,
            )
        except OSError:
            pass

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
            return _emit_run_err(
                "job_kill_unconfirmed", 4,
                timed_out=True, raw_rc=jk_rc, http_status=jk_http, ambiguous=True,
            )
        cd_rc = _cleanup_remote()
        if cd_rc is not None:
            return cd_rc
        if not _release_claim_if_proven():
            return _emit_run_err("writer_status_unproven", 4, timed_out=True, ambiguous=True)
        return _emit_run_result(
            status="timeout", timed_out=True, stdout="", stderr=stderr_msg,
            duration_ms=_elapsed_ms(),
        )

    def _refuse_start(reason: str) -> int:
        cleanup_rc = _cleanup_remote()
        if cleanup_rc is not None:
            return cleanup_rc
        clear_run_claim()
        return _emit_run_err(reason, 2)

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
            return _emit_run_err(
                err_code, rc,
                truncated=truncated, raw_rc=raw_rc if raw_rc is not None else jk_rc,
                http_status=http_status if http_status is not None else jk_http,
                ambiguous=True,
            )
        if not kill_ok:
            return _emit_run_err(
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
        return _emit_run_err(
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
            clear_run_claim()
            return _emit_run_err(s_fail or "exec_failed", 4, truncated=(s_fail == "output_overflow"), ambiguous=True)
        if s_rc == 2:
            clear_run_claim()
            return _emit_run_err("egress_denied" if (isinstance(s_doc, dict) and s_doc.get("egress_denied") is True) else "exec_denied", 2)
        if s_rc != 0:
            clear_run_claim()
            return _emit_run_err("exec_provider_error", 4, raw_rc=s_rc, http_status=s_http, ambiguous=True)
        s_parsed = _validate_run_output(s_doc)
        if s_parsed is None:
            clear_run_claim()
            return _emit_run_err("malformed_exec_json", 4, ambiguous=True)
        s_st = s_parsed["status"]
        if s_st == "error" or s_parsed.get("ambiguous") is True:
            clear_run_claim()
            return _emit_run_err("exec_provider_error", 4, http_status=s_http, ambiguous=True)
        if s_st == "timeout" or s_parsed.get("timed_out") is True:
            return _finish_timeout("setup timed out\n" if config else s_parsed.get("stderr") or "setup timed out\n")
        if s_st != "exited" or s_parsed.get("exit_code") != 0:
            clear_run_claim()
            if config:
                return _emit_run_err("vm_writer_setup_failed", 4)
            return _emit_run_result(
                status=s_st, exit_code=s_parsed.get("exit_code"), signal_val=s_parsed.get("signal"),
                oom_killed=bool(s_parsed.get("oom_killed", False)),
                truncated=bool(s_parsed.get("truncated", False)),
                invalid_utf8=bool(s_parsed.get("invalid_utf8", False)),
                stdout="", stderr=s_parsed.get("stderr") or "", error=s_parsed.get("error") or "",
                duration_ms=_elapsed_ms(), raw_rc=s_parsed.get("raw_rc"), http_status=s_parsed.get("http_status"),
            )
        setup_payload = _decode_json_object((s_parsed.get("stdout") or "").encode("utf-8"))
        if setup_payload is None or not _valid_remote_root(setup_payload.get("root")):
            clear_run_claim()
            return _emit_run_err("malformed_exec_json", 4, ambiguous=True)
        remote_root = setup_payload["root"]
        if config and not _successful_exec(s_parsed):
            return _refuse_start("exec_provider_error")

        # Phase 2: Start writer command via job-start and wait via job-wait (job-kill on budget expiry).
        rem = work_deadline - time.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before writer\n")
        if config is not None:
            probe = "exec " + shlex.join([
                "python3", "-I", "-B", "-c", _REMOTE_CLAUDE_PROBE_PY, remote_root,
                config.claude_sha256_prefix, config.claude_version,
            ])
            probe_rc, probe_out, _ = _run_provider(
                [provider_cmd, pid, "exec-json", vm_id, str(math.ceil(rem)), probe], deadline=work_deadline,
            )
            probe_doc = _decode_json_object(probe_out)
            code, retry = _http_and_retry(probe_doc)
            if code in QUIET_HTTP_CODES:
                return _quiet_stop(code, retry, "exec_cooldown")
            cli = _verified_cli(probe_rc, probe_doc)
            if not cli:
                return _refuse_start("vm_writer_cli_unverified")
            prompt_rc, prompt_out, _ = _run_provider(
                [provider_cmd, pid, "push", vm_id, args.writer_spec, remote_root + "/writer.prompt"],
                deadline=work_deadline, cap_s=PUSH_TIMEOUT_CAP_S,
            )
            code, retry = _http_and_retry(_decode_json_object(prompt_out))
            if code in QUIET_HTTP_CODES:
                return _quiet_stop(code, retry, "push_cooldown")
            if prompt_rc != 0:
                return _refuse_start("writer_prompt_failed")
            expected_model = getattr(args, "expected_model", None)
            expected_family = getattr(args, "expected_family", None)
            writer_wrapper = _claude_job(
                remote_root, cli, config, args.max_turns,
                json_output=(expected_model is not None or expected_family is not None),
            )
            try:
                key = _read_writer_key(config)
            except ValueError as exc:
                return _refuse_start(str(exc))
            if key is None:
                return _refuse_start("vm_writer_key_invalid")
            key_matcher = vm_keyscan._KeyMatcher(key)
            write_cmd = "exec " + shlex.join(["python3", "-I", "-B", "-c", _REMOTE_WRITE_KEY_PY, remote_root])
            write_t = max(1, math.ceil(work_deadline - time.monotonic()))
            written, code, retry = _write_writer_key(
                [provider_cmd, pid, "exec-stdin", vm_id, str(write_t), write_cmd], key, work_deadline,
            )
            if code in QUIET_HTTP_CODES:
                _remove_remote_key_best_effort()
                return _quiet_stop(code, retry, "exec_cooldown")
            if not written:
                return _refuse_start("vm_writer_key_write_failed")
        else:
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
            if key is not None:
                _remove_remote_key_best_effort()
            return _quiet_stop(js_http, js_ra, "job_start_cooldown")
        if js_rc is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return _emit_run_err(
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
            return _emit_run_err("egress_denied" if (isinstance(js_doc, dict) and js_doc.get("egress_denied") is True) else "job_start_denied", 2)
        job_id = _parse_job_id(js_out) if js_rc == 0 else None
        if job_id is None or (key_matcher is not None and key_matcher.matches(job_id.encode("ascii"))):
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            return _emit_run_err("job_start_failed", 4, raw_rc=js_rc, http_status=js_http, ambiguous=True)
        active_job_id = job_id

        wait_rc: Optional[int] = None
        wait_key_hit = False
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
            w_doc = _decode_job_wait(w_out, pid)
            if key_matcher is not None and w_doc:
                for stream_field in ("stdout", "stderr"):
                    if isinstance(w_doc.get(stream_field), str):
                        wait_key_hit |= key_matcher.matches(w_doc[stream_field].encode("utf-8"))
            w_http, w_ra = _http_and_retry(w_doc)
            if w_http in QUIET_HTTP_CODES:
                # No more provider calls under quiet_stop: the job stays unproven, the claim stays.
                return _quiet_stop(w_http, w_ra, "job_wait_cooldown")
            if w_fail == "provider_timeout":
                return _finish_timeout("writer timed out\n")
            if w_rc is None:
                return _finish_wait_error(
                    w_fail or "job_wait_failed", 4,
                    truncated=(w_fail == "output_overflow"),
                )
            w_state = _classify_job_wait(w_rc, w_doc, job_id)
            if w_state == "denied":
                err_code = "egress_denied" if (isinstance(w_doc, dict) and w_doc.get("egress_denied") is True) else "job_wait_denied"
                return _finish_wait_error(err_code, 2, raw_rc=w_rc, http_status=w_http)
            if w_state == "running":
                if wait_s < total_rem_s and (work_deadline - time.monotonic()) > 0.05:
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
        rem = work_deadline - time.monotonic()
        if rem <= 0:
            return _finish_timeout("budget exhausted before suite\n")
        finish_t = max(1, min(suite_timeout, int(math.ceil(rem))))
        wait_ok = wait_rc == 0
        if config is not None:
            wait_ok = wait_ok and bool(_validate_run_output(w_doc)) and _successful_exec(w_doc)
        allow_suite = "1" if wait_ok and not wait_key_hit else "0"
        finish_cmd = (
            f"exec python3 -I -B -c {shlex.quote(_REMOTE_WRITER_FINISH_PY)} "
            f"{shlex.quote(remote_root)} {shlex.quote(args.suite_cmd)} {allow_suite}"
        )
        if config is not None:
            finish_cmd += " gateway"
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
            _release_claim_if_proven()
            return _emit_run_err(f_fail or "exec_failed", 4, truncated=(f_fail == "output_overflow"), ambiguous=True)
        if f_rc == 2:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            released = _release_claim_if_proven()
            return _emit_run_err(
                "egress_denied" if (isinstance(f_doc, dict) and f_doc.get("egress_denied") is True) else "exec_denied", 2,
                ambiguous=not released,
            )
        if f_rc != 0:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return _emit_run_err("exec_provider_error", 4, raw_rc=f_rc, http_status=f_http, ambiguous=True)
        f_parsed = _validate_run_output(f_doc)
        if f_parsed is None:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return _emit_run_err("malformed_exec_json", 4, ambiguous=True)
        f_st = f_parsed["status"]
        if f_st == "error" or f_parsed.get("ambiguous") is True:
            cd_rc = _cleanup_remote()
            if cd_rc is not None:
                return cd_rc
            _release_claim_if_proven()
            return _emit_run_err("exec_provider_error", 4, http_status=f_http, ambiguous=True)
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
            return _emit_run_err("job_wait_failed", 4, raw_rc=wait_rc, ambiguous=True)
        if config is not None:
            # A gateway run never forwards VM text or patch data to the adapter.
            # Keep end proof independent of both the scan verdict and suite status.
            report = _decode_json_object((f_parsed.get("stdout") or "").encode("utf-8")) or {}
            status_read = status_read or report.get("writer_status_read") is True
            if wait_key_hit:
                disagrees = not wait_ok and report.get("wait_disagrees") is True
                return _emit_run_err("vm_writer_key_hit_rotate_key", 4, ambiguous=disagrees or not _release_claim_if_proven())
            if report.get("wait_disagrees") is True or (not wait_ok and "patch_b64" in report):
                return _emit_run_err("job_wait_failed", 4, raw_rc=wait_rc, ambiguous=True)
            if not _claim_releasable():
                return _emit_run_err("writer_status_unproven", 4, ambiguous=True)
            assert key is not None
            tree, error = _scan_writer_return(args.writer_stage, f_parsed, report, key, deadline, matcher=key_matcher)
            clear_run_claim()
            if not tree:
                return _emit_run_err(error, 4)
            expected_model = getattr(args, "expected_model", None)
            expected_family = getattr(args, "expected_family", None)
            require_identity = expected_model is not None or expected_family is not None
            actual_model, actual_family, id_err = _resolve_report_identity(
                report,
                expected_launch_model=getattr(args, "launch_model", None),
            )
            if require_identity:
                if id_err is not None:
                    return _emit_run_err(id_err, 4)
                ok, verify_err, canon_model, canon_family = verify_vm_writer_identity(
                    expected_model=expected_model,
                    expected_family=expected_family,
                    actual_model=actual_model,
                    actual_family=actual_family,
                )
                if not ok or not canon_model or not canon_family:
                    return _emit_run_err(verify_err or VM_WRITER_IDENTITY_MISMATCH, 4)
                proof: Dict[str, Any] = {
                    "scanned_tree": tree,
                    "actual_model": canon_model,
                    "actual_family": canon_family,
                }
                return _emit_run_result(
                    status="exited",
                    exit_code=0,
                    stdout=json.dumps(proof),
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
                return _emit_run_result(
                    status="exited",
                    exit_code=0,
                    stdout=json.dumps(proof),
                    duration_ms=_elapsed_ms(),
                    actual_model=actual_model,
                    actual_family=actual_family,
                )
            return _emit_run_result(status="exited", exit_code=0, stdout=json.dumps({"scanned_tree": tree}),
                                    duration_ms=_elapsed_ms())
        if f_st != "exited" or f_parsed.get("exit_code") != 0:
            if not _release_claim_if_proven():
                # No exit sentinel was read (e.g. "writer status missing"): the writer may still run.
                return _emit_run_err("writer_status_unproven", 4, raw_rc=wait_rc, ambiguous=True)
            return _emit_run_result(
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
            return _emit_run_err("malformed_patch_output", 4, ambiguous=True)
        # A patch is exported only after the finish wrapper read exit_code 0 from the sentinel.
        status_read = True
        clear_run_claim()
        return _emit_run_result(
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
    finally:
        if key_matcher is not None:
            key_matcher.close()
        if key is not None:
            vm_keyscan._wipe(key)


def _cmd_run(args: argparse.Namespace, provider_cmd: str, conn: sqlite3.Connection, sess_fd: int, sess_path: Path, deadline: float, suite_timeout: int) -> int:
    run_token = secrets.token_hex(16)

    def _check_slot_runnable() -> Tuple[Optional[Tuple[str, str, str]], Optional[int]]:
        cd_state, cd_code = _cooldown_status_in_tx(conn)
        if cd_state == "active":
            return None, _emit_run_err("cooldown_active", 3, http_status=cd_code)
        row = conn.execute("SELECT * FROM slot WHERE id = 1 AND handle = ?", (args.handle,)).fetchone()
        if row is None:
            return None, _emit_run_err("unknown_handle", 2)
        if row["quiet_stop"] == 1:
            return None, _emit_run_err("quiet_stop_active", 3, http_status=row["quiet_stop_http_status"])
        if row["state"] != "leased":
            return None, _emit_run_err("slot_not_leased", 2)
        ids = _valid_slot_ids(row)
        return (ids, None) if ids is not None else (None, _emit_run_err("corrupt_session", 2))

    # 1. Atomically acquire durable run_claim spanning staging, push, exec-json, AND cooldown persistence (Finding 4).
    with _tx(conn, deadline):
        ids, err_rc = _check_slot_runnable()
        if err_rc is not None or ids is None:
            return err_rc if err_rc is not None else 2
        existing_rc = conn.execute("SELECT claim_pid FROM run_claim WHERE id = 1").fetchone()
        if existing_rc is not None:
            if not _is_pid_dead(existing_rc["claim_pid"]):
                return _emit_run_err("run_in_flight", 2)
            return _emit_run_err("prior_run_teardown_blocked", 4, ambiguous=True)
        conn.execute(
            "INSERT INTO run_claim (id, handle, claim_pid, claim_token, started_at_epoch) VALUES (1, ?, ?, ?, ?)",
            (args.handle, os.getpid(), run_token, int(time.time())),
        )
        pid, account, vm_id = ids

    def _clear_run_claim() -> None:
        with _tx(conn, deadline):
            conn.execute("DELETE FROM run_claim WHERE id = 1 AND claim_token = ?", (run_token,))

    def _record_cooldown_and_clear_claim(
        code: int, ra: Optional[int], reason: str, *, emit: bool = True, clear_claim: bool = True,
    ) -> int:
        # Single atomic tx: if persisting cooldown fails and rolls back, run_claim remains as a durable teardown blocker!
        # With clear_claim=False (writer job not proven ended) the claim is kept for the reconcile path.
        with _tx(conn, deadline):
            _persist_cooldown_in_tx(conn, provider=pid, account=account, http_status=code, handle=args.handle, post_create=True, reason=reason, retry_after_s=ra)
            if clear_claim:
                conn.execute("DELETE FROM run_claim WHERE id = 1 AND claim_token = ?", (run_token,))
        rc = 3 if code == 429 else 4
        if emit:
            return _emit_run_err("provider_cooldown_triggered", rc, http_status=code, ambiguous=True)
        return rc

    # 2. Copy-then-validate tarball inside pinned private stage dir, then push via pinned cwd.
    with _validated_staged_tarball(args.tarball, sess_fd, sess_path, deadline) as staged:
        if staged is None:
            _clear_run_claim()
            return _emit_run_err("invalid_tarball", 2)
        push_cwd, staged_name = staged
        remote_tar = f"/tmp/workro-{args.handle}.tar"
        p_rc, p_out, p_fail = _run_provider(
            [provider_cmd, pid, "push", vm_id, staged_name, remote_tar],
            deadline=deadline, cap_s=PUSH_TIMEOUT_CAP_S, cwd=push_cwd,
        )
        p_doc = _decode_json_object(p_out)
        code, ra = _http_and_retry(p_doc)
        if code in QUIET_HTTP_CODES:
            return _record_cooldown_and_clear_claim(code, ra, "push_cooldown")
        if p_rc != 0:
            _clear_run_claim()
            if p_rc == 2:
                return _emit_run_err("egress_denied" if (isinstance(p_doc, dict) and p_doc.get("egress_denied") is True) else "push_denied", 2)
            return _emit_run_err(p_fail or "push_failed", 4, http_status=code, ambiguous=True)

    # 3. Pre-exec recheck while holding run_claim.
    with _tx(conn, deadline):
        _, err_rc = _check_slot_runnable()
        if err_rc is not None:
            conn.execute("DELETE FROM run_claim WHERE id = 1 AND claim_token = ?", (run_token,))
            return err_rc

    # 4. Both writer modes use the same job lifecycle and termination proofs.
    writer_cmd = getattr(args, "writer_cmd", None)
    if getattr(args, "vm_writer", False) or writer_cmd is not None:
        return _run_writer_mode(
            args=args, writer_cmd=writer_cmd, provider_cmd=provider_cmd,
            pid=pid, vm_id=vm_id, remote_tar=remote_tar,
            deadline=deadline, suite_timeout=suite_timeout,
            clear_run_claim=_clear_run_claim,
            record_cooldown_and_clear_claim=_record_cooldown_and_clear_claim,
        )
    suite_cmd = args.suite_cmd if args.suite_cmd is not None else f"exec python3 -c {shlex.quote(_REMOTE_VM_ACCEPT_SUITE)}"
    wrapper = f"exec python3 -c {shlex.quote(_REMOTE_EXTRACT_AND_RUN_PY)} {shlex.quote(remote_tar)} {shlex.quote(suite_cmd)}"
    e_rc, e_out, e_fail = _run_provider(
        [provider_cmd, pid, "exec-json", vm_id, str(suite_timeout), wrapper],
        deadline=deadline, max_stdout_bytes=MAX_OUTPUT_LIMIT,
    )
    e_doc = _decode_json_object(e_out)
    top_http, top_ra = _http_and_retry(e_doc)

    if top_http in QUIET_HTTP_CODES:
        return _record_cooldown_and_clear_claim(top_http, top_ra, "exec_cooldown")

    _clear_run_claim()
    if e_rc is None:
        return _emit_run_err(e_fail or "exec_failed", 4, timed_out=(e_fail == "provider_timeout"), truncated=(e_fail == "output_overflow"), ambiguous=True)
    if e_rc == 2:
        return _emit_run_err("egress_denied" if (isinstance(e_doc, dict) and e_doc.get("egress_denied") is True) else "exec_denied", 2)
    if e_rc == 0:
        parsed = _validate_run_output(e_doc)
        if parsed is None:
            return _emit_run_err("malformed_exec_json", 4, ambiguous=True)
        st = parsed["status"]
        if st == "error" or parsed.get("ambiguous") is True:
            return _emit_run_err("exec_provider_error", 4, http_status=top_http, ambiguous=True)
        return _emit({
            "status": st, "exit_code": parsed.get("exit_code"), "signal": parsed.get("signal"),
            "timed_out": bool(parsed.get("timed_out", st == "timeout")), "oom_killed": bool(parsed.get("oom_killed", False)),
            "truncated": bool(parsed.get("truncated", False)), "invalid_utf8": bool(parsed.get("invalid_utf8", False)),
            "stdout": parsed.get("stdout") or "", "stderr": parsed.get("stderr") or "", "error": parsed.get("error") or "",
            "duration_ms": parsed.get("duration_ms"), "raw_rc": parsed.get("raw_rc"), "http_status": parsed.get("http_status"), "ambiguous": False,
        }, 0)
    return _emit_run_err("exec_provider_error", 4, raw_rc=e_rc, http_status=top_http, ambiguous=True)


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
        # Refuse release while a run claim is live OR left behind as a durable teardown blocker (Finding 4)!
        rc_row = conn.execute("SELECT claim_pid FROM run_claim WHERE id = 1").fetchone()
        if rc_row is not None:
            reason = "run_in_flight" if not _is_pid_dead(rc_row["claim_pid"]) else "run_teardown_blocked"
            return _emit({"ambiguous": True, "handle": args.handle, "reason": reason}, 5)
        row = conn.execute("SELECT * FROM slot WHERE id = 1 AND handle = ?", (args.handle,)).fetchone()
        if row is None:
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "session_missing"}, 5)
        if row["quiet_stop"] == 1:
            p = {"ambiguous": True, "handle": args.handle, "reason": "quiet_stop_active"}
            if type(row["quiet_stop_http_status"]) is int:
                p["http_status"] = row["quiet_stop_http_status"]
            return _emit(p, 4)
        if row["state"] in ("releasing", "reconciling"):
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "teardown_already_claimed"}, 5)
        if row["state"] != "leased":
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "slot_not_leased"}, 5)
        ids = _valid_slot_ids(row)
        if ids is None:
            return _emit({"ambiguous": True, "handle": args.handle, "reason": "corrupt_session"}, 5)
        pid, account, vm_id = ids
        conn.execute("UPDATE slot SET state = 'releasing', claim_pid = ?, claim_token = ?, provider_pgid = NULL WHERE id = 1 AND handle = ? AND state = 'leased'", (os.getpid(), claim_token, args.handle))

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
        if d_rc == 0 and code not in QUIET_HTTP_CODES:
            conn.execute("DELETE FROM slot WHERE id = 1 AND handle = ? AND claim_token = ?", (args.handle, claim_token))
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
        if rc_row is not None:
            reason = "run_in_flight" if not _is_pid_dead(rc_row["claim_pid"]) else "run_teardown_blocked"
            return _emit({"ambiguous": True, "reason": reason}, 5)
        row = conn.execute("SELECT * FROM slot WHERE id = 1").fetchone()
        if row is None:
            return _emit({"status": "reconciled", "deleted": 0, "reason": "no_slot"}, 0)
        st = row["state"]
        if st == "leased":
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
        elif row["provider"] == "instabox" or row["correlation_key_supported"] != 1:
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

    list_args = [provider_cmd, pid, "list", account] + ([] if inspect else [corr_id])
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

    rows = _parse_authoritative_list(l_out)
    if rows is None:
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
        if d_rc != 0 or code in QUIET_HTTP_CODES:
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
        conn.execute("DELETE FROM run_claim WHERE id = 1")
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
    p_run.add_argument("--writer-spec")
    p_run.add_argument("--writer-stage")
    p_run.add_argument("--timeout", required=True)
    for command in (p_acq, p_run):
        command.add_argument("--vm-writer", action="store_true")
        command.add_argument("--task-id")
        command.add_argument("--max-turns")
        command.add_argument("--expected-model")
        command.add_argument("--expected-family")
        command.add_argument("--launch-model")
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
        exp_model = getattr(parsed, "expected_model", None)
        exp_family = getattr(parsed, "expected_family", None)
        launch_model = getattr(parsed, "launch_model", None)
        bad_expected = (
            (not parsed.vm_writer and (exp_model is not None or exp_family is not None or launch_model is not None))
            or any(opt is not None and _has_control_chars(opt) for opt in (exp_model, exp_family, launch_model))
            or (
                launch_model is not None
                and (not launch_model or launch_model != launch_model.strip() or any(ch.isspace() for ch in launch_model))
            )
        )
        if ((parsed.task_id is not None and (len(parsed.task_id) > MAX_VM_TASK_ID_LEN
                or not _SAFE_TASK_ID_RE.fullmatch(parsed.task_id) or getattr(parsed, "task", None) is not None))
                or _parse_int_range(parsed.max_turns, 1, 1, max(VM_WRITER_TURN_BUDGETS.values())) is None
                or bad_writer_cmd
                or bad_expected):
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
        if parsed.vm_writer:
            if (parsed.vm_accept or parsed.writer_cmd is not None or not parsed.max_turns
                    or not parsed.writer_spec or not parsed.writer_stage):
                return None, None, _emit_run_err("invalid_writer_args", 2)
        elif parsed.writer_spec is not None or parsed.writer_stage is not None:
            return None, None, _emit_run_err("invalid_writer_args", 2)
        if not _HANDLE_RE.fullmatch(parsed.handle):
            return None, None, _emit_run_err("invalid_handle", 2)
        suite_t = _parse_int_range(parsed.timeout, -1, MIN_SUITE_TIMEOUT_S, MAX_SUITE_TIMEOUT_S)
        if suite_t is None:
            return None, None, _emit_run_err("invalid_timeout", 2)
        if not parsed.vm_accept and (not parsed.suite_cmd or "\x00" in parsed.suite_cmd):
            return None, None, _emit_run_err("invalid_suite_cmd", 2)
        return float(suite_t) + EXEC_OVERHEAD_S, suite_t, None
    if verb == "release":
        if not _HANDLE_RE.fullmatch(parsed.handle):
            return None, None, _emit({"status": "denied", "reason": "invalid_handle"}, 2)
        del_t = _parse_int_range(parsed.delete_timeout, int(DEFAULT_DELETE_TIMEOUT_S), 1, int(MAX_DELETE_TIMEOUT_S))
        if del_t is None:
            return None, None, _emit({"status": "denied", "reason": "invalid_release_args"}, 2)
        return float(del_t), None, None
    return DEFAULT_DELETE_TIMEOUT_S, None, None


def _writer_inputs_valid(args: argparse.Namespace, cfg: VMWriterConfig) -> bool:
    try:
        key_stat = os.lstat(cfg.key_file)
        for path in (args.writer_spec, args.tarball):
            st = os.lstat(path)
            if (os.path.realpath(path) != path or not stat.S_ISREG(st.st_mode)
                    or os.path.samestat(st, key_stat) or not st.st_size):
                return False
        stage = Path(args.writer_stage)
        if (stage.name != "stage" or not stage.parent.name.startswith("workro-vm-writer-")
                or os.path.realpath(stage) != args.writer_stage or not (stage / ".git").is_dir()):
            return False
        for directory in (stage, stage.parent):
            st = directory.lstat()
            if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
                return False
        return True
    except (ValueError, OSError):
        return False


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

    if getattr(parsed, "vm_writer", False):
        config_dir = os.environ.get("WORKRO_CONFIG_DIR", "")
        if not os.path.isabs(config_dir):
            return err_out("vm_writer_config_invalid")
        exp_model = getattr(parsed, "expected_model", None)
        exp_family = getattr(parsed, "expected_family", None)
        launch_model = getattr(parsed, "launch_model", None)
        require_expected = exp_model is not None or exp_family is not None or launch_model is not None
        try:
            parsed.writer_config = load_vm_writer_config(
                Path(config_dir),
                os.environ.get("PROVIDER_REPO"),
                expected_model=exp_model,
                expected_family=exp_family,
                require_expected=require_expected,
                launch_model=launch_model,
            )
        except ValueError as exc:
            return err_out(str(exc))
        if verb in ("acquire", "run"):
            try:
                key_check = _read_writer_key(parsed.writer_config)
            except ValueError as exc:
                return err_out(str(exc))
            if key_check is None:
                return err_out("vm_writer_key_invalid")
            vm_keyscan._wipe(key_check)
        if verb == "run" and not _writer_inputs_valid(parsed, parsed.writer_config):
            return err_out("invalid_writer_args")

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
                return _cmd_run(parsed, provider_cmd, conn, sess_fd, sess_path, deadline, extra_int or 1)
            if verb == "release":
                return _cmd_release(parsed, provider_cmd, conn, sess_fd, deadline)
            return _cmd_reconcile(provider_cmd, conn, deadline, inspect=parsed.inspect)
        except sqlite3.Error:
            return _emit_run_err("state_db_error", 4, ambiguous=True) if verb == "run" else _emit({"ambiguous": True, "reason": "state_db_error"}, 5)
    finally:
        if conn is not None:
            conn.close()
        os.close(sess_fd)


if __name__ == "__main__":
    sys.exit(main())
