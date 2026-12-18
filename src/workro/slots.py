"""Host-wide, flock-backed capacity slots and shared snapshot under the config directory.

Each live dispatch holds one exclusively locked slot file under
``<config_dir>/capacity/`` containing its fenced dispatch key, placement, lane,
and plane. Liveness is defined solely by the kernel ``flock`` on the slot's
open file description:

- There is no TTL, sweep, PID check, or heartbeat.
- Passing ``slot.fd`` via ``pass_fds`` keeps the slot held for as long as any
  inheriting process remains alive; closing the parent's FD releases only the
  parent's reference (never ``LOCK_UN``).
- A slot file whose lock nobody holds is ignored by :func:`snapshot` and
  removed on the next :func:`take`.
- :func:`take` executes reading held slots, checking all caps from that same
  data, and taking the new slot lock inside one critical section guarded by
  :func:`workro.host_reservations._host_lock`, and releases the host lock
  before returning.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple, Union

from .host_reservations import DEFAULT_LOCK_TIMEOUT_S, HostReservationError, _host_lock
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


class Slot:
    """Handle for a live, exclusively flocked capacity slot.

    Use as a context manager (``with take(...) as slot:``) or call :meth:`close`.
    Pass ``slot.fd`` via ``pass_fds`` to hand ownership to a child process;
    closing the parent's handle closes only the parent's FD and leaves the lock
    held while any inheriting holder remains alive.
    """

    def __init__(
        self,
        *,
        fd: int,
        path: Path,
        cfg_dir: Path,
        cap_dir: Path,
        filename: str,
        dev: int,
        ino: int,
        key: str,
        placement: str,
        lane: str,
        plane: str,
    ) -> None:
        self._fd: Optional[int] = fd
        self._path = path
        self._cfg_dir = cfg_dir
        self._cap_dir = cap_dir
        self._filename = filename
        self._dev = dev
        self._ino = ino
        self.key = key
        self.placement = placement
        self.lane = lane
        self.plane = plane

    @property
    def path(self) -> Path:
        return self._path

    @property
    def closed(self) -> bool:
        return self._fd is None

    @property
    def fd(self) -> int:
        if self._fd is None:
            raise SlotError("slot is already closed", code="slot_closed")
        return self._fd

    @property
    def pass_fds(self) -> Tuple[int, ...]:
        return (self.fd,)

    def close(self) -> None:
        """Close this process's slot FD without calling LOCK_UN.

        If no child process still holds the open file description, performs a
        best-effort non-blocking cleanup of the unlocked file under the host
        lock. Any remaining stale file is ignored by :func:`snapshot` and
        removed on the next :func:`take`.
        """
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            os.close(fd)
        finally:
            self._try_unlink_if_unheld()

    def _try_unlink_if_unheld(self) -> None:
        try:
            with _host_lock(self._cfg_dir, 0.0):
                dir_fd = _open_capacity_dir_fd(self._cap_dir)
                try:
                    _unlink_if_same_inode_unheld(dir_fd, self._filename, self._dev, self._ino)
                finally:
                    os.close(dir_fd)
        except (HostReservationError, SlotError, OSError):
            # The FD is already closed; any leftover unlocked file is harmless
            # and will be removed on the next take().
            pass

    def __enter__(self) -> Slot:
        if self._fd is None:
            raise SlotError("slot is already closed", code="slot_closed")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        fd = getattr(self, "_fd", None)
        if fd is not None:
            self._fd = None
            try:
                os.close(fd)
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


def _resolve_validated_config_dir(config_dir: Optional[Union[str, Path]], *, create: bool) -> Path:
    raw = resolve_config_dir(config_dir)
    if ".." in raw.parts:
        raise SlotError("config_dir must not contain '..'", code="config_dir_invalid")
    abs_path = Path(os.path.abspath(os.fspath(raw)))
    if os.path.lexists(abs_path):
        if os.path.islink(abs_path) or not os.path.isdir(abs_path):
            raise SlotError("config_dir must be a real directory", code="config_dir_invalid")
    elif create:
        try:
            os.makedirs(abs_path, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise SlotError(f"cannot create config_dir: {exc}", code="config_dir_invalid") from exc
        if os.path.islink(abs_path) or not os.path.isdir(abs_path):
            raise SlotError("config_dir must be a real directory", code="config_dir_invalid")
        try:
            os.chmod(abs_path, 0o700)
        except OSError as exc:
            raise SlotError(f"cannot set permissions on config_dir: {exc}", code="config_dir_invalid") from exc
    return abs_path


def _resolve_validated_capacity_dir(cfg_dir: Path, *, create: bool) -> Path:
    """Resolve under the host lock, repairing a private directory left by mkdir."""
    cap_dir = cfg_dir / CAPACITY_DIRNAME
    try:
        try:
            mode = cap_dir.lstat().st_mode
        except FileNotFoundError:
            if not create:
                return cap_dir
            try:
                os.mkdir(cap_dir, 0o700)
            except FileExistsError:
                pass
            mode = cap_dir.lstat().st_mode
    except OSError as exc:
        raise SlotError(f"cannot prepare capacity_dir: {exc}", code="capacity_dir_invalid") from exc
    if not stat.S_ISDIR(mode):
        raise SlotError("capacity_dir must be a real directory", code="capacity_dir_invalid")
    permissions = stat.S_IMODE(mode)
    if permissions != 0o700 and (permissions & ~0o700) == 0:
        try:
            os.chmod(cap_dir, 0o700, follow_symlinks=False)
        except (OSError, NotImplementedError) as exc:
            raise SlotError(f"cannot repair capacity_dir permissions: {exc}", code="capacity_dir_invalid") from exc
    return cap_dir


def _open_capacity_dir_fd(cap_dir: Path) -> int:
    try:
        return os.open(cap_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SlotError(f"cannot open capacity_dir: {exc}", code="capacity_dir_invalid") from exc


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


def _unlink_if_same_inode_unheld(dir_fd: int, filename: str, expected_dev: int, expected_ino: int) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        probe_fd = os.open(filename, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    try:
        st = os.fstat(probe_fd)
        if not stat.S_ISREG(st.st_mode):
            return
        if st.st_dev != expected_dev or st.st_ino != expected_ino:
            return
        if not _flock_nonblocking(probe_fd):
            return
        try:
            os.unlink(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(probe_fd)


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
        probe_fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise SlotError(f"invalid slot entry {name!r}", code="capacity_dir_invalid") from exc
        raise SlotError(f"cannot open slot entry {name!r}: {exc}", code="capacity_dir_invalid") from exc

    try:
        st = os.fstat(probe_fd)
        if not stat.S_ISREG(st.st_mode):
            raise SlotError(f"slot entry {name!r} must be a regular file", code="capacity_dir_invalid")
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
    finally:
        os.close(probe_fd)


def _scan_slots_locked(cap_dir: Path, *, prune_stale: bool) -> SlotSnapshot:
    """Scan all ``*.slot`` files under ``cap_dir`` while holding ``_host_lock``.

    Because ``_host_lock`` blocks all new slot acquisitions while live holders
    may exit concurrently, the held set is monotonically non-increasing during
    the scan. Re-probing the surviving candidates until two consecutive passes
    observe the exact same set yields a true point-in-time snapshot at the
    boundary between the final two passes.
    """
    dir_fd = _open_capacity_dir_fd(cap_dir)
    try:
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
                held = verified
                break
            held = verified
    finally:
        os.close(dir_fd)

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
        derived_plane = _plane_of(pl)
        pn = derived_plane if derived_plane in PLANES else meta["plane"]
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
    cap_dir: Path,
    filename: str,
    payload: bytes,
    rollback: ExitStack,
) -> Tuple[int, os.stat_result]:
    """Publish a locked inode, with its FD owned by the caller's rollback stack."""
    if len(payload) > _MAX_SLOT_BYTES:
        raise SlotError(
            f"slot metadata exceeds maximum size ({len(payload)} > {_MAX_SLOT_BYTES} bytes)",
            code="invalid_slot_input",
        )
    tmp_name = f"{_STAGING_PREFIX}{os.getpid()}-{os.urandom(8).hex()}{_STAGING_SUFFIX}"

    dir_fd = _open_capacity_dir_fd(cap_dir)
    tmp_created = False
    published = False
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
        try:
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            tmp_created = True
            rollback.callback(os.close, fd)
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
            st = os.fstat(fd)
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
        return fd, st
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
        os.close(dir_fd)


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
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    lpath = Path(limits_path) if limits_path is not None else (cfg_dir / "limits.json")
    try:
        limits_doc = read_config_object(lpath)
    except ConfigFileError as exc:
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
    cfg_dir = _resolve_validated_config_dir(config_dir, create=False)
    if not os.path.lexists(cfg_dir):
        return SlotSnapshot(total=0, placement={}, lane={}, plane={}, keys=frozenset())

    try:
        with _host_lock(cfg_dir, DEFAULT_LOCK_TIMEOUT_S):
            cap_dir = _resolve_validated_capacity_dir(cfg_dir, create=False)
            if not os.path.lexists(cap_dir):
                return SlotSnapshot(total=0, placement={}, lane={}, plane={}, keys=frozenset())
            return _scan_slots_locked(cap_dir, prune_stale=False)
    except HostReservationError as exc:
        raise SlotError(str(exc), code=exc.code) from exc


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

    An explicit plane must match the derived plane for canonical placements.
    """
    validated_key = _validate_token(key, "key")
    validated_placement = _validate_token(placement, "placement")
    validated_lane = _validate_token(lane, "lane")
    derived_plane = _plane_of(validated_placement)
    eff_plane = _validate_token(derived_plane if plane is None else plane, "plane")
    if derived_plane in PLANES and eff_plane != derived_plane:
        raise SlotError("plane does not match placement", code="invalid_slot_input")
    payload = _encode_slot_metadata(
        key=validated_key,
        placement=validated_placement,
        lane=validated_lane,
        plane=eff_plane,
    )

    if caps is not None and limits_path is not None:
        raise SlotError("cannot specify both caps and limits_path", code="invalid_slot_input")
    from_limits = caps is None
    eff_caps = load_caps(config_dir=config_dir, limits_path=limits_path) if from_limits else _normalize_caps(caps)
    cfg_dir = _resolve_validated_config_dir(config_dir, create=True)
    filename = _slot_filename(validated_key)

    try:
        with ExitStack() as rollback:
            with _host_lock(cfg_dir, DEFAULT_LOCK_TIMEOUT_S):
                cap_dir = _resolve_validated_capacity_dir(cfg_dir, create=True)
                snap = _scan_slots_locked(cap_dir, prune_stale=True)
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
                    fd, st = _create_and_lock_slot(cap_dir, filename, payload, rollback)
                except BaseException:
                    rollback.close()
                    raise
            slot = Slot(
                fd=fd,
                path=cap_dir / filename,
                cfg_dir=cfg_dir,
                cap_dir=cap_dir,
                filename=filename,
                dev=st.st_dev,
                ino=st.st_ino,
                key=validated_key,
                placement=validated_placement,
                lane=validated_lane,
                plane=eff_plane,
            )
            rollback.pop_all()
            return slot
    except HostReservationError as exc:
        raise SlotError(str(exc), code=exc.code) from exc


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
