"""High risk: one failed fetch of a pushed REJECT, a silent parallel reviewer, then the resume.

Real: review_revision (thread pool), node_driver, the CLI (collect, next, dispatch, accept), git.
Stand-ins: clock, vendor scripts, one failed `git fetch`, the silent second reviewer, the route row of attempt 2.
Usage from the root of a checkout: PYTHONPATH=src python3 -B a3.py [claude_cloud]
"""
import io, json, os, subprocess, sys, threading, unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path[:0] = ["src", "."]
from tests import test_s9_claude_cloud_review_backup as T
from workro import accept_policy, cursor_cloud, slot_hold

PLACE = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
LIMIT, T0 = 30.0, 1700000000.0
seen = {}


class Demo(T.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        writer = self._make_clean_writer_checkout("writer")
        kw = {} if PLACE == "claude_cloud" else dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor", review_model=T._CURSOR_MODEL, review_family="cursor", review_account="acct-c1")
        history, _, fence = self._setup_claimed_routed_review(writer_worktree=writer, **kw)
        _, disp, sub = self._dispatch_claude_review_via_cli(now=T0)
        push = lambda word, s: self._push_commit(s["branch"], parent_ref=self.receipt_sha, tag=word, files={
            s["review_verdict_file"]: self._verdict_bytes(word, s["review_nonce"], self.receipt_sha, ["- broken"] if word == "REJECT" else None)})
        push("REJECT", sub)
        self.now, log, ended = T0 + 5, [], threading.Event()  # pushed and read well inside the limit
        lost = [1]
        real = cursor_cloud.accept._invoke_runner

        def runner(fn, argv, **k):
            if "fetch" in argv and lost:
                lost.pop(); return None, "timeout"
            return real(fn, argv, **k)

        def tick(s): self.now += s

        def collect(*a, _real=cursor_cloud.collect_cursor_cloud_review, **k):
            return _real(*a, **k, now=self.now, monotonic_fn=lambda: self.now, sleep_fn=tick)

        def sh(cmd, env, cwd=None, timeout=None):
            with patch.dict(os.environ, {k: v for k, v in env.items() if k == "WORKRO_NEXT_NODE"}):
                code, rows, _ = self.invoke(*cmd[3:])
            log.append((cmd[3], round(self.now - T0), rows[0].get("reason"), rows[0].get("retryable")))
            return subprocess.CompletedProcess(cmd, code, json.dumps(rows[0]), "")

        def run_json(cmd, env, *_a, **_k):
            if cmd[3] == "next":
                doc = json.loads(sh(cmd, env).stdout); self.claim = doc; return doc
            if cmd[3] == "route":  # the other cloud lane, as after any dead review
                row = dict(type="route", node="rev-1", attempt=self.claim["attempt"], fence=self.claim["fence"], lane="claude-cloud",
                           placement="claude_cloud", agent="claude", model=T._MODEL, effort="high", account="acct-a1", family="anthropic")
                history.append(row); return {"decision": row}
            if cmd[3] == "dispatch":
                _, doc, s2 = self._dispatch_claude_review_via_cli(now=self.now)
                log.append(("dispatch", round(self.now - T0), s2.get("lane"), None)); push("APPROVE", s2)
                return doc
            return {}

        def fail(reason, *_a): log.append(("STOP", round(self.now - T0), reason, None)); raise SystemExit(1)

        def run():
            base = ["workro", "--state-dir", history.state_dir]
            run_dir = self.root / "run"; run_dir.mkdir(exist_ok=True)
            opts = SimpleNamespace(est_lines=None, retry_failed=False, timeout=3600.0, poll_interval=5.0, implement_placement=None)
            drive1 = slot_hold.node_driver(
                opts, history, str(self.config_dir), {}, base, [*base, "status"], ["resume"], run_dir, "orca", "impl-1", [None], {},
                run_dir / "review.json", 60, SimpleNamespace(review_deadline=None), None, False, batch_route_lock=None,
                review_time_left=lambda: None, fmt_cmd=lambda c, _d: " ".join(c), fail=fail, run_json=run_json, sh=sh, run_ok=self.fail,
                collect_local=self.fail, pinned_env=dict, publish_review=lambda: None, writer_revision=lambda: ("a" * 40, ""),
                clock=lambda: self.now, sleep=tick)

            def drive(review, handover, spec, on_routed):
                if not review.endswith("blind_primary"):  # started 1 s after the primary, never delivers
                    ended.wait(50); self.now = max(self.now, T0 + 1 + LIMIT)
                    log.append(("secondary ends", round(self.now - T0), None, None)); raise SystemExit(1)
                try: return drive1("rev-1", {**handover, "item_ref": "rev-1"}, spec, on_routed)
                finally: ended.set()
            ended.clear()
            try:
                accept_policy.review_revision(
                    history, run_dir / "s.json", {}, "run-rev", (self.REPO, self.base_sha, self.receipt_sha), "t", writer=("impl-1", "high", "openai"),
                    writer_worktree=None, handed_at=T._NOW_ISO, data_level="normal", goal="g", allowed_files=[], verify_commands=[], drive=drive, budget=str)
            except (SystemExit, accept_policy.ReviewRejected, accept_policy.ReviewNeedsHuman) as exc:
                log.append(("pool ended", round(self.now - T0), type(exc).__name__, None))
            except Exception as exc:  # latest_node of the renamed slot has no rows once the drive succeeded
                log.append(("drive done", round(self.now - T0), type(exc).__name__, None))

        with patch.object(cursor_cloud, "collect_cursor_cloud_review", collect), patch.object(cursor_cloud.accept, "_invoke_runner", side_effect=runner):
            run()
            first = [e for e in history.read_events() if e.get("node") == "rev-1" and e.get("type") == "receipt"]
            if not first:
                self.now += 125  # the sweep waits two minutes
                run()
        rows = [e for e in history.read_events() if e.get("node") == "rev-1" and e.get("type") == "receipt"]
        seen["log"], seen["rows"] = log, [(e["attempt"], e["reason"]) for e in rows]
        seen["accepted"] = self.invoke("accept", "rev-1")[1][0].get("accepted")


res = unittest.TextTestRunner(stream=io.StringIO()).run(Demo())
for _, tb in res.errors + res.failures: print(tb)
if os.environ.get("A3_LOG"): print(*seen.get("log", []), sep="\n")
rows = seen.get("rows", [])
wrong = (1, "review_verdict_late") in rows and rows[-1][1] == "review_approved" and seen.get("accepted") is True
print(f"{PLACE}: REJECT pushed in time; receipts {rows}; review accepted: {seen.get('accepted')}")
print("WRONG: the REJECT was lost to one failed fetch and another reviewer's APPROVE counts" if wrong else "not shown")
raise SystemExit(0 if wrong else 1)
