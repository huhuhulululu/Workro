"""Dependency batch preparation, execution, preflight, and manifest metadata helpers.

Extracted from ``workro.plan_check`` (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from datetime import datetime, timezone
from functools import partial
import graphlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple

_MISSING = object()
_ORIG_ATTRS: Dict[str, Any] = {}


def _pc_mod():
    """Return the live ``workro.plan_check`` module without creating a top-level import cycle."""
    mod = sys.modules.get("workro.plan_check")
    if mod is not None:
        return mod
    from . import plan_check
    return plan_check


def _pc_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve ``name`` while honoring patches on ``workro.plan_check`` and this submodule."""
    pc_mod = sys.modules.get("workro.plan_check")
    if pc_mod is not None and name in vars(pc_mod):
        pc_val = vars(pc_mod)[name]
        orig = _ORIG_ATTRS.get(name, _MISSING)
        if orig is _MISSING or pc_val is not orig:
            return pc_val
    if name in globals():
        return globals()[name]
    if default is not _MISSING:
        return default
    return getattr(_pc_mod(), name)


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
    from workro import accept as _accept_mod, vm_adapter as _vm_adapter_mod

    accept_mod = _pc_attr("accept", _accept_mod)
    vm_adapter_mod = _pc_attr("vm_adapter", _vm_adapter_mod)
    path_within_owned_files = accept_mod.path_within_owned_files
    valid_vm_verify_commands = vm_adapter_mod.valid_vm_verify_commands
    vm_accept_sha = vm_adapter_mod.vm_accept_sha

    json_mod = _pc_attr("json")
    path_cls = _pc_attr("Path")
    no_dup_pairs = _pc_attr("_no_dup_object_pairs")
    spec_error_label = _pc_attr("_spec_error_label")
    validate_risk = _pc_attr("_validate_risk")
    validate_work_kinds = _pc_attr("_validate_observed_work_kinds")
    validate_est_lines = _pc_attr("_validate_observed_est_lines")
    graph_error = _pc_attr("GraphError")
    normalize_specs = _pc_attr("_normalize_specs")
    toposort_waves_and_cycles = _pc_attr("_toposort_waves_and_cycles")
    effective_spec_cli_level = _pc_attr("_effective_spec_cli_level")
    validate_str_list = _pc_attr("_validate_str_list")
    allowed_batch_paths = _pc_attr("_allowed_batch_paths")
    extract_shared_res = _pc_attr("extract_shared_resources")
    overlap_paths_fn = _pc_attr("overlap_paths")
    checkout_test_imports = _pc_attr("_checkout_test_imports")
    reject_unordered_overlaps = _pc_attr("_reject_unordered_overlaps")
    reject_unmergeable_dependency_bases = _pc_attr("_reject_unmergeable_dependency_bases")
    sys_mod = _pc_attr("sys")

    try:
        specs = [
            (idx, path, json_mod.loads(path_cls(path).read_text(encoding="utf-8"), object_pairs_hook=no_dup_pairs))
            for idx, path in enumerate(paths, 1)
        ]
    except (OSError, UnicodeDecodeError, json_mod.JSONDecodeError):
        return None
    for _, path, spec in specs:
        if isinstance(spec, dict):
            label = spec_error_label(path, spec)
            if "risk" in spec:
                validate_risk(spec["risk"], label)
            if "observed_work_kinds" in spec:
                validate_work_kinds(spec["observed_work_kinds"], label)
            if "observed_est_lines" in spec:
                validate_est_lines(spec["observed_est_lines"], label)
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
            raise graph_error(f"{path}: hard_deps entries require an id and evidence", code="missing_dependency_evidence")
        if not isinstance(spec, dict) or any(not isinstance(spec.get(key), str) or not spec[key].strip()
                for key in (("id",) if spec.get("type") == "vm_accept" else ("id", "task_file", "title"))):
            raise ValueError(f"{path}: expected non-empty id, task_file and title")
        if "placement_constraint" in spec and parse_placement(spec["placement_constraint"])[0] is not None:
            raise ValueError(f"{path}: invalid placement_constraint {spec['placement_constraint']!r}")
        if spec.get("type") != "vm_accept" and "allowed_files" not in spec:
            raise ValueError(f"{path}: missing required field 'allowed_files'")
        entries[spec["id"].strip()] = (idx, path, spec)
    ids, allowed_files, adj = normalize_specs([spec for _, _, spec in specs])
    waves_idx, _, cycles = toposort_waves_and_cycles(ids, adj)
    if cycles:
        conflicts = [{"kind": "dependency_cycle", "cycle": cycle} for cycle in cycles]
        raise graph_error(f"batch conflict: {json_mod.dumps(conflicts)}", code="dependency_cycle")
    waves = [[ids[idx] for idx in wave] for wave in waves_idx]
    deps = {node: tuple(ids[dep] for dep in adj[idx]) for idx, node in enumerate(ids)}
    for node, (_, path, spec) in entries.items():
        if spec.get("type") != "vm_accept":
            continue
        if not valid_vm_verify_commands(spec["verify"]):
            raise ValueError(f"{path}: invalid vm_accept verify commands")
        if effective_spec_cli_level(spec, data_level) != "normal":
            raise ValueError(f"{path}: vm_accept requires normal data_level")
        if "sha" in spec:
            if not vm_accept_sha(spec["sha"]):
                raise ValueError(f"{path}: invalid vm_accept sha")
        else:
            parents = [entries[dep][2] for dep in deps[node]]
            if (len(parents) != 1 or parents[0].get("type") == "vm_accept"
                    or effective_spec_cli_level(parents[0], data_level) != "normal"):
                raise ValueError(f"{path}: vm_accept requires a SHA or one normal implement dependency")

    root = None
    if checkout is not None:
        try:
            root = path_cls(checkout() if callable(checkout) else checkout).resolve(strict=True)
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
            validate_str_list(spec.get("verify", []), path, "verify", allow_empty=False)
        allowed = allowed_batch_paths(raw_files, path, root)
        allowed_by_node[node] = allowed
        try:
            resources[node] = set(extract_shared_res(spec))
        except graph_error as exc:
            raise ValueError(f"{path}: {exc}") from exc
        files[node] = overlap_paths_fn(allowed, resources[node])

    missing_tests: Dict[str, List[str]] = {}
    if root is not None:
        test_imports = checkout_test_imports(root)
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

    reject_unordered_overlaps(deps, waves, files, resources)
    if reject_unmergeable_bases:
        reject_unmergeable_dependency_bases({node: entry[2] for node, entry in entries.items()}, waves)
    if missing_tests:
        companions = [
            f"  companion-test {node}: {', '.join(tests)}"
            for node, tests in sorted(missing_tests.items())
        ]
        print(
            "plan check advisory; unlisted companion tests (not refused):\n" + "\n".join(companions),
            file=sys_mod.stderr,
        )
    for wave in waves:
        validate_wave([(idx, path, {**spec, "hard_deps": []}) for idx, path, spec in (entries[node] for node in wave)], repo)
    return entries, deps


def drive_dependency_batch(
    pool: Any,
    worker: Any,
    entries: Mapping[str, Any],
    deps: Mapping[str, Sequence[str]],
    cap: int,
    history: Any,
    batch: str,
) -> bool:
    """Launch ready specs whose workers return an accepted tip or signal failure."""
    if cap < 1:
        raise ValueError("dependency batch worker cap must be positive")
    graphlib_mod = _pc_attr("graphlib")
    json_mod = _pc_attr("json")
    deque_cls = _pc_attr("deque")
    file_interface_parents = _pc_attr("_file_interface_parents")
    sys_mod = _pc_attr("sys")
    wait_fn = _pc_attr("wait")
    first_completed = _pc_attr("FIRST_COMPLETED")

    sorter = graphlib_mod.TopologicalSorter(deps)
    sorter.prepare()
    events = {node: {"type": "supervisor_message", "graph": batch, "feature": node, "sample_ref": f"{batch}-{entry[0]}"} for node, entry in entries.items()}
    history.append_many([{**event, "status": "planned", "reason": f"depends_on={json_mod.dumps(deps[node])}"} for node, event in events.items()])
    ready: deque[str] = deque_cls(sorter.get_ready())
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
                parents = file_interface_parents(spec)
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
            print(f"[{batch}] skipped {node!r}: {reason}", file=sys_mod.stderr)
            failed[node] = upstream or node
            sorter.done(node)
            ready.extend(sorter.get_ready())
        if not active:
            continue
        done, _pending = wait_fn(active, return_when=first_completed)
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
    from workro import policy as _policy_mod

    policy = _pc_attr("policy", _policy_mod)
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
    from workro import cli as _cli_mod, policy as _policy_mod

    cli = _pc_attr("cli", _cli_mod)
    policy = _pc_attr("policy", _policy_mod)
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
    from workro import policy as _policy_mod

    policy = _pc_attr("policy", _policy_mod)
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
    from workro import cli as _cli_mod, policy as _policy_mod

    cli = _pc_attr("cli", _cli_mod)
    policy = _pc_attr("policy", _policy_mod)
    merged, err_reason, err_msg = policy.load_repo_policy_checked(config_dir=cfg_dir)
    if merged is None:
        raise ValueError(f"{err_reason}: {err_msg}")
    pdec = policy.classify_repo_policy(repo, merged)
    if not pdec.ok:
        raise ValueError(f"{pdec.reason}: {pdec.message}")
    resolved_sd, events = cli._read_ledger_events_readonly(state_dir_path)
    existing = _pc_attr("_existing_run_handover_level")(events, resolved_sd, run_id)
    effective = _pc_attr("_decide_entry_data_level")(pdec.policy_level, cli_data_level, existing, repo=repo, run_id=run_id)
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
    from workro import cli as _cli_mod, policy as _policy_mod

    cli = _pc_attr("cli", _cli_mod)
    policy = _pc_attr("policy", _policy_mod)
    effective_spec_cli_level = _pc_attr("_effective_spec_cli_level")
    existing_run_handover_level = _pc_attr("_existing_run_handover_level")
    decide_entry_data_level = _pc_attr("_decide_entry_data_level")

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
        spec_cli = effective_spec_cli_level(spec, cli_data_level)
        rid = f"{batch}-{index}" if batch else f"entry-{index}"
        is_vm = spec.get("type") == "vm_accept"
        existing = (
            existing_run_handover_level(events, resolved_sd, rid, vm_accept=is_vm)
            if (batch and resolved_sd is not None and events)
            else None
        )
        effective = decide_entry_data_level(
            pdec.policy_level, spec_cli, existing,
            repo=repo, run_id=rid, label=filename, vm_accept=is_vm,
        )
        if effective_levels is not None:
            effective_levels[index] = effective
        spec_cli_levels[index] = spec_cli
    return spec_cli_levels, merged


def run_task_specs(a, raw_argv, levels, driver, run_task, pool_factory, run_json):
    """Validate and run the batch requested by the workro-run CLI."""
    from workro import (
        accept as _accept_mod,
        dispatch as _dispatch_mod,
        engine_pin as _engine_pin_mod,
        exec_local as _exec_local_mod,
        ledger as _ledger_mod,
        policy as _policy_mod,
        route as _route_mod,
    )

    accept = _pc_attr("accept", _accept_mod)
    dispatch = _pc_attr("dispatch", _dispatch_mod)
    engine_pin = _pc_attr("engine_pin", _engine_pin_mod)
    exec_local = _pc_attr("exec_local", _exec_local_mod)
    ledger = _pc_attr("ledger", _ledger_mod)
    policy = _pc_attr("policy", _policy_mod)
    route = _pc_attr("route", _route_mod)

    time_mod = _pc_attr("time")
    os_mod = _pc_attr("os")
    path_cls = _pc_attr("Path")
    argparse_mod = _pc_attr("argparse")
    partial_fn = _pc_attr("partial")
    shlex_mod = _pc_attr("shlex")
    sys_mod = _pc_attr("sys")
    state_dir_fn = _pc_attr("state_dir")
    prepare_batch_fn = _pc_attr("prepare_dependency_batch")
    validate_work_kinds = _pc_attr("_validate_observed_work_kinds")
    validate_est_lines = _pc_attr("_validate_observed_est_lines")
    validate_risk = _pc_attr("_validate_risk")
    spec_error_label = _pc_attr("_spec_error_label")
    preflight_levels_fn = _pc_attr("preflight_batch_data_levels")
    record_manifest_fn = _pc_attr("record_manifest_nodes")
    record_ci_fn = _pc_attr("record_ci_run")
    record_base_fn = _pc_attr("record_task_base")
    drive_batch_fn = _pc_attr("drive_dependency_batch")

    batch = a.run_id or f"run-{time_mod.time_ns()}-{os_mod.getpid()}"
    cfg_dir = policy.resolve_config_dir(a.config_dir).resolve()
    sd = state_dir_fn(cfg_dir, a.state_dir)
    checkout = None

    def fixed_checkout():
        nonlocal checkout
        cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
        if not (path := cfg.repos.get(a.repo)):
            raise ValueError(f"batch: local-exec.json missing repos[{a.repo!r}]")
        checkout = path_cls(path).resolve(strict=True)
        return checkout

    dag = prepare_batch_fn(a.task_spec, a.repo, dispatch.validate_batch_specs,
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
            validate_work_kinds(spec["observed_work_kinds"], filename)
        if "observed_est_lines" in spec:
            validate_est_lines(spec["observed_est_lines"], filename)
        if "risk" in spec:
            validate_risk(spec["risk"], spec_error_label(filename, spec))
    effective_levels: Dict[int, str] = {}
    spec_cli_levels, _ = preflight_levels_fn(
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
        engine_pin.hold_run_lock(path_cls(sd, "batch-locks", batch))
        for index, _, _ in specs:
            task_run_dir = path_cls(sd, "runs", f"{batch}-{index}")
            if task_run_dir.exists():
                engine_pin.hold_run_lock(task_run_dir)
    except engine_pin.EngineStartRefused as exc:
        raise ValueError("engine start check refused: " + str(exc)) from exc
    batch_resume = [str(driver), *accept.driver_resume_args(raw_argv, batch, sd)]
    if dag:
        history = ledger.Ledger(sd)
        manifest_nodes = record_manifest_fn(history, batch, entries, deps)

    def worker(entry, upstream_tip=None):
        index, filename, spec = entry
        rid = f"{batch}-{index}"
        cmd = batch_resume
        try:
            if spec.get("type") == "vm_accept":
                vm_args = argparse_mod.Namespace(**vars(a))
                vm_args.data_level = spec_cli_levels[index]
                vm_args.risk = spec.get("risk", a.risk)
                return dispatch.drive_vm_accept(entry, dag, batch, vm_args, history, run_json)
            args = argparse_mod.Namespace(**vars(a))
            args.task_file = str(path_cls(filename).parent / spec["task_file"])
            args.allowed_file, args.verify, args.title = spec["allowed_files"], spec.get("verify", []), spec["title"]
            args.run_id, args.checkout, args.upstream_tip = rid, checkout, upstream_tip
            if dag:
                task_id = spec["id"].strip()
                args.on_ci_complete = partial_fn(record_ci_fn, history, task_id, manifest_nodes[task_id])
                args.on_base_pinned = partial_fn(record_base_fn, history, batch, task_id)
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
            print(f"[{rid}] Next command: gh pr list --repo {shlex_mod.quote(a.repo)}")
            return tip
        except (Exception, SystemExit) as exc:
            print(f"[{rid}] {filename}: {exc}\n[{rid}] Next command: {shlex_mod.join(batch_resume if dag else cmd)}", file=sys_mod.stderr)
            return False
    with pool_factory(max_workers=min(worker_cap, len(specs))) as pool:
        if dag is None:
            return all(list(pool.map(worker, specs)))
        return drive_batch_fn(pool, worker, entries, deps, worker_cap, history, batch)


def preflight_checkout(
    cfg_dir: str,
    repo: str,
    env: dict[str, str],
    retry_failed=False,
    placement=None,
    data_level=None,
    risk="normal",
    estimate=None,
    owned_files=None,
    repo_policy=None,
    *,
    run_ok,
    fail,
) -> tuple[str, str, str, str, object]:
    from workro import (
        accept as _accept_mod,
        cli as _cli_mod,
        dispatch as _dispatch_mod,
        exec_local as _exec_local_mod,
        orca_probe as _orca_probe_mod,
        route as _route_mod,
    )

    accept = _pc_attr("accept", _accept_mod)
    cli = _pc_attr("cli", _cli_mod)
    dispatch = _pc_attr("dispatch", _dispatch_mod)
    exec_local = _pc_attr("exec_local", _exec_local_mod)
    orca_probe = _pc_attr("orca_probe", _orca_probe_mod)
    route = _pc_attr("route", _route_mod)

    dt_cls = _pc_attr("datetime")
    tz_cls = _pc_attr("timezone")
    os_mod = _pc_attr("os")
    shlex_mod = _pc_attr("shlex")
    sys_mod = _pc_attr("sys")
    path_cls = _pc_attr("Path")
    route_preflight_fn = _pc_attr("_route_checkout_preflight")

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
        decision = route_preflight_fn(route, node, routing_cfg, dt_cls.now(tz_cls.utc).isoformat(), placement)
        # With no readings, these exclusions identify lanes that passed the static routing checks.
        if decision.get("reason") and not any(item["reason"] == "account_reading_missing" or item["reason"].endswith(":reading_stale") for item in decision.get("excluded", ())):
            fail(f"preflight: {dispatch.format_failure_detail(decision, None)}")
    cfg_repo, sel = cfg.repos.get(repo), cfg.repo_selectors.get(repo)
    if not cfg_repo or not os_mod.path.isdir(cfg_repo):
        fail(f"preflight: local-exec.json missing valid repos[{repo!r}]: {cfg_repo!r}")
    if not (pid := orca_probe.extract_repo_project_id(sel)): fail(f"preflight: local-exec.json missing valid repo_selectors[{repo!r}] (expected id:<project_id>)")
    list_cmd = orca_probe.build_repo_list_argv(cfg.orca_cmd)
    repos = (accept.parse_driver_response(run_ok(list_cmd, env, "preflight: orca repo list", shlex_mod.join(list_cmd))).get("result") or {}).get("repos") or []
    match = next((r for r in repos if isinstance(r, dict) and r.get("id") == pid), None)
    if not match or not isinstance(match.get("path"), str) or not match["path"].strip():
        fail(f"preflight: Orca repo {sel} for {repo} not found in orca repo list", shlex_mod.join(list_cmd))
    real_cfg, real_orca = os_mod.path.realpath(cfg_repo), os_mod.path.realpath(match["path"])
    if real_cfg != real_orca: fail(f"preflight: local-exec.json repos[{repo!r}] ({real_cfg}) != Orca registered path ({real_orca})")
    if not cfg.repo_push_urls.get(repo): fail(f"preflight: local-exec.json missing repo_push_urls[{repo!r}]")
    probe_cmd = [sys_mod.executable, str(path_cls(_pc_attr("__file__", __file__)).resolve().parents[2] / "scripts" / "probe_orca.py"), "--config-dir", cfg_dir]
    run_ok(probe_cmd, env, "preflight: probe_orca.py", f"WORKRO_CONFIG_DIR={shlex_mod.quote(cfg_dir)} {shlex_mod.join(probe_cmd)}")
    return cfg.orca_cmd, cfg.git_cmd, real_cfg, cfg.repo_push_urls[repo], cfg.push_credential


def state_dir(config_dir, explicit):
    os_mod = _pc_attr("os")
    path_cls = _pc_attr("Path")
    return os_mod.path.realpath(os_mod.path.expanduser(explicit or os_mod.environ.get("WORKRO_STATE_DIR") or str(path_cls(config_dir, "state"))))


def _read_run_metadata(path):
    from workro import accept as _accept_mod, dispatch as _dispatch_mod

    accept = _pc_attr("accept", _accept_mod)
    dispatch = _pc_attr("dispatch", _dispatch_mod)
    json_mod = _pc_attr("json")
    no_dup_pairs = _pc_attr("_no_dup_object_pairs")
    if accept._has_symlink_component(path):
        raise ValueError("batch metadata path contains a symlink")
    metadata = json_mod.loads(dispatch.read_regular_text(str(path)), object_pairs_hook=no_dup_pairs) if path.exists() else {}
    if not isinstance(metadata, dict):
        raise ValueError("batch metadata must be a JSON object")
    return metadata


def _manifest_metadata(state_dir):
    # Resolve the state dir exactly as Ledger and the driver do, so a symlinked
    # path component (for example macOS /var -> /private/var) reads the same file
    # that record_manifest_nodes wrote. Any refusal to read the metadata raises:
    # silently returning no edges would drop declared ordering (fail open).
    from workro import ledger as _ledger_mod

    ledger = _pc_attr("ledger", _ledger_mod)
    os_mod = _pc_attr("os")
    path_cls = _pc_attr("Path")
    resolved = ledger.resolve_state_dir(os_mod.fspath(state_dir))
    return _pc_attr("_read_run_metadata")(path_cls(resolved, "run-metadata.json"))


def declared_node_order(state_dir, events):
    """Return ``(edges, terminal)`` recorded by a dependency batch in ``state_dir``.

    ``edges`` maps a runtime child node to the runtime parents of its validated
    depends_on edges. ``terminal`` holds runtime nodes whose latest batch status
    is failed or skipped. A missing metadata file means no batch recorded edges;
    unreadable, refused or malformed metadata raises instead of yielding no edges.
    """
    metadata = _pc_attr("_manifest_metadata")(state_dir)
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
    node_re = _pc_attr("_MANIFEST_NODE_RE")
    match = node_re.fullmatch(node) if type(node) is str else None
    return match.group(1) if match else None


def _manifest_batches(node_map):
    """Group a manifest node map by the batch run ID of each runtime node."""
    node_batch_fn = _pc_attr("manifest_node_batch")
    batches: Dict[str, Dict[str, str]] = {}
    for task_id, node in node_map.items():
        run_id = node_batch_fn(node)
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
    from workro import accept as _accept_mod, exec_local as _exec_local_mod

    accept = _pc_attr("accept", _accept_mod)
    exec_local = _pc_attr("exec_local", _exec_local_mod)
    path_cls = _pc_attr("Path")
    read_run_metadata = _pc_attr("_read_run_metadata")
    manifest_batches_fn = _pc_attr("_manifest_batches")
    node_batch_fn = _pc_attr("manifest_node_batch")

    exec_local._validate_identifier(batch, "run_id")
    path = path_cls(history.state_dir, "run-metadata.json")
    node_map = {}
    for manifest_id, entry in entries.items():
        spec = entry[2] if isinstance(entry[2], dict) else {}
        # vm_accept's real ledger node is `{batch}-{index}-vm-accept` (drive_vm_accept).
        suffix = "vm-accept" if spec.get("type") == "vm_accept" else "impl"
        runtime_node = f"{batch}-{entry[0]}-{suffix}"
        exec_local._validate_identifier(runtime_node, "node_id")
        node_map[manifest_id] = runtime_node
    with history.exclusive_lock():
        metadata = read_run_metadata(path)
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
            derived = manifest_batches_fn(existing)
        except ValueError:
            derived = None
        if "manifest_batches" in metadata and metadata["manifest_batches"] != derived:
            raise ValueError("manifest_batches disagrees with manifest_node_map")
        old_edges = metadata.get("node_dependency_edges", {})
        if not isinstance(old_edges, dict):
            raise ValueError("invalid node_dependency_edges in the existing batch metadata")
        recorded = {task: node for task, node in existing.items() if node_batch_fn(node) == batch}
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
            "manifest_batches": manifest_batches_fn(known),
        }
        if edges is not None or "node_dependency_edges" in metadata:
            updates["node_dependency_edges"] = {**old_edges, **(edges or {})}
        accept.write_json(path, {**metadata, **updates})
    return node_map


def record_task_base(history, batch, task_id, base_sha):
    """Append the base commit a batch task's writer starts from to the ledger."""
    from workro import exec_local as _exec_local_mod

    exec_local = _pc_attr("exec_local", _exec_local_mod)
    valid_ci_sha = _pc_attr("_valid_ci_sha")
    time_mod = _pc_attr("time")

    exec_local._validate_identifier(batch, "run_id")
    if type(task_id) is not str or not task_id.strip() or valid_ci_sha(base_sha) != base_sha:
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
            "status": "base_pinned", "sha": base_sha, "timestamp": time_mod.time(),
        })


def pin_task_base(record, base_sha, resolve, fail):
    """Record a dependency batch task's writer base (a full SHA) before dispatch."""
    from workro import exec_local as _exec_local_mod, ledger as _ledger_mod

    exec_local = _pc_attr("exec_local", _exec_local_mod)
    ledger = _pc_attr("ledger", _ledger_mod)
    valid_ci_sha = _pc_attr("_valid_ci_sha")

    if not isinstance(base_sha, str) or not base_sha or base_sha.startswith("-"):
        fail(f"invalid base_sha {base_sha!r}")
    full_base = base_sha if valid_ci_sha(base_sha) == base_sha else resolve()
    try:
        record(full_base)
    except (OSError, ValueError, ledger.LedgerError, exec_local.ExecLocalError) as exc:
        fail(f"record task base: {exc}")


def git_remote_opts(push_url: str, push_cred, env, tmp_dir: str, forbidden: tuple[str, ...]) -> tuple[list[str], dict[str, str], str | None]:
    from workro import accept as _accept_mod

    accept = _pc_attr("accept", _accept_mod)
    path_cls = _pc_attr("Path")
    ceiling = str(path_cls(tmp_dir).parent)
    if push_cred is None:
        return [], {**accept._clean_git_env(), "GIT_CEILING_DIRECTORIES": ceiling}, None
    cred, err = accept.parse_push_credential(push_cred, forbidden_roots=forbidden, push_url=push_url)
    git_env, env_err = (None, err or "invalid_push_credential") if (err or cred is None) else accept._push_git_env(tmp_dir, cred)
    return (["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"], dict(git_env, GIT_CEILING_DIRECTORIES=ceiling), None) if (cred and git_env and not env_err) else ([], env, env_err or "invalid_push_credential")


def import_dependency_base(git_cmd, repo_path, push_url, push_cred, tip, resume, *, run_ok, sh, fail):
    from workro import accept as _accept_mod

    accept = _pc_attr("accept", _accept_mod)
    os_mod = _pc_attr("os")
    tempfile_mod = _pc_attr("tempfile")
    git_remote_opts_fn = _pc_attr("git_remote_opts")

    if accept._normalize_git_sha(tip) != tip or not accept._is_valid_push_url(push_url):
        fail("invalid accepted dependency revision or repository push URL", resume)
    git = [git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os_mod.devnull}"]
    local_git = [*git, "-C", repo_path]
    local_env = accept._clean_git_env()
    if sh([*local_git, "cat-file", "-e", f"{tip}^{{commit}}"], local_env, timeout=15).returncode == 0:
        return
    with tempfile_mod.TemporaryDirectory(prefix="workro-dependency-") as scratch:
        options, remote_env, error = git_remote_opts_fn(push_url, push_cred, {}, scratch, (repo_path, scratch))
        if error:
            fail(f"dependency base fetch: {error}", resume)
        # Fetch from the push URL in a clean repository and import only the
        # accepted object. Leave the configured checkout's branch and HEAD alone.
        run_ok([*git, "init", "-q", "--bare"], remote_env, "dependency base init", resume, cwd=scratch, timeout=15)
        fetch = ["fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance", "--"]
        run_ok([*git, *options, *fetch, push_url, tip], remote_env, "dependency base fetch", resume, cwd=scratch, timeout=30)
        run_ok([*local_git, *fetch, scratch, tip], local_env, "dependency base import", resume, timeout=30)


def resolve_remote_tip(git_cmd: str, push_url: str, push_cred, branch: str, repo_path: str, *, sh, fail) -> str:
    from workro import accept as _accept_mod

    accept = _pc_attr("accept", _accept_mod)
    shlex_mod = _pc_attr("shlex")
    tempfile_mod = _pc_attr("tempfile")
    os_mod = _pc_attr("os")
    git_remote_opts_fn = _pc_attr("git_remote_opts")

    next_ls = accept._redact_error_text(shlex_mod.join([git_cmd, "ls-remote", push_url, f"refs/heads/{branch}"]))
    fail(f"invalid repo_push_urls entry: {push_url!r}", next_ls) if not accept._is_valid_push_url(push_url) else None
    with tempfile_mod.TemporaryDirectory(prefix="workro-lsr-") as tmp_dir:
        cred_args, git_env, cred_err = git_remote_opts_fn(push_url, push_cred, {}, tmp_dir, (repo_path, tmp_dir))
        fail(f"invalid push_credential: {cred_err}", next_ls) if cred_err else None
        ls_to = float(t) if (t := os_mod.environ.get("WORKRO_LS_REMOTE_TIMEOUT_S")) else accept.DEFAULT_CMD_TIMEOUT_S
        p = sh([git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--heads", "--", push_url, f"refs/heads/{branch}"], git_env, cwd=tmp_dir, timeout=ls_to)
        if p.returncode != 0:
            fail(f"git ls-remote {branch} failed: {accept._redact_error_text(p.stderr.strip() or p.stdout.strip() or f'rc={p.returncode}')}", next_ls, p.returncode)
        sha, err, det = accept._parse_ls_remote_heads_strict(p.stdout, branch)
    return sha if (not err and sha) else fail(f"git ls-remote {branch} failed: {accept._redact_error_text(str(det or err))}", next_ls)


_ORIG_ATTRS.update(globals())
