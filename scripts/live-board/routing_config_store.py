"""Single-file atomic store for the operator routing.json and lanes.json (Python 3.9+ stdlib only).

One save or rollback changes exactly one of the two files. Every change passes three checks
against a private staged copy of the config directory before the live file is replaced:

  (a) built-in structure, launch_model, disabled_models, lane status, and task_type rules;
  (b) a bounded ``workro doctor`` run against the staged copy;
  (c) the real ``workro.route.preflight_lanes_config`` in an isolated interpreter.

Reads never write to disk. A failed check leaves the live file untouched.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

TARGET_FILES: Dict[str, str] = {"routing": "routing.json", "lanes": "lanes.json"}

ALLOWED_ROUTING_TOP_KEYS: FrozenSet[str] = frozenset({
    "ratings",
    "groups",
    "group_members",
    "paid_accounts",
    "account_windows",
    "group_sources",
    "disabled_models",
    "agent_placement_bans",
    "tier_table",
    "paid_allow",
    "model_family",
    "shadow_routing",
    "native_cloud_local_ban",
    "state_machine_paths",
    "model_tiers",
})
REQUIRED_ROUTING_TOP_KEYS: FrozenSet[str] = frozenset({"ratings", "groups", "group_members"})
ALLOWED_LANES_TOP_KEYS: FrozenSet[str] = frozenset({"stages", "lanes"})

CORE_DISABLED_MODELS: Tuple[str, ...] = ("auto", "fast", "default", "inherit")
IMMUTABLE_RATING_FIELDS: Tuple[str, ...] = ("id", "source", "task_type", "agent", "family", "group", "model")
REQUIRED_TASK_TYPES: Tuple[str, ...] = ("implement", "review", "diagnose")
LANE_STATUSES: FrozenSet[str] = frozenset({"live", "stopped", "entry_present_unprobed", "forbidden"})
LANE_CONTRACT_TEXT_FIELDS: Tuple[str, ...] = ("entry", "submit_point", "probe")

# Only these files are copied into the staged directory. Credentials and .env files never are.
STAGE_COPY_ALLOWLIST: Tuple[str, ...] = (
    "routing.json",
    "lanes.json",
    "limits.json",
    "readings-map.json",
    "keyallow-map.json",
    "local-exec.json",
    "repo-policy.json",
    "deploy.json",
    "capacity.json",
    "live-board.json",
)

MAX_BACKUPS = 20
MAX_CONFIG_BYTES = 4 * 1024 * 1024
DOCTOR_TIMEOUT_S = 5.0
PREFLIGHT_TIMEOUT_S = 20.0
MAX_CHILD_OUTPUT_BYTES = 64 * 1024
DEFAULT_LOCK_TIMEOUT_S = 5.0
LOCK_FILENAME = ".routing-config-store.lock"
BACKUP_MARK = ".bak-ui-"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_STRONG_ETAG_RE = re.compile(r'^"([0-9a-f]{64})"$')
_BACKUP_TAIL_RE = re.compile(r"^(\d{8}T\d{6}Z)(?:-(\d{1,9}))?$")
_CHILD_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")

_PREFLIGHT_SCRIPT = r"""
import json, sys
src, cfg, catalog = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, src)
try:
    from workro import route
except BaseException:
    sys.exit(3)
try:
    err = route.preflight_lanes_config(cfg, catalog_path=catalog)
except BaseException:
    sys.exit(4)
if err is not None and type(err) is not str:
    sys.exit(4)
sys.stdout.write(json.dumps({"ok": err is None, "error": err}))
"""


class RoutingConfigError(Exception):
    """Typed store error carrying an HTTP status, a machine code, a message, and optional details."""

    def __init__(self, http_status: int, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(f"{code}: {message}")
        self.http_status = http_status
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"ok": False, "code": self.code, "message": self.message}
        if self.details is not None:
            out["details"] = self.details
        return out


def _bad_request(code: str, message: str) -> RoutingConfigError:
    return RoutingConfigError(400, code, message)


def _rejected(code: str, message: str, details: Optional[Dict[str, Any]] = None) -> RoutingConfigError:
    return RoutingConfigError(422, code, message, details)


def _unique_object(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RoutingConfigError(400, "duplicate_json_key", "JSON object repeats a key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise RoutingConfigError(400, "non_finite_number", "JSON contains NaN or Infinity")


def strict_json_loads(raw: Union[str, bytes, bytearray], *, require_object: bool = True) -> Any:
    """Parse JSON, rejecting duplicate keys, NaN, Infinity, and (by default) non-object payloads."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise _bad_request("invalid_json", "payload is not UTF-8") from None
    elif type(raw) is str:
        text = raw
    else:
        raise _bad_request("invalid_json", "payload must be text")
    if len(text) > MAX_CONFIG_BYTES:
        raise RoutingConfigError(413, "payload_too_large", "payload exceeds the size limit")
    try:
        doc = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except RoutingConfigError:
        raise
    except (ValueError, RecursionError):
        raise _bad_request("invalid_json", "payload is not valid JSON") from None
    if require_object and type(doc) is not dict:
        raise _bad_request("expected_json_object", "payload must be a JSON object")
    return doc


def _serialize(doc: Dict[str, Any]) -> bytes:
    try:
        text = json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise _bad_request("invalid_json", "document cannot be written as strict JSON") from None
    return (text + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Source discovery
# ---------------------------------------------------------------------------

def _release_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _bin_roots(workro_bin: Optional[Union[str, Path]]) -> List[Path]:
    if not workro_bin:
        return []
    roots: List[Path] = []
    for candidate in (Path(workro_bin), Path(os.path.realpath(str(workro_bin)))):
        for root in (candidate.parent.parent, candidate.parent):
            if root not in roots:
                roots.append(root)
    return roots


def _has_route(src: Path) -> bool:
    return (src / "workro" / "route.py").is_file()


def discover_workro_src(
    explicit: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    workro_bin: Optional[Union[str, Path]] = None,
) -> Optional[Path]:
    """Explicit argument, then WORKRO_SRC, then the release tree, then roots above workro_bin.

    An explicit argument or env value is used as given, so a broken one fails closed later
    instead of silently falling back to another tree.
    """
    if explicit:
        return Path(explicit)
    environ = os.environ if env is None else env
    raw = environ.get("WORKRO_SRC")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    for root in [_release_root()] + _bin_roots(workro_bin):
        if _has_route(root / "src"):
            return root / "src"
    return None


def discover_catalog_file(
    explicit: Optional[Union[str, Path]] = None,
    env: Optional[Mapping[str, str]] = None,
    workro_bin: Optional[Union[str, Path]] = None,
) -> Optional[Path]:
    """Explicit argument, then WORKRO_CATALOG_FILE, then the release tree, then roots above workro_bin."""
    if explicit:
        return Path(explicit)
    environ = os.environ if env is None else env
    raw = environ.get("WORKRO_CATALOG_FILE")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip())
    for root in [_release_root()] + _bin_roots(workro_bin):
        candidate = root / "catalog" / "model-info.json"
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Built-in checks (Stage 2a)
# ---------------------------------------------------------------------------

def _text(value: Any) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def _norm(value: Any) -> Optional[str]:
    return value.strip() if type(value) is str and value.strip() else None


def _disabled_set(routing: Mapping[str, Any]) -> FrozenSet[str]:
    out = set()
    for item in routing.get("disabled_models") or ():
        if isinstance(item, dict) and _norm(item.get("model")):
            out.add(item["model"].strip().lower())
    return frozenset(out)


def _check_routing_shape(doc: Dict[str, Any]) -> None:
    unknown = set(doc) - ALLOWED_ROUTING_TOP_KEYS
    if unknown:
        raise _rejected("unknown_routing_key", "routing.json has a top-level key that is not allowed")
    if REQUIRED_ROUTING_TOP_KEYS - set(doc):
        raise _rejected("schema_invalid", "routing.json is missing a required top-level key")
    ratings = doc["ratings"]
    if type(ratings) is not list or type(doc["groups"]) is not dict or type(doc["group_members"]) is not dict:
        raise _rejected("schema_invalid", "routing.json ratings, groups, or group_members has the wrong type")
    seen = set()
    for rating in ratings:
        if type(rating) is not dict or not all(_text(rating.get(name)) for name in IMMUTABLE_RATING_FIELDS):
            raise _rejected("schema_invalid", "a rating is missing a required text field")
        priority = rating.get("priority")
        if type(priority) is not int or priority < 0 or "effort" not in rating:
            raise _rejected("schema_invalid", "a rating has an invalid priority or no effort")
        if "launch_model" in rating and not _text(rating["launch_model"]):
            raise _rejected("schema_invalid", "a rating launch_model is not clean text")
        if rating["id"] in seen:
            raise _rejected("schema_invalid", "two ratings share one id")
        seen.add(rating["id"])
    disabled = doc.get("disabled_models", [])
    if type(disabled) is not list or any(
        type(item) is not dict or set(item) != {"model", "source"}
        or not _text(item["model"]) or not _text(item["source"])
        for item in disabled
    ):
        raise _rejected("schema_invalid", "disabled_models must list {model, source} objects")
    for name in ("agent_placement_bans", "tier_table", "paid_allow", "model_family", "state_machine_paths"):
        if name in doc and type(doc[name]) is not list:
            raise _rejected("schema_invalid", "a routing.json list field has the wrong type")
    for name in ("paid_accounts", "account_windows", "group_sources", "native_cloud_local_ban", "model_tiers"):
        if name in doc and type(doc[name]) is not dict:
            raise _rejected("schema_invalid", "a routing.json object field has the wrong type")


def _check_lanes_shape(doc: Dict[str, Any]) -> None:
    if set(doc) != ALLOWED_LANES_TOP_KEYS:
        raise _rejected("schema_invalid", "lanes.json must hold exactly stages and lanes")
    stages, lanes = doc["stages"], doc["lanes"]
    if type(stages) is not list or not stages or type(lanes) is not list or not lanes:
        raise _rejected("schema_invalid", "lanes.json stages and lanes must be non-empty lists")
    if any(type(stage) is not dict or not _text(stage.get("name")) for stage in stages):
        raise _rejected("schema_invalid", "a stage has no name")
    seen = set()
    for lane in lanes:
        if (type(lane) is not dict or not all(_text(lane.get(name)) for name in ("id", "agent", "placement"))
                or lane.get("status") not in LANE_STATUSES):
            raise _rejected("schema_invalid", "a lane is missing id, agent, placement, or a known status")
        if "paused" in lane and type(lane["paused"]) is not bool:
            raise _rejected("schema_invalid", "a lane paused flag is not a boolean")
        if lane["id"] in seen:
            raise _rejected("schema_invalid", "two lanes share one id")
        seen.add(lane["id"])


def _lane_has_contract(lane: Mapping[str, Any]) -> bool:
    codes = lane.get("reject_codes")
    return (all(_norm(lane.get(name)) is not None for name in LANE_CONTRACT_TEXT_FIELDS)
            and type(codes) is list and bool(codes))


def _lane_active(lane: Mapping[str, Any]) -> bool:
    return lane.get("status") == "live" and lane.get("paused") is not True


def _check_routing_rules(routing: Dict[str, Any]) -> None:
    disabled = _disabled_set(routing)
    if any(model not in disabled for model in CORE_DISABLED_MODELS):
        raise _rejected("core_disabled_model_locked", "auto, fast, default, and inherit must stay disabled")
    hits = []
    for rating in routing["ratings"]:
        launch = rating.get("launch_model")
        if launch is None or rating["model"].lower() in disabled:
            continue
        names = {launch.lower()}
        parts = launch.split("/")
        if len(parts) == 3:
            names.add(parts[2].lower())
        if names & disabled:
            hits.append(rating["id"])
    if hits:
        raise _rejected(
            "disabled_model_in_launch_model",
            "a disabled model is still the launch_model of an active rating",
            {"ratings": hits},
        )


def _check_coverage(routing: Mapping[str, Any], lanes: Mapping[str, Any]) -> None:
    disabled = _disabled_set(routing)
    live_agents = {lane["agent"] for lane in lanes["lanes"] if lane.get("status") == "live"}
    missing = [
        task_type for task_type in REQUIRED_TASK_TYPES
        if not any(
            rating["task_type"] == task_type and rating["model"].lower() not in disabled
            and rating["agent"] in live_agents
            for rating in routing["ratings"]
        )
    ]
    if missing:
        raise _rejected(
            "task_type_coverage",
            "each of implement, review, and diagnose needs an enabled rating with a live lane",
            {"task_types": missing},
        )


def _check_rating_transition(old: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    before = {r.get("id"): r for r in old.get("ratings") or () if isinstance(r, dict)}
    changed = [
        rating["id"] for rating in new["ratings"]
        if rating["id"] in before
        and any(before[rating["id"]].get(name) != rating.get(name) for name in IMMUTABLE_RATING_FIELDS)
    ]
    if changed:
        raise _rejected("immutable_rating_field", "a locked rating field was changed", {"ratings": changed})


def _check_lane_transition(old: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    before = {l.get("id"): l for l in old.get("lanes") or () if isinstance(l, dict)}
    for lane in new["lanes"]:
        prior = before.get(lane["id"])
        was, now = (prior.get("status") if prior else None), lane["status"]
        if was == now:
            continue
        if "forbidden" in (was, now):
            raise _rejected("lane_forbidden_locked", "a forbidden lane cannot be toggled", {"lane": lane["id"]})
        if "entry_present_unprobed" in (was, now):
            raise _rejected("lane_unprobed_locked", "an unprobed lane cannot be toggled", {"lane": lane["id"]})
        if now == "live" and not _lane_has_contract(lane):
            raise _rejected("lane_contract_missing", "a lane without a full contract cannot go live", {"lane": lane["id"]})
    for lane_id, prior in before.items():
        if prior.get("status") == "forbidden" and all(lane["id"] != lane_id for lane in new["lanes"]):
            raise _rejected("lane_forbidden_locked", "a forbidden lane cannot be removed", {"lane": lane_id})


def _check_live_lane_kept(old: Optional[Mapping[str, Any]], new: Mapping[str, Any]) -> None:
    if any(_lane_active(lane) for lane in new["lanes"]):
        return
    if any(lane.get("status") == "live" and not _lane_has_contract(lane) for lane in new["lanes"]):
        raise _rejected("lane_contract_missing", "a live lane has no full contract")
    raise _rejected("last_live_lane", "the last active live lane cannot be stopped")


def validate_builtin(
    target: str,
    candidate: Dict[str, Any],
    other: Dict[str, Any],
    previous: Optional[Dict[str, Any]],
) -> None:
    """Stage 2a. ``previous`` is the live document for a save and None for a rollback."""
    if target == "routing":
        routing, lanes = candidate, other
    else:
        routing, lanes = other, candidate
    _check_routing_shape(routing)
    _check_lanes_shape(lanes)
    if target == "routing":
        _check_routing_rules(routing)
        if previous is not None:
            _check_rating_transition(previous, routing)
    else:
        if previous is not None:
            _check_lane_transition(previous, lanes)
        _check_live_lane_kept(previous, lanes)
    _check_coverage(routing, lanes)


# ---------------------------------------------------------------------------
# Bounded child processes
# ---------------------------------------------------------------------------

def _kill(proc: "subprocess.Popen[bytes]") -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


def run_bounded(
    argv: Sequence[str], *, env: Mapping[str, str], cwd: str, timeout_s: float,
    max_bytes: int = MAX_CHILD_OUTPUT_BYTES,
) -> Tuple[str, Optional[int], bytes]:
    """Run argv with a deadline and an output cap. Returns (state, returncode, stdout).

    state is one of ok, timeout, oversized, spawn_failed. The child is killed in every non-ok case.
    """
    try:
        proc = subprocess.Popen(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(env), cwd=cwd, close_fds=True, start_new_session=True,
        )
    except (OSError, ValueError):
        return "spawn_failed", None, b""
    deadline = time.monotonic() + timeout_s
    chunks: Dict[str, List[bytes]] = {"out": [], "err": []}
    sizes = {"out": 0, "err": 0}
    state = "ok"
    selector = selectors.DefaultSelector()
    try:
        assert proc.stdout is not None and proc.stderr is not None
        selector.register(proc.stdout, selectors.EVENT_READ, "out")
        selector.register(proc.stderr, selectors.EVENT_READ, "err")
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                state = "timeout"
                break
            for key, _ in selector.select(min(remaining, 0.25)):
                data = os.read(key.fileobj.fileno(), 65536)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                sizes[key.data] += len(data)
                if sizes[key.data] > max_bytes:
                    state = "oversized"
                    break
                chunks[key.data].append(data)
            if state != "ok":
                break
        if state == "ok":
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                state = "timeout"
    finally:
        selector.close()
        if state != "ok" or proc.poll() is None:
            _kill(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    return state, proc.returncode, b"".join(chunks["out"])


# ---------------------------------------------------------------------------
# File primitives
# ---------------------------------------------------------------------------

def _read_private_file(directory: Path, name: str, *, missing_status: int = 404) -> bytes:
    """Read one regular 0600 file without following a symlink."""
    try:
        fd = os.open(str(directory / name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise RoutingConfigError(missing_status, "config_missing", f"{name} does not exist") from None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise _bad_request("symlink_rejected", f"{name} is a symbolic link") from None
        raise RoutingConfigError(500, "config_unreadable", f"{name} cannot be read") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _bad_request("not_regular_file", f"{name} is not a regular file")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise _bad_request("file_mode_invalid", f"{name} must have mode 0600")
        if st.st_size > MAX_CONFIG_BYTES:
            raise RoutingConfigError(413, "payload_too_large", f"{name} exceeds the size limit")
        data = b""
        while len(data) <= MAX_CONFIG_BYTES:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            data += chunk
        return data
    except OSError:
        raise RoutingConfigError(500, "config_unreadable", f"{name} cannot be read") from None
    finally:
        os.close(fd)


def _write_private_file(path: Path, data: bytes) -> None:
    """Create a new 0600 file exclusively, write it fully, and fsync it."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(str(path))
        except OSError:
            pass
        raise
    os.close(fd)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _backup_key(name: str, filename: str) -> Optional[Tuple[str, int]]:
    prefix = filename + BACKUP_MARK
    if not name.startswith(prefix):
        return None
    match = _BACKUP_TAIL_RE.fullmatch(name[len(prefix):])
    if match is None:
        return None
    return match.group(1), int(match.group(2) or 0)


class RoutingConfigStore:
    """Atomic single-file save and rollback for routing.json and lanes.json in one config directory."""

    def __init__(
        self,
        config_dir: Union[str, Path],
        *,
        workro_bin: Optional[Union[str, Path]] = None,
        workro_src: Optional[Union[str, Path]] = None,
        catalog_file: Optional[Union[str, Path]] = None,
        env: Optional[Mapping[str, str]] = None,
        on_change: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
        doctor_timeout_s: float = DOCTOR_TIMEOUT_S,
        preflight_timeout_s: float = PREFLIGHT_TIMEOUT_S,
        clock: Callable[[], float] = time.time,
        python_bin: Optional[str] = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self._env: Mapping[str, str] = os.environ if env is None else env
        self.workro_bin = str(workro_bin) if workro_bin else None
        self.workro_src = discover_workro_src(workro_src, self._env, workro_bin)
        self.catalog_file = discover_catalog_file(catalog_file, self._env, workro_bin)
        self._on_change = on_change
        self._lock_timeout_s = float(lock_timeout_s)
        self._doctor_timeout_s = float(doctor_timeout_s)
        self._preflight_timeout_s = float(preflight_timeout_s)
        self._clock = clock
        self._python_bin = python_bin or sys.executable or "python3"
        self._mutex = threading.Lock()
        self._revisions: Dict[str, Tuple[int, str]] = {}

    # -- reading ----------------------------------------------------------

    def _check_dir(self) -> None:
        try:
            st = os.lstat(str(self.config_dir))
        except OSError:
            raise RoutingConfigError(404, "config_dir_missing", "config directory does not exist") from None
        if stat.S_ISLNK(st.st_mode):
            raise _bad_request("symlink_rejected", "config directory is a symbolic link")
        if not stat.S_ISDIR(st.st_mode):
            raise _bad_request("config_dir_invalid", "config directory is not a directory")
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise _bad_request("config_dir_mode_invalid", "config directory must have mode 0700")

    def _revision_for(self, target: str, sha: str) -> int:
        """Process-local revision: starts at 1 and moves whenever the file content is seen to change."""
        with self._mutex:
            number, known = self._revisions.get(target, (0, ""))
            if known != sha:
                number += 1
                self._revisions[target] = (number, sha)
            return number

    def _read_target(self, target: str) -> Tuple[bytes, Dict[str, Any], str, int]:
        name = TARGET_FILES[target]
        data = _read_private_file(self.config_dir, name)
        try:
            doc = strict_json_loads(data)
        except RoutingConfigError as exc:
            raise RoutingConfigError(500, "live_config_invalid", f"{name} on disk is not strict JSON",
                                     {"cause": exc.code}) from None
        sha = _sha256(data)
        return data, doc, sha, self._revision_for(target, sha)

    def list_backups(self, target: str) -> List[str]:
        """Backup names written by this store for one target, newest first."""
        self._require_target(target)
        filename = TARGET_FILES[target]
        try:
            names = os.listdir(str(self.config_dir))
        except OSError:
            return []
        keyed = [(key, name) for name in names for key in [_backup_key(name, filename)] if key is not None]
        return [name for _, name in sorted(keyed, reverse=True)]

    def get_state(self) -> Dict[str, Any]:
        """Current documents, sha256, ETag, revision, and backups. Never writes to disk."""
        self._check_dir()
        files: Dict[str, Any] = {}
        for target in TARGET_FILES:
            _, doc, sha, revision = self._read_target(target)
            files[target] = {
                "revision": revision,
                "sha256": sha,
                "etag": '"' + sha + '"',
                "doc": doc,
                "backups": self.list_backups(target),
            }
        return {"ok": True, "files": files}

    # -- preconditions ----------------------------------------------------

    @staticmethod
    def _require_target(target: Any) -> None:
        if type(target) is not str or target not in TARGET_FILES:
            raise _bad_request("invalid_target", "target must be routing or lanes")

    @staticmethod
    def _parse_preconditions(
        if_match: Any, expected_version_sha256: Any, expected_revision: Any,
    ) -> Tuple[Optional[str], Optional[str], Optional[int]]:
        if if_match is None and expected_version_sha256 is None and expected_revision is None:
            raise RoutingConfigError(
                428, "precondition_required",
                "send If-Match, expected_version_sha256, or expected_revision",
            )
        etag_sha = None
        if if_match is not None:
            match = _STRONG_ETAG_RE.fullmatch(if_match.strip()) if type(if_match) is str else None
            if match is None:
                raise _bad_request("invalid_if_match", "If-Match must be one strong ETag; * and W/ are refused")
            etag_sha = match.group(1)
        if expected_version_sha256 is not None and (
            type(expected_version_sha256) is not str or _SHA256_RE.fullmatch(expected_version_sha256) is None
        ):
            raise _bad_request("invalid_expected_version", "expected_version_sha256 must be 64 lowercase hex chars")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise _bad_request("invalid_expected_revision", "expected_revision must be a positive integer")
        return etag_sha, expected_version_sha256, expected_revision

    @staticmethod
    def _check_preconditions(
        wanted: Tuple[Optional[str], Optional[str], Optional[int]], sha: str, revision: int,
    ) -> None:
        etag_sha, version_sha, wanted_revision = wanted
        if ((etag_sha is not None and etag_sha != sha) or (version_sha is not None and version_sha != sha)
                or (wanted_revision is not None and wanted_revision != revision)):
            raise RoutingConfigError(
                409, "version_conflict", "the file changed since it was read",
                {"current_revision": revision, "current_sha256": sha},
            )

    # -- locking ----------------------------------------------------------

    def _acquire_lock(self) -> int:
        path = str(self.config_dir / LOCK_FILENAME)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise _bad_request("symlink_rejected", "lock file is a symbolic link") from None
            raise RoutingConfigError(500, "lock_unavailable", "lock file cannot be opened") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
                raise _bad_request("lock_file_invalid", "lock file must be a regular 0600 file")
            deadline = time.monotonic() + self._lock_timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES):
                        raise RoutingConfigError(500, "lock_unavailable", "lock cannot be taken") from None
                if time.monotonic() >= deadline:
                    raise RoutingConfigError(503, "lock_busy", "another change is in progress; retry shortly")
                time.sleep(0.02)
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _release_lock(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # -- stage 2 ----------------------------------------------------------

    def _child_env(self, stage_dir: str) -> Dict[str, str]:
        env = {name: self._env[name] for name in _CHILD_ENV_KEEP if isinstance(self._env.get(name), str)}
        env.setdefault("PATH", "/usr/bin:/bin")
        env["WORKRO_CONFIG_DIR"] = stage_dir
        return env

    def _make_stage_dir(self, target: str, candidate_bytes: bytes) -> str:
        base = Path(tempfile.gettempdir()).resolve()
        stage = tempfile.mkdtemp(prefix="routing-stage-", dir=str(base))
        try:
            os.chmod(stage, 0o700)
            if os.path.realpath(stage) != stage:
                raise _rejected("stage_unavailable", "staging directory is not symlink-free")
            for name in STAGE_COPY_ALLOWLIST:
                if name == TARGET_FILES[target]:
                    data = candidate_bytes
                else:
                    try:
                        data = _read_private_file(self.config_dir, name)
                    except RoutingConfigError as exc:
                        if exc.code == "config_missing":
                            continue
                        raise
                _write_private_file(Path(stage) / name, data)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        return stage

    def _run_doctor(self, stage_dir: str) -> None:
        if not self.workro_bin:
            raise _rejected("doctor_rejected", "workro doctor is unavailable", {"reason": "workro_bin_unset"})
        state, returncode, stdout = run_bounded(
            [self.workro_bin, "doctor"], env=self._child_env(stage_dir), cwd=stage_dir,
            timeout_s=self._doctor_timeout_s,
        )
        if state != "ok":
            raise _rejected("doctor_rejected", "workro doctor did not finish cleanly", {"reason": state})
        try:
            report = strict_json_loads(stdout)
        except RoutingConfigError:
            raise _rejected("doctor_rejected", "workro doctor gave no JSON report", {"reason": "bad_output"}) from None
        findings = report.get("findings")
        if returncode != 0 or report.get("ok") is not True or findings != []:
            checks = sorted({
                item["check"] for item in findings if isinstance(item, dict) and type(item.get("check")) is str
            })[:20] if type(findings) is list else []
            raise _rejected("doctor_rejected", "workro doctor reported findings",
                            {"reason": "findings", "checks": checks})

    def _run_preflight(self, stage_dir: str) -> None:
        src, catalog = self.workro_src, self.catalog_file
        if src is None or catalog is None or not _has_route(src) or not Path(catalog).is_file():
            raise _rejected("preflight_unavailable", "the workro source or catalog cannot be loaded")
        state, returncode, stdout = run_bounded(
            [self._python_bin, "-I", "-B", "-c", _PREFLIGHT_SCRIPT, str(src), stage_dir, str(catalog)],
            env=self._child_env(stage_dir), cwd=stage_dir, timeout_s=self._preflight_timeout_s,
        )
        if state != "ok" or returncode != 0:
            raise _rejected("preflight_unavailable", "the routing preflight could not run",
                            {"reason": state if state != "ok" else "exit_nonzero"})
        try:
            report = strict_json_loads(stdout)
        except RoutingConfigError:
            raise _rejected("preflight_unavailable", "the routing preflight gave no report") from None
        error = report.get("error")
        if report.get("ok") is not True or error is not None:
            reason = error.split(" ", 1)[0].rstrip(":")[:80] if type(error) is str else "unknown"
            raise _rejected("preflight_rejected", "the routing preflight refused this config", {"reason": reason})

    def _stage_two(
        self, target: str, candidate: Dict[str, Any], candidate_bytes: bytes,
        other: Dict[str, Any], previous: Optional[Dict[str, Any]],
    ) -> None:
        validate_builtin(target, candidate, other, previous)
        stage = self._make_stage_dir(target, candidate_bytes)
        try:
            self._run_doctor(stage)
            self._run_preflight(stage)
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    # -- stage 3 ----------------------------------------------------------

    def _new_backup(self, filename: str, data: bytes) -> str:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self._clock()))
        base = filename + BACKUP_MARK + stamp
        taken = [
            key[1] for name in os.listdir(str(self.config_dir))
            for key in [_backup_key(name, filename)] if key is not None and key[0] == stamp
        ]
        serial = max(taken) + 1 if taken else 0
        while True:
            name = base if serial == 0 else f"{base}-{serial}"
            try:
                _write_private_file(self.config_dir / name, data)
                return name
            except FileExistsError:
                serial += 1

    def _prune_backups(self, target: str, keep: str) -> List[str]:
        removed = []
        for name in self.list_backups(target)[MAX_BACKUPS:]:
            if name == keep:
                continue
            try:
                os.unlink(str(self.config_dir / name))
                removed.append(name)
            except OSError:
                pass
        return removed

    def _commit(self, target: str, live_bytes: bytes, new_bytes: bytes) -> Dict[str, Any]:
        filename = TARGET_FILES[target]
        backup = self._new_backup(filename, live_bytes)
        tmp = self.config_dir / f".{filename}.tmp-ui-{os.getpid()}-{secrets.token_hex(6)}"
        _write_private_file(tmp, new_bytes)
        try:
            os.replace(str(tmp), str(self.config_dir / filename))
        except BaseException:
            try:
                os.unlink(str(tmp))
            except OSError:
                pass
            raise
        _fsync_dir(self.config_dir)
        pruned = self._prune_backups(target, backup)
        sha = _sha256(new_bytes)
        with self._mutex:
            number = self._revisions.get(target, (0, ""))[0] + 1
            self._revisions[target] = (number, sha)
        result: Dict[str, Any] = {
            "ok": True, "target": target, "revision": number, "sha256": sha, "etag": '"' + sha + '"',
            "backup": backup, "pruned": pruned,
        }
        if self._on_change is not None:
            try:
                self._on_change(target, dict(result))
            except Exception:
                result["on_change_failed"] = True
        return result

    def _apply(
        self, target: str, wanted: Tuple[Optional[str], Optional[str], Optional[int]],
        build: Callable[[], Tuple[Dict[str, Any], bytes]], *, transition: bool,
    ) -> Dict[str, Any]:
        self._check_dir()
        lock_fd = self._acquire_lock()
        try:
            live_bytes, live_doc, sha, revision = self._read_target(target)
            self._check_preconditions(wanted, sha, revision)
            other_target = "lanes" if target == "routing" else "routing"
            _, other_doc, _, _ = self._read_target(other_target)
            candidate, candidate_bytes = build()
            self._stage_two(target, candidate, candidate_bytes, other_doc, live_doc if transition else None)
            try:
                return self._commit(target, live_bytes, candidate_bytes)
            except OSError:
                raise RoutingConfigError(500, "commit_failed", "the change could not be written") from None
        finally:
            self._release_lock(lock_fd)

    # -- public changes ---------------------------------------------------

    def save(
        self,
        target: str,
        payload: Union[str, bytes, bytearray, Dict[str, Any]],
        *,
        if_match: Optional[str] = None,
        expected_version_sha256: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Replace one config file after optimistic-concurrency and Stage-2 checks."""
        self._require_target(target)
        wanted = self._parse_preconditions(if_match, expected_version_sha256, expected_revision)
        if type(payload) is dict:
            candidate = strict_json_loads(_serialize(payload))
        else:
            candidate = strict_json_loads(payload)
        candidate_bytes = _serialize(candidate)
        return self._apply(target, wanted, lambda: (candidate, candidate_bytes), transition=True)

    def rollback(
        self,
        target: str,
        backup_name: str,
        *,
        if_match: Optional[str] = None,
        expected_version_sha256: Optional[str] = None,
        expected_revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Restore one backup written by this store. The live file is backed up first, so this is reversible.

        The backup passes the same Stage-2 checks as a save, except the old-versus-new field
        locks: a backup is an earlier live state, not an edit of the current one.
        """
        self._require_target(target)
        wanted = self._parse_preconditions(if_match, expected_version_sha256, expected_revision)
        if type(backup_name) is not str or _backup_key(backup_name, TARGET_FILES[target]) is None:
            raise _bad_request("invalid_backup_name", "backup name does not belong to this target")

        def build() -> Tuple[Dict[str, Any], bytes]:
            try:
                data = _read_private_file(self.config_dir, backup_name)
            except RoutingConfigError as exc:
                if exc.code == "config_missing":
                    raise RoutingConfigError(404, "backup_missing", "backup does not exist") from None
                raise
            try:
                return strict_json_loads(data), data
            except RoutingConfigError as exc:
                raise _rejected("backup_invalid", "backup is not strict JSON", {"cause": exc.code}) from None

        return self._apply(target, wanted, build, transition=False)
