"""Single-file atomic store for the operator routing.json and lanes.json (Python 3.9+ stdlib only).

One save or rollback changes exactly one of the two files. Every change passes three checks
against a private staged copy of the config directory before the live file is replaced:

  (a) built-in structure, launch_model, disabled_models, lane status, and task_type rules;
  (b) a bounded ``workro doctor`` run against the staged copy;
  (c) the real ``workro.route.preflight_lanes_config`` in an isolated interpreter.

Reads never write to disk. A failed check leaves the live file untouched.
"""

from __future__ import annotations

from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

# Stage 2a uses the bundled engine. Only the isolated preflight loads operator-selected code.
_RELEASE_ROOT = Path(__file__).resolve().parents[2]
if str(_RELEASE_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_RELEASE_ROOT / "src"))

from workro import policy, route, schema

TARGET_FILES: Dict[str, str] = {"routing": "routing.json", "lanes": "lanes.json"}

ALLOWED_ROUTING_TOP_KEYS: FrozenSet[str] = frozenset({
    "ratings", "groups", "group_members", "paid_accounts", "account_windows", "group_sources",
    "disabled_models", "agent_placement_bans", "tier_table", "paid_allow", "model_family",
    "shadow_routing", "native_cloud_local_ban", "state_machine_paths", "model_tiers",
})

CORE_DISABLED_MODELS = ("auto", "fast", "default", "inherit")
IMMUTABLE_RATING_FIELDS = ("id", "source", "task_type", "agent", "family", "group", "model")
REQUIRED_TASK_TYPES = ("implement", "review", "diagnose")
LANE_CONTRACT_TEXT_FIELDS = ("entry", "submit_point", "probe")

# No directory globbing: credentials and .env files must never reach the stage.
STAGE_COPY_ALLOWLIST = (
    "routing.json", "lanes.json", "limits.json", "readings-map.json", "keyallow-map.json",
    "local-exec.json", "repo-policy.json", "legacy-repo-policy.json", "deploy.json", "capacity.json",
    "live-board.json",
)

# External gateway catalog degradation must remain advisory during live-board saves so operators
# can still disable broken lanes or reroute traffic.
DOCTOR_ADVISORY_CHECKS: FrozenSet[str] = frozenset({"catalog_parse_failed"})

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
_SAFE_LEGACY_POLICY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json$")
_CHILD_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
# Non-secret locations read by the doctor's grok-vm and capacity checks.
_DOCTOR_ENV_KEEP = (
    "PROVIDER_CMD", "LEGION_CLOUD_LANE_FILE", "WORKRO_CLOUD_LANE_FILE",
    "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX", "WORKRO_INSTABOX_KEY_DIR", "WORKRO_VM_STATE_BASE",
    "WORKRO_CAPACITY_SCRIPT",
)
# Non-secret config.json keys needed by staged doctor (grok-vm provider + gateway_snapshot + legacy policy ref).
_STAGED_CONFIG_KEYS = (
    "vm_provider_cmd",
    "gateway_cmd",
    "gateway_argv",
    "gateway_gateways",
    "gateway_prefix",
    "gateway_not_providers",
    "gateway_channel_of",
    "gateway_subscription_providers",
    "gateway_usage_window",
    "gateway_origin",
    "gateway_timeout_s",
    "gateway_max_output_bytes",
    "agy_quota_argv",
    "agy_quota_account",
    "legacy_repo_policy_path",
)

_PREFLIGHT_SCRIPT = r"""
import json, sys
from pathlib import Path
src, cfg, catalog = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, src)
try:
    from workro import route
    if Path(route.__file__).resolve() != (Path(src) / "workro" / "route.py").resolve():
        sys.exit(3)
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
    try:
        return schema.unique_object(pairs)
    except ValueError:
        raise _bad_request("duplicate_json_key", "JSON object repeats a key") from None


def _reject_constant(_name: str) -> Any:
    raise RoutingConfigError(400, "non_finite_number", "JSON contains NaN or Infinity")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        _reject_constant(token)
    return value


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
        doc = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
                         parse_float=_finite_float)
    except (ValueError, RecursionError):
        raise _bad_request("invalid_json", "payload is not valid JSON") from None
    if require_object and type(doc) is not dict:
        raise _bad_request("expected_json_object", "payload must be a JSON object")
    return doc


def _serialize(doc: Dict[str, Any]) -> bytes:
    try:
        text = json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False)
        data = (text + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise _bad_request("invalid_json", "document cannot be written as strict JSON") from None
    if len(data) > MAX_CONFIG_BYTES:
        raise RoutingConfigError(413, "payload_too_large", "formatted document exceeds the size limit")
    return data


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Source discovery
# ---------------------------------------------------------------------------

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
    for root in [_RELEASE_ROOT] + _bin_roots(workro_bin):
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
    for root in [_RELEASE_ROOT] + _bin_roots(workro_bin):
        candidate = root / "catalog" / "model-info.json"
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Built-in checks (Stage 2a)
# ---------------------------------------------------------------------------

def _check_routing_shape(doc: Dict[str, Any]) -> None:
    if set(doc) - ALLOWED_ROUTING_TOP_KEYS:
        raise _rejected("unknown_routing_key", "routing.json has a top-level key that is not allowed")
    _, ban_error = route.parse_native_cloud_local_ban(doc)
    if ban_error:
        raise _rejected("preflight_rejected", "invalid local placement ban", {"reason": ban_error})
    if not schema.validate(doc, route._EXTENDED_ROUTING) or route._seen_duplicate(doc["ratings"], "id"):
        raise _rejected("schema_invalid", "routing.json does not match the routing schema")


def _lane_has_contract(lane: Mapping[str, Any]) -> bool:
    return (all(schema.validate(lane.get(name), schema.TEXT) for name in LANE_CONTRACT_TEXT_FIELDS)
            and schema.validate(lane.get("reject_codes"), schema.REJECT_CODES))


def _check_routing_rules(routing: dict, lanes: dict, disabled: FrozenSet[str]) -> None:
    if any(model not in disabled for model in CORE_DISABLED_MODELS):
        raise _rejected("core_disabled_model_locked", "auto, fast, default, and inherit must stay disabled")
    hits = []
    for rating in routing["ratings"]:
        launch = rating.get("launch_model")
        if launch is None or rating["model"].lower() in disabled:
            continue
        names = {launch.lower()}
        parts = route.parse_qualified_launch_model(launch)
        if parts is not None:
            names.add(parts[2].lower())
        if names & disabled:
            hits.append(rating["id"])
    if hits:
        raise _rejected(
            "disabled_model_in_launch_model",
            "a disabled model is still the launch_model of an active rating",
            {"ratings": hits},
        )

    invalid, unqualified = route._partition_launch_models(routing, lanes)
    if invalid or unqualified:
        reason = "invalid_launch_model" if invalid else "launch_model_unqualified"
        raise _rejected("preflight_rejected", "invalid launch model", {"reason": reason})


def _check_coverage(routing: dict, lanes: dict, disabled: FrozenSet[str]) -> None:
    now = datetime.now(timezone.utc)
    live_agents = {lane["agent"] for lane in lanes["lanes"]
                   if lane["status"] == "live" and not route._lane_paused(lane, now)}
    if not live_agents:
        raise _rejected("last_live_lane", "the last active live lane cannot be stopped")
    covered = {rating["task_type"] for rating in routing["ratings"]
               if rating["agent"] in live_agents and route._normalize_model(rating["model"], disabled)}
    missing = [task for task in REQUIRED_TASK_TYPES if task not in covered]
    if missing:
        raise _rejected(
            "task_type_coverage",
            "each of implement, review, and diagnose needs an enabled rating with a live lane",
            {"task_types": missing},
        )


def _check_rating_transition(old: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    before = _by_id(old, "ratings")
    after = _by_id(new, "ratings")
    changed = sorted(key for key in before.keys() | after.keys()
                     if key not in before or key not in after
                     or any(before[key].get(k) != after[key].get(k) for k in IMMUTABLE_RATING_FIELDS))
    if changed:
        raise _rejected("immutable_rating_field", "a locked rating field was changed", {"ratings": changed})


def _by_id(doc: Mapping[str, Any], field: str) -> Dict[str, dict]:
    rows = doc.get(field)
    if type(rows) is not list or not rows or any(
        type(row) is not dict or type(row.get("id")) is not str for row in rows
    ):
        raise _rejected("schema_invalid", "expected records with string ids")
    return {row["id"]: row for row in rows}


def _check_lane_transition(old: Mapping[str, Any], new: Mapping[str, Any]) -> None:
    # Report locked transitions even if the proposed status also invalidates the contract.
    before = _by_id(old, "lanes")
    after = _by_id(new, "lanes")
    for key in sorted(before.keys() | after.keys()):
        prior, lane = before.get(key, {}), after.get(key, {})
        was, now = prior.get("status"), lane.get("status")
        if was == now == "live" and prior.get("probe") and "probe" not in lane:
            raise _rejected("lane_contract_missing", "a live lane must keep its contract", {"lane": key})
        if (was == now and prior.get("paused", False) == lane.get("paused", False)
                and prior.get("paused_until") == lane.get("paused_until")):
            continue
        if "forbidden" in (was, now):
            raise _rejected("lane_forbidden_locked", "a forbidden lane cannot be toggled", {"lane": key})
        if "entry_present_unprobed" in (was, now):
            raise _rejected("lane_unprobed_locked", "an unprobed lane cannot be toggled", {"lane": key})
        if (now == "live" and not _lane_has_contract(lane)) or (prior and not _lane_has_contract(prior)):
            raise _rejected("lane_contract_missing", "a lane without a full contract cannot be toggled", {"lane": key})


def validate_builtin(
    target: str,
    candidate: Dict[str, Any],
    other: Dict[str, Any],
    previous: Optional[Dict[str, Any]],
) -> None:
    """Validate both staged documents and enforce the same field locks on save and rollback."""
    routing, lanes = (candidate, other) if target == "routing" else (other, candidate)
    _check_routing_shape(routing)
    valid_lanes = route._valid_lanes_config(lanes)
    if valid_lanes:
        disabled = route._disabled_model_set(routing)
        _check_routing_rules(routing, lanes, disabled)
        _check_coverage(routing, lanes, disabled)
    if target == "lanes" and previous is not None:
        _check_lane_transition(previous, lanes)
    if not valid_lanes:
        raise _rejected("schema_invalid", "lanes.json does not match the lanes schema")
    if target == "routing" and previous is not None:
        _check_rating_transition(previous, routing)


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
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise RoutingConfigError(413, "payload_too_large", f"{name} exceeds the size limit")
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
        if not math.isfinite(self._lock_timeout_s) or self._lock_timeout_s < 0:
            raise ValueError("lock_timeout_s must be finite and nonnegative")
        self._doctor_timeout_s = min(DOCTOR_TIMEOUT_S, float(doctor_timeout_s))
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

    def _child_env(self, stage_dir: str, extra: Sequence[str] = ()) -> Dict[str, str]:
        keep = _CHILD_ENV_KEEP + tuple(extra)
        env = {
            name: self._env[name] for name in keep
            if isinstance(self._env.get(name), str) and (name != "WORKRO_CAPACITY_SCRIPT" or self._env[name])
        }
        cap_script = self._env.get("WORKRO_CAPACITY_SCRIPT")
        if isinstance(cap_script, str) and cap_script:
            env["WORKRO_CAPACITY_SCRIPT"] = cap_script
        env.setdefault("PATH", "/usr/bin:/bin")
        env["WORKRO_CONFIG_DIR"] = stage_dir
        return env

    @staticmethod
    def _safe_staged_legacy_policy_name(raw: Any) -> Optional[str]:
        """Return a safe same-dir .json filename for a legacy repo policy, or None."""
        if type(raw) is not str or not raw or raw != raw.strip():
            return None
        if ".." in raw or "/" in raw or "\\" in raw or "\x00" in raw:
            return None
        if raw == "config.json" or _SAFE_LEGACY_POLICY_NAME_RE.fullmatch(raw) is None:
            return None
        return raw

    def _run_doctor(self, stage_dir: str) -> List[Dict[str, str]]:
        if not self.workro_bin:
            raise _rejected("doctor_rejected", "workro doctor is unavailable", {"reason": "workro_bin_unset"})
        state, returncode, stdout = run_bounded(
            [self.workro_bin, "doctor"], env=self._child_env(stage_dir, _DOCTOR_ENV_KEEP), cwd=stage_dir,
            timeout_s=self._doctor_timeout_s,
        )
        if state != "ok":
            raise _rejected("doctor_rejected", "workro doctor did not finish cleanly", {"reason": state})
        try:
            report = strict_json_loads(stdout)
        except RoutingConfigError:
            raise _rejected("doctor_rejected", "workro doctor gave no JSON report", {"reason": "bad_output"}) from None
        findings = report.get("findings")
        ok = report.get("ok")
        if type(ok) is not bool or type(findings) is not list:
            checks = sorted({
                item["check"] for item in findings if isinstance(item, dict) and type(item.get("check")) is str
            })[:20] if type(findings) is list else []
            raise _rejected("doctor_rejected", "workro doctor reported findings",
                            {"reason": "findings", "checks": checks})

        blocking: List[Any] = []
        advisory_checks: List[str] = []
        has_advisory_error = False
        for item in findings:
            if type(item) is not dict or type(item.get("check")) is not str:
                blocking.append(item)
                continue
            check = item["check"]
            severity = item.get("severity")
            if severity == "warn":
                advisory_checks.append(check)
            elif severity == "error" and check in DOCTOR_ADVISORY_CHECKS:
                has_advisory_error = True
                advisory_checks.append(check)
            else:
                blocking.append(item)

        if blocking:
            checks = sorted({
                item["check"] for item in blocking if isinstance(item, dict) and type(item.get("check")) is str
            })[:20]
            raise _rejected("doctor_rejected", "workro doctor reported findings",
                            {"reason": "findings", "checks": checks})

        if ok is True:
            if returncode != 0:
                raise _rejected("doctor_rejected", "workro doctor reported findings",
                                {"reason": "findings", "checks": []})
        elif returncode != 1 or not has_advisory_error:
            checks = sorted({
                item["check"] for item in findings if isinstance(item, dict) and type(item.get("check")) is str
            })[:20]
            raise _rejected("doctor_rejected", "workro doctor reported findings",
                            {"reason": "findings", "checks": checks})

        return [
            {"check": check[:80], "severity": "warn"}
            for check in sorted(set(advisory_checks))[:20]
        ]

    def _run_preflight(self, stage_dir: str) -> None:
        src, catalog = self.workro_src, self.catalog_file
        if src is None or catalog is None or not _has_route(src) or not Path(catalog).is_file():
            raise _rejected("preflight_unavailable", "the workro source or catalog cannot be loaded")
        state, returncode, stdout = run_bounded(
            [self._python_bin, "-I", "-B", "-c", _PREFLIGHT_SCRIPT,
             str(src.absolute()), stage_dir, str(catalog.absolute())],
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

    @staticmethod
    def _valid_staged_config_value(key: str, value: Any) -> bool:
        if key in ("vm_provider_cmd", "gateway_prefix", "gateway_usage_window", "gateway_origin", "agy_quota_account"):
            return type(value) is str and bool(value)
        if key in ("gateway_cmd", "gateway_argv", "agy_quota_argv"):
            return (type(value) is str and bool(value)) or (
                type(value) is list and bool(value) and all(type(item) is str and bool(item) for item in value)
            )
        if key in ("gateway_gateways", "gateway_not_providers", "gateway_subscription_providers"):
            return type(value) is list and all(type(item) is str and bool(item) for item in value)
        if key == "gateway_channel_of":
            return type(value) is dict and all(
                type(k) is str and bool(k) and type(v) is str and bool(v) for k, v in value.items()
            )
        if key == "gateway_timeout_s":
            return type(value) in (int, float) and math.isfinite(value) and value > 0
        if key == "gateway_max_output_bytes":
            return type(value) is int and value > 0
        if key == "legacy_repo_policy_path":
            return RoutingConfigStore._safe_staged_legacy_policy_name(value) is not None
        return False

    def _staged_provider_cmd(self) -> Optional[Dict[str, Any]]:
        """config.json never reaches the stage as a whole: only allowlisted non-secret doctor keys carry over."""
        try:
            doc = strict_json_loads(_read_private_file(self.config_dir, "config.json"))
        except RoutingConfigError as exc:
            if exc.code == "config_missing":
                return None
            raise
        staged = {
            key: doc[key] for key in _STAGED_CONFIG_KEYS
            if key in doc and self._valid_staged_config_value(key, doc[key])
        }
        return staged or None

    def _staged_extra_legacy_policies(
        self,
        repo_policy_bytes: Optional[bytes],
        staged_cfg: Optional[Dict[str, Any]],
    ) -> List[Tuple[str, bytes]]:
        """Stage validated sibling .json legacy policy files referenced outside STAGE_COPY_ALLOWLIST.

        Never escapes config_dir, never follows symlinks, never copies config.json, and only stages
        files matching LEGACY_POLICY so secrets can never enter the stage.
        """
        candidates: List[str] = []
        seen = set(STAGE_COPY_ALLOWLIST)
        if repo_policy_bytes is not None:
            try:
                rp_doc = strict_json_loads(repo_policy_bytes)
            except RoutingConfigError:
                rp_doc = None
            if isinstance(rp_doc, dict) and "legacy_policy_path" in rp_doc:
                name = self._safe_staged_legacy_policy_name(rp_doc["legacy_policy_path"])
                if name is not None and name not in seen:
                    seen.add(name)
                    candidates.append(name)
        if isinstance(staged_cfg, dict) and "legacy_repo_policy_path" in staged_cfg:
            name = self._safe_staged_legacy_policy_name(staged_cfg["legacy_repo_policy_path"])
            if name is not None and name not in seen:
                seen.add(name)
                candidates.append(name)

        staged: List[Tuple[str, bytes]] = []
        for name in candidates:
            try:
                data = _read_private_file(self.config_dir, name)
            except RoutingConfigError as exc:
                if exc.code == "config_missing":
                    continue
                raise
            try:
                legacy_doc = strict_json_loads(data)
            except RoutingConfigError:
                continue
            if (
                isinstance(legacy_doc, dict)
                and ("repos" in legacy_doc or "local_only" in legacy_doc)
                and policy._valid_legacy_policy_schema(legacy_doc)
            ):
                staged.append((name, data))
        return staged

    def _stage_two(
        self, target: str, candidate: Dict[str, Any], candidate_bytes: bytes, previous: Dict[str, Any],
    ) -> List[Dict[str, str]]:
        # All three checks must see the same bytes, including the file we are not changing.
        other = "lanes" if target == "routing" else "routing"
        other_bytes, other_doc, _, _ = self._read_target(other)
        snapshot = {TARGET_FILES[target]: candidate_bytes, TARGET_FILES[other]: other_bytes}
        base = Path(tempfile.gettempdir()).resolve()
        with tempfile.TemporaryDirectory(prefix="routing-stage-", dir=str(base)) as stage:
            os.chmod(stage, 0o700)
            if os.path.realpath(stage) != stage:
                raise _rejected("stage_unavailable", "staging directory is not symlink-free")
            validate_builtin(target, candidate, other_doc, previous)
            repo_policy_bytes: Optional[bytes] = None
            for name in STAGE_COPY_ALLOWLIST:
                data = snapshot.get(name)
                if data is None:
                    try:
                        data = _read_private_file(self.config_dir, name)
                    except RoutingConfigError as exc:
                        if exc.code == "config_missing":
                            continue
                        raise
                if name == "repo-policy.json":
                    repo_policy_bytes = data
                _write_private_file(Path(stage) / name, data)
            staged_cfg = self._staged_provider_cmd()
            if staged_cfg is not None:
                _write_private_file(Path(stage) / "config.json", _serialize(staged_cfg))
            for name, data in self._staged_extra_legacy_policies(repo_policy_bytes, staged_cfg):
                _write_private_file(Path(stage) / name, data)
            warnings = self._run_doctor(stage)
            self._run_preflight(stage)
            return warnings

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
        older = [name for name in self.list_backups(target) if name != keep]
        for name in older[MAX_BACKUPS - 1:]:
            try:
                os.unlink(str(self.config_dir / name))
                removed.append(name)
            except OSError:
                pass
        return removed

    def _commit(
        self,
        target: str,
        live_bytes: bytes,
        new_bytes: bytes,
        *,
        warnings: Sequence[Dict[str, str]] = (),
    ) -> Dict[str, Any]:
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
        if warnings:
            result["warnings"] = list(warnings)
        if self._on_change is not None:
            try:
                self._on_change(target, dict(result))
            except Exception:
                result["on_change_failed"] = True
        return result

    def _apply(
        self, target: str, wanted: Tuple[Optional[str], Optional[str], Optional[int]],
        build: Callable[[], Tuple[Dict[str, Any], bytes]],
    ) -> Dict[str, Any]:
        self._check_dir()
        lock_fd = self._acquire_lock()
        try:
            live_bytes, live_doc, sha, revision = self._read_target(target)
            self._check_preconditions(wanted, sha, revision)
            candidate, candidate_bytes = build()
            try:
                warnings = self._stage_two(target, candidate, candidate_bytes, live_doc)
            except OSError:
                raise _rejected("stage_unavailable", "could not stage the change") from None
            try:
                return self._commit(target, live_bytes, candidate_bytes, warnings=warnings)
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
            candidate_bytes = _serialize(payload)
            candidate = strict_json_loads(candidate_bytes)
        else:
            candidate = strict_json_loads(payload)
            candidate_bytes = _serialize(candidate)
        return self._apply(target, wanted, lambda: (candidate, candidate_bytes))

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

        A backup is untrusted input and passes all the same checks as a save.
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

        return self._apply(target, wanted, build)
