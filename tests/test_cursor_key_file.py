"""Acceptance tests K1-K5 for configuration-only cursor_cloud key_file and egress paths.

Synthetic data only; temporary dummy files only; never real keys or private hostnames.
"""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import cursor_cloud, dispatch, exec_local
from workro.ledger import Ledger
from workro.policy import policy_digest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VENDOR_CURSOR_DISPATCH = _REPO_ROOT / "vendor" / "legacy" / "scripts" / "cloud" / "cursor-dispatch.sh"

_CURSOR_FOUR_ENV_VARS = (
    "WORKRO_CURSOR_API_KEY_FILE",
    "WORKRO_REPO_POLICY",
    "WORKRO_CLOUD_LANE_FILE",
    "WORKRO_POLICY_REQUIRED",
)
_SHA_A = "1111111111111111111111111111111111111111"


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


def _tree_text(root: Path) -> str:
    if not root.exists():
        return ""
    chunks: List[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        chunks.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(chunks)


class CursorKeyFileTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(str(self.root)))
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self.state = os.path.realpath(self.state)
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._env_patch = patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "WORKRO_CONFIG_DIR": str(self.config_dir),
                "WORKRO_STATE_DIR": self.state,
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        # Offline local bare remote with base commit (no network).
        self.bare_remote = self.root / "bare_remote.git"
        self.git(self.root, "init", "--bare", "-q", str(self.bare_remote))
        self.git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")

        # Synthetic dummy files outside repo_dir and state_dir.
        self.secrets_dir = self.root / "cursor_cfg_files"
        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        self.dummy_key = self.secrets_dir / "sentinel_cursor_key_dummy"
        self.dummy_key.write_text("synth-dummy-key-0001\n", encoding="utf-8")
        self.dummy_key.chmod(0o600)

        self.dummy_policy = self.secrets_dir / "sentinel_repo_policy_dummy.json"
        self.dummy_policy.write_text(
            json.dumps({self.REPO: {"local_only": False}}) + "\n",
            encoding="utf-8",
        )
        self.dummy_policy.chmod(0o644)

        self.dummy_lane = self.secrets_dir / "sentinel_cloud_lane_dummy.md"
        self.dummy_lane.write_text(f"| {self.REPO} |\n", encoding="utf-8")
        self.dummy_lane.chmod(0o644)

        self.dummy_policy_required = self.REPO

        self.env_dump = self.root / "child_env.json"
        self.call_marker = self.root / "child_called.log"
        self.fake_script = self._write_fake_python_script("fake_cursor_dispatch.py")

    def _write_fake_python_script(
        self,
        name: str,
        *,
        fail_when_missing_key: bool = False,
        exit_code: int = 0,
        echo_env_on_stderr: bool = False,
    ) -> Path:
        script = self.root / name
        body = (
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"env_dump = {str(self.env_dump)!r}\n"
            f"marker = {str(self.call_marker)!r}\n"
            "with open(marker, 'a', encoding='utf-8') as mf:\n"
            "    mf.write('CALLED\\n')\n"
            "with open(env_dump, 'w', encoding='utf-8') as ef:\n"
            "    json.dump(dict(os.environ), ef, sort_keys=True)\n"
            "task = ''\n"
            "args = sys.argv[1:]\n"
            "for i, a in enumerate(args):\n"
            "    if a == '--task' and i + 1 < len(args):\n"
            "        task = args[i + 1]\n"
            f"if {bool(echo_env_on_stderr)!r}:\n"
            "    sys.stderr.write(\n"
            "        'err key=' + os.environ.get('WORKRO_CURSOR_API_KEY_FILE', '')\n"
            "        + ' policy=' + os.environ.get('WORKRO_REPO_POLICY', '')\n"
            "        + ' lane=' + os.environ.get('WORKRO_CLOUD_LANE_FILE', '') + '\\n'\n"
            "    )\n"
            f"if {bool(fail_when_missing_key)!r}:\n"
            "    if not os.environ.get('WORKRO_REPO_POLICY') or not os.environ.get('WORKRO_CLOUD_LANE_FILE'):\n"
            "        sys.stderr.write('missing egress policy env\\n')\n"
            "        sys.exit(66)\n"
            "    if not os.environ.get('WORKRO_CURSOR_API_KEY_FILE'):\n"
            "        sys.stderr.write('missing WORKRO_CURSOR_API_KEY_FILE\\n')\n"
            "        sys.exit(2)\n"
            f"if {int(exit_code)!r} != 0:\n"
            f"    sys.exit({int(exit_code)!r})\n"
            "print(f'agent=bc_synth_001 branch=workro/{task} url=https://cursor.example/agents/bc_synth_001')\n"
        )
        script.write_text(body, encoding="utf-8")
        script.chmod(0o700)
        return script

    def _write_configs(
        self,
        *,
        cursor_cloud_extra: Optional[Dict[str, Any]] = None,
        dispatch_script: Optional[Path] = None,
        extra_repos: Optional[Dict[str, str]] = None,
        claude_cloud_block: Optional[Dict[str, Any]] = None,
    ) -> None:
        routing = {
            "ratings": [
                {
                    "id": "impl-cursor", "source": "owner line", "task_type": "implement",
                    "agent": "cursor", "family": "cursor", "group": "cursor",
                    "model": "composer-2.5", "effort": "high", "priority": 0,
                },
            ],
            "groups": {"cursor": ["cursor"]},
            "group_members": {"cursor": ["acct-c1"]},
        }
        lanes = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [
                {
                    "id": "cursor-cloud", "agent": "cursor", "account_lane": "cursor",
                    "placement": "cursor_cloud", "priority": 0, "key": "direct", "status": "live",
                    "entry": "scripts/cloud/cursor-dispatch.sh",
                    "submit_point": "cursor_cloud_dispatch_invoked",
                    "reject_codes": [8, 64, 65, 66],
                    "probe": "fixture probe", "source": "plan",
                },
            ],
        }
        repos = {self.REPO: str(self.repo_dir)}
        if extra_repos:
            repos.update(extra_repos)
        cc: Dict[str, Any] = {
            "dispatch_script": str(dispatch_script or self.fake_script),
            "base": "main",
            "wait_timeout_s": 60,
            "poll_s": 1,
        }
        if cursor_cloud_extra:
            cc.update(cursor_cloud_extra)
        local_exec: Dict[str, Any] = {
            "repos": repos,
            "repo_push_urls": {self.REPO: self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "cursor_cloud": cc,
        }
        if claude_cloud_block is not None:
            local_exec["claude_cloud"] = claude_cloud_block
        self.write_operator_configs(routing=routing, lanes=lanes, local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )

    def _make_record(self, node_id: str = "impl-k1", task_id: str = "impl-k1", **overrides: Any) -> exec_local.DispatchRecord:
        base = dict(
            node_id=node_id, task_id=task_id, attempt_id=1, lane="cursor-cloud",
            agent="cursor", model="composer-2.5", effort="high", account_handle="acct-c1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: implement synthetic task", node_type="implement", family="cursor",
            fence=1, branch=f"workro/{task_id}",
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def _prepare_preflight_dispatch(self, *, unset=None, key_size=8):
        payload = b"dummy012"[:key_size]
        self.dummy_key.write_bytes(payload)
        paths = {
            "key_file": str(self.dummy_key),
            "repo_policy": str(self.dummy_policy),
            "cloud_lane_file": str(self.dummy_lane),
        }
        if unset is not None:
            del paths[unset]
        self._write_configs(cursor_cloud_extra=paths)
        claim = self.intake_plan_claim()
        record = self._make_record()
        Ledger(self.state).append({
            "type": "route", "node": claim["node"], "attempt": claim["attempt"],
            "fence": claim["fence"], "placement": "cursor_cloud", "lane": record.lane,
            "agent": record.agent, "model": record.model, "family": record.family,
            "effort": record.effort, "account": record.account_handle,
        })
        return payload

    def _invoke_preflight_dispatch(self):
        return self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))

    def _assert_preflight_refusal(self, reason):
        before = self.ledger_bytes()
        with patch.object(dispatch, "_dispatch_seat", wraps=dispatch._dispatch_seat) as take_seat:
            code, rows, stderr = self._invoke_preflight_dispatch()
        self.assertEqual((code, rows[0]["reason"]), (1, reason), rows)
        self.assertEqual((rows[0]["status"], rows[0]["submitted"], rows[0]["slot_kept"]),
                         ("rejected", False, False))
        take_seat.assert_not_called()
        self.assertFalse(self.call_marker.exists())
        self.assertEqual(self.ledger_bytes(), before)
        return rows, stderr

    def test_dispatch_refuses_unset_key_file_before_seat(self) -> None:
        self._prepare_preflight_dispatch(unset="key_file")
        self._assert_preflight_refusal("cursor_key_file_not_configured")

    def test_dispatch_refuses_unset_repo_policy_before_seat(self) -> None:
        self._prepare_preflight_dispatch(unset="repo_policy")
        self._assert_preflight_refusal("cursor_repo_policy_not_configured")

    def test_dispatch_refuses_unset_cloud_lane_file_before_seat(self) -> None:
        self._prepare_preflight_dispatch(unset="cloud_lane_file")
        self._assert_preflight_refusal("cursor_cloud_lane_file_not_configured")

    def test_dispatch_refuses_seven_byte_key_before_seat(self) -> None:
        self._prepare_preflight_dispatch(key_size=7)
        self._assert_preflight_refusal("cursor_key_file_too_short")

    def test_dispatch_accepts_eight_byte_key(self) -> None:
        self._prepare_preflight_dispatch()
        code, rows, stderr = self._invoke_preflight_dispatch()
        self.assertEqual((code, rows[0]["status"]), (0, "submitted"), stderr)
        self.assertTrue(self.call_marker.exists())

    def test_short_key_bytes_are_absent_from_refusal_output_and_ledger(self) -> None:
        payload = self._prepare_preflight_dispatch(key_size=7)
        rows, stderr = self._assert_preflight_refusal("cursor_key_file_too_short")
        self.assertNotIn(payload, json.dumps(rows).encode())
        self.assertNotIn(payload, stderr.encode())
        self.assertNotIn(payload, self.ledger_bytes())

    def test_claude_dispatch_accepts_unset_cursor_fields(self) -> None:
        self._write_configs(claude_cloud_block={"dispatch_script": str(self.fake_script)})
        record = self._make_record(lane="claude-cloud", agent="claude", model="sonnet", family="anthropic")
        with patch.object(cursor_cloud, "_claude_plane_refusal", return_value=None):
            result = cursor_cloud.execute_cursor_cloud(
                record, placement="claude_cloud", ledger=Ledger(self.state), config_dir=self.config_dir,
                now=1700000000.0, runner=lambda *a, **kw: exec_local.CommandResult(
                    0, json.dumps({"dispatch_id": "fixture-dispatch", "branch": record.branch}) + "\n"
                ),
            )
        self.assertEqual((result.status, result.submitted), ("submitted", True), result.reason)

    # ------------------------------------------------------------------
    # K1: inherited four vars dropped; missing config stops before launch
    # ------------------------------------------------------------------
    def test_k1_parent_env_vars_dropped_and_dispatch_fails_closed(self) -> None:
        fail_script = self._write_fake_python_script("fake_k1_failclosed.py", fail_when_missing_key=True)
        self._write_configs(dispatch_script=fail_script)
        inherited_env = {
            "WORKRO_CURSOR_API_KEY_FILE": str(self.dummy_key),
            "WORKRO_REPO_POLICY": str(self.dummy_policy),
            "WORKRO_CLOUD_LANE_FILE": str(self.dummy_lane),
            "WORKRO_POLICY_REQUIRED": self.dummy_policy_required,
        }
        # 1. Check the child env builder and the adapter's earlier refusal independently.
        ledger_a = Ledger(str(self.root / "state_k1_a"))
        with patch.dict(os.environ, inherited_env, clear=False):
            cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir)
            self.assertIsNone(err)
            child_env = cursor_cloud._cursor_child_env(cfg)
            ex_a = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-k1a", "impl-k1a"),
                placement="cursor_cloud",
                ledger=ledger_a,
                handover={"node": "impl-k1a", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        for var in _CURSOR_FOUR_ENV_VARS:
            self.assertNotIn(var, child_env)
        self.assertNotEqual(ex_a.status, "submitted")
        self.assertIsNot(ex_a.submitted, True)
        self.assertEqual(ex_a.reason, "cursor_key_file_not_configured")
        self.assertFalse(self.call_marker.exists())
        self.assertFalse(self.env_dump.exists())

        # 2. Configuring the vendored script still refuses in the adapter.
        self._write_configs(dispatch_script=_VENDOR_CURSOR_DISPATCH)
        ledger_b = Ledger(str(self.root / "state_k1_b"))
        with patch.dict(os.environ, inherited_env, clear=False):
            ex_b = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-k1b", "impl-k1b"),
                placement="cursor_cloud",
                ledger=ledger_b,
                handover={"node": "impl-k1b", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        self.assertNotEqual(ex_b.status, "submitted")
        self.assertIsNot(ex_b.submitted, True)
        self.assertEqual(ex_b.reason, "cursor_key_file_not_configured")
        self.assertIsNone(ex_b.exit_code)

    # ------------------------------------------------------------------
    # K2: configured four vars reach child env exactly (plus base allowlist)
    # ------------------------------------------------------------------
    def test_k2_configured_four_vars_passed_exclusively_to_cursor_child(self) -> None:
        self._write_configs(
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": f"{self.REPO} other/repo",
            },
        )
        parent_overrides = {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "WORKRO_CURSOR_API_KEY_FILE": str(self.root / "wrong_parent_key"),
            "WORKRO_REPO_POLICY": str(self.root / "wrong_parent_policy.json"),
            "WORKRO_CLOUD_LANE_FILE": str(self.root / "wrong_parent_lane.md"),
            "WORKRO_POLICY_REQUIRED": "wrong/parent",
            "UNRELATED_ENV_VAR": "must-not-appear-in-child",
            "EXTRA_PARENT_VAR": "must-not-leak-to-child",
        }
        expected_four = {
            "WORKRO_CURSOR_API_KEY_FILE": str(self.dummy_key),
            "WORKRO_REPO_POLICY": str(self.dummy_policy),
            "WORKRO_CLOUD_LANE_FILE": str(self.dummy_lane),
            "WORKRO_POLICY_REQUIRED": f"{self.REPO} other/repo",
        }

        # 1. Exact env inspection via injectable runner: base allowlist + configured four, nothing else.
        captured_env: Dict[str, str] = {}
        git_envs: List[Dict[str, str]] = []

        def _spy_git(argv, cwd=None, env=None, timeout=None):
            git_envs.append(dict(env or {}))
            p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
            return exec_local.CommandResult(p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace"))

        ledger_r = Ledger(str(self.root / "state_k2_runner"))
        with patch.dict(os.environ, parent_overrides, clear=False):
            expected_base_keys = set(cursor_cloud._clean_env().keys())
            ex_r = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-k2r", "impl-k2r"),
                placement="cursor_cloud",
                ledger=ledger_r,
                handover={"node": "impl-k2r", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
                runner=lambda argv, cwd=None, env=None, timeout=None: (
                    captured_env.update(env or {}),
                    exec_local.CommandResult(0, "agent=bc_k2_r branch=workro/impl-k2r url=https://cursor.example/k2r\n"),
                )[1],
                git_runner=_spy_git,
            )
        self.assertEqual(ex_r.status, "submitted", ex_r.reason)
        self.assertEqual(set(captured_env.keys()), expected_base_keys | set(expected_four.keys()))
        for k, v in expected_four.items():
            self.assertEqual(captured_env[k], v)
        self.assertNotIn("UNRELATED_ENV_VAR", captured_env)
        self.assertNotIn("EXTRA_PARENT_VAR", captured_env)
        # Git children must never receive any of the four cursor variables.
        self.assertTrue(git_envs)
        for genv in git_envs:
            for var in _CURSOR_FOUR_ENV_VARS:
                self.assertNotIn(var, genv)

        # 2. Real subprocess fake script also receives the configured four and nothing from parent overrides.
        ledger_s = Ledger(str(self.root / "state_k2_sub"))
        with patch.dict(os.environ, parent_overrides, clear=False):
            ex_s = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-k2s", "impl-k2s"),
                placement="cursor_cloud",
                ledger=ledger_s,
                handover={"node": "impl-k2s", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        self.assertEqual(ex_s.status, "submitted", ex_s.reason)
        sub_env = json.loads(self.env_dump.read_text(encoding="utf-8"))
        for k, v in expected_four.items():
            self.assertEqual(sub_env.get(k), v)
        self.assertNotIn("UNRELATED_ENV_VAR", sub_env)
        self.assertNotIn("EXTRA_PARENT_VAR", sub_env)
        # Filter out platform/python runtime injected vars only if present; no other parent vars may leak.
        allowed_keys = set(cursor_cloud._ENV_ALLOW) | set(expected_four.keys()) | {"__PYVENV_LAUNCHER__", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
        self.assertTrue(set(sub_env.keys()).issubset(allowed_keys), set(sub_env.keys()) - allowed_keys)

        # 3. With only egress vars configured, the adapter refuses even if the parent has a key path.
        self._write_configs(
            dispatch_script=_VENDOR_CURSOR_DISPATCH,
            cursor_cloud_extra={
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.REPO,
            },
        )
        ledger_p = Ledger(str(self.root / "state_k2_partial"))
        with patch.dict(os.environ, parent_overrides, clear=False):
            ex_p = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-k2p", "impl-k2p"),
                placement="cursor_cloud",
                ledger=ledger_p,
                handover={"node": "impl-k2p", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        self.assertNotEqual(ex_p.status, "submitted")
        self.assertIsNot(ex_p.submitted, True)
        self.assertEqual(ex_p.reason, "cursor_key_file_not_configured")
        self.assertIsNone(ex_p.exit_code)

    def test_k2_loader_never_opens_key_file(self) -> None:
        self._write_configs(
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.REPO,
            },
        )
        opened: List[str] = []
        real_open = builtins.open
        real_os_open = os.open

        def _spy_open(file, *args, **kwargs):
            opened.append(os.fspath(file) if isinstance(file, (str, bytes, os.PathLike)) else str(file))
            return real_open(file, *args, **kwargs)

        def _spy_os_open(path, *args, **kwargs):
            opened.append(os.fspath(path) if isinstance(path, (str, bytes, os.PathLike)) else str(path))
            return real_os_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=_spy_open), patch("os.open", side_effect=_spy_os_open):
            cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
        self.assertIsNone(err)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["key_file"], str(self.dummy_key))
        key_name = self.dummy_key.name
        self.assertFalse(any(key_name in p for p in opened), opened)

    # ------------------------------------------------------------------
    # K3: invalid key_file, repo_policy, cloud_lane_file, policy_required
    # ------------------------------------------------------------------
    def test_k3_invalid_key_file_cases_each_have_distinct_reason_and_start_no_child(self) -> None:
        # Prepare each invalid key_file fixture.
        leaf_sym = self.secrets_dir / "key_leaf_symlink"
        leaf_sym.symlink_to(self.dummy_key)

        sym_parent = self.root / "sym_parent_dir"
        sym_parent.symlink_to(self.secrets_dir)
        parent_sym_key = sym_parent / self.dummy_key.name

        dangling_sym = self.secrets_dir / "key_dangling_symlink"
        dangling_sym.symlink_to(self.secrets_dir / "does_not_exist_target")

        key_dir = self.secrets_dir / "key_is_a_directory"
        key_dir.mkdir()
        key_dir.chmod(0o700)

        key_fifo = self.secrets_dir / "key_is_a_fifo"
        os.mkfifo(key_fifo, 0o600)

        group_readable = self.secrets_dir / "key_group_readable"
        group_readable.write_text("synth-dummy-key-0002\n", encoding="utf-8")
        group_readable.chmod(0o640)

        world_readable = self.secrets_dir / "key_world_readable"
        world_readable.write_text("synth-dummy-key-0003\n", encoding="utf-8")
        world_readable.chmod(0o604)

        missing_key = self.secrets_dir / "key_does_not_exist"

        key_in_repo = self.repo_dir / "sentinel_key_in_repo"
        key_in_repo.write_text("synth-dummy-key-0004\n", encoding="utf-8")
        key_in_repo.chmod(0o600)

        non_git_cfg_repo = self.root / "configured_non_git_repo"
        non_git_cfg_repo.mkdir()
        key_in_cfg_repo = non_git_cfg_repo / "sentinel_key_in_cfg_repo"
        key_in_cfg_repo.write_text("synth-dummy-key-0005\n", encoding="utf-8")
        key_in_cfg_repo.chmod(0o600)

        state_for_k3 = self.root / "state_k3_isolated"
        state_for_k3.mkdir()
        key_in_state = state_for_k3 / "sentinel_key_in_state"
        key_in_state.write_text("synth-dummy-key-0006\n", encoding="utf-8")
        key_in_state.chmod(0o600)

        core_cases: List[Tuple[str, Any]] = [
            ("symlink", str(leaf_sym)),
            ("directory", str(key_dir)),
            ("group_readable", str(group_readable)),
            ("missing", str(missing_key)),
            ("relative", "relative/dummy.key"),
            ("in_repo", str(key_in_repo)),
            ("in_state_dir", str(key_in_state)),
        ]
        core_reasons: Dict[str, str] = {}

        for label, bad_val in core_cases:
            with self.subTest(core_case=label):
                self.call_marker.unlink(missing_ok=True)
                self._write_configs(
                    cursor_cloud_extra={"key_file": bad_val},
                    extra_repos={"other/nongit": str(non_git_cfg_repo)},
                )
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_for_k3))
                self.assertIsNone(cfg)
                self.assertIsInstance(err, str)
                self.assertTrue(err, label)
                core_reasons[label] = err

                ledger = Ledger(str(state_for_k3))
                before = ledger.read_events()
                ex = cursor_cloud.execute_cursor_cloud(
                    self._make_record(f"impl-k3-{label}", f"impl-k3-{label}"),
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": f"impl-k3-{label}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual((ex.status, ex.submitted, ex.reason), ("rejected", False, err))
                self.assertFalse(self.call_marker.exists(), f"child started for {label}")
                self.assertEqual(ledger.read_events(), before)

        # Every core refusal mode has its own distinct named reason.
        self.assertEqual(len(set(core_reasons.values())), len(core_reasons), core_reasons)

        # Additional edge cases for key_file.
        extra_key_cases: List[Tuple[str, Any, str]] = [
            ("parent_dir_symlink", str(parent_sym_key), core_reasons["symlink"]),
            ("dangling_symlink", str(dangling_sym), core_reasons["symlink"]),
            ("world_readable", str(world_readable), core_reasons["group_readable"]),
            ("fifo", str(key_fifo), "cursor_key_file_not_regular"),
            ("in_config_repos", str(key_in_cfg_repo), core_reasons["in_repo"]),
            ("empty_str", "", "invalid_cursor_key_file"),
            ("control_char", str(self.dummy_key) + "\n", "invalid_cursor_key_file"),
            ("non_string", 12345, "invalid_cursor_key_file"),
        ]
        for label, bad_val, expected_reason in extra_key_cases:
            with self.subTest(extra_key_case=label):
                self._write_configs(
                    cursor_cloud_extra={"key_file": bad_val},
                    extra_repos={"other/nongit": str(non_git_cfg_repo)},
                )
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_for_k3))
                self.assertIsNone(cfg)
                self.assertEqual(err, expected_reason)

        # Wrong owner check (via mocked getuid without touching real files).
        self._write_configs(cursor_cloud_extra={"key_file": str(self.dummy_key)})
        with patch("workro.cursor_cloud.os.getuid", return_value=os.getuid() + 1):
            cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_for_k3))
        self.assertIsNone(cfg)
        self.assertEqual(err, "cursor_key_file_wrong_owner")

        # Direct config load without explicit state_dir still catches key_file inside WORKRO_STATE_DIR.
        Path(self.state).mkdir(parents=True, exist_ok=True)
        key_in_env_state = Path(self.state) / "sentinel_key_in_env_state"
        key_in_env_state.write_text("synth-dummy-key-0007\n", encoding="utf-8")
        key_in_env_state.chmod(0o600)
        self._write_configs(cursor_cloud_extra={"key_file": str(key_in_env_state)})
        self.assertEqual(
            cursor_cloud.load_cursor_cloud_config(self.config_dir),
            (None, "cursor_key_file_in_state_dir"),
        )

    def test_k3_invalid_egress_fields_each_refuse_with_own_reason_and_start_no_child(self) -> None:
        sym_policy = self.secrets_dir / "sym_policy.json"
        sym_policy.symlink_to(self.dummy_policy)
        sym_lane = self.secrets_dir / "sym_lane.md"
        sym_lane.symlink_to(self.dummy_lane)

        in_repo_policy = self.repo_dir / "policy_in_repo.json"
        in_repo_policy.write_text("{}\n", encoding="utf-8")
        in_repo_lane = self.repo_dir / "lane_in_repo.md"
        in_repo_lane.write_text("|a/b|\n", encoding="utf-8")

        state_k3e = self.root / "state_k3_egress"
        state_k3e.mkdir()
        in_state_policy = state_k3e / "policy_in_state.json"
        in_state_policy.write_text("{}\n", encoding="utf-8")
        in_state_lane = state_k3e / "lane_in_state.md"
        in_state_lane.write_text("|a/b|\n", encoding="utf-8")

        cases: List[Tuple[str, Dict[str, Any], str]] = [
            ("policy_relative", {"repo_policy": "rel/policy.json"}, "cursor_repo_policy_not_absolute"),
            ("policy_symlink", {"repo_policy": str(sym_policy)}, "cursor_repo_policy_symlink"),
            ("policy_dir", {"repo_policy": str(self.secrets_dir)}, "cursor_repo_policy_is_dir"),
            ("policy_missing", {"repo_policy": str(self.secrets_dir / "absent.json")}, "cursor_repo_policy_missing"),
            ("policy_in_repo", {"repo_policy": str(in_repo_policy)}, "cursor_repo_policy_in_repo"),
            ("policy_in_state", {"repo_policy": str(in_state_policy)}, "cursor_repo_policy_in_state_dir"),
            ("lane_relative", {"cloud_lane_file": "rel/lane.md"}, "cursor_cloud_lane_file_not_absolute"),
            ("lane_symlink", {"cloud_lane_file": str(sym_lane)}, "cursor_cloud_lane_file_symlink"),
            ("lane_dir", {"cloud_lane_file": str(self.secrets_dir)}, "cursor_cloud_lane_file_is_dir"),
            ("lane_missing", {"cloud_lane_file": str(self.secrets_dir / "absent.md")}, "cursor_cloud_lane_file_missing"),
            ("lane_in_repo", {"cloud_lane_file": str(in_repo_lane)}, "cursor_cloud_lane_file_in_repo"),
            ("lane_in_state", {"cloud_lane_file": str(in_state_lane)}, "cursor_cloud_lane_file_in_state_dir"),
            ("req_empty", {"policy_required": ""}, "invalid_cursor_policy_required"),
            ("req_spaces_only", {"policy_required": "   "}, "invalid_cursor_policy_required"),
            ("req_newline", {"policy_required": f"{self.REPO}\nother/repo"}, "invalid_cursor_policy_required"),
            ("req_tab", {"policy_required": f"{self.REPO}\tother/repo"}, "invalid_cursor_policy_required"),
            ("req_nul", {"policy_required": f"{self.REPO}\x00bad"}, "invalid_cursor_policy_required"),
            ("req_glob", {"policy_required": "owner/*"}, "invalid_cursor_policy_required"),
            ("req_shell_meta", {"policy_required": f"{self.REPO};id"}, "invalid_cursor_policy_required"),
            ("req_dotdot", {"policy_required": "owner/../repo"}, "invalid_cursor_policy_required"),
            ("req_non_str", {"policy_required": [self.REPO]}, "invalid_cursor_policy_required"),
        ]
        for label, extra, expected in cases:
            with self.subTest(case=label):
                self.call_marker.unlink(missing_ok=True)
                self._write_configs(cursor_cloud_extra=extra)
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_k3e))
                self.assertIsNone(cfg)
                self.assertEqual(err, expected)

                ledger = Ledger(str(state_k3e))
                ex = cursor_cloud.execute_cursor_cloud(
                    self._make_record(f"impl-e-{label}", f"impl-e-{label}"),
                    placement="cursor_cloud",
                    ledger=ledger,
                    handover={"node": f"impl-e-{label}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual((ex.status, ex.submitted, ex.reason), ("rejected", False, expected))
                self.assertFalse(self.call_marker.exists(), f"child started for {label}")

    # ------------------------------------------------------------------
    # K4: configured path string never appears in ledger, receipts, reasons
    # ------------------------------------------------------------------
    def test_k4_configured_paths_never_leak_into_ledger_receipts_or_reasons(self) -> None:
        # Use a directory containing a space so generic _PATH_RE alone cannot hide the tail;
        # redaction must explicitly scrub configured path literals.
        spaced_dir = self.root / "k4 secret dir"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        k4_key = spaced_dir / "sentinel_k4_key_tok"
        k4_key.write_text("synth-dummy-key-k4\n", encoding="utf-8")
        k4_key.chmod(0o600)
        k4_policy = spaced_dir / "sentinel_k4_policy_tok"
        k4_policy.write_text(json.dumps({self.REPO: {"local_only": False}}) + "\n", encoding="utf-8")
        k4_lane = spaced_dir / "sentinel_k4_lane_tok"
        k4_lane.write_text(f"| {self.REPO} |\n", encoding="utf-8")

        sentinels = (
            str(k4_key),
            k4_key.name,
            str(k4_policy),
            k4_policy.name,
            str(k4_lane),
            k4_lane.name,
        )

        def _assert_no_leak(label: str, state_path: Path, *texts: Any) -> None:
            blob = "\n".join([_tree_text(state_path)] + [str(t or "") for t in texts])
            for s in sentinels:
                self.assertNotIn(s, blob, f"leaked {s!r} in {label}: {blob}")

        # 1. K1-style fail-closed with parent env set and config empty.
        st_k1 = self.root / "state_k4_k1"
        fail_s = self._write_fake_python_script("fake_k4_k1.py", fail_when_missing_key=True, echo_env_on_stderr=True)
        self._write_configs(dispatch_script=fail_s)
        with patch.dict(
            os.environ,
            {
                "WORKRO_CURSOR_API_KEY_FILE": str(k4_key),
                "WORKRO_REPO_POLICY": str(k4_policy),
                "WORKRO_CLOUD_LANE_FILE": str(k4_lane),
                "WORKRO_POLICY_REQUIRED": self.REPO,
            },
            clear=False,
        ):
            ex1 = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-k4-1", "impl-k4-1"),
                placement="cursor_cloud",
                ledger=Ledger(str(st_k1)),
                handover={"node": "impl-k4-1", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        _assert_no_leak("k1", st_k1, ex1, ex1.reason)

        # 2. Failing dispatch (exit 2 -> unknown_submitted) whose stderr echoes configured paths.
        st_k2_err = self.root / "state_k4_fail2"
        echo_fail2 = self._write_fake_python_script("fake_k4_fail2.py", exit_code=2, echo_env_on_stderr=True)
        self._write_configs(
            dispatch_script=echo_fail2,
            cursor_cloud_extra={
                "key_file": str(k4_key),
                "repo_policy": str(k4_policy),
                "cloud_lane_file": str(k4_lane),
                "policy_required": self.REPO,
            },
        )
        ex2 = cursor_cloud.execute_cursor_cloud(
            self._make_record("impl-k4-2", "impl-k4-2"),
            placement="cursor_cloud",
            ledger=Ledger(str(st_k2_err)),
            handover={"node": "impl-k4-2", "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertTrue(ex2.reason and ex2.reason.startswith("cursor_cloud_env"), ex2.reason)
        _assert_no_leak("fail_exit_2", st_k2_err, ex2, ex2.reason)

        # 3. Retryable failure (exit 8 -> before_submit_point receipt) whose stderr echoes configured paths.
        st_k2_rl = self.root / "state_k4_fail8"
        echo_fail8 = self._write_fake_python_script("fake_k4_fail8.py", exit_code=8, echo_env_on_stderr=True)
        self._write_configs(
            dispatch_script=echo_fail8,
            cursor_cloud_extra={
                "key_file": str(k4_key),
                "repo_policy": str(k4_policy),
                "cloud_lane_file": str(k4_lane),
                "policy_required": self.REPO,
            },
        )
        ex8 = cursor_cloud.execute_cursor_cloud(
            self._make_record("impl-k4-8", "impl-k4-8"),
            placement="cursor_cloud",
            ledger=Ledger(str(st_k2_rl)),
            handover={"node": "impl-k4-8", "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertEqual(ex8.status, "backpressure")
        _assert_no_leak("fail_exit_8", st_k2_rl, ex8, ex8.reason)

        # 4. K3-style config refusals (every refusal kind with sentinel path names).
        st_k3 = self.root / "state_k4_k3"
        st_k3.mkdir()
        k4_sym = spaced_dir / "sentinel_k4_key_tok_sym"
        k4_sym.symlink_to(k4_key)
        k4_dir = spaced_dir / "sentinel_k4_key_tok_dir"
        k4_dir.mkdir()
        k4_in_repo = self.repo_dir / "sentinel_k4_key_tok"
        k4_in_repo.write_text("synth-dummy-key-k4\n", encoding="utf-8")
        k4_in_repo.chmod(0o600)
        k4_in_state = st_k3 / "sentinel_k4_key_tok"
        k4_in_state.write_text("synth-dummy-key-k4\n", encoding="utf-8")
        k4_in_state.chmod(0o600)
        k4_key.chmod(0o640)
        try:
            for k3_label, k3_val in (
                ("group_readable", str(k4_key)),
                ("symlink", str(k4_sym)),
                ("directory", str(k4_dir)),
                ("missing", str(spaced_dir / "sentinel_k4_key_tok_missing")),
                ("relative", "rel/sentinel_k4_key_tok"),
                ("in_repo", str(k4_in_repo)),
                ("in_state", str(k4_in_state)),
            ):
                self._write_configs(cursor_cloud_extra={"key_file": k3_val})
                _, k3_err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(st_k3))
                ex3 = cursor_cloud.execute_cursor_cloud(
                    self._make_record(f"impl-k4-3-{k3_label}", f"impl-k4-3-{k3_label}"),
                    placement="cursor_cloud",
                    ledger=Ledger(str(st_k3)),
                    handover={"node": f"impl-k4-3-{k3_label}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(ex3.status, "rejected")
                _assert_no_leak(f"k3_{k3_label}", st_k3, k3_err, ex3, ex3.reason)
        finally:
            k4_key.chmod(0o600)
            k4_in_state.unlink(missing_ok=True)
            k4_in_repo.unlink(missing_ok=True)

        # 5. Fake successful dispatch + collect receipt with configured four fields.
        st_ok = self.root / "state_k4_ok"
        ok_script = self._write_fake_python_script("fake_k4_ok.py", exit_code=0, echo_env_on_stderr=True)
        self._write_configs(
            dispatch_script=ok_script,
            cursor_cloud_extra={
                "key_file": str(k4_key),
                "repo_policy": str(k4_policy),
                "cloud_lane_file": str(k4_lane),
                "policy_required": self.REPO,
            },
        )
        ledger_ok = Ledger(str(st_ok))
        ex_ok = cursor_cloud.execute_cursor_cloud(
            self._make_record("impl-k4-ok", "impl-k4-ok"),
            placement="cursor_cloud",
            ledger=ledger_ok,
            handover={"node": "impl-k4-ok", "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertEqual(ex_ok.status, "submitted", ex_ok.reason)
        # Push a synthetic commit on workro/impl-k4-ok and collect it to inspect the receipt too.
        work_clone = self.root / "k4_work_clone"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(work_clone))
        self.git(work_clone, "checkout", "-q", "-b", "workro/impl-k4-ok")
        (work_clone / "src").mkdir(exist_ok=True)
        (work_clone / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git(work_clone, "add", "src/app.py")
        self.git(work_clone, "commit", "-q", "-m", "synthetic change\n\nCursor-Task: impl-k4-ok done")
        self.git(work_clone, "push", "-q", "origin", "workro/impl-k4-ok")
        cres = cursor_cloud.collect_cursor_cloud(
            ex_ok,
            ledger=ledger_ok,
            timeout_s=30,
            poll_s=0.01,
            placement="cursor_cloud",
            config_dir=self.config_dir,
            now=1700000010.0,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(cres.outcome, "pushed", cres.reason)
        _assert_no_leak("ok_dispatch_and_collect", st_ok, ex_ok, ex_ok.reason, cres, cres.reason)

    # ------------------------------------------------------------------
    # K5: claude_cloud behaviour is unchanged and never receives cursor vars
    # ------------------------------------------------------------------
    def test_k5_claude_cloud_config_and_env_unchanged(self) -> None:
        claude_script = self.root / "fake_claude_k5.py"
        claude_script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
        claude_script.chmod(0o700)
        self._write_configs(
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.REPO,
            },
            claude_cloud_block={
                "dispatch_script": str(claude_script),
                "base": "main",
                "wait_timeout_s": 60,
                "poll_s": 1,
            },
        )
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, config_key="claude_cloud")
        self.assertIsNone(err)
        self.assertIsNotNone(cfg)
        for field in ("key_file", "repo_policy", "cloud_lane_file", "policy_required"):
            self.assertNotIn(field, cfg)

        parent_env = {
            "WORKRO_CURSOR_API_KEY_FILE": str(self.dummy_key),
            "WORKRO_REPO_POLICY": str(self.dummy_policy),
            "WORKRO_CLOUD_LANE_FILE": str(self.dummy_lane),
            "WORKRO_POLICY_REQUIRED": self.REPO,
        }
        claude_env = cursor_cloud._child_env(parent_env, scrub_anthropic=True, config_dir=self.config_dir, state_dir=self.state)
        for var in _CURSOR_FOUR_ENV_VARS:
            self.assertNotIn(var, claude_env)

    # ------------------------------------------------------------------
    # Review regression tests (Findings 1-6)
    # ------------------------------------------------------------------
    def test_r1_c3_fake_dispatch_receives_only_allowlist_plus_configured_four(self) -> None:
        self._write_configs(
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.dummy_policy_required,
            },
        )
        parent_noise = {
            "WORKRO_CURSOR_API_KEY_FILE": str(self.root / "inherited_key"),
            "WORKRO_REPO_POLICY": str(self.root / "inherited_policy"),
            "WORKRO_CLOUD_LANE_FILE": str(self.root / "inherited_lane"),
            "WORKRO_POLICY_REQUIRED": "inherited/repo",
            "WORKRO_CONSOLE_STATE_DIR": str(self.root / "inherited_console"),
            "UNRELATED_SENTINEL_VAR": "must-never-cross",
            "SYNTHETIC_PARENT_NOISE_VAR": "synth-not-real-env-noise",
        }
        seen_env: Dict[str, str] = {}
        ledger = Ledger(str(self.root / "state_r1_boundary"))
        with patch.dict(os.environ, parent_noise, clear=False):
            expected_base = cursor_cloud._clean_env()
            ex = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-r1-c3", "impl-r1-c3"),
                placement="cursor_cloud",
                ledger=ledger,
                handover={"node": "impl-r1-c3", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
                runner=lambda argv, cwd=None, env=None, timeout=None: (
                    seen_env.update(env or {}),
                    exec_local.CommandResult(0, "agent=bc_r1_c3 branch=workro/impl-r1-c3 url=https://cursor.example/r1\n"),
                )[1],
            )
        self.assertEqual(ex.status, "submitted", ex.reason)
        expected_env = {
            **expected_base,
            "WORKRO_CURSOR_API_KEY_FILE": str(self.dummy_key),
            "WORKRO_REPO_POLICY": str(self.dummy_policy),
            "WORKRO_CLOUD_LANE_FILE": str(self.dummy_lane),
            "WORKRO_POLICY_REQUIRED": self.dummy_policy_required,
        }
        self.assertEqual(seen_env, expected_env)

    def test_r2_k5_claude_collect_without_placement_ignores_broken_cursor_key_file(self) -> None:
        claude_script = self.root / "fake_claude_r2.py"
        claude_script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
        claude_script.chmod(0o700)
        self._write_configs(
            cursor_cloud_extra={"key_file": str(self.dummy_key)},
            claude_cloud_block={
                "dispatch_script": str(claude_script),
                "base": "main",
                "wait_timeout_s": 60,
                "poll_s": 1,
            },
        )
        state_dir = self.root / "state_r2_claude"
        ledger = Ledger(str(state_dir))
        rec = exec_local.DispatchRecord(
            node_id="impl-r2-claude", task_id="impl-r2-claude", attempt_id=1, lane="claude-cloud",
            agent="claude", model="sonnet", effort="high", account_handle="acct-cl1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: synthetic claude task", node_type="implement", family="claude",
            fence=1, branch="workro/impl-r2-claude",
        )
        with patch("workro.cursor_cloud._claude_plane_refusal", return_value=None):
            ex = cursor_cloud.execute_cursor_cloud(
                rec,
                placement="claude_cloud",
                ledger=ledger,
                handover={"node": "impl-r2-claude", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
                runner=lambda argv, cwd=None, env=None, timeout=None: exec_local.CommandResult(
                    0, json.dumps({"dispatch_id": "cl_r2_001", "branch": "workro/impl-r2-claude"}) + "\n"
                ),
            )
        self.assertEqual(ex.status, "submitted", ex.reason)

        # Break cursor_cloud.key_file after Claude submit.
        self._write_configs(
            cursor_cloud_extra={"key_file": str(self.secrets_dir / "missing_dummy_key_r2")},
            claude_cloud_block={
                "dispatch_script": str(claude_script),
                "base": "main",
                "wait_timeout_s": 60,
                "poll_s": 1,
            },
        )

        def _empty_git(argv, cwd=None, env=None, timeout=None):
            return exec_local.CommandResult(0, "", "")

        t_now = [0.0]

        def _mono() -> float:
            return t_now[0]

        def _sleep(dt: float) -> None:
            t_now[0] += max(dt, 0.5)

        # Inferring placement from the Claude submit event must not fail with cursor_key_file_missing.
        cres_inferred = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            timeout_s=0.2,
            poll_s=0.1,
            config_dir=self.config_dir,
            git_runner=_empty_git,
            now=1700000010.0,
            sleep_fn=_sleep,
            monotonic_fn=_mono,
        )
        self.assertEqual(
            (cres_inferred.outcome, cres_inferred.commit, cres_inferred.reason),
            ("timeout", None, "claude_cloud_collect_timeout"),
        )

        # Explicit placement="claude_cloud" also still returns the Claude timeout.
        t_now[0] = 0.0
        cres_explicit = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            timeout_s=0.2,
            poll_s=0.1,
            placement="claude_cloud",
            config_dir=self.config_dir,
            git_runner=_empty_git,
            now=1700000020.0,
            sleep_fn=_sleep,
            monotonic_fn=_mono,
        )
        self.assertEqual(
            (cres_explicit.outcome, cres_explicit.commit, cres_explicit.reason),
            ("timeout", None, "claude_cloud_collect_timeout"),
        )

    def test_r3_any_symlink_ancestor_including_sys_symlink_is_rejected(self) -> None:
        sym_parent = self.root / "sym_ancestor_r3"
        sym_parent.symlink_to(self.secrets_dir)
        state_r3 = self.root / "state_r3"
        state_r3.mkdir()

        for field, target_file in (
            ("key_file", self.dummy_key),
            ("repo_policy", self.dummy_policy),
            ("cloud_lane_file", self.dummy_lane),
        ):
            expected = f"cursor_{field}_symlink"
            candidates = [("local_sym_parent", str(sym_parent / target_file.name))]
            if os.path.islink("/var") and os.path.realpath("/var") == "/private/var" and str(target_file).startswith("/private/var/"):
                var_spelling = "/var" + str(target_file)[len("/private/var"):]
                candidates.append(("var_sys_symlink", var_spelling))
            for variant, bad_path in candidates:
                with self.subTest(field=field, variant=variant):
                    self.call_marker.unlink(missing_ok=True)
                    self._write_configs(cursor_cloud_extra={field: bad_path})
                    cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_r3))
                    self.assertIsNone(cfg)
                    self.assertEqual(err, expected)
                    ex = cursor_cloud.execute_cursor_cloud(
                        self._make_record(f"impl-r3-{field}-{variant}", f"impl-r3-{field}-{variant}"),
                        placement="cursor_cloud",
                        ledger=Ledger(str(state_r3)),
                        handover={"node": f"impl-r3-{field}-{variant}", "data_level": "normal"},
                        config_dir=self.config_dir,
                        now=1700000000.0,
                    )
                    self.assertEqual((ex.status, ex.submitted, ex.reason), ("rejected", False, expected))
                    self.assertFalse(self.call_marker.exists())

    def test_r4_lone_surrogate_in_json_path_returns_invalid_reason(self) -> None:
        state_r4 = self.root / "state_r4"
        state_r4.mkdir()
        self._write_configs()
        cfg_path = self.config_dir / "local-exec.json"
        base_doc = json.loads(cfg_path.read_text(encoding="utf-8"))

        for field, expected in (
            ("key_file", "invalid_cursor_key_file"),
            ("repo_policy", "invalid_cursor_repo_policy"),
            ("cloud_lane_file", "invalid_cursor_cloud_lane_file"),
            ("policy_required", "invalid_cursor_policy_required"),
        ):
            with self.subTest(field=field):
                self.call_marker.unlink(missing_ok=True)
                doc = json.loads(json.dumps(base_doc))
                placeholder = "__SURROGATE_SENTINEL__"
                doc["cursor_cloud"][field] = (f"/{placeholder}" if field != "policy_required" else f"{self.REPO} {placeholder}")
                raw_json = json.dumps(doc).replace(placeholder, "bad\\ud800")
                cfg_path.write_text(raw_json, encoding="utf-8")

                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_r4))
                self.assertIsNone(cfg)
                self.assertEqual(err, expected)

                ex = cursor_cloud.execute_cursor_cloud(
                    self._make_record(f"impl-r4-{field}", f"impl-r4-{field}"),
                    placement="cursor_cloud",
                    ledger=Ledger(str(state_r4)),
                    handover={"node": f"impl-r4-{field}", "data_level": "normal"},
                    config_dir=self.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual((ex.status, ex.submitted, ex.reason), ("rejected", False, expected))
                self.assertFalse(self.call_marker.exists())

    def test_r5_mode_0400_key_file_rejected_before_vendored_dispatch(self) -> None:
        key_0400 = self.secrets_dir / "sentinel_cursor_key_0400"
        key_0400.write_text("synth-dummy-key-0400\n", encoding="utf-8")
        key_0400.chmod(0o400)
        self.addCleanup(lambda: key_0400.exists() and key_0400.chmod(0o600))
        state_r5 = self.root / "state_r5"
        state_r5.mkdir()

        self._write_configs(
            dispatch_script=_VENDOR_CURSOR_DISPATCH,
            cursor_cloud_extra={
                "key_file": str(key_0400),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.REPO,
            },
        )
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=str(state_r5))
        self.assertIsNone(cfg)
        self.assertEqual(err, "cursor_key_file_permissions")

        ledger = Ledger(str(state_r5))
        before = ledger.read_events()
        ex = cursor_cloud.execute_cursor_cloud(
            self._make_record("impl-r5-0400", "impl-r5-0400"),
            placement="cursor_cloud",
            ledger=ledger,
            handover={"node": "impl-r5-0400", "data_level": "normal"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertEqual((ex.status, ex.submitted, ex.slot_kept, ex.reason), ("rejected", False, False, "cursor_key_file_permissions"))
        self.assertEqual(ledger.read_events(), before)

    def test_r6_policy_required_accepts_multiple_ascii_spaces_like_egress_gate(self) -> None:
        multi_space_req = f"{self.REPO}  other/repo"
        dual_policy = self.secrets_dir / "sentinel_dual_policy.json"
        dual_policy.write_text(
            json.dumps({self.REPO: {"local_only": False}, "other/repo": {"local_only": True}}) + "\n",
            encoding="utf-8",
        )
        self._write_configs(
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(dual_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": multi_space_req,
            },
        )
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
        self.assertIsNone(err)
        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["policy_required"], multi_space_req)

        # Confirm the vendored _egress_policy_sane accepts the exact same list.
        egress_sh = _REPO_ROOT / "vendor" / "legacy" / "scripts" / "lib" / "egress-gate.sh"
        proc = subprocess.run(
            ["/bin/bash", "-c", '. "$1" && _egress_policy_sane "$2" "$3"', "_", str(egress_sh), str(dual_policy), multi_space_req],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    # ------------------------------------------------------------------
    # Round-3 regression tests (F1-F4, red on 8125a64a before fixes)
    # ------------------------------------------------------------------
    def test_f1_egress_jq_child_does_not_see_cursor_key_file(self) -> None:
        self._write_configs(
            dispatch_script=_VENDOR_CURSOR_DISPATCH,
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.dummy_policy_required,
            },
        )
        shim_bin = self.root / "f1_jq_shim_bin"
        shim_bin.mkdir(parents=True, exist_ok=True)
        jq_record = self.root / "f1_jq_seen.json"
        jq_shim = shim_bin / "jq"
        jq_shim.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"rec = {str(jq_record)!r}\n"
            f"dummy_path = {str(self.dummy_key)!r}\n"
            "val = os.environ.get('WORKRO_CURSOR_API_KEY_FILE')\n"
            "with open(rec, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'present': 'WORKRO_CURSOR_API_KEY_FILE' in os.environ, 'equals_dummy': val == dummy_path}, f)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        jq_shim.chmod(0o700)

        ledger = Ledger(str(self.root / "state_f1_jq"))
        new_path = f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        with patch.dict(os.environ, {"PATH": new_path}, clear=False):
            ex = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-f1-jq", "impl-f1-jq"),
                placement="cursor_cloud",
                ledger=ledger,
                handover={"node": "impl-f1-jq", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        self.assertTrue(jq_record.is_file(), "jq shim must be invoked by egress-gate.sh")
        seen = json.loads(jq_record.read_text(encoding="utf-8"))
        self.assertFalse(seen["present"], f"jq child saw WORKRO_CURSOR_API_KEY_FILE: {seen}")
        self.assertFalse(seen["equals_dummy"], f"jq child saw dummy key path: {seen}")
        self.assertEqual(ex.exit_code, 66, ex)
        self.assertTrue(ex.reason and ex.reason.startswith("cursor_cloud_egress_gate"), ex.reason)

    def test_f1_post_line53_child_does_not_see_cursor_key_file(self) -> None:
        self._write_configs(
            dispatch_script=_VENDOR_CURSOR_DISPATCH,
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
                "policy_required": self.dummy_policy_required,
            },
        )
        shim_bin = self.root / "f1_grep_shim_bin"
        shim_bin.mkdir(parents=True, exist_ok=True)
        grep_record = self.root / "f1_grep_seen.json"
        grep_shim = shim_bin / "grep"
        grep_shim.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"rec = {str(grep_record)!r}\n"
            f"dummy_path = {str(self.dummy_key)!r}\n"
            "val = os.environ.get('WORKRO_CURSOR_API_KEY_FILE')\n"
            "with open(rec, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'present': 'WORKRO_CURSOR_API_KEY_FILE' in os.environ, 'equals_dummy': val == dummy_path}, f)\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        grep_shim.chmod(0o700)

        ledger = Ledger(str(self.root / "state_f1_grep"))
        new_path = f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        with patch.dict(os.environ, {"PATH": new_path}, clear=False):
            ex = cursor_cloud.execute_cursor_cloud(
                self._make_record("impl-f1-grep", "impl-f1-grep"),
                placement="cursor_cloud",
                ledger=ledger,
                handover={"node": "impl-f1-grep", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
            )
        self.assertTrue(grep_record.is_file(), "grep child after line 53 / pyrun check must be invoked")
        seen = json.loads(grep_record.read_text(encoding="utf-8"))
        self.assertFalse(seen["present"], f"post-line-53 child saw WORKRO_CURSOR_API_KEY_FILE: {seen}")
        self.assertFalse(seen["equals_dummy"], f"post-line-53 child saw dummy key path: {seen}")
        self.assertEqual(ex.exit_code, 2, ex)
        self.assertNotEqual(ex.status, "submitted")

    def test_f2_policy_required_accepts_absolute_path_key_with_trailing_slash(self) -> None:
        abs_key = "/fixture/repo/"
        abs_policy = self.secrets_dir / "sentinel_abs_trailing_policy.json"
        abs_policy.write_text(
            json.dumps({self.REPO: {"local_only": False}, abs_key: {"local_only": True}}) + "\n",
            encoding="utf-8",
        )
        egress_sh = _REPO_ROOT / "vendor" / "legacy" / "scripts" / "lib" / "egress-gate.sh"
        proc = subprocess.run(
            [
                "/bin/bash",
                "-c",
                '. "$1" && egress_gate "$2" "$3" "$4" "$5"',
                "_",
                str(egress_sh),
                self.REPO,
                str(abs_policy),
                str(self.dummy_lane),
                abs_key,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        for req_val in (abs_key, f"{self.REPO} {abs_key}"):
            with self.subTest(policy_required=req_val):
                self._write_configs(
                    cursor_cloud_extra={
                        "key_file": str(self.dummy_key),
                        "repo_policy": str(abs_policy),
                        "cloud_lane_file": str(self.dummy_lane),
                        "policy_required": req_val,
                    },
                )
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
                self.assertIsNone(err)
                self.assertIsNotNone(cfg)
                self.assertEqual(cfg["policy_required"], req_val)

    def test_f3_state_dir_root_refuses_key_file_under_resolved_state_dir(self) -> None:
        self._write_configs(
            cursor_cloud_extra={
                "key_file": str(self.dummy_key),
                "repo_policy": str(self.dummy_policy),
                "cloud_lane_file": str(self.dummy_lane),
            },
        )
        # state_dir="/" resolves to "/", which contains every absolute file path.
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir="/")
        self.assertIsNone(cfg)
        self.assertEqual(err, "cursor_key_file_in_state_dir")

        # Also check via WORKRO_STATE_DIR="/" with no explicit state_dir argument.
        with patch.dict(os.environ, {"WORKRO_STATE_DIR": "/"}, clear=False):
            cfg_env, err_env = cursor_cloud.load_cursor_cloud_config(self.config_dir)
        self.assertIsNone(cfg_env)
        self.assertEqual(err_env, "cursor_key_file_in_state_dir")

        # Also verify repo_policy and cloud_lane_file are refused when state_dir="/".
        for field, path_val in (("repo_policy", str(self.dummy_policy)), ("cloud_lane_file", str(self.dummy_lane))):
            with self.subTest(field=field):
                self._write_configs(cursor_cloud_extra={field: path_val})
                c, e = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir="/")
                self.assertIsNone(c)
                self.assertEqual(e, f"cursor_{field}_in_state_dir")

    def test_f4_k5_claude_collect_without_placement_preserves_base_timing(self) -> None:
        claude_script = self.root / "fake_claude_f4.py"
        claude_script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
        claude_script.chmod(0o700)
        self._write_configs(
            claude_cloud_block={
                "dispatch_script": str(claude_script),
                "base": "main",
                "wait_timeout_s": 4,
                "poll_s": 1,
                "deadline_s": 60,
            },
        )
        # Set cursor_cloud wait_timeout_s=2, poll_s=0.1 and claude_cloud wait_timeout_s=4, poll_s=1, deadline_s=60.
        cfg_path = self.config_dir / "local-exec.json"
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
        doc["cursor_cloud"]["wait_timeout_s"] = 2
        doc["cursor_cloud"]["poll_s"] = 0.1
        cfg_path.write_text(json.dumps(doc), encoding="utf-8")

        ledger = Ledger(str(self.root / "state_f4_timing"))
        rec = exec_local.DispatchRecord(
            node_id="impl-f4-timing", task_id="impl-f4-timing", attempt_id=1, lane="claude-cloud",
            agent="claude", model="sonnet", effort="high", account_handle="acct-cl1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: synthetic claude timing test", node_type="implement", family="claude",
            fence=1, branch="workro/impl-f4-timing",
        )
        with patch("workro.cursor_cloud._claude_plane_refusal", return_value=None):
            ex = cursor_cloud.execute_cursor_cloud(
                rec,
                placement="claude_cloud",
                ledger=ledger,
                handover={"node": "impl-f4-timing", "data_level": "normal"},
                config_dir=self.config_dir,
                now=1700000000.0,
                runner=lambda argv, cwd=None, env=None, timeout=None: exec_local.CommandResult(
                    0, json.dumps({"dispatch_id": "cl_f4_001", "branch": "workro/impl-f4-timing"}) + "\n"
                ),
            )
        self.assertEqual(ex.status, "submitted", ex.reason)

        clock = [0.0]

        def _mono() -> float:
            return clock[0]

        def _sleep(dt: float) -> None:
            clock[0] += dt

        def _empty_git(argv, cwd=None, env=None, timeout=None):
            return exec_local.CommandResult(0, "", "")

        # Collect without placement or timing overrides must keep base timing (2 s, not 4 s).
        cres = cursor_cloud.collect_cursor_cloud(
            ex,
            ledger=ledger,
            config_dir=self.config_dir,
            git_runner=_empty_git,
            now=1700000010.0,
            sleep_fn=_sleep,
            monotonic_fn=_mono,
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("timeout", None, "claude_cloud_collect_timeout"))
        self.assertAlmostEqual(clock[0], 2.0, places=6)


if __name__ == "__main__":
    unittest.main()
