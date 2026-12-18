"""Host-wide, flock-backed capacity slots and shared snapshot under the config directory.

Each live dispatch holds one exclusively locked slot file under
``<config_dir>/capacity/`` containing its fenced dispatch key, placement, lane,
and plane. Liveness is defined solely by the kernel ``flock`` on the slot's
open file description:

- There is no TTL, sweep, PID check, or heartbeat.
- Passing a slot descriptor via ``pass_fds`` keeps the slot held for as long as
  any inheriting process remains alive; closing the parent's FD releases only
  the parent's reference (never ``LOCK_UN``).
- A slot file whose lock nobody holds is ignored by :func:`snapshot` and
  removed on the next :func:`take`.
- :func:`take` executes reading held slots, checking all caps from that same
  data, and taking the new slot lock inside one critical section guarded by
  the same host lock file as :mod:`workro.host_reservations`, and releases it
  before returning.

NFS home directories are out of scope (``flock`` may degrade to ``fcntl``
locks there). Callers that fork without exec while holding a slot are covered
only by the after-fork hook, which closes module-owned descriptors in the
child without unlocking them. Caller-owned duplicates are not tracked.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import RLock
import time
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Set, Tuple, Union

from .host_reservations import DEFAULT_LOCK_TIMEOUT_S, LOCK_FILENAME, _LOCK_POLL_INTERVAL_S
from .policy import ConfigFileError, read_config_object, resolve_config_dir
from .readings import _extract_limit_number
from .route import (
    LANE_INFLIGHT_CAP_KEY,
    PLANES,
    _parse_inflight_cap_map,
    _parse_plane_caps,
    _plane_of,
)
from .schema import unique_object

CAPACITY_DIRNAME = "capacity"
SLOT_SUFFIX = ".slot"
PLACEMENT_INFLIGHT_CAP_KEY = "max_inflight_dispatches_by_placement"
TOTAL_INFLIGHT_CAP_KEY = "max_inflight_dispatches"

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_SLOT_BYTES = 16384
_SLOT_METADATA_KEYS = frozenset({"key", "placement", "lane", "plane"})
_STAGING_PREFIX = ".tmp-"
_STAGING_SUFFIX = ".slot.tmp"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FD_GUARD = RLock()
_OPEN_FDS: Set[_OwnedFD] = set()


class SlotError(ValueError):
    """Fail-closed error raised when slot inputs, locks, or capacity state are invalid."""

    def __init__(self, message: str, *, code: str = "slot_error") -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if code not in message else message)


class SlotRefused(SlotError):
    """Raised when a slot cannot be taken due to a duplicate live key or a reached cap."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        key: str,
        cap_kind: Optional[str] = None,
        cap_target: Optional[str] = None,
        cap: Optional[int] = None,
        current: Optional[int] = None,
    ) -> None:
        self.key = key
        self.cap_kind = cap_kind
        self.cap_target = cap_target
        self.cap = cap
        self.current = current
        super().__init__(message, code=code)


@dataclass(frozen=True)
class SlotCaps:
    """Capacity limits checked atomically during :func:`take`."""

    total: Optional[int] = None
    placement: Mapping[str, int] = field(default_factory=dict)
    lane: Mapping[str, int] = field(default_factory=dict)
    plane: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class SlotSnapshot:
    """Point-in-time counts of currently locked slots across the host capacity dir."""

    total: int
    placement: Dict[str, int]
    lane: Dict[str, int]
    plane: Dict[str, int]
    keys: FrozenSet[str] = frozenset()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "placement": dict(self.placement),
            "lane": dict(self.lane),
            "plane": dict(self.plane),
        }


class _OwnedFD:
    """Track descriptors across open, close and Python's fork callbacks."""

    def __init__(self, path: Union[str, Path], flags: int, mode: int = 0o777, *, dir_fd: Optional[int] = None) -> None:
        with _FD_GUARD:
            self.fd: Optional[int] = os.open(path, flags, mode, dir_fd=dir_fd)
            _OPEN_FDS.add(self)

    def fileno(self) -> int:
        if self.fd is None:
            raise SlotError("descriptor is already closed", code="slot_closed")
        return self.fd

    def close(self) -> None:
        with _FD_GUARD:
            if self.fd is not None:
                fd, self.fd = self.fd, None
                _OPEN_FDS.remove(self)
                os.close(fd)

    def __enter__(self) -> _OwnedFD:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _close_after_fork() -> None:
    try:
        for owned in tuple(_OPEN_FDS):
            try:
                owned.close()
            except OSError:
                pass
    finally:
        _FD_GUARD.release()


os.register_at_fork(
    before=_FD_GUARD.acquire,
    after_in_parent=_FD_GUARD.release,
    after_in_child=_close_after_fork,
)


class Slot:
    """Handle for a live, exclusively flocked capacity slot.

    Use as a context manager (``with take(...) as slot:``) or call :meth:`close`.
    Use ``slot.pass_fds`` with a live handle, or :meth:`dup_fd` to hand over an
    independently owned descriptor. Closing the parent's handle leaves the
    lock held while any holder of an inherited or duplicated FD remains alive.
    """

    def __init__(
        self,
        *,
        fd: _OwnedFD,
        path: Path,
        key: str,
        placement: str,
        lane: str,
        plane: str,
    ) -> None:
        self._owned_fd = fd
        self._path = path
        self.key = key
        self.placement = placement
        self.lane = lane
        self.plane = plane

    @property
    def path(self) -> Path:
        return self._path

    @property
    def closed(self) -> bool:
        return self._owned_fd.fd is None

    @property
    def fd(self) -> int:
        """Borrow the descriptor for as long as this handle stays open."""
        return self._owned_fd.fileno()

    @property
    def pass_fds(self) -> Tuple[int, ...]:
        return (self.fd,)

    def dup_fd(self) -> int:
        """Return a non-inheritable duplicate that the caller must close.

        It survives this handle closing and may be used with ``pass_fds``.
        Unlike the borrowed FD, it is not closed by the module after a fork.
        """
        with _FD_GUARD:
            return os.dup(self.fd)

    def close(self) -> None:
        """Close this slot FD without unlocking; the next take prunes stale files."""
        self._owned_fd.close()

    def __enter__(self) -> Slot:
        if self.closed:
            raise SlotError("slot is already closed", code="slot_closed")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        owned = getattr(self, "_owned_fd", None)
        if owned is not None:
            try:
                owned.close()
            except OSError:
                pass


# ---------- Validation Helpers ----------


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_canonical_token(val: Any) -> bool:
    if not (
        isinstance(val, str)
        and bool(val)
        and val == val.strip()
        and _CONTROL_CHAR_RE.search(val) is None
    ):
        return False
    try:
        val.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant: {token!r}")


def _validate_token(val: Any, name: str) -> str:
    if not _is_canonical_token(val):
        raise SlotError(f"{name} must be a canonical non-empty string", code="invalid_slot_input")
    return val


def _validate_cap_map(raw: Any, name: str) -> Dict[str, int]:
    if not isinstance(raw, Mapping):
        raise SlotError(f"{name} caps must be a mapping", code="invalid_caps")
    cleaned: Dict[str, int] = {}
    for k, v in raw.items():
        if not _is_canonical_token(k) or not _is_strict_int(v) or v < 0:
            raise SlotError(f"invalid {name} cap entry", code="invalid_caps")
        cleaned[k] = v
    return cleaned


def _normalize_caps(caps: SlotCaps) -> SlotCaps:
    if not isinstance(caps, SlotCaps):
        raise SlotError("caps must be a SlotCaps instance", code="invalid_caps")
    total = caps.total
    if total is not None and (not _is_strict_int(total) or total < 0):
        raise SlotError("total cap must be a non-negative integer", code="invalid_caps")
    return SlotCaps(
        total=total,
        placement=_validate_cap_map(caps.placement, "placement"),
        lane=_validate_cap_map(caps.lane, "lane"),
        plane=_validate_cap_map(caps.plane, "plane"),
    )


def _slot_filename(key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"{digest}{SLOT_SUFFIX}"


def _config_dir_path(config_dir: Optional[Union[str, Path]]) -> Path:
    raw = resolve_config_dir(config_dir)
    if ".." in raw.parts:
        raise SlotError("config_dir must not contain '..'", code="config_dir_invalid")
    return Path(os.path.abspath(raw))


@contextmanager
def _private_creation_mask() -> Iterator[None]:
    """Permit owner access during the creation syscall, never group or other access."""
    with _FD_GUARD:
        previous = os.umask(0o077)
        try:
            yield
        finally:
            os.umask(previous)


def _is_private(st: os.stat_result) -> bool:
    return st.st_uid == os.geteuid() and not st.st_mode & 0o077


def _open_directory(
    path: Union[str, Path],
    *,
    code: str,
    create: bool,
    dir_fd: Optional[int] = None,
    require_private: bool = True,
) -> Optional[_OwnedFD]:
    created = False
    try:
        try:
            owned = _OwnedFD(path, _DIR_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            if create:
                try:
                    with _private_creation_mask():
                        os.mkdir(path, 0o700, dir_fd=dir_fd)
                    created = True
                except FileExistsError:
                    pass
                owned = _OwnedFD(path, _DIR_FLAGS, dir_fd=dir_fd)
            else:
                return None
    except OSError as exc:
        raise SlotError(f"cannot open directory: {exc}", code=code) from exc

    try:
        if created or require_private:
            fd = owned.fileno()
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode) or not _is_private(st):
                raise SlotError("directory must be private and owned by the effective uid", code=code)
            if created:
                os.fchmod(fd, 0o700)
        return owned
    except BaseException as exc:
        owned.close()
        if isinstance(exc, OSError):
            raise SlotError(f"cannot validate private directory: {exc}", code=code) from exc
        raise


@contextmanager
def _open_capacity_dir(cfg_fd: int, *, create: bool) -> Iterator[Optional[int]]:
    owned = _open_directory(CAPACITY_DIRNAME, code="capacity_dir_invalid", create=create, dir_fd=cfg_fd)
    if owned is None:
        yield None
    else:
        with owned:
            yield owned.fileno()


@contextmanager
def _open_config_dir(path: Path, *, create: bool, operator_only: bool = False) -> Iterator[Optional[int]]:
    """Walk directories without following symlinks, pinning the config directory."""
    code = "config_dir_invalid"
    checkout_stat = None
    if operator_only:
        checkout = Path(__file__).resolve().parents[2]
        if (checkout / ".git").exists():
            checkout_stat = checkout.stat()

    with ExitStack() as opened:
        dir_fd = None
        parent = None
        for index, component in enumerate(path.parts):
            child = _open_directory(
                component, code=code, create=create and index > 0, dir_fd=dir_fd,
                require_private=index == len(path.parts) - 1,
            )
            if child is not None:
                opened.callback(child.close)
            if parent is not None:
                parent.close()
            if child is None:
                dir_fd = None
                break
            dir_fd = child.fileno()
            if checkout_stat is not None and os.path.samestat(os.fstat(dir_fd), checkout_stat):
                raise SlotError("limits cannot come from the checkout", code="limits_unreadable")
            parent = child
        yield dir_fd


@contextmanager
def _host_lock(cfg_fd: int, lock_timeout_s: float) -> Iterator[None]:
    """Take the reservations flock relative to the already validated config directory."""
    code = "reservation_lock_invalid"
    deadline = time.monotonic() + lock_timeout_s
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    created = False
    try:
        try:
            owned = _OwnedFD(LOCK_FILENAME, flags, dir_fd=cfg_fd)
        except FileNotFoundError:
            try:
                with _private_creation_mask():
                    owned = _OwnedFD(LOCK_FILENAME, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=cfg_fd)
                created = True
            except FileExistsError:
                owned = _OwnedFD(LOCK_FILENAME, flags, dir_fd=cfg_fd)
    except OSError as exc:
        raise SlotError("cannot open reservation lock", code=code) from exc
    with owned:
        fd = owned.fileno()
        try:
            _validate_lock_file(fd, code=code)
            if created:
                os.fchmod(fd, 0o600)
            while not _flock_nonblocking(fd):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SlotError("timed out acquiring reservation lock", code="reservation_lock_timeout")
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
        except OSError as exc:
            raise SlotError("cannot acquire reservation lock", code=code) from exc
        yield


# ---------- Low-Level Slot File Operations ----------


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write while writing slot metadata")
        written += n


def _read_bounded(fd: int, limit: int = _MAX_SLOT_BYTES) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = os.read(fd, limit + 1 - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise SlotError("slot metadata exceeds maximum size", code="slot_corrupt")
    return b"".join(chunks)


def _flock_nonblocking(fd: int) -> bool:
    """Attempt a non-blocking exclusive flock; return True if acquired, False if held."""
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except InterruptedError:
            continue
        except BlockingIOError:
            return False


def _encode_slot_metadata(*, key: str, placement: str, lane: str, plane: str) -> bytes:
    payload = (
        json.dumps(
            {"key": key, "placement": placement, "lane": lane, "plane": plane},
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    if len(payload) > _MAX_SLOT_BYTES:
        raise SlotError(
            f"slot metadata exceeds maximum size ({len(payload)} > {_MAX_SLOT_BYTES} bytes)",
            code="invalid_slot_input",
        )
    return payload


def _parse_slot_metadata(raw: bytes) -> Dict[str, str]:
    try:
        text = raw.decode("utf-8")
        doc = json.loads(text, object_pairs_hook=unique_object, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SlotError(f"corrupt slot metadata: {exc}", code="slot_corrupt") from exc
    if not isinstance(doc, dict) or set(doc.keys()) != _SLOT_METADATA_KEYS:
        raise SlotError("slot metadata has invalid schema", code="slot_corrupt")
    parsed: Dict[str, str] = {}
    for field_name in ("key", "placement", "lane", "plane"):
        val = doc.get(field_name)
        if not _is_canonical_token(val):
            raise SlotError(f"invalid {field_name!r} in slot metadata", code="slot_corrupt")
        parsed[field_name] = val
    return parsed


def _validate_lock_file(fd: int, *, code: str) -> os.stat_result:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or not _is_private(st):
        raise SlotError("lock must be a private regular file owned by the effective uid", code=code)
    return st


def _prune_orphan_staging_files(dir_fd: int, all_names: List[str]) -> None:
    """Remove leftover staging temp files from crashed takers while holding ``_host_lock``."""
    for name in all_names:
        if not (name.startswith(_STAGING_PREFIX) and name.endswith(_STAGING_SUFFIX)):
            continue
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SlotError(f"cannot stat staging entry {name!r}: {exc}", code="capacity_dir_invalid") from exc
        if not stat.S_ISREG(st.st_mode):
            continue
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SlotError(f"cannot remove stale staging file {name!r}: {exc}", code="capacity_dir_invalid") from exc


def _open_and_probe_slot(
    dir_fd: int,
    name: str,
    *,
    read_meta: bool,
    prune_stale: bool,
    expected_identity: Optional[Tuple[int, int]] = None,
) -> Optional[Tuple[int, int, Optional[Dict[str, str]]]]:
    """Probe one ``*.slot`` entry under ``_host_lock``.

    Returns ``(dev, ino, meta)`` when currently locked by a live holder, or
    ``None`` when absent or unlocked (unlinking unlocked files when
    ``prune_stale`` is True).
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        owned = _OwnedFD(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise SlotError(f"invalid slot entry {name!r}", code="capacity_dir_invalid") from exc
        raise SlotError(f"cannot open slot entry {name!r}: {exc}", code="capacity_dir_invalid") from exc

    with owned:
        probe_fd = owned.fileno()
        st = _validate_lock_file(probe_fd, code="capacity_dir_invalid")
        identity = (st.st_dev, st.st_ino)
        if expected_identity is not None and identity != expected_identity:
            return None
        try:
            acquired = _flock_nonblocking(probe_fd)
        except OSError as exc:
            raise SlotError(f"cannot probe slot lock {name!r}: {exc}", code="slot_lock_error") from exc
        if not acquired:
            meta = _parse_slot_metadata(_read_bounded(probe_fd)) if read_meta else None
            return (st.st_dev, st.st_ino, meta)
        if prune_stale:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise SlotError(f"cannot remove stale slot {name!r}: {exc}", code="capacity_dir_invalid") from exc
        return None


def _scan_slots_locked(dir_fd: int, *, prune_stale: bool) -> SlotSnapshot:
    """Scan all ``*.slot`` files on ``dir_fd`` while holding ``_host_lock``.

    Because ``_host_lock`` blocks all new slot acquisitions while live holders
    may exit concurrently, the held set is monotonically non-increasing during
    the scan. Re-probing the surviving candidates until two consecutive passes
    observe the exact same set yields a true point-in-time snapshot at the
    boundary between the final two passes.
    """
    all_names = sorted(os.listdir(dir_fd))
    if prune_stale:
        _prune_orphan_staging_files(dir_fd, all_names)
    names = [name for name in all_names if name.endswith(SLOT_SUFFIX)]

    held: List[Tuple[str, int, int, Dict[str, str]]] = []
    for name in names:
        probed = _open_and_probe_slot(dir_fd, name, read_meta=True, prune_stale=prune_stale)
        if probed is not None:
            dev, ino, meta = probed
            assert meta is not None
            held.append((name, dev, ino, meta))

    while held:
        verified: List[Tuple[str, int, int, Dict[str, str]]] = []
        for name, dev, ino, meta in held:
            probed = _open_and_probe_slot(
                dir_fd,
                name,
                read_meta=False,
                prune_stale=prune_stale,
                expected_identity=(dev, ino),
            )
            if probed is not None:
                verified.append((name, dev, ino, meta))
        if len(verified) == len(held):
            break
        held = verified

    by_placement: Dict[str, int] = {}
    by_lane: Dict[str, int] = {}
    by_plane: Dict[str, int] = {}
    held_keys = set()
    for _name, _dev, _ino, meta in held:
        key = meta["key"]
        if key in held_keys:
            raise SlotError("duplicate live slot file for fenced dispatch key", code="slot_corrupt")
        held_keys.add(key)
        pl = meta["placement"]
        ln = meta["lane"]
        pn = _plane_of(pl)
        if pn not in PLANES:
            raise SlotError("unknown placement plane in live slot metadata", code="slot_corrupt")
        by_placement[pl] = by_placement.get(pl, 0) + 1
        by_lane[ln] = by_lane.get(ln, 0) + 1
        by_plane[pn] = by_plane.get(pn, 0) + 1

    return SlotSnapshot(
        total=len(held),
        placement=dict(sorted(by_placement.items())),
        lane=dict(sorted(by_lane.items())),
        plane=dict(sorted(by_plane.items())),
        keys=frozenset(held_keys),
    )


def _check_duplicate_and_caps(
    snap: SlotSnapshot,
    *,
    key: str,
    placement: str,
    lane: str,
    plane: str,
    caps: SlotCaps,
    require_plane_cap: bool,
) -> None:
    if key in snap.keys:
        raise SlotRefused(
            f"fenced dispatch key {key!r} is already held",
            code="slot_already_held",
            key=key,
        )
    if caps.total is not None and snap.total >= caps.total:
        raise SlotRefused(
            f"total cap reached ({snap.total}/{caps.total})",
            code="total_cap_reached",
            key=key,
            cap_kind="total",
            cap_target=None,
            cap=caps.total,
            current=snap.total,
        )
    if require_plane_cap and plane not in caps.plane:
        raise SlotError(f"no configured plane cap for {plane!r}", code="plane_cap_unknown")
    if plane in caps.plane:
        cur_plane = snap.plane.get(plane, 0)
        if cur_plane >= caps.plane[plane]:
            raise SlotRefused(
                f"plane cap reached for {plane!r} ({cur_plane}/{caps.plane[plane]})",
                code="plane_cap_reached",
                key=key,
                cap_kind="plane",
                cap_target=plane,
                cap=caps.plane[plane],
                current=cur_plane,
            )
    if placement in caps.placement:
        cur_placement = snap.placement.get(placement, 0)
        if cur_placement >= caps.placement[placement]:
            raise SlotRefused(
                f"placement cap reached for {placement!r} ({cur_placement}/{caps.placement[placement]})",
                code="placement_cap_reached",
                key=key,
                cap_kind="placement",
                cap_target=placement,
                cap=caps.placement[placement],
                current=cur_placement,
            )
    if lane in caps.lane:
        cur_lane = snap.lane.get(lane, 0)
        if cur_lane >= caps.lane[lane]:
            raise SlotRefused(
                f"lane cap reached for {lane!r} ({cur_lane}/{caps.lane[lane]})",
                code="lane_cap_reached",
                key=key,
                cap_kind="lane",
                cap_target=lane,
                cap=caps.lane[lane],
                current=cur_lane,
            )


def _create_and_lock_slot(
    dir_fd: int,
    filename: str,
    payload: bytes,
    rollback: ExitStack,
) -> _OwnedFD:
    """Publish a locked inode, with its FD owned by the caller's rollback stack."""
    if len(payload) > _MAX_SLOT_BYTES:
        raise SlotError(
            f"slot metadata exceeds maximum size ({len(payload)} > {_MAX_SLOT_BYTES} bytes)",
            code="invalid_slot_input",
        )
    tmp_name = f"{_STAGING_PREFIX}{os.getpid()}-{os.urandom(8).hex()}{_STAGING_SUFFIX}"

    tmp_created = False
    published = False
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
        try:
            owned = _OwnedFD(tmp_name, flags, 0o600, dir_fd=dir_fd)
            tmp_created = True
            rollback.callback(owned.close)
            fd = owned.fileno()
            _validate_lock_file(fd, code="capacity_dir_invalid")
            os.fchmod(fd, 0o600)
        except OSError as exc:
            raise SlotError(f"cannot create slot file: {exc}", code="slot_create_failed") from exc

        try:
            if not _flock_nonblocking(fd):
                raise SlotError("cannot lock slot file: already locked", code="slot_lock_error")
        except OSError as exc:
            raise SlotError(f"cannot lock slot file: {exc}", code="slot_lock_error") from exc

        try:
            _write_all(fd, payload)
            os.fsync(fd)
        except OSError as exc:
            raise SlotError(f"cannot persist slot metadata: {exc}", code="slot_write_failed") from exc

        try:
            os.link(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            published = True
            os.unlink(tmp_name, dir_fd=dir_fd)
            tmp_created = False
        except OSError as exc:
            raise SlotError(f"cannot publish slot file: {exc}", code="slot_create_failed") from exc

        published = False
        return owned
    finally:
        if published:
            try:
                os.unlink(filename, dir_fd=dir_fd)
            except OSError:
                pass
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


# ---------- Public API ----------


def capacity_dir(config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the shared host capacity directory under the resolved config dir."""
    return resolve_config_dir(config_dir) / CAPACITY_DIRNAME


def slot_path(key: str, *, config_dir: Optional[Union[str, Path]] = None) -> Path:
    """Return the deterministic slot file path for a fenced dispatch key."""
    validated_key = _validate_token(key, "key")
    return capacity_dir(config_dir) / _slot_filename(validated_key)


def load_caps(
    *,
    config_dir: Optional[Union[str, Path]] = None,
    limits_path: Optional[Union[str, Path]] = None,
) -> SlotCaps:
    """Load total, placement, lane, and plane caps from ``limits.json``."""
    cfg_dir = _config_dir_path(config_dir)
    with _open_config_dir(cfg_dir, create=False, operator_only=limits_path is None) as cfg_fd:
        return _load_caps(cfg_fd, limits_path)


def _load_caps(cfg_fd: Optional[int], limits_path: Optional[Union[str, Path]]) -> SlotCaps:
    try:
        if limits_path is not None:
            limits_doc = read_config_object(limits_path)
        else:
            path = Path("limits.json")
            if cfg_fd is None:
                raise ConfigFileError("missing", path)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with _OwnedFD(path, flags, dir_fd=cfg_fd) as owned:
                fd = owned.fileno()
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ConfigFileError("not a regular file", path)
                with open(fd, encoding="utf-8", closefd=False) as stream:
                    limits_doc = json.load(stream, object_pairs_hook=unique_object)
                if not isinstance(limits_doc, dict):
                    raise ConfigFileError("must contain a JSON object", path)
    except (OSError, ValueError, RecursionError) as exc:
        raise SlotError(str(exc), code="limits_unreadable") from exc

    plane_caps, plane_err = _parse_plane_caps(limits_doc)
    if plane_err is not None or plane_caps is None:
        raise SlotError(plane_err or "invalid plane_caps in limits.json", code="invalid_caps")
    placement_caps, placement_ok = _parse_inflight_cap_map(limits_doc, PLACEMENT_INFLIGHT_CAP_KEY, min_val=1)
    lane_caps, lane_ok = _parse_inflight_cap_map(limits_doc, LANE_INFLIGHT_CAP_KEY, min_val=0)
    total_cap, total_ok = _extract_limit_number(limits_doc, (TOTAL_INFLIGHT_CAP_KEY,), sum(plane_caps.values()))
    if not placement_ok or not lane_ok or not total_ok or placement_caps is None or lane_caps is None:
        raise SlotError("invalid inflight caps in limits.json", code="invalid_caps")

    return SlotCaps(
        total=total_cap,
        placement=dict(placement_caps),
        lane=dict(lane_caps),
        plane=dict(plane_caps),
    )


def snapshot(*, config_dir: Optional[Union[str, Path]] = None) -> SlotSnapshot:
    """Count only held slots, deriving the plane for canonical placements."""
    with _open_config_dir(_config_dir_path(config_dir), create=False) as cfg_fd:
        if cfg_fd is not None:
            with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S):
                with _open_capacity_dir(cfg_fd, create=False) as cap_fd:
                    if cap_fd is not None:
                        return _scan_slots_locked(cap_fd, prune_stale=False)
    return SlotSnapshot(total=0, placement={}, lane={}, plane={}, keys=frozenset())


def take(
    key: str,
    *,
    placement: str,
    lane: str,
    plane: Optional[str] = None,
    caps: Optional[SlotCaps] = None,
    config_dir: Optional[Union[str, Path]] = None,
    limits_path: Optional[Union[str, Path]] = None,
) -> Slot:
    """Atomically read held slots, check all caps, and take one exclusive slot lock.

    Returns a context-managed :class:`Slot` with ``_host_lock`` already
    released. Raises :class:`SlotRefused` when the fenced dispatch key is
    already held or any cap is reached, and :class:`SlotError` on fail-closed
    errors.

    Placements must derive a known plane, and an explicit plane must match it.
    """
    validated_key = _validate_token(key, "key")
    validated_placement = _validate_token(placement, "placement")
    validated_lane = _validate_token(lane, "lane")
    derived_plane = _plane_of(validated_placement)
    from_limits = caps is None
    if derived_plane not in PLANES:
        code = "plane_cap_unknown" if from_limits else "invalid_slot_input"
        raise SlotError("placement does not derive a known plane", code=code)
    eff_plane = _validate_token(derived_plane if plane is None else plane, "plane")
    if eff_plane != derived_plane:
        raise SlotError("plane does not match placement", code="invalid_slot_input")
    payload = _encode_slot_metadata(
        key=validated_key,
        placement=validated_placement,
        lane=validated_lane,
        plane=eff_plane,
    )

    if caps is not None and limits_path is not None:
        raise SlotError("cannot specify both caps and limits_path", code="invalid_slot_input")
    eff_caps = _normalize_caps(caps) if caps is not None else None
    cfg_dir = _config_dir_path(config_dir)
    filename = _slot_filename(validated_key)
    operator_only = from_limits and limits_path is None
    if limits_path is not None:
        eff_caps = _load_caps(None, limits_path)

    with ExitStack() as rollback:
        with _open_config_dir(cfg_dir, create=not operator_only, operator_only=operator_only) as cfg_fd:
            if eff_caps is None:
                eff_caps = _load_caps(cfg_fd, limits_path)
            assert cfg_fd is not None
            with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S):
                with _open_capacity_dir(cfg_fd, create=True) as cap_fd:
                    assert cap_fd is not None
                    snap = _scan_slots_locked(cap_fd, prune_stale=True)
                    _check_duplicate_and_caps(
                        snap,
                        key=validated_key,
                        placement=validated_placement,
                        lane=validated_lane,
                        plane=eff_plane,
                        caps=eff_caps,
                        require_plane_cap=from_limits,
                    )
                    try:
                        owned = _create_and_lock_slot(cap_fd, filename, payload, rollback)
                    except BaseException:
                        rollback.close()
                        raise
        slot = Slot(
            fd=owned,
            path=cfg_dir / CAPACITY_DIRNAME / filename,
            key=validated_key,
            placement=validated_placement,
            lane=validated_lane,
            plane=eff_plane,
        )
        rollback.pop_all()
        return slot


__all__ = [
    "CAPACITY_DIRNAME",
    "PLACEMENT_INFLIGHT_CAP_KEY",
    "SLOT_SUFFIX",
    "TOTAL_INFLIGHT_CAP_KEY",
    "Slot",
    "SlotCaps",
    "SlotError",
    "SlotRefused",
    "SlotSnapshot",
    "capacity_dir",
    "load_caps",
    "slot_path",
    "snapshot",
    "take",
]
