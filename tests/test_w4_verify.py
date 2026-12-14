"""Unit and CLI tests for Wave 4 preregistration manifest and offline verifier (workro.w4_verify)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import unittest

from workro import ledger as workro_ledger
from workro import plan_check
from workro import w4_verify

REPO_ROOT = Path(os.path.realpath(__file__)).parent.parent
SRC_DIR = REPO_ROOT / "src"
EXAMPLE_MANIFEST_PATH = REPO_ROOT / "examples" / "w4" / "manifest.example.json"
SCHEMA_DOC_PATH = REPO_ROOT / "docs" / "w4" / "manifest.schema.md"

REPO = "example/w4"
DIFF_DIGEST = "d" * 64
WRITER_BASE = "a" * 40
MAIN_SHA_B = "b" * 40


def _clean_git_env(home_dir: str) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["HOME"] = home_dir
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = "2020-01-01T00:00:00Z"
    return env


def _init_git_repo(repo_dir: str, home_dir: str, files: Dict[str, str]) -> None:
    env = _clean_git_env(home_dir)
    subprocess.run(["git", "init", "-q", repo_dir], env=env, check=True)
    for rel, content in files.items():
        path = os.path.join(repo_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    subprocess.run(["git", "-C", repo_dir, "add", "--", *sorted(files.keys())], env=env, check=True)
    subprocess.run(
        [
            "git",
            "-C",
            repo_dir,
            "-c",
            "user.name=workro-test",
            "-c",
            "user.email=workro-test.invalid",
            "commit",
            "-qm",
            "init",
        ],
        env=env,
        check=True,
    )


def _load_example_manifest() -> Dict[str, Any]:
    return json.loads(EXAMPLE_MANIFEST_PATH.read_text(encoding="utf-8"))


def _build_passing_run(
    manifest: Dict[str, Any],
    main_sha: str,
    merge_shas: List[str],
    *,
    planes_override: Optional[Dict[str, str]] = None,
    rework_tasks: Optional[set] = None,
    include_quota_fallback: bool = True,
    quota_fallback_kind: str = "pre_submit",
    ci_durations: Optional[Dict[str, float]] = None,
    ci_statuses: Optional[Dict[str, str]] = None,
    start_overrides: Optional[Dict[str, float]] = None,
    duration_overrides: Optional[Dict[str, float]] = None,
    deploy_drift: int = 0,
    deploy_reviewed: bool = True,
    deploy_command: str = "deploy-main",
    deploy_shas: Optional[Dict[str, str]] = None,
    batch_nodes: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Synthesize a clean, schema-valid Wave 4 ledger, CI records, and deploy-main records."""
    tasks = manifest["tasks"]
    default_planes = {
        "w4-t01": "local",
        "w4-t02": "agy_cloud",       # fell back from claude_cloud on zero_quota
        "w4-t03": "remote-a",
        "w4-t04": "local",
        "w4-t05": "remote-a",
        "w4-t06": "claude_cloud",
        "w4-t07": "local",
        "w4-t08": "claude_cloud",
        "w4-t09": "local_orca_worker",
        "w4-t10": "remote-a",
    }
    if planes_override:
        default_planes.update(planes_override)

    rework_set = set(rework_tasks) if rework_tasks is not None else {"w4-t05", "w4-t09"}
    base_t = 1_700_000_000.0

    start_overrides = start_overrides or {}
    baseline_deps = {
        "w4-t07": ("w4-t01",), "w4-t08": ("w4-t02", "w4-t03"),
        "w4-t09": ("w4-t04",), "w4-t10": ("w4-t07", "w4-t08", "w4-t09"),
    }
    completion_times: Dict[str, float] = {}

    default_durs = {
        "w4-t01": 100.0,
        "w4-t02": 110.0,
        "w4-t03": 120.0,
        "w4-t04": 110.0,
        "w4-t05": 90.0,
        "w4-t06": 105.0,
        "w4-t07": 100.0,
        "w4-t08": 100.0,
        "w4-t09": 90.0,
        "w4-t10": 100.0,
    }
    if duration_overrides:
        default_durs.update(duration_overrides)

    events: List[Dict[str, Any]] = []
    ci_records: List[Dict[str, Any]] = []
    included_commits: List[str] = []
    max_merge_ts = base_t

    for idx, task in enumerate(tasks, 1):
        tid = task["id"]
        run_id = f"run-fixture-{idx}" if batch_nodes else tid
        impl_node = f"{run_id}-impl"
        rev_node = f"{run_id}-rev"
        plane = default_planes[tid]
        ready_at = max((completion_times[p] for p in baseline_deps.get(tid, ())), default=base_t + 9.0)
        t_sub = start_overrides.get(tid, ready_at + 1.0)
        dur = default_durs[tid]
        t_intake = base_t + float(idx) * 0.5
        pr_num = 100 + idx
        merge_sha = merge_shas[idx - 1]
        head_sha = f"{idx + 100:040x}"
        included_commits.append(merge_sha)

        events.append(
            {
                "type": "handover",
                "graph": tid,
                "node": impl_node,
                "timestamp": t_intake,
                "status": "accepted",
            }
        )

        if include_quota_fallback and tid == "w4-t02":
            if quota_fallback_kind == "pre_submit":
                events.append(
                    {
                        "type": "dispatch_failed",
                        "graph": tid,
                        "node": impl_node,
                        "lane": "claude-cloud",
                        "placement": "claude_cloud",
                        "reason": "zero_quota",
                        "attempt": 1,
                        "fence": 1,
                        "status": "pre_submit_failure",
                        "readings_state": "exhausted",
                        "timestamp": t_sub - 2.0,
                    }
                )
            elif quota_fallback_kind == "route_excluded":
                events.append(
                    {
                        "type": "route",
                        "graph": tid,
                        "node": impl_node,
                        "lane": f"lane-{plane}",
                        "placement": plane,
                        "attempt": 1,
                        "fence": 1,
                        "excluded": [{"cand": "claude-cloud", "reason": "quota_exhausted"}],
                        "timestamp": t_sub - 2.0,
                    }
                )

        if tid in rework_set:
            # Attempt 1 rejected in review, attempt 2 approved.
            t_rec_1 = t_sub + dur * 0.5
            t_rej_1 = t_rec_1 + 1.0
            t_sub_2 = t_rej_1 + 1.0
            t_rec_2 = t_sub_2 + dur * 0.5
            events.extend(
                [
                    {
                        "type": "submit",
                        "graph": tid,
                        "node": impl_node,
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "placement": plane,
                        "lane": f"lane-{plane}",
                        "status": "submitted",
                        "state": "submitted",
                        "sample_ref": f"disp-{tid}-1",
                        "timestamp": t_sub,
                    },
                    {
                        "type": "receipt",
                        "graph": tid,
                        "node": impl_node,
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "placement": plane,
                        "status": "completed",
                        "state": "completed",
                        "exit_code": 0,
                        "sample_ref": f"disp-{tid}-1",
                        "timestamp": t_rec_1,
                    },
                    {
                        "type": "reject",
                        "graph": tid,
                        "node": impl_node,
                        "attempt": 1,
                        "fence": 1,
                        "reason": "review_rework",
                        "timestamp": t_rej_1,
                    },
                    {
                        "type": "submit",
                        "graph": tid,
                        "node": impl_node,
                        "node_type": "implement",
                        "attempt": 2,
                        "fence": 2,
                        "placement": plane,
                        "lane": f"lane-{plane}",
                        "status": "submitted",
                        "state": "submitted",
                        "sample_ref": f"disp-{tid}-2",
                        "timestamp": t_sub_2,
                    },
                    {
                        "type": "receipt",
                        "graph": tid,
                        "node": impl_node,
                        "node_type": "implement",
                        "attempt": 2,
                        "fence": 2,
                        "placement": plane,
                        "status": "completed",
                        "state": "completed",
                        "exit_code": 0,
                        "sample_ref": f"disp-{tid}-2",
                        "timestamp": t_rec_2,
                    },
                ]
            )
            t_write = t_rec_2
            final_attempt = 2
        else:
            t_rec = t_sub + dur
            events.extend(
                [
                    {
                        "type": "submit",
                        "graph": tid,
                        "node": impl_node,
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "placement": plane,
                        "lane": f"lane-{plane}",
                        "status": "submitted",
                        "state": "submitted",
                        "sample_ref": f"disp-{tid}-1",
                        "timestamp": t_sub,
                    },
                    {
                        "type": "receipt",
                        "graph": tid,
                        "node": impl_node,
                        "node_type": "implement",
                        "attempt": 1,
                        "fence": 1,
                        "placement": plane,
                        "status": "completed",
                        "state": "completed",
                        "exit_code": 0,
                        "sample_ref": f"disp-{tid}-1",
                        "timestamp": t_rec,
                    },
                ]
            )
            t_write = t_rec
            final_attempt = 1

        if final_attempt > 1:
            rev_node = f"{run_id}-rev-attempt-{final_attempt}"
        review_submit = t_write + 0.1
        review_done = t_write + 0.2
        t_review = t_write + 0.3
        t_accept = t_write + 0.4
        t_pr = t_write + 0.5
        ci_dur = float((ci_durations or {}).get(tid, 12.0 + idx))
        t_ci_start = t_pr + 1.0
        t_ci_end = t_ci_start + ci_dur
        t_merge = t_ci_end + 1.0
        completion_times[tid] = t_merge
        max_merge_ts = max(max_merge_ts, t_merge)

        for ev in reversed(events):
            if ev["type"] == "receipt" and ev["node"] == impl_node:
                ev.update(repo=REPO, commit=head_sha, sha=WRITER_BASE)
                break

        binding = {"repo": REPO, "commit": WRITER_BASE, "sha": head_sha, "diff_sha256": DIFF_DIGEST}
        review_key = {"graph": rev_node if batch_nodes else tid, "node": rev_node,
                      "node_type": "review", "attempt": 1, "fence": 1}
        review_dispatch = {**review_key, "sample_ref": f"disp-{rev_node}", "placement": "vm_pro"}
        remote = batch_nodes and plane != "local" and not plane.startswith("local_")
        report_path = f"reports/{rev_node}/attempt-1.json"
        if batch_nodes and not remote:
            review_dispatch.pop("sample_ref")
            review_dispatch["placement"] = "local_audit"
            report_path = f"verdicts/{rev_node}/{rev_node}/attempt-1.verdict.json"
        events.extend([
            {"type": "graph_accepted", "graph": review_key["graph"], "node": rev_node,
             "writer_node_id": impl_node, "timestamp": t_write + 0.05},
            {**review_dispatch, "type": "submit", "status": "submitted", "timestamp": review_submit,
             "repo": REPO, "sha": WRITER_BASE, "commit": head_sha},
            {**review_dispatch, "type": "receipt", "status": "completed", "exit_code": 0,
             "report_path": report_path, "timestamp": review_done},
        ])
        if not remote:
            verdict = {"repo": REPO, "base": WRITER_BASE, "tip": head_sha, "diff_sha256": DIFF_DIGEST, "verdict": "GO"}
            digest = hashlib.sha256(json.dumps(verdict, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            events.append({**review_key, **binding, "type": "accept", "status": "accepted", "timestamp": t_review,
                           "sample_ref": f"verdict:{digest}"})
        writer_accept = {
            **binding, "type": "accept", "graph": tid, "node": impl_node, "node_type": "implement",
            "status": "accepted", "attempt": final_attempt, "fence": final_attempt, "timestamp": t_accept,
        }
        if remote:
            writer_accept.update(reason="remote_accept_ok", state="scope_files=1")
        events.extend([
            writer_accept,
            {"type": "pr_opened", "graph": tid, "node": impl_node, "pr_number": pr_num, "repo": REPO,
             "sha": head_sha, "status": "opened", "timestamp": t_pr},
            {"type": "merge", "graph": tid, "node": impl_node, "node_type": "merge", "pr_number": pr_num,
             "repo": REPO, "sha": head_sha, "commit": merge_sha, "status": "merged", "exit_code": 0,
             "timestamp": t_merge},
        ])
        if batch_nodes:
            for ev in reversed(events):
                if ev["node"] == impl_node:
                    ev["graph"] = impl_node
                if ev["type"] == "handover":
                    break

        ci_records.append(
            {
                "task_id": tid,
                "pr_number": pr_num,
                "run_id": f"ci-{pr_num}",
                "head_sha": head_sha,
                "status": (ci_statuses or {}).get(tid, "passed"),
                "started_at": t_ci_start,
                "completed_at": t_ci_end,
                "duration_s": ci_dur,
            }
        )

    t_deployed = max_merge_ts + 30.0
    if deploy_shas:
        grouped: Dict[str, List[str]] = {}
        for task in tasks:
            sha = deploy_shas.get(task["id"], main_sha)
            grouped.setdefault(sha, []).append(task["id"])
        deploy_records = [
            {
                "command": deploy_command,
                "main_sha": sha,
                "reviewed": deploy_reviewed,
                "drift": deploy_drift,
                "deployed_at": t_deployed,
                "included_tasks": tids,
                "included_commits": included_commits,
            }
            for sha, tids in grouped.items()
        ]
    else:
        deploy_records = [
            {
                "command": deploy_command,
                "main_sha": main_sha,
                "reviewed": deploy_reviewed,
                "drift": deploy_drift,
                "deployed_at": t_deployed,
                "included_tasks": [task["id"] for task in tasks],
                "included_commits": included_commits,
            }
        ]

    return events, ci_records, deploy_records


class W4VerifyTests(unittest.TestCase):
    """Verify manifest schema, example manifest, all invariants I1..I6, and CLI."""

    _class_tmp: tempfile.TemporaryDirectory
    synth_repo: str
    main_sha: str
    merge_shas: List[str]

    @classmethod
    def setUpClass(cls) -> None:
        cls._class_tmp = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(cls._class_tmp.name))
        cls.synth_repo = str(root / "synth-repo")
        home = str(root / "class-home")
        os.makedirs(home, exist_ok=True)
        _init_git_repo(cls.synth_repo, home, {"src/workro/__init__.py": ""})
        env = _clean_git_env(home)
        cls.merge_shas = []
        for index in range(11):
            subprocess.run(
                ["git", "-C", cls.synth_repo, "-c", "user.name=workro-test", "-c",
                 "user.email=workro-test.invalid", "commit", "-qm", f"commit {index}", "--allow-empty"],
                env=env, check=True,
            )
            oid = subprocess.check_output(["git", "-C", cls.synth_repo, "rev-parse", "HEAD"], env=env, text=True).strip()
            if index < 10:
                cls.merge_shas.append(oid)
            else:
                cls.main_sha = oid

    @classmethod
    def tearDownClass(cls) -> None:
        cls._class_tmp.cleanup()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(os.path.realpath(self._tmp.name))
        self.home = self.base / "home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_run(self, manifest: Dict[str, Any], **kwargs: Any):
        return _build_passing_run(manifest, self.main_sha, self.merge_shas, **kwargs)

    def _verify(self, manifest: Any, ledger_path: Any, ci_records: Any, deploy_records: Any) -> Dict[str, Any]:
        return w4_verify.verify(manifest, ledger_path, ci_records, deploy_records, repo_root=self.synth_repo)

    def _write_ledger(self, name: str, events: List[Dict[str, Any]], *, write_metadata: bool = True) -> Path:
        path = self.base / name
        path.parent.mkdir(exist_ok=True)
        writers = [ev["node"] for ev in events if ev["type"] == "handover"]
        if write_metadata:
            self._write_json(str(Path(name).parent / "run-metadata.json"), {
                "manifest_node_map": {f"w4-t{i:02d}": node for i, node in enumerate(writers, 1)},
                "ci_run_map": {f"w4-t{i:02d}": f"ci-{100 + i}" for i in range(1, 11)},
            })
        with path.open("w", encoding="utf-8") as fh:
            for ev in events:
                if ev.get("report_path") and ev.get("node_type") == "review":
                    review = next((e for e in events if e["type"] == "submit" and e["node"] == ev["node"]
                                   and "commit" in e), None)
                    if review is not None:
                        (path.parent / ev["report_path"]).parent.mkdir(parents=True, exist_ok=True)
                        self._write_json(str(Path(name).parent / ev["report_path"]), {"repo": REPO, "base": review["sha"], "tip": review["commit"],
                                                            "diff_sha256": DIFF_DIGEST, "verdict": "GO"})
                fh.write(json.dumps(ev, sort_keys=True) + "\n")
        return path

    def _write_json(self, name: str, obj: Any) -> Path:
        path = self.base / name
        path.write_text(json.dumps(obj, indent=2, sort_keys=True), encoding="utf-8")
        return path

    def test_audit_child_starts_before_parent_completion(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        child = next(ev for ev in events if ev.get("graph") == "w4-t07" and ev["type"] == "submit")
        parent = next(ev for ev in events if ev.get("graph") == "w4-t01" and ev["type"] == "receipt")
        child["timestamp"] = parent["timestamp"] - 1
        manifest["caps"]["per_plane"]["local"] = 3
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted a child that started before its parent completed")
        self.assertEqual(report["invariants"]["I4"]["reason"], "dependency_started_before_parent_completion")

    def test_audit_unordered_shared_resources(self) -> None:
        manifest = _load_example_manifest()
        manifest["tasks"][0]["shared_resources"] = list(manifest["tasks"][3]["shared_resources"])
        events, ci, deploy = self._build_run(manifest)
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "ignored an unordered shared resource conflict")
        self.assertEqual(report["invariants"]["I1"]["reason"], "incomparable_shared_resource_overlap")

    def test_audit_per_plane_cap_overflow(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest, planes_override={"w4-t03": "local"})
        manifest["caps"]["per_plane"]["local"] = 1
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted a peak above the local plane cap")
        self.assertEqual(report["invariants"]["I4"]["reason"], "peak_exceeds_declared_plane_cap")

    def test_audit_quota_substring_is_not_exhaustion(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest, quota_fallback_kind="route_excluded")
        route = next(ev for ev in events if ev["type"] == "route")
        route["excluded"][0]["reason"] = "subscription_not_exhausted"
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted a non-exhausted route exclusion as quota proof")
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")

    def test_audit_wrong_pr_with_matching_task(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        ci[0]["pr_number"] = 999
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted CI evidence for another PR")
        self.assertEqual(report["invariants"]["I5"]["reason"], "ci_pr_head_run_mismatch")

    def test_audit_deploy_missing_included_commits(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        deploy[0].pop("included_commits")
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted deployment without included commits")
        self.assertEqual(report["invariants"]["I6"]["reason"], "missing_deploy_included_commits")

    def test_audit_fabricated_main_sha(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        deploy[0]["main_sha"] = "f" * 40
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted a deploy SHA missing from Git history")
        self.assertEqual(report["invariants"]["I6"]["reason"], "unverified_deploy_main_sha")

    def test_audit_orphan_review_receipt(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        self._write_ledger("with-submits.jsonl", events)
        events = [ev for ev in events if (ev["type"], ev.get("node_type")) != ("submit", "review")]
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events), ci, deploy)
        self.assertFalse(report["ok"], "accepted review receipts with zero review submits")
        self.assertEqual(report["invariants"]["I4"]["reason"], "orphan_worker_receipt")

    def test_audit_prefix_guessed_node_mapping(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        for ev in events:
            ev.pop("graph", None)
        report = self._verify(manifest, self._write_ledger("audit.jsonl", events, write_metadata=False), ci, deploy)
        self.assertFalse(report["ok"], "guessed task ownership from node ID prefixes")
        self.assertEqual(report["invariants"]["I2"]["reason"], "missing_or_unreadable_run_metadata")

    def test_batch_runner_evidence_scores_six_of_six(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest, batch_nodes=True, quota_fallback_kind="route_excluded")
        route = next(ev for ev in events if ev["type"] == "route")
        route["excluded"] = [{"cand": "claude-cloud/mock-model", "reason": "key_allows_only_exhausted"}]
        for ev in events:
            workro_ledger.validate_event(ev)
        path = self._write_ledger("ledger.jsonl", events)
        report = self._verify(manifest, path, ci, deploy)
        self.assertEqual(report["summary"]["passed_count"], 6, report)
        self.assertEqual(report["invariants"]["I2"]["evidence"]["first_pass_approved_count"], 8)

        metadata = json.loads((self.base / "run-metadata.json").read_text(encoding="utf-8"))
        metadata["manifest_node_map"]["w4-t02"] = metadata["manifest_node_map"]["w4-t01"]
        self._write_json("run-metadata.json", metadata)
        report = self._verify(manifest, path, ci, deploy)
        self.assertEqual(report["invariants"]["I2"]["reason"], "invalid_manifest_node_map")

    def test_batch_presubmit_fallback_requires_explicit_exhausted_quota_reason(self) -> None:
        manifest = _load_example_manifest()
        for reason in ("zero_quota", "quota_exhausted", "key_allows_only_exhausted"):
            with self.subTest(valid_reason=reason):
                events, ci, deploy = self._build_run(manifest, batch_nodes=True)
                failed = next(ev for ev in events if ev["type"] == "dispatch_failed")
                failed["reason"] = reason
                for ev in events:
                    workro_ledger.validate_event(ev)
                report = self._verify(manifest, self._write_ledger("ledger.jsonl", events), ci, deploy)
                self.assertEqual(report["summary"]["passed_count"], 6, report)
                fallbacks = report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"]
                self.assertEqual([fb["reason"] for fb in fallbacks], [reason])

        for reason in (None, "exhausted", "before_submit_point:exhausted", "quota", "", 0):
            with self.subTest(invalid_reason=reason):
                events, ci, deploy = self._build_run(manifest, batch_nodes=True)
                failed = next(ev for ev in events if ev["type"] == "dispatch_failed")
                if reason is None:
                    failed.pop("reason")
                else:
                    failed["reason"] = reason
                self.assertEqual(failed["readings_state"], "exhausted")
                report = self._verify(manifest, self._write_ledger("ledger.jsonl", events), ci, deploy)
                self.assertLess(report["summary"]["passed_count"], 6, report)
                self.assertFalse(report["invariants"]["I5"]["passed"], report["invariants"]["I5"])
                self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
                self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])

        # Same shape recorded as a before_submit_point receipt with no reason.
        events, ci, deploy = self._build_run(manifest, batch_nodes=True)
        failed = next(ev for ev in events if ev["type"] == "dispatch_failed")
        failed.update({"type": "receipt", "state": "before_submit_point"})
        failed.pop("status")
        failed.pop("reason")
        report = self._verify(manifest, self._write_ledger("ledger.jsonl", events), ci, deploy)
        self.assertLess(report["summary"]["passed_count"], 6, report)
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")

    def test_batch_evidence_rejects_bad_verdict_binding_and_missing_explicit_accept(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest, batch_nodes=True)
        path = self._write_ledger("ledger.jsonl", events)
        receipt = next(ev for ev in events if ev.get("node") == "run-fixture-1-rev" and ev["type"] == "receipt")
        report_path = self.base / receipt["report_path"]
        verdict = json.loads(report_path.read_text(encoding="utf-8"))
        for key, value in (("tip", "c" * 40), ("diff_sha256", "c" * 64), ("verdict", "NO-GO"), ("verdict", "approve")):
            with self.subTest(key=key, value=value):
                self._write_json(receipt["report_path"], {**verdict, key: value})
                report = self._verify(manifest, path, ci, deploy)
                self.assertEqual(report["invariants"]["I2"]["reason"], "missing_review_evidence")
        events = [ev for ev in events if not (ev.get("node") == "run-fixture-3-impl" and ev["type"] == "accept")]
        report = self._verify(manifest, self._write_ledger("ledger.jsonl", events), ci, deploy)
        self.assertEqual(report["invariants"]["I2"]["evidence"]["missing_review_tasks"], ["w4-t03"])

    def test_fallback_and_review_chain_require_matching_attempt_and_fence(self) -> None:
        manifest = _load_example_manifest()
        for field in ("attempt", "fence"):
            with self.subTest(field=field):
                events, ci, deploy = self._build_run(manifest, quota_fallback_kind="route_excluded")
                route = next(ev for ev in events if ev["type"] == "route")
                route[field] += 1
                report = self._verify(manifest, self._write_ledger("quota.jsonl", events), ci, deploy)
                self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")

                review = next(ev for ev in events if ev["type"] == "submit" and ev.get("node_type") == "review")
                review[field] += 1
                report = self._verify(manifest, self._write_ledger("review.jsonl", events), ci, deploy)
                self.assertEqual(report["invariants"]["I2"]["reason"], "missing_review_evidence")
                self.assertEqual(report["invariants"]["I4"]["reason"], "orphan_worker_receipt")

    def test_ci_binding_rejects_wrong_head_and_run_id(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        path = self._write_ledger("ledger.jsonl", events)
        for key, value in (("head_sha", "c" * 40), ("run_id", "another-run")):
            with self.subTest(key=key):
                wrong_ci = [{**ci[0], key: value}, *ci[1:]]
                report = self._verify(manifest, path, wrong_ci, deploy)
                self.assertEqual(report["invariants"]["I5"]["reason"], "ci_pr_head_run_mismatch")

    def test_deploy_rejects_existing_main_without_the_included_commit_ancestry(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        deploy[0]["main_sha"] = self.merge_shas[0]
        report = self._verify(manifest, self._write_ledger("ledger.jsonl", events), ci, deploy)
        self.assertEqual(report["invariants"]["I6"]["reason"], "unproven_deploy_ancestry")

    def test_example_manifest_and_schema_doc_contract(self) -> None:
        self.assertTrue(SCHEMA_DOC_PATH.is_file(), "docs/w4/manifest.schema.md must exist")
        self.assertTrue(EXAMPLE_MANIFEST_PATH.is_file(), "examples/w4/manifest.example.json must exist")
        schema_text = SCHEMA_DOC_PATH.read_text(encoding="utf-8")
        for marker in ("w4-manifest-v1", "I1", "I2", "I3", "I4", "I5", "I6", "workro.w4_verify"):
            self.assertIn(marker, schema_text)

        manifest = _load_example_manifest()
        self.assertEqual(manifest["schema_version"], "w4-manifest-v1")
        self.assertEqual(len(manifest["tasks"]), 10)
        roots = [t["id"] for t in manifest["tasks"] if not t["depends_on"]]
        fan_ins = [t["id"] for t in manifest["tasks"] if len(t["depends_on"]) >= 2]
        pitfalls = [t["id"] for t in manifest["tasks"] if t.get("pitfall_check")]
        edge_kinds = {
            edge["evidence"]["kind"]
            for t in manifest["tasks"]
            for edge in t["depends_on"]
        }
        self.assertEqual(len(roots), 6)
        self.assertGreaterEqual(len(fan_ins), 1)
        self.assertGreaterEqual(len(pitfalls), 1)
        self.assertEqual(edge_kinds, {"interface", "file", "resource"})

    def test_passing_run_all_invariants_pass_and_events_validate(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        for ev in events:
            workro_ledger.validate_event(ev)

        ledger_path = self._write_ledger("pass.jsonl", events)
        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertEqual(report["summary"]["passed_count"], 6)
        self.assertEqual(report["summary"]["failed_invariants"], [])
        for key in ("I1", "I2", "I3", "I4", "I5", "I6"):
            self.assertTrue(report["invariants"][key]["passed"], f"{key}: {report['invariants'][key]}")
            self.assertIsNone(report["invariants"][key]["reason"])

        self.assertEqual(report["invariants"]["I2"]["evidence"]["first_pass_approved_count"], 8)
        self.assertEqual(report["invariants"]["I3"]["evidence"]["non_remote_a_count"], 7)
        self.assertEqual(report["invariants"]["I3"]["evidence"]["task_planes"]["w4-t05"], "remote_a")
        self.assertEqual(
            set(report["invariants"]["I3"]["evidence"]["distinct_non_remote_a_planes"]),
            {"claude_cloud", "agy_cloud", "local"},
        )
        self.assertEqual(report["invariants"]["I4"]["evidence"]["peak_inflight"], 6)
        self.assertLess(report["invariants"]["I4"]["evidence"]["idle_eligible_ratio"], 0.10)
        self.assertEqual(report["invariants"]["I6"]["evidence"]["main_sha"], self.main_sha)
        self.assertEqual(report["invariants"]["I6"]["evidence"]["drift"], 0)

    # --- I1 failing and boundary cases ---

    def test_i1_fails_on_incomparable_pair_file_overlap_cross_wave(self) -> None:
        manifest = _load_example_manifest()
        # w4-t02 (wave 0) and w4-t07 (wave 1, depends only on w4-t01) are incomparable!
        manifest["tasks"][6]["allowed_files"].append("src/workro/w4_synth_beta.py")
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i1-overlap.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I1"]["passed"])
        self.assertEqual(report["invariants"]["I1"]["reason"], "incomparable_file_overlap")
        overlap_pairs = [tuple(o["tasks"]) for o in report["invariants"]["I1"]["evidence"]["overlaps"]]
        self.assertIn(("w4-t02", "w4-t07"), overlap_pairs)

    def test_i1_allows_comparable_pair_file_overlap(self) -> None:
        manifest = _load_example_manifest()
        # w4-t07 depends on w4-t01 -> comparable pair may share files (with companion test included).
        manifest["tasks"][6]["allowed_files"].extend(
            ["src/workro/w4_synth_alpha.py", "tests/test_w4_synth_alpha.py"]
        )
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i1-comparable.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertTrue(report["invariants"]["I1"]["passed"], report["invariants"]["I1"])

    def test_i1_fails_on_missing_synthetic_companion_test(self) -> None:
        manifest = _load_example_manifest()
        manifest["tasks"][0]["allowed_files"] = ["src/workro/w4_synth_alpha.py"]
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i1-missing-test.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I1"]["passed"])
        self.assertEqual(report["invariants"]["I1"]["reason"], "missing_companion_tests")
        self.assertIn("w4-t01", report["invariants"]["I1"]["evidence"]["missing_companion_tests"])

    def test_i1_reuses_scopecheck_for_tracked_companion_tests(self) -> None:
        repo_dir = str(self.base / "tracked-repo")
        _init_git_repo(
            repo_dir,
            str(self.home),
            {
                "src/workro/__init__.py": "",
                "src/workro/w4_synth_alpha.py": "def normalize_record(x):\n    return x\n",
                "tests/test_w4_synth_alpha.py": "from workro import w4_synth_alpha\n",
                "tests/test_alpha_extra.py": "import workro.w4_synth_alpha\n",
            },
        )
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i1-scopecheck.jsonl", events)

        # w4-t01 has tests/test_w4_synth_alpha.py, but omits tracked tests/test_alpha_extra.py!
        report_fail = w4_verify.verify(manifest, ledger_path, ci_records, deploy_records, repo_root=repo_dir)
        self.assertFalse(report_fail["ok"])
        self.assertFalse(report_fail["invariants"]["I1"]["passed"])
        self.assertEqual(report_fail["invariants"]["I1"]["reason"], "missing_companion_tests")
        self.assertIn(
            "tests/test_alpha_extra.py",
            report_fail["invariants"]["I1"]["evidence"]["missing_companion_tests"]["w4-t01"],
        )

        # Adding tests/test_alpha_extra.py makes I1 pass!
        manifest["tasks"][0]["allowed_files"].append("tests/test_alpha_extra.py")
        report_ok = w4_verify.verify(manifest, ledger_path, ci_records, deploy_records, repo_root=repo_dir)
        self.assertTrue(report_ok["invariants"]["I1"]["passed"], report_ok["invariants"]["I1"])

    def test_i1_fails_on_dependency_cycle(self) -> None:
        manifest = _load_example_manifest()
        manifest["tasks"][0]["imports"] = ["workro.w4_synth_zeta.summarize_alpha"]
        manifest["tasks"][0]["depends_on"] = [
            {
                "id": "w4-t07",
                "evidence": {"kind": "interface", "ref": "workro.w4_synth_zeta.summarize_alpha"},
            }
        ]
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i1-cycle.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I1"]["reason"], "dependency_cycle")

    def test_i1_fails_on_invalid_dependency_edge_kind(self) -> None:
        manifest = _load_example_manifest()
        manifest["tasks"][6]["depends_on"][0]["evidence"]["kind"] = "comment"
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i1-bad-edge.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I1"]["reason"], "invalid_dependency_edge")

    def test_i1_fails_on_unsupported_dependency_evidence(self) -> None:
        for index, declaration in ((0, "owned_interfaces"), (7, "reads"), (8, "shared_resources")):
            with self.subTest(declaration=declaration):
                manifest = _load_example_manifest()
                manifest["tasks"][index].pop(declaration)
                events, ci_records, deploy_records = self._build_run(manifest)
                ledger_path = self._write_ledger("i1-decorative-edge.jsonl", events)

                report = self._verify(manifest, ledger_path, ci_records, deploy_records)
                self.assertFalse(report["ok"])
                self.assertEqual(report["invariants"]["I1"]["reason"], "invalid_dependency_graph")
                self.assertIn("decorative_dependency", report["invariants"]["I1"]["evidence"]["error"])

    # --- I2 failing cases ---

    def test_i2_fails_when_fewer_than_7_first_pass_approvals(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            rework_tasks={"w4-t01", "w4-t03", "w4-t05", "w4-t09"},
        )
        ledger_path = self._write_ledger("i2-fail.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I2"]["passed"])
        self.assertEqual(report["invariants"]["I2"]["reason"], "insufficient_first_pass_approvals")
        self.assertEqual(report["invariants"]["I2"]["evidence"]["first_pass_approved_count"], 6)

    def test_i2_fails_when_review_evidence_missing(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        events = [ev for ev in events if not (ev.get("graph") == "w4-t04" and ev.get("node_type") == "review")]
        ledger_path = self._write_ledger("i2-missing.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I2"]["reason"], "missing_review_evidence")
        self.assertEqual(report["invariants"]["I2"]["evidence"]["missing_review_tasks"], ["w4-t04"])

    # --- I3 failing cases ---

    def test_i3_fails_when_fewer_than_5_non_remote_a_implementations(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            planes_override={
                "w4-t01": "remote-a",
                "w4-t02": "remote-a",
                "w4-t03": "remote-a",
                "w4-t05": "remote-a",
                "w4-t07": "remote-a",
                "w4-t10": "remote-a",
            },
        )
        ledger_path = self._write_ledger("i3-low-count.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I3"]["passed"])
        self.assertEqual(report["invariants"]["I3"]["reason"], "insufficient_non_remote_a_implementations")
        self.assertEqual(report["invariants"]["I3"]["evidence"]["non_remote_a_count"], 4)

    def test_i3_fails_when_all_non_remote_a_on_single_plane(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            planes_override={
                "w4-t01": "local",
                "w4-t02": "local",
                "w4-t03": "local",
                "w4-t04": "local",
                "w4-t06": "local",
                "w4-t08": "local",
                "w4-t09": "local",
            },
        )
        ledger_path = self._write_ledger("i3-single-plane.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I3"]["passed"])
        self.assertEqual(report["invariants"]["I3"]["reason"], "insufficient_distinct_non_remote_a_planes")

    def test_i3_fails_when_receipt_missing_placement(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        for ev in events:
            if ev.get("graph") == "w4-t01" and ev.get("type") == "receipt" and ev.get("node_type") == "implement":
                ev.pop("placement", None)
        ledger_path = self._write_ledger("i3-no-placement.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I3"]["reason"], "missing_receipt_plane")

    # --- I4 failing cases ---

    def test_i4_fails_when_peak_inflight_below_4(self) -> None:
        manifest = _load_example_manifest()
        base_t = 1_700_000_000.0
        # Spread the writers out so their review workers also fit within the peak.
        starts = {
            "w4-t01": base_t + 10.0,
            "w4-t02": base_t + 10.0,
            "w4-t03": base_t + 10.0,
            "w4-t04": base_t + 160.0,
            "w4-t05": base_t + 160.0,
            "w4-t06": base_t + 160.0,
            "w4-t07": base_t + 290.0,
            "w4-t08": base_t + 290.0,
            "w4-t09": base_t + 330.0,
        }
        events, ci_records, deploy_records = self._build_run(manifest, start_overrides=starts)
        ledger_path = self._write_ledger("i4-low-peak.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I4"]["passed"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "peak_inflight_below_min")
        self.assertEqual(report["invariants"]["I4"]["evidence"]["peak_inflight"], 3)

    def test_i4_fails_when_peak_inflight_above_6(self) -> None:
        manifest = _load_example_manifest()
        manifest["caps"]["max_inflight"] = 7
        base_t = 1_700_000_000.0
        # Overlap w4-t07 with all 6 roots so peak == 7.
        starts = {
            "w4-t01": base_t + 10.0,
            "w4-t02": base_t + 10.0,
            "w4-t03": base_t + 10.0,
            "w4-t04": base_t + 10.0,
            "w4-t05": base_t + 10.0,
            "w4-t06": base_t + 10.0,
            "w4-t07": base_t + 50.0,
            "w4-t08": base_t + 131.0,
            "w4-t09": base_t + 121.0,
            "w4-t10": base_t + 242.0,
        }
        events, ci_records, deploy_records = self._build_run(manifest, start_overrides=starts)
        ledger_path = self._write_ledger("i4-high-peak.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I4"]["passed"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "peak_inflight_above_max")
        self.assertEqual(report["invariants"]["I4"]["evidence"]["peak_inflight"], 7)

    def test_i4_fails_when_idle_eligible_slot_seconds_exceeds_10_percent(self) -> None:
        manifest = _load_example_manifest()
        base_t = 1_700_000_000.0
        # Delay w4-t07, w4-t08, w4-t09 by 120s after their deps finish while cap slots sit idle.
        starts = {
            "w4-t07": base_t + 230.0,
            "w4-t08": base_t + 250.0,
            "w4-t09": base_t + 240.0,
        }
        events, ci_records, deploy_records = self._build_run(manifest, start_overrides=starts)
        ledger_path = self._write_ledger("i4-idle.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I4"]["passed"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "excessive_idle_slot_seconds")
        self.assertGreaterEqual(report["invariants"]["I4"]["evidence"]["idle_eligible_ratio"], 0.10)

    def test_i4_fails_on_unclosed_submit_without_receipt(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        events = [
            ev
            for ev in events
            if not (ev.get("graph") == "w4-t06" and ev.get("type") == "receipt" and ev.get("node_type") == "implement")
        ]
        ledger_path = self._write_ledger("i4-unclosed.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "unverified_inflight_worker")

    def test_i4_fails_when_dispatch_id_replayed_across_tasks(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        replayed = "disp-w4-t01-1"
        for ev in events:
            if ev.get("graph") == "w4-t02" and ev.get("node_type") == "implement" and ev["type"] in ("submit", "receipt"):
                ev["sample_ref"] = replayed
        ledger_path = self._write_ledger("i4-cross-task-replay.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        i4 = report["invariants"]["I4"]
        self.assertFalse(i4["passed"])
        self.assertEqual(i4["reason"], "invalid_worker_submit_binding")
        self.assertEqual(i4["evidence"]["task_id"], "w4-t02")

    def test_i4_passes_with_distinct_dispatch_ids_across_tasks(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        refs = [ev["sample_ref"] for ev in events if ev["type"] == "submit" and ev.get("sample_ref") is not None]
        self.assertEqual(len(refs), len(set(refs)))
        report = self._verify(manifest, self._write_ledger("i4-distinct.jsonl", events), ci_records, deploy_records)
        self.assertTrue(report["invariants"]["I4"]["passed"], report["invariants"]["I4"])

    def test_i4_allows_null_local_audit_dispatch_ids_across_tasks(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, batch_nodes=True)
        audit_tasks = {
            ev["graph"] for ev in events
            if ev["type"] == "submit" and ev.get("placement") == "local_audit" and "sample_ref" not in ev
        }
        self.assertGreaterEqual(len(audit_tasks), 2)
        report = self._verify(manifest, self._write_ledger("i4-null-audit.jsonl", events), ci_records, deploy_records)
        self.assertTrue(report["invariants"]["I4"]["passed"], report["invariants"]["I4"])

    def test_extract_worker_intervals_tracks_dispatch_ids_globally(self) -> None:
        def pair(tid: str, ref: Any, *, placement: str = "local", node_type: str = "implement") -> List[Dict[str, Any]]:
            base = {"graph": tid, "node": f"{tid}-n", "node_type": node_type, "attempt": 1, "fence": 1,
                    "placement": placement}
            if ref is not None:
                base["sample_ref"] = ref
            return [
                {**base, "type": "submit", "status": "submitted", "timestamp": 1_700_000_000.0},
                {**base, "type": "receipt", "status": "completed", "exit_code": 0, "timestamp": 1_700_000_010.0},
            ]

        extract = w4_verify._extract_verified_worker_intervals
        tids = ["t-a", "t-b"]
        intervals, err, detail = extract(tids, {"t-a": pair("t-a", "disp-x"), "t-b": pair("t-b", "disp-x")})
        self.assertIsNone(intervals)
        self.assertEqual(err, "invalid_worker_submit_binding")
        self.assertEqual(detail["task_id"], "t-b")

        intervals, err, _ = extract(tids, {"t-a": pair("t-a", "disp-x"), "t-b": pair("t-b", "disp-y")})
        self.assertIsNone(err)
        self.assertEqual(len(intervals or []), 2)

        audit = {tid: pair(tid, None, placement="local_audit", node_type="review") for tid in tids}
        intervals, err, _ = extract(tids, audit)
        self.assertIsNone(err)
        self.assertEqual(len(intervals or []), 2)

    def test_i4_fails_on_missing_declared_caps(self) -> None:
        manifest = _load_example_manifest()
        manifest.pop("caps")
        events, ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i4-no-caps.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "missing_declared_caps")

    def test_i4_fails_when_peak_not_across_planes(self) -> None:
        manifest = _load_example_manifest()
        manifest["caps"]["per_plane"]["local"] = 6
        events, ci_records, deploy_records = self._build_run(
            manifest,
            planes_override={f"w4-t0{i}": "local" for i in range(1, 7)},
        )
        for ev in events:
            if ev.get("node_type") == "review" and "placement" in ev:
                ev["placement"] = "local"
        ledger_path = self._write_ledger("i4-one-plane.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "peak_not_across_planes")

    def test_i4_ignores_nonterminal_waiting_on_human_receipt_and_counts_peak_7(self) -> None:
        manifest = _load_example_manifest()
        manifest["caps"]["max_inflight"] = 8
        base_t = 1_700_000_000.0
        starts = {
            "w4-t01": base_t + 10.0,
            "w4-t02": base_t + 10.0,
            "w4-t03": base_t + 10.0,
            "w4-t04": base_t + 10.0,
            "w4-t05": base_t + 10.0,
            "w4-t06": base_t + 10.0,
            "w4-t07": base_t + 12.0,
            "w4-t08": base_t + 111.0,
            "w4-t09": base_t + 111.0,
            "w4-t10": base_t + 212.0,
        }
        durs = {f"w4-t{i:02d}": 100.0 for i in range(1, 11)}
        events, ci_records, deploy_records = self._build_run(
            manifest,
            rework_tasks=set(),
            start_overrides=starts,
            duration_overrides=durs,
        )
        augmented: List[Dict[str, Any]] = []
        for ev in events:
            augmented.append(ev)
            if (
                ev.get("type") == "submit"
                and ev.get("node_type") == "implement"
                and ev.get("graph") in ("w4-t01", "w4-t02")
            ):
                augmented.append(
                    {
                        "type": "receipt",
                        "graph": ev["graph"],
                        "node": ev["node"],
                        "node_type": "implement",
                        "attempt": ev["attempt"],
                        "fence": ev["fence"],
                        "placement": ev["placement"],
                        "sample_ref": ev["sample_ref"],
                        "status": "backpressure",
                        "state": "retryable_failed",
                        "reason": "waiting_on_human",
                        "exit_code": 20,
                        "timestamp": ev["timestamp"] + 1.0,
                    }
                )
        for ev in augmented:
            workro_ledger.validate_event(ev)
        ledger_path = self._write_ledger("i4-waiting-on-human-peak7.jsonl", augmented)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I4"]["passed"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "peak_inflight_above_max")
        self.assertEqual(report["invariants"]["I4"]["evidence"]["peak_inflight"], 7)

    def test_i4_fails_when_only_nonterminal_waiting_on_human_receipt_present(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        replaced: List[Dict[str, Any]] = []
        for ev in events:
            if ev.get("graph") == "w4-t06" and ev.get("type") == "receipt" and ev.get("node_type") == "implement":
                non_term = copy.deepcopy(ev)
                non_term["status"] = "backpressure"
                non_term["state"] = "retryable_failed"
                non_term["reason"] = "waiting_on_human"
                non_term["exit_code"] = 20
                replaced.append(non_term)
            else:
                replaced.append(ev)
        for ev in replaced:
            workro_ledger.validate_event(ev)
        ledger_path = self._write_ledger("i4-only-nonterminal.jsonl", replaced)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I4"]["passed"])
        self.assertEqual(report["invariants"]["I4"]["reason"], "unverified_inflight_worker")

    def test_i4_passes_when_nonterminal_receipt_closed_by_later_completed_within_peak(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        augmented: List[Dict[str, Any]] = []
        for ev in events:
            augmented.append(ev)
            if ev.get("graph") == "w4-t01" and ev.get("type") == "submit" and ev.get("node_type") == "implement":
                augmented.append(
                    {
                        "type": "receipt",
                        "graph": ev["graph"],
                        "node": ev["node"],
                        "node_type": "implement",
                        "attempt": ev["attempt"],
                        "fence": ev["fence"],
                        "placement": ev["placement"],
                        "sample_ref": ev["sample_ref"],
                        "status": "backpressure",
                        "state": "retryable_failed",
                        "reason": "waiting_on_human",
                        "exit_code": 20,
                        "timestamp": ev["timestamp"] + 1.0,
                    }
                )
        for ev in augmented:
            workro_ledger.validate_event(ev)
        ledger_path = self._write_ledger("i4-nonterminal-then-completed.jsonl", augmented)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertTrue(report["ok"], json.dumps(report, indent=2))
        self.assertEqual(report["invariants"]["I4"]["evidence"]["peak_inflight"], 6)
        self.assertEqual(report["invariants"]["I4"]["evidence"]["verified_worker_intervals"], 22)

    # --- I5 failing and route-fallback cases ---

    def _run_without_ci_or_deploy_for_t06(self):
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        task_id = "w4-t06"
        ci = [record for record in ci if record["task_id"] != task_id]
        deploy[0]["included_tasks"].remove(task_id)
        merge = next(row for row in events if row["graph"] == task_id and row["type"] == "merge")
        deploy[0]["included_commits"].remove(merge["commit"])
        events = [row for row in events if row["graph"] != task_id or row["type"] not in ("pr_opened", "merge")]
        return manifest, events, ci, deploy

    def _assert_t06_has_no_vm_exemption(self, report):
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_task_ci_record", report["invariants"]["I5"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "missing_deploy_task_coverage", report["invariants"]["I6"])

    def test_later_implement_revision_requires_ci_and_deploy_after_vm_accept(self) -> None:
        manifest, events, ci, deploy = self._run_without_ci_or_deploy_for_t06()
        writer = "w4-t06-impl"
        submit = next(row for row in events if row["node"] == writer and row["type"] == "submit")
        start = submit["timestamp"]
        vm = {**submit, "node_type": "vm_accept", "placement": "vm", "sample_ref": "vm-accept-t06"}
        vm_receipt = {
            **vm, "type": "receipt", "state": "completed", "status": "completed",
            "exit_code": 0, "timestamp": start + 1,
        }
        for row in events:
            if row["node"] == writer and row["type"] in ("submit", "receipt", "accept"):
                row.update(attempt=2, fence=2)
        submit["timestamp"] = start + 2
        index = events.index(submit)
        events[index:index] = [vm, vm_receipt]
        path = self._write_ledger("vm-then-implement.jsonl", events)

        report = self._verify(manifest, path, ci, deploy)
        for invariant in ("I1", "I2", "I3", "I4"):
            self.assertTrue(report["invariants"][invariant]["passed"], report["invariants"][invariant])
        self._assert_t06_has_no_vm_exemption(report)
        metadata_path = path.with_name("run-metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        del metadata["ci_run_map"]["w4-t06"]
        self._write_json(metadata_path.name, metadata)
        i5 = self._verify(manifest, path, ci, deploy)["invariants"]["I5"]
        self.assertEqual(i5["reason"], "invalid_ci_run_map", i5)

    def test_only_unrejected_vm_completion_with_integer_zero_is_exempt(self) -> None:
        for name, exit_code, placement, rejected in (
            ("valid", 0, "vm", False),
            ("rejected", 0, "vm", True),
            ("false", False, "vm", False),
            ("true", True, "vm", False),
            ("float", 0.0, "vm", False),
            ("string", "0", "vm", False),
            ("non-vm", 0, "local", False),
        ):
            with self.subTest(name=name):
                manifest, events, ci, deploy = self._run_without_ci_or_deploy_for_t06()
                task_id = "w4-t06"
                events = [
                    row for row in events if row["graph"] != task_id or (
                        row["node"] == f"{task_id}-impl" and row["type"] in ("handover", "submit", "receipt")
                    )
                ]
                vm_events = {row["type"]: row for row in events if row["graph"] == task_id}
                submit, receipt = vm_events["submit"], vm_events["receipt"]
                for row in (submit, receipt):
                    row.update(node_type="vm_accept", placement=placement)
                receipt["exit_code"] = exit_code
                if rejected:
                    events.insert(events.index(receipt) + 1, {
                        "type": "reject", "graph": task_id, "node": receipt["node"],
                        "attempt": 1, "fence": 1, "timestamp": receipt["timestamp"] + 1,
                    })
                path = self._write_ledger(f"vm-{name}.jsonl", events)
                if name == "valid":
                    metadata_path = path.with_name("run-metadata.json")
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                    for run_id in ("ci-106", "ci-101", False):
                        metadata["ci_run_map"][task_id] = run_id
                        self._write_json(metadata_path.name, metadata)
                        i5 = self._verify(manifest, path, ci, deploy)["invariants"]["I5"]
                        self.assertEqual(i5["reason"], "invalid_ci_run_map", i5)
                    del metadata["ci_run_map"][task_id]
                    self._write_json(metadata_path.name, metadata)
                report = self._verify(manifest, path, ci, deploy)
                if name == "valid":
                    for invariant in ("I5", "I6"):
                        self.assertTrue(report["invariants"][invariant]["passed"], report["invariants"][invariant])
                else:
                    self._assert_t06_has_no_vm_exemption(report)

    def test_i5_checks_the_run_id_of_an_optional_vm_binding(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest)
        task_id = "w4-t06"
        writer = f"{task_id}-impl"
        events = [row for row in events if row["graph"] != task_id or (
            row["node"] == writer and row["type"] in ("handover", "submit", "receipt", "pr_opened")
        )]
        for row in events:
            if row["node"] == writer and row["type"] in ("submit", "receipt"):
                row.update(node_type="vm_accept", placement="vm")
        path = self._write_ledger("optional-vm-ci.jsonl", events)
        i5 = self._verify(manifest, path, ci, deploy)["invariants"]["I5"]
        self.assertTrue(i5["passed"], i5)
        record = next(row for row in ci if row["task_id"] == task_id)
        record["run_id"] = "forged-ci-run"
        i5 = self._verify(manifest, path, ci, deploy)["invariants"]["I5"]
        self.assertEqual(i5["reason"], "ci_pr_head_run_mismatch", i5)

    def test_i5_passes_with_route_quota_exclusion_fallback(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            include_quota_fallback=True,
            quota_fallback_kind="route_excluded",
        )
        ledger_path = self._write_ledger("i5-route-fb.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertTrue(report["ok"], report["invariants"]["I5"])
        self.assertEqual(
            report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"][0]["kind"],
            "route_quota_exclusion",
        )

    def test_i5_fails_on_route_exclusion_without_timestamp(self) -> None:
        manifest = _load_example_manifest()
        events, ci, deploy = self._build_run(manifest, quota_fallback_kind="route_excluded")
        route = next(event for event in events if event["type"] == "route")
        route.pop("timestamp")

        report = self._verify(manifest, self._write_ledger("untimed-route.jsonl", events), ci, deploy)
        self.assertFalse(report["invariants"]["I5"]["passed"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")

    def test_i5_rejects_ci_evidence_without_observed_run_ids(self) -> None:
        manifest = _load_example_manifest()
        for supply_spec_run_id in (False, True):
            with self.subTest(supply_spec_run_id=supply_spec_run_id):
                events, ci, deploy = self._build_run(manifest, batch_nodes=True)
                ledger_path = self._write_ledger(
                    f"ci-spec-{supply_spec_run_id}/ledger.jsonl", events, write_metadata=False,
                )
                entries = {}
                for index, (task, record) in enumerate(zip(manifest["tasks"], ci), 1):
                    # Match the old planner's guessed ID, or a forged ID supplied by the spec.
                    run_id = 9000 + index if supply_spec_run_id else f"run-fixture-{index}-ci"
                    record["run_id"] = run_id
                    spec = {"ci_run_id": run_id} if supply_spec_run_id else {}
                    entries[task["id"]] = (index, None, spec)
                history = workro_ledger.Ledger(str(ledger_path.parent))
                plan_check.record_manifest_nodes(history, "run-fixture", entries)

                report = self._verify(manifest, ledger_path, ci, deploy)
                self.assertFalse(report["invariants"]["I5"]["passed"])
                self.assertEqual(report["invariants"]["I5"]["reason"], "invalid_ci_run_map")
                metadata = json.loads((ledger_path.parent / "run-metadata.json").read_text(encoding="utf-8"))
                self.assertNotIn("ci_run_map", metadata)

    def test_i5_fails_without_zero_quota_fallback(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, include_quota_fallback=False)
        ledger_path = self._write_ledger("i5-no-fb.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I5"]["passed"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")

    def test_i5_fails_on_route_exclusion_with_same_canonical_plane(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            planes_override={"w4-t02": "vm"},
            quota_fallback_kind="route_excluded",
        )
        route = next(event for event in events if event.get("type") == "route")
        route["excluded"] = [{"cand": "vm_pro", "reason": "quota_exhausted"}]
        workro_ledger.validate_event(route)
        ledger_path = self._write_ledger("i5-route-same-canonical-plane.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["invariants"]["I5"]["passed"], report["invariants"]["I5"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
        self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])
        self.assertFalse(report["ok"])

    def _presubmit_fallback_report(
        self,
        name: str,
        failed_lane: Any,
        failed_placement: Any,
        sub_lane: Any,
        sub_placement: Any,
    ) -> Dict[str, Any]:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, quota_fallback_kind="pre_submit")
        failed = next(ev for ev in events if ev["type"] == "dispatch_failed")
        submit = next(
            ev for ev in events
            if ev.get("graph") == "w4-t02" and ev["type"] == "submit" and ev.get("node_type") == "implement"
        )
        for ev, lane, placement in ((failed, failed_lane, failed_placement), (submit, sub_lane, sub_placement)):
            for key, value in (("lane", lane), ("placement", placement)):
                if value is None:
                    ev.pop(key, None)
                else:
                    ev[key] = value
        return self._verify(manifest, self._write_ledger(name, events), ci_records, deploy_records)

    def test_i5_presubmit_rejects_different_lane_on_same_canonical_plane(self) -> None:
        report = self._presubmit_fallback_report(
            "i5-presubmit-same-plane.jsonl", "claude-a", "claude_cloud", "claude-b", "claude-cloud"
        )
        self.assertFalse(report["invariants"]["I5"]["passed"], report["invariants"]["I5"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
        self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])
        self.assertFalse(report["ok"])

    def test_i5_presubmit_rejects_uncanonical_or_missing_fallback_placement(self) -> None:
        for placement in ("mystery-plane", None):
            with self.subTest(placement=placement):
                report = self._presubmit_fallback_report(
                    "i5-presubmit-uncanonical.jsonl", "claude-a", "claude_cloud", "other-lane", placement
                )
                self.assertFalse(report["invariants"]["I5"]["passed"], report["invariants"]["I5"])
                self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
                self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])

    def test_i5_presubmit_accepts_different_canonical_plane(self) -> None:
        report = self._presubmit_fallback_report(
            "i5-presubmit-cross-plane.jsonl", "claude-a", "claude_cloud", "agy-a", "agy_cloud"
        )
        self.assertTrue(report["invariants"]["I5"]["passed"], report["invariants"]["I5"])
        fallbacks = report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"]
        self.assertEqual(len(fallbacks), 1, fallbacks)
        self.assertEqual(fallbacks[0]["failed_placement"], "claude_cloud")
        self.assertEqual(fallbacks[0]["fallback_placement"], "agy_cloud")

    def test_i5_presubmit_legacy_without_canonical_failed_placement_accepts_different_lane(self) -> None:
        for placement in (None, "legacy-pool"):
            with self.subTest(placement=placement):
                report = self._presubmit_fallback_report(
                    "i5-presubmit-legacy.jsonl", "claude-a", placement, "agy-a", "agy_cloud"
                )
                self.assertTrue(report["invariants"]["I5"]["passed"], report["invariants"]["I5"])
                fallbacks = report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"]
                self.assertEqual([fb["fallback_lane"] for fb in fallbacks], ["agy-a"])

    def test_i5_fails_on_same_lane_retry_followed_by_review_submit(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, include_quota_fallback=False)
        augmented: List[Dict[str, Any]] = []
        for ev in events:
            if ev.get("graph") == "w4-t02" and ev.get("type") == "submit" and ev.get("node_type") == "implement":
                augmented.append(
                    {
                        "type": "dispatch_failed",
                        "graph": "w4-t02",
                        "node": ev["node"],
                        "lane": "lane-agy_cloud",
                        "placement": "agy_cloud",
                        "reason": "zero_quota",
                        "attempt": 1,
                        "fence": 1,
                        "status": "pre_submit_failure",
                        "readings_state": "exhausted",
                        "timestamp": ev["timestamp"] - 2.0,
                    }
                )
                augmented.append(ev)
            else:
                augmented.append(ev)
        for ev in augmented:
            workro_ledger.validate_event(ev)
        ledger_path = self._write_ledger("i5-same-lane-plus-review.jsonl", augmented)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        for key in ("I1", "I2", "I3", "I4", "I6"):
            self.assertTrue(report["invariants"][key]["passed"], f"{key}: {report['invariants'][key]}")
        self.assertFalse(report["invariants"]["I5"]["passed"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
        self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])

    def test_i5_fails_on_same_lane_retry_followed_by_rework_on_other_plane(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            include_quota_fallback=False,
            rework_tasks={"w4-t02", "w4-t05"},
        )
        augmented: List[Dict[str, Any]] = []
        for ev in events:
            if (
                ev.get("graph") == "w4-t02"
                and ev.get("type") == "submit"
                and ev.get("node_type") == "implement"
                and ev.get("attempt") == 1
            ):
                augmented.append(
                    {
                        "type": "dispatch_failed",
                        "graph": "w4-t02",
                        "node": ev["node"],
                        "lane": "lane-agy_cloud",
                        "placement": "agy_cloud",
                        "reason": "zero_quota",
                        "attempt": 1,
                        "fence": 1,
                        "status": "pre_submit_failure",
                        "readings_state": "exhausted",
                        "timestamp": ev["timestamp"] - 2.0,
                    }
                )
                augmented.append(ev)
            elif (
                ev.get("graph") == "w4-t02"
                and ev.get("node_type") == "implement"
                and ev.get("attempt") == 2
            ):
                rework_ev = copy.deepcopy(ev)
                rework_ev["placement"] = "vm"
                if "lane" in rework_ev:
                    rework_ev["lane"] = "lane-vm"
                augmented.append(rework_ev)
            else:
                augmented.append(ev)
        for ev in augmented:
            workro_ledger.validate_event(ev)
        ledger_path = self._write_ledger("i5-same-lane-then-rework.jsonl", augmented)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I5"]["passed"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
        self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])

    def test_i5_fails_on_route_exclusion_with_same_plane_impl_and_review_submit(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, include_quota_fallback=False)
        augmented: List[Dict[str, Any]] = []
        for ev in events:
            if ev.get("graph") == "w4-t02" and ev.get("type") == "submit" and ev.get("node_type") == "implement":
                augmented.append(
                    {
                        "type": "route",
                        "graph": "w4-t02",
                        "node": ev["node"],
                        "lane": "lane-agy_cloud",
                        "placement": "agy_cloud",
                        "attempt": 1,
                        "fence": 1,
                        "excluded": [{"cand": "agy-cloud", "reason": "quota_exhausted"}],
                        "timestamp": ev["timestamp"] - 2.0,
                    }
                )
                augmented.append(ev)
            else:
                augmented.append(ev)
        for ev in augmented:
            workro_ledger.validate_event(ev)
        ledger_path = self._write_ledger("i5-route-same-plane-plus-review.jsonl", augmented)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I5"]["passed"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_zero_quota_fallback")
        self.assertEqual(report["invariants"]["I5"]["evidence"]["zero_quota_fallbacks"], [])

    def test_i5_fails_when_ci_run_exceeds_300s(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            ci_durations={"w4-t03": 301.0},
        )
        ledger_path = self._write_ledger("i5-slow-ci.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I5"]["passed"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "ci_duration_exceeded")
        self.assertEqual(report["invariants"]["I5"]["evidence"]["slow_ci_runs"][0]["task_id"], "w4-t03")

    def test_i5_accepts_300s_boundary_and_rejects_failed_ci(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            ci_durations={"w4-t03": 300.0},
        )
        ledger_path = self._write_ledger("i5-300s-ok.jsonl", events)
        report_ok = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertTrue(report_ok["ok"], report_ok["invariants"]["I5"])

        events2, ci2, deploy2 = self._build_run(manifest, ci_statuses={"w4-t03": "failed"})
        ledger_path2 = self._write_ledger("i5-failed-ci.jsonl", events2)
        report_fail = self._verify(manifest, ledger_path2, ci2, deploy2)
        self.assertFalse(report_fail["ok"])
        self.assertEqual(report_fail["invariants"]["I5"]["reason"], "ci_run_not_passed")

    def test_i5_fails_when_ci_records_missing(self) -> None:
        manifest = _load_example_manifest()
        events, _ci_records, deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i5-missing-ci.jsonl", events)

        report = self._verify(manifest, ledger_path, None, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I5"]["reason"], "missing_ci_records")
        self.assertFalse(report["invariants"]["I6"]["passed"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "missing_lifecycle_timestamp")

    # --- I6 failing cases ---

    def test_i6_fails_on_nonzero_drift(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, deploy_drift=1)
        ledger_path = self._write_ledger("i6-drift.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertFalse(report["invariants"]["I6"]["passed"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "nonzero_deploy_drift")

    def test_i6_fails_on_multiple_deploy_main_shas(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(
            manifest,
            deploy_shas={"w4-t10": MAIN_SHA_B},
        )
        ledger_path = self._write_ledger("i6-multi-sha.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "multiple_deploy_main_shas")

    def test_i6_fails_on_unreviewed_deploy_sha_or_wrong_command(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest, deploy_reviewed=False)
        ledger_path = self._write_ledger("i6-unrev.jsonl", events)
        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertEqual(report["invariants"]["I6"]["reason"], "unreviewed_deploy_main_sha")

        events2, ci2, deploy2 = self._build_run(manifest, deploy_command="manual-deploy")
        ledger_path2 = self._write_ledger("i6-cmd.jsonl", events2)
        report2 = self._verify(manifest, ledger_path2, ci2, deploy2)
        self.assertEqual(report2["invariants"]["I6"]["reason"], "invalid_deploy_mechanism")

    def test_i6_fails_on_non_independent_timestamps(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        # Clone the write timestamp onto the intake event for w4-t01.
        write_ts = next(
            ev["timestamp"]
            for ev in events
            if ev.get("graph") == "w4-t01" and ev.get("type") == "receipt" and ev.get("node_type") == "implement"
        )
        for ev in events:
            if ev.get("graph") == "w4-t01" and ev.get("type") == "handover":
                ev["timestamp"] = write_ts
        ledger_path = self._write_ledger("i6-dup-ts.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "non_independent_timestamps")

    def test_i6_fails_on_out_of_order_timestamps(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        for ev in events:
            if ev.get("graph") == "w4-t01" and ev.get("type") == "merge":
                ev["timestamp"] = ci_records[0]["started_at"] - 1.0
        ledger_path = self._write_ledger("i6-order.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, deploy_records)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "invalid_timestamp_order")

    def test_i6_fails_when_deploy_records_missing(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, _deploy_records = self._build_run(manifest)
        ledger_path = self._write_ledger("i6-no-deploy.jsonl", events)

        report = self._verify(manifest, ledger_path, ci_records, None)
        self.assertFalse(report["ok"])
        self.assertEqual(report["invariants"]["I6"]["reason"], "missing_deploy_records")

    def test_i6_accepts_iso8601_timestamps_and_fails_on_missing_merge_or_pr(self) -> None:
        from datetime import datetime, timezone

        def _iso(ts: float) -> str:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        for ev in events:
            if "timestamp" in ev:
                ev["timestamp"] = _iso(ev["timestamp"])
        for rec in ci_records:
            rec["started_at"] = _iso(rec["started_at"])
            rec["completed_at"] = _iso(rec["completed_at"])
        for dep in deploy_records:
            dep["deployed_at"] = _iso(dep["deployed_at"])

        ledger_ok = self._write_ledger("i6-iso.jsonl", events)
        report_ok = self._verify(manifest, ledger_ok, ci_records, deploy_records)
        self.assertTrue(report_ok["ok"], report_ok)

        no_merge = [ev for ev in events if not (ev.get("graph") == "w4-t08" and ev.get("type") == "merge")]
        ledger_nm = self._write_ledger("i6-no-merge.jsonl", no_merge)
        report_nm = self._verify(manifest, ledger_nm, ci_records, deploy_records)
        self.assertEqual(report_nm["invariants"]["I6"]["reason"], "missing_merge_evidence")

        no_pr = [ev for ev in events if not (ev.get("graph") == "w4-t08" and ev.get("type") == "pr_opened")]
        ledger_np = self._write_ledger("i6-no-pr.jsonl", no_pr)
        report_np = self._verify(manifest, ledger_np, ci_records, deploy_records)
        self.assertEqual(report_np["invariants"]["I6"]["reason"], "missing_lifecycle_timestamp")

    def test_missing_ledger_fails_closed(self) -> None:
        manifest = _load_example_manifest()
        report = self._verify(manifest, self.base / "nonexistent.jsonl", [], [])
        self.assertFalse(report["ok"])
        self.assertTrue(report["invariants"]["I1"]["passed"])
        for key in ("I2", "I3", "I4", "I5", "I6"):
            self.assertFalse(report["invariants"][key]["passed"])
            self.assertEqual(report["invariants"][key]["reason"], "missing_ledger")

    # --- CLI and symlinked temp path tests ---

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = _clean_git_env(str(self.home))
        env["PYTHONPATH"] = str(SRC_DIR)
        return subprocess.run(
            [sys.executable, "-B", "-m", "workro.w4_verify", *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_passing_and_symlinked_paths(self) -> None:
        manifest = _load_example_manifest()
        events, ci_records, deploy_records = self._build_run(manifest)
        self._write_ledger("real_inputs/ledger.jsonl", events)
        real_dir = self.base / "real_inputs"
        self._write_json("real_inputs/manifest.json", manifest)
        self._write_json("real_inputs/ci.json", ci_records)
        self._write_json("real_inputs/deploy.json", deploy_records)

        link_dir = self.base / "symlink_inputs"
        os.symlink(str(real_dir), str(link_dir))

        proc = self._run_cli(
            "--manifest",
            str(link_dir / "manifest.json"),
            "--ledger",
            str(link_dir / "ledger.jsonl"),
            "--ci",
            str(link_dir / "ci.json"),
            "--deploy",
            str(link_dir / "deploy.json"),
            "--repo-root", self.synth_repo,
        )
        self.assertEqual(proc.returncode, w4_verify.EXIT_OK, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["summary"]["passed_count"], 6)

    def test_cli_omitted_ci_and_deploy_fails_with_typed_reasons(self) -> None:
        manifest = _load_example_manifest()
        events, _ci, _deploy = self._build_run(manifest)
        m_path = self._write_json("m.json", manifest)
        l_path = self._write_ledger("l.jsonl", events)

        proc = self._run_cli("--manifest", str(m_path), "--ledger", str(l_path))
        self.assertEqual(proc.returncode, w4_verify.EXIT_FAIL, proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertFalse(doc["ok"])
        self.assertEqual(doc["invariants"]["I5"]["reason"], "missing_ci_records")
        self.assertEqual(doc["invariants"]["I6"]["reason"], "missing_deploy_records")


if __name__ == "__main__":
    unittest.main()
