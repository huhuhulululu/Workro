"""Check parallel safety and dependency evidence in Workro task specs.

Each depends_on (alias hard_deps) entry has the form
{"id": producer, "evidence": {"kind": kind, "ref": ref}}.
Interfaces are declared in owned_interfaces and consumed via imports or reads.
File refs are literal paths covered by the producer's allowed_files and listed
in the consumer's reads or imports. Resource refs use shared_resources kind:name.
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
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
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from workro import schema
from workro.plan_batch import (  # noqa: F401 - backwards-compatible re-exports
    _MANIFEST_NODE_RE,
    _decide_entry_data_level,
    _effective_spec_cli_level,
    _existing_run_handover_level,
    _manifest_batches,
    _manifest_metadata,
    _read_run_metadata,
    decide_run_data_level,
    declared_node_order,
    drive_dependency_batch,
    git_remote_opts,
    import_dependency_base,
    manifest_node_batch,
    pin_task_base,
    preflight_batch_data_levels,
    preflight_checkout,
    prepare_dependency_batch,
    record_manifest_nodes,
    record_task_base,
    resolve_remote_tip,
    run_task_specs,
    state_dir,
)
from workro.plan_ci import (  # noqa: F401 - backwards-compatible re-exports
    DEFAULT_GH_CMD_TIMEOUT_S,
    DEFAULT_PR_CI_POLL_S,
    DEFAULT_PR_CI_WAIT_S,
    _GH_RUN_JSON_FIELDS,
    _PASSING_CI_CONCLUSIONS,
    _PR_CI_SHA_RE,
    _PR_POS_INT_RE,
    _is_valid_ci_run_id,
    _parse_ci_pr_number,
    _parse_ci_ts,
    _select_completed_gh_ci_run,
    _valid_ci_sha,
    merge_and_record_ci,
    observe_pr_ci_run,
    record_ci_run,
)
from workro.scheduler_graph import GraphError, _shared_overlap, extract_shared_resources
from workro.verify_suggest import (  # noqa: F401 - backwards-compatible re-exports
    VERIFY_MISSING_PYTHONPATH_SRC,
    _BIN_PATH_RE,
    _MAX_CONFIG_READ_BYTES,
    _NODE_SCRIPT_SHELL_META_RE,
    _NODE_SKIP_DIRS,
    _NODE_SOURCE_EXTS,
    _NODE_TEST_EXTS,
    _PLAIN_JEST_SCRIPTS,
    _PLAIN_VITEST_SCRIPTS,
    _PYTEST_CONFIG_FILES,
    _PYTEST_LONG_VALUE_OPTS,
    _PYTEST_SHORT_BOOL_OPTS,
    _PYTEST_SHORT_VALUE_OPTS,
    _PYTHON_MANIFESTS,
    _SAFE_VERIFY_PATH_RE,
    _SAFE_XCODE_NAME_RE,
    _SHELL_CONTROL_TOKENS,
    _SWIFT_DECL_KEYWORDS,
    _SWIFT_DECL_MODIFIERS,
    _SWIFT_IDENT_RE,
    _SWIFT_NON_TYPE_AFTER_CLASS,
    _SWIFT_SOURCE_EXTS,
    _SWIFT_TEST_ATTR_RE,
    _SWIFT_TEST_FUNC_RE,
    _TOML_BARE_KEY_RE,
    _TOML_ESCAPES,
    _VENV_DIR_SEGMENTS,
    _VERIFY_ENV_WORD_RE,
    _VERIFY_PYTEST_RE,
    _VERIFY_PYTHON_RE,
    _WORKRO_TEST_MOD_RE,
    _ancestor_dirs,
    _bin_script_workro_sources,
    _checkout_bin_scripts,
    _checkout_extra_test_imports,
    _checkout_has_python_layout,
    _checkout_has_python_src,
    _checkout_pytest_dir_has_pythonpath,
    _checkout_pytest_has_pythonpath_for_targets,
    _checkout_pytest_info,
    _checkout_test_imports,
    _common_ancestor_dir,
    _ensure_toml_table,
    _extract_swift_test_types,
    _find_node_companion_tests,
    _find_xcode_scheme,
    _git_base_explicit_pytest_config_has_pythonpath,
    _git_base_has_editable_python_package,
    _git_base_has_python_src,
    _git_base_pytest_dir_has_pythonpath,
    _git_base_pytest_has_pythonpath_for_targets,
    _git_base_target_start_dir,
    _imported_source_paths,
    _inspect_pytest_config,
    _is_js_test_file,
    _is_node_relevant_path,
    _is_pytest_test_file,
    _is_python_relevant_path,
    _is_safe_verify_arg_path,
    _is_swift_relevant_path,
    _is_venv_pytest_command,
    _normalize_py_path,
    _normalize_pytest_target,
    _normalize_pythonpath_dir,
    _normalize_repo_path,
    _parse_pytest_config_overrides,
    _parse_python_test_verify,
    _parse_swift_decl_header,
    _parse_swift_package_test_targets,
    _parse_swift_simple_string_literal,
    _parse_toml,
    _parse_toml_subset,
    _plain_node_test_script_runner,
    _pyproject_declares_pytest,
    _pyproject_pytest_ini_options,
    _pytest_candidate_has_pythonpath,
    _pythonpath_entries_include,
    _read_safe_checkout_text,
    _referenced_bin_scripts,
    _req_names_pytest,
    _resolve_checkout_dir,
    _safe_checkout_dir,
    _safe_checkout_file,
    _safe_top_level_xcodeprojs,
    _set_toml_path,
    _split_swift_call_args,
    _strip_swift_comments,
    _suggest_node_verify,
    _suggest_swift_verify,
    _suggest_targeted_verify_from_index,
    _swift_verified_target_for_path,
    _test_path_to_module,
    _tokenize_swift_decl_header,
    check_verify_commands,
    suggest_targeted_verify,
)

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


def _route_checkout_preflight(
    route_mod: Any,
    node: Mapping[str, Any],
    routing_cfg: Mapping[str, Any],
    now_iso: str,
    placement: Any,
) -> Dict[str, Any]:
    return route_mod.route(
        node,
        routing_cfg,
        {},
        now_iso,
        placement_constraint=placement,
        static_preflight=True,
    )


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



_VERIFY_PROG_NAME_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
_KNOWN_NON_LOCAL_PLACEMENTS = frozenset({
    "agy_cloud",
    "agy_native_cloud",
    "claude_cloud",
    "codex_cloud",
    "cursor_cloud",
    "vm_free",
    "vm_pro",
})


def _should_check_local_verify_path(
    task: Mapping[str, Any],
    *,
    local_only: Optional[bool],
    route_mod: Any,
) -> bool:
    """Return True when verify command programs must exist on local PATH (fail-closed default)."""
    if local_only is True:
        return True
    if task.get("data_level") in ("local_only", "phi"):
        return True
    placement = task.get("placement_constraint")
    parsed_placement: Optional[Tuple[str, Any]] = None
    if isinstance(placement, str) and placement:
        err, parsed = route_mod.parse_run_placement_constraint(placement)
        if err is None and parsed is not None:
            parsed_placement = parsed
    if parsed_placement is not None and parsed_placement[0] == "placement" and parsed_placement[1] == "local":
        return True
    if local_only is False:
        return False
    if parsed_placement is not None:
        kind, val = parsed_placement
        target = val[1] if kind == "agent_placement" else val if kind in ("placement", "auto") else None
        if target in _KNOWN_NON_LOCAL_PLACEMENTS:
            return False
    return True


def _validate_task_verify_commands(
    task_id: str,
    verify: Sequence[str],
    *,
    check_local_path: bool = True,
) -> None:
    """Apply the same trusted verify parser the drive uses at accept preflight."""
    from workro.accept_scope import _parse_command_sequence, _parse_policy_command

    for pos, cmd in enumerate(verify, start=1):
        _, err = _parse_command_sequence([cmd])
        if err is not None:
            raise ValueError(
                f"{task_id}: verify command at position {pos} rejected ({err}); "
                "a plain command is required without pipes, redirects, shell variables, or command chains"
            )
        if not check_local_path:
            continue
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
    local_only: Optional[bool] = None,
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
    if local_only is not None and type(local_only) is not bool:
        raise ValueError("local_only must be a bool or None")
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
            check_local_path = _should_check_local_verify_path(
                task,
                local_only=local_only,
                route_mod=route,
            )
            _validate_task_verify_commands(task_id, verify, check_local_path=check_local_path)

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
    waves_idx, blocked, cycles = _toposort_waves_and_cycles(task_ids, raw_adj)
    if cycles or blocked:
        raise GraphError(f"dependency cycle: {json.dumps(cycles)}", code="dependency_cycle")

    ids, _, adj = _normalize_specs(emitted_specs)
    deps = {node: tuple(ids[dep] for dep in adj[idx]) for idx, node in enumerate(ids)}
    waves = [[ids[idx] for idx in wave] for wave in waves_idx]
    files = {node: overlap_paths(allowed_by_id[node], resources_by_id[node]) for node in ids}
    _reject_unordered_overlaps(deps, waves, files, resources_by_id)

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
