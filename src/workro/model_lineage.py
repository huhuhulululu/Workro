"""Canonical model-to-family lineage table and lookup (Python 3.9 stdlib only)."""

from __future__ import annotations

from typing import Any, Dict, Optional, Set, Tuple

__all__ = ("PREFIX_TO_FAMILY", "infer_family_from_model")

_FAMILY_ALIASES: Dict[str, str] = {
    "openai": "openai",
    "codex": "openai",
    "anthropic": "anthropic",
    "claude": "anthropic",
    "google": "google",
    "gemini": "google",
    "xai": "xai",
    "grok": "xai",
    "cursor": "cursor",
}

PREFIX_TO_FAMILY: Tuple[Tuple[str, str], ...] = (
    ("anthropic/", "anthropic"),
    ("claude", "anthropic"),
    ("openai/", "openai"),
    ("gpt-", "openai"),
    ("gpt_", "openai"),
    ("o1-", "openai"),
    ("o3-", "openai"),
    ("o4-", "openai"),
    ("codex", "openai"),
    ("google/", "google"),
    ("gemini", "google"),
    ("xai/", "xai"),
    ("x-ai/", "xai"),
    ("grok", "xai"),
    ("cursor/", "cursor"),
    ("cursor-", "cursor"),
    ("composer", "cursor"),
)


def _scan_prefixes(text: str) -> Tuple[bool, Optional[str]]:
    """Return (matched_any, unique_longest_family) for text against PREFIX_TO_FAMILY."""
    best_len = -1
    best_families: Set[str] = set()
    for raw_prefix, raw_family in PREFIX_TO_FAMILY:
        if not isinstance(raw_prefix, str) or not isinstance(raw_family, str):
            continue
        prefix = raw_prefix.strip().lower()
        family = raw_family.strip().lower()
        if not prefix or not family:
            continue
        if text.startswith(prefix):
            plen = len(prefix)
            if plen > best_len:
                best_len = plen
                best_families = {family}
            elif plen == best_len:
                best_families.add(family)
    if best_len < 0:
        return False, None
    if len(best_families) != 1:
        return True, None
    return True, next(iter(best_families))


def infer_family_from_model(model: Any) -> Optional[str]:
    """Infer canonical lowercase model family from a model identifier, or None.

    Rule:
    1. Strip and lowercase; return None for non-strings or blank strings.
    2. Exact match in _FAMILY_ALIASES first.
    3. Longest matching prefix in PREFIX_TO_FAMILY wins; equal-length conflicting tie -> None.
    4. Only when the full string matches nothing, retry the prefix scan on the segment
       after the last '/' (prefix scan only; no alias step).
    """
    if not isinstance(model, str):
        return None
    cleaned = model.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[cleaned]
    matched, family = _scan_prefixes(cleaned)
    if matched:
        return family
    if "/" in cleaned:
        tail = cleaned.rsplit("/", 1)[-1]
        if tail:
            _, tail_family = _scan_prefixes(tail)
            return tail_family
    return None
