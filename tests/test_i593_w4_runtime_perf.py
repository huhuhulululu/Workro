"""Tests for Item 593 Wave 4 Card W4-7 (runtime hot-path speedup & lock consolidation)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.synthetic_shapes import mail_address, scp_remote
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

    def test_network_remote_url_gating(self) -> None:
        for net_url in (
            "https://git.example.invalid/owner/demo-repo.git",
            "http://git.example.invalid/owner/demo-repo.git",
            "ssh://" + mail_address("git", "git.example.invalid") + "/owner/demo-repo.git",
            scp_remote("git", "git.example.invalid", "owner/demo-repo.git"),
        ):
            self.assertTrue(exec_local._is_network_remote_url(net_url), net_url)
        for local_url in (
            "file:///tmp/demo-repo.git",
            "/tmp/demo-repo.git",
            "",
        ):
            self.assertFalse(exec_local._is_network_remote_url(local_url), local_url)

    def test_file_remote_skips_local_seed_by_default(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-file-skip")
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        commands = []

        def tracking_runner(argv, *, cwd=None, env=None, timeout=None):
            commands.append(list(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(
            exec_local,
            "_seed_scratch_objects_from_local",
            wraps=exec_local._seed_scratch_objects_from_local,
        ) as seed_spy:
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
        self.assertIsNotNone(scratch_repo)
        assert scratch_repo is not None
        self.assertEqual(seed_spy.call_count, 0)
        self.assertEqual([c for c in commands if "clone" in c], [])
        self.assertEqual([c for c in commands if "for-each-ref" in c], [])
        self.assertEqual(len([c for c in commands if "fetch" in c]), 1)
        self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])

    def test_local_seed_delta_fetch_for_simulated_network_remote(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-net-seed")
        # Pack local repo refs/objects too so packed-refs + packfile seeding are exercised.
        _git(info["local_repo"], "gc", "-q")
        net_url = "https://git.example.invalid/owner/demo-repo.git"
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=net_url)
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        commands = []
        fetch_fsize_limits = []

        def net_sim_runner(argv, *, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            commands.append(cmd)
            if "fetch" in cmd:
                fetch_fsize_limits.append(exec_local._FETCH_RLIMIT_FSIZE.get())
                cmd = [info["bare_url"] if tok == net_url else tok for tok in cmd]
            return exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(
            exec_local,
            "_seed_scratch_objects_from_local",
            wraps=exec_local._seed_scratch_objects_from_local,
        ) as seed_spy:
            scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
                str(self.state_dir),
                cfg,
                REPO_KEY,
                str(info["local_repo"]),
                info["branch"],
                info["tip_sha"],
                net_sim_runner,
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
        self.assertEqual(seed_spy.call_count, 1)

        # No clone, no remote swap, no for-each-ref/update-ref cleanup, and real remote fetch gets FSIZE cap.
        self.assertEqual([c for c in commands if "clone" in c], [])
        self.assertEqual([c for c in commands if "for-each-ref" in c], [])
        self.assertEqual([c for c in commands if "update-ref" in c], [])
        self.assertEqual(fetch_fsize_limits, [exec_local.REVIEW_SCRATCH_MAX_FETCH_BYTES])

        # SECURITY: no alternates file and no hardlinked objects.
        alternates = Path(scratch_repo) / ".git" / "objects" / "info" / "alternates"
        self.assertFalse(alternates.exists())
        self.assertFalse(os.path.lexists(str(alternates)))
        for walk_root, _, files in os.walk(Path(scratch_repo) / ".git" / "objects"):
            for fn in files:
                st = os.lstat(os.path.join(walk_root, fn))
                if stat.S_ISREG(st.st_mode):
                    self.assertEqual(st.st_nlink, 1, f"hardlinked object found: {fn}")

        # Checked-out HEAD matches exact remote tip, and ONLY refs/remotes/workro/target exists (no local branches/tags).
        self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
        refs = _git(Path(scratch_repo), "for-each-ref", "--format=%(refname)").splitlines()
        self.assertEqual(refs, ["refs/remotes/workro/target"])

    def test_local_seed_delta_fetch_with_explicit_flag_reduces_remote_transfer(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-delta-flag")
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        def measure_remote_fetch(allow_seed: bool) -> str:
            fetch_stderr: list[str] = []

            def progress_runner(argv, *, cwd=None, env=None, timeout=None):
                cmd = list(argv)
                if "fetch" in cmd:
                    cmd = ["--progress" if tok == "-q" else tok for tok in cmd]
                res = exec_local.default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
                if "fetch" in cmd:
                    fetch_stderr.append(res.stderr)
                return res

            scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
                str(self.state_dir),
                cfg,
                REPO_KEY,
                str(info["local_repo"]),
                info["branch"],
                info["tip_sha"],
                progress_runner,
                30.0,
                allow_local_seed_for_file_remote=allow_seed,
            )
            try:
                self.assertIsNone(err)
                self.assertIsNotNone(scratch_repo)
                assert scratch_repo is not None
                self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
                self.assertFalse(os.path.lexists(os.path.join(scratch_repo, ".git", "objects", "info", "alternates")))
                refs = _git(Path(scratch_repo), "for-each-ref", "--format=%(refname)").splitlines()
                self.assertEqual(refs, ["refs/remotes/workro/target"])
            finally:
                if scratch_root:
                    exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(str(info["local_repo"]),))
            self.assertEqual(len(fetch_stderr), 1)
            return fetch_stderr[0]

        cold_out = measure_remote_fetch(False)
        seeded_out = measure_remote_fetch(True)
        # Seeded fetch negotiates base_sha via refs/remotes/workro/target and transfers only the delta (not base commit).
        self.assertIn("[new branch]", cold_out)
        self.assertNotIn("[new branch]", seeded_out)
        self.assertIn(info["base_sha"][:7], seeded_out)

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
            allow_local_seed_for_file_remote=True,
        )
        self.addCleanup(
            lambda: scratch_root
            and exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(str(info["local_repo"]),))
        )

        # Remote ref points to info["tip_sha"], NOT local_only_sha -> MUST refuse!
        self.assertEqual(err, "review_scratch_tip_mismatch")
        self.assertIsNone(scratch_repo)

    def test_local_seed_falls_back_when_local_repo_absent_unusable_or_seed_fails(self) -> None:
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
                    allow_local_seed_for_file_remote=True,
                )
                try:
                    self.assertIsNone(err)
                    self.assertIsNotNone(scratch_repo)
                    assert scratch_repo is not None
                    self.assertTrue(any("init" in c for c in commands), commands)
                    self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
                finally:
                    if scratch_root:
                        exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(repo_path,))

        # Simulated seed failure (e.g. copy error or alternates in source) must reset scratch, re-init, and succeed.
        _write_local_exec_cfg(self.config_dir, repo_path=str(info["local_repo"]), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)
        seen = []

        def tracking_runner(argv, *, cwd=None, env=None, timeout=None):
            seen.append(list(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(exec_local, "_seed_scratch_objects_from_local", return_value=False) as fail_seed:
            scratch_root, scratch_repo, err = exec_local._materialize_review_scratch(
                str(self.state_dir),
                cfg,
                REPO_KEY,
                str(info["local_repo"]),
                info["branch"],
                info["tip_sha"],
                tracking_runner,
                30.0,
                allow_local_seed_for_file_remote=True,
            )
        try:
            self.assertIsNone(err)
            self.assertIsNotNone(scratch_repo)
            assert scratch_repo is not None
            self.assertEqual(fail_seed.call_count, 1)
            self.assertEqual(len([c for c in seen if "init" in c]), 2, seen)
            self.assertEqual(_git(Path(scratch_repo), "rev-parse", "HEAD"), info["tip_sha"])
        finally:
            if scratch_root:
                exec_local._rmtree_scratch(scratch_root, str(self.state_dir), forbidden_roots=(str(info["local_repo"]),))

    def test_oversized_seeded_store_retries_once_unseeded_and_succeeds(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-oversized-retry")
        local_repo = info["local_repo"]

        # Create local-only commits on an unrelated branch (never pushed to bare), then return to main.
        _git(local_repo, "checkout", "-q", "-b", "local-bloat")
        for idx in range(4):
            (local_repo / f"local_only_{idx}.txt").write_text(f"local only history {idx}\n", encoding="utf-8")
            _git(local_repo, "add", f"local_only_{idx}.txt")
            _git(local_repo, "commit", "-q", "-m", f"local bloat {idx}")
        _git(local_repo, "checkout", "-q", "main")

        local_parsed = exec_local._parse_count_objects(_git(local_repo, "count-objects", "-v"))
        bare_parsed = exec_local._parse_count_objects(_git(info["bare"], "count-objects", "-v"))
        assert local_parsed is not None and bare_parsed is not None
        local_objs = local_parsed[0]
        bare_objs = bare_parsed[0]
        self.assertGreater(local_objs, bare_objs)

        _write_local_exec_cfg(self.config_dir, repo_path=str(local_repo), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        def run_case(max_objects: int) -> tuple[str | None, str | None, str | None, int, list[list[str]]]:
            commands: list[list[str]] = []

            def tracking_runner(argv, *, cwd=None, env=None, timeout=None):
                commands.append(list(argv))
                return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

            with mock.patch.object(exec_local, "REVIEW_SCRATCH_MAX_FETCH_OBJECTS", max_objects), \
                    mock.patch.object(
                        exec_local,
                        "_seed_scratch_objects_from_local",
                        wraps=exec_local._seed_scratch_objects_from_local,
                    ) as seed_spy:
                sr, repo, err = exec_local._materialize_review_scratch(
                    str(self.state_dir),
                    cfg,
                    REPO_KEY,
                    str(local_repo),
                    info["branch"],
                    info["tip_sha"],
                    tracking_runner,
                    30.0,
                    allow_local_seed_for_file_remote=True,
                )
            return sr, repo, err, seed_spy.call_count, commands

        # 1. Local alone fits (== local_objs), but local + remote delta exceeds cap -> seeds once, retries once unseeded, succeeds.
        sr, repo, err, seed_calls, cmds = run_case(local_objs)
        try:
            self.assertIsNone(err)
            self.assertIsNotNone(repo)
            assert repo is not None
            self.assertEqual(seed_calls, 1)
            self.assertEqual(len([c for c in cmds if "init" in c]), 2, cmds)
            self.assertEqual(len([c for c in cmds if "fetch" in c]), 2, cmds)
            self.assertEqual(_git(Path(repo), "rev-parse", "HEAD"), info["tip_sha"])
            self.assertEqual(_git(Path(repo), "for-each-ref", "--format=%(refname)").splitlines(), ["refs/remotes/workro/target"])
            final_parsed = exec_local._parse_count_objects(_git(Path(repo), "count-objects", "-v"))
            assert final_parsed is not None
            self.assertLessEqual(final_parsed[0], bare_objs)
        finally:
            if sr:
                exec_local._rmtree_scratch(sr, str(self.state_dir), forbidden_roots=(str(local_repo),))

        # 2. Local alone already exceeds cap -> pre-seed fast guard skips seeding directly and unseeded fetch succeeds.
        sr, repo, err, seed_calls, cmds = run_case(local_objs - 1)
        try:
            self.assertIsNone(err)
            self.assertIsNotNone(repo)
            assert repo is not None
            self.assertEqual(seed_calls, 0)
            self.assertEqual(len([c for c in cmds if "init" in c]), 1, cmds)
            self.assertEqual(len([c for c in cmds if "fetch" in c]), 1, cmds)
            self.assertEqual(_git(Path(repo), "rev-parse", "HEAD"), info["tip_sha"])
        finally:
            if sr:
                exec_local._rmtree_scratch(sr, str(self.state_dir), forbidden_roots=(str(local_repo),))

        # 3. Remote branch itself exceeds cap -> even if seeded first, retries at most once and still refuses.
        small_local = self.root / "small-local"
        subprocess.run(
            ["git", "clone", "-q", "--single-branch", "-b", "main", info["bare_url"], str(small_local)],
            check=True,
            capture_output=True,
        )
        small_parsed = exec_local._parse_count_objects(_git(small_local, "count-objects", "-v"))
        assert small_parsed is not None
        self.assertLess(small_parsed[0], bare_objs)
        _write_local_exec_cfg(self.config_dir, repo_path=str(small_local), push_url=info["bare_url"])
        small_cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)
        cmds_too_big: list[list[str]] = []

        def tracking_runner_big(argv, *, cwd=None, env=None, timeout=None):
            cmds_too_big.append(list(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(exec_local, "REVIEW_SCRATCH_MAX_FETCH_OBJECTS", bare_objs - 1), \
                mock.patch.object(
                    exec_local,
                    "_seed_scratch_objects_from_local",
                    wraps=exec_local._seed_scratch_objects_from_local,
                ) as seed_spy_big:
            sr, repo, err = exec_local._materialize_review_scratch(
                str(self.state_dir),
                small_cfg,
                REPO_KEY,
                str(small_local),
                info["branch"],
                info["tip_sha"],
                tracking_runner_big,
                30.0,
                allow_local_seed_for_file_remote=True,
            )
        try:
            self.assertEqual(err, "review_scratch_fetch_too_large")
            self.assertIsNone(repo)
            self.assertEqual(seed_spy_big.call_count, 1)
            self.assertEqual(len([c for c in cmds_too_big if "fetch" in c]), 2, cmds_too_big)
        finally:
            if sr:
                exec_local._rmtree_scratch(sr, str(self.state_dir), forbidden_roots=(str(small_local),))

    def test_oversized_local_bytes_skips_seed_and_post_fetch_byte_cap_retries_unseeded(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-oversized-bytes")
        local_repo = info["local_repo"]

        def deterministic_bytes(tag: str, nbytes: int) -> bytes:
            chunks = []
            ctr = 0
            while sum(len(c) for c in chunks) < nbytes:
                chunks.append(hashlib.sha256(f"{tag}:{ctr}".encode("utf-8")).digest())
                ctr += 1
            return b"".join(chunks)[:nbytes]

        # Add a ~24 KiB incompressible local-only blob on an unrelated branch and pack local_repo.
        _git(local_repo, "checkout", "-q", "-b", "local-heavy")
        (local_repo / "local_blob.bin").write_bytes(deterministic_bytes("local-heavy", 24 * 1024))
        _git(local_repo, "add", "local_blob.bin")
        _git(local_repo, "commit", "-q", "-m", "heavy local-only blob")
        _git(local_repo, "checkout", "-q", "main")
        _git(local_repo, "gc", "-q")

        # Add a ~12 KiB incompressible blob on the remote branch so combined (~36 KiB) > 29 KiB, while remote alone (~14 KiB) < 20 KiB.
        (info["writer"] / "remote_blob.bin").write_bytes(deterministic_bytes("remote-feature", 12 * 1024))
        _git(info["writer"], "add", "remote_blob.bin")
        _git(info["writer"], "commit", "-q", "-m", "remote feature blob")
        tip_sha = _git(info["writer"], "rev-parse", "HEAD")
        _git(info["writer"], "push", "-q", "origin", f"HEAD:refs/heads/{info['branch']}")

        local_obj_bytes, byte_err = exec_local._scratch_objects_bytes(str(local_repo))
        self.assertIsNone(byte_err)
        assert local_obj_bytes is not None
        self.assertGreater(local_obj_bytes, 24 * 1024)

        _write_local_exec_cfg(self.config_dir, repo_path=str(local_repo), push_url=info["bare_url"])
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)

        # 1. Pre-seed byte fast guard: cap (20 KiB) below local packed objects (~25 KiB) skips seed copy directly.
        cmds_skip: list[list[str]] = []

        def track_skip(argv, *, cwd=None, env=None, timeout=None):
            cmds_skip.append(list(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(exec_local, "REVIEW_SCRATCH_MAX_FETCH_BYTES", 20 * 1024), \
                mock.patch.object(
                    exec_local,
                    "_seed_scratch_objects_from_local",
                    wraps=exec_local._seed_scratch_objects_from_local,
                ) as seed_spy_skip:
            sr, repo, err = exec_local._materialize_review_scratch(
                str(self.state_dir),
                cfg,
                REPO_KEY,
                str(local_repo),
                info["branch"],
                tip_sha,
                track_skip,
                30.0,
                allow_local_seed_for_file_remote=True,
            )
        try:
            self.assertIsNone(err)
            self.assertIsNotNone(repo)
            assert repo is not None
            self.assertEqual(seed_spy_skip.call_count, 0)
            self.assertEqual(len([c for c in cmds_skip if "init" in c]), 1, cmds_skip)
            self.assertEqual(len([c for c in cmds_skip if "fetch" in c]), 1, cmds_skip)
            self.assertEqual(_git(Path(repo), "rev-parse", "HEAD"), tip_sha)
        finally:
            if sr:
                exec_local._rmtree_scratch(sr, str(self.state_dir), forbidden_roots=(str(local_repo),))

        # 2. Post-fetch byte retry fallback: local alone fits (cap = local_obj_bytes + 4 KiB),
        #    combined seeded + 12 KiB remote delta exceeds cap -> retries once unseeded and succeeds.
        cmds_retry: list[list[str]] = []

        def track_retry(argv, *, cwd=None, env=None, timeout=None):
            cmds_retry.append(list(argv))
            return exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(exec_local, "REVIEW_SCRATCH_MAX_FETCH_BYTES", local_obj_bytes + 4 * 1024), \
                mock.patch.object(
                    exec_local,
                    "_seed_scratch_objects_from_local",
                    wraps=exec_local._seed_scratch_objects_from_local,
                ) as seed_spy_retry:
            sr, repo, err = exec_local._materialize_review_scratch(
                str(self.state_dir),
                cfg,
                REPO_KEY,
                str(local_repo),
                info["branch"],
                tip_sha,
                track_retry,
                30.0,
                allow_local_seed_for_file_remote=True,
            )
        try:
            self.assertIsNone(err)
            self.assertIsNotNone(repo)
            assert repo is not None
            self.assertEqual(seed_spy_retry.call_count, 1)
            self.assertEqual(len([c for c in cmds_retry if "init" in c]), 2, cmds_retry)
            self.assertEqual(len([c for c in cmds_retry if "fetch" in c]), 2, cmds_retry)
            self.assertEqual(_git(Path(repo), "rev-parse", "HEAD"), tip_sha)
        finally:
            if sr:
                exec_local._rmtree_scratch(sr, str(self.state_dir), forbidden_roots=(str(local_repo),))


class RemoteVerifyEnvParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-w4-7-env-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(mode=0o700)
        self.config_dir = self.root / "config"

    def test_accept_remote_writer_preserves_verify_env_and_early_ci_isolates_tmpdir(self) -> None:
        info = _make_remote_and_local(self.root, branch="workro/w4-7-env-parity")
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
            "import json, os\n"
            f"out = {str(capture_file)!r}\n"
            "with open(out, 'w', encoding='utf-8') as fh:\n"
            "    json.dump({'TMPDIR': os.environ.get('TMPDIR'), 'HOME': os.environ.get('HOME'), "
            "'GIT_CEILING_DIRECTORIES': os.environ.get('GIT_CEILING_DIRECTORIES')}, fh)\n",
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

        # 1. accept_remote_writer must NOT inject TMPDIR when caller did not set TMPDIR.
        env_without_tmpdir = {k: v for k, v in os.environ.items() if k != "TMPDIR"}
        with mock.patch.dict(os.environ, env_without_tmpdir, clear=True):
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
        self.assertIsNone(captured["TMPDIR"])
        self.assertEqual(captured["HOME"], os.path.join(scratch_root, "verify-home"))

        # 2. _open_remote_verify_scratch(isolate_tmpdir=True) (used by early_ci) isolates TMPDIR to 0700 verify-tmp.
        cfg = exec_local.load_local_exec_config(config_dir=self.config_dir)
        outer_tmpdir = self.root / "outer-tmp"
        outer_tmpdir.mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"TMPDIR": str(outer_tmpdir)}):
            with exec_local._open_remote_verify_scratch(
                state_dir=str(self.state_dir),
                cfg=cfg,
                repo_key=REPO_KEY,
                branch=info["branch"],
                tip=info["tip_sha"],
                runner=None,
                overall_timeout_s=30.0,
                deadline=10**12,
                isolate_tmpdir=True,
            ) as (cwd, verify_env, _rem, scratch_err):
                self.assertIsNone(scratch_err)
                self.assertIsNotNone(cwd)
                self.assertIsNotNone(verify_env)
                assert verify_env is not None
                sr = verify_env["GIT_CEILING_DIRECTORIES"]
                self.assertEqual(verify_env["TMPDIR"], os.path.join(sr, "verify-tmp"))
                self.assertNotEqual(verify_env["TMPDIR"], str(outer_tmpdir))
                self.assertEqual(stat.S_IMODE(os.lstat(verify_env["TMPDIR"]).st_mode), 0o700)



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
