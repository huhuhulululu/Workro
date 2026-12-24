"""Run id on stderr and the initial journal before workro go announces state."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workro import cli, entry, entry_wait
from tests.test_s1b_entry import GOAL, EntryDeps, pause_after_drive


class _AnnouncingDeps(EntryDeps):
    """Entry deps that record announcement order like production go."""

    wait_deadline = 0.0
    wait_poll_interval = entry_wait.DEFAULT_POLL_INTERVAL_S

    def __init__(self, root, *, clock=None, on_announce=None):
        super().__init__(root)
        self._clock = clock or (lambda: 1_700_000_000.0)
        self.on_announce = on_announce
        self.announcements: list[tuple] = []

    def pull(self, repo, pr):
        return {"state": "closed", "merged": True}

    def clock(self):
        return self._clock()

    def announce_state_dir(self, state_dir: str) -> None:
        run_dir = Path(state_dir).parent
        jpath = run_dir / "journal.json"
        doc = json.loads(jpath.read_text(encoding="utf-8"))
        self.announcements.append(("announce", "started_at" in doc, jpath.exists()))
        if self.on_announce is not None:
            self.on_announce(self, state_dir)

    def peer_state_dirs(self):
        return []


class _KillDeps(_AnnouncingDeps):
    def __init__(self, root, kill_stage: str):
        super().__init__(root)
        self.kill_stage = kill_stage

    def checkpoint(self, stage, *, phase=None, journal=None, **kwargs):
        if stage == self.kill_stage and self.kill_stage == "initial_journal":
            os._exit(77)


def _run_kill_subprocess(root: Path, kill_stage: str) -> str:
    script = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from tests.test_go_run_id import _KillDeps\n"
        "from workro import entry\n"
        "from tests.test_s1b_entry import GOAL\n"
        "root = Path(sys.argv[1])\n"
        "deps = _KillDeps(root, sys.argv[2])\n"
        "if sys.argv[2] == 'during_announce':\n"
        "    deps.on_announce = lambda d, s: os._exit(77)\n"
        "entry.start(GOAL, entry.GO_REPOS[0], risk='normal', state_root=root, deps=deps)\n"
    )
    repo = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(repo / "src"), str(repo)))}
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script, str(root), kill_stage],
        timeout=15,
        env=env,
    )
    return proc.returncode


@mock.patch.object(entry, "_drive", pause_after_drive)
class GoRunIdTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name)) / "state"

    def test_initial_journal_on_disk_before_announce_without_started_at(self):
        deps = _AnnouncingDeps(self.root)
        result = entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=self.root, deps=deps)
        self.assertEqual(result["reason"], "awaiting_ship")
        run_dir = next((self.root / "entry").iterdir())
        journal = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertIn("started_at", journal)
        self.assertGreaterEqual(len(deps.announcements), 1)
        self.assertFalse(deps.announcements[0][1])

    def test_started_at_written_once_after_announce_not_at_initial_journal(self):
        writes: list[dict] = []
        orig = entry._write_json

        def recording_write(path, document):
            if Path(path).name == "journal.json":
                writes.append(dict(document))
            return orig(path, document)

        deps = _AnnouncingDeps(self.root)
        with mock.patch.object(entry, "_write_json", side_effect=recording_write):
            entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=self.root, deps=deps)
        self.assertGreaterEqual(len(writes), 2)
        self.assertNotIn("started_at", writes[0])
        self.assertIn("started_at", writes[1])

    def test_kill_after_initial_journal_then_resume(self):
        rc = _run_kill_subprocess(self.root, "initial_journal")
        self.assertEqual(rc, 77)
        run_dir = next((self.root / "entry").iterdir())
        pending = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertNotIn("started_at", pending)
        deps = _AnnouncingDeps(self.root)
        result = entry.resume(run_dir.name, state_root=self.root, deps=EntryDeps(self.root))
        self.assertEqual(result["reason"], "awaiting_ship")
        after = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertIn("started_at", after)

    def test_kill_during_announce_then_resume(self):
        rc = _run_kill_subprocess(self.root, "during_announce")
        self.assertEqual(rc, 77)
        run_dir = next((self.root / "entry").iterdir())
        self.assertNotIn("started_at", json.loads((run_dir / "journal.json").read_text(encoding="utf-8")))
        result = entry.resume(run_dir.name, state_root=self.root, deps=EntryDeps(self.root))
        self.assertEqual(result["reason"], "awaiting_ship")
        self.assertIn("started_at", json.loads((run_dir / "journal.json").read_text(encoding="utf-8")))

    def test_resume_sets_started_at_at_announce_not_goal_mtime(self):
        times = [1_700_000_050.0, 1_700_000_200.0, 1_700_000_500.0]
        idx = {"i": 0}

        def clock():
            i = min(idx["i"], len(times) - 1)
            idx["i"] += 1
            return times[i]

        # Interleaved peer already has started_at at 200.
        peer_dir = self.root / "entry" / "peer-between"
        peer_dir.mkdir(parents=True, mode=0o700)
        (peer_dir / "goal.md").write_text("peer", encoding="utf-8")
        (peer_dir / "journal.json").write_text(
            json.dumps(
                dict(
                    run="peer-between",
                    repo=entry.GO_REPOS[0],
                    checkout="",
                    base_sha="a" * 40,
                    risk="normal",
                    goal_file="goal.md",
                    origin=None,
                    phase="drive",
                    status="running",
                    reason="",
                    next_command="",
                    state_dir=str(peer_dir / "engine"),
                    plan_dir=str(peer_dir / "plan"),
                    specs=[],
                    wave=1,
                    wave_specs=[],
                    deferred=[],
                    children=[],
                    merges={},
                    hosts=[],
                    engine_commit="",
                    engine_prepared=False,
                    split_via="",
                    started_at=1_700_000_200.0,
                ),
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        (peer_dir / "plan").mkdir(exist_ok=True)
        (peer_dir / "engine").mkdir(exist_ok=True)

        rc = _run_kill_subprocess(self.root, "initial_journal")
        self.assertEqual(rc, 77)
        victim = next(p for p in (self.root / "entry").iterdir() if p.name != "peer-between")
        goal_mtime_before = (victim / "goal.md").stat().st_mtime
        idx["i"] = 2
        deps = _AnnouncingDeps(self.root, clock=clock)
        entry.resume(victim.name, state_root=self.root, deps=deps)
        journal = json.loads((victim / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(journal["started_at"], 1_700_000_500.0)
        self.assertNotEqual(journal["started_at"], goal_mtime_before)

    def test_start_and_resume_print_run_id_on_stderr(self):
        err = io.StringIO()
        deps = EntryDeps(self.root)
        deps.run_id_stream = err
        with mock.patch.object(entry, "_drive", pause_after_drive):
            entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=self.root, deps=deps)
        run = next((self.root / "entry").iterdir()).name
        self.assertEqual(err.getvalue().strip(), f"workro go: run {run}")
        err.truncate(0)
        err.seek(0)
        entry.resume(run, state_root=self.root, deps=deps)
        self.assertEqual(err.getvalue().strip(), f"workro go: run {run}")

    def test_cli_stdout_single_json_line(self):
        args = mock.Mock(resume=None, repo=entry.GO_REPOS[0], requirement=GOAL, risk="normal", state_dir=str(self.root))
        waiting = dict(phase="handoff", status="waiting", reason="later", next_command="")
        with mock.patch.object(entry, "start", return_value=waiting):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cli._run_go(args, None, None, None, None)
        self.assertEqual(rc, 20)
        self.assertEqual(len(out.getvalue().splitlines()), 1)

    def test_closed_stderr_does_not_stop_start(self):
        class Broken(io.StringIO):
            def write(self, _):
                raise OSError("broken pipe")

            def flush(self):
                raise OSError("broken pipe")

        deps = EntryDeps(self.root)
        deps.run_id_stream = Broken()
        with mock.patch.object(entry, "_drive", pause_after_drive):
            result = entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=self.root, deps=deps)
        self.assertEqual(result["reason"], "awaiting_ship")

    def test_refused_before_run_dir_prints_no_run_id_line(self):
        config = self.root.parent / "config"
        config.mkdir()
        err = io.StringIO()
        deps = EntryDeps(self.root)
        deps.run_id_stream = err
        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(config)}):
            entry.start(GOAL, "other/Repo", risk="normal", state_root=self.root, deps=deps)
        self.assertEqual(err.getvalue(), "")

    def test_legacy_drive_journal_without_started_at_unchanged_on_resume(self):
        run_dir = self.root / "entry" / "legacy1"
        for name in ("plan", "engine"):
            (run_dir / name).mkdir(parents=True, mode=0o700)
        (run_dir / "goal.md").write_text(GOAL, encoding="utf-8")
        journal = dict(
            run="legacy1",
            repo=entry.GO_REPOS[0],
            checkout="",
            base_sha="b" * 40,
            risk="normal",
            goal_file="goal.md",
            origin=None,
            phase="drive",
            status="waiting",
            reason="awaiting_ship",
            next_command="manual resume legacy1",
            state_dir=str(run_dir / "engine"),
            plan_dir=str(run_dir / "plan"),
            specs=[],
            wave=1,
            wave_specs=[],
            deferred=[],
            children=[],
            merges={},
            hosts=[],
            engine_commit="",
            engine_prepared=False,
            split_via="",
        )
        (run_dir / "journal.json").write_text(json.dumps(journal, sort_keys=True), encoding="utf-8")
        err = io.StringIO()
        deps = EntryDeps(self.root)
        deps.run_id_stream = err
        deps.phases["handoff"] = lambda *a, **kw: dict(phase="handoff", status="done", reason="", next_command="", updates={})
        with mock.patch.object(entry, "_drive", pause_after_drive):
            entry.resume("legacy1", state_root=self.root, deps=deps)
        saved = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        self.assertNotIn("started_at", saved)
        self.assertIn("workro go: run legacy1", err.getvalue())

    def test_failed_initial_journal_refuses_start(self):
        deps = EntryDeps(self.root)
        with mock.patch.object(entry, "_write_json", side_effect=OSError("disk full")):
            result = entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=self.root, deps=deps)
        self.assertEqual(result["reason"], "entry_state_unavailable")


if __name__ == "__main__":
    unittest.main()