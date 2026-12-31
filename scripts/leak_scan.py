#!/usr/bin/env python3
"""Scan indexed Git blobs for leak shapes using only the stdlib."""

import argparse
import importlib.util
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading


_GIT_CMD_TIMEOUT_S = 300.0


def _load_secret_patterns():
    try:
        from workro import secret_patterns
        return secret_patterns
    except ImportError:
        repo_src = Path(__file__).resolve().parents[1] / "src"
        src_str = str(repo_src)
        if repo_src.is_dir() and src_str not in sys.path:
            sys.path.insert(0, src_str)
        try:
            from workro import secret_patterns
            return secret_patterns
        except ImportError:
            mod_path = repo_src / "workro" / "secret_patterns.py"
            spec = importlib.util.spec_from_file_location("_workro_secret_patterns", mod_path)
            if spec is None or spec.loader is None:
                raise
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod


_SECRET_PATTERNS = _load_secret_patterns()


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

_SK_PREFIX = _SECRET_PATTERNS.SK_PREFIX
_GH_PREFIXES = _SECRET_PATTERNS.GH_PREFIXES_RE
_GHPAT_PREFIX = _SECRET_PATTERNS.GHPAT_PREFIX
_AKIA_PREFIX = _SECRET_PATTERNS.AKIA_PREFIX
_ASIA_PREFIX = _SECRET_PATTERNS.ASIA_PREFIX
_XOX_PREFIX = _SECRET_PATTERNS.XOX_PREFIX
_IBK_PREFIX = _SECRET_PATTERNS.IBK_PREFIX
_SSH_KEY_NAMES = "|".join(("id_" + "ed25519", "id_" + "rsa", "id_" + "ecdsa", "id_" + "dsa"))
_CODEX_AUTH_REL = ".co" + "dex/" + "au" + "th.json"
_PRIVATE_AUTH_PATH = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/(?:Users|home)/[^/\s\x00\"'<>]+)/(?:"
    r"\.ssh/(?:" + _SSH_KEY_NAMES + r")[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*(?<!\.pub)(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
    r"|" + re.escape(_CODEX_AUTH_REL) + r"(?![A-Za-z0-9_.-])"
    r")"
)
_PEM_BEGIN = _SECRET_PATTERNS.PEM_BEGIN
_PRIVATE_KEY_WORDS = _SECRET_PATTERNS.PRIVATE_KEY_WORDS
_PEM_END = _SECRET_PATTERNS.PEM_END
_HEX40_QUICK = _SECRET_PATTERNS.HEX40_QUICK
_HEX_PAT_KEY = _SECRET_PATTERNS.HEX_PAT_KEY
_HEX_PAT_PREFIX = _SECRET_PATTERNS.HEX_PAT_PREFIX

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
    **_SECRET_PATTERNS.CANONICAL_SECRET_PATTERNS,
    "slash-token": re.compile(r"[A-Za-z0-9_+/-]{30,}={0,2}"),
    "entropy-token": re.compile(r"[A-Za-z0-9_+-]{30,}={0,2}"),
}
ENTROPY_THRESHOLD = _SECRET_PATTERNS.ENTROPY_THRESHOLD
_ALLOWLIST_BREADTH_PROBES = _SECRET_PATTERNS.ALLOWLIST_BREADTH_PROBES


def high_entropy(value):
    return _SECRET_PATTERNS.is_high_entropy_token(value, threshold=ENTROPY_THRESHOLD)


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
        if _SECRET_PATTERNS.is_allowlist_pattern_too_broad(pattern):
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


_GH_LITERAL_PREFIXES = _SECRET_PATTERNS.GH_LITERAL_PREFIXES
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
        timeout=_GIT_CMD_TIMEOUT_S,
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
            timeout=_GIT_CMD_TIMEOUT_S,
        ).decode().strip())
        blobs = _index_blobs(root)
        words = []
        words_file = os.environ.get("WORKRO_LEAK_WORDS_FILE")
        if words_file:
            word_path = Path(words_file)
            if not word_path.is_file():
                raise ValueError("denylist must be a readable regular file")
            words = _load_word_patterns(word_path.read_text(encoding="utf-8"))
        process = subprocess.Popen(
            ["git", "--no-replace-objects", "cat-file", "--batch"], cwd=root,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            timed_out = False

            def _kill_batch():
                nonlocal timed_out
                timed_out = True
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass

            timer = threading.Timer(_GIT_CMD_TIMEOUT_S, _kill_batch)
            timer.start()
            try:
                def read_blob(name):
                    return _read_blob(process, blobs[name])

                allowed = load_allowlist(
                    root, read_blob=read_blob if ".leakscan-allow" in blobs else None,
                )
                result = scan(root, blobs, allowed, words, read_blob=read_blob)
                try:
                    process.stdin.close()
                except OSError:
                    pass
                rc = process.wait(timeout=_GIT_CMD_TIMEOUT_S)
                if rc != 0:
                    raise ValueError("cannot read repository blobs")
                return result
            finally:
                timer.cancel()
                if timed_out or sys.exc_info()[0] is not None:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except (ProcessLookupError, OSError):
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                if timed_out:
                    raise subprocess.TimeoutExpired(
                        ["git", "cat-file", "--batch"], _GIT_CMD_TIMEOUT_S,
                    )
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except (ProcessLookupError, OSError):
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
    except (OSError, UnicodeError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # Exception messages may contain a local path, a denylist word, or regex text.
        print("leak-scan: cannot load repository files or scanner configuration", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
