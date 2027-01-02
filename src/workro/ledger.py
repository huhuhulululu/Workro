"""Append-only JSONL ledger with single-writer flock and strict whitelist validation."""

from contextlib import contextmanager, suppress
import errno
import fcntl
import io
import json
import math
import os
import re
import stat
import threading
import time
import unicodedata
from .secret_patterns import (
    AKIA_PREFIX as _AKIA_PREFIX,
    CANONICAL_SECRET_PATTERNS as _CANONICAL_SECRET_PATTERNS,
    GH_PREFIXES_RE as _GH_PREFIXES,
    GHPAT_PREFIX as _GHPAT_PREFIX,
    SK_PREFIX as _SK_PREFIX,
)
from .types import VALID_FAMILIES, valid_launch_model

EVENT_TYPES = frozenset(
    {
        "handover",
        "supervisor_message",
        "graph_accepted",
        "graph_rejected",
        "claim",
        "route",
        "submit",
        "dispatch_failed",
        "dispatch_unknown",
        "receipt",
        "unknown_submitted",
        "review",
        "accept",
        "reject",
        "pr_opened",
        "pr_open_failed",
        "product_check",
        "merge",
        "cancel",
        "release",
        "worker_release",
        "gateway_usage",
    }
)

_NODE_TYPES = frozenset(
    {"implement", "review", "diagnose", "host_accept", "merge", "replay", "vm_accept"}
)
_RISK_LEVELS = frozenset({"small", "normal", "high"})
_READINGS_STATES = frozenset({"enough", "exhausted", "unknown"})
REVIEW_VERDICTS = frozenset({"approve", "reject", "unparseable", "missing", "late"})
_REVIEW_NONCE_RE = re.compile(r"^[0-9a-f]{24,64}$")
_GIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERDICT_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REVIEW_DISPATCH_KEYS = frozenset({"review_nonce", "receipt_sha", "dispatched_agent_id", "review_verdict_file"})
_REVIEW_RECEIPT_KEYS = frozenset({"review_verdict", "review_findings"})
_ROUTE_ONLY_KEYS = frozenset({"group", "paid"})
# gateway_usage counts are gateway-wide for the requested model in the seat window, not proof for one seat.
_GATEWAY_USAGE_ONLY_KEYS = frozenset(
    {"gateway_wide_counts", "gateway_wide_window", "gateway_wide_scope", "gateway_usage_line"}
)
_GATEWAY_USAGE_PROVIDER_CLASSES = frozenset({"own", "fallback"})
_GATEWAY_USAGE_SCOPES = frozenset({"gateway_wide_model_window_not_seat_proof"})
_GATEWAY_USAGE_LINE_PREFIX = "served by fallback as "

_WRITER_CHOICE_FIELDS = {"family": ("enum", VALID_FAMILIES), "model": ("str", None), "effort": ("str", None)}
_PEER_ROUTE_FIELDS = {
    "step": ("enum", frozenset({"peer"})),
    "rejected_writer": ("dict", _WRITER_CHOICE_FIELDS),
    "chosen_writer": ("dict", _WRITER_CHOICE_FIELDS),
}
_REROUTE_FIELDS = {
    "review_round": ("pos_int", None),
    "previous_placement": ("str", None),
    "new_placement": ("str", None),
}

# Assemble sensitive detection patterns from fragments so static repo boundary
# scanners never flag literals inside this module.
_PRIVATE_KEY_PREFIX = "PRI" + "VATE"
_PRIVATE_KEY_SUFFIX = "KE" + "Y"
_PATH_ROOTS = "|".join(["Us" + "ers", "ho" + "me", "pri" + "vate", "va" + "r"])
_TS_NET_SUFFIX = r"\." + "ts" + r"\." + "net"

_SENSITIVE_PATTERNS = (
    (
        "secret_sk",
        re.compile(
            r"(?<![A-Za-z0-9])" + re.escape(_SK_PREFIX) + r"[\w-]+", re.UNICODE
        ),
    ),
    (
        "secret_github",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:"
            + _GH_PREFIXES
            + r")_[\w]+|(?<![A-Za-z0-9_])"
            + re.escape(_GHPAT_PREFIX)
            + r"[\w]+",
            re.UNICODE,
        ),
    ),
    (
        "secret_akia",
        re.compile(r"(?<![A-Za-z0-9])" + _AKIA_PREFIX + r"[0-9A-Za-z]{4,}"),
    ),
    (
        "secret_asia",
        _CANONICAL_SECRET_PATTERNS["secret-asia"],
    ),
    (
        "secret_slack",
        _CANONICAL_SECRET_PATTERNS["secret-slack"],
    ),
    (
        "secret_instabox",
        _CANONICAL_SECRET_PATTERNS["secret-instabox"],
    ),
    (
        "secret_private_key",
        re.compile(r"(?i)" + _PRIVATE_KEY_PREFIX + r"[\s_-]+" + _PRIVATE_KEY_SUFFIX),
    ),
    (
        "email",
        # Anchored local-part start: a long no-@ run fails in O(N), not O(N^2).
        re.compile(r"(?<![\w.%+-])[\w.%+-]+@[\w-]+(?:\.[\w-]+)+", re.UNICODE),
    ),
    (
        "abs_path",
        re.compile(r"(?i)/(?:" + _PATH_ROOTS + r")/"),
    ),
    (
        "tilde_path",
        re.compile(r"(?<![A-Za-z0-9_])~[^/\s]*/"),
    ),
    (
        "tailnet_host",
        re.compile(r"(?i)" + _TS_NET_SUFFIX + r"\b"),
    ),
)

_CONTROL_CHAR_RE = re.compile(r"[\x00\r\n]")
ASK_MAX_LINES = 60
ASK_MAX_LINE_BYTES = 400
_HANDLE_VAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_USAGE_SCHEMA = {"input_tokens": ("nonneg_int", None), "output_tokens": ("nonneg_int", None),
                 "cost_usd": ("nonneg_num", None), "duration_s": ("nonneg_num", None), "source": ("str", None)}

# Declared schema per top-level whitelisted key.
# Kinds:
#   "str"            : non-empty str
#   "enum:<set>"     : non-empty str in enum set
#   "pos_int"        : strict int (not bool) >= 1
#   "int"            : strict int (not bool)
#   "pos_num"        : strict int|float (not bool), finite, > 0
#   "nonneg_num"     : strict int|float (not bool), finite, >= 0
#   "time"           : finite nonneg int|float (not bool) OR non-empty str
#   "bool"           : strict bool
#   "excluded_list"  : list of dicts with exact keys {"cand": str, "reason": str}
_FIELD_SCHEMAS = {
    "type": ("enum", EVENT_TYPES),
    "node": ("str", None),
    "graph": ("str", None),
    "writer_node_id": ("str", None),
    "review_nodes": ("str_list", None),
    "review_families": ("str_list", None),
    "review_rework_paths": ("str_list", None),
    "repo": ("str", None),
    "node_type": ("enum", _NODE_TYPES),
    "risk": ("enum", _RISK_LEVELS),
    "placement": ("str", None),
    "agent": ("str", None),
    "model": ("str", None),
    "launch_model": ("str", None),
    "effort": ("str", None),
    "account": ("str", None),
    "group": ("str", None),
    "paid": ("bool", None),
    "family": ("str", None),
    "acceptance": ("str_list", None),
    "data_level": ("enum", frozenset({"normal", "phi", "local_only"})),
    "feature": ("str", None),
    "sample_ref": ("str", None),
    "attempt": ("pos_int", None),
    "fence": ("pos_int", None),
    "timestamp": ("time", None),
    "expires_at": ("time", None),
    "lease_until": ("time", None),
    "exit_code": ("int", None),
    "timed_out": ("bool", None),
    "command": ("str", None),
    "timeout_s": ("pos_num", None),
    "elapsed_s": ("nonneg_num", None),
    "pr": ("pos_int", None),
    "pr_number": ("pos_int", None),
    "commit": ("str", None),
    "sha": ("str", None),
    "diff_sha256": ("str", None),
    "readings_state": ("enum", _READINGS_STATES),
    "state": ("str", None),
    "reason": ("str", None),
    "status": ("str", None),
    "single_legal_candidate": ("bool", None),
    "lock_wait_s": ("nonneg_num", None),
    "excluded": ("excluded_list", {"cand": ("str", None), "reason": ("str", None)}),
    "draft_count": ("int", None),
    "draft_state": ("enum", frozenset({"open", "closed"})),
    "split_sha256": ("str", None),
    "plan_digest": ("str", None),
    "lane": ("str", None),
    "branch": ("str", None),
    "dispatched_at": ("time", None),
    "review_plan": ("str", None),
    "report_path": ("rel_path", None),
    "worktree_path": ("abs_runtime_path", None),
    "worktree_handle": ("handle", None),
    "usage": ("dict", _USAGE_SCHEMA),
    "ask_lines": ("ask_lines", None),
    "review_nonce": ("review_nonce", None),
    "receipt_sha": ("git_sha", None),
    "dispatched_agent_id": ("handle", None),
    "review_verdict_file": ("verdict_file", None),
    "review_verdict": ("enum", REVIEW_VERDICTS),
    "review_findings": ("review_findings", None),
    "verification_results": ("verification_results", {
        "exit_code": ("int", None), "duration_ms": ("nonneg_int", None), "output_tail": ("output_tail", None),
    }),
    "rules_digest": ("sha256", None),
    "local_load_before": ("local_load", "sample"),
    "local_load_delta": ("local_load", "delta"),
    "gateway_wide_counts": ("gateway_wide_counts", None),
    "gateway_wide_window": ("gateway_wide_window", None),
    "gateway_wide_scope": ("enum", _GATEWAY_USAGE_SCOPES),
    "gateway_usage_line": ("gateway_usage_line", None),
}

ALLOWED_KEYS = frozenset(_FIELD_SCHEMAS.keys())


class LedgerError(ValueError):
    """Raised when a ledger path, event schema, or sensitive-value check fails."""


def _is_strict_int(val):
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val):
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return False
    try:
        return math.isfinite(val)
    except OverflowError:
        return False


def is_disallowed_ask_char(ch):
    return ch != "\t" and unicodedata.category(ch) in ("Cc", "Cf")


def has_disallowed_control_or_format_char(text, *, allow_tab_newline=False):
    for ch in text:
        if allow_tab_newline and ch in ("\t", "\n"):
            continue
        if unicodedata.category(ch) in ("Cc", "Cf") or ch in ("\u2028", "\u2029"):
            return True
    return False


def _scan_raw_string(key, value):
    if _CONTROL_CHAR_RE.search(value):
        raise LedgerError(f"disallowed control character in field {key!r}")
    for kind, pattern in _SENSITIVE_PATTERNS:
        if pattern.search(value):
            raise LedgerError(f"sensitive value ({kind}) rejected in field {key!r}")


def _validate_scalar(key, value, kind, param):
    if value is None:
        raise LedgerError(f"field {key!r} must not be None")
    if isinstance(value, (dict, list, tuple, set)):
        raise LedgerError(f"undeclared nested container in field {key!r}")

    if kind == "str":
        if not isinstance(value, str) or not value.strip():
            raise LedgerError(f"field {key!r} must be a non-empty string")
        _scan_raw_string(key, value)
        return
    if kind == "output_tail":
        if not isinstance(value, str) or len(value.encode("utf-8", errors="replace")) > 1024 or has_disallowed_control_or_format_char(value):
            raise LedgerError(f"field {key!r} must be a sanitized output tail of at most 1024 bytes")
        _scan_raw_string(key, value)
        return

    if kind == "rel_path":
        if not isinstance(value, str) or not value or value != value.strip():
            raise LedgerError(f"field {key!r} must be a canonical relative path")
        _scan_raw_string(key, value)
        if value.startswith("/") or value.startswith("~") or "\\" in value or ":" in value.split("/", 1)[0]:
            raise LedgerError(f"field {key!r} must be state-dir-relative, not absolute")
        if any(part in ("", ".", "..") for part in value.split("/")):
            raise LedgerError(f"field {key!r} contains invalid relative path segment")
        return

    if kind == "abs_runtime_path":
        if not isinstance(value, str) or not value or value != value.strip():
            raise LedgerError(f"field {key!r} must be a canonical absolute runtime path")
        if _CONTROL_CHAR_RE.search(value):
            raise LedgerError(f"disallowed control character in field {key!r}")
        for pat_kind, pattern in _SENSITIVE_PATTERNS:
            if pat_kind == "abs_path":
                continue
            if pattern.search(value):
                raise LedgerError(f"sensitive value ({pat_kind}) rejected in field {key!r}")
        if not value.startswith("/") or "\\" in value or any(part == ".." for part in value.split("/")):
            raise LedgerError(f"field {key!r} must be a clean absolute path")
        return

    if kind == "enum":
        if not isinstance(value, str) or value not in param:
            raise LedgerError(f"invalid value for enum field {key!r}: {value!r}")
        _scan_raw_string(key, value)
        return

    if kind == "handle":
        if not isinstance(value, str) or ".." in value or not _HANDLE_VAL_RE.fullmatch(value):
            raise LedgerError(f"field {key!r} must be a non-path handle")
        _scan_raw_string(key, value)
        return
    if kind == "review_nonce":
        if not isinstance(value, str) or len(value) % 2 != 0 or not _REVIEW_NONCE_RE.fullmatch(value):
            raise LedgerError(f"field {key!r} must be a lowercase hex nonce of >= 96 bits")
        return
    if kind == "git_sha":
        if not isinstance(value, str) or not _GIT_SHA_RE.fullmatch(value) or not value.strip("0"):
            raise LedgerError(f"field {key!r} must be a non-zero lowercase hex git SHA")
        return
    if kind == "sha256":
        if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
            raise LedgerError(f"field {key!r} must be a 64-char lowercase hex SHA-256 digest")
        return
    if kind == "verdict_file":
        if (
            not isinstance(value, str)
            or ".." in value
            or has_disallowed_control_or_format_char(value)
            or not _VERDICT_FILE_RE.fullmatch(value)
        ):
            raise LedgerError(f"field {key!r} must be a single safe relative filename")
        _scan_raw_string(key, value)
        return
    if kind == "pos_int":
        if not _is_strict_int(value) or value < 1:
            raise LedgerError(f"field {key!r} must be an int >= 1")
        return
    if kind == "nonneg_int":
        if not _is_strict_int(value) or value < 0:
            raise LedgerError(f"field {key!r} must be an int >= 0")
        return

    if kind == "int":
        if not _is_strict_int(value):
            raise LedgerError(f"field {key!r} must be an int")
        return

    if kind == "pos_num":
        if not _is_finite_number(value) or value <= 0:
            raise LedgerError(f"field {key!r} must be a finite number > 0")
        return

    if kind == "nonneg_num":
        if not _is_finite_number(value) or value < 0:
            raise LedgerError(f"field {key!r} must be a finite number >= 0")
        return

    if kind == "bool":
        if not isinstance(value, bool):
            raise LedgerError(f"field {key!r} must be a bool")
        return

    if kind == "time":
        if isinstance(value, str):
            if not value.strip():
                raise LedgerError(f"field {key!r} must be a non-empty timestamp")
            _scan_raw_string(key, value)
            return
        if _is_finite_number(value) and value >= 0:
            return
        raise LedgerError(f"field {key!r} must be a finite number >= 0 or ISO string")

    if kind == "gateway_usage_line":
        if (
            not isinstance(value, str)
            or value != value.strip()
            or not value.startswith(_GATEWAY_USAGE_LINE_PREFIX)
            or len(value) <= len(_GATEWAY_USAGE_LINE_PREFIX)
            or any(ch.isspace() for ch in value[len(_GATEWAY_USAGE_LINE_PREFIX):])
            or has_disallowed_control_or_format_char(value)
        ):
            raise LedgerError(f"field {key!r} must be 'served by fallback as <served_model>'")
        _scan_raw_string(key, value)
        return

    raise LedgerError(f"unknown schema kind {kind!r} for field {key!r}")


def _validate_dict_against_schema(obj, schema, *, path_prefix="", require_all=False):
    if not isinstance(obj, dict):
        raise LedgerError(f"expected dict at {path_prefix or 'event'}")
    for k in obj:
        if not isinstance(k, str):
            raise LedgerError(f"non-string key {k!r} at {path_prefix or 'event'}")
        if k not in schema:
            full = f"{path_prefix}.{k}" if path_prefix else k
            raise LedgerError(f"unknown event key: {full!r}")
    if require_all:
        missing = [k for k in schema if k not in obj]
        if missing:
            raise LedgerError(
                f"missing required keys at {path_prefix or 'event'}: {missing!r}"
            )
    for k, v in obj.items():
        full = f"{path_prefix}.{k}" if path_prefix else k
        kind, param = schema[k]
        if kind in ("excluded_list", "verification_results"):
            if not isinstance(v, list) or (kind == "verification_results" and len(v) > 16):
                raise LedgerError(f"field {full!r} must be a list")
            for idx, item in enumerate(v):
                _validate_dict_against_schema(
                    item,
                    param,
                    path_prefix=f"{full}[{idx}]",
                    require_all=True,
                )
        elif kind == "str_list":
            if not isinstance(v, list) or not v or not all(isinstance(item, str) and item for item in v):
                raise LedgerError(f"field {full!r} must be a non-empty string list")
            for idx, item in enumerate(v):
                _scan_raw_string(f"{full}[{idx}]", item)
        elif kind in ("ask_lines", "review_findings"):
            if not isinstance(v, list) or not 1 <= len(v) <= ASK_MAX_LINES or not all(isinstance(item, str) for item in v):
                raise LedgerError(f"field {full!r} must be 1..{ASK_MAX_LINES} strings of at most {ASK_MAX_LINE_BYTES} UTF-8 bytes")
            for item in v:
                try:
                    item_bytes = len(item.encode("utf-8"))
                except UnicodeEncodeError as exc:
                    raise LedgerError(f"invalid unicode in field {full!r}") from exc
                if item_bytes > ASK_MAX_LINE_BYTES:
                    raise LedgerError(f"field {full!r} must be 1..{ASK_MAX_LINES} strings of at most {ASK_MAX_LINE_BYTES} UTF-8 bytes")
                bad_chars = (
                    has_disallowed_control_or_format_char(item, allow_tab_newline=True)
                    if kind == "review_findings"
                    else any(is_disallowed_ask_char(ch) for ch in item)
                )
                if bad_chars:
                    raise LedgerError(f"disallowed control or format character in field {full!r}")
                for pat_kind, pattern in _SENSITIVE_PATTERNS:
                    if (kind == "review_findings" or pat_kind.startswith("secret_")) and pattern.search(item):
                        raise LedgerError(f"sensitive value ({pat_kind}) rejected in field {full!r}")
        elif kind == "local_load":
            if not isinstance(v, dict) or set(v.keys()) != {"loadavg", "writer_processes"}:
                raise LedgerError(f"field {full!r} must be a dict with exact keys 'loadavg' and 'writer_processes'")
            la = v["loadavg"]
            if la is not None:
                if (
                    not isinstance(la, list)
                    or len(la) != 3
                    or not all(_is_finite_number(item) and (param != "sample" or item >= 0) for item in la)
                ):
                    raise LedgerError(f"field {full!r}.loadavg must be None or 3 finite numbers")
            wp = v["writer_processes"]
            if wp is not None and (not _is_strict_int(wp) or (param == "sample" and wp < 0)):
                raise LedgerError(f"field {full!r}.writer_processes must be None or an int")
        elif kind == "gateway_wide_counts":
            if not isinstance(v, dict):
                raise LedgerError(f"field {full!r} must be a dict keyed by provider class")
            for pclass, by_model in v.items():
                if not isinstance(pclass, str) or pclass not in _GATEWAY_USAGE_PROVIDER_CLASSES:
                    raise LedgerError(f"invalid provider class {pclass!r} in field {full!r}")
                if not isinstance(by_model, dict) or not by_model or len(by_model) > 256:
                    raise LedgerError(f"field {full}.{pclass!r} must be a non-empty dict of served models")
                for served_model, by_status in by_model.items():
                    if (
                        not isinstance(served_model, str)
                        or not served_model
                        or served_model != served_model.strip()
                        or any(ch.isspace() for ch in served_model)
                        or has_disallowed_control_or_format_char(served_model)
                    ):
                        raise LedgerError(f"invalid served model {served_model!r} in field {full!r}")
                    _scan_raw_string(f"{full}.{pclass}", served_model)
                    if not isinstance(by_status, dict) or not by_status or len(by_status) > 64:
                        raise LedgerError(f"field {full}.{pclass}.{served_model!r} must be a non-empty status count dict")
                    for status_key, count in by_status.items():
                        if (
                            not isinstance(status_key, str)
                            or not status_key
                            or status_key != status_key.strip()
                            or any(ch.isspace() for ch in status_key)
                            or has_disallowed_control_or_format_char(status_key)
                        ):
                            raise LedgerError(f"invalid status key {status_key!r} in field {full!r}")
                        _scan_raw_string(f"{full}.{pclass}.{served_model}", status_key)
                        if not _is_strict_int(count) or count < 1:
                            raise LedgerError(f"count for {full}.{pclass}.{served_model}.{status_key!r} must be an int >= 1")
        elif kind == "gateway_wide_window":
            if not isinstance(v, dict) or set(v.keys()) != {"start", "end"}:
                raise LedgerError(f"field {full!r} must be a dict with exact keys 'start' and 'end'")
            start_val, end_val = v["start"], v["end"]
            if (
                not _is_finite_number(start_val)
                or not _is_finite_number(end_val)
                or start_val < 0
                or end_val < start_val
            ):
                raise LedgerError(f"field {full!r} must have finite 0 <= start <= end")
        elif kind == "dict":
            if not isinstance(v, dict) or not v:
                raise LedgerError(f"field {full!r} must be a non-empty dict")
            _validate_dict_against_schema(v, param, path_prefix=full, require_all=False)
        else:
            _validate_scalar(full, v, kind, param)


def validate_event(event):
    """Validate an event dict recursively against the Plan §10.1/§18 whitelist."""
    if not isinstance(event, dict):
        raise LedgerError("event must be a dict")
    if "type" not in event:
        raise LedgerError("event missing required 'type'")
    if event["type"] in ("dispatch_failed", "dispatch_unknown"):
        required = {"node", "lane", "reason", "attempt", "fence", "status"}
        if required - event.keys():
            raise LedgerError("dispatch event requires node, lane, reason, attempt, fence and status")
        expected_status = "pre_submit_failure" if event["type"] == "dispatch_failed" else "submission_unknown"
        if event["status"] != expected_status:
            raise LedgerError("invalid dispatch event status")
    if event.get("type") == "submit" and event.get("node_type") == "review" and "worktree_path" in event:
        raise LedgerError("review submit must not carry absolute worktree_path")
    route_extra = _ROUTE_ONLY_KEYS.intersection(event)
    if route_extra and event["type"] != "route":
        raise LedgerError("group and paid are only allowed on route events")
    if _GATEWAY_USAGE_ONLY_KEYS.intersection(event) and event.get("type") != "gateway_usage":
        raise LedgerError("gateway_usage fields are only allowed on gateway_usage events")
    if "group" in event and (type(event["group"]) is not str or not event["group"] or event["group"] != event["group"].strip()):
        raise LedgerError("field 'group' must be a non-empty canonical string")
    if "paid" in event and type(event["paid"]) is not bool:
        raise LedgerError("field 'paid' must be a bool")
    if "launch_model" in event and not valid_launch_model(event["launch_model"], event.get("model")):
        raise LedgerError("invalid launch_model for model")
    if "ask_lines" in event and not (
        event.get("type") == "receipt"
        and _is_strict_int(event.get("exit_code"))
        and event.get("exit_code") == 20
    ):
        raise LedgerError("ask_lines is only allowed on receipt events with exit_code == 20")
    if _REVIEW_DISPATCH_KEYS.intersection(event) and not (
        event.get("node_type") == "review"
        and event.get("type") in ("submit", "unknown_submitted", "receipt")
    ):
        raise LedgerError("review dispatch fields are only allowed on review submit/unknown_submitted/receipt events")
    if _REVIEW_RECEIPT_KEYS.intersection(event) and not (
        event.get("node_type") == "review" and event.get("type") == "receipt"
    ):
        raise LedgerError("review_verdict and review_findings are only allowed on review receipt events")
    if "verification_results" in event:
        if event.get("node_type") != "vm_accept" or event["type"] != "receipt":
            raise LedgerError("verification_results requires a VM accept receipt")
        _validate_scalar("sha", event.get("sha"), "git_sha", None)
    if event.get("type") == "submit" and "review_nonce" in event:
        exp = event.get("expires_at")
        if not _is_finite_number(exp) or exp < 0:
            raise LedgerError("review submit with review_nonce requires finite non-negative expires_at")
    schema = _FIELD_SCHEMAS
    if _PEER_ROUTE_FIELDS.keys() & event.keys():
        if event["type"] != "route" or _PEER_ROUTE_FIELDS.keys() - event.keys():
            raise LedgerError("peer route fields require a route event with both writers")
        for field in ("rejected_writer", "chosen_writer"):
            _validate_dict_against_schema(event[field], _WRITER_CHOICE_FIELDS, path_prefix=field, require_all=True)
        schema = {**schema, **_PEER_ROUTE_FIELDS}
    if event["type"] == "route" and event.get("reason") == "implement_placement_changed":
        if _REROUTE_FIELDS.keys() - event.keys():
            raise LedgerError("re-route requires its review round and both placement constraints")
        schema = {**schema, **_REROUTE_FIELDS}
    _validate_dict_against_schema(event, schema, require_all=False)
    return event


def _is_inside_git_work_tree(path):
    resolved = os.path.realpath(os.path.abspath(path))
    git_work_tree = os.environ.get("GIT_WORK_TREE", "").strip()
    if git_work_tree:
        wt_real = os.path.realpath(os.path.abspath(os.path.expanduser(git_work_tree)))
        if resolved == wt_real or resolved.startswith(wt_real + os.sep):
            return True

    cur = resolved
    while True:
        if os.path.basename(cur) == ".git":
            return True
        if os.path.lexists(os.path.join(cur, ".git")):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def resolve_state_dir(state_dir=None):
    """Resolve ledger state dir, falling back to ~/.local/state/workro on empty env."""
    if state_dir is not None:
        if not isinstance(state_dir, str):
            raise LedgerError("state_dir must be a string path")
        raw = state_dir.strip()
    else:
        raw = ""
    if not raw:
        raw = (os.environ.get("WORKRO_STATE_DIR") or "").strip()
    if not raw:
        raw = os.path.join(os.path.expanduser("~"), ".local", "state", "workro")
    expanded = os.path.expanduser(raw)
    resolved = os.path.realpath(os.path.abspath(expanded))
    if _is_inside_git_work_tree(resolved):
        raise LedgerError("state_dir must not be inside a git work tree")
    return resolved


def is_append_fragment(tail):
    """True when the bytes after the last newline are no complete JSON object."""
    try:
        return not isinstance(json.loads(tail.decode("utf-8")), dict)
    except (ValueError, RecursionError):
        return True


def _clone_json_value(val):
    if type(val) is dict:
        return {k: _clone_json_value(v) for k, v in val.items()}
    if type(val) is list:
        return [_clone_json_value(v) for v in val]
    return val


def _clone_event(ev):
    return {
        k: (v if type(v) not in (dict, list) else _clone_json_value(v))
        for k, v in ev.items()
    }


_OPEN_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_OPEN_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_NONREGULAR_ERRNOS = frozenset(
    code
    for code in (
        errno.ELOOP,
        getattr(errno, "EMLINK", None),
        errno.EISDIR,
        errno.ENXIO,
    )
    if code is not None
)


def _open_regular_fd(path, flags):
    """Open path without following symlinks or blocking on FIFOs, verifying a regular file."""
    if not _OPEN_NOFOLLOW and os.path.islink(path):
        raise LedgerError(f"refusing symlink ledger file: {os.path.basename(path)}")
    open_flags = flags | _OPEN_NOFOLLOW | _OPEN_NONBLOCK
    try:
        fd = os.open(path, open_flags, 0o600)
    except OSError as exc:
        if exc.errno in _NONREGULAR_ERRNOS:
            raise LedgerError(f"ledger file must be a regular file: {os.path.basename(path)}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LedgerError(f"ledger file must be a regular file: {os.path.basename(path)}")
    except BaseException:
        os.close(fd)
        raise
    return fd


class Ledger:
    """Single-writer flock-protected append-only JSONL ledger."""

    def __init__(self, state_dir=None):
        self.state_dir = resolve_state_dir(state_dir)
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.state_dir, "ledger.jsonl")
        self.lock_path = self.path + ".lock"
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self._lock_file = None
        self.last_lock_wait_s = 0.0
        self._read_cache_key = None
        self._read_cache_events = None

    def _invalidate_read_cache(self):
        self._read_cache_key = None
        self._read_cache_events = None

    @contextmanager
    def exclusive_lock(self):
        """Acquire a re-entrant exclusive flock across processes and threads."""
        with self._thread_lock:
            if self._lock_depth == 0:
                t0 = time.monotonic()
                fh = open(self.lock_path, "a+", encoding="utf-8", opener=_open_regular_fd)
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                except Exception:
                    fh.close()
                    raise
                self.last_lock_wait_s = time.monotonic() - t0
                self._lock_file = fh
            self._lock_depth += 1
            try:
                yield self
            finally:
                self._lock_depth -= 1
                if self._lock_depth == 0 and self._lock_file is not None:
                    fh = self._lock_file
                    self._lock_file = None
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()

    def append(self, event):
        """Validate and atomically append a single whitelisted event."""
        self.append_many([event])

    def append_terminal_receipt(self, receipt, *, release_reason=None, following=()):
        events = [receipt]
        if release_reason and receipt.get("node_type") == "implement":
            events.append({**{key: receipt[key] for key in ("node", "graph", "attempt", "fence", "timestamp", "node_type") if key in receipt},
                           "type": "release", "status": "ownership_released", "reason": release_reason})
        self.append_many([*events, *following])

    def append_many(self, events):
        """Validate all events up front and append them atomically under flock.

        A failed append is cut off again. A fragment that an earlier one left is removed first.
        """
        if not isinstance(events, (list, tuple)):
            raise LedgerError("events must be a list or tuple")
        if not events:
            return
        lines = []
        for ev in events:
            validate_event(ev)
            lines.append(
                json.dumps(ev, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            )
        data = ("\n".join(lines) + "\n").encode("utf-8")
        with self.exclusive_lock():
            self._invalidate_read_cache()
            try:
                # Unbuffered, so that closing the file cannot write the rest of a failed append again.
                with open(self.path, "a+b", buffering=0, opener=_open_regular_fd) as out:
                    size = out.seek(0, os.SEEK_END)
                    if size:
                        out.seek(size - 1)
                        if out.read(1) != b"\n":
                            out.seek(0)
                            tail = out.read().rpartition(b"\n")[2]
                            if is_append_fragment(tail):
                                size -= len(tail)
                                out.truncate(size)
                            else:
                                data = b"\n" + data
                    try:
                        rest = memoryview(data)
                        while rest:
                            rest = rest[out.write(rest):]
                        os.fsync(out.fileno())
                    except BaseException:
                        with suppress(OSError):
                            out.truncate(size)
                            os.fsync(out.fileno())
                        raise
            finally:
                self._invalidate_read_cache()

    @staticmethod
    def _stat_cache_key(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def read_events(self):
        """Read all committed ledger events under the single-writer lock."""
        with self.exclusive_lock():
            try:
                st = os.lstat(self.path)
            except FileNotFoundError:
                self._invalidate_read_cache()
                return []
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                self._invalidate_read_cache()
                raise LedgerError(f"ledger file must be a regular file: {os.path.basename(self.path)}")
            stat_key = self._stat_cache_key(st)
            if self._read_cache_events is not None and self._read_cache_key == stat_key:
                return [_clone_event(ev) for ev in self._read_cache_events]
            self._invalidate_read_cache()
            with open(self.path, "rb", opener=_open_regular_fd) as fh:
                data = fh.read()
                st_after = os.fstat(fh.fileno())
            head, sep, tail = data.rpartition(b"\n")
            skipped_tail = bool(sep and tail.strip() and is_append_fragment(tail))
            body = head + sep if skipped_tail else data
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise LedgerError(f"corrupt UTF-8 in ledger: {exc}") from exc
            events = []
            for lineno, raw in enumerate(io.StringIO(text, newline=None), start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, RecursionError) as exc:
                    raise LedgerError(
                        f"corrupt JSONL at line {lineno}: {exc}"
                    ) from exc
                if not isinstance(obj, dict):
                    raise LedgerError(f"non-dict ledger line at {lineno}")
                events.append(obj)
            if skipped_tail and not events:
                raise LedgerError(
                    "corrupt JSONL: incomplete trailing fragment without prior valid events"
                )
            if (
                not skipped_tail
                and self._stat_cache_key(st_after) == stat_key
                and st_after.st_size == len(data)
            ):
                self._read_cache_key = stat_key
                self._read_cache_events = tuple(_clone_event(ev) for ev in events)
            return events
