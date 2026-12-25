"""claude_cloud shares the cursor_cloud adapter: JSON spec, scrubbed child env, ls-remote collect."""

from __future__ import annotations

from functools import partial
import json
import os
from pathlib import Path
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch
import uuid

from tests.cli_harness import CliFlowMixin
from workro import accept, cursor_cloud, exec_local, lane_contract
from workro.ledger import Ledger
from workro.policy import policy_digest

_SHA_A = "1111111111111111111111111111111111111111"
_SHA_B = "2222222222222222222222222222222222222222"
_A_KEY = "ANTHROPIC_" + "API_KEY"
_A_TOK = "ANTHROPIC_" + "AUTH_TOKEN"
_A_EXTRA = "ANTHROPIC_" + "BASE_URL"
_ANTHROPIC = (_A_KEY, _A_TOK, _A_EXTRA)
_MODEL = "claude-fable-5-2"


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
            cur = {"argv": []}
            calls.append(cur)
        elif cur is not None and line.startswith("ARG="):
            cur["argv"].append(line[4:])
    return calls


# Short collection and script budgets are test clocks. Real git gets its own wall clock.
_GIT_WALL_FLOOR_S = 15.0
_SHORT_LS_REMOTE_BUDGET_S = 1.0
_LS_REMOTE_START_DELAY_S = 2.0
_LS_REMOTE_DELAY_SCRIPT = (
    "import os, sys, time\n"
    "time.sleep(float(sys.argv[1]))\n"
    "os.execvp(sys.argv[2], sys.argv[2:])\n"
)


def _ls_remote_command(argv: Sequence[str]) -> bool:
    return "ls-remote" in argv


def _argv_with_ls_remote_start_delay(argv: Sequence[str], delay_s: float) -> List[str]:
    """Sleep inside the child so the delay shares subprocess.run's timeout."""
    return [
        sys.executable, "-I", "-B", "-c", _LS_REMOTE_DELAY_SCRIPT, str(delay_s),
        *[str(arg) for arg in argv],
    ]


def _real_git_with_wall_floor(argv, cwd=None, env=None, timeout=None):
    """Real local git. ls-remote budgets <= 1s sleep 2s first; the wall clock is max(given, floor)."""
    given = None if timeout is None else float(timeout)
    command = [str(arg) for arg in argv]
    if _ls_remote_command(command) and given is not None and given <= _SHORT_LS_REMOTE_BUDGET_S:
        command = _argv_with_ls_remote_start_delay(command, _LS_REMOTE_START_DELAY_S)
    wall = None if given is None else max(given, _GIT_WALL_FLOOR_S)
    return accept.default_runner(command, cwd=cwd, env=env, timeout=wall)


class ClaudeCloudAdapterTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(str(self.root)))
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self.state = os.path.realpath(self.state)
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.fake_home)
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        self.bare_remote = self.root / "bare_remote.git"
        self.git(self.root, "init", "--bare", "-q", str(self.bare_remote))
        self.git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        self.fake_log = self.root / "claude_calls.log"
        self.fake_env_log = self.root / "claude_env.log"
        self.fake_script = self._write_fake_script()
        self._configure()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        super().tearDown()

    def _write_fake_script(self) -> Path:
        script = self.root / "fake_claude_dispatch.py"
        script.write_text(
            "#!/usr/bin/python3\n"
            "import json, os, sys\n"
            f"log, env_log = {str(self.fake_log)!r}, {str(self.fake_env_log)!r}\n"
            "argv = sys.argv[1:]\n"
            "with open(log, 'a', encoding='utf-8') as fh:\n"
            "    fh.write('CALL\\n')\n"
            "    for arg in argv:\n"
            "        fh.write('ARG=%s\\n' % arg)\n"
            "spec = argv[argv.index('--spec-file') + 1]\n"
            "doc = json.load(open(spec, encoding='utf-8'))\n"
            "with open(env_log, 'w', encoding='utf-8') as fh:\n"
            "    for key in sorted(os.environ):\n"
            "        fh.write(key + '=\\n')\n"
            "print(json.dumps({'ok': True, 'lane': 'claude-cloud', 'dispatch_id': 'sess_synth_01', 'branch': doc['branch_out'], 'url': None}, separators=(',', ':')))\n",
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def _configure(self, *, model: str = _MODEL, extra_disabled: Optional[List[Any]] = None) -> None:
        routing: Dict[str, Any] = {
            "ratings": [
                {
                    "id": "impl-claude", "source": "owner line", "task_type": "implement",
                    "agent": "claude", "family": "anthropic", "group": "anthropic",
                    "model": model, "effort": "xhigh", "priority": 0,
                },
            ],
            "groups": {"anthropic": ["anthropic"]},
            "group_members": {"anthropic": ["acct-d1"]},
        }
        if extra_disabled is not None:
            routing["disabled_models"] = extra_disabled
        lanes = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "claude-cloud", "agent": "claude", "account_lane": "claude",
                    "placement": "claude_cloud", "priority": 0, "key": "direct", "status": "live",
                    "entry": "claude --cloud",
                    "submit_point": "claude_cloud_dispatch_invoked",
                    "reject_codes": [8, 64, 65, 66],
                    "probe": "fixture probe", "source": "plan §7",
                },
            ],
        }
        local_exec = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "claude_cloud": {
                "dispatch_script": str(self.fake_script),
                "base": "main",
                "wait_timeout_s": 60,
                "poll_s": 5,
            },
        }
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

    def _record(self, **overrides: Any) -> exec_local.DispatchRecord:
        base = dict(
            node_id="impl-1", task_id="impl-1", attempt_id=1, lane="claude-cloud",
            agent="claude", model=_MODEL, effort="high", account_handle="acct-d1",
            target_repo_key=self.REPO, base_sha=self.base_sha, owned_files=("src/app.py",),
            spec_text="Goal: implement feature", node_type="implement", family="anthropic",
            fence=1, branch="workro/impl-1",
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def test_writer_name_over_the_limit_is_a_lane_refusal(self) -> None:
        name, calls = "a" * (cursor_cloud.MAX_TASK_LEN + 1), []
        self.assertEqual(len(name), 49)
        ledger = Ledger(self.state)
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id=name, task_id=name, branch=f"workro/{name}"),
            placement="claude_cloud", ledger=ledger, config_dir=self.config_dir, now=1700000000.0,
            runner=lambda argv, **kwargs: calls.append(argv), git_runner=lambda argv, **kwargs: calls.append(argv),
        )
        self.assertEqual((res.status, res.submitted, res.retryable, res.slot_kept, res.reason),
                         ("before_submit_point", False, False, False, "cursor_task_id_too_long"))
        self.assertEqual((calls, ledger.read_events()), ([], []))

    def _clock(self, start: float = 100.0):
        state = {"now": start}

        def monotonic() -> float:
            return state["now"]

        def sleep(dt: float) -> None:
            state["now"] += dt

        return monotonic, sleep

    def _collect_clock(self, start: float):
        """Inject the poll clock through the CLI without patching subprocess sleeps."""
        mono, slp = self._clock(start)
        return patch.object(
            cursor_cloud, "collect_cursor_cloud",
            partial(cursor_cloud.collect_cursor_cloud, monotonic_fn=mono, sleep_fn=slp),
        )

    def _fake_git(self, ls_remote_fn, *, commit_sha: str, recorded: List[Tuple[List[str], Optional[str]]], commit_msg: Optional[str] = None):
        def _runner(cmd, cwd=None, env=None, timeout=None):
            recorded.append((list(cmd), cwd))
            if "ls-remote" in cmd:
                return ls_remote_fn(cmd)
            if "init" in cmd or "fetch" in cmd:
                return exec_local.CommandResult(0, "", "")
            if "rev-parse" in cmd:
                return exec_local.CommandResult(0, f"{commit_sha}\n", "")
            if "cat-file" in cmd and commit_msg is not None:
                raw = f"tree {'0' * 40}\nauthor Workro <workro> 1700000000 +0000\ncommitter Workro <workro> 1700000000 +0000\n\n{commit_msg}\n"
                return exec_local.CommandResult(0, raw, "")
            if "merge-base" in cmd:
                return exec_local.CommandResult(0, "", "")
            if "diff" in cmd:
                row = f":100644 100644 {'a' * 40} {'b' * 40} M\x00src/app.py\x00"
                return exec_local.CommandResult(0, row, "")
            return exec_local.CommandResult(1, "", "unexpected git")

        return _runner

    def test_child_env_drops_anthropic_even_when_allowlisted(self) -> None:
        widened = cursor_cloud._ENV_ALLOW | set(_ANTHROPIC)
        parent = {name: "dummy" for name in _ANTHROPIC}
        parent.update({"PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(self.fake_home), "LANG": "C.UTF-8"})
        with patch.object(cursor_cloud, "_ENV_ALLOW", widened):
            child = cursor_cloud._child_env(parent, scrub_anthropic=True)
        self.assertTrue(set(child).issubset(widened))
        for name in _ANTHROPIC:
            self.assertNotIn(name, child)
        self.assertEqual(child.get("LANG"), "C.UTF-8")
        self.assertIn("PATH", child)

        captured: Dict[str, str] = {}

        def runner(argv, cwd=None, env=None, timeout=None):
            captured.update(env or {})
            spec = json.loads(Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8"))
            self.assertEqual(argv[1:], ["--spec-file", argv[2], "--lane", "claude-cloud"])
            self.assertEqual(spec["branch_out"], "workro/env-1")
            self.assertEqual(spec["model"], _MODEL)
            self.assertNotIn("url", spec)
            body = json.dumps({"dispatch_id": "sess_synth_01", "branch": spec["branch_out"], "url": None})
            return exec_local.CommandResult(0, body + "\n")

        with patch.object(cursor_cloud, "_ENV_ALLOW", widened), patch.dict(os.environ, {**{name: "dummy" for name in _ANTHROPIC}, "LANG": "C.UTF-8"}, clear=False):
            result = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="env-1", task_id="env-1"), placement="claude_cloud",
                ledger=Ledger(str(self.root / "state_env")), config_dir=self.config_dir, now=1700000000.0,
                runner=runner,
            )
        self.assertEqual((result.status, result.dispatch_id, result.submit_point), ("submitted", "sess_synth_01", "claude_cloud_dispatch_invoked"))
        for name in _ANTHROPIC:
            self.assertNotIn(name, captured)
        self.assertIn("PATH", captured)
        self.assertEqual(captured.get("LANG"), "C.UTF-8")
        self.assertNotIn("dummy", " ".join(captured.values()))

    def test_claude_model_ids_accept_catalog_and_reject_unknown(self) -> None:
        for model in (_MODEL, "claude-opus-5-5", "sonnet", "opus[1m]"):
            with self.subTest(model=model):
                self.assertTrue(cursor_cloud._valid_claude_model(model, self.config_dir))
        for model in ("auto", "default", "inherit", "fast", "composer-2.5", "claude-sonnet-4-6", "Claude-Fable-5-2", "claude-fable-fast-1", "sonnet fast"):
            with self.subTest(model=model):
                self.assertFalse(cursor_cloud._valid_claude_model(model, self.config_dir))
        banned = self.root / "banned_routing"
        banned.mkdir()
        (banned / "routing.json").write_text(
            json.dumps({"disabled_models": [{"model": "claude-opus-5-5", "source": "owner line"}]}),
            encoding="utf-8",
        )
        self.assertFalse(cursor_cloud._valid_claude_model("claude-opus-5-5", banned))
        self.assertTrue(cursor_cloud._valid_claude_model(_MODEL, banned))
        broken = self.root / "broken_routing"
        broken.mkdir()
        (broken / "routing.json").write_text(json.dumps({"disabled_models": "nope"}), encoding="utf-8")
        self.assertFalse(cursor_cloud._valid_claude_model(_MODEL, broken))
        ledger = Ledger(str(self.root / "state_model"))
        for agent, model, reason in (
            ("cursor", _MODEL, "invalid_claude_agent"),
            ("claude", "auto", "invalid_claude_model"),
            ("claude", "claude-sonnet-4-6", "invalid_claude_model"),
            ("claude", "fast", "invalid_claude_model"),
        ):
            with self.subTest(agent=agent, model=model):
                res = cursor_cloud.execute_cursor_cloud(
                    self._record(node_id="bad-1", task_id="bad-1", agent=agent, model=model),
                    placement="claude_cloud", ledger=ledger, config_dir=self.config_dir,
                )
                self.assertEqual((res.status, res.reason), ("rejected", reason))

    def test_cli_dispatch_collects_pushed_branch_not_stdout(self) -> None:
        self.intake_plan_claim()
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            code, rows, _ = self.invoke("route", "impl-1")
        self.assertEqual(code, 0, rows)
        self.assertEqual(rows[0]["decision"]["placement"], "claude_cloud")
        with patch.dict(os.environ, {name: "dummy" for name in _ANTHROPIC}, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 0, drows)
        self.assertEqual((drows[0]["status"], drows[0]["dispatch_id"], drows[0]["branch"]), ("submitted", "sess_synth_01", "workro/impl-1"))
        self.assertEqual(drows[0]["submit_point"], "claude_cloud_dispatch_invoked")
        argv = _parse_call_log(self.fake_log)[0]["argv"]
        spec_path = Path(argv[argv.index("--spec-file") + 1])
        self.assertEqual(argv, ["--spec-file", str(spec_path), "--lane", "claude-cloud"])
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertEqual(spec["branch_out"], "workro/impl-1")
        self.assertEqual(spec["agent"], "claude")
        self.assertEqual(spec["model"], _MODEL)
        self.assertEqual(spec["acceptance"], ["checks pass"])
        self.assertIn(
            "Acceptance commands (run each from the repository root before pushing; all must pass, with the one exception below the list):\n- checks pass",
            spec["goal"],
        )
        self.assertLess(spec["goal"].index("- checks pass"), spec["goal"].index(cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY))
        self.assertEqual(stat.S_IMODE(spec_path.stat().st_mode), 0o600)
        env_text = self.fake_env_log.read_text(encoding="utf-8")
        for name in _ANTHROPIC:
            self.assertNotIn(name + "=", env_text)
        self.assertIn("PATH=", env_text)
        git_calls: List[Tuple[List[str], Optional[str]]] = []
        fake_git = self._fake_git(
            lambda cmd: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n", ""),
            commit_sha=_SHA_A, recorded=git_calls,
            commit_msg=f"feat: impl\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {spec['attempt_uuid']}",
        )
        with self._collect_clock(1000.0):
            ccode, crows, _ = self.invoke("collect", "impl-1", runner=fake_git)
        self.assertEqual(ccode, 0, crows)
        self.assertEqual((crows[0]["outcome"], crows[0]["commit"], crows[0]["reason"]), ("pushed", _SHA_A, "pushed"))
        ls_cmds = [cmd for cmd, _cwd in git_calls if "ls-remote" in cmd]
        self.assertGreaterEqual(len(ls_cmds), 2)
        self.assertIn("refs/heads/workro/impl-1", ls_cmds[0])
        self.assertNotIn(_SHA_A, self.fake_log.read_text(encoding="utf-8"))

    def _capture_spec_dispatch(self, name: str, *, handover=None, node=None):
        captured: List[Dict[str, Any]] = []

        def runner(argv, cwd=None, env=None, timeout=None):
            spec = json.loads(Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8"))
            captured.append(spec)
            body = json.dumps({"dispatch_id": "sess_synth_01", "branch": spec["branch_out"], "url": None})
            return exec_local.CommandResult(0, body + "\n")

        result = cursor_cloud.execute_cursor_cloud(
            self._record(node_id=name, task_id=name), placement="claude_cloud", handover=handover, node=node,
            ledger=Ledger(str(self.root / f"state_{name}")), config_dir=self.config_dir, now=1700000000.0, runner=runner,
        )
        return result, captured

    def test_writer_spec_carries_handover_acceptance_commands(self) -> None:
        handover = {"data_level": "normal", "acceptance": ["  python -m pytest -q tests/test_app.py  ", "", "python -m compileall -q src"]}
        result, captured = self._capture_spec_dispatch("acc-1", handover=handover)
        self.assertEqual(result.status, "submitted")
        spec = captured[0]
        self.assertEqual(spec["acceptance"], ["python -m pytest -q tests/test_app.py", "python -m compileall -q src"])
        self.assertTrue(spec["goal"].startswith(f"{cursor_cloud.DEFAULT_SAMPLE_LINE}\n\nGoal: implement feature\n\nAcceptance commands"))
        self.assertIn("\n- python -m pytest -q tests/test_app.py\n- python -m compileall -q src\n\n", spec["goal"])
        self.assertTrue(spec["goal"].endswith(f"{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {spec['attempt_uuid']}"))

    def test_writer_spec_prefers_node_verify_commands(self) -> None:
        handover = {"data_level": "normal", "acceptance": ["handover check"], "verify_commands": ["handover verify"]}
        _, captured = self._capture_spec_dispatch("acc-2", handover=handover, node={"verify_commands": ["node verify"]})
        self.assertEqual(captured[0]["acceptance"], ["node verify"])
        _, captured = self._capture_spec_dispatch("acc-3", handover=handover)
        self.assertEqual(captured[0]["acceptance"], ["handover verify"])

    def test_writer_spec_names_the_way_out_for_a_base_failure(self) -> None:
        cmds = ["python -m pytest -q tests/test_app.py", "python scripts/leak_scan.py"]
        handover = {"data_level": "normal", "acceptance": cmds}
        result, captured = self._capture_spec_dispatch("base-fail-1", handover=handover)
        self.assertEqual(result.status, "submitted")
        goal = captured[0]["goal"]
        heading = (
            "Acceptance commands (run each from the repository root before pushing; "
            "all must pass, with the one exception below the list):"
        )
        self.assertIn(heading, goal)
        base_i = goal.index(heading)
        cmd0_i = goal.index(f"- {cmds[0]}", base_i)
        cmd1_i = goal.index(f"- {cmds[1]}", cmd0_i)
        base_para_i = goal.index(cursor_cloud.CLAUDE_BASE_FAILURE_PARAGRAPH, cmd1_i)
        ask_i = goal.index(cursor_cloud.CLAUDE_ASK_PARAGRAPH, base_para_i)
        trailer = f"{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {captured[0]['attempt_uuid']}"
        trailer_i = goal.index(trailer, ask_i)
        self.assertTrue(base_i < cmd0_i < cmd1_i < base_para_i < ask_i < trailer_i)
        for phrase in (
            "run the same command on the base commit",
            "the task does not ask you to make it pass",
            "push the finished work",
            "in a paragraph above the trailer",
        ):
            self.assertIn(phrase, cursor_cloud.CLAUDE_BASE_FAILURE_PARAGRAPH)
        _, captured_none = self._capture_spec_dispatch("base-fail-2", handover=None)
        self.assertNotIn(cursor_cloud.CLAUDE_BASE_FAILURE_PARAGRAPH, captured_none[0]["goal"])
        attempt_uuid = str(uuid.uuid4())
        commit_msg = (
            "feat: deliver despite base-red check\n\n"
            "Acceptance command `python scripts/leak_scan.py` failed on the base commit the same way.\n\n"
            f"{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}"
        )
        self.assertTrue(cursor_cloud._trailer_matches_attempt(commit_msg, attempt_uuid))

    def test_writer_spec_without_acceptance_is_unchanged(self) -> None:
        for name, handover in (("acc-4", None), ("acc-5", {"data_level": "normal", "acceptance": ["  ", ""]})):
            with self.subTest(name=name):
                result, captured = self._capture_spec_dispatch(name, handover=handover)
                self.assertEqual(result.status, "submitted")
                self.assertNotIn("acceptance", captured[0])
                self.assertNotIn("Acceptance commands", captured[0]["goal"])

    def test_writer_spec_refuses_unsafe_acceptance_before_submit(self) -> None:
        for name, cmds in (("acc-6", "pytest -q"), ("acc-7", ["pytest -q", 7]), ("acc-8", ["pytest\nrm -rf ."]),
                           ("acc-9", ["curl -H 'Authorization: Bearer ghp_" + "A" * 36 + "' example.invalid"])):
            with self.subTest(name=name):
                result, captured = self._capture_spec_dispatch(name, handover={"data_level": "normal", "acceptance": cmds})
                self.assertEqual((result.status, result.reason, result.submitted), ("rejected", "invalid_verify_commands", False))
                self.assertEqual(captured, [])
                self.assertEqual(Ledger(str(self.root / f"state_{name}")).read_events(), [])

    def test_collect_timeout_uses_same_poll_and_claude_reason(self) -> None:
        def runner(argv, cwd=None, env=None, timeout=None):
            spec = json.loads(Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8"))
            body = json.dumps({"dispatch_id": "sess_synth_01", "branch": spec["branch_out"], "url": None})
            return exec_local.CommandResult(0, body + "\n")

        ledger = Ledger(str(self.root / "state_timeout"))
        result = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="to-1", task_id="to-1"), placement="claude_cloud",
            ledger=ledger, config_dir=self.config_dir, now=1700000000.0, runner=runner,
        )
        self.assertEqual(result.status, "submitted")
        seen: List[str] = []

        def git_runner(cmd, cwd=None, env=None, timeout=None):
            seen.append(cmd[cmd.index("ls-remote")] if "ls-remote" in cmd else cmd[-1])
            return exec_local.CommandResult(0, "", "")

        mono, slp = self._clock(50.0)
        cres = cursor_cloud.collect_cursor_cloud(
            result, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=0.2, poll_s=5, git_runner=git_runner, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("timeout", None, "claude_cloud_collect_timeout"))
        self.assertIn("ls-remote", seen)

    def _write_session(self, state_dir: str, dispatch_id: str, status: str) -> Path:
        folder = Path(state_dir) / "claude_sessions"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{dispatch_id}.json"
        path.write_text(
            json.dumps({"status": status, "dispatch_id": dispatch_id}),
            encoding="utf-8",
        )
        return path

    def _session_git(self, *, branch: str, trailer: str, current: Dict[str, str], clock: Optional[Dict[str, float]] = None, step: float = 0.0, descends: bool = True, diff_rows=None):
        def runner(cmd, cwd=None, env=None, timeout=None):
            if clock is not None and step:
                clock["now"] += step
            argv = [str(part) for part in cmd]
            if "ls-remote" in argv:
                ref = argv[-1]
                if ref == f"refs/heads/{branch}":
                    return exec_local.CommandResult(0, f"{current['sha']}\t{ref}\n", "")
                return exec_local.CommandResult(0, "", "")
            if "init" in argv or "fetch" in argv:
                return exec_local.CommandResult(0, "", "")
            if "rev-parse" in argv:
                return exec_local.CommandResult(0, f"{current['sha']}\n", "")
            if "cat-file" in argv:
                msg = f"feat: push\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {trailer}"
                raw = (
                    f"tree {'0' * 40}\n"
                    "author Workro <workro> 1700000000 +0000\n"
                    "committer Workro <workro> 1700000000 +0000\n"
                    f"\n{msg}\n"
                )
                return exec_local.CommandResult(0, raw, "")
            if "merge-base" in argv:
                return exec_local.CommandResult(0 if descends else 1, "", "")
            if "diff" in argv:
                rows = diff_rows if diff_rows is not None else (("100644", "100644", "M", "src/app.py"),)
                raw = "".join(f":{om} {nm} {'a' * 40} {'b' * 40} {status}\x00{path}\x00" for om, nm, status, path in rows)
                return exec_local.CommandResult(0, raw, "")
            return exec_local.CommandResult(1, "", "unexpected git")

        return runner

    def test_run_base_sha_outranks_configured_base_branch(self) -> None:
        # The configured base is "main"; main moves past the run's --base-sha before dispatch.
        (self.repo_dir / "src" / "app.py").write_text("print('main moved')\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "src/app.py")
        self.git(self.repo_dir, "commit", "-qm", "advance main")
        moved = self.git(self.repo_dir, "rev-parse", "HEAD").strip()
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        self.assertNotEqual(moved, self.base_sha)
        captured: List[Dict[str, Any]] = []
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="base-1", task_id="base-1"), placement="claude_cloud",
            ledger=Ledger(str(self.root / "state_base_prec")), config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id="sess_base_01"),
        )
        self.assertEqual(res.status, "submitted", res.reason)
        self.assertEqual(captured[0]["base"], self.base_sha)
        # An explicit node base still wins over both.
        captured.clear()
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="base-2", task_id="base-2"), placement="claude_cloud", node={"base": moved},
            ledger=Ledger(str(self.root / "state_base_node")), config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id="sess_base_02"),
        )
        self.assertEqual(res.status, "submitted", res.reason)
        self.assertEqual(captured[0]["base"], moved)

    def _collect_off_base(self, name: str, session: Optional[str], *, descends: bool = False, diff_rows=None):
        captured: List[Dict[str, Any]] = []
        ledger = Ledger(str(self.root / f"state_{name}"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id=name, task_id=name), placement="claude_cloud", ledger=ledger,
            config_dir=self.config_dir, now=1700000000.0,
            runner=self._spec_capturing_runner(captured, dispatch_id=f"sess_{name.replace('-', '_')}"),
        )
        self.assertEqual(res.status, "submitted", res.reason)
        if session is not None:
            self._write_session(ledger.state_dir, res.dispatch_id, session)
        mono, slp = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=30.0, poll_s=1.0,
            git_runner=self._session_git(
                branch=captured[0]["branch_out"], trailer=captured[0]["attempt_uuid"], current={"sha": _SHA_A},
                descends=descends, diff_rows=diff_rows,
            ),
            now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
        )
        events = [ev for ev in ledger.read_events() if ev.get("node") == name]
        si = max(i for i, ev in enumerate(events) if ev.get("type") == "submit")
        return cres, events[si], events[si + 1:]

    def test_off_base_push_from_terminal_session_settles_for_retry(self) -> None:
        from workro import scheduler

        for status in ("ended", "finished", "stopped"):
            with self.subTest(session=status):
                cres, sub, after = self._collect_off_base(f"ob-{status}", status)
                self.assertEqual((cres.outcome, cres.reason, cres.commit), ("failed", "cursor_head_not_descendant", None))
                self.assertEqual([ev["type"] for ev in after], ["receipt", "worker_release", "release"])
                rec, wrel, rel = after
                self.assertEqual((rec["state"], rec["status"], rec["exit_code"]), ("failed", "failed", 1))
                self.assertEqual((wrel["status"], rel["status"]), ("released", "attempt_failed"))
                for ev in after:
                    self.assertEqual((ev["attempt"], ev["fence"], ev["sample_ref"]), (sub["attempt"], sub["fence"], sub["sample_ref"]))
                self.assertFalse(scheduler.is_unconfirmed_writer_receipt(rec, sub, following_events=after))

    def test_all_three_refusal_reasons_settle_only_for_ended_claude_session(self) -> None:
        rows = {
            "cursor_head_not_descendant": ((_SRC_MOD := ("100644", "100644", "M", "src/app.py")),),
            "cursor_empty_change": (),
            "cursor_out_of_scope": (("100644", "100644", "M", "README.md"),),
        }
        for reason, diff_rows in rows.items():
            for phase in ("ended", "running", None):
                with self.subTest(reason=reason, phase=phase):
                    cres, sub, after = self._collect_off_base(
                        f"reason-{reason}-{phase}", phase,
                        descends=(reason != "cursor_head_not_descendant"), diff_rows=diff_rows,
                    )
                    if phase == "running":
                        self.assertEqual((cres.outcome, cres.reason), ("timeout", "claude_cloud_collect_timeout"))
                        self.assertFalse(any(ev["type"] in ("worker_release", "release") for ev in after))
                        continue
                    self.assertEqual((cres.outcome, cres.reason), ("failed", reason))
                    expected = ["receipt", "worker_release", "release"] if phase == "ended" else ["receipt"]
                    self.assertEqual([ev["type"] for ev in after], expected)
                    self.assertEqual(after[0]["state"], "failed" if phase == "ended" else "writer_unconfirmed")

    def test_off_base_push_without_terminal_session_stays_unconfirmed(self) -> None:
        from workro import scheduler

        cres, sub, after = self._collect_off_base("ob-unknown", None)
        self.assertEqual((cres.outcome, cres.reason), ("failed", "cursor_head_not_descendant"))
        self.assertEqual([ev["type"] for ev in after], ["receipt"])
        self.assertEqual(after[0]["state"], "writer_unconfirmed")
        self.assertTrue(scheduler.is_unconfirmed_writer_receipt(after[0], sub, following_events=after))
        # A session still running never locks the push, so collect waits instead of settling.
        cres, sub, after = self._collect_off_base("ob-running", "running")
        self.assertEqual(cres.outcome, "timeout")
        self.assertFalse(any(ev["type"] in ("worker_release", "release") for ev in after))

    def test_running_session_does_not_lock_first_push_before_the_second(self) -> None:
        captured: List[Dict[str, Any]] = []
        ledger = Ledger(str(self.root / "state_mid_session"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="mid-1", task_id="mid-1"),
            placement="claude_cloud", ledger=ledger, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id="sess_mid_01"),
        )
        self.assertEqual(res.status, "submitted")
        branch, attempt = captured[0]["branch_out"], captured[0]["attempt_uuid"]
        receipt = self._write_session(ledger.state_dir, res.dispatch_id, "running")
        current = {"sha": _SHA_A}
        sleeps = {"n": 0}

        def sleep(dt: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] == 2:
                current["sha"] = _SHA_B
            elif sleeps["n"] >= 3:
                receipt.write_text(
                    json.dumps({"status": "ended", "dispatch_id": res.dispatch_id}),
                    encoding="utf-8",
                )

        mono, _base_sleep = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=30.0, poll_s=1.0, git_runner=self._session_git(branch=branch, trailer=attempt, current=current),
            now=1700000010.0, sleep_fn=lambda dt: (sleep(dt), _base_sleep(dt)), monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.branch, cres.commit, cres.reason), ("pushed", branch, _SHA_B, "pushed"))

    def test_ended_session_collects_one_matching_push_inside_the_timeout(self) -> None:
        captured: List[Dict[str, Any]] = []
        # The attempt window stays open while the fake clock jumps past one poll interval.
        # A second confirming poll never runs; the ended receipt must accept the single sighting.
        le_path = self.config_dir / "local-exec.json"
        le = json.loads(le_path.read_text(encoding="utf-8"))
        le["claude_cloud"]["deadline_s"] = 3600
        le["claude_cloud"]["wait_timeout_s"] = 3600
        le_path.write_text(json.dumps(le), encoding="utf-8")
        ledger = Ledger(str(self.root / "state_ended_once"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="end-1", task_id="end-1"),
            placement="claude_cloud", ledger=ledger, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id="sess_end_01"),
        )
        self.assertEqual(res.status, "submitted")
        branch, attempt = captured[0]["branch_out"], captured[0]["attempt_uuid"]
        self._write_session(ledger.state_dir, res.dispatch_id, "ended")
        clock = {"now": 100.0}
        sleeps = {"n": 0}
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=30.0, poll_s=30.0,
            git_runner=self._session_git(
                branch=branch, trailer=attempt, current={"sha": _SHA_A}, clock=clock, step=20.0,
            ),
            now=1700000010.0,
            sleep_fn=lambda dt: sleeps.__setitem__("n", sleeps["n"] + 1),
            monotonic_fn=lambda: clock["now"],
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("pushed", _SHA_A, "pushed"))
        self.assertEqual(sleeps["n"], 0)

    def test_ended_session_wrong_uuid_never_collects(self) -> None:
        captured: List[Dict[str, Any]] = []
        ledger = Ledger(str(self.root / "state_ended_wrong"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="bad-1", task_id="bad-1"),
            placement="claude_cloud", ledger=ledger, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id="sess_bad_01"),
        )
        self.assertEqual(res.status, "submitted")
        branch = captured[0]["branch_out"]
        self._write_session(ledger.state_dir, res.dispatch_id, "ended")
        mono, slp = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=3.0, poll_s=1.0,
            git_runner=self._session_git(
                branch=branch, trailer="00000000-0000-4000-8000-000000000099", current={"sha": _SHA_A},
            ),
            now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.commit, cres.reason), ("timeout", None, "claude_cloud_collect_timeout"))
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in ledger.read_events()))

    def _push_claude_branch(self, branch: str, message: str, *, content: str = "print('ok')\n") -> str:
        clone = self.root / f"clone_{uuid.uuid4().hex[:8]}"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(clone))
        self.git(clone, "checkout", "-q", "-b", branch, self.base_sha)
        (clone / "src" / "app.py").write_text(content, encoding="utf-8")
        self.git(clone, "add", "src/app.py")
        self.git(clone, "commit", "-q", "-m", message)
        sha = self.git(clone, "rev-parse", "HEAD")
        self.git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    def _spec_capturing_runner(self, captured_specs: List[Dict[str, Any]], *, dispatch_id: str = "sess_synth_01"):
        def runner(argv, cwd=None, env=None, timeout=None):
            spec = json.loads(Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8"))
            captured_specs.append(spec)
            body = json.dumps({"dispatch_id": dispatch_id, "branch": spec["branch_out"], "url": None})
            return exec_local.CommandResult(0, body + "\n")

        return runner

    def test_branch_adoption_adopts_only_matching_uuid_trailer_and_verifies_delivery(self) -> None:
        captured: List[Dict[str, Any]] = []
        ledger = Ledger(str(self.root / "state_adopt"))
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="adopt-1", task_id="adopt-1"),
            placement="claude_cloud",
            ledger=ledger,
            config_dir=self.config_dir,
            now=1700000000.0,
            runner=self._spec_capturing_runner(captured),
            git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual(res.status, "submitted")
        self.assertEqual(len(captured), 1)
        attempt_uuid = captured[0].get("attempt_uuid")
        self.assertIsInstance(attempt_uuid, str)
        self.assertEqual(str(uuid.UUID(attempt_uuid)), attempt_uuid)
        self.assertIn(f"{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}", captured[0]["goal"])

        self._push_claude_branch("claude/no-trailer", "feat: missing trailer", content="print('no')\n")
        self._push_claude_branch(
            "claude/wrong-uuid",
            f"feat: wrong uuid\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: 00000000-0000-4000-8000-000000000000",
            content="print('wrong')\n",
        )
        self._push_claude_branch(
            "claude/body-spoof",
            f"feat: spoof in body\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}\n\nNot a trailer paragraph",
            content="print('spoof')\n",
        )
        right_sha = self._push_claude_branch(
            "claude/right-uuid",
            f"feat: matching trailer\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}",
            content="print('right')\n",
        )

        git_cmds: List[List[str]] = []

        def recording_git(cmd, cwd=None, env=None, timeout=None):
            git_cmds.append(list(cmd))
            proc = subprocess.run(
                list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
            return exec_local.CommandResult(
                proc.returncode,
                proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"),
            )

        mono, slp = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=30.0, poll_s=1.0, git_runner=recording_git, now=1700000010.0,
            sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.branch, cres.commit, cres.reason), ("pushed", "claude/right-uuid", right_sha, "pushed"))
        # Final git command must verify delivery of the adopted branch via ls-remote before writing the receipt.
        self.assertIn("ls-remote", git_cmds[-1])
        self.assertIn("refs/heads/claude/right-uuid", git_cmds[-1])
        recs = [ev for ev in ledger.read_events() if ev.get("type") == "receipt" and ev.get("node") == "adopt-1"]
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["status"], recs[0]["branch"], recs[0]["commit"]), ("completed", "claude/right-uuid", right_sha))

        # Negative 1a: if delivery verification ls-remote fails (branch vanished before receipt), do not write completed receipt.
        captured_v: List[Dict[str, Any]] = []
        ledger_v = Ledger(str(self.root / "state_vanish"))
        res_v = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="adopt-vanish", task_id="adopt-vanish"),
            placement="claude_cloud", ledger=ledger_v, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured_v, dispatch_id="sess_synth_02"),
            git_runner=_real_git_with_wall_floor,
        )
        vanish_uuid = captured_v[0]["attempt_uuid"]
        self._push_claude_branch(
            "claude/vanish-branch",
            f"feat: vanishes\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {vanish_uuid}",
            content="print('vanish')\n",
        )
        saw_diff = {"done": False}

        def vanishing_git(cmd, cwd=None, env=None, timeout=None):
            if "diff" in cmd:
                saw_diff["done"] = True
            if saw_diff["done"] and "ls-remote" in cmd and "refs/heads/claude/vanish-branch" in cmd:
                return exec_local.CommandResult(0, "", "")
            proc = subprocess.run(
                list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
            return exec_local.CommandResult(
                proc.returncode,
                proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"),
            )

        mono_v, slp_v = self._clock(100.0)
        cres_v = cursor_cloud.collect_cursor_cloud(
            res_v, ledger=ledger_v, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=30.0, poll_s=1.0, git_runner=vanishing_git, now=1700000010.0,
            sleep_fn=slp_v, monotonic_fn=mono_v,
        )
        self.assertEqual((cres_v.outcome, cres_v.commit, cres_v.reason), ("failed", None, "claude_cloud_delivery_unverified"))
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in ledger_v.read_events()))

        # Negative 1b: foreign-only claude/* branches never get adopted (times out cleanly).
        captured_f: List[Dict[str, Any]] = []
        ledger_f = Ledger(str(self.root / "state_foreign"))
        res_f = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="adopt-foreign", task_id="adopt-foreign"),
            placement="claude_cloud", ledger=ledger_f, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured_f, dispatch_id="sess_synth_03"),
            git_runner=_real_git_with_wall_floor,
        )
        mono_f, slp_f = self._clock(100.0)
        cres_f = cursor_cloud.collect_cursor_cloud(
            res_f, ledger=ledger_f, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=1.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp_f, monotonic_fn=mono_f,
            git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual((cres_f.outcome, cres_f.commit, cres_f.reason), ("timeout", None, "claude_cloud_collect_timeout"))

        # Negative 1c: two claude/* branches carrying the same attempt UUID fail closed as ambiguous.
        captured_a: List[Dict[str, Any]] = []
        ledger_a = Ledger(str(self.root / "state_ambig"))
        res_a = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="adopt-ambig", task_id="adopt-ambig"),
            placement="claude_cloud", ledger=ledger_a, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured_a, dispatch_id="sess_synth_04"),
            git_runner=_real_git_with_wall_floor,
        )
        ambig_uuid = captured_a[0]["attempt_uuid"]
        self._push_claude_branch(
            "claude/dup-a",
            f"feat: dup a\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {ambig_uuid}",
            content="print('dup-a')\n",
        )
        self._push_claude_branch(
            "claude/dup-b",
            f"feat: dup b\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {ambig_uuid}",
            content="print('dup-b')\n",
        )
        mono_a, slp_a = self._clock(100.0)
        cres_a = cursor_cloud.collect_cursor_cloud(
            res_a, ledger=ledger_a, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=10.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp_a, monotonic_fn=mono_a,
            git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual((cres_a.outcome, cres_a.commit, cres_a.reason), ("failed", None, "claude_cloud_ambiguous_branch"))

    def test_paused_or_unavailable_returns_typed_refusal_without_local_fallback(self) -> None:
        called = {"count": 0}

        def spy_runner(argv, cwd=None, env=None, timeout=None):
            called["count"] += 1
            raise AssertionError("dispatch script must not run while paused")

        # Pause sentinel via DISPATCH_CLAUDE_PAUSED.
        pause_file = self.root / "custom-claude-paused"
        pause_file.write_text("paused\n", encoding="utf-8")
        ledger_p = Ledger(str(self.root / "state_paused"))
        with patch.dict(os.environ, {"DISPATCH_CLAUDE_PAUSED": str(pause_file)}, clear=False):
            res_p = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="pause-1", task_id="pause-1"),
                placement="claude_cloud", ledger=ledger_p, config_dir=self.config_dir,
                now=1700000000.0, runner=spy_runner,
            )
        self.assertEqual(called["count"], 0)
        self.assertEqual((res_p.status, res_p.submitted, res_p.retryable, res_p.slot_kept, res_p.reason), ("before_submit_point", False, False, False, "claude_cloud_paused"))
        ev_p = res_p.to_fallback_evidence()
        self.assertIsNotNone(ev_p)
        self.assertEqual(ev_p["kind"], "before_submit_point")
        self.assertFalse(any(ev.get("type") in ("submit", "unknown_submitted") for ev in ledger_p.read_events()))

        # Pause sentinel via default $HOME/.claude/state/claude-cloud-paused.
        default_pause = self.fake_home / ".claude" / "state" / "claude-cloud-paused"
        default_pause.parent.mkdir(parents=True, exist_ok=True)
        default_pause.write_text("paused\n", encoding="utf-8")
        try:
            ledger_h = Ledger(str(self.root / "state_paused_home"))
            env_without_override = {k: v for k, v in os.environ.items() if k != "DISPATCH_CLAUDE_PAUSED"}
            with patch.dict(os.environ, env_without_override, clear=True):
                res_h = cursor_cloud.execute_cursor_cloud(
                    self._record(node_id="pause-2", task_id="pause-2"),
                    placement="claude_cloud", ledger=ledger_h, config_dir=self.config_dir,
                    now=1700000000.0, runner=spy_runner,
                )
            self.assertEqual((res_h.status, res_h.submitted, res_h.reason), ("before_submit_point", False, "claude_cloud_paused"))
            self.assertEqual(called["count"], 0)
        finally:
            default_pause.unlink(missing_ok=True)

        # CLI dispatch when dispatch.sh exits 16 (cloud plane paused/unavailable):
        # never silently falls back to local; emits typed pre_submit_failure so router chooses explicitly.
        lanes_doc = json.loads((self.config_dir / "lanes.json").read_text(encoding="utf-8"))
        lanes_doc["lanes"].append({
            "id": "local_orca_worker", "agent": "claude", "account_lane": "claude",
            "placement": "local", "priority": 1, "key": "direct", "status": "live",
            "entry": "orca orchestration worker-start", "submit_point": "orca_worker_started",
            "reject_codes": [1], "probe": "fixture probe", "source": "plan §7",
        })
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        self.intake_plan_claim()
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            rcode1, rrows1, _ = self.invoke("route", "impl-1")
        self.assertEqual((rcode1, rrows1[0]["decision"]["placement"]), (0, "claude_cloud"))

        calls_seen: List[List[str]] = []

        def rc16_runner(argv, cwd=None, env=None, timeout=None):
            calls_seen.append(list(argv))
            return exec_local.CommandResult(16, "", "dispatch: 通道不可用（暂停或余量耗尽）: claude-cloud\n")

        dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file), runner=rc16_runner)
        self.assertEqual(dcode, 1, drows)
        self.assertFalse(drows[0]["dispatched"])
        self.assertEqual((drows[0]["status"], drows[0]["failure_class"], drows[0]["exit_code"]), ("before_submit_point", "pre_submit_failure", 16))
        self.assertTrue((drows[0]["reason"] or "").startswith("claude_cloud_unavailable"), drows[0]["reason"])
        # Zero local orca invocations happened silently.
        self.assertFalse(any(cmd and cmd[0] == "orca" for cmd in calls_seen))
        events = Ledger(self.state).read_events()
        self.assertFalse(any(ev.get("type") in ("submit", "unknown_submitted") for ev in events))
        self.assertTrue(any(ev.get("type") == "dispatch_failed" and ev.get("status") == "pre_submit_failure" for ev in events))

        # Only an explicit subsequent route call selects local_orca_worker.
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            rcode2, rrows2, _ = self.invoke("route", "impl-1")
        self.assertEqual((rcode2, rrows2[0]["decision"]["lane_id"], rrows2[0]["decision"]["placement"]), (0, "local_orca_worker", "local"))

        # Contradictory rc 16 WITH an emitted dispatch_id still fails closed as unknown_submitted.
        ledger_c = Ledger(str(self.root / "state_rc16_contradict"))

        def rc16_with_id(argv, cwd=None, env=None, timeout=None):
            spec = json.loads(Path(argv[argv.index("--spec-file") + 1]).read_text(encoding="utf-8"))
            out = json.dumps({"dispatch_id": "sess_contradict_16", "branch": spec["branch_out"]}) + "\n"
            return exec_local.CommandResult(16, out, "paused after launch")

        res_c = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="rc16-c", task_id="rc16-c"),
            placement="claude_cloud", ledger=ledger_c, config_dir=self.config_dir,
            now=1700000000.0, runner=rc16_with_id,
        )
        self.assertEqual((res_c.status, res_c.submitted), ("unknown_submitted", None))

    def test_lane_contract_deadlines_and_sigterm_cleanup(self) -> None:
        # lane_may_go_live rejects non-SIGTERM cleanup_signal in claude_cloud config.
        bad_cfg_dir = self.root / "bad_lane_cfg"
        bad_cfg_dir.mkdir()
        for name in ("routing.json", "lanes.json", "local-exec.json", "legacy-policy.json", "config.json", "repo-policy.json"):
            (bad_cfg_dir / name).write_text((self.config_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
        le = json.loads((bad_cfg_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["claude_cloud"]["cleanup_signal"] = "SIGKILL"
        (bad_cfg_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        res_bad = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="bad-sig", task_id="bad-sig"),
            placement="claude_cloud", ledger=Ledger(str(self.root / "state_bad_sig")),
            config_dir=bad_cfg_dir, now=1700000000.0, git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual((res_bad.status, res_bad.submitted, res_bad.reason), ("rejected", False, "invalid_claude_lane_contract"))

        # Typed Attempt/Lease/Receipt contract lifecycle + reconcile_claude_cloud.
        captured: List[Dict[str, Any]] = []
        state_lc = str(self.root / "state_contract")
        ledger_lc = Ledger(state_lc)
        res_lc = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="lc-1", task_id="lc-1"),
            placement="claude_cloud", ledger=ledger_lc, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured),
            git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual(res_lc.status, "submitted")
        tok = captured[0]["attempt_uuid"]
        self.assertEqual(cursor_cloud.reconcile_claude_cloud(state_lc, now=1700000010.0).get(tok), "running")
        attempt_doc = json.loads((Path(state_lc) / "claude_contracts" / "attempts" / f"{tok}.json").read_text(encoding="utf-8"))
        lease_doc = json.loads((Path(state_lc) / "claude_contracts" / "leases" / f"{tok}.json").read_text(encoding="utf-8"))
        self.assertIsNone(lane_contract.validate_attempt(attempt_doc["attempt"]))
        self.assertIsNone(lane_contract.validate_lease(lease_doc))
        sha_lc = self._push_claude_branch(
            "claude/contract-ok",
            f"feat: contract\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {tok}",
            content="print('contract')\n",
        )
        mono_lc, slp_lc = self._clock(10.0)
        cres_lc = cursor_cloud.collect_cursor_cloud(
            res_lc, ledger=ledger_lc, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=20.0, poll_s=1.0, now=1700000020.0, sleep_fn=slp_lc, monotonic_fn=mono_lc,
            git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual((cres_lc.outcome, cres_lc.commit), ("pushed", sha_lc))
        receipt_doc = json.loads((Path(state_lc) / "claude_contracts" / "receipts" / f"{tok}.json").read_text(encoding="utf-8"))
        self.assertIsNone(lane_contract.validate_receipt(receipt_doc, attempt_doc["attempt"]))
        self.assertEqual(cursor_cloud.reconcile_claude_cloud(state_lc, now=1700000025.0).get(tok), "done")

        # Deadline timeout sends SIGTERM (not immediate SIGKILL) to the child process group.
        sig_marker = self.root / "sigterm_deadline_marker.txt"
        gc_marker = self.root / "sigterm_deadline_gc_marker.txt"
        gc_pid_file = self.root / "sigterm_deadline_gc.pid"
        hang_script = self.root / "fake_claude_sigterm_deadline.sh"
        hang_script.write_text(
            "#!/bin/sh\n"
            f"MARKER={shlex.quote(str(sig_marker))}\n"
            f"GCMARK={shlex.quote(str(gc_marker))}\n"
            f"PIDF={shlex.quote(str(gc_pid_file))}\n"
            'CHILD=""\n'
            'trap \'printf "SIGTERM\\n" > "$MARKER"; [ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null || true; [ -n "$CHILD" ] && wait "$CHILD" 2>/dev/null || true; exit 143\' TERM\n'
            'python3 -I -B -c "import signal, sys, time; p = sys.argv[1]; signal.signal(signal.SIGTERM, lambda *a: (open(p, \'w\').write(\'GC_SIGTERM\\n\'), sys.exit(0))); time.sleep(30)" "$GCMARK" &\n'
            'CHILD=$!\n'
            'printf "%s\\n" "$CHILD" > "$PIDF"\n'
            'wait "$CHILD"\n',
            encoding="utf-8",
        )
        hang_script.chmod(0o700)
        sig_cfg_dir = self.root / "sig_cfg_dir"
        sig_cfg_dir.mkdir()
        for name in ("routing.json", "lanes.json", "local-exec.json", "legacy-policy.json", "config.json", "repo-policy.json"):
            (sig_cfg_dir / name).write_text((self.config_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
        le_sig = json.loads((sig_cfg_dir / "local-exec.json").read_text(encoding="utf-8"))
        le_sig["claude_cloud"]["dispatch_script"] = str(hang_script)
        (sig_cfg_dir / "local-exec.json").write_text(json.dumps(le_sig), encoding="utf-8")

        res_to = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="sig-to", task_id="sig-to"),
            placement="claude_cloud", ledger=Ledger(str(self.root / "state_sig_to")),
            config_dir=sig_cfg_dir, now=1700000000.0, timeout_s=0.4,
            git_runner=_real_git_with_wall_floor,
        )
        self.assertEqual((res_to.status, res_to.reason), ("unknown_submitted", "claude_cloud_timeout"))
        self.assertTrue(sig_marker.is_file(), "child did not receive SIGTERM on deadline timeout")
        self.assertEqual(sig_marker.read_text(encoding="utf-8").strip(), "SIGTERM")
        if gc_pid_file.is_file() and gc_pid_file.read_text(encoding="utf-8").strip().isdigit():
            gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

        # Parent SIGTERM during dispatch forwards SIGTERM to child process group and cleans up claim.
        parent_marker = self.root / "sigterm_parent_marker.txt"
        parent_gc_marker = self.root / "sigterm_parent_gc_marker.txt"
        parent_ready = self.root / "sigterm_parent_ready.pid"
        parent_script = self.root / "fake_claude_sigterm_parent.sh"
        parent_script.write_text(
            "#!/bin/sh\n"
            f"MARKER={shlex.quote(str(parent_marker))}\n"
            f"GCMARK={shlex.quote(str(parent_gc_marker))}\n"
            f"READY={shlex.quote(str(parent_ready))}\n"
            'CHILD=""\n'
            'trap \'printf "SIGTERM\\n" > "$MARKER"; [ -n "$CHILD" ] && kill -TERM "$CHILD" 2>/dev/null || true; [ -n "$CHILD" ] && wait "$CHILD" 2>/dev/null || true; exit 143\' TERM\n'
            'python3 -I -B -c "import os, signal, sys, time; r, p = sys.argv[1], sys.argv[2]; signal.signal(signal.SIGTERM, lambda *a: (open(p, \'w\').write(\'GC_SIGTERM\\n\'), sys.exit(0))); tmp = r + \'.tmp\'; open(tmp, \'w\').write(str(os.getpid()) + \'\\n\'); os.replace(tmp, r); time.sleep(30)" "$READY" "$GCMARK" &\n'
            'CHILD=$!\n'
            'wait "$CHILD"\n',
            encoding="utf-8",
        )
        parent_script.chmod(0o700)
        le_sig["claude_cloud"]["dispatch_script"] = str(parent_script)
        (sig_cfg_dir / "local-exec.json").write_text(json.dumps(le_sig), encoding="utf-8")

        sent_pid: Dict[str, Optional[int]] = {"gc": None}
        stop_wait = threading.Event()

        def trigger_parent_sigterm() -> None:
            deadline = time.monotonic() + 5.0
            while not stop_wait.is_set() and time.monotonic() < deadline:
                if parent_ready.is_file():
                    raw = parent_ready.read_text(encoding="utf-8").strip()
                    if raw.isdigit():
                        sent_pid["gc"] = int(raw)
                        os.kill(os.getpid(), signal.SIGTERM)
                        return
                time.sleep(0.01)

        state_psig = str(self.root / "state_sig_parent")
        helper = threading.Thread(target=trigger_parent_sigterm, daemon=True)
        helper.start()
        try:
            res_psig = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="sig-parent", task_id="sig-parent"),
                placement="claude_cloud", ledger=Ledger(state_psig),
                config_dir=sig_cfg_dir, now=1700000000.0, timeout_s=10.0,
                git_runner=_real_git_with_wall_floor,
            )
        finally:
            stop_wait.set()
            helper.join(timeout=2.0)
        self.assertEqual((res_psig.status, res_psig.reason), ("unknown_submitted", "claude_cloud_sigterm"))
        self.assertTrue(parent_marker.is_file(), "child did not receive SIGTERM on parent SIGTERM")
        self.assertEqual(parent_marker.read_text(encoding="utf-8").strip(), "SIGTERM")
        self.assertTrue(parent_gc_marker.is_file(), "grandchild did not receive SIGTERM on parent SIGTERM")
        self.assertEqual(parent_gc_marker.read_text(encoding="utf-8").strip(), "GC_SIGTERM")
        self.assertIsNotNone(sent_pid["gc"])
        with self.assertRaises(ProcessLookupError):
            os.kill(sent_pid["gc"], 0)
        self.assertFalse(cursor_cloud.has_inflight_claim(state_psig, "sig-parent", "sig-parent"))

    def test_restart_fences_stale_attempts_and_blocks_late_adoption(self) -> None:
        state_rf = str(self.root / "state_restart_fence")
        ledger_rf = Ledger(state_rf)
        cap1: List[Dict[str, Any]] = []
        exec1 = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="rf-1", task_id="rf-1", attempt_id=1),
            placement="claude_cloud", ledger=ledger_rf, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(cap1, dispatch_id="sess_rf_1"),
        )
        self.assertEqual(exec1.status, "submitted")
        uuid1 = cap1[0]["attempt_uuid"]

        # While attempt 1 is still running (before deadline 1700000060), attempt 2 is fenced/refused.
        cap_dup: List[Dict[str, Any]] = []
        blocked = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="rf-1", task_id="rf-1", attempt_id=2),
            placement="claude_cloud", ledger=ledger_rf, config_dir=self.config_dir,
            now=1700000010.0, runner=self._spec_capturing_runner(cap_dup, dispatch_id="sess_rf_dup"),
        )
        self.assertEqual((blocked.status, blocked.submitted, blocked.reason), ("rejected", False, "claude_cloud_attempt_in_flight"))
        self.assertEqual(cap_dup, [])

        # Simulate restart past deadline (now=1700000100.0): reconcile classifies uuid1 as stale and fences it on disk.
        statuses = cursor_cloud.reconcile_claude_cloud(state_rf, now=1700000100.0)
        self.assertEqual(statuses.get(uuid1), "stale")

        # Late push from stale attempt 1 arrives on remote; collect for attempt 1 must be fenced even with earlier clock.
        self._push_claude_branch(
            "claude/late-attempt-1",
            f"feat: late attempt 1\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {uuid1}",
            content="print('late-1')\n",
        )
        for collect_now in (1700000100.0, 1700000050.0):
            mono_s, slp_s = self._clock(10.0)
            cres_stale = cursor_cloud.collect_cursor_cloud(
                exec1, ledger=ledger_rf, placement="claude_cloud", config_dir=self.config_dir,
                timeout_s=10.0, poll_s=1.0, now=collect_now, sleep_fn=slp_s, monotonic_fn=mono_s,
            )
            self.assertEqual((cres_stale.outcome, cres_stale.commit, cres_stale.reason), ("refused", None, "claude_cloud_stale_attempt"))
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in ledger_rf.read_events()))

        # After attempt 1 is stale, attempt 2 dispatches with a fresh UUID and adopts only its own claude/* branch.
        cap2: List[Dict[str, Any]] = []
        exec2 = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="rf-1", task_id="rf-1", attempt_id=2),
            placement="claude_cloud", ledger=ledger_rf, config_dir=self.config_dir,
            now=1700000105.0, runner=self._spec_capturing_runner(cap2, dispatch_id="sess_rf_2"),
        )
        self.assertEqual(exec2.status, "submitted")
        uuid2 = cap2[0]["attempt_uuid"]
        self.assertNotEqual(uuid2, uuid1)
        sha2 = self._push_claude_branch(
            "claude/fresh-attempt-2",
            f"feat: fresh attempt 2\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {uuid2}",
            content="print('fresh-2')\n",
        )
        mono2, slp2 = self._clock(10.0)
        cres2 = cursor_cloud.collect_cursor_cloud(
            exec2, ledger=ledger_rf, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=20.0, poll_s=1.0, now=1700000110.0, sleep_fn=slp2, monotonic_fn=mono2,
        )
        self.assertEqual((cres2.outcome, cres2.branch, cres2.commit, cres2.reason), ("pushed", "claude/fresh-attempt-2", sha2, "pushed"))

    def test_wrong_trailer_stable_workro_tip_produces_no_receipt(self) -> None:
        for idx, msg in enumerate((
            f"feat: wrong trailer\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: 00000000-0000-4000-8000-000000000000",
            "feat: missing trailer",
        ), 1):
            with self.subTest(case=idx):
                captured: List[Dict[str, Any]] = []
                state_dir = str(self.root / f"state_wrong_workro_{idx}")
                ledger = Ledger(state_dir)
                nid = f"wrong-workro-{idx}"
                res = cursor_cloud.execute_cursor_cloud(
                    self._record(node_id=nid, task_id=nid),
                    placement="claude_cloud", ledger=ledger, config_dir=self.config_dir,
                    now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id=f"sess_ww_{idx}"),
                    git_runner=_real_git_with_wall_floor,
                )
                self.assertEqual(res.status, "submitted")
                attempt_uuid = captured[0]["attempt_uuid"]
                self._push_claude_branch(f"workro/{nid}", msg, content=f"print('wrong-{idx}')\n")
                mono, slp = self._clock(100.0)
                cres = cursor_cloud.collect_cursor_cloud(
                    res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
                    timeout_s=5.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono,
                    git_runner=_real_git_with_wall_floor,
                )
                self.assertEqual((cres.outcome, cres.commit, cres.reason), ("timeout", None, "claude_cloud_collect_timeout"))
                self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in ledger.read_events()))
                self.assertFalse((Path(state_dir) / "claude_contracts" / "receipts" / f"{attempt_uuid}.json").exists())

    def test_stable_wrong_trailer_workro_tip_adopts_matching_claude_branch(self) -> None:
        captured: List[Dict[str, Any]] = []
        state_dir = str(self.root / "state_adopt_over_workro")
        ledger = Ledger(state_dir)
        res = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="adopt-over", task_id="adopt-over"),
            placement="claude_cloud", ledger=ledger, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured, dispatch_id="sess_aow_1"),
        )
        self.assertEqual(res.status, "submitted")
        attempt_uuid = captured[0]["attempt_uuid"]

        # Push a stable commit to workro/<task> with a wrong UUID trailer, and push the matching commit to claude/*.
        self._push_claude_branch(
            "workro/adopt-over",
            f"feat: foreign workro tip\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: 00000000-0000-4000-8000-000000000000",
            content="print('foreign-workro')\n",
        )
        right_sha = self._push_claude_branch(
            "claude/matching-delivery",
            f"feat: real delivery\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {attempt_uuid}",
            content="print('real-claude')\n",
        )

        git_cmds: List[List[str]] = []

        def recording_git(cmd, cwd=None, env=None, timeout=None):
            git_cmds.append(list(cmd))
            proc = subprocess.run(
                list(cmd), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
            return exec_local.CommandResult(
                proc.returncode,
                proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"),
            )

        mono, slp = self._clock(100.0)
        cres = cursor_cloud.collect_cursor_cloud(
            res, ledger=ledger, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=30.0, poll_s=1.0, git_runner=recording_git, now=1700000010.0,
            sleep_fn=slp, monotonic_fn=mono,
        )
        self.assertEqual((cres.outcome, cres.branch, cres.commit, cres.reason), ("pushed", "claude/matching-delivery", right_sha, "pushed"))
        self.assertIn("ls-remote", git_cmds[-1])
        self.assertIn("refs/heads/claude/matching-delivery", git_cmds[-1])
        recs = [ev for ev in ledger.read_events() if ev.get("type") == "receipt" and ev.get("node") == "adopt-over"]
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0]["status"], recs[0]["branch"], recs[0]["commit"]), ("completed", "claude/matching-delivery", right_sha))
        receipt_doc = json.loads((Path(state_dir) / "claude_contracts" / "receipts" / f"{attempt_uuid}.json").read_text(encoding="utf-8"))
        self.assertEqual((receipt_doc["outcome"], receipt_doc["head_sha"]), ("succeeded", right_sha))

        # Ambiguity check: both workro/<task> and claude/* carrying the same attempt UUID must fail closed.
        captured_amb: List[Dict[str, Any]] = []
        state_amb = str(self.root / "state_ambig_workro_claude")
        ledger_amb = Ledger(state_amb)
        res_amb = cursor_cloud.execute_cursor_cloud(
            self._record(node_id="ambig-wc", task_id="ambig-wc"),
            placement="claude_cloud", ledger=ledger_amb, config_dir=self.config_dir,
            now=1700000000.0, runner=self._spec_capturing_runner(captured_amb, dispatch_id="sess_amb_wc"),
        )
        amb_uuid = captured_amb[0]["attempt_uuid"]
        self._push_claude_branch(
            "workro/ambig-wc",
            f"feat: workro dup\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {amb_uuid}",
            content="print('workro-dup')\n",
        )
        self._push_claude_branch(
            "claude/ambig-wc",
            f"feat: claude dup\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {amb_uuid}",
            content="print('claude-dup')\n",
        )
        mono_a, slp_a = self._clock(100.0)
        cres_amb = cursor_cloud.collect_cursor_cloud(
            res_amb, ledger=ledger_amb, placement="claude_cloud", config_dir=self.config_dir,
            timeout_s=10.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp_a, monotonic_fn=mono_a,
        )
        self.assertEqual((cres_amb.outcome, cres_amb.commit, cres_amb.reason), ("failed", None, "claude_cloud_ambiguous_branch"))
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in ledger_amb.read_events()))

    def test_dispatch_script_uses_engine_config_dir_and_missing_checkout_is_before_submit(self) -> None:
        real_script = Path(__file__).resolve().parents[1] / "scripts" / "cloud" / "claude-cloud-dispatch.sh"
        fake_bin = self.root / "fake_claude_bin"
        fake_bin.mkdir()
        record_path = self.root / "real_script_claude_record.json"
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"open({str(record_path)!r}, 'w', encoding='utf-8').write(json.dumps({{'cwd': os.getcwd()}}))\n"
            "sys.stderr.write('\\x1b[32mhttps://claude.' + 'ai/code/session-fixture\\x1b[0m\\x1b[32m')\n"
            "sys.stderr.flush()\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o700)

        wrong_checkout = self.root / "wrong_checkout"
        wrong_checkout.mkdir()
        default_cfg = self.fake_home / ".config" / "workro"
        default_cfg.mkdir(parents=True)
        (default_cfg / "local-exec.json").write_text(
            json.dumps({"repos": {self.REPO: str(wrong_checkout)}}), encoding="utf-8",
        )

        # Operator config dir uses real dispatch script and maps self.REPO -> self.repo_dir.
        op_cfg = self.root / "operator_cfg_real_script"
        op_cfg.mkdir()
        for name in ("routing.json", "lanes.json", "local-exec.json", "legacy-policy.json", "config.json", "repo-policy.json"):
            (op_cfg / name).write_text((self.config_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
        le = json.loads((op_cfg / "local-exec.json").read_text(encoding="utf-8"))
        le["claude_cloud"]["dispatch_script"] = str(real_script)
        (op_cfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

        path_val = os.pathsep.join((str(fake_bin), str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)))
        # Even when parent env has a different WORKRO_CONFIG_DIR, the script must see the engine's config_dir.
        with patch.dict(os.environ, {"PATH": path_val, "WORKRO_CONFIG_DIR": str(default_cfg)}, clear=False):
            res_ok = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="cfg-ok", task_id="cfg-ok"),
                placement="claude_cloud",
                ledger=Ledger(str(self.root / "state_cfg_ok")),
                config_dir=op_cfg,
                now=1700000000.0,
            )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.dispatch_id), ("submitted", True, "session-fixture"))
        self.assertEqual(json.loads(record_path.read_text(encoding="utf-8"))["cwd"], str(self.repo_dir))

        # Missing checkout in operator config dir must fail closed as before_submit_point (never unknown_submitted).
        record_path.unlink()
        missing_cfg = self.root / "operator_cfg_missing_checkout"
        missing_cfg.mkdir()
        for name in ("routing.json", "lanes.json", "local-exec.json", "legacy-policy.json", "config.json", "repo-policy.json"):
            (missing_cfg / name).write_text((op_cfg / name).read_text(encoding="utf-8"), encoding="utf-8")
        le_missing = json.loads((missing_cfg / "local-exec.json").read_text(encoding="utf-8"))
        le_missing["repos"][self.REPO] = str(self.root / "nonexistent_checkout")
        (missing_cfg / "local-exec.json").write_text(json.dumps(le_missing), encoding="utf-8")

        ledger_miss = Ledger(str(self.root / "state_cfg_missing"))
        with patch.dict(os.environ, {"PATH": path_val, "WORKRO_CONFIG_DIR": str(default_cfg)}, clear=False):
            res_miss = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="cfg-miss", task_id="cfg-miss"),
                placement="claude_cloud",
                ledger=ledger_miss,
                config_dir=missing_cfg,
                now=1700000000.0,
            )
        self.assertEqual((res_miss.status, res_miss.submitted, res_miss.slot_kept, res_miss.exit_code), ("before_submit_point", False, False, 16))
        self.assertFalse(record_path.exists(), "fake claude CLI must not be launched when checkout is missing")
        events = ledger_miss.read_events()
        self.assertFalse(any(ev.get("type") in ("submit", "unknown_submitted") for ev in events), events)
        self.assertTrue(any(ev.get("type") == "receipt" and ev.get("state") == "before_submit_point" for ev in events), events)

    def test_cli_accepts_then_drops_session_id_is_unknown_submitted_not_before_submit(self) -> None:
        real_script = Path(__file__).resolve().parents[1] / "scripts" / "cloud" / "claude-cloud-dispatch.sh"
        fake_bin = self.root / "fake_claude_drop_bin"
        fake_bin.mkdir()
        submits = self.root / "drop_id_submits.log"
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"open({str(submits)!r}, 'a', encoding='utf-8').write('submit\\n')\n"
            "sys.stderr.write('Submitted cloud task\\n')\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o700)
        op_cfg = self.root / "operator_cfg_drop_id"
        op_cfg.mkdir()
        for name in ("routing.json", "lanes.json", "local-exec.json", "legacy-policy.json", "config.json", "repo-policy.json"):
            (op_cfg / name).write_text((self.config_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
        le = json.loads((op_cfg / "local-exec.json").read_text(encoding="utf-8"))
        le["claude_cloud"]["dispatch_script"] = str(real_script)
        (op_cfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        path_val = os.pathsep.join((str(fake_bin), str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)))
        state = str(self.root / "state_drop_id")
        ledger_d = Ledger(state)
        with patch.dict(os.environ, {"PATH": path_val}, clear=False):
            res = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="drop-id", task_id="drop-id"),
                placement="claude_cloud", ledger=ledger_d, config_dir=op_cfg, now=1700000000.0,
            )
        self.assertEqual(
            (res.status, res.submitted, res.retryable, res.slot_kept, res.exit_code),
            ("unknown_submitted", None, False, True, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE),
        )
        self.assertTrue((res.reason or "").startswith("claude_cloud_submit_ambiguous"), res.reason)
        self.assertIsNone(res.to_fallback_evidence())
        events = ledger_d.read_events()
        self.assertFalse(any(ev.get("state") == "before_submit_point" for ev in events), events)
        # The ambiguous submit is a leased open submit (not a ledger unknown_submitted, which nothing could settle).
        self.assertEqual([ev["type"] for ev in events if ev.get("node") == "drop-id"][-2:], ["claim", "submit"])
        self.assertFalse(any(ev.get("type") == "unknown_submitted" for ev in events), events)
        self.assertEqual(res.dispatch_id, next(ev for ev in events if ev.get("type") == "submit").get("sample_ref"))
        # The Workro-Attempt-UUID is persisted so reconciliation can look for its trailer.
        attempts = list((Path(state) / "claude_contracts" / "attempts").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        self.assertEqual(str(uuid.UUID(attempts[0].stem)), attempts[0].stem)

        # Even past the attempt deadline, no second writer launches and the slot is not auto-released.
        with patch.dict(os.environ, {"PATH": path_val}, clear=False):
            again = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="drop-id", task_id="drop-id", attempt_id=2),
                placement="claude_cloud", ledger=ledger_d, config_dir=op_cfg, now=1700100000.0,
            )
        self.assertEqual((again.status, again.submitted, again.slot_kept, again.reason), ("rejected", False, True, "prior_attempt_unknown_submitted"))
        self.assertEqual(submits.read_text(encoding="utf-8").splitlines(), ["submit"])
        after = ledger_d.read_events()
        self.assertFalse(any(ev.get("type") == "worker_release" for ev in after), after)
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("reason") == "claude_cloud_stale_attempt" for ev in after), after)

    def test_ambiguous_submit_holds_leased_slot_until_matching_uuid_branch_lands(self) -> None:
        real_script = Path(__file__).resolve().parents[1] / "scripts" / "cloud" / "claude-cloud-dispatch.sh"
        fake_bin = self.root / "fake_claude_lease_bin"
        fake_bin.mkdir()
        submits = self.root / "lease_submits.log"
        fake_claude = fake_bin / "claude"
        # Stub CLI: accepts the cloud task, then exits without printing a session id.
        fake_claude.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"open({str(submits)!r}, 'a', encoding='utf-8').write('submit\\n')\n"
            "sys.stderr.write('Submitted cloud task\\n')\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o700)
        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        le["claude_cloud"]["dispatch_script"] = str(real_script)
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        path_val = os.pathsep.join((str(fake_bin), str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)))
        ledger = Ledger(self.state)

        self.intake_plan_claim()
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            rcode, rrows, _ = self.invoke("route", "impl-1")
        self.assertEqual((rcode, rrows[0]["decision"]["placement"]), (0, "claude_cloud"), rrows)
        with patch.dict(os.environ, {"PATH": path_val}, clear=False):
            dcode, drows, _ = self.invoke("dispatch", "impl-1", "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 1, drows)
        self.assertEqual((drows[0]["status"], drows[0]["submitted"], drows[0]["slot_kept"]), ("unknown_submitted", None, True), drows)
        self.assertEqual(drows[0]["exit_code"], cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE)
        attempts = list((Path(self.state) / "claude_contracts" / "attempts").glob("*.json"))
        self.assertEqual(len(attempts), 1)
        tok = attempts[0].stem
        lease_path = Path(self.state) / "claude_contracts" / "leases" / f"{tok}.json"
        self.assertTrue(lease_path.is_file(), "ambiguous submit must persist a lease")
        self.assertIsNone(lane_contract.validate_lease(json.loads(lease_path.read_text(encoding="utf-8"))))
        self.assertFalse(json.loads(attempts[0].read_text(encoding="utf-8")).get("fenced"))

        def held(when: float) -> None:
            self.assertEqual(cursor_cloud.reconcile_claude_cloud(self.state, now=when).get(tok), "unknown_submitted")
            self.assertFalse(json.loads(attempts[0].read_text(encoding="utf-8")).get("fenced"))
            code, rows, _ = self.invoke("release", "impl-1", "--reason", "operator wants slot")
            self.assertEqual((code, rows[0]["released"], rows[0]["reason"]), (1, False, "submission_live"), rows)
            with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
                rc2, rows2, _ = self.invoke("route", "impl-1")
            self.assertNotEqual(rc2, 0, rows2)
            with patch.dict(os.environ, {"PATH": path_val}, clear=False):
                again = cursor_cloud.execute_cursor_cloud(
                    self._record(attempt_id=2), placement="claude_cloud", ledger=ledger, config_dir=self.config_dir, now=when,
                )
            self.assertEqual((again.status, again.submitted, again.slot_kept), ("rejected", False, True), again)
            self.assertEqual(submits.read_text(encoding="utf-8").splitlines(), ["submit"])
            self.assertFalse(any(ev.get("type") in ("worker_release", "release") and ev.get("node") == "impl-1" for ev in ledger.read_events()))

        # Slot is held while ambiguous, even far past the attempt deadline.
        held(time.time() + 10_000.0)

        # A branch carrying a different Workro-Attempt-UUID never completes the attempt.
        self._push_claude_branch("workro/impl-1", f"feat: other\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {uuid.uuid4()}", content="print('other')\n")
        with self._collect_clock(1000.0):
            ccode, crows, _ = self.invoke("collect", "impl-1")
        self.assertEqual((ccode, crows[0]["status"]), (1, "failed"), crows)
        self.assertNotEqual(crows[0]["outcome"], "pushed")
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in ledger.read_events()))
        held(time.time() + 20_000.0)

        # The matching Workro-Attempt-UUID branch completes it: collect + reconcile succeed and the slot is freed.
        sha_ok = self._push_claude_branch("claude/lease-ok", f"feat: impl\n\n{cursor_cloud.CLAUDE_ATTEMPT_TRAILER_KEY}: {tok}", content="print('ok')\n")
        # Make one subprocess backoff (1 ms) enough to exhaust the fake poll budget.
        le["claude_cloud"]["wait_timeout_s"] = 0.0005
        le["claude_cloud"]["poll_s"] = 0.00025
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        try_wait = subprocess.Popen._try_wait
        forced_wait = False

        def wait_for_trailer(proc, flags):
            nonlocal forced_wait
            if flags == os.WNOHANG and not forced_wait and proc.args[-3:] == ["cat-file", "-p", sha_ok]:
                # Simulate Git closing its output pipes before the process exits.
                forced_wait = True
                return 0, 0
            return try_wait(proc, flags)

        with self._collect_clock(2000.0), patch.object(subprocess.Popen, "_try_wait", wait_for_trailer):
            ccode, crows, _ = self.invoke("collect", "impl-1")
        self.assertTrue(forced_wait)
        self.assertEqual((ccode, crows[0]["status"], crows[0]["outcome"], crows[0]["commit"]), (0, "completed", "pushed", sha_ok), crows)
        self.assertEqual(cursor_cloud.reconcile_claude_cloud(self.state, now=time.time() + 30_000.0).get(tok), "done")
        self.assertEqual(exec_local._count_ledger_submitted_unsettled(ledger), 0)
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, self._record(attempt_id=2)))
        code, rows, _ = self.invoke("release", "impl-1", "--reason", "done")
        self.assertNotIn(rows[0]["reason"], ("unknown_submitted", "submission_live", "submission_unknown"), rows)
        scode, srows, _ = self.invoke("status")
        self.assertEqual((scode, srows[0]["unknown_submitted"]), (0, 0), srows)
        self.assertEqual(submits.read_text(encoding="utf-8").splitlines(), ["submit"])

    def test_config_dir_with_trailing_space_is_preserved_byte_for_byte(self) -> None:
        real_script = Path(__file__).resolve().parents[1] / "scripts" / "cloud" / "claude-cloud-dispatch.sh"
        fake_bin = self.root / "fake_claude_space_bin"
        fake_bin.mkdir()
        record_path = self.root / "space_cfg_claude_record.json"
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"open({str(record_path)!r}, 'w', encoding='utf-8').write(json.dumps({{'cwd': os.getcwd()}}))\n"
            "sys.stderr.write('\\x1b[32mhttps://claude.' + 'ai/code/session-fixture\\x1b[0m')\n"
            "sys.stderr.flush()\n",
            encoding="utf-8",
        )
        fake_claude.chmod(0o700)

        wrong_checkout = self.root / "wrong_sibling_checkout"
        wrong_checkout.mkdir()
        cfg_plain = self.root / "operator_cfg_space"
        cfg_space = self.root / "operator_cfg_space "
        cfg_plain.mkdir()
        cfg_space.mkdir()
        for cfg_dir, checkout_path in ((cfg_plain, wrong_checkout), (cfg_space, self.repo_dir)):
            for name in ("routing.json", "lanes.json", "local-exec.json", "legacy-policy.json", "config.json", "repo-policy.json"):
                (cfg_dir / name).write_text((self.config_dir / name).read_text(encoding="utf-8"), encoding="utf-8")
            le = json.loads((cfg_dir / "local-exec.json").read_text(encoding="utf-8"))
            le["claude_cloud"]["dispatch_script"] = str(real_script)
            le["repos"][self.REPO] = str(checkout_path)
            (cfg_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

        path_val = os.pathsep.join((str(fake_bin), str(Path(sys.executable).parent), os.environ.get("PATH", os.defpath)))
        with patch.dict(os.environ, {"PATH": path_val}, clear=False):
            res_ok = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="cfg-space-ok", task_id="cfg-space-ok"),
                placement="claude_cloud",
                ledger=Ledger(str(self.root / "state_cfg_space_ok")),
                config_dir=cfg_space,
                now=1700000000.0,
            )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.dispatch_id), ("submitted", True, "session-fixture"))
        self.assertEqual(json.loads(record_path.read_text(encoding="utf-8"))["cwd"], str(self.repo_dir))

        # When checkout in cfg_space is missing, adapter must fail closed as before_submit_point,
        # never trimming to cfg_plain and succeeding against wrong_checkout.
        record_path.unlink()
        le_space = json.loads((cfg_space / "local-exec.json").read_text(encoding="utf-8"))
        le_space["repos"][self.REPO] = str(self.root / "nonexistent_space_checkout")
        (cfg_space / "local-exec.json").write_text(json.dumps(le_space), encoding="utf-8")

        ledger_miss = Ledger(str(self.root / "state_cfg_space_miss"))
        with patch.dict(os.environ, {"PATH": path_val}, clear=False):
            res_miss = cursor_cloud.execute_cursor_cloud(
                self._record(node_id="cfg-space-miss", task_id="cfg-space-miss"),
                placement="claude_cloud",
                ledger=ledger_miss,
                config_dir=cfg_space,
                now=1700000000.0,
            )
        self.assertEqual((res_miss.status, res_miss.submitted, res_miss.slot_kept, res_miss.exit_code), ("before_submit_point", False, False, 16))
        self.assertFalse(record_path.exists())
        events = ledger_miss.read_events()
        self.assertFalse(any(ev.get("type") in ("submit", "unknown_submitted") for ev in events), events)
