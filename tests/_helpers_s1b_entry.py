"""Shared helpers and fakes for workro.entry (workro go) tests.

No TestCase subclasses and no test_* functions, so unittest discovery ignores
this module.
"""

from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path

from workro import entry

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

