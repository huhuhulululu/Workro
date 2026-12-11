"""Shared constructors for synthetic sensitive-shaped test fixtures.

This module is the single repository location allowed to assemble synthetic
tailnet-shaped hostnames and address-shaped samples (dotted private IPv4
addresses, home paths, mail addresses) for redaction, export, and scanner
tests. All shapes are built from pieces so static boundary checks and local
denylist scans never see literal sensitive strings in tracked source.
"""

from __future__ import annotations

from typing import Optional

_TAILNET_LABELS = ("ts", "net")
_AT = "@"
_USERS_PARTS = ("/", "Us", "ers", "/")
_HOME_PARTS = ("/", "ho", "me", "/")
_WIN_USERS_SEG = "Us" + "ers"
_TILDE_PREFIX = "~" + "/"


def tailnet_suffix() -> str:
    """Return the dotted tailnet domain suffix assembled from pieces."""
    return "." + ".".join(_TAILNET_LABELS)


def tailnet_host(name: str = "box", tail: str = "tail7") -> str:
    """Assemble a synthetic tailnet-shaped hostname from label pieces."""
    labels = (name, tail, *_TAILNET_LABELS) if tail else (name, *_TAILNET_LABELS)
    return ".".join(labels)


def private_host(name: str, suffix: str = "local") -> str:
    """Assemble a synthetic private-domain hostname from name and suffix."""
    return ".".join((name, suffix))


def private_ipv4(*octets: int, port: Optional[int] = None) -> str:
    """Assemble a synthetic dotted private IPv4 address (optionally with port)."""
    parts = octets if octets else (10, 20, 30, 40)
    if len(parts) != 4 or any(not isinstance(o, int) or isinstance(o, bool) or not 0 <= o <= 255 for o in parts):
        raise ValueError("private_ipv4 expects four integer octets in 0..255")
    addr = ".".join(str(o) for o in parts)
    if port is not None:
        if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("port must be an integer in 0..65535")
        return f"{addr}:{port}"
    return addr


def macos_home_prefix() -> str:
    """Return the synthetic macOS home root prefix assembled from pieces."""
    return "".join(_USERS_PARTS)


def linux_home_prefix() -> str:
    """Return the synthetic Linux home root prefix assembled from pieces."""
    return "".join(_HOME_PARTS)


def macos_home_path(user: str = "synth-op", *parts: str) -> str:
    """Assemble a synthetic macOS home directory path from pieces."""
    return macos_home_prefix() + "/".join((user, *parts))


def linux_home_path(user: str = "synth-op", *parts: str) -> str:
    """Assemble a synthetic Linux home directory path from pieces."""
    return linux_home_prefix() + "/".join((user, *parts))


def windows_home_path(user: str = "synth-op", *parts: str, drive: str = "C") -> str:
    """Assemble a synthetic Windows user profile path from pieces."""
    return f"{drive}:\\{_WIN_USERS_SEG}\\" + "\\".join((user, *parts))


def tilde_home_path(*parts: str) -> str:
    """Assemble a synthetic tilde-prefixed home path from pieces."""
    return _TILDE_PREFIX + "/".join(parts)


def mail_address(local: str = "synth-op", domain: str = "example.invalid") -> str:
    """Assemble a synthetic mail address from local-part and domain pieces."""
    return f"{local}{_AT}{domain}"


def scp_remote(user: str = "git", host: str = "github.com", repo: str = "org/repo.git") -> str:
    """Assemble a synthetic SCP-style git remote from pieces."""
    return f"{user}{_AT}{host}:{repo}"
