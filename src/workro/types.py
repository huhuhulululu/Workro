"""Shared route result helpers and constants."""

import re

VALID_FAMILIES = frozenset({"openai", "anthropic", "google", "xai", "cursor", "deepseek"})
_ACCOUNT_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
STANDARD_ACCOUNT_WINDOW_KEYS = frozenset({"5h", "7d", "30d", "cursor_models", "balance"})


_FORBIDDEN_LAUNCH_TOKENS = frozenset({"auto", "fast", "default", "inherit"})
_FORBIDDEN_QUALIFIED_SEGMENTS = _FORBIDDEN_LAUNCH_TOKENS | frozenset({"group"})
_QUALIFIED_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_GROUP_LAUNCH_RE = re.compile(r"group/[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_BARE_LAUNCH_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,63}")
_LAUNCH_SUFFIX_RE = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")


def _valid_bare_launch_model(value, model):
    return bool(
        value not in _FORBIDDEN_LAUNCH_TOKENS
        and "fast" not in value
        and _BARE_LAUNCH_RE.fullmatch(value)
        and (value == model or (value.startswith(model + "-")
             and _LAUNCH_SUFFIX_RE.fullmatch(value[len(model) + 1:])))
    )


def parse_qualified_launch_model(value):
    if type(value) is not str or "/" not in value:
        return None
    parts = value.split("/")
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def is_group_launch_model(value):
    return bool(
        type(value) is str
        and value not in _FORBIDDEN_LAUNCH_TOKENS
        and "fast" not in value
        and _GROUP_LAUNCH_RE.fullmatch(value)
    )


def group_launch_model_matches(value, trusted_group):
    return (
        is_group_launch_model(value)
        and is_group_launch_model(trusted_group)
        and value == trusted_group
    )


def valid_launch_model(value, model, *, allowed_groups=None):
    if type(value) is not str or type(model) is not str or not model or value in _FORBIDDEN_LAUNCH_TOKENS or "fast" in value:
        return False
    if _GROUP_LAUNCH_RE.fullmatch(value):
        if allowed_groups is not None:
            if isinstance(allowed_groups, (str, bytes)):
                return False
            return value in allowed_groups
        return True
    if "/" in value:
        if model in _FORBIDDEN_LAUNCH_TOKENS:
            return False
        parts = parse_qualified_launch_model(value)
        if parts is None:
            return False
        prefix, provider, launch = parts
        if (
            prefix in _FORBIDDEN_QUALIFIED_SEGMENTS
            or provider in _FORBIDDEN_QUALIFIED_SEGMENTS
            or launch in _FORBIDDEN_QUALIFIED_SEGMENTS
            or not _QUALIFIED_SEGMENT_RE.fullmatch(prefix)
            or not _QUALIFIED_SEGMENT_RE.fullmatch(provider)
        ):
            return False
        return _valid_bare_launch_model(launch, model)
    return _valid_bare_launch_model(value, model)


def strict_reading_token(value):
    return (
        type(value) is str
        and value == value.strip()
        and bool(_ACCOUNT_TOKEN_RE.fullmatch(value))
    )


def blocked(reason, excluded=None, readings_at=None, task_id=None):
    return {
        "task_id": task_id,
        "placement": None,
        "agent": None,
        "family": None,
        "model": None,
        "effort": None,
        "account": None,
        "lane_id": None,
        "entry": None,
        "submit_point": None,
        "reject_codes": [],
        "excluded": list(excluded) if excluded else [],
        "readings_at": readings_at,
        "decided_by": None,
        "single_legal_candidate": False,
        "reason": reason,
    }
