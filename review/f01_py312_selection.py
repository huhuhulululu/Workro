"""A changed test that fails only on Python 3.12: is it red in the pull request, where the writer gets it back?

Usage: python3.12 f01_py312_selection.py [checkout]      (needs pytest and pytest-xdist, as CI does)
Runs the real plan step of .github/workflows/ci.yml on a real clone, then the changed test itself if the
plan holds it, then the real red_ci.settle and entry_ship.run. Only GitHub's answers are played.
Exit 1: the pull request is green and the run ends at the merge gate. Exit 0: the writer gets the failure.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent).resolve()
TEST = "tests/test_probe_new.py"
SOURCE = ("import unittest\n\n\nclass ProbeTests(unittest.TestCase):\n"
          "    def test_probe(self):\n        self.assertEquals(1, 1)  # Python 3.12 removed this name.\n")

if sys.version_info[:2] != (3, 12):
    sys.exit("run this script with Python 3.12")


def git(where, *args):
    return subprocess.check_output(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t",
                                    *args], text=True).strip()


def plan(clone, tmp):
    text = (clone / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    step = re.search(r"- name: Plan Ubuntu test shares.*?\n        run: \|\n(.*?)\n\n      - name:", text, re.S)
    (tmp / "bin").mkdir()
    for name in ("python", "python3"):
        (tmp / "bin" / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (tmp / "bin" / name).chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp / 'bin'}:{os.environ['PATH']}", PYTHONPATH="src", CI_PYTHON_VERSION="3.12",
               RUNNER_TEMP=str(tmp), GITHUB_OUTPUT=str(tmp / "output"), GITHUB_EVENT_NAME="pull_request",
               DOCS_ONLY="false", PR_BASE_SHA=git(clone, "rev-parse", "HEAD~1"), WORKRO_GATE_MODE="plan",
               WORKRO_GATE_CHECKOUT="1", WORKRO_GATE_PYTHON_VERSION="3.12", WORKRO_GATE_PLAN=str(tmp / "plan.json"),
               WORKRO_GATE_RUN_ID="1", WORKRO_GATE_RUN_ATTEMPT="1", WORKRO_GATE_STARTED_AT="1")
    done = subprocess.run(["bash", "-c", textwrap.dedent(step[1])], cwd=clone, env=env, capture_output=True, text=True)
    if done.returncode:
        sys.exit("plan step failed: " + (done.stdout + done.stderr)[-600:])
    return json.loads((tmp / "plan.json").read_text())


def settle(red_log):
    from tests import test_red_ci as t
    case = t.RedCiTests("_settle")
    case.setUp()
    try:
        hosted = case.hosted
        if red_log is None:
            hosted.answers = [t.GREEN]
        else:
            hosted.contexts = [t.check_run(102, required=True, name="test (ubuntu-latest, py3.12)"),
                               t.check_run(202, name="part (py3.12, 1)"),
                               t.check_run(201, "SUCCESS", name="part (py3.9, 1)")]
            case.logs = {102: "a part job failed\n", 202: red_log}
            hosted.on_rerun = lambda: hosted.job.update(run_attempt=2)
        return case._settle()
    finally:
        case.doCleanups()


def ship_with_red_gate():
    from tests import test_entry_ship_retry as t
    case = t.EntryShipRetryTests("run_phase")
    case.setUp()
    try:
        return case.refuse(*[t.GATE] * 9, wait_seconds=36000)
    finally:
        case.doCleanups()


with tempfile.TemporaryDirectory() as name:
    tmp = Path(os.path.realpath(name))
    clone = tmp / "clone"
    subprocess.run(["git", "-c", "advice.detachedHead=false", "clone", "-q", "--no-hardlinks", str(ROOT), str(clone)], check=True)
    git(clone, "checkout", "-q", "--detach", git(ROOT, "rev-parse", "HEAD"))
    (clone / TEST).write_text(SOURCE)
    with (clone / "src/workro/ship_queue.py").open("a") as module:
        module.write("# changed\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "change with a test")
    doc = plan(clone, tmp)
    held = any(item.startswith(TEST) for item in doc["collected"])
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--color=no", TEST], cwd=clone,
                         env=dict(os.environ, PYTHONPATH="src"), capture_output=True, text=True)
    if run.returncode != 1:
        sys.exit("the probe test must fail on 3.12: " + run.stdout[-300:])
    print(f"pull request, py3.12: {len(doc['collected'])} cases planned; changed test planned: {held}")
    sys.dont_write_bytecode = True
    os.chdir(clone)
    sys.path[:0] = [str(clone), str(clone / "src")]
    result = settle(run.stdout if held else None)
    print(f"red_ci.settle: accepted={result.accepted} reason={result.reason}")
    if not result.accepted:
        print("right: the failure goes back to the writer before review")
        code = 0
    else:
        reason, calls = ship_with_red_gate()
        print(f"merge gate (3.12) is red: run ends with '{reason}' after {calls} ship calls; the writer never gets it")
        code = 1
    os.chdir("/")
sys.exit(code)
