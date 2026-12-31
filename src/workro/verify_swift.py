"""Pure-stdlib Swift and Xcode targeted verify-command suggestion helpers (Python 3.9+ stdlib only)."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import posixpath
import re
import sys
from typing import Any, Dict, List, Optional, Set, Tuple


_SAFE_XCODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SWIFT_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SWIFT_SOURCE_EXTS = frozenset({".swift", ".m", ".mm", ".h", ".c", ".cpp", ".xcconfig", ".plist", ".storyboard", ".xib"})
_MISSING = object()


def _vs_attr(name: str, default: Any) -> Any:
    """Resolve a re-exported symbol through ``workro.verify_suggest`` when loaded so monkeypatches apply."""
    mod = sys.modules.get(f"{__package__}.verify_suggest" if __package__ else "workro.verify_suggest")
    if mod is None:
        return default
    val = getattr(mod, name, _MISSING)
    if val is _MISSING:
        return default
    orig = _LOCAL_DEFAULTS.get(name, _MISSING)
    if orig is not _MISSING and val is orig and default is not orig:
        return default
    return val


def _is_swift_relevant_path(norm: str) -> bool:
    base = posixpath.basename(norm)
    if base in ("Package.swift", "Package.resolved"):
        return True
    if any(seg.endswith((".xcodeproj", ".xcworkspace")) for seg in norm.split("/")):
        return True
    _, ext = posixpath.splitext(base)
    return ext.lower() in _vs_attr("_SWIFT_SOURCE_EXTS", _SWIFT_SOURCE_EXTS)


def _safe_top_level_xcodeprojs(root: Path) -> List[Path]:
    found: List[Path] = []
    safe_xcode_name_re = _vs_attr("_SAFE_XCODE_NAME_RE", _SAFE_XCODE_NAME_RE)
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name)
    except (OSError, RuntimeError):
        return found
    for entry in entries:
        if not entry.name.endswith(".xcodeproj"):
            continue
        stem = entry.name[:-len(".xcodeproj")]
        if not safe_xcode_name_re.fullmatch(stem):
            continue
        try:
            if entry.is_dir() and entry.resolve().is_relative_to(root):
                found.append(entry)
        except (OSError, RuntimeError):
            continue
    return found


def _find_xcode_scheme(root: Path, proj_dir: Path) -> str:
    schemes_dir = proj_dir / "xcshareddata" / "xcschemes"
    safe_xcode_name_re = _vs_attr("_SAFE_XCODE_NAME_RE", _SAFE_XCODE_NAME_RE)
    try:
        if schemes_dir.is_dir() and schemes_dir.resolve().is_relative_to(root):
            for entry in sorted(schemes_dir.iterdir(), key=lambda p: p.name):
                if not entry.name.endswith(".xcscheme"):
                    continue
                scheme = entry.name[:-len(".xcscheme")]
                if not safe_xcode_name_re.fullmatch(scheme):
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
    tokens = _vs_attr("_tokenize_swift_decl_header", _tokenize_swift_decl_header)(header)
    if not tokens:
        return None
    non_nl = [(idx, tok) for idx, tok in enumerate(tokens) if tok[0] != "nl"]
    if not non_nl:
        return None

    decl_keywords = _vs_attr("_SWIFT_DECL_KEYWORDS", _SWIFT_DECL_KEYWORDS)
    non_type_after_class = _vs_attr("_SWIFT_NON_TYPE_AFTER_CLASS", _SWIFT_NON_TYPE_AFTER_CLASS)
    decl_modifiers = _vs_attr("_SWIFT_DECL_MODIFIERS", _SWIFT_DECL_MODIFIERS)

    decl_pos: Optional[int] = None
    decl_kind = ""
    decl_name = ""
    name_pos = -1

    for pos_in_filtered in range(len(non_nl) - 1, -1, -1):
        tok_idx, (t_kind, t_val) = non_nl[pos_in_filtered]
        if t_kind != "word" or t_val not in decl_keywords:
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
        if t_val == "class" and next_val in non_type_after_class:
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
            if prev_kind == "word" and prev_val in decl_modifiers:
                j -= 2
                continue
        if t_kind == "word" and t_val in decl_modifiers:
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
    cleaned = _vs_attr("_strip_swift_comments", _strip_swift_comments)(text, mask_strings=True)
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

    parse_decl_header = _vs_attr("_parse_swift_decl_header", _parse_swift_decl_header)
    test_func_re = _vs_attr("_SWIFT_TEST_FUNC_RE", _SWIFT_TEST_FUNC_RE)
    test_attr_re = _vs_attr("_SWIFT_TEST_ATTR_RE", _SWIFT_TEST_ATTR_RE)
    swift_ident_re = _vs_attr("_SWIFT_IDENT_RE", _SWIFT_IDENT_RE)

    verified: Set[str] = set()
    for header, body in blocks:
        decl = parse_decl_header(header)
        if decl is None:
            continue
        kind, name, has_suite, has_test, inherits_xctestcase = decl
        if kind == "func":
            if has_test:
                return None
            continue
        if kind == "extension":
            if test_func_re.search(body) or test_attr_re.search(body):
                return None
            continue
        if kind in ("class", "struct", "actor", "enum"):
            if (kind == "class" and inherits_xctestcase) or has_suite:
                if not swift_ident_re.fullmatch(name):
                    return None
                verified.add(name)
            elif test_func_re.search(body) or test_attr_re.search(body):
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
    from .verify_suggest import _normalize_repo_path, _read_safe_checkout_text

    raw = _read_safe_checkout_text(root, "Package.swift")
    if raw is None:
        return None
    cleaned = _vs_attr("_strip_swift_comments", _strip_swift_comments)(raw, mask_strings=False)
    if cleaned is None:
        return None

    split_call_args = _vs_attr("_split_swift_call_args", _split_swift_call_args)
    parse_simple_str = _vs_attr("_parse_swift_simple_string_literal", _parse_swift_simple_string_literal)
    swift_ident_re = _vs_attr("_SWIFT_IDENT_RE", _SWIFT_IDENT_RE)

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
            args = split_call_args(cleaned[j + 1:k - 1])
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
                    lit = parse_simple_str(value)
                    if lit is None or not swift_ident_re.fullmatch(lit):
                        return None
                    target_name = lit
                elif label_name == "path":
                    has_path_arg = True
                    lit = parse_simple_str(value)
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
    from .verify_suggest import (
        _has_glob,
        _read_safe_checkout_text,
        _safe_checkout_dir,
        _safe_checkout_file,
    )

    has_package_swift = _safe_checkout_file(root, "Package.swift") is not None
    xcodeprojs = _vs_attr("_safe_top_level_xcodeprojs", _safe_top_level_xcodeprojs)(root)
    if not has_package_swift and not xcodeprojs:
        return []
    is_swift_relevant = _vs_attr("_is_swift_relevant_path", _is_swift_relevant_path)
    if not any(is_swift_relevant(path) for path in allowed_paths):
        return []

    if has_package_swift:
        target_map = _vs_attr("_parse_swift_package_test_targets", _parse_swift_package_test_targets)(root)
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

        verified_target_for_path = _vs_attr("_swift_verified_target_for_path", _swift_verified_target_for_path)
        swift_ident_re = _vs_attr("_SWIFT_IDENT_RE", _SWIFT_IDENT_RE)
        extract_swift_test_types = _vs_attr("_extract_swift_test_types", _extract_swift_test_types)

        tests_dir = _safe_checkout_dir(root, "Tests")
        for path in allowed_paths:
            if _has_glob(path) or not path.endswith(".swift"):
                continue
            parts = path.split("/")
            stem = parts[-1][:-6]
            if (len(parts) >= 2 and parts[0] == "Tests") or (
                verified_target_for_path(path, target_map) is not None
            ):
                _add_test_file(path)
            elif len(parts) >= 2 and parts[0] == "Sources" and swift_ident_re.fullmatch(stem):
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
            target_name = verified_target_for_path(test_rel, target_map)
            if target_name is not None:
                verified_targets.add(target_name)
            else:
                all_targets_verified = False
            text = _read_safe_checkout_text(root, test_rel)
            file_types = extract_swift_test_types(text) if text is not None else None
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
    scheme = _vs_attr("_find_xcode_scheme", _find_xcode_scheme)(root, chosen)
    return [f"xcodebuild test -project {chosen.name} -scheme {scheme}"]


__all__ = [
    "_SAFE_XCODE_NAME_RE",
    "_SWIFT_DECL_KEYWORDS",
    "_SWIFT_DECL_MODIFIERS",
    "_SWIFT_IDENT_RE",
    "_SWIFT_NON_TYPE_AFTER_CLASS",
    "_SWIFT_SOURCE_EXTS",
    "_SWIFT_TEST_ATTR_RE",
    "_SWIFT_TEST_FUNC_RE",
    "_extract_swift_test_types",
    "_find_xcode_scheme",
    "_is_swift_relevant_path",
    "_parse_swift_decl_header",
    "_parse_swift_package_test_targets",
    "_parse_swift_simple_string_literal",
    "_safe_top_level_xcodeprojs",
    "_split_swift_call_args",
    "_strip_swift_comments",
    "_suggest_swift_verify",
    "_swift_verified_target_for_path",
    "_tokenize_swift_decl_header",
]

_LOCAL_DEFAULTS: Dict[str, Any] = {name: globals()[name] for name in __all__}
