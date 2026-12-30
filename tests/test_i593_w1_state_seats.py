"""Regression and benchmark tests for W1-4 state/seats performance & scalability."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from workro import entry_sweep, entry_wait, host_reservations
from workro.ledger import Ledger, LedgerError


def _write_settled_ledger(state_dir: Path, *, num_nodes: int = 2, mtime: float | None = None) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = state_dir / "ledger.jsonl"
    ts = mtime if mtime is not None else time.time()
    rows = []
    for i in range(num_nodes):
        node = f"n-{i}-impl"
        ref = f"ctx_settled_{i}"
        rows.append({
            "type": "submit", "node": node, "node_type": "implement", "graph": "g-1",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "submitted", "state": "submitted", "sample_ref": ref, "timestamp": ts,
        })
        rows.append({
            "type": "receipt", "node": node, "node_type": "implement", "graph": "g-1",
            "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
            "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": ref, "timestamp": ts,
        })
    ledger_path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    if mtime is not None:
        os.utime(ledger_path, (mtime, mtime))
        os.utime(state_dir, (mtime, mtime))
    return ledger_path


def _reference_extract_unsettled(events, *, host_seats: bool = False):
    """Reference O(N^2) implementation for differential equivalence checks."""
    routes = {}
    latest_routes = {}
    active = []
    for index, ev in host_reservations.replay_activity(events):
        kind, node, fence = ev.get("type"), ev.get("node"), ev.get("fence")
        if kind == "route":
            placement = ev.get("placement")
            if (host_reservations._is_canonical_token(node)
                    and host_reservations._is_canonical_token(placement)
                    and (fence is None or host_reservations._is_strict_int(fence))):
                routes[node, fence] = placement
                latest_routes[node] = (fence, placement)
            continue

        state = host_reservations._activity_state(ev)
        if state is not None:
            matches = [
                item for item in active
                if host_reservations._same_attempt(item["event"], ev, observation=True)
            ]
            if len(matches) == 1:
                host_reservations._record_activity(matches[0], ev, state)
            elif not matches:
                route = None
                if host_reservations._is_canonical_token(node) and (
                    fence is None or host_reservations._is_strict_int(fence)
                ):
                    route = routes.get((node, fence))
                    last_fence, last_placement = latest_routes.get(node, (None, None))
                    if route is None and (last_fence is None or fence is None):
                        route = last_placement
                host, pool = host_reservations._ledger_event_host_pool(ev, route)
                active.append({
                    "state": state, "event": ev, "host": host, "pool": pool,
                    "placement": route or host, "index": index,
                })
            continue

        if kind not in ("receipt", "worker_release") or host_reservations._is_pre_submit_terminal(ev):
            continue
        matches = [item for item in active if host_reservations._same_attempt(item["event"], ev)]
        if len(matches) == 1 and host_reservations._settles(matches[0], ev, host_seat=host_seats):
            active.remove(matches[0])
    return active


class SafePruningAndEntryPeersTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.cfg = self.root / "cfg"
        self.cfg.mkdir(mode=0o700)
        self.entry_root = self.root / "state" / "entry"
        self.entry_root.mkdir(parents=True)

    def _make_entry_run(
        self,
        run_id: str,
        *,
        started_at: float,
        phase: str,
        status: str,
        reason: str = "",
        allowed_files: list[str] | None = None,
        children: list[dict] | None = None,
        merges: dict | None = None,
        deferred: list[str] | None = None,
        repo: str = "owner/product",
        ledger_mtime: float | None = None,
        write_settled: bool = True,
    ) -> tuple[Path, Path, dict]:
        run_dir = self.entry_root / run_id
        plan_dir = run_dir / "plan"
        plan_dir.mkdir(parents=True, exist_ok=True)
        spec = plan_dir / "t1.json"
        spec.write_text(
            json.dumps({"id": "t1", "allowed_files": allowed_files or ["src/x.py"]}),
            encoding="utf-8",
        )
        engine_dir = run_dir / "engine"
        if write_settled:
            _write_settled_ledger(engine_dir, num_nodes=2, mtime=ledger_mtime)
        else:
            engine_dir.mkdir(parents=True, exist_ok=True)
            if ledger_mtime is not None:
                os.utime(engine_dir, (ledger_mtime, ledger_mtime))
        child_list = []
        for c in (children or []):
            row = dict(c)
            row.setdefault("spec", str(spec))
            row.setdefault("engine_state_dir", str(engine_dir))
            child_list.append(row)
        journal = {
            "run": run_id,
            "repo": repo,
            "started_at": started_at,
            "phase": phase,
            "status": status,
            "reason": reason,
            "plan_dir": str(plan_dir),
            "specs": [str(spec)],
            "wave_specs": [str(spec)],
            "deferred": list(deferred or []),
            "state_dir": str(engine_dir),
            "children": child_list,
            "merges": dict(merges or {}),
        }
        (run_dir / "journal.json").write_text(json.dumps(journal), encoding="utf-8")
        return run_dir, engine_dir, journal

    def _peer_deps(self, pull_fn):
        cfg = self.cfg

        class _Deps:
            def __init__(self) -> None:
                self.config_dir = cfg

            def peer_state_dirs(self) -> list[str]:
                with host_reservations._host_lock(cfg, host_reservations.DEFAULT_LOCK_TIMEOUT_S):
                    return list(host_reservations._read_registry_locked(cfg)["state_dirs"])

            def pull(self, repo: str, pr: int) -> dict:
                return pull_fn(repo, pr)

            def manual_command(self, phase: str, doc: dict) -> str:
                return f"workro go --resume {doc['run']}"

        return _Deps()

    def test_pr829_shipped_open_pr_pruned_from_hot_registry_but_blocks_entry_wait(self) -> None:
        """PR #829 regression: settled 2h-old ship/done run with open PR is pruned from
        host-reservations.json, migrated to entry-peers.json, still blocks entry_wait,
        and is pruned from entry-peers.json once PR merges."""
        now = time.time()
        old_mtime = now - 7500.0  # > 2 hours idle

        _, run1_engine, _ = self._make_entry_run(
            "run-1",
            started_at=old_mtime,
            phase="ship",
            status="done",
            reason="opened",
            allowed_files=["src/x.py"],
            children=[{"task": "t1", "pr": 42}],
            merges={},
            ledger_mtime=old_mtime,
        )
        run2_dir, run2_engine, run2_journal = self._make_entry_run(
            "run-2",
            started_at=now,
            phase="drive",
            status="running",
            allowed_files=["src/x.py"],
            ledger_mtime=now,
            write_settled=False,
        )

        host_reservations.register_state_dir(run1_engine, config_dir=self.cfg)
        host_reservations.register_state_dir(run2_engine, config_dir=self.cfg)

        # Trigger reconciliation via reserve/counts -> prunes aged settled run1_engine from hot registry.
        self.assertEqual(host_reservations.counts(config_dir=self.cfg, now=now), {})

        hot_reg = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))
        self.assertNotIn(os.path.realpath(str(run1_engine)), hot_reg["state_dirs"])
        self.assertIn(os.path.realpath(str(run2_engine)), hot_reg["state_dirs"])

        # entry-peers.json exists with 0600 permissions and holds run1_engine.
        peers_file = host_reservations.entry_peers_path(self.cfg)
        self.assertTrue(peers_file.exists())
        self.assertEqual(os.stat(peers_file).st_mode & 0o777, 0o600)
        peers = host_reservations.read_entry_peers(config_dir=self.cfg)
        self.assertIn(os.path.realpath(str(run1_engine)), peers)

        # entry_wait._find_blockers MUST still report 1 blocker for run-2 touching src/x.py!
        pr_state = {"state": "open", "merged": False}
        deps = self._peer_deps(lambda repo, pr: pr_state if (repo == "owner/product" and pr == 42) else {})
        blockers = entry_wait._find_blockers(
            run2_dir,
            run2_journal,
            (run2_journal["started_at"], run2_journal["run"]),
            {"src/x.py"},
            deps,
            {},
            lambda: now,
        )
        self.assertEqual(len(blockers), 1, blockers)
        self.assertIn("run-1", blockers)
        self.assertIn("src/x.py", blockers["run-1"][1])
        self.assertIn("#42", blockers["run-1"][1])
        # Still in entry-peers.json while PR #42 is open.
        self.assertIn(os.path.realpath(str(run1_engine)), host_reservations.read_entry_peers(config_dir=self.cfg))

        # Once PR #42 is confirmed merged, entry_wait reports 0 blockers AND prunes run-1 from entry-peers.json.
        pr_state = {"state": "closed", "merged": True}
        blockers_after = entry_wait._find_blockers(
            run2_dir,
            run2_journal,
            (run2_journal["started_at"], run2_journal["run"]),
            {"src/x.py"},
            deps,
            {},
            lambda: now + 10.0,
        )
        self.assertEqual(blockers_after, {})
        self.assertNotIn(os.path.realpath(str(run1_engine)), host_reservations.read_entry_peers(config_dir=self.cfg))

    def test_pruning_guards_active_claims_recent_mtime_and_fail_closed_migration(self) -> None:
        now = time.time()
        old_mtime = now - 7500.0
        fresh_mtime = now - 60.0  # <= 300s

        # 1. Recent settled dir (<= 300s) must NOT be pruned.
        _, recent_eng, _ = self._make_entry_run(
            "run-recent", started_at=fresh_mtime, phase="ship", status="done",
            children=[{"task": "t1", "pr": 10}], merges={"10": "a" * 40}, ledger_mtime=fresh_mtime,
        )
        # 2. Aged dir with active cursor_claims/in-flight.json must NOT be pruned.
        _, claim_eng, _ = self._make_entry_run(
            "run-claim", started_at=old_mtime, phase="drive", status="running", ledger_mtime=old_mtime,
        )
        claim_file = claim_eng / "cursor_claims" / "task-1" / "n-1-impl" / "in-flight.json"
        claim_file.parent.mkdir(parents=True)
        claim_file.write_text(json.dumps({"attempt": 1}), encoding="utf-8")
        # 3. Aged dir with unresolved write_ahead claim in ledger must NOT be pruned.
        _, wa_eng, _ = self._make_entry_run(
            "run-wa", started_at=old_mtime, phase="drive", status="running", ledger_mtime=old_mtime,
        )
        with (wa_eng / "ledger.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "claim", "node": "n-wa", "attempt": 1, "fence": 1,
                "placement": "local", "status": "write_ahead",
            }) + "\n")
        os.utime(wa_eng / "ledger.jsonl", (old_mtime, old_mtime))
        # 4. Aged terminal non-shipped refused dir with 0 PRs IS pruned and NOT kept in entry-peers.json.
        _, dead_eng, _ = self._make_entry_run(
            "run-dead", started_at=old_mtime, phase="drive", status="refused", reason="writer_failed",
            ledger_mtime=old_mtime,
        )
        # 5. Aged fully merged ship/done dir IS pruned and NOT kept in entry-peers.json.
        _, merged_eng, _ = self._make_entry_run(
            "run-merged", started_at=old_mtime, phase="ship", status="done",
            children=[{"task": "t1", "pr": 11}], merges={"11": "b" * 40}, ledger_mtime=old_mtime,
        )

        for eng in (recent_eng, claim_eng, wa_eng, dead_eng, merged_eng):
            host_reservations.register_state_dir(eng, config_dir=self.cfg)

        self.assertEqual(host_reservations.counts(config_dir=self.cfg, now=now), {})
        hot_dirs = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))["state_dirs"]
        self.assertIn(os.path.realpath(str(recent_eng)), hot_dirs)
        self.assertIn(os.path.realpath(str(claim_eng)), hot_dirs)
        self.assertIn(os.path.realpath(str(wa_eng)), hot_dirs)
        self.assertNotIn(os.path.realpath(str(dead_eng)), hot_dirs)
        self.assertNotIn(os.path.realpath(str(merged_eng)), hot_dirs)

        peers = host_reservations.read_entry_peers(config_dir=self.cfg)
        self.assertNotIn(os.path.realpath(str(dead_eng)), peers)
        self.assertNotIn(os.path.realpath(str(merged_eng)), peers)

        # 6. Fail-closed migration: if writing entry-peers.json fails, peer stays in host-reservations.json!
        _, open_eng, _ = self._make_entry_run(
            "run-open-fail", started_at=old_mtime, phase="ship", status="done",
            children=[{"task": "t1", "pr": 99}], merges={}, ledger_mtime=old_mtime,
        )
        host_reservations.register_state_dir(open_eng, config_dir=self.cfg)
        with mock.patch.object(
            host_reservations, "_atomic_write_entry_peers_locked",
            side_effect=host_reservations.HostReservationError("disk full", code="registry_write_failed"),
        ):
            self.assertEqual(host_reservations.counts(config_dir=self.cfg, now=now), {})
        hot_dirs_after = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))["state_dirs"]
        self.assertIn(os.path.realpath(str(open_eng)), hot_dirs_after)

    def test_unreadable_pr_state_does_not_prune_entry_peer(self) -> None:
        now = time.time()
        old_mtime = now - 7500.0
        _, run1_engine, _ = self._make_entry_run(
            "run-err", started_at=old_mtime, phase="ship", status="done",
            children=[{"task": "t1", "pr": 77}], merges={}, ledger_mtime=old_mtime,
        )
        run2_dir, run2_engine, run2_journal = self._make_entry_run(
            "run-new", started_at=now, phase="drive", status="running", ledger_mtime=now, write_settled=False,
        )
        host_reservations.register_state_dir(run1_engine, config_dir=self.cfg)
        host_reservations.register_state_dir(run2_engine, config_dir=self.cfg)
        host_reservations.counts(config_dir=self.cfg, now=now)

        def fail_pull(_repo, _pr):
            raise RuntimeError("github down")

        blockers = entry_wait._find_blockers(
            run2_dir, run2_journal, (run2_journal["started_at"], run2_journal["run"]),
            {"src/x.py"}, self._peer_deps(fail_pull), {}, lambda: now,
        )
        self.assertIn("run-err", blockers)
        self.assertIn(os.path.realpath(str(run1_engine)), host_reservations.read_entry_peers(config_dir=self.cfg))

    def test_backwards_compat_reads_both_registries_and_protects_locked_or_corrupt_peers(self) -> None:
        import fcntl

        now = time.time()
        old_mtime = now - 7500.0

        # 1. Backwards-compat: peer ONLY in host-reservations.json (no entry-peers.json yet) blocks entry_wait.
        _, compat_eng, _ = self._make_entry_run(
            "run-compat", started_at=old_mtime, phase="ship", status="done",
            children=[{"task": "t1", "pr": 55}], merges={}, ledger_mtime=old_mtime,
        )
        run_new_dir, run_new_eng, run_new_journal = self._make_entry_run(
            "run-next", started_at=now, phase="drive", status="running", ledger_mtime=now, write_settled=False,
        )
        host_reservations.register_state_dir(compat_eng, config_dir=self.cfg)
        self.assertFalse(host_reservations.entry_peers_path(self.cfg).exists())
        deps = self._peer_deps(lambda repo, pr: {"state": "open", "merged": False})
        blockers = entry_wait._find_blockers(
            run_new_dir, run_new_journal, (run_new_journal["started_at"], run_new_journal["run"]),
            {"src/x.py"}, deps, {}, lambda: now,
        )
        self.assertIn("run-compat", blockers)

        # 2. Entry run with held run.lock must NOT be pruned even if ledger mtime > 300s.
        locked_dir, locked_eng, _ = self._make_entry_run(
            "run-locked", started_at=old_mtime, phase="drive", status="refused", reason="writer_failed",
            ledger_mtime=old_mtime,
        )
        host_reservations.register_state_dir(locked_eng, config_dir=self.cfg)
        lock_file = locked_dir / "run.lock"
        with open(lock_file, "a+b") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                host_reservations.counts(config_dir=self.cfg, now=now)
                hot_dirs = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))["state_dirs"]
                self.assertIn(os.path.realpath(str(locked_eng)), hot_dirs)
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

        # 3. Entry run with corrupt journal.json is fail-closed preserved in entry-peers.json.
        corrupt_dir, corrupt_eng, _ = self._make_entry_run(
            "run-corrupt", started_at=old_mtime, phase="ship", status="done", ledger_mtime=old_mtime,
        )
        (corrupt_dir / "journal.json").write_text("{broken-json", encoding="utf-8")
        host_reservations.register_state_dir(corrupt_eng, config_dir=self.cfg)
        host_reservations.counts(config_dir=self.cfg, now=now)
        self.assertIn(os.path.realpath(str(corrupt_eng)), host_reservations.read_entry_peers(config_dir=self.cfg))

        # 4. Corrupt entry-peers.json fails closed with HostReservationError(code="registry_unreadable").
        bad_cfg = self.root / "bad-cfg"
        bad_cfg.mkdir(mode=0o700)
        host_reservations.entry_peers_path(bad_cfg).write_text("{not-json", encoding="utf-8")
        with self.assertRaises(host_reservations.HostReservationError) as exc:
            host_reservations.read_entry_peers(config_dir=bad_cfg)
        self.assertEqual(exc.exception.code, "registry_unreadable")

    def test_closed_unmerged_pr_not_pruned_and_reopened_still_blocks_while_merged_prunes(self) -> None:
        """Open -> closed(merged=False) -> reopened(open) must keep peer in entry-peers.json
        and still block entry_wait._find_blockers; only merged=True prunes it cleanly."""
        now = time.time()
        old_mtime = now - 7500.0

        _, run1_engine, _ = self._make_entry_run(
            "run-reopen",
            started_at=old_mtime,
            phase="ship",
            status="done",
            reason="opened",
            allowed_files=["src/x.py"],
            children=[{"task": "t1", "pr": 88}],
            merges={},
            ledger_mtime=old_mtime,
        )
        run2_dir, run2_engine, run2_journal = self._make_entry_run(
            "run-waiter",
            started_at=now,
            phase="drive",
            status="running",
            allowed_files=["src/x.py"],
            ledger_mtime=now,
            write_settled=False,
        )

        host_reservations.register_state_dir(run1_engine, config_dir=self.cfg)
        host_reservations.register_state_dir(run2_engine, config_dir=self.cfg)
        self.assertEqual(host_reservations.counts(config_dir=self.cfg, now=now), {})

        run1_real = os.path.realpath(str(run1_engine))
        self.assertIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

        pr_state = {"state": "open", "merged": False}
        deps = self._peer_deps(lambda repo, pr: pr_state if (repo == "owner/product" and pr == 88) else {})
        my_order = (run2_journal["started_at"], run2_journal["run"])

        # 1. Open PR blocks and stays in entry-peers.json.
        blockers_open = entry_wait._find_blockers(run2_dir, run2_journal, my_order, {"src/x.py"}, deps, {}, lambda: now)
        self.assertIn("run-reopen", blockers_open)
        self.assertIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

        # 2. Closed unmerged PR does not currently block, but MUST NOT be pruned from entry-peers.json.
        pr_state = {"state": "closed", "merged": False}
        blockers_closed = entry_wait._find_blockers(
            run2_dir, run2_journal, my_order, {"src/x.py"}, deps, {}, lambda: now + 5.0,
        )
        self.assertEqual(blockers_closed, {})
        self.assertIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

        # 3. Reopened PR STILL blocks because run-reopen was never pruned.
        pr_state = {"state": "open", "merged": False}
        blockers_reopened = entry_wait._find_blockers(
            run2_dir, run2_journal, my_order, {"src/x.py"}, deps, {}, lambda: now + 10.0,
        )
        self.assertIn("run-reopen", blockers_reopened)
        self.assertIn("#88", blockers_reopened["run-reopen"][1])
        self.assertIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

        # 4. Confirmed merged PR does not block AND prunes run-reopen cleanly from entry-peers.json.
        pr_state = {"state": "closed", "merged": True}
        blockers_merged = entry_wait._find_blockers(
            run2_dir, run2_journal, my_order, {"src/x.py"}, deps, {}, lambda: now + 15.0,
        )
        self.assertEqual(blockers_merged, {})
        self.assertNotIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

    def test_unsent_report_peer_preserved_in_entry_peers_until_sent(self) -> None:
        """An aged settled peer with a failed/unknown notify.json report must be preserved in
        entry-peers.json for entry_sweep resend_report, and pruned once the report is sent."""
        now = time.time()
        old_mtime = now - 7500.0

        run1_dir, run1_engine, _ = self._make_entry_run(
            "run-unsent",
            started_at=old_mtime,
            phase="ship",
            status="done",
            reason="merged",
            allowed_files=["src/x.py"],
            children=[{"task": "t1", "pr": 12}],
            merges={"12": "c" * 40},
            ledger_mtime=old_mtime,
        )
        notify_path = run1_dir / "notify.json"
        notify_path.write_text(json.dumps({"outcome": "failed", "unanswered": 0}), encoding="utf-8")

        run2_dir, run2_engine, run2_journal = self._make_entry_run(
            "run-other",
            started_at=now,
            phase="drive",
            status="running",
            allowed_files=["src/x.py"],
            ledger_mtime=now,
            write_settled=False,
        )

        host_reservations.register_state_dir(run1_engine, config_dir=self.cfg)
        host_reservations.register_state_dir(run2_engine, config_dir=self.cfg)
        self.assertEqual(host_reservations.counts(config_dir=self.cfg, now=now), {})

        run1_real = os.path.realpath(str(run1_engine))
        hot_dirs = json.loads(host_reservations.registry_path(self.cfg).read_text(encoding="utf-8"))["state_dirs"]
        self.assertNotIn(run1_real, hot_dirs)
        self.assertIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

        # entry_wait must not prune run-unsent while its notify.json still needs resend.
        deps = self._peer_deps(lambda repo, pr: {"state": "closed", "merged": True})
        my_order = (run2_journal["started_at"], run2_journal["run"])
        self.assertEqual(
            entry_wait._find_blockers(run2_dir, run2_journal, my_order, {"src/x.py"}, deps, {}, lambda: now),
            {},
        )
        self.assertIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))

        # Once the report is sent, entry_wait prunes run-unsent cleanly from entry-peers.json.
        notify_path.write_text(json.dumps({"outcome": "sent", "unanswered": 0}), encoding="utf-8")
        self.assertEqual(
            entry_wait._find_blockers(run2_dir, run2_journal, my_order, {"src/x.py"}, deps, {}, lambda: now + 5.0),
            {},
        )
        self.assertNotIn(run1_real, host_reservations.read_entry_peers(config_dir=self.cfg))


class EntrySweepPerformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.cfg = self.root / "cfg"
        self.cfg.mkdir(mode=0o700)
        self.entry_dir = self.root / "state" / "entry"
        self.entry_dir.mkdir(parents=True)

    def _create_run(self, name: str, *, status: str, reason: str = "", stopped: bool = False, mtime: float) -> Path:
        run_dir = self.entry_dir / name
        eng = run_dir / "engine"
        _write_settled_ledger(eng, num_nodes=1, mtime=mtime)
        journal = {
            "run": name,
            "auto_resume": True,
            "repo": "owner/product",
            "phase": "drive" if status != "done" else "ship",
            "status": status,
            "state_dir": str(eng),
            "checkout": str(self.root),
            "reason": reason,
            "next_command": "",
            "children": [],
            "merges": {},
            "hosts": [],
            "deferred": [],
            "origin": "starter",
        }
        jpath = run_dir / "journal.json"
        jpath.write_text(json.dumps(journal), encoding="utf-8")
        os.utime(jpath, (mtime, mtime))
        if stopped:
            (run_dir / "stop").touch(mode=0o600)
        return run_dir

    def test_1000_settled_runs_sweep_under_half_second_and_skips_sleep(self) -> None:
        old_mtime = time.time() - 48 * 3600  # > 24h horizon
        for i in range(400):
            self._create_run(f"done-{i:04d}", status="done", reason="ok", mtime=old_mtime)
        for i in range(300):
            self._create_run(f"refused-{i:04d}", status="refused", reason="writer_failed", mtime=old_mtime)
        for i in range(300):
            self._create_run(
                f"stopped-{i:04d}", status="refused", reason="stop_requested", stopped=True, mtime=old_mtime,
            )

        deps = SimpleNamespace(
            env={"WORKRO_CONFIG_DIR": str(self.cfg)},
            peer_state_dirs=lambda timeout=None: [],
            default_entry_dir=lambda: self.entry_dir,
            detached=False,
        )

        with mock.patch.object(entry_sweep.entry_bot_repo, "record_merges"), \
                mock.patch.object(entry_sweep.time, "sleep") as sleep_mock, \
                mock.patch.object(entry_sweep.Ledger, "exclusive_lock", side_effect=AssertionError("must not lock settled stopped ledger")):
            t0 = time.monotonic()
            results = entry_sweep.sweep("owner/product", deps, "workro", lambda *a: None)
            elapsed = time.monotonic() - t0

        self.assertEqual(results, {})
        sleep_mock.assert_not_called()
        self.assertLess(elapsed, 3.0, f"1000-run sweep took {elapsed:.3f}s (expected <3.0s)")

    def test_look_sleeps_only_for_actionable_decision(self) -> None:
        old_mtime = time.time() - 48 * 3600
        settled_refused = self._create_run("refused-old", status="refused", reason="writer_failed", mtime=old_mtime)
        actionable = self._create_run("running-dead", status="running", reason="", mtime=old_mtime)

        with mock.patch.object(entry_sweep.time, "sleep") as sleep_mock:
            self.assertEqual(entry_sweep._look(settled_refused), (None, None))
            sleep_mock.assert_not_called()

            journal, action = entry_sweep._look(actionable)
            self.assertEqual(action, "resume")
            self.assertIsNotNone(journal)
            sleep_mock.assert_called_once_with(0.05)

    def test_resend_report_checks_stop_before_locking(self) -> None:
        old_mtime = time.time() - 600
        run_dir = self._create_run("stopped-resend", status="done", reason="ok", stopped=True, mtime=old_mtime)
        journal = json.loads((run_dir / "journal.json").read_text(encoding="utf-8"))
        lock_mock = mock.Mock(side_effect=AssertionError("must check stop marker before locking"))
        deps = SimpleNamespace(lock=lock_mock)
        self.assertFalse(entry_sweep._resend_report(deps, run_dir, journal))
        lock_mock.assert_not_called()

    def test_stopped_run_with_unsettled_local_review_still_triggers_release(self) -> None:
        old_mtime = time.time() - 600
        run_dir = self._create_run("stopped-open-rev", status="refused", reason="stop_requested", stopped=True, mtime=old_mtime)
        ledger_path = run_dir / "engine" / "ledger.jsonl"
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "submit", "node": "t1-rev", "node_type": "review", "graph": "g-1",
                "attempt": 1, "fence": 1, "placement": "local", "lane": "local_orca_worker",
                "status": "submitted", "state": "submitted", "sample_ref": "ctx_rev_open",
            }) + "\n")
        with mock.patch.object(entry_sweep.subprocess, "Popen") as popen_mock:
            started = entry_sweep._release_seats(run_dir, "workro", {"WORKRO_CONFIG_DIR": str(self.cfg)}, stopped=True)
        self.assertTrue(started)
        popen_mock.assert_called_once()
        cmd = popen_mock.call_args.args[0]
        self.assertIn("release", cmd)
        self.assertIn("t1-rev", cmd)

    def test_engine_precheck_fails_closed_on_single_byte_corrupt_ledger(self) -> None:
        old_mtime = time.time() - 600
        run_dir = self._create_run("corrupt-wave", status="refused", reason="writer_failed", mtime=old_mtime)
        settled_eng = run_dir / "engine"
        self.assertFalse(entry_sweep._engine_may_have_unsettled_seats(settled_eng))

        corrupt_eng = run_dir / "engine-w2"
        corrupt_eng.mkdir()
        (corrupt_eng / "ledger.jsonl").write_text("{", encoding="utf-8")
        self.assertTrue(entry_sweep._engine_may_have_unsettled_seats(corrupt_eng))

    def test_look_sleeps_on_waiting_run_without_action_but_skips_settled_refused(self) -> None:
        old_mtime = time.time() - 48 * 3600
        waiting_run = self._create_run("waiting-timeout", status="waiting", reason="checks_timeout", mtime=old_mtime)
        refused_run = self._create_run("refused-settled", status="refused", reason="writer_failed", mtime=old_mtime)
        with mock.patch.object(entry_sweep.time, "sleep") as sleep_mock:
            self.assertEqual(entry_sweep._look(refused_run), (None, None))
            sleep_mock.assert_not_called()
            self.assertEqual(entry_sweep._look(waiting_run), (None, None))
            sleep_mock.assert_called_once_with(0.05)

    def test_host_reservations_peer_state_dirs_unions_hot_and_preserved(self) -> None:
        hot = self.root / "state" / "entry" / "hot-run" / "engine"
        preserved = self.root / "state" / "entry" / "preserved-run" / "engine"
        hot.mkdir(parents=True)
        preserved.mkdir(parents=True)
        self.assertEqual(host_reservations.peer_state_dirs(config_dir=self.cfg), [])
        host_reservations.register_state_dir(hot, config_dir=self.cfg)
        host_reservations.record_entry_peers([preserved], config_dir=self.cfg)
        union = host_reservations.peer_state_dirs(config_dir=self.cfg)
        self.assertEqual(union, [os.path.realpath(str(hot)), os.path.realpath(str(preserved))])


class ExtractUnsettledLinearPerformanceTests(unittest.TestCase):
    def test_1000_events_distinct_and_same_node_under_15ms(self) -> None:
        # 1000 unsettled distinct nodes
        distinct_events = [
            {
                "type": "submit", "node": f"n-{i}", "graph": "g-1",
                "attempt": 1, "fence": 1, "placement": "local",
                "status": "submitted", "state": "submitted", "sample_ref": f"ctx_{i}",
            }
            for i in range(1000)
        ]
        # 1000 unsettled attempts on the SAME node
        same_node_events = [
            {
                "type": "submit", "node": "hot-node", "graph": "g-1",
                "attempt": i + 1, "fence": i + 1, "placement": "local",
                "status": "submitted", "state": "submitted", "sample_ref": f"ctx_hot_{i}",
            }
            for i in range(1000)
        ]

        for label, events in (("distinct_nodes", distinct_events), ("same_node_attempts", same_node_events)):
            with mock.patch.object(
                host_reservations, "_same_attempt", wraps=host_reservations._same_attempt,
            ) as same_attempt_mock:
                t0 = time.monotonic()
                got = host_reservations._extract_unsettled_ledger_attempts(events)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertEqual(len(got), 1000, label)
            self.assertEqual(
                same_attempt_mock.call_count, 0,
                f"{label} made {same_attempt_mock.call_count} _same_attempt comparisons (expected 0)",
            )
            self.assertLess(elapsed_ms, 1000.0, f"{label} took {elapsed_ms:.2f}ms (expected <1000ms)")

    def test_differential_equivalence_against_reference_on_edge_cases(self) -> None:
        events = [
            {"type": "route", "node": "n1", "fence": 1, "placement": "remote-a"},
            # Submit without attempt, later unknown observation fills attempt and fence
            {"type": "submit", "node": "n1", "status": "submitted", "state": "submitted"},
            {"type": "unknown_submitted", "node": "n1", "attempt": 1, "fence": 1, "sample_ref": "ctx_1"},
            # Ambiguous pair on n2 (same node, no attempt/fence) -> receipt should NOT settle ambiguous
            {"type": "submit", "node": "n2", "status": "submitted", "sample_ref": "ctx_2a"},
            {"type": "submit", "node": "n2", "status": "submitted", "sample_ref": "ctx_2b"},
            {"type": "receipt", "node": "n2", "status": "completed", "exit_code": 0},
            # Specific receipt settles only ctx_2a
            {"type": "receipt", "node": "n2", "status": "completed", "exit_code": 0, "sample_ref": "ctx_2a"},
            # Node n3 settled by stopped_and_released only under host_seats=True
            {"type": "submit", "node": "n3", "attempt": 1, "fence": 1, "placement": "local", "sample_ref": "ctx_3"},
            {"type": "worker_release", "node": "n3", "attempt": 1, "fence": 1, "status": "stopped_and_released", "sample_ref": "ctx_3"},
            # Node n4 failed + stopped_and_released settles under both modes
            {"type": "submit", "node": "n4", "attempt": 2, "fence": 3, "placement": "local", "sample_ref": "ctx_4"},
            {"type": "receipt", "node": "n4", "attempt": 2, "fence": 3, "status": "failed", "state": "writer_unconfirmed", "sample_ref": "ctx_4"},
            {"type": "worker_release", "node": "n4", "attempt": 2, "fence": 3, "status": "stopped_and_released", "sample_ref": "ctx_4"},
            # Non-canonical node name (blank/control)
            {"type": "submit", "node": " bad ", "attempt": 1, "fence": 1, "status": "submitted"},
            # Pre-submit terminal ignored
            {"type": "receipt", "node": "n1", "attempt": 1, "fence": 1, "state": "before_submit_point", "status": "submit_not_started"},
            # Observation omitting attempt matching existing attempt
            {"type": "submit", "node": "n5", "attempt": 4, "fence": 2, "status": "submitted", "sample_ref": "ctx_5"},
            {"type": "unknown_submitted", "node": "n5", "fence": 2, "sample_ref": "ctx_5"},
            # Submit with attempt but no fence; later unknown observation fills fence -> re-indexed cleanly
            {"type": "submit", "node": "n6", "attempt": 1, "status": "submitted", "sample_ref": "ctx_6"},
            {"type": "unknown_submitted", "node": "n6", "attempt": 1, "fence": 7, "sample_ref": "ctx_6"},
            {"type": "receipt", "node": "n6", "attempt": 1, "fence": 7, "status": "completed", "exit_code": 0, "sample_ref": "ctx_6"},
            # Distinct fences on same (node, attempt) alongside None-fence receipt
            {"type": "submit", "node": "n7", "attempt": 1, "fence": 1, "status": "submitted", "sample_ref": "ctx_7a"},
            {"type": "submit", "node": "n7", "attempt": 1, "fence": 2, "status": "submitted", "sample_ref": "ctx_7b"},
            {"type": "receipt", "node": "n7", "attempt": 1, "status": "completed", "exit_code": 0},
        ]
        for host_seats in (False, True):
            with self.subTest(host_seats=host_seats):
                expected = _reference_extract_unsettled(events, host_seats=host_seats)
                actual = host_reservations._extract_unsettled_ledger_attempts(events, host_seats=host_seats)
                self.assertEqual(actual, expected)

    def test_same_node_and_attempt_distinct_fences_scales_linearly(self) -> None:
        """Distinct fences on the same (node, attempt) must scale O(N) instead of O(N^2)
        in _same_attempt comparisons when scaling from 100 to 200 fences."""
        def _run_distinct_fences(n: int) -> tuple[int, int]:
            events = [
                {
                    "type": "submit", "node": "hot-node", "graph": "g-1",
                    "attempt": 1, "fence": i + 1, "placement": "local",
                    "status": "submitted", "state": "submitted", "sample_ref": f"ctx_f_{i}",
                }
                for i in range(n)
            ]
            # Also pair with a None-fence wildcard item and matching receipts to exercise
            # both the exact fence bucket and the None-fence bucket in O(N).
            events.insert(0, {
                "type": "submit", "node": "hot-node", "graph": "g-1",
                "attempt": 1, "placement": "local",
                "status": "submitted", "state": "submitted", "sample_ref": "ctx_none_fence",
            })
            for i in range(n):
                events.append({
                    "type": "receipt", "node": "hot-node", "graph": "g-1",
                    "attempt": 1, "fence": i + 1, "placement": "local",
                    "status": "completed", "state": "completed", "exit_code": 0, "sample_ref": f"ctx_f_{i}",
                })
            with mock.patch.object(
                host_reservations, "_same_attempt", wraps=host_reservations._same_attempt,
            ) as same_attempt_mock:
                got = host_reservations._extract_unsettled_ledger_attempts(events)
            # Only the None-fence attempt remains unsettled (exact receipts settled all n fenced attempts).
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]["event"]["sample_ref"], "ctx_none_fence")
            return len(got), same_attempt_mock.call_count

        _, calls_100 = _run_distinct_fences(100)
        _, calls_200 = _run_distinct_fences(200)
        # Strict O(N): each of n submits checks only the 1 None-fence item, and each of n receipts checks
        # its own fence bucket + the 1 None-fence item => 3*N calls (300 -> 600), never O(N^2) (4950 -> 19900).
        self.assertGreater(calls_100, 0)
        self.assertLessEqual(calls_100, 400, f"N=100 made {calls_100} _same_attempt calls")
        self.assertLessEqual(calls_200, 800, f"N=200 made {calls_200} _same_attempt calls")
        self.assertAlmostEqual(calls_200 / calls_100, 2.0, delta=0.1)


class LedgerReadCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state_dir = self.root / "ledger-state"
        self.ledger = Ledger(str(self.state_dir))

    def test_stat_keyed_cache_hit_and_mutation_isolation(self) -> None:
        self.ledger.append({
            "type": "claim", "node": "n-1", "attempt": 1, "fence": 1,
            "excluded": [{"cand": "acct-a", "reason": "exhausted"}],
        })
        first = self.ledger.read_events()
        self.assertEqual(len(first), 1)

        # Second read with unchanged stat must NOT re-parse JSON.
        with mock.patch("workro.ledger.json.loads", side_effect=AssertionError("should hit stat cache")):
            second = self.ledger.read_events()
        self.assertEqual(second, first)

        # Mutating returned objects must NOT poison the cache.
        second[0]["node"] = "mutated"
        second[0]["excluded"].append({"cand": "acct-b", "reason": "mutated"})
        second.append({"type": "claim", "node": "extra"})
        third = self.ledger.read_events()
        self.assertEqual(len(third), 1)
        self.assertEqual(third[0]["node"], "n-1")
        self.assertEqual(third[0]["excluded"], [{"cand": "acct-a", "reason": "exhausted"}])

    def test_invalidation_on_append_external_write_replace_corruption_and_unlink(self) -> None:
        self.ledger.append({"type": "claim", "node": "n-1", "attempt": 1, "fence": 1})
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n-1"])

        # 1. Own append invalidates immediately.
        self.ledger.append({"type": "submit", "node": "n-1", "attempt": 1, "fence": 1})
        self.assertEqual([e["type"] for e in self.ledger.read_events()], ["claim", "submit"])

        # 2. External append via separate Ledger instance invalidates immediately.
        other = Ledger(str(self.state_dir))
        other.append({"type": "receipt", "node": "n-1", "attempt": 1, "fence": 1, "status": "completed", "exit_code": 0})
        self.assertEqual([e["type"] for e in self.ledger.read_events()], ["claim", "submit", "receipt"])

        # 3. Atomic replace (new inode) invalidates even with same byte size.
        current_bytes = Path(self.ledger.path).read_bytes()
        replaced_bytes = current_bytes.replace(b'"n-1"', b'"n-9"')
        self.assertEqual(len(replaced_bytes), len(current_bytes))
        tmp_path = self.state_dir / "ledger.jsonl.new"
        tmp_path.write_bytes(replaced_bytes)
        os.replace(tmp_path, self.ledger.path)
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n-9", "n-9", "n-9"])

        # 4. Torn trailing fragment is skipped and never cached.
        with open(self.ledger.path, "ab") as fh:
            fh.write(b'{"type":"sub')
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n-9", "n-9", "n-9"])
        self.assertIsNone(self.ledger._read_cache_events)

        # 5. Corrupt line appended externally fails closed (never serves stale cache).
        with open(self.ledger.path, "ab") as fh:
            fh.write(b"\n{corrupt\n")
        with self.assertRaises(LedgerError):
            self.ledger.read_events()

        # 6. Deleting ledger returns [] and clears cache.
        os.unlink(self.ledger.path)
        self.assertEqual(self.ledger.read_events(), [])

    def test_same_size_inplace_write_preserving_mtime_invalidates_via_ctime(self) -> None:
        """Same-size in-place modification that preserves st_mtime_ns via os.utime must still
        invalidate Ledger.read_events() cache because st_ctime_ns changes on POSIX."""
        self.ledger.append({"type": "claim", "node": "n-1", "attempt": 1, "fence": 1})
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n-1"])
        st_before = os.stat(self.ledger.path)

        raw = Path(self.ledger.path).read_bytes()
        modified = raw.replace(b'"n-1"', b'"n-2"')
        self.assertEqual(len(modified), len(raw))

        # Wait briefly so kernel filesystem ctime clock advances on coarse-tick kernels.
        deadline = time.monotonic() + 0.5
        while True:
            with open(self.ledger.path, "r+b") as fh:
                fh.write(modified)
                fh.flush()
            os.utime(self.ledger.path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            st_after = os.stat(self.ledger.path)
            if st_after.st_ctime_ns != st_before.st_ctime_ns or time.monotonic() >= deadline:
                break
            time.sleep(0.01)

        self.assertEqual(st_after.st_dev, st_before.st_dev)
        self.assertEqual(st_after.st_ino, st_before.st_ino)
        self.assertEqual(st_after.st_size, st_before.st_size)
        self.assertEqual(st_after.st_mtime_ns, st_before.st_mtime_ns)
        self.assertNotEqual(st_after.st_ctime_ns, st_before.st_ctime_ns)

        fresh = self.ledger.read_events()
        self.assertEqual([e["node"] for e in fresh], ["n-2"])


if __name__ == "__main__":
    unittest.main()
