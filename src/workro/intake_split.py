"""Intake split: turn one goal file into validated task specs without launching anything.

``split_goal`` builds a read-only decompose brief (the decompose skill plus the goal
text), obtains one plan JSON reply from an injectable reply source for a ``diagnose``
node, runs ``workro.plan_check`` on the plan and the intake scope check on every task,
and only then writes one task-spec JSON plus one task Markdown per task through
``plan_check.emit_task_specs``. Any finding refuses before anything is written.

The split never launches a run, never dispatches a writer, never opens the ledger and
never reads or writes the host reservation registry.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from workro import plan_check, scopecheck

DECOMPOSE_NODE_TYPE = "diagnose"
DECOMPOSE_NODE_ID = "intake-split-decompose"
SKILL_RELPATH = Path("skills") / "workro-decompose" / "SKILL.md"
_VALID_RISKS = ("small", "normal", "high")
_FENCED_JSON_RE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL)

ReplySource = Callable[[str, Mapping[str, Any]], str]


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
        "and nothing else.\n\n"
        f"Repository: {repo}\nBase commit: {base_sha}\n\n"
        "# Goal\n\n"
        f"{goal_text.rstrip()}\n"
    )


def decompose_node(repo: str, base_sha: str, *, risk: str = "normal") -> Dict[str, Any]:
    """A diagnose node for the routing layer; it names no lane, agent or model."""
    if risk not in _VALID_RISKS:
        raise SplitRefused("invalid_arguments", f"invalid risk {risk!r}")
    return {"id": DECOMPOSE_NODE_ID, "type": DECOMPOSE_NODE_TYPE, "risk": risk, "repo": repo, "base_sha": base_sha}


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
    reply_source: ReplySource,
    risk: str = "normal",
    skill_path: Optional[os.PathLike[str] | str] = None,
) -> List[Path]:
    """Split one goal file into task specs in ``out_dir``; raise SplitRefused on any finding."""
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

    node = decompose_node(repo_path, base_sha, risk=risk)
    brief = build_brief(load_skill_text(skill_path), goal_text, repo=repo_path, base_sha=base_sha)
    plan = parse_plan_reply(reply_source(brief, dict(node)))
    _check_plan(plan, repo_path)
    _check_scope(plan, repo_path, base_sha)
    try:
        return plan_check.emit_task_specs(plan, out, checkout=repo_path)
    except ValueError as exc:
        message = f"plan_check: {exc}"
        raise SplitRefused(_finding_kind(message, exc), message) from exc


def reply_file_source(path: os.PathLike[str] | str) -> ReplySource:
    """A reply source that returns a captured decompose reply from a file."""

    def source(_brief: str, _node: Mapping[str, Any]) -> str:
        try:
            return Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise SplitRefused("invalid_plan_reply", f"reply file unreadable: {path}: {exc}") from exc

    return source


def routed_reply_source(route_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]]) -> ReplySource:
    """Route the diagnose node with the existing routing, then refuse: this step has no
    ledger-free decompose worker launcher, so a captured reply must be supplied."""

    def source(_brief: str, node: Mapping[str, Any]) -> str:
        decision = route_fn(node)
        if not isinstance(decision, Mapping) or not decision.get("placement"):
            reason = decision.get("reason") if isinstance(decision, Mapping) else None
            raise SplitRefused("no_decompose_route", f"no diagnose route for the decompose worker: {reason or 'blocked'}")
        raise SplitRefused(
            "decompose_reply_required",
            "a diagnose route exists, but split does not launch workers; supply the worker reply with --reply-file",
        )

    return source


def render_refusal(refusal: SplitRefused) -> Sequence[str]:
    return (f"split refused ({refusal.kind}): {refusal.message}", json.dumps(refusal.as_dict(), sort_keys=True))
