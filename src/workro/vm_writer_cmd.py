"""Pure, stateless helpers for VM writer verify suite commands and base tarballs.

Standalone stdlib-only module (Python 3.9+ compatible) with no ledger,
spec-file, or breaker side effects.
"""

from __future__ import annotations

from collections.abc import Sequence
import gzip
import io
import math
import os
import shlex
import stat
import string
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Dict, List, NamedTuple, Optional, Tuple, Union

PathLikeStr = Union[str, os.PathLike]

DEFAULT_TARBALL_TIMEOUT_S: float = 60.0
MAX_TARBALL_TIMEOUT_S: float = 300.0
WRITER_PROMPT_TAR_MEMBER: str = ".workro-writer-prompt.md"
WRITER_PROMPT_REL_PATH: str = "../prompt.md"
# PAX record that marks the prompt member this module adds. Members built from the committed tree
# never carry it, so a tracked file that happens to share the member name stays in the work tree.
WRITER_PROMPT_PAX_KEY: str = "WORKRO.writer_prompt"
VM_WRITER_DEFAULT_MODEL: str = "codex/gpt-6.3-astra"
VM_WRITER_DEFAULT_EFFORT: str = "high"
VM_WRITER_ALLOWED_MODELS = frozenset({
    "codex/gpt-6.3-astra",
    "codex/gpt-6.2-sol",
})
VM_WRITER_CANONICAL_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
# The writer is launched as exactly this pi argv (cwd: the work tree); only the provider prefix,
# the routed model id, the effort and the prompt file path vary. The instruction argument is fixed.
VM_WRITER_PI_BIN: str = "pi"
VM_WRITER_PI_TOOLS: str = "read,grep,find,ls,edit,write"
VM_WRITER_PI_INSTRUCTION: str = "按文件中的任务书完成，最后一条消息只写一行结果说明"
_PI_PROVIDER_CHARS = frozenset(string.ascii_letters + string.digits + "._-")
_PROMPT_PATH_CHARS = _PI_PROVIDER_CHARS | frozenset("/")

_GZIP_MAGIC = b"\x1f\x8b"
_MAX_SYMLINK_TARGET_BYTES = 65536
_SYS_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
_TREE_MODES: Dict[str, Tuple[str, bytes, int]] = {
    "040000": ("tree", tarfile.DIRTYPE, 0o755),
    "100644": ("blob", tarfile.REGTYPE, 0o644),
    "100664": ("blob", tarfile.REGTYPE, 0o644),
    "100755": ("blob", tarfile.REGTYPE, 0o755),
    "120000": ("blob", tarfile.SYMTYPE, 0o777),
    "160000": ("commit", tarfile.DIRTYPE, 0o755),
}
_HEX_CHARS = frozenset("0123456789abcdef")
_FAIL_FAST_GUARD = (
    '__workro_rc=$?; if [ "$__workro_rc" -ne 0 ]; then exit "$__workro_rc"; fi'
)
_GIT_ISOLATION_ENV: Dict[str, str] = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "LANG": "C",
    "LC_ALL": "C",
}


def resolve_vm_writer_model_effort(
    model: Optional[str] = None,
    effort: Optional[str] = None,
) -> Tuple[str, str]:
    """Validate and canonicalize the VM writer model and thinking effort.

    Only ``codex/gpt-6.3-astra`` (default, effort ``high``) and
    ``codex/gpt-6.2-sol`` are allowed, paired with a canonical effort in
    ``{"low", "medium", "high", "xhigh"}``. The model id must be one of the two
    ids exactly (no aliases, no case folding). Any other model or effort raises
    ``ValueError`` with a machine-readable reason code.
    """
    if model is None:
        resolved_model = VM_WRITER_DEFAULT_MODEL
    elif type(model) is str and model in VM_WRITER_ALLOWED_MODELS:
        resolved_model = model
    else:
        raise ValueError("unsupported_vm_writer_model")

    if effort is None:
        resolved_effort = VM_WRITER_DEFAULT_EFFORT
    elif type(effort) is str and effort in VM_WRITER_CANONICAL_EFFORTS:
        resolved_effort = effort
    else:
        raise ValueError("invalid_vm_writer_effort")

    return resolved_model, resolved_effort


def valid_vm_writer_pi_provider(provider: object) -> bool:
    """The pi provider prefix from operator config: one plain name token, never a path or option."""
    return (
        type(provider) is str
        and 1 <= len(provider) <= 64
        and provider[0].isascii()
        and provider[0].isalnum()
        and all(ch in _PI_PROVIDER_CHARS for ch in provider)
    )


def _valid_prompt_path(path: object) -> bool:
    if type(path) is not str or not path or len(path) > 256 or path.startswith("-"):
        return False
    if not all(ch in _PROMPT_PATH_CHARS for ch in path):
        return False
    segments = path.split("/")
    return all(seg not in ("", ".") for seg in segments) and segments[-1] != ".."


def build_vm_writer_pi_argv(
    provider: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    *,
    prompt_path: str = WRITER_PROMPT_REL_PATH,
) -> List[str]:
    """The exact pi argv the VM writer runs with cwd at the work tree.

    ``provider`` is the name of the model provider in the VM's pi configuration
    (operator data); ``model`` and ``effort`` pass the two-id allowlist. The argv
    carries the prompt file path, never prompt text or key material.
    """
    if not valid_vm_writer_pi_provider(provider):
        raise ValueError("invalid_vm_writer_provider")
    resolved_model, resolved_effort = resolve_vm_writer_model_effort(model, effort)
    if not _valid_prompt_path(prompt_path):
        raise ValueError("invalid_vm_writer_prompt_path")
    return [
        VM_WRITER_PI_BIN, "-p", "--mode", "json",
        "--model", f"{provider}/{resolved_model}",
        "--thinking", resolved_effort,
        "--tools", VM_WRITER_PI_TOOLS,
        "-nc", "-ns", "--no-extensions", "--no-mcp", "--no-session",
        f"@{prompt_path}",
        VM_WRITER_PI_INSTRUCTION,
    ]


def build_vm_writer_pi_cmd(
    provider: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    *,
    prompt_path: str = WRITER_PROMPT_REL_PATH,
) -> str:
    """``build_vm_writer_pi_argv`` as one POSIX shell command line for ``--writer-cmd``."""
    return " ".join(
        shlex.quote(tok)
        for tok in build_vm_writer_pi_argv(provider, model, effort, prompt_path=prompt_path)
    )


def _heredoc_delim(index: int, cmd: str) -> str:
    delim = f"__WORKRO_CMD_{index}__"
    while delim in cmd:
        delim += "_X"
    return delim


def build_vm_writer_suite_cmd(verify_commands: Sequence[str]) -> str:
    """Build one POSIX shell script running ``verify_commands`` in order, fail-fast.

    Each command stands on its own line so a trailing ``#`` shell comment cannot
    swallow later syntax, and the real non-zero exit code of the first failing
    command is preserved.
    """
    if isinstance(verify_commands, (str, bytes, bytearray)) or not isinstance(
        verify_commands, Sequence
    ):
        raise ValueError("verify_commands must be a non-empty sequence of strings")
    if len(verify_commands) == 0:
        raise ValueError("verify_commands must not be empty")

    validated: List[str] = []
    for index, cmd in enumerate(verify_commands):
        if not isinstance(cmd, str):
            raise ValueError(f"verify_commands[{index}] must be a str")
        if "\x00" in cmd:
            raise ValueError(f"verify_commands[{index}] must not contain NUL")
        if "\n" in cmd or "\r" in cmd:
            raise ValueError(f"verify_commands[{index}] must not contain a newline")
        if not cmd.strip():
            raise ValueError(f"verify_commands[{index}] must not be blank")
        validated.append(cmd)

    lines: List[str] = []
    for index, cmd in enumerate(validated):
        delim = _heredoc_delim(index, cmd)
        lines.append("__workro_cmd=''")
        lines.append(f"IFS= read -r __workro_cmd <<'{delim}'")
        lines.append(cmd)
        lines.append(delim)
        lines.append(_FAIL_FAST_GUARD)
        lines.append('/bin/sh -c -- "$__workro_cmd"')
        lines.append(_FAIL_FAST_GUARD)
    return "\n".join(lines) + "\n"


def _coerce_path_str(value: object) -> Optional[str]:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, os.PathLike):
        fspath = os.fspath(value)
        if not isinstance(fspath, str):
            return None
        raw = fspath
    else:
        return None
    if not raw or not raw.strip() or "\x00" in raw:
        return None
    return raw


def _path_segments(raw: str) -> List[str]:
    if os.altsep:
        raw = raw.replace(os.altsep, os.sep)
    return raw.split(os.sep)


def _has_parent_traversal(raw: str) -> bool:
    return ".." in _path_segments(raw)


def _has_disallowed_symlink(raw_dir: str) -> bool:
    """Return True if any component of ``raw_dir`` is a non-system symlink."""
    if os.path.isabs(raw_dir):
        cur = os.sep
    else:
        cwd = os.getcwd()
        if _has_disallowed_symlink(cwd):
            return True
        cur = cwd
    for seg in _path_segments(raw_dir):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return True
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            if cur not in _SYS_SYMLINKS or os.path.realpath(cur) != f"/private{cur}":
                return True
    return False


def _valid_pinned_base(pinned_base: object) -> bool:
    if not isinstance(pinned_base, str):
        return False
    if not pinned_base or pinned_base != pinned_base.strip():
        return False
    if pinned_base.startswith("-"):
        return False
    return not any(
        ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in pinned_base
    )


def _valid_timeout_s(timeout_s: object) -> bool:
    if type(timeout_s) not in (int, float):
        return False
    try:
        value = float(timeout_s)
    except OverflowError:
        return False
    return math.isfinite(value) and 0.0 < value <= MAX_TARBALL_TIMEOUT_S


class _TreeEntry(NamedTuple):
    mode: str
    obj_type: str
    oid: str
    path: str
    tar_type: bytes
    perm: int


def _is_hex_oid(value: str, expected_len: Optional[int] = None) -> bool:
    if expected_len is not None:
        if len(value) != expected_len:
            return False
    elif len(value) not in (40, 64):
        return False
    return all(ch in _HEX_CHARS for ch in value)


def _remaining_timeout(deadline: float) -> Optional[float]:
    rem = deadline - time.monotonic()
    return rem if rem > 0.0 else None


def _git_base_argv(repo_real: str) -> List[str]:
    return [
        "git",
        "--no-replace-objects",
        "--no-pager",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "-c",
        "protocol.allow=never",
        "-C",
        repo_real,
    ]


def _resolve_commit(
    repo_real: str, pinned_base: str, git_env: Dict[str, str], deadline: float
) -> Optional[str]:
    """Resolve ``pinned_base`` to a full commit id, or ``None`` if it is not a commit."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return None
    argv = [
        *_git_base_argv(repo_real),
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        f"{pinned_base}^{{commit}}",
    ]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=rem,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    try:
        commit_id = proc.stdout.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not _is_hex_oid(commit_id):
        return None
    return commit_id


def _read_commit_meta(
    repo_real: str, commit_id: str, git_env: Dict[str, str], deadline: float
) -> Optional[Tuple[str, int]]:
    """Read ``(tree_id, committer_timestamp)`` directly from the raw commit object."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return None
    argv = [*_git_base_argv(repo_real), "cat-file", "commit", commit_id]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=rem,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None

    header_block = proc.stdout.split(b"\n\n", 1)[0]
    tree_id: Optional[str] = None
    commit_mtime: Optional[int] = None
    oid_len = len(commit_id)
    for line in header_block.split(b"\n"):
        if not line or line.startswith(b" "):
            continue
        if line.startswith(b"tree "):
            if tree_id is not None:
                return None
            try:
                candidate = line[5:].decode("ascii")
            except UnicodeDecodeError:
                return None
            if not _is_hex_oid(candidate, oid_len):
                return None
            tree_id = candidate
        elif line.startswith(b"committer "):
            if commit_mtime is not None:
                return None
            parts = line.rsplit(b" ", 2)
            if len(parts) != 3 or not parts[2]:
                return None
            try:
                commit_mtime = int(parts[1].decode("ascii"))
                parts[2].decode("ascii")
            except (UnicodeDecodeError, ValueError):
                return None
    if tree_id is None or commit_mtime is None:
        return None
    return tree_id, commit_mtime


def _list_tree_entries(
    repo_real: str,
    tree_id: str,
    oid_len: int,
    git_env: Dict[str, str],
    deadline: float,
) -> Optional[List[_TreeEntry]]:
    """List exact committed tree entries using ``git ls-tree -r -t -z``."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return None
    argv = [*_git_base_argv(repo_real), "ls-tree", "-r", "-t", "-z", tree_id]
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env,
            shell=False,
            timeout=rem,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if proc.returncode != 0 or not isinstance(proc.stdout, bytes):
        return None
    if not proc.stdout:
        return []
    if not proc.stdout.endswith(b"\x00"):
        return None

    entries: List[_TreeEntry] = []
    seen_paths = set()
    for rec in proc.stdout[:-1].split(b"\x00"):
        if b"\t" not in rec:
            return None
        meta_bytes, raw_path = rec.split(b"\t", 1)
        meta_parts = meta_bytes.split(b" ")
        if len(meta_parts) != 3:
            return None
        try:
            mode = meta_parts[0].decode("ascii")
            obj_type = meta_parts[1].decode("ascii")
            oid = meta_parts[2].decode("ascii")
        except UnicodeDecodeError:
            return None
        spec = _TREE_MODES.get(mode)
        if spec is None or spec[0] != obj_type:
            return None
        if not _is_hex_oid(oid, oid_len):
            return None
        if (
            not raw_path
            or b"\x00" in raw_path
            or raw_path.startswith(b"/")
            or raw_path.endswith(b"/")
        ):
            return None
        if any(seg in (b"", b".", b"..") for seg in raw_path.split(b"/")):
            return None
        path = raw_path.decode("utf-8", "surrogateescape")
        if path in seen_paths:
            return None
        seen_paths.add(path)
        entries.append(
            _TreeEntry(
                mode=mode,
                obj_type=obj_type,
                oid=oid,
                path=path,
                tar_type=spec[1],
                perm=spec[2],
            )
        )
    return entries


def _read_exact(stream: io.BufferedReader, length: int) -> Optional[bytes]:
    if length == 0:
        return b""
    chunks: List[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


class _ExactStreamReader:
    """Bounded reader yielding exactly ``length`` bytes from ``stream``."""

    def __init__(self, stream: io.BufferedReader, length: int) -> None:
        self._stream = stream
        self.remaining = length

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        want = self.remaining if size < 0 or size > self.remaining else size
        data = _read_exact(self._stream, want)
        if data is None:
            return b""
        self.remaining -= len(data)
        return data


def _write_tarball_from_tree(
    repo_real: str,
    entries: List[_TreeEntry],
    commit_mtime: int,
    tmp_path: str,
    git_env: Dict[str, str],
    deadline: float,
    *,
    prompt_bytes: Optional[bytes] = None,
) -> bool:
    """Stream raw git blobs via ``git cat-file --batch`` into a PAX gzip tarball."""
    rem = _remaining_timeout(deadline)
    if rem is None:
        return False
    gzip_mtime = commit_mtime if 0 <= commit_mtime <= 0xFFFFFFFF else 0
    blob_entries = [entry for entry in entries if entry.obj_type == "blob"]

    proc: Optional[subprocess.Popen] = None
    timer: Optional[threading.Timer] = None
    timed_out = threading.Event()
    try:
        with tempfile.TemporaryFile(dir=os.path.dirname(tmp_path)) as oid_fh:
            if blob_entries:
                for entry in blob_entries:
                    oid_fh.write(f"{entry.oid}\n".encode("ascii"))
                oid_fh.flush()
                oid_fh.seek(0)
                proc = subprocess.Popen(
                    [*_git_base_argv(repo_real), "cat-file", "--batch"],
                    stdin=oid_fh,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=git_env,
                    shell=False,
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

            with open(tmp_path, "wb") as raw_fh:
                with gzip.GzipFile(
                    filename="",
                    mode="wb",
                    fileobj=raw_fh,
                    mtime=gzip_mtime,
                ) as gz_fh:
                    with tarfile.open(
                        fileobj=gz_fh,
                        mode="w",
                        format=tarfile.PAX_FORMAT,
                        encoding="utf-8",
                        errors="surrogateescape",
                    ) as tf:
                        for entry in entries:
                            if timed_out.is_set() or _remaining_timeout(deadline) is None:
                                return False
                            ti = tarfile.TarInfo(name=entry.path)
                            ti.type = entry.tar_type
                            ti.mode = entry.perm
                            ti.mtime = commit_mtime
                            ti.uid = 0
                            ti.gid = 0
                            ti.uname = "root"
                            ti.gname = "root"
                            if entry.obj_type != "blob":
                                ti.size = 0
                                tf.addfile(ti)
                                continue

                            assert proc is not None and proc.stdout is not None
                            hdr_line = proc.stdout.readline(256)
                            if not hdr_line.endswith(b"\n"):
                                return False
                            hdr_parts = hdr_line[:-1].split(b" ")
                            if len(hdr_parts) != 3:
                                return False
                            try:
                                got_oid = hdr_parts[0].decode("ascii")
                                got_type = hdr_parts[1]
                                size = int(hdr_parts[2].decode("ascii"))
                            except (UnicodeDecodeError, ValueError):
                                return False
                            if got_oid != entry.oid or got_type != b"blob" or size < 0:
                                return False

                            if entry.tar_type == tarfile.SYMTYPE:
                                if size > _MAX_SYMLINK_TARGET_BYTES:
                                    return False
                                target_bytes = _read_exact(proc.stdout, size)
                                if target_bytes is None or b"\x00" in target_bytes:
                                    return False
                                if _read_exact(proc.stdout, 1) != b"\n":
                                    return False
                                ti.size = 0
                                ti.linkname = target_bytes.decode(
                                    "utf-8", "surrogateescape"
                                )
                                tf.addfile(ti)
                            else:
                                ti.size = size
                                reader = _ExactStreamReader(proc.stdout, size)
                                tf.addfile(ti, reader)
                                if reader.remaining != 0:
                                    return False
                                if _read_exact(proc.stdout, 1) != b"\n":
                                    return False
                        if prompt_bytes is not None:
                            if timed_out.is_set() or _remaining_timeout(deadline) is None:
                                return False
                            pti = tarfile.TarInfo(name=WRITER_PROMPT_TAR_MEMBER)
                            pti.type = tarfile.REGTYPE
                            pti.mode = 0o600
                            pti.mtime = commit_mtime
                            pti.uid = 0
                            pti.gid = 0
                            pti.uname = "root"
                            pti.gname = "root"
                            pti.size = len(prompt_bytes)
                            pti.pax_headers = {WRITER_PROMPT_PAX_KEY: "1"}
                            tf.addfile(pti, io.BytesIO(prompt_bytes))

        if proc is not None:
            assert proc.stdout is not None
            if proc.stdout.read(1) != b"":
                return False
            proc.stdout.close()
            wait_rem = _remaining_timeout(deadline)
            if wait_rem is None:
                return False
            if proc.wait(timeout=wait_rem) != 0 or timed_out.is_set():
                return False
        return True
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError, ValueError):
        return False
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


def build_vm_writer_tarball(
    base_repo: PathLikeStr,
    pinned_base: str,
    dest_tarball: PathLikeStr,
    *,
    timeout_s: float = DEFAULT_TARBALL_TIMEOUT_S,
    prompt_text: Optional[str] = None,
) -> bool:
    """Archive ``pinned_base`` from ``base_repo`` into a gzip tarball at ``dest_tarball``.

    The pin is first resolved with ``git rev-parse --verify`` to a full commit
    id (trees, blobs and tags of non-commits are rejected), then the exact
    committed tree entries and raw blob bytes are read via git plumbing
    (``cat-file`` / ``ls-tree`` with ``--no-replace-objects``) and written to a
    PAX gzip tarball in Python. Repository-local ``tar.*.command`` config and
    attributes (``export-ignore``, ``export-subst``) are never executed or
    applied. Uses ``git`` with an argv list, ``shell=False``, and a bounded
    timeout. Returns ``False`` without raising when inputs are invalid, the
    commit is absent, or ``git`` fails, and never leaves a partial destination
    file on failure.
    """
    if not _valid_timeout_s(timeout_s) or not _valid_pinned_base(pinned_base):
        return False

    prompt_bytes: Optional[bytes] = None
    if prompt_text is not None:
        if type(prompt_text) is not str or not prompt_text.strip() or "\x00" in prompt_text:
            return False
        try:
            prompt_bytes = prompt_text.encode("utf-8")
        except UnicodeEncodeError:
            return False

    repo_raw = _coerce_path_str(base_repo)
    dest_raw = _coerce_path_str(dest_tarball)
    if repo_raw is None or dest_raw is None:
        return False
    if dest_raw.endswith(os.sep) or (os.altsep and dest_raw.endswith(os.altsep)):
        return False
    if _has_parent_traversal(dest_raw):
        return False

    try:
        repo_st = os.stat(repo_raw)
        if not stat.S_ISDIR(repo_st.st_mode):
            return False
        repo_real = os.path.realpath(repo_raw)
        if not os.path.samestat(repo_st, os.stat(repo_real)):
            return False

        dest_parent_raw, dest_name = os.path.split(dest_raw)
        if not dest_name or dest_name in (".", ".."):
            return False
        dest_parent_raw = dest_parent_raw or "."
        if _has_disallowed_symlink(dest_parent_raw):
            return False
        parent_st = os.stat(dest_parent_raw)
        if not stat.S_ISDIR(parent_st.st_mode):
            return False
        dest_parent = os.path.realpath(dest_parent_raw)
        if not os.path.samestat(parent_st, os.stat(dest_parent)):
            return False
        dest_path = os.path.join(dest_parent, dest_name)
        try:
            dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None and not stat.S_ISREG(dest_st.st_mode):
            return False
    except OSError:
        return False

    raw_path = os.environ.get("PATH") or os.defpath
    git_env: Dict[str, str] = {
        "PATH": raw_path if "\x00" not in raw_path else os.defpath,
        **_GIT_ISOLATION_ENV,
    }
    repo_parent = os.path.dirname(repo_real)
    if repo_parent and repo_parent != repo_real:
        git_env["GIT_CEILING_DIRECTORIES"] = repo_parent

    deadline = time.monotonic() + float(timeout_s)
    commit_id = _resolve_commit(repo_real, pinned_base, git_env, deadline)
    if commit_id is None:
        return False
    commit_meta = _read_commit_meta(repo_real, commit_id, git_env, deadline)
    if commit_meta is None:
        return False
    tree_id, commit_mtime = commit_meta
    entries = _list_tree_entries(
        repo_real, tree_id, len(commit_id), git_env, deadline
    )
    if entries is None:
        return False
    if prompt_bytes is not None and any(
        entry.path == WRITER_PROMPT_TAR_MEMBER for entry in entries
    ):
        return False

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".workro-tar-",
            suffix=".tmp",
            dir=dest_parent,
        )
        os.close(fd)
        if not _write_tarball_from_tree(
            repo_real,
            entries,
            commit_mtime,
            tmp_path,
            git_env,
            deadline,
            prompt_bytes=prompt_bytes,
        ):
            return False
        if not os.path.isfile(tmp_path):
            return False
        with open(tmp_path, "rb") as fh:
            if fh.read(2) != _GZIP_MAGIC:
                return False
        if _has_disallowed_symlink(dest_parent_raw):
            return False
        if not os.path.samestat(parent_st, os.stat(dest_parent)):
            return False
        try:
            final_dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            final_dest_st = None
        if final_dest_st is not None and not stat.S_ISREG(final_dest_st.st_mode):
            return False
        os.replace(tmp_path, dest_path)
        tmp_path = None
        return True
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
