"""VM-plane circuit breaker with fcntl locking and atomic state persistence (Python 3.9+ stdlib only)."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from . import sys_io

VM_PLANE = "vm"
_BREAKER_NUM_RE = re.compile(r"^[0-9]{1,18}$")
_BREAKER_TS_RE = re.compile(r"^[0-9]{1,18}(?: [0-9]{1,18})*$")
_BREAKER_RC_MAP = {0: "ok", 2: "abort", 3: "skip_account", 4: "skip_account"}
_BREAKER_LOCK_POLL_S = 0.01
_BREAKER_LOCK_BUSY_ERRNOS = frozenset({errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK})
_DEFAULT_MAX_TIMEOUT_S = 3600.0
_MISSING = object()


def _vm_attr(name: str, default: Any = _MISSING) -> Any:
    """Resolve a symbol through ``workro.vm_adapter`` when loaded so monkeypatches apply."""
    adapter_mod = sys.modules.get(f"{__package__}.vm_adapter" if __package__ else "workro.vm_adapter")
    if default is _MISSING:
        default = globals().get(name, _MISSING)
    if adapter_mod is not None:
        val = getattr(adapter_mod, name, _MISSING)
        if val is not _MISSING:
            orig = _LOCAL_DEFAULTS.get(name, _MISSING)
            if orig is not _MISSING and val is orig and default is not orig:
                return default
            return val
    if default is _MISSING:
        from . import vm_adapter as adapter_mod
        return getattr(adapter_mod, name)
    return default


def _default_clean_token(v: Any, allow_dash: bool = False) -> bool:
    return (
        type(v) is str
        and bool(v)
        and v == v.strip()
        and (allow_dash or not v.startswith("-"))
        and not any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in v)
    )


def _default_valid_timeout(v: Any) -> bool:
    if type(v) not in (int, float):
        return False
    try:
        val = float(v)
    except OverflowError:
        return False
    return math.isfinite(val) and 0 < val <= _DEFAULT_MAX_TIMEOUT_S


@dataclass(frozen=True)
class PlaneBreakerStatus:
    plane: str
    open: bool
    allow_routing: bool
    global_abort: bool = False
    reason: str = "ok"
    classification: Optional[str] = None
    tripped_by_rc: Optional[int] = None


def _plane_of_placement(placement: Any) -> str:
    if not isinstance(placement, str) or not placement:
        return ""
    if placement == "local" or placement.startswith("local_"):
        return "local"
    low = placement.lower()
    for name in ("cloud", "vm", "remote"):
        if name in low:
            return name
    return low


def _validate_state_base(path: Union[str, Path]) -> str:
    os_mod = _vm_attr("os")
    stat_mod = _vm_attr("stat")
    path_cls = _vm_attr("Path")
    raw = os_mod.fspath(path)
    if type(raw) is not str or not raw or "\x00" in raw or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("state_base must be a clean non-empty path")
    if not os_mod.path.isabs(raw) or ".." in path_cls(raw).parts or raw.rstrip("/") == "":
        raise ValueError("state_base must be a non-root absolute path without '..'")
    clean = raw.rstrip("/")
    if os_mod.path.lexists(clean):
        st = os_mod.lstat(clean)
        if not stat_mod.S_ISDIR(st.st_mode):
            raise ValueError("state_base must be a real directory, not a symlink or file")
    return clean


class VMPlaneBreaker:
    """Inlined stdlib Python VM-plane circuit breaker using fcntl locking and 2-line state file.

    rc 5 from the VM provider trips the VM-plane breaker only; other planes (cloud, remote, local)
    continue routing, and no global abort (no exit 23) is ever raised.
    """

    def __init__(
        self,
        *,
        state_base: Union[str, Path],
        breaker_script: Optional[Union[str, Path]] = None,
        window_s: int = 600,
        threshold: int = 1,
        cooldown_s: int = 300,
        lock_name: str = "vm-plane-breaker",
        timeout: float = 15.0,
    ):
        del breaker_script
        os_mod = _vm_attr("os")
        path_cls = _vm_attr("Path")
        self.state_base = _vm_attr("_validate_state_base")(state_base)
        self.vm_state = os_mod.path.join(self.state_base, "vm")
        os_mod.makedirs(self.state_base, mode=0o700, exist_ok=True)
        os_mod.makedirs(self.vm_state, mode=0o700, exist_ok=True)
        for name, val in (("window_s", window_s), ("threshold", threshold), ("cooldown_s", cooldown_s)):
            if type(val) is not int or val < 1:
                raise ValueError(f"{name} must be an int >= 1")
        if not _vm_attr("_clean_token", _default_clean_token)(lock_name):
            raise ValueError("lock_name must be a clean non-empty token")
        if not _vm_attr("_valid_timeout", _default_valid_timeout)(timeout):
            raise ValueError("timeout must be a finite number in (0, 3600]")
        self.window_s = window_s
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self.lock_name = lock_name
        self.timeout = float(timeout)
        self.state_file = path_cls(self.vm_state) / "vm-plane-breaker.state"
        self._lock_dir = path_cls(self.vm_state) / "locks"
        self._lock_file = self._lock_dir / f"{self.lock_name}.lock"

    @contextmanager
    def _locked(self):
        os_mod = _vm_attr("os")
        stat_mod = _vm_attr("stat")
        time_mod = _vm_attr("time")
        fcntl_mod = _vm_attr("fcntl")
        poll_s = _vm_attr("_BREAKER_LOCK_POLL_S")
        busy_errnos = _vm_attr("_BREAKER_LOCK_BUSY_ERRNOS")
        fd: Optional[int] = None
        locked = False
        try:
            if os_mod.path.islink(self._lock_dir):
                raise OSError("breaker lock dir is symlink")
            os_mod.makedirs(self._lock_dir, mode=0o700, exist_ok=True)
            flags = os_mod.O_CREAT | os_mod.O_RDWR | getattr(os_mod, "O_NOFOLLOW", 0)
            fd = os_mod.open(str(self._lock_file), flags, 0o600)
            if not stat_mod.S_ISREG(os_mod.fstat(fd).st_mode):
                raise OSError("breaker lock is not a regular file")
            deadline = time_mod.monotonic() + self.timeout
            while True:
                try:
                    fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                    locked = True
                    break
                except (BlockingIOError, InterruptedError) as exc:
                    now = time_mod.monotonic()
                    if now >= deadline:
                        raise TimeoutError("breaker lock acquisition timed out") from exc
                    time_mod.sleep(min(poll_s, deadline - now))
                except OSError as exc:
                    if exc.errno in busy_errnos:
                        now = time_mod.monotonic()
                        if now >= deadline:
                            raise TimeoutError("breaker lock acquisition timed out") from exc
                        time_mod.sleep(min(poll_s, deadline - now))
                        continue
                    raise
            yield
        finally:
            if fd is not None:
                try:
                    if locked:
                        try:
                            fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
                        except OSError:
                            pass
                finally:
                    os_mod.close(fd)

    def _read_state(self) -> Optional[Tuple[int, List[int]]]:
        os_mod = _vm_attr("os")
        stat_mod = _vm_attr("stat")
        num_re = _vm_attr("_BREAKER_NUM_RE")
        ts_re = _vm_attr("_BREAKER_TS_RE")
        try:
            st = os_mod.lstat(self.state_file)
        except FileNotFoundError:
            return 0, []
        except OSError:
            return None
        if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
            return None
        if not os_mod.access(self.state_file, os_mod.R_OK | os_mod.W_OK):
            return None
        try:
            fd = os_mod.open(str(self.state_file), os_mod.O_RDONLY | getattr(os_mod, "O_NOFOLLOW", 0))
            try:
                if not stat_mod.S_ISREG(os_mod.fstat(fd).st_mode):
                    return None
                raw = os_mod.read(fd, 65537)
            finally:
                os_mod.close(fd)
        except OSError:
            return None
        if len(raw) > 65536 or not raw.endswith(b"\n"):
            return None
        parts = raw.split(b"\n")
        if len(parts) != 3 or parts[2] != b"":
            return None
        try:
            l1 = parts[0].decode("ascii")
            l2 = parts[1].decode("ascii")
        except UnicodeDecodeError:
            return None
        if not num_re.match(l1):
            return None
        if l2 and not ts_re.match(l2):
            return None
        return int(l1), ([int(t) for t in l2.split(" ")] if l2 else [])

    def _write_state(self, open_until: int, ts_list: Sequence[int]) -> bool:
        os_mod = _vm_attr("os")
        if os_mod.path.islink(self.state_file) or os_mod.path.isdir(self.state_file):
            return False
        payload = f"{open_until}\n{' '.join(str(t) for t in ts_list)}\n".encode("ascii")
        try:
            _vm_attr("sys_io").atomic_write_bytes(
                self.state_file,
                payload,
                mode=0o600,
                mkdir=False,
                dir_fsync=True,
            )
            return True
        except OSError:
            return False

    @staticmethod
    def _status_from_open(open_until: int, ts: int) -> PlaneBreakerStatus:
        vm_plane = _vm_attr("VM_PLANE")
        status_cls = _vm_attr("PlaneBreakerStatus")
        if open_until > 0 and ts < open_until:
            return status_cls(
                plane=vm_plane, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_open"
            )
        return status_cls(plane=vm_plane, open=False, allow_routing=True, global_abort=False, reason="ok")

    def classify_rc(self, rc: int) -> str:
        if type(rc) is not int:
            return "env_fail"
        return _vm_attr("_BREAKER_RC_MAP").get(rc, "env_fail")

    def check(self, plane: str = VM_PLANE, *, now: Optional[int] = None, dry_run: bool = False) -> PlaneBreakerStatus:
        vm_plane = _vm_attr("VM_PLANE")
        status_cls = _vm_attr("PlaneBreakerStatus")
        os_mod = _vm_attr("os")
        time_mod = _vm_attr("time")
        if plane != vm_plane:
            return status_cls(plane=plane, open=False, allow_routing=True, global_abort=False, reason="ok")
        if dry_run and not os_mod.path.lexists(self.state_file):
            return status_cls(plane=vm_plane, open=False, allow_routing=True, global_abort=False, reason="ok")
        ts = int(time_mod.time()) if now is None else int(now)
        try:
            with self._locked():
                parsed = self._read_state()
                if parsed is None:
                    return status_cls(
                        plane=vm_plane, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_error"
                    )
                open_until, _ = parsed
                if open_until > 0:
                    if ts < open_until:
                        return self._status_from_open(open_until, ts)
                    if not dry_run and not self._write_state(0, ()):
                        return status_cls(
                            plane=vm_plane, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_error"
                        )
                return status_cls(plane=vm_plane, open=False, allow_routing=True, global_abort=False, reason="ok")
        except OSError:
            return status_cls(
                plane=vm_plane, open=True, allow_routing=False, global_abort=False, reason="vm_plane_breaker_error"
            )

    def record_provider_rc(self, rc: int, *, now: Optional[int] = None) -> PlaneBreakerStatus:
        vm_plane = _vm_attr("VM_PLANE")
        status_cls = _vm_attr("PlaneBreakerStatus")
        time_mod = _vm_attr("time")
        ts = int(time_mod.time()) if now is None else int(now)
        cls = self.classify_rc(rc)
        if cls == "ok":
            if self.state_file.is_file() and not self.state_file.is_symlink():
                try:
                    with self._locked():
                        parsed = self._read_state()
                        if parsed is not None and parsed[1]:
                            self._write_state(parsed[0], ())
                except OSError:
                    return status_cls(
                        plane=vm_plane, open=True, allow_routing=False,
                        global_abort=False, reason="vm_plane_breaker_error", classification="ok", tripped_by_rc=None,
                    )
            st = self.check(vm_plane, now=ts, dry_run=True)
            return status_cls(
                plane=vm_plane, open=st.open, allow_routing=st.allow_routing,
                global_abort=False, reason=st.reason, classification="ok", tripped_by_rc=None,
            )
        if cls == "env_fail":
            try:
                with self._locked():
                    parsed = self._read_state()
                    if parsed is None:
                        return status_cls(
                            plane=vm_plane, open=True, allow_routing=False, global_abort=False,
                            reason="vm_plane_breaker_error", classification="env_fail", tripped_by_rc=rc,
                        )
                    open_until, ts_list = parsed
                    ou = open_until if open_until > ts else 0
                    kept = [t for t in ts_list if max(0, ts - t) < self.window_s]
                    kept.append(ts)
                    if len(kept) >= self.threshold:
                        ou = max(ou, ts + self.cooldown_s)
                    if not self._write_state(ou, kept):
                        return status_cls(
                            plane=vm_plane, open=True, allow_routing=False, global_abort=False,
                            reason="vm_plane_breaker_error", classification="env_fail", tripped_by_rc=rc,
                        )
                    st = self._status_from_open(ou, ts)
                    return status_cls(
                        plane=vm_plane, open=st.open, allow_routing=st.allow_routing, global_abort=False,
                        reason=st.reason, classification="env_fail", tripped_by_rc=(rc if st.open else None),
                    )
            except OSError:
                return status_cls(
                    plane=vm_plane, open=True, allow_routing=False, global_abort=False,
                    reason="vm_plane_breaker_error", classification="env_fail", tripped_by_rc=rc,
                )
        st = self.check(vm_plane, now=ts, dry_run=True)
        return status_cls(
            plane=vm_plane, open=st.open, allow_routing=st.allow_routing,
            global_abort=False, reason=st.reason, classification=cls, tripped_by_rc=None,
        )

    def can_route_plane(self, plane: str, *, now: Optional[int] = None) -> bool:
        return self.check(plane, now=now).allow_routing

    def filter_routable_lanes(
        self,
        lanes: Iterable[Mapping[str, Any]],
        *,
        now: Optional[int] = None,
    ) -> Tuple[List[Mapping[str, Any]], List[Dict[str, str]]]:
        """Filter out VM-plane lanes when the VM breaker is open; other planes keep routing."""
        vm_plane = _vm_attr("VM_PLANE")
        plane_fn = _vm_attr("_plane_of_placement")
        vm_status = self.check(vm_plane, now=now)
        routable: List[Mapping[str, Any]] = []
        skipped: List[Dict[str, str]] = []
        for lane in lanes:
            plane = plane_fn(lane.get("placement")) if isinstance(lane, Mapping) else ""
            if plane == vm_plane and not vm_status.allow_routing:
                skipped.append({
                    "lane_id": str(lane.get("id") or ""),
                    "plane": vm_plane,
                    "reason": vm_status.reason,
                })
            else:
                routable.append(lane)
        return routable, skipped


__all__ = [
    "PlaneBreakerStatus",
    "VMPlaneBreaker",
    "VM_PLANE",
    "_BREAKER_LOCK_BUSY_ERRNOS",
    "_BREAKER_LOCK_POLL_S",
    "_BREAKER_NUM_RE",
    "_BREAKER_RC_MAP",
    "_BREAKER_TS_RE",
    "_plane_of_placement",
    "_validate_state_base",
]

_LOCAL_DEFAULTS: Dict[str, Any] = {
    **{name: globals()[name] for name in __all__},
    "Path": Path,
    "errno": errno,
    "fcntl": fcntl,
    "os": os,
    "re": re,
    "stat": stat,
    "sys_io": sys_io,
    "time": time,
}
