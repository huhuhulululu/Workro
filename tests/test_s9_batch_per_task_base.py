"""Issue 187: several dependency batches share one state directory, each task with its own base."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Dict, List
import unittest

from workro import ledger as workro_ledger
from workro import plan_check, w4_verify
from tests.test_w4_verify import _build_passing_run, _clean_git_env, _init_git_repo, _load_example_manifest

BATCH_A, BATCH_B = "run-batch-a", "run-batch-b"
FIRST = [f"w4-t{i:02d}" for i in range(1, 9)]
SECOND = ["w4-t09", "w4-t10"]


def _entries(task_ids: List[str]) -> Dict[str, Any]:
    return {tid: (idx, f"{tid}.json", {"id": tid}) for idx, tid in enumerate(task_ids, 1)}


def _runtime_node(tid: str) -> str:
    if tid in FIRST:
        return f"{BATCH_A}-{FIRST.index(tid) + 1}"
    return f"{BATCH_B}-{SECOND.index(tid) + 1}"


class BatchPerTaskBaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(cls._class_tmp.name))
        cls.repo = str(root / "synth-repo")
        home = str(root / "home")
        os.makedirs(home)
        _init_git_repo(cls.repo, home, {"src/workro/__init__.py": ""})
        env = _clean_git_env(home)
        rev = lambda: subprocess.check_output(["git", "-C", cls.repo, "rev-parse", "HEAD"], env=env, text=True).strip()
        cls.root_sha = rev()
        cls.merge_shas = []
        for index in range(11):
            subprocess.run(["git", "-C", cls.repo, "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid",
                            "commit", "-qm", f"merge {index}", "--allow-empty"], env=env, check=True)
            cls.merge_shas.append(rev())
        cls.main_sha = cls.merge_shas.pop()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmp.cleanup()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(os.path.realpath(self._tmp.name), "state")
        self.history = workro_ledger.Ledger(self.state)
        self.metadata_path = Path(self.state, "run-metadata.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _metadata(self) -> Dict[str, Any]:
        return json.loads(self.metadata_path.read_text(encoding="utf-8"))

    def _admit_two_batches(self) -> Dict[str, Any]:
        """Run 8 manifest tasks in batch A, then 2 in batch B, through the real recording path."""
        manifest = _load_example_manifest()
        deps = {task["id"]: tuple(edge["id"] for edge in task["depends_on"]) for task in manifest["tasks"]}
        first = plan_check.record_manifest_nodes(self.history, BATCH_A, _entries(FIRST), {t: deps[t] for t in FIRST})
        # Batch B tasks depend on batch A PRs that merged before batch B started.
        second = plan_check.record_manifest_nodes(self.history, BATCH_B, _entries(SECOND), {t: deps[t] for t in SECOND})
        events, ci_records, deploy = _build_passing_run(manifest, self.main_sha, self.merge_shas, batch_nodes=True)
        renames = {f"run-fixture-{i}": _runtime_node(tid) for i, tid in enumerate([*FIRST, *SECOND], 1)}
        for ev in events:
            for key in ("node", "graph", "writer_node_id"):
                value = ev.get(key)
                if isinstance(value, str):
                    prefix = next((old for old in sorted(renames, key=len, reverse=True)
                                   if value == old or value.startswith(old + "-")), None)
                    if prefix is not None:
                        ev[key] = renames[prefix] + value[len(prefix):]
            if ev.get("report_path"):
                for old in sorted(renames, key=len, reverse=True):
                    if f"/{old}-" in ev["report_path"]:
                        ev["report_path"] = ev["report_path"].replace(f"{old}-", f"{renames[old]}-")
                        break
        self.history.append_many(events)
        for ev in events:
            if ev.get("node_type") == "review" and ev["type"] == "receipt" and ev.get("report_path"):
                submit = next(e for e in events if e["type"] == "submit" and e["node"] == ev["node"])
                report = Path(self.state, ev["report_path"])
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(json.dumps({"repo": submit["repo"], "base": submit["sha"], "tip": submit["commit"],
                                              "diff_sha256": "d" * 64, "verdict": "GO"}), encoding="utf-8")
        node_map = {**first, **second}
        for record in ci_records:
            plan_check.record_ci_run(self.history, record["task_id"], node_map[record["task_id"]], dict(record))
        heads = {ev["graph"]: ev["sha"] for ev in events if ev["type"] == "pr_opened"}
        head = lambda tid: heads[node_map[tid]]
        # Batch A starts on the root main; batch B starts on main after batch A's merges.
        self.bases = {tid: self.root_sha for tid in FIRST}
        self.bases["w4-t07"] = head("w4-t01")              # stacked on its in-batch prerequisite
        self.bases["w4-t08"] = self.merge_shas[2]           # main after the t02 and t03 merges
        self.bases["w4-t09"] = self.merge_shas[7]           # new main after batch A
        self.bases["w4-t10"] = head("w4-t09")               # stacked on t09, whose base holds t07 and t08
        for tid in [*FIRST, *SECOND]:
            batch = BATCH_A if tid in FIRST else BATCH_B
            plan_check.record_task_base(self.history, batch, tid, self.bases[tid])
        self.ci_records, self.deploy = ci_records, deploy
        return manifest

    def _verify(self, manifest: Dict[str, Any]) -> Dict[str, Any]:
        return w4_verify.verify(manifest, self.history.path, self.ci_records, self.deploy, repo_root=self.repo)

    def test_conflicting_or_repeated_batch_append_is_rejected(self) -> None:
        plan_check.record_manifest_nodes(self.history, BATCH_A, _entries(FIRST[:2]), {})
        before = self.metadata_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "repeats task"):
            plan_check.record_manifest_nodes(self.history, BATCH_B, _entries(["w4-t02", "w4-t03"]), {})
        # A resume of a recorded batch must present exactly its recorded map.
        for task_ids in (["w4-t03"], FIRST[:1], FIRST[:3]):
            with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
                plan_check.record_manifest_nodes(self.history, BATCH_A, _entries(task_ids), {})
        with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
            plan_check.record_manifest_nodes(self.history, "run-batch-c", {}, {})
        with self.assertRaisesRegex(ValueError, "node_dependency_edges disagrees"):
            plan_check.record_manifest_nodes(self.history, BATCH_A, _entries(FIRST[:2]), {"w4-t02": ("w4-t01",)})
        with self.assertRaisesRegex(ValueError, "outside the recorded batches"):
            plan_check.record_manifest_nodes(self.history, BATCH_B, _entries(["w4-t07"]), {"w4-t07": ("w4-t99",)})
        self.assertEqual(self.metadata_path.read_bytes(), before)

        # A valid append, then a forged batch map that overlaps another batch.
        plan_check.record_manifest_nodes(self.history, BATCH_B, _entries(["w4-t03"]), {})
        self.assertEqual(plan_check.record_manifest_nodes(self.history, BATCH_A, _entries(FIRST[:2]), {}),
                         {"w4-t01": f"{BATCH_A}-1-impl", "w4-t02": f"{BATCH_A}-2-impl"})
        appended = self.metadata_path.read_bytes()
        # The same checks hold once batches are appended: no partial resume, no empty batch.
        with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
            plan_check.record_manifest_nodes(self.history, BATCH_A, _entries(FIRST[:1]), {})
        with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
            plan_check.record_manifest_nodes(self.history, BATCH_B, _entries(["w4-t03", "w4-t04"]), {})
        with self.assertRaisesRegex(ValueError, "manifest_node_map disagrees"):
            plan_check.record_manifest_nodes(self.history, "run-batch-c", {}, {})
        self.assertEqual(self.metadata_path.read_bytes(), appended)
        metadata = self._metadata()
        metadata["manifest_batches"][1]["manifest_node_map"]["w4-t01"] = f"{BATCH_A}-1-impl"
        self.metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "manifest_batches disagrees"):
            plan_check.record_manifest_nodes(self.history, "run-batch-c", _entries(["w4-t04"]), {})
        task_ids = ["w4-t01", "w4-t02", "w4-t03"]
        self.assertEqual(w4_verify._load_run_metadata(Path(self.state), task_ids),
                         (None, "conflicting_manifest_batches"))

    def test_eight_plus_two_tasks_in_two_batches_record_bases_and_verify(self) -> None:
        manifest = self._admit_two_batches()
        metadata = self._metadata()
        self.assertEqual(set(metadata["manifest_node_map"]), {*FIRST, *SECOND})
        self.assertEqual([batch["run_id"] for batch in metadata["manifest_batches"]], [BATCH_A, BATCH_B])
        self.assertEqual(metadata["node_dependency_edges"][f"{BATCH_B}-2-impl"],
                         sorted([f"{BATCH_A}-7-impl", f"{BATCH_A}-8-impl", f"{BATCH_B}-1-impl"]))
        pinned = {ev["feature"]: (ev["graph"], ev["sha"]) for ev in self.history.read_events()
                  if ev.get("status") == "base_pinned"}
        self.assertEqual(pinned, {tid: (BATCH_A if tid in FIRST else BATCH_B, sha) for tid, sha in self.bases.items()})
        report = self._verify(manifest)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertEqual(report["summary"]["passed_count"], 6)

    def test_task_base_before_dependency_merge_fails_verify(self) -> None:
        manifest = self._admit_two_batches()
        self.assertTrue(self._verify(manifest)["ok"])
        # A resume may not re-pin t08 to another base; the same base is a no-op.
        with self.assertRaisesRegex(ValueError, "already pinned"):
            plan_check.record_task_base(self.history, BATCH_A, "w4-t08", self.merge_shas[7])
        before = Path(self.history.path).read_bytes()
        plan_check.record_task_base(self.history, BATCH_A, "w4-t08", self.bases["w4-t08"])
        self.assertEqual(Path(self.history.path).read_bytes(), before)
        # A second, different pin written past that guard is not trusted by the verifier.
        self.history.append({"type": "supervisor_message", "graph": BATCH_A, "feature": "w4-t08",
                             "status": "base_pinned", "sha": self.merge_shas[7], "timestamp": 1.0})
        report = self._verify(manifest)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "invalid_task_base")
        self.assertEqual(report["invariants"]["I6"]["evidence"]["tasks"], ["w4-t08"])
        Path(self.history.path).write_bytes(before)
        self.assertTrue(self._verify(manifest)["ok"])
        # Tamper: t08 depends on t03 (merge_shas[2]); its recorded base becomes main from before that merge.
        lines = Path(self.history.path).read_text(encoding="utf-8").splitlines(keepends=True)
        for index, line in enumerate(lines):
            ev = json.loads(line)
            if ev.get("status") == "base_pinned" and ev.get("feature") == "w4-t08":
                lines[index] = json.dumps({**ev, "sha": self.merge_shas[1]}) + "\n"
        Path(self.history.path).write_text("".join(lines), encoding="utf-8")
        report = self._verify(manifest)
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"]["failed_invariants"], ["I6"])
        i6 = report["invariants"]["I6"]
        self.assertEqual(i6["reason"], "task_base_before_dependency_merge")
        self.assertEqual((i6["evidence"]["task_id"], i6["evidence"]["dependency"]), ("w4-t08", "w4-t03"))
        self.assertEqual(i6["evidence"]["dependency_merge_commit"], self.merge_shas[2])

if __name__ == "__main__":
    unittest.main()
