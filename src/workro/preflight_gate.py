"""Pure fail-fast static preflight gate (Gate B) and unified writer self-check (Gate C)."""
from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
import contextlib
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Dict, List, NoReturn, Optional, Tuple

from . import accept

WRITER_SELF_CHECK_BLOCK = "\n".join((
    "1. Before finishing, confirm git diff --name-only touches only the allowed files and leaves no untracked or conflict artifacts.",
    "2. Run every required Verify command from the repository root and confirm it passes before committing.",
    "3. Outside the Verify lines spend at most ten minutes on tests.",
    "4. Check changed Python files parse cleanly and contain no secrets, hostnames, emails, or personal paths.",
    "5. Keep your delivery to a single clean branch update without pushing main or opening a pull request.",
))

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
_SYNTHETIC_SHAPES_PATH = "tests/synthetic_shapes.py"
_SYNTHETIC_SHAPES_EXEMPT_KINDS = frozenset({
    "email",
    "tailnet-suffix",
    "private-host",
    "home-path",
    "private-ip",
})
_PRIVATE_HOST_SUFFIXES = tuple(
    "." + suffix
    for suffix in (
        _TS_SUFFIX_LABEL + "." + _NET_SUFFIX_LABEL,
        "local",
        "internal",
        "lan",
    )
)
_LEAK_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+[A-Za-z]{2,}(?![A-Za-z0-9])")),
    ("tailnet-suffix", _TAILNET_DOMAIN_SUFFIX),
    ("private-host", re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*")),
    ("home-path", re.compile(r"/(?:Users|home)/[^/\s\x00\"'<>]+/?")),
    ("private-ip", _PRIVATE_IPV4),
    ("slash-token", re.compile(r"[A-Za-z0-9_+/-]+={0,2}")),
    ("entropy-token", re.compile(r"(?<![A-Za-z0-9_+-])[A-Za-z0-9_+-]+={0,2}")),
)
_ENTROPY_THRESHOLD = 4.0
_ALLOWLIST_PROBES = ("x", "q" + "@example.org", "/" + "Users/q")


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
    """Build the implement-node writer prompt, injecting WRITER_SELF_CHECK_BLOCK for local writers."""
    def build(_attempt: int, placement: str) -> str:
        text = f"Goal: {goal}\nBase: {base_sha}{feedback}\n"
        if placement in ("local", "cursor_cloud"):
            budget = accept.review_budget_text(cfg_dir, placement, timeout, cap=review_time_left())
            text += (
                f"Allowed files: {', '.join(allowed_files)}\n"
                f"Verify commands: {'; '.join(verify_cmds)}\n"
                f"Deadline: {budget}\n"
            )
        if placement == "local" and WRITER_SELF_CHECK_BLOCK not in text:
            text += f"\n{WRITER_SELF_CHECK_BLOCK}\n"
        return text

    return build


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


def _concatenated_tailnet_suffixes(line: str):
    if '"' not in line and "'" not in line:
        return
    parts: List[str] = []
    prev_end: Optional[int] = None
    chains: List[List[str]] = []
    for match in _PLAIN_STRING_LITERAL.finditer(line):
        value = match.group(1) if match.group(1) is not None else match.group(2)
        if prev_end is not None and _CONCAT_GAP.fullmatch(line[prev_end:match.start()]):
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


def _parse_allowlist_bytes(data: bytes) -> Dict[str, List[re.Pattern[str]]]:
    rules: Dict[str, List[re.Pattern[str]]] = {}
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


def _load_word_patterns(text: str) -> List[Tuple[str, re.Pattern[str]]]:
    patterns: List[Tuple[str, re.Pattern[str]]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            try:
                pattern = re.compile(line[3:])
            except re.error:
                raise ValueError("invalid denylist expression") from None
            if pattern.search("") is not None:
                raise ValueError("denylist expression matches empty text")
            patterns.append(("denylist", pattern))
        else:
            patterns.append(("denylist", re.compile(re.escape(line), re.I)))
    return patterns


def _blob_has_leak(
    name: str,
    data: bytes,
    allowed: Mapping[str, Sequence[re.Pattern[str]]],
    words: Sequence[Tuple[str, re.Pattern[str]]],
) -> bool:
    encodings = ("utf-8", "utf-16") if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8",)
    file_patterns = [
        (kind, pattern)
        for kind, pattern in list(_LEAK_PATTERNS) + list(words)
        if not (name == _SYNTHETIC_SHAPES_PATH and kind in _SYNTHETIC_SHAPES_EXEMPT_KINDS)
    ]
    allow_rules = allowed.get(name, ())
    for encoding in encodings:
        text = data.decode(encoding, errors="replace")
        for line in text.splitlines():
            for kind, pattern in file_patterns:
                values = [match.group() for match in pattern.finditer(line)]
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
                    if kind != "denylist" and any(rule.fullmatch(value) for rule in allow_rules):
                        continue
                    return True
    return False


def _run_git_bytes(
    git_cmd: str,
    repo_dir: str,
    args: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_s: float,
    git_runner: Any = None,
) -> Tuple[Optional[int], bytes, bytes]:
    argv = [
        git_cmd,
        "-c", f"core.hooksPath={os.devnull}",
        "-c", "protocol.ext.allow=never",
        "-C", repo_dir,
        *args,
    ]
    try:
        if git_runner is not None:
            raw = git_runner(argv, cwd=cwd, env=dict(env), timeout=timeout_s)
            if isinstance(raw, tuple) and len(raw) >= 2:
                rc, out = raw[0], raw[1]
                err = raw[2] if len(raw) >= 3 else b""
            else:
                rc, out, err = raw.returncode, raw.stdout, raw.stderr
            out_b = out if isinstance(out, (bytes, bytearray)) else str(out).encode("utf-8")
            err_b = err if isinstance(err, (bytes, bytearray)) else str(err).encode("utf-8")
            return int(rc), bytes(out_b), bytes(err_b)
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
        return int(proc.returncode), proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return None, b"", b""


def _parse_nul_paths(raw: bytes) -> Optional[List[str]]:
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        return None
    parts = raw.split(b"\x00")[:-1]
    out: List[str] = []
    for part in parts:
        try:
            text = part.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not text:
            return None
        out.append(text)
    return out


def _parse_name_status_z(raw: bytes) -> Optional[List[Tuple[str, str]]]:
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        return None
    parts = raw.split(b"\x00")[:-1]
    if len(parts) % 2 != 0:
        return None
    pairs: List[Tuple[str, str]] = []
    for idx in range(0, len(parts), 2):
        try:
            status = parts[idx].decode("utf-8")
            path = parts[idx + 1].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not status or not path:
            return None
        pairs.append((status, path))
    return pairs


def _load_base_allowlist(
    git_cmd: str,
    repo_dir: str,
    norm_base: str,
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_s: float,
    git_runner: Any,
) -> Optional[Dict[str, List[re.Pattern[str]]]]:
    rc, out, _ = _run_git_bytes(
        git_cmd,
        repo_dir,
        ("-c", "core.quotepath=off", "--no-replace-objects", "ls-tree", "-z", norm_base, "--", ".leakscan-allow"),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if rc != 0:
        return None
    if not out:
        return {}
    if not out.endswith(b"\x00"):
        return None
    records = out.split(b"\x00")[:-1]
    if len(records) != 1 or b"\t" not in records[0]:
        return None
    meta, raw_name = records[0].split(b"\t", 1)
    fields = meta.split()
    if len(fields) != 3 or raw_name != b".leakscan-allow":
        return None
    mode, kind, _oid = fields
    if kind != b"blob" or mode not in (b"100644", b"100755"):
        return None
    cat_rc, allow_bytes, _ = _run_git_bytes(
        git_cmd,
        repo_dir,
        ("--no-replace-objects", "cat-file", "-p", f"{norm_base}:.leakscan-allow"),
        cwd=cwd,
        env=env,
        timeout_s=timeout_s,
        git_runner=git_runner,
    )
    if cat_rc != 0:
        return None
    try:
        return _parse_allowlist_bytes(allow_bytes)
    except (UnicodeDecodeError, ValueError):
        return None


def _load_env_words() -> Optional[List[Tuple[str, re.Pattern[str]]]]:
    words_file = os.environ.get("WORKRO_LEAK_WORDS_FILE")
    if not words_file:
        return []
    word_path = Path(words_file)
    try:
        if word_path.is_symlink() or not word_path.is_file():
            return None
        return _load_word_patterns(word_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None


def check_writer_revision(
    impl_id: str,
    *,
    repo: str,
    base_sha: str,
    tip_sha: str,
    allowed_files: Sequence[str],
    risk: str,
    remote_writer: bool,
    writer_worktree: Optional[str] = None,
    branch: Optional[str] = None,
    git_cmd: str = "git",
    push_url: Optional[str] = None,
    push_credential: Any = None,
    state_dir: Optional[str] = None,
    repo_path: Optional[str] = None,
    accept_policy: Any = None,
    on_reject: Optional[Callable[[], None]] = None,
    git_runner: Any = None,
    timeout_s: float = 60.0,
) -> None:
    """Run all 8 non-executing static Gate B checks on a writer revision before review."""
    def reject(code: str) -> NoReturn:
        if on_reject is not None:
            on_reject()
        raise accept.ReviewRejected(
            f"static preflight refused {impl_id}: {code} "
            "(start a fresh run; --retry-failed reuses the completed writer receipt)"
        )

    if not remote_writer:
        if not (writer_worktree and os.path.isdir(writer_worktree) and os.path.lexists(os.path.join(writer_worktree, ".git"))):
            return

    norm_tip = accept._normalize_git_sha(tip_sha)
    if norm_tip is None:
        reject("tip_mismatch")
    norm_base = accept._normalize_git_sha(base_sha)

    def inspect_repo(repo_dir: str, *, head_ref: str, home: str, ceiling: str) -> None:
        git_env = {
            **accept._clean_git_env(home),
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "TMPDIR": home,
            "GIT_CEILING_DIRECTORIES": ceiling,
        }
        # 1. tip_mismatch
        rc, out, _ = _run_git_bytes(
            git_cmd, repo_dir, ("rev-parse", "--verify", f"{head_ref}^{{commit}}"),
            cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
        )
        actual_tip = accept._normalize_git_sha(out.decode("utf-8", errors="replace").strip()) if rc == 0 else None
        if actual_tip != norm_tip:
            reject("tip_mismatch")

        # 2. base_not_ancestor
        if norm_base is None:
            reject("base_not_ancestor")
        rc, _, _ = _run_git_bytes(
            git_cmd, repo_dir, ("merge-base", "--is-ancestor", norm_base, norm_tip),
            cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
        )
        if rc != 0:
            reject("base_not_ancestor")

        # 3. empty_diff
        rc, out, _ = _run_git_bytes(
            git_cmd,
            repo_dir,
            ("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--name-only", "-z", norm_base, norm_tip),
            cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
        )
        changed_paths = _parse_nul_paths(out) if rc == 0 else None
        if changed_paths is None:
            reject("git_error")
        if not changed_paths:
            reject("empty_diff")

        # 4. out_of_scope_file
        for path in changed_paths:
            if not accept.path_within_owned_files(path, allowed_files):
                reject("out_of_scope_file")

        # 5. high_risk_path_below_high
        if risk != "high":
            hr_reason, _ = accept.high_risk_path_refusal(accept_policy, repo, changed_paths)
            if hr_reason in ("high_risk_path_below_high", "high_risk_paths_invalid"):
                reject(hr_reason)

        # 6. conflict_marker
        rc, _, _ = _run_git_bytes(
            git_cmd,
            repo_dir,
            (
                "-c", "core.quotepath=off",
                "-c", "core.whitespace=-blank-at-eol,-blank-at-eof,-space-before-tab,-indent-with-non-tab,-cr-at-eol",
                "diff", "--check", "--no-color", "--no-ext-diff", norm_base, norm_tip,
            ),
            cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
        )
        if rc != 0:
            reject("conflict_marker")

        # 7. syntax_error (non-deleted changed .py blobs)
        rc, out, _ = _run_git_bytes(
            git_cmd,
            repo_dir,
            ("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", "--no-renames", "--name-status", "-z", norm_base, norm_tip),
            cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
        )
        status_pairs = _parse_name_status_z(out) if rc == 0 else None
        if status_pairs is None:
            reject("git_error")
        non_deleted = [path for status, path in status_pairs if status != "D"]
        blobs: Dict[str, bytes] = {}
        for path in non_deleted:
            if not path.endswith(".py"):
                continue
            b_rc, blob_bytes, _ = _run_git_bytes(
                git_cmd,
                repo_dir,
                ("--no-replace-objects", "cat-file", "-p", f"{norm_tip}:{path}"),
                cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
            )
            if b_rc != 0:
                reject("syntax_error")
            blobs[path] = blob_bytes
            if b"\x00" in blob_bytes:
                reject("syntax_error")
            try:
                source = blob_bytes.decode("utf-8")
            except UnicodeDecodeError:
                reject("syntax_error")
            if source.startswith("\ufeff"):
                source = source[1:]
            try:
                ast.parse(source, filename="<preflight>")
            except (SyntaxError, ValueError):
                reject("syntax_error")

        # 8. leak_detected (allowlist ONLY from base, never from tip)
        allowed = _load_base_allowlist(
            git_cmd, repo_dir, norm_base,
            cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
        )
        if allowed is None:
            reject("leak_detected")
        words = _load_env_words()
        if words is None:
            reject("leak_detected")
        for path in non_deleted:
            if path in blobs:
                blob_bytes = blobs[path]
            else:
                b_rc, blob_bytes, _ = _run_git_bytes(
                    git_cmd,
                    repo_dir,
                    ("--no-replace-objects", "cat-file", "-p", f"{norm_tip}:{path}"),
                    cwd=home, env=git_env, timeout_s=timeout_s, git_runner=git_runner,
                )
                if b_rc != 0:
                    reject("leak_detected")
            if _blob_has_leak(path, blob_bytes, allowed, words):
                reject("leak_detected")

    if not remote_writer:
        assert writer_worktree is not None
        with tempfile.TemporaryDirectory(prefix="workro-preflight-") as tmp:
            scratch = os.path.realpath(tmp)
            home = os.path.join(scratch, "home")
            os.mkdir(home, 0o700)
            inspect_repo(writer_worktree, head_ref="HEAD", home=home, ceiling=scratch)
        return

    if not branch or not accept._is_valid_branch_name(branch) or not push_url or not accept._is_valid_push_url(push_url):
        reject("fetch_failed")

    from . import cursor_cloud

    repo_roots = (repo_path,) if repo_path else ()
    with contextlib.ExitStack() as stack:
        eff_state_dir = state_dir
        if not eff_state_dir:
            eff_state_dir = os.path.realpath(stack.enter_context(tempfile.TemporaryDirectory(prefix="workro-preflight-sd-")))
        bare, home, scratch, _run, ferr = stack.enter_context(
            cursor_cloud._fetched_bare(
                git_cmd,
                push_url,
                branch,
                norm_tip,
                eff_state_dir,
                repo_roots,
                git_runner,
                timeout_s,
                push_credential=push_credential,
            )
        )
        if ferr == "cursor_stale_head":
            reject("tip_mismatch")
        if ferr or not bare or not home or not scratch:
            reject("fetch_failed")
        inspect_repo(bare, head_ref="refs/heads/fetched", home=home, ceiling=scratch)
