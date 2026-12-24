"""Shared fixtures for tests/test_accept.py and tests/test_exec_local.py.

No test_* functions and no TestCase with test methods, so discovery skips it.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
import time
import unittest
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from tests import config_test_dir
from workro.accept import (
    CommandResult as ACommandResult,
    accept_worker_result,
    capture_review_audit,
)
from workro.exec_local import (
    CommandResult as ECommandResult,
    LANE_AUDIT,
    LANE_IMPLEMENT,
    LANE_NON_REPO,
    execute_local,
)
from workro.ledger import Ledger
from workro import orca_probe

ACCEPT_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "accept"

BASE_SHA = "1" * 40
TIP_SHA = "2" * 40
MOVED_TIP_SHA = "3" * 40
OTHER_SHA = "4" * 40
REPO_NAME = "example-org/sample-repo"
REPO_OWNER, REPO_SHORT = REPO_NAME.split("/", 1)
PUSH_URL = f"https://github.com/{REPO_NAME}.git"

SAMPLE_DIFF = (
    "diff --git a/src/workro/accept.py b/src/workro/accept.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/src/workro/accept.py\n"
    "+++ b/src/workro/accept.py\n"
    "@@ -1,2 +1,3 @@\n"
    " def compute_answer():\n"
    "-    return 41\n"
    "+    return 42\n"
)
SAMPLE_DIFF_SHA256 = hashlib.sha256(SAMPLE_DIFF.encode("utf-8")).hexdigest()


def _make_diff_raw_z(rows: Sequence[Tuple[str, str, str, str]]) -> str:
    return "".join(
        f":{old_mode} {new_mode} {'a' * 40} {'b' * 40} {status}\x00{path}\x00"
        for old_mode, new_mode, status, path in rows
    )


def _make_status_v2_z(
    *,
    tracked_dirty: Sequence[str] = (),
    untracked: Sequence[str] = (),
    ignored: Sequence[str] = (),
) -> str:
    parts: List[str] = []
    for p in tracked_dirty:
        parts.append(f"1 .M N... 100644 100644 100644 {'a' * 40} {'b' * 40} {p}\x00")
    for p in untracked:
        parts.append(f"? {p}\x00")
    for p in ignored:
        parts.append(f"! {p}\x00")
    return "".join(parts)


def _make_ls_files_v_z(entries: Sequence[Tuple[str, str]]) -> str:
    return "".join(f"{tag} {path}\x00" for tag, path in entries)


def _git_blob_sha1(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\x00".encode("ascii") + data).hexdigest()


def _make_ls_tree_z(entries: Sequence[Tuple[str, str, str, str]]) -> str:
    return "".join(f"{mode} {obj_type} {sha}\t{path}\x00" for mode, obj_type, sha, path in entries)


def _make_verdict(
    *,
    repo: str = REPO_NAME,
    base: str = BASE_SHA,
    tip: str = TIP_SHA,
    diff_sha256: str = SAMPLE_DIFF_SHA256,
    verdict: str = "approve",
) -> Dict[str, Any]:
    """Build strict 5-key verdict record (exact keys, zero aliases, zero self-declared trust fields)."""
    return {
        "repo": repo,
        "base": base,
        "tip": tip,
        "diff_sha256": diff_sha256,
        "verdict": verdict,
    }


def _make_audit_record(
    *,
    session: str = "sess-rev-1",
    node: str = "n-rev-1",
    repo: str = REPO_NAME,
    base: str = BASE_SHA,
    tip: str = TIP_SHA,
    diff_sha256: str = SAMPLE_DIFF_SHA256,
    commands: Optional[Any] = None,
    requested: str = "gpt-5.4",
    served: str = "gpt-5.4",
    swapped: Any = False,
) -> Dict[str, Any]:
    """Build strict 8-key Workro-captured audit record."""
    if commands is None:
        commands = [
            {
                "command": f"git diff {base}..{tip}",
                "exit_code": 0,
                "stdout": "+    return 42\n",
            }
        ]
    return {
        "session": session,
        "node": node,
        "repo": repo,
        "base": base,
        "tip": tip,
        "diff_sha256": diff_sha256,
        "commands": commands,
        "model_identity": {
            "requested": requested,
            "served": served,
            "swapped": swapped,
        },
    }


def _make_gh_pr_view_payload(
    *,
    number: int = 99,
    repo: str = REPO_NAME,
    url: Optional[str] = None,
    state: str = "OPEN",
    head_ref: str = "feat/w2-3-accept",
    head_oid: str = TIP_SHA,
    base_ref: str = "main",
    is_cross_repo: Any = False,
    head_repo: Optional[Any] = None,
    head_owner: Optional[Any] = None,
) -> Dict[str, Any]:
    owner, short_name = repo.split("/", 1)
    if url is None:
        url = f"https://github.com/{repo}/pull/{number}"
    if head_repo is None:
        head_repo = {"id": "R_sample1", "name": short_name, "nameWithOwner": repo}
    if head_owner is None:
        head_owner = {"id": "U_sample1", "login": owner, "name": "Example Org"}
    return {
        "number": number,
        "url": url,
        "state": state,
        "headRefName": head_ref,
        "headRefOid": head_oid,
        "baseRefName": base_ref,
        "isCrossRepository": is_cross_repo,
        "headRepository": head_repo,
        "headRepositoryOwner": head_owner,
    }


def _write_stub_index(git_dir: Path, entries: Sequence[Tuple[str, str]]) -> None:
    """Write a minimal real Git v3 index file encoding assume-unchanged (h) or skip-worktree (S) flags."""
    buf = bytearray(b"DIRC")
    buf.extend(struct.pack(">II", 3, len(entries)))
    for tag, rel_path in entries:
        entry = bytearray(60)
        flags = len(rel_path.encode("utf-8")) & 0x0FFF
        if tag == "h":
            flags |= 0x8000
        if tag == "S":
            flags |= 0x4000
        entry.extend(struct.pack(">H", flags))
        if tag == "S":
            entry.extend(struct.pack(">H", 0x4000))
        entry.extend(rel_path.encode("utf-8") + b"\x00")
        pad = (8 - (len(entry) % 8)) % 8
        entry.extend(b"\x00" * pad)
        buf.extend(entry)
    (git_dir / "index").write_bytes(bytes(buf))


def _create_stub_worktree(parent: Path, name: str = "worker", *, tip_sha: str = TIP_SHA) -> Path:
    wt = parent / name
    (wt / ".git").mkdir(parents=True, exist_ok=True)
    (wt / ".git" / "HEAD").write_text(f"{tip_sha}\n", encoding="utf-8")
    return wt


def _seed_review_split(ledger, repo, writer, reviews):
    roles = ("blind_primary", "blind_secondary", "security")
    assert len(reviews) == len(roles)
    split = [dict(id=writer, type="implement", source=dict(plan_sha256="a" * 64, approval="approval-1"))]
    split.extend(dict(id=node, type="review", hard_deps=[writer], review_role=role)
                 for node, role in zip(reviews, roles))
    graph = dict(item_ref="plan", kind="implement", draft_split=split)
    ledger.append_many([
        dict(type="handover", node="plan", node_type="implement", repo=repo, graph=json.dumps(graph)),
        dict(type="graph_accepted", node="plan"),
    ])


def _seed_writer_accept(
    ledger: Ledger,
    *,
    node: str = "n-1",
    repo: str = REPO_NAME,
    base_sha: str = BASE_SHA,
    tip_sha: str = TIP_SHA,
    diff_sha256: str = SAMPLE_DIFF_SHA256,
    family: str = "anthropic",
    ts: float = 490.0,
) -> None:
    ledger.append(
        {
            "type": "accept",
            "node": node,
            "node_type": "implement",
            "repo": repo,
            "commit": base_sha,
            "sha": tip_sha,
            "diff_sha256": diff_sha256,
            "family": family,
            "status": "accepted",
            "exit_code": 0,
            "timestamp": ts,
        }
    )


def _store_path_for(ledger: Ledger, subdir: str, node: str) -> Path:
    key = hashlib.sha256(node.encode("utf-8")).hexdigest()
    return Path(ledger.state_dir) / "evidence" / subdir / f"{key}.json"


class FakeRunner:
    """Deterministic fake command runner; records every call without touching network or Orca."""

    def __init__(
        self,
        *,
        worker_dir: Optional[Path] = None,
        main_dir: Optional[Path] = None,
        git_dir: str = ".git",
        git_common_dir: str = ".git",
        main_common_dir: Optional[str] = None,
        toplevel: Optional[str] = None,
        tip_sha: str = TIP_SHA,
        head_sequence: Optional[Sequence[str]] = None,
        is_ancestor: bool = True,
        diff_raw_rows: Optional[Sequence[Tuple[str, str, str, str]]] = None,
        tracked_dirty: Sequence[str] = (),
        untracked: Sequence[str] = (),
        ignored: Sequence[str] = (),
        ls_files_entries: Optional[Sequence[Tuple[str, str]]] = None,
        ls_tree_entries: Optional[Sequence[Tuple[str, str, str, str]]] = None,
        diff_text: str = SAMPLE_DIFF,
        audit_rc: int = 0,
        audit_stdout: Optional[str] = None,
        clone_rc: int = 0,
        checkout_rc: int = 0,
        checkout_head_sha: Optional[str] = None,
        verify_rc: int = 0,
        verify_stdout: str = "OK\n",
        verify_stderr: str = "",
        push_rc: int = 0,
        gh_create_rc: int = 0,
        gh_create_stdout: str = "https://github.com/example-org/sample-repo/pull/99\n",
        ls_remote_rc: int = 0,
        ls_remote_stdout: Optional[str] = None,
        gh_view_rc: int = 0,
        gh_view_stdout: Optional[str] = None,
    ) -> None:
        self.worker_dir = worker_dir
        self.main_dir = main_dir
        self.git_dir = git_dir
        self.git_common_dir = git_common_dir
        self.main_common_dir = main_common_dir
        self.toplevel = toplevel
        self.tip_sha = tip_sha
        self._head_seq = list(head_sequence) if head_sequence is not None else None
        self._head_idx = 0
        self.is_ancestor = is_ancestor
        self.diff_raw_rows = (
            list(diff_raw_rows)
            if diff_raw_rows is not None
            else [("100644", "100644", "M", "src/workro/accept.py")]
        )
        self.tracked_dirty = list(tracked_dirty)
        self.untracked = list(untracked)
        self.ignored = list(ignored)
        self.ls_files_entries = list(ls_files_entries) if ls_files_entries is not None else None
        self.ls_tree_entries = list(ls_tree_entries) if ls_tree_entries is not None else None
        self.diff_text = diff_text
        self.audit_rc = audit_rc
        self.audit_stdout = audit_stdout
        self.clone_rc = clone_rc
        self.checkout_rc = checkout_rc
        self.checkout_head_sha = checkout_head_sha
        self.verify_rc = verify_rc
        self.verify_stdout = verify_stdout
        self.verify_stderr = verify_stderr
        self.push_rc = push_rc
        self.gh_create_rc = gh_create_rc
        self.gh_create_stdout = gh_create_stdout
        self.ls_remote_rc = ls_remote_rc
        self.ls_remote_stdout = ls_remote_stdout
        self.gh_view_rc = gh_view_rc
        self.gh_view_stdout = gh_view_stdout
        self.calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []
        if self.worker_dir is not None:
            dot_git = self.worker_dir / ".git"
            if dot_git.is_dir() and not dot_git.is_symlink():
                init_head = self._head_seq[0] if self._head_seq else self.tip_sha
                (dot_git / "HEAD").write_text(f"{init_head}\n", encoding="utf-8")
                idx_p = dot_git / "index"
                if self.ls_files_entries is not None:
                    _write_stub_index(dot_git, self.ls_files_entries)
                elif idx_p.exists():
                    idx_p.unlink()

    def _scan_tracked_disk_files(self) -> List[Tuple[str, bytes]]:
        if self.worker_dir is None or not self.worker_dir.is_dir():
            return []
        excluded = set(self.untracked) | {p.rstrip("/") for p in self.ignored}
        out: List[Tuple[str, bytes]] = []
        for root, dirs, files in os.walk(self.worker_dir):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            for fname in sorted(files):
                full = Path(root) / fname
                if full.is_symlink() or not full.is_file():
                    continue
                rel = full.relative_to(self.worker_dir).as_posix()
                if rel in excluded or any(rel.startswith(ex + "/") for ex in excluded):
                    continue
                out.append((rel, full.read_bytes()))
        return out

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> ACommandResult:
        del timeout
        cmd = list(argv)
        self.calls.append((cmd, cwd, dict(env) if env is not None else None))
        if cmd[0] == "git":
            return self._handle_git(cmd)
        if cmd[0] == "gh":
            return self._handle_gh(cmd)
        if cmd[0] == "workro-local-audit":
            out = self.audit_stdout if self.audit_stdout is not None else json.dumps(_make_audit_record())
            return ACommandResult(self.audit_rc, out, "" if self.audit_rc == 0 else "audit error")
        if self._head_seq and len(self._head_seq) > 1 and self.worker_dir is not None:
            dot_git = self.worker_dir / ".git"
            if dot_git.is_dir() and not dot_git.is_symlink():
                (dot_git / "HEAD").write_text(f"{self._head_seq[-1]}\n", encoding="utf-8")
        return ACommandResult(self.verify_rc, self.verify_stdout, self.verify_stderr)

    def _extract_git_subcmd(self, cmd: List[str]) -> Tuple[Optional[str], str, List[str]]:
        repo_arg: Optional[str] = None
        i = 1
        while i < len(cmd):
            tok = cmd[i]
            if tok == "-C" and i + 1 < len(cmd):
                repo_arg = cmd[i + 1]
                i += 2
            elif tok == "-c" and i + 1 < len(cmd):
                i += 2
            else:
                return repo_arg, tok, cmd[i + 1 :]
        return repo_arg, "", []

    def _next_worker_head(self) -> str:
        if self._head_seq is None:
            return self.tip_sha
        val = self._head_seq[min(self._head_idx, len(self._head_seq) - 1)]
        self._head_idx += 1
        return val

    def _handle_git(self, cmd: List[str]) -> ACommandResult:
        repo_arg, sub, args = self._extract_git_subcmd(cmd)

        if sub == "init":
            if args:
                target = Path(args[-1])
                target.mkdir(parents=True, exist_ok=True)
                (target / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            return ACommandResult(0, "", "")

        if sub == "fetch":
            return ACommandResult(0, "", "")

        if sub == "for-each-ref":
            return ACommandResult(0, f"{self.tip_sha} commit\trefs/heads/src/HEAD\n", "")

        if sub == "rev-parse":
            if "--show-toplevel" in args and "--git-dir" in args and "--git-common-dir" in args:
                top = self.toplevel if self.toplevel is not None else (str(self.worker_dir) if self.worker_dir else ".")
                return ACommandResult(0, f"{top}\n{self.git_dir}\n{self.git_common_dir}\n", "")
            if args == ["--git-common-dir"]:
                if self.main_common_dir is not None:
                    return ACommandResult(0, f"{self.main_common_dir}\n", "")
                if self.main_dir is not None:
                    return ACommandResult(0, f"{self.main_dir / '.git'}\n", "")
                return ACommandResult(0, ".git\n", "")
            if "--verify" in args and ("HEAD^{commit}" in args or "refs/heads/src/HEAD^{commit}" in args):
                if repo_arg and "workro-verify-" in repo_arg:
                    sha = self.checkout_head_sha if self.checkout_head_sha is not None else self.tip_sha
                    return ACommandResult(0, f"{sha}\n", "")
                return ACommandResult(0, f"{self._next_worker_head()}\n", "")
            if "--verify" in args and args[-1].endswith("^{commit}"):
                return ACommandResult(0, f"{args[-1][:-len('^{commit}')]}\n", "")
            return ACommandResult(1, "", f"unhandled rev-parse: {args}")

        if sub == "merge-base":
            return ACommandResult(0 if self.is_ancestor else 1, "", "")

        if sub == "ls-files":
            if self.ls_files_entries is not None:
                return ACommandResult(0, _make_ls_files_v_z(self.ls_files_entries), "")
            entries = [("H", rel) for rel, _data in self._scan_tracked_disk_files()]
            return ACommandResult(0, _make_ls_files_v_z(entries), "")

        if sub == "ls-tree":
            if self.ls_tree_entries is not None:
                return ACommandResult(0, _make_ls_tree_z(self.ls_tree_entries), "")
            dirty_set = set(self.tracked_dirty)
            rows = [
                ("100644", "blob", _git_blob_sha1(data + b"\x00dirty" if rel in dirty_set else data), rel)
                for rel, data in self._scan_tracked_disk_files()
            ]
            return ACommandResult(0, _make_ls_tree_z(rows), "")

        if sub == "diff-tree":
            return ACommandResult(0, self.diff_text, "")

        if sub == "diff":
            if "--raw" in args:
                return ACommandResult(0, _make_diff_raw_z(self.diff_raw_rows), "")
            return ACommandResult(0, self.diff_text, "")

        if sub == "status":
            return ACommandResult(
                0,
                _make_status_v2_z(
                    tracked_dirty=self.tracked_dirty,
                    untracked=self.untracked,
                    ignored=self.ignored,
                ),
                "",
            )

        if sub == "clone":
            if self.clone_rc == 0:
                target = Path(args[-1])
                (target / ".git").mkdir(parents=True, exist_ok=True)
            return ACommandResult(self.clone_rc, "", "" if self.clone_rc == 0 else "clone failed")

        if sub == "checkout":
            return ACommandResult(self.checkout_rc, "", "" if self.checkout_rc == 0 else "checkout failed")

        if sub == "push":
            return ACommandResult(self.push_rc, "", "" if self.push_rc == 0 else "push rejected")

        if sub == "ls-remote":
            if self.ls_remote_stdout is not None:
                return ACommandResult(self.ls_remote_rc, self.ls_remote_stdout, "")
            ref = args[-1] if args else "refs/heads/feat"
            return ACommandResult(self.ls_remote_rc, f"{self.tip_sha}\t{ref}\n", "")

        return ACommandResult(1, "", f"unhandled git subcommand: {sub}")

    def _handle_gh(self, cmd: List[str]) -> ACommandResult:
        if cmd[:3] == ["gh", "pr", "create"]:
            return ACommandResult(
                self.gh_create_rc,
                self.gh_create_stdout if self.gh_create_rc == 0 else "",
                "" if self.gh_create_rc == 0 else "gh pr create error",
            )
        if cmd[:3] == ["gh", "pr", "view"]:
            if self.gh_view_stdout is not None:
                return ACommandResult(self.gh_view_rc, self.gh_view_stdout, "")
            branch = cmd[3]
            payload = _make_gh_pr_view_payload(head_ref=branch, head_oid=self.tip_sha)
            return ACommandResult(self.gh_view_rc, json.dumps(payload), "")
        return ACommandResult(1, "", f"unhandled gh command: {cmd}")


def _capture_and_accept_review(
    ledger: Ledger,
    tmp_root: Path,
    *,
    review_node: str = "n-rev-1",
    session: str = "sess-rev-1",
    repo: str = REPO_NAME,
    base_sha: str = BASE_SHA,
    tip_sha: str = TIP_SHA,
    diff_text: str = SAMPLE_DIFF,
    diff_sha256: str = SAMPLE_DIFF_SHA256,
    requested: str = "gpt-5.4",
    served: str = "gpt-5.4",
    swapped: bool = False,
    commands: Optional[List[Dict[str, Any]]] = None,
    verdict_value: str = "approve",
    ts: float = 90.0,
) -> str:
    """Run Workro's real trusted audit capture + read-only review intake, returning verdict_sha256."""
    rev_wt = _create_stub_worktree(tmp_root, f"rev_{review_node}_{int(ts)}")
    (rev_wt / "src" / "workro").mkdir(parents=True, exist_ok=True)
    (rev_wt / "src" / "workro" / "accept.py").write_text("def compute_answer():\n    return 42\n", encoding="utf-8")
    vdoc = _make_verdict(repo=repo, base=base_sha, tip=tip_sha, diff_sha256=diff_sha256, verdict=verdict_value)
    (rev_wt / "verdict.json").write_text(json.dumps(vdoc), encoding="utf-8")

    audit_doc = _make_audit_record(
        session=session,
        node=review_node,
        repo=repo,
        base=base_sha,
        tip=tip_sha,
        diff_sha256=diff_sha256,
        commands=commands,
        requested=requested,
        served=served,
        swapped=swapped,
    )
    runner = FakeRunner(
        worker_dir=rev_wt,
        tip_sha=tip_sha,
        diff_raw_rows=[],
        untracked=["verdict.json"],
        diff_text=diff_text,
        audit_stdout=json.dumps(audit_doc),
    )
    cap = capture_review_audit(
        ledger=ledger,
        node=review_node,
        session=session,
        repo=repo,
        base_sha=base_sha,
        tip_sha=tip_sha,
        diff_sha256=diff_sha256,
        audit_argv=["workro-local-audit", "--session", session],
        runner=runner,
    )
    assert cap.ok, f"capture_review_audit failed: {cap}"
    acc = accept_worker_result(
        ledger=ledger,
        worker_path=rev_wt,
        repo=repo,
        base_sha=base_sha,
        expected_tip=tip_sha,
        owned_files=[],
        node=review_node,
        readonly=True,
        verdict_file="verdict.json",
        runner=runner,
        now=ts,
    )
    assert acc.ok and acc.ledger_event is not None, f"review accept failed: {acc}"
    ref = acc.ledger_event["sample_ref"]
    assert ref.startswith("verdict:")
    return ref.split(":", 1)[1]

REPO_ROOT = Path(__file__).resolve().parent.parent
EXEC_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "exec_local"
E_BASE_SHA = "a" * 40
E_TIP_SHA = "b" * 40
DIFF_SHA256 = "c" * 64
PLAN_SHA256 = "d" * 64
SYNTH_PROJECT_ID = "proj_synth_demo_01"

TEST_ALLOWED_MODELS: Dict[str, tuple] = {
    "codex": ("gpt-5.4", "gpt-5.3-codex"),
    "grok": ("grok-4", "grok-3"),
    "cursor": ("composer-2.5",),
    "agy": ("gemini-2.5-pro", "claude-sonnet-4-6"),
    "claude": ("claude-sonnet-4-6",),
}

TEST_ROUTING_DOC: Dict[str, Any] = {
    "ratings": [
        {"id": "r-codex-1", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0},
        {"id": "r-codex-2", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.3-codex", "effort": "high", "priority": 1},
        {"id": "r-grok-1", "source": "owner line", "task_type": "review", "agent": "grok", "family": "xai", "group": "xai", "model": "grok-4", "effort": "high", "priority": 0},
        {"id": "r-cursor-1", "source": "owner line", "task_type": "implement", "agent": "cursor", "family": "cursor", "group": "cursor", "model": "composer-2.5", "effort": "high", "priority": 0},
        {"id": "r-agy-1", "source": "owner line", "task_type": "implement", "agent": "agy", "family": "google", "group": "google", "model": "gemini-2.5-pro", "effort": "high", "priority": 0},
        {"id": "r-agy-2", "source": "owner line", "task_type": "implement", "agent": "agy", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "priority": 1},
        {"id": "r-claude-1", "source": "owner line", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-sonnet-4-6", "effort": "high", "priority": 0},
    ],
    "groups": {"openai": ["openai"], "xai": ["xai"], "cursor": ["cursor"], "google": ["google"], "anthropic": ["anthropic"]},
    "group_members": {},
}

# Assemble synthetic secret payloads from fragments so repo boundary scanners never flag literals.
_SYNTHETIC_SK = "sk" + "-placeholder1234567890"
_SYNTHETIC_GH = "gh" + "p_placeholder1234567890abcdef"
_SYNTHETIC_EMAIL = "user-a" + "@" + "example.invalid"


def _orca_workers_json(local_active: int = 1, remote_active: int = 1, exited_local: int = 1) -> str:
    workers: List[Dict[str, Any]] = []
    for i in range(local_active):
        workers.append({
            "dispatchId": f"ctx_local_active_{i + 1:04d}",
            "taskId": f"task_{i + 1:04d}",
            "state": "ready",
            "liveness": "live",
            "terminalState": "active",
            "host": "local",
        })
    for i in range(remote_active):
        workers.append({
            "dispatchId": f"ctx_remote_active_{i + 1:04d}",
            "taskId": f"task_r_{i + 1:04d}",
            "state": "ready",
            "liveness": "live",
            "terminalState": "active",
            "host": "remote-a",
        })
    for i in range(exited_local):
        workers.append({
            "dispatchId": f"ctx_local_exited_{i + 1:04d}",
            "taskId": f"task_e_{i + 1:04d}",
            "state": "succeeded",
            "liveness": "exited",
            "terminalState": "released",
            "host": "local",
        })
    return json.dumps({"ok": True, "result": {"workers": workers}})


def _ps_outputs(external_procs: int = 2) -> tuple:
    comm_lines = ["100 S launchd", "101 S python3"]
    args_lines = ["100 /sbin/launchd", "101 python3 -m http.server"]
    for i in range(external_procs):
        pid = 2000 + i
        comm_lines.append(f"{pid} S claude")
        args_lines.append(f"{pid} claude -p task-{i}")
    return "\n".join(comm_lines) + "\n", "\n".join(args_lines) + "\n"


def _make_valid_dispatch(base_lane: str = LANE_IMPLEMENT, **overrides: Any) -> Dict[str, Any]:
    if base_lane == LANE_IMPLEMENT:
        rec: Dict[str, Any] = {
            "node_id": "n-impl-1",
            "task_id": "task-demo-1",
            "attempt_id": 1,
            "lane": LANE_IMPLEMENT,
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account_handle": "acct-a1",
            "target_repo_key": "owner/demo-repo",
            "base_sha": E_BASE_SHA,
            "owned_files": ["src/app.py", "tests/test_app.py"],
            "spec_text": "Implement bounded change in src/app.py.",
        }
    elif base_lane == LANE_AUDIT:
        rec = {
            "node_id": "n-rev-1",
            "task_id": "task-demo-1",
            "attempt_id": 1,
            "lane": LANE_AUDIT,
            "agent": "grok",
            "model": "grok-4",
            "effort": "high",
            "account_handle": "acct-b1",
            "target_repo_key": "owner/demo-repo",
            "base_sha": E_BASE_SHA,
            "owned_files": [],
            "spec_text": "Audit diff read-only against base.",
        }
    else:
        rec = {
            "node_id": "n-nonrepo-1",
            "task_id": "task-demo-2",
            "attempt_id": 1,
            "lane": LANE_NON_REPO,
            "agent": "grok",
            "model": "grok-4",
            "effort": "medium",
            "account_handle": "acct-b1",
            "target_repo_key": None,
            "base_sha": None,
            "owned_files": [],
            "spec_text": "Run local non-repo diagnostic check.",
        }
    rec.update(overrides)
    return rec


class _FakeEnv:
    """Offline temp harness: WORKRO_STATE_DIR, WORKRO_CONFIG_DIR, fake target repo, fake entries."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.state_dir = self.root / "state"
        self.config_dir = self.root / "config"
        self.repo_dir = self.root / "repos" / "demo-repo"
        self.bin_dir = self.root / "bin"
        self.state_dir.mkdir(parents=True)
        self.config_dir.mkdir(parents=True)
        (self.repo_dir / ".git").mkdir(parents=True)
        (self.repo_dir / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
        self.bin_dir.mkdir(parents=True)

        self.non_repo_script = self.bin_dir / "non-repo-entry.sh"
        self.non_repo_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        self.ledger = Ledger(str(self.state_dir))
        self.write_lanes()
        self.write_exec_config()
        write_routing(self.config_dir)
        write_limits(self.config_dir)

    def write_lanes(self, lanes: Optional[List[Dict[str, Any]]] = None) -> Path:
        if lanes is None:
            doc = json.loads((EXEC_FIXTURES_DIR / "lanes.example.json").read_text(encoding="utf-8"))
            for item in doc["lanes"]:
                if item.get("id") == LANE_AUDIT:
                    item["entry"] = "orca orchestration worker-start"
                    item["submit_point"] = "orca_worker_start_invoked"
                elif item.get("id") == LANE_NON_REPO:
                    item["entry"] = str(self.non_repo_script)
        else:
            doc = {"lanes": lanes}
        path = self.config_dir / "lanes.json"
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return path

    def write_exec_config(
        self,
        *,
        repos: Optional[Dict[str, str]] = None,
        entries: Optional[Dict[str, Any]] = None,
        repo_selectors: Optional[Dict[str, str]] = None,
        worktree_selectors: Optional[Dict[str, str]] = None,
        agents: Optional[Dict[str, str]] = None,
    ) -> Path:
        doc: Dict[str, Any] = {
            "repos": {"owner/demo-repo": str(self.repo_dir)} if repos is None else repos,
            "repo_selectors": {"owner/demo-repo": f"id:{SYNTH_PROJECT_ID}"} if repo_selectors is None else repo_selectors,
            "entries": {
                "local_non_repo": str(self.non_repo_script),
                "orca_cmd": "orca",
                "git_cmd": "git",
            }
            if entries is None
            else entries,
        }
        if worktree_selectors is not None:
            doc["worktree_selectors"] = worktree_selectors
        if agents is not None:
            doc["agents"] = agents
        path = self.config_dir / "local-exec.json"
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        return path


def _make_fake_runner(
    env_harness: _FakeEnv,
    *,
    local_active_workers: int = 1,
    external_procs: int = 2,
    orca_list_rc: int = 0,
    orca_list_out: Optional[str] = None,
    ps_rc: int = 0,
    base_exists: bool = True,
    probe_help_out: Optional[str] = None,
    probe_help_rc: int = 0,
    probe_repo_list_out: Optional[str] = None,
    probe_repo_list_rc: int = 0,
    registered_project_ids: Sequence[str] = (SYNTH_PROJECT_ID,),
    worker_start_result: Optional[Any] = None,
    worker_start_exc: Optional[BaseException] = None,
    release_result: Optional[Any] = None,
    release_exc: Optional[BaseException] = None,
    stop_result: Optional[Any] = None,
    stop_exc: Optional[BaseException] = None,
    non_repo_result: Optional[Any] = None,
    non_repo_exc: Optional[BaseException] = None,
) -> Callable[..., ECommandResult]:
    """Single injectable fake runner driven by the shared orca_probe contract."""
    calls: List[Dict[str, Any]] = []
    ps_comm, ps_args = _ps_outputs(external_procs)

    def runner(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> ECommandResult:
        cmd = list(argv)
        calls.append({"argv": cmd, "cwd": cwd, "env": dict(env) if env is not None else None, "timeout": timeout})

        # readings: capacity.sh
        if len(cmd) >= 2 and cmd[0] == "bash" and "capacity.sh" in cmd[1]:
            return ECommandResult(returncode=1, stdout="")

        # readings: ps
        if cmd and cmd[0] == "ps":
            if ps_rc != 0:
                return ECommandResult(returncode=ps_rc, stdout="")
            if "pid=,stat=,comm=" in " ".join(cmd):
                return ECommandResult(returncode=0, stdout=ps_comm)
            if "pid=,args=" in " ".join(cmd):
                return ECommandResult(returncode=0, stdout=ps_args)
            raise AssertionError(f"Unexpected ps invocation: {cmd}")

        # readings: orca orchestration worker-list
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-list":
            out = orca_list_out if orca_list_out is not None else _orca_workers_json(local_active=local_active_workers)
            return ECommandResult(returncode=orca_list_rc, stdout=out)

        # probe: orca orchestration worker-start --help
        if len(cmd) >= 4 and cmd[1] == "orchestration" and cmd[2] == "worker-start" and cmd[3] == "--help":
            out = probe_help_out if probe_help_out is not None else orca_probe.build_fake_worker_start_help()
            return ECommandResult(returncode=probe_help_rc, stdout=out)

        # probe: orca repo list
        if len(cmd) >= 3 and cmd[1] == "repo" and cmd[2] == "list":
            out = (
                probe_repo_list_out
                if probe_repo_list_out is not None
                else orca_probe.build_fake_repo_list_json([
                    {"id": pid, "path": str(env_harness.repo_dir), "displayName": pid}
                    for pid in registered_project_ids
                ])
            )
            return ECommandResult(returncode=probe_repo_list_rc, stdout=out)

        # git commands (engine clean-repo fetch + base_sha & committed AGENTS.md verification; Orca creates worktrees)
        if cmd and cmd[0] == "git":
            if "init" in cmd or "fetch" in cmd:
                return ECommandResult(returncode=0, stdout="")
            if "-C" in cmd and "rev-parse" in cmd and "--verify" in cmd:
                ref = cmd[-1]
                if ref.endswith("^{commit}"):
                    if not base_exists:
                        return ECommandResult(returncode=128, stdout="", stderr="fatal: Needed a single revision")
                    return ECommandResult(returncode=0, stdout=ref.split("^", 1)[0] + "\n")
            committed_agents = getattr(env_harness, "committed_agents_md", None)
            if committed_agents is None and (env_harness.repo_dir / "AGENTS.md").is_file():
                committed_agents = (env_harness.repo_dir / "AGENTS.md").read_bytes()
            if "ls-tree" in cmd and cmd[-1] == "AGENTS.md":
                if committed_agents is None or committed_agents is False:
                    return ECommandResult(returncode=0, stdout="")
                mode = getattr(env_harness, "committed_agents_mode", "100644")
                return ECommandResult(returncode=0, stdout=f"{mode} blob {'1' * 40}\tAGENTS.md\n")
            if "cat-file" in cmd and "-s" in cmd and cmd[-1].endswith(":AGENTS.md"):
                if committed_agents is None or committed_agents is False:
                    return ECommandResult(returncode=128, stdout="", stderr="fatal: Not a valid object name")
                return ECommandResult(returncode=0, stdout=f"{len(committed_agents)}\n")
            if "show" in cmd and cmd[-1].endswith(":AGENTS.md"):
                if committed_agents is None or committed_agents is False:
                    return ECommandResult(returncode=128, stdout="", stderr="fatal: Path 'AGENTS.md' does not exist")
                return ECommandResult(returncode=0, stdout=committed_agents.decode("utf-8"))
            raise AssertionError(f"Unexpected git command: {cmd}")

        # orca orchestration worker-release
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-release":
            if release_exc is not None:
                raise release_exc
            if callable(release_result):
                return release_result(cmd)
            if release_result is not None:
                return release_result
            return ECommandResult(returncode=0, stdout="released\n")

        # orca orchestration worker-stop
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-stop":
            if stop_exc is not None:
                raise stop_exc
            if callable(stop_result):
                return stop_result(cmd)
            if stop_result is not None:
                return stop_result
            return ECommandResult(returncode=0, stdout="stopped\n")

        # orca orchestration worker-start
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-start":
            if worker_start_exc is not None:
                raise worker_start_exc
            if worker_start_result is not None:
                return worker_start_result
            parsed_args, val_err = orca_probe.validate_worker_start_argv(cmd, orca_cmd=cmd[0])
            if val_err is not None or parsed_args is None:
                return ECommandResult(returncode=1, stdout="", stderr=f"error_code={val_err or 'invalid_arguments'}")
            fake_ws = env_harness.root / "orca-workspaces" / f"ws-{len(calls)}"
            fake_ws.mkdir(parents=True, exist_ok=True)
            repo_id = orca_probe.extract_repo_project_id(parsed_args["--repo"]) or SYNTH_PROJECT_ID
            receipt_line = orca_probe.format_receipt_line(
                "ctx_worker_0001",
                agent=parsed_args["--agent"],
                model=parsed_args["--model"],
                workspace=f"{repo_id}::{fake_ws}",
            )
            return ECommandResult(returncode=0, stdout=receipt_line + "\n")

        # local non-repo entry
        if cmd and cmd[0] == str(env_harness.non_repo_script):
            if non_repo_exc is not None:
                raise non_repo_exc
            if non_repo_result is not None:
                return non_repo_result
            return ECommandResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "completed", "dispatchId": "ctx_nonrepo_0001"}),
            )

        raise AssertionError(f"Unexpected external command: {cmd}")

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _mp_race_worker(
    state_dir: str,
    config_dir: str,
    repo_dir: str,
    attempt_id: int,
    barrier: Any,
    launch_count: Any,
    result_queue: Any,
) -> None:
    """Top-level picklable worker for cross-process check-and-submit atomicity test."""
    ledger = Ledger(state_dir)
    ps_comm, ps_args = _ps_outputs(1)
    repo_real = os.path.realpath(repo_dir)

    def runner(
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> ECommandResult:
        cmd = list(argv)
        if len(cmd) >= 2 and cmd[0] == "bash" and "capacity.sh" in cmd[1]:
            return ECommandResult(returncode=1, stdout="")
        if cmd and cmd[0] == "ps":
            return ECommandResult(returncode=0, stdout=ps_comm if "comm=" in " ".join(cmd) else ps_args)
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-list":
            return ECommandResult(returncode=0, stdout=_orca_workers_json(local_active=0))
        if len(cmd) >= 4 and cmd[1] == "orchestration" and cmd[2] == "worker-start" and cmd[3] == "--help":
            return ECommandResult(returncode=0, stdout=orca_probe.build_fake_worker_start_help())
        if len(cmd) >= 3 and cmd[1] == "repo" and cmd[2] == "list":
            return ECommandResult(
                returncode=0,
                stdout=orca_probe.build_fake_repo_list_json([{"id": SYNTH_PROJECT_ID, "path": repo_dir}]),
            )
        if cmd and cmd[0] == "git" and ("init" in cmd or "fetch" in cmd):
            return ECommandResult(returncode=0, stdout="")
        if cmd and cmd[0] == "git" and "-C" in cmd and "rev-parse" in cmd and "--verify" in cmd:
            ref = cmd[-1]
            sha = E_BASE_SHA if ref == "HEAD" else ref.split("^", 1)[0]
            return ECommandResult(returncode=0, stdout=f"{sha}\n")
        if cmd and cmd[0] == "git" and "ls-tree" in cmd and cmd[-1] == "AGENTS.md":
            return ECommandResult(returncode=0, stdout=f"100644 blob {'1' * 40}\tAGENTS.md\n")
        if cmd and cmd[0] == "git" and "cat-file" in cmd and "-s" in cmd and cmd[-1].endswith(":AGENTS.md"):
            raw_a = (Path(repo_dir) / "AGENTS.md").read_bytes()
            return ECommandResult(returncode=0, stdout=f"{len(raw_a)}\n")
        if cmd and cmd[0] == "git" and "show" in cmd and cmd[-1].endswith(":AGENTS.md"):
            return ECommandResult(returncode=0, stdout=(Path(repo_dir) / "AGENTS.md").read_text(encoding="utf-8"))
        if len(cmd) >= 3 and cmd[1] == "orchestration" and cmd[2] == "worker-start":
            with launch_count.get_lock():
                launch_count.value += 1
            time.sleep(0.08)
            return ECommandResult(
                returncode=0,
                stdout=orca_probe.format_receipt_line(f"ctx_mp_000{attempt_id}") + "\n",
            )
        raise AssertionError(f"Unexpected command in mp worker: {cmd} (repo={repo_real})")

    barrier.wait(timeout=10.0)
    res = execute_local(
        _make_valid_dispatch(LANE_IMPLEMENT, task_id="task-mp-race", attempt_id=attempt_id),
        ledger=ledger,
        runner=runner,
        config_dir=config_dir,
        now=1700000000.0 + float(attempt_id),
    )
    result_queue.put((attempt_id, res.status, res.reason))

_EXEC_PASSTHROUGH = {
    "ledger",
    "config_dir",
    "exec_config",
    "lanes_config",
    "lanes_path",
    "state_dir",
    "limits_path",
    "allowed_models_by_agent",
    "now",
    "timeout_s",
    "item",
    "pre_submit_check",
}


def run_exec(h: Any, runner: Any, base_lane: str = LANE_IMPLEMENT, **kw: Any) -> Any:
    """execute_local(_make_valid_dispatch(...), ledger=h.ledger, runner=runner, config_dir=h.config_dir, ...)."""
    exec_kw = {key: kw.pop(key) for key in list(kw) if key in _EXEC_PASSTHROUGH}
    exec_kw.setdefault("ledger", h.ledger)
    exec_kw.setdefault("config_dir", h.config_dir)
    exec_kw["runner"] = runner
    return execute_local(_make_valid_dispatch(base_lane, **kw), **exec_kw)


def vre(verdict: Any, runner: Any, repo_path: Any, **kw: Any) -> Any:
    """verify_review_evidence with the repeated repo and base binding.

    writer_family is forwarded only when the caller passed it. The product
    default is None, so a helper default of "anthropic" would change cases
    that omit the argument.
    """
    from workro.accept import verify_review_evidence

    return verify_review_evidence(
        verdict,
        repo_path=repo_path,
        expected_repo=REPO_NAME,
        expected_base=BASE_SHA,
        runner=runner,
        **kw,
    )


def awr(ledger: Any, worker: Any, runner: Any, **kw: Any) -> Any:
    """accept_worker_result with the repeated ledger/worker/repo/base binding."""
    return accept_worker_result(
        ledger=ledger,
        worker_path=worker,
        repo=REPO_NAME,
        base_sha=BASE_SHA,
        runner=runner,
        **kw,
    )


def orca_lane(lane_id: Any, **extra: Any) -> Dict[str, Any]:
    """Operator local lane row. extra overrides the live worker-start defaults."""
    doc: Dict[str, Any] = {
        "id": lane_id,
        "placement": "local",
        "status": "live",
        "entry": "orca orchestration worker-start",
        "submit_point": "orca_worker_start_invoked",
        "reject_codes": [17],
    }
    doc.update(extra)
    return doc


def write_routing(config_dir: Path, doc: Any = None) -> Path:
    path = Path(config_dir) / "routing.json"
    path.write_text(json.dumps(TEST_ROUTING_DOC if doc is None else doc), encoding="utf-8")
    return path


def write_limits(
    config_dir: Path,
    *,
    freshness_s: Any = 600,
    local_workers: Any = None,
    external_procs: Any = 12,
) -> Path:
    if local_workers is None:
        local_workers = [2, 3]
    path = Path(config_dir) / "limits.json"
    path.write_text(
        json.dumps({
            "freshness_s": {"value": freshness_s} if not isinstance(freshness_s, dict) else freshness_s,
            "local_workers": {"value": local_workers} if not isinstance(local_workers, dict) else local_workers,
            "external_procs": {"value": external_procs} if not isinstance(external_procs, dict) else external_procs,
        }),
        encoding="utf-8",
    )
    return path


@contextmanager
def fake_env() -> Any:
    """config_test_dir plus the offline _FakeEnv harness."""
    with config_test_dir() as td:
        yield _FakeEnv(Path(td))


class AcceptTmpCase(unittest.TestCase):
    """Temp worktree / ledger / policy scaffold shared by accept TestCases."""

    __test__ = False
    tmp_prefix = "workro-accept-test-"
    make_worker = True
    make_main = False
    make_ledger = False
    make_source_file = False
    load_policy = False
    with_writer_actual = False

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix=self.tmp_prefix)))
        if self.make_ledger:
            self.state_dir = self.tmp / "state"
            self.ledger = Ledger(str(self.state_dir))
        if self.make_worker:
            self.worker = _create_stub_worktree(self.tmp, "worker")
        if self.make_main:
            self.main = _create_stub_worktree(self.tmp, "main")
        if self.make_source_file:
            (self.worker / "src" / "workro").mkdir(parents=True, exist_ok=True)
            (self.worker / "src" / "workro" / "accept.py").write_text(
                "def compute_answer():\n    return 42\n", encoding="utf-8"
            )
        if self.load_policy:
            self.policy = json.loads((ACCEPT_FIXTURES_DIR / "policy_sample.json").read_text(encoding="utf-8"))
        if self.with_writer_actual:
            self.writer_actual = {"family": "anthropic", "served_model": "claude-opus-5-5"}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
