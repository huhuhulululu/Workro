"""Run from a checkout root: PYTHONPATH=src python3 -B d2.py [publish_seconds]. Exit 0 = the high-risk run stops for a person.
Real: review_revision, node_driver, run_json, CLI processes for every step, cursor-dispatch.sh. Stand-ins: vendor (HTTP 429), readings snapshot, pause length."""
import copy, importlib.machinery, importlib.util, json, os, subprocess, sys, threading, time
from datetime import datetime, timezone
from types import SimpleNamespace as NS
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as s9, test_review_round_siblings as sib, test_cursor_cloud as ct, test_cursor_refusal as rt
from workro import accept_policy, slot_hold
from workro.ledger import Ledger
PUBLISH = float(sys.argv[1]) if len(sys.argv) > 1 else 0.0
ldr = importlib.machinery.SourceFileLoader("wr", os.path.join(os.getcwd(), "bin/workro-run"))
W = importlib.util.module_from_spec(importlib.util.spec_from_loader("wr", ldr)); ldr.exec_module(W)
LANES = [("cursor-cloud", "cursor", "cursor_cloud"), ("agy-cloud", "agy", "agy_cloud"), ("grok-local", "grok", "local")]
class Seated(Exception): pass
class T(s9.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        server = rt._LoopbackServer(lambda raw, i: (429, {}, b'{"error":{"code":"rate_limited"}}')); self.addCleanup(server.close)
        script = ct.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(self, server.port, synth_key="synth-key-not-real", tag="d2")
        docs, snap = sib._config_bundle(); cfg = self.config_dir
        docs["lanes.json"]["lanes"] = [{"id": i, "agent": a, "account_lane": a, "placement": p, "priority": n, "key": "direct", "status": "live",
            "entry": "e", "submit_point": "s", "reject_codes": [17], "probe": "p", "source": "plan"} for n, (i, a, p) in enumerate(LANES)]
        for r in docs["routing.json"]["ratings"]:
            if r["family"] == "cursor": r["effort"] = "medium"
        for name, doc in docs.items(): (cfg / name).write_text(json.dumps(doc))
        lim = json.loads((cfg / "limits.json").read_text()); lim["placement_exec_hosts"] = {p: "" for p in ("agy_cloud", "cursor_cloud", "claude_cloud")}; (cfg / "limits.json").write_text(json.dumps(lim))
        le = json.loads((cfg / "local-exec.json").read_text()); le["cursor_cloud"].update(dispatch_script=str(script), environments={}); (cfg / "local-exec.json").write_text(json.dumps(le))
        snap["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": snap["taken_at"], "reason": None}
        snapf = self.root / "snap.json"
        def machine(full):
            snap["local"] = {"active_workers": 3 if full else 0, "external_procs": 1, "state": "saturated" if full else "enough"}
            tmp = self.root / "snap.tmp"; tmp.write_text(json.dumps(snap)); os.replace(tmp, snapf)
        machine(True)
        wrap = self.root / "c.py"
        wrap.write_text("import sys,json\nfrom datetime import datetime,timezone\nfrom unittest.mock import patch\nfrom workro import cli\n"
            f"s=json.load(open({str(snapf)!r})); s['taken_at']=datetime.now(timezone.utc).isoformat()\n"
            "with patch('workro.cli.readings.snapshot',return_value=s): sys.exit(cli.main(sys.argv[1:]))\n")
        env = {**os.environ, "PYTHONPATH": os.path.join(os.getcwd(), "src"), "WORKRO_CONFIG_DIR": str(cfg), "WORKRO_STATE_DIR": self.state}
        base = [sys.executable, "-B", str(wrap), "--state-dir", self.state]
        t0, log, decided, waits = time.monotonic(), [], threading.Event(), []
        def sh(cmd, e, timeout=None):
            verb, node = cmd[len(base)], (cmd[len(base) + 1] if len(cmd) > len(base) + 1 else "")
            seat = threading.current_thread().name
            if verb == "dispatch":
                lane = [x for x in Ledger(self.state).read_events() if x.get("type") == "route" and x.get("node") == node][-1]["lane"]
                if lane != "cursor-cloud":
                    log.append((node, f"seated on {lane}"))
                    if "secondary" in node: decided.wait(40)      # google works while the primary goes on
                    else: decided.set()
                    raise Seated(lane)
            p = subprocess.run(cmd, env={**env, **e}, capture_output=True, text=True, timeout=timeout)
            try: d = json.loads(p.stdout.splitlines()[-1])
            except Exception: d = {"reason": p.stderr[-300:]}
            log.append((round(time.monotonic() - t0, 1), verb, node[-9:], p.returncode, (d.get("decision") or {}).get("lane_id") or d.get("failure_class") or d.get("reason")))
            return p
        def pause(s):                                             # the machine is free again after two pauses
            waits.append(s); time.sleep(0.5)
            if len(waits) >= 2: machine(False)
        W.sh, W.time = sh, NS(monotonic=time.monotonic, sleep=pause, time=time.time)
        stops = []
        def fail(msg, *a, **k): stops.append(msg); decided.set(); raise SystemExit(1)
        W.fail = fail; W.review_time_left = lambda: None
        run_json = W.run_json
        ho = self.root / "w.json"
        ho.write_text(json.dumps({"item_ref": "w", "repo": self.REPO, "acceptance": ["x"], "risk_tier": "high", "handed_at": sib.HANDED_AT, "kind": "implement", "data_level": "normal",
            "base_sha": self.base_sha, "source": {"plan_sha256": self.PLAN_SHA, "approval": "workro-run:w"}, "owned_files": ["src/app.py"]}))
        for c in (["intake-handover", str(ho)], ["plan", "w"], ["next"]): r = sh([*base, *c], {}); assert r.returncode == 0, (r.stdout, r.stderr)
        L = Ledger(self.state); c = json.loads(r.stdout.splitlines()[-1])
        com = dict(node="w", graph="w", feature="w", node_type="implement", attempt=c["attempt"], fence=c["fence"], placement="local", lane="codex-local", agent="codex", model="gpt-5.4", effort="high",
                   account="acct-oai-1", family="openai", repo=self.REPO, sha=self.base_sha, branch=self.writer_branch, sample_ref="ctx_w", timestamp=time.time())
        L.append_many([dict(com, type="submit", status="submitted", state="submitted", worktree_path=str(self._make_clean_writer_checkout("writer"))),
                       dict(com, type="receipt", status="completed", state="completed", exit_code=0, commit=self.receipt_sha)])
        run_dir = self.root / "run"; run_dir.mkdir(); rs = run_dir / "review-state.json"; state = {}
        a = NS(est_lines=None, retry_failed=False, timeout=60.0, poll_interval=1.0, implement_placement=None)
        drive = slot_hold.node_driver(a, L, str(cfg), {}, base, [*base, "status"], ["resume"], run_dir, "orca", "w", [None], state, rs, 600, NS(review_deadline=None), None, False,
            batch_route_lock=None, review_time_left=lambda: None, fmt_cmd=lambda c, _: " ".join(map(str, c or [])), fail=fail, run_json=run_json, sh=sh, run_ok=fail, collect_local=fail,
            pinned_env=lambda *x: {}, publish_review=lambda: time.sleep(PUBLISH), writer_revision=lambda: (self.base_sha, ""), clock=time.monotonic, sleep=time.sleep)
        try:
            accept_policy.review_revision(L, rs, state, "w-rev", (self.REPO, self.base_sha, self.receipt_sha), "target", writer=("w", "high", "openai"), writer_worktree=None,
                handed_at=sib.HANDED_AT, data_level="normal", goal="g", allowed_files=["src/app.py"], verify_commands=["true"], drive=drive, budget=lambda p: "1h")
        except Seated as s: end = f"primary seated on {s}"
        except SystemExit: end = "STOP"
        for row in log[3:]: print("  ", row)
        self.bad = any("all_lanes_failed" in s for s in stops)
        print(f"vendor starts={len(server.bodies)} pauses={len(waits)} result={end} stops={stops}")
t = T(); t.setUp()
try: t.runTest()
finally: t.tearDown(); t.doCleanups()
print("WRONG: high-risk run stops with all_lanes_failed, a person must resume" if t.bad else "OK: the seat waits for the local reviewer and goes on"); sys.exit(0 if t.bad else 1)
