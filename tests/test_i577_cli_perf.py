"""Regression tests for Item 577 Card 8B (c8b-cli-perf).

Covers:
- (A) D7-05: cli._state_dir() defaults to resolve_config_dir() / "state" when WORKRO_STATE_DIR is unset.
- (B) D7-06: workro go base_sha detects repo default branch (origin/HEAD or remote HEAD symref) with safe fallback to "main".
- (C) D6-02: O(N) forward-indexed reconcile and status gateway_usage lookup with exact output parity.
- (D) D6-04: readings.snapshot() runs outside ledger.exclusive_lock() with TOCTOU re-validation, and heavy subcommand modules load lazily.
"""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests._helpers_cli_run import ensure_bare, git_identity_env, write_json_docs
from tests.cli_harness import CliFlowMixin
from workro import cli, entry, gateway_usage, remote_dispatch
from workro.ledger import Ledger

SRC = Path(__file__).resolve().parents[1] / "src"


def _run_cli(argv, *, env_overrides=None):
    out, err = io.StringIO(), io.StringIO()
    ctx = mock.patch.dict(os.environ, env_overrides, clear=False) if env_overrides is not None else contextlib.nullcontext()
    with ctx, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    return rc, rows, err.getvalue()


class D705StateDirIsolationTests(unittest.TestCase):
    """(A) D7-05: _state_dir() follows WORKRO_CONFIG_DIR when WORKRO_STATE_DIR is unset."""

    def test_state_dir_defaults_to_config_dir_state_when_state_env_unset(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d705-") as tmp:
            cfg_a = Path(os.path.realpath(tmp)) / "cfg-a"
            cfg_b = Path(os.path.realpath(tmp)) / "cfg-b"
            cfg_a.mkdir()
            cfg_b.mkdir()
            with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_a)}, clear=False):
                os.environ.pop("WORKRO_STATE_DIR", None)
                self.assertEqual(cli._state_dir(), str(cfg_a / "state"))
            with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(cfg_b)}, clear=False):
                os.environ.pop("WORKRO_STATE_DIR", None)
                self.assertEqual(cli._state_dir(), str(cfg_b / "state"))

    def test_explicit_state_dir_env_overrides_config_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d705-") as tmp:
            root = Path(os.path.realpath(tmp))
            cfg = root / "cfg"
            explicit = root / "explicit-state"
            cfg.mkdir()
            with mock.patch.dict(
                os.environ,
                {"WORKRO_CONFIG_DIR": str(cfg), "WORKRO_STATE_DIR": str(explicit)},
                clear=False,
            ):
                self.assertEqual(cli._state_dir(), str(explicit))

    def test_unset_config_and_state_env_falls_back_to_home_config_workro_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d705-") as tmp:
            fake_home = Path(os.path.realpath(tmp)) / "home"
            fake_home.mkdir()
            env = {k: v for k, v in os.environ.items() if k not in ("WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
            env["HOME"] = str(fake_home)
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(cli._state_dir(), str(fake_home / ".config" / "workro" / "state"))

    def test_distinct_config_dirs_do_not_collide_on_item_ref_or_leak_status_nodes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d705-iso-") as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_a, cfg_b = root / "cfg-a", root / "cfg-b"
            cfg_a.mkdir()
            cfg_b.mkdir()
            ho_a = root / "ho-a.json"
            ho_b = root / "ho-b.json"
            base_ho = {
                "item_ref": "shared-item-1",
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "risk_tier": "small",
                "handed_at": "2026-12-09T10:00:00Z",
                "kind": "implement",
                "source": {"plan_sha256": "a" * 64, "approval": "approval-1"},
                "owned_files": ["src/app.py"],
            }
            ho_a.write_text(json.dumps({**base_ho, "repo": "acme/repo-a"}), encoding="utf-8")
            ho_b.write_text(json.dumps({**base_ho, "repo": "acme/repo-b"}), encoding="utf-8")

            env_base = {k: v for k, v in os.environ.items() if k != "WORKRO_STATE_DIR"}
            with mock.patch.dict(os.environ, {**env_base, "WORKRO_CONFIG_DIR": str(cfg_a)}, clear=True):
                rc_a, rows_a, err_a = _run_cli(["intake-handover", str(ho_a)])
                self.assertEqual(rc_a, 0, (rows_a, err_a))
                self.assertEqual(_run_cli(["plan", "shared-item-1"])[0], 0)
                self.assertEqual(_run_cli(["next"])[0], 0)
                # Negative: duplicate item_ref in the SAME config dir must still collide.
                rc_dup, rows_dup, _ = _run_cli(["intake-handover", str(ho_a)])
                self.assertEqual(rc_dup, 2)
                self.assertIn("item_ref already exists", rows_dup[0]["error"])

            with mock.patch.dict(os.environ, {**env_base, "WORKRO_CONFIG_DIR": str(cfg_b)}, clear=True):
                # Status in cfg_b before any cfg_b intake must not leak nodes claimed in cfg_a.
                rc_empty, rows_empty, err_empty = _run_cli(["status"])
                self.assertEqual(rc_empty, 0, (rows_empty, err_empty))
                self.assertEqual(rows_empty[0]["nodes"], {})
                # Positive: same item_ref in distinct WORKRO_CONFIG_DIR must succeed cleanly.
                rc_b, rows_b, err_b = _run_cli(["intake-handover", str(ho_b)])
                self.assertEqual(rc_b, 0, (rows_b, err_b))
                # Status in cfg_b shows its own idle handover (fence=0), not cfg_a's claimed node (fence=1).
                rc_st, rows_st, err_st = _run_cli(["status"])
                self.assertEqual(rc_st, 0, (rows_st, err_st))
                self.assertEqual(rows_st[0]["nodes"]["shared-item-1"]["state"], "idle")
                self.assertEqual(rows_st[0]["nodes"]["shared-item-1"]["fence"], 0)
                self.assertTrue((cfg_a / "state" / "ledger.jsonl").is_file())
                self.assertTrue((cfg_b / "state" / "ledger.jsonl").is_file())


class D706DefaultBranchDetectionTests(unittest.TestCase):
    """(B) D7-06: _GoDeps.base_sha detects non-main default branches safely."""

    def _setup_repo(self, branch_name: str, *, set_origin_head: bool, set_remote_head: bool):
        tmp = tempfile.TemporaryDirectory(prefix="workro-c8b-d706-")
        self.addCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name))
        home, cfg, state = root / "home", root / "cfg", root / "state"
        remote, checkout = root / "remote.git", root / "checkout"
        for d in (home, cfg, state):
            d.mkdir()
        git_env = git_identity_env(home, isolate_config=True)
        git = lambda cwd, *a: subprocess.check_output(["git", *a], cwd=cwd, env=git_env, text=True, timeout=15).strip()
        ensure_bare(remote)
        checkout.mkdir()
        git(checkout, "init", "-q", "-b", branch_name)
        (checkout / "README.md").write_text(f"branch {branch_name}\n", encoding="utf-8")
        git(checkout, "add", "README.md")
        git(checkout, "commit", "-q", "-m", f"init {branch_name}")
        git(checkout, "remote", "add", "origin", str(remote))
        git(checkout, "push", "-q", "origin", branch_name)
        if set_remote_head:
            git(remote, "symbolic-ref", "HEAD", f"refs/heads/{branch_name}")
        else:
            git(remote, "symbolic-ref", "HEAD", "refs/heads/nonexistent-dangling-branch")
        if set_origin_head:
            git(checkout, "fetch", "-q", "origin")
            git(checkout, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch_name}")
        tip_sha = git(remote, "rev-parse", f"refs/heads/{branch_name}")
        repo_key = entry.GO_REPOS[0]
        write_json_docs(
            cfg,
            {
                "local-exec.json": {
                    "repos": {repo_key: str(checkout)},
                    "repo_push_urls": {repo_key: remote.as_uri()},
                    "entries": {"git_cmd": "git"},
                },
            },
        )
        args = mock.Mock(resume="run-branch-test", repo=repo_key)
        deps = cli._GoDeps(args, state, None, None, None, None)
        deps._checkout = str(checkout)
        deps.sleep = lambda _s: None
        return root, home, cfg, remote, checkout, repo_key, tip_sha, deps, git_env

    def test_detects_master_via_origin_head_symbolic_ref(self) -> None:
        _, home, cfg, _, _, repo_key, tip_sha, deps, _ = self._setup_repo(
            "master", set_origin_head=True, set_remote_head=False,
        )
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps.base_sha(repo_key)
        self.assertEqual(sha, tip_sha)

    def test_detects_custom_branch_via_remote_head_symref_without_local_origin_head(self) -> None:
        _, home, cfg, _, _, repo_key, tip_sha, deps, _ = self._setup_repo(
            "develop", set_origin_head=False, set_remote_head=True,
        )
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps.base_sha(repo_key)
        self.assertEqual(sha, tip_sha)

    def test_falls_back_safely_to_main_when_head_is_undetectable(self) -> None:
        _, home, cfg, _, _, repo_key, tip_sha, deps, _ = self._setup_repo(
            "main", set_origin_head=False, set_remote_head=False,
        )
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps.base_sha(repo_key)
        self.assertEqual(sha, tip_sha)

    def test_negative_rejects_malicious_ref_names_and_falls_back_to_main(self) -> None:
        from workro.accept_core import _is_valid_branch_name

        # Malicious ls-remote symref lines must never be accepted.
        bad_outputs = [
            f"ref: refs/heads/--upload-pack=evil\tHEAD\n{'a' * 40}\tHEAD\n",
            f"ref: refs/heads/bad..traversal\tHEAD\n{'a' * 40}\tHEAD\n",
            f"ref: refs/heads/master\tHEAD\n",  # dangling HEAD without commit SHA
            f"ref: refs/tags/v1\tHEAD\n{'a' * 40}\tHEAD\n",
        ]
        for out in bad_outputs:
            self.assertIsNone(cli._GoDeps._parse_ls_remote_default_branch(out, _is_valid_branch_name))

        # Valid ls-remote symref with commit SHA succeeds.
        good_out = f"ref: refs/heads/release/v2\tHEAD\n{'b' * 40}\tHEAD\n"
        self.assertEqual(
            cli._GoDeps._parse_ls_remote_default_branch(good_out, _is_valid_branch_name),
            "release/v2",
        )

        # Missing default branch fails closed with base_sha_unavailable.
        _, home, cfg, _, _, repo_key, _, deps, _ = self._setup_repo(
            "custom-only", set_origin_head=False, set_remote_head=False,
        )
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}), \
             mock.patch.object(cli, "_GO_BASE_FETCH_PAUSES_S", (0.0, 0.0)), \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(entry.PhaseRefused) as ctx:
                deps.base_sha(repo_key)
        self.assertEqual(ctx.exception.reason, "base_sha_unavailable")

    def test_stale_origin_head_master_defers_to_authoritative_remote_main(self) -> None:
        _, home, cfg, remote, checkout, repo_key, master_sha, deps, git_env = self._setup_repo(
            "master", set_origin_head=True, set_remote_head=True,
        )
        git = lambda cwd, *a: subprocess.check_output(["git", *a], cwd=cwd, env=git_env, text=True, timeout=15).strip()
        # Remote switches its default branch to main and deletes master while local origin/HEAD stays stale.
        git(checkout, "checkout", "-q", "-b", "main")
        (checkout / "README.md").write_text("switched to main\n", encoding="utf-8")
        git(checkout, "add", "README.md")
        git(checkout, "commit", "-q", "-m", "switch default branch to main")
        git(checkout, "push", "-q", "origin", "main")
        git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
        git(remote, "update-ref", "-d", "refs/heads/master")
        main_sha = git(remote, "rev-parse", "refs/heads/main")
        self.assertNotEqual(main_sha, master_sha)
        # Confirm local checkout retains stale origin/HEAD -> origin/master.
        self.assertEqual(git(checkout, "symbolic-ref", "refs/remotes/origin/HEAD"), "refs/remotes/origin/master")

        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps.base_sha(repo_key)
        self.assertEqual(sha, main_sha)

    def _capture_drive_cmd(self, deps, *, home: Path, cfg: Path, state_dir: Path, repo_key: str, run_id: str, base_sha: str) -> list[str]:
        from workro import intake_split

        info = mock.Mock(checkout=Path("/engine"), commit="c" * 40)
        journal = {
            "run": run_id,
            "repo": repo_key,
            "checkout": deps._checkout,
            "state_dir": str(state_dir),
            "base_sha": base_sha,
            "risk": "small",
            "engine_commit": "c" * 40,
            "engine_prepared": True,
        }
        spec_path = str(state_dir.parent / "plan" / "task-1.spec.json")
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}), \
             mock.patch.object(deps, "_prepare_launch", return_value=(info, {})), \
             mock.patch.object(deps, "_children_from_ledger", side_effect=[None, []]), \
             mock.patch.object(intake_split, "_derive_split_data_level", return_value=("normal", None)), \
             mock.patch.object(cli.subprocess, "run", return_value=done) as run_mock:
            deps.drive(run_id, [spec_path], journal)
        run_mock.assert_called_once()
        return list(run_mock.call_args.args[0])

    def test_drive_propagates_detected_master_branch_to_workro_run(self) -> None:
        root, home, cfg, _, _, repo_key, tip_sha, deps, _ = self._setup_repo(
            "master", set_origin_head=False, set_remote_head=True,
        )
        run_id = "run-branch-test"
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps.base_sha(repo_key)
        self.assertEqual(sha, tip_sha)

        cmd = self._capture_drive_cmd(
            deps, home=home, cfg=cfg, state_dir=root / "state" / "entry" / run_id / "engine",
            repo_key=repo_key, run_id=run_id, base_sha=sha,
        )
        self.assertEqual(cmd[cmd.index("--base-sha") + 1], tip_sha)
        self.assertIn("--base-branch", cmd)
        self.assertEqual(cmd[cmd.index("--base-branch") + 1], "master")

    def test_drive_propagates_detected_develop_branch_across_resume(self) -> None:
        root, home, cfg, _, checkout, repo_key, tip_sha, deps1, _ = self._setup_repo(
            "develop", set_origin_head=False, set_remote_head=True,
        )
        run_id = "run-branch-test"
        run_dir = root / "state" / "entry" / run_id
        (run_dir / "engine").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps1.base_sha(repo_key)
        self.assertEqual(sha, tip_sha)

        # Simulate a fresh process resuming directly into drive without re-running base_sha().
        resumed = cli._GoDeps(mock.Mock(resume=run_id, repo=repo_key), root / "state", None, None, None, None)
        resumed._checkout = str(checkout)
        cmd = self._capture_drive_cmd(
            resumed, home=home, cfg=cfg, state_dir=run_dir / "engine",
            repo_key=repo_key, run_id=run_id, base_sha=sha,
        )
        self.assertEqual(cmd[cmd.index("--base-sha") + 1], tip_sha)
        self.assertIn("--base-branch", cmd)
        self.assertEqual(cmd[cmd.index("--base-branch") + 1], "develop")

        # Negative: tampered/mismatched sidecar must never inject an invalid or stale --base-branch.
        (run_dir / "entry-base-branch.json").write_text(
            json.dumps({"repo": repo_key, "base_sha": sha, "base_branch": "--upload-pack=evil"}),
            encoding="utf-8",
        )
        bad_resumed = cli._GoDeps(mock.Mock(resume=run_id, repo=repo_key), root / "state", None, None, None, None)
        bad_resumed._checkout = str(checkout)
        cmd_bad = self._capture_drive_cmd(
            bad_resumed, home=home, cfg=cfg, state_dir=run_dir / "engine",
            repo_key=repo_key, run_id=run_id, base_sha=sha,
        )
        self.assertNotIn("--base-branch", cmd_bad)

    def test_drive_omits_redundant_base_branch_when_default_is_main(self) -> None:
        root, home, cfg, _, _, repo_key, tip_sha, deps, _ = self._setup_repo(
            "main", set_origin_head=False, set_remote_head=True,
        )
        run_id = "run-branch-test"
        with mock.patch.dict(os.environ, {"HOME": str(home), "WORKRO_CONFIG_DIR": str(cfg)}):
            sha = deps.base_sha(repo_key)
        self.assertEqual(sha, tip_sha)

        cmd = self._capture_drive_cmd(
            deps, home=home, cfg=cfg, state_dir=root / "state" / "entry" / run_id / "engine",
            repo_key=repo_key, run_id=run_id, base_sha=sha,
        )
        self.assertEqual(cmd[cmd.index("--base-sha") + 1], tip_sha)
        self.assertNotIn("--base-branch", cmd)


class D602ReconcileStatusPerfTests(unittest.TestCase):
    """(C) D6-02: O(N) forward indexing for reconcile and status gateway_usage."""

    def _build_mixed_ledger_events(self, count: int, *, unsettled_indices=()) -> list[dict]:
        events: list[dict] = []
        unsettled = set(unsettled_indices)
        for i in range(count):
            nid = f"node-{i:04d}"
            base = {
                "node": nid,
                "graph": nid,
                "node_type": "implement",
                "placement": "remote-a",
                "agent": "codex",
                "attempt": 1,
                "fence": 1,
                "sample_ref": f"ctx_synth_{i:04d}",
                "repo": "acme/demo",
            }
            ts = 1700000000.0 + i * 10
            events.append({"type": "claim", "node": nid, "fence": 1, "attempt": 1, "status": "claimed", "timestamp": ts})
            events.append({"type": "route", "node": nid, "fence": 1, "attempt": 1, "placement": "remote-a", "agent": "codex", "family": "openai", "timestamp": ts + 1})
            events.append({**base, "type": "submit", "status": "submitted", "state": "submitted", "timestamp": ts + 2})
            events.append({**base, "type": "worker_release", "status": "released", "state": "released", "reason": "worker_exited", "timestamp": ts + 3})
            if i not in unsettled:
                events.append({**base, "type": "receipt", "status": "failed", "state": "failed", "reason": "worker_exited", "exit_code": 1, "timestamp": ts + 4})
                events.append({**base, "type": "release", "status": "attempt_failed", "reason": "worker_exited", "timestamp": ts + 5})
            if i % 3 == 0:
                # Earlier fence event (must be ignored for fence=1 when fence=2 exists, or matched for fence=1)
                events.append({
                    "type": "gateway_usage",
                    "node": nid,
                    "fence": 1,
                    "attempt": 1,
                    "status": "ok",
                    "gateway_usage_line": f"served by fallback as model-{i}",
                    "timestamp": ts + 6,
                })
            elif i % 3 == 1:
                # Fallback followed by an own-only/unavailable event -> latest derived line MUST be None.
                events.append({
                    "type": "gateway_usage",
                    "node": nid,
                    "fence": 1,
                    "attempt": 1,
                    "status": "ok",
                    "gateway_usage_line": "served by fallback as stale-model",
                    "timestamp": ts + 6,
                })
                events.append({
                    "type": "gateway_usage",
                    "node": nid,
                    "fence": 1,
                    "attempt": 1,
                    "status": "ok",
                    "timestamp": ts + 7,
                })
        return events

    def test_indexed_reconcile_matches_remote_dispatch_reference_exactly(self) -> None:
        events = self._build_mixed_ledger_events(20, unsettled_indices=(2, 7, 15))
        # Add edge cases:
        # 1) unknown_submitted node with unsettled worker_release -> skipped
        events.append({"type": "unknown_submitted", "node": "node-0007", "fence": 1, "attempt": 1, "status": "needs_you", "state": "unknown_submitted"})
        # 2) re-claimed node after old unsettled worker_release -> skipped
        events.append({"type": "claim", "node": "node-0015", "fence": 2, "attempt": 2, "status": "claimed"})
        # 3) node with completed receipt after worker_release -> skipped
        events.extend([
            {"type": "claim", "node": "node-done", "fence": 1, "attempt": 1, "status": "claimed"},
            {"type": "submit", "node": "node-done", "graph": "node-done", "placement": "remote-a", "agent": "codex", "status": "submitted", "fence": 1, "attempt": 1, "sample_ref": "ctx_done"},
            {"type": "worker_release", "node": "node-done", "graph": "node-done", "status": "released", "fence": 1, "attempt": 1, "sample_ref": "ctx_done", "timestamp": 1700009999.0},
            {"type": "receipt", "node": "node-done", "graph": "node-done", "status": "completed", "fence": 1, "attempt": 1, "sample_ref": "ctx_done", "timestamp": 1700010000.0},
        ])
        # 4) node with partial settlement (failed receipt present, attempt_failed release missing)
        events.extend([
            {"type": "claim", "node": "node-partial", "fence": 1, "attempt": 1, "status": "claimed"},
            {"type": "submit", "node": "node-partial", "graph": "node-partial", "placement": "remote-a", "agent": "codex", "status": "submitted", "fence": 1, "attempt": 1, "sample_ref": "ctx_part"},
            {"type": "worker_release", "node": "node-partial", "graph": "node-partial", "status": "released", "reason": "exited", "fence": 1, "attempt": 1, "sample_ref": "ctx_part", "timestamp": 1700010001.0},
            {"type": "receipt", "node": "node-partial", "graph": "node-partial", "status": "failed", "state": "failed", "reason": "exited", "fence": 1, "attempt": 1, "sample_ref": "ctx_part", "timestamp": 1700010002.0},
        ])

        expected = remote_dispatch._collect_unsettled_released_orca_events(events)
        actual = cli._collect_unsettled_released_orca_indexed(events)
        self.assertEqual(actual, expected)
        # Only node-0002 (2 rows) and node-partial (1 release row) should be emitted.
        self.assertEqual([(ev["node"], ev["type"], ev["status"]) for ev in actual], [
            ("node-0002", "receipt", "failed"),
            ("node-0002", "release", "attempt_failed"),
            ("node-partial", "release", "attempt_failed"),
        ])

    def test_status_400_runs_fast_and_matches_naive_gateway_usage_output(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d602-") as tmp:
            state_dir = Path(os.path.realpath(tmp)) / "state"
            ledger = Ledger(str(state_dir))
            events = self._build_mixed_ledger_events(400)
            ledger.append_many(events)

            # Warm lazy imports before timing.
            rc_warm, rows_warm, err_warm = _run_cli(["--state-dir", str(state_dir), "status"])
            self.assertEqual(rc_warm, 0, (rows_warm, err_warm))

            gw_event_count = sum(1 for ev in events if ev.get("type") == "gateway_usage")
            gw_scanned = 0
            orig_latest_gw = gateway_usage.latest_derived_line

            def spy_latest_gw(ev_list, *args, **kwargs):
                nonlocal gw_scanned
                gw_scanned += len(ev_list)
                return orig_latest_gw(ev_list, *args, **kwargs)

            with mock.patch.object(
                cli, "_index_gateway_usage_by_node", wraps=cli._index_gateway_usage_by_node,
            ) as mock_index_gw, mock.patch.object(
                cli, "_collect_unsettled_released_orca_indexed", wraps=cli._collect_unsettled_released_orca_indexed,
            ) as mock_reconcile_idx, mock.patch.object(
                remote_dispatch, "_collect_unsettled_released_orca_events",
                wraps=remote_dispatch._collect_unsettled_released_orca_events,
            ) as mock_naive_reconcile, mock.patch.object(
                gateway_usage, "latest_derived_line", side_effect=spy_latest_gw,
            ):
                t0 = time.perf_counter()
                rc, rows, err = _run_cli(["--state-dir", str(state_dir), "status"])
                elapsed_s = time.perf_counter() - t0
            self.assertEqual(rc, 0, (rows, err))
            # Deterministic O(N) complexity checks: index built once, each gateway_usage event scanned once
            # (never 400 * len(events) quadratic scan), and naive O(N^2) reconcile is not called.
            self.assertEqual(mock_index_gw.call_count, 1)
            self.assertEqual(mock_reconcile_idx.call_count, 1)
            self.assertEqual(mock_naive_reconcile.call_count, 0)
            self.assertEqual(gw_scanned, gw_event_count)
            self.assertLess(elapsed_s, 10.0, f"400-run status took {elapsed_s:.3f}s")

            payload = rows[0]
            self.assertEqual(payload["events"], len(events))
            self.assertEqual(len(payload["nodes"]), 400)
            # Verify exact parity with naive gateway_usage.latest_derived_line on sampled nodes.
            for idx in (0, 1, 2, 99, 100, 101, 399):
                nid = f"node-{idx:04d}"
                entry_row = payload["nodes"][nid]
                expected_gw = gateway_usage.latest_derived_line(events, nid, fence=entry_row["fence"])
                self.assertEqual(entry_row.get("gateway_usage"), expected_gw, f"mismatch for {nid}")
            # Specifically verify index 0 has fallback line and index 1 (stale fallback overridden by empty ok) does not.
            self.assertEqual(payload["nodes"]["node-0000"]["gateway_usage"], "served by fallback as model-0")
            self.assertNotIn("gateway_usage", payload["nodes"]["node-0001"])

    def test_reconcile_300_unsettled_runs_linear_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d602-unsettled-") as tmp:
            state_dir = Path(os.path.realpath(tmp)) / "state"
            ledger = Ledger(str(state_dir))
            events = self._build_mixed_ledger_events(300, unsettled_indices=range(300))
            ledger.append_many(events)

            after_slice_sizes: list[int] = []
            orig_unsettled = remote_dispatch._unsettled_released_orca_failure

            def spy_unsettled(after, sub_ev):
                after_slice_sizes.append(len(after))
                return orig_unsettled(after, sub_ev)

            with mock.patch.object(remote_dispatch, "_record_remote_gateway_usage"), mock.patch.object(
                cli, "_collect_unsettled_released_orca_indexed", wraps=cli._collect_unsettled_released_orca_indexed,
            ) as mock_idx, mock.patch.object(
                remote_dispatch, "_collect_unsettled_released_orca_events",
                wraps=remote_dispatch._collect_unsettled_released_orca_events,
            ) as mock_naive, mock.patch.object(
                remote_dispatch, "_unsettled_released_orca_failure", side_effect=spy_unsettled,
            ), mock.patch.object(
                ledger, "append_many", wraps=ledger.append_many,
            ) as mock_append_many, mock.patch.object(
                ledger, "append", wraps=ledger.append,
            ) as mock_append:
                t0 = time.perf_counter()
                cli._reconcile_released_workers(ledger)
                elapsed_s = time.perf_counter() - t0
            # Deterministic O(N) complexity: indexed pass only, per-node slices (not full ledger), single batched write.
            self.assertEqual(mock_idx.call_count, 2)
            self.assertEqual(mock_naive.call_count, 0)
            self.assertEqual(mock_append_many.call_count, 1)
            self.assertEqual(mock_append.call_count, 0)
            self.assertTrue(after_slice_sizes)
            self.assertLessEqual(max(after_slice_sizes), 4)
            self.assertLessEqual(sum(after_slice_sizes), len(events) * 2)
            self.assertLess(elapsed_s, 10.0, f"300 unsettled reconcile took {elapsed_s:.3f}s")
            after = ledger.read_events()
            # 300 nodes * 2 settlement events (receipt + release) = 600 appended events.
            self.assertEqual(len(after), len(events) + 600)
            # Second pass is an instant no-op (only 1 indexed scan, 0 writes).
            with mock.patch.object(
                cli, "_collect_unsettled_released_orca_indexed", wraps=cli._collect_unsettled_released_orca_indexed,
            ) as mock_idx_noop, mock.patch.object(
                ledger, "append_many", wraps=ledger.append_many,
            ) as mock_noop_write:
                cli._reconcile_released_workers(ledger)
            self.assertEqual(mock_idx_noop.call_count, 1)
            self.assertEqual(mock_noop_write.call_count, 0)
            self.assertEqual(len(ledger.read_events()), len(after))

    def test_negative_corrupt_submit_still_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-c8b-d602-neg-") as tmp:
            state_dir = Path(os.path.realpath(tmp)) / "state"
            ledger = Ledger(str(state_dir))
            os.makedirs(state_dir, exist_ok=True)
            (state_dir / "ledger.jsonl").write_text(
                json.dumps({"type": "submit", "node": "bad-node", "status": "submitted", "placement": "remote-a", "agent": []}) + "\n",
                encoding="utf-8",
            )
            rc, rows, _ = _run_cli(["--state-dir", str(state_dir), "status"])
            self.assertEqual(rc, 2)
            self.assertEqual(rows, [{"error": "unhashable type: 'list'"}])


class D604RouteLockScopeAndLazyImportsTests(CliFlowMixin, unittest.TestCase):
    """(D) D6-04: readings.snapshot runs outside ledger.exclusive_lock() with TOCTOU guard, and heavy modules load lazily."""

    REPO = "example/repo"

    def _probe_ledger_lock_free(self) -> bool:
        lock_path = Path(Ledger(self.state).lock_path)
        if not lock_path.exists():
            return True
        with open(lock_path, "r+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return True
            except BlockingIOError:
                return False

    def test_readings_snapshot_runs_strictly_outside_ledger_exclusive_lock(self) -> None:
        self.intake_plan_claim()
        snap = self.fresh_snapshot()
        lock_free_during_snapshot: list[bool] = []
        lock_held_during_append: list[bool] = []

        def fake_snapshot(**_kwargs):
            lock_free_during_snapshot.append(self._probe_ledger_lock_free())
            return snap

        real_append = Ledger.append

        def spy_append(ledger_self, event):
            if event.get("type") == "route":
                lock_held_during_append.append(not self._probe_ledger_lock_free())
            return real_append(ledger_self, event)

        with mock.patch("workro.cli.readings.snapshot", side_effect=fake_snapshot), \
             mock.patch.object(Ledger, "append", spy_append):
            code, rows, err = self.invoke("route", "impl-1")

        self.assertEqual(code, 0, (rows, err))
        self.assertTrue(rows[0]["routed"])
        self.assertEqual(lock_free_during_snapshot, [True], "readings.snapshot() ran while ledger.exclusive_lock() was held")
        self.assertEqual(lock_held_during_append, [True], "route ledger.append() must still run under ledger.exclusive_lock()")

    def test_negative_toctou_concurrent_submit_during_snapshot_refuses_route_without_append(self) -> None:
        claim = self.intake_plan_claim()
        snap = self.fresh_snapshot()

        def concurrent_submit_during_snapshot(**_kwargs):
            # Lock must be free so a concurrent writer can append a submit while snapshot runs.
            self.assertTrue(self._probe_ledger_lock_free())
            Ledger(self.state).append({
                "type": "submit",
                "node": "impl-1",
                "graph": "impl-1",
                "node_type": "implement",
                "status": "submitted",
                "state": "submitted",
                "placement": "local",
                "agent": "claude",
                "family": "anthropic",
                "attempt": claim["attempt"],
                "fence": claim["fence"],
                "sample_ref": "ctx_concurrent_submit",
                "timestamp": time.time(),
            })
            return snap

        with mock.patch("workro.cli.readings.snapshot", side_effect=concurrent_submit_during_snapshot):
            code, rows, _ = self.invoke("route", "impl-1")

        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["routed"], False)
        self.assertEqual(rows[0]["reason"], "already_submitted")
        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

    def test_negative_toctou_concurrent_release_during_snapshot_refuses_route_without_append(self) -> None:
        claim = self.intake_plan_claim()
        snap = self.fresh_snapshot()

        def concurrent_release_during_snapshot(**_kwargs):
            self.assertTrue(self._probe_ledger_lock_free())
            Ledger(self.state).append({
                "type": "release",
                "node": "impl-1",
                "graph": "impl-1",
                "node_type": "implement",
                "status": "released",
                "reason": "operator released concurrently",
                "attempt": claim["attempt"],
                "fence": claim["fence"],
                "timestamp": time.time(),
            })
            return snap

        with mock.patch("workro.cli.readings.snapshot", side_effect=concurrent_release_during_snapshot):
            code, rows, _ = self.invoke("route", "impl-1")

        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["routed"], False)
        self.assertEqual(rows[0]["reason"], "node_not_claimed")
        self.assertFalse(any(ev.get("type") == "route" for ev in Ledger(self.state).read_events()))

    def test_help_and_fresh_import_leave_heavy_modules_unloaded(self) -> None:
        heavy = {
            "workro.deploy_hosts",
            "workro.route",
            "workro.readings",
            "workro.keyallow",
            "workro.plan_check",
            "workro.notify",
            "workro.host_reservations",
            "workro.engine_checkout",
            "workro.engine_pin",
            "workro.lane_probe",
            "workro.gateway_usage",
            "workro.host_busy",
            "workro.scheduler",
            "workro.accept_core",
        }
        script = (
            "import contextlib, io, json, sys, workro.cli as cli\n"
            "try:\n"
            "    with contextlib.redirect_stdout(io.StringIO()):\n"
            "        cli.main(['--help'])\n"
            "except SystemExit as exc:\n"
            "    assert exc.code == 0\n"
            "print(json.dumps(sorted(sys.modules)))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "PYTHONPATH": str(SRC)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        loaded = set(json.loads(proc.stdout))
        self.assertEqual(heavy & loaded, set(), f"unexpected eager imports on --help: {sorted(heavy & loaded)}")

    def test_lazy_monkeypatch_compatibility_for_cli_attributes(self) -> None:
        script = (
            "from unittest.mock import patch\n"
            "import workro.cli as cli\n"
            "with patch.object(cli, 'load_config', return_value={'ok': True}):\n"
            "    assert cli._lazy_attr('load_config')() == {'ok': True}\n"
            "with patch.object(cli, 'route_node', return_value={'placement': 'local'}):\n"
            "    assert cli._lazy_attr('route_node')() == {'placement': 'local'}\n"
            "with patch('workro.cli.readings.snapshot', return_value={'taken_at': 't'}) as snap:\n"
            "    assert cli._lazy_attr('readings').snapshot() == {'taken_at': 't'}\n"
            "    snap.assert_called_once()\n"
            "with patch.object(cli.deploy_hosts, 'configured_hosts', return_value=[]):\n"
            "    assert cli._lazy_attr('deploy_hosts').configured_hosts() == []\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "PYTHONPATH": str(SRC)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
