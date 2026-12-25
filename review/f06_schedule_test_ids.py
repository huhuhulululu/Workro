#!/usr/bin/env python3
"""Compare the node ids that the full-schedule test of CI works with to the real pytest ids.

Usage: f06_schedule_test_ids.py [checkout]   (run with a Python that has pytest and pytest-xdist)
The CI plan and all parts run through the helper of the project's own test. Exit 1: that test
works with fewer cases than pytest collects. Exit 0: it works with exactly the real cases.
"""
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]).resolve()
BY_CASE = ("tests/test_s1b_go.py", "tests/test_workro_run.py")
OLD = root / "tests/test_run_full_suite.py"

with tempfile.TemporaryDirectory() as tmp:
    os.environ.update(TMPDIR=tmp, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH="src")
    os.environ.pop("PYTEST_ADDOPTS", None)
    tempfile.tempdir = tmp
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(root), str(root / "src")]
    os.chdir(root)
    out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                          "tests"], capture_output=True, text=True)
    if out.returncode:
        sys.exit("collection failed\n" + out.stdout[-1500:])
    real = [line for line in out.stdout.splitlines() if line.startswith("tests/") and "::" in line]

    if OLD.exists():
        import tests.test_run_full_suite as module
        calls = module._capture_ci_full_suite_pytest_calls(Path(os.path.realpath(tmp)), sys.executable)
        seen = module._collect_node_ids(calls, tmp_root=Path(tmp))
        name = "test_collected_node_ids_match_ci_full_suite_without_serial_workro_run_pass"
    else:
        from tests.test_ci_macos_scope import WorkflowScopeTests
        case = WorkflowScopeTests("test_ubuntu_schedule_still_runs_the_full_suite")
        case.setUp()
        _, _, calls = case._run_ubuntu_fanout_schedule()
        seen = [node for call in calls if call[0] == "ids" for node in call[1:]]
        name = case._testMethodName

missing, extra = Counter(real) - Counter(seen), Counter(seen) - Counter(real)
files = {node.split("::")[0] for node in missing}
unseen_files = files - {node.split("::")[0] for node in seen}
by_case = sum(n for node, n in missing.items() if node.split("::")[0] in BY_CASE)
print(f"test: {name}")
print(f"real pytest cases {len(real)}, cases the test works with {len(seen)}, "
      f"missing {sum(missing.values())}, not real {sum(extra.values())}")
print(f"files with a missing case {len(files)}, files wholly unseen {len(unseen_files)}, "
      f"missing cases in the two files planned by case {by_case}")
sys.exit(1 if missing or extra else 0)
