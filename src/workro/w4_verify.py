"""Offline verifier for Wave 4 preregistered 10-task DAG manifests and acceptance runs."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from workro import plan_check, scopecheck
from workro.accept_core import PASSING_VERDICTS, _canonical_sha256, _clean_git_env
from workro.accept_fs import _read_regular_bytes_nofollow
from workro.accept_policy import read_bound_review
from workro.export import _parse_timestamp
from workro.scheduler import is_unconfirmed_writer_receipt

SCHEMA_VERSION = "w4-manifest-v1"
EXPECTED_TASK_COUNT = 10
MIN_FIRST_PASS_APPROVALS = 7
MIN_NON_REMOTE_A_IMPLEMENTATIONS = 5
MIN_DISTINCT_NON_REMOTE_A_PLANES = 2
PEAK_INFLIGHT_MIN = 4
PEAK_INFLIGHT_MAX = 6
MAX_IDLE_SLOT_RATIO = 0.10
MAX_CI_DURATION_S = 300.0
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ARG_ERROR = 2

VALID_EDGE_KINDS = frozenset({"interface", "file", "resource"})
NON_REMOTE_A_PLANES = frozenset({"vm", "claude_cloud", "agy_cloud", "local"})
CANONICAL_PLANES = frozenset({"remote_a", "vm", "claude_cloud", "agy_cloud", "local"})
LIFECYCLE_STAGES = ("intake", "write", "review", "pr", "ci", "merge", "deployed")

_PASSING_CI_STATUSES = frozenset({"passed", "pass", "success", "succeeded", "completed", "ok"})
_PASSING_DEPLOY_STATUSES = frozenset({"deployed", "succeeded", "success", "ok", "completed"})
_GIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
# route.py records a fresh direct-key lane whose reading state is exhausted as
# "capacity_exhausted" (capacity_ + state). Substrings such as "exhausted" do not count.
_EXHAUSTED_QUOTA_REASONS = frozenset({
    "zero_quota", "quota_exhausted", "key_allows_only_exhausted", "capacity_exhausted",
})


@dataclass(frozen=True)
class _WorkerInterval:
    task_id: str
    node_type: str
    plane: str
    t_submit: float
    t_receipt: float


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_nonneg(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _clean_str(value: Any) -> Optional[str]:
    if type(value) is str and value.strip():
        return value.strip()
    return None


def _parse_ts_seconds(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if _is_finite_nonneg(value) and value > 0 else None
    dt = _parse_timestamp(value)
    if dt is None:
        return None
    epoch = dt.timestamp()
    return float(epoch) if math.isfinite(epoch) and epoch > 0 else None


def _canonical_plane(raw: Any) -> Optional[str]:
    text = _clean_str(raw)
    if text is None:
        return None
    low = text.lower()
    if low == "remote" or low.startswith(("remote-", "remote_")):
        return "remote_a"
    if low == "vm" or low.startswith("vm_") or low.startswith("vm-"):
        return "vm"
    if low in ("claude_cloud", "claude-cloud"):
        return "claude_cloud"
    if low in ("agy_cloud", "agy-cloud"):
        return "agy_cloud"
    if low == "local" or low.startswith("local_") or low.startswith("local-"):
        return "local"
    return None


def _valid_git_sha(value: Any) -> Optional[str]:
    text = _clean_str(value)
    if text is None:
        return None
    low = text.lower()
    if _GIT_SHA_RE.fullmatch(low) and low.strip("0"):
        return low
    return None


def _invariant_result(passed: bool, reason: Optional[str], evidence: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "passed": passed,
        "reason": None if passed else reason,
        "evidence": evidence,
    }


def _load_json_strict(raw_path: Union[str, os.PathLike]) -> Tuple[Any, Optional[str]]:
    resolved = os.path.realpath(os.fspath(raw_path))
    if not os.path.exists(resolved):
        return None, f"file_not_found:{resolved}"
    if not os.path.isfile(resolved):
        return None, f"not_a_regular_file:{resolved}"
    try:
        text = Path(resolved).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable_file:{exc}"
    try:
        doc = json.loads(text, object_pairs_hook=plan_check._no_dup_object_pairs)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid_json:{exc}"
    return doc, None


def _load_json_or_jsonl(raw_path: Union[str, os.PathLike]) -> Tuple[Any, Optional[str]]:
    resolved = os.path.realpath(os.fspath(raw_path))
    if not os.path.exists(resolved):
        return None, f"file_not_found:{resolved}"
    if not os.path.isfile(resolved):
        return None, f"not_a_regular_file:{resolved}"
    try:
        text = Path(resolved).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable_file:{exc}"
    stripped = text.strip()
    if not stripped:
        return [], None
    try:
        return json.loads(stripped, object_pairs_hook=plan_check._no_dup_object_pairs), None
    except (json.JSONDecodeError, ValueError):
        pass
    rows: List[Any] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        item = line.strip()
        if not item:
            continue
        try:
            obj = json.loads(item, object_pairs_hook=plan_check._no_dup_object_pairs)
        except (json.JSONDecodeError, ValueError) as exc:
            return None, f"invalid_jsonl_line_{lineno}:{exc}"
        rows.append(obj)
    return rows, None


def _load_ledger_events(ledger_path: Any) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Dict[str, Any]]:
    if ledger_path is None:
        return None, "missing_ledger", {"detail": "ledger_path is required"}
    if not isinstance(ledger_path, (str, os.PathLike)):
        return None, "invalid_ledger_path", {"detail": "ledger_path must be a file path"}
    raw = os.fspath(ledger_path)
    if not isinstance(raw, str) or not raw.strip():
        return None, "missing_ledger", {"detail": "ledger_path is empty"}
    resolved = os.path.realpath(raw)
    if not os.path.exists(resolved):
        return None, "missing_ledger", {"path": resolved}
    if not os.path.isfile(resolved):
        return None, "unreadable_ledger", {"path": resolved, "detail": "not a regular file"}
    try:
        text = Path(resolved).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, "unreadable_ledger", {"path": resolved, "error": str(exc)}
    events: List[Dict[str, Any]] = []
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line, object_pairs_hook=plan_check._no_dup_object_pairs)
        except (json.JSONDecodeError, ValueError) as exc:
            return None, "malformed_ledger", {"line": lineno, "error": str(exc)}
        if not isinstance(obj, dict):
            return None, "malformed_ledger", {"line": lineno, "error": "ledger line must be a JSON object"}
        events.append(obj)
    if not events:
        return None, "empty_ledger", {"path": resolved}
    return events, None, {"path": resolved, "event_count": len(events)}


def _detect_git_root(start_dir: str) -> Optional[str]:
    top = _git_proof(os.path.realpath(start_dir), "rev-parse", "--show-toplevel")
    return os.path.realpath(top) if top and os.path.isdir(top) else None


def _is_git_repo_root(path: str) -> bool:
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        return False
    detected = _detect_git_root(real)
    return detected == real


def _load_manifest_doc(manifest: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str], Dict[str, Any]]:
    if manifest is None:
        return None, "missing_manifest", {"detail": "manifest is None"}
    if isinstance(manifest, (str, os.PathLike)):
        doc, err = _load_json_strict(manifest)
        if err is not None:
            reason = "missing_manifest" if err.startswith("file_not_found:") else "invalid_manifest"
            return None, reason, {"detail": err}
    elif isinstance(manifest, Mapping):
        doc = dict(manifest)
    else:
        return None, "invalid_manifest", {"detail": "manifest must be a mapping or path"}
    if not isinstance(doc, dict):
        return None, "invalid_manifest", {"detail": "manifest root must be a JSON object"}
    return doc, None, {}


def _validate_manifest_structure(
    doc: Dict[str, Any],
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Dict[str, Any]]:
    if doc.get("schema_version") != SCHEMA_VERSION:
        return None, "invalid_schema_version", {
            "expected": SCHEMA_VERSION,
            "actual": doc.get("schema_version"),
        }
    manifest_id = _clean_str(doc.get("manifest_id"))
    if manifest_id is None:
        return None, "invalid_manifest", {"detail": "manifest_id must be a non-empty string"}

    raw_tasks = doc.get("tasks")
    if not isinstance(raw_tasks, list):
        return None, "invalid_manifest", {"detail": "tasks must be a list"}
    if len(raw_tasks) != EXPECTED_TASK_COUNT:
        return None, "invalid_task_count", {
            "expected": EXPECTED_TASK_COUNT,
            "actual": len(raw_tasks),
        }

    tasks: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for idx, raw_task in enumerate(raw_tasks):
        if not isinstance(raw_task, Mapping):
            return None, "invalid_task", {"index": idx, "detail": "task must be an object"}
        tid = _clean_str(raw_task.get("id"))
        if tid is None or any(ch.isspace() for ch in tid):
            return None, "invalid_task", {"index": idx, "detail": "task id must be a non-empty token without whitespace"}
        if tid in seen_ids:
            return None, "duplicate_task_id", {"task_id": tid}
        seen_ids.add(tid)

        title = _clean_str(raw_task.get("title"))
        if title is None:
            return None, "invalid_task", {"task_id": tid, "detail": "title must be a non-empty string"}

        raw_allowed = raw_task.get("allowed_files")
        if not isinstance(raw_allowed, list) or not raw_allowed or not all(_clean_str(p) for p in raw_allowed):
            return None, "invalid_task", {"task_id": tid, "detail": "allowed_files must be a non-empty list of strings"}

        raw_verify = raw_task.get("verify")
        if not isinstance(raw_verify, list) or not raw_verify or not all(_clean_str(v) for v in raw_verify):
            return None, "invalid_task", {"task_id": tid, "detail": "verify must be a non-empty list of strings"}

        est_lines = raw_task.get("est_lines")
        if not _is_strict_int(est_lines) or est_lines < 1:
            return None, "invalid_task", {"task_id": tid, "detail": "est_lines must be a positive integer"}

        expected_plane = _canonical_plane(raw_task.get("expected_plane"))
        if expected_plane is None or raw_task.get("expected_plane") != expected_plane:
            return None, "invalid_expected_plane", {
                "task_id": tid,
                "expected_plane": raw_task.get("expected_plane"),
                "allowed": sorted(CANONICAL_PLANES),
            }

        if "fallback_planes" in raw_task:
            fb = raw_task["fallback_planes"]
            if not isinstance(fb, list) or any(
                _canonical_plane(p) is None or p != _canonical_plane(p) for p in fb
            ):
                return None, "invalid_task", {
                    "task_id": tid,
                    "detail": "fallback_planes must be a list of canonical planes",
                }

        if "pitfall_check" in raw_task and type(raw_task["pitfall_check"]) is not bool:
            return None, "invalid_task", {"task_id": tid, "detail": "pitfall_check must be a bool"}

        if "pitfall_note" in raw_task and _clean_str(raw_task["pitfall_note"]) is None:
            return None, "invalid_task", {"task_id": tid, "detail": "pitfall_note must be a non-empty string"}

        declarations = {}
        for field in ("reads", "imports", "owned_interfaces", "shared_resources"):
            values = raw_task.get(field, [])
            if not isinstance(values, list) or any(_clean_str(value) is None for value in values):
                return None, "invalid_task", {
                    "task_id": tid,
                    "detail": f"{field} must be a list of non-empty strings",
                }
            declarations[field] = values
        try:
            plan_check.extract_shared_resources(declarations)
        except plan_check.GraphError as exc:
            return None, "invalid_task", {"task_id": tid, "detail": str(exc)}

        raw_deps = raw_task.get("depends_on")
        if not isinstance(raw_deps, list):
            return None, "invalid_dependency_edge", {
                "task_id": tid,
                "detail": "depends_on must be a list of edge objects",
            }
        parsed_edges: List[Dict[str, Any]] = []
        seen_dep_targets: Set[str] = set()
        for eidx, edge in enumerate(raw_deps):
            if not isinstance(edge, Mapping):
                return None, "invalid_dependency_edge", {
                    "task_id": tid,
                    "edge_index": eidx,
                    "detail": "depends_on entry must be an object with id and evidence",
                }
            dep_id = _clean_str(edge.get("id"))
            if dep_id is None:
                return None, "invalid_dependency_edge", {
                    "task_id": tid,
                    "edge_index": eidx,
                    "detail": "edge missing non-empty id",
                }
            if dep_id == tid:
                return None, "dependency_cycle", {
                    "cycles": [[tid, tid]],
                }
            if dep_id in seen_dep_targets:
                return None, "duplicate_dependency_edge", {
                    "task_id": tid,
                    "dep_id": dep_id,
                }
            seen_dep_targets.add(dep_id)
            ev = edge.get("evidence")
            if not isinstance(ev, Mapping):
                return None, "invalid_dependency_edge", {
                    "task_id": tid,
                    "dep_id": dep_id,
                    "detail": "edge missing typed evidence object",
                }
            ev_kind = ev.get("kind")
            ev_ref = _clean_str(ev.get("ref"))
            if (
                not isinstance(ev_kind, str)
                or ev_kind not in VALID_EDGE_KINDS
                or ev_ref is None
                or ev_ref != ev.get("ref")
            ):
                return None, "invalid_dependency_edge", {
                    "task_id": tid,
                    "dep_id": dep_id,
                    "detail": "evidence requires kind in {interface, file, resource} and a non-empty trimmed ref",
                }
            parsed_edges.append({"id": dep_id, "evidence": {"kind": ev_kind, "ref": ev_ref}})

        tasks.append(
            {
                "id": tid,
                "title": title,
                "allowed_files": list(raw_allowed),
                "verify": list(raw_verify),
                "est_lines": est_lines,
                "depends_on": parsed_edges,
                "expected_plane": expected_plane,
                "pitfall_check": bool(raw_task.get("pitfall_check", False)),
                **declarations,
            }
        )

    for task in tasks:
        for edge in task["depends_on"]:
            if edge["id"] not in seen_ids:
                return None, "missing_dependency", {
                    "task_id": task["id"],
                    "missing_dep": edge["id"],
                }

    return tasks, None, {"manifest_id": manifest_id, "task_count": len(tasks)}


def _parse_declared_caps(doc: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str], Dict[str, Any]]:
    raw_caps = doc.get("caps")
    if not isinstance(raw_caps, Mapping):
        return None, "missing_declared_caps", {"detail": "manifest.caps object is required"}
    raw_per_plane = raw_caps.get("per_plane")
    if not isinstance(raw_per_plane, Mapping) or not raw_per_plane:
        return None, "missing_declared_caps", {"detail": "manifest.caps.per_plane must be a non-empty mapping"}
    per_plane: Dict[str, int] = {}
    for raw_key, val in raw_per_plane.items():
        plane = _canonical_plane(raw_key)
        if plane is None or raw_key != plane:
            return None, "invalid_declared_caps", {"invalid_plane": raw_key}
        if not _is_strict_int(val) or val < 1:
            return None, "invalid_declared_caps", {"plane": plane, "cap": val}
        per_plane[plane] = val
    plane_sum = sum(per_plane.values())
    if "max_inflight" in raw_caps and raw_caps["max_inflight"] is not None:
        raw_max = raw_caps["max_inflight"]
        if not _is_strict_int(raw_max) or raw_max < 1:
            return None, "invalid_declared_caps", {"max_inflight": raw_max}
        total_cap = min(raw_max, plane_sum)
    else:
        total_cap = plane_sum
    return {"per_plane": per_plane, "total_cap": total_cap}, None, {}


def _touched_python_modules(allowed: Set[str]) -> List[Tuple[str, str]]:
    """Return sorted (rel_path, module_stem) pairs for touched Python modules under src/."""
    modules: List[Tuple[str, str]] = []
    for rel in sorted(allowed):
        if not (rel.startswith("src/") and rel.endswith(".py")):
            continue
        base = os.path.basename(rel)
        stem = base[:-3]
        if stem == "__init__":
            parent = os.path.basename(os.path.dirname(rel))
            if parent and parent != "src":
                modules.append((rel, parent))
            continue
        modules.append((rel, stem))
    return modules


def _test_matches_module_stem(test_path: str, stem: str) -> bool:
    if not (test_path.startswith("tests/") and test_path.endswith(".py")):
        return False
    base = os.path.basename(test_path)[:-3].lower()
    low_stem = stem.lower()
    return (
        base == f"test_{low_stem}"
        or base.startswith(f"test_{low_stem}_")
        or base == f"{low_stem}_test"
        or base.endswith(f"_{low_stem}_test")
    )


def _check_i1(
    tasks: Sequence[Dict[str, Any]],
    *,
    repo_root: Optional[Union[str, os.PathLike]] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Tuple[str, ...]]]]:
    """I1: Zero incomparable-pair file overlap and companion tests in allowed_files."""
    try:
        cycles = plan_check.find_cycles(tasks)
        if cycles:
            return _invariant_result(False, "dependency_cycle", {"cycles": cycles}), None
        deps = plan_check.dependency_graph(tasks)
        waves = plan_check.group_waves(tasks)
    except ValueError as exc:
        return _invariant_result(False, "invalid_dependency_graph", {"error": str(exc)}), None

    real_repo: Optional[str] = None
    if repo_root is not None:
        candidate = os.path.realpath(os.fspath(repo_root))
        if not _is_git_repo_root(candidate):
            return _invariant_result(
                False,
                "invalid_repo_root",
                {"repo_root": candidate, "detail": "repo_root must be a git repository root"},
            ), deps
        real_repo = candidate
    else:
        real_repo = _detect_git_root(os.getcwd())

    checkout_path = Path(real_repo) if real_repo is not None else None
    allowed_by_node: Dict[str, List[str]] = {}
    for task in tasks:
        tid = task["id"]
        try:
            allowed_by_node[tid] = plan_check._allowed_batch_paths(task["allowed_files"], tid, checkout_path)
        except ValueError as exc:
            return _invariant_result(
                False,
                "invalid_allowed_file",
                {"task_id": tid, "error": str(exc)},
            ), deps

    # Compute transitive ancestors over topological waves.
    ancestors: Dict[str, Set[str]] = {}
    for wave in waves:
        for node in wave:
            preds = set(deps[node])
            for dep in deps[node]:
                preds.update(ancestors[dep])
            ancestors[node] = preds

    task_ids = [task["id"] for task in tasks]
    incomparable_pairs_checked = 0
    overlaps: List[Dict[str, Any]] = []
    for left, right in combinations(task_ids, 2):
        if left in ancestors[right] or right in ancestors[left]:
            continue
        incomparable_pairs_checked += 1
        for pa in allowed_by_node[left]:
            for pb in allowed_by_node[right]:
                if plan_check.paths_conflict(pa, pb):
                    overlaps.append({"tasks": [left, right], "paths": [pa, pb]})

    resources = {task["id"]: plan_check.extract_shared_resources(task) for task in tasks}
    plan_check_err: Optional[str] = None
    try:
        plan_check._reject_unordered_overlaps(deps, waves, allowed_by_node, resources)
    except ValueError as exc:
        plan_check_err = str(exc)

    if overlaps or plan_check_err is not None:
        return _invariant_result(
            False,
            "incomparable_shared_resource_overlap"
            if plan_check_err and "overlapping_shared_resources" in plan_check_err
            else "incomparable_file_overlap",
            {
                "overlaps": overlaps,
                "plan_check_error": plan_check_err,
                "incomparable_pairs_checked": incomparable_pairs_checked,
            },
        ), deps

    # Companion test checks reusing scopecheck and plan_check._checkout_test_imports.
    # Run one repository-wide scopecheck pass over all touched src/workro/*.py files (with no
    # tests/ paths excluded) so every tracked companion test per module is discovered in one scan.
    task_allowed_sets: Dict[str, Set[str]] = {}
    task_workro_modules: Dict[str, List[str]] = {}
    task_touched_modules: Dict[str, List[Tuple[str, str]]] = {}
    all_workro_src_files: Set[str] = set()
    needs_checkout_imports = False

    for task in tasks:
        tid = task["id"]
        allowed_set = scopecheck._allowed_set(task["allowed_files"], real_repo)
        task_allowed_sets[tid] = allowed_set
        task_workro_modules[tid] = scopecheck._allowed_workro_modules(allowed_set)
        touched_modules = _touched_python_modules(allowed_set)
        task_touched_modules[tid] = touched_modules
        for rel in allowed_set:
            if rel.startswith("src/workro/") and rel.endswith(".py"):
                all_workro_src_files.add(rel)
        if any(not rel.startswith("src/workro/") for rel, _ in touched_modules):
            needs_checkout_imports = True
        if any(any(ch in p for ch in "*?[") for p in task["allowed_files"]):
            needs_checkout_imports = True

    tracked_workro_companions: Dict[str, List[str]] = {}
    if real_repo is not None and all_workro_src_files:
        try:
            batch_scope = scopecheck.check_scope("", sorted(all_workro_src_files), real_repo)
        except ValueError as exc:
            return _invariant_result(
                False,
                "scope_check_error",
                {"error": str(exc)},
            ), deps
        tracked_workro_companions = dict(batch_scope.get("companion_tests", {}))

    checkout_test_imports: Dict[str, Set[str]] = (
        plan_check._checkout_test_imports(checkout_path)
        if checkout_path is not None and needs_checkout_imports
        else {}
    )
    missing_companion_tests: Dict[str, List[str]] = {}
    outside_refs: Dict[str, Dict[str, List[str]]] = {}

    for task in tasks:
        tid = task["id"]
        allowed_set = task_allowed_sets[tid]
        allowed_tests = sorted(p for p in allowed_set if p.startswith("tests/") and p.endswith(".py"))
        workro_modules = task_workro_modules[tid]
        touched_modules = task_touched_modules[tid]
        task_missing: Set[str] = set()

        if real_repo is not None:
            for mod_name in workro_modules:
                for test_rel in tracked_workro_companions.get(mod_name, ()):
                    if test_rel not in allowed_set:
                        task_missing.add(test_rel)

            if scopecheck.extract_identifiers(task["title"], allowed_set, repo_root=real_repo):
                try:
                    scope_res = scopecheck.check_scope(task["title"], task["allowed_files"], real_repo)
                except ValueError as exc:
                    return _invariant_result(
                        False,
                        "scope_check_error",
                        {"task_id": tid, "error": str(exc)},
                    ), deps
                for _mod, test_files in scope_res.get("companion_tests", {}).items():
                    task_missing.update(test_files)
                if scope_res.get("outside"):
                    outside_refs[tid] = scope_res["outside"]

            if checkout_test_imports and checkout_path is not None:
                from workro.accept import path_within_owned_files

                touched_paths = {rel for rel, _ in touched_modules}
                existing_sources = {
                    src_rel
                    for src_set in checkout_test_imports.values()
                    for src_rel in src_set
                    if (checkout_path / src_rel).is_file()
                }
                for src_rel in existing_sources:
                    if path_within_owned_files(src_rel, allowed_by_node[tid]):
                        touched_paths.add(src_rel)
                for test_rel, imported_sources in checkout_test_imports.items():
                    if test_rel in allowed_set or path_within_owned_files(test_rel, allowed_by_node[tid]):
                        continue
                    if not imported_sources.isdisjoint(touched_paths):
                        task_missing.add(test_rel)

        # Every touched Python module (including brand-new/synthetic modules) must have
        # at least one companion test declared in allowed_files.
        for mod_path, stem in touched_modules:
            mod_dotted = None
            if mod_path.startswith("src/workro/") and mod_path.endswith(".py"):
                sub = mod_path[len("src/workro/") : -3]
                parts = sub.split("/")
                if parts[-1] == "__init__":
                    parts = parts[:-1]
                mod_dotted = "workro" if not parts else "workro." + ".".join(parts)
            tracked_for_mod = set(tracked_workro_companions.get(mod_dotted or "", ()))
            covered = False
            for test_rel in allowed_tests:
                if _test_matches_module_stem(test_rel, stem):
                    covered = True
                    break
                if test_rel in tracked_for_mod:
                    covered = True
                    break
                if test_rel in checkout_test_imports and mod_path in checkout_test_imports[test_rel]:
                    covered = True
                    break
            if not covered:
                task_missing.add(f"companion_for:{mod_path}")

        # Ensure workro_modules detected by scopecheck are also represented.
        if workro_modules and not allowed_tests:
            for mod_name in workro_modules:
                task_missing.add(f"companion_for:{mod_name}")

        if task_missing:
            missing_companion_tests[tid] = sorted(task_missing)

    if outside_refs:
        return _invariant_result(
            False,
            "scope_outside_reference",
            {"outside": outside_refs, "repo_scope_checked": real_repo is not None},
        ), deps

    if missing_companion_tests:
        return _invariant_result(
            False,
            "missing_companion_tests",
            {
                "missing_companion_tests": missing_companion_tests,
                "repo_scope_checked": real_repo is not None,
            },
        ), deps

    ready_roots = sorted(task["id"] for task in tasks if not task["depends_on"])
    fan_in_tasks = sorted(task["id"] for task in tasks if len(task["depends_on"]) >= 2)
    pitfall_tasks = sorted(task["id"] for task in tasks if task.get("pitfall_check"))
    return _invariant_result(
        True,
        None,
        {
            "task_count": len(tasks),
            "ready_roots": ready_roots,
            "fan_in_tasks": fan_in_tasks,
            "pitfall_tasks": pitfall_tasks,
            "waves": waves,
            "incomparable_pairs_checked": incomparable_pairs_checked,
            "overlaps": [],
            "missing_companion_tests": {},
            "repo_scope_checked": real_repo is not None,
        },
    ), deps


def _load_run_metadata(
    state_dir: Path, task_ids: Sequence[str],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read run-metadata.json beside the physical ledger file.

    The top-level `manifest_node_map` object is `{manifest_task_id: runtime_writer_node_id}`.
    Include exactly one entry per manifest task, with distinct nonempty runtime IDs.
    When batches were appended to one state directory, `manifest_batches` lists
    each batch's run ID and map; the batch maps must partition `manifest_node_map`.
    Review nodes are linked by the ledger's `graph_accepted.writer_node_id`.
    The top-level `ci_run_map` object binds manifest task IDs to their expected CI
    run IDs (nonempty strings or positive integers, matching the CI records' types).
    A binding is required unless the task's final accepted revision is a VM completion.
    """
    raw, error = _read_regular_bytes_nofollow(
        state_dir / "run-metadata.json", anchor_dir=state_dir, max_bytes=1048576,
    )
    if error:
        return None, "missing_or_unreadable_run_metadata"
    try:
        metadata = json.loads(raw, object_pairs_hook=plan_check._no_dup_object_pairs)
    except (ValueError, RecursionError):
        return None, "invalid_run_metadata"
    node_map = metadata.get("manifest_node_map") if isinstance(metadata, dict) else None
    if not isinstance(node_map, dict):
        return None, "missing_manifest_node_map"
    if (
        set(node_map) != set(task_ids)
        or any(not _is_token(node) for node in node_map.values())
        or len(set(node_map.values())) != len(task_ids)
    ):
        return None, "invalid_manifest_node_map"
    if "manifest_batches" in metadata and not _valid_manifest_batches(metadata["manifest_batches"], node_map):
        return None, "conflicting_manifest_batches"
    return metadata, None


def _valid_manifest_batches(batches: Any, node_map: Mapping[str, str]) -> bool:
    """Appended batches partition the manifest node map, one run ID per batch."""
    if not isinstance(batches, list) or not batches:
        return False
    seen_runs: Set[str] = set()
    merged: Dict[str, str] = {}
    for batch in batches:
        if not isinstance(batch, dict) or set(batch) != {"run_id", "manifest_node_map"}:
            return False
        run_id, batch_map = batch["run_id"], batch["manifest_node_map"]
        if not _is_token(run_id) or run_id in seen_runs or not isinstance(batch_map, dict) or not batch_map:
            return False
        seen_runs.add(run_id)
        for task_id, node in batch_map.items():
            if task_id in merged or plan_check.manifest_node_batch(node) != run_id:
                return False
            merged[task_id] = node
    return merged == dict(node_map)


def _is_token(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and all(ch.isprintable() and not ch.isspace() for ch in value)


def _group_task_events(
    events: Sequence[Dict[str, Any]], node_map: Mapping[str, str],
) -> Tuple[Dict[str, List[Dict[str, Any]]], Optional[str]]:
    writers = {node: tid for tid, node in node_map.items()}
    review_writers: Dict[str, str] = {}
    for ev in events:
        if ev.get("type") != "graph_accepted" or "writer_node_id" not in ev:
            continue
        node, writer = ev.get("node"), ev.get("writer_node_id")
        if not _is_token(node) or not _is_token(writer):
            continue
        previous = review_writers.setdefault(node, writer)
        if (previous != writer and (previous in writers or writer in writers)) or node in writers:
            return {}, "conflicting_review_node_binding"

    grouped: Dict[str, List[Dict[str, Any]]] = {tid: [] for tid in node_map}
    planned_reviews: Set[str] = set()
    for ev in events:
        node = ev.get("node")
        if not _is_token(node):
            continue
        writer = review_writers.get(node)
        if writer in writers:
            if ev.get("node_type") not in (None, "review"):
                return {}, "conflicting_review_node_type"
            if ev.get("type") == "graph_accepted" and ev.get("writer_node_id") == writer:
                planned_reviews.add(node)
            elif ev.get("type") in ("submit", "receipt", "accept") and node not in planned_reviews:
                return {}, "review_before_writer_binding"
            grouped[writers[writer]].append({**ev, "node_type": "review"})
        elif node in writers:
            # Merge stays implement/merge/None. A real vm_accept submit and receipt
            # carry node_type vm_accept; that is the writer's own node, not a review.
            allowed = {None, "merge"} if ev.get("type") == "merge" else {None, "implement", "vm_accept"}
            if ev.get("node_type") not in allowed:
                return {}, "conflicting_writer_node_type"
            grouped[writers[node]].append(ev)
    return grouped, None


def _worker_role(ev: Mapping[str, Any]) -> str:
    return "review" if ev.get("node_type") == "review" else "implement"


def _worker_key(ev: Mapping[str, Any]) -> Optional[Tuple[str, str, int, int]]:
    node, attempt, fence = ev.get("node"), ev.get("attempt"), ev.get("fence")
    if _is_token(node) and all(_is_strict_int(n) and n >= 1 for n in (attempt, fence)):
        return node, _worker_role(ev), attempt, fence
    return None


def _is_worker_submit(ev: Mapping[str, Any]) -> bool:
    return (
        ev.get("type") == "submit"
        and ev.get("status") in (None, "submitted")
        and ev.get("state") in (None, "submitted")
    )


def _receipt_matches_submit(ev: Mapping[str, Any], submit: Mapping[str, Any]) -> bool:
    key = _worker_key(submit)
    return (
        key is not None and _worker_key(ev) == key and _valid_submit_reference(submit)
        and ev.get("sample_ref") == submit.get("sample_ref")
    )


def _valid_submit_reference(submit: Mapping[str, Any]) -> bool:
    ref = submit.get("sample_ref")
    # The synchronous local audit emits submit and receipt together without a dispatch ID.
    return _is_token(ref) or (
        ref is None and _worker_role(submit) == "review" and submit.get("placement") == "local_audit"
    )


def _is_review_rejection(ev: Mapping[str, Any]) -> bool:
    return ev.get("type") == "reject" and (
        _worker_role(ev) == "review" or ev.get("reason") == "review_rework"
    )


@dataclass(frozen=True)
class _Acceptance:
    receipt: Mapping[str, Any]
    accept: Mapping[str, Any]
    accepted_at: float
    review_time: float
    first_pass: bool
    vm_accept: bool = False


def _is_completed_vm_accept(submit: Mapping[str, Any], receipt: Mapping[str, Any]) -> bool:
    """A real vm_accept closes on its own completed receipt: no review, PR, or merge."""
    exit_code = receipt.get("exit_code")
    return (
        submit.get("node_type") == "vm_accept"
        and receipt.get("node_type") == "vm_accept"
        and receipt.get("status") == "completed"
        and _is_strict_int(exit_code) and exit_code == 0
        and _canonical_plane(submit.get("placement")) == "vm"
        and _canonical_plane(receipt.get("placement")) == "vm"
    )


def _verified_acceptance(events: Sequence[Mapping[str, Any]], state_dir: Path) -> Optional[_Acceptance]:
    """Replay writer revisions and the review workers bound to each revision."""
    writer_submit: Optional[Mapping[str, Any]] = None
    writer_receipt: Optional[Mapping[str, Any]] = None
    accepted: Optional[_Acceptance] = None
    review_submits: Dict[str, Mapping[str, Any]] = {}
    review_receipts: Dict[str, Mapping[str, Any]] = {}
    review_accepts: Dict[str, Mapping[str, Any]] = {}
    prior_rejection = False
    for ev in events:
        kind, node = ev.get("type"), ev["node"]
        if kind == "reject" and accepted is not None and accepted.vm_accept:
            prior_rejection |= _is_review_rejection(ev)
            writer_submit, writer_receipt, accepted = None, None, None
            continue
        if _worker_role(ev) == "implement":
            if _is_worker_submit(ev):
                writer_submit, writer_receipt, accepted = ev, None, None
                review_submits.clear()
                review_receipts.clear()
                review_accepts.clear()
            elif kind == "receipt" and writer_submit and _receipt_matches_submit(ev, writer_submit):
                if ev.get("status") == "completed" and _is_terminal_worker_receipt(ev, writer_submit):
                    writer_receipt = ev
                    accepted = None
                    if _is_completed_vm_accept(writer_submit, ev):
                        closed = _parse_ts_seconds(ev.get("timestamp"))
                        if closed is not None:
                            accepted = _Acceptance(
                                ev, ev, closed, closed,
                                writer_submit.get("attempt") == 1 and not prior_rejection,
                                vm_accept=True,
                            )
            elif kind == "reject" and writer_submit and _worker_key(ev) == _worker_key(writer_submit):
                prior_rejection |= _is_review_rejection(ev)
                writer_receipt, accepted = None, None
                if writer_submit.get("node_type") == "vm_accept":
                    writer_submit = None
            elif kind == "accept" and writer_receipt:
                accepted = _accept_reviewed_revision(
                    ev, writer_receipt, review_submits, review_receipts, review_accepts,
                    state_dir, prior_rejection, writer_submit.get("risk"),
                )
        elif writer_receipt is not None:
            if _is_worker_submit(ev):
                review_submits[node] = ev
                review_receipts.pop(node, None)
                review_accepts.pop(node, None)
            elif node in review_submits:
                submit = review_submits[node]
                if kind == "receipt" and _receipt_matches_submit(ev, submit):
                    if ev.get("status") == "completed" and _is_terminal_worker_receipt(ev, submit):
                        review_receipts[node] = ev
                elif _worker_key(submit) is not None and _worker_key(ev) == _worker_key(submit):
                    if kind == "accept" and node in review_receipts:
                        review_accepts[node] = ev
                    elif kind == "reject":
                        prior_rejection = True
                        review_receipts.pop(node, None)
                        review_accepts.pop(node, None)
                        accepted = None
    return accepted


def _accept_reviewed_revision(
    accept: Mapping[str, Any], writer: Mapping[str, Any],
    submits: Mapping[str, Mapping[str, Any]], receipts: Mapping[str, Mapping[str, Any]],
    accepts: Mapping[str, Mapping[str, Any]], state_dir: Path, prior_rejection: bool, writer_risk: Any,
) -> Optional[_Acceptance]:
    repo = accept.get("repo")
    base, tip = _valid_git_sha(accept.get("commit")), _valid_git_sha(accept.get("sha"))
    diff = accept.get("diff_sha256")
    written, accepted_at = (_parse_ts_seconds(ev.get("timestamp")) for ev in (writer, accept))
    if (
        accept.get("status") != "accepted" or _worker_key(accept) != _worker_key(writer)
        or not _is_token(repo) or writer.get("repo") != repo
        or not base or not tip or tip != _valid_git_sha(writer.get("commit"))
        or not isinstance(diff, str) or re.fullmatch(r"[0-9a-f]{64}", diff) is None
        or written is None or accepted_at is None
    ):
        return None

    review_times: Dict[str, float] = {}
    writer_plane = _canonical_plane(writer.get("placement"))
    remote = writer_plane not in (None, "local") and accept.get("reason") == "remote_accept_ok"
    for node, receipt in receipts.items():
        submit = submits[node]
        started, finished = (_parse_ts_seconds(ev.get("timestamp")) for ev in (submit, receipt))
        if started is None or finished is None or not written <= started < finished <= accepted_at:
            continue
        if (submit.get("repo"), _valid_git_sha(submit.get("sha")), _valid_git_sha(submit.get("commit"))) != (repo, base, tip):
            continue
        verdict, _, error, _ = read_bound_review(str(state_dir), receipt.get("report_path"), (repo, base, tip))
        if (
            error or verdict["diff_sha256"] != diff or verdict["verdict"].lower() not in PASSING_VERDICTS
            or receipt.get("reason") == "review_no_go"
            or receipt.get("review_verdict") not in (None, "approve")
        ):
            continue
        review_accept = accepts.get(node)
        if review_accept is not None:
            review_time = _parse_ts_seconds(review_accept.get("timestamp"))
            if (
                review_accept.get("status") != "accepted" or review_time is None
                or review_accept.get("sample_ref") != f"verdict:{_canonical_sha256(verdict)}"
                or not finished <= review_time <= accepted_at
                or (review_accept.get("repo"), _valid_git_sha(review_accept.get("commit")),
                    _valid_git_sha(review_accept.get("sha")), review_accept.get("diff_sha256")) != (repo, base, tip, diff)
            ):
                continue
        elif remote:
            review_time = finished
        else:
            continue
        review_times[node] = review_time

    required = accept.get("review_nodes", list(review_times))
    if not isinstance(required, list) or not required or any(not _is_token(node) or node not in review_times for node in required):
        return None
    high_risk = "high" in (writer_risk, writer.get("risk"), accept.get("risk"))
    if len(required) != len(set(required)) or (high_risk and len(required) < 2):
        return None
    first_pass = (
        writer["attempt"] == 1 and not prior_rejection
        and all(submits[node]["attempt"] == 1 for node in required)
    )
    return _Acceptance(writer, accept, accepted_at, max(review_times[node] for node in required), first_pass)


def _check_i2(task_ids: Sequence[str], accepted: Mapping[str, _Acceptance]) -> Dict[str, Any]:
    """I2: At least 7 of 10 tasks approved on first review pass."""
    first_pass = [tid for tid in task_ids if tid in accepted and accepted[tid].first_pass]
    missing = [tid for tid in task_ids if tid not in accepted]
    evidence = {
        "first_pass_approved_count": len(first_pass),
        "required_min": MIN_FIRST_PASS_APPROVALS,
        "total_tasks": len(task_ids),
        "first_pass_tasks": first_pass,
        "rework_or_rejected_tasks": [tid for tid in accepted if not accepted[tid].first_pass],
        "missing_review_tasks": missing,
    }
    if missing:
        return _invariant_result(False, "missing_review_evidence", evidence)
    if len(first_pass) < MIN_FIRST_PASS_APPROVALS:
        return _invariant_result(False, "insufficient_first_pass_approvals", evidence)
    return _invariant_result(True, None, evidence)


def _check_i3(
    task_ids: Sequence[str],
    accepted_receipts: Mapping[str, Optional[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """I3: At least 5 of 10 accepted implementations from planes other than remote_a."""
    missing_receipts: List[str] = []
    missing_planes: List[str] = []
    task_planes: Dict[str, str] = {}
    plane_counts: Dict[str, int] = {}

    for tid in task_ids:
        rec = accepted_receipts.get(tid)
        if rec is None:
            missing_receipts.append(tid)
            continue
        plane = _canonical_plane(rec.get("placement"))
        if plane is None:
            missing_planes.append(tid)
            continue
        task_planes[tid] = plane
        plane_counts[plane] = plane_counts.get(plane, 0) + 1

    non_remote_a_tasks = [tid for tid in task_ids if task_planes.get(tid) in NON_REMOTE_A_PLANES]
    distinct_non_remote_a = sorted({task_planes[tid] for tid in non_remote_a_tasks})

    evidence = {
        "task_planes": task_planes,
        "plane_counts": plane_counts,
        "non_remote_a_count": len(non_remote_a_tasks),
        "non_remote_a_tasks": non_remote_a_tasks,
        "distinct_non_remote_a_planes": distinct_non_remote_a,
        "required_min_tasks": MIN_NON_REMOTE_A_IMPLEMENTATIONS,
        "required_min_distinct_planes": MIN_DISTINCT_NON_REMOTE_A_PLANES,
        "missing_receipt_tasks": missing_receipts,
        "missing_plane_tasks": missing_planes,
    }
    if missing_receipts:
        return _invariant_result(False, "missing_implementation_receipt", evidence)
    if missing_planes:
        return _invariant_result(False, "missing_receipt_plane", evidence)
    if len(non_remote_a_tasks) < MIN_NON_REMOTE_A_IMPLEMENTATIONS:
        return _invariant_result(False, "insufficient_non_remote_a_implementations", evidence)
    if len(distinct_non_remote_a) < MIN_DISTINCT_NON_REMOTE_A_PLANES:
        return _invariant_result(False, "insufficient_distinct_non_remote_a_planes", evidence)
    return _invariant_result(True, None, evidence)


def _is_terminal_worker_receipt(
    ev: Mapping[str, Any],
    sub_ev: Mapping[str, Any],
    following_events: Sequence[Mapping[str, Any]] = (),
) -> bool:
    """Return True only when ev is a verified terminal receipt closing sub_ev."""
    if ev.get("type") != "receipt":
        return False
    state = ev.get("state")
    status = ev.get("status")
    if state in ("before_submit_point", "retryable_failed", "writer_unconfirmed"):
        return False
    if status in ("before_submit_point", "submit_not_started", "backpressure"):
        return False
    ec = ev.get("exit_code")
    if status == "completed" and state in (None, "completed"):
        return ec is None or (_is_strict_int(ec) and ec == 0)
    if is_unconfirmed_writer_receipt(ev, sub_ev, following_events=following_events):
        return False
    if status == "needs_human" and state in (None, "needs_human"):
        return True
    if status == "failed" and state in (None, "failed"):
        return ec is None or (_is_strict_int(ec) and ec != 0)
    return False


def _extract_verified_worker_intervals(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Tuple[Optional[List[_WorkerInterval]], Optional[str], Dict[str, Any]]:
    """Pair worker submit and terminal receipt events into verified intervals."""
    intervals: List[_WorkerInterval] = []
    # Non-null dispatch IDs must be unique across all tasks, not just within one,
    # so a replayed dispatch cannot inflate verified in-flight concurrency.
    seen_dispatches: Set[str] = set()
    for tid in task_ids:
        pending: Dict[Tuple[str, str, int, int], Tuple[Mapping[str, Any], float, str]] = {}
        evs = events_by_task.get(tid, ())
        for ev_idx, ev in enumerate(evs):
            etype = ev.get("type")
            key = _worker_key(ev)
            if _is_worker_submit(ev):
                ref = ev.get("sample_ref")
                if key is None or key in pending or not _valid_submit_reference(ev) or ref in seen_dispatches:
                    return None, "invalid_worker_submit_binding", {"task_id": tid, "node": ev["node"]}
                t_sub = _parse_ts_seconds(ev.get("timestamp"))
                if t_sub is None:
                    return None, "missing_worker_timestamp", {"task_id": tid, "event_type": "submit"}
                plane = _canonical_plane(ev.get("placement"))
                if plane is None:
                    return None, "missing_worker_plane", {"task_id": tid, "event_type": "submit"}
                pending[key] = ev, t_sub, plane
                if ref is not None:
                    seen_dispatches.add(ref)
            elif etype == "unknown_submitted":
                return None, "unverified_inflight_worker", {"task_id": tid, "detail": "unknown_submitted event present"}
            elif etype == "receipt":
                match = pending.get(key)
                if match is None or not _receipt_matches_submit(ev, match[0]):
                    if _is_terminal_worker_receipt(ev, match[0] if match else {}, evs[ev_idx + 1 :]):
                        return None, "orphan_worker_receipt", {"task_id": tid, "node": ev["node"]}
                    continue
                submit, t_sub, plane = match
                if not _is_terminal_worker_receipt(ev, submit, evs[ev_idx + 1 :]):
                    continue
                del pending[key]
                t_rec = _parse_ts_seconds(ev.get("timestamp"))
                if t_rec is None or t_rec <= t_sub:
                    return None, "invalid_worker_interval", {
                        "task_id": tid, "node": ev["node"], "t_submit": t_sub, "t_receipt": t_rec,
                    }
                if "placement" in ev and _canonical_plane(ev["placement"]) != plane:
                    return None, "worker_plane_mismatch", {"task_id": tid, "node": ev["node"]}
                intervals.append(_WorkerInterval(tid, key[1], plane, t_sub, t_rec))
        if pending:
            return None, "unverified_inflight_worker", {
                "task_id": tid,
                "unclosed_submits": [
                    {"node": node, "attempt": attempt, "t_submit": ts}
                    for (node, _, attempt, _), (_, ts, _) in pending.items()
                ],
            }
    return intervals, None, {}


def _check_i4(
    doc: Dict[str, Any],
    task_ids: Sequence[str],
    deps: Mapping[str, Sequence[str]],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
    accepted: Mapping[str, _Acceptance],
) -> Dict[str, Any]:
    """I4: Peak 4..6 verified in-flight workers across planes & idle eligible slot-seconds < 10%."""
    caps, cap_err, cap_detail = _parse_declared_caps(doc)
    if cap_err is not None or caps is None:
        return _invariant_result(False, cap_err or "missing_declared_caps", cap_detail)

    intervals, iv_err, iv_detail = _extract_verified_worker_intervals(task_ids, events_by_task)
    if iv_err is not None or intervals is None:
        return _invariant_result(False, iv_err or "missing_worker_intervals", iv_detail)

    impl_by_task: Dict[str, List[_WorkerInterval]] = {tid: [] for tid in task_ids}
    all_by_task: Dict[str, List[_WorkerInterval]] = {tid: [] for tid in task_ids}
    for iv in intervals:
        all_by_task[iv.task_id].append(iv)
        if iv.node_type == "implement":
            impl_by_task[iv.task_id].append(iv)

    missing_impl_tasks = [tid for tid in task_ids if not impl_by_task[tid]]
    if missing_impl_tasks:
        return _invariant_result(
            False,
            "missing_worker_intervals",
            {"missing_tasks": missing_impl_tasks},
        )

    for tid in task_ids:
        impl_by_task[tid].sort(key=lambda w: w.t_submit)

    t_start = min(impl_by_task[tid][0].t_submit for tid in task_ids)
    completed_at: Dict[str, float] = {}
    for tid in task_ids:
        completion = [iv.t_receipt for iv in all_by_task[tid]]
        completion.extend(
            ts for ev in events_by_task[tid]
            if ev.get("type") == "merge" and ev.get("status") == "merged"
            for ts in (_parse_ts_seconds(ev.get("timestamp")),) if ts is not None
        )
        if tid in accepted:
            completion.append(accepted[tid].accepted_at)
        completed_at[tid] = max(completion)

    waiting_intervals: List[Tuple[float, float]] = []
    dependency_violations: List[Dict[str, Any]] = []
    for tid in task_ids:
        first_submit = impl_by_task[tid][0].t_submit
        task_deps = deps.get(tid, ())
        ready_at = max((completed_at[dep] for dep in task_deps), default=t_start)
        for dep in task_deps:
            if first_submit < completed_at[dep]:
                dependency_violations.append({
                    "task_id": tid, "dependency": dep,
                    "first_submit": first_submit, "dependency_completed": completed_at[dep],
                })
        if first_submit > ready_at:
            waiting_intervals.append((ready_at, first_submit))

        # Rework wait intervals between reject and subsequent implement submit.
        impl_runs = impl_by_task[tid]
        if len(impl_runs) > 1:
            reject_times = sorted(
                ts
                for ev in events_by_task.get(tid, ())
                if _is_review_rejection(ev)
                for ts in (_parse_ts_seconds(ev.get("timestamp")),)
                if ts is not None
            )
            for prev_w, next_w in zip(impl_runs, impl_runs[1:]):
                rework_ready = next(
                    (rt for rt in reject_times if prev_w.t_receipt <= rt <= next_w.t_submit),
                    prev_w.t_receipt,
                )
                if next_w.t_submit > rework_ready:
                    waiting_intervals.append((rework_ready, next_w.t_submit))

    boundaries_set: Set[float] = set()
    for iv in intervals:
        boundaries_set.add(iv.t_submit)
        boundaries_set.add(iv.t_receipt)
    for ws, we in waiting_intervals:
        boundaries_set.add(ws)
        boundaries_set.add(we)
    boundaries = sorted(boundaries_set)

    total_cap = caps["total_cap"]
    peak_inflight = 0
    peak_planes: Set[str] = set()
    per_plane_peaks: Dict[str, int] = {}
    idle_eligible_slot_s = 0.0
    eligible_slot_s = 0.0
    active_slot_s = 0.0

    for a, b in zip(boundaries, boundaries[1:]):
        dt = b - a
        if dt <= 0:
            continue
        active_ws = [iv for iv in intervals if iv.t_submit <= a and b <= iv.t_receipt]
        active = len(active_ws)
        counts: Dict[str, int] = {}
        for iv in active_ws:
            counts[iv.plane] = counts.get(iv.plane, 0) + 1
            per_plane_peaks[iv.plane] = max(per_plane_peaks.get(iv.plane, 0), counts[iv.plane])
        planes_now = set(counts)
        if active > peak_inflight:
            peak_inflight = active
            peak_planes = set(planes_now)
        elif active == peak_inflight and len(planes_now) > len(peak_planes):
            peak_planes = set(planes_now)

        waiting = sum(1 for ws, we in waiting_intervals if ws <= a and b <= we)
        demand = active + waiting
        if demand > 0:
            eligible = min(total_cap, demand)
            free_slots = max(0, total_cap - active)
            idle_eligible = min(waiting, free_slots)
            idle_eligible_slot_s += idle_eligible * dt
            eligible_slot_s += eligible * dt
            active_slot_s += active * dt

    idle_ratio = (idle_eligible_slot_s / eligible_slot_s) if eligible_slot_s > 0 else 1.0
    evidence = {
        "total_cap": total_cap,
        "per_plane_caps": caps["per_plane"],
        "per_plane_peaks": per_plane_peaks,
        "dependency_order_violations": dependency_violations,
        "verified_worker_intervals": len(intervals),
        "peak_inflight": peak_inflight,
        "peak_required_range": [PEAK_INFLIGHT_MIN, PEAK_INFLIGHT_MAX],
        "peak_distinct_planes": sorted(peak_planes),
        "active_slot_seconds": round(active_slot_s, 6),
        "idle_eligible_slot_seconds": round(idle_eligible_slot_s, 6),
        "eligible_slot_seconds": round(eligible_slot_s, 6),
        "idle_eligible_ratio": round(idle_ratio, 6),
        "max_idle_eligible_ratio": MAX_IDLE_SLOT_RATIO,
    }
    if eligible_slot_s <= 0:
        return _invariant_result(False, "no_runnable_demand_window", evidence)
    if peak_inflight < PEAK_INFLIGHT_MIN:
        return _invariant_result(False, "peak_inflight_below_min", evidence)
    if peak_inflight > PEAK_INFLIGHT_MAX:
        return _invariant_result(False, "peak_inflight_above_max", evidence)
    if peak_inflight > total_cap:
        return _invariant_result(False, "peak_exceeds_declared_cap", evidence)
    if any(peak > caps["per_plane"].get(plane, 0) for plane, peak in per_plane_peaks.items()):
        return _invariant_result(False, "peak_exceeds_declared_plane_cap", evidence)
    if dependency_violations:
        return _invariant_result(False, "dependency_started_before_parent_completion", evidence)
    if len(peak_planes) < 2:
        return _invariant_result(False, "peak_not_across_planes", evidence)
    if idle_ratio >= MAX_IDLE_SLOT_RATIO:
        return _invariant_result(False, "excessive_idle_slot_seconds", evidence)
    return _invariant_result(True, None, evidence)


def _is_quota_reason(reason: Any) -> bool:
    return isinstance(reason, str) and reason in _EXHAUSTED_QUOTA_REASONS


def _is_presubmit_quota_failure(ev: Mapping[str, Any]) -> bool:
    reason = ev.get("reason")
    if isinstance(reason, str) and ev.get("type") == "receipt":
        reason = reason.removeprefix("before_submit_point:")
    # readings_state alone is not proof: local capacity can also report "exhausted".
    return _is_quota_reason(reason)


def _next_same_node_submit(
    ev: Mapping[str, Any],
    following_events: Sequence[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    """Find the next submit on the same node without crossing an attempt or fence."""
    key = _worker_key(ev)
    ev_ts = _parse_ts_seconds(ev.get("timestamp"))
    if key is None or ev_ts is None:
        return None
    for idx, later in enumerate(following_events):
        if later.get("node") != ev.get("node"):
            continue
        if ev.get("type") == "route" and later.get("type") == "route":
            return None
        if later.get("type") in ("claim", "route", "reject", "release"):
            later_key = _worker_key(later)
            if later_key is not None and later_key != key:
                return None
        if _is_worker_submit(later):
            sub_ts = _parse_ts_seconds(later.get("timestamp"))
            if _worker_key(later) != key or sub_ts is None or sub_ts < ev_ts:
                return None
            for receipt_idx in range(idx + 1, len(following_events)):
                receipt = following_events[receipt_idx]
                if receipt.get("node") != later.get("node"):
                    continue
                if _is_worker_submit(receipt):
                    break
                if _receipt_matches_submit(receipt, later) and _is_terminal_worker_receipt(
                    receipt, later, following_events[receipt_idx + 1 :],
                ):
                    finished = _parse_ts_seconds(receipt.get("timestamp"))
                    return later if finished is not None and finished > sub_ts else None
            return None
    return None


def _find_zero_quota_fallbacks(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
) -> List[Dict[str, Any]]:
    fallbacks: List[Dict[str, Any]] = []
    for tid in task_ids:
        evs = events_by_task.get(tid, ())
        # Mechanism 1: route event with quota-exhausted excluded candidate followed by same-node submit on fallback.
        for idx, ev in enumerate(evs):
            if ev.get("type") != "route":
                continue
            excluded = ev.get("excluded")
            if not isinstance(excluded, list):
                continue
            quota_excl = [
                item
                for item in excluded
                if isinstance(item, Mapping) and _is_quota_reason(item.get("reason"))
            ]
            if not quota_excl:
                continue
            routed_lane = _clean_str(ev.get("lane"))
            routed_place = _canonical_plane(ev.get("placement")) or _clean_str(ev.get("placement"))
            later = _next_same_node_submit(ev, evs[idx + 1 :])
            if later is None:
                continue
            sub_plane = _canonical_plane(later.get("placement"))
            sub_place = sub_plane or _clean_str(later.get("placement"))
            sub_lane = _clean_str(later.get("lane"))
            if routed_place != sub_place or (routed_lane and sub_lane and routed_lane != sub_lane):
                continue
            sub_lane = sub_lane or routed_lane
            cand_names = {
                name.split("/", 1)[0] for item in quota_excl
                for name in (_clean_str(item.get("cand")),) if name is not None
            }
            if not cand_names:
                continue
            cand_planes = {p for name in cand_names for p in (_canonical_plane(name),) if p is not None}
            if sub_lane is not None and sub_lane in cand_names:
                continue
            if cand_planes and (sub_plane is None or sub_plane in cand_planes):
                continue
            lane_different = sub_lane is not None and sub_lane not in cand_names
            place_different = sub_place is not None and sub_place not in cand_names
            if lane_different or place_different:
                fallbacks.append(
                    {
                        "task_id": tid,
                        "kind": "route_quota_exclusion",
                        "excluded_candidates": [
                            {"cand": item.get("cand"), "reason": item.get("reason")}
                            for item in quota_excl
                        ],
                        "fallback_placement": sub_place or routed_place,
                        "fallback_lane": sub_lane or routed_lane,
                    }
                )

        # Mechanism 2: pre-submit quota failure (dispatch_failed or before_submit_point receipt)
        # followed immediately by a same-node fallback submit on a different lane or placement.
        for idx, ev in enumerate(evs):
            etype = ev.get("type")
            before_submit = (
                etype == "dispatch_failed"
                and ev.get("status") == "pre_submit_failure"
            ) or (
                etype == "receipt"
                and (
                    ev.get("state") == "before_submit_point"
                    or (ev.get("status") == "backpressure" and ev.get("state") in (None, "before_submit_point"))
                )
            )
            if not before_submit or not _is_presubmit_quota_failure(ev):
                continue
            failed_lane = _clean_str(ev.get("lane"))
            failed_canon = _canonical_plane(ev.get("placement"))
            failed_place = failed_canon or _clean_str(ev.get("placement"))
            later = _next_same_node_submit(ev, evs[idx + 1 :])
            if later is None:
                continue
            sub_lane = _clean_str(later.get("lane"))
            sub_canon = _canonical_plane(later.get("placement"))
            sub_place = sub_canon or _clean_str(later.get("placement"))
            same_lane = failed_lane is not None and sub_lane is not None and sub_lane == failed_lane
            diff_lane = failed_lane is not None and sub_lane is not None and sub_lane != failed_lane
            diff_place = failed_place is not None and sub_place is not None and sub_place != failed_place
            if same_lane:
                continue
            if failed_canon is not None:
                # A failure on an identified plane only counts as I5 cross-plane evidence when the
                # fallback lands on a different identified plane; a new lane ID on the same plane
                # (or an unidentified placement) is a same-plane retry, not a fallback.
                is_fallback = sub_canon is not None and sub_canon != failed_canon
            else:
                # Legacy events without a canonical failed placement keep the different-lane rule.
                is_fallback = diff_lane or diff_place
            if is_fallback:
                fallbacks.append(
                    {
                        "task_id": tid,
                        "kind": "pre_submit_quota_fallback",
                        "failed_lane": failed_lane,
                        "failed_placement": failed_place,
                        "reason": ev.get("reason"),
                        "fallback_lane": sub_lane,
                        "fallback_placement": sub_place,
                    }
                )
    return fallbacks


def _load_ci_records(ci_records: Any) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Dict[str, Any]]:
    if ci_records is None:
        return None, "missing_ci_records", {"detail": "ci_records is required"}
    raw = ci_records
    if isinstance(raw, (str, os.PathLike)):
        loaded, err = _load_json_or_jsonl(raw)
        if err is not None:
            reason = "missing_ci_records" if err.startswith("file_not_found:") else "invalid_ci_records"
            return None, reason, {"detail": err}
        raw = loaded
    if isinstance(raw, Mapping):
        if "runs" in raw and isinstance(raw["runs"], list):
            raw = raw["runs"]
        elif "records" in raw and isinstance(raw["records"], list):
            raw = raw["records"]
        else:
            return None, "invalid_ci_records", {"detail": "ci_records mapping must contain 'runs' or 'records' list"}
    if not isinstance(raw, list):
        return None, "invalid_ci_records", {"detail": "ci_records must be a list of CI run objects"}
    if not raw:
        return None, "missing_ci_records", {"detail": "ci_records is empty"}
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            return None, "invalid_ci_records", {"index": idx, "detail": "CI record must be an object"}
        out.append(dict(item))
    return out, None, {}


def _pr_number(ev: Mapping[str, Any]) -> Optional[int]:
    number = ev.get("pr_number", ev.get("pr"))
    if "pr_number" in ev and "pr" in ev and ev["pr_number"] != ev["pr"]:
        return None
    return number if _is_strict_int(number) and number >= 1 else None


def _is_ci_run_id(value: Any) -> bool:
    return _is_token(value) or (_is_strict_int(value) and value >= 1)


def _check_i5(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
    ci_records: Any,
    prs: Mapping[str, Mapping[str, Any]],
    expected_runs: Any,
    vm_ids: Set[str],
) -> Tuple[Dict[str, Any], Dict[str, float]]:
    """I5: At least one observed zero-quota fallback and every PR CI run <= 300s."""
    fallbacks = _find_zero_quota_fallbacks(task_ids, events_by_task)

    parsed_ci, ci_err, ci_detail = _load_ci_records(ci_records)
    if ci_err is not None or parsed_ci is None:
        return (
            _invariant_result(
                False,
                ci_err or "missing_ci_records",
                {"zero_quota_fallbacks": fallbacks, **ci_detail},
            ),
            {},
        )

    manifest_ids = set(task_ids)
    required_runs = manifest_ids - vm_ids
    if (
        not isinstance(expected_runs, dict) or not required_runs <= expected_runs.keys() <= manifest_ids
        or any(not _is_ci_run_id(value) for value in expected_runs.values())
        or len(set(expected_runs.values())) != len(expected_runs)
    ):
        return _invariant_result(False, "invalid_ci_run_map", {"zero_quota_fallbacks": fallbacks}), {}

    pr_to_task: Dict[int, str] = {}
    for tid, pr in prs.items():
        number = _pr_number(pr)
        if number is None or number in pr_to_task:
            return _invariant_result(False, "invalid_ledger_pr_binding", {"task_id": tid}), {}
        pr_to_task[number] = tid

    binding_mismatches: List[int] = []
    seen_runs: Set[Any] = set()
    ci_timestamps: Dict[str, float] = {}
    slow_runs: List[Dict[str, Any]] = []
    failed_runs: List[Dict[str, Any]] = []
    missing_duration_runs: List[int] = []
    duration_mismatches: List[Dict[str, Any]] = []
    max_duration_s = 0.0

    for idx, rec in enumerate(parsed_ci):
        tid = pr_to_task.get(_pr_number(rec))
        run_id = rec.get("run_id")
        head = _valid_git_sha(rec.get("head_sha"))
        if (
            tid is None or ("task_id" in rec and rec["task_id"] != tid)
            or head is None or head != _valid_git_sha(prs[tid].get("sha"))
            or ("repo" in rec and rec["repo"] != prs[tid].get("repo"))
            or not _is_ci_run_id(run_id) or run_id != expected_runs.get(tid) or run_id in seen_runs
        ):
            binding_mismatches.append(idx)
            continue
        seen_runs.add(run_id)

        status_raw = _clean_str(rec.get("conclusion") if "conclusion" in rec else rec.get("status"))
        if status_raw is None or status_raw.lower() not in _PASSING_CI_STATUSES:
            failed_runs.append({"index": idx, "task_id": tid, "status": status_raw})

        started_ts = _parse_ts_seconds(rec.get("started_at")) if "started_at" in rec else None
        completed_ts = _parse_ts_seconds(rec.get("completed_at")) if "completed_at" in rec else None
        ts_fallback = _parse_ts_seconds(rec.get("timestamp")) if "timestamp" in rec else None

        computed_s: Optional[float] = None
        if started_ts is not None and completed_ts is not None:
            if completed_ts < started_ts:
                duration_mismatches.append({"index": idx, "task_id": tid, "detail": "completed_at < started_at"})
            else:
                computed_s = completed_ts - started_ts

        declared_s: Optional[float] = None
        if "duration_s" in rec and rec["duration_s"] is not None:
            if _is_finite_nonneg(rec["duration_s"]):
                declared_s = float(rec["duration_s"])
            else:
                missing_duration_runs.append(idx)

        if computed_s is not None and declared_s is not None:
            if abs(computed_s - declared_s) > 1.0:
                duration_mismatches.append(
                    {"index": idx, "task_id": tid, "declared_s": declared_s, "computed_s": round(computed_s, 3)}
                )
            duration_s: Optional[float] = max(computed_s, declared_s)
        elif computed_s is not None:
            duration_s = computed_s
        elif declared_s is not None:
            duration_s = declared_s
        else:
            duration_s = None
            if idx not in missing_duration_runs:
                missing_duration_runs.append(idx)

        if duration_s is not None:
            if duration_s > max_duration_s:
                max_duration_s = duration_s
            if duration_s > MAX_CI_DURATION_S:
                slow_runs.append(
                    {
                        "index": idx,
                        "task_id": tid,
                        "run_id": rec.get("run_id"),
                        "duration_s": round(duration_s, 3),
                    }
                )

        ci_done_ts = completed_ts or ts_fallback
        if ci_done_ts is None and started_ts is not None and duration_s is not None:
            ci_done_ts = started_ts + duration_s
        if ci_done_ts is not None and status_raw is not None and status_raw.lower() in _PASSING_CI_STATUSES:
            ci_timestamps[tid] = ci_done_ts

    # Completed vm_accept nodes publish no pull request, so they have no CI run.
    missing_ci_tasks = [tid for tid in task_ids if tid not in ci_timestamps and tid not in vm_ids]
    evidence = {
        "zero_quota_fallbacks": fallbacks,
        "ci_run_count": len(parsed_ci),
        "max_ci_duration_s": round(max_duration_s, 3),
        "limit_s": MAX_CI_DURATION_S,
        "slow_ci_runs": slow_runs,
        "failed_ci_runs": failed_runs,
        "ci_binding_mismatches": binding_mismatches,
        "missing_duration_runs": missing_duration_runs,
        "duration_mismatches": duration_mismatches,
        "missing_ci_tasks": missing_ci_tasks,
    }
    if not fallbacks:
        return _invariant_result(False, "missing_zero_quota_fallback", evidence), ci_timestamps
    if binding_mismatches:
        return _invariant_result(False, "ci_pr_head_run_mismatch", evidence), ci_timestamps
    unmatched_vm_bindings = sorted(tid for tid in vm_ids & expected_runs.keys() if expected_runs[tid] not in seen_runs)
    if unmatched_vm_bindings:
        return _invariant_result(False, "invalid_ci_run_map", {**evidence, "unmatched_vm_bindings": unmatched_vm_bindings}), ci_timestamps
    if missing_duration_runs:
        return _invariant_result(False, "missing_ci_duration", evidence), ci_timestamps
    if duration_mismatches:
        return _invariant_result(False, "ci_duration_mismatch", evidence), ci_timestamps
    if failed_runs:
        return _invariant_result(False, "ci_run_not_passed", evidence), ci_timestamps
    if slow_runs:
        return _invariant_result(False, "ci_duration_exceeded", evidence), ci_timestamps
    if missing_ci_tasks:
        return _invariant_result(False, "missing_task_ci_record", evidence), ci_timestamps
    return _invariant_result(True, None, evidence), ci_timestamps


def _load_deploy_records(deploy_records: Any) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], Dict[str, Any]]:
    if deploy_records is None:
        return None, "missing_deploy_records", {"detail": "deploy_records is required"}
    raw = deploy_records
    if isinstance(raw, (str, os.PathLike)):
        loaded, err = _load_json_or_jsonl(raw)
        if err is not None:
            reason = "missing_deploy_records" if err.startswith("file_not_found:") else "invalid_deploy_records"
            return None, reason, {"detail": err}
        raw = loaded
    if isinstance(raw, Mapping):
        if "deployments" in raw and isinstance(raw["deployments"], list):
            raw = raw["deployments"]
        elif "records" in raw and isinstance(raw["records"], list):
            raw = raw["records"]
        else:
            raw = [dict(raw)]
    if not isinstance(raw, list):
        return None, "invalid_deploy_records", {"detail": "deploy_records must be an object or list of objects"}
    if not raw:
        return None, "missing_deploy_records", {"detail": "deploy_records is empty"}
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            return None, "invalid_deploy_records", {"index": idx, "detail": "deploy record must be an object"}
        out.append(dict(item))
    return out, None, {}


def _git_proof(repo_root: str, *args: str) -> Optional[str]:
    env = _clean_git_env()
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_GRAFT_FILE=os.devnull)
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", repo_root, *args], env=env,
            capture_output=True, check=False, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return os.fsdecode(result.stdout).strip() if result.returncode == 0 else None


def _check_i6(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
    accepted: Mapping[str, _Acceptance],
    prs: Mapping[str, Mapping[str, Any]],
    ci_timestamps: Mapping[str, float],
    deploy_records: Any,
    repo_root: Optional[str],
    vm_ids: Set[str],
) -> Dict[str, Any]:
    """I6: All 10 merged and deployed via one reviewed main SHA via deploy-main with drift 0
    and 7 independent lifecycle timestamps per task."""
    parsed_deploys, dep_err, dep_detail = _load_deploy_records(deploy_records)
    if dep_err is not None or parsed_deploys is None:
        return _invariant_result(False, dep_err or "missing_deploy_records", dep_detail)

    task_id_set = set(task_ids)
    deployed_by_task: Dict[str, Dict[str, Any]] = {}
    main_shas: Set[str] = set()
    included_commits_all: Set[str] = set()
    missing_commits_records: List[int] = []

    for idx, rec in enumerate(parsed_deploys):
        mechanism = _clean_str(rec.get("command")) or _clean_str(rec.get("via")) or _clean_str(rec.get("tool"))
        if mechanism != "deploy-main":
            return _invariant_result(
                False,
                "invalid_deploy_mechanism",
                {"index": idx, "mechanism": mechanism, "expected": "deploy-main"},
            )
        main_sha = _valid_git_sha(rec.get("main_sha") or rec.get("sha"))
        if main_sha is None:
            return _invariant_result(
                False,
                "invalid_deploy_main_sha",
                {"index": idx, "main_sha": rec.get("main_sha") or rec.get("sha")},
            )
        status_raw = _clean_str(rec.get("status"))
        if rec.get("reviewed") is not True or (
            status_raw is not None and status_raw.lower() not in _PASSING_DEPLOY_STATUSES
        ):
            return _invariant_result(
                False,
                "unreviewed_deploy_main_sha",
                {"index": idx, "main_sha": main_sha, "reviewed": rec.get("reviewed"), "status": status_raw},
            )
        if "drift" not in rec:
            return _invariant_result(False, "missing_deploy_drift", {"index": idx, "main_sha": main_sha})
        drift = rec["drift"]
        if not _is_strict_int(drift) or drift != 0:
            return _invariant_result(
                False,
                "nonzero_deploy_drift",
                {"index": idx, "main_sha": main_sha, "drift": drift},
            )
        dep_ts = _parse_ts_seconds(rec.get("deployed_at") if "deployed_at" in rec else rec.get("timestamp"))
        if dep_ts is None:
            return _invariant_result(
                False,
                "missing_deploy_timestamp",
                {"index": idx, "main_sha": main_sha},
            )

        covered: List[str] = []
        if isinstance(rec.get("included_tasks"), list):
            for item in rec["included_tasks"]:
                cid = _clean_str(item)
                if cid in task_id_set:
                    covered.append(cid)
        elif _clean_str(rec.get("task_id")) in task_id_set:
            covered.append(str(_clean_str(rec.get("task_id"))))

        raw_commits = rec.get("included_commits")
        commits: Set[str] = set()
        if "included_commits" not in rec:
            missing_commits_records.append(idx)
        elif not isinstance(raw_commits, list) or not raw_commits:
            return _invariant_result(False, "invalid_deploy_records", {
                "index": idx, "detail": "included_commits must be a nonempty list of git SHAs",
            })
        else:
            for raw_commit in raw_commits:
                commit = _valid_git_sha(raw_commit)
                if commit is None:
                    return _invariant_result(False, "invalid_deploy_records", {
                        "index": idx, "detail": "invalid SHA in included_commits",
                    })
                commits.add(commit)
            included_commits_all.update(commits)

        main_shas.add(main_sha)
        for tid in covered:
            if tid in deployed_by_task:
                return _invariant_result(False, "duplicate_deploy_task_coverage", {"task_id": tid})
            deployed_by_task[tid] = {"deployed_at": dep_ts, "included_commits": commits}

    if len(main_shas) != 1:
        return _invariant_result(
            False,
            "multiple_deploy_main_shas",
            {"main_shas": sorted(main_shas)},
        )
    single_main_sha = next(iter(main_shas))
    if missing_commits_records:
        return _invariant_result(False, "missing_deploy_included_commits", {"records": missing_commits_records})
    if not repo_root or _git_proof(repo_root, "rev-parse", "--verify", f"{single_main_sha}^{{commit}}") != single_main_sha:
        return _invariant_result(False, "unverified_deploy_main_sha", {"main_sha": single_main_sha})
    unproven_commits = [
        commit for commit in sorted(included_commits_all)
        if _git_proof(repo_root, "rev-parse", "--verify", f"{commit}^{{commit}}") != commit
        or _git_proof(repo_root, "merge-base", "--is-ancestor", commit, single_main_sha) is None
    ]
    if unproven_commits:
        return _invariant_result(False, "unproven_deploy_ancestry", {
            "main_sha": single_main_sha, "commits": unproven_commits,
        })

    # Completed vm_accept nodes are not merged or deployed; a type flag alone does not exempt.
    covered_ids = [tid for tid in task_ids if tid not in vm_ids]
    missing_deploy_tasks = [tid for tid in covered_ids if tid not in deployed_by_task]
    if missing_deploy_tasks:
        return _invariant_result(
            False,
            "missing_deploy_task_coverage",
            {"main_sha": single_main_sha, "missing_tasks": missing_deploy_tasks},
        )

    # Extract lifecycle timestamps and merge evidence for every merged task.
    missing_merges: List[str] = []
    commit_mismatches: Dict[str, Optional[str]] = {}
    pr_mismatches: List[str] = []
    missing_timestamps: Dict[str, List[str]] = {}
    non_independent: Dict[str, List[Tuple[str, str, float]]] = {}
    order_violations: Dict[str, List[Dict[str, Any]]] = {}
    timelines: Dict[str, Dict[str, float]] = {}

    for tid in covered_ids:
        evs = events_by_task.get(tid, ())
        intake_ts: Optional[float] = None
        pr = prs.get(tid)
        proof = accepted.get(tid)
        merge_ts: Optional[float] = None
        merge_ev: Optional[Mapping[str, Any]] = None

        for ev in evs:
            etype = ev.get("type")
            ts = _parse_ts_seconds(ev.get("timestamp"))
            if ts is None:
                continue
            if etype in ("handover", "graph_accepted") and _worker_role(ev) == "implement":
                if intake_ts is None or ts < intake_ts:
                    intake_ts = ts
            if etype == "merge" and ev.get("status") == "merged":
                if merge_ts is None or ts > merge_ts:
                    merge_ts = ts
                    merge_ev = ev

        if merge_ev is None or merge_ts is None:
            missing_merges.append(tid)
        else:
            m_sha = _valid_git_sha(merge_ev.get("commit"))
            if m_sha not in deployed_by_task[tid]["included_commits"]:
                commit_mismatches[tid] = m_sha
            if pr is not None and proof is not None:
                pr_head = _valid_git_sha(pr.get("sha"))
                if (
                    _pr_number(pr) is None or _pr_number(merge_ev) != _pr_number(pr)
                    or pr_head is None or pr_head != _valid_git_sha(merge_ev.get("sha"))
                    or pr_head != _valid_git_sha(proof.accept.get("sha"))
                    or pr.get("repo") != proof.accept.get("repo") or merge_ev.get("repo") != pr.get("repo")
                ):
                    pr_mismatches.append(tid)

        write_ts = _parse_ts_seconds(proof.receipt.get("timestamp")) if proof else None
        review_ts = proof.review_time if proof else None
        pr_ts = _parse_ts_seconds(pr.get("timestamp")) if pr else None
        ci_ts = ci_timestamps.get(tid)
        deployed_ts = deployed_by_task[tid]["deployed_at"]

        stage_map: Dict[str, Optional[float]] = {
            "intake": intake_ts,
            "write": write_ts,
            "review": review_ts,
            "pr": pr_ts,
            "ci": ci_ts,
            "merge": merge_ts,
            "deployed": deployed_ts,
        }
        missing_for_task = [stage for stage in LIFECYCLE_STAGES if stage_map[stage] is None]
        if missing_for_task:
            missing_timestamps[tid] = missing_for_task
            continue

        resolved_map = {stage: float(stage_map[stage]) for stage in LIFECYCLE_STAGES}  # type: ignore[arg-type]
        timelines[tid] = resolved_map

        # Verify all 7 timestamps are strictly distinct (independent) and strictly ordered.
        dups: List[Tuple[str, str, float]] = []
        seen_ts: Dict[float, str] = {}
        for stage in LIFECYCLE_STAGES:
            val = resolved_map[stage]
            if val in seen_ts:
                dups.append((seen_ts[val], stage, val))
            else:
                seen_ts[val] = stage
        if dups:
            non_independent[tid] = dups

        bad_order: List[Dict[str, Any]] = []
        for s_prev, s_next in zip(LIFECYCLE_STAGES, LIFECYCLE_STAGES[1:]):
            if resolved_map[s_prev] > resolved_map[s_next]:
                bad_order.append(
                    {
                        "earlier_stage": s_prev,
                        "earlier_ts": resolved_map[s_prev],
                        "later_stage": s_next,
                        "later_ts": resolved_map[s_next],
                    }
                )
        if bad_order:
            order_violations[tid] = bad_order

    evidence = {
        "main_sha": single_main_sha,
        "command": "deploy-main",
        "reviewed": True,
        "drift": 0,
        "merged_tasks": [tid for tid in covered_ids if tid not in missing_merges],
        "missing_merges": missing_merges,
        "commit_mismatches": commit_mismatches,
        "pr_binding_mismatches": pr_mismatches,
        "missing_timestamps": missing_timestamps,
        "non_independent_timestamps": non_independent,
        "order_violations": order_violations,
        "timelines": timelines,
    }
    if missing_merges:
        return _invariant_result(False, "missing_merge_evidence", evidence)
    if commit_mismatches:
        return _invariant_result(False, "deploy_commit_mismatch", evidence)
    if pr_mismatches:
        return _invariant_result(False, "merge_pr_head_mismatch", evidence)
    if missing_timestamps:
        return _invariant_result(False, "missing_lifecycle_timestamp", evidence)
    if order_violations:
        return _invariant_result(False, "invalid_timestamp_order", evidence)
    if non_independent:
        return _invariant_result(False, "non_independent_timestamps", evidence)
    return _invariant_result(True, None, evidence)


def _task_bases(
    events: Sequence[Mapping[str, Any]], node_map: Mapping[str, str],
) -> Tuple[Dict[str, str], List[str]]:
    """The base_pinned ledger record per manifest task from the task's own batch.

    A task pinned to more than one distinct base (a resume that re-pinned it
    after its writer may already have started) is reported as invalid.
    """
    bases: Dict[str, str] = {}
    invalid: List[str] = []
    conflicting: Set[str] = set()
    for ev in events:
        if ev.get("type") != "supervisor_message" or ev.get("status") != "base_pinned":
            continue
        task_id = ev.get("feature")
        if not isinstance(task_id, str) or task_id not in node_map:
            continue
        if ev.get("graph") != plan_check.manifest_node_batch(node_map[task_id]):
            continue
        sha = ev.get("sha")
        if type(sha) is not str or _GIT_SHA_RE.fullmatch(sha) is None:
            invalid.append(task_id)
            continue
        if bases.setdefault(task_id, sha) != sha:
            conflicting.add(task_id)
    return bases, sorted(set(invalid) | conflicting)


def _check_task_bases(
    tasks: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
    metadata: Mapping[str, Any],
    accepted: Mapping[str, _Acceptance],
    repo_root: Optional[str],
    vm_ids: Set[str],
) -> Optional[Dict[str, Any]]:
    """Each recorded task base must contain every file/interface prerequisite.

    A prerequisite is contained when its merge commit is an ancestor of the base,
    or when the base is the accepted PR head of the prerequisite (or of a task
    whose own base contains it), as in a stacked in-batch dependency. Appended
    batches (``manifest_batches``) require a base record for every merged task.
    Returns a failing I6 result, or None when the bases hold.
    """
    bases, invalid = _task_bases(events, metadata["manifest_node_map"])
    if invalid:
        return _invariant_result(False, "invalid_task_base", {"tasks": invalid})
    if "manifest_batches" in metadata:
        missing = [task["id"] for task in tasks if task["id"] not in vm_ids and task["id"] not in bases]
        if missing:
            return _invariant_result(False, "missing_task_base", {"missing_tasks": missing})
    if not bases:
        return None
    merges: Dict[str, str] = {}
    for tid, task_events in events_by_task.items():
        latest: Optional[Tuple[float, str]] = None
        for ev in task_events:
            ts, sha = _parse_ts_seconds(ev.get("timestamp")), _valid_git_sha(ev.get("commit"))
            if ev.get("type") == "merge" and ev.get("status") == "merged" and ts is not None and sha:
                if latest is None or ts > latest[0]:
                    latest = (ts, sha)
        if latest is not None:
            merges[tid] = latest[1]
    heads = {tid: _valid_git_sha(proof.accept.get("sha")) for tid, proof in accepted.items()}

    def contains(base: str, dep: str, seen: frozenset) -> bool:
        merge = merges.get(dep)
        if merge and repo_root and _git_proof(repo_root, "merge-base", "--is-ancestor", merge, base) is not None:
            return True
        return any(
            head == base and tid not in seen
            and (tid == dep or (tid in bases and contains(bases[tid], dep, seen | {tid})))
            for tid, head in heads.items()
        )

    for task in tasks:
        tid = task["id"]
        if tid not in bases:
            continue
        for edge in task.get("depends_on", ()):
            dep = edge.get("id") if isinstance(edge, Mapping) else None
            evidence = edge.get("evidence") if isinstance(edge, Mapping) else None
            kind = evidence.get("kind") if isinstance(evidence, Mapping) else None
            if kind not in ("file", "interface") or dep in vm_ids:
                continue
            if not contains(bases[tid], dep, frozenset({tid})):
                return _invariant_result(False, "task_base_before_dependency_merge", {
                    "task_id": tid, "dependency": dep, "base_sha": bases[tid],
                    "dependency_merge_commit": merges.get(dep),
                })
    return None


def _finalize_report(
    manifest_id: Optional[str],
    schema_version: Optional[str],
    invariants: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    ordered_keys = ("I1", "I2", "I3", "I4", "I5", "I6")
    failed = [key for key in ordered_keys if not invariants[key]["passed"]]
    return {
        "ok": len(failed) == 0,
        "manifest_id": manifest_id,
        "schema_version": schema_version,
        "invariants": {key: invariants[key] for key in ordered_keys},
        "summary": {
            "passed_count": len(ordered_keys) - len(failed),
            "total_count": len(ordered_keys),
            "failed_invariants": failed,
        },
    }


def verify(
    manifest: Any,
    ledger_path: Any,
    ci_records: Any = None,
    deploy_records: Any = None,
    *,
    repo_root: Optional[Union[str, os.PathLike]] = None,
) -> Dict[str, Any]:
    """Verify I1–I6 using the ledger and its sibling run-metadata.json (see _load_run_metadata).

    CI records identify a run with `pr_number`, `head_sha` and `run_id`.
    Deploy commit ancestry is verified offline in `repo_root` or the current Git checkout.
    """
    doc, doc_err, doc_detail = _load_manifest_doc(manifest)
    if doc_err is not None or doc is None:
        fail = _invariant_result(False, doc_err or "invalid_manifest", doc_detail)
        return _finalize_report(None, None, {k: dict(fail) for k in ("I1", "I2", "I3", "I4", "I5", "I6")})

    manifest_id = _clean_str(doc.get("manifest_id"))
    schema_version = _clean_str(doc.get("schema_version"))

    tasks, struct_err, struct_detail = _validate_manifest_structure(doc)
    if struct_err is not None or tasks is None:
        fail = _invariant_result(False, struct_err or "invalid_manifest", struct_detail)
        return _finalize_report(
            manifest_id,
            schema_version,
            {k: dict(fail) for k in ("I1", "I2", "I3", "I4", "I5", "I6")},
        )

    i1_result, deps = _check_i1(tasks, repo_root=repo_root)
    task_ids = [task["id"] for task in tasks]

    events, ledger_err, ledger_detail = _load_ledger_events(ledger_path)
    events_by_task: Dict[str, List[Dict[str, Any]]] = {}
    metadata: Dict[str, Any] = {}
    evidence_error = ledger_err
    if events is not None:
        state_dir = Path(ledger_detail["path"]).parent
        loaded_metadata, evidence_error = _load_run_metadata(state_dir, task_ids)
        if loaded_metadata is not None:
            metadata = loaded_metadata
            events_by_task, evidence_error = _group_task_events(events, metadata["manifest_node_map"])
    if evidence_error is not None:
        failed = _invariant_result(False, evidence_error, ledger_detail)
        return _finalize_report(
            manifest_id, schema_version,
            {"I1": i1_result, **{key: dict(failed) for key in ("I2", "I3", "I4", "I5", "I6")}},
        )

    accepted: Dict[str, _Acceptance] = {}
    prs: Dict[str, Mapping[str, Any]] = {}
    for tid, task_events in events_by_task.items():
        proof = _verified_acceptance(task_events, state_dir)
        if proof is not None:
            accepted[tid] = proof
        pr = next((ev for ev in reversed(task_events)
                   if ev.get("type") == "pr_opened" and ev.get("status") == "opened"
                   and _worker_role(ev) == "implement"), None)
        if pr is not None:
            prs[tid] = pr

    i2_result = _check_i2(task_ids, accepted)
    i3_result = _check_i3(task_ids, {tid: proof.receipt for tid, proof in accepted.items()})
    if deps is None:
        i4_result = _invariant_result(False, "invalid_dependency_graph", {"detail": "manifest DAG invalid"})
    else:
        i4_result = _check_i4(doc, task_ids, deps, events_by_task, accepted)
    vm_ids = {tid for tid, proof in accepted.items() if proof.vm_accept}
    i5_result, ci_timestamps = _check_i5(task_ids, events_by_task, ci_records, prs, metadata.get("ci_run_map"), vm_ids)
    git_root = os.path.realpath(os.fspath(repo_root)) if repo_root is not None else _detect_git_root(os.getcwd())
    i6_result = _check_i6(task_ids, events_by_task, accepted, prs, ci_timestamps, deploy_records, git_root, vm_ids)
    if i6_result["passed"] and deps is not None:
        base_failure = _check_task_bases(tasks, events, events_by_task, metadata, accepted, git_root, vm_ids)
        if base_failure is not None:
            i6_result = base_failure

    return _finalize_report(
        manifest_id,
        schema_version,
        {
            "I1": i1_result,
            "I2": i2_result,
            "I3": i3_result,
            "I4": i4_result,
            "I5": i5_result,
            "I6": i6_result,
        },
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="workro.w4_verify",
        description="Offline verifier for Wave 4 acceptance manifests, ledgers, CI, and deploy records.",
    )
    parser.add_argument("--manifest", required=True, metavar="M", help="Path to Wave 4 manifest JSON")
    parser.add_argument("--ledger", required=True, metavar="L", help="Path to ledger JSONL")
    parser.add_argument("--repo-root", default=None, help="Git checkout containing deployed and merged commits")
    parser.add_argument("--ci", default=None, metavar="C", help="Path to PR CI records JSON/JSONL")
    parser.add_argument("--deploy", default=None, metavar="D", help="Path to deploy-main records JSON/JSONL")
    args = parser.parse_args(argv)
    report = verify(args.manifest, args.ledger, args.ci, args.deploy, repo_root=args.repo_root)
    print(json.dumps(report, sort_keys=True, indent=2))
    return EXIT_OK if report["ok"] else EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
