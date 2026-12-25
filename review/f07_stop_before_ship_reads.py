"""A stop between the last stop check of the driver and ship's own first look at the stop file: does it count?

Usage: python f07_stop_before_ship_reads.py [checkout]
Drives the real `workro go --resume`, `workro go --stop` and ship command on a run with one signed pull request.
Fakes: GitHub, git and the gate run (fixture of tests/test_ship.py), signature and deployment.
Exit 1 shows the wrong result: a run stopped before its gate started still merges and deploys.
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()
os.chdir(ROOT)
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from tests import test_entry_sweep as sweep_tests, test_ship as ship_tests  # noqa: E402
from workro import cli, entry, ship  # noqa: E402

ship_tests.REPO = sweep_tests.REPO
RESULTS = {}


class Case(sweep_tests.SweepTests):
    def drive(self, when):
        hub = ship_tests.ShipTest("test_s1_stale_tip")
        hub.setUp()
        self.addCleanup(hub.doCleanups)
        hub.root = self.directory.parent
        hub.task = hub.evidence(7, ship_tests.HEAD, "normal", child_run=self.directory.name)
        spec = self.directory / "task.spec.json"
        entry._write_json(spec, dict(allowed_files=[ship_tests.CHANGE]))
        self.save(phase="ship", repo=sweep_tests.REPO, children=[dict(
            pr=7, head=ship_tests.HEAD, base_sha=ship_tests.BASE, risk="normal", spec=str(spec),
            child_run=self.directory.name, engine_state_dir=hub.task["engine_state_dir"])])
        call_ship, answer, stops = cli._GoDeps.ship, hub.gh, []

        def stop(point):
            if point == when and not stops:
                stops.append(len(hub.dispatches))  # Gates started before the stop.
                self.request_stop()

        def ship_call(deps, argv):
            stop("before ship looks")  # The driver has done its check; ship.main has not started.
            return call_ship(deps, [*argv, "--engine", str(hub.engine), "--state-dir", str(hub.state),
                                    "--poll-interval", "0", "--timeout", "1"])

        def gh(args, payload):
            if args[:2] == ["run", "download"]:
                stop("during the gate")
            return answer(args, payload)

        def pull(*_):
            return dict(number=7, state="closed" if hub.merged else "open", merged=hub.merged,
                        head=dict(sha=ship_tests.HEAD), merge_commit_sha=ship_tests.SQUASH if hub.merged else None)

        hub.gh = gh
        env = dict(WORKRO_DEPLOY_ROOT=str(hub.deploy_root), WORKRO_OPS_ENGINE=str(hub.engine))
        with mock.patch.dict(os.environ, env), mock.patch.object(ship, "MERGE_OUTCOME_SECONDS", 0), \
                mock.patch.object(cli._GoDeps, "ship", ship_call), \
                mock.patch.object(cli._GoDeps, "pull", side_effect=pull), \
                mock.patch.object(cli.signature_request, "request_signature", return_value=dict(state="signed")), \
                mock.patch.object(cli.entry_ship, "_sleep"), \
                mock.patch.object(cli.entry_ship.ship_queue.Queue, "batch", return_value={}), \
                mock.patch.object(subprocess, "run", hub.fake_run), \
                mock.patch.object(cli._GoDeps, "deploy", return_value="ok") as deploy:
            _, result, _ = self.command("--state-dir", str(self.state), "go", "--resume", self.directory.name)
        RESULTS[when] = (stops, result["status"], result["reason"], len(hub.merges), deploy.call_count)

    def test_window(self):
        self.drive("before ship looks")

    def test_control(self):
        self.drive("during the gate")


suite = unittest.TestSuite(Case(name) for name in ("test_window", "test_control"))
outcome = unittest.TextTestRunner(stream=open(os.devnull, "w")).run(suite)
if not outcome.wasSuccessful():
    print("SCRIPT ERROR", *(text for _, text in outcome.errors + outcome.failures))
    sys.exit(2)
for when, (stops, status, reason, merges, deploys) in RESULTS.items():
    print(f"stop {when} (gates started by then: {stops}): {status} {reason}, merges {merges}, deploys {deploys}")
print("promised: refused stop_requested, merges 0, deploys 0")
sys.exit(1 if any(merges or deploys for *_, merges, deploys in RESULTS.values()) else 0)
