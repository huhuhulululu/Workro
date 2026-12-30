"""Verify-command suggestion, TOML/pytest config inspection, and polyglot test heuristics.

Extracted from ``workro.plan_check`` (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping, Sequence
import configparser
import json
import os
from pathlib import Path, PureWindowsPath
import posixpath
import re
import shlex
import subprocess
import tokenize
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import tomllib as _tomllib
except ModuleNotFoundError:  # Python 3.9 / 3.10 fallback
    _tomllib = None  # type: ignore[assignment]

from workro import sys_io

_GLOB_CHARS = frozenset({"*", "?", "["})


def _has_glob(segment: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in segment)


def _imported_source_paths(tree: ast.AST, test: Path) -> Set[str]:
    """Map static imports to Python source paths in root and src layouts."""
    names: Set[str] = set()
    for entry in ast.walk(tree):
        if isinstance(entry, ast.Import):
            names.update(alias.name for alias in entry.names)
        elif isinstance(entry, ast.ImportFrom):
            module = entry.module or ""
            if entry.level:
                package = test.parts[:-entry.level]
                if not package:
                    continue
                module = ".".join((*package, module)) if module else ".".join(package)
            if module:
                names.add(module)
                names.update(f"{module}.{alias.name}" for alias in entry.names if alias.name != "*")

    sources: Set[str] = set()
    for name in names:
        parts = name.split(".")
        for prefix in ("", "src/"):
            sources.add(prefix + "/".join(parts) + ".py")
            for end in range(1, len(parts) + 1):
                sources.add(prefix + "/".join(parts[:end]) + "/__init__.py")
    return sources


def _bin_script_workro_sources(script: Path) -> Set[str]:
    """Statically map a bin script's direct absolute workro imports to source paths; unreadable scripts add nothing."""
    try:
        with tokenize.open(script) as script_file:
            tree = ast.parse(script_file.read())
    except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError, LookupError):
        return set()
    filtered = ast.Module(body=[], type_ignores=[])
    for entry in ast.walk(tree):
        if isinstance(entry, ast.Import):
            aliases = [a for a in entry.names if a.name == "workro" or a.name.startswith("workro.")]
            if aliases:
                filtered.body.append(ast.Import(names=aliases))
        elif isinstance(entry, ast.ImportFrom) and not entry.level:
            module = entry.module or ""
            if module == "workro" or module.startswith("workro."):
                filtered.body.append(ast.ImportFrom(module=module, names=entry.names, level=0))
    if not filtered.body:
        return set()
    return _imported_source_paths(filtered, Path("bin"))


def _checkout_bin_scripts(checkout: Path) -> Dict[str, Path]:
    """Map 'bin/...' relative paths of regular files inside checkout/bin to their paths."""
    scripts: Dict[str, Path] = {}
    bin_dir = checkout / "bin"
    try:
        if not bin_dir.is_dir() or not bin_dir.resolve().is_relative_to(checkout):
            return scripts
        candidates = sorted(bin_dir.rglob("*"))
    except (OSError, RuntimeError):
        return scripts
    for path in candidates:
        try:
            if not path.is_file() or not path.resolve().is_relative_to(checkout):
                continue
        except (OSError, RuntimeError):
            continue
        scripts[path.relative_to(checkout).as_posix()] = path
    return scripts


_BIN_PATH_RE = re.compile(r"(?<![\w.-])bin(?:/[\w.-]+)+")


def _referenced_bin_scripts(tree: ast.AST, scripts: Mapping[str, Path]) -> Set[str]:
    """Return bin script paths a test names by path: 'bin/x' strings or adjacent 'bin', 'x' path parts."""
    found: Set[str] = set()

    def match_text(text: str) -> None:
        for hit in _BIN_PATH_RE.finditer(text):
            parts = hit.group(0).split("/")
            for end in range(2, len(parts) + 1):
                candidate = "/".join(parts[:end])
                if candidate in scripts:
                    found.add(candidate)

    def match_parts(operands: Sequence[ast.AST]) -> None:
        for start, operand in enumerate(operands):
            if not (isinstance(operand, ast.Constant) and operand.value == "bin"):
                continue
            joined = "bin"
            for following in operands[start + 1:]:
                if not (isinstance(following, ast.Constant) and type(following.value) is str):
                    break
                joined = f"{joined}/{following.value.strip('/')}"
                if joined in scripts:
                    found.add(joined)

    def flatten_div(node: ast.AST) -> List[ast.AST]:
        operands: List[ast.AST] = []
        while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            operands.append(node.right)
            node = node.left
        operands.append(node)
        operands.reverse()
        return operands

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and type(node.value) is str and "bin/" in node.value:
            match_text(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            match_parts(flatten_div(node))
        elif isinstance(node, ast.Call):
            match_parts(node.args)
    return found


def _checkout_test_imports(checkout: Path) -> Dict[str, Set[str]]:
    """Index Python tests within the supplied checkout without importing them.

    A test that names a script under bin/ by path also counts that script's direct
    workro imports (parsed statically, no transitive closure) as its sources.
    """
    imports: Dict[str, Set[str]] = {}
    scripts = _checkout_bin_scripts(checkout)
    script_sources: Dict[str, Set[str]] = {}
    tests_dir = checkout / "tests"
    if tests_dir.is_symlink():
        try:
            if not tests_dir.resolve().is_relative_to(checkout):
                return imports
        except (OSError, RuntimeError):
            return imports
    for path in sorted(tests_dir.rglob("*.py")):
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_relative_to(checkout) or not path.is_file():
            continue
        relative = path.relative_to(checkout)
        try:
            with tokenize.open(path) as test_file:
                tree = ast.parse(test_file.read())
        except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError):
            continue
        sources = _imported_source_paths(tree, relative)
        if scripts:
            for script in sorted(_referenced_bin_scripts(tree, scripts)):
                if script not in script_sources:
                    script_sources[script] = _bin_script_workro_sources(scripts[script])
                sources |= script_sources[script]
        imports[relative.as_posix()] = sources
    return imports



VERIFY_MISSING_PYTHONPATH_SRC = "verify_missing_pythonpath_src"
_VERIFY_ENV_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
_VERIFY_PYTHON_RE = re.compile(r"python(?:3(?:\.[0-9]+)?)?")
_VERIFY_PYTEST_RE = re.compile(r"pytest(?:-[0-9]+(?:\.[0-9]+)?)?")
_WORKRO_TEST_MOD_RE = re.compile(r"^tests\.(?:[A-Za-z_][A-Za-z0-9_]*\.)*test_[A-Za-z0-9_]+$")
_PYTEST_CONFIG_FILES = ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
_MAX_CONFIG_READ_BYTES = 262_144


def _normalize_pythonpath_dir(pythonpath_dir: str) -> str:
    if type(pythonpath_dir) is not str or not pythonpath_dir.strip():
        raise ValueError("pythonpath_dir must be a non-empty relative path")
    if "\x00" in pythonpath_dir or "\\" in pythonpath_dir or pythonpath_dir.startswith("/"):
        raise ValueError(f"invalid pythonpath_dir: {pythonpath_dir!r}")
    if PureWindowsPath(pythonpath_dir).drive or ".." in pythonpath_dir.split("/"):
        raise ValueError(f"invalid pythonpath_dir: {pythonpath_dir!r}")
    norm = posixpath.normpath(pythonpath_dir)
    if norm in (".", "..") or norm.startswith("/") or norm.startswith("../"):
        raise ValueError(f"invalid pythonpath_dir: {pythonpath_dir!r}")
    return norm


def _parse_python_test_verify(
    command: Any,
    *,
    pythonpath_dir: str = "src",
) -> Optional[Tuple[str, bool, List[str]]]:
    """Classify a plain Python unittest/pytest verify command and whether it lacks ``pythonpath_dir``."""
    if not isinstance(command, str):
        return None
    norm_dir = _normalize_pythonpath_dir(pythonpath_dir)
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    index, python_path = 0, None
    while index < len(words) and _VERIFY_ENV_WORD_RE.fullmatch(words[index]):
        name, _, value = words[index].partition("=")
        if name == "PYTHONPATH":
            python_path = value
        index += 1
    if index >= len(words):
        return None
    exe = posixpath.basename(words[index])
    if _VERIFY_PYTHON_RE.fullmatch(exe):
        index += 1
        while index < len(words) and words[index] in ("-B", "-u"):
            index += 1
        if words[index:index + 1] != ["-m"] or words[index + 1:index + 2] not in (["unittest"], ["pytest"]):
            return None
        kind = words[index + 1]
        tail = words[index + 2:]
    elif _VERIFY_PYTEST_RE.fullmatch(exe):
        kind = "pytest"
        tail = words[index + 1:]
    else:
        return None
    lacks = python_path is None or not any(
        posixpath.normpath(entry) == norm_dir for entry in python_path.split(":")
    )
    return kind, lacks, tail


_TOML_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_TOML_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def _ensure_toml_table(root: Dict[str, Any], keys: Sequence[str]) -> Dict[str, Any]:
    cur: Dict[str, Any] = root
    for key in keys:
        nxt = cur.get(key)
        if nxt is None:
            nxt = {}
            cur[key] = nxt
        elif isinstance(nxt, list) and nxt and isinstance(nxt[-1], dict):
            nxt = nxt[-1]
        elif not isinstance(nxt, dict):
            raise ValueError("cannot traverse non-table TOML entry")
        cur = nxt
    return cur


def _set_toml_path(target: Dict[str, Any], keys: Sequence[str], value: Any) -> None:
    parent = _ensure_toml_table(target, keys[:-1])
    parent[keys[-1]] = value


def _parse_toml_subset(text: str) -> Optional[Dict[str, Any]]:
    """Parse a TOML document into nested dicts/lists/strings using only Python 3.9 stdlib."""
    if text.startswith("\ufeff"):
        text = text[1:]
    n = len(text)
    pos = 0

    def skip_ws_inline() -> None:
        nonlocal pos
        while pos < n and text[pos] in (" ", "\t"):
            pos += 1

    def skip_ws_and_comments() -> None:
        nonlocal pos
        while pos < n:
            ch = text[pos]
            if ch in (" ", "\t", "\r", "\n"):
                pos += 1
            elif ch == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            else:
                break

    def parse_basic_string(multiline: bool) -> str:
        nonlocal pos
        pos += 3 if multiline else 1
        if multiline:
            if text.startswith("\r\n", pos):
                pos += 2
            elif pos < n and text[pos] == "\n":
                pos += 1
        out: List[str] = []
        while pos < n:
            if multiline and text.startswith('"""', pos):
                q_end = pos
                while q_end < n and text[q_end] == '"':
                    q_end += 1
                count = q_end - pos
                if count > 5:
                    raise ValueError("invalid multiline basic string delimiter")
                out.append('"' * (count - 3))
                pos = q_end
                return "".join(out)
            ch = text[pos]
            if not multiline and ch == '"':
                pos += 1
                return "".join(out)
            if not multiline and ch in ("\n", "\r"):
                raise ValueError("unterminated basic string")
            if ch == "\\":
                pos += 1
                if pos >= n:
                    raise ValueError("unterminated escape sequence")
                esc = text[pos]
                if multiline and esc in (" ", "\t", "\r", "\n"):
                    while pos < n and text[pos] in (" ", "\t"):
                        pos += 1
                    if pos >= n or text[pos] not in ("\r", "\n"):
                        raise ValueError("invalid line-ending backslash")
                    while pos < n and text[pos] in (" ", "\t", "\r", "\n"):
                        pos += 1
                elif esc in _TOML_ESCAPES:
                    out.append(_TOML_ESCAPES[esc])
                    pos += 1
                elif esc in ("u", "U"):
                    width = 4 if esc == "u" else 8
                    hex_part = text[pos + 1:pos + 1 + width]
                    if len(hex_part) != width:
                        raise ValueError("short unicode escape")
                    out.append(chr(int(hex_part, 16)))
                    pos += 1 + width
                else:
                    raise ValueError(f"invalid TOML escape: \\{esc}")
            else:
                out.append(ch)
                pos += 1
        raise ValueError("unterminated basic string")

    def parse_literal_string(multiline: bool) -> str:
        nonlocal pos
        pos += 3 if multiline else 1
        if multiline:
            if text.startswith("\r\n", pos):
                pos += 2
            elif pos < n and text[pos] == "\n":
                pos += 1
        out: List[str] = []
        while pos < n:
            if multiline and text.startswith("'''", pos):
                q_end = pos
                while q_end < n and text[q_end] == "'":
                    q_end += 1
                count = q_end - pos
                if count > 5:
                    raise ValueError("invalid multiline literal string delimiter")
                out.append("'" * (count - 3))
                pos = q_end
                return "".join(out)
            ch = text[pos]
            if not multiline and ch == "'":
                pos += 1
                return "".join(out)
            if not multiline and ch in ("\n", "\r"):
                raise ValueError("unterminated literal string")
            out.append(ch)
            pos += 1
        raise ValueError("unterminated literal string")

    def parse_key_segment() -> str:
        nonlocal pos
        skip_ws_inline()
        if pos >= n:
            raise ValueError("expected TOML key")
        if text[pos] == '"':
            return parse_basic_string(False)
        if text[pos] == "'":
            return parse_literal_string(False)
        hit = _TOML_BARE_KEY_RE.match(text, pos)
        if hit is None:
            raise ValueError("invalid TOML key")
        pos = hit.end()
        return hit.group(0)

    def parse_dotted_key() -> List[str]:
        nonlocal pos
        parts = [parse_key_segment()]
        while True:
            skip_ws_inline()
            if pos < n and text[pos] == ".":
                pos += 1
                parts.append(parse_key_segment())
            else:
                break
        return parts

    def parse_value(depth: int) -> Any:
        nonlocal pos
        if depth > 32:
            raise ValueError("TOML nesting too deep")
        if pos >= n:
            raise ValueError("expected TOML value")
        if text.startswith('"""', pos):
            return parse_basic_string(True)
        if text.startswith("'''", pos):
            return parse_literal_string(True)
        ch = text[pos]
        if ch == '"':
            return parse_basic_string(False)
        if ch == "'":
            return parse_literal_string(False)
        if ch == "[":
            pos += 1
            items: List[Any] = []
            while True:
                skip_ws_and_comments()
                if pos >= n:
                    raise ValueError("unterminated TOML array")
                if text[pos] == "]":
                    pos += 1
                    return items
                items.append(parse_value(depth + 1))
                skip_ws_and_comments()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "]":
                    pos += 1
                    return items
                raise ValueError("expected ',' or ']' in TOML array")
        if ch == "{":
            pos += 1
            tbl: Dict[str, Any] = {}
            while True:
                skip_ws_and_comments()
                if pos >= n:
                    raise ValueError("unterminated TOML inline table")
                if text[pos] == "}":
                    pos += 1
                    return tbl
                keys = parse_dotted_key()
                skip_ws_inline()
                if pos >= n or text[pos] != "=":
                    raise ValueError("expected '=' in TOML inline table")
                pos += 1
                skip_ws_inline()
                val = parse_value(depth + 1)
                _set_toml_path(tbl, keys, val)
                skip_ws_and_comments()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "}":
                    pos += 1
                    return tbl
                raise ValueError("expected ',' or '}' in TOML inline table")
        start = pos
        while pos < n and text[pos] not in ",]}#\r\n":
            pos += 1
        token = text[start:pos].strip()
        if not token:
            raise ValueError("empty TOML value")
        return token

    root: Dict[str, Any] = {}
    current: Dict[str, Any] = root
    try:
        while True:
            skip_ws_and_comments()
            if pos >= n:
                break
            if text.startswith("[[", pos):
                pos += 2
                keys = parse_dotted_key()
                skip_ws_inline()
                if not text.startswith("]]", pos):
                    raise ValueError("expected ']]' closing array table header")
                pos += 2
                parent = _ensure_toml_table(root, keys[:-1])
                arr = parent.get(keys[-1])
                if arr is None:
                    arr = []
                    parent[keys[-1]] = arr
                elif not isinstance(arr, list):
                    raise ValueError("cannot redefine non-array as array table")
                entry: Dict[str, Any] = {}
                arr.append(entry)
                current = entry
            elif text[pos] == "[":
                pos += 1
                keys = parse_dotted_key()
                skip_ws_inline()
                if pos >= n or text[pos] != "]":
                    raise ValueError("expected ']' closing table header")
                pos += 1
                current = _ensure_toml_table(root, keys)
            else:
                keys = parse_dotted_key()
                skip_ws_inline()
                if pos >= n or text[pos] != "=":
                    raise ValueError("expected '=' in TOML assignment")
                pos += 1
                skip_ws_inline()
                val = parse_value(0)
                _set_toml_path(current, keys, val)
            skip_ws_inline()
            if pos < n and text[pos] == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            if pos < n and text[pos] not in ("\r", "\n"):
                raise ValueError("unexpected trailing content in TOML line")
    except ValueError:
        return None
    return root


def _parse_toml(text: str) -> Optional[Dict[str, Any]]:
    """Parse TOML using stdlib ``tomllib`` on Python 3.11+ with fallback to ``_parse_toml_subset``."""
    if _tomllib is not None:
        if text.startswith("\ufeff"):
            text = text[1:]
        try:
            parsed = _tomllib.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None
    return _parse_toml_subset(text)


def _pyproject_pytest_ini_options(doc: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    tool = doc.get("tool")
    if not isinstance(tool, Mapping):
        return None
    pytest_tbl = tool.get("pytest")
    if not isinstance(pytest_tbl, Mapping):
        return None
    ini_opts = pytest_tbl.get("ini_options")
    return ini_opts if isinstance(ini_opts, Mapping) else None


def _pythonpath_entries_include(raw_pp: Any, norm_dir: str, *, config_dir: str = "") -> bool:
    norm_cfg_dir = ""
    if config_dir:
        if (
            "\x00" in config_dir
            or "\\" in config_dir
            or config_dir.startswith("/")
            or PureWindowsPath(config_dir).drive
        ):
            return False
        cleaned_cfg = posixpath.normpath(config_dir)
        if cleaned_cfg == ".." or cleaned_cfg.startswith("../") or cleaned_cfg.startswith("/"):
            return False
        norm_cfg_dir = "" if cleaned_cfg == "." else cleaned_cfg

    entries: List[str] = []
    if isinstance(raw_pp, str):
        entries = raw_pp.split()
    elif isinstance(raw_pp, list):
        for item in raw_pp:
            if isinstance(item, str):
                entries.append(item)
    for raw_entry in entries:
        entry = raw_entry.strip()
        if (
            not entry
            or "\x00" in entry
            or "\\" in entry
            or entry.startswith("/")
            or PureWindowsPath(entry).drive
        ):
            continue
        resolved = (
            posixpath.normpath(posixpath.join(norm_cfg_dir, entry))
            if norm_cfg_dir
            else posixpath.normpath(entry)
        )
        if resolved == norm_dir:
            return True
    return False


def _ancestor_dirs(rel_dir: str) -> List[str]:
    if not rel_dir or rel_dir == ".":
        return [""]
    parts = [seg for seg in rel_dir.split("/") if seg and seg != "."]
    dirs: List[str] = []
    for idx in range(len(parts), 0, -1):
        dirs.append("/".join(parts[:idx]))
    dirs.append("")
    return dirs


def _common_ancestor_dir(rel_dirs: Sequence[str]) -> str:
    if not rel_dirs:
        return ""
    split_dirs = [d.split("/") if d else [] for d in rel_dirs]
    prefix: List[str] = []
    for parts in zip(*split_dirs):
        if len(set(parts)) == 1:
            prefix.append(parts[0])
        else:
            break
    return "/".join(prefix)


def _normalize_pytest_target(raw_token: str) -> Optional[str]:
    """Normalize a pytest CLI target token to a repo-relative path (``""`` for repo root), or None if unsafe."""
    if not isinstance(raw_token, str):
        return None
    raw_path = raw_token.split("::", 1)[0]
    if not raw_path or "\x00" in raw_path or "\\" in raw_path:
        return None
    if raw_path.startswith("/") or PureWindowsPath(raw_path).drive:
        return None
    trimmed = raw_path.rstrip("/")
    if not trimmed:
        return None
    if ".." in trimmed.split("/"):
        return None
    norm = posixpath.normpath(trimmed)
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("/") or norm.startswith("../"):
        return None
    return norm


def _inspect_pytest_config(
    text: str,
    filename: str,
    norm_dir: str,
    *,
    config_dir: str = "",
) -> Optional[bool]:
    """Evaluate a candidate pytest config file under pytest's precedence rules.

    Returns ``None`` when ``filename`` does not contain the pytest section that
    activates it (so pytest continues searching lower-precedence files),
    ``True`` when it is the active config and its ``pythonpath`` includes
    ``norm_dir``, and ``False`` when it is the active config without ``norm_dir``.
    """
    if filename == "pyproject.toml":
        doc = _parse_toml(text)
        if doc is None:
            return False
        ini_opts = _pyproject_pytest_ini_options(doc)
        if ini_opts is None:
            return None
        return _pythonpath_entries_include(ini_opts.get("pythonpath"), norm_dir, config_dir=config_dir)

    if text.startswith("\ufeff"):
        text = text[1:]
    parser = configparser.ConfigParser(interpolation=None, allow_no_value=True, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return False if filename in ("pytest.ini", ".pytest.ini") else None

    if filename in ("pytest.ini", ".pytest.ini"):
        if not parser.has_section("pytest"):
            return False
        raw = parser.get("pytest", "pythonpath", fallback=None) or ""
        return _pythonpath_entries_include(raw, norm_dir, config_dir=config_dir)

    section = "pytest" if filename == "tox.ini" else "tool:pytest"
    if not parser.has_section(section):
        return None
    raw = parser.get(section, "pythonpath", fallback=None) or ""
    return _pythonpath_entries_include(raw, norm_dir, config_dir=config_dir)


def _git_base_has_python_src(
    git_cmd: str, repo_path: Any, base_sha: str, norm_dir: str, env: Any,
) -> Optional[bool]:
    """Return True if ``base_sha:<norm_dir>`` is a git tree containing at least one ``.py`` file."""
    try:
        probe = subprocess.run(
            [git_cmd, "-C", str(repo_path), "cat-file", "-t", f"{base_sha}:{norm_dir}"],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if probe.returncode != 0 or probe.stdout.strip() != "tree":
        return False
    try:
        ls_probe = subprocess.run(
            [git_cmd, "-C", str(repo_path), "ls-tree", "-r", "--name-only", f"{base_sha}:{norm_dir}"],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if ls_probe.returncode != 0:
        return None
    return any(line.endswith(".py") for line in ls_probe.stdout.splitlines())


def _git_base_pytest_dir_has_pythonpath(
    git_cmd: str,
    repo_path: Any,
    base_sha: str,
    rel_dir: str,
    norm_dir: str,
    env: Any,
) -> Optional[bool]:
    """Inspect a single directory in ``base_sha`` for an active pytest config.

    Returns ``None`` when ``rel_dir`` does not exist in ``base_sha`` or has no
    active pytest config (so pytest continues searching upward), ``True`` when
    its active config includes ``norm_dir`` in ``pythonpath``, and ``False``
    when its active config omits ``norm_dir`` or cannot be safely verified.
    """
    if rel_dir:
        try:
            dir_probe = subprocess.run(
                [git_cmd, "-C", str(repo_path), "ls-tree", str(base_sha), "--", rel_dir],
                env=env, capture_output=True, text=True, timeout=15, check=False,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        if dir_probe.returncode != 0:
            return False
        dir_lines = dir_probe.stdout.splitlines()
        if not dir_lines:
            return None
        if len(dir_lines) != 1:
            return False
        meta, sep, path_part = dir_lines[0].partition("\t")
        if not sep or path_part != rel_dir:
            return False
        parts = meta.split()
        if len(parts) < 2 or parts[0] != "040000" or parts[1] != "tree":
            return False
        tree_ref = f"{base_sha}:{rel_dir}"
    else:
        tree_ref = str(base_sha)

    try:
        listing = subprocess.run(
            [git_cmd, "-C", str(repo_path), "ls-tree", tree_ref],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if listing.returncode != 0:
        return False

    entries: Dict[str, Tuple[str, str]] = {}
    for line in listing.stdout.splitlines():
        meta, sep, name = line.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if len(parts) >= 2:
            entries[name] = (parts[0], parts[1])

    for name in _PYTEST_CONFIG_FILES:
        if name not in entries:
            continue
        mode, obj_type = entries[name]
        if mode not in ("100644", "100755") or obj_type != "blob":
            return False
        blob_ref = f"{base_sha}:{rel_dir}/{name}" if rel_dir else f"{base_sha}:{name}"
        try:
            blob = subprocess.run(
                [git_cmd, "-C", str(repo_path), "show", blob_ref],
                env=env, capture_output=True, timeout=15, check=False,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        if blob.returncode != 0 or len(blob.stdout) > _MAX_CONFIG_READ_BYTES:
            return False
        try:
            text = blob.stdout.decode("utf-8")
        except UnicodeDecodeError:
            return False
        verdict = _inspect_pytest_config(text, name, norm_dir, config_dir=rel_dir)
        if verdict is not None:
            return verdict
    return None


def _git_base_target_start_dir(
    git_cmd: str,
    repo_path: Any,
    base_sha: str,
    norm_target: str,
    env: Any,
) -> Optional[str]:
    """Return the repo-relative starting directory for pytest config discovery on ``norm_target``, or None if unsafe."""
    if not norm_target:
        return ""
    try:
        probe = subprocess.run(
            [git_cmd, "-C", str(repo_path), "ls-tree", str(base_sha), "--", norm_target],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if probe.returncode != 0:
        return None
    lines = probe.stdout.splitlines()
    if not lines:
        return posixpath.dirname(norm_target)
    if len(lines) != 1:
        return None
    meta, sep, path_part = lines[0].partition("\t")
    if not sep or path_part != norm_target:
        return None
    parts = meta.split()
    if len(parts) < 2:
        return None
    mode, obj_type = parts[0], parts[1]
    if mode == "120000":
        return None
    if obj_type == "tree":
        return norm_target
    if obj_type == "blob":
        return posixpath.dirname(norm_target)
    return None


def _git_base_pytest_has_pythonpath_for_targets(
    git_cmd: str,
    repo_path: Any,
    base_sha: str,
    targets: Sequence[str],
    norm_dir: str,
    env: Any,
    dir_cache: Dict[str, Optional[bool]],
) -> bool:
    """Return True only when the effective pytest config in ``base_sha`` for ``targets`` includes ``norm_dir``."""
    def _resolve_from_dir(start_dir: str) -> bool:
        for cur_dir in _ancestor_dirs(start_dir):
            if cur_dir not in dir_cache:
                dir_cache[cur_dir] = _git_base_pytest_dir_has_pythonpath(
                    git_cmd, repo_path, base_sha, cur_dir, norm_dir, env
                )
            verdict = dir_cache[cur_dir]
            if verdict is not None:
                return verdict
        return False

    if not targets:
        return _resolve_from_dir("")

    target_dirs: List[str] = []
    for raw_target in targets:
        norm_target = _normalize_pytest_target(raw_target)
        if norm_target is None:
            return False
        start_dir = _git_base_target_start_dir(git_cmd, repo_path, base_sha, norm_target, env)
        if start_dir is None:
            return False
        target_dirs.append(start_dir)

    common_dir = _common_ancestor_dir(target_dirs)
    return _resolve_from_dir(common_dir)


_PYTEST_SHORT_BOOL_OPTS = frozenset({"v", "q", "x", "s", "l", "V", "h"})
_PYTEST_SHORT_VALUE_OPTS = frozenset({"k", "m", "r", "W", "p", "n"})
_PYTEST_LONG_VALUE_OPTS = frozenset({
    "--maxfail",
    "--tb",
    "--capture",
    "--show-capture",
    "--junitxml",
    "--junit-prefix",
    "--ignore",
    "--ignore-glob",
    "--deselect",
    "--confcutdir",
    "--basetemp",
    "--durations",
    "--durations-min",
    "--import-mode",
    "--color",
    "--code-highlight",
    "--log-level",
    "--log-format",
    "--log-date-format",
    "--log-cli-level",
    "--log-cli-format",
    "--log-cli-date-format",
    "--log-file",
    "--log-file-level",
    "--log-file-format",
    "--log-file-date-format",
    "--pythonwarnings",
    "--assert",
    "--lfnf",
    "--last-failed-no-failures",
    "--cache-show",
    "--verbosity",
    "--numprocesses",
})
_SHELL_CONTROL_TOKENS = frozenset({"&&", "||", ";", "|", "&"})


def _parse_pytest_config_overrides(
    tail: Sequence[str],
) -> Tuple[bool, Optional[str], Optional[str], Optional[str], List[str]]:
    """Parse pytest CLI args for config overrides and positional target paths affecting ``pythonpath``.

    Returns ``(invalid, rootdir, config_file, override_pythonpath, targets)`` for
    the pytest invocation tokens up to any shell control operator.
    """
    rootdir: Optional[str] = None
    config_file: Optional[str] = None
    override_pythonpath: Optional[str] = None
    targets: List[str] = []

    def _record_override(raw_opt: str) -> bool:
        nonlocal override_pythonpath
        key, sep, value = raw_opt.partition("=")
        if not sep:
            return False
        if key.strip().lower() == "pythonpath":
            override_pythonpath = value
        return True

    idx = 0
    n = len(tail)
    while idx < n:
        tok = tail[idx]
        if tok in _SHELL_CONTROL_TOKENS:
            break
        if tok == "--":
            idx += 1
            while idx < n:
                pos_tok = tail[idx]
                if pos_tok in _SHELL_CONTROL_TOKENS:
                    break
                if pos_tok.endswith((";", "&", "|")):
                    cleaned = pos_tok.rstrip(";&|")
                    if cleaned:
                        targets.append(cleaned)
                    break
                targets.append(pos_tok)
                idx += 1
            break
        if tok.startswith("--"):
            if tok == "--pyargs":
                return True, rootdir, config_file, override_pythonpath, targets
            if tok == "--config-file":
                if idx + 1 >= n or tail[idx + 1] in _SHELL_CONTROL_TOKENS:
                    return True, rootdir, config_file, override_pythonpath, targets
                config_file = tail[idx + 1]
                idx += 2
                continue
            if tok.startswith("--config-file="):
                config_file = tok[len("--config-file="):]
                idx += 1
                continue
            if tok == "--override-ini":
                if idx + 1 >= n or tail[idx + 1] in _SHELL_CONTROL_TOKENS:
                    return True, rootdir, config_file, override_pythonpath, targets
                if not _record_override(tail[idx + 1]):
                    return True, rootdir, config_file, override_pythonpath, targets
                idx += 2
                continue
            if tok.startswith("--override-ini="):
                if not _record_override(tok[len("--override-ini="):]):
                    return True, rootdir, config_file, override_pythonpath, targets
                idx += 1
                continue
            if tok == "--rootdir":
                if idx + 1 >= n or tail[idx + 1] in _SHELL_CONTROL_TOKENS:
                    return True, rootdir, config_file, override_pythonpath, targets
                rootdir = tail[idx + 1]
                idx += 2
                continue
            if tok.startswith("--rootdir="):
                rootdir = tok[len("--rootdir="):]
                idx += 1
                continue
            if tok in _PYTEST_LONG_VALUE_OPTS:
                if idx + 1 >= n or tail[idx + 1] in _SHELL_CONTROL_TOKENS:
                    return True, rootdir, config_file, override_pythonpath, targets
                idx += 2
                continue
            idx += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            pos = 1
            consumed_next = False
            while pos < len(tok):
                flag = tok[pos]
                rest = tok[pos + 1:]
                if flag == "c":
                    if rest:
                        config_file = rest
                    else:
                        if idx + 1 >= n or tail[idx + 1] in _SHELL_CONTROL_TOKENS:
                            return True, rootdir, config_file, override_pythonpath, targets
                        config_file = tail[idx + 1]
                        consumed_next = True
                    break
                if flag == "o":
                    if rest:
                        opt_val = rest
                    else:
                        if idx + 1 >= n or tail[idx + 1] in _SHELL_CONTROL_TOKENS:
                            return True, rootdir, config_file, override_pythonpath, targets
                        opt_val = tail[idx + 1]
                        consumed_next = True
                    if not _record_override(opt_val):
                        return True, rootdir, config_file, override_pythonpath, targets
                    break
                if flag in _PYTEST_SHORT_VALUE_OPTS:
                    if not rest and idx + 1 < n and tail[idx + 1] not in _SHELL_CONTROL_TOKENS:
                        consumed_next = True
                    break
                if flag in _PYTEST_SHORT_BOOL_OPTS:
                    pos += 1
                    continue
                break
            idx += 2 if consumed_next else 1
            continue
        if tok.endswith((";", "&", "|")):
            cleaned = tok.rstrip(";&|")
            if cleaned:
                targets.append(cleaned)
            break
        targets.append(tok)
        idx += 1

    return False, rootdir, config_file, override_pythonpath, targets


def _git_base_explicit_pytest_config_has_pythonpath(
    git_cmd: str, repo_path: Any, base_sha: str, config_name: str, norm_dir: str, env: Any,
) -> bool:
    """Return True only when a regular root blob ``base_sha:<config_name>`` configures ``pythonpath`` with ``norm_dir``."""
    try:
        entry = subprocess.run(
            [git_cmd, "-C", str(repo_path), "ls-tree", str(base_sha), "--", config_name],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if entry.returncode != 0:
        return False
    lines = entry.stdout.splitlines()
    if len(lines) != 1:
        return False
    meta, sep, path_part = lines[0].partition("\t")
    if not sep or path_part != config_name:
        return False
    parts = meta.split()
    if len(parts) < 2 or parts[0] not in ("100644", "100755") or parts[1] != "blob":
        return False
    try:
        blob = subprocess.run(
            [git_cmd, "-C", str(repo_path), "show", f"{base_sha}:{config_name}"],
            env=env, capture_output=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if blob.returncode != 0 or len(blob.stdout) > _MAX_CONFIG_READ_BYTES:
        return False
    try:
        text = blob.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return False
    cfg_dir = posixpath.dirname(config_name)
    cfg_base = posixpath.basename(config_name)
    if cfg_base in _PYTEST_CONFIG_FILES:
        return _inspect_pytest_config(text, cfg_base, norm_dir, config_dir=cfg_dir) is True
    if cfg_base.endswith(".ini"):
        return _inspect_pytest_config(text, "pytest.ini", norm_dir, config_dir=cfg_dir) is True
    return False


def _pytest_candidate_has_pythonpath(
    tail: Sequence[str],
    git_cmd: str,
    repo_path: Any,
    base_sha: str,
    norm_dir: str,
    env: Any,
    dir_config_cache: Dict[str, Optional[bool]],
) -> bool:
    """Evaluate whether a single pytest invocation effectively configures ``pythonpath`` with ``norm_dir``."""
    invalid, rootdir, config_file, override_pythonpath, targets = _parse_pytest_config_overrides(tail)
    if invalid:
        return False
    if rootdir is not None:
        raw_rd = rootdir.strip()
        if (
            not raw_rd
            or "\x00" in raw_rd
            or "\\" in raw_rd
            or raw_rd.startswith("/")
            or PureWindowsPath(raw_rd).drive
            or posixpath.normpath(raw_rd) != "."
        ):
            return False
    norm_cfg: Optional[str] = None
    if config_file is not None:
        norm_cfg = _normalize_repo_path(config_file)
        if norm_cfg is None or posixpath.dirname(norm_cfg) != "":
            return False
    if override_pythonpath is not None:
        return _pythonpath_entries_include(override_pythonpath, norm_dir)
    if norm_cfg is not None:
        return _git_base_explicit_pytest_config_has_pythonpath(
            git_cmd, repo_path, base_sha, norm_cfg, norm_dir, env
        )
    return _git_base_pytest_has_pythonpath_for_targets(
        git_cmd, repo_path, base_sha, targets, norm_dir, env, dir_config_cache
    )


_VENV_DIR_SEGMENTS = frozenset({".venv", "venv"})


def _is_venv_pytest_command(command: Any) -> bool:
    """Return True when a plain pytest verify command invokes an interpreter/pytest inside a virtualenv."""
    if not isinstance(command, str):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    index = 0
    while index < len(words) and _VERIFY_ENV_WORD_RE.fullmatch(words[index]):
        index += 1
    if index >= len(words):
        return False
    raw_exe = words[index]
    if "/" not in raw_exe:
        return False
    parts = [seg for seg in raw_exe.replace("\\", "/").split("/") if seg and seg != "."]
    return any(seg in _VENV_DIR_SEGMENTS for seg in parts[:-1])


def _git_base_has_editable_python_package(
    git_cmd: str, repo_path: Any, base_sha: str, env: Any,
) -> bool:
    """Return True if ``base_sha`` defines an installable/editable Python package (PEP 517/518 or setup.py)."""
    try:
        listing = subprocess.run(
            [git_cmd, "-C", str(repo_path), "ls-tree", str(base_sha), "--", "pyproject.toml", "setup.py"],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if listing.returncode != 0:
        return False
    entries: Dict[str, Tuple[str, str]] = {}
    for line in listing.stdout.splitlines():
        meta, sep, name = line.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if len(parts) >= 2:
            entries[name] = (parts[0], parts[1])
    setup_meta = entries.get("setup.py")
    if setup_meta is not None and setup_meta[0] in ("100644", "100755") and setup_meta[1] == "blob":
        return True
    pyproj_meta = entries.get("pyproject.toml")
    if pyproj_meta is None or pyproj_meta[0] not in ("100644", "100755") or pyproj_meta[1] != "blob":
        return False
    try:
        blob = subprocess.run(
            [git_cmd, "-C", str(repo_path), "show", f"{base_sha}:pyproject.toml"],
            env=env, capture_output=True, timeout=15, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if blob.returncode != 0 or len(blob.stdout) > _MAX_CONFIG_READ_BYTES:
        return False
    try:
        text = blob.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return False
    doc = _parse_toml(text)
    if not isinstance(doc, Mapping):
        return False
    build_sys = doc.get("build-system")
    return isinstance(build_sys, Mapping) and (
        bool(build_sys.get("build-backend")) or bool(build_sys.get("requires"))
    )


def check_verify_commands(
    pinned,
    git_cmd,
    repo_path,
    base_sha,
    env=None,
    *,
    require_pythonpath_src: Optional[bool] = None,
    pythonpath_dir: str = "src",
):
    """Refuse final Python verify commands that cannot import from the base commit's ``src`` folder.

    ``pinned`` is the ``pin_run_policy`` result and is returned unchanged.  The
    folder is read from the pinned base commit and only enforced when it is a
    tree containing Python modules (``*.py``); non-Python commands (Node, Swift,
    etc.) and non-``src`` Python repositories pass through unchanged.  When git
    cannot answer, every command passes.
    """
    if require_pythonpath_src is not None and type(require_pythonpath_src) is not bool:
        raise ValueError("require_pythonpath_src must be a bool or None")
    norm_dir = _normalize_pythonpath_dir(pythonpath_dir)
    if require_pythonpath_src is False:
        return pinned

    commands = pinned[2]
    candidates: List[Tuple[int, str, List[str], Any]] = []
    for pos, cmd in enumerate(commands, start=1):
        parsed = _parse_python_test_verify(cmd, pythonpath_dir=norm_dir)
        if parsed is not None and parsed[1]:
            candidates.append((pos, parsed[0], parsed[2], cmd))
    if not candidates:
        return pinned

    def _refuse(position: int) -> None:
        if norm_dir == "src":
            detail = "the base commit keeps its packages under src, so the command needs PYTHONPATH=src in front"
        else:
            detail = f"the base commit keeps its packages under {norm_dir}, so the command needs PYTHONPATH={norm_dir} in front"
        exc = ValueError(
            f"preflight: verify command at position {position} refused ({VERIFY_MISSING_PYTHONPATH_SRC}): {detail}"
        )
        exc.code = VERIFY_MISSING_PYTHONPATH_SRC  # type: ignore[attr-defined]
        raise exc

    if require_pythonpath_src is True:
        _refuse(candidates[0][0])

    if repo_path is None or base_sha is None:
        workro_candidates = [
            pos for pos, kind, tail, _ in candidates
            if kind == "unittest" and any(_WORKRO_TEST_MOD_RE.fullmatch(arg) for arg in tail)
        ]
        if workro_candidates:
            _refuse(workro_candidates[0])
        return pinned

    if _git_base_has_python_src(git_cmd, repo_path, base_sha, norm_dir, env) is not True:
        return pinned

    if any(kind == "pytest" for _, kind, _, _ in candidates):
        dir_config_cache: Dict[str, Optional[bool]] = {}
        editable_pkg: Optional[bool] = None
        remaining: List[Tuple[int, str, List[str], Any]] = []
        for pos, kind, tail, raw_cmd in candidates:
            if kind != "pytest":
                remaining.append((pos, kind, tail, raw_cmd))
                continue
            exempt = _is_venv_pytest_command(raw_cmd)
            if not exempt:
                if editable_pkg is None:
                    editable_pkg = _git_base_has_editable_python_package(git_cmd, repo_path, base_sha, env)
                exempt = editable_pkg
            if not exempt:
                exempt = _pytest_candidate_has_pythonpath(
                    tail,
                    git_cmd,
                    repo_path,
                    base_sha,
                    norm_dir,
                    env,
                    dir_config_cache,
                )
            if not exempt:
                remaining.append((pos, kind, tail, raw_cmd))
        candidates = remaining
        if not candidates:
            return pinned

    _refuse(candidates[0][0])
    return pinned


_SAFE_VERIFY_PATH_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
_SAFE_XCODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SWIFT_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_PYTHON_MANIFESTS = frozenset({"pyproject.toml", "pytest.ini", ".pytest.ini", "setup.cfg", "setup.py", "tox.ini"})
_NODE_SOURCE_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"})
_NODE_TEST_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs")
_NODE_SKIP_DIRS = frozenset({"node_modules", "dist", "build", ".next", "coverage"})
_SWIFT_SOURCE_EXTS = frozenset({".swift", ".m", ".mm", ".h", ".c", ".cpp", ".xcconfig", ".plist", ".storyboard", ".xib"})


def _normalize_repo_path(raw_path: Any) -> Optional[str]:
    """Normalize a repo-relative POSIX path, rejecting absolute paths, '..' and drive prefixes."""
    if type(raw_path) is not str:
        return None
    if not raw_path or "\x00" in raw_path or "\\" in raw_path:
        return None
    if raw_path.startswith("/") or raw_path.endswith("/"):
        return None
    if PureWindowsPath(raw_path).drive:
        return None
    if ".." in raw_path.split("/"):
        return None
    norm = posixpath.normpath(raw_path)
    if norm in (".", "..") or norm.startswith("/") or norm.startswith("../"):
        return None
    return norm


def _normalize_py_path(raw_path: Any) -> Optional[str]:
    """Normalize a repo-relative POSIX .py path, rejecting absolute paths, '..' and non-.py files."""
    norm = _normalize_repo_path(raw_path)
    if norm is None or not norm.endswith(".py"):
        return None
    return norm


def _is_safe_verify_arg_path(norm: str) -> bool:
    """Whether a normalized repo-relative path is safe to pass as a plain CLI argument."""
    if not norm or _has_glob(norm):
        return False
    if not _SAFE_VERIFY_PATH_RE.fullmatch(norm):
        return False
    return not any(seg.startswith("-") for seg in norm.split("/"))


def _safe_checkout_file(root: Path, rel: str) -> Optional[Path]:
    candidate = root / rel
    try:
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and candidate.is_file():
            return candidate
    except (OSError, RuntimeError):
        return None
    return None


def _safe_checkout_dir(root: Path, rel: str) -> Optional[Path]:
    candidate = root / rel
    try:
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and candidate.is_dir():
            return candidate
    except (OSError, RuntimeError):
        return None
    return None


def _read_safe_checkout_text(root: Path, rel: str) -> Optional[str]:
    path = _safe_checkout_file(root, rel)
    if path is None:
        return None
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return None
        return sys_io.read_regular_nofollow(resolved, max_bytes=_MAX_CONFIG_READ_BYTES).decode("utf-8")
    except (OSError, RuntimeError, UnicodeError):
        return None


def _checkout_has_python_src(root: Path) -> bool:
    src_dir = _safe_checkout_dir(root, "src")
    if src_dir is None:
        return False
    try:
        for path in src_dir.rglob("*.py"):
            try:
                if path.is_file() and path.resolve().is_relative_to(root):
                    return True
            except (OSError, RuntimeError):
                continue
    except (OSError, RuntimeError):
        return False
    return False


def _checkout_has_python_layout(root: Path) -> bool:
    for rel in (*_PYTHON_MANIFESTS, "conftest.py"):
        if _safe_checkout_file(root, rel) is not None:
            return True
    try:
        for entry in root.iterdir():
            try:
                resolved = entry.resolve()
                if not resolved.is_relative_to(root):
                    continue
                if entry.is_file() and entry.name.endswith(".py"):
                    return True
                if entry.is_dir() and entry.name not in _NODE_SKIP_DIRS and not entry.name.startswith("."):
                    for child in entry.iterdir():
                        try:
                            if child.is_file() and child.name.endswith(".py") and child.resolve().is_relative_to(root):
                                return True
                        except (OSError, RuntimeError):
                            continue
            except (OSError, RuntimeError):
                continue
    except (OSError, RuntimeError):
        return False
    return False


def _req_names_pytest(req: Any) -> bool:
    if not isinstance(req, str):
        return False
    hit = re.match(r"^\s*([A-Za-z0-9_.-]+)", req)
    if not hit:
        return False
    return hit.group(1).lower().replace("_", "-") == "pytest"


def _pyproject_declares_pytest(text: str) -> bool:
    doc = _parse_toml(text)
    if doc is None:
        return False
    tool = doc.get("tool")
    if isinstance(tool, Mapping):
        if isinstance(tool.get("pytest"), Mapping):
            return True
        poetry = tool.get("poetry")
        if isinstance(poetry, Mapping):
            for key in ("dependencies", "dev-dependencies"):
                tbl = poetry.get(key)
                if isinstance(tbl, Mapping) and any(str(k).lower() == "pytest" for k in tbl):
                    return True
            groups = poetry.get("group")
            if isinstance(groups, Mapping):
                for grp in groups.values():
                    deps = grp.get("dependencies") if isinstance(grp, Mapping) else None
                    if isinstance(deps, Mapping) and any(str(k).lower() == "pytest" for k in deps):
                        return True
    project = doc.get("project")
    if isinstance(project, Mapping):
        deps = project.get("dependencies")
        if isinstance(deps, list) and any(_req_names_pytest(item) for item in deps):
            return True
        opt = project.get("optional-dependencies")
        if isinstance(opt, Mapping):
            for items in opt.values():
                if isinstance(items, list) and any(_req_names_pytest(item) for item in items):
                    return True
    dep_groups = doc.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for items in dep_groups.values():
            if isinstance(items, list) and any(_req_names_pytest(item) for item in items):
                return True
    return False


def _checkout_pytest_dir_has_pythonpath(
    root: Path,
    rel_dir: str,
    norm_dir: str = "src",
) -> Optional[bool]:
    """Inspect a single checkout directory inside ``root`` for an active pytest config."""
    if rel_dir:
        candidate_dir = root / rel_dir
        if not os.path.lexists(candidate_dir):
            return None
        if _safe_checkout_dir(root, rel_dir) is None:
            return False
    for name in _PYTEST_CONFIG_FILES:
        rel_file = f"{rel_dir}/{name}" if rel_dir else name
        candidate_file = root / rel_file
        if not os.path.lexists(candidate_file):
            continue
        if _safe_checkout_file(root, rel_file) is None:
            return False
        text = _read_safe_checkout_text(root, rel_file)
        if text is None:
            return False
        verdict = _inspect_pytest_config(text, name, norm_dir, config_dir=rel_dir)
        if verdict is not None:
            return verdict
    return None


def _checkout_pytest_has_pythonpath_for_targets(
    root: Path,
    targets: Sequence[str],
    norm_dir: str = "src",
) -> bool:
    """Return True only when the effective pytest config for ``targets`` includes ``norm_dir``."""
    cache: Dict[str, Optional[bool]] = {}

    def _resolve_from_dir(start_dir: str) -> bool:
        for cur_dir in _ancestor_dirs(start_dir):
            if cur_dir not in cache:
                cache[cur_dir] = _checkout_pytest_dir_has_pythonpath(root, cur_dir, norm_dir)
            verdict = cache[cur_dir]
            if verdict is not None:
                return verdict
        return False

    if not targets:
        return _resolve_from_dir("")

    target_dirs: List[str] = []
    for raw_target in targets:
        norm_target = _normalize_pytest_target(raw_target)
        if norm_target is None:
            return False
        if not norm_target:
            target_dirs.append("")
            continue
        candidate = root / norm_target
        if os.path.lexists(candidate):
            if _safe_checkout_dir(root, norm_target) is not None:
                target_dirs.append(norm_target)
                continue
            if _safe_checkout_file(root, norm_target) is None:
                return False
        target_dirs.append(posixpath.dirname(norm_target))

    common_dir = _common_ancestor_dir(target_dirs)
    return _resolve_from_dir(common_dir)


def _checkout_pytest_info(root: Path, test_imports: Mapping[str, Set[str]]) -> Tuple[bool, bool]:
    """Return ``(uses_pytest, configures_src_pythonpath)`` for a repository checkout."""
    uses_pytest = False
    for marker in (
        "pytest.ini",
        ".pytest.ini",
        "conftest.py",
        "tests/pytest.ini",
        "tests/.pytest.ini",
        "tests/conftest.py",
        "test/pytest.ini",
        "test/.pytest.ini",
        "test/conftest.py",
    ):
        if _safe_checkout_file(root, marker) is not None:
            uses_pytest = True
            break

    config_texts: Dict[str, Optional[str]] = {}
    for name in _PYTEST_CONFIG_FILES:
        if _safe_checkout_file(root, name) is not None:
            config_texts[name] = _read_safe_checkout_text(root, name)

    pyproject_text = config_texts.get("pyproject.toml")
    if pyproject_text is not None and _pyproject_declares_pytest(pyproject_text):
        uses_pytest = True

    for ini_name, section in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        ini_text = config_texts.get(ini_name)
        if ini_text is None:
            continue
        if ini_text.startswith("\ufeff"):
            ini_text = ini_text[1:]
        parser = configparser.ConfigParser(interpolation=None, allow_no_value=True, strict=False)
        try:
            parser.read_string(ini_text)
        except configparser.Error:
            continue
        if parser.has_section(section):
            uses_pytest = True

    has_src_pp = _checkout_pytest_dir_has_pythonpath(root, "", "src") is True

    if not uses_pytest and any("pytest.py" in sources for sources in test_imports.values()):
        uses_pytest = True

    return uses_pytest, has_src_pp


def _checkout_extra_test_imports(root: Path, dirname: str) -> Dict[str, Set[str]]:
    """Index Python tests under a secondary directory (e.g. ``test/``) safely inside ``root``."""
    imports: Dict[str, Set[str]] = {}
    target_dir = _safe_checkout_dir(root, dirname)
    if target_dir is None:
        return imports
    for path in sorted(target_dir.rglob("*.py")):
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            continue
        if not resolved.is_relative_to(root) or not path.is_file():
            continue
        relative = path.relative_to(root)
        try:
            with tokenize.open(path) as test_file:
                tree = ast.parse(test_file.read())
        except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError):
            continue
        imports[relative.as_posix()] = _imported_source_paths(tree, relative)
    return imports


def _is_pytest_test_file(norm: str) -> bool:
    if not norm.endswith(".py") or not _is_safe_verify_arg_path(norm):
        return False
    parts = norm.split("/")
    if "__pycache__" in parts:
        return False
    base = parts[-1]
    if base in ("__init__.py", "conftest.py"):
        return False
    return base.startswith("test_") or base.endswith("_test.py")


def _is_python_relevant_path(norm: str) -> bool:
    if norm.endswith(".py"):
        return True
    return posixpath.basename(norm) in _PYTHON_MANIFESTS


def _is_node_relevant_path(norm: str) -> bool:
    base = posixpath.basename(norm)
    if base in ("package.json", "tsconfig.json"):
        return True
    if base.startswith(("tsconfig.", "vitest.config.", "jest.config.", "vite.config.")):
        return True
    _, ext = posixpath.splitext(base)
    return ext.lower() in _NODE_SOURCE_EXTS


def _is_js_test_file(norm: str) -> bool:
    if not _is_safe_verify_arg_path(norm):
        return False
    parts = norm.split("/")
    if any(seg in _NODE_SKIP_DIRS for seg in parts):
        return False
    base = parts[-1]
    stem, ext = posixpath.splitext(base)
    if ext.lower() not in _NODE_TEST_EXTS:
        return False
    if stem.endswith((".test", ".spec")):
        return True
    return "__tests__" in parts[:-1]


def _find_node_companion_tests(root: Path, norm: str) -> Set[str]:
    found: Set[str] = set()
    if _has_glob(norm):
        return found
    parts = norm.split("/")
    if any(seg in _NODE_SKIP_DIRS for seg in parts):
        return found
    parent = posixpath.dirname(norm)
    base = parts[-1]
    stem, ext = posixpath.splitext(base)
    if ext.lower() not in _NODE_SOURCE_EXTS or not stem:
        return found

    search_dirs: List[str] = []
    if parent:
        search_dirs.append(parent)
        search_dirs.append(f"{parent}/__tests__")
    else:
        search_dirs.append("")
        search_dirs.append("__tests__")
    for test_root in ("tests", "test"):
        search_dirs.append(test_root)
        if parent == "src":
            continue
        if parent.startswith("src/"):
            sub = parent[4:]
            search_dirs.append(f"{test_root}/{sub}")

    seen_dirs: Set[str] = set()
    for directory in search_dirs:
        if directory in seen_dirs:
            continue
        seen_dirs.add(directory)
        prefix = f"{directory}/" if directory else ""
        for suffix in (".test", ".spec"):
            for test_ext in _NODE_TEST_EXTS:
                candidate = f"{prefix}{stem}{suffix}{test_ext}"
                if _is_safe_verify_arg_path(candidate) and _safe_checkout_file(root, candidate) is not None:
                    found.add(candidate)
    return found


_NODE_SCRIPT_SHELL_META_RE = re.compile(r"[;&|`$<>()\n\r*?{}~]")
_PLAIN_VITEST_SCRIPTS = frozenset({
    ("vitest",),
    ("vitest", "run"),
    ("npx", "vitest"),
    ("npx", "vitest", "run"),
    ("pnpm", "vitest"),
    ("pnpm", "vitest", "run"),
    ("pnpm", "exec", "vitest"),
    ("pnpm", "exec", "vitest", "run"),
    ("yarn", "vitest"),
    ("yarn", "vitest", "run"),
    ("bunx", "vitest"),
    ("bunx", "vitest", "run"),
})
_PLAIN_JEST_SCRIPTS = frozenset({
    ("jest",),
    ("npx", "jest"),
    ("pnpm", "jest"),
    ("pnpm", "exec", "jest"),
    ("yarn", "jest"),
    ("bunx", "jest"),
})


def _plain_node_test_script_runner(test_script: str) -> Optional[str]:
    """Classify an unadorned Node test script that can safely accept targeted test paths.

    Returns ``None`` when the script configures runtime setup, extra flags,
    environment variables, shell operators, or custom arguments so callers fall
    back to the package-manager test command intact.
    """
    stripped = test_script.strip()
    if not stripped or _NODE_SCRIPT_SHELL_META_RE.search(stripped):
        return None
    try:
        tokens = tuple(shlex.split(stripped, posix=True))
    except ValueError:
        return None
    if tokens in _PLAIN_VITEST_SCRIPTS:
        return "vitest"
    if tokens in _PLAIN_JEST_SCRIPTS:
        return "jest"
    if tokens == ("node", "--test"):
        return "node_test"
    if tokens == ("bun", "test"):
        return "bun_test"
    return None


def _suggest_node_verify(allowed_paths: Sequence[str], root: Path) -> List[str]:
    pkg_text = _read_safe_checkout_text(root, "package.json")
    if pkg_text is None:
        return []
    try:
        pkg = json.loads(pkg_text)
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(pkg, Mapping):
        return []
    if not any(_is_node_relevant_path(path) for path in allowed_paths):
        return []

    if _safe_checkout_file(root, "pnpm-lock.yaml") is not None:
        pm = "pnpm"
    elif _safe_checkout_file(root, "yarn.lock") is not None:
        pm = "yarn"
    elif _safe_checkout_file(root, "bun.lock") is not None or _safe_checkout_file(root, "bun.lockb") is not None:
        pm = "bun"
    else:
        pm = "npm"

    raw_scripts = pkg.get("scripts")
    scripts = raw_scripts if isinstance(raw_scripts, Mapping) else {}
    test_script = scripts.get("test") if isinstance(scripts.get("test"), str) else ""
    has_real_test = bool(test_script.strip()) and "no test specified" not in test_script.lower()
    has_test_hooks = any(
        isinstance(scripts.get(hook), str) and scripts[hook].strip()
        for hook in ("pretest", "posttest")
    )
    pm_test_cmd = "bun run test" if pm == "bun" else f"{pm} test"
    vitest_runner = {"pnpm": "pnpm exec vitest run", "yarn": "yarn vitest run", "bun": "bunx vitest run", "npm": "npx vitest run"}[pm]
    jest_runner = {"pnpm": "pnpm exec jest", "yarn": "yarn jest", "bun": "bunx jest", "npm": "npx jest"}[pm]

    deps: Set[str] = set()
    for key in ("dependencies", "devDependencies"):
        tbl = pkg.get(key)
        if isinstance(tbl, Mapping):
            deps.update(str(name) for name in tbl)

    is_vitest = (
        "vitest" in deps
        or "vitest" in test_script
        or any(_safe_checkout_file(root, f"vitest.config.{ext}") is not None for ext in ("ts", "js", "mts", "mjs", "cts", "cjs"))
    )
    is_jest = (not is_vitest) and (
        "jest" in deps
        or "jest" in test_script
        or any(_safe_checkout_file(root, f"jest.config.{ext}") is not None for ext in ("ts", "js", "mts", "mjs", "cts", "cjs", "json"))
    )

    targets: Set[str] = set()
    for path in allowed_paths:
        if _is_js_test_file(path):
            targets.add(path)
        else:
            targets.update(_find_node_companion_tests(root, path))

    if has_real_test:
        if targets and not has_test_hooks:
            target_args = " ".join(sorted(targets))
            plain_runner = _plain_node_test_script_runner(test_script)
            if plain_runner == "bun_test":
                return [f"bun test {target_args}"]
            if plain_runner == "vitest":
                return [f"{vitest_runner} {target_args}"]
            if plain_runner == "jest":
                return [f"{jest_runner} {target_args}"]
            if plain_runner == "node_test":
                return [f"node --test {target_args}"]
        return [pm_test_cmd]

    if targets:
        target_args = " ".join(sorted(targets))
        if pm == "bun" and not is_vitest and not is_jest:
            return [f"bun test {target_args}"]
        if is_vitest:
            return [f"{vitest_runner} {target_args}"]
        if is_jest:
            return [f"{jest_runner} {target_args}"]

    if is_vitest:
        return [vitest_runner]
    if is_jest:
        return [jest_runner]
    if isinstance(scripts.get("typecheck"), str) and scripts["typecheck"].strip():
        return [f"{pm} run typecheck"]
    if isinstance(scripts.get("build"), str) and scripts["build"].strip():
        return [f"{pm} run build"]
    if _safe_checkout_file(root, "tsconfig.json") is not None:
        runner = {"pnpm": "pnpm exec tsc --noEmit", "yarn": "yarn tsc --noEmit", "bun": "bunx tsc --noEmit", "npm": "npx tsc --noEmit"}[pm]
        return [runner]
    return []


def _is_swift_relevant_path(norm: str) -> bool:
    base = posixpath.basename(norm)
    if base in ("Package.swift", "Package.resolved"):
        return True
    if any(seg.endswith((".xcodeproj", ".xcworkspace")) for seg in norm.split("/")):
        return True
    _, ext = posixpath.splitext(base)
    return ext.lower() in _SWIFT_SOURCE_EXTS


def _safe_top_level_xcodeprojs(root: Path) -> List[Path]:
    found: List[Path] = []
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except (OSError, RuntimeError):
        return found
    for entry in entries:
        if not entry.name.endswith(".xcodeproj"):
            continue
        stem = entry.name[:-len(".xcodeproj")]
        if not _SAFE_XCODE_NAME_RE.fullmatch(stem):
            continue
        try:
            if entry.is_dir() and entry.resolve().is_relative_to(root):
                found.append(entry)
        except (OSError, RuntimeError):
            continue
    return found


def _find_xcode_scheme(root: Path, proj_dir: Path) -> str:
    schemes_dir = proj_dir / "xcshareddata" / "xcschemes"
    try:
        if schemes_dir.is_dir() and schemes_dir.resolve().is_relative_to(root):
            for entry in sorted(schemes_dir.iterdir(), key=lambda p: p.name):
                if not entry.name.endswith(".xcscheme"):
                    continue
                scheme = entry.name[:-len(".xcscheme")]
                if not _SAFE_XCODE_NAME_RE.fullmatch(scheme):
                    continue
                if entry.is_file() and entry.resolve().is_relative_to(root):
                    return scheme
    except (OSError, RuntimeError):
        pass
    return proj_dir.name[:-len(".xcodeproj")]


_SWIFT_DECL_MODIFIERS = frozenset({
    "public", "internal", "fileprivate", "private", "open", "final",
    "indirect", "nonisolated", "distributed", "package", "static", "class",
    "override", "mutating", "nonmutating", "async", "convenience",
    "required", "lazy", "weak", "unowned", "optional",
})
_SWIFT_DECL_KEYWORDS = frozenset({
    "class", "struct", "actor", "enum", "extension", "func", "protocol",
})
_SWIFT_NON_TYPE_AFTER_CLASS = frozenset({
    "func", "var", "let", "subscript", "init", "deinit",
})
_SWIFT_TEST_FUNC_RE = re.compile(r"\bfunc\s+test[A-Za-z0-9_]*\b")
_SWIFT_TEST_ATTR_RE = re.compile(r"@(?:Testing\.)?Test\b")


def _strip_swift_comments(text: str, *, mask_strings: bool = False) -> Optional[str]:
    """Strip Swift line/nested-block comments, optionally replacing string literals with spaces."""
    out: List[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
            if depth != 0:
                return None
            out.append(" ")
            continue
        if ch == "#" or ch == '"':
            hashes = 0
            j = i
            while j < n and text[j] == "#":
                hashes += 1
                j += 1
            if j < n and text[j] == '"':
                start = i
                multiline = text.startswith('"""', j)
                delim = ('"""' if multiline else '"') + ("#" * hashes)
                i = j + (3 if multiline else 1)
                esc_prefix = "\\" + ("#" * hashes)
                closed = False
                while i < n:
                    if text.startswith(delim, i):
                        i += len(delim)
                        closed = True
                        break
                    if not multiline and text[i] == "\n":
                        return None
                    if text.startswith(esc_prefix, i):
                        i += len(esc_prefix)
                        if i < n:
                            if mask_strings and text[i] == "\n":
                                out.append("\n")
                            i += 1
                        continue
                    if mask_strings and text[i] == "\n":
                        out.append("\n")
                    i += 1
                if not closed:
                    return None
                out.append(" " if mask_strings else text[start:i])
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _tokenize_swift_decl_header(header: str) -> List[Tuple[str, str]]:
    """Tokenize a comment/string-stripped Swift declaration header."""
    tokens: List[Tuple[str, str]] = []
    n = len(header)
    i = 0
    while i < n:
        ch = header[i]
        if ch in (" ", "\t", "\r"):
            i += 1
            continue
        if ch == "\n":
            tokens.append(("nl", "\n"))
            i += 1
            continue
        if ch == "@":
            j = i + 1
            while j < n and (header[j].isalnum() or header[j] in ("_", ".")):
                j += 1
            attr = header[i:j]
            k = j
            if k < n and header[k] == "(":
                depth = 1
                k += 1
                while k < n and depth > 0:
                    if header[k] == "(":
                        depth += 1
                    elif header[k] == ")":
                        depth -= 1
                    k += 1
                if depth != 0:
                    return []
            tokens.append(("attr", attr))
            i = k
            continue
        if ch == "(":
            depth = 1
            k = i + 1
            while k < n and depth > 0:
                if header[k] == "(":
                    depth += 1
                elif header[k] == ")":
                    depth -= 1
                k += 1
            if depth != 0:
                return []
            tokens.append(("paren", header[i:k]))
            i = k
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (header[j].isalnum() or header[j] == "_"):
                j += 1
            tokens.append(("word", header[i:j]))
            i = j
            continue
        tokens.append(("sym", ch))
        i += 1
    return tokens


def _parse_swift_decl_header(header: str) -> Optional[Tuple[str, str, bool, bool, bool]]:
    """Parse a top-level Swift block header into ``(kind, name, has_suite, has_test, inherits_xctestcase)``."""
    tokens = _tokenize_swift_decl_header(header)
    if not tokens:
        return None
    non_nl = [(idx, tok) for idx, tok in enumerate(tokens) if tok[0] != "nl"]
    if not non_nl:
        return None

    decl_pos: Optional[int] = None
    decl_kind = ""
    decl_name = ""
    name_pos = -1

    for pos_in_filtered in range(len(non_nl) - 1, -1, -1):
        tok_idx, (t_kind, t_val) = non_nl[pos_in_filtered]
        if t_kind != "word" or t_val not in _SWIFT_DECL_KEYWORDS:
            continue
        if pos_in_filtered > 0:
            prev_kind, prev_val = non_nl[pos_in_filtered - 1][1]
            if prev_kind == "sym" and prev_val in (":", ".", "="):
                continue
        if pos_in_filtered + 1 >= len(non_nl):
            continue
        next_idx, (next_kind, next_val) = non_nl[pos_in_filtered + 1]
        if t_val == "func":
            decl_pos = pos_in_filtered
            decl_kind = t_val
            decl_name = next_val if next_kind == "word" else ""
            name_pos = next_idx
            break
        if next_kind != "word":
            continue
        if t_val == "class" and next_val in _SWIFT_NON_TYPE_AFTER_CLASS:
            continue
        decl_pos = pos_in_filtered
        decl_kind = t_val
        decl_name = next_val
        name_pos = next_idx
        break

    if decl_pos is None:
        return None

    has_suite = False
    has_test = False
    j = decl_pos - 1
    while j >= 0:
        t_kind, t_val = non_nl[j][1]
        if t_kind == "attr":
            if t_val in ("@Suite", "@Testing.Suite"):
                has_suite = True
            elif t_val in ("@Test", "@Testing.Test"):
                has_test = True
            j -= 1
            continue
        if t_kind == "paren" and j > 0:
            prev_kind, prev_val = non_nl[j - 1][1]
            if prev_kind == "word" and prev_val in _SWIFT_DECL_MODIFIERS:
                j -= 2
                continue
        if t_kind == "word" and t_val in _SWIFT_DECL_MODIFIERS:
            j -= 1
            continue
        break

    inherits_xctestcase = False
    if decl_kind == "class":
        after = [tok for idx, tok in non_nl if idx > name_pos]
        k = 0
        if k < len(after) and after[k] == ("sym", "<"):
            angle = 1
            k += 1
            while k < len(after) and angle > 0:
                if after[k] == ("sym", "<"):
                    angle += 1
                elif after[k] == ("sym", ">"):
                    angle -= 1
                k += 1
            if angle != 0:
                return None
        if k < len(after) and after[k] == ("sym", ":"):
            k += 1
            clauses: List[List[Tuple[str, str]]] = [[]]
            angle = 0
            while k < len(after):
                tok = after[k]
                if tok == ("word", "where") and angle == 0:
                    break
                if tok == ("sym", "<"):
                    angle += 1
                    clauses[-1].append(tok)
                elif tok == ("sym", ">"):
                    angle = max(0, angle - 1)
                    clauses[-1].append(tok)
                elif tok == ("sym", ",") and angle == 0:
                    clauses.append([])
                else:
                    clauses[-1].append(tok)
                k += 1
            for clause in clauses:
                rendered = "".join(val for _, val in clause)
                if rendered in ("XCTestCase", "XCTest.XCTestCase"):
                    inherits_xctestcase = True
                    break

    return decl_kind, decl_name, has_suite, has_test, inherits_xctestcase


def _extract_swift_test_types(text: str) -> Optional[Set[str]]:
    """Return verified top-level XCTestCase/@Suite type names from a Swift test file, or None if uncertain."""
    cleaned = _strip_swift_comments(text, mask_strings=True)
    if cleaned is None:
        return None

    blocks: List[Tuple[str, str]] = []
    n = len(cleaned)
    i = 0
    header_start = 0
    paren_depth = 0
    inner_brace = 0
    while i < n:
        ch = cleaned[i]
        if ch == "(" and inner_brace == 0:
            paren_depth += 1
        elif ch == ")" and inner_brace == 0:
            if paren_depth == 0:
                return None
            paren_depth -= 1
        elif ch == "{":
            if paren_depth == 0:
                header = cleaned[header_start:i]
                brace_depth = 1
                body_start = i + 1
                i += 1
                while i < n and brace_depth > 0:
                    if cleaned[i] == "{":
                        brace_depth += 1
                    elif cleaned[i] == "}":
                        brace_depth -= 1
                    i += 1
                if brace_depth != 0:
                    return None
                blocks.append((header, cleaned[body_start:i - 1]))
                header_start = i
                continue
            inner_brace += 1
        elif ch == "}":
            if inner_brace == 0:
                return None
            inner_brace -= 1
        i += 1
    if paren_depth != 0 or inner_brace != 0:
        return None

    verified: Set[str] = set()
    for header, body in blocks:
        decl = _parse_swift_decl_header(header)
        if decl is None:
            continue
        kind, name, has_suite, has_test, inherits_xctestcase = decl
        if kind == "func":
            if has_test:
                return None
            continue
        if kind == "extension":
            if _SWIFT_TEST_FUNC_RE.search(body) or _SWIFT_TEST_ATTR_RE.search(body):
                return None
            continue
        if kind in ("class", "struct", "actor", "enum"):
            if (kind == "class" and inherits_xctestcase) or has_suite:
                if not _SWIFT_IDENT_RE.fullmatch(name):
                    return None
                verified.add(name)
            elif _SWIFT_TEST_FUNC_RE.search(body) or _SWIFT_TEST_ATTR_RE.search(body):
                return None
    return verified if verified else None


def _parse_swift_simple_string_literal(raw: str) -> Optional[str]:
    """Parse a plain double-quoted Swift string literal with no escapes or interpolation."""
    s = raw.strip()
    if len(s) < 2 or not s.startswith('"') or not s.endswith('"') or s.startswith('"""'):
        return None
    inner = s[1:-1]
    if "\\" in inner or '"' in inner or "\n" in inner or "\r" in inner:
        return None
    return inner


def _split_swift_call_args(args_text: str) -> Optional[List[str]]:
    """Split a Swift call argument list on top-level commas."""
    items: List[str] = []
    start = 0
    depth = 0
    i = 0
    n = len(args_text)
    while i < n:
        ch = args_text[i]
        if ch == '"':
            multiline = args_text.startswith('"""', i)
            delim = '"""' if multiline else '"'
            i += len(delim)
            closed = False
            while i < n:
                if args_text.startswith(delim, i):
                    i += len(delim)
                    closed = True
                    break
                if args_text[i] == "\\":
                    i += 2
                    continue
                i += 1
            if not closed:
                return None
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return None
            depth -= 1
        elif ch == "," and depth == 0:
            items.append(args_text[start:i])
            start = i + 1
        i += 1
    if depth != 0:
        return None
    tail = args_text[start:]
    if tail.strip():
        items.append(tail)
    return items


def _parse_swift_package_test_targets(root: Path) -> Optional[Dict[str, str]]:
    """Map normalized test-target directories to verified target names from ``Package.swift``."""
    raw = _read_safe_checkout_text(root, "Package.swift")
    if raw is None:
        return None
    cleaned = _strip_swift_comments(raw, mask_strings=False)
    if cleaned is None:
        return None

    mapping: Dict[str, str] = {}
    n = len(cleaned)
    i = 0
    marker = ".testTarget"
    while i < n:
        ch = cleaned[i]
        if ch == '"':
            multiline = cleaned.startswith('"""', i)
            delim = '"""' if multiline else '"'
            i += len(delim)
            while i < n:
                if cleaned.startswith(delim, i):
                    i += len(delim)
                    break
                if cleaned[i] == "\\":
                    i += 2
                    continue
                i += 1
            continue
        if cleaned.startswith(marker, i):
            after = i + len(marker)
            if after < n and (cleaned[after].isalnum() or cleaned[after] == "_"):
                i += 1
                continue
            j = after
            while j < n and cleaned[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j >= n or cleaned[j] != "(":
                i = j
                continue
            depth = 1
            k = j + 1
            while k < n and depth > 0:
                if cleaned[k] == '"':
                    multiline = cleaned.startswith('"""', k)
                    delim = '"""' if multiline else '"'
                    k += len(delim)
                    while k < n:
                        if cleaned.startswith(delim, k):
                            k += len(delim)
                            break
                        if cleaned[k] == "\\":
                            k += 2
                            continue
                        k += 1
                    continue
                if cleaned[k] == "(":
                    depth += 1
                elif cleaned[k] == ")":
                    depth -= 1
                k += 1
            if depth != 0:
                return None
            args = _split_swift_call_args(cleaned[j + 1:k - 1])
            if args is None:
                return None
            target_name: Optional[str] = None
            custom_path: Optional[str] = None
            has_path_arg = False
            for arg in args:
                label, sep, value = arg.partition(":")
                if not sep:
                    continue
                label_name = label.strip()
                if label_name == "name":
                    lit = _parse_swift_simple_string_literal(value)
                    if lit is None or not _SWIFT_IDENT_RE.fullmatch(lit):
                        return None
                    target_name = lit
                elif label_name == "path":
                    has_path_arg = True
                    lit = _parse_swift_simple_string_literal(value)
                    if lit is None:
                        return None
                    norm_path = _normalize_repo_path(lit.rstrip("/"))
                    if norm_path is None:
                        return None
                    custom_path = norm_path
            if target_name is None or (has_path_arg and custom_path is None):
                return None
            target_dir = custom_path if custom_path is not None else f"Tests/{target_name}"
            existing = mapping.get(target_dir)
            if existing is not None and existing != target_name:
                return None
            mapping[target_dir] = target_name
            i = k
            continue
        i += 1
    return mapping


def _swift_verified_target_for_path(
    rel_path: str, target_map: Optional[Mapping[str, str]],
) -> Optional[str]:
    if not target_map:
        return None
    best_dir = ""
    best_target: Optional[str] = None
    for target_dir, target_name in target_map.items():
        if rel_path.startswith(target_dir + "/") and len(target_dir) > len(best_dir):
            best_dir = target_dir
            best_target = target_name
    return best_target


def _suggest_swift_verify(allowed_paths: Sequence[str], root: Path) -> List[str]:
    has_package_swift = _safe_checkout_file(root, "Package.swift") is not None
    xcodeprojs = _safe_top_level_xcodeprojs(root)
    if not has_package_swift and not xcodeprojs:
        return []
    if not any(_is_swift_relevant_path(path) for path in allowed_paths):
        return []

    if has_package_swift:
        target_map = _parse_swift_package_test_targets(root)
        target_dirs_by_name: Dict[str, List[str]] = {}
        if target_map:
            for t_dir, t_name in target_map.items():
                target_dirs_by_name.setdefault(t_name, []).append(t_dir)
        test_files: List[str] = []
        seen_test_files: Set[str] = set()

        def _add_test_file(rel: str) -> None:
            if rel not in seen_test_files:
                seen_test_files.add(rel)
                test_files.append(rel)

        tests_dir = _safe_checkout_dir(root, "Tests")
        for path in allowed_paths:
            if _has_glob(path) or not path.endswith(".swift"):
                continue
            parts = path.split("/")
            stem = parts[-1][:-6]
            if (len(parts) >= 2 and parts[0] == "Tests") or (
                _swift_verified_target_for_path(path, target_map) is not None
            ):
                _add_test_file(path)
            elif len(parts) >= 2 and parts[0] == "Sources" and _SWIFT_IDENT_RE.fullmatch(stem):
                mod = parts[1] if len(parts) >= 3 else ""
                candidate_dirs: List[str] = []
                if mod:
                    if tests_dir is not None:
                        candidate_dirs.append(f"Tests/{mod}Tests")
                    for custom_dir in target_dirs_by_name.get(f"{mod}Tests", ()):
                        if custom_dir not in candidate_dirs:
                            candidate_dirs.append(custom_dir)
                for c_dir in candidate_dirs:
                    for cand in (f"{c_dir}/{stem}Tests.swift", f"{c_dir}/{stem}Test.swift"):
                        if _safe_checkout_file(root, cand) is not None:
                            _add_test_file(cand)

        if not test_files:
            return ["swift test"]

        verified_types: Set[str] = set()
        verified_targets: Set[str] = set()
        all_files_verified = True
        all_targets_verified = True
        for test_rel in test_files:
            target_name = _swift_verified_target_for_path(test_rel, target_map)
            if target_name is not None:
                verified_targets.add(target_name)
            else:
                all_targets_verified = False
            text = _read_safe_checkout_text(root, test_rel)
            file_types = _extract_swift_test_types(text) if text is not None else None
            if file_types:
                verified_types.update(file_types)
            else:
                all_files_verified = False

        if all_files_verified and len(verified_types) == 1:
            return [f"swift test --filter {next(iter(verified_types))}"]
        if all_targets_verified and len(verified_targets) == 1:
            return [f"swift test --filter {next(iter(verified_targets))}"]
        return ["swift test"]

    chosen = xcodeprojs[0]
    top_segments = {path.split("/", 1)[0] for path in allowed_paths}
    for proj in xcodeprojs:
        stem = proj.name[:-len(".xcodeproj")]
        if proj.name in top_segments or stem in top_segments or f"{stem}Tests" in top_segments:
            chosen = proj
            break
    scheme = _find_xcode_scheme(root, chosen)
    return [f"xcodebuild test -project {chosen.name} -scheme {scheme}"]


def _test_path_to_module(raw_path: Any) -> Optional[str]:
    """Map a normalized tests/**/*.py path to a dotted unittest module name, or None."""
    norm = _normalize_py_path(raw_path)
    if norm is None:
        return None
    parts = norm[:-3].split("/")
    if len(parts) < 2 or parts[0] != "tests":
        return None
    if "__pycache__" in parts[:-1]:
        return None
    if not all(part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def _resolve_checkout_dir(checkout: Optional[str | os.PathLike[str]]) -> Optional[Path]:
    if checkout is None:
        return None
    try:
        raw = os.fspath(checkout)
    except TypeError as exc:
        raise ValueError("checkout must be a directory path") from exc
    if type(raw) is not str or not raw.strip():
        raise ValueError("checkout must be a non-empty directory path")
    try:
        root = Path(os.path.realpath(raw))
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"checkout cannot be resolved: {exc}") from exc
    if not root.is_dir():
        raise ValueError(f"checkout must be an existing directory: {checkout}")
    return root


def _suggest_targeted_verify_from_index(
    allowed_files: Iterable[str],
    root: Optional[Path],
    test_imports: Mapping[str, Set[str]],
) -> List[str]:
    if isinstance(allowed_files, (str, bytes)) or not isinstance(allowed_files, Iterable):
        raise ValueError("allowed_files must be an iterable of path strings")

    normalized_paths: List[str] = []
    modules: Set[str] = set()
    allowed_py: Set[str] = set()
    glob_py: List[str] = []

    for raw_path in allowed_files:
        norm = _normalize_repo_path(raw_path)
        if norm is None:
            continue
        normalized_paths.append(norm)
        if not norm.endswith(".py"):
            continue
        allowed_py.add(norm)
        if _has_glob(norm):
            glob_py.append(norm)
        direct_mod = _test_path_to_module(norm)
        if direct_mod is not None:
            modules.add(direct_mod)

    uses_pytest = False
    pytest_has_src_pp = False
    if root is not None:
        uses_pytest, pytest_has_src_pp = _checkout_pytest_info(root, test_imports)

    commands: List[str] = []

    if root is not None and uses_pytest:
        combined_imports: Dict[str, Set[str]] = dict(test_imports)
        if allowed_py:
            for extra_path, extra_sources in _checkout_extra_test_imports(root, "test").items():
                combined_imports.setdefault(extra_path, extra_sources)
        pytest_targets: Set[str] = {
            path for path in allowed_py if _is_pytest_test_file(path)
        }
        if combined_imports and allowed_py:
            from workro.accept import path_within_owned_files

            source_paths = set().union(*combined_imports.values())
            owned_sources = source_paths.intersection(allowed_py)
            if glob_py:
                existing_sources = {
                    path for path in source_paths
                    if (root / path).is_file()
                }
                owned_sources.update(
                    source for source in existing_sources - owned_sources
                    if path_within_owned_files(source, glob_py)
                )
            for test_path, sources in combined_imports.items():
                matched = not sources.isdisjoint(owned_sources)
                if not matched and glob_py and path_within_owned_files(test_path, glob_py):
                    matched = True
                if matched and _is_pytest_test_file(test_path):
                    pytest_targets.add(test_path)
        has_py_src = _checkout_has_python_src(root)
        if pytest_targets:
            sorted_targets = sorted(pytest_targets)
            target_has_src_pp = (
                _checkout_pytest_has_pythonpath_for_targets(root, sorted_targets, "src")
                if has_py_src
                else False
            )
            prefix = "PYTHONPATH=src " if (has_py_src and not target_has_src_pp) else ""
            commands.append(f"{prefix}python3 -m pytest {' '.join(sorted_targets)}")
        elif any(_is_python_relevant_path(path) for path in normalized_paths):
            prefix = "PYTHONPATH=src " if (has_py_src and not pytest_has_src_pp) else ""
            commands.append(f"{prefix}python3 -m pytest")
    else:
        if root is not None and test_imports and allowed_py:
            from workro.accept import path_within_owned_files

            source_paths = set().union(*test_imports.values())
            owned_sources = source_paths.intersection(allowed_py)
            if glob_py:
                existing_sources = {
                    path for path in source_paths
                    if (root / path).is_file()
                }
                owned_sources.update(
                    source for source in existing_sources - owned_sources
                    if path_within_owned_files(source, glob_py)
                )
            for test_path, sources in test_imports.items():
                matched = not sources.isdisjoint(owned_sources)
                if not matched and glob_py and path_within_owned_files(test_path, glob_py):
                    matched = True
                if matched:
                    mod = _test_path_to_module(test_path)
                    if mod is not None:
                        modules.add(mod)

        if modules:
            use_src_prefix = True
            if root is not None and not _checkout_has_python_src(root) and _checkout_has_python_layout(root):
                use_src_prefix = False
            prefix = "PYTHONPATH=src " if use_src_prefix else ""
            commands.append(f"{prefix}python3 -B -m unittest {' '.join(sorted(modules))}")

    if root is not None and normalized_paths:
        for cmd in _suggest_node_verify(normalized_paths, root):
            if cmd not in commands:
                commands.append(cmd)
        for cmd in _suggest_swift_verify(normalized_paths, root):
            if cmd not in commands:
                commands.append(cmd)

    if root is not None:
        leak_scan = root / "scripts" / "leak_scan.py"
        try:
            if leak_scan.is_file() and leak_scan.resolve().is_relative_to(root):
                commands.append("python3 scripts/leak_scan.py")
        except (OSError, RuntimeError):
            pass
    return commands


def suggest_targeted_verify(
    allowed_files: Iterable[str],
    checkout: Optional[str | os.PathLike[str]] = None,
) -> List[str]:
    """Return sorted, de-duplicated targeted verify commands for allowed_files."""
    root = _resolve_checkout_dir(checkout)
    test_imports = _checkout_test_imports(root) if root is not None else {}
    return _suggest_targeted_verify_from_index(allowed_files, root, test_imports)

