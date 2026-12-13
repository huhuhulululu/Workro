"""Parallel-safety checker for Workro task specs: allowed_files overlap and dependency cycles."""

from __future__ import annotations

import argparse
import ast
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
import graphlib
from itertools import combinations
import json
from pathlib import Path, PureWindowsPath
import sys
import tokenize
from typing import Any, Dict, List, Optional, Set, Tuple

EXIT_OK = 0
EXIT_CONFLICT = 1
EXIT_ERROR = 2

_GLOB_CHARS = frozenset({"*", "?", "["})
_ID_KEYS = ("id", "task_id", "title", "task_file")
_DEP_KEYS = ("depends_on", "hard_deps")
_VALID_DATA_LEVELS = frozenset({"normal", "local_only", "phi"})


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


def _validate_optional_fields(spec: Mapping[str, Any], label: str) -> None:
    if "verify" in spec:
        _validate_str_list(spec["verify"], label, "verify", allow_empty=True)
    if "data_level" in spec:
        val = spec["data_level"]
        if type(val) is not str or val not in _VALID_DATA_LEVELS:
            expected = ", ".join(sorted(_VALID_DATA_LEVELS))
            raise ValueError(f"{label}: invalid data_level {val!r} (expected {expected})")


def _spec_allowed_files(spec: Mapping[str, Any], label: str) -> List[str]:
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


def _spec_deps(spec: Mapping[str, Any], label: str) -> List[str]:
    deps: List[str] = []
    seen: Set[str] = set()
    for key in _DEP_KEYS:
        if key not in spec:
            continue
        entries = _validate_str_list(spec[key], label, key, allow_empty=True)
        for item in entries:
            dep = item.strip()
            if dep not in seen:
                seen.add(dep)
                deps.append(dep)
    return deps


def _normalize_specs(
    specs: Sequence[Mapping[str, Any]], *, require_known_deps: bool = False,
) -> Tuple[List[str], List[List[str]], Dict[int, List[int]]]:
    if isinstance(specs, (str, bytes)) or not isinstance(specs, Sequence):
        raise ValueError("specs must be a sequence of task-spec mappings")
    ids: List[str] = []
    files_by_idx: List[List[str]] = []
    raw_deps: List[List[str]] = []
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
        raw_deps.append(_spec_deps(spec, label))

    adj: Dict[int, List[int]] = {}
    for idx, dep_names in enumerate(raw_deps):
        targets: List[int] = []
        seen: Set[int] = set()
        for dep in dep_names:
            target_idx = index_by_id.get(dep)
            if target_idx is None and require_known_deps:
                raise ValueError(f"task {ids[idx]!r} references missing dependency {dep!r}")
            if target_idx is not None and target_idx not in seen:
                seen.add(target_idx)
                targets.append(target_idx)
        adj[idx] = targets

    return ids, files_by_idx, adj


def dependency_graph(specs: Sequence[Mapping[str, Any]]) -> Dict[str, Tuple[str, ...]]:
    """Return normalized task predecessors, requiring every dependency to be present."""
    ids, _, adj = _normalize_specs(specs, require_known_deps=True)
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


def _checkout_test_imports(checkout: Path) -> Dict[str, Set[str]]:
    """Index Python tests within the supplied checkout without importing them."""
    imports: Dict[str, Set[str]] = {}
    tests_dir = checkout / "tests"
    if tests_dir.is_symlink() and not tests_dir.resolve().is_relative_to(checkout):
        return imports
    for path in sorted(tests_dir.rglob("*.py")):
        if not path.resolve().is_relative_to(checkout) or not path.is_file():
            continue
        relative = path.relative_to(checkout)
        try:
            with tokenize.open(path) as test_file:
                tree = ast.parse(test_file.read())
        except (OSError, SyntaxError, UnicodeError, ValueError, RecursionError):
            continue
        imports[relative.as_posix()] = _imported_source_paths(tree, relative)
    return imports


def _reject_unordered_overlaps(
    deps: Mapping[str, Sequence[str]],
    waves: Sequence[Sequence[str]],
    files: Mapping[str, Sequence[str]],
    resources: Mapping[str, Set[Tuple[str, str]]],
) -> None:
    from workro.accept import _owned_pattern_literal_prefix
    from workro.scheduler_graph import _shared_overlap

    ancestors: Dict[str, Set[str]] = {}
    for wave in waves:
        for node in wave:
            predecessors = set(deps[node])
            for dep in deps[node]:
                predecessors.update(ancestors[dep])
            ancestors[node] = predecessors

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
    checkout: Optional[str | Path] = None,
) -> Optional[Tuple[Dict[str, Tuple[int, str, Mapping[str, Any]]], Dict[str, Tuple[str, ...]]]]:
    """Return ``(entries, deps)`` when any spec declares ``depends_on``, else None.

    Cycles, missing dependencies, and overlaps between tasks that are not ordered
    by a transitive dependency raise ``ValueError`` before launch. Unreadable JSON
    returns None so the flat loader can emit its usual per-file diagnostic. An
    explicit checkout enables verify, symlink containment and companion-test checks.
    """
    from workro.accept import path_within_owned_files
    from workro.scheduler_graph import GraphError, extract_shared_resources

    try:
        specs = [(idx, path, json.loads(Path(path).read_text(encoding="utf-8"))) for idx, path in enumerate(paths, 1)]
    except (OSError, ValueError):
        return None
    if not any(isinstance(spec, dict) and "depends_on" in spec for _, _, spec in specs):
        return None
    entries: Dict[str, Tuple[int, str, Mapping[str, Any]]] = {}
    for idx, path, spec in specs:
        if not isinstance(spec, dict) or any(not isinstance(spec.get(key), str) or not spec[key].strip() for key in ("id", "task_file", "title")):
            raise ValueError(f"{path}: expected non-empty id, task_file and title")
        if "placement_constraint" in spec and parse_placement(spec["placement_constraint"])[0] is not None:
            raise ValueError(f"{path}: invalid placement_constraint {spec['placement_constraint']!r}")
        if "allowed_files" not in spec:
            raise ValueError(f"{path}: missing required field 'allowed_files'")
        entries[spec["id"].strip()] = (idx, path, spec)
    ids, allowed_files, adj = _normalize_specs([spec for _, _, spec in specs], require_known_deps=True)
    waves_idx, _, cycles = _toposort_waves_and_cycles(ids, adj)
    if cycles:
        conflicts = [{"kind": "dependency_cycle", "cycle": cycle} for cycle in cycles]
        raise ValueError(f"batch conflict: {json.dumps(conflicts)}")
    waves = [[ids[idx] for idx in wave] for wave in waves_idx]
    deps = {node: tuple(ids[dep] for dep in adj[idx]) for idx, node in enumerate(ids)}

    root = None
    if checkout is not None:
        try:
            root = Path(checkout).resolve(strict=True)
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
        node, tests = next(iter(missing_tests.items()))
        raise ValueError(f"{node}: companion test(s) missing from allowed_files: {', '.join(tests)}")
    for wave in waves:
        validate_wave([(idx, path, {**spec, "hard_deps": []}) for idx, path, spec in (entries[node] for node in wave)], repo)
    return entries, deps


def drive_dependency_batch(pool: Any, worker: Any, entries: Mapping[str, Any], deps: Mapping[str, Sequence[str]], cap: int, history: Any, batch: str) -> bool:
    """Launch ready specs up to ``cap`` and skip dependents of a failed upstream."""
    if cap < 1:
        raise ValueError("dependency batch worker cap must be positive")
    sorter = graphlib.TopologicalSorter(deps)
    sorter.prepare()
    events = {node: {"type": "supervisor_message", "graph": batch, "feature": node, "sample_ref": f"{batch}-{entry[0]}"} for node, entry in entries.items()}
    history.append_many([{**event, "status": "planned", "reason": f"depends_on={json.dumps(deps[node])}"} for node, event in events.items()])
    ready: deque[str] = deque(sorter.get_ready())
    active: Dict[Any, str] = {}
    failed: Dict[str, str] = {}
    while ready or active:
        while ready and len(active) < cap:
            node = ready.popleft()
            upstream = next((failed[dep] for dep in deps[node] if dep in failed), None)
            if upstream is None:
                active[pool.submit(worker, entries[node])] = node
                continue
            reason = f"upstream task {upstream!r} failed"
            history.append({**events[node], "status": "skipped", "reason": reason})
            print(f"[{batch}] skipped {node!r}: {reason}", file=sys.stderr)
            failed[node] = upstream
            sorter.done(node)
            ready.extend(sorter.get_ready())
        if not active:
            continue
        done, _pending = wait(active, return_when=FIRST_COMPLETED)
        for future in done:
            node = active.pop(future)
            ok = future.result()
            history.append({**events[node], "status": "succeeded" if ok else "failed"})
            if not ok:
                failed[node] = node
            sorter.done(node)
        ready.extend(sorter.get_ready())
    return not failed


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


def _check_group_overlaps(
    group: Sequence[int],
    ids: Sequence[str],
    files_by_idx: Sequence[Sequence[str]],
    prefixes_by_idx: Sequence[Sequence[Tuple[str, ...]]],
    *,
    wave: Optional[int] = None,
) -> List[Dict[str, Any]]:
    conflicts: List[Dict[str, Any]] = []
    for pos_a in range(len(group)):
        i = group[pos_a]
        files_i = files_by_idx[i]
        prefs_i = prefixes_by_idx[i]
        for pos_b in range(pos_a + 1, len(group)):
            j = group[pos_b]
            files_j = files_by_idx[j]
            prefs_j = prefixes_by_idx[j]
            for pa, pref_a in zip(files_i, prefs_i):
                for pb, pref_b in zip(files_j, prefs_j):
                    if _prefixes_conflict(pref_a, pref_b):
                        entry: Dict[str, Any] = {
                            "kind": "file_overlap",
                            "tasks": [ids[i], ids[j]],
                            "paths": [pa, pb],
                        }
                        if wave is not None:
                            entry["wave"] = wave
                        conflicts.append(entry)
    return conflicts


def find_cycles(specs: Sequence[Mapping[str, Any]]) -> List[List[str]]:
    """Return canonical dependency cycles detected across task specs."""
    ids, _, adj = _normalize_specs(specs)
    _, _, cycles = _toposort_waves_and_cycles(ids, adj)
    return cycles


def group_waves(specs: Sequence[Mapping[str, Any]]) -> List[List[str]]:
    """Group acyclic task specs into sequential execution waves by dependency."""
    ids, _, adj = _normalize_specs(specs)
    waves_idx, blocked, _ = _toposort_waves_and_cycles(ids, adj)
    if blocked:
        raise ValueError("cannot group waves: dependency cycle detected")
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

    Whole-plan mode (plan=True): groups specs into sequential dependency waves
    via graphlib.TopologicalSorter and checks allowed_files overlap only inside
    each wave (plus among any cycle-blocked specs). Dependency cycles are
    reported in both modes.
    """
    ids, files_by_idx, adj = _normalize_specs(specs)
    waves_idx, blocked, cycles = _toposort_waves_and_cycles(ids, adj)
    prefixes_by_idx = [[literal_prefix(p) for p in paths] for paths in files_by_idx]

    conflicts: List[Dict[str, Any]] = []
    if plan:
        for wave_num, group in enumerate(waves_idx):
            conflicts.extend(
                _check_group_overlaps(group, ids, files_by_idx, prefixes_by_idx, wave=wave_num)
            )
        if blocked:
            conflicts.extend(
                _check_group_overlaps(blocked, ids, files_by_idx, prefixes_by_idx)
            )
    else:
        all_indices = list(range(len(ids)))
        conflicts.extend(_check_group_overlaps(all_indices, ids, files_by_idx, prefixes_by_idx))

    for cycle in cycles:
        conflicts.append({"kind": "dependency_cycle", "cycle": cycle})

    return conflicts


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
        help="Group specs into sequential dependency waves and check overlap only inside each wave.",
    )
    parser.add_argument("spec_files", nargs="+", metavar="SPEC_JSON", help="Task-spec JSON files to check")

    try:
        args = parser.parse_args(argv)
        specs = _load_spec_files(args.spec_files)
        ids, _, adj = _normalize_specs(specs)
        issues = check_parallel(specs, plan=args.plan)
    except ValueError as exc:
        print(f"plan_check: {exc}", file=sys.stderr)
        print(json.dumps({"error": str(exc), "ok": False}, sort_keys=True))
        return EXIT_ERROR

    file_conflicts = [item for item in issues if item["kind"] == "file_overlap"]
    cycles = [item["cycle"] for item in issues if item["kind"] == "dependency_cycle"]
    result: Dict[str, Any] = {
        "ok": not file_conflicts and not cycles,
        "conflicts": file_conflicts,
        "cycles": cycles,
    }
    if args.plan:
        waves_idx, _, _ = _toposort_waves_and_cycles(ids, adj)
        result["waves"] = [[ids[i] for i in group] for group in waves_idx]
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK if result["ok"] else EXIT_CONFLICT


if __name__ == "__main__":
    raise SystemExit(main())
