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
from workro.export import _parse_timestamp
from workro.scheduler import is_unconfirmed_writer_receipt

SCHEMA_VERSION = "w4-manifest-v1"
EXPECTED_TASK_COUNT = 10
MIN_FIRST_PASS_APPROVALS = 7
MIN_NON_AANAO_IMPLEMENTATIONS = 5
MIN_DISTINCT_NON_AANAO_PLANES = 2
PEAK_INFLIGHT_MIN = 4
PEAK_INFLIGHT_MAX = 6
MAX_IDLE_SLOT_RATIO = 0.10
MAX_CI_DURATION_S = 300.0
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ARG_ERROR = 2

VALID_EDGE_KINDS = frozenset({"interface", "file", "resource"})
NON_AANAO_PLANES = frozenset({"vm", "claude_cloud", "agy_cloud", "local"})
CANONICAL_PLANES = frozenset({"aanao", "vm", "claude_cloud", "agy_cloud", "local"})
LIFECYCLE_STAGES = ("intake", "write", "review", "pr", "ci", "merge", "deployed")

_PASSING_CI_STATUSES = frozenset({"passed", "pass", "success", "succeeded", "completed", "ok"})
_PASSING_REVIEW_STATUSES = frozenset({"approve", "approved", "pass", "passed", "go"})
_REJECT_REVIEW_STATUSES = frozenset({"reject", "rejected", "rework", "fail", "failed", "no_go"})
_REJECT_REVIEW_VERDICTS = frozenset({"reject", "unparseable", "missing", "late"})
_PASSING_DEPLOY_STATUSES = frozenset({"deployed", "succeeded", "success", "ok", "completed"})
_GIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_QUOTA_REASON_TOKENS = ("zero_quota", "quota", "exhausted")
_BARE_PLANE_TOKENS = frozenset(
    {
        "aanao",
        "remote",
        "remote-a",
        "vm",
        "claude_cloud",
        "claude-cloud",
        "agy_cloud",
        "agy-cloud",
        "local",
    }
)
_GIT_ENV_STRIP = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_SUPER_PREFIX",
    }
)


@dataclass(frozen=True)
class _WorkerInterval:
    task_id: str
    node: str
    node_type: str
    attempt: int
    plane: str
    t_submit: float
    t_receipt: float


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_nonneg(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _clean_str(value: Any) -> Optional[str]:
    if type(value) is str and value.strip():
        return value.strip()
    return None


def _parse_ts_seconds(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        return float(value)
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
    if low == "aanao" or low.startswith("aanao_") or low.startswith("aanao-"):
        return "aanao"
    if low in ("remote", "remote-a") or low.startswith("remote-") or low.startswith("remote_"):
        return "aanao"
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
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", os.path.realpath(start_dir), "rev-parse", "--show-toplevel"],
            env=env,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    top = os.fsdecode(proc.stdout).strip()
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
                    "detail": "depends_on entry must be an object with task_id and evidence",
                }
            dep_id = _clean_str(edge.get("task_id"))
            if dep_id is None:
                return None, "invalid_dependency_edge", {
                    "task_id": tid,
                    "edge_index": eidx,
                    "detail": "edge missing non-empty task_id",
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
            if ev_kind not in VALID_EDGE_KINDS or ev_ref is None:
                return None, "invalid_dependency_edge", {
                    "task_id": tid,
                    "dep_id": dep_id,
                    "detail": "evidence requires kind in {interface, file, resource} and non-empty ref",
                }
            parsed_edges.append({"task_id": dep_id, "evidence": {"kind": ev_kind, "ref": ev_ref}})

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
            }
        )

    for task in tasks:
        for edge in task["depends_on"]:
            if edge["task_id"] not in seen_ids:
                return None, "missing_dependency", {
                    "task_id": task["id"],
                    "missing_dep": edge["task_id"],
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
    specs = [
        {
            "id": task["id"],
            "allowed_files": list(task["allowed_files"]),
            "depends_on": [edge["task_id"] for edge in task["depends_on"]],
            "verify": list(task["verify"]),
        }
        for task in tasks
    ]

    try:
        deps = plan_check.dependency_graph(specs)
    except ValueError as exc:
        return _invariant_result(False, "invalid_dependency_graph", {"error": str(exc)}), None

    cycles = plan_check.find_cycles(specs)
    if cycles:
        return _invariant_result(False, "dependency_cycle", {"cycles": cycles}), None

    waves = plan_check.group_waves(specs)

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

    # Cross-check with plan_check._reject_unordered_overlaps directly.
    empty_resources: Dict[str, Set[Tuple[str, str]]] = {tid: set() for tid in task_ids}
    plan_check_err: Optional[str] = None
    try:
        plan_check._reject_unordered_overlaps(deps, waves, allowed_by_node, empty_resources)
    except ValueError as exc:
        plan_check_err = str(exc)

    if overlaps or plan_check_err is not None:
        return _invariant_result(
            False,
            "incomparable_file_overlap",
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


def _match_task_prefix(raw: Any, task_ids_desc: Sequence[str], task_id_set: Set[str]) -> Optional[str]:
    text = _clean_str(raw)
    if text is None:
        return None
    if text in task_id_set:
        return text
    for tid in task_ids_desc:
        if text.startswith(tid + "-") or text.startswith("rev-" + tid + "-"):
            return tid
    return None


def _event_task_id(ev: Mapping[str, Any], task_ids_desc: Sequence[str], task_id_set: Set[str]) -> Optional[str]:
    for key in ("graph", "feature"):
        val = _clean_str(ev.get(key))
        if val in task_id_set:
            return val
    for key in ("node", "writer_node_id"):
        matched = _match_task_prefix(ev.get(key), task_ids_desc, task_id_set)
        if matched is not None:
            return matched
    return None


def _is_review_node(ev: Mapping[str, Any]) -> bool:
    if ev.get("node_type") == "review":
        return True
    node = _clean_str(ev.get("node")) or ""
    return "-rev" in node or node.startswith("rev-")


def _is_implement_event(ev: Mapping[str, Any]) -> bool:
    nt = ev.get("node_type")
    if nt == "implement":
        return True
    if nt is not None:
        return False
    return not _is_review_node(ev)


def _is_review_approval(ev: Mapping[str, Any]) -> bool:
    etype = ev.get("type")
    if etype == "accept" and _is_review_node(ev):
        return True
    if etype == "receipt" and _is_review_node(ev) and ev.get("review_verdict") == "approve":
        return True
    if etype == "review":
        verdict = (_clean_str(ev.get("review_verdict")) or "").lower()
        status = (_clean_str(ev.get("status")) or "").lower()
        return verdict == "approve" or status in _PASSING_REVIEW_STATUSES
    return False


def _is_review_rejection(ev: Mapping[str, Any]) -> bool:
    etype = ev.get("type")
    if etype == "reject":
        reason = (_clean_str(ev.get("reason")) or "").lower()
        return (
            _is_review_node(ev)
            or reason in ("review_rework", "review_rejected", "review_verdict_rejected")
        )
    if etype == "receipt" and _is_review_node(ev):
        verdict = (_clean_str(ev.get("review_verdict")) or "").lower()
        return verdict in _REJECT_REVIEW_VERDICTS
    if etype == "review":
        verdict = (_clean_str(ev.get("review_verdict")) or "").lower()
        status = (_clean_str(ev.get("status")) or "").lower()
        return verdict in _REJECT_REVIEW_VERDICTS or status in _REJECT_REVIEW_STATUSES
    return False


def _check_i2(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """I2: At least 7 of 10 tasks approved on first review pass."""
    first_pass_tasks: List[str] = []
    rework_or_rejected_tasks: List[str] = []
    missing_review_tasks: List[str] = []

    for tid in task_ids:
        approvals: List[Mapping[str, Any]] = []
        rejections: List[Mapping[str, Any]] = []
        for ev in events_by_task.get(tid, ()):
            if _is_review_rejection(ev):
                rejections.append(ev)
            elif _is_review_approval(ev):
                approvals.append(ev)

        if not approvals and not rejections:
            missing_review_tasks.append(tid)
            continue

        first_attempt_ok = True
        if approvals:
            att = approvals[0].get("attempt")
            if att is not None and (not _is_strict_int(att) or att != 1):
                first_attempt_ok = False

        if approvals and not rejections and first_attempt_ok:
            first_pass_tasks.append(tid)
        else:
            rework_or_rejected_tasks.append(tid)

    evidence = {
        "first_pass_approved_count": len(first_pass_tasks),
        "required_min": MIN_FIRST_PASS_APPROVALS,
        "total_tasks": len(task_ids),
        "first_pass_tasks": first_pass_tasks,
        "rework_or_rejected_tasks": rework_or_rejected_tasks,
        "missing_review_tasks": missing_review_tasks,
    }
    if missing_review_tasks:
        return _invariant_result(False, "missing_review_evidence", evidence)
    if len(first_pass_tasks) < MIN_FIRST_PASS_APPROVALS:
        return _invariant_result(False, "insufficient_first_pass_approvals", evidence)
    return _invariant_result(True, None, evidence)


def _accepted_impl_receipts(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, Optional[Mapping[str, Any]]]:
    """Find the accepted implementation receipt for each task from ledger events."""
    accepted: Dict[str, Optional[Mapping[str, Any]]] = {}
    for tid in task_ids:
        current: Optional[Mapping[str, Any]] = None
        for ev in events_by_task.get(tid, ()):
            etype = ev.get("type")
            if etype == "receipt" and _is_implement_event(ev):
                if ev.get("state") == "before_submit_point" or ev.get("status") == "before_submit_point":
                    continue
                ec = ev.get("exit_code")
                ec_ok = ec is None or (_is_strict_int(ec) and ec == 0)
                if ev.get("status") == "completed" and ev.get("state") in (None, "completed") and ec_ok:
                    current = ev
            elif etype == "reject" and current is not None:
                rej_att = ev.get("attempt")
                cur_att = current.get("attempt")
                if rej_att is None or cur_att is None or rej_att == cur_att:
                    current = None
        accepted[tid] = current
    return accepted


def _check_i3(
    task_ids: Sequence[str],
    accepted_receipts: Mapping[str, Optional[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """I3: At least 5 of 10 accepted implementations from distinct non-aanao planes."""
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

    non_aanao_tasks = [tid for tid in task_ids if task_planes.get(tid) in NON_AANAO_PLANES]
    distinct_non_aanao = sorted({task_planes[tid] for tid in non_aanao_tasks})

    evidence = {
        "task_planes": task_planes,
        "plane_counts": plane_counts,
        "non_aanao_count": len(non_aanao_tasks),
        "non_aanao_tasks": non_aanao_tasks,
        "distinct_non_aanao_planes": distinct_non_aanao,
        "required_min_tasks": MIN_NON_AANAO_IMPLEMENTATIONS,
        "required_min_distinct_planes": MIN_DISTINCT_NON_AANAO_PLANES,
        "missing_receipt_tasks": missing_receipts,
        "missing_plane_tasks": missing_planes,
    }
    if missing_receipts:
        return _invariant_result(False, "missing_implementation_receipt", evidence)
    if missing_planes:
        return _invariant_result(False, "missing_receipt_plane", evidence)
    if len(non_aanao_tasks) < MIN_NON_AANAO_IMPLEMENTATIONS:
        return _invariant_result(False, "insufficient_non_aanao_implementations", evidence)
    if len(distinct_non_aanao) < MIN_DISTINCT_NON_AANAO_PLANES:
        return _invariant_result(False, "insufficient_distinct_non_aanao_planes", evidence)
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
    for tid in task_ids:
        pending: List[Tuple[Mapping[str, Any], float, str, str, int, str]] = []
        evs = events_by_task.get(tid, ())
        for ev_idx, ev in enumerate(evs):
            etype = ev.get("type")
            if etype == "submit":
                if ev.get("status") not in (None, "submitted") or ev.get("state") not in (None, "submitted"):
                    continue
                t_sub = _parse_ts_seconds(ev.get("timestamp"))
                if t_sub is None:
                    return None, "missing_worker_timestamp", {"task_id": tid, "event_type": "submit"}
                plane = _canonical_plane(ev.get("placement"))
                if plane is None:
                    return None, "missing_worker_plane", {"task_id": tid, "event_type": "submit"}
                node = _clean_str(ev.get("node")) or tid
                nt = _clean_str(ev.get("node_type")) or ("review" if _is_review_node(ev) else "implement")
                att = ev.get("attempt") if _is_strict_int(ev.get("attempt")) else 1
                pending.append((ev, t_sub, node, nt, att, plane))
            elif etype == "unknown_submitted":
                return None, "unverified_inflight_worker", {
                    "task_id": tid,
                    "detail": "unknown_submitted event present",
                }
            elif etype == "receipt":
                if ev.get("state") in ("before_submit_point", "retryable_failed", "writer_unconfirmed"):
                    continue
                if ev.get("status") in ("before_submit_point", "submit_not_started", "backpressure"):
                    continue
                rec_node = _clean_str(ev.get("node")) or tid
                rec_att = ev.get("attempt") if _is_strict_int(ev.get("attempt")) else None
                rec_ref = _clean_str(ev.get("sample_ref"))
                rec_fence = ev.get("fence") if _is_strict_int(ev.get("fence")) else None
                following = evs[ev_idx + 1 :]
                matched_idx: Optional[int] = None
                for idx, (sub_ev, _ts, sub_node, _nt, sub_att, _pl) in enumerate(pending):
                    if sub_node != rec_node:
                        continue
                    if rec_att is not None and sub_att != rec_att:
                        continue
                    sub_ref = _clean_str(sub_ev.get("sample_ref"))
                    if sub_ref is not None and rec_ref is not None and sub_ref != rec_ref:
                        continue
                    sub_fence = sub_ev.get("fence") if _is_strict_int(sub_ev.get("fence")) else None
                    if sub_fence is not None and rec_fence is not None and sub_fence != rec_fence:
                        continue
                    if not _is_terminal_worker_receipt(ev, sub_ev, following):
                        continue
                    matched_idx = idx
                    break
                if matched_idx is None:
                    continue
                _sub_ev, t_sub, sub_node, sub_nt, sub_att, sub_plane = pending.pop(matched_idx)
                t_rec = _parse_ts_seconds(ev.get("timestamp"))
                if t_rec is None:
                    return None, "missing_worker_timestamp", {"task_id": tid, "event_type": "receipt"}
                if t_rec <= t_sub:
                    return None, "invalid_worker_interval", {
                        "task_id": tid,
                        "node": sub_node,
                        "t_submit": t_sub,
                        "t_receipt": t_rec,
                    }
                rec_plane = _canonical_plane(ev.get("placement"))
                plane = rec_plane or sub_plane
                intervals.append(
                    _WorkerInterval(
                        task_id=tid,
                        node=sub_node,
                        node_type=sub_nt,
                        attempt=sub_att,
                        plane=plane,
                        t_submit=t_sub,
                        t_receipt=t_rec,
                    )
                )
        if pending:
            unclosed = [{"node": node, "attempt": att, "t_submit": t_sub} for _, t_sub, node, _, att, _ in pending]
            return None, "unverified_inflight_worker", {
                "task_id": tid,
                "unclosed_submits": unclosed,
            }
    return intervals, None, {}


def _check_i4(
    doc: Dict[str, Any],
    task_ids: Sequence[str],
    deps: Mapping[str, Sequence[str]],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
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
        all_by_task[tid].sort(key=lambda w: w.t_submit)

    t_start = min(impl_by_task[tid][0].t_submit for tid in task_ids)
    impl_done: Dict[str, float] = {tid: max(w.t_receipt for w in impl_by_task[tid]) for tid in task_ids}
    full_done: Dict[str, float] = {tid: max(w.t_receipt for w in all_by_task[tid]) for tid in task_ids}

    waiting_intervals: List[Tuple[float, float]] = []
    for tid in task_ids:
        first_submit = impl_by_task[tid][0].t_submit
        task_deps = deps.get(tid, ())
        if not task_deps:
            ready_at = t_start
        else:
            dep_times: List[float] = []
            for dep in task_deps:
                dep_times.append(full_done[dep] if first_submit >= full_done[dep] else impl_done[dep])
            ready_at = max(dep_times)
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
    idle_eligible_slot_s = 0.0
    eligible_slot_s = 0.0
    active_slot_s = 0.0

    for a, b in zip(boundaries, boundaries[1:]):
        dt = b - a
        if dt <= 0:
            continue
        active_ws = [iv for iv in intervals if iv.t_submit <= a and b <= iv.t_receipt]
        active = len(active_ws)
        planes_now = {iv.plane for iv in active_ws}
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
    if len(peak_planes) < 2:
        return _invariant_result(False, "peak_not_across_planes", evidence)
    if idle_ratio >= MAX_IDLE_SLOT_RATIO:
        return _invariant_result(False, "excessive_idle_slot_seconds", evidence)
    return _invariant_result(True, None, evidence)


def _is_quota_reason(reason: Any) -> bool:
    text = _clean_str(reason)
    if text is None:
        return False
    low = text.lower()
    return any(tok in low for tok in _QUOTA_REASON_TOKENS)


def _next_same_node_submit(
    ev: Mapping[str, Any],
    following_events: Sequence[Mapping[str, Any]],
) -> Optional[Mapping[str, Any]]:
    """Return the first valid subsequent submit event for the same node and role as ev."""
    ev_node = _clean_str(ev.get("node"))
    ev_nt = _clean_str(ev.get("node_type")) or ("review" if _is_review_node(ev) else "implement")
    ev_ts = _parse_ts_seconds(ev.get("timestamp"))
    for later in following_events:
        if later.get("type") != "submit":
            continue
        if later.get("status") not in (None, "submitted") or later.get("state") not in (None, "submitted"):
            continue
        sub_node = _clean_str(later.get("node"))
        sub_nt = _clean_str(later.get("node_type")) or ("review" if _is_review_node(later) else "implement")
        if sub_nt != ev_nt:
            continue
        if ev_node is not None and sub_node is not None and sub_node != ev_node:
            continue
        sub_ts = _parse_ts_seconds(later.get("timestamp"))
        if ev_ts is not None and sub_ts is not None and sub_ts < ev_ts:
            continue
        return later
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
            sub_place = _canonical_plane(later.get("placement")) or _clean_str(later.get("placement"))
            sub_lane = _clean_str(later.get("lane"))
            cand_names = {c for item in quota_excl for c in (_clean_str(item.get("cand")),) if c is not None}
            cand_planes = {p for item in quota_excl for p in (_canonical_plane(item.get("cand")),) if p is not None}
            bare_excl_planes = {
                p
                for item in quota_excl
                for c in (_clean_str(item.get("cand")),)
                if c is not None and c.lower() in _BARE_PLANE_TOKENS
                for p in (_canonical_plane(c),)
                if p is not None
            }
            if sub_lane is not None and sub_lane in cand_names:
                continue
            if sub_place is not None and sub_place in bare_excl_planes:
                continue
            lane_different = sub_lane is not None and sub_lane not in cand_names
            place_different = (
                sub_place is not None
                and sub_place not in cand_planes
                and sub_place not in cand_names
            )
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
            is_pre_quota = (
                etype == "dispatch_failed"
                and ev.get("status") == "pre_submit_failure"
                and (_is_quota_reason(ev.get("reason")) or ev.get("readings_state") == "exhausted")
            ) or (
                etype == "receipt"
                and (
                    ev.get("state") == "before_submit_point"
                    or (ev.get("status") == "backpressure" and ev.get("state") in (None, "before_submit_point"))
                )
                and (_is_quota_reason(ev.get("reason")) or ev.get("readings_state") == "exhausted")
            )
            if not is_pre_quota:
                continue
            failed_lane = _clean_str(ev.get("lane"))
            failed_place = _canonical_plane(ev.get("placement")) or _clean_str(ev.get("placement"))
            later = _next_same_node_submit(ev, evs[idx + 1 :])
            if later is None:
                continue
            sub_lane = _clean_str(later.get("lane"))
            sub_place = _canonical_plane(later.get("placement")) or _clean_str(later.get("placement"))
            same_lane = failed_lane is not None and sub_lane is not None and sub_lane == failed_lane
            diff_lane = failed_lane is not None and sub_lane is not None and sub_lane != failed_lane
            diff_place = failed_place is not None and sub_place is not None and sub_place != failed_place
            if not same_lane and (diff_lane or diff_place):
                fallbacks.append(
                    {
                        "task_id": tid,
                        "kind": "pre_submit_quota_fallback",
                        "failed_lane": failed_lane,
                        "failed_placement": failed_place,
                        "reason": ev.get("reason") or ev.get("readings_state"),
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


def _check_i5(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
    ci_records: Any,
) -> Tuple[Dict[str, Any], Dict[str, float]]:
    """I5: At least one observed zero-quota fallback and every PR CI run <= 300s."""
    fallbacks = _find_zero_quota_fallbacks(task_ids, events_by_task)

    # Map PR numbers from ledger pr_opened/merge events to task IDs.
    pr_to_task: Dict[int, str] = {}
    for tid in task_ids:
        for ev in events_by_task.get(tid, ()):
            if ev.get("type") in ("pr_opened", "merge"):
                pr_num = ev.get("pr_number") if _is_strict_int(ev.get("pr_number")) else ev.get("pr")
                if _is_strict_int(pr_num) and pr_num >= 1:
                    pr_to_task[pr_num] = tid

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

    task_id_set = set(task_ids)
    ci_timestamps: Dict[str, float] = {}
    slow_runs: List[Dict[str, Any]] = []
    failed_runs: List[Dict[str, Any]] = []
    missing_duration_runs: List[int] = []
    duration_mismatches: List[Dict[str, Any]] = []
    max_duration_s = 0.0

    for idx, rec in enumerate(parsed_ci):
        tid = _clean_str(rec.get("task_id"))
        if tid is None:
            pr_num = rec.get("pr_number") if _is_strict_int(rec.get("pr_number")) else rec.get("pr")
            if _is_strict_int(pr_num):
                tid = pr_to_task.get(pr_num)
        if tid is not None and tid not in task_id_set:
            tid = None

        status_raw = _clean_str(rec.get("status")) or _clean_str(rec.get("conclusion"))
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
        if (
            tid is not None
            and ci_done_ts is not None
            and status_raw is not None
            and status_raw.lower() in _PASSING_CI_STATUSES
        ):
            if tid not in ci_timestamps or ci_done_ts > ci_timestamps[tid]:
                ci_timestamps[tid] = ci_done_ts

    missing_ci_tasks = [tid for tid in task_ids if tid not in ci_timestamps]
    evidence = {
        "zero_quota_fallbacks": fallbacks,
        "ci_run_count": len(parsed_ci),
        "max_ci_duration_s": round(max_duration_s, 3),
        "limit_s": MAX_CI_DURATION_S,
        "slow_ci_runs": slow_runs,
        "failed_ci_runs": failed_runs,
        "missing_duration_runs": missing_duration_runs,
        "duration_mismatches": duration_mismatches,
        "missing_ci_tasks": missing_ci_tasks,
    }
    if not fallbacks:
        return _invariant_result(False, "missing_zero_quota_fallback", evidence), ci_timestamps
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


def _check_i6(
    task_ids: Sequence[str],
    events_by_task: Mapping[str, Sequence[Mapping[str, Any]]],
    accepted_receipts: Mapping[str, Optional[Mapping[str, Any]]],
    ci_timestamps: Mapping[str, float],
    deploy_records: Any,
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
    has_included_commits_field = False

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

        if "included_commits" in rec:
            has_included_commits_field = True
            raw_commits = rec["included_commits"]
            if not isinstance(raw_commits, list):
                return _invariant_result(
                    False,
                    "invalid_deploy_records",
                    {"index": idx, "detail": "included_commits must be a list of git SHAs"},
                )
            for raw_c in raw_commits:
                valid_c = _valid_git_sha(raw_c)
                if valid_c is None:
                    return _invariant_result(
                        False,
                        "invalid_deploy_records",
                        {"index": idx, "detail": f"invalid commit SHA in included_commits: {raw_c!r}"},
                    )
                included_commits_all.add(valid_c)

        main_shas.add(main_sha)
        for tid in covered:
            deployed_by_task[tid] = {"main_sha": main_sha, "deployed_at": dep_ts}

    if len(main_shas) != 1:
        return _invariant_result(
            False,
            "multiple_deploy_main_shas",
            {"main_shas": sorted(main_shas)},
        )
    single_main_sha = next(iter(main_shas))

    missing_deploy_tasks = [tid for tid in task_ids if tid not in deployed_by_task]
    if missing_deploy_tasks:
        return _invariant_result(
            False,
            "missing_deploy_task_coverage",
            {"main_sha": single_main_sha, "missing_tasks": missing_deploy_tasks},
        )

    # Extract lifecycle timestamps and merge evidence for all 10 tasks.
    missing_merges: List[str] = []
    commit_mismatches: Dict[str, str] = {}
    missing_timestamps: Dict[str, List[str]] = {}
    non_independent: Dict[str, List[Tuple[str, str, float]]] = {}
    order_violations: Dict[str, List[Dict[str, Any]]] = {}
    timelines: Dict[str, Dict[str, float]] = {}

    for tid in task_ids:
        evs = events_by_task.get(tid, ())
        intake_ts: Optional[float] = None
        review_ts: Optional[float] = None
        pr_ts: Optional[float] = None
        merge_ts: Optional[float] = None
        merge_ev: Optional[Mapping[str, Any]] = None

        for ev in evs:
            etype = ev.get("type")
            ts = _parse_ts_seconds(ev.get("timestamp"))
            if ts is None:
                continue
            if etype in ("handover", "graph_accepted") or (
                etype == "supervisor_message" and ev.get("status") == "planned"
            ):
                if intake_ts is None or ts < intake_ts:
                    intake_ts = ts
            if _is_review_approval(ev):
                if review_ts is None or ts > review_ts:
                    review_ts = ts
            if etype == "pr_opened":
                if pr_ts is None or ts > pr_ts:
                    pr_ts = ts
            if etype == "merge" and ev.get("status") == "merged":
                if merge_ts is None or ts > merge_ts:
                    merge_ts = ts
                    merge_ev = ev

        if merge_ev is None or merge_ts is None:
            missing_merges.append(tid)
        elif has_included_commits_field:
            m_sha = _valid_git_sha(merge_ev.get("commit") or merge_ev.get("sha"))
            if m_sha is not None and m_sha != single_main_sha and m_sha not in included_commits_all:
                commit_mismatches[tid] = m_sha

        write_rec = accepted_receipts.get(tid)
        write_ts = _parse_ts_seconds(write_rec.get("timestamp")) if write_rec is not None else None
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
        "merged_tasks": [tid for tid in task_ids if tid not in missing_merges],
        "missing_merges": missing_merges,
        "commit_mismatches": commit_mismatches,
        "missing_timestamps": missing_timestamps,
        "non_independent_timestamps": non_independent,
        "order_violations": order_violations,
        "timelines": timelines,
    }
    if missing_merges:
        return _invariant_result(False, "missing_merge_evidence", evidence)
    if commit_mismatches:
        return _invariant_result(False, "deploy_commit_mismatch", evidence)
    if missing_timestamps:
        return _invariant_result(False, "missing_lifecycle_timestamp", evidence)
    if order_violations:
        return _invariant_result(False, "invalid_timestamp_order", evidence)
    if non_independent:
        return _invariant_result(False, "non_independent_timestamps", evidence)
    return _invariant_result(True, None, evidence)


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
    """Offline-verify a Wave 4 preregistered manifest and execution evidence against I1..I6."""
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
    task_id_set = set(task_ids)
    task_ids_desc = sorted(task_ids, key=len, reverse=True)

    events, ledger_err, ledger_detail = _load_ledger_events(ledger_path)
    if ledger_err is not None or events is None:
        ledger_fail = _invariant_result(False, ledger_err or "missing_ledger", ledger_detail)
        invariants = {
            "I1": i1_result,
            "I2": dict(ledger_fail),
            "I3": dict(ledger_fail),
            "I4": dict(ledger_fail),
            "I5": dict(ledger_fail),
            "I6": dict(ledger_fail),
        }
        return _finalize_report(manifest_id, schema_version, invariants)

    events_by_task: Dict[str, List[Dict[str, Any]]] = {tid: [] for tid in task_ids}
    for ev in events:
        tid = _event_task_id(ev, task_ids_desc, task_id_set)
        if tid is not None:
            events_by_task[tid].append(ev)

    i2_result = _check_i2(task_ids, events_by_task)
    accepted_receipts = _accepted_impl_receipts(task_ids, events_by_task)
    i3_result = _check_i3(task_ids, accepted_receipts)
    if deps is None:
        i4_result = _invariant_result(False, "invalid_dependency_graph", {"detail": "manifest DAG invalid"})
    else:
        i4_result = _check_i4(doc, task_ids, deps, events_by_task)
    i5_result, ci_timestamps = _check_i5(task_ids, events_by_task, ci_records)
    i6_result = _check_i6(task_ids, events_by_task, accepted_receipts, ci_timestamps, deploy_records)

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
    parser.add_argument("--ci", default=None, metavar="C", help="Path to PR CI records JSON/JSONL")
    parser.add_argument("--deploy", default=None, metavar="D", help="Path to deploy-main records JSON/JSONL")
    args = parser.parse_args(argv)
    report = verify(args.manifest, args.ledger, args.ci, args.deploy)
    print(json.dumps(report, sort_keys=True, indent=2))
    return EXIT_OK if report["ok"] else EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
