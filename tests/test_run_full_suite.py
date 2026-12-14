"""Tests for scripts/ci/run-full-suite.sh using stubbed tools on PATH (no real suite run)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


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
        if not target.exists():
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
        self.assertEqual(len(records), 4)

        parallel, serial, junit_check, leak_scan = records

        # Every phase executes from physical REPO_ROOT with PYTHONPATH=src
        for rec in records:
            self.assertEqual(rec["cwd"], str(REPO_ROOT))
            self.assertEqual(rec["pythonpath"], "src")
            self.assertEqual(rec["unbuffered"], "1")
            self.assertEqual(rec["dont_write_bytecode"], "1")

        # Phase 1: parallel pytest
        self.assertEqual(parallel["bin"], "python")
        self.assertEqual(
            parallel["argv"][:-1],
            [
                "-m",
                "pytest",
                "-n",
                "4",
                "--dist",
                "loadfile",
                "-q",
                "tests",
                "--ignore=tests/test_workro_run.py",
            ],
        )
        self.assertTrue(parallel["argv"][-1].startswith("--junitxml="))
        parallel_xml = parallel["argv"][-1].split("=", 1)[1]
        self.assertTrue(parallel_xml.endswith("/parallel.xml"))

        # Phase 2: serial pytest
        self.assertEqual(serial["bin"], "python")
        self.assertEqual(
            serial["argv"][:-1],
            ["-m", "pytest", "-q", "tests/test_workro_run.py"],
        )
        self.assertTrue(serial["argv"][-1].startswith("--junitxml="))
        serial_xml = serial["argv"][-1].split("=", 1)[1]
        self.assertTrue(serial_xml.endswith("/serial.xml"))

        # Phase 3: junit skip check runs via python3 -I -B - <parallel.xml> <serial.xml>
        self.assertEqual(junit_check["bin"], "python3")
        self.assertEqual(junit_check["argv"], ["-I", "-B", "-", parallel_xml, serial_xml])

        # Phase 4: leak scan runs via python3 -I -B scripts/leak_scan.py
        self.assertEqual(leak_scan["bin"], "python3")
        self.assertEqual(leak_scan["argv"], ["-I", "-B", "scripts/leak_scan.py"])

        # Per-phase elapsed seconds printed
        for phase in ("parallel_pytest", "serial_pytest", "junit_skip_check", "leak_scan", "total"):
            self.assertRegex(
                proc.stdout,
                rf"\[run-full-suite\] phase={phase} status=ok .*elapsed=[0-9]+s",
            )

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
        # Skipped test in parallel report fails and blocks leak_scan
        proc, records = self._run_script(
            cfg={"parallel_xml": SKIPPED_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("skipped tests are forbidden", proc.stderr)
        self.assertEqual(len(records), 3)

        # Skipped test in serial report fails and blocks leak_scan
        proc, records = self._run_script(
            cfg={"serial_xml": SKIPPED_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("skipped tests are forbidden", proc.stderr)
        self.assertEqual(len(records), 3)

        # pytest.xfail is allowed (mirrors ci.yml)
        proc, records = self._run_script(
            cfg={"parallel_xml": XFAIL_XML, "serial_xml": XFAIL_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(records), 4)

        # Zero testcases executed fails
        proc, records = self._run_script(
            cfg={"parallel_xml": EMPTY_XML},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no tests were executed", proc.stderr)
        self.assertEqual(len(records), 3)

        # Missing report file fails
        proc, records = self._run_script(
            cfg={"serial_xml": None},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unreadable junit report", proc.stderr)
        self.assertEqual(len(records), 3)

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
            cfg={"serial_rc": 3},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(len(records), 2)
        self.assertRegex(proc.stderr, r"phase=serial_pytest status=fail exit=3 elapsed=[0-9]+s")

        proc, records = self._run_script(
            cfg={"leak_scan_rc": 1},
            extra_env={"WORKRO_SUITE_JOBS": "2"},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(records), 4)
        self.assertRegex(proc.stderr, r"phase=leak_scan status=fail exit=1 elapsed=[0-9]+s")

    def test_falls_back_to_python3_when_python_not_on_path(self) -> None:
        proc, records = self._run_script(
            extra_env={"WORKRO_SUITE_JOBS": "3"},
            include_python=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]["bin"], "python3")
        self.assertEqual(records[1]["bin"], "python3")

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
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0]["cwd"], str(REPO_ROOT))
        self.assertEqual(list(self.run_tmp.iterdir()), [])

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
            "--dist loadfile -q tests",
            "--ignore=tests/test_workro_run.py",
            "tests/test_workro_run.py",
            "pytest.xfail",
            "scripts/leak_scan.py",
        ):
            self.assertIn(token, ci_text)
            self.assertIn(token, script_text)


if __name__ == "__main__":
    unittest.main()
