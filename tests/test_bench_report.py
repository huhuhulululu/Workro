"""Synthetic ledger coverage for the read-only bench-report command."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workro.bench_report import render_bench_report
from workro.cli import main as cli_main
from workro.ledger import Ledger


def _event(kind, node, timestamp, **extra):
    row = {
        "type": kind,
        "node": node,
        "timestamp": timestamp,
        "attempt": extra.pop("attempt", 1),
        "fence": extra.pop("fence", 1),
    }
    row.update(extra)
    return row


def _snapshot(root):
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in filenames:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                found[os.path.relpath(full, root)] = ("link", os.readlink(full))
            else:
                with open(full, "rb") as handle:
                    found[os.path.relpath(full, root)] = ("file", handle.read())
    return found


class BenchReportTests(unittest.TestCase):
    def setUp(self):
        # macOS temp dirs live under the /var symlink. Config reads reject that
        # component, so an explicit config dir would be skipped and paid_spend
        # would fall back to the ledger total.
        self._tmp = tempfile.TemporaryDirectory(dir=str(Path(tempfile.gettempdir()).resolve()))
        self.state = self._tmp.name
        home = os.path.join(self.state, "home")
        config = os.path.join(self.state, "config")
        os.makedirs(home)
        os.makedirs(config)
        self._env = patch.dict(os.environ, {"HOME": home, "WORKRO_CONFIG_DIR": config})
        self._env.start()
        self.addCleanup(self._env.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def _invoke(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli_main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_missing_state_dir_is_empty_and_creates_nothing(self):
        missing = os.path.join(self.state, "absent")
        self.assertEqual(render_bench_report(missing), "runs: 0\nskipped_lines: 0\n")
        self.assertEqual(json.loads(render_bench_report(missing, as_json=True)), {"runs": [], "skipped_lines": 0})
        self.assertFalse(os.path.exists(missing))

    def test_cli_refuses_state_dir_inside_git_work_tree(self):
        repo = str(Path(__file__).resolve().parents[1])
        code, stdout, stderr = self._invoke(["bench-report", "--state-dir", repo, "--json"])
        self.assertEqual(code, 2)
        self.assertIn("git work tree", stderr + stdout)

    def test_full_chain_timestamps(self):
        os.makedirs(os.path.join(self.state, "runs", "chain"))
        events = [_event("handover", "chain-impl", 1), _event("submit", "chain-impl", 2),
                  _event("submit", "chain-rev", 3), _event("pr_opened", "chain-impl", 4),
                  _event("product_check", "chain-impl", 5, status="passed", sample_ref="check:ci"),
                  _event("merge", "chain-impl", 6, status="merged"),
                  _event("product_check", "chain-impl", 7, status="deployed")]
        Ledger(self.state).append_many(events)
        code, out, err = self._invoke(["--state-dir", self.state, "bench-report", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["runs"][0]["timestamps"],
                         dict(intake=1, write=2, review=3, pr=4, ci=5, merge=6, deployed=7))
        self.assertIn("timestamps: intake=1 write=2 review=3 pr=4 ci=5 merge=6 deployed=7", render_bench_report(self.state))

    def test_synthetic_ledger_reports_each_run(self):
        for run_id in ("alpha", "batch", "batch-1", "beta", "custom", "gamma", "quiet"):
            os.makedirs(os.path.join(self.state, "runs", run_id))
        handover = os.path.join(self.state, "runs", "custom", "widget-impl-handover.json")
        with open(handover, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        Ledger(self.state).append_many([
            _event("route", "alpha-impl", 1000, node_type="implement", placement="local", lane="lane-w", reason="routed"),
            _event("submit", "alpha-impl", 1001, node_type="implement", placement="local_orca_worker", status="submitted"),
            _event("route", "alpha-b-impl", 1002, node_type="implement", placement="local", lane="lane-w", reason="routed"),
            _event("submit", "alpha-b-impl", 1003, node_type="implement", placement="local_orca_worker", status="submitted"),
            _event("receipt", "alpha-b-impl", 1004, node_type="implement", status="completed", exit_code=0),
            _event("receipt", "alpha-impl", 1010, node_type="implement", status="completed", exit_code=0),
            _event("reject", "alpha-impl", 1020, reason="review_rework"),
            _event("submit", "alpha-impl", 1030, attempt=2, fence=2, node_type="implement", placement="local_orca_worker", status="submitted"),
            _event("route", "alpha-rev", 1040, node_type="review", placement="local", lane="lane-r", reason="routed"),
            _event("submit", "alpha-rev", 1041, node_type="review", placement="local_audit", status="submitted"),
            _event("receipt", "alpha-rev", 1050, node_type="review", status="backpressure", state="retryable_failed", exit_code=20, reason="waiting_on_human", ask_lines=["continue?"]),
            _event("receipt", "alpha-rev", 1060, node_type="review", status="completed", exit_code=0),
            _event("receipt", "alpha-impl", 1100, attempt=2, fence=2, node_type="implement", status="completed", exit_code=0),
            _event("pr_opened", "alpha-impl", 1105, node_type="implement", status="opened", pr_number=7),
            _event("submit", "beta-impl", 2000, node_type="implement", placement="cursor_cloud", lane="paid-lane", status="submitted"),
            _event("receipt", "beta-impl", 2060, node_type="implement", status="completed", exit_code=0, usage={"cost_usd": 1.5}),
            _event("submit", "beta-rev", 2070, node_type="review", placement="cursor_cloud", lane="paid-lane", status="submitted"),
            _event("receipt", "beta-rev", 2080, node_type="review", status="backpressure", exit_code=20, reason="needs_human", ask_lines=["continue?"]),
            _event("receipt", "beta-rev", 2100, node_type="review", status="completed", exit_code=0, usage={"cost_usd": 0.5}),
            _event("submit", "batch-impl", 10, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "batch-impl", 11, node_type="implement", status="completed", exit_code=0),
            _event("submit", "batch-1-impl", 50, node_type="implement", placement="cursor_cloud", lane="paid-lane", status="submitted"),
            _event("receipt", "batch-1-impl", 54, node_type="implement", status="completed", exit_code=0),
            _event("submit", "widget-impl", "2026-12-09T10:00:00Z", node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "widget-impl", "2026-12-09T10:00:02Z", node_type="implement", status="completed", exit_code=0),
            _event("submit", "gamma-impl", 3000, node_type="implement", placement="local_orca_worker", status="submitted"),
            _event("receipt", "gamma-impl", 3010, node_type="implement", status="completed", exit_code=0),
            _event("submit", "gamma-rev", 3012, node_type="review", placement="local_audit", status="submitted"),
            _event("receipt", "gamma-rev", 3020, node_type="review", status="completed", exit_code=0),
            _event("submit", "stray-impl", 9, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "stray-impl", 12, node_type="implement", status="completed", exit_code=0),
        ])
        before = _snapshot(self.state)
        text = render_bench_report(self.state)
        payload = json.loads(render_bench_report(self.state, as_json=True))
        code, stdout, stderr = self._invoke(["bench-report", "--state-dir", self.state, "--json"])
        text_code, text_out, text_err = self._invoke(["--state-dir", self.state, "bench-report"])
        self.assertEqual(_snapshot(self.state), before)
        self.assertEqual((code, stderr, json.loads(stdout)), (0, "", payload))
        self.assertEqual((text_code, text_err, text_out), (0, "", text))
        self.assertTrue(text.endswith("\n\nskipped_lines: 0\n"))
        body = text[: text.rindex("\n\nskipped_lines:")]
        blocks = {block.splitlines()[0].split(": ", 1)[1]: block for block in body.strip().split("\n\n")}
        self.assertEqual(blocks, {
            "alpha": "\n".join([
                "run_id: alpha",
                "wall_clock_s: 104",
                "timestamps: write=1001 review=1041 pr=1105",
                "writers: lane=lane-w placement=local count=2",
                "writers: lane=unknown placement=unknown count=1",
                "reviewers: lane=lane-r placement=local count=1",
                "local_writers: 2",
                "local_reviewers: 1",
                "off_machine_writers: 0",
                "off_machine_reviewers: 0",
                "peak_off_machine_concurrency: 0",
                "peak_local_concurrency: 2",
                "rework_rounds: 1",
                "human_interrupts: 1",
                "prs_opened: 1",
                "paid_spend: unknown",
            ]),
            "batch": "\n".join([
                "run_id: batch",
                "wall_clock_s: 1",
                "timestamps: write=10",
                "writers: lane=lane-w placement=local count=1",
                "reviewers: none",
                "local_writers: 1",
                "local_reviewers: 0",
                "off_machine_writers: 0",
                "off_machine_reviewers: 0",
                "peak_off_machine_concurrency: 0",
                "peak_local_concurrency: 1",
                "rework_rounds: 0",
                "human_interrupts: 0",
                "prs_opened: 0",
                "paid_spend: unknown",
            ]),
            "batch-1": "\n".join([
                "run_id: batch-1",
                "wall_clock_s: 4",
                "timestamps: write=50",
                "writers: lane=paid-lane placement=cursor_cloud count=1",
                "reviewers: none",
                "local_writers: 0",
                "local_reviewers: 0",
                "off_machine_writers: 1",
                "off_machine_reviewers: 0",
                "peak_off_machine_concurrency: 1",
                "peak_local_concurrency: 0",
                "rework_rounds: 0",
                "human_interrupts: 0",
                "prs_opened: 0",
                "paid_spend: unknown",
            ]),
            "beta": "\n".join([
                "run_id: beta",
                "wall_clock_s: 100",
                "timestamps: write=2000 review=2070",
                "writers: lane=paid-lane placement=cursor_cloud count=1",
                "reviewers: lane=paid-lane placement=cursor_cloud count=1",
                "local_writers: 0",
                "local_reviewers: 0",
                "off_machine_writers: 1",
                "off_machine_reviewers: 1",
                "peak_off_machine_concurrency: 1",
                "peak_local_concurrency: 0",
                "rework_rounds: 0",
                "human_interrupts: 1",
                "prs_opened: 0",
                "paid_spend: 2",
            ]),
            "custom": "\n".join([
                "run_id: custom",
                "wall_clock_s: 2",
                "timestamps: write=2026-12-09T10:00:00Z",
                "writers: lane=lane-w placement=local count=1",
                "reviewers: none",
                "local_writers: 1",
                "local_reviewers: 0",
                "off_machine_writers: 0",
                "off_machine_reviewers: 0",
                "peak_off_machine_concurrency: 0",
                "peak_local_concurrency: 1",
                "rework_rounds: 0",
                "human_interrupts: 0",
                "prs_opened: 0",
                "paid_spend: unknown",
            ]),
            "gamma": "\n".join([
                "run_id: gamma",
                "wall_clock_s: 20",
                "timestamps: write=3000 review=3012",
                "writers: lane=unknown placement=unknown count=1",
                "reviewers: lane=unknown placement=unknown count=1",
                "local_writers: 0",
                "local_reviewers: 0",
                "off_machine_writers: 0",
                "off_machine_reviewers: 0",
                "peak_off_machine_concurrency: 0",
                "peak_local_concurrency: 0",
                "rework_rounds: 0",
                "human_interrupts: 0",
                "prs_opened: 0",
                "paid_spend: unknown",
            ]),
            "quiet": "\n".join([
                "run_id: quiet",
                "wall_clock_s: none",
                "writers: none",
                "reviewers: none",
                "local_writers: 0",
                "local_reviewers: 0",
                "off_machine_writers: 0",
                "off_machine_reviewers: 0",
                "peak_off_machine_concurrency: 0",
                "peak_local_concurrency: 0",
                "rework_rounds: 0",
                "human_interrupts: 0",
                "prs_opened: 0",
                "paid_spend: unknown",
            ]),
        })
        by_id = {row["run_id"]: row for row in payload["runs"]}
        self.assertEqual(list(by_id), ["alpha", "batch", "batch-1", "beta", "custom", "gamma", "quiet"])
        self.assertEqual(by_id["alpha"]["wall_clock_s"], 104)
        self.assertEqual(by_id["alpha"]["paid_spend"], "unknown")
        self.assertEqual(by_id["beta"]["paid_spend"], 2)
        self.assertIsNone(by_id["quiet"]["wall_clock_s"])
        self.assertEqual(payload["skipped_lines"], 0)
        self.assertEqual(sum(row["local_writers"] for row in payload["runs"]), 4)
        self.assertEqual(sum(row["local_reviewers"] for row in payload["runs"]), 1)
        self.assertNotIn("stray", text)

    def _mkdir(self, run_id):
        os.makedirs(os.path.join(self.state, "runs", run_id))

    def test_skips_truncated_nondict_and_invalid_utf8_lines(self):
        self._mkdir("keep")
        Ledger(self.state).append(
            _event("submit", "keep-impl", 1, node_type="implement", placement="local", lane="lane-w", status="submitted")
        )
        with open(os.path.join(self.state, "ledger.jsonl"), "ab") as handle:
            handle.write(b"\n{truncated\n[]\n\xff\n")
        before = _snapshot(self.state)
        text = render_bench_report(self.state)
        payload = json.loads(render_bench_report(self.state, as_json=True))
        self.assertEqual(_snapshot(self.state), before)
        self.assertEqual(payload["skipped_lines"], 3)
        self.assertIn("skipped_lines: 3\n", text)
        self.assertEqual(payload["runs"][0]["writers"], [{"lane": "lane-w", "placement": "local", "count": 1}])

    def test_unsubmitted_local_route_is_not_counted(self):
        self._mkdir("solo")
        Ledger(self.state).append(
            _event("route", "solo-impl", 1, node_type="implement", placement="local", lane="lane-w", reason="routed")
        )
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual(row["writers"], [])
        self.assertEqual(row["local_writers"], 0)
        self.assertEqual(row["reviewers"], [])

    def test_missing_placement_is_unknown_not_local(self):
        self._mkdir("bare")
        Ledger(self.state).append_many([
            _event("route", "bare-impl", 1, attempt=9, fence=9, node_type="implement", placement="local", lane="lane-w", reason="routed"),
            _event("submit", "bare-impl", 2, node_type="implement", status="submitted"),
        ])
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual(row["writers"], [{"lane": "unknown", "placement": "unknown", "count": 1}])
        self.assertEqual(row["local_writers"], 0)

    def test_local_attempt_stays_counted_after_remote_rework(self):
        self._mkdir("move")
        Ledger(self.state).append_many([
            _event("submit", "move-impl", 1, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("reject", "move-impl", 2, reason="review_rework"),
            _event("route", "move-impl", 3, attempt=2, fence=2, node_type="implement", placement="cursor_cloud", lane="paid-lane", reason="routed"),
            _event("submit", "move-impl", 4, attempt=2, fence=2, node_type="implement", status="submitted"),
        ])
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual(row["writers"], [
            {"lane": "lane-w", "placement": "local", "count": 1},
            {"lane": "paid-lane", "placement": "cursor_cloud", "count": 1},
        ])
        self.assertEqual(row["local_writers"], 1)
        self.assertEqual(row["rework_rounds"], 1)

    def test_needs_human_receipt_shapes_and_ignores_non_receipts(self):
        self._mkdir("human")
        Ledger(self.state).append_many([
            _event("receipt", "human-impl", 1, node_type="implement", status="needs_human", reason="needs_human", exit_code=20),
            _event("receipt", "human-impl", 2, node_type="implement", status="backpressure", state="retryable_failed", exit_code=20, reason="needs_human"),
            _event("receipt", "human-impl", 3, node_type="implement", status="backpressure", state="retryable_failed", exit_code=20, reason="needs_human:detail"),
            _event("receipt", "human-impl", 4, node_type="implement", status="failed", exit_code=20, reason="crash"),
            _event("receipt", "human-impl", 5, node_type="implement", status="backpressure", exit_code=20, reason="needs_human"),
            _event("submit", "human-impl", 6, node_type="implement", placement="local", lane="lane-w", status="needs_human", reason="needs_human"),
        ])
        with open(os.path.join(self.state, "ledger.jsonl"), "ab") as handle:
            handle.write(
                b'{"type":"submit","node":"human-impl","timestamp":7,"attempt":1,"fence":1,"status":"needs_human","reason":"waiting_on_human","ask_lines":["continue?"]}\n'
            )
        payload = json.loads(render_bench_report(self.state, as_json=True))
        self.assertEqual(payload["runs"][0]["human_interrupts"], 3)
        self.assertEqual(payload["skipped_lines"], 0)

    def test_submit_lane_id_does_not_override_route_local_review(self):
        self._mkdir("agy")
        Ledger(self.state).append_many([
            _event("route", "agy-rev", 1, attempt=1, fence=4, node_type="review", placement="local", lane="agy-local", reason="routed"),
            _event("claim", "agy-rev", 2, attempt=1, fence=4, node_type="review", placement="agy-local", status="claimed"),
            _event("submit", "agy-rev", 3, attempt=1, fence=4, node_type="review", placement="agy-local", status="submitted"),
            _event("receipt", "agy-rev", 4, attempt=1, fence=4, node_type="review", placement="agy-local", status="completed", exit_code=0),
        ])
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual(row["reviewers"], [{"lane": "agy-local", "placement": "local", "count": 1}])
        self.assertEqual(row["local_reviewers"], 1)
        self.assertEqual(row["local_writers"], 0)

    def _paid_run(self):
        self._mkdir("paid")
        Ledger(self.state).append_many([
            _event(
                "submit", "paid-impl", "2026-12-09T10:00:00Z", node_type="implement",
                placement="cursor_cloud", lane="paid-lane", status="submitted",
            ),
            _event(
                "receipt", "paid-impl", "2026-12-09T10:05:00Z", node_type="implement",
                status="completed", exit_code=0, usage={"cost_usd": 9},
            ),
        ])

    def _usage_snapshot(self, rows, *, status="ok", providers=("sub-provider",)):
        return {
            "read_at": "2026-12-09T12:00:00Z",
            "window": "7d",
            "sources": {"usage": {"status": status}},
            "subscription_providers": list(providers),
            "usage": rows,
        }

    def test_paid_spend_uses_gateway_usage_rows(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "sub-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"},
            {"p": "api-provider", "c": 1.5, "ok": True, "t": "2026-12-09T10:02:00Z"},
            {"p": "api-provider", "c": 0.25, "ok": False, "t": "2026-12-09T10:03:00Z"},
            {"p": "api-provider", "c": 8, "ok": True, "t": "2026-12-09T11:00:00Z"},
        ])
        text = render_bench_report(self.state, snapshot=snapshot)
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], 1.75)
        self.assertIn("paid_spend: 1.75\n", text)
        self.assertNotIn("paid_spend: 9", text)
        self.assertNotIn("paid_spend: unknown", text)

    def test_paid_spend_zero_when_usage_is_subscription_only(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "sub-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"},
        ])
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], 0)
        self.assertIn("paid_spend: 0\n", render_bench_report(self.state, snapshot=snapshot))

    def test_zero_claim_timestamp_does_not_expand_paid_window(self):
        self._mkdir("tc")
        Ledger(self.state).append_many([
            _event("claim", "tc-impl", 0.0, node_type="implement", status="claimed", lease_until=1),
            _event("claim", "tc-impl", 0, attempt=2, node_type="implement", status="claimed"),
            _event(
                "submit", "tc-impl", "2026-12-09T10:00:00Z", node_type="implement",
                placement="cursor_cloud", lane="paid-lane", status="submitted",
            ),
            _event(
                "receipt", "tc-impl", "2026-12-09T10:05:00Z", node_type="implement",
                status="completed", exit_code=0, usage={"cost_usd": 9},
            ),
        ])
        snapshot = self._usage_snapshot(
            [{"p": "codex", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"}],
            providers=("codex",),
        )
        snapshot["window"] = "24h"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], 0.0)
        self.assertEqual(row["wall_clock_s"], 300)

    def test_nonpositive_timestamps_alone_leave_paid_window_unknown(self):
        self._mkdir("epoch")
        Ledger(self.state).append_many([
            _event("claim", "epoch-impl", 0.0, node_type="implement", status="claimed"),
            _event("claim", "epoch-impl", 0, attempt=2, node_type="implement", status="claimed"),
        ])
        snapshot = self._usage_snapshot(
            [{"p": "codex", "c": 1.0, "ok": True, "t": "2026-12-09T10:01:00Z"}],
            providers=("codex",),
        )
        snapshot["window"] = "30000d"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")
        self.assertEqual(row["wall_clock_s"], None)

    def _unknown_cost_row(self, provider, minute):
        from datetime import datetime, timezone

        from workro.gateway_snapshot import _usage_record

        stamp = datetime(2026, 12, 9, 10, minute, tzinfo=timezone.utc)
        row = _usage_record(
            {"request_id": "r", "time": "2026-12-09T10:%02d:00Z" % minute, "provider": provider,
             "model": "m", "cost_usd": None, "status": "500", "error": "true"},
            stamp,
        )
        self.assertIs(getattr(row, "cost_known", True), False)
        self.assertEqual((row["p"], row["c"], row["ok"]), (provider, 0.0, False))
        return row

    def test_subscription_unknown_cost_stays_out_of_paid_spend(self):
        self._paid_run()
        sub_unknown = self._unknown_cost_row("codex", 1)
        known_sub = {"p": "codex", "c": 4.0, "ok": True, "t": "2026-12-09T10:02:00Z"}
        only_sub = self._usage_snapshot([sub_unknown, known_sub], providers=("codex",))
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=only_sub))["runs"][0]
        self.assertEqual(row["paid_spend"], 0.0)
        self.assertIn('"paid_spend":0.0', render_bench_report(self.state, as_json=True, snapshot=only_sub))
        with_paid = self._usage_snapshot(
            [sub_unknown, known_sub, {"p": "api", "c": 0.5, "ok": True, "t": "2026-12-09T10:03:00Z"}],
            providers=("codex",),
        )
        paid = json.loads(render_bench_report(self.state, as_json=True, snapshot=with_paid))["runs"][0]
        self.assertEqual(paid["paid_spend"], 0.5)
        mixed = self._usage_snapshot(
            [sub_unknown, known_sub, self._unknown_cost_row("api", 3)],
            providers=("codex",),
        )
        unknown = json.loads(render_bench_report(self.state, as_json=True, snapshot=mixed))["runs"][0]
        self.assertEqual(unknown["paid_spend"], "unknown")
        empty_list = self._usage_snapshot([sub_unknown], providers=())
        every_row_paid = json.loads(render_bench_report(self.state, as_json=True, snapshot=empty_list))["runs"][0]
        self.assertEqual(every_row_paid["paid_spend"], "unknown")

    def test_cli_config_dir_passes_through_to_gateway_usage(self):
        self._paid_run()
        cfg = Path(self.state) / "gateway-config"
        cfg.mkdir()
        (cfg / "config.json").write_text(json.dumps({
            "gateway_argv": ["/opt/workro-example/bin/gw"],
            "gateway_subscription_providers": ["codex"],
        }), encoding="utf-8")
        snap = {
            "read_at": "2026-12-09T12:00:00Z",
            "window": "7d",
            "sources": {"usage": {"status": "ok"}},
            "usage": [
                self._unknown_cost_row("codex", 1),
                {"p": "codex", "c": 4.0, "ok": True, "t": "2026-12-09T10:02:00Z"},
            ],
        }
        with patch("workro.bench_report.fetch_snapshot", return_value=snap) as fetch:
            code, stdout, stderr = self._invoke([
                "bench-report", "--state-dir", self.state, "--config-dir", str(cfg), "--json",
            ])
            self.assertEqual(fetch.call_count, 1)
            plain_code, plain_out, plain_err = self._invoke([
                "bench-report", "--state-dir", self.state, "--json",
            ])
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], 0.0)
        self.assertEqual(plain_code, 0, plain_err)
        self.assertEqual(json.loads(plain_out)["runs"][0]["paid_spend"], 9)

    def test_paid_spend_unknown_when_usage_reading_invalid_or_absent_rows(self):
        self._paid_run()
        invalid = self._usage_snapshot(None, status="unknown")
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=invalid))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")
        malformed = self._usage_snapshot([{"p": "", "c": 1.0, "ok": True}])
        bad = json.loads(render_bench_report(self.state, as_json=True, snapshot=malformed))["runs"][0]
        self.assertEqual(bad["paid_spend"], "unknown")
        self.assertIn("paid_spend: unknown\n", render_bench_report(self.state, snapshot=invalid))

    def test_paid_spend_unknown_when_usage_row_unparseable(self):
        from datetime import datetime, timezone

        from workro.gateway_snapshot import _usage_record

        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "api-provider", "c": 1.5, "ok": True, "t": "2026-12-09T10:02:00Z"},
            {"p": "api-provider", "c": 4.0, "ok": True, "t": "not-a-timestamp"},
        ])
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")
        missing = self._usage_snapshot([
            {"p": "api-provider", "ok": True, "t": "2026-12-09T10:01:00Z"},
        ])
        missing_row = json.loads(render_bench_report(self.state, as_json=True, snapshot=missing))["runs"][0]
        self.assertEqual(missing_row["paid_spend"], "unknown")
        stamp = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
        for raw in (None, "", "abc"):
            recorded = _usage_record(
                {"request_id": "r", "time": "2026-12-09T10:00:00Z", "provider": "api", "model": "m",
                 "cost_usd": raw, "status": "200", "error": "false"},
                stamp,
            )
            self.assertEqual(recorded["c"], 0.0)
            self.assertIs(getattr(recorded, "cost_known", True), False)
            parsed = self._usage_snapshot([recorded])
            parsed_row = json.loads(render_bench_report(self.state, as_json=True, snapshot=parsed))["runs"][0]
            self.assertEqual(parsed_row["paid_spend"], "unknown")

    def test_paid_spend_unknown_when_snapshot_window_misses_run(self):
        self._mkdir("old")
        Ledger(self.state).append_many([
            _event(
                "submit", "old-impl", "2026-12-01T10:00:00Z", node_type="implement",
                placement="cursor_cloud", lane="paid-lane", status="submitted",
            ),
            _event(
                "receipt", "old-impl", "2026-12-01T10:05:00Z", node_type="implement",
                status="completed", exit_code=0, usage={"cost_usd": 9},
            ),
        ])
        snapshot = self._usage_snapshot(
            [{"p": "api-provider", "c": 3.0, "ok": True, "t": "2026-12-09T11:00:00Z"}],
            providers=(),
        )
        snapshot["window"] = "1d"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_snapshot_file_in_window_row_makes_paid_spend_unknown(self):
        self._paid_run()
        path = os.path.join(self.state, "usage-snapshot.json")
        payload = self._usage_snapshot([
            {"p": "api-provider", "c": 0.0, "ok": True, "t": "2026-12-09T10:02:00Z"},
        ])
        Path(path).write_text(json.dumps(payload), encoding="utf-8")
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot_path=path))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_paid_spend_unknown_when_provider_class_missing(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "sub-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"},
        ])
        del snapshot["subscription_providers"]
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")
        explicit_empty = self._usage_snapshot([
            {"p": "api-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"},
        ], providers=())
        paid = json.loads(render_bench_report(self.state, as_json=True, snapshot=explicit_empty))["runs"][0]
        self.assertEqual(paid["paid_spend"], 4)

    def test_blank_config_dir_does_not_fall_back_to_home(self):
        self._mkdir("solo")
        Ledger(self.state).append_many([
            _event("submit", "solo-impl", 1, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "solo-impl", 2, node_type="implement", status="completed", exit_code=0),
        ])
        home = Path(os.environ["HOME"])
        script = home / "gw-marker"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        home_cfg = home / ".config" / "workro"
        home_cfg.mkdir(parents=True)
        (home_cfg / "config.json").write_text(json.dumps({"gateway_argv": [str(script)]}), encoding="utf-8")
        os.environ["WORKRO_CONFIG_DIR"] = "  "
        with patch("workro.bench_report.fetch_snapshot") as fetch, patch(
            "workro.gateway_snapshot.subprocess.Popen",
        ) as popen:
            text = render_bench_report(self.state, config_dir="")
            code, stdout, stderr = self._invoke(["bench-report", "--state-dir", self.state, "--json"])
        self.assertEqual(fetch.call_count, 0)
        self.assertEqual(popen.call_count, 0)
        self.assertIn("paid_spend: unknown", text)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], "unknown")

    def test_no_gateway_command_when_snapshot_source_unconfigured(self):
        self._mkdir("solo")
        Ledger(self.state).append_many([
            _event("submit", "solo-impl", 1, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "solo-impl", 2, node_type="implement", status="completed", exit_code=0),
        ])
        home = Path(os.environ["HOME"])
        script = home / "gw-marker"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        planted = json.dumps({"gateway_argv": [str(script)]})
        home_cfg = home / ".config" / "workro"
        home_cfg.mkdir(parents=True)
        (home_cfg / "config.json").write_text(planted, encoding="utf-8")

        with patch("workro.bench_report.fetch_snapshot") as fetch, patch(
            "workro.gateway_snapshot.subprocess.Popen",
        ) as popen:
            text = render_bench_report(self.state)
            code, stdout, stderr = self._invoke(["bench-report", "--state-dir", self.state, "--json"])
        self.assertIn("paid_spend: unknown", text)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], "unknown")
        self.assertEqual(fetch.call_count, 0)
        self.assertEqual(popen.call_count, 0)

        (Path(os.environ["WORKRO_CONFIG_DIR"]) / "config.json").write_text(planted, encoding="utf-8")
        with patch("workro.bench_report.fetch_snapshot") as fetch, patch(
            "workro.gateway_snapshot.subprocess.Popen",
        ) as popen:
            again = render_bench_report(self.state)
        self.assertIn("paid_spend: unknown", again)
        self.assertEqual(fetch.call_count, 0)
        self.assertEqual(popen.call_count, 0)

    def test_live_csv_bad_timestamp_makes_paid_spend_unknown(self):
        from datetime import datetime, timezone

        from workro.gateway_snapshot import fetch_snapshot

        self._paid_run()
        csv_text = "\n".join([
            "request_id,time,provider,model,requested_model,status,error,cost_usd,swapped,handed_on",
            "req-bad,not-a-time,api-provider,m1,api-provider/m1,200,false,1.5,false,false",
            "",
        ])

        def runner(argv, timeout_s, max_output_bytes, env):
            if argv[-4:] == ["usage", "--csv", "--last", "7d"]:
                return 0, csv_text, None
            return 1, "", "unused"

        snap = fetch_snapshot(
            ["/opt/workro-example/bin/gw"],
            runner=runner,
            now=datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc),
            window="7d",
        )
        snap["subscription_providers"] = ["sub-provider"]
        self.assertNotEqual(snap["sources"]["usage"]["status"], "ok")
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snap))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_missing_gateway_subscription_providers_is_unknown(self):
        self._paid_run()
        cfg = Path(os.environ["WORKRO_CONFIG_DIR"])
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.json").write_text(
            json.dumps({"gateway_argv": ["/opt/workro-example/bin/gw"]}),
            encoding="utf-8",
        )
        snap = {
            "read_at": "2026-12-09T12:00:00Z",
            "window": "7d",
            "sources": {"usage": {"status": "ok"}},
            "usage": [{"p": "api-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"}],
        }
        with patch("workro.bench_report.fetch_snapshot", return_value=snap):
            missing = json.loads(render_bench_report(
                self.state, as_json=True, config_dir=str(cfg),
            ))["runs"][0]
        self.assertEqual(missing["paid_spend"], "unknown")
        self.assertNotIn("subscription_providers", snap)
        (cfg / "config.json").write_text(
            json.dumps({
                "gateway_argv": ["/opt/workro-example/bin/gw"],
                "gateway_subscription_providers": [],
            }),
            encoding="utf-8",
        )
        with patch("workro.bench_report.fetch_snapshot", return_value=dict(snap)):
            explicit = json.loads(render_bench_report(
                self.state, as_json=True, config_dir=str(cfg),
            ))["runs"][0]
        self.assertEqual(explicit["paid_spend"], 4)

    def test_zero_cost_plus_unpriced_usage_is_unknown_without_gateway(self):
        self._mkdir("mix")
        Ledger(self.state).append_many([
            _event("submit", "mix-sub", 1, node_type="implement", placement="local", lane="lane-w", status="submitted"),
            _event("receipt", "mix-sub", 2, node_type="implement", status="completed", exit_code=0, usage={"cost_usd": 0}),
            _event("submit", "mix-meter", 3, node_type="implement", placement="cursor_cloud", lane="paid-lane", status="submitted"),
            _event("receipt", "mix-meter", 4, node_type="implement", status="completed", exit_code=0, usage={"source": "meter"}),
        ])
        row = json.loads(render_bench_report(self.state, as_json=True))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_huge_usage_window_is_unknown(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "api-provider", "c": 1.5, "ok": True, "t": "2026-12-09T10:02:00Z"},
        ])
        snapshot["window"] = "1000000000d"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_datetime_underflow_usage_window_is_unknown(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "api-provider", "c": 1.5, "ok": True, "t": "2026-12-09T10:02:00Z"},
        ])
        snapshot["window"] = "99999999d"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_excessive_digit_usage_window_is_unknown(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "api-provider", "c": 1.5, "ok": True, "t": "2026-12-09T10:02:00Z"},
        ])
        snapshot["window"] = ("9" * 5000) + "s"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], "unknown")

    def test_valid_covering_window_computes_exact_paid_spend(self):
        self._paid_run()
        snapshot = self._usage_snapshot([
            {"p": "sub-provider", "c": 4.0, "ok": True, "t": "2026-12-09T10:01:00Z"},
            {"p": "api-provider", "c": 1.25, "ok": True, "t": "2026-12-09T10:02:00Z"},
            {"p": "api-provider", "c": 0.75, "ok": True, "t": "2026-12-09T10:04:00Z"},
            {"p": "api-provider", "c": 5.0, "ok": True, "t": "2026-12-09T11:30:00Z"},
        ])
        snapshot["window"] = "2h"
        row = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(row["paid_spend"], 2.0)
        snapshot["window"] = "1h"
        uncovered = json.loads(render_bench_report(self.state, as_json=True, snapshot=snapshot))["runs"][0]
        self.assertEqual(uncovered["paid_spend"], "unknown")

    def test_rejected_or_malformed_gateway_config_is_unknown_without_ledger_fallback(self):
        self._paid_run()
        root = Path(os.path.realpath(self.state))
        cases = [
            ("bad_json", "{not valid json"),
            ("non_object", "[]"),
            ("bad_cmd_shell", json.dumps({"gateway_argv": ["/bin/sh"]})),
            ("bad_cmd_relative", json.dumps({"gateway_cmd": "relative/gw"})),
            ("bad_window", json.dumps({
                "gateway_argv": ["/opt/workro-example/bin/gw"],
                "gateway_usage_window": "bogus",
            })),
            ("bad_providers", json.dumps({
                "gateway_argv": ["/opt/workro-example/bin/gw"],
                "gateway_subscription_providers": "codex",
            })),
        ]
        for name, content in cases:
            cfg = root / f"cfg-{name}"
            cfg.mkdir()
            (cfg / "config.json").write_text(content, encoding="utf-8")
            with self.subTest(case=name):
                with patch("workro.bench_report.fetch_snapshot") as fetch:
                    text = render_bench_report(self.state, config_dir=str(cfg))
                    row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(cfg)))["runs"][0]
                    code, stdout, stderr = self._invoke([
                        "bench-report", "--state-dir", self.state, "--config-dir", str(cfg), "--json",
                    ])
                self.assertEqual(fetch.call_count, 0)
                self.assertEqual(row["paid_spend"], "unknown")
                self.assertIn("paid_spend: unknown\n", text)
                self.assertNotIn("paid_spend: 9", text)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], "unknown")

        # Non-regular config.json (directory) is rejected and must not fall back.
        dir_cfg = root / "cfg-dir-entry"
        dir_cfg.mkdir()
        (dir_cfg / "config.json").mkdir()
        with self.subTest(case="config_json_is_dir"):
            with patch("workro.bench_report.fetch_snapshot") as fetch:
                row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(dir_cfg)))["runs"][0]
            self.assertEqual(fetch.call_count, 0)
            self.assertEqual(row["paid_spend"], "unknown")

        # Symlinked config.json (valid and dangling) is rejected and must not fall back.
        target = root / "real-config.json"
        target.write_text(json.dumps({"gateway_argv": ["/opt/workro-example/bin/gw"]}), encoding="utf-8")
        sym_file_cfg = root / "cfg-sym-file"
        sym_file_cfg.mkdir()
        (sym_file_cfg / "config.json").symlink_to(target)
        with self.subTest(case="symlinked_config_json"):
            with patch("workro.bench_report.fetch_snapshot") as fetch:
                row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(sym_file_cfg)))["runs"][0]
            self.assertEqual(fetch.call_count, 0)
            self.assertEqual(row["paid_spend"], "unknown")

        dangling_cfg = root / "cfg-dangling-sym"
        dangling_cfg.mkdir()
        (dangling_cfg / "config.json").symlink_to(root / "does-not-exist.json")
        with self.subTest(case="dangling_symlink_config_json"):
            with patch("workro.bench_report.fetch_snapshot") as fetch:
                row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(dangling_cfg)))["runs"][0]
            self.assertEqual(fetch.call_count, 0)
            self.assertEqual(row["paid_spend"], "unknown")

        # Unreadable config.json (permission denied) is rejected and must not fall back.
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            unreadable_cfg = root / "cfg-unreadable"
            unreadable_cfg.mkdir()
            unreadable_file = unreadable_cfg / "config.json"
            unreadable_file.write_text(
                json.dumps({"gateway_argv": ["/opt/workro-example/bin/gw"]}), encoding="utf-8",
            )
            unreadable_file.chmod(0o000)
            try:
                with self.subTest(case="unreadable_config_json"):
                    with patch("workro.bench_report.fetch_snapshot") as fetch:
                        row = json.loads(
                            render_bench_report(self.state, as_json=True, config_dir=str(unreadable_cfg)),
                        )["runs"][0]
                    self.assertEqual(fetch.call_count, 0)
                    self.assertEqual(row["paid_spend"], "unknown")
            finally:
                unreadable_file.chmod(0o644)

        # Existing config.json behind a symlinked config_dir is rejected and must not fall back.
        real_dir = root / "cfg-real-dir"
        real_dir.mkdir()
        (real_dir / "config.json").write_text(
            json.dumps({"gateway_argv": ["/opt/workro-example/bin/gw"]}), encoding="utf-8",
        )
        sym_dir = root / "cfg-sym-dir"
        sym_dir.symlink_to(real_dir)
        with self.subTest(case="symlinked_config_dir"):
            with patch("workro.bench_report.fetch_snapshot") as fetch:
                row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(sym_dir)))["runs"][0]
            self.assertEqual(fetch.call_count, 0)
            self.assertEqual(row["paid_spend"], "unknown")

        # Unexpected exception while loading gateway config must also report unknown.
        with self.subTest(case="config_load_exception"):
            with patch(
                "workro.bench_report.load_gateway_snapshot_config",
                side_effect=RuntimeError("boom"),
            ), patch("workro.bench_report.fetch_snapshot") as fetch:
                row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(real_dir)))["runs"][0]
            self.assertEqual(fetch.call_count, 0)
            self.assertEqual(row["paid_spend"], "unknown")

    def test_fetch_snapshot_error_or_invalid_payload_is_unknown_without_ledger_fallback(self):
        self._paid_run()
        root = Path(os.path.realpath(self.state))
        cfg = root / "cfg-valid-gw"
        cfg.mkdir()
        (cfg / "config.json").write_text(json.dumps({
            "gateway_argv": ["/opt/workro-example/bin/gw"],
            "gateway_subscription_providers": ["codex"],
        }), encoding="utf-8")

        with self.subTest(case="fetch_raises"):
            with patch(
                "workro.bench_report.fetch_snapshot", side_effect=RuntimeError("gateway down"),
            ) as fetch:
                text = render_bench_report(self.state, config_dir=str(cfg))
                row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(cfg)))["runs"][0]
                code, stdout, stderr = self._invoke([
                    "bench-report", "--state-dir", self.state, "--config-dir", str(cfg), "--json",
                ])
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(row["paid_spend"], "unknown")
            self.assertIn("paid_spend: unknown\n", text)
            self.assertNotIn("paid_spend: 9", text)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], "unknown")

        invalid_payloads = [
            ("none", None),
            ("list", []),
            ("str", "bad-payload"),
            ("int", 123),
            ("empty_dict", {}),
            ("usage_unknown", {
                "read_at": "2026-12-09T12:00:00Z",
                "window": "7d",
                "sources": {"usage": {"status": "unknown", "error": "exec_failed"}},
                "usage": None,
            }),
        ]
        for label, payload in invalid_payloads:
            with self.subTest(payload=label):
                with patch("workro.bench_report.fetch_snapshot", return_value=payload):
                    row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(cfg)))["runs"][0]
                self.assertEqual(row["paid_spend"], "unknown")

    def test_explicit_config_dir_without_gateway_config_falls_back_to_ledger_totals(self):
        self._paid_run()
        root = Path(os.path.realpath(self.state))

        empty_cfg = root / "cfg-empty"
        empty_cfg.mkdir()
        missing_cfg = root / "cfg-nonexistent"
        no_gw_cfg = root / "cfg-other-settings"
        no_gw_cfg.mkdir()
        (no_gw_cfg / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy.json"}), encoding="utf-8",
        )
        empty_obj_cfg = root / "cfg-empty-obj"
        empty_obj_cfg.mkdir()
        (empty_obj_cfg / "config.json").write_text("{}", encoding="utf-8")

        for label, cfg_dir in (
            ("empty_dir", empty_cfg),
            ("missing_dir", missing_cfg),
            ("non_gateway_config_json", no_gw_cfg),
            ("empty_config_json", empty_obj_cfg),
        ):
            with self.subTest(case=label):
                with patch("workro.bench_report.fetch_snapshot") as fetch:
                    row = json.loads(render_bench_report(self.state, as_json=True, config_dir=str(cfg_dir)))["runs"][0]
                    code, stdout, stderr = self._invoke([
                        "bench-report", "--state-dir", self.state, "--config-dir", str(cfg_dir), "--json",
                    ])
                self.assertEqual(fetch.call_count, 0)
                self.assertEqual(row["paid_spend"], 9)
                self.assertEqual(code, 0, stderr)
                self.assertEqual(json.loads(stdout)["runs"][0]["paid_spend"], 9)


if __name__ == "__main__":
    unittest.main()
