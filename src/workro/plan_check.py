"""Check parallel safety and dependency evidence in Workro task specs.

Each depends_on (alias hard_deps) entry has the form
{"id": producer, "evidence": {"kind": kind, "ref": ref}}.
Interfaces are declared in owned_interfaces and consumed via imports or reads.
File refs are literal paths covered by the producer's allowed_files and listed
in the consumer's reads or imports. Resource refs use shared_resources kind:name.
"""

from __future__ import annotations

import argparse
import ast
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
import configparser
from contextlib import contextmanager
from functools import partial
import graphlib
import hashlib
from datetime import datetime, timezone
from itertools import combinations
import json
import math
import os
from pathlib import Path, PureWindowsPath
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tokenize
from typing import Any, Dict, List, Optional, Set, Tuple

from workro import schema
from workro.scheduler_graph import GraphError, _shared_overlap, extract_shared_resources

EXIT_OK = 0
EXIT_CONFLICT = 1
EXIT_ERROR = 2

_GLOB_CHARS = frozenset({"*", "?", "["})
_ID_KEYS = ("id", "task_id", "title", "task_file")
_DEP_KEYS = ("depends_on", "hard_deps")
_VALID_DATA_LEVELS = frozenset({"normal", "local_only", "phi"})
_VALID_RISK_LEVELS = frozenset({"small", "normal", "high"})
_EMIT_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class _CliArgError(ValueError):
    """Structured CLI argument error emitted as JSON."""


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliArgError(message)


def _has_glob(segment: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in segment)


def literal_prefix(path: str) -> Tuple[str, ...]:
    """Return the case-insensitive, segment-wise literal prefix before the first glob char.

    Returns an empty tuple when the path starts with a glob, is empty/root,
    is absolute, escapes the repo root via '..', or contains '..' after a glob.
    """
    if not isinstance(path, str):
        return ()
    cleaned = path.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/"):
        return ()
    raw_parts = cleaned.split("/")
    segments: List[str] = []
    for idx, seg in enumerate(raw_parts):
        if seg in ("", "."):
            continue
        if _has_glob(seg):
            if any(later == ".." for later in raw_parts[idx + 1 :]):
                return ()
            break
        if seg == "..":
            if not segments:
                return ()
            segments.pop()
            continue
        segments.append(seg.casefold())
    return tuple(segments)


def _prefixes_conflict(pref_a: Tuple[str, ...], pref_b: Tuple[str, ...]) -> bool:
    if not pref_a or not pref_b:
        return True
    shorter, longer = (pref_a, pref_b) if len(pref_a) <= len(pref_b) else (pref_b, pref_a)
    return longer[: len(shorter)] == shorter


def paths_conflict(path_a: str, path_b: str) -> bool:
    """Return True if two allowed_files patterns may overlap in parallel execution.

    Rule: case-insensitive, segment-wise literal prefix before the first glob char
    ('*', '?', '['); any glob versus a literal path under its prefix conflicts;
    an empty literal prefix conflicts with everything.
    """
    return _prefixes_conflict(literal_prefix(path_a), literal_prefix(path_b))


def _validate_nonempty_str(val: Any, label: str, field: str) -> str:
    if type(val) is not str or not val.strip():
        raise ValueError(f"{label}: {field} must be a non-empty string")
    return val.strip()


def _validate_str_list(val: Any, label: str, field: str, *, allow_empty: bool) -> List[str]:
    if not isinstance(val, (list, tuple)):
        raise ValueError(f"{label}: {field} must be a list of non-empty strings")
    if not allow_empty and len(val) == 0:
        raise ValueError(f"{label}: {field} must be a non-empty list of strings")
    out: List[str] = []
    for item in val:
        if type(item) is not str or not item.strip():
            raise ValueError(f"{label}: {field} entries must be non-empty strings")
        out.append(item)
    return out


def _spec_id(spec: Mapping[str, Any], index: int) -> str:
    fallback = f"spec-{index}"
    resolved: Optional[str] = None
    for key in _ID_KEYS:
        if key not in spec:
            continue
        cleaned = _validate_nonempty_str(spec[key], resolved or fallback, key)
        if resolved is None:
            resolved = cleaned
    return resolved if resolved is not None else fallback


def _validate_risk(val: Any, label: str) -> str:
    if type(val) is not str or val not in _VALID_RISK_LEVELS:
        expected = ", ".join(sorted(_VALID_RISK_LEVELS))
        raise ValueError(f"{label}: invalid risk {val!r} (expected {expected})")
    return val


def _spec_error_label(filename: str, spec: Mapping[str, Any]) -> str:
    for key in ("id", "task_id", "title"):
        raw = spec.get(key)
        if type(raw) is str and raw.strip():
            name = raw.strip()
            return f"{filename} ({name})" if name != filename else filename
    return filename


def _validate_observed_work_kinds(val: Any, label: str) -> List[str]:
    if not schema.validate(val, schema.OBSERVED_WORK_KINDS_SCHEMA):
        expected = ", ".join(sorted(schema.OBSERVED_WORK_KINDS))
        raise ValueError(
            f"{label}: invalid observed_work_kinds {val!r} "
            f"(expected non-empty list of unique strings from {expected})"
        )
    return list(val)


def _validate_observed_est_lines(val: Any, label: str) -> int:
    if not schema.validate(val, schema.OBSERVED_EST_LINES_SCHEMA):
        raise ValueError(f"{label}: invalid observed_est_lines {val!r}")
    return val


def _validate_optional_fields(spec: Mapping[str, Any], label: str) -> None:
    if "verify" in spec:
        _validate_str_list(spec["verify"], label, "verify", allow_empty=True)
    if "data_level" in spec:
        val = spec["data_level"]
        if type(val) is not str or val not in _VALID_DATA_LEVELS:
            expected = ", ".join(sorted(_VALID_DATA_LEVELS))
            raise ValueError(f"{label}: invalid data_level {val!r} (expected {expected})")
    if "risk" in spec:
        _validate_risk(spec["risk"], label)
    if "observed_work_kinds" in spec:
        _validate_observed_work_kinds(spec["observed_work_kinds"], label)
    if "observed_est_lines" in spec:
        _validate_observed_est_lines(spec["observed_est_lines"], label)


def _spec_allowed_files(spec: Mapping[str, Any], label: str) -> List[str]:
    if spec.get("type") == "vm_accept":
        if spec.get("allowed_files", []) != [] or spec.get("owned_files", []) != []:
            raise ValueError(f"{label}: vm_accept cannot own files")
        _validate_str_list(spec.get("verify"), label, "verify", allow_empty=False)
        return []
    has_allowed = "allowed_files" in spec
    has_owned = "owned_files" in spec
    if not has_allowed and not has_owned:
        raise ValueError(f"{label}: missing required field 'allowed_files'")
    allowed = (
        _validate_str_list(spec["allowed_files"], label, "allowed_files", allow_empty=False)
        if has_allowed
        else None
    )
    owned = (
        _validate_str_list(spec["owned_files"], label, "owned_files", allow_empty=False)
        if has_owned
        else None
    )
    if allowed is not None and owned is not None and allowed != owned:
        raise ValueError(f"{label}: conflicting allowed_files and owned_files")
    return allowed if allowed is not None else owned  # type: ignore[return-value]


def _validate_evidence(
    evidence: Any, producer: Mapping[str, Any], consumer: Mapping[str, Any],
    owned: Sequence[str], edge: str,
) -> None:
    from workro.accept import path_within_owned_files

    if not isinstance(evidence, Mapping) or "kind" not in evidence or "ref" not in evidence:
        raise GraphError(edge, code="missing_dependency_evidence")
    kind, ref = evidence["kind"], evidence["ref"]
    if kind not in ("file", "interface", "resource"):
        raise GraphError(f"{edge}: {kind!r}", code="unknown_evidence_kind")
    if not isinstance(ref, str) or not ref.strip() or ref != ref.strip():
        raise GraphError(f"{edge}: expected a non-empty ref", code="invalid_evidence_ref")
    if kind == "resource":
        try:
            named = extract_shared_resources({"shared_resources": [ref]})
        except GraphError as exc:
            raise GraphError(f"{edge}: {ref!r}", code="invalid_evidence_ref") from exc
        left, right = extract_shared_resources(producer), extract_shared_resources(consumer)
        valid = bool(_shared_overlap(named & left, right) or _shared_overlap(named & right, left))
    else:
        consumed = ref in consumer.get("reads", ()) or ref in consumer.get("imports", ())
        if kind == "file":
            valid = consumed and not _has_glob(ref) and path_within_owned_files(ref, owned)
        else:
            valid = consumed and ref in producer.get("owned_interfaces", ())
    if not valid:
        raise GraphError(f"{edge}: {kind} {ref!r}", code="decorative_dependency")


def _normalize_specs(
    specs: Sequence[Mapping[str, Any]],
) -> Tuple[List[str], List[List[str]], Dict[int, List[int]]]:
    if isinstance(specs, (str, bytes)) or not isinstance(specs, Sequence):
        raise ValueError("specs must be a sequence of task-spec mappings")
    ids: List[str] = []
    files_by_idx: List[List[str]] = []
    index_by_id: Dict[str, int] = {}

    for idx, spec in enumerate(specs):
        if not isinstance(spec, Mapping):
            raise ValueError(f"spec at index {idx} must be a mapping")
        if not spec:
            raise ValueError(f"spec at index {idx} must not be empty")
        label = _spec_id(spec, idx)
        if label in index_by_id:
            raise ValueError(f"duplicate task id: {label!r}")
        index_by_id[label] = idx
        ids.append(label)
        _validate_optional_fields(spec, label)
        files_by_idx.append(_spec_allowed_files(spec, label))
        for field in ("reads", "imports", "owned_interfaces"):
            if field in spec:
                _validate_str_list(spec[field], label, field, allow_empty=True)

    adj: Dict[int, List[int]] = {}
    for idx, spec in enumerate(specs):
        targets: Dict[int, None] = {}
        for key in _DEP_KEYS:
            entries = spec.get(key, ())
            if not isinstance(entries, (list, tuple)):
                raise ValueError(f"{ids[idx]}: {key} must be a list")
            for item in entries:
                edge = item if isinstance(item, Mapping) else {"id": item}
                dep = _validate_nonempty_str(edge.get("id"), ids[idx], key)
                if dep not in index_by_id:
                    raise GraphError(f"task {ids[idx]!r} references missing dependency {dep!r}", code="missing_dependency")
                target = index_by_id[dep]
                _validate_evidence(edge.get("evidence"), specs[target], spec, files_by_idx[target], f"{ids[idx]} -> {dep}")
                targets[target] = None
        adj[idx] = list(targets)

    return ids, files_by_idx, adj


def dependency_graph(specs: Sequence[Mapping[str, Any]]) -> Dict[str, Tuple[str, ...]]:
    """Return normalized task predecessors, requiring every dependency to be present."""
    ids, _, adj = _normalize_specs(specs)
    _, _, cycles = _toposort_waves_and_cycles(ids, adj)
    if cycles:
        raise GraphError(json.dumps(cycles), code="dependency_cycle")
    return {label: tuple(ids[dep] for dep in adj[idx]) for idx, label in enumerate(ids)}


def _allowed_batch_paths(
    files: Sequence[str], label: str, checkout: Optional[Path],
) -> List[str]:
    from workro.scheduler_graph import validate_owned_entry

    allowed: List[str] = []
    for raw_path in files:
        try:
            if PureWindowsPath(raw_path).drive:
                raise ValueError("expected a repo-relative path")
            pattern = validate_owned_entry(raw_path, strict_canonical=False)
        except ValueError as exc:
            raise ValueError(f"{label}: invalid allowed_files path {raw_path!r}: {exc}") from exc
        allowed.append(pattern)
        if checkout is None:
            continue
        try:
            resolved = (checkout / pattern).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label}: cannot resolve allowed_files path {raw_path!r}: {exc}") from exc
        if not resolved.is_relative_to(checkout):
            raise ValueError(f"{label}: allowed_files path {raw_path!r} is outside the repo checkout")
        canonical = resolved.relative_to(checkout).as_posix()
        if canonical != pattern:
            allowed.append(canonical if canonical != "." else "**")
    return allowed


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


def _ancestors(
    deps: Mapping[str, Sequence[str]], waves: Sequence[Sequence[str]],
) -> Dict[str, Set[str]]:
    ancestors: Dict[str, Set[str]] = {}
    for wave in waves:
        for node in wave:
            predecessors = set(deps[node])
            for dep in deps[node]:
                predecessors.update(ancestors[dep])
            ancestors[node] = predecessors
    return ancestors


def _reject_unordered_overlaps(
    deps: Mapping[str, Sequence[str]],
    waves: Sequence[Sequence[str]],
    files: Mapping[str, Sequence[str]],
    resources: Mapping[str, Set[Tuple[str, str]]],
) -> None:
    from workro.accept import _owned_pattern_literal_prefix

    ancestors = _ancestors(deps, waves)
    prefixes = {
        node: [(path, tuple(seg.casefold() for seg in _owned_pattern_literal_prefix(path))) for path in paths]
        for node, paths in files.items()
    }
    for left, right in combinations(deps, 2):
        if left in ancestors[right] or right in ancestors[left]:
            continue
        for path_a, prefix_a in prefixes[left]:
            for path_b, prefix_b in prefixes[right]:
                if _prefixes_conflict(prefix_a, prefix_b):
                    raise ValueError(
                        f"batch conflict: file_overlap between nodes {left!r} and {right!r} "
                        f"({path_a!r}, {path_b!r}) without dependency ordering"
                    )
        conflict = _shared_overlap(resources[left], resources[right])
        if conflict:
            raise ValueError(
                f"batch conflict: overlapping_shared_resources between nodes {left!r} and {right!r} "
                f"({sorted(conflict)!r}) without dependency ordering"
            )


def _file_interface_parents(spec: Mapping[str, Any]) -> Set[str]:
    return {
        edge["id"].strip()
        for key in _DEP_KEYS
        for edge in spec.get(key, ())
        if isinstance(edge, Mapping)
        and isinstance(edge.get("evidence"), Mapping)
        and edge["evidence"].get("kind") in ("file", "interface")
    }


def _reject_unmergeable_dependency_bases(
    specs_by_id: Mapping[str, Mapping[str, Any]],
    waves: Sequence[Sequence[str]],
) -> None:
    """Reject nodes whose file/interface parents lack a single covering ancestor tip."""
    fi_ancestors: Dict[str, Set[str]] = {}
    for wave in waves:
        for node in wave:
            fi_parents = sorted(_file_interface_parents(specs_by_id[node]))
            if len(fi_parents) > 1:
                covering = next(
                    (
                        parent
                        for parent in fi_parents
                        if all(dep == parent or dep in fi_ancestors[parent] for dep in fi_parents)
                    ),
                    None,
                )
                if covering is None:
                    joined = ", ".join(repr(parent) for parent in fi_parents)
                    raise GraphError(
                        f"batch conflict: unmergeable_dependency_base on node {node!r}: "
                        f"file/interface predecessors {joined} lack a single common covering parent; "
                        f"serialize their file/interface chain or use resource edges for non-code ordering",
                        code="unmergeable_dependency_base",
                    )
            inherited = set(fi_parents)
            for parent in fi_parents:
                inherited.update(fi_ancestors[parent])
            fi_ancestors[node] = inherited


def overlap_paths(allowed: Sequence[str], resources: Iterable[Tuple[str, str]]) -> List[str]:
    """Return the paths that count for a task's overlap: listed files, then generated artifacts."""
    return [*allowed, *sorted(name for kind, name in resources if kind == "generated_artifact")]


def prepare_dependency_batch(
    paths: Sequence[str],
    repo: str,
    validate_wave: Any,
    parse_placement: Any,
    *,
    checkout: Optional[str | Path | Callable[[], str | Path]] = None,
    data_level: str = "normal",
    reject_unmergeable_bases: bool = True,
) -> Optional[Tuple[Dict[str, Tuple[int, str, Mapping[str, Any]]], Dict[str, Tuple[str, ...]]]]:
    """Return ``(entries, deps)`` when a spec declares dependencies, else None.

    Cycles, missing dependencies, unmergeable file/interface dependency bases
    (when ``reject_unmergeable_bases`` is True, the default), and overlaps
    between tasks that are not ordered by a transitive dependency raise
    ``ValueError`` before launch. Unreadable JSON returns None so the flat
    loader can emit its usual per-file diagnostic. An explicit checkout enables
    verify and symlink containment checks and the advisory for unlisted
    companion tests, which never count for overlap.
    A checkout callback defers operator configuration lookup until a dependency
    manifest has been parsed and its edges validated.
    """
    from workro.accept import path_within_owned_files
    from workro.vm_adapter import valid_vm_verify_commands, vm_accept_sha

    try:
        specs = [
            (idx, path, json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_no_dup_object_pairs))
            for idx, path in enumerate(paths, 1)
        ]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    for _, path, spec in specs:
        if isinstance(spec, dict):
            label = _spec_error_label(path, spec)
            if "risk" in spec:
                _validate_risk(spec["risk"], label)
            if "observed_work_kinds" in spec:
                _validate_observed_work_kinds(spec["observed_work_kinds"], label)
            if "observed_est_lines" in spec:
                _validate_observed_est_lines(spec["observed_est_lines"], label)
    if not any(isinstance(spec, dict) and (
        "depends_on" in spec or ("hard_deps" in spec and spec["hard_deps"] != [])
        or spec.get("type") == "vm_accept"
    ) for _, _, spec in specs):
        return None
    entries: Dict[str, Tuple[int, str, Mapping[str, Any]]] = {}
    for idx, path, spec in specs:
        if isinstance(spec, dict) and isinstance(spec.get("hard_deps"), list) and any(
            isinstance(dep, str) for dep in spec["hard_deps"]
        ):
            raise GraphError(f"{path}: hard_deps entries require an id and evidence", code="missing_dependency_evidence")
        if not isinstance(spec, dict) or any(not isinstance(spec.get(key), str) or not spec[key].strip()
                for key in (("id",) if spec.get("type") == "vm_accept" else ("id", "task_file", "title"))):
            raise ValueError(f"{path}: expected non-empty id, task_file and title")
        if "placement_constraint" in spec and parse_placement(spec["placement_constraint"])[0] is not None:
            raise ValueError(f"{path}: invalid placement_constraint {spec['placement_constraint']!r}")
        if spec.get("type") != "vm_accept" and "allowed_files" not in spec:
            raise ValueError(f"{path}: missing required field 'allowed_files'")
        entries[spec["id"].strip()] = (idx, path, spec)
    ids, allowed_files, adj = _normalize_specs([spec for _, _, spec in specs])
    waves_idx, _, cycles = _toposort_waves_and_cycles(ids, adj)
    if cycles:
        conflicts = [{"kind": "dependency_cycle", "cycle": cycle} for cycle in cycles]
        raise GraphError(f"batch conflict: {json.dumps(conflicts)}", code="dependency_cycle")
    waves = [[ids[idx] for idx in wave] for wave in waves_idx]
    deps = {node: tuple(ids[dep] for dep in adj[idx]) for idx, node in enumerate(ids)}
    for node, (_, path, spec) in entries.items():
        if spec.get("type") != "vm_accept":
            continue
        if not valid_vm_verify_commands(spec["verify"]):
            raise ValueError(f"{path}: invalid vm_accept verify commands")
        if _effective_spec_cli_level(spec, data_level) != "normal":
            raise ValueError(f"{path}: vm_accept requires normal data_level")
        if "sha" in spec:
            if not vm_accept_sha(spec["sha"]):
                raise ValueError(f"{path}: invalid vm_accept sha")
        else:
            parents = [entries[dep][2] for dep in deps[node]]
            if (len(parents) != 1 or parents[0].get("type") == "vm_accept"
                    or _effective_spec_cli_level(parents[0], data_level) != "normal"):
                raise ValueError(f"{path}: vm_accept requires a SHA or one normal implement dependency")

    root = None
    if checkout is not None:
        try:
            root = Path(checkout() if callable(checkout) else checkout).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"batch checkout cannot be resolved: {exc}") from exc
        if not root.is_dir():
            raise ValueError(f"batch checkout must be a directory: {root}")

    files: Dict[str, List[str]] = {}
    allowed_by_node: Dict[str, List[str]] = {}
    resources: Dict[str, Set[Tuple[str, str]]] = {}
    for node, raw_files in zip(ids, allowed_files):
        _, path, spec = entries[node]
        if root is not None:
            _validate_str_list(spec.get("verify", []), path, "verify", allow_empty=False)
        allowed = _allowed_batch_paths(raw_files, path, root)
        allowed_by_node[node] = allowed
        try:
            resources[node] = set(extract_shared_resources(spec))
        except GraphError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        files[node] = overlap_paths(allowed, resources[node])

    missing_tests: Dict[str, List[str]] = {}
    if root is not None:
        test_imports = _checkout_test_imports(root)
        source_paths = set().union(*test_imports.values())
        existing_sources = {path for path in source_paths if (root / path).is_file()}
        for node, allowed in allowed_by_node.items():
            # An exact declaration can name a module the task will create. A
            # glob or directory covers only actual source files in the checkout.
            owned_sources = source_paths.intersection(allowed)
            owned_sources.update(
                source for source in existing_sources - owned_sources
                if path_within_owned_files(source, allowed)
            )
            for test, sources in test_imports.items():
                if not sources.isdisjoint(owned_sources) and not path_within_owned_files(test, allowed):
                    missing_tests.setdefault(node, []).append(test)

    _reject_unordered_overlaps(deps, waves, files, resources)
    if reject_unmergeable_bases:
        _reject_unmergeable_dependency_bases({node: entry[2] for node, entry in entries.items()}, waves)
    if missing_tests:
        companions = [
            f"  companion-test {node}: {', '.join(tests)}"
            for node, tests in sorted(missing_tests.items())
        ]
        print(
            "plan check advisory; unlisted companion tests (not refused):\n" + "\n".join(companions),
            file=sys.stderr,
        )
    for wave in waves:
        validate_wave([(idx, path, {**spec, "hard_deps": []}) for idx, path, spec in (entries[node] for node in wave)], repo)
    return entries, deps


def drive_dependency_batch(pool: Any, worker: Any, entries: Mapping[str, Any], deps: Mapping[str, Sequence[str]], cap: int, history: Any, batch: str) -> bool:
    """Launch ready specs whose workers return an accepted tip or signal failure."""
    if cap < 1:
        raise ValueError("dependency batch worker cap must be positive")
    sorter = graphlib.TopologicalSorter(deps)
    sorter.prepare()
    events = {node: {"type": "supervisor_message", "graph": batch, "feature": node, "sample_ref": f"{batch}-{entry[0]}"} for node, entry in entries.items()}
    history.append_many([{**event, "status": "planned", "reason": f"depends_on={json.dumps(deps[node])}"} for node, event in events.items()])
    ready: deque[str] = deque(sorter.get_ready())
    active: Dict[Any, str] = {}
    failed: Dict[str, str] = {}
    accepted: Dict[str, str] = {}
    inherited: Dict[str, Set[str]] = {}
    while ready or active:
        while ready and len(active) < cap:
            node = ready.popleft()
            upstream = next((failed[dep] for dep in deps[node] if dep in failed), None)
            if upstream is None:
                spec = entries[node][2]
                parents = _file_interface_parents(spec)
                # One base commit must contain every producer revision. A parent
                # can cover another via its own inherited base or the same tip.
                base_parent = next((parent for parent in sorted(parents)
                                    if all(dep in inherited[parent] or accepted[dep] == accepted[parent]
                                           for dep in parents)), None)
                if not parents or base_parent is not None:
                    inherited[node] = parents | set().union(*(inherited[dep] for dep in parents))
                    args = (accepted[base_parent],) if base_parent is not None else ()
                    active[pool.submit(worker, entries[node], *args)] = node
                    continue
                reason = f"file/interface predecessors {', '.join(sorted(parents))} lack a common accepted base tip"
            else:
                reason = f"upstream task {upstream!r} failed"
            history.append({**events[node], "status": "skipped", "reason": reason})
            print(f"[{batch}] skipped {node!r}: {reason}", file=sys.stderr)
            failed[node] = upstream or node
            sorter.done(node)
            ready.extend(sorter.get_ready())
        if not active:
            continue
        done, _pending = wait(active, return_when=FIRST_COMPLETED)
        for future in done:
            node = active.pop(future)
            tip = future.result()
            history.append({**events[node], "status": "succeeded" if tip else "failed"})
            if tip:
                accepted[node] = tip
            else:
                failed[node] = node
            sorter.done(node)
        ready.extend(sorter.get_ready())
    return not failed


def _effective_spec_cli_level(spec: Mapping[str, Any], cli_level: str) -> str:
    from workro import policy

    if type(cli_level) is not str or cli_level not in policy.VALID_DATA_LEVELS:
        raise ValueError(f"{policy.INVALID_DATA_LEVEL_REASON}: invalid data_level {cli_level!r}")
    if "data_level" not in spec:
        return cli_level
    spec_level = spec["data_level"]
    if type(spec_level) is not str or spec_level not in policy.VALID_DATA_LEVELS:
        raise ValueError(f"{policy.INVALID_DATA_LEVEL_REASON}: invalid data_level {spec_level!r}")
    return policy._stricter_data_level(cli_level, spec_level)


def _existing_run_handover_level(
    events: Sequence[Mapping[str, Any]],
    state_dir_path: str,
    run_id: str,
    *,
    vm_accept: bool = False,
) -> Optional[str]:
    from workro import cli, policy

    target_id = f"{run_id}-vm-accept" if vm_accept else f"{run_id}-impl"
    levels: List[str] = []
    for ev in events:
        if ev.get("type") != "handover":
            continue
        if "graph" in ev:
            rec = cli._handover_record(ev, state_dir_path)
            writer_node = rec.get("writer_node")
            if ev.get("node") == target_id or (
                not vm_accept and isinstance(writer_node, dict) and writer_node.get("id") == target_id
            ):
                levels.append(cli._effective_handover_data_level(rec, ev))
        elif ev.get("node") == target_id and "data_level" in ev:
            levels.append(ev["data_level"])
    return policy._stricter_data_level(*levels) if levels else None


def _decide_entry_data_level(
    policy_level: str,
    cli_level: str,
    existing_level: Optional[str],
    *,
    repo: str,
    run_id: str,
    label: str = "",
    vm_accept: bool = False,
) -> str:
    from workro import policy

    if type(cli_level) is not str or cli_level not in policy.VALID_DATA_LEVELS:
        raise ValueError(f"{policy.INVALID_DATA_LEVEL_REASON}: invalid data_level {cli_level!r}")
    if existing_level is not None and policy.DATA_LEVEL_RANK[cli_level] > policy.DATA_LEVEL_RANK[existing_level]:
        raise ValueError(
            f"{policy.RESUME_DATA_LEVEL_TIGHTER_REASON}: --data-level {cli_level!r} is stricter than "
            f"existing handover level {existing_level!r} for run {run_id!r}; start a new run"
        )
    candidates = [cli_level, policy_level]
    if existing_level is not None:
        candidates.append(existing_level)
    effective = policy._stricter_data_level(*candidates)
    if effective == policy.NO_MODEL_LEVEL:
        suffix = f" ({label})" if label else ""
        raise ValueError(f"{policy.DATA_LEVEL_NO_MODEL_REASON}: data_level 'phi' forbids all model calls for repo {repo!r}{suffix}")
    if vm_accept and effective != "normal":
        prefix = f"{label}: " if label else ""
        raise ValueError(f"{prefix}vm_accept requires normal data_level")
    return effective


def decide_run_data_level(
    state_dir_path: str,
    cfg_dir: str,
    repo: str,
    cli_data_level: str,
    *,
    run_id: str,
) -> Tuple[str, Dict[str, Any]]:
    """Derive effective run data level from CLI, current policy, and existing handovers without creating state_dir."""
    from workro import cli, policy

    merged, err_reason, err_msg = policy.load_repo_policy_checked(config_dir=cfg_dir)
    if merged is None:
        raise ValueError(f"{err_reason}: {err_msg}")
    pdec = policy.classify_repo_policy(repo, merged)
    if not pdec.ok:
        raise ValueError(f"{pdec.reason}: {pdec.message}")
    resolved_sd, events = cli._read_ledger_events_readonly(state_dir_path)
    existing = _existing_run_handover_level(events, resolved_sd, run_id)
    effective = _decide_entry_data_level(pdec.policy_level, cli_data_level, existing, repo=repo, run_id=run_id)
    return effective, merged


def preflight_batch_data_levels(
    specs: Sequence[Tuple[int, str, Mapping[str, Any]]],
    *,
    batch: Optional[str],
    state_dir_path: Optional[str],
    cfg_dir: str,
    repo: str,
    cli_data_level: str,
    effective_levels: Optional[Dict[int, str]] = None,
) -> Tuple[Dict[int, str], Dict[str, Any]]:
    """Decide data levels for every batch entry before any state directory is created or task launched.

    When given, ``effective_levels`` is filled with the decided level of each entry, existing handovers included.
    """
    from workro import cli, policy

    merged, err_reason, err_msg = policy.load_repo_policy_checked(config_dir=cfg_dir)
    if merged is None:
        raise ValueError(f"{err_reason}: {err_msg}")
    pdec = policy.classify_repo_policy(repo, merged)
    if not pdec.ok:
        raise ValueError(f"{pdec.reason}: {pdec.message}")
    resolved_sd, events = (
        cli._read_ledger_events_readonly(state_dir_path)
        if state_dir_path is not None
        else (None, [])
    )
    spec_cli_levels: Dict[int, str] = {}
    for index, filename, spec in specs:
        spec_cli = _effective_spec_cli_level(spec, cli_data_level)
        rid = f"{batch}-{index}" if batch else f"entry-{index}"
        is_vm = spec.get("type") == "vm_accept"
        existing = (
            _existing_run_handover_level(events, resolved_sd, rid, vm_accept=is_vm)
            if (batch and resolved_sd is not None and events)
            else None
        )
        effective = _decide_entry_data_level(
            pdec.policy_level, spec_cli, existing,
            repo=repo, run_id=rid, label=filename, vm_accept=is_vm,
        )
        if effective_levels is not None:
            effective_levels[index] = effective
        spec_cli_levels[index] = spec_cli
    return spec_cli_levels, merged


def run_task_specs(a, raw_argv, levels, driver, run_task, pool_factory, run_json):
    """Validate and run the batch requested by the workro-run CLI."""
    from workro import accept, dispatch, engine_pin, exec_local, ledger, policy, route

    batch = a.run_id or f"run-{time.time_ns()}-{os.getpid()}"
    cfg_dir = policy.resolve_config_dir(a.config_dir).resolve()
    sd = state_dir(cfg_dir, a.state_dir)
    checkout = None

    def fixed_checkout():
        nonlocal checkout
        cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
        if not (path := cfg.repos.get(a.repo)):
            raise ValueError(f"batch: local-exec.json missing repos[{a.repo!r}]")
        checkout = Path(path).resolve(strict=True)
        return checkout

    dag = prepare_dependency_batch(a.task_spec, a.repo, dispatch.validate_batch_specs,
                                   route.parse_run_placement_constraint, checkout=fixed_checkout,
                                   data_level=a.data_level)
    example_dir = driver.parent.parent / "config"
    if dag:
        entries, deps = dag
        specs = list(entries.values())
        dispatch.batch_worker_cap(a.config_dir, example_dir=example_dir)  # Refuse invalid limits first.
    else:
        specs, _ = dispatch.prepare_batch(
            a.task_spec, a.repo, levels, a.config_dir,
            example_dir=example_dir, data_level=a.data_level,
            default_placement=getattr(a, "implement_placement", None),
        )
    for _, filename, spec in specs:
        if "est_lines" in spec and (type(spec["est_lines"]) is not int or spec["est_lines"] < 0):
            raise ValueError(f"{filename}: invalid est_lines")
        if "observed_work_kinds" in spec:
            _validate_observed_work_kinds(spec["observed_work_kinds"], filename)
        if "observed_est_lines" in spec:
            _validate_observed_est_lines(spec["observed_est_lines"], filename)
        if "risk" in spec:
            _validate_risk(spec["risk"], _spec_error_label(filename, spec))
    effective_levels: Dict[int, str] = {}
    spec_cli_levels, _ = preflight_batch_data_levels(
        specs, batch=a.run_id, state_dir_path=sd, cfg_dir=str(cfg_dir), repo=a.repo, cli_data_level=a.data_level,
        effective_levels=effective_levels,
    )
    # A resumed run can be bound to a stricter level by its handover, so size the pool only now.
    cloud_eligible = dispatch.count_cloud_eligible_specs(
        specs, a.repo, a.config_dir, example_dir=example_dir, data_level=a.data_level,
        default_placement=getattr(a, "implement_placement", None), effective_levels=effective_levels,
    )
    worker_cap = dispatch.batch_worker_cap(
        a.config_dir, example_dir=example_dir, cloud_eligible_specs=cloud_eligible,
    )
    exec_local._validate_identifier(batch, "run_id")
    try:
        engine_pin.hold_run_lock(Path(sd, "batch-locks", batch))
        for index, _, _ in specs:
            task_run_dir = Path(sd, "runs", f"{batch}-{index}")
            if task_run_dir.exists():
                engine_pin.hold_run_lock(task_run_dir)
    except engine_pin.EngineStartRefused as exc:
        raise ValueError("engine start check refused: " + str(exc)) from exc
    batch_resume = [str(driver), *accept.driver_resume_args(raw_argv, batch, sd)]
    if dag:
        history = ledger.Ledger(sd)
        manifest_nodes = record_manifest_nodes(history, batch, entries, deps)

    def worker(entry, upstream_tip=None):
        index, filename, spec = entry
        rid = f"{batch}-{index}"
        cmd = batch_resume
        try:
            if spec.get("type") == "vm_accept":
                vm_args = argparse.Namespace(**vars(a))
                vm_args.data_level = spec_cli_levels[index]
                vm_args.risk = spec.get("risk", a.risk)
                return dispatch.drive_vm_accept(entry, dag, batch, vm_args, history, run_json)
            args = argparse.Namespace(**vars(a))
            args.task_file = str(Path(filename).parent / spec["task_file"])
            args.allowed_file, args.verify, args.title = spec["allowed_files"], spec.get("verify", []), spec["title"]
            args.run_id, args.checkout, args.upstream_tip = rid, checkout, upstream_tip
            if dag:
                task_id = spec["id"].strip()
                args.on_ci_complete = partial(record_ci_run, history, task_id, manifest_nodes[task_id])
                args.on_base_pinned = partial(record_task_base, history, batch, task_id)
            args.base_sha = upstream_tip if upstream_tip is not None else a.base_sha
            args.data_level = spec_cli_levels[index]
            args.risk = spec.get("risk", a.risk)
            args.implement_placement = spec.get("placement_constraint", a.implement_placement)
            args.est_lines = spec.get("est_lines")
            args.observed_work_kind = list(spec["observed_work_kinds"]) if "observed_work_kinds" in spec else None
            args.observed_est_lines = spec.get("observed_est_lines")
            cmd = [str(driver), "--repo", a.repo, "--data-level", args.data_level,
                   "--task-file", args.task_file, "--title", args.title, "--run-id", rid]
            for flag in (
                "allowed_file", "verify", "config_dir", "state_dir", "risk",
                "base_branch", "base_sha", "plan_file", "poll_interval", "timeout",
                "implement_placement", "est_lines", "observed_work_kind", "observed_est_lines",
            ):
                value = getattr(args, flag)
                for item in (value if isinstance(value, list) else [value]):
                    if item is not None:
                        cmd.extend(("--" + flag.replace("_", "-"), str(item)))
            if a.no_rework:
                cmd.append("--no-rework")
            if getattr(a, "no_auto_merge", False):
                cmd.append("--no-auto-merge")
            if a.scope_check_off:
                cmd.append("--scope-check-off")
            tip = run_task(args, cmd[1:], batch=True)
            print(f"[{rid}] Next command: gh pr list --repo {shlex.quote(a.repo)}")
            return tip
        except (Exception, SystemExit) as exc:
            print(f"[{rid}] {filename}: {exc}\n[{rid}] Next command: {shlex.join(batch_resume if dag else cmd)}", file=sys.stderr)
            return False
    with pool_factory(max_workers=min(worker_cap, len(specs))) as pool:
        if dag is None:
            return all(list(pool.map(worker, specs)))
        return drive_dependency_batch(pool, worker, entries, deps, worker_cap, history, batch)


def preflight_checkout(cfg_dir: str, repo: str, env: dict[str, str], retry_failed=False, placement=None, data_level=None, risk="normal", estimate=None, owned_files=None, repo_policy=None, *, run_ok, fail) -> tuple[str, str, str, str, object]:
    from workro import accept, cli, dispatch, exec_local, orca_probe, route

    try:
        cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
    except exec_local.ExecLocalError as exc:
        fail(f"preflight: invalid config in {cfg_dir}: {exc}")
    rp_arg = route._UNSET if repo_policy is None else repo_policy
    if (lanes_err := route.preflight_lanes_config(cfg_dir, repo=repo if placement is not None else None, placement_constraint=placement, data_level=data_level, repo_policy=rp_arg)) and not (retry_failed and lanes_err.startswith("rated_lane_not_live (")):
        fail(f"preflight: {lanes_err}")
    if placement is not None:
        routing_cfg = route.load_config(config_dir=cfg_dir, _repo_policy=rp_arg)
        if "reason" in routing_cfg: fail(f"preflight: {routing_cfg['reason']}")
        node = {"type": "implement", "stage": "build", "repo": repo, "data_level": data_level, "risk": risk, "data": cli._derive_node_data(repo, data_level, routing_cfg)}
        if estimate is not None: node.update(est_lines=estimate, owned_files=owned_files)
        decision = route.route(node, routing_cfg, {}, datetime.now(timezone.utc).isoformat(),
                               placement_constraint=placement, static_preflight=True)
        # With no readings, these exclusions identify lanes that passed the static routing checks.
        if decision.get("reason") and not any(item["reason"] == "account_reading_missing" or item["reason"].endswith(":reading_stale") for item in decision.get("excluded", ())):
            fail(f"preflight: {dispatch.format_failure_detail(decision, None)}")
    cfg_repo, sel = cfg.repos.get(repo), cfg.repo_selectors.get(repo)
    if not cfg_repo or not os.path.isdir(cfg_repo):
        fail(f"preflight: local-exec.json missing valid repos[{repo!r}]: {cfg_repo!r}")
    if not (pid := orca_probe.extract_repo_project_id(sel)): fail(f"preflight: local-exec.json missing valid repo_selectors[{repo!r}] (expected id:<project_id>)")
    list_cmd = orca_probe.build_repo_list_argv(cfg.orca_cmd)
    repos = (accept.parse_driver_response(run_ok(list_cmd, env, "preflight: orca repo list", shlex.join(list_cmd))).get("result") or {}).get("repos") or []
    match = next((r for r in repos if isinstance(r, dict) and r.get("id") == pid), None)
    if not match or not isinstance(match.get("path"), str) or not match["path"].strip():
        fail(f"preflight: Orca repo {sel} for {repo} not found in orca repo list", shlex.join(list_cmd))
    real_cfg, real_orca = os.path.realpath(cfg_repo), os.path.realpath(match["path"])
    if real_cfg != real_orca: fail(f"preflight: local-exec.json repos[{repo!r}] ({real_cfg}) != Orca registered path ({real_orca})")
    if not cfg.repo_push_urls.get(repo): fail(f"preflight: local-exec.json missing repo_push_urls[{repo!r}]")
    probe_cmd = [sys.executable, str(Path(__file__).resolve().parents[2] / "scripts" / "probe_orca.py"), "--config-dir", cfg_dir]
    run_ok(probe_cmd, env, "preflight: probe_orca.py", f"WORKRO_CONFIG_DIR={shlex.quote(cfg_dir)} {shlex.join(probe_cmd)}")
    return cfg.orca_cmd, cfg.git_cmd, real_cfg, cfg.repo_push_urls[repo], cfg.push_credential


def state_dir(config_dir, explicit):
    return os.path.realpath(os.path.expanduser(explicit or os.environ.get("WORKRO_STATE_DIR") or str(Path(config_dir, "state"))))


def _read_run_metadata(path):
    from workro import accept, dispatch

    if accept._has_symlink_component(path):
        raise ValueError("batch metadata path contains a symlink")
    metadata = json.loads(dispatch.read_regular_text(str(path)), object_pairs_hook=_no_dup_object_pairs) if path.exists() else {}
    if not isinstance(metadata, dict):
        raise ValueError("batch metadata must be a JSON object")
    return metadata


def _manifest_metadata(state_dir):
    # Resolve the state dir exactly as Ledger and the driver do, so a symlinked
    # path component (for example macOS /var -> /private/var) reads the same file
    # that record_manifest_nodes wrote. Any refusal to read the metadata raises:
    # silently returning no edges would drop declared ordering (fail open).
    from workro import ledger

    resolved = ledger.resolve_state_dir(os.fspath(state_dir))
    return _read_run_metadata(Path(resolved, "run-metadata.json"))


def declared_node_order(state_dir, events):
    """Return ``(edges, terminal)`` recorded by a dependency batch in ``state_dir``.

    ``edges`` maps a runtime child node to the runtime parents of its validated
    depends_on edges. ``terminal`` holds runtime nodes whose latest batch status
    is failed or skipped. A missing metadata file means no batch recorded edges;
    unreadable, refused or malformed metadata raises instead of yielding no edges.
    """
    metadata = _manifest_metadata(state_dir)
    raw_edges = metadata.get("node_dependency_edges")
    edges: Dict[str, Tuple[str, ...]] = {}
    if isinstance(raw_edges, dict):
        for child, parents in raw_edges.items():
            if isinstance(parents, list) and all(type(parent) is str and parent for parent in parents):
                edges[child] = tuple(parents)
    node_map = metadata.get("manifest_node_map")
    latest: Dict[str, Tuple[str, str]] = {}
    for event in events if isinstance(node_map, dict) else ():
        graph, ref, feature, status = (event.get(key) for key in ("graph", "sample_ref", "feature", "status"))
        if (event.get("type") == "supervisor_message" and type(graph) is str and graph
                and type(ref) is str and ref.startswith(f"{graph}-") and type(feature) is str
                and type(status) is str):
            latest[ref] = (feature, status)
    terminal = {
        node_map[feature] for ref, (feature, status) in latest.items()
        if status in ("failed", "skipped") and type(node_map.get(feature)) is str
        and node_map[feature].startswith(f"{ref}-")
    }
    return edges, frozenset(terminal)


_MANIFEST_NODE_RE = re.compile(r"(.+)-[0-9]+-(?:impl|vm-accept)")


def manifest_node_batch(node):
    """Return the batch run ID encoded in a runtime node ``{batch}-{index}-{suffix}``, else None."""
    match = _MANIFEST_NODE_RE.fullmatch(node) if type(node) is str else None
    return match.group(1) if match else None


def _manifest_batches(node_map):
    """Group a manifest node map by the batch run ID of each runtime node."""
    batches: Dict[str, Dict[str, str]] = {}
    for task_id, node in node_map.items():
        run_id = manifest_node_batch(node)
        if run_id is None:
            raise ValueError(f"manifest node {node!r} does not name its batch")
        batches.setdefault(run_id, {})[task_id] = node
    return [{"run_id": run_id, "manifest_node_map": batches[run_id]} for run_id in sorted(batches)]


def record_manifest_nodes(history, batch, entries, deps=None):
    """Record a dependency batch's manifest node map in run-metadata.json.

    The first batch in a state directory writes ``manifest_node_map`` (and
    ``node_dependency_edges``) exactly as a single batch always has. A later
    batch with a new run ID appends its tasks to the same map and records every
    admitted batch under ``manifest_batches``. An append that repeats a task ID,
    reuses a runtime node, or changes a batch already recorded raises ValueError.
    """
    from workro import accept, exec_local

    exec_local._validate_identifier(batch, "run_id")
    path = Path(history.state_dir, "run-metadata.json")
    node_map = {}
    for manifest_id, entry in entries.items():
        spec = entry[2] if isinstance(entry[2], dict) else {}
        # vm_accept's real ledger node is `{batch}-{index}-vm-accept` (drive_vm_accept).
        suffix = "vm-accept" if spec.get("type") == "vm_accept" else "impl"
        runtime_node = f"{batch}-{entry[0]}-{suffix}"
        exec_local._validate_identifier(runtime_node, "node_id")
        node_map[manifest_id] = runtime_node
    with history.exclusive_lock():
        metadata = _read_run_metadata(path)
        existing = metadata.get("manifest_node_map")
        if existing is not None and not isinstance(existing, dict):
            raise ValueError("invalid manifest_node_map in the existing batch metadata")
        known = {**(existing or {}), **node_map}
        # Validated depends_on edges, keyed by runtime node, so node-level scheduling
        # orders the same pairs that the batch check accepted.
        edges = None
        if deps is not None:
            if any(parent not in known for parents in deps.values() for parent in parents):
                raise ValueError("depends_on names a task outside the recorded batches")
            edges = {
                node_map[child]: sorted(known[parent] for parent in parents)
                for child, parents in deps.items() if parents
            }
        if existing is None or existing == node_map:
            # The first batch, or a resume of the only batch: exactly the single-batch path.
            if "manifest_batches" in metadata:
                raise ValueError("manifest_batches disagrees with manifest_node_map")
            if edges is not None and metadata.get("node_dependency_edges", edges) != edges:
                raise ValueError("node_dependency_edges disagrees with the existing batch metadata")
            updates = {"manifest_node_map": node_map}
            if edges is not None:
                updates["node_dependency_edges"] = edges
            if any(key not in metadata for key in updates):
                accept.write_json(path, {**metadata, **updates})
            return node_map
        if not existing or not node_map:
            raise ValueError("manifest_node_map disagrees with the existing batch metadata")
        try:
            derived = _manifest_batches(existing)
        except ValueError:
            derived = None
        if "manifest_batches" in metadata and metadata["manifest_batches"] != derived:
            raise ValueError("manifest_batches disagrees with manifest_node_map")
        old_edges = metadata.get("node_dependency_edges", {})
        if not isinstance(old_edges, dict):
            raise ValueError("invalid node_dependency_edges in the existing batch metadata")
        recorded = {task: node for task, node in existing.items() if manifest_node_batch(node) == batch}
        if recorded or derived is None:
            # A resume of a batch already recorded must present exactly its recorded map.
            if recorded != node_map:
                raise ValueError("manifest_node_map disagrees with the existing batch metadata")
            if edges is not None:
                mine = {node: old_edges[node] for node in node_map.values() if node in old_edges}
                if mine != edges:
                    raise ValueError("node_dependency_edges disagrees with the existing batch metadata")
            return node_map
        repeated = sorted(set(existing) & set(node_map))
        if repeated:
            raise ValueError(f"manifest batch {batch!r} repeats task(s) {repeated!r} already recorded in this state directory")
        if set(existing.values()) & set(node_map.values()):
            raise ValueError(f"manifest batch {batch!r} conflicts with the existing batch metadata")
        updates = {
            "manifest_node_map": known,
            "manifest_batches": _manifest_batches(known),
        }
        if edges is not None or "node_dependency_edges" in metadata:
            updates["node_dependency_edges"] = {**old_edges, **(edges or {})}
        accept.write_json(path, {**metadata, **updates})
    return node_map


def record_task_base(history, batch, task_id, base_sha):
    """Append the base commit a batch task's writer starts from to the ledger."""
    from workro import exec_local

    exec_local._validate_identifier(batch, "run_id")
    if type(task_id) is not str or not task_id.strip() or _valid_ci_sha(base_sha) != base_sha:
        raise ValueError("task base requires a manifest task ID and a full commit SHA")
    with history.exclusive_lock():
        pinned = {
            ev.get("sha") for ev in history.read_events()
            if ev.get("type") == "supervisor_message" and ev.get("status") == "base_pinned"
            and ev.get("graph") == batch and ev.get("feature") == task_id
        }
        if pinned - {base_sha}:
            # A resume must not re-pin a task whose writer may already run on the first base.
            raise ValueError(
                f"task {task_id!r} in batch {batch!r} is already pinned to base "
                f"{', '.join(sorted(map(str, pinned - {base_sha})))}; resume with that --base-sha, not {base_sha}"
            )
        if base_sha in pinned:
            return
        history.append({
            "type": "supervisor_message", "graph": batch, "feature": task_id,
            "status": "base_pinned", "sha": base_sha, "timestamp": time.time(),
        })


def pin_task_base(record, base_sha, resolve, fail):
    """Record a dependency batch task's writer base (a full SHA) before dispatch."""
    from workro import exec_local, ledger

    if not isinstance(base_sha, str) or not base_sha or base_sha.startswith("-"):
        fail(f"invalid base_sha {base_sha!r}")
    full_base = base_sha if _valid_ci_sha(base_sha) == base_sha else resolve()
    try:
        record(full_base)
    except (OSError, ValueError, ledger.LedgerError, exec_local.ExecLocalError) as exc:
        fail(f"record task base: {exc}")


def record_ci_run(history, task_id, node, record):
    """Publish a manifest task's CI binding and verifier input in one atomic write."""
    from workro import accept

    path = Path(history.state_dir, "run-metadata.json")
    run_id = record["run_id"]
    with history.exclusive_lock():
        metadata = _read_run_metadata(path)
        node_map = metadata.get("manifest_node_map")
        if not isinstance(node_map, dict) or node_map.get(task_id) != node:
            raise ValueError("CI task does not match the batch manifest node")
        run_map = metadata.get("ci_run_map", {})
        runs = metadata.get("runs", [])
        if not isinstance(run_map, dict) or not isinstance(runs, list) or len(run_map) != len(runs):
            raise ValueError("invalid batch CI metadata")
        if any(not isinstance(row, dict) or type(row.get("task_id")) is not str
               or row["task_id"] not in run_map or row.get("run_id") != run_map[row["task_id"]] for row in runs):
            raise ValueError("CI records disagree with ci_run_map")
        if run_id in run_map.values():
            raise ValueError("CI run ID was already recorded")
        # A fresh gate attempt supersedes the prior record for the same task.
        run_map[task_id] = run_id
        metadata["ci_run_map"] = run_map
        metadata["runs"] = [row for row in runs if row["task_id"] != task_id] + [{**record, "task_id": task_id}]
        accept.write_json(path, metadata)


DEFAULT_PR_CI_WAIT_S = 300.0
DEFAULT_PR_CI_POLL_S = 5.0
DEFAULT_GH_CMD_TIMEOUT_S = 30.0
_GH_RUN_JSON_FIELDS = "databaseId,headSha,status,conclusion,startedAt,createdAt,updatedAt"
_PR_CI_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PR_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_PASSING_CI_CONCLUSIONS = frozenset({"passed", "pass", "success", "succeeded", "completed", "ok"})


def _valid_ci_sha(value: Any) -> Optional[str]:
    if type(value) is not str:
        return None
    low = value.strip().lower()
    if _PR_CI_SHA_RE.fullmatch(low) and low.strip("0"):
        return low
    return None


def _parse_ci_pr_number(pr_number: Any, pr_url: Any, repo: Any) -> Optional[int]:
    if type(pr_number) is int and pr_number >= 1:
        return pr_number
    if type(pr_url) is str and type(repo) is str and repo.strip():
        prefix = f"https://github.com/{repo.strip()}/pull/"
        if pr_url.startswith(prefix):
            suffix = pr_url[len(prefix):]
            if _PR_POS_INT_RE.fullmatch(suffix):
                return int(suffix)
    return None


def _is_valid_ci_run_id(value: Any) -> bool:
    if type(value) is int:
        return value >= 1
    return type(value) is str and bool(value) and all(ch.isprintable() and not ch.isspace() for ch in value)


def _parse_ci_ts(value: Any) -> Optional[float]:
    from workro.export import _parse_timestamp

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) and value > 0 else None
    dt = _parse_timestamp(value)
    if dt is None:
        return None
    epoch = dt.timestamp()
    return float(epoch) if math.isfinite(epoch) and epoch > 0 else None


def _select_completed_gh_ci_run(
    rows: Any,
    *,
    head_sha: str,
    pr_number: int,
    repo: str,
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(rows, list):
        return "invalid", None, "gh run list output must be a JSON list"
    matching: List[Mapping[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            return "invalid", None, "gh run list entry must be a JSON object"
        raw_sha = item.get("headSha") if "headSha" in item else item.get("head_sha")
        if _valid_ci_sha(raw_sha) == head_sha:
            matching.append(item)
    if not matching:
        return "pending", None, "no GitHub Actions run found for PR head"

    completed_candidates: List[Tuple[bool, float, str, Dict[str, Any]]] = []
    invalid_detail: Optional[str] = None
    for item in matching:
        status_raw = item.get("status")
        status = status_raw.strip().lower() if isinstance(status_raw, str) else ""
        if status != "completed":
            return "pending", None, f"GitHub Actions run still {status or 'in_progress'}"
        run_id = item.get("databaseId") if "databaseId" in item else item.get("run_id")
        if not _is_valid_ci_run_id(run_id):
            invalid_detail = "completed CI run missing valid run_id"
            continue
        raw_conclusion = item.get("conclusion")
        conclusion = raw_conclusion.strip() if isinstance(raw_conclusion, str) and raw_conclusion.strip() else None
        if conclusion is None:
            invalid_detail = "completed CI run missing conclusion"
            continue
        started_raw = next(
            (item.get(k) for k in ("startedAt", "started_at", "createdAt", "created_at") if item.get(k) is not None),
            None,
        )
        completed_raw = next(
            (item.get(k) for k in ("completedAt", "completed_at", "updatedAt", "updated_at") if item.get(k) is not None),
            None,
        )
        started_ts = _parse_ci_ts(started_raw)
        completed_ts = _parse_ci_ts(completed_raw)
        if started_ts is None or completed_ts is None or completed_ts < started_ts:
            invalid_detail = "completed CI run missing valid start/end timestamps"
            continue
        record: Dict[str, Any] = {
            "run_id": run_id,
            "head_sha": head_sha,
            "pr_number": pr_number,
            "repo": repo,
            "status": "completed",
            "conclusion": conclusion,
            "started_at": started_raw,
            "completed_at": completed_raw,
        }
        is_failed = conclusion.lower() not in _PASSING_CI_CONCLUSIONS
        completed_candidates.append((is_failed, completed_ts, str(run_id), record))

    if not completed_candidates:
        return "invalid", None, invalid_detail or "completed CI run had invalid fields"
    completed_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return "ready", completed_candidates[-1][3], None


def observe_pr_ci_run(
    *,
    repo: str,
    head_sha: str,
    on_ci_complete: Callable[[Dict[str, Any]], None],
    pr_number: Optional[int] = None,
    pr_url: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout_s: float = DEFAULT_PR_CI_WAIT_S,
    poll_interval_s: float = DEFAULT_PR_CI_POLL_S,
    gh_cmd: str = "gh",
    runner: Any = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    monotonic_fn: Optional[Callable[[], float]] = None,
    err_stream: Any = None,
) -> Optional[Dict[str, Any]]:
    """Wait (bounded) for a PR head's GitHub Actions CI run via gh and record it once completed.

    Never invents a run: when gh is unavailable, fails, returns malformed data, or the
    run does not complete within ``timeout_s``, records nothing and prints why.
    """
    from workro import accept

    err = err_stream if err_stream is not None else sys.stderr
    norm_repo = repo.strip() if isinstance(repo, str) else ""
    norm_head = _valid_ci_sha(head_sha)
    pr_num = _parse_ci_pr_number(pr_number, pr_url, norm_repo)

    def skip(reason: str) -> None:
        safe = accept._redact_error_text(reason)
        label = f"{norm_repo or '?'} PR #{pr_num}" if pr_num is not None else (norm_repo or "?")
        print(f"workro: ci_run_map not recorded for {label}: {safe}", file=err)

    if not norm_repo or norm_head is None or pr_num is None:
        skip("missing valid repo, PR number, or head SHA")
        return None
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s < 0:
        skip("invalid CI wait timeout")
        return None
    if isinstance(poll_interval_s, bool) or not isinstance(poll_interval_s, (int, float)) or not math.isfinite(poll_interval_s) or poll_interval_s < 0:
        skip("invalid CI poll interval")
        return None

    run_env = dict(os.environ if env is None else env)
    if runner is None and shutil.which(gh_cmd, path=run_env.get("PATH")) is None:
        skip(f"gh unavailable ({gh_cmd!r} not found on PATH)")
        return None

    clock = monotonic_fn if monotonic_fn is not None else time.monotonic
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    deadline = clock() + float(timeout_s)
    cmd = [
        gh_cmd, "run", "list",
        "--repo", norm_repo,
        "--commit", norm_head,
        "--json", _GH_RUN_JSON_FIELDS,
        "--limit", "20",
    ]

    while True:
        remaining = deadline - clock()
        cmd_timeout = DEFAULT_GH_CMD_TIMEOUT_S if timeout_s == 0 else max(0.1, min(DEFAULT_GH_CMD_TIMEOUT_S, remaining))
        try:
            if runner is not None:
                raw_res = runner(list(cmd), env=run_env, timeout=cmd_timeout)
                if hasattr(raw_res, "returncode"):
                    rc, out, stderr_text = raw_res.returncode, raw_res.stdout or "", raw_res.stderr or ""
                elif isinstance(raw_res, tuple) and len(raw_res) == 3:
                    rc, out, stderr_text = raw_res
                else:
                    skip("gh runner returned invalid result")
                    return None
            else:
                with tempfile.TemporaryDirectory(prefix="workro-gh-ci-") as scratch:
                    proc = subprocess.run(
                        cmd,
                        cwd=scratch,
                        env=run_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=cmd_timeout,
                    )
                rc, out, stderr_text = proc.returncode, proc.stdout or "", proc.stderr or ""
        except FileNotFoundError:
            skip(f"gh unavailable ({gh_cmd!r} not found)")
            return None
        except subprocess.TimeoutExpired:
            skip(f"gh run list timed out for {norm_head[:12]}")
            return None
        except OSError as exc:
            skip(f"gh unavailable ({exc})")
            return None

        if rc != 0:
            detail = (stderr_text.strip() or out.strip() or f"exit {rc}")
            skip(f"gh run list failed (rc={rc}): {detail}")
            return None

        try:
            rows = json.loads(out, object_pairs_hook=_no_dup_object_pairs)
        except (json.JSONDecodeError, ValueError) as exc:
            skip(f"gh run list returned invalid JSON: {exc}")
            return None

        state, record, detail = _select_completed_gh_ci_run(
            rows, head_sha=norm_head, pr_number=pr_num, repo=norm_repo,
        )
        if state == "ready" and record is not None:
            try:
                on_ci_complete(record)
            except (OSError, ValueError) as exc:
                skip(f"failed to persist CI run {record['run_id']}: {exc}")
                return None
            return record
        if state == "invalid":
            skip(detail or "gh run list returned malformed run data")
            return None

        remaining = deadline - clock()
        if remaining <= 0:
            skip(f"timed out after {float(timeout_s):g}s waiting for completed CI run ({detail or 'pending'})")
            return None
        sleeper(min(float(poll_interval_s), remaining))


def merge_and_record_ci(
    automerge_mod: Any,
    config_path: str,
    repo: str,
    base_branch: str,
    branch: Any,
    base_sha: str,
    tip: str,
    pr_url: str,
    pr_number: Optional[int],
    risk: str,
    git_cmd: str,
    push_url: str,
    env: Mapping[str, str],
    remote_options: Any,
    stop: Any,
    *,
    ledger: Any,
    node: str,
    on_ci_complete: Optional[Callable[[Dict[str, Any]], None]] = None,
    timeout_s: float = DEFAULT_PR_CI_WAIT_S,
    poll_interval_s: float = DEFAULT_PR_CI_POLL_S,
) -> Optional[str]:
    """Run auto-merge when enabled, or observe GitHub Actions CI when auto-merge is off."""
    ci_recorded = False

    def _record(record: Dict[str, Any]) -> None:
        nonlocal ci_recorded
        assert on_ci_complete is not None
        on_ci_complete(record)
        ci_recorded = True

    reason = automerge_mod.merge_if_enabled(
        config_path, repo, base_branch, branch, base_sha, tip, pr_url, risk,
        git_cmd, push_url, env, remote_options, stop,
        ledger=ledger, node=node, on_ci_complete=_record if on_ci_complete is not None else None,
    )
    if reason:
        return reason
    if on_ci_complete is not None and not ci_recorded:
        observe_pr_ci_run(
            repo=repo,
            head_sha=tip,
            pr_number=pr_number,
            pr_url=pr_url,
            on_ci_complete=_record,
            env=env,
            timeout_s=min(DEFAULT_PR_CI_WAIT_S, float(timeout_s)),
            poll_interval_s=min(DEFAULT_PR_CI_POLL_S, float(poll_interval_s)),
        )
    return None


def git_remote_opts(push_url: str, push_cred, env, tmp_dir: str, forbidden: tuple[str, ...]) -> tuple[list[str], dict[str, str], str | None]:
    from workro import accept

    ceiling = str(Path(tmp_dir).parent)
    if push_cred is None:
        return [], {**accept._clean_git_env(), "GIT_CEILING_DIRECTORIES": ceiling}, None
    cred, err = accept.parse_push_credential(push_cred, forbidden_roots=forbidden, push_url=push_url)
    git_env, env_err = (None, err or "invalid_push_credential") if (err or cred is None) else accept._push_git_env(tmp_dir, cred)
    return (["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"], dict(git_env, GIT_CEILING_DIRECTORIES=ceiling), None) if (cred and git_env and not env_err) else ([], env, env_err or "invalid_push_credential")


def import_dependency_base(git_cmd, repo_path, push_url, push_cred, tip, resume, *, run_ok, sh, fail):
    from workro import accept

    if accept._normalize_git_sha(tip) != tip or not accept._is_valid_push_url(push_url):
        fail("invalid accepted dependency revision or repository push URL", resume)
    git = [git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
    local_git = [*git, "-C", repo_path]
    local_env = accept._clean_git_env()
    if sh([*local_git, "cat-file", "-e", f"{tip}^{{commit}}"], local_env, timeout=15).returncode == 0:
        return
    with tempfile.TemporaryDirectory(prefix="workro-dependency-") as scratch:
        options, remote_env, error = git_remote_opts(push_url, push_cred, {}, scratch, (repo_path, scratch))
        if error:
            fail(f"dependency base fetch: {error}", resume)
        # Fetch from the push URL in a clean repository and import only the
        # accepted object. Leave the configured checkout's branch and HEAD alone.
        run_ok([*git, "init", "-q", "--bare"], remote_env, "dependency base init", resume, cwd=scratch, timeout=15)
        fetch = ["fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance", "--"]
        run_ok([*git, *options, *fetch, push_url, tip], remote_env, "dependency base fetch", resume, cwd=scratch, timeout=30)
        run_ok([*local_git, *fetch, scratch, tip], local_env, "dependency base import", resume, timeout=30)


def resolve_remote_tip(git_cmd: str, push_url: str, push_cred, branch: str, repo_path: str, *, sh, fail) -> str:
    from workro import accept

    next_ls = accept._redact_error_text(shlex.join([git_cmd, "ls-remote", push_url, f"refs/heads/{branch}"]))
    fail(f"invalid repo_push_urls entry: {push_url!r}", next_ls) if not accept._is_valid_push_url(push_url) else None
    with tempfile.TemporaryDirectory(prefix="workro-lsr-") as tmp_dir:
        cred_args, git_env, cred_err = git_remote_opts(push_url, push_cred, {}, tmp_dir, (repo_path, tmp_dir))
        fail(f"invalid push_credential: {cred_err}", next_ls) if cred_err else None
        ls_to = float(t) if (t := os.environ.get("WORKRO_LS_REMOTE_TIMEOUT_S")) else accept.DEFAULT_CMD_TIMEOUT_S
        p = sh([git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--heads", "--", push_url, f"refs/heads/{branch}"], git_env, cwd=tmp_dir, timeout=ls_to)
        if p.returncode != 0:
            fail(f"git ls-remote {branch} failed: {accept._redact_error_text(p.stderr.strip() or p.stdout.strip() or f'rc={p.returncode}')}", next_ls, p.returncode)
        sha, err, det = accept._parse_ls_remote_heads_strict(p.stdout, branch)
    return sha if (not err and sha) else fail(f"git ls-remote {branch} failed: {accept._redact_error_text(str(det or err))}", next_ls)


def check_policy_pin(path, digest):
    from workro import accept

    if accept._has_symlink_component(path):
        raise ValueError("accept policy path contains a symlink")
    with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError("accept policy must be a regular file")
        payload = stream.read()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("accept policy digest mismatch")
    if stat.S_IMODE(mode) != 0o400:
        raise ValueError("accept policy must be read-only")
    return json.loads(payload)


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


def _verify_lacks_pythonpath_src(command: Any, *, pythonpath_dir: str = "src") -> bool:
    """Whether a plain Python ``unittest`` or ``pytest`` command has no ``src`` entry in its PYTHONPATH prefix."""
    parsed = _parse_python_test_verify(command, pythonpath_dir=pythonpath_dir)
    return parsed is not None and parsed[1]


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
        doc = _parse_toml_subset(text)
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


def _pytest_config_includes_pythonpath(
    text: str, filename: str, norm_dir: str, *, config_dir: str = ""
) -> bool:
    """Return True when a pytest config file configures ``pythonpath`` containing ``norm_dir``."""
    return _inspect_pytest_config(text, filename, norm_dir, config_dir=config_dir) is True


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


def _git_base_pytest_has_pythonpath(
    git_cmd: str, repo_path: Any, base_sha: str, norm_dir: str, env: Any,
) -> bool:
    """Return True if the effective root pytest config in ``base_sha`` configures ``pythonpath`` with ``norm_dir``."""
    return _git_base_pytest_dir_has_pythonpath(git_cmd, repo_path, base_sha, "", norm_dir, env) is True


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
    if not _resolve_from_dir(common_dir):
        return False
    for td in dict.fromkeys(target_dirs):
        if td != common_dir and not _resolve_from_dir(td):
            return False
    return True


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
    candidates: List[Tuple[int, str, List[str]]] = []
    for pos, cmd in enumerate(commands, start=1):
        parsed = _parse_python_test_verify(cmd, pythonpath_dir=norm_dir)
        if parsed is not None and parsed[1]:
            candidates.append((pos, parsed[0], parsed[2]))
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
            pos for pos, kind, tail in candidates
            if kind == "unittest" and any(_WORKRO_TEST_MOD_RE.fullmatch(arg) for arg in tail)
        ]
        if workro_candidates:
            _refuse(workro_candidates[0])
        return pinned

    if _git_base_has_python_src(git_cmd, repo_path, base_sha, norm_dir, env) is not True:
        return pinned

    if any(kind == "pytest" for _, kind, _ in candidates):
        dir_config_cache: Dict[str, Optional[bool]] = {}
        remaining: List[Tuple[int, str, List[str]]] = []
        for pos, kind, tail in candidates:
            if kind != "pytest":
                remaining.append((pos, kind, tail))
                continue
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
                remaining.append((pos, kind, tail))
        candidates = remaining
        if not candidates:
            return pinned

    _refuse(candidates[0][0])
    return pinned


@contextmanager
def accept_config(cfg_dir, policy_path, resume, fail, *, include_repo_policy):
    """Expose the pinned policy to the accept CLI's normal config loader."""
    from workro import accept, policy

    with tempfile.TemporaryDirectory(prefix=".accept-config-", dir=policy_path.parent) as scoped:
        try:
            os.link(policy_path, Path(scoped, policy_path.name))
            local_exec = policy.read_config_object(Path(cfg_dir, "local-exec.json"))
            accept.write_json(Path(scoped, "local-exec.json"), local_exec)
            repo_path = Path(cfg_dir, "repo-policy.json")
            if include_repo_policy and os.path.lexists(repo_path):
                repo_doc = policy.read_config_object(repo_path)
                settings = policy.read_optional_config_object(Path(cfg_dir, "config.json"))
                if policy.load_repo_policy(config_dir=cfg_dir, settings=settings) is None:
                    raise ValueError("invalid_repo_policy")
                legacy_name = (repo_doc.get("legacy_policy_path") or settings["legacy_repo_policy_path"]).strip()
                if legacy_name not in ("config.json", "local-exec.json", "repo-policy.json"):
                    legacy_doc = policy.read_config_object(Path(cfg_dir, legacy_name))
                    # The global accept policy can also be configured as the
                    # legacy repo policy. Keep the two snapshots distinct.
                    if legacy_name == policy_path.name:
                        legacy_name = ".legacy-repo-policy.json"
                        if "legacy_policy_path" in repo_doc:
                            repo_doc["legacy_policy_path"] = legacy_name
                            repo_doc["sha256"] = policy.policy_digest(repo_doc)
                        if "legacy_repo_policy_path" in settings:
                            settings["legacy_repo_policy_path"] = legacy_name
                    accept.write_json(Path(scoped, legacy_name), legacy_doc)
                accept.write_json(Path(scoped, "repo-policy.json"), repo_doc)
                accept.write_json(Path(scoped, "config.json"), settings)
        except (OSError, ValueError) as exc:
            fail(str(exc), resume)
        yield scoped


def _canonical_cycle(nodes: Sequence[str]) -> List[str]:
    if not nodes:
        return []
    min_pos = min(range(len(nodes)), key=lambda i: nodes[i])
    rotated = list(nodes[min_pos:]) + list(nodes[:min_pos])
    rotated.append(rotated[0])
    return rotated


def _toposort_waves_and_cycles(
    ids: Sequence[str], adj: Mapping[int, Sequence[int]]
) -> Tuple[List[List[int]], List[int], List[List[str]]]:
    """Use stdlib graphlib.TopologicalSorter (iterative) for wave grouping and cycle detection."""
    sorter: Any = graphlib.TopologicalSorter()
    for idx in range(len(ids)):
        sorter.add(idx, *adj.get(idx, ()))

    cycles: List[List[str]] = []
    seen_cycles: Set[Tuple[str, ...]] = set()
    first_cycle: Optional[List[int]] = None
    try:
        sorter.prepare()
    except graphlib.CycleError as exc:
        first_cycle = list(exc.args[1])

    waves_idx: List[List[int]] = []
    scheduled: Set[int] = set()
    while sorter.is_active():
        ready = sorted(sorter.get_ready())
        waves_idx.append(ready)
        scheduled.update(ready)
        sorter.done(*ready)

    blocked = [idx for idx in range(len(ids)) if idx not in scheduled]

    def _record_cycle(raw_nodes: Sequence[int]) -> Set[int]:
        # TopologicalSorter.CycleError reports execution order [pred, ..., succ, pred];
        # reverse to dependency order [node -> dep -> ... -> node] before canonicalizing.
        ring_idx = list(reversed(raw_nodes[:-1]))
        canon = _canonical_cycle([ids[i] for i in ring_idx])
        key = tuple(canon)
        if key not in seen_cycles:
            seen_cycles.add(key)
            cycles.append(canon)
        return set(ring_idx)

    if first_cycle is not None:
        remaining = set(blocked) - _record_cycle(first_cycle)
        while remaining:
            sub: Any = graphlib.TopologicalSorter()
            for idx in sorted(remaining):
                preds = [p for p in adj.get(idx, ()) if p in remaining]
                sub.add(idx, *preds)
            try:
                sub.prepare()
                break
            except graphlib.CycleError as exc:
                remaining -= _record_cycle(exc.args[1])

    return waves_idx, blocked, cycles


def find_cycles(specs: Sequence[Mapping[str, Any]]) -> List[List[str]]:
    """Return canonical dependency cycles detected across task specs."""
    ids, _, adj = _normalize_specs(specs)
    _, _, cycles = _toposort_waves_and_cycles(ids, adj)
    return cycles


def group_waves(specs: Sequence[Mapping[str, Any]]) -> List[List[str]]:
    """Group acyclic task specs by depth for display only."""
    ids, _, adj = _normalize_specs(specs)
    waves_idx, blocked, _ = _toposort_waves_and_cycles(ids, adj)
    if blocked:
        raise GraphError("cannot group waves: dependency cycle detected", code="dependency_cycle")
    return [[ids[i] for i in group] for group in waves_idx]


def check_parallel(
    specs: Sequence[Mapping[str, Any]],
    *,
    plan: bool = False,
) -> List[Dict[str, Any]]:
    """Return a list of parallel-safety conflicts (file overlaps and dependency cycles).

    Default (plan=False): unconditional single-wave check. Every pair of specs
    in the given set is checked for allowed_files overlap, even when the specs
    declare depends_on.

    Whole-plan mode checks every pair without transitive dependency ordering.
    Waves only annotate conflicts. Dependency cycles are reported in both modes.
    """
    ids, files_by_idx, adj = _normalize_specs(specs)
    waves_idx, _, cycles = _toposort_waves_and_cycles(ids, adj)
    prefixes = [[(path, literal_prefix(path)) for path in paths] for paths in files_by_idx]
    resources = [extract_shared_resources(spec) for spec in specs]

    conflicts: List[Dict[str, Any]] = []
    ancestors: Dict[str, Set[str]] = {}
    depths: Dict[str, int] = {}
    if plan:
        deps = {node: tuple(ids[dep] for dep in adj[idx]) for idx, node in enumerate(ids)}
        waves = [[ids[idx] for idx in wave] for wave in waves_idx]
        ancestors = _ancestors(deps, waves)
        depths = {node: depth for depth, wave in enumerate(waves) for node in wave}
    for left, right in combinations(range(len(ids)), 2):
        first, second = ids[left], ids[right]
        if first in ancestors.get(second, ()) or second in ancestors.get(first, ()):
            continue
        context: Dict[str, Any] = {"tasks": [first, second]}
        if first in depths and depths[first] == depths.get(second):
            context["wave"] = depths[first]
        for path_a, prefix_a in prefixes[left]:
            for path_b, prefix_b in prefixes[right]:
                if _prefixes_conflict(prefix_a, prefix_b):
                    conflicts.append({**context, "kind": "file_overlap", "paths": [path_a, path_b]})
        if resources[left] and resources[right] and _shared_overlap(resources[left], resources[right]):
            conflicts.append({**context, "kind": "overlapping_shared_resources"})

    for cycle in cycles:
        conflicts.append({"kind": "dependency_cycle", "cycle": cycle})

    return conflicts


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
        if path.stat().st_size > _MAX_CONFIG_READ_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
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
    doc = _parse_toml_subset(text)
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
    if not _resolve_from_dir(common_dir):
        return False
    for td in dict.fromkeys(target_dirs):
        if td != common_dir and not _resolve_from_dir(td):
            return False
    return True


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


_VERIFY_PROG_NAME_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")


def _validate_task_verify_commands(task_id: str, verify: Sequence[str]) -> None:
    """Apply the same trusted verify parser the drive uses at accept preflight."""
    from workro.accept_scope import _parse_command_sequence, _parse_policy_command

    for pos, cmd in enumerate(verify, start=1):
        _, err = _parse_command_sequence([cmd])
        if err is not None:
            raise ValueError(
                f"{task_id}: verify command at position {pos} rejected ({err}); "
                "a plain command is required without pipes, redirects, shell variables, or command chains"
            )
        argv, env_ov, _parse_err = _parse_policy_command(cmd)
        if not argv:
            continue
        program = argv[0]
        if "/" in program or "PATH" in env_ov or _VERIFY_PROG_NAME_RE.fullmatch(program) is None:
            continue
        if shutil.which(program) is not None:
            continue
        message = (
            f"{task_id}: verify command at position {pos} names program {program!r} which is not on PATH "
            "on this machine; install it on PATH here or name another command in the order"
        )
        exc: ValueError = ValueError(message)
        exc.code = f"verify_program_missing:{program}"  # type: ignore[attr-defined]
        raise exc


def emit_task_specs(
    plan_doc: Mapping[str, Any],
    out_dir: str | os.PathLike[str],
    *,
    auto_verify: bool = False,
    checkout: Optional[str | os.PathLike[str]] = None,
) -> List[Path]:
    """Validate a decomposed plan object and emit per-task spec JSON and prompt files.

    Each entry in ``plan_doc["tasks"]`` must declare ``id``, ``title``,
    ``task_prompt``, ``allowed_files``, ``verify`` (unless ``auto_verify=True``),
    ``risk``, and ``depends_on`` (plus optional ``data_level`` and
    dependency-evidence/routing fields). Setting ``auto_verify=True`` or a
    task's ``verify`` to ``"auto"`` fills ``verify`` via
    ``suggest_targeted_verify(allowed_files, checkout)``.
    Overlapping unordered ``allowed_files``/``shared_resources`` and dependency
    cycles (detected via stdlib ``graphlib``) fail before any file is written.
    Returns emitted task-spec JSON paths in topological execution order.
    """
    from workro import exec_local, route

    if type(auto_verify) is not bool:
        raise ValueError("auto_verify must be a bool")
    if not isinstance(plan_doc, Mapping):
        raise ValueError("plan_doc must be a JSON object with a 'tasks' list")
    raw_tasks = plan_doc.get("tasks")
    if isinstance(raw_tasks, (str, bytes)) or not isinstance(raw_tasks, Sequence) or len(raw_tasks) == 0:
        raise ValueError("plan_doc['tasks'] must be a non-empty list of task objects")

    try:
        raw_out_str = os.fspath(out_dir)
    except TypeError as exc:
        raise ValueError("out_dir must be a non-empty directory path") from exc
    if type(raw_out_str) is not str or not raw_out_str.strip():
        raise ValueError("out_dir must be a non-empty directory path")
    raw_out = Path(raw_out_str)
    if (raw_out.is_symlink() or raw_out.exists()) and not raw_out.is_dir():
        raise ValueError(f"out_dir must be a directory: {out_dir}")
    resolved_checkout = _resolve_checkout_dir(checkout)
    checkout_test_imports: Optional[Dict[str, Set[str]]] = None

    seen_ids: Set[str] = set()
    seen_stems: Set[str] = set()
    task_ids: List[str] = []
    emitted_specs: List[Dict[str, Any]] = []
    prompts_by_id: Dict[str, str] = {}
    raw_dep_ids: Dict[str, List[str]] = {}
    allowed_by_id: Dict[str, List[str]] = {}
    resources_by_id: Dict[str, Set[Tuple[str, str]]] = {}

    for idx, task in enumerate(raw_tasks):
        if not isinstance(task, Mapping):
            raise ValueError(f"tasks[{idx}] must be a mapping")
        if "id" not in task:
            raise ValueError(f"tasks[{idx}]: missing required field 'id'")
        raw_id = task["id"]
        if type(raw_id) is not str or not raw_id.strip() or raw_id != raw_id.strip():
            raise ValueError(f"tasks[{idx}]: id must be a non-empty canonical string")
        task_id = raw_id
        if ".." in task_id or not _EMIT_TASK_ID_RE.fullmatch(task_id):
            raise ValueError(f"{task_id!r}: invalid task id for task-spec filename")
        if task_id in seen_ids:
            raise ValueError(f"duplicate task id: {task_id!r}")
        stem_key = task_id.casefold()
        if stem_key in seen_stems:
            raise ValueError(f"duplicate task id (case-insensitive filename conflict): {task_id!r}")
        seen_ids.add(task_id)
        seen_stems.add(stem_key)
        task_ids.append(task_id)

        required_fields = (
            ("title", "task_prompt", "allowed_files", "risk", "depends_on")
            if auto_verify
            else ("title", "task_prompt", "allowed_files", "verify", "risk", "depends_on")
        )
        for required in required_fields:
            if required not in task:
                raise ValueError(f"{task_id}: missing required field {required!r}")

        title = _validate_nonempty_str(task["title"], task_id, "title")
        raw_prompt = task["task_prompt"]
        if type(raw_prompt) is not str or not raw_prompt.strip():
            raise ValueError(f"{task_id}: task_prompt must be a non-empty string")
        if "\x00" in raw_prompt:
            raise ValueError(f"{task_id}: task_prompt must not contain NUL bytes")
        prompts_by_id[task_id] = raw_prompt

        allowed_files = _validate_str_list(task["allowed_files"], task_id, "allowed_files", allow_empty=False)
        allowed_by_id[task_id] = _allowed_batch_paths(allowed_files, task_id, resolved_checkout)
        raw_verify = task.get("verify")
        is_auto_sentinel = type(raw_verify) is str and raw_verify == "auto"
        is_empty_verify = isinstance(raw_verify, (list, tuple)) and len(raw_verify) == 0
        if is_auto_sentinel or (auto_verify and ("verify" not in task or raw_verify is None or is_empty_verify)):
            if resolved_checkout is not None and checkout_test_imports is None:
                checkout_test_imports = _checkout_test_imports(resolved_checkout)
            verify = _suggest_targeted_verify_from_index(
                allowed_files,
                resolved_checkout,
                checkout_test_imports or {},
            )
        else:
            verify = _validate_str_list(raw_verify, task_id, "verify", allow_empty=False)

        # vm_accept has its own command form; the split adds no check for it.
        if task.get("type") != "vm_accept":
            _validate_task_verify_commands(task_id, verify)

        risk = _validate_risk(task["risk"], task_id)

        raw_deps = task["depends_on"]
        if not isinstance(raw_deps, (list, tuple)):
            raise ValueError(f"{task_id}: depends_on must be a list")
        dep_ids: List[str] = []
        cloned_deps: List[Any] = []
        for item in raw_deps:
            if isinstance(item, Mapping):
                dep_id = _validate_nonempty_str(item.get("id"), task_id, "depends_on")
                cloned = dict(item)
                if isinstance(cloned.get("evidence"), Mapping):
                    cloned["evidence"] = dict(cloned["evidence"])
                cloned_deps.append(cloned)
            else:
                dep_id = _validate_nonempty_str(item, task_id, "depends_on")
                cloned_deps.append(item)
            dep_ids.append(dep_id)
        raw_dep_ids[task_id] = dep_ids

        spec: Dict[str, Any] = {
            "id": task_id,
            "title": title,
            "task_file": f"{task_id}.md",
            "allowed_files": list(allowed_files),
            "verify": list(verify),
            "risk": risk,
            "depends_on": cloned_deps,
        }
        if "data_level" in task:
            val = task["data_level"]
            if type(val) is not str or val not in _VALID_DATA_LEVELS:
                expected = ", ".join(sorted(_VALID_DATA_LEVELS))
                raise ValueError(f"{task_id}: invalid data_level {val!r} (expected {expected})")
            spec["data_level"] = val
        for field in ("reads", "imports", "owned_interfaces"):
            if field in task:
                spec[field] = _validate_str_list(task[field], task_id, field, allow_empty=True)
        if "shared_resources" in task:
            resources_by_id[task_id] = set(extract_shared_resources(task))
            spec["shared_resources"] = task["shared_resources"]
        else:
            resources_by_id[task_id] = set()
        if "placement_constraint" in task:
            if route.parse_run_placement_constraint(task["placement_constraint"])[0] is not None:
                raise ValueError(f"{task_id}: invalid placement_constraint {task['placement_constraint']!r}")
            spec["placement_constraint"] = task["placement_constraint"]
        if "est_lines" in task:
            if type(task["est_lines"]) is not int or task["est_lines"] < 0:
                raise ValueError(f"{task_id}: invalid est_lines {task['est_lines']!r}")
            spec["est_lines"] = task["est_lines"]
        if "observed_work_kinds" in task:
            spec["observed_work_kinds"] = _validate_observed_work_kinds(task["observed_work_kinds"], task_id)
        if "observed_est_lines" in task:
            spec["observed_est_lines"] = _validate_observed_est_lines(task["observed_est_lines"], task_id)

        emitted_specs.append(spec)

    id_to_idx = {tid: idx for idx, tid in enumerate(task_ids)}
    raw_adj: Dict[int, List[int]] = {}
    for idx, tid in enumerate(task_ids):
        targets: Dict[int, None] = {}
        for dep_id in raw_dep_ids[tid]:
            if dep_id not in id_to_idx:
                raise GraphError(
                    f"task {tid!r} references missing dependency {dep_id!r}",
                    code="missing_dependency",
                )
            targets[id_to_idx[dep_id]] = None
        raw_adj[idx] = list(targets)
    _, _, raw_cycles = _toposort_waves_and_cycles(task_ids, raw_adj)
    if raw_cycles:
        raise GraphError(f"dependency cycle: {json.dumps(raw_cycles)}", code="dependency_cycle")

    ids, _, adj = _normalize_specs(emitted_specs)
    waves_idx, blocked, cycles = _toposort_waves_and_cycles(ids, adj)
    if cycles or blocked:
        raise GraphError(f"dependency cycle: {json.dumps(cycles)}", code="dependency_cycle")

    deps = {node: tuple(ids[dep] for dep in adj[idx]) for idx, node in enumerate(ids)}
    waves = [[ids[idx] for idx in wave] for wave in waves_idx]
    files = {node: overlap_paths(allowed_by_id[node], resources_by_id[node]) for node in ids}
    _reject_unordered_overlaps(deps, waves, files, resources_by_id)
    conflicts = check_parallel(emitted_specs, plan=True)
    if conflicts:
        raise ValueError(f"plan conflict: {json.dumps(conflicts)}")

    raw_out.mkdir(parents=True, exist_ok=True)
    resolved_out = Path(os.path.realpath(raw_out))
    ordered_indices = [idx for wave in waves_idx for idx in wave]
    planned_writes: List[Tuple[Path, bytes, Path, bytes]] = []
    for idx in ordered_indices:
        spec = emitted_specs[idx]
        tid = ids[idx]
        prompt_path = resolved_out / f"{tid}.md"
        spec_path = resolved_out / f"{tid}.json"
        for target in (prompt_path, spec_path):
            if target.parent != resolved_out:
                raise ValueError(f"{tid}: target path escapes out_dir")
            if target.is_symlink() or target.is_dir():
                raise ValueError(f"{tid}: refusing to overwrite symlink or directory {target}")
        raw_prompt = prompts_by_id[tid]
        prompt_bytes = (raw_prompt if raw_prompt.endswith("\n") else raw_prompt + "\n").encode("utf-8")
        spec_bytes = (json.dumps(spec, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        planned_writes.append((prompt_path, prompt_bytes, spec_path, spec_bytes))

    emitted_paths: List[Path] = []
    for prompt_path, prompt_bytes, spec_path, spec_bytes in planned_writes:
        exec_local._atomic_write_bytes(str(prompt_path), prompt_bytes)
        exec_local._atomic_write_bytes(str(spec_path), spec_bytes)
        emitted_paths.append(spec_path)
    return emitted_paths


def _no_dup_object_pairs(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _load_spec_files(paths: Sequence[str]) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            doc = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_dup_object_pairs)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{raw_path}: {exc}") from exc
        if isinstance(doc, dict):
            if not doc:
                raise ValueError(f"{raw_path}: spec object must not be empty")
            item = dict(doc)
            if not any(key in item for key in _ID_KEYS):
                item["id"] = raw_path
            specs.append(item)
        elif isinstance(doc, list):
            if not doc:
                raise ValueError(f"{raw_path}: spec array must not be empty")
            for idx, entry in enumerate(doc):
                if not isinstance(entry, dict):
                    raise ValueError(f"{raw_path}[{idx}]: expected JSON object")
                if not entry:
                    raise ValueError(f"{raw_path}[{idx}]: spec object must not be empty")
                item = dict(entry)
                if not any(key in item for key in _ID_KEYS):
                    item["id"] = f"{raw_path}[{idx}]"
                specs.append(item)
        else:
            raise ValueError(f"{raw_path}: expected JSON object or array of objects")
    return specs


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _JsonArgumentParser(
        prog="workro.plan_check",
        description="Check Workro task-spec JSON files for parallel allowed_files overlaps and dependency cycles.",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Display dependency waves and check overlap between all unordered tasks.",
    )
    parser.add_argument("spec_files", nargs="+", metavar="SPEC_JSON", help="Task-spec JSON files to check")

    try:
        args = parser.parse_args(argv)
        specs = _load_spec_files(args.spec_files)
        ids, _, adj = _normalize_specs(specs)
        issues = check_parallel(specs, plan=args.plan)
    except ValueError as exc:
        print(f"plan_check: {exc}", file=sys.stderr)
        diagnostic = {"error": str(exc), "ok": False}
        if isinstance(exc, GraphError):
            diagnostic["kind"] = exc.code
        print(json.dumps(diagnostic, sort_keys=True))
        return EXIT_ERROR

    conflicts = [item for item in issues if item["kind"] != "dependency_cycle"]
    cycles = [item["cycle"] for item in issues if item["kind"] == "dependency_cycle"]
    result: Dict[str, Any] = {
        "ok": not issues,
        "conflicts": conflicts,
        "cycles": cycles,
    }
    if args.plan:
        waves_idx, _, _ = _toposort_waves_and_cycles(ids, adj)
        result["waves"] = [[ids[i] for i in group] for group in waves_idx]
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK if result["ok"] else EXIT_CONFLICT


if __name__ == "__main__":
    raise SystemExit(main())
