"""CLI cold import must not load heavy command subpackages until a command needs them."""
from __future__ import annotations

import builtins
import dis
import importlib
import contextlib
import io
import json
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

_LAZY_SYS_MODULES = (
    "workro.dispatch",
    "workro.cursor_cloud",
    "workro.remote_dispatch",
    "workro.orca_remote",
    "workro.vm_adapter",
    "workro.delivery",
    "workro.entry",
    "workro.entry_ship",
    "workro.entry_sweep",
    "workro.ship",
    "workro.intake_split",
    "workro.split_worker",
)

_LAZY_CLI_ATTRS = (
    "workro_dispatch",
    "cursor_cloud",
    "remote_dispatch",
    "orca_remote",
    "vm_adapter",
    "delivery",
    "entry",
    "entry_ship",
    "entry_sweep",
    "ship",
    "intake_split",
    "split_worker",
)

_IMPORT_ONLY_SCRIPT = """
import sys
sys.path.insert(0, {src!r})
import workro.cli  # noqa: F401
missing = [name for name in {mods!r} if name in sys.modules]
if missing:
    raise SystemExit("loaded at import: " + ",".join(missing))
"""


def _cli_source_path() -> Path:
    return SRC / "workro" / "cli.py"


def _iter_code_objects(code: types.CodeType):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _iter_code_objects(const)


def _unresolved_cli_globals() -> list[str]:
    source = _cli_source_path().read_text(encoding="utf-8")
    module_code = compile(source, str(_cli_source_path()), "exec")
    cli = importlib.import_module("workro.cli")
    lazy = set(getattr(cli, "_LAZY_SUBMODULE_ATTRS", {}))
    allowed = set(vars(cli)) | set(dir(builtins)) | lazy
    problems: list[str] = []
    for co in _iter_code_objects(module_code):
        if co.co_name == "<module>":
            continue
        for instr in dis.get_instructions(co):
            if instr.opname != "LOAD_GLOBAL":
                continue
            name = instr.argval
            if name not in allowed:
                problems.append(f"{co.co_qualname}:{name}")
    return sorted(set(problems))


class CliLazyImportTests(unittest.TestCase):
    def test_fresh_import_leaves_command_modules_unloaded(self):
        env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
        script = _IMPORT_ONLY_SCRIPT.format(src=str(SRC), mods=list(_LAZY_SYS_MODULES))
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_lazy_attributes_resolve_to_real_submodules(self):
        import workro.cli as cli

        for attr in _LAZY_CLI_ATTRS:
            with self.subTest(attr=attr):
                expected_name = "workro.dispatch" if attr == "workro_dispatch" else f"workro.{attr}"
                holder = getattr(cli, attr)
                load = getattr(holder, "_load", None)
                if load is not None:
                    load()
                mod = getattr(cli, attr)
                self.assertIsInstance(mod, types.ModuleType)
                self.assertEqual(mod.__name__, expected_name)
                self.assertIs(sys.modules[expected_name], mod)

    def test_function_bodies_only_reference_resolvable_globals(self):
        unresolved = _unresolved_cli_globals()
        self.assertEqual([], unresolved)

    def test_start_check_fails_when_command_module_import_raises(self):
        import workro.cli as cli

        real_import = importlib.import_module

        def boom(name, package=None):
            if name == ".dispatch" and package == "workro":
                raise ImportError("synthetic broken dispatch")
            return real_import(name, package)

        home = self._temp_home()
        env = {
            **os.environ,
            "PYTHONPATH": str(SRC),
            "HOME": str(home),
            "WORKRO_CONFIG_DIR": str(home / "cfg"),
        }
        (home / "cfg").mkdir(parents=True)
        with patch("workro.cli.importlib.import_module", side_effect=boom):
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["doctor", "--start-check"])
        self.assertEqual(1, code)

    def test_start_check_import_failure_reason_in_payload(self):
        real_import = importlib.import_module

        def boom(name, package=None):
            if name == ".entry" and package == "workro":
                raise ImportError("synthetic broken entry")
            return real_import(name, package)

        home = self._temp_home()
        env = {
            **os.environ,
            "PYTHONPATH": str(SRC),
            "HOME": str(home),
            "WORKRO_CONFIG_DIR": str(home / "cfg"),
        }
        (home / "cfg").mkdir(parents=True)
        script = """
import io
import json
import os
import sys
from unittest.mock import patch
import importlib
sys.path.insert(0, {src!r})
os.environ.setdefault("HOME", {home!r})
os.environ.setdefault("WORKRO_CONFIG_DIR", {cfg!r})
import workro.cli as cli
real_import = importlib.import_module
def boom(name, package=None):
    if name == ".ship" and package == "workro":
        raise ImportError("synthetic broken ship")
    return real_import(name, package)
buf = io.StringIO()
with patch("workro.cli.importlib.import_module", side_effect=boom):
    import contextlib
    with contextlib.redirect_stdout(buf):
        code = cli.main(["doctor", "--start-check"])
payload = json.loads(buf.getvalue())
if payload.get("reason") != "command_import_failed" or code != 1:
    raise SystemExit((code, payload))
""".format(src=str(SRC), home=str(home), cfg=str(home / "cfg"))
        proc = subprocess.run([sys.executable, "-B", "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    @staticmethod
    def _temp_home() -> Path:
        import tempfile

        return Path(tempfile.mkdtemp(prefix="workro-cli-lazy-"))


if __name__ == "__main__":
    unittest.main()