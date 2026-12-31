"""Tests for serialized batch writer route+dispatch locking in bin/workro-run."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

from tests._helpers_cli_run import (  # noqa: E402
    any_stages,
    git_identity_env,
    plane_limits,
    policy_docs,
    readings_without_valid,
    write_exec as _write_exec,
    write_json_docs,
)
from tests.cli_harness import write_synthetic_repo_policy  # noqa: E402
from tests._helpers_workro_run import _init_git_repo, _isolated_checkout  # noqa: E402
from workro import orca_probe  # noqa: E402

REPO_KEY = "org-x/repo-y"
PROJ_ID = "proj_m2_serial_0001"
TIP_SHA = "e" * 40


STUB_ORCA_TEMPLATE = '''#!{python}
import json, sys
from pathlib import Path

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(cfg["help_text"])
    raise SystemExit(0)
if args[:2] == ["repo", "list"]:
    print(json.dumps({{"id": "req_1", "ok": True, "result": {{"repos": [{{"id": cfg["proj_id"], "path": cfg["repo_path"]}}], "repoIconIds": {{}}}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": "task_" + did, "runId": "run_m2_1", "state": "succeeded"}}}}))
    raise SystemExit(0)
if args[:2] == ["orchestration", "inbox"]:
    inbox_dir = Path(cfg["inbox_dir"])
    msgs = [{{"type": "worker_done", "payload": p.read_text(encoding="utf-8")}} for p in sorted(inbox_dir.glob("*.json"))]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)
print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''


STUB_WORKRO_TEMPLATE = '''#!{python}
import fcntl, json, os, sys, time
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import cli, exec_local, ledger, schema

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
order_log = Path({order_log!r})
sync_dir = Path({sync_dir!r})
sync_dir.mkdir(parents=True, exist_ok=True)
inbox_dir = Path(cfg["inbox_dir"])
inbox_dir.mkdir(parents=True, exist_ok=True)

args = sys.argv[1:]
state_dir = None
if len(args) >= 2 and args[0] == "--state-dir":
    state_dir = args[1]
    args = args[2:]

cmd = args[0] if args else ""
db_path = Path(state_dir) / "stub-db.json"
db_path.parent.mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{{path.name}}.{{os.getpid()}}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def record_order(entry: dict) -> None:
    lock_path = order_log.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            with order_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\\n")
                fh.flush()
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def update_db(fn):
    lock_path = db_path.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            db = (
                json.loads(db_path.read_text(encoding="utf-8"))
                if db_path.exists()
                else {{"handovers": {{}}, "planned": [], "routed": {{}}, "claimed_lanes": []}}
            )
            result = fn(db)
            atomic_write_text(db_path, json.dumps(db))
            return result
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def wait_until(predicate, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            raise SystemExit(f"stub sync timed out in {{cmd}} {{args[1:]}}")
        time.sleep(0.005)


def append_ledger(ev: dict) -> None:
    ledger.Ledger(state_dir).append(ev)


first_route_path = sync_dir / "first_route.txt"
release_flag = sync_dir / "release_first.flag"

if cmd == "intake-handover":
    doc = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if not schema.validate(doc, cli.HANDOVER):
        print(json.dumps({{"error": "invalid handover"}}))
        raise SystemExit(2)
    nid = doc["item_ref"]
    update_db(lambda db: db["handovers"].__setitem__(nid, doc))
    print(json.dumps({{"accepted": True, "handover_id": nid}}))
elif cmd == "plan":
    nid = args[1]
    update_db(lambda db: db["planned"].append(nid))
    print(json.dumps({{"accepted": True, "nodes": [nid]}}))
elif cmd == "next":
    nid = os.environ.get("WORKRO_NEXT_NODE")

    def _claim(db):
        target = nid or db["planned"][0]
        if target in db["planned"]:
            db["planned"].remove(target)
        return target

    target = update_db(_claim)
    sync_nodes = cfg.get("sync_next_nodes") or []
    if target in sync_nodes:
        atomic_write_text(sync_dir / f"next-{{target}}.ready", "1\\n")
        wait_until(lambda: all((sync_dir / f"next-{{n}}.ready").exists() for n in sync_nodes))
    print(json.dumps({{"claimable": True, "node": target, "attempt": 1, "fence": 1}}))
elif cmd == "route":
    nid = args[1]
    ho = update_db(lambda db: db["handovers"][nid])
    is_rev = ho["kind"] == "review"
    if not is_rev:
        record_order({{"event": "route_start", "node": nid}})
        route_lock = sync_dir / "route.lock"
        with route_lock.open("a+", encoding="utf-8") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                if not first_route_path.exists():
                    atomic_write_text(first_route_path, nid + "\\n")
                elif cfg.get("release_on_second_route"):
                    atomic_write_text(release_flag, "second-route\\n")
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
        pinned = args[args.index("--placement") + 1] if "--placement" in args else None

        def _pick_lane(db):
            lane = pinned or ("lane-a" if "lane-a" not in db["claimed_lanes"] else "lane-b")
            db["routed"][nid] = {{"placement": "local", "lane": lane, "family": "fam-a"}}
            return lane

        lane = update_db(_pick_lane)
        record_order({{"event": "route_end", "node": nid, "lane": lane}})
        print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": "fam-a", "agent": "agy", "model": "m1", "lane_id": lane}}}}))
    else:
        record_order({{"event": "review_route", "node": nid}})
        update_db(lambda db: db["routed"].__setitem__(nid, {{"placement": "local", "lane": "rev-lane", "family": "fam-b"}}))
        print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": "fam-b", "agent": "agy", "model": "m2", "lane_id": "rev-lane"}}}}))
elif cmd == "dispatch":
    nid = args[1]
    ho, rt = update_db(lambda db: (db["handovers"][nid], db["routed"][nid]))
    is_rev = ho["kind"] == "review"
    did = f"ctx_m2_{{nid}}"
    if not is_rev:
        record_order({{"event": "dispatch_start", "node": nid, "lane": rt["lane"]}})
        is_first = first_route_path.exists() and first_route_path.read_text(encoding="utf-8").strip() == nid
        if is_first and cfg.get("hold_first_dispatch"):
            wait_until(lambda: release_flag.exists())
        if is_first and cfg.get("fail_first_dispatch"):
            record_order({{"event": "dispatch_fail", "node": nid}})
            print(json.dumps({{"dispatched": False, "dispatch_outcome": "failed", "reason": "injected_dispatch_failure"}}))
            raise SystemExit(1)
        update_db(lambda db: db["claimed_lanes"].append(rt["lane"]))
        append_ledger({{
            "type": "submit",
            "node": nid,
            "attempt": 1,
            "fence": 1,
            "branch": "workro/" + nid,
            "status": "submitted",
            "worktree_path": cfg["writer_wt"],
            "sha": ho["base_sha"],
            "family": rt["family"],
            "risk": ho["risk_tier"],
            "sample_ref": did,
        }})
        atomic_write_text(
            inbox_dir / f"{{did}}.json",
            json.dumps({{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded", "filesModified": ho["owned_files"]}}),
        )
        record_order({{"event": "dispatch_end", "node": nid, "lane": rt["lane"]}})
        print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": cfg["writer_wt"]}}))
    else:
        append_ledger({{
            "type": "submit",
            "node": nid,
            "status": "submitted",
            "worktree_path": cfg["review_wt"],
            "sha": ho["base_sha"],
            "family": rt["family"],
            "risk": ho["risk_tier"],
            "sample_ref": did,
        }})
        vp = exec_local.verdict_path_for(state_dir, nid, nid, 1)
        Path(vp).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            Path(vp),
            json.dumps({{"repo": ho["repo"], "base": ho["base_sha"], "tip": cfg["tip_sha"], "diff_sha256": "c" * 64, "verdict": "approve"}}),
        )
        atomic_write_text(
            inbox_dir / f"{{did}}.json",
            json.dumps({{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded", "reportPath": vp}}),
        )
        record_order({{"event": "review_dispatch", "node": nid}})
        print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": cfg["review_wt"]}}))
elif cmd == "report":
    nid = args[1]
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    ho, rt = update_db(lambda db: (db["handovers"][nid], db["routed"][nid]))
    ev = {{
        "type": "receipt",
        "node": nid,
        "attempt": 1,
        "fence": 1,
        "status": "completed",
        "sha": ho["base_sha"],
        "family": rt["family"],
        "exit_code": 0,
    }}
    if rep.get("dispatchId"):
        ev["sample_ref"] = rep["dispatchId"]
    if ho["kind"] == "implement":
        ev["commit"] = cfg["tip_sha"]
    else:
        rel_rp = "reports/" + nid + "/attempt-1.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        dest_rp.write_bytes(Path(rep["reportPath"]).read_bytes())
        ev["report_path"] = rel_rp
    append_ledger(ev)
    print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "accept":
    nid = args[1]
    print(json.dumps({{"accepted": True, "ok": True, "node": nid}}))
elif cmd == "open-pr":
    nid = args[1]
    title = args[args.index("--title") + 1]
    base_b = args[args.index("--base") + 1] if "--base" in args else "main"
    print(json.dumps({{"opened": True, "ok": True, "node": nid, "title": title, "base_branch": base_b, "branch": "workro/" + nid}}))
else:
    print(json.dumps({{"error": "unknown cmd " + cmd}}))
    raise SystemExit(2)
'''


class _GateLock:
    """Wrap the real lock to signal the first writer once the second thread contends on it."""

    def __init__(self, inner: threading.Lock, release_flag: Path) -> None:
        self._inner = inner
        self._release_flag = release_flag
        self._meta = threading.Lock()
        self.acquire_count = 0
        self.release_count = 0
        self.contended = False
        self.owner: int | None = None

    def acquire(self, *args, **kwargs):
        if self._inner.acquire(blocking=False):
            with self._meta:
                self.acquire_count += 1
                self.owner = threading.get_ident()
            return True
        with self._meta:
            self.contended = True
        tmp = self._release_flag.with_name(f".{self._release_flag.name}.{threading.get_ident()}.gate.tmp")
        tmp.write_text("contended\n", encoding="utf-8")
        os.replace(tmp, self._release_flag)
        acquired = self._inner.acquire(*args, **kwargs)
        if acquired:
            with self._meta:
                self.acquire_count += 1
                self.owner = threading.get_ident()
        return acquired

    def release(self) -> None:
        with self._meta:
            self.release_count += 1
            self.owner = None
        self._inner.release()

    def locked(self) -> bool:
        return self._inner.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_exc):
        self.release()


class _ForbiddenLock:
    """Spy lock that fails immediately if single-task mode ever tries to take it."""

    def __init__(self) -> None:
        self.calls = 0

    def acquire(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("single-task mode must never acquire _batch_route_lock")

    def release(self) -> None:
        self.calls += 1
        raise AssertionError("single-task mode must never release _batch_route_lock")

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_exc):
        self.release()


class SerialBatchRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        orig_sys_path = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), orig_sys_path))
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-m2-serial-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.writer_wt = self.tmp / "wt-writer"
        self.writer_wt.mkdir()
        self.review_wt = self.tmp / "wt-review"
        self.review_wt.mkdir()
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.inbox_dir = self.tmp / "inbox"
        self.inbox_dir.mkdir()
        self.sync_dir = self.tmp / "sync"
        self.sync_dir.mkdir()
        self.driver = _isolated_checkout(self.tmp)
        self.stub_bin = self.tmp / "bin"
        self.task_file = self.tmp / "task.txt"
        self.task_file.write_text("Update target file cleanly.\n", encoding="utf-8")
        self.order_log = self.tmp / "order.jsonl"
        self.orca_state = self.tmp / "orca-state.json"
        self.workro_state = self.tmp / "workro-state.json"
        self._init_bare_remote()
        self._write_config()

    def _init_bare_remote(self) -> None:
        bare = self.tmp / "remote.git"
        env = git_identity_env(self.tmp, isolate_config=True)
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "push", "-q", bare.as_uri(), "HEAD:refs/heads/main"],
            env=env,
            check=True,
        )
        subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], env=env, check=True)

    def _write_config(self) -> None:
        (self.cfg_dir / "local-exec.json").write_text(
            json.dumps(
                {
                    "repos": {REPO_KEY: str(self.repo_dir)},
                    "repo_push_urls": {REPO_KEY: (self.tmp / "remote.git").as_uri()},
                    "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
                    "worktree_selectors": {REPO_KEY: "new-top-level"},
                    "agents": {"agy": "antigravity"},
                    "entries": {"orca_cmd": "orca", "git_cmd": "git"},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (self.cfg_dir / "limits.json").write_text(
            json.dumps({"local_workers": {"value": [2, 3]}}),
            encoding="utf-8",
        )
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)

    def _write_stubs(self, **workro_overrides) -> None:
        orca_cfg = {
            "proj_id": PROJ_ID,
            "repo_path": str(self.repo_dir),
            "help_text": orca_probe.build_fake_worker_start_help(),
            "inbox_dir": str(self.inbox_dir),
        }
        self.orca_state.write_text(json.dumps(orca_cfg), encoding="utf-8")
        workro_cfg = {
            "writer_wt": str(self.writer_wt),
            "review_wt": str(self.review_wt),
            "inbox_dir": str(self.inbox_dir),
            "tip_sha": TIP_SHA,
        }
        workro_cfg.update(workro_overrides)
        self.workro_state.write_text(json.dumps(workro_cfg), encoding="utf-8")
        _write_exec(
            self.stub_bin / "orca",
            STUB_ORCA_TEMPLATE.format(python=sys.executable, state_file=str(self.orca_state)),
        )
        _write_exec(
            self.stub_bin / "workro",
            STUB_WORKRO_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.workro_state),
                order_log=str(self.order_log),
                sync_dir=str(self.sync_dir),
            ),
        )

    def _isolated_env(self) -> dict[str, str]:
        env = git_identity_env(self.tmp, isolate_config=True)
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["TMPDIR"] = str(self.tmp)
        return env

    def _load_driver(self) -> dict:
        return runpy.run_path(str(self.driver))["main"].__globals__

    def _batch_args(self, run_id: str, *extra: str) -> list[str]:
        args = [
            "--repo", REPO_KEY,
            "--data-level", "normal",
            "--config-dir", str(self.cfg_dir),
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--base-sha", self.base_sha,
            "--poll-interval", "0.01",
            "--timeout", "15",
            "--scope-check-off",
            *extra,
        ]
        for idx in range(2):
            spec = self.tmp / f"{run_id}-spec-{idx}.json"
            spec.write_text(
                json.dumps(
                    {
                        "task_file": self.task_file.name,
                        "title": f"batch writer {idx}",
                        "allowed_files": [f"file-{idx}.txt"],
                        "verify": ["true"],
                    }
                ),
                encoding="utf-8",
            )
            args.extend(["--task-spec", str(spec)])
        return args

    def _run_in_process(self, driver_ns: dict, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self._isolated_env(), clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    driver_ns["main"](argv)
                    rc = 0
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 1
        return rc, out.getvalue(), err.getvalue()

    def _read_order(self) -> list[dict]:
        if not self.order_log.exists():
            return []
        return [json.loads(line) for line in self.order_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_batch_writers_serialize_route_through_dispatch_and_spread_lanes(self) -> None:
        run_id = "m2"
        nodes = [f"{run_id}-1-impl", f"{run_id}-2-impl"]
        self._write_stubs(
            sync_next_nodes=nodes,
            hold_first_dispatch=True,
            release_on_second_route=True,
        )
        driver_ns = self._load_driver()
        release_flag = self.sync_dir / "release_first.flag"
        raw_lock = driver_ns.get("_batch_route_lock")
        gate_lock = _GateLock(raw_lock, release_flag) if raw_lock is not None else None
        if gate_lock is not None:
            driver_ns["_batch_route_lock"] = gate_lock
            review_lock_held: list[tuple[str, bool]] = []
            orig_sh = driver_ns["sh"]

            def observed_sh(cmd, env, cwd=None, timeout=None):
                if len(cmd) >= 5 and cmd[3] in ("route", "dispatch") and cmd[4].endswith("-rev"):
                    review_lock_held.append((f"{cmd[3]}:{cmd[4]}", gate_lock.owner == threading.get_ident()))
                return orig_sh(cmd, env, cwd=cwd, timeout=timeout)

            driver_ns["sh"] = observed_sh

        rc, _out, err = self._run_in_process(driver_ns, self._batch_args(run_id))
        self.assertEqual(rc, 0, err)

        order = self._read_order()
        first = (self.sync_dir / "first_route.txt").read_text(encoding="utf-8").strip()
        second = next(n for n in nodes if n != first)
        pairs = [(e["event"], e["node"]) for e in order]

        self.assertIn(("route_start", first), pairs, order)
        self.assertIn(("dispatch_end", first), pairs, order)
        self.assertIn(("route_start", second), pairs, order)
        self.assertIn(("dispatch_end", second), pairs, order)

        # Second writer's route must start only after first writer's dispatch has returned.
        self.assertLess(
            pairs.index(("dispatch_end", first)),
            pairs.index(("route_start", second)),
            msg=f"second route overlapped first route/dispatch: {pairs}",
        )
        self.assertLess(pairs.index(("route_start", first)), pairs.index(("dispatch_end", first)), pairs)
        self.assertLess(pairs.index(("route_start", second)), pairs.index(("dispatch_end", second)), pairs)

        routed_lanes = {e["node"]: e["lane"] for e in order if e["event"] == "route_end"}
        self.assertEqual(set(routed_lanes.values()), {"lane-a", "lane-b"}, order)

        self.assertIsNotNone(gate_lock, "expected process-wide _batch_route_lock in bin/workro-run")
        assert gate_lock is not None
        self.assertTrue(gate_lock.contended, "second batch writer should have contended on _batch_route_lock")
        self.assertEqual(gate_lock.acquire_count, 2)
        self.assertEqual(gate_lock.release_count, 2)
        self.assertFalse(gate_lock.locked())
        self.assertEqual(len(review_lock_held), 4, review_lock_held)
        self.assertTrue(all(not held for _, held in review_lock_held), review_lock_held)

    def test_batch_lock_released_when_dispatch_fails(self) -> None:
        run_id = "m2fail"
        nodes = [f"{run_id}-1-impl", f"{run_id}-2-impl"]
        self._write_stubs(
            sync_next_nodes=nodes,
            hold_first_dispatch=True,
            fail_first_dispatch=True,
            release_on_second_route=True,
        )
        driver_ns = self._load_driver()
        raw_lock = driver_ns.get("_batch_route_lock")
        self.assertIsNotNone(raw_lock, "expected process-wide _batch_route_lock in bin/workro-run")
        gate_lock = _GateLock(raw_lock, self.sync_dir / "release_first.flag")
        driver_ns["_batch_route_lock"] = gate_lock

        rc, _out, err = self._run_in_process(driver_ns, self._batch_args(run_id))
        self.assertEqual(rc, 1, err)

        order = self._read_order()
        first = (self.sync_dir / "first_route.txt").read_text(encoding="utf-8").strip()
        second = next(n for n in nodes if n != first)
        pairs = [(e["event"], e["node"]) for e in order]

        self.assertIn(("dispatch_fail", first), pairs, order)
        self.assertIn(("route_start", second), pairs, order)
        self.assertIn(("dispatch_end", second), pairs, order)
        self.assertIn(("review_dispatch", second.replace("-impl", "-rev")), pairs, order)
        self.assertLess(pairs.index(("dispatch_fail", first)), pairs.index(("route_start", second)), pairs)
        self.assertTrue(gate_lock.contended)
        self.assertEqual(gate_lock.acquire_count, 2)
        self.assertEqual(gate_lock.release_count, 2)
        self.assertFalse(raw_lock.locked())

    def test_batch_lock_released_when_dispatch_raises(self) -> None:
        run_id = "m2exc"
        nodes = [f"{run_id}-1-impl", f"{run_id}-2-impl"]
        self._write_stubs(
            sync_next_nodes=nodes,
            release_on_second_route=True,
        )
        driver_ns = self._load_driver()
        raw_lock = driver_ns.get("_batch_route_lock")
        self.assertIsNotNone(raw_lock, "expected process-wide _batch_route_lock in bin/workro-run")
        release_flag = self.sync_dir / "release_first.flag"
        gate_lock = _GateLock(raw_lock, release_flag)
        driver_ns["_batch_route_lock"] = gate_lock

        orig_run_json = driver_ns["run_json"]
        raised_for: list[str] = []
        guard = threading.Lock()

        def failing_run_json(cmd, *args, **kwargs):
            if len(cmd) >= 5 and cmd[3] == "dispatch" and cmd[4].endswith("-impl"):
                with guard:
                    should_raise = not raised_for
                    if should_raise:
                        raised_for.append(cmd[4])
                if should_raise:
                    deadline = time.monotonic() + 10.0
                    while not release_flag.exists():
                        if time.monotonic() >= deadline:
                            raise AssertionError("second batch writer did not contend on lock")
                        time.sleep(0.005)
                    raise RuntimeError("injected dispatch exception")
            return orig_run_json(cmd, *args, **kwargs)

        driver_ns["run_json"] = failing_run_json

        rc, _out, err = self._run_in_process(driver_ns, self._batch_args(run_id))
        self.assertEqual(rc, 1, err)
        self.assertEqual(len(raised_for), 1)
        first = raised_for[0]
        second = next(n for n in nodes if n != first)

        order = self._read_order()
        pairs = [(e["event"], e["node"]) for e in order]
        self.assertIn(("route_start", second), pairs, order)
        self.assertIn(("dispatch_end", second), pairs, order)
        self.assertIn(("review_dispatch", second.replace("-impl", "-rev")), pairs, order)
        self.assertTrue(gate_lock.contended)
        self.assertEqual(gate_lock.acquire_count, 2)
        self.assertEqual(gate_lock.release_count, 2)
        self.assertFalse(raw_lock.locked())

    def test_single_task_mode_never_takes_lock(self) -> None:
        self._write_stubs()
        driver_ns = self._load_driver()
        self.assertIsNotNone(driver_ns.get("_batch_route_lock"), "expected process-wide _batch_route_lock in bin/workro-run")
        spy = _ForbiddenLock()
        driver_ns["_batch_route_lock"] = spy

        argv = [
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "single task run",
            "--config-dir", str(self.cfg_dir),
            "--state-dir", str(self.state_dir),
            "--run-id", "m2single",
            "--base-sha", self.base_sha,
            "--poll-interval", "0.01",
            "--timeout", "15",
            "--scope-check-off",
        ]
        rc, _out, err = self._run_in_process(driver_ns, argv)
        self.assertEqual(rc, 0, err)
        self.assertEqual(spy.calls, 0)
        events = [e["event"] for e in self._read_order()]
        self.assertEqual(events, ["route_start", "route_end", "dispatch_start", "dispatch_end", "review_route", "review_dispatch"])

    def test_batch_pinned_implement_placement_also_takes_lock(self) -> None:
        run_id = "m2pin"
        nodes = [f"{run_id}-1-impl", f"{run_id}-2-impl"]
        legacy, repo_pol = policy_docs(REPO_KEY)
        write_json_docs(
            self.cfg_dir,
            {
                "routing.json": {
                    "ratings": [
                        {
                            "id": "impl-codex",
                            "source": "catalog/model-info.json#gpt-6.2-astra/xhigh",
                            "task_type": "implement",
                            "agent": "codex",
                            "family": "openai",
                            "group": "openai",
                            "model": "gpt-6.2-astra",
                            "effort": "xhigh",
                            "priority": 0,
                        }
                    ],
                    "groups": {"openai": ["openai"]},
                    "group_members": {"openai": ["acct-a1"]},
                },
                "lanes.json": {
                    "stages": any_stages(),
                    "lanes": [
                        {
                            "id": "local-pinned",
                            "placement": "local",
                            "agent": "codex",
                            "account_lane": "codex",
                            "key": "key-a",
                            "status": "live",
                            "priority": 0,
                            "entry": "fixture entry",
                            "submit_point": "fixture submit",
                            "reject_codes": [17, "REJECTED_PREFLIGHT"],
                            "probe": "fixture probe",
                            "source": "default-unsourced",
                        }
                    ],
                },
                "limits.json": plane_limits(),
                "readings-map.json": readings_without_valid(),
                "legacy-policy.json": legacy,
                "config.json": {"legacy_repo_policy_path": "legacy-policy.json"},
                "repo-policy.json": repo_pol,
            },
        )
        self._write_stubs(
            sync_next_nodes=nodes,
            hold_first_dispatch=True,
            release_on_second_route=True,
        )
        driver_ns = self._load_driver()
        raw_lock = driver_ns.get("_batch_route_lock")
        self.assertIsNotNone(raw_lock, "expected process-wide _batch_route_lock in bin/workro-run")
        gate_lock = _GateLock(raw_lock, self.sync_dir / "release_first.flag")
        driver_ns["_batch_route_lock"] = gate_lock

        rc, _out, err = self._run_in_process(driver_ns, self._batch_args(run_id, "--implement-placement", "lane:local-pinned"))
        self.assertEqual(rc, 0, err)
        self.assertTrue(gate_lock.contended)
        self.assertEqual(gate_lock.acquire_count, 2)
        self.assertEqual(gate_lock.release_count, 2)
        self.assertFalse(raw_lock.locked())

    def _run_capacity_refusal_case(
        self,
        *,
        run_id: str,
        timeout_s: float,
        refuse_at: float,
        route_cap_once: bool = False,
        dispatch_cap_once: bool = True,
    ) -> tuple[int, str, list[str], list[float], list[bool], list[tuple[str, bool]], bool]:
        self._write_stubs()
        driver_ns = self._load_driver()
        raw_lock = driver_ns.get("_batch_route_lock")
        self.assertIsNotNone(raw_lock, "expected process-wide _batch_route_lock in bin/workro-run")
        assert raw_lock is not None

        clock = [0.0]
        sleeps: list[float] = []
        lock_held_during_sleep: list[bool] = []
        lock_held_on_steps: list[tuple[str, bool]] = []
        steps: list[str] = []
        route_calls = [0]
        dispatch_calls = [0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            lock_held_during_sleep.append(raw_lock.locked())
            sleeps.append(seconds)
            clock[0] += seconds

        def fake_sh(cmd, env, cwd=None, timeout=None):
            step = cmd[3]
            if step in ("intake-handover", "plan"):
                return subprocess.CompletedProcess(cmd, 0, '{"ok":true}', "")
            if step == "next":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({"claimable": True, "node": env["WORKRO_NEXT_NODE"], "attempt": 1}),
                    "",
                )
            if step == "route":
                steps.append("route")
                lock_held_on_steps.append(("route", raw_lock.locked()))
                route_calls[0] += 1
                if route_cap_once and route_calls[0] == 1:
                    clock[0] = refuse_at
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        json.dumps({
                            "routed": False,
                            "reason": "no_legal_candidate",
                            "excluded": [{"cand": "lane-a/m1", "reason": "plane_inflight_cap"}],
                        }),
                        "",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({"routed": True, "decision": {"placement": "remote-a", "lane_id": "lane-a"}}),
                    "",
                )
            if step == "dispatch":
                steps.append("dispatch")
                lock_held_on_steps.append(("dispatch", raw_lock.locked()))
                dispatch_calls[0] += 1
                if dispatch_cap_once and dispatch_calls[0] == 1:
                    clock[0] = refuse_at
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        json.dumps({
                            "dispatched": False,
                            "dispatch_outcome": "refused",
                            "reason": "workro_inflight_cap",
                        }),
                        "",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({"dispatched": True, "status": "submitted", "dispatch_id": f"ctx_{run_id}"}),
                    "",
                )
            if step == "collect":
                steps.append("collect")
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"status": "failed", "reason": "fixture_stop_after_submit"}),
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        spec = self.tmp / f"{run_id}-spec-0.json"
        spec.write_text(
            json.dumps({
                "task_file": self.task_file.name,
                "title": f"capacity case {run_id}",
                "allowed_files": ["file-0.txt"],
                "verify": ["true"],
            }),
            encoding="utf-8",
        )
        argv = [
            "--repo", REPO_KEY,
            "--data-level", "normal",
            "--config-dir", str(self.cfg_dir),
            "--state-dir", str(self.state_dir / run_id),
            "--run-id", run_id,
            "--base-sha", self.base_sha,
            "--poll-interval", "0.01",
            "--timeout", str(timeout_s),
            "--scope-check-off",
            "--task-spec", str(spec),
        ]
        preflight = lambda *_a, **_kw: (
            "orca",
            "git",
            str(self.repo_dir),
            (self.tmp / "remote.git").as_uri(),
            ["true"],
            None,
            None,
        )
        with patch.dict(driver_ns, {"sh": fake_sh, "preflight": preflight}):
            with patch.object(driver_ns["time"], "monotonic", fake_monotonic), patch.object(
                driver_ns["time"], "sleep", fake_sleep
            ):
                rc, _out, err = self._run_in_process(driver_ns, argv)
        return rc, err, steps, sleeps, lock_held_during_sleep, lock_held_on_steps, raw_lock.locked()

    def test_batch_capacity_refusal_exhausting_deadline_fails_without_reroute(self) -> None:
        cases = (
            ("m2capexp1", 2.0, 1.90, 0.10),
            ("m2capexp2", 0.1, 0.0, 0.10),
        )
        for run_id, timeout_s, refuse_at, expected_sleep in cases:
            with self.subTest(run_id=run_id, timeout_s=timeout_s, refuse_at=refuse_at):
                rc, err, steps, sleeps, held_during_sleep, held_on_steps, locked_after = (
                    self._run_capacity_refusal_case(
                        run_id=run_id,
                        timeout_s=timeout_s,
                        refuse_at=refuse_at,
                    )
                )
                self.assertEqual(rc, 1, err)
                self.assertIn("workro_inflight_cap", err)
                self.assertEqual(steps, ["route", "dispatch"], err)
                self.assertEqual(len(sleeps), 1, sleeps)
                self.assertAlmostEqual(sleeps[0], expected_sleep, places=6)
                self.assertEqual(held_during_sleep, [False])
                self.assertEqual(held_on_steps, [("route", True), ("dispatch", True)])
                self.assertFalse(locked_after)

    def test_batch_capacity_refusal_before_deadline_releases_lock_and_reroutes(self) -> None:
        rc, err, steps, sleeps, held_during_sleep, held_on_steps, locked_after = self._run_capacity_refusal_case(
            run_id="m2capok",
            timeout_s=6.0,
            refuse_at=0.0,
        )
        self.assertEqual(rc, 1, err)
        self.assertIn("fixture_stop_after_submit", err)
        self.assertEqual(steps, ["route", "dispatch", "route", "dispatch", "collect"])
        self.assertEqual(len(sleeps), 1, sleeps)
        self.assertAlmostEqual(sleeps[0], 5.0, places=6)
        self.assertEqual(held_during_sleep, [False])
        self.assertEqual(
            held_on_steps,
            [("route", True), ("dispatch", True), ("route", True), ("dispatch", True)],
        )
        self.assertFalse(locked_after)

    def test_batch_route_capacity_wait_releases_lock_during_sleep(self) -> None:
        rc, err, steps, sleeps, held_during_sleep, held_on_steps, locked_after = self._run_capacity_refusal_case(
            run_id="m2rtcap",
            timeout_s=6.0,
            refuse_at=0.0,
            route_cap_once=True,
            dispatch_cap_once=False,
        )
        self.assertEqual(rc, 1, err)
        self.assertIn("fixture_stop_after_submit", err)
        self.assertEqual(steps, ["route", "route", "dispatch", "collect"])
        self.assertEqual(len(sleeps), 1, sleeps)
        self.assertAlmostEqual(sleeps[0], 5.0, places=6)
        self.assertEqual(held_during_sleep, [False])
        self.assertEqual(held_on_steps, [("route", True), ("route", True), ("dispatch", True)])
        self.assertFalse(locked_after)


if __name__ == "__main__":
    unittest.main()
