"""Intake split: turn one goal file into validated task specs without launching anything.

The goal file must include the decided design rulings and platform facts.
Splitting from bare issue text is unreliable.

``split_goal`` builds a read-only decompose brief (the decompose skill plus the goal
text) and a ``diagnose`` node, routes that node through the existing routing (an
injectable ``route_fn``; the node names no lane, agent or model), hands the brief, the
node and the routed decision to an injectable reply source that obtains one plan JSON
reply from the routed worker, applies repository policy, and runs ``workro.plan_check``
and the intake scope check. It writes one task-spec JSON plus one task Markdown per
task through ``plan_check.emit_task_specs`` once all checks pass.

The split never launches a run, never dispatches a writer, never opens the ledger and
never reads or writes the host reservation registry.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from workro import plan_check, policy, route, scopecheck

DECOMPOSE_NODE_TYPE = "diagnose"
DECOMPOSE_NODE_ID = "intake-split-decompose"
DECOMPOSE_STAGE = "build"
SKILL_RELPATH = Path("skills") / "workro-decompose" / "SKILL.md"
_VALID_RISKS = ("small", "normal", "high")
_FENCED_JSON_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)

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


def default_skill_path() -> Path:
    """Path of the decompose skill shipped next to this package's source tree."""
    return Path(__file__).resolve().parents[2] / SKILL_RELPATH


def load_skill_text(path: Optional[os.PathLike[str] | str] = None) -> str:
    skill = Path(path) if path is not None else default_skill_path()
    try:
        text = skill.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SplitRefused("skill_unreadable", f"decompose skill unreadable: {skill}: {exc}") from exc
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
        "Split derives those fields from repository policy.\n\n"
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
        if isinstance(doc, dict) and isinstance(doc.get("tasks"), list):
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


def _derive_split_data_level(repo: str) -> str:
    """Derive split's effective data level from operator repo policy before routing or decompose."""
    try:
        decision = policy.resolve_run_data_level(repo)
    except Exception as exc:
        raise SplitRefused(policy.POLICY_UNREADABLE_REASON, "repo policy unreadable") from exc
    if not decision.allow_model or decision.data_level not in ("normal", "local_only"):
        raise SplitRefused(decision.reason or policy.POLICY_UNREADABLE_REASON, decision.message or "repo policy refused split")
    return decision.data_level


def _require_live_local_lane_for_split(repo: str) -> None:
    """Refuse a local_only split before routing unless lanes.json defines a usable live local lane."""
    lanes_path = policy.resolve_config_dir() / "lanes.json"
    try:
        lanes_doc = policy.read_config_object(lanes_path)
    except policy.ConfigFileError as exc:
        if exc.kind == "missing":
            raise SplitRefused("lanes_config_missing", f"lanes config missing: {lanes_path.name}") from exc
        raise SplitRefused("invalid_lanes_config", f"lanes config unreadable: {exc}") from exc
    if not route._valid_lanes_config(lanes_doc):
        raise SplitRefused("invalid_lanes_config", "lanes config is invalid")
    now_dt = datetime.now(timezone.utc)
    has_live_local = any(route._lane_usable_local(lane, now_dt) for lane in lanes_doc["lanes"])
    if not has_live_local:
        raise SplitRefused("data_level_local_only", f"repo {repo!r} is local_only and has no live local lane")


def _apply_repo_policy(plan: Dict[str, Any], repo: str, *, data_level: Optional[str] = None) -> None:
    """Resolve task fields from the same merged policy used for routing."""
    if data_level is None:
        data_level = _derive_split_data_level(repo)
    elif data_level == policy.NO_MODEL_LEVEL:
        raise SplitRefused(policy.DATA_LEVEL_NO_MODEL_REASON, f"data_level 'phi' forbids all model calls for repo {repo!r}")
    placement = None if data_level == "normal" else "host:local"

    _, required_placement = route.parse_run_placement_constraint(placement)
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


def _check_plan(plan: Mapping[str, Any], repo: str) -> None:
    """Run plan_check's emit validation into a throwaway directory."""
    with tempfile.TemporaryDirectory(prefix="workro-split-check-") as staging:
        try:
            plan_check.emit_task_specs(plan, staging, checkout=repo)
        except ValueError as exc:
            message = f"plan_check: {exc}"
            raise SplitRefused(_finding_kind(message, exc), message) from exc


def _check_scope(plan: Mapping[str, Any], repo: str, base_sha: str) -> None:
    findings: List[str] = []
    for task in plan["tasks"]:
        refusal = scopecheck.check_intake_scope(task["task_prompt"], task["allowed_files"], repo, base_sha=base_sha)
        if refusal is not None:
            findings.append(f"{task['id']}: {refusal[0]}")
    if findings:
        raise SplitRefused("scope", "\n".join(findings))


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
    """Split one goal file into task specs in ``out_dir``; raise SplitRefused on any finding.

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
        goal_text = Path(goal_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SplitRefused("invalid_arguments", f"goal file unreadable: {goal_path}: {exc}") from exc
    if not goal_text.strip():
        raise SplitRefused("invalid_arguments", f"goal file is empty: {goal_path}")

    node = decompose_node(repo_id if repo_id is not None else repo_path, risk=risk)
    data_level = _derive_split_data_level(node["repo"])
    if data_level == "local_only":
        _require_live_local_lane_for_split(node["repo"])
    node["data_level"] = data_level
    brief = build_brief(load_skill_text(skill_path), goal_text, repo=node["repo"], base_sha=base_sha)
    decision = route_decompose(route_fn, node)
    plan = parse_plan_reply(reply_source(brief, dict(node), dict(decision)))
    _apply_repo_policy(plan, node["repo"], data_level=data_level)
    _check_plan(plan, repo_path)
    _check_scope(plan, repo_path, base_sha)
    try:
        return plan_check.emit_task_specs(plan, out, checkout=repo_path)
    except ValueError as exc:
        message = f"plan_check: {exc}"
        raise SplitRefused(_finding_kind(message, exc), message) from exc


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
