"""The first journal and the run id line of workro go, before the state directory is announced."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests._helpers_s1b_entry import GOAL, EntryDeps, pause_after_drive
from workro import cli, entry, entry_wait

ROOT = Path(__file__).resolve().parent.parent
REPO = entry.GO_REPOS[0]
KILLED = 77
START = ("go", GOAL, "--repo", REPO)
HALT = dict(phase="handoff", status="waiting", reason="halted", next_command="", updates={})


class Deps(EntryDeps):
    """Entry deps that log every step together with the journal that is on disk then."""

    wait_deadline = wait_poll_interval = 0

    def __init__(self, root, now, on_announce=None):
        super().__init__(root)
        self.now, self.on_announce, self.steps = now, on_announce, []

    def clock(self):
        return self.now

    def _step(self, name, run_dir):
        self.steps.append((name, json.loads((Path(run_dir) / "journal.json").read_text()).get("started_at")))

    def announce_run(self, run):
        self._step("line", self.log.parent / "state" / "entry" / run)

    def announce_state_dir(self, state_dir):
        self._step("announce", Path(state_dir).parent)
        if self.on_announce:
            self.on_announce()

    def peer_state_dirs(self):
        return []

    def pull(self, repo, pr):
        return {"state": "closed", "merged": True}

    def handoff(self, run_dir, journal, *, deps):
        self._step("handoff", run_dir)
        return super().handoff(run_dir, journal, deps=deps)


def go(mode, *argv):
    """Run the command line in this process, with the first phase cut short."""
    write = entry._write_json

    def write_then_die(path, document):
        write(path, document)
        os._exit(KILLED)

    stubs = dict(checkout=lambda deps, repo: "", _handoff=lambda self, *a, **kw: dict(HALT), origin=lambda deps: None)
    if mode == "announce":
        stubs["announce_state_dir"] = lambda deps, state_dir: os._exit(KILLED)
    if mode == "noisy":  # A later message must not reach standard output either.
        stubs["_handoff"] = lambda self, *a, **kw: print("later message", file=sys.stderr, flush=True) or dict(HALT)
    with mock.patch.multiple(cli._GoDeps, **stubs), mock.patch.object(cli, "_scan_soon"), \
            mock.patch.object(entry, "_write_json", write_then_die if mode == "journal" else write):
        return cli.main(list(argv))


@mock.patch.object(entry, "_drive", pause_after_drive)
class GoRunIdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.root = self.tmp / "state"
        scan = mock.patch.object(cli, "_scan_soon")
        scan.start()
        self.addCleanup(scan.stop)

    def start(self, deps):
        return entry.start(GOAL, REPO, risk="normal", state_root=self.root, deps=deps)

    def resume(self, run, deps):
        return entry.resume(run, state_root=self.root, deps=deps)

    def runs(self):
        return sorted(path.name for path in (self.root / "entry").glob("*"))

    def journal(self, run):
        return json.loads((self.root / "entry" / run / "journal.json").read_text())

    def go(self, *argv, mode="", redirect="", **kwargs):
        (self.tmp / "config").mkdir(exist_ok=True)
        script = "import sys; from tests.test_go_run_id import go; sys.exit(go(*sys.argv[1:]))"
        command = [sys.executable, "-B", "-c", script, mode, "--state-dir", str(self.root), *argv]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT))),
                   WORKRO_CONFIG_DIR=str(self.tmp / "config"), ORCA_AGENT_SESSION_ID="")
        kwargs.setdefault("stderr", subprocess.PIPE)
        return subprocess.run(["sh", "-c", f'exec "$@" {redirect}', "sh", *command], cwd=ROOT, env=env, text=True,
                              stdout=subprocess.PIPE, timeout=30, **kwargs)

    def test_order_of_the_writes(self):
        writes, write = [], entry._write_json

        def record(path, document):
            if path.name == "journal.json":
                writes.append(document.get("started_at"))
            write(path, document)

        deps = Deps(self.root, 100.0)
        with mock.patch.object(entry, "_write_json", record):
            self.assertEqual(self.start(deps)["reason"], "awaiting_ship")
        self.assertEqual(deps.steps[:3], [("line", None), ("announce", None), ("handoff", 100.0)])
        self.assertIsNone(writes[0])
        self.assertEqual(set(writes[1:]), {100.0})
        run, = self.runs()
        later = Deps(self.root, 900.0)
        self.resume(run, later)
        self.assertEqual((later.steps[0], self.journal(run)["started_at"]), (("line", 100.0), 100.0))

    def test_kill_before_started_at_then_resume(self):
        for mode in ("journal", "announce"):
            with self.subTest(mode=mode):
                before = set(self.runs())
                killed = self.go(*START, mode=mode)
                run, = set(self.runs()) - before
                line = f"workro go: run {run}\n"
                self.assertEqual((killed.returncode, killed.stdout, killed.stderr),
                                 (KILLED, "", line if mode == "announce" else ""))
                self.assertNotIn("started_at", self.journal(run))
                resumed = self.go("go", "--resume", run)
                doc, = map(json.loads, resumed.stdout.splitlines())
                self.assertEqual((resumed.returncode, doc["run"], doc["reason"], resumed.stderr), (20, run, "halted", line))
                self.assertGreater(self.journal(run)["started_at"], (self.root / "entry" / run / "goal.md").stat().st_mtime)

    def test_resumed_run_stays_behind_a_run_that_started_in_between(self):
        def interrupt():
            raise KeyboardInterrupt

        def refuse():
            raise entry.PhaseRefused("registry_unreadable")

        for stop in (interrupt, refuse):
            with self.subTest(stop=stop.__name__):
                before = set(self.runs())
                try:
                    self.assertEqual(self.start(Deps(self.root, 100.0, stop))["reason"], "registry_unreadable")
                except KeyboardInterrupt:
                    pass
                first, = set(self.runs()) - before
                self.assertNotIn("started_at", self.journal(first))
                os.utime(self.root / "entry" / first / "goal.md", (100, 100))
                self.start(Deps(self.root, 200.0))
                peer, = set(self.runs()) - before - {first}
                deps = Deps(self.root, 500.0)
                self.assertEqual(self.resume(first, deps)["reason"], "awaiting_ship")
                self.assertEqual(deps.steps[:3], [("line", None), ("announce", None), ("handoff", 500.0)])
                order = [entry_wait._journal_order_time(self.journal(run), self.root / "entry" / run / "journal.json")
                         for run in (peer, first)]
                self.assertEqual(order, [200.0, 500.0])

    def test_old_journal_in_a_later_phase_keeps_its_form(self):
        self.start(Deps(self.root, 100.0))
        run, = self.runs()
        done = self.journal(run)
        del done["started_at"]
        for phase, status in (("split", "running"), ("split", "waiting"), ("split", "refused"), ("drive", "waiting")):
            with self.subTest(phase=phase, status=status):
                old = dict(done, phase=phase, status=status, specs=[], wave_specs=[], deferred=[], children=[])
                if phase == "drive":
                    old.update((key, done[key]) for key in ("specs", "wave_specs", "deferred"))
                entry._write_json(self.root / "entry" / run / "journal.json", old)
                self.assertEqual(self.resume(run, Deps(self.root, 900.0))["reason"], "awaiting_ship")
                self.assertNotIn("started_at", self.journal(run))

    def test_line_on_stderr_and_single_line_on_stdout(self):
        proc = self.go(*START)
        run, = self.runs()
        doc, = map(json.loads, proc.stdout.splitlines())
        self.assertEqual((proc.returncode, doc["run"], proc.stderr), (20, run, f"workro go: run {run}\n"))

    def test_unusable_stderr_does_not_stop_the_run(self):
        reader, writer = os.pipe()
        os.close(reader)
        self.addCleanup(os.close, writer)
        cases = {"closed": dict(redirect="2>&-"), "broken pipe": dict(stderr=writer)}
        if os.path.exists("/dev/full"):
            cases["full"] = dict(redirect="2>/dev/full")
        for name, kwargs in cases.items():
            with self.subTest(name):
                proc = self.go(*START, mode="noisy", **kwargs)
                doc, = map(json.loads, proc.stdout.splitlines())
                self.assertEqual((proc.returncode, doc["reason"]), (20, "halted"))
                self.assertIn("started_at", self.journal(doc["run"]))

    def test_refused_start_and_failed_first_journal_print_no_line(self):
        proc = self.go("go", GOAL, "--repo", "other/unlisted")
        self.assertEqual((proc.returncode, self.runs()), (1, []))
        self.assertNotIn("workro go: run", proc.stderr)
        deps = Deps(self.root, 100.0)
        with mock.patch.object(entry, "_write_json", side_effect=OSError("disk full")):
            result = self.start(deps)
        self.assertEqual((result["status"], result["reason"], deps.steps), ("refused", "entry_state_unavailable", []))


if __name__ == "__main__":
    unittest.main()