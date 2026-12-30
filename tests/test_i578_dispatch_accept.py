"""Regression tests for Item 578 T2: VM writer dispatch suitability and remote verify_groups HOME isolation.

Synthetic fixtures only: no network calls, no real VMs, no credentials.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.synthetic_shapes import mail_address
from tests.test_accept_remote_guard import _passing_review, _remote_repo
from tests.test_review_cloud_branch import _CloudReviewHarness
from tests.test_s9_vm_writer_shared import VMWriterSharedTestBase
from workro import accept, exec_local, vm_adapter
from workro.ledger import Ledger


def _git(repo: Path, *args: str) -> str:
    test_email = mail_address("workro-test", "example.invalid")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(repo.parent / "git-setup-home"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": test_email,
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": test_email,
    }
    os.makedirs(env["HOME"], exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_git_snapshot(root: Path) -> dict:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    (repo / "app.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-q", "-m", "base commit")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "app.txt").write_text("updated\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-q", "-m", "tip commit")
    tip = _git(repo, "rev-parse", "HEAD")
    return {"repo": repo, "base": base, "tip": tip}


class VMFreeWriterDispatchSuitabilityTests(VMWriterSharedTestBase):
    """_execute_vm_free_writer carries repo and config_dir into check_vm_suitability and VMWriterAdapter.execute."""

    def _set_vm_verify_commands(self, mapping) -> None:
        cfg_path = self.config_dir / "local-exec.json"
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
        if mapping is None:
            doc.pop("vm_verify_commands", None)
        else:
            doc["vm_verify_commands"] = mapping
        cfg_path.write_text(json.dumps(doc), encoding="utf-8")

    def test_execute_vm_free_writer_accepts_configured_vm_verify_command(self) -> None:
        self._set_vm_verify_commands({self.REPO: ["npm test"]})
        ledger = self.new_ledger()
        suit_calls = []
        exec_tasks = []

        orig_suit = vm_adapter.check_vm_suitability
        orig_exec = vm_adapter.VMWriterAdapter.execute

        def spy_suit(task, **kw):
            suit_calls.append((dict(task) if isinstance(task, dict) else task, dict(kw)))
            return orig_suit(task, **kw)

        def spy_exec(adapter_self, attempt, **kw):
            task = kw.get("task")
            exec_tasks.append((dict(task) if isinstance(task, dict) else task, adapter_self.lease_adapter.config_dir))
            return orig_exec(adapter_self, attempt, **kw)

        clean_env = {k: v for k, v in os.environ.items() if k != "WORKRO_CONFIG_DIR"}
        with patch.dict(os.environ, clean_env, clear=True), \
             patch.object(vm_adapter, "check_vm_suitability", side_effect=spy_suit), \
             patch.object(vm_adapter.VMWriterAdapter, "execute", autospec=True, side_effect=spy_exec):
            res = self.run_lane(
                "vm_free",
                self.record("vm_free"),
                ledger,
                handover=self.handover(acceptance=["npm test"]),
            )

        self.assertEqual((res.status, res.submitted), ("completed", True), res)
        self.assertEqual(self.verbs(), ["acquire", "run", "release"])
        self.assertGreaterEqual(len(suit_calls), 2)
        first_task, first_kw = suit_calls[0]
        self.assertEqual(first_task.get("repo"), self.REPO)
        self.assertEqual(Path(first_kw.get("config_dir")).resolve(), self.config_dir.resolve())
        self.assertEqual(len(exec_tasks), 1)
        exec_task, lease_cfg_dir = exec_tasks[0]
        self.assertEqual(exec_task.get("repo"), self.REPO)
        self.assertEqual(Path(lease_cfg_dir).resolve(), self.config_dir.resolve())

    def test_execute_vm_free_writer_rejects_unconfigured_repo_or_command_fail_closed(self) -> None:
        cases = (
            ("unconfigured_command", {self.REPO: ["npm test"]}, ["cargo test"]),
            ("unconfigured_repo", {"other-org/other-repo": ["npm test"]}, ["npm test"]),
            ("missing_vm_verify_commands", None, ["npm test"]),
            ("two_heavy_commands_even_with_one_configured", {self.REPO: ["npm test"]}, ["npm test", "pytest -q"]),
        )
        for label, mapping, acceptance in cases:
            with self.subTest(case=label):
                self._set_vm_verify_commands(mapping)
                calls_log = self.entry_dir / "calls.jsonl"
                if calls_log.exists():
                    calls_log.unlink()
                ledger = self.new_ledger()
                res = self.run_lane(
                    "vm_free",
                    self.record("vm_free"),
                    ledger,
                    handover=self.handover(acceptance=acceptance),
                )
                self.assert_clean_reject(ledger, res, "vm_unsuitable_verify_env")
                self.assertEqual(self.verbs(), [])


class RemoteVerifyGroupsHomeIsolationTests(unittest.TestCase):
    """guard_remote_snapshot isolates HOME per verify group and cleans up temporary homes."""

    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-i578-rg-")))
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        self.snap = _make_git_snapshot(self.root)
        self.base_home = self.root / "verify-home"
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.base_home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def _guard(self, **kw):
        args = dict(
            base_sha=self.snap["base"],
            tip_sha=self.snap["tip"],
            allowed_files=["app.txt"],
            env=self.env,
            timeout_s=30.0,
        )
        args.update(kw)
        return accept.guard_remote_snapshot(str(self.snap["repo"]), **args)

    def test_multi_group_verify_groups_isolate_home_per_group_and_clean_up(self) -> None:
        trace_file = self.root / "homes.jsonl"
        group1_write = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "pathlib.Path(home, 'group1.marker').write_text('from-g1', encoding='utf-8'); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g1a', home]) + '\\n')"
            ),
        ]
        group1_check = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "marker = pathlib.Path(home, 'group1.marker'); "
                "assert marker.is_file() and marker.read_text(encoding='utf-8') == 'from-g1'; "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g1b', home]) + '\\n')"
            ),
        ]
        group2_check = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                f"prior = [json.loads(line) for line in pathlib.Path({str(trace_file)!r}).read_text(encoding='utf-8').splitlines()]; "
                "g1_home = prior[0][1]; "
                "assert home != g1_home, f'group 2 reused group 1 HOME: {home!r}'; "
                "assert not pathlib.Path(home, 'group1.marker').exists(), 'group 1 marker leaked into group 2 HOME'; "
                "ro = pathlib.Path(home, 'ro_dotfile'); "
                "ro.write_text('secret-free-ro', encoding='utf-8'); "
                "os.chmod(ro, 0o400); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g2a', home]) + '\\n')"
            ),
        ]

        res = self._guard(verify_groups=[[group1_write, group1_check], [group2_check]])
        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.reason, "ok")
        self.assertEqual(res.decision["verify_commands_run"], 3)
        self.assertEqual(res.decision["verify_exit_code"], 0)

        rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([tag for tag, _ in rows], ["g1a", "g1b", "g2a"])
        home_g1a, home_g1b, home_g2a = rows[0][1], rows[1][1], rows[2][1]
        self.assertEqual(home_g1a, home_g1b, "commands within the same group share their isolated HOME")
        self.assertNotEqual(home_g1a, home_g2a, "distinct groups must run with distinct isolated HOME directories")
        self.assertNotEqual(home_g1a, str(self.base_home))
        self.assertNotEqual(home_g2a, str(self.base_home))
        self.assertFalse(os.path.exists(home_g1a), "group 1 temporary HOME must be cleaned up")
        self.assertFalse(os.path.exists(home_g2a), "group 2 temporary HOME must be cleaned up")

    def test_multi_group_cleans_up_home_on_failure_and_stops_remaining_groups(self) -> None:
        trace_file = self.root / "fail-trace.jsonl"
        group1_fail = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib, sys; "
                "home = os.environ['HOME']; "
                "pathlib.Path(home, 'marker').write_text('x', encoding='utf-8'); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g1', home]) + '\\n'); "
                "sys.exit(2)"
            ),
        ]
        group2_never = [
            sys.executable,
            "-c",
            f"import json; open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g2', 'ran']) + '\\n')",
        ]
        res = self._guard(verify_groups=[[group1_fail], [group2_never]])
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, "verify_failed")
        self.assertEqual(res.decision["verify_commands_run"], 1)
        self.assertEqual(res.decision["verify_exit_code"], 2)
        rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "g1")
        self.assertFalse(os.path.exists(rows[0][1]), "failed group temporary HOME must still be cleaned up")

    def test_verify_groups_malformed_inputs_fail_closed(self) -> None:
        bad_cases = (
            ("empty_groups", [], "missing_verify_commands"),
            ("str_groups", "python3 -c pass", "verify_command_invalid"),
            ("empty_inner_group", [[]], "verify_command_invalid"),
            ("flat_str_element", ["python3 -c pass"], "verify_command_invalid"),
            ("forbidden_home_override", [[["HOME=/tmp/escape", sys.executable, "-c", "pass"]]], "verify_command_invalid"),
            ("shell_meta_in_group", [["python3 -c pass; echo bad"]], "verify_command_invalid"),
        )
        for label, groups, expected_reason in bad_cases:
            with self.subTest(case=label):
                res = self._guard(verify_groups=groups)
                self.assertFalse(res.accepted)
                self.assertEqual(res.reason, expected_reason)

    def test_verify_groups_without_ambient_home_still_isolates_and_cleans_up(self) -> None:
        trace_file = self.root / "no-home-trace.jsonl"
        env_no_home = {k: v for k, v in self.env.items() if k != "HOME"}
        g1 = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "pathlib.Path(home, 'marker').write_text('g1', encoding='utf-8'); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(home) + '\\n')"
            ),
        ]
        g2 = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "assert not pathlib.Path(home, 'marker').exists(); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(home) + '\\n')"
            ),
        ]
        res = self._guard(env=env_no_home, verify_groups=[[g1], [g2]])
        self.assertTrue(res.accepted, res.decision)
        homes = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(homes), 2)
        self.assertNotEqual(homes[0], homes[1])
        self.assertFalse(os.path.exists(homes[0]))
        self.assertFalse(os.path.exists(homes[1]))

    def test_flat_verify_commands_remains_backwards_compatible(self) -> None:
        self.base_home.mkdir(parents=True, exist_ok=True)
        cmd1 = [
            sys.executable,
            "-c",
            "import os, pathlib; pathlib.Path(os.environ['HOME'], 'flat_marker').write_text('ok', encoding='utf-8')",
        ]
        cmd2 = [
            sys.executable,
            "-c",
            "import os, pathlib; assert pathlib.Path(os.environ['HOME'], 'flat_marker').read_text(encoding='utf-8') == 'ok'",
        ]
        res = self._guard(verify_commands=[cmd1, cmd2])
        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.reason, "ok")
        self.assertEqual(res.decision["verify_commands_run"], 2)

    def test_verify_groups_string_commands_and_symlink_home_rejected(self) -> None:
        py = sys.executable
        check_script = self.root / "check_env.py"
        check_script.write_text(
            "import os, sys\n"
            "want = sys.argv[1]\n"
            "got = os.environ.get('WORKRO_TEST_VAR', '')\n"
            "raise SystemExit(0 if got == want else 1)\n",
            encoding="utf-8",
        )
        res = self._guard(
            verify_groups=[
                [f"WORKRO_TEST_VAR=bar {py} {check_script} bar"],
                [f"{py} {check_script} ''"],
            ]
        )
        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.decision["verify_commands_run"], 2)

        real_dir = self.root / "real-home"
        real_dir.mkdir(parents=True, exist_ok=True)
        link_home = self.root / "link-home"
        link_home.symlink_to(real_dir)
        bad_env = {**self.env, "HOME": str(link_home)}
        res_link = self._guard(env=bad_env, verify_groups=[[[py, "-c", "pass"]]])
        self.assertFalse(res_link.accepted)
        self.assertEqual(res_link.reason, "scratch_unavailable")

    def test_verify_groups_cleans_nested_mode_000_dirs_and_preserves_failure(self) -> None:
        trace_file = self.root / "locked-trace.jsonl"
        outside_dir = self.root / "outside-ro-dir"
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_file = self.root / "outside-ro-file.txt"
        outside_file.write_text("keep-me\n", encoding="utf-8")
        os.chmod(outside_file, 0o400)
        os.chmod(outside_dir, 0o500)
        self.addCleanup(lambda: os.chmod(outside_dir, 0o700) if outside_dir.exists() else None)
        self.addCleanup(lambda: os.chmod(outside_file, 0o600) if outside_file.exists() else None)

        lock_and_fail = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib, sys; "
                "home = pathlib.Path(os.environ['HOME']); "
                "sub = home / 'locked' / 'sub'; "
                "sub.mkdir(parents=True); "
                "target = sub / 'file.txt'; "
                "target.write_text('payload', encoding='utf-8'); "
                f"os.symlink({str(outside_dir)!r}, home / 'ext_dir_link'); "
                f"os.symlink({str(outside_file)!r}, home / 'ext_file_link'); "
                "os.chmod(target, 0o000); "
                "os.chmod(sub, 0o000); "
                "os.chmod(home / 'locked', 0o000); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['fail', str(home)]) + '\\n'); "
                "print('FAIL: locked nested directory test'); "
                "sys.exit(3)"
            ),
        ]

        res = self._guard(verify_groups=[[lock_and_fail]])
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, "verify_failed")
        self.assertEqual(res.decision["verify_commands_run"], 1)
        self.assertEqual(res.decision["verify_exit_code"], 3)

        rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        temp_home = rows[0][1]
        self.assertFalse(os.path.exists(temp_home), "nested mode 000 temp HOME must be fully removed")
        self.assertTrue(outside_dir.is_dir())
        self.assertTrue(outside_file.is_file())
        self.assertEqual(os.stat(outside_dir).st_mode & 0o777, 0o500)
        self.assertEqual(os.stat(outside_file).st_mode & 0o777, 0o400)

    def test_verify_groups_cleans_locked_home_on_pass_and_never_masks_result(self) -> None:
        trace_file = self.root / "locked-pass-trace.jsonl"
        lock_home_and_pass = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = pathlib.Path(os.environ['HOME']); "
                "sub = home / 'locked' / 'sub'; "
                "sub.mkdir(parents=True); "
                "(sub / 'file.txt').write_text('ok', encoding='utf-8'); "
                "os.chmod(sub, 0o000); "
                "os.chmod(home / 'locked', 0o000); "
                "os.chmod(home, 0o000); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(str(home)) + '\\n')"
            ),
        ]

        res = self._guard(verify_groups=[[lock_home_and_pass]])
        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.reason, "ok")
        self.assertEqual(res.decision["verify_commands_run"], 1)
        self.assertEqual(res.decision["verify_exit_code"], 0)
        temp_home = json.loads(trace_file.read_text(encoding="utf-8").strip())
        self.assertFalse(os.path.exists(temp_home), "chmod 000 temp HOME itself must be removed")

        # Even if rmtree keeps failing with OSError, cleanup must not mask the verification decision.
        fail_cmd = [sys.executable, "-c", "import sys; sys.exit(4)"]
        with patch("workro.accept_remote.shutil.rmtree", side_effect=PermissionError("persistent")):
            res_masked = self._guard(verify_groups=[[fail_cmd]])
        self.assertFalse(res_masked.accepted)
        self.assertEqual(res_masked.reason, "verify_failed")
        self.assertEqual(res_masked.decision["verify_exit_code"], 4)


class ExecLocalRemoteVerifyGroupsTests(unittest.TestCase):
    """exec_local.accept_remote_writer forwards verify_groups into guard_remote_snapshot."""

    REPO = "owner/demo-repo"

    def _fixture(self, policy_doc=None):
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-i578-el-")))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        info = _remote_repo(root)
        harness = _CloudReviewHarness(root / "env", push_url=info["bare_url"], reg_repo=info["reg_repo"])
        ledger = Ledger(str(harness.env.state_dir))
        _passing_review(ledger, "run-impl", info)
        if policy_doc is not None:
            (harness.env.config_dir / "accept-policy.json").write_text(json.dumps(policy_doc), encoding="utf-8")
        return root, info, harness, ledger

    def test_accept_remote_writer_forwards_policy_verify_groups_with_isolated_homes(self) -> None:
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-i578-el-pol-")))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        trace_file = root / "homes.jsonl"
        group1_write = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "pathlib.Path(home, 'group1.marker').write_text('from-g1', encoding='utf-8'); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g1a', home]) + '\\n')"
            ),
        ]
        group1_check = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "marker = pathlib.Path(home, 'group1.marker'); "
                "assert marker.is_file() and marker.read_text(encoding='utf-8') == 'from-g1'; "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g1b', home]) + '\\n')"
            ),
        ]
        group2_check = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                f"prior = [json.loads(line) for line in pathlib.Path({str(trace_file)!r}).read_text(encoding='utf-8').splitlines()]; "
                "assert home != prior[0][1]; "
                "assert not pathlib.Path(home, 'group1.marker').exists(); "
                f"open({str(trace_file)!r}, 'a', encoding='utf-8').write(json.dumps(['g2a', home]) + '\\n')"
            ),
        ]
        groups = [[group1_write, group1_check], [group2_check]]
        policy_doc = {
            "verify_groups": [[[sys.executable, "-c", "raise SystemExit(9)"]]],
            "repos": {
                self.REPO: {
                    "repo": self.REPO,
                    "verify_groups": groups,
                }
            },
        }
        fx_root, info, harness, ledger = self._fixture(policy_doc=policy_doc)
        seen_verify_groups = []
        orig_guard = accept.guard_remote_snapshot

        def spy_guard(*args, **kwargs):
            seen_verify_groups.append(kwargs.get("verify_groups"))
            return orig_guard(*args, **kwargs)

        with patch.object(accept, "guard_remote_snapshot", side_effect=spy_guard):
            res = exec_local.accept_remote_writer(
                state_dir=str(harness.env.state_dir),
                config_dir=str(harness.env.config_dir),
                repo_key=self.REPO,
                branch=info["branch"],
                expected_base=info["base"],
                tip_sha=info["tip"],
                allowed_files=["app.txt"],
                verify_commands=[group1_write, group1_check, group2_check],
                timeout_s=30.0,
                ledger=ledger,
                node="run-impl",
                decision_path=fx_root / "decision.json",
            )

        self.assertTrue(res.accepted, res.decision)
        self.assertEqual(res.reason, "ok")
        self.assertEqual(res.decision["verify_commands_run"], 3)
        self.assertEqual(seen_verify_groups, [groups])

        rows = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([tag for tag, _ in rows], ["g1a", "g1b", "g2a"])
        home_g1a, home_g1b, home_g2a = rows[0][1], rows[1][1], rows[2][1]
        self.assertEqual(home_g1a, home_g1b)
        self.assertNotEqual(home_g1a, home_g2a)
        self.assertFalse(os.path.exists(home_g1a))
        self.assertFalse(os.path.exists(home_g2a))

    def test_accept_remote_writer_explicit_verify_groups_flat_compat_and_fail_closed(self) -> None:
        # Flat verify_commands without verify_groups keeps verify_groups=None and shared verify-home.
        fx_flat, info_flat, harness_flat, ledger_flat = self._fixture(
            policy_doc={"repos": {self.REPO: {"repo": self.REPO, "verify_commands": [[sys.executable, "-c", "pass"]]}}}
        )
        cmd1 = [
            sys.executable,
            "-c",
            "import os, pathlib; pathlib.Path(os.environ['HOME'], 'flat.marker').write_text('ok', encoding='utf-8')",
        ]
        cmd2 = [
            sys.executable,
            "-c",
            "import os, pathlib; assert pathlib.Path(os.environ['HOME'], 'flat.marker').read_text(encoding='utf-8') == 'ok'",
        ]
        seen_flat = []
        orig_guard = accept.guard_remote_snapshot

        def spy_flat(*args, **kwargs):
            seen_flat.append(kwargs.get("verify_groups"))
            return orig_guard(*args, **kwargs)

        with patch.object(accept, "guard_remote_snapshot", side_effect=spy_flat):
            res_flat = exec_local.accept_remote_writer(
                state_dir=str(harness_flat.env.state_dir),
                config_dir=str(harness_flat.env.config_dir),
                repo_key=self.REPO,
                branch=info_flat["branch"],
                expected_base=info_flat["base"],
                tip_sha=info_flat["tip"],
                allowed_files=["app.txt"],
                verify_commands=[cmd1, cmd2],
                timeout_s=30.0,
                ledger=ledger_flat,
                node="run-impl",
                decision_path=fx_flat / "decision.json",
            )
        self.assertTrue(res_flat.accepted, res_flat.decision)
        self.assertEqual(seen_flat, [None])

        # Explicit verify_groups kwarg is forwarded even when accept-policy.json has no verify_groups.
        fx_exp, info_exp, harness_exp, ledger_exp = self._fixture()
        exp_trace = fx_exp / "explicit-homes.jsonl"
        g1 = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "pathlib.Path(home, 'group1.marker').write_text('g1', encoding='utf-8'); "
                f"open({str(exp_trace)!r}, 'a', encoding='utf-8').write(json.dumps(home) + '\\n')"
            ),
        ]
        g2 = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "home = os.environ['HOME']; "
                "assert not pathlib.Path(home, 'group1.marker').exists(); "
                f"open({str(exp_trace)!r}, 'a', encoding='utf-8').write(json.dumps(home) + '\\n')"
            ),
        ]
        res_exp = exec_local.accept_remote_writer(
            state_dir=str(harness_exp.env.state_dir),
            config_dir=str(harness_exp.env.config_dir),
            repo_key=self.REPO,
            branch=info_exp["branch"],
            expected_base=info_exp["base"],
            tip_sha=info_exp["tip"],
            allowed_files=["app.txt"],
            verify_groups=[[g1], [g2]],
            timeout_s=30.0,
            ledger=ledger_exp,
            node="run-impl",
            decision_path=fx_exp / "decision.json",
        )
        self.assertTrue(res_exp.accepted, res_exp.decision)
        exp_homes = [json.loads(line) for line in exp_trace.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(exp_homes), 2)
        self.assertNotEqual(exp_homes[0], exp_homes[1])
        self.assertFalse(os.path.exists(exp_homes[0]))
        self.assertFalse(os.path.exists(exp_homes[1]))

        # Malformed explicit or policy verify_groups fails closed.
        fx_bad_exp, info_bad_exp, harness_bad_exp, ledger_bad_exp = self._fixture()
        res_bad_exp = exec_local.accept_remote_writer(
            state_dir=str(harness_bad_exp.env.state_dir),
            config_dir=str(harness_bad_exp.env.config_dir),
            repo_key=self.REPO,
            branch=info_bad_exp["branch"],
            expected_base=info_bad_exp["base"],
            tip_sha=info_bad_exp["tip"],
            allowed_files=["app.txt"],
            verify_commands=[[sys.executable, "-c", "pass"]],
            verify_groups="not-a-sequence",  # type: ignore[arg-type]
            timeout_s=30.0,
            ledger=ledger_bad_exp,
            node="run-impl",
            decision_path=fx_bad_exp / "decision.json",
        )
        self.assertFalse(res_bad_exp.accepted)
        self.assertEqual(res_bad_exp.reason, "verify_command_invalid")

        fx_bad_pol, info_bad_pol, harness_bad_pol, ledger_bad_pol = self._fixture(
            policy_doc={"repos": {self.REPO: {"repo": self.REPO, "verify_groups": [[]]}}}
        )
        res_bad_pol = exec_local.accept_remote_writer(
            state_dir=str(harness_bad_pol.env.state_dir),
            config_dir=str(harness_bad_pol.env.config_dir),
            repo_key=self.REPO,
            branch=info_bad_pol["branch"],
            expected_base=info_bad_pol["base"],
            tip_sha=info_bad_pol["tip"],
            allowed_files=["app.txt"],
            verify_commands=[[sys.executable, "-c", "pass"]],
            timeout_s=30.0,
            ledger=ledger_bad_pol,
            node="run-impl",
            decision_path=fx_bad_pol / "decision.json",
        )
        self.assertFalse(res_bad_pol.accepted)
        self.assertEqual(res_bad_pol.reason, "verify_command_invalid")


if __name__ == "__main__":
    unittest.main()
