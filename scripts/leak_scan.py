#!/usr/bin/env python3
"""Scan indexed Git blobs for leak shapes using only the stdlib."""

import argparse
from collections import Counter
import math
import os
from pathlib import Path
import re
import subprocess
import sys


_TS_SUFFIX_LABEL = "ts"
_NET_SUFFIX_LABEL = "net"
_TAILNET_DOMAIN_SUFFIX = re.compile(
    re.escape("." + _TS_SUFFIX_LABEL + "." + _NET_SUFFIX_LABEL),
    re.IGNORECASE,
)
_PRIVATE_HOST_SUFFIXES = (
    _TS_SUFFIX_LABEL + "." + _NET_SUFFIX_LABEL,
    "local",
    "internal",
    "lan",
)
_PRIVATE_HOST_DOT_SUFFIXES = tuple("." + suffix for suffix in _PRIVATE_HOST_SUFFIXES)
_PRIVATE_HOST_TLD_RE = r"(?:" + "|".join(re.escape(suffix) for suffix in _PRIVATE_HOST_SUFFIXES) + r")"
_PRIVATE_HOST_QUICK = re.compile(
    r"\." + _PRIVATE_HOST_TLD_RE + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
    re.IGNORECASE,
)
_HOST_TOKEN_LINEAR = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*"
)
_PLAIN_STRING_LITERAL = re.compile(
    r"""(?<![A-Za-z0-9_])(?:"((?:[^"\\\r\n]|\\.)*)"|'((?:[^'\\\r\n]|\\.)*)')"""
)
_CONCAT_GAP = re.compile(r"(?:[\s()]*\+[\s()]*|\s*)")
_IPV4_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PRIVATE_IPV4_BODY = (
    r"(?<![A-Za-z0-9.])(?:"
    r"10(?:\." + _IPV4_OCTET + r"){3}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\." + _IPV4_OCTET + r"){2}"
    r"|192\.168(?:\." + _IPV4_OCTET + r"){2}"
    r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\." + _IPV4_OCTET + r"){2}"
    r")(?::\d{1,5}(?![0-9]))?(?![A-Za-z0-9.])"
)
_IPV6_ULA_BODY = (
    r"(?i:(?<![A-Za-z0-9:])fd[0-9a-f]{2}:(?::[0-9a-f]{0,4}|[0-9a-f]{1,4}:)[0-9a-f:]*(?![A-Za-z0-9:]))"
)
_PRIVATE_IPV4 = re.compile(r"(?:" + _PRIVATE_IPV4_BODY + r"|" + _IPV6_ULA_BODY + r")")
_LEGACY_SYNTHETIC_IPV6_ALLOW = {
    "tests/test_cloud_review_delivery.py": frozenset({
        ":".join(("fd12", "3456", "789a", "", "1")),
        ":".join(("fd00", "ab", "cd", "", "2")),
    }),
    "tests/test_live_board_server.py": frozenset({
        ":".join(("fd12", "3456", "", "1")),
    }),
}

_PERSONAL_EMAIL_DOMAINS = (
    "gm" + "ail.com",
    "ic" + "loud.com",
    "privaterelay." + "appleid.com",
    "out" + "look.com",
    "hot" + "mail.com",
    "ya" + "hoo.com",
    "proton" + "mail.com",
    "pro" + "ton.me",
    "q" + "q.com",
    "16" + "3.com",
    "m" + "e.com",
    "li" + "ve.com",
)
_PERSONAL_EMAIL_SUFFIX = re.compile(
    r"@(?:" + "|".join(re.escape(domain) for domain in _PERSONAL_EMAIL_DOMAINS) + r")(?![A-Za-z0-9-])",
    re.IGNORECASE,
)

_SK_PREFIX = "sk" + "-"
_GH_PREFIXES = "|".join(["gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r"])
_GHPAT_PREFIX = "github_" + "pat_"
_AKIA_PREFIX = "AK" + "IA"
_ASIA_PREFIX = "AS" + "IA"
_XOX_PREFIX = "xo" + "x"
_IBK_PREFIX = "ib" + "k_"
_SSH_KEY_NAMES = "|".join(("id_" + "ed25519", "id_" + "rsa", "id_" + "ecdsa", "id_" + "dsa"))
_CODEX_AUTH_REL = ".co" + "dex/" + "au" + "th.json"
_PRIVATE_AUTH_PATH = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/(?:Users|home)/[^/\s\x00\"'<>]+)/(?:"
    r"\.ssh/(?:" + _SSH_KEY_NAMES + r")[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*(?<!\.pub)(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
    r"|" + re.escape(_CODEX_AUTH_REL) + r"(?![A-Za-z0-9_.-])"
    r")"
)
_PEM_BEGIN = "-" * 5 + "BE" + "GIN "
_PRIVATE_KEY_WORDS = "PRI" + "VATE " + "KE" + "Y"
_PEM_END = "-" * 5
_HEX40_QUICK = re.compile(r"[0-9a-fA-F]{40}")
_HEX_ONLY_RE = re.compile(r"[0-9a-fA-F]+")
_CAMEL_IDENT_RE = re.compile(r"(?:[A-Z][a-z]+[0-9]*|[A-Z][0-9]+){2,}")
_LOWER_RE = re.compile(r"[a-z]")
_UPPER_RE = re.compile(r"[A-Z]")
_DIGIT_RE = re.compile(r"[0-9]")
_HEX_PAT_KEY = (
    r"(?:(?<![A-Za-z0-9])(?i:"
    r"api[_-]?key|access[_-]?key|secret[_-]?key|auth[_-]?key|private[_-]?key|"
    r"token|secret|pat|password|passwd|credentials?|authorization|auth|bearer"
    r")|(?<=[a-z])(?:ApiKey|AccessKey|SecretKey|AuthKey|PrivateKey|Token|Secret|Pat|Password|Passwd|Credentials?))"
)
_HEX_PAT_PREFIX = (
    r"(?:"
    + _HEX_PAT_KEY
    + r"""["']?\s*(?::=|==|[:=])\s*["']?(?:(?i:bearer|token)\s+)?"""
    + r"|(?<![A-Za-z0-9])(?i:bearer)\s+"
    + r"|(?<![A-Za-z0-9])--(?i:(?:[a-z0-9_-]{1,24}-)?(?:token|secret|pat|api-key|password))\s+[\"']?"
    + r")"
)

SYNTHETIC_SHAPES_PATH = "tests/synthetic_shapes.py"
SYNTHETIC_SHAPES_EXEMPT_KINDS = frozenset({
    "email",
    "tailnet-suffix",
    "private-host",
    "home-path",
    "private-ip",
})

PATTERNS = {
    "email": re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+[A-Za-z]{2,}(?![A-Za-z0-9])"),
    "personal-email": _PERSONAL_EMAIL_SUFFIX,
    "tailnet-suffix": _TAILNET_DOMAIN_SUFFIX,
    "private-host": re.compile(
        r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*\."
        + _PRIVATE_HOST_TLD_RE
        + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])",
        re.IGNORECASE,
    ),
    "home-path": re.compile(r"/(?:Users|home)/[^/\s\x00\"'<>]+/?"),
    "private-auth-path": _PRIVATE_AUTH_PATH,
    "private-ip": _PRIVATE_IPV4,
    "secret-sk": re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(_SK_PREFIX) + r"[A-Za-z0-9_-]{12,}"),
    "secret-akia": re.compile(r"(?<![A-Za-z0-9])" + _AKIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
    "secret-asia": re.compile(r"(?<![A-Za-z0-9])" + _ASIA_PREFIX + r"[0-9A-Z]{16}(?![A-Za-z0-9])"),
    "secret-github": re.compile(
        r"(?<![A-Za-z0-9_])(?:" + _GH_PREFIXES + r")_[A-Za-z0-9]{16,}"
        r"|(?<![A-Za-z0-9_])" + re.escape(_GHPAT_PREFIX) + r"[A-Za-z0-9_]{16,}"
    ),
    "secret-slack": re.compile(r"(?<![A-Za-z0-9_-])" + _XOX_PREFIX + r"[baprs]-[A-Za-z0-9_-]{8,}"),
    "secret-instabox": re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(_IBK_PREFIX) + r"[A-Za-z0-9_-]{8,}"),
    "secret-private-key": re.compile(
        _PEM_BEGIN + r"(?:[A-Z0-9]+(?:-[A-Z0-9]+)* ){0,6}" + _PRIVATE_KEY_WORDS + r"(?: [A-Z0-9]+){0,3}" + _PEM_END
    ),
    "secret-hex-pat": re.compile(
        _HEX_PAT_PREFIX + r"(?<![A-Za-z0-9])(?P<secret>[0-9a-fA-F]{40})(?![A-Za-z0-9])"
    ),
    "slash-token": re.compile(r"[A-Za-z0-9_+/-]{30,}={0,2}"),
    "entropy-token": re.compile(r"[A-Za-z0-9_+-]{30,}={0,2}"),
}
ENTROPY_THRESHOLD = 4.0

_ALLOWLIST_BREADTH_PROBES = (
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
    _SK_PREFIX + "9f8e7d6c" * 4,
    _SK_PREFIX + "proj-" + "Zx9Qp4Lm" * 4,
    _AKIA_PREFIX + "Z9X8C7V6" + "B5N4M3K2",
    _ASIA_PREFIX + "Z9X8C7V6" + "B5N4M3K2",
    "gh" + "p_" + "9z8y7x6w" * 4 + "5v4u",
    "gh" + "o_" + "8y7x6w5v" * 4 + "4u3t",
    "gh" + "s_" + "7x6w5v4u" * 4 + "3t2s",
    "gh" + "u_" + "6w5v4u3t" * 4 + "2s1r",
    _GHPAT_PREFIX + "11a2b3c4d5e6" + "_" + "k2l3m4n5o6p7q8r9",
    _XOX_PREFIX + "b-" + "9z8y7x6w5v4u",
    _IBK_PREFIX + "9z8y7x6w5v4u",
    _PEM_BEGIN + "RSA " + _PRIVATE_KEY_WORDS + _PEM_END,
    "9f8e7d6c5b4a39281706" + "a1b2c3d4e5f60718293a",
    "Z9x8C7v6B5n4M3k2" + "/" + "J1h0G9f8D7s6A5p4==",
)


def high_entropy(value):
    if len(value) < 32 or _HEX_ONLY_RE.fullmatch(value):
        return False
    if _CAMEL_IDENT_RE.fullmatch(value):
        return False
    if not (_LOWER_RE.search(value) and _UPPER_RE.search(value) and _DIGIT_RE.search(value)):
        return False
    n = len(value)
    entropy = -sum((count / n) * math.log2(count / n)
                   for count in Counter(value).values())
    return entropy >= ENTROPY_THRESHOLD


def load_allowlist(root, *, read_blob=None):
    path = root / ".leakscan-allow"
    if path.is_symlink():
        raise ValueError("allowlist must be a regular repository file")
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError("allowlist must be a regular repository file")
    rules = {}
    data = path.read_bytes() if read_blob is None else read_blob(path.name)
    for number, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, separator, expression = line.partition(":")
        if not separator or not name or not expression:
            raise ValueError("invalid allowlist entry at line {}".format(number))
        try:
            pattern = re.compile(expression)
        except re.error:
            raise ValueError("invalid allowlist regex at line {}".format(number)) from None
        if any(pattern.fullmatch(probe) for probe in _ALLOWLIST_BREADTH_PROBES):
            raise ValueError("allowlist regex is too broad")
        rules.setdefault(name, []).append(pattern)
    return rules


def _concatenated_pattern_matches(line, target_pattern):
    if (line.count('"') + line.count("'")) < 4:
        return
    parts = []
    prev_end = None
    chains = []
    for match in _PLAIN_STRING_LITERAL.finditer(line):
        value = match.group(1) if match.group(1) is not None else match.group(2)
        if prev_end is not None and _CONCAT_GAP.fullmatch(line[prev_end:match.start()]):
            parts.append(value)
        else:
            if len(parts) > 1:
                chains.append(parts)
            parts = [value]
        prev_end = match.end()
    if len(parts) > 1:
        chains.append(parts)
    for chain in chains:
        joined = "".join(chain)
        bounds = []
        pos = 0
        for segment in chain[:-1]:
            pos += len(segment)
            bounds.append(pos)
        for match in target_pattern.finditer(joined):
            if any(match.start() < bound < match.end() for bound in bounds):
                yield match.group()


def _concatenated_tailnet_suffixes(line):
    if line.count(".") < 2:
        return
    yield from _concatenated_pattern_matches(line, _TAILNET_DOMAIN_SUFFIX)


def _concatenated_personal_emails(line):
    if "@" not in line or "." not in line:
        return
    yield from _concatenated_pattern_matches(line, _PERSONAL_EMAIL_SUFFIX)


_GH_LITERAL_PREFIXES = tuple(p + "_" for p in ("gh" + "p", "gh" + "o", "gh" + "u", "gh" + "s", "gh" + "r")) + (_GHPAT_PREFIX,)
_HOME_LITERAL_PREFIXES = ("/" + "Us" + "ers/", "/" + "ho" + "me/")
_AUTH_LITERAL_MARKERS = (".ssh/", _CODEX_AUTH_REL)
_EMAIL_QUICK = re.compile(r"@(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+[A-Za-z]{2,}")
_PRIVATE_IP_QUICK = re.compile(
    r"(?:10\.|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)\d+\.\d+"
    r"|(?i:fd[0-9a-f]{2}:(?::|[0-9a-f]{1,4}:))"
)


def _select_active_patterns(text, file_patterns):
    has_quotes = '"' in text or "'" in text
    has_at = "@" in text
    has_dot = "." in text
    has_slash = "/" in text
    active = []
    for kind, pattern in file_patterns:
        if kind == "denylist":
            active.append((kind, pattern, True))
        elif kind == "tailnet-suffix":
            literal = bool(has_dot and pattern.search(text))
            if literal or (has_dot and has_quotes):
                active.append((kind, pattern, literal))
        elif kind == "personal-email":
            if has_at and has_dot:
                literal = bool(pattern.search(text))
                if literal or has_quotes:
                    active.append((kind, pattern, literal))
        elif kind == "email":
            if has_at and has_dot and _EMAIL_QUICK.search(text) and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "private-host":
            if has_dot and _PRIVATE_HOST_QUICK.search(text):
                active.append((kind, pattern, True))
        elif kind == "home-path":
            if has_slash and any(prefix in text for prefix in _HOME_LITERAL_PREFIXES) and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "private-auth-path":
            if has_slash and any(marker in text for marker in _AUTH_LITERAL_MARKERS) and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "private-ip":
            if (has_dot or ":" in text) and _PRIVATE_IP_QUICK.search(text) and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-sk":
            if _SK_PREFIX in text and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-akia":
            if _AKIA_PREFIX in text and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-asia":
            if _ASIA_PREFIX in text and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-github":
            if any(prefix in text for prefix in _GH_LITERAL_PREFIXES) and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-slack":
            if _XOX_PREFIX in text and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-instabox":
            if _IBK_PREFIX in text and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-private-key":
            if _PEM_BEGIN in text and pattern.search(text):
                active.append((kind, pattern, True))
        elif kind == "secret-hex-pat":
            if _HEX40_QUICK.search(text):
                active.append((kind, pattern, True))
        elif kind == "slash-token":
            if has_slash and pattern.search(text):
                active.append((kind, pattern, True))
        else:
            if pattern.search(text):
                active.append((kind, pattern, True))
    return active


def scan(root, paths, allowed, words, *, read_blob=None):
    found = False
    resolved_root = root.resolve()
    base_patterns = list(PATTERNS.items()) + list(words)
    exempt_patterns = [
        (kind, pattern)
        for kind, pattern in base_patterns
        if kind not in SYNTHETIC_SHAPES_EXEMPT_KINDS
    ]
    for name in paths:
        path = root / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(resolved_root):
            raise ValueError("tracked files must be readable regular files")
        data = path.read_bytes() if read_blob is None else read_blob(name)
        encodings = ("utf-8", "utf-16") if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8",)
        file_patterns = exempt_patterns if name == SYNTHETIC_SHAPES_PATH else base_patterns
        file_allowed = allowed.get(name, ())
        legacy_ipv6_allowed = _LEGACY_SYNTHETIC_IPV6_ALLOW.get(name, ())
        safe_name = name.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
        for encoding in encodings:
            text = data.decode(encoding, errors="replace")
            active_patterns = _select_active_patterns(text, file_patterns)
            if not active_patterns:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                for kind, pattern, check_literal in active_patterns:
                    if kind == "secret-hex-pat" and not _HEX40_QUICK.search(line):
                        continue
                    if kind == "slash-token" and "/" not in line:
                        continue
                    if kind == "private-host":
                        if not _PRIVATE_HOST_QUICK.search(line):
                            continue
                        values = [
                            match.group()
                            for match in _HOST_TOKEN_LINEAR.finditer(line)
                            if match.group().rstrip(".").lower().endswith(_PRIVATE_HOST_DOT_SUFFIXES)
                        ]
                    elif check_literal:
                        values = [
                            match.group("secret") if kind == "secret-hex-pat" else match.group()
                            for match in pattern.finditer(line)
                        ]
                    else:
                        values = []
                    if kind == "tailnet-suffix":
                        values.extend(_concatenated_tailnet_suffixes(line))
                    elif kind == "personal-email":
                        values.extend(_concatenated_personal_emails(line))
                    for value in values:
                        if kind == "slash-token" and "/" not in value:
                            continue
                        if kind == "private-ip" and legacy_ipv6_allowed and value.lower() in legacy_ipv6_allowed:
                            continue
                        label = "entropy-token" if kind == "slash-token" else kind
                        if label == "entropy-token" and not high_entropy(value):
                            continue
                        if kind != "denylist" and any(rule.fullmatch(value) for rule in file_allowed):
                            continue
                        # Always hide at least one character, even for short denylist words.
                        masked = value[:1] + "***" + value[-1:] if len(value) > 2 else "***"
                        print("{}:{}:{}:{}".format(safe_name, number, label, masked))
                        found = True
    return int(found)


def _load_word_patterns(text):
    patterns = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            try:
                pattern = re.compile(line[3:])
            except re.error:
                raise ValueError("invalid denylist expression") from None
            if pattern.search("") is not None:
                raise ValueError("denylist expression matches empty text")
            patterns.append(("denylist", pattern))
        else:
            patterns.append(("denylist", re.compile(re.escape(line), re.I)))
    return patterns


def _index_blobs(root):
    entries = subprocess.check_output(
        ["git", "ls-files", "--stage", "-z"], cwd=root, stderr=subprocess.DEVNULL,
    )
    blobs = {}
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        if stage != b"0" or mode not in (b"100644", b"100755"):
            raise ValueError("tracked files must have regular, resolved index entries")
        blobs[os.fsdecode(name)] = oid
    return blobs


def _read_blob(process, oid):
    process.stdin.write(oid + b"\n")
    process.stdin.flush()
    header = process.stdout.readline().split()
    if len(header) != 3 or header[:2] != [oid, b"blob"] or not header[2].isdigit():
        raise ValueError("cannot read indexed blob")
    size = int(header[2])
    data = process.stdout.read(size)
    if len(data) != size or process.stdout.read(1) != b"\n":
        raise ValueError("truncated indexed blob")
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        root = Path(subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"], stderr=subprocess.DEVNULL,
        ).decode().strip())
        blobs = _index_blobs(root)
        words = []
        words_file = os.environ.get("WORKRO_LEAK_WORDS_FILE")
        if words_file:
            word_path = Path(words_file)
            if not word_path.is_file():
                raise ValueError("denylist must be a readable regular file")
            words = _load_word_patterns(word_path.read_text(encoding="utf-8"))
        with subprocess.Popen(
            ["git", "--no-replace-objects", "cat-file", "--batch"], cwd=root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            def read_blob(name):
                return _read_blob(process, blobs[name])

            allowed = load_allowlist(root, read_blob=read_blob if ".leakscan-allow" in blobs else None)
            result = scan(root, blobs, allowed, words, read_blob=read_blob)
            process.stdin.close()
            if process.wait() != 0:
                raise ValueError("cannot read repository blobs")
            return result
    except (OSError, UnicodeError, ValueError, subprocess.CalledProcessError):
        # Exception messages may contain a local path, a denylist word, or regex text.
        print("leak-scan: cannot load repository files or scanner configuration", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
