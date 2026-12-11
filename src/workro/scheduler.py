"""Deterministic task-graph validation and durable ledger-backed scheduler."""

from functools import lru_cache
import os
import math
import re
import time

from workro.ledger import Ledger
from workro.model_lineage import infer_family_from_model
from workro.redclass import VALID_RED_CLASSES, classify_failure

NODE_TYPES = frozenset(
    {"implement", "review", "diagnose", "host_accept", "merge", "replay"}
)
READONLY_NODE_TYPES = frozenset(
    {"review", "diagnose", "host_accept", "merge", "replay"}
)
RISK_LEVELS = frozenset({"small", "normal", "high"})
DEFAULT_CANDIDATE_FAMILIES = frozenset(
    {"openai", "anthropic", "google", "xai", "cursor"}
)

_SHARED_RESOURCE_ALIASES = {
    "lockfile": "lockfile",
    "lockfiles": "lockfile",
    "migration_seq": "migration_seq",
    "migration": "migration_seq",
    "migrations": "migration_seq",
    "migration_sequence": "migration_seq",
    "generated_artifact": "generated_artifact",
    "generated_artifacts": "generated_artifact",
    "generated": "generated_artifact",
    "deploy_target": "deploy_target",
    "deploy_targets": "deploy_target",
    "deploy": "deploy_target",
}
_PATH_NORMALIZED_RESOURCE_KINDS = frozenset({"lockfile", "generated_artifact"})
_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_HOST_ACCEPT_STAGE_NAMES = frozenset(
    {"host_accept", "macos_accept", "macos_host_accept"}
)
_MACOS_HOST_CONSTRAINTS = frozenset({"host:macos", "host:mac", "macos_host"})
_LOCAL_PLACEMENT_CONSTRAINTS = frozenset({"any", "local_only", "local", "host:local"})
_NON_NORMAL_DATA_LEVELS = frozenset({"phi", "local_only"})


class GraphError(ValueError):
    """Raised on task-graph rule violations or illegal scheduler transitions."""

    def __init__(self, message, code=None):
        self.code = code or message
        full = message if (not code or code in message) else f"{code}: {message}"
        super().__init__(full)


def _is_strict_int(val):
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val):
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
    )


def _resolve_now(now):
    if now is None:
        return time.time()
    if not _is_finite_number(now) or now < 0:
        raise GraphError("invalid timestamp", code="invalid_timestamp")
    return float(now)


def normalize_path(path):
    """Normalize a POSIX-style repository path or glob pattern.

    Trailing slashes denote directory ownership and normalize to '<dir>/**'.
    Repository root '.' / './' normalizes to '**'.
    Rejects empty/non-string paths, absolute paths, escaping '..', and '..' after '**'.
    """
    if not isinstance(path, str) or not path.strip():
        raise GraphError("owned_files entry must be a non-empty string", code="invalid_owned_file")
    cleaned = path.strip().replace("\\", "/")
    if cleaned.startswith("/"):
        raise GraphError(f"owned_files path must be repo-relative: {path!r}", code="invalid_owned_file")
    is_dir = cleaned.endswith("/")
    cleaned = re.sub(r"/+", "/", cleaned).rstrip("/")
    stack = []
    for seg in cleaned.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not stack:
                raise GraphError(
                    f"owned_files path escapes repository root: {path!r}",
                    code="invalid_owned_file",
                )
            if "**" in stack:
                raise GraphError(
                    f"owned_files path has parent traversal after '**': {path!r}",
                    code="invalid_owned_file",
                )
            stack.pop()
        else:
            stack.append(seg)
    if not stack:
        return "**"
    norm = "/".join(stack)
    if is_dir and not norm.endswith("/**") and norm != "**":
        norm = f"{norm}/**"
    return norm


def _normalize_overlap_path(path):
    """Return the canonical path/glob used by all overlap checks.

    Case-folds characters outside glob character classes ([...]) while
    preserving bracket-class bodies intact so ranges such as [A-z] are
    expanded on their original character bounds before case folding.
    """
    norm = normalize_path(path)
    out = []
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "[":
            j = i + 1
            if j < n and norm[j] in ("!", "^"):
                j += 1
            if j < n and norm[j] == "]":
                j += 1
            while j < n and norm[j] not in ("]", "/"):
                j += 1
            if j < n and norm[j] == "]":
                out.append(norm[i : j + 1])
                i = j + 1
                continue
        out.append(ch.lower())
        i += 1
    return "".join(out)


FORBIDDEN_OWNED_FILES = frozenset({".gitattributes", ".gitmodules", ".lfsconfig"})


def validate_owned_entry(raw_entry, *, strict_canonical=False):
    """Validate a repo-relative owned_files entry/pattern and return normalized POSIX path."""
    if not isinstance(raw_entry, str) or not raw_entry or raw_entry != raw_entry.strip():
        raise GraphError("owned_files entry must be a canonical non-empty string", code="invalid_owned_files")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_entry):
        raise GraphError("owned_files entry contains control chars", code="invalid_owned_files")
    if "\\" in raw_entry or raw_entry.startswith("/"):
        raise GraphError(f"owned_files entry must be repo-relative POSIX path: {raw_entry!r}", code="invalid_owned_files")
    if strict_canonical and (raw_entry.startswith("~") or "//" in raw_entry or raw_entry.endswith("/")):
        raise GraphError(f"owned_files entry is not canonical: {raw_entry!r}", code="invalid_owned_files")
    parts = (raw_entry if strict_canonical else raw_entry.rstrip("/")).split("/")
    for part in parts:
        if part == ".." or (strict_canonical and part in ("", ".")):
            raise GraphError(f"owned_files contains forbidden segment {part!r}", code="invalid_owned_files")
        if part.lower() == ".git":
            raise GraphError("owned_files contains forbidden .git path", code="forbidden_git_path")
        if strict_canonical and part.lower() in FORBIDDEN_OWNED_FILES:
            raise GraphError(f"owned_files contains forbidden segment {part!r}", code="invalid_owned_files")
    norm = normalize_path(raw_entry)
    if norm.startswith("/") or norm == ".." or norm.startswith("../"):
        raise GraphError(f"invalid owned_files path: {raw_entry!r}", code="invalid_owned_files")
    if any(p.lower() == ".git" for p in norm.split("/")):
        raise GraphError("owned_files contains forbidden .git path", code="forbidden_git_path")
    return raw_entry if strict_canonical else norm


def is_needs_human_receipt(event):
    return event.get("type") == "receipt" and (
        event.get("status") == "needs_human"
        or (event.get("status") == "backpressure" and event.get("state") == "retryable_failed"
            and event.get("exit_code") == 20
            and (event.get("reason") or "").split(":", 1)[0] == "needs_human")
    )


CONFIRMED_WORKER_RELEASE_STATUSES = frozenset({"released", "stopped_and_released", "operator_override"})


def is_confirmed_released_failed_writer(event, submit, following_events):
    """True when a non-local failed writer receipt is paired with confirmed worker_release and attempt_failed release."""
    if (
        not isinstance(event, dict)
        or not isinstance(submit, dict)
        or event.get("type") != "receipt"
        or event.get("status") != "failed"
        or event.get("state") == "writer_unconfirmed"
    ):
        return False
    sub_did = submit.get("sample_ref")
    if not (isinstance(sub_did, str) and sub_did.strip() and event.get("sample_ref") == sub_did):
        return False
    sub_att, sub_fence = submit.get("attempt"), submit.get("fence")
    if sub_att is not None and event.get("attempt") != sub_att:
        return False
    if sub_fence is not None and event.get("fence") != sub_fence:
        return False
    has_worker_release = any(
        ev.get("type") == "worker_release"
        and ev.get("status") in CONFIRMED_WORKER_RELEASE_STATUSES
        and ev.get("sample_ref") == sub_did
        and (sub_att is None or ev.get("attempt") == sub_att)
        and (sub_fence is None or ev.get("fence") == sub_fence)
        for ev in following_events
    )
    has_attempt_release = any(
        ev.get("type") == "release"
        and ev.get("status") in ("attempt_failed", "operator_override")
        and (sub_fence is None or ev.get("fence") in (None, sub_fence))
        for ev in following_events
    )
    return has_worker_release and has_attempt_release


def is_unconfirmed_writer_receipt(event, submit, *, following_events=()):
    if following_events and is_confirmed_released_failed_writer(event, submit, following_events):
        return False
    return event.get("state") == "writer_unconfirmed" or (
        submit.get("node_type") == "implement"
        and submit.get("placement") not in (None, "local", "local_orca_worker")
        and (event.get("status") == "failed" or is_needs_human_receipt(event))
    )


def classify_bound_receipt(ev, active_submit):
    """Classify a terminal receipt bound to active_submit, or return None."""
    if active_submit is None:
        return None
    if ev.get("state") == "before_submit_point" or ev.get("status") == "before_submit_point" or is_unconfirmed_writer_receipt(ev, active_submit):
        return None
    if ev.get("status") == "backpressure" and not is_needs_human_receipt(ev):
        return None
    ev_att = ev.get("attempt")
    if not (_is_strict_int(ev_att) and ev_att >= 1 and ev_att == active_submit.get("attempt")):
        return None
    sub_did = active_submit.get("sample_ref")
    rec_did = ev.get("sample_ref")
    if active_submit.get("placement") in ("local_audit", "local_non_repo") and sub_did is None:
        if rec_did is not None:
            return None
    elif not (isinstance(sub_did, str) and bool(sub_did.strip()) and rec_did == sub_did):
        return None
    ec = ev.get("exit_code")
    status_val = ev.get("status")
    state_val = ev.get("state")
    if _is_strict_int(ec) and ec == 0 and status_val == "completed" and state_val in (None, "completed"):
        return "done"
    if is_needs_human_receipt(ev):
        return "needs_human"
    if status_val == "failed" or state_val == "failed" or (_is_strict_int(ec) and ec != 0):
        return "failed"
    return None


def _tokenize_segment_glob(seg):
    tokens = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not tokens or tokens[-1] != ("star", None):
                tokens.append(("star", None))
            i += 1
        elif ch == "?":
            tokens.append(("any", None))
            i += 1
        elif ch == "[":
            j = i + 1
            neg = False
            if j < n and seg[j] in ("!", "^"):
                neg = True
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                tokens.append(("lit", "["))
                i += 1
            else:
                body = seg[i + 1 + (1 if neg else 0) : j]
                chars = set()
                k = 0
                while k < len(body):
                    if k + 2 < len(body) and body[k + 1] == "-":
                        lo, hi = ord(body[k]), ord(body[k + 2])
                        if lo <= hi:
                            for code in range(lo, hi + 1):
                                chars.add(chr(code).lower())
                        k += 3
                    else:
                        chars.add(body[k].lower())
                        k += 1
                tokens.append(("class", frozenset(chars), neg))
                i = j + 1
        else:
            tokens.append(("lit", ch.lower()))
            i += 1
    return tuple(tokens)


def _single_char_intersects(a, b):
    ka, kb = a[0], b[0]
    if ka == "any" or kb == "any":
        return True
    if ka == "lit" and kb == "lit":
        return a[1] == b[1]
    if ka == "lit" and kb == "class":
        return (a[1] not in b[1]) if b[2] else (a[1] in b[1])
    if kb == "lit" and ka == "class":
        return (b[1] not in a[1]) if a[2] else (b[1] in a[1])
    if ka == "class" and kb == "class":
        ca, na = a[1], a[2]
        cb, nb = b[1], b[2]
        if not na and not nb:
            return bool(ca & cb)
        if not na and nb:
            return bool(ca - cb)
        if na and not nb:
            return bool(cb - ca)
        return True
    return False


@lru_cache(maxsize=4096)
def _segment_patterns_intersect(s1, s2):
    t1 = _tokenize_segment_glob(s1)
    t2 = _tokenize_segment_glob(s2)
    n1, n2 = len(t1), len(t2)
    memo = {}

    def dp(i, j):
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif i < n1 and t1[i][0] == "star":
            res = dp(i + 1, j) or (j < n2 and dp(i, j + 1))
        elif j < n2 and t2[j][0] == "star":
            res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _single_char_intersects(t1[i], t2[j]) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def _has_glob_meta(segs):
    return any(any(ch in seg for ch in ("*", "?", "[")) for seg in segs)


def _is_literal_prefix_of_pattern(lit_segs, pat_segs):
    if _has_glob_meta(lit_segs) or len(lit_segs) >= len(pat_segs):
        return False
    for k, seg in enumerate(lit_segs):
        pseg = pat_segs[k]
        if pseg == "**":
            return True
        if not _segment_patterns_intersect(seg, pseg):
            return False
    return True


def paths_overlap(path_a, path_b):
    """Return True if two normalized paths or globs intersect or share a literal dir prefix."""
    na = _normalize_overlap_path(path_a)
    nb = _normalize_overlap_path(path_b)
    segs1 = tuple(na.split("/"))
    segs2 = tuple(nb.split("/"))

    # Literal path prefix containment: e.g. 'src/a' owns 'src/a/b.py', 'src/a/**', 'src/*/b/c.py'.
    if _is_literal_prefix_of_pattern(segs1, segs2) or _is_literal_prefix_of_pattern(segs2, segs1):
        return True

    n1, n2 = len(segs1), len(segs2)
    memo = {}

    def dp(i, j):
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == n1 and j == n2:
            res = True
        elif i < n1 and segs1[i] == "**":
            res = dp(i + 1, j) or (j < n2 and dp(i, j + 1))
        elif j < n2 and segs2[j] == "**":
            res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
        elif i < n1 and j < n2:
            res = _segment_patterns_intersect(segs1[i], segs2[j]) and dp(i + 1, j + 1)
        else:
            res = False
        memo[key] = res
        return res

    return dp(0, 0)


def _normalize_shared_resource_entry(entry):
    if isinstance(entry, str):
        if ":" not in entry:
            raise GraphError(
                f"shared_resources string must be 'kind:name': {entry!r}",
                code="invalid_shared_resource",
            )
        raw_kind, raw_name = entry.split(":", 1)
    elif isinstance(entry, dict):
        raw_kind = entry.get("kind") or entry.get("type")
        raw_name = (
            entry.get("name")
            if entry.get("name") is not None
            else (entry.get("id") if entry.get("id") is not None else entry.get("target"))
        )
    else:
        raise GraphError(
            f"invalid shared_resources entry: {entry!r}",
            code="invalid_shared_resource",
        )

    if not isinstance(raw_kind, str) or raw_kind.strip().lower() not in _SHARED_RESOURCE_ALIASES:
        raise GraphError(
            f"unknown shared resource kind: {raw_kind!r}",
            code="invalid_shared_resource",
        )
    kind = _SHARED_RESOURCE_ALIASES[raw_kind.strip().lower()]
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise GraphError(
            f"shared resource {kind!r} missing name",
            code="invalid_shared_resource",
        )
    name = raw_name.strip()
    if kind in _PATH_NORMALIZED_RESOURCE_KINDS:
        name = _normalize_overlap_path(name)
    return (kind, name)


def extract_shared_resources(node):
    """Extract normalized (kind, name) tuples for declared implicit shared resources."""
    raw = node.get("shared_resources")
    if raw is None:
        return frozenset()
    out = set()
    if isinstance(raw, dict):
        for kind_key, val in raw.items():
            if val is None:
                continue
            items = val if isinstance(val, (list, tuple)) else [val]
            for item in items:
                out.add(_normalize_shared_resource_entry({"kind": kind_key, "name": item}))
    elif isinstance(raw, (list, tuple)):
        for entry in raw:
            out.add(_normalize_shared_resource_entry(entry))
    else:
        raise GraphError(
            "shared_resources must be a list or dict",
            code="invalid_shared_resource",
        )
    return frozenset(out)


def has_valid_mainline(node):
    """Return True if a node carries a non-empty string mainline reference."""
    mainline = node.get("mainline")
    return isinstance(mainline, str) and bool(mainline.strip())


def _effective_data_level(node):
    level = node.get("data_level")
    if isinstance(level, str):
        normalized = level.strip().lower()
        if normalized in _NON_NORMAL_DATA_LEVELS:
            return normalized
        if normalized != "normal":
            return "local_only"
    elif level is not None:
        return "local_only"
    data = node.get("data")
    if not isinstance(data, dict):
        data = {}
    repo_class = data.get("repo_class")
    if isinstance(repo_class, str):
        normalized_class = repo_class.strip().lower()
        if normalized_class == "phi":
            return "phi"
        if normalized_class != "normal":
            return "local_only"
    if data.get("task_local_only"):
        return "local_only"
    return "normal"


def _placement_constraint_is_local(constraint):
    normalized = str(constraint or "").strip().lower()
    if not normalized:
        return True
    if normalized in _LOCAL_PLACEMENT_CONSTRAINTS:
        return True
    if normalized in _MACOS_HOST_CONSTRAINTS:
        return True
    return False


def _validate_non_normal_data_placement(node):
    if _effective_data_level(node) == "normal":
        return
    stages = node.get("stages")
    if stages is None:
        stages = []
    if not isinstance(stages, list):
        return
    for stage in stages:
        if not isinstance(stage, dict):
            continue
        constraint = stage.get("placement_constraint")
        if _placement_constraint_is_local(constraint):
            continue
        raise GraphError(
            f"node {node['id']!r} with non-normal data cannot pin non-local placement {constraint!r}",
            code="non_normal_data_on_remote_placement",
        )


def _validate_implement_size_reuses(node, size):
    if node.get("type") != "implement":
        return
    if not isinstance(size, dict) or not size:
        return
    if "reuses" in size:
        if not isinstance(size["reuses"], list):
            raise GraphError(
                f"implement node {node['id']!r} size.reuses must be a list",
                code="missing_reuses_declaration",
            )
        return
    raise GraphError(
        f"implement node {node['id']!r} missing mandatory size.reuses",
        code="missing_reuses_declaration",
    )


def _validate_repo_for_owned_files(node, owned_files):
    if not owned_files:
        return
    repo = node.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise GraphError(
            f"node {node['id']!r} with owned_files requires non-empty repo",
            code="missing_repo",
        )


def _node_feature_key(node):
    feat = node.get("feature")
    if isinstance(feat, str) and feat.strip():
        return feat.strip()
    graph = node.get("graph")
    if isinstance(graph, str) and graph.strip():
        return graph.strip()
    return node["id"]


def _normalize_sha256(val):
    if not isinstance(val, str) or not _SHA256_RE.match(val.strip()):
        return None
    cleaned = val.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :]
    return cleaned


def _validate_implement_provenance(node, *, approved_plans=None, now=None):
    source = node.get("source")
    if not isinstance(source, dict):
        raise GraphError(
            f"implement node {node['id']!r} missing source provenance",
            code="missing_plan_provenance",
        )
    plan_sha = _normalize_sha256(source.get("plan_sha256"))
    if plan_sha is None:
        raise GraphError(
            f"implement node {node['id']!r} missing valid 64-hex plan_sha256",
            code="invalid_plan_sha256",
        )
    approval = source.get("approval")
    if approval is None:
        raise GraphError(
            f"implement node {node['id']!r} missing approval reference",
            code="missing_approval",
        )
    if isinstance(approval, str):
        approval_id = approval.strip()
        if not approval_id:
            raise GraphError(
                f"implement node {node['id']!r} has empty approval reference",
                code="missing_approval",
            )
        if approved_plans is not None:
            record = approved_plans.get(approval_id)
            if not isinstance(record, dict):
                raise GraphError(
                    f"approval {approval_id!r} not found in approved_plans",
                    code="approval_not_found",
                )
            _validate_approval_record(record, plan_sha, node, now=now)
    elif isinstance(approval, dict):
        _validate_approval_record(approval, plan_sha, node, now=now)
    else:
        raise GraphError(
            f"implement node {node['id']!r} has invalid approval type",
            code="invalid_approval",
        )


def _validate_approval_record(record, plan_sha, node, *, now=None):
    approval_id = record.get("approval_id")
    if not isinstance(approval_id, str) or not approval_id.strip():
        raise GraphError("approval record missing approval_id", code="invalid_approval")
    bound_sha = _normalize_sha256(
        record.get("plan_sha256") or record.get("object_sha256")
    )
    if bound_sha != plan_sha:
        raise GraphError(
            "approval digest does not match node plan_sha256",
            code="approval_digest_mismatch",
        )
    node_target = node.get("target_version")
    rec_target = record.get("target_version")
    if node_target is not None and rec_target is not None and node_target != rec_target:
        raise GraphError(
            "approval target_version mismatch",
            code="approval_target_mismatch",
        )
    expires_at = record.get("expires_at")
    if expires_at is not None:
        if not _is_finite_number(expires_at):
            raise GraphError("invalid approval expires_at", code="invalid_approval")
        if now is not None and float(now) >= float(expires_at):
            raise GraphError("approval expired", code="approval_expired")


def _validate_rule2_host_accept_split(node, data):
    if node.get("host_accept"):
        raise GraphError(
            "implement node must not embed host_accept",
            code="host_accept_must_be_separate_node",
        )
    stages = node.get("stages")
    if stages is None:
        stages = []
    if not isinstance(stages, list):
        raise GraphError("stages must be a list", code="invalid_stages")

    repo_class = data.get("repo_class")
    task_local_only = bool(data.get("task_local_only"))
    forced_local_by_data = task_local_only or repo_class in ("phi", "unknown")

    for stage in stages:
        if not isinstance(stage, dict):
            raise GraphError("each stage must be a dict", code="invalid_stages")
        sname = str(stage.get("name") or "").strip().lower()
        skind = str(stage.get("kind") or stage.get("type") or "").strip().lower()
        constraint = str(stage.get("placement_constraint") or "").strip().lower()
        if sname in _HOST_ACCEPT_STAGE_NAMES or skind == "host_accept":
            raise GraphError(
                "host_accept stage must be split into a separate host_accept node",
                code="host_accept_must_be_separate_node",
            )
        if constraint in _MACOS_HOST_CONSTRAINTS and not forced_local_by_data:
            raise GraphError(
                "implement node must not be pinned to macOS host for host acceptance",
                code="host_accept_must_be_separate_node",
            )
        if stage.get("for_host_accept") and not forced_local_by_data:
            raise GraphError(
                "implement node must not lock placement for host acceptance",
                code="host_accept_must_be_separate_node",
            )


def generate_review_nodes(nodes):
    """Auto-generate Plan §8.1 review nodes per risk tier for implement nodes."""
    result = [dict(n) for n in nodes]
    existing_ids = {n["id"] for n in result if isinstance(n, dict) and "id" in n}
    existing_reviews_by_impl = {}
    for n in result:
        if n.get("type") == "review":
            target = n.get("review_of")
            targets = [target] if target else list(n.get("hard_deps") or [])
            for t in targets:
                existing_reviews_by_impl.setdefault(t, []).append(n)

    def _unique_id(base):
        cand = base
        idx = 2
        while cand in existing_ids:
            cand = f"{base}-{idx}"
            idx += 1
        existing_ids.add(cand)
        return cand

    generated = []
    for n in list(result):
        if n.get("type") != "implement":
            continue
        impl_id = n["id"]
        if existing_reviews_by_impl.get(impl_id):
            continue
        risk = n.get("risk", "normal")
        if risk not in RISK_LEVELS:
            raise GraphError(f"invalid risk tier: {risk!r}", code="invalid_risk")

        base_fields = {
            "graph": n.get("graph"),
            "repo": n.get("repo"),
            "type": "review",
            "risk": risk,
            "owned_files": [],
            "hard_deps": [impl_id],
            "soft_order": [],
            "stack_depth": 0,
            "mainline": n.get("mainline"),
            "review_of": impl_id,
            "stages": [{"name": "review", "placement_constraint": "any"}],
            "data": dict(n.get("data") or {}),
            "source": {"plan_sha256": None, "approval": None},
        }
        if "feature" in n:
            base_fields["feature"] = n["feature"]

        if risk == "small":
            generated.append(
                dict(
                    base_fields,
                    id=_unique_id(f"rev-{impl_id}-accept"),
                    review_role="blind_accept",
                    zero_token_smoke=True,
                )
            )
        elif risk == "normal":
            generated.append(
                dict(
                    base_fields,
                    id=_unique_id(f"rev-{impl_id}-blind"),
                    review_role="blind_cross_family",
                )
            )
        else:  # high: 2 independent distinct-family blind reviews + 1 security review
            generated.append(
                dict(
                    base_fields,
                    id=_unique_id(f"rev-{impl_id}-blind-1"),
                    review_role="blind_primary",
                    requires_owner_confirm=True,
                )
            )
            generated.append(
                dict(
                    base_fields,
                    id=_unique_id(f"rev-{impl_id}-blind-2"),
                    review_role="blind_secondary",
                    requires_owner_confirm=True,
                )
            )
            generated.append(
                dict(
                    base_fields,
                    id=_unique_id(f"rev-{impl_id}-security"),
                    review_role="security",
                    requires_owner_confirm=True,
                )
            )
    result.extend(generated)
    return result


BLIND_REVIEW_ROLES = {None, "blind_primary", "blind_secondary"}
HIGH_RISK_REVIEW_ROLES = ("blind_primary", "blind_secondary", "security")


def review_upstreams(node, by_id, ancestors, writer_bindings=None):
    upstream = {dep for dep in node.get("hard_deps", ()) if by_id[dep]["type"] == "implement"}
    review_of = node.get("review_of")
    if review_of in by_id and by_id[review_of]["type"] == "implement":
        upstream.add(review_of)
    if (writer := (writer_bindings or {}).get(node["id"])) in by_id:
        upstream.add(writer)
    return upstream or {dep for dep in ancestors[node["id"]] if by_id[dep]["type"] == "implement"}


def review_upstream_map(nodes, ancestors, writer_bindings=None):
    return {nid: review_upstreams(node, nodes, ancestors, writer_bindings)
            for nid, node in nodes.items() if node["type"] == "review"}


def replay_lineage(events, upstreams=None):
    """Current route/submit/receipt lineage, keyed by node, with bound terminal receipts."""
    claims, live = {}, {}
    for ev in events:
        nid, kind = ev.get("node"), ev.get("type")
        if kind == "claim" and not ({ev.get("state"), ev.get("status")} & {"heartbeat", "write_ahead"}):
            claims[nid] = (ev.get("attempt"), ev.get("fence"))
            live.pop(nid, None)
            continue
        attempt, fence = claims.get(nid, (None, None))
        if ((attempt is not None and ev.get("attempt", attempt) != attempt)
                or (fence is not None and ev.get("fence", fence) != fence)):
            continue
        state = live.get(nid, {})
        if kind == "release" and ev.get("status") == "ownership_released":
            continue  # The bound receipt determines whether the submission actually stopped.
        if kind in ("release", "reject"):
            live.pop(nid, None)
            if kind == "reject" and ev.get("reason") == "review_rework":
                for review, writers in (upstreams or {}).items():
                    if nid in writers:
                        live.pop(review, None)
        elif kind == "unknown_submitted":
            live[nid] = {**state, "unknown": True, "receipt": None}
        elif not state.get("unknown"):
            if kind == "route" and not state.get("receipt"):
                # A route supersedes pre-submit evidence only before actual submission.
                if state.get("submit"):
                    continue
                model = ev.get("model")
                family = infer_family_from_model(model)
                live[nid] = {"route_model": model, "family": family if family == ev.get("family") else None}
            elif kind == "submit" and ev.get("status") == "submitted" and ev.get("state") in (None, "submitted"):
                family = infer_family_from_model(ev.get("model", state.get("route_model")))
                if family != ev.get("family") or (state and family != state.get("family")):
                    family = None
                live[nid] = {**state, "family": family, "submit": ev, "receipt": None}
            elif kind == "receipt":
                result = classify_bound_receipt(ev, state.get("submit"))
                if result in ("failed", "needs_human"):
                    live.pop(nid, None)
                elif result == "done" and not state.get("receipt"):
                    submit_model = state["submit"].get("model", state.get("route_model"))
                    family = infer_family_from_model(ev.get("model", submit_model))
                    if family != ev.get("family") or family != state.get("family"):
                        family = None
                    live[nid] = {**state, "family": family, "receipt": ev}
    return live


def _validate_review_topology(nodes, by_id, ancestors, *, require_reviews=False, enforce_high_risk_topology=False):
    reviews_by_impl = {n["id"]: [] for n in nodes if n.get("type") == "implement"}
    merge_targets = set()
    for n in nodes:
        if n.get("type") == "review":
            for impl_id in review_upstreams(n, by_id, ancestors):
                if impl_id in reviews_by_impl:
                    reviews_by_impl[impl_id].append(n)
        elif n.get("type") == "merge":
            for anc in ancestors.get(n["id"], ()):
                if anc in reviews_by_impl:
                    merge_targets.add(anc)

    for impl_id, rev_nodes in reviews_by_impl.items():
        impl = by_id[impl_id]
        risk = impl.get("risk", "normal")
        if risk == "high" and enforce_high_risk_topology:
            if any("risk" in review and review["risk"] != "high" for review in rev_nodes):
                raise GraphError("high-risk review cannot downgrade risk", code="review_risk_downgrade")
            if sorted(str(r.get("review_role")) for r in rev_nodes) != sorted(HIGH_RISK_REVIEW_ROLES):
                raise GraphError(f"high-risk node {impl_id!r} requires all three review roles", code="incomplete_review_topology")
            continue
        must_check = require_reviews or bool(rev_nodes) or (impl_id in merge_targets)
        if not must_check:
            continue
        if risk in ("small", "normal"):
            if len(rev_nodes) < 1:
                raise GraphError(
                    f"{risk}-risk node {impl_id!r} requires at least 1 review node",
                    code="incomplete_review_topology",
                )
        elif risk == "high" and require_reviews:
            security = [r for r in rev_nodes if r.get("review_role") == "security"]
            blind = [r for r in rev_nodes if r.get("review_role") != "security"]
            if len(blind) < 2 or len(security) < 1:
                raise GraphError(
                    f"high-risk node {impl_id!r} requires 2 distinct blind reviews and 1 security review",
                    code="incomplete_review_topology",
                )


def _normalize_family(val):
    if not isinstance(val, str):
        return None
    cleaned = val.strip().lower()
    if not cleaned or cleaned == "unknown":
        return None
    return cleaned


def _resolve_claimed_and_model(claimed_family, model, *, allow_family_only=False):
    if model is None and allow_family_only:
        return _normalize_family(claimed_family), None
    inferred = infer_family_from_model(model)
    if inferred is None:
        return None, "unknown_writer_family"
    if claimed_family is not None and _normalize_family(claimed_family) != inferred:
        return None, "contradictory_writer_family"
    return inferred, None


def _resolve_actual_obj(actual_obj):
    actual_model = (
        actual_obj.get("served_model")
        if "served_model" in actual_obj
        else actual_obj.get("model")
    )
    return _resolve_claimed_and_model(
        actual_obj.get("family"),
        actual_model,
        allow_family_only="served_model" not in actual_obj and "model" not in actual_obj,
    )


def resolve_review_exclusion(
    review_node,
    nodes_by_id,
    *,
    gateway_groups=None,
    candidate_families=None,
    actual_families=None,
    ancestors=None,
    actual_errors=None,
    upstreams=None,
    lineage=None,
):
    """Derive reviewer family exclusions strictly from upstream writer actual/route state.

    Never reads draft-supplied exclude_family/excluded_families on review_node.
    """
    pool = frozenset(
        f.strip().lower()
        for f in (
            DEFAULT_CANDIDATE_FAMILIES
            if candidate_families is None
            else candidate_families
        )
        if isinstance(f, str) and f.strip() and f.strip().lower() != "unknown"
    )
    if ancestors is None:
        ancestors = _compute_ancestors(nodes_by_id)
    actual_map = actual_families or {}
    err_map = actual_errors or {}
    gw_map = gateway_groups or {}

    if upstreams is None:
        upstreams = review_upstream_map(nodes_by_id, ancestors)
    writer_ids = upstreams[review_node["id"]]
    high_writers = {wid for wid in writer_ids if nodes_by_id[wid].get("risk") == "high"}
    if not writer_ids:
        writer = review_node.get("writer")
        if isinstance(writer, dict) and writer.get("verified") is True and writer.get("status") == "verified" and writer.get("verified_by") in {"gateway_usage", "ledger", "audit"}:
            writer_model = writer.get("served_model") if "served_model" in writer else writer.get("model")
            actual_fam, writer_err = _resolve_claimed_and_model(
                writer.get("actual_family"), writer_model,
                allow_family_only="served_model" not in writer and "model" not in writer,
            )
            if writer_err is not None:
                return {"blocked": True, "reason": writer_err, "excluded": frozenset(), "eligible": frozenset()}
            if actual_fam not in pool:
                return {"blocked": True, "reason": "unknown_writer_family", "excluded": frozenset(), "eligible": frozenset()}
            excluded = {actual_fam}
            eligible = pool - excluded
            needs_two = review_node.get("risk") == "high" and review_node.get("review_role") != "security"
            if needs_two and len(eligible) < 2:
                return {"blocked": True, "reason": "insufficient_distinct_reviewer_families", "excluded": frozenset(excluded), "eligible": frozenset()}
            return {"blocked": not bool(eligible), "reason": "no_eligible_reviewer_family" if not eligible else None,
                    "required_reviewer_families": 2 if needs_two else 1,
                    "excluded": frozenset(excluded), "eligible": frozenset(eligible)}
        return {
            "blocked": True,
            "reason": "unknown_writer_family",
            "excluded": frozenset(),
            "eligible": frozenset(),
        }

    writer_excluded = set()
    for wid in sorted(writer_ids):
        if wid in err_map:
            return {
                "blocked": True,
                "reason": err_map[wid],
                "excluded": frozenset(writer_excluded),
                "eligible": frozenset(),
            }
        writer = nodes_by_id[wid]
        actual_fam = _normalize_family(actual_map.get(wid))
        if high_writers and lineage is not None:
            evidence = lineage.get(wid, {})
            actual_fam = evidence.get("family") if evidence.get("receipt") else None
        elif actual_fam is None:
            actual_obj = writer.get("actual")
            if isinstance(actual_obj, dict):
                actual_fam, actual_err = _resolve_actual_obj(actual_obj)
                if actual_err is not None:
                    return {
                        "blocked": True,
                        "reason": actual_err,
                        "excluded": frozenset(writer_excluded),
                        "eligible": frozenset(),
                    }

        if actual_fam is not None:
            writer_excluded.add(actual_fam)
            continue

        # Writer actual.family unverified: must know a non-empty gateway group, else block (Plan §18 P2).
        route = writer.get("route") if isinstance(writer.get("route"), dict) else {}
        group = route.get("group") or route.get("gateway_group")
        if not isinstance(group, str) or not group.strip() or group not in gw_map:
            return {
                "blocked": True,
                "reason": "unknown_writer_family_and_gateway_group",
                "excluded": frozenset(writer_excluded),
                "eligible": frozenset(),
            }
        raw_group_fams = gw_map.get(group)
        if not raw_group_fams:
            return {
                "blocked": True,
                "reason": "unknown_writer_family_and_gateway_group",
                "excluded": frozenset(writer_excluded),
                "eligible": frozenset(),
            }
        group_fams = set()
        for fam in raw_group_fams:
            nf = _normalize_family(fam)
            if nf is None:
                return {
                    "blocked": True,
                    "reason": "unknown_writer_family_and_gateway_group",
                    "excluded": frozenset(writer_excluded),
                    "eligible": frozenset(),
                }
            group_fams.add(nf)

        req_fam, route_err = _resolve_claimed_and_model(
            route.get("family"),
            route.get("model"),
            allow_family_only=False,
        )
        if route_err is not None:
            return {
                "blocked": True,
                "reason": route_err,
                "excluded": frozenset(writer_excluded),
                "eligible": frozenset(),
            }

        writer_excluded.update(group_fams)
        if req_fam is not None:
            writer_excluded.add(req_fam)

    excluded = set(writer_excluded)
    live_sibling = False
    if high_writers and review_node.get("review_role") in BLIND_REVIEW_ROLES:
        for nid, other_writers in upstreams.items():
            if (nid == review_node["id"] or not (high_writers & other_writers)
                    or nodes_by_id[nid].get("review_role") not in BLIND_REVIEW_ROLES):
                continue
            if lineage is not None:
                if nid not in lineage:
                    continue
                sibling_family = lineage[nid].get("family")
            else:
                sibling_family = actual_map.get(nid)
                if nid not in actual_map and nid not in err_map:
                    actual = nodes_by_id[nid].get("actual")
                    if not isinstance(actual, dict):
                        continue
                    sibling_family, _ = _resolve_actual_obj(actual)
            if sibling_family is None or nid in err_map:
                return {"blocked": True, "reason": "unverifiable_sibling_family",
                        "excluded": frozenset(excluded), "eligible": frozenset()}
            live_sibling = True
            excluded.add(sibling_family)

    eligible = pool - excluded
    if not eligible:
        return {
            "blocked": True,
            "reason": "no_eligible_reviewer_family",
            "excluded": frozenset(excluded),
            "eligible": frozenset(),
        }
    needs_two = bool(high_writers and not live_sibling and review_node.get("review_role") in BLIND_REVIEW_ROLES)
    if needs_two and len(eligible) < 2:
        return {"blocked": True, "reason": "two_reviewer_families_unavailable",
                "excluded": frozenset(excluded), "eligible": frozenset(eligible)}
    return {
        "blocked": False,
        "reason": None,
        "required_reviewer_families": 2 if needs_two else 1,
        "excluded": frozenset(excluded),
        "eligible": frozenset(eligible),
    }


def _compute_ancestors(by_id):
    """Validate hard_deps existence + acyclicity and return transitive ancestors per node."""
    color = {}  # 0=unvisited, 1=visiting, 2=done
    ancestors = {}

    def dfs(nid):
        state = color.get(nid, 0)
        if state == 1:
            raise GraphError(
                f"cycle detected involving node {nid!r}",
                code="cyclic_dependencies",
            )
        if state == 2:
            return ancestors[nid]
        color[nid] = 1
        deps = by_id[nid].get("hard_deps")
        if deps is None:
            deps = []
        if not isinstance(deps, list):
            raise GraphError(
                f"hard_deps on node {nid!r} must be a list",
                code="invalid_dependencies",
            )
        acc = set()
        for dep in deps:
            if not isinstance(dep, str) or dep not in by_id:
                raise GraphError(
                    f"node {nid!r} references unknown hard_dep {dep!r}",
                    code="unknown_dependency",
                )
            acc.add(dep)
            acc.update(dfs(dep))
        color[nid] = 2
        ancestors[nid] = frozenset(acc)
        return ancestors[nid]

    for nid in by_id:
        if color.get(nid, 0) == 0:
            dfs(nid)
    return ancestors


def validate_graph(nodes, *, require_reviews=False, approved_plans=None, now=None, unowned=(),
                   check_owned_files=True, check_overlaps=True, enforce_high_risk_topology=False):
    """Deterministically validate Plan §3.2 task-graph rules 1-8."""
    if not isinstance(nodes, (list, tuple)):
        raise GraphError("nodes must be a list", code="invalid_graph")
    if len(nodes) == 0:
        raise GraphError("task graph must not be empty", code="empty_graph")

    by_id = {}
    for n in nodes:
        if not isinstance(n, dict):
            raise GraphError("each node must be a dict", code="invalid_node")
        nid = n.get("id")
        if not isinstance(nid, str) or not nid.strip():
            raise GraphError("node missing valid string id", code="invalid_node_id")
        stripped_id = nid.strip()
        if stripped_id in by_id:
            raise GraphError(f"duplicate node id {nid!r}", code="duplicate_node_id")
        if nid != stripped_id:
            raise GraphError(
                f"node id {nid!r} must not have leading or trailing whitespace",
                code="invalid_node_id",
            )
        by_id[nid] = n

    # Check cycle detection & transitive hard_deps first.
    ancestors = _compute_ancestors(by_id)

    norm_files = {}
    shared_res = {}

    for nid, n in by_id.items():
        typ = n.get("type")
        if not isinstance(typ, str) or typ not in NODE_TYPES:
            raise GraphError(
                f"node {nid!r} has invalid type {typ!r}",
                code="invalid_node_type",
            )

        risk = n.get("risk", "normal")
        if risk is not None and risk not in RISK_LEVELS:
            raise GraphError(
                f"node {nid!r} has invalid risk {risk!r}",
                code="invalid_risk",
            )

        # None-safe data check (Rule 8 + P2)
        data = n.get("data")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise GraphError(f"node {nid!r} data must be a dict", code="invalid_data")
        no_model_read = data.get("no_model_read")
        if no_model_read:
            raise GraphError(
                "file_isolation_unavailable",
                code="file_isolation_unavailable",
            )

        # Owned files & Rule 4 (read-only nodes must have empty owned_files)
        raw_files = n.get("owned_files")
        if raw_files is None:
            raw_files = []
        if not isinstance(raw_files, list):
            raise GraphError(
                f"node {nid!r} owned_files must be a list",
                code="invalid_owned_file",
            )
        if typ in READONLY_NODE_TYPES and raw_files:
            raise GraphError(
                f"readonly node {nid!r} ({typ}) must have empty owned_files",
                code="readonly_owns_files",
            )
        norm_files[nid] = [normalize_path(p) for p in raw_files]
        shared_res[nid] = extract_shared_resources(n)

        # Stack depth (Plan §3.1: <= 1)
        stack_depth = n.get("stack_depth", 0)
        if stack_depth is None:
            stack_depth = 0
        if not _is_strict_int(stack_depth) or stack_depth < 0 or stack_depth > 1:
            raise GraphError(
                f"node {nid!r} stack_depth must be 0 or 1",
                code="stack_depth_exceeded",
            )

        # Rule 5 + P2: None-safe size & budget_lines == 0 handled explicitly
        size = n.get("size")
        if size is None:
            size = {}
        if not isinstance(size, dict):
            raise GraphError(f"node {nid!r} size must be a dict", code="invalid_size")
        _validate_implement_size_reuses(n, size)
        budget_lines = size.get("budget_lines")
        if budget_lines is not None:
            if not _is_finite_number(budget_lines) or budget_lines < 0:
                raise GraphError(
                    f"node {nid!r} has invalid budget_lines",
                    code="invalid_budget_lines",
                )
            estimate_lines = size.get("estimate_lines")
            if estimate_lines is None:
                estimate_lines = 0
            if not _is_finite_number(estimate_lines) or estimate_lines < 0:
                raise GraphError(
                    f"node {nid!r} has invalid estimate_lines",
                    code="invalid_size",
                )
            if estimate_lines > 2 * budget_lines:
                raise GraphError(
                    f"node {nid!r} estimate_lines {estimate_lines} exceeds 2x budget_lines {budget_lines}",
                    code="oversized_node",
                )
        _validate_repo_for_owned_files(n, norm_files.get(nid, raw_files))

        _validate_non_normal_data_placement(n)

        # Rule 2 & Rule 6 for implement nodes
        if typ == "implement":
            _validate_rule2_host_accept_split(n, data)
            _validate_implement_provenance(n, approved_plans=approved_plans, now=now)

        # Rule 3 / P0-5: never trust draft-supplied exclude_family on review nodes
        if typ == "review":
            if "exclude_family" in n or "excluded_families" in n:
                raise GraphError(
                    f"review node {nid!r} must not supply draft exclude_family",
                    code="draft_exclude_family_forbidden",
                )

    # Rule 3 / §8.1 review topology validation
    _validate_review_topology(nodes, by_id, ancestors, require_reviews=require_reviews,
                              enforce_high_risk_topology=enforce_high_risk_topology)

    # Rule 1 / P0-6: pairwise file overlap & shared resource conflict without transitive hard edge
    if check_overlaps:
        node_ids = list(by_id.keys())
        for i, aid in enumerate(node_ids):
            for bid in node_ids[i + 1 :]:
                ordered = (aid in ancestors[bid]) or (bid in ancestors[aid])
                if ordered:
                    continue
                for pa in (norm_files[aid] if check_owned_files and aid not in unowned and bid not in unowned else ()):
                    for pb in norm_files[bid]:
                        if paths_overlap(pa, pb):
                            raise GraphError(
                                f"nodes {aid!r} and {bid!r} have overlapping owned_files ({pa!r}, {pb!r}) without hard_deps ordering",
                                code="overlapping_owned_files",
                            )
                shared_conflict = shared_res[aid] & shared_res[bid]
                if not shared_conflict:
                    for ka, na in shared_res[aid]:
                        if ka not in _PATH_NORMALIZED_RESOURCE_KINDS:
                            continue
                        for kb, nb in shared_res[bid]:
                            if kb == ka and paths_overlap(na, nb):
                                shared_conflict = {(ka, na), (kb, nb)}
                                break
                        if shared_conflict:
                            break
                if shared_conflict:
                    raise GraphError(
                        f"nodes {aid!r} and {bid!r} conflict on shared_resources {sorted(shared_conflict)!r} without hard_deps ordering",
                        code="overlapping_shared_resources",
                    )

    return True


def fill_priority(node):
    """Plan §5.1 fill order: 0=(review, overflow_ci) -> 1=(diagnose/conflict/prep/non-impl) -> 2=implement."""
    typ = node.get("type")
    if typ == "review" or bool(node.get("overflow_ci")) or node.get("role") == "overflow_ci":
        return 0
    if typ in ("diagnose", "host_accept", "merge", "replay"):
        return 1
    if (
        node.get("role") in ("conflict", "prep")
        or bool(node.get("conflict_resolution"))
        or bool(node.get("prep"))
    ):
        return 1
    if typ == "implement" and (node.get("stack_depth") or 0) >= 1:
        return 1
    return 2


class Scheduler:
    """Durable, ledger-backed batch scheduler with atomic claims, leases, and fencing."""

    def __init__(
        self,
        nodes,
        ledger,
        *,
        gateway_groups=None,
        candidate_families=None,
        review_drafts=0,
        active_stack_layers=0,
        auto_generate_reviews=False,
        approved_plans=None,
        enforce_high_risk_topology=False,
        writer_bindings=None,
        check_overlaps=True,
    ):
        if not isinstance(ledger, Ledger):
            raise TypeError("ledger must be a Ledger instance")
        if auto_generate_reviews:
            nodes = generate_review_nodes(nodes)
        self.ledger = ledger
        validate_graph(nodes, approved_plans=approved_plans, check_owned_files=False,
                       check_overlaps=check_overlaps,
                       enforce_high_risk_topology=enforce_high_risk_topology)
        self.nodes = {n["id"]: dict(n) for n in nodes}
        self._node_order = [n["id"] for n in nodes]
        self._ancestors = _compute_ancestors(self.nodes)
        self.review_upstreams = review_upstream_map(self.nodes, self._ancestors, writer_bindings)
        self.gateway_groups = dict(gateway_groups or {})
        self.candidate_families = (
            None if candidate_families is None else frozenset(candidate_families)
        )
        self.review_drafts = int(review_drafts)
        self.active_stack_layers = int(active_stack_layers)
        self._approved_plans = (
            None if approved_plans is None else dict(approved_plans)
        )
        self.shelved_mainline_nodes = frozenset(
            nid for nid, n in self.nodes.items() if not has_valid_mainline(n)
        )
        if check_overlaps:
            validate_graph(nodes, approved_plans=approved_plans, unowned=self._unowned(self._replay_locked()))

    @staticmethod
    def _unowned(snapshot):
        return {nid for nid, state in snapshot["states"].items() if state["status"] in ("failed", "needs_human", "released")}

    def _ownership_conflict(self, node_id, owners):
        return any(
            other != node_id and other not in self._ancestors[node_id] and node_id not in self._ancestors[other]
            and any(paths_overlap(first, second) for first in self.nodes[node_id].get("owned_files") or ()
                    for second in self.nodes[other].get("owned_files") or ())
            for other in owners
        )

    def _event_matches_node(self, event, nid):
        if event.get("node") != nid:
            return False
        node_graph = self.nodes[nid].get("graph")
        ev_graph = event.get("graph")
        if node_graph and ev_graph:
            return node_graph == ev_graph
        return True

    def _replay_state_locked(self, *, verify_writer_models=False):
        """Replay durable scheduler state and model-lineage errors (caller must hold ledger lock)."""
        events = self.ledger.read_events()
        max_fence = 0
        states = {
            nid: {
                "node": nid,
                "attempts": 0,
                "attempt": 0,
                "fence": 0,
                "lease_until": None,
                "heartbeat": None,
                "active": False,
                "done": False,
                "unknown_submitted": False,
                "needs_you_reported": False,
                "status": "idle",
            }
            for nid in self.nodes
        }
        actual_families = {}
        actual_errors = {}
        active_submits = {nid: None for nid in self.nodes}
        active_submit_models = {}
        completed_receipts = {nid: None for nid in self.nodes}
        needs_you = []
        needs_you_seen = set()
        test_red_counts = {}
        infra_red_counts = {}
        failure_samples = {}
        shelved_features = {}

        for ev in events:
            if "fence" in ev and _is_strict_int(ev["fence"]):
                if ev["fence"] > max_fence:
                    max_fence = ev["fence"]

            etype = ev.get("type")
            nid = ev.get("node")

            if etype == "reject" and ev.get("feature") and ev.get("reason") in VALID_RED_CLASSES:
                feat = ev["feature"]
                if ev["reason"] == "test_red":
                    test_red_counts[feat] = test_red_counts.get(feat, 0) + 1
                    if ev.get("sample_ref"):
                        failure_samples[feat] = ev["sample_ref"]
                    if test_red_counts[feat] >= 3 or ev.get("status") == "shelved":
                        shelved_features[feat] = {
                            "rounds": test_red_counts[feat],
                            "sample_ref": failure_samples.get(feat),
                        }
                else:
                    infra_red_counts[feat] = infra_red_counts.get(feat, 0) + 1

            if nid not in states or not self._event_matches_node(ev, nid):
                continue
            st = states[nid]

            if etype == "reject":
                if not st["unknown_submitted"] and st["fence"] >= 1 and ev.get("fence") == st["fence"]:
                    st["done"] = False
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = "rejected"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    completed_receipts[nid] = None
                    actual_families.pop(nid, None)
                    actual_errors.pop(nid, None)
                continue

            if etype == "claim":
                if ev.get("state") == "write_ahead" or ev.get("status") == "write_ahead":
                    continue
                fence = ev.get("fence", 0)
                attempt = ev.get("attempt", 1)
                lease_until = ev.get("lease_until")
                ts = ev.get("timestamp")
                if ev.get("status") == "heartbeat":
                    if (
                        st["active"]
                        and not st["done"]
                        and not st["unknown_submitted"]
                        and fence == st["fence"]
                    ):
                        if lease_until is not None:
                            new_lu = float(lease_until)
                            st["lease_until"] = (
                                new_lu
                                if st["lease_until"] is None
                                else max(st["lease_until"], new_lu)
                            )
                        if ts is not None:
                            st["heartbeat"] = float(ts)
                else:
                    if st["unknown_submitted"] or st["done"]:
                        continue
                    st["attempts"] = max(st["attempts"], int(attempt))
                    st["attempt"] = int(attempt)
                    st["fence"] = int(fence)
                    st["lease_until"] = None if lease_until is None else float(lease_until)
                    st["heartbeat"] = None if ts is None else float(ts)
                    st["active"] = True
                    st["done"] = False
                    st["status"] = "claimed"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    completed_receipts[nid] = None
                    actual_errors.pop(nid, None)

            elif etype == "submit":
                if (
                    st["active"]
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                    and _is_strict_int(ev.get("attempt"))
                    and ev["attempt"] == st["attempt"]
                    and ev.get("status") == "submitted"
                    and ev.get("state") in (None, "submitted")
                ):
                    active_submits[nid] = {
                        "attempt": ev["attempt"],
                        "fence": ev["fence"],
                        "sample_ref": ev.get("sample_ref"),
                        "placement": ev.get("placement"),
                        "node_type": ev.get("node_type"),
                        "family": ev.get("family"),
                    }
                    if verify_writer_models and "model" in ev:
                        active_submit_models[nid] = ev["model"]
                    else:
                        active_submit_models.pop(nid, None)

            elif etype == "release":
                if ev.get("status") == "ownership_released":
                    continue
                if (ev.get("status") == "released" and not st["unknown_submitted"] and not st["done"]
                    and ev.get("fence", 0) == st["fence"]):
                    st.update(active=False, lease_until=None, status="released")
                    active_submits[nid] = None
                elif (
                    st["active"]
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                ):
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = "idle"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)

            elif etype == "unknown_submitted":
                if not st["done"] and ev.get("fence") == st["fence"]:
                    st["active"] = True
                    st["unknown_submitted"] = True
                    st["needs_you_reported"] = True
                    st["status"] = "unknown_submitted"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    report_key = (nid, st["attempt"], st["fence"])
                    if report_key not in needs_you_seen:
                        needs_you_seen.add(report_key)
                        needs_you.append(
                            {
                                "node": nid,
                                "attempt": st["attempt"],
                                "fence": st["fence"],
                                "timestamp": ev.get("timestamp"),
                                "reason": ev.get("reason", "lease_expired_unknown"),
                            }
                        )

            elif etype == "receipt":
                if not (
                    st["active"]
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                ):
                    continue
                sub = active_submits.get(nid)
                verdict = classify_bound_receipt(ev, sub)
                if verdict == "done":
                    has_submit_model = nid in active_submit_models
                    sub_model = active_submit_models.pop(nid, None)
                    st["done"] = True
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = "done"
                    active_submits[nid] = None
                    completed_receipts[nid] = dict(ev)
                    raw_sub_fam = sub.get("family") if sub is not None else None
                    if verify_writer_models and has_submit_model:
                        resolved_fam, fam_err = _resolve_claimed_and_model(raw_sub_fam, sub_model)
                        if fam_err is not None:
                            actual_families.pop(nid, None)
                            actual_errors[nid] = fam_err
                        elif resolved_fam is not None:
                            actual_families[nid] = resolved_fam
                            actual_errors.pop(nid, None)
                    else:
                        sub_fam = _normalize_family(raw_sub_fam)
                        if sub_fam is not None:
                            actual_families[nid] = sub_fam
                elif verdict in ("failed", "needs_human"):
                    st["done"] = False
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = verdict
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    completed_receipts[nid] = None

        for nid in self._node_order:
            st = states[nid]
            if not st["active"]:
                continue
            unmet = [
                dep
                for dep in (self.nodes[nid].get("hard_deps") or [])
                if not states[dep]["done"]
            ]
            if unmet:
                raise GraphError(
                    f"active ledger claim for node {nid!r} has unmet hard_deps {unmet!r}",
                    code="unmet_dependency_claim",
                )

        snap = {
            "max_fence": max_fence,
            "states": states,
            "actual_families": actual_families,
            "active_submits": active_submits,
            "completed_receipts": completed_receipts,
            "needs_you": needs_you,
            "test_red_counts": test_red_counts,
            "infra_red_counts": infra_red_counts,
            "failure_samples": failure_samples,
            "shelved_features": shelved_features,
        }
        if verify_writer_models:
            snap["lineage"] = replay_lineage(events, self.review_upstreams)
        return snap, actual_errors

    def _replay_locked(self):
        """Replay durable scheduler state from the ledger (caller must hold ledger lock)."""
        return self._replay_state_locked()[0]

    def _active_stacked_layers(self, states):
        active_from_claims = sum(
            1
            for nid, st in states.items()
            if st["active"]
            and not st["done"]
            and (self.nodes[nid].get("stack_depth") or 0) >= 1
        )
        return active_from_claims + self.active_stack_layers

    def _compute_ready_and_blocked(self, snap, actual_errors=None):
        states = snap["states"]
        shelved_features = snap["shelved_features"]
        backpressure = (
            self.review_drafts > 3 or self._active_stacked_layers(states) >= 1
        )

        ready_nodes = []
        blocked_reviews = {}
        unowned = self._unowned(snap)
        owners = states.keys() - unowned

        for nid in self._node_order:
            node = self.nodes[nid]
            st = states[nid]
            if st["active"] or st["done"] or st["unknown_submitted"]:
                continue
            if st["status"] == "released" or (nid in unowned and self._ownership_conflict(nid, owners)):
                continue
            if nid in self.shelved_mainline_nodes:
                continue
            if _node_feature_key(node) in shelved_features:
                continue
            deps = node.get("hard_deps") or []
            if not all(states[d]["done"] for d in deps):
                continue
            if node["type"] == "implement" and backpressure:
                continue

            out_node = dict(node)
            if node["type"] == "review":
                excl = self._review_exclusion(node, snap, actual_errors)
                if excl["blocked"]:
                    blocked_reviews[nid] = excl["reason"]
                    continue
                out_node["exclude_families"] = sorted(excl["excluded"])
                out_node["eligible_families"] = sorted(excl["eligible"])

            ready_nodes.append(out_node)

        ready_nodes.sort(key=lambda n: fill_priority(n))
        return ready_nodes, blocked_reviews

    @property
    def claims(self):
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            return {
                nid: dict(st)
                for nid, st in snap["states"].items()
                if st["active"] or st["done"] or st["unknown_submitted"]
            }

    @property
    def needs_you_reports(self):
        with self.ledger.exclusive_lock():
            return list(self._replay_locked()["needs_you"])

    @property
    def shelved_features(self):
        with self.ledger.exclusive_lock():
            return {
                k: dict(v) for k, v in self._replay_locked()["shelved_features"].items()
            }

    def ready(self, *, now=None):
        """Return all currently ready nodes ordered by Plan §5.1 fill priority."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            ready_nodes, _ = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            target = os.environ.get("WORKRO_NEXT_NODE")
            return [node for node in ready_nodes if node["id"] == target] if target else ready_nodes

    def blocked_reviews(self, *, now=None):
        """Return {node_id: reason} for dependency-ready reviews blocked by exclusion rules."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            _, blocked = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            return blocked

    def review_exclusion(self, node_id, *, now=None):
        """Verify writer lineage for routing even when the review is already claimed."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            node = self.nodes[node_id]
            return self._review_exclusion(node, snap, actual_errors)

    def _review_exclusion(self, node, snap, actual_errors):
        return resolve_review_exclusion(
            node, self.nodes, gateway_groups=self.gateway_groups,
            candidate_families=self.candidate_families, actual_families=snap["actual_families"],
            ancestors=self._ancestors, actual_errors=actual_errors,
            upstreams=self.review_upstreams, lineage=snap["lineage"],
        )

    def _build_claim_event(self, nid, attempt, fence, ts, lease_until):
        node = self.nodes[nid]
        ev = {
            "type": "claim",
            "node": nid,
            "node_type": node["type"],
            "attempt": attempt,
            "fence": fence,
            "timestamp": ts,
            "lease_until": lease_until,
            "status": "claimed",
        }
        if node.get("graph"):
            ev["graph"] = node["graph"]
        if node.get("repo"):
            ev["repo"] = node["repo"]
        if node.get("risk") in RISK_LEVELS:
            ev["risk"] = node["risk"]
        return ev

    def claim(self, node_id, lease_seconds=600, *, now=None):
        """Atomically claim a single ready node and persist its claim event."""
        if not _is_finite_number(lease_seconds) or lease_seconds <= 0:
            raise GraphError("lease_seconds must be > 0", code="invalid_lease")
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            if node_id not in self.nodes:
                raise GraphError(f"unknown node {node_id!r}", code="unknown_node")
            if node_id in self.shelved_mainline_nodes:
                raise GraphError(
                    f"node {node_id!r} shelved: missing valid mainline",
                    code="node_shelved_no_mainline",
                )
            feat = _node_feature_key(self.nodes[node_id])
            if feat in snap["shelved_features"]:
                raise GraphError(
                    f"feature {feat!r} shelved after 3 test_red rounds",
                    code="feature_shelved",
                )
            ready_nodes, blocked = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            if node_id in blocked:
                raise GraphError(blocked[node_id], code=blocked[node_id])
            ready_ids = {n["id"] for n in ready_nodes}
            if node_id not in ready_ids:
                raise GraphError(f"node {node_id!r} not ready", code="node_not_ready")
            if self.nodes[node_id]["type"] == "implement":
                _validate_implement_provenance(
                    self.nodes[node_id],
                    approved_plans=self._approved_plans,
                    now=ts,
                )

            st = snap["states"][node_id]
            new_fence = snap["max_fence"] + 1
            new_attempt = st["attempts"] + 1
            lease_until = ts + float(lease_seconds)
            ev = self._build_claim_event(node_id, new_attempt, new_fence, ts, lease_until)
            self.ledger.append(ev)
            return {
                "node": node_id,
                "attempt": new_attempt,
                "fence": new_fence,
                "lease_until": lease_until,
                "heartbeat": ts,
                "done": False,
                "unknown_submitted": False,
            }

    def claim_batch(self, lease_seconds=600, *, now=None):
        """Atomically claim all ready nodes in one locked batch transaction."""
        if not _is_finite_number(lease_seconds) or lease_seconds <= 0:
            raise GraphError("lease_seconds must be > 0", code="invalid_lease")
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            ready_nodes, _ = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            if not ready_nodes:
                return []

            running_stacked = self._active_stacked_layers(snap["states"])
            fence = snap["max_fence"]
            events = []
            claims = []
            owners = snap["states"].keys() - self._unowned(snap)
            for n in ready_nodes:
                nid = n["id"]
                if self._ownership_conflict(nid, owners):
                    continue
                if n["type"] == "implement":
                    if self.review_drafts > 3 or running_stacked >= 1:
                        continue
                    if (n.get("stack_depth") or 0) >= 1:
                        running_stacked += 1

                fence += 1
                owners.add(nid)
                attempt = snap["states"][nid]["attempts"] + 1
                lease_until = ts + float(lease_seconds)
                events.append(
                    self._build_claim_event(nid, attempt, fence, ts, lease_until)
                )
                claims.append(
                    {
                        "node": nid,
                        "attempt": attempt,
                        "fence": fence,
                        "lease_until": lease_until,
                        "heartbeat": ts,
                        "done": False,
                        "unknown_submitted": False,
                    }
                )
            if events:
                self.ledger.append_many(events)
            return claims

    def heartbeat(self, node_id, lease_seconds=600, *, now=None, fence=None):
        """Extend an active claim's lease_until and persist to the ledger."""
        if not _is_finite_number(lease_seconds) or lease_seconds <= 0:
            raise GraphError("lease_seconds must be > 0", code="invalid_lease")
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None or not st["active"] or st["done"] or st["unknown_submitted"]:
                return False
            if fence is not None and fence != st["fence"]:
                return False
            proposed = ts + float(lease_seconds)
            new_lease_until = (
                proposed if st["lease_until"] is None else max(st["lease_until"], proposed)
            )
            ev = {
                "type": "claim",
                "node": node_id,
                "node_type": self.nodes[node_id]["type"],
                "attempt": st["attempt"],
                "fence": st["fence"],
                "timestamp": ts,
                "lease_until": new_lease_until,
                "status": "heartbeat",
            }
            if self.nodes[node_id].get("graph"):
                ev["graph"] = self.nodes[node_id]["graph"]
            self.ledger.append(ev)
            return True

    def expire(self, node_id, remote_state, *, now=None):
        """Handle lease expiration based on authoritative remote worker state."""
        if remote_state not in ("running", "stopped", "unknown"):
            raise GraphError(
                f"invalid remote_state {remote_state!r}",
                code="invalid_remote_state",
            )
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None:
                raise GraphError(f"unknown node {node_id!r}", code="unknown_node")
            if st["done"]:
                return "done"
            if st["unknown_submitted"]:
                return "unknown_submitted"
            if not st["active"]:
                return "not_claimed"
            if st["lease_until"] is None or ts < st["lease_until"]:
                return "not_expired"

            if remote_state == "running":
                return "running"

            node = self.nodes[node_id]
            if remote_state == "stopped":
                ev = {
                    "type": "release",
                    "node": node_id,
                    "node_type": node["type"],
                    "attempt": st["attempt"],
                    "fence": st["fence"],
                    "timestamp": ts,
                    "reason": "lease_expired_stopped",
                }
                if node.get("graph"):
                    ev["graph"] = node["graph"]
                self.ledger.append(ev)
                return "released"

            # remote_state == "unknown": mark unknown_submitted, one Needs-you report, keep slot forever.
            ev = {
                "type": "unknown_submitted",
                "node": node_id,
                "node_type": node["type"],
                "attempt": st["attempt"],
                "fence": st["fence"],
                "timestamp": ts,
                "reason": "lease_expired_unknown",
                "status": "needs_you",
            }
            if node.get("graph"):
                ev["graph"] = node["graph"]
            self.ledger.append(ev)
            return "unknown_submitted"

    def accept_receipt(self, node_id, fence):
        """Return True iff fence matches an active, non-done, non-unknown_submitted claim."""
        if not _is_strict_int(fence):
            return False
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None or not st["active"] or st["done"] or st["unknown_submitted"]:
                return False
            return fence == st["fence"]

    def complete(self, node_id, fence, *, actual=None, exit_code=0, now=None):
        """Confirm completion for a fence only when a real bound submit and success receipt exist."""
        del actual, exit_code, now
        if not _is_strict_int(fence):
            raise GraphError("fence must be an integer", code="stale_fence")
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None:
                raise GraphError(f"unknown node {node_id!r}", code="unknown_node")
            if st["unknown_submitted"]:
                raise GraphError(
                    f"node {node_id!r} is locked in unknown_submitted state",
                    code="unknown_submitted_locked",
                )
            if not st["active"] and not st["done"]:
                raise GraphError(
                    f"node {node_id!r} is not actively claimed",
                    code="node_not_claimed",
                )
            if fence != st["fence"]:
                raise GraphError(
                    f"stale fence {fence} for node {node_id!r} (current {st['fence']})",
                    code="stale_fence",
                )
            existing_receipt = snap["completed_receipts"].get(node_id)
            if st["done"] and existing_receipt is not None and existing_receipt.get("fence") == fence:
                return existing_receipt
            if snap["active_submits"].get(node_id) is None:
                raise GraphError(
                    f"node {node_id!r} requires a real bound submit before completion",
                    code="missing_submit",
                )
            raise GraphError(
                f"node {node_id!r} requires a real bound success receipt before completion",
                code="missing_receipt",
            )

    def record_red(self, feature, classification, *, sample_ref=None, now=None):
        """Record a classified CI failure; shelves feature key at 3 test_red rounds."""
        if not isinstance(feature, str) or not feature.strip():
            raise GraphError("feature key must be a non-empty string", code="invalid_feature")
        if classification not in VALID_RED_CLASSES:
            raise GraphError(
                f"invalid red classification: {classification!r}",
                code="invalid_red_class",
            )
        ts = _resolve_now(now)
        feat = feature.strip()

        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            already_shelved = feat in snap["shelved_features"]
            ev = {
                "type": "reject",
                "feature": feat,
                "reason": classification,
                "timestamp": ts,
            }
            if sample_ref is not None:
                if not isinstance(sample_ref, str) or not sample_ref.strip():
                    raise GraphError(
                        "sample_ref must be a non-empty string",
                        code="invalid_sample_ref",
                    )
                ev["sample_ref"] = sample_ref.strip()

            if classification == "infra_red":
                ev["status"] = "shelved" if already_shelved else "infra_retry"
                self.ledger.append(ev)
                return already_shelved

            new_rounds = snap["test_red_counts"].get(feat, 0) + 1
            shelved = new_rounds >= 3
            ev["attempt"] = new_rounds
            ev["status"] = "shelved" if shelved else "rework"
            self.ledger.append(ev)
            return shelved

    def record_failure(self, feature, summary, *, sample_ref=None, now=None):
        """Classify a CI job summary via redclass and record it against feature."""
        classification = classify_failure(summary)
        return self.record_red(
            feature, classification, sample_ref=sample_ref, now=now
        )
