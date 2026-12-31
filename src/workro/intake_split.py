"""Intake split: turn one goal file into validated task specs without launching anything.

The goal file must include the decided design rulings and platform facts.
Splitting from bare issue text is unreliable.

``split_goal`` builds a read-only decompose brief (the decompose skill plus the goal
text) and a ``diagnose`` node, routes that node through the existing routing (an
injectable ``route_fn``; the node names no lane, agent or model), hands the brief, the
node and the routed decision to an injectable reply source, applies repository policy,
and runs ``workro.plan_check`` and the intake scope check. A refused plan gets one
chance for revision. It writes one task-spec JSON plus one task Markdown per
task through ``plan_check.emit_task_specs`` once all checks pass.

The split never launches a run, never dispatches a writer, never opens the ledger and
never reads or writes the host reservation registry.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from workro import exec_local, ledger, plan_check, policy, route, schema, scopecheck

DECOMPOSE_NODE_TYPE = "diagnose"
DECOMPOSE_NODE_ID = "intake-split-decompose"
DECOMPOSE_STAGE = "build"
SKILL_RELPATH = Path("skills") / "workro-decompose" / "SKILL.md"
_VALID_RISKS = ("small", "normal", "high")
_FENCED_JSON_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)
_SCOPE_REFUSAL_REMEDIATION = (
    "write the word without backticks when the task does not change that symbol, "
    "or add the files to allowed_files"
)

# Tries of the scope check when a local git command fails. The pause is split_worker.DEFAULT_POLL_S.
_SCOPE_TRIES, _SCOPE_PAUSE_S = 3, 2.0
_GIT_FAILED = -1
# No model can repair these, so they are raised at once.
_RAISED_AT_ONCE = ("scope_unverified", "high_risk_paths_invalid")
_sleep = time.sleep

_ESTIMATE_REQUIREMENT = (
    "Every task of risk small or normal must carry est_lines, your estimate of the changed lines including "
    "tests, as a non-negative integer. A plan where it is missing, not an integer or below zero is refused, "
    "with one revision allowed. observed_est_lines does not count as est_lines. "
    "A task of risk high may leave est_lines out.\n\n"
)

_GOAL_NOTE = (
    "The whole goal follows, for comparison: do only the task above, with its own allowed files and verify commands. "
    "Where the task above leaves out or changes a number, a name, a condition or a rule of the goal that concerns it, "
    "the goal counts."
)

ORDER_TASK_ID = "order"
PLAN_MARKER = ".plan-complete.json"
_ORDER_FILES = (f"{ORDER_TASK_ID}.md", f"{ORDER_TASK_ID}.json", PLAN_MARKER)
_ORDER_PREFIXES = ("Tier:", "Repo:", "Allowed files:", "Verify:", "Title:", "Size:")
_ORDER_TIERS = ("small", "normal", "high")
_JS_TEST_EXTS = frozenset(("js", "jsx", "ts", "tsx", "mjs", "cjs", "mts", "cts"))
_ORDER_REPO_RE = re.compile(r"[^\s/]+/[^\s/]+")
_ORDER_SIZE_RE = re.compile(r"Size: about (0|[1-9][0-9]*) lines.*", re.DOTALL)
# Keep the default Python JSON integer limit even on builds without one.
_ORDER_SIZE_MAX_DIGITS = 4300
_TITLE_MAX_LEN = 120
_TITLE_ELLIPSIS = "\u2026"

ReplySource = Callable[[str, Mapping[str, Any], Mapping[str, Any]], str]
RouteFn = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class SplitRefused(Exception):
    """A split finding; nothing was written."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message

    def as_dict(self) -> Dict[str, Any]:
        return {"ok": False, "kind": self.kind, "finding": self.message}


class RevisionBrief(str):
    """Identify the second request to reply sources even when the goal quotes a revision heading."""


def _revision_brief(brief: str, refusal: SplitRefused, original: Optional[str] = None) -> RevisionBrief:
    print(f"split plan refused ({refusal.kind}), asking for one revision", file=sys.stderr)
    return RevisionBrief(
        f"{brief}\n# Revise the plan\n\nFix the finding and return the complete corrected plan JSON.\n\n"
        f"Finding ({refusal.kind}): {refusal.message}\n"
        + (f"\nRefused plan:\n{original}\n" if original is not None else "")
    )


def default_skill_path() -> Path:
    """Path of the decompose skill shipped in the checkout or installed wheel data."""
    return policy._resolve_bundled_asset(
        __file__,
        SKILL_RELPATH,
        "_bundled_skills",
        Path("workro-decompose") / "SKILL.md",
        SKILL_RELPATH,
    )


def load_skill_text(path: Optional[os.PathLike[str] | str] = None) -> str:
    skill = Path(path) if path is not None else default_skill_path()
    fd: Optional[int] = None
    try:
        fd = os.open(skill, os.O_RDONLY | os.O_NOFOLLOW)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SplitRefused("skill_unreadable", f"decompose skill is not a regular file: {skill}")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None
            text = stream.read()
    except SplitRefused:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise SplitRefused("skill_unreadable", f"decompose skill unreadable: {skill}: {exc}") from exc
    finally:
        if fd is not None:
            os.close(fd)
    if not text.strip():
        raise SplitRefused("skill_unreadable", f"decompose skill is empty: {skill}")
    return text


def build_brief(skill_text: str, goal_text: str, *, repo: str, base_sha: str) -> str:
    """The read-only decompose brief: the skill, the goal, and the output contract."""
    return (
        f"{skill_text.rstrip()}\n\n"
        "# Read-only decompose request\n\n"
        "Do not edit files, create branches, push, or launch runs. Read the repository at the base "
        "commit only. Reply with exactly one plan JSON object with a `tasks` list as described above, "
        "and nothing else. Omit `data_level` and `placement_constraint` from each task. "
        "Split derives those fields from repository policy. "
        "In each task's task_prompt, a name wrapped in backticks means a symbol that the task "
        "changes in every file that uses it, and the scope check refuses the task when any such "
        "file is outside allowed_files. Write every other name and every ordinary word without "
        "backticks.\n\n"
        "Cut the goal into the smallest tasks that can each be reviewed and merged alone. "
        "Use depends_on only where the evidence is a real producer and consumer, never for convenience or reading order. "
        "Keep one task when a cut would make two tasks edit the same file. "
        "Each verify command is one plain command: no shell syntax, no pipe, no redirect, no command chain.\n\n"
        f"{_ESTIMATE_REQUIREMENT}"
        f"Repository: {repo}\nBase commit: {base_sha}\n\n"
        "# Goal\n\n"
        f"{goal_text.rstrip()}\n"
    )


def decompose_node(repo: str, *, risk: str = "normal") -> Dict[str, Any]:
    """A diagnose node in the routing node shape; it names no lane, agent or model.

    It carries one registered stage so the stage constraint resolves, and only routing
    node fields (the base commit travels in the brief, not on the routed node)."""
    if risk not in _VALID_RISKS:
        raise SplitRefused("invalid_arguments", f"invalid risk {risk!r}")
    if not isinstance(repo, str) or not repo.strip():
        raise SplitRefused("invalid_arguments", "repo id must be non-empty text")
    return {
        "id": DECOMPOSE_NODE_ID, "type": DECOMPOSE_NODE_TYPE, "risk": risk, "repo": repo,
        "stages": [{"name": DECOMPOSE_STAGE}],
        "placement_constraint": "host:local",
    }


def route_decompose(route_fn: RouteFn, node: Mapping[str, Any]) -> Dict[str, Any]:
    """Route the diagnose node; refuse unless routing returns a placement."""
    try:
        decision = route_fn(dict(node))
    except SplitRefused:
        raise
    except Exception as exc:  # routing failures refuse the split; nothing is written
        raise SplitRefused("no_decompose_route", f"routing the decompose node failed: {type(exc).__name__}: {exc}") from exc
    if not isinstance(decision, Mapping) or not decision.get("placement"):
        reason = decision.get("reason") if isinstance(decision, Mapping) else None
        raise SplitRefused("no_decompose_route", f"no diagnose route for the decompose worker: {reason or 'blocked'}")
    return dict(decision)


def _sanitize_observed_task(task: Dict[str, Any]) -> None:
    """Keep valid observation-only metadata on a task and drop invalid values safely."""
    if "observed_work_kinds" in task:
        raw_kinds = task["observed_work_kinds"]
        if schema.validate(raw_kinds, schema.OBSERVED_WORK_KINDS_SCHEMA):
            task["observed_work_kinds"] = list(raw_kinds)
        else:
            task.pop("observed_work_kinds", None)
    if "observed_est_lines" in task:
        raw_lines = task["observed_est_lines"]
        if not schema.validate(raw_lines, schema.OBSERVED_EST_LINES_SCHEMA):
            task.pop("observed_est_lines", None)


def parse_plan_reply(reply: Any) -> Dict[str, Any]:
    """Accept a bare JSON object or a single fenced JSON block; anything else refuses."""
    if not isinstance(reply, str) or not reply.strip():
        raise SplitRefused("invalid_plan_reply", "decompose reply is empty or not text")
    candidates = [reply.strip()]
    fenced = _FENCED_JSON_RE.findall(reply)
    if len(fenced) == 1:
        candidates.append(fenced[0].strip())
    for text in candidates:
        try:
            doc = json.loads(text, object_pairs_hook=plan_check._no_dup_object_pairs)
        except ValueError:
            continue
        except RecursionError as exc:
            raise SplitRefused("invalid_plan_reply", "plan JSON is too deeply nested") from exc
        if isinstance(doc, dict) and isinstance(doc.get("tasks"), list):
            for task in doc["tasks"]:
                if isinstance(task, dict):
                    _sanitize_observed_task(task)
            return doc
        raise SplitRefused("invalid_plan_reply", "decompose reply must be one JSON object with a 'tasks' list")
    raise SplitRefused("invalid_plan_reply", "decompose reply is not one plan JSON object")


def _finding_kind(message: str, exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    for kind in ("file_overlap", "overlapping_shared_resources", "dependency_cycle"):
        if kind in message:
            return kind
    return "plan_check"


def _derive_split_data_level(
    repo: str, *, used_path: bool = False, config_dir: Optional[os.PathLike[str] | str] = None,
) -> tuple[str, Dict[str, Any]]:
    """Derive split's effective data level from operator repo policy before routing or decompose."""
    merged, err_reason, err_msg = policy.load_repo_policy_checked(config_dir=config_dir)
    if merged is None:
        raise SplitRefused(err_reason or policy.POLICY_UNREADABLE_REASON, err_msg or "repo policy unreadable")
    pdec = policy.classify_repo_policy(repo, merged)
    if not pdec.ok:
        msg = str(pdec.message or "repo policy refused split")
        if pdec.reason == policy.POLICY_REPO_MISSING_REASON and used_path:
            msg = f"{msg}; pass --repo-id with the configured repository id"
        raise SplitRefused(str(pdec.reason or policy.POLICY_UNREADABLE_REASON), msg)
    return str(pdec.policy_level), merged


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _high_risk_paths(repo: str) -> List[str]:
    """Read the listed high-risk paths of this repository; refuse a list that cannot be trusted."""
    try:
        doc = policy.read_optional_config_object(policy.resolve_config_dir() / "accept-policy.json")
    except policy.ConfigFileError as exc:
        raise SplitRefused("high_risk_paths_invalid", f"high_risk_paths cannot be read: {exc}") from exc
    repos = doc.get("repos", {})
    entry = repos.get(repo, {}) if isinstance(repos, dict) else None
    paths = entry.get("high_risk_paths", []) if isinstance(entry, dict) else None
    if not _is_str_list(paths):
        raise SplitRefused(
            "high_risk_paths_invalid",
            "accept-policy.json: repos and the repository entry must be objects, "
            "and high_risk_paths must be a list of non-empty strings",
        )
    return paths


def _raise_risk(
    task: Dict[str, Any],
    listed: Sequence[str],
    notices: List[str],
    *,
    checkout: Optional[os.PathLike[str] | str] = None,
) -> None:
    """Check the whole list first. An invalid path can conflict with every listed path."""
    if not listed or task.get("risk") not in ("small", "normal"):
        return
    try:
        resolved_checkout = plan_check._resolve_checkout_dir(checkout)
        allowed = plan_check._validate_str_list(task.get("allowed_files"), task["id"], "allowed_files", allow_empty=False)
        canonical_allowed = plan_check._allowed_batch_paths(allowed, task["id"], resolved_checkout)
    except ValueError:
        return  # plan_check reports the malformed task.
    hit = next((path for path in listed if any(plan_check.paths_conflict(own, path) for own in canonical_allowed)), None)
    if hit is not None:
        task["risk"] = "high"
        notices.append(f"task {task['id']!r} may touch high-risk path {hit!r}: it gets the reviews of tier high\n")


def _apply_repo_policy(
    plan: Dict[str, Any],
    repo: str,
    *,
    data_level: Optional[str] = None,
    announce: bool = True,
    checkout: Optional[os.PathLike[str] | str] = None,
) -> List[str]:
    """Resolve task fields from repository policy and optionally defer notices until publication."""
    if data_level is None:
        data_level, _ = _derive_split_data_level(repo)
    elif data_level == policy.NO_MODEL_LEVEL:
        raise SplitRefused(policy.DATA_LEVEL_NO_MODEL_REASON, f"data_level 'phi' forbids all model calls for repo {repo!r}")
    placement = None if data_level == "normal" else "host:local"

    _, required_placement = route.parse_run_placement_constraint(placement)
    high_risk_paths = _high_risk_paths(repo)
    notices: List[str] = []
    for task in plan["tasks"]:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str):
            # Leave task shape and ID validation to plan_check.
            continue
        task_id = task["id"]
        plan_level = task.get("data_level", data_level)
        if plan_level != data_level:
            raise SplitRefused(
                "data_level_policy_mismatch",
                f"task {task_id!r} has data_level {plan_level!r}. Repository policy requires {data_level!r}.",
            )
        if "placement_constraint" in task:
            plan_placement = task["placement_constraint"]
            error, parsed = route.parse_run_placement_constraint(plan_placement)
            if placement is None or error is not None or parsed != required_placement:
                requirement = f"requires {placement!r}" if placement is not None else "requires no constraint"
                raise SplitRefused(
                    "placement_constraint_policy_mismatch",
                    f"task {task_id!r} has placement_constraint {plan_placement!r}. Repository policy {requirement}.",
                )
        task["data_level"] = data_level
        if placement is not None:
            task["placement_constraint"] = placement
        _raise_risk(task, high_risk_paths, notices, checkout=checkout)
    if announce:
        sys.stderr.writelines(notices)
    return notices


def _check_order_verify(tasks: Sequence[Dict[str, Any]], paths: Sequence[Path]) -> None:
    """Pin the validated commands on the candidate before a later checkout edit can change them."""
    from workro.accept_scope import _parse_policy_command

    specs = {path.stem: path for path in paths}  # Emission follows dependency order.
    for task in tasks:
        if task["verify"] == "auto":
            spec = json.loads(specs[task["id"]].read_bytes())
            if not any(command.strip() != "python3 scripts/leak_scan.py" for command in spec["verify"]):
                raise SplitRefused("auto_verify_unavailable", f"plan_check: {task['id']}: auto derived no test command")
            task["verify"] = spec["verify"]
            continue
        for command in task["verify"]:
            argv, _, _ = _parse_policy_command(command)
            if argv and argv[0] == "auto":
                raise ValueError(f"{task['id']}: supply a verify command instead of the word auto")


def _check_plan(plan: Mapping[str, Any], repo: str, *, auto_order: bool = False) -> None:
    """Run plan_check's emit validation into a throwaway directory."""
    with tempfile.TemporaryDirectory(prefix="workro-split-check-") as staging:
        try:
            paths = plan_check.emit_task_specs(plan, staging, checkout=repo)
            if auto_order:
                _check_order_verify(plan["tasks"], paths)
        except ValueError as exc:
            message = f"plan_check: {exc}"
            raise SplitRefused(_finding_kind(message, exc), message) from exc


def _collect_plan_check(plan: Mapping[str, Any], repo: str, *, auto_order: bool = False) -> Optional[SplitRefused]:
    try:
        _check_plan(plan, repo, auto_order=auto_order)
    except SplitRefused as exc:
        return exc
    return None


def _has_task_form(task: Any, repo: str) -> bool:
    """Whether plan_check accepts the id, the prompt and the allowed files of this task alone."""
    if not isinstance(task, dict):
        return False
    own = {field: task.get(field) for field in ("id", "task_prompt", "allowed_files")}
    # The other fields are neutral; plan_check runs no command check on a vm_accept task.
    neutral = {"title": "form", "type": "vm_accept", "verify": ["form"], "risk": "small", "depends_on": []}
    return _collect_plan_check({"tasks": [{**neutral, **own}]}, repo) is None


def _collect_scope_check(tasks: Sequence[Any], repo: str, base_sha: str) -> Optional[SplitRefused]:
    try:
        _check_scope({"tasks": tasks}, repo, base_sha)
    except SplitRefused as exc:
        return exc
    return None


def _collect_est_lines(tasks: Sequence[Any]) -> Optional[SplitRefused]:
    """Refuse a task that is no object, has an invalid est_lines, or lacks it below tier high.

    It reads the risk that the task declares, before repository policy can raise it."""
    findings: List[str] = []
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            findings.append(f"tasks[{index}]: a task must be a JSON object that carries est_lines")
            continue
        name = task.get("id")
        if not isinstance(name, str) or not plan_check._EMIT_TASK_ID_RE.fullmatch(name):
            # Unvalidated JSON ids can contain lone surrogates that break the UTF-8 revision brief.
            name = f"tasks[{index}]"
        if "est_lines" not in task:
            if task.get("risk") != "high":
                findings.append(f"{name}: est_lines is missing; a task of risk small or normal needs a non-negative integer")
        elif type(task["est_lines"]) is not int or task["est_lines"] < 0:
            findings.append(f"{name}: est_lines must be a non-negative integer")
    return SplitRefused("missing_est_lines", "\n".join(findings)) if findings else None


def _check_candidate(
    plan: Mapping[str, Any], repo_id: str, data_level: str, repo_path: str, base_sha: str,
    *, auto_order: bool = False,
) -> tuple[Dict[str, Any], List[str]]:
    """Run the est_lines, plan and scope checks; one refusal carries the findings of all of them."""
    # Keep the model's declared risk available when the order replaces its allowed files.
    est_exc = _collect_est_lines(plan["tasks"])
    tasks = [dict(task) for task in plan["tasks"] if isinstance(task, dict)]
    for task in tasks:
        _sanitize_observed_task(task)
        if est_exc is not None:
            # This candidate will be refused. Let plan_check reach independent errors such as overlap.
            task.pop("est_lines", None)
    candidate = {**plan, "tasks": tasks}
    notices = []
    policy_exc = None
    if len(tasks) == len(plan["tasks"]):  # A non-object already failed the estimate check. Skip policy.
        try:
            notices = _apply_repo_policy(
                candidate, repo_id, data_level=data_level, announce=False, checkout=repo_path,
            )
        except SplitRefused as exc:
            if est_exc is None or exc.kind not in ("data_level_policy_mismatch", "placement_constraint_policy_mismatch"):
                raise
            policy_exc = exc
    plan_exc = _collect_plan_check(candidate, repo_path, auto_order=auto_order)
    if plan_exc is not None:
        tasks = [task for task in tasks if _has_task_form(task, repo_path)]
    scope_exc = _collect_scope_check(tasks, repo_path, base_sha)
    refusals = [exc for exc in (est_exc, policy_exc, plan_exc, scope_exc) if exc is not None]
    if len(refusals) == 1:
        raise refusals[0]
    if refusals:
        # The first kind keeps scope_unverified from hiding a finding that the model can repair.
        raise SplitRefused(refusals[0].kind, "\n".join(exc.message for exc in refusals))
    return candidate, notices


def _check_scope(plan: Mapping[str, Any], repo: str, base_sha: str) -> None:
    """Refuse with ``scope`` on a clear finding, or ``scope_unverified`` when git kept failing."""
    for tries_left in reversed(range(_SCOPE_TRIES)):
        findings: List[str] = []
        unverified: List[str] = []
        has_outside = False
        for task in plan["tasks"]:
            refusal = scopecheck.check_intake_scope(task["task_prompt"], task["allowed_files"], repo,
                                                    base_sha=base_sha, git_failed_code=_GIT_FAILED)
            if refusal is not None:
                (unverified if refusal[1] == _GIT_FAILED else findings).append(f"{task['id']}: {refusal[0]}")
                if refusal[1] == scopecheck.EXIT_OUTSIDE:
                    has_outside = True
        if findings:
            if has_outside:
                findings.append(_SCOPE_REFUSAL_REMEDIATION)
            raise SplitRefused("scope", "\n".join(findings))
        if not unverified:
            return
        if tries_left:
            _sleep(_SCOPE_PAUSE_S)
    raise SplitRefused("scope_unverified", "\n".join(unverified))


_SENSITIVE_VERIFY_REMEDIATION = (
    "Take the sensitive value out of each Verify line. "
    "For a path, use a command name on PATH or a path relative to the repository."
)


def _refuse_sensitive_verify_lines(text: str) -> None:
    """Refuse when a ``Verify:`` line would fail ledger sensitive checks once JSON-encoded."""
    findings: List[str] = []
    # Only a line feed ends a line, as in parse_order.
    for lineno, line in enumerate(text.split("\n"), start=1):
        if not line.startswith("Verify:"):
            continue
        encoded = json.dumps(line)
        for kind, pattern in ledger._SENSITIVE_PATTERNS:
            if pattern.search(encoded):
                findings.append(f"line {lineno} ({kind})")
    if findings:
        detail = ", ".join(findings)
        raise SplitRefused(
            "sensitive_verify_line",
            f"plan_check: {detail}. {_SENSITIVE_VERIFY_REMEDIATION}",
        )


def _require_empty_out_dir(out_dir: Path) -> None:
    if os.path.lexists(out_dir):
        if out_dir.is_symlink() or not out_dir.is_dir():
            raise SplitRefused("invalid_arguments", f"output path must be a directory: {out_dir}")
        if any(out_dir.iterdir()):
            raise SplitRefused("invalid_arguments", f"output directory must be empty: {out_dir}")


def split_goal(
    goal_path: os.PathLike[str] | str,
    repo: os.PathLike[str] | str,
    base_sha: str,
    out_dir: os.PathLike[str] | str,
    *,
    route_fn: RouteFn,
    reply_source: ReplySource,
    risk: str = "normal",
    repo_id: Optional[str] = None,
    skill_path: Optional[os.PathLike[str] | str] = None,
) -> List[Path]:
    """Split one goal file into task specs in ``out_dir``, allowing one revision after a finding.

    ``repo_id`` is the repository name the routing policy knows; it defaults to the local
    repo path, which no repo policy lists, so routing then fails closed to local lanes."""
    if not callable(route_fn):
        raise SplitRefused("invalid_arguments", "route_fn must be callable")
    if not callable(reply_source):
        raise SplitRefused("invalid_arguments", "reply_source must be callable")
    if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base_sha):
        raise SplitRefused("invalid_arguments", f"base SHA must be a full lowercase commit id: {base_sha!r}")
    repo_path = os.path.realpath(os.fspath(repo))
    if not os.path.isdir(repo_path):
        raise SplitRefused("invalid_arguments", f"repo is not a directory: {repo}")
    out = Path(out_dir)
    _require_empty_out_dir(out)
    try:
        goal = Path(goal_path).read_bytes()
        goal_text = goal.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SplitRefused("invalid_arguments", f"goal file unreadable: {goal_path}: {exc}") from exc
    if not goal_text.strip():
        raise SplitRefused("invalid_arguments", f"goal file is empty: {goal_path}")

    # Match parse_order's LF boundaries before normalizing newlines for the cached brief.
    _refuse_sensitive_verify_lines(goal_text)
    auto_order = "Verify: auto" in goal_text.split("\n")
    goal_text = goal_text.replace("\r\n", "\n").replace("\r", "\n")

    node = decompose_node(repo_id if repo_id is not None else repo_path, risk=risk)
    data_level, merged_policy = _derive_split_data_level(node["repo"], used_path=(repo_id is None))
    node["data_level"] = data_level
    if isinstance(getattr(route_fn, "_policy_ref", None), list):
        route_fn._policy_ref[:] = [merged_policy]
    brief = build_brief(load_skill_text(skill_path), goal_text, repo=node["repo"], base_sha=base_sha)
    decision: Optional[Dict[str, Any]] = None
    recover_fn = getattr(reply_source, "recover_existing", None)
    for attempt in (1, 2):
        try:
            recovered, raw_reply = recover_fn(brief, dict(node)) if callable(recover_fn) else (False, None)
            if not recovered:
                if decision is None:
                    decision = route_decompose(route_fn, node)
                raw_reply = reply_source(brief, dict(node), dict(decision))
            plan = parse_plan_reply(raw_reply)
        except SplitRefused as exc:
            if exc.kind != "invalid_plan_reply" or attempt == 2:
                raise
            brief = _revision_brief(brief, exc)
            continue
        # Preserve the model's plan before policy fills in fields. The brief keys the worker cache.
        original = json.dumps(plan, sort_keys=True)
        try:
            model_plan, notices = _check_candidate(plan, node["repo"], data_level, repo_path, base_sha, auto_order=auto_order)
            break
        except SplitRefused as exc:
            if attempt == 2 or exc.kind in _RAISED_AT_ONCE:
                raise
            brief = _revision_brief(brief, exc, original)
    kept = _keep_order_text(plan, goal, repo_path, base_sha, repo_id=node["repo"], risk=risk, data_level=data_level)
    if kept is None:
        plan = _with_goal(model_plan, goal_text)
    else:
        plan, notices = kept
    try:
        paths = plan_check.emit_task_specs(plan, out, checkout=repo_path)
    except ValueError as exc:
        message = f"plan_check: {exc}"
        raise SplitRefused(_finding_kind(message, exc), message) from exc
    if kept is not None:
        # The helper ends every prompt with a line feed. The task file keeps the exact goal bytes.
        exec_local._atomic_write_bytes(str(paths[0].with_suffix(".md")), goal)
    sys.stderr.writelines(notices)
    return paths


def _with_goal(plan: Mapping[str, Any], goal_text: str) -> Dict[str, Any]:
    """Put the note and the whole goal below the words of the model in every task."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", goal_text)), default=0))
    # splitlines also ends a line where declared_files and the scope check do, so no order line stays bare.
    goal = "".join(f"  {line}" for line in goal_text.splitlines(keepends=True))
    below = f"\n{_GOAL_NOTE}\n\n{fence}\n{goal}" + ("" if goal.endswith("\n") else "\n") + f"{fence}\n"
    tasks = [{**task, "task_prompt": task["task_prompt"] + ("" if task["task_prompt"].endswith("\n") else "\n") + below}
             for task in plan["tasks"]]
    return {**plan, "tasks": tasks}


def _keep_order_text(
    plan: Mapping[str, Any], goal: bytes, repo_path: str, base_sha: str, *, repo_id: str, risk: str, data_level: str,
) -> Optional[tuple[Dict[str, Any], List[str]]]:
    """Put a complete order into the accepted one-task plan of the model, or return None to keep that plan."""
    order = parse_order(goal, repo_id=repo_id, risk=risk, any_size=True) if len(plan["tasks"]) == 1 else None
    if order is None:
        return None
    model_task, order_task = plan["tasks"][0], order["tasks"][0]
    # A resume reads the id of the model.
    task = {**model_task, **order_task, "id": model_task["id"],
            "risk": max(model_task["risk"], order_task["risk"], key=_VALID_RISKS.index)}
    kept = {**plan, "tasks": [task]}
    try:
        return _check_candidate(kept, repo_id, data_level, repo_path, base_sha, auto_order=order_task["verify"] == "auto")
    except SplitRefused as exc:
        if exc.kind in _RAISED_AT_ONCE:
            raise
        if exc.kind == "auto_verify_unavailable":
            return None
        reason = " ".join(exc.message.split())
        print(f"order text not kept ({exc.kind}): {reason}; using the plan of the model", file=sys.stderr)
        return None


def _is_colocated_test(path: str, allowed: set[str]) -> bool:
    """True when path is a test file paired with a listed source file in the same folder."""
    parent, sep, name = path.rpartition("/")
    if name.startswith("test_") and name.endswith(".py"):
        return f"{parent}{sep}{name[len('test_'):]}" in allowed
    stem, _, ext = name.rpartition(".")
    source, _, marker = stem.rpartition(".")
    if not source or marker not in ("test", "spec") or ext not in _JS_TEST_EXTS:
        return False
    return f"{parent}{sep}{source}.{ext}" in allowed


def _count_order_source_files(paths: Sequence[str]) -> int:
    allowed = set(paths)
    return sum(
        1
        for path in paths
        if not path.startswith("tests/") and not path.endswith(".md") and not _is_colocated_test(path, allowed)
    )


def _single_source_order(paths: Sequence[str]) -> bool:
    return (not any(plan_check._has_glob(path) or path.endswith("/") for path in paths)
            and _count_order_source_files(paths) <= 1)


def _order_title(lines: Sequence[str], explicit: Optional[str]) -> str:
    """Derive task title from order lines when there is no ``Title:`` line."""
    if explicit is not None:
        return explicit
    nonempty = [line.strip() for line in lines if line.strip()]
    for stripped in nonempty:
        if not stripped.startswith(_ORDER_PREFIXES):
            if len(stripped) > _TITLE_MAX_LEN:
                return stripped[: _TITLE_MAX_LEN - 1] + _TITLE_ELLIPSIS
            return stripped
    return nonempty[0]


def parse_order(
    goal: bytes,
    *,
    repo_id: str,
    risk: str,
    any_size: bool = False,
) -> Optional[Dict[str, Any]]:
    """Return a one-task plan for a complete order small in size or scope, else None.

    ``any_size`` skips only the rules on size, globs and the number of source files.
    Below tier high an order without a Size line goes to the model, which must estimate it.
    Only exact lines count. A line that starts like an order line but does not match is
    another form, so the whole goal goes to the model. Nothing is guessed or refused here.
    A single ``Verify: auto`` stays the text ``auto``; the caller with the checkout decides on it."""
    if risk not in _ORDER_TIERS or not _ORDER_REPO_RE.fullmatch(repo_id):
        return None
    try:
        text = goal.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.split("\n")
    exact = {
        f"Tier: {risk}. Repo: {repo_id}.": ("tier", "repo"),
        f"Tier: {risk}. Repo: {repo_id}": ("tier", "repo"),
        f"Tier: {risk} Repo: {repo_id}.": ("tier", "repo"),
        f"Tier: {risk} Repo: {repo_id}": ("tier", "repo"),
        f"Tier: {risk}.": ("tier",),
        f"Tier: {risk}": ("tier",),
        f"Repo: {repo_id}.": ("repo",),
        f"Repo: {repo_id}": ("repo",),
    }
    found: Dict[str, Any] = {}
    verify: List[str] = []
    for line in lines:
        if not line.startswith(_ORDER_PREFIXES):
            continue
        if line.endswith("\r"):
            return None
        fields: Dict[str, Any] = {}
        if line in exact:
            fields = dict.fromkeys(exact[line], True)
        elif line.startswith("Allowed files: "):
            paths = line[len("Allowed files: "):].split(", ")
            if any(not path or "," in path or path != path.strip(" ") for path in paths):
                return None
            fields["allowed_files"] = paths
        elif line.startswith("Verify: "):
            command = line[len("Verify: "):]
            if not command.strip() or command != command.strip(" ") or command in verify:
                return None
            verify.append(command)
            continue
        elif line.startswith("Title: "):
            fields["title"] = line[len("Title: "):].strip()
            if not fields["title"]:
                return None
        elif match := _ORDER_SIZE_RE.fullmatch(line):
            digits = match.group(1)
            if len(digits) > _ORDER_SIZE_MAX_DIGITS:
                return None
            # Exact conversion up to our limit, independent of the interpreter's int(str) limit.
            fields["est_lines"] = int(Decimal(digits))
        if not fields or fields.keys() & found.keys():
            return None
        found.update(fields)
    if not verify or not {"tier", "repo", "allowed_files"} <= found.keys():
        return None
    if "auto" in verify and verify != ["auto"]:
        return None
    if not any_size and ("est_lines" not in found or found["est_lines"] > 100):
        if not _single_source_order(found["allowed_files"]):
            return None
    if not any_size and risk != "high" and "est_lines" not in found:
        return None  # Without an estimate the writer route would take the highest tier.
    task: Dict[str, Any] = {
        "id": ORDER_TASK_ID,
        "title": _order_title(lines, found.get("title")),
        "task_prompt": text,
        "allowed_files": found["allowed_files"],
        "verify": "auto" if verify == ["auto"] else verify,
        "risk": risk,
        "depends_on": [],
    }
    if "est_lines" in found:
        task["est_lines"] = found["est_lines"]
    return {"tasks": [task]}


def was_sizeless_order(goal: bytes, *, repo_id: str, risk: str) -> bool:
    """Recognize a publication started before lower-risk orders needed a Size line."""
    order = parse_order(goal, repo_id=repo_id, risk=risk, any_size=True)
    if order is None:
        return False
    task = order["tasks"][0]
    return "est_lines" not in task and _single_source_order(task["allowed_files"])


def order_marker_readable(plan_dir: Path) -> bool:
    """Whether the plan directory holds a well-formed completion marker, for any base."""
    try:
        doc = json.loads((plan_dir / PLAN_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(doc, dict) and isinstance(doc.get("base_sha"), str) and isinstance(doc.get("specs"), list)


def discard_order_files(plan_dir: Path) -> None:
    """Delete what a stopped or failed pass-through wrote, the marker first; keep any other file."""
    for name in reversed(_ORDER_FILES):
        (plan_dir / name).unlink(missing_ok=True)
        for leftover in plan_dir.glob(f"{name}.tmp.*"):
            leftover.unlink(missing_ok=True)


def publish_order(
    plan: Dict[str, Any], repo: os.PathLike[str] | str, base_sha: str, out_dir: os.PathLike[str] | str, *, repo_id: str,
) -> Optional[List[Path]]:
    """Check a ``parse_order`` plan like a model plan and publish it, with the marker last.

    Return None, with nothing written, when a check fails or when plan_check derives no test
    command for ``Verify: auto``. A policy that cannot be derived
    raises SplitRefused, as it does before a model is asked. So does a list of high-risk paths
    that cannot be trusted, and a scope check without an answer: a resume can check the same order again."""
    tasks = plan.get("tasks") or []
    order = tasks[0] if tasks and isinstance(tasks[0], dict) else {}
    prompt = order.get("task_prompt")
    if isinstance(prompt, str):
        _refuse_sensitive_verify_lines(prompt)
    repo_path, out = os.path.realpath(os.fspath(repo)), Path(out_dir)
    data_level, _ = _derive_split_data_level(repo_id)
    try:
        plan, notices = _check_candidate(plan, repo_id, data_level, repo_path, base_sha, auto_order=order.get("verify") == "auto")
    except SplitRefused as exc:
        if exc.kind in _RAISED_AT_ONCE:
            raise
        if exc.kind == "auto_verify_unavailable":
            return None
        print(f"order not passed through ({exc.kind}): {exc.message}; asking the model", file=sys.stderr)
        return None
    try:
        paths = plan_check.emit_task_specs(plan, out, checkout=repo_path)
        # The helper ends every prompt with a line feed. The task file keeps the exact goal bytes.
        exec_local._atomic_write_bytes(str(out / f"{ORDER_TASK_ID}.md"), plan["tasks"][0]["task_prompt"].encode("utf-8"))
        marker = {"base_sha": base_sha, "specs": [path.name for path in paths]}
        exec_local._atomic_write_bytes(str(out / PLAN_MARKER), (json.dumps(marker, sort_keys=True) + "\n").encode("utf-8"))
    except Exception:
        discard_order_files(out)
        raise
    sys.stderr.writelines(notices)
    return paths


def reply_file_source(path: os.PathLike[str] | str) -> ReplySource:
    """A reply source that returns a captured reply of the routed decompose worker."""

    def source(_brief: str, _node: Mapping[str, Any], _decision: Mapping[str, Any]) -> str:
        try:
            return Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise SplitRefused("invalid_plan_reply", f"reply file unreadable: {path}: {exc}") from exc

    return source


def no_launcher_reply_source(_brief: str, _node: Mapping[str, Any], decision: Mapping[str, Any]) -> str:
    """Default reply source: routing found a worker, but this step launches no worker."""
    lane = decision.get("lane_id") if isinstance(decision, Mapping) else None
    raise SplitRefused(
        "decompose_reply_required",
        f"routing chose {lane or 'a diagnose lane'} for the decompose worker, but split launches no workers; "
        "supply that worker's reply with --reply-file",
    )


def render_refusal(refusal: SplitRefused) -> Sequence[str]:
    return (f"split refused ({refusal.kind}): {refusal.message}", json.dumps(refusal.as_dict(), sort_keys=True))
