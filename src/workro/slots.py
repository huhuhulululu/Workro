"""Host-wide, flock-backed capacity slots and shared snapshot under the config directory.

Each live dispatch holds one locked slot file under
``<config_dir>/capacity/`` containing its fenced dispatch key, placement, lane,
and plane. Liveness is defined solely by the kernel ``flock`` on the slot's
open file description:

- There is no TTL, sweep, PID check, or heartbeat.
- Passing a slot descriptor via ``pass_fds`` keeps the slot held for as long as
  any inheriting process remains alive; closing the parent's FD releases only
  the parent's reference (never ``LOCK_UN``).
- A driver and its dispatch process share a lock through launch. Exclusive
  probes still see one occupied file if either process exits first.
- A slot file whose lock nobody holds is ignored by :func:`snapshot` and
  removed on the next :func:`take`.
- :func:`take` executes reading held slots, checking all caps from that same
  data, and taking the new slot lock inside one critical section guarded by
  the same host lock file as :mod:`workro.host_reservations`, and releases it
  before returning.

Optional per-host caps (``hosts`` in ``limits.json``) bound the seats of every
placement served from one physical host, including unsettled submissions in
registered ledgers after a slot's last owner exits, plus manual holds recorded in
``<config_dir>/capacity/host-holds.json`` for workers started outside the
engine. Each manual hold carries an expiry; expired holds stop counting and are
pruned under the same host lock.

The cap of every placement except ``local`` counts the same unsettled
submissions, so it holds across all runs of this machine. A placement with a
cap but no host takes a seat for its dispatch command only, checked against
that cap alone and left out of the shared total and plane counts.

NFS home directories are out of scope (``flock`` may degrade to ``fcntl``
locks there). Fork without exec is unsupported. A child that forks without
exec may keep a slot held until it exits.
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
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Tuple, Union

from .host_reservations import (
    DEFAULT_LOCK_TIMEOUT_S,
    LOCK_FILENAME,
    REGISTRY_FILENAME,
    HostReservationError,
    _LOCK_POLL_INTERVAL_S,
    _resolve_validated_config_dir,
    unsettled_submissions_locked,
)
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
HOSTS_KEY = "hosts"
HOLDS_FILENAME = "host-holds.json"
SLOT_KINDS = ("heavy", "light")
MAX_HOLD_TTL_S = 7 * 24 * 3600
MAX_HOLDS = 256
_MAX_HOLD_REF_LEN = 200
_MAX_HOLDS_BYTES = 262144
_HOLDS_TMP_PREFIX = ".host-holds-"
_HOLDS_TMP_SUFFIX = ".json.tmp"
_HOST_ENTRY_KEYS = frozenset({"placements", "max_total", "max_heavy"})
_HOLD_KEYS = frozenset({"id", "host", "kind", "ref", "created_at", "expires_at"})
_HOLD_ID_RE = re.compile(r"[0-9a-f]{16}")

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_SLOT_BYTES = 16384
_SLOT_METADATA_KEYS = frozenset({"key", "placement", "lane", "plane"})
# Slots written before host accounting carry no kind and count as heavy.
_SLOT_METADATA_KEYS_WITH_KIND = _SLOT_METADATA_KEYS | {"kind"}
_SLOT_METADATA_KEYS_WITH_SCOPE = _SLOT_METADATA_KEYS_WITH_KIND | {"scope"}
_STAGING_PREFIX = ".tmp-"
_STAGING_SUFFIX = ".slot.tmp"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# Config is traversed by name, so opening it need not require listing access.
_CONFIG_DIR_FLAGS = _DIR_FLAGS | getattr(os, "O_SEARCH", getattr(os, "O_PATH", 0))
_FD_GUARD = RLock()
_UNKNOWN = "unknown"
_occupancy_observation_hook: Optional[Callable[[], None]] = None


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
class HostCap:
    """Caps for one physical host serving one or more placements."""

    placements: Tuple[str, ...]
    total: int
    heavy: int


@dataclass(frozen=True)
class SlotCaps:
    """Capacity limits checked atomically during :func:`take`."""

    total: Optional[int] = None
    placement: Mapping[str, int] = field(default_factory=dict)
    lane: Mapping[str, int] = field(default_factory=dict)
    plane: Mapping[str, int] = field(default_factory=dict)
    hosts: Mapping[str, HostCap] = field(default_factory=dict)


@dataclass(frozen=True)
class SlotSnapshot:
    """Point-in-time counts of currently locked slots across the host capacity dir."""

    total: int
    placement: Dict[str, int]
    lane: Dict[str, int]
    plane: Dict[str, int]
    keys: FrozenSet[str] = frozenset()
    heavy_placement: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "placement": dict(self.placement),
            "lane": dict(self.lane),
            "plane": dict(self.plane),
        }


class _OwnedFD:
    """Own a file descriptor and close it at most once."""

    def __init__(self, path: Union[str, Path], flags: int, mode: int = 0o777, *, dir_fd: Optional[int] = None) -> None:
        self.fd: Optional[int] = os.open(path, flags, mode, dir_fd=dir_fd)

    def fileno(self) -> int:
        if self.fd is None:
            raise SlotError("descriptor is already closed", code="slot_closed")
        return self.fd

    def close(self) -> None:
        with _FD_GUARD:
            if self.fd is not None:
                fd, self.fd = self.fd, None
                os.close(fd)

    def __enter__(self) -> _OwnedFD:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class Slot:
    """Handle for a live, exclusively flocked capacity slot.

    Use as a context manager (``with take(...) as slot:``) or call :meth:`close`.
    Use :meth:`dup_fd` to hand over an independently owned descriptor. Closing
    the parent's handle leaves the lock held while any holder of an inherited
    or duplicated FD remains alive.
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
        kind: str = "heavy",
    ) -> None:
        self._owned_fd = fd
        self._path = path
        self.key = key
        self.placement = placement
        self.lane = lane
        self.plane = plane
        self.kind = kind

    @property
    def path(self) -> Path:
        return self._path

    @property
    def closed(self) -> bool:
        return self._owned_fd.fd is None

    def dup_fd(self) -> int:
        """Return a non-inheritable duplicate that the caller must close.

        It survives this handle closing and may be used with ``pass_fds``.
        """
        with _FD_GUARD:
            return os.dup(self._owned_fd.fileno())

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
    hosts = caps.hosts
    if not isinstance(hosts, Mapping):
        raise SlotError("hosts caps must be a mapping", code="invalid_caps")
    raw_hosts: Dict[str, Any] = {}
    for label, host in hosts.items():
        if not isinstance(host, HostCap):
            raise SlotError("hosts caps must map labels to HostCap", code="invalid_caps")
        raw_hosts[label] = {"placements": list(host.placements), "max_total": host.total, "max_heavy": host.heavy}
    return SlotCaps(
        total=total,
        placement=_validate_cap_map(caps.placement, "placement"),
        lane=_validate_cap_map(caps.lane, "lane"),
        plane=_validate_cap_map(caps.plane, "plane"),
        hosts=parse_hosts(raw_hosts),
    )


def _hosts_error(code: str, message: str) -> SlotError:
    return SlotError(f"invalid {HOSTS_KEY} in limits.json: {message}", code=code)


def parse_hosts(raw: Any) -> Dict[str, HostCap]:
    """Validate a ``hosts`` map; each failure raises a :class:`SlotError` with a named code."""
    if not isinstance(raw, Mapping):
        raise _hosts_error("hosts_not_object", "must be an object of host label to entry")
    parsed: Dict[str, HostCap] = {}
    owner: Dict[str, str] = {}
    for label in sorted(raw, key=str):
        entry = raw[label]
        if not _is_canonical_token(label) or any(ch.isspace() for ch in label) or len(label) > 64:
            raise _hosts_error("host_label_invalid", f"label {label!r} must be a short non-empty token without whitespace")
        if not isinstance(entry, Mapping):
            raise _hosts_error("host_entry_not_object", f"{label}: entry must be an object")
        unknown = sorted(set(entry) - _HOST_ENTRY_KEYS, key=str)
        if unknown:
            raise _hosts_error("host_key_unknown", f"{label}: unexpected key {unknown[0]!r}")
        missing = sorted(_HOST_ENTRY_KEYS - set(entry))
        if missing:
            raise _hosts_error("host_key_missing", f"{label}: missing {missing[0]!r}")
        placements = entry["placements"]
        if (not isinstance(placements, (list, tuple)) or not placements
                or not all(_is_canonical_token(p) and not any(ch.isspace() for ch in p) for p in placements)):
            raise _hosts_error("host_placements_invalid", f"{label}: placements must be a non-empty list of placement names")
        if len(set(placements)) != len(placements):
            raise _hosts_error("host_placements_invalid", f"{label}: placements must not repeat")
        for placement in placements:
            if placement in owner:
                raise _hosts_error(
                    "host_placement_shared",
                    f"placement {placement!r} is mapped to both {owner[placement]} and {label}",
                )
            owner[placement] = label
        total = entry["max_total"]
        if not _is_strict_int(total) or total < 1:
            raise _hosts_error("host_total_invalid", f"{label}: max_total must be a positive integer")
        heavy = entry["max_heavy"]
        if not _is_strict_int(heavy) or heavy < 0:
            raise _hosts_error("host_heavy_invalid", f"{label}: max_heavy must be a non-negative integer")
        if heavy > total:
            raise _hosts_error("host_heavy_exceeds_total", f"{label}: max_heavy must not exceed max_total")
        parsed[label] = HostCap(placements=tuple(sorted(placements)), total=total, heavy=heavy)
    return parsed


def host_of(caps: SlotCaps, placement: str) -> Optional[str]:
    """Return the host label a placement is mapped to, or ``None``."""
    for label, host in caps.hosts.items():
        if placement in host.placements:
            return label
    return None


def _counts_ledgers(caps: SlotCaps, placement: str) -> bool:
    """Whether the placement's caps include unsettled submissions of the registered ledgers."""
    return host_of(caps, placement) is not None or _placement_seat_only(caps, placement)


def _placement_seat_only(caps: SlotCaps, placement: str) -> bool:
    """Whether a dispatch seat of the placement counts toward the placement cap and nothing else."""
    return placement != "local" and placement in caps.placement and host_of(caps, placement) is None


def _validate_kind(kind: Any) -> str:
    if kind not in SLOT_KINDS:
        raise SlotError("kind must be 'heavy' or 'light'", code="invalid_slot_input")
    return kind


def slot_key(state_dir: Union[str, Path], task: str, node: str, attempt: int, fence: int) -> str:
    """Build the same key for a live driver slot and its ledger submission."""
    fields = [os.path.realpath(state_dir), task, node, attempt, fence]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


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


@contextmanager
def _open_capacity_dir(cfg_fd: int, *, create: bool) -> Iterator[Optional[int]]:
    code = "capacity_dir_invalid"
    owned = None
    created = False
    try:
        try:
            owned = _OwnedFD(CAPACITY_DIRNAME, _DIR_FLAGS, dir_fd=cfg_fd)
        except FileNotFoundError:
            if create:
                try:
                    with _private_creation_mask():
                        os.mkdir(CAPACITY_DIRNAME, 0o700, dir_fd=cfg_fd)
                    created = True
                except FileExistsError:
                    pass
                owned = _OwnedFD(CAPACITY_DIRNAME, _DIR_FLAGS, dir_fd=cfg_fd)
    except OSError as exc:
        raise SlotError(f"cannot open directory: {exc}", code=code) from exc

    if owned is None:
        yield None
    else:
        with owned:
            fd = owned.fileno()
            try:
                st = os.fstat(fd)
                if not stat.S_ISDIR(st.st_mode) or not _is_private(st):
                    raise SlotError("directory must be private and owned by the effective uid", code=code)
                if created:
                    os.fchmod(fd, 0o700)
            except OSError as exc:
                raise SlotError(f"cannot validate private directory: {exc}", code=code) from exc
            yield fd


@contextmanager
def _open_config_dir(config_dir: Optional[Union[str, Path]], *, create: bool) -> Iterator[Optional[int]]:
    """Pin the config directory without following a final symlink."""

    try:
        path = _resolve_validated_config_dir(config_dir, create=create)
        try:
            owned = _OwnedFD(path, _CONFIG_DIR_FLAGS)
        except FileNotFoundError:
            if create:
                raise
            owned = None
    except (HostReservationError, OSError) as exc:
        raise SlotError(str(exc), code="config_dir_invalid") from exc
    if owned is None:
        yield None
    else:
        with owned:
            yield owned.fileno()


@contextmanager
def _host_lock(cfg_fd: int, lock_timeout_s: float, *, create: bool = True) -> Iterator[None]:
    """Take the reservations flock relative to the already validated config directory."""
    code = "reservation_lock_invalid"
    deadline = time.monotonic() + lock_timeout_s
    flags = (os.O_RDWR if create else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK
    created = False
    try:
        try:
            owned = _OwnedFD(LOCK_FILENAME, flags, dir_fd=cfg_fd)
        except FileNotFoundError:
            if not create:
                raise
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


def _flock_nonblocking(fd: int, mode: int = fcntl.LOCK_EX) -> bool:
    """Attempt a non-blocking flock; return True if acquired, False if held."""
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except InterruptedError:
            continue
        except BlockingIOError:
            return False


def _encode_slot_metadata(
    *, key: str, placement: str, lane: str, plane: str, kind: str = "heavy", placement_only: bool = False,
) -> bytes:
    meta = {"key": key, "placement": placement, "lane": lane, "plane": plane, "kind": kind}
    if placement_only:
        meta["scope"] = "placement"
    payload = (
        json.dumps(
            meta,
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
    schemas = (_SLOT_METADATA_KEYS, _SLOT_METADATA_KEYS_WITH_KIND, _SLOT_METADATA_KEYS_WITH_SCOPE)
    if not isinstance(doc, dict) or set(doc) not in schemas:
        raise SlotError("slot metadata has invalid schema", code="slot_corrupt")
    parsed: Dict[str, str] = {}
    for field_name in ("key", "placement", "lane", "plane"):
        val = doc.get(field_name)
        if not _is_canonical_token(val):
            raise SlotError(f"invalid {field_name!r} in slot metadata", code="slot_corrupt")
        parsed[field_name] = val
    kind = doc.get("kind", "heavy")
    if kind not in SLOT_KINDS:
        raise SlotError("invalid 'kind' in slot metadata", code="slot_corrupt")
    parsed["kind"] = kind
    if "scope" in doc:
        if doc["scope"] != "placement" or parsed["placement"] == "local":
            raise SlotError("invalid 'scope' in slot metadata", code="slot_corrupt")
        parsed["scope"] = doc["scope"]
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


def _scan_slots_locked(
    dir_fd: int, *, prune_stale: bool, collect_held: bool = False, for_caps: bool = False,
) -> Union[SlotSnapshot, Tuple[SlotSnapshot, Tuple[Dict[str, str], ...]]]:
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
    heavy_by_placement: Dict[str, int] = {}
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
        if meta["kind"] == "heavy":
            heavy_by_placement[pl] = heavy_by_placement.get(pl, 0) + 1
        # The public snapshot lists every seat. Only dispatch's placement-only seats
        # are exempt from shared caps, even if a later caller supplies different limits.
        if for_caps and meta.get("scope") == "placement":
            continue
        by_lane[ln] = by_lane.get(ln, 0) + 1
        by_plane[pn] = by_plane.get(pn, 0) + 1

    snap = SlotSnapshot(
        total=sum(by_plane.values()),
        placement=dict(sorted(by_placement.items())),
        lane=dict(sorted(by_lane.items())),
        plane=dict(sorted(by_plane.items())),
        keys=frozenset(held_keys),
        heavy_placement=dict(sorted(heavy_by_placement.items())),
    )
    if collect_held:
        return snap, tuple(meta for _name, _dev, _ino, meta in held)
    return snap


def _submit_time_from_event(event: Mapping[str, Any]) -> Union[int, float, str]:
    ts = event.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return _UNKNOWN
    return ts


def _node_from_event(event: Mapping[str, Any]) -> str:
    node = event.get("node")
    return node if _is_canonical_token(node) else _UNKNOWN


def _seat_row(
    *,
    node: str,
    placement: str,
    kind: str,
    submit_time: Union[int, float, str],
    state_dir: str,
    now: int,
) -> Dict[str, Any]:
    if submit_time == _UNKNOWN:
        age: Union[int, str] = _UNKNOWN
    else:
        age = max(0, int(now - submit_time))
    return {
        "node": node,
        "placement": placement,
        "kind": kind,
        "submit_time": submit_time,
        "age_s": age,
        "state_dir": state_dir,
    }


def _ledger_detail_row(
    *,
    state_dir: str,
    placement: str,
    kind: str,
    event: Mapping[str, Any],
) -> Dict[str, Any]:
    return {
        "node": _node_from_event(event),
        "placement": placement,
        "kind": kind,
        "submit_time": _submit_time_from_event(event),
        "state_dir": state_dir,
        "lane": event.get("lane"),
    }


def _engine_seats_for_host(
    host: HostCap,
    *,
    held_metas: Tuple[Dict[str, str], ...],
    ledger_rows: Tuple[Dict[str, Any], ...],
    ledger_by_key: Mapping[str, Dict[str, Any]],
    now: int,
) -> List[Dict[str, Any]]:
    placements = frozenset(host.placements)
    rows: List[Dict[str, Any]] = []
    for meta in sorted(held_metas, key=lambda m: (m["placement"], m["key"])):
        if meta["placement"] not in placements:
            continue
        led = ledger_by_key.get(meta["key"])
        if led is None:
            rows.append(_seat_row(
                node=_UNKNOWN,
                placement=meta["placement"],
                kind=meta["kind"],
                submit_time=_UNKNOWN,
                state_dir=_UNKNOWN,
                now=now,
            ))
        else:
            rows.append(_seat_row(
                node=led["node"],
                placement=meta["placement"],
                kind=meta["kind"],
                submit_time=led["submit_time"],
                state_dir=led["state_dir"],
                now=now,
            ))
    for row in ledger_rows:
        if row["placement"] not in placements:
            continue
        rows.append(_seat_row(
            node=row["node"],
            placement=row["placement"],
            kind=row["kind"],
            submit_time=row["submit_time"],
            state_dir=row["state_dir"],
            now=now,
        ))
    return rows


def _check_placement_cap(
    snap: SlotSnapshot, caps: SlotCaps, key: str, placement: str, ledger_seats: Tuple[Tuple[str, str], ...],
) -> None:
    if placement not in caps.placement:
        return
    cap = caps.placement[placement]
    pending = 0 if placement == "local" else sum(1 for seat, _kind in ledger_seats if seat == placement)
    current = snap.placement.get(placement, 0) + pending
    if current >= cap:
        raise SlotRefused(
            f"placement cap reached for {placement!r} ({current}/{cap})",
            code="placement_cap_reached",
            key=key,
            cap_kind="placement",
            cap_target=placement,
            cap=cap,
            current=current,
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
    kind: str = "heavy",
    holds: Tuple[Dict[str, Any], ...] = (),
    ledger_seats: Tuple[Tuple[str, str], ...] = (),
    placement_only: bool = False,
) -> None:
    if key in snap.keys:
        raise SlotRefused(
            f"fenced dispatch key {key!r} is already held",
            code="slot_already_held",
            key=key,
        )
    if placement_only:
        _check_placement_cap(snap, caps, key, placement, ledger_seats)
        return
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
    if require_plane_cap and plane != "cloud" and plane not in caps.plane:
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
    _check_placement_cap(snap, caps, key, placement, ledger_seats)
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
    label = host_of(caps, placement)
    if label is not None:
        host = caps.hosts[label]
        usage = _host_usage(host, snap, [h for h in holds if h["host"] == label], ledger_seats)
        if usage["total"] >= host.total:
            raise SlotRefused(
                f"host {label!r} is full ({usage['total']}/{host.total})",
                code="host_full",
                key=key,
                cap_kind="host",
                cap_target=label,
                cap=host.total,
                current=usage["total"],
            )
        if kind == "heavy" and usage["heavy"] >= host.heavy:
            raise SlotRefused(
                f"host {label!r} heavy seats are full ({usage['heavy']}/{host.heavy})",
                code="host_heavy_full",
                key=key,
                cap_kind="host_heavy",
                cap_target=label,
                cap=host.heavy,
                current=usage["heavy"],
            )


def _ledger_seats_locked(
    cfg_fd: int,
    snap: SlotSnapshot,
    *,
    resuming: Optional[Tuple[str, str, str]] = None,
    detail: bool = False,
) -> Union[Tuple[Tuple[str, str], ...], Tuple[Tuple[Tuple[str, str], ...], Tuple[Dict[str, Any], ...], Dict[str, Dict[str, Any]]]]:
    """Count a fenced attempt only once across its live slot and ledger observations."""
    seen = set(snap.keys)
    seats: List[Tuple[str, str]] = []
    ledger_rows: List[Dict[str, Any]] = []
    ledger_by_key: Dict[str, Dict[str, Any]] = {}
    try:
        for state_dir, placement, event in unsettled_submissions_locked(cfg_fd):
            node = event.get("node")
            task = event.get("graph") or event.get("feature") or node
            kind = "light" if event.get("node_type") == "review" else "heavy"
            number, fence = event.get("attempt"), event.get("fence")
            row = _ledger_detail_row(state_dir=state_dir, placement=placement, kind=kind, event=event)
            if not (_is_canonical_token(task) and _is_canonical_token(node)
                    and _is_strict_int(number) and number > 0 and _is_strict_int(fence) and fence > 0):
                # Legacy submissions without a fenced identity cannot match a live slot.
                seats.append((placement, kind))
                if detail:
                    ledger_rows.append(row)
                continue
            key = slot_key(state_dir, task, node, number, fence)
            if detail:
                ledger_by_key[key] = row
            if key in seen or (key, placement, kind) == resuming:
                continue
            seen.add(key)
            seats.append((placement, kind))
            if detail:
                ledger_rows.append(row)
    except HostReservationError as exc:
        raise SlotError(str(exc), code=exc.code) from exc
    packed = tuple(seats)
    if detail:
        return packed, tuple(ledger_rows), ledger_by_key
    return packed


def _read_seats_locked(
    cfg_fd: int, cap_fd: Optional[int], *, mapped: bool, ledgers: bool, prune: bool,
    resuming: Optional[Tuple[str, str, str]] = None,
) -> Tuple[SlotSnapshot, Tuple[Dict[str, Any], ...], Tuple[Tuple[str, str], ...]]:
    """Read live slots, plus the holds of a mapped host and the unsettled ledger seats that its caps count."""
    snap = SlotSnapshot(total=0, placement={}, lane={}, plane={})
    holds: Tuple[Dict[str, Any], ...] = ()
    if cap_fd is not None:
        snap = _scan_slots_locked(cap_fd, prune_stale=prune, for_caps=True)
        if mapped:
            holds = tuple(_live_holds_locked(cap_fd, time.time(), prune=prune))
    ledger_seats = _ledger_seats_locked(cfg_fd, snap, resuming=resuming) if ledgers else ()
    return snap, holds, ledger_seats


def _host_usage(
    host: HostCap, snap: SlotSnapshot, holds: List[Dict[str, Any]], ledger_seats: Tuple[Tuple[str, str], ...],
) -> Dict[str, int]:
    pending = [kind for placement, kind in ledger_seats if placement in host.placements]
    engine_total = sum(snap.placement.get(p, 0) for p in host.placements) + len(pending)
    engine_heavy = sum(snap.heavy_placement.get(p, 0) for p in host.placements) + pending.count("heavy")
    held_heavy = sum(1 for h in holds if h["kind"] == "heavy")
    return {
        "engine_total": engine_total,
        "engine_heavy": engine_heavy,
        "holds": len(holds),
        "total": engine_total + len(holds),
        "heavy": engine_heavy + held_heavy,
    }


def _create_and_lock_slot(
    dir_fd: int,
    filename: str,
    payload: bytes,
    rollback: ExitStack,
    *,
    share_with_dispatch: bool,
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
            if not _flock_nonblocking(fd, fcntl.LOCK_SH if share_with_dispatch else fcntl.LOCK_EX):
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
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        return _load_caps(cfg_fd, limits_path)


def placement_has_host(placement: str, *, config_dir: Optional[Union[str, Path]] = None) -> bool:
    """Check the optional host map before resolving full capacity limits for a seat."""
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        limits_doc = _read_limits(cfg_fd, None, missing_ok=True)
    if HOSTS_KEY not in limits_doc:
        return False
    return any(placement in host.placements for host in parse_hosts(limits_doc[HOSTS_KEY]).values())


def placement_takes_cap_seat(
    placement: str, *, config_dir: Optional[Union[str, Path]] = None, caps: Optional[SlotCaps] = None,
) -> bool:
    """Whether dispatch itself takes a seat because the placement has a cap and no mapped host."""
    if caps is not None:
        return _placement_seat_only(caps, placement)
    if placement == "local":
        return False
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        limits_doc = _read_limits(cfg_fd, None, missing_ok=True)
    placement_caps, valid = _parse_inflight_cap_map(limits_doc, PLACEMENT_INFLIGHT_CAP_KEY, min_val=1)
    if not valid or placement_caps is None:
        raise SlotError("invalid inflight caps in limits.json", code="invalid_caps")
    hosts = parse_hosts(limits_doc[HOSTS_KEY]) if HOSTS_KEY in limits_doc else {}
    return _placement_seat_only(SlotCaps(placement=placement_caps, hosts=hosts), placement)


def _read_limits(
    cfg_fd: Optional[int], limits_path: Optional[Union[str, Path]], *, missing_ok: bool = False,
) -> Dict[str, Any]:
    try:
        if limits_path is not None:
            return read_config_object(limits_path)
        path = Path("limits.json")
        if cfg_fd is None:
            if missing_ok:
                return {}
            raise ConfigFileError("missing", path)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            owned = _OwnedFD(path, flags, dir_fd=cfg_fd)
        except FileNotFoundError:
            if missing_ok:
                return {}
            raise
        with owned:
            fd = owned.fileno()
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ConfigFileError("not a regular file", path)
            with open(fd, encoding="utf-8", closefd=False) as stream:
                limits_doc = json.load(stream, object_pairs_hook=unique_object)
        if not isinstance(limits_doc, dict):
            raise ConfigFileError("must contain a JSON object", path)
        return limits_doc
    except (OSError, ValueError, RecursionError) as exc:
        raise SlotError(str(exc), code="limits_unreadable") from exc


def _load_caps(cfg_fd: Optional[int], limits_path: Optional[Union[str, Path]]) -> SlotCaps:
    limits_doc = _read_limits(cfg_fd, limits_path)
    plane_caps, plane_err = _parse_plane_caps(limits_doc)
    if plane_err is not None or plane_caps is None:
        raise SlotError(plane_err or "invalid plane_caps in limits.json", code="invalid_caps")
    placement_caps, placement_ok = _parse_inflight_cap_map(limits_doc, PLACEMENT_INFLIGHT_CAP_KEY, min_val=1)
    lane_caps, lane_ok = _parse_inflight_cap_map(limits_doc, LANE_INFLIGHT_CAP_KEY, min_val=0)
    total_cap, total_ok = _extract_limit_number(limits_doc, (TOTAL_INFLIGHT_CAP_KEY,), sum(plane_caps.values()))
    if not placement_ok or not lane_ok or not total_ok or placement_caps is None or lane_caps is None:
        raise SlotError("invalid inflight caps in limits.json", code="invalid_caps")

    hosts = parse_hosts(limits_doc[HOSTS_KEY]) if HOSTS_KEY in limits_doc else {}

    return SlotCaps(
        total=total_cap,
        placement=dict(placement_caps),
        lane=dict(lane_caps),
        plane=dict(plane_caps),
        hosts=hosts,
    )


def snapshot(*, config_dir: Optional[Union[str, Path]] = None) -> SlotSnapshot:
    """Count only held slots, deriving the plane for canonical placements."""
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        if cfg_fd is not None:
            with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S):
                with _open_capacity_dir(cfg_fd, create=False) as cap_fd:
                    if cap_fd is not None:
                        return _scan_slots_locked(cap_fd, prune_stale=False)
    return SlotSnapshot(total=0, placement={}, lane={}, plane={}, keys=frozenset())


def _has_reservation_state(cfg_fd: int) -> bool:
    """Writers create the lock before publishing slots or registering any ledger."""
    for name in (LOCK_FILENAME, CAPACITY_DIRNAME, REGISTRY_FILENAME):
        try:
            os.lstat(name, dir_fd=cfg_fd)
            return True
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SlotError("cannot inspect reservation state", code="reservation_lock_invalid") from exc
    return False


def inflight_loads(*, config_dir: Optional[Union[str, Path]] = None) -> Tuple[Dict[str, int], Dict[str, int]]:
    """Count the dispatches in flight of all runs by lane and by plane, each fenced attempt once.

    These are the live slots, those left out of the shared caps included, plus the unsettled
    submissions of the registered ledgers. A submission without a lane counts only for its plane.
    Nothing is pruned or written. Unreadable seats raise :class:`SlotError`.
    """
    snap = SlotSnapshot(total=0, placement={}, lane={}, plane={})
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        if cfg_fd is None or not _has_reservation_state(cfg_fd):
            return {}, {}
        with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S, create=False), _open_capacity_dir(cfg_fd, create=False) as cap_fd:
            if cap_fd is not None:
                snap = _scan_slots_locked(cap_fd, prune_stale=False)
            _seats, rows, _by_key = _ledger_seats_locked(cfg_fd, snap, detail=True)
    by_lane, by_plane = dict(snap.lane), dict(snap.plane)
    for row in rows:
        lane, plane = row["lane"], _plane_of(row["placement"])
        if _is_canonical_token(lane):
            by_lane[lane] = by_lane.get(lane, 0) + 1
        by_plane[plane] = by_plane.get(plane, 0) + 1
    return by_lane, by_plane


def is_held(
    key: str,
    *,
    placement: str,
    lane: str,
    kind: str,
    config_dir: Optional[Union[str, Path]] = None,
) -> bool:
    """Check that a driver's live seat matches the fenced dispatch."""
    filename = _slot_filename(_validate_token(key, "key"))
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        if cfg_fd is None:
            return False
        with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S), _open_capacity_dir(cfg_fd, create=False) as cap_fd:
            if cap_fd is None:
                return False
            held = _open_and_probe_slot(cap_fd, filename, read_meta=True, prune_stale=False)
            if held is None:
                return False
            _, _, meta = held
            assert meta is not None
            return (meta["key"], meta["placement"], meta["lane"], meta["kind"]) == (key, placement, lane, kind)


@contextmanager
def share_driver_slot(
    key: str, *, placement: str, lane: str, kind: str, config_dir: Optional[Union[str, Path]] = None,
) -> Iterator[None]:
    """Keep a mapped host seat locked through dispatch, even if the driver dies."""
    filename = _slot_filename(_validate_token(key, "key"))
    missing = SlotError("the matching driver slot is absent", code="driver_slot_not_held")
    with ExitStack() as lease:
        with _open_config_dir(config_dir, create=False) as cfg_fd:
            if cfg_fd is None:
                raise missing
            with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S), _open_capacity_dir(cfg_fd, create=False) as cap_fd:
                if cap_fd is None or _open_and_probe_slot(cap_fd, filename, read_meta=False, prune_stale=False) is None:
                    raise missing
                try:
                    owned = lease.enter_context(_OwnedFD(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=cap_fd))
                    fd = owned.fileno()
                    if not _flock_nonblocking(fd, fcntl.LOCK_SH):
                        raise missing
                    meta = _parse_slot_metadata(_read_bounded(fd))
                except OSError as exc:
                    raise SlotError("cannot share driver slot lock", code="slot_lock_error") from exc
                if (meta["key"], meta["placement"], meta["lane"], meta["kind"]) != (key, placement, lane, kind):
                    raise missing
        yield


def take(
    key: str,
    *,
    placement: str,
    lane: str,
    plane: Optional[str] = None,
    caps: Optional[SlotCaps] = None,
    config_dir: Optional[Union[str, Path]] = None,
    limits_path: Optional[Union[str, Path]] = None,
    kind: str = "heavy",
    driver: bool = False,
    resuming: bool = False,
    placement_only: bool = False,
) -> Slot:
    """Atomically read held slots, check all caps, and take a slot lock.

    Returns a context-managed :class:`Slot` with ``_host_lock`` already
    released. Raises :class:`SlotRefused` when the fenced dispatch key is
    already held or any cap is reached, and :class:`SlotError` on fail-closed
    errors.

    Placements must derive a known plane, and an explicit plane must match it.
    ``kind`` is ``"heavy"`` (implement attempts, test-running gates; the
    default) or ``"light"`` (review legs); only heavy seats count toward a
    host's heavy cap. When the placement is mapped to a host, the host total
    and heavy caps count live slots, unsettled ledger submissions and manual
    holds. A resuming driver can replace the seat already counted for its attempt.
    The cap of a placement other than ``local`` counts live slots and unsettled
    ledger submissions. ``placement_only`` checks no other cap for a placement
    that has a cap and no host.
    """
    validated_key = _validate_token(key, "key")
    validated_placement = _validate_token(placement, "placement")
    validated_lane = _validate_token(lane, "lane")
    validated_kind = _validate_kind(kind)
    derived_plane = _plane_of(validated_placement)
    from_limits = caps is None
    if derived_plane not in PLANES:
        code = "plane_cap_unknown" if from_limits else "invalid_slot_input"
        raise SlotError("placement does not derive a known plane", code=code)
    eff_plane = _validate_token(derived_plane if plane is None else plane, "plane")
    if eff_plane != derived_plane:
        raise SlotError("plane does not match placement", code="invalid_slot_input")
    if caps is not None and limits_path is not None:
        raise SlotError("cannot specify both caps and limits_path", code="invalid_slot_input")
    eff_caps = _normalize_caps(caps) if caps is not None else None
    cfg_dir = _config_dir_path(config_dir)
    filename = _slot_filename(validated_key)
    from_default_limits = from_limits and limits_path is None
    if limits_path is not None:
        eff_caps = _load_caps(None, limits_path)

    with ExitStack() as rollback:
        with _open_config_dir(cfg_dir, create=not from_default_limits) as cfg_fd:
            if eff_caps is None:
                eff_caps = _load_caps(cfg_fd, limits_path)
            assert cfg_fd is not None
            placement_only = placement_only and _placement_seat_only(eff_caps, validated_placement)
            payload = _encode_slot_metadata(
                key=validated_key, placement=validated_placement, lane=validated_lane,
                plane=eff_plane, kind=validated_kind, placement_only=placement_only,
            )
            with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S):
                with _open_capacity_dir(cfg_fd, create=True) as cap_fd:
                    assert cap_fd is not None
                    mapped = host_of(eff_caps, validated_placement) is not None
                    replacing = (validated_key, validated_placement, validated_kind) if resuming else None
                    snap, holds, ledger_seats = _read_seats_locked(
                        cfg_fd, cap_fd, mapped=mapped, ledgers=_counts_ledgers(eff_caps, validated_placement),
                        prune=True, resuming=replacing,
                    )
                    _check_duplicate_and_caps(
                        snap,
                        key=validated_key,
                        placement=validated_placement,
                        lane=validated_lane,
                        plane=eff_plane,
                        caps=eff_caps,
                        require_plane_cap=from_limits,
                        kind=validated_kind,
                        holds=holds,
                        ledger_seats=ledger_seats,
                        placement_only=placement_only,
                    )
                    try:
                        owned = _create_and_lock_slot(cap_fd, filename, payload, rollback,
                                                      share_with_dispatch=mapped and driver)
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
            kind=validated_kind,
        )
        rollback.pop_all()
        return slot


def probe(
    key: str,
    lanes: Mapping[str, str],
    *,
    kind: str,
    caps: Optional[SlotCaps] = None,
    config_dir: Optional[Union[str, Path]] = None,
) -> Dict[str, SlotRefused]:
    """Return the cap refusal :func:`take` would raise now for each full lane, without taking a seat.

    ``lanes`` maps lane IDs to placements. All of them are checked against one
    reading of the seats under the host lock. Lanes whose dispatch takes no
    shared seat (a non-local placement without a cap on no mapped host) and lanes that
    :func:`take` rejects as invalid input are never full. Neither is a lane
    refused only because ``key`` already holds its seat. Unreadable seats raise
    :class:`SlotError`.
    """
    validated_key = _validate_token(key, "key")
    validated_kind = _validate_kind(kind)
    refused: Dict[str, SlotRefused] = {}
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        eff_caps = _load_caps(cfg_fd, None) if caps is None else _normalize_caps(caps)
        seats = {
            lane: placement for lane, placement in lanes.items()
            if _is_canonical_token(lane) and _is_canonical_token(placement) and _plane_of(placement) in PLANES
            and (placement == "local" or _counts_ledgers(eff_caps, placement))
        }
        if cfg_fd is None or not seats:
            return refused
        mapped = any(host_of(eff_caps, placement) is not None for placement in seats.values())
        ledgers = any(_counts_ledgers(eff_caps, placement) for placement in seats.values())
        with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S), _open_capacity_dir(cfg_fd, create=False) as cap_fd:
            snap, holds, ledger_seats = _read_seats_locked(cfg_fd, cap_fd, mapped=mapped, ledgers=ledgers, prune=False)
    for lane, placement in seats.items():
        try:
            _check_duplicate_and_caps(
                snap, key=validated_key, placement=placement, lane=lane, plane=_plane_of(placement), caps=eff_caps,
                require_plane_cap=caps is None, kind=validated_kind, holds=holds, ledger_seats=ledger_seats,
                placement_only=_placement_seat_only(eff_caps, placement),
            )
        except SlotRefused as exc:
            if exc.cap_kind is not None:
                refused[lane] = exc
    return refused


# ---------- Manual Host Holds ----------


def _parse_holds(raw: bytes) -> List[Dict[str, Any]]:
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SlotError(f"corrupt host holds: {exc}", code="holds_corrupt") from exc
    if not isinstance(doc, dict) or set(doc) != {"version", "holds"} or doc["version"] != 1 or not isinstance(doc["holds"], list):
        raise SlotError("host holds have invalid schema", code="holds_corrupt")
    holds: List[Dict[str, Any]] = []
    seen = set()
    for item in doc["holds"]:
        if not isinstance(item, dict) or set(item) != _HOLD_KEYS:
            raise SlotError("host hold has invalid schema", code="holds_corrupt")
        if (not isinstance(item["id"], str) or not _HOLD_ID_RE.fullmatch(item["id"]) or item["id"] in seen
                or not _is_canonical_token(item["host"]) or item["kind"] not in SLOT_KINDS
                or not _is_canonical_token(item["ref"]) or len(item["ref"]) > _MAX_HOLD_REF_LEN
                or not all(_is_strict_int(item[k]) and item[k] >= 0 for k in ("created_at", "expires_at"))):
            raise SlotError("host hold has invalid fields", code="holds_corrupt")
        seen.add(item["id"])
        holds.append(dict(item))
    return holds


def _read_holds_locked(cap_fd: int) -> List[Dict[str, Any]]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        owned = _OwnedFD(HOLDS_FILENAME, flags, dir_fd=cap_fd)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SlotError(f"cannot open host holds: {exc}", code="holds_corrupt") from exc
    with owned:
        fd = owned.fileno()
        _validate_lock_file(fd, code="holds_corrupt")
        try:
            raw = _read_bounded(fd, _MAX_HOLDS_BYTES)
        except SlotError as exc:
            raise SlotError("host holds exceed maximum size", code="holds_corrupt") from exc
    return _parse_holds(raw)


def _write_holds_locked(cap_fd: int, holds: List[Dict[str, Any]]) -> None:
    payload = (json.dumps({"version": 1, "holds": holds}, ensure_ascii=True, allow_nan=False,
                          sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > _MAX_HOLDS_BYTES:
        raise SlotError("host holds exceed maximum size", code="holds_full")
    for name in os.listdir(cap_fd):
        if name.startswith(_HOLDS_TMP_PREFIX) and name.endswith(_HOLDS_TMP_SUFFIX):
            try:
                os.unlink(name, dir_fd=cap_fd)
            except FileNotFoundError:
                pass
    tmp_name = f"{_HOLDS_TMP_PREFIX}{os.getpid()}-{os.urandom(8).hex()}{_HOLDS_TMP_SUFFIX}"
    try:
        with _OwnedFD(tmp_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=cap_fd) as owned:
            fd = owned.fileno()
            os.fchmod(fd, 0o600)
            _write_all(fd, payload)
            os.fsync(fd)
        os.replace(tmp_name, HOLDS_FILENAME, src_dir_fd=cap_fd, dst_dir_fd=cap_fd)
    except OSError as exc:
        try:
            os.unlink(tmp_name, dir_fd=cap_fd)
        except OSError:
            pass
        raise SlotError(f"cannot write host holds: {exc}", code="holds_write_failed") from exc


def _live_holds_locked(cap_fd: int, now: float, *, prune: bool) -> List[Dict[str, Any]]:
    holds = _read_holds_locked(cap_fd)
    live = [h for h in holds if h["expires_at"] > now]
    if prune and len(live) != len(holds):
        _write_holds_locked(cap_fd, live)
    return live


@contextmanager
def _locked_capacity(config_dir: Optional[Union[str, Path]], *, create: bool) -> Iterator[Tuple[SlotCaps, int, Optional[int]]]:
    with _open_config_dir(config_dir, create=False) as cfg_fd:
        caps = _load_caps(cfg_fd, None)
        assert cfg_fd is not None
        with _host_lock(cfg_fd, DEFAULT_LOCK_TIMEOUT_S):
            with _open_capacity_dir(cfg_fd, create=create) as cap_fd:
                yield caps, cfg_fd, cap_fd


def _now_s(now: Optional[float]) -> int:
    return int(time.time() if now is None else now)


def occupancy(*, config_dir: Optional[Union[str, Path]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Return per-host occupancy (engine seats plus live holds) and prune expired holds."""
    at = _now_s(now)
    held_metas: Tuple[Dict[str, str], ...] = ()
    ledger_rows: Tuple[Dict[str, Any], ...] = ()
    ledger_by_key: Dict[str, Dict[str, Any]] = {}
    with _locked_capacity(config_dir, create=False) as (caps, cfg_fd, cap_fd):
        if cap_fd is None:
            snap = SlotSnapshot(total=0, placement={}, lane={}, plane={})
            holds: List[Dict[str, Any]] = []
        else:
            scanned = _scan_slots_locked(cap_fd, prune_stale=False, collect_held=True)
            assert isinstance(scanned, tuple)
            snap, held_metas = scanned
            holds = _live_holds_locked(cap_fd, at, prune=True)
        if caps.hosts:
            ledger_packed = _ledger_seats_locked(cfg_fd, snap, detail=True)
            assert isinstance(ledger_packed, tuple) and len(ledger_packed) == 3
            ledger_seats, ledger_rows, ledger_by_key = ledger_packed
        else:
            ledger_seats = ()
        if _occupancy_observation_hook is not None:
            _occupancy_observation_hook()
    hosts: Dict[str, Any] = {}
    for label, host in sorted(caps.hosts.items()):
        mine = sorted((h for h in holds if h["host"] == label), key=lambda h: (h["expires_at"], h["id"]))
        usage = _host_usage(host, snap, mine, ledger_seats)
        engine_seats = _engine_seats_for_host(
            host,
            held_metas=held_metas,
            ledger_rows=ledger_rows,
            ledger_by_key=ledger_by_key,
            now=at,
        )
        hosts[label] = {
            "placements": list(host.placements),
            "max_total": host.total,
            "max_heavy": host.heavy,
            **usage,
            "full": usage["total"] >= host.total,
            "heavy_full": usage["heavy"] >= host.heavy,
            "hold_entries": [{k: h[k] for k in ("id", "kind", "ref", "expires_at")} for h in mine],
            "engine_seats": engine_seats,
        }
    return {"now": at, "hosts": hosts}


def add_hold(
    host: str,
    *,
    kind: str,
    ref: str,
    ttl_s: int,
    config_dir: Optional[Union[str, Path]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Record a manual hold on a mapped host that counts until it expires or is released."""
    label = _validate_token(host, "host")
    validated_kind = _validate_kind(kind)
    if not _is_canonical_token(ref) or len(ref) > _MAX_HOLD_REF_LEN:
        raise SlotError(f"ref must be a canonical string of at most {_MAX_HOLD_REF_LEN} characters", code="invalid_hold")
    if not _is_strict_int(ttl_s) or not 0 < ttl_s <= MAX_HOLD_TTL_S:
        raise SlotError(f"ttl must be between 1 and {MAX_HOLD_TTL_S} seconds", code="invalid_hold")
    at = _now_s(now)
    with _locked_capacity(config_dir, create=True) as (caps, _cfg_fd, cap_fd):
        if label not in caps.hosts:
            raise SlotError(f"host {label!r} is not in the limits.json hosts map", code="host_unknown")
        assert cap_fd is not None
        holds = _live_holds_locked(cap_fd, at, prune=False)
        if len(holds) >= MAX_HOLDS:
            raise SlotError("too many live host holds", code="holds_full")
        ids = {h["id"] for h in holds}
        hold_id = os.urandom(8).hex()
        while hold_id in ids:
            hold_id = os.urandom(8).hex()
        hold = {"id": hold_id, "host": label, "kind": validated_kind, "ref": ref,
                "created_at": at, "expires_at": at + ttl_s}
        _write_holds_locked(cap_fd, [*holds, hold])
    return dict(hold)


def release_hold(hold_id: str, *, config_dir: Optional[Union[str, Path]] = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Remove one manual hold by id; expired holds are pruned at the same time."""
    if not isinstance(hold_id, str) or not _HOLD_ID_RE.fullmatch(hold_id):
        raise SlotError("hold id must be 16 lowercase hex characters", code="invalid_hold")
    at = _now_s(now)
    with _locked_capacity(config_dir, create=False) as (_caps, _cfg_fd, cap_fd):
        holds = [] if cap_fd is None else _read_holds_locked(cap_fd)
        match = [h for h in holds if h["id"] == hold_id]
        if not match:
            raise SlotError(f"no hold with id {hold_id}", code="hold_not_found")
        assert cap_fd is not None
        _write_holds_locked(cap_fd, [h for h in holds if h["id"] != hold_id and h["expires_at"] > at])
    return dict(match[0])


__all__ = [
    "CAPACITY_DIRNAME",
    "HOSTS_KEY",
    "HostCap",
    "SLOT_KINDS",
    "add_hold",
    "host_of",
    "inflight_loads",
    "is_held",
    "occupancy",
    "parse_hosts",
    "placement_has_host",
    "placement_takes_cap_seat",
    "probe",
    "release_hold",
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
