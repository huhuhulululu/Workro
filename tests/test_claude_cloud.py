"""claude_cloud shares the cursor_cloud adapter: JSON spec, scrubbed child env, ls-remote collect."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
from typing import Any, Dict, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import cursor_cloud, exec_local
from workro.ledger import Ledger
from workro.policy import policy_digest

_SHA_A = "1111111111111111111111111111111111111111"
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

    def _clock(self, start: float = 100.0):
        state = {"now": start}

        def monotonic() -> float:
            return state["now"]

        def sleep(dt: float) -> None:
            state["now"] += dt

        return monotonic, sleep

    def _fake_git(self, ls_remote_fn, *, commit_sha: str, recorded: List[Tuple[List[str], Optional[str]]]):
        def _runner(cmd, cwd=None, env=None, timeout=None):
            recorded.append((list(cmd), cwd))
            if "ls-remote" in cmd:
                return ls_remote_fn(cmd)
            if "init" in cmd or "fetch" in cmd:
                return exec_local.CommandResult(0, "", "")
            if "rev-parse" in cmd:
                return exec_local.CommandResult(0, f"{commit_sha}\n", "")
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
        self.assertEqual(stat.S_IMODE(spec_path.stat().st_mode), 0o600)
        env_text = self.fake_env_log.read_text(encoding="utf-8")
        for name in _ANTHROPIC:
            self.assertNotIn(name + "=", env_text)
        self.assertIn("PATH=", env_text)
        git_calls: List[Tuple[List[str], Optional[str]]] = []
        fake_git = self._fake_git(
            lambda cmd: exec_local.CommandResult(0, f"{_SHA_A}\trefs/heads/workro/impl-1\n", ""),
            commit_sha=_SHA_A, recorded=git_calls,
        )
        mono, slp = self._clock(1000.0)
        with patch("workro.cursor_cloud.time.sleep", side_effect=slp), patch("workro.cursor_cloud.time.monotonic", side_effect=mono):
            ccode, crows, _ = self.invoke("collect", "impl-1", runner=fake_git)
        self.assertEqual(ccode, 0, crows)
        self.assertEqual((crows[0]["outcome"], crows[0]["commit"], crows[0]["reason"]), ("pushed", _SHA_A, "pushed"))
        ls_cmds = [cmd for cmd, _cwd in git_calls if "ls-remote" in cmd]
        self.assertGreaterEqual(len(ls_cmds), 2)
        self.assertIn("refs/heads/workro/impl-1", ls_cmds[0])
        self.assertNotIn(_SHA_A, self.fake_log.read_text(encoding="utf-8"))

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
