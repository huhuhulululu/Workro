"""Sprint-9: tests that drive a bin/ script by path are linked to that script's direct workro imports."""
from __future__ import annotations

from pathlib import Path
import os
import tempfile
import unittest

from workro import plan_check

REPO_ROOT = Path(__file__).resolve().parents[1]

TOOL_SCRIPT = """#!/usr/bin/env python3
\"\"\"Synthetic driver.\"\"\"
import sys
from workro import alpha, beta
from workro.gamma import thing
import workro.delta
from os import path
"""

ALPHA = "from workro import deep\n"


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class BinScriptTestIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="s9-binidx-")
        self.root = Path(os.path.realpath(self._tmp.name))
        root = self.root
        _write(root, "src/workro/__init__.py", "")
        for name in ("alpha", "beta", "gamma", "delta", "deep", "lonely", "brokenonly"):
            _write(root, f"src/workro/{name}.py", ALPHA if name == "alpha" else "")
        _write(root, "bin/tool", TOOL_SCRIPT)
        _write(root, "bin/broken", "#!/usr/bin/env python3\nfrom workro import brokenonly\ndef oops(:\n")
        _write(root, "bin/shell", "#!/bin/sh\nexec python3 -m workro \"$@\"\n")
        _write(root, "tests/__init__.py", "")
        _write(
            root,
            "tests/test_tool_join.py",
            "from pathlib import Path\nimport unittest\nROOT = Path(__file__).parents[1]\n"
            "DRIVER = ROOT / \"bin\" / \"tool\"\n",
        )
        _write(root, "tests/test_tool_string.py", "import subprocess\nCMD = ['python3', 'bin/tool', '--help']\n")
        _write(root, "tests/test_broken.py", "import os\nP = os.path.join('x', 'bin', 'broken')\n")
        _write(root, "tests/test_shell.py", "S = 'bin/shell'\n")
        _write(root, "tests/test_lonely.py", "from workro import lonely\n")
        _write(root, "tests/test_plain.py", "import unittest\nNOT_A_SCRIPT = 'sbin/tool bin/tools'\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def suggest(self, *files: str) -> list:
        return plan_check.suggest_targeted_verify(list(files), self.root)

    def test_test_referencing_bin_script_gets_script_imports(self) -> None:
        index = plan_check._checkout_test_imports(self.root)
        for test in ("tests/test_tool_join.py", "tests/test_tool_string.py"):
            sources = index[test]
            for name in ("alpha", "beta", "gamma", "delta"):
                self.assertIn(f"src/workro/{name}.py", sources, (test, name))
            self.assertNotIn("src/os.py", sources)
            self.assertNotIn("src/sys.py", sources)
        self.assertNotIn("src/workro/alpha.py", index["tests/test_plain.py"])
        self.assertNotIn("src/workro/alpha.py", index["tests/test_lonely.py"])

    def test_change_to_script_import_suggests_test(self) -> None:
        for name in ("alpha", "beta", "gamma", "delta"):
            self.assertEqual(
                self.suggest(f"src/workro/{name}.py"),
                [
                    "PYTHONPATH=src python3 -B -m unittest tests.test_tool_join tests.test_tool_string",
                ],
                name,
            )

    def test_unrelated_module_suggestions_unchanged(self) -> None:
        expected = ["PYTHONPATH=src python3 -B -m unittest tests.test_lonely"]
        self.assertEqual(self.suggest("src/workro/lonely.py"), expected)
        # Same answer as the index without any bin script linkage.
        (self.root / "bin" / "tool").unlink()
        (self.root / "bin" / "broken").unlink()
        self.assertEqual(self.suggest("src/workro/lonely.py"), expected)

    def test_transitive_import_not_linked(self) -> None:
        self.assertEqual(self.suggest("src/workro/deep.py"), [])
        index = plan_check._checkout_test_imports(self.root)
        self.assertNotIn("src/workro/deep.py", index["tests/test_tool_join.py"])

    def test_unparsable_and_non_python_scripts_ignored(self) -> None:
        index = plan_check._checkout_test_imports(self.root)
        self.assertNotIn("src/workro/brokenonly.py", index["tests/test_broken.py"])
        self.assertEqual(self.suggest("src/workro/brokenonly.py"), [])
        self.assertEqual(index["tests/test_shell.py"], set())
        _write(self.root, "bin/binary", "")
        (self.root / "bin" / "binary").write_bytes(b"\xff\xfe\x00garbage\x00")
        _write(self.root, "tests/test_binary.py", "B = 'bin/binary'\n")
        index = plan_check._checkout_test_imports(self.root)
        self.assertEqual(index["tests/test_binary.py"], set())


class RealCheckoutTests(unittest.TestCase):
    def test_accept_policy_suggests_workro_run(self) -> None:
        commands = plan_check.suggest_targeted_verify(["src/workro/accept_policy.py"], REPO_ROOT)
        unittest_cmds = [c for c in commands if " -m unittest " in c]
        self.assertEqual(len(unittest_cmds), 1, commands)
        self.assertIn("tests.test_workro_run", unittest_cmds[0].split())


if __name__ == "__main__":
    unittest.main()
