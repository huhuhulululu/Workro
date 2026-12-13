"""Parallel-safety checker for Workro task specs: allowed_files overlap and dependency cycles."""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
import graphlib
import json
import os
from pathlib import Path
import subprocess
import sys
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


def _owned_with_extras(spec: Mapping[str, Any], extra: Sequence[str]) -> List[str]:
    owned = list(spec["allowed_files"])
    for path in extra:
        if path not in owned:
            owned.append(path)
    return owned


def _overlap_graph_nodes(
    entries: Mapping[str, Tuple[int, str, Mapping[str, Any]]],
    deps: Mapping[str, Sequence[str]],
    repo: str,
    extra_files: Optional[Mapping[str, Sequence[str]]],
) -> List[Dict[str, Any]]:
    """Build scheduler nodes whose owned files include companion and generated paths."""
    extras = extra_files or {}
    nodes: List[Dict[str, Any]] = []
    for node, (_idx, _path, spec) in entries.items():
        nodes.append({
            "id": node,
            "type": "implement",
            "repo": repo,
            "owned_files": _owned_with_extras(spec, extras.get(node, ())),
            "shared_resources": spec.get("shared_resources"),
            "source": {"plan_sha256": "0" * 64, "approval": "batch-validation"},
            "hard_deps": list(deps[node]),
        })
    return nodes


def _reject_unordered_overlaps(
    entries: Mapping[str, Tuple[int, str, Mapping[str, Any]]],
    deps: Mapping[str, Sequence[str]],
    repo: str,
    extra_files: Optional[Mapping[str, Sequence[str]]] = None,
) -> None:
    """Reject file or shared-resource overlap unless a transitive dependency orders the pair.

    Dynamic scheduling can run a later wave beside an unfinished, incomparable
    root, so a static wave split is not enough. ``extra_files`` adds companion
    tests and generated files on top of ``allowed_files``. Ordering comes from
    ``scheduler.validate_graph``; pattern overlap reuses ``owned_patterns_overlap``.
    """
    from workro.accept import owned_patterns_overlap
    from workro.scheduler import GraphError, _compute_ancestors, validate_graph

    nodes = _overlap_graph_nodes(entries, deps, repo, extra_files)
    try:
        validate_graph(nodes)
    except GraphError as exc:
        raise ValueError(f"batch conflict: {exc}") from exc
    by_id = {node["id"]: node for node in nodes}
    ancestors = _compute_ancestors(by_id)
    ids = list(by_id)
    for pos, left in enumerate(ids):
        for right in ids[pos + 1 :]:
            if left in ancestors[right] or right in ancestors[left]:
                continue
            for path_a in by_id[left]["owned_files"]:
                for path_b in by_id[right]["owned_files"]:
                    if owned_patterns_overlap(path_a, path_b):
                        raise ValueError(
                            "batch conflict: nodes "
                            f"{left!r} and {right!r} have overlapping owned_files "
                            f"({path_a!r}, {path_b!r}) without hard_deps ordering"
                        )


_GENERATED_RESOURCE_KINDS = frozenset({"generated", "generated_artifact", "generated_artifacts"})


def _append_unique(paths: List[str], path: str) -> None:
    cleaned = path.strip()
    if cleaned and cleaned not in paths:
        paths.append(cleaned)


def _resource_kind_name(entry: Any) -> Optional[Tuple[str, str]]:
    """Return kind and name for a shared_resources string or object entry.

    A blank ``kind`` falls back to ``type``, matching the scheduler. An object
    ``{"kind": "", "type": "generated_artifact", "target": "build/out.txt"}`` is
    therefore a generated artifact named by ``target``.
    """
    if isinstance(entry, str):
        if ":" not in entry:
            return None
        kind, name = entry.split(":", 1)
        return kind, name
    if not isinstance(entry, Mapping):
        return None
    kind = entry.get("kind") or entry.get("type")
    name: Any = None
    for key in ("name", "id", "target"):
        if key in entry and entry[key] is not None:
            name = entry[key]
            break
    if isinstance(kind, str) and isinstance(name, str):
        return kind, name
    return None


def _shared_resource_entries(shared: Any) -> List[Any]:
    """Flatten list entries and kind-to-name maps, keeping object entries intact."""
    if isinstance(shared, Mapping):
        entries: List[Any] = []
        for kind, value in shared.items():
            items = value if isinstance(value, (list, tuple)) else (value,)
            for item in items:
                if isinstance(kind, str) and isinstance(item, str):
                    entries.append(f"{kind}:{item}")
                else:
                    entries.append(item)
        return entries
    if isinstance(shared, (list, tuple)):
        return list(shared)
    return []


def _generated_paths(spec: Mapping[str, Any]) -> List[str]:
    """Return declared generated outputs, including generated_artifact resources."""
    paths: List[str] = []
    for key in ("generated_files", "generated"):
        raw = spec.get(key)
        if not isinstance(raw, (list, tuple)):
            continue
        for item in raw:
            if isinstance(item, str):
                _append_unique(paths, item)
    for entry in _shared_resource_entries(spec.get("shared_resources")):
        parsed = _resource_kind_name(entry)
        if parsed is None:
            continue
        kind, name = parsed
        if kind.strip().lower() in _GENERATED_RESOURCE_KINDS:
            _append_unique(paths, name)
    return paths


def _git_toplevel(directory: str) -> Optional[str]:
    from workro.scopecheck import _GIT_ENV_STRIP

    real = os.path.realpath(directory)
    if not os.path.isdir(real):
        return None
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_STRIP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", real, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, env=env, check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    top = os.path.realpath(proc.stdout.strip())
    return top if os.path.isdir(top) else None


def _cli_config_dir() -> Optional[str]:
    """Return the config directory workro-run would pass to local-exec.

    ``prepare_dependency_batch`` receives only the repo key. argparse keeps the
    last ``--config-dir`` (before ``--``) and ignores ``WORKRO_CONFIG_DIR`` when
    that flag is present. The returned path is expanded and realpathed the same
    way ``bin/workro-run`` resolves ``a.config_dir``. Spec locations are not a checkout.
    """
    argv = sys.argv
    if not argv or os.path.basename(argv[0]) != "workro-run":
        return None
    chosen: Optional[str] = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg == "--config-dir" and index + 1 < len(argv):
            chosen = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--config-dir="):
            chosen = arg.split("=", 1)[1]
        index += 1
    if chosen is None:
        return None
    from workro.policy import resolve_config_dir

    resolved = os.fspath(resolve_config_dir(chosen))
    try:
        return os.path.realpath(resolved)
    except OSError:
        return resolved


def _checkout_from_config(repo: str, config_dir: Optional[str]) -> Optional[str]:
    """Return the local-exec checkout configured for a workro-run --repo key."""
    try:
        from workro.exec_local_config import load_local_exec_config
        from workro.exec_local_model import ExecLocalError

        cfg = load_local_exec_config(config_dir=config_dir)
    except (ExecLocalError, OSError):
        return None
    raw = cfg.repos.get(repo.strip())
    if not isinstance(raw, str) or not raw.strip() or not os.path.isdir(raw):
        return None
    real = os.path.realpath(raw)
    return _git_toplevel(real) or real


def _batch_checkout(repo: str, _spec_paths: Sequence[str]) -> Optional[str]:
    """Resolve the checkout workro-run uses for ``--repo``.

    The local-exec checkout wins. A current-directory path that matches the repo
    key must not replace it. A directory argument is used only when local-exec
    has no checkout for that string, so direct callers can still pass a repo path.
    ``--config-dir`` on workro-run is the last flag; otherwise the directory is
    ``WORKRO_CONFIG_DIR``. Spec file locations are ignored.
    """
    if not isinstance(repo, str) or not repo.strip():
        return None
    configured = _checkout_from_config(repo, _cli_config_dir())
    if configured is not None:
        return configured
    if os.path.isdir(repo):
        real = os.path.realpath(repo)
        return _git_toplevel(real) or real
    return None


def _is_within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _existing_ancestor(path: str) -> str:
    current = path
    while current:
        if os.path.lexists(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return ""
        current = parent
    return ""


def _path_outside_repo(raw: str, root: str) -> bool:
    from workro.scopecheck import _normalize_path

    root_real = os.path.realpath(root)
    norm = _normalize_path(raw, root_real)
    if norm is None:
        return True
    full = os.path.join(root_real, *norm.split("/"))
    probe = full if os.path.lexists(full) else _existing_ancestor(full)
    if not probe:
        return False
    real = os.path.realpath(probe)
    return not _is_within(real, root_real)


def _verify_missing(spec: Mapping[str, Any]) -> bool:
    verify = spec.get("verify")
    if not isinstance(verify, list) or not verify:
        return True
    return any(type(item) is not str or not item.strip() for item in verify)


def _companion_paths(allowed: Sequence[str], root: str) -> List[str]:
    real = os.path.realpath(root)
    if _git_toplevel(real) != real:
        return []
    from workro.scopecheck import check_scope

    try:
        result = check_scope("", list(allowed), real)
    except (OSError, ValueError):
        return []
    found: List[str] = []
    for paths in result.get("companion_tests", {}).values():
        for path in paths:
            if isinstance(path, str):
                _append_unique(found, path)
    return found


def _node_safety(
    node: str, spec: Mapping[str, Any], root: Optional[str],
) -> Tuple[List[str], List[str]]:
    """Return pitfall reasons and extra overlap paths for one dependency-batch node."""
    reasons: List[str] = []
    extras = _generated_paths(spec)
    allowed = spec.get("allowed_files")
    if isinstance(allowed, list) and len(allowed) == 0:
        reasons.append(f"pitfall: {node}: empty allowed_files")
    if root is None:
        return reasons, extras
    if _verify_missing(spec):
        reasons.append(f"pitfall: {node}: missing verify command")
    if not isinstance(allowed, list):
        return reasons, extras
    for raw in allowed:
        if isinstance(raw, str) and raw.strip() and _path_outside_repo(raw, root):
            reasons.append(f"pitfall: {node}: allowed file {raw.strip()!r} is outside the repo")
    companions = _companion_paths([item for item in allowed if isinstance(item, str)], root)
    for path in companions:
        reasons.append(f"pitfall: {node}: companion test {path!r} is not listed in allowed_files")
        _append_unique(extras, path)
    return reasons, extras


def _raise_joined(reasons: List[str]) -> None:
    if reasons:
        raise ValueError("\n".join(reasons))


def _index_batch_entries(
    specs: Sequence[Tuple[int, str, Any]],
    parse_placement: Any,
) -> Dict[str, Tuple[int, str, Mapping[str, Any]]]:
    entries: Dict[str, Tuple[int, str, Mapping[str, Any]]] = {}
    for idx, path, spec in specs:
        if not isinstance(spec, dict) or any(not isinstance(spec.get(key), str) or not spec[key].strip() for key in ("id", "task_file", "title")):
            raise ValueError(f"{path}: expected non-empty id, task_file and title")
        if "placement_constraint" in spec and parse_placement(spec["placement_constraint"])[0] is not None:
            raise ValueError(f"{path}: invalid placement_constraint {spec['placement_constraint']!r}")
        if "allowed_files" not in spec:
            raise ValueError(f"{path}: missing required field 'allowed_files'")
        entries[spec["id"].strip()] = (idx, path, spec)
    return entries


def _collect_batch_reasons(
    entries: Mapping[str, Tuple[int, str, Mapping[str, Any]]],
    specs: Sequence[Tuple[int, str, Any]],
    repo: str,
) -> Tuple[List[str], Dict[str, Tuple[str, ...]]]:
    """Gather pitfall and incomparable-overlap reasons. A broken graph still raises."""
    checkout = _batch_checkout(repo, [path for _idx, path, _spec in specs])
    reasons: List[str] = []
    extras: Dict[str, List[str]] = {}
    for node, (_idx, _path, spec) in entries.items():
        node_reasons, node_extras = _node_safety(node, spec, checkout)
        reasons.extend(node_reasons)
        extras[node] = node_extras
    docs = [spec for _, _, spec in specs]
    try:
        deps = dependency_graph(docs)
    except ValueError as exc:
        reasons.append(str(exc))
        raise ValueError("\n".join(reasons)) from exc
    try:
        conflicts = check_parallel(docs, plan=True)
    except ValueError as exc:
        reasons.append(str(exc))
        raise ValueError("\n".join(reasons)) from exc
    if conflicts:
        reasons.append(f"batch conflict: {json.dumps(conflicts)}")
    try:
        _reject_unordered_overlaps(entries, deps, repo, extras)
    except ValueError as exc:
        reasons.append(str(exc))
    return reasons, deps


def prepare_dependency_batch(
    paths: Sequence[str],
    repo: str,
    validate_wave: Any,
    parse_placement: Any,
) -> Optional[Tuple[Dict[str, Tuple[int, str, Mapping[str, Any]]], Dict[str, Tuple[str, ...]]]]:
    """Return ``(entries, deps)`` when any spec declares ``depends_on``, else None.

    Cycles, missing dependencies, pitfall-checklist failures, and overlaps between
    tasks that are not ordered by a transitive dependency raise ``ValueError``
    before launch. Overlap counts allowed files, companion tests, and generated
    files. Unreadable JSON returns None so the flat loader can emit its usual
    per-file diagnostic.
    """
    try:
        specs = [(idx, path, json.loads(Path(path).read_text(encoding="utf-8"))) for idx, path in enumerate(paths, 1)]
    except (OSError, ValueError):
        return None
    if not any(isinstance(spec, dict) and "depends_on" in spec for _, _, spec in specs):
        return None
    entries = _index_batch_entries(specs, parse_placement)
    reasons, deps = _collect_batch_reasons(entries, specs, repo)
    _raise_joined(reasons)
    docs = [spec for _, _, spec in specs]
    for wave in group_waves(docs):
        validate_wave([(idx, path, {**spec, "hard_deps": []}) for idx, path, spec in (entries[node] for node in wave)], repo)
    return entries, deps


def _drive_submit_ready(
    sorter: Any,
    ready: deque[str],
    active: Dict[Any, str],
    failed: Dict[str, str],
    deps: Mapping[str, Sequence[str]],
    pool: Any,
    worker: Any,
    entries: Mapping[str, Any],
    events: Mapping[str, Mapping[str, Any]],
    history: Any,
    batch: str,
    cap: int,
) -> None:
    """Submit ready nodes up to ``cap``, and skip nodes whose upstream already failed."""
    ready.extend(sorter.get_ready())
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


def drive_dependency_batch(pool: Any, worker: Any, entries: Mapping[str, Any], deps: Mapping[str, Sequence[str]], cap: int, history: Any, batch: str) -> bool:
    """Launch ready specs up to ``cap`` and backfill every newly ready node when one finishes."""
    sorter = graphlib.TopologicalSorter(deps)
    sorter.prepare()
    events = {node: {"type": "supervisor_message", "graph": batch, "feature": node, "sample_ref": f"{batch}-{entry[0]}"} for node, entry in entries.items()}
    history.append_many([{**event, "status": "planned", "reason": f"depends_on={json.dumps(deps[node])}"} for node, event in events.items()])
    ready: deque[str] = deque()
    active: Dict[Any, str] = {}
    failed: Dict[str, str] = {}
    while sorter.is_active():
        _drive_submit_ready(sorter, ready, active, failed, deps, pool, worker, entries, events, history, batch, cap)
        if not active:
            continue
        done, _pending = wait(set(active), return_when=FIRST_COMPLETED)
        for future in done:
            node = active.pop(future)
            ok = future.result()
            history.append({**events[node], "status": "succeeded" if ok else "failed"})
            if not ok:
                failed[node] = node
            sorter.done(node)
            _drive_submit_ready(sorter, ready, active, failed, deps, pool, worker, entries, events, history, batch, cap)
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
