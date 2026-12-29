"""Local disk free-space gate tests (synthetic fixtures and stubs only)."""

from __future__ import annotations

from contextlib import redirect_stderr
import copy
import inspect
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests._helpers_route import (
    account,
    digested_policy,
    lane,
    limits,
    orca_remote,
    rating,
    verified_writer,
)
from workro import dispatch, local_disk, rework_writer, route as workro_route

_ROOT = Path(__file__).resolve().parents[1]
_NOW_ISO = "2026-12-17T12:00:00+00:00"
_THRESHOLD = 3221225472
_CODEX_MODEL = "gpt-6.2-sol"
_CLAUDE_MODEL = "claude-fable-5-2"


def _statvfs_stub(*, bavail, frsize=4096, bsize=4096, bfree=None):
    return SimpleNamespace(
        f_bavail=bavail,
        f_frsize=frsize,
        f_bsize=bsize,
        f_bfree=bavail if bfree is None else bfree,
    )


def _route_env(
    *,
    node_type: str = "implement",
    include_remote: bool = True,
    include_second_local: bool = False,
    stage_constraint: str = "any",
    repo_local_only: bool = False,
    local_reading=None,
):
    lanes_list = [
        lane("codex-local", agent="codex", account_lane="codex", placement="local", priority=0),
    ]
    if include_second_local:
        lanes_list.append(
            lane("claude-local", agent="claude", account_lane="claude", placement="local", priority=1),
        )
    if include_remote:
        lanes_list.append(
            lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", priority=5),
        )
    ratings_list = [
        rating(f"{node_type}-codex", task_type=node_type, agent="codex", family="openai",
               group="openai", model=_CODEX_MODEL, priority=0),
    ]
    if include_second_local:
        ratings_list.append(
            rating(f"{node_type}-claude", task_type=node_type, agent="claude", family="anthropic",
                   group="anthropic", model=_CLAUDE_MODEL, priority=1),
        )
    policy_entry = {"local_only": repo_local_only}
    legacy = {"repos": {"synth/repo": dict(policy_entry)}}
    cfg = {
        "routing": {
            "ratings": ratings_list,
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-o1"], "anthropic": ["acct-a1"]},
        },
        "lanes": {
            "stages": [
                {"name": "build", "placement_constraint": stage_constraint},
                {"name": "review", "placement_constraint": stage_constraint},
            ],
            "lanes": lanes_list,
        },
        "repo_policy": digested_policy({"synth/repo": policy_entry}, legacy=legacy, blank_sha=True),
        "limits": limits(freshness_s=300, local_workers=[2, 3], external_procs=12),
        "readings_map": {
            "lanes": {
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        },
        "orca_remote": orca_remote(agents=("codex",), repo="synth/repo"),
    }
    accounts = [account("acct-o1", lane="codex", family="openai", group="openai")]
    if include_second_local:
        accounts.append(account("acct-a1", lane="claude", family="anthropic", group="anthropic"))
    snap = {
        "taken_at": _NOW_ISO,
        "accounts": accounts,
        "key_allow": [],
        "local": (
            {"state": "enough", "external_procs": 0, "active_workers": 0}
            if local_reading is None else local_reading
        ),
        "remote_load": {
            "host": "remote-a",
            "state": "ok",
            "load_1m": 0.5,
            "taken_at": _NOW_ISO,
            "reason": None,
        },
    }
    node = {
        "id": "node-disk-1",
        "type": node_type,
        "repo": "synth/repo",
        "risk": "normal",
        "data": {"repo_class": "normal", "task_local_only": False, "no_model_read": []},
    }
    if node_type == "review":
        node["stages"] = [{"name": "review"}]
        node["writer"] = verified_writer("google")
    else:
        node["stages"] = [{"name": "build"}]
        node["est_lines"] = 320
        node["owned_files"] = ["src/app.py"]
    return node, cfg, snap


def _disk_low_rows(result):
    return [row for row in (result.get("excluded") or []) if row.get("reason") == local_disk.LOCAL_DISK_LOW_REASON]


class LocalDiskReadingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-local-disk-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))

    def test_constants_match_3_gib_threshold(self):
        self.assertEqual(local_disk.MIN_LOCAL_FREE_BYTES, _THRESHOLD)
        self.assertEqual(local_disk.MIN_LOCAL_FREE_BYTES, 3 * 1024 * 1024 * 1024)
        self.assertEqual(local_disk.LOCAL_DISK_LOW_REASON, "local_disk_low")
        self.assertEqual(workro_route.LOCAL_DISK_LOW_REASON, "local_disk_low")

    def test_go_state_root_uses_env_when_set_else_default_under_home(self):
        custom_state = self.root / "custom-state"
        custom_state.mkdir()
        fake_home = self.root / "home"
        fake_home.mkdir()

        with patch.dict(os.environ, {"WORKRO_STATE_DIR": str(custom_state), "HOME": str(fake_home)}):
            self.assertEqual(os.path.realpath(local_disk.go_state_root()), str(custom_state))
            with patch.object(local_disk.os, "statvfs", return_value=_statvfs_stub(bavail=10, frsize=4096)) as statvfs:
                self.assertEqual(local_disk.local_free_bytes(), 40960)
            self.assertEqual(os.path.realpath(statvfs.call_args[0][0]), str(custom_state))

        for blank in (None, "", "   "):
            env = {"HOME": str(fake_home)}
            if blank is not None:
                env["WORKRO_STATE_DIR"] = blank
            with patch.dict(os.environ, env, clear=True):
                expected = os.path.join(str(fake_home), ".config", "workro", "state")
                self.assertEqual(local_disk.go_state_root(), expected)
                # Uncreated default state root walks up to the existing home directory on the same filesystem.
                with patch.object(local_disk.os, "statvfs", side_effect=os.statvfs) as statvfs:
                    measured = local_disk.local_free_bytes()
                self.assertIs(type(measured), int)
                self.assertGreaterEqual(measured, 0)
                self.assertEqual(os.path.realpath(statvfs.call_args[0][0]), str(fake_home))

    def test_local_free_bytes_prefers_f_frsize_and_falls_back_to_f_bsize(self):
        state_dir = self.root / "state"
        state_dir.mkdir()
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": str(state_dir)}):
            with patch.object(
                local_disk.os, "statvfs",
                return_value=_statvfs_stub(bavail=100, frsize=4096, bsize=1048576, bfree=999),
            ):
                self.assertEqual(local_disk.local_free_bytes(), 100 * 4096)
            with patch.object(
                local_disk.os, "statvfs",
                return_value=_statvfs_stub(bavail=50, frsize=0, bsize=8192),
            ):
                self.assertEqual(local_disk.local_free_bytes(), 50 * 8192)

    def test_local_free_bytes_fails_closed_on_errors_broken_symlink_and_bad_fields(self):
        state_dir = self.root / "state"
        state_dir.mkdir()
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": str(state_dir)}):
            with patch.object(local_disk.os, "statvfs", side_effect=OSError("io error")):
                self.assertIsNone(local_disk.local_free_bytes())
            for bad in (
                _statvfs_stub(bavail=-1, frsize=4096),
                _statvfs_stub(bavail=10, frsize=0, bsize=0),
                _statvfs_stub(bavail=True, frsize=4096),
                _statvfs_stub(bavail=10, frsize=False, bsize=4096),
                _statvfs_stub(bavail=10.5, frsize=4096),
                SimpleNamespace(f_bavail=None, f_frsize=4096, f_bsize=4096),
            ):
                with self.subTest(bad=bad), patch.object(local_disk.os, "statvfs", return_value=bad):
                    self.assertIsNone(local_disk.local_free_bytes())

        broken = self.root / "broken-state"
        os.symlink(str(self.root / "missing-target"), str(broken))
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": str(broken)}):
            self.assertIsNone(local_disk.local_free_bytes())

        linked_state = self.root / "linked-state"
        os.symlink(str(state_dir), str(linked_state))
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": str(linked_state)}):
            with patch.object(local_disk.os, "statvfs", return_value=_statvfs_stub(bavail=12, frsize=4096)) as statvfs:
                self.assertEqual(local_disk.local_free_bytes(), 12 * 4096)
            self.assertEqual(os.path.realpath(statvfs.call_args[0][0]), str(state_dir))

        regular_file = self.root / "not-a-dir"
        regular_file.write_text("x", encoding="utf-8")
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": str(regular_file / "state")}):
            self.assertIsNone(local_disk.local_free_bytes())

    def test_local_disk_exclusion_boundary_and_invalid_values(self):
        with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD):
            self.assertIsNone(local_disk.local_disk_exclusion())
        with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD + 1):
            self.assertIsNone(local_disk.local_disk_exclusion())

        for bad in (
            _THRESHOLD - 1,
            0,
            -1,
            None,
            True,
            False,
            float(_THRESHOLD),
            float("inf"),
            float("-inf"),
            float("nan"),
            str(_THRESHOLD),
        ):
            with self.subTest(reading=bad), patch.object(local_disk, "local_free_bytes", return_value=bad):
                self.assertEqual(local_disk.local_disk_exclusion(), "local_disk_low")

        with patch.object(local_disk, "local_free_bytes", side_effect=OSError("disk unreadable")):
            self.assertEqual(local_disk.local_disk_exclusion(), "local_disk_low")


class LocalDiskRouteTests(unittest.TestCase):
    def test_route_signature_is_unchanged(self):
        expected_head = [
            "node",
            "config",
            "snapshot",
            "now",
            "inflight_by_lane",
            "excluded_lanes",
            "review_excluded_families",
            "required_reviewer_families",
            "placement_constraint",
            "inflight_by_plane",
            "writer_stickiness",
            "allow_single_seat_last_resort",
            "review_excluded_accounts",
            "static_preflight",
            "load_by_lane",
            "load_by_plane",
        ]
        sig_params = inspect.signature(workro_route.route).parameters
        names = list(sig_params)
        self.assertEqual(names[: len(expected_head)], expected_head)
        for name in names[len(expected_head) :]:
            param = sig_params[name]
            with self.subTest(extra=name):
                self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY)
                self.assertIsNone(param.default)

        def _allowed_extra(param: inspect.Parameter) -> bool:
            return param.kind == inspect.Parameter.KEYWORD_ONLY and param.default is None

        self.assertFalse(_allowed_extra(inspect.Parameter("x", inspect.Parameter.POSITIONAL_OR_KEYWORD)))
        self.assertFalse(_allowed_extra(inspect.Parameter("x", inspect.Parameter.KEYWORD_ONLY, default=0)))
        self.assertTrue(_allowed_extra(inspect.Parameter("x", inspect.Parameter.KEYWORD_ONLY, default=None)))

    def test_at_threshold_local_candidate_remains_eligible(self):
        for node_type in ("implement", "review"):
            with self.subTest(node_type=node_type):
                node, cfg, snap = _route_env(node_type=node_type, include_remote=False)
                with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD):
                    result = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertIsNone(result.get("reason"), result)
                self.assertEqual((result.get("lane_id"), result.get("placement")), ("codex-local", "local"), result)
                self.assertEqual(_disk_low_rows(result), [])

    def test_one_byte_below_excludes_only_local_and_chooses_remote(self):
        for node_type in ("implement", "review"):
            with self.subTest(node_type=node_type):
                node, cfg, snap = _route_env(node_type=node_type, include_remote=True)
                with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD - 1):
                    result = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertIsNone(result.get("reason"), result)
                self.assertEqual((result.get("lane_id"), result.get("placement")), ("codex-remote", "remote-a"), result)
                disk_rows = _disk_low_rows(result)
                self.assertEqual(disk_rows, [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"}])
                self.assertFalse(
                    any(str(row.get("cand", "")).startswith("codex-remote") for row in result.get("excluded") or []),
                    result,
                )

    def test_only_local_candidates_returns_no_legal_candidate_with_local_disk_low(self):
        for node_type in ("implement", "review"):
            with self.subTest(node_type=node_type):
                node, cfg, snap = _route_env(
                    node_type=node_type,
                    include_remote=False,
                    include_second_local=True,
                )
                with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD - 1):
                    result = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertIsNone(result.get("placement"), result)
                self.assertEqual(result.get("reason"), "no_legal_candidate", result)
                expected = [
                    {"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"},
                    {"cand": f"claude-local/{_CLAUDE_MODEL}/acct-a1", "reason": "local_disk_low"},
                ]
                self.assertEqual(result.get("excluded"), expected)

    def test_local_disk_low_is_not_replaced_by_local_capacity_or_local_busy(self):
        busy_reading = {"state": "exhausted", "active_workers": 3, "external_procs": 12}
        for node_type in ("implement", "review"):
            with self.subTest(node_type=node_type):
                node, cfg, snap = _route_env(
                    node_type=node_type,
                    include_remote=False,
                    local_reading=busy_reading,
                )
                with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD - 1):
                    result = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertEqual(result.get("reason"), "no_legal_candidate", result)
                self.assertEqual(
                    result.get("excluded"),
                    [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"}],
                )

    def test_unreadable_and_non_integer_readings_refuse_local_only(self):
        cases = (
            ("missing", {"return_value": None}),
            ("oserror", {"side_effect": OSError("statvfs failed")}),
            ("bool_true", {"return_value": True}),
            ("float_threshold", {"return_value": float(_THRESHOLD)}),
            ("float_inf", {"return_value": float("inf")}),
            ("float_nan", {"return_value": float("nan")}),
            ("string", {"return_value": str(_THRESHOLD)}),
        )
        for name, patch_kw in cases:
            with self.subTest(case=name, pool="local_only"):
                node, cfg, snap = _route_env(node_type="implement", include_remote=False)
                with patch.object(local_disk, "local_free_bytes", **patch_kw):
                    result = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertIsNone(result.get("placement"), result)
                self.assertEqual(result.get("reason"), "no_legal_candidate", result)
                self.assertEqual(
                    result.get("excluded"),
                    [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"}],
                )
            with self.subTest(case=name, pool="local_and_remote"):
                node, cfg, snap = _route_env(node_type="implement", include_remote=True)
                with patch.object(local_disk, "local_free_bytes", **patch_kw):
                    result = workro_route.route(node, cfg, snap, _NOW_ISO)
                self.assertIsNone(result.get("reason"), result)
                self.assertEqual((result.get("lane_id"), result.get("placement")), ("codex-remote", "remote-a"), result)
                self.assertEqual(
                    _disk_low_rows(result),
                    [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"}],
                )

    def test_host_local_and_local_only_do_not_bypass_gate(self):
        def scenarios():
            # 1. Run constraint host:local
            node, cfg, snap = _route_env(include_remote=True)
            yield "run_host_local", node, cfg, snap, {"placement_constraint": "host:local"}
            # 2. Stage constraint host:local
            node, cfg, snap = _route_env(include_remote=True, stage_constraint="host:local")
            yield "stage_host_local", node, cfg, snap, {}
            # 3. Run constraint local_only
            node, cfg, snap = _route_env(include_remote=True)
            yield "run_local_only", node, cfg, snap, {"placement_constraint": "local_only"}
            # 4. Stage constraint local_only
            node, cfg, snap = _route_env(include_remote=True, stage_constraint="local_only")
            yield "stage_local_only", node, cfg, snap, {}
            # 5. Node data_level local_only
            node, cfg, snap = _route_env(include_remote=True)
            node["data_level"] = "local_only"
            yield "data_level_local_only", node, cfg, snap, {}
            # 6. Node task_local_only
            node, cfg, snap = _route_env(include_remote=True)
            node["data"]["task_local_only"] = True
            yield "task_local_only", node, cfg, snap, {}
            # 7. Repo policy local_only
            node, cfg, snap = _route_env(include_remote=True, repo_local_only=True)
            yield "repo_local_only", node, cfg, snap, {}

        for name, node, cfg, snap, kwargs in scenarios():
            with self.subTest(case=name):
                with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD):
                    allowed = workro_route.route(copy.deepcopy(node), copy.deepcopy(cfg), copy.deepcopy(snap), _NOW_ISO, **kwargs)
                self.assertIsNone(allowed.get("reason"), allowed)
                self.assertEqual(allowed.get("placement"), "local", allowed)

                with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD - 1):
                    blocked = workro_route.route(copy.deepcopy(node), copy.deepcopy(cfg), copy.deepcopy(snap), _NOW_ISO, **kwargs)
                self.assertIsNone(blocked.get("placement"), blocked)
                self.assertEqual(blocked.get("reason"), "no_legal_candidate", blocked)
                self.assertEqual(
                    _disk_low_rows(blocked),
                    [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"}],
                    blocked,
                )


class LocalDiskWaitAndDispatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-local-disk-dispatch-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "config"
        self.state_dir = self.root / "state"
        self.home_dir = self.root / "home"
        for directory in (self.cfg_dir, self.state_dir, self.home_dir):
            directory.mkdir()

    def test_rework_writer_capacity_clear_recognizes_local_disk_low(self):
        self.assertIn("local_disk_low", rework_writer._CAPACITY_REASONS)
        self.assertIn("local_busy", rework_writer._CAPACITY_REASONS)

        node, cfg, snap = _route_env(node_type="implement", include_remote=False)
        with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD - 1):
            blocked = workro_route.route(node, cfg, snap, _NOW_ISO)
        self.assertEqual(blocked.get("reason"), "no_legal_candidate", blocked)
        self.assertTrue(rework_writer.capacity_exclusion_can_clear(blocked["excluded"], str(self.cfg_dir)))

        # Negative control: non-capacity exclusions do not clear.
        self.assertFalse(
            rework_writer.capacity_exclusion_can_clear(
                [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "capacity_exhausted"}],
                str(self.cfg_dir),
            )
        )

    def test_driver_waits_and_retries_on_local_disk_low(self):
        driver = runpy.run_path(str(_ROOT / "bin" / "workro-run"))["main"].__globals__
        blocked = {
            "routed": False,
            "reason": "no_legal_candidate",
            "excluded": [{"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"}],
        }
        shell = Mock(
            side_effect=[
                subprocess.CompletedProcess([], 1, json.dumps(blocked), ""),
                subprocess.CompletedProcess([], 0, '{"routed": true}', ""),
            ]
        )
        with patch.dict(driver, {"sh": shell}), \
                patch.object(driver["time"], "monotonic", return_value=0), \
                patch.object(driver["time"], "sleep") as sleep, \
                redirect_stderr(io.StringIO()) as err:
            try:
                result = driver["run_json"](["route", "node-disk-1"], {}, str(self.cfg_dir), "route", ["status"], capacity_wait=10)
            except SystemExit:
                self.fail(err.getvalue())
        self.assertTrue(result["routed"])
        self.assertEqual(shell.call_count, 2)
        sleep.assert_called_once_with(5.0)

    def test_dispatch_rename_guard_recognizes_local_disk_low(self):
        node, cfg, snap = _route_env(node_type="implement", include_remote=True)
        (self.cfg_dir / "limits.json").write_text(json.dumps(cfg["limits"]), encoding="utf-8")
        (self.cfg_dir / "lanes.json").write_text(json.dumps(cfg["lanes"]), encoding="utf-8")
        events = [
            {
                "node": node["id"],
                "type": "dispatch_failed",
                "status": "pre_submit_failure",
                "lane": "codex-remote",
                "attempt": 1,
                "fence": 1,
            }
        ]
        env = {
            "HOME": str(self.home_dir),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
            "WORKRO_STATE_DIR": str(self.state_dir),
        }
        with patch.dict(os.environ, env):
            with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD - 1):
                result = dispatch.route_after_dispatch_failures(
                    workro_route.route,
                    node,
                    cfg,
                    snap,
                    _NOW_ISO,
                    events=events,
                    fence=1,
                    attempt=1,
                )
            self.assertIsNone(result.get("placement"), result)
            self.assertEqual(result.get("reason"), "no_legal_candidate", result)
            self.assertIn(
                {"cand": f"codex-local/{_CODEX_MODEL}/acct-o1", "reason": "local_disk_low"},
                result.get("excluded") or [],
            )
            self.assertIn(
                {"cand": "codex-remote", "reason": "lane_excluded:codex-remote:dispatch_failed"},
                result.get("excluded") or [],
            )

            # Negative control: a non-cap exclusion on the remaining local lane still renames to all_lanes_failed.
            exhausted_snap = copy.deepcopy(snap)
            exhausted_snap["accounts"][0]["state"] = "exhausted"
            with patch.object(local_disk, "local_free_bytes", return_value=_THRESHOLD):
                exhausted = dispatch.route_after_dispatch_failures(
                    workro_route.route,
                    node,
                    cfg,
                    exhausted_snap,
                    _NOW_ISO,
                    events=events,
                    fence=1,
                    attempt=1,
                )
            self.assertEqual(exhausted.get("reason"), "all_lanes_failed", exhausted)


if __name__ == "__main__":
    unittest.main()
