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
from contextlib import contextmanager
from dataclasses import dataclass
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


def prepare_dependency_batch(
    paths: Sequence[str],
    repo: str,
    validate_wave: Any,
    parse_placement: Any,
    *,
    checkout: Optional[str | Path | Callable[[], str | Path]] = None,
    data_level: str = "normal",
    enforce_vm_accept_data_level: bool = True,
) -> Optional[Tuple[Dict[str, Tuple[int, str, Mapping[str, Any]]], Dict[str, Tuple[str, ...]]]]:
    """Return ``(entries, deps)`` when a spec declares dependencies, else None.

    Cycles, missing dependencies, and overlaps between tasks that are not ordered
    by a transitive dependency raise ``ValueError`` before launch. Unreadable JSON
    returns None so the flat loader can emit its usual per-file diagnostic. An
    explicit checkout enables verify, symlink containment and companion-test checks.
    A checkout callback defers operator configuration lookup until a dependency
    manifest has been parsed and its edges validated.
    """
    from workro import policy as workro_policy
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
        if isinstance(spec, dict) and "risk" in spec:
            _validate_risk(spec["risk"], _spec_error_label(path, spec))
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
        spec_dl = workro_policy.stricter_data_level(data_level, spec.get("data_level", data_level))
        if enforce_vm_accept_data_level and spec_dl != "normal":
            raise ValueError(f"{path}: vm_accept requires normal data_level")
        if "sha" in spec:
            if not vm_accept_sha(spec["sha"]):
                raise ValueError(f"{path}: invalid vm_accept sha")
        else:
            parents = [entries[dep][2] for dep in deps[node]]
            parent_bad_dl = (
                enforce_vm_accept_data_level
                and len(parents) == 1
                and workro_policy.stricter_data_level(data_level, parents[0].get("data_level", data_level)) != "normal"
            )
            if len(parents) != 1 or parents[0].get("type") == "vm_accept" or parent_bad_dl:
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
        artifacts = sorted(name for kind, name in resources[node] if kind == "generated_artifact")
        files[node] = [*allowed, *artifacts]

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
                if sources.isdisjoint(owned_sources):
                    continue
                files[node].append(test)
                if not path_within_owned_files(test, allowed):
                    missing_tests.setdefault(node, []).append(test)

    _reject_unordered_overlaps(deps, waves, files, resources)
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
                parents = {
                    edge["id"].strip() for key in _DEP_KEYS for edge in spec.get(key, ())
                    if edge["evidence"]["kind"] in ("file", "interface")
                }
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


def run_task_specs(a, raw_argv, levels, driver, run_task, pool_factory, run_json):
    """Validate and run the batch requested by the workro-run CLI."""
    from workro import accept, dispatch, exec_local, ledger, policy, route

    batch = a.run_id or f"run-{time.time_ns()}-{os.getpid()}"
    cfg_dir = os.path.realpath(str(policy.resolve_config_dir(a.config_dir)))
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
                                   data_level=a.data_level, enforce_vm_accept_data_level=False)
    example_dir = driver.parent.parent / "config"
    if dag:
        entries, deps = dag
        specs = list(entries.values())
        worker_cap = dispatch.batch_worker_cap(a.config_dir, example_dir=example_dir)
    else:
        specs, worker_cap = dispatch.prepare_batch(a.task_spec, a.repo, levels, a.config_dir, example_dir=example_dir)
    for _, filename, spec in specs:
        if "est_lines" in spec and (type(spec["est_lines"]) is not int or spec["est_lines"] < 0):
            raise ValueError(f"{filename}: invalid est_lines")
        if "risk" in spec:
            _validate_risk(spec["risk"], _spec_error_label(filename, spec))
    preflight_levels = preflight_batch_data_levels(
        specs, batch=batch, state_dir_path=sd, cfg_dir=cfg_dir,
        repo=a.repo, cli_data_level=getattr(a, "data_level", None), dag=dag,
    )
    batch_resume = [str(driver), *accept.driver_resume_args(raw_argv, batch, sd)]
    if dag:
        history = ledger.Ledger(sd)
        manifest_nodes = record_manifest_nodes(history, batch, entries, deps)

    def worker(entry, upstream_tip=None):
        index, filename, spec = entry
        rid = f"{batch}-{index}"
        cmd = batch_resume
        try:
            cli_level = getattr(a, "data_level", None)
            spec_level = spec.get("data_level") if "data_level" in spec else None
            preflight_level = preflight_levels.get(index)
            level_inputs = [lv for lv in (cli_level, spec_level, preflight_level) if lv is not None]
            task_op_level = policy.stricter_data_level(*level_inputs) if level_inputs else None
            if spec.get("type") == "vm_accept":
                vm_args = argparse.Namespace(**vars(a))
                if task_op_level is not None:
                    vm_args.data_level = task_op_level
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
            args.data_level = task_op_level
            args.risk = spec.get("risk", a.risk)
            args.implement_placement = spec.get("placement_constraint", a.implement_placement)
            args.est_lines = spec.get("est_lines")
            cmd = [str(driver), "--repo", a.repo, "--data-level", args.data_level,
                   "--task-file", args.task_file, "--title", args.title, "--run-id", rid]
            for flag in ("allowed_file", "verify", "config_dir", "state_dir", "risk", "base_branch", "base_sha", "plan_file", "poll_interval", "timeout", "implement_placement", "est_lines"):
                value = getattr(args, flag)
                for item in (value if isinstance(value, list) else [value]):
                    if item is not None:
                        cmd.extend(("--" + flag.replace("_", "-"), str(item)))
            if a.no_rework:
                cmd.append("--no-rework")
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


def preflight_checkout(cfg_dir: str, repo: str, env: dict[str, str], retry_failed=False, placement=None, data_level=None, risk="normal", estimate=None, owned_files=None, *, run_ok, fail) -> tuple[str, str, str, str, object]:
    from workro import accept, cli, dispatch, exec_local, orca_probe, route

    try:
        cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
    except exec_local.ExecLocalError as exc:
        fail(f"preflight: invalid config in {cfg_dir}: {exc}")
    if (lanes_err := route.preflight_lanes_config(cfg_dir, repo=repo if placement is not None else None, placement_constraint=placement, data_level=data_level)) and not (retry_failed and lanes_err.startswith("rated_lane_not_live (")):
        fail(f"preflight: {lanes_err}")
    if placement is not None:
        routing_cfg = route.load_config(config_dir=cfg_dir)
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


_REVIEW_SUFFIX_RE = re.compile(
    r"^-rev(?:-attempt-[1-9][0-9]*)?(?:-(?:blind_primary|blind_secondary|security))?(?:-verdict-retry)?$"
)
_REVIEW_NODE_RUN_ID_RE = re.compile(
    r"^(.+)-rev(?:-attempt-[1-9][0-9]*)?(?:-(?:blind_primary|blind_secondary|security))?(?:-verdict-retry)?$"
)


def _valid_run_id_token(token: Any) -> bool:
    from workro import exec_local

    if type(token) is not str or not token:
        return False
    try:
        exec_local._validate_identifier(token, "run_id")
    except exec_local.ExecLocalError:
        return False
    return True


def _node_id_matches_run(node_id: Any, run_id: str) -> bool:
    if type(node_id) is not str or type(run_id) is not str or not run_id:
        return False
    if node_id == f"{run_id}-impl" or node_id == f"{run_id}-vm-accept":
        return True
    return node_id.startswith(f"{run_id}-rev") and bool(_REVIEW_SUFFIX_RE.fullmatch(node_id[len(run_id):]))


def _handover_event_doc(ev: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    raw = ev.get("graph")
    if type(raw) is not str or not raw.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _event_belongs_to_run(ev: Mapping[str, Any], run_id: str) -> bool:
    if not isinstance(ev, Mapping) or type(run_id) is not str or not run_id:
        return False
    ev_type = ev.get("type")
    if ev_type == "graph_accepted" and isinstance(ev.get("writer_node_id"), str):
        return ev["writer_node_id"] == f"{run_id}-impl"
    if ev_type == "handover":
        doc = _handover_event_doc(ev)
        if isinstance(doc, dict):
            source = doc.get("source")
            if isinstance(source, dict):
                approval = source.get("approval")
                if isinstance(approval, str) and approval.startswith("workro-run:"):
                    return approval[len("workro-run:"):] == run_id
            writer_node = doc.get("writer_node")
            if isinstance(writer_node, dict) and isinstance(writer_node.get("id"), str):
                return writer_node["id"] == f"{run_id}-impl"
    if ev_type == "supervisor_message":
        sample_ref = ev.get("sample_ref")
        graph = ev.get("graph")
        if (
            type(sample_ref) is str
            and type(graph) is str
            and bool(graph)
            and sample_ref == run_id
            and sample_ref.startswith(f"{graph}-")
        ):
            suffix = sample_ref[len(graph) + 1:]
            if suffix.isascii() and suffix.isdigit():
                return True
    return _node_id_matches_run(ev.get("node"), run_id)


def _read_ledger_events_for_run_check(ledger_path: Path) -> List[Dict[str, Any]]:
    if not os.path.lexists(ledger_path):
        return []
    if os.path.islink(ledger_path) or not ledger_path.is_file():
        raise ValueError("ledger path must be a regular file")
    events: List[Dict[str, Any]] = []
    with open(ledger_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                events.append(ev)
    return events


def _ledger_run_data_level_from_events(events: Sequence[Mapping[str, Any]], run_id: str) -> Optional[str]:
    from workro import policy

    levels: List[str] = []
    for ev in events:
        if ev.get("type") not in ("handover", "graph_accepted"):
            continue
        if not _event_belongs_to_run(ev, run_id):
            continue
        lv = ev.get("data_level")
        if type(lv) is str and lv in policy.VALID_DATA_LEVELS:
            levels.append(lv)
        if ev.get("type") == "handover":
            doc = _handover_event_doc(ev)
            if isinstance(doc, dict):
                dlv = doc.get("data_level")
                if type(dlv) is str and dlv in policy.VALID_DATA_LEVELS:
                    levels.append(dlv)
    return policy.stricter_data_level(*levels) if levels else None


def _ledger_run_data_level(ledger_path: Path, run_id: str) -> Optional[str]:
    """Return strictest valid data_level already recorded in ledger.jsonl for run_id's own nodes, or None."""
    return _ledger_run_data_level_from_events(_read_ledger_events_for_run_check(ledger_path), run_id)


def _run_metadata_has_run_state(state_dir_path: Path, run_id: str) -> bool:
    """Return True when run-metadata.json names a runtime node belonging to run_id (exact match)."""
    if type(run_id) is not str or not run_id:
        return False
    meta_path = state_dir_path / "run-metadata.json"
    if not os.path.lexists(meta_path):
        return False
    metadata = _read_run_metadata(meta_path)
    node_map = metadata.get("manifest_node_map")
    if isinstance(node_map, dict):
        if any(_node_id_matches_run(node, run_id) for node in node_map.values()):
            return True
    batches = metadata.get("manifest_batches")
    if isinstance(batches, list):
        for entry in batches:
            if isinstance(entry, dict) and isinstance(entry.get("manifest_node_map"), dict):
                if any(_node_id_matches_run(node, run_id) for node in entry["manifest_node_map"].values()):
                    return True
    edges = metadata.get("node_dependency_edges")
    if isinstance(edges, dict):
        for child, parents in edges.items():
            if _node_id_matches_run(child, run_id):
                return True
            if isinstance(parents, list) and any(_node_id_matches_run(parent, run_id) for parent in parents):
                return True
    return False


def _ledger_has_run_state(ledger_path: Path, run_id: str) -> bool:
    """Return True when ledger.jsonl or sibling run-metadata.json contains any trace of run_id."""
    if any(_event_belongs_to_run(ev, run_id) for ev in _read_ledger_events_for_run_check(ledger_path)):
        return True
    return _run_metadata_has_run_state(ledger_path.parent, run_id)


def run_id_for_node(
    node_id: Any,
    handover_record: Optional[Mapping[str, Any]] = None,
    handover_event: Optional[Mapping[str, Any]] = None,
    events: Sequence[Mapping[str, Any]] = (),
) -> Optional[str]:
    """Resolve the run_id owning node_id from handover provenance, writer binding, or canonical suffix."""
    if isinstance(handover_record, Mapping):
        source = handover_record.get("source")
        if isinstance(source, Mapping):
            approval = source.get("approval")
            if isinstance(approval, str) and approval.startswith("workro-run:"):
                rid = approval[len("workro-run:"):]
                if _valid_run_id_token(rid):
                    return rid

    writer_node_id: Optional[str] = None
    if isinstance(handover_record, Mapping):
        writer_node = handover_record.get("writer_node")
        if isinstance(writer_node, Mapping) and isinstance(writer_node.get("id"), str):
            writer_node_id = writer_node["id"]
    if writer_node_id is None and events:
        ho_node = handover_event.get("node") if isinstance(handover_event, Mapping) else node_id
        for ev in reversed(events):
            if ev.get("type") == "graph_accepted" and ev.get("node") == ho_node and isinstance(ev.get("writer_node_id"), str):
                writer_node_id = ev["writer_node_id"]
                break
    if writer_node_id:
        for ev in reversed(events):
            if ev.get("type") == "handover" and ev.get("node") == writer_node_id:
                doc = _handover_event_doc(ev)
                if isinstance(doc, dict):
                    src = doc.get("source")
                    if isinstance(src, dict):
                        approval = src.get("approval")
                        if isinstance(approval, str) and approval.startswith("workro-run:"):
                            rid = approval[len("workro-run:"):]
                            if _valid_run_id_token(rid):
                                return rid
                break
        if writer_node_id.endswith("-impl"):
            rid = writer_node_id[:-len("-impl")]
            if _valid_run_id_token(rid):
                return rid

    if type(node_id) is str:
        if node_id.endswith("-vm-accept"):
            rid = node_id[:-len("-vm-accept")]
            if _valid_run_id_token(rid):
                return rid
        if node_id.endswith("-impl"):
            rid = node_id[:-len("-impl")]
            if _valid_run_id_token(rid):
                return rid
        match = _REVIEW_NODE_RUN_ID_RE.fullmatch(node_id)
        if match and _valid_run_id_token(match.group(1)):
            return match.group(1)
    return None


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _read_existing_data_level_pin(run_dir: Path, repo: Optional[str] = None) -> Optional[Tuple[Path, Dict[str, Any]]]:
    """Read and verify an existing self-signed run_dir/data-level/data-level.json; return None only when absent."""
    from workro import accept, policy

    directory = run_dir / "data-level"
    if not os.path.lexists(directory):
        return None
    if accept._has_symlink_component(directory):
        raise ValueError("data-level pin directory contains a symlink")
    path = directory / "data-level.json"
    doc = policy.check_data_level_pin(path, expected_repo=repo)
    return path, doc


def _write_data_level_pin(directory: Path, doc: Dict[str, Any]) -> Path:
    """Atomically write or replace the self-signed data-level.json (0400) in one step."""
    from workro import accept, policy

    if accept._has_symlink_component(directory):
        raise policy.DataLevelRecordWriteError("data-level pin directory contains a symlink")
    signed = {
        "version": 1,
        "repo": doc["repo"],
        "data_level": doc["data_level"],
        "repo_policy_sha256": doc["repo_policy_sha256"],
    }
    signed["sha256"] = policy.policy_digest(signed)
    payload = (json.dumps(signed, sort_keys=True) + "\n").encode("utf-8")
    path = directory / "data-level.json"

    try:
        if not os.path.lexists(directory):
            directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".data-level-", dir=directory.parent) as temp:
                staged = Path(temp) / "pin"
                staged.mkdir(mode=0o700)
                target = staged / path.name
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.chmod(target, 0o400)
                except Exception:
                    try:
                        os.unlink(target)
                    except OSError:
                        pass
                    raise
                _fsync_dir(staged)
                staged.rename(directory)
                _fsync_dir(directory.parent)
        else:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(tmp_name, 0o400)
                os.replace(tmp_name, path)
                _fsync_dir(directory)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        policy.check_data_level_pin(path, expected_repo=signed["repo"])
    except policy.DataLevelRecordWriteError:
        raise
    except (OSError, ValueError) as exc:
        raise policy.DataLevelRecordWriteError(str(exc)) from exc
    return path


def _decide_and_record_run_data_level(
    run_dir: Path,
    state_dir_path: Optional[str],
    rid: str,
    repo: Optional[str],
    derived_levels: Sequence[str] | str,
    policy_digest: Optional[str],
    *,
    create_if_absent: bool,
    record_normal_when_unpinned: bool = True,
    history: Any = None,
) -> Tuple[Optional[Path], str, Optional[str]]:
    """Shared step: compute strictest level and atomically record for runs with state.

    Never creates state_dir or ledger.jsonl.lock when history is None, create_if_absent is False,
    and the run has no existing state on disk.
    """
    from workro import ledger as workro_ledger, policy

    input_levels = [derived_levels] if isinstance(derived_levels, str) else list(derived_levels)
    expected_repo = repo if (type(repo) is str and repo.strip()) else None

    def _inspect_readonly() -> Tuple[Optional[Tuple[Path, Dict[str, Any]]], Optional[str], bool]:
        existing = _read_existing_data_level_pin(run_dir, expected_repo)
        ledger_path = Path(state_dir_path, "ledger.jsonl") if state_dir_path is not None else None
        ledger_lv = _ledger_run_data_level(ledger_path, rid) if ledger_path is not None else None
        has_state = (
            existing is not None
            or os.path.lexists(run_dir)
            or (ledger_path is not None and _ledger_has_run_state(ledger_path, rid))
        )
        return existing, ledger_lv, has_state

    def _under_lock() -> Tuple[Optional[Path], str, Optional[str]]:
        existing, ledger_lv, has_state = _inspect_readonly()
        candidates = list(input_levels)
        if existing is not None:
            candidates.append(existing[1]["data_level"])
        if ledger_lv is not None:
            candidates.append(ledger_lv)
        effective = policy.stricter_data_level(*candidates)
        should_write = (
            (create_if_absent and existing is None)
            or (has_state and existing is not None and effective != existing[1]["data_level"])
            or (has_state and existing is None and (record_normal_when_unpinned or effective != "normal"))
        )
        if should_write:
            write_repo = expected_repo or (existing[1]["repo"] if existing is not None else None)
            write_digest = policy_digest or (existing[1]["repo_policy_sha256"] if existing is not None else None)
            if write_repo is None or write_digest is None:
                raise policy.DataLevelRecordWriteError("missing repo or policy digest for data-level record")
            doc = {
                "version": 1,
                "repo": write_repo,
                "data_level": effective,
                "repo_policy_sha256": write_digest,
            }
            pin_path = _write_data_level_pin(run_dir / "data-level", doc)
            return pin_path, effective, write_digest
        if existing is not None:
            return existing[0], effective, existing[1]["repo_policy_sha256"]
        return None, effective, policy_digest

    if history is not None:
        with history.exclusive_lock():
            return _under_lock()
    if not create_if_absent:
        if not os.path.lexists(run_dir) and (state_dir_path is None or not os.path.lexists(state_dir_path)):
            effective = policy.stricter_data_level(*input_levels)
            return None, effective, policy_digest
        _, _, has_state = _inspect_readonly()
        if not has_state:
            effective = policy.stricter_data_level(*input_levels)
            return None, effective, policy_digest
    if state_dir_path is not None:
        with workro_ledger.Ledger(state_dir_path).exclusive_lock():
            return _under_lock()
    return _under_lock()


def decide_run_data_level(
    run_dir: Path,
    cfg_dir: str,
    repo: str,
    operator_level: Optional[str],
    *,
    state_dir_path: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Tuple[str, str]:
    """Decide effective run data level before preflight/Orca/route/dispatch; record before stopping on existing state."""
    from workro import policy

    decision = policy.resolve_run_data_level(repo, config_dir=cfg_dir, operator_level=operator_level)
    if decision.data_level is None or decision.policy_digest is None:
        raise policy.DataLevelStop(
            decision.reason or policy.POLICY_UNREADABLE_REASON,
            decision.message or "repo policy could not decide data_level",
        )
    rid = run_id or run_dir.name
    _, effective, pol_sha = _decide_and_record_run_data_level(
        run_dir, state_dir_path, rid, repo, decision.data_level, decision.policy_digest,
        create_if_absent=False,
    )
    if effective == policy.NO_MODEL_LEVEL:
        raise policy.DataLevelStop(
            policy.DATA_LEVEL_NO_MODEL_REASON,
            f"data_level 'phi' forbids all model calls for repo {repo!r}",
        )
    assert pol_sha is not None
    return effective, pol_sha


def pin_run_data_level(
    history: Any,
    run_dir: Path,
    cfg_dir: str,
    repo: str,
    operator_level: Optional[str],
    *,
    run_id: Optional[str] = None,
) -> Tuple[Path, str, str]:
    """Persist (once per run) or monotonically tighten the run's decided data level and merged policy digest."""
    from workro import policy

    decision = policy.resolve_run_data_level(repo, config_dir=cfg_dir, operator_level=operator_level)
    if decision.data_level is None or decision.policy_digest is None:
        raise policy.DataLevelStop(
            decision.reason or policy.POLICY_UNREADABLE_REASON,
            decision.message or "repo policy could not decide data_level",
        )
    rid = run_id or run_dir.name
    pin_path, effective, pol_sha = _decide_and_record_run_data_level(
        run_dir, history.state_dir, rid, repo, decision.data_level, decision.policy_digest,
        create_if_absent=True, history=history,
    )
    assert pin_path is not None and pol_sha is not None
    if effective == policy.NO_MODEL_LEVEL:
        raise policy.DataLevelStop(
            policy.DATA_LEVEL_NO_MODEL_REASON,
            f"data_level 'phi' forbids all model calls for repo {repo!r}",
        )
    return pin_path, effective, pol_sha


def preflight_batch_data_levels(
    specs: Sequence[Tuple[int, str, Mapping[str, Any]]],
    *,
    batch: Optional[str],
    state_dir_path: Optional[str],
    cfg_dir: str,
    repo: str,
    cli_data_level: Optional[str],
    dag: Optional[Tuple[Dict[str, Tuple[int, str, Mapping[str, Any]]], Dict[str, Tuple[str, ...]]]] = None,
) -> Dict[int, str]:
    """Derive strictest data level for every batch task, record existing-state runs before stopping, then enforce."""
    from workro import accept, policy

    repo_decision = policy.resolve_run_data_level(repo, config_dir=cfg_dir)
    if repo_decision.data_level is None or repo_decision.policy_digest is None:
        raise policy.DataLevelStop(
            repo_decision.reason or policy.POLICY_UNREADABLE_REASON,
            repo_decision.message or "repo policy refused batch",
        )
    effective_by_index: Dict[int, str] = {}
    effective_by_id: Dict[str, str] = {}
    phi_stop = False
    for index, filename, spec in specs:
        if "data_level" in spec and spec["data_level"] is None:
            raise policy.DataLevelStop(policy.INVALID_DATA_LEVEL_REASON, f"{filename}: data_level must not be None")
        op_inputs = [lv for lv in (cli_data_level, spec.get("data_level")) if lv is not None]
        task_derived = (
            policy.stricter_data_level(repo_decision.data_level, *op_inputs)
            if op_inputs
            else repo_decision.data_level
        )
        effective = task_derived
        if batch and state_dir_path is not None:
            rid = f"{batch}-{index}"
            run_dir = Path(state_dir_path, "runs", rid)
            if accept._has_symlink_component(run_dir):
                raise ValueError(f"run directory must be under the resolved state directory without symlink components: {rid}")
            _, effective, _ = _decide_and_record_run_data_level(
                run_dir, state_dir_path, rid, repo, task_derived, repo_decision.policy_digest,
                create_if_absent=False,
            )
        effective_by_index[index] = effective
        raw_id = spec.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            effective_by_id[raw_id.strip()] = effective
        if effective == policy.NO_MODEL_LEVEL:
            phi_stop = True
    if phi_stop:
        raise policy.DataLevelStop(
            policy.DATA_LEVEL_NO_MODEL_REASON,
            f"data_level 'phi' forbids all model calls for repo {repo!r}",
        )
    deps = dag[1] if dag is not None else {}
    for index, filename, spec in specs:
        if spec.get("type") != "vm_accept":
            continue
        if effective_by_index[index] != "normal":
            raise policy.DataLevelStop("data_level_local_only", f"{filename}: vm_accept requires normal data_level")
        if "sha" not in spec:
            task_id = spec["id"].strip() if isinstance(spec.get("id"), str) else ""
            parents = deps.get(task_id, ())
            if any(effective_by_id.get(parent) != "normal" for parent in parents):
                raise policy.DataLevelStop(
                    "data_level_local_only",
                    f"{filename}: vm_accept requires a SHA or one normal implement dependency",
                )
    return effective_by_index


@dataclass(frozen=True)
class NodeDataLevelResult:
    ok: bool
    data_level: Optional[str]
    reason: Optional[str]
    has_recorded_level: bool
    policy_digest: Optional[str]


def read_recorded_run_data_level(
    state_dir: Optional[str],
    node_id: str,
    *,
    repo: Optional[str] = None,
    handover_record: Optional[Mapping[str, Any]] = None,
    handover_event: Optional[Mapping[str, Any]] = None,
    events: Sequence[Mapping[str, Any]] = (),
) -> Tuple[Optional[str], bool]:
    """Return (recorded_data_level, has_recorded_pin) from state_dir without environment variables.

    Raises ValueError/OSError if a pin directory exists for the node's run but is invalid or tampered.
    """
    if not state_dir:
        return None, False
    rid = run_id_for_node(node_id, handover_record, handover_event, events)
    if rid is None:
        return None, False
    run_dir = Path(state_dir, "runs", rid)
    expected_repo = repo if (type(repo) is str and repo.strip()) else None
    existing = _read_existing_data_level_pin(run_dir, expected_repo)
    if existing is None:
        return None, False
    return existing[1]["data_level"], True


def resolve_node_data_level(
    state_dir: Optional[str],
    node_id: str,
    *,
    repo: Optional[str],
    handover_level: Optional[str],
    events: Sequence[Mapping[str, Any]],
    handover_record: Optional[Mapping[str, Any]] = None,
    handover_event: Optional[Mapping[str, Any]] = None,
    config_dir: Any = None,
    history: Any = None,
) -> NodeDataLevelResult:
    """Resolve effective data level for route/dispatch and record stricter levels via the shared step."""
    from workro import accept, policy

    if handover_level is not None and (type(handover_level) is not str or handover_level not in policy.VALID_DATA_LEVELS):
        return NodeDataLevelResult(False, None, policy.INVALID_DATA_LEVEL_REASON, False, None)

    rid = run_id_for_node(node_id, handover_record, handover_event, events)
    belongs_to_run = bool(state_dir and rid is not None)
    run_dir = Path(state_dir, "runs", rid) if belongs_to_run else None
    recorded_level: Optional[str] = None
    has_recorded_level = False
    if belongs_to_run:
        assert run_dir is not None
        if accept._has_symlink_component(run_dir):
            return NodeDataLevelResult(False, None, policy.DATA_LEVEL_RECORD_WRITE_FAILED_REASON, True, None)
        try:
            recorded_level, has_recorded_level = read_recorded_run_data_level(
                state_dir, node_id, repo=repo,
                handover_record=handover_record, handover_event=handover_event, events=events,
            )
        except (OSError, ValueError):
            return NodeDataLevelResult(False, None, policy.INVALID_DATA_LEVEL_REASON, True, None)

    node_ledger_levels: List[str] = []
    ho_node = handover_event.get("node") if isinstance(handover_event, Mapping) else node_id
    target_ids = {x for x in (node_id, ho_node) if isinstance(x, str) and x}
    ev_types = ("graph_accepted",) if (handover_event is not None and handover_level is not None) else ("handover", "graph_accepted")
    for ev in events:
        if ev.get("type") in ev_types and ev.get("node") in target_ids and "data_level" in ev:
            lv = ev["data_level"]
            node_ledger_levels.append(lv if (type(lv) is str and lv in policy.VALID_DATA_LEVELS) else "local_only")

    policy_level: Optional[str] = None
    pol_digest: Optional[str] = None
    has_repo = type(repo) is str and bool(repo.strip())
    if has_repo or has_recorded_level:
        merged, pol_err_reason, _ = policy.load_repo_policy_checked(config_dir=config_dir)
        if merged is None:
            if pol_err_reason in (policy.POLICY_DIGEST_INVALID_REASON, policy.POLICY_UNREADABLE_REASON):
                if handover_level == policy.NO_MODEL_LEVEL and not belongs_to_run:
                    return NodeDataLevelResult(False, policy.NO_MODEL_LEVEL, policy.DATA_LEVEL_NO_MODEL_REASON, False, None)
                return NodeDataLevelResult(False, None, pol_err_reason, has_recorded_level, None)
            if pol_err_reason == policy.POLICY_MISSING_REASON:
                if has_recorded_level:
                    return NodeDataLevelResult(False, None, policy.POLICY_MISSING_REASON, True, None)
            else:
                return NodeDataLevelResult(False, None, pol_err_reason or policy.POLICY_UNREADABLE_REASON, has_recorded_level, None)
        else:
            pol_digest = merged["sha256"]
            pol_dec = policy.derive_run_data_level(repo, merged)
            if pol_dec.reason == policy.POLICY_REPO_MISSING_REASON:
                if has_recorded_level:
                    return NodeDataLevelResult(False, None, policy.POLICY_REPO_MISSING_REASON, True, pol_digest)
                policy_level = "local_only"
            elif pol_dec.data_level is None:
                return NodeDataLevelResult(
                    False, None, pol_dec.reason or policy.POLICY_UNREADABLE_REASON, has_recorded_level, pol_digest,
                )
            else:
                policy_level = pol_dec.data_level

    candidates = [
        lv for lv in (handover_level, recorded_level, *node_ledger_levels, policy_level)
        if lv is not None
    ]
    if belongs_to_run and candidates:
        assert run_dir is not None and rid is not None
        if pol_digest is not None or has_recorded_level:
            try:
                pin_path, effective, effective_digest = _decide_and_record_run_data_level(
                    run_dir, state_dir, rid, repo, candidates, pol_digest,
                    create_if_absent=False,
                    record_normal_when_unpinned=False,
                    history=history,
                )
                has_recorded_level = has_recorded_level or (pin_path is not None)
                pol_digest = effective_digest or pol_digest
            except policy.DataLevelRecordWriteError:
                return NodeDataLevelResult(False, None, policy.DATA_LEVEL_RECORD_WRITE_FAILED_REASON, has_recorded_level, pol_digest)
            except (OSError, ValueError):
                return NodeDataLevelResult(False, None, policy.INVALID_DATA_LEVEL_REASON, has_recorded_level, pol_digest)
        else:
            effective = policy.stricter_data_level(*candidates)
    else:
        effective = policy.stricter_data_level(*candidates) if candidates else None

    if effective == policy.NO_MODEL_LEVEL:
        return NodeDataLevelResult(False, policy.NO_MODEL_LEVEL, policy.DATA_LEVEL_NO_MODEL_REASON, has_recorded_level, pol_digest)
    return NodeDataLevelResult(True, effective, None, has_recorded_level, pol_digest)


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
                merged, err_reason, err_msg = policy.load_repo_policy_checked(config_dir=cfg_dir)
                if merged is None:
                    raise policy.DataLevelStop(
                        err_reason or policy.POLICY_UNREADABLE_REASON,
                        err_msg or "repo policy unreadable",
                    )
                repo_doc = policy.read_config_object(repo_path)
                settings = policy.read_optional_config_object(Path(cfg_dir, "config.json"))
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


def _normalize_py_path(raw_path: Any) -> Optional[str]:
    """Normalize a repo-relative POSIX .py path, rejecting absolute paths, '..' and non-.py files."""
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
    if not norm.endswith(".py"):
        return None
    return norm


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

    modules: Set[str] = set()
    allowed_py: Set[str] = set()
    glob_py: List[str] = []

    for raw_path in allowed_files:
        norm = _normalize_py_path(raw_path)
        if norm is None:
            continue
        allowed_py.add(norm)
        if _has_glob(norm):
            glob_py.append(norm)
        direct_mod = _test_path_to_module(norm)
        if direct_mod is not None:
            modules.add(direct_mod)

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

    commands: List[str] = []
    if modules:
        commands.append(f"PYTHONPATH=src python3 -B -m unittest {' '.join(sorted(modules))}")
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
        allowed_by_id[task_id] = _allowed_batch_paths(allowed_files, task_id, None)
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
    files: Dict[str, List[str]] = {}
    for node in ids:
        artifacts = sorted(name for kind, name in resources_by_id[node] if kind == "generated_artifact")
        files[node] = [*allowed_by_id[node], *artifacts]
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
