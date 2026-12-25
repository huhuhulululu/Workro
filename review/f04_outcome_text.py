"""A split product order ends after one pull request was merged with a newer head, or closed.

Usage: f04_outcome_text.py [checkout]. Drives `workro go` through the project's own test bench
(real folders, locks and journals; stand-ins for the part processes, the hosting service and Orca).
Exit 1: the final headline contradicts the state that the same run recorded. Exit 0: it does not.
"""
import os
import shutil
import sys

sys.dont_write_bytecode = True
ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path[:0] = [os.path.join(ROOT, "src"), ROOT]
os.chdir(ROOT)
from tests import test_go_parts as bench  # noqa: E402

rows = []


class Case(bench.PartsTests):
    def runTest(self):
        for text, change in (
                ("still open", lambda name: None),
                ("closed", lambda name: self.pull(name, state="closed")),
                ("merged with another head", lambda name: self.merge(name, head=bench.OTHER_HEAD))):
            shutil.rmtree(self.root / "state", ignore_errors=True)
            self.pulls.clear()
            self.product(bench.TWO)
            # Part a hands in its pull request while b still works.
            self.steps = [lambda: self.open("a")]
            self.assert_open(self.begin())
            # The bot deals with a. Then b ends, and its pull request is merged as handed in before the order looks.
            self.steps = [lambda: (change("a"), self.open("b"), self.merge("b"))]
            doc = self.resume()
            self.assert_done(doc)
            first = self.sent[-1].splitlines()[0]
            rows.append((text, self.journal()["parts_told"]["a"]["note"], doc.get("outcome"),
                         first.split("; next:")[0], first))


result = bench.unittest.TestResult()
Case().run(result)
if result.errors or result.failures:
    print((result.errors + result.failures)[0][1])
    sys.exit(2)
wrong = 0
for text, note, outcome, head, first in rows:
    bad = text != "still open" and "merge the open pull requests" in head
    wrong += bad
    print(f"a {text}, b merged: recorded note '{note}'; outcome key: {outcome}")
    print(f"  first line: {head}" + ("   <- WRONG: no pull request is open" if bad else ""))
    print(f"  line of part a names the true state: {'yes' if note in first else 'no'}")
sys.exit(1 if wrong else 0)
