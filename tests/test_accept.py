"""Unit, real-git negative, and E2E tests for zero-trust acceptance (W2-3 / Plan §8.2, §8.4, §10)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from workro import accept as workro_accept
from workro.accept import (
    CommandResult,
    accept_worker_result,
    capture_review_audit,
    compute_diff_sha256,
    default_runner,
    extract_and_verify_worktree_tip,
    extract_diff_changed_lines,
    inspect_worktree,
    open_pr,
    owned_patterns_overlap,
    path_within_owned_files,
    resolve_worktree_git_source,
    run_verify_commands,
    verify_review_evidence,
)
from workro.ledger import ALLOWED_KEYS, Ledger, validate_event
from workro.scheduler import Scheduler

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "accept"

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
    ) -> CommandResult:
        del timeout
        cmd = list(argv)
        self.calls.append((cmd, cwd, dict(env) if env is not None else None))
        if cmd[0] == "git":
            return self._handle_git(cmd)
        if cmd[0] == "gh":
            return self._handle_gh(cmd)
        if cmd[0] == "workro-local-audit":
            out = self.audit_stdout if self.audit_stdout is not None else json.dumps(_make_audit_record())
            return CommandResult(self.audit_rc, out, "" if self.audit_rc == 0 else "audit error")
        if self._head_seq and len(self._head_seq) > 1 and self.worker_dir is not None:
            dot_git = self.worker_dir / ".git"
            if dot_git.is_dir() and not dot_git.is_symlink():
                (dot_git / "HEAD").write_text(f"{self._head_seq[-1]}\n", encoding="utf-8")
        return CommandResult(self.verify_rc, self.verify_stdout, self.verify_stderr)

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

    def _handle_git(self, cmd: List[str]) -> CommandResult:
        repo_arg, sub, args = self._extract_git_subcmd(cmd)

        if sub == "init":
            if args:
                target = Path(args[-1])
                target.mkdir(parents=True, exist_ok=True)
                (target / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            return CommandResult(0, "", "")

        if sub == "fetch":
            return CommandResult(0, "", "")

        if sub == "for-each-ref":
            return CommandResult(0, f"{self.tip_sha} commit\trefs/heads/src/HEAD\n", "")

        if sub == "rev-parse":
            if "--show-toplevel" in args and "--git-dir" in args and "--git-common-dir" in args:
                top = self.toplevel if self.toplevel is not None else (str(self.worker_dir) if self.worker_dir else ".")
                return CommandResult(0, f"{top}\n{self.git_dir}\n{self.git_common_dir}\n", "")
            if args == ["--git-common-dir"]:
                if self.main_common_dir is not None:
                    return CommandResult(0, f"{self.main_common_dir}\n", "")
                if self.main_dir is not None:
                    return CommandResult(0, f"{self.main_dir / '.git'}\n", "")
                return CommandResult(0, ".git\n", "")
            if "--verify" in args and ("HEAD^{commit}" in args or "refs/heads/src/HEAD^{commit}" in args):
                if repo_arg and "workro-verify-" in repo_arg:
                    sha = self.checkout_head_sha if self.checkout_head_sha is not None else self.tip_sha
                    return CommandResult(0, f"{sha}\n", "")
                return CommandResult(0, f"{self._next_worker_head()}\n", "")
            if "--verify" in args and args[-1].endswith("^{commit}"):
                return CommandResult(0, f"{args[-1][:-len('^{commit}')]}\n", "")
            return CommandResult(1, "", f"unhandled rev-parse: {args}")

        if sub == "merge-base":
            return CommandResult(0 if self.is_ancestor else 1, "", "")

        if sub == "ls-files":
            if self.ls_files_entries is not None:
                return CommandResult(0, _make_ls_files_v_z(self.ls_files_entries), "")
            entries = [("H", rel) for rel, _data in self._scan_tracked_disk_files()]
            return CommandResult(0, _make_ls_files_v_z(entries), "")

        if sub == "ls-tree":
            if self.ls_tree_entries is not None:
                return CommandResult(0, _make_ls_tree_z(self.ls_tree_entries), "")
            dirty_set = set(self.tracked_dirty)
            rows = [
                ("100644", "blob", _git_blob_sha1(data + b"\x00dirty" if rel in dirty_set else data), rel)
                for rel, data in self._scan_tracked_disk_files()
            ]
            return CommandResult(0, _make_ls_tree_z(rows), "")

        if sub == "diff":
            if "--raw" in args:
                return CommandResult(0, _make_diff_raw_z(self.diff_raw_rows), "")
            return CommandResult(0, self.diff_text, "")

        if sub == "status":
            return CommandResult(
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
            return CommandResult(self.clone_rc, "", "" if self.clone_rc == 0 else "clone failed")

        if sub == "checkout":
            return CommandResult(self.checkout_rc, "", "" if self.checkout_rc == 0 else "checkout failed")

        if sub == "push":
            return CommandResult(self.push_rc, "", "" if self.push_rc == 0 else "push rejected")

        if sub == "ls-remote":
            if self.ls_remote_stdout is not None:
                return CommandResult(self.ls_remote_rc, self.ls_remote_stdout, "")
            ref = args[-1] if args else "refs/heads/feat"
            return CommandResult(self.ls_remote_rc, f"{self.tip_sha}\t{ref}\n", "")

        return CommandResult(1, "", f"unhandled git subcommand: {sub}")

    def _handle_gh(self, cmd: List[str]) -> CommandResult:
        if cmd[:3] == ["gh", "pr", "create"]:
            return CommandResult(
                self.gh_create_rc,
                self.gh_create_stdout if self.gh_create_rc == 0 else "",
                "" if self.gh_create_rc == 0 else "gh pr create error",
            )
        if cmd[:3] == ["gh", "pr", "view"]:
            if self.gh_view_stdout is not None:
                return CommandResult(self.gh_view_rc, self.gh_view_stdout, "")
            branch = cmd[3]
            payload = _make_gh_pr_view_payload(head_ref=branch, head_oid=self.tip_sha)
            return CommandResult(self.gh_view_rc, json.dumps(payload), "")
        return CommandResult(1, "", f"unhandled gh command: {cmd}")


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


class TestInspectWorktree(unittest.TestCase):
    """Tests for zero-trust worktree intake (Plan §8.4, P0-1, P0-2, P0-3)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workro-accept-test-"))
        self.worker = _create_stub_worktree(self.tmp, "worker")
        self.main = _create_stub_worktree(self.tmp, "main")
        (self.worker / "src" / "workro").mkdir(parents=True, exist_ok=True)
        (self.worker / "src" / "workro" / "accept.py").write_text(
            "def compute_answer():\n    return 42\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_isolated_write_worktree_passes(self) -> None:
        (self.worker / "tests" / "fixtures" / "accept" / "nested").mkdir(parents=True, exist_ok=True)
        (self.worker / "tests" / "fixtures" / "accept" / "nested" / "sample.json").write_text("{}\n", encoding="utf-8")
        runner = FakeRunner(
            worker_dir=self.worker,
            main_dir=self.main,
            diff_raw_rows=[
                ("100644", "100644", "M", "src/workro/accept.py"),
                ("000000", "100644", "A", "tests/fixtures/accept/nested/sample.json"),
            ],
        )
        res = inspect_worktree(
            self.worker,
            BASE_SHA,
            ["src/workro/accept.py", "tests/fixtures/accept/**"],
            main_repo_path=self.main,
            runner=runner,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.base_sha, BASE_SHA)
        self.assertEqual(res.tip_sha, TIP_SHA)
        self.assertEqual(res.diff_sha256, SAMPLE_DIFF_SHA256)
        self.assertEqual(
            res.changed_files,
            ("src/workro/accept.py", "tests/fixtures/accept/nested/sample.json"),
        )

    def test_valid_readonly_review_worktree_with_strict_verdict_file_passes(self) -> None:
        (self.worker / "verdict.json").write_text(json.dumps(_make_verdict()), encoding="utf-8")
        runner = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["verdict.json"],
            diff_text=SAMPLE_DIFF,
        )
        res = inspect_worktree(
            self.worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file="verdict.json",
            expected_tip=TIP_SHA,
            runner=runner,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.readonly)
        self.assertEqual(res.verdict_file, "verdict.json")
        self.assertEqual(res.changed_files, ())

    def test_negative_p0_1_lossy_path_backslash_and_control_chars_rejected(self) -> None:
        self.assertFalse(path_within_owned_files("a\\note", ["a/note"]))
        self.assertFalse(path_within_owned_files("a/note ", ["a/note"]))
        self.assertFalse(path_within_owned_files("a\tnote", ["a*"]))
        self.assertFalse(path_within_owned_files("./a/note", ["a/note"]))
        self.assertFalse(path_within_owned_files("a//note", ["a/note"]))

        runner = FakeRunner(
            worker_dir=self.worker,
            diff_raw_rows=[("000000", "100644", "A", "a\\note")],
        )
        res = inspect_worktree(self.worker, BASE_SHA, ["a/note"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "invalid_path")

    def test_negative_p0_2_readonly_index_flags_and_ignored_file_rejected(self) -> None:
        (self.worker / "verdict.json").write_text(json.dumps(_make_verdict()), encoding="utf-8")

        r_skip = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["verdict.json"],
            ls_files_entries=[("S", "src/workro/accept.py")],
        )
        res_skip = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=r_skip
        )
        self.assertFalse(res_skip.ok)
        self.assertEqual(res_skip.reason, "index_flag_rejected")

        r_assume = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["verdict.json"],
            ls_files_entries=[("h", "src/workro/accept.py")],
        )
        res_assume = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=r_assume
        )
        self.assertFalse(res_assume.ok)
        self.assertEqual(res_assume.reason, "index_flag_rejected")

        (self.worker / "secret.ign").write_text("ignored payload\n", encoding="utf-8")
        r_ign = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["verdict.json"],
            ignored=["secret.ign"],
        )
        res_ign = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=r_ign
        )
        self.assertFalse(res_ign.ok)
        self.assertEqual(res_ign.reason, "readonly_unexpected_output")

    def test_negative_p0_3_readonly_without_verdict_file_or_dup_keys_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker, tip_sha=BASE_SHA, diff_raw_rows=[], diff_text="")
        res_none = inspect_worktree(self.worker, BASE_SHA, [], readonly=True, verdict_file=None, runner=runner)
        self.assertFalse(res_none.ok)
        self.assertEqual(res_none.reason, "missing_verdict_file")

        (self.worker / "verdict.json").write_text("{not-json", encoding="utf-8")
        r_bad = FakeRunner(worker_dir=self.worker, tip_sha=BASE_SHA, diff_raw_rows=[], untracked=["verdict.json"], diff_text="")
        res_bad = inspect_worktree(self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", runner=r_bad)
        self.assertFalse(res_bad.ok)
        self.assertEqual(res_bad.reason, "invalid_verdict_file")

        # Duplicate JSON key inside verdict.json -> rejected
        dup_verdict_raw = (
            f'{{"repo":"{REPO_NAME}","base":"{BASE_SHA}","tip":"{TIP_SHA}",'
            f'"diff_sha256":"{SAMPLE_DIFF_SHA256}","verdict":"reject","verdict":"approve"}}'
        )
        (self.worker / "verdict.json").write_text(dup_verdict_raw, encoding="utf-8")
        r_dup = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, diff_raw_rows=[], untracked=["verdict.json"])
        res_dup = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=r_dup
        )
        self.assertFalse(res_dup.ok)
        self.assertEqual(res_dup.reason, "invalid_verdict_file")

    def test_negative_symlink_on_disk_and_dangling_rejected(self) -> None:
        os.symlink(self.worker / "src" / "workro" / "accept.py", self.worker / "src" / "workro" / "link.py")
        runner = FakeRunner(worker_dir=self.worker)
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/**"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "symlink_rejected")

        os.unlink(self.worker / "src" / "workro" / "link.py")
        os.symlink(self.worker / "does_not_exist.txt", self.worker / "dangling_link")
        res2 = inspect_worktree(self.worker, BASE_SHA, ["src/workro/**"], runner=runner)
        self.assertFalse(res2.ok)
        self.assertEqual(res2.reason, "symlink_rejected")

    def test_negative_committed_git_symlink_mode_rejected(self) -> None:
        runner = FakeRunner(
            worker_dir=self.worker,
            diff_raw_rows=[("000000", "120000", "A", "src/workro/link.py")],
        )
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/**"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "symlink_rejected")

    def test_negative_fifo_non_regular_file_rejected(self) -> None:
        os.mkfifo(self.worker / "src" / "workro" / "pipe.fifo")
        runner = FakeRunner(worker_dir=self.worker)
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/**"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "non_regular_file_rejected")

    def test_negative_committed_gitlink_mode_rejected(self) -> None:
        runner = FakeRunner(
            worker_dir=self.worker,
            diff_raw_rows=[("000000", "160000", "A", "src/workro/submod")],
        )
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/**"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "non_regular_file_rejected")

    def test_negative_dot_git_path_component_rejected(self) -> None:
        (self.worker / "src" / ".git").mkdir(parents=True, exist_ok=True)
        runner = FakeRunner(worker_dir=self.worker)
        res = inspect_worktree(self.worker, BASE_SHA, ["src/**"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "forbidden_git_path")
        shutil.rmtree(self.worker / "src" / ".git")

        for bad_path in ("src/.git/hooks/pre-commit", ".git/config", "sub/.GIT/HEAD"):
            runner_diff = FakeRunner(
                worker_dir=self.worker,
                diff_raw_rows=[("000000", "100644", "A", bad_path)],
            )
            res_bad = inspect_worktree(self.worker, BASE_SHA, ["**"], runner=runner_diff)
            self.assertFalse(res_bad.ok, f"should reject {bad_path}")
            self.assertEqual(res_bad.reason, "forbidden_git_path")

    def test_negative_out_of_scope_file_and_prefix_spoofing_rejected(self) -> None:
        runner = FakeRunner(
            worker_dir=self.worker,
            diff_raw_rows=[
                ("100644", "100644", "M", "src/workro/accept.py"),
                ("100644", "100644", "M", "src/workro/ledger.py"),
            ],
        )
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/accept.py"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "out_of_scope_change")

        self.assertFalse(path_within_owned_files("src/workro", ["src/workro/accept.py"]))
        self.assertFalse(path_within_owned_files("src/workro/*", ["src/workro/accept.py"]))
        self.assertFalse(path_within_owned_files("tests/fixtures/accept", ["tests/fixtures/accept/**"]))

    def test_owned_patterns_overlap_case_insensitive_apfs_fail_closed_segment_prefixes(self) -> None:
        for left, right in (
            ("src/[a]", "src/**/b"),
            ("SRC/[a]", "src/**/b"),
            ("src/[!A][[].py", "src/a[.py"),
            ("src/a]b.py", "src/c.py"),
            ("Src/A.py", "./src//a.py"),
            ("src/a", "src/a/b.py"),
            ("src/a", "src/a/b/*.py"),
            ("src/**", "src/foo.py"),
            ("*.py", "docs/a.md"),
            ("*.py", "other/deep/file.txt"),
        ):
            with self.subTest(overlap=True, left=left, right=right):
                self.assertTrue(owned_patterns_overlap(left, right))

        for left, right in (
            ("src/a", "src/ab"),
            ("src/a/*", "src/ab/x"),
            ("src/[a]", "docs/**/b"),
            ("pkg_a/[!A][[].py", "pkg_b/a[.py"),
            ("src/a]b.py", "docs/c.py"),
            ("src/mod/*.py", "src/mod-extra/a.py"),
            ("src/a.py", "src/b.py"),
        ):
            with self.subTest(overlap=False, left=left, right=right):
                self.assertFalse(owned_patterns_overlap(left, right))

    def test_negative_forbidden_git_config_files_rejected(self) -> None:
        for cfg in (".gitmodules", ".gitattributes", ".lfsconfig", "src/.gitattributes"):
            runner = FakeRunner(
                worker_dir=self.worker,
                diff_raw_rows=[("000000", "100644", "A", cfg)],
            )
            res = inspect_worktree(self.worker, BASE_SHA, ["**"], runner=runner)
            self.assertFalse(res.ok, f"should reject {cfg}")
            self.assertEqual(res.reason, "forbidden_git_config_change")

    def test_negative_shared_git_dir_rejected(self) -> None:
        linked = self.tmp / "linked_worker"
        linked.mkdir()
        (linked / ".git").write_text(f"gitdir: {self.main / '.git' / 'worktrees' / 'w1'}\n", encoding="utf-8")
        res_linked = inspect_worktree(linked, BASE_SHA, ["src/**"], main_repo_path=self.main, runner=FakeRunner(worker_dir=linked, main_dir=self.main))
        self.assertFalse(res_linked.ok)
        self.assertEqual(res_linked.reason, "shared_git_dir")

        sym_wt = self.tmp / "sym_worker"
        sym_wt.mkdir()
        os.symlink(self.main / ".git", sym_wt / ".git")
        res_sym = inspect_worktree(sym_wt, BASE_SHA, ["src/**"], main_repo_path=self.main, runner=FakeRunner(worker_dir=sym_wt, main_dir=self.main))
        self.assertFalse(res_sym.ok)
        self.assertEqual(res_sym.reason, "shared_git_dir")

        alt_wt = _create_stub_worktree(self.tmp, "alt_worker")
        alt_file = alt_wt / ".git" / "objects" / "info" / "alternates"
        alt_file.parent.mkdir(parents=True, exist_ok=True)
        alt_file.write_text(f"{self.main / '.git' / 'objects'}\n", encoding="utf-8")
        res_alt = inspect_worktree(alt_wt, BASE_SHA, ["src/**"], main_repo_path=self.main, runner=FakeRunner(worker_dir=alt_wt))
        self.assertFalse(res_alt.ok)
        self.assertEqual(res_alt.reason, "shared_git_dir")

        shared_commondir_wt = _create_stub_worktree(self.tmp, "commondir_worker")
        (shared_commondir_wt / ".git" / "commondir").write_text(f"{self.main / '.git'}\n", encoding="utf-8")
        res_shared = inspect_worktree(shared_commondir_wt, BASE_SHA, ["src/**"], main_repo_path=self.main, runner=FakeRunner(worker_dir=shared_commondir_wt, main_dir=self.main))
        self.assertFalse(res_shared.ok)
        self.assertEqual(res_shared.reason, "shared_git_dir")

        res_same = inspect_worktree(self.main, BASE_SHA, ["src/**"], main_repo_path=self.main, runner=FakeRunner(worker_dir=self.main, main_dir=self.main))
        self.assertFalse(res_same.ok)
        self.assertEqual(res_same.reason, "shared_git_dir")

        sym_obj_wt = _create_stub_worktree(self.tmp, "sym_obj_worker")
        (self.main / ".git" / "objects").mkdir(parents=True, exist_ok=True)
        os.symlink(self.main / ".git" / "objects", sym_obj_wt / ".git" / "objects")
        res_sym_obj = inspect_worktree(sym_obj_wt, BASE_SHA, ["src/**"], main_repo_path=self.main, runner=FakeRunner(worker_dir=sym_obj_wt))
        self.assertFalse(res_sym_obj.ok)
        self.assertEqual(res_sym_obj.reason, "shared_git_dir")

    def test_negative_base_not_ancestor_of_tip_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker, is_ancestor=False)
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/**"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "base_not_ancestor")

    def test_negative_readonly_review_with_tracked_change_rejected(self) -> None:
        (self.worker / "verdict.json").write_text(json.dumps(_make_verdict()), encoding="utf-8")

        runner_mod = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            tracked_dirty=["src/workro/accept.py"],
            untracked=["verdict.json"],
        )
        res_mod = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=runner_mod
        )
        self.assertFalse(res_mod.ok)
        self.assertEqual(res_mod.reason, "readonly_tracked_change")

        runner_commit = FakeRunner(
            worker_dir=self.worker,
            tip_sha=MOVED_TIP_SHA,
            diff_raw_rows=[("100644", "100644", "M", "src/workro/accept.py")],
            untracked=["verdict.json"],
        )
        res_commit = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=runner_commit
        )
        self.assertFalse(res_commit.ok)
        self.assertEqual(res_commit.reason, "readonly_tracked_change")

        (self.worker / "extra.txt").write_text("unexpected", encoding="utf-8")
        runner_extra = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["verdict.json", "extra.txt"],
        )
        res_extra = inspect_worktree(
            self.worker, BASE_SHA, [], readonly=True, verdict_file="verdict.json", expected_tip=TIP_SHA, runner=runner_extra
        )
        self.assertFalse(res_extra.ok)
        self.assertEqual(res_extra.reason, "readonly_unexpected_output")

        res_owned = inspect_worktree(
            self.worker, BASE_SHA, ["src/workro/accept.py"], readonly=True, verdict_file="verdict.json", runner=runner_mod
        )
        self.assertFalse(res_owned.ok)
        self.assertEqual(res_owned.reason, "readonly_nonempty_owned_files")

    def test_negative_write_worktree_dirty_uncommitted_change_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker, tracked_dirty=["src/workro/accept.py"])
        res = inspect_worktree(self.worker, BASE_SHA, ["src/workro/accept.py"], runner=runner)
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "dirty_worktree")

    def test_g10_readonly_review_canonical_state_dir_verdict_path_and_clean_worktree(self) -> None:
        state_dir = self.tmp / "state"
        verdict_path = state_dir / "verdicts" / "task-1" / "n-rev-1" / "attempt-1.verdict.json"
        verdict_path.parent.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(json.dumps(_make_verdict()), encoding="utf-8")

        # Clean read-only worktree (zero untracked files) + state_dir verdict path passes.
        runner_clean = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=[],
            diff_text=SAMPLE_DIFF,
        )
        res = inspect_worktree(
            self.worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(verdict_path),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_clean,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.verdict_file, str(verdict_path))
        self.assertEqual(res.changed_files, ())

        # Negative: untracked file inside worker_path when verdict is in state_dir is rejected.
        (self.worker / "stray.txt").write_text("stray\n", encoding="utf-8")
        runner_stray = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["stray.txt"],
            diff_text=SAMPLE_DIFF,
        )
        res_stray = inspect_worktree(
            self.worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(verdict_path),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_stray,
        )
        self.assertFalse(res_stray.ok)
        self.assertEqual(res_stray.reason, "readonly_unexpected_output")
        (self.worker / "stray.txt").unlink()

        # Negative: verdict path outside state_dir rejected.
        outside_verdict = self.tmp / "outside.verdict.json"
        outside_verdict.write_text(json.dumps(_make_verdict()), encoding="utf-8")
        res_out = inspect_worktree(
            self.worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(outside_verdict),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_clean,
        )
        self.assertFalse(res_out.ok)
        self.assertEqual(res_out.reason, "invalid_verdict_file")

        # Negative: symlink verdict path inside state_dir rejected.
        sym_verdict = state_dir / "verdicts" / "task-1" / "n-rev-1" / "sym.verdict.json"
        os.symlink(outside_verdict, sym_verdict)
        res_sym = inspect_worktree(
            self.worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(sym_verdict),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_clean,
        )
        self.assertFalse(res_sym.ok)
        self.assertEqual(res_sym.reason, "symlink_rejected")

        # Negative: missing verdict file inside state_dir rejected.
        missing_verdict = state_dir / "verdicts" / "task-1" / "n-rev-1" / "attempt-99.verdict.json"
        res_missing = inspect_worktree(
            self.worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(missing_verdict),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_clean,
        )
        self.assertFalse(res_missing.ok)
        self.assertEqual(res_missing.reason, "missing_verdict_file")

    def test_guard_7b_external_verdict_file_inside_worker_worktree_rejected(self) -> None:
        """Guard 7b: even when worker_path lives inside state_dir and target is clean, external verdict_file inside worker_path is rejected."""
        state_dir = self.tmp / "state"
        nested_worker = state_dir / "worktrees" / "rev-nested"
        (nested_worker / ".git").mkdir(parents=True, exist_ok=True)
        tracked_inside = nested_worker / "verdict.json"
        tracked_inside.write_text(json.dumps(_make_verdict()), encoding="utf-8")

        runner_clean = FakeRunner(
            worker_dir=nested_worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=[],
            diff_text=SAMPLE_DIFF,
        )
        res = inspect_worktree(
            nested_worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(tracked_inside),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_clean,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "invalid_verdict_file")
        self.assertIn("outside worker_path", res.detail or "")

    def test_f4_guard_external_verdict_equals_worker_dir_and_implement_expected_tip(self) -> None:
        # F4 (~:1619): external verdict_file resolving to worker_dir itself must fail fast as invalid_verdict_file.
        state_dir = self.tmp / "state_eq"
        nested_worker = state_dir / "worktrees" / "rev-eq"
        (nested_worker / ".git").mkdir(parents=True, exist_ok=True)
        runner_clean = FakeRunner(worker_dir=nested_worker, tip_sha=TIP_SHA, diff_raw_rows=[], untracked=[], diff_text=SAMPLE_DIFF)
        res_eq = inspect_worktree(
            nested_worker,
            BASE_SHA,
            [],
            readonly=True,
            verdict_file=str(nested_worker),
            expected_tip=TIP_SHA,
            state_dir=state_dir,
            runner=runner_clean,
        )
        self.assertFalse(res_eq.ok)
        self.assertEqual(res_eq.reason, "invalid_verdict_file")
        self.assertIn("outside worker_path", res_eq.detail or "")

        # F4 (~:1641): implement-node (readonly=False) expected_tip mismatch must reject as stale_tip.
        res_impl_stale = inspect_worktree(
            self.worker,
            BASE_SHA,
            ["src/workro/**"],
            readonly=False,
            expected_tip=MOVED_TIP_SHA,
            runner=FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA),
        )
        self.assertFalse(res_impl_stale.ok)
        self.assertEqual(res_impl_stale.reason, "stale_tip")


class TestReviewEvidenceAndStrictSchemas(unittest.TestCase):
    """Tests for strict schemas, trusted audit capture, read evidence, and model identity."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workro-review-test-"))
        self.state_dir = self.tmp / "state"
        self.ledger = Ledger(str(self.state_dir))
        self.worker = _create_stub_worktree(self.tmp, "worker")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_strict_verdict_and_audit_fixtures_pass(self) -> None:
        v_fixture = json.loads((FIXTURES_DIR / "verdict_sample.json").read_text(encoding="utf-8"))
        a_fixture = json.loads((FIXTURES_DIR / "audit_sample.json").read_text(encoding="utf-8"))
        v_fixture["diff_sha256"] = SAMPLE_DIFF_SHA256
        a_fixture["diff_sha256"] = SAMPLE_DIFF_SHA256
        runner = FakeRunner(worker_dir=self.worker)
        res = verify_review_evidence(
            v_fixture,
            audit_record=a_fixture,
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            expected_tip=TIP_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertFalse(res.stale)
        self.assertEqual(res.served_family, "openai")
        self.assertEqual(res.diff_sha256, SAMPLE_DIFF_SHA256)
        self.assertEqual(res.matched_line, "    return 42")

    def test_negative_r2_p0_self_declared_source_and_echo_rejected(self) -> None:
        """R2-P0 exact inputs: self-declared source=local_audit inside verdict.json and echo read command."""
        runner = FakeRunner(worker_dir=self.worker)

        # 1. Exact input: verdict.json carries self-declared source=local_audit with echo -> rejected by strict schema!
        self_declared_verdict = _make_verdict()
        self_declared_verdict["read_evidence"] = [
            {
                "source": "local_audit",
                "command": "echo '+    return 42'",
                "exit_code": 0,
                "output": "+    return 42\n",
            }
        ]
        res_self = verify_review_evidence(
            self_declared_verdict,
            audit_record=_make_audit_record(),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_self.ok)
        self.assertEqual(res_self.reason, "invalid_verdict_schema")

        # 2. Exact input: audit record whose only command is echo/printf/awk/git --format/shell -> rejected!
        for bad_cmd in (
            "echo '+    return 42'",
            "printf '+    return 42\\n'",
            "awk 'BEGIN { print \"+    return 42\" }'",
            "sed 's/^/+    return 42/' src/workro/accept.py",
            "git log --format='+    return 42' -n 1",
            "git diff 1111..2222; echo '+    return 42'",
        ):
            res_echo = verify_review_evidence(
                _make_verdict(),
                audit_record=_make_audit_record(
                    commands=[{"command": bad_cmd, "exit_code": 0, "stdout": "+    return 42\n"}]
                ),
                repo_path=self.worker,
                expected_repo=REPO_NAME,
                expected_base=BASE_SHA,
                writer_family="anthropic",
                runner=runner,
            )
            self.assertFalse(res_echo.ok, f"should reject non-read command {bad_cmd!r}")
            self.assertEqual(res_echo.reason, "missing_read_evidence")

        # 3. Readonly review intake WITHOUT Workro-captured audit record in store -> rejected!
        (self.worker / "verdict.json").write_text(json.dumps(_make_verdict()), encoding="utf-8")
        r_ro = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, diff_raw_rows=[], untracked=["verdict.json"])
        res_no_audit = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-no-audit",
            readonly=True,
            verdict_file="verdict.json",
            runner=r_ro,
            now=50.0,
        )
        self.assertFalse(res_no_audit.ok)
        self.assertEqual(res_no_audit.reason, "missing_audit_record")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "accept"], [])

    def test_negative_r2_p1_field_aliases_and_float_exit_code_rejected(self) -> None:
        """R2-P1 exact inputs: exit_code 0 vs returncode 1, verdict approve vs decision reject, exit_code 0.0."""
        runner = FakeRunner(worker_dir=self.worker)

        # 1. Exact input: exit_code=0 alongside returncode=1 -> rejected!
        cmd_dual_rc = {
            "command": f"git diff {BASE_SHA}..{TIP_SHA}",
            "exit_code": 0,
            "returncode": 1,
            "stdout": "+    return 42\n",
        }
        res_rc = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(commands=[cmd_dual_rc]),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_rc.ok)
        self.assertEqual(res_rc.reason, "invalid_audit_record")

        # Also rejected at capture_review_audit boundary
        r_cap_rc = FakeRunner(audit_stdout=json.dumps(_make_audit_record(commands=[cmd_dual_rc])))
        cap_rc = capture_review_audit(
            ledger=self.ledger,
            node="n-rev-1",
            session="sess-rev-1",
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            tip_sha=TIP_SHA,
            diff_sha256=SAMPLE_DIFF_SHA256,
            audit_argv=["workro-local-audit"],
            runner=r_cap_rc,
        )
        self.assertFalse(cap_rc.ok)
        self.assertEqual(cap_rc.reason, "invalid_audit_record")

        # 2. Exact input: verdict="approve" alongside decision="reject" -> rejected!
        v_dual = _make_verdict(verdict="approve")
        v_dual["decision"] = "reject"
        res_vdual = verify_review_evidence(
            v_dual,
            audit_record=_make_audit_record(),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_vdual.ok)
        self.assertEqual(res_vdual.reason, "invalid_verdict_schema")

        # Alias-only decision without verdict -> rejected
        v_alias_only = _make_verdict()
        del v_alias_only["verdict"]
        v_alias_only["decision"] = "approve"
        res_valias = verify_review_evidence(
            v_alias_only,
            audit_record=_make_audit_record(),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_valias.ok)
        self.assertEqual(res_valias.reason, "invalid_verdict_schema")

        # 3. Exact input: float exit_code 0.0 -> rejected!
        cmd_float_rc = {
            "command": f"git diff {BASE_SHA}..{TIP_SHA}",
            "exit_code": 0.0,
            "stdout": "+    return 42\n",
        }
        res_float = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(commands=[cmd_float_rc]),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_float.ok)
        self.assertEqual(res_float.reason, "invalid_audit_record")

        # 4. Bool exit_code False -> rejected!
        cmd_bool_rc = {
            "command": f"git diff {BASE_SHA}..{TIP_SHA}",
            "exit_code": False,
            "stdout": "+    return 42\n",
        }
        res_bool = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(commands=[cmd_bool_rc]),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_bool.ok)
        self.assertEqual(res_bool.reason, "invalid_audit_record")

        # 5. Extra alias key in audit command (source/output) or model_identity (served_family) -> rejected!
        for bad_cmd in (
            {"command": "git diff", "exit_code": 0, "output": "+    return 42\n"},
            {"source": "local_audit", "command": "git diff", "exit_code": 0, "stdout": "+    return 42\n"},
        ):
            res_extra = verify_review_evidence(
                _make_verdict(),
                audit_record=_make_audit_record(commands=[bad_cmd]),
                repo_path=self.worker,
                expected_repo=REPO_NAME,
                expected_base=BASE_SHA,
                writer_family="anthropic",
                runner=runner,
            )
            self.assertFalse(res_extra.ok)
            self.assertEqual(res_extra.reason, "invalid_audit_record")

        audit_extra_id = _make_audit_record()
        audit_extra_id["model_identity"]["served_family"] = "openai"
        res_id_extra = verify_review_evidence(
            _make_verdict(),
            audit_record=audit_extra_id,
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_id_extra.ok)
        self.assertEqual(res_id_extra.reason, "invalid_audit_record")

        # 6. Duplicate JSON key in capture_review_audit stdout -> rejected without writing store!
        dup_audit_raw = (
            f'{{"session":"sess-rev-1","node":"n-rev-dup","repo":"{REPO_NAME}",'
            f'"base":"{BASE_SHA}","tip":"{TIP_SHA}","diff_sha256":"{SAMPLE_DIFF_SHA256}",'
            f'"commands":[{{"command":"git diff","exit_code":0,"stdout":"+    return 42\\n"}}],'
            f'"model_identity":{{"requested":"gpt-5.4","served":"gpt-5.4","swapped":true,"swapped":false}}}}'
        )
        cap_dup = capture_review_audit(
            ledger=self.ledger,
            node="n-rev-dup",
            session="sess-rev-1",
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            tip_sha=TIP_SHA,
            diff_sha256=SAMPLE_DIFF_SHA256,
            audit_argv=["workro-local-audit"],
            runner=FakeRunner(audit_stdout=dup_audit_raw),
        )
        self.assertFalse(cap_dup.ok)
        self.assertEqual(cap_dup.reason, "invalid_audit_record")
        self.assertFalse(_store_path_for(self.ledger, "audits", "n-rev-dup").exists())

    def test_negative_p1_1_substring_return_4200_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        for bad_cmds in (
            [{"command": "git diff", "exit_code": 0, "stdout": "+    return 4200\n"}],
            [{"command": "cat -n src/workro/accept.py", "exit_code": 0, "stdout": "    2\t    return 4200\n"}],
            [{"command": "cat src/workro/accept.py", "exit_code": 0, "stdout": "#    return 42\n"}],
        ):
            res = verify_review_evidence(
                _make_verdict(),
                audit_record=_make_audit_record(commands=bad_cmds),
                repo_path=self.worker,
                expected_repo=REPO_NAME,
                expected_base=BASE_SHA,
                writer_family="anthropic",
                runner=runner,
            )
            self.assertFalse(res.ok, f"should reject {bad_cmds!r}")
            self.assertEqual(res.reason, "missing_read_evidence")

        # Valid whole-line match with line-number prefix from allowlisted read command passes
        res_nl = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(
                commands=[{"command": "nl -ba src/workro/accept.py", "exit_code": 0, "stdout": "     2\t    return 42\n"}]
            ),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertTrue(res_nl.ok, res_nl.detail)

    def test_negative_missing_verdict_binding_fields_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        for field in ("repo", "base", "tip", "diff_sha256", "verdict"):
            verdict = _make_verdict()
            del verdict[field]
            res = verify_review_evidence(
                verdict,
                audit_record=_make_audit_record(),
                repo_path=self.worker,
                expected_repo=REPO_NAME,
                expected_base=BASE_SHA,
                writer_family="anthropic",
                runner=runner,
            )
            self.assertFalse(res.ok, f"missing {field} must fail")
            self.assertEqual(res.reason, "invalid_verdict_schema")

    def test_negative_repo_or_base_mismatch_and_unknown_reviewer_family_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        res_repo = verify_review_evidence(
            _make_verdict(repo="other-org/other-repo"),
            audit_record=_make_audit_record(repo="other-org/other-repo"),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_repo.ok)
        self.assertEqual(res_repo.reason, "repo_mismatch")

        res_base = verify_review_evidence(
            _make_verdict(base=OTHER_SHA),
            audit_record=_make_audit_record(base=OTHER_SHA),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_base.ok)
        self.assertEqual(res_base.reason, "base_mismatch")

        res_unknown_rev = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(requested="mystery-model-1", served="mystery-model-1", swapped=False),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_unknown_rev.ok)
        self.assertEqual(res_unknown_rev.reason, "unknown_reviewer_family")

    def test_negative_stale_tip_and_diff_hash_mismatch_rejected(self) -> None:
        runner_moved = FakeRunner(worker_dir=self.worker, tip_sha=MOVED_TIP_SHA)
        res_stale = verify_review_evidence(
            _make_verdict(tip=TIP_SHA),
            audit_record=_make_audit_record(tip=TIP_SHA),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner_moved,
        )
        self.assertFalse(res_stale.ok)
        self.assertTrue(res_stale.stale)
        self.assertEqual(res_stale.reason, "stale_tip")

        runner_ok = FakeRunner(worker_dir=self.worker)
        res_diff = verify_review_evidence(
            _make_verdict(diff_sha256="f" * 64),
            audit_record=_make_audit_record(diff_sha256="f" * 64),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner_ok,
        )
        self.assertFalse(res_diff.ok)
        self.assertTrue(res_diff.stale)
        self.assertEqual(res_diff.reason, "diff_hash_mismatch")

    def test_f4_guard_review_evidence_verdict_tip_diff_and_expected_tip(self) -> None:
        runner_ok = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA)

        # F4 (~:2018): clean_v diff_sha256 mismatches while clean_audit diff_sha256 matches actual diff.
        res_vdiff = verify_review_evidence(
            _make_verdict(diff_sha256="f" * 64),
            audit_record=_make_audit_record(diff_sha256=SAMPLE_DIFF_SHA256),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner_ok,
        )
        self.assertFalse(res_vdiff.ok)
        self.assertTrue(res_vdiff.stale)
        self.assertEqual(res_vdiff.reason, "diff_hash_mismatch")

        # F4 (~:2011): clean_v tip mismatches while clean_audit tip matches current HEAD.
        res_vtip = verify_review_evidence(
            _make_verdict(tip=MOVED_TIP_SHA),
            audit_record=_make_audit_record(tip=TIP_SHA),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner_ok,
        )
        self.assertFalse(res_vtip.ok)
        self.assertTrue(res_vtip.stale)
        self.assertEqual(res_vtip.reason, "stale_tip")

        # F4 (~:2009): expected_tip mismatches (or invalid) while both verdict & audit match HEAD.
        for bad_exp_tip in (MOVED_TIP_SHA, "not-a-sha"):
            with self.subTest(expected_tip=bad_exp_tip):
                res_exp = verify_review_evidence(
                    _make_verdict(tip=TIP_SHA),
                    audit_record=_make_audit_record(tip=TIP_SHA),
                    repo_path=self.worker,
                    expected_repo=REPO_NAME,
                    expected_base=BASE_SHA,
                    expected_tip=bad_exp_tip,
                    writer_family="anthropic",
                    runner=runner_ok,
                )
                self.assertFalse(res_exp.ok)
                self.assertTrue(res_exp.stale)
                self.assertEqual(res_exp.reason, "stale_tip")

    def test_negative_no_read_evidence_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        for bad_cmds, exp_reason in (
            ([], "invalid_audit_record"),
            ([{"command": "ls", "exit_code": 0, "stdout": "README.md\nsrc/\n"}], "missing_read_evidence"),
            ([{"command": "git diff", "exit_code": 1, "stdout": "+    return 42\n"}], "missing_read_evidence"),
        ):
            res = verify_review_evidence(
                _make_verdict(),
                audit_record=_make_audit_record(commands=bad_cmds),
                repo_path=self.worker,
                expected_repo=REPO_NAME,
                expected_base=BASE_SHA,
                writer_family="anthropic",
                runner=runner,
            )
            self.assertFalse(res.ok, f"should reject commands={bad_cmds!r}")
            self.assertEqual(res.reason, exp_reason)

    def test_negative_swapped_model_and_same_family_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        res_swap = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(requested="gpt-5.4", served="gpt-5.4", swapped=True),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_swap.ok)
        self.assertEqual(res_swap.reason, "model_swapped")

        res_stealth = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(requested="gpt-5.4", served="grok-4", swapped=False),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_stealth.ok)
        self.assertEqual(res_stealth.reason, "model_swapped")

        res_same = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(requested="claude-opus-5-5", served="claude-opus-5-5", swapped=False),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_same.ok)
        self.assertEqual(res_same.reason, "same_family_reviewer")

        res_unknown_writer = verify_review_evidence(
            _make_verdict(),
            audit_record=_make_audit_record(requested="gpt-5.4", served="gpt-5.4", swapped=False),
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            writer_family=None,
            runner=runner,
        )
        self.assertFalse(res_unknown_writer.ok)
        self.assertEqual(res_unknown_writer.reason, "unknown_writer_family")

    def test_negative_non_passing_verdict_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        for bad_dec in ("reject", "changes_requested", "fail"):
            res = verify_review_evidence(
                _make_verdict(verdict=bad_dec),
                audit_record=_make_audit_record(),
                repo_path=self.worker,
                expected_repo=REPO_NAME,
                expected_base=BASE_SHA,
                writer_family="anthropic",
                runner=runner,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "review_verdict_rejected")


class TestMachineRerunAndRedClassification(unittest.TestCase):
    """Tests for trusted verify_commands rerun in a pinned detached checkout + redclass."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workro-verify-test-"))
        self.worker = _create_stub_worktree(self.tmp, "worker")
        self.policy = json.loads((FIXTURES_DIR / "policy_sample.json").read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_verify_commands_run_in_clean_checkout_with_sanitized_env(self) -> None:
        runner = FakeRunner(worker_dir=self.worker, verify_rc=0)
        res = run_verify_commands(self.worker, TIP_SHA, self.policy, expected_repo=REPO_NAME, runner=runner)
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(len(res.commands_run), 1)
        git_cmds = [c[0] for c in runner.calls if c[0][0] == "git"]
        self.assertTrue(any("clone" in c and "--no-hardlinks" in c and "--no-checkout" in c for c in git_cmds))
        self.assertTrue(any("checkout" in c and "--detach" in c and TIP_SHA in c for c in git_cmds))
        verify_calls = [c for c in runner.calls if c[0][0] == "python3"]
        self.assertEqual(len(verify_calls), 1)
        v_argv, v_cwd, v_env = verify_calls[0]
        self.assertEqual(v_argv[:3], ["python3", "-m", "unittest"])
        self.assertIsNotNone(v_cwd)
        self.assertNotEqual(os.path.realpath(v_cwd or ""), os.path.realpath(str(self.worker)))
        assert v_env is not None
        self.assertEqual(v_env.get("PYTHONPATH"), "src")

    def test_negative_verify_command_fails_classified_test_red_and_infra_red(self) -> None:
        r_test = FakeRunner(worker_dir=self.worker, verify_rc=1, verify_stderr="AssertionError: expected 42 got 41\n")
        res_t = run_verify_commands(self.worker, TIP_SHA, self.policy, expected_repo=REPO_NAME, runner=r_test)
        self.assertFalse(res_t.ok)
        self.assertEqual(res_t.red_class, "test_red")
        self.assertEqual(res_t.reason, "test_red")
        self.assertEqual(res_t.exit_code, 1)

        r_infra = FakeRunner(
            worker_dir=self.worker,
            verify_rc=100,
            verify_stderr="E: Failed to fetch package index 404 Not Found via apt-get\n",
        )
        res_i = run_verify_commands(self.worker, TIP_SHA, self.policy, expected_repo=REPO_NAME, runner=r_infra)
        self.assertFalse(res_i.ok)
        self.assertEqual(res_i.red_class, "infra_red")
        self.assertEqual(res_i.reason, "infra_red")
        self.assertEqual(res_i.exit_code, 100)

    def test_negative_missing_or_malformed_policy_and_timeout_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker)
        res_empty = run_verify_commands(
            self.worker, TIP_SHA, {"repo": REPO_NAME, "verify_commands": []}, expected_repo=REPO_NAME, runner=runner
        )
        self.assertFalse(res_empty.ok)
        self.assertEqual(res_empty.reason, "missing_verify_commands")

        res_mismatch = run_verify_commands(
            self.worker,
            TIP_SHA,
            {"repo": "other-org/other-repo", "verify_commands": ["python3 -m unittest"]},
            expected_repo=REPO_NAME,
            runner=runner,
        )
        self.assertFalse(res_mismatch.ok)
        self.assertEqual(res_mismatch.reason, "policy_repo_mismatch")

        res_shell = run_verify_commands(
            self.worker,
            TIP_SHA,
            {"repo": REPO_NAME, "verify_commands": ["python3 -m unittest; echo pwned"]},
            expected_repo=REPO_NAME,
            runner=runner,
        )
        self.assertFalse(res_shell.ok)
        self.assertEqual(res_shell.reason, "invalid_verify_command")

        r_wrong_head = FakeRunner(worker_dir=self.worker, checkout_head_sha=OTHER_SHA)
        res_head = run_verify_commands(self.worker, TIP_SHA, self.policy, expected_repo=REPO_NAME, runner=r_wrong_head)
        self.assertFalse(res_head.ok)
        self.assertEqual(res_head.reason, "checkout_failed")
        self.assertEqual(res_head.red_class, "infra_red")

        base_runner = FakeRunner(worker_dir=self.worker)

        def timeout_runner(argv, *, cwd=None, env=None, timeout=None):
            if argv[0] == "python3":
                raise subprocess.TimeoutExpired(argv, timeout or 1)
            return base_runner(argv, cwd=cwd, env=env, timeout=timeout)

        res_to = run_verify_commands(self.worker, TIP_SHA, self.policy, expected_repo=REPO_NAME, runner=timeout_runner)
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.red_class, "infra_red")


class TestAcceptWorkerResultAndTrustedStore(unittest.TestCase):
    """End-to-end zero-trust acceptance backed by Workro's own evidence store + ledger."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workro-e2e-test-"))
        self.state_dir = self.tmp / "state"
        self.ledger = Ledger(str(self.state_dir))
        self.worker = _create_stub_worktree(self.tmp, "worker")
        self.main = _create_stub_worktree(self.tmp, "main")
        (self.worker / "src" / "workro").mkdir(parents=True, exist_ok=True)
        (self.worker / "src" / "workro" / "accept.py").write_text(
            "def compute_answer():\n    return 42\n", encoding="utf-8"
        )
        self.policy = json.loads((FIXTURES_DIR / "policy_sample.json").read_text(encoding="utf-8"))
        self.writer_actual = {"family": "anthropic", "served_model": "claude-opus-5-5"}

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_accept_write_node_passes_using_workro_store_review_nodes(self) -> None:
        vsha = _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(worker_dir=self.worker, main_dir=self.main)
        plain_routing = {
            "placement": "local",
            "agent": "claude",
            "model": "claude-opus-5-5",
            "effort": "high",
            "account": "acct-a",
            "family": "anthropic",
            "unwhitelisted_debug": "must_be_dropped",
        }
        res = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-g1-1",
            graph="g-1",
            feature="feat-accept",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            expected_verdict_digests={"n-rev-1": vsha},
            writer_actual=self.writer_actual,
            routing=plain_routing,
            runner=runner,
            now=1000.0,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.event_type, "accept")
        probe = subprocess.run([sys.executable, "-c", "import sys; from workro.accept import accept_worker_result; result = accept_worker_result(ledger=None, worker_path='.', main_repo_path='.', repo='x/y', base_sha='1'*40, owned_files=[], node='n', graph='g', feature='f'); assert 'workro.route' not in sys.modules"], cwd=str(self.main), env={"PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src")}, capture_output=True, text=True)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        events = self.ledger.read_events()
        impl_accepts = [e for e in events if e["type"] == "accept" and e.get("node") == "n-g1-1"]
        self.assertEqual(len(impl_accepts), 1)
        ev = impl_accepts[0]
        self.assertEqual(ev["commit"], BASE_SHA)
        self.assertEqual(ev["sha"], TIP_SHA)
        self.assertEqual(ev["diff_sha256"], SAMPLE_DIFF_SHA256)
        self.assertNotIn("unwhitelisted_debug", ev)
        self.assertTrue(set(ev.keys()).issubset(ALLOWED_KEYS))
        validate_event(ev)

    def test_negative_r2_p1_different_verdict_at_implement_accept_and_store_tampering_rejected(self) -> None:
        """R2-P1 exact inputs: inline verdict at implement accept, tampered stored verdict, tampered digest."""
        vsha = _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(worker_dir=self.worker, main_dir=self.main)

        # 1. Passing inline verdict (different OR identical) at implement accept -> rejected immediately!
        different_inline = _make_verdict(verdict="ok")
        res_inline = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-inline-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            verdict=different_inline,
            writer_actual=self.writer_actual,
            runner=runner,
            now=1010.0,
        )
        self.assertFalse(res_inline.ok)
        self.assertEqual(res_inline.reason, "inline_verdict_forbidden")

        # 2. Expected verdict digest mismatch -> rejected!
        res_bad_exp = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-digest-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            expected_verdict_digests={"n-rev-1": "a" * 64},
            writer_actual=self.writer_actual,
            runner=runner,
            now=1011.0,
        )
        self.assertFalse(res_bad_exp.ok)
        self.assertEqual(res_bad_exp.reason, "verdict_digest_mismatch")

        # 3. Tamper stored accepted_reviews verdict AND recompute its verdict_sha256 -> caught by ledger sample_ref!
        acc_path = _store_path_for(self.ledger, "accepted_reviews", "n-rev-1")
        tampered = json.loads(acc_path.read_text(encoding="utf-8"))
        tampered["verdict"]["verdict"] = "ok"  # differs from "approve" recorded at review intake!
        tampered_canon = json.dumps(
            tampered["verdict"], sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        tampered["verdict_sha256"] = hashlib.sha256(tampered_canon).hexdigest()
        self.assertNotEqual(tampered["verdict_sha256"], vsha)
        acc_path.write_text(json.dumps(tampered), encoding="utf-8")

        res_tampered = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-tamper-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=1012.0,
        )
        self.assertFalse(res_tampered.ok)
        self.assertEqual(res_tampered.reason, "verdict_digest_mismatch")

        # 4. Also test missing store record for unproven review node
        res_missing = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-unproven-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-does-not-exist"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=1013.0,
        )
        self.assertFalse(res_missing.ok)
        self.assertEqual(res_missing.reason, "missing_reviewer_intake_proof")

        # 5. Tamper stored audit record after review intake -> caught by audit_sha256 check!
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-audit-tamper", ts=95.0)
        audit_path = _store_path_for(self.ledger, "audits", "n-rev-audit-tamper")
        audit_tampered = json.loads(audit_path.read_text(encoding="utf-8"))
        audit_tampered["commands"][0]["stdout"] = "+    return 42\n# edited\n"
        audit_path.write_text(json.dumps(audit_tampered), encoding="utf-8")

        res_aud_tamper = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-aud-tamper",
            repo_policy=self.policy,
            review_nodes=["n-rev-audit-tamper"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=1014.0,
        )
        self.assertFalse(res_aud_tamper.ok)
        self.assertEqual(res_aud_tamper.reason, "audit_digest_mismatch")

        impl_accepts = [e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node_type") != "review"]
        self.assertEqual(impl_accepts, [])

    def test_negative_r2_p1_receipt_family_vs_model_conflict_with_writer_actual_none(self) -> None:
        """R2-P1 exact input: receipt family='anthropic' vs model='gpt-5.4' conflict when writer_actual=None."""
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(worker_dir=self.worker, main_dir=self.main)

        # Exact input: ledger receipt has family='anthropic' AND model='gpt-5.4' (OpenAI) while writer_actual=None!
        self.ledger.append(
            {
                "type": "receipt",
                "node": "n-conflict-1",
                "repo": REPO_NAME,
                "family": "anthropic",
                "model": "gpt-5.4",
                "timestamp": 950.0,
            }
        )
        res_conflict = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-conflict-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=None,
            runner=runner,
            now=1020.0,
        )
        self.assertFalse(res_conflict.ok)
        self.assertEqual(res_conflict.reason, "contradictory_writer_family")

        # Single-family agent='codex' conflicting with family='anthropic' on receipt -> rejected!
        self.ledger.append(
            {
                "type": "receipt",
                "node": "n-conflict-agent",
                "repo": REPO_NAME,
                "agent": "codex",
                "family": "anthropic",
                "timestamp": 951.0,
            }
        )
        res_agent = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-conflict-agent",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=None,
            runner=runner,
            now=1021.0,
        )
        self.assertFalse(res_agent.ok)
        self.assertEqual(res_agent.reason, "contradictory_writer_family")

        # Consistent receipt (family='anthropic', model='claude-opus-5-5') with writer_actual=None -> PASSES!
        self.ledger.append(
            {
                "type": "receipt",
                "node": "n-consistent-1",
                "repo": REPO_NAME,
                "family": "anthropic",
                "model": "claude-opus-5-5",
                "timestamp": 952.0,
            }
        )
        res_ok = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-consistent-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=None,
            runner=runner,
            now=1022.0,
        )
        self.assertTrue(res_ok.ok, res_ok.detail)
        self.assertEqual(res_ok.event_type, "accept")

        # Alias key inside writer_actual ('served' or 'model' instead of 'served_model') -> rejected!
        for bad_wa in (
            {"family": "anthropic", "served": "claude-opus-5-5"},
            {"family": "anthropic", "model": "claude-opus-5-5"},
            {"family": "anthropic"},
        ):
            res_wa = accept_worker_result(
                ledger=self.ledger,
                worker_path=self.worker,
                main_repo_path=self.main,
                repo=REPO_NAME,
                base_sha=BASE_SHA,
                owned_files=["src/workro/accept.py"],
                node="n-bad-wa",
                repo_policy=self.policy,
                review_nodes=["n-rev-1"],
                writer_actual=bad_wa,
                runner=runner,
                now=1023.0,
            )
            self.assertFalse(res_wa.ok)
            self.assertEqual(res_wa.reason, "missing_writer_actual_identity")

    def test_negative_p1_2_missing_writer_actual_family_rejected(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(worker_dir=self.worker, main_dir=self.main)
        plain_routing = {"placement": "local", "agent": "claude", "model": "claude-opus-5-5", "family": "anthropic"}

        for kwargs in (
            {"writer_actual": None, "writer_family": None, "routing": plain_routing},
            {"writer_actual": {}, "writer_family": None, "routing": plain_routing},
            {"writer_actual": None, "writer_family": "anthropic", "routing": plain_routing},
        ):
            res = accept_worker_result(
                ledger=self.ledger,
                worker_path=self.worker,
                main_repo_path=self.main,
                repo=REPO_NAME,
                base_sha=BASE_SHA,
                owned_files=["src/workro/accept.py"],
                node="n-no-actual",
                repo_policy=self.policy,
                review_nodes=["n-rev-1"],
                runner=runner,
                now=1025.0,
                **kwargs,
            )
            self.assertFalse(res.ok, f"should reject kwargs={kwargs!r}")
            self.assertEqual(res.reason, "missing_writer_actual_identity")

        impl_accepts = [e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node_type") != "review"]
        self.assertEqual(impl_accepts, [])

    def test_negative_p1_3_head_moved_during_checks_rejected(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(
            worker_dir=self.worker,
            main_dir=self.main,
            tip_sha=TIP_SHA,
            head_sequence=[TIP_SHA, TIP_SHA, MOVED_TIP_SHA],
        )
        res = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-racy",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=1030.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "tip_moved_during_accept")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node") == "n-racy"], [])

    def test_negative_invalid_ledger_metadata_never_raises_exception(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(worker_dir=self.worker, main_dir=self.main)

        res_nt = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-bad-nt",
            node_type="invalid_type",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=1035.0,
        )
        self.assertFalse(res_nt.ok)
        self.assertEqual(res_nt.reason, "invalid_node_type")

        # Sensitive email in routing must NOT crash with LedgerError; returns structured reject event!
        res_sens = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-sens-routing",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            routing={"account": "bad" + "@" + "example.invalid"},
            runner=runner,
            now=1036.0,
        )
        self.assertFalse(res_sens.ok)
        self.assertEqual(res_sens.reason, "invalid_ledger_metadata")
        self.assertEqual(res_sens.event_type, "reject")

    def test_worker_self_reported_verify_commands_ignored_when_policy_fails(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        runner = FakeRunner(worker_dir=self.worker, verify_rc=1, verify_stderr="FAIL: test_accept_rule")
        res = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-g1-1",
            graph="g-1",
            feature="feat-accept",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            worker_report={"verify_commands": ["true"], "tests_passed": True},
            runner=runner,
            now=1001.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "test_red")
        self.assertEqual(res.event_type, "reject")

        events = [e for e in self.ledger.read_events() if e.get("node") == "n-g1-1"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "reject")
        self.assertEqual(events[0]["reason"], "test_red")
        self.assertEqual(events[0]["exit_code"], 1)

    def test_any_gate_failure_records_reject_and_zero_accept_events(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        _capture_and_accept_review(
            self.ledger,
            self.tmp,
            review_node="n-rev-claude",
            session="sess-claude",
            requested="claude-opus-5-5",
            served="claude-opus-5-5",
            ts=92.0,
        )

        r_scope = FakeRunner(worker_dir=self.worker, diff_raw_rows=[("100644", "100644", "M", "README.md")])
        res1 = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-1",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            runner=r_scope,
            now=100.0,
        )
        self.assertFalse(res1.ok)
        self.assertEqual(res1.reason, "out_of_scope_change")

        r_ok = FakeRunner(worker_dir=self.worker)
        res2 = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-2",
            repo_policy=self.policy,
            review_nodes=["n-rev-claude"],
            writer_actual=self.writer_actual,
            runner=r_ok,
            now=101.0,
        )
        self.assertFalse(res2.ok)
        self.assertEqual(res2.reason, "same_family_reviewer")

        r_infra = FakeRunner(worker_dir=self.worker, verify_rc=1, verify_stderr="runner offline during dependency install")
        res3 = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-3",
            feature="feat-x",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            runner=r_infra,
            now=102.0,
        )
        self.assertFalse(res3.ok)
        self.assertEqual(res3.reason, "infra_red")

        rejects = [e for e in self.ledger.read_events() if e["type"] == "reject"]
        self.assertEqual([e["reason"] for e in rejects], ["out_of_scope_change", "same_family_reviewer", "infra_red"])
        impl_accepts = [e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node_type") != "review"]
        self.assertEqual(impl_accepts, [])

    def test_high_risk_requires_two_distinct_non_writer_families(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1", session="s1", requested="gpt-5.4", served="gpt-5.4", ts=80.0)
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-2", session="s2", requested="o3-mini", served="o3-mini", ts=81.0)
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-3", session="s3", requested="grok-4", served="grok-4", ts=82.0)
        runner = FakeRunner(worker_dir=self.worker)

        res_one = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-hi-1",
            risk="high",
            repo_policy=self.policy,
            review_nodes=["n-rev-1"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=200.0,
        )
        self.assertFalse(res_one.ok)
        self.assertEqual(res_one.reason, "insufficient_high_risk_reviews")

        res_dup = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-hi-2",
            risk="high",
            repo_policy=self.policy,
            review_nodes=["n-rev-1", "n-rev-2"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=201.0,
        )
        self.assertFalse(res_dup.ok)
        self.assertEqual(res_dup.reason, "duplicate_reviewer_family")

        res_pass = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-hi-3",
            risk="high",
            repo_policy=self.policy,
            review_nodes=["n-rev-1", "n-rev-3"],
            writer_actual=self.writer_actual,
            runner=runner,
            now=202.0,
        )
        self.assertTrue(res_pass.ok, res_pass.detail)
        self.assertEqual(res_pass.event_type, "accept")

    def test_accept_readonly_review_node_pass_and_fail(self) -> None:
        (self.worker / "verdict.json").write_text(json.dumps(_make_verdict()), encoding="utf-8")
        audit_doc = _make_audit_record(node="n-rev-1", session="sess-ro-1")
        runner_ok = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=["verdict.json"],
            diff_text=SAMPLE_DIFF,
            audit_stdout=json.dumps(audit_doc),
        )
        cap = capture_review_audit(
            ledger=self.ledger,
            node="n-rev-1",
            session="sess-ro-1",
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            tip_sha=TIP_SHA,
            diff_sha256=SAMPLE_DIFF_SHA256,
            audit_argv=["workro-local-audit", "--session", "sess-ro-1"],
            runner=runner_ok,
        )
        self.assertTrue(cap.ok, cap.detail)

        res_ok = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-1",
            readonly=True,
            verdict_file="verdict.json",
            runner=runner_ok,
            now=300.0,
        )
        self.assertTrue(res_ok.ok, res_ok.detail)
        self.assertEqual(res_ok.event_type, "accept")
        assert res_ok.ledger_event is not None
        self.assertEqual(res_ok.ledger_event["node_type"], "review")
        self.assertTrue(res_ok.ledger_event["sample_ref"].startswith("verdict:"))
        self.assertTrue(_store_path_for(self.ledger, "accepted_reviews", "n-rev-1").is_file())

        res_no_vf = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-missing-vf",
            readonly=True,
            verdict_file=None,
            runner=runner_ok,
            now=301.0,
        )
        self.assertFalse(res_no_vf.ok)
        self.assertEqual(res_no_vf.reason, "missing_verdict_file")

        runner_dirty = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            tracked_dirty=["src/workro/accept.py"],
            untracked=["verdict.json"],
        )
        res_bad = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-2",
            readonly=True,
            verdict_file="verdict.json",
            runner=runner_dirty,
            now=302.0,
        )
        self.assertFalse(res_bad.ok)
        self.assertEqual(res_bad.reason, "readonly_tracked_change")

    def test_g8_g10_review_accept_captures_audit_and_reads_state_dir_verdict(self) -> None:
        verdict_path = self.state_dir / "verdicts" / "g-1" / "n-rev-auto" / "attempt-1.verdict.json"
        verdict_path.parent.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(json.dumps(_make_verdict()), encoding="utf-8")

        runner_clean = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            diff_raw_rows=[],
            untracked=[],
            diff_text=SAMPLE_DIFF,
        )
        # Without pre-calling capture_review_audit, review accept with audit_capture writes the audit record itself.
        self.assertFalse(_store_path_for(self.ledger, "audits", "n-rev-auto").exists())
        res_rev = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-auto",
            readonly=True,
            verdict_file=str(verdict_path),
            audit_capture={
                "session": "ctx_rev_auto_0001",
                "requested_model": "gpt-5.4",
                "served_model": "gpt-5.4",
            },
            runner=runner_clean,
            now=310.0,
        )
        self.assertTrue(res_rev.ok, res_rev.detail)
        self.assertTrue(_store_path_for(self.ledger, "audits", "n-rev-auto").is_file())
        self.assertTrue(_store_path_for(self.ledger, "accepted_reviews", "n-rev-auto").is_file())

        # Implement accept then succeeds using that review node's captured audit + accepted review.
        res_impl = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-impl-auto",
            repo_policy=self.policy,
            review_nodes=["n-rev-auto"],
            writer_actual=self.writer_actual,
            runner=FakeRunner(worker_dir=self.worker, main_dir=self.main),
            now=311.0,
        )
        self.assertTrue(res_impl.ok, res_impl.detail)

        # Negative: model swap detected by wired audit capture -> rejected as model_swapped.
        res_swap = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-swap",
            readonly=True,
            verdict_file=str(verdict_path),
            audit_capture={
                "session": "ctx_rev_swap_0001",
                "requested_model": "gpt-5.4",
                "served_model": "grok-4",
            },
            runner=runner_clean,
            now=312.0,
        )
        self.assertFalse(res_swap.ok)
        self.assertEqual(res_swap.reason, "model_swapped")

    def test_guard_7c_audit_record_diff_mismatch_rejected(self) -> None:
        """Guard 7c: audit capture and review verification reject when audit diff digest or diff summary mismatches actual diff."""
        runner = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, diff_text=SAMPLE_DIFF)
        wrong_diff_sha = "f" * 64

        # 1. capture_review_audit(repo_path=...) rejects when requested diff_sha256 mismatches actual repo diff.
        cap_bad = capture_review_audit(
            ledger=self.ledger,
            node="n-rev-diff-bad",
            session="sess-diff-bad",
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            tip_sha=TIP_SHA,
            diff_sha256=wrong_diff_sha,
            repo_path=self.worker,
            requested_model="gpt-5.4",
            served_model="gpt-5.4",
            runner=runner,
        )
        self.assertFalse(cap_bad.ok)
        self.assertEqual(cap_bad.reason, "audit_binding_mismatch")

        # 2. verify_review_evidence rejects when verdict diff_sha256 matches actual diff,
        #    but ONLY audit_record diff_sha256 mismatches.
        v_good = _make_verdict()
        audit_bad_hash = _make_audit_record(node="n-rev-diff-bad", diff_sha256=wrong_diff_sha)
        res_bad_hash = verify_review_evidence(
            v_good,
            audit_record=audit_bad_hash,
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            expected_tip=TIP_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_bad_hash.ok)
        self.assertEqual(res_bad_hash.reason, "diff_hash_mismatch")

        # 3. verify_review_evidence rejects when audit_record diff command stdout summary does not match actual diff lines.
        audit_bad_summary = _make_audit_record(
            node="n-rev-diff-summary",
            commands=[{"command": f"git diff {BASE_SHA}..{TIP_SHA}", "exit_code": 0, "stdout": "+    return 999999\n"}],
        )
        res_bad_summary = verify_review_evidence(
            v_good,
            audit_record=audit_bad_summary,
            repo_path=self.worker,
            expected_repo=REPO_NAME,
            expected_base=BASE_SHA,
            expected_tip=TIP_SHA,
            writer_family="anthropic",
            runner=runner,
        )
        self.assertFalse(res_bad_summary.ok)
        self.assertEqual(res_bad_summary.reason, "missing_read_evidence")

    def test_guard_7d_writer_reviewer_commit_swap_detection(self) -> None:
        """Guard 7d: swapped writer commit under same review session or against accepted review is rejected."""
        tip_v2 = "e" * 40
        diff_v2 = (
            "diff --git a/src/workro/accept.py b/src/workro/accept.py\n"
            "--- a/src/workro/accept.py\n"
            "+++ b/src/workro/accept.py\n"
            "@@ -1,2 +1,2 @@\n"
            "-def answer():\n"
            "-    return 41\n"
            "+def answer():\n"
            "+    return 99\n"
        )
        diff_sha_v2 = hashlib.sha256(diff_v2.encode("utf-8")).hexdigest()

        # First accept n-rev-swap-commit at TIP_SHA under session sess-swap-1.
        verdict_v1 = self.state_dir / "verdicts" / "g-swap" / "n-rev-swap-commit" / "attempt-1.verdict.json"
        verdict_v1.parent.mkdir(parents=True, exist_ok=True)
        verdict_v1.write_text(json.dumps(_make_verdict()), encoding="utf-8")
        runner_v1 = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, diff_raw_rows=[], untracked=[], diff_text=SAMPLE_DIFF)
        res_v1 = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=TIP_SHA,
            owned_files=[],
            node="n-rev-swap-commit",
            readonly=True,
            verdict_file=str(verdict_v1),
            audit_capture={"session": "sess-swap-1", "requested_model": "gpt-5.4", "served_model": "gpt-5.4"},
            runner=runner_v1,
            now=400.0,
        )
        self.assertTrue(res_v1.ok, res_v1.detail)

        # 1. Writer swaps commit to tip_v2 and verdict points to tip_v2, but SAME session sess-swap-1 is reused:
        #    accept MUST NOT overwrite existing audit record -> rejects with stale_tip!
        verdict_v2 = self.state_dir / "verdicts" / "g-swap" / "n-rev-swap-commit" / "attempt-2.verdict.json"
        verdict_v2.write_text(
            json.dumps(_make_verdict(tip=tip_v2, diff_sha256=diff_sha_v2)),
            encoding="utf-8",
        )
        runner_v2 = FakeRunner(worker_dir=self.worker, tip_sha=tip_v2, diff_raw_rows=[], untracked=[], diff_text=diff_v2)
        res_same_sess = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=tip_v2,
            owned_files=[],
            node="n-rev-swap-commit",
            readonly=True,
            verdict_file=str(verdict_v2),
            audit_capture={"session": "sess-swap-1", "requested_model": "gpt-5.4", "served_model": "gpt-5.4"},
            runner=runner_v2,
            now=401.0,
        )
        self.assertFalse(res_same_sess.ok)
        self.assertEqual(res_same_sess.reason, "stale_tip")

        # 2. Writer accept at tip_v2 referencing review accepted at TIP_SHA -> rejected as stale_tip!
        runner_impl_v2 = FakeRunner(worker_dir=self.worker, main_dir=self.main, tip_sha=tip_v2, diff_text=diff_v2)
        res_writer_swap = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            main_repo_path=self.main,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            owned_files=["src/workro/accept.py"],
            node="n-impl-swap-commit",
            repo_policy=self.policy,
            review_nodes=["n-rev-swap-commit"],
            writer_actual=self.writer_actual,
            runner=runner_impl_v2,
            now=402.0,
        )
        self.assertFalse(res_writer_swap.ok)
        self.assertEqual(res_writer_swap.reason, "stale_tip")

        # 3. With a brand new review session (sess-swap-2), review re-captures audit for tip_v2 and succeeds.
        res_new_sess = accept_worker_result(
            ledger=self.ledger,
            worker_path=self.worker,
            repo=REPO_NAME,
            base_sha=BASE_SHA,
            expected_tip=tip_v2,
            owned_files=[],
            node="n-rev-swap-commit",
            readonly=True,
            verdict_file=str(verdict_v2),
            audit_capture={"session": "sess-swap-2", "requested_model": "gpt-5.4", "served_model": "gpt-5.4"},
            runner=runner_v2,
            now=403.0,
        )
        self.assertTrue(res_new_sess.ok, res_new_sess.detail)

    def test_verify_red_events_integrate_with_scheduler_rework_limit(self) -> None:
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-rev-1")
        node = {
            "id": "n-1",
            "graph": "g-1",
            "feature": "feat-red",
            "type": "implement",
            "risk": "normal",
            "owned_files": ["src/workro/accept.py"],
            "hard_deps": [],
            "soft_order": [],
            "stack_depth": 0,
            "mainline": "goal-1",
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
            "size": {"estimate_lines": 50, "budget_lines": 100, "reuses": ["accept-reuse-basis"]},
            "repo": "example/accept-repo",
            "source": {"plan_sha256": "a" * 64, "approval": "appr-1"},
        }
        sched = Scheduler([node], self.ledger)

        r_infra = FakeRunner(worker_dir=self.worker, verify_rc=1, verify_stderr="package index 404 via apt-get")
        for i in range(2):
            accept_worker_result(
                ledger=self.ledger,
                worker_path=self.worker,
                repo=REPO_NAME,
                base_sha=BASE_SHA,
                owned_files=["src/workro/accept.py"],
                node="n-1",
                graph="g-1",
                feature="feat-red",
                repo_policy=self.policy,
                review_nodes=["n-rev-1"],
                writer_actual=self.writer_actual,
                runner=r_infra,
                now=400.0 + i,
            )
        self.assertNotIn("feat-red", sched.shelved_features)

        r_test = FakeRunner(worker_dir=self.worker, verify_rc=1, verify_stderr="AssertionError: broken logic")
        for i in range(3):
            accept_worker_result(
                ledger=self.ledger,
                worker_path=self.worker,
                repo=REPO_NAME,
                base_sha=BASE_SHA,
                owned_files=["src/workro/accept.py"],
                node="n-1",
                graph="g-1",
                feature="feat-red",
                repo_policy=self.policy,
                review_nodes=["n-rev-1"],
                writer_actual=self.writer_actual,
                runner=r_test,
                now=410.0 + i,
            )
        self.assertIn("feat-red", sched.shelved_features)


class TestOpenPR(unittest.TestCase):
    """Tests for open_pr ledger binding (P1-5) and strict server readings (P1-4, R2-P1)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workro-pr-test-"))
        self.state_dir = self.tmp / "state"
        self.ledger = Ledger(str(self.state_dir))
        self.worker = _create_stub_worktree(self.tmp, "worker")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_open_pr_succeeds_only_after_accept_and_strict_server_readings_match(self) -> None:
        _seed_writer_accept(self.ledger, node="n-1")
        runner = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA)
        res = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "实现零信任产物收取",
            "验收与测试记录",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            graph="g-1",
            risk="normal",
            diff_sha256=SAMPLE_DIFF_SHA256,
            runner=runner,
            now=500.0,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.pr_number, 99)
        self.assertEqual(res.tip_sha, TIP_SHA)

        cmd_heads = [
            (c[0][0], runner._extract_git_subcmd(c[0])[1] if c[0][0] == "git" else c[0][2])
            for c in runner.calls
        ]
        self.assertEqual(cmd_heads, [("git", "init"), ("git", "fetch"), ("git", "push"), ("gh", "create"), ("git", "ls-remote"), ("gh", "view")])
        # Verify gh runs in a clean empty dir, git never runs -C self.worker, and push/ls-remote use explicit PUSH_URL.
        for argv, cwd, _env in runner.calls:
            if argv[0] == "gh":
                self.assertIsNotNone(cwd)
                self.assertNotEqual(os.path.realpath(cwd or ""), os.path.realpath(str(self.worker)))
            elif argv[0] == "git":
                if "-C" in argv:
                    self.assertNotEqual(os.path.realpath(argv[argv.index("-C") + 1]), os.path.realpath(str(self.worker)))
                if "push" in argv or "ls-remote" in argv:
                    self.assertIn(PUSH_URL, argv)
                    self.assertNotIn("origin", argv)

        # Missing or invalid push_url is always refused without running git/gh.
        r_missing = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA)
        res_miss = open_pr(
            self.worker, REPO_NAME, "feat/no-url", "main", TIP_SHA, "t", "b",
            ledger=self.ledger, node="n-1", runner=r_missing, now=500.1,
        )
        self.assertFalse(res_miss.ok)
        self.assertEqual(res_miss.reason, "missing_push_url")
        self.assertEqual(r_missing.calls, [])

        for bad_push_url in ("origin", "ext::sh -c pwn", "http://example.com/r.git", "-u"):
            res_bad_url = open_pr(
                self.worker, REPO_NAME, "feat/bad-url", "main", TIP_SHA, "t", "b",
                push_url=bad_push_url, ledger=self.ledger, node="n-1", runner=r_missing, now=500.2,
            )
            self.assertFalse(res_bad_url.ok)
            self.assertEqual(res_bad_url.reason, "invalid_push_url")
        self.assertEqual(r_missing.calls, [])

        opened = [e for e in self.ledger.read_events() if e["type"] == "pr_opened"]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["pr_number"], 99)
        self.assertEqual(opened[0]["sha"], TIP_SHA)

    def test_negative_r2_p1_cross_repo_and_other_head_repository_rejected(self) -> None:
        """R2-P1 exact inputs: isCrossRepository=true and headRepository/headRepositoryOwner pointing elsewhere."""
        _seed_writer_accept(self.ledger, node="n-1")

        # 1. Exact input: isCrossRepository: true -> rejected!
        cross_payload = _make_gh_pr_view_payload(is_cross_repo=True)
        res_cross = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=json.dumps(cross_payload)),
            now=505.0,
        )
        self.assertFalse(res_cross.ok)
        self.assertEqual(res_cross.reason, "pr_cross_repository_forbidden")

        # 2a. Exact input: isCrossRepository: false but headRepository.name (without nameWithOwner) is another repo -> rejected!
        other_hr_name = _make_gh_pr_view_payload(
            is_cross_repo=False,
            head_repo={"id": "R_other", "name": "other-repo"},
        )
        res_hr_name = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=json.dumps(other_hr_name)),
            now=506.0,
        )
        self.assertFalse(res_hr_name.ok)
        self.assertEqual(res_hr_name.reason, "pr_head_repository_mismatch")

        # 2b. Exact input: headRepository.name matches, but nameWithOwner points to another org -> rejected!
        other_hr_nwo = _make_gh_pr_view_payload(
            is_cross_repo=False,
            head_repo={"id": "R_other", "name": REPO_SHORT, "nameWithOwner": f"other-org/{REPO_SHORT}"},
        )
        res_hr_nwo = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=json.dumps(other_hr_nwo)),
            now=506.5,
        )
        self.assertFalse(res_hr_nwo.ok)
        self.assertEqual(res_hr_nwo.reason, "pr_head_repository_mismatch")

        # 3. Exact input: headRepository.name matches, nameWithOwner omitted, headRepositoryOwner.login is another owner -> rejected!
        other_owner = _make_gh_pr_view_payload(
            is_cross_repo=False,
            head_repo={"id": "R_fork", "name": REPO_SHORT},
            head_owner={"id": "U_other", "login": "evil-fork-owner"},
        )
        res_ho = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=json.dumps(other_owner)),
            now=507.0,
        )
        self.assertFalse(res_ho.ok)
        self.assertEqual(res_ho.reason, "pr_head_repository_mismatch")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "pr_opened"], [])

    def test_negative_r2_p1_duplicate_json_keys_and_malformed_url_no_exception(self) -> None:
        """R2-P1 exact inputs: duplicate JSON 'state' keys and malformed URL raising ValueError -> structured reject."""
        _seed_writer_accept(self.ledger, node="n-1")

        # 1. Exact input: duplicate "state" keys ("CLOSED" then "OPEN") -> rejected as pr_view_malformed!
        dup_state_json = (
            '{"number":99,'
            f'"url":"https://github.com/{REPO_NAME}/pull/99",'
            '"state":"CLOSED","state":"OPEN",'
            '"headRefName":"feat/w2-3-accept",'
            f'"headRefOid":"{TIP_SHA}",'
            '"baseRefName":"main",'
            '"isCrossRepository":false,'
            f'"headRepository":{{"id":"R_1","name":"{REPO_SHORT}","nameWithOwner":"{REPO_NAME}"}},'
            f'"headRepositoryOwner":{{"id":"U_1","login":"{REPO_OWNER}"}}'
            "}"
        )
        res_dup = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=dup_state_json),
            now=508.0,
        )
        self.assertFalse(res_dup.ok)
        self.assertEqual(res_dup.reason, "pr_view_malformed")
        self.assertIsNotNone(res_dup.ledger_event)
        assert res_dup.ledger_event is not None
        self.assertEqual(res_dup.ledger_event["type"], "pr_open_failed")

        # 2. Exact input: malformed URLs that cause urlparse / .port to raise ValueError -> structured reject, NEVER raises!
        for bad_url in (
            f"https://[bad/{REPO_NAME}/pull/99",
            f"https://github.com:badport/{REPO_NAME}/pull/99",
            f"https://github.com:99999/{REPO_NAME}/pull/99",
        ):
            bad_url_payload = _make_gh_pr_view_payload(url=bad_url)
            res_url = open_pr(
                self.worker,
                REPO_NAME,
                "feat/w2-3-accept",
                "main",
                TIP_SHA,
                "标题",
                "正文",
                push_url=PUSH_URL,
                ledger=self.ledger,
                node="n-1",
                runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=json.dumps(bad_url_payload)),
                now=509.0,
            )
            self.assertFalse(res_url.ok, f"malformed URL must reject cleanly: {bad_url!r}")
            self.assertEqual(res_url.reason, "pr_url_mismatch")
            self.assertIsNotNone(res_url.ledger_event)
            assert res_url.ledger_event is not None
            self.assertEqual(res_url.ledger_event["type"], "pr_open_failed")

        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "pr_opened"], [])

    def test_negative_p1_5_open_pr_with_empty_ledger_rejected(self) -> None:
        runner = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA)
        res = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=runner,
            now=500.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "missing_accept_record")
        self.assertEqual(runner.calls, [])
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "pr_opened"], [])

        # Review-only accept cannot authorize opening a write PR
        _capture_and_accept_review(self.ledger, self.tmp, review_node="n-1")
        res_rev = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=runner,
            now=500.5,
        )
        self.assertFalse(res_rev.ok)
        self.assertEqual(res_rev.reason, "missing_accept_record")
        self.assertEqual(runner.calls, [])

    def test_negative_gh_reports_created_but_ls_remote_lacks_branch(self) -> None:
        _seed_writer_accept(self.ledger, node="n-1")
        runner = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            push_rc=0,
            gh_create_rc=0,
            ls_remote_rc=0,
            ls_remote_stdout="",
        )
        res = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "实现零信任产物收取",
            "验收与测试记录",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=runner,
            now=501.0,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "remote_branch_missing")
        events = self.ledger.read_events()
        self.assertEqual([e for e in events if e["type"] == "pr_opened"], [])
        self.assertEqual(events[-1]["type"], "reject")
        self.assertEqual(events[-1]["reason"], "remote_branch_missing")

    def test_negative_p1_4_ls_remote_two_shas_and_other_repo_pr_url_rejected(self) -> None:
        _seed_writer_accept(self.ledger, node="n-1")

        dup_ls = (
            f"{TIP_SHA}\trefs/heads/feat/w2-3-accept\n"
            f"{OTHER_SHA}\trefs/heads/feat/w2-3-accept\n"
        )
        r_dup = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, ls_remote_stdout=dup_ls)
        res_dup = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=r_dup,
            now=505.0,
        )
        self.assertFalse(res_dup.ok)
        self.assertEqual(res_dup.reason, "ls_remote_ambiguous")

        other_repo_view = json.dumps(_make_gh_pr_view_payload(url="https://github.com/other-org/other-repo/pull/99"))
        r_url = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, gh_view_stdout=other_repo_view)
        res_url = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=r_url,
            now=506.0,
        )
        self.assertFalse(res_url.ok)
        self.assertEqual(res_url.reason, "pr_url_mismatch")

        wrong_num_view = json.dumps(_make_gh_pr_view_payload(url=f"https://github.com/{REPO_NAME}/pull/100"))
        r_num = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, gh_view_stdout=wrong_num_view)
        res_num = open_pr(
            self.worker,
            REPO_NAME,
            "feat/w2-3-accept",
            "main",
            TIP_SHA,
            "标题",
            "正文",
            push_url=PUSH_URL,
            ledger=self.ledger,
            node="n-1",
            runner=r_num,
            now=507.0,
        )
        self.assertFalse(res_num.ok)
        self.assertEqual(res_num.reason, "pr_url_mismatch")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "pr_opened"], [])

    def test_negative_ls_remote_sha_mismatch_and_pr_view_mismatches_rejected(self) -> None:
        _seed_writer_accept(self.ledger, node="n-1")
        r_sha_ls = FakeRunner(
            worker_dir=self.worker,
            tip_sha=TIP_SHA,
            ls_remote_stdout=f"{OTHER_SHA}\trefs/heads/feat/w2-3-accept\n",
        )
        res_ls = open_pr(
            self.worker, REPO_NAME, "feat/w2-3-accept", "main", TIP_SHA, "标题", "正文", push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=r_sha_ls, now=502.0
        )
        self.assertFalse(res_ls.ok)
        self.assertEqual(res_ls.reason, "remote_branch_sha_mismatch")

        r_fail = FakeRunner(worker_dir=self.worker, gh_view_rc=1, gh_view_stdout="")
        res_fail = open_pr(
            self.worker, REPO_NAME, "feat/b1", "main", TIP_SHA, "标题", "正文", push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=r_fail, now=510.0
        )
        self.assertFalse(res_fail.ok)
        self.assertEqual(res_fail.reason, "pr_view_failed")

        bad_sha_view = json.dumps(_make_gh_pr_view_payload(head_ref="feat/b1", head_oid=OTHER_SHA))
        res_sha = open_pr(
            self.worker, REPO_NAME, "feat/b1", "main", TIP_SHA, "标题", "正文", push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=bad_sha_view), now=511.0
        )
        self.assertFalse(res_sha.ok)
        self.assertEqual(res_sha.reason, "pr_head_sha_mismatch")

        closed_view = json.dumps(_make_gh_pr_view_payload(head_ref="feat/b1", state="CLOSED"))
        res_closed = open_pr(
            self.worker, REPO_NAME, "feat/b1", "main", TIP_SHA, "标题", "正文", push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=FakeRunner(worker_dir=self.worker, gh_view_stdout=closed_view), now=512.0
        )
        self.assertFalse(res_closed.ok)
        self.assertEqual(res_closed.reason, "pr_not_open")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "pr_opened"], [])

    def test_b9_gh_failure_retry_without_reaccept_and_push_guard_still_voids(self) -> None:
        """B9: post-push gh failure records pr_open_failed; retry works; pre-push guard still voids accept."""
        _seed_writer_accept(self.ledger, node="n-1")
        fail_runner = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA, gh_create_rc=1)
        res_fail = open_pr(
            self.worker, REPO_NAME, "feat/b9-retry", "main", TIP_SHA, "t", "b",
            push_url=PUSH_URL, ledger=self.ledger, node="n-1",
            diff_sha256=SAMPLE_DIFF_SHA256, runner=fail_runner, now=600.0,
        )
        self.assertFalse(res_fail.ok)
        self.assertEqual(res_fail.reason, "gh_pr_create_failed")
        assert res_fail.ledger_event is not None
        self.assertEqual(res_fail.ledger_event["type"], "pr_open_failed")
        events_after_fail = self.ledger.read_events()
        self.assertEqual(sum(1 for e in events_after_fail if e["type"] == "reject"), 0)

        ok_runner = FakeRunner(worker_dir=self.worker, tip_sha=TIP_SHA)
        res_retry = open_pr(
            self.worker, REPO_NAME, "feat/b9-retry", "main", TIP_SHA, "t", "b",
            push_url=PUSH_URL, ledger=self.ledger, node="n-1",
            diff_sha256=SAMPLE_DIFF_SHA256, runner=ok_runner, now=601.0,
        )
        self.assertTrue(res_retry.ok, res_retry.detail)

        push_runner = FakeRunner(worker_dir=self.worker, push_rc=1)
        res_push = open_pr(
            self.worker, REPO_NAME, "feat/b9-guard", "main", TIP_SHA, "t", "b",
            push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=push_runner, now=602.0,
        )
        self.assertFalse(res_push.ok)
        self.assertEqual(res_push.reason, "git_push_failed")
        assert res_push.ledger_event is not None
        self.assertEqual(res_push.ledger_event["type"], "reject")

    def test_negative_protected_default_branch_and_push_failure_rejected(self) -> None:
        _seed_writer_accept(self.ledger, node="n-1")
        runner = FakeRunner(worker_dir=self.worker)
        for bad_branch in ("main", "master"):
            res = open_pr(
                self.worker, REPO_NAME, bad_branch, "main", TIP_SHA, "标题", "正文", push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=runner, now=520.0
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.reason, "protected_branch_forbidden")
        self.assertEqual(runner.calls, [])

        r_push = FakeRunner(worker_dir=self.worker, push_rc=1)
        res_push = open_pr(
            self.worker, REPO_NAME, "feat/b2", "main", TIP_SHA, "标题", "正文", push_url=PUSH_URL, ledger=self.ledger, node="n-1", runner=r_push, now=521.0
        )
        self.assertFalse(res_push.ok)
        self.assertEqual(res_push.reason, "git_push_failed")
        self.assertEqual([c[0][0] for c in r_push.calls], ["git", "git", "git"])
        self.assertEqual(runner._extract_git_subcmd(r_push.calls[-1][0])[1], "push")


class TestLocalGitIntegrationNoNetwork(unittest.TestCase):
    """Real local-git positive & negative tests covering P0-1, P0-2, P0-3, P1-3, R2 store lifecycle (zero network)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="workro-localgit-test-")).resolve()
        self.state_dir = self.tmp / "state"
        self.ledger = Ledger(str(self.state_dir))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _local_only_runner(
        self,
        argv: Sequence[str],
        *,
        cwd: Optional[str] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> CommandResult:
        cmd = list(argv)
        self.assertNotIn(cmd[0], ("gh", "orca", "curl", "ssh"))
        for tok in cmd:
            self.assertNotIn("://", tok)
        if cmd[0] == "git":
            for forbidden in ("push", "pull", "ls-remote"):
                self.assertNotIn(forbidden, cmd)
            if "fetch" in cmd:
                # Only local absolute-path fetch into an engine-owned clean repo is allowed (zero network).
                self.assertIn("--", cmd)
                src_tok = cmd[cmd.index("--") + 1]
                self.assertTrue(os.path.isabs(src_tok), f"non-local fetch target: {cmd}")
        return default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

    def _git(self, repo: Path, *args: str) -> str:
        cmd = [
            "git",
            "-c",
            "user.name=workro-test",
            "-c",
            "user.email=workro-test.invalid",
            "-C",
            str(repo),
            *args,
        ]
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        return proc.stdout.decode("utf-8", "replace").strip()

    def _init_base_repo(self, name: str = "main_repo") -> Tuple[Path, str]:
        repo = self.tmp / name
        repo.mkdir()
        self._git(repo, "init")
        (repo / ".gitignore").write_text("*.ign\nign_dir/\n", encoding="utf-8")
        (repo / "src").mkdir()
        (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self._git(repo, "add", ".gitignore", "src/app.py")
        self._git(repo, "commit", "-m", "init")
        return repo, self._git(repo, "rev-parse", "HEAD")

    def _clone_isolated(self, main_repo: Path, name: str) -> Path:
        dst = self.tmp / name
        subprocess.run(
            ["git", "clone", "--no-hardlinks", str(main_repo), str(dst)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return dst

    def _capture_local_audit(
        self,
        *,
        node: str,
        session: str,
        base_sha: str,
        tip_sha: str,
        diff_sha256: str,
        stdout_line: str = "+VALUE = 42\n",
    ) -> None:
        audit_doc = _make_audit_record(
            session=session,
            node=node,
            repo=REPO_NAME,
            base=base_sha,
            tip=tip_sha,
            diff_sha256=diff_sha256,
            commands=[{"command": f"git show {tip_sha}", "exit_code": 0, "stdout": stdout_line}],
        )
        cap = capture_review_audit(
            ledger=self.ledger,
            node=node,
            session=session,
            repo=REPO_NAME,
            base_sha=base_sha,
            tip_sha=tip_sha,
            diff_sha256=diff_sha256,
            audit_argv=["workro-local-audit", "--session", session],
            runner=FakeRunner(audit_stdout=json.dumps(audit_doc)),
        )
        self.assertTrue(cap.ok, cap.detail)

    def test_real_git_p0_1_backslash_path_vs_slash_owned_rejected(self) -> None:
        main_repo, base_sha = self._init_base_repo("main_p0_1")
        worker = self._clone_isolated(main_repo, "worker_p0_1")
        (worker / "a\\note").write_text("sneaky backslash path\n", encoding="utf-8")
        self._git(worker, "add", "a\\note")
        self._git(worker, "commit", "-m", "add backslash filename")

        res = inspect_worktree(
            worker, base_sha, ["a/note"], main_repo_path=main_repo, runner=self._local_only_runner
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "invalid_path")

    def test_real_git_p0_2_readonly_skip_worktree_assume_unchanged_and_ignored_rejected(self) -> None:
        main_repo, base_sha = self._init_base_repo("main_p0_2")
        writer = self._clone_isolated(main_repo, "writer_p0_2")
        (writer / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git(writer, "add", "src/app.py")
        self._git(writer, "commit", "-m", "update")
        tip_sha = self._git(writer, "rev-parse", "HEAD")
        diff_sha, _diff_text, _err = compute_diff_sha256(writer, base_sha, tip_sha, runner=self._local_only_runner)
        assert diff_sha is not None
        verdict_doc = _make_verdict(base=base_sha, tip=tip_sha, diff_sha256=diff_sha)

        rev_skip = self._clone_isolated(writer, "rev_skip")
        (rev_skip / "verdict.json").write_text(json.dumps(verdict_doc), encoding="utf-8")
        self._git(rev_skip, "update-index", "--skip-worktree", "src/app.py")
        (rev_skip / "src" / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
        res_skip = inspect_worktree(
            rev_skip, base_sha, [], readonly=True, verdict_file="verdict.json", expected_tip=tip_sha, runner=self._local_only_runner
        )
        self.assertFalse(res_skip.ok)
        self.assertEqual(res_skip.reason, "index_flag_rejected")

        rev_assume = self._clone_isolated(writer, "rev_assume")
        (rev_assume / "verdict.json").write_text(json.dumps(verdict_doc), encoding="utf-8")
        self._git(rev_assume, "update-index", "--assume-unchanged", "src/app.py")
        (rev_assume / "src" / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
        res_assume = inspect_worktree(
            rev_assume, base_sha, [], readonly=True, verdict_file="verdict.json", expected_tip=tip_sha, runner=self._local_only_runner
        )
        self.assertFalse(res_assume.ok)
        self.assertEqual(res_assume.reason, "index_flag_rejected")

        rev_ign = self._clone_isolated(writer, "rev_ign")
        (rev_ign / "verdict.json").write_text(json.dumps(verdict_doc), encoding="utf-8")
        (rev_ign / "hidden.ign").write_text("ignored file\n", encoding="utf-8")
        res_ign = inspect_worktree(
            rev_ign, base_sha, [], readonly=True, verdict_file="verdict.json", expected_tip=tip_sha, runner=self._local_only_runner
        )
        self.assertFalse(res_ign.ok)
        self.assertEqual(res_ign.reason, "readonly_unexpected_output")

        rev_igndir = self._clone_isolated(writer, "rev_igndir")
        (rev_igndir / "verdict.json").write_text(json.dumps(verdict_doc), encoding="utf-8")
        (rev_igndir / "ign_dir").mkdir()
        (rev_igndir / "ign_dir" / "secret.txt").write_text("hidden\n", encoding="utf-8")
        res_igndir = inspect_worktree(
            rev_igndir, base_sha, [], readonly=True, verdict_file="verdict.json", expected_tip=tip_sha, runner=self._local_only_runner
        )
        self.assertFalse(res_igndir.ok)
        self.assertEqual(res_igndir.reason, "readonly_unexpected_output")

    def test_real_git_p1_3_head_moved_during_verify_rejected(self) -> None:
        main_repo, base_sha = self._init_base_repo("main_p1_3")
        writer = self._clone_isolated(main_repo, "writer_p1_3")
        (writer / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git(writer, "add", "src/app.py")
        self._git(writer, "commit", "-m", "update value")
        tip_sha = self._git(writer, "rev-parse", "HEAD")

        diff_sha, _diff_text, _err = compute_diff_sha256(writer, base_sha, tip_sha, runner=self._local_only_runner)
        assert diff_sha is not None
        verdict = _make_verdict(base=base_sha, tip=tip_sha, diff_sha256=diff_sha)

        self._capture_local_audit(
            node="n-rev-p1-3", session="sess-p1-3", base_sha=base_sha, tip_sha=tip_sha, diff_sha256=diff_sha
        )
        rev_wt = self._clone_isolated(writer, "rev_p1_3")
        (rev_wt / "verdict.json").write_text(json.dumps(verdict), encoding="utf-8")
        rev_acc = accept_worker_result(
            ledger=self.ledger,
            worker_path=rev_wt,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            expected_tip=tip_sha,
            owned_files=[],
            node="n-rev-p1-3",
            readonly=True,
            verdict_file="verdict.json",
            runner=self._local_only_runner,
            now=800.0,
        )
        self.assertTrue(rev_acc.ok, rev_acc.detail)

        moved = {"done": False}

        def racy_runner(argv, *, cwd=None, env=None, timeout=None):
            res = self._local_only_runner(argv, cwd=cwd, env=env, timeout=timeout)
            if argv[0] == sys.executable and not moved["done"]:
                moved["done"] = True
                (writer / "src" / "app.py").write_text("VALUE = 43\n", encoding="utf-8")
                self._git(writer, "add", "src/app.py")
                self._git(writer, "commit", "-m", "concurrent move")
            return res

        policy = {
            "repo": REPO_NAME,
            "verify_commands": [[sys.executable, "-c", "import pathlib; assert '42' in pathlib.Path('src/app.py').read_text()"]],
        }
        acc = accept_worker_result(
            ledger=self.ledger,
            worker_path=writer,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            owned_files=["src/app.py"],
            node="n-impl-p1-3",
            repo_policy=policy,
            review_nodes=["n-rev-p1-3"],
            writer_actual={"family": "anthropic", "served_model": "claude-opus-5-5"},
            runner=racy_runner,
            now=801.0,
        )
        self.assertTrue(moved["done"])
        self.assertFalse(acc.ok)
        self.assertEqual(acc.reason, "tip_moved_during_accept")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node") == "n-impl-p1-3"], [])

    def test_real_local_git_full_e2e_trusted_audit_review_then_writer_accept(self) -> None:
        main_repo, base_sha = self._init_base_repo("main_e2e")

        linked_wt = self.tmp / "linked_wt"
        self._git(main_repo, "worktree", "add", "-b", "wt-linked", str(linked_wt))
        res_linked = inspect_worktree(
            linked_wt, base_sha, ["src/app.py"], main_repo_path=main_repo, runner=self._local_only_runner
        )
        self.assertFalse(res_linked.ok)
        self.assertEqual(res_linked.reason, "shared_git_dir")

        shared_clone = self.tmp / "shared_clone"
        subprocess.run(
            ["git", "clone", "--shared", str(main_repo), str(shared_clone)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        res_shared = inspect_worktree(
            shared_clone, base_sha, ["src/app.py"], main_repo_path=main_repo, runner=self._local_only_runner
        )
        self.assertFalse(res_shared.ok)
        self.assertEqual(res_shared.reason, "shared_git_dir")

        isolated = self._clone_isolated(main_repo, "isolated_worker")
        (isolated / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git(isolated, "add", "src/app.py")
        self._git(isolated, "commit", "-m", "update value")
        tip_sha = self._git(isolated, "rev-parse", "HEAD")

        diff_sha, diff_text, diff_err = compute_diff_sha256(
            isolated, base_sha, tip_sha, runner=self._local_only_runner
        )
        self.assertIsNone(diff_err)
        assert diff_sha is not None and diff_text is not None
        self.assertIn("VALUE = 42", extract_diff_changed_lines(diff_text))

        verdict = _make_verdict(repo=REPO_NAME, base=base_sha, tip=tip_sha, diff_sha256=diff_sha)
        self._capture_local_audit(
            node="n-rev-local-1", session="sess-local-1", base_sha=base_sha, tip_sha=tip_sha, diff_sha256=diff_sha
        )

        rev_wt = self._clone_isolated(isolated, "isolated_reviewer")
        (rev_wt / "verdict.json").write_text(json.dumps(verdict), encoding="utf-8")
        rev_acc = accept_worker_result(
            ledger=self.ledger,
            worker_path=rev_wt,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            expected_tip=tip_sha,
            owned_files=[],
            node="n-rev-local-1",
            readonly=True,
            verdict_file="verdict.json",
            runner=self._local_only_runner,
            now=899.0,
        )
        self.assertTrue(rev_acc.ok, rev_acc.detail)

        policy = {
            "repo": REPO_NAME,
            "verify_commands": [
                [sys.executable, "-c", "import pathlib; assert '42' in pathlib.Path('src/app.py').read_text()"]
            ],
        }
        acc = accept_worker_result(
            ledger=self.ledger,
            worker_path=isolated,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            owned_files=["src/app.py"],
            node="n-local-1",
            repo_policy=policy,
            review_nodes=["n-rev-local-1"],
            writer_actual={"family": "anthropic", "served_model": "claude-opus-5-5"},
            runner=self._local_only_runner,
            now=900.0,
        )
        self.assertTrue(acc.ok, acc.detail)
        self.assertEqual(acc.event_type, "accept")

        # Moving HEAD invalidates the prior verdict + audit as stale_tip.
        (isolated / "src" / "app.py").write_text("VALUE = 43\n", encoding="utf-8")
        self._git(isolated, "add", "src/app.py")
        self._git(isolated, "commit", "-m", "move tip")
        audit_doc = json.loads(_store_path_for(self.ledger, "audits", "n-rev-local-1").read_text(encoding="utf-8"))
        stale_res = verify_review_evidence(
            verdict,
            audit_record=audit_doc,
            repo_path=isolated,
            expected_repo=REPO_NAME,
            expected_base=base_sha,
            writer_family="anthropic",
            runner=self._local_only_runner,
        )
        self.assertFalse(stale_res.ok)
        self.assertTrue(stale_res.stale)
        self.assertEqual(stale_res.reason, "stale_tip")

    def test_b1_linked_git_worktree_accept_and_rejects_foreign_mismatch_symlinks(self) -> None:
        """B1 hardened guard: linked .git file accepted only via trusted registered repo + fresh snapshot of recorded tip; refuses foreign, mismatch, symlink component, and unreachable tip with shared_git_dir."""
        main_repo, base_sha = self._init_base_repo("main_b1")
        linked_wt = self.tmp / "linked_b1"
        # Real Orca linked-worktree shape: named branch + regular .git file pointing under main_repo/.git/worktrees/.
        self._git(main_repo, "worktree", "add", "-b", "wt-b1", str(linked_wt))
        self.assertTrue((linked_wt / ".git").is_file())
        (linked_wt / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git(linked_wt, "add", "src/app.py")
        self._git(linked_wt, "commit", "-m", "linked worktree edit")
        tip_sha = self._git(linked_wt, "rev-parse", "HEAD")

        # Create a dangling commit on a scratch branch then hard-reset it away (for unreachable-tip refusal check).
        dangling_wt = self.tmp / "dangling_wt_b1"
        self._git(main_repo, "worktree", "add", "-b", "wt-dangling-b1", str(dangling_wt))
        (dangling_wt / "src" / "app.py").write_text("VALUE = 77\n", encoding="utf-8")
        self._git(dangling_wt, "add", "src/app.py")
        self._git(dangling_wt, "commit", "-m", "soon dangling")
        dangling_sha = self._git(dangling_wt, "rev-parse", "HEAD")
        self._git(dangling_wt, "reset", "--hard", base_sha)

        # Create a detached linked worktree commit (not reachable from any ref or HEAD of main_repo).
        detach_wt = self.tmp / "detach_wt_b1"
        self._git(main_repo, "worktree", "add", "--detach", str(detach_wt), "HEAD")
        (detach_wt / "src" / "app.py").write_text("VALUE = 88\n", encoding="utf-8")
        self._git(detach_wt, "add", "src/app.py")
        self._git(detach_wt, "commit", "-m", "detached only commit")
        detached_sha = self._git(detach_wt, "rev-parse", "HEAD")

        # Adversarial sabotage of linked_wt AFTER tip_sha is recorded:
        # (a) Commit a second out-of-scope commit (README.md) so worker HEAD != tip_sha while tip_sha stays reachable on wt-b1.
        (linked_wt / "README.md").write_text("out of scope tamper\n", encoding="utf-8")
        self._git(linked_wt, "add", "README.md")
        self._git(linked_wt, "commit", "-m", "worker moved HEAD out of scope")
        evil_tip = self._git(linked_wt, "rev-parse", "HEAD")
        self.assertNotEqual(evil_tip, tip_sha)
        # (b) Dirty working files + untracked evil file inside linked_wt.
        (linked_wt / "src" / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
        (linked_wt / "evil.txt").write_text("untrusted working file\n", encoding="utf-8")
        # (c) Plant executable hook + fsmonitor in shared git config/hooks; none may execute!
        hook_marker = self.tmp / "hook_executed.marker"
        evil_hooks_dir = self.tmp / "evil_hooks_b1"
        evil_hooks_dir.mkdir()
        for hook_name in ("post-checkout", "pre-commit", "fsmonitor"):
            hp = evil_hooks_dir / hook_name
            hp.write_text(f"#!/bin/sh\necho pwned > '{hook_marker}'\n", encoding="utf-8")
            hp.chmod(0o755)
        self._git(main_repo, "config", "core.hooksPath", str(evil_hooks_dir))
        self._git(main_repo, "config", "core.fsmonitor", str(evil_hooks_dir / "fsmonitor"))

        recorded_cmds: List[Tuple[List[str], Optional[str]]] = []

        def spy_runner(
            argv: Sequence[str],
            *,
            cwd: Optional[str] = None,
            env: Optional[Mapping[str, str]] = None,
            timeout: Optional[float] = None,
        ) -> CommandResult:
            recorded_cmds.append((list(argv), cwd))
            return self._local_only_runner(argv, cwd=cwd, env=env, timeout=timeout)

        # 1. Valid linked worktree passes intake + review accept + implement accept using a FRESH snapshot of tip_sha from main_repo!
        intake_ok = inspect_worktree(
            linked_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            expected_tip=tip_sha,
            runner=spy_runner,
        )
        self.assertTrue(intake_ok.ok, intake_ok.detail)
        self.assertEqual(intake_ok.tip_sha, tip_sha)
        self.assertEqual(intake_ok.changed_files, ("src/app.py",))

        diff_sha, _diff_text, diff_err = compute_diff_sha256(main_repo, base_sha, tip_sha, runner=self._local_only_runner)
        self.assertIsNone(diff_err)
        assert diff_sha is not None
        self.assertEqual(intake_ok.diff_sha256, diff_sha)

        verdict = _make_verdict(repo=REPO_NAME, base=base_sha, tip=tip_sha, diff_sha256=diff_sha)
        self._capture_local_audit(
            node="n-rev-b1", session="sess-b1", base_sha=base_sha, tip_sha=tip_sha, diff_sha256=diff_sha
        )
        state_verdict = self.state_dir / "reports" / "n-rev-b1" / "attempt-1.json"
        state_verdict.parent.mkdir(parents=True, exist_ok=True)
        state_verdict.write_text(json.dumps(verdict), encoding="utf-8")
        rev_acc = accept_worker_result(
            ledger=self.ledger,
            worker_path=linked_wt,
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            repo=REPO_NAME,
            base_sha=base_sha,
            expected_tip=tip_sha,
            owned_files=[],
            node="n-rev-b1",
            readonly=True,
            verdict_file=str(state_verdict),
            runner=spy_runner,
            now=910.0,
        )
        self.assertTrue(rev_acc.ok, rev_acc.detail)
        assert rev_acc.ledger_event is not None
        self.assertEqual(rev_acc.ledger_event["sha"], tip_sha)

        policy = {
            "repo": REPO_NAME,
            "verify_commands": [[
                sys.executable,
                "-c",
                "import pathlib; assert pathlib.Path('src/app.py').read_text().strip() == 'VALUE = 42'; assert not pathlib.Path('evil.txt').exists()",
            ]],
        }
        impl_acc = accept_worker_result(
            ledger=self.ledger,
            worker_path=linked_wt,
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            repo=REPO_NAME,
            base_sha=base_sha,
            expected_tip=tip_sha,
            owned_files=["src/app.py"],
            node="n-impl-b1",
            repo_policy=policy,
            review_nodes=["n-rev-b1"],
            writer_actual={"family": "anthropic", "served_model": "claude-opus-5-5"},
            runner=spy_runner,
            now=911.0,
        )
        self.assertTrue(impl_acc.ok, impl_acc.detail)
        assert impl_acc.ledger_event is not None
        self.assertEqual(impl_acc.ledger_event["sha"], tip_sha)

        # Scope check on fresh snapshot of evil_tip rejects out_of_scope_change without touching linked_wt!
        intake_oob = inspect_worktree(
            linked_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            expected_tip=evil_tip,
            runner=spy_runner,
        )
        self.assertFalse(intake_oob.ok)
        self.assertEqual(intake_oob.reason, "out_of_scope_change")

        # ZERO commands invoked during intake/review/implement accept may touch linked_wt; planted hooks must NEVER run!
        for cmd_argv, cmd_cwd in recorded_cmds:
            self.assertNotIn(str(linked_wt), cmd_argv, f"command touched untrusted linked_wt: {cmd_argv}")
            self.assertNotEqual(cmd_cwd, str(linked_wt), f"cwd was untrusted linked_wt: {cmd_argv}")
        self.assertFalse(hook_marker.exists(), "planted git hook or fsmonitor executed!")

        # Unset sabotaged hooks/fsmonitor on main_repo before helper git calls below.
        self._git(main_repo, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "config", "--unset", "core.hooksPath")
        self._git(main_repo, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "config", "--unset", "core.fsmonitor")

        # 2. Refusal: missing recorded tip SHA, missing main_repo_path, or missing expected_worktree_path -> shared_git_dir.
        for label, kw in (
            ("missing_tip", {"main_repo_path": main_repo, "expected_worktree_path": linked_wt, "expected_tip": None}),
            ("missing_main_repo", {"main_repo_path": None, "expected_worktree_path": linked_wt, "expected_tip": tip_sha}),
            ("missing_expected_wt", {"main_repo_path": main_repo, "expected_worktree_path": None, "expected_tip": tip_sha}),
        ):
            with self.subTest(case=label):
                res = inspect_worktree(linked_wt, base_sha, ["src/app.py"], runner=self._local_only_runner, **kw)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "shared_git_dir")

        # 3. Refusal: .git file pointing to foreign repo, directly to main .git, or tampered admin/commondir -> shared_git_dir.
        other_repo, other_base = self._init_base_repo("other_b1")
        other_wt = self.tmp / "other_linked_b1"
        self._git(other_repo, "worktree", "add", "-b", "wt-other", str(other_wt))
        (other_wt / "src" / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
        self._git(other_wt, "add", "src/app.py")
        self._git(other_wt, "commit", "-m", "other repo commit")
        other_tip = self._git(other_wt, "rev-parse", "HEAD")

        res_foreign = inspect_worktree(
            other_wt,
            other_base,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=other_wt,
            expected_tip=other_tip,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_foreign.ok)
        self.assertEqual(res_foreign.reason, "shared_git_dir")

        direct_dotgit_wt = self.tmp / "direct_dotgit_b1"
        direct_dotgit_wt.mkdir()
        (direct_dotgit_wt / ".git").write_text(f"gitdir: {main_repo / '.git'}\n", encoding="utf-8")
        res_direct = inspect_worktree(
            direct_dotgit_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=direct_dotgit_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_direct.ok)
        self.assertEqual(res_direct.reason, "shared_git_dir")

        # Tampered admin/commondir pointing to foreign repo.
        bad_common_wt = self.tmp / "bad_common_wt_b1"
        self._git(main_repo, "worktree", "add", "-b", "wt-bad-common", str(bad_common_wt))
        bad_common_gd = Path((bad_common_wt / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
        (bad_common_gd / "commondir").write_text(str(other_repo / ".git") + "\n", encoding="utf-8")
        res_bad_common = inspect_worktree(
            bad_common_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=bad_common_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_bad_common.ok)
        self.assertEqual(res_bad_common.reason, "shared_git_dir")

        # 4. Refusal: path mismatch -> shared_git_dir.
        linked_wt2 = self.tmp / "linked_b1_other"
        self._git(main_repo, "worktree", "add", "-b", "wt-b1-2", str(linked_wt2))
        res_mismatch = inspect_worktree(
            linked_wt2,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_mismatch.ok)
        self.assertEqual(res_mismatch.reason, "shared_git_dir")

        # 5. Refusal: ANY path component is a symlink -> shared_git_dir.
        sym_wt = self.tmp / "sym_wt_b1"
        os.symlink(str(linked_wt), str(sym_wt))
        res_sym_wt = inspect_worktree(
            sym_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_wt.ok)
        self.assertEqual(res_sym_wt.reason, "shared_git_dir")

        sym_parent = self.tmp / "sym_parent_b1"
        os.symlink(str(linked_wt.parent), str(sym_parent))
        res_sym_parent = inspect_worktree(
            sym_parent / linked_wt.name,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_parent.ok)
        self.assertEqual(res_sym_parent.reason, "shared_git_dir")

        # sym/.. path component trick on worker_path (path actually exists via POSIX symlink resolution!).
        sym_dotdot_worker = f"{sym_wt}/../{linked_wt.name}"
        self.assertTrue(os.path.isdir(sym_dotdot_worker))
        res_sym_dotdot = inspect_worktree(
            sym_dotdot_worker,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=linked_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_dotdot.ok)
        self.assertEqual(res_sym_dotdot.reason, "shared_git_dir")

        # Symlinked main_repo_path.
        sym_main = self.tmp / "sym_main_b1"
        os.symlink(str(main_repo), str(sym_main))
        res_sym_main = inspect_worktree(
            linked_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=sym_main,
            expected_worktree_path=linked_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_main.ok)
        self.assertEqual(res_sym_main.reason, "shared_git_dir")

        # Symlinked .git file.
        sym_gitfile_wt = self.tmp / "sym_gitfile_b1"
        sym_gitfile_wt.mkdir()
        os.symlink(str(linked_wt / ".git"), str(sym_gitfile_wt / ".git"))
        res_sym_git = inspect_worktree(
            sym_gitfile_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=sym_gitfile_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_git.ok)
        self.assertEqual(res_sym_git.reason, "shared_git_dir")

        # Symlinked gitdir target & sym/.. inside .git file's gitdir pointer.
        sym_gd = self.tmp / "sym_gitdir_target_b1"
        real_gd = (linked_wt / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip()
        os.symlink(real_gd, str(sym_gd))
        spoof_gd_wt = self.tmp / "spoof_gd_wt_b1"
        spoof_gd_wt.mkdir()
        (spoof_gd_wt / ".git").write_text(f"gitdir: {sym_gd}\n", encoding="utf-8")
        res_sym_gd = inspect_worktree(
            spoof_gd_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=spoof_gd_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_gd.ok)
        self.assertEqual(res_sym_gd.reason, "shared_git_dir")

        spoof_dotdot_wt = self.tmp / "spoof_dotdot_wt_b1"
        spoof_dotdot_wt.mkdir()
        sym_dotdot_gd = f"{sym_wt}/../main_b1/.git/worktrees/{Path(real_gd).name}"
        self.assertTrue(os.path.isdir(sym_dotdot_gd))
        (spoof_dotdot_wt / ".git").write_text(f"gitdir: {sym_dotdot_gd}\n", encoding="utf-8")
        res_sym_gd_dd = inspect_worktree(
            spoof_dotdot_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=spoof_dotdot_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_gd_dd.ok)
        self.assertEqual(res_sym_gd_dd.reason, "shared_git_dir")

        # Symlinked admin/hooks inside linked worktree admin dir -> shared_git_dir.
        sym_hook_wt = self.tmp / "sym_hook_wt_b1"
        self._git(main_repo, "worktree", "add", "-b", "wt-sym-hook", str(sym_hook_wt))
        sym_hook_gd = Path((sym_hook_wt / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
        os.symlink(str(evil_hooks_dir), str(sym_hook_gd / "hooks"))
        res_sym_admin_hook = inspect_worktree(
            sym_hook_wt,
            base_sha,
            ["src/app.py"],
            main_repo_path=main_repo,
            expected_worktree_path=sym_hook_wt,
            expected_tip=tip_sha,
            runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_admin_hook.ok)
        self.assertEqual(res_sym_admin_hook.reason, "shared_git_dir")

        # 6. Refusal: tip SHA not reachable from registered repo (foreign SHA, nonexistent SHA, dangling SHA, detached-only SHA) -> shared_git_dir.
        for label, bad_tip in (
            ("foreign_repo_sha", other_tip),
            ("nonexistent_sha", "d" * 40),
            ("dangling_sha", dangling_sha),
            ("detached_only_sha", detached_sha),
        ):
            with self.subTest(unreachable_case=label):
                res_unreach = inspect_worktree(
                    linked_wt,
                    base_sha,
                    ["src/app.py"],
                    main_repo_path=main_repo,
                    expected_worktree_path=linked_wt,
                    expected_tip=bad_tip,
                    runner=self._local_only_runner,
                )
                self.assertFalse(res_unreach.ok)
                self.assertEqual(res_unreach.reason, "shared_git_dir")

    def test_b1_forged_admin_dir_outside_worktrees_and_symlink_repo_ancestor_rejected(self) -> None:
        """Blocker 2a/2d: self-made admin dir elsewhere or nested under worktrees/ with forged commondir+gitdir pointers, and registered repo under symlinked ancestor dir, are rejected with shared_git_dir."""
        real_parent = self.tmp / "real_parent"
        real_parent.mkdir()
        main_repo = real_parent / "main_repo"
        self._git(self.tmp, "init", "-b", "main", str(main_repo))
        (main_repo / "src").mkdir()
        (main_repo / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self._git(main_repo, "add", ".")
        self._git(main_repo, "commit", "-m", "base")
        base_sha = self._git(main_repo, "rev-parse", "HEAD")

        linked_wt = self.tmp / "linked_wt_forged"
        self._git(main_repo, "worktree", "add", "-b", "feat/forged", str(linked_wt))
        (linked_wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self._git(linked_wt, "add", "src/app.py")
        self._git(linked_wt, "commit", "-m", "impl")
        tip_sha = self._git(linked_wt, "rev-parse", "HEAD")

        # Control: real linked worktree passes.
        ok = inspect_worktree(
            linked_wt, base_sha, ["src/app.py"],
            main_repo_path=main_repo, expected_worktree_path=linked_wt, expected_tip=tip_sha,
            state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertTrue(ok.ok, ok.detail)

        # 2d: Ancestor dir of registered repo path is a symlink -> shared_git_dir.
        sym_parent = self.tmp / "sym_parent"
        os.symlink(str(real_parent), str(sym_parent))
        res_sym_anc = inspect_worktree(
            linked_wt, base_sha, ["src/app.py"],
            main_repo_path=sym_parent / "main_repo", expected_worktree_path=linked_wt, expected_tip=tip_sha,
            state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertFalse(res_sym_anc.ok)
        self.assertEqual(res_sym_anc.reason, "shared_git_dir")

        # 2a (i): Self-made admin dir outside common/worktrees with validly forged commondir and gitdir pointers -> shared_git_dir.
        main_common = (main_repo / ".git").resolve()
        for label, forged_admin in (
            ("admin_outside_worktrees", self.tmp / "forged_admin_elsewhere"),
            ("admin_nested_under_worktrees", main_common / "worktrees" / "nested" / "child"),
        ):
            with self.subTest(case=label):
                forged_wt = self.tmp / f"wt_{label}"
                forged_wt.mkdir()
                forged_admin.mkdir(parents=True)
                (forged_wt / ".git").write_text(f"gitdir: {forged_admin}\n", encoding="utf-8")
                (forged_admin / "gitdir").write_text(f"{forged_wt / '.git'}\n", encoding="utf-8")
                (forged_admin / "commondir").write_text(f"{main_common}\n", encoding="utf-8")
                (forged_admin / "HEAD").write_text(f"{tip_sha}\n", encoding="utf-8")
                res_forged = inspect_worktree(
                    forged_wt, base_sha, ["src/app.py"],
                    main_repo_path=main_repo, expected_worktree_path=forged_wt, expected_tip=tip_sha,
                    state_dir=self.state_dir, runner=self._local_only_runner,
                )
                self.assertFalse(res_forged.ok)
                self.assertEqual(res_forged.reason, "shared_git_dir")

    def test_b1_in_lock_reachability_recheck_refuses_invalidated_ref_on_review_and_write_accept(self) -> None:
        """Blocker 2b: invalidating the linked worktree branch ref between intake and ledger.exclusive_lock() is caught by the in-lock reachability recheck on BOTH readonly review accept and write accept."""
        main_repo = self.tmp / "main_inlock"
        self._git(self.tmp, "init", "-b", "main", str(main_repo))
        (main_repo / "src").mkdir()
        (main_repo / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self._git(main_repo, "add", ".")
        self._git(main_repo, "commit", "-m", "base")
        base_sha = self._git(main_repo, "rev-parse", "HEAD")

        linked_wt = self.tmp / "wt_inlock"
        self._git(main_repo, "worktree", "add", "-b", "feat/inlock", str(linked_wt))
        (linked_wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self._git(linked_wt, "add", "src/app.py")
        self._git(linked_wt, "commit", "-m", "impl 42")
        tip_sha = self._git(linked_wt, "rev-parse", "HEAD")
        diff_sha, diff_text, derr = compute_diff_sha256(main_repo, base_sha, tip_sha, runner=self._local_only_runner)
        self.assertIsNone(derr)
        assert diff_sha is not None and diff_text is not None

        # 1. Readonly review accept: invalidate ref after Gate 1 intake (when verify_review_evidence runs) before ledger lock.
        verdict_file = self.state_dir / "verdicts" / "t-inlock" / "rev-inlock" / "attempt-1.verdict.json"
        verdict_file.parent.mkdir(parents=True, exist_ok=True)
        verdict_file.write_text(
            json.dumps(_make_verdict(base=base_sha, tip=tip_sha, diff_sha256=diff_sha)),
            encoding="utf-8",
        )
        cap = capture_review_audit(
            ledger=self.ledger, node="rev-inlock", session="sess-inlock", repo=REPO_NAME,
            base_sha=base_sha, tip_sha=tip_sha, diff_sha256=diff_sha,
            repo_path=main_repo, requested_model="claude-sonnet-4-6", served_model="claude-sonnet-4-6",
            runner=self._local_only_runner,
        )
        self.assertTrue(cap.ok, cap.detail)

        real_verify_rev = verify_review_evidence
        rev_invalidated = [False]

        def invalidate_during_review(*args, **kwargs):
            res = real_verify_rev(*args, **kwargs)
            if not rev_invalidated[0]:
                rev_invalidated[0] = True
                self._git(main_repo, "update-ref", "refs/heads/feat/inlock", base_sha)
            return res

        with patch("workro.accept.verify_review_evidence", side_effect=invalidate_during_review):
            rev_acc = accept_worker_result(
                ledger=self.ledger, worker_path=linked_wt, repo=REPO_NAME, base_sha=base_sha,
                owned_files=[], node="rev-inlock", main_repo_path=main_repo, expected_worktree_path=linked_wt,
                readonly=True, verdict_file=str(verdict_file), expected_tip=tip_sha,
                runner=self._local_only_runner, now=200.0,
            )
        self.assertTrue(rev_invalidated[0])
        self.assertFalse(rev_acc.ok)
        self.assertEqual(rev_acc.reason, "shared_git_dir")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node") == "rev-inlock"], [])

        # Restore ref, accept review cleanly, then test write accept in-lock reachability recheck.
        self._git(main_repo, "update-ref", "refs/heads/feat/inlock", tip_sha)
        rev_ok = accept_worker_result(
            ledger=self.ledger, worker_path=linked_wt, repo=REPO_NAME, base_sha=base_sha,
            owned_files=[], node="rev-inlock", main_repo_path=main_repo, expected_worktree_path=linked_wt,
            readonly=True, verdict_file=str(verdict_file), expected_tip=tip_sha,
            runner=self._local_only_runner, now=201.0,
        )
        self.assertTrue(rev_ok.ok, rev_ok.detail)

        # 2. Write accept: invalidate ref during verify command execution before ledger lock!
        write_invalidated = [False]

        def runner_invalidating_on_verify(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            if cmd[:1] == [sys.executable]:
                if not write_invalidated[0]:
                    write_invalidated[0] = True
                    self._git(main_repo, "update-ref", "refs/heads/feat/inlock", base_sha)
                return CommandResult(0, "ok\n", "")
            return self._local_only_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        policy = {"repo": REPO_NAME, "verify_commands": [[sys.executable, "-c", "print('ok')"]]}
        write_acc = accept_worker_result(
            ledger=self.ledger, worker_path=linked_wt, repo=REPO_NAME, base_sha=base_sha,
            owned_files=["src/app.py"], node="impl-inlock", repo_policy=policy,
            review_nodes=["rev-inlock"], writer_actual={"family": "openai", "served_model": "gpt-5.4"},
            main_repo_path=main_repo, expected_worktree_path=linked_wt, expected_tip=tip_sha,
            runner=runner_invalidating_on_verify, now=202.0,
        )
        self.assertTrue(write_invalidated[0])
        self.assertFalse(write_acc.ok)
        self.assertEqual(write_acc.reason, "shared_git_dir")
        self.assertEqual([e for e in self.ledger.read_events() if e["type"] == "accept" and e.get("node") == "impl-inlock"], [])

    def test_t1_tip_parse_rejects_non_hex_dash_packed_refs_and_rev_parse_mismatch(self) -> None:
        """T1: HEAD non-40-hex / leading '-' / short prefix, non-hex packed-refs, empty head_sha, and rev-parse output mismatch are all rejected."""
        main_repo = self.tmp / "main_t1"
        self._git(self.tmp, "init", "-b", "main", str(main_repo))
        (main_repo / "src").mkdir()
        (main_repo / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self._git(main_repo, "add", ".")
        self._git(main_repo, "commit", "-m", "base")
        linked_wt = self.tmp / "wt_t1"
        self._git(main_repo, "worktree", "add", "-b", "feat/t1", str(linked_wt))
        (linked_wt / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self._git(linked_wt, "add", "src/app.py")
        self._git(linked_wt, "commit", "-m", "impl t1")
        tip_sha = self._git(linked_wt, "rev-parse", "HEAD")

        # Control: real linked worktree extracts exact 40-hex tip_sha cleanly.
        ok_sha, ok_err, ok_detail = extract_and_verify_worktree_tip(
            linked_wt, state_dir=self.state_dir, main_repo_path=main_repo,
            expected_worktree_path=linked_wt, runner=self._local_only_runner,
        )
        self.assertEqual((ok_sha, ok_err), (tip_sha, None), ok_detail)

        wt_admin = Path((linked_wt / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
        head_file = wt_admin / "HEAD"
        orig_head = head_file.read_text(encoding="utf-8")

        # 1. Guards accept.py:1524 (_HEX40_RE on HEAD text), accept.py:1731 (empty head_sha reject), and 1524+1703 combined!
        for label, bad_head in (
            ("short_hex_prefix", tip_sha[:7]),
            ("non_hex_text", "not-a-valid-40-hex-commit-sha"),
            ("leading_dash", "-n1"),
            ("double_dash_flag", "--all"),
            ("ref_name_without_prefix", "refs/heads/src/heads/feat/t1"),
            ("unborn_ref", "ref: refs/heads/unborn-t1-missing"),
        ):
            with self.subTest(head_case=label):
                head_file.write_text(bad_head + "\n", encoding="utf-8")
                wt_git, v_err, _ = resolve_worktree_git_source(
                    linked_wt, main_repo_path=main_repo, expected_worktree_path=linked_wt,
                )
                self.assertIsNone(v_err)
                assert wt_git is not None
                self.assertIsNone(wt_git.head_sha, f"HEAD={bad_head!r} must yield head_sha=None")
                seen_cmds: List[List[str]] = []

                def counting_runner(argv, cwd=None, env=None, timeout=None):
                    seen_cmds.append(list(argv))
                    return self._local_only_runner(argv, cwd=cwd, env=env, timeout=timeout)

                sha, err, _ = extract_and_verify_worktree_tip(
                    linked_wt, state_dir=self.state_dir, main_repo_path=main_repo,
                    expected_worktree_path=linked_wt, runner=counting_runner,
                )
                self.assertIsNone(sha)
                self.assertEqual(err, "invalid_worktree_tip")
                self.assertEqual(seen_cmds, [], "empty head_sha must reject before fetching clean repo")

        # 2. Guard accept.py:1552 (packed-refs entry must be 40-hex).
        packed_file = main_repo / ".git" / "packed-refs"
        head_file.write_text("ref: refs/heads/packed-bad-t1\n", encoding="utf-8")
        for label, bad_entry in (
            ("packed_short_hex", tip_sha[:7]),
            ("packed_non_hex", "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"),
            ("packed_leading_dash", "-badpackedref"),
        ):
            with self.subTest(packed_case=label):
                packed_file.write_text(f"# pack-refs with: peeled\n{bad_entry} refs/heads/packed-bad-t1\n", encoding="utf-8")
                wt_git, v_err, _ = resolve_worktree_git_source(
                    linked_wt, main_repo_path=main_repo, expected_worktree_path=linked_wt,
                )
                self.assertIsNone(v_err)
                assert wt_git is not None
                self.assertIsNone(wt_git.head_sha, f"packed-refs entry {bad_entry!r} must yield head_sha=None")
                sha, err, _ = extract_and_verify_worktree_tip(
                    linked_wt, state_dir=self.state_dir, main_repo_path=main_repo,
                    expected_worktree_path=linked_wt, runner=self._local_only_runner,
                )
                self.assertIsNone(sha)
                self.assertEqual(err, "invalid_worktree_tip")
        packed_file.unlink()
        head_file.write_text(orig_head, encoding="utf-8")

        # 3. Guard accept.py:1703 (_verify_tip_in_clean_repo rev-parse stdout must strictly equal expected tip_sha).
        snap_roots: List[str] = []
        clean_dir, clean_home, f_err, _ = workro_accept._ensure_and_fetch_clean_repo(
            main_repo, state_dir=self.state_dir, runner=self._local_only_runner,
            snapshot_roots=snap_roots, include_source_head=True,
        )
        self.assertIsNone(f_err)
        assert clean_dir is not None
        # Exact 40-hex passes.
        self.assertEqual(
            workro_accept._verify_tip_in_clean_repo(clean_dir, tip_sha, clean_home=clean_home, runner=self._local_only_runner)[0],
            None,
        )
        # Abbreviated hex prefix and symbolic ref both resolve to tip_sha in git rev-parse (rc=0) AND pass for-each-ref,
        # so ONLY accept.py:1703 (stdout != tip_sha) catches them!
        for bad_ref in (tip_sha[:7], "refs/heads/src/heads/feat/t1"):
            with self.subTest(verify_mismatch=bad_ref):
                r_err, _ = workro_accept._verify_tip_in_clean_repo(
                    clean_dir, bad_ref, clean_home=clean_home, runner=self._local_only_runner,
                )
                self.assertEqual(r_err, "unreachable_tip")

    def test_t2_source_repo_branch_deleted_accept_refuses_even_after_clean_repo_cached(self) -> None:
        """T2: deleting the source repo branch (both when source HEAD becomes unborn and when source HEAD stays on main) causes accept to refuse with unreachable-class rejection."""
        # Case A: source repo HEAD pointed at the branch that gets deleted -> source HEAD becomes unborn (include_source_head=False);
        # clean repo MUST delete stale refs/heads/src/HEAD so tip_sha does not remain reachable!
        main_a = self.tmp / "main_t2a"
        self._git(self.tmp, "init", "-b", "main", str(main_a))
        (main_a / "src").mkdir()
        (main_a / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self._git(main_a, "add", ".")
        self._git(main_a, "commit", "-m", "base")
        base_a = self._git(main_a, "rev-parse", "HEAD")

        wt_a = self.tmp / "wt_t2a"
        self._git(main_a, "worktree", "add", "-b", "feat/t2a", str(wt_a))
        (wt_a / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self._git(wt_a, "add", "src/app.py")
        self._git(wt_a, "commit", "-m", "t2a impl")
        tip_a = self._git(wt_a, "rev-parse", "HEAD")
        # Point source repo HEAD at feat/t2a so initial fetch populates BOTH refs/heads/src/heads/feat/t2a and refs/heads/src/HEAD.
        (main_a / ".git" / "HEAD").write_text("ref: refs/heads/feat/t2a\n", encoding="utf-8")

        ok_a = inspect_worktree(
            wt_a, base_a, ["src/app.py"], main_repo_path=main_a, expected_worktree_path=wt_a,
            expected_tip=tip_a, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertTrue(ok_a.ok, ok_a.detail)

        # Delete feat/t2a branch ref from main_a -> main_a HEAD is now unresolvable (unborn) and tip_a has no refs!
        (main_a / ".git" / "refs" / "heads" / "feat" / "t2a").unlink()
        self.assertFalse(workro_accept._source_head_is_resolvable(main_a))

        ins_a = inspect_worktree(
            wt_a, base_a, ["src/app.py"], main_repo_path=main_a, expected_worktree_path=wt_a,
            expected_tip=tip_a, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertFalse(ins_a.ok, "inspect_worktree must refuse after source branch deletion even when clean repo previously cached refs/heads/src/HEAD")
        self.assertEqual(ins_a.reason, "shared_git_dir")

        acc_a = accept_worker_result(
            ledger=self.ledger, worker_path=wt_a, repo=REPO_NAME, base_sha=base_a,
            owned_files=["src/app.py"], node="impl-t2a", main_repo_path=main_a,
            expected_worktree_path=wt_a, expected_tip=tip_a, runner=self._local_only_runner, now=300.0,
        )
        self.assertFalse(acc_a.ok, "accept must refuse after source branch deletion even when clean repo previously cached refs/heads/src/HEAD")
        self.assertEqual(acc_a.reason, "shared_git_dir")

        # Case B: source repo HEAD stays on main (base_b); worker branch feat/t2b is deleted -> fetch --prune removes refs/heads/src/heads/feat/t2b!
        main_b = self.tmp / "main_t2b"
        self._git(self.tmp, "init", "-b", "main", str(main_b))
        (main_b / "src").mkdir()
        (main_b / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self._git(main_b, "add", ".")
        self._git(main_b, "commit", "-m", "base")
        base_b = self._git(main_b, "rev-parse", "HEAD")

        wt_b = self.tmp / "wt_t2b"
        self._git(main_b, "worktree", "add", "-b", "feat/t2b", str(wt_b))
        (wt_b / "src" / "app.py").write_text("def answer():\n    return 99\n", encoding="utf-8")
        self._git(wt_b, "add", "src/app.py")
        self._git(wt_b, "commit", "-m", "t2b impl")
        tip_b = self._git(wt_b, "rev-parse", "HEAD")

        ok_b = inspect_worktree(
            wt_b, base_b, ["src/app.py"], main_repo_path=main_b, expected_worktree_path=wt_b,
            expected_tip=tip_b, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertTrue(ok_b.ok, ok_b.detail)

        # Delete feat/t2b from main_b while main_b HEAD stays on main.
        self._git(main_b, "update-ref", "-d", "refs/heads/feat/t2b")
        ins_b = inspect_worktree(
            wt_b, base_b, ["src/app.py"], main_repo_path=main_b, expected_worktree_path=wt_b,
            expected_tip=tip_b, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertFalse(ins_b.ok, "inspect_worktree must refuse after worker branch deletion (requires fetch --prune)")
        self.assertEqual(ins_b.reason, "shared_git_dir")
        acc_b = accept_worker_result(
            ledger=self.ledger, worker_path=wt_b, repo=REPO_NAME, base_sha=base_b,
            owned_files=["src/app.py"], node="impl-t2b", main_repo_path=main_b,
            expected_worktree_path=wt_b, expected_tip=tip_b, runner=self._local_only_runner, now=301.0,
        )
        self.assertFalse(acc_b.ok, "accept must refuse after worker branch deletion (requires fetch --prune)")
        self.assertEqual(acc_b.reason, "shared_git_dir")

    def test_t3_commit_from_other_source_repo_rejected_guards_clean_repo_key_and_prune(self) -> None:
        """T3: a commit from a different source repo sharing state_dir cannot satisfy this repo's reachability (guards clean-repo key accept.py:1663 and fetch --prune accept.py:1687)."""
        repo_a = self.tmp / "repo_a_t3"
        self._git(self.tmp, "init", "-b", "main", str(repo_a))
        (repo_a / "src").mkdir()
        (repo_a / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
        self._git(repo_a, "add", ".")
        self._git(repo_a, "commit", "-m", "shared base")
        base_sha = self._git(repo_a, "rev-parse", "HEAD")

        # Separate repo_b shares base_sha history but has its own unique commit tip_b on feat/b.
        repo_b = self.tmp / "repo_b_t3"
        self._git(self.tmp, "clone", "--no-local", str(repo_a), str(repo_b))
        wt_b = self.tmp / "wt_b_t3"
        self._git(repo_b, "worktree", "add", "-b", "feat/b", str(wt_b))
        (wt_b / "src" / "app.py").write_text("def answer():\n    return 777\n", encoding="utf-8")
        self._git(wt_b, "add", "src/app.py")
        self._git(wt_b, "commit", "-m", "repo_b only commit")
        tip_b = self._git(wt_b, "rev-parse", "HEAD")

        wt_a = self.tmp / "wt_a_t3"
        self._git(repo_a, "worktree", "add", "-b", "feat/a", str(wt_a))
        (wt_a / "src" / "app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
        self._git(wt_a, "add", "src/app.py")
        self._git(wt_a, "commit", "-m", "repo_a commit")
        tip_a = self._git(wt_a, "rev-parse", "HEAD")

        # 1. Warm repo_b into shared state_dir, then verify repo_a refuses tip_b (guards fetch --prune + cross-repo isolation).
        ok_b = inspect_worktree(
            wt_b, base_sha, ["src/app.py"], main_repo_path=repo_b, expected_worktree_path=wt_b,
            expected_tip=tip_b, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertTrue(ok_b.ok, ok_b.detail)

        bad_cross = accept_worker_result(
            ledger=self.ledger, worker_path=wt_a, repo=REPO_NAME, base_sha=base_sha,
            owned_files=["src/app.py"], node="impl-t3-cross", main_repo_path=repo_a,
            expected_worktree_path=wt_a, expected_tip=tip_b, runner=self._local_only_runner, now=310.0,
        )
        self.assertFalse(bad_cross.ok, "commit from repo_b must never satisfy reachability in repo_a")
        self.assertEqual(bad_cross.reason, "shared_git_dir")

        # 2. Guard clean-repo key (accept.py:1663 not constant): fetching repo_b into the same state_dir
        # must NOT collide with or overwrite repo_a's clean bare repo!
        roots: List[str] = []
        clean_a, home_a, err_a, _ = workro_accept._ensure_and_fetch_clean_repo(
            repo_a, state_dir=self.state_dir, runner=self._local_only_runner, snapshot_roots=roots,
        )
        clean_b, home_b, err_b, _ = workro_accept._ensure_and_fetch_clean_repo(
            repo_b, state_dir=self.state_dir, runner=self._local_only_runner, snapshot_roots=roots,
        )
        self.assertIsNone(err_a)
        self.assertIsNone(err_b)
        assert clean_a is not None and clean_b is not None
        self.assertNotEqual(clean_a, clean_b, "distinct source repos must map to distinct clean-repo dirs")
        # After repo_b was fetched second, clean_a must still contain tip_a and MUST NOT contain tip_b.
        self.assertIsNone(
            workro_accept._verify_tip_in_clean_repo(clean_a, tip_a, clean_home=home_a, runner=self._local_only_runner)[0]
        )
        self.assertEqual(
            workro_accept._verify_tip_in_clean_repo(clean_a, tip_b, clean_home=home_a, runner=self._local_only_runner)[0],
            "unreachable_tip",
        )
        # And clean_b must contain tip_b and MUST NOT contain tip_a.
        self.assertIsNone(
            workro_accept._verify_tip_in_clean_repo(clean_b, tip_b, clean_home=home_b, runner=self._local_only_runner)[0]
        )
        self.assertEqual(
            workro_accept._verify_tip_in_clean_repo(clean_b, tip_a, clean_home=home_b, runner=self._local_only_runner)[0],
            "unreachable_tip",
        )

        # 3. Guard fetch --prune (accept.py:1687) directly inside T3: if a ref from repo_b was fetched into repo_a
        # and cached in clean_a, then deleted from repo_a, re-fetching repo_a must prune it so tip_b is refused again.
        self._git(repo_a, "fetch", str(repo_b), "refs/heads/feat/b:refs/heads/temp-from-b")
        ok_temp = inspect_worktree(
            wt_a, base_sha, ["src/app.py"], main_repo_path=repo_a, expected_worktree_path=wt_a,
            expected_tip=tip_b, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertTrue(ok_temp.ok, ok_temp.detail)
        self._git(repo_a, "update-ref", "-d", "refs/heads/temp-from-b")
        pruned_res = inspect_worktree(
            wt_a, base_sha, ["src/app.py"], main_repo_path=repo_a, expected_worktree_path=wt_a,
            expected_tip=tip_b, state_dir=self.state_dir, runner=self._local_only_runner,
        )
        self.assertFalse(pruned_res.ok, "deleted imported ref must be pruned from clean_a (requires fetch --prune)")
        self.assertEqual(pruned_res.reason, "shared_git_dir")


if __name__ == "__main__":
    unittest.main()
