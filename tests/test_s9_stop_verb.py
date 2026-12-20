"""Issue 329 part 2: operator `workro stop` verb and driver review-seat reassignment."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests._helpers_cli_run import write_exec as _write_exec
from tests.synthetic_shapes import mail_address
from tests.test_s9_review_leg_deadline import (
    DIFF_SHA_1,
    _VIRTUAL_CLOCK_WRAPPER,
)
from tests.test_workro_run import PROJ_ID, REPO_KEY, TIP_SHA, _WorkroRunDriverBase
from workro import accept_policy, cli, dispatch, exec_local, host_reservations, ledger, orca_probe, orca_remote, remote_dispatch


def clean_stop_calls(*args):
    # Imported here: tests.test_s9_stop_successor imports this module.
    from tests.test_s9_stop_successor import clean_stop_calls as _calls
    return _calls(*args)


FAKE_ORCA_STOP_TEMPLATE = '''#!{python}
# Synthetic orca_probe test stub for Issue 329 part 2.
import fcntl, json, os, subprocess, sys
from pathlib import Path

state_path = Path({state_file!r})
log_path = Path({log_file!r})
lock_path = state_path.with_suffix(".lock")

def _log(argv):
    with log_path.with_suffix(".lock").open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(argv) + "\\n")
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

def _read_cfg():
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

def _mutate_cfg(fn):
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            doc = json.loads(state_path.read_text(encoding="utf-8"))
            res = fn(doc)
            tmp = state_path.with_name(f"{{state_path.name}}.{{os.getpid()}}.tmp")
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            tmp.replace(state_path)
            return res
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

args = sys.argv[1:]
_log(args)

if args[:3] == ["orchestration", "worker-start", "--help"]:
    cfg = _read_cfg()
    print(cfg["help_text"])
    raise SystemExit(0)

if args[:2] == ["repo", "list"]:
    cfg = _read_cfg()
    print(json.dumps({{
        "id": "req_1",
        "ok": True,
        "result": {{"repos": [{{"id": cfg["proj_id"], "path": cfg["orca_repo_path"]}}], "repoIconIds": {{}}}},
    }}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"] and "--environment" not in args:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{
        "dispatchId": did, "taskId": "task_synth_" + did, "runId": "run_synth_origin",
        "state": "stopped", "terminal": "term_synth_" + did,
    }}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "task-update"]:
    print(json.dumps({{"ok": True, "result": {{"id": args[args.index("--id") + 1], "status": "failed"}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "task-list"]:
    cfg = _read_cfg()
    rows = [{{"id": "task_synth_" + did, "status": "failed"}} for did in cfg.get("worker_modes", {{}})]
    print(json.dumps({{"ok": True, "result": rows}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-list"]:
    cfg = _read_cfg()
    rows = [
        {{"dispatchId": did, "taskId": "task_synth_" + did, "runId": "run_synth_origin",
          "agentTerminalHandle": "term_synth_" + did, "terminalState": "released",
          "resource": {{"worktreeId": "wt_synth_" + did}}}}
        for did, mode in cfg.get("worker_modes", {{}}).items() if mode == "stopped"
    ]
    print(json.dumps({{"ok": True, "result": {{"workers": rows}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    trigger = _mutate_cfg(lambda doc: doc.get("operator_stop_triggers", {{}}).pop(did, None))
    if trigger is not None:
        stop_env = dict(os.environ)
        stop_env["PYTHONPATH"] = {src_dir!r}
        stop_cmd = [
            sys.executable, "-B", "-m", "workro.cli",
            "--state-dir", trigger["state_dir"],
            "stop", trigger["node_id"],
            "--reason", trigger["reason"],
            "--config-dir", trigger["config_dir"],
        ]
        sp = subprocess.run(stop_cmd, env=stop_env, text=True, capture_output=True, check=False)
        if sp.returncode != 0:
            print(f"operator stop trigger failed (rc={{sp.returncode}}): {{sp.stdout}} {{sp.stderr}}", file=sys.stderr)
            raise SystemExit(99)
    cfg = _read_cfg()
    mode = cfg.get("worker_modes", {{}}).get(did, "succeeded")
    st = "running" if mode == "hang" else mode
    tid = cfg.get("tasks", {{}}).get(did, "task_synth_1")
    result = {{"dispatchId": did, "taskId": tid, "runId": "run_synth_1", "state": st}}
    if st == "stopped":
        result["stage"] = "process_stopped"
        result["liveness"] = "exited"
        result["terminalState"] = "released"
        result["waitingOnHuman"] = "unknown"
    print(json.dumps({{"ok": True, "result": result}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-stop"]:
    did = args[args.index("--dispatch") + 1]
    def _mark_stopped(doc):
        if doc.get("stop_fail_dids") and did in doc["stop_fail_dids"]:
            return False
        doc.setdefault("worker_modes", {{}})[did] = "stopped"
        return True
    if not _mutate_cfg(_mark_stopped):
        print("stop failed", file=sys.stderr)
        raise SystemExit(2)
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "stopped": True}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-release"]:
    did = args[args.index("--dispatch") + 1]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "released": True}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "inbox"]:
    cfg = _read_cfg()
    msgs = []
    for did, payload in cfg.get("inbox_payloads", {{}}).items():
        msgs.append({{"type": "worker_done", "payload": json.dumps(payload)}})
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)

print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''


FAKE_WORKRO_STOP_TEMPLATE = '''#!{python}
import fcntl, json, os, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import cli, dispatch, exec_local, ledger, remote_dispatch, schema

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
log = Path({log_file!r})

raw_args = sys.argv[1:]
args = list(raw_args)
state_dir = None
if len(args) >= 2 and args[0] == "--state-dir":
    state_dir = args[1]
    args = args[2:]

cmd = args[0] if args else ""
with log.with_suffix(".lock").open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    try:
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps([cmd, *args[1:]]) + "\\n")
    finally:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

if cmd == "stop":
    raise SystemExit(cli.main(raw_args))

db_path = Path(state_dir) / "stub-db.json"
db_path.parent.mkdir(parents=True, exist_ok=True)
db_lock = db_path.with_suffix(".lock").open("w")
fcntl.flock(db_lock, fcntl.LOCK_EX)
db = (
    json.loads(db_path.read_text(encoding="utf-8"))
    if db_path.exists()
    else {{"handovers": {{}}, "attempts": {{}}, "fences": {{}}, "max_fence": 0, "routed": {{}}, "specs": {{}}, "dispatches": {{}}}}
)

def save_db():
    db_path.write_text(json.dumps(db), encoding="utf-8")

history = ledger.Ledger(state_dir)

def read_events():
    return history.read_events()

def update_orca_cfg(mutator):
    orca_path = Path({orca_state_file!r})
    with orca_path.with_suffix(".lock").open("a+", encoding="utf-8") as olfh:
        fcntl.flock(olfh.fileno(), fcntl.LOCK_EX)
        try:
            orca_cfg = json.loads(orca_path.read_text(encoding="utf-8"))
            mutator(orca_cfg)
            tmp = orca_path.with_name(f"{{orca_path.name}}.{{os.getpid()}}.tmp")
            tmp.write_text(json.dumps(orca_cfg), encoding="utf-8")
            tmp.replace(orca_path)
        finally:
            fcntl.flock(olfh.fileno(), fcntl.LOCK_UN)

def live_sibling_families(events, nid, writer_id):
    fams = set()
    for other, ho in db["handovers"].items():
        if other == nid or ho.get("kind") != "review":
            continue
        if (ho.get("writer_node") or {{}}).get("id") != writer_id:
            continue
        ci = dispatch.latest_scheduler_claim_index(events, other)
        tail = events[ci + 1:] if ci >= 0 else events
        node_tail = [e for e in tail if e.get("node") == other]
        if any(e.get("type") == "reject" for e in node_tail):
            continue
        rec = next((e for e in reversed(node_tail) if e.get("type") == "receipt"), None)
        if rec and rec.get("status") != "completed":
            continue
        rt = next((e for e in reversed(node_tail) if e.get("type") == "route"), None)
        if rt and rt.get("family"):
            fams.add(rt["family"])
    return fams

if cmd == "intake-handover":
    doc = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if not schema.validate(doc, cli.HANDOVER):
        print(json.dumps({{"error": "invalid handover"}}))
        raise SystemExit(2)
    nid = doc["item_ref"]
    db["handovers"][nid] = doc
    save_db()
    ev = {{
        "type": "handover",
        "node": nid,
        "repo": doc["repo"],
        "node_type": doc["kind"],
        "timestamp": doc["handed_at"],
        "graph": json.dumps(doc, ensure_ascii=True, separators=(",", ":")),
        "acceptance": doc["acceptance"],
        "data_level": doc["data_level"],
    }}
    if "risk_tier" in doc:
        ev["risk"] = doc["risk_tier"]
    history.append(ev)
    print(json.dumps({{"accepted": True, "handover_id": nid}}))
elif cmd == "plan":
    nid = args[1]
    ho = db["handovers"][nid]
    ev = {{"type": "graph_accepted", "node": nid, "graph": nid, "timestamp": 1_800_000_002.0}}
    if ho["kind"] == "review" and isinstance(ho.get("writer_node"), dict):
        ev.update(
            writer_node_id=ho["writer_node"]["id"],
            family=ho["writer_node"].get("actual_family", "openai"),
            data_level=ho["data_level"],
            risk=ho.get("risk_tier", "high"),
        )
    history.append(ev)
    print(json.dumps({{"accepted": True, "nodes": [nid]}}))
elif cmd == "next":
    nid = os.environ.get("WORKRO_NEXT_NODE")
    att = db["attempts"].get(nid, 0) + 1
    db["attempts"][nid] = att
    db["max_fence"] = db.get("max_fence", 0) + 1
    fence = db["max_fence"]
    db["fences"][nid] = fence
    save_db()
    history.append({{"type": "claim", "node": nid, "attempt": att, "fence": fence, "status": "claimed", "timestamp": 1_800_000_003.0}})
    print(json.dumps({{"claimable": True, "node": nid, "attempt": att, "fence": fence}}))
elif cmd == "route":
    nid = args[1]
    ho = db["handovers"][nid]
    att = db["attempts"][nid]
    fence = db["fences"][nid]
    events = read_events()
    if ho["kind"] != "review":
        lane = cfg.get("impl_lane", "local_impl_openai")
        placement = cfg.get("impl_placement", "local")
        family = cfg.get("impl_family", "openai")
        model = cfg.get("impl_model", "gpt-5.4")
        agent = "agy"
        sub_reason = None
    else:
        excluded_lanes = dispatch.failed_lanes(events, nid, att, fence=fence)
        writer_id = (ho.get("writer_node") or {{}}).get("id")
        excluded_families = set()
        if (ho.get("writer_node") or {{}}).get("actual_family"):
            excluded_families.add(ho["writer_node"]["actual_family"])
        excluded_families.update(live_sibling_families(events, nid, writer_id))
        candidates = cfg.get("review_lanes", [
            {{"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"}},
            {{"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"}},
            {{"lane": "local_rev_xai_1", "placement": "local", "family": "xai", "model": "grok-4"}},
        ])
        role = ho.get("review_role")
        chosen = next(
            (c for c in candidates if c["lane"] not in excluded_lanes and c["family"] not in excluded_families
             and role not in c.get("exclude_roles", ())),
            None,
        )
        if chosen is None:
            reason = "all_lanes_failed" if excluded_lanes else "no_legal_candidate"
            print(json.dumps({{"routed": False, "reason": reason}}))
            raise SystemExit(1)
        lane, placement, family, model = chosen["lane"], chosen["placement"], chosen["family"], chosen["model"]
        agent = chosen.get("agent", "agy")
        sub_reason = chosen.get("submit_reason")
    db["routed"][nid] = {{"lane": lane, "placement": placement, "family": family, "model": model, "agent": agent, "submit_reason": sub_reason}}
    save_db()
    history.append({{
        "type": "route", "node": nid, "attempt": att, "fence": fence,
        "lane": lane, "placement": placement, "family": family,
        "agent": agent, "model": model, "effort": "high", "account": "acct-synth",
        "timestamp": 1_800_000_004.0,
    }})
    print(json.dumps({{
        "routed": True,
        "decision": {{"placement": placement, "family": family, "agent": agent, "model": model, "lane_id": lane}},
    }}))
elif cmd == "dispatch":
    nid = args[1]
    spec_file = args[args.index("--spec-file") + 1]
    db["specs"][nid] = Path(spec_file).read_text(encoding="utf-8")
    ho = db["handovers"][nid]
    rt = db["routed"][nid]
    att = db["attempts"][nid]
    fence = db["fences"][nid]
    is_rev = ho["kind"] == "review"
    role = ho.get("review_role") or ("rev" if is_rev else "impl")
    did = cfg.get("did_by_node_attempt", {{}}).get(f"{{nid}}:a{{att}}", f"ctx_synth_{{role}}_a{{att}}")
    wt = cfg["review_wt"] if is_rev else cfg["writer_wt"]
    db["dispatches"].setdefault(nid, []).append({{
        "attempt": att, "fence": fence, "did": did, "lane": rt["lane"],
        "placement": rt["placement"], "family": rt["family"],
    }})
    save_db()
    sub_ts = cfg.get("submit_ts_by_did", {{}}).get(did, 1_800_000_005.0)
    sub_branch = remote_dispatch._orca_review_branch(nid, att) if (is_rev and rt["placement"] == "remote-a") else ("workro/" + nid)
    sub_ev_doc = {{
        "type": "submit", "node": nid, "graph": nid, "feature": nid,
        "node_type": ho["kind"], "attempt": att, "fence": fence,
        "status": "submitted", "state": "submitted", "placement": rt["placement"], "lane": rt["lane"],
        "agent": rt.get("agent", "agy"), "family": rt["family"], "model": rt["model"],
        "effort": "high", "account": "acct-synth",
        "risk": ho.get("risk_tier", "high"), "repo": ho["repo"],
        "sha": ho["base_sha"], "branch": sub_branch, "sample_ref": did,
        "timestamp": sub_ts,
        **({{"commit": cfg.get("tip_sha", {default_tip!r})}} if is_rev else {{"worktree_path": wt}}),
    }}
    if rt.get("submit_reason"):
        sub_ev_doc["reason"] = rt["submit_reason"]
    history.append(sub_ev_doc)
    if is_rev:
        mode = cfg.get("worker_modes", {{}}).get(did, "succeeded")
        if mode == "succeeded" or did in cfg.get("prewrite_verdict_dids", []):
            vp = exec_local.verdict_path_for(state_dir, nid, nid, att)
            Path(vp).parent.mkdir(parents=True, exist_ok=True)
            Path(vp).write_text(
                json.dumps({{
                    "repo": ho["repo"], "base": ho["base_sha"], "tip": cfg.get("tip_sha", {default_tip!r}),
                    "diff_sha256": cfg.get("diff_sha256", {default_diff!r}), "verdict": "approve",
                }}),
                encoding="utf-8",
            )
        if mode == "succeeded":
            def _add_done(oc):
                oc.setdefault("inbox_payloads", {{}})[did] = {{
                    "taskId": f"task_{{did}}", "dispatchId": did, "outcome": "succeeded", "reportPath": vp,
                }}
                oc.setdefault("tasks", {{}})[did] = f"task_{{did}}"
                oc.setdefault("worker_modes", {{}})[did] = "succeeded"
            update_orca_cfg(_add_done)
        else:
            def _set_mode(oc):
                oc.setdefault("tasks", {{}})[did] = f"task_{{did}}"
                oc.setdefault("worker_modes", {{}})[did] = mode
            update_orca_cfg(_set_mode)
    else:
        def _add_impl(oc):
            oc.setdefault("inbox_payloads", {{}})[did] = {{
                "taskId": f"task_{{did}}", "dispatchId": did, "outcome": "succeeded", "filesModified": ["note.txt"],
            }}
            oc.setdefault("tasks", {{}})[did] = f"task_{{did}}"
            oc.setdefault("worker_modes", {{}})[did] = "succeeded"
        update_orca_cfg(_add_impl)
    print(json.dumps({{
        "dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted",
        "dispatch_id": did, "worktree_path": wt,
    }}))
elif cmd == "report":
    nid = args[1]
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    ho = db["handovers"][nid]
    rt = db["routed"][nid]
    att = db["attempts"][nid]
    fence = db["fences"][nid]
    ev = {{
        "type": "receipt", "node": nid, "node_type": ho["kind"], "attempt": att, "fence": fence,
        "status": "completed", "state": "completed", "placement": rt["placement"], "lane": rt["lane"],
        "family": rt["family"], "model": rt["model"], "sha": ho["base_sha"], "exit_code": 0,
        "timestamp": 1_800_000_010.0,
    }}
    if rep.get("dispatchId"):
        ev["sample_ref"] = rep["dispatchId"]
    if ho["kind"] == "implement":
        ev["commit"] = cfg.get("tip_sha", {default_tip!r})
    else:
        rel_rp = f"reports/{{nid}}/attempt-{{att}}.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        dest_rp.write_bytes(Path(rep["reportPath"]).read_bytes())
        ev["report_path"] = rel_rp
    history.append(ev)
    print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "collect":
    # Delegate collect to the real workro CLI so already-stopped remote-a reviews
    # exercise cli.py's operator_stopped surfacing directly.
    db_lock.close()
    raise SystemExit(cli.main(raw_args))
elif cmd == "accept":
    nid = args[1]
    print(json.dumps({{"accepted": True, "ok": True, "node": nid}}))
elif cmd == "open-pr":
    nid = args[1]
    title = args[args.index("--title") + 1]
    base_b = args[args.index("--base") + 1] if "--base" in args else "main"
    print(json.dumps({{
        "opened": True, "ok": True, "node": nid, "title": title,
        "base_branch": base_b, "branch": "workro/" + nid,
        "pr_url": "https://github.com/org-x/repo-y/pull/91",
    }}))
else:
    print(json.dumps({{"error": "unknown cmd " + cmd}}))
    raise SystemExit(2)
'''


class StopVerbTests(unittest.TestCase):
    """Acceptance tests S1-S4 for `workro stop` and `orca_remote.build_worker_stop_argv`."""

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

    def _make_stop_and_show_runner(self, dispatch_id: str, *, stop_rc: int = 0, post_stop_state: str = "stopped"):
        from tests.test_s9_stop_successor import CleanOrcaStop

        calls: list[list[str]] = []
        state = {"current": "running"}
        clean = CleanOrcaStop()

        def _runner(argv, **kwargs):
            calls.append(list(argv))
            clean_reply = clean.reply(argv)
            if clean_reply is not None:
                return clean_reply
            if len(argv) >= 3 and argv[1] == "orchestration" and argv[2] == "worker-stop":
                if stop_rc != 0:
                    return exec_local.CommandResult(stop_rc, "", "stop rejected")
                state["current"] = post_stop_state
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": dispatch_id, "stopped": True}}), "")
            if len(argv) >= 3 and argv[1] == "orchestration" and argv[2] == "worker-show":
                st = state["current"]
                res = {"dispatchId": dispatch_id, "state": st}
                if st == "stopped":
                    res.update(stage="process_stopped", liveness="exited", terminalState="released", waitingOnHuman="unknown")
                else:
                    res.update(stage="running", liveness="live")
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": res}), "")
            raise AssertionError(f"unexpected runner argv: {argv}")

        return _runner, calls

    def test_s1_local_stop_invokes_worker_stop_verifies_and_writes_one_receipt(self) -> None:
        """S1: local `workro stop` stops the worker, verifies via verify_orca_worker_stopped, and writes one operator_stopped receipt."""
        self._setup_open_local_submit()
        runner, calls = self._make_stop_and_show_runner(self.LOCAL_DID)

        # Also prove --state-dir and --config-dir work without WORKRO_CONFIG_DIR in env.
        os.environ.pop("WORKRO_CONFIG_DIR", None)
        code, rows, err = self._invoke(
            "stop", self.NODE_ID,
            "--reason", "operator stop local",
            "--state-dir", str(self.state_dir),
            "--config-dir", str(self.config_dir),
            runner=runner,
            prepend_state_dir=False,
        )
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(
            rows[0],
            {
                "stopped": True,
                "released": True,
                "node": self.NODE_ID,
                "dispatch_id": self.LOCAL_DID,
                "reason": "operator_stopped",
            },
        )
        self.assertEqual(
            calls,
            [
                ["orca", "orchestration", "worker-stop", "--environment", "local", "--dispatch", self.LOCAL_DID],
                ["orca", "orchestration", "worker-show", "--environment", "local", "--dispatch", self.LOCAL_DID, "--json"],
                *clean_stop_calls("orca", self.LOCAL_DID, "local"),
            ],
        )

        events = ledger.Ledger(str(self.state_dir)).read_events()
        receipts = [ev for ev in events if ev.get("node") == self.NODE_ID and ev.get("type") == "receipt"]
        wrels = [ev for ev in events if ev.get("node") == self.NODE_ID and ev.get("type") == "worker_release"]
        rels = [ev for ev in events if ev.get("node") == self.NODE_ID and ev.get("type") == "release"]
        self.assertEqual(len(receipts), 1, events)
        self.assertEqual(
            (receipts[0]["state"], receipts[0]["status"], receipts[0]["reason"], receipts[0]["exit_code"], receipts[0]["sample_ref"]),
            ("failed", "failed", "operator_stopped", 1, self.LOCAL_DID),
        )
        self.assertEqual(len(wrels), 1, events)
        self.assertEqual(
            (wrels[0]["state"], wrels[0]["status"], wrels[0]["reason"], wrels[0]["sample_ref"]),
            ("stopped_and_released", "stopped_and_released", "operator stop local", self.LOCAL_DID),
        )
        self.assertEqual(len(rels), 1, events)
        self.assertEqual((rels[0]["status"], rels[0]["reason"]), ("attempt_failed", "operator stop local"))
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
        self.assertEqual(host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0), {})

    def test_s1_local_stop_overrides_orca_environment_selector(self) -> None:
        """Local stop passes --environment local so ORCA_ENVIRONMENT cannot redirect worker-stop to a paired environment."""
        self._setup_open_local_submit()
        os.environ["ORCA_ENVIRONMENT"] = "paired-synth-env"
        observed: list[tuple[str, str]] = []
        workers_by_env = {
            "local": {self.LOCAL_DID: "running"},
            "paired-synth-env": {},
        }

        from tests.test_s9_stop_successor import CleanOrcaStop

        clean = CleanOrcaStop()

        def _env_aware_runner(argv, **kwargs):
            clean_reply = clean.reply(argv)
            if clean_reply is not None:
                observed.append((argv[2], "caller"))
                return clean_reply
            env_map = kwargs.get("env") or os.environ
            if "--environment" in argv:
                target_env = argv[argv.index("--environment") + 1]
            else:
                target_env = env_map.get("ORCA_ENVIRONMENT") or "local"
            verb = argv[2]
            did = argv[argv.index("--dispatch") + 1]
            observed.append((verb, target_env))
            if verb == "worker-stop":
                if did in workers_by_env.get(target_env, {}):
                    workers_by_env[target_env][did] = "stopped"
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": did, "stopped": True}}), "")
            if verb == "worker-show":
                st = workers_by_env.get(target_env, {}).get(did, "running")
                res = {"dispatchId": did, "state": st}
                if st == "stopped":
                    res.update(stage="process_stopped", liveness="exited", terminalState="released", waitingOnHuman="unknown")
                else:
                    res.update(stage="running", liveness="live")
                return exec_local.CommandResult(0, json.dumps({"ok": True, "result": res}), "")
            raise AssertionError(f"unexpected runner argv: {argv}")

        code, rows, err = self._invoke("stop", self.NODE_ID, "--reason", "override paired env", runner=_env_aware_runner)
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(rows[0]["stopped"], True)
        self.assertEqual(rows[0]["reason"], "operator_stopped")
        self.assertEqual(observed, [("worker-stop", "local"), ("worker-show", "local"),
                                    ("worker-show", "caller"), ("task-update", "caller"), ("task-list", "caller"),
                                    ("worker-list", "caller"), ("worker-list", "caller")])
        self.assertEqual(workers_by_env["local"][self.LOCAL_DID], "stopped")

    def test_s2_remote_a_stop_uses_orca_remote_and_writes_same_receipt(self) -> None:
        """S2: remote-a `workro stop` builds argv via orca_remote, verifies stopped, and writes the same operator_stopped receipt."""
        cfg, cfg_err = orca_remote.parse_orca_remote_config(self._remote_orca_block(command="orca-rem", environment="remote-a-env"))
        self.assertIsNone(cfg_err)
        assert cfg is not None
        expected_stop_argv = orca_remote.build_worker_stop_argv(cfg, self.REMOTE_DID)
        expected_show_argv = orca_remote.build_worker_show_argv(cfg, self.REMOTE_DID)
        self.assertEqual(
            expected_stop_argv,
            ["orca-rem", "orchestration", "worker-stop", "--environment", "remote-a-env", "--dispatch", self.REMOTE_DID],
        )
        disabled_cfg, _ = orca_remote.parse_orca_remote_config(self._remote_orca_block(enabled=False))
        assert disabled_cfg is not None
        with self.assertRaises(ValueError):
            orca_remote.build_worker_stop_argv(disabled_cfg, self.REMOTE_DID)
        with self.assertRaises(ValueError):
            orca_remote.build_worker_stop_argv(cfg, "not_a_dispatch_id")

        self._setup_open_remote_a_submit(node_id="remote-1", dispatch_id=self.REMOTE_DID)
        runner, calls = self._make_stop_and_show_runner(self.REMOTE_DID)
        code, rows, err = self._invoke(
            "stop", "remote-1",
            "--reason", "operator stop remote-a",
            "--config-dir", str(self.config_dir),
            runner=runner,
        )
        self.assertEqual(code, 0, (rows, err))
        self.assertEqual(
            rows[0],
            {
                "stopped": True,
                "released": True,
                "node": "remote-1",
                "dispatch_id": self.REMOTE_DID,
                "reason": "operator_stopped",
            },
        )
        self.assertEqual(calls, [expected_stop_argv, expected_show_argv,
                                 *clean_stop_calls("orca-rem", self.REMOTE_DID, "remote-a-env")])

        events = ledger.Ledger(str(self.state_dir)).read_events()
        receipts = [ev for ev in events if ev.get("node") == "remote-1" and ev.get("type") == "receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual((receipts[0]["status"], receipts[0]["reason"], receipts[0]["sample_ref"]), ("failed", "operator_stopped", self.REMOTE_DID))
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
        self.assertFalse(remote_dispatch.has_pending_orca_release(events, "remote-1"))

        # Recorded submit environment binding overrides current config environment on both stop and show.
        self.tearDown()
        self.setUp()
        self._setup_open_remote_a_submit(
            node_id="remote-prev",
            dispatch_id="ctx_remprev02",
            env_name="remote-a-new",
            submit_reason=orca_remote.format_environment_binding("remote-a-old"),
        )
        runner_prev, calls_prev = self._make_stop_and_show_runner("ctx_remprev02")
        code_prev, rows_prev, err_prev = self._invoke(
            "stop", "remote-prev", "--reason", "stop old env", "--config-dir", str(self.config_dir), runner=runner_prev,
        )
        self.assertEqual(code_prev, 0, (rows_prev, err_prev))
        self.assertEqual(
            calls_prev,
            [
                ["orca-rem", "orchestration", "worker-stop", "--environment", "remote-a-old", "--dispatch", "ctx_remprev02"],
                ["orca-rem", "orchestration", "worker-show", "--environment", "remote-a-old", "--dispatch", "ctx_remprev02", "--json"],
                *clean_stop_calls("orca-rem", "ctx_remprev02", "remote-a-old"),
            ],
        )

    def test_s2_remote_stop_refuses_legacy_environment_binding_before_orca(self) -> None:
        self._setup_open_remote_a_submit(
            env_name="remote-a-old", submit_reason="orca_env_sha256:" + "a" * 64,
        )
        self._write_configs(orca_block=self._remote_orca_block(environment="remote-a-new"))
        before = self._ledger_bytes()
        # The new environment would also accept this dispatch ID.
        runner, calls = self._make_stop_and_show_runner(self.REMOTE_DID)
        code, rows, err = self._invoke("stop", "remote-1", "--reason", "stop worker", runner=runner)
        self.assertEqual(calls, [])
        self.assertEqual(
            (code, rows[0]["stopped"], rows[0]["reason"]),
            (1, False, "missing_recorded_orca_environment"), err,
        )
        self.assertEqual(self._ledger_bytes(), before)
        self.assertEqual(dispatch.count_inflight_dispatches(ledger.Ledger(str(self.state_dir)).read_events()), 1)

    def _check_remote_release_recovery(self, *, with_receipt: bool) -> None:
        self._setup_open_remote_a_submit()
        history = ledger.Ledger(str(self.state_dir))
        submit = history.read_events()[-1]
        if with_receipt:
            history.append({
                **submit, "type": "receipt", "state": "failed", "status": "failed",
                "reason": "orca_worker_dead", "exit_code": 1, "timestamp": 1700000002.0,
            })
        history.append({
            **submit, "type": "worker_release", "state": "released", "status": "released",
            "reason": "released" if with_receipt else "orca_worker_dead", "timestamp": 1700000003.0,
        })
        runner, calls = self._make_stop_and_show_runner(self.REMOTE_DID)
        code, rows, err = self._invoke("stop", "remote-1", "--reason", "interrupted release", runner=runner)
        self.assertEqual(calls, [])
        self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "no_inflight_submit"), err)
        self.assertTrue(rows[0]["recovered"])
        events = history.read_events()
        self.assertEqual(sum(ev["type"] == "worker_release" for ev in events), 1)
        self.assertEqual(
            [(ev["type"], ev["status"], ev["reason"]) for ev in events if ev["type"] in ("receipt", "release")],
            [("receipt", "failed", "orca_worker_dead"), ("release", "attempt_failed", "orca_worker_dead")],
        )
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)
        before_retry = self._ledger_bytes()
        self.assertEqual(self._invoke("stop", "remote-1", "--reason", "retry", runner=runner)[0], 1)
        self.assertEqual(calls, [])
        self.assertEqual(self._ledger_bytes(), before_retry)

    def test_s2_remote_stop_recovers_confirmed_release_without_receipt(self) -> None:
        self._check_remote_release_recovery(with_receipt=False)

    def test_s2_remote_stop_recovers_confirmed_release_with_receipt(self) -> None:
        self._check_remote_release_recovery(with_receipt=True)

    def test_s3_second_stop_is_idempotent_reports_already_stopped_and_writes_nothing(self) -> None:
        """S3: second stop on an already operator_stopped node reports already_stopped, invokes no runner, and writes nothing."""
        self._setup_open_local_submit()
        runner, _ = self._make_stop_and_show_runner(self.LOCAL_DID)
        code1, rows1, err1 = self._invoke("stop", self.NODE_ID, "--reason", "first stop", runner=runner)
        self.assertEqual(code1, 0, (rows1, err1))
        before = self._ledger_bytes()

        forbid_calls: list[list[str]] = []

        def _forbid_runner(argv, **kwargs):
            forbid_calls.append(list(argv))
            raise AssertionError(f"runner must not be called on idempotent stop: {argv}")

        code2, rows2, err2 = self._invoke("stop", self.NODE_ID, "--reason", "second stop", runner=_forbid_runner)
        self.assertEqual(code2, 0, (rows2, err2))
        self.assertEqual(rows2[0]["stopped"], True)
        self.assertEqual(rows2[0]["already_stopped"], True)
        self.assertEqual(rows2[0]["node"], self.NODE_ID)
        self.assertEqual(rows2[0]["reason"], "already_stopped")
        self.assertEqual(rows2[0]["dispatch_id"], self.LOCAL_DID)
        self.assertEqual(forbid_calls, [])
        self.assertEqual(self._ledger_bytes(), before)

    def test_s4_refusals_write_nothing(self) -> None:
        """S4: each refusal condition fails closed, returns a named reason, and leaves the ledger byte-for-byte unchanged."""
        forbid_calls: list[list[str]] = []

        def _forbid_runner(argv, **kwargs):
            forbid_calls.append(list(argv))
            raise AssertionError(f"runner must not be invoked on pre-stop refusal: {argv}")

        # 1. No in-flight submit (claimed but never submitted) + unknown node.
        with self.subTest("no_inflight_submit"):
            self._intake_plan_claim("unsubmitted-1")
            before = self._ledger_bytes()
            code, rows, _ = self._invoke("stop", "unsubmitted-1", "--reason", "no submit", runner=_forbid_runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "no_inflight_submit"))
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(forbid_calls, [])

            code_u, rows_u, _ = self._invoke("stop", "missing-node", "--reason", "unknown", runner=_forbid_runner)
            self.assertEqual((code_u, rows_u[0]["stopped"], rows_u[0]["reason"]), (1, False, "unknown_node"))
            self.assertEqual(self._ledger_bytes(), before)

        # 2. More than one in-flight submit.
        with self.subTest("multiple_inflight_submits"):
            self.tearDown()
            self.setUp()
            attempt, fence = self._setup_open_local_submit(node_id="dup-1", dispatch_id="ctx_dup_a")
            ledger.Ledger(str(self.state_dir)).append({
                "type": "submit",
                "status": "submitted",
                "state": "submitted",
                "node": "dup-1",
                "graph": "dup-1",
                "feature": "dup-1",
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
                "sample_ref": "ctx_dup_b",
                "repo": self.REPO,
                "sha": self.BASE_SHA,
                "timestamp": 1700000003.0,
            })
            before = self._ledger_bytes()
            code, rows, _ = self._invoke("stop", "dup-1", "--reason", "duplicate submits", runner=_forbid_runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "multiple_inflight_submits"))
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(forbid_calls, [])

        # 3. Unresolved write-ahead (both without submit and alongside an open submit).
        with self.subTest("unresolved_write_ahead"):
            self.tearDown()
            self.setUp()
            attempt, fence = self._intake_plan_claim("wa-1")
            ledger.Ledger(str(self.state_dir)).append({
                "type": "claim",
                "status": "write_ahead",
                "state": "write_ahead",
                "node": "wa-1",
                "graph": "wa-1",
                "feature": "wa-1",
                "node_type": "implement",
                "placement": "local",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": attempt,
                "fence": fence,
                "repo": self.REPO,
                "sha": self.BASE_SHA,
                "timestamp": 1700000001.0,
            })
            before = self._ledger_bytes()
            code, rows, _ = self._invoke("stop", "wa-1", "--reason", "write ahead", runner=_forbid_runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "unresolved_write_ahead"))
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(forbid_calls, [])

        # 4. Unsupported placements (claude_cloud, vm_pro, local_non_repo, non-Orca remote-a) and unconfigured remote-a.
        for label, placement, agent, expected_reason in (
            ("claude_cloud", "claude_cloud", "claude", "unsupported_placement"),
            ("vm_pro", "vm_pro", "vm", "unsupported_placement"),
            ("local_non_repo", "local_non_repo", "codex", "unsupported_placement"),
            ("remote_a_agy", "remote-a", "agy", "unsupported_placement"),
        ):
            with self.subTest(placement=label):
                self.tearDown()
                self.setUp()
                nid = f"pl-{label}"
                attempt, fence = self._intake_plan_claim(nid)
                ledger.Ledger(str(self.state_dir)).append({
                    "type": "submit",
                    "status": "submitted",
                    "state": "submitted",
                    "node": nid,
                    "graph": nid,
                    "feature": nid,
                    "node_type": "implement",
                    "placement": placement,
                    "lane": f"lane-{label}",
                    "agent": agent,
                    "model": "claude-opus-4-6",
                    "effort": "high",
                    "account": "acct-c1",
                    "family": "anthropic",
                    "attempt": attempt,
                    "fence": fence,
                    "sample_ref": "ctx_unstoppable01",
                    "repo": self.REPO,
                    "sha": self.BASE_SHA,
                    "timestamp": 1700000001.0,
                })
                before = self._ledger_bytes()
                code, rows, _ = self._invoke("stop", nid, "--reason", "cannot stop", runner=_forbid_runner)
                self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, expected_reason))
                self.assertEqual(self._ledger_bytes(), before)
                self.assertEqual(forbid_calls, [])

        with self.subTest("remote_a_unconfigured"):
            self.tearDown()
            self.setUp()
            attempt, fence = self._setup_open_remote_a_submit(node_id="rem-off", dispatch_id="ctx_remoff01")
            del attempt, fence
            self._write_configs(orca_block=self._remote_orca_block(enabled=False))
            before = self._ledger_bytes()
            code, rows, _ = self._invoke("stop", "rem-off", "--reason", "disabled orca", runner=_forbid_runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "remote_a_orca_unconfigured"))
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(forbid_calls, [])

        # 5. Stop not verified (worker-show still running) & worker-stop command failure & blank reason.
        with self.subTest("stop_not_verified_still_running"):
            self.tearDown()
            self.setUp()
            self._setup_open_local_submit()
            before = self._ledger_bytes()
            runner, calls = self._make_stop_and_show_runner(self.LOCAL_DID, stop_rc=0, post_stop_state="running")
            code, rows, _ = self._invoke("stop", self.NODE_ID, "--reason", "still alive", runner=runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "stop_not_verified"))
            self.assertEqual(len(calls), 2)
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(
                host_reservations.counts("local", config_dir=self.config_dir, now=1700010000.0),
                {"local": {"local": 1}},
            )

        with self.subTest("worker_stop_nonzero_writes_nothing"):
            self.tearDown()
            self.setUp()
            self._setup_open_local_submit()
            before = self._ledger_bytes()
            runner, calls = self._make_stop_and_show_runner(self.LOCAL_DID, stop_rc=2)
            code, rows, _ = self._invoke("stop", self.NODE_ID, "--reason", "stop fails", runner=runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "worker_stop_failed"))
            self.assertEqual(len(calls), 1)
            self.assertEqual(self._ledger_bytes(), before)

        with self.subTest("blank_reason_writes_nothing_and_skips_stop"):
            self.tearDown()
            self.setUp()
            self._setup_open_local_submit()
            before = self._ledger_bytes()
            code, rows, _ = self._invoke("stop", self.NODE_ID, "--reason", "   ", runner=_forbid_runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (2, False, "stop_reason_required"))
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(forbid_calls, [])

        with self.subTest("refusal_does_not_reconcile_unrelated_released_remote_a_node"):
            self.tearDown()
            self.setUp()
            rem_att, rem_fence = self._setup_open_remote_a_submit(
                node_id="remote-unsettled-1",
                dispatch_id="ctx_remunsettled1",
            )
            self._intake_plan_claim("unsubmitted-other")
            ledger.Ledger(str(self.state_dir)).append({
                "type": "worker_release",
                "status": "released",
                "state": "released",
                "node": "remote-unsettled-1",
                "graph": "remote-unsettled-1",
                "feature": "remote-unsettled-1",
                "node_type": "implement",
                "placement": "remote-a",
                "lane": "codex-remote",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-r1",
                "family": "openai",
                "attempt": rem_att,
                "fence": rem_fence,
                "sample_ref": "ctx_remunsettled1",
                "branch": "workro/remote-unsettled-1",
                "repo": self.REPO,
                "sha": self.BASE_SHA,
                "reason": "orca_worker_dead",
                "timestamp": 1700000005.0,
            })
            self.assertTrue(
                remote_dispatch._collect_unsettled_released_orca_events(ledger.Ledger(str(self.state_dir)).read_events()),
                "precondition: unrelated remote-a node must have an unsettled worker_release before workro stop",
            )
            before = self._ledger_bytes()
            code, rows, _ = self._invoke("stop", "unsubmitted-other", "--reason", "unrelated node", runner=_forbid_runner)
            self.assertEqual((code, rows[0]["stopped"], rows[0]["reason"]), (1, False, "no_inflight_submit"))
            self.assertEqual(self._ledger_bytes(), before)
            self.assertEqual(forbid_calls, [])

    def test_collect_surfaces_operator_stopped_only_for_stopped_review_nodes(self) -> None:
        """`workro collect` surfaces operator_stopped for a stopped remote-a review node, keeping already_collected for implement nodes."""
        # Complete an implement node so a review node can be planned against it.
        w_att, w_fence = self._intake_plan_claim("writer-1")
        ledger.Ledger(str(self.state_dir)).append_many([
            {
                "type": "route", "node": "writer-1", "attempt": w_att, "fence": w_fence,
                "placement": "local", "lane": "local_orca_worker", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "timestamp": 1700000000.0,
            },
            {
                "type": "submit", "status": "submitted", "state": "submitted",
                "node": "writer-1", "graph": "writer-1", "feature": "writer-1", "node_type": "implement",
                "placement": "local", "lane": "local_orca_worker", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "attempt": w_att, "fence": w_fence, "sample_ref": "ctx_writer1",
                "repo": self.REPO, "sha": self.BASE_SHA, "timestamp": 1700000001.0,
            },
            {
                "type": "receipt", "status": "completed", "state": "completed",
                "node": "writer-1", "graph": "writer-1", "feature": "writer-1", "node_type": "implement",
                "placement": "local", "lane": "local_orca_worker", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "attempt": w_att, "fence": w_fence, "sample_ref": "ctx_writer1",
                "repo": self.REPO, "sha": self.BASE_SHA, "commit": TIP_SHA, "exit_code": 0,
                "timestamp": 1700000002.0,
            },
        ])

        # 1. Stopped remote-a review node -> collect reports status="failed", reason="operator_stopped".
        self._setup_open_remote_a_submit(
            node_id="rev-rem-1", dispatch_id="ctx_remrev01", agent="grok", kind="review", writer_id="writer-1",
        )
        runner_rev, _ = self._make_stop_and_show_runner("ctx_remrev01")
        stop_rc, stop_rows, stop_err = self._invoke("stop", "rev-rem-1", "--reason", "operator stop rev", runner=runner_rev)
        self.assertEqual(stop_rc, 0, (stop_rows, stop_err))

        col_rc, col_rows, _ = self._invoke("collect", "rev-rem-1")
        self.assertEqual(col_rc, 1)
        self.assertEqual((col_rows[0]["status"], col_rows[0]["reason"], col_rows[0]["collected"]), ("failed", "operator_stopped", False))

        # 2. Stopped remote-a implement node -> collect keeps already_collected.
        self._setup_open_remote_a_submit(node_id="impl-rem-1", dispatch_id="ctx_remimpl01", agent="codex", kind="implement")
        runner_impl, _ = self._make_stop_and_show_runner("ctx_remimpl01")
        stop_rc2, stop_rows2, stop_err2 = self._invoke("stop", "impl-rem-1", "--reason", "operator stop impl", runner=runner_impl)
        self.assertEqual(stop_rc2, 0, (stop_rows2, stop_err2))

        col_rc2, col_rows2, _ = self._invoke("collect", "impl-rem-1")
        self.assertEqual(col_rc2, 1)
        self.assertEqual((col_rows2[0]["status"], col_rows2[0]["reason"], col_rows2[0]["collected"]), ("failed", "already_collected", False))

    def test_in_progress_collect_surfaces_operator_stopped_for_concurrently_stopped_review(self) -> None:
        """An in-progress `workro collect` surfaces operator_stopped when `workro stop` stops a remote-a review leg mid-poll."""
        w_att, w_fence = self._intake_plan_claim("writer-race")
        ledger.Ledger(str(self.state_dir)).append_many([
            {
                "type": "route", "node": "writer-race", "attempt": w_att, "fence": w_fence,
                "placement": "local", "lane": "local_orca_worker", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "timestamp": 1700000000.0,
            },
            {
                "type": "submit", "status": "submitted", "state": "submitted",
                "node": "writer-race", "graph": "writer-race", "feature": "writer-race", "node_type": "implement",
                "placement": "local", "lane": "local_orca_worker", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "attempt": w_att, "fence": w_fence, "sample_ref": "ctx_writerrace1",
                "repo": self.REPO, "sha": self.BASE_SHA, "timestamp": 1700000001.0,
            },
            {
                "type": "receipt", "status": "completed", "state": "completed",
                "node": "writer-race", "graph": "writer-race", "feature": "writer-race", "node_type": "implement",
                "placement": "local", "lane": "local_orca_worker", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
                "attempt": w_att, "fence": w_fence, "sample_ref": "ctx_writerrace1",
                "repo": self.REPO, "sha": self.BASE_SHA, "commit": TIP_SHA, "exit_code": 0,
                "timestamp": 1700000002.0,
            },
        ])

        for kind, nid, did, expected_reason in (
            ("review", "rev-race-1", "ctx_remrevrace1", "operator_stopped"),
            ("implement", "impl-race-1", "ctx_remimplrace1", "already_collected"),
        ):
            with self.subTest(kind=kind):
                self._setup_open_remote_a_submit(
                    node_id=nid,
                    dispatch_id=did,
                    agent="grok" if kind == "review" else "codex",
                    kind=kind,
                    writer_id="writer-race" if kind == "review" else None,
                )
                stop_runner, _ = self._make_stop_and_show_runner(did)
                triggered = {"done": False}

                def _racing_collect_runner(argv, **kwargs):
                    if argv[:1] == ["git"] and "ls-remote" in argv:
                        return exec_local.CommandResult(0, "", "")
                    if len(argv) >= 3 and argv[1] == "orchestration" and argv[2] == "worker-show":
                        if not triggered["done"]:
                            triggered["done"] = True
                            s_rc, s_rows, s_err = self._invoke("stop", nid, "--reason", "concurrent stop", runner=stop_runner)
                            self.assertEqual(s_rc, 0, (s_rows, s_err))
                        return exec_local.CommandResult(
                            0,
                            json.dumps({
                                "ok": True,
                                "result": {
                                    "dispatchId": did,
                                    "state": "stopped",
                                    "stage": "process_stopped",
                                    "liveness": "exited",
                                    "terminalState": "released",
                                    "waitingOnHuman": "unknown" if kind == "review" else False,
                                },
                            }),
                            "",
                        )
                    raise AssertionError(f"unexpected collect runner argv: {argv}")

                c_rc, c_rows, c_err = self._invoke("collect", nid, runner=_racing_collect_runner)
                self.assertEqual(c_rc, 1, (c_rows, c_err))
                self.assertEqual((c_rows[0]["status"], c_rows[0]["reason"], c_rows[0]["collected"]), ("failed", expected_reason, False))


class LocalReviewVerdictRestoreTests(unittest.TestCase):
    def _check_collection(
        self, worker_state: str, *, receipt_binding: dict | None = None, expected_reason: str | None = None,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = os.path.realpath(tmp)
            node, did, attempt, fence = "review-1", "ctx_synth_restore1", 2, 3
            binding = {"node": node, "attempt": attempt, "fence": fence, "sample_ref": did}
            history = ledger.Ledger(state_dir)
            history.append({
                **binding, "type": "submit", "node_type": "review", "placement": "local",
                "status": "submitted", "state": "submitted", "timestamp": 1700000000.0,
            })
            if receipt_binding is not None:
                history.append({
                    **binding, **receipt_binding, "type": "receipt", "node_type": "review", "placement": "local",
                    "status": "failed", "state": "failed", "reason": "operator_stopped", "exit_code": 1,
                    "timestamp": 1700000001.0,
                })
            vp = Path(exec_local.verdict_path_for(state_dir, node, node, attempt))
            vp.parent.mkdir(parents=True)
            vp.write_text(json.dumps({
                "repo": REPO_KEY, "base": "b" * 40, "tip": TIP_SHA,
                "diff_sha256": DIFF_SHA_1, "verdict": "approve",
            }), encoding="utf-8")
            report = Path(state_dir) / "report.json"
            before = Path(history.path).read_bytes()

            def run_ok(cmd, *_args, **_kwargs):
                if cmd[2] == "worker-show":
                    return json.dumps({"ok": True, "result": {"state": worker_state, "taskId": "task_synth_restore"}})
                if cmd[2] == "inbox":
                    return json.dumps({"ok": True, "result": {"messages": []}})
                self.fail(f"unexpected Orca command {cmd[2]}")

            reason = accept_policy.collect_local_review_aware(
                "orca", did, report, 1, 10, {}, (state_dir, node, attempt),
                run_ok=run_ok, fail=self.fail, review_time_left=lambda: None, clock=lambda: 0.0,
                sleep=lambda _: self.fail("terminal worker should not need another poll"),
            )
            self.assertEqual(Path(history.path).read_bytes(), before)
            self.assertEqual(reason, expected_reason)
            if expected_reason is None:
                self.assertEqual(json.loads(report.read_text(encoding="utf-8")), {
                    "taskId": "task_synth_restore", "dispatchId": did, "outcome": "succeeded", "reportPath": str(vp),
                })
            else:
                self.assertFalse(report.exists())

    def test_bound_operator_stop_prevents_verdict_restore(self) -> None:
        for worker_state in ("stopped", "exited"):
            with self.subTest(worker_state=worker_state):
                self._check_collection(worker_state, receipt_binding={}, expected_reason="operator_stopped")

    def test_verdict_restored_without_operator_stop(self) -> None:
        for worker_state in ("stopped", "exited"):
            with self.subTest(worker_state=worker_state):
                self._check_collection(worker_state)

    def test_unbound_operator_stop_does_not_prevent_verdict_restore(self) -> None:
        for worker_state in ("stopped", "exited"):
            for field, other in (("node", "review-2"), ("attempt", 1), ("fence", 2), ("sample_ref", "ctx_synth_restore2")):
                with self.subTest(worker_state=worker_state, field=field):
                    self._check_collection(worker_state, receipt_binding={field: other})


class StopVerbDriverTests(_WorkroRunDriverBase, unittest.TestCase):
    """Acceptance test S5: real bin/workro-run reassigns a review seat stopped by `workro stop` (local and remote-a)."""

    def _write_limits(self, doc: dict) -> None:
        limits = {
            "local_workers": {"value": [2, 3]},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            **doc,
        }
        (self.cfg_dir / "limits.json").write_text(json.dumps(limits, indent=2), encoding="utf-8")

    def _run_virtual_clock(
        self,
        extra_args: list[str],
        *,
        run_id: str = "t1",
        poll_interval: str = "1.0",
        timeout: str = "30",
        process_timeout: float = 60,
    ) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
        sleep_log = self.tmp / f"sleeps-{run_id}.jsonl"
        sleep_log.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        cmd = [
            sys.executable, "-I", "-B", "-c", _VIRTUAL_CLOCK_WRAPPER,
            str(self.driver), str(sleep_log),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "python3 -I -B -c 'print(1)'",
            "--data-level", "normal",
            "--title", "feat: synthetic stop verb review reassignment",
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--poll-interval", poll_interval,
            "--timeout", timeout,
            *extra_args,
        ]
        proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=process_timeout)
        sleeps = (
            [json.loads(line) for line in sleep_log.read_text(encoding="utf-8").splitlines() if line.strip()]
            if sleep_log.exists()
            else []
        )
        return proc, sleeps

    def _read_db(self) -> dict:
        return json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))

    def _write_stop_stubs(
        self,
        *,
        workro_overrides: dict | None = None,
        orca_overrides: dict | None = None,
    ) -> None:
        orca_cfg = {
            "proj_id": PROJ_ID,
            "orca_repo_path": str(self.repo_dir),
            "help_text": orca_probe.build_fake_worker_start_help(),
            "tasks": {},
            "inbox_payloads": {},
            "worker_modes": {},
            "operator_stop_triggers": {},
        }
        if orca_overrides:
            orca_cfg.update(orca_overrides)
        self.orca_state.write_text(json.dumps(orca_cfg), encoding="utf-8")

        workro_cfg = {
            "writer_wt": str(self.writer_wt),
            "review_wt": str(self.review_wt),
            "tip_sha": TIP_SHA,
            "diff_sha256": DIFF_SHA_1,
            "worker_modes": {},
        }
        if workro_overrides:
            workro_cfg.update(workro_overrides)
        self.workro_state.write_text(json.dumps(workro_cfg), encoding="utf-8")

        _write_exec(
            self.stub_bin / "orca",
            FAKE_ORCA_STOP_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(self.tmp / "src"),
                state_file=str(self.orca_state),
                log_file=str(self.orca_log),
            ),
        )
        _write_exec(
            self.stub_bin / "workro",
            FAKE_WORKRO_STOP_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(self.tmp / "src"),
                state_file=str(self.workro_state),
                orca_state_file=str(self.orca_state),
                log_file=str(self.workro_log),
                default_tip=TIP_SHA,
                default_diff=DIFF_SHA_1,
            ),
        )

    def test_s5_local_review_leg_stopped_by_verb_is_reassigned_by_driver(self) -> None:
        """S5 (local): the driver reassigns an operator-stopped leg even with a valid verdict on disk."""
        primary, secondary, security, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-rev-security", "t1-impl"
        self._write_limits({
            "freshness_s": {"value": 600, "source": "synthetic-s5-local"},
            "review_leg_deadline_s": {"value": {"local": 60, "remote-a": 60}, "source": "synthetic-s5-local"},
        })
        self._write_stop_stubs(
            workro_overrides={
                "impl_family": "openai",
                "review_lanes": [
                    {"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"},
                    {"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"},
                    {"lane": "local_rev_xai_1", "placement": "local", "family": "xai", "model": "grok-4"},
                ],
                "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
                "prewrite_verdict_dids": ["ctx_synth_blind_secondary_a1"],
            },
            orca_overrides={
                "operator_stop_triggers": {
                    "ctx_synth_blind_secondary_a1": {
                        "state_dir": str(self.state_dir),
                        "config_dir": str(self.cfg_dir),
                        "node_id": secondary,
                        "reason": "operator stopped local review leg",
                    },
                },
            },
        )

        proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="30")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        orca_calls = self._read_log(self.orca_log)
        self.assertIn(
            ["orchestration", "worker-stop", "--environment", "local", "--dispatch", "ctx_synth_blind_secondary_a1"],
            orca_calls,
            orca_calls,
        )

        events = ledger.Ledger(str(self.state_dir)).read_events()
        op_stopped = [
            ev for ev in events
            if ev.get("type") == "receipt"
            and ev.get("node") == secondary
            and ev.get("status") == "failed"
            and ev.get("reason") == "operator_stopped"
        ]
        self.assertEqual(len(op_stopped), 1, events)
        self.assertEqual((op_stopped[0].get("attempt"), op_stopped[0].get("sample_ref")), (1, "ctx_synth_blind_secondary_a1"))
        written_verdict = exec_local.verdict_path_for(str(self.state_dir), secondary, secondary, 1)
        self.assertTrue(accept_policy._has_valid_assigned_verdict(str(self.state_dir), written_verdict))
        self.assertEqual(
            [ev["attempt"] for ev in events if ev.get("type") == "receipt" and ev.get("node") == secondary and ev.get("status") == "completed"],
            [2],
        )
        self.assertFalse(
            any(ev.get("node") == secondary and ev.get("reason") == "orca_worker_stopped" for ev in events),
            events,
        )
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)

        db = self._read_db()
        self.assertEqual(len(db["dispatches"][writer]), 1, "reassigned review seat must not start a rework round")
        self.assertEqual(len(db["dispatches"][primary]), 1, "sibling review verdict must be preserved")
        self.assertEqual(len(db["dispatches"][secondary]), 2)
        self.assertEqual(db["dispatches"][secondary][0]["lane"], "local_rev_google_1")
        self.assertEqual(db["dispatches"][secondary][1]["lane"], "local_rev_xai_1")
        self.assertNotIn(db["dispatches"][secondary][1]["family"], {"openai", "anthropic"})

        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "accept"], [primary, secondary, security, writer])
        self.assertEqual(calls[-1][:2], ["open-pr", writer])

    def test_s5_remote_a_review_leg_stopped_by_verb_is_reassigned_by_driver(self) -> None:
        """S5 (remote-a): real bin/workro-run sees operator_stopped from `workro stop` via real `workro collect` and reassigns the seat."""
        primary, secondary, security, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-rev-security", "t1-impl"

        wt = self.tmp / "wt-writer-real-s5"
        git_env = self._git_env()
        subprocess.run(["git", "-C", str(self.repo_dir), "worktree", "add", "-q", "-b", "workro/t1-impl", str(wt), "HEAD"], env=git_env, check=True)
        (wt / "note.txt").write_text("remote-a stop verb review change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "note.txt"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "synth remote-a stop review change"], env=git_env, check=True)
        real_tip = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], env=git_env, text=True).strip()
        real_diff = accept_policy.review_diff_sha256(self.base_sha, real_tip, repo_path=str(self.repo_dir), writer_worktree=str(wt))
        self.assertIsNotNone(real_diff)
        self.writer_wt = wt

        self._write_local_exec(extra={
            "orca": {
                "enabled": True,
                "command": "orca",
                "environment": "remote-a-env",
                "repo_selector": f"id:{PROJ_ID}",
                "agents": ["codex", "grok"],
                "worker_identity": {"name": "Synth Bot", "email": mail_address("synth-bot", "example.invalid")},
                "poll_interval_s": 1.0,
                "timeouts": {"submit_s": 30, "poll_s": 10, "collect_s": 60, "release_s": 10},
            },
        })
        self._write_limits({
            "freshness_s": {"value": 600, "source": "synthetic-s5-remote"},
            "review_leg_deadline_s": {"value": {"local": 60, "remote-a": 60}, "source": "synthetic-s5-remote"},
        })
        self._write_stop_stubs(
            workro_overrides={
                "tip_sha": real_tip,
                "diff_sha256": real_diff,
                "did_by_node_attempt": {f"{secondary}:a1": "ctx_remstopsec1"},
                "submit_ts_by_did": {"ctx_remstopsec1": 1_800_000_000.0},
                "impl_family": "openai",
                "review_lanes": [
                    {"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"},
                    {
                        "lane": "remote_rev_grok_1", "placement": "remote-a", "family": "xai",
                        "agent": "grok", "model": "grok-4", "submit_reason": "orca_env:remote-a-env;attempt_task=0",
                        "exclude_roles": ["security"],
                    },
                    {"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"},
                    {"lane": "local_rev_cursor_1", "placement": "local", "family": "cursor", "model": "composer-synthetic"},
                ],
                "worker_modes": {"ctx_remstopsec1": "hang"},
            },
            orca_overrides={
                "operator_stop_triggers": {
                    "ctx_remstopsec1": {
                        "state_dir": str(self.state_dir),
                        "config_dir": str(self.cfg_dir),
                        "node_id": secondary,
                        "reason": "operator stopped remote-a review leg",
                    },
                },
            },
        )

        proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="120")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        orca_calls = self._read_log(self.orca_log)
        self.assertIn(
            ["orchestration", "worker-stop", "--environment", "remote-a-env", "--dispatch", "ctx_remstopsec1"],
            orca_calls,
            orca_calls,
        )

        workro_calls = self._read_log(self.workro_log)
        self.assertIn(["collect", secondary], workro_calls, workro_calls)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(ev.get("type") == "unknown_submitted" for ev in events), events)
        op_stopped = [
            ev for ev in events
            if ev.get("type") == "receipt"
            and ev.get("node") == secondary
            and ev.get("status") == "failed"
            and ev.get("reason") == "operator_stopped"
        ]
        self.assertEqual(len(op_stopped), 1, events)
        self.assertEqual((op_stopped[0].get("attempt"), op_stopped[0].get("sample_ref")), (1, "ctx_remstopsec1"))
        self.assertFalse(remote_dispatch.has_pending_orca_release(events, secondary))
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)

        db = self._read_db()
        self.assertEqual(len(db["dispatches"][writer]), 1)
        self.assertEqual(len(db["dispatches"][primary]), 1)
        self.assertEqual(len(db["dispatches"][secondary]), 2)
        self.assertEqual(db["dispatches"][secondary][0]["lane"], "remote_rev_grok_1")
        self.assertEqual(db["dispatches"][secondary][1]["lane"], "local_rev_google_1")
        self.assertEqual([c[1] for c in workro_calls if c[0] == "accept"], [primary, secondary, security, writer])
        self.assertEqual(workro_calls[-1][:2], ["open-pr", writer])

    def test_s5_remote_a_review_leg_stopped_during_collect_without_leg_deadline_is_reassigned(self) -> None:
        """S5 (remote-a, no leg deadline): driver waits in `workro collect`; concurrent `workro stop` surfaces operator_stopped and reassigns the seat."""
        primary, secondary, security, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-rev-security", "t1-impl"

        wt = self.tmp / "wt-writer-real-s5-collect"
        git_env = self._git_env()
        subprocess.run(["git", "-C", str(self.repo_dir), "worktree", "add", "-q", "-b", "workro/t1-impl", str(wt), "HEAD"], env=git_env, check=True)
        (wt / "note.txt").write_text("remote-a stop verb during collect change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "note.txt"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "synth remote-a collect stop review change"], env=git_env, check=True)
        real_tip = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], env=git_env, text=True).strip()
        real_diff = accept_policy.review_diff_sha256(self.base_sha, real_tip, repo_path=str(self.repo_dir), writer_worktree=str(wt))
        self.assertIsNotNone(real_diff)
        self.writer_wt = wt

        self._write_local_exec(extra={
            "orca": {
                "enabled": True,
                "command": "orca",
                "environment": "remote-a-env",
                "repo_selector": f"id:{PROJ_ID}",
                "agents": ["codex", "grok"],
                "worker_identity": {"name": "Synth Bot", "email": mail_address("synth-bot", "example.invalid")},
                "poll_interval_s": 1.0,
                "timeouts": {"submit_s": 30, "poll_s": 10, "collect_s": 60, "release_s": 10},
            },
        })
        # Omit review_leg_deadline_s so ReviewLegCollection.wait_remote returns False and bin/workro-run waits in `workro collect`.
        self._write_limits({
            "freshness_s": {"value": 600, "source": "synthetic-s5-remote-no-deadline"},
        })
        self._write_stop_stubs(
            workro_overrides={
                "tip_sha": real_tip,
                "diff_sha256": real_diff,
                "did_by_node_attempt": {f"{secondary}:a1": "ctx_remstopcol1"},
                "submit_ts_by_did": {"ctx_remstopcol1": 1_800_000_000.0},
                "impl_family": "openai",
                "review_lanes": [
                    {"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"},
                    {
                        "lane": "remote_rev_grok_1", "placement": "remote-a", "family": "xai",
                        "agent": "grok", "model": "grok-4", "submit_reason": "orca_env:remote-a-env;attempt_task=0",
                        "exclude_roles": ["security"],
                    },
                    {"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"},
                    {"lane": "local_rev_cursor_1", "placement": "local", "family": "cursor", "model": "composer-synthetic"},
                ],
                "worker_modes": {"ctx_remstopcol1": "hang"},
            },
            orca_overrides={
                "operator_stop_triggers": {
                    "ctx_remstopcol1": {
                        "state_dir": str(self.state_dir),
                        "config_dir": str(self.cfg_dir),
                        "node_id": secondary,
                        "reason": "operator stopped remote-a review during collect",
                    },
                },
            },
        )

        proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="120")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        orca_calls = self._read_log(self.orca_log)
        self.assertIn(
            ["orchestration", "worker-stop", "--environment", "remote-a-env", "--dispatch", "ctx_remstopcol1"],
            orca_calls,
            orca_calls,
        )

        workro_calls = self._read_log(self.workro_log)
        self.assertIn(["collect", secondary], workro_calls, workro_calls)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(ev.get("type") == "unknown_submitted" for ev in events), events)
        op_stopped = [
            ev for ev in events
            if ev.get("type") == "receipt"
            and ev.get("node") == secondary
            and ev.get("status") == "failed"
            and ev.get("reason") == "operator_stopped"
        ]
        self.assertEqual(len(op_stopped), 1, events)
        self.assertEqual((op_stopped[0].get("attempt"), op_stopped[0].get("sample_ref")), (1, "ctx_remstopcol1"))
        self.assertFalse(remote_dispatch.has_pending_orca_release(events, secondary))
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)

        db = self._read_db()
        self.assertEqual(len(db["dispatches"][writer]), 1)
        self.assertEqual(len(db["dispatches"][primary]), 1)
        self.assertEqual(len(db["dispatches"][secondary]), 2)
        self.assertEqual(db["dispatches"][secondary][0]["lane"], "remote_rev_grok_1")
        self.assertEqual(db["dispatches"][secondary][1]["lane"], "local_rev_google_1")
        self.assertEqual([c[1] for c in workro_calls if c[0] == "accept"], [primary, secondary, security, writer])
        self.assertEqual(workro_calls[-1][:2], ["open-pr", writer])


if __name__ == "__main__":
    unittest.main()
