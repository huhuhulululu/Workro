"""Run from the root of a checkout: PYTHONPATH=src python3 -B <this file> [cursor_cloud|claude_cloud]
Real CLI, real git, real node_driver. Only the vendor and one ENOSPC on the verdict file are stand-ins.
Exit 0: the pushed REJECT was lost. Exit 1: the resume reads it."""
import errno, json, os, subprocess, sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_claude_cloud_review_backup as t
from workro import cursor_cloud, exec_local, slot_hold
from workro.ledger import Ledger

PL = sys.argv[1] if len(sys.argv) > 1 else "cursor_cloud"
class Stop(Exception): pass
class Claimed(Exception): pass

class Case(t.ClaudeCloudReviewDispatchAndCollectTests):
    def runTest(self):
        kw = dict(review_placement="cursor_cloud", review_lane="cursor-cloud", review_agent="cursor",
                  review_model=t._CURSOR_MODEL, review_family="cursor", review_account="acct-c1") if PL == "cursor_cloud" else {}
        self._setup_claimed_routed_review(writer_worktree=self._make_clean_writer_checkout("writer"), **kw)
        _, disp, sub = self._dispatch_claude_review_via_cli()
        if not disp.get("dispatched"):
            print("no dispatch:", disp.get("reason")); os._exit(3)
        self._push_commit(sub["branch"], parent_ref=self.receipt_sha, files={sub["review_verdict_file"]:
                          self._verdict_bytes("REJECT", sub["review_nonce"], self.receipt_sha, ["- broken"])}, tag="rej")
        _, mono, slp = self._fake_clock(0.0)
        collect = partial(cursor_cloud.collect_cursor_cloud_review, now=1700000000.0, monotonic_fn=mono, sleep_fn=slp)
        real, hits, answers = exec_local._atomic_write_bytes, [], []
        ex_path = lambda p: "verdict" in os.path.basename(p) or "verdict" in p
        def write(path, data):
            if ex_path(path) and not hits:
                hits.append(path); raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, data)
        rows = lambda: [e for e in Ledger(self.state).read_events() if e.get("node") == "rev-1" and e.get("type") == "receipt"]
        def sh(cmd, env, timeout=None):
            code, out, _ = self.invoke(*cmd[1:])
            answers.append((out[0].get("outcome"), out[0].get("reason")))
            return subprocess.CompletedProcess(cmd, code, json.dumps(out[0]), "")
        def run_json(cmd, *a, **k):
            code, out, _ = self.invoke(*cmd[1:])
            if cmd[1] == "next": raise Claimed(out[0])
            return out[0]
        def fail(reason, next_cmd=None, rc=1): raise Stop(f"{reason} | next: {next_cmd}")
        def drive(retry=False):
            h = Ledger(self.state)
            opts = SimpleNamespace(est_lines=None, retry_failed=retry, timeout=60.0, poll_interval=5.0, implement_placement=None)
            d = slot_hold.node_driver(opts, h, str(self.config_dir), {}, ["workro"], ["workro", "status"], ["resume"], self.root, "orca",
                "impl-1", [None], {}, self.root / "review.json", 60, SimpleNamespace(review_deadline=None), None, False,
                batch_route_lock=None, review_time_left=lambda: None, fmt_cmd=lambda c, _: " ".join(c), fail=fail, run_json=run_json,
                sh=sh, run_ok=fail, collect_local=fail, pinned_env=dict, publish_review=lambda: None,
                writer_revision=lambda: ("a" * 40, ""), clock=mono, sleep=slp)
            try: return "returned " + str(d("rev-1", {"kind": "review", "item_ref": "rev-1", "repo": "org/product"}, lambda *a: "x\n"))
            except Stop as e: return "STOP " + str(e)
            except Claimed as e: return "NEW REVIEWER claimed, attempt " + str(e.args[0].get("attempt"))
        with patch.object(cursor_cloud, "collect_cursor_cloud_review", collect), patch.object(exec_local, "_atomic_write_bytes", write):
            first = drive(); n = len(rows()); second = drive(); third = drive(True)
        r = rows()
        print("collect answers:", answers, "| fault hit:", len(hits), "| receipts after fault:", n)
        print("drive 1:", first); print("resume :", second); print("--retry-failed:", third)
        lost = bool(hits) and not any(e.get("review_verdict") == "reject" for e in r)
        print("RESULT:", "REJECT LOST" if lost else "REJECT KEPT", "receipt reason:", [e.get("reason") for e in r])
        self.lost = lost
c = Case(); c.lost = None
res = c.run()
for _, tb in res.errors + res.failures: print(tb, file=sys.stderr)
sys.exit(2 if c.lost is None else 0 if c.lost else 1)
