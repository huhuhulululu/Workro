"""bin/aro forwards to sibling bin/workro, including via symlinks on PATH."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_ARO = REPO_ROOT / "bin" / "aro"
BIN_WORKRO = REPO_ROOT / "bin" / "workro"
README = REPO_ROOT / "README.md"

STUB_WORKRO = """#!/bin/sh
set -eu
python3 -B -c 'import json,sys; print(json.dumps(sys.argv[1:])); raise SystemExit(17)' "$@"
"""


def _run(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        argv,
        env=merged,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )


class AroFileTests(unittest.TestCase):
    def test_regular_executable_shell_script(self) -> None:
        st = BIN_ARO.lstat()
        self.assertFalse(BIN_ARO.is_symlink())
        self.assertTrue(stat.S_ISREG(st.st_mode))
        self.assertTrue(st.st_mode & stat.S_IXUSR)
        head = BIN_ARO.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(head, "#!/bin/sh")


class AroDirectParityTests(unittest.TestCase):
    def test_help_matches_workro(self) -> None:
        aro = _run([str(BIN_ARO), "--help"])
        wr = _run([str(BIN_WORKRO), "--help"])
        self.assertEqual(aro.returncode, wr.returncode)
        self.assertEqual(aro.stdout, wr.stdout)
        self.assertEqual(aro.stderr, wr.stderr)
        self.assertEqual(aro.returncode, 0)

    def test_unknown_subcommand_same_exit_code(self) -> None:
        aro = _run([str(BIN_ARO), "__not_a_real_subcommand__"])
        wr = _run([str(BIN_WORKRO), "__not_a_real_subcommand__"])
        self.assertEqual(aro.returncode, wr.returncode)
        self.assertNotEqual(aro.returncode, 0)


class AroSymlinkInvocationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="aro-symlink-")
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name).resolve()

    def test_external_absolute_symlink(self) -> None:
        link = self.tmp / "aro"
        link.symlink_to(BIN_ARO)
        aro = _run([str(link), "--help"])
        wr = _run([str(BIN_WORKRO), "--help"])
        self.assertEqual(aro.returncode, 0)
        self.assertEqual(aro.stdout, wr.stdout)

    def test_bare_name_on_path(self) -> None:
        link_dir = self.tmp / "bin"
        link_dir.mkdir()
        (link_dir / "aro").symlink_to(BIN_ARO)
        env = {"PATH": f"{link_dir}{os.pathsep}/usr/bin:/bin"}
        aro = _run(["aro", "--help"], env=env)
        self.assertEqual(aro.returncode, 0)
        self.assertIn("usage", aro.stdout.lower() + aro.stderr.lower())

    def test_relative_symlink(self) -> None:
        sub = self.tmp / "nested"
        sub.mkdir()
        # self.tmp is resolved in setUp: a relative target is followed from the
        # link's physical directory, so it must be computed from that one too
        # (the system temp directory can itself sit behind a symlink).
        (sub / "aro").symlink_to(os.path.relpath(BIN_ARO, sub))
        aro = _run([str(sub / "aro"), "--help"])
        self.assertEqual(aro.returncode, 0)

    def test_multi_hop_symlink_with_spaces_in_dir(self) -> None:
        spaced = self.tmp / "my tools"
        spaced.mkdir()
        hop1 = spaced / "aro1"
        hop1.symlink_to(BIN_ARO)
        hop2 = spaced / "aro2"
        hop2.symlink_to("aro1")
        link = spaced / "aro"
        link.symlink_to("aro2")
        aro = _run([str(link), "--help"])
        self.assertEqual(aro.returncode, 0)

    def test_cdpath_relative_path_symlink(self) -> None:
        parent = self.tmp / "parent"
        pathbin = parent / "pathbin"
        pathbin.mkdir(parents=True)
        (pathbin / "aro").symlink_to(os.path.relpath(BIN_ARO, pathbin))
        # A leading ./ would make cd skip CDPATH and hide the regression.
        env = {
            "CDPATH": ".",
            "PATH": f"pathbin{os.pathsep}{os.environ.get('PATH', os.defpath)}",
        }
        wr = _run([str(BIN_WORKRO), "--help"], env=env, cwd=parent)
        aro = _run(["aro", "--help"], env=env, cwd=parent)
        self.assertEqual(wr.returncode, 0, wr.stderr)
        self.assertEqual(aro.returncode, 0, aro.stderr)
        self.assertEqual(aro.stdout, wr.stdout)
        self.assertEqual(aro.stderr, wr.stderr)


class AroSiblingPinTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="aro-pin-")
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name).resolve()
        self.decoy_dir = self.tmp / "decoy-bin"
        self.decoy_dir.mkdir()
        decoy = self.decoy_dir / "workro"
        decoy.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
        decoy.chmod(0o755)
        self.path_prefix = f"{self.decoy_dir}{os.pathsep}"

    def test_direct_invocation_ignores_path_decoy(self) -> None:
        env = {"PATH": f"{self.path_prefix}/usr/bin:/bin"}
        aro = _run([str(BIN_ARO), "--help"], env=env)
        self.assertEqual(aro.returncode, 0)
        self.assertNotEqual(aro.returncode, 42)

    def test_symlink_invocation_ignores_path_decoy(self) -> None:
        link = self.tmp / "aro"
        link.symlink_to(BIN_ARO)
        env = {"PATH": f"{self.path_prefix}/usr/bin:/bin"}
        aro = _run([str(link), "--help"], env=env)
        self.assertEqual(aro.returncode, 0)


class AroArgvFidelityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="aro-argv-")
        self.addCleanup(self._td.cleanup)
        self.isolated = Path(self._td.name).resolve()
        shutil.copy2(BIN_ARO, self.isolated / "aro")
        (self.isolated / "aro").chmod(0o755)
        stub = self.isolated / "workro"
        stub.write_text(STUB_WORKRO, encoding="utf-8")
        stub.chmod(0o755)

    def _expect_argv(self, cmd: list[str]) -> None:
        proc = _run(cmd, cwd=self.isolated)
        self.assertEqual(proc.returncode, 17, proc.stderr)
        expected = json.loads(proc.stdout.strip())
        self.assertEqual(expected, cmd[1:])

    def test_direct_spaces_empty_and_flags(self) -> None:
        self._expect_argv([str(self.isolated / "aro"), "a b", "", "--", "-v"])

    def test_via_symlink_spaces_empty_and_flags(self) -> None:
        sub = self.isolated / "linkdir"
        sub.mkdir()
        (sub / "aro").symlink_to(self.isolated / "aro")
        self._expect_argv([str(sub / "aro"), "a b", "", "--", "-v"])


class AroReadmeCompatTests(unittest.TestCase):
    def test_workro_still_runs(self) -> None:
        proc = _run([str(BIN_WORKRO), "--help"])
        self.assertEqual(proc.returncode, 0)

    def test_import_workro(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", "import workro; print('ok')"],
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "ok")

    def test_readme_mentions_aro_and_compat(self) -> None:
        text = README.read_text(encoding="utf-8")
        self.assertIn("aro", text)
        self.assertIn("向后兼容", text)
        self.assertIn("bin/aro", text)


if __name__ == "__main__":
    unittest.main()
