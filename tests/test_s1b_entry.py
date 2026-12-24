import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from workro import entry
from workro.ledger import Ledger

GOAL = "Deliver one small module."
KEYS = set("run repo checkout base_sha risk goal_file origin started_at auto_resume phase status reason next_command state_dir plan_dir specs wave wave_specs deferred children merges hosts engine_commit engine_prepared split_via".split())
PHASES = ("handoff", "split", "drive", "ship")
SHIP = dict(phase="ship", status="done", reason="deployed", next_command="", updates={"merges": {"1": "deadbeef", "2": "feedface"}})
_drive = entry._drive


def pause_after_drive(run_dir, journal, *, deps):
    result = _drive(run_dir, journal, deps=deps)
    if result["status"] == "done":
        return dict(result, status="waiting", reason="awaiting_ship", next_command=deps.manual_command("resume", journal))
    return result


def write_plan_specs(plan_dir, specs):
    plan_dir = Path(plan_dir)
    plan_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for spec in specs:
        prompt = plan_dir / f"{spec['id']}.md"
        prompt.write_text(f"# {spec['id']}\n", encoding="utf-8")
        doc = dict(spec, task_file=prompt.name)
        (plan_dir / f"{spec['id']}.json").write_text(json.dumps(doc), encoding="utf-8")
        out.append(dict(doc, task_file=str(prompt.relative_to(plan_dir.parent))))
    return out


class EntryDeps:
    def __init__(self, root, stop=None, *, specs=None, contains=True):
        self.log = root.parent / "calls.jsonl"
        self.stop = stop
        self.plan_specs = specs
        self.contains = contains
        self.phases = {"handoff": self.handoff, "ship": self.ship}

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def record(self, *args):
        with self.log.open("a") as log:
            print(json.dumps(args, default=str), file=log)

    def lock(self, run_dir):
        return nullcontext()

    def base_sha(self, repo):
        self.record("base_sha", repo)
        return f"{len(self.calls()):040x}"

    def base_contains(self, repo, base_sha, commits):
        self.record("base_contains", repo, base_sha, list(commits))
        return self.contains(base_sha, commits) if callable(self.contains) else bool(self.contains)

    def handoff(self, run_dir, journal, *, deps):
        self.record("handoff", run_dir, journal)
        return dict(phase="handoff", status="done", reason="", next_command="", updates={"checkout": str(run_dir / "checkout")})

    def split(self, *args):
        self.record("split", *args)
        specs = self.plan_specs if self.plan_specs is not None else [
            {"id": "a", "verify": ["echo ok", *entry.PINNED_VERIFY, "echo ok"]},
            {"id": "b", "depends_on": ["a"], "verify": ["echo b"]},
        ]
        return write_plan_specs(args[4], specs)

    def drive(self, run, specs, journal):
        self.record("drive", run, specs, journal)
        start_pr = len(journal["children"]) + 1
        return [dict(task=Path(s).stem.removesuffix(".spec"), child_run=f"{run}-{i}", spec=s, pr=start_pr + i - 1,
                     head="deadbeef", base_sha=journal["base_sha"], risk=json.loads(Path(s).read_text())["risk"])
                for i, s in enumerate(specs, 1)]

    def ship(self, run_dir, journal, *, deps):
        self.record("ship", run_dir, journal)
        if sum(call[0] == "ship" for call in self.calls()) > 6:
            raise RuntimeError("ship loop")
        merges = dict(journal["merges"])
        for child in journal["children"]:
            merges.setdefault(str(child["pr"]), "deadbeef" if child["pr"] == 1 else "feedface")
        if journal["deferred"]:
            return dict(phase="ship", status="done", reason="wave_merged", next_command="", updates={"merges": merges})
        return dict(phase="ship", status="done", reason="deployed", next_command="", updates={"merges": merges})

    def manual_command(self, phase, journal):
        return f"manual {phase} {journal['run']}"

    def checkpoint(self, stage, *, phase, **kwargs):
        seen = sum(c[0] == phase for c in self.calls())
        if self.stop == (stage, phase) or self.stop == (stage, phase, seen):
            os._exit(77)


def start(root, deps):
    return entry.start(GOAL, entry.GO_REPOS[0], risk="normal", state_root=root, deps=deps)


def run_until_stop(root, stage, phase, wave=1):
    root = Path(root)
    deps = EntryDeps(root, (stage, phase, int(wave)))
    start(root, deps)


class EntryAcceptanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name)) / "state"
        self.deps = EntryDeps(self.root)

    @mock.patch.object(entry, "_drive", pause_after_drive)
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
        self.assertIs(journal["auto_resume"], True)
        self.assertNotIn(GOAL, raw)
        self.assertEqual((journal["phase"], journal["deferred"], journal["wave"]), ("ship", ["b"], 1))
        self.assertEqual((journal["engine_commit"], journal["engine_prepared"], journal["state_dir"]), ("", False, str(run / "engine")))
        spec, = journal["specs"]
        self.assertEqual(json.loads(Path(spec).read_text()),
                         dict(id="a", risk="normal", task_file="plan/a.md", verify=[*entry.PINNED_VERIFY, "echo ok"]))
        child, = journal["children"]
        self.assertEqual((child["pr"], child["head"], child["engine_state_dir"]), (1, "deadbeef", str(run / "engine")))
        # Wave 1 ship merges a, advances into wave 2 drive in the same call, and does not write the final receipt yet.
        wave2 = entry.resume(run.name, state_root=self.root, deps=self.deps)
        self.assertEqual((wave2["phase"], wave2["status"], wave2["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertFalse((run / "entry-ship-result.json").exists())
        j2 = json.loads((run / "journal.json").read_text())
        self.assertEqual((j2["wave"], j2["deferred"], [c["child_run"] for c in j2["children"]]),
                         (2, [], [f"{run.name}-1", f"{run.name}-w2-1"]))
        self.assertEqual((j2["state_dir"], Path(j2["state_dir"]).stat().st_mode & 0o777), (str(run / "engine-w2"), 0o700))
        self.assertEqual([c["engine_state_dir"] for c in j2["children"]], [str(run / "engine"), str(run / "engine-w2")])
        self.assertEqual((j2["engine_commit"], j2["engine_prepared"]), ("", False))
        b_spec = json.loads(Path(j2["wave_specs"][0]).read_text())
        self.assertEqual(b_spec, dict(id="b", risk="normal", task_file="plan/b.md", depends_on=[], verify=[*entry.PINNED_VERIFY, "echo b"]))
        end = entry.resume(run.name, state_root=self.root, deps=self.deps)
        self.assertEqual((end, entry.exit_code(end)), (SHIP, 0))
        self.assertTrue((run / "entry-ship-result.json").exists())

    def test_resume_at_each_journal_boundary(self):
        script = "from tests.test_s1b_entry import run_until_stop; import sys; run_until_stop(*sys.argv[1:])"
        stops = [("handoff", 1), ("split", 1), ("drive", 1), ("ship", 1), ("drive", 2), ("ship", 2)]
        for index, (phase, wave) in enumerate(stops):
            for stage in ("after_result", "after_write"):
                with self.subTest(phase=phase, wave=wave, stage=stage), tempfile.TemporaryDirectory() as tmp:
                    root = Path(os.path.realpath(tmp)) / "state"
                    deps = EntryDeps(root)
                    process = subprocess.run([sys.executable, "-B", "-c", script, root, stage, phase, str(wave)], timeout=10)
                    self.assertEqual(process.returncode, 77)
                    run = next((root / "entry").iterdir()).name
                    before = [c for c in deps.calls() if c[0] in PHASES]
                    self.assertEqual([c[0] for c in before], [p for p, _ in stops[:index + 1]])
                    end = entry.resume(run, state_root=root, deps=deps)
                    calls = deps.calls()
                    resumed = [c for c in calls if c[0] in PHASES][len(before):]
                    expected_tail = [p for p, _ in stops[index + (stage == "after_write"):]]
                    self.assertEqual([c[0] for c in resumed], expected_tail)
                    self.assertEqual(sum(c[0] == "split" for c in calls), 2 if (phase, stage) == ("split", "after_result") else 1)
                    self.assertEqual(sum(c[0] == "base_sha" for c in calls), 2)
                    self.assertEqual(end, SHIP)
                    journal = json.loads((root / "entry" / run / "journal.json").read_text())
                    self.assertEqual((journal["status"], journal["merges"], journal["deferred"]), ("done", SHIP["updates"]["merges"], []))
                    self.assertEqual([c["child_run"] for c in journal["children"]], [f"{run}-1", f"{run}-w2-1"])

    def test_repo_not_enabled(self):
        config = self.root.parent / "config"
        config.mkdir()
        with mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(config)}):
            end = entry.start(GOAL, "other/Repo", risk="normal", state_root=self.root, deps=self.deps)
        self.assertEqual(end["reason"], "repo_policy_missing")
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

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_split_risk_floor_and_upgrade(self):
        cases = (
            ("high", [{"id": "a", "risk": "small"}, {"id": "b", "risk": "normal"}, {"id": "c"}], ["high", "high", "high"]),
            ("normal", [{"id": "a", "risk": "small"}, {"id": "b", "risk": "high"}, {"id": "c"}], ["normal", "high", "normal"]),
            ("small", [{"id": "a", "risk": "normal"}], ["normal"]),
        )
        for op_risk, model_specs, expected in cases:
            with self.subTest(op_risk=op_risk), tempfile.TemporaryDirectory() as tmp:
                root = Path(os.path.realpath(tmp)) / "state"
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

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_waves_fanout_fanin_hard_deps_and_risk_floor(self):
        specs = [
            {"id": "a", "risk": "small", "verify": ["echo a"]},
            {"id": "b", "risk": "small", "depends_on": [{"id": "a", "evidence": {"kind": "file", "ref": "a"}}], "verify": ["echo b"]},
            {"id": "c", "risk": "normal", "hard_deps": [{"id": "a", "evidence": {"kind": "file", "ref": "a"}}], "verify": ["echo c"]},
            {"id": "d", "depends_on": ["b"], "hard_deps": ["c"], "verify": ["echo d"]},
        ]
        deps = EntryDeps(self.root, specs=specs)
        res = entry.start(GOAL, entry.GO_REPOS[0], risk="high", state_root=self.root, deps=deps)
        run = next((self.root / "entry").iterdir()).name
        self.assertEqual(res["reason"], "awaiting_ship")
        j1 = json.loads((self.root / "entry" / run / "journal.json").read_text())
        self.assertEqual((j1["wave"], j1["deferred"]), (1, ["b", "c", "d"]))
        res2 = entry.resume(run, state_root=self.root, deps=deps)
        self.assertEqual(res2["reason"], "awaiting_ship")
        j2 = json.loads((self.root / "entry" / run / "journal.json").read_text())
        self.assertEqual((j2["wave"], j2["deferred"]), (2, ["d"]))
        self.assertEqual([c["task"] for c in j2["children"]], ["a", "b", "c"])
        self.assertEqual([c["child_run"] for c in j2["children"]], [f"{run}-1", f"{run}-w2-1", f"{run}-w2-2"])
        for spec_path in j2["wave_specs"]:
            doc = json.loads(Path(spec_path).read_text())
            self.assertEqual(doc["risk"], "high")
            self.assertEqual(doc["verify"][:len(entry.PINNED_VERIFY)], list(entry.PINNED_VERIFY))
            self.assertEqual(doc.get("depends_on"), [])
            self.assertNotIn("hard_deps", doc)
        res3 = entry.resume(run, state_root=self.root, deps=deps)
        self.assertEqual(res3["reason"], "awaiting_ship")
        j3 = json.loads((self.root / "entry" / run / "journal.json").read_text())
        self.assertEqual((j3["wave"], j3["deferred"], j3["children"][-1]["child_run"]), (3, [], f"{run}-w3-1"))
        end = entry.resume(run, state_root=self.root, deps=deps)
        self.assertEqual(end["status"], "done")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_base_missing_merge_and_unstartable_deferred_refuse(self):
        deps = EntryDeps(self.root, contains=False)
        start(self.root, deps)
        run = next((self.root / "entry").iterdir()).name
        refused = entry.resume(run, state_root=self.root, deps=deps)
        self.assertEqual((refused["phase"], refused["status"], refused["reason"], refused["next_command"]),
                         ("ship", "refused", "base_missing_merge", f"manual resume {run}"))
        self.assertEqual(sum(c[0] == "drive" for c in deps.calls()), 1)
        deps.contains = True
        resumed = entry.resume(run, state_root=self.root, deps=deps)
        self.assertEqual((resumed["phase"], resumed["status"], resumed["reason"]), ("drive", "waiting", "awaiting_ship"))
        self.assertEqual(sum(c[0] == "drive" for c in deps.calls()), 2)

        with tempfile.TemporaryDirectory() as tmp:
            root2 = Path(os.path.realpath(tmp)) / "state"
            bad_deps = EntryDeps(root2, specs=[{"id": "a", "verify": ["echo a"]},
                                               {"id": "b", "depends_on": ["c"], "verify": ["echo b"]},
                                               {"id": "c", "depends_on": ["b"], "verify": ["echo c"]}])
            start(root2, bad_deps)
            run2 = next((root2 / "entry").iterdir()).name
            stuck = entry.resume(run2, state_root=root2, deps=bad_deps)
            self.assertEqual((stuck["phase"], stuck["status"], stuck["reason"]), ("ship", "refused", "deferred_unstartable"))
            self.assertEqual(sum(c[0] == "drive" for c in bad_deps.calls()), 1)
            self.assertFalse((root2 / "entry" / run2 / "entry-ship-result.json").exists())

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_old_journal_forms_resume_into_next_wave_and_keep_recorded_base(self):
        for reason, merges in (("awaiting_ship", {}), ("deploy_by_hand", {"1": "deadbeef"})):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                root = Path(os.path.realpath(tmp)) / "state"
                deps = EntryDeps(root)
                start(root, deps)
                run_dir = next((root / "entry").iterdir())
                jpath = run_dir / "journal.json"
                old = json.loads(jpath.read_text())
                old.pop("wave", None)
                old.pop("wave_specs", None)
                old.pop("engine_commit")
                old.pop("engine_prepared")
                old["children"][0].pop("engine_state_dir")
                old.update(phase="ship", status="waiting", reason=reason, merges=merges)
                jpath.write_text(json.dumps(old))
                res = entry.resume(run_dir.name, state_root=root, deps=deps)
                self.assertEqual((res["phase"], res["status"], res["reason"]), ("drive", "waiting", "awaiting_ship"))
                j2 = json.loads(jpath.read_text())
                self.assertEqual((j2["wave"], j2["deferred"], [c["child_run"] for c in j2["children"]]),
                                 (2, [], [f"{run_dir.name}-1", f"{run_dir.name}-w2-1"]))
                self.assertEqual([c.get("engine_state_dir") for c in j2["children"]],
                                 [old["state_dir"], str(run_dir / "engine-w2")])

        # Recorded base is preserved when drive is resumed after main advances.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp)) / "state"
            deps = EntryDeps(root)
            start(root, deps)
            run_dir = next((root / "entry").iterdir())
            jpath = run_dir / "journal.json"
            deps.checkpoint = lambda stage, *, phase, **kw: (_ for _ in ()).throw(RuntimeError("stop")) if (stage == "after_write" and phase == "ship") else None
            with self.assertRaises(RuntimeError):
                entry.resume(run_dir.name, state_root=root, deps=deps)
            deps.checkpoint = None
            pinned = json.loads(jpath.read_text())["base_sha"]
            deps.base_sha = lambda repo: "f" * 40
            res = entry.resume(run_dir.name, state_root=root, deps=deps)
            self.assertEqual(res["reason"], "awaiting_ship")
            j2 = json.loads(jpath.read_text())
            self.assertEqual((j2["base_sha"], j2["children"][-1]["base_sha"]), (pinned, pinned))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_split_via_is_recorded_and_defaults_on_an_old_journal(self):
        for recorded, expected in ((None, "model"), ("model", "model"), ("passed_through", "passed_through")):
            with self.subTest(recorded=recorded), tempfile.TemporaryDirectory() as tmp:
                root = Path(os.path.realpath(tmp)) / "state"
                deps = EntryDeps(root)
                if recorded is not None:
                    deps.split_via = recorded
                # A run started before this key existed stops before its split, then resumes.
                deps.phases["handoff"] = lambda *a, **kw: (_ for _ in ()).throw(entry.PhaseRefused("later"))
                self.assertEqual(start(root, deps)["reason"], "later")
                path = next((root / "entry").glob("*/journal.json"))
                old = json.loads(path.read_text())
                self.assertEqual(old.pop("split_via"), "")
                path.write_text(json.dumps(old))
                deps.phases["handoff"] = deps.handoff
                self.assertEqual(entry.resume(path.parent.name, state_root=root, deps=deps)["reason"], "awaiting_ship")
                self.assertEqual(json.loads(path.read_text())["split_via"], expected)
                entry.resume(path.parent.name, state_root=root, deps=deps)
                self.assertEqual(json.loads(path.read_text())["split_via"], expected)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_old_drive_switches_ledgers_only_before_dispatch(self):
        start(self.root, self.deps)
        run = next((self.root / "entry").iterdir())
        path = run / "journal.json"
        old = json.loads(path.read_text())
        old.pop("engine_commit")
        old.pop("engine_prepared")
        child_run = f"{run.name}-w2-1"
        old.update(phase="drive", wave=2, wave_specs=[str(run / "b.spec.json")],
                   merges={"1": "deadbeef"}, deferred=[])
        (run / "b.spec.json").write_text(json.dumps({"risk": "normal"}))
        # Even a refused ownership check can leave a child directory and handover.
        (run / "engine" / "runs" / child_run).mkdir(parents=True)
        ledger = Ledger(old["state_dir"])
        for event, directory in (("handover", "engine-w2"), ("submit", "engine")):
            with self.subTest(event=event):
                ledger.append({"type": event, "node": child_run + "-impl"})
                path.write_text(json.dumps(old))
                result = entry.resume(run.name, state_root=self.root, deps=self.deps)
                self.assertEqual(result["reason"], "awaiting_ship")
                resumed = json.loads(path.read_text())
                self.assertEqual(resumed["state_dir"], str(run / directory))
                self.assertEqual(resumed["children"][-1]["engine_state_dir"], str(run / directory))
                self.assertEqual((resumed["engine_commit"], resumed["engine_prepared"]), ("", False))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_engine_commit_hooks_pre_worker_writes_and_wave_state_dirs(self):
        sha1, sha2 = "1" * 40, "2" * 40
        observed = []

        class PinnedDeps(EntryDeps):
            def __init__(self, root):
                super().__init__(root)
                self.pointer = sha1
                self.fail_next_drive = False

            def engine_commit(self, journal):
                self.record("engine_commit", journal["wave"], self.pointer)
                return self.pointer

            def prepare_engine(self, run_dir, journal, *, phase):
                self.record("prepare_engine", phase, journal["wave"], journal["engine_commit"], journal["engine_prepared"])
                commit = journal["engine_commit"] or self.pointer
                return commit, True

            def split(self, *args):
                j = json.loads((Path(args[0]).parent / "journal.json").read_text())
                observed.append(("split_disk", j["engine_commit"], j["engine_prepared"]))
                return super().split(*args)

            def drive(self, run, specs, journal):
                run_dir = Path(journal["state_dir"]).parent
                j = json.loads((run_dir / "journal.json").read_text())
                observed.append(("drive_disk", j["wave"], j["engine_commit"], j["engine_prepared"], j["state_dir"]))
                if self.fail_next_drive:
                    self.fail_next_drive = False
                    raise entry.PhaseRefused("drive_boom", self.manual_command("resume", journal))
                return super().drive(run, specs, journal)

        deps = PinnedDeps(self.root)
        deps.fail_next_drive = True
        refused = start(self.root, deps)
        run_dir = next((self.root / "entry").iterdir())
        jpath = run_dir / "journal.json"
        self.assertEqual((refused["phase"], refused["status"], refused["reason"]), ("drive", "refused", "drive_boom"))
        j_ref = json.loads(jpath.read_text())
        self.assertEqual((j_ref["engine_commit"], j_ref["engine_prepared"]), (sha1, True))
        self.assertEqual(observed[0], ("split_disk", sha1, True))
        self.assertEqual(observed[1], ("drive_disk", 1, sha1, True, str(run_dir / "engine")))
        deps.pointer = sha2
        res1 = entry.resume(run_dir.name, state_root=self.root, deps=deps)
        self.assertEqual(res1["reason"], "awaiting_ship")
        # Strip engine keys to confirm _run setdefault resumes an old journal.
        old = json.loads(jpath.read_text())
        old.pop("engine_commit")
        old.pop("engine_prepared")
        jpath.write_text(json.dumps(old))
        # Stop right after _next_wave journal write to inspect wave 2 before wave 2 drive prepares checkout.
        deps.checkpoint = lambda stage, *, phase, **kw: (_ for _ in ()).throw(RuntimeError("stop_w2")) if (stage == "after_write" and phase == "ship") else None
        with self.assertRaises(RuntimeError):
            entry.resume(run_dir.name, state_root=self.root, deps=deps)
        deps.checkpoint = None
        j_w2_pre = json.loads(jpath.read_text())
        self.assertEqual((j_w2_pre["wave"], j_w2_pre["phase"], j_w2_pre["engine_commit"], j_w2_pre["engine_prepared"]),
                         (2, "drive", sha2, False))
        self.assertEqual((j_w2_pre["state_dir"], Path(j_w2_pre["state_dir"]).stat().st_mode & 0o777),
                         (str(run_dir / "engine-w2"), 0o700))
        res2 = entry.resume(run_dir.name, state_root=self.root, deps=deps)
        self.assertEqual(res2["reason"], "awaiting_ship")
        self.assertEqual(observed[-1], ("drive_disk", 2, sha2, True, str(run_dir / "engine-w2")))
        prep_phases = [c[1] for c in deps.calls() if c[0] == "prepare_engine"]
        self.assertNotIn("ship", prep_phases)
        end = entry.resume(run_dir.name, state_root=self.root, deps=deps)
        self.assertEqual(end["status"], "done")
        self.assertNotIn("ship", [c[1] for c in deps.calls() if c[0] == "prepare_engine"])
