"""Issue 329 part 1: per-leg review deadlines, stopped/exited review rerouting, and sibling binding checks."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_cli_run import write_exec as _write_exec
from tests.synthetic_shapes import mail_address
from tests.test_workro_run import PROJ_ID, REPO_KEY, TIP_SHA, _WorkroRunDriverBase
from workro import accept_policy, cli, dispatch, ledger, orca_probe, remote_dispatch, route


TIP_SHA_2 = "d" * 40
DIFF_SHA_1 = "c" * 64
DIFF_SHA_2 = "e" * 64


_VIRTUAL_CLOCK_WRAPPER = """
import json, os, runpy, sys, threading, time as _real_time
from pathlib import Path

driver_path = sys.argv.pop(1)
sleep_log = Path(sys.argv.pop(1))
ns = runpy.run_path(driver_path)
lock = threading.Lock()
now = [0.0]
wall_start = 1_800_000_000.0

class _VirtualClock:
    def monotonic(self):
        with lock:
            return now[0]

    def time(self):
        with lock:
            return wall_start + now[0]

    def sleep(self, dt):
        step = max(0.0, float(dt))
        with lock:
            now[0] += step
            with sleep_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step": round(step, 6), "now": round(now[0], 6)}) + "\\n")

    def __getattr__(self, name):
        return getattr(_real_time, name)

vclock = _VirtualClock()
ns["main"].__globals__["time"] = vclock
import workro.accept_policy as _ap
_ap.time = vclock
delay_raw = os.environ.get("WORKRO_TEST_DISPATCH_ADVANCE_MAP")
if delay_raw:
    delay_map = json.loads(delay_raw)
    orig_sh = ns["sh"]
    seen_dispatch = {}
    def _delayed_sh(cmd, env, cwd=None, timeout=None):
        res = orig_sh(cmd, env, cwd=cwd, timeout=timeout)
        if isinstance(cmd, (list, tuple)) and "dispatch" in cmd:
            idx = cmd.index("dispatch")
            if idx + 1 < len(cmd):
                nid = cmd[idx + 1]
                seen_dispatch[nid] = seen_dispatch.get(nid, 0) + 1
                key = f"{nid}:a{seen_dispatch[nid]}"
                dt = delay_map.get(key, delay_map.get(nid) if seen_dispatch[nid] == 1 else 0.0)
                if dt:
                    with lock:
                        now[0] += float(dt)
        return res
    ns["main"].__globals__["sh"] = _delayed_sh
ns["main"]()
"""


FAKE_ORCA_LEG_TEMPLATE = '''#!{python}
import fcntl, json, sys
from pathlib import Path

state_path = Path({state_file!r})
log_path = Path({log_file!r})

def read_cfg():
    return json.loads(state_path.read_text(encoding="utf-8"))

with log_path.with_suffix(".lock").open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sys.argv[1:]) + "\\n")
    finally:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

cfg = read_cfg()
args = sys.argv[1:]

if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(cfg["help_text"])
    raise SystemExit(0)

if args[:2] == ["repo", "list"]:
    print(json.dumps({{
        "id": "req_1",
        "ok": True,
        "result": {{"repos": [{{"id": cfg["proj_id"], "path": cfg["orca_repo_path"]}}], "repoIconIds": {{}}}},
    }}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    mode = cfg.get("worker_modes", {{}}).get(did, "succeeded")
    st = "running" if mode == "hang" else mode
    tid = cfg.get("tasks", {{}}).get(did, "task_synth_1")
    print(json.dumps({{
        "ok": True,
        "result": {{"dispatchId": did, "taskId": tid, "runId": "run_synth_1", "state": st}},
    }}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-stop"]:
    did = args[args.index("--dispatch") + 1]
    if cfg.get("stop_fail_dids") and did in cfg["stop_fail_dids"]:
        print("stop failed", file=sys.stderr)
        raise SystemExit(2)
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "stopped": True}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-release"]:
    did = args[args.index("--dispatch") + 1]
    if cfg.get("release_fail_dids") and did in cfg["release_fail_dids"]:
        print("release failed", file=sys.stderr)
        raise SystemExit(2)
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "released": True}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "inbox"]:
    msgs = []
    for did, payload in cfg.get("inbox_payloads", {{}}).items():
        msgs.append({{"type": "worker_done", "payload": json.dumps(payload)}})
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)

print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''


FAKE_WORKRO_LEG_TEMPLATE = '''#!{python}
import fcntl, json, os, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import cli, dispatch, exec_local, ledger, schema

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
log = Path({log_file!r})

args = sys.argv[1:]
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
    history.append({{"type": "handover", "node": nid, "repo": doc["repo"], "timestamp": 1_800_000_001.0}})
    print(json.dumps({{"accepted": True, "handover_id": nid}}))
elif cmd == "plan":
    nid = args[1]
    history.append({{"type": "graph_accepted", "node": nid, "timestamp": 1_800_000_002.0}})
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
            {{"lane": "local_rev_google_2", "placement": "local", "family": "google", "model": "gemini-3-pro"}},
            {{"lane": "local_rev_xai_1", "placement": "local", "family": "xai", "model": "grok-4"}},
        ])
        chosen = next(
            (c for c in candidates if c["lane"] not in excluded_lanes and c["family"] not in excluded_families),
            None,
        )
        if chosen is None:
            reason = "all_lanes_failed" if excluded_lanes else "no_legal_candidate"
            print(json.dumps({{"routed": False, "reason": reason}}))
            raise SystemExit(1)
        lane, placement, family, model = chosen["lane"], chosen["placement"], chosen["family"], chosen["model"]
        agent = chosen.get("agent", "agy")
        sub_reason = chosen.get("submit_reason")
    else_agent = "agy" if ho["kind"] != "review" else agent
    else_reason = None if ho["kind"] != "review" else sub_reason
    db["routed"][nid] = {{"lane": lane, "placement": placement, "family": family, "model": model, "agent": else_agent, "submit_reason": else_reason}}
    save_db()
    history.append({{
        "type": "route", "node": nid, "attempt": att, "fence": fence,
        "lane": lane, "placement": placement, "family": family,
        "agent": else_agent, "model": model, "effort": "high", "account": "acct-synth",
        "timestamp": 1_800_000_004.0,
    }})
    print(json.dumps({{
        "routed": True,
        "decision": {{"placement": placement, "family": family, "agent": else_agent, "model": model, "lane_id": lane}},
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
    sub_ev_doc = {{
        "type": "submit", "node": nid, "graph": nid, "node_type": ho["kind"], "attempt": att, "fence": fence,
        "status": "submitted", "state": "submitted", "placement": rt["placement"], "lane": rt["lane"],
        "agent": rt.get("agent", "agy"), "family": rt["family"], "model": rt["model"],
        "risk": ho["risk_tier"], "repo": ho["repo"],
        "sha": ho["base_sha"], "branch": "workro/" + nid, "sample_ref": did,
        "timestamp": sub_ts,
        **({{}} if is_rev else {{"worktree_path": wt}}),
    }}
    if rt.get("submit_reason"):
        sub_ev_doc["reason"] = rt["submit_reason"]
    history.append(sub_ev_doc)
    if is_rev:
        mode = cfg.get("worker_modes", {{}}).get(did, "succeeded")
        mutate_tip = cfg.get("mutate_impl_tip_on_did", {{}}).get(did)
        if mutate_tip:
            impl_id = ho["writer_node"]["id"]
            sub_w, rec_w, _ = dispatch.latest_node(read_events(), impl_id)
            if sub_w and rec_w:
                new_rec = dict(rec_w, commit=mutate_tip, timestamp=1_800_000_006.0)
                history.append(new_rec)
        prewrite = cfg.get("prewrite_verdict_dids", {{}}).get(did)
        if mode == "succeeded" or prewrite in ("valid", "empty"):
            vp = exec_local.verdict_path_for(state_dir, nid, nid, att)
            Path(vp).parent.mkdir(parents=True, exist_ok=True)
            if prewrite == "empty":
                Path(vp).write_text("", encoding="utf-8")
            else:
                tip_for_verdict = cfg.get("tip_by_did", {{}}).get(did, cfg.get("tip_sha", {default_tip!r}))
                diff_for_verdict = cfg.get("diff_by_did", {{}}).get(did, cfg.get("diff_sha256", {default_diff!r}))
                verdict_text = cfg.get("verdict_by_did", {{}}).get(did, "approve")
                Path(vp).write_text(
                    json.dumps({{
                        "repo": ho["repo"], "base": ho["base_sha"], "tip": tip_for_verdict,
                        "diff_sha256": diff_for_verdict, "verdict": verdict_text,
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
        if "reportPath" not in rep:
            print(json.dumps({{"reported": False, "reason": "invalid_report_file"}}))
            raise SystemExit(1)
        rel_rp = f"reports/{{nid}}/attempt-{{att}}.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        dest_rp.write_bytes(Path(rep["reportPath"]).read_bytes())
        ev["report_path"] = rel_rp
    history.append(ev)
    print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "collect":
    nid = args[1]
    ho = db["handovers"][nid]
    rt = db["routed"][nid]
    att = db["attempts"][nid]
    fence = db["fences"][nid]
    disps = db["dispatches"].get(nid) or []
    did = disps[-1]["did"] if disps else f"ctx_synth_rev_a{{att}}"
    mode = cfg.get("worker_modes", {{}}).get(did, "succeeded")
    if mode == "hang":
        history.append({{
            "type": "unknown_submitted", "node": nid, "attempt": att, "fence": fence,
            "placement": rt["placement"], "lane": rt["lane"], "sample_ref": did,
            "status": "needs_you", "state": "unknown_submitted", "reason": "collect_timeout",
            "timestamp": 1_800_000_065.0,
        }})
        print(json.dumps({{"status": "needs_human", "outcome": "needs_human", "reason": "collect_timeout", "collected": False}}))
        raise SystemExit(1)
    if mode in ("stopped", "exited"):
        history.append({{
            "type": "receipt", "node": nid, "node_type": ho["kind"], "attempt": att, "fence": fence,
            "status": "failed", "state": "failed", "reason": "orca_worker_stopped", "exit_code": 1,
            "placement": rt["placement"], "lane": rt["lane"], "family": rt["family"], "model": rt["model"],
            "sample_ref": did, "timestamp": 1_800_000_010.0,
        }})
        print(json.dumps({{"status": "failed", "outcome": "failed", "reason": "orca_worker_stopped", "collected": False}}))
        raise SystemExit(1)
    rel_rp = f"reports/{{nid}}/attempt-{{att}}.json"
    dest_rp = Path(state_dir) / rel_rp
    dest_rp.parent.mkdir(parents=True, exist_ok=True)
    tip_for_verdict = cfg.get("tip_by_did", {{}}).get(did, cfg.get("tip_sha", {default_tip!r}))
    diff_for_verdict = cfg.get("diff_by_did", {{}}).get(did, cfg.get("diff_sha256", {default_diff!r}))
    verdict_text = cfg.get("verdict_by_did", {{}}).get(did, "approve")
    dest_rp.write_text(json.dumps({{
        "repo": ho["repo"], "base": ho["base_sha"], "tip": tip_for_verdict,
        "diff_sha256": diff_for_verdict, "verdict": verdict_text,
    }}), encoding="utf-8")
    history.append({{
        "type": "receipt", "node": nid, "node_type": ho["kind"], "attempt": att, "fence": fence,
        "status": "completed", "state": "completed", "placement": rt["placement"], "lane": rt["lane"],
        "family": rt["family"], "model": rt["model"], "sha": ho["base_sha"], "exit_code": 0,
        "sample_ref": did, "report_path": rel_rp, "timestamp": 1_800_000_010.0,
    }})
    print(json.dumps({{"status": "completed", "outcome": "pushed", "reason": "pushed", "collected": True}}))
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


class ReviewLegDeadlineDriverTests(_WorkroRunDriverBase, unittest.TestCase):
    """Replay tests (R1-R5) through real bin/workro-run with fake clock, fake dispatch, and fake Orca."""

    def _write_limits(self, doc: dict) -> None:
        limits = {
            "local_workers": {"value": [2, 3]},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}},
            **doc,
        }
        (self.cfg_dir / "limits.json").write_text(json.dumps(limits, indent=2), encoding="utf-8")

    def _write_leg_stubs(self, *, workro_overrides: dict | None = None, orca_overrides: dict | None = None) -> None:
        orca_cfg = {
            "proj_id": PROJ_ID,
            "orca_repo_path": str(self.repo_dir),
            "help_text": orca_probe.build_fake_worker_start_help(),
            "tasks": {},
            "inbox_payloads": {},
            "worker_modes": {},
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
            FAKE_ORCA_LEG_TEMPLATE.format(
                python=sys.executable,
                state_file=str(self.orca_state),
                log_file=str(self.orca_log),
            ),
        )
        _write_exec(
            self.stub_bin / "workro",
            FAKE_WORKRO_LEG_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(self.tmp / "src"),
                state_file=str(self.workro_state),
                orca_state_file=str(self.orca_state),
                log_file=str(self.workro_log),
                default_tip=TIP_SHA,
                default_diff=DIFF_SHA_1,
            ),
        )

    def _run_virtual_clock(
        self,
        extra_args: list[str],
        *,
        run_id: str = "t1",
        poll_interval: str = "1.0",
        timeout: str = "20",
        process_timeout: float = 60,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
        sleep_log = self.tmp / f"sleeps-{run_id}.jsonl"
        sleep_log.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        if extra_env:
            env.update(extra_env)
        cmd = [
            sys.executable, "-I", "-B", "-c", _VIRTUAL_CLOCK_WRAPPER,
            str(self.driver), str(sleep_log),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "python3 -I -B -c 'print(1)'",
            "--data-level", "normal",
            "--title", "feat: synthetic review leg deadline",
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

    def test_r1_review_leg_timeout_stops_worker_records_receipt_reroutes_and_opens_pr(self) -> None:
        """R1: hanging second seat hits review_leg_deadline_s, stops worker, writes review_leg_timeout receipt, reroutes, opens PR."""
        primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
        self._write_limits({
            "review_leg_deadline_s": {
                "value": {"local": 5, "remote-a": 60, "agy_cloud": 120},
                "source": "synthetic-r1",
            },
        })
        self._write_leg_stubs(workro_overrides={
            "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
        })

        proc, sleeps = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        orca_calls = self._read_log(self.orca_log)
        self.assertIn(
            ["orchestration", "worker-stop", "--environment", "local", "--dispatch", "ctx_synth_blind_secondary_a1"],
            orca_calls,
            orca_calls,
        )
        self.assertTrue(sleeps, "expected virtual clock to advance to leg deadline")
        self.assertEqual(sleeps[-1]["now"], 5.0, sleeps)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        failed_receipts = [
            ev for ev in events
            if ev.get("type") == "receipt"
            and ev.get("node") == secondary
            and ev.get("status") == "failed"
            and ev.get("reason") == "review_leg_timeout"
        ]
        self.assertEqual(len(failed_receipts), 1, events)
        self.assertEqual(failed_receipts[0].get("attempt"), 1)
        self.assertEqual(failed_receipts[0].get("sample_ref"), "ctx_synth_blind_secondary_a1")

        db = self._read_db()
        self.assertEqual(len(db["dispatches"][writer]), 1, "rerouted review seat must not start a rework round")
        self.assertEqual(len(db["dispatches"][primary]), 1, "sibling seat verdict must be kept")
        self.assertEqual(len(db["dispatches"][secondary]), 2)
        self.assertNotEqual(db["dispatches"][secondary][0]["lane"], db["dispatches"][secondary][1]["lane"])

        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "accept"], [primary, secondary, "t1-rev-security", writer])
        self.assertEqual(calls[-1][:2], ["open-pr", writer])

    def test_r2_stopped_or_exited_worker_without_verdict_records_receipt_and_reroutes(self) -> None:
        """R2: second seat reported stopped or exited without a verdict gets orca_worker_stopped receipt and reroutes."""
        for worker_state in ("stopped", "exited"):
            with self.subTest(worker_state=worker_state):
                self.tearDown()
                self.setUp()
                primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
                self._write_limits({
                    "review_leg_deadline_s": {"value": {"local": 5}, "source": "synthetic-r2"},
                })
                self._write_leg_stubs(workro_overrides={
                    "worker_modes": {"ctx_synth_blind_secondary_a1": worker_state},
                })

                proc, sleeps = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(sleeps, [], "stopped/exited worker should reroute immediately without waiting")

                events = ledger.Ledger(str(self.state_dir)).read_events()
                failed_receipts = [
                    ev for ev in events
                    if ev.get("type") == "receipt"
                    and ev.get("node") == secondary
                    and ev.get("status") == "failed"
                    and ev.get("reason") == "orca_worker_stopped"
                ]
                self.assertEqual(len(failed_receipts), 1, events)
                self.assertEqual(failed_receipts[0].get("attempt"), 1)
                self.assertEqual(failed_receipts[0].get("sample_ref"), "ctx_synth_blind_secondary_a1")

                db = self._read_db()
                self.assertEqual(len(db["dispatches"][writer]), 1)
                self.assertEqual(len(db["dispatches"][primary]), 1)
                self.assertEqual(len(db["dispatches"][secondary]), 2)
                self.assertNotEqual(db["dispatches"][secondary][0]["lane"], db["dispatches"][secondary][1]["lane"])

                calls = self._read_log(self.workro_log)
                self.assertEqual([c[1] for c in calls if c[0] == "accept"], [primary, secondary, "t1-rev-security", writer])
                self.assertEqual(calls[-1][:2], ["open-pr", writer])

    def test_r3_absent_review_leg_deadline_keeps_run_timeout_behaviour(self) -> None:
        """R3: when review_leg_deadline_s is absent from limits.json, the overall run timeout ends with timed out waiting."""
        secondary = "t1-rev-blind_secondary"
        self._write_limits({
            "freshness_s": {"value": 600, "source": "synthetic-r3"},
        })
        self._write_leg_stubs(workro_overrides={
            "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
        })

        proc, sleeps = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="2.0", timeout="10")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("timed out waiting for ctx_synth_blind_secondary_a1 (state=running)", proc.stderr)
        self.assertEqual(sleeps[-1]["now"], 10.0, sleeps)

        orca_calls = self._read_log(self.orca_log)
        self.assertFalse(any(c[:2] == ["orchestration", "worker-stop"] for c in orca_calls), orca_calls)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(ev.get("reason") == "review_leg_timeout" for ev in events), events)
        db = self._read_db()
        self.assertEqual(len(db["dispatches"][secondary]), 1)
        calls = self._read_log(self.workro_log)
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls), calls)

    def test_r4_rerouted_seat_excludes_timed_out_lane_and_preserves_family_exclusions(self) -> None:
        """R4: rerouted seat never reuses the timed-out lane and preserves writer + sibling family exclusions."""
        primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
        self._write_limits({
            "review_leg_deadline_s": {"value": {"local": 4}, "source": "synthetic-r4"},
        })
        # Only one google lane + writer (openai) + sibling (anthropic) + legal xai lane.
        self._write_leg_stubs(workro_overrides={
            "impl_family": "openai",
            "review_lanes": [
                {"lane": "local_rev_openai_1", "placement": "local", "family": "openai", "model": "gpt-5.4"},
                {"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"},
                {"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"},
                {"lane": "local_rev_xai_1", "placement": "local", "family": "xai", "model": "grok-4"},
            ],
            "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
        })

        proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        db = self._read_db()
        sec_dispatches = db["dispatches"][secondary]
        self.assertEqual(len(sec_dispatches), 2)
        self.assertEqual(sec_dispatches[0]["lane"], "local_rev_google_1")
        self.assertEqual(sec_dispatches[1]["lane"], "local_rev_xai_1")
        self.assertNotIn(sec_dispatches[1]["family"], {"openai", "anthropic"})

        # Negative control: when no other legal lane exists, route fails closed instead of reusing the timed-out lane or violating family exclusions.
        self.tearDown()
        self.setUp()
        self._write_limits({
            "review_leg_deadline_s": {"value": {"local": 4}, "source": "synthetic-r4-neg"},
        })
        self._write_leg_stubs(workro_overrides={
            "impl_family": "openai",
            "review_lanes": [
                {"lane": "local_rev_openai_1", "placement": "local", "family": "openai", "model": "gpt-5.4"},
                {"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"},
                {"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"},
            ],
            "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
        })
        proc_neg, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
        self.assertNotEqual(proc_neg.returncode, 0)
        self.assertIn("all_lanes_failed", proc_neg.stderr)
        db_neg = self._read_db()
        self.assertEqual(len(db_neg["dispatches"][secondary]), 1)
        self.assertEqual(db_neg["dispatches"][primary][0]["family"], "anthropic")
        self.assertEqual(db_neg["dispatches"][writer][0]["family"], "openai")

    def test_r5_tip_or_diff_hash_change_drops_sibling_verdict_and_reruns_both_seats(self) -> None:
        """R5: when tip or diff hash changes in between, sibling verdict is dropped and both seats rerun."""
        with self.subTest("diff_hash_changed"):
            primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
            self._write_limits({
                "review_leg_deadline_s": {"value": {"local": 4}, "source": "synthetic-r5-diff"},
            })
            self._write_leg_stubs(workro_overrides={
                "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
                "diff_by_did": {
                    "ctx_synth_blind_primary_a1": DIFF_SHA_1,
                    "ctx_synth_blind_secondary_a2": DIFF_SHA_2,
                    "ctx_synth_blind_primary_a2": DIFF_SHA_2,
                    "ctx_synth_blind_secondary_a3": DIFF_SHA_2,
                    "ctx_synth_security_a1": DIFF_SHA_2,
                },
            })
            proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
            self.assertEqual(proc.returncode, 0, proc.stderr)

            events = ledger.Ledger(str(self.state_dir)).read_events()
            rejects = [
                ev for ev in events
                if ev.get("type") == "reject" and ev.get("node") == primary and ev.get("reason") == "stale_review_binding"
            ]
            self.assertEqual(len(rejects), 1, events)

            db = self._read_db()
            self.assertEqual(len(db["dispatches"][writer]), 1, "stale sibling rerun must not start a writer rework round")
            self.assertEqual(len(db["dispatches"][primary]), 2, "sibling seat must rerun after diff hash changed")
            self.assertEqual(len(db["dispatches"][secondary]), 3, "both seats must rerun after diff hash changed")
            self.assertEqual(len(db["dispatches"]["t1-rev-security"]), 1, "security seat waits for agreeing blind seats")
            for node in (primary, secondary, "t1-rev-security"):
                _, rec, bad = dispatch.latest_node(events, node)
                self.assertFalse(bad)
                verdict_doc = json.loads((self.state_dir / rec["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(verdict_doc["diff_sha256"], DIFF_SHA_2)
            calls = self._read_log(self.workro_log)
            self.assertEqual(calls[-1][:2], ["open-pr", writer])

        with self.subTest("tip_changed"):
            self.tearDown()
            self.setUp()
            primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
            self._write_limits({
                "review_leg_deadline_s": {"value": {"local": 4}, "source": "synthetic-r5-tip"},
            })
            self._write_leg_stubs(workro_overrides={
                "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
                "mutate_impl_tip_on_did": {"ctx_synth_blind_secondary_a1": TIP_SHA_2},
                "tip_by_did": {
                    "ctx_synth_blind_primary_a1": TIP_SHA,
                    "ctx_synth_blind_secondary_a2": TIP_SHA_2,
                    "ctx_synth_blind_primary_a2": TIP_SHA_2,
                    "ctx_synth_blind_secondary_a3": TIP_SHA_2,
                    "ctx_synth_security_a1": TIP_SHA_2,
                },
                "diff_by_did": {
                    "ctx_synth_blind_primary_a1": DIFF_SHA_1,
                    "ctx_synth_blind_secondary_a2": DIFF_SHA_2,
                    "ctx_synth_blind_primary_a2": DIFF_SHA_2,
                    "ctx_synth_blind_secondary_a3": DIFF_SHA_2,
                    "ctx_synth_security_a1": DIFF_SHA_2,
                },
            })
            proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
            self.assertEqual(proc.returncode, 0, proc.stderr)

            events = ledger.Ledger(str(self.state_dir)).read_events()
            rejects = [
                ev for ev in events
                if ev.get("type") == "reject" and ev.get("node") == primary and ev.get("reason") == "stale_review_binding"
            ]
            self.assertEqual(len(rejects), 1, events)

            db = self._read_db()
            self.assertEqual(len(db["dispatches"][writer]), 1, "stale sibling rerun must not start a writer rework round")
            self.assertEqual(len(db["dispatches"][primary]), 2, "sibling seat must rerun after tip changed")
            self.assertEqual(len(db["dispatches"][secondary]), 3, "both seats must rerun after tip changed")
            self.assertEqual(len(db["dispatches"]["t1-rev-security"]), 1, "security seat waits for agreeing blind seats")
            for node in (primary, secondary, "t1-rev-security"):
                _, rec, bad = dispatch.latest_node(events, node)
                self.assertFalse(bad)
                verdict_doc = json.loads((self.state_dir / rec["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(verdict_doc["tip"], TIP_SHA_2)
                self.assertEqual(verdict_doc["diff_sha256"], DIFF_SHA_2)
            calls = self._read_log(self.workro_log)
            self.assertEqual(calls[-1][:2], ["open-pr", writer])

    def test_r6_remote_a_orca_review_leg_deadline_stops_releases_and_reroutes(self) -> None:
        """R6 (finding 1): remote-a Orca review leg past review_leg_deadline_s stops/releases at 5s (not collect_s=60s), records review_leg_timeout, and reroutes."""
        sleeps = self._assert_remote_a_orca_review_leg_timeout(5)
        self.assertEqual(sleeps[-1]["now"], 5.0, sleeps)

    def test_remote_a_review_leg_deadline_outlasts_collect_timeout(self) -> None:
        sleeps = self._assert_remote_a_orca_review_leg_timeout(65)
        self.assertEqual(sleeps[-1]["now"], 65.0, sleeps)

    def test_remote_a_review_leg_deadline_equals_collect_timeout(self) -> None:
        sleeps = self._assert_remote_a_orca_review_leg_timeout(60)
        self.assertEqual(sleeps[-1]["now"], 60.0, sleeps)

    def _assert_remote_a_orca_review_leg_timeout(self, deadline_s: int) -> list[dict]:
        primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
        # Prepare a real writer worktree commit so publish_writer_for_review publishes cleanly to remote.git.
        wt = self.tmp / "wt-writer-real"
        env = self._git_env()
        subprocess.run(["git", "-C", str(self.repo_dir), "worktree", "add", "-q", "-b", "workro/t1-impl", str(wt), "HEAD"], env=env, check=True)
        (wt / "note.txt").write_text("remote-a review change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "note.txt"], env=env, check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "synth remote-a review change"], env=env, check=True)
        real_tip = subprocess.check_output(["git", "-C", str(wt), "rev-parse", "HEAD"], env=env, text=True).strip()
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
            "review_leg_deadline_s": {
                "value": {"local": 5, "remote-a": deadline_s},
                "source": "synthetic-r6",
            },
        })
        self._write_leg_stubs(workro_overrides={
            "tip_sha": real_tip,
            "diff_sha256": real_diff,
            "did_by_node_attempt": {f"{secondary}:a1": "ctx_remsec001"},
            "submit_ts_by_did": {"ctx_remsec001": 1_800_000_000.0},
            "review_lanes": [
                {"lane": "local_rev_anthropic_1", "placement": "local", "family": "anthropic", "model": "claude-opus-4-6"},
                {
                    "lane": "remote_rev_grok_1", "placement": "remote-a", "family": "xai",
                    "agent": "grok", "model": "grok-4", "submit_reason": "orca_env:remote-a-env;attempt_task=0",
                },
                {"lane": "local_rev_google_1", "placement": "local", "family": "google", "model": "gemini-3-pro"},
            ],
            "worker_modes": {"ctx_remsec001": "hang"},
        })

        proc, sleeps = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="120")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(sleeps, "expected virtual clock to advance to remote-a leg deadline")

        orca_calls = self._read_log(self.orca_log)
        self.assertIn(
            ["orchestration", "worker-stop", "--environment", "remote-a-env", "--dispatch", "ctx_remsec001"],
            orca_calls,
            orca_calls,
        )
        self.assertIn(
            ["orchestration", "worker-release", "--environment", "remote-a-env", "--dispatch", "ctx_remsec001"],
            orca_calls,
            orca_calls,
        )

        workro_calls = self._read_log(self.workro_log)
        self.assertFalse(
            any(c[:2] == ["collect", secondary] for c in workro_calls),
            f"overdue remote-a leg should not fall into collect_timeout: {workro_calls}",
        )

        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(ev.get("type") == "unknown_submitted" for ev in events), events)
        failed_receipts = [
            ev for ev in events
            if ev.get("type") == "receipt"
            and ev.get("node") == secondary
            and ev.get("status") == "failed"
            and ev.get("reason") == "review_leg_timeout"
        ]
        self.assertEqual(len(failed_receipts), 1, events)
        self.assertEqual(failed_receipts[0].get("attempt"), 1)
        self.assertEqual(failed_receipts[0].get("sample_ref"), "ctx_remsec001")
        self.assertFalse(remote_dispatch.has_pending_orca_release(events, secondary))
        self.assertEqual(dispatch.count_inflight_dispatches(events), 0)

        db = self._read_db()
        self.assertEqual(len(db["dispatches"][writer]), 1)
        self.assertEqual(len(db["dispatches"][primary]), 1)
        self.assertEqual(len(db["dispatches"][secondary]), 2)
        self.assertEqual(db["dispatches"][secondary][0]["lane"], "remote_rev_grok_1")
        self.assertEqual(db["dispatches"][secondary][1]["lane"], "local_rev_google_1")
        self.assertEqual(workro_calls[-1][:2], ["open-pr", writer])
        return sleeps

    def test_r7_fresh_review_leg_deadline_measured_from_submit_timestamp(self) -> None:
        """R7 (finding 2): a fresh review leg's deadline is measured from submit, not dispatch return."""
        primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
        self._write_limits({
            "review_leg_deadline_s": {"value": {"local": 5}, "source": "synthetic-r7"},
        })
        self._write_leg_stubs(workro_overrides={
            "worker_modes": {"ctx_synth_blind_secondary_a1": "hang"},
            "submit_ts_by_did": {"ctx_synth_blind_secondary_a1": 1_800_000_000.0},
        })

        # Submit is recorded at virtual time 0; dispatch returns at virtual time 4.
        # The 5-second leg deadline must fire at virtual time 5 (1s later), not 9.
        proc, sleeps = self._run_virtual_clock(
            ["--risk", "high", "--no-rework"],
            poll_interval="1.0",
            timeout="20",
            extra_env={"WORKRO_TEST_DISPATCH_ADVANCE_MAP": json.dumps({f"{secondary}:a1": 4.0})},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(sleeps, "expected poll sleep until remaining leg deadline")
        self.assertEqual(sleeps[-1]["now"], 5.0, sleeps)
        self.assertEqual(sum(s["step"] for s in sleeps), 1.0, sleeps)

        orca_calls = self._read_log(self.orca_log)
        self.assertIn(
            ["orchestration", "worker-stop", "--environment", "local", "--dispatch", "ctx_synth_blind_secondary_a1"],
            orca_calls,
            orca_calls,
        )
        db = self._read_db()
        self.assertEqual(len(db["dispatches"][writer]), 1)
        self.assertEqual(len(db["dispatches"][primary]), 1)
        self.assertEqual(len(db["dispatches"][secondary]), 2)

    def test_r8_stopped_or_exited_review_worker_with_valid_verdict_is_accepted_without_reroute(self) -> None:
        """R8 (finding 3): a stopped or exited review worker with a valid assigned verdict file and no worker_done is accepted without rerouting."""
        for worker_state in ("stopped", "exited"):
            with self.subTest(worker_state=worker_state):
                self.tearDown()
                self.setUp()
                primary, secondary, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-impl"
                self._write_limits({
                    "review_leg_deadline_s": {"value": {"local": 5}, "source": "synthetic-r8"},
                })
                self._write_leg_stubs(workro_overrides={
                    "worker_modes": {"ctx_synth_blind_secondary_a1": worker_state},
                    "prewrite_verdict_dids": {"ctx_synth_blind_secondary_a1": "valid"},
                })

                proc, sleeps = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(sleeps, [])

                events = ledger.Ledger(str(self.state_dir)).read_events()
                self.assertFalse(
                    any(ev.get("node") == secondary and ev.get("reason") == "orca_worker_stopped" for ev in events),
                    events,
                )
                db = self._read_db()
                self.assertEqual(len(db["dispatches"][writer]), 1)
                self.assertEqual(len(db["dispatches"][primary]), 1)
                self.assertEqual(len(db["dispatches"][secondary]), 1, "valid attempt-1 verdict must not dispatch attempt 2")
                calls = self._read_log(self.workro_log)
                self.assertEqual([c[1] for c in calls if c[0] == "accept"], [primary, secondary, "t1-rev-security", writer])
                self.assertEqual(calls[-1][:2], ["open-pr", writer])

        # Negative control: an empty assigned verdict file with a stopped worker and no worker_done still reroutes as orca_worker_stopped.
        with self.subTest(worker_state="stopped_empty_verdict"):
            self.tearDown()
            self.setUp()
            secondary = "t1-rev-blind_secondary"
            self._write_limits({
                "review_leg_deadline_s": {"value": {"local": 5}, "source": "synthetic-r8-neg"},
            })
            self._write_leg_stubs(workro_overrides={
                "worker_modes": {"ctx_synth_blind_secondary_a1": "stopped"},
                "prewrite_verdict_dids": {"ctx_synth_blind_secondary_a1": "empty"},
            })
            proc, _ = self._run_virtual_clock(["--risk", "high", "--no-rework"], poll_interval="1.0", timeout="20")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            events = ledger.Ledger(str(self.state_dir)).read_events()
            self.assertTrue(
                any(ev.get("node") == secondary and ev.get("reason") == "orca_worker_stopped" for ev in events),
                events,
            )
            self.assertEqual(len(self._read_db()["dispatches"][secondary]), 2)


class ReviewLegDeadlineUnitTests(unittest.TestCase):
    """Focused checks on limits.json parsing, failed_lanes integration, and overall-vs-leg deadline precedence."""

    def test_parse_review_leg_deadlines_accepts_placements_and_rejects_malformed(self) -> None:
        self.assertEqual(accept_policy.parse_review_leg_deadlines({}), {})
        parsed = accept_policy.parse_review_leg_deadlines({
            "review_leg_deadline_s": {
                "value": {"local": 900, "remote-a": 1200, "agy_cloud": 1800.5},
                "source": "p99+margin",
            },
        })
        self.assertEqual(parsed, {"local": 900.0, "remote-a": 1200.0, "agy_cloud": 1800.5})

        bad_docs = [
            {"review_leg_deadline_s": 900},
            {"review_leg_deadline_s": {"value": {"local": 900}}},
            {"review_leg_deadline_s": {"value": {"local": 900}, "source": ""}},
            {"review_leg_deadline_s": {"value": {"local": 0}, "source": "ops"}},
            {"review_leg_deadline_s": {"value": {"local": -5}, "source": "ops"}},
            {"review_leg_deadline_s": {"value": {"local": True}, "source": "ops"}},
            {"review_leg_deadline_s": {"value": {"bad key": 10}, "source": "ops"}},
            {"review_leg_deadline_s": {"value": {"local": 10}, "source": "ops", "extra": "x"}},
        ]
        for doc in bad_docs:
            with self.subTest(doc=doc):
                with self.assertRaises(ValueError):
                    accept_policy.parse_review_leg_deadlines(doc)

    def test_record_review_leg_failure_burns_lane_in_real_dispatch_failed_lanes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = ledger.Ledger(tmp)
            history.append_many([
                {"type": "claim", "node": "rev-2", "attempt": 1, "fence": 3, "status": "claimed", "timestamp": 100.0},
                {
                    "type": "route", "node": "rev-2", "attempt": 1, "fence": 3,
                    "lane": "local_rev_google_1", "placement": "local", "agent": "agy",
                    "model": "gemini-3-pro", "effort": "high", "account": "acct-1", "family": "google",
                    "timestamp": 101.0,
                },
                {
                    "type": "submit", "node": "rev-2", "node_type": "review", "attempt": 1, "fence": 3,
                    "status": "submitted", "state": "submitted", "placement": "local_rev_google_1",
                    "agent": "agy", "model": "gemini-3-pro", "effort": "high", "account": "acct-1",
                    "family": "google", "sample_ref": "ctx_rev_2_a1", "timestamp": 102.0,
                },
            ])
            rec = dispatch.record_review_leg_failure(
                history, "rev-2", reason="review_leg_timeout", attempt=1, dispatch_id="ctx_rev_2_a1", now=200.0,
            )
            self.assertEqual(rec["reason"], "review_leg_timeout")
            self.assertEqual(rec["status"], "failed")
            self.assertEqual(rec["attempt"], 1)
            self.assertEqual(rec["fence"], 3)
            self.assertEqual(rec["lane"], "local_rev_google_1")
            self.assertIn("review_leg_timeout", dispatch._REVIEW_DEAD_REASONS)

            events = history.read_events()
            self.assertEqual(dispatch.failed_lanes(events, "rev-2", 2, fence=4), {"local_rev_google_1"})
            self.assertEqual(dispatch.count_inflight_dispatches(events), 0)

    def test_overall_run_deadline_wins_when_shorter_than_leg_deadline(self) -> None:
        class _Clock:
            def __init__(self):
                self.now = 0.0

            def __call__(self):
                return self.now

            def sleep(self, dt):
                self.now += dt

        clock = _Clock()
        calls = []
        failures = []

        def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            calls.append((cmd[2], timeout))
            return json.dumps({"ok": True, "result": {"state": "running", "runId": "r1"}})

        def fail(reason, next_cmd=None, rc=1):
            failures.append(reason)
            raise RuntimeError(reason)

        with tempfile.TemporaryDirectory() as tmp:
            rfile = Path(tmp, "report.json")
            with self.assertRaises(RuntimeError):
                accept_policy.collect_local_review_aware(
                    "orca", "ctx_d1", rfile, 1.0, 3.0, {}, (tmp, "rev-1", 1),
                    run_ok=run_ok, fail=fail, review_time_left=lambda: None,
                    clock=clock, sleep=clock.sleep, leg_deadline_s=10.0,
                )
        self.assertEqual(failures, ["timed out waiting for ctx_d1 (state=running)"])
        self.assertFalse(any(kind == "worker-stop" for kind, _ in calls), calls)

    def test_worker_stop_failure_fails_closed_without_returning_leg_timeout(self) -> None:
        class _Clock:
            def __init__(self):
                self.now = 0.0

            def __call__(self):
                return self.now

            def sleep(self, dt):
                self.now += dt

        clock = _Clock()
        failures = []

        def fail(reason, next_cmd=None, rc=1):
            failures.append(reason)
            raise RuntimeError(reason)

        def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
            if cmd[2] == "worker-stop":
                fail(f"{step} failed: stop rejected")
            return json.dumps({"ok": True, "result": {"state": "running", "runId": "r1"}})

        with tempfile.TemporaryDirectory() as tmp:
            rfile = Path(tmp, "report.json")
            with self.assertRaises(RuntimeError):
                accept_policy.collect_local_review_aware(
                    "orca", "ctx_d1", rfile, 1.0, 20.0, {}, (tmp, "rev-1", 1),
                    run_ok=run_ok, fail=fail, review_time_left=lambda: None,
                    clock=clock, sleep=clock.sleep, leg_deadline_s=3.0,
                )
        self.assertEqual(failures, ["worker-stop ctx_d1 failed: stop rejected"])
        self.assertEqual(clock.now, 3.0)

    def test_resumed_expired_leg_checks_worker_show_once_before_stopping(self) -> None:
        class _Clock:
            def __init__(self):
                self.now = 0.0

            def __call__(self):
                return self.now

            def sleep(self, dt):
                self.now += dt

        for state, expected_reason in (("running", "review_leg_timeout"), ("succeeded", None)):
            with self.subTest(state=state):
                clock = _Clock()
                calls = []

                def run_ok(cmd, env, step, next_cmd, cwd=None, timeout=None):
                    calls.append(cmd[2])
                    if cmd[2] == "worker-show":
                        return json.dumps({"ok": True, "result": {"state": state, "runId": "r1"}})
                    if cmd[2] == "worker-stop":
                        return json.dumps({"ok": True, "result": {"stopped": True}})
                    return json.dumps({
                        "ok": True,
                        "result": {"messages": [{"type": "worker_done", "payload": {"dispatchId": "ctx_d1", "taskId": "t1", "outcome": "succeeded"}}]},
                    })

                with tempfile.TemporaryDirectory() as tmp:
                    sd = os.path.realpath(tmp)
                    rfile = Path(sd, "report.json")
                    if state == "succeeded":
                        vp = dispatch.exec_local.verdict_path_for(sd, "rev-1", "rev-1", 1)
                        os.makedirs(os.path.dirname(vp), exist_ok=True)
                        Path(vp).write_text("{}\n", encoding="utf-8")
                    got = accept_policy.collect_local_review_aware(
                        "orca", "ctx_d1", rfile, 1.0, 20.0, {}, (sd, "rev-1", 1),
                        run_ok=run_ok, fail=lambda r, *_: self.fail(r), review_time_left=lambda: None,
                        clock=clock, sleep=clock.sleep, leg_deadline_s=0.0,
                    )
                    self.assertEqual(got, expected_reason)
                if state == "running":
                    self.assertEqual(calls, ["worker-show", "worker-stop"])
                else:
                    self.assertEqual(calls, ["worker-show", "inbox"])

    def test_r4_real_cli_route_excludes_timed_out_lane_and_writer_and_sibling_families(self) -> None:
        """Real workro CLI route after record_review_leg_failure excludes timed-out lane, writer family, and sibling family."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            state_dir = str(root / "state")

            routing = {
                "ratings": [
                    {"id": "impl-codex", "source": "owner line", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0},
                    {"id": "rev-openai", "source": "owner line", "task_type": "review", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-5.4", "effort": "high", "priority": 0},
                    {"id": "rev-claude", "source": "owner line", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-opus-4-6", "effort": "high", "priority": 0},
                    {"id": "rev-agy-google", "source": "owner line", "task_type": "review", "agent": "agy", "family": "google", "group": "google", "model": "gemini-3-pro", "effort": "high", "priority": 0},
                    {"id": "rev-cursor-xai", "source": "owner line", "task_type": "review", "agent": "cursor", "family": "xai", "group": "xai", "model": "grok-4", "effort": "high", "priority": 1},
                ],
                "groups": {"openai": ["openai"], "anthropic": ["anthropic"], "google": ["google"], "xai": ["xai"]},
                "group_members": {"openai": ["acct-o1"], "anthropic": ["acct-a1"], "google": ["acct-g1"], "xai": ["acct-x1"]},
            }
            lanes = {
                "stages": [{"name": "review", "placement_constraint": "any"}],
                "lanes": [
                    {"id": "lane_codex_1", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17], "probe": "p", "source": "s"},
                    {"id": "lane_claude_1", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17], "probe": "p", "source": "s"},
                    {"id": "lane_agy_1", "agent": "agy", "account_lane": "agy", "placement": "local", "priority": 0, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17], "probe": "p", "source": "s"},
                    {"id": "lane_cursor_1", "agent": "cursor", "account_lane": "cursor", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17], "probe": "p", "source": "s"},
                ],
            }
            limits = {
                "freshness_s": {"value": 600, "source": "synth"},
                "local_workers": {"value": [2, 3], "source": "synth"},
                "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}, "source": "synth"},
                "external_procs": {"value": 12, "source": "synth"},
                "review_leg_deadline_s": {"value": {"local": 5}, "source": "synth"},
            }
            readings_map = {
                "lanes": {
                    "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                    "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
                    "agy": {"group": "google", "required_windows": ["5h", "7d"]},
                    "cursor": {"group": "xai", "required_windows": ["5h", "7d"]},
                },
                "providers": {},
            }
            for name, doc in (
                # A scoped ban: these fixtures run unrelated local claude and agy work on normal or policyless repositories.
                ("routing.json", {"native_cloud_local_ban": {"cursor": ["replay"]}, **routing}),
                ("lanes.json", lanes),
                ("limits.json", limits),
                ("readings-map.json", readings_map),
            ):
                (cfg_dir / name).write_text(json.dumps(doc), encoding="utf-8")

            snap = {
                "taken_at": datetime.now(timezone.utc).isoformat(),
                "accounts": [
                    {"lane": "codex", "account": "acct-o1", "family": "openai", "group": "openai", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None},
                    {"lane": "claude", "account": "acct-a1", "family": "anthropic", "group": "anthropic", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None},
                    {"lane": "agy", "account": "acct-g1", "family": "google", "group": "google", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None},
                    {"lane": "cursor", "account": "acct-x1", "family": "xai", "group": "xai", "paid": False, "state": "enough", "windows": {"5h": 80, "7d": 80}, "cooldown_until": None, "reset_at": None},
                ],
                "key_allow": [],
                "local": {"active_workers": 0, "external_procs": 2, "state": "enough"},
            }

            def invoke(*args, extra_env=None):
                env = {"WORKRO_CONFIG_DIR": str(cfg_dir), "WORKRO_STATE_DIR": state_dir, **(extra_env or {})}
                out, err = io.StringIO(), io.StringIO()
                with patch.dict(os.environ, env), patch("workro.cli.readings.snapshot", return_value=snap), redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(["--state-dir", state_dir, *args])
                return rc, [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()], err.getvalue()

            def intake_and_plan(nid, ho):
                p = root / f"{nid}.json"
                p.write_text(json.dumps(ho), encoding="utf-8")
                rc, rows, err = invoke("intake-handover", str(p))
                self.assertEqual(rc, 0, (rows, err))
                rc, rows, err = invoke("plan", nid)
                self.assertEqual(rc, 0, (rows, err))

            now_iso = "2026-12-17T00:00:00Z"
            intake_and_plan("w1", {
                "item_ref": "w1", "repo": REPO_KEY, "acceptance": ["true"], "risk_tier": "high",
                "handed_at": now_iso, "kind": "implement", "data_level": "normal",
                "source": {"plan_sha256": "a" * 64, "approval": "synth"}, "owned_files": ["note.txt"], "base_sha": "a" * 40,
            })
            rc, rows, err = invoke("next", extra_env={"WORKRO_NEXT_NODE": "w1"})
            self.assertEqual(rc, 0, (rows, err))
            history = ledger.Ledger(state_dir)
            history.append_many([
                {"type": "route", "node": "w1", "attempt": 1, "fence": 1, "lane": "lane_codex_1", "placement": "local", "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-o1", "family": "openai", "timestamp": 100.0},
                {"type": "submit", "node": "w1", "node_type": "implement", "attempt": 1, "fence": 1, "status": "submitted", "state": "submitted", "placement": "lane_codex_1", "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-o1", "family": "openai", "sample_ref": "ctx_w1", "sha": "a" * 40, "timestamp": 101.0},
                {"type": "receipt", "node": "w1", "node_type": "implement", "attempt": 1, "fence": 1, "status": "completed", "state": "completed", "exit_code": 0, "placement": "lane_codex_1", "agent": "codex", "model": "gpt-5.4", "effort": "high", "account": "acct-o1", "family": "openai", "sample_ref": "ctx_w1", "commit": TIP_SHA, "timestamp": 102.0},
            ])

            for nid, role in (("rev1", "blind_primary"), ("rev2", "blind_secondary")):
                intake_and_plan(nid, {
                    "item_ref": nid, "repo": REPO_KEY, "acceptance": ["review"], "risk_tier": "high",
                    "handed_at": now_iso, "kind": "review", "data_level": "normal", "base_sha": "a" * 40,
                    "review_role": role, "writer_node": {"id": "w1", "type": "implement", "risk": "high", "actual_family": "openai", "mainline": "w1"},
                })

            # Primary seat completes on anthropic (lane_claude_1).
            rc, rows, err = invoke("next", extra_env={"WORKRO_NEXT_NODE": "rev1"})
            self.assertEqual(rc, 0, (rows, err))
            p_fence = rows[0]["fence"]
            rc, rows, err = invoke("route", "rev1")
            self.assertEqual(rc, 0, (rows, err))
            self.assertEqual(rows[0]["decision"]["family"], "anthropic")
            history.append_many([
                {"type": "submit", "node": "rev1", "node_type": "review", "attempt": 1, "fence": p_fence, "status": "submitted", "state": "submitted", "placement": "lane_claude_1", "agent": "claude", "model": "claude-opus-4-6", "effort": "high", "account": "acct-a1", "family": "anthropic", "sample_ref": "ctx_rev1", "timestamp": 110.0},
                {"type": "receipt", "node": "rev1", "node_type": "review", "attempt": 1, "fence": p_fence, "status": "completed", "state": "completed", "exit_code": 0, "placement": "lane_claude_1", "agent": "claude", "model": "claude-opus-4-6", "effort": "high", "account": "acct-a1", "family": "anthropic", "sample_ref": "ctx_rev1", "timestamp": 111.0},
            ])

            # Secondary seat routes to google (lane_agy_1), submits, then times out with review_leg_timeout.
            rc, rows, err = invoke("next", extra_env={"WORKRO_NEXT_NODE": "rev2"})
            self.assertEqual(rc, 0, (rows, err))
            s_fence = rows[0]["fence"]
            rc, rows, err = invoke("route", "rev2")
            self.assertEqual(rc, 0, (rows, err))
            self.assertEqual(rows[0]["decision"]["lane_id"], "lane_agy_1")
            self.assertEqual(rows[0]["decision"]["family"], "google")
            history.append({
                "type": "submit", "node": "rev2", "node_type": "review", "attempt": 1, "fence": s_fence,
                "status": "submitted", "state": "submitted", "placement": "lane_agy_1", "agent": "agy",
                "model": "gemini-3-pro", "effort": "high", "account": "acct-g1", "family": "google",
                "sample_ref": "ctx_rev2_a1", "timestamp": 120.0,
            })
            dispatch.record_review_leg_failure(
                history, "rev2", reason="review_leg_timeout", attempt=1, dispatch_id="ctx_rev2_a1", now=125.0,
            )

            # Reclaim rev2 and reroute: must skip lane_agy_1 (timed out), openai (writer), anthropic (sibling) -> picks lane_cursor_1 (xai).
            rc, rows, err = invoke("next", extra_env={"WORKRO_NEXT_NODE": "rev2"})
            self.assertEqual(rc, 0, (rows, err))
            self.assertEqual(rows[0]["attempt"], 2)
            rc, rows, err = invoke("route", "rev2")
            self.assertEqual(rc, 0, (rows, err))
            self.assertEqual(rows[0]["decision"]["lane_id"], "lane_cursor_1")
            self.assertEqual(rows[0]["decision"]["family"], "xai")
            excluded = rows[0]["decision"].get("excluded") or []
            self.assertTrue(
                any(item.get("cand") == "lane_agy_1" and "dispatch_failed" in str(item.get("reason")) for item in excluded),
                excluded,
            )

    def test_wait_remote_orca_review_leg_respects_environment_run_deadline_and_terminal_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(os.path.realpath(tmp))
            (cfg_dir / "local-exec.json").write_text(json.dumps({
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
            }), encoding="utf-8")
            sub_ev = {
                "placement": "remote-a",
                "agent": "grok",
                "sample_ref": "ctx_remunit01",
                "reason": "orca_env:remote-a-env;attempt_task=0",
            }
            self.assertTrue(accept_policy.is_remote_orca_review_submit(sub_ev, "remote-a"))
            self.assertFalse(accept_policy.is_remote_orca_review_submit({"placement": "agy_cloud", "agent": "agy"}, "agy_cloud"))
            self.assertFalse(accept_policy.is_remote_orca_review_submit({"placement": "remote-a", "agent": "agy"}, "remote-a"))

            calls: list[list[str]] = []
            reason, rel = accept_policy.wait_remote_orca_review_leg(
                cfg_dir, {**sub_ev, "reason": "orca_env:other-env;attempt_task=0"}, "ctx_remunit01", 1.0, 120.0, {},
                run_ok=lambda cmd, *a, **kw: calls.append(cmd) or "",
                sh=lambda cmd, *a, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
                fail=lambda r, *_: self.fail(r),
                review_time_left=lambda: None,
                leg_deadline_s=60.0,
            )
            self.assertEqual((reason, rel, calls), (None, False, []))

            # When worker-show reports succeeded before deadline, hand off to workro collect without worker-stop.
            calls.clear()
            def _sh_done(cmd, env, cwd=None, timeout=None):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "ok": True, "result": {"dispatchId": "ctx_remunit01", "state": "succeeded", "waitingOnHuman": False},
                }), "")
            reason, rel = accept_policy.wait_remote_orca_review_leg(
                cfg_dir, sub_ev, "ctx_remunit01", 1.0, 120.0, {},
                run_ok=lambda cmd, *a, **kw: self.fail(f"unexpected run_ok {cmd}"),
                sh=_sh_done,
                fail=lambda r, *_: self.fail(r),
                review_time_left=lambda: None,
                leg_deadline_s=5.0,
            )
            self.assertEqual((reason, rel), (None, False))
            self.assertEqual([c[2] for c in calls], ["worker-show"])

            # When overall run deadline is shorter than leg deadline, overall timeout wins without worker-stop.
            now = [0.0]
            failures: list[str] = []
            calls.clear()
            def _sh_running(cmd, env, cwd=None, timeout=None):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "ok": True, "result": {"dispatchId": "ctx_remunit01", "state": "running", "waitingOnHuman": False},
                }), "")
            def _fail(r, *a):
                failures.append(r)
                raise RuntimeError(r)
            with self.assertRaises(RuntimeError):
                accept_policy.wait_remote_orca_review_leg(
                    cfg_dir, sub_ev, "ctx_remunit01", 1.0, 3.0, {},
                    run_ok=lambda cmd, *a, **kw: self.fail(f"unexpected run_ok {cmd}"),
                    sh=_sh_running,
                    fail=_fail,
                    review_time_left=lambda: None,
                    clock=lambda: now[0],
                    sleep=lambda dt: now.__setitem__(0, now[0] + dt),
                    leg_deadline_s=10.0,
                )
            self.assertEqual(failures, ["timed out waiting for ctx_remunit01 (state=running)"])
            self.assertFalse(any(c[2] == "worker-stop" for c in calls), calls)

    def test_review_leg_remaining_s_subtracts_submit_elapsed_for_fresh_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(os.path.realpath(tmp))
            (cfg_dir / "limits.json").write_text(json.dumps({
                "review_leg_deadline_s": {"value": {"local": 5}, "source": "synth"},
            }), encoding="utf-8")
            with patch.object(accept_policy.time, "time", return_value=1_800_000_004.0):
                rem = accept_policy.review_leg_remaining_s(
                    cfg_dir, "local", pending_sub=False, sub_ev={"timestamp": 1_800_000_000.0},
                )
            self.assertEqual(rem, 1.0)


if __name__ == "__main__":
    unittest.main()
