"""Lossless git path checks and owned-file scope matching."""
from __future__ import annotations

from .accept_core import *
from .scheduler_graph import _tokenize_segment_glob

def _raw_path_has_forbidden_git_component(raw_path: str) -> bool:
    if not isinstance(raw_path, str) or not raw_path:
        return True
    return any(part.lower() == ".git" for part in raw_path.split("/"))

def _validate_git_literal_path(raw_path: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate a literal git/filesystem path losslessly (P0-1).

    Splits on '/' ONLY. Rejects backslashes, control chars, leading/trailing whitespace,
    empty/dot/parent segments, any '.git' component, or any path that scheduler.normalize_path
    would alter.
    """
    if not isinstance(raw_path, str) or not raw_path:
        return None, "invalid_path"
    if "\\" in raw_path:
        return None, "invalid_path"
    if _has_control_chars(raw_path):
        return None, "invalid_path"
    if raw_path != raw_path.strip():
        return None, "invalid_path"
    if raw_path.startswith("/") or raw_path.endswith("/"):
        return None, "invalid_path"
    for part in raw_path.split("/"):
        if part in ("", ".", ".."):
            return None, "invalid_path"
        if part.lower() == ".git":
            return None, "forbidden_git_path"
    try:
        norm = normalize_path(raw_path)
    except GraphError:
        return None, "invalid_path"
    if norm != raw_path:
        return None, "invalid_path"
    return raw_path, None

def _validate_owned_pattern(raw_pat: str) -> Tuple[Optional[str], Optional[str]]:
    try:
        return validate_owned_entry(raw_pat, strict_canonical=False), None
    except GraphError as exc:
        return None, exc.code or "invalid_owned_files"

def _is_path_within_dir(child: Union[str, Path], parent: Union[str, Path]) -> bool:
    child_real = os.path.realpath(os.path.abspath(str(child)))
    parent_real = os.path.realpath(os.path.abspath(str(parent)))
    return child_real.startswith(parent_real + os.sep)

def _validate_verdict_path(
    verdict_file: Any,
    *,
    state_dir: Optional[Union[str, Path]] = None,
) -> Tuple[Optional[str], bool, Optional[str], Optional[str]]:
    """Validate review verdict path (canonical state_dir path, or legacy relative git path)."""
    if not isinstance(verdict_file, str) or not verdict_file.strip():
        return None, False, "missing_verdict_file", "read-only review intake requires a declared verdict_file"
    is_abs = os.path.isabs(verdict_file)
    lit, lit_err = _validate_git_literal_path(verdict_file[1:] if is_abs else verdict_file)
    if lit_err is not None or lit is None:
        reason = lit_err if lit_err == "forbidden_git_path" else "invalid_verdict_file"
        return None, is_abs, reason, f"invalid verdict_file path: {verdict_file!r}"
    if _is_forbidden_git_config_path(lit):
        return None, is_abs, "forbidden_git_config_change", f"verdict_file cannot target {verdict_file!r}"
    if is_abs:
        if os.path.islink(verdict_file):
            return None, True, "symlink_rejected", "verdict_file must not be a symlink"
        if state_dir is not None and not _is_path_within_dir(verdict_file, state_dir):
            return None, True, "invalid_verdict_file", "verdict_file must reside within Workro state_dir"
        return verdict_file, True, None, None
    return lit, False, None, None

def _is_forbidden_git_config_path(posix_path: str) -> bool:
    parts = posix_path.split("/")
    return bool(parts) and parts[-1].lower() in FORBIDDEN_GIT_CONFIG_FILES

def _literal_segment_matches_glob(literal_seg: str, pattern_seg: str) -> bool:
    n_l, n_p = len(literal_seg), len(pattern_seg)
    memo: Dict[Tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n_l and j == n_p:
            res = True
        elif j < n_p and pattern_seg[j] == "*":
            res = dp(i, j + 1) or (i < n_l and dp(i + 1, j))
        elif i < n_l and j < n_p and pattern_seg[j] == "?":
            res = dp(i + 1, j + 1)
        elif i < n_l and j < n_p and pattern_seg[j] == "[":
            k = j + 1
            neg = False
            if k < n_p and pattern_seg[k] in ("!", "^"):
                neg = True
                k += 1
            if k < n_p and pattern_seg[k] == "]":
                k += 1
            while k < n_p and pattern_seg[k] != "]":
                k += 1
            if k >= n_p:
                res = literal_seg[i] == "[" and dp(i + 1, j + 1)
            else:
                body = pattern_seg[j + 1 + (1 if neg else 0) : k]
                chars: Set[str] = set()
                idx = 0
                while idx < len(body):
                    if idx + 2 < len(body) and body[idx + 1] == "-":
                        lo, hi = ord(body[idx]), ord(body[idx + 2])
                        if lo <= hi:
                            for code in range(lo, hi + 1):
                                chars.add(chr(code))
                        idx += 3
                    else:
                        chars.add(body[idx])
                        idx += 1
                matched = (literal_seg[i] not in chars) if neg else (literal_seg[i] in chars)
                res = matched and dp(i + 1, k + 1)
        elif i < n_l and j < n_p:
            res = literal_seg[i] == pattern_seg[j] and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)

def _literal_path_matches_pattern(lit_segs: Tuple[str, ...], pat_segs: Tuple[str, ...]) -> bool:
    if not any(any(ch in seg for ch in _GLOB_META_CHARS) for seg in pat_segs):
        return lit_segs == pat_segs or (len(lit_segs) > len(pat_segs) and lit_segs[: len(pat_segs)] == pat_segs)
    if pat_segs[-1] == "**" and len(pat_segs) > 1 and len(lit_segs) < len(pat_segs):
        return False

    n1, n2 = len(lit_segs), len(pat_segs)
    memo: Dict[Tuple[int, int], bool] = {}

    def dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif j < n2 and pat_segs[j] == "**":
            res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _literal_segment_matches_glob(lit_segs[i], pat_segs[j]) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)

def _fold_owned_segment(segment: str, literal_chars: Set[str]) -> str:
    if "[" not in segment:
        return "".join(map(str.lower, segment))

    # The scheduler expands ranges before lowercasing their members. Keep only
    # characters that can occur in this path when spelling the class as a glob.
    parts = []
    for token in _tokenize_segment_glob(segment):
        if token[0] == "class":
            _, chars, negated = token
            members = chars & literal_chars
            # Put ] first and - last. A literal [ cannot occur in a folded path
            # and keeps an empty class or a leading ! or ^ unambiguous.
            body = ("]" if "]" in members else "") + "["
            body += "".join(sorted(members - {"]", "-"}))
            if "-" in members:
                body += "-"
            parts.append(("[!" if negated else "[") + body + "]")
        elif token[0] == "lit":
            parts.append(token[1])
        else:
            parts.append({"star": "*", "any": "?"}[token[0]])
    return "".join(parts)

def path_within_owned_files(changed_path: str, owned_patterns: Sequence[str]) -> bool:
    """Return True iff lossless git literal changed_path is covered by owned_patterns (P0-1)."""
    literal_path, err = _validate_git_literal_path(changed_path)
    if err is not None or literal_path is None:
        return False
    # Letter case is ignored, except for a changed path that itself holds glob signs.
    ignore_case = not any(ch in literal_path for ch in _GLOB_META_CHARS)
    if ignore_case:
        literal_path = "".join(map(str.lower, literal_path))
        literal_chars = set(literal_path) - {"/"}
    changed_segs = tuple(literal_path.split("/"))

    for pat in owned_patterns:
        norm_pat, perr = _validate_owned_pattern(pat)
        if perr is not None or norm_pat is None:
            continue
        pat_segs = tuple(norm_pat.split("/"))
        if ignore_case:
            pat_segs = tuple(_fold_owned_segment(seg, literal_chars) for seg in pat_segs)
        if _literal_path_matches_pattern(changed_segs, pat_segs):
            return True
    return False

_BATCH_GLOB_META_CHARS = frozenset({"*", "?", "[", "]"})

def _owned_pattern_literal_prefix(path: str) -> Tuple[str, ...]:
    """Return lowercased leading path segments before the first glob metacharacter."""
    norm = normalize_path(path)
    prefix: List[str] = []
    for seg in norm.split("/"):
        if any(ch in _BATCH_GLOB_META_CHARS for ch in seg):
            break
        # Case-insensitive segment folding is intentional and fail-closed for
        # case-insensitive filesystems such as macOS APFS.
        prefix.append(seg.lower())
    return tuple(prefix)

def _is_segment_prefix(prefix: Tuple[str, ...], target: Tuple[str, ...]) -> bool:
    # Compare normalised segment tuples (never raw string startswith) so sibling
    # names like src/a and src/ab never collide, while an empty leading prefix ()
    # from a first-segment glob conservatively conflicts with every other pattern.
    return len(prefix) <= len(target) and target[: len(prefix)] == prefix

def owned_patterns_overlap(path_a: str, path_b: str) -> bool:
    """Conservatively check whether two owned_files patterns may overlap.

    Two patterns conflict if:
    - both are literals and equal (or one is a directory prefix of the other) after
      normalisation, compared case-insensitively (intentional fail-closed for macOS APFS); or
    - either contains a glob metacharacter (* ? [ ]), and the literal directory segment
      prefix up to the first metacharacter of one is a segment prefix of the other's
      prefix or literal path, compared case-insensitively (an empty leading prefix
      conflicts with every other spec).
    """
    pref_a = _owned_pattern_literal_prefix(path_a)
    pref_b = _owned_pattern_literal_prefix(path_b)
    return _is_segment_prefix(pref_a, pref_b) or _is_segment_prefix(pref_b, pref_a)

__all__ = [name for name in globals() if not name.startswith("__")]
