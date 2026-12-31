"""Shared helpers, fakes, and base classes for stop/successor Orca tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests._helpers_workro_run import TIP_SHA
from tests.synthetic_shapes import mail_address
from workro import cli, dispatch, exec_local, host_reservations, ledger, orca_remote, remote_dispatch


ORIGIN_RUN = "run_synth_origin"
DEST_RUN = "run_synth_destination"
LOCAL_ENV = "local"


def list_run(environment: str) -> str:
    """The run a dispatch's worker-list reads: the destination run for remote, the origin run for local."""
    return ORIGIN_RUN if environment == LOCAL_ENV else DEST_RUN


def synth_handle(dispatch_id: str) -> str:
    return f"term_synth_{dispatch_id}"


def synth_task(dispatch_id: str) -> str:
    return f"task_synth_{dispatch_id}"


def _ok(result) -> exec_local.CommandResult:
    return exec_local.CommandResult(0, json.dumps({"ok": True, "result": result}), "")


def _verb(argv) -> str | None:
    return argv[2] if len(argv) > 2 and argv[1] == "orchestration" else None


class CleanOrcaStop:
    """Answer the confirmed-stop calls with a clean result: task terminal, no other dispatch, process gone.

    Existing fakes call ``reply(argv)`` first and fall back to their own answer when it returns None.
    """

    def __init__(self) -> None:
        self.dispatch_ids: list[str] = []

    def reply(self, argv):
        verb = _verb(argv)
        if verb == "worker-show" and "--environment" not in argv:
            did = argv[argv.index("--dispatch") + 1]
            if did not in self.dispatch_ids:
                self.dispatch_ids.append(did)
            return _ok({"dispatchId": did, "taskId": synth_task(did), "runId": ORIGIN_RUN,
                        "state": "stopped", "terminal": synth_handle(did)})
        if verb == "worker-show" and "--full" in argv:
            did = argv[argv.index("--dispatch") + 1]
            return _ok(clean_destination_show(did, argv[argv.index("--environment") + 1]))
        if verb == "task-update":
            return _ok({"id": argv[argv.index("--id") + 1], "status": argv[argv.index("--status") + 1]})
        if verb == "task-list":
            return _ok([{"id": synth_task(did), "status": "failed"} for did in self.dispatch_ids])
        if verb == "worker-list":
            run = argv[argv.index("--run") + 1]
            return _ok({"workers": [clean_worker_row(did, run) for did in self.dispatch_ids]})
        return None


def clean_destination_show(dispatch_id: str, environment: str) -> dict:
    """The full worker-show of a stopped dispatch on the side that ran it."""
    worktree = f"wt_synth_{dispatch_id}"
    return {
        "dispatchId": dispatch_id, "taskId": synth_task(dispatch_id), "runId": list_run(environment),
        "state": "stopped", "terminal": synth_handle(dispatch_id),
        "projection": {"resource": {"terminalState": "released", "worktreeId": worktree}},
        "terminalResource": {"worktreeId": worktree, "releaseState": "released"},
    }


def clean_worker_row(dispatch_id: str, run_id: str = ORIGIN_RUN) -> dict:
    return {
        "dispatchId": dispatch_id, "taskId": synth_task(dispatch_id), "runId": run_id,
        "workerState": "stopped", "dispatchStatus": "failed",
        "agentTerminalHandle": synth_handle(dispatch_id), "terminalState": "released",
        "resource": {"worktreeId": f"wt_synth_{dispatch_id}"},
    }


def clean_stop_responses(dispatch_id: str) -> list:
    """The clean local release verification replies, in call order."""
    return [
        (0, {"ok": True, "result": {"dispatchId": dispatch_id, "taskId": synth_task(dispatch_id), "runId": ORIGIN_RUN,
                                    "state": "stopped", "terminal": synth_handle(dispatch_id)}}),
        (0, {"ok": True, "result": [{"id": synth_task(dispatch_id), "status": "failed"}]}),
        (0, {"ok": True, "result": {"workers": [clean_worker_row(dispatch_id)]}}),
        (0, {"ok": True, "result": {"workers": [clean_worker_row(dispatch_id)]}}),
    ]


def clean_stop_calls(command: str, dispatch_id: str, environment: str, *, end_task: bool = True) -> list:
    """The Orca calls the confirmed-stop check makes after the dispatch's own worker-show."""
    task = synth_task(dispatch_id)
    worker_list = [command, "orchestration", "worker-list", "--environment", environment,
                   "--run", list_run(environment), "--json", "--full"]
    destination_show = [] if environment == LOCAL_ENV else [
        [command, "orchestration", "worker-show", "--environment", environment, "--dispatch", dispatch_id,
         "--json", "--full"],
    ]
    task_update = [[command, "orchestration", "task-update", "--id", task,
                    "--status", "failed", "--run", ORIGIN_RUN, "--json"]] if end_task else []
    return [
        [command, "orchestration", "worker-show", "--dispatch", dispatch_id, "--json"],
        *task_update,
        [command, "orchestration", "task-list", "--run", ORIGIN_RUN, "--json"],
        *destination_show,
        worker_list,
        list(worker_list),
    ]


class ScenarioOrca:
    """A small stateful Orca: one stopped writer plus optional other dispatches, paged worker-list reads."""

    def __init__(self, dispatch_id: str, *, page_size: int | None = None, full_pages: bool = False) -> None:
        self.did = dispatch_id
        self.task = synth_task(dispatch_id)
        self.handle = synth_handle(dispatch_id)
        self.worktree = f"wt_synth_{dispatch_id}"
        self.state = "running"
        self.process = "active"
        self.stop_keeps_process = False
        self.tasks = {self.task: "dispatched"}
        self.task_update_fails = False
        self.task_update_ignored = False
        self.show_terminal = True
        self.row_handle = True
        self.others: list[dict] = []
        self.page_size = page_size
        self.full_pages = full_pages
        self.drop_cursor = False
        self.row_worktree = True
        self.show_worktree = True
        self.show_fails = False
        self.dest_run = DEST_RUN
        self.snapshots: dict[int, list] = {}
        self.read_index = 0
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []
        self.on_task_update = None
        self.on_list_page = None
        self.on_other_show = None

    def own_row(self) -> dict:
        row = {
            "dispatchId": self.did, "taskId": self.task, "runId": self.dest_run,
            "workerState": self.state, "dispatchStatus": "failed" if self.state == "stopped" else "dispatched",
            "terminalState": self.process, "resource": {"worktreeId": self.worktree} if self.row_worktree else {},
        }
        if self.row_handle:
            row["agentTerminalHandle"] = self.handle
        return row

    def add_successor(self, *, dispatch_id: str = "ctx_synthsucc1", task_id: str = "task_synth_reply",
                      handle: str | None = None, worktree: str | None = None) -> None:
        self.others.append({
            "dispatchId": dispatch_id, "taskId": task_id, "runId": self.dest_run,
            "workerState": "ready", "dispatchStatus": "dispatched", "terminalState": "active",
            "agentTerminalHandle": handle if handle is not None else self.handle,
            "resource": {"worktreeId": worktree if worktree is not None else self.worktree},
        })

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        self.envs.append(dict(kwargs.get("env") or {}))
        verb = _verb(argv)
        if verb == "worker-stop":
            self.state = "stopped"
            if not self.stop_keeps_process:
                self.process = "released"
            return _ok({"dispatchId": self.did, "stopped": True})
        if verb == "worker-show":
            did = argv[argv.index("--dispatch") + 1]
            if did != self.did and self.on_other_show is not None:
                return self.on_other_show(did, kwargs["timeout"])
            if self.show_fails and "--environment" in argv:
                return exec_local.CommandResult(1, "", "show unavailable")
            on_destination = "--environment" in argv
            result = {"dispatchId": self.did, "taskId": self.task,
                      "runId": self.dest_run if on_destination else ORIGIN_RUN, "state": self.state}
            if self.show_terminal:
                result["terminal"] = self.handle
            if "--full" in argv:
                resource = {"terminalState": self.process}
                if self.show_worktree:
                    resource["worktreeId"] = self.worktree
                    result["terminalResource"] = {"worktreeId": self.worktree}
                result["projection"] = {"resource": resource}
                return _ok(result)
            if on_destination:
                if self.state == "stopped":
                    result.update(stage="process_stopped", liveness="exited", waitingOnHuman="unknown")
                else:
                    result.update(stage="running", liveness="live")
                result["projection"] = {"resource": {"terminalState": self.process}}
            return _ok(result)
        if verb == "task-update":
            if self.task_update_fails:
                return exec_local.CommandResult(1, json.dumps({"ok": False, "error": {"code": "refused"}}), "")
            if not self.task_update_ignored:
                self.tasks[argv[argv.index("--id") + 1]] = argv[argv.index("--status") + 1]
            if self.on_task_update is not None:
                self.on_task_update(self)
            return _ok({"id": argv[argv.index("--id") + 1]})
        if verb == "task-list":
            return _ok([{"id": tid, "status": status} for tid, status in self.tasks.items()])
        if verb == "worker-list":
            if argv[argv.index("--run") + 1] != self.dest_run:
                return exec_local.CommandResult(1, json.dumps({"ok": False, "error": {"code": "run_not_found"}}), "")
            cursor = argv[argv.index("--cursor") + 1] if "--cursor" in argv else None
            if cursor is None:
                self.read_index += 1
                read, offset = self.read_index, 0
                self.snapshots[read] = [self.own_row(), *copy.deepcopy(self.others)]
            else:
                _, read_s, offset_s = cursor.split("_")
                read, offset = int(read_s), int(offset_s)
            rows = self.snapshots[read]
            size = self.page_size or len(rows) or 1
            page = rows[offset:offset + size]
            result = {"workers": page}
            more = offset + size < len(rows)
            nxt = f"cur_{read}_{offset + size}" if more and not self.drop_cursor else None
            if self.full_pages:
                # The --full shape: the cursor sits in result.page, next to hasMore.
                result["page"] = {"hasMore": more, "nextCursor": nxt}
            elif nxt is not None:
                result["nextCursor"] = nxt
            if self.on_list_page is not None:
                self.on_list_page(self, read, offset)
            return _ok(result)
        raise AssertionError(f"unexpected Orca call: {argv}")



class _StopVerbBase(unittest.TestCase):
    """Shared stop-verb fixture without test_* methods."""

    REPO = "example/synth-repo"
    PLAN_SHA = "a" * 64
    BASE_SHA = "b" * 40
    NODE_ID = "impl-1"
    LOCAL_DID = "ctx_synth_stop_local1"
    REMOTE_DID = "ctx_remstop01"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.state_dir = self.root / "state"
        self.config_dir = self.root / "config"
        self.home_dir = self.root / "home"
        self.tmp_dir = self.root / "tmp"
        self.repo_dir = self.root / "repo"
        for directory in (self.state_dir, self.config_dir, self.home_dir, self.tmp_dir, self.repo_dir):
            directory.mkdir(parents=True, exist_ok=True)

        self._saved_env = {
            key: os.environ.get(key)
            for key in ("HOME", "TMPDIR", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR", "ORCA_CLI_COMMAND", "ORCA_ENVIRONMENT")
        }
        os.environ["HOME"] = str(self.home_dir)
        os.environ["TMPDIR"] = str(self.tmp_dir)
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        os.environ.pop("WORKRO_STATE_DIR", None)
        os.environ.pop("ORCA_CLI_COMMAND", None)
        os.environ.pop("ORCA_ENVIRONMENT", None)

        self._write_configs()

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _write_configs(self, *, orca_block: dict | None = None, orca_cmd: str = "orca") -> None:
        limits = {
            "freshness_s": {"value": 600, "source": "synthetic"},
            "local_workers": {"value": [2, 3], "source": "synthetic"},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            "external_procs": {"value": 12, "source": "synthetic"},
        }
        local_exec: dict = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: f"https://github.com/{self.REPO}.git"},
            "repo_selectors": {self.REPO: "id:proj_synth_0001"},
            "entries": {"orca_cmd": orca_cmd, "git_cmd": "git"},
        }
        if orca_block is not None:
            local_exec["orca"] = orca_block
        (self.config_dir / "limits.json").write_text(json.dumps(limits), encoding="utf-8")
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")

    def _remote_orca_block(self, *, enabled: bool = True, command: str = "orca-rem", environment: str = "remote-a-env") -> dict:
        return {
            "enabled": enabled,
            "command": command,
            "environment": environment,
            "repo_selector": "name:synth-repo",
            "agents": ["codex", "grok"],
            "worker_identity": {"name": "Synth Bot", "email": mail_address("synth-bot", "example.invalid")},
            "poll_interval_s": 5.0,
            "timeouts": {"submit_s": 30, "poll_s": 10, "collect_s": 60, "release_s": 15},
        }

    def _invoke(self, *args: str, runner=None, prepend_state_dir: bool = True):
        out, err = io.StringIO(), io.StringIO()
        argv = (["--state-dir", str(self.state_dir), *args] if prepend_state_dir else list(args))
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv, runner=runner)
        rows = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return code, rows, err.getvalue()

    def _ledger_bytes(self) -> bytes:
        path = self.state_dir / "ledger.jsonl"
        return path.read_bytes() if path.exists() else b""

    def _intake_plan_claim(self, node_id: str, *, kind: str = "implement", writer_id: str | None = None) -> tuple[int, int]:
        handover_path = self.root / f"{node_id}-handover.json"
        if kind == "review":
            assert writer_id is not None
            handover = {
                "item_ref": node_id,
                "repo": self.REPO,
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "risk_tier": "small",
                "handed_at": "2026-12-18T00:00:00Z",
                "kind": "review",
                "base_sha": self.BASE_SHA,
                "writer_node": {
                    "id": writer_id,
                    "type": "implement",
                    "risk": "small",
                    "actual_family": "openai",
                    "mainline": writer_id,
                },
            }
        else:
            handover = {
                "item_ref": node_id,
                "repo": self.REPO,
                "acceptance": ["checks pass"],
                "data_level": "normal",
                "risk_tier": "small",
                "handed_at": "2026-12-18T00:00:00Z",
                "kind": kind,
                "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
                "base_sha": self.BASE_SHA,
                "owned_files": [f"src/{node_id}.py"],
            }
        handover_path.write_text(json.dumps(handover), encoding="utf-8")
        self.assertEqual(self._invoke("intake-handover", str(handover_path))[0], 0)
        self.assertEqual(self._invoke("plan", node_id)[0], 0)
        code, rows, err = self._invoke("next")
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["node"], node_id)
        return int(rows[0]["attempt"]), int(rows[0]["fence"])

    def _setup_open_local_submit(self, *, node_id: str = NODE_ID, dispatch_id: str = LOCAL_DID) -> tuple[int, int]:
        attempt, fence = self._intake_plan_claim(node_id)
        ledger.Ledger(str(self.state_dir)).append_many([
            {
                "type": "route",
                "node": node_id,
                "graph": node_id,
                "feature": node_id,
                "node_type": "implement",
                "placement": "local",
                "lane": "local_orca_worker",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": attempt,
                "fence": fence,
                "timestamp": 1700000000.0,
            },
            {
                "type": "submit",
                "status": "submitted",
                "state": "submitted",
                "node": node_id,
                "graph": node_id,
                "feature": node_id,
                "node_type": "implement",
                "placement": "local",
                "lane": "local_orca_worker",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": attempt,
                "fence": fence,
                "sample_ref": dispatch_id,
                "repo": self.REPO,
                "sha": self.BASE_SHA,
                "timestamp": 1700000001.0,
            },
        ])
        ok, err = host_reservations.reserve(
            "local",
            "local",
            f"tok-{node_id}-{attempt}",
            1,
            self.state_dir,
            cap=3,
            config_dir=self.config_dir,
            now=1700000002.0,
            node_id=node_id,
            task_id=node_id,
            attempt_id=attempt,
            dispatch_id=dispatch_id,
            deadline_utc="2026-12-18T00:01:00Z",
        )
        self.assertTrue(ok, err)
        return attempt, fence

    def _setup_open_remote_a_submit(
        self,
        *,
        node_id: str = "remote-1",
        dispatch_id: str = REMOTE_DID,
        env_name: str = "remote-a-env",
        submit_reason: str | None = None,
        agent: str = "codex",
        kind: str = "implement",
        writer_id: str | None = None,
    ) -> tuple[int, int]:
        self._write_configs(orca_block=self._remote_orca_block(environment=env_name))
        attempt, fence = self._intake_plan_claim(node_id, kind=kind, writer_id=writer_id)
        if submit_reason is None:
            submit_reason = orca_remote.format_environment_binding(env_name, attempt_id=attempt)
        ledger.Ledger(str(self.state_dir)).append_many([
            {
                "type": "route",
                "node": node_id,
                "graph": node_id,
                "feature": node_id,
                "node_type": kind,
                "placement": "remote-a",
                "lane": f"{agent}-remote",
                "agent": agent,
                "model": "gpt-5.4" if agent == "codex" else "grok-4",
                "effort": "high",
                "account": "acct-r1",
                "family": "openai" if agent == "codex" else "xai",
                "attempt": attempt,
                "fence": fence,
                "timestamp": 1700000000.0,
            },
            {
                "type": "submit",
                "status": "submitted",
                "state": "submitted",
                "node": node_id,
                "graph": node_id,
                "feature": node_id,
                "node_type": kind,
                "placement": "remote-a",
                "lane": f"{agent}-remote",
                "agent": agent,
                "model": "gpt-5.4" if agent == "codex" else "grok-4",
                "effort": "high",
                "account": "acct-r1",
                "family": "openai" if agent == "codex" else "xai",
                "attempt": attempt,
                "fence": fence,
                "sample_ref": dispatch_id,
                "branch": remote_dispatch._orca_review_branch(node_id, attempt) if kind == "review" else f"workro/{node_id}",
                "repo": self.REPO,
                "sha": self.BASE_SHA,
                **({"commit": TIP_SHA} if kind == "review" else {}),
                "reason": submit_reason,
                "timestamp": 1700000001.0,
            },
        ])
        return attempt, fence



class _StopSuccessorCase(_StopVerbBase):
    REMOTE_DID = "ctx_remsucc01"
    NODE = "remote-1"
    ENV = "remote-a-env"
    HOST = "remote-box"

    def _open_remote(self) -> ScenarioOrca:
        self._setup_open_remote_a_submit(node_id=self.NODE, dispatch_id=self.REMOTE_DID, env_name=self.ENV)
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text(encoding="utf-8"))
        limits["hosts"] = {self.HOST: {"placements": ["remote-a"], "max_total": 2, "max_heavy": 1}}
        limits_path.write_text(json.dumps(limits), encoding="utf-8")
        host_reservations.register_state_dir(str(self.state_dir), config_dir=self.config_dir)
        self.assertEqual(self._seats(), 1)
        return ScenarioOrca(self.REMOTE_DID)

    def _seats(self) -> int:
        code, rows, err = self._invoke("occupancy", "show", "--config-dir", str(self.config_dir), prepend_state_dir=False)
        self.assertEqual(code, 0, (rows, err))
        return rows[0]["hosts"][self.HOST]["total"]

    def _events(self, kind: str) -> list:
        return [ev for ev in ledger.Ledger(str(self.state_dir)).read_events()
                if ev.get("node") == self.NODE and ev.get("type") == kind]

    def _stop(self, orca: ScenarioOrca):
        return self._invoke("stop", self.NODE, "--reason", "operator stop synth", runner=orca)

    def _release(self, orca: ScenarioOrca):
        return self._invoke("release", self.NODE, "--reason", "operator checked", "--verify-stopped", runner=orca)

    def _assert_unconfirmed(self, code, rows, reason: str) -> None:
        receipts = self._events("receipt")
        self.assertEqual([(ev["state"], ev["status"], ev["reason"]) for ev in receipts],
                         [("writer_unconfirmed", "failed", reason)])
        self.assertEqual(self._events("worker_release"), [])
        self.assertEqual(self._events("release"), [])
        self.assertEqual((code, rows[0]), (1, {"stopped": False, "node": self.NODE,
                                               "dispatch_id": self.REMOTE_DID, "reason": reason}))
        self.assertEqual(self._seats(), 1)
        self.assertEqual(dispatch.count_inflight_dispatches(ledger.Ledger(str(self.state_dir)).read_events()), 1)

    def _assert_confirmed_release(self) -> None:
        receipts = self._events("receipt")
        self.assertEqual((receipts[-1]["state"], receipts[-1]["reason"]), ("failed", "operator_stopped"))
        self.assertEqual([ev["status"] for ev in self._events("worker_release")], ["stopped_and_released"])
        self.assertEqual([ev["status"] for ev in self._events("release")], ["attempt_failed"])
        self.assertEqual(self._seats(), 0)
        self.assertEqual(dispatch.count_inflight_dispatches(ledger.Ledger(str(self.state_dir)).read_events()), 0)

