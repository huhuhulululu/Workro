"""A stop that comes while merge-pr.sh still checks, before it sends the merge request: is it obeyed?

Usage: python f08_stop_inside_merge_script.py [checkout]
Drives `workro go --resume` through the ship phase and ship.main; the merge step runs the real
scripts/ops/merge-pr.sh on a real git repository. Fakes: hosted answers (gh), signatures, the deployment.
Stop moments: "gate" = ship reads the gate record; "script" = merge-pr.sh downloads that record.
Exit 1 shows the wrong result.
"""
import json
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

from tests import test_entry_sweep, test_ops_scripts, test_ship  # noqa: E402
from workro import cli, entry, ship  # noqa: E402

RUN_PROCESS, START = subprocess.run, subprocess.Popen  # The sweep test case replaces Popen by a fake.
RESULTS = {}
test_ship.REPO = test_entry_sweep.REPO
# Runs `go --stop` when the script downloads the gate record; notes at `pr merge` whether the stop is there.
WRAPPER = """#!/bin/sh
if [ "$1 $2" = "run download" ] && [ -n "$STOP_RUN" ]; then
  "$STOP_PYTHON" -m workro.cli --state-dir "$STOP_STATE" go --stop "$STOP_RUN" >"$STOP_LOG" 2>&1 || exit 1
fi
if [ "$1 $2" = "pr merge" ]; then
  if [ -e "$STOP_FILE" ]; then echo present; else echo absent; fi >"$MERGE_NOTE"
fi
exec "$REAL_GH" "$@"
"""


class Case(test_entry_sweep.SweepTests):
    def fixture(self, module, name, case):
        made = getattr(module, name)(case)
        made.setUp()
        self.addCleanup(made.doCleanups)
        self.addCleanup(made.tearDown)
        return made

    def drive(self, moment):
        fx = self.fixture(test_ship, "ShipTest", "test_s1_stale_tip")
        fx.root = self.directory.parent
        fx.task = fx.evidence(7, test_ship.HEAD, "normal", child_run=self.directory.name)
        spec = self.directory / "task.spec.json"
        entry._write_json(spec, dict(allowed_files=[test_ship.CHANGE]))
        self.save(phase="ship", repo=test_ship.REPO, children=[dict(
            pr=7, head=test_ship.HEAD, base_sha=test_ship.BASE, risk="normal", spec=str(spec),
            child_run=self.directory.name, engine_state_dir=fx.task["engine_state_dir"])])

        ops = self.fixture(test_ops_scripts, "OpsScriptsSmokeTests", "test_h1_merge_pr_hosted_run_reaches_squash_merge")
        with mock.patch.object(subprocess, "Popen", START):
            env, calls, head, tree = ops._merge_fixture()
        ops._install_hosted_fake_gh()
        gh = ops.fake_bin / "gh"
        gh.rename(ops.fake_bin / "gh-answers")
        test_ops_scripts._write_executable(gh, WRAPPER)
        stop, note, log = self.directory / "stop", ops.root / "note", ops.root / "stop.log"
        env.update(FAKE_RUN_JSON=ops._hosted_run_payload(), FAKE_ARTIFACT_BODY=ops._valid_gate_body(tree),
                   REAL_GH=str(ops.fake_bin / "gh-answers"), STOP_PYTHON=sys.executable, STOP_STATE=str(self.state),
                   STOP_RUN=self.directory.name if moment == "script" else "", STOP_FILE=str(stop),
                   STOP_LOG=str(log), MERGE_NOTE=str(note), PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")

        def run(argv, **kwargs):
            """Let the real script do the merge step. The two fixtures name the same change differently."""
            if str(argv[0]).endswith("merge-pr.sh") and "--run" in argv:
                with mock.patch.object(subprocess, "Popen", START):
                    done = RUN_PROCESS(["bash", str(argv[0]), "--tier", argv[2], "42", head, "--run", "7001"],
                                       env=env, capture_output=True)
                fx.merge_exit, fx.merge_output, fx.merge_stderr = done.returncode, done.stdout, done.stderr
                fx.merge_result = "merged" if note.exists() else "open"
            return fx.fake_run(argv, **kwargs)

        answers = fx.gh

        def hosted(args, payload):
            if moment == "gate" and args[:2] == ["run", "download"] and not stop.exists():
                self.request_stop()
            return answers(args, payload)

        fx.gh = hosted
        call = cli._GoDeps.ship

        def shipping(deps, argv):
            return call(deps, [*argv, "--engine", str(fx.engine), "--state-dir", str(fx.state),
                               "--poll-interval", "0", "--timeout", "1"])

        def pull(*_):
            return dict(number=7, state="closed" if fx.merged else "open", merged=fx.merged,
                        head=dict(sha=test_ship.HEAD), merge_commit_sha=test_ship.SQUASH if fx.merged else None)

        roots = dict(WORKRO_DEPLOY_ROOT=str(fx.deploy_root), WORKRO_OPS_ENGINE=str(fx.engine))
        with mock.patch.dict(os.environ, roots), mock.patch.object(ship, "MERGE_OUTCOME_SECONDS", 0), \
                mock.patch.object(cli._GoDeps, "ship", shipping), mock.patch.object(cli._GoDeps, "pull", side_effect=pull), \
                mock.patch.object(cli._GoDeps, "landing", return_value=None), \
                mock.patch.object(cli.signature_request, "request_signature", return_value=dict(state="signed")), \
                mock.patch.object(cli.entry_ship, "_sleep"), \
                mock.patch.object(cli.entry_ship.ship_queue.Queue, "batch", return_value={}), \
                mock.patch.object(subprocess, "run", run), \
                mock.patch.object(cli._GoDeps, "deploy", return_value="ok") as deploy:
            _, result, err = self.command("--state-dir", str(self.state), "go", "--resume", self.directory.name)
        sent = any(json.loads(line)[:2] == ["pr", "merge"] for line in calls.read_text().splitlines())
        self.assertTrue(stop.exists(), log.read_text() if log.exists() else f"no stop: {result} {err}")
        return result["status"], result["reason"], sent, note.read_text().strip() if note.exists() else "-", deploy.call_count

    def test_gate(self):
        RESULTS["gate"] = self.drive("gate")

    def test_script(self):
        RESULTS["script"] = self.drive("script")


if __name__ == "__main__":
    suite = unittest.TestSuite([Case("test_gate"), Case("test_script")])
    outcome = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(suite)
    if not outcome.wasSuccessful() or len(RESULTS) != 2:
        sys.exit(2)
    for moment, (status, reason, sent, there, deploys) in RESULTS.items():
        print(f"stop in {moment}: run ends {status} {reason}; merge request sent: {sent}, "
              f"stop file at that time: {there}; deployments: {deploys}")
    wrong = RESULTS["script"][2] and RESULTS["script"][3] == "present"
    print("promised: a stop before the merge request ends the run before the merge ->", "NOT KEPT" if wrong else "kept")
    sys.exit(wrong)
