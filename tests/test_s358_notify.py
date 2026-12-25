"""Tests for item 358 C4 run report and origin notification."""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_FAKE_CLI = """#!{python}
import json, os, sys
args = sys.argv[1:]
body = open(args[args.index("--body-file") + 1], encoding="utf-8").read() if "--body-file" in args else ""
with open(os.environ["WORKRO_TEST_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": args, "body": body}}) + "\\n")
mode = open(os.environ["WORKRO_TEST_MODE"], encoding="utf-8").read().strip()
if mode == "ok":
    sys.stdout.write(json.dumps({{"ok": True, "id": "msg-1"}}) + "\\n"); sys.exit(0)
if mode == "error":
    sys.stdout.write(json.dumps({{"ok": False, "error": {{"code": "no_active_sender_terminal", "message": "no sender"}}}}) + "\\n"); sys.exit(2)
if mode == "rubbish":
    sys.stdout.write("not-json-rubbish\\n"); sys.exit(0)
if mode == "bad_utf8":
    sys.stdout.buffer.write(b"\\xff\\xfe\\x00bad"); sys.exit(0)
sys.exit(1)
"""


def _fields(**extra):
    return {"phase": "ship", "state": "succeeded", "reason": "merged_and_deployed", "repo": "example/demo", **extra}


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.run_dir = self.root / "run"
        self.log_path = self.root / "calls.jsonl"
        self.mode_path = self.root / "mode.txt"
        self.mode_path.write_text("ok", encoding="utf-8")
        self.cli_path = self.root / "fake-orca"
        self.cli_path.write_text(_FAKE_CLI.format(python=sys.executable), encoding="utf-8")
        self.cli_path.chmod(0o755)

    def _env(self, *, session="caller-1", cli=None, extra=None):
        env = {
            "PATH": os.environ.get("PATH", ""),
            "ORCA_CLI_COMMAND": str(self.cli_path if cli is None else cli),
            "WORKRO_TEST_LOG": str(self.log_path),
            "WORKRO_TEST_MODE": str(self.mode_path),
        }
        if session is not None:
            env["ORCA_AGENT_SESSION_ID"] = session
        if extra:
            env.update(extra)
        return env

    def _calls(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line]

    def _set_mode(self, mode):
        self.mode_path.write_text(mode, encoding="utf-8")

    def test_t1_sends_once_to_origin_with_report_body(self):
        from workro import notify

        for idx, origin in enumerate(("origin-alpha-1", "origin-beta-2"), start=1):
            run_dir = self.root / f"run-t1-{idx}"
            self.log_path.unlink(missing_ok=True)
            outcome = notify.notify(
                run_dir, _fields(next_step="sign off PR #7"), origin=origin, message_type="handoff",
                env=self._env(session="caller-9"), stdout=io.StringIO(), stderr=io.StringIO(),
            )
            self.assertEqual(outcome, "sent")
            calls = self._calls()
            self.assertEqual(len(calls), 1)
            argv = calls[0]["argv"]
            self.assertEqual(argv[:2], ["orchestration", "send"])
            self.assertEqual(argv[argv.index("--to") + 1], f"orca_session_id:{origin}")
            self.assertEqual(argv[argv.index("--type") + 1], "handoff")
            self.assertNotIn("bot:", " ".join(argv))
            report_text = (run_dir / "report.md").read_text(encoding="utf-8")
            self.assertEqual(calls[0]["body"], report_text)
            self.assertIn("next: sign off PR #7", report_text.splitlines()[0])

    def test_subject_and_first_line_say_the_outcome_in_place_of_phase_and_state(self):
        from workro import notify

        lines = ["", "- repo: example/demo", "- phase: ship", "- state: succeeded", "- reason: ok", "- next_step: LINK"]
        for name, extra, subject, first in (
            ("with", {"outcome": "live"}, "example/demo live", "example/demo live (ok); next: LINK."),
            ("without", {}, "example/demo ship succeeded", "example/demo ship succeeded (ok); next: LINK."),
        ):
            with self.subTest(case=name):
                notify.notify(self.root / name, _fields(reason="ok", next_step="LINK", **extra), "origin-1", "handoff",
                              env=self._env())
                call = self._calls()[-1]
                self.assertEqual(call["argv"][call["argv"].index("--subject") + 1], subject)
                self.assertEqual(call["body"].splitlines()[:-1], [first, *lines])
        with self.assertRaisesRegex(ValueError, "outcome"):
            notify.write_report(self.root / "bad", _fields(outcome="two\nlines"))

    def test_t2_same_session_and_no_origin_skip_send_and_print_report(self):
        from workro import notify

        for label, origin, expected in (("same", "caller-1", "same_session"), ("none", None, "no_origin"), ("malformed", "BAD_UPPER_ID", "no_origin")):
            run_dir = self.root / f"run-t2-{label}"
            out, err = io.StringIO(), io.StringIO()
            outcome = notify.notify(
                run_dir, _fields(), origin=origin, message_type="handoff",
                env=self._env(session="caller-1"), stdout=out, stderr=err,
            )
            self.assertEqual(outcome, expected)
            self.assertEqual(self._calls(), [])
            self.assertEqual(out.getvalue(), (run_dir / "report.md").read_text(encoding="utf-8"))
            if label == "malformed":
                self.assertIn("origin", err.getvalue())
                self.assertNotIn("BAD_UPPER_ID", err.getvalue())

        bad_err = io.StringIO()
        self.assertIsNone(notify.origin_from_env({"ORCA_AGENT_SESSION_ID": "Not_Valid!"}, stderr=bad_err))
        self.assertIn("ORCA_AGENT_SESSION_ID", bad_err.getvalue())
        self.assertNotIn("Not_Valid!", bad_err.getvalue())
        self.assertEqual(notify.origin_from_env({"ORCA_AGENT_SESSION_ID": "a-1" + "0" * 61}), "a-1" + "0" * 61)
        self.assertIsNone(notify.origin_from_env({"ORCA_AGENT_SESSION_ID": "a" * 65}, stderr=io.StringIO()))

    def test_t3_cli_error_missing_timeout_and_rubbish(self):
        from workro import notify

        for name, mode, cli, limit, expected in (
            ("error", "error", None, 5.0, "failed"),
            ("missing", "ok", self.root / "does-not-exist", 5.0, "failed"),
            ("rubbish", "rubbish", None, 5.0, "unknown"),
            ("bad_utf8", "bad_utf8", None, 5.0, "unknown"),
        ):
            with self.subTest(case=name):
                run_dir = self.root / f"run-t3-{name}"
                self._set_mode(mode)
                outcome = notify.notify(
                    run_dir, _fields(reason=f"case_{name}"), origin="origin-3", message_type="handoff",
                    timeout_s=limit, env=self._env(session="caller-3", cli=cli), stdout=io.StringIO(), stderr=io.StringIO(),
                )
                self.assertEqual(outcome, expected)
                self.assertTrue((run_dir / "report.md").is_file())

        with mock.patch.object(notify.subprocess, "run", side_effect=subprocess.TimeoutExpired("orca", 0.3)) as run:
            outcome = notify.notify(self.run_dir, _fields(), "origin-3", "handoff", timeout_s=0.3, env=self._env())
        self.assertEqual(run.call_args.kwargs["timeout"], 0.3)
        self.assertEqual(outcome, "unknown")
        self.assertTrue((self.run_dir / "report.md").is_file())
        self.assertEqual(json.loads((self.run_dir / "notify.json").read_text())["error"], "TimeoutExpired")

    def test_t4_dedup_after_sent_unknown_failed_and_changed_report(self):
        from workro import notify

        env = self._env(session="caller-4")
        fields_a, fields_b = _fields(reason="first_state"), _fields(reason="second_state")

        self._set_mode("ok")
        self.assertEqual(notify.notify(self.run_dir, fields_a, origin="origin-4", message_type="handoff", env=env), "sent")
        self.assertEqual(notify.notify(self.run_dir, fields_a, origin="origin-4", message_type="handoff", env=env), "sent")
        self.assertEqual(len(self._calls()), 1)

        run_unk = self.root / "run-unk"
        self.log_path.unlink(missing_ok=True)
        for fields, mode, expected, calls, unanswered in (
            (fields_a, "rubbish", "unknown", 1, 1),
            (fields_a, "error", "failed", 2, 1),
            (fields_a, "rubbish", "unknown", 3, 2),
            (fields_a, "rubbish", "unknown", 4, 3),
            (fields_a, "ok", "unknown", 4, 3),
            (fields_b, "rubbish", "unknown", 5, 1),
            (fields_b, "rubbish", "unknown", 6, 2),
        ):
            self._set_mode(mode)
            self.assertEqual(notify.notify(run_unk, fields, origin="origin-4", message_type="handoff", env=env), expected)
            self.assertEqual(len(self._calls()), calls)
            self.assertEqual(json.loads((run_unk / "notify.json").read_text())["unanswered"], unanswered)

        run_fail = self.root / "run-fail"
        self.log_path.unlink(missing_ok=True)
        self._set_mode("error")
        self.assertEqual(notify.notify(run_fail, fields_a, origin="origin-4", message_type="handoff", env=env), "failed")
        self._set_mode("ok")
        self.assertEqual(notify.notify(run_fail, fields_a, origin="origin-4", message_type="handoff", env=env), "sent")
        self.assertEqual(len(self._calls()), 2)

        self.log_path.unlink(missing_ok=True)
        self._set_mode("ok")
        self.assertEqual(notify.notify(self.run_dir, fields_b, origin="origin-4", message_type="handoff", env=env), "sent")
        self.assertEqual(len(self._calls()), 1)

    def test_t5_orca_token_and_code_env_vars_never_leak(self):
        from workro import notify

        secret_keys = sorted({
            "ORCA_AGENT_SESSION_SPAWN_TOKEN", "ORCA_PAIRING_CODE", "ORCA_SYNTH_TOKEN", "ORCA_SYNTH_CODE",
            *(k for k in os.environ if k.startswith("ORCA_") and ("TOKEN" in k or "CODE" in k)),
        })
        synthetic = {k: f"syn-marker-{idx}" for idx, k in enumerate(secret_keys, start=1)}
        out, err = io.StringIO(), io.StringIO()
        outcome = notify.notify(
            self.run_dir, _fields(), origin="origin-5", message_type="handoff",
            env=self._env(session="caller-5", extra=synthetic), stdout=out, stderr=err,
        )
        self.assertEqual(outcome, "sent")
        self.assertEqual(notify.origin_from_env({"ORCA_AGENT_SESSION_ID": "origin-5", **synthetic}), "origin-5")
        surfaces = [
            (self.run_dir / "report.md").read_text(encoding="utf-8"),
            (self.run_dir / "notify.json").read_text(encoding="utf-8"),
            json.dumps(self._calls()), out.getvalue(), err.getvalue(),
        ]
        for val in synthetic.values():
            for surface in surfaces:
                self.assertNotIn(val, surface)

    def test_t6_hosts_report_and_field_validation(self):
        from workro import notify

        hosts = [
            {"label": "node-a", "commit": "1111111", "drift": 0, "release_hash": "hash-a"},
            {"label": "node-b", "commit": "2222222", "drift": "clean", "release_hash": "hash-b"},
        ]
        report_path = notify.write_report(
            self.run_dir,
            _fields(pr=42, head="aaaa111", merge_commit="bbbb222", hosts=hosts, resume_command="workro resume --run r1", next_step="verify release"),
        )
        text = report_path.read_text(encoding="utf-8")
        for needle in ("ship", "#42", "bbbb222", "node-a", "1111111", "drift=0", "hash-a", "node-b", "2222222", "drift=clean", "hash-b"):
            self.assertIn(needle, text)

        for field_name, payload in (
            ("unexpected", _fields(unexpected="x")),
            ("reason", _fields(reason=["not", "a", "str"])),
            ("head", _fields(head="line1\nline2")),
            ("extra_host", _fields(hosts=[{**hosts[0], "extra_host": "x"}])),
        ):
            with self.subTest(bad=field_name):
                with self.assertRaises(ValueError) as ctx:
                    notify.write_report(self.run_dir, payload)
                self.assertIn(field_name, str(ctx.exception))
                self.assertEqual(report_path.read_text(encoding="utf-8"), text)

    def test_t7_atomic_replace_crash_preserves_old_report_and_mode_0600(self):
        from workro import notify

        report_path = notify.write_report(self.run_dir, _fields(reason="old_report"))
        old_text = report_path.read_text(encoding="utf-8")
        self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)

        seen_tmp = []

        def crash_replace(src, dst):
            seen_tmp.append((Path(src).read_text(encoding="utf-8"), stat.S_IMODE(Path(src).stat().st_mode)))
            raise OSError("simulated crash")

        with mock.patch("workro.notify.os.replace", side_effect=crash_replace):
            with self.assertRaises(OSError):
                notify.write_report(self.run_dir, _fields(reason="new_report"))

        self.assertEqual(len(seen_tmp), 1)
        self.assertIn("new_report", seen_tmp[0][0])
        self.assertEqual(seen_tmp[0][1], 0o600)
        self.assertEqual(report_path.read_text(encoding="utf-8"), old_text)
        self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.run_dir.iterdir()], ["report.md"])

    def test_go_deps_send_every_message_as_handoff(self):
        from workro import cli

        deps = cli._GoDeps.__new__(cli._GoDeps)
        deps.env = self._env(session="caller-8")
        deps.launch_session = {}
        deps.sweeping = False
        for message_type in ("status", "handoff"):
            self.log_path.unlink(missing_ok=True)
            self.assertEqual(deps.notify(self.run_dir, _fields(reason=f"case_{message_type}"), "origin-8", message_type), "sent")
            (call,) = self._calls()
            self.assertEqual(call["argv"][call["argv"].index("--type") + 1], "handoff")

    def test_n5_message_type_has_no_default_and_doc_warns_about_status(self):
        from workro import notify

        sig = inspect.signature(notify.notify)
        self.assertIs(sig.parameters["message_type"].default, inspect.Parameter.empty)
        doc = (notify.notify.__doc__ or "").lower()
        self.assertIn("status", doc)
        self.assertIn("wake", doc)

    def test_t8_report_has_utc_line_dedup_ignores_time(self):
        from workro import notify

        fields = _fields(reason="utc_dedup")
        env = self._env(session="caller-utc")
        self._set_mode("ok")
        t_early = datetime(2024, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
        t_late = datetime(2025, 9, 9, 21, 30, 45, tzinfo=timezone.utc)

        with mock.patch("workro.notify._utc_now", return_value=t_early):
            first_out = notify.notify(
                self.run_dir, fields, origin="origin-utc", message_type="handoff",
                env=env, stdout=io.StringIO(), stderr=io.StringIO(),
            )
            report_early = (self.run_dir / "report.md").read_text(encoding="utf-8")

        self.assertEqual(first_out, "sent")
        self.assertEqual(len(self._calls()), 1)
        utc_lines = [ln for ln in report_early.splitlines() if "UTC" in ln]
        self.assertEqual(utc_lines, ["Written at 2024-03-01T12:00:00Z (UTC)"])

        with mock.patch("workro.notify._utc_now", return_value=t_late):
            second_out = notify.notify(
                self.run_dir, fields, origin="origin-utc", message_type="handoff",
                env=env, stdout=io.StringIO(), stderr=io.StringIO(),
            )
            report_late = (self.run_dir / "report.md").read_text(encoding="utf-8")

        self.assertEqual(second_out, "sent")
        self.assertEqual(len(self._calls()), 1)
        self.assertEqual(
            [ln for ln in report_late.splitlines() if "UTC" in ln],
            ["Written at 2025-09-09T21:30:45Z (UTC)"],
        )

        legacy_digest = hashlib.sha256(notify._render_report(fields).encode("utf-8")).hexdigest()
        run_legacy = self.root / "run-legacy-notify"
        run_legacy.mkdir()
        (run_legacy / "notify.json").write_text(
            json.dumps(
                {
                    "message_type": "handoff",
                    "origin": "origin-utc",
                    "outcome": "sent",
                    "report_sha256": legacy_digest,
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        self.log_path.unlink(missing_ok=True)
        with mock.patch("workro.notify._utc_now", return_value=t_late):
            legacy_out = notify.notify(
                run_legacy, fields, origin="origin-utc", message_type="handoff",
                env=env, stdout=io.StringIO(), stderr=io.StringIO(),
            )
        self.assertEqual(legacy_out, "sent")
        self.assertEqual(self._calls(), [])

    def test_t9_failed_and_unknown_record_bounded_error_line(self):
        from workro import notify

        for name, mode, expected_outcome in (("failed", "error", "failed"), ("unknown", "rubbish", "unknown")):
            with self.subTest(case=name):
                run_dir = self.root / f"run-t9-{name}"
                self._set_mode(mode)
                self.log_path.unlink(missing_ok=True)
                outcome = notify.notify(
                    run_dir, _fields(reason=f"case_{name}"), origin="origin-9", message_type="handoff",
                    env=self._env(session="caller-9"), stdout=io.StringIO(), stderr=io.StringIO(),
                )
                self.assertEqual(outcome, expected_outcome)
                record = json.loads((run_dir / "notify.json").read_text(encoding="utf-8"))
                self.assertEqual(record["outcome"], expected_outcome)
                self.assertIn("error", record)
                self.assertLessEqual(len(record["error"]), 400)
                if name == "failed":
                    self.assertIn("no_active_sender_terminal", record["error"])

    def test_diagnostic_text_cannot_set_an_address_or_trigger_a_forward(self):
        from workro import notify

        env = self._env(extra={"ORCA_PAIRING_CODE": "sample-code", "ORCA_SYNTH_TOKEN": "sample-value"})
        text = b"address=bot:sample sample-code\nsample-value password=sample-password"
        for rc, stdout, stderr, expected, needle in (
            (1, b"", text, "failed", "[REDACTED]"),
            (0, text, b"", "unknown", "[REDACTED]"),
            (1, b"", b"session_caller_unknown: false\nno_active_sender_terminal: true", "failed", "no_active_sender_terminal"),
            (1, b'{"error":{"code":"other","message":"sample-code sample-value"}}', b"", "failed", "other:"),
            (1, b"", b"x" * 500 + b"\nconnection refused", "failed", "connection refused"),
        ):
            with self.subTest(needle=needle, outcome=expected):
                directory = self.root / f"{expected}-{needle[:5]}"
                directory.mkdir()
                (directory / notify.SESSION_BOT_FILENAME).write_text('{"bot":"sample"}')
                reply = subprocess.CompletedProcess([], rc, stdout, stderr)
                with mock.patch.object(notify.subprocess, "run", return_value=reply) as run:
                    self.assertEqual(notify.notify(directory, _fields(), "origin", "handoff", env=env), expected)
                run.assert_called_once()
                raw = (directory / "notify.json").read_text()
                record = json.loads(raw)
                self.assertNotIn("address", record)
                self.assertIn(needle, record["error"])
                self.assertEqual(len(record["error"].splitlines()), 1)
                self.assertLessEqual(len(record["error"]), 400)
                for value in ("sample-code", "sample-value", "sample-password"):
                    self.assertNotIn(value, raw)

    def test_t10_session_caller_unknown_forwards_once_to_session_bot(self):
        from workro import notify

        self.run_dir.mkdir()
        (self.run_dir / notify.SESSION_BOT_FILENAME).write_text('{"bot":"my-bot"}')
        refusal = b'{"ok":false,"error":{"code":"session_caller_unknown","message":"gone"}}'
        replies = [subprocess.CompletedProcess([], 1, refusal), subprocess.CompletedProcess([], 0, b'{"ok":true}')]
        with mock.patch.object(notify.subprocess, "run", side_effect=replies) as run, \
                mock.patch("time.monotonic", side_effect=[10, 10.75]):
            outcome = notify.notify(self.run_dir, _fields(), "origin-10", "handoff", timeout_s=1, env=self._env())
        first, second = run.call_args_list
        self.assertEqual((first.kwargs["timeout"], second.kwargs["timeout"]), (1, 0.25))
        argv = first.args[0].copy()
        self.assertEqual(argv[argv.index("--to") + 1], "orca_session_id:origin-10")
        argv[argv.index("--to") + 1] = "bot:my-bot"
        self.assertEqual(second.args[0], argv)
        self.assertNotIn("--chat", argv)
        self.assertEqual(outcome, "sent")
        record = json.loads((self.run_dir / "notify.json").read_text(encoding="utf-8"))
        self.assertEqual(record.get("address"), "bot:my-bot")
        self.assertNotIn("error", record)

        with mock.patch.object(notify.subprocess, "run", return_value=replies[0]) as run, \
                mock.patch("time.monotonic", side_effect=[10, 11]):
            outcome = notify.notify(self.run_dir, _fields(reason="late"), "origin-10", "handoff", timeout_s=1, env=self._env())
        run.assert_called_once()
        self.assertEqual(outcome, "failed")
        record = json.loads((self.run_dir / "notify.json").read_text())
        self.assertEqual(record["error"], "session_caller_unknown: gone")
        self.assertNotIn("address", record)

    def test_t11_announce_run_notes_session_bot_once(self):
        from workro import cli, notify

        deps = cli._GoDeps.__new__(cli._GoDeps)
        deps.env = self._env(session="caller-bot")
        deps.launch_session = {}
        deps.sweeping = False
        deps._resuming = False
        deps._state_root = str(self.root / "state")
        run_id = "run-bot-note"
        with mock.patch.object(cli.subprocess, "run") as proc_run:
            proc_run.return_value = mock.Mock(
                returncode=0,
                stdout=json.dumps({"result": {"bots": [{"id": "main-bot", "self": True}]}}).encode("utf-8"),
                stderr=b"",
            )
            deps.announce_run(run_id)
            proc_run.assert_called_once()
            self.assertEqual(proc_run.call_args.args[0][1:], ["bot", "list", "--json"])
            self.assertEqual(proc_run.call_args.kwargs["timeout"], 5)
            deps._resuming = True
            proc_run.reset_mock()
            deps.announce_run(run_id)
            proc_run.assert_not_called()
        note = (self.root / "state" / "entry" / run_id / notify.SESSION_BOT_FILENAME).read_text(encoding="utf-8")
        self.assertEqual(json.loads(note)["bot"], "main-bot")

    def test_t12_resumed_sweep_origin_is_caller_failed_without_print(self):
        from workro import notify

        run_dir = self.root / "run-t12"
        out, err = io.StringIO(), io.StringIO()
        env = self._env(session="caller-11")
        outcome = notify.notify(
            run_dir, _fields(), origin="caller-11", message_type="handoff",
            env=env, stdout=out, stderr=err, resumed_by_sweep=True,
        )
        self.assertEqual(outcome, "failed")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(self._calls(), [])
        record = json.loads((run_dir / "notify.json").read_text(encoding="utf-8"))
        self.assertEqual(record["outcome"], "failed")
        self.assertIn("origin matches the calling session", record["error"])
        self.assertEqual(notify.notify(run_dir, _fields(), "caller-11", "handoff", env=self._env()), "sent")
        self.assertEqual(len(self._calls()), 1)


if __name__ == "__main__":
    unittest.main()
