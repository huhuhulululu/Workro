"""Tests for scripts/ci/run-full-suite.sh using stubbed tools on PATH (no real suite run)."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import venv


REPO_ROOT = Path(os.path.realpath(Path(__file__).resolve().parent.parent))
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "run-full-suite.sh"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

OK_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<testsuites><testsuite tests="1">'
    '<testcase classname="tests.test_sample" name="test_ok"/>'
    "</testsuite></testsuites>"
)
XFAIL_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<testsuites><testsuite tests="1">'
    '<testcase classname="tests.test_sample" name="test_expected_fail">'
    '<skipped type="pytest.xfail" message="expected"/>'
    "</testcase></testsuite></testsuites>"
)
SKIPPED_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<testsuites><testsuite tests="1">'
    '<testcase classname="tests.test_sample" name="test_was_skipped">'
    '<skipped type="pytest.skip" message="not allowed"/>'
    "</testcase></testsuite></testsuites>"
)
EMPTY_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<testsuites><testsuite tests="0"></testsuite></testsuites>'
)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _link_minimal_posix_tools(bin_dir: Path) -> None:
    for tool in ("bash", "dirname", "mktemp", "rm", "tr"):
        resolved = shutil.which(tool)
        if not resolved:
            raise RuntimeError(f"required POSIX tool not found on host PATH: {tool}")
        target = bin_dir / tool
        if target.exists():
            continue
        if tool == "rm":
            # The host's rm can be a wrapper that hands over to the next rm on the host PATH.
            host_path = shlex.quote(os.environ.get("PATH", os.defpath))
            _write_executable(target, f'#!/bin/sh\nPATH={host_path}\nexport PATH\nexec rm "$@"\n')
        else:
            os.symlink(resolved, target)


def _make_python_stub(bin_dir: Path, name: str, real_python: str) -> None:
    stub = f"""#!{real_python}
import json
import os
import sys
from pathlib import Path

log_path = Path(os.environ["STUB_LOG_PATH"])
cfg = json.loads(Path(os.environ["STUB_CFG_PATH"]).read_text(encoding="utf-8"))
argv = sys.argv[1:]
record = {{
    "bin": {name!r},
    "argv": argv,
    "cwd": os.path.realpath(os.getcwd()),
    "pythonpath": os.environ.get("PYTHONPATH"),
    "unbuffered": os.environ.get("PYTHONUNBUFFERED"),
    "dont_write_bytecode": os.environ.get("PYTHONDONTWRITEBYTECODE"),
}}
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\\n")

# Delegate inline junit skip check to the real python3 interpreter so the
# script's real XML validation logic runs end-to-end.
if len(argv) >= 3 and argv[0] == "-I" and argv[1] == "-B" and argv[2] == "-":
    os.execv({real_python!r}, [{real_python!r}] + argv)

if "scripts/leak_scan.py" in argv:
    sys.exit(int(cfg.get("leak_scan_rc", 0)))

if len(argv) >= 2 and argv[0] == "-m" and argv[1] == "pytest":
    phase = "serial" if "tests/test_workro_run.py" in argv else "parallel"
    junit_path = None
    for arg in argv:
        if arg.startswith("--junitxml="):
            junit_path = arg.split("=", 1)[1]
    xml_text = cfg.get(f"{{phase}}_xml")
    if junit_path and xml_text is not None:
        Path(junit_path).write_text(xml_text, encoding="utf-8")
    sys.exit(int(cfg.get(f"{{phase}}_rc", 0)))

sys.stderr.write(f"unexpected python stub invocation: {{argv!r}}\\n")
sys.exit(99)
"""
    _write_executable(bin_dir / name, stub)


_CI_PLAN_STEP_MARKER = "      - name: Plan Ubuntu test shares\n"


def _extract_ci_plan_step(workflow_text: str) -> str:
    if workflow_text.count(_CI_PLAN_STEP_MARKER) != 1:
        raise AssertionError("expected exactly one 'Plan Ubuntu test shares' step in ci.yml")
    after_step = workflow_text.split(_CI_PLAN_STEP_MARKER, 1)[1]
    run_marker = "        run: |\n"
    if run_marker not in after_step:
        raise AssertionError("ci.yml plan step missing 'run: |' block")
    lines = after_step.split(run_marker, 1)[1].splitlines()
    block: list[str] = []
    for line in lines:
        if line.strip() and not line.startswith("          "):
            break
        block.append(line)
    return textwrap.dedent("\n".join(block)) + "\n"


def _capture_ci_full_suite_pytest_calls(
    tmp_root: Path,
    real_python: str,
    active_python: str | None = None,
) -> list[list[str]]:
    plan_run = _extract_ci_plan_step(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    ci_home = tmp_root / "ci-home"
    ci_tmp = tmp_root / "ci-tmp"
    ci_bin = tmp_root / "ci-bin"
    ci_plan_dir = tmp_root / "ci-plan"
    ci_results_dir = tmp_root / "ci-results"
    for d in (ci_home, ci_tmp, ci_bin):
        d.mkdir(exist_ok=True)
    if ci_plan_dir.exists():
        shutil.rmtree(ci_plan_dir)
    if ci_results_dir.exists():
        shutil.rmtree(ci_results_dir)
    calls_log = tmp_root / "ci-pytest-calls.jsonl"
    if calls_log.exists():
        calls_log.unlink()
    gh_output = tmp_root / "ci-gh-output"
    gh_output.write_text("", encoding="utf-8")

    collector_py = active_python if active_python is not None else _active_python_executable()
    has_pytest = "1" if importlib.util.find_spec("pytest") is not None else "0"
    stub_py = f"""#!{real_python}
import json
import os
from pathlib import Path
import subprocess
import sys

argv = sys.argv[1:]
if argv == ["-c", "import xdist"]:
    sys.exit(0)
if len(argv) >= 2 and argv[0] == "-m" and argv[1] == "pytest" and "--collect-only" in argv:
    if os.environ.get("TEST_HAS_PYTEST") == "1":
        proc = subprocess.run([os.environ["TEST_COLLECTOR_PYTHON"], *argv])
        sys.exit(proc.returncode)
    sys.path.insert(0, os.environ["TEST_REPO_ROOT"])
    sys.path.insert(0, os.path.join(os.environ["TEST_REPO_ROOT"], "src"))
    from tests.test_run_full_suite import _collect_node_ids_via_unittest
    selection = [a for a in argv if a not in ("--collect-only", "-rsE") and not a.startswith("--color") and a != "-p" and a != "no:cacheprovider"]
    for nid in _collect_node_ids_via_unittest([selection]):
        print(nid)
    sys.exit(0)
if len(argv) >= 2 and argv[0] == "-m" and argv[1] == "pytest":
    with Path(os.environ["TEST_CI_CALLS_LOG"]).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\\n")
    junit = next((a.split("=", 1)[1] for a in argv if a.startswith("--junitxml=")), None)
    if junit:
        Path(junit).write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuites><testsuite tests="1">'
            '<testcase classname="tests.test_sample" name="test_ok"/>'
            '</testsuite></testsuites>',
            encoding="utf-8",
        )
    print("1 passed in 0.01s")
    sys.exit(0)
if argv[-1:] == ["scripts/leak_scan.py"]:
    sys.exit(0)
os.execv(os.environ["TEST_REAL_PYTHON"], [os.environ["TEST_REAL_PYTHON"], *argv])
"""
    _write_executable(ci_bin / "python", stub_py)
    py3_link = ci_bin / "python3"
    if py3_link.exists() or py3_link.is_symlink():
        py3_link.unlink()
    py3_link.symlink_to("python")

    active_py = f"{sys.version_info[0]}.{sys.version_info[1]}"
    plan_path = ci_plan_dir / "plan.json"
    env = {
        "PATH": f"{ci_bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(ci_home),
        "TMPDIR": str(ci_tmp),
        "RUNNER_TEMP": str(ci_tmp),
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_OUTPUT": str(gh_output),
        "DOCS_ONLY": "false",
        "PYTHONPATH": "src",
        "WORKRO_GATE_MODE": "plan",
        "WORKRO_GATE_CHECKOUT": "1",
        "WORKRO_GATE_PYTHON_VERSION": active_py,
        "WORKRO_GATE_PLAN": str(plan_path),
        "WORKRO_GATE_RUN_ID": "55",
        "WORKRO_GATE_RUN_ATTEMPT": "1",
        "WORKRO_GATE_STARTED_AT": "1700000000",
        "TEST_REAL_PYTHON": real_python,
        "TEST_COLLECTOR_PYTHON": collector_py,
        "TEST_HAS_PYTEST": has_pytest,
        "TEST_REPO_ROOT": str(REPO_ROOT),
        "TEST_CI_CALLS_LOG": str(calls_log),
    }
    for var in ("VENV_PROBE_EXPECTED_PREFIX", "VENV_PROBE_LOG_PATH"):
        if var in os.environ:
            env[var] = os.environ[var]

    proc = subprocess.run(
        ["bash", "-c", plan_run],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(f"ci.yml full-suite plan step failed: {proc.stdout}\n{proc.stderr}")
    outputs = dict(line.split("=", 1) for line in gh_output.read_text(encoding="utf-8").splitlines())
    parts = json.loads(outputs["parts"])
    for idx in parts:
        part_env = {
            **env,
            "WORKRO_GATE_MODE": "part",
            "WORKRO_GATE_PART_COUNT": outputs["part_count"],
            "WORKRO_GATE_RESULTS": str(ci_results_dir),
            "WORKRO_GATE_PART": str(idx),
        }
        part_proc = subprocess.run(
            ["bash", "scripts/ci/merge_gate.sh"],
            cwd=str(REPO_ROOT),
            env=part_env,
            capture_output=True,
            text=True,
        )
        if part_proc.returncode != 0:
            raise AssertionError(f"ci.yml part {idx} failed: {part_proc.stdout}\n{part_proc.stderr}")
    return [
        json.loads(line)
        for line in calls_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _extract_pytest_selection_args(argv: list[str]) -> list[str]:
    if len(argv) < 2 or argv[0] != "-m" or argv[1] != "pytest":
        raise AssertionError(f"not a pytest invocation: {argv!r}")
    selection: list[str] = []
    i = 2
    while i < len(argv):
        arg = argv[i]
        if arg in ("-q", "--quiet", "-v", "--verbose", "--disable-warnings", "--no-loadscope-reorder"):
            i += 1
        elif arg in ("-n", "--dist", "--junitxml", "--durations", "-p", "--color"):
            if i + 1 >= len(argv):
                raise AssertionError(f"missing value for pytest flag {arg!r} in {argv!r}")
            i += 2
        elif arg.startswith(("-n", "--dist=", "--junitxml=", "--durations=", "--color=")):
            i += 1
        elif arg in ("--ignore", "--ignore-glob", "--deselect", "-k", "-m"):
            if i + 1 >= len(argv):
                raise AssertionError(f"missing value for selection flag {arg!r} in {argv!r}")
            selection.extend((arg, argv[i + 1]))
            i += 2
        elif arg.startswith(("--ignore=", "--ignore-glob=", "--deselect=")):
            selection.append(arg)
            i += 1
        elif arg.startswith("-"):
            raise AssertionError(f"unrecognized pytest flag in suite selection parity check: {arg!r}")
        else:
            selection.append(arg)
            i += 1
    return selection


def _is_separate_serial_workro_run_pass(pytest_calls: list[list[str]]) -> bool:
    for argv in pytest_calls:
        has_xdist = any(
            a == "-n" or (a.startswith("-n") and len(a) > 2)
            for a in argv[2:]
        )
        for idx, arg in enumerate(argv[2:], start=2):
            if arg == "--ignore=tests/test_workro_run.py":
                return True
            if arg == "--ignore" and idx + 1 < len(argv) and argv[idx + 1] == "tests/test_workro_run.py":
                return True
            if not has_xdist and (arg == "tests/test_workro_run.py" or arg.startswith("tests/test_workro_run.py::")):
                return True
    return False


def _active_python_executable() -> str:
    """Return the active interpreter path without dereferencing venv symlinks."""
    return os.path.abspath(sys.executable)


def _collect_node_ids_via_pytest(
    calls: list[list[str]],
    python_exe: str | None = None,
    *,
    tmp_root: Path | None = None,
) -> list[str]:
    interpreter = python_exe if python_exe is not None else _active_python_executable()
    env = dict(os.environ)
    src_dir = str(REPO_ROOT / "src")
    existing_pp = env.get("PYTHONPATH", "")
    if existing_pp:
        pp_parts = [p for p in existing_pp.split(os.pathsep) if p]
        if src_dir not in pp_parts:
            env["PYTHONPATH"] = os.pathsep.join([src_dir, *pp_parts])
    else:
        env["PYTHONPATH"] = src_dir
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for var in (
        "PYTEST_ADDOPTS",
        "PYTEST_CURRENT_TEST",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_XDIST_TESTRUNUID",
        "__PYVENV_LAUNCHER__",
    ):
        env.pop(var, None)
    cache_args: list[str] = []
    if tmp_root is not None:
        cache_args = ["-o", f"cache_dir={tmp_root / 'pytest-cache'}"]
    collected: list[str] = []
    for argv in calls:
        selection = _extract_pytest_selection_args(argv)
        proc = subprocess.run(
            [interpreter, "-B", "-m", "pytest", *cache_args, "--collect-only", "-q", *selection],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"pytest --collect-only failed for {selection!r}: {proc.stdout}\n{proc.stderr}"
            )
        call_ids: list[str] = []
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                if call_ids:
                    break
                continue
            if "::" in stripped:
                call_ids.append(stripped)
        collected.extend(call_ids)
    return collected


def _normalize_repo_rel(path_str: str) -> str:
    return Path(path_str).as_posix().lstrip("./")


def _load_unittest_file_node_ids(rel_path: str, cache: dict[str, list[str]]) -> list[str]:
    if rel_path in cache:
        return cache[rel_path]
    module_name = rel_path[:-3].replace("/", ".")
    if str(REPO_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "src"))
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    suite = unittest.defaultTestLoader.loadTestsFromName(module_name)
    node_ids: list[str] = []

    def _walk(item: unittest.TestSuite | unittest.TestCase) -> None:
        if isinstance(item, unittest.TestSuite):
            for child in item:
                _walk(child)
        else:
            node_ids.append(f"{rel_path}::{item.__class__.__name__}::{item._testMethodName}")

    _walk(suite)
    cache[rel_path] = node_ids
    return node_ids


def _collect_node_ids_via_unittest(calls: list[list[str]]) -> list[str]:
    file_cache: dict[str, list[str]] = {}
    collected: list[str] = []
    for argv in calls:
        selection = _extract_pytest_selection_args(argv)
        ignores: list[str] = []
        ignore_globs: list[str] = []
        deselects: list[str] = []
        targets: list[str] = []
        i = 0
        while i < len(selection):
            arg = selection[i]
            if arg == "--ignore":
                ignores.append(_normalize_repo_rel(selection[i + 1]))
                i += 2
            elif arg.startswith("--ignore="):
                ignores.append(_normalize_repo_rel(arg.split("=", 1)[1]))
                i += 1
            elif arg == "--ignore-glob":
                ignore_globs.append(selection[i + 1])
                i += 2
            elif arg.startswith("--ignore-glob="):
                ignore_globs.append(arg.split("=", 1)[1])
                i += 1
            elif arg == "--deselect":
                deselects.append(selection[i + 1])
                i += 2
            elif arg.startswith("--deselect="):
                deselects.append(arg.split("=", 1)[1])
                i += 1
            elif arg in ("-k", "-m"):
                raise AssertionError(f"unsupported filter flag without pytest installed: {arg!r}")
            else:
                targets.append(arg)
                i += 1
        if not targets:
            targets = ["tests"]

        def _is_ignored(rel: str) -> bool:
            for ign in ignores:
                if rel == ign or rel.startswith(ign.rstrip("/") + "/"):
                    return True
            for pat in ignore_globs:
                if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(Path(rel).name, pat):
                    return True
            return False

        def _is_deselected(nid: str) -> bool:
            for ds in deselects:
                if nid == ds or nid.startswith(ds + "::"):
                    return True
            return False

        for target in targets:
            if "::" in target:
                file_part, suffix = target.split("::", 1)
                rel = _normalize_repo_rel(file_part)
                if _is_ignored(rel):
                    continue
                prefix = f"{rel}::{suffix}"
                for nid in _load_unittest_file_node_ids(rel, file_cache):
                    if (nid == prefix or nid.startswith(prefix + "::")) and not _is_deselected(nid):
                        collected.append(nid)
                continue
            rel_target = _normalize_repo_rel(target)
            abs_target = REPO_ROOT / rel_target
            if abs_target.is_dir():
                files = sorted(
                    p.relative_to(REPO_ROOT).as_posix()
                    for p in abs_target.rglob("test_*.py")
                )
            elif abs_target.is_file():
                files = [rel_target]
            else:
                raise AssertionError(f"test target does not exist: {target!r}")
            for rel in files:
                if _is_ignored(rel):
                    continue
                for nid in _load_unittest_file_node_ids(rel, file_cache):
                    if not _is_deselected(nid):
                        collected.append(nid)
    return collected


def _collect_node_ids(
    calls: list[list[str]],
    python_exe: str | None = None,
    *,
    tmp_root: Path | None = None,
) -> list[str]:
    if importlib.util.find_spec("pytest") is not None:
        return _collect_node_ids_via_pytest(calls, python_exe, tmp_root=tmp_root)
    return _collect_node_ids_via_unittest(calls)


class RunFullSuiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(os.path.realpath(self._tmp.name))
        self.home_dir = self.tmp_root / "home"
        self.run_tmp = self.tmp_root / "tmp"
        self.caller_cwd = self.tmp_root / "caller"
        self.bin_dir = self.tmp_root / "bin"
        for directory in (self.home_dir, self.run_tmp, self.caller_cwd, self.bin_dir):
            directory.mkdir()
        _link_minimal_posix_tools(self.bin_dir)
        self.log_path = self.tmp_root / "invocations.jsonl"
        self.cfg_path = self.tmp_root / "stub-cfg.json"
        self.real_python = os.path.realpath(sys.executable)
        self.active_python = _active_python_executable()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _install_cpu_stub(self, name: str, body: str) -> None:
        _write_executable(self.bin_dir / name, "#!/usr/bin/env bash\n" + body + "\n")

    def _run_script(
        self,
        *,
        cfg: dict | None = None,
        extra_env: dict[str, str] | None = None,
        args: list[str] | None = None,
        include_python: bool = True,
    ) -> tuple[subprocess.CompletedProcess, list[dict]]:
        effective_cfg = {
            "parallel_xml": OK_XML,
            "serial_xml": OK_XML,
            "parallel_rc": 0,
            "serial_rc": 0,
            "leak_scan_rc": 0,
        }
        if cfg:
            effective_cfg.update(cfg)
        self.cfg_path.write_text(json.dumps(effective_cfg), encoding="utf-8")
        if self.log_path.exists():
            self.log_path.unlink()

        py_link = self.bin_dir / "python"
        if py_link.exists() or py_link.is_symlink():
            py_link.unlink()
        if include_python:
            _make_python_stub(self.bin_dir, "python", self.real_python)
        _make_python_stub(self.bin_dir, "python3", self.real_python)

        env = {
            "PATH": str(self.bin_dir),
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.run_tmp),
            "STUB_LOG_PATH": str(self.log_path),
            "STUB_CFG_PATH": str(self.cfg_path),
        }
        if extra_env:
            env.update(extra_env)

        cmd = [str(self.bin_dir / "bash"), str(SCRIPT_PATH)] + (args or [])
        proc = subprocess.run(
            cmd,
            cwd=str(self.caller_cwd),
            env=env,
            capture_output=True,
            text=True,
        )
        records = []
        if self.log_path.exists():
            for line in self.log_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(json.loads(line))
        return proc, records

    def test_happy_path_argv_env_cwd_timings_and_cleanup(self) -> None:
        proc, records = self._run_script(extra_env={"WORKRO_SUITE_JOBS": "4"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(records), 3)

        parallel, junit_check, leak_scan = records

        # Every phase executes from physical REPO_ROOT with PYTHONPATH=src
        for rec in records:
            self.assertEqual(rec["cwd"], str(REPO_ROOT))
            self.assertEqual(rec["pythonpath"], "src")
            self.assertEqual(rec["unbuffered"], "1")
            self.assertEqual(rec["dont_write_bytecode"], "1")

        # Phase 1: single parallel pytest pass covering all of tests (including test_workro_run.py)
        self.assertEqual(parallel["bin"], "python")
        self.assertEqual(
            parallel["argv"][:-1],
            [
                "-m",
                "pytest",
                "-n",
                "4",
                "--dist",
                "loadscope",
                "-q",
                "tests",
            ],
        )
        self.assertNotIn("--ignore=tests/test_workro_run.py", parallel["argv"])
        self.assertTrue(parallel["argv"][-1].startswith("--junitxml="))
        junit_xml = parallel["argv"][-1].split("=", 1)[1]
        self.assertTrue(junit_xml.endswith("/full-suite.xml"))

        # Phase 2: junit skip check runs via python3 -I -B - <full-suite.xml>
        self.assertEqual(junit_check["bin"], "python3")
        self.assertEqual(junit_check["argv"], ["-I", "-B", "-", junit_xml])

        # Phase 3: leak scan runs via python3 -I -B scripts/leak_scan.py
        self.assertEqual(leak_scan["bin"], "python3")
        self.assertEqual(leak_scan["argv"], ["-I", "-B", "scripts/leak_scan.py"])

        # Per-phase elapsed seconds printed; no separate serial_pytest pass
        for phase in ("parallel_pytest", "junit_skip_check", "leak_scan", "total"):
            self.assertRegex(
                proc.stdout,
                rf"\[run-full-suite\] phase={phase} status=ok .*elapsed=[0-9]+s",
            )
        self.assertNotIn("phase=serial_pytest", proc.stdout)

        # Temporary junit report directory cleaned up on exit
        self.assertEqual(list(self.run_tmp.iterdir()), [])

    def test_cpu_detection_precedence_and_env_override(self) -> None:
        # 1) nproc wins over getconf and sysctl
        self._install_cpu_stub("nproc", "echo 6")
        self._install_cpu_stub("getconf", 'test "$1" = "_NPROCESSORS_ONLN" && echo 5')
        self._install_cpu_stub("sysctl", 'test "$1" = "-n" && test "$2" = "hw.ncpu" && echo 3')
        proc, records = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(records[0]["argv"][3], "6")

        # 2) WORKRO_SUITE_JOBS overrides nproc
        proc, records = self._run_script(extra_env={"WORKRO_SUITE_JOBS": "9"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(records[0]["argv"][3], "9")

        # 3) nproc fails -> falls back to getconf _NPROCESSORS_ONLN
        self._install_cpu_stub("nproc", "exit 1")
        proc, records = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(records[0]["argv"][3], "5")

        # 4) nproc and getconf absent -> falls back to sysctl -n hw.ncpu
        (self.bin_dir / "nproc").unlink()
        (self.bin_dir / "getconf").unlink()
        proc, records = self._run_script()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(records[0]["argv"][3], "3")

        # 5) All three absent and WORKRO_SUITE_JOBS unset -> fails non-zero
        (self.bin_dir / "sysctl").unlink()
        proc, records = self._run_script()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(records, [])

    def test_invalid_jobs_env_and_unexpected_args_fail_closed(self) -> None:
        for bad_jobs in ("0", "-1", "abc", "04", "2.5", "2 3"):
            with self.subTest(WORKRO_SUITE_JOBS=bad_jobs):
                proc, records = self._run_script(extra_env={"WORKRO_SUITE_JOBS": bad_jobs})
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(records, [])

        proc, records = self._run_script(args=["--unexpected"], extra_env={"WORKRO_SUITE_JOBS": "2"})
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(records, [])

    def test_junit_skip_check_enforces_ci_rule(self) -> None:
        # Skipped test fails and blocks leak_scan
        proc, records = self._run_script(
            cfg={"parallel_xml": SKIPPED_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("skipped tests are forbidden", proc.stderr)
        self.assertEqual(len(records), 2)

        # pytest.xfail is allowed (mirrors ci.yml)
        proc, records = self._run_script(
            cfg={"parallel_xml": XFAIL_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(records), 3)

        # Zero testcases executed fails
        proc, records = self._run_script(
            cfg={"parallel_xml": EMPTY_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no tests were executed", proc.stderr)
        self.assertEqual(len(records), 2)

        # Missing report file fails
        proc, records = self._run_script(
            cfg={"parallel_xml": None},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unreadable junit report", proc.stderr)
        self.assertEqual(len(records), 2)

    def test_phase_failure_exits_nonzero_and_stops_subsequent_phases(self) -> None:
        proc, records = self._run_script(
            cfg={"parallel_rc": 5},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertEqual(proc.returncode, 5)
        self.assertEqual(len(records), 1)
        self.assertRegex(proc.stderr, r"phase=parallel_pytest status=fail exit=5 elapsed=[0-9]+s")
        self.assertEqual(list(self.run_tmp.iterdir()), [])

        proc, records = self._run_script(
            cfg={"leak_scan_rc": 1},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(records), 3)
        self.assertRegex(proc.stderr, r"phase=leak_scan status=fail exit=1 elapsed=[0-9]+s")

    def test_falls_back_to_python3_when_python_not_on_path(self) -> None:
        proc, records = self._run_script(
            extra_env={"WORKRO_SUITE_JOBS": "3"},
            include_python=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0]["bin"], "python3")

    def test_symlinked_tmpdir_and_trailing_slash_cleanup(self) -> None:
        sym_tmp = self.tmp_root / "tmp-link"
        os.symlink(self.run_tmp, sym_tmp)
        proc, records = self._run_script(
            extra_env={
                "WORKRO_SUITE_JOBS": "2",
                "TMPDIR": f"{sym_tmp}/",
            }
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0]["cwd"], str(REPO_ROOT))
        self.assertEqual(list(self.run_tmp.iterdir()), [])

    def test_collected_node_ids_match_ci_full_suite_without_serial_workro_run_pass(self) -> None:
        proc, records = self._run_script(extra_env={"WORKRO_SUITE_JOBS": "4"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        script_pytest_calls = [
            rec["argv"]
            for rec in records
            if len(rec["argv"]) >= 2 and rec["argv"][0] == "-m" and rec["argv"][1] == "pytest"
        ]
        self.assertEqual(len(script_pytest_calls), 1, script_pytest_calls)
        self.assertFalse(
            _is_separate_serial_workro_run_pass(script_pytest_calls),
            f"test_workro_run.py must not run in a separate serial pass: {script_pytest_calls}",
        )
        self.assertIn("-n", script_pytest_calls[0])

        ci_pytest_calls = _capture_ci_full_suite_pytest_calls(self.tmp_root, self.real_python, self.active_python)
        self.assertTrue(ci_pytest_calls, "ci.yml full-suite branch produced no pytest calls")
        self.assertTrue(
            _is_separate_serial_workro_run_pass(ci_pytest_calls),
            "ci.yml must still run test_workro_run.py without xdist on one runner",
        )
        for call in ci_pytest_calls:
            has_xdist = any(a == "-n" or (a.startswith("-n") and len(a) > 2) for a in call[2:])
            if has_xdist:
                self.assertFalse(
                    any(a == "tests/test_workro_run.py" or a.startswith("tests/test_workro_run.py::") for a in call[2:]),
                    f"test_workro_run.py must never run inside xdist in CI: {call}",
                )

        script_ids = _collect_node_ids(script_pytest_calls, self.active_python, tmp_root=self.tmp_root)
        ci_ids = _collect_node_ids(ci_pytest_calls, self.active_python, tmp_root=self.tmp_root)
        self.assertTrue(script_ids, "run-full-suite.sh collected zero test node ids")
        self.assertEqual(len(script_ids), len(set(script_ids)), "duplicate node ids collected by run-full-suite.sh")
        self.assertEqual(len(ci_ids), len(set(ci_ids)), "duplicate node ids collected by ci.yml")

        script_set = set(script_ids)
        ci_set = set(ci_ids)
        self.assertEqual(
            script_set,
            ci_set,
            f"collected node id mismatch: missing={sorted(ci_set - script_set)[:10]} extra={sorted(script_set - ci_set)[:10]}",
        )
        workro_run_ids = [nid for nid in script_ids if nid.startswith("tests/test_workro_run.py::")]
        self.assertTrue(workro_run_ids, "tests/test_workro_run.py node ids must be collected in the parallel run")

    def test_node_id_parity_negative_controls_catch_drops_substitutions_and_serial_split(self) -> None:
        ci_pytest_calls = _capture_ci_full_suite_pytest_calls(self.tmp_root, self.real_python, self.active_python)
        ci_set = set(_collect_node_ids(ci_pytest_calls, self.active_python, tmp_root=self.tmp_root))

        # 1) Dropping test_workro_run.py via --ignore breaks node id parity even though the rest of tests/ still runs.
        dropped_calls = [
            ["-m", "pytest", "-n", "4", "--dist", "loadscope", "-q", "tests", "--ignore=tests/test_workro_run.py"]
        ]
        dropped_set = set(_collect_node_ids(dropped_calls, self.active_python, tmp_root=self.tmp_root))
        missing = ci_set - dropped_set
        self.assertTrue(missing, "ignoring test_workro_run.py must cause missing node ids")
        self.assertTrue(all(nid.startswith("tests/test_workro_run.py::") for nid in missing))

        # 2) Reverting to the old two-pass split is flagged as a separate serial test_workro_run pass.
        legacy_two_pass = [
            ["-m", "pytest", "-n", "4", "--dist", "loadfile", "-q", "tests", "--ignore=tests/test_workro_run.py"],
            ["-m", "pytest", "-q", "tests/test_workro_run.py"],
        ]
        self.assertTrue(_is_separate_serial_workro_run_pass(legacy_two_pass))

        # 3) Node id comparison catches a substituted node id even when the total test count is identical.
        sample_id = next(iter(sorted(ci_set)))
        substituted = (ci_set - {sample_id}) | {"tests/test_fake_substitution.py::Fake::test_fake"}
        self.assertEqual(len(substituted), len(ci_set))
        self.assertNotEqual(substituted, ci_set)

        # 4) Unrecognized pytest flags fail closed instead of being silently dropped.
        with self.assertRaises(AssertionError):
            _extract_pytest_selection_args(["-m", "pytest", "--unknown-selector", "tests"])

    def test_pytest_collection_uses_active_symlinked_venv_interpreter(self) -> None:
        venv_dir = self.tmp_root / "symlink-venv"
        builder = venv.EnvBuilder(symlinks=True, with_pip=False)
        context = builder.ensure_directories(venv_dir)
        builder.create(venv_dir)
        venv_python = Path(context.env_exe)
        self.assertTrue(venv_python.is_symlink(), f"expected symlinked venv python: {venv_python}")
        resolved_python = os.path.realpath(venv_python)
        self.assertNotEqual(resolved_python, str(venv_python))

        site_packages_proc = subprocess.run(
            [str(venv_python), "-B", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            capture_output=True,
            text=True,
            check=True,
        )
        site_packages = Path(os.path.realpath(site_packages_proc.stdout.strip()))
        self.assertEqual(
            os.path.commonpath([str(venv_dir), str(site_packages)]),
            str(venv_dir),
            f"venv purelib must live inside {venv_dir}: {site_packages}",
        )

        probe_log = self.tmp_root / "venv-pytest-probe.jsonl"
        fake_pytest = site_packages / "pytest"
        fake_pytest.mkdir(parents=True, exist_ok=True)
        (fake_pytest / "__init__.py").write_text("# Synthetic venv-only pytest stub\n", encoding="utf-8")
        (fake_pytest / "__main__.py").write_text(
            textwrap.dedent("""
                import json
                import os
                import sys
                from pathlib import Path

                expected_venv = os.path.realpath(os.environ["VENV_PROBE_EXPECTED_PREFIX"])
                actual_prefix = os.path.realpath(sys.prefix)
                if actual_prefix != expected_venv:
                    sys.stderr.write(f"expected venv prefix {expected_venv}, got {actual_prefix}\\n")
                    sys.exit(2)

                args = sys.argv[1:]
                if "--collect-only" not in args or "-q" not in args:
                    sys.stderr.write(f"missing --collect-only/-q in {args!r}\\n")
                    sys.exit(3)

                log_path = Path(os.environ["VENV_PROBE_LOG_PATH"])
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "executable": os.path.abspath(sys.executable),
                        "prefix": actual_prefix,
                        "args": args,
                    }) + "\\n")

                if "tests/test_venv_probe_only.py" in args:
                    print("tests/test_venv_probe_only.py::VenvProbe::test_only")
                    print("")
                    print("1 test collected in 0.01s")
                    sys.exit(0)

                nodes = [
                    *(f"tests/test_sample_{i}.py::VenvProbe::test_main" for i in range(3)),
                    *(f"tests/test_workro_run.py::VenvProbe::test_serial_{i}" for i in range(2)),
                ]
                selected = []
                for node in nodes:
                    module = node.split("::")[0]
                    if ("tests" in args or module in args or node in args) and f"--ignore={module}" not in args:
                        selected.append(node)
                print("\\n".join(selected))
                print("")
                print(f"{len(selected)} tests collected in 0.01s")
            """).lstrip(),
            encoding="utf-8",
        )

        # Positive case: run both parity tests inside the symlinked venv where pytest exists only in the venv.
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.run_tmp),
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "VENV_PROBE_EXPECTED_PREFIX": str(venv_dir),
            "VENV_PROBE_LOG_PATH": str(probe_log),
        }
        proc = subprocess.run(
            [
                str(venv_python),
                "-B",
                "-m",
                "unittest",
                "tests.test_run_full_suite.RunFullSuiteTests.test_collected_node_ids_match_ci_full_suite_without_serial_workro_run_pass",
                "tests.test_run_full_suite.RunFullSuiteTests.test_node_id_parity_negative_controls_catch_drops_substitutions_and_serial_split",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, f"venv parity tests failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertTrue(probe_log.exists(), "venv pytest probe was never invoked")
        invocations = [
            json.loads(line)
            for line in probe_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(invocations), 6, f"expected pytest collection calls from both tests: {invocations}")
        for inv in invocations:
            self.assertEqual(inv["prefix"], os.path.realpath(venv_dir))
            self.assertEqual(inv["executable"], str(venv_python))

        # Negative control: launching collection with os.path.realpath(venv_python) drops the venv
        # and fails against a venv-only target (system python either lacks pytest or lacks the target).
        probe_call = [["-m", "pytest", "-n", "4", "--dist", "loadscope", "-q", "tests/test_venv_probe_only.py"]]
        with self.assertRaises(AssertionError):
            _collect_node_ids_via_pytest(probe_call, resolved_python, tmp_root=self.tmp_root)

    def test_script_portability_and_ci_parity(self) -> None:
        syntax = subprocess.run(
            ["bash", "-n", str(SCRIPT_PATH)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        script_text = SCRIPT_PATH.read_text(encoding="utf-8")
        forbidden_patterns = (
            r"\breadlink\s+-f\b",
            r"\bstat\s+-c\b",
            r"\bdate\s+-d\b",
            r"\bgrep\s+-P\b",
            r"\bfind\b[^\n]*-printf\b",
            r"\bdeclare\s+-A\b",
            r"\bmapfile\b",
            r"\bflock\b",
            r"\btimeout\b",
            r"\$\{[^}]*,,\}",
            r"\bhead\s+-c\s+0\b",
        )
        for pattern in forbidden_patterns:
            self.assertIsNone(
                re.search(pattern, script_text),
                f"forbidden non-macOS/bash4 construct matched: {pattern}",
            )

        ci_text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        for token in (
            "pytest.xfail",
            "scripts/leak_scan.py",
        ):
            self.assertIn(token, ci_text)
            self.assertIn(token, script_text)
        self.assertIn("--dist loadscope -q tests", script_text)
        self.assertNotIn("--ignore=tests/test_workro_run.py", script_text)
        self.assertNotIn("serial_pytest", script_text)


if __name__ == "__main__":
    unittest.main()
