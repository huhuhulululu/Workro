import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path

from workro import entry

GOAL = "Deliver one small module."
KEYS = set("run repo checkout base_sha risk goal_file origin phase status reason next_command state_dir plan_dir specs deferred children merges hosts".split())
PHASES = ("handoff", "split", "drive", "ship")
SHIP = dict(phase="ship", status="done", reason="deployed", next_command="", updates={"merges": {"1": "deadbeef"}})


class EntryDeps:
    def __init__(self, root, stop=None):
        self.log = root.parent / "calls.jsonl"
        self.stop = stop
        self.phases = {"handoff": self.handoff, "ship": self.ship}

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def record(self, *args):
        with self.log.open("a") as log:
            print(json.dumps(args, default=str), file=log)

    def lock(self, run_dir):
        return nullcontext()

    def base_sha(self, repo):
        self.record("base_sha", repo)
        return f"{len(self.calls()):040x}"

    def handoff(self, run_dir, journal, *, deps):
        self.record("handoff", run_dir, journal)
        return dict(phase="handoff", status="done", reason="", next_command="", updates={"checkout": str(run_dir / "checkout")})

    def split(self, *args):
        self.record("split", *args)
        return [{"id": "a", "verify": ["echo ok", *entry.PINNED_VERIFY, "echo ok"]}, {"id": "b", "depends_on": ["a"]}]

    def drive(self, run, specs, journal):
        self.record("drive", run, specs, journal)
        return [dict(task="a", child_run="c1", spec=specs[0], pr=1, head="deadbeef", base_sha=journal["base_sha"], risk=journal["risk"])]

    def ship(self, run_dir, journal, *, deps):
        self.record("ship", run_dir, journal)
        if sum(call[0] == "ship" for call in self.calls()) > 2:
            raise RuntimeError("ship loop")
        return SHIP

    def manual_command(self, phase, journal):
        return f"manual {phase} {journal['run']}"

    def checkpoint(self, stage, *, phase, **kwargs):
        if self.stop == (stage, phase):
            os._exit(77)


def start(root, deps):
    return entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=root, deps=deps)


def run_until_stop(root, stage, phase):
    root = Path(root)
    deps = EntryDeps(root, (stage, phase))
    start(root, deps)
    if phase == "ship":
        entry.resume(next((root / "entry").iterdir()).name, state_root=root, deps=deps)


class EntryAcceptanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "state"
        self.deps = EntryDeps(self.root)

    def test_happy_path(self):
        result = start(self.root, self.deps)
        run = next((self.root / "entry").iterdir())
        raw = (run / "journal.json").read_text()
        journal = json.loads(raw)
        self.assertEqual((result["reason"], entry.exit_code(result)), ("awaiting_ship", 20))
        calls = self.deps.calls()
        self.assertEqual([c[0] for c in calls], ["handoff", "base_sha", "split", "drive"])
        self.assertEqual(calls[-1][1:3], [run.name, journal["specs"]])
        self.assertEqual(calls[-1][3]["reason"], "queued_after_merge")
        self.assertEqual(result["next_command"], f"manual resume {run.name}")
        self.assertEqual((run.stat().st_mode & 0o777, (run / "goal.md").read_text()), (0o700, GOAL))
        self.assertEqual(set(journal), KEYS)
        self.assertNotIn(GOAL, raw)
        self.assertEqual((journal["phase"], journal["deferred"]), ("ship", ["b"]))
        spec, = journal["specs"]
        self.assertEqual(json.loads(Path(spec).read_text()), dict(id="a", risk="normal", verify=[*entry.PINNED_VERIFY, "echo ok"]))
        child, = journal["children"]
        self.assertEqual((child["pr"], child["head"]), (1, "deadbeef"))
        end = entry.resume(run.name, state_root=self.root, deps=self.deps)
        self.assertEqual((end, entry.exit_code(end)), (SHIP, 0))

    def test_resume_at_each_journal_boundary(self):
        script = "from tests.test_s1b_entry import run_until_stop; import sys; run_until_stop(*sys.argv[1:])"
        for index, phase in enumerate(PHASES):
            for stage in ("after_result", "after_write"):
                with self.subTest(phase=phase, stage=stage), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve() / "state"
                    deps = EntryDeps(root)
                    process = subprocess.run([sys.executable, "-B", "-c", script, root, stage, phase], timeout=10)
                    self.assertEqual(process.returncode, 77)
                    run = next((root / "entry").iterdir()).name
                    before = [c for c in deps.calls() if c[0] in PHASES]
                    self.assertEqual([c[0] for c in before], list(PHASES[:index + 1]))
                    end = entry.resume(run, state_root=root, deps=deps)
                    if end["reason"] == "awaiting_ship":
                        end = entry.resume(run, state_root=root, deps=deps)
                    calls = deps.calls()
                    resumed = [c for c in calls if c[0] in PHASES][len(before):]
                    self.assertEqual([c[0] for c in resumed], list(PHASES[index + (stage == "after_write"):]))
                    if stage == "after_result":
                        self.assertEqual(resumed[0], before[-1])
                    self.assertEqual(sum(c[0] == "base_sha" for c in calls), 1)
                    self.assertEqual(end, SHIP)
                    journal = json.loads((root / "entry" / run / "journal.json").read_text())
                    self.assertEqual((journal["status"], journal["merges"]), ("done", SHIP["updates"]["merges"]))

    def test_repo_not_enabled(self):
        end = entry.start(GOAL, "other/Repo", risk="normal", state_root=self.root, deps=self.deps)
        self.assertEqual(end["reason"], "repo_not_enabled")
        self.assertFalse(self.root.exists())

    def test_missing_phase(self):
        del self.deps.phases["handoff"]
        end = start(self.root, self.deps)
        run = next((self.root / "entry").iterdir()).name
        self.assertEqual((end["reason"], end["next_command"]), ("phase_not_installed", f"manual handoff {run}"))

    def test_malformed_result(self):
        def bad(run_dir, journal, *, deps):
            self.initial = (run_dir / "journal.json").read_bytes()
            return dict(SHIP, phase="handoff", extra=True)
        self.deps.phases["handoff"] = bad
        self.assertEqual(start(self.root, self.deps)["reason"], "invalid_phase_result")
        self.assertEqual(next((self.root / "entry").glob("*/journal.json")).read_bytes(), self.initial)

    def test_exception(self):
        def fail(*args, **kwargs):
            raise ValueError("synthetic")
        self.deps.phases["handoff"] = fail
        self.assertEqual(entry.exit_code(start(self.root, self.deps)), 1)
        journal = json.loads(next((self.root / "entry").glob("*/journal.json")).read_text())
        self.assertEqual((journal["phase"], journal["status"], journal["reason"]), ("handoff", "refused", "ValueError"))

    def test_lock_refused(self):
        lock = nullcontext()
        lock.refusal = dict(SHIP, status="refused", reason="lock_busy", updates={})
        self.deps.lock = lambda run_dir: lock
        self.assertIs(start(self.root, self.deps), lock.refusal)
        self.assertFalse(self.root.exists())
        self.assertIs(entry.resume("absent", state_root=self.root, deps=self.deps), lock.refusal)

    def test_hard_deps_checkout_origin_and_drive_refusal(self):
        self.deps.checkout = lambda repo: str(self.root / "wt")
        self.deps.origin = lambda: "sess-1"
        self.deps.phases["handoff"] = lambda run_dir, j, *, deps: dict(phase="handoff", status="done", reason="", next_command="", updates={})
        self.deps.split = lambda *a: [{"id": "a", "verify": ["echo ok"]}, {"id": "b", "hard_deps": ["a"]}]
        self.deps.drive = lambda run, specs, j: (_ for _ in ()).throw(entry.PhaseRefused("verify_failed", f"manual resume {run}"))
        end = start(self.root, self.deps)
        run = next((self.root / "entry").iterdir())
        journal = json.loads((run / "journal.json").read_text())
        self.assertEqual((end["phase"], end["status"], end["reason"], end["next_command"]),
                         ("drive", "refused", "verify_failed", f"manual resume {run.name}"))
        self.assertEqual((journal["checkout"], journal["origin"], journal["deferred"]), (str(self.root / "wt"), "sess-1", ["b"]))

    def test_split_risk_floor_and_upgrade(self):
        cases = (
            ("high", [{"id": "a", "risk": "small"}, {"id": "b", "risk": "normal"}, {"id": "c"}], ["high", "high", "high"]),
            ("normal", [{"id": "a", "risk": "small"}, {"id": "b", "risk": "high"}, {"id": "c"}], ["normal", "high", "normal"]),
            ("small", [{"id": "a", "risk": "normal"}], ["normal"]),
        )
        for op_risk, model_specs, expected in cases:
            with self.subTest(op_risk=op_risk), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve() / "state"
                deps = EntryDeps(root)
                deps.split = lambda *a, specs=model_specs: list(specs)
                deps.drive = lambda run, specs, j: [dict(task=Path(s).stem, child_run=f"{run}-{i}", spec=s, pr=i, head="deadbeef",
                                                         base_sha=j["base_sha"], risk=json.loads(Path(s).read_text())["risk"])
                                                    for i, s in enumerate(specs, 1)]
                end = entry.start(GOAL, entry.GO_REPOS[0], risk=op_risk, state_root=root, deps=deps)
                self.assertEqual(end["reason"], "awaiting_ship")
                journal = json.loads(next((root / "entry").glob("*/journal.json")).read_text())
                self.assertEqual([json.loads(Path(s).read_text())["risk"] for s in journal["specs"]], expected)
                self.assertEqual([c["risk"] for c in journal["children"]], expected)
