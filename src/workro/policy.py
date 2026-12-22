"""Fail-closed repository placement policy, legacy union merge, and local-first config loading."""

from dataclasses import dataclass
import errno
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from .schema import validate, REPO_POLICY, LEGACY_POLICY, unique_object

ALLOWED_POLICY_ENTRY_KEYS = frozenset({"local_only", "repo_class", "source", "no_self_merge", "require_visual"})

VALID_DATA_LEVELS = frozenset({"normal", "local_only", "phi"})
DATA_LEVEL_RANK = {"normal": 0, "local_only": 1, "phi": 2}
NO_MODEL_LEVEL = "phi"

POLICY_MISSING_REASON = "repo_policy_missing"
POLICY_UNREADABLE_REASON = "repo_policy_unreadable"
POLICY_DIGEST_INVALID_REASON = "repo_policy_digest_invalid"
POLICY_REPO_MISSING_REASON = "repo_policy_missing_entry"
DATA_LEVEL_NO_MODEL_REASON = "data_level_phi_no_model"
INVALID_DATA_LEVEL_REASON = "invalid_data_level"
DATA_LEVEL_RECORD_WRITE_FAILED_REASON = "data_level_record_write_failed"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DATA_LEVEL_PIN_KEYS = frozenset({"version", "repo", "data_level", "repo_policy_sha256", "sha256"})


class DataLevelRecordWriteError(OSError):
    """Raised when the run data-level record cannot be written atomically."""

    def __init__(self, message=""):
        self.reason = DATA_LEVEL_RECORD_WRITE_FAILED_REASON
        super().__init__(f"{self.reason}: {message}" if message else self.reason)


class DataLevelStop(ValueError):
    """Structured fail-closed stop when policy or data level forbids a run."""

    def __init__(self, reason, message):
        self.reason = reason
        self.message = message
        super().__init__(f"{reason}: {message}" if message else reason)


@dataclass(frozen=True)
class DataLevelDecision:
    ok: bool
    data_level: object
    policy_level: object
    policy_digest: object
    reason: object
    message: object

    @property
    def allow_model(self):
        return self.ok and self.data_level in ("normal", "local_only")


def stricter_data_level(*levels):
    """Return the strictest valid data level among levels (normal < local_only < phi)."""
    valid = []
    for level in levels:
        if type(level) is not str or level not in VALID_DATA_LEVELS:
            raise ValueError(f"invalid data_level: {level!r}")
        valid.append(level)
    if not valid:
        raise ValueError("at least one data_level is required")
    return max(valid, key=lambda lv: DATA_LEVEL_RANK[lv])


def _entry_is_phi(entry):
    if not isinstance(entry, dict):
        return False
    return entry.get("repo_class") == "phi" or entry.get("source") == "PHI"


def resolve_config_dir(config_dir=None, env=None):
    """Return WORKRO_CONFIG_DIR if set, otherwise ~/.config/workro."""
    if config_dir is not None:
        if isinstance(config_dir, str):
            if config_dir.strip():
                return Path(config_dir.strip()).expanduser()
        else:
            return Path(config_dir).expanduser()
    environ = os.environ if env is None else env
    raw = environ.get("WORKRO_CONFIG_DIR")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return Path.home() / ".config" / "workro"


def default_example_dir():
    return Path(__file__).resolve().parents[2] / "config"


def default_catalog_path():
    return Path(__file__).resolve().parents[2] / "catalog" / "model-info.json"


def load_catalog_models(catalog_path=None):
    """Read catalog/model-info.json (read-only, no symlinks) and return valid model names, or None."""
    path = Path(catalog_path) if catalog_path is not None else default_catalog_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None
            data = json.load(stream, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        if fd is not None:
            os.close(fd)
    if not isinstance(data, list) or not data:
        return None
    models = set()
    for entry in data:
        if not isinstance(entry, dict):
            return None
        model = entry.get("model")
        if type(model) is not str or not model or model != model.strip():
            return None
        models.add(model)
    return frozenset(models)


def validate_routing_catalog(routing, *, catalog_models=None, catalog_path=None):
    """Reject any rating whose model is absent from the catalog; return None when valid."""
    if not isinstance(routing, dict):
        return "invalid_routing_config: must be a JSON object"
    ratings = routing.get("ratings")
    if not isinstance(ratings, list):
        return "invalid_routing_config: ratings must be a list"
    models = load_catalog_models(catalog_path) if catalog_models is None else catalog_models
    if not isinstance(models, (set, frozenset)) or not models:
        return "rated_model_not_in_catalog: catalog unavailable"
    missing = []
    for idx, rating in enumerate(ratings):
        if not isinstance(rating, dict):
            missing.append(f"ratings[{idx}]")
            continue
        model = rating.get("model")
        if type(model) is not str or not model or model != model.strip() or model not in models:
            rid = rating.get("id")
            label = rid if isinstance(rid, str) and rid.strip() else f"ratings[{idx}]"
            missing.append(f"{label}:{model}" if isinstance(model, str) and model.strip() else label)
    if missing:
        return f"rated_model_not_in_catalog ({', '.join(missing)})"
    return None


class ConfigFileError(ValueError):
    def __init__(self, kind, path):
        self.kind = kind
        reason = kind if kind == "config_dir_invalid" else f"config file {kind}: {path.name}"
        super().__init__(reason)


def read_config_object(path, *, allow_checkout=False):
    """Read one regular JSON object through a directory walk that rejects symlinks."""
    path = Path(path).expanduser().absolute()
    if ".." in path.parts[:-1]:
        raise ConfigFileError("config_dir_invalid", path)
    checkout = None if allow_checkout else Path(__file__).resolve().parents[2]
    # An installed package has no checkout to exclude.
    checkout_stat = checkout.stat() if checkout and (checkout / ".git").exists() else None

    def open_config(filename, flags):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(path.anchor, dir_flags)
        try:
            for component in path.parts[1:-1]:
                try:
                    child = os.open(component, dir_flags, dir_fd=directory)
                except OSError as exc:
                    if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                        entry = os.stat(component, dir_fd=directory, follow_symlinks=False)
                        if stat.S_ISLNK(entry.st_mode):
                            raise ConfigFileError("config_dir_invalid", path) from exc
                    raise
                os.close(directory)
                directory = child
                if checkout_stat is not None and os.path.samestat(os.fstat(directory), checkout_stat):
                    raise ConfigFileError("config_dir_invalid", path)
            return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)

    try:
        with open(path, encoding="utf-8", opener=open_config) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ConfigFileError("not a regular file", path)
            try:
                parsed = json.load(stream, object_pairs_hook=unique_object)
            except (ValueError, RecursionError) as exc:
                raise ConfigFileError("invalid JSON", path) from exc
    except FileNotFoundError as exc:
        raise ConfigFileError("missing", path) from exc
    except OSError as exc:
        kind = "symlink rejected" if exc.errno == errno.ELOOP else "unreadable"
        raise ConfigFileError(kind, path) from exc
    if not isinstance(parsed, dict):
        raise ConfigFileError("must contain a JSON object", path)
    return parsed


def _read_json_dict(path, *, allow_checkout=False):
    try:
        return read_config_object(path, allow_checkout=allow_checkout)
    except ConfigFileError:
        return None


def load_json_config(filename, config_dir=None, example_dir=None, env=None, *,
                     fallback_to_example=False, required=False):
    """Read operator config; example fallback is an explicit test opt-in."""
    local_path = resolve_config_dir(config_dir, env) / filename
    try:
        return read_config_object(local_path)
    except ConfigFileError as exc:
        if fallback_to_example and exc.kind == "missing":
            ex_dir = Path(example_dir) if example_dir is not None else default_example_dir()
            if required:
                return read_config_object(ex_dir / filename, allow_checkout=True)
            return _read_json_dict(ex_dir / filename, allow_checkout=True)
        if required:
            raise
        return None


def policy_digest(policies):
    content = {key: value for key, value in policies.items() if key != "sha256"}
    encoded = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_workro_policy(policies):
    if not validate(policies, REPO_POLICY):
        return False
    version = policies.get("version")
    sha = policies.get("sha256")
    valid_version = type(version) is int and version > 0
    if not valid_version or not isinstance(sha, str) or not sha.strip():
        return False
    try:
        if sha != policy_digest(policies):
            return False
    except (TypeError, ValueError, KeyError):
        return False
    return isinstance(policies.get("repos"), dict)


def _entry_explicitly_allows_egress(entry):
    """Allow-list gate: an entry permits egress ONLY when local_only is exact False, keys are allow-listed, source is not 'PHI', and repo_class (if present) is exact 'normal'."""
    if not isinstance(entry, dict):
        return False
    if any(key not in ALLOWED_POLICY_ENTRY_KEYS for key in entry):
        return False
    if entry.get("local_only") is not False:
        return False
    if entry.get("source") == "PHI":
        return False
    if "repo_class" in entry:
        rc = entry["repo_class"]
        if type(rc) is not str or rc != "normal":
            return False
    return True


def _extract_legacy_restrictions(legacy_policy):
    """Import ONLY restrictions from legacy policy; any entry without an explicit decidable egress-allow becomes local_only."""
    if not validate(legacy_policy, LEGACY_POLICY):
        return None
    has_repos = "repos" in legacy_policy
    has_list = "local_only" in legacy_policy
    if not has_repos and not has_list:
        return None
    restricted = set()
    if has_repos:
        repos = legacy_policy["repos"]
        if not isinstance(repos, dict):
            return None
        for name, entry in repos.items():
            if not isinstance(name, str) or not name.strip() or name != name.strip():
                return None
            if not isinstance(entry, dict):
                return None
            if not _entry_explicitly_allows_egress(entry):
                restricted.add(name)
    if has_list:
        items = legacy_policy["local_only"]
        if not isinstance(items, list):
            return None
        for name in items:
            if not isinstance(name, str) or not name.strip() or name != name.strip():
                return None
            restricted.add(name)
    return frozenset(restricted)


def merge_repo_policies(workro_policy, legacy_policy):
    """Return strictest union of Workro policy and legacy policy (local_only = union), or None if corrupt."""
    if not _valid_workro_policy(workro_policy):
        return None
    if "legacy_policy" in workro_policy and workro_policy["legacy_policy"] != legacy_policy:
        return None
    restrictions = _extract_legacy_restrictions(legacy_policy)
    if restrictions is None:
        return None
    merged_repos = {}
    legacy_repos = legacy_policy.get("repos")
    for name, entry in workro_policy["repos"].items():
        if not isinstance(entry, dict):
            return None
        merged_repos[name] = dict(entry)
        if not isinstance(legacy_repos, dict) or not _entry_explicitly_allows_egress(legacy_repos.get(name)):
            restrictions = restrictions | {name}
    for name in restrictions:
        existing = merged_repos.get(name)
        if isinstance(existing, dict):
            tightened = dict(existing)
            tightened["local_only"] = True
            merged_repos[name] = tightened
        else:
            merged_repos[name] = {"local_only": True, "source": "legacy_restriction"}
    merged = {key: value for key, value in workro_policy.items() if key not in ("sha256", "repos")}
    merged["repos"] = merged_repos
    merged["legacy_policy"] = legacy_policy
    try:
        merged["sha256"] = policy_digest(merged)
    except (TypeError, ValueError, RecursionError, OverflowError):
        return None
    return merged


def read_optional_config_object(path):
    try:
        return read_config_object(path)
    except ConfigFileError as exc:
        if exc.kind != "missing":
            raise
        return {}


def _resolve_local_policy_with_legacy(local_dir, local_policy, settings):
    """Return policy only after merging a configured legacy table."""
    if not _valid_workro_policy(local_policy):
        return None

    if settings is None:
        try:
            settings = read_optional_config_object(local_dir / "config.json")
        except ConfigFileError:
            return None

    paths = []
    if "legacy_policy_path" in local_policy:
        raw = local_policy["legacy_policy_path"]
        if not isinstance(raw, str) or not raw.strip():
            return None
        paths.append(raw.strip())
    if isinstance(settings, dict) and "legacy_repo_policy_path" in settings:
        raw = settings["legacy_repo_policy_path"]
        if not isinstance(raw, str) or not raw.strip():
            return None
        paths.append(raw.strip())

    if len(set(paths)) != 1:
        return None
    name = paths[0]
    if name == "." or any(token in name for token in ("..", "/", "\\", "\0")):
        return None
    legacy_policy = _read_json_dict(local_dir / name)
    return merge_repo_policies(local_policy, legacy_policy)


def load_repo_policy(config_dir=None, example_dir=None, env=None, *, settings=None):
    """Read repo-policy.json from WORKRO_CONFIG_DIR first and enforce legacy policy requirement; fail closed."""
    local_dir = resolve_config_dir(config_dir, env)
    local_path = local_dir / "repo-policy.json"
    try:
        local_policy = read_config_object(local_path)
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return None
    else:
        return _resolve_local_policy_with_legacy(local_dir, local_policy, settings)

    if example_dir is None:
        return None
    example = _read_json_dict(Path(example_dir) / "repo-policy.json", allow_checkout=True)
    if not isinstance(example, dict):
        return None
    repos = example.get("repos")
    if not isinstance(repos, dict):
        return None
    if any(not isinstance(entry, dict) or entry.get("local_only") is not True for entry in repos.values()):
        return None
    return example


def _validate_workro_policy_checked(local_policy):
    """Validate repo-policy.json, distinguishing digest mismatch from unreadable/corrupt schema."""
    if not isinstance(local_policy, dict):
        return POLICY_UNREADABLE_REASON, "repo policy unreadable: must be a JSON object"
    try:
        expected_sha = policy_digest(local_policy)
    except (OSError, TypeError, ValueError, KeyError, RecursionError, RuntimeError, OverflowError):
        return POLICY_UNREADABLE_REASON, "repo policy unreadable: non-serializable content"
    sha = local_policy.get("sha256")
    if not isinstance(sha, str) or not sha.strip() or sha != expected_sha:
        patched = dict(local_policy)
        patched["sha256"] = expected_sha
        try:
            schema_ok = validate(patched, REPO_POLICY)
        except (OSError, TypeError, ValueError, KeyError, RecursionError, RuntimeError, OverflowError):
            return POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid schema"
        if schema_ok or ("sha256" in local_policy and isinstance(local_policy.get("repos"), dict)):
            return POLICY_DIGEST_INVALID_REASON, "repo policy digest invalid: sha256 mismatch"
        return POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid schema"
    try:
        valid = _valid_workro_policy(local_policy)
    except (OSError, TypeError, ValueError, KeyError, RecursionError, RuntimeError, OverflowError):
        return POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid schema"
    if not valid:
        return POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid schema"
    return None, None


def load_repo_policy_checked(config_dir=None, env=None, *, settings=None):
    """Read and merge operator repo policy (never example_dir) with named failure reasons."""
    try:
        local_dir = resolve_config_dir(config_dir, env)
    except (OSError, ValueError, TypeError, RuntimeError):
        return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid config directory"
    local_path = local_dir / "repo-policy.json"
    try:
        local_policy = read_config_object(local_path)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, POLICY_MISSING_REASON, f"repo policy file missing: {local_path.name}"
        return None, POLICY_UNREADABLE_REASON, f"repo policy unreadable: {exc}"
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
        return None, POLICY_UNREADABLE_REASON, f"repo policy unreadable: {local_path.name}"

    err_reason, err_msg = _validate_workro_policy_checked(local_policy)
    if err_reason is not None:
        return None, err_reason, err_msg

    if settings is None:
        try:
            settings = read_optional_config_object(local_dir / "config.json")
        except ConfigFileError as exc:
            return None, POLICY_UNREADABLE_REASON, f"repo policy settings unreadable: {exc}"
        except (OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
            return None, POLICY_UNREADABLE_REASON, "repo policy settings unreadable: config.json"

    paths = []
    if "legacy_policy_path" in local_policy:
        raw = local_policy["legacy_policy_path"]
        if not isinstance(raw, str) or not raw.strip():
            return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid legacy_policy_path"
        paths.append(raw.strip())
    if isinstance(settings, dict) and "legacy_repo_policy_path" in settings:
        raw = settings["legacy_repo_policy_path"]
        if not isinstance(raw, str) or not raw.strip():
            return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid legacy_repo_policy_path"
        paths.append(raw.strip())

    if not paths:
        return None, POLICY_MISSING_REASON, "legacy repo policy file missing: legacy policy path not configured"
    if len(set(paths)) != 1:
        return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: conflicting legacy policy paths"
    name = paths[0]
    if name == "." or any(token in name for token in ("..", "/", "\\", "\0")):
        return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid legacy policy filename"

    try:
        legacy_policy = read_config_object(local_dir / name)
    except ConfigFileError as exc:
        if exc.kind == "missing":
            return None, POLICY_MISSING_REASON, f"legacy repo policy file missing: {name}"
        return None, POLICY_UNREADABLE_REASON, f"legacy repo policy unreadable: {exc}"
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
        return None, POLICY_UNREADABLE_REASON, f"legacy repo policy unreadable: {name}"

    try:
        merged = merge_repo_policies(local_policy, legacy_policy)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, RuntimeError, OverflowError):
        return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: merge or digest failed"
    if merged is None:
        return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid legacy policy or merge failed"
    return merged, None, None


def derive_run_data_level(repo, merged_policy, operator_level=None):
    """Derive a run's effective data level from repo binding, merged policy (both tables), and operator level."""
    if operator_level is not None and (type(operator_level) is not str or operator_level not in VALID_DATA_LEVELS):
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=None,
            reason=INVALID_DATA_LEVEL_REASON,
            message=f"invalid operator data_level {operator_level!r}",
        )
    if merged_policy is None:
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=None,
            reason=POLICY_UNREADABLE_REASON,
            message="repo policy unreadable: merged policy is None",
        )
    err_reason, err_msg = _validate_workro_policy_checked(merged_policy)
    if err_reason is not None:
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=None,
            reason=err_reason, message=err_msg,
        )
    legacy = merged_policy.get("legacy_policy")
    try:
        legacy_restrictions = _extract_legacy_restrictions(legacy) if isinstance(legacy, dict) else None
    except (TypeError, ValueError, KeyError, RecursionError, OverflowError):
        legacy_restrictions = None
    if not isinstance(legacy, dict) or legacy_restrictions is None:
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=None,
            reason=POLICY_UNREADABLE_REASON,
            message="repo policy unreadable: missing or invalid merged legacy policy",
        )
    digest = merged_policy["sha256"]
    if type(repo) is not str or not repo.strip() or repo != repo.strip():
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=digest,
            reason=POLICY_REPO_MISSING_REASON,
            message=f"repo {repo!r} has no entry in repo policy; a policy entry is needed",
        )

    workro_repos = merged_policy["repos"]
    legacy_repos = legacy.get("repos") if isinstance(legacy.get("repos"), dict) else {}
    legacy_list = legacy.get("local_only") if isinstance(legacy.get("local_only"), list) else []

    workro_entry = workro_repos.get(repo)
    legacy_entry = legacy_repos.get(repo)
    in_legacy_list = repo in legacy_list

    if workro_entry is None and legacy_entry is None and not in_legacy_list:
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=digest,
            reason=POLICY_REPO_MISSING_REASON,
            message=f"repo {repo!r} has no entry in repo policy; a policy entry is needed",
        )

    if _entry_is_phi(workro_entry) or _entry_is_phi(legacy_entry):
        policy_level = NO_MODEL_LEVEL
    elif (
        workro_entry is not None
        and _entry_explicitly_allows_egress(workro_entry)
        and legacy_entry is not None
        and _entry_explicitly_allows_egress(legacy_entry)
        and not in_legacy_list
    ):
        policy_level = "normal"
    else:
        policy_level = "local_only"

    effective_level = (
        stricter_data_level(policy_level, operator_level)
        if operator_level is not None
        else policy_level
    )
    if effective_level == NO_MODEL_LEVEL:
        return DataLevelDecision(
            ok=False,
            data_level=NO_MODEL_LEVEL,
            policy_level=policy_level,
            policy_digest=digest,
            reason=DATA_LEVEL_NO_MODEL_REASON,
            message=f"data_level 'phi' forbids all model calls for repo {repo!r}",
        )
    return DataLevelDecision(
        ok=True,
        data_level=effective_level,
        policy_level=policy_level,
        policy_digest=digest,
        reason=None,
        message=None,
    )


def resolve_run_data_level(repo, *, config_dir=None, env=None, settings=None, operator_level=None):
    """Load operator repo policy (never example_dir) and derive the run's effective data level."""
    if operator_level is not None and (type(operator_level) is not str or operator_level not in VALID_DATA_LEVELS):
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=None,
            reason=INVALID_DATA_LEVEL_REASON,
            message=f"invalid operator data_level {operator_level!r}",
        )
    merged, err_reason, err_msg = load_repo_policy_checked(config_dir=config_dir, env=env, settings=settings)
    if merged is None:
        return DataLevelDecision(
            ok=False, data_level=None, policy_level=None, policy_digest=None,
            reason=err_reason, message=err_msg,
        )
    return derive_run_data_level(repo, merged, operator_level=operator_level)


def check_data_level_pin(path, *, expected_repo=None):
    """Verify a self-signed run data-level file (no symlinks, regular 0400, valid internal sha256)."""
    from .accept_fs import _has_symlink_component

    pin_path = Path(path)
    if _has_symlink_component(pin_path):
        raise ValueError("data-level pin path contains a symlink")
    with open(pin_path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError("data-level pin must be a regular file")
        payload = stream.read()
    if stat.S_IMODE(mode) != 0o400:
        raise ValueError("data-level pin must be read-only")
    try:
        doc = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError("data-level pin contains invalid JSON") from exc
    if not isinstance(doc, dict):
        raise ValueError("data-level pin must be a JSON object")
    if set(doc.keys()) != _DATA_LEVEL_PIN_KEYS:
        raise ValueError("data-level pin has unexpected keys")
    if type(doc.get("version")) is not int or doc.get("version") != 1:
        raise ValueError("data-level pin has unsupported version")
    level = doc.get("data_level")
    if type(level) is not str or level not in VALID_DATA_LEVELS:
        raise ValueError("data-level pin has invalid data_level")
    repo = doc.get("repo")
    if type(repo) is not str or not repo.strip() or repo != repo.strip():
        raise ValueError("data-level pin has invalid repo")
    if expected_repo is not None and repo != expected_repo:
        raise ValueError("data-level pin repo mismatch")
    pol_sha = doc.get("repo_policy_sha256")
    if type(pol_sha) is not str or not _HEX64_RE.fullmatch(pol_sha):
        raise ValueError("data-level pin has invalid repo_policy_sha256")
    sha = doc.get("sha256")
    if type(sha) is not str or not _HEX64_RE.fullmatch(sha):
        raise ValueError("data-level pin digest invalid")
    try:
        expected_sha = policy_digest(doc)
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("data-level pin digest invalid") from exc
    if sha != expected_sha:
        raise ValueError("data-level pin digest mismatch")
    return doc


def local_only(node, policies, legacy_policies=None, lanes_cfg=None):
    """Compatibility entry point through the complete egress decision."""
    from .route import may_egress, parse_node_egress, parse_repo_policy, parse_stage_register

    return not may_egress(parse_node_egress(node, lanes_cfg),
                          parse_repo_policy(policies, legacy_policies),
                          parse_stage_register(lanes_cfg))
