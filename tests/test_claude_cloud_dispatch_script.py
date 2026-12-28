import fcntl
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from workro import cursor_cloud


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cloud/claude-cloud-dispatch.sh"
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, signal, sys, time
from pathlib import Path

record = Path(os.environ['FAKE_RECORD'])
mode = os.environ.get('FAKE_MODE')
sid = os.environ.get('FAKE_SID') or 'session-fixture'
with record.open('w', encoding='utf-8') as stream:
    json.dump({'args': sys.argv[1:], 'cwd': os.getcwd(), 'env': sorted(os.environ), 'pid': os.getpid(),
               'shell': os.environ.get('SHELL')}, stream)
if mode == 'no-id':
    for number in range(25):
        print(f'fixture line {number:02d}', file=sys.stderr)
    print('\\x1b[31msynthetic diagnostic\\x1b[0m', file=sys.stderr)
    print('API key ' + 'sk' + '-ant-fixture-stand-in', file=sys.stderr)
    print('request failed with Bearer fixture-bearer-value', file=sys.stderr)
    print('USER=fixture-environment-user', file=sys.stderr)
    field = 'password'
    print('response ' + json.dumps({field: 'fixture-quoted-value'}), file=sys.stderr)
    sys.exit(1)
if mode == 'drop-id':
    # Accepts the job (one external submit), then never prints a session id.
    with Path(os.environ['FAKE_SUBMITS']).open('a', encoding='utf-8') as stream:
        stream.write('submit\\n')
    print('Submitted cloud task; session link unavailable', file=sys.stderr)
    sys.exit(0)
if mode == 'folder-question':
    # The real CLI moves the cursor instead of printing spaces.
    for line in ('No, exit', 'Yes, I trust this folder', 'Enter to confirm, Esc to cancel'):
        print(line.replace(' ', '\\x1b[1C'), flush=True)
    print(os.environ.get('FAKE_AFTER_QUESTION', ''), flush=True)
    if 'FAKE_SID' not in os.environ:
        sys.exit(0)
    time.sleep(0.5)
if mode in ('hang', 'trailing-csi', 'trailing-csi-text', 'ignore-hup-hang', 'flood'):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode in ('ignore-hup-hang', 'flood'):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
suffix = {'trailing-csi': '\\x1b[32m', 'trailing-csi-text': '\\x1b[2K\\x1b[1GWorking'}.get(mode, '')
sys.stderr.write('\\x1b[32mhttps://claude.' + 'ai/code/' + sid + '\\x1b[0m' + suffix)
sys.stderr.flush()
if mode == 'flood':
    # Larger than a Linux PTY buffer, so a watcher that neither drains nor closes blocks here.
    pending = b'x' * (256 * 1024)
    while pending:
        wrote = os.write(sys.stderr.fileno(), pending)
        if wrote <= 0:
            raise OSError('short pty write')
        pending = pending[wrote:]
    marker = os.environ.get('FAKE_FLOOD_MARKER')
    if marker:
        Path(marker).write_text('ok', encoding='utf-8')
    sys.exit(0)
if mode in ('hang', 'trailing-csi', 'trailing-csi-text', 'ignore-hup-hang'):
    time.sleep(10)
"""


class ClaudeCloudDispatchScriptTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(os.path.realpath(scratch.name))
        checkout = root / "checkout"
        checkout.mkdir()
        self.checkout = checkout
        fake = root / "claude"
        fake.write_text(FAKE_CLAUDE, encoding="utf-8")
        fake.chmod(0o700)
        self.spec = {
            "repo": "fixture/repo", "model": "sonnet[1m]", "sample": "synthetic only",
            "base": "a" * 40, "branch_out": "workro/fixture-1", "agent": "claude",
            "write": ["src/example.py", "tests/example.py"],
            "goal": "Do the fixture work.\n\nCommit trailer (required): Workro-Attempt-UUID: fixture-attempt",
        }
        self.spec_path = root / "spec.json"
        self.config = root / "local-exec.json"
        self.config.write_text(json.dumps({"repos": {self.spec["repo"]: str(checkout)}}), encoding="utf-8")
        self.record = root / "record.json"
        self.env = dict(PATH=os.pathsep.join((str(root), str(Path(sys.executable).parent), os.defpath)),
                        HOME=str(root), WORKRO_CONFIG_DIR=str(root), FAKE_RECORD=str(self.record))

    def dispatch(self, **env):
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        wait_fds = ()
        if "WORKRO_STATE_DIR" in env:
            self.watcher_wait_fd, write_fd = os.pipe()
            wait_fds = (write_fd,)
            self.addCleanup(self._wait_for_dispatch_watcher, self.watcher_wait_fd)
            self.addCleanup(self._stop_recorded_cli)
            env["WORKRO_CLAUDE_WATCHER_FD"] = str(write_fd)
        try:
            return subprocess.run([str(SCRIPT), "--spec-file", str(self.spec_path), "--lane", "claude-cloud"],
                                  cwd=self.spec_path.parent, env={**self.env, **env}, pass_fds=wait_fds,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8)
        finally:
            for fd in wait_fds:
                os.close(fd)

    @staticmethod
    def _watcher_exited(fd, timeout):
        return bool(select.select([fd], [], [], timeout)[0]) and os.read(fd, 1) == b""

    def _wait_for_dispatch_watcher(self, fd):
        try:
            self.assertTrue(self._watcher_exited(fd, 8), "watcher did not exit during teardown")
        finally:
            os.close(fd)

    def test_paused_by_environment_or_pause_file(self):
        result = self.dispatch(DISPATCH_CLAUDE_PAUSED="")
        self.assertEqual(result.returncode, 16)
        self.assertEqual(result.stdout, "")
        sentinel = Path(self.env["HOME"]) / ".claude/state/claude-cloud-paused"
        sentinel.parent.mkdir(parents=True)
        sentinel.symlink_to("missing")
        result = self.dispatch()
        self.assertEqual(result.returncode, 16)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.record.exists())

    def test_dispatch_receipt_prompt_alias_and_environment(self):
        scrubbed = dict.fromkeys(("ANTHROPIC_FIXTURE", "ANTHROPIC_ANOTHER", "CLAUDECODE", "CLAUDE_CODE_FIXTURE",
                                  "CLAUDE_CONFIG_DIR", "BASH_ENV", "ENV", "ZDOTDIR"), "fixture-value")
        result = self.dispatch(**scrubbed, SHELL="fixture-shell")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "lane": "claude-cloud", "dispatch_id": "session-fixture",
                                                     "branch": self.spec["branch_out"], "url": None})
        record = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(record["cwd"], str(self.checkout))
        self.assertFalse(set(record["env"]).intersection(scrubbed))
        self.assertEqual(record["shell"], "/bin/sh")
        cloud, prompt, *model_args = record["args"]
        self.assertEqual(cloud, "--cloud")
        self.assertEqual(model_args, ["--model", "sonnet[1m]"])
        for part in (self.spec["base"], self.spec["sample"], self.spec["branch_out"], self.spec["goal"],
                     *self.spec["write"], "Workro <noreply" + "@users.noreply.github.com>", "author and committer",
                     "End the commit message", "never push main", "do not open a PR"):
            self.assertIn(part, prompt)

    def test_spec_acceptance_commands_reach_cloud_prompt(self):
        self.spec["acceptance"] = ["python -m pytest -q tests/test_example.py", "python -m compileall -q src"]
        self.spec["goal"] = ("Do the fixture work.\n\nAcceptance commands (run each from the repository root before pushing; all must pass):\n"
                             "- python -m pytest -q tests/test_example.py\n- python -m compileall -q src\n\n"
                             "Commit trailer (required): Workro-Attempt-UUID: fixture-attempt")
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt = json.loads(self.record.read_text(encoding="utf-8"))["args"][1]
        for command in self.spec["acceptance"]:
            self.assertIn(f"- {command}", prompt)

    def test_prompt_gives_exact_base_checkout_commands_for_non_main_base(self):
        base = "0123456789abcdef0123456789abcdef01234567"
        self.spec["base"], self.spec["branch_out"] = base, "workro/fixture-dep-2"
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt = json.loads(self.record.read_text(encoding="utf-8"))["args"][1]
        fetch = f"git fetch origin {base}"
        fallback = "git fetch origin 'refs/heads/workro/*:refs/remotes/origin/workro/*'"
        checkout = f"git checkout -B workro/fixture-dep-2 {base}"
        verify = "git rev-parse HEAD"
        for part in (fetch, fallback, checkout, verify, "before any edit", "stop without pushing"):
            self.assertIn(part, prompt)
        self.assertLess(prompt.index(fetch), prompt.index(checkout))
        self.assertLess(prompt.index(checkout), prompt.index(verify))
        self.assertIn(f'test "$(git rev-parse HEAD)" = {base}', prompt)
        self.assertNotIn("main", prompt.split("Write only these files")[0].replace("never push main", ""))

    def test_catalog_model_is_forwarded(self):
        for model in (
            "claude-fable-5-2",
            "claude-opus-5-5",
            "claude-sonnet-4-6",
            "claude-sonnet-4-6[1m]",
            "sonnet",
            "opus",
            "haiku",
            "opusplan",
            "opus[1m]",
        ):
            with self.subTest(model=model):
                if self.record.exists():
                    self.record.unlink()
                self.spec["model"] = model
                result = self.dispatch()
                self.assertEqual(result.returncode, 0, result.stderr)
                record = json.loads(self.record.read_text(encoding="utf-8"))
                self.assertEqual(record["args"][0], "--cloud")
                self.assertEqual(record["args"][2:], ["--model", model])

    def test_invalid_model_fails_closed_before_launch(self):
        for model in (
            "",
            " ",
            "claude-a\0b",
            "gpt-6.2-astra",
            "unknown-model",
            "--bad",
            "SONNET",
            "Claude-sonnet-4-6",
            "sonnet[1m][1m]",
            "claude-fast-1",
            "claude-sonnet-4-6-fast",
            "claude-sonnet..4-6",
            "claude-sonnet 4-6",
            "claude-sonnet-4-6\n",
        ):
            with self.subTest(model=model):
                if self.record.exists():
                    self.record.unlink()
                self.spec["model"] = model
                result = self.dispatch()
                self.assertEqual(result.returncode, 16, result.stderr)
                self.assertIn(result.returncode, cursor_cloud._CLAUDE_PRE_SUBMIT_CODES)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"invalid model: {model}", result.stderr)
                self.assertFalse(self.record.exists())

    def test_missing_checkout_does_not_launch_cli(self):
        self.spec["repo"] = "fixture/unmapped"
        result = self.dispatch()
        self.assertEqual(result.returncode, 16)
        self.assertIn(result.returncode, cursor_cloud._CLAUDE_PRE_SUBMIT_CODES)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.record.exists())

    def test_child_env_uses_operator_config_dir_over_default_home(self):
        root = self.spec_path.parent
        checkout_a = root / "checkout-a"
        checkout_b = root / "checkout-b"
        checkout_a.mkdir()
        checkout_b.mkdir()
        operator_cfg = root / "operator-cfg"
        operator_cfg.mkdir()
        (operator_cfg / "local-exec.json").write_text(
            json.dumps({"repos": {self.spec["repo"]: str(checkout_a)}}), encoding="utf-8",
        )
        default_cfg = root / ".config" / "workro"
        default_cfg.mkdir(parents=True)
        (default_cfg / "local-exec.json").write_text(
            json.dumps({"repos": {self.spec["repo"]: str(checkout_b)}}), encoding="utf-8",
        )
        bin_dir = root / "bin-no-extra-env"
        bin_dir.mkdir()
        baked_record = root / "baked-record.json"
        fake_cli = bin_dir / "claude"
        fake_cli.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"open({str(baked_record)!r}, 'w', encoding='utf-8').write(json.dumps("
            "{'cwd': os.getcwd(), 'user': os.environ.get('USER'), "
            "'anthropic': [key for key in os.environ if key.startswith('ANTHROPIC_')]}))\n"
            "sys.stderr.write('\\x1b[32mhttps://claude.' + 'ai/code/session-fixture\\x1b[0m')\n"
            "sys.stderr.flush()\n",
            encoding="utf-8",
        )
        fake_cli.chmod(0o700)
        anthropic_key = "ANTHROPIC_" + "API_KEY"
        parent_env = {
            "PATH": os.pathsep.join((str(bin_dir), str(Path(sys.executable).parent), os.defpath)),
            "HOME": str(root),
            "USER": "fixture-user",
            "WORKRO_CONFIG_DIR": str(operator_cfg),
            anthropic_key: "synthetic-placeholder",
        }
        child_env = cursor_cloud._child_env(parent_env, scrub_anthropic=True)
        self.assertNotIn(anthropic_key, child_env)
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        result = subprocess.run(
            [str(SCRIPT), "--spec-file", str(self.spec_path), "--lane", "claude-cloud"],
            cwd=root, env=child_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(baked_record.read_text(encoding="utf-8")), {
            "cwd": str(checkout_a), "user": "fixture-user", "anthropic": [],
        })
        self.assertEqual(
            json.loads(result.stdout),
            {"ok": True, "lane": "claude-cloud", "dispatch_id": "session-fixture",
             "branch": self.spec["branch_out"], "url": None},
        )

    def test_protected_branch_does_not_launch_cli(self):
        self.spec["branch_out"] = "main"
        result = self.dispatch()
        self.assertEqual(result.returncode, 64)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.record.exists())

    def test_no_session_id_is_ambiguous_submit_exit_with_redacted_stderr_tail(self):
        result = self.dispatch(FAKE_MODE="no-id")
        self.assertEqual(result.returncode, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE)
        self.assertNotIn(result.returncode, cursor_cloud._CLAUDE_PRE_SUBMIT_CODES)
        self.assertEqual(result.stdout, "")
        self.assertIn("no unique session ID", result.stderr)
        self.assertIn("synthetic diagnostic", result.stderr)
        self.assertIn("fixture line 10", result.stderr)
        self.assertNotIn("fixture line 09", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 22)
        self.assertEqual(result.stderr.count("[redacted]"), 4)
        for hidden in ("\x1b", "ant-fixture-stand-in", "fixture-bearer-value",
                       "fixture-environment-user", "fixture-quoted-value"):
            self.assertNotIn(hidden, result.stderr)

    def test_folder_question_is_a_refusal_before_the_submit(self):
        result = self.dispatch(FAKE_MODE="folder-question")
        self.assertEqual(result.returncode, 16, result.stderr)
        self.assertIn(result.returncode, cursor_cloud._CLAUDE_PRE_SUBMIT_CODES)
        self.assertEqual(result.stdout, "")
        self.assertIn("folder not trusted yet; a person must open the checkout once with the Claude CLI", result.stderr)
        self.assertNotIn("recent Claude CLI output", result.stderr)
        for words in ("No,exit", "Yes,Itrustthisfolder", "Entertoconfirm"):
            self.assertNotIn(words, "".join(result.stderr.replace("\x1b[1C", "").split()))

    def test_folder_question_words_of_the_order_stay_an_unknown_submit(self):
        words = "Handle the answers No, exit and Yes, I trust this folder"
        for goal in (words, words.replace(" ", "\x1b[1C"),
                     words.replace("Yes, ", "Yes,\u00a0"), words.replace("Yes, ", "Yes,\u3000")):
            with self.subTest(goal=goal):
                self.spec["goal"] = goal
                result = self.dispatch(FAKE_MODE="folder-question")
                self.assertEqual(result.returncode, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_folder_question_counts_non_whitespace_bytes_after_the_last_answer(self):
        repeated = "Yes,\u00a0I trust this folder\u3000" + "界" * 33  # 99 UTF-8 bytes after the answer
        for suffix, expected in (("", 16), ("x", 17)):
            with self.subTest(suffix=suffix):
                result = self.dispatch(FAKE_MODE="folder-question", FAKE_AFTER_QUESTION=repeated + suffix)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_folder_question_before_other_output_stays_an_unknown_submit(self):
        result = self.dispatch(FAKE_MODE="folder-question", FAKE_AFTER_QUESTION="x" * 200)
        self.assertEqual(result.returncode, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_folder_question_with_an_id_keeps_the_session(self):
        result = self.dispatch(FAKE_MODE="folder-question", FAKE_SID="session-after-question")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["dispatch_id"], "session-after-question")

    def test_pre_launch_pause_and_post_launch_dropped_id_have_distinct_exit_codes(self):
        submits = self.spec_path.parent / "submits.log"
        sentinel = Path(self.env["HOME"]) / ".claude/state/claude-cloud-paused"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("paused\n", encoding="utf-8")
        paused = self.dispatch(FAKE_MODE="drop-id", FAKE_SUBMITS=str(submits))
        self.assertEqual(paused.returncode, 16)
        self.assertIn(paused.returncode, cursor_cloud._CLAUDE_PRE_SUBMIT_CODES)
        self.assertFalse(self.record.exists())
        self.assertFalse(submits.exists())
        sentinel.unlink()
        dropped = self.dispatch(FAKE_MODE="drop-id", FAKE_SUBMITS=str(submits))
        self.assertEqual(dropped.stdout, "")
        self.assertIn("submit outcome unknown", dropped.stderr)
        self.assertEqual(dropped.returncode, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE)
        self.assertNotEqual(dropped.returncode, paused.returncode)
        self.assertNotIn(dropped.returncode, cursor_cloud._CLAUDE_PRE_SUBMIT_CODES)
        self.assertEqual(submits.read_text(encoding="utf-8").splitlines(), ["submit"])

    def test_captures_ansi_terminated_id_without_newline_while_cli_runs(self):
        start = time.monotonic()
        result = self.dispatch(FAKE_MODE="hang")
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("\n"), 1)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "lane": "claude-cloud", "dispatch_id": "session-fixture",
                                                     "branch": self.spec["branch_out"], "url": None})
        record = json.loads(self.record.read_text(encoding="utf-8"))
        with self.assertRaises(ProcessLookupError):
            os.kill(record["pid"], 0)

    def test_captures_id_with_trailing_csi_sequences_while_cli_runs(self):
        for mode in ("trailing-csi", "trailing-csi-text"):
            with self.subTest(mode=mode):
                if self.record.exists():
                    self.record.unlink()
                start = time.monotonic()
                result = self.dispatch(FAKE_MODE=mode)
                self.assertLess(time.monotonic() - start, 8)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.count("\n"), 1)
                self.assertEqual(
                    json.loads(result.stdout),
                    {"ok": True, "lane": "claude-cloud", "dispatch_id": "session-fixture",
                     "branch": self.spec["branch_out"], "url": None},
                )
                record = json.loads(self.record.read_text(encoding="utf-8"))
                with self.assertRaises(ProcessLookupError):
                    os.kill(record["pid"], 0)

    def test_config_dir_exact_path_and_non_absolute_or_missing_fails_closed(self):
        root = self.spec_path.parent
        checkout_a = root / "checkout-space-a"
        checkout_b = root / "checkout-space-b"
        checkout_a.mkdir()
        checkout_b.mkdir()

        # Trailing-space directory vs sibling without trailing space.
        cfg_space = root / "cfg_dir "
        cfg_plain = root / "cfg_dir"
        cfg_space.mkdir()
        cfg_plain.mkdir()
        (cfg_space / "local-exec.json").write_text(
            json.dumps({"repos": {self.spec["repo"]: str(checkout_a)}}), encoding="utf-8",
        )
        (cfg_plain / "local-exec.json").write_text(
            json.dumps({"repos": {self.spec["repo"]: str(checkout_b)}}), encoding="utf-8",
        )

        # Must use exact trailing-space directory byte-for-byte.
        result = self.dispatch(WORKRO_CONFIG_DIR=str(cfg_space))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.record.read_text(encoding="utf-8"))["cwd"], str(checkout_a))

        # Nonexistent trailing-space directory must fail closed, never trim to sibling cfg_plain.
        self.record.unlink()
        missing_space = root / "cfg_dir  "
        result = self.dispatch(WORKRO_CONFIG_DIR=str(missing_space))
        self.assertEqual(result.returncode, 16)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.record.exists())

        # Relative config dir must fail closed even when it exists relative to cwd.
        result = self.dispatch(WORKRO_CONFIG_DIR="cfg_dir")
        self.assertEqual(result.returncode, 16)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.record.exists())

        # Empty WORKRO_CONFIG_DIR must fail closed even when default ~/.config/workro exists.
        default_cfg = root / ".config" / "workro"
        default_cfg.mkdir(parents=True)
        (default_cfg / "local-exec.json").write_text(
            json.dumps({"repos": {self.spec["repo"]: str(checkout_b)}}), encoding="utf-8",
        )
        result = self.dispatch(WORKRO_CONFIG_DIR="")
        self.assertEqual(result.returncode, 16)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.record.exists())

    def test_surviving_cli_when_killpg_denied_returns_nonzero_and_no_receipt(self):
        root = self.spec_path.parent
        shim_bin = root / "shim-bin"
        shim_bin.mkdir()
        killpg_log = root / "killpg-calls.json"
        shim_py = shim_bin / "python3"
        shim_py.write_text(
            f"#!{sys.executable}\n"
            "import errno, json, os, sys\n"
            f"log_path = {str(killpg_log)!r}\n"
            "calls = []\n"
            "def denied_killpg(pgid, sig):\n"
            "    calls.append([pgid, int(sig)])\n"
            "    with open(log_path, 'w', encoding='utf-8') as fh:\n"
            "        json.dump(calls, fh)\n"
            "    raise PermissionError(errno.EPERM, 'Operation not permitted')\n"
            "os.killpg = denied_killpg\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['-I', '-']:\n"
            "    code = sys.stdin.read()\n"
            "    sys.argv = ['-'] + args[2:]\n"
            "    exec(compile(code, '<dispatch>', 'exec'), {'__name__': '__main__'})\n"
            "else:\n"
            f"    os.execv({sys.executable!r}, [{sys.executable!r}, *args])\n",
            encoding="utf-8",
        )
        shim_py.chmod(0o700)

        def cleanup_surviving_cli():
            if self.record.exists():
                pid = json.loads(self.record.read_text(encoding="utf-8"))["pid"]
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(cleanup_surviving_cli)
        shim_path = os.pathsep.join((str(shim_bin), self.env["PATH"]))
        result = self.dispatch(PATH=shim_path, FAKE_MODE="ignore-hup-hang")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        calls = json.loads(killpg_log.read_text(encoding="utf-8"))
        sigkill_calls = [entry for entry in calls if entry[1] == int(signal.SIGKILL)]
        self.assertGreaterEqual(len(sigkill_calls), 2)

    def test_state_dir_receipt_stays_running_until_the_cli_exits(self):
        state = self.spec_path.parent / "state"
        state.mkdir()
        start = time.monotonic()
        result = self.dispatch(FAKE_MODE="hang", WORKRO_STATE_DIR=str(state))
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {"ok": True, "lane": "claude-cloud", "dispatch_id": "session-fixture",
             "branch": self.spec["branch_out"], "url": None},
        )
        record = json.loads(self.record.read_text(encoding="utf-8"))
        receipt = state / "claude_sessions" / "session-fixture.json"

        os.kill(record["pid"], 0)
        doc = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "running")
        self.assertEqual(doc["dispatch_id"], "session-fixture")
        self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
        os.kill(record["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 5
        status = doc["status"]
        while time.monotonic() < deadline:
            status = json.loads(receipt.read_text(encoding="utf-8"))["status"]
            if status == "ended":
                break
            time.sleep(0.1)
        self.assertEqual(status, "ended")

    def _stop_recorded_cli(self):
        if not self.record.exists():
            return
        pid = json.loads(self.record.read_text(encoding="utf-8")).get("pid")
        if isinstance(pid, int):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def _dispatch_with_watcher_fixture(self, setup):
        root = self.spec_path.parent
        state = root / "state"
        state.mkdir()
        shim_bin = root / "watcher-shim"
        shim_bin.mkdir()
        shim = shim_bin / "python3"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import os, select, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args[:2] != ['-I', '-']:\n"
            f"    os.execv({sys.executable!r}, [{sys.executable!r}, *args])\n"
            + textwrap.dedent(setup)
            + "sys.argv = ['-'] + args[2:]\n"
            "exec(compile(sys.stdin.read(), '<dispatch>', 'exec'), {'__name__': '__main__'})\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
        result = self.dispatch(
            PATH=os.pathsep.join((str(shim_bin), self.env["PATH"])),
            FAKE_MODE="ignore-hup-hang", WORKRO_STATE_DIR=str(state),
        )
        return result, state / "claude_sessions/session-fixture.json"

    def test_e5_empty_ps_start_time_keeps_live_cli_running(self):
        marker = self.spec_path.parent / "retried-ps"
        result, receipt = self._dispatch_with_watcher_fixture(fr'''
            import subprocess
            real_run = subprocess.run
            ps_calls = 0
            def empty_start_time(argv, *args, **kwargs):
                global ps_calls
                if Path(argv[0]).name == 'ps':
                    ps_calls += 1
                    if ps_calls == 2:
                        return subprocess.CompletedProcess(argv, 0, stdout=b'S \n', stderr=b'')
                    if ps_calls == 3:
                        Path({str(marker)!r}).touch()
                return real_run(argv, *args, **kwargs)
            subprocess.run = empty_start_time
        ''')
        self.assertEqual(result.returncode, 0, result.stderr)
        pid = json.loads(self.record.read_text(encoding="utf-8"))["pid"]
        deadline = time.monotonic() + 5
        while True:
            os.kill(pid, 0)
            status = json.loads(receipt.read_text(encoding="utf-8"))["status"]
            self.assertEqual(status, "running", "a blank ps start time marked a live CLI as ended")
            if marker.exists():
                break
            self.assertLess(time.monotonic(), deadline, "watcher did not retry after a blank start time")
            time.sleep(0.05)

    def test_e6_wait_for_watcher_ends_after_its_final_receipt(self):
        root = self.spec_path.parent
        marker = root / "final-receipt-writer"
        exit_gate = root / "watcher-exit-gate"
        with exit_gate.open("w") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            result, receipt = self._dispatch_with_watcher_fixture(f'''
                import fcntl, json
                real_replace = os.replace
                def record_final_write(src, dst):
                    final = json.loads(Path(src).read_text(encoding='utf-8'))['status'] == 'ended'
                    real_replace(src, dst)
                    if final:
                        note = Path({str(marker)!r})
                        tmp = note.with_suffix('.tmp')
                        tmp.write_text(str(os.getpid()), encoding='utf-8')
                        real_replace(tmp, note)
                        with open({str(exit_gate)!r}) as exit_gate:
                            fcntl.flock(exit_gate, fcntl.LOCK_EX)
                os.replace = record_final_write
            ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self._stop_recorded_cli()
            deadline = time.monotonic() + 5
            while not marker.exists():
                self.assertLess(time.monotonic(), deadline, "watcher did not write its final receipt")
                time.sleep(0.05)
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["status"], "ended")
            pid = int(marker.read_text(encoding="utf-8"))
            # An early EOF is a failure if the receipt writer is still blocked on our lock.
            if not self._watcher_exited(self.watcher_wait_fd, 0):
                fcntl.flock(gate, fcntl.LOCK_UN)
                self.assertTrue(self._watcher_exited(self.watcher_wait_fd, 8), "watcher wait did not finish")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_receipt_arm_failure_after_unique_id_leaves_cli_running_and_submit_ambiguous(self):
        result, receipt = self._dispatch_with_watcher_fixture('''
            real_mkdir = Path.mkdir
            def fail_receipt_mkdir(path, *args, **kwargs):
                if path.name == 'claude_sessions':
                    raise PermissionError('fixture receipt write failure')
                return real_mkdir(path, *args, **kwargs)
            Path.mkdir = fail_receipt_mkdir
        ''')
        pid = json.loads(self.record.read_text(encoding="utf-8"))["pid"]
        with self.subTest(check="CLI remains alive"):
            os.kill(pid, 0)
        with self.subTest(check="ambiguous submit"):
            self.assertEqual(result.returncode, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertFalse(receipt.exists())

    def test_watcher_cannot_publish_after_handshake_times_out(self):
        marker = self.spec_path.parent / "watcher-exited"
        result, receipt = self._dispatch_with_watcher_fixture(f'''
            real_select = select.select
            def late_handshake(readers, writers, errors, timeout):
                if timeout == 1.0:
                    # Model a ready byte arriving after select timed out, before the reader closes.
                    ready = real_select(readers, writers, errors, 5.0)[0]
                    if not ready:
                        raise AssertionError('watcher did not send its ready byte')
                    return [], [], []
                return real_select(readers, writers, errors, timeout)
            select.select = late_handshake

            real_fork = os.fork
            real_exit = os._exit
            forks = 0
            def track_watcher():
                global forks
                forks += 1
                pid = real_fork()
                if forks == 2 and pid == 0:
                    os._exit = record_exit
                return pid
            def record_exit(status):
                Path({str(marker)!r}).touch()
                real_exit(status)
            os.fork = track_watcher
        ''')
        self._stop_recorded_cli()
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "fixture watcher did not exit")
        self.assertFalse(receipt.exists(), "watcher recreated the abandoned receipt")
        self.assertEqual(result.returncode, cursor_cloud.CLAUDE_AMBIGUOUS_SUBMIT_CODE, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_ps_error_is_unknown_even_with_empty_stdout(self):
        marker = self.spec_path.parent / "ps-resumed"
        result, receipt = self._dispatch_with_watcher_fixture(f'''
            import signal, subprocess
            real_run = subprocess.run
            failures = iter(((2, b''), (-signal.SIGTERM, b''), (1, b'fixture ps error'),
                             (0, b'fixture ps error')))
            first_ps = True
            def run_with_ps_failures(argv, *args, **kwargs):
                global first_ps
                if Path(argv[0]).name == 'ps':
                    if first_ps:
                        first_ps = False
                    else:
                        failure = next(failures, None)
                        if failure is not None:
                            code, stderr = failure
                            return subprocess.CompletedProcess(argv, code, stdout=b'', stderr=stderr)
                        Path({str(marker)!r}).touch()
                return real_run(argv, *args, **kwargs)
            subprocess.run = run_with_ps_failures
        ''')
        self.assertEqual(result.returncode, 0, result.stderr)
        deadline = time.monotonic() + 5
        while True:
            status = json.loads(receipt.read_text(encoding="utf-8"))["status"]
            self.assertEqual(status, "running", "a ps error marked a live CLI as ended")
            if marker.exists():
                break
            self.assertLess(time.monotonic(), deadline, "watcher did not retry after ps errors")
            time.sleep(0.05)

    def test_mixed_case_session_id_still_writes_a_running_receipt(self):
        state = self.spec_path.parent / "state"
        state.mkdir()
        sid = "AbC123.session-Id"
        result = self.dispatch(FAKE_MODE="hang", FAKE_SID=sid, WORKRO_STATE_DIR=str(state))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {"ok": True, "lane": "claude-cloud", "dispatch_id": sid,
             "branch": self.spec["branch_out"], "url": None},
        )
        receipt = state / "claude_sessions" / f"{sid}.json"
        self.assertTrue(receipt.is_file(), result.stdout)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        os.kill(record["pid"], 0)
        doc = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "running")
        self.assertEqual(doc["dispatch_id"], sid)
        self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)

    def test_cli_output_after_handoff_does_not_block_on_the_pty(self):
        state = self.spec_path.parent / "state"
        state.mkdir()
        marker = self.spec_path.parent / "flood-ok"
        start = time.monotonic()
        result = self.dispatch(
            FAKE_MODE="flood", WORKRO_STATE_DIR=str(state), FAKE_FLOOD_MARKER=str(marker),
        )
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["dispatch_id"], "session-fixture")
        receipt = state / "claude_sessions" / "session-fixture.json"
        self.assertTrue(receipt.is_file(), result.stderr)
        pid = json.loads(self.record.read_text(encoding="utf-8"))["pid"]
        # Wait on the CLI itself, not a wall-clock guess: a slow runner drains the PTY slowly,
        # but the watcher must keep draining until the CLI finishes its oversized write and exits.
        deadline = time.monotonic() + 120
        status = ""
        while True:
            status = json.loads(receipt.read_text(encoding="utf-8"))["status"]
            running = self._cli_running(pid)
            if running:
                self.assertEqual(status, "running", "receipt ended while the CLI was still running")
            elif status == "ended":
                break
            self.assertLess(time.monotonic(), deadline, f"CLI running={running}, receipt status={status}")
            time.sleep(0.1)
        self.assertEqual(marker.read_text(encoding="utf-8") if marker.is_file() else "", "ok")
        self.assertEqual(status, "ended")

    @staticmethod
    def _cli_running(pid):
        """True while pid is a live process; a zombie or a missing pid has exited."""
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
        state = done.stdout.strip()
        return bool(state) and not state.startswith(("Z", "X"))

    def test_receipt_arms_when_proc_stat_is_unavailable(self):
        root = self.spec_path.parent
        state = root / "state"
        state.mkdir()
        shim_bin = root / "shim-bin"
        shim_bin.mkdir()
        shim_py = shim_bin / "python3"
        shim_py.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['-I', '-']:\n"
            "    code = sys.stdin.read()\n"
            "    sys.argv = ['-'] + args[2:]\n"
            "    real_open = open\n"
            "    def guarded_open(file, *pargs, **kwargs):\n"
            "        name = file\n"
            "        if not isinstance(name, int):\n"
            "            try:\n"
            "                name = os.fspath(name)\n"
            "            except TypeError:\n"
            "                name = file\n"
            "            if isinstance(name, bytes):\n"
            "                name = name.decode('utf-8', 'replace')\n"
            "            if isinstance(name, str) and (name == '/proc' or name.startswith('/proc/')):\n"
            "                raise FileNotFoundError(2, 'No such file or directory', name)\n"
            "        return real_open(file, *pargs, **kwargs)\n"
            "    import builtins\n"
            "    builtins.open = guarded_open\n"
            "    exec(compile(code, '<dispatch>', 'exec'), {'__name__': '__main__'})\n"
            "else:\n"
            f"    os.execv({sys.executable!r}, [{sys.executable!r}, *args])\n",
            encoding="utf-8",
        )
        shim_py.chmod(0o700)
        shim_path = os.pathsep.join((str(shim_bin), self.env["PATH"]))
        result = self.dispatch(PATH=shim_path, FAKE_MODE="hang", WORKRO_STATE_DIR=str(state))
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = state / "claude_sessions" / "session-fixture.json"
        self.assertTrue(receipt.is_file(), result.stderr + result.stdout)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        os.kill(record["pid"], 0)
        doc = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(doc["status"], "running")
        self.assertEqual(doc["dispatch_id"], "session-fixture")
