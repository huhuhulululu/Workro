from __future__ import annotations

import json, tempfile, unittest
from pathlib import Path
from workro import entry_ship
from workro.ledger import Ledger

R, B, H1, H2, M1 = "org/demo", "b" * 40, "c" * 40, "d" * 40, "e" * 40


def _pr(head, *, merged=False, merge=M1, closed=False):
    return {"state": "closed" if closed else "open", "merged": merged, "head": {"sha": head}, "merge_commit_sha": merge if merged else None}


def _j(ch, **kw):
    return {"repo": R, "children": ch, "merges": {}, "hosts": [], "origin": None, **kw}


class D:
    def __init__(self):
        self.prs, self.sig, self.ship_calls = {}, "signed", []
        self.rc, self.tail, self.deploy_reason = 0, "", "ok"
        self.resume, self.dep_cmd = "workro resume --run r1", "deploy-tool COMMIT"

    def pull(self, repo, pr):
        return self.prs[pr]

    def request_signature(self, repo, pr, head, risk):
        return {"state": self.sig}

    def ship(self, argv):
        self.ship_calls.append(list(argv))
        return self.rc, self.tail

    def deploy(self, repo, commit, record):
        record("host-a", {"ok": True, "reason": "ok", "commit": commit, "pointer": commit, "drift": False,
                          "start_check_enforced": True, "release_sha256": "a" * 64})
        return self.deploy_reason

    def deploy_command(self, c):
        return self.dep_cmd.replace("COMMIT", c)

    def resume_command(self):
        return self.resume

    def notify(self, *_):
        pass


def _child(run, spec, pr=7, head=H1, risk="normal"):
    Path(spec).write_text(json.dumps({"allowed_files": ["src/a.py"]}), encoding="utf-8")
    eng = Path(run) / "engine"
    eng.mkdir(parents=True, exist_ok=True)
    ld = Ledger(str(eng))
    ld.append({"type": "submit", "node": "rev-1", "node_type": "review", "status": "submitted", "timestamp": 1, "attempt": 1, "fence": 1})
    ld.append({"type": "receipt", "node": "rev-1", "node_type": "review", "status": "completed", "exit_code": 0,
               "report_path": "reports/rev-1.json", "timestamp": 2})
    ld.append({"type": "accept", "node": "rev-1", "node_type": "review", "status": "accepted", "commit": B, "sha": head, "timestamp": 3})
    return {"pr": pr, "head": head, "base_sha": B, "risk": risk, "spec": spec, "child_run": run, "task": "t1"}


class EntryShipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run = Path(self.tmp.name) / "run"
        self.run.mkdir()

    def test_signature_ship_resume(self):
        ch = _child(f"{self.tmp.name}/c1", str(self.run / "s1.json"))
        d = D()
        d.prs[7], d.sig = _pr(H1), "awaiting_signature"
        self.assertEqual(entry_ship.run(self.run, _j([ch]), deps=d)["reason"], "awaiting_signature")
        self.assertEqual(d.ship_calls, [])
        d.sig, n = "signed", {"i": 0}

        def pull(_r, _p):
            n["i"] += 1
            return _pr(H1, merged=True, merge=M1) if n["i"] > 1 else _pr(H1)

        d.pull = pull
        r = entry_ship.run(self.run, _j([ch]), deps=d)
        self.assertEqual((r["updates"]["merges"]["7"], len(d.ship_calls)), (M1, 1))
        d2 = D()
        d2.prs[7] = _pr(H1, merged=True, merge=M1)
        self.assertEqual((entry_ship.run(self.run, _j([ch]), deps=d2)["updates"]["merges"]["7"], d2.ship_calls), (M1, []))

    def test_ship_outcomes(self):
        ch = _child(f"{self.tmp.name}/c1", str(self.run / "s1.json"))
        d = D()
        d.prs[7], d.rc, d.tail = _pr(H1), 1, "gate_failed"
        d.pull = lambda _r, _p: _pr(H1, merged=True, merge=M1)
        self.assertEqual(entry_ship.run(self.run, _j([ch]), deps=d)["updates"]["merges"]["7"], M1)
        d2 = D()
        d2.prs[7], d2.rc, d2.tail = _pr(H1), 1, "nope"
        self.assertTrue(entry_ship.run(Path(self.tmp.name) / "b", _j([ch]), deps=d2)["reason"].startswith("ship_refused"))
        d3 = D()
        d3.prs[7] = _pr("9" * 40)
        self.assertEqual(entry_ship.run(Path(self.tmp.name) / "hm", _j([ch]), deps=d3)["reason"], "head_moved")

    def test_high_two_child_deploy_notify(self):
        chh = _child(f"{self.tmp.name}/ch", str(self.run / "h.json"), risk="high")
        ld = Ledger(str(Path(chh["child_run"]) / "engine"))
        ld.append({"type": "submit", "node": "rev-2", "node_type": "review", "status": "submitted", "timestamp": 4, "attempt": 1, "fence": 1})
        ld.append({"type": "receipt", "node": "rev-2", "node_type": "review", "status": "completed", "exit_code": 0,
                   "report_path": "reports/rev-2.json", "timestamp": 5})
        ld.append({"type": "accept", "node": "rev-2", "node_type": "review", "status": "accepted", "commit": B, "sha": H1, "timestamp": 6})
        dx = D()
        dx.prs[7] = _pr(H1)
        self.assertEqual(entry_ship.run(self.run, _j([chh]), deps=dx)["reason"], "missing_verdict_file")
        c1, c2 = _child(f"{self.tmp.name}/c1", str(self.run / "a.json"), pr=1), _child(f"{self.tmp.name}/c2", str(self.run / "b.json"), pr=2, head=H2)
        d2 = D()
        d2.prs[1], d2.prs[2], d2.sig = _pr(H1, merged=True, merge=M1), _pr(H2), "awaiting_signature"
        r = entry_ship.run(self.run, _j([c1, c2]), deps=d2)
        self.assertEqual((r["updates"]["merges"].get("1"), r["reason"]), (M1, "awaiting_signature"))
        ch = _child(f"{self.tmp.name}/c0", str(self.run / "d.json"))
        j = _j([ch], merges={"7": M1})
        d3 = D()
        d3.prs[7] = _pr(H1, merged=True, merge=M1)
        d3.deploy_reason = "stops_at_merge"
        self.assertEqual(entry_ship.run(self.run, j, deps=d3)["reason"], "deploy_by_hand")
        d3.deploy_reason = "deploy_refused"
        self.assertEqual(entry_ship.run(self.run, j, deps=d3)["reason"], "deploy_refused")
        bad = D()
        bad.prs[7] = _pr(H1, merged=True, merge=M1)
        bad.notify = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("notify"))
        with self.assertRaises(RuntimeError):
            entry_ship.run(self.run, j, deps=bad)


if __name__ == "__main__":
    unittest.main()