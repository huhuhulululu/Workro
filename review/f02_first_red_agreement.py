"""One broken test, broken on every Python version: does the first red go back without a rerun?

Usage: f02_first_red_agreement.py [checkout] [fail|load|both]     exit 1: a rerun was spent
Needs Python 3.9 and 3.12 with pytest and pytest-xdist: python3.9 and python3.12, or $PY39 and $PY312.
A pull request changes src/workro/entry.py and adds one broken test file. The real plan step of ci.yml
runs under both versions. "load": the file imports a missing name, the logs are those of the plan step.
"fail": the file fails an assertion; pytest runs it under each version whose plan selected it.
Then the real red_ci.settle reads the logs through the fake GitHub of tests/test_red_ci.py.
"""
import concurrent.futures
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()
KINDS = {"fail": ["fail"], "load": ["load"]}.get((sys.argv[2:] or ["both"])[0], ["fail", "load"])
PYTHONS = {"3.9": os.environ.get("PY39", "python3.9"), "3.12": os.environ.get("PY312", "python3.12")}
BODY = {"load": "from workro import missing_name\n\n\ndef test_x():\n    assert missing_name\n",
        "fail": "def test_x():\n    assert 1 == 2\n"}
FEED = r'''
import os, sys
from unittest import mock
sys.path[:0] = ["src", "."]
from tests import test_red_ci as t
case = t.RedCiTests("test_green_at_once_returns_same_result"); case.setUp()
case.hosted.contexts = [t.required_run()]
case.logs = {101: "an upstream job failed\n", 102: "an upstream job failed\n"}
for job, version, name, path in zip((201, 202), ("3.9", "3.12"), ("part (py3.9, 1)", "part (py3.12, 1)"), sys.argv[1:]):
    if not path:
        continue  # This version never saw the broken file: its jobs are green.
    case.logs[job] = open(path, encoding="utf-8").read()
    case.hosted.contexts.append(t.check_run(job, name=name))
    if version == "3.12":
        case.hosted.contexts.append(t.check_run(102, required=True, name="test (ubuntu-latest, py3.12)"))
def rerun():  # The second attempt is as red as the first.
    case.hosted.answers = [None, t.RED]; case.hosted.job["run_attempt"] = 2
case.hosted.on_rerun = rerun
result = case._settle()
case.doCleanups()
print(case.hosted.reruns, result.reason, (result.decision.get("verify_failure_summary") or {}).get("lines"), sep="|")
'''


def plan_script(repo):
    text = (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    start = text.index("run: |\n", text.index("id: plan\n")) + len("run: |\n")
    lines = []
    for line in text[start:].splitlines():
        if line.strip() and not line.startswith(" " * 10):
            break
        lines.append(line[10:])
    return "\n".join(lines) + "\n"


def one_version(tmp, repo, base, kind, version):
    """Return (selected targets, broken file selected, log of the red job or "")."""
    work = tmp / f"{kind}-{version}"
    (work / "bin").mkdir(parents=True)
    (work / "tmp").mkdir()
    real = subprocess.run([PYTHONS[version], "-c", "import sys; print(sys.executable)"],
                          check=True, capture_output=True, text=True).stdout.strip()
    for name in ("python", "python3"):
        (work / "bin" / name).write_text(f'#!/bin/sh\nexec "{real}" "$@"\n')
        (work / "bin" / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{work / 'bin'}:{os.environ['PATH']}", "PYTHONPATH": "src",
           "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": str(work / "tmp"), "CI_PYTHON_VERSION": version, "DOCS_ONLY": "",
           "GITHUB_EVENT_NAME": "pull_request", "PR_BASE_SHA": base, "RUNNER_TEMP": str(work),
           "GITHUB_OUTPUT": str(work / "out"), "WORKRO_GATE_MODE": "plan", "WORKRO_GATE_CHECKOUT": "1",
           "WORKRO_GATE_PYTHON_VERSION": version, "WORKRO_GATE_PLAN": str(work / "ci-plan/plan.json"),
           "WORKRO_GATE_RUN_ID": "1", "WORKRO_GATE_RUN_ATTEMPT": "1", "WORKRO_GATE_STARTED_AT": "1"}
    plan = subprocess.run(["bash", "-c", plan_script(repo)], cwd=repo, env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=500)
    selected = (work / "pr-tests").read_text().split("\0")[:-1]
    has = "tests/test_broken.py" in selected
    broken = "tests/test_broken.py" in plan.stdout and plan.returncode != 0
    if (kind == "load") != broken and has or (plan.returncode and not broken):
        raise SystemExit(f"unexpected plan result, py{version}:\n{plan.stdout[-2000:]}")
    log = plan.stdout if plan.returncode else ""
    if kind == "fail" and has:
        log = subprocess.run([real, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_broken.py"],
                             cwd=repo, env=env, stdout=subprocess.PIPE, text=True).stdout
    return len(selected), has, log


def main():
    wrong = False
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for kind in KINDS:
            repo = tmp / kind
            def git(*args):
                return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], cwd=repo,
                                      check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "clone", "-q", "--shared", str(ROOT), str(repo)], check=True, capture_output=True)
            base = git("rev-parse", "HEAD")
            with open(repo / "src/workro/entry.py", "a", encoding="utf-8") as out:
                out.write("# touched\n")
            (repo / "tests/test_broken.py").write_text(BODY[kind])
            git("add", "-A")
            git("commit", "-qm", "change")
            with concurrent.futures.ThreadPoolExecutor() as pool:
                seen = list(pool.map(lambda v: one_version(tmp, repo, base, kind, v), PYTHONS))
            paths = []
            for version, (count, has, log) in zip(PYTHONS, seen):
                print(f"{kind}: py{version} selected {count} targets, broken file {'included' if has else 'NOT included'}")
                path = tmp / f"{kind}-{version}.log"
                path.write_text(log, encoding="utf-8")
                paths.append(str(path) if log else "")
            fed = subprocess.run([PYTHONS["3.12"], "-c", FEED, *paths], cwd=repo, text=True, capture_output=True,
                                 env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            if fed.returncode:
                raise SystemExit(fed.stderr)
            reruns, reason, named = fed.stdout.strip().split("|", 2)
            print(f"{kind}: full CI reruns {reruns} (promised 0), then {reason}, named {named}")
            wrong |= reruns != "0"
    return int(wrong)


if __name__ == "__main__":
    sys.exit(main())
