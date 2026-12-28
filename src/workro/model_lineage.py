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
    "deepseek": "deepseek",
}

_VENDOR_PATH_SEGMENTS: frozenset[str] = frozenset(
    {"anthropic", "openai", "google", "xai", "x-ai", "deepseek"},
)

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
    ("deepseek/", "deepseek"),
    ("deepseek-", "deepseek"),
    ("deepseek_", "deepseek"),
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


def _vendor_family_for_segment(segment: str) -> Optional[str]:
    key = segment.strip().lower()
    if not key:
        return None
    if key == "x-ai":
        return "xai"
    if key in _VENDOR_PATH_SEGMENTS:
        return _FAMILY_ALIASES.get(key)
    return None


def _vendor_prefix_conflicts_with(path: str, model_family: str) -> bool:
    parts = path.split("/")
    if len(parts) < 2:
        return False
    for segment in parts[:-1]:
        vendor_family = _vendor_family_for_segment(segment)
        if vendor_family is not None and vendor_family != model_family:
            return True
    return False


def infer_family_from_model(model: Any) -> Optional[str]:
    """Infer canonical lowercase model family from a model identifier, or None.

    Rule:
    1. Strip and lowercase; return None for non-strings or blank strings.
    2. Exact match in _FAMILY_ALIASES first.
    3. Longest matching prefix in PREFIX_TO_FAMILY wins; equal-length conflicting tie -> None.
    4. When the string contains '/', and the last segment names a known model, that segment
       decides the family (routing segments before it are ignored unless a vendor segment
       names a different family). Equal-length prefix tie on the full string still -> None.
    5. When the last segment names no known model, behavior matches the pre-slash rules:
       full-string prefix scan, then prefix scan on the last segment only (no alias step).
    """
    if not isinstance(model, str):
        return None
    cleaned = model.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[cleaned]
    if "/" in cleaned:
        matched_full, family_full = _scan_prefixes(cleaned)
        if matched_full and family_full is None:
            return None
        tail = cleaned.rsplit("/", 1)[-1]
        if tail:
            matched_tail, tail_family = _scan_prefixes(tail)
            if matched_tail and tail_family is not None:
                if _vendor_prefix_conflicts_with(cleaned, tail_family):
                    return None
                return tail_family
        if matched_full:
            return family_full
        if tail:
            _, tail_family = _scan_prefixes(tail)
            return tail_family
        return None
    matched, family = _scan_prefixes(cleaned)
    if matched:
        return family
    return None
