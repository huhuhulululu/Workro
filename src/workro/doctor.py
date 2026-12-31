"""Read-only configuration health checks for `workro doctor` (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping
import argparse
import errno
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from . import engine_checkout
from . import engine_pin
from . import exec_local_config
from . import keyallow
from . import lane_probe
from . import orca_remote
from . import policy
from . import readings
from . import route
from . import schema
from .policy import (
    ConfigFileError, default_example_dir, load_json_config, load_repo_policy, read_config_object, resolve_config_dir,
)
from .types import is_group_launch_model, parse_qualified_launch_model, valid_launch_model

_SEVERITY_ORDER = {"error": 0, "warn": 1}
NO_GATEWAY_EXEC_ENV = "WORKRO_DOCTOR_NO_GATEWAY_EXEC"
DOCTOR_ROLE_ENV = "WORKRO_DOCTOR_ROLE"
VALID_DOCTOR_ROLES = ("primary", "secondary")


def _env_flag_enabled(env: Mapping[str, str], name: str) -> bool:
    raw = env.get(name)
    return type(raw) is str and raw.strip().lower() in ("1", "true", "yes", "on")


def _load_optional_json_object(path: Path) -> Optional[Dict[str, Any]]:
    try:
        return read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None
        raise


def _resolve_doctor_role(
    config_dir: Path,
    env: Optional[Mapping[str, str]],
    role: Optional[str],
) -> str:
    if role is not None:
        if type(role) is not str or role not in VALID_DOCTOR_ROLES:
            raise ValueError("doctor role must be 'primary' or 'secondary'")
        return role
    probe_env: Mapping[str, str] = os.environ if env is None else env
    raw_env = probe_env.get(DOCTOR_ROLE_ENV)
    if type(raw_env) is str and raw_env.strip():
        norm = raw_env.strip()
        if norm not in VALID_DOCTOR_ROLES:
            raise ValueError("WORKRO_DOCTOR_ROLE must be 'primary' or 'secondary'")
        return norm
    deploy_doc = _load_optional_json_object(config_dir / "deploy.json")
    if deploy_doc is not None and "role" in deploy_doc:
        raw_role = deploy_doc["role"]
        if type(raw_role) is not str or raw_role not in VALID_DOCTOR_ROLES:
            raise ConfigFileError("invalid deploy.json role", config_dir / "deploy.json")
        return raw_role
    return "primary"


def _finding(check: str, severity: str, detail: str) -> Dict[str, str]:
    return {"check": check, "severity": severity, "detail": detail}


def _sort_findings(findings: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return sorted(
        findings,
        key=lambda item: (
            _SEVERITY_ORDER.get(item["severity"], 99),
            item["check"],
            item["detail"],
        ),
    )


def _lane_exclusion_rules(
    agent: str,
    placement: str,
    routing: Mapping[str, Any],
    *,
    orca_config: Optional[Any] = None,
) -> Tuple[str, ...]:
    """Return exclusion rules that block `(agent, placement)` via existing route rules."""
    rules: List[str] = []
    if route._placement_banned(agent, placement, routing):
        rules.append("agent_placement_banned")
    remote_reason = route.remote_dispatch_exclusion(agent, placement, orca_config=orca_config)
    if remote_reason:
        rules.append(f"remote_dispatch_exclusion:{remote_reason}")
    return tuple(rules)


def load_doctor_config(
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load required operator configs via existing strict loaders.

    Raises `ConfigFileError` when a required config file is missing, unreadable,
    not a regular JSON object, or has an invalid top-level lanes list.
    """
    local_dir = resolve_config_dir(config_dir=config_dir, env=env)
    routing = load_json_config("routing.json", config_dir=config_dir, env=env, required=True)
    lanes = load_json_config("lanes.json", config_dir=config_dir, env=env, required=True)
    limits = load_json_config("limits.json", config_dir=config_dir, env=env, required=True)

    raw_lanes = lanes.get("lanes")
    if type(raw_lanes) is not list or any(type(entry) is not dict for entry in raw_lanes):
        raise ConfigFileError("invalid lanes list", local_dir / "lanes.json")

    return {"routing": routing, "lanes": lanes, "limits": limits}


def _check_placements_without_legal_agent(
    routing: Mapping[str, Any],
    lanes_cfg: Mapping[str, Any],
    *,
    orca_config: Optional[Any] = None,
) -> List[Dict[str, str]]:
    by_placement: Dict[str, List[Dict[str, Any]]] = {}
    for entry in lanes_cfg.get("lanes", ()):
        placement = route._norm_str(entry.get("placement"))
        agent = route._norm_str(entry.get("agent"))
        if placement is None or agent is None:
            continue
        by_placement.setdefault(placement, []).append({"agent": agent})

    findings: List[Dict[str, str]] = []
    for placement in sorted(by_placement):
        agent_rules: Dict[str, Tuple[str, ...]] = {}
        has_legal = False
        for lane in by_placement[placement]:
            agent = lane["agent"]
            rules = _lane_exclusion_rules(agent, placement, routing, orca_config=orca_config)
            if not rules:
                has_legal = True
                break
            existing = agent_rules.get(agent, ())
            merged = tuple(dict.fromkeys((*existing, *rules)))
            agent_rules[agent] = merged
        if not has_legal and agent_rules:
            parts = [
                f"{agent}: {', '.join(agent_rules[agent])}"
                for agent in sorted(agent_rules)
            ]
            findings.append(
                _finding(
                    "placement_without_legal_agent",
                    "error",
                    f"placement {placement} has no legal agent ({'; '.join(parts)})",
                )
            )
    return findings


def _check_plane_caps(limits: Mapping[str, Any]) -> List[Dict[str, str]]:
    _, plane_error = route._parse_plane_caps(limits)
    if plane_error is None:
        return []
    detail = plane_error
    _, local_hard, workers_ok = readings._parse_local_workers(dict(limits))
    raw_caps = limits.get("plane_caps")
    if (
        workers_ok
        and isinstance(raw_caps, Mapping)
        and isinstance(raw_caps.get("value"), Mapping)
        and type(raw_caps["value"].get("local")) is int
        and raw_caps["value"]["local"] != local_hard
    ):
        detail = (
            f"{plane_error} "
            f"(plane_caps_local={raw_caps['value']['local']}, "
            f"local_workers_hard={local_hard})"
        )
    return [_finding("plane_caps_invalid", "error", detail)]


def _check_live_lanes_banned(
    routing: Mapping[str, Any],
    lanes_cfg: Mapping[str, Any],
    *,
    orca_config: Optional[Any] = None,
) -> List[Dict[str, str]]:
    findings: List[Dict[str, str]] = []
    for idx, entry in enumerate(lanes_cfg.get("lanes", ())):
        if entry.get("status") != "live":
            continue
        agent = route._norm_str(entry.get("agent"))
        placement = route._norm_str(entry.get("placement"))
        if agent is None or placement is None:
            continue
        rules = _lane_exclusion_rules(agent, placement, routing, orca_config=orca_config)
        if not rules:
            continue
        lane_id = route._norm_str(entry.get("id")) or f"lanes[{idx}]"
        findings.append(
            _finding(
                "live_lane_banned",
                "warn",
                f"lane {lane_id} ({agent} on {placement}) has status=live but is excluded by {', '.join(rules)}",
            )
        )
    return findings


def _check_capacity_source(
    env: Optional[Mapping[str, str]] = None,
    config_dir: Optional[Union[str, Path]] = None,
) -> List[Dict[str, str]]:
    from . import gateway_snapshot

    findings: List[Dict[str, str]] = []
    env_script = readings._env_capacity_script(env)
    cfg_script, cfg_err = readings._load_config_capacity_script(config_dir=config_dir, env=env)
    env_healthy = False

    if env_script is not None:
        _env_path, env_err = readings._validate_script_file(env_script, expand_user=True)
        if env_err is None:
            env_healthy = True
        elif env_err == "capacity_source_not_executable":
            findings.append(
                _finding(
                    env_err,
                    "warn",
                    "WORKRO_CAPACITY_SCRIPT is not executable; capacity readings for route will fail",
                )
            )
        else:
            findings.append(
                _finding(
                    env_err,
                    "warn",
                    "WORKRO_CAPACITY_SCRIPT is unset or does not point to a regular file; "
                    "capacity readings for route will fail",
                )
            )

    cfg_impact = (
        "WORKRO_CAPACITY_SCRIPT environment value is in effect"
        if env_healthy
        else "capacity readings for route will fail"
    )
    if cfg_err is not None:
        findings.append(
            _finding(
                "capacity_source_invalid",
                "error",
                f"config local-exec.json entries.capacity_script is invalid; {cfg_impact}",
            )
        )
    elif cfg_script is not None:
        _cfg_path, cfg_file_err = readings._validate_script_file(cfg_script, expand_user=False)
        if cfg_file_err == "capacity_source_not_executable":
            findings.append(
                _finding(
                    cfg_file_err,
                    "error",
                    f"config local-exec.json entries.capacity_script is not executable; {cfg_impact}",
                )
            )
        elif cfg_file_err is not None:
            findings.append(
                _finding(
                    cfg_file_err,
                    "error",
                    "config local-exec.json entries.capacity_script is missing or does not point to a regular file; "
                    f"{cfg_impact}",
                )
            )

    if env_script is None and cfg_script is None and cfg_err is None:
        loaded, gw_err = gateway_snapshot.load_gateway_snapshot_config(config_dir=config_dir, env=env)
        if gw_err is not None or loaded is None:
            findings.append(
                _finding(
                    "capacity_source_missing",
                    "warn",
                    "WORKRO_CAPACITY_SCRIPT and config local-exec.json entries.capacity_script are unset; "
                    "capacity readings for route will fail",
                )
            )

    return findings


_PROVIDER_SUFFIX = "/vendor/legacy/scripts/vm/provider.sh"


def _grok_vm_lanes(lanes_cfg: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    return [
        entry
        for entry in lanes_cfg.get("lanes", ())
        if isinstance(entry, Mapping)
        and entry.get("id") == "grok-vm"
        and entry.get("status") != "stopped"
    ]


def _check_onboarding_config_files(config_dir: Path) -> List[Dict[str, str]]:
    """Warn on primary hosts when shipped example templates exist but operator files are absent."""
    findings: List[Dict[str, str]] = []
    example_exec = config_dir / "local-exec.example.json"
    if example_exec.is_file() and not (config_dir / "local-exec.json").exists():
        findings.append(
            _finding(
                "setup_local_exec_missing",
                "warn",
                "local-exec.json is missing; copy local-exec.example.json to local-exec.json and set repos, selectors, and push URLs",
            )
        )
    example_accept = config_dir / "accept-policy.example.json"
    if example_accept.is_file() and not (config_dir / "accept-policy.json").exists():
        findings.append(
            _finding(
                "setup_accept_policy_missing",
                "warn",
                "accept-policy.json is missing; copy accept-policy.example.json to accept-policy.json and set per-repo verify_commands",
            )
        )
    return findings


def _nonempty_str(env: Mapping[str, str], key: str) -> Optional[str]:
    raw = env.get(key)
    return raw if type(raw) is str and raw != "" else None


def _regular_nonempty(raw: Any) -> bool:
    if (
        type(raw) is not str
        or not raw
        or "\x00" in raw
        or raw != raw.strip()
        or not os.path.isabs(raw)
        or ".." in Path(raw).parts
    ):
        return False
    try:
        st = os.lstat(raw)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def _ready_provider(raw: Any) -> Optional[str]:
    """Reuse vm_adapter._validate_entry: absolute regular executable, never a symlink."""
    from .vm_adapter import _validate_entry

    try:
        path = _validate_entry(raw)
    except (TypeError, ValueError, OSError):
        return None
    norm = os.path.normpath(path)
    return norm if norm.endswith(_PROVIDER_SUFFIX) else None


def _provider_cmd_ready(config_dir: Optional[Union[str, Path]], env: Mapping[str, str]) -> bool:
    """config.json vm_provider_cmd is what the adapter publishes as PROVIDER_CMD."""
    local = resolve_config_dir(config_dir=config_dir, env=env)
    try:
        cfg = read_config_object(local / "config.json")
    except ConfigFileError:
        cfg = None
    if not isinstance(cfg, Mapping) or "vm_provider_cmd" not in cfg:
        return False
    chosen = _ready_provider(cfg.get("vm_provider_cmd"))
    if chosen is None:
        return False
    ambient = _nonempty_str(env, "PROVIDER_CMD")
    return ambient is None or _ready_provider(ambient) == chosen


def _cloud_list_ready(env: Mapping[str, str]) -> bool:
    """policy.sh repo_slug_listed: LEGION_CLOUD_LANE_FILE, else WORKRO_CLOUD_LANE_FILE."""
    legion = env.get("LEGION_CLOUD_LANE_FILE")
    raw = legion if type(legion) is str and legion != "" else _nonempty_str(env, "WORKRO_CLOUD_LANE_FILE")
    return _regular_nonempty(raw)


def _acct_file_name(name: str) -> bool:
    return 1 <= len(name) <= 32 and all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in name)


def _instabox_key_ready(env: Mapping[str, str]) -> bool:
    """Check Keychain item metadata or file permissions without reading key values."""
    from .vm_adapter import instabox_free_accounts

    prefix = _nonempty_str(env, "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX")
    if prefix and re.fullmatch(r"[A-Za-z0-9._-]+", prefix):
        for name, source in instabox_free_accounts(env).items():
            if source != "keychain":
                continue
            try:
                lookup = subprocess.run(
                    ["/usr/bin/security", "find-generic-password", "-s", f"{prefix}.{name}"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=3, env={"HOME": env["HOME"]} if env.get("HOME") else {},
                )
            except (OSError, ValueError, subprocess.TimeoutExpired):
                break
            if lookup.returncode == 0:
                return True
    raw = _nonempty_str(env, "WORKRO_INSTABOX_KEY_DIR")
    if raw is None or "\x00" in raw or raw != raw.strip() or not os.path.isabs(raw) or ".." in Path(raw).parts:
        return False
    try:
        st = os.lstat(raw)
    except (OSError, ValueError):
        return False
    if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o700 or st.st_uid != os.geteuid():
        return False
    try:
        names = os.listdir(raw)
    except (OSError, ValueError):
        return False
    for name in names:
        if not _acct_file_name(name):
            continue
        try:
            child = os.lstat(os.path.join(raw, name))
        except (OSError, ValueError):
            continue
        if stat.S_ISREG(child.st_mode) and stat.S_IMODE(child.st_mode) == 0o600 and child.st_uid == os.geteuid():
            return True
    return False


def _check_grok_vm_prerequisites(
    lanes_cfg: Mapping[str, Any],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, str]]:
    lanes = _grok_vm_lanes(lanes_cfg)
    if not lanes:
        return []
    probe: Mapping[str, str] = os.environ if env is None else env
    missing: List[str] = []
    if not _provider_cmd_ready(config_dir, probe):
        missing.append("PROVIDER_CMD")
    if not _cloud_list_ready(probe):
        missing.append("cloud_lane_list")
    if not _instabox_key_ready(probe):
        missing.append("instabox_key")
    if not missing:
        return []
    severity = "error" if any(entry.get("status") == "live" for entry in lanes) else "warn"
    return [_finding("grok_vm_prerequisites", severity, "grok-vm missing " + ", ".join(missing))]


def _check_gateway_catalog(
    routing: Mapping[str, Any],
    lanes_cfg: Mapping[str, Any],
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    gateway_runner: Optional[readings.RunCmdFn] = None,
    gateway_timeout: float = keyallow.DEFAULT_GATEWAY_TIMEOUT_S,
) -> List[Dict[str, str]]:
    gateway_cmd = keyallow.load_gateway_cmd(config_dir=config_dir, env=env)
    gateway_prefix = keyallow.load_gateway_prefix(config_dir=config_dir, env=env)
    if gateway_cmd is None or gateway_prefix is None:
        return [
            _finding(
                "gateway_catalog_unavailable",
                "warn",
                "gateway catalog unavailable: gateway_cmd or gateway_prefix missing or invalid",
            )
        ]

    cmd_env = dict(env) if env is not None else None
    try:
        catalog, fetch_err = keyallow.fetch_gateway_catalog_result(
            gateway_cmd,
            runner=gateway_runner,
            timeout=gateway_timeout,
            env=cmd_env,
        )
    except Exception:
        catalog, fetch_err = None, "command_failed"

    if fetch_err == "parse_failed":
        return [
            _finding(
                "catalog_parse_failed",
                "error",
                "gateway catalog parse failed: gateway groups output is empty or unparsable",
            )
        ]

    if catalog is None:
        return [
            _finding(
                "gateway_catalog_unavailable",
                "warn",
                "gateway catalog unavailable: command failed or output unparsable",
            )
        ]

    findings: List[Dict[str, str]] = []
    if catalog.degraded_groups or catalog.degraded_routes or catalog.degraded_member_count:
        findings.append(
            _finding(
                "catalog_parse_failed",
                "error",
                f"gateway catalog parse failed: {len(catalog.degraded_groups)} group(s) "
                f"and {catalog.degraded_member_count} member(s) degraded to unknown",
            )
        )

    keyallow_map = keyallow.load_keyallow_map(config_dir=config_dir, env=env)
    if keyallow_map is None:
        findings.append(
            _finding(
                "gateway_catalog_unavailable",
                "warn",
                "gateway catalog unavailable: keyallow-map.json unreadable or invalid",
            )
        )
        return findings

    rated_models = keyallow.rated_models_from_config(dict(routing), dict(lanes_cfg))
    if rated_models is None:
        findings.append(
            _finding(
                "gateway_catalog_unavailable",
                "warn",
                "gateway catalog unavailable: rated models could not be parsed from config",
            )
        )
        return findings

    status_map = catalog.status_map()
    degraded_routes = frozenset(catalog.degraded_routes)
    for lane in sorted(rated_models):
        provider = keyallow_map.get(lane)
        for model_id in sorted(rated_models[lane]):
            if provider is None:
                findings.append(
                    _finding(
                        "rated_model_not_in_catalog",
                        "warn",
                        f"lane {lane} rated model {model_id} has no provider mapping in keyallow-map.json",
                    )
                )
                continue
            parsed = keyallow._parse_rated_model_id(model_id)
            if parsed is None:
                findings.append(
                    _finding(
                        "rated_model_not_in_catalog",
                        "warn",
                        f"lane {lane} rated model {model_id} has no gateway catalog member for {gateway_prefix}/{provider}/{model_id}",
                    )
                )
                continue
            base_model, req_ctx = parsed
            lookup_key = (gateway_prefix, provider, base_model, req_ctx)
            if lookup_key in degraded_routes:
                continue
            if lookup_key not in status_map:
                findings.append(
                    _finding(
                        "rated_model_not_in_catalog",
                        "warn",
                        f"lane {lane} rated model {model_id} has no gateway catalog member for {gateway_prefix}/{provider}/{model_id}",
                    )
                )
    return findings


def _check_gateway_catalog_parse(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    gateway_runner: Optional[readings.RunCmdFn] = None,
    gateway_timeout: float = keyallow.DEFAULT_GATEWAY_TIMEOUT_S,
) -> List[Dict[str, str]]:
    """Surface gateway catalog parse/degradation errors during default `doctor` runs.

    Runs only when `gateway_cmd` is configured in `config.json` and either an explicit
    `gateway_runner` was supplied or `gateway_cmd` is an executable file on disk.
    Missing config, command execution failures, and missing rated-model mappings stay
    silent (those remain `--gateway` checks).
    """
    gateway_cmd = keyallow.load_gateway_cmd(config_dir=config_dir, env=env)
    if gateway_cmd is None:
        return []
    if gateway_runner is None and not (os.path.isfile(gateway_cmd) and os.access(gateway_cmd, os.X_OK)):
        return []

    cmd_env = dict(env) if env is not None else None
    try:
        catalog, fetch_err = keyallow.fetch_gateway_catalog_result(
            gateway_cmd,
            runner=gateway_runner,
            timeout=gateway_timeout,
            env=cmd_env,
        )
    except Exception:
        return []

    if fetch_err == "parse_failed":
        return [
            _finding(
                "catalog_parse_failed",
                "error",
                "gateway catalog parse failed: gateway groups output is empty or unparsable",
            )
        ]

    if catalog is None:
        return []

    if catalog.degraded_groups or catalog.degraded_routes or catalog.degraded_member_count:
        return [
            _finding(
                "catalog_parse_failed",
                "error",
                f"gateway catalog parse failed: {len(catalog.degraded_groups)} group(s) "
                f"and {catalog.degraded_member_count} member(s) degraded to unknown",
            )
        ]

    return []


def _check_lane_probes(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    probe_runner: Optional[Any] = None,
    probe_timeout: float = lane_probe.DEFAULT_PROBE_TIMEOUT_S,
    probe_key_paths: Optional[Mapping[str, Any]] = None,
) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
    report = lane_probe.probe_lanes(
        config_dir=config_dir,
        env=env,
        apply=False,
        runner=probe_runner,
        timeout_s=probe_timeout,
        key_paths=probe_key_paths,
    )
    findings: List[Dict[str, str]] = []
    probed_rows = [row for row in report.get("results", ()) if not row.get("skipped")]
    for row in probed_rows:
        lane_id = row.get("lane_id", "")
        agent = row.get("agent", "")
        placement = row.get("placement", "")
        prev = row.get("previous_status", "")
        reason = row.get("probe_reason", "probe_failed")
        probed_at = row.get("probed_at", "")
        if not row.get("ok"):
            severity = "error" if prev == "live" else "warn"
            findings.append(
                _finding(
                    "lane_probe_failed",
                    severity,
                    f"lane {lane_id} ({agent} on {placement}) failed probe: "
                    f"{reason} (probed_at={probed_at}, current_status={prev})",
                )
            )
        elif prev == "stopped":
            findings.append(
                _finding(
                    "lane_probe_recovered",
                    "warn",
                    f"lane {lane_id} ({agent} on {placement}) passed probe and can recover "
                    f"from stopped to live (probed_at={probed_at})",
                )
            )
    live_probed_rows = [row for row in probed_rows if row.get("previous_status") == "live"]
    if live_probed_rows and all(not row.get("ok") for row in probed_rows):
        findings.append(
            _finding(
                "all_lane_probes_failed",
                "error",
                f"all {len(probed_rows)} probed lane(s) failed; no healthy lane verified",
            )
        )
    return findings, report


def _check_paid_config(
    routing: Mapping[str, Any], lanes_cfg: Mapping[str, Any], *, config_dir: Path,
) -> List[Dict[str, str]]:
    """Fail-closed consistency of lane launch models, paid_accounts groups and readings-map providers.

    Details name only config keys and lane ids, never launch model values or account names.
    """
    findings: List[Dict[str, str]] = []
    lanes = [entry for entry in lanes_cfg.get("lanes", ()) if isinstance(entry, Mapping)]
    for index, lane in enumerate(lanes):
        if "launch_model" not in lane:
            continue
        value = lane["launch_model"]
        if (
            lane.get("account_lane") == "deepseek"
            and lane.get("key") == "gateway"
            and is_group_launch_model(value)
        ):
            continue
        parts = parse_qualified_launch_model(value)
        if parts is None or not all(parts) or not valid_launch_model(value, parts[2]):
            lane_id = lane.get("id") if isinstance(lane.get("id"), str) else f"#{index}"
            findings.append(_finding(
                "lane_launch_model_invalid", "error",
                f"lane {lane_id} launch_model is not a valid qualified prefix/provider/model id",
            ))
    if "paid_accounts" in routing:
        paid, groups = routing.get("paid_accounts"), routing.get("groups")
        if not isinstance(paid, Mapping) or not isinstance(groups, Mapping):
            findings.append(_finding("paid_accounts_invalid", "error", "routing paid_accounts or groups is not an object"))
        else:
            for group in sorted(str(key) for key in paid if key not in groups):
                findings.append(_finding(
                    "paid_accounts_unknown_group", "error",
                    f"routing paid_accounts group {group} is not declared in routing groups",
                ))
    try:
        readings_map: Any = read_config_object(Path(config_dir) / "readings-map.json")
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return findings
        findings.append(_finding("readings_map_invalid", "error", "readings-map.json is unreadable or not a JSON object"))
        return findings
    if "providers" not in readings_map:
        return findings
    providers = readings_map.get("providers")
    if not isinstance(providers, Mapping):
        findings.append(_finding("readings_map_invalid", "error", "readings-map.json providers is not an object"))
        return findings
    # Declarations count exactly as routing accepts them: padded or empty account_lane values are rejected, never trimmed.
    account_lanes = {lane["account_lane"] for lane in lanes if route._norm_str(lane.get("account_lane")) is not None}
    for name in sorted(str(key) for key in providers):
        spec = providers[name]
        # Effective lane mirrors readings.load_readings_map: lane defaults to the provider name, both trimmed.
        provider_lane = spec.get("lane", name) if isinstance(spec, Mapping) else None
        provider_lane = provider_lane.strip() if isinstance(provider_lane, str) else ""
        if not provider_lane or provider_lane not in account_lanes:
            findings.append(_finding(
                "readings_provider_unknown_lane", "error",
                f"readings-map provider {name} lane does not match any account_lane in lanes.json",
            ))
    return findings


_AGENT_SEAT_COMMANDS = {
    "codex": "codex",
    "claude": "claude",
    "grok": "grok",
    "cursor": "cursor-agent",
    "agy": "agy",
}


def _command_is_runnable(command: str, env: Mapping[str, str]) -> bool:
    """True for an absolute path or a bare name on PATH that ends at a regular executable file."""
    def executable(path: str) -> bool:
        if "\x00" in path:
            return False
        try:
            return os.path.isfile(path) and os.access(path, os.X_OK)
        except (OSError, ValueError):
            return False

    if not command or "\x00" in command:
        return False
    if os.path.isabs(command):
        return executable(command)
    search_path = env.get("PATH")
    if not search_path or os.path.dirname(command):
        return False
    return any(executable(os.path.join(directory, command)) for directory in search_path.split(os.pathsep))


def _check_agent_commands(
    lanes_cfg: Mapping[str, Any], *, config_dir: Path, env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, str]]:
    """Report commands that live local seats start but this machine lacks; details hold bare names only."""
    agents = {
        route._norm_str(lane.get("agent"))
        for lane in lanes_cfg.get("lanes", ())
        if isinstance(lane, Mapping) and lane.get("status") == "live"
        and route._norm_str(lane.get("placement")) == "local"
    }
    if not agents:
        return []

    env = os.environ if env is None else env
    try:
        doc = read_config_object(config_dir / "local-exec.json")
        config = exec_local_config._parse_local_exec_config_doc(doc)
        orca_cmd = config.orca_cmd
        if doc.get("entries", {}).get("orca_cmd") is None:
            # The loader uses the process environment, which may differ from the doctor's.
            orca_cmd = (env.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
        # JSON accepts unpaired surrogates that cannot be written to the CLI report.
        orca_cmd.encode("utf-8")
    except (ConfigFileError, exec_local_config.ExecLocalError, UnicodeError):
        return []

    targets = [(f"agent {agent}", command) for agent, command in _AGENT_SEAT_COMMANDS.items() if agent in agents]
    targets.append(("orca", orca_cmd))
    return [
        _finding("agent_command_missing", "error", f"{subject} missing {Path(command).name or '(no name)'}")
        for subject, command in targets
        if not _command_is_runnable(command, env)
    ]


# Planes whose dispatch adapters enforce a cloud lane table:
# - cursor_cloud: cursor_cloud.py reads local-exec.json cursor_cloud.cloud_lane_file
# - agy_cloud / agy_native_cloud: remote_dispatch.py invokes agy-dispatch.sh, which reads WORKRO_CLOUD_LANE_FILE
# claude_cloud (scripts/cloud/claude-cloud-dispatch.sh) and codex_cloud (codex_cloud.py)
# enforce repo-policy.json directly and do not read a cloud lane table file.
_CLOUD_TABLE_PLACEMENTS: Tuple[str, ...] = (
    "cursor_cloud",
    "agy_cloud",
    "agy_native_cloud",
)

_ORCA_REMOTE_IGNORED_ERRORS = frozenset({
    "missing_exec_config",
    "invalid_exec_config",
    "missing_orca_config",
    "remote_a_orca_unconfigured",
})


_CURSOR_CLOUD_TABLE_REASONS: Mapping[str, str] = {
    "cursor_cloud_lane_file_missing": "missing",
    "cursor_cloud_lane_file_symlink": "symlink",
    "cursor_cloud_lane_file_unreadable": "unreadable",
    "cursor_cloud_lane_file_is_dir": "is_dir",
    "cursor_cloud_lane_file_not_regular": "not_regular",
    "cursor_cloud_lane_file_not_absolute": "not_absolute",
    "cursor_cloud_lane_file_in_repo": "in_repo",
    "cursor_cloud_lane_file_in_state_dir": "in_state_dir",
}


def _validate_env_cloud_table_path(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    """Validate an env-configured cloud table path without following symlinks or crashing on NUL/surrogates."""
    if type(raw) is not str or not raw or "\x00" in raw or raw != raw.strip():
        return None, "invalid_path"
    try:
        raw.encode("utf-8")
        os.fsencode(raw)
    except (UnicodeEncodeError, ValueError):
        return None, "invalid_path"
    if not os.path.isabs(raw):
        return None, "not_absolute"
    if ".." in Path(raw).parts:
        return None, "invalid_path"
    try:
        st = os.lstat(raw)
    except FileNotFoundError:
        return None, "missing"
    except ValueError:
        return None, "invalid_path"
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if stat.S_ISDIR(st.st_mode):
        return None, "is_dir"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular"
    return raw, None


def _regular_no_symlink_file(raw: Any) -> bool:
    valid_path, err = _validate_env_cloud_table_path(raw)
    return valid_path is not None and err is None


def _read_cloud_table_text(table: str) -> Tuple[Optional[str], Optional[str]]:
    """Read a validated regular non-symlink cloud table without following symlinks."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(table, flags)
    except FileNotFoundError:
        return None, "missing"
    except ValueError:
        return None, "invalid_path"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink"
        return None, "unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "is_dir" if stat.S_ISDIR(st.st_mode) else "not_regular"
        chunks: List[bytes] = []
        total = 0
        max_bytes = 8 << 20
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "unreadable"
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace"), None
    except OSError:
        return None, "unreadable"
    finally:
        os.close(fd)


def _cloud_table_path_finding(source_desc: str, planes: Sequence[str], reason: str) -> Dict[str, str]:
    planes_text = ", ".join(planes)
    if reason == "not_configured":
        return _finding(
            "cloud_table_missing",
            "warn",
            f"{source_desc} for {planes_text} is not configured; the dispatch gate refuses cloud repos",
        )
    if reason == "missing":
        return _finding(
            "cloud_table_missing",
            "warn",
            f"{source_desc} for {planes_text} points to a missing file; the dispatch gate refuses cloud repos",
        )
    return _finding(
        "cloud_table_unreadable",
        "error",
        f"{source_desc} for {planes_text} is invalid or unreadable ({reason}); the dispatch gate refuses cloud repos",
    )


def _read_vendor_env_var(config_dir: Path, name: str) -> Optional[str]:
    """Read one env var from deploy.json's vendor_env_file via engine_checkout's safe parser."""
    try:
        deploy_doc = _load_optional_json_object(config_dir / "deploy.json")
    except (ConfigFileError, OSError, ValueError):
        return None
    if not isinstance(deploy_doc, Mapping):
        return None
    vendor_env_file = deploy_doc.get("vendor_env_file")
    if type(vendor_env_file) is not str or not vendor_env_file:
        return None
    try:
        vendor_env = engine_checkout.load_vendor_env(vendor_env_file)
    except (engine_checkout.EngineCheckoutRefused, OSError, ValueError, TypeError):
        return None
    value = vendor_env.get(name)
    return value if type(value) is str and value != "" else None


def _check_cloud_table(
    routing: Mapping[str, Any],
    lanes_cfg: Mapping[str, Any],
    *,
    config_dir: Path,
    env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, str]]:
    """Verify configured cloud tables and name allowed repos missing from each dispatch gate table."""
    active_planes = sorted({
        placement
        for lane in lanes_cfg.get("lanes", ())
        if isinstance(lane, Mapping)
        and (placement := route._norm_str(lane.get("placement"))) in _CLOUD_TABLE_PLACEMENTS
        and lane.get("status") == "live"
        and (placement != "cursor_cloud" or (route._norm_str(lane.get("agent")) or "").lower() == "cursor")
        and not route._placement_banned(lane.get("agent"), placement, routing)
        and not route.remote_dispatch_exclusion(lane.get("agent"), placement)
    })
    if not active_planes:
        return []
    from . import cursor_cloud

    try:
        parsed_policy = route.parse_repo_policy(load_repo_policy(config_dir=config_dir))
    except (OverflowError, UnicodeError):
        # Out-of-range numbers and unencodable paths can raise during config validation.
        return []

    probe_env: Mapping[str, str] = os.environ if env is None else env
    findings: List[Dict[str, str]] = []
    by_table: Dict[Tuple[str, str], List[str]] = {}

    # cursor_cloud dispatch (cursor_cloud.py) reads ONLY local-exec.json cursor_cloud.cloud_lane_file
    # and injects it as WORKRO_CLOUD_LANE_FILE after stripping ambient env vars.
    if "cursor_cloud" in active_planes:
        source_desc = "local-exec.json cursor_cloud.cloud_lane_file"
        try:
            local_exec_doc: Optional[Dict[str, Any]] = read_config_object(config_dir / "local-exec.json")
            local_exec_err: Optional[str] = None
        except ConfigFileError as exc:
            local_exec_doc = None
            local_exec_err = exc.kind
        if local_exec_err is not None and local_exec_err != "missing":
            # Corrupt/unreadable local-exec.json is already surfaced by _check_local_exec_json.
            pass
        elif (
            not isinstance(local_exec_doc, Mapping)
            or "cursor_cloud" not in local_exec_doc
            or local_exec_doc["cursor_cloud"] is None
        ):
            findings.append(_cloud_table_path_finding(source_desc, ("cursor_cloud",), "not_configured"))
        else:
            cc = local_exec_doc["cursor_cloud"]
            if not isinstance(cc, Mapping):
                findings.append(_cloud_table_path_finding(source_desc, ("cursor_cloud",), "invalid_config"))
            elif "cloud_lane_file" not in cc or cc["cloud_lane_file"] is None or cc["cloud_lane_file"] == "":
                findings.append(_cloud_table_path_finding(source_desc, ("cursor_cloud",), "not_configured"))
            else:
                raw_repos = local_exec_doc.get("repos")
                repo_roots = (
                    tuple(v for v in raw_repos.values() if cursor_cloud._is_encodable_path_str(v) and v)
                    if isinstance(raw_repos, Mapping)
                    else ()
                )
                state_roots = cursor_cloud._state_dir_roots(probe_env.get("WORKRO_STATE_DIR"))
                try:
                    val_p, perr = cursor_cloud._valid_cursor_path(
                        cc["cloud_lane_file"],
                        field="cloud_lane_file",
                        require_private=False,
                        repo_roots=repo_roots,
                        state_roots=state_roots,
                    )
                except (OSError, ValueError, OverflowError, UnicodeError):
                    val_p, perr = None, "invalid_cursor_cloud_lane_file"
                if perr is not None or val_p is None:
                    reason = _CURSOR_CLOUD_TABLE_REASONS.get(perr or "", "invalid_path")
                    findings.append(_cloud_table_path_finding(source_desc, ("cursor_cloud",), reason))
                else:
                    by_table.setdefault((val_p, source_desc), []).append("cursor_cloud")

    # agy_cloud / agy_native_cloud dispatch via agy-dispatch.sh:210, which reads ONLY WORKRO_CLOUD_LANE_FILE
    # (never LEGION_CLOUD_LANE_FILE and never local-exec.json). At engine launch, engine_checkout loads
    # deploy.json's vendor_env_file into the environment, so fall back to that file when unset/empty in env.
    agy_planes = [plane for plane in active_planes if plane != "cursor_cloud"]
    if agy_planes:
        workro_raw = probe_env.get("WORKRO_CLOUD_LANE_FILE")
        if workro_raw is None or (type(workro_raw) is str and workro_raw == ""):
            workro_raw = _read_vendor_env_var(config_dir, "WORKRO_CLOUD_LANE_FILE")
        if workro_raw is None or (type(workro_raw) is str and workro_raw == ""):
            findings.append(_cloud_table_path_finding("WORKRO_CLOUD_LANE_FILE", agy_planes, "not_configured"))
        else:
            valid_env_path, env_err = _validate_env_cloud_table_path(workro_raw)
            if env_err is not None or valid_env_path is None:
                findings.append(
                    _cloud_table_path_finding("WORKRO_CLOUD_LANE_FILE", agy_planes, env_err or "invalid_path")
                )
            else:
                by_table.setdefault((valid_env_path, "WORKRO_CLOUD_LANE_FILE"), []).extend(agy_planes)

    if not by_table:
        return findings

    denied = dict(parsed_policy.denied_placements) if parsed_policy is not None else {}
    for (table, source_desc), group_planes in by_table.items():
        text, read_err = _read_cloud_table_text(table)
        if read_err is not None or text is None:
            findings.append(_cloud_table_path_finding(source_desc, group_planes, read_err or "unreadable"))
            continue
        if parsed_policy is None:
            continue
        # Same rule as repo_slug_listed in policy.sh: awk lines end at "\n" only.
        listed = {line.split("|")[1].strip(" \t").lower() for line in text.split("\n") if "|" in line}
        for repo, local_only in parsed_policy.repos:
            if local_only or repo.lower() in listed:
                continue
            repo_denied = denied.get(repo, ())
            allowed_planes = [plane for plane in group_planes if plane not in repo_denied]
            if not allowed_planes:
                continue
            planes_text = ", ".join(allowed_planes)
            findings.append(
                _finding(
                    "cloud_table_repo_missing",
                    "warn",
                    f"repo {repo} may run on {planes_text} but has no row in the table that {source_desc} "
                    "names; the dispatch gate refuses it",
                )
            )
    return findings


def _validate_ssh_bin_entry(
    raw_ssh: Any,
    *,
    source_name: str,
    env: Mapping[str, str],
) -> List[Dict[str, str]]:
    if raw_ssh is None:
        return []
    if (
        type(raw_ssh) is not str
        or not raw_ssh.strip()
        or raw_ssh != raw_ssh.strip()
        or "\x00" in raw_ssh
        or any(ch.isspace() for ch in raw_ssh)
        or keyallow._has_control_chars(raw_ssh)
    ):
        return [_finding("ssh_bin_invalid", "error", f"{source_name} ssh_bin is invalid")]
    try:
        raw_ssh.encode("utf-8")
    except UnicodeEncodeError:
        return [_finding("ssh_bin_invalid", "error", f"{source_name} ssh_bin contains invalid UTF-8 surrogate data")]
    parts = Path(raw_ssh).parts
    name = Path(raw_ssh).name
    if (
        ".." in parts
        or ("/" in raw_ssh and not os.path.isabs(raw_ssh))
        or "\\" in raw_ssh
        or not name
        or keyallow._FORBIDDEN_COMMAND_RE.fullmatch(name) is not None
    ):
        return [_finding("ssh_bin_invalid", "error", f"{source_name} ssh_bin is invalid")]
    if not _command_is_runnable(raw_ssh, env):
        return [
            _finding(
                "ssh_bin_not_executable",
                "error",
                f"{source_name} ssh_bin is not executable ({name})",
            )
        ]
    if os.path.isabs(raw_ssh):
        resolved_name = Path(os.path.realpath(raw_ssh)).name
        if resolved_name and keyallow._FORBIDDEN_COMMAND_RE.fullmatch(resolved_name) is not None:
            return [_finding("ssh_bin_invalid", "error", f"{source_name} ssh_bin is invalid")]
    return []


def _check_orca_remote_config(
    config_dir: Path,
    *,
    orca_err: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, str]]:
    """Surface orca-remote.json / local-exec orca load errors and verify configured ssh_bin executability."""
    probe_env: Mapping[str, str] = os.environ if env is None else env
    findings: List[Dict[str, str]] = []

    if orca_err is not None and orca_err not in _ORCA_REMOTE_IGNORED_ERRORS:
        findings.append(
            _finding(
                "orca_remote_config_invalid",
                "error",
                f"local-exec.json orca config is invalid ({orca_err})",
            )
        )

    orca_remote_path = config_dir / "orca-remote.json"
    try:
        doc = read_config_object(orca_remote_path)
    except ConfigFileError as exc:
        if exc.kind != "missing":
            findings.append(
                _finding(
                    "orca_remote_config_invalid",
                    "error",
                    f"orca-remote.json is unreadable or invalid ({exc.kind})",
                )
            )
    else:
        if _has_unpaired_surrogate(doc):
            findings.append(
                _finding(
                    "orca_remote_config_invalid",
                    "error",
                    "orca-remote.json contains invalid UTF-8 surrogate data",
                )
            )
        else:
            if "ssh_bin" in doc:
                findings.extend(
                    _validate_ssh_bin_entry(doc["ssh_bin"], source_name="orca-remote.json", env=probe_env)
                )
            if "remote" in doc and doc["remote"] is not None:
                if isinstance(doc["remote"], Mapping):
                    if "ssh_bin" in doc["remote"]:
                        findings.extend(
                            _validate_ssh_bin_entry(
                                doc["remote"]["ssh_bin"], source_name="orca-remote.json remote", env=probe_env
                            )
                        )
                else:
                    findings.append(
                        _finding(
                            "orca_remote_config_invalid",
                            "error",
                            "orca-remote.json remote must be an object",
                        )
                    )

    try:
        cap_doc = read_config_object(config_dir / "capacity.json")
    except ConfigFileError:
        cap_doc = None
    if isinstance(cap_doc, Mapping) and isinstance(cap_doc.get("remote"), Mapping) and "ssh_bin" in cap_doc["remote"]:
        findings.extend(
            _validate_ssh_bin_entry(cap_doc["remote"]["ssh_bin"], source_name="capacity.json remote", env=probe_env)
        )

    try:
        le_doc = read_config_object(config_dir / "local-exec.json")
    except ConfigFileError:
        le_doc = None
    if isinstance(le_doc, Mapping) and isinstance(le_doc.get("entries"), Mapping) and "ssh_bin" in le_doc["entries"]:
        findings.extend(
            _validate_ssh_bin_entry(le_doc["entries"]["ssh_bin"], source_name="local-exec.json entries", env=probe_env)
        )

    return findings


def _check_secondary_host_commands(
    *, config_dir: Path, env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, str]]:
    """Verify configured host CLI commands on secondary hosts even when local-exec.json is absent."""
    probe_env: Mapping[str, str] = os.environ if env is None else env
    try:
        doc = read_config_object(config_dir / "local-exec.json")
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return []
        orca_cmd = (probe_env.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
        try:
            orca_cmd.encode("utf-8")
        except UnicodeError:
            return []
    else:
        try:
            config = exec_local_config._parse_local_exec_config_doc(doc)
            orca_cmd = config.orca_cmd
            if doc.get("entries", {}).get("orca_cmd") is None:
                orca_cmd = (probe_env.get("ORCA_CLI_COMMAND") or "").strip() or "orca"
            orca_cmd.encode("utf-8")
        except (exec_local_config.ExecLocalError, UnicodeError):
            return []
    if not _command_is_runnable(orca_cmd, probe_env):
        return [_finding("agent_command_missing", "error", f"orca missing {Path(orca_cmd).name or '(no name)'}")]
    return []


def start_check_report(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Report the unpinned start policy without exposing local paths."""
    probe_env: Mapping[str, str] = os.environ if env is None else env
    try:
        root, source = engine_pin.resolve_deploy_root(
            resolve_config_dir(config_dir=config_dir, env=probe_env), probe_env
        )
    except engine_pin.EngineStartRefused as exc:
        # Invalid settings block startup. Only a missing setting is unenforced.
        source = exc.source or ("env" if engine_pin.DEPLOY_ROOT_ENV in probe_env else "deploy.json")
        return {"enforced": True, "source": source, "reason": exc.reason}
    return {"enforced": root is not None, "source": source}


def _check_native_cloud_local_ban(routing: Mapping[str, Any]) -> List[Dict[str, str]]:
    _, ban_err = route.parse_native_cloud_local_ban(routing, default_when_missing=True)
    if ban_err is None:
        return []
    return [_finding("native_cloud_local_ban_invalid", "error", f"routing.json native_cloud_local_ban is invalid ({ban_err})")]


_DOCTOR_ROUTING_SCHEMA = {
    **route._EXTENDED_ROUTING,
    "optional": {
        **route._EXTENDED_ROUTING.get("optional", {}),
        "agent_placement_bans": {
            "type": "list",
            "item": {
                "type": "dict",
                "keys": {"agent": schema.TEXT, "placement": schema.TEXT},
                "optional": {"source": schema.TEXT},
            },
            "unique": True,
        },
    },
}


def _has_unpaired_surrogate(value: Any) -> bool:
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return True
        return False
    if isinstance(value, Mapping):
        return any(_has_unpaired_surrogate(k) or _has_unpaired_surrogate(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_unpaired_surrogate(item) for item in value)
    return False


def _check_routing_config(
    routing: Mapping[str, Any],
    lanes_cfg: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, str]]:
    """Validate routing.json against the extended routing schema (deferred fields checked separately)."""
    if not isinstance(routing, Mapping):
        return [_finding("routing_config_invalid", "error", "routing.json must be a JSON object")]
    if not routing and isinstance(lanes_cfg, Mapping) and not lanes_cfg.get("lanes"):
        return []
    candidate = {
        key: value
        for key, value in routing.items()
        if key not in ("paid_accounts", "native_cloud_local_ban")
    }
    if not schema.validate(candidate, _DOCTOR_ROUTING_SCHEMA):
        return [_finding("routing_config_invalid", "error", "routing.json failed schema validation")]
    return []


def _check_repo_policy(config_dir: Path) -> List[Dict[str, str]]:
    """Fail closed when repo-policy.json is present and corrupt, unsealed, or has a broken legacy merge."""
    path = config_dir / "repo-policy.json"
    try:
        doc = read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return []
        return [_finding("repo_policy_invalid", "error", f"repo-policy.json is unreadable or invalid ({exc.kind})")]
    if policy.REPO_PROVENANCE_KEY in doc:
        return [_finding("repo_policy_invalid", "error", "repo-policy.json contains forbidden reserved provenance key")]
    err_reason, _err_msg = policy._validate_workro_policy_checked(doc)
    if err_reason == policy.POLICY_DIGEST_INVALID_REASON:
        return [_finding("repo_policy_digest_invalid", "error", "repo-policy.json is unsealed or has a sha256 digest mismatch")]
    if err_reason is not None:
        return [_finding("repo_policy_invalid", "error", "repo-policy.json failed schema validation")]

    has_legacy_ref = "legacy_policy_path" in doc
    if not has_legacy_ref:
        try:
            cfg_doc = read_config_object(config_dir / "config.json")
        except ConfigFileError:
            cfg_doc = None
        has_legacy_ref = isinstance(cfg_doc, Mapping) and "legacy_repo_policy_path" in cfg_doc
    if has_legacy_ref:
        merged, merge_reason, _ = policy.load_repo_policy_checked(config_dir=config_dir)
        if merged is None:
            return [
                _finding(
                    "repo_policy_invalid",
                    "error",
                    f"repo-policy.json legacy policy merge failed ({merge_reason or 'invalid'})",
                )
            ]
    return []


def _check_config_json(config_dir: Path) -> List[Dict[str, str]]:
    """Fail closed when config.json is present and unreadable, malformed, or has invalid known fields."""
    path = config_dir / "config.json"
    try:
        doc = read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return []
        return [_finding("config_json_invalid", "error", f"config.json is unreadable or invalid ({exc.kind})")]
    if _has_unpaired_surrogate(doc):
        return [_finding("config_json_invalid", "error", "config.json contains invalid UTF-8 surrogate data")]

    findings: List[Dict[str, str]] = []
    if "gateway_cmd" in doc and not keyallow._is_strict_command(doc["gateway_cmd"]):
        findings.append(_finding("config_json_invalid", "error", "config.json gateway_cmd is invalid"))
    if "gateway_prefix" in doc and not keyallow._is_strict_token(doc["gateway_prefix"]):
        findings.append(_finding("config_json_invalid", "error", "config.json gateway_prefix is invalid"))
    if "legacy_repo_policy_path" in doc:
        raw_lp = doc["legacy_repo_policy_path"]
        if (
            type(raw_lp) is not str
            or not raw_lp.strip()
            or raw_lp != raw_lp.strip()
            or raw_lp == "."
            or any(tok in raw_lp for tok in ("..", "/", "\\", "\x00"))
        ):
            findings.append(_finding("config_json_invalid", "error", "config.json legacy_repo_policy_path is invalid"))
    if "vm_provider_cmd" in doc:
        raw_vp = doc["vm_provider_cmd"]
        if type(raw_vp) is not str or not raw_vp.strip():
            findings.append(_finding("config_json_invalid", "error", "config.json vm_provider_cmd must be a non-empty string"))
    for map_field in ("key_paths", "lane_key_paths"):
        if map_field in doc:
            raw_map = doc[map_field]
            if (
                type(raw_map) is not dict
                or any(
                    type(k) is not str or not k.strip() or type(v) is not str or not v.strip()
                    for k, v in raw_map.items()
                )
            ):
                findings.append(_finding("config_json_invalid", "error", f"config.json {map_field} must map non-empty strings"))
    return findings


def _check_local_exec_json(
    config_dir: Path,
    *,
    capacity_findings: Sequence[Mapping[str, str]] = (),
) -> List[Dict[str, str]]:
    """Fail closed when local-exec.json is present and corrupt or violates schema."""
    cap_already_invalid = any(
        item.get("check") == "capacity_source_invalid" and item.get("severity") == "error"
        for item in capacity_findings
    )
    path = config_dir / "local-exec.json"
    try:
        doc = read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return []
        if cap_already_invalid:
            return []
        return [_finding("local_exec_invalid", "error", f"local-exec.json is unreadable or invalid ({exc.kind})")]

    try:
        exec_local_config._parse_local_exec_config_doc(doc)
    except UnicodeEncodeError:
        # Unpaired UTF-16 surrogates inside valid JSON strings (invalid UTF-8 bytes
        # on disk are already caught as ConfigFileError by read_config_object above).
        return []
    except exec_local_config.ExecLocalError:
        if cap_already_invalid:
            return []
        return [_finding("local_exec_invalid", "error", "local-exec.json failed schema validation")]

    findings: List[Dict[str, str]] = []
    if "remote_suite" in doc:
        from . import remote_suite

        _rs_cfg, rs_err = remote_suite._load_suite_config(config_dir)
        if rs_err is not None:
            findings.append(_finding("local_exec_invalid", "error", f"local-exec.json remote_suite is invalid ({rs_err})"))
    if "vm_verify_commands" in doc:
        from . import vm_adapter

        if vm_adapter._parse_vm_verify_commands_map(doc["vm_verify_commands"]) is None:
            findings.append(_finding("local_exec_invalid", "error", "local-exec.json vm_verify_commands is invalid"))
    return findings


def run_doctor(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    check_gateway: bool = False,
    no_gateway_exec: Optional[bool] = None,
    role: Optional[str] = None,
    gateway_runner: Optional[readings.RunCmdFn] = None,
    gateway_timeout: float = keyallow.DEFAULT_GATEWAY_TIMEOUT_S,
    probe: bool = False,
    probe_runner: Optional[Any] = None,
    probe_timeout: float = lane_probe.DEFAULT_PROBE_TIMEOUT_S,
    probe_key_paths: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run read-only config health checks and return `{ok, findings}`."""
    probe_env: Mapping[str, str] = os.environ if env is None else env
    local_dir = resolve_config_dir(config_dir=config_dir, env=env)
    effective_role = _resolve_doctor_role(local_dir, env, role)
    skip_gateway_exec = (
        bool(no_gateway_exec)
        if no_gateway_exec is not None
        else (
            not check_gateway
            and (
                _env_flag_enabled(probe_env, NO_GATEWAY_EXEC_ENV)
                or (effective_role == "secondary" and gateway_runner is None)
            )
        )
    )

    if effective_role == "secondary":
        routing = _load_optional_json_object(local_dir / "routing.json")
        lanes_cfg = _load_optional_json_object(local_dir / "lanes.json")
        limits = _load_optional_json_object(local_dir / "limits.json")
        if lanes_cfg is not None:
            raw_lanes = lanes_cfg.get("lanes")
            if type(raw_lanes) is not list or any(type(entry) is not dict for entry in raw_lanes):
                raise ConfigFileError("invalid lanes list", local_dir / "lanes.json")
    else:
        config = load_doctor_config(config_dir=config_dir, env=env)
        routing = config["routing"]
        lanes_cfg = config["lanes"]
        limits = config["limits"]

    orca_config, orca_err = orca_remote.load_orca_remote_config(config_dir=local_dir, check_exec=False)

    findings: List[Dict[str, str]] = []
    start_check: Optional[Dict[str, Any]] = None
    if effective_role == "secondary":
        start_check = start_check_report(config_dir=local_dir, env=env)
        if "reason" in start_check:
            findings.append(
                _finding(
                    "start_check_failed",
                    "error",
                    f"start_check refused ({start_check['source']}: {start_check['reason']})",
                )
            )
    if effective_role != "secondary":
        findings.extend(_check_onboarding_config_files(local_dir))
    if routing is not None:
        findings.extend(_check_routing_config(routing, lanes_cfg))
    findings.extend(_check_repo_policy(local_dir))
    findings.extend(_check_config_json(local_dir))
    if routing is not None:
        findings.extend(_check_native_cloud_local_ban(routing))
    if routing is not None and lanes_cfg is not None:
        findings.extend(_check_placements_without_legal_agent(routing, lanes_cfg, orca_config=orca_config))
    if limits is not None:
        findings.extend(_check_plane_caps(limits))
    if routing is not None and lanes_cfg is not None:
        findings.extend(_check_live_lanes_banned(routing, lanes_cfg, orca_config=orca_config))
    cap_findings = _check_capacity_source(env=env, config_dir=local_dir)
    if effective_role == "secondary" and routing is None:
        cap_findings = [item for item in cap_findings if item["check"] != "capacity_source_missing"]
    findings.extend(cap_findings)
    findings.extend(_check_local_exec_json(local_dir, capacity_findings=cap_findings))
    findings.extend(_check_orca_remote_config(local_dir, orca_err=orca_err, env=env))
    if lanes_cfg is not None:
        findings.extend(_check_grok_vm_prerequisites(lanes_cfg, config_dir=config_dir, env=env))
    if routing is not None and lanes_cfg is not None:
        findings.extend(_check_paid_config(routing, lanes_cfg, config_dir=local_dir))
        findings.extend(_check_cloud_table(routing, lanes_cfg, config_dir=local_dir, env=env))
    if lanes_cfg is not None:
        findings.extend(_check_agent_commands(lanes_cfg, config_dir=local_dir, env=env))
        if effective_role == "secondary":
            has_live_local = any(
                isinstance(lane, Mapping)
                and lane.get("status") == "live"
                and route._norm_str(lane.get("placement")) == "local"
                for lane in lanes_cfg.get("lanes", ())
            )
            if not has_live_local or not (local_dir / "local-exec.json").exists():
                findings.extend(_check_secondary_host_commands(config_dir=local_dir, env=env))
    elif effective_role == "secondary":
        findings.extend(_check_secondary_host_commands(config_dir=local_dir, env=env))
    if not skip_gateway_exec:
        if check_gateway and routing is not None and lanes_cfg is not None:
            findings.extend(
                _check_gateway_catalog(
                    routing,
                    lanes_cfg,
                    config_dir=config_dir,
                    env=env,
                    gateway_runner=gateway_runner,
                    gateway_timeout=gateway_timeout,
                )
            )
        else:
            findings.extend(
                _check_gateway_catalog_parse(
                    config_dir=config_dir,
                    env=env,
                    gateway_runner=gateway_runner,
                    gateway_timeout=gateway_timeout,
                )
            )
    probe_report: Optional[Dict[str, Any]] = None
    if probe and lanes_cfg is not None:
        probe_findings, probe_report = _check_lane_probes(
            config_dir=config_dir,
            env=env,
            probe_runner=probe_runner,
            probe_timeout=probe_timeout,
            probe_key_paths=probe_key_paths,
        )
        findings.extend(probe_findings)
    elif probe:
        findings.append(
            _finding(
                "lane_probe_skipped",
                "warn",
                "lane probes skipped: lanes.json is absent",
            )
        )
        probe_report = {
            "ok": True,
            "applied": False,
            "skipped": True,
            "reason": "lanes_config_missing",
            "results": [],
        }

    sorted_findings = _sort_findings(findings)
    has_error = any(item["severity"] == "error" for item in sorted_findings)
    result: Dict[str, Any] = {"ok": not has_error, "findings": sorted_findings}
    if effective_role == "secondary":
        result["role"] = "secondary"
        if start_check is not None:
            result["start_check"] = start_check
    if probe_report is not None:
        result["probe"] = probe_report
    return result


def _read_regular(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ConfigFileError("template_missing", path) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ConfigFileError("template_missing", path)
        return os.read(fd, 8 << 20)
    finally:
        os.close(fd)


def _create_private(dest: Path, data: bytes) -> None:
    """Create a new regular file. O_EXCL refuses a file that appears after the preflight."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dest, flags, 0o600)
    except FileExistsError as exc:
        raise ConfigFileError("exists", dest) from exc
    except OSError as exc:
        raise ConfigFileError("config_dir_invalid", dest) from exc
    try:
        os.write(fd, data)
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)


def install_config_templates(
    config_dir: Optional[Union[str, Path]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Copy repo ``config/*.json`` templates. Never overwrite, and never follow a symlink."""
    from .accept import _has_symlink_component

    dest = resolve_config_dir(config_dir=config_dir, env=env)
    if _has_symlink_component(dest):
        raise ConfigFileError("config_dir_invalid", dest)
    src_dir = default_example_dir()
    try:
        names = sorted(e.name for e in os.scandir(src_dir) if e.name.endswith(".json") and e.is_file(follow_symlinks=False))
    except OSError as exc:
        raise ConfigFileError("template_missing", src_dir) from exc
    if not names:
        raise ConfigFileError("template_missing", src_dir)
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigFileError("config_dir_invalid", dest) from exc
    if _has_symlink_component(dest) or not dest.is_dir():
        raise ConfigFileError("config_dir_invalid", dest)
    payloads = []
    for name in names:
        target = dest / name
        try:
            target.lstat()
        except FileNotFoundError:
            payloads.append((target, _read_regular(src_dir / name)))
            continue
        raise ConfigFileError("exists", target)
    for target, data in payloads:
        _create_private(target, data)
    return dest


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="workro doctor")
    parser.add_argument("--config-dir", default=None)
    parser.add_argument("--start-check", action="store_true", default=False)
    parser.add_argument("--gateway", action="store_true", default=False)
    parser.add_argument("--no-gateway-exec", action="store_true", default=None)
    parser.add_argument("--probe", action="store_true", default=False)
    parser.add_argument("--role", choices=VALID_DOCTOR_ROLES, default=None)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.start_check:
        report = start_check_report(config_dir=args.config_dir)
        sys.stdout.write(json.dumps(report, ensure_ascii=False) + "\n")
        return 1 if "reason" in report else 0
    try:
        report = run_doctor(
            config_dir=args.config_dir,
            check_gateway=args.gateway,
            no_gateway_exec=args.no_gateway_exec,
            role=args.role,
            probe=args.probe,
        )
    except (ConfigFileError, OSError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        sys.stdout.write(json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n")
        return 2
    sys.stdout.write(json.dumps(report, ensure_ascii=False) + "\n")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
