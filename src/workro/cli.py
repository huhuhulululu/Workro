"""Workro command line entry point."""
import argparse
from collections.abc import Mapping
import contextlib
import dataclasses
import fcntl
import hashlib
import importlib
import inspect
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import sys
import time
from datetime import datetime, timezone

from . import __version__
from .ledger import Ledger, LedgerError
from . import policy as workro_policy
from .policy import ConfigFileError, _stricter_data_level, read_optional_config_object, resolve_config_dir
from .model_lineage import infer_family_from_model
from .types import VALID_FAMILIES
from .scheduler_graph import HIGH_RISK_REVIEW_ROLES, GraphError
from .schema import BOOLEAN, INTEGER, NODE, NODE_DATA, NODE_STAGE, OBSERVED_EST_LINES_SCHEMA, OBSERVED_WORK_KINDS_SCHEMA, TASK_SIZE, TEXT, validate

# Modules that only some commands use, by their name in this module. Importing cli loads none of them.
# __getattr__ serves readers of cli.<name>. It does not serve a plain name inside a function here:
# each function imports what it uses or resolves monkeypatchable attributes via _lazy_attr.
_COMMAND_MODULES = {
    "delivery": "delivery", "deploy_hosts": "deploy_hosts", "engine_checkout": "engine_checkout",
    "engine_pin": "engine_pin", "entry": "entry", "entry_bot_repo": "entry_bot_repo",
    "entry_handoff": "entry_handoff", "entry_parts": "entry_parts", "entry_ship": "entry_ship",
    "entry_wait": "entry_wait", "gateway_usage": "gateway_usage", "host_busy": "host_busy",
    "host_reservations": "host_reservations", "keyallow": "keyallow", "notify": "notify",
    "plane_status": "plane_status", "readings": "readings", "ship": "ship",
    "signature_request": "signature_request", "workro_dispatch": "dispatch",
    "entry_branches": "entry_branches", "entry_sweep": "entry_sweep",
    "workro_doctor": "doctor", "workro_lane_probe": "lane_probe", "workro_plan_check": "plan_check",
    "workro_route": "route", "rework_writer": "rework_writer", "cursor_cloud": "cursor_cloud",
    "orca_remote": "orca_remote", "remote_dispatch": "remote_dispatch", "vm_adapter": "vm_adapter",
    "intake_split": "intake_split", "split_worker": "split_worker",
}

_LAZY_SYMBOLS = {
    "_lanes_burned_by_events": ("dispatch", "failed_lanes"),
    "_LedgerReadError": ("accept_core", "_LedgerReadError"),
    "_LocalDecisionLedger": ("accept_core", "_LocalDecisionLedger"),
    "_redact_error_text": ("accept_core", "_redact_error_text"),
    "unknown_submitted_nodes": ("host_reservations", "unknown_submitted_nodes"),
    "_valid_family": ("route", "_valid_family"),
    "load_config": ("route", "load_config"),
    "parse_repo_policy": ("route", "parse_repo_policy"),
    "parse_run_placement_constraint": ("route", "parse_run_placement_constraint"),
    "route_node": ("route", "route"),
    "Scheduler": ("scheduler", "Scheduler"),
    "replay_lineage": ("scheduler", "replay_lineage"),
    "review_exclusion_order": ("scheduler", "review_exclusion_order"),
}


def __getattr__(name):
    if name in _COMMAND_MODULES:
        value = importlib.import_module(f".{_COMMAND_MODULES[name]}", __package__)
    elif name in _LAZY_SYMBOLS:
        mod_name, attr_name = _LAZY_SYMBOLS[name]
        value = getattr(importlib.import_module(f".{mod_name}", __package__), attr_name)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def _lazy_attr(name):
    """Resolve a lazily-loaded module or symbol while honouring unittest.mock patches on cli."""
    return globals()[name] if name in globals() else __getattr__(name)


def _load_command_modules():
    for module in _COMMAND_MODULES.values():
        importlib.import_module(f".{module}", __package__)


_TEXT_LIST = {"type": "list", "item": TEXT}
_STAGE_LIST = {"type": "list", "item": NODE_STAGE, "min": 1}
_SOURCE_SCHEMA = {"type": "dict", "keys": {"plan_sha256": TEXT, "approval": TEXT}}
WRITER_SCHEMA = {"type": "dict", "keys": {}, "optional": {"actual_family": TEXT, "verified": BOOLEAN, "verified_by": TEXT, "status": TEXT}}
RISK_SCHEMA = {"type": "str", "enum": {"small", "normal", "high"}}
REVIEW_ROLE_SCHEMA = {"type": "str", "enum": set(HIGH_RISK_REVIEW_ROLES)}
_SPLIT_ITEM_OPTIONAL = {
    "hard_deps": _TEXT_LIST, "owned_files": _TEXT_LIST, "required_checks": _TEXT_LIST,
    "risk": RISK_SCHEMA, "review_role": REVIEW_ROLE_SCHEMA, "mainline": TEXT, "graph": TEXT,
    "feature": TEXT, "review_of": TEXT, "base_sha": TEXT, "stages": _STAGE_LIST, "stage": TEXT,
    "writer": WRITER_SCHEMA, "source": _SOURCE_SCHEMA,
    "size": {"type": "dict", "keys": {}, "optional": {"estimate_lines": INTEGER, "budget_lines": INTEGER, "reuses": _TEXT_LIST}},
    "data": {"type": "dict", "keys": {}, "optional": {"no_model_read": _TEXT_LIST, "repo_class": TEXT, "task_local_only": BOOLEAN}},
}
HANDOVER = {
    "type": "dict",
    "keys": {
        "item_ref": TEXT, "repo": TEXT, "acceptance": NODE["optional"]["acceptance"], "handed_at": TEXT,
        "kind": {"type": "str", "enum": {"review", "implement", "diagnose", "vm_accept"}},
        "data_level": NODE["optional"]["data_level"],
    },
    "optional": {
        "est_lines": INTEGER,
        "observed_work_kinds": OBSERVED_WORK_KINDS_SCHEMA,
        "observed_est_lines": OBSERVED_EST_LINES_SCHEMA,
        "risk_tier": RISK_SCHEMA, "review_role": REVIEW_ROLE_SCHEMA, "source": _SOURCE_SCHEMA, "writer": WRITER_SCHEMA,
        "writer_node": {"type": "dict", "keys": {"id": TEXT, "type": {"type": "str", "enum": {"implement"}}, "risk": RISK_SCHEMA, "actual_family": TEXT, "mainline": TEXT}},
        "owned_files": _TEXT_LIST, "required_checks": _TEXT_LIST, "stages": _STAGE_LIST, "stage": TEXT, "base_sha": TEXT,
        "draft_split": {"type": "list", "min": 1, "item": {"type": "dict", "keys": {"id": TEXT, "type": TEXT}, "optional": _SPLIT_ITEM_OPTIONAL}},
    },
}

_NODE_ALLOWED_KEYS = frozenset(NODE["keys"]) | frozenset(NODE["optional"])
_NODE_DATA_KEYS = frozenset(NODE_DATA["keys"])
_SPLIT_NODE_SCHEMA = HANDOVER["optional"]["draft_split"]["item"]
_SCHEDULER_ONLY_NODE_KEYS = (
    frozenset(_SPLIT_NODE_SCHEMA["keys"]) | frozenset(_SPLIT_NODE_SCHEMA["optional"])
) - _NODE_ALLOWED_KEYS
_SPLIT_SIZE_SCHEMA = _SPLIT_NODE_SCHEMA["optional"]["size"]
_TASK_SIZE_ALLOWED_KEYS = frozenset(TASK_SIZE["keys"]) | frozenset(TASK_SIZE.get("optional", ()))


class _CliArgError(ValueError):
    """Structured CLI argument error emitted as JSON."""


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise _CliArgError(message)


def _emit(obj):
    print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _ascii(obj, *, sort=False):
    return json.dumps(obj, sort_keys=sort, ensure_ascii=True, separators=(",", ":"))


def _copy_present(dest, src, keys):
    dest.update({key: src[key] for key in keys if key in src})
    return dest


def _id_set(raw_nodes):
    return {str(raw["id"]) for raw in (raw_nodes or ()) if isinstance(raw, dict) and isinstance(raw.get("id"), str)}


def _family_error_code(events, writer_id):
    from . import dispatch as workro_dispatch
    state = workro_dispatch.replay_ledger_nodes(events).get(writer_id)
    if state and not state["unknown_submitted"]: return state.get("completed_family_error")
    return None


def _collect_row(node_id, status, outcome, collected, reason, source=None, retryable=None):
    from . import cursor_cloud
    keys = ("task_id", "terminal", "branch", "commit", "exit_code", "reason")
    if source is None: vals = (None, None, None, None, None, reason)
    else: vals = (source.task_id, getattr(source, "terminal", getattr(source, "dispatch_id", None)), source.branch, source.commit, source.exit_code, source.reason)
    row = {"collected": collected, "status": status, "outcome": outcome, "node_id": node_id, **dict(zip(keys, vals))}
    if isinstance(source, cursor_cloud.CloudReviewCollectResult):
        row["verdict"] = source.verdict
        row["approved"] = source.approved
        if source.findings is not None:
            row["findings"] = list(source.findings)
        if source.detail is not None:
            row["detail"] = source.detail
        if source.report_path is not None:
            row["report_path"] = source.report_path
    return {"retryable": retryable, **row} if retryable is not None else row


ORCA_SESSION_ENV = ("ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN")
_ORCA_WORKER_START_ENTRY = "orca orchestration worker-start"


def _resolve_local_orca_cmd(config_dir, environ):
    try:
        doc = read_optional_config_object(resolve_config_dir(config_dir) / "local-exec.json")
    except ConfigFileError:
        doc = {}
    entries = doc.get("entries") if isinstance(doc, dict) and isinstance(doc.get("entries"), dict) else {}
    cmd = entries.get("orca_cmd")
    if isinstance(cmd, str) and cmd.strip():
        return cmd.strip()
    return str(environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"


def _is_synthetic_orca_stub(command, environ):
    """True only when command resolves to a Python stub importing Workro's test helpers; fail closed otherwise."""
    if not isinstance(command, str) or not command.strip():
        return False
    cmd = command.strip()
    path_env = environ.get("PATH")
    if not os.path.isabs(cmd) and (not isinstance(path_env, str) or not path_env):
        return False
    resolved = shutil.which(cmd, path=path_env if isinstance(path_env, str) else "")
    if not resolved:
        return False
    try:
        with open(resolved, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    first_line = head.splitlines()[0].lower() if head else b""
    if not first_line.startswith(b"#!") or b"python" not in first_line:
        return False
    return b"orca_probe" in head or b"from tests import " in head


def orca_session_env_error(config_dir, environ):
    """Name the Orca session variables a live worker-start lane needs but the environment lacks; never echo values.

    Only lanes the run would really dispatch through ``orca orchestration worker-start`` count: local lanes with that
    entry, and remote-a lanes while the ``orca`` block in local-exec.json is enabled (otherwise remote-a refuses
    before worker-start with ``remote_a_orca_unconfigured``). Hermetic Python stubs that import Workro's test helpers
    do not need an Orca session; real binaries, shell/node wrappers, and unresolved commands fail closed.
    """
    from . import orca_remote
    try:
        doc = read_optional_config_object(resolve_config_dir(config_dir) / "lanes.json")
    except ConfigFileError:
        return None  # Malformed lanes are reported by the lanes preflight.
    lanes = [lane for lane in (doc.get("lanes") if isinstance(doc, dict) and isinstance(doc.get("lanes"), list) else ())
             if isinstance(lane, dict) and lane.get("status") == "live"]
    remote_a_live = any(lane.get("placement") == orca_remote.PLACEMENT for lane in lanes)
    remote_orca_cfg = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)[0] if remote_a_live else None
    remote_a_orca = remote_orca_cfg is not None and not _is_synthetic_orca_stub(remote_orca_cfg.command, environ)
    local_orca_needs_session = not _is_synthetic_orca_stub(_resolve_local_orca_cmd(config_dir, environ), environ)
    orca_lanes = [str(lane.get("id")) for lane in lanes
                  if (lane.get("placement") == orca_remote.PLACEMENT and remote_a_orca)
                  or (lane.get("placement") == "local" and local_orca_needs_session and " ".join(str(lane.get("entry") or "").split()) == _ORCA_WORKER_START_ENTRY)]
    missing = [name for name in ORCA_SESSION_ENV if not str(environ.get(name) or "").strip()]
    if not orca_lanes or not missing: return None
    return f"orca_session_env_missing ({', '.join(missing)} unset; live Orca worker-start lanes: {', '.join(orca_lanes)})"


def run_task_specs_preflighted(a, raw_argv, levels, driver, run_task, pool_factory, run_json, environ):
    """Validate batch task specs and refuse missing Orca session env before any state-dir or ledger write."""
    from . import dispatch as workro_dispatch
    from pathlib import Path
    from . import exec_local, plan_check

    cfg_dir = os.path.realpath(str(resolve_config_dir(a.config_dir, env=environ)))
    env = dict(environ, WORKRO_CONFIG_DIR=cfg_dir)
    orca_env_err = orca_session_env_error(cfg_dir, env)
    if orca_env_err:
        # Validate specs read-only first so invalid task-spec diagnostics still precede preflight.
        def fixed_checkout():
            cfg = exec_local.load_local_exec_config(config_dir=cfg_dir)
            if not (path := cfg.repos.get(a.repo)):
                raise ValueError(f"batch: local-exec.json missing repos[{a.repo!r}]")
            return Path(path).resolve(strict=True)

        from .route import parse_run_placement_constraint
        dag = plan_check.prepare_dependency_batch(
            a.task_spec, a.repo, workro_dispatch.validate_batch_specs,
            parse_run_placement_constraint, checkout=fixed_checkout,
            data_level=a.data_level,
        )
        example_dir = driver.parent.parent / "config"
        if dag:
            specs = list(dag[0].values())
            workro_dispatch.batch_worker_cap(cfg_dir, example_dir=example_dir)
        else:
            specs, _ = workro_dispatch.prepare_batch(a.task_spec, a.repo, levels, cfg_dir, example_dir=example_dir)
        for _, filename, spec in specs:
            if "est_lines" in spec and (type(spec["est_lines"]) is not int or spec["est_lines"] < 0):
                raise ValueError(f"{filename}: invalid est_lines")
            if "observed_work_kinds" in spec and not validate(spec["observed_work_kinds"], OBSERVED_WORK_KINDS_SCHEMA):
                raise ValueError(f"{filename}: invalid observed_work_kinds")
            if "observed_est_lines" in spec and not validate(spec["observed_est_lines"], OBSERVED_EST_LINES_SCHEMA):
                raise ValueError(f"{filename}: invalid observed_est_lines")
        run_id = getattr(a, "run_id", None)
        sd = plan_check.state_dir(cfg_dir, getattr(a, "state_dir", None)) if run_id else None
        plan_check.preflight_batch_data_levels(
            specs, batch=run_id, state_dir_path=sd, cfg_dir=cfg_dir,
            repo=a.repo, cli_data_level=a.data_level,
        )
        raise ValueError(f"preflight: {orca_env_err}")
    return plan_check.run_task_specs(a, raw_argv, levels, driver, run_task, pool_factory, run_json)


def reusable_collected_receipt(events, node_id, dispatch_id=None):
    """Return the verified completed receipt already bound to node_id's latest submit, or None."""
    from . import dispatch as workro_dispatch
    sub, rec, bad = workro_dispatch.latest_node(list(events), node_id)
    if not sub or not rec or bad or (dispatch_id is not None and sub.get("sample_ref") != dispatch_id): return None
    if any(rec.get(key) != sub.get(key) for key in ("attempt", "sample_ref", "fence")): return None
    commit = rec.get("commit")
    if rec.get("state") != "completed" or rec.get("reason") != "pushed" or not isinstance(commit, str) or not commit.strip(): return None
    return rec if workro_dispatch.remote_writer_ok(rec, bad) else None


def _submitted_attempt_keys(events, node_id):
    return {(ev.get("attempt"), ev.get("fence")) for ev in events
            if ev.get("node") == node_id and ((ev.get("type") == "submit" and ev.get("status") == "submitted") or ev.get("sample_ref"))}


def _pre_submit_attempt_keys(events, node_id):
    """(attempt, fence) pairs of node_id that ended strictly before the submit point: no submit and no dispatch id (sample_ref) ever issued."""
    submitted = _submitted_attempt_keys(events, node_id)
    return {(ev.get("attempt"), ev.get("fence")) for ev in events
            if ev.get("node") == node_id and ev.get("type") == "receipt" and ev.get("state") == "before_submit_point"
            and ev.get("status") == "submit_not_started" and (ev.get("attempt"), ev.get("fence")) not in submitted}


_POOL_CAP_RECEIPT_REASONS = frozenset({"pool_cap_reached", "before_submit_point:pool_cap_reached"})


def _is_pool_cap_pre_submit_receipt(ev, node_id, submitted):
    """A full host reservation pool refused this attempt before submit; the receipt says nothing about the lane."""
    return (ev.get("node") == node_id and ev.get("type") == "receipt" and ev.get("state") == "before_submit_point"
            and ev.get("reason") in _POOL_CAP_RECEIPT_REASONS and (ev.get("attempt"), ev.get("fence")) not in submitted)


def without_pre_submit_receipts(events, node_id):
    """Drop node_id receipts of attempts that never reached the submit point, so they do not burn the lane."""
    keys = _pre_submit_attempt_keys(events, node_id)
    submitted = _submitted_attempt_keys(events, node_id)
    return [ev for ev in events if not ((ev.get("node") == node_id and ev.get("type") == "receipt" and (ev.get("attempt"), ev.get("fence")) in keys)
                                        or _is_pool_cap_pre_submit_receipt(ev, node_id, submitted))]


# Failures of the host, the vendor or the operator. They say nothing about the strength of the writer.
_INFRA_FAILURE_REASONS = frozenset({
    "before_submit_point", "pool_cap_reached", "workro_inflight_cap", "vm_plane_breaker_open", "timeout",
    "operator_stopped", "operator_settled", "claude_cloud_no_delivery", "claude_cloud_stale_attempt", "rate_limit",
})
_INFRA_FAILURE_PREFIXES = ("vm_acquire_", "vm_writer_identity_", "remote_stall", "claude_cloud_no_delivery", "codex_cloud_no_delivery", "codex_cloud_grpc_")
_INFRA_FAILURE_SUFFIXES = ("_timeout", "_rate_limit")


def _is_substantive_failure_reason(reason):
    """An absent reason is an ordinary non-zero writer exit; a malformed one proves nothing."""
    if reason is None: return True
    if not isinstance(reason, str): return False
    return not any(
        part in _INFRA_FAILURE_REASONS or part.startswith(_INFRA_FAILURE_PREFIXES) or part.endswith(_INFRA_FAILURE_SUFFIXES)
        for part in (reason.strip(), *(segment.strip() for segment in reason.split(":")))
    )


def _substantive_failure_count(events, node_id):
    """Count the attempts of node_id whose work was rejected or whose submitted writer failed, once per (attempt, fence)."""
    # Validate both sides before set membership, since True and 1 are equal as Python keys.
    attempts = [ev for ev in events if ev.get("node") == node_id
                and type(ev.get("attempt")) is int and type(ev.get("fence")) is int]
    submitted = _submitted_attempt_keys(attempts, node_id)
    failed = set()
    for ev in attempts:
        key = (ev["attempt"], ev["fence"])
        if ev.get("type") == "reject":
            if ev.get("reason") == "review_rework": failed.add(key)
        elif (ev.get("type") == "receipt" and ev.get("status") == "failed" and ev.get("state") != "before_submit_point"
              and key in submitted and _is_substantive_failure_reason(ev.get("reason"))):
            failed.add(key)
    return len(failed)


def _raise_min_tier(route_input, tier):
    """Raise the writer floor of route_input to tier; never lower it. The router refuses an invalid floor itself."""
    from . import route as workro_route
    order = workro_route.COMPLEXITY_ORDER
    current = route_input.get("min_tier")
    if "min_tier" not in route_input or (isinstance(current, str) and current in order and order[tier] > order[current]):
        route_input["min_tier"] = tier


def _original_failed_lanes():
    """dispatch.failed_lanes as it was before _pre_submit_failures_keep_lane first replaced it."""
    return globals().get("_lanes_burned_by_events") or __getattr__("_lanes_burned_by_events")


def failed_lanes_after_submit(events, node_id, attempt, *, fence=None):
    """dispatch.failed_lanes, except that attempts which never reached the submit point leave the lane retryable."""
    return _original_failed_lanes()(without_pre_submit_receipts(events, node_id), node_id, attempt, fence=fence)


@contextlib.contextmanager
def _pre_submit_failures_keep_lane():
    """Apply failed_lanes_after_submit to dispatch's own lane-burn checks for one CLI command."""
    from . import dispatch as workro_dispatch
    _original_failed_lanes()  # Keep it before the replacement, which calls it.
    saved, workro_dispatch.failed_lanes = workro_dispatch.failed_lanes, failed_lanes_after_submit
    try:
        yield
    finally:
        workro_dispatch.failed_lanes = saved


# Refusals that an excluded earlier writer family can cause. all_lanes_failed renames the others after a failed dispatch.
_REVIEW_FALLBACK_REASONS = frozenset({
    "no_eligible_reviewer_family", "two_reviewer_families_unavailable", "no_legal_candidate", "all_lanes_failed",
})


def _same_route_event(previous, event):
    """True when previous is the node's latest event and records the same routing decision."""
    if not isinstance(previous, dict) or previous.get("type") != "route": return False
    strip = lambda ev: {key: value for key, value in ev.items() if key != "timestamp"}
    return strip(previous) == strip(event)


def _nothing_claimable():
    _emit({"claimable": False, "message": "nothing claimable"})
    return 0


def _emit_result(code, payload):
    if code != 0 and payload.get("reason"): print(payload["reason"], file=sys.stderr)
    _emit(payload)
    return code


def _route_excluded(reason, excluded=None):
    print(reason, file=sys.stderr)
    _emit({"routed": False, "reason": reason, "excluded": excluded or []})
    return 1


def _state_dir():
    return os.environ.get("WORKRO_STATE_DIR") or str(resolve_config_dir() / "state")


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _handover_record(event, state_dir=None):
    try:
        record = json.loads(event["graph"])
    except (KeyError, TypeError, ValueError) as exc: raise GraphError("malformed handover record") from exc
    if not isinstance(record, dict) or not all(key in record for key in ("item_ref", "kind")): raise GraphError("malformed handover record")
    split = None
    if event.get("split_sha256"):
        path = _split_path(event["node"], state_dir or _state_dir())
        with open(path, "rb") as fh:
            raw = fh.read()
        if hashlib.sha256(raw).hexdigest() != event["split_sha256"]: raise GraphError("draft split digest mismatch")
        split = json.loads(raw.decode("utf-8"))
        if not isinstance(split, list): raise GraphError("draft split must be a list")
    if split is not None: record["draft_split"] = split
    return record


def _split_path(handover_id, state_dir):
    safe_id = hashlib.sha256(handover_id.encode("utf-8")).hexdigest()
    return os.path.join(state_dir, "handover-splits", safe_id + ".json")


def _accepted_plan_digest(accepted_plan):
    if not isinstance(accepted_plan, dict): return None
    if "plan_digest" in accepted_plan: return accepted_plan["plan_digest"]
    return accepted_plan.get("split_sha256")


def _plan_content_digest(handover, nodes, record=None):
    """SHA-256 of the expanded node list and handover execution bindings that plan schedules."""
    record_fields = {k: v for k, v in record.items() if k != "draft_split"} if isinstance(record, dict) else None
    canonical = {
        "nodes": nodes, "record": record_fields, "kind": record.get("kind") if isinstance(record, dict) else None,
        "node_type": handover.get("node_type"), "repo": handover.get("repo"), "risk": handover.get("risk"),
        "data_level": _effective_handover_data_level(record, handover), "event_data_level": handover.get("data_level"),
        "event_acceptance": handover.get("acceptance"), "split_sha256": handover.get("split_sha256"),
    }
    payload = _ascii(canonical, sort=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


_UNSET_LEVEL = object()


def _effective_handover_data_level(record, event):
    record_level = record.get("data_level") if isinstance(record, dict) else None
    if isinstance(event, dict) and "data_level" in event and event["data_level"] != record_level:
        return "phi" if "phi" in (record_level, event["data_level"]) else "local_only"
    return record_level


def _data_restriction_level(raw_data):
    """Return implied data_level restriction from self-reported node data, or None if not stricter."""
    if raw_data is None: return None
    if type(raw_data) is not dict or (raw_data and set(raw_data) - _NODE_DATA_KEYS): return "local_only"
    if not raw_data: return None
    repo_class = raw_data.get("repo_class")
    if workro_policy._is_phi_token(repo_class): return "phi"
    if any((
        "repo_class" in raw_data and repo_class != "normal",
        "task_local_only" in raw_data and raw_data["task_local_only"] is not False,
        "no_model_read" in raw_data and raw_data["no_model_read"] != [],
    )):
        return "local_only"
    return None


def _has_workro_run_approval(record):
    src = record.get("source") if isinstance(record, dict) else None
    appr = src.get("approval") if isinstance(src, dict) else None
    return isinstance(appr, str) and appr.startswith("workro-run:")


def _is_workro_run_node(node, handover_record, handover_event, binding, events, state_dir):
    if _has_workro_run_approval(handover_record):
        return True
    if isinstance(handover_record, dict) and isinstance(handover_record.get("draft_split"), list):
        nid = node.get("id") if isinstance(node, dict) else None
        if any(isinstance(r, dict) and r.get("id") == nid and _has_workro_run_approval(r) for r in handover_record["draft_split"]):
            return True
    if (isinstance(node, dict) and node.get("type") == "review") or (
        isinstance(handover_record, dict) and handover_record.get("kind") == "review"
    ):
        rec_w = handover_record.get("writer_node") if isinstance(handover_record, dict) else None
        writer_id = (rec_w.get("id") if isinstance(rec_w, dict) else None) or (
            binding.get("writer_node_id") if isinstance(binding, dict) else None
        )
        if isinstance(writer_id, str) and writer_id.strip():
            for ev in events:
                if ev.get("type") != "handover":
                    continue
                try:
                    wrec = _handover_record(ev, state_dir)
                except (OSError, ValueError, KeyError, TypeError, GraphError):
                    continue
                if "draft_split" in wrec:
                    match = next((r for r in wrec["draft_split"] if isinstance(r, dict) and r.get("id") == writer_id), None)
                    if match is not None and (_has_workro_run_approval(wrec) or _has_workro_run_approval(match)):
                        return True
                elif ev.get("node") == writer_id and _has_workro_run_approval(wrec):
                    return True
    return False


def _review_handover_levels_for_writer(events, state_dir, writer_node_id):
    """Return effective data levels of review handovers whose writer_node id is writer_node_id."""
    if not validate(writer_node_id, TEXT):
        return []
    levels = []
    for ev in events:
        if ev.get("type") != "handover":
            continue
        try:
            rec = _handover_record(ev, state_dir)
        except (OSError, ValueError, KeyError, TypeError, GraphError):
            continue
        writer_node = rec.get("writer_node") if isinstance(rec, dict) else None
        if isinstance(writer_node, dict) and writer_node.get("id") == writer_node_id:
            levels.append(_effective_handover_data_level(rec, ev))
    return levels


def _writer_repos_for_review(node, handover_record, binding, events, state_dir):
    """Return repo names of the writer handover(s) for a review node."""
    is_review = (isinstance(node, dict) and node.get("type") == "review") or (
        isinstance(handover_record, dict) and handover_record.get("kind") == "review"
    )
    if not is_review:
        return []
    rec_w = handover_record.get("writer_node") if isinstance(handover_record, dict) else None
    writer_ids = {
        wid for wid in (
            rec_w.get("id") if isinstance(rec_w, dict) else None,
            binding.get("writer_node_id") if isinstance(binding, dict) else None,
        )
        if isinstance(wid, str) and wid.strip()
    }
    if not writer_ids:
        return []
    repos = []
    for ev in events:
        if ev.get("type") != "handover":
            continue
        matched = ev.get("node") in writer_ids
        if not matched:
            try:
                wrec = _handover_record(ev, state_dir)
            except (OSError, ValueError, KeyError, TypeError, GraphError):
                wrec = None
            if isinstance(wrec, dict) and isinstance(wrec.get("draft_split"), list):
                matched = any(isinstance(r, dict) and r.get("id") in writer_ids for r in wrec["draft_split"])
        if matched:
            wrepo = ev.get("repo")
            if isinstance(wrepo, str) and wrepo.strip() and wrepo not in repos:
                repos.append(wrepo)
    return repos


def _explicit_handover_local_only(record, event, events, state_dir):
    rec_level = record.get("data_level") if isinstance(record, Mapping) else None
    ev_level = event.get("data_level") if isinstance(event, Mapping) else None
    if rec_level != "local_only" and ev_level != "local_only":
        return False
    # workro-run persists the strictest effective level, not its CLI input.
    # Only a normal policy at intake distinguishes a task declaration from
    # policy tightening. Old driver records without provenance stay restricted.
    if _has_workro_run_approval(record):
        return record.get("intake_policy_provenance") == "trusted_normal"
    # Automatic reviews copy the driver's effective level. Do not let a
    # copied restriction authorize either the review or a later writer retry.
    if isinstance(record, Mapping) and record.get("kind") == "review":
        writer = record.get("writer_node")
        own_repo = event.get("repo") if isinstance(event, Mapping) else None
        source = _find_handover(events, writer["id"]) if isinstance(writer, dict) and writer.get("id") else None
        if source and source.get("repo") == own_repo:
            try:
                original = _handover_record(source, state_dir)
            except (OSError, ValueError, KeyError, TypeError, GraphError):
                return False
            if _has_workro_run_approval(original) and _effective_handover_data_level(original, source) == "local_only":
                return original.get("intake_policy_provenance") == "trusted_normal"
    return True


def _explicit_node_local_only(raw_node):
    if not isinstance(raw_node, Mapping):
        return False
    if raw_node.get("data_level") == "local_only":
        return True
    raw_data = raw_node.get("data")
    return isinstance(raw_data, Mapping) and raw_data.get("task_local_only") is True


def _explicit_sibling_review_local_only(events, state_dir, writer_node_id):
    if not validate(writer_node_id, TEXT):
        return False
    bound_reviews = {
        ev.get("node") for ev in events
        if ev.get("type") == "graph_accepted" and ev.get("writer_node_id") == writer_node_id
    }
    for ev in events:
        if ev.get("type") != "handover" or ev.get("node") not in bound_reviews:
            continue
        try:
            rec = _handover_record(ev, state_dir)
        except (OSError, ValueError, KeyError, TypeError, GraphError):
            continue
        writer_node = rec.get("writer_node")
        if (rec.get("kind") == "review" and isinstance(writer_node, Mapping)
                and writer_node.get("id") == writer_node_id and _explicit_handover_local_only(rec, ev, events, state_dir)):
            return True
    return False


def resolve_trusted_local_only_necessity(
    node, handover_record, target_handover, binding, events, state_dir, scheduler_nodes, merged_policy,
):
    """Return True only when local_only is explicitly authorized on policy-verified repo(s)."""
    if merged_policy is None:
        return False
    if isinstance(node, Mapping) and "data_level" in node:
        raw_nl = node["data_level"]
        if type(raw_nl) is not str or raw_nl not in workro_policy.VALID_DATA_LEVELS:
            return False
    if binding is None and isinstance(target_handover, Mapping):
        binding = next(
            (ev for ev in events if ev.get("type") == "graph_accepted" and ev.get("node") == target_handover.get("node")),
            None,
        )
    own_repo = (node.get("repo") if isinstance(node, Mapping) else None) or (
        target_handover.get("repo") if isinstance(target_handover, Mapping) else None
    )
    repos_to_check = [own_repo]
    for wrepo in _writer_repos_for_review(node, handover_record, binding, events, state_dir):
        if wrepo not in repos_to_check:
            repos_to_check.append(wrepo)
    policy_authorized_local_only = False
    for check_repo in repos_to_check:
        pdec = workro_policy.classify_repo_policy(check_repo, merged_policy)
        if not pdec.ok or pdec.provenance not in ("trusted_local_only", "trusted_normal"):
            return False
        if pdec.trusted_local_only:
            policy_authorized_local_only = True
    if policy_authorized_local_only:
        return True

    # For a single-node handover, _nodes_from_handover synthesizes data
    # from the effective level. Only draft nodes supply their own raw data.
    if (_explicit_handover_local_only(handover_record, target_handover, events, state_dir)
            or node.get("data_level") == "local_only"
            or (isinstance(handover_record, Mapping) and "draft_split" in handover_record
                and _explicit_node_local_only(node))):
        return True

    node_type = node.get("type") if isinstance(node, Mapping) else None
    if node_type == "implement":
        writer_id = node.get("id") or (target_handover.get("node") if isinstance(target_handover, Mapping) else None)
        if _explicit_sibling_review_local_only(events, state_dir, writer_id):
            return True
    elif node_type == "review":
        rec_w = handover_record.get("writer_node") if isinstance(handover_record, Mapping) else None
        writer_id = (
            (binding.get("writer_node_id") if isinstance(binding, Mapping) else None)
            or (rec_w.get("id") if isinstance(rec_w, Mapping) else None)
            or node.get("review_of")
        )
        if _explicit_sibling_review_local_only(events, state_dir, writer_id):
            return True
        is_review_handover = (
            (isinstance(handover_record, Mapping) and handover_record.get("kind") == "review")
            or (isinstance(target_handover, Mapping) and target_handover.get("node_type") == "review")
        )
        if is_review_handover:
            writer_node_id = binding.get("writer_node_id") if isinstance(binding, Mapping) else None
            record_writer_id = rec_w.get("id") if isinstance(rec_w, Mapping) else None
            if validate(writer_node_id, TEXT) and record_writer_id == writer_node_id:
                for event in events:
                    if event.get("type") != "handover":
                        continue
                    try:
                        wrec = _handover_record(event, state_dir)
                    except (OSError, ValueError, KeyError, TypeError, GraphError):
                        continue
                    matched_node = None
                    if isinstance(wrec, Mapping) and "draft_split" in wrec:
                        matched_node = next(
                            (raw for raw in wrec["draft_split"] if isinstance(raw, Mapping) and raw.get("id") == writer_node_id),
                            None,
                        )
                        matched = matched_node is not None
                    else:
                        matched = event.get("node") == writer_node_id
                    if not matched:
                        continue
                    if _explicit_handover_local_only(wrec, event, events, state_dir):
                        return True
                    if any(
                        acc.get("type") == "graph_accepted"
                        and acc.get("node") == event.get("node")
                        and acc.get("data_level") == "local_only"
                        for acc in events
                    ):
                        return True
                    if matched_node is not None and _explicit_node_local_only(matched_node):
                        return True
        else:
            for wid in _draft_review_hard_implement_ids(node, scheduler_nodes):
                writer_node_obj = scheduler_nodes.get(wid) if isinstance(scheduler_nodes, Mapping) else None
                if _explicit_node_local_only(writer_node_obj):
                    return True
    return False


def resolve_node_effective_data_level(
    node, handover_record, handover_event, binding, events, state_dir, scheduler_nodes,
    *, config_dir=None, merged_policy=None, policy_err=None, inherited_data_level=_UNSET_LEVEL,
):
    """Derive effective data_level for route/dispatch from own handover, writer handover, node data, and current policy."""
    if binding is None and isinstance(handover_event, dict):
        binding = next(
            (ev for ev in events if ev.get("type") == "graph_accepted" and ev.get("node") == handover_event.get("node")),
            None,
        )
    own_level = _effective_handover_data_level(handover_record, handover_event)
    if inherited_data_level is _UNSET_LEVEL:
        inherited_data_level = _review_inherited_data_level(
            node, handover_record, handover_event, binding, events, state_dir, scheduler_nodes,
        )
    review_levels = []
    if isinstance(node, dict) and node.get("type") == "implement":
        writer_id = node.get("id") or (handover_event.get("node") if isinstance(handover_event, dict) else None)
        review_levels = _review_handover_levels_for_writer(events, state_dir, writer_id)
    elif isinstance(node, dict) and node.get("type") == "review":
        rec_w = handover_record.get("writer_node") if isinstance(handover_record, dict) else None
        writer_id = (
            (binding.get("writer_node_id") if isinstance(binding, dict) else None)
            or (rec_w.get("id") if isinstance(rec_w, dict) else None)
            or node.get("review_of")
        )
        review_levels = _review_handover_levels_for_writer(events, state_dir, writer_id)
    node_data_level = _data_restriction_level(node.get("data")) if isinstance(node, dict) else None
    node_explicit = None
    if isinstance(node, dict) and "data_level" in node:
        raw_nl = node["data_level"]
        if type(raw_nl) is not str or raw_nl not in workro_policy.VALID_DATA_LEVELS:
            return None, workro_policy.INVALID_DATA_LEVEL_REASON, merged_policy
        node_explicit = raw_nl
    is_driver_node = _is_workro_run_node(node, handover_record, handover_event, binding, events, state_dir)
    repo = (node.get("repo") if isinstance(node, dict) else None) or (
        handover_event.get("repo") if isinstance(handover_event, dict) else None
    )
    if merged_policy is None and policy_err is None:
        merged_policy, policy_err, _ = workro_policy.load_repo_policy_checked(config_dir=config_dir)
    policy_levels = []
    repos_to_check = [repo]
    for wrepo in _writer_repos_for_review(node, handover_record, binding, events, state_dir):
        if wrepo not in repos_to_check:
            repos_to_check.append(wrepo)
    if merged_policy is None:
        if policy_err == workro_policy.POLICY_MISSING_REASON:
            for check_repo in repos_to_check:
                if workro_policy.local_repo_policy_is_phi(check_repo, config_dir=config_dir):
                    return workro_policy.NO_MODEL_LEVEL, workro_policy.DATA_LEVEL_NO_MODEL_REASON, None
            if is_driver_node:
                return None, policy_err, None
        else:
            return None, policy_err or workro_policy.POLICY_UNREADABLE_REASON, None
    else:
        missing_err = None
        for check_repo in repos_to_check:
            pdec = workro_policy.classify_repo_policy(check_repo, merged_policy)
            if pdec.reason == workro_policy.POLICY_REPO_MISSING_REASON:
                if is_driver_node and missing_err is None:
                    missing_err = pdec.reason
            elif pdec.reason == workro_policy.DATA_LEVEL_NO_MODEL_REASON:
                return workro_policy.NO_MODEL_LEVEL, pdec.reason, merged_policy
            elif not pdec.ok:
                return None, pdec.reason or workro_policy.POLICY_UNREADABLE_REASON, merged_policy
            else:
                policy_levels.append(pdec.policy_level)
        if missing_err is not None:
            return None, missing_err, merged_policy
    candidates = [own_level, *review_levels, *policy_levels, *(lv for lv in (inherited_data_level, node_data_level, node_explicit) if lv is not None)]
    if isinstance(binding, dict) and "data_level" in binding:
        candidates.append(binding["data_level"])
    effective = _stricter_data_level(*candidates)
    if effective == workro_policy.NO_MODEL_LEVEL:
        return effective, workro_policy.DATA_LEVEL_NO_MODEL_REASON, merged_policy
    return effective, None, merged_policy


def _writer_data_level_for_review(events, state_dir, writer_node_id, review_repo=None):
    """Resolve writer_node_id to its handover(s) and return the strictest data_level; fail closed to local_only."""
    if not validate(writer_node_id, TEXT): return "local_only"
    levels = []
    for event in events:
        if event.get("type") != "handover": continue
        try:
            record = _handover_record(event, state_dir)
        except (OSError, ValueError, KeyError, TypeError, GraphError): return "local_only"
        matched_node = None
        if "draft_split" in record:
            matched_node = next((raw for raw in record["draft_split"] if isinstance(raw, dict) and raw.get("id") == writer_node_id), None)
            matched = matched_node is not None
        else: matched = event.get("node") == writer_node_id
        if not matched: continue
        if review_repo is not None and event.get("repo") != review_repo:
            levels.append(_effective_handover_data_level(record, event))
            levels.append("local_only")
            continue
        levels.append(_effective_handover_data_level(record, event))
        for acc in events:
            if acc.get("type") == "graph_accepted" and acc.get("node") == event.get("node") and "data_level" in acc: levels.append(acc["data_level"])
        if matched_node is not None:
            node_level = _data_restriction_level(matched_node.get("data"))
            if node_level is not None: levels.append(node_level)
    if not levels: return "local_only"
    return _stricter_data_level(*levels)


def _review_inherited_data_level(node, handover_record, target_handover, binding, events, state_dir, scheduler_nodes):
    """Return inherited data_level for a review node from its writer(s); fail closed to local_only."""
    if not isinstance(node, dict) or node.get("type") != "review": return None
    if handover_record.get("kind") == "review" or target_handover.get("node_type") == "review":
        writer_node_id = binding.get("writer_node_id") if isinstance(binding, dict) else None
        record_writer = handover_record.get("writer_node")
        record_writer_id = record_writer.get("id") if isinstance(record_writer, dict) else None
        if not validate(writer_node_id, TEXT) or record_writer_id != writer_node_id: return "local_only"
        levels = [
            _writer_data_level_for_review(
                events,
                state_dir,
                writer_node_id,
                review_repo=target_handover.get("repo"),
            )
        ]
        if "data_level" in binding: levels.append(binding["data_level"])
        return _stricter_data_level(*levels)
    writer_ids = _draft_review_hard_implement_ids(node, scheduler_nodes)
    if not writer_ids: return "local_only"
    levels = []
    for wid in writer_ids:
        writer_node_obj = scheduler_nodes.get(wid)
        level = _data_restriction_level(
            writer_node_obj.get("data") if isinstance(writer_node_obj, dict) else "invalid"
        )
        if level is not None: levels.append(level)
    return _stricter_data_level(*levels) if levels else None


def _restricted_node_data(data_level=None):
    repo_class = "phi" if data_level == "phi" else "local_only"
    return {"repo_class": repo_class, "task_local_only": True, "no_model_read": []}


def _derive_node_data(repo, data_level, config):
    """Derive compliant NODE data from data_level and trusted repo policy; fail closed."""
    if data_level != "normal" or not validate(repo, TEXT) or not isinstance(config, dict): return _restricted_node_data(data_level)
    from .route import parse_repo_policy
    effective_policy = parse_repo_policy(config.get("repo_policy"))
    if effective_policy is None: return _restricted_node_data(data_level)
    _, is_local_only, ambig = workro_policy._lookup_repo_entry(dict(effective_policy.repos), repo)
    if not ambig and is_local_only is False: return {"repo_class": "normal", "task_local_only": False, "no_model_read": []}
    return _restricted_node_data(data_level)


def _merge_stricter_node_data(derived, raw_data):
    """Combine derived NODE data with self-reported data; self-reported values may only tighten."""
    if type(raw_data) is not dict or set(raw_data) - _NODE_DATA_KEYS: return None
    if not raw_data: return dict(derived)
    specs = NODE_DATA["keys"]
    if any(key in raw_data and not validate(raw_data[key], specs[key]) for key in ("no_model_read", "task_local_only", "repo_class")): return None
    merged = dict(derived)
    if raw_data.get("no_model_read"): merged["no_model_read"] = list(raw_data["no_model_read"])
    if raw_data.get("task_local_only") is True: merged["task_local_only"] = True
    repo_class = raw_data.get("repo_class")
    if repo_class not in (None, "normal"):
        if merged["repo_class"] != "phi": merged["repo_class"] = repo_class
        merged["task_local_only"] = True
    return merged


def _project_node_for_route(node, handover_record, handover_event, config, *, inherited_data_level=None):
    """Project a scheduler node onto schema.NODE keys and unconditionally derive NODE data fail-closed."""
    if not isinstance(node, dict) or not isinstance(handover_record, dict) or not isinstance(handover_event, dict): return None
    if set(node) - _NODE_ALLOWED_KEYS - _SCHEDULER_ONLY_NODE_KEYS: return None
    projected = {key: node[key] for key in node if key in _NODE_ALLOWED_KEYS}
    own_data_level = _effective_handover_data_level(handover_record, handover_event)
    data_level = (
        _stricter_data_level(own_data_level, inherited_data_level)
        if inherited_data_level is not None
        else own_data_level
    )
    projected["data_level"] = data_level
    projected["acceptance"] = handover_record.get("acceptance", [])
    if node.get("type") == "implement":
        if "est_lines" in handover_record:
            projected["est_lines"] = handover_record["est_lines"]
        if "observed_work_kinds" in handover_record:
            raw_obs_kinds = handover_record["observed_work_kinds"]
            if validate(raw_obs_kinds, OBSERVED_WORK_KINDS_SCHEMA):
                projected["observed_work_kinds"] = list(raw_obs_kinds)
        if "observed_est_lines" in handover_record:
            raw_obs_lines = handover_record["observed_est_lines"]
            if validate(raw_obs_lines, OBSERVED_EST_LINES_SCHEMA):
                projected["observed_est_lines"] = raw_obs_lines
    size = projected.get("size")
    if isinstance(size, dict) and validate(size, _SPLIT_SIZE_SCHEMA) and set(TASK_SIZE["keys"]) <= set(size): projected["size"] = {key: size[key] for key in size if key in _TASK_SIZE_ALLOWED_KEYS}
    derived = _derive_node_data(projected.get("repo"), data_level, config)
    if "data" not in projected:
        projected["data"] = derived
        return projected
    merged_data = _merge_stricter_node_data(derived, projected["data"])
    if merged_data is None: return None
    projected["data"] = merged_data
    return projected


def _ensure_default_stages(node, kind):
    if "stages" not in node and "stage" not in node and kind in ("review", "implement", "vm_accept"): node["stages"] = [{"name": "review" if kind == "review" else "build"}]


def _handover_repo_from_event(event):
    repo = event.get("repo") if isinstance(event, dict) else None
    if not isinstance(repo, str) or not repo.strip(): raise GraphError("handover missing non-empty repo", code="missing_repo")
    return repo


def _nodes_from_handover(event, state_dir=None, record=None):
    if record is None: record = _handover_record(event, state_dir)
    if "draft_split" in record:
        nodes = []
        repo = _handover_repo_from_event(event)
        for raw_node in record["draft_split"]:
            item = dict(raw_node, repo=repo, mainline=raw_node.get("mainline") or record["item_ref"])
            if item.get("type") == "review": item.pop("writer", None)
            if "risk" not in item and event.get("risk"): item["risk"] = event["risk"]
            if "base_sha" not in item and "base_sha" in record: item["base_sha"] = record["base_sha"]
            if "required_checks" not in item and "required_checks" in record: item["required_checks"] = list(record["required_checks"])
            _ensure_default_stages(item, item.get("type"))
            nodes.append(item)
        return nodes
    if record["kind"] == "implement" and (not isinstance(record.get("source"), dict) or not record["source"].get("plan_sha256") or not record["source"].get("approval")):
        raise GraphError("missing plan provenance", code="missing_plan_provenance")
    data_level = _effective_handover_data_level(record, event)
    node = {
        "id": record["item_ref"], "type": record["kind"], "hard_deps": [],
        "owned_files": list(record.get("owned_files") or []),
        "data": _restricted_node_data(data_level) if data_level in ("phi", "local_only") else {},
        "mainline": record["item_ref"], "repo": _handover_repo_from_event(event),
    }
    if "risk" in event: node["risk"] = event["risk"]
    _copy_present(node, record, ("review_role", "base_sha"))
    if "required_checks" in record: node["required_checks"] = list(record["required_checks"])
    if "stages" in record: node["stages"] = record["stages"]
    elif "stage" in record: node["stage"] = record["stage"]
    else: _ensure_default_stages(node, record["kind"])
    if record["kind"] == "implement" and isinstance(record.get("source"), dict):
        source = record["source"]
        node["source"] = dict(source)
        if isinstance(source.get("approval"), str):
            node["source"]["approval"] = {
                "approval_id": source["approval"],
                "plan_sha256": source["plan_sha256"],
            }
    return [node]


def _find_handover(events, handover_id):
    return next((event for event in reversed(events) if event.get("type") == "handover" and event.get("node") == handover_id), None)


def _accepted_handovers(events):
    accepted = {event.get("node") for event in events if event.get("type") == "graph_accepted"}
    rejected = {event.get("node") for event in events if event.get("type") == "graph_rejected"}
    return [event for event in events if event.get("type") == "handover" and event.get("node") in accepted and event.get("node") not in rejected]


def _occupied_node_ids(events, ledger, exclude_handover=None):
    exclude_id = exclude_handover.get("node") if isinstance(exclude_handover, dict) else None
    ids = set()
    for event in events:
        node = event.get("node")
        if isinstance(node, str) and not (exclude_id and event.get("type") == "handover" and node == exclude_id): ids.add(str(node))
        if event.get("type") == "graph_accepted":
            writer_node_id = event.get("writer_node_id")
            if isinstance(writer_node_id, str): ids.add(str(writer_node_id))
    for handover in _accepted_handovers(events):
        if handover is exclude_handover: continue
        record = _handover_record(handover, ledger.state_dir)
        ids.add(str(record["item_ref"]))
        ids.update(str(node["id"]) for node in _nodes_from_handover(handover, ledger.state_dir))
    return ids


def _handover_item_refs_and_split_ids(events, state_dir):
    item_refs = set()
    split_ids = set()
    for event in events:
        if event.get("type") != "handover": continue
        node = event.get("node")
        if isinstance(node, str): item_refs.add(node)
        record = _handover_record(event, state_dir)
        item_refs.add(str(record["item_ref"]))
        split_ids.update(_id_set(record.get("draft_split")))
    return item_refs, split_ids


def _writer_receipt_family(events, writer_node_id):
    from . import dispatch as workro_dispatch
    st = workro_dispatch.replay_ledger_nodes(events).get(writer_node_id)
    return st["completed_family"] if st and not st["unknown_submitted"] else None


def _draft_review_hard_implement_ids(node, by_id):
    found, seen, stack = [], set(), list(node.get("hard_deps") or ())
    while stack:
        dep = stack.pop()
        if not isinstance(dep, str) or dep in seen or dep not in by_id: continue
        seen.add(dep)
        if by_id[dep].get("type") == "implement": found.append(dep)
        else: stack.extend(by_id[dep].get("hard_deps") or ())
    return sorted(found)


def _validate_draft_split_reviews(nodes):
    by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and isinstance(n.get("id"), str)}
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "review": continue
        hard_impls = _draft_review_hard_implement_ids(node, by_id)
        if not hard_impls: raise GraphError("draft_split review node must hard-depend on an implement node in the same graph", code="review_missing_writer_dep")
        review_of = node.get("review_of")
        if isinstance(review_of, str) and review_of.strip() and review_of.strip() not in hard_impls: raise GraphError("draft_split review_of must reference a hard-dep implement node in the same graph", code="review_missing_writer_dep")


def _writer_binding_mismatched(events, writer_node_id, bound_family):
    from . import dispatch as workro_dispatch
    st = workro_dispatch.replay_ledger_nodes(events).get(writer_node_id)
    if st is None or st["unknown_submitted"] or st["completed_family"] != bound_family: return True
    c_att, c_fence = st["completed_attempt"], st["completed_fence"]
    for ev in events:
        if ev.get("node") != writer_node_id or ev.get("type") not in ("submit", "receipt", "accept") or workro_dispatch.is_before_submit_receipt(ev): continue
        if c_att is not None and ev.get("attempt") is not None and ev.get("attempt") != c_att: continue
        if c_fence is not None and ev.get("fence") is not None and ev.get("fence") != c_fence: continue
        if ev.get("family") and ev.get("family") != bound_family: return True
    return False


def _review_draft_count(events):
    drafts = {}
    for event in events:
        if event.get("type") == "review" and event.get("draft_state") in ("open", "closed"):
            count = event.get("draft_count")
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0: drafts[event.get("node", "__global__")] = count if event["draft_state"] == "open" else 0
    return sum(drafts.values())


def _scheduler_for(events, ledger, handover_id=None):
    from . import dispatch as workro_dispatch
    from .route import _valid_family
    from .scheduler import replay_lineage
    scheduler_cls = _lazy_attr("Scheduler")
    handovers = _accepted_handovers(events)
    if not handovers or (handover_id and not any(h.get("node") == handover_id for h in handovers)): raise GraphError("handover not found")
    nodes, writer_bindings = [], {}
    bindings = {ev["node"]: ev for ev in events if ev.get("type") == "graph_accepted"}
    replayed = workro_dispatch.replay_ledger_nodes(events)
    for handover in handovers:
        binding = bindings[handover["node"]]
        for node in _nodes_from_handover(handover, ledger.state_dir):
            nid = node["id"]
            if node["type"] == "implement":
                st = replayed.get(nid)
                if st and not st["unknown_submitted"] and _valid_family(st["completed_family"]): node["actual"] = {"family": st["completed_family"]}
            elif node["type"] == "review" and (wid := binding.get("writer_node_id")):
                writer_bindings[nid] = wid
                st = replayed.get(wid, {})
                if _valid_family(binding.get("family")):
                    writer = {"actual_family": binding["family"], "verified": True,
                              "verified_by": "ledger", "status": "verified"}
                    if not st.get("unknown_submitted"):
                        if st.get("completed_family_error"): writer["actual_family"] = st["completed_raw_family"]
                        if st.get("has_completed_model"): writer["model"] = st["completed_model"]
                    node["writer"] = writer
                if "risk" in binding: node["risk"] = binding["risk"]
            nodes.append(node)
    scheduler = scheduler_cls(nodes, ledger, review_drafts=_review_draft_count(events), writer_bindings=writer_bindings)
    lineage = replay_lineage(events, scheduler.review_upstreams)
    for nid, writer_ids in scheduler.review_upstreams.items():
        has_high_writer = any(scheduler.nodes[wid].get("risk") == "high" for wid in writer_ids)
        families = []
        for wid in writer_ids:
            evidence = lineage.get(wid, {})
            family = (evidence.get("family") if evidence.get("receipt") else None) if has_high_writer else scheduler.nodes[wid].get("actual", {}).get("family")
            if not _valid_family(family):
                if has_high_writer: scheduler.nodes[nid].pop("writer", None)
                break
            families.append(family)
        else:
            if not families: continue
            actual_families = sorted(set(families))
            writer = {**scheduler.nodes[nid].get("writer", {}), "actual_families": actual_families, "verified": True, "verified_by": "ledger", "status": "verified"}
            if len(actual_families) == 1: writer["actual_family"] = actual_families[0]
            scheduler.nodes[nid]["writer"] = writer
    return scheduler


def _find_scoped_node(events, ledger, node_id, build):
    for handover in reversed(_accepted_handovers(events)):
        nodes = _nodes_from_handover(handover, ledger.state_dir)
        if any(node.get("id") == node_id for node in nodes):
            scheduler = build(nodes, handover)
            return handover, scheduler.nodes[node_id], scheduler
    return None, None, None


def _find_node_context(events, ledger, node_id):
    return _find_scoped_node(events, ledger, node_id, lambda nodes, handover: _scheduler_for(events, ledger, handover.get("node")))


def _find_release_node_context(events, ledger, node_id):
    scheduler_cls = _lazy_attr("Scheduler")
    return _find_scoped_node(events, ledger, node_id, lambda nodes, handover: scheduler_cls(nodes, ledger, check_overlaps=False))


def _review_plan_from_route_result(result):
    plan_doc = {}
    second = result.get("second_reviewer")
    if isinstance(second, dict):
        keys = ("lane_id", "placement", "agent", "family", "model", "launch_model", "effort", "account", "group", "paid", "single_legal_candidate")
        plan = {("lane" if key == "lane_id" else key): second[key] for key in keys if key in second and second[key] is not None}
        if plan:
            plan_doc["second_reviewer"] = plan
    if result.get("last_resort") is True:
        plan_doc["last_resort"] = True
    if not plan_doc:
        return None
    return _ascii(plan_doc, sort=True)


def _parse_timeout_s(raw):
    from . import vm_adapter
    try:
        val = float(raw)
    except ValueError as exc: raise argparse.ArgumentTypeError("timeout-s must be a positive finite number") from exc
    if not vm_adapter._valid_timeout(val): raise argparse.ArgumentTypeError(f"timeout-s must be > 0 and <= {int(vm_adapter.MAX_TIMEOUT_S)}")
    return val


def _worktree_path_for(state_dir, task_id, node_id, attempt_id):
    from . import dispatch as workro_dispatch
    return workro_dispatch.worktree_path_for(state_dir, task_id, node_id, attempt_id)


def _add_args(command, specs=()):
    for spec in specs:
        if isinstance(spec, tuple): command.add_argument(*spec[0], **spec[1])
        elif spec.startswith("-"): command.add_argument(spec, default=None)
        else: command.add_argument(spec)
    return command


def _callable_accepts_kwarg(fn, name):
    """Return True when ``fn`` accepts keyword argument ``name`` (explicitly or via **kwargs)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _build_parser():
    parser = _JsonArgumentParser(
        prog="workro",
        description="Deterministic task graph scheduling, routing, dispatch, and delivery CLI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Show the Workro version and exit.",
    )
    parser.add_argument("--state-dir", default=None, help="Directory holding the Workro ledger and run state.")
    parser.add_argument("--config-dir", default=None, help="Directory containing Workro configuration files.")
    sub = parser.add_subparsers(dest="command", required=True)
    node = argparse.ArgumentParser(add_help=False)
    node.add_argument("node_id", help="Task node identifier.")
    state_again = argparse.ArgumentParser(add_help=False)
    state_again.add_argument("--state-dir", default=argparse.SUPPRESS, help="Directory holding the Workro ledger and run state.")
    config_dir_again = argparse.ArgumentParser(add_help=False)
    config_dir_again.add_argument("--config-dir", default=argparse.SUPPRESS, help="Directory containing Workro configuration files.")
    check_parallel = (("--check-parallel",), {
        "action": "append", "nargs": "+", "metavar": "PLAN_FILE",
        "help": "Check one or more PLAN_FILE paths with workro.plan_check and return its exit code.",
    })
    _add_args(
        sub.add_parser("intake-handover", help="Record a validated handover JSON file in the ledger."),
        ((("file",), {"help": "Path to the handover JSON file."}),),
    )
    _add_args(sub.add_parser("split", help="Split one goal file into validated task specs via a read-only worker or --reply-file."), (
        (("goal",), {"help": "Path to the goal file to split."}),
        (("--repo",), {"required": True, "help": "Target repository in owner/name format."}),
        (("--base-sha",), {"required": True, "help": "Base commit SHA to split against."}),
        (("--out",), {"required": True, "help": "Output directory for validated task specs."}),
        (("--reply-file",), {"default": None, "help": "Read splitter output from a local file instead of invoking a worker."}),
        (("--repo-id",), {"default": None, "help": "Optional repository identifier override."}),
        (("--risk",), {"choices": ("small", "normal", "high"), "default": "normal", "help": "Risk tier for generated tasks (default: normal)."}),
    ))
    _add_args(sub.add_parser("go", help="Run or resume the end-to-end delivery flow."), (
        (("requirement",), {"nargs": "?", "help": "Requirement sentence to implement and deliver."}),
        (("--repo",), {"default": None, "help": "Target repository in owner/name format."}),
        (("--risk",), {"choices": ("small", "normal", "high"), "default": "normal", "help": "Risk tier for the run (default: normal)."}),
        (("--resume",), {"default": None, "help": "Resume an existing run by run ID."}),
        (("--stop",), {"default": None, "help": "Stop an active run by run ID."}),
        (("--sweep",), {"action": "store_true", "help": "Scan tracked runs and advance any ready work."}),
        (("--check",), {"action": "store_true", "help": "With --sweep: only print what a scan would do (exit 0), or nothing (exit 3)."}),
        (("--auto-resume",), {"help": argparse.SUPPRESS}),
        (("--detached",), {"action": "store_true", "help": argparse.SUPPRESS}),
        (("--part",), {"action": "store_true", "help": argparse.SUPPRESS}),
    ))
    _add_args(
        sub.add_parser("plan", help="Validate and accept a handover graph, or check task specs for parallelism."),
        (check_parallel, (("handover_id",), {"nargs": "?", "help": "Handover identifier to validate and accept."})),
    )
    sub.add_parser("next", help="Claim the next ready node from the accepted graph.")
    _add_args(sub.add_parser("release", parents=[node], help="Release a claimed or stopped node attempt."), (
        (("--reason",), {"required": True, "help": "Reason for releasing the node."}),
        (("--verify-stopped",), {"action": "store_true", "help": "Verify the active worker has stopped before releasing."}),
    ))
    _add_args(
        sub.add_parser("stop", parents=[node, state_again, config_dir_again], help="Stop an active worker and release its node attempt."),
        ((("--reason",), {"required": True, "help": "Reason for stopping the worker."}),),
    )
    _add_args(sub.add_parser("route", parents=[node], help="Select an eligible lane and model for a claimed node."), (
        (("--placement",), {"default": None, "help": "Restrict routing to a specific placement."}),
        (("--codex-rewrite",), {"action": "store_true", "help": "Restrict an implement node to Codex rewrite lanes."}),
        (("--exclude-writer-family",), {"action": "append", "choices": sorted(VALID_FAMILIES),
                                                  "help": "Exclude this writer family for an implement node (repeatable)."}),
    ))
    _add_args(sub.add_parser("dispatch", parents=[node], help="Dispatch a routed node to its worker lane."), (
        (("--spec-file",), {"required": True, "help": "Path to the task specification file."}),
        (("--base-sha",), {"default": None, "help": "Base commit SHA for the worker task."}),
        (("--tip-sha",), {"default": None, "help": "Expected tip commit SHA (for review nodes)."}),
        (("--diff-sha256",), {"default": None, "help": "Expected SHA-256 digest of the diff under review."}),
        (("--branch",), {"default": None, "help": "Git branch name for the worker."}),
        (("--lane",), {"default": None, "help": "Explicit lane override."}),
        (("--agent",), {"default": None, "help": "Explicit agent override."}),
        (("--account",), {"default": None, "help": "Explicit account override."}),
        (("--model",), {"default": None, "help": "Explicit model override."}),
        (("--placement",), {"default": None, "help": "Restrict dispatch to a specific placement."}),
        (("--timeout-s",), {"type": _parse_timeout_s, "default": None, "help": "Worker execution timeout in seconds."}),
    ))
    _add_args(
        sub.add_parser("report", parents=[node], help="Record a local worker report file in the ledger."),
        ((("--file",), {"required": True, "help": "Path to the worker report JSON file."}),),
    )
    sub.add_parser(
        "collect",
        parents=[node],
        help="Collect the result of a submitted remote or cloud worker.",
        epilog="When wait exits with code 24, resolve the prompt and re-run collect to resume collecting the same terminal.",
    )
    _add_args(sub.add_parser("accept", parents=[node], help="Verify checks, diff scope, and review verdicts for a completed node."), (
        (("--worktree",), {"default": None, "help": "Path to the candidate git worktree."}),
        (("--main-repo",), {"default": None, "help": "Path to the main git repository."}),
        (("--base-sha",), {"default": None, "help": "Base commit SHA to verify against."}),
        (("--expected-tip",), {"default": None, "help": "Expected tip commit SHA in the worktree."}),
        (("--review-node",), {"action": "append", "dest": "review_nodes", "default": None, "help": "Review node ID to include in verification (repeatable)."}),
        (("--verdict-file",), {"default": None, "help": "Path to a review verdict JSON file."}),
    ))
    _add_args(sub.add_parser("open-pr", parents=[node], help="Push an accepted node branch and open a pull request."), (
        (("--worktree",), {"default": None, "help": "Path to the accepted git worktree."}),
        (("--branch",), {"default": None, "help": "Branch name to push and open the PR from."}),
        (("--base",), {"dest": "base_branch", "default": "main", "help": "Target base branch for the pull request (default: main)."}),
        (("--title",), {"default": None, "help": "Pull request title."}),
        (("--body",), {"default": None, "help": "Pull request body text."}),
        (("--body-file",), {"default": None, "help": "Path to a file containing the pull request body."}),
        (("--remote",), {"default": "origin", "help": "Git remote name to push to (default: origin)."}),
        (("--require-check",), {"action": "append", "dest": "required_checks", "default": None, "help": "Required status check name (repeatable)."}),
    ))
    status_cmd = sub.add_parser("status", help="Show current ledger node states and optional plane counts.")
    status_cmd.add_argument("--planes", action="store_true", help="Include per-plane occupancy counts in the status output.")
    sub.add_parser("reconcile", help="Reserved command for manual state reconciliation (not yet implemented).")
    sub.add_parser("init", parents=[config_dir_again], help="Install default configuration templates and run doctor.")
    _add_args(sub.add_parser("doctor", parents=[config_dir_again], help="Run read-only configuration and environment health checks."), (
        (("--start-check",), {"action": "store_true", "help": "Verify the engine deployment pin and startup imports."}),
        (("--gateway",), {"action": "store_true", "default": False, "help": "Run live gateway catalog checks."}),
        (("--no-gateway-exec",), {"action": "store_true", "default": False, "help": "Skip executing external gateway commands during health checks."}),
        (("--probe",), {"action": "store_true", "default": False, "help": "Run read-only lane availability probes."}),
        (("--role",), {"choices": ("primary", "secondary"), "default": None, "help": "Host role for health checks (primary or secondary)."}),
    ))
    _add_args(sub.add_parser("probe", parents=[config_dir_again], help="Probe configured lanes and optionally update lanes.json."), (
        (("--apply",), {"action": "store_true", "default": False, "help": "Write probe status updates back to lanes.json after backing it up."}),
        (("--json",), {"action": "store_true", "default": False, "help": "Emit the probe report as JSON instead of formatted text."}),
    ))
    occupancy_cmd = sub.add_parser("occupancy", help="Show per-host occupancy, or hold and release a manual entry.")
    occupancy_sub = occupancy_cmd.add_subparsers(dest="occupancy_action", required=True)
    occupancy_sub.add_parser("show", parents=[config_dir_again], help="Show current per-host slot occupancy and active holds.")
    _add_args(occupancy_sub.add_parser("hold", parents=[config_dir_again], help="Create a temporary manual occupancy hold on a host."), (
        (("--host",), {"required": True, "help": "Target host identifier."}),
        (("--kind",), {"required": True, "choices": ("heavy", "light"), "help": "Slot weight to reserve (heavy or light)."}),
        (("--ref",), {"required": True, "help": "Reference label for the manual hold."}),
        (("--ttl-s",), {"required": True, "type": _parse_hold_ttl_s, "help": "Hold time-to-live in seconds."}),
    ))
    _add_args(
        occupancy_sub.add_parser("release", parents=[config_dir_again], help="Release an existing manual occupancy hold."),
        ((("--id",), {"required": True, "dest": "hold_id", "help": "Identifier of the manual hold to release."}),),
    )
    return parser


def _parse_hold_ttl_s(raw):
    from .slots import MAX_HOLD_TTL_S
    try:
        val = int(raw, 10)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("ttl-s must be a whole number of seconds") from exc
    if not 0 < val <= MAX_HOLD_TTL_S:
        raise argparse.ArgumentTypeError(f"ttl-s must be > 0 and <= {MAX_HOLD_TTL_S}")
    return val


def _run_occupancy(args):
    """Emit JSON only; a non-zero exit carries a named reason."""
    from . import slots as workro_slots
    try:
        if args.occupancy_action == "show":
            _emit({"ok": True, **workro_slots.occupancy(config_dir=args.config_dir)})
        elif args.occupancy_action == "hold":
            hold = workro_slots.add_hold(args.host, kind=args.kind, ref=args.ref, ttl_s=args.ttl_s, config_dir=args.config_dir)
            _emit({"ok": True, "hold": hold})
        else:
            _emit({"ok": True, "released": workro_slots.release_hold(args.hold_id, config_dir=args.config_dir)})
    except workro_slots.SlotError as exc:
        _emit({"ok": False, "reason": exc.code, "error": str(exc)})
        return 1
    return 0


def _emit_report(report):
    _emit(report)
    return 0 if report["ok"] else 1


def _call_json(fn, ledger, **kwargs):
    return _emit_result(*fn(ledger=ledger, find_node_context=_find_node_context, **kwargs))


def _timed_out_local_worker(events, ledger, node_id, find_context):
    from . import dispatch as workro_dispatch
    _, node, scheduler = find_context(events, ledger, node_id)
    if node is None:
        return None
    state = scheduler._replay_locked()["states"][node_id]
    return workro_dispatch.exec_local.timed_out_worker_start(
        events, node_id, workro_dispatch.node_task_id(node), state,
    )


_STOPPED_RELEASE_FIELDS = (
    "node", "graph", "feature", "node_type", "placement", "lane", "agent", "model",
    "launch_model", "effort", "account", "family", "attempt", "fence", "sample_ref",
    "branch", "repo", "sha", "rules_digest",
)


def _latest_operator_stopped_receipt(events, node_id, state):
    attempt, fence = state["attempt"], state["fence"]
    if attempt < 1 or fence < 1 or state["active"] or state["done"]:
        return None
    return next(
        (
            ev for ev in reversed(events)
            if ev.get("type") == "receipt"
            and ev.get("node") == node_id
            and ev.get("attempt") == attempt
            and ev.get("fence") == fence
            and ev.get("status") == "failed"
            and ev.get("reason") == "operator_stopped"
        ),
        None,
    )


def _already_operator_stopped(events, node_id, state):
    return _latest_operator_stopped_receipt(events, node_id, state) is not None


def _stopped_base_fields(sub_ev, node, entry, task_id):
    base_fields = {k: sub_ev[k] for k in _STOPPED_RELEASE_FIELDS if k in sub_ev and sub_ev[k] is not None}
    base_fields.setdefault("node", node["id"])
    base_fields.setdefault("node_type", node["type"])
    base_fields.setdefault("graph", task_id)
    base_fields.setdefault("feature", task_id)
    base_fields["attempt"] = entry["attempt"]
    base_fields["fence"] = entry["fence"]
    base_fields["sample_ref"] = sub_ev["sample_ref"]
    return base_fields


def _release_completed_cleanup(ledger, fresh, ctx, reason_text, *, runner=None, config_dir=None):
    from . import dispatch as workro_dispatch
    cleanup = workro_dispatch.completed_local_cleanup(fresh, ctx)
    if cleanup is None:
        return 1, {"released": False, "reason": "node_already_done"}
    submit = fresh[cleanup.submit_index]
    if cleanup.released:
        return 0, {"released": True, "node": submit["node"], "dispatch_id": submit["sample_ref"], "reason": "operator_stopped"}
    return _confirm_and_release_worker(ledger, fresh, ctx, submit, "local", reason_text, runner=runner, config_dir=config_dir)


def _release_verified_stopped(ledger, fresh, ctx, node_inflight, reason_text, *, runner=None, config_dir=None, stop_detail=None):
    """Release an operator-stopped attempt only after a confirmed stop.

    The stop path supplies ``stop_detail`` to end the Orca task and collect the unconfirmed reason and
    receipt fields. The release path checks the existing task status and returns ``submission_live`` on refusal.
    """
    from . import dispatch as workro_dispatch
    state, node_id = ctx["state"], ctx["node"]["id"]
    if len(node_inflight) != 1 or not state["active"] or state["fence"] < 1 or state["attempt"] < 1:
        return 1, {"released": False, "reason": "submission_live"}
    entry = node_inflight[0]
    if entry.get("attempt") != state["attempt"] or entry.get("fence") != state["fence"]:
        return 1, {"released": False, "reason": "submission_live"}
    sub_ev = next(
        (
            ev for ev in reversed(fresh)
            if workro_dispatch._is_open_submit(ev)
            and ev.get("node") == node_id
            and ev.get("attempt") == entry["attempt"]
            and ev.get("fence") == entry["fence"]
            and ev.get("sample_ref") == entry.get("sample_ref")
        ),
        None,
    )
    if sub_ev is None:
        return 1, {"released": False, "reason": "submission_live"}
    return _confirm_and_release_worker(
        ledger, fresh, ctx, sub_ev, entry.get("resolved_placement"), reason_text,
        runner=runner, config_dir=config_dir, stop_detail=stop_detail,
    )


def _confirm_and_release_worker(ledger, fresh, ctx, sub_ev, placement, reason_text, *, runner, config_dir, stop_detail=None):
    from . import cursor_cloud, dispatch as workro_dispatch, remote_dispatch
    state, node, task_id = ctx["state"], ctx["node"], ctx["task_id"]
    node_id = node["id"]
    if workro_dispatch.unresolved_write_ahead(fresh, node_id) or cursor_cloud.has_inflight_claim(ledger.state_dir, task_id, node_id):
        return 1, {"released": False, "reason": "node_already_done" if state["done"] else "submission_live"}
    submit_placement = sub_ev.get("placement")
    agy_remote_unknown = (
        state["unknown_submitted"] and sub_ev.get("agent") == "agy"
        and "remote-a" in (placement, submit_placement)
    )
    command_runner = workro_dispatch.adapt_command_runner(runner)
    if bool(remote_dispatch.AGY_CLOUD_PLACEMENTS.intersection((placement, submit_placement))) or agy_remote_unknown:
        if submit_placement != placement or sub_ev.get("agent") != "agy":
            return 1, {"released": False, "reason": "invalid_remote_submit"}
        stopped, proof = workro_dispatch.exec_local.verify_agy_cloud_terminal_stopped(
            sub_ev, state_dir=ledger.state_dir, task_id=task_id, runner=command_runner, config_dir=config_dir,
        )
        if not stopped:
            if state["unknown_submitted"]:
                return 1, {"released": False, "reason": proof, "proof": "agy_terminal_show", "dispatch_id": sub_ev["sample_ref"]}
            return 1, {"released": False, "reason": proof}
    elif remote_dispatch.CODEX_CLOUD_PLACEMENT in (placement, submit_placement):
        if submit_placement != placement or sub_ev.get("agent") != "codex":
            return 1, {"released": False, "reason": "invalid_remote_submit"}
        if not state["unknown_submitted"]:
            return 1, {"released": False, "reason": "submission_live"}
        proof = "codex_cloud_operator_release"
    else:
        stop_state, stop_reason = workro_dispatch.exec_local.confirm_orca_operator_stop(
            sub_ev, end_task=stop_detail is not None, resolved_placement=placement, runner=command_runner,
            config_dir=config_dir, state_dir=ledger.state_dir,
        )
        if stop_state != workro_dispatch.exec_local.STOP_CONFIRMED:
            if stop_detail is not None and stop_state == workro_dispatch.exec_local.STOP_UNCONFIRMED:
                stop_detail.update(reason=stop_reason, fields=_stopped_base_fields(sub_ev, node, state, task_id))
            if state["unknown_submitted"] or state["done"]:
                live = stop_state == workro_dispatch.exec_local.STOP_WORKER_LIVE
                return 1, {"released": False, "reason": "orca_worker_show_live" if live else stop_reason,
                           "proof": "orca_worker_show", "dispatch_id": sub_ev["sample_ref"]}
            return 1, {"released": False, "reason": "submission_live"}
        proof = "orca_worker_show"
    if not reason_text:
        return 2, {"released": False, "reason": "release_reason_required"}
    ts = datetime.now(timezone.utc).timestamp()
    base_fields = _stopped_base_fields(sub_ev, node, state, task_id)
    worker_release = {**base_fields, "type": "worker_release", "state": "stopped_and_released",
                      "status": "stopped_and_released", "reason": reason_text, "command": f"proof:{proof}", "timestamp": ts}
    if state["done"]:
        ledger.append(worker_release)
    else:
        ledger.append_many([
            {**base_fields, "type": "receipt", "state": "failed", "status": "failed", "reason": "operator_stopped", "exit_code": 1, "timestamp": ts},
            worker_release,
            {**base_fields, "type": "release", "status": "attempt_failed", "reason": reason_text, "timestamp": ts},
        ])
    return 0, {"released": True, "node": node_id, "dispatch_id": sub_ev["sample_ref"], "reason": "operator_stopped"}


def _release_unknown_verified_stopped(ledger, fresh, node_id, reason_text, *, runner=None, config_dir=None):
    """Release an unknown_submitted attempt that names its dispatch, once the confirmed-stop proof holds.

    Only the node's current attempt and fence are eligible, and only while its latest unknown row
    carries the dispatch id of the open submit. Without a dispatch id the row stays refused.
    """
    from . import dispatch as workro_dispatch
    refused = (1, {"released": False, "reason": "unknown_submitted"})
    _, node, scheduler = _find_release_node_context(fresh, ledger, node_id)
    if node is None:
        return 1, {"released": False, "reason": "unknown_node"}
    state = scheduler._replay_locked()["states"][node_id]
    if not state["unknown_submitted"] or state["done"] or state["attempt"] < 1 or state["fence"] < 1:
        return refused
    attempt, fence, task_id = state["attempt"], state["fence"], workro_dispatch.node_task_id(node)
    unknown_idx = workro_dispatch._rfind(
        fresh, lambda ev: ev.get("type") == "unknown_submitted" and ev.get("node") == node_id and ev.get("fence") == fence,
    )
    if unknown_idx < 0:
        return refused
    unknown_ev = fresh[unknown_idx]
    dispatch_id = unknown_ev.get("sample_ref")
    if (
        not isinstance(dispatch_id, str) or not dispatch_id.strip()
        or unknown_ev.get("attempt", attempt) != attempt
        or unknown_ev.get("graph", task_id) != task_id
    ):
        return refused
    bound = (node_id, attempt, fence, dispatch_id)
    after = [
        ev
        for ev in fresh[unknown_idx + 1:]
        if (ev.get("node"), ev.get("attempt"), ev.get("fence"), ev.get("sample_ref")) == bound
        and ev.get("graph", task_id) == task_id
    ]
    worker_release = next(
        (ev for ev in reversed(after) if ev.get("type") == "worker_release" and ev.get("status") == "stopped_and_released"),
        None,
    )
    if worker_release is not None:
        if not any(ev.get("type") == "release" and ev.get("status") == "attempt_failed" for ev in after):
            base_fields = _stopped_base_fields(worker_release, node, state, task_id)
            try:
                ledger.append({**base_fields, "type": "release", "status": "attempt_failed",
                               "reason": worker_release["reason"], "timestamp": worker_release["timestamp"]})
            except (OSError, LedgerError):
                return 1, {"released": False, "reason": "attempt_release_write_failed", "dispatch_id": dispatch_id}
        return 0, {"released": True, "node": node_id, "dispatch_id": dispatch_id, "reason": "operator_stopped"}
    _, unknown = workro_dispatch._resolve_inflight_entries(fresh)
    if node_id not in unknown:
        return refused
    entry = {"node": node_id, "attempt": attempt, "fence": fence, "sample_ref": dispatch_id,
             "resolved_placement": unknown[node_id][0]}
    ctx = {"state": state, "node": node, "task_id": task_id}
    return _release_verified_stopped(
        ledger, fresh, ctx, [entry], reason_text, runner=runner, config_dir=config_dir,
    )


def _resolve_stop_worker_cmd(sub_ev, *, resolved_placement=None, config_dir=None):
    """Return a local argv or the recorded remote configuration for bound cleanup."""
    from . import dispatch as workro_dispatch, orca_remote
    dispatch_id = sub_ev.get("sample_ref")
    if orca_remote.is_orca_submit_event(sub_ev):
        if resolved_placement not in (None, orca_remote.PLACEMENT):
            return None, None, "unsupported_placement"
        if not orca_remote.is_valid_dispatch_id(dispatch_id):
            return None, None, "invalid_dispatch_id"
        orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=config_dir, check_exec=False)
        if orca_err or orca_cfg is None or not orca_cfg.enabled:
            return None, None, orca_err or "remote_a_orca_unconfigured"
        recorded_env, _ = orca_remote.parse_environment_binding(sub_ev.get("reason"))
        if recorded_env is None:
            return None, None, "missing_recorded_orca_environment"
        eff_cfg = dataclasses.replace(orca_cfg, environment=recorded_env)
        return eff_cfg, float(eff_cfg.timeouts.release_s), None

    if sub_ev.get("placement") == "local_non_repo" or resolved_placement != "local":
        return None, None, "unsupported_placement"
    if not workro_dispatch.exec_local._is_valid_dispatch_id(dispatch_id):
        return None, None, "invalid_dispatch_id"
    try:
        orca_cmd = workro_dispatch.exec_local.load_local_exec_config(config_dir=config_dir).orca_cmd
    except workro_dispatch.exec_local.ExecLocalError:
        orca_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
    return [
        orca_cmd,
        "orchestration",
        "worker-stop",
        "--environment",
        workro_dispatch.exec_local.orca_probe.LOCAL_ENVIRONMENT,
        "--dispatch",
        dispatch_id,
    ], 15.0, None


def _stop_node(ledger, node_id, reason_text, *, runner=None, config_dir=None):
    from . import cursor_cloud, dispatch as workro_dispatch, orca_remote, remote_dispatch
    if not reason_text:
        return 2, {"stopped": False, "reason": "stop_reason_required"}
    workro_dispatch._ledger._scan_raw_string("reason", reason_text)
    with ledger.exclusive_lock():
        ctx, reason = workro_dispatch.load_node_state(ledger, node_id, _find_release_node_context, reject_done=True)
        if ctx is None:
            return 1, {"stopped": False, "reason": reason}
        fresh = ctx["events"]
        inflight, unknown = workro_dispatch._resolve_inflight_entries(fresh)
        node_inflight = [entry for entry in inflight if entry["node"] == node_id]
        if node_id in unknown:
            return 1, {"stopped": False, "reason": "unknown_submitted"}
        state, _, task_id = ctx["state"], ctx["node"], ctx["task_id"]
        if workro_dispatch.unresolved_write_ahead(fresh, node_id) or cursor_cloud.has_inflight_claim(ledger.state_dir, task_id, node_id):
            return 1, {"stopped": False, "reason": "unresolved_write_ahead"}
        if len(node_inflight) > 1:
            return 1, {"stopped": False, "reason": "multiple_inflight_submits"}
        # A durable worker_release can precede either or both terminal rows.
        # Finish that release for this node only, preserving its original failure.
        if remote_dispatch.reconcile_released_orca_failures(ledger, node_id=node_id):
            return 1, {"stopped": False, "reason": "no_inflight_submit", "recovered": True}
        if not node_inflight:
            prev_rec = _latest_operator_stopped_receipt(fresh, node_id, state)
            if prev_rec is not None:
                payload = {"stopped": True, "already_stopped": True, "node": node_id, "reason": "already_stopped"}
                if prev_rec.get("sample_ref"):
                    payload["dispatch_id"] = prev_rec["sample_ref"]
                return 0, payload
            return 1, {"stopped": False, "reason": "no_inflight_submit"}
        entry = node_inflight[0]
        if not state["active"] or state["fence"] < 1 or state["attempt"] < 1 or entry.get("attempt") != state["attempt"] or entry.get("fence") != state["fence"]:
            return 1, {"stopped": False, "reason": "no_inflight_submit"}
        sub_ev = next(
            (
                ev for ev in reversed(fresh)
                if workro_dispatch._is_open_submit(ev)
                and ev.get("node") == node_id
                and ev.get("attempt") == entry["attempt"]
                and ev.get("fence") == entry["fence"]
                and ev.get("sample_ref") == entry.get("sample_ref")
            ),
            None,
        )
        if sub_ev is None:
            return 1, {"stopped": False, "reason": "no_inflight_submit"}
        target, stop_timeout_s, cmd_err = _resolve_stop_worker_cmd(
            sub_ev,
            resolved_placement=entry.get("resolved_placement"),
            config_dir=config_dir,
        )
        if cmd_err is not None or target is None:
            payload = {"stopped": False, "node": node_id, "reason": cmd_err or "unsupported_placement"}
            if cmd_err == "unsupported_placement":
                placement = entry.get("resolved_placement") or sub_ev.get("placement")
                if placement:
                    payload["placement"] = placement
            return 1, payload
        dispatch_id = sub_ev["sample_ref"]
        active_runner = workro_dispatch.adapt_command_runner(runner) or workro_dispatch.exec_local.default_runner

        def stop(argv, env):
            try:
                result = workro_dispatch.exec_local._invoke_runner(
                    active_runner, argv, cwd=None, env=env, timeout=stop_timeout_s,
                )
            except Exception:
                return 1
            doc = workro_dispatch.exec_local._try_parse_json_obj(result.stdout)
            return 1 if doc is not None and doc.get("ok") is False else result.returncode

        env = workro_dispatch.exec_local._scrubbed_worker_env()
        if isinstance(target, orca_remote.OrcaRemoteConfig):
            rc, refusal = orca_remote.run_worker_cleanup(
                target, events=fresh, graph=task_id, node=node_id, attempt=state["attempt"], fence=state["fence"],
                dispatch_id=dispatch_id, verb="worker-stop", env=env, spawn=stop,
            )
            if refusal:
                return 1, {"stopped": False, "node": node_id, "reason": refusal}
        else:
            rc = stop(target, env)
        if rc != 0:
            return 1, {"stopped": False, "node": node_id, "dispatch_id": dispatch_id, "reason": "worker_stop_failed"}
        stop_detail = {}
        rel_code, rel_payload = _release_verified_stopped(
            ledger, fresh, ctx, node_inflight, reason_text, runner=runner, config_dir=config_dir, stop_detail=stop_detail,
        )
        if rel_code != 0 and stop_detail.get("reason"):
            # worker-stop ran but the stop is not confirmed (a read failed or a check did not pass):
            # record writer_unconfirmed with the named reason and keep the writer and its seat held.
            ledger.append({
                **stop_detail["fields"], "type": "receipt", "state": "writer_unconfirmed", "status": "failed",
                "reason": stop_detail["reason"], "exit_code": 1, "timestamp": datetime.now(timezone.utc).timestamp(),
            })
            return 1, {"stopped": False, "node": node_id, "dispatch_id": dispatch_id, "reason": stop_detail["reason"]}
        if rel_code != 0:
            fail_reason = "stop_not_verified" if rel_payload.get("reason") == "submission_live" else (rel_payload.get("reason") or "stop_not_verified")
            return rel_code, {"stopped": False, "node": node_id, "dispatch_id": dispatch_id, "reason": fail_reason}
        return 0, {
            "stopped": True,
            "released": True,
            "node": node_id,
            "dispatch_id": rel_payload["dispatch_id"],
            "reason": rel_payload["reason"],
        }


def _is_operator_stopped_review_receipt(events, node_id, *, execution=None):
    from . import remote_dispatch
    from .host_reservations import unknown_submitted_nodes
    if node_id in unknown_submitted_nodes(events):
        return False
    tail, _, sub_pair = remote_dispatch._latest_claim_submit(events, node_id)
    if sub_pair is None:
        return False
    sub_idx, sub_ev = sub_pair
    if sub_ev.get("node_type") != "review":
        return False
    sub_att, sub_did, sub_fence = sub_ev.get("attempt"), sub_ev.get("sample_ref"), sub_ev.get("fence")
    if execution is not None and (sub_att, sub_did, sub_fence) != (execution.attempt_id, execution.dispatch_id, execution.fence):
        return False
    after = [ev for ev in tail[sub_idx + 1:] if ev.get("node") == node_id]
    if any(ev.get("type") == "reject" and (sub_fence is None or ev.get("fence") in (None, sub_fence)) for ev in after):
        return False
    if any(ev.get("type") == "release" and ev.get("status") == "released" and (sub_fence is None or ev.get("fence") in (None, sub_fence)) for ev in after):
        return False
    latest_rec = next(
        (
            ev for ev in reversed(after)
            if ev.get("type") == "receipt"
            and (ev.get("attempt"), ev.get("sample_ref"), ev.get("fence")) == (sub_att, sub_did, sub_fence)
            and (ev.get("status") not in ("before_submit_point", "backpressure") or remote_dispatch.is_needs_human_receipt(ev))
        ),
        None,
    )
    return (
        latest_rec is not None
        and latest_rec.get("status") == "failed"
        and latest_rec.get("state") == "failed"
        and latest_rec.get("reason") == "operator_stopped"
        and latest_rec.get("node_type") == "review"
    )


def _read_ledger_events_readonly(state_dir):
    resolved = os.path.realpath(os.path.expanduser(str(state_dir)))
    path = os.path.join(resolved, "ledger.jsonl")
    if not os.path.lexists(path):
        return resolved, []
    if os.path.islink(path) or not os.path.isfile(path):
        raise LedgerError("ledger path must be a regular file")
    events = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LedgerError(f"corrupt JSONL at line {lineno}: {exc}") from exc
            if not isinstance(obj, dict):
                raise LedgerError(f"non-dict ledger line at {lineno}")
            events.append(obj)
    return resolved, events


def _persist_readings_snapshot(state_dir, snapshot):
    """Best-effort atomic 0600 write of route's live readings snapshot for watchers outside the engine.

    Failed readings (carrying a reason) are never written; any write error is
    swallowed so persistence can never change the routing result.
    """
    if not isinstance(snapshot, dict) or "reason" in snapshot:
        return False
    temporary_path = None
    try:
        payload = json.dumps(snapshot, sort_keys=True).encode("utf-8")
        fd, temporary_path = tempfile.mkstemp(prefix=".readings-snapshot-", suffix=".tmp", dir=state_dir)
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary_path, os.path.join(state_dir, "readings-snapshot.json"))
        temporary_path = None
        return True
    except Exception:
        return False
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def _split_route_fn(runner, gateway_runner, *, clock=time.monotonic, sleep=time.sleep):
    """Route the decompose diagnose node, waiting while local capacity can clear; no ledger, no reservations."""
    from . import host_busy, rework_writer, route as workro_route, split_worker
    policy_ref = []

    def route_once(node):
        load_cfg = _lazy_attr("load_config")
        route_fn_target = _lazy_attr("route_node")
        keyallow_mod = _lazy_attr("keyallow")
        readings_mod = _lazy_attr("readings")
        cfg_dir = resolve_config_dir()
        load_kw = {"config_dir": cfg_dir, "enforce_launch_qualification": False}
        if policy_ref and load_cfg is workro_route.load_config:
            load_kw["_repo_policy"] = policy_ref[0]
        config = load_cfg(**load_kw)
        if not isinstance(config, dict) or "reason" in config:
            return {"reason": config.get("reason") if isinstance(config, dict) else "invalid_routing_config"}
        pdec = workro_policy.classify_repo_policy(node.get("repo"), config.get("repo_policy"))
        if "data_level" in node:
            derived_level = node["data_level"]
            if type(derived_level) is not str or derived_level not in workro_policy.VALID_DATA_LEVELS:
                return {"reason": workro_policy.INVALID_DATA_LEVEL_REASON}
            if derived_level == workro_policy.NO_MODEL_LEVEL:
                return {"reason": workro_policy.DATA_LEVEL_NO_MODEL_REASON}
        else:
            if not pdec.ok:
                return {"reason": pdec.reason or workro_policy.POLICY_UNREADABLE_REASON}
            derived_level = pdec.policy_level
        trusted_local_only = bool(
            pdec.ok
            and pdec.provenance in ("trusted_local_only", "trusted_normal")
            and (pdec.trusted_local_only or derived_level == "local_only")
        )
        node = {**node, "data_level": derived_level, "data": _derive_node_data(node.get("repo"), derived_level, config)}
        gateway_exec = gateway_runner if gateway_runner is not None else runner
        try:
            provider = keyallow_mod.make_key_allow_provider(lanes_cfg=config["lanes"], routing_cfg=config["routing"], config_dir=cfg_dir, runner=gateway_exec, settings=config.get("settings"))
        except ConfigFileError as exc:
            return {"reason": str(exc)}
        snapshot_kwargs = {"key_allow_provider": provider, "config_dir": cfg_dir}
        if "limits" in config: snapshot_kwargs["parsed_limits"] = readings_mod.parse_limits(config["limits"])
        if runner is not None: snapshot_kwargs["run_cmd"] = runner
        snapshot = readings_mod.snapshot(**snapshot_kwargs)
        if isinstance(snapshot, dict) and "reason" in snapshot: return {"reason": snapshot["reason"]}
        route_kw = {"trusted_local_only": trusted_local_only} if route_fn_target is workro_route.route else {}
        return route_fn_target(node, config, snapshot, datetime.now(timezone.utc).isoformat(), **route_kw)

    def route_fn(node):
        deadline = clock() + split_worker.DEFAULT_TIMEOUT_S
        while True:
            result = route_once(node)
            if (result.get("reason") != "no_legal_candidate"
                    or not rework_writer.capacity_exclusion_can_clear(result.get("excluded") or (), resolve_config_dir())):
                return result
            left = deadline - clock()
            if left <= 0:
                return result
            sleep(min(host_busy.PAUSE_S, left))

    route_fn._policy_ref = policy_ref
    return route_fn


def _saved_go_revision(workers, brief, worker_dir):
    """Recover the dispatched revision when validation now describes the same refused plan differently."""
    from . import accept_fs, intake_split, split_worker
    request, heading, findings = brief.rpartition("\n# Revise the plan\n")
    _, marker, plan = findings.rpartition("\nRefused plan:\n")
    if not heading or not marker:
        return brief
    requests = (request, request.replace(intake_split._ESTIMATE_REQUIREMENT, "", 1))
    first_workers = {worker_dir(text) for text in requests}
    for path in workers.glob("*/state.json"):
        directory = path.parent
        if directory in first_workers or directory.is_symlink():
            continue
        state = split_worker._load_state(directory)
        if state.get("status") == "closed":
            continue
        attempt = state.get("attempt")
        if type(attempt) is not int:
            raise intake_split.SplitRefused("split_state_unreadable", f"invalid split attempt in {directory}")
        spec, error = accept_fs._read_small_regular_text(
            directory / f"attempt-{attempt}.spec.md", anchor_dir=workers,
            max_bytes=len(brief.encode("utf-8")) + split_worker.MAX_REPLY_BYTES,
        )
        if error:
            raise intake_split.SplitRefused("split_state_unreadable", f"invalid split spec in {directory}")
        saved, _, _ = spec.rpartition("\n\n# Read-only worker contract\n")
        revision = intake_split.RevisionBrief(saved + "\n")
        if (any(revision.startswith(text + heading) for text in requests)
                and revision.endswith(marker + plan) and worker_dir(revision) == directory):
            return revision
    return brief


def _split_worker_source(root_dir, base_sha, runner, *, go_run=False):
    """Resume a worker dispatched before the estimate paragraph changed the brief cache key."""
    from . import intake_split, split_worker
    source = split_worker.worker_reply_source(root_dir, runner=runner)
    workers = Path(os.path.realpath(root_dir)) / "split-workers"

    def _resolve_cached_brief(brief, node):
        def worker_dir(text):
            key = json.dumps([node["repo"], base_sha, text], ensure_ascii=True, separators=(",", ":"))
            return workers / hashlib.sha256(key.encode("utf-8")).hexdigest()

        if workers.is_dir() and not os.path.lexists(worker_dir(brief) / "state.json"):
            previous = brief.replace(intake_split._ESTIMATE_REQUIREMENT, "", 1)
            directory = worker_dir(previous)
            if os.path.lexists(directory / "state.json"):
                # Keep the worker's locking, state validation and distinction between first and revised replies.
                return type(brief)(previous)
            if go_run and isinstance(brief, intake_split.RevisionBrief):
                # A go run has its own locked directory. Standalone split shares a root across goals.
                return _saved_go_revision(workers, brief, worker_dir)
        return brief

    def reply(brief, node, decision):
        return source(_resolve_cached_brief(brief, node), node, decision)

    reply.recover_existing = lambda brief, node: source.recover_existing(_resolve_cached_brief(brief, node), node)
    return reply


def _run_split(args, reply_source, route_fn, runner, gateway_runner):
    from . import intake_split
    if route_fn is None:
        route_fn = _split_route_fn(runner, gateway_runner)
    if reply_source is None:
        reply_source = (intake_split.reply_file_source(args.reply_file) if args.reply_file is not None
                        else _split_worker_source(args.state_dir or _state_dir(), args.base_sha, runner))
    try:
        paths = intake_split.split_goal(args.goal, args.repo, args.base_sha, args.out, route_fn=route_fn,
                                        reply_source=reply_source, risk=args.risk, repo_id=args.repo_id)
    except intake_split.SplitRefused as exc:
        message, payload = intake_split.render_refusal(exc)
        if args.reply_file is None and (exc.kind in ("scope", "missing_est_lines") or exc.message.startswith("plan_check:")):
            note = "The parsed plan failed validation. A new go run is needed."
            message = f"{message}\n{note}"
            payload = json.dumps({**exc.as_dict(), "note": note}, sort_keys=True)
        print(message, file=sys.stderr)
        print(payload)
        return 1
    _emit({"ok": True, "task_specs": [str(path) for path in paths]})
    return 0


_PARSED_SPLIT_REFUSALS = frozenset({"scope", "plan_check", "missing_est_lines", "data_level_policy_mismatch",
                                    "placement_constraint_policy_mismatch"})


class _GoRunLock:
    def __init__(self, run_dir, *, create):
        from . import entry
        self._fd, self.refusal, fd = None, None, None
        if not create and (run_dir.is_symlink() or not run_dir.is_dir()):
            self.refusal = entry._refused("handoff", "unknown_run"); return
        try:
            if create: run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(run_dir / "run.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK, 0o600)
            if not stat.S_ISREG(os.fstat(fd).st_mode): raise OSError("not regular")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            jpath = run_dir / "journal.json"
            if not create and (jpath.is_symlink() or not jpath.is_file()):
                os.close(fd); self.refusal = entry._refused("handoff", "unknown_run"); return
            self._fd = fd
        except (BlockingIOError, OSError) as exc:
            if fd is not None: os.close(fd)
            self.refusal = entry._refused("handoff", "run_busy" if isinstance(exc, BlockingIOError) else "run_lock_unavailable")
    def __enter__(self): return self
    def __exit__(self, *exc):
        if self._fd is not None: fd, self._fd = self._fd, None; os.close(fd)


DRIVE_TIMEOUT_SECONDS = 5400
_SLOT_CLEANUP_SUFFIX = " slot ended with the driver"


def _is_drive_timeout_reason(reason):
    return (reason.startswith("timed out waiting for ")
            or " call timed out with " in reason
            or "collect_timeout" in reason)


def _format_timeout_limit(timeout_s):
    value = float(timeout_s)
    return f"{int(value)}s" if value.is_integer() else f"{value:g}s"


def _drive_failure_reason(stderr, rc, *, timeout_s=None):
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    reason = None
    for line in reversed(lines):
        if line.startswith("workro-run: "):
            candidate = line[12:].strip() or "drive_failed"
            if candidate.endswith(_SLOT_CLEANUP_SUFFIX):
                continue
            reason = candidate
            break
    if reason is None:
        reason = next(
            (line for line in reversed(lines)
             if "Next command:" not in line and not line.endswith(_SLOT_CLEANUP_SUFFIX)),
            f"workro_run_exit_{rc}" if rc else "missing_pr",
        )
    if timeout_s is not None and _is_drive_timeout_reason(reason):
        limit = _format_timeout_limit(timeout_s)
        if limit not in reason:
            reason = f"{reason} (limit {limit})"
    return reason


def _workro_bin():
    cand = Path(os.path.realpath(__file__)).parents[2] / "bin" / "workro"
    return str(cand) if cand.is_file() and os.access(cand, os.X_OK) else "workro"


@contextlib.contextmanager
def _with_env(updates, *, remove=()):
    saved = {k: os.environ.get(k) for k in (*updates, *remove)}
    for key in remove:
        os.environ.pop(key, None)
    os.environ.update(updates)
    try: yield
    finally:
        for k, prev in saved.items():
            if prev is None: os.environ.pop(k, None)
            else: os.environ[k] = prev


_GO_BASE_FETCH_TRIES = 3
_GO_BASE_FETCH_PAUSES_S = (2.0, 5.0)


class _GoBaseShaTryFailed(Exception):
    """One attempt to read remote main for go base_sha failed; the outer loop may retry."""


class _DefaultPollInterval:
    """Read the default of entry_wait on use, so that defining _GoDeps does not load that module."""

    def __get__(self, _obj, _owner=None):
        from .entry_wait import DEFAULT_POLL_INTERVAL_S
        return DEFAULT_POLL_INTERVAL_S


class _GoDeps:
    wait_poll_interval = _DefaultPollInterval()
    parts_as_runs = True  # Each part of a split order is a run of its own.
    sweeping = False
    detached = False  # Nobody reads the output of a scan that _scan_soon started.
    launch_session = {}
    _auto = False  # True for a resume that a scan started.
    notified_wait = None
    on_wait = None
    before_phase = None
    known_stop = None  # Time of the stop file that a resume found.

    def __init__(self, args, state_root, split_reply_source, split_route_fn, runner, gateway_runner):
        from . import entry_wait
        self.env, self._state_root = dict(os.environ), str(state_root)
        self.launch_session = {}
        self._auto = getattr(args, "auto_resume", None) is not None
        self._resuming, self._run, self._repo, self._checkout = args.resume is not None, args.resume or "", args.repo or "", ""
        self._split_reply_source, self._split_route_fn, self._runner, self._gateway_runner = split_reply_source, split_route_fn, runner, gateway_runner
        self._launch, self._config_checked, self._wave_commit = None, False, None
        self._base_branches = {}
        self._peer_wait_duration = entry_wait.DEFAULT_WAIT_DEADLINE_S
        self._peer_wait_deadline_at = None
        self.split_via = ""  # How the last split got its plan: passed_through or model.
        self.phases = {"handoff": self._handoff, "ship": self._ship}

    def clock(self): return time.time()
    def sleep(self, seconds):
        if self.on_wait:
            self.on_wait()
        time.sleep(seconds)

    @property
    def wait_deadline(self):
        """Give before_phase the budget remaining since the first announcement."""
        if self._peer_wait_deadline_at is None:
            return self._peer_wait_duration
        return max(0, self._peer_wait_deadline_at - self.clock())

    @wait_deadline.setter
    def wait_deadline(self, seconds):
        self._peer_wait_duration = seconds

    def _observe_peer_registry(self, observe, *, announcing=False):
        from . import entry, host_reservations
        if self._peer_wait_deadline_at is None:
            self._peer_wait_deadline_at = self.clock() + self.wait_deadline
        first = True
        # A later wave still gets a normal first observation after a long ship.
        while True:
            timeout = host_reservations.DEFAULT_LOCK_TIMEOUT_S
            if not first:
                remaining = self.wait_deadline
                if remaining <= 0:
                    break
                timeout = min(timeout, remaining)
            try:
                result = observe(timeout)
            except host_reservations.HostReservationError as exc:
                if announcing and exc.code != "reservation_lock_timeout":
                    raise entry.PhaseRefused(exc.code, self.resume_command()) from exc
                if first:
                    print(f"workro go: {exc.code}", file=sys.stderr)
                    first = False
                remaining = self.wait_deadline
                if remaining > 0:
                    self.sleep(min(self.wait_poll_interval, remaining))
            else:
                if first or self.wait_deadline > 0:
                    return result
                break
        raise entry.PhaseRefused("awaiting_files", self.resume_command())

    def session_env(self):
        return {**self.env, **self.launch_session}

    def announce_run(self, run_id):
        try:
            if sys.stderr is None:
                raise OSError("standard error is closed")
            print(f"workro go: run {run_id}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            # print() would send later messages to standard output, or fail again
            # and change the outcome or the exit code of the run.
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
        if not self._auto:
            _scan_soon(self.session_env())
        if not self._resuming:
            self._note_session_bot(run_id)

    def _note_session_bot(self, run_id):
        from . import notify
        if not self._state_root or not notify.origin_from_env(self.env):
            return
        try:
            argv = [_resolve_local_orca_cmd(None, self.env), "bot", "list", "--json"]
            proc = subprocess.run(argv, capture_output=True, timeout=5, env=dict(self.env), check=False)
            if proc.returncode != 0:
                return
            parsed = json.loads(proc.stdout)
        except (OSError, ValueError, TypeError, RuntimeError, subprocess.TimeoutExpired):
            return
        if not isinstance(parsed, dict) or parsed.get("ok") is False or parsed.get("error"):
            return
        result = parsed.get("result")
        bots = result.get("bots") if isinstance(result, dict) else None
        if not isinstance(bots, list):
            return
        bot_id = next((row.get("id") for row in bots if isinstance(row, dict) and row.get("self") is True), None)
        if not notify._valid_bot_id(bot_id):
            return
        run_dir = Path(self._state_root) / "entry" / run_id
        try:
            notify._atomic_write(run_dir / notify.SESSION_BOT_FILENAME, json.dumps({"bot": bot_id}, sort_keys=True) + "\n")
        except OSError:
            return

    def announce_state_dir(self, state_dir):
        from . import host_reservations
        def register(timeout):
            host_reservations.register_state_dir(state_dir, config_dir=resolve_config_dir(), lock_timeout_s=timeout)

        self._observe_peer_registry(register, announcing=True)

    def peer_state_dirs(self, *, timeout=None):
        from . import host_reservations
        def read(timeout):
            cfg_dir = host_reservations._resolve_validated_config_dir(resolve_config_dir(), create=False)
            if not cfg_dir.exists():
                return []
            with host_reservations._host_lock(cfg_dir, timeout):
                doc = host_reservations._read_registry_locked(cfg_dir)
                return list(doc["state_dirs"])

        return self._observe_peer_registry(read) if timeout is None else read(timeout)

    def read_state_dirs(self):
        """Read the registry without its lock: the file is always replaced as a whole."""
        from . import host_reservations
        cfg_dir = host_reservations._resolve_validated_config_dir(resolve_config_dir(), create=False)
        return host_reservations._read_registry_locked(cfg_dir)["state_dirs"]

    def default_entry_dir(self): return Path(_state_dir()).resolve() / "entry"

    def _bind(self, journal):
        self._run, self._repo, self._checkout = journal.get("run") or self._run, journal.get("repo") or self._repo, journal.get("checkout") or self._checkout
    def _check_launch_config(self):
        from . import engine_checkout, entry
        if not self._config_checked:
            try: engine_checkout.check_launch_config(config_dir=resolve_config_dir(), environ=self.env)
            except engine_checkout.EngineCheckoutRefused as exc: raise entry.PhaseRefused(exc.reason) from exc
            self._config_checked = True
    def _resolve_pointer_commit(self, resume_cmd=""):
        from . import engine_checkout, entry
        cfg_dir = resolve_config_dir()
        try:
            droot = engine_checkout.deploy_root(cfg_dir, self.env)
            if droot is None:
                raise engine_checkout.EngineCheckoutRefused(
                    "engine_deploy_root_unset",
                    "deploy root is unset; set WORKRO_DEPLOY_ROOT or deploy.json deploy_root",
                )
            pointer = engine_checkout.read_pointer(droot)
            if pointer is None:
                raise engine_checkout.EngineCheckoutRefused("engine_pointer_missing", "last-deployed pointer is missing")
        except engine_checkout.EngineStartRefused as exc:
            print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
            raise entry.PhaseRefused(exc.reason, resume_cmd) from exc
        return pointer
    def _wave_engine_json_commit(self, journal, resume_cmd=""):
        from . import engine_pin, entry
        # Only the batch record pins an old go journal. Individual children can
        # already have PRs in the ledger even when the batch has no record.
        batch_dir = Path(journal["state_dir"]) / "runs" / entry._wave_batch_id(journal)
        try:
            record = engine_pin.read_record(batch_dir)
        except engine_pin.EngineStartRefused as exc:
            print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
            raise entry.PhaseRefused(exc.reason, resume_cmd) from exc
        return record.get("commit") if record else None
    def engine_commit(self, journal):
        self._bind(journal)
        return self._resolve_pointer_commit(self.resume_command(journal))
    def _prepare_launch(self, *, commit=None, allow_create=True, resume_cmd="", refresh=False):
        from . import engine_checkout, entry
        if not refresh and self._launch is not None and commit is not None and self._launch[0].commit == commit:
            return self._launch
        cfg_dir = resolve_config_dir()
        try:
            info = engine_checkout.prepare_engine_checkout(
                config_dir=cfg_dir, environ=self.env, commit=commit, allow_create=allow_create,
            )
            launch_env = engine_checkout.build_launch_env(info, self.env | self.launch_session)
        except engine_checkout.EngineCheckoutRefused as exc:
            print(f"engine_checkout: {exc.reason}: {exc.detail}", file=sys.stderr)
            raise entry.PhaseRefused(exc.reason, resume_cmd) from exc
        launch_env.update(WORKRO_CONFIG_DIR=str(cfg_dir), PYTHONDONTWRITEBYTECODE="1")
        launch_env.setdefault("WORKRO_DEPLOY_ROOT", str(info.deploy_root))
        self._launch, self._config_checked, self._wave_commit = (info, launch_env), True, info.commit
        return self._launch
    def prepare_engine(self, run_dir, journal, *, phase):
        self._bind(journal)
        resume_cmd = self.resume_command(journal)
        recorded = journal.get("engine_commit") or ""
        if recorded:
            info, _ = self._prepare_launch(
                commit=recorded, allow_create=not journal.get("engine_prepared"), resume_cmd=resume_cmd, refresh=True,
            )
            return info.commit, True
        if phase == "drive":
            existing = self._wave_engine_json_commit(journal, resume_cmd)
            if existing is not None:
                info, _ = self._prepare_launch(commit=existing, allow_create=False, resume_cmd=resume_cmd, refresh=True)
                return info.commit, True
        pointer = self._resolve_pointer_commit(resume_cmd)
        info, _ = self._prepare_launch(commit=pointer, allow_create=True, resume_cmd=resume_cmd, refresh=True)
        return info.commit, True
    def _handoff(self, run_dir, journal, *, deps):
        from . import entry_handoff
        self._bind(journal)
        if entry_handoff._ready(self.env):
            commit = journal.get("engine_commit") or None
            resume_cmd = self.resume_command(journal) if commit else ""
            info, _ = self._prepare_launch(
                commit=commit, allow_create=not journal.get("engine_prepared"), resume_cmd=resume_cmd, refresh=True,
            )
            res = entry_handoff.run(run_dir, journal, deps=deps)
            if res["status"] == "done" and (journal.get("engine_commit") != info.commit or not journal.get("engine_prepared")):
                res["updates"] = {**res["updates"], "engine_commit": info.commit, "engine_prepared": True}
            return res
        self._check_launch_config()
        return entry_handoff.run(run_dir, journal, deps=deps)
    def _ship(self, run_dir, journal, *, deps):
        from . import entry_ship
        if not self._auto:
            _scan_soon(self.session_env())
        self._bind(journal)
        return entry_ship.run(run_dir, journal, deps=deps)
    def lock(self, run_dir): self._run = Path(run_dir).name; return _GoRunLock(Path(run_dir), create=not self._resuming)
    def part_lock(self, run_dir): return _GoRunLock(run_dir, create=True)
    def scan(self): _scan_soon(self.session_env())
    def start_part(self, run_dir):
        from . import entry_sweep
        return entry_sweep.spawn(run_dir, _workro_bin(), self.session_env(), "--part")
    def origin(self):
        from . import notify
        return notify.origin_from_env(self.env)

    def checkout(self, repo):
        from . import dispatch as workro_dispatch, entry
        try: path = workro_dispatch.exec_local.load_local_exec_config(config_dir=resolve_config_dir()).repos.get(repo)
        except workro_dispatch.exec_local.ExecLocalError as exc: raise entry.PhaseRefused(exc.code) from exc
        if not path or not os.path.isdir(path): raise entry.PhaseRefused("missing_repo_checkout")
        self._check_launch_config()
        self._checkout = os.path.realpath(path); return self._checkout
    @property
    def agent(self):
        from . import dispatch as workro_dispatch
        try: agents = workro_dispatch.exec_local.load_local_exec_config(config_dir=resolve_config_dir()).agents
        except workro_dispatch.exec_local.ExecLocalError: agents = {}
        return agents.get("claude") or next(iter(agents.values()), "claude")
    def run(self, argv):
        cmd = [(_resolve_local_orca_cmd(None, self.env) if i == 0 and a == "orca" else a) for i, a in enumerate(argv)]
        return self._runner(cmd, cwd=None, env=self.env, timeout=60) if self._runner is not None else subprocess.run(cmd, capture_output=True, text=True, check=False, env=self.env, timeout=60)
    def _prefix(self): return [_workro_bin(), "--state-dir", self._state_root]
    def resume_command(self, journal=None):
        run_id = journal["run"] if isinstance(journal, dict) and journal.get("run") else self._run
        return shlex.join([*self._prefix(), "go", "--resume", run_id])
    def go_command(self, repo, risk): return shlex.join([*self._prefix(), "go", "<requirement>", "--repo", repo, "--risk", risk])
    def manual_command(self, phase, journal): return self.go_command(journal["repo"], journal["risk"]) if phase == "go" else self.resume_command(journal)

    @staticmethod
    def _parse_ls_remote_default_branch(stdout, is_valid_branch):
        symref_branch = None
        has_head_sha = False
        for raw_line in (stdout or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            if len(parts) != 2 or parts[1] != "HEAD":
                continue
            left = parts[0]
            if left.startswith("ref: refs/heads/"):
                candidate = left[len("ref: refs/heads/"):]
                if is_valid_branch(candidate):
                    symref_branch = candidate
            elif len(left) in (40, 64) and all(c in "0123456789abcdef" for c in left.lower()):
                has_head_sha = True
        return symref_branch if symref_branch and has_head_sha else None

    def _detect_default_branch(self, repo_path, remote, cred_args, fetch_env, scratch, run_g, is_valid_branch):
        lsr = run_g([*cred_args, "ls-remote", "--symref", "--", remote, "HEAD"], cwd=scratch, env=fetch_env, t=15)
        if lsr.returncode == 0:
            detected = self._parse_ls_remote_default_branch(lsr.stdout, is_valid_branch)
            if detected is not None:
                return detected
        sym = run_g(["-C", repo_path, "symbolic-ref", "-q", "refs/remotes/origin/HEAD"], t=15)
        if sym.returncode == 0:
            raw_ref = sym.stdout.strip()
            prefix = "refs/remotes/origin/"
            if raw_ref.startswith(prefix):
                candidate = raw_ref[len(prefix):]
                if is_valid_branch(candidate):
                    return candidate
        return "main"

    def _base_sha_try(self, cfg, repo_path, remote, push_url, resume):
        from . import delivery, entry, plan_check as workro_plan_check
        git, local_env = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"], delivery.accept._clean_git_env()
        run_g = lambda args, *, cwd=None, env=local_env, t=60: subprocess.run([*git, *args], cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=t)
        with tempfile.TemporaryDirectory(prefix="workro-go-base-") as tmp:
            scratch = os.path.realpath(tmp)
            cred_args, fetch_env, cred_err = workro_plan_check.git_remote_opts(push_url, cfg.push_credential, {}, scratch, (repo_path, scratch)) if push_url else ([], local_env, None)
            if cred_err:
                raise entry.PhaseRefused("base_sha_unavailable", resume)
            r = run_g(["init", "-q", "--bare"], cwd=scratch, t=15)
            if r.returncode != 0:
                raise _GoBaseShaTryFailed()
            branch = self._detect_default_branch(
                repo_path, remote, cred_args, fetch_env, scratch, run_g, delivery.accept._is_valid_branch_name,
            )
            ref = f"refs/heads/{branch}"
            r = run_g([*cred_args, "fetch", "-q", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance", "--", remote, f"+{ref}:{ref}"], cwd=scratch, env=fetch_env)
            if r.returncode != 0:
                raise _GoBaseShaTryFailed()
            r = run_g(["-C", scratch, "rev-parse", "--verify", f"{ref}^{{commit}}"], t=15)
            sha = r.stdout.strip().lower() if r.returncode == 0 else ""
            if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
                raise _GoBaseShaTryFailed()
            imp = run_g(["-C", repo_path, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance", "--", scratch, ref])
            if imp.returncode != 0 or run_g(["-C", repo_path, "cat-file", "-e", f"{sha}^{{commit}}"], t=15).returncode != 0:
                raise _GoBaseShaTryFailed()
        return sha, branch

    def _entry_run_dir(self, journal=None):
        run_id = (journal.get("run") if isinstance(journal, dict) else None) or getattr(self, "_run", "")
        state_root = getattr(self, "_state_root", "")
        if state_root and isinstance(run_id, str) and run_id and Path(run_id).name == run_id and run_id not in (".", ".."):
            candidate = Path(state_root) / "entry" / run_id
            if journal is None or candidate.is_dir():
                return candidate
        if isinstance(journal, dict) and isinstance(journal.get("state_dir"), str) and journal["state_dir"]:
            return Path(journal["state_dir"]).parent
        return None

    def _record_base_branch(self, repo, sha, branch):
        from . import delivery, entry
        if not isinstance(branch, str) or not delivery.accept._is_valid_branch_name(branch):
            return
        cache = getattr(self, "_base_branches", None)
        if cache is None:
            cache = self._base_branches = {}
        cache[(repo, sha)] = branch
        run_dir = self._entry_run_dir()
        if run_dir is not None and not run_dir.is_symlink() and run_dir.is_dir():
            path = run_dir / "entry-base-branch.json"
            if not path.is_symlink():
                try:
                    entry._write_json(path, {"repo": repo, "base_sha": sha, "base_branch": branch})
                except OSError:
                    pass

    def _drive_base_branch(self, journal):
        from . import delivery
        is_valid = delivery.accept._is_valid_branch_name
        repo = journal.get("repo")
        base_sha = journal.get("base_sha")
        cache = getattr(self, "_base_branches", None)
        if isinstance(cache, dict):
            cached = cache.get((repo, base_sha))
            if isinstance(cached, str) and is_valid(cached):
                return cached
        run_dir = self._entry_run_dir(journal)
        if run_dir is not None and not run_dir.is_symlink() and run_dir.is_dir():
            path = run_dir / "entry-base-branch.json"
            try:
                if not path.is_symlink() and path.is_file():
                    doc = json.loads(path.read_text(encoding="utf-8"))
                    if (
                        isinstance(doc, dict)
                        and doc.get("repo") == repo
                        and doc.get("base_sha") == base_sha
                        and isinstance(doc.get("base_branch"), str)
                        and is_valid(doc["base_branch"])
                    ):
                        return doc["base_branch"]
            except (OSError, ValueError):
                pass
        explicit = journal.get("base_branch")
        if isinstance(explicit, str) and is_valid(explicit):
            return explicit
        return None

    def base_sha(self, repo):
        from . import delivery, dispatch as workro_dispatch, entry, plan_check as workro_plan_check
        resume = self.resume_command()
        try:
            cfg = workro_dispatch.exec_local.load_local_exec_config(config_dir=resolve_config_dir())
            repo_path = self._checkout or cfg.repos.get(repo)
            if not repo_path or not os.path.isdir(repo_path):
                raise entry.PhaseRefused("missing_repo_checkout", resume)
            git, local_env = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"], delivery.accept._clean_git_env()
            run_g = lambda args, *, cwd=None, env=local_env, t=60: subprocess.run([*git, *args], cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=t)
            push_url = cfg.repo_push_urls.get(repo)
            remote = push_url
            if not remote:
                got = run_g(["-C", repo_path, "remote", "get-url", "origin"], t=15)
                remote = got.stdout.strip() if got.returncode == 0 else ""
                if remote and not os.path.isabs(remote) and os.path.exists(os.path.join(repo_path, remote)):
                    remote = os.path.realpath(os.path.join(repo_path, remote))
            if not remote:
                raise entry.PhaseRefused("base_sha_unavailable", resume)
            if push_url:
                with tempfile.TemporaryDirectory(prefix="workro-go-base-cred-") as cred_tmp:
                    cred_scratch = os.path.realpath(cred_tmp)
                    _, _, cred_err = workro_plan_check.git_remote_opts(push_url, cfg.push_credential, {}, cred_scratch, (repo_path, cred_scratch))
                    if cred_err:
                        raise entry.PhaseRefused("base_sha_unavailable", resume)
            last_exc = None
            for attempt in range(1, _GO_BASE_FETCH_TRIES + 1):
                try:
                    sha, branch = self._base_sha_try(cfg, repo_path, remote, push_url, resume)
                    self._record_base_branch(repo, sha, branch)
                    return sha
                except entry.PhaseRefused:
                    raise
                except (_GoBaseShaTryFailed, subprocess.TimeoutExpired, OSError) as exc:
                    last_exc = exc
                print(f"workro go: base_sha fetch try {attempt} failed", file=sys.stderr)
                if attempt < _GO_BASE_FETCH_TRIES:
                    self.sleep(_GO_BASE_FETCH_PAUSES_S[attempt - 1])
            raise entry.PhaseRefused("base_sha_unavailable", resume) from last_exc
        except workro_dispatch.exec_local.ExecLocalError as exc:
            raise entry.PhaseRefused(exc.code, resume) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise entry.PhaseRefused("base_sha_unavailable", resume) from exc

    def base_contains(self, repo, base_sha, commits):
        from . import delivery, dispatch as workro_dispatch, entry
        valid = lambda sha: isinstance(sha, str) and len(sha) in (40, 64) and all(c in "0123456789abcdef" for c in sha)
        if not valid(base_sha) or any(not valid(c) for c in commits):
            return False
        try:
            cfg = workro_dispatch.exec_local.load_local_exec_config(config_dir=resolve_config_dir())
            repo_path = self._checkout or cfg.repos.get(repo)
            if not repo_path or not os.path.isdir(repo_path):
                raise entry.PhaseRefused("missing_repo_checkout", self.resume_command())
            git = [cfg.git_cmd, "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
            local_env = delivery.accept._clean_git_env()
            for commit in commits:
                r = subprocess.run([*git, "-C", repo_path, "merge-base", "--is-ancestor", commit, base_sha],
                                   env=local_env, capture_output=True, text=True, check=False, timeout=15)
                if r.returncode != 0:
                    return False
            return True
        except workro_dispatch.exec_local.ExecLocalError as exc:
            raise entry.PhaseRefused(exc.code, self.resume_command()) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise entry.PhaseRefused("base_sha_unavailable", self.resume_command()) from exc

    def _read_specs(self, plan_dir, names):
        from . import entry
        return entry._read_specs(plan_dir, names)

    def split(self, goal_path, repo, checkout, base_sha, plan_dir, risk):
        from . import entry, intake_split, split_worker
        plan_dir, run_dir = Path(plan_dir), Path(goal_path).parent
        marker = plan_dir / intake_split.PLAN_MARKER
        manifest = run_dir / "entry-plan.json"
        retry = self.resume_command()
        order = None
        self.split_via = "model"
        try:
            # Once a model was asked, even a task named order belongs to its plan.
            if not os.path.lexists(manifest) and not os.path.lexists(run_dir / "split-workers"):
                goal = Path(goal_path).read_bytes()
                order = intake_split.parse_order(goal, repo_id=repo, risk=risk)
                if order is not None or (any(plan_dir.iterdir()) and intake_split.was_sizeless_order(goal, repo_id=repo, risk=risk)):
                    if intake_split.order_marker_readable(plan_dir):
                        self.split_via = "passed_through"
                    else:
                        intake_split.discard_order_files(plan_dir)
                if order is not None:
                    self.split_via = "passed_through"
            if marker.exists():  # Completion records from earlier runs list specs in execution order.
                doc = _load_json(marker)
                if doc["base_sha"] != base_sha:
                    raise ValueError("wrong plan base")
                return self._read_specs(plan_dir, doc["specs"])
            previous = _load_json(manifest) if manifest.exists() else {}
            if "refusal" in previous:
                raise entry.PhaseRefused(previous["refusal"], self.go_command(repo, risk))
            if any(plan_dir.iterdir()):
                ids = previous.get("tasks")
                if ids is None:  # An earlier version may have stopped before publishing its marker.
                    worker, = (run_dir / "split-workers").glob("*/state.json")
                    state = split_worker._load_state(worker.parent)
                    if state["status"] != "finished":
                        raise ValueError("no finished reply")
                    reply = split_worker._read_reply(worker.parent, Path(state["reply_path"]))
                    ids = [t["id"] for t in intake_split.parse_plan_reply(reply)["tasks"]]
                specs = self._read_specs(plan_dir, [f"{task}.json" for task in ids])
                by_id = {spec["id"]: spec for spec in specs}
                from . import plan_check as workro_plan_check
                return [by_id[task] for wave in workro_plan_check.group_waves(specs) for task in wave]
        except (OSError, ValueError, KeyError, TypeError, intake_split.SplitRefused) as exc:
            raise entry.PhaseRefused("plan_dir_incomplete", retry) from exc

        def _record_manifest(reply):
            tasks = intake_split.parse_plan_reply(reply)["tasks"]
            entry._write_json(manifest, {"tasks": [t.get("id") for t in tasks if isinstance(t, dict)]})

        def reply_source(*args):
            reply = source(*args)
            _record_manifest(reply)
            return reply

        def _recover_existing(brief, node):
            recover = getattr(source, "recover_existing", None)
            if not callable(recover):
                return False, None
            recovered, reply = recover(brief, node)
            if recovered:
                _record_manifest(reply)
                return True, reply
            return False, None

        reply_source.recover_existing = _recover_existing

        _, launch_env = self._prepare_launch(
            commit=self._wave_commit, allow_create=self._wave_commit is None, resume_cmd=retry,
        )
        try:
            with _with_env(launch_env):
                if order is not None:
                    paths = intake_split.publish_order(order, checkout, base_sha, plan_dir, repo_id=repo)
                    if paths is not None:
                        return self._read_specs(plan_dir, [p.name for p in paths])
                    self.split_via = "model"
                route_fn = self._split_route_fn or _split_route_fn(self._runner, self._gateway_runner)
                source = self._split_reply_source or _split_worker_source(run_dir, base_sha, self._runner, go_run=True)
                paths = intake_split.split_goal(goal_path, checkout, base_sha, plan_dir, route_fn=route_fn,
                                               reply_source=reply_source, risk=risk, repo_id=repo)
        except intake_split.SplitRefused as exc:
            print(intake_split.render_refusal(exc)[0], file=sys.stderr)
            if exc.kind in _PARSED_SPLIT_REFUSALS or exc.message.startswith("plan_check:"):
                entry._write_json(manifest, {"refusal": exc.kind})
                raise entry.PhaseRefused(exc.kind, self.go_command(repo, risk)) from exc
            raise entry.PhaseRefused(exc.kind, retry) from exc
        return self._read_specs(plan_dir, [p.name for p in paths])

    def _children_from_ledger(self, run, specs, journal):
        by_spec = {c.get("spec"): c for c in journal.get("children", ()) if isinstance(c, dict) and c.get("spec")}
        events_by_dir, children = {}, []
        for index, spec_path in enumerate(specs, 1):
            child_state_dir = (by_spec.get(spec_path) or {}).get("engine_state_dir") or journal["state_dir"]
            if child_state_dir not in events_by_dir:
                events_by_dir[child_state_dir] = Ledger(child_state_dir).read_events()
            events = events_by_dir[child_state_dir]
            child_run, impl_id = f"{run}-{index}", f"{run}-{index}-impl"
            pr_ev = next((ev for ev in reversed(events) if ev.get("type") == "pr_opened" and ev.get("node") == impl_id and ev.get("status") == "opened"
                          and ev.get("repo") == journal["repo"] and type(ev.get("pr_number")) is int and ev["pr_number"] > 0 and isinstance(ev.get("sha"), str) and ev["sha"]), None)
            subs = [ev for ev in events if ev.get("type") == "submit" and ev.get("node") == impl_id and ev.get("status") == "submitted"]
            base_sha = subs[0].get("sha") if subs else None
            if pr_ev is None or not isinstance(base_sha, str) or not base_sha: return None
            risk = subs[-1].get("risk") or subs[0].get("risk") or pr_ev.get("risk") or journal["risk"]
            try: task_id = json.loads(Path(spec_path).read_text(encoding="utf-8")).get("id") or Path(spec_path).stem
            except (OSError, ValueError): task_id = Path(spec_path).stem
            children.append(dict(task=task_id, child_run=child_run, spec=spec_path, pr=pr_ev["pr_number"], head=pr_ev["sha"], base_sha=base_sha, risk=risk, engine_state_dir=child_state_dir))
        return children

    def drive(self, run, specs, journal):
        from . import entry, intake_split
        self._bind(journal)
        if (existing := self._children_from_ledger(run, specs, journal)) is not None: return existing
        cfg_dir = resolve_config_dir()
        commit = journal.get("engine_commit") or None
        info, launch_env = self._prepare_launch(
            commit=commit, allow_create=not journal.get("engine_prepared"), resume_cmd=self.resume_command(journal),
        )
        try: data_level, _ = intake_split._derive_split_data_level(journal["repo"])
        except intake_split.SplitRefused as exc: raise entry.PhaseRefused(exc.kind, self.resume_command(journal)) from exc
        base_branch = self._drive_base_branch(journal)
        cmd = [sys.executable, "-B", str(info.checkout / "bin" / "workro-run"), "--repo", journal["repo"],
               "--run-id", run, "--state-dir", journal["state_dir"], "--base-sha", journal["base_sha"],
               *(("--base-branch", base_branch) if base_branch and base_branch != "main" else ()),
               "--risk", journal["risk"], "--data-level", data_level, "--config-dir", str(cfg_dir),
               "--engine-pin", info.commit, "--timeout", str(DRIVE_TIMEOUT_SECONDS), "--no-auto-merge"]
        for spec_path in specs: cmd.extend(["--task-spec", spec_path])
        drive_env = dict(launch_env, WORKRO_CI_OBSERVE="once",
                         WORKRO_KNOWN_STOP="" if self.known_stop is None else str(self.known_stop))
        if "WORKRO_EARLY_PR" in self.env: drive_env["WORKRO_EARLY_PR"] = self.env["WORKRO_EARLY_PR"]
        proc = subprocess.run(cmd, cwd=str(info.checkout), env=drive_env, capture_output=True, text=True, check=False)
        children = self._children_from_ledger(run, specs, journal)
        if proc.stderr:
            sys.stderr.write(proc.stderr if proc.stderr.endswith("\n") else proc.stderr + "\n")
        if children is None:
            raise entry.PhaseRefused(
                _drive_failure_reason(proc.stderr, proc.returncode, timeout_s=DRIVE_TIMEOUT_SECONDS),
                self.resume_command(journal),
            )
        return children

    def pull(self, repo, pr):
        from . import entry, ship
        try: return ship.Hosted(repo).api(f"pulls/{pr}", reason="pr_unverified")
        except ship.Refused as exc: raise entry.PhaseRefused(str(exc), self.resume_command()) from exc
    def landing(self, repo, head):
        from . import entry, ship
        engine = self._checkout or os.environ.get("WORKRO_OPS_ENGINE", str(ship.ROOT))
        try: return ship.find_landing(ship.Hosted(repo), engine, head)
        except ship.Refused as exc: raise entry.PhaseRefused(str(exc), self.resume_command()) from exc
    def close_landed(self, repo, pr, head, batch):
        from . import entry_ship, ship
        entry_ship.close_landed(ship.Hosted(repo), pr, head, batch)
    def request_signature(self, repo, pr, head, risk):
        from . import ship, signature_request
        reply = signature_request.request_signature(repo, pr, head, risk, ship.Hosted(repo))
        if self.on_wait and reply.get("state") == "awaiting_signature":
            self.on_wait("awaiting_signature", pr)
        return reply
    def ship(self, argv):
        from . import ship
        if self.before_phase: self.before_phase()
        buf, extra = io.StringIO(), []
        if "--engine" not in argv and self._checkout: extra.extend(["--engine", self._checkout])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(buf):
            try: rc = ship.main([*argv, *extra])
            except SystemExit as exc: rc = exc.code if isinstance(exc.code, int) else 1
        return rc, buf.getvalue()
    def deploy(self, repo, commit, record):
        deploy_hosts_mod = _lazy_attr("deploy_hosts")
        if self.before_phase: self.before_phase()
        try: hosts = deploy_hosts_mod.configured_hosts()
        except (OSError, ValueError, RecursionError): return "invalid_hosts"
        answer = deploy_hosts_mod.deploy_hosts(repo, commit, hosts, deploy_hosts_mod._run_bounded, record)
        if answer == "ok":
            try: self.base_sha(repo)
            except Exception as exc: print(getattr(exc, "reason", type(exc).__name__), file=sys.stderr)
        return answer
    def deploy_command(self, commit):
        from . import engine_checkout, entry
        root = engine_checkout.deploy_root(resolve_config_dir(), self.env)
        if root is None:
            raise entry.PhaseRefused("engine_deploy_root_unset", self.resume_command())
        return shlex.join([str(root / "scripts/deploy-host.sh"), "deploy", commit])
    def notify(self, run_dir, fields, origin, message_type):
        from . import entry_parts, notify
        if self.notified_wait and fields["state"] == "waiting" and fields["reason"] == self.notified_wait:
            return
        # A scan sends what the split order has not told for a while, even if that one still works.
        if not self.sweeping and entry_parts.hold_report(Path(run_dir), fields, origin):
            return "failed"
        env = self.session_env()
        if not env.get("ORCA_CLI_COMMAND") and (orca_cmd := _resolve_local_orca_cmd(None, env)) != "orca": env["ORCA_CLI_COMMAND"] = orca_cmd
        # Every message of a run ends a wait of its starter, and a status message wakes nobody.
        return notify.notify(run_dir, fields, origin, "handoff", env=env,
                             same_session_to_stderr=self.sweeping,
                             resumed_by_sweep=self.detached or bool(self.launch_session),
                             timeout_s=5 if self.sweeping else notify.DEFAULT_TIMEOUT_S)


def _go_journal(state_root, run_id):
    if not state_root or not run_id or Path(run_id).name != run_id or run_id == "..":
        return {}
    path = Path(state_root) / "entry" / run_id / "journal.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        journal = json.loads(path.read_text(encoding="utf-8"))
        return journal if isinstance(journal, dict) else {}
    except (OSError, ValueError):
        return {}


def _go_deferred(state_root, run_id):
    deferred = _go_journal(state_root, run_id).get("deferred")
    return list(deferred) if isinstance(deferred, list) else []


_SCAN_LIMIT_S = 120
SCAN_LOCK_FILENAME = "go-scan.lock"


def _scan_soon(env):
    """Start a detached scan of all repos. A caller without a session or a registry starts none."""
    from . import entry_sweep, host_reservations
    try:
        if (any(not str(env.get(name) or "").strip() for name in ORCA_SESSION_ENV)
                or not host_reservations.registry_path(resolve_config_dir(env=env)).exists()):
            return
        subprocess.Popen([_workro_bin(), "go", "--sweep", "--detached"], env=entry_sweep.child_env(env),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass  # The next event or the scheduled scan sees the same state.


@contextlib.contextmanager
def _scan_lock():
    """Yield True if this is the only scan. The kernel frees the lock of a killed scan."""
    fd = os.open(resolve_config_dir() / SCAN_LOCK_FILENAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("the scan lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _end_scan(signum, frame):
    raise SystemExit(f"workro go: sweep ended after {_SCAN_LIMIT_S} seconds")


def _run_sweep(args, deps):
    from . import entry_branches, entry_sweep, host_reservations
    if not host_reservations.registry_path().exists():
        _emit({})
        return 3 if args.check else 0
    if args.check:
        due = entry_sweep.check(deps)
        _emit(due)
        return 0 if due else 3
    deps.sweeping, deps.detached = True, args.detached
    results = {}
    with _scan_lock() as alone:
        if alone:
            previous = signal.signal(signal.SIGALRM, _end_scan)
            signal.alarm(_SCAN_LIMIT_S)
            try:
                results = entry_sweep.sweep(args.repo, deps, _workro_bin(), orca_session_env_error)
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous)
    _emit(results)
    if args.detached:
        # The scan lock is free and nobody waits for this process, so a slow deletion costs nothing.
        if sys.stdout is not None:
            sys.stdout.flush()
        entry_sweep.delete_scratch(deps)
        entry_branches.delete_branches(deps)
    return 0


def _run_go(args, split_reply_source, split_route_fn, runner, gateway_runner):
    # A run can take hours and a deploy can change the files under it: load all code before the first step.
    from . import delivery, entry, entry_bot_repo, entry_parts, entry_sweep
    _load_command_modules()
    deps = None
    state_root = None
    try:
        state_root = None if args.sweep else Path(args.state_dir or _state_dir()).resolve()
        deps = _GoDeps(args, state_root, split_reply_source, split_route_fn, runner, gateway_runner)
        if args.stop is not None:
            return _emit_result(*entry_sweep.stop(state_root, args.stop))
        if args.sweep:
            try:
                return _run_sweep(args, deps)
            except Exception as exc:
                print(f"workro go: sweep failed ({getattr(exc, 'code', type(exc).__name__)})", file=sys.stderr)
                _emit({"reason": "sweep_failed"})
                return 1
        if args.resume is not None:
            # Only split, drive and notifications borrow the sweeper's session.
            # Handoff must still see a caller outside the starter's session.
            if args.auto_resume is not None or args.part:
                deps.launch_session = {k: deps.env.pop(k) for k in ORCA_SESSION_ENV if k in deps.env}
            with _with_env({}, remove=deps.launch_session):
                result = entry.resume(args.resume, state_root=state_root, deps=deps, auto_repo=args.auto_resume, part=args.part)
        else:
            result = entry.start(args.requirement, args.repo, risk=args.risk, state_root=state_root, deps=deps)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(delivery.accept._redact_error_text(str(exc)), file=sys.stderr)
        result = entry._refused("handoff", "entry_state_unavailable")
    run_id = deps._run if deps else args.resume or ""
    # run.lock is free again. A refused automatic resume must not start the scan that would start it again.
    if deps and run_id and (args.auto_resume is None or result["status"] == "done"):
        _scan_soon(deps.session_env())
    journal = _go_journal(state_root, run_id)
    outcome = entry.outcome(journal, result)
    _emit({"run": run_id, **{k: result[k] for k in ("phase", "status", "reason", "next_command")},
           "deferred": _go_deferred(state_root, run_id),
           "prs": entry_bot_repo.pr_links(journal.get("repo"), entry_parts.children(journal)),
           **({"outcome": outcome} if outcome else {})})
    return entry.exit_code(result)


_RECONCILE_SUBMIT_COPY_FIELDS = (
    "node", "graph", "feature", "node_type", "placement", "lane", "agent",
    "model", "launch_model", "effort", "account", "family", "attempt", "fence",
    "sample_ref", "branch", "repo", "sha", "rules_digest",
)


def _index_latest_submit_and_after(events):
    """Build per-node latest scheduler-bound submit and relevant trailing events in one O(N) pass."""
    claim_meta = {}
    latest_sub = {}
    after_sub = {}
    candidates = set()
    for ev in events:
        nid = ev.get("node")
        if not isinstance(nid, str) or not nid:
            continue
        etype = ev.get("type")
        if (
            etype == "claim"
            and ev.get("status") not in ("heartbeat", "write_ahead")
            and ev.get("state") != "write_ahead"
        ):
            claim_meta[nid] = (ev.get("fence"), ev.get("attempt"))
            latest_sub.pop(nid, None)
            after_sub.pop(nid, None)
            candidates.discard(nid)
            continue
        if (
            etype == "submit"
            and ev.get("status") == "submitted"
            and ev.get("state") in (None, "submitted")
        ):
            cf, ca = claim_meta.get(nid, (None, None))
            if (cf is None or ev.get("fence") == cf) and (ca is None or ev.get("attempt") == ca):
                latest_sub[nid] = ev
                after_sub[nid] = []
                if not isinstance(ev.get("agent"), str):
                    candidates.add(nid)
                else:
                    candidates.discard(nid)
                continue
        if nid in latest_sub and etype in ("worker_release", "receipt", "release", "reject"):
            after_sub[nid].append(ev)
            if etype == "worker_release":
                candidates.add(nid)
    return latest_sub, after_sub, candidates


def _collect_unsettled_released_orca_indexed(events, *, usage_windows=None):
    """O(N) forward-indexed reconciliation check equivalent to remote_dispatch._collect_unsettled_released_orca_events."""
    latest_sub, after_sub, candidates = _index_latest_submit_and_after(events)
    if not candidates:
        return []
    from . import remote_dispatch
    from .host_reservations import unknown_submitted_nodes
    unknown_nodes = unknown_submitted_nodes(events)
    to_append = []
    for nid in sorted(candidates):
        if nid in unknown_nodes:
            continue
        sub_ev = latest_sub[nid]
        after = after_sub[nid]
        unsettled = remote_dispatch._unsettled_released_orca_failure(after, sub_ev)
        if unsettled is None:
            continue
        failed_rec, rel_ev = unsettled
        ts_val = rel_ev.get("timestamp") if isinstance(rel_ev.get("timestamp"), (int, float)) else time.time()
        fail_reason = str((failed_rec.get("reason") if failed_rec else None) or rel_ev.get("reason") or "orca_worker_failed")
        base_fields = {k: sub_ev[k] for k in _RECONCILE_SUBMIT_COPY_FIELDS if k in sub_ev and sub_ev[k] is not None}
        if failed_rec is None:
            to_append.append({**base_fields, "type": "receipt", "state": "failed", "status": "failed", "reason": fail_reason, "exit_code": 1, "timestamp": ts_val})
        if not remote_dispatch._has_attempt_failed_release(after, sub_ev.get("fence")):
            to_append.append({**base_fields, "type": "release", "status": "attempt_failed", "reason": fail_reason, "timestamp": ts_val})
        if usage_windows is not None and sub_ev.get("agent") == "codex":
            receipt_ts = failed_rec.get("timestamp") if failed_rec is not None else None
            usage_windows.append((sub_ev, receipt_ts if receipt_ts is not None else ts_val))
    return to_append


def _index_gateway_usage_by_node(events):
    """Index gateway_usage events by node id in one O(N) forward pass."""
    by_node = {}
    for ev in events:
        if ev.get("type") == "gateway_usage":
            nid = ev.get("node")
            if isinstance(nid, str) and nid:
                by_node.setdefault(nid, []).append(ev)
    return by_node


def _reconcile_released_workers(ledger):
    if not os.path.exists(ledger.path):
        return
    events = ledger.read_events()
    if not _collect_unsettled_released_orca_indexed(events):
        return
    from . import remote_dispatch
    usage_windows = []
    with ledger.exclusive_lock():
        fresh = ledger.read_events()
        to_append = _collect_unsettled_released_orca_indexed(fresh, usage_windows=usage_windows)
        if not to_append:
            return
        ledger.append_many(to_append)
    for submit, receipt_ts in usage_windows:
        remote_dispatch._record_remote_gateway_usage(ledger, None, submit, receipt_ts)


def main(argv=None, runner=None, gateway_runner=None, split_reply_source=None, split_route_fn=None):
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "plan" and args.check_parallel is not None:
            if args.handover_id is not None or len(args.check_parallel) != 1: parser.error("--check-parallel requires one or more PLAN_FILE values and no other arguments")
            paths = args.check_parallel[0]
            bad = next((path for path in paths if isinstance(path, str) and path.startswith("-")), None)
            if bad is not None: parser.error("--check-parallel file path must not start with '-': " + bad)
            from .plan_check import main as plan_check_main
            return plan_check_main(["--", *paths])
        if args.command == "plan" and args.handover_id is None: parser.error("the following arguments are required: handover_id")
        if args.command == "go":
            if args.auto_resume is not None and args.resume is None:
                parser.error("--auto-resume requires --resume")
            if args.part and (args.resume is None or args.auto_resume is not None):
                parser.error("--part requires --resume and cannot be combined with --auto-resume")
            if args.sweep:
                if any(value is not None for value in (args.requirement, args.resume, args.stop)):
                    parser.error("--sweep cannot be combined with requirement, --resume, or --stop")
                if args.check and args.detached:
                    parser.error("--detached cannot be combined with --check")
            elif args.check or args.detached:
                parser.error("--check and --detached require --sweep")
            elif args.stop is not None:
                if any(value is not None for value in (args.requirement, args.repo, args.resume)):
                    parser.error("--stop requires only a run id")
            elif args.resume is not None:
                if args.requirement is not None or args.repo is not None:
                    parser.error("--resume cannot be combined with requirement or --repo")
            elif not args.requirement or not args.requirement.strip() or not args.repo:
                parser.error("go requires a requirement and --repo, or --resume")
    except _CliArgError as exc:
        print(str(exc), file=sys.stderr)
        _emit({"error": str(exc), "reason": "invalid_arguments"})
        return 2
    if args.command == "doctor" and args.start_check:
        _load_command_modules()  # A deploy must not go live with a command that cannot be imported.
    ledger_read_err = ()
    try:
        if args.command == "init":
            from . import doctor as workro_doctor
            try:
                dest = workro_doctor.install_config_templates(args.config_dir)
            except ConfigFileError as exc:
                print(str(exc), file=sys.stderr)
                _emit({"ok": False, "reason": exc.kind, "error": str(exc)})
                return 2
            return _emit_report(workro_doctor.run_doctor(config_dir=dest))
        if args.command == "doctor":
            from . import doctor as workro_doctor
            if args.start_check:
                if args.config_dir is not None:
                    if _callable_accepts_kwarg(workro_doctor.start_check_report, "config_dir"):
                        report = workro_doctor.start_check_report(config_dir=args.config_dir)
                    else:
                        with _with_env({"WORKRO_CONFIG_DIR": args.config_dir}):
                            report = workro_doctor.start_check_report()
                else:
                    report = workro_doctor.start_check_report()
                _emit(report)
                return 1 if "reason" in report else 0
            doctor_kwargs = {
                "check_gateway": args.gateway,
                "gateway_runner": gateway_runner if gateway_runner is not None else runner,
                "probe": args.probe,
                "probe_runner": runner,
            }
            if args.config_dir is not None:
                doctor_kwargs["config_dir"] = args.config_dir
            if args.no_gateway_exec and _callable_accepts_kwarg(workro_doctor.run_doctor, "no_gateway_exec"):
                doctor_kwargs["no_gateway_exec"] = True
            if args.role is not None and _callable_accepts_kwarg(workro_doctor.run_doctor, "role"):
                doctor_kwargs["role"] = args.role
            return _emit_report(workro_doctor.run_doctor(**doctor_kwargs))
        if args.command == "probe":
            from . import lane_probe as workro_lane_probe
            probe_kwargs = {"apply": args.apply, "runner": runner}
            if args.config_dir is not None:
                probe_kwargs["config_dir"] = args.config_dir
            report = workro_lane_probe.probe_lanes(**probe_kwargs)
            if args.json:
                _emit(report)
            else:
                sys.stdout.write(workro_lane_probe.format_probe_report(report))
            return 0 if report["ok"] else 1
        if args.command == "occupancy":
            return _run_occupancy(args)
        if args.command == "split":
            return _run_split(args, split_reply_source, split_route_fn, runner, gateway_runner)
        if args.command == "go":
            return _run_go(args, split_reply_source, split_route_fn, runner, gateway_runner)
        ledger = Ledger(args.state_dir or _state_dir())
        if args.command in ("accept", "open-pr"):
            from .accept_core import _LedgerReadError, _LocalDecisionLedger
            ledger = _LocalDecisionLedger(ledger)
            ledger_read_err = (_LedgerReadError,)
        if args.command not in ("collect", "stop"):
            _reconcile_released_workers(ledger)
        events = ledger.read_events()
        if args.command == "intake-handover":
            record = _load_json(args.file)
            if (not validate(record, HANDOVER)
                    or ("est_lines" in record and (record["kind"] != "implement" or "draft_split" in record or type(record["est_lines"]) is not int or record["est_lines"] < 0))
                    or (record["kind"] != "review" and ("risk_tier" not in record or "review_role" in record))
                    or any("review_role" in node and node["type"] != "review" for node in record.get("draft_split", ()))):
                raise ValueError("invalid handover")
            if record["kind"] == "vm_accept":
                from . import dispatch as workro_dispatch, vm_adapter
                if (not vm_adapter.vm_accept_sha(record.get("base_sha"))
                        or not vm_adapter.valid_vm_verify_commands(record["acceptance"])
                        or any(workro_dispatch.exec_local._contains_secret_shape(command) for command in record["acceptance"])):
                    raise ValueError("invalid vm_accept handover")
            existing_item_refs, existing_split_ids = _handover_item_refs_and_split_ids(events, ledger.state_dir)
            new_item_ref = str(record["item_ref"])
            new_split_ids = _id_set(record.get("draft_split"))
            if new_item_ref in _occupied_node_ids(events, ledger) or new_item_ref in existing_split_ids or new_split_ids & existing_item_refs:
                raise GraphError("item_ref already exists", code="item_ref_collision")
            if record["kind"] == "review" and ("draft_split" in record or "split_sha256" in record or "writer_node" not in record or (isinstance(record.get("draft_split"), list) and not record["draft_split"])):
                raise GraphError("review handover requires writer_node and cannot include draft_split", code="invalid_review_handover")
            if record["kind"] == "implement" and "source" in record and not validate(record["source"], HANDOVER["optional"]["source"]):
                raise ValueError("invalid implement provenance")
            persisted = {"item_ref": record["item_ref"], "kind": record["kind"], "acceptance": record["acceptance"], "data_level": record["data_level"]}
            if record["kind"] == "implement":
                persisted["source"] = record.get("source", {})
                if record["data_level"] == "local_only" and _has_workro_run_approval(record):
                    merged, _, _ = workro_policy.load_repo_policy_checked()
                    decision = workro_policy.classify_repo_policy(record["repo"], merged)
                    persisted["intake_policy_provenance"] = decision.provenance
            _copy_present(persisted, record, ("writer", "writer_node", "owned_files", "required_checks", "stages", "stage", "base_sha", "review_role", "est_lines", "observed_work_kinds", "observed_est_lines"))
            split_raw = None
            split_digest = None
            if "draft_split" in record:
                split_raw = _ascii(record["draft_split"]).encode("utf-8")
                split_digest = hashlib.sha256(split_raw).hexdigest()
            ev = {
                "type": "handover", "node": record["item_ref"], "repo": record["repo"], "node_type": record["kind"],
                "timestamp": record["handed_at"], "graph": _ascii(persisted), "acceptance": record["acceptance"], "data_level": record["data_level"],
            }
            if "risk_tier" in record: ev["risk"] = record["risk_tier"]
            if split_digest is not None:
                split_dir = os.path.join(ledger.state_dir, "handover-splits")
                os.makedirs(split_dir, exist_ok=True)
                split_path = _split_path(record["item_ref"], ledger.state_dir)
                fd, temporary_path = tempfile.mkstemp(prefix="split-", dir=split_dir)
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(split_raw)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(temporary_path, split_path)
                except Exception:
                    try:
                        os.unlink(temporary_path)
                    except FileNotFoundError: pass
                    raise
                ev["split_sha256"] = split_digest
            ledger.append(ev)
            _emit({"accepted": True, "handover_id": record["item_ref"]})
            return 0
        if args.command == "reconcile":
            print("not implemented", file=sys.stderr)
            _emit({"error": "not implemented"})
            return 1
        if args.command == "plan":
            handover = _find_handover(events, args.handover_id)
            if handover is None: raise ValueError("handover not found")
            accepted_plan = next((event for event in events if event.get("type") == "graph_accepted" and event.get("node") == args.handover_id), None)
            if accepted_plan is not None:
                recorded_digest = _accepted_plan_digest(accepted_plan)
                if handover.get("split_sha256") and isinstance(recorded_digest, str) and recorded_digest:
                    try:
                        record = _handover_record(handover, ledger.state_dir)
                        nodes = _nodes_from_handover(handover, ledger.state_dir, record=record)
                        current_digest = _plan_content_digest(handover, nodes, record)
                        node_ids = [node["id"] for node in nodes]
                    except (GraphError, FileNotFoundError) as exc: raise GraphError("handover already planned", code="handover_already_planned") from exc
                    if current_digest == recorded_digest:
                        _emit({"accepted": True, "nodes": node_ids})
                        return 0
                raise GraphError("handover already planned", code="handover_already_planned")
            if any(event.get("type") == "graph_rejected" and event.get("node") == args.handover_id for event in events): raise GraphError("handover already planned", code="handover_already_planned")
            bound_writer_family = None
            bound_review_data_level = None
            try:
                record = _handover_record(handover, ledger.state_dir)
                nodes = _nodes_from_handover(handover, ledger.state_dir, record=record)
                if record.get("kind") == "review":
                    if "draft_split" in record or handover.get("split_sha256"): raise GraphError("review handover requires writer_node and cannot include draft_split", code="invalid_review_handover")
                    writer_node = record.get("writer_node")
                    writer_id = writer_node.get("id") if isinstance(writer_node, dict) else None
                    if not isinstance(writer_id, str) or not writer_id.strip(): raise GraphError("writer node required", code="missing_writer_node")
                    err_code = _family_error_code(events, writer_id)
                    if err_code: raise GraphError(err_code, code=err_code)
                    bound_writer_family = _writer_receipt_family(events, writer_id)
                    if bound_writer_family is None: raise GraphError("writer not in ledger", code="writer_not_in_ledger")
                    _, writer, _ = _find_node_context(events, ledger, writer_id)
                    writer_risk = writer.get("risk", "normal") if writer else "normal"
                    if writer_risk == "high" and "risk" in nodes[0] and nodes[0]["risk"] != "high": raise GraphError("high-risk review cannot downgrade risk", code="review_risk_downgrade")
                    nodes[0].setdefault("risk", writer_risk)
                    bound_review_data_level = _stricter_data_level(_effective_handover_data_level(record, handover), _writer_data_level_for_review(events, ledger.state_dir, writer_id, review_repo=handover.get("repo")))
                elif "draft_split" in record: _validate_draft_split_reviews(nodes)
                occupied = _occupied_node_ids(events, ledger, exclude_handover=handover)
                if str(record["item_ref"]) in occupied or any(str(node["id"]) in occupied for node in nodes): raise GraphError("node id exists in ledger history", code="node_id_collision")
                _lazy_attr("Scheduler")(nodes, ledger, enforce_high_risk_topology="draft_split" in record)
            except (GraphError, ValueError, KeyError, TypeError) as exc:
                reason = getattr(exc, "code", None) or str(exc)
                ledger.append({"type": "graph_rejected", "node": args.handover_id, "reason": reason, "timestamp": datetime.now(timezone.utc).timestamp()})
                raise
            accepted_event = {"type": "graph_accepted", "node": args.handover_id, "graph": args.handover_id}
            if handover.get("split_sha256"): accepted_event["plan_digest"] = _plan_content_digest(handover, nodes, record)
            if record.get("kind") == "review":
                accepted_event.update(family=bound_writer_family, writer_node_id=record["writer_node"]["id"], data_level=bound_review_data_level, risk=nodes[0]["risk"])
            ledger.append(accepted_event)
            _emit({"accepted": True, "nodes": [node["id"] for node in nodes]})
            return 0
        if args.command == "next":
            if not _accepted_handovers(events):
                if any(event.get("type") == "handover" for event in events): return _nothing_claimable()
                raise GraphError("handover not found")
            with ledger.exclusive_lock():
                scheduler = _scheduler_for(ledger.read_events(), ledger)
                ready = scheduler.ready(now=0)
                if not ready: return _nothing_claimable()
                claimable_node = next((node for node in ready if node["type"] != "review"), ready[0])
                claim = scheduler.claim(claimable_node["id"], now=0)
            _emit({"claimable": True, **claim})
            return 0
        if args.command == "release":
            from . import cursor_cloud, dispatch as workro_dispatch
            with ledger.exclusive_lock():
                fresh = ledger.read_events()
                ctx, reason = workro_dispatch.load_node_state(ledger, args.node_id, _find_release_node_context, reject_done=not args.verify_stopped)
                if reason == "unknown_submitted":
                    timed_out = _timed_out_local_worker(fresh, ledger, args.node_id, _find_release_node_context)
                    if timed_out is not None:
                        if not args.reason.strip():
                            return _emit_result(2, {"released": False, "reason": "release_reason_required"})
                        workro_dispatch.exec_local.release_timed_out_worker_start(ledger, timed_out[1], args.reason.strip())
                        return _emit_result(0, {"released": True, "node": args.node_id, "slot_released": True})
                    if args.verify_stopped:
                        return _emit_result(*_release_unknown_verified_stopped(ledger, fresh, args.node_id, args.reason.strip(), runner=runner))
                if ctx is None: return _emit_result(1, {"released": False, "reason": reason})
                if ctx["state"]["done"]:
                    return _emit_result(*_release_completed_cleanup(ledger, fresh, ctx, args.reason.strip(), runner=runner))
                inflight, unknown = workro_dispatch._resolve_inflight_entries(fresh)
                node_inflight = [entry for entry in inflight if entry["node"] == args.node_id]
                if args.node_id in unknown:
                    return _emit_result(1, {"released": False, "reason": "unknown_submitted"})
                if node_inflight:
                    if not args.verify_stopped:
                        return _emit_result(1, {"released": False, "reason": "submission_live"})
                    return _emit_result(*_release_verified_stopped(ledger, fresh, ctx, node_inflight, args.reason.strip(), runner=runner))
                state, node = ctx["state"], ctx["node"]
                if workro_dispatch.unresolved_write_ahead(fresh, args.node_id) or cursor_cloud.has_inflight_claim(ledger.state_dir, workro_dispatch.node_task_id(node), args.node_id):
                    return _emit_result(1, {"released": False, "reason": "submission_unknown"})
                if not args.reason.strip(): return _emit_result(2, {"released": False, "reason": "release_reason_required"})
                if args.verify_stopped:
                    if _already_operator_stopped(fresh, args.node_id, state):
                        return _emit_result(0, {"released": True, "node": args.node_id, "reason": "operator_stopped"})
                    return _emit_result(1, {"released": False, "reason": "not_submitted"})
                if state["status"] != "released":
                    event = {"type": "release", "status": "released", "node": args.node_id, "node_type": node["type"], "reason": args.reason.strip(), "graph": workro_dispatch.node_task_id(node)}
                    if state["fence"]: event.update(fence=state["fence"], attempt=state["attempt"])
                    ledger.append(event)
            return _emit_result(0, {"released": True, "node": args.node_id})
        if args.command == "stop":
            return _emit_result(*_stop_node(ledger, args.node_id, args.reason.strip(), runner=runner, config_dir=args.config_dir))
        if args.command == "route":
            from . import shadow_route as workro_shadow_route

            def _prepare_route(cur_events, *, loaded_config=None):
                accepted = _accepted_handovers(cur_events)
                if not accepted: return None, _route_excluded("graph_not_accepted")
                target_handover = next((handover for handover in reversed(accepted) if any(node.get("id") == args.node_id for node in _nodes_from_handover(handover, ledger.state_dir))), None)
                if target_handover is None: return None, _route_excluded("unknown_node")
                from . import dispatch as workro_dispatch, route as workro_route
                from .scheduler import review_exclusion_order
                scheduler = _scheduler_for(cur_events, ledger, target_handover.get("node"))
                node = scheduler.nodes.get(args.node_id)
                if node is None: return None, _route_excluded("unknown_node")
                if args.exclude_writer_family and node.get("type") != "implement":
                    return None, _route_excluded("writer_family_exclusion_requires_implement")
                snap = scheduler._replay_locked()
                state = snap["states"][args.node_id]
                if not state["active"] or state["done"] or state["unknown_submitted"]: return None, _route_excluded("node_not_claimed")
                if snap["active_submits"].get(args.node_id) is not None: return None, _route_excluded("already_submitted")
                binding = next((event for event in cur_events if event.get("type") == "graph_accepted" and event.get("node") == target_handover.get("node")), None)
                writer_node_id = binding.get("writer_node_id") if binding else None
                if binding and writer_node_id:
                    err_code = _family_error_code(cur_events, writer_node_id)
                    if err_code: return None, _route_excluded(err_code)
                    if _writer_binding_mismatched(cur_events, writer_node_id, binding.get("family")): return None, _route_excluded("writer_family_mismatch")
                review_exclusions = [frozenset()]
                earlier_writer_families = frozenset()
                required_reviewer_families = None
                allow_single_seat_last_resort = False
                review_excluded_accounts = frozenset()
                if node.get("type") == "review":
                    detail = scheduler.review_exclusion(args.node_id, now=0)
                    if detail["blocked"]:
                        blocked = detail["reason"]
                        return None, _route_excluded(blocked, [{"cand": family, "reason": blocked} for family in sorted(detail["excluded"])])
                    review_exclusions = review_exclusion_order(detail)
                    earlier_writer_families = detail.get("earlier_writer_families", frozenset())
                    required_reviewer_families = detail["required_reviewer_families"]
                    allow_single_seat_last_resort = bool(detail.get("live_sibling") and not detail.get("sibling_last_resort"))
                    review_excluded_accounts = detail.get("sibling_accounts") or frozenset()
                if args.placement is not None:
                    pl_err, _ = workro_route.parse_run_placement_constraint(args.placement)
                    if pl_err is not None: return None, _route_excluded(pl_err)
                handover_record = _handover_record(target_handover, ledger.state_dir)
                inherited_data_level = _review_inherited_data_level(
                    node, handover_record, target_handover, binding, cur_events, ledger.state_dir, scheduler.nodes,
                )
                model_free = node.get("type") == "vm_accept"
                if loaded_config is None:
                    cfg_dir = resolve_config_dir()
                    merged_policy, policy_err, _ = workro_policy.load_repo_policy_checked(config_dir=cfg_dir)
                else:
                    cfg_dir, merged_policy, policy_err, config = loaded_config
                eff_level, dl_err, _ = resolve_node_effective_data_level(
                    node, handover_record, target_handover, binding, cur_events,
                    ledger.state_dir, scheduler.nodes, config_dir=cfg_dir,
                    merged_policy=merged_policy, policy_err=policy_err,
                    inherited_data_level=inherited_data_level,
                )
                if dl_err is not None:
                    return None, _route_excluded(dl_err)
                if loaded_config is None:
                    load_cfg = _lazy_attr("load_config")
                    load_kw = {"config_dir": cfg_dir, "enforce_launch_qualification": False}
                    if model_free:
                        load_kw["model_free"] = True
                    if load_cfg is workro_route.load_config:
                        load_kw["_repo_policy"] = merged_policy
                    config = load_cfg(**load_kw)
                    if not isinstance(config, dict):
                        return None, _route_excluded("invalid_routing_config")
                    if "reason" in config:
                        return None, _route_excluded(config["reason"])
                route_inherited = eff_level if _data_restriction_level(node.get("data")) is None else inherited_data_level
                route_input = _project_node_for_route(node, handover_record, target_handover, config, inherited_data_level=route_inherited)
                if route_input is None: return None, _route_excluded("invalid_node")
                if workro_route._data_level_is_phi(route_input, config):
                    return None, _route_excluded(workro_policy.DATA_LEVEL_NO_MODEL_REASON)
                if model_free and (route_input.get("data_level") != "normal" or eff_level != "normal"):
                    return None, _route_excluded("data_level_local_only")
                if route_input.get("type") == "implement" and "owned_files" in node:
                    route_input["owned_files"] = node["owned_files"]
                if route_input.get("type") == "implement" and (failures := _substantive_failure_count(cur_events, args.node_id)):
                    floor = workro_route.escalate_min_tier_for_substantive_failures(
                        workro_route.classify_complexity(route_input, config), failures)
                    _raise_min_tier(route_input, floor["min_tier"])
                codex_rewrite = route_input.get("type") == "implement" and args.codex_rewrite
                if codex_rewrite:
                    route_input["excluded_writer_families"] = sorted(VALID_FAMILIES - {"openai"})
                if args.exclude_writer_family:
                    route_input["excluded_writer_families"] = sorted(
                        set(route_input.get("excluded_writer_families", ())) | set(args.exclude_writer_family)
                    )
                round_one_writer = (node["type"] == "implement"
                                    and workro_dispatch.last_rework(cur_events, args.node_id) is None)
                return {
                    "target_handover": target_handover, "scheduler": scheduler, "node": node, "state": state,
                    "binding": binding, "review_exclusions": review_exclusions,
                    "earlier_writer_families": earlier_writer_families,
                    "required_reviewer_families": required_reviewer_families,
                    "allow_single_seat_last_resort": allow_single_seat_last_resort,
                    "review_excluded_accounts": review_excluded_accounts,
                    "handover_record": handover_record, "model_free": model_free,
                    "cfg_dir": cfg_dir, "merged_policy": merged_policy, "policy_err": policy_err,
                    "config": config, "route_input": route_input, "codex_rewrite": codex_rewrite,
                    "round_one_writer": round_one_writer,
                }, None

            # Collect live readings outside ledger.exclusive_lock() so external probes do not stall
            # concurrent ledger writers; re-validate ledger state under the lock before appending.
            ctx, early_rc = _prepare_route(events)
            if early_rc is not None:
                return early_rc
            snapshot = {}
            if not ctx["model_free"]:
                keyallow_mod = _lazy_attr("keyallow")
                readings_mod = _lazy_attr("readings")
                gateway_exec = gateway_runner if gateway_runner is not None else runner
                try:
                    provider = keyallow_mod.make_key_allow_provider(
                        lanes_cfg=ctx["config"]["lanes"], routing_cfg=ctx["config"]["routing"],
                        config_dir=ctx["cfg_dir"], runner=gateway_exec, settings=ctx["config"].get("settings"),
                    )
                except ConfigFileError as exc:
                    return _route_excluded(str(exc))
                snapshot_kwargs = {"key_allow_provider": provider, "config_dir": ctx["cfg_dir"]}
                if "limits" in ctx["config"]:
                    snapshot_kwargs["parsed_limits"] = readings_mod.parse_limits(ctx["config"]["limits"])
                if runner is not None:
                    snapshot_kwargs["run_cmd"] = runner
                snapshot = readings_mod.snapshot(**snapshot_kwargs)
                if isinstance(snapshot, dict) and "reason" in snapshot:
                    return _route_excluded(snapshot["reason"])
                if not isinstance(snapshot, dict) or not isinstance(snapshot.get("taken_at"), str) or not snapshot["taken_at"]:
                    raise ValueError("fresh snapshot required")
                _persist_readings_snapshot(ledger.state_dir, snapshot)

            with workro_shadow_route.deferred_shadow_after_lock(ledger.exclusive_lock(), state_dir=ledger.state_dir):
                locked_events = ledger.read_events()
                if locked_events != events:
                    events = locked_events
                    ctx, early_rc = _prepare_route(
                        events,
                        loaded_config=(ctx["cfg_dir"], ctx["merged_policy"], ctx["policy_err"], ctx["config"]),
                    )
                    if early_rc is not None:
                        return early_rc
                from . import dispatch as workro_dispatch, plane_status, rework_writer, route as workro_route
                route_fn_target = _lazy_attr("route_node")
                target_handover = ctx["target_handover"]
                scheduler = ctx["scheduler"]
                node = ctx["node"]
                state = ctx["state"]
                binding = ctx["binding"]
                review_exclusions = ctx["review_exclusions"]
                earlier_writer_families = ctx["earlier_writer_families"]
                required_reviewer_families = ctx["required_reviewer_families"]
                allow_single_seat_last_resort = ctx["allow_single_seat_last_resort"]
                review_excluded_accounts = ctx["review_excluded_accounts"]
                handover_record = ctx["handover_record"]
                model_free = ctx["model_free"]
                merged_policy = ctx["merged_policy"]
                config = ctx["config"]
                route_input = ctx["route_input"]
                codex_rewrite = ctx["codex_rewrite"]
                round_one_writer = ctx["round_one_writer"]

                instant = datetime.now(timezone.utc)
                now = instant.isoformat()
                config = plane_status.routing_config(config, events, instant.timestamp(), ledger.state_dir)
                if codex_rewrite and isinstance(config["routing"].get("ratings"), list):
                    # The router pairs each rating only with lanes of the same agent.
                    routing = config["routing"]
                    ratings = [rating for rating in routing["ratings"]
                               if isinstance(rating, dict) and rating.get("agent") == "codex"]
                    config = {**config, "routing": {**routing, "ratings": ratings}}
                if round_one_writer:
                    min_tier = workro_route.classify_complexity(route_input, config)
                elif codex_rewrite or args.exclude_writer_family:
                    original_tier = rework_writer.round_one_min_tier(events, args.node_id)
                    if original_tier is not None:
                        current_tier = workro_route.classify_complexity(route_input, config)
                        order = workro_route.COMPLEXITY_ORDER
                        if order[original_tier] > order[current_tier]:
                            _raise_min_tier(route_input, original_tier)
                trusted_local_only = resolve_trusted_local_only_necessity(
                    node, handover_record, target_handover, binding, events,
                    ledger.state_dir, scheduler.nodes, merged_policy,
                )
                route_extra = {"placement_constraint": args.placement} if args.placement is not None else {}
                if route_fn_target is workro_route.route:
                    route_extra["trusted_local_only"] = trusted_local_only
                router_fn = route_fn_target
                if allow_single_seat_last_resort:
                    router_fn = lambda *r_args, **r_kwargs: route_fn_target(
                        *r_args,
                        **r_kwargs,
                        allow_single_seat_last_resort=True,
                        review_excluded_accounts=review_excluded_accounts,
                    )

                def route_with(excluded_families, required):
                    # A call can append a cap wait, and the next call matches its events against the ledger.
                    return workro_dispatch.route_after_dispatch_failures(
                        router_fn, route_input, config, snapshot, now, events=ledger.read_events() if earlier_writer_families else events,
                        fence=state["fence"], attempt=state["attempt"], node_id=args.node_id,
                        review_excluded_families=excluded_families, required_reviewer_families=required, **route_extra,
                    )

                with _pre_submit_failures_keep_lane():
                    for review_excluded_families in review_exclusions:
                        result = route_with(review_excluded_families, required_reviewer_families)
                        given_up = earlier_writer_families - review_excluded_families
                        if result.get("placement") or (not given_up and result.get("reason") not in _REVIEW_FALLBACK_REASONS):
                            break
                    if result.get("placement") and required_reviewer_families == 2 and result.get("family") in given_up:
                        # The pair is legal. This seat takes the family free of all writers, if one is, and the sibling the other.
                        free_seat = route_with(review_excluded_families | given_up, 1)
                        if free_seat.get("placement"):
                            if free_seat.get("account") != result.get("account"):
                                free_seat = {**free_seat, "second_reviewer": {
                                    key: value for key, value in result.items() if key not in ("second_reviewer", "excluded", "readings_at")
                                }}
                            result = free_seat
                if not result.get("placement"):
                    excluded = result.get("excluded") if isinstance(result.get("excluded"), list) else None
                    # Receipts of attempts that failed strictly before the submit point never burn the lane.
                    post_submit = without_pre_submit_receipts(events, args.node_id)
                    burned = failed_lanes_after_submit(events, args.node_id, state["attempt"], fence=state["fence"]) if node.get("type") == "review" and result.get("reason") == "all_lanes_failed" else ()
                    if any(ev.get("type") == "receipt" and ev.get("node") == args.node_id and ev.get("node_type") == "review" and ev.get("status") == "failed" and ev.get("state") == "failed" and ev.get("lane") in burned for ev in post_submit):
                        reason = "needs_human: no_eligible_review_lane"
                        ev = {"type": "unknown_submitted", "node": args.node_id, "node_type": "review", "state": "unknown_submitted", "status": "needs_you", "reason": reason, "attempt": state["attempt"], "fence": state["fence"], "timestamp": datetime.now(timezone.utc).timestamp()}
                        if node.get("graph"): ev["graph"] = node["graph"]
                        ledger.append(ev)
                        return _emit_result(1, {"routed": False, "status": "needs_human", "reason": reason, "excluded": excluded or []})
                    return _route_excluded(result.get("reason", "blocked"), excluded)
                if node.get("type") == "review":
                    family = infer_family_from_model(result.get("model"))
                    if family in review_excluded_families: return _route_excluded("no_eligible_reviewer_family")
                    if family is None or family != result.get("family"): return _route_excluded("no_legal_candidate")
                fields = ("placement", "agent", "single_legal_candidate")
                if not model_free: fields += ("model", "effort", "account", "family")
                event = {
                    "type": "route", "node": args.node_id, "timestamp": instant.timestamp(),
                    **{key: result[key] for key in fields}, "reason": "routed",
                }
                if round_one_writer:
                    event.update(rework_writer.round_one_route_fields(min_tier))
                if "launch_model" in result: event["launch_model"] = result["launch_model"]
                # Dispatch authorizes a paid lane launch model only from these explicit route fields.
                if not model_free:
                    event.update({key: result[key] for key in ("group", "paid") if result.get(key) is not None})
                lane_id = result.get("lane_id")
                if isinstance(lane_id, str) and lane_id.strip(): event["lane"] = lane_id.strip()
                event.update({key: state[key] for key in ("fence", "attempt") if state[key] >= 1})
                review_plan = _review_plan_from_route_result(result)
                if review_plan is not None: event["review_plan"] = review_plan
                if isinstance(result.get("excluded"), list): event["excluded"] = result["excluded"]
                if node.get("type") == "review" and result["family"] in earlier_writer_families:
                    event["review_families"] = [result["family"]]
                if args.exclude_writer_family:
                    event.update(rework_writer.peer_route_fields(events, args.node_id, result, args.exclude_writer_family))
                # A cap-wait poll that reaches the same decision must not append another identical route event.
                if not _same_route_event(next((ev for ev in reversed(events) if ev.get("node") == args.node_id), None), event):
                    ledger.append(event)
                _emit({"routed": True, "decision": result})
                return 0
        if args.command == "dispatch":
            from . import dispatch as workro_dispatch
            extra = {"placement_constraint": args.placement} if args.placement is not None else {}
            with _pre_submit_failures_keep_lane():
                return _call_json(
                    workro_dispatch.dispatch_node, ledger, node_id=args.node_id, spec_file=args.spec_file, handover_record_loader=_handover_record,
                    base_sha=args.base_sha, tip_sha=args.tip_sha, diff_sha256=args.diff_sha256, branch=args.branch, lane_override=args.lane,
                    agent_override=args.agent, account_override=args.account, model_override=args.model, timeout_s=args.timeout_s, runner=runner, **extra,
                )
        if args.command == "report":
            from . import dispatch as workro_dispatch
            with ledger.exclusive_lock():
                code, payload = workro_dispatch.report_node(
                    ledger=ledger, node_id=args.node_id, report_file=args.file, find_node_context=_find_node_context,
                )
                if payload.get("reason") == "unknown_submitted":
                    timed_out = _timed_out_local_worker(ledger.read_events(), ledger, args.node_id, _find_node_context)
                    if timed_out is not None:
                        code, payload = workro_dispatch.exec_local.report_timed_out_worker_start(
                            ledger, *timed_out, args.file, runner=workro_dispatch.adapt_command_runner(runner),
                        )
            return _emit_result(code, payload)
        if args.command == "collect":
            from . import cursor_cloud, dispatch as workro_dispatch, remote_dispatch
            from .host_reservations import unknown_submitted_nodes
            execution, placement, err = remote_dispatch.load_submitted_remote_execution(events, args.node_id)
            if err or execution is None:
                if err == "already_collected" and _is_operator_stopped_review_receipt(events, args.node_id):
                    return _emit_result(1, _collect_row(args.node_id, "failed", "failed", False, "operator_stopped"))
                return _emit_result(1, _collect_row(args.node_id, "failed", "refused", False, err or "not_submitted"))
            cmd_runner = workro_dispatch.adapt_command_runner(runner)
            cloud_placement = placement in cursor_cloud._CLOUD_ROWS
            cloud_review = cloud_placement and execution.node_type == "review"
            if cloud_review:
                cres = cursor_cloud.collect_cursor_cloud_review(execution, ledger=ledger, placement=placement, git_runner=cmd_runner)
                status = "completed" if cres.outcome in ("approve", "reject") and cres.commit else "failed"
            elif cloud_placement:
                owned = (_find_node_context(events, ledger, args.node_id)[1] or {}).get("owned_files")
                cres = cursor_cloud.collect_cursor_cloud(execution, ledger=ledger, placement=placement, git_runner=cmd_runner, owned_files=owned)
                status = "completed" if cres.outcome == "pushed" and cres.commit else ("needs_human" if cres.outcome == "needs_human" else "failed")
            else:
                cres = remote_dispatch.collect_remote(execution, ledger=ledger, placement=placement, runner=cmd_runner, git_runner=cmd_runner)
                status = "completed" if cres.outcome == "pushed" and cres.commit else ("needs_human" if cres.outcome == "needs_human" else "failed")
            post_events = ledger.read_events()
            if (
                not cloud_placement
                and cres.outcome == "refused"
                and cres.reason == "already_collected"
                and _is_operator_stopped_review_receipt(post_events, args.node_id, execution=execution)
            ):
                stopped_res = cres._replace(outcome="failed", exit_code=1, reason="operator_stopped")
                return _emit_result(1, _collect_row(args.node_id, "failed", "failed", False, "operator_stopped", stopped_res, False))
            has_unknown = args.node_id in unknown_submitted_nodes(post_events)
            is_orca = remote_dispatch._uses_orca_remote(execution.agent, placement)
            pending = is_orca and remote_dispatch.has_pending_orca_release(post_events, args.node_id)
            retryable = (not has_unknown) and (
                cres.exit_code == 24 or (is_orca and (cres.reason in ("waiting_on_human", "collect_ls_remote_failed") or pending))
                or (cloud_placement and cres.outcome == "timeout")
                or (cloud_review and cres.outcome == "refused" and cres.reason == cursor_cloud._FETCH_NO_ANSWER)
            )
            return _emit_result(0 if status == "completed" else 1, _collect_row(args.node_id, status, cres.outcome, status == "completed", cres.reason, cres, retryable))
        if args.command == "accept":
            from . import delivery
            return _call_json(
                delivery.accept_node, ledger, runner=runner, node_id=args.node_id, worktree=args.worktree, main_repo=args.main_repo,
                base_sha=args.base_sha, expected_tip=args.expected_tip, review_nodes=args.review_nodes, verdict_file=args.verdict_file,
            )
        if args.command == "open-pr":
            from . import delivery
            return _call_json(
                delivery.open_pr_for_node, ledger, runner=runner, node_id=args.node_id, worktree=args.worktree, branch=args.branch,
                base_branch=args.base_branch, title=args.title, body=args.body, body_file=args.body_file, remote=args.remote, required_checks=args.required_checks,
            )
        if args.command == "status":
            from . import dispatch as workro_dispatch
            gw_by_node = _index_gateway_usage_by_node(events)
            gw_mod = _lazy_attr("gateway_usage") if gw_by_node else None
            nodes = {}
            for nid, st in workro_dispatch.replay_ledger_nodes(events).items():
                entry = {k: st[k] for k in ("state", "lease_holder", "lease_until", "fence", "unknown_submitted")}
                if gw_mod is not None and (gw_events := gw_by_node.get(nid)):
                    if (gw_line := gw_mod.latest_derived_line(gw_events, nid, fence=st.get("fence"))):
                        entry["gateway_usage"] = gw_line
                nodes[nid] = entry
            payload = {"events": len(events), "unknown_submitted": sum(state["unknown_submitted"] for state in nodes.values()), "nodes": nodes}
            if args.planes:
                from . import plane_status
                payload["planes"] = plane_status.plane_counts(events)
            _emit(payload)
            return 0
    except ledger_read_err:
        if args.command == "open-pr":
            from . import delivery
            return _emit_result(*delivery._refuse_pr("corrupt_ledger"))
        return _emit_result(1, {"accepted": False, "reason": "corrupt_ledger"})
    except (OSError, ValueError, KeyError, TypeError, LedgerError, GraphError, json.JSONDecodeError) as exc:
        from .accept_core import _redact_error_text
        safe_msg = _redact_error_text(str(exc))
        print(safe_msg, file=sys.stderr)
        _emit({"error": safe_msg})
        return 2


if __name__ == "__main__": raise SystemExit(main())
