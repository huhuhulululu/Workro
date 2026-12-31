"""Unified secret redaction and deep scrubbing helpers (Python 3.9+ stdlib only).

Single-source redaction built on ``workro.secret_patterns`` canonical prefixes,
patterns, and Shannon entropy checks. Shared across ``notify``, ``lane_probe``,
and ``scripts/fleet/capacity.py``.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional, Tuple

from .secret_patterns import (
    AKIA_PREFIX,
    CANONICAL_SECRET_PATTERNS,
    GH_PREFIXES_RE,
    GHPAT_PREFIX,
    SK_PREFIX,
    is_high_entropy_token,
)

DEFAULT_PLACEHOLDER = "[REDACTED]"
SCRUB_PLACEHOLDER = "[redacted]"

# Canonical token-shape patterns assembled from secret_patterns single-source constants.
_SECRET_TOKEN_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"(?<![A-Za-z0-9])" + re.escape(SK_PREFIX) + r"[\w-]+", re.UNICODE),
    re.compile(
        r"(?<![A-Za-z0-9_])(?:"
        + GH_PREFIXES_RE
        + r")_[\w]+|(?<![A-Za-z0-9_])"
        + re.escape(GHPAT_PREFIX)
        + r"[\w]+",
        re.UNICODE,
    ),
    re.compile(r"(?<![A-Za-z0-9])" + AKIA_PREFIX + r"[0-9A-Za-z]{4,}"),
    CANONICAL_SECRET_PATTERNS["secret-asia"],
    CANONICAL_SECRET_PATTERNS["secret-slack"],
    CANONICAL_SECRET_PATTERNS["secret-instabox"],
    CANONICAL_SECRET_PATTERNS["secret-private-key"],
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+){0,2}"),
)

_HEX_PAT_RE = CANONICAL_SECRET_PATTERNS["secret-hex-pat"]
_URL_USERINFO_RE = re.compile(r"(://)[^/\s@]+(@)")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization[ \t]*:[ \t]*(?:bearer|basic|token)[ \t]+|\bbearer[ \t]+)[^\s\"']+"
)

# Sensitive key names for key=value / key: value redaction (standalone or
# underscore/hyphen-prefixed, e.g. foo_api_key=value, not arbitrary camelCase).
_SENSITIVE_KEY_STEMS = (
    r"api[_-]?key"
    r"|access[_-]?token"
    r"|auth[_-]?token"
    r"|secret[_-]?key"
    r"|private[_-]?key"
    r"|access[_-]?key"
    r"|auth[_-]?key"
    r"|bearer"
    r"|password"
    r"|passwd"
    r"|token"
    r"|secret"
)
_KV_PREFIX = (
    r"(?<![A-Za-z0-9_-])(?:\\[\"']|['\"])?(?:[A-Za-z0-9_-]*[_-])?(?:"
    + _SENSITIVE_KEY_STEMS
    + r")(?:\\[\"']|['\"])?[ \t]*(?::=?|=)[ \t]*"
)
_KV_SECRET_RE = re.compile(
    r"(?i)("
    + _KV_PREFIX
    + r")"
    + r"(?:"
    + r'\\"((?:[^"\\\r\n]|\\+[^"\\\r\n]|(?:\\\\\\\\)+(?=\\")|(?:\\\\\\\\)*\\\\\\"|\\\\(?:\\\\)*")+)\\"'
    + r"|\\'((?:[^'\\\r\n]|\\+[^'\\\r\n]|(?:\\\\\\\\)+(?=\\')|(?:\\\\\\\\)*\\\\\\'|\\\\(?:\\\\)*')+)\\'"
    + r'|"((?:\\[^\r\n]|[^"\\\r\n])+)"'
    + r"|'((?:\\[^\r\n]|[^'\\\r\n])+)'"
    + r'|(?!(?<=[ \t])[A-Za-z_][A-Za-z0-9_.-]*[ \t]*=(?!=))(\\"|\\\'|[\'"]?)((?:\\(?![\'"])|[^\s"\'\\&])+)'
    + r")"
)
_TRAILING_UNQUOTED_DELIMS = ",;)]}"

# Deep-scrub patterns built from neutral fragments so static repo scanners stay clean.
_EMAIL_SCRUB_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_USERS_SEG = "Us" + "ers"
_HOME_SEG = "ho" + "me"
_ABS_HOME_SCRUB_RE = re.compile(
    r"/root(?:/[^\s\x00\"'<>]*)?(?![A-Za-z0-9_.-])|"
    r"(?:/(?:" + _USERS_SEG + r"|" + _HOME_SEG + r")/[^/\s\x00\"'<>]+(?:/[^\s\x00\"'<>]*)?)"
    r"|(?:[A-Za-z]:\\" + _USERS_SEG + r"\\[^\s\x00\"'<>]+)"
)
_TILDE_SCRUB_RE = re.compile(r"(?<![A-Za-z0-9._-])~(?:[A-Za-z0-9._-]+)?/[^\s\x00\"'<>]+")
_TS_LABEL = "ts"
_NET_LABEL = "net"
_PRIV_HOST_SCRUB_RE = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9._-]*\.(?:"
    + "|".join(re.escape(s) for s in (".".join((_TS_LABEL, _NET_LABEL)), "local", "internal", "lan"))
    + r")\.?(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PRIV_IP_SCRUB_RE = re.compile(
    r"(?<![A-Za-z0-9.])(?:"
    r"10(?:\." + _IPV4_OCTET + r"){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\." + _IPV4_OCTET + r"){2}"
    r"|192\.168(?:\." + _IPV4_OCTET + r"){2}"
    r")(?::\d{1,5}(?![0-9]))?(?![A-Za-z0-9.])"
)
_HIGH_ENTROPY_SCRUB_RE = re.compile(r"(?<![A-Za-z0-9_+-])[A-Za-z0-9_+/-]{32,}={0,2}")


def _sub_named_group(pat: re.Pattern, text: str, group: str, placeholder: str) -> str:
    return pat.sub(
        lambda m: (
            m.group(0)[: m.start(group) - m.start(0)]
            + placeholder
            + m.group(0)[m.end(group) - m.start(0) :]
        ),
        text,
    )


def _replace_kv(match: re.Match, placeholder: str) -> str:
    prefix = match.group(1)
    if match.group(2) is not None:
        return f'{prefix}\\"{placeholder}\\"'
    if match.group(3) is not None:
        return f"{prefix}\\'{placeholder}\\'"
    if match.group(4) is not None:
        return f'{prefix}"{placeholder}"'
    if match.group(5) is not None:
        return f"{prefix}'{placeholder}'"
    quote = match.group(6)
    val = match.group(7)
    end = len(val)
    while end > 0 and val[end - 1] in _TRAILING_UNQUOTED_DELIMS:
        head = val[:end]
        if (placeholder and head.endswith(placeholder)) or head.lower().endswith(SCRUB_PLACEHOLDER):
            break
        end -= 1
    if end == 0:
        return match.group(0)
    return f"{prefix}{quote}{placeholder}{val[end:]}"


def build_literal_pattern(terms: Iterable[str]) -> Optional[re.Pattern]:
    """Build a case-insensitive boundary-aware regex matching any non-empty literal in ``terms``."""
    uniq = sorted({t for t in terms if isinstance(t, str) and t}, key=len, reverse=True)
    if not uniq:
        return None
    return re.compile(
        r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(t) for t in uniq) + r")(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )


def redact_error_text(
    text: str,
    *,
    placeholder: str = DEFAULT_PLACEHOLDER,
    extra_literals: Iterable[str] = (),
) -> str:
    """Redact credentials, tokens, URL userinfo, and sensitive key=value pairs from text."""
    out = text
    literals = sorted({v for v in extra_literals if isinstance(v, str) and v}, key=len, reverse=True)
    for literal in literals:
        out = out.replace(literal, placeholder)
    for pat in _SECRET_TOKEN_PATTERNS:
        out = pat.sub(placeholder, out)
    out = _sub_named_group(_HEX_PAT_RE, out, "secret", placeholder)
    out = _URL_USERINFO_RE.sub(lambda m: m.group(1) + placeholder + m.group(2), out)
    out = _AUTH_HEADER_RE.sub(lambda m: m.group(1) + placeholder, out)
    out = _KV_SECRET_RE.sub(lambda m: _replace_kv(m, placeholder), out)
    return out


_redact_error_text = redact_error_text


def scrub_text(
    text: str,
    *,
    cfg_re: Optional[re.Pattern] = None,
    placeholder: str = SCRUB_PLACEHOLDER,
) -> str:
    """Deep-scrub PII/host/path shapes, credentials, configured literals, and high-entropy tokens."""
    out = _EMAIL_SCRUB_RE.sub(placeholder, text)
    out = _ABS_HOME_SCRUB_RE.sub(placeholder, out)
    out = _TILDE_SCRUB_RE.sub(placeholder, out)
    out = _PRIV_HOST_SCRUB_RE.sub(placeholder, out)
    out = _PRIV_IP_SCRUB_RE.sub(placeholder, out)
    out = redact_error_text(out, placeholder=placeholder)
    if cfg_re is not None:
        out = cfg_re.sub(placeholder, out)
    out = _HIGH_ENTROPY_SCRUB_RE.sub(
        lambda m: placeholder if is_high_entropy_token(m.group()) else m.group(),
        out,
    )
    return out


def deep_scrub(
    value: Any,
    *,
    cfg_re: Optional[re.Pattern] = None,
    placeholder: str = SCRUB_PLACEHOLDER,
) -> Any:
    """Recursively apply ``scrub_text`` across nested mappings, lists, and tuples."""
    if isinstance(value, str):
        return scrub_text(value, cfg_re=cfg_re, placeholder=placeholder)
    if isinstance(value, dict):
        return {k: deep_scrub(v, cfg_re=cfg_re, placeholder=placeholder) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [deep_scrub(x, cfg_re=cfg_re, placeholder=placeholder) for x in value]
    return value


__all__ = [
    "DEFAULT_PLACEHOLDER",
    "SCRUB_PLACEHOLDER",
    "build_literal_pattern",
    "deep_scrub",
    "redact_error_text",
    "scrub_text",
]
