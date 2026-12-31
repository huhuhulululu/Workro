"""Every end of a ``workro go`` run sends its starter one message that wakes it."""
import contextlib
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests._helpers_s1b_entry import EntryDeps, start, write_plan_specs
from workro import cli, entry, entry_wait, notify

REPO = entry.GO_REPOS[0]
ONE = [{"id": "a"}]
CHAIN = [{"id": "a"}, {"id": "b", "depends_on": ["a"]}]
MERGED, HEAD = "a" * 40, "b" * 40
_UTC_WRITTEN_LINE = re.compile(
    r"(?<![^\n])Written at ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z) \(UTC\)\n\Z")


def _assert_reports_equal_except_utc(case, left, right):
    """Compare every character of two reports except the time in their last line."""
    masked = []
    for label, report in (("left", left), ("right", right)):
        case.assertEqual(report.count("Written at"), 1, f"{label} report must contain one written line")
        case.assertRegex(report, _UTC_WRITTEN_LINE, f"{label} report must end with a UTC written line")
        start, end = _UTC_WRITTEN_LINE.search(report).span(1)
        datetime.strptime(report[start:end], "%Y-%m-%dT%H:%M:%SZ")  # Refuses a time that does not exist.
        masked.append(report[:start] + "<time>" + report[end:])
    case.assertEqual(*masked)


class TellsOriginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.sent, self.send, self.specs = [], "ok", ONE
        self.now, self.contains, self.deployed = 1000.0, True, "ok"
        self.split_error = self.drive_error = None
        self.wave2_drive_error = None
        self.pull = {"state": "closed", "merged": True, "head": {"sha": HEAD}, "merge_commit_sha": MERGED,
                     "html_url": "https://example.invalid/pull/7"}
        done = dict(phase="handoff", status="done", reason="", next_command="", updates={})
        stubs = dict(
            parts_as_runs=False,  # These tests keep the waves of old runs.
            checkout=lambda deps, repo: str(self.root), _handoff=lambda go, *a, **kw: dict(done),
            prepare_engine=lambda deps, *a, **kw: ("", False), engine_commit=lambda deps, journal: "",
            base_sha=lambda deps, repo: "1" * 40, base_contains=lambda deps, *a: self.contains,
            split=self.split, drive=self.drive, pull=lambda deps, repo, pr: dict(self.pull),
            landing=lambda deps, repo, head: None,
            deploy=self.deploy, deploy_command=lambda deps, commit: "deploy by hand",
            request_signature=mock.Mock(side_effect=AssertionError("signature")),
            ship=mock.Mock(side_effect=AssertionError("ship")),
            announce_state_dir=lambda deps, path: None, peer_state_dirs=lambda deps: [],
            clock=lambda deps: self.now, sleep=self.sleep)
        orca = SimpleNamespace(run=self.orca, TimeoutExpired=subprocess.TimeoutExpired)
        self.bot_list = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=b'{"result":{"bots":[]}}'))
        lookup = SimpleNamespace(run=self.bot_list, TimeoutExpired=subprocess.TimeoutExpired)
        for patch in (mock.patch.multiple(cli._GoDeps, **stubs), mock.patch.object(notify, "subprocess", orca),
                      mock.patch.object(cli, "subprocess", lookup), mock.patch.object(cli, "_scan_soon"),
                      mock.patch.object(cli.ship, "Hosted", return_value=mock.Mock(host="example.invalid")),
                      mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.root / "cfg"), "ORCA_CLI_COMMAND": "orca",
                                                   "WORKRO_STATE_DIR": str(self.root / "state")})):
            patch.start()
            self.addCleanup(patch.stop)

    def split(self, goal, repo, checkout, base, plan_dir, risk):
        if self.split_error:
            raise self.split_error
        return write_plan_specs(plan_dir, self.specs)

    def drive(self, run, specs, journal):
        if self.drive_error:
            raise self.drive_error
        if journal.get("wave", 1) > 1:
            report = (self.run_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("- reason: wave_merged", report)
            if self.wave2_drive_error:
                raise self.wave2_drive_error
        rows = []
        for index, spec in enumerate(specs, 1):
            task = Path(spec).stem.removesuffix(".spec")
            rows.append(dict(task=task, child_run=f"{run}-{index}", spec=spec, pr=6 + index, head=HEAD,
                             base_sha=journal["base_sha"], risk="normal"))
        return rows

    def deploy(self, repo, commit, record):
        record("test-target", dict(commit=commit, drift=0, release_sha256="c" * 64))
        return self.deployed

    def sleep(self, seconds):
        self.now += seconds

    def orca(self, argv, **kwargs):
        value = lambda flag: argv[argv.index(flag) + 1]
        self.assertEqual(argv[1:3], ["orchestration", "send"])
        body = Path(value("--body-file")).read_bytes().decode("utf-8")  # Text mode would hide a CR.
        fields = dict(line[2:].split(": ", 1) for line in body.splitlines() if line.startswith("- ") and ": " in line)
        self.sent.append(dict(fields, to=value("--to"), type=value("--type"), report=body))
        if self.send == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        return SimpleNamespace(returncode=int(self.send == "failed"), stdout=b'{"ok": true}', stderr=b"")

    def go(self, *argv, caller):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"ORCA_AGENT_SESSION_ID": caller}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["go", *argv])
        self.out = out.getvalue()
        doc = json.loads(self.out.splitlines()[-1])
        return code, doc["phase"], doc["status"], doc["reason"], doc

    def begin(self, origin="starter-1"):
        """Start a run for ``origin`` that stops, unreported, before its split."""
        self.sent.clear()
        halt = dict(phase="handoff", status="waiting", reason="handed_off:worker-1", next_command="", updates={})
        with mock.patch.object(cli._GoDeps, "_handoff", lambda go, *a, **kw: halt):
            doc = self.go("Deliver.", "--repo", REPO, caller=origin)[-1]
        self.assertEqual((self.sent, len(self.out.splitlines())), ([], 1))
        self.run_id = doc["run"]
        self.run_dir = self.root / "state" / "entry" / self.run_id

    def resume(self, caller="worker-1"):
        return self.go("--resume", self.run_id, caller=caller)

    def assert_told(self, phase, state, reason, command=None):
        (message,) = self.sent
        self.assertEqual((message["to"], message["type"], message["repo"]), ("orca_session_id:starter-1", "handoff", REPO))
        self.assertEqual((message["phase"], message["state"], message["reason"]), (phase, state, reason))
        if command is None:
            self.assertIn(f"--resume {self.run_id}", message["resume_command"])
        else:
            self.assertEqual(message.get("resume_command", ""), command)

    def refuse(self, reason):
        return entry.PhaseRefused(reason, f"workro go --resume {self.run_id}")

    def blocked(self):
        return mock.patch.object(entry_wait, "_find_blockers", return_value={"peer": ((), "waiting for run peer")})

    def test_split_drive_wait_and_next_wave_tell_once(self):
        def split():
            self.split_error = self.refuse("plan_rejected")

        def drive():
            self.drive_error = self.refuse("writer_failed")

        def next_wave():
            self.specs, self.contains = CHAIN, False

        for arrange, blocked, expected in (
                (split, False, ("split", "refused", "plan_rejected")), (drive, False, ("drive", "refused", "writer_failed")),
                (lambda: None, True, ("drive", "waiting", "awaiting_files")),
                (next_wave, False, ("ship", "refused", "base_missing_merge"))):
            with self.subTest(expected=expected):
                self.split_error = self.drive_error = None
                self.begin()
                arrange()
                with self.blocked() if blocked else contextlib.nullcontext():
                    for _ in range(2):  # The second pass ends with the same result.
                        self.assertEqual(self.resume()[:4], (20 if blocked else 1, *expected))
                        self.assert_told(*expected)

    def test_ship_results_tell_once(self):
        for deployed, merged, expected, command in (
                ("ok", True, ("succeeded", "ok"), ""), ("stops_at_merge", True, ("waiting", "deploy_by_hand"), "deploy by hand"),
                ("ok", False, ("refused", "pr_not_open"), None)):
            with self.subTest(expected=expected):
                self.deployed, self.pull["merged"] = deployed, merged
                self.begin()
                for _ in range(2):
                    self.resume()
                    # The one message also shows that split and drive sent nothing on the way.
                    self.assert_told("ship", *expected, command)
                self.assertEqual(self.sent[0]["pr"], "#7")

    def test_ship_phase_that_raises_is_told(self):
        self.begin()
        self.deployed = "stops_at_merge"
        with mock.patch.object(cli._GoDeps, "deploy_command", side_effect=self.refuse("engine_deploy_root_unset")):
            self.resume()
        self.assert_told("ship", "refused", "engine_deploy_root_unset")

    def test_two_waves_notify_starter_once_at_true_end(self):
        self.specs = CHAIN
        report_reasons = []
        real_write = notify.write_report

        def record_write(directory, fields):
            report_reasons.append(fields.get("reason"))
            return real_write(directory, fields)

        self.begin()
        with mock.patch.object(notify, "write_report", side_effect=record_write):
            expected = self.resume()
        self.assertIn("wave_merged", report_reasons)
        self.assertEqual(len(self.sent), 1)
        self.assert_told("ship", "succeeded", "ok", "")
        self.assertEqual(self.resume()[:4], expected[:4])

    def test_two_waves_drive_refusal_tells_once(self):
        self.specs = CHAIN
        self.begin()
        self.wave2_drive_error = self.refuse("writer_failed")
        self.assertEqual(self.resume()[:4], (1, "drive", "refused", "writer_failed"))
        self.assertEqual(len(self.sent), 1)
        self.assert_told("drive", "refused", "writer_failed")

    def test_two_waves_prepare_refusal_tells_once(self):
        self.specs = CHAIN
        self.contains = False
        self.begin()
        self.assertEqual(self.resume()[:4], (1, "ship", "refused", "base_missing_merge"))
        self.assertEqual(len(self.sent), 1)
        self.assert_told("ship", "refused", "base_missing_merge")

    def test_failed_final_notify_retried_once_per_resume(self):
        def finish_once():
            self.send = "failed"
            self.begin()
            return self.resume()

        expected = finish_once()
        self.assertEqual((expected[:4], len(self.sent)), ((0, "ship", "done", "ok"), 1))
        record = json.loads((self.run_dir / "notify.json").read_text(encoding="utf-8"))
        self.assertEqual(record["outcome"], "failed")
        self.assertIn("error", record)
        first_message = self.sent[0]
        self.send = "ok"
        self.assertEqual(self.resume(caller="worker-2")[:4], expected[:4])
        self.assertEqual(len(self.sent), 2)
        retried_message = self.sent[1]
        for field in ("phase", "state", "reason", "repo", "pr", "head", "merge_commit"):
            self.assertEqual(retried_message.get(field), first_message.get(field), field)
        first_hosts = [line for line in first_message["report"].splitlines() if line.startswith("- test-target:")]
        retried_hosts = [line for line in retried_message["report"].splitlines() if line.startswith("- test-target:")]
        self.assertTrue(first_hosts)
        self.assertEqual(retried_hosts, first_hosts)
        _assert_reports_equal_except_utc(self, retried_message["report"], first_message["report"])
        journal = json.loads((self.run_dir / "journal.json").read_text(encoding="utf-8"))
        fields = entry._report_fields(journal, dict(phase="ship", status="done", reason="ok", next_command=""))
        t_early = datetime(2024, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
        t_late = datetime(2025, 9, 9, 21, 30, 45, tzinfo=timezone.utc)
        for label, times in (("different_seconds", (t_early, t_late)), ("same_second", (t_early, t_early))):
            with self.subTest(utc_clock=label):
                stamp = iter(times)
                a_dir, b_dir = self.run_dir / f"utc-{label}-a", self.run_dir / f"utc-{label}-b"
                a_dir.mkdir()
                b_dir.mkdir()
                with mock.patch("workro.notify._utc_now", side_effect=lambda: next(stamp)):
                    notify.write_report(a_dir, fields)
                    notify.write_report(b_dir, fields)
                report_a = (a_dir / "report.md").read_bytes().decode("utf-8")
                report_b = (b_dir / "report.md").read_bytes().decode("utf-8")
                if label == "different_seconds":
                    self.assertNotEqual(report_a, report_b)
                _assert_reports_equal_except_utc(self, report_a, report_b)
        footer = "Written at 2025-01-01T00:00:00Z (UTC)"
        for bad in (report_b.replace("\n", "\f", 1), report_b.replace("\n", "\r\n", 1), report_b + footer + " \n",
                    report_b + footer + "\n", report_b.replace("Z (UTC)", " (UTC)"), report_b[:-1]):
            with self.subTest(bad=bad), self.assertRaises(AssertionError):
                _assert_reports_equal_except_utc(self, report_a, bad)
        self.assertEqual(json.loads((self.run_dir / "notify.json").read_text(encoding="utf-8"))["outcome"], "sent")
        calls = list(self.sent)
        self.sent.clear()
        self.assertEqual(self.resume(caller="worker-3")[:4], expected[:4])
        self.assertEqual(self.sent, [])
        self.sent = calls
        for send in ("timeout",):
            with self.subTest(outcome="unknown", send=send):
                self.send = send
                self.assertEqual(finish_once()[:4], expected[:4])
                self.run_dir.joinpath("notify.json").write_text(
                    json.dumps({**record, "outcome": "unknown"}, sort_keys=True) + "\n", encoding="utf-8")
                self.sent.clear()
                self.assertEqual(self.resume(caller="worker-4")[:4], expected[:4])
                self.assertEqual(self.sent, [])

    def test_failed_retry_tries_again_on_next_resume(self):
        self.send = "failed"
        self.begin()
        expected = self.resume()[:4]
        self.assertEqual(len(self.sent), 1)
        self.resume(caller="worker-2")
        self.assertEqual(len(self.sent), 2)
        self.send = "failed"
        self.sent.clear()
        self.assertEqual(self.resume(caller="worker-3")[:4], expected)
        self.assertEqual(len(self.sent), 1)

    def test_finished_run_resume_by_starter_sends_nothing(self):
        self.send = "failed"
        self.begin()
        expected = self.resume()[:4]
        record_path = self.run_dir / "notify.json"
        self.assertEqual(json.loads(record_path.read_text(encoding="utf-8"))["outcome"], "failed")
        self.sent.clear()
        self.assertEqual(self.resume(caller="starter-1")[:4], expected)
        self.assertEqual(self.sent, [])
        self.assertEqual(json.loads(record_path.read_text(encoding="utf-8"))["outcome"], "failed")
        self.send = "ok"
        self.assertEqual(self.resume(caller="worker-2")[:4], expected)
        self.assertEqual(len(self.sent), 1)

    def test_missing_or_bad_notify_record_sends_nothing(self):
        self.begin()
        expected = self.resume()[:4]
        for mutate in (lambda: (self.run_dir / "notify.json").unlink(),
                       lambda: self.run_dir.joinpath("notify.json").write_text("not-json", encoding="utf-8")):
            with self.subTest(mutate=mutate.__name__ if hasattr(mutate, "__name__") else "mut"):
                mutate()
                self.sent.clear()
                self.assertEqual(self.resume(caller="worker-9")[:4], expected)
                self.assertEqual(self.sent, [])

    def test_single_wave_still_tells_once(self):
        self.begin()
        expected = self.resume()
        self.assert_told("ship", "succeeded", "ok", "")
        self.assertEqual(self.resume()[:4], expected[:4])
        self.assertEqual(len(self.sent), 1)

    def test_unavailable_bot_list_does_not_interrupt_start(self):
        for reply in (b'{"result":[{}]}', b'{"result":{"bots":[]}}', b'\xff',
                      b'{"result":{"bots":[{"self":false,"id":"other"}]}}',
                      subprocess.TimeoutExpired("orca", 5), OSError()):
            with self.subTest(reply=reply):
                self.bot_list.side_effect = [SimpleNamespace(returncode=0, stdout=reply) if isinstance(reply, bytes) else reply]
                self.begin()
                self.assertFalse((self.run_dir / notify.SESSION_BOT_FILENAME).exists())
                self.assertEqual(self.resume()[:4], (0, "ship", "done", "ok"))
                self.assert_told("ship", "succeeded", "ok", "")

    def test_resume_with_another_result_tells_again(self):
        self.begin()
        self.drive_error = self.refuse("first")
        self.resume()
        self.sent.clear()
        self.drive_error = self.refuse("second")
        self.resume()
        self.assert_told("drive", "refused", "second")

    def test_failed_message_changes_nothing(self):
        def outcome():
            self.begin()
            self.drive_error = self.refuse("writer_failed")
            result = self.resume()
            journal = json.loads((self.run_dir / "journal.json").read_text())
            return result[:4], result[-1]["next_command"].replace(self.run_id, "RUN"), journal["status"], journal["reason"]

        expected = outcome()
        self.assertEqual(expected[0], (1, "drive", "refused", "writer_failed"))
        for send in ("failed", "timeout"):
            with self.subTest(send=send):
                self.send = send
                self.assertEqual(outcome(), expected)
                self.assertEqual(len(self.sent), 1)
        with mock.patch.object(cli._GoDeps, "notify", side_effect=RuntimeError("down")) as raising:
            self.assertEqual(outcome(), expected)
            raising.assert_called_once()

    def test_no_origin_or_own_session_prints_the_report(self):
        for origin, caller in (("", "worker-1"), ("starter-1", "starter-1")):
            with self.subTest(origin=origin):
                self.begin(origin)
                self.drive_error = self.refuse("writer_failed")
                self.assertEqual(self.resume(caller)[:4], (1, "drive", "refused", "writer_failed"))
                self.assertEqual(self.sent, [])
                self.assertTrue(self.out.startswith((self.run_dir / "report.md").read_text()))

    def test_text_the_report_refuses_does_not_lose_the_message(self):
        for reason, command, told in (("bad\x1b[0m\nline", "run\nthis", "bad [0m line"), ("", "", "unspecified"),
                                      ("half \ud800", "run \ud800", "half ?")):
            with self.subTest(reason=reason):
                self.begin()
                self.drive_error = entry.PhaseRefused(reason, command)
                self.assertEqual(self.resume()[3], reason)
                self.assert_told("drive", "refused", told, "")

    def test_deps_without_notify_keep_working(self):
        deps = EntryDeps(self.root / "plain")
        deps.drive = mock.Mock(side_effect=entry.PhaseRefused("writer_failed"))
        self.assertEqual(start(self.root / "plain", deps)["reason"], "writer_failed")


if __name__ == "__main__":
    unittest.main()
