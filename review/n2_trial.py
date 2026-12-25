"""Run from a checkout root: PYTHONPATH=src python3 -B b2.py [cursor|claude] [dead|refused].
Cloud review on a lane in its trial fails; then the real CLI routes a new writer rated only for that lane.
Exit 0 when the writer is refused in the trial and routed outside it."""
import json, sys, time
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, timezone
sys.path[:0] = ["src", "."]
from tests import test_s9_claude_cloud_review_backup as T, test_cursor_cloud as C, test_cursor_refusal as R
from workro import entry_sweep
KIND = sys.argv[1] if len(sys.argv) > 1 else "cursor"
HOW = sys.argv[2] if len(sys.argv) > 2 else "dead"
class X(T.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self): pass
def case(trial):
    x = X(); x.setUp()
    srv = R._LoopbackServer(lambda raw, i: (200, {}, b'{"id":"bc_cur_001"}') if HOW == "dead" else (400, {}, b'{"error":{"code":"invalid_argument"}}'))
    try:
        cur = KIND == "cursor"; lane = KIND + "-cloud"
        p = x.config_dir / "local-exec.json"; d = json.loads(p.read_text())
        d[KIND + "_cloud"]["wait_timeout_s"] = 2
        if cur:
            script = C.CursorCloudAdapterTests._make_real_cursor_dispatch_copy(x, srv.port, synth_key="synth-key-not-real", tag="b")
            d["cursor_cloud"].update(dispatch_script=str(script), environments={})
        p.write_text(json.dumps(d))
        kw = dict(review_placement="cursor_cloud", review_lane=lane, review_agent="cursor", review_model=T._CURSOR_MODEL, review_family="cursor", review_account="acct-c1") if cur else {}
        led, _, _ = x._setup_claimed_routed_review(writer_worktree=x._make_clean_writer_checkout("writer"), **kw)
        now = time.time()
        lp = x.config_dir / "lanes.json"; ld = json.loads(lp.read_text())
        # a pause that ended two hours ago puts the lane in its 24 h trial
        if trial: next(q for q in ld["lanes"] if q["id"] == lane)["paused_until"] = datetime.fromtimestamp(now - 7200, timezone.utc).isoformat()
        lp.write_text(json.dumps(ld))
        x.spec_file.write_text("spec\n")
        first = x.invoke("dispatch", "rev-1", "--spec-file", str(x.spec_file))[1][0]
        if first.get("status") == "submitted": first = x.invoke("collect", "rev-1")[1][0]
        rp = x.config_dir / "routing.json"; rd = json.loads(rp.read_text())
        rd["ratings"] = [q for q in rd["ratings"] if q["task_type"] == "review"] + [dict(rd["ratings"][0], id="impl-x", task_type="implement", effort="high", agent=KIND, family="cursor" if cur else "anthropic", group="cursor" if cur else "anthropic", model=T._CURSOR_MODEL if cur else T._MODEL)]
        rd["model_tiers"] = {T._CURSOR_MODEL: "L", T._MODEL: "L"}; rd["tier_table"] = []; rp.write_text(json.dumps(rd))
        mp = x.config_dir / "readings-map.json"; m = json.loads(mp.read_text()); m["lanes"]["cursor"] = {"group": "cursor", "required_windows": ["5h", "7d"]}; mp.write_text(json.dumps(m))
        def snap(**k): return {"taken_at": datetime.now(timezone.utc).isoformat(), "key_allow": [], "local": {"state": "enough", "external_procs": 0}, "accounts": [T.account("acct-o1", lane="codex", family="openai", group="openai"), T.account("acct-a1", lane="claude", family="anthropic", group="anthropic"), T.account("acct-c1", lane="cursor", family="cursor", group="cursor")]}
        ho = {"item_ref": "impl-9", "repo": x.REPO, "acceptance": ["Do"], "risk_tier": "small", "handed_at": "2026-12-25T00:00:00Z", "owned_files": ["src/other.py"], "est_lines": 40, "source": {"plan_sha256": x.PLAN_SHA, "approval": "a"}, "kind": "implement", "data_level": "normal", "base_sha": x.base_sha}
        hf = x.root / "h9.json"; hf.write_text(json.dumps(ho))
        with patch("workro.cli.readings.snapshot", side_effect=snap):
            for a in (["intake-handover", str(hf)], ["plan", "impl-9"], ["next"]): x.invoke(*a)
            out = x.invoke("route", "impl-9")[1][0]
        row = [e.get("reason") for e in led.read_events() if e.get("node") == "rev-1" and e["type"] == "receipt"][-1:]
        print(f"{KIND} {HOW} trial={trial}: review {first.get('status')}/{first.get('reason')} row={row}; writer route: {out.get('reason')} lane={(out.get('decision') or {}).get('lane_id')} {out.get('excluded') or ''}")
        return out.get("reason")
    finally: srv.close(); x.doCleanups(); x.tearDown()
a, b = case(True), case(False)
j = {"phase": "drive", "status": "refused", "reason": "ship: no_legal_candidate (cursor-cloud/composer-2.5: lane_paused)"}
print("workro go resumes this stop by itself on its supply budget:", entry_sweep._supply_resume(j))
sys.exit(0 if a == "no_legal_candidate" and b != a else 1)
