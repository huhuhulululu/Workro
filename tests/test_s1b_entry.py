from __future__ import annotations
import json, os, shutil, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from workro import entry

_GOAL = "Deliver one small module."
_JK = {"run","repo","checkout","base_sha","risk","goal_file","origin","phase","status","reason","next_command","state_dir","plan_dir","specs","deferred","children","merges","hosts"}

class StopLoop(Exception): pass

class _Lock:
    refusal = None
    def __enter__(self): return self
    def __exit__(self, *a): return False

class EntryDeps:
    def __init__(self):
        self.calls = {"split": 0, "drive": 0, "base_sha": 0}
        self.stop_after = self.stop_phase = None
        self.checkout = "/tmp/synth-checkout"
        self.plan_specs = [{"id": "wave-a", "verify": ["echo ok"], "depends_on": []},
                           {"id": "wave-b", "verify": ["echo ok"], "depends_on": ["wave-a"]}]
        self.handoff_raises = self.handoff_bad = None
        self.lock_refusal = None
    def lock(self, _rd):
        L = _Lock(); L.refusal = self.lock_refusal; return L
    def base_sha(self, _r): self.calls["base_sha"] += 1; return "abc123"
    def split(self, *a): self.calls["split"] += 1; return list(self.plan_specs)
    def drive(self, run, specs, journal):
        self.calls["drive"] += 1
        return [{"task": "wave-a", "child_run": "c1", "spec": specs[0], "pr": "1", "head": "h1", "base_sha": "abc123", "risk": "normal"}]
    def manual_command(self, phase, journal): return f"manual:{phase}"
    def phases(self):
        d = self
        def handoff(run_dir, journal, *, deps):
            if d.handoff_raises: raise d.handoff_raises
            bad = {"phase":"handoff","status":"done","reason":"","next_command":"","updates":{"checkout":d.checkout}}
            if d.handoff_bad: bad["extra"] = 1
            return bad
        return {"handoff": handoff}
    def checkpoint(self, stage, **kw):
        if self.stop_after == stage and (self.stop_phase is None or self.stop_phase == kw.get("phase")):
            raise StopLoop

def _deps(): d = EntryDeps(); return SimpleNamespace(lock=d.lock, base_sha=d.base_sha, split=d.split, drive=d.drive, manual_command=d.manual_command, phases=d.phases(), checkpoint=d.checkpoint, _d=d)

class EntryAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="entry-test-"))); self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.root = self.tmp / "state"; self.deps = _deps()
    def _run(self):
        return next(p.name for p in (self.root / "entry").iterdir())
    def _j(self, run):
        return json.loads((self.root / "entry" / run / "journal.json").read_text(encoding="utf-8"))

    def test_happy_path_ends_awaiting_ship(self):
        end = entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)
        self.assertEqual(end["reason"], "awaiting_ship"); self.assertEqual(entry.exit_code(end), 20)
        self.assertEqual(self.deps._d.calls, {"split": 1, "drive": 1, "base_sha": 1})
        run = self._run(); j = self._j(run); self.assertEqual(set(j), _JK)
        self.assertNotIn(_GOAL, (self.root / "entry" / run / "journal.json").read_text(encoding="utf-8"))
        self.assertEqual(j["deferred"], ["wave-b"])
        self.assertEqual(json.loads(Path(j["specs"][0]).read_text(encoding="utf-8"))["verify"][:2], list(entry.PINNED_VERIFY))

    def test_resume_repeats_split_only_before_journal_write(self):
        d = self.deps._d; d.stop_after, d.stop_phase = "after_result", "split"
        with self.assertRaises(StopLoop): entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)
        run = self._run(); self.assertEqual(d.calls["split"], 1); self.assertEqual(self._j(run)["phase"], "split")
        d.stop_after = d.stop_phase = None; entry.resume(run, state_root=self.root, deps=self.deps)
        self.assertEqual(d.calls["split"], 2)

    def test_resume_after_split_write_does_not_repeat_split(self):
        d = self.deps._d; d.stop_after, d.stop_phase = "after_write", "split"
        with self.assertRaises(StopLoop): entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)
        run = self._run(); self.assertEqual(d.calls["split"], 1); self.assertEqual(self._j(run)["phase"], "drive")
        entry.resume(run, state_root=self.root, deps=self.deps)
        self.assertEqual(d.calls, {"split": 1, "drive": 1, "base_sha": 1})

    def test_repo_not_enabled(self):
        end = entry.start(_GOAL, "other/Repo", risk="normal", state_root=self.root, deps=self.deps)
        self.assertEqual(end["reason"], "repo_not_enabled"); self.assertFalse((self.root / "entry").exists())

    def test_missing_phase(self):
        entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)
        run = self._run(); j = self._j(run); j["phase"] = "missing"
        (self.root / "entry" / run / "journal.json").write_text(json.dumps(j), encoding="utf-8")
        self.assertEqual(entry.resume(run, state_root=self.root, deps=self.deps)["reason"], "phase_not_installed")

    def test_malformed_phase_result(self):
        self.deps._d.handoff_bad = True
        end = entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)
        run = self._run()
        self.assertEqual(end["reason"], "invalid_phase_result"); self.assertEqual(self._j(run)["phase"], "handoff")

    def test_phase_exception(self):
        self.deps._d.handoff_raises = RuntimeError("synthetic")
        end = entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)
        run = self._run()
        self.assertEqual(end["reason"], "RuntimeError"); self.assertEqual(self._j(run)["phase"], "handoff")

    def test_lock_refused(self):
        self.deps._d.lock_refusal = entry._refused("lock_busy")
        self.assertEqual(entry.start(_GOAL, "huhuhulululu/Workro", risk="normal", state_root=self.root, deps=self.deps)["reason"], "lock_busy")

if __name__ == "__main__": unittest.main()