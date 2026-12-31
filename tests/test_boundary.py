"""Repository boundary tests for Workro (Node W1-4 / Plan A5).

Stdlib-only checks that pass on an empty src/workro package and continue
enforcing repository hygiene and constraints as modules land:
- No secret shapes (sk-, ghp_, AKIA, PEM private keys, key=value credentials)
- No email addresses
- No private tailnet hostnames
- No absolute macOS home paths outside docs/
- Optional local denylist from WORKRO_CONFIG_DIR/denylist.txt (never committed)
- Stdlib-only imports in src/workro (sys.stdlib_module_names on 3.10+, fixed list on 3.9)
- Every test module discovered by unittest discover -s tests
- No forbidden directories (hooks, plugins, orca-plugins, preview, .claude*)
- Metadata-only pyproject.toml (no deps), .gitignore coverage, and GitHub-hosted/apt-free/fail-on-skip CI
"""

from __future__ import annotations

import ast
import inspect
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import unittest
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from textwrap import dedent

from tests._helpers_readings_boundary import assert_rule_hit, git_ls_files, temp_repo, write_rel

try:
    from tests.synthetic_shapes import tailnet_host
except ModuleNotFoundError:
    from synthetic_shapes import tailnet_host  # type: ignore[no-redef]

REPO_ROOT = Path(__file__).resolve().parent.parent

# Complete cross-platform Python 3.9 standard library top-level module names.
# Used when sys.stdlib_module_names is unavailable (Python 3.9).
PYTHON_39_STDLIB_MODULES: frozenset = frozenset(
    {
        "__future__",
        "_abc",
        "_aix_support",
        "_ast",
        "_asyncio",
        "_bisect",
        "_blake2",
        "_bootlocale",
        "_bootsubprocess",
        "_bz2",
        "_codecs",
        "_codecs_cn",
        "_codecs_hk",
        "_codecs_iso2022",
        "_codecs_jp",
        "_codecs_kr",
        "_codecs_tw",
        "_collections",
        "_collections_abc",
        "_compat_pickle",
        "_compression",
        "_contextvars",
        "_crypt",
        "_csv",
        "_ctypes",
        "_curses",
        "_curses_panel",
        "_datetime",
        "_dbm",
        "_decimal",
        "_elementtree",
        "_functools",
        "_gdbm",
        "_hashlib",
        "_heapq",
        "_imp",
        "_io",
        "_json",
        "_locale",
        "_lsprof",
        "_lzma",
        "_markupbase",
        "_md5",
        "_msi",
        "_multibytecodec",
        "_multiprocessing",
        "_opcode",
        "_operator",
        "_osx_support",
        "_overlapped",
        "_peg_parser",
        "_pickle",
        "_posixshmem",
        "_posixsubprocess",
        "_py_abc",
        "_pydecimal",
        "_pyio",
        "_queue",
        "_random",
        "_scproxy",
        "_sha1",
        "_sha256",
        "_sha3",
        "_sha512",
        "_signal",
        "_sitebuiltins",
        "_socket",
        "_sqlite3",
        "_sre",
        "_ssl",
        "_stat",
        "_statistics",
        "_string",
        "_strptime",
        "_struct",
        "_symtable",
        "_thread",
        "_threading_local",
        "_tkinter",
        "_tracemalloc",
        "_uuid",
        "_warnings",
        "_weakref",
        "_weakrefset",
        "_winapi",
        "_zoneinfo",
        "abc",
        "aifc",
        "antigravity",
        "argparse",
        "array",
        "ast",
        "asynchat",
        "asyncio",
        "asyncore",
        "atexit",
        "audioop",
        "base64",
        "bdb",
        "binascii",
        "binhex",
        "bisect",
        "builtins",
        "bz2",
        "cProfile",
        "calendar",
        "cgi",
        "cgitb",
        "chunk",
        "cmath",
        "cmd",
        "code",
        "codecs",
        "codeop",
        "collections",
        "colorsys",
        "compileall",
        "concurrent",
        "configparser",
        "contextlib",
        "contextvars",
        "copy",
        "copyreg",
        "crypt",
        "csv",
        "ctypes",
        "curses",
        "dataclasses",
        "datetime",
        "dbm",
        "decimal",
        "difflib",
        "dis",
        "distutils",
        "doctest",
        "email",
        "encodings",
        "ensurepip",
        "enum",
        "errno",
        "faulthandler",
        "fcntl",
        "filecmp",
        "fileinput",
        "fnmatch",
        "formatter",
        "fractions",
        "ftplib",
        "functools",
        "gc",
        "genericpath",
        "getopt",
        "getpass",
        "gettext",
        "glob",
        "graphlib",
        "grp",
        "gzip",
        "hashlib",
        "heapq",
        "hmac",
        "html",
        "http",
        "idlelib",
        "imaplib",
        "imghdr",
        "imp",
        "importlib",
        "inspect",
        "io",
        "ipaddress",
        "itertools",
        "json",
        "keyword",
        "lib2to3",
        "linecache",
        "locale",
        "logging",
        "lzma",
        "mailbox",
        "mailcap",
        "marshal",
        "math",
        "mimetypes",
        "mmap",
        "modulefinder",
        "msilib",
        "msvcrt",
        "multiprocessing",
        "netrc",
        "nis",
        "nntplib",
        "nt",
        "ntpath",
        "nturl2path",
        "numbers",
        "opcode",
        "operator",
        "optparse",
        "os",
        "ossaudiodev",
        "parser",
        "pathlib",
        "pdb",
        "pickle",
        "pickletools",
        "pipes",
        "pkgutil",
        "platform",
        "plistlib",
        "poplib",
        "posix",
        "posixpath",
        "pprint",
        "profile",
        "pstats",
        "pty",
        "pwd",
        "py_compile",
        "pyclbr",
        "pydoc",
        "pydoc_data",
        "pyexpat",
        "queue",
        "quopri",
        "random",
        "re",
        "readline",
        "reprlib",
        "resource",
        "rlcompleter",
        "runpy",
        "sched",
        "secrets",
        "select",
        "selectors",
        "shelve",
        "shlex",
        "shutil",
        "signal",
        "site",
        "smtpd",
        "smtplib",
        "sndhdr",
        "socket",
        "socketserver",
        "spwd",
        "sqlite3",
        "sre_compile",
        "sre_constants",
        "sre_parse",
        "ssl",
        "stat",
        "statistics",
        "string",
        "stringprep",
        "struct",
        "subprocess",
        "sunau",
        "symbol",
        "symtable",
        "sys",
        "sysconfig",
        "syslog",
        "tabnanny",
        "tarfile",
        "telnetlib",
        "tempfile",
        "termios",
        "textwrap",
        "this",
        "threading",
        "time",
        "timeit",
        "tkinter",
        "token",
        "tokenize",
        "trace",
        "traceback",
        "tracemalloc",
        "tty",
        "turtle",
        "turtledemo",
        "types",
        "typing",
        "unicodedata",
        "unittest",
        "urllib",
        "uu",
        "uuid",
        "venv",
        "warnings",
        "wave",
        "weakref",
        "webbrowser",
        "winreg",
        "winsound",
        "wsgiref",
        "xdrlib",
        "xml",
        "xmlrpc",
        "zipapp",
        "zipfile",
        "zipimport",
        "zlib",
        "zoneinfo",
    }
)

INTERNAL_PACKAGES: frozenset = frozenset({"workro"})

FORBIDDEN_DIR_NAMES: frozenset = frozenset(
    {
        "hooks",
        "plugins",
        "orca-plugins",
        "preview",
        ".claude",
        ".claude-plugin",
        ".claude-state",
    }
)

WALK_SKIP_DIRS: frozenset = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

# Patterns are assembled from fragments so this test module itself never
# embeds literal forbidden tokens or paths.
_SK_PREFIX = "sk" + "-"
_GH_PREFIXES = "|".join(["gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r"])
_GHPAT_PREFIX = "github_" + "pat_"
_AKIA_PREFIX = "AK" + "IA"
_PRIVATE_KEY_WORDS = "PRIVATE" + " KEY"
_TS_NET_SUFFIX = "ts" + r"\." + "net"
_USERS_PATH_PREFIX = "/Us" + "ers/"

SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    (
        "secret_sk",
        re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(_SK_PREFIX) + r"[A-Za-z0-9_-]{16,}"),
    ),
    (
        "secret_github_token",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:" + _GH_PREFIXES + r")_[A-Za-z0-9]{20,}"
            r"|(?<![A-Za-z0-9_])" + re.escape(_GHPAT_PREFIX) + r"[A-Za-z0-9_]{20,}"
        ),
    ),
    (
        "secret_akia",
        re.compile(r"(?<![A-Za-z0-9])" + _AKIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ),
    (
        "secret_private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*" + _PRIVATE_KEY_WORDS + r"[A-Z0-9 ]*-----"),
    ),
)

_CRED_KEY_RE = (
    r"(?:[A-Za-z0-9_]*_)?"
    r"(?:api[_-]?key|api[_-]?secret|api[_-]?token|secret[_-]?key|"
    r"client[_-]?secret|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|bearer[_-]?token|private[_-]?key|"
    r"aws[_-]?secret[_-]?access[_-]?key|aws[_-]?access[_-]?key[_-]?id|"
    r"github[_-]?token|gh[_-]?token|password|passwd)"
)

CRED_KV_QUOTED_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])["']?(?P<key>""" + _CRED_KEY_RE + r""")["']?"""
    r"""\s*(?:(?<![=!<>])=(?!=)|:)\s*(?P<q>["'])(?P<val>[^"'\r\n]{6,})(?P=q)"""
)

CRED_KV_UNQUOTED_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])(?P<key>""" + _CRED_KEY_RE + r""")"""
    r"""\s*(?<![=!<>])=(?!=)\s*(?P<val>[^\s"'#`$<(\[{][^\s"'#`<>(\[{]{5,})"""
)

_PLACEHOLDER_VALUES: frozenset = frozenset(
    {
        "redacted",
        "placeholder",
        "example",
        "changeme",
        "dummy",
        "none",
        "null",
        "true",
        "false",
        "empty",
        "todo",
        "unknown",
        "string",
        "secret",
    }
)

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9._%+-])"
)

SCP_GIT_REMOTE_RE = re.compile(
    r"^git@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
)

SSH_GIT_URL_RE = re.compile(
    r"^ssh://git@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?::\d+)?/[A-Za-z0-9_.-]+"
)

TAILNET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\."
    + _TS_NET_SUFFIX
    + r"(?![A-Za-z0-9_-])"
)

USERS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(_USERS_PATH_PREFIX))

APT_INSTALL_RE = re.compile(r"(?i)(?:^|[\s;&|])apt(?:-get)?\s+(?:update|install|upgrade)\b")


def get_stdlib_module_names(*, force_py39_list: bool = False) -> frozenset:
    """Return stdlib module names via sys.stdlib_module_names (3.10+) or fixed 3.9 list."""
    if not force_py39_list and hasattr(sys, "stdlib_module_names"):
        return frozenset(sys.stdlib_module_names)
    return PYTHON_39_STDLIB_MODULES


def iter_repo_files(repo_root: Path) -> List[Path]:
    """Return repo-relative paths for tracked and non-ignored files."""
    listed = git_ls_files(repo_root, ("--cached", "--others", "--exclude-standard"))
    if listed is not None:
        return listed

    result: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in WALK_SKIP_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            if name == ".git":
                continue
            full = base / name
            result.append(full.relative_to(repo_root))
    return sorted(result)


def iter_tracked_files(repo_root: Path) -> List[Path]:
    """Return repo-relative paths for git-tracked files (fallback to walk outside git)."""
    if (repo_root / ".git").exists():
        listed = git_ls_files(repo_root, ())
        return [] if listed is None else listed
    return iter_repo_files(repo_root)


def require_non_empty_read_count(files_read: int, *, label: str) -> List[str]:
    """Fail closed if a repository boundary scan actually read zero files."""
    if files_read <= 0:
        return [f"{label}: zero files actually read (fail-closed)"]
    return []


def _read_listed_file(repo_root: Path, rel: Path) -> Tuple[Optional[bytes], Optional[str]]:
    """Read a listed repo file; return (bytes, None) on success or (None, error) on failure."""
    full = repo_root / rel
    try:
        st = os.lstat(full)
    except OSError:
        return None, f"{rel.as_posix()}: listed file is missing or unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, f"{rel.as_posix()}: listed file is a symlink and cannot be scanned safely"
    if not stat.S_ISREG(st.st_mode):
        return None, f"{rel.as_posix()}: listed file is not a regular file"
    try:
        return full.read_bytes(), None
    except OSError:
        return None, f"{rel.as_posix()}: listed file cannot be read"


def load_scannable_files(
    repo_root: Path,
    rel_files: Sequence[Path],
    *,
    label: str,
    skip_docs: bool = False,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> Tuple[List[Tuple[Path, str]], List[str]]:
    """Read every listed repo file; fail on any unreadable/missing file or zero files actually read."""
    violations: List[str] = []
    loaded: List[Tuple[Path, str]] = []
    files_read = 0

    for rel in rel_files:
        if skip_docs and rel.parts and rel.parts[0] == "docs":
            continue
        if file_cache is not None and rel in file_cache:
            cached_text, err = file_cache[rel]
            if err is not None:
                violations.append(err)
                continue
            files_read += 1
            if cached_text is not None:
                loaded.append((rel, cached_text))
            continue
        data, err = _read_listed_file(repo_root, rel)
        if err is not None:
            if file_cache is not None:
                file_cache[rel] = (None, err)
            violations.append(err)
            continue
        assert data is not None
        files_read += 1
        if b"\x00" in data:
            if file_cache is not None:
                file_cache[rel] = (None, None)
            continue
        text = data.decode("utf-8", errors="replace")
        if file_cache is not None:
            file_cache[rel] = (text, None)
        loaded.append((rel, text))

    violations.extend(require_non_empty_read_count(files_read, label=label))
    return loaded, violations


class DenylistError(ValueError):
    """Raised when an existing local denylist path is non-regular, unreadable, or malformed."""


def get_workro_config_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Resolve local external Workro config directory (WORKRO_CONFIG_DIR or ~/.config/workro)."""
    environ = os.environ if env is None else env
    raw = environ.get("WORKRO_CONFIG_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "workro"


def _compile_denylist_entry(entry: str, *, entry_no: int) -> re.Pattern:
    if entry.startswith("re:"):
        try:
            return re.compile(entry[3:])
        except re.error as exc:
            raise DenylistError(f"local denylist entry #{entry_no} has invalid regex") from exc
    escaped = re.escape(entry)
    prefix = r"(?<![A-Za-z0-9])" if entry[0].isalnum() else ""
    suffix = r"(?![A-Za-z0-9])" if entry[-1].isalnum() else ""
    is_short_upper = len(entry) <= 3 and any(ch.isupper() for ch in entry)
    flags = 0 if is_short_upper else re.IGNORECASE
    return re.compile(prefix + escaped + suffix, flags)


def load_denylist_patterns(denylist_path: Path) -> List[re.Pattern]:
    """Load entries from optional local denylist; fail closed if path exists but is non-regular/unreadable."""
    try:
        os.lstat(denylist_path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DenylistError("local denylist path cannot be accessed") from exc

    try:
        st = os.stat(denylist_path)
    except FileNotFoundError as exc:
        raise DenylistError("local denylist path exists as a broken symlink") from exc
    except OSError as exc:
        raise DenylistError("local denylist path cannot be stat'd") from exc

    if not stat.S_ISREG(st.st_mode):
        raise DenylistError("local denylist path exists but is not a regular file")

    try:
        raw_text = denylist_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise DenylistError("local denylist path is not valid UTF-8") from exc
    except OSError as exc:
        raise DenylistError("local denylist path is not readable") from exc

    patterns: List[re.Pattern] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(_compile_denylist_entry(line, entry_no=len(patterns) + 1))
    return patterns


def check_local_denylist(
    repo_root: Path,
    *,
    config_dir: Optional[Path] = None,
    files: Optional[Sequence[Path]] = None,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> List[str]:
    """Fail if zero tracked files are actually read, any tracked file is unreadable, denylist.txt is tracked or invalid, or any entry matches."""
    rel_files = list(files) if files is not None else iter_tracked_files(repo_root)
    loaded, violations = load_scannable_files(
        repo_root, rel_files, label="local_denylist", file_cache=file_cache
    )

    for rel in rel_files:
        if rel.name == "denylist.txt":
            violations.append(f"{rel.as_posix()}: denylist.txt must never be committed")

    cfg_dir = config_dir if config_dir is not None else get_workro_config_dir()
    try:
        patterns = load_denylist_patterns(cfg_dir / "denylist.txt")
    except DenylistError as exc:
        violations.append(str(exc))
        return violations

    if not patterns:
        return violations

    for rel, text in loaded:
        for lineno, line in enumerate(text.splitlines(), start=1):
            for idx, pattern in enumerate(patterns, start=1):
                if pattern.search(line):
                    violations.append(
                        f"{rel.as_posix()}:{lineno}: matched local denylist entry #{idx}"
                    )
    return violations


def read_text_file(path: Path) -> Optional[str]:
    """Read UTF-8 text from a regular non-binary file; return None for binary/symlinks."""
    if path.is_symlink() or not path.is_file():
        return None
    data = path.read_bytes()
    if b"\x00" in data:
        return None
    return data.decode("utf-8", errors="replace")


def _is_placeholder_secret(val: str) -> bool:
    stripped = val.strip()
    lower = stripped.lower()
    if lower in _PLACEHOLDER_VALUES:
        return True
    if stripped.startswith("<") and stripped.endswith(">"):
        return True
    if "${" in stripped or "$(" in stripped or stripped.startswith("$"):
        return True
    if len(set(lower)) == 1 and lower[0] in {"x", "*", ".", "-", "_"}:
        return True
    return False


# Redaction-regex literal in vendored agy-dispatch.sh (not a credential).
_AGY_DISPATCH_SECRET_SCRUB_LINE = (
    '(re.compile(r"x-' + 'access-' + 'token:[^\\s@\\"\'<>]+@", re.I), '
    '"x-' + 'access-' + 'token:" + SECRET_REDACTED + "@"),'
)


def _is_allowed_secret_shape_line(rel: Path, line: str) -> bool:
    return (
        rel.as_posix() == "vendor/legacy/scripts/cloud/agy-dispatch.sh"
        and line.strip() == _AGY_DISPATCH_SECRET_SCRUB_LINE
    )


def check_secret_shapes(
    repo_root: Path,
    *,
    files: Optional[Sequence[Path]] = None,
    enabled_rules: Optional[Set[str]] = None,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> List[str]:
    """Scan repo files for forbidden secret token shapes and key=value credentials."""
    rel_files = list(files) if files is not None else iter_repo_files(repo_root)
    loaded, violations = load_scannable_files(
        repo_root, rel_files, label="secret_shapes", file_cache=file_cache
    )
    active_secret_patterns = [
        (rule_name, pattern)
        for rule_name, pattern in SECRET_PATTERNS
        if enabled_rules is None or rule_name in enabled_rules
    ]
    check_kv = enabled_rules is None or "secret_kv_credential" in enabled_rules
    for rel, text in loaded:
        is_python = rel.suffix == ".py"
        file_secret_patterns = [
            (rule_name, pattern)
            for rule_name, pattern in active_secret_patterns
            if pattern.search(text)
        ]
        file_check_quoted = check_kv and bool(CRED_KV_QUOTED_RE.search(text))
        file_check_unquoted = check_kv and (not is_python) and bool(CRED_KV_UNQUOTED_RE.search(text))
        if not file_secret_patterns and not file_check_quoted and not file_check_unquoted:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule_name, pattern in file_secret_patterns:
                if pattern.search(line):
                    violations.append(f"{rel.as_posix()}:{lineno}: matched {rule_name}")

            if (file_check_quoted or file_check_unquoted) and not _is_allowed_secret_shape_line(rel, line):
                if file_check_quoted:
                    for m in CRED_KV_QUOTED_RE.finditer(line):
                        if not _is_placeholder_secret(m.group("val")):
                            violations.append(
                                f"{rel.as_posix()}:{lineno}: matched secret_kv_credential ({m.group('key')})"
                            )
                if file_check_unquoted:
                    for m in CRED_KV_UNQUOTED_RE.finditer(line):
                        if not _is_placeholder_secret(m.group("val")):
                            violations.append(
                                f"{rel.as_posix()}:{lineno}: matched secret_kv_credential ({m.group('key')})"
                            )
    return violations


def check_email_addresses(
    repo_root: Path,
    *,
    files: Optional[Sequence[Path]] = None,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> List[str]:
    """Scan repo files for email addresses (allowing SCP-style git@host:org/repo remotes)."""
    rel_files = list(files) if files is not None else iter_repo_files(repo_root)
    loaded, violations = load_scannable_files(
        repo_root, rel_files, label="email_addresses", file_cache=file_cache
    )
    for rel, text in loaded:
        if "@" not in text or not EMAIL_RE.search(text):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in EMAIL_RE.finditer(line):
                if SCP_GIT_REMOTE_RE.match(line[m.start() :]):
                    continue
                if m.start() >= 6 and SSH_GIT_URL_RE.match(line[m.start() - 6 :]):
                    continue
                violations.append(f"{rel.as_posix()}:{lineno}: email address detected")
    return violations


def check_tailnet_hostnames(
    repo_root: Path,
    *,
    files: Optional[Sequence[Path]] = None,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> List[str]:
    """Scan repo files for private tailnet hostnames."""
    rel_files = list(files) if files is not None else iter_repo_files(repo_root)
    loaded, violations = load_scannable_files(
        repo_root, rel_files, label="tailnet_hostnames", file_cache=file_cache
    )
    for rel, text in loaded:
        if "." not in text or not TAILNET_RE.search(text):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if TAILNET_RE.search(line):
                violations.append(f"{rel.as_posix()}:{lineno}: tailnet hostname detected")
    return violations


def check_users_paths(
    repo_root: Path,
    *,
    files: Optional[Sequence[Path]] = None,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> List[str]:
    """Scan repo files outside docs/ for absolute macOS home paths."""
    rel_files = list(files) if files is not None else iter_repo_files(repo_root)
    loaded, violations = load_scannable_files(
        repo_root, rel_files, label="users_paths", skip_docs=True, file_cache=file_cache
    )
    for rel, text in loaded:
        if _USERS_PATH_PREFIX not in text:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if USERS_PATH_RE.search(line):
                violations.append(f"{rel.as_posix()}:{lineno}: absolute user home path outside docs/")
    return violations


def check_forbidden_dirs(
    repo_root: Path,
    *,
    files: Optional[Sequence[Path]] = None,
    file_cache: Optional[Dict[Path, Tuple[Optional[str], Optional[str]]]] = None,
) -> List[str]:
    """Ensure no files exist under forbidden directories (hooks, plugins, preview, .claude*)."""
    rel_files = list(files) if files is not None else iter_repo_files(repo_root)
    _, violations = load_scannable_files(
        repo_root, rel_files, label="forbidden_dirs", file_cache=file_cache
    )
    for rel in rel_files:
        bad_parts = [part for part in rel.parts[:-1] if part in FORBIDDEN_DIR_NAMES]
        if bad_parts:
            violations.append(f"{rel.as_posix()}: forbidden directory {bad_parts[0]!r}")
    return violations


def _extract_dynamic_import_target(node: ast.Call) -> Optional[str]:
    func = node.func
    is_dunder_import = isinstance(func, ast.Name) and func.id == "__import__"
    is_import_module = (
        (isinstance(func, ast.Attribute) and func.attr == "import_module")
        or (isinstance(func, ast.Name) and func.id == "import_module")
    )
    if not (is_dunder_import or is_import_module):
        return None
    if not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def check_stdlib_only_imports(
    repo_root: Path,
    *,
    stdlib_modules: Optional[frozenset] = None,
) -> List[str]:
    """Verify every Python file under src/workro imports only stdlib or internal workro modules."""
    pkg_dir = repo_root / "src" / "workro"
    if not pkg_dir.exists():
        return []

    allowed = (stdlib_modules if stdlib_modules is not None else get_stdlib_module_names()) | INTERNAL_PACKAGES
    violations: List[str] = []

    for py_file in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(repo_root).as_posix()
        rel_inside_pkg = py_file.relative_to(pkg_dir)
        max_relative_level = len(rel_inside_pkg.parts)
        source = read_text_file(py_file)
        if source is None:
            violations.append(f"{rel}: python file is unreadable, binary, or non-regular")
            continue
        try:
            tree = ast.parse(source, filename=rel)
        except SyntaxError as exc:
            violations.append(f"{rel}:{exc.lineno}: SyntaxError: {exc.msg}")
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in allowed:
                        violations.append(f"{rel}:{node.lineno}: non-stdlib import {top!r}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    if node.level > max_relative_level:
                        violations.append(
                            f"{rel}:{node.lineno}: relative import escapes workro package (level={node.level})"
                        )
                    continue
                if node.module:
                    top = node.module.split(".", 1)[0]
                    if top not in allowed:
                        violations.append(f"{rel}:{node.lineno}: non-stdlib import {top!r}")
            elif isinstance(node, ast.Call):
                target = _extract_dynamic_import_target(node)
                if target and not target.startswith("."):
                    top = target.split(".", 1)[0]
                    if top not in allowed:
                        violations.append(f"{rel}:{node.lineno}: non-stdlib dynamic import {top!r}")
    return violations


def _file_defines_unittest_cases(path: Path, *, include_test_functions: bool) -> bool:
    source = read_text_file(path)
    if source is None:
        return False
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return True
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            is_testcase = any(
                (isinstance(base, ast.Name) and base.id == "TestCase")
                or (isinstance(base, ast.Attribute) and base.attr == "TestCase")
                for base in node.bases
            )
            if is_testcase:
                has_test_method = any(
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name.startswith("test_")
                    for item in node.body
                )
                if has_test_method:
                    return True
        if include_test_functions and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                return True
    return False


def _is_candidate_test_file(repo_root: Path, rel: Path) -> bool:
    if rel.suffix != ".py" or rel.name == "__init__.py":
        return False
    stem_lower = rel.stem.lower()
    in_tests_dir = bool(rel.parts) and rel.parts[0] == "tests"
    if in_tests_dir:
        if "test" in stem_lower:
            return True
        return _file_defines_unittest_cases(repo_root / rel, include_test_functions=True)
    if stem_lower == "test" or stem_lower == "tests" or stem_lower.startswith("test_") or stem_lower.endswith("_test"):
        return True
    return _file_defines_unittest_cases(repo_root / rel, include_test_functions=False)


def _iter_suite_tests(suite: unittest.TestSuite) -> Iterable[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_suite_tests(item)
        else:
            yield item


def check_test_discovery(repo_root: Path, *, files: Optional[Sequence[Path]] = None) -> List[str]:
    """Verify every test file in the repo is discovered by unittest discover -s tests."""
    rel_files = list(files) if files is not None else iter_repo_files(repo_root)
    candidate_files: Set[Path] = {
        (repo_root / rel).resolve()
        for rel in rel_files
        if _is_candidate_test_file(repo_root, rel)
    }

    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return ["tests/ directory does not exist"]

    violations: List[str] = []
    discovered_files: Set[Path] = set()

    is_temp_repo = repo_root.resolve() != REPO_ROOT.resolve()
    old_sys_path = list(sys.path)
    old_modules = set(sys.modules.keys())
    src_dir = str((repo_root / "src").resolve())
    try:
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)
        loader = unittest.TestLoader()
        suite = loader.discover(start_dir=str(tests_dir.resolve()), pattern="test*.py")
        for case in _iter_suite_tests(suite):
            cls = type(case)
            if cls.__name__ == "_FailedTest":
                violations.append(f"unittest discovery failed to load: {case.id()}")
                continue
            src_file = inspect.getsourcefile(cls)
            if src_file:
                discovered_files.add(Path(src_file).resolve())
    finally:
        sys.path[:] = old_sys_path
        if is_temp_repo:
            for mod_name in list(sys.modules.keys()):
                if mod_name not in old_modules:
                    del sys.modules[mod_name]

    if not discovered_files:
        violations.append("no test modules discovered under tests/")

    for missing in sorted(candidate_files - discovered_files):
        try:
            rel_str = missing.relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            rel_str = str(missing)
        violations.append(f"{rel_str}: test file not discovered by unittest discover -s tests")

    return violations


_SETUPTOOLS_REQ_RE = re.compile(r"^setuptools(?:[<>=!~]=?\d+(?:\.\d+)*(?:,\s*[<>=!~]=?\d+(?:\.\d+)*)*)?$")


def check_pyproject_no_deps(repo_root: Path) -> List[str]:
    """Verify pyproject.toml exists, has basic Workro metadata, declares zero runtime deps, and allows only setuptools PEP 517 build-system."""
    path = repo_root / "pyproject.toml"
    if not path.is_file():
        return ["pyproject.toml is missing"]
    text = path.read_text(encoding="utf-8")
    violations: List[str] = []

    if sys.version_info >= (3, 11):
        import tomllib

        try:
            data = tomllib.loads(text)
        except Exception as exc:
            return [f"pyproject.toml invalid TOML: {exc}"]
        project = data.get("project")
        if not isinstance(project, dict):
            return ["pyproject.toml missing [project] table"]
        if project.get("name") != "workro":
            violations.append(f"pyproject.toml project.name must be 'workro', got {project.get('name')!r}")
        if ">=3.9" not in str(project.get("requires-python", "")):
            violations.append("pyproject.toml project.requires-python must require >=3.9")
        deps = project.get("dependencies", [])
        if deps:
            violations.append(f"pyproject.toml must declare no dependencies, got {deps!r}")
        if project.get("optional-dependencies"):
            violations.append("pyproject.toml must not declare optional-dependencies")
        build_sys = data.get("build-system")
        if build_sys is not None:
            if not isinstance(build_sys, dict):
                violations.append("pyproject.toml [build-system] must be a table")
            else:
                backend = build_sys.get("build-backend")
                if backend != "setuptools.build_meta":
                    violations.append(
                        f"pyproject.toml build-system.build-backend must be 'setuptools.build_meta', got {backend!r}"
                    )
                reqs = build_sys.get("requires")
                if (
                    not isinstance(reqs, list)
                    or not reqs
                    or any(not isinstance(req, str) or not _SETUPTOOLS_REQ_RE.match(req.strip()) for req in reqs)
                ):
                    violations.append(
                        f"pyproject.toml build-system.requires must contain only setuptools, got {reqs!r}"
                    )
        return violations

    # Python 3.9/3.10 stdlib-only lightweight TOML verification
    if not re.search(r"(?m)^\s*\[project\]\s*$", text):
        violations.append("pyproject.toml missing [project] table")
    if not re.search(r'(?m)^\s*name\s*=\s*"workro"\s*$', text):
        violations.append("pyproject.toml project.name must be 'workro'")
    if not re.search(r'(?m)^\s*requires-python\s*=\s*">=3\.9[^"]*"\s*$', text):
        violations.append("pyproject.toml project.requires-python must require >=3.9")
    if re.search(r"(?m)^\s*\[project\.optional-dependencies\]", text):
        violations.append("pyproject.toml must not declare optional-dependencies")
    build_sys_match = re.search(r"(?ms)^\s*\[build-system\]\s*\n(.*?)(?=^\s*\[|\Z)", text)
    if build_sys_match:
        block = build_sys_match.group(1)
        if not re.search(r'(?m)^\s*build-backend\s*=\s*"setuptools\.build_meta"\s*$', block):
            violations.append("pyproject.toml build-system.build-backend must be 'setuptools.build_meta'")
        req_match = re.search(r"(?ms)^\s*requires\s*=\s*\[(.*?)\]", block)
        raw_reqs = [item.strip().strip('"').strip("'") for item in req_match.group(1).split(",") if item.strip()] if req_match else []
        if not raw_reqs or any(not _SETUPTOOLS_REQ_RE.match(req) for req in raw_reqs):
            violations.append(f"pyproject.toml build-system.requires must contain only setuptools, got {raw_reqs!r}")
    deps_match = re.search(r"(?ms)^\s*dependencies\s*=\s*\[(.*?)\]", text)
    if deps_match and deps_match.group(1).strip():
        violations.append("pyproject.toml dependencies must be empty")
    return violations


def check_gitignore_rules(repo_root: Path) -> List[str]:
    """Verify .gitignore covers preview/, state directories, and __pycache__/."""
    path = repo_root / ".gitignore"
    if not path.is_file():
        return [".gitignore is missing"]
    lines = {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    violations: List[str] = []
    if not ({"preview/", "preview"} & lines):
        violations.append(".gitignore must ignore preview/")
    if not ({"__pycache__/", "__pycache__"} & lines):
        violations.append(".gitignore must ignore __pycache__/")
    state_entries = {"state/", ".state/", ".workro-state/", ".claude-state/", ".workro/"}
    if not (state_entries & lines):
        violations.append(".gitignore must ignore state directories")
    if "denylist.txt" not in lines:
        violations.append(".gitignore must ignore denylist.txt")
    return violations


_YAML_KV_RE = re.compile(
    r"""^(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_.-]+))\s*:(?:\s+(.*)|\s*)$"""
)
_YAML_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*[+-]?$")
_PY39_VERSION_RE = re.compile(r"^3\.9(?:\.[0-9xX*]+)?$")


def _strip_yaml_comment(line: str) -> str:
    """Strip a YAML comment outside single/double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                return line[:idx]
    return line


def _split_yaml_key_value(text: str) -> Optional[Tuple[str, str]]:
    m = _YAML_KV_RE.match(text)
    if m is None:
        return None
    key = m.group(1) if m.group(1) is not None else (m.group(2) if m.group(2) is not None else m.group(3))
    val = (m.group(4) or "").strip()
    return key, val


def _strip_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    return val


def _is_macos_runner(value: str) -> bool:
    norm = _strip_yaml_scalar(value).lower()
    return norm == "macos" or norm.startswith("macos-")


def _is_python_39(value: str) -> bool:
    norm = _strip_yaml_scalar(value)
    return bool(_PY39_VERSION_RE.match(norm))


def _is_seq_dash(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _prepare_yaml_lines(text: str) -> List[Tuple[int, str]]:
    """Return (indent, stripped_line) pairs, stripping YAML comments and block scalar bodies."""
    result: List[Tuple[int, str]] = []
    block_scalar_indent: Optional[int] = None
    for raw_line in text.splitlines():
        if block_scalar_indent is not None:
            if not raw_line.strip():
                continue
            raw_indent = len(raw_line) - len(raw_line.lstrip(" "))
            if raw_indent > block_scalar_indent:
                continue
            block_scalar_indent = None

        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")
        result.append((indent, stripped))

        kv_part = stripped[2:].lstrip(" ") if stripped.startswith("- ") else stripped
        kv = _split_yaml_key_value(kv_part)
        if kv is not None and _YAML_BLOCK_SCALAR_RE.match(kv[1].strip()):
            block_scalar_indent = indent
    return result


def _flow_depth_delta(fragment: str, state: List[bool]) -> int:
    delta = 0
    for ch in fragment:
        if state[1]:
            if state[2]:
                state[2] = False
            elif ch == "\\":
                state[2] = True
            elif ch == '"':
                state[1] = False
        elif state[0]:
            if ch == "'":
                state[0] = False
        else:
            if ch == '"':
                state[1] = True
            elif ch == "'":
                state[0] = True
            elif ch in "[{":
                delta += 1
            elif ch in "]}":
                delta -= 1
    return delta


def _collect_balanced_flow(
    lines: Sequence[Tuple[int, str]], idx: int, initial: str
) -> Tuple[str, int]:
    parts = [initial]
    state = [False, False, False]
    depth = _flow_depth_delta(initial, state)
    while depth > 0 and idx + 1 < len(lines):
        idx += 1
        frag = lines[idx][1]
        parts.append(frag)
        depth += _flow_depth_delta(frag, state)
    return " ".join(parts), idx


def _split_yaml_flow(content: str) -> List[str]:
    items: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in content:
        if in_double:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
                buf.append(ch)
            elif ch == "'":
                in_single = True
                buf.append(ch)
            elif ch in "[{":
                depth += 1
                buf.append(ch)
            elif ch in "]}":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                part = "".join(buf).strip()
                if part:
                    items.append(part)
                buf = []
            else:
                buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_yaml_flow_list(raw: str) -> List[str]:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return [_strip_yaml_scalar(item) for item in _split_yaml_flow(text)]


def _parse_yaml_flow_mapping(raw: str) -> Dict[str, List[str]]:
    text = raw.strip()
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    mapping: Dict[str, List[str]] = {}
    for pair in _split_yaml_flow(text):
        in_single = False
        in_double = False
        escaped = False
        colon_idx = -1
        for i, ch in enumerate(pair):
            if in_double:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_double = False
            elif in_single:
                if ch == "'":
                    in_single = False
            else:
                if ch == '"':
                    in_double = True
                elif ch == "'":
                    in_single = True
                elif ch == ":":
                    colon_idx = i
                    break
        if colon_idx < 0:
            continue
        key = _strip_yaml_scalar(pair[:colon_idx])
        val = pair[colon_idx + 1 :].strip()
        if not key:
            continue
        if val.startswith("[") and val.endswith("]"):
            mapping[key] = _parse_yaml_flow_list(val)
        elif val:
            mapping[key] = [_strip_yaml_scalar(val)]
        else:
            mapping[key] = []
    return mapping


def _read_yaml_value_at(
    lines: Sequence[Tuple[int, str]], idx: int, key_indent: int, val: str
) -> Tuple[List[str], int]:
    """Read a scalar, flow list, or block list for a mapping key; return (values, last_consumed_idx)."""
    if val.startswith("["):
        flow_text, end_idx = _collect_balanced_flow(lines, idx, val)
        return _parse_yaml_flow_list(flow_text), end_idx
    if val.startswith("{"):
        _, end_idx = _collect_balanced_flow(lines, idx, val)
        return [], end_idx
    if val:
        return [_strip_yaml_scalar(val)], idx

    j = idx + 1
    if j >= len(lines):
        return [], idx
    next_indent, next_text = lines[j]
    if next_indent > key_indent or (next_indent == key_indent and _is_seq_dash(next_text)):
        if _is_seq_dash(next_text):
            seq_indent = next_indent
            vals: List[str] = []
            while j < len(lines):
                v_indent, v_text = lines[j]
                if v_indent < seq_indent or (v_indent == seq_indent and not _is_seq_dash(v_text)):
                    break
                if v_indent == seq_indent and _is_seq_dash(v_text):
                    item = v_text[1:].lstrip(" ")
                    if item:
                        vals.append(_strip_yaml_scalar(item))
                j += 1
            return vals, j - 1
        while j < len(lines) and lines[j][0] > key_indent:
            j += 1
        return [], j - 1
    return [], idx


def _parse_yaml_mapping_sequence(
    seq_lines: Sequence[Tuple[int, str]],
) -> List[Dict[str, List[str]]]:
    """Parse a YAML sequence of mappings (block or flow items) into dicts of key -> values."""
    entries: List[Dict[str, List[str]]] = []
    if not seq_lines:
        return entries

    dash_indent = seq_lines[0][0]
    i = 0
    while i < len(seq_lines):
        indent, text = seq_lines[i]
        if indent != dash_indent or not _is_seq_dash(text):
            i += 1
            continue

        entry: Dict[str, List[str]] = {}
        item_key_indent: Optional[int] = None
        rest = text[1:].lstrip(" ")
        if rest:
            if rest.startswith("{"):
                flow_text, i = _collect_balanced_flow(seq_lines, i, rest)
                entries.append(_parse_yaml_flow_mapping(flow_text))
                i += 1
                continue
            item_key_indent = indent + (len(text) - len(rest))
            kv = _split_yaml_key_value(rest)
            if kv is not None:
                key, val = kv
                vals, i = _read_yaml_value_at(seq_lines, i, item_key_indent, val)
                entry[key] = vals
        i += 1

        while i < len(seq_lines):
            sub_indent, sub_text = seq_lines[i]
            if sub_indent <= dash_indent:
                break
            if item_key_indent is None:
                if sub_text.startswith("{"):
                    flow_text, i = _collect_balanced_flow(seq_lines, i, sub_text)
                    entry.update(_parse_yaml_flow_mapping(flow_text))
                    i += 1
                    continue
                item_key_indent = sub_indent
            if sub_indent == item_key_indent:
                kv = _split_yaml_key_value(sub_text)
                if kv is not None:
                    key, val = kv
                    vals, i = _read_yaml_value_at(seq_lines, i, item_key_indent, val)
                    entry[key] = vals
            i += 1
        entries.append(entry)
    return entries


def _parse_matrix_block(
    lines: Sequence[Tuple[int, str]], start_idx: int, header_val: str
) -> Tuple[Dict[str, List[str]], List[Dict[str, List[str]]], int]:
    """Parse a workflow strategy.matrix block into (base_lists, include_entries, last_consumed_idx)."""
    if header_val.startswith("{"):
        flow_text, end_idx = _collect_balanced_flow(lines, start_idx, header_val)
        data = _parse_yaml_flow_mapping(flow_text)
        includes = [
            _parse_yaml_flow_mapping(item)
            for item in data.pop("include", [])
            if item.strip().startswith("{")
        ]
        data.pop("exclude", None)
        return data, includes, end_idx

    matrix_indent = lines[start_idx][0]
    j = start_idx + 1
    while j < len(lines) and lines[j][0] > matrix_indent:
        j += 1
    block = lines[start_idx + 1 : j]
    end_idx = j - 1
    if not block:
        return {}, [], end_idx

    child_indent = block[0][0]
    base: Dict[str, List[str]] = {}
    includes: List[Dict[str, List[str]]] = []
    k = 0
    while k < len(block):
        c_indent, c_text = block[k]
        if c_indent != child_indent:
            k += 1
            continue
        ckv = _split_yaml_key_value(c_text)
        if ckv is None:
            k += 1
            continue
        ckey, cval = ckv
        if ckey == "include":
            if cval.startswith("["):
                flow_text, k = _collect_balanced_flow(block, k, cval)
                inner = flow_text.strip()
                if inner.startswith("[") and inner.endswith("]"):
                    inner = inner[1:-1]
                for item in _split_yaml_flow(inner):
                    if item.strip().startswith("{"):
                        includes.append(_parse_yaml_flow_mapping(item))
                k += 1
            elif not cval:
                m = k + 1
                while m < len(block) and (
                    block[m][0] > child_indent
                    or (block[m][0] == child_indent and _is_seq_dash(block[m][1]))
                ):
                    m += 1
                includes.extend(_parse_yaml_mapping_sequence(block[k + 1 : m]))
                k = m
            else:
                k += 1
        elif ckey == "exclude":
            if cval.startswith("[") or cval.startswith("{"):
                _, k = _collect_balanced_flow(block, k, cval)
                k += 1
            elif not cval:
                m = k + 1
                while m < len(block) and (
                    block[m][0] > child_indent
                    or (block[m][0] == child_indent and _is_seq_dash(block[m][1]))
                ):
                    m += 1
                k = m
            else:
                k += 1
        else:
            vals, last_k = _read_yaml_value_at(block, k, child_indent, cval)
            base[ckey] = vals
            k = last_k + 1
    return base, includes, end_idx


def _mapping_has_macos_py39(mapping: Mapping[str, Sequence[str]]) -> bool:
    runners = mapping.get("os", ())
    py_versions = mapping.get("python-version", ())
    return any(_is_macos_runner(r) for r in runners) and any(_is_python_39(v) for v in py_versions)


def _has_macos_py39_matrix(text: str) -> bool:
    """Return True if any base matrix list or include entry combines a macOS runner with Python 3.9."""
    lines = _prepare_yaml_lines(text)
    i = 0
    while i < len(lines):
        indent, stripped = lines[i]
        kv = _split_yaml_key_value(stripped)
        if kv is not None and kv[0] == "matrix":
            base, includes, end_idx = _parse_matrix_block(lines, i, kv[1])
            if _mapping_has_macos_py39(base):
                return True
            if any(_mapping_has_macos_py39(entry) for entry in includes):
                return True
            i = end_idx + 1
            continue
        if kv is not None and kv[0] == "exclude":
            if kv[1].startswith("[") or kv[1].startswith("{"):
                _, end_idx = _collect_balanced_flow(lines, i, kv[1])
                i = end_idx + 1
            elif not kv[1]:
                j = i + 1
                while j < len(lines) and (
                    lines[j][0] > indent or (lines[j][0] == indent and _is_seq_dash(lines[j][1]))
                ):
                    j += 1
                i = j
            else:
                i += 1
            continue
        if _is_seq_dash(stripped):
            j = i + 1
            while j < len(lines) and lines[j][0] > indent:
                j += 1
            for entry in _parse_yaml_mapping_sequence(lines[i:j]):
                if _mapping_has_macos_py39(entry):
                    return True
            i = j
            continue
        i += 1
    return False


UBUNTU_PR_ALWAYS_ON_TARGETS: Tuple[str, ...] = (
    "tests/test_deploy_gate.py",
    "tests/test_boundary.py",
    "tests/test_gates.py",
    "tests/test_vendor_legacy_smoke.py::VendorLegacySmokeTests::test_d_manifest_matches_vendored_files_bijection",
    "tests/test_policy.py",
    "tests/test_accept_policy.py",
    "tests/test_route.py",
    "tests/test_route_lanes_invalid.py",
    "tests/test_lane_caps.py",
    "tests/test_readme_paths.py",
    "tests/test_docs_cli.py",
    "tests/test_cli.py",
)


def _extract_workflow_job(workflow_text: str, job_id: str) -> str:
    marker = f"\n  {job_id}:\n"
    if marker not in workflow_text:
        return ""
    after = workflow_text.split(marker, 1)[1]
    lines: List[str] = []
    for line in after.splitlines():
        if line and not line.startswith("    ") and not line.startswith("#"):
            break
        lines.append(line)
    return "\n".join(lines)


def _check_ci_ubuntu_fanout(workflow_text: str) -> List[str]:
    """Pin the Ubuntu plan/part/join fan-out path in ci.yml."""
    code_text = "\n".join(
        line for line in workflow_text.splitlines() if not line.lstrip().startswith("#")
    )
    violations: List[str] = []

    plan_py39 = _extract_workflow_job(code_text, "plan-py39")
    plan_py312 = _extract_workflow_job(code_text, "plan-py312")
    part_py39 = _extract_workflow_job(code_text, "part-py39")
    part_py312 = _extract_workflow_job(code_text, "part-py312")
    test_py39 = _extract_workflow_job(code_text, "test-py39")
    test_py312 = _extract_workflow_job(code_text, "test-py312")

    for job_id, body in (
        ("plan-py39", plan_py39),
        ("plan-py312", plan_py312),
        ("part-py39", part_py39),
        ("part-py312", part_py312),
        ("test-py39", test_py39),
        ("test-py312", test_py312),
    ):
        if not body:
            violations.append(f"ci.yml missing Ubuntu fan-out job: {job_id}")

    if violations:
        return violations

    for stage, first, second in (
        ("plan", plan_py39, plan_py312),
        ("part", part_py39, part_py312),
        ("join", test_py39, test_py312),
    ):
        if f"steps: &ubuntu-{stage}-steps" not in first or f"steps: *ubuntu-{stage}-steps" not in second:
            violations.append(f"ci.yml both Ubuntu {stage} jobs must use the same steps")

    ubuntu_plan_steps = re.sub(r"\\\n\s*", "", plan_py39)
    selector = "python scripts/ci/select_pr_tests.py --runner-os Linux"
    if ubuntu_plan_steps.count(selector) != 1:
        violations.append("ci.yml Ubuntu plan job must call select_pr_tests.py --runner-os Linux")
    command = ubuntu_plan_steps.partition(selector)[2].partition("\n")[0]
    missing_always_on = [t for t in UBUNTU_PR_ALWAYS_ON_TARGETS if t not in command.split()]
    if missing_always_on:
        violations.append(
            "ci.yml Ubuntu plan job missing always-on targets: " + ", ".join(missing_always_on)
        )
    if ubuntu_plan_steps.count('python scripts/ci/changed_paths.py --runner-os Linux >> "$selection"') != 1:
        violations.append("ci.yml Ubuntu plan job must call changed_paths.py --runner-os Linux")
    for token in (
        "WORKRO_GATE_MODE: plan",
        'WORKRO_GATE_CHECKOUT: "1"',
        'WORKRO_GATE_SELECTION="$selection" WORKRO_GATE_PART_COUNT="$part_count" bash scripts/ci/merge_gate.sh',
        'WORKRO_GATE_DOCS_ONLY=1 WORKRO_GATE_PART_COUNT="$part_count" bash scripts/ci/merge_gate.sh',
        'WORKRO_GATE_MODE=indexes WORKRO_GATE_PART_COUNT="$part_count" bash scripts/ci/merge_gate.sh',
        'part_count=5\n            WORKRO_GATE_PART_COUNT="$part_count" bash scripts/ci/merge_gate.sh',
    ):
        if token not in ubuntu_plan_steps:
            violations.append(f"ci.yml Ubuntu plan job missing: {token}")

    for token in (
        "WORKRO_GATE_MODE: part",
        'WORKRO_GATE_CHECKOUT: "1"',
        "bash scripts/ci/merge_gate.sh",
        "fail-fast: false",
    ):
        if token not in part_py39:
            violations.append(f"ci.yml Ubuntu part job missing: {token}")
    if "fail-fast: false" not in part_py312:
        violations.append("ci.yml Ubuntu part-py312 job missing: fail-fast: false")

    for token in (
        "needs: [plan, plan-py39, part-py39]",
        "name: test (ubuntu-latest, py3.9)",
        "if: always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)",
        "WORKRO_GATE_MODE: join",
        'WORKRO_GATE_CHECKOUT: "1"',
        "bash scripts/ci/merge_gate.sh",
    ):
        if token not in test_py39:
            violations.append(f"ci.yml Ubuntu test-py39 job missing: {token}")
    for token in (
        "needs: [plan, plan-py312, part-py312]",
        "name: test (ubuntu-latest, py3.12)",
        "if: always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)",
    ):
        if token not in test_py312:
            violations.append(f"ci.yml Ubuntu test-py312 job missing: {token}")

    if "merge-gate-record" in code_text:
        violations.append("ci.yml must not upload or reference merge-gate-record")

    for label, block in (
        ("plan-py39", plan_py39),
        ("plan-py312", plan_py312),
        ("part-py39", part_py39),
        ("part-py312", part_py312),
        ("test-py39", test_py39),
        ("test-py312", test_py312),
    ):
        if "--deselect" in block:
            violations.append(f"ci.yml Ubuntu {label} job must not use --deselect")

    return violations


def _check_merge_gate_ubuntu_pins(repo_root: Path) -> List[str]:
    """Pin Ubuntu selection refusals, serial split, and fail-on-skip in scripts/ci/merge_gate.sh."""
    gate_path = repo_root / "scripts" / "ci" / "merge_gate.sh"
    if not gate_path.is_file():
        return ["scripts/ci/merge_gate.sh is missing"]
    text = re.sub(r"\\\n\s*", "", gate_path.read_text(encoding="utf-8"))
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    code = "\n".join(lines)
    violations: List[str] = []
    for line, desc in (
        ("SERIAL_FILE = 'tests/test_workro_run.py'", "serial partition target"),
        ("suite_targets = [item for item in effective if file_of(item) != SERIAL_FILE]", "PR suite partition"),
        ("serial_targets = [item for item in effective if file_of(item) == SERIAL_FILE]", "PR serial partition"),
        ("suite_items = list(part['files']) + [nid for nid in part['cases'] if file_of(nid) != SERIAL_FILE]",
         "suite share excluding test_workro_run.py"),
        ("serial_items = [nid for nid in part['cases'] if file_of(nid) == SERIAL_FILE]", "single-part serial share"),
        ("collect tests --ignore=tests/test_workro_run.py", "full-suite parallel collection excluding test_workro_run.py"),
        ("collect tests/test_workro_run.py", "full-suite serial collection of test_workro_run.py"),
        ('collect "${select_suite[@]}"', "PR suite collection"),
        ('collect "${select_serial[@]}"', "PR serial collection"),
        ("require(bool(raw), 'CI FAIL: no PR tests selected')", "empty selection refusal"),
        ("require(bool(chunk), 'CI FAIL: empty target record in PR test list')", "empty record refusal"),
        (r"require(raw.endswith(b'\0'), 'CI FAIL: unterminated target record in PR test list')",
         "unterminated record refusal"),
        (r"not item.startswith('-') and '\n' not in item and '\r' not in item and '\\' not in item,",
         "invalid target record refusal"),
        ("f'CI FAIL: invalid Linux target record: {item}',", "invalid target record refusal"),
        ("if skip.get('type') != 'pytest.xfail'", "JUnit fail-on-skip check"),
        ('elif ! check_junit_skips "$scratch/$phase.xml"; then', "pytest fail-on-skip check"),
        ("require(all(case['skipped'] is False or case['skipped'] == 'pytest.xfail' for case in junit),",
         "join fail-on-skip check"),
        ('''if [[ "$rc" -ne 0 ]] || grep -q '^SKIPPED ' "$scratch/collect.log" ||''', "collection fail-on-skip check"),
        ('set -- --durations=10 "$@"', "PR test durations"),
        ('"$pytest_python" -m pytest -q -p no:cacheprovider --color=no --junitxml="$scratch/$phase.xml" '
         '"$@" > "$scratch/$phase.log" 2>&1 || rc=$?', "pytest JUnit output and exit status"),
        ('return "$rc"', "pytest exit status"),
        ("unset PYTHONDONTWRITEBYTECODE", "bytecode writing for the test runs"),
    ):
        if line not in lines:
            violations.append(f"scripts/ci/merge_gate.sh missing {desc}: {line}")

    # Check the control flow in the part, including the exact fallback branch.
    # A notice outside the else, a no-op or a discarded exit code must fail.
    part = code.rpartition('if [[ "$mode" == part ]]; then\n')[2].partition('\nif [[ "$mode" == join ]]; then')[0]
    for desc, block in (
        ("suite xdist loadfile run and serial fallback", (
            'if [[ -s "$scratch/share-suite" ]]; then',
            'share_suite=()',
            '''while IFS= read -r -d '' item; do share_suite+=("$item"); done < "$scratch/share-suite"''',
            '''if [[ "$checkout_mode" == 0 ]] || "$pytest_python" -c 'import xdist' >/dev/null 2>&1; then''',
            'suite_summary="$(run_pytest suite -n auto --dist loadfile --no-loadscope-reorder "${share_suite[@]}")" || suite_rc=$?',
            'else',
            'echo "pytest-xdist unavailable; falling back to serial pytest."',
            'suite_summary="$(run_pytest suite "${share_suite[@]}")" || suite_rc=$?',
            'fi',
            'fi',
        )),
        ("serial non-xdist run", (
            'if [[ -s "$scratch/share-serial" ]]; then',
            'share_serial=()',
            '''while IFS= read -r -d '' item; do share_serial+=("$item"); done < "$scratch/share-serial"''',
            'serial_summary="$(run_pytest serial "${share_serial[@]}")" || serial_rc=$?',
            'fi',
        )),
        ("part exit status", (
            'if (( suite_rc == 0 && serial_rc == 0 && leak_rc == 0 )); then',
            'status=passed',
            'fi',
        )),
    ):
        if '\n'.join(block) not in part:
            violations.append(f"scripts/ci/merge_gate.sh missing {desc}")
    if "PYTHONDONTWRITEBYTECODE=" in code or re.search(r"-B\b[^\n]* -m pytest", code):
        violations.append("scripts/ci/merge_gate.sh must not turn bytecode writing off for the test runs")
    if "--deselect" in code:
        violations.append("scripts/ci/merge_gate.sh must not use --deselect on Ubuntu")
    if APT_INSTALL_RE.search(code):
        violations.append("scripts/ci/merge_gate.sh must not run apt/apt-get")
    return violations


def check_ci_workflow(repo_root: Path) -> List[str]:
    """Verify .github/workflows/ci.yml uses GitHub-hosted runners (no self-hosted), no apt, and fail-on-skip."""
    path = repo_root / ".github" / "workflows" / "ci.yml"
    if not path.is_file():
        return [".github/workflows/ci.yml is missing"]
    text = path.read_text(encoding="utf-8")
    violations: List[str] = []

    non_comment_text = "\n".join(
        line.split("#", 1)[0] for line in text.splitlines()
    )

    for required_token in (
        "ubuntu-latest",
        "macos-latest",
        "3.9",
        "3.12",
        "name: test (${{ matrix.label }}, py${{ matrix.python-version }})",
        "if: github.event_name != 'pull_request' || github.event.pull_request.draft == false",
        "types: [opened, synchronize, reopened, ready_for_review]",
    ):
        if required_token not in non_comment_text:
            violations.append(f"ci.yml missing required setting: {required_token}")

    if re.search(r"(?m)^\s*paths-ignore:", non_comment_text):
        violations.append("ci.yml must not leave required checks pending with paths-ignore")

    if re.search(r"(?i)\bself-hosted\b", non_comment_text):
        violations.append("ci.yml must not use self-hosted runners on a public repo")

    allowed_runners = {"ubuntu-latest", "ubuntu-24.04", "macos-latest", "${{ matrix.os }}"}
    for m in re.finditer(r"(?m)^\s*(?:runs-on|-\s*os|os):\s*([^\r\n]+)", non_comment_text):
        value = m.group(1).strip()
        labels = value[1:-1].split(",") if value.startswith("[") and value.endswith("]") else [value]
        for label in labels:
            runner = label.strip().strip("'\"")
            if runner not in allowed_runners:
                violations.append(
                    f"ci.yml runner must be GitHub-hosted (ubuntu-latest/ubuntu-24.04/macos-latest), got {runner!r}"
                )

    if _has_macos_py39_matrix(text):
        violations.append("ci.yml macos-latest must run Python 3.12 only (not 3.9)")

    if APT_INSTALL_RE.search(non_comment_text):
        violations.append("ci.yml must not run apt/apt-get (lesson R3)")

    if 'skip.get("type") != "pytest.xfail"' not in non_comment_text:
        violations.append("ci.yml must fail when any test is skipped")

    violations.extend(_check_ci_ubuntu_fanout(text))
    violations.extend(_check_merge_gate_ubuntu_pins(repo_root))

    closed_path = repo_root / ".github" / "workflows" / "ci-closed.yml"
    if closed_path.is_file():
        closed_text = closed_path.read_text(encoding="utf-8")
        closed_nc = "\n".join(line.split("#", 1)[0] for line in closed_text.splitlines())
        if re.search(r"(?i)\bself-hosted\b", closed_nc):
            violations.append("ci-closed.yml must not use self-hosted runners")
        if APT_INSTALL_RE.search(closed_nc):
            violations.append("ci-closed.yml must not run apt/apt-get")
        for req in ("test (ubuntu-latest, py3.9)", "test (ubuntu-latest, py3.12)"):
            if req in closed_nc:
                violations.append(f"ci-closed.yml must not report required check {req}")

    return violations


class TestRepoBoundaries(unittest.TestCase):
    """Positive checks that must pass on the actual Workro repository."""

    def test_repo_boundary_checks_pass(self) -> None:
        repo_files = iter_repo_files(REPO_ROOT)
        file_cache: Dict[Path, Tuple[Optional[str], Optional[str]]] = {}
        checks = (
            ("secrets", lambda root: check_secret_shapes(root, files=repo_files, file_cache=file_cache)),
            ("emails", lambda root: check_email_addresses(root, files=repo_files, file_cache=file_cache)),
            ("tailnet", lambda root: check_tailnet_hostnames(root, files=repo_files, file_cache=file_cache)),
            ("users_paths", lambda root: check_users_paths(root, files=repo_files, file_cache=file_cache)),
            ("forbidden_dirs", lambda root: check_forbidden_dirs(root, files=repo_files, file_cache=file_cache)),
            ("stdlib_only", check_stdlib_only_imports),
            ("test_discovery", lambda root: check_test_discovery(root, files=repo_files)),
            ("pyproject", check_pyproject_no_deps),
            ("gitignore", check_gitignore_rules),
            ("ci", check_ci_workflow),
        )
        for name, fn in checks:
            with self.subTest(check=name):
                self.assertEqual([], fn(REPO_ROOT))
        with self.subTest(check="denylist"):
            tracked = iter_tracked_files(REPO_ROOT)
            self.assertGreater(len(tracked), 0)
            self.assertIn(Path("README.md"), tracked)
            self.assertIn(Path("src/workro/__init__.py"), tracked)
            self.assertEqual([], check_local_denylist(REPO_ROOT, files=tracked, file_cache=file_cache))

    def test_every_engine_module_is_named_by_other_shipped_code(self) -> None:
        shipped = [path for top in ("bin", "scripts", "skills", "src") for path in (REPO_ROOT / top).rglob("*")
                   if path.is_file() and "__pycache__" not in path.parts]
        words = {path: set(re.findall(r"\w+", path.read_text(encoding="utf-8", errors="replace"))) for path in shipped}
        unused = [module.relative_to(REPO_ROOT) for module in (REPO_ROOT / "src/workro").rglob("[!_]*.py")
                  if not any(module.stem in names for path, names in words.items() if path != module)]
        self.assertEqual(unused, [], "no shipped file names these modules")


class TestBoundaryRulesNegative(unittest.TestCase):
    """Negative tests: each boundary rule must turn red on violating input."""

    def _write(self, root: Path, rel: str, content: str) -> Path:
        return write_rel(root, rel, content)

    def test_negative_secret_token_shapes(self) -> None:
        ghp = "gh" + "p_" + ("B" * 36)
        akia = _AKIA_PREFIX + "IOSFODNN7EXAMPLE"
        cases = (
            ("sk", "src/workro/leak.py", f'KEY = "{_SK_PREFIX}{"a" * 24}"\n', "secret_sk"),
            ("ghp", "config/sample.json", f'{{"val": "{ghp}"}}\n', "secret_github_token"),
            ("akia", "config/aws.txt", f"id={akia}\n", "secret_akia"),
            ("private_key", "config/id.pem", f"-----BEGIN RSA {_PRIVATE_KEY_WORDS}-----\nMIIE...\n", "secret_private_key"),
        )
        for label, rel, content, rule in cases:
            with self.subTest(shape=label):
                with temp_repo(realpath=True) as root:
                    self._write(root, rel, content)
                    hits = check_secret_shapes(root)
                    assert_rule_hit(self, hits, rule)
                    if label == "sk":
                        self._write(root, "src/workro/leak.py", 'TASK = "task-0123456789abcdef0123"\n')
                        self.assertEqual([], check_secret_shapes(root))

    def test_negative_agy_dispatch_secret_scrub_line_not_false_positive(self) -> None:
        rel = "vendor/legacy/scripts/cloud/agy-dispatch.sh"
        with temp_repo(realpath=True) as root:
            self._write(root, rel, _AGY_DISPATCH_SECRET_SCRUB_LINE + "\n")
            self.assertEqual([], check_secret_shapes(root))

        with temp_repo(realpath=True) as root:
            self._write(
                root,
                rel,
                'access_' + 'token="tok_live_987654321secret"\n',
            )
            hits = check_secret_shapes(root)
            self.assertTrue(any("secret_kv_credential" in h for h in hits), hits)

    def test_negative_secret_key_value_credentials(self) -> None:
        with temp_repo(realpath=True) as root:
            self._write(root, "config/prod.env", "API_" + "KEY=live9876543210secret\n")
            self._write(root, "src/workro/cfg.py", "pass" + 'word = "MyRealPassword99"\n')
            self._write(root, "config/cred.json", '{"access_' + 'token": "tok_live_987654321"}\n')
            hits = check_secret_shapes(root)
            self.assertEqual(3, len(hits), hits)

        with temp_repo(realpath=True) as root:
            # Benign handle keys, env lookups, placeholders, and comparisons must pass
            self._write(
                root,
                "src/workro/ok.py",
                (
                    'import os\n'
                    'api_key = os.environ.get("API_KEY")\n'
                    'password = None\n'
                    'item = {"key": "gw-key-a1", "account": "acct-a1"}\n'
                    'if api_key == "expected_check":\n'
                    '    pass\n'
                ),
            )
            self._write(root, "config/ok.env", "API_KEY=$OPENAI_API_KEY\nPASSWORD=<redacted>\n")
            self.assertEqual([], check_secret_shapes(root))

    def test_negative_email_address(self) -> None:
        with temp_repo(realpath=True) as root:
            addr = "alice" + "@" + "example.com"
            self._write(root, "tests/fixtures/sample.json", f'{{"owner": "{addr}"}}\n')
            hits = check_email_addresses(root)
            self.assertEqual(1, len(hits), hits)

        with temp_repo(realpath=True) as root:
            self._write(
                root,
                "tests/ok.py",
                (
                    "@unittest.skipIf(False, 'ok')\n"
                    "REMOTE_SCP = 'git@github.com:example-owner/Workro.git'\n"
                    "REMOTE_SSH = 'ssh://git@github.com/example-owner/Workro.git'\n"
                    "ACTION = 'actions/checkout@v4.2.0'\n"
                ),
            )
            self.assertEqual([], check_email_addresses(root))

    def test_negative_tailnet_hostname(self) -> None:
        with temp_repo(realpath=True) as root:
            host = tailnet_host("mac-mini", "tail1234")
            self._write(root, "config/lanes.json", f'{{"host": "{host}"}}\n')
            hits = check_tailnet_hostnames(root)
            self.assertEqual(1, len(hits), hits)

    def test_negative_absolute_users_path_outside_docs(self) -> None:
        with temp_repo(realpath=True) as root:
            self._write(root, "src/workro/readings.py", f'OLD = "{_USERS_PATH_PREFIX}alice/projects/sample-repo"\n')
            self._write(root, "docs/archive/legacy.md", f"Legacy ref: {_USERS_PATH_PREFIX}alice/code/Workro\n")
            self._write(root, "src/workro/api.py", 'ROUTE = "/users/profile"\n')
            hits = check_users_paths(root)
            self.assertEqual(1, len(hits), hits)
            self.assertIn("src/workro/readings.py", hits[0])

    def test_negative_forbidden_directories(self) -> None:
        with temp_repo(realpath=True) as root:
            self._write(root, "hooks/pre-commit.sh", "#!/bin/sh\n")
            self._write(root, "plugins/ext.py", "x = 1\n")
            self._write(root, "orca-plugins/panel.js", "export {};\n")
            self._write(root, "preview/index.html", "<html></html>\n")
            self._write(root, ".claude/settings.json", "{}\n")
            hits = check_forbidden_dirs(root)
            self.assertEqual(5, len(hits), hits)

    def test_negative_third_party_imports_in_src_workro(self) -> None:
        with temp_repo(realpath=True) as root:
            # Empty package passes
            self._write(root, "src/workro/__init__.py", "")
            self.assertEqual([], check_stdlib_only_imports(root))

            # Stdlib + relative + internal imports pass (both active Python and fixed 3.9 list)
            self._write(
                root,
                "src/workro/good.py",
                (
                    "from __future__ import annotations\n"
                    "import json\n"
                    "import pathlib\n"
                    "import zoneinfo\n"
                    "import graphlib\n"
                    "import fcntl\n"
                    "from . import __init__\n"
                    "import workro\n"
                ),
            )
            self.assertEqual([], check_stdlib_only_imports(root))
            self.assertEqual([], check_stdlib_only_imports(root, stdlib_modules=PYTHON_39_STDLIB_MODULES))

            # Third-party direct, from, lazy, and dynamic imports fail
            self._write(
                root,
                "src/workro/bad.py",
                (
                    "import requests\n"
                    "from yaml import safe_load\n"
                    "import importlib\n"
                    "def fn():\n"
                    "    import pydantic\n"
                    '    return importlib.import_module("httpx")\n'
                ),
            )
            hits = check_stdlib_only_imports(root)
            self.assertEqual(4, len(hits), hits)
            joined = "\n".join(hits)
            for pkg in ("requests", "yaml", "pydantic", "httpx"):
                self.assertIn(pkg, joined)

            # Python 3.9 fixed list must reject 3.11+ only stdlib modules such as tomllib
            self._write(root, "src/workro/bad.py", "import tomllib\n")
            py39_hits = check_stdlib_only_imports(root, stdlib_modules=PYTHON_39_STDLIB_MODULES)
            self.assertEqual(1, len(py39_hits), py39_hits)
            self.assertIn("tomllib", py39_hits[0])

    def test_negative_undiscovered_test_files(self) -> None:
        valid_test = (
            "import unittest\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n"
        )
        with temp_repo(realpath=True) as root:
            self._write(root, "tests/__init__.py", "")
            self._write(root, "tests/test_valid_case_w14.py", valid_test)
            self._write(
                root,
                "tests/helpers_w14.py",
                "import unittest\nclass BaseHelperCase(unittest.TestCase):\n    def helper(self):\n        return 1\n",
            )
            self._write(root, "src/workro/probe_w14.py", "def test_lane():\n    return True\n")
            self.assertEqual([], check_test_discovery(root))

            # Undiscovered files: wrong suffix, subdir missing __init__.py, root test, TestCase outside pattern
            self._write(root, "tests/orphan_test.py", valid_test)
            self._write(root, "tests/sub/test_nested_w14.py", valid_test)
            self._write(root, "test_at_root_w14.py", valid_test)
            self._write(root, "tests/check_hidden_w14.py", valid_test)

            hits = check_test_discovery(root)
            joined = "\n".join(hits)
            self.assertEqual(4, len(hits), hits)
            for expected in (
                "tests/orphan_test.py",
                "tests/sub/test_nested_w14.py",
                "test_at_root_w14.py",
                "tests/check_hidden_w14.py",
            ):
                self.assertIn(expected, joined)

    def test_negative_pyproject_with_deps(self) -> None:
        with temp_repo(realpath=True) as root:
            self._write(
                root,
                "pyproject.toml",
                '[project]\nname = "workro"\nrequires-python = ">=3.9"\ndependencies = ["requests>=2"]\n',
            )
            hits = check_pyproject_no_deps(root)
            self.assertTrue(any("dependencies" in h for h in hits), hits)

            self._write(
                root,
                "pyproject.toml",
                '[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'
                '[project]\nname = "workro"\nrequires-python = ">=3.9"\ndependencies = []\n',
            )
            build_hits = check_pyproject_no_deps(root)
            self.assertTrue(any("build-backend" in h for h in build_hits), build_hits)
            self.assertTrue(any("setuptools" in h for h in build_hits), build_hits)

    def test_negative_gitignore_missing_entries(self) -> None:
        with temp_repo(realpath=True) as root:
            self._write(root, ".gitignore", "*.log\n")
            hits = check_gitignore_rules(root)
            self.assertEqual(4, len(hits), hits)

    def test_negative_local_denylist_matches_and_committed_file(self) -> None:
        self.assertEqual(
            Path.home() / ".config" / "workro",
            get_workro_config_dir({}),
        )
        with temp_repo(realpath=True) as base:
            repo = base / "repo"
            cfg = base / "cfg"
            repo.mkdir()
            cfg.mkdir()
            self.assertEqual(cfg, get_workro_config_dir({"WORKRO_CONFIG_DIR": str(cfg)}))

            # Clean repo with missing denylist.txt passes without skipping
            self._write(repo, "docs/sample.md", "Using placeholder phi-repo-a and host-placeholder.\n")
            self.assertEqual([], check_local_denylist(repo, config_dir=cfg))

            # Denylist with comments, blank lines, case-insensitive term, short uppercase token, and regex
            self._write(
                cfg,
                "denylist.txt",
                "# local private entries (never committed)\n\n"
                "private-host-xyz\n"
                "QX\n"
                "re:secret-proj-[0-9]+\n",
            )
            # Clean repo still passes (and unrelated lowercase 'qx' substring like 'aqx' does not match)
            self._write(repo, "src/workro/clean.py", 'LABEL = "aqx-placeholder"\n')
            self.assertEqual([], check_local_denylist(repo, config_dir=cfg))

            # Violating files trigger matches without echoing the raw private term
            self._write(repo, "config/lanes.json", '{"host": "Private-Host-XYZ"}\n')
            self._write(repo, "docs/note.md", "Target repo QX and secret-proj-42\n")
            hits = check_local_denylist(repo, config_dir=cfg)
            self.assertEqual(3, len(hits), hits)
            joined = "\n".join(hits)
            self.assertIn("config/lanes.json:1", joined)
            self.assertIn("docs/note.md:1", joined)
            self.assertIn("entry #1", joined)
            self.assertIn("entry #2", joined)
            self.assertIn("entry #3", joined)
            self.assertNotIn("private-host-xyz", joined.lower())
            self.assertNotIn("qx", joined.lower())
            self.assertNotIn("secret-proj", joined.lower())

            # Committing denylist.txt inside the repo itself must fail
            self._write(repo, "denylist.txt", "private-host-xyz\n")
            committed_hits = check_local_denylist(repo, config_dir=base / "no-cfg")
            self.assertTrue(any("denylist.txt" in h for h in committed_hits), committed_hits)

    def test_negative_empty_tracked_file_scan(self) -> None:
        with temp_repo(realpath=True) as base:
            empty_dir = base / "empty"
            cfg = base / "cfg"
            empty_dir.mkdir()
            cfg.mkdir()

            # Explicit empty tracked list must fail closed
            explicit_hits = check_local_denylist(empty_dir, config_dir=cfg, files=[])
            self.assertTrue(any("zero files actually read" in h for h in explicit_hits), explicit_hits)

            # Empty non-git directory must fail closed across file scanners
            for fn in (
                lambda r: check_local_denylist(r, config_dir=cfg),
                check_secret_shapes,
                check_email_addresses,
                check_tailnet_hostnames,
                check_users_paths,
                check_forbidden_dirs,
            ):
                hits = fn(empty_dir)
                self.assertTrue(any("zero files actually read" in h for h in hits), hits)

            # Real git repo with zero tracked files must also fail closed
            empty_git = base / "empty_git"
            empty_git.mkdir()
            init_proc = subprocess.run(
                ["git", "init", "-q", str(empty_git)],
                capture_output=True,
                check=False,
            )
            self.assertEqual(0, init_proc.returncode, init_proc.stderr)
            git_hits = check_local_denylist(empty_git, config_dir=cfg)
            self.assertTrue(any("zero files actually read" in h for h in git_hits), git_hits)

    def test_negative_unreadable_or_missing_listed_files(self) -> None:
        with temp_repo(realpath=True) as base:
            repo = base / "repo"
            cfg = base / "cfg"
            repo.mkdir()
            cfg.mkdir()
            self._write(repo, "README.md", "# Workro\n")

            # Non-empty files=[Path("missing")] must fail across every scanner (both zero-read and missing error)
            for fn in (
                lambda r, fl: check_local_denylist(r, config_dir=cfg, files=fl),
                lambda r, fl: check_secret_shapes(r, files=fl),
                lambda r, fl: check_email_addresses(r, files=fl),
                lambda r, fl: check_tailnet_hostnames(r, files=fl),
                lambda r, fl: check_users_paths(r, files=fl),
                lambda r, fl: check_forbidden_dirs(r, files=fl),
            ):
                hits = fn(repo, [Path("missing")])
                self.assertTrue(any("missing" in h for h in hits), hits)
                self.assertTrue(any("zero files actually read" in h for h in hits), hits)

            # Mixed list [real file, missing file] must still fail (missing listed file is never skipped)
            mixed_hits = check_local_denylist(
                repo, config_dir=cfg, files=[Path("README.md"), Path("missing")]
            )
            self.assertTrue(any("missing" in h for h in mixed_hits), mixed_hits)

            # Unreadable listed regular file (chmod 000) must fail when running non-root
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                unreadable = self._write(repo, "secret.txt", "clean\n")
                os.chmod(unreadable, 0)
                try:
                    perm_hits = check_local_denylist(
                        repo, config_dir=cfg, files=[Path("README.md"), Path("secret.txt")]
                    )
                    self.assertTrue(any("secret.txt" in h and "cannot be read" in h for h in perm_hits), perm_hits)
                finally:
                    os.chmod(unreadable, 0o600)

    def test_negative_denylist_non_regular_or_unreadable(self) -> None:
        with temp_repo(realpath=True) as base:
            repo = base / "repo"
            repo.mkdir()
            self._write(repo, "README.md", "# Workro\n")

            # Directory at denylist.txt must fail (not be treated as absent)
            cfg_dir = base / "cfg_dir"
            (cfg_dir / "denylist.txt").mkdir(parents=True)
            dir_hits = check_local_denylist(repo, config_dir=cfg_dir)
            self.assertTrue(any("not a regular file" in h for h in dir_hits), dir_hits)

            # Symlink to a readable regular denylist file is allowed and enforced
            cfg_good_sym = base / "cfg_good_sym"
            cfg_good_sym.mkdir()
            target_file = base / "real_denylist.txt"
            target_file.write_text("private-host-xyz\n", encoding="utf-8")
            (cfg_good_sym / "denylist.txt").symlink_to(target_file)
            self.assertEqual([], check_local_denylist(repo, config_dir=cfg_good_sym))
            self._write(repo, "leak.txt", "host=private-host-xyz\n")
            sym_match_hits = check_local_denylist(repo, config_dir=cfg_good_sym)
            self.assertTrue(any("entry #1" in h for h in sym_match_hits), sym_match_hits)
            self.assertFalse(any("private-host-xyz" in h.lower() for h in sym_match_hits), sym_match_hits)

            # Broken symlink at denylist.txt must fail
            cfg_sym = base / "cfg_sym"
            cfg_sym.mkdir()
            (cfg_sym / "denylist.txt").symlink_to(cfg_sym / "missing-target.txt")
            sym_hits = check_local_denylist(repo, config_dir=cfg_sym)
            self.assertTrue(any("broken symlink" in h for h in sym_hits), sym_hits)

            # Non-regular FIFO at denylist.txt must fail
            if hasattr(os, "mkfifo"):
                cfg_fifo = base / "cfg_fifo"
                cfg_fifo.mkdir()
                os.mkfifo(cfg_fifo / "denylist.txt")
                fifo_hits = check_local_denylist(repo, config_dir=cfg_fifo)
                self.assertTrue(any("not a regular file" in h for h in fifo_hits), fifo_hits)

            # Invalid UTF-8 bytes at denylist.txt must fail
            cfg_bin = base / "cfg_bin"
            cfg_bin.mkdir()
            (cfg_bin / "denylist.txt").write_bytes(b"\xff\xfe\x00")
            bin_hits = check_local_denylist(repo, config_dir=cfg_bin)
            self.assertTrue(any("not valid UTF-8" in h for h in bin_hits), bin_hits)

            # Unreadable regular file (chmod 000) must fail when running non-root
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                cfg_perm = base / "cfg_perm"
                cfg_perm.mkdir()
                unreadable = cfg_perm / "denylist.txt"
                unreadable.write_text("private-host-xyz\n", encoding="utf-8")
                os.chmod(unreadable, 0)
                try:
                    perm_hits = check_local_denylist(repo, config_dir=cfg_perm)
                    self.assertTrue(any("not readable" in h for h in perm_hits), perm_hits)
                finally:
                    os.chmod(unreadable, 0o600)

    def test_ci_workflow_runner_labels(self) -> None:
        with temp_repo(realpath=True) as root:
            workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
            self._write(root, ".github/workflows/ci.yml", workflow)
            self.assertIn("scripts/ci/merge_gate.sh is missing", check_ci_workflow(root))
            gate = "scripts/ci/merge_gate.sh"
            self._write(root, gate, (REPO_ROOT / gate).read_text(encoding="utf-8"))
            self.assertEqual([], check_ci_workflow(root))
            self._write(root, ".github/workflows/ci.yml", workflow.replace("ubuntu-24.04", "self-hosted"))
            self.assertIn(
                "ci.yml must not use self-hosted runners on a public repo",
                check_ci_workflow(root),
            )

    def test_negative_ci_apt_and_skip_guard(self) -> None:
        with temp_repo(realpath=True) as root:
            self._write(
                root,
                ".github/workflows/ci.yml",
                (
                    "runs-on: self-hosted\n"
                    "- os: custom-runner\n"
                    "- os: macos-latest\n"
                    "  python-version: '3.9'\n"
                    "run: sudo apt-get install -y jq\n"
                ),
            )
            hits = check_ci_workflow(root)
            self.assertTrue(any("self-hosted" in h for h in hits), hits)
            self.assertTrue(any("GitHub-hosted" in h for h in hits), hits)
            self.assertTrue(any("3.12 only" in h for h in hits), hits)
            self.assertTrue(any("apt" in h for h in hits), hits)
            self.assertTrue(any("skipped" in h for h in hits), hits)

        with temp_repo(realpath=True) as root:
            workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
            guard = re.search(r"(?ms)^          python - [^\n]+ <<'PY'\n(.*?)^          PY$", workflow)
            self.assertIsNotNone(guard, "ci.yml is missing its pytest report guard")
            for result, error in (
                ("<testcase/>", ""),
                ('<testcase><skipped type="pytest.xfail"/></testcase>', ""),
                ('<testcase name="probe"><skipped type="pytest.skip"/></testcase>', "skipped"),
                ("", "no tests"),
            ):
                with self.subTest(result=result):
                    report = self._write(root, "report.xml", f"<testsuites><testsuite>{result}</testsuite></testsuites>")
                    proc = subprocess.run(
                        [sys.executable, "-", str(report)], input=dedent(guard.group(1)),
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(int(bool(error)), proc.returncode, proc.stderr)
                    self.assertIn(error, proc.stderr)

    def _synthetic_ci_workflow(self, matrix_yaml: str) -> str:
        base_workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        replaced, count = re.subn(
            r"(?ms)^      matrix:\n        os: \[macos-latest\]\n.*?(?=^    steps:)",
            matrix_yaml.rstrip("\n") + "\n",
            base_workflow,
            count=1,
        )
        self.assertEqual(1, count, "failed to substitute matrix block in synthetic workflow")
        return replaced

    def test_ci_matrix_macos_py39_guard(self) -> None:
        flag = "ci.yml macos-latest must run Python 3.12 only (not 3.9)"
        cases = (
            ("include_label_py39", (
                "      matrix:\n"
                "        os: [macos-latest]\n"
                "        label: [macos-latest]\n"
                '        python-version: ["3.12"]\n'
                "        include:\n"
                "          - os: macos-latest\n"
                "            label: macos-latest\n"
                '            python-version: "3.9"\n'
                "          - os: ubuntu-latest\n"
                "            label: ubuntu-latest\n"
                '            python-version: "3.12"\n'
            ), "flagged"),
            ("macos_14_variant", (
                "      matrix:\n"
                "        os: [ubuntu-latest]\n"
                "        label: [ubuntu-latest]\n"
                '        python-version: ["3.12"]\n'
                "        include:\n"
                "          - os: macos-14\n"
                "            label: macos-14\n"
                '            python-version: "3.9"\n'
            ), "flagged"),
            ("reordered_keys", (
                "      matrix:\n"
                "        os: [macos-latest]\n"
                "        label: [macos-latest]\n"
                '        python-version: ["3.12"]\n'
                "        include:\n"
                '          - python-version: "3.9"\n'
                "            label: macos-latest\n"
                "            os: macos-latest\n"
                "          - os: ubuntu-latest\n"
                "            label: ubuntu-latest\n"
                '            python-version: "3.12"\n'
            ), "flagged"),
            ("flow_mapping", (
                "      matrix:\n"
                "        os: [macos-latest]\n"
                "        label: [macos-latest]\n"
                '        python-version: ["3.12"]\n'
                "        include:\n"
                '          - {python-version: "3.9", label: macos-latest, os: macos-latest}\n'
                "          - os: ubuntu-latest\n"
                "            label: ubuntu-latest\n"
                '            python-version: "3.12"\n'
            ), "flagged"),
            ("inline_base", (
                "      matrix:\n"
                "        os: [ubuntu-latest, macos-latest]\n"
                "        label: [ci]\n"
                '        python-version: ["3.9", "3.12"]\n'
            ), "flagged"),
            ("block_base", (
                "      matrix:\n"
                "        python-version:\n"
                '          - "3.9"\n'
                '          - "3.12"\n'
                "        label:\n"
                "          - ci\n"
                "        os:\n"
                "          - ubuntu-latest\n"
                "          - macos-latest\n"
            ), "flagged"),
            ("ubuntu_include_clean", (
                "      matrix:\n"
                "        os: [macos-latest]\n"
                "        label: [macos-latest]\n"
                '        python-version: ["3.12"]\n'
                "        include:\n"
                "          - os: ubuntu-24.04\n"
                "            label: ubuntu-latest\n"
                '            python-version: "3.9"\n'
                "          - os: ubuntu-latest\n"
                "            label: ubuntu-latest\n"
                '            python-version: "3.12"\n'
            ), "empty"),
            ("ubuntu_misleading_label", (
                "      matrix:\n"
                "        os: [ubuntu-latest, ubuntu-24.04]\n"
                "        label: [ubuntu-latest]\n"
                '        python-version: ["3.9", "3.12"]\n'
                "        include:\n"
                "          - os: ubuntu-latest\n"
                "            label: macos-latest\n"
                '            python-version: "3.9"\n'
            ), "not_macos"),
            ("exclude_not_include", (
                "      matrix:\n"
                "        os: [macos-latest]\n"
                "        label: [macos-latest]\n"
                '        python-version: ["3.12"]\n'
                "        exclude:\n"
                "          - os: macos-latest\n"
                '            python-version: "3.9"\n'
                "        include:\n"
                "          - os: ubuntu-24.04\n"
                "            label: ubuntu-latest\n"
                '            python-version: "3.9"\n'
            ), "empty"),
        )
        for label, matrix, expect in cases:
            with self.subTest(matrix=label):
                with temp_repo(realpath=True) as root:
                    self._write(root, ".github/workflows/ci.yml", self._synthetic_ci_workflow(matrix))
                    gate = "scripts/ci/merge_gate.sh"
                    self._write(root, gate, (REPO_ROOT / gate).read_text(encoding="utf-8"))
                    hits = check_ci_workflow(root)
                    if expect == "flagged":
                        self.assertIn(flag, hits)
                    elif expect == "empty":
                        self.assertEqual([], hits)
                    else:
                        self.assertFalse(any("3.12 only" in h for h in hits), hits)

    def test_negative_ci_ubuntu_jobs_pin(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        gate_script = (REPO_ROOT / "scripts/ci/merge_gate.sh").read_text(encoding="utf-8")
        with temp_repo(realpath=True) as root:
            self._write(root, ".github/workflows/ci.yml", workflow)
            self._write(root, "scripts/ci/merge_gate.sh", gate_script)
            self.assertEqual([], check_ci_workflow(root))

        mutations = (
            (
                "ubuntu_drops_always_on_target",
                workflow.replace('tests/test_cli.py > "$selection"', '> "$selection"', 1),
                "missing always-on targets",
            ),
            (
                "ubuntu_plan_adds_deselect",
                workflow.replace(
                    'WORKRO_GATE_SELECTION="$selection" WORKRO_GATE_PART_COUNT="$part_count"',
                    'WORKRO_GATE_SELECTION="$selection" WORKRO_GATE_PART_COUNT="$part_count" # --deselect=foo\n            echo --deselect=foo',
                    1,
                ),
                "--deselect",
            ),
            (
                "ubuntu_join_drops_always_guard",
                workflow.replace(
                    "if: always() && (github.event_name != 'pull_request' || github.event.pull_request.draft == false)",
                    "if: github.event_name != 'pull_request' || github.event.pull_request.draft == false",
                    1,
                ),
                "if: always()",
            ),
            (
                "ubuntu_join_uploads_merge_gate_record",
                workflow.replace(
                    "WORKRO_GATE_RECORD: ${{ runner.temp }}/ci-record",
                    "WORKRO_GATE_RECORD: ${{ runner.temp }}/merge-gate-record",
                    1,
                ),
                "merge-gate-record",
            ),
            (
                "ubuntu_part_drops_fail_fast_false",
                workflow.replace(
                    "    strategy:\n      fail-fast: false\n      matrix:\n        part: ${{ fromJson(needs.plan-py39.outputs.parts) }}",
                    "    strategy:\n      fail-fast: true\n      matrix:\n        part: ${{ fromJson(needs.plan-py39.outputs.parts) }}",
                    1,
                ),
                "fail-fast: false",
            ),
        )
        for label, mutated, expected_substring in mutations:
            with self.subTest(mutation=label):
                self.assertNotEqual(mutated, workflow, f"mutation {label} did not alter ci.yml")
                with temp_repo(realpath=True) as root:
                    self._write(root, ".github/workflows/ci.yml", mutated)
                    self._write(root, "scripts/ci/merge_gate.sh", gate_script)
                    hits = check_ci_workflow(root)
                    self.assertTrue(
                        any(expected_substring in h for h in hits),
                        f"{label}: expected {expected_substring!r} in {hits}",
                    )

        notice = 'echo "pytest-xdist unavailable; falling back to serial pytest."'
        gate_mutations = (
            (
                "ubuntu_pr_uses_wrong_serial_partition_target",
                gate_script.replace("SERIAL_FILE = 'tests/test_workro_run.py'", "SERIAL_FILE = 'tests/test_workro_run.py.bak'"),
                "serial partition target",
            ),
            (
                "ubuntu_pr_drops_parallel_rc_capture",
                gate_script.replace("|| suite_rc=$?", "|| true", 1),
                "suite xdist loadfile",
            ),
            (
                "ubuntu_pr_drops_serial_rc_capture",
                gate_script.replace("|| serial_rc=$?", "|| true", 1),
                "serial non-xdist run",
            ),
            (
                "ubuntu_pr_drops_serial_workro_run",
                gate_script.replace('run_pytest serial "${share_serial[@]}"', 'run_pytest serial -n auto "${share_serial[@]}"'),
                "serial non-xdist run",
            ),
            (
                "ubuntu_pr_ignores_suite_failure",
                gate_script.replace("suite_rc == 0 && serial_rc == 0", "serial_rc == 0", 1),
                "part exit status",
            ),
            (
                "ubuntu_pr_drops_xdist_import_check",
                gate_script.replace('''"$pytest_python" -c 'import xdist' ''', 'true ', 1),
                "serial fallback",
            ),
            (
                "ubuntu_pr_drops_fallback",
                gate_script.replace('suite_summary="$(run_pytest suite "${share_suite[@]}")" || suite_rc=$?', ':', 1),
                "serial fallback",
            ),
            ("ubuntu_pr_fallback_noop_colon", gate_script.replace(notice, notice.replace("echo", ":")), "serial fallback"),
            ("ubuntu_pr_fallback_redirect_devnull", gate_script.replace(notice, notice + " >/dev/null"), "serial fallback"),
            (
                "ubuntu_pr_fallback_notice_moved_to_then_branch",
                gate_script.replace(notice, "").replace('suite_summary="$(run_pytest suite',
                                                        notice + '\n        suite_summary="$(run_pytest suite', 1),
                "serial fallback",
            ),
            (
                "ubuntu_pr_fallback_wrapped_in_if_false",
                gate_script.replace(notice, f"if false; then\n          {notice}\n        fi"),
                "serial fallback",
            ),
            (
                "gate_drops_full_suite_serial_split",
                gate_script.replace("collect tests --ignore=tests/test_workro_run.py", "collect tests", 1),
                "full-suite parallel collection",
            ),
            (
                "gate_drops_suite_xdist",
                gate_script.replace(
                    'run_pytest suite -n auto --dist loadfile --no-loadscope-reorder "${share_suite[@]}"',
                    'run_pytest suite "${share_suite[@]}"',
                    1,
                ),
                "suite xdist loadfile",
            ),
            (
                "gate_adds_deselect",
                gate_script.replace(
                    'run_pytest suite -n auto --dist loadfile --no-loadscope-reorder "${share_suite[@]}"',
                    'run_pytest suite -n auto --dist loadfile --no-loadscope-reorder --deselect=tests/test_a.py "${share_suite[@]}"',
                    1,
                ),
                "--deselect",
            ),
            (
                "gate_drops_unterminated_refusal",
                gate_script.replace("CI FAIL: unterminated target record in PR test list", "ok", 1),
                "unterminated record refusal",
            ),
            (
                "gate_drops_empty_record_refusal",
                gate_script.replace("CI FAIL: empty target record in PR test list", "ok", 1),
                "empty record refusal",
            ),
            (
                "gate_keeps_caller_bytecode_setting",
                gate_script.replace("unset PYTHONDONTWRITEBYTECODE\n", "", 1),
                "bytecode writing",
            ),
            (
                "gate_exports_bytecode_setting",
                gate_script.replace("PYTHONUNBUFFERED=1\n", "PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1\n", 1),
                "bytecode writing off",
            ),
            (
                "gate_passes_bytecode_flag",
                gate_script.replace('"$pytest_python" -m pytest -q', '"$pytest_python" -B -m pytest -q', 1),
                "bytecode writing off",
            ),
            (
                "gate_drops_skip_guard",
                gate_script.replace("skip.get('type') != 'pytest.xfail'", "False", 1),
                "fail-on-skip",
            ),
        )
        for label, mutated_gate, expected_substring in gate_mutations:
            with self.subTest(gate_mutation=label):
                self.assertNotEqual(mutated_gate, gate_script, f"mutation {label} did not alter merge_gate.sh")
                with temp_repo(realpath=True) as root:
                    self._write(root, ".github/workflows/ci.yml", workflow)
                    self._write(root, "scripts/ci/merge_gate.sh", mutated_gate)
                    hits = check_ci_workflow(root)
                    self.assertTrue(
                        any(expected_substring in h for h in hits),
                        f"{label}: expected {expected_substring!r} in {hits}",
                    )


if __name__ == "__main__":
    unittest.main()
