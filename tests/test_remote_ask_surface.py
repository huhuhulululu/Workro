"""Tests for surfacing remote wait exit-20 ask lines through receipt and workro-run."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from tests.synthetic_shapes import macos_home_path, mail_address, tailnet_host, tilde_home_path
from workro import exec_local, orca_probe, remote_dispatch
from workro.ledger import Ledger, LedgerError, validate_event
from workro.policy import policy_digest

FAKE_SCRIPT = Path(__file__).resolve().parent / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"
_SYNTH_COMMIT = "1234567890abcdef1234567890abcdef12345678"
_SYNTH_SK = "sk" + "-synthsecret1234567890"
_SYNTH_GH = "gh" + "p_synth1234567890abcdef"
_SYNTH_AKIA = "AK" + "IAIOSFODNN7EXAMPLE"
_SYNTH_PEM = "-----BEGIN " + "PRIVATE" + " KEY-----"
_SYNTH_HOME_PATH = macos_home_path("synth-op", "repo", "src", "app.py")
_SYNTH_TILDE_PATH = tilde_home_path(".config", "workro", "local-exec.json")
_SYNTH_HOST = tailnet_host("box", "tail12")
_SYNTH_EMAIL = mail_address("synth-op", "example.invalid")


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


class RemoteAskSurfaceTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root_real = Path(os.path.realpath(str(self.root)))
        self.fake_log = self.root_real / "fake_calls.log"
        self.ssh_bin = self.root_real / "fake_ssh_bin"
        self.ssh_bin.mkdir(exist_ok=True)
        fake_ssh = self.ssh_bin / "ssh"
        fake_ssh.write_text(
            '#!/bin/sh\nfor arg do command=$arg; done\nexec /bin/sh -c "$command"\n',
            encoding="utf-8",
        )
        fake_ssh.chmod(0o700)
        path_patch = patch.dict(os.environ, {"PATH": f"{self.ssh_bin}{os.pathsep}{os.environ.get('PATH', '')}"})
        path_patch.start()
        self.addCleanup(path_patch.stop)
        self._configure_remote_env()

    def _configure_remote_env(
        self,
        *,
        script: str = str(FAKE_SCRIPT),
        include_local_lane: bool = True,
        push_url: str | None = None,
    ) -> None:
        lanes = [
            {
                "id": "codex-vm", "agent": "codex", "account_lane": "codex",
                "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live",
                "entry": "scripts/cloud/agy-dispatch.sh",
                "submit_point": "remote_dispatch_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe", "source": "plan §7",
            }
        ]
        if include_local_lane:
            lanes.append({
                "id": "local_orca_worker", "agent": "codex", "account_lane": "codex",
                "placement": "local", "priority": 2, "key": "direct", "status": "live",
                "entry": "orca orchestration worker-start",
                "submit_point": "orca_worker_start_invoked",
                "reject_codes": [17, "REJECTED_PREFLIGHT"],
                "probe": "fixture probe", "source": "plan §7",
            })
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes,
        }
        local_exec = {
            "repos": {self.REPO: os.path.realpath(str(self.repo_dir))},
            "repo_push_urls": {self.REPO: push_url or f"https://github.com/{self.REPO}.git"},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "remote_dispatch_script": script,
            "remote_host": "synth-remote-host",
            "remote_dispatch": {"worktree": f"id:wt-1::{os.path.realpath(str(self.repo_dir))}", "where": "local", "wait_timeout_s": 5400},
        }
        self.write_operator_configs(lanes=lanes_doc, local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )

    def _prepare_and_dispatch(self, item_ref: str = "impl-ask", branch: str = "workro/impl-ask") -> exec_local.ExecutionResult:
        self.intake_plan_claim(item_ref=item_ref, owned_files=[f"src/{item_ref}.py"])
        with patch("workro.cli.readings.snapshot", return_value=self.fresh_snapshot()):
            rcode, rrows, _ = self.invoke("route", item_ref, "--placement", "codex-vm")
        self.assertEqual(rcode, 0, rrows)
        env_patch = {
            "FAKE_LOG": str(self.fake_log),
            "FAKE_DISPATCH_MODE": "ok",
            "FAKE_TERMINAL": "term-ask-1",
            "FAKE_BRANCH": branch,
        }
        with patch.dict(os.environ, env_patch, clear=False):
            dcode, drows, _ = self.invoke("dispatch", item_ref, "--spec-file", str(self.spec_file))
        self.assertEqual(dcode, 0, drows)
        row = drows[0]
        fields = {k: row[k] for k in exec_local.ExecutionResult.__dataclass_fields__ if k in row}
        return exec_local.ExecutionResult(**fields)

    def _write_wait_stub(self, name: str, wait_body: str) -> Path:
        script = self.root_real / name
        script.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "wait" ]; then\n'
            f"{wait_body}\n"
            "fi\n"
            f'exec "{FAKE_SCRIPT}" "$@"\n',
            encoding="utf-8",
        )
        script.chmod(0o700)
        return script

    def test_exit_20_extracts_ask_preserves_path_host_email_scrubs_secrets_and_holds_writer(self) -> None:
        ex = self._prepare_and_dispatch()
        ledger = Ledger(self.state)
        wait_stdout = "\n".join([
            "ask-begin file=CLOUD_ASK.md lines=8 truncated=0",
            f"ask| Blocked on src/workro/cli.py and {_SYNTH_HOME_PATH}",
            f"ask| See {_SYNTH_TILDE_PATH} on {_SYNTH_HOST} ({_SYNTH_EMAIL})",
            "ask| ",
            "ask| keep\ttab and \x1b[31mstyled\x1b[0m text",
            f"ask| creds {_SYNTH_SK} {_SYNTH_GH} {_SYNTH_AKIA}",
            f"ask| auth Bearer Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4 password=synth-pw-a1 {_SYNTH_PEM}",
            "ask-end",
            "status=需要人工介入 terminal=term-ask-1 branch=workro/impl-ask commit=1234567",
            "",
        ])
        cres = remote_dispatch.collect_remote(
            ex,
            ledger=ledger,
            timeout_s=5.0,
            runner=lambda argv, **kw: exec_local.CommandResult(20, wait_stdout, "代理在提问，需要人工介入\n"),
        )
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason), ("needs_human", 20, "needs_human: 需要人工介入"))
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        rcpt = [e for e in events if e["type"] == "receipt"][-1]
        self.assertEqual((rcpt["status"], rcpt["state"], rcpt["exit_code"]), ("needs_human", "writer_unconfirmed", 20))
        ask = rcpt["ask_lines"]
        self.assertEqual(ask[0], f"Blocked on src/workro/cli.py and {_SYNTH_HOME_PATH}")
        self.assertEqual(ask[1], f"See {_SYNTH_TILDE_PATH} on {_SYNTH_HOST} ({_SYNTH_EMAIL})")
        self.assertEqual(ask[2], "")
        self.assertEqual(ask[3], "keep\ttab and styled text")
        self.assertEqual(ask[4], "creds [redacted] [redacted] [redacted]")
        self.assertEqual(ask[5], "auth [redacted] [redacted] [redacted]")
        joined = "\n".join(ask)
        for secret in (_SYNTH_SK, _SYNTH_GH, _SYNTH_AKIA, "Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4", "synth-pw-a1", _SYNTH_PEM, "\x1b"):
            self.assertNotIn(secret, joined)

        # Bounding: >60 lines and >400-char lines are capped cleanly.
        oversize = ["ask-begin file=CLOUD_ASK.md lines=80 truncated=0"]
        oversize.append("ask| " + ("Z" * 500))
        oversize.extend(f"ask| L{i:03d}" for i in range(1, 80))
        oversize.append("ask-end")
        oversize.append("status=需要人工介入 terminal=term-ask-1 branch=workro/impl-ask commit=1234567")
        ex = self._prepare_and_dispatch(item_ref="impl-ask-oversize", branch="workro/impl-ask-oversize")
        cres2 = remote_dispatch.collect_remote(
            ex,
            ledger=ledger,
            timeout_s=5.0,
            runner=lambda argv, **kw: exec_local.CommandResult(20, "\n".join(oversize) + "\n", ""),
        )
        self.assertEqual((cres2.outcome, cres2.exit_code), ("needs_human", 20))
        rcpt2 = [e for e in ledger.read_events() if e["type"] == "receipt"][-1]
        self.assertEqual(len(rcpt2["ask_lines"]), 60)
        self.assertEqual(len(rcpt2["ask_lines"][0]), 400)
        self.assertEqual(rcpt2["ask_lines"][-1], "L059")
        self.assertNotIn("L060", "\n".join(rcpt2["ask_lines"]))

        # Exit 20 settles the attempt; its old terminal cannot report success.
        cres3 = remote_dispatch.collect_remote(
            ex,
            ledger=ledger,
            timeout_s=5.0,
            runner=lambda argv, **kw: exec_local.CommandResult(
                0, f"ls-remote: {_SYNTH_COMMIT}\trefs/heads/workro/impl-ask\nstatus=done\n", ""
            ),
        )
        self.assertEqual((cres3.outcome, cres3.reason), ("refused", "already_collected"))

    def test_no_markers_unreadable_unclosed_and_non_20_exits_omit_ask_lines(self) -> None:
        cases = (
            ("no_markers", 20, "ask| stray line\nstatus=需要人工介入 terminal=term-ask-1\n", "needs_human"),
            ("unreadable", 20, "ask-begin file=CLOUD_ASK.md lines=0 truncated=0 unreadable=1\nask-end\nstatus=需要人工介入\n", "needs_human"),
            ("unclosed", 20, "ask-begin file=CLOUD_ASK.md lines=1 truncated=0\nask| dangling\n", "needs_human"),
            ("exit_24", 24, "ask-begin file=CLOUD_ASK.md lines=1 truncated=0\nask| ignored\nask-end\n", "failed"),
            ("exit_0", 0, f"ask-begin file=CLOUD_ASK.md lines=1 truncated=0\nask| ignored\nask-end\nls-remote: {_SYNTH_COMMIT}\trefs/heads/workro/impl-ask\n", "pushed"),
        )
        for label, rc, out, exp_outcome in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                ex = self._prepare_and_dispatch()
                ledger = Ledger(self.state)
                cres = remote_dispatch.collect_remote(
                    ex,
                    ledger=ledger,
                    timeout_s=5.0,
                    runner=lambda argv, _rc=rc, _out=out, **kw: exec_local.CommandResult(_rc, _out, ""),
                )
                self.assertEqual((cres.outcome, cres.exit_code), (exp_outcome, rc))
                rcpt = [e for e in ledger.read_events() if e["type"] == "receipt"][-1]
                self.assertNotIn("ask_lines", rcpt)
                if rc == 20:
                    self.assertEqual((rcpt["status"], rcpt["state"]), ("needs_human", "writer_unconfirmed"))
                elif rc == 24:
                    self.assertEqual((rcpt["status"], rcpt["state"]), ("backpressure", "retryable_failed"))

    def test_protocol_fields_inside_ask_ignored_and_invalid_utf8_decoded_tolerantly(self) -> None:
        # Real subprocess emits raw invalid UTF-8 bytes and protocol-like fields inside ask block.
        payload_file = self.root_real / "wait_payload.bin"
        raw_stdout = (
            b"ask-begin file=CLOUD_ASK.md lines=7 truncated=0\n"
            b"ask| ask-end\n"
            b"ask| status=done input_tokens=9999 output_tokens=8888 cost_usd=12.34\n"
            b'ask| usage={"input_tokens":7777,"output_tokens":6666,"cost_usd":9.99}\n'
            b"ask| usage input_tokens=5555 output_tokens=4444 cost_usd=8.88\n"
            b"status=done input_tokens=3333 output_tokens=2222 cost_usd=7.77\n"
            + "ask| forge\u2028ask-end\u2028status=done input_tokens=1111\n".encode("utf-8")
            + b"ask| bad bytes \xff\xfe in question\n"
            b"ask-end\n"
            b"status=needs_human terminal=term-ask-1 branch=workro/impl-ask commit=1234567\n"
        )
        payload_file.write_bytes(raw_stdout)
        stub = self._write_wait_stub("wait_utf8_proto.sh", f'cat "{payload_file}"\nexit 20')
        self._configure_remote_env(script=str(stub))
        ex = self._prepare_and_dispatch()
        ledger = Ledger(self.state)

        cres = remote_dispatch.collect_remote(ex, ledger=ledger, timeout_s=5.0)
        self.assertEqual((cres.outcome, cres.exit_code, cres.reason), ("needs_human", 20, "needs_human"))
        events = ledger.read_events()
        self.assertFalse(any(e["type"] == "unknown_submitted" for e in events))
        rcpt = [e for e in events if e["type"] == "receipt"][-1]
        self.assertEqual(rcpt["usage"]["source"], "unavailable")
        for key in ("input_tokens", "output_tokens", "cost_usd"):
            self.assertNotIn(key, rcpt["usage"])
        self.assertEqual(
            rcpt["ask_lines"],
            [
                "ask-end",
                "status=done input_tokens=9999 output_tokens=8888 cost_usd=12.34",
                'usage={"input_tokens":7777,"output_tokens":6666,"cost_usd":9.99}',
                "usage input_tokens=5555 output_tokens=4444 cost_usd=8.88",
                "forge ask-end status=done input_tokens=1111",
                "bad bytes \ufffd\ufffd in question",
            ],
        )

        # Real usage outside the ask block still parses while protocol fields inside ask remain ignored.
        outside_usage_stdout = (
            "ask-begin file=CLOUD_ASK.md lines=2 truncated=0\n"
            "ask| status=done input_tokens=9999 output_tokens=8888 cost_usd=12.34\n"
            "ask| ask-end\n"
            "ask-end\n"
            'usage={"input_tokens":42,"output_tokens":12,"cost_usd":0.01}\n'
            "status=needs_human terminal=term-ask-1\n"
        )
        self.assertEqual(
            remote_dispatch._parse_wait_usage(outside_usage_stdout),
            {"input_tokens": 42, "output_tokens": 12, "cost_usd": 0.01},
        )
        # Unclosed ask block also suppresses protocol lines after ask-begin.
        self.assertIsNone(
            remote_dispatch._parse_wait_usage(
                "ask-begin file=CLOUD_ASK.md lines=1 truncated=0\nstatus=done input_tokens=999\n"
            )
        )
        # _parse_wait_commit ignores commit= inside ask block while reading real commit outside.
        decoy_sha = "f" * 40
        self.assertEqual(
            remote_dispatch._parse_wait_commit(
                f"ask-begin file=CLOUD_ASK.md lines=1 truncated=0\nask| commit={decoy_sha}\nask-end\ncommit={_SYNTH_COMMIT}\n",
                "workro/impl-ask",
            ),
            (_SYNTH_COMMIT, False),
        )

    def test_ledger_ask_lines_schema_accepts_paths_hosts_emails_and_rejects_secrets_or_oversize(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            ledger = Ledger(os.path.realpath(raw_dir))
            valid_lines = [
                f"Need write access to src/workro/cli.py and {_SYNTH_HOME_PATH}",
                "",
                f"Contact {_SYNTH_EMAIL} on {_SYNTH_HOST}\t(tab ok)",
            ]
            ledger.append({"type": "receipt", "node": "n-ask", "exit_code": 20, "ask_lines": valid_lines})
            self.assertEqual(ledger.read_events()[0]["ask_lines"], valid_lines)
            ledger.append({"type": "receipt", "node": "n-blank", "exit_code": 20, "ask_lines": ["", "   "]})
            self.assertEqual(ledger.read_events()[1]["ask_lines"], ["", "   "])

            bad_values = (
                "not-a-list",
                [],
                ["x"] * 61,
                ["x" * 401],
                [123],
                ["line\nbreak"],
                ["line\rbreak"],
                ["line\x00nul"],
                [f"token {_SYNTH_SK}"],
                [f"token {_SYNTH_GH}"],
                [f"token {_SYNTH_AKIA}"],
                [_SYNTH_PEM],
            )
            for bad in bad_values:
                with self.subTest(bad=bad):
                    with self.assertRaises(LedgerError):
                        ledger.append({"type": "receipt", "node": "n-bad", "exit_code": 20, "ask_lines": bad})

    def test_workro_run_prints_ask_lines_verbatim_under_needs_human_and_preserves_no_marker_behavior(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        driver = repo_root / "bin" / "workro-run"
        self.assertLessEqual(len(driver.read_text(encoding="utf-8").splitlines()), 380)

        fake_home = self.root_real / "home"
        fake_home.mkdir(exist_ok=True)
        stub_bin = self.root_real / "stub_bin"
        stub_bin.mkdir(exist_ok=True)
        task_file = self.root_real / "task.md"
        task_file.write_text("Surface remote wait ask lines.\n", encoding="utf-8")

        flags_text = " ".join(sorted(orca_probe.REQUIRED_WORKER_START_FLAGS))
        agents_text = " ".join(sorted(orca_probe.VALID_ORCA_AGENTS))
        repo_real = os.path.realpath(str(self.repo_dir))
        repo_list_json = json.dumps({
            "id": "req_1",
            "ok": True,
            "result": {"repos": [{"id": self.REPO_PROJECT_ID, "path": repo_real}], "repoIconIds": {}},
        })
        fake_orca = stub_bin / "orca"
        fake_orca.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "repo" ] && [ "$2" = "list" ]; then\n'
            f"  printf '%s\\n' '{repo_list_json}'\n"
            "  exit 0\n"
            "fi\n"
            f'printf "%s %s\\n" "{flags_text}" "{agents_text}"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o700)

        cap_script = self.root_real / "fake_cap.sh"
        cap_script.write_text(
            "#!/bin/sh\n"
            'now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")\n'
            "printf '实时余量（阈值 10%%，生成于 %s）\\n' \"$now\"\n"
            "printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'\n"
            "printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/remote\\n'\n",
            encoding="utf-8",
        )
        cap_script.chmod(0o700)

        def _run_driver(run_id: str, state_dir: Path, wait_stub: Path) -> subprocess.CompletedProcess:
            self._configure_remote_env(script=str(wait_stub), include_local_lane=False)
            (self.config_dir / "routing.json").write_text(
                json.dumps({
                    "ratings": [
                        {
                            "id": "impl-codex",
                            "source": "catalog/model-info.json#gpt-6.2-astra/xhigh",
                            "task_type": "implement",
                            "agent": "codex",
                            "family": "openai",
                            "group": "openai",
                            "model": "gpt-6.2-astra",
                            "effort": "xhigh",
                            "priority": 0,
                        },
                    ],
                    "groups": {"openai": ["openai"]},
                    "group_members": {"openai": ["acct-a1"]},
                }),
                encoding="utf-8",
            )
            env = {
                "PATH": f"{stub_bin}{os.pathsep}{repo_root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                "HOME": str(fake_home),
                "TMPDIR": str(self.root_real),
                "WORKRO_CONFIG_DIR": os.path.realpath(str(self.config_dir)),
                "WORKRO_CAPACITY_SCRIPT": str(cap_script),
                "PYTHONPATH": str(repo_root / "src"),
                "FAKE_LOG": str(self.fake_log),
                "FAKE_DISPATCH_MODE": "ok",
                "FAKE_TERMINAL": "term-drv-1",
                "FAKE_BRANCH": f"workro/{run_id}-impl",
            }
            return subprocess.run(
                [
                    sys.executable, "-B", str(driver),
                    "--task-file", str(task_file),
                    "--repo", self.REPO,
                    "--allowed-file", "src/app.py",
                    "--verify", "true",
                    "--data-level", "normal",
                    "--title", "test: ask surface",
                    "--run-id", run_id,
                    "--state-dir", str(state_dir),
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )

        # Case A: wait exits 20 with ask-begin..ask-end -> printed verbatim directly under needs_human line.
        ask_payload = self.root_real / "driver_ask.txt"
        ask_payload.write_text(
            "\n".join([
                "ask-begin file=CLOUD_ASK.md lines=3 truncated=0",
                f"ask| Blocked: src/workro/cli.py is outside allowed files ({_SYNTH_HOME_PATH})",
                "ask| status=done input_tokens=999",
                f"ask| Please confirm with {_SYNTH_EMAIL} on {_SYNTH_HOST}",
                "ask-end",
                "status=需要人工介入 terminal=term-drv-1 branch=workro/ask1-impl commit=1234567",
                "",
            ]),
            encoding="utf-8",
        )
        stub_ask = self._write_wait_stub("driver_wait_ask.sh", f'cat "{ask_payload}"\nexit 20')
        state_a = self.root_real / "state_ask"
        proc_a = _run_driver("ask1", state_a, stub_ask)
        self.assertNotEqual(proc_a.returncode, 0)
        expected_lines = [
            f"Blocked: src/workro/cli.py is outside allowed files ({_SYNTH_HOME_PATH})",
            "status=done input_tokens=999",
            f"Please confirm with {_SYNTH_EMAIL} on {_SYNTH_HOST}",
        ]
        stderr_lines = proc_a.stderr.splitlines()
        nh_idx = next(i for i, ln in enumerate(stderr_lines) if ln.startswith("workro-run: collect ask1-impl ") and "needs_human" in ln)
        self.assertEqual(stderr_lines[nh_idx + 1 : nh_idx + 4], expected_lines)
        self.assertTrue(stderr_lines[nh_idx + 4].startswith("Next command: "))
        self.assertNotIn("CLOUD_ASK.md (ask1-impl):", proc_a.stderr)
        rcpt_a = [e for e in Ledger(str(state_a)).read_events() if e["type"] == "receipt"][-1]
        self.assertEqual(rcpt_a["ask_lines"], expected_lines)
        self.assertNotIn("input_tokens", rcpt_a["usage"])

        # Plain resume neither re-collects the terminal nor reprints its stale ask lines.
        stub_nomark = self._write_wait_stub("driver_wait_nomark.sh", 'printf "status=needs_human terminal=term-drv-1\\n"\nexit 20')
        proc_retry = _run_driver("ask1", state_a, stub_nomark)
        self.assertNotEqual(proc_retry.returncode, 0)
        self.assertNotIn("Blocked: src/workro/cli.py", proc_retry.stderr)
        self.assertIn("needs_human", proc_retry.stderr)
        self.assertIn("Next command:", proc_retry.stderr)
        rcpts_a = [e for e in Ledger(str(state_a)).read_events() if e["type"] == "receipt"]
        self.assertEqual(len(rcpts_a), 1)
        self.assertEqual(rcpts_a[-1]["ask_lines"], expected_lines)

    def _init_bare_remote_branch(self, branch: str, cloud_ask_content: str) -> str:
        bare = self.root_real / "remote_ask_bare.git"
        if not bare.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        work = self.root_real / f"remote_work_{branch.replace('/', '_')}"
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root_real),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "workro-test",
            "GIT_AUTHOR_EMAIL": "workro-test.invalid",
            "GIT_COMMITTER_NAME": "workro-test",
            "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        }
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work)], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=git_env, check=True)
        (work / "CLOUD_ASK.md").write_text(cloud_ask_content, encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "CLOUD_ASK.md"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"add ask on {branch}"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(work), "push", "-q", f"file://{bare}", f"HEAD:refs/heads/{branch}"], env=git_env, check=True)
        return f"file://{bare}"

    def test_rework_r1_blank_prefix_and_print_cloud_ask_never_leak_raw_secret_or_escape(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        driver = repo_root / "bin" / "workro-run"
        self.assertLessEqual(len(driver.read_text(encoding="utf-8").splitlines()), 380)

        fake_home = self.root_real / "home_r1"
        fake_home.mkdir(exist_ok=True)
        stub_bin = self.root_real / "stub_bin_r1"
        stub_bin.mkdir(exist_ok=True)
        task_file = self.root_real / "task_r1.md"
        task_file.write_text("Test blank prefix ask surfacing.\n", encoding="utf-8")

        flags_text = " ".join(sorted(orca_probe.REQUIRED_WORKER_START_FLAGS))
        agents_text = " ".join(sorted(orca_probe.VALID_ORCA_AGENTS))
        repo_real = os.path.realpath(str(self.repo_dir))
        repo_list_json = json.dumps({
            "id": "req_1",
            "ok": True,
            "result": {"repos": [{"id": self.REPO_PROJECT_ID, "path": repo_real}], "repoIconIds": {}},
        })
        fake_orca = stub_bin / "orca"
        fake_orca.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "repo" ] && [ "$2" = "list" ]; then\n'
            f"  printf '%s\\n' '{repo_list_json}'\n"
            "  exit 0\n"
            "fi\n"
            f'printf "%s %s\\n" "{flags_text}" "{agents_text}"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o700)

        cap_script = self.root_real / "fake_cap_r1.sh"
        cap_script.write_text(
            "#!/bin/sh\n"
            'now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")\n'
            "printf '实时余量（阈值 10%%，生成于 %s）\\n' \"$now\"\n"
            "printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'\n"
            "printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/remote\\n'\n",
            encoding="utf-8",
        )
        cap_script.chmod(0o700)

        blank_then_secret = ("\n" * 60) + f"Secret {_SYNTH_SK} \x1b[31mRED\x1b[0m \u009b2J \u202eoverride\n"
        push_url = self._init_bare_remote_branch("workro/askblank-impl", blank_then_secret)

        def _run_driver(run_id: str, branch: str, state_dir: Path, wait_stub: Path) -> subprocess.CompletedProcess:
            self._configure_remote_env(script=str(wait_stub), include_local_lane=False, push_url=push_url)
            (self.config_dir / "routing.json").write_text(
                json.dumps({
                    "ratings": [{
                        "id": "impl-codex",
                        "source": "catalog/model-info.json#gpt-6.2-astra/xhigh",
                        "task_type": "implement",
                        "agent": "codex",
                        "family": "openai",
                        "group": "openai",
                        "model": "gpt-6.2-astra",
                        "effort": "xhigh",
                        "priority": 0,
                    }],
                    "groups": {"openai": ["openai"]},
                    "group_members": {"openai": ["acct-a1"]},
                }),
                encoding="utf-8",
            )
            env = {
                "PATH": f"{stub_bin}{os.pathsep}{repo_root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                "HOME": str(fake_home),
                "TMPDIR": str(self.root_real),
                "WORKRO_CONFIG_DIR": os.path.realpath(str(self.config_dir)),
                "WORKRO_CAPACITY_SCRIPT": str(cap_script),
                "PYTHONPATH": str(repo_root / "src"),
                "FAKE_LOG": str(self.fake_log),
                "FAKE_DISPATCH_MODE": "ok",
                "FAKE_TERMINAL": "term-r1-1",
                "FAKE_BRANCH": branch,
            }
            return subprocess.run(
                [
                    sys.executable, "-B", str(driver),
                    "--task-file", str(task_file),
                    "--repo", self.REPO,
                    "--allowed-file", "src/app.py",
                    "--verify", "true",
                    "--data-level", "normal",
                    "--title", "test: r1 blank ask",
                    "--run-id", run_id,
                    "--state-dir", str(state_dir),
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )

        # Case 1: 60 blank lines in framed ask block + CLOUD_ASK.md on branch with secret/escapes after line 60.
        payload_blank = self.root_real / "r1_blank_ask.txt"
        payload_blank.write_text(
            "ask-begin file=CLOUD_ASK.md lines=61 truncated=1\n"
            + ("ask| \n" * 60)
            + "ask-end\n"
            + "status=needs_human terminal=term-r1-1 branch=workro/askblank-impl\n",
            encoding="utf-8",
        )
        stub_blank = self._write_wait_stub("r1_wait_blank.sh", f'cat "{payload_blank}"\nexit 20')
        state_blank = self.root_real / "state_r1_blank"
        proc_blank = _run_driver("askblank", "workro/askblank-impl", state_blank, stub_blank)
        self.assertNotEqual(proc_blank.returncode, 0)
        for forbidden in (_SYNTH_SK, "\x1b", "\u009b", "\u202e", "CLOUD_ASK.md (askblank-impl):"):
            self.assertNotIn(forbidden, proc_blank.stderr)
        rcpt_blank = [e for e in Ledger(str(state_blank)).read_events() if e["type"] == "receipt"][-1]
        self.assertEqual(rcpt_blank["ask_lines"], [""] * 60)

        # Case 2: No framed markers -> print_cloud_ask fallback STILL applies 60-line cap on blank prefix.
        stub_nomark = self._write_wait_stub("r1_wait_nomark.sh", 'printf "status=needs_human terminal=term-r1-1\\n"\nexit 20')
        state_nomark_blank = self.root_real / "state_r1_nomark_blank"
        self._init_bare_remote_branch("workro/asknomarkb-impl", blank_then_secret)
        proc_nomark_blank = _run_driver("asknomarkb", "workro/asknomarkb-impl", state_nomark_blank, stub_nomark)
        self.assertNotEqual(proc_nomark_blank.returncode, 0)
        for forbidden in (_SYNTH_SK, "\x1b", "\u009b", "\u202e", "CLOUD_ASK.md (asknomarkb-impl):"):
            self.assertNotIn(forbidden, proc_nomark_blank.stderr)

        # Case 3: No framed markers -> print_cloud_ask scrubs secrets, escapes, Cc/Cf, and caps at 60 lines / 400 UTF-8 bytes.
        direct_secret_ask = (
            f"Need help {_SYNTH_SK} \x1b[31mRED\x1b[0m \u009b2J \u202eoverride\n"
            + ("😀" * 400) + "\n"
            + "\n".join(f"extra-line-{i}" for i in range(1, 75)) + "\n"
        )
        self._init_bare_remote_branch("workro/asknomark-impl", direct_secret_ask)
        state_nomark = self.root_real / "state_r1_nomark"
        proc_nomark = _run_driver("asknomark", "workro/asknomark-impl", state_nomark, stub_nomark)
        self.assertNotEqual(proc_nomark.returncode, 0)
        self.assertIn("CLOUD_ASK.md (asknomark-impl):", proc_nomark.stderr)
        self.assertIn("Need help [redacted] RED 2J override", proc_nomark.stderr)
        for forbidden in (_SYNTH_SK, "\x1b", "\u009b", "\u202e", "extra-line-65"):
            self.assertNotIn(forbidden, proc_nomark.stderr)
        cloud_lines = proc_nomark.stderr.split("CLOUD_ASK.md (asknomark-impl):\n", 1)[1].split("\nworkro-run:", 1)[0].splitlines()
        self.assertEqual(len(cloud_lines), 60)
        self.assertEqual(cloud_lines[1], "😀" * 100)
        for ln in cloud_lines:
            self.assertLessEqual(len(ln.encode("utf-8")), 400)

        # Case 4: Local worktree _print_cloud_ask uses the same scrub and 60-line cap.
        wt_blank = self.root_real / "wt_blank_ask"
        wt_blank.mkdir()
        (wt_blank / "CLOUD_ASK.md").write_text(blank_then_secret, encoding="utf-8")
        buf_blank = io.StringIO()
        with patch("sys.stderr", buf_blank):
            remote_dispatch._print_cloud_ask(str(wt_blank))
        self.assertEqual(buf_blank.getvalue(), "")

        wt_direct = self.root_real / "wt_direct_ask"
        wt_direct.mkdir()
        (wt_direct / "CLOUD_ASK.md").write_text(direct_secret_ask, encoding="utf-8")
        buf_direct = io.StringIO()
        with patch("sys.stderr", buf_direct):
            remote_dispatch._print_cloud_ask(str(wt_direct))
        self.assertIn("Need help [redacted] RED 2J override", buf_direct.getvalue())
        self.assertNotIn(_SYNTH_SK, buf_direct.getvalue())
        self.assertNotIn("\x1b", buf_direct.getvalue())
        self.assertNotIn("\u009b", buf_direct.getvalue())
        self.assertNotIn("\u202e", buf_direct.getvalue())
        self.assertEqual(len(buf_direct.getvalue().splitlines()), 60)

    def test_rework_r2_cc_except_tab_and_cf_removed_before_cut_and_rejected_in_ledger(self) -> None:
        # Removal before cut: 500 C1/Cf chars before visible text must not crowd out the visible text.
        scrubbed = remote_dispatch._scrub_ask_lines([
            "hello\u009b2J\u009bH world\u202eoverride\u202d\u200b\tkeep",
            ("\u009b" * 250) + ("\u202e" * 250) + "visible-after-controls",
            "sk\u200b-synthsecret1234567890",
            ("y" * 395) + " " + _SYNTH_AKIA,
            ("x" * 397) + " " + _SYNTH_SK,
        ])
        self.assertIsNotNone(scrubbed)
        assert scrubbed is not None
        self.assertEqual(scrubbed[0], "hello2JH worldoverride\tkeep")
        self.assertEqual(scrubbed[1], "visible-after-controls")
        self.assertEqual(scrubbed[2], "[redacted]")
        self.assertNotIn("AKIA", scrubbed[3])
        self.assertNotIn("sk-", scrubbed[4])
        for ch in ("\u009b", "\u202e", "\u202d", "\u200b"):
            self.assertNotIn(ch, "\n".join(scrubbed))

        for bad_line in (
            "c1\u009b2J",
            "osc\u009d0;title",
            "nel\u0085break",
            "rlo\u202etext",
            "lro\u202dtext",
            "zwsp\u200btext",
            "bom\ufefftext",
            "esc\x1b[31m",
            "bel\x07",
            "del\x7f",
        ):
            with self.subTest(bad_line=bad_line):
                with self.assertRaises(LedgerError):
                    validate_event({"type": "receipt", "node": "n-cc", "exit_code": 20, "ask_lines": [bad_line]})

        # Invalid UTF-8 outside ask block still fails strictly as invalid_utf8.
        bad_payload = self.root_real / "wait_bad_outside_utf8.bin"
        bad_payload.write_bytes(b"bad \xff\xfe outside\ncommit=" + _SYNTH_COMMIT.encode("ascii") + b"\n")
        stub_bad = self._write_wait_stub("wait_bad_outside_utf8.sh", f'cat "{bad_payload}"\nexit 0')
        self._configure_remote_env(script=str(stub_bad))
        ex = self._prepare_and_dispatch(item_ref="impl-badutf8", branch="workro/impl-badutf8")
        cres = remote_dispatch.collect_remote(ex, ledger=Ledger(self.state), timeout_s=5.0)
        self.assertEqual((cres.outcome, cres.reason), ("failed", "collect_invalid_utf8"))

    def test_rework_r3_400_utf8_byte_cap_on_char_boundary_in_scrub_and_ledger(self) -> None:
        four_byte_line = "😀" * 400
        offset_line = "a" + ("😀" * 400)
        two_byte_line = "é" * 201
        three_byte_line = "中" * 134
        scrubbed = remote_dispatch._scrub_ask_lines([four_byte_line, offset_line, two_byte_line, three_byte_line])
        self.assertIsNotNone(scrubbed)
        assert scrubbed is not None
        self.assertEqual(scrubbed[0], "😀" * 100)
        self.assertEqual(len(scrubbed[0].encode("utf-8")), 400)
        self.assertEqual(scrubbed[1], "a" + ("😀" * 99))
        self.assertEqual(len(scrubbed[1].encode("utf-8")), 397)
        self.assertEqual(scrubbed[2], "é" * 200)
        self.assertEqual(len(scrubbed[2].encode("utf-8")), 400)
        self.assertEqual(scrubbed[3], "中" * 133)
        self.assertEqual(len(scrubbed[3].encode("utf-8")), 399)

        # End-to-end collect_remote with 400 four-byte chars stores <=400 UTF-8 bytes and passes validation.
        ex = self._prepare_and_dispatch(item_ref="impl-4byte", branch="workro/impl-4byte")
        ledger = Ledger(self.state)
        wait_stdout = f"ask-begin file=CLOUD_ASK.md lines=2 truncated=0\nask| {four_byte_line}\nask| {offset_line}\nask-end\n"
        cres = remote_dispatch.collect_remote(
            ex,
            ledger=ledger,
            timeout_s=5.0,
            runner=lambda argv, **kw: exec_local.CommandResult(20, wait_stdout, ""),
        )
        self.assertEqual((cres.outcome, cres.exit_code), ("needs_human", 20))
        rcpt = [e for e in ledger.read_events() if e["type"] == "receipt"][-1]
        self.assertEqual(rcpt["ask_lines"], ["😀" * 100, "a" + ("😀" * 99)])
        self.assertEqual(validate_event(rcpt), rcpt)

        # Ledger accepts <=400 UTF-8 bytes and rejects >=401 UTF-8 bytes even when code-point count <= 400.
        for ok_line in ("😀" * 100, "a" + ("😀" * 99), "中" * 133):
            ok_ev = {"type": "receipt", "node": "n-utf8", "exit_code": 20, "ask_lines": [ok_line]}
            self.assertEqual(validate_event(ok_ev), ok_ev)
        for bad_line in ("😀" * 101, "a" + ("😀" * 100), "中" * 134, "é" * 201):
            with self.subTest(byte_len=len(bad_line.encode("utf-8"))):
                with self.assertRaises(LedgerError):
                    validate_event({"type": "receipt", "node": "n-utf8-bad", "exit_code": 20, "ask_lines": [bad_line]})

    def test_post_truncate_secret_scan_redacts_within_first_400_utf8_bytes(self) -> None:
        # Post-cut secret_* scan is defense-in-depth: the same patterns run before byte
        # truncation, so no unmocked ask line reaches the second scan as a new match. Patch
        # _truncate_utf8_bytes to inject a synthetic <=400-byte tail that still matches
        # secret_* after token substitution; only the post-cut scan can store a safe receipt.
        ask_line = "synthetic ask line for collect_remote plumbing"
        post_cut_secret = (" " * 4) + _SYNTH_AKIA
        with patch.object(remote_dispatch, "_truncate_utf8_bytes", return_value=post_cut_secret):
            ex = self._prepare_and_dispatch(item_ref="impl-postcut", branch="workro/impl-postcut")
            ledger_obj = Ledger(self.state)
            wait_stdout = (
                "ask-begin file=CLOUD_ASK.md lines=1 truncated=0\n"
                f"ask| {ask_line}\n"
                "ask-end\n"
                "status=需要人工介入 terminal=term-ask-1 branch=workro/impl-postcut commit=1234567\n"
            )
            cres = remote_dispatch.collect_remote(
                ex,
                ledger=ledger_obj,
                timeout_s=5.0,
                runner=lambda argv, **kw: exec_local.CommandResult(20, wait_stdout, ""),
            )
            self.assertEqual((cres.outcome, cres.exit_code), ("needs_human", 20))
            rcpt = [e for e in ledger_obj.read_events() if e["type"] == "receipt"][-1]
            self.assertEqual(rcpt["ask_lines"], ["[redacted]"])
            self.assertEqual(validate_event(rcpt), rcpt)
            self.assertNotIn(_SYNTH_AKIA, rcpt["ask_lines"][0])

    def test_rework_r4_ask_lines_only_valid_on_receipt_with_exit_code_20(self) -> None:
        ok_ev = {"type": "receipt", "node": "n-20", "exit_code": 20, "ask_lines": ["question"]}
        self.assertEqual(validate_event(ok_ev), ok_ev)
        bad_events = (
            {"type": "receipt", "node": "n-ok", "status": "completed", "exit_code": 0, "ask_lines": ["question"]},
            {"type": "receipt", "node": "n-24", "exit_code": 24, "ask_lines": ["question"]},
            {"type": "receipt", "node": "n-none", "ask_lines": ["question"]},
            {"type": "receipt", "node": "n-bool", "exit_code": True, "ask_lines": ["question"]},
            {"type": "handover", "node": "n-ho", "ask_lines": ["question"]},
            {"type": "handover", "node": "n-ho20", "exit_code": 20, "ask_lines": ["question"]},
            {"type": "submit", "node": "n-sub", "exit_code": 20, "ask_lines": ["question"]},
            {"type": "unknown_submitted", "node": "n-unk", "exit_code": 20, "ask_lines": ["question"]},
        )
        for ev in bad_events:
            with self.subTest(ev=ev):
                with self.assertRaises(LedgerError):
                    validate_event(ev)


if __name__ == "__main__":
    unittest.main()
