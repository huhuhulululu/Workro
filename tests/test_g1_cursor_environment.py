"""Tests for G1: optional per-lane cursor_cloud environment selection.

Synthetic data only; no network calls; every test fails at base and passes at head.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import cursor_cloud, exec_local
from workro.ledger import Ledger
from workro.policy import policy_digest


REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "legacy"
CURSOR_DISPATCH = VENDOR_ROOT / "scripts" / "cloud" / "cursor-dispatch.sh"
PROMPT_TAIL = VENDOR_ROOT / "scripts" / "cloud" / "prompt-tail.md"
EGRESS_GATE = VENDOR_ROOT / "scripts" / "lib" / "egress-gate.sh"
POLICY_SH = VENDOR_ROOT / "scripts" / "legion" / "policy.sh"

_SYNTH_SECRET = "sk" + "-" + "a" * 24
_SYNTH_KEY = "synth-cursor-env-key-0001"
_TASK_BODY = "真实样本：不涉及，合成单元测试夹具\n允许写入的文件：`src/app.py`\n任务内容\n"

_SAFE_TOOLS = (
    "awk",
    "basename",
    "bash",
    "cat",
    "cp",
    "date",
    "dirname",
    "env",
    "grep",
    "head",
    "jq",
    "mkdir",
    "mktemp",
    "mv",
    "paste",
    "printf",
    "pwd",
    "python3",
    "rm",
    "sed",
    "sh",
    "sort",
    "tail",
    "tr",
    "wc",
)
_BLOCKED_TOOLS = ("orca", "ssh", "gh", "curl")
_TRAP_EXIT = 97


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


class _CaptureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        self.server.captured.append(raw)  # type: ignore[attr-defined]
        self.server.captured_paths.append(self.path)  # type: ignore[attr-defined]
        status = self.server.response_status  # type: ignore[attr-defined]
        body = self.server.response_body  # type: ignore[attr-defined]
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


class _CaptureServer:
    _DEFAULT_OK_BODY = json.dumps(
        {"id": "bc-env-001", "target": {"url": "https://cursor.example/agents?id=bc-env-001"}}
    ).encode("utf-8")

    def __init__(self, status: int = 200, response_body: Optional[bytes] = None) -> None:
        self.httpd = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
        self.httpd.captured = []  # type: ignore[attr-defined]
        self.httpd.captured_paths = []  # type: ignore[attr-defined]
        self.httpd.response_status = status  # type: ignore[attr-defined]
        self.httpd.response_body = (  # type: ignore[attr-defined]
            self._DEFAULT_OK_BODY if response_body is None else response_body
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.daemon = True
        self.thread.start()

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    @property
    def captured(self) -> List[bytes]:
        return self.httpd.captured  # type: ignore[attr-defined]

    @property
    def captured_paths(self) -> List[str]:
        return self.httpd.captured_paths  # type: ignore[attr-defined]

    def set_response(self, status: int, body: bytes) -> None:
        self.httpd.response_status = status  # type: ignore[attr-defined]
        self.httpd.response_body = body  # type: ignore[attr-defined]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class CursorEnvironmentConfigAndDispatchTests(CliFlowMixin, unittest.TestCase):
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

        self.bare_remote = self.root / "bare_remote.git"
        self.git(self.root, "init", "--bare", "-q", str(self.bare_remote))
        self.git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")

        self.cfg_files = self.root / "cursor_cfg"
        self.cfg_files.mkdir(parents=True, exist_ok=True)
        self.dummy_key = self.cfg_files / "synth.key"
        self.dummy_key.write_text(_SYNTH_KEY + "\n", encoding="utf-8")
        self.dummy_key.chmod(0o600)
        self.dummy_policy = self.cfg_files / "policy.json"
        self.dummy_policy.write_text(json.dumps({self.REPO: {"local_only": False}}) + "\n", encoding="utf-8")
        self.dummy_lane = self.cfg_files / "lanes.md"
        self.dummy_lane.write_text(f"| {self.REPO} |\n", encoding="utf-8")

        self.fake_script = self.root / "fake_cursor_dispatch.sh"
        self.fake_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_script.chmod(0o700)

    def _write_local_exec(self, *, environments: Any = "__OMIT__") -> None:
        cc: Dict[str, Any] = {
            "dispatch_script": str(self.fake_script),
            "base": "main",
            "wait_timeout_s": 60,
            "poll_s": 1,
            "key_file": str(self.dummy_key),
            "repo_policy": str(self.dummy_policy),
            "cloud_lane_file": str(self.dummy_lane),
        }
        if environments != "__OMIT__":
            cc["environments"] = environments
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "cursor_cloud": cc,
        }
        routing = {
            "ratings": [
                {
                    "id": "impl-cursor",
                    "source": "owner line",
                    "task_type": "implement",
                    "agent": "cursor",
                    "family": "cursor",
                    "group": "cursor",
                    "model": "composer-2.5",
                    "effort": "high",
                    "priority": 0,
                }
            ],
            "groups": {"cursor": ["cursor"]},
            "group_members": {"cursor": ["acct-c1"]},
        }
        lanes = {
            "stages": [{"name": "build", "placement_constraint": "any"}],
            "lanes": [
                {
                    "id": "cursor-cloud",
                    "agent": "cursor",
                    "account_lane": "cursor",
                    "placement": "cursor_cloud",
                    "priority": 0,
                    "key": "direct",
                    "status": "live",
                    "entry": "scripts/cloud/cursor-dispatch.sh",
                    "submit_point": "cursor_cloud_dispatch_invoked",
                    "reject_codes": [8, 64, 65, 66],
                    "probe": "fixture probe",
                    "source": "plan",
                }
            ],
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

    def _make_record(self, lane: str = "cursor-cloud", task_id: str = "impl-g1") -> exec_local.DispatchRecord:
        return exec_local.DispatchRecord(
            node_id=task_id,
            task_id=task_id,
            attempt_id=1,
            lane=lane,
            agent="cursor",
            model="composer-2.5",
            effort="high",
            account_handle="acct-c1",
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Goal: synthetic g1 task",
            node_type="implement",
            family="cursor",
            fence=1,
            branch=f"workro/{task_id}",
        )

    def _run_dispatch_capture_argv(
        self,
        *,
        lane: str,
        state_dir: Path,
        cursor_config: Optional[cursor_cloud._CursorDispatchConfig] = None,
    ) -> Tuple[exec_local.ExecutionResult, List[List[str]]]:
        if state_dir.exists():
            shutil.rmtree(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        captured: List[List[str]] = []

        def fake_runner(argv, cwd=None, env=None, timeout=None):
            captured.append(list(argv))
            return exec_local.CommandResult(
                0,
                "agent=bc_g1_01 branch=workro/impl-g1 url=https://cursor.example/agents/bc_g1_01\n",
                "",
            )

        res = cursor_cloud.execute_cursor_cloud(
            self._make_record(lane=lane),
            placement="cursor_cloud",
            ledger=Ledger(str(state_dir)),
            handover={"node": "impl-g1", "data_level": "normal"},
            config_dir=self.config_dir,
            runner=fake_runner,
            now=1700000000.0,
            _cursor_config=cursor_config,
        )
        return res, captured

    def test_config_loads_environments_map(self) -> None:
        max64 = "e" * 64
        mapping = {
            "cursor-cloud": "env-workro_1.0",
            "cursor_alt.2": max64,
        }
        self._write_local_exec(environments=mapping)
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
        self.assertIsNone(err)
        assert cfg is not None
        self.assertEqual(cfg["environments"], mapping)

    def test_config_missing_environments_is_empty(self) -> None:
        self._write_local_exec(environments="__OMIT__")
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
        self.assertIsNone(err)
        assert cfg is not None
        self.assertIn("environments", cfg)
        self.assertEqual(cfg["environments"], {})

        self._write_local_exec(environments={})
        cfg_empty, err_empty = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
        self.assertIsNone(err_empty)
        assert cfg_empty is not None
        self.assertEqual(cfg_empty["environments"], {})

    def test_config_rejects_bad_environment_name(self) -> None:
        bad_names: List[Any] = [
            "",
            "a" * 65,
            "env name",
            "env/slash",
            "-leading-dash",
            ".leading-dot",
            "env..two",
            "env\nline",
            "env:colon",
            "env\u00e9",
            123,
            None,
            ["env-1"],
            _SYNTH_SECRET,
        ]
        for bad in bad_names:
            with self.subTest(bad_name=bad):
                self._write_local_exec(environments={"cursor-cloud": bad})
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
                self.assertIsNone(cfg)
                self.assertEqual(err, "invalid_cursor_environment")

    def test_config_rejects_bad_lane_id(self) -> None:
        bad_lanes = [
            "",
            "l" * 65,
            "bad lane",
            "lane/slash",
            "-lane",
            ".lane",
            "lane..two",
            "lane:colon",
            "lane\u00e9",
            _SYNTH_SECRET,
        ]
        for bad in bad_lanes:
            with self.subTest(bad_lane=bad):
                self._write_local_exec(environments={bad: "env-ok"})
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
                self.assertIsNone(cfg)
                self.assertEqual(err, "invalid_cursor_environment")

    def test_config_rejects_non_object_environments(self) -> None:
        for bad in (None, ["env-1"], "env-1", 42, True):
            with self.subTest(bad_environments=bad):
                self._write_local_exec(environments=bad)
                cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
                self.assertIsNone(cfg)
                self.assertEqual(err, "invalid_cursor_environment")

    def test_dispatch_argv_mapped_and_unmapped_lanes(self) -> None:
        # Reuse the same state directory path across fresh runs so --prompt-file is identical.
        shared_state = self.root / "argv_state"

        # Baseline argv with no environments map at all.
        self._write_local_exec(environments="__OMIT__")
        base_res, base_calls = self._run_dispatch_capture_argv(lane="cursor-cloud", state_dir=shared_state)
        self.assertEqual((base_res.status, base_res.submitted), ("submitted", True), base_res.reason)
        self.assertEqual(len(base_calls), 1)
        base_argv = base_calls[0]
        self.assertNotIn("--environment", base_argv)

        # With an environments map: mapped lane appends --environment <name>.
        self._write_local_exec(environments={"cursor-cloud": "env-workro_1.2", "other-lane": "env-other"})
        mapped_res, mapped_calls = self._run_dispatch_capture_argv(lane="cursor-cloud", state_dir=shared_state)
        self.assertEqual((mapped_res.status, mapped_res.submitted), ("submitted", True), mapped_res.reason)
        self.assertEqual(len(mapped_calls), 1)
        self.assertEqual(mapped_calls[0], base_argv + ["--environment", "env-workro_1.2"])

        # With an environments map that excludes cursor-cloud: argv is byte-identical to base argv.
        self._write_local_exec(environments={"other-lane": "env-other"})
        unmapped_res, unmapped_calls = self._run_dispatch_capture_argv(lane="cursor-cloud", state_dir=shared_state)
        self.assertEqual((unmapped_res.status, unmapped_res.submitted), ("submitted", True), unmapped_res.reason)
        self.assertEqual(len(unmapped_calls), 1)
        self.assertEqual(unmapped_calls[0], base_argv)

    def test_dispatch_secret_in_argv_covers_environment_name(self) -> None:
        self._write_local_exec(environments="__OMIT__")
        cfg, err = cursor_cloud.load_cursor_cloud_config(self.config_dir, state_dir=self.state)
        self.assertIsNone(err)
        assert cfg is not None
        crafted = dict(cfg)
        crafted["environments"] = {"cursor-cloud": _SYNTH_SECRET}
        injected = cursor_cloud._CursorDispatchConfig(crafted, None, None)

        res, calls = self._run_dispatch_capture_argv(
            lane="cursor-cloud",
            state_dir=self.root / "secret_argv_state",
            cursor_config=injected,
        )
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "secret_in_argv"))
        self.assertEqual(calls, [])


class CursorDispatchScriptEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-g1-script-")
        self.root = Path(os.path.realpath(self._td.name))
        self.home = self.root / "home"
        self.tmpdir = self.root / "tmp"
        self.bin_dir = self.root / "bin"
        self.refs = self.root / "refs"
        for d in (self.home, self.tmpdir, self.bin_dir, self.refs):
            d.mkdir()

        for tool in _SAFE_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, self.bin_dir / tool)
        self.trap_log = self.root / "blocked.log"
        for blocked in _BLOCKED_TOOLS:
            stub = self.bin_dir / blocked
            stub.write_text(
                f"#!/bin/sh\nprintf '%s\\n' '{blocked}' >> '{self.trap_log}'\nexit {_TRAP_EXIT}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

        fake_git = self.bin_dir / "git"
        fake_git.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = ls-remote ]; then\n"
            "  printf 'ref: refs/heads/main\\tHEAD\\n'\n"
            "  printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\trefs/heads/main\\n'\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o755)

        self.bash_bin = str(self.bin_dir / "bash")
        self.key_file = self.root / "cursor.key"
        self.key_file.write_text(_SYNTH_KEY + "\n", encoding="utf-8")
        self.key_file.chmod(0o600)
        self.policy_file = self.root / "policy.json"
        self.policy_file.write_text('{"owner/name": {"local_only": false}}\n', encoding="utf-8")
        self.lane_file = self.root / "lane.md"
        self.lane_file.write_text("|owner/name|\n", encoding="utf-8")
        self.prompt_file = self.root / "task.md"
        self.prompt_file.write_text(_TASK_BODY, encoding="utf-8")
        self.server: Optional[_CaptureServer] = None

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.close()
        self._td.cleanup()

    def _env(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        env = {
            "HOME": str(self.home),
            "TMPDIR": str(self.tmpdir),
            "PATH": str(self.bin_dir),
            "LC_ALL": "C",
            "WORKRO_CURSOR_API_KEY_FILE": str(self.key_file),
            "WORKRO_REPO_POLICY": str(self.policy_file),
            "WORKRO_CLOUD_LANE_FILE": str(self.lane_file),
        }
        if extra:
            env.update(extra)
        return env

    def _run_script(
        self,
        script: Path,
        extra_args: Tuple[str, ...] = (),
        extra_env: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess:
        cmd = [
            self.bash_bin,
            str(script),
            "--repo",
            "owner/name",
            "--task",
            "t1",
            "--prompt-file",
            str(self.prompt_file),
            "--model",
            "composer-1",
            "--refs-dir",
            str(self.refs),
            *extra_args,
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(self.root),
            env=self._env(extra_env),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc.returncode, _TRAP_EXIT, proc.stderr)
        invoked = self.trap_log.read_text(encoding="utf-8") if self.trap_log.exists() else ""
        self.assertEqual(invoked, "", f"blocked tool invoked: {invoked!r}")
        return proc

    def _make_fake_api_script(self, port: int) -> Path:
        layout = self.root / "layout"
        cloud = layout / "scripts" / "cloud"
        lib = layout / "scripts" / "lib"
        legion = layout / "scripts" / "legion"
        for d in (cloud, lib, legion):
            d.mkdir(parents=True, exist_ok=True)
        text = CURSOR_DISPATCH.read_text(encoding="utf-8")
        text = text.replace('C_API_BASE="https://api.cursor.com"', f'C_API_BASE="http://127.0.0.1:{port}"', 1)
        text = text.replace('C_API_SCHEME="https"', 'C_API_SCHEME="http"', 1)
        text = text.replace('C_API_HOST="api.cursor.com"', 'C_API_HOST="127.0.0.1"', 1)
        script = cloud / "cursor-dispatch.sh"
        script.write_text(text, encoding="utf-8")
        script.chmod(0o755)
        shutil.copyfile(PROMPT_TAIL, cloud / "prompt-tail.md")
        os.symlink(EGRESS_GATE, lib / "egress-gate.sh")
        os.symlink(POLICY_SH, legion / "policy.sh")
        return script

    def _expected_base_prompt_text(self, task: str = "t1") -> str:
        script_text = CURSOR_DISPATCH.read_text(encoding="utf-8")
        m = re.search(r"read -r -d '' PREAMBLE <<'EOT'\n(.*?)EOT", script_text, re.S)
        self.assertIsNotNone(m, "PREAMBLE block not found in cursor-dispatch.sh")
        assert m is not None
        preamble = m.group(1).replace("@TASK@", task).rstrip("\n")
        tail = PROMPT_TAIL.read_text(encoding="utf-8")
        return preamble + "\n\n---\n\n" + _TASK_BODY.rstrip("\n") + "\n\n" + tail

    def _expected_base_body_bytes(self, *, base: Optional[str] = None, task: str = "t1") -> bytes:
        source: Dict[str, Any] = {"repository": "https://github.com/owner/name"}
        if base is not None:
            source["ref"] = base
        body = {
            "prompt": {"text": self._expected_base_prompt_text(task=task)},
            "model": "composer-1",
            "source": source,
            "target": {"branchName": f"workro/{task}", "autoCreatePr": False},
        }
        return json.dumps(body, ensure_ascii=False).encode("utf-8")

    def test_script_dry_run_and_api_body_with_and_without_environment(self) -> None:
        # Dry-run without --environment (and ignore any ambient _CD_ENVIRONMENT in parent env)
        # must match the exact base body byte-for-byte.
        base_proc = self._run_script(
            CURSOR_DISPATCH,
            extra_args=("--dry-run",),
            extra_env={"_CD_ENVIRONMENT": "spoofed-env"},
        )
        self.assertEqual(base_proc.returncode, 0, base_proc.stderr)
        expected_base_raw = self._expected_base_body_bytes()
        self.assertEqual(base_proc.stdout.rstrip("\n").encode("utf-8"), expected_base_raw)
        base_body = json.loads(base_proc.stdout)
        self.assertNotIn("environmentName", base_body["source"])

        # Dry-run with --environment (no --base) sends environmentName-only source and prepends
        # one fixed default-branch instruction line before the existing preamble.
        env_proc = self._run_script(
            CURSOR_DISPATCH,
            extra_args=("--environment", "env-workro_1.2", "--dry-run"),
        )
        self.assertEqual(env_proc.returncode, 0, env_proc.stderr)
        env_body = json.loads(env_proc.stdout)
        self.assertEqual(env_body["source"], {"environmentName": "env-workro_1.2"})
        for forbidden_key in ("repository", "ref", "prUrl", "inferRepository", "usePrivateWorker"):
            self.assertNotIn(forbidden_key, env_body["source"])
        self.assertEqual(env_body["model"], "composer-1")
        self.assertEqual(env_body["target"], {"branchName": "workro/t1", "autoCreatePr": False})
        env_first_line, sep, env_rest = env_body["prompt"]["text"].partition("\n\n")
        self.assertEqual(sep, "\n\n")
        self.assertNotIn("\n", env_first_line)
        self.assertIn("默认分支", env_first_line)
        self.assertIn("workro/t1", env_first_line)
        self.assertEqual(env_rest, base_body["prompt"]["text"])

        # Fake-API HTTP harness: verify actual POST path and request bodies sent to /v0/agents.
        self.server = _CaptureServer()
        api_script = self._make_fake_api_script(self.server.port)

        api_base = self._run_script(api_script)
        self.assertEqual(api_base.returncode, 0, api_base.stderr)
        api_env = self._run_script(api_script, extra_args=("--environment", "env-workro_1.2"))
        self.assertEqual(api_env.returncode, 0, api_env.stderr)

        self.assertEqual(self.server.captured_paths, ["/v0/agents", "/v0/agents"])
        self.assertEqual(len(self.server.captured), 2)
        self.assertEqual(self.server.captured[0], expected_base_raw)
        self.assertEqual(self.server.captured[1], env_proc.stdout.rstrip("\n").encode("utf-8"))

    def test_script_environment_with_base_and_without_environment_exact_base(self) -> None:
        self.server = _CaptureServer()
        api_script = self._make_fake_api_script(self.server.port)

        base_ref = "0123456789abcdef0123456789abcdef01234567"
        env_proc = self._run_script(
            api_script,
            extra_args=("--environment", "env-workro_1.2", "--base", base_ref),
        )
        self.assertEqual(env_proc.returncode, 0, env_proc.stderr)

        no_env_proc = self._run_script(
            api_script,
            extra_args=("--base", base_ref),
        )
        self.assertEqual(no_env_proc.returncode, 0, no_env_proc.stderr)

        self.assertEqual(self.server.captured_paths, ["/v0/agents", "/v0/agents"])
        self.assertEqual(len(self.server.captured), 2)

        # With --environment and --base: source has only environmentName, target keeps branchName
        # and autoCreatePr=False, and prompt.text starts with the fixed base instruction naming --base.
        env_body = json.loads(self.server.captured[0].decode("utf-8"))
        self.assertEqual(env_body["source"], {"environmentName": "env-workro_1.2"})
        self.assertNotIn("repository", env_body["source"])
        self.assertNotIn("ref", env_body["source"])
        self.assertNotIn("prUrl", env_body["source"])
        self.assertEqual(env_body["target"], {"branchName": "workro/t1", "autoCreatePr": False})
        first_line, sep, rest = env_body["prompt"]["text"].partition("\n\n")
        self.assertEqual(sep, "\n\n")
        self.assertNotIn("\n", first_line)
        self.assertIn("origin", first_line)
        self.assertIn(base_ref, first_line)
        self.assertIn("workro/t1", first_line)
        self.assertTrue(rest.startswith("【云端执行者固定约束"))
        self.assertEqual(rest, self._expected_base_prompt_text())

        # Without --environment (with --base): exact base request body byte-for-byte.
        expected_base_with_ref = self._expected_base_body_bytes(base=base_ref)
        self.assertEqual(self.server.captured[1], expected_base_with_ref)

    def test_script_non_2xx_prints_body_redacts_secrets_and_truncates(self) -> None:
        self.server = _CaptureServer()
        api_script = self._make_fake_api_script(self.server.port)
        key_b64 = base64.b64encode((_SYNTH_KEY + ":").encode("utf-8")).decode("ascii")

        # 1. JSON error.message on HTTP 400 prints message and keeps exit 5.
        self.server.set_response(
            400,
            json.dumps({"error": {"code": "bad_request", "message": "environment not found"}}).encode("utf-8"),
        )
        p_msg = self._run_script(api_script, extra_args=("--environment", "env-missing"))
        self.assertEqual(p_msg.returncode, 5, p_msg.stderr)
        self.assertIn("environment not found", p_msg.stderr)
        self.assertEqual(p_msg.stderr.strip().splitlines()[-1], "接口返回 HTTP 400 bad_request")

        # 2. JSON string error and non-JSON raw body both print on HTTP 400 (exit 5).
        self.server.set_response(400, json.dumps({"error": "plain string error"}).encode("utf-8"))
        p_str = self._run_script(api_script)
        self.assertEqual(p_str.returncode, 5, p_str.stderr)
        self.assertIn("plain string error", p_str.stderr)

        self.server.set_response(400, b"raw plain text error body")
        p_raw = self._run_script(api_script)
        self.assertEqual(p_raw.returncode, 5, p_raw.stderr)
        self.assertIn("raw plain text error body", p_raw.stderr)
        self.assertEqual(p_raw.stderr.strip().splitlines()[-1], "接口返回 HTTP 400 unknown")

        # 3. Secret-shaped token, local key, Basic encoding, and secret crossing/after char 300
        #    print the fixed redacted marker instead and never echo the secret.
        secret_cases = (
            ("secret_shape", f"bad credential {_SYNTH_SECRET} rejected", _SYNTH_SECRET),
            ("local_key", f"echoed {_SYNTH_KEY} here", _SYNTH_KEY),
            ("basic_key", f"auth Basic {key_b64} failed", key_b64),
            ("secret_crossing_300", ("a" * 295) + " " + _SYNTH_SECRET, _SYNTH_SECRET),
            ("secret_after_300", ("b" * 320) + " " + _SYNTH_SECRET, _SYNTH_SECRET),
        )
        for label, secret_msg, forbidden in secret_cases:
            with self.subTest(secret_case=label):
                self.server.set_response(
                    400,
                    json.dumps({"error": {"code": "bad_request", "message": secret_msg}}).encode("utf-8"),
                )
                p_sec = self._run_script(api_script)
                self.assertEqual(p_sec.returncode, 5, p_sec.stderr)
                self.assertIn("[REDACTED]", p_sec.stderr)
                self.assertNotIn(forbidden, p_sec.stderr)
                self.assertNotIn(forbidden, p_sec.stdout)
                if label == "secret_crossing_300":
                    self.assertNotIn("sk-", p_sec.stderr)

        # 4. A 2000-character message is cut to at most 300 characters.
        long_msg = "m" * 2000
        self.server.set_response(
            400,
            json.dumps({"error": {"code": "bad_request", "message": long_msg}}).encode("utf-8"),
        )
        p_long = self._run_script(api_script)
        self.assertEqual(p_long.returncode, 5, p_long.stderr)
        self.assertIn("m" * 300, p_long.stderr)
        self.assertNotIn("m" * 301, p_long.stderr)

        # 5. Other non-2xx exit codes stay unchanged while still printing the message.
        for http_status, exp_rc, code_tok, body_msg in (
            (401, 4, "unauthorized", "token invalid"),
            (429, 8, "rate_limit_exceeded", "retry later"),
            (402, 3, "billing_required", "plan limit reached"),
            (500, 5, "internal_error", "upstream boom"),
        ):
            with self.subTest(http_status=http_status):
                self.server.set_response(
                    http_status,
                    json.dumps({"error": {"code": code_tok, "message": body_msg}}).encode("utf-8"),
                )
                p_other = self._run_script(api_script)
                self.assertEqual(p_other.returncode, exp_rc, p_other.stderr)
                self.assertIn(body_msg, p_other.stderr)

    def test_script_bad_environment_value_exits_64(self) -> None:
        # Positive control so this test fails at base where --environment is unknown.
        ok_proc = self._run_script(
            CURSOR_DISPATCH,
            extra_args=("--environment", "env-ok_1.0", "--dry-run"),
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

        bad_values = (
            "",
            "e" * 65,
            "bad space",
            "bad/slash",
            "-flag",
            ".dot",
            "env..two",
            "bad\nline",
            "bad:colon",
            "env\u00e9",
        )
        for bad in bad_values:
            with self.subTest(bad_value=bad):
                proc = self._run_script(
                    CURSOR_DISPATCH,
                    extra_args=("--environment", bad, "--dry-run"),
                )
                self.assertEqual(proc.returncode, 64, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("用法：", proc.stderr)

        # Missing argument after --environment also exits 64.
        missing_arg = self._run_script(CURSOR_DISPATCH, extra_args=("--dry-run", "--environment"))
        self.assertEqual(missing_arg.returncode, 64, missing_arg.stderr)
        self.assertEqual(missing_arg.stdout, "")

    def test_script_secret_environment_exits_65(self) -> None:
        for secret_val in (_SYNTH_SECRET, _SYNTH_KEY):
            with self.subTest(kind=("local_key" if secret_val == _SYNTH_KEY else "secret_shape")):
                proc = self._run_script(
                    CURSOR_DISPATCH,
                    extra_args=("--environment", secret_val, "--dry-run"),
                )
                self.assertEqual(proc.returncode, 65, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn(_SYNTH_KEY, proc.stderr)


if __name__ == "__main__":
    unittest.main()
