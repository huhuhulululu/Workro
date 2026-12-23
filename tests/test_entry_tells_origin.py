"""Every end of a ``workro go`` run sends its starter one message that wakes it."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_s1b_entry import EntryDeps, start, write_plan_specs
from workro import cli, entry, entry_wait, notify

REPO = entry.GO_REPOS[0]
ONE = [{"id": "a"}]
CHAIN = [{"id": "a"}, {"id": "b", "depends_on": ["a"]}]
MERGED, HEAD = "a" * 40, "b" * 40


class TellsOriginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.sent, self.send, self.specs = [], "ok", ONE
        self.now, self.contains, self.deployed = 1000.0, True, "ok"
        self.split_error = self.drive_error = None
        self.refuse_second_wave = False
        self.pull = {"state": "closed", "merged": True, "head": {"sha": HEAD}, "merge_commit_sha": MERGED,
                     "html_url": "https://example.invalid/pull/7"}
        done = dict(phase="handoff", status="done", reason="", next_command="", updates={})
        stubs = dict(
            checkout=lambda deps, repo: str(self.root), _handoff=lambda go, *a, **kw: dict(done),
            prepare_engine=lambda deps, *a, **kw: ("", False), engine_commit=lambda deps, journal: "",
            base_sha=lambda deps, repo: "1" * 40, base_contains=lambda deps, *a: self.contains,
            split=self.split, drive=self.drive, pull=lambda deps, repo, pr: dict(self.pull),
            deploy=lambda deps, *a: self.deployed, deploy_command=lambda deps, commit: "deploy by hand",
            request_signature=mock.Mock(side_effect=AssertionError("signature")),
            ship=mock.Mock(side_effect=AssertionError("ship")),
            announce_state_dir=lambda deps, path: None, peer_state_dirs=lambda deps: [],
            clock=lambda deps: self.now, sleep=self.sleep)
        orca = SimpleNamespace(run=self.orca, TimeoutExpired=subprocess.TimeoutExpired)
        for patch in (mock.patch.multiple(cli._GoDeps, **stubs), mock.patch.object(notify, "subprocess", orca),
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
        if "-w" in run and self.refuse_second_wave:
            raise self.refuse("writer_failed")
        if self.drive_error:
            raise self.drive_error
        task = Path(specs[0]).stem.removesuffix(".spec")
        return [dict(task=task, child_run=f"{run}-1", spec=specs[0], pr=7, head=HEAD, base_sha="1" * 40, risk="normal")]

    def sleep(self, seconds):
        self.now += seconds

    def orca(self, argv, **kwargs):
        value = lambda flag: argv[argv.index(flag) + 1]
        self.assertEqual(argv[1:3], ["orchestration", "send"])
        body = Path(value("--body-file")).read_text(encoding="utf-8")
        fields = dict(line[2:].split(": ", 1) for line in body.splitlines() if line.startswith("- ") and ": " in line)
        self.sent.append(dict(fields, to=value("--to"), type=value("--type")))
        if self.send == "timeout":
            raise subprocess.TimeoutExpired(argv, 30)
        return SimpleNamespace(returncode=int(self.send == "failed"), stdout=b'{"ok": true}')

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

    def test_two_waves_tell_once_after_the_last_wave(self):
        self.specs = CHAIN
        self.begin()
        wave_reports = []
        real_write = entry._write_wave_report

        def track(run_dir, fields):
            wave_reports.append(fields.get("reason"))
            return real_write(run_dir, fields)

        with mock.patch.object(entry, "_write_wave_report", track):
            self.resume()
        self.assertEqual(wave_reports, ["wave_merged"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((self.sent[0]["state"], self.sent[0]["reason"]), ("succeeded", "ok"))

    def test_two_waves_second_drive_refusal_tells_once(self):
        self.specs = CHAIN
        self.begin()
        wave_reports = []
        real_write = entry._write_wave_report

        def track(run_dir, fields):
            wave_reports.append(fields.get("reason"))
            return real_write(run_dir, fields)

        self.refuse_second_wave = True
        with mock.patch.object(entry, "_write_wave_report", track):
            self.resume()
        self.assertEqual(wave_reports, ["wave_merged"])
        self.assertEqual(len(self.sent), 1)
        self.assert_told("drive", "refused", "writer_failed")

    def test_finished_run_retries_failed_final_notify_once(self):
        self.begin()
        self.send = "failed"
        first = self.resume()
        self.assertEqual((first[:4], len(self.sent)), ((0, "ship", "done", "ok"), 1))
        self.sent.clear()
        self.send = "ok"
        second = self.resume()
        self.assertEqual((second[:4], len(self.sent)), (first[:4], 1))
        self.assert_told("ship", "succeeded", "ok", "")
        self.sent.clear()
        self.assertEqual(self.resume()[:4], first[:4])
        self.assertEqual(self.sent, [])

    def test_finished_run_unknown_notify_does_not_retry(self):
        self.begin()
        self.send = "timeout"
        first = self.resume()
        self.assertEqual(json.loads((self.run_dir / "notify.json").read_text(encoding="utf-8"))["outcome"], "unknown")
        self.sent.clear()
        self.send = "ok"
        self.assertEqual(self.resume()[:4], first[:4])
        self.assertEqual(self.sent, [])

    def test_finished_run_failed_notify_retries_on_each_resume(self):
        self.begin()
        self.send = "failed"
        expected = self.resume()[:4]
        self.assertEqual(len(self.sent), 1)
        for _ in range(2):
            self.sent.clear()
            self.assertEqual(self.resume()[:4], expected)
            self.assertEqual(len(self.sent), 1)

    def test_starter_resume_of_finished_run_sends_nothing(self):
        self.begin()
        self.send = "failed"
        self.resume()
        self.sent.clear()
        self.assertEqual(self.resume(caller="starter-1")[:4], (0, "ship", "done", "ok"))
        self.assertEqual(self.sent, [])

    def test_finished_run_bad_notify_record_sends_nothing(self):
        self.begin()
        first = self.resume()
        self.sent.clear()
        for damage in ("", "{", "[]"):
            with self.subTest(damage=damage):
                path = self.run_dir / "notify.json"
                if damage:
                    path.write_text(damage, encoding="utf-8")
                else:
                    path.unlink()
                self.assertEqual(self.resume()[:4], first[:4])
                self.assertEqual(self.sent, [])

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
