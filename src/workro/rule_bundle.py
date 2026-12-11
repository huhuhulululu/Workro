"""Bind a receipt to the bytes of the repository's native agent instructions."""

from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import re
from typing import Union

from .accept import _read_regular_bytes_nofollow


MAX_RULE_BYTES = 64 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")


def rules_digest(repo_root: Union[str, Path]) -> str:
    """Return the SHA-256 hex digest of the root AGENTS.md as stored on disk.

    Pass a canonical absolute repository root (e.g. ``Path.resolve()`` for a
    trusted checkout). Raise ValueError if the path or file is unsafe or unreadable.
    """
    try:
        root = os.fspath(repo_root)
    except TypeError as exc:
        raise ValueError("Repository root must be a path") from exc
    if not isinstance(root, str) or not os.path.isabs(root):
        raise ValueError("Repository root must be an absolute path")
    # CERT FIO02-C and Python os.path.realpath cover canonicalization. The
    # reader walks components using POSIX openat flags (Python os.open dir_fd),
    # following the Linux openat2 RESOLVE_NO_SYMLINKS / RESOLVE_BENEATH model.
    try:
        canonical = os.path.realpath(root)
    except OSError as exc:
        raise ValueError("Repository root could not be resolved") from exc
    if root != canonical:
        raise ValueError("Repository root must be a canonical path")

    data, error = _read_regular_bytes_nofollow(
        Path(root) / "AGENTS.md", max_bytes=MAX_RULE_BYTES, require_single_link=True,
    )
    if data is None:
        raise ValueError(f"Could not read repository AGENTS.md: {error}")
    return hashlib.sha256(data).hexdigest()


def verify_rules_digest(repo_root: Union[str, Path], digest: str) -> bool:
    """Check that a canonical SHA-256 hex digest matches the current AGENTS.md."""
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        return False
    try:
        current = rules_digest(repo_root)
    except ValueError:
        return False
    return hmac.compare_digest(current, digest)
