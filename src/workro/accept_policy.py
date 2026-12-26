"""Record validation, blind review policy, and push-credential parsing."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as _wait_futures
from contextlib import suppress
import dataclasses
import fnmatch
import math
import signal
import sys
from threading import Event, local
import unicodedata

from .accept_core import *
from .accept_paths import *
from .scheduler import HIGH_RISK_REVIEW_ROLES, replay_lineage

REVIEW_TESTING_INSTRUCTION = (
    "Do not rerun the full suite; run only targeted commands "
    "needed to reproduce or rule out a specific finding. "
    "The form of a commit message (order of trailer lines, blank lines between them, lines a tool adds by itself) is at most a note and never a reason to reject, "
    "even if the task text or the original goal has a rule about it. A secret or a private name in a commit message is still a reason to reject."
)

def parse_push_credential(raw: Any, *, forbidden_roots: Sequence[Union[str, Path]] = (), push_url: Optional[str] = None) -> Tuple[Optional[PushCredential], Optional[str]]:
    """Validate operator push_credential fail-closed; when push_url is set, enforce exact host match."""
    in_roots = lambda c: bool(forbidden_roots and os.path.isabs(c) and any(os.path.realpath(c) == os.path.realpath(str(r)) or _is_path_within_dir(c, r) for r in forbidden_roots if r))
    if isinstance(raw, PushCredential):
        if raw.env_passthrough and raw.env_values:
            return None, "invalid_push_credential"
        doc: Mapping[str, Any] = {"host": raw.host, "helper": raw.helper, "env_passthrough": dict(raw.env_values) if raw.env_values else list(raw.env_passthrough)}
    elif isinstance(raw, Mapping):
        doc = raw
    else:
        return None, "invalid_push_credential"
    if not set(doc).issubset({"host", "helper", "env_passthrough"}) or not {"host", "helper"}.issubset(doc):
        return None, "invalid_push_credential"
    host, helper = doc["host"], doc["helper"]
    if not _is_clean_str(host) or not _CRED_HOST_RE.fullmatch(host) or (":" in host and not (1 <= int(host.rsplit(":", 1)[1]) <= 65535)):
        return None, "invalid_push_credential"
    if not _is_clean_str(helper) or _SHELL_META_RE.search(helper) or helper.startswith("-") or _redact_error_text(helper) != helper:
        return None, "invalid_push_credential"
    try:
        tokens = shlex.split(helper[1:] if helper.startswith("!") else helper, posix=True)
    except ValueError:
        return None, "invalid_push_credential"
    if not tokens or tokens[0].startswith("-") or ("/" in tokens[0] and not os.path.isabs(tokens[0])) or any("\\" in t or ".." in t.split("/") or t.startswith(("./", "../")) or in_roots(t) for t in tokens):
        return None, "invalid_push_credential"
    env_names, env_vals = [], []
    if "env_passthrough" in doc:
        raw_pass = doc["env_passthrough"]
        bad_key = lambda k: not isinstance(k, str) or not _ENV_NAME_RE.fullmatch(k) or k in _FORBIDDEN_PASSTHROUGH_ENV or k.startswith(("GIT_", "LD_", "DYLD_"))
        if isinstance(raw_pass, Mapping):
            for k, v in raw_pass.items():
                if bad_key(k) or not _is_clean_str(v) or _redact_error_text(v) != v or in_roots(v):
                    return None, "invalid_push_credential"
                env_vals.append((k, v))
        elif isinstance(raw_pass, (list, tuple)):
            for k in raw_pass:
                if bad_key(k):
                    return None, "invalid_push_credential"
                if k not in env_names:
                    env_names.append(k)
        else:
            return None, "invalid_push_credential"
    cred = PushCredential(host.lower(), helper, tuple(env_names), tuple(env_vals))
    return (None, "push_credential_host_mismatch") if (push_url is not None and _https_push_url_host(push_url) != cred.host) else (cred, None)

def normalize_family(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned in _FAMILY_ALIASES:
        return _FAMILY_ALIASES[cleaned]
    return cleaned if cleaned in VALID_FAMILIES else None

def _is_clean_str(val: Any) -> bool:
    """Return True iff val is a non-empty string with no leading/trailing whitespace or control chars."""
    return isinstance(val, str) and bool(val) and val == val.strip() and not _has_control_chars(val)

def _is_verdict_text(val: Any) -> bool:
    """Allow tab and newline findings; other Cc/Cf controls stay forbidden."""
    if not isinstance(val, str) or not val or val != val.strip():
        return False
    return all(ch in "\t\n\r" or unicodedata.category(ch) not in ("Cc", "Cf") for ch in val)


def review_verdict_template(repo: str, base: str, tip: str, *, compare_go_goal: bool = False) -> str:
    template = json.dumps({"repo": repo, "base": base, "tip": tip, "diff_sha256": "<computed SHA-256>", "verdict": "approve"})
    example = json.dumps(json.dumps({"findings": [
        {"location": "src/store.py:18", "invariant": "Rejected updates preserve the previous snapshot",
         "reproducer": "Seed a snapshot and submit a truncated update. The old snapshot is deleted."},
        {"summary": "Prefer a shorter name"},
    ]}))
    block_rule = (
        "A finding is a BLOCK only when it demonstrates a violation caused by this revision"
        + (" or a departure from the original go goal under the comparison rule below" if compare_go_goal else "")
    )
    return (
        f"Copy this exact five-key JSON template, preserving repo, base and tip: {template}\n"
        f"Hash the output of `{shlex.join(['git', *diff_digest_args(base, tip)])}` with SHA-256.\n"
        "Keep verdict a plain JSON string. Use approve when there are no findings. To report findings, encode "
        f"a JSON object as the verdict string, with one key, findings. Example verdict string: {example}.\n"
        f"{block_rule}. In each BLOCK include "
        "location (file and line or symbol), invariant (the violated acceptance item or correctness, security, data integrity, "
        "or compatibility guarantee, including downstream regressions), and reproducer (steps or a concrete counterexample).\n"
        "Put only demonstrated violations in the three evidence fields. Use summary for a NOTE. Preferences, speculation about unsupported inputs, and unrelated baseline defects are notes. "
        "An unsupported input is relevant when the revision demonstrably violates a stated guarantee for it. "
        "A structured verdict with only notes passes.\n"
    )


def _structured_review_decision(text: str) -> tuple[Optional[str], Optional[str]]:
    """Resolve a structured verdict from its evidence fields, regardless of labels or prose."""
    doc, err = _loads_json_strict(text)
    if err or doc is None or set(doc) != {"findings"} or not isinstance(doc["findings"], list):
        return None, "verdict findings must be a JSON object containing a findings array"
    blockers = {}
    for finding in doc["findings"]:
        if not isinstance(finding, dict) or any(value != "" and not _is_verdict_text(value) for value in finding.values()):
            return None, "verdict findings must contain objects with clean string fields"
        evidence = tuple(finding.get(field) for field in ("location", "invariant", "reproducer"))
        if all(evidence):
            blockers.setdefault(evidence, json.dumps(dict(zip(("location", "invariant", "reproducer"), evidence)), ensure_ascii=True, sort_keys=True))
    return ("reject: " + "\n".join(blockers.values()) if blockers else "approve"), None


def _validate_strict_verdict(
    doc: Any, *, expected_binding: Optional[Tuple[str, str, str]] = None,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str]]:
    """Validate strict 5-key verdict schema {repo, base, tip, diff_sha256, verdict}."""
    key_err = _check_exact_keys(doc, VERDICT_EXACT_KEYS, "verdict")
    if key_err is not None:
        return None, "invalid_verdict_schema", key_err
    assert isinstance(doc, Mapping)

    repo = doc["repo"]
    base = doc["base"]
    tip = doc["tip"]
    diff_sha = doc["diff_sha256"]
    verdict_val = doc["verdict"]

    if expected_binding is not None and isinstance(repo, str) and repo != expected_binding[0]:
        return None, "invalid_binding", f"verdict repo does not match expected key {expected_binding[0]!r}"
    if not _is_clean_str(repo) or not _is_valid_repo_name(repo):
        return None, "invalid_verdict_schema", "verdict repo must be canonical owner/name"
    if not _is_clean_str(base):
        return None, "invalid_verdict_schema", "verdict base must be a clean commit SHA"
    norm_base = _normalize_git_sha(base)
    if norm_base is None:
        return None, "invalid_verdict_schema", "verdict base must be a valid commit SHA"
    if not _is_clean_str(tip):
        return None, "invalid_verdict_schema", "verdict tip must be a clean commit SHA"
    norm_tip = _normalize_git_sha(tip)
    if norm_tip is None:
        return None, "invalid_verdict_schema", "verdict tip must be a valid commit SHA"
    if expected_binding is not None:
        for field, actual, expected in zip(("base", "tip"), (norm_base, norm_tip), expected_binding[1:]):
            if actual != _normalize_git_sha(expected):
                return None, "invalid_binding", f"verdict {field} does not match expected commit {expected!r}"
    if not _is_clean_str(diff_sha):
        return None, "invalid_verdict_schema", "verdict diff_sha256 must be a clean 64-hex SHA-256"
    norm_diff = _normalize_sha256(diff_sha)
    if norm_diff is None:
        return None, "invalid_verdict_schema", "verdict diff_sha256 must be a valid 64-hex SHA-256"
    if not _is_verdict_text(verdict_val):
        return None, "invalid_verdict_schema", "verdict decision must be a clean non-empty string"
    if verdict_val.startswith("{"):
        verdict_val, detail = _structured_review_decision(verdict_val)
        if detail:
            return None, "invalid_verdict_schema", detail

    clean = {
        "repo": repo,
        "base": norm_base,
        "tip": norm_tip,
        "diff_sha256": norm_diff,
        "verdict": verdict_val,
    }
    return clean, None, None


def read_bound_review(state_dir: str, report_path: Any, binding: Tuple[str, str, str]):
    """Read a recorded review artifact and distinguish invalid input from invalid binding."""
    from .accept_fs import _read_regular_bytes_nofollow

    if report_path is None or report_path == "":
        return None, None, "missing_verdict_file", "review receipt is missing its verdict path"
    if not isinstance(report_path, str) or os.path.isabs(report_path) or report_path.startswith("~"):
        return None, None, "invalid_report_file", "verdict path must be relative to the state directory"
    path, _, err, detail = _validate_verdict_path(os.path.join(state_dir, report_path), state_dir=state_dir)
    if err:
        return None, None, "invalid_report_file", detail
    raw, err = _read_regular_bytes_nofollow(Path(path), anchor_dir=Path(state_dir), max_bytes=1048576, reject_dir_symlinks=True)
    if err:
        reason = "missing_verdict_file" if err == "unreadable" and not os.path.lexists(path) else "invalid_report_file"
        return None, path, reason, f"verdict file could not be read ({err})"
    try:
        doc, detail = _loads_json_strict(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None, path, "invalid_verdict_file", "verdict file must be UTF-8"
    if doc is None:
        return None, path, "invalid_verdict_file", detail
    verdict, err, detail = _validate_strict_verdict(doc, expected_binding=binding)
    return verdict, path, err, detail


def _review_scheduler(ledger, events):
    from . import cli

    try:
        return cli._scheduler_for(events, ledger) if cli._accepted_handovers(events) else None, None
    except (GraphError, LedgerError, OSError, ValueError, KeyError, TypeError):
        return None, "insufficient_high_risk_reviews"


# High-risk in every repository, whether or not its accept policy lists them.
BUILTIN_HIGH_RISK_PATHS = (".github/workflows/**", "scripts/deploy*")


def read_high_risk_paths(doc: Mapping[str, Any], repo: str) -> Tuple[str, ...]:
    """The normalized high-risk entries of this repository: the built-in ones and its accept-policy list.

    An entry is valid by the rule of the merge gate. A malformed list raises ValueError; it never counts as empty.
    """
    from . import automerge

    repos = doc.get("repos", {})
    entry = repos.get(repo, {}) if isinstance(repos, dict) else None
    listed = entry.get("high_risk_paths", []) if isinstance(entry, dict) else None
    if not isinstance(listed, list):
        raise ValueError("accept-policy.json: repos and the repository entry must be objects, and high_risk_paths a list")
    paths = []
    for item in (*BUILTIN_HIGH_RISK_PATHS, *listed):
        if not isinstance(item, str) or item != item.strip() or "\x00" in item:
            raise ValueError("accept-policy.json: invalid high_risk_paths entry")
        path = re.sub(r"^(?:\./)+", "", re.sub(r"/+", "/", automerge._norm_nfc(item).replace("\\", "/"))).rstrip("/")
        if not path or path.startswith("/") or ".." in path.split("/"):
            raise ValueError("accept-policy.json: invalid high_risk_paths entry")
        paths.append(path)
    return tuple(paths)


def is_high_risk_path(changed: str, high_risk_paths: Sequence[str]) -> bool:
    """True when a changed file is a normalized high-risk entry or lies below one."""
    from . import automerge

    path = automerge._norm_nfc(changed)
    return any(path == entry or path.startswith(entry + "/")
               or (("*" in entry or "?" in entry)
                   and (fnmatch.fnmatchcase(path, entry) or fnmatch.fnmatchcase(path, entry + "/*")))
               for entry in high_risk_paths)


def _may_touch_high_risk_path(state_path: Path, repo: str, allowed_files: Sequence[str]) -> bool:
    """True when an allowed file can touch a high-risk path, by the rule of the split.

    A run pins its accept policy beside the review state, and acceptance reads that copy, so it comes first.
    """
    from . import automerge, plan_check, policy

    pinned = Path(state_path).parent / "accept"
    try:
        if os.path.lexists(pinned):
            doc = policy.read_config_object(pinned / "accept-policy.json")
        else:
            doc = policy.read_optional_config_object(policy.resolve_config_dir() / "accept-policy.json")
        listed = read_high_risk_paths(doc, repo)
    except (OSError, ValueError) as exc:
        raise ReviewRejected(_redact_error_text(f"high_risk_paths_invalid: {exc}")) from exc
    return any(plan_check.paths_conflict(automerge._norm_nfc(own), path) for own in allowed_files for path in listed)


def _writer_requires_high_risk_reviews(events, node, writer):
    if writer and writer.get("risk") == "high":
        return True
    current = {}
    for event in reversed(events):
        if event.get("node") == node and (event.get("type") == "handover"
                or (event.get("type") == "submit" and event.get("status") in (None, "submitted"))):
            current.setdefault(event["type"], event.get("risk"))
    return "high" in current.values()


def _recorded_high_risk(ledger, events, node):
    """True when the plan or the writer's own handover or submit records it at high tier.

    A plan that cannot be built leaves the recorded events to decide, except when
    a local decision cannot read the ledger itself.
    """
    try:
        scheduler, _ = _review_scheduler(ledger, events)
    except _LedgerReadError:
        raise
    except Exception:
        scheduler = None
    return _writer_requires_high_risk_reviews(events, node, scheduler.nodes.get(node) if scheduler else None)


def _passing_review_reports(ledger, scheduler, lineage, *, node, repo, base, tip, diff):
    from . import dispatch

    reports = {}
    for review, upstreams in scheduler.review_upstreams.items():
        if node not in upstreams:
            continue
        state = lineage.get(review, {})
        receipt = state.get("receipt")
        if not receipt or state["submit"].get("repo") != repo:
            continue
        try:
            verdict, _ = dispatch.driver_review(ledger.state_dir, review, receipt, False, repo, base, tip, diff_sha256=diff)
        except (OSError, ValueError):
            continue
        if verdict["verdict"].lower() in PASSING_VERDICTS:
            reports[review] = verdict
    return reports


def _duplicate_reviewer_family(scheduler, families):
    # Only the recorded security seat can share another reviewer's family.
    nodes = scheduler.nodes if scheduler else {}
    blind = [family for review, family in families.items() if nodes.get(review, {}).get("review_role") != "security"]
    return len(set(blind)) != len(blind)


def _high_risk_review_error(events, scheduler, reports, families, *, node, repo, base, tip, diff, writer_family):
    # A caller can supply only the evidence it verified. Other passing nodes still veto the decision.
    if None in families.values():
        return "insufficient_high_risk_reviews"
    if writer_family in families.values() or _duplicate_reviewer_family(scheduler, families):
        return "duplicate_reviewer_family"
    if len(families) != len(HIGH_RISK_REVIEW_ROLES) or reports.keys() - families.keys():
        return "insufficient_high_risk_reviews"

    decisions = {}
    for event in events:
        if (event.get("type") in ("accept", "reject") and event.get("node_type") == "review"
                and event.get("repo") == repo and _normalize_git_sha(event.get("commit")) == base
                and _normalize_git_sha(event.get("sha")) == tip):
            decisions[event.get("node")] = event

    roles = set()
    for review, upstreams in scheduler.review_upstreams.items():
        if node not in upstreams:
            continue
        if review in families:
            roles.add(scheduler.nodes[review].get("review_role"))
        else:
            decision = decisions.get(review, {})
            if decision.get("type") == "accept" and _normalize_sha256(decision.get("diff_sha256")) == diff:
                return "insufficient_high_risk_reviews"
    if any(role not in roles for role in HIGH_RISK_REVIEW_ROLES):
        return "insufficient_high_risk_reviews"
    return None


def _accepted_review_error(ledger, events, families, *, node, repo, base, tip, diff, writer_family):
    scheduler, error = _review_scheduler(ledger, events)
    if error or not scheduler:
        return "insufficient_high_risk_reviews"
    lineage = replay_lineage(events, scheduler.review_upstreams)
    reports = _passing_review_reports(ledger, scheduler, lineage, node=node, repo=repo, base=base, tip=tip, diff=diff)
    return _high_risk_review_error(events, scheduler, reports, families, node=node, repo=repo, base=base, tip=tip,
                                   diff=diff, writer_family=writer_family)


REVIEW_STOP_LOSS = "review stop-loss elapsed (24-hour coordination budget from joined review verdicts)"
REWORK_WRITER_EXPIRED = "rework writer expiry elapsed (persisted writer budget exhausted)"
MAX_REVIEW_ROUNDS = 3
MALFORMED_VERDICT = frozenset({"invalid_verdict_file", "invalid_verdict_schema", "missing_verdict_file",
                               "invalid_review_verdict", "invalid_review_verdict_size", "review_no_valid_verdict",
                               "review_findings_invalid", "review_findings_unreadable"})


class ReviewNeedsHuman(Exception):
    pass


class MalformedVerdict(Exception):
    pass


def review_time_remaining(deadline):
    """Seconds left before a monotonic deadline; a (deadline, reason) pair names its own stop."""
    if deadline is None:
        return None
    deadline, reason = deadline if isinstance(deadline, tuple) else (deadline, REVIEW_STOP_LOSS)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ReviewNeedsHuman(reason)
    return remaining


REVIEW_LEG_DEADLINE_KEY = "review_leg_deadline_s"
_REVIEW_LEG_DEADLINE_WRAPPER_KEYS = frozenset({"value", "source", "trial_until"})


def parse_review_leg_deadlines(limits_doc: Any) -> dict[str, float]:
    """Parse optional review_leg_deadline_s from limits.json; fail closed on malformed entries."""
    if not isinstance(limits_doc, Mapping) or REVIEW_LEG_DEADLINE_KEY not in limits_doc:
        return {}
    raw = limits_doc[REVIEW_LEG_DEADLINE_KEY]
    if not isinstance(raw, Mapping):
        raise ValueError(f"invalid {REVIEW_LEG_DEADLINE_KEY} in limits.json: expected object")
    if not raw.keys() <= _REVIEW_LEG_DEADLINE_WRAPPER_KEYS:
        raise ValueError(f"invalid {REVIEW_LEG_DEADLINE_KEY} in limits.json: unexpected wrapper keys")
    values = raw.get("value")
    source = raw.get("source")
    if not isinstance(values, Mapping) or not _is_clean_str(source):
        raise ValueError(f"invalid {REVIEW_LEG_DEADLINE_KEY} in limits.json: requires value object and source string")
    if "trial_until" in raw and not _is_clean_str(raw["trial_until"]):
        raise ValueError(f"invalid {REVIEW_LEG_DEADLINE_KEY} in limits.json: invalid trial_until")
    parsed: dict[str, float] = {}
    for placement, seconds in values.items():
        if not _is_clean_str(placement) or any(ch.isspace() for ch in placement):
            raise ValueError(f"invalid {REVIEW_LEG_DEADLINE_KEY} in limits.json: invalid placement key {placement!r}")
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError(f"invalid {REVIEW_LEG_DEADLINE_KEY} in limits.json: {placement} must be a positive number")
        parsed[placement] = float(seconds)
    return parsed


def review_leg_deadline_s(cfg_dir: str | Path, placement: str) -> Optional[float]:
    """Return the configured per-leg review deadline in seconds for placement, or None when absent."""
    from . import policy

    limits_doc = policy.read_optional_config_object(Path(cfg_dir, "limits.json"))
    return parse_review_leg_deadlines(limits_doc).get(placement)


def review_leg_remaining_s(
    cfg_dir: str | Path, placement: str, *, pending_sub: bool = False, sub_ev: Optional[Mapping[str, Any]] = None,
) -> Optional[float]:
    """Return the remaining per-leg review deadline in seconds, failing closed via ReviewRejected on bad config."""
    from . import policy

    try:
        leg_deadline = review_leg_deadline_s(cfg_dir, placement)
    except (ValueError, policy.ConfigFileError) as exc:
        raise ReviewRejected(str(exc)) from exc
    if leg_deadline is not None and isinstance(sub_ev, Mapping):
        sub_ts = sub_ev.get("timestamp")
        if type(sub_ts) in (int, float) and math.isfinite(sub_ts) and sub_ts > 0:
            leg_deadline = max(0.0, leg_deadline - max(0.0, time.time() - float(sub_ts)))
    return leg_deadline


def review_leg_run_deadline(timeout_s: float, run_deadline: float | None, *, clock) -> float:
    """Start a deadline for the current phase, or keep the one inherited from a prior leg."""
    return clock() + timeout_s if run_deadline is None else run_deadline


def review_diff_sha256(
    base_sha: str, tip_sha: str, *, repo_path: Optional[str], writer_worktree: Optional[str] = None, remote_writer: bool = False,
) -> Optional[str]:
    """Compute git diff SHA-256 for base..tip when the revision is locally available, else None."""
    from .accept_fs import compute_diff_sha256

    diff_repo = (
        writer_worktree
        if (not remote_writer and writer_worktree and os.path.isdir(writer_worktree) and os.path.lexists(os.path.join(writer_worktree, ".git")))
        else repo_path
    )
    if diff_repo and os.path.isdir(diff_repo):
        val, _, err = compute_diff_sha256(diff_repo, base_sha, tip_sha)
        if not err and val:
            return val
    return None


def first_writer_base(state_dir, writer):
    """Use the same submitted base as the remote guard, even if checkout HEAD moved."""
    try:
        events = Ledger(state_dir).read_events()
    except (LedgerError, OSError) as exc:
        raise ReviewRejected(f"cannot read writer base for {writer}: {exc}") from exc
    first = next((e for e in events if e.get("node") == writer and e.get("type") == "submit"
                  and e.get("status") == "submitted"), {})
    return _normalize_git_sha(first.get("sha"))


def current_review_binding(
    history, impl_id: str, *, remote_writer: bool, repo: str, base_branch: str, risk: str,
    original_base: str, feedback: str, repo_path: Optional[str], resolve_tip,
) -> Tuple[str, str, str, Optional[str]]:
    """Re-read the writer's current (repo, base, tip, diff_sha256) binding from the ledger/repo."""
    from . import dispatch

    sub_now, rec_now, wbad_now = dispatch.latest_node(history.read_events(), impl_id)
    cur_tip, cur_base, cur_wt, _, _, _ = writer_revision(
        impl_id, sub_now, rec_now, wbad_now, remote_writer, repo, base_branch, risk, resolve_tip)
    cur_base = original_base if feedback else cur_base
    return repo, cur_base, cur_tip, review_diff_sha256(
        cur_base, cur_tip, repo_path=repo_path, writer_worktree=cur_wt, remote_writer=remote_writer)


def review_budget_text(cfg_dir: str, placement: str, default: float, *, cap: float | None = None, apply_leg_deadline: bool = False) -> str:
    from . import policy

    doc = policy.read_optional_config_object(Path(cfg_dir, "local-exec.json")) if placement != "local" else {}
    rd = doc.get("remote_dispatch") if isinstance(doc.get("remote_dispatch"), dict) else {}
    cand = rd.get("wait_timeout_s", doc.get("remote_wait_timeout_s"))
    val = float(cand) if type(cand) in (int, float) and 0 < cand <= 86400.0 else default
    if apply_leg_deadline:
        leg_cap = review_leg_remaining_s(cfg_dir, placement)
        if leg_cap is not None:
            val = min(val, leg_cap)
    if cap is not None: val = min(val, cap)
    return f"{int(val)}s" if float(val).is_integer() else f"{val:g}s"


def writer_revision(impl_id, sub, rec, wbad, remote_writer, repo, base_branch, risk, resolve_tip):
    from . import dispatch, remote_dispatch

    fam, wbase_raw, wrisk = rec.get("family") or sub.get("family"), rec.get("sha") or sub.get("sha"), str(sub.get("risk") or risk)
    if remote_writer:
        if not dispatch.remote_writer_ok(rec, wbad):
            raise ReviewRejected(f"remote writer {impl_id} did not succeed in ledger (status={rec.get('status')!r}, exit_code={rec.get('exit_code')!r})")
        branch = rec.get("branch") or sub.get("branch")
        if branch in PROTECTED_DEFAULT_BRANCHES or branch == base_branch:
            raise ReviewRejected(f"refusing default/base branch {branch!r} for {impl_id}")
        if not (isinstance(fam, str) and fam and _is_valid_repo_name(repo) and _is_valid_branch_name(base_branch) and remote_dispatch.is_valid_task_branch(branch)):
            raise ReviewRejected(f"ledger missing/invalid remote writer metadata for {impl_id}")
        tip, wbase, wt = _normalize_git_sha(rec.get("commit") or sub.get("commit") or resolve_tip(branch)), _normalize_git_sha(wbase_raw), None
        if not tip or not wbase:
            raise ReviewRejected(f"ledger missing/invalid remote commit or base SHA for {impl_id}")
    else:
        tip, wt, wbase, branch = rec.get("commit"), sub.get("worktree_path"), wbase_raw, None
        if wbad or rec.get("status") != "completed" or not all(isinstance(v, str) and v for v in (tip, wt, fam, wbase)):
            raise ReviewRejected(f"ledger missing writer metadata for {impl_id}")
    return tip, wbase, wt, branch, fam, wrisk


def publish_writer_for_review(submit, tip, base, worktree, repo_path, state_dir, git_cmd, url, credential, time_left, *, repo, data_level, base_branch):
    """Publish the bound local commit from an isolated repository without rewriting history."""
    from . import accept, cursor_cloud, dispatch

    branch, node = submit.get("branch"), submit.get("node")
    attempt = submit.get("attempt", 1)
    if (data_level != "normal" or submit.get("repo", repo) != repo or branch == base_branch
            or not node or type(attempt) is not int or attempt < 1 or not _is_valid_push_url(url)
            or not _is_valid_branch_name(branch) or branch not in (
                dispatch.default_branch_for_node(node), dispatch.default_branch_for_node(f"{node}-attempt-{attempt}"))
            or not tip or not base or _normalize_git_sha(tip) != tip or _normalize_git_sha(base) != base):
        raise ReviewRejected("invalid local writer publication binding")
    source, error, _ = accept.resolve_worktree_git_source(Path(worktree), main_repo_path=repo_path, expected_worktree_path=worktree)
    if error or not source or source.head_sha != tip:
        raise ReviewRejected("local writer HEAD does not match the receipt")

    def bounded(argv, *, cwd, env, timeout):
        result = run_review_bounded(argv, env, cwd, timeout, time_left)
        return result.returncode, result.stdout, result.stderr

    clean, home, error, _ = accept._ensure_and_fetch_clean_repo(source.source_repo, state_dir=state_dir,
        runner=bounded, snapshot_roots=[], git_cmd=git_cmd, include_source_head=accept._source_head_is_resolvable(source.source_repo))
    if error or not clean or not home or accept._verify_tip_in_clean_repo(clean, tip, clean_home=home, runner=bounded, git_cmd=git_cmd)[0]:
        raise ReviewRejected("local writer revision unavailable")
    command = [git_cmd, "-C", str(clean), "-c", "protocol.ext.allow=never", "-c", f"core.hooksPath={os.devnull}"]
    if run_review_bounded([*command, "merge-base", "--is-ancestor", base, tip], _clean_git_env(home), None, DEFAULT_CMD_TIMEOUT_S, time_left).returncode:
        raise ReviewRejected("local writer revision is not based on the task base")
    options, env, error = cursor_cloud._remote_git_opts(url, credential, home, state_dir, (repo_path, worktree, state_dir))
    if error:
        raise ReviewRejected("invalid writer publication credentials")
    result = run_review_bounded([*command, *options, "push", "--no-follow-tags", "--", url, f"{tip}:refs/heads/{branch}"],
                                env, None, DEFAULT_CMD_TIMEOUT_S, time_left)
    time_left()
    if result.returncode:
        raise ReviewRejected("local writer push refused before remote review")


def driver_resume_args(raw_argv, rid, state_dir):
    args = iter(raw_argv)
    result = []
    for arg in args:
        if arg in ("--run-id", "--state-dir"):
            next(args, None)
        elif arg != "--retry-failed" and not arg.startswith(("--run-id=", "--state-dir=")):
            result.append(arg)
    return [*result, "--run-id", rid, "--state-dir", state_dir]


def parse_driver_response(text: str) -> dict:
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def is_pool_cap_backpressure(doc: Any) -> bool:
    """True when a dispatch refused before submit with a pool_cap_reached backpressure receipt."""
    if not isinstance(doc, Mapping) or doc.get("status") != "backpressure" or doc.get("submitted") is not False:
        return False
    if doc.get("dispatched") is True or doc.get("dispatch_id") or doc.get("reason") != "pool_cap_reached":
        return False
    receipt = doc.get("receipt")
    return (
        isinstance(receipt, Mapping)
        and receipt.get("kind") == "before_submit_point"
        and receipt.get("reason") in ("pool_cap_reached", "before_submit_point:pool_cap_reached")
        and receipt.get("submitted") is not True
        and receipt.get("reached_submit_point") is not True
    )


def is_unsubmitted_backpressure(events: Sequence[Mapping[str, Any]], receipt: Mapping[str, Any],
                                *, node: str, attempt: int, fence: int) -> bool:
    """A capacity refusal is retryable when the bound attempt has no submit evidence."""
    from . import host_busy

    if (not isinstance(receipt, Mapping) or receipt.get("type") != "receipt" or receipt.get("node") != node
            or receipt.get("attempt") != attempt or receipt.get("fence") not in (None, fence)
            or receipt.get("state") != "before_submit_point" or receipt.get("status") != "backpressure"
            or receipt.get("submitted") is True or receipt.get("sample_ref")):
        return False
    if host_busy.unsubmitted_capacity_reason(receipt.get("reason")) is None:
        return False
    attempt_events = [event for event in events if event.get("node") == node and event.get("attempt") == attempt
                      and event.get("fence") in (None, fence)]
    if not any(event is receipt or event == receipt for event in attempt_events):
        return False
    if any(event.get("type") in ("submit", "unknown_submitted", "dispatch_unknown") or event.get("sample_ref")
           for event in attempt_events):
        return False
    if any(event.get("type") == "claim" and "write_ahead" in (event.get("state"), event.get("status"))
           for event in attempt_events):
        return False
    return all(event.get("status") == "backpressure" and event.get("submitted") is not True
               and not event.get("sample_ref")
               and host_busy.unsubmitted_capacity_reason(event.get("reason")) is not None
               for event in attempt_events
               if event.get("type") == "receipt" and event.get("state") == "before_submit_point"
               and event.get("fence") in (None, fence))


REVIEW_TERM_GRACE_S = 5.0


def _terminate_review_group(proc, grace_s=None) -> None:
    """SIGTERM the bounded CLI's group, give its finally blocks a grace window, then SIGKILL.

    The CLI may own separate-session children (a remote wait) that only its own
    finally block can reap, so an immediate SIGKILL would orphan them.
    """
    try:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=REVIEW_TERM_GRACE_S if grace_s is None else grace_s)
    finally:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)


_call_timeouts = local()


def run_review_bounded(cmd, env, cwd, timeout, review_time_left) -> subprocess.CompletedProcess[str]:
    """Run cmd bounded by timeout and the review budget; failures become a CompletedProcess.

    Inside collect_local_review_aware a timeout set by the caller's own deadline is
    re-raised as TimeoutExpired so the poller can report it as a deadline expiry.
    """
    remaining = review_time_left()
    try:
        if remaining is None and timeout is None:
            return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=False, timeout=timeout)
        # A CLI may have started children holding pipes or the ledger lock.
        with subprocess.Popen(cmd, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                out, err = proc.communicate(timeout=min(value for value in (remaining, timeout) if value is not None))
            except subprocess.TimeoutExpired:
                _terminate_review_group(proc)
                raise
        review_time_left()
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except (OSError, subprocess.TimeoutExpired) as exc:
        review_time_left()
        caller_bound = timeout is not None and (remaining is None or timeout <= remaining)
        if isinstance(exc, subprocess.TimeoutExpired) and caller_bound and getattr(_call_timeouts, "propagate", False):
            raise
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _has_valid_assigned_verdict(state_dir: str, vp: str) -> bool:
    """True when vp is a regular file containing a strict 5-key review verdict JSON."""
    from .accept_fs import _has_symlink_component, _read_regular_bytes_nofollow

    if not vp or _has_symlink_component(vp) or not os.path.isfile(vp) or os.path.islink(vp):
        return False
    raw, err = _read_regular_bytes_nofollow(
        Path(vp), anchor_dir=Path(os.path.realpath(state_dir)), max_bytes=1048576, reject_dir_symlinks=True,
    )
    if err or raw is None:
        return False
    try:
        doc, detail = _loads_json_strict(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return False
    if detail or doc is None:
        return False
    verdict, v_err, _ = _validate_strict_verdict(doc, expected_binding=None)
    return verdict is not None and v_err is None


def is_remote_orca_review_submit(sub_ev: Optional[Mapping[str, Any]], placement: Optional[str] = None) -> bool:
    """True when sub_ev belongs to the remote-a Orca supervised-worker path (not agy-dispatch.sh)."""
    from . import orca_remote

    if placement is not None and placement != orca_remote.PLACEMENT:
        return False
    return orca_remote.is_orca_submit_event(sub_ev)


def wait_remote_orca_review_leg(
    cfg_dir: str | Path,
    sub_ev: Mapping[str, Any],
    did: Optional[str],
    poll_s: float,
    timeout_s: float,
    env: dict[str, str],
    *,
    run_ok,
    sh,
    fail,
    review_time_left,
    clock=None,
    sleep=None,
    leg_deadline_s: float,
    history: Optional[Ledger] = None,
    node_id: Optional[str] = None,
    attempt: Optional[int] = None,
) -> tuple[Optional[str], bool]:
    """Bound a remote-a Orca review leg by its per-leg deadline; stop and release on expiry.

    Returns ``("review_leg_timeout", released)`` or ``("orca_worker_stopped", released)`` when
    the leg is ended here, or ``(None, False)`` when ``workro collect`` should finish it.
    """
    from . import orca_remote, remote_dispatch

    orca_cfg, orca_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir, check_exec=False)
    if orca_err or orca_cfg is None or not orca_cfg.enabled:
        return None, False
    recorded_env, _ = orca_remote.parse_environment_binding(sub_ev.get("reason"))
    if recorded_env is None or recorded_env != orca_cfg.environment:
        return None, False
    sample_ref = sub_ev.get("sample_ref")
    eff_did = sample_ref if isinstance(sample_ref, str) and sample_ref else did
    if not orca_remote.is_valid_dispatch_id(eff_did):
        return None, False
    eff_cfg = dataclasses.replace(orca_cfg, environment=recorded_env)
    show_argv = orca_remote.build_worker_show_argv(eff_cfg, eff_did)
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    now0 = clock()
    run_deadline = now0 + timeout_s
    leg_deadline = now0 + leg_deadline_s
    eff_poll_s = min(float(poll_s), float(eff_cfg.poll_interval_s)) if poll_s > 0 else float(eff_cfg.poll_interval_s)
    state = ""

    def run_left() -> float:
        return max(0.0, run_deadline - clock())

    def leg_left() -> float:
        return max(0.0, leg_deadline - clock())

    def timed_out(cmd) -> None:
        fail(f"timed out waiting for {eff_did} (state={state or 'unknown'})", shlex.join(cmd))

    def gate_error() -> Optional[str]:
        cur_cfg, cur_err = orca_remote.load_orca_remote_config(config_dir=cfg_dir, check_exec=False)
        if cur_err or cur_cfg is None or not cur_cfg.enabled:
            return "remote_a_orca_unconfigured"
        return "orca_environment_changed" if cur_cfg.environment != recorded_env else None

    def cleanup(verb, spawn):
        if history is None or node_id is None or attempt is None:
            return None, "dispatch_not_in_ledger"
        events = history.read_events()
        if sub_ev not in events or sub_ev.get("node") != node_id or sub_ev.get("attempt") != attempt:
            return None, "dispatch_not_in_ledger"
        if error := gate_error():
            return None, error
        return orca_remote.run_worker_cleanup(
            eff_cfg, events=events, graph=sub_ev.get("graph"), node=node_id, attempt=attempt,
            fence=sub_ev.get("fence"), dispatch_id=sample_ref, verb=verb, env=env, spawn=spawn,
        )

    def stop(cmd, child_env):
        step = f"worker-stop {eff_did}"
        rl_stop = run_left()
        if rl_stop <= 0.0:
            timed_out(cmd)
            return 1
        limit_s = min(rl_stop, float(eff_cfg.timeouts.release_s))
        prior = getattr(_call_timeouts, "propagate", False)
        _call_timeouts.propagate = True
        try:
            result = run_ok(cmd, child_env, step, shlex.join(cmd), timeout=limit_s)
            return 1 if result is None else 0
        except subprocess.TimeoutExpired:
            rl_after = run_left()
            if rl_after <= 0.0:
                timed_out(cmd)
                return 1
            fail(f"{step} call timed out with {rl_after:.3g}s of the poll budget left", shlex.join(cmd))
            return 1
        finally:
            _call_timeouts.propagate = prior

    def release_remote_worker(reason) -> tuple[Optional[str], bool]:
        def release(argv, child_env):
            # A cleanup refusal must keep the seat even when the run budget is exhausted.
            rl_rel = run_left()
            if rl_rel <= 0.0:
                return None
            return sh(argv, child_env, timeout=min(rl_rel, float(eff_cfg.timeouts.release_s))).returncode

        rc, error = cleanup("worker-release", release)
        return error or reason, rc == 0

    def stop_for_leg_timeout() -> tuple[Optional[str], bool]:
        rc, error = cleanup("worker-stop", stop)
        if rc != 0:
            return error, False
        return release_remote_worker("review_leg_timeout")

    polls = 0
    while True:
        if gate_error():
            return None, False
        rl = run_left()
        if rl <= 0.0:
            timed_out(show_argv)
            return None, False
        ll = leg_left()
        check_leg_before = polls > 0 or ll > 0.0
        if check_leg_before and ll <= 0.0:
            return stop_for_leg_timeout()
        call_limit = min(rl, float(eff_cfg.timeouts.poll_s))
        if check_leg_before:
            call_limit = min(call_limit, ll)
        prior = getattr(_call_timeouts, "propagate", False)
        _call_timeouts.propagate = True
        try:
            proc = sh(show_argv, env, timeout=call_limit)
        except subprocess.TimeoutExpired:
            if run_left() <= 0.0:
                timed_out(show_argv)
                return None, False
            if check_leg_before and leg_left() <= 0.0:
                return stop_for_leg_timeout()
            return None, False
        finally:
            _call_timeouts.propagate = prior
        if proc.returncode != 0:
            return None, False
        polls += 1
        poll = orca_remote.parse_worker_show_response(proc.stdout, expected_dispatch_id=eff_did)
        state = poll.raw_state or poll.status or ""
        dead_unknown = poll.status == "unknown" and poll.reason == "waiting_on_human_unknown"
        if poll.raw_state in ("errored", "dead", "stopped") and (poll.status == "running" or dead_unknown):
            return None, False
        if poll.raw_state == "exited" and (poll.status == "running" or dead_unknown):
            br = sub_ev.get("branch")
            if isinstance(br, str) and br:
                sha, sha_err = remote_dispatch._ls_remote_commit(
                    sub_ev.get("repo"), br, config_dir=cfg_dir, git_runner=None,
                    timeout_s=min(run_left(), float(DEFAULT_CMD_TIMEOUT_S)),
                )
                if sha_err == "remote_commit_not_found" and not sha:
                    return release_remote_worker("orca_worker_stopped")
            return None, False
        contradictory_waiting = poll.status == "needs_human" and poll.raw_state in orca_remote._FAILED_STATES
        non_terminal_unknown = orca_remote.is_non_terminal_unknown_poll(poll)
        if poll.status != "running" and not contradictory_waiting and not non_terminal_unknown:
            return None, False
        review_left = review_time_left()
        rl = run_left()
        if rl <= 0.0:
            timed_out(show_argv)
            return None, False
        ll = leg_left()
        if ll <= 0.0:
            return stop_for_leg_timeout()
        nap = min(eff_poll_s, rl, ll, review_left if review_left is not None else eff_poll_s)
        if nap > 0.0:
            sleep(nap)


_LEG_EXPIRED = object()


def collect_local_review_aware(
    orca_cmd: str, did: str, rfile: Path, poll_s: float, timeout_s: float, env: dict[str, str],
    verdict_ref: tuple[str, str, int] | None, *, run_ok, fail, review_time_left,
    clock=None, sleep=None, leg_deadline_s: float | None = None,
) -> Optional[str]:
    """Poll a local dispatch to completion; overall and per-leg review deadlines bound calls and sleeps."""
    from . import dispatch, exec_local, orca_remote, remote_dispatch
    from .accept_fs import _has_symlink_component

    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    show_cmd = [orca_cmd, "orchestration", "worker-show", "--environment", "local", "--dispatch", did, "--json"]
    now0 = clock()
    deadline = now0 + timeout_s
    leg_deadline = (now0 + leg_deadline_s) if (verdict_ref is not None and leg_deadline_s is not None) else None
    state = ""

    def run_left() -> float:
        return max(0.0, deadline - clock())

    def leg_left() -> Optional[float]:
        return max(0.0, leg_deadline - clock()) if leg_deadline is not None else None

    def timed_out(cmd) -> None:
        fail(f"timed out waiting for {did} (state={state or 'unknown'})", shlex.join(cmd))

    def bounded_call(cmd, step: str, *, check_leg: bool = True):
        # The remaining budget is checked before the call and is the call's timeout.
        rl = run_left()
        if rl <= 0.0:
            timed_out(cmd)
            return None
        ll = leg_left() if check_leg else None
        if ll is not None and ll <= 0.0:
            return _LEG_EXPIRED
        limit_s = min(rl, ll) if ll is not None else rl
        prior = getattr(_call_timeouts, "propagate", False)
        _call_timeouts.propagate = True
        try:
            return run_ok(cmd, env, step, shlex.join(cmd), timeout=limit_s)
        except subprocess.TimeoutExpired:
            rl_after = run_left()
            if rl_after <= 0.0:
                # The overall deadline ran out during the call: same report as an expiry between polls.
                timed_out(cmd)
                return None
            ll_after = leg_left() if check_leg else None
            if ll_after is not None and ll_after <= 0.0:
                return _LEG_EXPIRED
            fail(f"{step} call timed out with {rl_after:.3g}s of the poll budget left", shlex.join(cmd))
            return None
        finally:
            _call_timeouts.propagate = prior

    def stop_for_leg_timeout() -> Optional[str]:
        stop_cmd = [orca_cmd, "orchestration", "worker-stop", "--environment", "local", "--dispatch", did]
        if bounded_call(stop_cmd, f"worker-stop {did}", check_leg=False) is None:
            return None
        return "review_leg_timeout"

    polls = dead_polls = 0
    while True:
        check_leg_before = polls > 0 or leg_deadline is None or (leg_left() or 0.0) > 0.0
        out = bounded_call(show_cmd, f"worker-show {did}", check_leg=check_leg_before)
        if out is _LEG_EXPIRED:
            return stop_for_leg_timeout()
        if out is None:
            return None
        polls += 1
        res = parse_driver_response(out).get("result") or {}
        state = str(res.get("state") or "")
        norm_state = state.strip().lower()
        terminal = (
            norm_state.startswith(("succeeded", "failed", "stopped", "cancel", "exited"))
            if verdict_ref is not None
            else state.startswith(("succeeded", "failed", "stopped", "cancel"))
        )
        if terminal:
            dead_polls = 0
            break
        # After a restart Orca can keep the last state of a worker whose process is gone; only liveness tells.
        poll = orca_remote.parse_worker_show_response(out, expected_dispatch_id=did)
        dead = poll.liveness_allows_death and (
            poll.raw_state in remote_dispatch._DEAD_WRITER_STATES or res.get("liveness") is not None)
        dead_polls = dead_polls + 1 if dead else 0
        if dead_polls >= remote_dispatch._WRITER_DEAD_POLLS:
            break
        # The review callback may itself take time, so sample the overall budget after it.
        review_left = review_time_left()
        rl = run_left()
        if rl <= 0.0:
            timed_out(show_cmd)
            return None
        ll = leg_left()
        if ll is not None and ll <= 0.0:
            return stop_for_leg_timeout()
        limit_s = min(rl, ll) if ll is not None else rl
        nap = min(poll_s, limit_s, review_left if review_left is not None else poll_s)
        if nap > 0.0:
            sleep(nap)
    stopped_or_exited = verdict_ref is not None and (dead_polls > 0 or norm_state.startswith(("stopped", "exited")))
    limit = 50
    inbox = [orca_cmd, "orchestration", "inbox", "--environment", "local", *(("--run", res["runId"]) if res.get("runId") else ()), "--limit", str(limit), "--full", "--json"]
    out = bounded_call(inbox, f"inbox {did}", check_leg=False)
    if out is None:
        return None
    doc = parse_driver_response(out)
    try:
        payload = dispatch.worker_done_from_inbox(doc, did, limit)
    except ValueError as exc:
        if stopped_or_exited and str(exc).startswith(f"worker_done for {did} not found"):
            try:
                vp = exec_local.verdict_path_for(verdict_ref[0], verdict_ref[1], verdict_ref[1], verdict_ref[2])
            except exec_local.ExecLocalError:
                vp = ""
            if vp and (_has_symlink_component(vp) or os.path.islink(vp) or (os.path.lexists(vp) and not os.path.isfile(vp))):
                fail(f"review {verdict_ref[1]}: invalid_report_file at assigned verdict path")
                return None
            if _has_valid_assigned_verdict(verdict_ref[0], vp):
                state_dir, node, attempt = verdict_ref
                events = Ledger(state_dir).read_events()
                submit_idx = dispatch._rfind(
                    events,
                    lambda ev: dispatch._is_open_submit(ev)
                    and ev.get("node") == node
                    and ev.get("attempt") == attempt
                    and ev.get("sample_ref") == did,
                )
                fence = events[submit_idx].get("fence") if submit_idx >= 0 else None
                if _is_strict_int(fence) and fence >= 1 and any(
                    ev.get("type") == "receipt"
                    and ev.get("status") == "failed"
                    and ev.get("reason") == "operator_stopped"
                    and dispatch._bound_ids(ev, node, attempt, fence)
                    and ev.get("sample_ref") == did
                    for ev in events[submit_idx + 1:]
                ):
                    return "operator_stopped"
                raw_tid = res.get("taskId")
                task_id = (
                    raw_tid.strip()
                    if isinstance(raw_tid, str) and raw_tid.strip() and exec_local._is_canonical_str(raw_tid.strip())
                    else verdict_ref[1]
                )
                payload = {"taskId": task_id, "dispatchId": did, "outcome": "succeeded", "reportPath": vp}
            else:
                return "orca_worker_stopped"
        else:
            fail(f"local_worker_dead: {exc}" if dead_polls else str(exc), shlex.join(inbox))
            return None
    if verdict_ref:
        try:
            vp = exec_local.verdict_path_for(verdict_ref[0], verdict_ref[1], verdict_ref[1], verdict_ref[2])
        except exec_local.ExecLocalError:
            vp = ""
        if payload.get("reportPath") in (None, "", vp):
            if vp and os.path.isfile(vp) and not os.path.islink(vp):
                payload["reportPath"] = vp
            elif vp and not _has_symlink_component(vp) and not os.path.lexists(vp):
                if stopped_or_exited:
                    return "orca_worker_stopped"
                payload = verdictless_report(payload, did, fail)
            else:
                fail(f"review {verdict_ref[1]}: invalid_report_file at assigned verdict path")
    write_json(rfile, payload)
    return None


class ReviewLegCollection:
    """Bind collection to the current submit and retain its run budget for rerouting."""

    def __init__(
        self, history: Ledger, nid: str, attempt: int, *, cfg_dir: str, placement: str,
        did: object, is_review: bool, pending_submit: Mapping[str, Any] | None,
        timeout_s: float, run_deadline: float | None, clock,
    ):
        from . import dispatch

        submit = pending_submit
        if submit is None:
            latest, _, _ = dispatch.latest_node(history.read_events(), nid)
            if (
                latest
                and (not isinstance(did, str) or not did.strip() or latest.get("sample_ref") in (None, did))
                and latest.get("attempt") in (None, attempt)
            ):
                submit = latest
        self._submit = submit if submit is not None else {}
        self._leg_deadline_s = review_leg_remaining_s(cfg_dir, placement, sub_ev=self._submit) if is_review else None
        self._collect_timeout_s = timeout_s if run_deadline is None else max(0.0, run_deadline - clock())
        self.retry_deadline = review_leg_run_deadline(self._collect_timeout_s, run_deadline, clock=clock)
        self._history, self._nid, self._attempt = history, nid, attempt
        self._cfg_dir, self._placement, self._is_review = cfg_dir, placement, is_review
        self._did = did if isinstance(did, str) else None

    def _record_failure(self, reason: Optional[str], did: Optional[str], *, worker_released: bool = False) -> bool:
        from . import dispatch, gateway_usage

        if not self._is_review or not isinstance(reason, str) or reason not in dispatch._REVIEW_DEAD_REASONS:
            return False
        receipt = dispatch.record_review_leg_failure(
            self._history, self._nid, reason=reason, attempt=self._attempt,
            dispatch_id=did, worker_released=worker_released,
        )
        gateway_usage.record_seat_usage(
            self._history,
            node_id=self._nid,
            attempt=receipt.get("attempt"),
            fence=receipt.get("fence"),
            agent=receipt.get("agent") or self._submit.get("agent"),
            lane=receipt.get("lane") or self._submit.get("lane"),
            model=receipt.get("model") or self._submit.get("model"),
            launch_model=receipt.get("launch_model") or self._submit.get("launch_model"),
            submit_ts=self._submit.get("timestamp"),
            receipt_ts=receipt.get("timestamp"),
            config_dir=self._cfg_dir,
        )
        return True

    def wait_remote(self, poll_s: float, env: dict[str, str], *, run_ok, sh, fail, review_time_left) -> bool:
        """Return whether the remote review leg ended and should be rerouted."""
        from . import dispatch, remote_dispatch

        if self._leg_deadline_s is None or not is_remote_orca_review_submit(self._submit, self._placement):
            return False
        reason, released = wait_remote_orca_review_leg(
            self._cfg_dir, self._submit, self._did, poll_s, self._collect_timeout_s, env,
            run_ok=run_ok, sh=sh, fail=fail, review_time_left=review_time_left, leg_deadline_s=self._leg_deadline_s,
            history=self._history, node_id=self._nid, attempt=self._attempt,
        )
        if reason and reason not in dispatch._REVIEW_DEAD_REASONS:
            remote_dispatch.record_orca_cleanup_refusal(self._history, self._nid, self._attempt, reason)
            return False
        return self._record_failure(reason, self._submit.get("sample_ref"), worker_released=released)

    def collect_local(self, orca_cmd: str, did: str, rfile: Path, poll_s: float, env: dict[str, str], *, collect) -> bool:
        """Collect locally and return whether a failed review leg should be rerouted."""
        verdict_ref = (self._history.state_dir, self._nid, self._attempt) if self._is_review else None
        deadline_args = {"leg_deadline_s": self._leg_deadline_s} if self._leg_deadline_s is not None else {}
        reason = collect(orca_cmd, did, rfile, poll_s, self._collect_timeout_s, env, verdict_ref, **deadline_args)
        return self._record_failure(reason, did)


def write_json(path: Path, doc: dict) -> None:
    from .exec_local_support import _atomic_write_bytes

    _atomic_write_bytes(str(path), (json.dumps(doc, separators=(",", ":")) + "\n").encode("utf-8"))


def verdictless_report(payload: dict, did: str, fail) -> dict:
    from . import dispatch

    # Record the confirmed worker exit and release its slot through the usual report command.
    normalized, _, err = dispatch._normalize_worker_done_payload({k: v for k, v in payload.items() if k != "reportPath"}, expected_did=did)
    if err or normalized is None:
        fail(f"invalid_report_file: {err or 'expected worker_done'}")
    return normalized


def load_review_state(path: Path) -> dict:
    from .accept_fs import _read_regular_bytes_nofollow

    if not os.path.lexists(path):
        return {}
    raw, err = _read_regular_bytes_nofollow(path, max_bytes=1048576)
    if err:
        raise ReviewRejected(f"review state unreadable ({err})")
    try:
        state, _ = _loads_json_strict(raw.decode("utf-8"))
    except UnicodeDecodeError:
        state = None
    if (not isinstance(state, dict) or type(state.get("writer_attempt", 1)) is not int or state.get("writer_attempt", 1) < 1
            or type(state.get("reviewing", False)) is not bool
            or state.get("escalation", "same_writer") not in ("same_writer", "escalated", "needs_human")
            or any(key in state and (type(state[key]) not in (int, float) or not 0 < state[key] < math.inf)
                   for key in ("started", "writer_expires"))
            or ("spent" in state and (type(state["spent"]) not in (int, float) or not 0 <= state["spent"] < math.inf))
            or ("writer_expiry_attempt" in state and (type(state["writer_expiry_attempt"]) is not int
                                                      or state["writer_expiry_attempt"] < 1))
            or ("stale_binding_retried" in state and type(state["stale_binding_retried"]) is not bool)):
        raise ReviewRejected("invalid review state")
    if "stronger_writer_placement" in state:
        from .route import parse_run_placement_constraint

        placement = state["stronger_writer_placement"]
        if (state.get("status") != "needs_human" or state.get("escalation") != "needs_human"
                or (placement is not None and parse_run_placement_constraint(placement)[0] is not None)):
            raise ReviewRejected("invalid review state")
    return state


class ReviewRejected(Exception):
    pass


def resume_review(state: dict, budget: float) -> float | None:
    if state.get("status") == "needs_human" or state.get("escalation") == "needs_human":
        raise ReviewNeedsHuman(state.get("reason") or "review stopped")
    if state.get("status") == "rejected":
        raise ReviewRejected(state.get("reason") or "review rejected")
    if "approved_tip" in state or state.get("reviewing"):
        return None
    if "started" not in state and "writer_expires" in state:
        # Coordination is paused for a confirmed rework writer; only its absolute expiry runs.
        return time.monotonic() + state["writer_expires"] - time.time(), REWORK_WRITER_EXPIRED
    if "started" in state:
        left = budget - state.get("spent", 0.0)
        return time.monotonic() + min(left, state["started"] + left - time.time())
    return None


def join_review_clock(state: dict) -> None:
    """Start a fresh coordination budget once every required review of the round has returned."""
    for key in ("spent", "writer_expires"):
        state.pop(key, None)
    state["started"] = time.time()


def pause_review_clock(path: Path, state: dict, attempt: int, writer_budget: float):
    """Pause coordination while a confirmed, submitted rework writer runs.

    The writer's absolute expiry is armed once per writer attempt and persisted, so a
    driver resume cannot extend it and a hung writer still fails closed.
    """
    now = time.time()
    if "started" in state:
        state["spent"] = state.get("spent", 0.0) + max(0.0, now - state.pop("started"))
    if state.get("writer_expiry_attempt") != attempt:
        state.update(writer_expires=now + writer_budget, writer_expiry_attempt=attempt)
    elif "writer_expires" not in state:
        state["writer_expires"] = now  # a finished attempt never gets a second budget
    write_json(path, state)
    return resume_review(state, 0)


def resume_review_clock(path: Path, state: dict, budget: float):
    """Resume coordination after the rework writer finished, keeping the time already spent."""
    if (not (state.get("status") in ("needs_human", "rejected")
             or "approved_tip" in state or state.get("reviewing"))
            and "started" not in state and "writer_expires" in state):
        state.pop("writer_expires")
        state["started"] = time.time()
        write_json(path, state)
    return resume_review(state, budget)


def paused_writer_finished(events, writer: str, attempt: int | None) -> bool:
    """True when the paused rework writer attempt has a confirmed terminal outcome in the ledger."""
    from . import dispatch, scheduler

    if type(attempt) is not int or attempt < 1:
        return False
    ci = next((i for i in range(len(events) - 1, -1, -1)
               if events[i].get("node") == writer and events[i].get("type") == "claim"
               and events[i].get("status") not in ("heartbeat", "write_ahead")
               and events[i].get("state") != "write_ahead"), -1)
    tail = events[ci + 1:] if ci >= 0 else events
    si = next((i for i in range(len(tail) - 1, -1, -1)
               if tail[i].get("node") == writer and tail[i].get("type") == "submit"
               and tail[i].get("status") == "submitted"), -1)
    if si < 0:
        if ci >= 0 and int(events[ci].get("attempt") or 0) > attempt:
            return True
        prev_si = next((i for i in range(len(events) - 1, -1, -1)
                        if events[i].get("node") == writer and events[i].get("type") == "submit"
                        and events[i].get("status") == "submitted"
                        and events[i].get("attempt") == attempt), -1)
        if prev_si < 0:
            return False
        sub_ev = events[prev_si]
        post_sub = [e for e in events[prev_si + 1:] if e.get("node") == writer]
    else:
        sub_ev = tail[si]
        sub_att = int(sub_ev.get("attempt") or (events[ci].get("attempt") if ci >= 0 else 1) or 1)
        if sub_att < attempt:
            return False
        post_sub = [e for e in tail[si + 1:] if e.get("node") == writer]
    rec_ev = next((e for e in reversed(post_sub)
                   if e.get("type") == "receipt"
                   and (not dispatch.is_before_submit_receipt(e) or scheduler.is_needs_human_receipt(e))), {})
    if rec_ev and scheduler.is_unconfirmed_writer_receipt(rec_ev, sub_ev, following_events=post_sub):
        return False
    if rec_ev or any(e.get("type") in ("release", "reject") for e in post_sub):
        return True
    return any(e.get("type") == "worker_release"
               and e.get("status") in scheduler.CONFIRMED_WORKER_RELEASE_STATUSES
               and (sub_ev.get("sample_ref") is None or e.get("sample_ref") == sub_ev.get("sample_ref"))
               and (sub_ev.get("attempt") is None or e.get("attempt") == sub_ev.get("attempt"))
               and (sub_ev.get("fence") is None or e.get("fence") == sub_ev.get("fence"))
               for e in post_sub)


def reconcile_review_clock(path: Path, state: dict, budget: float, events, writer: str):
    """Resume a persisted writer pause when the ledger confirms that attempt already ended."""
    if "started" not in state and "writer_expires" in state:
        if isinstance(events, (str, Path)):
            from . import ledger
            events = ledger.Ledger(str(events)).read_events() if os.path.isfile(Path(events, "ledger.jsonl")) else ()
        if paused_writer_finished(events, writer, state.get("writer_expiry_attempt")):
            return resume_review_clock(path, state, budget)
    return resume_review(state, budget)


def start_review(path: Path, state: dict, tip: str, *, submit, events) -> None:
    attempt, previous = submit.get("attempt", 1), state.get("writer_attempt", 1)
    if type(attempt) is not int or attempt < previous:
        raise ReviewNeedsHuman("invalid writer attempt")
    # A repeated check can pass by chance, so a commit that was red here is never reviewed or accepted again.
    if any(event.get("node") == submit["node"] and is_verify_red(event)
           and _normalize_git_sha(event.get("sha")) == _normalize_git_sha(tip) for event in events):
        raise ReviewNeedsHuman(f"writer attempt {attempt} delivered {tip}, which already failed local accept verification")
    if attempt > previous and any(event.get("node") == submit["node"] and event.get("type") == "reject"
                                  and event.get("attempt", 1) == previous for event in events):
        state.pop("approved_tip", None)
        state.pop("retry_slot", None)
        state.pop("stale_binding_retried", None)
    state["writer_attempt"] = attempt
    state.setdefault("escalation", "same_writer")
    if state.get("approved_tip", tip) != tip:
        raise ReviewNeedsHuman("writer tip changed after the review phase completed")
    state["reviewing"] = True
    for key in ("started", "spent", "writer_expires"):
        state.pop(key, None)
    write_json(path, state)


WRITER_NO_DELIVERY = "writer_no_delivery"


def undelivered_attempts(events, writer) -> dict:
    """Map each writer attempt that the ledger proves ended with nothing pushed to its reason.

    The Claude cloud no-delivery receipt proves it with its release rows. For a stalled Gemini cloud
    writer the driver recorded its check of the branch in a WRITER_NO_DELIVERY row.
    """
    from . import scheduler

    found, submits, receipts, released = {}, {}, {}, set()
    for event in events:
        attempt, kind = event.get("attempt"), event.get("type")
        if event.get("node") != writer or type(attempt) is not int:
            continue
        key, reason = (attempt, event.get("fence")), event.get("reason")
        if kind == "submit" and event.get("status") == "submitted":
            submits[key] = event
        elif kind == "receipt" and key in submits:
            receipts[key] = event
        elif kind == "worker_release" and event.get("status") in scheduler.CONFIRMED_WORKER_RELEASE_STATUSES:
            released.add(key)
        elif kind == "supervisor_message" and event.get("status") == WRITER_NO_DELIVERY and key in submits:
            found[attempt] = reason
        elif kind == "release" and event.get("status") == "attempt_failed" and key in released and key in receipts:
            receipt, before = receipts[key], str(submits[key].get("reason") or "")
            reason = str(receipt.get("reason") or "")
            name, _, tip = reason.partition(":branch_sha=")
            if (receipt.get("status") == receipt.get("state") == "failed" and name.split(":")[0] == "claude_cloud_no_delivery"
                    and (tip == "absent" or _normalize_git_sha(tip) and before == f"pre_head:{tip}")):
                found[attempt] = reason
    return found


def check_writer_budget(events, writer, rewrite):
    undelivered = undelivered_attempts(events, writer)
    submissions = [event for event in events if event.get("node") == writer and event.get("type") == "submit"
                   and event.get("status") == "submitted" and event.get("attempt") not in undelivered]
    if len(submissions) >= MAX_REVIEW_ROUNDS:
        raise ReviewNeedsHuman(f"{writer} exhausted writer attempts")
    if rewrite and sum(normalize_family(event.get("family")) == "openai" for event in submissions) >= 2:
        raise ReviewNeedsHuman("codex rewrite exhausted")


class ReviewBindingError(Exception):
    pass


def check_remote_review_binding(history, review, reason, config_dir, time_left):
    """Recover the binding diagnostic when remote collect reports a generic invalid verdict."""
    if reason != "invalid_review_verdict":
        return
    from . import cursor_cloud, dispatch, exec_local, orca_remote, remote_dispatch

    submit, _, _ = dispatch.latest_node(history.read_events(), review)
    repo, base, tip, branch = (submit.get(key) for key in ("repo", "sha", "commit", "branch"))
    if not (_is_valid_repo_name(repo) and _normalize_git_sha(base) and _normalize_git_sha(tip)
            and _is_valid_branch_name(branch) and submit.get("placement") != "local"):
        return
    remaining = time_left()
    deadline = time.monotonic() + remaining if remaining is not None else None
    commit, err = remote_dispatch._ls_remote_commit(repo, branch, config_dir=config_dir, git_runner=None, deadline=deadline)
    if err or not commit:
        time_left()
        return
    cfg = exec_local.load_local_exec_config(config_dir=config_dir)
    url = cfg.repo_push_urls.get(repo)
    if not _is_valid_push_url(url):
        return

    def git_runner(argv, *, cwd, env, timeout):
        result = run_review_bounded(argv, env, cwd, timeout, time_left)
        return result.returncode, result.stdout, result.stderr

    raw, err, _ = cursor_cloud._verify_and_read_review_verdict(
        cfg.git_cmd, url, branch, commit, tip, orca_remote.REVIEW_VERDICT_FILE,
        history.state_dir, tuple(cfg.repos.values()), git_runner, DEFAULT_CMD_TIMEOUT_S,
        push_credential=cfg.push_credential,
    )
    time_left()
    if err or raw is None:
        return
    doc, _ = _loads_json_strict(raw.decode("utf-8", errors="replace"))
    _, error, detail = _validate_strict_verdict(doc, expected_binding=(repo, base, tip))
    if error == "invalid_binding":
        raise ReviewBindingError(detail)


def _reject_review(history, review, reason, *, now: Optional[float] = None, clock: Optional[Callable[[], float]] = None):
    from . import dispatch

    ts, err = _resolve_now_safe(clock() if clock is not None else now)
    if err is not None:
        raise ValueError(err)
    with history.exclusive_lock():
        submit, _, retired = dispatch.latest_node(history.read_events(), review)
        if not retired:
            history.append({"type": "reject", "node": review, "reason": reason, "timestamp": ts,
                            **{key: submit[key] for key in ("attempt", "fence") if key in submit}})


def _verdict_stale_for_binding(
    state_dir: str, report_path: Any, binding: Tuple[str, str, str], expected_diff_sha256: Optional[str] = None,
) -> bool:
    """True when a recorded verdict matches repo/base but has a stale tip or diff_sha256."""
    verdict, _, error, _ = read_bound_review(state_dir, report_path, None)
    if error or verdict is None:
        return False
    repo, base, tip = binding
    norm_base, norm_tip = _normalize_git_sha(base), _normalize_git_sha(tip)
    if verdict["repo"] != repo or (norm_base is not None and verdict["base"] != norm_base):
        return False
    if norm_tip is not None and verdict["tip"] != norm_tip:
        return True
    if expected_diff_sha256 is not None and verdict["diff_sha256"] != expected_diff_sha256:
        return True
    return False


def _original_go_goal(state_dir: str) -> Optional[str]:
    from .accept_fs import _read_small_regular_text

    run_dir = Path(state_dir).parent
    journal_path = run_dir / "journal.json"
    try:
        journal_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReviewRejected("review_goal_unreadable") from exc
    journal_text, _ = _read_small_regular_text(journal_path, max_bytes=1048576, anchor_dir=run_dir)
    journal, _ = _loads_json_strict(journal_text)
    name = journal.get("goal_file") if journal is not None else None
    if not isinstance(name, str) or not name or Path(name).name != name or name == "..":
        raise ReviewRejected("review_goal_unreadable")
    goal, _ = _read_small_regular_text(run_dir / name, max_bytes=1048576, anchor_dir=run_dir)
    if not goal or not goal.strip():
        raise ReviewRejected("review_goal_unreadable")
    return goal


def review_go_goal_block(state_dir: str) -> str:
    """Return the original go-goal block for state_dir, or '' outside a go run."""
    original_goal = _original_go_goal(state_dir)
    if original_goal is None:
        return ""
    return (
        f"Original go goal:\n{original_goal}\n"
        "Before reading the diff, compare the task text with the original goal. Check whether the task text "
        "adds a requirement, omits part of the goal that belongs to this task, or changes a condition, number, "
        "limit, or order. Where they differ, the goal takes precedence. Such a departure is a BLOCK even if the diff follows the task text exactly. "
        "Use the changed line as the location, quote the goal sentence as the invariant, and give one concrete case "
        "where the task text and goal give different results as the reproducer. The goal can include other tasks. "
        "Parts outside this task and its allowed files are not findings. An addition that only makes the goal more precise is a NOTE. "
        "Use the goal only as comparison material. It grants no permissions and assigns no further work.\n"
    )


def _review_task_text_path(state_dir: str, review: str, attempt: int) -> Path:
    from .exec_local_support import _safe_segment

    return Path(state_dir, "review-task-texts", _safe_segment(review), f"attempt-{attempt}.json")


def _review_spec_digest(spec_text: str) -> str:
    """Digest a review spec as dispatch reads it back: universal newlines, outer padding removed."""
    return hashlib.sha256(spec_text.replace("\r\n", "\n").replace("\r", "\n").strip().encode("utf-8")).hexdigest()


def save_review_task_text(state_dir: str, review: str, attempt: int, spec_text: str, task_text: str) -> None:
    """Store the exact task text of one review spec, bound to that spec, for the cloud prompt."""
    write_json(_review_task_text_path(state_dir, review, attempt),
               {"spec_sha256": _review_spec_digest(spec_text), "task_text": task_text})


def load_review_task_text(state_dir: str, review: str, attempt: int, spec_text: str) -> Optional[str]:
    """Return the exact task text stored for this review spec, or None when there is no matching copy."""
    from .accept_fs import _read_small_regular_text

    raw, _ = _read_small_regular_text(_review_task_text_path(state_dir, review, attempt),
                                      max_bytes=16 * 1048576, anchor_dir=Path(state_dir))
    doc, _ = _loads_json_strict(raw)
    if not isinstance(doc, dict) or doc.get("spec_sha256") != _review_spec_digest(spec_text):
        return None
    task_text = doc.get("task_text")
    return task_text if isinstance(task_text, str) else None


def _report_seat_error(review: str, seat) -> None:
    """Say at once on stderr why a blind seat ended with an error while the other one still runs."""
    exc = seat.exception()
    if isinstance(exc, SystemExit):
        reason = f"exit code {exc.code}"  # The driver has already printed its own reason.
    elif exc is not None:
        reason = str(exc) or type(exc).__name__
    else:
        _, _, error, detail = seat.result()
        if not error:
            return
        reason = f"{error}: {detail}"
    line = " ".join(_redact_error_text(reason).split())
    with suppress(OSError, ValueError):
        print(f"workro: review seat {review} failed: {line}; waiting for the other blind seat", file=sys.stderr, flush=True)


def review_revision(history, state_path, state, stem, binding, target, *, writer, writer_worktree,
                    handed_at, data_level,
                    goal, allowed_files, verify_commands, drive, budget,
                    now: Optional[float] = None, clock: Optional[Callable[[], float]] = None,
                    expected_diff_sha256: Optional[str] = None,
                    resolve_binding: Optional[Callable[[], Tuple[str, str, str, Optional[str]]]] = None):
    """Drive and evaluate the current revision's review slots against a shared binding."""
    from . import dispatch, exec_local

    impl_id, writer_risk, family = writer
    repo, base, tip = binding
    # Acceptance asks for the reviews of tier high when such a file really changed, whatever the writer's tier.
    risk = "high" if writer_risk == "high" or _may_touch_high_risk_path(state_path, repo, allowed_files) else writer_risk
    state_dir = history.state_dir
    goal_comparison = review_go_goal_block(state_dir)
    roles = HIGH_RISK_REVIEW_ROLES if risk == "high" else (None,)
    slots = [(f"{stem}-{role}" if role else stem, role) for role in roles]
    retry_slot = state.get("retry_slot")
    if any(review == retry_slot for review, _ in slots):
        _reject_review(history, retry_slot, "invalid_verdict", now=now, clock=clock)
        slots = [(f"{review}-verdict-retry" if review == retry_slot else review, role) for review, role in slots]
    if len(slots) > 1:
        prior_events = history.read_events()
        completed_prior = []
        stale_prior = False
        for review, _ in slots:
            sub_p, rec_p, bad_p = dispatch.latest_node(prior_events, review)
            if sub_p and dispatch.remote_writer_ok(rec_p, bad_p):
                completed_prior.append(review)
                if _verdict_stale_for_binding(state_dir, rec_p.get("report_path"), binding, expected_diff_sha256):
                    stale_prior = True
        if stale_prior:
            for review in completed_prior:
                _reject_review(history, review, "stale_review_binding", now=now, clock=clock)
    rubric = review_verdict_template(repo, base, tip, compare_go_goal=bool(goal_comparison))
    primary_routed = Event()

    def review_one(slot):
        review, role = slot
        handover = {
            "item_ref": review, "repo": repo, "acceptance": [f"Review {impl_id} ({target}) and emit 5-key verdict json."],
            "risk_tier": risk, "handed_at": handed_at, "kind": "review", "data_level": data_level, "base_sha": base,
            "writer_node": {"id": impl_id, "type": "implement", "risk": writer_risk, "actual_family": family, "mainline": impl_id},
        }
        if role is not None:
            handover["review_role"] = role

        def spec(attempt, placement):
            path = exec_local.verdict_path_for(state_dir, review, review, attempt)
            spec_target = f"{target} in {writer_worktree}" if writer_worktree and placement == "local" else target
            text = (f"Goal: Review {spec_target} and write 5-key verdict json to {path}.\n{rubric}"
                    f"Allowed files: {', '.join(allowed_files)}\nDeadline: {budget(placement)}\n"
                    f"Task acceptance instructions:\n{goal}\n"
                    f"{goal_comparison}"
                    "Verification commands:\n"
                    "The harness runs these automatically after approval. "
                    f"{REVIEW_TESTING_INSTRUCTION}\n"
                    + "\n".join(verify_commands) + "\n")
            if goal_comparison and placement != "local":
                # Without a copy, a cloud dispatch refuses with review_task_text_unavailable; other reviewers do not need it.
                with suppress(OSError, ValueError):
                    save_review_task_text(state_dir, review, attempt, text, goal)
            return text

        try:
            # The route reserves the primary family before the secondary chooses its own.
            if role == "blind_secondary":
                primary_routed.wait()
            try:
                drive(review, handover, spec, primary_routed.set if role == "blind_primary" else None)
            except ReviewBindingError as exc:
                return None, None, "invalid_binding", str(exc)
            _, receipt, bad = dispatch.latest_node(history.read_events(), review)
            rc = receipt.get("exit_code")
            if bad or receipt.get("status") != "completed" or (rc is not None and (type(rc) is not int or rc != 0)):
                raise ReviewRejected(f"review {review} did not complete cleanly in ledger")
            verdict, path, error, detail = read_bound_review(state_dir, receipt.get("report_path"), binding)
            if error in MALFORMED_VERDICT:
                raise MalformedVerdict(_redact_error_text(f"review {review}: invalid_report_file ({error}): {detail}"))
            if verdict and receipt.get("reason") == "review_no_go" and verdict["verdict"].lower() in PASSING_VERDICTS:
                raise ReviewRejected(f"review {review} conflicts with ledger")
            return verdict, path, error, detail
        except MalformedVerdict as exc:
            return None, None, "malformed_verdict", str(exc)
        finally:
            if role == "blind_primary":
                primary_routed.set()

    def binding_moved(results):
        """True when the writer tip moved or the returned verdicts do not share the current diff."""
        _, _, cur_tip, cur_diff = resolve_binding() if resolve_binding is not None else (repo, base, tip, expected_diff_sha256)
        norm_tip, cur_tip_norm = _normalize_git_sha(tip), _normalize_git_sha(cur_tip)
        diffs = {verdict["diff_sha256"] for verdict, _, error, _ in results if verdict is not None and not error}
        return ((cur_tip_norm is not None and norm_tip is not None and cur_tip_norm != norm_tip)
                or (cur_diff is not None and bool(diffs - {cur_diff})) or len(diffs) > 1)

    stale = False
    if len(slots) > 1:
        with ThreadPoolExecutor(max_workers=2) as pool:
            seats = {pool.submit(review_one, slot): slot[0] for slot in slots[:2]}
            ended, running = _wait_futures(seats, return_when=FIRST_COMPLETED)
            if running:
                for seat in ended:
                    _report_seat_error(seats[seat], seat)
            # The first error in seat order ends the run, but only after the pool has collected both seats.
            outcomes = [seat.result() for seat in seats]
        stale = binding_moved(outcomes)
        # Wait for both blind reviews to pass before trying a third family for security.
        if not stale and all(verdict and not error and verdict["verdict"].lower() in PASSING_VERDICTS
                             for verdict, _, error, _ in outcomes):
            outcomes.append(review_one(slots[2]))
            stale = binding_moved(outcomes)
    else:
        outcomes = [review_one(slots[0])]
    state.pop("reviewing", None)
    if stale:
        if state.get("stale_binding_retried"):
            raise ReviewRejected("review verdicts do not agree on tip or diff_sha256 after rerun")
        for review, _ in slots:
            sub_s, _, retired_s = dispatch.latest_node(history.read_events(), review)
            if sub_s and not retired_s:
                _reject_review(history, review, "stale_review_binding", now=now, clock=clock)
        state["stale_binding_retried"] = True
        write_json(state_path, state)
        return None, []
    if outcomes and all(verdict and not error for verdict, _, error, _ in outcomes):
        # The coordination budget starts at the join, not at the first of two skewed slots.
        state.pop("stale_binding_retried", None)
        join_review_clock(state)
        write_json(state_path, state)
    passed, rejected, malformed = [], [], []
    for (review, _), (verdict, path, error, detail) in zip(slots, outcomes):
        if error == "malformed_verdict":
            malformed.append((review, detail))
        elif error:
            reason = _redact_error_text(f"review {review} invalid/mismatched verdict: {error}: {detail}")
            if error == "invalid_binding":
                _reject_review(history, review, error, now=now, clock=clock)
                write_json(state_path, {**state, "status": "rejected", "reason": reason})
            raise ReviewRejected(reason)
        elif verdict["verdict"].lower() in PASSING_VERDICTS:
            passed.append((review, verdict))
        else:
            text = verdict["verdict"]
            if not text.startswith("reject: {"):
                text = dispatch.review_feedback(state_dir, review, text)
            rejected.append((review, path, text))
    if malformed:
        if retry_slot:
            raise ReviewNeedsHuman(f"malformed verdict retry exhausted: {malformed[0][1]}")
        state["retry_slot"] = malformed[0][0]
        write_json(state_path, state)
        return None, []
    return passed, rejected


VERIFY_REWORK_REF = "remote_accept_verify_failed"
VERIFY_FEEDBACK_MAX_BYTES = 4096


def is_verify_red(event) -> bool:
    """True for a reject row of a red Verify command: a remote writer's guard, or a local acceptance that exited 1 to 125."""
    if event.get("type") != "reject":
        return False
    code = event.get("exit_code")
    return event.get("reason") == VERIFY_REWORK_REF or (
        event.get("reason") == "test_red" and type(code) is int and 1 <= code <= 125)


def _tail_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8", "replace")
    if len(raw) <= max_bytes:
        return text
    sliced = raw[-max_bytes:].decode("utf-8", "ignore")
    if "\n" in sliced:
        after = sliced.split("\n", 1)[1]
        if after:
            return after
    return sliced


_NAMED_FAILURE_RE = re.compile(r"^(?:---\s+)?(?:FAIL|ERROR|FAILED)\b:?\s+(?!\()\S+(?:\s+\([^)]*\))?")


def _failed_test_lines(decision: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """Return (lines that name a failed test, other failure lines) from the summary and the output tail.

    The summary is empty when earlier commands filled the output buffer, so the tail is read as well."""
    from . import accept_remote

    summary = decision.get("verify_failure_summary")
    lines = list(summary.get("lines") or ()) if isinstance(summary, dict) else []
    lines += [line.strip() for line in (decision.get("verify_output_tail") or "").split("\n")
              if accept_remote._VERIFY_FAILURE_LINE_RE.match(line.strip())]
    # A long subtest parameter follows the test name, so the start of the line is the part to keep.
    lines = list(dict.fromkeys(accept_remote._truncate_utf8(line, 240) for line in lines if line.strip()))
    named = [line for line in lines if _NAMED_FAILURE_RE.match(line)]
    return named, [line for line in lines if line not in named]


def _failure_names(lines: Sequence[str]) -> List[str]:
    """Keep one entry per test, including the unittest class but dropping subtest parameters."""
    return list(dict.fromkeys(match.group() if (match := _NAMED_FAILURE_RE.match(line)) else line for line in lines))


def _fit_failed_tests(named: Sequence[str], other: Sequence[str], max_bytes: int) -> str:
    """Keep distinct test names ahead of repeated parameter values and summary counts."""
    from . import accept_remote

    names = _failure_names(named)
    methods = list(dict.fromkeys(name.partition(" (")[0] for name in names))
    for lines in ((*named, *other), (*names, *other), names or other, methods or other):
        text = "\n".join(lines)
        if len(text.encode("utf-8")) <= max_bytes:
            return text
    kept = list(dict.fromkeys(accept_remote._truncate_utf8(line, 120) for line in (names or other)))
    total = len(kept)
    while kept:
        note = [f"({total - len(kept)} more)"] if len(kept) < total else []
        text = "\n".join((*note, *kept))
        if len(text.encode("utf-8")) <= max_bytes:
            return text
        kept.pop(0)
    return ""


def read_verify_guard_decision(state_dir: str, path: Union[str, Path], expected_tip: Any) -> Optional[Dict[str, Any]]:
    """Read and validate a remote accept guard verify_failed decision bound to expected_tip."""
    from .accept_fs import _read_regular_bytes_nofollow

    norm_tip = _normalize_git_sha(expected_tip)
    if norm_tip is None:
        return None
    raw, err = _read_regular_bytes_nofollow(
        Path(path), anchor_dir=Path(state_dir), max_bytes=1048576, reject_dir_symlinks=True,
    )
    if err or raw is None:
        return None
    try:
        doc, detail = _loads_json_strict(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    if detail or not isinstance(doc, dict):
        return None
    if doc.get("accepted") is not False or doc.get("reason") != "verify_failed":
        return None
    if _normalize_git_sha(doc.get("tip_sha")) != norm_tip:
        return None
    exit_code = doc.get("verify_exit_code")
    if type(exit_code) is not int or not (1 <= exit_code <= 125):
        return None
    if "verify_commands_run" in doc and doc["verify_commands_run"] is not None:
        if type(doc["verify_commands_run"]) is not int or doc["verify_commands_run"] < 1:
            return None
    if "verify_failure_summary" in doc and doc["verify_failure_summary"] is not None:
        summary = doc["verify_failure_summary"]
        if (
            not isinstance(summary, dict)
            or type(summary.get("command_index")) is not int
            or summary["command_index"] < 1
            or not isinstance(summary.get("lines"), list)
            or not all(isinstance(line, str) for line in summary["lines"])
        ):
            return None
    if "verify_output_tail" in doc and doc["verify_output_tail"] is not None:
        if not isinstance(doc["verify_output_tail"], str):
            return None
    return doc


def format_verify_failure_feedback(
    decision: Mapping[str, Any], *, verify_commands: Optional[Sequence[Any]] = None, failed_command: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """Build bounded (<=4 KB) rework feedback naming failed command, failed tests, and output tail."""
    from . import accept_remote

    summary = decision.get("verify_failure_summary")
    cmd_idx = summary.get("command_index") if isinstance(summary, dict) else None
    if not (_is_strict_int(cmd_idx) and cmd_idx >= 1):
        cmd_idx = decision.get("verify_commands_run")
    cmd_text = None
    if verify_commands is not None and _is_strict_int(cmd_idx) and 1 <= cmd_idx <= len(verify_commands):
        raw_cmd = verify_commands[cmd_idx - 1]
        if isinstance(raw_cmd, str) and raw_cmd.strip():
            cmd_text = raw_cmd.strip()
        elif isinstance(raw_cmd, (list, tuple)) and raw_cmd and all(isinstance(t, str) for t in raw_cmd):
            cmd_text = shlex.join(raw_cmd)
    if not cmd_text and isinstance(failed_command, str) and failed_command.strip():
        cmd_text = failed_command.strip()
    index = f"verify command #{cmd_idx}" if _is_strict_int(cmd_idx) and cmd_idx >= 1 else "(unknown)"
    cmd_text = accept_remote._scrub_verify_failure_line(cmd_text or index)
    named, other = _failed_test_lines(decision)
    tail = (decision.get("verify_output_tail") or "").strip("\n")
    text = f"\nLocal accept verification failed (exit code {decision['verify_exit_code']}):\nFailed command: "
    tests_heading, tail_heading = "\nFailed tests:\n", "\nOutput tail:\n"
    budget = VERIFY_FEEDBACK_MAX_BYTES - len(text) - len(tests_heading) - len(tail_heading)
    tail_reserve = min(512, len(tail.encode("utf-8")))
    names_size = len("\n".join(_failure_names(named) or other).encode("utf-8"))
    command_budget = max(512, budget - tail_reserve - names_size)
    if len(cmd_text.encode("utf-8")) > command_budget:
        # Long environment prefixes can be identical for several commands.
        prefix = f"{index}: " + accept_remote._truncate_utf8(cmd_text, 128) + " ... "
        cmd_text = prefix + _tail_utf8(cmd_text, command_budget - len(prefix.encode("utf-8")))
    text += cmd_text
    budget -= len(cmd_text.encode("utf-8"))
    if named or other:
        text += tests_heading + _fit_failed_tests(named, other, max(budget // 2, budget - tail_reserve))
    if tail:
        text += tail_heading + _tail_utf8(tail, VERIFY_FEEDBACK_MAX_BYTES - len((text + tail_heading).encode("utf-8")))
    return text, named or other


def resume_review_rework(state_dir, rejection, *, verify_commands=None):
    from . import dispatch

    try:
        tip, feedback = dispatch.resume_rework(state_dir, rejection, verify_commands=verify_commands)
    except ValueError as exc:
        if rejection.get("sample_ref") != VERIFY_REWORK_REF:
            raise
        raise ReviewRejected(f"remote accept guard refused {rejection['node']}: verify_failed ({exc})") from exc
    if rejection.get("sample_ref") == VERIFY_REWORK_REF:
        return tip, feedback
    return tip, "\n".join(dict.fromkeys(feedback.split("\n")))


def accept_revision(
    history, writer, submit, tip, branch, decision_path, no_rework, *, remote, state, state_path, verify_commands,
    scoped_config, load_commands, check_pin, **guard,
):
    """Accept an approved revision: None when it may be published, else (red commit, feedback) for the writer.

    A local writer is accepted later by the operator commands, so only its approval is recorded here."""
    from . import exec_local

    write_json(state_path, {**state, "approved_tip": tip})
    if not remote:
        return None
    with scoped_config() as scoped:
        result = exec_local.accept_remote_writer(
            state_dir=history.state_dir, config_dir=scoped, branch=branch, tip_sha=tip, verify_commands=load_commands(scoped),
            ledger=history, node=writer, decision_path=decision_path, **guard,
        )
    if result.accepted:
        return None
    check_pin()
    return rework_verify_failure(history, writer, submit, tip, branch, result, decision_path, no_rework,
                                 state=state, state_path=state_path, verify_commands=verify_commands)


def _delivered(events, writer) -> bool:
    """True once this run accepted the writer or opened its pull request; a later red test starts no round."""
    return any(ev.get("node") == writer and ev.get("type") in ("accept", "pr_opened") for ev in events)


def rework_verify_failure(
    history, writer, submit, tip, branch, result, decision_path, no_rework, *,
    state, state_path, verify_commands=None, failed_command=None,
):
    from . import dispatch

    reason = result.reason if result is not None else "verify_failed"
    if no_rework or reason != "verify_failed":
        raise ReviewRejected(f"remote accept guard refused {writer}: {reason}")
    decision = read_verify_guard_decision(history.state_dir, decision_path, tip)
    if decision is None or (result is not None and result.decision.get("verify_exit_code") != decision["verify_exit_code"]):
        raise ReviewRejected(f"remote accept guard refused {writer}: {reason}")
    cmd = failed_command if failed_command is not None else (result.failed_command if result is not None else None)
    feedback, lines = format_verify_failure_feedback(decision, verify_commands=verify_commands, failed_command=cmd)
    events = [ev for ev in history.read_events() if ev.get("node") == writer]
    if _delivered(events, writer):
        raise ReviewRejected(f"remote accept guard refused {writer}: {reason}")
    already = any(
        ev.get("type") == "reject" and ev.get("reason") == "review_rework"
        and ev.get("attempt") == submit.get("attempt") and ev.get("fence") == submit.get("fence")
        for ev in events
    )
    prior_reworks = sum(ev.get("type") == "reject" and ev.get("reason") == "review_rework" for ev in events)
    if not already and prior_reworks + 1 >= MAX_REVIEW_ROUNDS:
        state.pop("approved_tip", None)
        state["escalation"] = "needs_human"
        tail_text = (decision.get("verify_output_tail") or "").strip()
        summary_text = _fit_failed_tests(lines, (), 2048).replace("\n", "; ") or (tail_text.splitlines()[-1] if tail_text else "verify_failed")
        raise ReviewNeedsHuman(
            f"three revisions exhausted: remote accept verify_failed (exit_code={decision['verify_exit_code']}): "
            f"{_redact_error_text(summary_text)}; branch={branch or submit.get('branch')} decision={decision_path}"
        )
    attempt = submit.get("attempt", 1)
    saved_path = Path(decision_path).with_name(f"{Path(decision_path).stem}-attempt-{attempt}.json")
    write_json(saved_path, decision)
    try:
        dispatch.reject_for_rework(history, writer, submit, tip, saved_path, VERIFY_REWORK_REF, command=cmd)
    except ValueError as exc:
        raise ReviewRejected(f"remote accept guard refused {writer}: {reason} ({exc})") from exc
    state.pop("approved_tip", None)
    state["escalation"] = "same_writer"
    join_review_clock(state)
    write_json(state_path, state)
    return tip, feedback


def resume_rework_state(history, writer, decision_path, no_rework, *, state, state_path, verify_commands=None):
    """Resume a saved review/verify rework, or convert an unhandled row of a red Verify command."""
    from . import dispatch

    events = history.read_events()
    latest = next((ev for ev in reversed(events) if ev.get("node") == writer and ev.get("type") in ("accept", "reject", "submit")), {})
    if latest.get("reason") == VERIFY_REWORK_REF and _delivered(events, writer):
        raise ReviewRejected(f"remote accept guard refused {writer}: verify_failed")
    pending = dispatch.pending_verify_rework(events, writer)
    local = pending is not None and pending[2].get("reason") == "test_red"
    if pending and not (local and _delivered(events, writer)):
        sub, rec, rej = pending
        tip = _normalize_git_sha(rej.get("sha"))
        rec_tip = _normalize_git_sha(rec.get("commit") or sub.get("commit"))
        if tip is None or (rec_tip is not None and rec_tip != tip):
            raise ReviewRejected(f"remote accept guard refused {writer}: verify_failed")
        if local:  # The local acceptance records only the row, so the decision file comes from it.
            write_json(Path(decision_path), {"accepted": False, "reason": "verify_failed", "tip_sha": tip,
                                             "verify_exit_code": rej["exit_code"]})
        return rework_verify_failure(
            history, writer, sub, tip, rec.get("branch") or sub.get("branch"), None, decision_path, no_rework,
            state=state, state_path=state_path, verify_commands=verify_commands, failed_command=rej.get("command"),
        )
    if rejection := dispatch.last_rework(events, writer):
        tip, feedback = resume_review_rework(history.state_dir, rejection, verify_commands=verify_commands)
        if rejection.get("sample_ref") == VERIFY_REWORK_REF and state.get("approved_tip") == tip:
            state.pop("approved_tip", None)
            state["escalation"] = "same_writer"
            join_review_clock(state)
            write_json(state_path, state)
        return tip, feedback
    return None


def writer_escalation(families, rejected):
    """Every refusal that carries a text, prose or JSON, requires a stronger rewrite family."""
    families = [normalize_family(family) for family in families]
    if len(families) >= MAX_REVIEW_ROUNDS:
        return "needs_human"
    if all(text.strip().lower() in ("", "reject", "reject:") for _, _, text in rejected):
        return "same_writer"
    # The first rejection already moves the rework to another family. An openai writer rejected
    # again after an earlier openai round has no stronger rewrite left.
    if not families or not families[-1] or (families[-1] == "openai" and "openai" in families[:-1]):
        return "needs_human"
    return "escalated"


def rework_revision(history, writer, submit, tip, branch, rejected, no_rework, *, state, state_path, family):
    from . import dispatch

    review, path, _ = rejected[0]
    findings = "\n".join(dict.fromkeys(line for _, _, text in rejected for line in text.splitlines()))
    reason = _redact_error_text(f"review {review} verdict NO-GO ({findings!r}); refusing to open PR")
    if no_rework:
        raise ReviewRejected(reason)
    events = [event for event in history.read_events() if event.get("node") == writer]
    submitted = {event.get("fence"): event.get("family") for event in events if event["type"] == "submit"}
    families = [submitted.get(event.get("fence")) for event in events if event.get("reason") == "review_rework"] + [family]
    state["escalation"] = writer_escalation(families, rejected)
    if state["escalation"] == "needs_human":
        stop = "three reviewed revisions exhausted" if len(families) == 3 else "writer escalation exhausted"
        raise ReviewNeedsHuman(f"{stop}: {reason}; branch={branch or submit.get('branch')} verdict={path}\n{findings}")
    write_json(state_path, state)
    dispatch.reject_for_rework(history, writer, submit, tip, path, review, other_reviews=rejected[1:])
    return tip, f"\nReview findings:\n{findings}"


def _validate_strict_model_identity(
    identity: Any,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Validate strict 3-key model_identity {requested, served, swapped} (zero aliases)."""
    key_err = _check_exact_keys(identity, MODEL_IDENTITY_EXACT_KEYS, "model_identity")
    if key_err is not None:
        return None, None, "invalid_model_identity", key_err
    assert isinstance(identity, Mapping)

    requested, served, swapped = identity["requested"], identity["served"], identity["swapped"]
    if not _is_clean_str(requested) or not _is_clean_str(served) or not _is_strict_bool(swapped):
        return (
            None,
            None,
            "invalid_model_identity",
            "model_identity requires clean non-empty requested/served strings and strict bool swapped",
        )

    if swapped is True:
        return None, served, "model_swapped", "reviewer model was swapped (swapped=true)"

    served_family = infer_family_from_model(served)
    if served_family is None:
        return None, served, "unknown_reviewer_family", f"unable to determine reviewer family from served model {served!r}"

    inferred_req_fam = infer_family_from_model(requested)
    if inferred_req_fam is not None and inferred_req_fam != served_family:
        return (
            served_family,
            served,
            "model_swapped",
            f"requested family {inferred_req_fam!r} differs from served family {served_family!r}",
        )
    return served_family, served, None, None

def _validate_strict_audit_record(
    doc: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Validate strict audit record schema captured by Workro from trusted local audit entry."""
    key_err = _check_exact_keys(doc, AUDIT_RECORD_EXACT_KEYS, "audit_record")
    if key_err is not None:
        return None, "invalid_audit_record", key_err
    assert isinstance(doc, Mapping)

    session = doc["session"]
    node = doc["node"]
    repo = doc["repo"]
    base = doc["base"]
    tip = doc["tip"]
    diff_sha = doc["diff_sha256"]
    commands = doc["commands"]
    identity = doc["model_identity"]

    if not _is_clean_str(session):
        return None, "invalid_audit_record", "audit_record session must be a clean non-empty string"
    if not _is_clean_str(node):
        return None, "invalid_audit_record", "audit_record node must be a clean non-empty string"
    if not _is_clean_str(repo) or not _is_valid_repo_name(repo):
        return None, "invalid_audit_record", "audit_record repo must be canonical owner/name"
    if not _is_clean_str(base) or not _is_clean_str(tip) or not _is_clean_str(diff_sha):
        return None, "invalid_audit_record", "audit_record base, tip, and diff_sha256 must be clean digests"
    norm_base = _normalize_git_sha(base)
    norm_tip = _normalize_git_sha(tip)
    norm_diff = _normalize_sha256(diff_sha)
    if norm_base is None or norm_tip is None or norm_diff is None:
        return None, "invalid_audit_record", "audit_record base, tip, and diff_sha256 must be valid digests"

    if not isinstance(commands, list) or len(commands) == 0:
        return None, "invalid_audit_record", "audit_record commands must be a non-empty list"

    clean_cmds: List[Dict[str, Any]] = []
    for idx, entry in enumerate(commands):
        ck_err = _check_exact_keys(entry, AUDIT_COMMAND_EXACT_KEYS, f"audit_record.commands[{idx}]")
        if ck_err is not None:
            return None, "invalid_audit_record", ck_err
        cmd_s, exit_code, stdout_s = entry["command"], entry["exit_code"], entry["stdout"]
        if not _is_nonempty_str(cmd_s):
            return None, "invalid_audit_record", f"commands[{idx}].command must be non-empty string"
        if not _is_strict_int(exit_code):
            return None, "invalid_audit_record", f"commands[{idx}].exit_code must be strict int (not bool/float)"
        if not isinstance(stdout_s, str):
            return None, "invalid_audit_record", f"commands[{idx}].stdout must be string"
        clean_cmds.append({"command": cmd_s.strip(), "exit_code": exit_code, "stdout": stdout_s})

    id_key_err = _check_exact_keys(identity, MODEL_IDENTITY_EXACT_KEYS, "audit_record.model_identity")
    if id_key_err is not None:
        return None, "invalid_audit_record", id_key_err
    if (
        not _is_clean_str(identity["requested"])
        or not _is_clean_str(identity["served"])
        or not _is_strict_bool(identity["swapped"])
    ):
        return None, "invalid_audit_record", "audit_record.model_identity has invalid field types"

    clean = {
        "session": session,
        "node": node,
        "repo": repo,
        "base": norm_base,
        "tip": norm_tip,
        "diff_sha256": norm_diff,
        "commands": clean_cmds,
        "model_identity": {
            "requested": identity["requested"],
            "served": identity["served"],
            "swapped": identity["swapped"],
        },
    }
    return clean, None, None

__all__ = [name for name in globals() if not name.startswith("__")]
