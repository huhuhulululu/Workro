"""Regression tests for Card 7 (Wave 3 P1):
- D1-01: emit_task_specs symlink overlap detection with resolved_checkout
- D1-02: intake_split._raise_risk symlink canonicalization for high_risk_paths
- D1-03: split_worker / exec_local OAuth pending guard cleanup on pre-runner exceptions
- D3-10: upfront rejection of unmergeable multi-parent file/interface diamond DAGs

Synthetic fixtures only: no real hostnames, emails, keys, or personal paths.
"""

from __future__ import annotations

import argparse
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from typing import Any, Dict, List, Optional

from tests._helpers_accept_exec import E_BASE_SHA as BASE_SHA, _make_valid_dispatch, run_exec
from tests.cli_harness import write_synthetic_repo_policy
import tests.test_oauth_codex_select as oauth_select_mod
import tests.test_oauth_followup as oauth_followup_mod
from tests._helpers_intake_split import _git_env, _task
from workro import cli, dispatch, entry, exec_local, intake_split, plan_check, route, split_worker
from workro.exec_local import CommandResult, execute_local
from workro.intake_split import SplitRefused
from workro.ledger import Ledger
from workro.scheduler_graph import GraphError


def _edge(producer: str, kind: str, ref: str) -> Dict[str, Any]:
    return {"id": producer, "evidence": {"kind": kind, "ref": ref}}


def _plan_task(
    task_id: str,
    allowed_files: List[str],
    *,
    depends_on: Optional[List[Any]] = None,
    reads: Optional[List[str]] = None,
    imports: Optional[List[str]] = None,
    owned_interfaces: Optional[List[str]] = None,
    shared_resources: Optional[List[str]] = None,
    risk: str = "small",
    est_lines: int = 25,
) -> Dict[str, Any]:
    task: Dict[str, Any] = {
        "id": task_id,
        "title": f"Implement {task_id}",
        "task_prompt": f"Update {task_id} cleanly.",
        "allowed_files": list(allowed_files),
        "verify": ["python3 --version"],
        "risk": risk,
        "est_lines": est_lines,
        "depends_on": list(depends_on) if depends_on is not None else [],
    }
    if reads is not None:
        task["reads"] = list(reads)
    if imports is not None:
        task["imports"] = list(imports)
    if owned_interfaces is not None:
        task["owned_interfaces"] = list(owned_interfaces)
    if shared_resources is not None:
        task["shared_resources"] = list(shared_resources)
    return task


def _init_git_checkout(root: Path, files: Dict[str, str], symlinks: Dict[str, str]) -> tuple[Path, str]:
    repo = root / "repo"
    home = root / "home"
    repo.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    env = _git_env(str(home))
    git = lambda *a: subprocess.run(
        ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *a],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    git("init", "-q", str(repo))
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    for link_rel, target in symlinks.items():
        link_path = repo / link_rel
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.symlink_to(target)
    git("-C", str(repo), "add", "--", *sorted([*files, *symlinks]))
    git("-C", str(repo), "commit", "-q", "-m", "fixture")
    return repo, git("-C", str(repo), "rev-parse", "HEAD").strip()


class TestEmitSymlinkOverlap(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-d101-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.checkout = self.root / "checkout"
        (self.checkout / "src" / "pkg").mkdir(parents=True)
        (self.checkout / "src" / "pkg" / "real.py").write_text("x = 1\n", encoding="utf-8")
        (self.checkout / "src" / "pkg" / "alias.py").symlink_to("real.py")
        (self.checkout / "alias_pkg").symlink_to(Path("src") / "pkg", target_is_directory=True)

    def test_emit_rejects_file_and_dir_symlink_overlap_without_writing_files(self) -> None:
        cases = (
            (
                "file_symlink_alias",
                {
                    "tasks": [
                        _plan_task("alpha", ["src/pkg/real.py"]),
                        _plan_task("beta", ["src/pkg/alias.py"]),
                    ],
                },
            ),
            (
                "dir_symlink_vs_glob",
                {
                    "tasks": [
                        _plan_task("alpha", ["src/pkg/*.py"]),
                        _plan_task("beta", ["alias_pkg/real.py"]),
                    ],
                },
            ),
            (
                "dir_symlink_glob_vs_exact",
                {
                    "tasks": [
                        _plan_task("alpha", ["alias_pkg/*.py"]),
                        _plan_task("beta", ["src/pkg/real.py"]),
                    ],
                },
            ),
        )
        for label, plan_doc in cases:
            with self.subTest(case=label):
                out_dir = self.root / f"out-{label}"
                with self.assertRaisesRegex(ValueError, "file_overlap"):
                    plan_check.emit_task_specs(plan_doc, out_dir, checkout=self.checkout)
                self.assertFalse(out_dir.exists())

    def test_emit_rejects_escaping_symlink_and_allows_ordered_symlink_alias(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.py").write_text("y = 2\n", encoding="utf-8")
        (self.checkout / "escape_dir").symlink_to(outside, target_is_directory=True)

        bad_out = self.root / "out-escape"
        with self.assertRaisesRegex(ValueError, "outside the repo checkout"):
            plan_check.emit_task_specs(
                {"tasks": [_plan_task("alpha", ["escape_dir/secret.py"])]},
                bad_out,
                checkout=self.checkout,
            )
        self.assertFalse(bad_out.exists())

        ordered = {
            "tasks": [
                _plan_task("alpha", ["src/pkg/real.py"]),
                _plan_task(
                    "beta",
                    ["src/pkg/alias.py"],
                    reads=["src/pkg/real.py"],
                    depends_on=[_edge("alpha", "file", "src/pkg/real.py")],
                ),
            ],
        }
        ok_out = self.root / "out-ordered"
        paths = plan_check.emit_task_specs(ordered, ok_out, checkout=self.checkout)
        self.assertEqual([p.stem for p in paths], ["alpha", "beta"])


class TestHighRiskSymlinkRaise(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-d102-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        write_synthetic_repo_policy(self.cfg_dir, "example/repo", entry={"local_only": True, "repo_class": "normal"})
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {"example/repo": {"high_risk_paths": ["src/sensitive/"]}}}),
            encoding="utf-8",
        )
        self.repo, self.base_sha = _init_git_checkout(
            self.root,
            files={
                "src/sensitive/core.py": "def critical():\n    return 1\n",
                "src/pkg/benign.py": "def helper():\n    return 2\n",
            },
            symlinks={
                "src/safe_alias.py": "sensitive/core.py",
                "safe_dir": "src/sensitive",
                "src/benign_alias.py": "pkg/benign.py",
            },
        )
        env_patch = patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg_dir)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_apply_repo_policy_raises_risk_through_file_and_dir_symlinks(self) -> None:
        for allowed in (["src/safe_alias.py"], ["safe_dir/core.py"], ["safe_dir/*.py"]):
            for initial_risk in ("small", "normal"):
                with self.subTest(allowed=allowed, risk=initial_risk):
                    plan = {"tasks": [{**_task("alpha", allowed), "risk": initial_risk}]}
                    notices = intake_split._apply_repo_policy(
                        plan, "example/repo", data_level="local_only", announce=False, checkout=self.repo,
                    )
                    self.assertEqual(plan["tasks"][0]["risk"], "high")
                    self.assertEqual(
                        notices,
                        ["task 'alpha' may touch high-risk path 'src/sensitive/': it gets the reviews of tier high\n"],
                    )

        # Symlink pointing to a non-high-risk file must not raise risk.
        benign_plan = {"tasks": [{**_task("beta", ["src/benign_alias.py"]), "risk": "normal"}]}
        notices = intake_split._apply_repo_policy(
            benign_plan, "example/repo", data_level="local_only", announce=False, checkout=self.repo,
        )
        self.assertEqual(benign_plan["tasks"][0]["risk"], "normal")
        self.assertEqual(notices, [])

    def test_check_candidate_raises_risk_on_symlink_alias_to_high_risk_dir(self) -> None:
        plan = {
            "tasks": [
                {
                    **_task("alpha", ["src/safe_alias.py"]),
                    "verify": ["python3 --version"],
                    "task_prompt": "Update src/safe_alias.py only.",
                    "risk": "normal",
                },
            ],
        }
        candidate, notices = intake_split._check_candidate(
            plan, "example/repo", "local_only", str(self.repo), self.base_sha,
        )
        self.assertEqual(candidate["tasks"][0]["risk"], "high")
        self.assertEqual(
            notices,
            ["task 'alpha' may touch high-risk path 'src/sensitive/': it gets the reviews of tier high\n"],
        )


class TestOAuthGuardCleanup(unittest.TestCase):
    def test_split_worker_save_state_oserror_clears_guard_under_lock_and_unblocks_future_launches(self) -> None:
        raw_id = "raw-codex-d103-1"
        handle = oauth_select_mod._oauth_handle(raw_id)
        with oauth_select_mod._real_temp_dir() as root:
            cfg_dir, state_dir = oauth_followup_mod._write_split_env(root)
            lock_path = cfg_dir / ".orca-oauth-select.lock"
            pending_path = cfg_dir / ".orca-oauth-pending.json"
            decision = {
                "placement": "local",
                "lane_id": "codex-oauth-local",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": handle,
            }

            finalize_calls: List[Dict[str, Any]] = []
            orig_finalize = exec_local._finalize_orca_oauth_codex_launch

            def _spy_finalize(*args: Any, **kwargs: Any) -> Any:
                finalize_calls.append({
                    "locked": oauth_select_mod._is_flock_held_by_another_fd(lock_path),
                    "status": kwargs.get("status"),
                    "submitted": kwargs.get("submitted"),
                })
                return orig_finalize(*args, **kwargs)

            orig_save = split_worker._save_state

            def _failing_save(wd: Path, st: Dict[str, Any]) -> None:
                if st.get("status") == "starting":
                    raise OSError(errno.ENOSPC, "synthetic disk full")
                orig_save(wd, st)

            runner1 = oauth_followup_mod._make_split_runner(accounts=[{"id": raw_id}])
            clock = oauth_select_mod.FakeClock()
            with patch.object(split_worker, "_save_state", side_effect=_failing_save), \
                    patch.object(exec_local, "_finalize_orca_oauth_codex_launch", side_effect=_spy_finalize):
                src1 = split_worker.worker_reply_source(
                    state_dir,
                    config_dir=cfg_dir,
                    runner=runner1,
                    timeout_s=60.0,
                    poll_s=1.0,
                    clock=clock.monotonic,
                    sleep=clock.sleep,
                )
                with self.assertRaises(SplitRefused) as ctx:
                    src1(oauth_followup_mod._brief("d103-fail"), {"repo": "example/repo", "data_level": "local_only"}, decision)
                self.assertEqual(ctx.exception.kind, "split_state_unreadable")

            self.assertEqual(runner1.counts["start"], 0)
            self.assertEqual(finalize_calls, [{"locked": True, "status": "rejected", "submitted": False}])
            self.assertFalse(pending_path.exists())
            self.assertFalse(oauth_select_mod._is_flock_held_by_another_fd(lock_path))
            self.assertEqual(oauth_followup_mod._seat_count(cfg_dir), 0)

            # Subsequent split launch must succeed (not deadlocked with orca_oauth_binding_unconfirmed).
            runner2 = oauth_followup_mod._make_split_runner(accounts=[{"id": raw_id}])
            src2 = split_worker.worker_reply_source(
                state_dir,
                config_dir=cfg_dir,
                runner=runner2,
                timeout_s=60.0,
                poll_s=1.0,
                clock=clock.monotonic,
                sleep=clock.sleep,
            )
            reply = src2(oauth_followup_mod._brief("d103-ok"), {"repo": "example/repo", "data_level": "local_only"}, decision)
            self.assertEqual(json.loads(reply), oauth_followup_mod._synth_plan())
            self.assertEqual(runner2.counts["start"], 1)
            self.assertFalse(pending_path.exists())

    def test_exec_local_pre_runner_exception_clears_guard_while_in_runner_exception_keeps_guard(self) -> None:
        raw_id = "raw-codex-d103-exec"
        handle = oauth_select_mod._oauth_handle(raw_id)
        with oauth_select_mod._real_temp_dir() as root:
            h = oauth_select_mod._setup_oauth_env(root)
            pending_path = h.config_dir / ".orca-oauth-pending.json"
            runner1 = oauth_select_mod._wrap_oauth_runner(h, accounts=[{"id": raw_id}])

            pre_calls = {"n": 0, "pending_seen": False}

            def _pre_submit_boom() -> Optional[str]:
                pre_calls["n"] += 1
                if pre_calls["n"] == 2:
                    pre_calls["pending_seen"] = pending_path.exists()
                    raise RuntimeError("pre-submit hook failed before runner")
                return None

            with self.assertRaises(RuntimeError):
                run_exec(
                    h,
                    runner1,
                    task_id="task-d103-pre",
                    node_id="n-d103-pre",
                    account_handle=handle,
                    now=1700000100.0,
                    pre_submit_check=_pre_submit_boom,
                )
            # Pending guard existed before boom, runner never invoked -> guard cleared cleanly.
            self.assertTrue(pre_calls["pending_seen"])
            self.assertFalse(
                any(cmd[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in cmd for cmd in runner1.seq)
            )
            self.assertFalse(pending_path.exists())

            # Fail-closed guarantee preserved when crash happens INSIDE worker-start.
            class _InRunnerCrash(BaseException):
                pass

            runner2 = oauth_select_mod._wrap_oauth_runner(
                h,
                accounts=[{"id": raw_id}],
                worker_start_exc=_InRunnerCrash("killed during worker-start"),
            )
            with self.assertRaises(_InRunnerCrash):
                run_exec(
                    h,
                    runner2,
                    task_id="task-d103-mid",
                    node_id="n-d103-mid",
                    account_handle=handle,
                    now=1700000101.0,
                )
            self.assertTrue(pending_path.exists())
            doc = json.loads(pending_path.read_text(encoding="utf-8"))
            self.assertIsNone(doc["dispatch_id"])
            self.assertEqual(doc["reason"], "orca_oauth_launch_in_progress")

            # Subsequent Codex launch must remain fail-closed with orca_oauth_binding_unconfirmed.
            runner3 = oauth_select_mod._wrap_oauth_runner(h, accounts=[{"id": raw_id}])
            res3 = run_exec(
                h,
                runner3,
                task_id="task-d103-after",
                node_id="n-d103-after",
                account_handle=handle,
                now=1700000102.0,
            )
            self.assertEqual((res3.status, res3.reason, res3.submitted), ("before_submit_point", "orca_oauth_binding_unconfirmed", False))
            self.assertFalse(
                any(cmd[:3] == ["orca", "orchestration", "worker-start"] and "--help" not in cmd for cmd in runner3.seq)
            )


class TestDiamondBaseCheck(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-d310-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.validate_wave = Mock(wraps=dispatch.validate_batch_specs)

    def _diamond_tasks(self, *, edge_kind: str = "interface") -> List[Dict[str, Any]]:
        if edge_kind == "file":
            return [
                _plan_task("a", ["src/a.py"]),
                _plan_task("b", ["src/b.py"], reads=["src/a.py"], depends_on=[_edge("a", "file", "src/a.py")]),
                _plan_task("c", ["src/c.py"], reads=["src/a.py"], depends_on=[_edge("a", "file", "src/a.py")]),
                _plan_task(
                    "d",
                    ["src/d.py"],
                    reads=["src/b.py", "src/c.py"],
                    depends_on=[_edge("b", "file", "src/b.py"), _edge("c", "file", "src/c.py")],
                ),
            ]
        return [
            _plan_task("a", ["src/a.py"], owned_interfaces=["api.a"]),
            _plan_task(
                "b", ["src/b.py"], owned_interfaces=["api.b"], imports=["api.a"],
                depends_on=[_edge("a", "interface", "api.a")],
            ),
            _plan_task(
                "c", ["src/c.py"], owned_interfaces=["api.c"], imports=["api.a"],
                depends_on=[_edge("a", "interface", "api.a")],
            ),
            _plan_task(
                "d", ["src/d.py"], imports=["api.b", "api.c"],
                depends_on=[_edge("b", "interface", "api.b"), _edge("c", "interface", "api.c")],
            ),
        ]

    def _write_specs(self, subdir: str, tasks: List[Dict[str, Any]]) -> List[str]:
        target_dir = self.root / subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        paths: List[str] = []
        for task in tasks:
            spec = {k: v for k, v in task.items() if k != "task_prompt"}
            spec["task_file"] = f"{task['id']}.md"
            path = target_dir / f"spec-{task['id']}.json"
            path.write_text(json.dumps(spec), encoding="utf-8")
            paths.append(str(path))
        return paths

    def test_prepare_dependency_batch_rejects_unmergeable_diamonds_before_validate_wave(self) -> None:
        for kind in ("interface", "file"):
            with self.subTest(diamond_kind=kind):
                self.validate_wave.reset_mock()
                paths = self._write_specs(f"diamond-{kind}", self._diamond_tasks(edge_kind=kind))
                with self.assertRaises(GraphError) as ctx:
                    plan_check.prepare_dependency_batch(
                        paths,
                        "example/fixture",
                        self.validate_wave,
                        route.parse_run_placement_constraint,
                    )
                self.assertEqual(ctx.exception.code, "unmergeable_dependency_base")
                self.assertIn("'d'", str(ctx.exception))
                self.assertIn("'b'", str(ctx.exception))
                self.assertIn("'c'", str(ctx.exception))
                self.validate_wave.assert_not_called()

        # Resource edge between B and C does NOT propagate base tip, so D depending on B and C via interface is still unmergeable.
        self.validate_wave.reset_mock()
        resource_ordered = [
            _plan_task("b", ["src/b.py"], owned_interfaces=["api.b"], shared_resources=["deploy:fx"]),
            _plan_task(
                "c", ["src/c.py"], owned_interfaces=["api.c"], shared_resources=["deploy:fx"],
                depends_on=[_edge("b", "resource", "deploy_target:fx")],
            ),
            _plan_task(
                "d", ["src/d.py"], imports=["api.b", "api.c"],
                depends_on=[_edge("b", "interface", "api.b"), _edge("c", "interface", "api.c")],
            ),
        ]
        paths_res = self._write_specs("diamond-resource-parent", resource_ordered)
        with self.assertRaises(GraphError) as ctx_res:
            plan_check.prepare_dependency_batch(
                paths_res,
                "example/fixture",
                self.validate_wave,
                route.parse_run_placement_constraint,
            )
        self.assertEqual(ctx_res.exception.code, "unmergeable_dependency_base")
        self.validate_wave.assert_not_called()

    def test_prepare_dependency_batch_accepts_linearized_mixed_and_emit_keeps_go_wave_diamonds(self) -> None:
        # Linearized chain with transitive edge (B -> C via interface; D depends on B and C) IS valid: C covers B.
        linearized = [
            _plan_task("a", ["src/a.py"], owned_interfaces=["api.a"]),
            _plan_task(
                "b", ["src/b.py"], owned_interfaces=["api.b"], imports=["api.a"],
                depends_on=[_edge("a", "interface", "api.a")],
            ),
            _plan_task(
                "c", ["src/c.py"], owned_interfaces=["api.c"], imports=["api.b"],
                depends_on=[_edge("b", "interface", "api.b")],
            ),
            _plan_task(
                "d", ["src/d.py"], imports=["api.b", "api.c"],
                depends_on=[_edge("b", "interface", "api.b"), _edge("c", "interface", "api.c")],
            ),
        ]
        paths_lin = self._write_specs("ok-linearized", linearized)
        dag_lin = plan_check.prepare_dependency_batch(
            paths_lin,
            "example/fixture",
            self.validate_wave,
            route.parse_run_placement_constraint,
        )
        self.assertIsNotNone(dag_lin)

        # Mixed join: one interface edge + one resource edge -> single file/interface parent -> valid.
        mixed_join = [
            _plan_task("b", ["src/b.py"], owned_interfaces=["api.b"]),
            _plan_task("c", ["src/c.py"], shared_resources=["deploy:fx"]),
            _plan_task(
                "d", ["src/d.py"], imports=["api.b"], shared_resources=["deploy:fx"],
                depends_on=[_edge("b", "interface", "api.b"), _edge("c", "resource", "deploy_target:fx")],
            ),
        ]
        paths_mix = self._write_specs("ok-mixed", mixed_join)
        dag_mix = plan_check.prepare_dependency_batch(
            paths_mix,
            "example/fixture",
            self.validate_wave,
            route.parse_run_placement_constraint,
        )
        self.assertIsNotNone(dag_mix)

        # emit_task_specs still allows fan-out/fan-in diamonds for wave-by-wave `workro go` execution.
        emitted = plan_check.emit_task_specs({"tasks": self._diamond_tasks(edge_kind="interface")}, self.root / "go-wave-diamond")
        self.assertEqual([p.stem for p in emitted], ["a", "b", "c", "d"])

    def test_production_batch_entry_points_reject_diamond_upfront_while_go_waves_accept(self) -> None:
        cfg_dir = self.root / "prod-cfg"
        cfg_dir.mkdir()
        repo_dir = self.root / "prod-repo"
        repo_dir.mkdir()
        state_dir = self.root / "prod-state"
        driver = self.root / "bin" / "workro-run"
        driver.parent.mkdir(parents=True)
        driver.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (self.root / "config").mkdir()
        (self.root / "config" / "limits.json").write_text(json.dumps({"local_workers": [1, 2]}), encoding="utf-8")
        (cfg_dir / "limits.json").write_text(json.dumps({"local_workers": [1, 2]}), encoding="utf-8")
        (cfg_dir / "local-exec.json").write_text(
            json.dumps({"repos": {"example/fixture": str(repo_dir)}}),
            encoding="utf-8",
        )
        write_synthetic_repo_policy(cfg_dir, "example/fixture")

        for kind in ("interface", "file"):
            with self.subTest(diamond_kind=kind):
                paths = self._write_specs(f"prod-diamond-{kind}", self._diamond_tasks(edge_kind=kind))
                args = argparse.Namespace(
                    task_spec=paths,
                    repo="example/fixture",
                    data_level="normal",
                    config_dir=str(cfg_dir),
                    state_dir=str(state_dir),
                    risk="small",
                    run_id=f"batch-{kind}",
                    base_branch="main",
                    base_sha=None,
                    plan_file=None,
                    poll_interval=0.01,
                    timeout=10.0,
                    implement_placement=None,
                    no_rework=False,
                    scope_check_off=True,
                    retry_failed=False,
                )
                run_task = Mock(side_effect=AssertionError("must not launch worker"))
                pool_factory = Mock(side_effect=AssertionError("must not create worker pool"))
                run_json = Mock(side_effect=AssertionError("must not invoke run_json"))

                # 1. Direct batch execution (`plan_check.run_task_specs`) rejects upfront with production defaults.
                with self.assertRaises(GraphError) as ctx_run:
                    plan_check.run_task_specs(
                        args,
                        ["--repo", "example/fixture", "--data-level", "normal"],
                        ("normal", "local_only", "phi"),
                        driver,
                        run_task,
                        pool_factory,
                        run_json,
                    )
                self.assertEqual(ctx_run.exception.code, "unmergeable_dependency_base")
                run_task.assert_not_called()
                pool_factory.assert_not_called()
                self.assertFalse(state_dir.exists())

                # 2. Preflight entry point (`cli.run_task_specs_preflighted`) rejects upfront when Orca env is missing
                #    (before raising preflight: orca_session_env_missing) AND when Orca env is present.
                for orca_err in ("orca_session_env_missing (synthetic)", None):
                    with self.subTest(orca_err=orca_err):
                        with patch.object(cli, "orca_session_env_error", return_value=orca_err):
                            with self.assertRaises(GraphError) as ctx_pre:
                                cli.run_task_specs_preflighted(
                                    args,
                                    ["--repo", "example/fixture", "--data-level", "normal"],
                                    ("normal", "local_only", "phi"),
                                    driver,
                                    run_task,
                                    pool_factory,
                                    run_json,
                                    {"PATH": os.environ.get("PATH", "")},
                                )
                        self.assertEqual(ctx_pre.exception.code, "unmergeable_dependency_base")
                        run_task.assert_not_called()
                        pool_factory.assert_not_called()
                        self.assertFalse(state_dir.exists())

        # 3. Wave-by-wave `workro go` (`emit_task_specs` + per-wave `_write_wave_specs` with `strip_deps=True`)
        #    continues to accept fanout-fanin diamonds wave by wave under production defaults.
        plan_dir = self.root / "go-wave-plan"
        emitted_paths = plan_check.emit_task_specs({"tasks": self._diamond_tasks(edge_kind="interface")}, plan_dir)
        emitted_by_id = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in emitted_paths}
        go_run_dir = self.root / "go-wave-run"
        go_run_dir.mkdir()
        seen: List[str] = []
        for wave_idx, wave_ids in enumerate((["a"], ["b", "c"], ["d"]), 1):
            wave_specs = [emitted_by_id[node] for node in wave_ids]
            wave_paths = entry._write_wave_specs(
                go_run_dir,
                wave_specs,
                "normal",
                existing=seen,
                strip_deps=(wave_idx > 1),
                pinned=False,
            )
            seen.extend(wave_paths)
            self.validate_wave.reset_mock()
            dag = plan_check.prepare_dependency_batch(
                wave_paths,
                "example/fixture",
                self.validate_wave,
                route.parse_run_placement_constraint,
            )
            self.assertIsNotNone(dag)
            self.assertEqual(sorted(dag[0].keys()), wave_ids)
            self.validate_wave.assert_called_once()


if __name__ == "__main__":
    unittest.main()
