"""Read-only, model-free acceleration probe over injected runtime snapshots.

Evaluates four throughput/acceleration signals without performing network I/O,
file I/O, or subprocess execution:

1. ``single_process_full_suite``: full suite ran single-process on a host with
   ``cpu_count >= 2``.
2. ``merge_queue_batchable``: ``>= 2`` approved, conflict-free PRs waiting to
   merge (suggests one combined-tree full suite plus consecutive merges).
3. ``cloud_cap_below_ready_roots``: ``ready_roots > active_cloud_cap`` while a
   zero-host-CPU cloud plane is healthy with ``>= 50%`` remaining quota
   (suggests ``min(ready_roots, safe_cloud_cap)`` when above ``active_cloud_cap``).
4. ``idle_off_host_plane``: a healthy off-host plane idle ``> 60`` seconds while
   ready tasks exist.

Missing or malformed inputs never produce a guessed healthy or degraded verdict;
they produce a structured finding with ``severity == "unknown"``.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any, Dict, List, Optional, Tuple


SIGNAL_SNAPSHOT = "snapshot"
SIGNAL_SINGLE_PROCESS_SUITE = "single_process_full_suite"
SIGNAL_MERGE_QUEUE_BATCHABLE = "merge_queue_batchable"
SIGNAL_CLOUD_CAP_UNDERUTILIZED = "cloud_cap_below_ready_roots"
SIGNAL_IDLE_OFF_HOST_PLANE = "idle_off_host_plane"

SEVERITY_WARN = "warn"
SEVERITY_UNKNOWN = "unknown"

VALID_PLANES = frozenset({"local", "remote", "vm", "cloud"})
OFF_HOST_PLANES = frozenset({"remote", "vm", "cloud"})

MERGE_QUEUE_MIN_PRS = 2
CLOUD_QUOTA_MIN_PCT = 50.0
OFF_HOST_IDLE_THRESHOLD_S = 60.0

FINDING_KEYS = ("signal", "severity", "detail", "suggestion")


def _finding(signal: str, severity: str, detail: str, suggestion: str) -> Dict[str, str]:
    return {
        "signal": signal,
        "severity": severity,
        "detail": detail,
        "suggestion": suggestion,
    }


def _unknown(signal: str, detail: str, suggestion: str) -> Dict[str, str]:
    return _finding(signal, SEVERITY_UNKNOWN, detail, suggestion)


def _is_bool(value: Any) -> bool:
    return type(value) is bool


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_nonempty_str(value: Any) -> bool:
    return type(value) is str and bool(value.strip())


def _format_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _probe_single_process_suite(snapshot: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    suite = snapshot.get("suite")
    if not isinstance(suite, Mapping):
        return _unknown(
            SIGNAL_SINGLE_PROCESS_SUITE,
            "missing or malformed 'suite' mapping",
            "provide snapshot['suite'] with boolean full_suite and positive integers workers and cpu_count",
        )

    full_suite = suite.get("full_suite")
    workers = suite.get("workers")
    cpu_count = suite.get("cpu_count")

    if not _is_bool(full_suite):
        return _unknown(
            SIGNAL_SINGLE_PROCESS_SUITE,
            "missing or malformed suite.full_suite (expected bool)",
            "provide boolean suite.full_suite indicating whether a full suite ran",
        )
    if not _is_int(workers) or workers < 1:
        return _unknown(
            SIGNAL_SINGLE_PROCESS_SUITE,
            "missing or malformed suite.workers (expected integer >= 1)",
            "provide integer suite.workers >= 1",
        )
    if not _is_int(cpu_count) or cpu_count < 1:
        return _unknown(
            SIGNAL_SINGLE_PROCESS_SUITE,
            "missing or malformed suite.cpu_count (expected integer >= 1)",
            "provide integer suite.cpu_count >= 1",
        )

    if full_suite and workers == 1 and cpu_count >= 2:
        return _finding(
            SIGNAL_SINGLE_PROCESS_SUITE,
            SEVERITY_WARN,
            f"full suite ran single-process (workers=1) while cpu_count={cpu_count}",
            f"run scripts/ci/run-full-suite.sh (or pytest -n {cpu_count} --dist loadfile) to use {cpu_count} CPUs",
        )
    return None


def _probe_merge_queue(snapshot: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    if "merge_queue" not in snapshot:
        return _unknown(
            SIGNAL_MERGE_QUEUE_BATCHABLE,
            "missing 'merge_queue' list",
            "provide snapshot['merge_queue'] as a list of PR objects with id, approved, conflict_free, and waiting_to_merge",
        )
    raw_prs = snapshot["merge_queue"]
    if type(raw_prs) is not list:
        return _unknown(
            SIGNAL_MERGE_QUEUE_BATCHABLE,
            "malformed 'merge_queue' (expected list)",
            "provide snapshot['merge_queue'] as a list of PR objects",
        )

    eligible_ids: List[str] = []
    seen_ids = set()
    for idx, entry in enumerate(raw_prs):
        if not isinstance(entry, Mapping):
            return _unknown(
                SIGNAL_MERGE_QUEUE_BATCHABLE,
                f"malformed merge_queue[{idx}] (expected mapping)",
                "each merge_queue item must be a mapping with id, approved, conflict_free, and waiting_to_merge",
            )
        pr_id = entry.get("id")
        if _is_int(pr_id) and pr_id >= 1:
            norm_id = f"#{pr_id}"
        elif _is_nonempty_str(pr_id):
            norm_id = pr_id.strip()
        else:
            return _unknown(
                SIGNAL_MERGE_QUEUE_BATCHABLE,
                f"missing or malformed merge_queue[{idx}].id",
                "provide a non-empty string or positive integer id for every PR in merge_queue",
            )
        if norm_id in seen_ids:
            return _unknown(
                SIGNAL_MERGE_QUEUE_BATCHABLE,
                f"duplicate PR id {norm_id!r} in merge_queue",
                "deduplicate merge_queue entries by PR id",
            )
        seen_ids.add(norm_id)

        approved = entry.get("approved")
        conflict_free = entry.get("conflict_free")
        waiting = entry.get("waiting_to_merge")
        if not _is_bool(approved) or not _is_bool(conflict_free) or not _is_bool(waiting):
            return _unknown(
                SIGNAL_MERGE_QUEUE_BATCHABLE,
                f"missing or malformed boolean flags on merge_queue[{idx}] ({norm_id})",
                "provide boolean approved, conflict_free, and waiting_to_merge on every PR in merge_queue",
            )
        if approved and conflict_free and waiting:
            eligible_ids.append(norm_id)

    if len(eligible_ids) >= MERGE_QUEUE_MIN_PRS:
        ordered = ", ".join(sorted(eligible_ids))
        return _finding(
            SIGNAL_MERGE_QUEUE_BATCHABLE,
            SEVERITY_WARN,
            f"{len(eligible_ids)} approved, conflict-free PRs waiting to merge ({ordered})",
            "run one combined-tree full suite across the batch, then perform consecutive merges",
        )
    return None


def _parse_planes(snapshot: Mapping[str, Any]) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    if "planes" not in snapshot:
        return None, "missing 'planes' list"
    raw_planes = snapshot["planes"]
    if type(raw_planes) is not list:
        return None, "malformed 'planes' (expected list)"

    parsed: List[Dict[str, Any]] = []
    seen_names = set()
    for idx, entry in enumerate(raw_planes):
        if not isinstance(entry, Mapping):
            return None, f"malformed planes[{idx}] (expected mapping)"

        name = entry.get("name")
        if not _is_nonempty_str(name):
            return None, f"missing or malformed planes[{idx}].name"
        norm_name = name.strip()
        if norm_name in seen_names:
            return None, f"duplicate plane name {norm_name!r} in planes"
        seen_names.add(norm_name)

        plane_kind = entry.get("plane")
        if type(plane_kind) is not str or plane_kind not in VALID_PLANES:
            return None, f"missing or malformed planes[{idx}].plane for {norm_name!r}"

        healthy = entry.get("healthy")
        if not _is_bool(healthy):
            return None, f"missing or malformed planes[{idx}].healthy for {norm_name!r}"

        zero_host_cpu = entry.get("zero_host_cpu")
        if zero_host_cpu is not None and not _is_bool(zero_host_cpu):
            return None, f"malformed planes[{idx}].zero_host_cpu for {norm_name!r}"
        if plane_kind == "local" and zero_host_cpu is True:
            return None, f"invalid zero_host_cpu=True on local plane {norm_name!r}"

        quota = entry.get("quota_remaining_pct")
        if quota is not None:
            if not _is_finite_number(quota) or quota < 0 or quota > 100:
                return None, f"malformed planes[{idx}].quota_remaining_pct for {norm_name!r}"

        idle_present = "idle_seconds" in entry
        idle_seconds = entry.get("idle_seconds")
        if idle_seconds is not None:
            if not _is_finite_number(idle_seconds) or idle_seconds < 0:
                return None, f"malformed planes[{idx}].idle_seconds for {norm_name!r}"

        parsed.append(
            {
                "name": norm_name,
                "plane": plane_kind,
                "healthy": healthy,
                "zero_host_cpu": zero_host_cpu,
                "quota_remaining_pct": float(quota) if quota is not None else None,
                "idle_seconds": float(idle_seconds) if idle_seconds is not None else None,
                "idle_seconds_present": idle_present,
            }
        )
    return parsed, None


def _probe_cloud_cap(
    snapshot: Mapping[str, Any],
    planes: Optional[List[Dict[str, Any]]],
    planes_error: Optional[str],
) -> Optional[Dict[str, str]]:
    tasks = snapshot.get("tasks")
    if not isinstance(tasks, Mapping):
        return _unknown(
            SIGNAL_CLOUD_CAP_UNDERUTILIZED,
            "missing or malformed 'tasks' mapping",
            "provide snapshot['tasks'] with non-negative integers ready_roots, active_cloud_cap, and safe_cloud_cap",
        )

    ready_roots = tasks.get("ready_roots")
    active_cloud_cap = tasks.get("active_cloud_cap")
    safe_cloud_cap = tasks.get("safe_cloud_cap")
    for field_name, value in (
        ("ready_roots", ready_roots),
        ("active_cloud_cap", active_cloud_cap),
        ("safe_cloud_cap", safe_cloud_cap),
    ):
        if not _is_int(value) or value < 0:
            return _unknown(
                SIGNAL_CLOUD_CAP_UNDERUTILIZED,
                f"missing or malformed tasks.{field_name} (expected integer >= 0)",
                f"provide non-negative integer tasks.{field_name}",
            )

    if planes_error is not None or planes is None:
        return _unknown(
            SIGNAL_CLOUD_CAP_UNDERUTILIZED,
            planes_error or "missing 'planes' list",
            "provide valid snapshot['planes'] entries with name, plane, healthy, zero_host_cpu, and quota_remaining_pct",
        )

    qualifying: List[Tuple[str, float]] = []
    for entry in planes:
        if entry["plane"] != "cloud":
            continue
        if entry["zero_host_cpu"] is None:
            return _unknown(
                SIGNAL_CLOUD_CAP_UNDERUTILIZED,
                f"missing zero_host_cpu on cloud plane {entry['name']!r}",
                "provide boolean zero_host_cpu on every cloud plane",
            )
        if not entry["zero_host_cpu"]:
            continue
        if not entry["healthy"]:
            continue
        if entry["quota_remaining_pct"] is None:
            return _unknown(
                SIGNAL_CLOUD_CAP_UNDERUTILIZED,
                f"missing quota_remaining_pct on healthy zero-host-CPU cloud plane {entry['name']!r}",
                "provide quota_remaining_pct (0..100) for every healthy zero-host-CPU cloud plane",
            )
        if entry["quota_remaining_pct"] >= CLOUD_QUOTA_MIN_PCT:
            qualifying.append((entry["name"], entry["quota_remaining_pct"]))

    suggested_cap = min(ready_roots, safe_cloud_cap)
    if ready_roots > active_cloud_cap and suggested_cap > active_cloud_cap and qualifying:
        qualifying.sort(key=lambda item: item[0])
        plane_desc = ", ".join(
            f"{name} ({_format_number(pct)}% quota)" for name, pct in qualifying
        )
        return _finding(
            SIGNAL_CLOUD_CAP_UNDERUTILIZED,
            SEVERITY_WARN,
            (
                f"ready_roots={ready_roots} exceeds active_cloud_cap={active_cloud_cap} "
                f"while healthy zero-host-CPU cloud plane(s) have >= 50% quota: {plane_desc}"
            ),
            (
                f"raise active_cloud_cap to {suggested_cap} "
                f"(min(ready_roots={ready_roots}, safe_cloud_cap={safe_cloud_cap}))"
            ),
        )
    return None


def _probe_idle_off_host(
    snapshot: Mapping[str, Any],
    planes: Optional[List[Dict[str, Any]]],
    planes_error: Optional[str],
) -> Optional[Dict[str, str]]:
    tasks = snapshot.get("tasks")
    if not isinstance(tasks, Mapping):
        return _unknown(
            SIGNAL_IDLE_OFF_HOST_PLANE,
            "missing or malformed 'tasks' mapping",
            "provide snapshot['tasks'] with non-negative integer ready_tasks",
        )

    ready_tasks = tasks.get("ready_tasks")
    if not _is_int(ready_tasks) or ready_tasks < 0:
        return _unknown(
            SIGNAL_IDLE_OFF_HOST_PLANE,
            "missing or malformed tasks.ready_tasks (expected integer >= 0)",
            "provide non-negative integer tasks.ready_tasks",
        )

    if planes_error is not None or planes is None:
        return _unknown(
            SIGNAL_IDLE_OFF_HOST_PLANE,
            planes_error or "missing 'planes' list",
            "provide valid snapshot['planes'] entries with name, plane, healthy, and idle_seconds",
        )

    idle_planes: List[Tuple[str, float]] = []
    for entry in planes:
        if entry["plane"] not in OFF_HOST_PLANES:
            continue
        if not entry["healthy"]:
            continue
        if not entry["idle_seconds_present"]:
            return _unknown(
                SIGNAL_IDLE_OFF_HOST_PLANE,
                f"missing idle_seconds on healthy off-host plane {entry['name']!r}",
                "provide non-negative idle_seconds for every healthy off-host plane",
            )
        if entry["idle_seconds"] is None:
            continue
        if entry["idle_seconds"] > OFF_HOST_IDLE_THRESHOLD_S:
            idle_planes.append((entry["name"], entry["idle_seconds"]))

    if ready_tasks > 0 and idle_planes:
        idle_planes.sort(key=lambda item: item[0])
        plane_desc = ", ".join(
            f"{name} ({_format_number(secs)}s)" for name, secs in idle_planes
        )
        return _finding(
            SIGNAL_IDLE_OFF_HOST_PLANE,
            SEVERITY_WARN,
            f"healthy off-host plane(s) idle > 60s with ready_tasks={ready_tasks}: {plane_desc}",
            "dispatch ready tasks to idle healthy off-host plane(s) or inspect routing/capacity gates holding them back",
        )
    return None


def probe(snapshot: Any) -> List[Dict[str, str]]:
    """Inspect an injected snapshot and return structured acceleration findings.

    Returns an empty list when all four signals are valid and healthy.
    Returns findings with ``severity == "unknown"`` whenever required inputs
    are missing or malformed rather than guessing.
    """
    if not isinstance(snapshot, Mapping):
        return [
            _unknown(
                SIGNAL_SNAPSHOT,
                "malformed snapshot (expected mapping)",
                "pass a snapshot mapping containing suite, merge_queue, tasks, and planes",
            )
        ]

    planes, planes_error = _parse_planes(snapshot)

    findings: List[Dict[str, str]] = []
    for item in (
        _probe_single_process_suite(snapshot),
        _probe_merge_queue(snapshot),
        _probe_cloud_cap(snapshot, planes, planes_error),
        _probe_idle_off_host(snapshot, planes, planes_error),
    ):
        if item is not None:
            findings.append(item)
    return findings
