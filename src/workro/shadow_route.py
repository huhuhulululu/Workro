"""Compatibility no-op shim after removing write-only shadow routing.

``workro.cli`` still enters ``deferred_shadow_after_lock`` around ledger
locking; this shim preserves that context manager without touching ``cli.py``.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Optional


@contextmanager
def deferred_shadow_after_lock(lock_cm: Any, *, state_dir: Optional[str] = None):
    """Hold ``lock_cm`` without performing any shadow routing."""
    with lock_cm:
        yield
