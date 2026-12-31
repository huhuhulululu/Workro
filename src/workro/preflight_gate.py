"""Pure fail-fast non-executing static preflight gate (Gate B) and writer self-check (Gate C)."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
import math
import os
import re
import subprocess
import tempfile
import warnings
from typing import Any, Dict, List, NoReturn, Optional, Tuple

from workro import accept

WRITER_SELF_CHECK_BLOCK = "\n".join(
    (
        "1. Before finishing, confirm git diff --name-only touches only the allowed files and leaves no untracked or conflict artifacts.",
        "2. Run every required Verify command from the repository root and confirm it passes before committing.",
        "3. Outside the Verify lines spend at most ten minutes on tests.",
        "4. Check changed Python files parse cleanly and contain no secrets, hostnames, emails, or personal paths.",
        "5. Keep your delivery to a single clean branch update without pushing main or opening a pull request.",
        "6. Before committing, trim your diff: drop filler comments, emoji, and AI-style boilerplate the task did not request, without adding files beyond the allowed list.",
    )
)

_TS_SUFFIX_LABEL = "ts"
_NET_SUFFIX_LABEL = "net"
_TAILNET_DOMAIN_SUFFIX = re.compile(
    re.escape("." + _TS_SUFFIX_LABEL + "." + _NET_SUFFIX_LABEL),
    re.IGNORECASE,
)
_PLAIN_STRING_LITERAL = re.compile(
    r"""(?<![A-Za-z0-9_])(?:"((?:[^"\\\r\n]|\\.)*)"|'((?:[^'\\\r\n]|\\.)*)')"""
)
_CONCAT_GAP = re.compile(r"(?:[\s()]*\+[\s()]*|\s*)")
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PRIVATE_IPV4 = re.compile(
    r"(?<![A-Za-z0-9.])(?:"
    r"10(?:\." + _IPV4_OCTET + r"){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\." + _IPV4_OCTET + r"){2}"
    r"|192\.168(?:\." + _IPV4_OCTET + r"){2}"
    r")(?::\d{1,5}(?![0-9]))?(?![A-Za-z0-9.])"
)
_HOME_PREFIX_PATTERN = "/(?:" + "Us" + "ers|ho" + "me)/[^/\\s\\x00\"'<>]+/?"
_PRIVATE_HOST_SUFFIXES = tuple(
    "." + suffix
    for suffix in (
        _TS_SUFFIX_LABEL + "." + _NET_SUFFIX_LABEL,
        "local",
        "internal",
        "lan",
    )
)

_SYNTHETIC_SHAPES_PATH = "tests/synthetic_shapes.py"
_SYNTHETIC_SHAPES_EXEMPT_KINDS = frozenset(
    {
        "email",
        "tailnet-suffix",
        "private-host",
        "home-path",
        "private-ip",
    }
)

_SK_PREFIX = "sk" + "-"
_GH_PREFIXES = "|".join(["gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r"])
_GHPAT_PREFIX = "github_" + "pat_"
_AKIA_PREFIX = "AK" + "IA"
_SLACK_PREFIX = "xox" + "[baprs]-"
_PEM_BEGIN = "-" * 5 + "BE" + "GIN "
_PRIVATE_KEY_WORDS = "PRI" + "VATE " + "KE" + "Y"
_PEM_END = "-" * 5
_HEX40_QUICK = re.compile(r"[0-9a-fA-F]{40}")
_HEX_PAT_KEY = (
    r"(?:(?<![A-Za-z0-9])(?i:"
    r"api[_-]?key|access[_-]?key|secret[_-]?key|auth[_-]?key|private[_-]?key|"
    r"token|secret|pat|password|passwd|credentials?|authorization|auth|bearer"
    r")|(?<=[a-z])(?:ApiKey|AccessKey|SecretKey|AuthKey|PrivateKey|Token|Secret|Pat|Password|Passwd|Credentials?))"
)
_HEX_PAT_PREFIX = (
    r"(?:"
    + _HEX_PAT_KEY
    + r"""["']?\s*(?::=|==|[:=])\s*["']?(?:(?i:bearer|token)\s+)?"""
    + r"|(?<![A-Za-z0-9])(?i:bearer)\s+"
    + r"|(?<![A-Za-z0-9])--(?i:(?:[a-z0-9_-]{1,24}-)?(?:token|secret|pat|api-key|password))\s+[\"']?"
    + r")"
)

_LEAK_PATTERNS: Dict[str, re.Pattern] = {
    "email": re.compile(
        r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+[A-Za-z]{2,}(?![A-Za-z0-9])"
    ),
    "tailnet-suffix": _TAILNET_DOMAIN_SUFFIX,
    "private-host": re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*"),
    "home-path": re.compile(_HOME_PREFIX_PATTERN),
    "private-ip": _PRIVATE_IPV4,
    "secret-sk": re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(_SK_PREFIX) + r"[A-Za-z0-9_-]{12,}"),
    "secret-akia": re.compile(r"(?<![A-Za-z0-9])" + _AKIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
    "secret-github": re.compile(
        r"(?<![A-Za-z0-9_])(?:" + _GH_PREFIXES + r")_[A-Za-z0-9]{16,}"
        r"|(?<![A-Za-z0-9_])" + re.escape(_GHPAT_PREFIX) + r"[A-Za-z0-9_]{16,}"
    ),
    "secret-slack": re.compile(r"(?<![A-Za-z0-9_-])" + _SLACK_PREFIX + r"[A-Za-z0-9-]{10,}"),
    "secret-private-key": re.compile(
        _PEM_BEGIN + r"(?:[A-Z0-9]+(?:-[A-Z0-9]+)* ){0,6}" + _PRIVATE_KEY_WORDS + r"(?: [A-Z0-9]+){0,3}" + _PEM_END
    ),
    "secret-hex-pat": re.compile(
        _HEX_PAT_PREFIX + r"(?<![A-Za-z0-9])(?P<secret>[0-9a-fA-F]{40})(?![A-Za-z0-9])"
    ),
    "slash-token": re.compile(r"[A-Za-z0-9_+/-]+={0,2}"),
    "entropy-token": re.compile(r"(?<![A-Za-z0-9_+-])[A-Za-z0-9_+-]+={0,2}"),
}
_ENTROPY_THRESHOLD = 4.0
_ALLOWLIST_PROBES = ("x", "q" + "@" + "example.org", "/" + "Us" + "ers/q")
_DIFF_WHITESPACE_OFF = (
    "core.whitespace=-blank-at-eol,-blank-at-eof,-space-before-tab,-indent-with-non-tab,-cr-at-eol"
)
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_GIT_C_ESCAPES: Dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
}


def append_writer_self_check(text: str) -> str:
    """Append WRITER_SELF_CHECK_BLOCK once if not already present."""
    if WRITER_SELF_CHECK_BLOCK in text:
        return text
    base = text.rstrip("\n")
    if not base:
        return WRITER_SELF_CHECK_BLOCK + "\n"
    return f"{base}\n\n{WRITER_SELF_CHECK_BLOCK}\n"


def writer_prompt_builder(
    goal: str,
    base_sha: str,
    feedback: str,
    allowed_files: Sequence[str],
    verify_cmds: Sequence[str],
    cfg_dir: str,
    timeout: float,
    review_time_left: Callable[[], Optional[float]],
) -> Callable[[int, str], str]:
    """Return the implement-node prompt builder for bin/workro-run."""

    def _build(_att: int, pl: str) -> str:
        text = f"Goal: {goal}\nBase: {base_sha}{feedback}\n"
        if pl in ("local", "cursor_cloud"):
            budget = accept.review_budget_text(cfg_dir, pl, timeout, cap=review_time_left())
            text += (
                f"Allowed files: {', '.join(allowed_files)}\n"
                f"Verify commands: {'; '.join(verify_cmds)}\n"
                f"Deadline: {budget}\n"
            )
        if pl == "local":
            text = append_writer_self_check(text)
        return text

    return _build


def _high_entropy(value: str) -> bool:
    if len(value) < 32 or re.fullmatch(r"[0-9a-fA-F]+", value):
        return False
    if re.fullmatch(r"(?:[A-Z][a-z]+[0-9]*|[A-Z][0-9]+){2,}", value):
        return False
    classes = sum(bool(re.search(pattern, value)) for pattern in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    entropy = -sum(
        (count / len(value)) * math.log2(count / len(value))
        for count in Counter(value).values()
    )
    return classes == 3 and entropy >= _ENTROPY_THRESHOLD


def _parse_allowlist_bytes(data: bytes) -> Dict[str, List[re.Pattern]]:
    rules: Dict[str, List[re.Pattern]] = {}
    for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, separator, expression = line.partition(":")
        if not separator or not name or not expression:
            raise ValueError(f"invalid allowlist entry at line {number}")
        try:
            pattern = re.compile(expression)
        except re.error:
            raise ValueError(f"invalid allowlist regex at line {number}") from None
        if pattern.fullmatch("") or all(pattern.fullmatch(probe) for probe in _ALLOWLIST_PROBES):
            raise ValueError("allowlist regex is too broad")
        rules.setdefault(name, []).append(pattern)
    return rules


def _concatenated_tailnet_suffixes(line: str):
    if '"' not in line and "'" not in line:
        return
    parts: List[str] = []
    prev_end: Optional[int] = None
    chains: List[List[str]] = []
    for match in _PLAIN_STRING_LITERAL.finditer(line):
        value = match.group(1) if match.group(1) is not None else match.group(2)
        if prev_end is not None and _CONCAT_GAP.fullmatch(line[prev_end : match.start()]):
            parts.append(value)
        else:
            if len(parts) > 1:
                chains.append(parts)
            parts = [value]
        prev_end = match.end()
    if len(parts) > 1:
        chains.append(parts)
    for chain in chains:
        joined = "".join(chain)
        bounds: List[int] = []
        pos = 0
        for segment in chain[:-1]:
            pos += len(segment)
            bounds.append(pos)
        for match in _TAILNET_DOMAIN_SUFFIX.finditer(joined):
            if any(match.start() < bound < match.end() for bound in bounds):
                yield match.group()


def _file_patterns_for(name: str, *, secrets_only: bool = False) -> List[Tuple[str, re.Pattern]]:
    if secrets_only:
        return [
            (kind, pattern)
            for kind, pattern in _LEAK_PATTERNS.items()
            if kind.startswith("secret-")
        ]
    return [
        (kind, pattern)
        for kind, pattern in _LEAK_PATTERNS.items()
        if not (name == _SYNTHETIC_SHAPES_PATH and kind in _SYNTHETIC_SHAPES_EXEMPT_KINDS)
    ]


def _line_has_leak(
    line: str,
    file_patterns: Sequence[Tuple[str, re.Pattern]],
    allow_rules: Sequence[re.Pattern],
) -> bool:
    for kind, pattern in file_patterns:
        if kind == "secret-hex-pat" and not _HEX40_QUICK.search(line):
            continue
        values = [
            match.group("secret") if kind == "secret-hex-pat" else match.group()
            for match in pattern.finditer(line)
        ]
        if kind == "tailnet-suffix":
            values.extend(_concatenated_tailnet_suffixes(line))
        for value in values:
            if kind == "private-host" and not value.rstrip(".").lower().endswith(_PRIVATE_HOST_SUFFIXES):
                continue
            if kind == "slash-token" and "/" not in value:
                continue
            label = "entropy-token" if kind == "slash-token" else kind
            if label == "entropy-token" and not _high_entropy(value):
                continue
            if any(rule.fullmatch(value) for rule in allow_rules):
                continue
            return True
    return False


def _blob_has_leak(
    name: str,
    data: bytes,
    allowed: Mapping[str, Sequence[re.Pattern]],
    *,
    secrets_only: bool = False,
) -> bool:
    encodings = ("utf-8", "utf-16") if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8",)
    file_patterns = _file_patterns_for(name, secrets_only=secrets_only)
    allow_rules = allowed.get(name, ())
    for encoding in encodings:
        text = data.decode(encoding, errors="replace")
        for line in text.splitlines():
            if _line_has_leak(line, file_patterns, allow_rules):
                return True
    return False


def _unquote_git_path(token: str) -> Optional[str]:
    """Decode a Git C-quoted path token; return unquoted tokens unchanged or None if malformed."""
    if not token.startswith('"'):
        return token
    if len(token) < 2 or not token.endswith('"'):
        return None
    raw = bytearray()
    i = 1
    end = len(token) - 1
    while i < end:
        ch = token[i]
        if ch == '"':
            return None
        if ch != "\\":
            raw.extend(ch.encode("utf-8"))
            i += 1
            continue
        if i + 1 >= end:
            return None
        nxt = token[i + 1]
        esc = _GIT_C_ESCAPES.get(nxt)
        if esc is not None:
            raw.append(esc)
            i += 2
            continue
        if i + 3 < end and all(c in "01234567" for c in token[i + 1 : i + 4]):
            val = int(token[i + 1 : i + 4], 8)
            if val > 0xFF:
                return None
            raw.append(val)
            i += 4
            continue
        return None
    return raw.decode("utf-8", errors="replace")


def _strip_diff_b_prefix(token: str) -> Optional[str]:
    unquoted = _unquote_git_path(token)
    if unquoted is None:
        return None
    return unquoted[2:] if unquoted.startswith("b/") else unquoted


def _parse_diff_binary_path(line: str) -> Optional[str]:
    """Extract the unquoted destination path from a Git 'Binary files ... differ' line."""
    prefix = "Binary files "
    suffix = " differ"
    if len(line) <= len(prefix) + len(suffix) or not (line.startswith(prefix) and line.endswith(suffix)):
        return None
    body = line[len(prefix) : -len(suffix)]
    if body.startswith("/dev/null and "):
        target = body[len("/dev/null and ") :]
    elif body.endswith(" and /dev/null"):
        return None
    elif body.startswith('"'):
        i = 1
        n = len(body)
        while i < n:
            ch = body[i]
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                break
            i += 1
        else:
            return None
        if not body[i + 1 :].startswith(" and "):
            return None
        target = body[i + 6 :]
    else:
        sep_len = len("a/ and b/")
        if len(body) >= sep_len and (len(body) - sep_len) % 2 == 0:
            half = (len(body) - sep_len) // 2
            if (
                body[:2] == "a/"
                and body[2 + half : 2 + half + 7] == " and b/"
                and body[2 : 2 + half] == body[2 + half + 7 :]
            ):
                return body[2 : 2 + half]
        if body.endswith('"') and ' and "' in body:
            target = '"' + body.split(' and "', 1)[1]
        elif " and b/" in body:
            target = "b/" + body.split(" and b/", 1)[1]
        else:
            return None
    if target == "/dev/null":
        return None
    unquoted = _unquote_git_path(target)
    if unquoted is None or not unquoted.startswith("b/"):
        return None
    return unquoted[2:]


def _parse_numstat_z_binary_paths(stdout: str) -> Optional[List[str]]:
    """Parse `git diff --numstat -z --no-renames` output and return binary file paths."""
    if not stdout:
        return []
    if not stdout.endswith("\x00"):
        return None
    binary_paths: List[str] = []
    for record in stdout.split("\x00")[:-1]:
        parts = record.split("\t", 2)
        if len(parts) != 3 or not parts[2]:
            return None
        added, deleted, path = parts
        if added == "-" and deleted == "-":
            binary_paths.append(path)
    return binary_paths


def _diff_has_leak(
    diff_text: str,
    allowed: Mapping[str, Sequence[re.Pattern]],
    *,
    secrets_only: bool = True,
) -> Tuple[bool, List[str]]:
    """Scan added lines of a unified diff for leaks; also return any changed binary paths."""
    current_path: Optional[str] = None
    file_patterns: List[Tuple[str, re.Pattern]] = []
    allow_rules: Sequence[re.Pattern] = ()
    binary_paths: List[str] = []
    in_hunk = False
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
            current_path = None
            file_patterns = []
            allow_rules = ()
            continue
        if not in_hunk and line.startswith("+++ "):
            target = line[4:].split("\t", 1)[0]
            if target == "/dev/null":
                current_path = None
                file_patterns = []
                allow_rules = ()
            else:
                parsed = _strip_diff_b_prefix(target)
                current_path = parsed if parsed is not None else (target[2:] if target.startswith("b/") else target)
                file_patterns = _file_patterns_for(current_path, secrets_only=secrets_only)
                allow_rules = allowed.get(current_path, ())
            continue
        if not in_hunk and line.startswith("Binary files "):
            binary_path = _parse_diff_binary_path(line)
            if binary_path is not None:
                binary_paths.append(binary_path)
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+") and current_path is not None:
            if _line_has_leak(line[1:], file_patterns, allow_rules):
                return True, binary_paths
    return False, binary_paths


def _git_safe_argv(git_cmd: str, repo_dir: str, *args: str) -> List[str]:
    return [
        git_cmd,
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "protocol.ext.allow=never",
        "-C",
        repo_dir,
        *args,
    ]


def _run_git_text(
    git_cmd: str,
    repo_dir: str,
    args: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_s: float,
    git_runner: Any = None,
) -> Tuple[Optional[accept.CommandResult], Optional[str]]:
    from workro import cursor_cloud

    fn = cursor_cloud._wrap_git_runner(git_runner)
    return accept._invoke_runner(
        fn,
        _git_safe_argv(git_cmd, repo_dir, *args),
        cwd=cwd,
        env=env,
        timeout=timeout_s,
    )


def _run_git_bytes(
    git_cmd: str,
    repo_dir: str,
    args: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_s: float,
    git_runner: Any = None,
) -> Tuple[Optional[int], bytes, Optional[str]]:
    argv = _git_safe_argv(git_cmd, repo_dir, *args)
    if git_runner is None:
        try:
            proc = subprocess.run(
                argv,
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout_s,
                check=False,
            )
            return int(proc.returncode), proc.stdout, None
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, b"", type(exc).__name__
    try:
        raw = git_runner(list(argv), cwd=cwd, env=env, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, b"", type(exc).__name__
    except Exception as exc:
        return None, b"", type(exc).__name__
    if hasattr(raw, "returncode"):
        rc, out = raw.returncode, raw.stdout
    elif isinstance(raw, tuple) and len(raw) >= 2:
        rc, out = raw[0], raw[1]
    else:
        return None, b"", "malformed_runner_result"
    if type(rc) is not int:
        return None, b"", "malformed_runner_result"
    if isinstance(out, bytes):
        return rc, out, None
    if isinstance(out, str):
        return rc, out.encode("utf-8"), None
    return None, b"", "malformed_runner_result"


class _Refusal(accept.ReviewRejected):
    """A refusal this gate raised itself, after it disabled the caller's hook."""


def _refuse(impl_id: str, code: str, on_reject: Optional[Callable[[], None]]) -> NoReturn:
    if on_reject is not None:
        on_reject()
    safe_impl = accept._redact_error_text(str(impl_id))
    raise _Refusal(
        f"static preflight refused {safe_impl}: {code} "
        "(start a fresh run; --retry-failed reuses the completed writer receipt)"
    )


def _load_base_allowlist(
    git_cmd: str,
    repo_dir: str,
    norm_base: str,
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_s: float,
    git_runner: Any,
) -> Dict[str, List[re.Pattern]]:
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        ("ls-tree", "-z", norm_base, "--", ".leakscan-allow"),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if err or res is None or res.returncode != 0:
        raise ValueError("cannot inspect base allowlist")
    if not res.stdout:
        return {}
    entries = [item for item in res.stdout.split("\x00") if item]
    if len(entries) != 1 or "\t" not in entries[0]:
        raise ValueError("invalid base allowlist tree entry")
    meta, entry_name = entries[0].split("\t", 1)
    parts = meta.split()
    if entry_name != ".leakscan-allow" or len(parts) != 3 or parts[0] not in _REGULAR_FILE_MODES or parts[1] != "blob":
        raise ValueError("allowlist must be a regular repository file")
    rc, raw_bytes, berr = _run_git_bytes(
        git_cmd,
        repo_dir,
        ("cat-file", "-p", f"{norm_base}:.leakscan-allow"),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if berr or rc != 0:
        raise ValueError("cannot read base allowlist blob")
    return _parse_allowlist_bytes(raw_bytes)


def _check_repo_revision(
    impl_id: str,
    *,
    repo: str,
    norm_base: str,
    norm_tip: str,
    allowed_files: Sequence[str],
    risk: str,
    accept_policy: Any,
    repo_dir: str,
    tip_ref: str,
    cwd: str,
    env: Mapping[str, str],
    git_cmd: str,
    git_runner: Any,
    timeout_s: float,
    on_reject: Optional[Callable[[], None]],
) -> None:
    # 1. tip_mismatch
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        ("rev-parse", "--verify", f"{tip_ref}^{{commit}}"),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    actual_tip = accept._normalize_git_sha(res.stdout.strip()) if (not err and res is not None and res.returncode == 0) else None
    if actual_tip != norm_tip:
        _refuse(impl_id, "tip_mismatch", on_reject)

    # 2. base_not_ancestor
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        ("merge-base", "--is-ancestor", norm_base, norm_tip),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if err or res is None or res.returncode != 0:
        _refuse(impl_id, "base_not_ancestor", on_reject)

    # 3. empty_diff
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        ("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--name-only", "-z", norm_base, norm_tip),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if err or res is None or res.returncode != 0 or (res.stdout and not res.stdout.endswith("\x00")):
        _refuse(impl_id, "diff_compute_failed", on_reject)
    changed_paths = [p for p in res.stdout.split("\x00") if p]
    if not changed_paths:
        _refuse(impl_id, "empty_diff", on_reject)

    # 4. out_of_scope_file
    for path in changed_paths:
        if not accept.path_within_owned_files(path, allowed_files):
            _refuse(impl_id, "out_of_scope_file", on_reject)

    # 5. high_risk_path_below_high
    if risk != "high":
        try:
            policy_doc = accept_policy() if callable(accept_policy) else accept_policy
        except Exception:
            # The pinned policy cannot be read again or its digest differs.
            _refuse(impl_id, "policy_unreadable", on_reject)
        hr_reason, _ = accept.high_risk_path_refusal(policy_doc, repo, changed_paths)
        if hr_reason:
            _refuse(impl_id, hr_reason, on_reject)

    # 6. conflict_marker
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        (
            "-c",
            "core.quotepath=off",
            "-c",
            _DIFF_WHITESPACE_OFF,
            "diff",
            "--check",
            "--no-color",
            "--no-ext-diff",
            norm_base,
            norm_tip,
        ),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if err or res is None or res.returncode != 0:
        _refuse(impl_id, "conflict_marker", on_reject)

    # 7. syntax_error (non-deleted .py files from --name-status -z --no-renames)
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        ("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--name-status", "-z", "--no-renames", norm_base, norm_tip),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if err or res is None or res.returncode != 0 or (res.stdout and not res.stdout.endswith("\x00")):
        _refuse(impl_id, "diff_compute_failed", on_reject)
    tokens = res.stdout.split("\x00")[:-1] if res.stdout else []
    if len(tokens) % 2 != 0:
        _refuse(impl_id, "diff_compute_failed", on_reject)
    non_deleted: List[str] = [
        tokens[i + 1]
        for i in range(0, len(tokens), 2)
        if not tokens[i].startswith("D")
    ]
    blob_cache: Dict[str, bytes] = {}
    for path in non_deleted:
        if not path.endswith(".py"):
            continue
        rc, blob, berr = _run_git_bytes(
            git_cmd,
            repo_dir,
            ("cat-file", "-p", f"{norm_tip}:{path}"),
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            git_runner=git_runner,
        )
        if berr or rc != 0 or b"\x00" in blob:
            _refuse(impl_id, "syntax_error", on_reject)
        blob_cache[path] = blob
        try:
            # Raw bytes: the parser reads the declared encoding and a byte order mark itself.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ast.parse(blob, filename="<preflight>")
        except Exception:  # includes RecursionError and MemoryError
            _refuse(impl_id, "syntax_error", on_reject)

    # 8. leak_detected: full-blob scan (all rules) when scripts/leak_scan.py exists at <wbase>,
    # else built-in stdlib secret-* diff scan on added lines (plus any binary changed blobs).
    res, err = _run_git_text(
        git_cmd,
        repo_dir,
        ("cat-file", "-e", f"{norm_base}:scripts/leak_scan.py"),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if err or res is None:
        _refuse(impl_id, "leak_detected", on_reject)
    has_repo_scanner = res.returncode == 0
    if not has_repo_scanner:
        # cat-file cannot distinguish a missing path from a broken object.
        # Only a successful, empty tree lookup proves the scanner is absent.
        tree, err = _run_git_text(
            git_cmd, repo_dir, ("ls-tree", "-z", norm_base, "--", "scripts/leak_scan.py"),
            cwd=cwd, env=env, timeout_s=timeout_s, git_runner=git_runner,
        )
        if err or tree is None or tree.returncode != 0 or tree.stdout:
            _refuse(impl_id, "leak_detected", on_reject)
    try:
        allowed_rules = _load_base_allowlist(
            git_cmd,
            repo_dir,
            norm_base,
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            git_runner=git_runner,
        )
    except (OSError, UnicodeError, ValueError):
        _refuse(impl_id, "leak_detected", on_reject)
    if has_repo_scanner:
        scan_blobs = non_deleted
    else:
        diff_res, diff_err = _run_git_text(
            git_cmd,
            repo_dir,
            (
                "-c",
                "core.quotepath=off",
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-renames",
                "-U0",
                norm_base,
                norm_tip,
            ),
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            git_runner=git_runner,
        )
        if diff_err or diff_res is None or diff_res.returncode != 0:
            _refuse(impl_id, "leak_detected", on_reject)
        found_leak, binary_paths = _diff_has_leak(diff_res.stdout, allowed_rules, secrets_only=True)
        if found_leak:
            _refuse(impl_id, "leak_detected", on_reject)
        numstat_res, numstat_err = _run_git_text(
            git_cmd,
            repo_dir,
            (
                "-c",
                "core.quotepath=off",
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-renames",
                "--numstat",
                "-z",
                norm_base,
                norm_tip,
            ),
            cwd=cwd,
            env=env,
            timeout_s=timeout_s,
            git_runner=git_runner,
        )
        if numstat_err or numstat_res is None or numstat_res.returncode != 0:
            _refuse(impl_id, "leak_detected", on_reject)
        numstat_binary_paths = _parse_numstat_z_binary_paths(numstat_res.stdout)
        if numstat_binary_paths is None:
            _refuse(impl_id, "leak_detected", on_reject)
        non_deleted_set = set(non_deleted)
        scan_blobs = list(
            dict.fromkeys(p for p in (*numstat_binary_paths, *binary_paths) if p in non_deleted_set)
        )
    for path in scan_blobs:
        if path in blob_cache:
            blob = blob_cache[path]
        else:
            rc, blob, berr = _run_git_bytes(
                git_cmd,
                repo_dir,
                ("cat-file", "-p", f"{norm_tip}:{path}"),
                cwd=cwd,
                env=env,
                timeout_s=timeout_s,
                git_runner=git_runner,
            )
            if berr or rc != 0:
                _refuse(impl_id, "leak_detected", on_reject)
        if _blob_has_leak(path, blob, allowed_rules, secrets_only=not has_repo_scanner):
            _refuse(impl_id, "leak_detected", on_reject)


def check_writer_revision(
    impl_id: str,
    *,
    repo: str,
    base_sha: str,
    tip_sha: str,
    allowed_files: Sequence[str],
    risk: str,
    accept_policy: Any,
    remote_writer: bool,
    writer_worktree: Optional[str] = None,
    branch: Optional[str] = None,
    git_cmd: str = "git",
    push_url: Optional[str] = None,
    push_cred: Any = None,
    state_dir: Optional[str] = None,
    repo_path: Optional[str] = None,
    git_runner: Any = None,
    timeout_s: float = 30.0,
    on_reject: Optional[Callable[[], None]] = None,
) -> None:
    """Run all eight non-executing static Gate B checks on a completed writer revision."""
    try:
        _check_writer_revision(
            impl_id,
            repo=repo,
            base_sha=base_sha,
            tip_sha=tip_sha,
            allowed_files=allowed_files,
            risk=risk,
            accept_policy=accept_policy,
            remote_writer=remote_writer,
            writer_worktree=writer_worktree,
            branch=branch,
            git_cmd=git_cmd,
            push_url=push_url,
            push_cred=push_cred,
            state_dir=state_dir,
            repo_path=repo_path,
            git_runner=git_runner,
            timeout_s=timeout_s,
            on_reject=on_reject,
        )
    except _Refusal:
        raise
    except Exception:
        # Anything unexpected is a refusal too; SystemExit and KeyboardInterrupt pass through.
        _refuse(impl_id, "preflight_error", on_reject)


def _check_writer_revision(
    impl_id: str,
    *,
    repo: str,
    base_sha: str,
    tip_sha: str,
    allowed_files: Sequence[str],
    risk: str,
    accept_policy: Any,
    remote_writer: bool,
    writer_worktree: Optional[str],
    branch: Optional[str],
    git_cmd: str,
    push_url: Optional[str],
    push_cred: Any,
    state_dir: Optional[str],
    repo_path: Optional[str],
    git_runner: Any,
    timeout_s: float,
    on_reject: Optional[Callable[[], None]],
) -> None:
    if not remote_writer:
        if not (
            writer_worktree
            and os.path.isdir(writer_worktree)
            and os.path.lexists(os.path.join(writer_worktree, ".git"))
        ):
            return
        norm_tip = accept._normalize_git_sha(tip_sha)
        if norm_tip is None:
            _refuse(impl_id, "tip_mismatch", on_reject)
        norm_base = accept._normalize_git_sha(base_sha)
        if norm_base is None:
            _refuse(impl_id, "base_not_ancestor", on_reject)
        norm_wt = os.path.realpath(writer_worktree)
        with tempfile.TemporaryDirectory(prefix="workro-preflight-local-") as tmp:
            home = os.path.realpath(tmp)
            env = {
                **accept._clean_git_env(home),
                "TMPDIR": home,
                "GIT_CEILING_DIRECTORIES": os.path.dirname(home),
            }
            _check_repo_revision(
                impl_id,
                repo=repo,
                norm_base=norm_base,
                norm_tip=norm_tip,
                allowed_files=allowed_files,
                risk=risk,
                accept_policy=accept_policy,
                repo_dir=norm_wt,
                tip_ref="HEAD",
                cwd=home,
                env=env,
                git_cmd=git_cmd,
                git_runner=git_runner,
                timeout_s=timeout_s,
                on_reject=on_reject,
            )
        return

    norm_tip = accept._normalize_git_sha(tip_sha)
    if norm_tip is None:
        _refuse(impl_id, "tip_mismatch", on_reject)
    norm_base = accept._normalize_git_sha(base_sha)
    if norm_base is None:
        _refuse(impl_id, "base_not_ancestor", on_reject)
    if not branch or not accept._is_valid_branch_name(branch):
        _refuse(impl_id, "invalid_branch", on_reject)
    if not push_url or not accept._is_valid_push_url(push_url):
        _refuse(impl_id, "missing_push_url", on_reject)

    from workro import cursor_cloud

    repo_roots = (os.path.realpath(repo_path),) if repo_path else ()
    temp_state: Optional[tempfile.TemporaryDirectory] = None
    eff_state_dir = os.path.realpath(state_dir) if state_dir else None
    if not eff_state_dir:
        temp_state = tempfile.TemporaryDirectory(prefix="workro-preflight-state-")
        eff_state_dir = os.path.realpath(temp_state.name)
    try:
        with cursor_cloud._fetched_bare(
            git_cmd,
            push_url,
            branch,
            norm_tip,
            eff_state_dir,
            repo_roots,
            git_runner,
            timeout_s,
            push_credential=push_cred,
        ) as (bare, home, scratch, _run, ferr):
            if ferr or not bare or not home or not scratch:
                code = "tip_mismatch" if ferr == "cursor_stale_head" else (ferr or "preflight_fetch_failed")
                _refuse(impl_id, code, on_reject)
            _check_repo_revision(
                impl_id,
                repo=repo,
                norm_base=norm_base,
                norm_tip=norm_tip,
                allowed_files=allowed_files,
                risk=risk,
                accept_policy=accept_policy,
                repo_dir=bare,
                tip_ref="refs/heads/fetched",
                cwd=home,
                env=cursor_cloud._git_env(home, scratch),
                git_cmd=git_cmd,
                git_runner=git_runner,
                timeout_s=timeout_s,
                on_reject=on_reject,
            )
    finally:
        if temp_state is not None:
            temp_state.cleanup()
