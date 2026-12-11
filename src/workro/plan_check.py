"""Parallel-safety checker for Workro task specs: allowed_files overlap and dependency cycles."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

EXIT_OK = 0
EXIT_CONFLICT = 1
EXIT_ERROR = 2

_GLOB_CHARS = frozenset({"*", "?", "["})
_ID_KEYS = ("id", "task_id", "title", "task_file")
_DEP_KEYS = ("depends_on", "hard_deps", "deps")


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


def paths_conflict(path_a: str, path_b: str) -> bool:
    """Return True if two allowed_files patterns may overlap in parallel execution.

    Rule: case-insensitive, segment-wise literal prefix before the first glob char;
    any glob versus a literal path under its prefix conflicts; an empty literal
    prefix conflicts with everything.
    """
    pref_a = literal_prefix(path_a)
    pref_b = literal_prefix(path_b)
    if not pref_a or not pref_b:
        return True
    shorter, longer = (pref_a, pref_b) if len(pref_a) <= len(pref_b) else (pref_b, pref_a)
    return longer[: len(shorter)] == shorter


def _spec_id(spec: Mapping[str, Any], index: int) -> str:
    for key in _ID_KEYS:
        val = spec.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return f"spec-{index}"


def _spec_allowed_files(spec: Mapping[str, Any], label: str) -> List[str]:
    if "allowed_files" in spec:
        raw = spec["allowed_files"]
    elif "owned_files" in spec:
        raw = spec["owned_files"]
    else:
        return []
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"{label}: allowed_files must be a list of strings")
    return list(raw)


def _spec_deps(spec: Mapping[str, Any], label: str) -> List[str]:
    deps: List[str] = []
    seen: Set[str] = set()
    for key in _DEP_KEYS:
        if key not in spec or spec[key] is None:
            continue
        raw = spec[key]
        if not isinstance(raw, (list, tuple)) or not all(isinstance(item, str) for item in raw):
            raise ValueError(f"{label}: {key} must be a list of strings")
        for item in raw:
            dep = item.strip()
            if dep and dep not in seen:
                seen.add(dep)
                deps.append(dep)
    return deps


def _normalize_specs(
    specs: Sequence[Mapping[str, Any]],
) -> Tuple[List[str], List[List[str]], Dict[int, List[int]]]:
    if isinstance(specs, (str, bytes)) or not isinstance(specs, Sequence):
        raise ValueError("specs must be a sequence of task-spec mappings")
    ids: List[str] = []
    files_by_idx: List[List[str]] = []
    raw_deps: List[List[str]] = []
    indices_by_id: Dict[str, List[int]] = {}

    for idx, spec in enumerate(specs):
        if not isinstance(spec, Mapping):
            raise ValueError(f"spec at index {idx} must be a mapping")
        label = _spec_id(spec, idx)
        ids.append(label)
        indices_by_id.setdefault(label, []).append(idx)
        files_by_idx.append(_spec_allowed_files(spec, label))
        raw_deps.append(_spec_deps(spec, label))

    adj: Dict[int, List[int]] = {}
    for idx, dep_names in enumerate(raw_deps):
        targets: List[int] = []
        seen: Set[int] = set()
        for dep in dep_names:
            for target_idx in indices_by_id.get(dep, ()):
                if target_idx not in seen:
                    seen.add(target_idx)
                    targets.append(target_idx)
        adj[idx] = targets

    return ids, files_by_idx, adj


def _canonical_cycle(nodes: Sequence[str]) -> List[str]:
    if not nodes:
        return []
    min_pos = min(range(len(nodes)), key=lambda i: nodes[i])
    rotated = list(nodes[min_pos:]) + list(nodes[:min_pos])
    rotated.append(rotated[0])
    return rotated


def _find_cycles_indexed(ids: Sequence[str], adj: Mapping[int, Sequence[int]]) -> List[List[str]]:
    state: Dict[int, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: List[int] = []
    stack_pos: Dict[int, int] = {}
    cycles: List[List[str]] = []
    seen_cycles: Set[Tuple[str, ...]] = set()

    def dfs(node: int) -> None:
        state[node] = 1
        stack_pos[node] = len(stack)
        stack.append(node)
        for nxt in adj.get(node, ()):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                ring = [ids[i] for i in stack[stack_pos[nxt] :]]
                canon = _canonical_cycle(ring)
                key = tuple(canon)
                if key not in seen_cycles:
                    seen_cycles.add(key)
                    cycles.append(canon)
            elif nxt_state == 0:
                dfs(nxt)
        stack.pop()
        stack_pos.pop(node, None)
        state[node] = 2

    for idx in range(len(ids)):
        if state.get(idx, 0) == 0:
            dfs(idx)
    return cycles


def _compute_reachability(count: int, adj: Mapping[int, Sequence[int]]) -> Dict[int, Set[int]]:
    reach: Dict[int, Set[int]] = {}
    for start in range(count):
        visited: Set[int] = set()
        frontier = list(adj.get(start, ()))
        while frontier:
            cur = frontier.pop()
            if cur in visited:
                continue
            visited.add(cur)
            frontier.extend(adj.get(cur, ()))
        reach[start] = visited
    return reach


def find_cycles(specs: Sequence[Mapping[str, Any]]) -> List[List[str]]:
    """Return canonical dependency cycles detected across task specs."""
    ids, _, adj = _normalize_specs(specs)
    return _find_cycles_indexed(ids, adj)


def check_parallel(specs: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Return a list of parallel-safety conflicts (file overlaps and dependency cycles).

    Two specs conflict when they are not strictly ordered by acyclic dependencies
    and any pair of their allowed_files patterns overlaps under paths_conflict.
    Dependency cycles are also reported as conflicts.
    """
    ids, files_by_idx, adj = _normalize_specs(specs)
    cycles = _find_cycles_indexed(ids, adj)
    reach = _compute_reachability(len(ids), adj)

    conflicts: List[Dict[str, Any]] = []
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            # Strictly ordered by an acyclic dependency chain -> serialized across waves.
            if (j in reach[i]) != (i in reach[j]):
                continue
            for path_a in files_by_idx[i]:
                for path_b in files_by_idx[j]:
                    if paths_conflict(path_a, path_b):
                        conflicts.append(
                            {
                                "kind": "file_overlap",
                                "tasks": [ids[i], ids[j]],
                                "paths": [path_a, path_b],
                            }
                        )

    for cycle in cycles:
        conflicts.append({"kind": "dependency_cycle", "cycle": cycle})

    return conflicts


def _load_spec_files(paths: Sequence[str]) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{raw_path}: {exc}") from exc
        if isinstance(doc, dict):
            item = dict(doc)
            if not any(isinstance(item.get(k), str) and item[k].strip() for k in _ID_KEYS):
                item["id"] = path.stem
            specs.append(item)
        elif isinstance(doc, list):
            for idx, entry in enumerate(doc):
                if not isinstance(entry, dict):
                    raise ValueError(f"{raw_path}[{idx}]: expected JSON object")
                item = dict(entry)
                if not any(isinstance(item.get(k), str) and item[k].strip() for k in _ID_KEYS):
                    item["id"] = f"{path.stem}-{idx}"
                specs.append(item)
        else:
            raise ValueError(f"{raw_path}: expected JSON object or array of objects")
    return specs


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="workro.plan_check",
        description="Check Workro task-spec JSON files for parallel allowed_files overlaps and dependency cycles.",
    )
    parser.add_argument("spec_files", nargs="+", metavar="SPEC_JSON", help="Task-spec JSON files to check")
    args = parser.parse_args(argv)

    try:
        specs = _load_spec_files(args.spec_files)
        issues = check_parallel(specs)
    except ValueError as exc:
        print(f"plan_check: {exc}", file=sys.stderr)
        return EXIT_ERROR

    file_conflicts = [item for item in issues if item["kind"] == "file_overlap"]
    cycles = [item["cycle"] for item in issues if item["kind"] == "dependency_cycle"]
    result = {
        "ok": not file_conflicts and not cycles,
        "conflicts": file_conflicts,
        "cycles": cycles,
    }
    print(json.dumps(result, sort_keys=True))
    return EXIT_OK if result["ok"] else EXIT_CONFLICT


if __name__ == "__main__":
    raise SystemExit(main())
