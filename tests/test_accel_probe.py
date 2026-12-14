"""Unit tests for read-only, model-free `workro.accel_probe` (synthetic snapshots only)."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from types import MappingProxyType
import unittest

from workro import accel_probe


REPO_ROOT = Path(__file__).resolve().parent.parent
ACCEL_PROBE_PATH = REPO_ROOT / "src" / "workro" / "accel_probe.py"


def _healthy_snapshot() -> dict:
    return {
        "suite": {
            "full_suite": True,
            "workers": 4,
            "cpu_count": 4,
        },
        "merge_queue": [
            {
                "id": 101,
                "approved": True,
                "conflict_free": True,
                "waiting_to_merge": True,
            },
            {
                "id": 102,
                "approved": False,
                "conflict_free": True,
                "waiting_to_merge": True,
            },
        ],
        "tasks": {
            "ready_roots": 2,
            "ready_tasks": 2,
            "active_cloud_cap": 2,
            "safe_cloud_cap": 4,
        },
        "planes": [
            {
                "name": "local-a",
                "plane": "local",
                "healthy": True,
                "zero_host_cpu": False,
                "idle_seconds": 120,
            },
            {
                "name": "cloud-a",
                "plane": "cloud",
                "healthy": True,
                "zero_host_cpu": True,
                "quota_remaining_pct": 80,
                "idle_seconds": 30,
            },
            {
                "name": "remote-a",
                "plane": "remote",
                "healthy": True,
                "zero_host_cpu": False,
                "idle_seconds": 60,
            },
        ],
    }


class AccelProbeTests(unittest.TestCase):
    def _assert_finding_shape(self, finding: dict) -> None:
        self.assertEqual(set(finding.keys()), set(accel_probe.FINDING_KEYS))
        for key in accel_probe.FINDING_KEYS:
            self.assertIs(type(finding[key]), str)
            self.assertTrue(finding[key].strip(), f"empty {key} in {finding!r}")

    def test_module_has_no_network_or_subprocess_imports(self) -> None:
        tree = ast.parse(ACCEL_PROBE_PATH.read_text(encoding="utf-8"))
        forbidden = {"subprocess", "socket", "urllib", "http", "ftplib", "smtplib", "os", "pathlib"}
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & forbidden, set())

    def test_healthy_snapshot_returns_empty_list_without_mutating_input(self) -> None:
        snap = _healthy_snapshot()
        before = copy.deepcopy(snap)
        self.assertEqual(accel_probe.probe(snap), [])
        self.assertEqual(snap, before)

        frozen = MappingProxyType(
            {
                "suite": MappingProxyType(snap["suite"]),
                "merge_queue": [MappingProxyType(item) for item in snap["merge_queue"]],
                "tasks": MappingProxyType(snap["tasks"]),
                "planes": [MappingProxyType(item) for item in snap["planes"]],
            }
        )
        self.assertEqual(accel_probe.probe(frozen), [])

    def test_signal_c_fires_when_one_of_multiple_cloud_planes_qualifies(self) -> None:
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 5, "active_cloud_cap": 2, "safe_cloud_cap": 4})
        snap["planes"].append(
            {
                "name": "cloud-b",
                "plane": "cloud",
                "healthy": True,
                "zero_host_cpu": True,
                "quota_remaining_pct": 65,
                "idle_seconds": 10,
            }
        )
        snap["planes"][1]["quota_remaining_pct"] = 20
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED)
        self.assertIn("cloud-b", findings[0]["detail"])
        self.assertNotIn("cloud-a", findings[0]["detail"])

    # --- Signal (a): full suite single-process while cpu_count >= 2 ---

    def test_signal_a_fires_on_single_process_full_suite_with_multicore_host(self) -> None:
        for cpu_count in (2, 8):
            with self.subTest(cpu_count=cpu_count):
                snap = _healthy_snapshot()
                snap["suite"] = {"full_suite": True, "workers": 1, "cpu_count": cpu_count}
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                finding = findings[0]
                self._assert_finding_shape(finding)
                self.assertEqual(finding["signal"], accel_probe.SIGNAL_SINGLE_PROCESS_SUITE)
                self.assertEqual(finding["severity"], accel_probe.SEVERITY_WARN)
                self.assertIn(str(cpu_count), finding["detail"])
                self.assertIn("run-full-suite.sh", finding["suggestion"])

    def test_signal_a_silent_when_healthy(self) -> None:
        healthy_suites = (
            {"full_suite": True, "workers": 2, "cpu_count": 2},
            {"full_suite": True, "workers": 1, "cpu_count": 1},
            {"full_suite": False, "workers": 1, "cpu_count": 8},
        )
        for suite in healthy_suites:
            with self.subTest(suite=suite):
                snap = _healthy_snapshot()
                snap["suite"] = suite
                self.assertEqual(accel_probe.probe(snap), [])

    def test_signal_a_malformed_or_missing_gives_unknown(self) -> None:
        bad_suites = (
            None,
            [],
            {},
            {"full_suite": "yes", "workers": 1, "cpu_count": 4},
            {"full_suite": 1, "workers": 1, "cpu_count": 4},
            {"full_suite": True, "workers": 0, "cpu_count": 4},
            {"full_suite": True, "workers": True, "cpu_count": 4},
            {"full_suite": True, "workers": 1, "cpu_count": 0},
            {"full_suite": True, "workers": 1, "cpu_count": False},
            {"full_suite": True, "workers": 1, "cpu_count": "4"},
        )
        for bad in bad_suites:
            with self.subTest(suite=bad):
                snap = _healthy_snapshot()
                snap["suite"] = bad
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                self._assert_finding_shape(findings[0])
                self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_SINGLE_PROCESS_SUITE)
                self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        snap = _healthy_snapshot()
        del snap["suite"]
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_SINGLE_PROCESS_SUITE)
        self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

    # --- Signal (b): >= 2 approved, conflict-free PRs waiting to merge ---

    def test_signal_b_fires_when_two_or_more_ready_prs_wait(self) -> None:
        snap = _healthy_snapshot()
        snap["merge_queue"] = [
            {"id": 205, "approved": True, "conflict_free": True, "waiting_to_merge": True},
            {"id": 201, "approved": True, "conflict_free": True, "waiting_to_merge": True},
            {"id": 209, "approved": True, "conflict_free": False, "waiting_to_merge": True},
        ]
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self._assert_finding_shape(finding)
        self.assertEqual(finding["signal"], accel_probe.SIGNAL_MERGE_QUEUE_BATCHABLE)
        self.assertEqual(finding["severity"], accel_probe.SEVERITY_WARN)
        self.assertIn("#201, #205", finding["detail"])
        self.assertIn("combined-tree", finding["suggestion"])
        self.assertIn("consecutive merges", finding["suggestion"])

    def test_signal_b_silent_when_fewer_than_two_eligible_prs(self) -> None:
        queues = (
            [],
            [{"id": "pr-1", "approved": True, "conflict_free": True, "waiting_to_merge": True}],
            [
                {"id": 1, "approved": True, "conflict_free": True, "waiting_to_merge": True},
                {"id": 2, "approved": False, "conflict_free": True, "waiting_to_merge": True},
                {"id": 3, "approved": True, "conflict_free": False, "waiting_to_merge": True},
                {"id": 4, "approved": True, "conflict_free": True, "waiting_to_merge": False},
            ],
        )
        for queue in queues:
            with self.subTest(queue=queue):
                snap = _healthy_snapshot()
                snap["merge_queue"] = queue
                self.assertEqual(accel_probe.probe(snap), [])

    def test_signal_b_malformed_or_missing_gives_unknown(self) -> None:
        bad_queues = (
            None,
            {},
            ["not-a-dict"],
            [{"id": "", "approved": True, "conflict_free": True, "waiting_to_merge": True}],
            [{"id": 0, "approved": True, "conflict_free": True, "waiting_to_merge": True}],
            [{"id": True, "approved": True, "conflict_free": True, "waiting_to_merge": True}],
            [{"id": 10, "approved": "true", "conflict_free": True, "waiting_to_merge": True}],
            [{"id": 10, "approved": True, "conflict_free": None, "waiting_to_merge": True}],
            [{"id": 10, "approved": True, "conflict_free": True}],
            [
                {"id": 10, "approved": True, "conflict_free": True, "waiting_to_merge": True},
                {"id": "#10", "approved": True, "conflict_free": True, "waiting_to_merge": True},
            ],
        )
        for bad in bad_queues:
            with self.subTest(merge_queue=bad):
                snap = _healthy_snapshot()
                snap["merge_queue"] = bad
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                self._assert_finding_shape(findings[0])
                self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_MERGE_QUEUE_BATCHABLE)
                self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        snap = _healthy_snapshot()
        del snap["merge_queue"]
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_MERGE_QUEUE_BATCHABLE)
        self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

    # --- Signal (c): ready_roots > active_cloud_cap with healthy zero-host-CPU cloud >= 50% quota ---

    def test_signal_c_fires_and_suggests_min_of_ready_roots_and_safe_cloud_cap(self) -> None:
        cases = (
            # (ready_roots, active_cloud_cap, safe_cloud_cap, quota_pct, expected_target)
            (5, 2, 4, 50, 4),
            (3, 1, 6, 85.5, 3),
            (4, 0, 2, 100, 2),
        )
        for ready_roots, active_cap, safe_cap, quota, expected in cases:
            with self.subTest(ready_roots=ready_roots, active_cap=active_cap, safe_cap=safe_cap, quota=quota):
                snap = _healthy_snapshot()
                snap["tasks"]["ready_roots"] = ready_roots
                snap["tasks"]["active_cloud_cap"] = active_cap
                snap["tasks"]["safe_cloud_cap"] = safe_cap
                snap["planes"][1]["quota_remaining_pct"] = quota
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                finding = findings[0]
                self._assert_finding_shape(finding)
                self.assertEqual(finding["signal"], accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED)
                self.assertEqual(finding["severity"], accel_probe.SEVERITY_WARN)
                self.assertIn("cloud-a", finding["detail"])
                self.assertIn(f"to {expected} ", finding["suggestion"])

    def test_signal_c_silent_when_healthy_or_constraints_not_met(self) -> None:
        # Already at active_cloud_cap == ready_roots
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 2, "active_cloud_cap": 2, "safe_cloud_cap": 4})
        self.assertEqual(accel_probe.probe(snap), [])

        # Already at safe_cloud_cap
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 6, "active_cloud_cap": 4, "safe_cloud_cap": 4})
        self.assertEqual(accel_probe.probe(snap), [])

        # Quota below 50%
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 5, "active_cloud_cap": 2, "safe_cloud_cap": 4})
        snap["planes"][1]["quota_remaining_pct"] = 49.9
        self.assertEqual(accel_probe.probe(snap), [])

        # Cloud plane unhealthy (quota may be None when down)
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 5, "active_cloud_cap": 2, "safe_cloud_cap": 4})
        snap["planes"][1]["healthy"] = False
        snap["planes"][1]["quota_remaining_pct"] = None
        self.assertEqual(accel_probe.probe(snap), [])

        # Cloud plane uses host CPU (zero_host_cpu=False)
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 5, "active_cloud_cap": 2, "safe_cloud_cap": 4})
        snap["planes"][1]["zero_host_cpu"] = False
        self.assertEqual(accel_probe.probe(snap), [])

        # No cloud planes configured
        snap = _healthy_snapshot()
        snap["tasks"].update({"ready_roots": 5, "active_cloud_cap": 0, "safe_cloud_cap": 4})
        snap["planes"] = []
        self.assertEqual(accel_probe.probe(snap), [])

    def test_signal_c_malformed_or_missing_gives_unknown(self) -> None:
        for field, bad_val in (
            ("ready_roots", -1),
            ("ready_roots", True),
            ("active_cloud_cap", -1),
            ("active_cloud_cap", "2"),
            ("safe_cloud_cap", -1),
            ("safe_cloud_cap", None),
        ):
            with self.subTest(field=field, bad_val=bad_val):
                snap = _healthy_snapshot()
                snap["tasks"][field] = bad_val
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED)
                self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        # Healthy zero-host-CPU cloud plane missing quota
        snap = _healthy_snapshot()
        del snap["planes"][1]["quota_remaining_pct"]
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED)
        self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        # Cloud plane missing zero_host_cpu
        snap = _healthy_snapshot()
        del snap["planes"][1]["zero_host_cpu"]
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED)
        self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        # Out-of-range or NaN quota
        for bad_quota in (-0.1, 100.1, float("nan"), float("inf"), True, "80"):
            with self.subTest(quota=bad_quota):
                snap = _healthy_snapshot()
                snap["planes"][1]["quota_remaining_pct"] = bad_quota
                findings = accel_probe.probe(snap)
                signals = {f["signal"]: f["severity"] for f in findings}
                self.assertEqual(
                    signals[accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED],
                    accel_probe.SEVERITY_UNKNOWN,
                )

    # --- Signal (d): healthy off-host plane idle > 60 s with ready tasks ---

    def test_signal_d_fires_on_healthy_idle_off_host_plane_with_ready_tasks(self) -> None:
        for plane_kind, idle_s in (("remote", 60.5), ("vm", 90), ("cloud", 180)):
            with self.subTest(plane_kind=plane_kind, idle_s=idle_s):
                snap = _healthy_snapshot()
                snap["tasks"]["ready_tasks"] = 1
                snap["planes"] = [
                    {
                        "name": f"{plane_kind}-a",
                        "plane": plane_kind,
                        "healthy": True,
                        "zero_host_cpu": plane_kind == "cloud",
                        "quota_remaining_pct": 80 if plane_kind == "cloud" else None,
                        "idle_seconds": idle_s,
                    }
                ]
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                finding = findings[0]
                self._assert_finding_shape(finding)
                self.assertEqual(finding["signal"], accel_probe.SIGNAL_IDLE_OFF_HOST_PLANE)
                self.assertEqual(finding["severity"], accel_probe.SEVERITY_WARN)
                self.assertIn(f"{plane_kind}-a", finding["detail"])

    def test_signal_d_silent_at_boundary_or_when_no_ready_tasks_or_local_or_unhealthy(self) -> None:
        # Exactly 60s on healthy off-host plane
        snap = _healthy_snapshot()
        snap["planes"][2]["idle_seconds"] = 60.0
        self.assertEqual(accel_probe.probe(snap), [])

        # Idle > 60s but ready_tasks == 0
        snap = _healthy_snapshot()
        snap["tasks"]["ready_tasks"] = 0
        snap["planes"][2]["idle_seconds"] = 600
        self.assertEqual(accel_probe.probe(snap), [])

        # Unhealthy off-host plane idle > 60s (or idle_seconds omitted while down)
        for idle_val in (300, None):
            with self.subTest(idle_val=idle_val):
                snap = _healthy_snapshot()
                snap["planes"][2]["healthy"] = False
                snap["planes"][2]["idle_seconds"] = idle_val
                self.assertEqual(accel_probe.probe(snap), [])

        # Local plane idle > 60s does not fire off-host signal
        snap = _healthy_snapshot()
        snap["planes"][0]["idle_seconds"] = 999
        self.assertEqual(accel_probe.probe(snap), [])

    def test_signal_d_treats_explicit_null_idle_seconds_as_not_idle(self) -> None:
        for plane_idx in (1, 2):
            with self.subTest(plane_idx=plane_idx):
                snap = _healthy_snapshot()
                snap["tasks"]["ready_tasks"] = 3
                snap["planes"][plane_idx]["idle_seconds"] = None
                self.assertEqual(accel_probe.probe(snap), [])

    def test_signal_d_malformed_or_missing_gives_unknown(self) -> None:
        for bad_ready in (-1, True, "2", None):
            with self.subTest(ready_tasks=bad_ready):
                snap = _healthy_snapshot()
                snap["tasks"]["ready_tasks"] = bad_ready
                findings = accel_probe.probe(snap)
                self.assertEqual(len(findings), 1)
                self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_IDLE_OFF_HOST_PLANE)
                self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        # Healthy off-host plane missing idle_seconds
        snap = _healthy_snapshot()
        del snap["planes"][2]["idle_seconds"]
        findings = accel_probe.probe(snap)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_IDLE_OFF_HOST_PLANE)
        self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        # Malformed idle_seconds
        for bad_idle in (-1, float("nan"), float("inf"), False, "90"):
            with self.subTest(idle_seconds=bad_idle):
                snap = _healthy_snapshot()
                snap["planes"][2]["idle_seconds"] = bad_idle
                findings = accel_probe.probe(snap)
                signals = {f["signal"]: f["severity"] for f in findings}
                self.assertEqual(
                    signals[accel_probe.SIGNAL_IDLE_OFF_HOST_PLANE],
                    accel_probe.SEVERITY_UNKNOWN,
                )

    # --- Cross-cutting malformed & multi-signal behavior ---

    def test_all_four_signals_fire_together_in_deterministic_order(self) -> None:
        snap = {
            "suite": {"full_suite": True, "workers": 1, "cpu_count": 6},
            "merge_queue": [
                {"id": 11, "approved": True, "conflict_free": True, "waiting_to_merge": True},
                {"id": 12, "approved": True, "conflict_free": True, "waiting_to_merge": True},
            ],
            "tasks": {
                "ready_roots": 5,
                "ready_tasks": 5,
                "active_cloud_cap": 2,
                "safe_cloud_cap": 4,
            },
            "planes": [
                {
                    "name": "cloud-a",
                    "plane": "cloud",
                    "healthy": True,
                    "zero_host_cpu": True,
                    "quota_remaining_pct": 75,
                    "idle_seconds": 120,
                }
            ],
        }
        findings = accel_probe.probe(snap)
        self.assertEqual(
            [f["signal"] for f in findings],
            [
                accel_probe.SIGNAL_SINGLE_PROCESS_SUITE,
                accel_probe.SIGNAL_MERGE_QUEUE_BATCHABLE,
                accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED,
                accel_probe.SIGNAL_IDLE_OFF_HOST_PLANE,
            ],
        )
        for finding in findings:
            self._assert_finding_shape(finding)
            self.assertEqual(finding["severity"], accel_probe.SEVERITY_WARN)

    def test_partial_malformed_input_preserves_other_signals_and_never_guesses(self) -> None:
        snap = _healthy_snapshot()
        snap["suite"] = {"full_suite": True, "workers": 1, "cpu_count": 4}
        snap["merge_queue"] = "corrupted"
        findings = accel_probe.probe(snap)
        self.assertEqual(
            [(f["signal"], f["severity"]) for f in findings],
            [
                (accel_probe.SIGNAL_SINGLE_PROCESS_SUITE, accel_probe.SEVERITY_WARN),
                (accel_probe.SIGNAL_MERGE_QUEUE_BATCHABLE, accel_probe.SEVERITY_UNKNOWN),
            ],
        )

    def test_malformed_top_level_or_empty_snapshot_returns_unknown(self) -> None:
        for bad_top in (None, [], "snapshot", 42):
            with self.subTest(snapshot=bad_top):
                findings = accel_probe.probe(bad_top)
                self.assertEqual(len(findings), 1)
                self._assert_finding_shape(findings[0])
                self.assertEqual(findings[0]["signal"], accel_probe.SIGNAL_SNAPSHOT)
                self.assertEqual(findings[0]["severity"], accel_probe.SEVERITY_UNKNOWN)

        empty_findings = accel_probe.probe({})
        self.assertEqual(len(empty_findings), 4)
        self.assertTrue(all(f["severity"] == accel_probe.SEVERITY_UNKNOWN for f in empty_findings))

    def test_malformed_planes_structure_yields_unknown_for_plane_signals(self) -> None:
        bad_planes = (
            "not-a-list",
            [{"name": "", "plane": "cloud", "healthy": True}],
            [{"name": "p1", "plane": "invalid", "healthy": True}],
            [{"name": "p1", "plane": "cloud", "healthy": "yes"}],
            [{"name": "local-a", "plane": "local", "healthy": True, "zero_host_cpu": True}],
            [
                {"name": "dup", "plane": "remote", "healthy": True, "idle_seconds": 10},
                {"name": "dup", "plane": "vm", "healthy": True, "idle_seconds": 10},
            ],
        )
        for planes in bad_planes:
            with self.subTest(planes=planes):
                snap = _healthy_snapshot()
                snap["planes"] = planes
                findings = accel_probe.probe(snap)
                self.assertEqual(
                    [(f["signal"], f["severity"]) for f in findings],
                    [
                        (accel_probe.SIGNAL_CLOUD_CAP_UNDERUTILIZED, accel_probe.SEVERITY_UNKNOWN),
                        (accel_probe.SIGNAL_IDLE_OFF_HOST_PLANE, accel_probe.SEVERITY_UNKNOWN),
                    ],
                )


if __name__ == "__main__":
    unittest.main()
