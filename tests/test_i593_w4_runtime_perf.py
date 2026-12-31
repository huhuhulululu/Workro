"""Tests for Item 593 Wave 4 Card W4-7 (runtime hot-path speedup & lock consolidation)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from workro import accept, dispatch, early_ci, exec_local, host_reservations, route, slots
from workro.ledger import Ledger
from workro.policy import policy_digest

REPO_KEY = "owner/demo-repo"
NOW_ISO = "2026-06-15T12:00:00Z"


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd.parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_remote_and_local(root: Path, *, branch: str = "workro/w4-7-feat") -> dict:
    bare = root / "remote.git"
    bare.mkdir(mode=0o700)
    _git(bare, "init", "--bare", "-q", "-b", "main")
    bare_url = "file://" + str(bare)

    local_repo = root / "local-repo"
    local_repo.mkdir(mode=0o700)
    _git(local_repo, "init", "-q", "-b", "main")
    (local_repo / "base.txt").write_text("base content\n", encoding="utf-8")
    _git(local_repo, "add", "base.txt")
    _git(local_repo, "commit", "-q", "-m", "base commit")
    _git(local_repo, "tag", "v0-local-tag")
    base_sha = _git(local_repo, "rev-parse", "HEAD")
    _git(local_repo, "remote", "add", "origin", bare_url)
    _git(local_repo, "push", "-q", "origin", "HEAD:refs/heads/main")

    writer = root / "writer-clone"
    subprocess.run(
        ["git", "clone", "-q", "-b", "main", bare_url, str(writer)],
        check=True,
        capture_output=True,
    )
    (writer / "app.txt").write_text("feature delta\n", encoding="utf-8")
    _git(writer, "add", "app.txt")
    _git(writer, "commit", "-q", "-m", "feature commit")
    tip_sha = _git(writer, "rev-parse", "HEAD")
    _git(writer, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    return {
        "bare": bare,
        "bare_url": bare_url,
        "local_repo": local_repo,
        "writer": writer,
        "branch": branch,
        "base_sha": base_sha,
        "tip_sha": tip_sha,
    }


def _write_local_exec_cfg(config_dir: Path, *, repo_path: str, push_url: str) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    (config_dir / "local-exec.json").write_text(
        json.dumps(
            {
                "repos": {REPO_KEY: repo_path},
                "repo_push_urls": {REPO_KEY: push_url},
                "agents": {},
            }
        ),
        encoding="utf-8",
    )


class LocalSeedDeltaFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-w4-7-seed-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.config_dir = self.root / "config"

    def test_local_seed_delta_fetch_no_alternates_no_hardlinks_and_prunes_local_refs(self) -> None:
        info = _make_remote_and_local(self.root)
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        commands = []

        def tracking_runner(argv, *, cwd=None, env=None, timeout=None):
            commands.append(list(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
            str(self.state_dir),
            cfg,
            REPO_KEY,
            str(info["local_repo"]),
            info["branch"],
            info["tip_sha"],
            tracking_runner,
            30.0,
        )
        self.addCleanup(
            lambda: scratch_root
            and exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(str(info["local_repo"]),))
        )

        self.assertIsNone(err)
        self.assertIsNotNone(scratch_root)
        self.assertIsNotNone(scratch_repo)
        assert scratch_repo is not None

        # Verify local-seed clone flags and origin remote swap ran before real fetch.
        clone_cmds = [c for c in commands if "clone" in c]
        self.assertEqual(len(clone_cmds), 1, commands)
        self.assertIn("--no-hardlinks", clone_cmds[0])
        self.assertIn("--no-checkout", clone_cmds[0])
        self.assertIn("--quiet", clone_cmds[0])
        self.assertNotIn("--shared", clone_cmds[0])
        self.assertTrue(any("remote" in c and "remove" in c and "origin" in c for c in commands), commands)
        self.assertTrue(any("remote" in c and "add" in c and "origin" in c for c in commands), commands)
        self.assertFalse(any("init" in c for c in commands), commands)

        # SECURITY: no alternates file and no hardlinked objects.
        alternates = Path(scratch_repo) / ".git" / "objects" / "info" / "alternates"
        self.assertFalse(alternates.exists())
        self.assertFalse(os.path.lexists(str(alternates)))
        for walk_root, _, files in os.walk(Path(scratch_repo) / ".git" / "objects"):
            for fn in files:
                st = os.lstat(os.path.join(walk_root, fn))
                if stat.S_ISREG(st.st_mode):
                    self.assertEqual(st.st_nlink, 1, f"hardlinked object found: {fn}")

        # Checked-out HEAD matches exact remote tip, and local branches/tags were removed.
        self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
        refs = _git(Path(scratch_repo), "for-each-ref", "--format=%(refname)").splitlines()
        self.assertEqual(refs, ["refs/remotes/workro/target"])
        self.assertEqual(_git(Path(scratch_repo), "remote", "get-url", "origin"), info["bare_url"])

    def test_local_seed_refuses_mismatched_local_only_commit(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-mismatch")
        # Create a local-only commit on the exact same branch name inside local_repo, NOT pushed to bare.
        _git(info["local_repo"], "checkout", "-q", "-b", info["branch"])
        (info["local_repo"] / "app.txt").write_text("local only spoof\n", encoding="utf-8")
        _git(info["local_repo"], "add", "app.txt")
        _git(info["local_repo"], "commit", "-q", "-m", "unpushed local commit")
        local_only_sha = _git(info["local_repo"], "rev-parse", "HEAD")
        self.assertNotEqual(local_only_sha, info["tip_sha"])

        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
            str(self.state_dir),
            cfg,
            REPO_KEY,
            str(info["local_repo"]),
            info["branch"],
            local_only_sha,
            exec_local.default_runner,
            30.0,
        )
        self.addCleanup(
            lambda: scratch_root
            and exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(str(info["local_repo"]),))
        )

        # Remote ref points to info["tip_sha"], NOT local_only_sha -> MUST refuse!
        self.assertEqual(err, "review_scratch_tip_mismatch")
        self.assertIsNone(scratch_repo)

    def test_local_seed_falls_back_to_git_init_when_local_repo_absent_or_unusable(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-fallback")
        missing_repo = self.root / "nonexistent-local-repo"
        plain_dir = self.root / "not-a-git-repo"
        plain_dir.mkdir(mode=0o700)

        for label, repo_path in (("missing", str(missing_repo)), ("not_git", str(plain_dir))):
            with self.subTest(case=label):
                _write_local_exec_cfg(self.config_dir, repo_path=repo_path, push_url=info["bare_url"])
                cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)
                commands = []

                def tracking_runner(argv, *, cwd=None, env=None, timeout=None):
                    commands.append(list(argv))
                    return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

                scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
                    str(self.state_dir),
                    cfg,
                    REPO_KEY,
                    repo_path,
                    info["branch"],
                    info["tip_sha"],
                    tracking_runner,
                    30.0,
                )
                try:
                    self.assertIsNone(err)
                    self.assertIsNotNone(scratch_repo)
                    assert scratch_repo is not None
                    self.assertFalse(any("clone" in c for c in commands), commands)
                    self.assertTrue(any("init" in c for c in commands), commands)
                    self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
                finally:
                    if scratch_root:
                        exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(repo_path,))

    def test_local_seed_falls_back_cleanly_when_clone_command_fails(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-clone-fail")
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)
        seen = []

        def flaky_clone_runner(argv, *, cwd=None, env=None, timeout=None):
            seen.append(list(argv))
            if "clone" in argv:
                return exec_local.CommandResult(returncode=128, stdout="", stderr="simulated clone failure")
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
            str(self.state_dir),
            cfg,
            REPO_KEY,
            str(info["local_repo"]),
            info["branch"],
            info["tip_sha"],
            flaky_clone_runner,
            30.0,
        )
        try:
            self.assertIsNone(err)
            self.assertIsNotNone(scratch_repo)
            assert scratch_repo is not None
            self.assertTrue(any("clone" in c for c in seen), seen)
            self.assertTrue(any("init" in c for c in seen), seen)
            self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
        finally:
            if scratch_root:
                exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(str(info["local_repo"]),))


class RemoteVerifyTmpdirIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-w4-7-tmpdir-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.config_dir = self.root / "config"

    def test_accept_remote_writer_sets_isolated_tmpdir_in_scratch(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-tmpdir")
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])

        repo_policy = {
            "version": 1,
            "repos": {REPO_KEY: {"data_level": "normal"}},
        }
        repo_policy["sha256"] = policy_digest(repo_policy)
        (self.config_dir / "repo-policy.json").write_text(json.dumps(repo_policy), encoding="utf-8")

        capture_file = self.root / "verify-env.json"
        verify_script = self.root / "capture_env.py"
        verify_script.write_text(
            f"#!{sys.executable}\n"
            "import json, os, stat\n"
            f"out = {str(capture_file)!r}\n"
            "tmpdir = os.environ.get('TMPDIR')\n"
            "mode = stat.S_IMODE(os.lstat(tmpdir).st_mode) if tmpdir and os.path.isdir(tmpdir) else None\n"
            "with open(out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'TMPDIR': tmpdir, 'HOME': os.environ.get('HOME'), "
            "'GIT_CEILING_DIRECTORIES': os.environ.get('GIT_CEILING_DIRECTORIES'), 'tmpdir_mode': mode}, fh)\n",
            encoding="utf-8",
        )
        os.chmod(verify_script, 0o755)

        ledger = Ledger(str(self.state_dir))
        ledger.append(
            {
                "type": "handover",
                "node": "n-impl",
                "node_type": "implement",
                "repo": REPO_KEY,
                "risk": "small",
                "timestamp": 0.5,
            }
        )
        ledger.append(
            {
                "type": "submit",
                "node": "n-impl",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "status": "submitted",
                "state": "submitted",
                "sha": info["base_sha"],
                "repo": REPO_KEY,
                "timestamp": 1.0,
            }
        )

        outer_tmpdir = self.root / "outer-tmp"
        outer_tmpdir.mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"TMPDIR": str(outer_tmpdir)}):
            res = exec_local.accept_remote_writer(
                state_dir=str(self.state_dir),
                config_dir=self.config_dir,
                repo_key=REPO_KEY,
                branch=info["branch"],
                expected_base=info["base_sha"],
                tip_sha=info["tip_sha"],
                allowed_files=["app.txt"],
                verify_commands=[[sys.executable, str(verify_script)]],
                timeout_s=30.0,
                ledger=ledger,
                node="n-impl",
                now=2.0,
            )

        self.assertTrue(res.accepted, res.decision)
        captured = json.loads(capture_file.read_text(encoding="utf-8"))
        scratch_root = captured["GIT_CEILING_DIRECTORIES"]
        self.assertEqual(captured["TMPDIR"], os.path.join(scratch_root, "verify-tmp"))
        self.assertEqual(captured["HOME"], os.path.join(scratch_root, "verify-home"))
        self.assertNotEqual(captured["TMPDIR"], str(outer_tmpdir))
        self.assertNotEqual(captured["TMPDIR"], captured["HOME"])
        self.assertEqual(captured["tmpdir_mode"], 0o700)


class DispatchSingleLockConsolidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-w4-7-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg = self.root / "config"
        self.cfg.mkdir(mode=0o700)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)

    def _build_routing_env(self, *, lane_caps=None):
        from tests._helpers_route import ROUTE_NOW, build_env, make_account, make_lane, make_node, make_rating

        config, snapshot = build_env(
            [make_rating("r-impl")],
            [
                make_lane("lane-a", placement="local", priority=0),
                make_lane("lane-b", placement="claude_cloud", priority=1),
            ],
            [make_account("acct-1")],
        )
        config["limits"] = {
            **config["limits"],
            "max_inflight_dispatches": 8,
            "max_inflight_dispatches_by_lane": dict(lane_caps or {"lane-a": 1, "lane-b": 1}),
            "hosts": {"host-a": {"placements": ["claude_cloud"], "max_total": 4, "max_heavy": 4}},
        }
        (self.cfg / "limits.json").write_text(json.dumps(config["limits"]), encoding="utf-8")
        return make_node("impl-1"), config, snapshot, ROUTE_NOW

    def test_route_after_dispatch_failures_uses_single_host_lock_and_matches_unpooled_output(self) -> None:
        node, config, snapshot, now_iso = self._build_routing_env()
        events = [
            {"type": "claim", "node": "impl-1", "attempt": 1, "fence": 1, "timestamp": 1.0},
            {
                "type": "submit",
                "node": "other-node",
                "attempt": 1,
                "fence": 1,
                "status": "submitted",
                "state": "submitted",
                "placement": "local",
                "lane": "lane-other",
                "sample_ref": "ref-other",
                "timestamp": 1.0,
            },
        ]

        # Hold lane-a so routing must observe load, skip lane-a, and select lane-b.
        with slots.take("other-run-key", placement="local", lane="lane-a", kind="heavy", config_dir=self.cfg):
            env_patch = {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state)}
            with mock.patch.dict(os.environ, env_patch):
                # 1. Measure unified single-lock path.
                with mock.patch.object(slots, "_host_lock", wraps=slots._host_lock) as lock_spy, \
                        mock.patch.object(slots, "_scan_slots_locked", wraps=slots._scan_slots_locked) as scan_spy, \
                        mock.patch.object(slots, "_ledger_seats_locked", wraps=slots._ledger_seats_locked) as ledger_spy, \
                        mock.patch.object(dispatch, "_inflight_totals", wraps=dispatch._inflight_totals) as totals_spy:
                    unified = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, now_iso, events=events, fence=1, attempt=1,
                    )

                self.assertEqual(unified["lane_id"], "lane-b", unified)
                self.assertEqual(unified["placement"], "claude_cloud", unified)
                self.assertEqual(lock_spy.call_count, 1, "expected 1 _host_lock acquisition instead of 3")
                self.assertEqual(scan_spy.call_count, 1, "expected 1 _scan_slots_locked call instead of 3")
                self.assertEqual(ledger_spy.call_count, 1, "expected 1 _ledger_seats_locked call")
                self.assertEqual(totals_spy.call_count, 1, "expected 1 _inflight_totals pass instead of 2")

                # 2. Compare exact routing output against legacy 3-lock path (forced by wrapping slots.probe).
                with mock.patch.object(slots, "probe", wraps=slots.probe) as probe_spy, \
                        mock.patch.object(slots, "_host_lock", wraps=slots._host_lock) as legacy_lock_spy:
                    legacy = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, now_iso, events=events, fence=1, attempt=1,
                    )

                self.assertEqual(unified, legacy)
                self.assertEqual(probe_spy.call_count, 2)
                self.assertEqual(legacy_lock_spy.call_count, 3)

    def test_route_after_dispatch_failures_single_lock_when_router_returns_full_lane_first(self) -> None:
        node, config, snapshot, now_iso = self._build_routing_env()
        seen_loads = []

        def stubborn_router(*_args, excluded_lanes, **kwargs):
            seen_loads.append((kwargs.get("load_by_lane"), kwargs.get("load_by_plane")))
            if "lane-a" not in excluded_lanes:
                return {"placement": "local", "lane_id": "lane-a"}
            if "lane-b" not in excluded_lanes:
                return {"placement": "claude_cloud", "lane_id": "lane-b"}
            return {"placement": None, "reason": "no_legal_candidate", "excluded": []}

        with slots.take("other-run-key", placement="local", lane="lane-a", kind="heavy", config_dir=self.cfg):
            env_patch = {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state)}
            with mock.patch.dict(os.environ, env_patch):
                with mock.patch.object(slots, "_host_lock", wraps=slots._host_lock) as lock_spy:
                    res = dispatch.route_after_dispatch_failures(
                        stubborn_router, node, config, snapshot, now_iso, events=[], fence=1, attempt=1,
                    )

        self.assertEqual((res["lane_id"], res["placement"]), ("lane-b", "claude_cloud"))
        self.assertEqual(lock_spy.call_count, 1)
        self.assertEqual(len(seen_loads), 2)
        self.assertEqual(seen_loads[0], ({"lane-a": 1}, {"local": 1}))
        self.assertEqual(seen_loads[1], ({"lane-a": 1}, {"local": 1}))

    def test_route_after_dispatch_failures_placement_only_slot_matches_legacy(self) -> None:
        node, config, snapshot, now_iso = self._build_routing_env(lane_caps={"lane-a": 1, "lane-b": 1})
        config["limits"] = {
            **config["limits"],
            "hosts": {},
            "max_inflight_dispatches_by_placement": {"claude_cloud": 2},
        }
        (self.cfg / "limits.json").write_text(json.dumps(config["limits"]), encoding="utf-8")

        with slots.take(
            "other-placement-only",
            placement="claude_cloud",
            lane="lane-b",
            kind="heavy",
            placement_only=True,
            config_dir=self.cfg,
        ):
            env_patch = {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state)}
            with mock.patch.dict(os.environ, env_patch):
                # Placement-only slot is exempt from lane-b's shared lane cap (1), so cap=2 still routes lane-b.
                with mock.patch.object(slots, "_host_lock", wraps=slots._host_lock) as lock_spy:
                    unified = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, now_iso, events=[], fence=1, attempt=1,
                    )
                with mock.patch.object(slots, "probe", wraps=slots.probe):
                    legacy = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, now_iso, events=[], fence=1, attempt=1,
                    )
                self.assertEqual(lock_spy.call_count, 1)
                self.assertEqual(unified, legacy)
                self.assertEqual(unified["lane_id"], "lane-b")

                # Tightening placement cap to 1 fills claude_cloud and routes to lane-a under a single lock.
                config["limits"] = {**config["limits"], "max_inflight_dispatches_by_placement": {"claude_cloud": 1}}
                (self.cfg / "limits.json").write_text(json.dumps(config["limits"]), encoding="utf-8")
                with mock.patch.object(slots, "_host_lock", wraps=slots._host_lock) as lock_spy_full:
                    unified_full = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, now_iso, events=[], fence=1, attempt=1,
                    )
                with mock.patch.object(slots, "probe", wraps=slots.probe):
                    legacy_full = dispatch.route_after_dispatch_failures(
                        route.route, node, config, snapshot, now_iso, events=[], fence=1, attempt=1,
                    )
                self.assertEqual(lock_spy_full.call_count, 1)
                self.assertEqual(unified_full, legacy_full)
                self.assertEqual(unified_full["lane_id"], "lane-a")

    def test_route_after_dispatch_failures_preserves_monkeypatch_compatibility(self) -> None:
        node, config, snapshot, now_iso = self._build_routing_env()
        seen = []

        def router(*_args, **kwargs):
            seen.append({k: kwargs[k] for k in kwargs if k.startswith("load_")})
            return {"placement": "local", "lane_id": "lane-a"}

        env_patch = {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state)}
        with mock.patch.dict(os.environ, env_patch):
            with mock.patch.object(slots, "inflight_loads", side_effect=slots.SlotError("injected")):
                res = dispatch.route_after_dispatch_failures(
                    router, node, config, snapshot, now_iso, events=[], fence=1, attempt=1,
                )

        self.assertEqual(res["lane_id"], "lane-a")
        self.assertEqual(seen, [{}])

    def test_dead_weekly_behind_removed_from_route(self) -> None:
        self.assertFalse(hasattr(route, "_weekly_behind"))


if __name__ == "__main__":
    unittest.main()
