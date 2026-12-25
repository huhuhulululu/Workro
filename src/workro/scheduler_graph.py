"""Pure task-graph checks: paths, provenance, review exclusion, and validation."""

from functools import lru_cache
from itertools import combinations
import json
import re
import time

from workro.ledger import (
    _GIT_SHA_RE,
    _NODE_TYPES as NODE_TYPES,
    _RISK_LEVELS as RISK_LEVELS,
    _is_finite_number,
    _is_strict_int,
)
from workro.model_lineage import infer_family_from_model
READONLY_NODE_TYPES = NODE_TYPES - {"implement"}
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
_ATTEMPT_RELEASE_STATUSES = ("attempt_failed", "operator_override")
FORBIDDEN_OWNED_FILES = frozenset({".gitattributes", ".gitmodules", ".lfsconfig"})
CONFIRMED_WORKER_RELEASE_STATUSES = frozenset({"released", "stopped_and_released", "operator_override"})
BLIND_REVIEW_ROLES = {None, "blind_primary", "blind_secondary"}
HIGH_RISK_REVIEW_ROLES = ("blind_primary", "blind_secondary", "security")
_REVIEW_ROLE_ROWS = {
    "small": (("accept", "blind_accept", (("zero_token_smoke", True),)),),
    "normal": (("blind", "blind_cross_family", ()),),
    "high": (
        ("blind-1", "blind_primary", (("requires_owner_confirm", True),)),
        ("blind-2", "blind_secondary", (("requires_owner_confirm", True),)),
        ("security", "security", (("requires_owner_confirm", True),)),
    ),
}
_VERIFIED_WRITER_SOURCES = {"gateway_usage", "ledger", "audit"}

class GraphError(ValueError):
    """Raised on task-graph rule violations or illegal scheduler transitions."""
    def __init__(self, message, code=None):
        self.code = code or message
        full = message if (not code or code in message) else f"{code}: {message}"
        super().__init__(full)
def _graph_fail(message, code):
    raise GraphError(message, code=code)
def _require(ok, message, code):
    if not ok:
        _graph_fail(message() if callable(message) else message, code)
def _collection(value, nid, label, code, kind):
    if value is None:
        value = kind()
    _require(isinstance(value, kind), f"node {nid!r} {label} must be a {kind.__name__}", code)
    return value
def _resolve_now(now):
    if now is None:
        return time.time()
    _require(_is_finite_number(now) and now >= 0, "invalid timestamp", "invalid_timestamp")
    return float(now)
def _stage_list(node, *, strict):
    stages = node.get("stages")
    if stages is None:
        stages = []
    if isinstance(stages, list):
        return stages
    if strict:
        _graph_fail("stages must be a list", "invalid_stages")
    return []
def _class_end(text, start, *, slash_ends=False):
    n = len(text)
    j = start + 1
    if j < n and text[j] in "!^":
        j += 1
    if j < n and text[j] == "]":
        j += 1
    stops = "]/" if slash_ends else "]"
    while j < n and text[j] not in stops:
        j += 1
    if j < n and text[j] == "]":
        return j
    return None

def normalize_path(path):
    """Normalize a repo-relative POSIX path or glob. Directories end in '/**'; root is '**'."""
    _require(isinstance(path, str) and path.strip(), "owned_files entry must be a non-empty string", "invalid_owned_file")
    cleaned = path.strip().replace("\\", "/")
    _require(not cleaned.startswith("/"), f"owned_files path must be repo-relative: {path!r}", "invalid_owned_file")
    is_dir = cleaned.endswith("/")
    cleaned = re.sub(r"/+", "/", cleaned).rstrip("/")
    stack = []
    for seg in cleaned.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            _require(stack, f"owned_files path escapes repository root: {path!r}", "invalid_owned_file")
            _require("**" not in stack, f"owned_files path has parent traversal after '**': {path!r}", "invalid_owned_file")
            stack.pop()
        else:
            stack.append(seg)
    if not stack:
        return "**"
    norm = "/".join(stack)
    if is_dir and norm != "**" and not norm.endswith("/**"):
        norm = f"{norm}/**"
    return norm
def _normalize_overlap_path(path):
    norm = normalize_path(path)
    out, i, n = [], 0, len(norm)
    while i < n:
        if norm[i] == "[":
            end = _class_end(norm, i, slash_ends=True)
            if end is not None:
                out.append(norm[i:end + 1])
                i = end + 1
                continue
        out.append(norm[i].lower())
        i += 1
    return "".join(out)

def validate_owned_entry(raw_entry, *, strict_canonical=False):
    """Validate one owned_files entry and return its normalized POSIX path."""
    _require(
        isinstance(raw_entry, str) and bool(raw_entry) and raw_entry == raw_entry.strip(),
        "owned_files entry must be a canonical non-empty string", "invalid_owned_files",
    )
    _require(
        not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_entry),
        "owned_files entry contains control chars", "invalid_owned_files",
    )
    _require(
        "\\" not in raw_entry and not raw_entry.startswith("/"),
        f"owned_files entry must be repo-relative POSIX path: {raw_entry!r}", "invalid_owned_files",
    )
    if strict_canonical and (raw_entry.startswith("~") or "//" in raw_entry or raw_entry.endswith("/")):
        _graph_fail(f"owned_files entry is not canonical: {raw_entry!r}", "invalid_owned_files")
    parts = (raw_entry if strict_canonical else raw_entry.rstrip("/")).split("/")
    for part in parts:
        if part == ".." or (strict_canonical and part in ("", ".")):
            _graph_fail(f"owned_files contains forbidden segment {part!r}", "invalid_owned_files")
        if part.lower() == ".git":
            _graph_fail("owned_files contains forbidden .git path", "forbidden_git_path")
        if strict_canonical and part.lower() in FORBIDDEN_OWNED_FILES:
            _graph_fail(f"owned_files contains forbidden segment {part!r}", "invalid_owned_files")
    norm = normalize_path(raw_entry)
    return raw_entry if strict_canonical else norm

def is_needs_human_receipt(event):
    return event.get("type") == "receipt" and (
        event.get("status") == "needs_human"
        or (event.get("status") == "backpressure" and event.get("state") == "retryable_failed"
            and event.get("exit_code") == 20
            and (event.get("reason") or "").split(":", 1)[0] == "needs_human")
    )
def _event_matches(ev, kind, statuses, **bound):
    if ev.get("type") != kind or ev.get("status") not in statuses:
        return False
    sample = bound.get("sample")
    if sample is not None and ev.get("sample_ref") != sample:
        return False
    attempt, fence, loose_fence = bound.get("attempt"), bound.get("fence"), bound.get("loose_fence", False)
    if bound.get("check_attempt") and attempt is not None and ev.get("attempt") != attempt:
        return False
    if loose_fence:
        return fence is None or ev.get("fence") in (None, fence)
    return fence is None or ev.get("fence") == fence

def _has_confirmed_worker_release(event, submit, following_events):
    """True when receipt event is bound to submit and a confirmed worker_release matches the same attempt."""
    if not isinstance(event, dict) or not isinstance(submit, dict) or event.get("type") != "receipt":
        return False
    sub_did = submit.get("sample_ref")
    if not (isinstance(sub_did, str) and sub_did.strip() and event.get("sample_ref") == sub_did):
        return False
    sub_att, sub_fence = submit.get("attempt"), submit.get("fence")
    if sub_att is not None and event.get("attempt") != sub_att:
        return False
    if sub_fence is not None and event.get("fence") != sub_fence:
        return False
    return any(_event_matches(
        ev, "worker_release", CONFIRMED_WORKER_RELEASE_STATUSES,
        sample=sub_did, attempt=sub_att, fence=sub_fence, check_attempt=True,
    ) for ev in following_events)

def is_confirmed_released_failed_writer(event, submit, following_events):
    """True when a non-local failed writer receipt is paired with confirmed worker_release and attempt_failed release."""
    if not _has_confirmed_worker_release(event, submit, following_events):
        return False
    if event.get("status") != "failed" or event.get("state") == "writer_unconfirmed":
        return False
    return any(_event_matches(
        ev, "release", _ATTEMPT_RELEASE_STATUSES, fence=submit.get("fence"), loose_fence=True,
    ) for ev in following_events)

def _is_local_lane_submit(submit):
    """True when submit ran on a local lane. Local submits store the lane name in placement and have no lane field."""
    # Imported here because these modules import scheduler, which exports this module.
    from workro import dispatch, exec_local_report, exec_local_validate

    # A remote placement can reuse a built-in local lane name. Its submit
    # records the actual lane separately even when placement_of returns local.
    placement = submit.get("placement")
    return ("lane" not in submit
            and dispatch.placement_of({}, submit) == "local"
            and placement not in exec_local_report._KNOWN_REMOTE_PLACEMENTS
            and placement not in exec_local_validate._VM_PLACEMENTS)

def is_unconfirmed_writer_receipt(event, submit, *, following_events=()):
    """True when a writer receipt does not prove that the writer stopped."""
    if following_events and is_confirmed_released_failed_writer(event, submit, following_events):
        return False
    unconfirmed = event.get("state") == "writer_unconfirmed"
    failed_writer = (
        submit.get("node_type") == "implement"
        and submit.get("placement") not in (None, "local", "local_orca_worker")
        and (event.get("status") == "failed" or is_needs_human_receipt(event))
    )
    if not (unconfirmed or failed_writer):
        return False
    # A local lane needs only the matching worker_release; a needs_human receipt is never cleared here.
    return (is_needs_human_receipt(event)
            or not _has_confirmed_worker_release(event, submit, following_events)
            or not _is_local_lane_submit(submit))
def _same_sample(active_submit, ev):
    sub_did, rec_did = active_submit.get("sample_ref"), ev.get("sample_ref")
    if active_submit.get("placement") in ("local_audit", "local_non_repo") and sub_did is None:
        return rec_did is None
    return isinstance(sub_did, str) and bool(sub_did.strip()) and rec_did == sub_did

def classify_bound_receipt(ev, active_submit):
    """Classify a terminal receipt bound to active_submit, or return None."""
    if active_submit is None:
        return None
    if (ev.get("state") == "before_submit_point" or ev.get("status") == "before_submit_point"
            or is_unconfirmed_writer_receipt(ev, active_submit)):
        return None
    if ev.get("status") == "backpressure" and not is_needs_human_receipt(ev):
        return None
    ev_att = ev.get("attempt")
    if not (_is_strict_int(ev_att) and ev_att >= 1 and ev_att == active_submit.get("attempt")):
        return None
    if not _same_sample(active_submit, ev):
        return None
    ec, status_val, state_val = ev.get("exit_code"), ev.get("status"), ev.get("state")
    if _is_strict_int(ec) and ec == 0 and status_val == "completed" and state_val in (None, "completed"):
        return "done"
    if is_needs_human_receipt(ev):
        return "needs_human"
    if status_val == "failed" or state_val == "failed" or (_is_strict_int(ec) and ec != 0):
        return "failed"
    return None
def _tokenize_segment_glob(seg):
    tokens, i, n = [], 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            if not tokens or tokens[-1] != ("star", None):
                tokens.append(("star", None))
            i += 1
            continue
        if ch == "?":
            tokens.append(("any", None))
            i += 1
            continue
        if ch != "[":
            tokens.append(("lit", ch.lower()))
            i += 1
            continue
        end = _class_end(seg, i)
        if end is None:
            tokens.append(("lit", "["))
            i += 1
            continue
        neg = i + 1 < n and seg[i + 1] in "!^"
        body = seg[i + 1 + (1 if neg else 0):end]
        chars, k = set(), 0
        while k < len(body):
            if k + 2 < len(body) and body[k + 1] == "-":
                lo, hi = ord(body[k]), ord(body[k + 2])
                if lo <= hi:
                    chars.update(chr(code).lower() for code in range(lo, hi + 1))
                k += 3
            else:
                chars.add(body[k].lower())
                k += 1
        tokens.append(("class", frozenset(chars), neg))
        i = end + 1
    return tuple(tokens)
def _char_in_class(tok, ch):
    return (ch not in tok[1]) if tok[2] else (ch in tok[1])
def _single_char_intersects(a, b):
    ka, kb = a[0], b[0]
    if ka == "any" or kb == "any":
        return True
    if ka == "lit" and kb == "lit":
        return a[1] == b[1]
    if ka == "lit" and kb == "class":
        return _char_in_class(b, a[1])
    if kb == "lit" and ka == "class":
        return _char_in_class(a, b[1])
    if ka == "class" and kb == "class":
        ca, na, cb, nb = a[1], a[2], b[1], b[2]
        if na and nb:
            return True
        if na:
            return bool(cb - ca)
        if nb:
            return bool(ca - cb)
        return bool(ca & cb)
    return False
def _sequence_patterns_intersect(seq_a, seq_b, is_wild, matches):
    n1, n2, memo = len(seq_a), len(seq_b), {}
    def dp(i, j):
        key = (i, j)
        if key not in memo:
            if i == n1 and j == n2:
                res = True
            elif i < n1 and is_wild(seq_a[i]):
                res = dp(i + 1, j) or (j < n2 and dp(i, j + 1))
            elif j < n2 and is_wild(seq_b[j]):
                res = dp(i, j + 1) or (i < n1 and dp(i + 1, j))
            elif i < n1 and j < n2:
                res = matches(seq_a[i], seq_b[j]) and dp(i + 1, j + 1)
            else:
                res = False
            memo[key] = res
        return memo[key]
    return dp(0, 0)

@lru_cache(maxsize=4096)
def _segment_patterns_intersect(s1, s2):
    return _sequence_patterns_intersect(
        _tokenize_segment_glob(s1),
        _tokenize_segment_glob(s2),
        lambda tok: tok[0] == "star",
        _single_char_intersects,
    )
def _has_glob_meta(segs):
    return any(any(ch in seg for ch in "*?[") for seg in segs)
def _is_literal_prefix_of_pattern(lit_segs, pat_segs):
    if _has_glob_meta(lit_segs) or len(lit_segs) >= len(pat_segs):
        return False
    for seg, pseg in zip(lit_segs, pat_segs):
        if pseg == "**":
            return True
        if not _segment_patterns_intersect(seg, pseg):
            return False
    return True

def paths_overlap(path_a, path_b):
    """Return True if two normalized paths or globs intersect or share a literal dir prefix."""
    segs1 = tuple(_normalize_overlap_path(path_a).split("/"))
    segs2 = tuple(_normalize_overlap_path(path_b).split("/"))
    if _is_literal_prefix_of_pattern(segs1, segs2) or _is_literal_prefix_of_pattern(segs2, segs1):
        return True
    return _sequence_patterns_intersect(segs1, segs2, lambda seg: seg == "**", _segment_patterns_intersect)
def _resource_name(entry):
    for key in ("name", "id", "target"):
        if entry.get(key) is not None:
            return entry[key]
    return None
def _normalize_shared_resource_entry(entry):
    if isinstance(entry, str):
        _require(":" in entry, f"shared_resources string must be 'kind:name': {entry!r}", "invalid_shared_resource")
        raw_kind, raw_name = entry.split(":", 1)
    elif isinstance(entry, dict):
        raw_kind = entry.get("kind") or entry.get("type")
        raw_name = _resource_name(entry)
    else:
        _graph_fail(f"invalid shared_resources entry: {entry!r}", "invalid_shared_resource")
    kind_key = raw_kind.strip().lower() if isinstance(raw_kind, str) else None
    _require(kind_key in _SHARED_RESOURCE_ALIASES, f"unknown shared resource kind: {raw_kind!r}", "invalid_shared_resource")
    kind = _SHARED_RESOURCE_ALIASES[kind_key]
    _require(isinstance(raw_name, str) and raw_name.strip(), f"shared resource {kind!r} missing name", "invalid_shared_resource")
    name = raw_name.strip()
    if kind in _PATH_NORMALIZED_RESOURCE_KINDS:
        name = _normalize_overlap_path(name)
    return (kind, name)
def _shared_entries(raw):
    if isinstance(raw, dict):
        for kind_key, val in raw.items():
            if val is None:
                continue
            items = val if isinstance(val, (list, tuple)) else [val]
            for item in items:
                yield {"kind": kind_key, "name": item}
        return
    if isinstance(raw, (list, tuple)):
        yield from raw
        return
    _graph_fail("shared_resources must be a list or dict", "invalid_shared_resource")

def extract_shared_resources(node):
    """Extract normalized (kind, name) tuples for declared implicit shared resources."""
    raw = node.get("shared_resources")
    if raw is None:
        return frozenset()
    return frozenset(_normalize_shared_resource_entry(entry) for entry in _shared_entries(raw))
def _stripped(value):
    return value.strip() if isinstance(value, str) and value.strip() else None

def has_valid_mainline(node):
    """Return True if a node carries a non-empty string mainline reference."""
    return _stripped(node.get("mainline")) is not None
def _non_normal_text(raw):
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    if normalized in _NON_NORMAL_DATA_LEVELS:
        return normalized
    if normalized != "normal":
        return "local_only"
    return None
def _effective_data_level(node):
    level = node.get("data_level")
    if not isinstance(level, str):
        if level is not None:
            return "local_only"
    else:
        labeled = _non_normal_text(level)
        if labeled:
            return labeled
    data = node.get("data")
    if not isinstance(data, dict):
        data = {}
    labeled = _non_normal_text(data.get("repo_class"))
    if labeled:
        return labeled
    if data.get("task_local_only"):
        return "local_only"
    return "normal"
def _placement_constraint_is_local(constraint):
    normalized = str(constraint or "").strip().lower()
    return not normalized or normalized in _LOCAL_PLACEMENT_CONSTRAINTS or normalized in _MACOS_HOST_CONSTRAINTS
def _validate_non_normal_data_placement(node):
    if _effective_data_level(node) == "normal":
        return
    for stage in _stage_list(node, strict=False):
        if not isinstance(stage, dict):
            continue
        constraint = stage.get("placement_constraint")
        if _placement_constraint_is_local(constraint):
            continue
        _graph_fail(
            f"node {node['id']!r} with non-normal data cannot pin non-local placement {constraint!r}",
            "non_normal_data_on_remote_placement",
        )
def _validate_implement_size_reuses(node, size):
    if node.get("type") != "implement" or not isinstance(size, dict) or not size:
        return
    if "reuses" in size:
        _require(isinstance(size["reuses"], list), lambda: f"implement node {node['id']!r} size.reuses must be a list", "missing_reuses_declaration")
        return
    _graph_fail(f"implement node {node['id']!r} missing mandatory size.reuses", "missing_reuses_declaration")
def _validate_repo_for_owned_files(node, owned_files):
    if not owned_files:
        return
    repo = node.get("repo")
    _require(isinstance(repo, str) and bool(repo.strip()), lambda: f"node {node['id']!r} with owned_files requires non-empty repo", "missing_repo")
def _node_feature_key(node):
    return _stripped(node.get("feature")) or _stripped(node.get("graph")) or node["id"]
def _normalize_sha256(val):
    if not isinstance(val, str) or not _SHA256_RE.match(val.strip()):
        return None
    cleaned = val.strip().lower()
    return cleaned[len("sha256:"):] if cleaned.startswith("sha256:") else cleaned
def _validate_approval_record(record, plan_sha, node, *, now=None):
    approval_id = record.get("approval_id")
    _require(isinstance(approval_id, str) and bool(approval_id.strip()), "approval record missing approval_id", "invalid_approval")
    bound_sha = _normalize_sha256(record.get("plan_sha256") or record.get("object_sha256"))
    _require(bound_sha == plan_sha, "approval digest does not match node plan_sha256", "approval_digest_mismatch")
    node_target, rec_target = node.get("target_version"), record.get("target_version")
    if node_target is not None and rec_target is not None and node_target != rec_target:
        _graph_fail("approval target_version mismatch", "approval_target_mismatch")
    expires_at = record.get("expires_at")
    if expires_at is None:
        return
    _require(_is_finite_number(expires_at), "invalid approval expires_at", "invalid_approval")
    if now is not None and float(now) >= float(expires_at):
        _graph_fail("approval expired", "approval_expired")
def _validate_implement_provenance(node, *, approved_plans=None, now=None):
    source = node.get("source")
    _require(isinstance(source, dict), lambda: f"implement node {node['id']!r} missing source provenance", "missing_plan_provenance")
    plan_sha = _normalize_sha256(source.get("plan_sha256"))
    _require(plan_sha is not None, lambda: f"implement node {node['id']!r} missing valid 64-hex plan_sha256", "invalid_plan_sha256")
    approval = source.get("approval")
    if approval is None:
        _graph_fail(f"implement node {node['id']!r} missing approval reference", "missing_approval")
    if isinstance(approval, str):
        approval_id = approval.strip()
        _require(approval_id, lambda: f"implement node {node['id']!r} has empty approval reference", "missing_approval")
        if approved_plans is not None:
            record = approved_plans.get(approval_id)
            _require(isinstance(record, dict), f"approval {approval_id!r} not found in approved_plans", "approval_not_found")
            _validate_approval_record(record, plan_sha, node, now=now)
    elif isinstance(approval, dict):
        _validate_approval_record(approval, plan_sha, node, now=now)
    else:
        _graph_fail(f"implement node {node['id']!r} has invalid approval type", "invalid_approval")
def _validate_rule2_host_accept_split(node, data):
    if node.get("host_accept"):
        _graph_fail("implement node must not embed host_accept", "host_accept_must_be_separate_node")
    repo_class = data.get("repo_class")
    forced_local = bool(data.get("task_local_only")) or repo_class in ("phi", "unknown")
    for stage in _stage_list(node, strict=True):
        if not isinstance(stage, dict):
            _graph_fail("each stage must be a dict", "invalid_stages")
        sname = str(stage.get("name") or "").strip().lower()
        skind = str(stage.get("kind") or stage.get("type") or "").strip().lower()
        constraint = str(stage.get("placement_constraint") or "").strip().lower()
        if sname in _HOST_ACCEPT_STAGE_NAMES or skind == "host_accept":
            _graph_fail("host_accept stage must be split into a separate host_accept node", "host_accept_must_be_separate_node")
        if constraint in _MACOS_HOST_CONSTRAINTS and not forced_local:
            _graph_fail("implement node must not be pinned to macOS host for host acceptance", "host_accept_must_be_separate_node")
        if stage.get("for_host_accept") and not forced_local:
            _graph_fail("implement node must not lock placement for host acceptance", "host_accept_must_be_separate_node")
def _review_shell(node, risk, impl_id):
    fields = {
        "graph": node.get("graph"), "repo": node.get("repo"), "type": "review", "risk": risk,
        "owned_files": [], "hard_deps": [impl_id], "soft_order": [], "stack_depth": 0,
        "mainline": node.get("mainline"), "review_of": impl_id,
        "stages": [{"name": "review", "placement_constraint": "any"}],
        "data": dict(node.get("data") or {}),
        "source": {"plan_sha256": None, "approval": None},
    }
    if "feature" in node:
        fields["feature"] = node["feature"]
    return fields

def generate_review_nodes(nodes):
    """Auto-generate Plan §8.1 review nodes per risk tier for implement nodes."""
    result = [dict(n) for n in nodes]
    existing_ids = {n["id"] for n in result if isinstance(n, dict) and "id" in n}
    existing_reviews_by_impl = {}
    for n in result:
        if n.get("type") != "review":
            continue
        target = n.get("review_of")
        targets = [target] if target else list(n.get("hard_deps") or [])
        for impl_id in targets:
            existing_reviews_by_impl.setdefault(impl_id, []).append(n)
    def _unique_id(base):
        cand, idx = base, 2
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
        _require(risk in RISK_LEVELS, f"invalid risk tier: {risk!r}", "invalid_risk")
        base_fields = _review_shell(n, risk, impl_id)
        for suffix, role, extras in _REVIEW_ROLE_ROWS[risk]:
            generated.append(dict(
                base_fields, id=_unique_id(f"rev-{impl_id}-{suffix}"), review_role=role, **dict(extras),
            ))
    result.extend(generated)
    return result

def review_upstreams(node, by_id, ancestors, writer_bindings=None):
    upstream = {dep for dep in node.get("hard_deps", ()) if by_id[dep]["type"] == "implement"}
    review_of = node.get("review_of")
    if review_of in by_id and by_id[review_of]["type"] == "implement":
        upstream.add(review_of)
    if (writer := (writer_bindings or {}).get(node["id"])) in by_id:
        upstream.add(writer)
    return upstream or {dep for dep in ancestors[node["id"]] if by_id[dep]["type"] == "implement"}

class _ReviewUpstreams(dict):
    """Keep all dependencies for family exclusion and identify high-risk writers for rework."""

    def __init__(self, nodes, ancestors, writer_bindings):
        super().__init__((nid, review_upstreams(node, nodes, ancestors, writer_bindings))
                         for nid, node in nodes.items() if node["type"] == "review")
        self.high_writers = {nid for nid, node in nodes.items()
                             if node["type"] == "implement" and node.get("risk") == "high"}

def review_upstream_map(nodes, ancestors, writer_bindings=None):
    return _ReviewUpstreams(nodes, ancestors, writer_bindings)
def _agreed_family(model, claimed, prior=None, *, check_prior=False):
    family = infer_family_from_model(model)
    if family != claimed or (check_prior and family != prior):
        return None
    return family
def _lineage_row(state, **updates):
    return {**state, **updates}

def _route_is_last_resort(ev):
    if "review_plan" not in ev:
        return False
    raw_plan = ev.get("review_plan")
    if not isinstance(raw_plan, str) or not raw_plan.strip():
        return True
    try:
        plan = json.loads(raw_plan)
    except ValueError:
        return True
    if not isinstance(plan, dict):
        return True
    if "last_resort" not in plan:
        return False
    val = plan["last_resort"]
    return True if type(val) is not bool else val

def _clear_reviews(nid, upstreams, live):
    high_writers = getattr(upstreams, "high_writers", frozenset())
    for review, writers in (upstreams or {}).items():
        if nid in writers and (nid in high_writers or high_writers.isdisjoint(writers)):
            live.pop(review, None)

def replay_lineage(events, upstreams=None, *, completed=None):
    """Current route/submit/receipt lineage, keyed by node, with bound terminal receipts.

    A completed list also collects (node, row) for every completed attempt, superseded ones included.
    """
    from .host_reservations import replay_activity

    if iter(events) is events:
        events = list(events)
    claims, claim_pos, live = {}, {}, {}
    for idx, ev in replay_activity(events):
        nid, kind = ev.get("node"), ev.get("type")
        if kind == "claim" and not ({ev.get("state"), ev.get("status")} & {"heartbeat", "write_ahead"}):
            claims[nid] = (ev.get("attempt"), ev.get("fence"))
            claim_pos[nid] = idx
            live.pop(nid, None)
            continue
        attempt, fence = claims.get(nid, (None, None))
        if ((attempt is not None and ev.get("attempt", attempt) != attempt)
                or (fence is not None and ev.get("fence", fence) != fence)):
            continue
        state = live.get(nid, {})
        if kind == "release" and ev.get("status") == "ownership_released":
            continue
        if kind in ("release", "reject"):
            live.pop(nid, None)
            if kind == "reject" and ev.get("reason") == "review_rework":
                _clear_reviews(nid, upstreams, live)
        elif kind == "unknown_submitted":
            updates = {"unknown": True, "receipt": None}
            if "start_idx" not in state:
                updates["start_idx"] = claim_pos.get(nid, idx)
            live[nid] = _lineage_row(state, **updates)
        elif not state.get("unknown"):
            if kind == "route" and not state.get("receipt"):
                if state.get("submit"):
                    continue
                model = ev.get("model")
                live[nid] = {
                    "route_model": model,
                    "family": _agreed_family(model, ev.get("family")),
                    "account": _stripped(ev.get("account")),
                    "last_resort": _route_is_last_resort(ev),
                    "start_idx": claim_pos.get(nid, idx),
                }
            elif kind == "submit" and ev.get("status") == "submitted" and ev.get("state") in (None, "submitted"):
                family = _agreed_family(
                    ev.get("model", state.get("route_model")), ev.get("family"),
                    state.get("family") if state else None, check_prior=bool(state),
                )
                updates = {"family": family, "submit": ev, "receipt": None}
                if "start_idx" not in state:
                    updates["start_idx"] = claim_pos.get(nid, idx)
                acct = _stripped(ev.get("account"))
                if acct is not None:
                    updates["account"] = acct
                live[nid] = _lineage_row(state, **updates)
            elif kind == "receipt":
                result = classify_bound_receipt(ev, state.get("submit"))
                if result in ("failed", "needs_human"):
                    live.pop(nid, None)
                elif result == "done" and not state.get("receipt"):
                    submit_model = state["submit"].get("model", state.get("route_model"))
                    family = _agreed_family(ev.get("model", submit_model), ev.get("family"), state.get("family"), check_prior=True)
                    live[nid] = _lineage_row(state, family=family, receipt=ev, receipt_idx=idx)
                    if completed is not None:
                        completed.append((nid, live[nid]))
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
            merge_targets.update(anc for anc in ancestors.get(n["id"], ()) if anc in reviews_by_impl)
    for impl_id, rev_nodes in reviews_by_impl.items():
        risk = by_id[impl_id].get("risk", "normal")
        if risk == "high" and enforce_high_risk_topology:
            if any("risk" in review and review["risk"] != "high" for review in rev_nodes):
                _graph_fail("high-risk review cannot downgrade risk", "review_risk_downgrade")
            if sorted(str(r.get("review_role")) for r in rev_nodes) != sorted(HIGH_RISK_REVIEW_ROLES):
                _graph_fail(f"high-risk node {impl_id!r} requires all three review roles", "incomplete_review_topology")
            continue
        if not (require_reviews or rev_nodes or impl_id in merge_targets):
            continue
        if risk in ("small", "normal") and len(rev_nodes) < 1:
            _graph_fail(f"{risk}-risk node {impl_id!r} requires at least 1 review node", "incomplete_review_topology")
        elif risk == "high" and require_reviews:
            blind = [r for r in rev_nodes if r.get("review_role") != "security"]
            security = [r for r in rev_nodes if r.get("review_role") == "security"]
            if len(blind) < 2 or len(security) < 1:
                _graph_fail(
                    f"high-risk node {impl_id!r} requires 2 distinct blind reviews and 1 security review",
                    "incomplete_review_topology",
                )
def _normalize_family(val):
    cleaned = val.strip().lower() if isinstance(val, str) else ""
    return cleaned if cleaned and cleaned != "unknown" else None
def _resolve_claimed_and_model(claimed_family, model, *, allow_family_only=False):
    if model is None and allow_family_only:
        return _normalize_family(claimed_family), None
    inferred = infer_family_from_model(model)
    if inferred is None:
        return None, "unknown_writer_family"
    if claimed_family is not None and _normalize_family(claimed_family) != inferred:
        return None, "contradictory_writer_family"
    return inferred, None
def _model_of(obj):
    return obj.get("served_model") if "served_model" in obj else obj.get("model")
def _resolve_model_family(obj, family_key):
    return _resolve_claimed_and_model(
        obj.get(family_key), _model_of(obj),
        allow_family_only="served_model" not in obj and "model" not in obj,
    )
def _resolve_actual_obj(actual_obj):
    return _resolve_model_family(actual_obj, "family")
def _exclusion_result(
    blocked, reason, excluded=(), eligible=(), required=None, *,
    live_sibling=False, sibling_last_resort=False, sibling_accounts=(),
):
    excluded_set = excluded if isinstance(excluded, frozenset) else frozenset(excluded)
    eligible_set = eligible if isinstance(eligible, frozenset) else frozenset(eligible)
    row = {"blocked": blocked, "reason": reason, "excluded": excluded_set, "eligible": eligible_set}
    if required is None:
        return row
    return {
        "blocked": blocked, "reason": reason, "required_reviewer_families": required,
        "excluded": excluded_set, "eligible": eligible_set,
        "live_sibling": bool(live_sibling),
        "sibling_last_resort": bool(sibling_last_resort),
        "sibling_accounts": (
            sibling_accounts if isinstance(sibling_accounts, frozenset) else frozenset(sibling_accounts)
        ),
    }
def _candidate_pool(candidate_families):
    source = DEFAULT_CANDIDATE_FAMILIES if candidate_families is None else candidate_families
    return frozenset(
        fam.strip().lower() for fam in source
        if isinstance(fam, str) and fam.strip() and fam.strip().lower() != "unknown"
    )
def _direct_writer_exclusion(review_node, pool):
    writer = review_node.get("writer")
    verified = (
        isinstance(writer, dict) and writer.get("verified") is True and writer.get("status") == "verified"
        and writer.get("verified_by") in _VERIFIED_WRITER_SOURCES
    )
    if not verified:
        return _exclusion_result(True, "unknown_writer_family")
    actual_fam, writer_err = _resolve_model_family(writer, "actual_family")
    if writer_err is not None:
        return _exclusion_result(True, writer_err)
    if actual_fam not in pool:
        return _exclusion_result(True, "unknown_writer_family")
    excluded, eligible = {actual_fam}, pool - {actual_fam}
    needs_two = review_node.get("risk") == "high" and review_node.get("review_role") != "security"
    if needs_two and len(eligible) < 2:
        return _exclusion_result(True, "insufficient_distinct_reviewer_families", excluded)
    return _exclusion_result(
        not bool(eligible), None if eligible else "no_eligible_reviewer_family",
        excluded, eligible, 2 if needs_two else 1,
    )
def _route_families(route, gw_map):
    group = route.get("group") or route.get("gateway_group")
    raw = gw_map.get(group) if isinstance(group, str) and group.strip() and group in gw_map else None
    if not raw:
        return None, None, "unknown_writer_family_and_gateway_group"
    group_fams = set()
    for fam in raw:
        nf = _normalize_family(fam)
        if nf is None:
            return None, None, "unknown_writer_family_and_gateway_group"
        group_fams.add(nf)
    req_fam, route_err = _resolve_claimed_and_model(route.get("family"), route.get("model"), allow_family_only=False)
    if route_err is not None:
        return None, None, route_err
    return group_fams, req_fam, None
def _sibling_family(nid, nodes_by_id, actual_map, err_map, lineage):
    if lineage is not None:
        if nid not in lineage:
            return None, False
        return lineage[nid].get("family"), True
    family = actual_map.get(nid)
    if nid not in actual_map and nid not in err_map:
        actual = nodes_by_id[nid].get("actual")
        if not isinstance(actual, dict):
            return None, False
        family, _err = _resolve_actual_obj(actual)
    return family, True

def _for_current_writer_attempt(evidence, shared_writers, lineage):
    start = evidence.get("start_idx")
    if start is None:
        return True
    for wid in shared_writers:
        writer_ev = lineage.get(wid)
        if not writer_ev:
            continue
        w_pos = writer_ev.get("receipt_idx")
        if w_pos is None:
            w_pos = writer_ev.get("start_idx")
        if w_pos is not None and start <= w_pos:
            return False
    return True

def _full_commit_id(value):
    cleaned = value.lower() if isinstance(value, str) and value == value.strip() else ""
    return cleaned if _GIT_SHA_RE.fullmatch(cleaned) and cleaned.strip("0") else None

def _reviewed_earlier_commit(nid, other_writers, writer_ids, lineage):
    shared = writer_ids & other_writers
    if lineage is None or len(shared) != 1 or other_writers != shared:
        return False
    row, writer_row = lineage.get(nid), lineage.get(next(iter(shared)))
    if not (isinstance(row, dict) and isinstance(writer_row, dict)) or row.get("unknown") or writer_row.get("unknown"):
        return False
    submit, receipt, writer_receipt = row.get("submit"), row.get("receipt"), writer_row.get("receipt")
    if not (isinstance(submit, dict) and isinstance(receipt, dict) and isinstance(writer_receipt, dict)):
        return False
    if classify_bound_receipt(receipt, submit) != "done":
        return False
    reviewed, current = _full_commit_id(submit.get("commit")), _full_commit_id(writer_receipt.get("commit"))
    return reviewed is not None and current is not None and reviewed != current

def _latest_writer_exclusion(
    review_node, nodes_by_id, *, gateway_groups=None, candidate_families=None, actual_families=None,
    ancestors=None, actual_errors=None, upstreams=None, lineage=None,
):
    """Exclude the latest writer attempt of each upstream writer and the live sibling seats."""
    pool = _candidate_pool(candidate_families)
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
        return _direct_writer_exclusion(review_node, pool)
    writer_excluded = set()
    for wid in sorted(writer_ids):
        if wid in err_map:
            return _exclusion_result(True, err_map[wid], writer_excluded)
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
                    return _exclusion_result(True, actual_err, writer_excluded)
        if actual_fam is not None:
            writer_excluded.add(actual_fam)
            continue
        route = writer.get("route") if isinstance(writer.get("route"), dict) else {}
        group_fams, req_fam, route_err = _route_families(route, gw_map)
        if route_err is not None:
            return _exclusion_result(True, route_err, writer_excluded)
        writer_excluded.update(group_fams)
        if req_fam is not None:
            writer_excluded.add(req_fam)
    excluded, live_sibling = set(writer_excluded), False
    reusable_blind = frozenset()
    sibling_last_resort, sibling_accounts = False, set()
    security_family_defer = None
    if high_writers and review_node.get("review_role") in BLIND_REVIEW_ROLES:
        for nid, other_writers in upstreams.items():
            shared = high_writers & other_writers
            if nid == review_node["id"] or not shared:
                continue
            role = nodes_by_id[nid].get("review_role")
            if role == "security":
                if lineage is not None:
                    ev = lineage.get(nid)
                    if ev and _for_current_writer_attempt(ev, shared, lineage):
                        if ev.get("last_resort") is True:
                            sibling_last_resort = True
                        defer = _normalize_family(ev.get("family"))
                        if defer is not None:
                            security_family_defer = defer
                else:
                    actual = nodes_by_id[nid].get("actual")
                    if isinstance(actual, dict) and actual.get("last_resort") is True:
                        sibling_last_resort = True
                continue
            if role not in BLIND_REVIEW_ROLES:
                continue
            if _reviewed_earlier_commit(nid, other_writers, writer_ids, lineage):
                continue
            sibling_family, usable = _sibling_family(nid, nodes_by_id, actual_map, err_map, lineage)
            if not usable:
                continue
            if sibling_family is None or nid in err_map:
                return _exclusion_result(True, "unverifiable_sibling_family", excluded)
            live_sibling = True
            excluded.add(sibling_family)
            if lineage is not None and nid in lineage:
                if lineage[nid].get("last_resort") is True:
                    sibling_last_resort = True
                acct = _stripped(lineage[nid].get("account"))
                if acct is not None:
                    sibling_accounts.add(acct)
            else:
                actual = nodes_by_id[nid].get("actual")
                if isinstance(actual, dict):
                    if actual.get("last_resort") is True:
                        sibling_last_resort = True
                    acct = _stripped(actual.get("account"))
                    if acct is not None:
                        sibling_accounts.add(acct)
    elif high_writers and review_node.get("review_role") == "security":
        # Keep blind families out of the first pass, including its last-resort ratings.
        lineage = lineage or {}
        returned_blind, pending_blind = set(), False
        for nid, other_writers in upstreams.items():
            shared = high_writers & other_writers
            if not shared or nodes_by_id[nid].get("review_role") not in BLIND_REVIEW_ROLES:
                continue
            if nid not in lineage:
                continue
            evidence = lineage[nid]
            if not _for_current_writer_attempt(evidence, shared, lineage):
                continue
            if not evidence.get("receipt"):
                pending_blind = True
                continue
            if evidence.get("family") is None or nid in err_map:
                return _exclusion_result(True, "unverifiable_sibling_family", excluded)
            excluded.add(evidence["family"])
            returned_blind.add(nodes_by_id[nid].get("review_role"))
            if evidence.get("last_resort") is True:
                sibling_last_resort = True
            acct = _stripped(evidence.get("account"))
            if acct is not None:
                sibling_accounts.add(acct)
        pending_blind = pending_blind or not {"blind_primary", "blind_secondary"} <= returned_blind
        live_sibling = {"blind_primary", "blind_secondary"} <= returned_blind and not pending_blind
        if not live_sibling:
            result = _exclusion_result(True, "blind_reviews_pending", excluded, required=1,
                                       sibling_last_resort=sibling_last_resort, sibling_accounts=sibling_accounts)
            result["latest_excluded"] = frozenset(writer_excluded)
            return result
        reusable_blind = (pool & excluded) - writer_excluded
    eligible = pool - excluded
    if not eligible and not reusable_blind:
        return _exclusion_result(True, "no_eligible_reviewer_family", excluded)
    needs_two = bool(high_writers and not live_sibling and review_node.get("review_role") in BLIND_REVIEW_ROLES)
    if needs_two and len(eligible) < 2:
        return _exclusion_result(True, "two_reviewer_families_unavailable", excluded, eligible)
    result = _exclusion_result(
        False, None, excluded, eligible, 2 if needs_two else 1,
        live_sibling=live_sibling,
        sibling_last_resort=sibling_last_resort,
        sibling_accounts=sibling_accounts,
    )
    if reusable_blind:
        result["reusable_blind"] = reusable_blind
    if security_family_defer is not None:
        result["security_family_defer"] = security_family_defer
    return result

def _earlier_writer_families(events, writer_ids, nodes_by_id):
    """Return (families, error) of the superseded writer attempts that delivered a commit."""
    completed, families = [], set()
    live = replay_lineage(events, completed=completed)
    for nid, row in completed:
        receipt = row["receipt"]
        if (nid not in writer_ids or _stripped(receipt.get("commit")) is None
                or live.get(nid, {}).get("receipt") is receipt):
            continue
        recorded = set()
        for ev in (row["submit"], receipt):
            family, err = _resolve_claimed_and_model(ev.get("family"), _model_of(ev), allow_family_only=True)
            if err is not None:
                return set(), err
            if family is not None:
                recorded.add(family)
        # A high-risk writer must also agree with its route, as the lineage row of the latest attempt does.
        routed = infer_family_from_model(row.get("route_model"))
        if routed is not None and (not recorded or nodes_by_id[nid].get("risk") == "high"):
            recorded.add(routed)
        if len(recorded) > 1:
            return set(), "contradictory_writer_family"
        families |= recorded
    return families, None

def resolve_review_exclusion(
    review_node, nodes_by_id, *, ancestors=None, upstreams=None, events=None, **state,
):
    """Derive reviewer family exclusions from upstream writer actual/route state, never draft excludes.

    With ledger events, the families of earlier delivered writer attempts are excluded too. If that leaves
    too few families, only as many earlier families as the seat needs become eligible again.
    """
    if ancestors is None:
        ancestors = _compute_ancestors(nodes_by_id)
    if upstreams is None:
        upstreams = review_upstream_map(nodes_by_id, ancestors)
    latest = _latest_writer_exclusion(
        review_node, nodes_by_id, ancestors=ancestors, upstreams=upstreams, **state,
    )
    writer_ids = upstreams[review_node["id"]]
    if latest["blocked"] and latest.get("reason") != "blind_reviews_pending":
        return latest
    if not writer_ids:
        return latest
    earlier, err = _earlier_writer_families(events, writer_ids, nodes_by_id) if events else (set(), None)
    if err is not None:
        return _exclusion_result(True, err, latest["excluded"])
    if latest.get("blocked"):
        earlier = frozenset(earlier - latest["excluded"])
        blocked = {
            **latest,
            "excluded": latest["excluded"] | earlier,
            "eligible": latest["eligible"] - earlier,
            "latest_excluded": latest["excluded"],
        }
        return blocked
    # A blind seat may itself have used an earlier writer. Never reopen it for security.
    reusable = latest.pop("reusable_blind", frozenset()) - earlier
    if not latest["eligible"]:
        if not reusable:
            return _exclusion_result(True, "no_eligible_reviewer_family", latest["excluded"])
        return {**latest, "excluded": (latest["excluded"] | earlier) - reusable, "eligible": reusable}
    if reusable:
        latest["security_fallback"] = (latest["excluded"] | earlier) - reusable
    earlier = frozenset(earlier - latest["excluded"])
    if not earlier:
        return latest
    free = latest["eligible"] - earlier
    shortage = max(0, latest["required_reviewer_families"] - len(free))
    opened = frozenset(sorted(latest["eligible"] & earlier)[:shortage])
    return {
        **latest, "excluded": latest["excluded"] | (earlier - opened), "eligible": free | opened,
        "latest_excluded": latest["excluded"], "earlier_writer_families": earlier,
    }

def review_exclusion_order(detail):
    """Yield the excluded sets to route with. Security shares a blind family before an earlier writer gets the seat."""
    defer = detail.get("security_family_defer")
    if defer is not None:
        for excluded in _writer_exclusion_order(detail):
            yield excluded | {defer}
        yield from _writer_exclusion_order(detail)
        return
    shared = [detail["security_fallback"]] if "security_fallback" in detail else []
    order = list(_writer_exclusion_order(detail))
    strict = [excluded for excluded in order if detail.get("earlier_writer_families", frozenset()) <= excluded]
    yield from strict + shared
    if len(strict) < len(order):
        # The shared set comes last again, so a refusal names the lanes that the driver can wait for.
        yield from order[len(strict):] + shared

def _writer_exclusion_order(detail):
    """Yield the excluded sets to route a review seat with, giving up the fewest earlier writer families first.

    The last set is the exclusion without earlier writer attempts, so a seat fails only if that one fails.
    """
    earlier = detail.get("earlier_writer_families")
    if not earlier:
        yield detail["excluded"]
        return
    latest = detail["latest_excluded"]
    fewest, most = len(earlier - detail["excluded"]), min(detail["required_reviewer_families"], len(earlier))
    for count in range(fewest, most + 1):
        for opened in combinations(sorted(earlier), count):
            yield latest | (earlier - frozenset(opened))
    if most < len(earlier):
        yield latest

def _compute_ancestors(by_id):
    color, ancestors = {}, {}
    def dfs(nid):
        state = color.get(nid, 0)
        if state == 1:
            _graph_fail(f"cycle detected involving node {nid!r}", "cyclic_dependencies")
        if state == 2:
            return ancestors[nid]
        color[nid] = 1
        deps = by_id[nid].get("hard_deps")
        if deps is None:
            deps = []
        _require(isinstance(deps, list), f"hard_deps on node {nid!r} must be a list", "invalid_dependencies")
        acc = set()
        for dep in deps:
            _require(isinstance(dep, str) and dep in by_id, f"node {nid!r} references unknown hard_dep {dep!r}", "unknown_dependency")
            acc.add(dep)
            acc.update(dfs(dep))
        color[nid] = 2
        ancestors[nid] = frozenset(acc)
        return ancestors[nid]
    for nid in by_id:
        if color.get(nid, 0) == 0:
            dfs(nid)
    return ancestors
def _index_nodes(nodes):
    _require(isinstance(nodes, (list, tuple)), "nodes must be a list", "invalid_graph")
    _require(len(nodes) > 0, "task graph must not be empty", "empty_graph")
    by_id = {}
    for n in nodes:
        _require(isinstance(n, dict), "each node must be a dict", "invalid_node")
        nid = n.get("id")
        _require(isinstance(nid, str) and bool(nid.strip()), "node missing valid string id", "invalid_node_id")
        stripped_id = nid.strip()
        _require(stripped_id not in by_id, f"duplicate node id {nid!r}", "duplicate_node_id")
        _require(nid == stripped_id, f"node id {nid!r} must not have leading or trailing whitespace", "invalid_node_id")
        by_id[nid] = n
    return by_id
def _check_budget(nid, size):
    budget_lines = size.get("budget_lines")
    if budget_lines is None:
        return
    _require(_is_finite_number(budget_lines) and budget_lines >= 0, f"node {nid!r} has invalid budget_lines", "invalid_budget_lines")
    estimate_lines = size.get("estimate_lines")
    if estimate_lines is None:
        estimate_lines = 0
    _require(_is_finite_number(estimate_lines) and estimate_lines >= 0, f"node {nid!r} has invalid estimate_lines", "invalid_size")
    if estimate_lines > 2 * budget_lines:
        _graph_fail(f"node {nid!r} estimate_lines {estimate_lines} exceeds 2x budget_lines {budget_lines}", "oversized_node")
def _check_node(nid, n, approved_plans, now):
    typ = n.get("type")
    _require(isinstance(typ, str) and typ in NODE_TYPES, f"node {nid!r} has invalid type {typ!r}", "invalid_node_type")
    risk = n.get("risk", "normal")
    _require(risk is None or risk in RISK_LEVELS, f"node {nid!r} has invalid risk {risk!r}", "invalid_risk")
    data = _collection(n.get("data"), nid, "data", "invalid_data", dict)
    if data.get("no_model_read"):
        _graph_fail("file_isolation_unavailable", "file_isolation_unavailable")
    raw_files = _collection(n.get("owned_files"), nid, "owned_files", "invalid_owned_file", list)
    if typ in READONLY_NODE_TYPES and raw_files:
        _graph_fail(f"readonly node {nid!r} ({typ}) must have empty owned_files", "readonly_owns_files")
    files = [normalize_path(p) for p in raw_files]
    shared = extract_shared_resources(n)
    stack_depth = 0 if n.get("stack_depth", 0) is None else n.get("stack_depth", 0)
    _require(_is_strict_int(stack_depth) and 0 <= stack_depth <= 1, f"node {nid!r} stack_depth must be 0 or 1", "stack_depth_exceeded")
    size = _collection(n.get("size"), nid, "size", "invalid_size", dict)
    _validate_implement_size_reuses(n, size)
    _check_budget(nid, size)
    _validate_repo_for_owned_files(n, files)
    _validate_non_normal_data_placement(n)
    if typ == "implement":
        _validate_rule2_host_accept_split(n, data)
        _validate_implement_provenance(n, approved_plans=approved_plans, now=now)
    if typ == "review" and ("exclude_family" in n or "excluded_families" in n):
        _graph_fail(f"review node {nid!r} must not supply draft exclude_family", "draft_exclude_family_forbidden")
    return files, shared
def _shared_overlap(left, right):
    conflict = left & right
    if conflict:
        return conflict
    for ka, na in left:
        if ka not in _PATH_NORMALIZED_RESOURCE_KINDS:
            continue
        for kb, nb in right:
            if kb == ka and paths_overlap(na, nb):
                return {(ka, na), (kb, nb)}
    return None
def _check_overlaps(by_id, ancestors, norm_files, shared_res, unowned, check_owned_files):
    node_ids = list(by_id)
    for i, aid in enumerate(node_ids):
        for bid in node_ids[i + 1:]:
            if aid in ancestors[bid] or bid in ancestors[aid]:
                continue
            owned = norm_files[aid] if check_owned_files and aid not in unowned and bid not in unowned else ()
            for pa in owned:
                for pb in norm_files[bid]:
                    if paths_overlap(pa, pb):
                        _graph_fail(
                            f"nodes {aid!r} and {bid!r} have overlapping owned_files ({pa!r}, {pb!r}) without hard_deps ordering",
                            "overlapping_owned_files",
                        )
            conflict = _shared_overlap(shared_res[aid], shared_res[bid])
            if conflict:
                _graph_fail(
                    f"nodes {aid!r} and {bid!r} conflict on shared_resources {sorted(conflict)!r} without hard_deps ordering",
                    "overlapping_shared_resources",
                )

def validate_graph(nodes, *, require_reviews=False, approved_plans=None, now=None, unowned=(),
                   check_owned_files=True, check_overlaps=True, enforce_high_risk_topology=False):
    """Deterministically validate Plan §3.2 task-graph rules 1-8."""
    by_id = _index_nodes(nodes)
    ancestors = _compute_ancestors(by_id)
    norm_files, shared_res = {}, {}
    for nid, n in by_id.items():
        norm_files[nid], shared_res[nid] = _check_node(nid, n, approved_plans, now)
    _validate_review_topology(
        nodes, by_id, ancestors, require_reviews=require_reviews,
        enforce_high_risk_topology=enforce_high_risk_topology,
    )
    if check_overlaps:
        _check_overlaps(by_id, ancestors, norm_files, shared_res, unowned, check_owned_files)
    return True

def fill_priority(node):
    """Plan §5.1 fill order: 0=(review, overflow_ci) -> 1=(diagnose/conflict/prep/non-impl) -> 2=implement."""
    typ = node.get("type")
    if typ == "review" or bool(node.get("overflow_ci")) or node.get("role") == "overflow_ci":
        return 0
    if (typ in ("diagnose", "host_accept", "merge", "replay") or node.get("role") in ("conflict", "prep")
            or bool(node.get("conflict_resolution")) or bool(node.get("prep"))
            or (typ == "implement" and (node.get("stack_depth") or 0) >= 1)):
        return 1
    return 2
