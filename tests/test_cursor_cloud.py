"""Tests for cursor_cloud placement adapter (workro.cursor_cloud + dispatch/cli wiring)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import accept, cursor_cloud, dispatch as workro_dispatch, exec_local, remote_dispatch
from workro.ledger import Ledger, validate_event
from workro.policy import policy_digest

_SHA_A = "1111111111111111111111111111111111111111"
_SHA_B = "2222222222222222222222222222222222222222"
_SHA64 = "a" * 64
_SYNTH_SECRET = "sk" + "-synthsecret1234567890"
_SYNTH_GH = "gh" + "p_synth1234567890abcdef"


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


def _parse_call_log(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    calls: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line == "CALL":
            cur = {"argv": [], "stdin_bytes": None}
            calls.append(cur)
        elif cur is not None and line.startswith("ARG="):
            cur["argv"].append(line[4:])
        elif cur is not None and line.startswith("STDIN_BYTES="):
            cur["stdin_bytes"] = int(line.split("=", 1)[1])
    return calls


class CursorCloudAdapterTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(str(self.root)))
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self.state = os.path.realpath(self.state)
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._home_patch = patch.dict(os.environ, {"HOME": str(self.fake_home)})
        self._home_patch.start()
        self.addCleanup(self._stop_home_patch)
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        # Seed a real offline local bare remote containing base_sha (no network needed).
        self.bare_remote = self.root / "bare_remote.git"
        self.git(self.root, "init", "--bare", "-q", str(self.bare_remote))
        self.git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        self.fake_log = self.root / "cursor_calls.log"
        self.fake_env_log = self.root / "cursor_env.log"
        self.fake_ctrl = self.root / "cursor_ctrl.sh"
        self.fake_script = self._write_fake_script("fake_cursor_dispatch.sh")
        self._configure_cursor_env()

    def _stop_home_patch(self) -> None:
        patcher = getattr(self, "_home_patch", None)
        if patcher is None:
            return
        self._home_patch = None
        patcher.stop()

    def tearDown(self) -> None:
        self._stop_home_patch()
        super().tearDown()

    def _set_fake_ctrl(self, **values: str) -> None:
        if not values:
            self.fake_ctrl.unlink(missing_ok=True)
            return
        lines = [f"{k}={shlex.quote(str(v))}" for k, v in values.items()]
        self.fake_ctrl.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _write_fake_script(self, name: str, body: Optional[str] = None) -> Path:
        script = self.root / name
        if body is None:
            env_log_q = shlex.quote(str(self.fake_env_log))
            ctrl_q = shlex.quote(str(self.fake_ctrl))
            log_q = shlex.quote(str(self.fake_log))
            body = (
                "#!/bin/sh\n"
                "set -eu\n"
                f"env | sort > {env_log_q}\n"
                f"FAKE_LOG={log_q}\n"
                'FAKE_EXIT=""\n'
                'FAKE_STDERR=""\n'
                'FAKE_STDOUT=""\n'
                'FAKE_AGENT=""\n'
                'FAKE_BRANCH=""\n'
                'FAKE_URL=""\n'
                f"if [ -f {ctrl_q} ]; then . {ctrl_q}; fi\n"
                'TASK=""\n'
                'if [ -n "${FAKE_LOG:-}" ]; then\n'
                '  printf "CALL\\n" >> "$FAKE_LOG"\n'
                '  for a in "$@"; do\n'
                '    printf "ARG=%s\\n" "$a" >> "$FAKE_LOG"\n'
                '  done\n'
                '  SB=$(wc -c | tr -d " ")\n'
                '  printf "STDIN_BYTES=%s\\n" "$SB" >> "$FAKE_LOG"\n'
                'fi\n'
                'while [ "$#" -gt 0 ]; do\n'
                '  if [ "$1" = "--task" ] && [ "$#" -ge 2 ]; then\n'
                '    TASK="$2"; shift 2\n'
                '  else\n'
                '    shift\n'
                '  fi\n'
                'done\n'
                'if [ -n "${FAKE_STDERR:-}" ]; then\n'
                '  printf "%s\\n" "$FAKE_STDERR" >&2\n'
                'fi\n'
                'if [ -n "${FAKE_STDOUT:-}" ]; then\n'
                '  printf "%s\\n" "$FAKE_STDOUT"\n'
                'fi\n'
                'if [ -n "${FAKE_EXIT:-}" ] && [ "${FAKE_EXIT}" != "0" ]; then\n'
                '  exit "$FAKE_EXIT"\n'
                'fi\n'
                'if [ -n "${FAKE_STDOUT:-}" ]; then\n'
                '  exit 0\n'
                'fi\n'
                'AGENT="${FAKE_AGENT:-bc_synth_001}"\n'
                'BRANCH="${FAKE_BRANCH:-workro/$TASK}"\n'
                'URL="${FAKE_URL:-https://cursor.example/agents/$AGENT}"\n'
                'printf "dispatching cloud agent\\nagent=%s branch=%s url=%s\\n" "$AGENT" "$BRANCH" "$URL"\n'
            )
        script.write_text(body, encoding="utf-8")
        script.chmod(0o700)
        return script

    def _configure_cursor_env(
        self,
        *,
        model: str = "composer-2.5",
        dispatch_script: Optional[str] = None,
        base: Optional[str] = "main",
        wait_timeout_s: Any = 120,
        poll_s: Any = 5,
        push_url: Optional[str] = None,
        push_credential: Any = None,
        include_repos: bool = True,
        include_cursor_block: bool = True,
    ) -> None:
        model_family = "xai" if model == "grok-4.7" else "cursor"
        routing = {
            "ratings": [
                {
                    "id": "impl-cursor", "source": "owner line", "task_type": "implement",
                    "agent": "cursor", "family": model_family, "group": "cursor",
                    "model": model, "effort": "high", "priority": 0,
                },
                {
                    "id": "rev-claude", "source": "owner line", "task_type": "review",
                    "agent": "claude", "family": "anthropic", "group": "anthropic",
                    "model": "claude-sonnet-4-6", "effort": "high", "priority": 0,
                },
            ],
            "groups": {"cursor": ["cursor"], "anthropic": ["anthropic"]},
            "group_members": {"cursor": ["acct-c1"], "anthropic": ["acct-d1"]},
        }
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "cursor-cloud", "agent": "cursor", "account_lane": "cursor",
                    "placement": "cursor_cloud", "priority": 0, "key": "direct", "status": "live",
                    "entry": "scripts/cloud/cursor-dispatch.sh",
                    "submit_point": "cursor_cloud_dispatch_invoked",
                    "reject_codes": [8, 64, 65, 66],
                    "probe": "fixture probe", "source": "plan §7",
                },
                {
                    "id": "local_audit", "agent": "claude", "account_lane": "claude",
                    "placement": "local", "priority": 1, "key": "direct", "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "orca_worker_start_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)} if include_repos else {},
            "repo_push_urls": {self.REPO: push_url or self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"} if include_repos else {},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        if push_credential is not None:
            local_exec["push_credential"] = push_credential
        if include_cursor_block:
            key, repo_policy, cloud_lane = (self.root / name for name in ("cursor-fixture.key", "cursor-policy.json", "cursor-lanes.md"))
            key.write_bytes(b"dummy012")
            key.chmod(0o600)
            repo_policy.write_text("{}\n", encoding="utf-8")
            cloud_lane.write_text("fixture\n", encoding="utf-8")
            cc: Dict[str, Any] = {"key_file": str(key), "repo_policy": str(repo_policy), "cloud_lane_file": str(cloud_lane)}
            scr = str(self.fake_script) if dispatch_script is None else dispatch_script
            if scr != "__OMIT__":
                cc["dispatch_script"] = scr
            if base is not None:
                cc["base"] = base
            if wait_timeout_s is not None:
                cc["wait_timeout_s"] = wait_timeout_s
            if poll_s is not None:
                cc["poll_s"] = poll_s
            local_exec["cursor_cloud"] = cc
        self.write_operator_configs(routing=routing, lanes=lanes, local_exec=local_exec)
        if model == "grok-4.7":
            rm_path = self.config_dir / "readings-map.json"
            rm_doc = json.loads(rm_path.read_text(encoding="utf-8"))
            rm_doc["lanes"]["cursor"]["model_families"] = {"grok-4.7": "xai"}
            rm_path.write_text(json.dumps(rm_doc), encoding="utf-8")
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )

    def _cursor_snapshot(self) -> Dict[str, Any]:
        snap = self.fresh_snapshot()
        snap["accounts"].append({
            "lane": "cursor", "account": "acct-c1", "family": "cursor", "group": "cursor",
            "paid": False, "state": "enough", "windows": {"cursor_models": 90},
            "cooldown_until": None, "reset_at": None,
        })
        return snap

    def _prepare_cursor_routed_node(self, item_ref: str = "impl-1", owned_files: Optional[List[str]] = None) -> None:
        self.intake_plan_claim(
            item_ref=f"{item_ref}-handover",
            draft_split=[{
                "id": item_ref,
                "type": "implement",
                "owned_files": owned_files or ["src/app.py"],
                "size": {"estimate_lines": 50, "reuses": ["src/app.py patterns"]},
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            }],
        )
        with patch("workro.cli.readings.snapshot", return_value=self._cursor_snapshot()):
            code, rows, _ = self.invoke("route", item_ref)
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["decision"]["placement"], "cursor_cloud")
        self.assertEqual(rows[0]["decision"]["lane_id"], "cursor-cloud")

    def _make_record(self, **overrides: Any) -> exec_local.DispatchRecord:
        base = dict(
            node_id="impl-1", task_id="impl-1", attempt_id=1, lane="cursor-cloud",
            agent="cursor", model="composer-2.5", effort="high", account_handle="acct-c1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: implement feature", node_type="implement", family="cursor",
            fence=1, branch="workro/impl-1",
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def _fake_clock(self, start: float = 100.0):
        state = {"now": start, "sleeps": []}

        def monotonic() -> float:
            return state["now"]

        def sleep(dt: float) -> None:
            state["sleeps"].append(dt)
            state["now"] += dt

        return state, monotonic, sleep

    def _make_clone_and_push(
        self,
        branch: str,
        *,
        files: Optional[Dict[str, str]] = None,
        symlinks: Optional[Dict[str, str]] = None,
        typechange_symlink: Optional[Tuple[str, str]] = None,
        gitlinks: Optional[Dict[str, str]] = None,
        index_blobs: Optional[Dict[str, str]] = None,
        empty: bool = False,
        rename: Optional[Tuple[str, str]] = None,
        orphan: bool = False,
        parent_ref: Optional[str] = None,
        tag: str = "work",
    ) -> str:
        """Create a commit in a temporary clone of self.bare_remote and push it to refs/heads/<branch>."""
        clone = self.root / f"clone_{tag}_{len(list(self.root.glob('clone_*')))}"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(clone))
        if orphan:
            self.git(clone, "checkout", "--orphan", f"tmp-{tag}")
            self.git(clone, "rm", "-rfq", ".")
        elif parent_ref is not None:
            self.git(clone, "checkout", "-q", "-b", f"tmp-{tag}", parent_ref)
        else:
            self.git(clone, "checkout", "-q", "-b", f"tmp-{tag}", "main")
        if rename is not None:
            src_rel, dst_rel = rename
            dst_p = clone / dst_rel
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            self.git(clone, "mv", src_rel, dst_rel)
        for rel, content in (files or {}).items():
            target = clone / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self.git(clone, "add", rel)
        for rel, link_target in (symlinks or {}).items():
            target = clone / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(link_target, target)
            self.git(clone, "add", rel)
        if typechange_symlink is not None:
            rel, link_target = typechange_symlink
            target = clone / rel
            target.unlink()
            os.symlink(link_target, target)
            self.git(clone, "add", rel)
        for rel, target_sha in (gitlinks or {}).items():
            self.git(clone, "update-index", "--add", "--cacheinfo", f"160000,{target_sha},{rel}")
        for rel, content in (index_blobs or {}).items():
            proc = subprocess.run(
                ["git", "-C", str(clone), "hash-object", "-w", "--stdin"],
                input=content.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )
            blob_sha = proc.stdout.decode("utf-8").strip()
            self.git(clone, "update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{rel}")
        commit_msg = (
            f"commit {tag}\n\nCursor-Task: {branch[len('workro/'):]} done"
            if branch.startswith("workro/")
            else f"commit {tag}"
        )
        commit_args = ["commit", "-qm", commit_msg]
        if empty:
            commit_args.insert(1, "--allow-empty")
        self.git(clone, *commit_args)
        sha = self.git(clone, "rev-parse", "HEAD").strip()
        self.git(clone, "push", "-q", "-f", str(self.bare_remote), f"HEAD:refs/heads/{branch}")
        return sha

    def _fake_verify_git_runner(
        self,
        ls_remote_fn,
        *,
        commit_sha: str,
        changed_paths: Sequence[str] = ("src/app.py",),
        raw_diff_rows: Optional[Sequence[Tuple[str, str, str, str]]] = None,
        is_ancestor: bool = True,
        recorded: Optional[List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]]] = None,
    ):
        fetched_branch = {"name": ""}

        def _runner(cmd, cwd=None, env=None, timeout=None):
            if recorded is not None:
                recorded.append((list(cmd), cwd, dict(env) if env else None))
            if "ls-remote" in cmd:
                return ls_remote_fn(cmd, cwd=cwd, env=env, timeout=timeout)
            if "init" in cmd:
                return exec_local.CommandResult(0, "", "")
            if "fetch" in cmd:
                spec = cmd[-1] if cmd else ""
                if isinstance(spec, str) and spec.startswith("+refs/heads/") and ":" in spec:
                    fetched_branch["name"] = spec[len("+refs/heads/"):].split(":", 1)[0]
                return exec_local.CommandResult(0, "", "")
            if "rev-parse" in cmd:
                return exec_local.CommandResult(0, f"{commit_sha}\n", "")
            if "cat-file" in cmd:
                br_name = fetched_branch["name"]
                msg = (
                    f"commit work\n\nCursor-Task: {br_name[len('workro/'):]} done\n"
                    if br_name.startswith("workro/")
                    else "commit work\n"
                )
                return exec_local.CommandResult(0, f"tree {'0' * 40}\nparent {'0' * 40}\n\n{msg}", "")
            if "merge-base" in cmd:
                return exec_local.CommandResult(0 if is_ancestor else 1, "", "")
            if "diff" in cmd:
                if "--raw" in cmd:
                    rows = raw_diff_rows if raw_diff_rows is not None else [
                        ("100644", "100644", "M", p) for p in changed_paths
                    ]
                    out = "".join(f":{om} {nm} {'a' * 40} {'b' * 40} {st}\x00{p}\x00" for om, nm, st, p in rows)
                else:
                    out = "".join(f"{p}\x00" for p in changed_paths)
                return exec_local.CommandResult(0, out, "")
            return exec_local.CommandResult(1, "", f"unexpected git cmd: {cmd}")

        return _runner

    def test_success_path_dispatch_and_collect_via_cli(self) -> None:
        for model in ("composer-2.5", "grok-4.7"):
            with self.subTest(model=model):
                self.tearDown()
                self.setUp()
                self._configure_cursor_env(model=model, base="main", wait_timeout_s=60, poll_s=5)
                self._prepare_cursor_routed_node()
                self._set_fake_ctrl(FAKE_AGENT="bc_agent-42")
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual(code, 0, rows)
                row = rows[0]
                self.assertTrue(row["dispatched"])
                self.assertEqual(row["status"], "submitted")
                self.assertEqual(row["dispatch_id"], "bc_agent-42")
                self.assertEqual(row["branch"], "workro/impl-1")
                # Absolute spec_file path must never leak into persisted result, ledger, or export.
                self.assertIsNone(row["spec_file"])

                calls = _parse_call_log(self.fake_log)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["stdin_bytes"], 0)
                argv = calls[0]["argv"]
                prompt_path = Path(argv[argv.index("--prompt-file") + 1])
                self.assertNotIn(str(prompt_path), json.dumps(row))
                self.assertEqual(
                    argv,
                    [
                        "--repo", self.REPO,
                        "--task", "impl-1",
                        "--prompt-file", str(prompt_path),
                        "--model", model,
                        "--base", self.base_sha,
                        "--purpose", "implement:impl-1",
                    ],
                )
                self.assertEqual(stat.S_IMODE(prompt_path.stat().st_mode), 0o600)
                prompt_lines = prompt_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(prompt_lines[0], cursor_cloud.DEFAULT_SAMPLE_LINE)

                # Duplicate dispatch blocked without re-running script.
                before_bytes = self.ledger_bytes()
                code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                self.assertEqual((code2, rows2[0]["reason"]), (1, "prior_attempt_pending_submit"))
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(_parse_call_log(self.fake_log)), 1)

                # Collect via CLI with fake git runner (zero real sleep).
                clock_state, mono, slp = self._fake_clock(1000.0)
                git_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []
                fake_git = self._fake_verify_git_runner(
                    lambda cmd, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n", ""),
                    commit_sha=_SHA_A,
                    changed_paths=("src/app.py",),
                    recorded=git_calls,
                )

                with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
                    "workro.cursor_cloud.time.monotonic", side_effect=mono
                ):
                    ccode, crows, _ = self.invoke("collect", "impl-1", runner=fake_git)
                self.assertEqual(ccode, 0, crows)
                crow = crows[0]
                self.assertTrue(crow["collected"])
                self.assertEqual(crow["status"], "completed")
                self.assertEqual(crow["outcome"], "pushed")
                self.assertEqual(crow["terminal"], "bc_agent-42")
                self.assertEqual(crow["branch"], "workro/impl-1")
                self.assertEqual(crow["commit"], _SHA_A)
                ls_calls = [c for c in git_calls if "ls-remote" in c[0]]
                self.assertEqual(len(ls_calls), 2)
                self.assertEqual(clock_state["sleeps"], [5.0])
                proc_cwd = os.path.realpath(os.getcwd())
                for gcmd, gcwd, genv in git_calls:
                    real_cwd = os.path.realpath(gcwd or "")
                    self.assertNotEqual(real_cwd, str(self.repo_dir))
                    self.assertNotEqual(real_cwd, proc_cwd)
                    assert genv is not None
                    self.assertEqual(genv.get("GIT_CONFIG_NOSYSTEM"), "1")
                    self.assertEqual(genv.get("GIT_CONFIG_GLOBAL"), os.devnull)
                    self.assertEqual(genv.get("GIT_CEILING_DIRECTORIES"), os.path.dirname(real_cwd))
                    self.assertNotIn("GIT_DIR", genv)
                for gcmd, _, _ in ls_calls:
                    self.assertEqual(
                        gcmd,
                        ["git", "-c", "protocol.ext.allow=never", "ls-remote", "--", self.bare_remote.as_uri(), "refs/heads/workro/impl-1"],
                    )
                # No dispatch script re-invocation during collect (no API calls).
                self.assertEqual(len(_parse_call_log(self.fake_log)), 1)

                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                submits = [ev for ev in events if ev["type"] == "submit"]
                receipts = [ev for ev in events if ev["type"] == "receipt"]
                self.assertEqual(len(submits), 1)
                self.assertEqual(len(receipts), 1)
                self.assertEqual(submits[0]["reason"], "pre_head:absent")
                self.assertEqual((submits[0]["placement"], submits[0]["sample_ref"], submits[0]["branch"]), ("cursor_cloud", "bc_agent-42", "workro/impl-1"))
                self.assertEqual((receipts[0]["status"], receipts[0]["branch"], receipts[0]["commit"], receipts[0]["sample_ref"]), ("completed", "workro/impl-1", _SHA_A, "bc_agent-42"))
                self.assertEqual(receipts[0]["usage"]["source"], "unavailable")
                self.assertIsInstance(receipts[0]["usage"]["duration_s"], (int, float))
                self.assertTrue(workro_dispatch.remote_writer_ok(receipts[0], False))
                raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("https://cursor.example", raw_ledger)
                self.assertNotIn(str(self.fake_script), raw_ledger)
                self.assertNotIn(str(prompt_path), raw_ledger)
                self.assertNotIn(".spec.txt", raw_ledger)

                # Export also never contains spec_file path.
                exp_out = self.root / "export.jsonl"
                ec, _, _ = self.invoke("export", "--output", str(exp_out))
                self.assertEqual(ec, 0)
                exp_text = exp_out.read_text(encoding="utf-8")
                self.assertNotIn(str(prompt_path), exp_text)
                self.assertNotIn(".spec.txt", exp_text)

                # Second collect after completion refuses as already_collected.
                before_c2 = self.ledger_bytes()
                c2, r2, _ = self.invoke("collect", "impl-1", runner=fake_git)
                self.assertEqual((c2, r2[0]["reason"]), (1, "already_collected"))
                self.assertEqual(self.ledger_bytes(), before_c2)

    def test_exit_code_mappings_exit_9_unknown_and_exit_8_retry_cap(self) -> None:
        # Exit 9 (network) is NOT retryable -> unknown_submitted (may have created cloud agent).
        non_retryable = (
            (2, "cursor_cloud_env", "missing jq"),
            (3, "cursor_cloud_quota", "quota exhausted"),
            (4, "cursor_cloud_auth", "invalid credential"),
            (5, "cursor_cloud_http", "http 500"),
            (6, "cursor_cloud_not_json", "response not json"),
            (7, "cursor_cloud_missing_id", "missing agent id"),
            (9, "cursor_cloud_network", "connection reset"),
            (42, "cursor_cloud_nonzero_after_submit", "unexpected rc"),
        )
        for rc, prefix, err_line in non_retryable:
            with self.subTest(kind="non_retryable", rc=rc, has_stderr=bool(err_line)):
                self.tearDown()
                self.setUp()
                self._prepare_cursor_routed_node()
                self._set_fake_ctrl(FAKE_EXIT=str(rc), FAKE_STDERR=err_line)
                code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                expected = prefix if (rc == 9 or not err_line) else f"{prefix}: {err_line}"
                self.assertEqual(code, 1, rows)
                self.assertFalse(rows[0]["dispatched"])
                self.assertFalse(rows[0]["retryable"])
                self.assertEqual(rows[0]["status"], "unknown_submitted")
                self.assertEqual(rows[0]["exit_code"], rc)
                self.assertEqual(rows[0]["reason"], expected)
                self.assertIsNone(rows[0]["spec_file"])
                events = Ledger(self.state).read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                unks = [ev for ev in events if ev["type"] == "unknown_submitted"]
                self.assertEqual(len(unks), 1)
                self.assertEqual((unks[0]["exit_code"], unks[0]["reason"]), (rc, expected))
                # Subsequent dispatch after exit 9 (or any unknown_submitted) is blocked permanently.
                if rc == 9:
                    self._set_fake_ctrl(FAKE_AGENT="bc_after_9")
                    c2, r2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
                    self.assertEqual((c2, r2[0]["dispatched"], r2[0]["dispatch_outcome"], r2[0]["reason"]), (1, False, "refused", "unknown_submitted"))
                    self.assertEqual(len(_parse_call_log(self.fake_log)), 1)

        # Exit 8 stays retryable, releases claim/spec, and retries with an attempt-suffixed branch name.
        self.tearDown()
        self.setUp()
        self._prepare_cursor_routed_node()
        self._set_fake_ctrl(FAKE_EXIT="8", FAKE_STDERR="rate limit 429")
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 1, rows)
        self.assertFalse(rows[0]["dispatched"])
        self.assertTrue(rows[0]["retryable"])
        self.assertEqual(rows[0]["status"], "backpressure")
        self.assertEqual(rows[0]["exit_code"], 8)
        self.assertEqual(rows[0]["reason"], "cursor_cloud_rate_limit: rate limit 429")
        self.assertIsNone(rows[0]["spec_file"])
        events = Ledger(self.state).read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertFalse(any(ev["type"] == "unknown_submitted" for ev in events))
        self.assertFalse(any(ev["type"] == "submit" for ev in events))
        recs = [ev for ev in events if ev["type"] == "receipt"]
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["state"], recs[0]["status"], recs[0]["exit_code"]), ("before_submit_point", "backpressure", 8))
        _, status_rows, _ = self.invoke("status")
        self.assertEqual(status_rows[0]["nodes"]["impl-1"]["state"], "claimed")

        # Retry after exit 8 uses attempt-suffixed task/branch workro/impl-1-attempt-2 and succeeds.
        self._set_fake_ctrl(FAKE_AGENT="bc_retry_8")
        code2, rows2, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code2, 0, rows2)
        self.assertTrue(rows2[0]["dispatched"])
        self.assertEqual(rows2[0]["status"], "submitted")
        self.assertEqual(rows2[0]["dispatch_id"], "bc_retry_8")
        self.assertEqual(rows2[0]["branch"], "workro/impl-1-attempt-2")
        calls = _parse_call_log(self.fake_log)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["argv"][calls[0]["argv"].index("--task") + 1], "impl-1")
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--task") + 1], "impl-1-attempt-2")

        # Retries per node are capped at MAX_RETRIES_PER_NODE (each retry increments branch suffix).
        self.tearDown()
        self.setUp()
        self._prepare_cursor_routed_node()
        self._set_fake_ctrl(FAKE_EXIT="8", FAKE_STDERR="rate limit 429")
        for idx in range(cursor_cloud.MAX_RETRIES_PER_NODE):
            rc_c, r_c, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
            self.assertEqual((rc_c, r_c[0]["status"]), (1, "backpressure"))
            self.assertEqual(r_c[0]["retryable"], idx + 1 < cursor_cloud.MAX_RETRIES_PER_NODE)
        self._set_fake_ctrl(FAKE_AGENT="bc_over_cap")
        c_cap, r_cap, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((c_cap, r_cap[0]["status"], r_cap[0]["retryable"], r_cap[0]["reason"]), (1, "rejected", False, "cursor_cloud_retry_cap"))
        cap_calls = _parse_call_log(self.fake_log)
        self.assertEqual(len(cap_calls), cursor_cloud.MAX_RETRIES_PER_NODE)
        self.assertEqual(
            [c["argv"][c["argv"].index("--task") + 1] for c in cap_calls],
            ["impl-1", "impl-1-attempt-2", "impl-1-attempt-3"],
        )

        # Negative test: an unsettled in-flight write-ahead claim (simulating crash mid-script) still blocks retries.
        self.tearDown()
        self.setUp()
        ledger_c = Ledger(self.state)
        claim_path = Path(self.state) / "cursor_claims" / "impl-1" / "impl-1" / "in-flight.json"
        claim_path.parent.mkdir(parents=True, exist_ok=True)
        claim_path.write_text('{"state":"write_ahead"}', encoding="utf-8")
        for att in (1, 2):
            blocked = cursor_cloud.execute_cursor_cloud(
                self._make_record(attempt_id=att), placement="cursor_cloud", ledger=ledger_c,
                handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0,
            )
            self.assertEqual((blocked.status, blocked.retryable, blocked.slot_kept, blocked.reason), ("rejected", False, True, "prior_attempt_pending_claim"))
        self.assertEqual(_parse_call_log(self.fake_log), [])

        # Negative test: contradictory exit 8 WITH an emitted agent id is unknown_submitted (never retryable).
        self.tearDown()
        self.setUp()
        self._prepare_cursor_routed_node()
        self._set_fake_ctrl(FAKE_EXIT="8", FAKE_STDOUT="agent=bc_ambig branch=workro/impl-1 url=https://cursor.example/a")
        c_amb, r_amb, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((c_amb, r_amb[0]["status"], r_amb[0]["retryable"]), (1, "unknown_submitted", False))

        # Negative sample: exit 66 stderr containing a home path and secret token is scrubbed before ledger write.
        self.tearDown()
        self.setUp()
        self._prepare_cursor_routed_node()
        leaked_path = "/" + "Users/alice/.config/workro/policy.json"
        noisy_err = f"egress denied for {leaked_path} token={_SYNTH_SECRET}"
        self._set_fake_ctrl(FAKE_EXIT="66", FAKE_STDERR=noisy_err)
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code, rows[0]["exit_code"]), (1, 66))
        self.assertTrue(rows[0]["reason"].startswith("cursor_cloud_egress_gate: "), rows[0]["reason"])
        raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        for sensitive in (leaked_path, "alice", _SYNTH_SECRET):
            self.assertNotIn(sensitive, rows[0]["reason"])
            self.assertNotIn(sensitive, raw_ledger)

    def test_sample_line_added_or_preserved_within_first_20_lines(self) -> None:
        ho = {"node": "impl-1", "data_level": "normal"}
        for label, body in (
            ("missing", "Goal: edit file\n"),
            ("empty_value", "真实样本：\nGoal: edit file\n"),
            ("bare_uninvolved", "真实样本：不涉及\nGoal: edit file\n"),
            ("bare_uninvolved_punct", "真实样本：不涉及，\nGoal: edit file\n"),
            ("halfwidth_colon", "真实样本: 不涉及，代码任务\nGoal: edit file\n"),
            ("line_21", "\n".join(f"line {i}" for i in range(20)) + "\n真实样本：tests/fixtures/a.json\n"),
        ):
            with self.subTest(case=label):
                composed = cursor_cloud._compose_prompt(self._make_record(spec_text=body), ho, None, [])
                lines = composed.splitlines()
                self.assertEqual(lines[0], cursor_cloud.DEFAULT_SAMPLE_LINE)
                self.assertTrue(cursor_cloud._has_sample_line(composed))

        for label, body in (
            ("location_line_1", "真实样本：tests/fixtures/synth.json\nGoal: edit file\n"),
            ("reason_line_5", "a\nb\nc\nd\n真实样本：不涉及，纯单元测试重构\nGoal: edit file\n"),
        ):
            with self.subTest(case=label):
                composed = cursor_cloud._compose_prompt(self._make_record(spec_text=body), ho, None, [])
                self.assertEqual(composed, body)
                self.assertEqual(composed.count(cursor_cloud.SAMPLE_PREFIX), 1)

        self._prepare_cursor_routed_node()
        res = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=Ledger(self.state),
            handover={"node": "impl-1", "data_level": "phi"}, config_dir=self.config_dir,
        )
        self.assertEqual((res.status, res.reason), ("rejected", "data_level_local_only"))

    def test_key_never_in_argv_env_or_ledger_and_rejects_invalid_model_agent_or_id(self) -> None:
        # Finding 1 negative test: explicit allowlist blocks arbitrary key/key-file/ambiguous env names.
        self._prepare_cursor_routed_node()
        safe_tmp = self.root / "safe_tmp"
        safe_tmp.mkdir()
        key_env = {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TMPDIR": str(safe_tmp),
            "CURSOR_API_KEY": _SYNTH_SECRET,
            "CURSOR_API_KEY_FILE": str(self.root / "cursor.key"),
            "CURSOR_KEY_FILE": str(self.root / "cursor2.key"),
            "CURSOR_KEY": _SYNTH_SECRET,
            "CURSORKEY": "synthetic-cursor-value",
            "CURSORKEYFILE": "synthetic-cursor-file-only",
            "SYNTHETIC_KEY": "synthetic-value-only",
            "SYNTHETIC_KEYFILE": "synthetic-file-only",
            "CUSTOM_KEY_FILE": str(self.root / "other.key"),
            "LC_API_KEY": _SYNTH_SECRET,
            "LC_CURSOR_KEY_FILE": "/dev/null",
            "OPENAI_API_KEY": _SYNTH_SECRET,
            "GH_TOKEN": _SYNTH_GH,
            "UNLISTED_RANDOM_VAR": "must-not-pass",
        }
        config_env = {
            "WORKRO_CURSOR_API_KEY_FILE": str(self.root / "cursor-fixture.key"),
            "WORKRO_REPO_POLICY": str(self.root / "cursor-policy.json"),
            "WORKRO_CLOUD_LANE_FILE": str(self.root / "cursor-lanes.md"),
        }
        launched_env: Dict[str, str] = {}
        script_output: List[str] = []
        run_script = cursor_cloud._run_script

        def capture_script(argv, timeout, runner, script_id, env, **kwargs):
            launched_env.update(env)
            result = run_script(argv, timeout, runner, script_id, env, **kwargs)
            script_output.extend(result[1:3])
            return result

        with patch.dict(os.environ, key_env, clear=False):
            expected_names = (os.environ.keys() & cursor_cloud._ENV_ALLOW) | config_env.keys()
            with patch.object(cursor_cloud, "_run_script", side_effect=capture_script):
                code, rows, cli_stderr = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        child_env = self.fake_env_log.read_text(encoding="utf-8")
        child_vars = dict(line.split("=", 1) for line in child_env.splitlines())
        argv = _parse_call_log(self.fake_log)[0]["argv"]
        argv_joined = " ".join(argv)
        raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        self.assertEqual(launched_env.keys(), expected_names)
        for name, path in config_env.items():
            self.assertEqual(launched_env.get(name), path)
            self.assertEqual(child_vars.get(name), path)
            self.assertNotIn(path, argv_joined)
            self.assertNotIn(path, raw_ledger)
        forbidden_names = key_env.keys() - {"LANG", "LC_ALL", "TMPDIR"}
        self.assertFalse(forbidden_names & child_vars.keys())
        self.assertFalse(forbidden_names & launched_env.keys())
        key_contents = (self.root / "cursor-fixture.key").read_text(encoding="ascii")
        for value in (*child_vars.values(), *launched_env.values(), *argv, raw_ledger,
                      json.dumps(rows), cli_stderr, *script_output):
            self.assertNotIn(key_contents, value)
        for forbidden_val in (_SYNTH_SECRET, _SYNTH_GH, "cursor.key", "cursor2.key", "synthetic-cursor-value", "synthetic-value-only", "must-not-pass"):
            self.assertNotIn(forbidden_val, child_env)
            self.assertNotIn(forbidden_val, argv_joined)
            self.assertNotIn(forbidden_val, raw_ledger)
        self.assertIn("LANG=C.UTF-8", child_env)
        self.assertIn("LC_ALL=C.UTF-8", child_env)
        self.assertIn(f"TMPDIR={safe_tmp}", child_env)

        # Direct env inspection via injectable runner verifies exact allowlist membership.
        captured_dispatch_env: Dict[str, str] = {}
        with patch.dict(os.environ, key_env, clear=False):
            r_env = cursor_cloud.execute_cursor_cloud(
                self._make_record(node_id="env-1", task_id="env-1"), placement="cursor_cloud",
                ledger=Ledger(str(self.root / "state_env")), handover={"node": "env-1", "data_level": "normal"},
                config_dir=self.config_dir, now=1700000000.0,
                runner=lambda argv, cwd=None, env=None, timeout=None: (
                    captured_dispatch_env.update(env or {}),
                    exec_local.CommandResult(0, "agent=bc_e1 branch=workro/env-1 url=https://cursor.example/e1\n"),
                )[1],
            )
        self.assertEqual(r_env.status, "submitted")
        self.assertEqual(captured_dispatch_env.keys(), expected_names)
        for name, path in config_env.items():
            self.assertEqual(captured_dispatch_env.get(name), path)
        self.assertIn("PATH", captured_dispatch_env)
        self.assertIn("HOME", captured_dispatch_env)
        self.assertEqual(captured_dispatch_env.get("LANG"), "C.UTF-8")

        # Collect git env also uses explicit allowlist + git isolation (no key or GIT_DIR leakage).
        seen_git_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []
        _, mono, slp = self._fake_clock(200.0)
        fake_git = self._fake_verify_git_runner(
            lambda cmd, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n", ""),
            commit_sha=_SHA_A,
            recorded=seen_git_calls,
        )

        with patch.dict(os.environ, {**key_env, "GIT_DIR": str(self.repo_dir / ".git"), "GIT_SSH": "/bin/false"}, clear=False), patch(
            "workro.cursor_cloud.time.sleep", side_effect=slp
        ), patch("workro.cursor_cloud.time.monotonic", side_effect=mono):
            ccode, crows, _ = self.invoke("collect", "impl-1", runner=fake_git)
        self.assertEqual(ccode, 0, crows)
        for _, _, genv in seen_git_calls:
            assert genv is not None
            for k in (
                "CURSOR_API_KEY", "CURSOR_API_KEY_FILE", "CURSOR_KEY_FILE", "CURSOR_KEY",
                "CURSORKEY", "CURSORKEYFILE", "SYNTHETIC_KEY", "SYNTHETIC_KEYFILE",
                "CUSTOM_KEY_FILE", "LC_API_KEY", "OPENAI_API_KEY", "GH_TOKEN",
                "UNLISTED_RANDOM_VAR", "GIT_DIR", "GIT_SSH",
            ):
                self.assertNotIn(k, genv)

        # Negative samples: non-cursor agent, fast variants, other model families rejected.
        ledger = Ledger(self.state)
        for bad_agent, bad_model, expected_err in (
            ("codex", "composer-2.5", "invalid_cursor_agent"),
            ("cursor", "composer-2-fast", "invalid_cursor_model"),
            ("cursor", "grok-4-fast", "invalid_cursor_model"),
            ("cursor", "grok-code-fast-1", "invalid_cursor_model"),
            ("cursor", "gpt-5.4", "invalid_cursor_model"),
            ("cursor", "claude-sonnet-4-6", "invalid_cursor_model"),
            ("cursor", "auto", "invalid_cursor_model"),
        ):
            with self.subTest(agent=bad_agent, model=bad_model):
                res = cursor_cloud.execute_cursor_cloud(
                    self._make_record(node_id="n-bad", task_id="n-bad", agent=bad_agent, model=bad_model),
                    placement="cursor_cloud", ledger=ledger, config_dir=self.config_dir,
                )
                self.assertEqual((res.status, res.reason), ("rejected", expected_err))

        # Negative samples: invalid agent id charset / wrong branch / bad url in stdout.
        for bad_out, expected_err in (
            ("agent=../escape branch=workro/t1 url=https://cursor.example/a", "invalid_cursor_agent"),
            ("agent=bad/slash branch=workro/t1 url=https://cursor.example/a", "invalid_cursor_agent"),
            (f"agent={_SYNTH_SECRET} branch=workro/t1 url=https://cursor.example/a", "invalid_cursor_agent"),
            ("agent=bc_1 branch=cursor/t1 url=https://cursor.example/a", "invalid_cursor_branch"),
            ("agent=bc_1 branch=main url=https://cursor.example/a", "invalid_cursor_branch"),
            ("agent=bc_1 branch=workro/other url=https://cursor.example/a", "invalid_cursor_branch"),
            ("agent=bc_1 branch=workro/t1 url=ftp://cursor.example/a", "invalid_cursor_url"),
            ("agent=bc_1 branch=workro/t1", "missing_cursor_url"),
        ):
            with self.subTest(stdout=bad_out):
                _, _, err = cursor_cloud._parse_dispatch_stdout(bad_out, "workro/t1")
                self.assertEqual(err, expected_err)

    def test_symlink_and_non_regular_dispatch_script_rejected(self) -> None:
        script_link = self.root / "linked-dispatch.sh"
        script_link.symlink_to(self.fake_script)
        dangling_link = self.root / "dangling-dispatch.sh"
        dangling_link.symlink_to(self.root / "does-not-exist.sh")
        real_dir = self.root / "real_bin"
        real_dir.mkdir()
        real_inner = real_dir / "dispatch.sh"
        real_inner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        real_inner.chmod(0o700)
        sym_dir = self.root / "sym_bin"
        sym_dir.symlink_to(real_dir)
        fifo_path = self.root / "fifo-dispatch.sh"
        os.mkfifo(fifo_path, 0o700)

        for label, path_str in (
            ("leaf_symlink", str(script_link)),
            ("dangling_symlink", str(dangling_link)),
            ("symlink_parent_dir", str(sym_dir / "dispatch.sh")),
            ("directory", str(real_dir)),
            ("fifo", str(fifo_path)),
        ):
            with self.subTest(case=label):
                self._configure_cursor_env(dispatch_script=path_str)
                self.assertEqual(cursor_cloud.load_cursor_cloud_config(self.config_dir, check_exec=True), (None, "invalid_cursor_dispatch_script"))
                self.assertEqual(cursor_cloud.load_cursor_cloud_config(self.config_dir, check_exec=False), (None, "invalid_cursor_dispatch_script"))

        self._configure_cursor_env(dispatch_script=str(script_link))
        self._prepare_cursor_routed_node()
        before = self.ledger_bytes()
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((code, rows[0]["status"], rows[0]["reason"]), (1, "rejected", "invalid_cursor_dispatch_script"))
        self.assertEqual(self.ledger_bytes(), before)
        self.assertEqual(_parse_call_log(self.fake_log), [])

    def test_collect_head_stable_rule_and_no_local_repo_needed(self) -> None:
        self._configure_cursor_env(include_repos=False, wait_timeout_s=100, poll_s=10)
        ledger = Ledger(self.state)
        rec = self._make_record()
        ex = cursor_cloud.execute_cursor_cloud(
            rec, placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000000.0,
        )
        self.assertEqual((ex.status, ex.branch), ("submitted", "workro/impl-1"))

        responses = [
            exec_local.CommandResult(0, "", ""),                                  # 1: branch absent
            exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n"), # 2: first SHA_A
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"), # 3: head moved to SHA_B
            exec_local.CommandResult(0, "", ""),                                  # 4: absent resets stability
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"), # 5: 1st consecutive SHA_B
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"), # 6: 2nd consecutive SHA_B -> done
        ]
        seen_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []
        fake_git = self._fake_verify_git_runner(
            lambda cmd, **kw: responses.pop(0),
            commit_sha=_SHA_B,
            recorded=seen_calls,
        )

        clock_state, mono, slp = self._fake_clock(500.0)
        cres = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, config_dir=self.config_dir, git_runner=fake_git,
            now=1700000055.0, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual(cres.outcome, "pushed")
        self.assertEqual(cres.commit, _SHA_B)
        self.assertEqual(cres.branch, "workro/impl-1")
        self.assertEqual(cres.exit_code, 0)
        ls_cwds = [os.path.realpath(cwd or "") for cmd, cwd, _ in seen_calls if "ls-remote" in cmd]
        self.assertEqual(len(ls_cwds), 6)
        self.assertEqual(clock_state["sleeps"], [10.0, 10.0, 10.0, 10.0, 10.0])
        self.assertTrue(all(c != str(self.repo_dir) for c in ls_cwds))

        receipts = [ev for ev in ledger.read_events() if ev["type"] == "receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["commit"], _SHA_B)
        self.assertEqual(receipts[0]["branch"], "workro/impl-1")
        self.assertEqual(receipts[0]["usage"], {"duration_s": 55.0, "source": "unavailable"})

    def test_collect_real_bare_repo_pre_review_checks_and_cleanup(self) -> None:
        # Real local bare repo tests (tcc2.md + security review):
        # (1) descendant ok, (2) stale branch, (3) rebased & unrelated orphan head,
        # (4) out-of-scope path, (5) rename into scope from outside, (6) scratch clone cleanup,
        # (7) git never runs with cwd equal to process cwd or registered repo.
        scratch_dir = Path(self.state) / "cursor_scratch"
        proc_cwd = os.path.realpath(os.getcwd())

        # 1. Descendant commit inside owned_files -> pushed, scratch clone removed, cwd isolated on every git call.
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        self._prepare_cursor_routed_node(owned_files=["src/app.py"])
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        good_sha = self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('updated')\n"}, tag="good")
        observed_cwds: List[str] = []

        def spy_real_git(cmd, cwd=None, env=None, timeout=None):
            observed_cwds.append(os.path.realpath(cwd or ""))
            return accept.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            cc, cr, _ = self.invoke("collect", "impl-1", runner=spy_real_git)
        self.assertEqual(cc, 0, cr)
        self.assertEqual((cr[0]["outcome"], cr[0]["commit"], cr[0]["status"], cr[0]["retryable"]), ("pushed", good_sha, "completed", False))
        self.assertGreaterEqual(len(observed_cwds), 7)  # 2 ls-remote + init + fetch + rev-parse + merge-base + diff
        for real_cwd in observed_cwds:
            self.assertNotEqual(real_cwd, proc_cwd)
            self.assertNotEqual(real_cwd, str(self.repo_dir))
            self.assertFalse(Path(real_cwd).is_relative_to(self.repo_dir))
        self.assertEqual(list(scratch_dir.iterdir()), [], "scratch bare clone must be removed after collect")

        # 2. Stale branch: pre-existing ref with the same SHA on both polls -> non-retryable cursor_stale_head, no push.
        self.tearDown()
        self.setUp()
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        stale_sha = self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('stale')\n"}, tag="stale")
        self._prepare_cursor_routed_node(owned_files=["src/app.py"])
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        sub_ev = [ev for ev in Ledger(self.state).read_events() if ev["type"] == "submit"][0]
        self.assertEqual(sub_ev["reason"], f"pre_head:{stale_sha}")
        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            sc, sr, _ = self.invoke("collect", "impl-1")
        self.assertEqual((sc, sr[0]["outcome"], sr[0]["status"], sr[0]["retryable"], sr[0]["commit"], sr[0]["reason"]), (1, "failed", "failed", False, None, "cursor_stale_head"))
        recs = [ev for ev in Ledger(self.state).read_events() if ev["type"] == "receipt"]
        self.assertEqual(len(recs), 1)
        self.assertFalse(workro_dispatch.remote_writer_ok(recs[0], False))
        self.assertEqual(recs[0]["state"], "writer_unconfirmed")
        self.assertFalse(any(ev["type"] == "release" for ev in Ledger(self.state).read_events()))
        self.assertEqual(self.invoke("release", "impl-1", "--reason", "requested")[1][0]["reason"], "submission_live")
        self.assertFalse(self.invoke("next")[1][0]["claimable"])

        # 3a. Unrelated orphan head -> non-retryable cursor_head_not_descendant, scratch removed.
        # 3b. Rebased head (diverged from parent of base_sha) -> non-retryable cursor_head_not_descendant, scratch removed.
        for label, is_orphan in (("unrelated_orphan", True), ("rebased_history", False)):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                parent_sha = self.base_sha
                if not is_orphan:
                    # Advance base_sha by 1 commit on main so parent_sha is a strict ancestor of base_sha.
                    (self.repo_dir / "src" / "app.py").write_text("print('main v2')\n", encoding="utf-8")
                    self.git(self.repo_dir, "add", "src/app.py")
                    self.git(self.repo_dir, "commit", "-qm", "advance main")
                    self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD").strip()
                    self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
                self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
                self._prepare_cursor_routed_node(owned_files=["src/app.py"])
                self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
                self._make_clone_and_push(
                    "workro/impl-1",
                    files={"src/app.py": f"print('{label}')\n"},
                    orphan=is_orphan,
                    parent_ref=(None if is_orphan else parent_sha),
                    tag=label,
                )
                _, mono, slp = self._fake_clock(10.0)
                with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
                    "workro.cursor_cloud.time.monotonic", side_effect=mono
                ):
                    fc, fr, _ = self.invoke("collect", "impl-1")
                self.assertEqual((fc, fr[0]["outcome"], fr[0]["status"], fr[0]["retryable"], fr[0]["commit"], fr[0]["reason"]), (1, "failed", "failed", False, None, "cursor_head_not_descendant"))
                recs = [ev for ev in Ledger(self.state).read_events() if ev["type"] == "receipt"]
                self.assertFalse(workro_dispatch.remote_writer_ok(recs[0], False))
                self.assertEqual(list((Path(self.state) / "cursor_scratch").iterdir()), [])

        # 4. Out-of-scope path -> non-retryable cursor_out_of_scope, scratch removed.
        self.tearDown()
        self.setUp()
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        self._prepare_cursor_routed_node(owned_files=["src/app.py"])
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        self._make_clone_and_push("workro/impl-1", files={"src/app.py": "ok\n", "outside.py": "sneaky\n"}, tag="oos")
        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            oc, orows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((oc, orows[0]["outcome"], orows[0]["status"], orows[0]["retryable"], orows[0]["commit"], orows[0]["reason"]), (1, "failed", "failed", False, None, "cursor_out_of_scope"))
        self.assertFalse(workro_dispatch.remote_writer_ok([ev for ev in Ledger(self.state).read_events() if ev["type"] == "receipt"][0], False))
        self.assertEqual(list((Path(self.state) / "cursor_scratch").iterdir()), [])

        # 5. Rename into scope from outside (git mv outside.py src/new_in_scope.py with owned_files=['src/**']) -> refused as cursor_out_of_scope!
        self.tearDown()
        self.setUp()
        (self.repo_dir / "outside.py").write_text("line 1\nline 2\nline 3\nline 4\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "outside.py")
        self.git(self.repo_dir, "commit", "-qm", "add outside")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD").strip()
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        self._prepare_cursor_routed_node(owned_files=["src/**"])
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        self._make_clone_and_push("workro/impl-1", rename=("outside.py", "src/new_in_scope.py"), tag="rename")
        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            rc_rn, r_rn, _ = self.invoke("collect", "impl-1")
        self.assertEqual((rc_rn, r_rn[0]["outcome"], r_rn[0]["status"], r_rn[0]["retryable"], r_rn[0]["commit"], r_rn[0]["reason"]), (1, "failed", "failed", False, None, "cursor_out_of_scope"))
        self.assertEqual(list((Path(self.state) / "cursor_scratch").iterdir()), [])

    def test_collect_rejects_tmpdir_inside_repo_and_isolates_real_git(self) -> None:
        # Finding 3 negative test: TMPDIR inside registered repo (with poisoned core.sshCommand) or operator checkout is rejected.
        self._configure_cursor_env(push_url="ssh://example.invalid/synthetic", poll_s=1, wait_timeout_s=60)
        log_file = self.root / "synthetic-ssh.log"
        fake_ssh = self.root / "synthetic-ssh"
        fake_ssh.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"open({str(log_file)!r}, 'a').write('invoked\\n')\n"
            "p = ('1' * 40 + ' refs/heads/workro/impl-1\\0multi_ack\\n').encode()\n"
            "sys.stdout.buffer.write(f'{len(p)+4:04x}'.encode() + p + b'0000')\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o700)
        self.git(self.repo_dir, "config", "core.sshCommand", str(fake_ssh))
        self.git(self.repo_dir, "config", "ssh.variant", "ssh")

        operator_checkout = self.root / "operator_checkout"
        operator_checkout.mkdir()
        self.git(operator_checkout, "init", "-q")
        repo_subdir = self.repo_dir / "nested"
        repo_subdir.mkdir()

        agents_bytes = (self.repo_dir / "AGENTS.md").read_bytes()

        def _stub_git(cmd, cwd=None, env=None, timeout=None):
            if "ls-remote" in cmd:
                return exec_local.CommandResult(0, f"{self.base_sha}\trefs/heads/main\n" if cmd[-1] == "refs/heads/main" else "", "")
            if "rev-parse" in cmd and "FETCH_HEAD^{commit}" in cmd:
                return exec_local.CommandResult(0, f"{self.base_sha}\n", "")
            if "ls-tree" in cmd:
                return exec_local.CommandResult(0, f"100644 blob {'1' * 40}\tAGENTS.md\n", "")
            if "cat-file" in cmd and "-s" in cmd:
                return exec_local.CommandResult(0, f"{len(agents_bytes)}\n", "")
            if "show" in cmd:
                return exec_local.CommandResult(0, agents_bytes.decode("utf-8"), "")
            return exec_local.CommandResult(0, "", "")

        ledger = Ledger(self.state)
        ex = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir,
            git_runner=_stub_git, now=1700000000.0,
        )
        self.assertEqual(ex.status, "submitted")

        child_code = (
            "import json, sys\n"
            "from workro import cursor_cloud, remote_dispatch\n"
            "from workro.ledger import Ledger\n"
            "ledger = Ledger(sys.argv[1])\n"
            "ex, pl, _ = remote_dispatch.load_submitted_remote_execution(ledger.read_events(), 'impl-1')\n"
            "res = cursor_cloud.collect_cursor_cloud(ex, ledger=ledger, placement=pl, config_dir=sys.argv[2], sleep_fn=lambda _: None)\n"
            "print(json.dumps({'outcome': res.outcome, 'reason': res.reason}))\n"
        )
        repo_root_src = str(Path(__file__).resolve().parents[1] / "src")
        for label, bad_tmp in (
            ("registered_repo", self.repo_dir),
            ("registered_repo_subdir", repo_subdir),
            ("operator_checkout", operator_checkout),
        ):
            with self.subTest(case=label):
                proc = subprocess.run(
                    [sys.executable, "-c", child_code, self.state, str(self.config_dir)],
                    env={"PATH": os.environ["PATH"], "HOME": str(self.fake_home), "PYTHONPATH": repo_root_src, "TMPDIR": str(bad_tmp)},
                    text=True, capture_output=True, check=True, timeout=60,
                )
                doc = json.loads(proc.stdout.strip())
                self.assertEqual((doc["outcome"], doc["reason"]), ("refused", "tmpdir_inside_repo"))
        self.assertFalse(log_file.exists(), "poisoned repo core.sshCommand must never be invoked")

        # In-process tempfile.tempdir patched inside repo also refuses without invoking git_runner.
        called = []
        with patch("tempfile.tempdir", str(self.repo_dir)):
            cres_patch = cursor_cloud.collect_cursor_cloud(
                ex, ledger=ledger, config_dir=self.config_dir,
                git_runner=lambda *a, **kw: called.append(a), sleep_fn=lambda _: None,
            )
        self.assertEqual((cres_patch.outcome, cres_patch.reason), ("refused", "tmpdir_inside_repo"))
        self.assertEqual(called, [])

        # Real git collect against local bare remote with ambient GIT_DIR/GIT_WORK_TREE succeeds in zero-repo context.
        good_sha = self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('iso')\n"}, tag="iso")
        self._configure_cursor_env(push_url=self.bare_remote.as_uri(), poll_s=0.01, wait_timeout_s=60)
        with patch.dict(os.environ, {"GIT_DIR": str(self.repo_dir / ".git"), "GIT_WORK_TREE": str(self.repo_dir)}, clear=False):
            cres_real = cursor_cloud.collect_cursor_cloud(
                ex, ledger=ledger, config_dir=self.config_dir, sleep_fn=lambda _: None,
            )
        self.assertEqual((cres_real.outcome, cres_real.commit), ("pushed", good_sha))

    def test_collect_rejects_null_oid_malformed_shas_and_decoy_refs(self) -> None:
        # Finding 5 + exact-ref decoy negative test: null OIDs, malformed SHAs, and decoy x/refs/heads/<branch> lines give no head.
        bad_outputs = (
            ("null_oid_40", f"{'0' * 40}\trefs/heads/workro/impl-1\n"),
            ("null_oid_64", f"{'0' * 64}\trefs/heads/workro/impl-1\n"),
            ("short_hex", "deadbeef\trefs/heads/workro/impl-1\n"),
            ("len_39", f"{'1' * 39}\trefs/heads/workro/impl-1\n"),
            ("len_41", f"{'1' * 41}\trefs/heads/workro/impl-1\n"),
            ("non_hex_40", f"{'g' * 40}\trefs/heads/workro/impl-1\n"),
            ("len_63", f"{'a' * 63}\trefs/heads/workro/impl-1\n"),
            ("len_65", f"{'a' * 65}\trefs/heads/workro/impl-1\n"),
            ("decoy_prefix_only", f"{_SHA_A}\tx/refs/heads/workro/impl-1\n"),
            ("decoy_plus_real_two_lines", f"{_SHA_A}\tx/refs/heads/workro/impl-1\n{_SHA_A}\trefs/heads/workro/impl-1\n"),
        )
        for label, ls_out in bad_outputs:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._configure_cursor_env(wait_timeout_s=60, poll_s=30)
                ledger = Ledger(self.state)
                ex = cursor_cloud.execute_cursor_cloud(
                    self._make_record(), placement="cursor_cloud", ledger=ledger,
                    handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0,
                )
                _, mono, slp = self._fake_clock(0.0)
                cres = cursor_cloud.collect_cursor_cloud(
                    ex, ledger=ledger, config_dir=self.config_dir,
                    git_runner=lambda *a, **kw: exec_local.CommandResult(0, ls_out),
                    sleep_fn=slp, monotonic_fn=mono,
                )
                self.assertEqual((cres.outcome, cres.commit, cres.reason), ("timeout", None, "cursor_cloud_collect_timeout"))
                receipts = [ev for ev in ledger.read_events() if ev["type"] == "receipt"]
                self.assertEqual([r["status"] for r in receipts], ["backpressure"])

        # Null OID between two valid polls breaks head stability; valid 64-hex SHA succeeds across two consecutive polls.
        self.tearDown()
        self.setUp()
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        ledger = Ledger(self.state)
        ex = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0,
        )
        seq = [
            exec_local.CommandResult(0, f"{_SHA64}\trefs/heads/workro/impl-1\n"),
            exec_local.CommandResult(0, f"{'0' * 40}\trefs/heads/workro/impl-1\n"),
            exec_local.CommandResult(0, f"{_SHA64}\trefs/heads/workro/impl-1\n"),
            exec_local.CommandResult(0, f"{_SHA64}\trefs/heads/workro/impl-1\n"),
        ]
        _, mono, slp = self._fake_clock(0.0)
        cres = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, config_dir=self.config_dir,
            git_runner=self._fake_verify_git_runner(lambda *a, **kw: seq.pop(0), commit_sha=_SHA64),
            sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.commit), ("pushed", _SHA64))
        self.assertEqual(seq, [])

    def test_collect_timeout_retryable_same_agent_then_succeeds(self) -> None:
        self._configure_cursor_env(wait_timeout_s=60, poll_s=40)
        self._prepare_cursor_routed_node()
        self._set_fake_ctrl(FAKE_AGENT="bc_same_77")
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)

        t1_responses = [
            exec_local.CommandResult(0, "", ""),
            exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n"),
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"),
        ]
        clock1, mono1, slp1 = self._fake_clock(0.0)

        with patch("workro.cursor_cloud.time.sleep", side_effect=slp1), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono1
        ):
            c1, r1, _ = self.invoke("collect", "impl-1", runner=lambda *a, **kw: t1_responses.pop(0))
        self.assertEqual(c1, 1, r1)
        self.assertTrue(r1[0]["retryable"])
        self.assertFalse(r1[0]["collected"])
        self.assertEqual(r1[0]["outcome"], "timeout")
        self.assertEqual(r1[0]["terminal"], "bc_same_77")
        self.assertEqual(r1[0]["branch"], "workro/impl-1")
        self.assertIsNone(r1[0]["commit"])
        self.assertEqual(r1[0]["reason"], "cursor_cloud_collect_timeout")
        self.assertEqual(clock1["sleeps"], [40.0, 20.0])

        events_after_t1 = Ledger(self.state).read_events()
        for ev in events_after_t1:
            self.assertEqual(validate_event(ev), ev)
        self.assertFalse(any(ev["type"] == "unknown_submitted" for ev in events_after_t1))
        bp_recs = [ev for ev in events_after_t1 if ev["type"] == "receipt"]
        self.assertEqual(len(bp_recs), 1)
        self.assertEqual((bp_recs[0]["state"], bp_recs[0]["status"], bp_recs[0]["sample_ref"]), ("retryable_failed", "backpressure", "bc_same_77"))
        self.assertEqual(bp_recs[0]["usage"]["source"], "unavailable")

        _, mono2, slp2 = self._fake_clock(100.0)
        t2_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []
        git_ready = self._fake_verify_git_runner(
            lambda *a, **kw: exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"),
            commit_sha=_SHA_B,
            recorded=t2_calls,
        )

        with patch("workro.cursor_cloud.time.sleep", side_effect=slp2), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono2
        ):
            c2, r2, _ = self.invoke("collect", "impl-1", runner=git_ready)
        self.assertEqual(c2, 0, r2)
        self.assertTrue(r2[0]["collected"])
        self.assertEqual((r2[0]["terminal"], r2[0]["branch"], r2[0]["commit"]), ("bc_same_77", "workro/impl-1", _SHA_B))
        self.assertEqual(len([c for c in t2_calls if "ls-remote" in c[0]]), 2)

    def test_config_validation_and_non_cursor_remote_dispatch_preserved(self) -> None:
        self._configure_cursor_env(include_cursor_block=False)
        self.assertEqual(cursor_cloud.load_cursor_cloud_config(self.config_dir), (None, "missing_cursor_cloud_config"))

        non_exec = self.root / "non_exec_cursor.sh"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o600)
        for kwargs, expected_err in (
            ({"dispatch_script": "__OMIT__"}, "missing_cursor_dispatch_script"),
            ({"dispatch_script": "/bin/sh"}, "invalid_cursor_dispatch_script"),
            ({"dispatch_script": "relative/script.sh"}, "invalid_cursor_dispatch_script"),
            ({"dispatch_script": str(non_exec)}, "cursor_dispatch_script_not_executable"),
            ({"poll_s": 0}, "invalid_poll_s"),
            ({"poll_s": True}, "invalid_poll_s"),
            ({"wait_timeout_s": -5}, "invalid_wait_timeout_s"),
            ({"base": "--evil"}, "invalid_cursor_base"),
        ):
            with self.subTest(expected=expected_err):
                self._configure_cursor_env(**kwargs)
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, check_exec=True)
                self.assertIsNone(cfg)
                self.assertEqual(err, expected_err)

        self._configure_cursor_env()
        ex = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=Ledger(self.state),
            handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0,
        )
        self.assertEqual(ex.status, "submitted")
        le_path = self.config_dir / "local-exec.json"
        le_doc = json.loads(le_path.read_text(encoding="utf-8"))
        le_doc["repo_push_urls"] = {}
        le_path.write_text(json.dumps(le_doc), encoding="utf-8")
        cres = cursor_cloud.collect_cursor_cloud(ex, ledger=Ledger(self.state), config_dir=self.config_dir, now=1700000010.0)
        self.assertEqual((cres.outcome, cres.reason), ("refused", "missing_push_url"))

        loaded, pl, lerr = remote_dispatch.load_submitted_remote_execution(Ledger(self.state).read_events(), "impl-1")
        self.assertIsNone(lerr)
        self.assertEqual((pl, loaded.dispatch_id, loaded.branch), ("cursor_cloud", "bc_synth_001", "workro/impl-1"))

        ledger2 = Ledger(str(self.root / "state_att2"))
        # Without repo_push_urls, execute_cursor_cloud also refuses pre-dispatch check cleanly.
        ex_no_url = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="impl-2", task_id="impl-2", attempt_id=2),
            placement="cursor_cloud", ledger=ledger2,
            handover={"node": "impl-2", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000100.0,
        )
        self.assertEqual((ex_no_url.status, ex_no_url.reason), ("rejected", "missing_push_url"))

        self._configure_cursor_env()
        ex2 = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="impl-2", task_id="impl-2", attempt_id=2),
            placement="cursor_cloud", ledger=ledger2,
            handover={"node": "impl-2", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000100.0,
        )
        self.assertEqual((ex2.status, ex2.branch), ("submitted", "workro/impl-2-attempt-2"))

    def test_push_credential_scoped_to_ls_remote_and_fetch_only(self) -> None:
        fake_helper = self.root / "fake-cred-helper.sh"
        fake_helper.write_text("#!/bin/sh\necho username=x-access-token\necho password=synth\n", encoding="utf-8")
        fake_helper.chmod(0o700)
        private_url = "https://git.example.com/example/synth-repo.git"
        cred_cfg = {"host": "git.example.com", "helper": str(fake_helper), "env_passthrough": ["GH_CONFIG_DIR"]}
        self._configure_cursor_env(push_url=private_url, push_credential=cred_cfg, wait_timeout_s=60, poll_s=2)

        gh_cfg_dir = str(self.root / "synth_gh_cfg")
        ledger = Ledger(self.state)
        precheck_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []

        agents_bytes = (self.repo_dir / "AGENTS.md").read_bytes()

        def precheck_git(cmd, cwd=None, env=None, timeout=None):
            precheck_calls.append((list(cmd), cwd, dict(env) if env else None))
            if "ls-remote" in cmd:
                return exec_local.CommandResult(0, f"{self.base_sha}\trefs/heads/main\n" if cmd[-1] == "refs/heads/main" else "", "")
            if "rev-parse" in cmd and "FETCH_HEAD^{commit}" in cmd:
                return exec_local.CommandResult(0, f"{self.base_sha}\n", "")
            if "ls-tree" in cmd:
                return exec_local.CommandResult(0, f"100644 blob {'1' * 40}\tAGENTS.md\n", "")
            if "cat-file" in cmd and "-s" in cmd:
                return exec_local.CommandResult(0, f"{len(agents_bytes)}\n", "")
            if "show" in cmd:
                return exec_local.CommandResult(0, agents_bytes.decode("utf-8"), "")
            return exec_local.CommandResult(0, "", "")

        with patch.dict(
            os.environ,
            {"GH_CONFIG_DIR": gh_cfg_dir, "CURSOR_API_KEY": _SYNTH_SECRET, "GH_TOKEN": _SYNTH_GH},
            clear=False,
        ):
            ex = cursor_cloud.execute_cursor_cloud(
                self._make_record(), placement="cursor_cloud", ledger=ledger,
                handover={"node": "impl-1", "data_level": "normal"},
                config_dir=self.config_dir, git_runner=precheck_git, now=1700000000.0,
            )
        self.assertEqual((ex.status, ex.branch), ("submitted", "workro/impl-1"))
        ls_precheck = [c for c in precheck_calls if "ls-remote" in c[0] and c[0][-1] == "refs/heads/workro/impl-1"]
        self.assertEqual(len(ls_precheck), 1)
        pcmd, pcwd, penv = ls_precheck[0]
        self.assertEqual(
            pcmd,
            [
                "git", "-c", "protocol.ext.allow=never",
                "-c", "credential.https://git.example.com.helper=",
                "-c", f"credential.https://git.example.com.helper={fake_helper}",
                "ls-remote", "--", private_url, "refs/heads/workro/impl-1",
            ],
        )
        assert penv is not None
        self.assertEqual(os.path.realpath(penv["HOME"]), os.path.realpath(pcwd or ""))
        self.assertNotEqual(os.path.realpath(penv["HOME"]), str(self.fake_home))
        self.assertEqual(penv.get("GIT_CONFIG_GLOBAL"), os.devnull)
        self.assertEqual(penv.get("GIT_CONFIG_NOSYSTEM"), "1")
        remote_calls = [c for c in precheck_calls if "ls-remote" in c[0] or "fetch" in c[0]]
        self.assertGreaterEqual(len(remote_calls), 2)
        for rcmd, _, _ in remote_calls:
            self.assertIn(f"credential.https://git.example.com.helper={fake_helper}", rcmd)
        self.assertEqual(penv.get("GH_CONFIG_DIR"), gh_cfg_dir)
        self.assertNotIn("CURSOR_API_KEY", penv)
        self.assertNotIn("GH_TOKEN", penv)

        # Dispatch script must never see credential helper or env_passthrough.
        dispatch_env_text = self.fake_env_log.read_text(encoding="utf-8")
        self.assertNotIn("GH_CONFIG_DIR=", dispatch_env_text)
        self.assertNotIn(str(fake_helper), dispatch_env_text)
        self.assertNotIn(str(fake_helper), " ".join(_parse_call_log(self.fake_log)[0]["argv"]))

        # Collect passes host-scoped credential helper ONLY to ls-remote and fetch while HOME stays replaced.
        collect_calls: List[Tuple[List[str], Optional[str], Optional[Dict[str, str]]]] = []
        fake_git = self._fake_verify_git_runner(
            lambda cmd, **kw: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n", ""),
            commit_sha=_SHA_A, changed_paths=("src/app.py",), recorded=collect_calls,
        )
        _, mono, slp = self._fake_clock(100.0)
        with patch.dict(
            os.environ,
            {"GH_CONFIG_DIR": gh_cfg_dir, "CURSOR_API_KEY": _SYNTH_SECRET, "GH_TOKEN": _SYNTH_GH},
            clear=False,
        ):
            cres = cursor_cloud.collect_cursor_cloud(
                ex, ledger=ledger, config_dir=self.config_dir, git_runner=fake_git,
                now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
            )
        self.assertEqual((cres.outcome, cres.commit), ("pushed", _SHA_A))
        ls_calls = [c for c in collect_calls if "ls-remote" in c[0]]
        fetch_calls = [c for c in collect_calls if "fetch" in c[0]]
        local_calls = [c for c in collect_calls if "ls-remote" not in c[0] and "fetch" not in c[0]]
        self.assertEqual(len(ls_calls), 2)
        self.assertEqual(len(fetch_calls), 1)
        self.assertGreaterEqual(len(local_calls), 4)
        expected_cred_args = [
            "-c", "credential.https://git.example.com.helper=",
            "-c", f"credential.https://git.example.com.helper={fake_helper}",
        ]
        for gcmd, gcwd, genv in (*ls_calls, *fetch_calls):
            assert genv is not None
            idx = gcmd.index("credential.https://git.example.com.helper=") - 1
            self.assertEqual(gcmd[idx : idx + 4], expected_cred_args)
            self.assertEqual(os.path.realpath(genv["HOME"]), os.path.realpath(gcwd or ""))
            self.assertNotEqual(os.path.realpath(genv["HOME"]), str(self.fake_home))
            self.assertEqual(genv.get("GIT_CONFIG_GLOBAL"), os.devnull)
            self.assertEqual(genv.get("GH_CONFIG_DIR"), gh_cfg_dir)
            self.assertNotIn("CURSOR_API_KEY", genv)
            self.assertNotIn("GH_TOKEN", genv)
        for gcmd, _, genv in local_calls:
            assert genv is not None
            self.assertFalse(any("credential." in a for a in gcmd), gcmd)
            self.assertNotIn(str(fake_helper), " ".join(gcmd))
            self.assertNotIn("GH_CONFIG_DIR", genv)

        # Helper path must never appear in ledger, cursor_meta, or CollectResult.
        raw_ledger = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        meta_text = (Path(self.state) / "cursor_meta" / "impl-1" / "impl-1" / "attempt-1.json").read_text(encoding="utf-8")
        self.assertNotIn(str(fake_helper), raw_ledger)
        self.assertNotIn(str(fake_helper), meta_text)
        self.assertNotIn(str(fake_helper), repr(cres))

        # Negative samples: host mismatch and control-char env_passthrough fail closed without running git.
        self._configure_cursor_env(
            push_url="https://other.example.com/example/synth-repo.git",
            push_credential=cred_cfg,
        )
        called_mismatch: List[List[str]] = []
        ledger_bad = Ledger(str(self.root / "state_bad_cred"))
        ex_mis = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="impl-mis", task_id="impl-mis"), placement="cursor_cloud",
            ledger=ledger_bad, handover={"node": "impl-mis", "data_level": "normal"},
            config_dir=self.config_dir, git_runner=lambda cmd, **kw: called_mismatch.append(list(cmd)),
            now=1700000000.0,
        )
        self.assertEqual((ex_mis.status, ex_mis.reason), ("rejected", "push_credential_host_mismatch"))
        self.assertEqual(called_mismatch, [])
        self._configure_cursor_env(push_url=private_url, push_credential=cred_cfg)
        ledger_mis2 = Ledger(str(self.root / "state_mis_collect"))
        ex_ok_sub = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="impl-mc", task_id="impl-mc"), placement="cursor_cloud",
            ledger=ledger_mis2, handover={"node": "impl-mc", "data_level": "normal"},
            config_dir=self.config_dir, git_runner=precheck_git, now=1700000000.0,
        )
        self.assertEqual(ex_ok_sub.status, "submitted")
        self._configure_cursor_env(
            push_url="https://other.example.com/example/synth-repo.git",
            push_credential=cred_cfg,
        )
        cres_mis2 = cursor_cloud.collect_cursor_cloud(
            ex_ok_sub, ledger=ledger_mis2, config_dir=self.config_dir,
            git_runner=lambda cmd, **kw: called_mismatch.append(list(cmd)),
            now=1700000020.0, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres_mis2.outcome, cres_mis2.reason), ("refused", "push_credential_host_mismatch"))
        self.assertEqual(called_mismatch, [])

        self._configure_cursor_env(push_url=private_url, push_credential=cred_cfg)
        with patch.dict(os.environ, {"GH_CONFIG_DIR": "bad\nvalue"}, clear=False):
            ex_ctl = cursor_cloud.execute_cursor_cloud(
                self._make_record(node_id="impl-ctl", task_id="impl-ctl"), placement="cursor_cloud",
                ledger=ledger_bad, handover={"node": "impl-ctl", "data_level": "normal"},
                config_dir=self.config_dir, git_runner=lambda cmd, **kw: called_mismatch.append(list(cmd)),
                now=1700000000.0,
            )
        self.assertEqual((ex_ctl.status, ex_ctl.reason), ("rejected", "invalid_push_credential"))
        self.assertEqual(called_mismatch, [])

    def test_collect_rejects_symlink_gitlink_typechange_and_empty_change(self) -> None:
        # 1. Symlink added under owned directory pointing outside it -> cursor_link_entry.
        # 2. Mode/type change replacing owned regular file with symlink -> cursor_link_entry.
        # 3. Gitlink/submodule entry (160000) under owned directory -> cursor_link_entry.
        # 4. Empty commit on implement node -> cursor_empty_change.
        cases = (
            ("symlink_add", ["src/**"], dict(symlinks={"src/escape_link": "/etc/passwd"}), "cursor_link_entry"),
            ("typechange_to_symlink", ["src/app.py"], dict(typechange_symlink=("src/app.py", "/etc/passwd")), "cursor_link_entry"),
            ("gitlink_160000", ["src/**"], dict(gitlinks={"src/submod": _SHA_A}), "cursor_link_entry"),
            ("empty_commit_implement", ["src/app.py"], dict(empty=True), "cursor_empty_change"),
        )
        for label, owned, push_kw, expected_reason in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
                self._prepare_cursor_routed_node(owned_files=owned)
                self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
                self._make_clone_and_push("workro/impl-1", tag=label, **push_kw)
                seen_diffs: List[List[str]] = []

                def spy_git(cmd, cwd=None, env=None, timeout=None):
                    if "diff" in cmd:
                        seen_diffs.append(list(cmd))
                    return accept.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

                _, mono, slp = self._fake_clock(10.0)
                with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
                    "workro.cursor_cloud.time.monotonic", side_effect=mono
                ):
                    rc, rows, _ = self.invoke("collect", "impl-1", runner=spy_git)
                self.assertEqual(
                    (rc, rows[0]["outcome"], rows[0]["status"], rows[0]["retryable"], rows[0]["commit"], rows[0]["reason"]),
                    (1, "failed", "failed", False, None, expected_reason),
                )
                self.assertEqual(len(seen_diffs), 1)
                self.assertIn("--raw", seen_diffs[0])
                self.assertIn("-z", seen_diffs[0])
                self.assertIn("--no-renames", seen_diffs[0])
                self.assertNotIn("--name-only", seen_diffs[0])
                self.assertEqual(list((Path(self.state) / "cursor_scratch").iterdir()), [])

        # Contrast: empty commit on a review node (node_type="review") is permitted.
        self.tearDown()
        self.setUp()
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        ledger = Ledger(self.state)
        ex_rev = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="rev-1", task_id="rev-1", node_type="review", owned_files=()),
            placement="cursor_cloud", ledger=ledger,
            handover={"node": "rev-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000000.0,
        )
        self.assertEqual(ex_rev.status, "submitted")
        rev_sha = self._make_clone_and_push("workro/rev-1", empty=True, tag="rev_empty")
        _, mono, slp = self._fake_clock(10.0)
        cres_rev = cursor_cloud.collect_cursor_cloud(
            ex_rev, ledger=ledger, config_dir=self.config_dir, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres_rev.outcome, cres_rev.commit, cres_rev.reason), ("pushed", rev_sha, "pushed"))

    def test_collect_case_sensitive_owned_files(self) -> None:
        # Owned src/c.py (or src/**) must reject Src/c.py and src/C.py via exact case-sensitive match,
        # while accepting exact-case src/c.py (index_blobs works identically on case-insensitive macOS APFS).
        for label, owned, path, expect_ok in (
            ("dir_case_mismatch", ["src/c.py"], "Src/c.py", False),
            ("file_case_mismatch", ["src/c.py"], "src/C.py", False),
            ("glob_dir_case_mismatch", ["src/**"], "Src/c.py", False),
            ("exact_case_match", ["src/c.py"], "src/c.py", True),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
                self._prepare_cursor_routed_node(owned_files=owned)
                self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
                sha = self._make_clone_and_push("workro/impl-1", index_blobs={path: "x = 1\n"}, tag=label)
                _, mono, slp = self._fake_clock(10.0)
                with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
                    "workro.cursor_cloud.time.monotonic", side_effect=mono
                ):
                    rc, rows, _ = self.invoke("collect", "impl-1")
                if expect_ok:
                    self.assertEqual((rc, rows[0]["outcome"], rows[0]["commit"]), (0, "pushed", sha))
                else:
                    self.assertEqual(
                        (rc, rows[0]["outcome"], rows[0]["status"], rows[0]["retryable"], rows[0]["commit"], rows[0]["reason"]),
                        (1, "failed", "failed", False, None, "cursor_out_of_scope"),
                    )

    def test_collect_bounds_fetch_fsck_and_blobless_filter(self) -> None:
        self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")
        self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
        self._prepare_cursor_routed_node(owned_files=["src/app.py"])
        self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
        good_sha = self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('blobless')\n"}, tag="blobless")
        fetch_cmds: List[List[str]] = []
        blob_lines_after_fetch: List[str] = []

        def spy_real_git(cmd, cwd=None, env=None, timeout=None):
            res = accept.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            if "fetch" in cmd:
                fetch_cmds.append(list(cmd))
                bare_dir = cmd[cmd.index("-C") + 1]
                objs = subprocess.check_output(
                    ["git", "-C", bare_dir, "rev-list", "--all", "--objects", "--missing=allow-any"],
                    env=env, text=True,
                )
                blob_lines_after_fetch.extend(ln for ln in objs.splitlines() if "app.py" in ln)
            return res

        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            rc, rows, _ = self.invoke("collect", "impl-1", runner=spy_real_git)
        self.assertEqual((rc, rows[0]["outcome"], rows[0]["commit"]), (0, "pushed", good_sha))
        self.assertEqual(len(fetch_cmds), 1)
        fcmd = fetch_cmds[0]
        fetch_idx = fcmd.index("fetch")
        self.assertIn("transfer.fsckObjects=true", fcmd[:fetch_idx])
        self.assertEqual(fcmd[fcmd.index("transfer.fsckObjects=true") - 1], "-c")
        self.assertIn("--filter=blob:none", fcmd[fetch_idx + 1 :])
        self.assertEqual(blob_lines_after_fetch, [], "blobless fetch must not download file blobs")

    def test_collect_rejects_forbidden_git_config_under_double_star_owned(self) -> None:
        # Kills surviving mutation where accept._is_forbidden_git_config_path(p) is removed when owned_files uses **.
        for label, owned, forbidden_path in (
            ("gitattributes_under_dir_glob", ["src/**"], "src/.gitattributes"),
            ("gitmodules_nested_double_star", ["src/**"], "src/sub/.gitmodules"),
            ("lfsconfig_root_double_star", ["**"], "src/.lfsconfig"),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._configure_cursor_env(wait_timeout_s=60, poll_s=1)
                self._prepare_cursor_routed_node(owned_files=owned)
                self.assertEqual(self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))[0], 0)
                self._make_clone_and_push("workro/impl-1", files={forbidden_path: "*.py filter=evil\n"}, tag=label)
                _, mono, slp = self._fake_clock(10.0)
                with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
                    "workro.cursor_cloud.time.monotonic", side_effect=mono
                ):
                    rc, rows, _ = self.invoke("collect", "impl-1")
                self.assertEqual(
                    (rc, rows[0]["outcome"], rows[0]["status"], rows[0]["retryable"], rows[0]["commit"], rows[0]["reason"]),
                    (1, "failed", "failed", False, None, "cursor_out_of_scope"),
                )
                self.assertEqual(list((Path(self.state) / "cursor_scratch").iterdir()), [])

    def _start_fake_cursor_http(self, status_code: int, payload: Any):
        body = (
            payload
            if isinstance(payload, bytes)
            else (payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8"))
        )

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length:
                    self.rfile.read(length)
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def _close() -> None:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

        self.addCleanup(_close)
        return httpd.server_address[1]

    def _make_real_cursor_dispatch_copy(self, port: int, *, synth_key: str, tag: str) -> Path:
        repo_root = Path(__file__).resolve().parents[1]
        vendor_root = repo_root / "vendor" / "legacy"
        layout = self.root / f"cursor_layout_{tag}"
        cloud = layout / "scripts" / "cloud"
        lib = layout / "scripts" / "lib"
        legion = layout / "scripts" / "legion"
        for d in (cloud, lib, legion):
            d.mkdir(parents=True, exist_ok=True)
        key_file = layout / "cursor-api-key"
        key_file.write_text(synth_key + "\n", encoding="utf-8")
        key_file.chmod(0o600)
        policy_file = layout / "policy.json"
        lane_file = layout / "lane.md"
        policy_file.write_text(json.dumps({self.REPO: {"local_only": False}}) + "\n", encoding="utf-8")
        lane_file.write_text(f"|{self.REPO}|\n", encoding="utf-8")
        fake_git = layout / "fake-git.sh"
        fake_git.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = ls-remote ]; then\n'
            "  printf 'ref: refs/heads/main\\tHEAD\\n'\n"
            f"  printf '{self.base_sha}\\trefs/heads/main\\n'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o700)
        refs_dir = layout / "refs"
        refs_dir.mkdir(parents=True, exist_ok=True)
        text = (vendor_root / "scripts" / "cloud" / "cursor-dispatch.sh").read_text(encoding="utf-8")
        for old, new in (
            ('C_API_BASE="https://api.cursor.com"', f'C_API_BASE="http://127.0.0.1:{port}"'),
            ('C_API_SCHEME="https"', 'C_API_SCHEME="http"'),
            ('C_API_HOST="api.cursor.com"', 'C_API_HOST="127.0.0.1"'),
            ('C_GIT="git"', f'C_GIT="{fake_git}"'),
            ('C_KEY_FILE="${WORKRO_CURSOR_API_KEY_FILE:-}"', f'C_KEY_FILE="{key_file}"'),
            ('C_REPO_POLICY="${WORKRO_REPO_POLICY:-}"', f'C_REPO_POLICY="{policy_file}"'),
            ('C_CLOUD_LANE="${WORKRO_CLOUD_LANE_FILE:-}"', f'C_CLOUD_LANE="{lane_file}"'),
            ('REFS_DIR=".claude-state/cloud"', f'REFS_DIR="{refs_dir}"'),
        ):
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        script = cloud / "cursor-dispatch.sh"
        script.write_text(text, encoding="utf-8")
        script.chmod(0o700)
        shutil.copyfile(vendor_root / "scripts" / "cloud" / "prompt-tail.md", cloud / "prompt-tail.md")
        shutil.copyfile(vendor_root / "scripts" / "lib" / "egress-gate.sh", lib / "egress-gate.sh")
        shutil.copyfile(vendor_root / "scripts" / "legion" / "policy.sh", legion / "policy.sh")
        return script

    def test_cursor_dispatch_http_error_emits_and_stores_status_and_validated_code_only(self) -> None:
        synth_key = "synth-cursor-key-0400-not-real"
        userinfo_url = "https://alice:pa(ss)99" + "@" + "git.example.com:8443/owner/repo.git"
        prompt_f = self.root / "p400.md"
        prompt_f.write_text(f"{cursor_cloud.DEFAULT_SAMPLE_LINE}\nGoal: fix rework base\n", encoding="utf-8")
        run_env = {"PATH": os.environ["PATH"], "HOME": str(self.fake_home), "TMPDIR": str(self.root), "LC_ALL": "C"}

        def _run_direct(script: Path, task_name: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [
                    str(script), "--repo", self.REPO, "--task", task_name,
                    "--prompt-file", str(prompt_f), "--model", "composer-2.5", "--base", "main",
                ],
                cwd=str(self.root), env=run_env, capture_output=True, text=True, timeout=30, check=False,
            )

        # 1. Valid codes pass into both script stderr and stored ledger reason; zero message/details/detail/
        #    error_description/URL/userinfo text reaches stderr or ledger, and remote_dispatch._scrub_stderr_tail
        #    never runs on provider HTTP failure output.
        code64 = "a" * 64
        valid_cases = (
            (
                "flat_invalid_argument", 400,
                {
                    "error": "Error",
                    "code": "invalid_argument",
                    "message": f"source.ref 799f0ab is not a branch url={userinfo_url} key={synth_key}",
                    "details": [{"field": "source.ref", "message": "nested_detail_secret_1"}],
                    "detail": "top_detail_secret_2",
                    "error_description": "err_desc_secret_3",
                },
                10, "before_submit_point", "cursor_cloud_refused: HTTP 400 invalid_argument", "HTTP 400 invalid_argument",
            ),
            (
                "nested_punct_and_64_chars", 400,
                {"error": {"code": code64, "message": f"msg_should_never_leak {userinfo_url}"}},
                10, "before_submit_point", f"cursor_cloud_refused: HTTP 400 {code64}", f"HTTP 400 {code64}",
            ),
            (
                "dotted_dashed_code", 400,
                {"error": {"code": "err.v1_2-bad", "message": "billing usage note on source.ref"}},
                10, "before_submit_point", "cursor_cloud_refused: HTTP 400 err.v1_2-bad", "HTTP 400 err.v1_2-bad",
            ),
            (
                "quota_code_400", 400,
                {"error": {"code": "insufficient_quota", "message": f"limit reached {userinfo_url}"}},
                10, "before_submit_point", "cursor_cloud_refused: HTTP 400 insufficient_quota", "HTTP 400 insufficient_quota",
            ),
            (
                "auth_401_with_usage_msg", 401,
                {"error": {"code": "unauthorized", "message": f"usage denied {userinfo_url}"}},
                10, "before_submit_point", "cursor_cloud_refused: HTTP 401 unauthorized", "HTTP 401 unauthorized",
            ),
            (
                "rate_limit_429", 429,
                {"error": {"code": "rate_limit_exceeded", "message": f"slow down {userinfo_url}"}},
                8, "backpressure", "cursor_cloud_rate_limit: HTTP 429 rate_limit_exceeded", "HTTP 429 rate_limit_exceeded",
            ),
        )
        leaked_parts = (
            "source.ref 799f0ab", "nested_detail_secret_1", "top_detail_secret_2", "err_desc_secret_3",
            "msg_should_never_leak", "billing usage note", "limit reached", "usage denied", "slow down",
            userinfo_url, "alice", "pa(ss)99", "git.example.com", synth_key,
        )
        for idx, (tag, http_status, payload, exp_rc, exp_status, exp_reason, exp_stderr_tok) in enumerate(valid_cases):
            with self.subTest(case=tag):
                port = self._start_fake_cursor_http(http_status, payload)
                script = self._make_real_cursor_dispatch_copy(port, synth_key=synth_key, tag=f"v_{tag}")
                proc = _run_direct(script, f"t-v-{idx}")
                self.assertEqual(proc.returncode, exp_rc, proc.stderr)
                self.assertIn(exp_stderr_tok, proc.stderr)
                for bad in leaked_parts:
                    self.assertNotIn(bad, proc.stdout)
                    self.assertNotIn(bad, proc.stderr)

                self._configure_cursor_env(dispatch_script=str(script), base="main")
                ledger_v = Ledger(str(self.root / f"state_v_{tag}"))
                with patch.object(
                    remote_dispatch, "_scrub_stderr_tail",
                    side_effect=AssertionError("second scrub must not run on provider HTTP failure"),
                ):
                    res = cursor_cloud.execute_cursor_cloud(
                        self._make_record(node_id=f"nv-{idx}", task_id=f"tv-{idx}"),
                        placement="cursor_cloud", ledger=ledger_v,
                        handover={"node": f"nv-{idx}", "data_level": "normal"},
                        config_dir=self.config_dir, now=1700000000.0 + idx,
                    )
                self.assertEqual((res.status, res.exit_code, res.reason), (exp_status, exp_rc, exp_reason))
                events_v = ledger_v.read_events()
                for ev in events_v:
                    self.assertEqual(validate_event(ev), ev)
                if exp_status == "unknown_submitted":
                    unks = [ev for ev in events_v if ev["type"] == "unknown_submitted"]
                    self.assertEqual([ev["reason"] for ev in unks], [exp_reason])
                else:
                    recs = [ev for ev in events_v if ev["type"] == "receipt"]
                    self.assertEqual([ev["reason"] for ev in recs], [f"before_submit_point:{exp_reason}"])
                raw_ledger_v = (Path(ledger_v.state_dir) / "ledger.jsonl").read_text(encoding="utf-8")
                for bad in leaked_parts:
                    self.assertNotIn(bad, raw_ledger_v)

        # 2. Invalid codes (space, U+0085, slash, 65 chars, missing/generic "Error" with usage word,
        #    and raw non-JSON body with URL+userinfo) all become "unknown" in stderr and ledger;
        #    plain 400 whose message contains "usage" still exits 5 (classification by status and code only).
        invalid_cases = (
            ("space_inside", {"error": {"code": "invalid argument", "message": f"bad {userinfo_url}"}}),
            ("u0085_inside", {"error": {"code": "bad\u0085code", "message": f"bad {userinfo_url}"}}),
            ("slash", {"error": {"code": "bad/code", "message": f"bad {userinfo_url}"}}),
            ("len_65", {"error": {"code": "a" * 65, "message": f"bad {userinfo_url}"}}),
            ("usage_word_in_msg_no_code", {"error": "Error", "message": f"usage of raw sha {userinfo_url}"}),
            ("non_json_url_body", f"error at {userinfo_url} usage quota secret_plain_body"),
        )
        for idx, (tag, payload) in enumerate(invalid_cases):
            with self.subTest(case=tag):
                port = self._start_fake_cursor_http(400, payload)
                script = self._make_real_cursor_dispatch_copy(port, synth_key=synth_key, tag=f"inv_{tag}")
                proc = _run_direct(script, f"t-i-{idx}")
                is_clear = isinstance(payload, dict)
                exp_rc = 10 if is_clear else 5
                exp_st = "before_submit_point" if is_clear else "unknown_submitted"
                exp_rsn = "cursor_cloud_refused: HTTP 400 unknown" if is_clear else "cursor_cloud_http: HTTP 400 unknown"
                self.assertEqual(proc.returncode, exp_rc, proc.stderr)
                err_lines = [ln for ln in proc.stderr.splitlines() if "接口返回 HTTP " in ln]
                self.assertEqual(err_lines, ["接口返回 HTTP 400 unknown"], proc.stderr)
                for bad in (userinfo_url, "alice", "pa(ss)99", "git.example.com", "secret_plain_body", "usage of raw sha", "a" * 65, "bad/code", "\u0085"):
                    self.assertNotIn(bad, proc.stderr)
                    self.assertNotIn(bad, proc.stdout)

                self._configure_cursor_env(dispatch_script=str(script), base="main")
                ledger_i = Ledger(str(self.root / f"state_inv_{tag}"))
                res = cursor_cloud.execute_cursor_cloud(
                    self._make_record(node_id=f"ni-{idx}", task_id=f"ti-{idx}"),
                    placement="cursor_cloud", ledger=ledger_i,
                    handover={"node": f"ni-{idx}", "data_level": "normal"},
                    config_dir=self.config_dir, now=1700000100.0 + idx,
                )
                self.assertEqual((res.status, res.exit_code, res.reason), (exp_st, exp_rc, exp_rsn))
                if is_clear:
                    recs_i = [ev for ev in ledger_i.read_events() if ev["type"] == "receipt"]
                    self.assertEqual([ev["reason"] for ev in recs_i], [f"before_submit_point:{exp_rsn}"])
                else:
                    unks = [ev for ev in ledger_i.read_events() if ev["type"] == "unknown_submitted"]
                    self.assertEqual([ev["reason"] for ev in unks], [exp_rsn])
                raw_ledger_i = (Path(ledger_i.state_dir) / "ledger.jsonl").read_text(encoding="utf-8")
                for bad in (userinfo_url, "alice", "pa(ss)99", "git.example.com", "secret_plain_body", "usage of raw sha", "a" * 65, "bad/code", "\u0085"):
                    self.assertNotIn(bad, raw_ledger_i)

        # 3. 400 whose code is a quota code followed by a newline: exits 10 (clear refusal with quota stderr line),
        #    and prints the stripped code if it matches [A-Za-z0-9_.-]{1,64}, else "unknown".
        for idx, (tag, raw_qcode, exp_out_code) in enumerate((
            ("quota_newline_valid", "insufficient_quota\n", "insufficient_quota"),
            ("quota_newline_unmatched", "insufficient_quota/tier1\n", "unknown"),
        )):
            with self.subTest(case=tag):
                port_q = self._start_fake_cursor_http(400, {"error": {"code": raw_qcode, "message": f"quota msg {userinfo_url}"}})
                script_q = self._make_real_cursor_dispatch_copy(port_q, synth_key=synth_key, tag=tag)
                proc_q = _run_direct(script_q, f"t-qn-{idx}")
                self.assertEqual(proc_q.returncode, 10, proc_q.stderr)
                self.assertIn(f"HTTP 400 {exp_out_code}）", proc_q.stderr)
                for bad in (userinfo_url, "alice", "pa(ss)99", "git.example.com", "quota msg", "tier1"):
                    self.assertNotIn(bad, proc_q.stderr)
                    self.assertNotIn(bad, proc_q.stdout)

                self._configure_cursor_env(dispatch_script=str(script_q), base="main")
                ledger_q = Ledger(str(self.root / f"state_{tag}"))
                res_q = cursor_cloud.execute_cursor_cloud(
                    self._make_record(node_id=f"nq-{idx}", task_id=f"tq-{idx}"),
                    placement="cursor_cloud", ledger=ledger_q,
                    handover={"node": f"nq-{idx}", "data_level": "normal"},
                    config_dir=self.config_dir, now=1700000150.0 + idx,
                )
                exp_q_reason = f"cursor_cloud_refused: HTTP 400 {exp_out_code}"
                self.assertEqual((res_q.status, res_q.exit_code, res_q.reason), ("before_submit_point", 10, exp_q_reason))
                recs_q = [ev for ev in ledger_q.read_events() if ev["type"] == "receipt"]
                self.assertEqual([ev["reason"] for ev in recs_q], [f"before_submit_point:{exp_q_reason}"])

        # 4. Raised URLError whose reason contains a URL with userinfo: exit 9 with fixed diagnostic only;
        #    neither script stderr nor stored ledger reason contains any part of the exception or URL/userinfo.
        script_net = self._make_real_cursor_dispatch_copy(1, synth_key=synth_key, tag="urlerror_userinfo")
        net_src = script_net.read_text(encoding="utf-8")
        needle = "        with opener.open(req, timeout=120) as resp:"
        self.assertIn(needle, net_src)
        script_net.write_text(
            net_src.replace(
                needle,
                f"        raise urllib.error.URLError('connect failed via ' + {userinfo_url!r})\n" + needle,
                1,
            ),
            encoding="utf-8",
        )
        proc_net = _run_direct(script_net, "t-urlerr")
        self.assertEqual(proc_net.returncode, 9, proc_net.stderr)
        net_lines = [ln for ln in proc_net.stderr.splitlines() if ln.strip()]
        self.assertEqual(net_lines[-1], "网络错误", proc_net.stderr)
        net_forbidden = (userinfo_url, "alice", "pa(ss)99", "git.example.com", "8443", "connect failed", "owner/repo")
        for bad in net_forbidden:
            self.assertNotIn(bad, proc_net.stdout)
            self.assertNotIn(bad, proc_net.stderr)

        self._configure_cursor_env(dispatch_script=str(script_net), base="main")
        ledger_net = Ledger(str(self.root / "state_urlerror"))
        with patch.object(
            remote_dispatch, "_scrub_stderr_tail",
            side_effect=AssertionError("exit 9 must record fixed reason without scrubbing stderr"),
        ):
            res_net = cursor_cloud.execute_cursor_cloud(
                self._make_record(node_id="nnet-1", task_id="tnet-1"),
                placement="cursor_cloud", ledger=ledger_net,
                handover={"node": "nnet-1", "data_level": "normal"},
                config_dir=self.config_dir, now=1700000180.0,
            )
        self.assertEqual((res_net.status, res_net.exit_code, res_net.reason), ("unknown_submitted", 9, "cursor_cloud_network"))
        unks_net = [ev for ev in ledger_net.read_events() if ev["type"] == "unknown_submitted"]
        self.assertEqual([ev["reason"] for ev in unks_net], ["cursor_cloud_network"])
        raw_ledger_net = (Path(ledger_net.state_dir) / "ledger.jsonl").read_text(encoding="utf-8")
        for bad in net_forbidden:
            self.assertNotIn(bad, raw_ledger_net)

        # Even if a script emits stderr containing URL+userinfo on exit 9, cursor_cloud records fixed reason only.
        ledger_net2 = Ledger(str(self.root / "state_urlerror_runner"))
        with patch.object(
            remote_dispatch, "_scrub_stderr_tail",
            side_effect=AssertionError("exit 9 must never pass stderr to scrubber"),
        ):
            res_net2 = cursor_cloud.execute_cursor_cloud(
                self._make_record(node_id="nnet-2", task_id="tnet-2"),
                placement="cursor_cloud", ledger=ledger_net2,
                handover={"node": "nnet-2", "data_level": "normal"},
                config_dir=self.config_dir, now=1700000190.0,
                runner=lambda *a, **kw: exec_local.CommandResult(9, "", f"connect failed via {userinfo_url} noisy_tail"),
            )
        self.assertEqual((res_net2.status, res_net2.exit_code, res_net2.reason), ("unknown_submitted", 9, "cursor_cloud_network"))
        raw_ledger_net2 = (Path(ledger_net2.state_dir) / "ledger.jsonl").read_text(encoding="utf-8")
        for bad in (*net_forbidden, "noisy_tail"):
            self.assertNotIn(bad, raw_ledger_net2)

    def _setup_attempt1_rejected_for_rework(self, *, base_cfg: Optional[str] = "main") -> str:
        """Complete attempt 1 via CLI, push a real commit to workro/impl-1, collect, and reject for rework."""
        self._configure_cursor_env(base=base_cfg, wait_timeout_s=60, poll_s=1)
        self._prepare_cursor_routed_node(owned_files=["src/app.py"])
        code, rows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(code, 0, rows)
        tip1 = self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('attempt 1')\n"}, tag="att1")
        _, mono, slp = self._fake_clock(10.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
            "workro.cursor_cloud.time.monotonic", side_effect=mono
        ):
            cc, crows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((cc, crows[0]["outcome"], crows[0]["commit"]), (0, "pushed", tip1))
        ledger = Ledger(self.state)
        sub1 = [ev for ev in ledger.read_events() if ev["type"] == "submit" and ev["node"] == "impl-1"][-1]
        vpath = Path(self.state) / "verdicts" / "rev-1.verdict.json"
        vpath.parent.mkdir(parents=True, exist_ok=True)
        vpath.write_text(json.dumps({"verdict": "reject: fix edge case"}), encoding="utf-8")
        workro_dispatch.reject_for_rework(ledger, "impl-1", sub1, tip1, str(vpath), "rev-1")
        ncode, nrows, _ = self.invoke("next")
        self.assertEqual((ncode, nrows[0]["claimable"], nrows[0]["node"], nrows[0]["attempt"]), (0, True, "impl-1", 2))
        with patch("workro.cli.readings.snapshot", return_value=self._cursor_snapshot()):
            rcode, rrows, _ = self.invoke("route", "impl-1")
        self.assertEqual((rcode, rrows[0]["decision"]["placement"]), (0, "cursor_cloud"))
        return tip1

    def test_rework_dispatch_passes_branch_name_and_verifies_tip_and_empty_commits(self) -> None:
        proc_cwd = os.path.realpath(os.getcwd())

        # Attempt 1 behaviour unchanged when cfg["base"] is None: passes main's tip SHA directly.
        self._configure_cursor_env(base=None, wait_timeout_s=60, poll_s=1)
        self._prepare_cursor_routed_node(owned_files=["src/app.py"])
        c1, r1, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual((c1, r1[0]["status"]), (0, "submitted"))
        att1_argv = _parse_call_log(self.fake_log)[-1]["argv"]
        self.assertEqual(att1_argv[att1_argv.index("--base") + 1], self.base_sha)

        # Case 1 (tip == receipt) and Case 2 (tip descends via 1 or 2 empty commits with identical tree id).
        for label, extra_empty_commits in (("tip_equals_receipt", 0), ("one_empty_extra_commit", 1), ("two_empty_extra_commits", 2)):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
                parent = tip1
                for idx in range(extra_empty_commits):
                    parent = self._make_clone_and_push(
                        "workro/impl-1", empty=True, parent_ref=parent, tag=f"{label}_{idx}"
                    )
                if extra_empty_commits:
                    self.assertNotEqual(parent, tip1)

                observed_git_cwds: List[str] = []
                orig_invoke = accept._invoke_runner

                def spy_invoke(fn, argv, *, cwd=None, env=None, timeout=None):
                    if argv and argv[0] == "git":
                        observed_git_cwds.append(os.path.realpath(cwd or ""))
                    return orig_invoke(fn, argv, cwd=cwd, env=env, timeout=timeout)

                with patch("workro.accept._invoke_runner", side_effect=spy_invoke):
                    dcode, drows, _ = self.invoke(
                        "dispatch", "impl-1",
                        "--spec-file", str(self.spec_file),
                        "--base-sha", tip1,
                        "--branch", "workro/impl-1-attempt-2",
                    )
                self.assertEqual(dcode, 0, drows)
                self.assertEqual((drows[0]["status"], drows[0]["branch"]), ("submitted", "workro/impl-1-attempt-2"))
                calls = _parse_call_log(self.fake_log)
                self.assertEqual(len(calls), 2)
                rework_argv = calls[1]["argv"]
                self.assertEqual(rework_argv[rework_argv.index("--task") + 1], "impl-1-attempt-2")
                self.assertEqual(rework_argv[rework_argv.index("--base") + 1], "workro/impl-1")
                self.assertNotEqual(rework_argv[rework_argv.index("--base") + 1], parent)

                # Git never ran in the registered repo or process cwd, and scratch bare repo was cleaned up.
                self.assertGreaterEqual(len(observed_git_cwds), 4)
                for real_cwd in observed_git_cwds:
                    self.assertNotEqual(real_cwd, str(self.repo_dir))
                    self.assertNotEqual(real_cwd, proc_cwd)
                    self.assertFalse(Path(real_cwd).is_relative_to(self.repo_dir))
                scratch_dir = Path(self.state) / "cursor_scratch"
                self.assertEqual(list(scratch_dir.iterdir()) if scratch_dir.exists() else [], [])

                # Collect on attempt 2 succeeds when rework builds on the remote tip (even after empty extra commits).
                tip2 = self._make_clone_and_push(
                    "workro/impl-1-attempt-2",
                    files={"src/app.py": f"print('attempt 2 {label}')\n"},
                    parent_ref=parent,
                    tag=f"att2_{label}",
                )
                _, mono, slp = self._fake_clock(20.0)
                with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch(
                    "workro.cursor_cloud.time.monotonic", side_effect=mono
                ):
                    cc2, cr2, _ = self.invoke("collect", "impl-1")
                self.assertEqual((cc2, cr2[0]["outcome"], cr2[0]["commit"], cr2[0]["branch"]), (0, "pushed", tip2, "workro/impl-1-attempt-2"))

    def test_rework_dispatch_refuses_moved_nonempty_revert_merge_and_fetch_failure(self) -> None:
        proc_cwd = os.path.realpath(os.getcwd())

        def _mutate_nonempty(tip1: str) -> None:
            self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('sneaky')\n"}, parent_ref=tip1, tag="nonempty")

        def _mutate_nonempty_then_revert(tip1: str) -> None:
            mid = self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('sneaky')\n"}, parent_ref=tip1, tag="mid_bad")
            self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('attempt 1')\n"}, parent_ref=mid, tag="reverted_tree")

        def _mutate_diverged(tip1: str) -> None:
            self._make_clone_and_push("workro/impl-1", files={"src/app.py": "print('force pushed')\n"}, parent_ref=self.base_sha, tag="diverged")

        def _mutate_rollback(tip1: str) -> None:
            self.git(self.bare_remote, "update-ref", "refs/heads/workro/impl-1", self.base_sha)

        def _mutate_deleted(tip1: str) -> None:
            self.git(self.bare_remote, "update-ref", "-d", "refs/heads/workro/impl-1")

        def _mutate_merge_unrelated_ours(tip1: str) -> None:
            other = self._make_clone_and_push("other-unrelated", files={"outside.py": "x = 1\n"}, parent_ref=self.base_sha, tag="unrelated")
            work = self.root / "work_merge_ours"
            self.git(self.root, "clone", "-q", str(self.bare_remote), str(work))
            self.git(work, "fetch", "-q", "origin", tip1, other)
            self.git(work, "checkout", "-q", "-B", "tmp-ours", tip1)
            tree_id = self.git(work, "rev-parse", f"{tip1}^{{tree}}").strip()
            merge_sha = subprocess.check_output(
                ["git", "-C", str(work), "commit-tree", tree_id, "-p", tip1, "-p", other, "-m", "merge ours"],
                env={
                    **os.environ,
                    "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a" + "@" + "example.invalid",
                    "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a" + "@" + "example.invalid",
                },
            ).decode().strip()
            self.git(work, "push", "-q", "-f", str(self.bare_remote), f"{merge_sha}:refs/heads/workro/impl-1")

        cases = (
            ("non_empty_extra_commit", _mutate_nonempty, None),
            ("non_empty_then_revert", _mutate_nonempty_then_revert, None),
            ("force_pushed_diverged_tip", _mutate_diverged, None),
            ("rolled_back_to_ancestor", _mutate_rollback, None),
            ("branch_deleted", _mutate_deleted, None),
            ("merge_unrelated_ours", _mutate_merge_unrelated_ours, None),
            ("ls_remote_failure", None, "ls-remote"),
            ("fetch_failure", None, "fetch"),
        )
        for label, mutator, fail_git_subcmd in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
                if mutator is not None:
                    mutator(tip1)
                before_ledger = self.ledger_bytes()
                calls_before = len(_parse_call_log(self.fake_log))
                observed_git_cwds: List[str] = []
                failed_reads: List[str] = []
                orig_invoke = accept._invoke_runner

                def spy_or_fail_invoke(fn, argv, *, cwd=None, env=None, timeout=None):
                    if argv and argv[0] == "git":
                        observed_git_cwds.append(os.path.realpath(cwd or ""))
                        if fail_git_subcmd is not None and fail_git_subcmd in argv:
                            failed_reads.append(fail_git_subcmd)
                            return exec_local.CommandResult(128, "", f"simulated {fail_git_subcmd} failure"), None
                    return orig_invoke(fn, argv, cwd=cwd, env=env, timeout=timeout)

                # A read that got no answer is tried three times; the pauses are set to zero here.
                with patch("workro.accept._invoke_runner", side_effect=spy_or_fail_invoke), patch.object(
                    cursor_cloud, "_PRE_SUBMIT_READ_PAUSES_S", (0.0, 0.0)
                ):
                    dcode, drows, _ = self.invoke(
                        "dispatch", "impl-1",
                        "--spec-file", str(self.spec_file),
                        "--base-sha", tip1,
                        "--branch", "workro/impl-1-attempt-2",
                    )
                self.assertEqual(dcode, 1, drows)
                self.assertEqual(
                    (drows[0]["dispatched"], drows[0]["status"], drows[0]["retryable"], drows[0]["slot_kept"], drows[0]["reason"]),
                    (False, "rejected", False, False, "rework_base_moved"),
                )
                self.assertEqual(failed_reads, [fail_git_subcmd] * 3 if fail_git_subcmd is not None else [])
                self.assertEqual(len(_parse_call_log(self.fake_log)), calls_before)
                self.assertEqual(self.ledger_bytes(), before_ledger)
                for real_cwd in observed_git_cwds:
                    self.assertNotEqual(real_cwd, str(self.repo_dir))
                    self.assertNotEqual(real_cwd, proc_cwd)
                    self.assertFalse(Path(real_cwd).is_relative_to(self.repo_dir))
                scratch_dir = Path(self.state) / "cursor_scratch"
                self.assertEqual(list(scratch_dir.iterdir()) if scratch_dir.exists() else [], [])

        # Without a ledger review_rework reject or completed receipt, attempt >= 2 must NOT enter the rework path
        # (no fallback to caller-supplied base_sha even when a matching workro/<task> branch exists on remote).
        self.tearDown()
        self.setUp()
        self._configure_cursor_env(base=None, wait_timeout_s=60, poll_s=1)
        caller_tip = self._make_clone_and_push("workro/no-ledger-rw", files={"src/app.py": "print('caller')\n"}, tag="no_ledger")
        empty_ledger = Ledger(str(self.root / "state_no_ledger_rw"))
        seen_git: List[List[str]] = []

        def spy_git_no_ledger(cmd, cwd=None, env=None, timeout=None):
            seen_git.append(list(cmd))
            return accept.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        res_no_rw = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="no-ledger-rw", task_id="no-ledger-rw", attempt_id=2, base_sha=caller_tip, fence=2),
            placement="cursor_cloud", ledger=empty_ledger,
            handover={"node": "no-ledger-rw", "data_level": "normal"},
            node={"base": caller_tip}, config_dir=self.config_dir,
            git_runner=spy_git_no_ledger, now=1700000150.0,
        )
        self.assertEqual((res_no_rw.status, res_no_rw.branch), ("submitted", "workro/no-ledger-rw-attempt-2"), res_no_rw)
        no_rw_argv = _parse_call_log(self.fake_log)[-1]["argv"]
        self.assertEqual(no_rw_argv[no_rw_argv.index("--base") + 1], caller_tip)
        self.assertNotEqual(no_rw_argv[no_rw_argv.index("--base") + 1], "workro/no-ledger-rw")
        self.assertFalse(any("workro/no-ledger-rw" in " ".join(c) for c in seen_git if "fetch" in c), seen_git)
        self.assertEqual([c[-1] for c in seen_git if "ls-remote" in c], ["refs/heads/workro/no-ledger-rw-attempt-2"])

        # Mismatched caller base_sha vs ledger review_rework reject commit refuses rework_base_moved.
        mismatch_ledger = Ledger(str(self.root / "state_mismatch_rej"))
        mismatch_ledger.append({
            "type": "reject", "node": "no-ledger-rw", "attempt": 1, "fence": 1,
            "reason": "review_rework", "commit": caller_tip, "sample_ref": "rev-1",
        })
        res_mis = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="no-ledger-rw", task_id="no-ledger-rw", attempt_id=2, base_sha=self.base_sha, fence=2),
            placement="cursor_cloud", ledger=mismatch_ledger,
            handover={"node": "no-ledger-rw", "data_level": "normal"},
            node={"base": self.base_sha}, config_dir=self.config_dir, now=1700000160.0,
        )
        self.assertEqual((res_mis.status, res_mis.submitted, res_mis.reason), ("rejected", False, "rework_base_moved"))

        # Same-tree non-descendant tip WITH receipt object present in bare repo refuses rework_base_moved (pins merge-base check),
        # and a same-tree merge pulling in a same-tree sibling refuses rework_base_moved (pins parent-in-set check).
        for label, is_merge_sibling in (("same_tree_non_descendant_with_receipt_present", False), ("same_tree_merge_with_same_tree_sibling", True)):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
                work = self.root / f"work_{label}"
                self.git(self.root, "clone", "-q", str(self.bare_remote), str(work))
                self.git(work, "fetch", "-q", "origin", tip1)
                tree_id = self.git(work, "rev-parse", f"{tip1}^{{tree}}").strip()
                env_git = {
                    **os.environ,
                    "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a" + "@" + "example.invalid",
                    "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a" + "@" + "example.invalid",
                }
                sibling_sha = subprocess.check_output(
                    ["git", "-C", str(work), "commit-tree", tree_id, "-p", self.base_sha, "-m", "sibling same tree"],
                    env=env_git,
                ).decode().strip()
                self.assertNotEqual(sibling_sha, tip1)
                self.git(work, "push", "-q", "-f", str(self.bare_remote), f"{tip1}:refs/heads/keep-receipt")
                if is_merge_sibling:
                    target_sha = subprocess.check_output(
                        ["git", "-C", str(work), "commit-tree", tree_id, "-p", tip1, "-p", sibling_sha, "-m", "merge same-tree sibling"],
                        env=env_git,
                    ).decode().strip()
                else:
                    target_sha = sibling_sha
                self.git(work, "push", "-q", "-f", str(self.bare_remote), f"{target_sha}:refs/heads/workro/impl-1")

                before_ledger = self.ledger_bytes()
                calls_before = len(_parse_call_log(self.fake_log))
                seen_subcmds: List[List[str]] = []
                orig_invoke = accept._invoke_runner

                def spy_present_invoke(fn, argv, *, cwd=None, env=None, timeout=None):
                    res_pair = orig_invoke(fn, argv, cwd=cwd, env=env, timeout=timeout)
                    if argv and argv[0] == "git":
                        seen_subcmds.append(list(argv))
                        if not is_merge_sibling and "fetch" in argv and "-C" in argv and res_pair[0] and res_pair[0].returncode == 0:
                            bare_dir = argv[argv.index("-C") + 1]
                            orig_invoke(None, ["git", "-C", bare_dir, "fetch", "-q", "--no-tags", str(self.bare_remote), "refs/heads/keep-receipt:refs/heads/keep-receipt"], cwd=cwd, env=env, timeout=timeout)
                    return res_pair

                with patch("workro.accept._invoke_runner", side_effect=spy_present_invoke):
                    dcode, drows, _ = self.invoke(
                        "dispatch", "impl-1",
                        "--spec-file", str(self.spec_file),
                        "--base-sha", tip1,
                        "--branch", "workro/impl-1-attempt-2",
                    )
                self.assertEqual(dcode, 1, drows)
                self.assertEqual((drows[0]["dispatched"], drows[0]["status"], drows[0]["reason"]), (False, "rejected", "rework_base_moved"))
                self.assertEqual(len(_parse_call_log(self.fake_log)), calls_before)
                self.assertEqual(self.ledger_bytes(), before_ledger)
                self.assertTrue(any("merge-base" in c for c in seen_subcmds), seen_subcmds)
                if not is_merge_sibling:
                    self.assertFalse(any("log" in c for c in seen_subcmds), seen_subcmds)
                else:
                    self.assertTrue(any("log" in c for c in seen_subcmds), seen_subcmds)

    def test_task_id_attempt_cap_48_chars_at_attempt_2_and_9(self) -> None:
        self._configure_cursor_env(base="main")
        max_rework_tid = "a" * (cursor_cloud.MAX_TASK_LEN - len("-attempt-2"))  # 38 chars -> 48 at attempt 2 & 9
        over_by_one_tid = "a" * (len(max_rework_tid) + 1)                       # 39 chars -> 49 at attempt 2 & 9
        max_att1_tid = "a" * cursor_cloud.MAX_TASK_LEN                          # 48 chars -> 58 at attempt 2 & 9

        # Max-length task id (38 chars) passes at attempt 2 and attempt 9, staying within 48 chars.
        tip_max = self._make_clone_and_push(f"workro/{max_rework_tid}", files={"src/app.py": "print('max')\n"}, tag="max38")
        for att in (2, 9):
            with self.subTest(case="max_fits", attempt=att):
                ledger = Ledger(str(self.root / f"state_cap_ok_{att}"))
                ledger.append({
                    "type": "submit", "node": max_rework_tid, "graph": max_rework_tid, "feature": max_rework_tid,
                    "node_type": "implement", "placement": "cursor_cloud", "lane": "cursor-cloud",
                    "agent": "cursor", "model": "composer-2.5", "effort": "high", "account": "acct-c1",
                    "family": "cursor", "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
                    "branch": f"workro/{max_rework_tid}", "sample_ref": "bc_att1", "state": "submitted",
                    "status": "submitted", "timestamp": 1700000001.0,
                })
                ledger.append({
                    "type": "receipt", "node": max_rework_tid, "graph": max_rework_tid, "feature": max_rework_tid,
                    "node_type": "implement", "placement": "cursor_cloud", "lane": "cursor-cloud",
                    "agent": "cursor", "model": "composer-2.5", "effort": "high", "account": "acct-c1",
                    "family": "cursor", "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
                    "branch": f"workro/{max_rework_tid}", "commit": tip_max, "sample_ref": "bc_att1",
                    "state": "completed", "status": "completed", "exit_code": 0, "timestamp": 1700000005.0,
                })
                ledger.append({
                    "type": "reject", "node": max_rework_tid, "attempt": 1, "fence": 1,
                    "reason": "review_rework", "commit": tip_max, "sample_ref": "rev-1",
                })
                res = cursor_cloud.execute_cursor_cloud(
                    self._make_record(node_id=max_rework_tid, task_id=max_rework_tid, attempt_id=att, base_sha=tip_max, fence=att),
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": max_rework_tid, "data_level": "normal"},
                    node={"base": tip_max},
                    config_dir=self.config_dir,
                    now=1700000200.0 + att,
                )
                expected_task = f"{max_rework_tid}-attempt-{att}"
                self.assertEqual(len(expected_task), 48)
                self.assertEqual((res.status, res.submitted, res.branch), ("submitted", True, f"workro/{expected_task}"), res)
                last_argv = _parse_call_log(self.fake_log)[-1]["argv"]
                self.assertEqual(last_argv[last_argv.index("--task") + 1], expected_task)
                self.assertEqual(last_argv[last_argv.index("--base") + 1], f"workro/{max_rework_tid}")

        # Attempt 1 with a 48-char task_id still fits and succeeds (attempt 1 unchanged).
        ledger_att1 = Ledger(str(self.root / "state_cap_att1_48"))
        res_att1 = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id=max_att1_tid, task_id=max_att1_tid, attempt_id=1),
            placement="cursor_cloud",
            ledger=ledger_att1,
            handover={"node": max_att1_tid, "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000250.0,
        )
        self.assertEqual((res_att1.status, res_att1.submitted, res_att1.branch), ("submitted", True, f"workro/{max_att1_tid}"), res_att1)

        # Over-length targets refuse cleanly before git or dispatch script runs (no unknown_submitted).
        over_cases = (
            ("over_by_one_att2", over_by_one_tid, 2),
            ("over_by_one_att9", over_by_one_tid, 9),
            ("max_att1_at_att2", max_att1_tid, 2),
            ("max_att1_at_att9", max_att1_tid, 9),
            ("max_rework_at_att10", max_rework_tid, 10),
        )
        for label, tid, att in over_cases:
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state_cap_over_{label}"))
                calls_before = len(_parse_call_log(self.fake_log))
                git_ran: List[List[str]] = []
                res = cursor_cloud.execute_cursor_cloud(
                    self._make_record(node_id=tid, task_id=tid, attempt_id=att, base_sha=tip_max, fence=att),
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": tid, "data_level": "normal"},
                    node={"base": tip_max},
                    config_dir=self.config_dir,
                    git_runner=lambda cmd, **kw: git_ran.append(list(cmd)),
                    now=1700000300.0,
                )
                self.assertEqual(
                    (res.status, res.submitted, res.retryable, res.slot_kept, res.reason),
                    ("rejected", False, False, False, "cursor_task_id_too_long"),
                )
                self.assertEqual(len(_parse_call_log(self.fake_log)), calls_before)
                self.assertEqual(git_ran, [])
                self.assertEqual(ledger.read_events(), [])

        # Attempt 9 with two prior backpressure receipts for the 38-char id becomes -attempt-11 (49 chars):
        # refused as cursor_task_id_too_long before git or script runs (pins prior_n inclusion in length check).
        bp_ledger = Ledger(str(self.root / "state_cap_att9_bp2"))
        for idx in (1, 2):
            bp_ledger.append({
                "type": "receipt", "node": max_rework_tid, "graph": max_rework_tid, "feature": max_rework_tid,
                "node_type": "implement", "placement": "cursor_cloud", "lane": "cursor-cloud",
                "agent": "cursor", "model": "composer-2.5", "effort": "high", "account": "acct-c1",
                "family": "cursor", "attempt": 9, "repo": self.REPO, "sha": tip_max,
                "state": "before_submit_point", "status": "backpressure", "exit_code": 8,
                "reason": f"before_submit_point:cursor_cloud_rate_limit: retry {idx}", "timestamp": 1700000310.0 + idx,
            })
        bp_before_events = len(bp_ledger.read_events())
        bp_calls_before = len(_parse_call_log(self.fake_log))
        bp_git_ran: List[List[str]] = []
        res_bp = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id=max_rework_tid, task_id=max_rework_tid, attempt_id=9, base_sha=tip_max, fence=9),
            placement="cursor_cloud", ledger=bp_ledger,
            handover={"node": max_rework_tid, "data_level": "normal"},
            node={"base": tip_max}, config_dir=self.config_dir,
            git_runner=lambda cmd, **kw: bp_git_ran.append(list(cmd)),
            now=1700000320.0,
        )
        self.assertEqual(
            (res_bp.status, res_bp.submitted, res_bp.retryable, res_bp.slot_kept, res_bp.reason),
            ("rejected", False, False, False, "cursor_task_id_too_long"),
        )
        self.assertEqual(len(_parse_call_log(self.fake_log)), bp_calls_before)
        self.assertEqual(bp_git_ran, [])
        self.assertEqual(len(bp_ledger.read_events()), bp_before_events)

        # Confirm real cursor-dispatch.sh --dry-run agrees: 48 chars at attempt 2 & 9 pass, 49 chars exits 64.
        synth_key = "synth-cursor-key-0048-not-real"
        script_dry = self._make_real_cursor_dispatch_copy(1, synth_key=synth_key, tag="cap_dry")
        prompt_f = self.root / "p_cap.md"
        prompt_f.write_text(f"{cursor_cloud.DEFAULT_SAMPLE_LINE}\nGoal: check task len\n", encoding="utf-8")
        dry_env = {"PATH": os.environ["PATH"], "HOME": str(self.fake_home), "TMPDIR": str(self.root), "LC_ALL": "C"}
        for task_val, expected_rc in (
            (f"{max_rework_tid}-attempt-2", 0),
            (f"{max_rework_tid}-attempt-9", 0),
            (f"{over_by_one_tid}-attempt-2", 64),
        ):
            proc = subprocess.run(
                [
                    str(script_dry), "--repo", self.REPO, "--task", task_val,
                    "--prompt-file", str(prompt_f), "--model", "composer-2.5",
                    "--base", f"workro/{max_rework_tid}", "--dry-run",
                ],
                cwd=str(self.root), env=dry_env, capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, expected_rc, f"task={task_val} len={len(task_val)} stderr={proc.stderr!r}")
            if expected_rc == 0:
                doc = json.loads(proc.stdout)
                self.assertEqual(doc["source"]["ref"], f"workro/{max_rework_tid}")
                self.assertEqual(doc["target"]["branchName"], f"workro/{task_val}")

    def test_fetched_bare_and_blob_read_disable_git_hooks_path(self) -> None:
        tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
        hooks_pair = ["-c", f"core.hooksPath={os.devnull}"]
        seen_git_argvs: List[List[str]] = []
        orig_invoke = accept._invoke_runner

        def spy_invoke(fn, argv, *, cwd=None, env=None, timeout=None):
            if argv and argv[0] == "git":
                seen_git_argvs.append(list(argv))
            return orig_invoke(fn, argv, cwd=cwd, env=env, timeout=timeout)

        with patch("workro.accept._invoke_runner", side_effect=spy_invoke):
            dcode, drows, _ = self.invoke(
                "dispatch", "impl-1",
                "--spec-file", str(self.spec_file),
                "--base-sha", tip1,
                "--branch", "workro/impl-1-attempt-2",
            )
        self.assertEqual(dcode, 0, drows)

        fetch_calls = [cmd for cmd in seen_git_argvs if "fetch" in cmd]
        rev_parse_calls = [cmd for cmd in seen_git_argvs if "rev-parse" in cmd]
        self.assertEqual(len(fetch_calls), 1, seen_git_argvs)
        self.assertGreaterEqual(len(rev_parse_calls), 1, seen_git_argvs)
        for subcmd, cmd in (("fetch", fetch_calls[0]), ("rev-parse", rev_parse_calls[0])):
            pre = cmd[: cmd.index(subcmd)]
            self.assertTrue(
                any(pre[i : i + 2] == hooks_pair for i in range(len(pre) - 1)),
                f"{subcmd} argv missing {hooks_pair!r}: {cmd!r}",
            )

        blob_argvs: List[List[str]] = []
        blob_bytes, blob_err = cursor_cloud._read_git_blob_bytes(
            "git", str(self.root / "bare.git"), f"{tip1}:REVIEW_VERDICT.txt",
            str(self.fake_home), str(self.root),
            lambda argv, **kw: (blob_argvs.append(list(argv)), exec_local.CommandResult(0, "ok"))[1],
            10.0,
        )
        self.assertEqual((blob_bytes, blob_err), (b"ok", None))
        self.assertEqual(len(blob_argvs), 1)
        blob_pre = blob_argvs[0][: blob_argvs[0].index("cat-file")]
        self.assertTrue(
            any(blob_pre[i : i + 2] == hooks_pair for i in range(len(blob_pre) - 1)),
            f"cat-file argv missing {hooks_pair!r}: {blob_argvs[0]!r}",
        )

    def test_run_base_sha_outranks_configured_base_branch(self) -> None:
        self._configure_cursor_env(base="main", wait_timeout_s=60, poll_s=1)
        moved = self._make_clone_and_push("main", files={"src/app.py": "print('main moved')\n"}, parent_ref=self.base_sha, tag="base_prec")
        self.assertNotEqual(moved, self.base_sha)
        res = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=Ledger(self.state),
            handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir, now=1700000900.0,
        )
        self.assertEqual(res.status, "submitted", res.reason)
        argv = _parse_call_log(self.fake_log)[-1]["argv"]
        self.assertEqual(argv[argv.index("--base") + 1], self.base_sha)

    def test_cursor_cloud_rules_binding_refuses_missing_agents_md_and_mismatch_zero_launches(self) -> None:
        import hashlib
        from workro import rule_bundle

        ledger = Ledger(self.state)
        local_digest = rule_bundle.rules_digest(self.repo_dir)

        # 1. Cloud-only mode (include_repos=False) digest mismatch refuses fail-closed with zero script launches.
        self._configure_cursor_env(include_repos=False, wait_timeout_s=100, poll_s=10)
        res_cloud_mis = cursor_cloud.execute_cursor_cloud(
            self._make_record(rules_digest="0" * 64), placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000900.0,
        )
        self.assertEqual((res_cloud_mis.status, res_cloud_mis.submitted, res_cloud_mis.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(_parse_call_log(self.fake_log), [])
        self.assertEqual(ledger.read_events(), [])

        # 2. Divergent remote main vs local checkout (include_repos=True): local AGENTS.md matches expected_digest,
        #    but remote main has different AGENTS.md -> refuses with rules_digest_mismatch and zero launches.
        #    The run's base SHA wins over the configured base branch, so the dispatch names the divergent tip.
        self._configure_cursor_env(include_repos=True, wait_timeout_s=100, poll_s=10)
        div_sha = self._make_clone_and_push("main", files={"AGENTS.md": "# Divergent remote main rules\n"}, parent_ref=self.base_sha, tag="div_main")
        res_div = cursor_cloud.execute_cursor_cloud(
            self._make_record(rules_digest=local_digest, base_sha=div_sha), placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000900.0,
        )
        self.assertEqual((res_div.status, res_div.submitted, res_div.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(_parse_call_log(self.fake_log), [])
        self.assertEqual(ledger.read_events(), [])

        # 3. Remote main has symlinked AGENTS.md (git mode 120000) while local checkout has regular AGENTS.md -> refused!
        sym_clone = self.root / "sym_clone"
        subprocess.run(["git", "clone", "-q", str(self.bare_remote), str(sym_clone)], check=True)
        (sym_clone / "AGENTS.md").unlink()
        (sym_clone / "AGENTS.md").symlink_to("src/app.py")
        self.git(sym_clone, "add", "AGENTS.md")
        self.git(sym_clone, "commit", "-q", "-m", "symlink agents on remote main")
        self.git(sym_clone, "push", "-q", "origin", "HEAD:refs/heads/main")
        sym_sha = self.git(sym_clone, "rev-parse", "HEAD").strip()
        for inc_repos in (True, False):
            with self.subTest(symlink_include_repos=inc_repos):
                self._configure_cursor_env(include_repos=inc_repos, wait_timeout_s=100, poll_s=10)
                res_sym = cursor_cloud.execute_cursor_cloud(
                    self._make_record(base_sha=sym_sha), placement="cursor_cloud", ledger=ledger,
                    handover={"node": "impl-1", "data_level": "normal"},
                    config_dir=self.config_dir, now=1700000900.0,
                )
                self.assertEqual((res_sym.status, res_sym.submitted, res_sym.reason), ("rejected", False, rule_bundle.RULES_UNREADABLE_REASON))
                self.assertEqual(_parse_call_log(self.fake_log), [])
                self.assertEqual(ledger.read_events(), [])

        # 4. Remote main lacks AGENTS.md while local repo still has AGENTS.md -> refused with zero launches!
        self.git(sym_clone, "rm", "-q", "AGENTS.md")
        self.git(sym_clone, "commit", "-q", "-m", "drop agents on remote main")
        self.git(sym_clone, "push", "-q", "origin", "HEAD:refs/heads/main")
        miss_sha = self.git(sym_clone, "rev-parse", "HEAD").strip()
        self._configure_cursor_env(include_repos=True, wait_timeout_s=100, poll_s=10)
        self.assertTrue((self.repo_dir / "AGENTS.md").is_file())
        res_miss = cursor_cloud.execute_cursor_cloud(
            self._make_record(base_sha=miss_sha), placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000900.0,
        )
        self.assertEqual((res_miss.status, res_miss.submitted, res_miss.reason), ("rejected", False, rule_bundle.RULES_UNREADABLE_REASON))
        self.assertEqual(_parse_call_log(self.fake_log), [])
        self.assertEqual(ledger.read_events(), [])

        # 5. Rework binds rules_digest to the rework commit (after base replacement), refusing divergent digest and zero launches.
        self.tearDown()
        self.setUp()
        tip1 = self._setup_attempt1_rejected_for_rework(base_cfg="main")
        # Push a divergent AGENTS.md to main while workro/impl-1 still has original AGENTS.md (and vice versa).
        main_new_bytes = b"# Main moved after attempt 1\n"
        main_new_digest = hashlib.sha256(main_new_bytes).hexdigest()
        self._make_clone_and_push("main", files={"AGENTS.md": main_new_bytes.decode("utf-8")}, parent_ref=self.base_sha, tag="rw_main_moved")
        rw_ledger = Ledger(self.state)
        calls_before = len(_parse_call_log(self.fake_log))
        # Pinning main's new digest on rework attempt 2 MUST refuse because rework starts from workro/impl-1 (tip1), not main!
        res_rw_mis = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="impl-1", task_id="impl-1", attempt_id=2, base_sha=tip1, fence=2, rules_digest=main_new_digest),
            placement="cursor_cloud", ledger=rw_ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000950.0,
        )
        self.assertEqual((res_rw_mis.status, res_rw_mis.submitted, res_rw_mis.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(len(_parse_call_log(self.fake_log)), calls_before)

        # Without pinned mismatch, rework binds to tip1's rules_digest (NOT main's new digest)
        # and passes the verified immutable start_sha as --base (never the mutable branch name).
        res_rw_ok = cursor_cloud.execute_cursor_cloud(
            self._make_record(node_id="impl-1", task_id="impl-1", attempt_id=2, base_sha=tip1, fence=2),
            placement="cursor_cloud", ledger=rw_ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000950.0,
        )
        self.assertEqual(res_rw_ok.status, "submitted")
        self.assertEqual(res_rw_ok.rules_digest, rule_bundle.rules_digest(self.repo_dir))
        self.assertNotEqual(res_rw_ok.rules_digest, main_new_digest)
        rw_ok_argv = _parse_call_log(self.fake_log)[-1]["argv"]
        self.assertEqual(rw_ok_argv[rw_ok_argv.index("--base") + 1], "workro/impl-1")
        self.assertNotEqual(rw_ok_argv[rw_ok_argv.index("--base") + 1], tip1)

        # 6. Mutable ref race: if remote main advances between rules verification and launch, refuse with zero launches.
        self.tearDown()
        self.setUp()
        race_ledger = Ledger(self.state)
        main_ls_seen = 0

        def racing_git(cmd, cwd=None, env=None, timeout=None):
            nonlocal main_ls_seen
            res = accept.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
            if "ls-remote" in cmd and cmd[-1] == "refs/heads/main":
                main_ls_seen += 1
                if main_ls_seen == 2:
                    return exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/main\n", "")
            return res

        # Only a branch-name base is mutable; the run's base SHA outranks the config branch, so the node names it.
        res_race = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=race_ledger, node={"base": "main"},
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, git_runner=racing_git, now=1700000960.0,
        )
        self.assertEqual((res_race.status, res_race.submitted, res_race.reason), ("rejected", False, rule_bundle.RULES_MISMATCH_REASON))
        self.assertEqual(_parse_call_log(self.fake_log), [])
        self.assertEqual(race_ledger.read_events(), [])

    def test_cursor_cloud_rules_digest_and_local_load_delta_on_receipt_and_old_ledger(self) -> None:
        from workro import load_telemetry, rule_bundle

        expected_digest = rule_bundle.rules_digest(self.repo_dir)
        before_sample = {"loadavg": [1.5, 2.0, 2.5], "writer_processes": 3}
        after_sample = {"loadavg": [2.0, 2.5, 2.0], "writer_processes": 1}
        ledger = Ledger(self.state)
        with patch.object(load_telemetry, "sample_local_load", return_value=before_sample):
            ex = cursor_cloud.execute_cursor_cloud(
                self._make_record(rules_digest=expected_digest), placement="cursor_cloud", ledger=ledger,
                handover={"node": "impl-1", "data_level": "normal"},
                config_dir=self.config_dir, now=1700001000.0,
            )
        self.assertEqual((ex.status, ex.rules_digest), ("submitted", expected_digest))
        responses = [
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"),
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-1\n"),
        ]
        fake_git = self._fake_verify_git_runner(lambda cmd, **kw: responses.pop(0), commit_sha=_SHA_B)
        _, mono, slp = self._fake_clock(100.0)
        with patch.object(load_telemetry, "sample_local_load", return_value=after_sample):
            cres = cursor_cloud.collect_cursor_cloud(
                ex, ledger=ledger, config_dir=self.config_dir, git_runner=fake_git,
                now=1700001025.0, sleep_fn=slp, monotonic_fn=mono,
            )
        self.assertEqual(cres.outcome, "pushed")
        events = ledger.read_events()
        sub_ev = next(e for e in events if e["type"] == "submit")
        rec_ev = next(e for e in events if e["type"] == "receipt")
        self.assertEqual(sub_ev["rules_digest"], expected_digest)
        self.assertEqual(sub_ev["local_load_before"], before_sample)
        self.assertEqual(rec_ev["rules_digest"], expected_digest)
        self.assertEqual(rec_ev["local_load_delta"], {"loadavg": [0.5, 0.5, -0.5], "writer_processes": -2})

        # Legacy cursor_cloud submit without rules_digest / local_load_before still collects cleanly.
        legacy_ledger = Ledger(str(self.root / "legacy_cursor_state"))
        legacy_ledger.append({
            "type": "submit", "node": "impl-old", "graph": "impl-old", "feature": "impl-old",
            "node_type": "implement", "placement": "cursor_cloud", "lane": "cursor-cloud",
            "agent": "cursor", "model": "composer-2.5", "effort": "high", "account": "acct-c1",
            "family": "cursor", "attempt": 1, "fence": 1, "repo": self.REPO, "sha": self.base_sha,
            "branch": "workro/impl-old", "sample_ref": "bc_old_1", "state": "submitted",
            "status": "submitted", "reason": "pre_head:absent", "timestamp": 1700001100.0,
        })
        ex_old, _, err_old = remote_dispatch.load_submitted_remote_execution(legacy_ledger.read_events(), "impl-old")
        self.assertIsNone(err_old)
        assert ex_old is not None
        responses2 = [
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-old\n"),
            exec_local.CommandResult(0, f"{_SHA_B}\trefs/heads/workro/impl-old\n"),
        ]
        fake_git2 = self._fake_verify_git_runner(lambda cmd, **kw: responses2.pop(0), commit_sha=_SHA_B)
        _, mono2, slp2 = self._fake_clock(200.0)
        cres_old = cursor_cloud.collect_cursor_cloud(
            ex_old, ledger=legacy_ledger, config_dir=self.config_dir, git_runner=fake_git2,
            now=1700001120.0, sleep_fn=slp2, monotonic_fn=mono2, owned_files=["src/app.py"],
        )
        self.assertEqual(cres_old.outcome, "pushed")
        rec_old = next(e for e in legacy_ledger.read_events() if e["type"] == "receipt")
        self.assertNotIn("rules_digest", rec_old)
        self.assertNotIn("local_load_delta", rec_old)

    def test_ls_remote_errors_fail_closed_without_waiting_until_timeout(self) -> None:
        self._configure_cursor_env(include_repos=False, wait_timeout_s=120, poll_s=10)
        ledger = Ledger(self.state)
        rec = self._make_record()
        ex = cursor_cloud.execute_cursor_cloud(
            rec, placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"},
            config_dir=self.config_dir, now=1700000000.0,
        )
        self.assertEqual(ex.status, "submitted")

        for case, err_text in (("auth_failure", "fatal: Authentication failed"), ("network_failure", "fatal: Could not resolve host")):
            with self.subTest(case=case):
                clock_state, mono, slp = self._fake_clock(1000.0)
                ls_calls: List[List[str]] = []

                def failing_git(cmd, cwd=None, env=None, timeout=None):
                    ls_calls.append(list(cmd))
                    return exec_local.CommandResult(128, "", err_text)

                cres = cursor_cloud.collect_cursor_cloud(
                    ex, ledger=ledger, config_dir=self.config_dir, git_runner=failing_git,
                    now=1700000005.0, sleep_fn=slp, monotonic_fn=mono,
                )
                self.assertEqual((cres.outcome, cres.reason), ("refused", "ls_remote_failed"))
                # Five failed reads in a row, one poll interval apart, well before the 120 s timeout.
                self.assertEqual(len(ls_calls), 5)
                self.assertEqual(clock_state["sleeps"], [10.0] * 4)
                self.assertEqual([ev for ev in ledger.read_events() if ev["type"] == "receipt"], [])

        # _ls_remote_claude_branches also reports ls_remote_failed instead of empty branch list.
        branches, cl_err = cursor_cloud._ls_remote_claude_branches(
            "git", self.bare_remote.as_uri(),
            lambda argv, **kw: exec_local.CommandResult(128, "", "fatal: Authentication failed"),
            10.0, (),
        )
        self.assertEqual((branches, cl_err), ([], "ls_remote_failed"))

    def test_collect_reads_api_base_from_real_dispatch_script_without_executing(self) -> None:
        import base64

        neutral_key = "neutral-key-realcopy-55"
        expected_auth = "Basic " + base64.b64encode((neutral_key + ":").encode("utf-8")).decode("ascii")
        agent_id = "ag_realcopy_1"
        seen_gets: List[Tuple[str, str]] = []

        class _StatusHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                seen_gets.append((self.path, self.headers.get("Authorization", "")))
                body = json.dumps({"id": agent_id, "status": "FINISHED"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        httpd = HTTPServer(("127.0.0.1", 0), _StatusHandler)
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close(), thread.join(timeout=5)))
        port = httpd.server_address[1]

        script_copy = self._make_real_cursor_dispatch_copy(port, synth_key=neutral_key, tag="status_collect")
        sentinel = self.root / "script_executed_sentinel"
        text = script_copy.read_text(encoding="utf-8")
        self.assertEqual(cursor_cloud._extract_cursor_api_base(str(script_copy)), f"http://127.0.0.1:{port}")
        # Ensure executing the script during collect would fail loudly and create the sentinel.
        script_copy.write_text(text.replace("set -u\n", f"set -u\ntouch {shlex.quote(str(sentinel))}\nexit 99\n", 1), encoding="utf-8")
        script_copy.chmod(0o700)

        self._configure_cursor_env(dispatch_script=str(script_copy), include_repos=False, wait_timeout_s=60, poll_s=5)
        key_file = self.root / "cursor-fixture.key"
        key_file.write_text(neutral_key + "\n", encoding="utf-8")
        key_file.chmod(0o600)

        ledger = Ledger(str(self.root / "state_realcopy_status"))
        ex = cursor_cloud.execute_cursor_cloud(
            self._make_record(), placement="cursor_cloud", ledger=ledger,
            handover={"node": "impl-1", "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0,
            runner=lambda argv, **kw: exec_local.CommandResult(0, f"agent={agent_id} branch=workro/impl-1 url=http://127.0.0.1:{port}/a\n"),
        )
        self.assertEqual(ex.status, "submitted")

        # Push a real commit after dispatch whose done marker is followed by a Co-authored-by trailer.
        clone = self.root / "clone_realcopy_coauthor"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(clone))
        self.git(clone, "checkout", "-q", "-b", "tmp-coauthor", "main")
        (clone / "src/app.py").write_text("VALUE = 99\n", encoding="utf-8")
        self.git(clone, "add", "src/app.py")
        self.git(clone, "commit", "-qm", "real change\n\nCursor-Task: impl-1 done\nCo-authored-by: Synthetic Helper\n")
        head_sha = self.git(clone, "rev-parse", "HEAD").strip()
        self.git(clone, "push", "-q", "-f", str(self.bare_remote), "HEAD:refs/heads/workro/impl-1")

        _, mono, slp = self._fake_clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            ex, ledger=ledger, config_dir=self.config_dir, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.reason, cres.commit), ("pushed", "pushed", head_sha))
        self.assertFalse(sentinel.exists(), "collect must read C_API_BASE without executing dispatch script")
        self.assertEqual(seen_gets, [(f"/v0/agents/{agent_id}", expected_auth)])


if __name__ == "__main__":
    unittest.main()
