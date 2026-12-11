"""Shared route result helpers and constants."""

import re

VALID_FAMILIES = frozenset({"openai", "anthropic", "google", "xai", "cursor"})
_ACCOUNT_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
STANDARD_ACCOUNT_WINDOW_KEYS = frozenset({"5h", "7d", "30d", "cursor_models", "balance"})


def valid_launch_model(value, model):
    if type(value) is not str or type(model) is not str or not model or value in {"auto", "fast", "default", "inherit"} or "fast" in value:
        return False
    if re.fullmatch(r"group/[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", value):
        return True
    return bool(
        re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,63}", value)
        and (value == model or (value.startswith(model + "-")
             and re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", value[len(model) + 1:])))
    )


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
