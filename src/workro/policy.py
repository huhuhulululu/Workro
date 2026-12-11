"""Fail-closed repository placement policy, legacy union merge, and local-first config loading."""

import errno
import hashlib
import json
import os
import stat
from pathlib import Path
from .schema import validate, REPO_POLICY, LEGACY_POLICY, unique_object

ALLOWED_POLICY_ENTRY_KEYS = frozenset({"local_only", "repo_class", "source", "no_self_merge", "require_visual"})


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
    """Allow-list gate: an entry permits egress ONLY when local_only is exact False, keys are allow-listed, and repo_class (if present) is exact 'normal'."""
    if not isinstance(entry, dict):
        return False
    if any(key not in ALLOWED_POLICY_ENTRY_KEYS for key in entry):
        return False
    if entry.get("local_only") is not False:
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
    merged["sha256"] = policy_digest(merged)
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


def local_only(node, policies, legacy_policies=None, lanes_cfg=None):
    """Compatibility entry point through the complete egress decision."""
    from .route import may_egress, parse_node_egress, parse_repo_policy, parse_stage_register

    return not may_egress(parse_node_egress(node, lanes_cfg),
                          parse_repo_policy(policies, legacy_policies),
                          parse_stage_register(lanes_cfg))
