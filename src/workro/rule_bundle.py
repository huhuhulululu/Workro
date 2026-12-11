"""Compile repository rule files into a deterministic writer prompt."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat
from typing import Iterable, TypedDict, Union


BUNDLE_FORMAT = 1
_TOPIC = re.compile(r"[a-z0-9][a-z0-9_-]*")


class RuleBundle(TypedDict):
    text: str
    version: int
    digest: str


def _read_rule(rules_fd: int, name: str) -> bytes:
    # Open relative to the pinned directory and reject symlinks at open time.
    # Nonblocking open lets us reject special files such as FIFOs without waiting.
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=rules_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Rule must be a regular file: {name}")
        with os.fdopen(fd, "rb", closefd=False) as rule:
            return rule.read()
    finally:
        os.close(fd)


def compile_bundle(repo_root: Union[str, Path], topics: Iterable[str]) -> RuleBundle:
    """Concatenate the prefix and sorted unique topic files without changing bytes.

    Each topic is a bare name such as ``coding``, for ``rules/coding.md``.
    Files must be UTF-8. The returned digest hashes the UTF-8 bytes of ``text``.
    """
    if isinstance(topics, (str, bytes)):
        raise ValueError("Topics must be an iterable of bare topic names")
    selected = set()
    for topic in topics:
        if not isinstance(topic, str) or not _TOPIC.fullmatch(topic):
            raise ValueError("Invalid rule topic name")
        selected.add(topic)

    try:
        rules_fd = os.open(Path(repo_root) / "rules", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            files = [_read_rule(rules_fd, "_prefix.md")]
            files.extend(_read_rule(rules_fd, f"{topic}.md") for topic in sorted(selected))
        finally:
            os.close(rules_fd)
        data = b"".join(files)
        text = data.decode("utf-8")
    except (OSError, UnicodeError, AttributeError, NotImplementedError) as exc:
        raise ValueError("Rules directory or selected rule is missing, unsafe, or unreadable") from exc

    return {"text": text, "version": BUNDLE_FORMAT, "digest": hashlib.sha256(data).hexdigest()}


def verify_bundle(text: str, digest: str) -> bool:
    """Check the SHA-256 hex digest of the exact UTF-8 prompt bytes."""
    if not isinstance(text, str) or not isinstance(digest, str):
        return False
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest() == digest
    except UnicodeEncodeError:
        return False
