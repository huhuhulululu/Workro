"""Canonical secret-shape patterns, allowlist breadth probes, and Shannon entropy helpers.

Pure Python 3.9+ stdlib single source of truth shared by scripts/leak_scan.py,
preflight_gate, ledger, accept_core, ops_config, and readings.
"""

from __future__ import annotations

from collections import Counter
import math
import re
from types import MappingProxyType
from typing import Mapping, Tuple

# Assemble sensitive prefixes from neutral fragments so repository scanners
# never flag literals inside this module.
SK_PREFIX = "sk" + "-"
GH_PREFIXES: Tuple[str, ...] = ("gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r")
GH_PREFIXES_RE = "|".join(GH_PREFIXES)
GHPAT_PREFIX = "github_" + "pat_"
GH_LITERAL_PREFIXES: Tuple[str, ...] = tuple(prefix + "_" for prefix in GH_PREFIXES) + (GHPAT_PREFIX,)
AKIA_PREFIX = "AK" + "IA"
ASIA_PREFIX = "AS" + "IA"
XOX_PREFIX = "xo" + "x"
IBK_PREFIX = "ib" + "k_"
PEM_BEGIN = "-" * 5 + "BE" + "GIN "
PRIVATE_KEY_WORDS = "PRI" + "VATE " + "KE" + "Y"
PEM_END = "-" * 5

HEX40_QUICK = re.compile(r"[0-9a-fA-F]{40}")
HEX_PAT_KEY = (
    r"(?:(?<![A-Za-z0-9])(?i:"
    r"api[_-]?key|access[_-]?key|secret[_-]?key|auth[_-]?key|private[_-]?key|"
    r"token|secret|pat|password|passwd|credentials?|authorization|auth|bearer"
    r")|(?<=[a-z])(?:ApiKey|AccessKey|SecretKey|AuthKey|PrivateKey|Token|Secret|Pat|Password|Passwd|Credentials?))"
)
HEX_PAT_PREFIX = (
    r"(?:"
    + HEX_PAT_KEY
    + r"""["']?\s*(?::=|==|[:=])\s*["']?(?:(?i:bearer|token)\s+)?"""
    + r"|(?<![A-Za-z0-9])(?i:bearer)\s+"
    + r"|(?<![A-Za-z0-9])--(?i:(?:[a-z0-9_-]{1,24}-)?(?:token|secret|pat|api-key|password))\s+[\"']?"
    + r")"
)

CANONICAL_SECRET_PATTERNS: Mapping[str, re.Pattern] = MappingProxyType(
    {
        "secret-sk": re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(SK_PREFIX) + r"[A-Za-z0-9_-]{12,}"),
        "secret-akia": re.compile(r"(?<![A-Za-z0-9])" + AKIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
        "secret-asia": re.compile(r"(?<![A-Za-z0-9])" + ASIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
        "secret-github": re.compile(
            r"(?<![A-Za-z0-9_])(?:" + GH_PREFIXES_RE + r")_[A-Za-z0-9]{16,}"
            r"|(?<![A-Za-z0-9_])" + re.escape(GHPAT_PREFIX) + r"[A-Za-z0-9_]{16,}"
        ),
        "secret-slack": re.compile(r"(?<![A-Za-z0-9_-])" + XOX_PREFIX + r"[baprs]-[A-Za-z0-9_-]{8,}"),
        "secret-instabox": re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(IBK_PREFIX) + r"[A-Za-z0-9_-]{8,}"),
        "secret-private-key": re.compile(
            PEM_BEGIN + r"(?:[A-Z0-9]+(?:-[A-Z0-9]+)* ){0,6}" + PRIVATE_KEY_WORDS + r"(?: [A-Z0-9]+){0,3}" + PEM_END
        ),
        "secret-hex-pat": re.compile(
            HEX_PAT_PREFIX + r"(?<![A-Za-z0-9])(?P<secret>[0-9a-fA-F]{40})(?![A-Za-z0-9])"
        ),
    }
)

ENTROPY_THRESHOLD = 4.0
_HEX_ONLY_RE = re.compile(r"[0-9a-fA-F]+")
_CAMEL_IDENT_RE = re.compile(r"(?:[A-Z][a-z]+[0-9]*|[A-Z][0-9]+){2,}")
_LOWER_RE = re.compile(r"[a-z]")
_UPPER_RE = re.compile(r"[A-Z]")
_DIGIT_RE = re.compile(r"[0-9]")

_TS_SUFFIX_LABEL = "ts"
_NET_SUFFIX_LABEL = "net"

ALLOWLIST_BREADTH_PROBES: Tuple[str, ...] = (
    "",
    "x",
    "zz",
    "0123456789",
    "generic-non-allowlisted-" + "probe-0123456789",
    "Generic_Probe_Token_" + "0123456789_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "probe\nmultiline",
    "generic-probe-" + "a1b2c3d4" * 15,
    "leakscan-probe-7x9q" + "@" + "probe-domain-7x9q.invalid",
    "@".join(("leakscan-probe-7x9q", "".join(("gm", "ail.com")))),
    "/" + "Us" + "ers/" + "leakscan-probe-7x9q",
    "/" + "Us" + "ers/" + "leakscan-probe-7x9q/",
    "/" + "ho" + "me/" + "leakscan-probe-7x9q",
    "/" + "ho" + "me/" + "leakscan-probe-7x9q/",
    "/".join(("~", ".ssh", "id_" + "ed25519")),
    "/".join(("~", ".co" + "dex", "au" + "th.json")),
    ".".join(("10", "254", "253", "252")),
    ".".join(("172", "16", "254", "253")),
    ".".join(("192", "168", "254", "253")) + ":65432",
    ".".join(("100", "92", "41", "18")),
    ":".join(("fd7a", "115c", "a1e0", "", "1")),
    "leakscan-probe-7x9q." + "lo" + "cal",
    "leakscan-probe-7x9q." + _TS_SUFFIX_LABEL + "." + _NET_SUFFIX_LABEL,
    SK_PREFIX + "9f8e7d6c" * 4,
    SK_PREFIX + "proj-" + "Zx9Qp4Lm" * 4,
    AKIA_PREFIX + "Z9X8C7V6" + "B5N4M3K2",
    ASIA_PREFIX + "Z9X8C7V6" + "B5N4M3K2",
    "gh" + "p_" + "9z8y7x6w" * 4 + "5v4u",
    "gh" + "o_" + "8y7x6w5v" * 4 + "4u3t",
    "gh" + "s_" + "7x6w5v4u" * 4 + "3t2s",
    "gh" + "u_" + "6w5v4u3t" * 4 + "2s1r",
    GHPAT_PREFIX + "11a2b3c4d5e6" + "_" + "k2l3m4n5o6p7q8r9",
    XOX_PREFIX + "b-" + "9z8y7x6w5v4u",
    IBK_PREFIX + "9z8y7x6w5v4u",
    PEM_BEGIN + "RSA " + PRIVATE_KEY_WORDS + PEM_END,
    "9f8e7d6c5b4a39281706" + "a1b2c3d4e5f60718293a",
    "Z9x8C7v6B5n4M3k2" + "/" + "J1h0G9f8D7s6A5p4==",
)


def shannon_entropy(value: str) -> float:
    """Compute base-2 Shannon entropy in bits per character."""
    n = len(value)
    if n == 0:
        return 0.0
    return -sum((count / n) * math.log2(count / n) for count in Counter(value).values())


def is_high_entropy_token(value: str, *, threshold: float = ENTROPY_THRESHOLD) -> bool:
    """Return True if value looks like a high-entropy non-hex, non-CamelCase mixed token."""
    if len(value) < 32 or _HEX_ONLY_RE.fullmatch(value):
        return False
    if _CAMEL_IDENT_RE.fullmatch(value):
        return False
    if not (_LOWER_RE.search(value) and _UPPER_RE.search(value) and _DIGIT_RE.search(value)):
        return False
    return shannon_entropy(value) >= threshold


def is_allowlist_pattern_too_broad(pattern: re.Pattern) -> bool:
    """Return True if an allowlist regex fullmatches any canonical breadth probe."""
    return any(pattern.fullmatch(probe) for probe in ALLOWLIST_BREADTH_PROBES)
