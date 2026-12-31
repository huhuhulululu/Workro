"""Fail-closed repository placement policy, legacy union merge, and local-first config loading."""

from dataclasses import dataclass
import errno
import hashlib
import json
import os
import stat
import sys
import sysconfig
from pathlib import Path
from .schema import validate, REPO_POLICY, LEGACY_POLICY, unique_object

ALLOWED_POLICY_ENTRY_KEYS = frozenset({"local_only", "repo_class", "source", "no_self_merge", "require_visual", "denied_placements"})
DENIABLE_PLACEMENTS = frozenset({"remote-a", "agy_cloud", "agy_native_cloud", "claude_cloud", "cursor_cloud", "codex_cloud", "vm_pro", "vm_free"})
MAX_DENIED_PLACEMENTS = 16
VALID_DATA_LEVELS = frozenset({"normal", "local_only", "phi"})
DATA_LEVEL_RANK = {"normal": 0, "local_only": 1, "phi": 2}
NO_MODEL_LEVEL = "phi"

POLICY_MISSING_REASON = "repo_policy_missing"
POLICY_UNREADABLE_REASON = "repo_policy_unreadable"
POLICY_DIGEST_INVALID_REASON = "repo_policy_digest_invalid"
POLICY_REPO_MISSING_REASON = "repo_policy_missing_entry"
DATA_LEVEL_NO_MODEL_REASON = "data_level_phi_no_model"
INVALID_DATA_LEVEL_REASON = "invalid_data_level"
RESUME_DATA_LEVEL_TIGHTER_REASON = "resume_data_level_stricter_than_existing"
PLACEMENT_DENIED_BY_POLICY_REASON = "placement_denied_by_policy"
REPO_PROVENANCE_KEY = "_merged_provenance"
VALID_PROVENANCE_TAGS = frozenset({"trusted_local_only", "trusted_normal", "defensive_downgrade", "phi"})


@dataclass(frozen=True)
class DataLevelDecision:
    ok: bool
    policy_level: object
    reason: object
    message: object
    provenance: str = "defensive_downgrade"
    trusted_local_only: bool = False


def _stricter_data_level(*levels):
    if not levels:
        return "local_only"
    if any(level == "phi" for level in levels):
        return "phi"
    if all(level == "normal" for level in levels):
        return "normal"
    return "local_only"


def _is_phi_token(value):
    return type(value) is str and value.strip().lower() == "phi"


def _entry_is_phi(entry):
    return isinstance(entry, dict) and (_is_phi_token(entry.get("repo_class")) or _is_phi_token(entry.get("source")))


def _has_case_colliding_keys(mapping):
    """Return True if a dict has distinct string keys that collide when lowercased."""
    if not isinstance(mapping, dict):
        return False
    seen = {}
    for key in mapping:
        if type(key) is not str:
            continue
        folded = key.lower()
        prev = seen.get(folded)
        if prev is not None and prev != key:
            return True
        seen[folded] = key
    return False


def _lookup_repo_entry(mapping, repo):
    """Exact match first, then unique lowercase match; return (matched_key, entry, ambiguous)."""
    if type(repo) is not str or not repo.strip() or repo != repo.strip() or not isinstance(mapping, dict):
        return None, None, False
    folded = repo.lower()
    matches = [(k, v) for k, v in mapping.items() if type(k) is str and k.lower() == folded]
    if len(matches) > 1:
        return None, None, True
    if repo in mapping:
        return repo, mapping[repo], False
    if len(matches) == 1:
        return matches[0][0], matches[0][1], False
    return None, None, False


def policy_repo_is_phi(repo, repo_policy, legacy_policy=None):
    if type(repo) is not str or not repo.strip():
        return False
    if not isinstance(repo_policy, dict) and not isinstance(legacy_policy, dict):
        return False
    folded = repo.lower()
    repos = repo_policy.get("repos") if isinstance(repo_policy, dict) else None
    if isinstance(repos, dict):
        for key, entry in repos.items():
            if type(key) is str and key.lower() == folded and _entry_is_phi(entry):
                return True
    legacy = legacy_policy if isinstance(legacy_policy, dict) else (
        repo_policy.get("legacy_policy") if isinstance(repo_policy, dict) else None
    )
    legacy_repos = legacy.get("repos") if isinstance(legacy, dict) else None
    if isinstance(legacy_repos, dict):
        for key, entry in legacy_repos.items():
            if type(key) is str and key.lower() == folded and _entry_is_phi(entry):
                return True
    return False


def local_repo_policy_is_phi(repo, config_dir=None, env=None, *, settings=None):
    """Return True if local repo-policy.json or configured legacy policy marks repo as PHI (case-insensitive)."""
    if type(repo) is not str or not repo.strip():
        return False
    try:
        local_dir = resolve_config_dir(config_dir, env)
    except (OSError, ValueError, TypeError, RuntimeError):
        return False
    local_policy = None
    try:
        local_policy = read_config_object(local_dir / "repo-policy.json")
    except (ConfigFileError, OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
        local_policy = None
    if isinstance(local_policy, dict) and policy_repo_is_phi(repo, local_policy):
        return True

    if settings is None:
        try:
            settings = read_optional_config_object(local_dir / "config.json")
        except (ConfigFileError, OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
            settings = None

    legacy_names = []
    if isinstance(local_policy, dict):
        raw = local_policy.get("legacy_policy_path")
        if isinstance(raw, str) and raw.strip():
            legacy_names.append(raw.strip())
    if isinstance(settings, dict):
        raw = settings.get("legacy_repo_policy_path")
        if isinstance(raw, str) and raw.strip():
            legacy_names.append(raw.strip())

    seen = set()
    for name in legacy_names:
        if name in seen or name == "." or any(token in name for token in ("..", "/", "\\", "\0")):
            continue
        seen.add(name)
        try:
            legacy_policy = read_config_object(local_dir / name)
        except (ConfigFileError, OSError, ValueError, TypeError, RecursionError, RuntimeError, OverflowError):
            continue
        if policy_repo_is_phi(repo, local_policy, legacy_policy=legacy_policy):
            return True
    return False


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
    bundled = Path(__file__).resolve().parent / "_bundled_config"
    if bundled.is_dir() and not bundled.is_symlink():
        return bundled
    return Path(__file__).resolve().parents[2] / "config"


def _inspect_bundled_candidate(root, candidate):
    """Classify candidate under root as ('ok', candidate), ('unsafe', fail_path), or ('missing', candidate)."""
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        return ("unsafe", candidate)
    cur = root
    for part in rel.parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return ("missing", candidate)
        except OSError:
            return ("unsafe", candidate)
        if stat.S_ISLNK(st.st_mode):
            return ("unsafe", cur)
        if not stat.S_ISDIR(st.st_mode):
            return ("unsafe", candidate)
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        return ("missing", candidate)
    except OSError:
        return ("unsafe", candidate)
    if not stat.S_ISREG(st.st_mode):
        return ("unsafe", candidate)
    return ("ok", candidate)


def _has_workro_dist_info(site_dir):
    """Return True iff site_dir contains a real workro-*.dist-info directory."""
    with os.scandir(site_dir) as entries:
        for entry in entries:
            lower = entry.name.lower()
            if (
                lower.startswith("workro-")
                and lower.endswith(".dist-info")
                and entry.is_dir(follow_symlinks=False)
            ):
                return True
    return False


def _source_checkout_root(resolved):
    """Return checkout root iff resolved sits at <root>/src/<pkg>/<mod> without installed dist-info."""
    if len(resolved.parents) <= 2:
        return None
    src_dir = resolved.parents[1]
    if src_dir.name != "src":
        return None
    checkout_root = resolved.parents[2]
    try:
        if not stat.S_ISDIR(os.lstat(checkout_root).st_mode):
            return None
        if not stat.S_ISDIR(os.lstat(src_dir).st_mode):
            return None
        if _has_workro_dist_info(src_dir):
            return None
    except OSError:
        return None
    return checkout_root


def _resolve_bundled_asset(pkg_file, checkout_rel, bundled_subdir, bundled_rel, share_rel):
    """Prefer genuine src/ checkout first; otherwise resolve bundled wheel data without following symlinks."""
    resolved = Path(pkg_file).resolve()
    pkg_dir = resolved.parent
    checkout_root = _source_checkout_root(resolved)
    checkout = checkout_root / checkout_rel if checkout_root is not None else None
    if checkout is not None:
        status, target_path = _inspect_bundled_candidate(checkout_root, checkout)
        if status != "missing":
            return target_path
    candidates = [
        (pkg_dir, pkg_dir / bundled_subdir / bundled_rel),
        (pkg_dir.parent, pkg_dir.parent / "share" / "workro" / share_rel),
    ]
    seen_roots = {pkg_dir, pkg_dir.parent}
    extra_roots = []
    if len(resolved.parents) > 1 and resolved.parents[1].name in ("site-packages", "dist-packages"):
        site_dir = resolved.parents[1]
        try:
            has_dist_info = stat.S_ISDIR(os.lstat(site_dir).st_mode) and _has_workro_dist_info(site_dir)
        except OSError:
            has_dist_info = False
        if has_dist_info:
            try:
                data_root = sysconfig.get_path("data")
            except (KeyError, AttributeError, OSError, TypeError, ValueError):
                data_root = None
            if data_root:
                extra_roots.append(Path(data_root).resolve())
            if sys.prefix:
                extra_roots.append(Path(sys.prefix).resolve())
            if (
                len(resolved.parents) > 4
                and resolved.parents[3].name in ("lib", "lib64")
                and resolved.parents[2].name.startswith("python")
            ):
                venv_root = resolved.parents[4]
                try:
                    if stat.S_ISREG(os.lstat(venv_root / "pyvenv.cfg").st_mode):
                        extra_roots.append(venv_root)
                except OSError:
                    pass
    pkg_parents = set(pkg_dir.parents)
    for root in extra_roots:
        if root not in seen_roots and root in pkg_parents:
            seen_roots.add(root)
            candidates.append((root, root / "share" / "workro" / share_rel))
    for root, candidate in candidates:
        status, target_path = _inspect_bundled_candidate(root, candidate)
        if status != "missing":
            return target_path
    if checkout is not None:
        return checkout
    return pkg_dir.parent / "share" / "workro" / share_rel


def default_catalog_path():
    return _resolve_bundled_asset(
        __file__,
        Path("catalog") / "model-info.json",
        "_bundled_catalog",
        Path("model-info.json"),
        Path("catalog") / "model-info.json",
    )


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
    content = {key: value for key, value in policies.items() if key not in ("sha256", REPO_PROVENANCE_KEY)}
    encoded = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_denied_placements(value):
    if type(value) is not list or not (1 <= len(value) <= MAX_DENIED_PLACEMENTS):
        return False
    seen = set()
    for item in value:
        if type(item) is not str or item not in DENIABLE_PLACEMENTS or item in seen:
            return False
        seen.add(item)
    return True


def _entry_denied_placements(entry):
    if not isinstance(entry, dict) or "denied_placements" not in entry:
        return frozenset(), True
    raw = entry["denied_placements"]
    if not _valid_denied_placements(raw):
        return frozenset(), False
    return frozenset(raw), True


def _strip_denied_placements_entry(entry):
    if type(entry) is not dict or "denied_placements" not in entry:
        return entry
    return {key: value for key, value in entry.items() if key != "denied_placements"}


def _strip_denied_placements_legacy(legacy_policy):
    if type(legacy_policy) is not dict or type(legacy_policy.get("repos")) is not dict:
        return legacy_policy
    return {
        **legacy_policy,
        "repos": {name: _strip_denied_placements_entry(entry) for name, entry in legacy_policy["repos"].items()},
    }


def _strip_denied_placements_policy(policies):
    if type(policies) is not dict:
        return policies
    out = {key: value for key, value in policies.items() if key != REPO_PROVENANCE_KEY}
    if type(out.get("repos")) is dict:
        out["repos"] = {name: _strip_denied_placements_entry(entry) for name, entry in out["repos"].items()}
    if "legacy_policy" in out:
        out["legacy_policy"] = _strip_denied_placements_legacy(out["legacy_policy"])
    return out


def _valid_repo_policy_schema(policies):
    return validate(_strip_denied_placements_policy(policies), REPO_POLICY)


def _valid_legacy_policy_schema(legacy_policy):
    return validate(_strip_denied_placements_legacy(legacy_policy), LEGACY_POLICY)


def policy_denied_placements(repo, repo_policy, legacy_policy=None):
    """Return the union of denied placements for repo across both policy tables; fail closed on invalid entries."""
    if type(repo) is not str or not repo.strip() or repo != repo.strip() or not isinstance(repo_policy, dict):
        return frozenset()
    denied = set()
    repos = repo_policy.get("repos")
    if isinstance(repos, dict):
        _, entry, ambig = _lookup_repo_entry(repos, repo)
        if ambig:
            return DENIABLE_PLACEMENTS
        items, ok = _entry_denied_placements(entry)
        if not ok:
            return DENIABLE_PLACEMENTS
        denied.update(items)
    legacy = legacy_policy if isinstance(legacy_policy, dict) else repo_policy.get("legacy_policy")
    legacy_repos = legacy.get("repos") if isinstance(legacy, dict) else None
    if isinstance(legacy_repos, dict):
        _, entry, ambig = _lookup_repo_entry(legacy_repos, repo)
        if ambig:
            return DENIABLE_PLACEMENTS
        items, ok = _entry_denied_placements(entry)
        if not ok:
            return DENIABLE_PLACEMENTS
        denied.update(items)
    return frozenset(denied)


class _EveryPlacementOffMachine(frozenset):
    """Denies any placement name but ``local``; lane placement names are not a closed set."""

    def __contains__(self, placement):
        return placement != "local"


HOSTS_ABSENT = object()


def deny_whole_hosts(denied, hosts=HOSTS_ABSENT):
    """Widen a repository's denied placements to every placement of the same machine, never to ``local``.

    ``hosts`` is the raw hosts map of limits.json. When it has a wrong form nobody can tell which placements
    share a machine, so a repository with denied placements is denied every placement off this machine.
    """
    denied = frozenset(denied)
    if not denied or hosts is HOSTS_ABSENT:
        return denied
    from .slots import SlotError, parse_hosts  # slots imports this module

    try:
        machines = [frozenset(host.placements) for host in parse_hosts(hosts).values()]
    except SlotError:
        return _EveryPlacementOffMachine(denied)
    return denied.union(*(machine for machine in machines if machine & denied)) - {"local"}


def _valid_workro_policy(policies):
    if not _valid_repo_policy_schema(policies):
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
    repos = policies.get("repos")
    if not isinstance(repos, dict) or _has_case_colliding_keys(repos):
        return False
    embedded_legacy = policies.get("legacy_policy")
    if isinstance(embedded_legacy, dict) and _has_case_colliding_keys(embedded_legacy.get("repos")):
        return False
    return True


def _entry_explicitly_allows_egress(entry):
    """Allow-list gate: an entry permits egress ONLY when local_only is exact False, keys are allow-listed, source is not phi (any case), denied_placements (if present) is valid, and repo_class (if present) is exact 'normal'."""
    if not isinstance(entry, dict):
        return False
    if any(key not in ALLOWED_POLICY_ENTRY_KEYS for key in entry):
        return False
    if "denied_placements" in entry and not _valid_denied_placements(entry["denied_placements"]):
        return False
    if entry.get("local_only") is not False:
        return False
    if _is_phi_token(entry.get("source")):
        return False
    if "repo_class" in entry:
        rc = entry["repo_class"]
        if type(rc) is not str or rc != "normal":
            return False
    return True


def _entry_explicitly_local_only(entry):
    """Return True only for a well-formed non-PHI entry explicitly declaring local_only=True."""
    if not isinstance(entry, dict):
        return False
    if any(key not in ALLOWED_POLICY_ENTRY_KEYS for key in entry):
        return False
    if _entry_is_phi(entry) or _is_phi_token(entry.get("source")):
        return False
    if "denied_placements" in entry and not _valid_denied_placements(entry["denied_placements"]):
        return False
    if entry.get("local_only") is not True:
        return False
    if "repo_class" in entry:
        rc = entry["repo_class"]
        if type(rc) is not str or rc not in ("normal", "local_only"):
            return False
    return True


def _entry_well_formed_for_auth(entry):
    """Return True if entry is absent or structurally well-formed for local-only authorization."""
    if entry is None:
        return True
    if not isinstance(entry, dict):
        return False
    if any(key not in ALLOWED_POLICY_ENTRY_KEYS for key in entry):
        return False
    if "denied_placements" in entry and not _valid_denied_placements(entry["denied_placements"]):
        return False
    if type(entry.get("local_only")) is not bool:
        return False
    if "repo_class" in entry:
        rc = entry["repo_class"]
        if type(rc) is not str or rc not in ("normal", "local_only"):
            return False
    return True


def _compute_repo_provenance(workro_entry, legacy_entry, in_legacy_list, *, prior_tag=None, trust_workro_without_legacy=True):
    w_denied, w_ok = _entry_denied_placements(workro_entry)
    l_denied, l_ok = _entry_denied_placements(legacy_entry)
    if _entry_is_phi(workro_entry) or _entry_is_phi(legacy_entry) or prior_tag == "phi":
        return "phi"
    if (not (w_ok and l_ok)
            or len(w_denied | l_denied) > MAX_DENIED_PLACEMENTS
            or not _entry_well_formed_for_auth(workro_entry)
            or not _entry_well_formed_for_auth(legacy_entry)
            or prior_tag == "defensive_downgrade"):
        return "defensive_downgrade"
    if (workro_entry is not None and _entry_explicitly_allows_egress(workro_entry)
            and legacy_entry is not None and _entry_explicitly_allows_egress(legacy_entry)
            and not in_legacy_list):
        return "trusted_normal"
    if _entry_explicitly_local_only(legacy_entry) or in_legacy_list:
        return "trusted_local_only"
    if _entry_explicitly_local_only(workro_entry) and (trust_workro_without_legacy or legacy_entry is not None):
        return "trusted_local_only"
    return "defensive_downgrade"


def _extract_legacy_restrictions(legacy_policy):
    """Import ONLY restrictions from legacy policy; any entry without an explicit decidable egress-allow becomes local_only."""
    if not _valid_legacy_policy_schema(legacy_policy):
        return None
    has_repos = "repos" in legacy_policy
    has_list = "local_only" in legacy_policy
    if not has_repos and not has_list:
        return None
    restricted = set()
    if has_repos:
        repos = legacy_policy["repos"]
        if not isinstance(repos, dict) or _has_case_colliding_keys(repos):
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
    prior_provenance = workro_policy.get(REPO_PROVENANCE_KEY)
    if prior_provenance is not None and (not isinstance(prior_provenance, dict) or _has_case_colliding_keys(prior_provenance)):
        return None
    raw_restrictions = _extract_legacy_restrictions(legacy_policy)
    if raw_restrictions is None:
        return None
    merged_repos = {}
    merged_provenance = {}
    legacy_repos = legacy_policy.get("repos")
    legacy_repos_by_lower = (
        {k.lower(): (k, v) for k, v in legacy_repos.items()}
        if isinstance(legacy_repos, dict)
        else {}
    )
    legacy_list = legacy_policy.get("local_only") if isinstance(legacy_policy.get("local_only"), list) else []
    legacy_list_lower = {item.lower() for item in legacy_list}
    canonical_by_lower = {}
    for name in workro_policy["repos"]:
        canonical_by_lower[name.lower()] = name
    for folded, (leg_name, _) in legacy_repos_by_lower.items():
        canonical_by_lower.setdefault(folded, leg_name)
    for name in sorted(raw_restrictions):
        canonical_by_lower.setdefault(name.lower(), name)
    restrictions = {canonical_by_lower[name.lower()] for name in raw_restrictions}
    for name, entry in workro_policy["repos"].items():
        if not isinstance(entry, dict):
            return None
        merged_entry = dict(entry)
        folded = name.lower()
        leg_pair = legacy_repos_by_lower.get(folded)
        legacy_entry = leg_pair[1] if leg_pair is not None else None
        in_legacy_list = folded in legacy_list_lower
        _, prior_tag, prior_ambig = _lookup_repo_entry(prior_provenance, name) if isinstance(prior_provenance, dict) else (None, None, False)
        if prior_ambig or (prior_tag is not None and prior_tag not in VALID_PROVENANCE_TAGS):
            return None
        merged_provenance[name] = _compute_repo_provenance(
            entry, legacy_entry, in_legacy_list, prior_tag=prior_tag, trust_workro_without_legacy=True,
        )
        w_denied, w_ok = _entry_denied_placements(entry)
        l_denied, l_ok = _entry_denied_placements(legacy_entry)
        if w_ok and l_ok:
            combined_denied = w_denied | l_denied
            if len(combined_denied) > MAX_DENIED_PLACEMENTS:
                restrictions.add(name)
            elif combined_denied:
                merged_entry["denied_placements"] = sorted(combined_denied)
        else:
            restrictions.add(name)
        merged_repos[name] = merged_entry
        if (not _entry_explicitly_allows_egress(entry)
                or not isinstance(legacy_repos, dict)
                or not _entry_explicitly_allows_egress(legacy_entry)):
            restrictions.add(name)
    extra_names = set(restrictions) | set(canonical_by_lower.values())
    for name in extra_names:
        if name not in merged_provenance:
            folded = name.lower()
            leg_pair = legacy_repos_by_lower.get(folded)
            legacy_entry = leg_pair[1] if leg_pair is not None else None
            in_legacy_list = folded in legacy_list_lower
            _, prior_tag, prior_ambig = _lookup_repo_entry(prior_provenance, name) if isinstance(prior_provenance, dict) else (None, None, False)
            if prior_ambig or (prior_tag is not None and prior_tag not in VALID_PROVENANCE_TAGS):
                return None
            merged_provenance[name] = _compute_repo_provenance(
                None, legacy_entry, in_legacy_list, prior_tag=prior_tag, trust_workro_without_legacy=True,
            )
    for name in restrictions:
        existing = merged_repos.get(name)
        if isinstance(existing, dict):
            tightened = dict(existing)
            tightened["local_only"] = True
            merged_repos[name] = tightened
        else:
            merged_repos[name] = {"local_only": True, "source": "legacy_restriction"}
    merged = {key: value for key, value in workro_policy.items() if key not in ("sha256", "repos", REPO_PROVENANCE_KEY)}
    merged["repos"] = merged_repos
    merged["legacy_policy"] = legacy_policy
    merged[REPO_PROVENANCE_KEY] = merged_provenance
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
    if not isinstance(local_policy, dict) or REPO_PROVENANCE_KEY in local_policy:
        return None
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
        if REPO_PROVENANCE_KEY in local_policy:
            return None
        return _resolve_local_policy_with_legacy(local_dir, local_policy, settings)

    if example_dir is None:
        return None
    example = _read_json_dict(Path(example_dir) / "repo-policy.json", allow_checkout=True)
    if not isinstance(example, dict) or REPO_PROVENANCE_KEY in example:
        return None
    repos = example.get("repos")
    if not isinstance(repos, dict):
        return None
    if any(not isinstance(entry, dict) or entry.get("local_only") is not True for entry in repos.values()):
        return None
    return example


def _validate_workro_policy_checked(local_policy):
    """Validate repo-policy.json, distinguishing digest mismatch from unreadable/invalid schema."""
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
            schema_ok = _valid_repo_policy_schema(patched)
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
    if REPO_PROVENANCE_KEY in local_policy:
        return None, POLICY_UNREADABLE_REASON, f"repo policy unreadable: reserved key {REPO_PROVENANCE_KEY!r} forbidden on disk"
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
        legacy_policy = {"repos": {}}
    else:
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
    merged = merge_repo_policies(local_policy, legacy_policy)
    if merged is None:
        return None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid legacy policy or merge failed"
    return merged, None, None


def classify_repo_policy(repo, merged_policy):
    """Classify repo from original entries in both policy tables (never from a merged boolean)."""
    if merged_policy is None:
        return DataLevelDecision(False, None, POLICY_UNREADABLE_REASON, "repo policy unreadable: merged policy is None")
    err_reason, err_msg = _validate_workro_policy_checked(merged_policy)
    if err_reason is not None:
        return DataLevelDecision(False, None, err_reason, err_msg)
    legacy = merged_policy.get("legacy_policy")
    if not isinstance(legacy, dict) or _extract_legacy_restrictions(legacy) is None:
        return DataLevelDecision(False, None, POLICY_UNREADABLE_REASON, "repo policy unreadable: invalid legacy policy")
    if type(repo) is not str or not repo.strip() or repo != repo.strip():
        return DataLevelDecision(False, None, POLICY_REPO_MISSING_REASON, f"repo {repo!r} has no entry in repo policy; a policy entry is needed")
    _, workro_entry, w_ambig = _lookup_repo_entry(merged_policy["repos"], repo)
    legacy_repos = legacy.get("repos") if isinstance(legacy.get("repos"), dict) else {}
    legacy_list = legacy.get("local_only") if isinstance(legacy.get("local_only"), list) else []
    _, legacy_entry, l_ambig = _lookup_repo_entry(legacy_repos, repo)
    if w_ambig or l_ambig:
        return DataLevelDecision(False, None, POLICY_UNREADABLE_REASON, f"repo policy unreadable: duplicate case-colliding entries for {repo!r}")
    in_legacy_list = any(type(item) is str and item.lower() == repo.lower() for item in legacy_list)
    if workro_entry is None and legacy_entry is None and not in_legacy_list:
        return DataLevelDecision(False, None, POLICY_REPO_MISSING_REASON, f"repo {repo!r} has no entry in repo policy; a policy entry is needed")
    prov_map = merged_policy.get(REPO_PROVENANCE_KEY)
    _, raw_prov, p_ambig = _lookup_repo_entry(prov_map, repo) if isinstance(prov_map, dict) else (None, None, False)
    if p_ambig:
        return DataLevelDecision(False, None, POLICY_UNREADABLE_REASON, f"repo policy unreadable: duplicate case-colliding provenance for {repo!r}")
    if _entry_is_phi(workro_entry) or _entry_is_phi(legacy_entry) or raw_prov == "phi":
        return DataLevelDecision(
            False, NO_MODEL_LEVEL, DATA_LEVEL_NO_MODEL_REASON,
            f"data_level 'phi' forbids all model calls for repo {repo!r}",
            provenance="phi", trusted_local_only=False,
        )
    egress_allowed = (
        workro_entry is not None and _entry_explicitly_allows_egress(workro_entry)
        and legacy_entry is not None and _entry_explicitly_allows_egress(legacy_entry)
        and not in_legacy_list
    )
    if raw_prov in VALID_PROVENANCE_TAGS:
        provenance = raw_prov
    else:
        provenance = _compute_repo_provenance(
            workro_entry, legacy_entry, in_legacy_list, trust_workro_without_legacy=False,
        )
    if provenance == "trusted_normal" and egress_allowed:
        return DataLevelDecision(True, "normal", None, None, provenance="trusted_normal", trusted_local_only=False)
    if provenance == "trusted_local_only":
        return DataLevelDecision(True, "local_only", None, None, provenance="trusted_local_only", trusted_local_only=True)
    return DataLevelDecision(True, "local_only", None, None, provenance="defensive_downgrade", trusted_local_only=False)


def local_only(node, policies, legacy_policies=None, lanes_cfg=None):
    """Compatibility entry point through the complete egress decision."""
    from .route import may_egress, parse_node_egress, parse_repo_policy, parse_stage_register

    parsed_node = parse_node_egress(node, lanes_cfg)
    parsed_policy = parse_repo_policy(policies, legacy_policies)
    parsed_stages = parse_stage_register(lanes_cfg)
    if parsed_node is not None and parsed_policy is not None:
        policy_map = dict(parsed_policy.repos)
        matched_key, matched_val, ambig = _lookup_repo_entry(policy_map, parsed_node.repo)
        if ambig:
            return True
        if matched_key is not None and matched_key != parsed_node.repo and parsed_node.repo not in policy_map:
            parsed_policy = type(parsed_policy)(
                tuple(sorted({**policy_map, parsed_node.repo: matched_val}.items())),
                parsed_policy.denied_placements,
                parsed_policy.repo_provenance,
            )
    return not may_egress(parsed_node, parsed_policy, parsed_stages)
