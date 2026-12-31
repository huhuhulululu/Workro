"""Resource readings snapshot for Workro routing (Python 3.9 stdlib only).

Produces the shared Readings snapshot JSON dict:
  - accounts: capacity-script summary when `WORKRO_CAPACITY_SCRIPT`, `local-exec.json` `entries.capacity_script`, or `capacity_script` is set; otherwise quota rows from `gateway_snapshot.fetch_snapshot`
  - key_allow: account gateway key->account/model allow list (unknown/null when unread)
  - local: Orca local active workers + external exec process count
  - remote_load: 1-minute load average of the shared remote host (cached briefly), present when
    local-exec.json has a remote dispatch entry; a failed read is recorded as missing with a reason
"""

from __future__ import annotations

from . import secret_patterns, sys_io
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .readings_parse import (  # noqa: F401
    DEFAULT_FRESHNESS_S,
    DEFAULT_MAX_ACTIVE_WORKERS,
    DEFAULT_MAX_EXTERNAL_PROCS,
    DEFAULT_PLACEMENT_EXEC_HOST,
    DEFAULT_REMOTE_LOAD_MAX,
    KNOWN_AGY_GROUP_WINDOWS,
    LANE_META,
    LOCAL_LOAD_LIMIT_KEY,
    MAX_FUTURE_SKEW_S,
    ORCA_OAUTH_ACCOUNT_SOURCE,
    PLACEMENT_EXEC_HOST_KEY,
    REMOTE_LOAD_HOST,
    REMOTE_LOAD_LIMIT_KEY,
    SUBSCRIPTION_LANES,
    SUPPORTED_LANES,
    SUPPORTED_LANE_SET,
    VALID_REQUIRED_WINDOWS,
    _AGY_BREAKDOWN_ITEM_RE,
    _AGY_BREAKDOWN_STATE,
    _AGY_REPORT_RE,
    _AGY_WIN_RE,
    _BALANCE_RE,
    _CLAUDE_PROBE_USED_RE,
    _CLAUDE_PROBE_WEEK_ALL_HEAD_RE,
    _CURSOR_MODELS_RE,
    _CURSOR_TOTAL_ZERO_RE,
    _EXTRA_SEGMENT_WINDOWS,
    _FULL_ISO_RE,
    _GATEWAY_WINDOW_KEYS,
    _HEADER_THRESHOLD_RE,
    _HEADER_TS_RE,
    _KEPT_WINDOW_KEYS,
    _LANE_SPEC_KEYS,
    _ORCA_OAUTH_EXCLUDED_IDS,
    _PROVIDER_SPEC_KEYS,
    _REMOTE_LOAD_WRAPPER_KEYS,
    _ROW_TAIL_RE,
    _SECRET_RE,
    _SEGMENT_VALUE,
    _SHORT_RESET_RE,
    _STATUS_UNAVAILABLE,
    _WIN_5H_RE,
    _WIN_5H_SEG_RE,
    _WIN_7D_LABEL,
    _WIN_7D_RE,
    _WIN_7D_SEG_RE,
    _WIN_WEEKLY_SUBBUCKET_RE,
    _WINDOW_SEG_PATTERNS,
    _ZERO_KEY_WINDOWS,
    _accounts_from_gateway_snapshot,
    _agy_group_state,
    _agy_parts,
    _agy_required_windows_present,
    _agy_window_ok,
    _apply_paid_balance_window,
    _as_dict,
    _attach_required_windows,
    _availability_reason,
    _balance_window_value,
    _build_key_allow,
    _build_orca_oauth_row,
    _capacity_lane_row,
    _channel_meta_row,
    _claude_gateway_account,
    _claude_gateway_probe_meta,
    _clean_limit_text,
    _configured_window_ok,
    _default_limits_path,
    _default_readings_map_path,
    _extra_credits_zero_exhausts,
    _extract_capacity_generated_at,
    _extract_limit_number,
    _finite_negative,
    _finite_nonneg,
    _finite_remote_load_number,
    _force_unknown,
    _gateway_claude_row,
    _gateway_key,
    _gateway_number,
    _gateway_source_ok,
    _has_positive_primary_credit,
    _has_unparsable_window_segment,
    _has_zero_key_window,
    _infer_agy_family,
    _is_finite_num,
    _is_fresh_at,
    _iso_utc,
    _key_allow_row,
    _known_family,
    _lane_map_entry,
    _load_limit_value,
    _lookup_lane_required_windows,
    _make_account,
    _mark_capacity_availability,
    _merge_probed_accounts,
    _merge_segment_windows,
    _min_over,
    _min_pct,
    _negative_exhausts,
    _norm_agy_win_name,
    _normalize_account_handle,
    _normalize_key_allow_why,
    _note_agy_pct,
    _note_min,
    _note_read,
    _now_utc,
    _orca_oauth_probe_meta,
    _paid_allowed,
    _parse_agy_named_window_pct,
    _parse_agy_row,
    _parse_balance_value,
    _parse_capacity_summary_with_meta,
    _parse_claude_usage_probe,
    _parse_cursor_models_pct,
    _parse_epoch_ms,
    _parse_iso,
    _parse_lane_required_windows,
    _parse_local_workers,
    _parse_orca_oauth_accounts,
    _parse_orca_oauth_window,
    _parse_pct_number,
    _parse_reset_at,
    _parse_standard_windows,
    _pct_token,
    _probe_supplied_required_windows,
    _provider_map_entry,
    _provider_required_window_sets,
    _remember_group,
    _req_window_present,
    _required_windows_satisfied,
    _resolve_channel_meta,
    _sanitize_handle,
    _sensitive_string_reason,
    _std_window_key,
    _stripped,
    _summary_7d_missing_or_unknown,
    _take_map_entries,
    _try_utc,
    _validate_load_limits,
    _validate_model_families,
    _validate_required_windows,
    _window_reading,
    _window_tuple,
    load_limits,
    load_readings_map,
    parse_capacity_summary,
    parse_limits,
    parse_loadavg,
    parse_local_load_limits,
    parse_placement_exec_hosts,
    parse_remote_load_limits,
    restrict_lane_accounts,
    subscription_provider_window_sets,
    subscription_required_windows,
)
from .readings_proc import (  # noqa: F401
    DEFAULT_CAPACITY_TIMEOUT_S,
    DEFAULT_CLAUDE_USAGE_MAX_OUTPUT_BYTES,
    DEFAULT_CLAUDE_USAGE_TIMEOUT_S,
    DEFAULT_ORCA_TIMEOUT_S,
    DEFAULT_PS_TIMEOUT_S,
    MAX_CLAUDE_USAGE_TIMEOUT_S,
    MAX_ORCA_PAGES,
    REMOTE_LOAD_CACHE_FILE,
    REMOTE_LOAD_CACHE_S,
    REMOTE_LOAD_TIMEOUT_S,
    RunCmdFn,
    _CLAUDE_PROBE_ENV_KEYS,
    _CLI_TASK_FLAGS,
    _CLI_VALUE_FLAGS,
    _DIRECT_TARGETS,
    _GLOBAL_TASK_MARKER_PREFIXES,
    _GLOBAL_TASK_MARKER_TOKENS,
    _INTERP_SKIP,
    _JS_INTERPS,
    _PERSISTENT_ACP_SUBCMDS,
    _PY_INTERPS,
    _REMOTE_LOAD_COMMAND,
    _SHELL_INTERPS,
    _TERMINAL_WORKER_STATES,
    _advance_option,
    _claude_probe_env,
    _collect_accounts,
    _collect_active_workers,
    _collect_external_procs,
    _collect_local,
    _default_capacity_script,
    _default_run_cmd,
    _direct_rest,
    _env_capacity_script,
    _first_positional_subcmd,
    _has_task_marker_before_dash,
    _interp_kind,
    _invoke_text,
    _is_external_exec_proc,
    _load_claude_usage_argv,
    _load_config_argv,
    _load_config_capacity_script,
    _load_orca_oauth_accounts_argv,
    _local_worker_kind,
    _match_exec_and_args,
    _option_before_positional,
    _probe_claude_usage_7d,
    _probe_orca_oauth_accounts,
    _ps_fields,
    _read_remote_load_cache,
    _remote_load_cache_key,
    _remote_load_cache_path,
    _remote_load_host_alias,
    _remote_load_missing,
    _resolve_capacity_script,
    _resolve_capacity_source,
    _rest_tokens_for_comm,
    _skip_interp_flags,
    _unwrap_interpreter,
    _valid_remote_load_reading,
    _validate_capacity_script,
    _validate_script_file,
    _write_remote_load_cache,
    count_external_procs_from_ps,
    remote_load_reading,
)
from .types import VALID_FAMILIES, strict_reading_token  # noqa: F401
import json
import os
import subprocess  # noqa: F401
from datetime import datetime, timezone  # noqa: F401
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


def _blocked_snapshot(now_dt: datetime, reason: str) -> Dict[str, Any]:
    return {
        "taken_at": _iso_utc(now_dt), "accounts": [], "key_allow": [],
        "local": {"active_workers": None, "orphans_excluded": None, "external_procs": None, "state": "unknown"},
        "reason": reason,
    }


def _derive_capacity_config_dir(
    eff_config_dir: Optional[Any],
    limits_path: Optional[Path],
    readings_map_path: Optional[Path],
) -> Optional[Any]:
    if eff_config_dir is not None:
        return eff_config_dir
    env_cfg = os.environ.get("WORKRO_CONFIG_DIR")
    if isinstance(env_cfg, str) and env_cfg.strip():
        return None
    parents: List[Path] = []
    for raw_path in (limits_path, readings_map_path):
        if raw_path is None:
            continue
        parent = Path(raw_path).expanduser().absolute().parent
        if parent not in parents:
            parents.append(parent)
    return parents[0] if len(parents) == 1 else None


def snapshot(
    now: Optional[datetime] = None, limits_path: Optional[Path] = None, freshness_s: Optional[int] = None,
    capacity_script: Optional[str] = None, orca_cmd: Optional[str] = None,
    key_allow_provider: Optional[Callable[[Sequence[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    run_cmd: Optional[RunCmdFn] = None, readings_map_path: Optional[Path] = None, *,
    parsed_limits: Optional[Dict[str, Any]] = None, include_accounts: bool = True,
    config_dir: Any = None,
    gateway_runner: Optional[Callable[..., Any]] = None,
    claude_usage_runner: Optional[Callable[..., Any]] = None,
    orca_oauth_runner: Optional[Callable[..., Any]] = None,
    include_remote_load: Optional[bool] = None,
    remote_load_reader: Optional[Callable[[], Tuple[int, str]]] = None,
    remote_load_cache_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Collect readings, using config_dir for the remote load host and default cache root.

    A snapshot without a config directory or an injected remote load reader omits remote load.
    """
    now_dt = _now_utc(now)
    eff_config_dir = config_dir.strip() or None if isinstance(config_dir, str) else config_dir
    eff_limits_path = limits_path
    eff_readings_map_path = readings_map_path
    if eff_config_dir is not None:
        resolved_cfg_dir = resolve_config_dir(config_dir=eff_config_dir)
        if eff_limits_path is None:
            eff_limits_path = resolved_cfg_dir / "limits.json"
        if eff_readings_map_path is None:
            eff_readings_map_path = resolved_cfg_dir / "readings-map.json"
    limits = load_limits(eff_limits_path) if parsed_limits is None else parsed_limits
    if not limits["valid"]:
        return _blocked_snapshot(now_dt, limits["reason"])
    eff_freshness = limits["freshness_s"] if freshness_s is None else int(freshness_s)
    limits_valid = eff_freshness > 0
    readings_map = load_readings_map(eff_readings_map_path)
    if not readings_map["valid"]:
        return _blocked_snapshot(now_dt, readings_map["reason"])
    runner = run_cmd or _default_run_cmd
    accounts: List[Dict[str, Any]] = []
    cap_fresh, taken_dt, key_allow = False, now_dt, []
    if include_accounts:
        resolved_script, cap_err, source_kind = _resolve_capacity_source(capacity_script, config_dir=eff_config_dir)
        if cap_err is not None or (source_kind == "script" and resolved_script is None):
            return _blocked_snapshot(now_dt, cap_err or "capacity_source_missing")
        fresh_s = eff_freshness if limits_valid else 0
        if source_kind == "gateway":
            from . import gateway_snapshot
            probe_fn = (
                (lambda: _probe_claude_usage_7d(config_dir=eff_config_dir, runner=claude_usage_runner))
                if limits_valid and _load_claude_usage_argv(config_dir=eff_config_dir) is not None
                else None
            )
            claude_acct = _claude_gateway_account(config_dir=eff_config_dir) if probe_fn is not None else None
            accounts, generated_at, cap_fresh = _accounts_from_gateway_snapshot(
                gateway_snapshot.fetch_snapshot(
                    config_dir=eff_config_dir, now=now_dt, runner=gateway_runner, quota_only=True,
                ),
                readings_map, now_dt, fresh_s,
                claude_7d_probe=probe_fn,
                claude_account=claude_acct,
                config_dir=eff_config_dir,
                orca_oauth_runner=orca_oauth_runner,
            )
        else:
            capacity_config_dir = _derive_capacity_config_dir(eff_config_dir, limits_path, readings_map_path)
            accounts, generated_at, cap_fresh = _collect_accounts(
                runner, now_dt=now_dt, freshness_s=fresh_s,
                capacity_script=resolved_script, readings_map=readings_map,
                claude_usage_runner=claude_usage_runner,
                config_dir=capacity_config_dir,
                orca_oauth_runner=orca_oauth_runner,
            )
        if not limits_valid:
            cap_fresh = False
            _force_unknown(accounts)
        taken_dt = generated_at if generated_at is not None and generated_at <= now_dt else now_dt
        try:
            key_allow = _build_key_allow(
                accounts, is_fresh=cap_fresh, key_allow_provider=key_allow_provider if limits_valid else None,
            )
        except ConfigFileError as exc:
            return _blocked_snapshot(now_dt, str(exc))
    local = _collect_local(
        runner, max_active_workers=limits["max_active_workers"], max_external_procs=limits["max_external_procs"],
        orca_cmd=orca_cmd, limits_valid=limits_valid,
    )
    result = {
        "taken_at": _iso_utc(taken_dt), "capacity_fresh": cap_fresh,
        "accounts": accounts, "key_allow": key_allow, "local": local,
    }
    read_remote_load = include_accounts if include_remote_load is None else include_remote_load
    if read_remote_load and (eff_config_dir is not None or remote_load_reader is not None):
        remote_load = remote_load_reading(
            now_dt, run_cmd=runner, reader=remote_load_reader, config_dir=eff_config_dir,
            cache_path=remote_load_cache_path, cache_s=eff_freshness,
        )
        if remote_load is not None:
            result["remote_load"] = remote_load
    return result


def main() -> int:
    result = snapshot(config_dir=resolve_config_dir())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if "reason" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
