"""A stop during the merge of the first of two pull requests of one wave: is that merge deployed?

Usage: python f03_stop_leaves_merge_undeployed.py [checkout]
Drives `workro go --resume` on a wave journal (no `parts`) in phase ship with two signed pull requests.
Fakes: GitHub reads, signatures, the ship command and the deployment. Exit 1 shows the wrong result.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()
os.chdir(ROOT)
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from tests.test_entry_sweep import SweepTests  # noqa: E402
from workro import cli, entry, ship  # noqa: E402

RESULTS = {}
HEADS = {7: "a" * 40, 8: "c" * 40}
MERGES = {7: "b" * 40, 8: "d" * 40}


class Case(SweepTests):
    def drive(self, numbers, stop):
        """Resume by hand. Return the outcome, the merged pull requests and the deployed commits."""
        spec = self.directory / "task.spec.json"
        entry._write_json(spec, dict(allowed_files=["src/example.py"]))
        self.save(phase="ship", children=[
            dict(pr=n, head=HEADS[n], base_sha="e" * 40, risk="normal", spec=str(spec)) for n in numbers])
        self.pulls = {n: dict(state="open", head=dict(sha=HEADS[n])) for n in numbers}
        return self.resume(stop)

    def resume(self, stop):
        merged, deployed = [], []

        def merge(argv):
            number = int(argv[argv.index("--pr") + 1])
            self.pulls[number].update(state="closed", merged=True, merge_commit_sha=MERGES[number])
            merged.append(number)
            if stop and len(merged) == 1:
                self.request_stop()  # `go --stop` arrives after the merge request.
            return 0

        def deploy(deps, repo, commit, record):
            deployed.append(commit)
            return "ok"

        with mock.patch.object(cli._GoDeps, "pull", side_effect=lambda repo, pr: dict(self.pulls[int(pr)])), \
                mock.patch.object(cli.signature_request, "request_signature", return_value=dict(state="signed")), \
                mock.patch.object(cli.entry_ship, "_verdicts", return_value=["verdict.json"]), \
                mock.patch.object(cli.entry_ship, "_sleep"), \
                mock.patch.object(ship, "main", side_effect=merge), \
                mock.patch.object(cli._GoDeps, "deploy", deploy):
            _, result, _ = self.command("--state-dir", str(self.state), "go", "--resume", self.directory.name)
        return result["status"], result["reason"], merged, [
            n for n in MERGES if MERGES[n] in deployed]

    def test_show(self):
        RESULTS["one pull request, stop during its merge"] = self.drive([7], True)
        (self.directory / "stop").unlink(missing_ok=True)
        for receipt in self.directory.glob("deploy-*.json"):
            receipt.unlink()
        RESULTS["two pull requests, stop during the first merge"] = self.drive([7, 8], True)
        if RESULTS["two pull requests, stop during the first merge"][0] != "done":
            RESULTS["  then resumed by hand, stop file still there"] = self.resume(False)


outcome = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(unittest.TestSuite([Case("test_show")]))
if not outcome.wasSuccessful() or len(RESULTS) < 2:
    sys.exit(2)
for name, (status, reason, merged, deployed) in RESULTS.items():
    print(f"{name}: {status} {reason}, merged {merged}, deployment of the merge of {deployed}")
_, _, merged, deployed = RESULTS["two pull requests, stop during the first merge"]
wrong = bool(merged) and not deployed
print("promised: a run resumed by hand still deploys what is already merged ->", "NOT KEPT" if wrong else "kept")
sys.exit(wrong)
