"""Tests for D7-06 multi-stack verify suggestions and PYTHONPATH=src gate parameterization."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from workro import accept_scope, plan_check


def _git_env(home_dir: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home_dir,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Workro Fixture",
        "GIT_COMMITTER_NAME": "Workro Fixture",
        "GIT_AUTHOR_EMAIL": "fixture.invalid",
        "GIT_COMMITTER_EMAIL": "fixture.invalid",
    }
    return env


def _assert_plain_verify_commands(test_case: unittest.TestCase, commands: list[str]) -> None:
    parsed, err = accept_scope._parse_command_sequence(commands)
    test_case.assertIsNone(err, f"unexpected parser rejection for {commands!r}: {err}")
    test_case.assertIsNotNone(parsed)


class MultiStackSuggestTargetedVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-c8c-suggest-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))

    def _new_checkout(self, name: str) -> Path:
        checkout = self.root / name
        checkout.mkdir(parents=True, exist_ok=True)
        return checkout

    def _write(self, checkout: Path, rel_path: str, content: str) -> Path:
        target = checkout / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def test_workro_python_src_unittest_behavior_preserved(self) -> None:
        co = self._new_checkout("py-src-unittest")
        self._write(co, "src/example/core.py", "VALUE = 1\n")
        self._write(co, "tests/test_core.py", "import example.core\n")
        self._write(co, "scripts/leak_scan.py", "raise SystemExit(0)\n")

        cmds = plan_check.suggest_targeted_verify(["src/example/core.py"], co)
        self.assertEqual(
            cmds,
            [
                "PYTHONPATH=src python3 -B -m unittest tests.test_core",
                "python3 scripts/leak_scan.py",
            ],
        )
        _assert_plain_verify_commands(self, cmds)

        no_co = plan_check.suggest_targeted_verify(["tests/test_only.py"], None)
        self.assertEqual(no_co, ["PYTHONPATH=src python3 -B -m unittest tests.test_only"])

    def test_python_non_src_unittest_omits_pythonpath_src(self) -> None:
        co = self._new_checkout("py-flat-unittest")
        self._write(co, "pyproject.toml", '[project]\nname = "demo"\nversion = "0.1.0"\n')
        self._write(co, "demo/core.py", "VALUE = 1\n")
        self._write(co, "tests/test_core.py", "import unittest\nimport demo.core\n")

        cmds = plan_check.suggest_targeted_verify(["demo/core.py"], co)
        self.assertEqual(cmds, ["python3 -B -m unittest tests.test_core"])
        _assert_plain_verify_commands(self, cmds)

    def test_python_pytest_non_src_targeted_and_repo_fallback(self) -> None:
        co = self._new_checkout("py-pytest-flat")
        self._write(
            co,
            "pyproject.toml",
            '[project]\nname = "demo"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        )
        self._write(co, "app/service.py", "VALUE = 1\n")
        self._write(co, "app/untested.py", "VALUE = 2\n")
        self._write(co, "tests/test_service.py", "from app import service\n")

        by_import = plan_check.suggest_targeted_verify(["app/service.py"], co)
        self.assertEqual(by_import, ["python3 -m pytest tests/test_service.py"])
        _assert_plain_verify_commands(self, by_import)

        by_direct = plan_check.suggest_targeted_verify(["tests/test_service.py"], co)
        self.assertEqual(by_direct, ["python3 -m pytest tests/test_service.py"])

        fallback_py = plan_check.suggest_targeted_verify(["app/untested.py"], co)
        self.assertEqual(fallback_py, ["python3 -m pytest"])

        fallback_manifest = plan_check.suggest_targeted_verify(["pyproject.toml"], co)
        self.assertEqual(fallback_manifest, ["python3 -m pytest"])

        self.assertEqual(plan_check.suggest_targeted_verify(["docs/readme.md"], co), [])
        self.assertEqual(plan_check.suggest_targeted_verify([], co), [])

    def test_python_pytest_src_layout_and_configured_pythonpath(self) -> None:
        co = self._new_checkout("py-pytest-src")
        self._write(co, "pytest.ini", "[pytest]\naddopts = -q\n")
        self._write(co, "src/mylib/core.py", "VALUE = 1\n")
        self._write(co, "tests/test_core.py", "import mylib.core\n")

        cmds = plan_check.suggest_targeted_verify(["src/mylib/core.py"], co)
        self.assertEqual(cmds, ["PYTHONPATH=src python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, cmds)

        # When pytest.ini already configures pythonpath = src, omit redundant PYTHONPATH=src.
        self._write(co, "pytest.ini", "[pytest]\npythonpath = src\n")
        cmds_pp = plan_check.suggest_targeted_verify(["src/mylib/core.py"], co)
        self.assertEqual(cmds_pp, ["python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, cmds_pp)

    def test_python_pytest_detected_from_test_dir_and_pytest_import(self) -> None:
        co = self._new_checkout("py-pytest-testdir")
        self._write(co, "calc.py", "def add(a, b): return a + b\n")
        self._write(co, "pytest.ini", "[pytest]\n")
        self._write(co, "test/test_calc.py", "import calc\n")

        cmds = plan_check.suggest_targeted_verify(["calc.py"], co)
        self.assertEqual(cmds, ["python3 -m pytest test/test_calc.py"])
        _assert_plain_verify_commands(self, cmds)

        co2 = self._new_checkout("py-pytest-import-only")
        self._write(co2, "helper.py", "X = 1\n")
        self._write(co2, "tests/test_helper.py", "import pytest\nimport helper\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["helper.py"], co2),
            ["python3 -m pytest tests/test_helper.py"],
        )

    def test_node_vitest_jest_and_package_managers(self) -> None:
        co = self._new_checkout("node-vitest")
        self._write(
            co,
            "package.json",
            json.dumps({
                "name": "web-demo",
                "scripts": {"test": "vitest run"},
                "devDependencies": {"vitest": "^2.0.0"},
            }),
        )
        self._write(co, "src/math.ts", "export const add = (a: number, b: number) => a + b;\n")
        self._write(co, "src/math.test.ts", "import { add } from './math';\n")
        self._write(co, "src/orphan.ts", "export const x = 1;\n")

        targeted = plan_check.suggest_targeted_verify(["src/math.ts"], co)
        self.assertEqual(targeted, ["npx vitest run src/math.test.ts"])
        _assert_plain_verify_commands(self, targeted)

        direct = plan_check.suggest_targeted_verify(["src/math.test.ts"], co)
        self.assertEqual(direct, ["npx vitest run src/math.test.ts"])

        fallback = plan_check.suggest_targeted_verify(["src/orphan.ts"], co)
        self.assertEqual(fallback, ["npm test"])
        _assert_plain_verify_commands(self, fallback)

        self.assertEqual(plan_check.suggest_targeted_verify(["docs/guide.md"], co), [])

        # Jest with pnpm lockfile and companion test under tests/.
        co_jest = self._new_checkout("node-jest-pnpm")
        self._write(
            co_jest,
            "package.json",
            json.dumps({
                "name": "api-demo",
                "scripts": {"test": "jest"},
                "devDependencies": {"jest": "^29.0.0"},
            }),
        )
        self._write(co_jest, "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
        self._write(co_jest, "src/app.js", "module.exports = {};\n")
        self._write(co_jest, "tests/app.spec.js", "test('ok', () => {});\n")

        jest_cmds = plan_check.suggest_targeted_verify(["src/app.js"], co_jest)
        self.assertEqual(jest_cmds, ["pnpm exec jest tests/app.spec.js"])
        _assert_plain_verify_commands(self, jest_cmds)

        self.assertEqual(plan_check.suggest_targeted_verify(["package.json"], co_jest), ["pnpm test"])

        # npm default placeholder test script falls back to tsc when tsconfig.json exists.
        co_ts = self._new_checkout("node-ts-placeholder")
        self._write(
            co_ts,
            "package.json",
            json.dumps({
                "name": "ts-only",
                "scripts": {"test": 'echo "Error: no test specified" && exit 1'},
            }),
        )
        self._write(co_ts, "tsconfig.json", "{}\n")
        self._write(co_ts, "src/index.ts", "export const ok = true;\n")
        ts_cmds = plan_check.suggest_targeted_verify(["src/index.ts"], co_ts)
        self.assertEqual(ts_cmds, ["npx tsc --noEmit"])
        _assert_plain_verify_commands(self, ts_cmds)

    def test_python_pytest_config_precedence_and_multiline_pyproject_toml(self) -> None:
        # pytest.ini takes precedence over pyproject.toml, so an empty [pytest]
        # section in pytest.ini masks pythonpath = ["src"] in pyproject.toml.
        co = self._new_checkout("py-pytest-precedence-ini")
        self._write(co, "pytest.ini", "[pytest]\n")
        self._write(
            co,
            "pyproject.toml",
            '[tool.pytest.ini_options]\npythonpath = [\n  "src",\n]\n',
        )
        self._write(co, "src/mylib/core.py", "VALUE = 1\n")
        self._write(co, "tests/test_core.py", "import mylib.core\n")

        cmds = plan_check.suggest_targeted_verify(["src/mylib/core.py"], co)
        self.assertEqual(cmds, ["PYTHONPATH=src python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, cmds)

        # Without pytest.ini, multiline pythonpath in pyproject.toml IS active.
        (co / "pytest.ini").unlink()
        cmds_pyproject = plan_check.suggest_targeted_verify(["src/mylib/core.py"], co)
        self.assertEqual(cmds_pyproject, ["python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, cmds_pyproject)

        # pyproject.toml without [tool.pytest.ini_options] falls through to tox.ini [pytest].
        co_tox = self._new_checkout("py-pytest-precedence-tox")
        self._write(co_tox, "pyproject.toml", '[project]\nname = "demo"\n')
        self._write(co_tox, "tox.ini", "[pytest]\npythonpath = src\n")
        self._write(co_tox, "src/mylib/core.py", "VALUE = 1\n")
        self._write(co_tox, "tests/test_core.py", "import mylib.core\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/mylib/core.py"], co_tox),
            ["python3 -m pytest tests/test_core.py"],
        )

        # Adding [tool.pytest.ini_options] without pythonpath overrides tox.ini.
        self._write(
            co_tox,
            "pyproject.toml",
            '[project]\nname = "demo"\n\n[tool.pytest.ini_options]\naddopts = "-q"\n',
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/mylib/core.py"], co_tox),
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
        )

    def test_python_pytest_nested_config_overrides_root_pythonpath(self) -> None:
        co = self._new_checkout("py-pytest-nested-ini")
        self._write(co, "pytest.ini", "[pytest]\npythonpath = src\n")
        self._write(co, "tests/pytest.ini", "[pytest]\naddopts = -q\n")
        self._write(co, "src/mylib/core.py", "VALUE = 1\n")
        self._write(co, "src/mylib/untested.py", "VALUE = 2\n")
        self._write(co, "tests/test_core.py", "import mylib.core\n")
        self._write(co, "other/test_other.py", "import mylib.core\n")

        # Nested tests/pytest.ini lacks pythonpath = src, so targeted commands MUST retain PYTHONPATH=src.
        by_src = plan_check.suggest_targeted_verify(["src/mylib/core.py"], co)
        self.assertEqual(by_src, ["PYTHONPATH=src python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, by_src)

        by_test = plan_check.suggest_targeted_verify(["tests/test_core.py"], co)
        self.assertEqual(by_test, ["PYTHONPATH=src python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, by_test)

        # Multiple targets spanning tests/ and other/ share repo root as common ancestor,
        # so pytest selects only root pytest.ini (pythonpath = src) and omits PYTHONPATH=src.
        by_multi = plan_check.suggest_targeted_verify(["tests/test_core.py", "other/test_other.py"], co)
        self.assertEqual(
            by_multi,
            ["python3 -m pytest other/test_other.py tests/test_core.py"],
        )
        _assert_plain_verify_commands(self, by_multi)

        # Bare pytest at repo root still uses root pytest.ini (pythonpath = src).
        bare = plan_check.suggest_targeted_verify(["src/mylib/untested.py"], co)
        self.assertEqual(bare, ["python3 -m pytest"])
        _assert_plain_verify_commands(self, bare)

        # When tests/pytest.ini sets pythonpath = src, nested config supersedes root and
        # resolves src relative to tests/ (tests/src != src), so single-dir targets under tests/ retain PYTHONPATH=src,
        # while spanning targets across tests/ and other/ still select root pytest.ini.
        self._write(co, "tests/pytest.ini", "[pytest]\npythonpath = src\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/mylib/core.py"], co),
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py", "other/test_other.py"], co),
            ["python3 -m pytest other/test_other.py tests/test_core.py"],
        )

        # Relative ../src from tests/pytest.ini resolves to repo-root src, allowing omission.
        self._write(co, "tests/pytest.ini", "[pytest]\npythonpath = ../src\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["python3 -m pytest tests/test_core.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/mylib/core.py"], co),
            ["python3 -m pytest tests/test_core.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py", "other/test_other.py"], co),
            ["python3 -m pytest other/test_other.py tests/test_core.py"],
        )

        # When tests/pytest.ini does not exist, root pytest.ini applies and omitting PYTHONPATH=src is allowed.
        (co / "tests" / "pytest.ini").unlink()
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["python3 -m pytest tests/test_core.py"],
        )

        # Nested pyproject.toml without [tool.pytest.ini_options] falls through to root pytest.ini.
        self._write(co, "tests/pyproject.toml", '[project]\nname = "nested"\n')
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["python3 -m pytest tests/test_core.py"],
        )

        # Adding [tool.pytest.ini_options] without pythonpath supersedes root pytest.ini.
        self._write(co, "tests/pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-q"\n')
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
        )
        (co / "tests" / "pyproject.toml").unlink()

        # Escaping symlink at tests/pytest.ini fails closed and retains PYTHONPATH=src.
        outside_ini = self.root / "outside_pytest.ini"
        outside_ini.write_text("[pytest]\npythonpath = ../src\n", encoding="utf-8")
        (co / "tests" / "pytest.ini").symlink_to(outside_ini)
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
        )

    def test_python_pytest_nested_config_without_root_resolves_relative_pythonpath(self) -> None:
        # Case 1: Repo with src/mylib, NO root pytest config, and tests/pytest.ini with pythonpath = src.
        # pytest resolves `src` to `tests/src` != `src`, so PYTHONPATH=src MUST be retained.
        co = self._new_checkout("py-pytest-nested-no-root")
        self._write(co, "src/mylib/__init__.py", "")
        self._write(co, "src/mylib/core.py", "VALUE = 1\n")
        self._write(co, "src/mylib/untested.py", "VALUE = 2\n")
        self._write(co, "tests/pytest.ini", "[pytest]\npythonpath = src\n")
        self._write(co, "tests/test_core.py", "import mylib.core\n")

        by_test = plan_check.suggest_targeted_verify(["tests/test_core.py"], co)
        self.assertEqual(by_test, ["PYTHONPATH=src python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, by_test)

        by_src = plan_check.suggest_targeted_verify(["src/mylib/core.py"], co)
        self.assertEqual(by_src, ["PYTHONPATH=src python3 -m pytest tests/test_core.py"])
        _assert_plain_verify_commands(self, by_src)

        # Case 2: Updating tests/pytest.ini to pythonpath = ../src resolves to repo-root src,
        # allowing omission of PYTHONPATH=src for targets under tests/ (while root fallback keeps it).
        self._write(co, "tests/pytest.ini", "[pytest]\npythonpath = ../src\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], co),
            ["python3 -m pytest tests/test_core.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/mylib/core.py"], co),
            ["python3 -m pytest tests/test_core.py"],
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/mylib/untested.py"], co),
            ["PYTHONPATH=src python3 -m pytest"],
        )

        # Deeply nested tests/unit/pytest.ini resolves relative to tests/unit/.
        self._write(co, "tests/unit/test_sub.py", "import mylib.core\n")
        self._write(co, "tests/unit/pytest.ini", "[pytest]\npythonpath = ../src\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/unit/test_sub.py"], co),
            ["PYTHONPATH=src python3 -m pytest tests/unit/test_sub.py"],
        )
        self._write(co, "tests/unit/pytest.ini", "[pytest]\npythonpath = ../../src\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/unit/test_sub.py"], co),
            ["python3 -m pytest tests/unit/test_sub.py"],
        )

        # Direct helper checks for root vs nested resolution and unsafe config_dir handling.
        self.assertTrue(plan_check._pythonpath_entries_include("src", "src"))
        self.assertTrue(plan_check._pythonpath_entries_include("./src/", "src", config_dir="."))
        self.assertFalse(plan_check._pythonpath_entries_include("src", "src", config_dir="tests"))
        self.assertFalse(plan_check._pythonpath_entries_include("./src", "src", config_dir="tests"))
        self.assertTrue(plan_check._pythonpath_entries_include("../src", "src", config_dir="tests"))
        self.assertTrue(plan_check._pythonpath_entries_include(".././src/", "src", config_dir="tests/"))
        self.assertFalse(plan_check._pythonpath_entries_include("../src", "src", config_dir="tests/unit"))
        self.assertTrue(plan_check._pythonpath_entries_include("../../src", "src", config_dir="tests/unit"))
        self.assertFalse(plan_check._pythonpath_entries_include("../src", "src", config_dir="../escape"))
        self.assertFalse(plan_check._pythonpath_entries_include("src", "src", config_dir="/etc"))

    def test_node_preserves_configured_test_script_runtime_setup(self) -> None:
        # node --test with --require setup must NOT be downgraded to bare `node --test <target>`.
        co_node_setup = self._new_checkout("node-test-require-setup")
        self._write(
            co_node_setup,
            "package.json",
            json.dumps({
                "name": "node-setup-demo",
                "scripts": {"test": "node --test --require ./setup.cjs"},
            }),
        )
        self._write(co_node_setup, "setup.cjs", "globalThis.SETUP = true;\n")
        self._write(co_node_setup, "src/app.js", "module.exports = { ok: true };\n")
        self._write(co_node_setup, "src/app.test.js", "const test = require('node:test');\n")

        node_setup_cmds = plan_check.suggest_targeted_verify(["src/app.js"], co_node_setup)
        self.assertEqual(node_setup_cmds, ["npm test"])
        _assert_plain_verify_commands(self, node_setup_cmds)

        # Bare unadorned `node --test` can still target companion test files directly.
        self._write(
            co_node_setup,
            "package.json",
            json.dumps({
                "name": "node-plain-demo",
                "scripts": {"test": "node --test"},
            }),
        )
        node_plain_cmds = plan_check.suggest_targeted_verify(["src/app.js"], co_node_setup)
        self.assertEqual(node_plain_cmds, ["node --test src/app.test.js"])
        _assert_plain_verify_commands(self, node_plain_cmds)

        # Vitest script with custom config/flags preserves configured script via npm test.
        co_vitest_cfg = self._new_checkout("node-vitest-custom-config")
        self._write(
            co_vitest_cfg,
            "package.json",
            json.dumps({
                "name": "vitest-custom",
                "scripts": {"test": "vitest run --config vitest.unit.config.ts"},
                "devDependencies": {"vitest": "^2.0.0"},
            }),
        )
        self._write(co_vitest_cfg, "src/math.ts", "export const x = 1;\n")
        self._write(co_vitest_cfg, "src/math.test.ts", "export {};\n")
        vitest_cfg_cmds = plan_check.suggest_targeted_verify(["src/math.ts"], co_vitest_cfg)
        self.assertEqual(vitest_cfg_cmds, ["npm test"])
        _assert_plain_verify_commands(self, vitest_cfg_cmds)

        # Jest script with env/flags under pnpm preserves configured script via pnpm test.
        co_jest_env = self._new_checkout("node-jest-custom-env")
        self._write(
            co_jest_env,
            "package.json",
            json.dumps({
                "name": "jest-custom",
                "scripts": {"test": "NODE_OPTIONS=--experimental-vm-modules jest --runInBand"},
                "devDependencies": {"jest": "^29.0.0"},
            }),
        )
        self._write(co_jest_env, "pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
        self._write(co_jest_env, "src/api.js", "module.exports = {};\n")
        self._write(co_jest_env, "tests/api.test.js", "test('ok', () => {});\n")
        jest_env_cmds = plan_check.suggest_targeted_verify(["src/api.js"], co_jest_env)
        self.assertEqual(jest_env_cmds, ["pnpm test"])
        _assert_plain_verify_commands(self, jest_env_cmds)

        # Lifecycle pretest hook must not be bypassed by direct runner invocation.
        co_pretest = self._new_checkout("node-pretest-hook")
        self._write(
            co_pretest,
            "package.json",
            json.dumps({
                "name": "pretest-demo",
                "scripts": {"pretest": "npm run build", "test": "vitest run"},
                "devDependencies": {"vitest": "^2.0.0"},
            }),
        )
        self._write(co_pretest, "src/util.ts", "export const y = 2;\n")
        self._write(co_pretest, "src/util.test.ts", "export {};\n")
        pretest_cmds = plan_check.suggest_targeted_verify(["src/util.ts"], co_pretest)
        self.assertEqual(pretest_cmds, ["npm test"])
        _assert_plain_verify_commands(self, pretest_cmds)

    def test_swift_package_and_xcode_project_suggestions(self) -> None:
        co = self._new_checkout("swift-spm")
        self._write(
            co,
            "Package.swift",
            (
                "// swift-tools-version: 5.9\n"
                "import PackageDescription\n"
                "let package = Package(\n"
                "    name: \"Core\",\n"
                "    targets: [\n"
                "        .target(name: \"Core\"),\n"
                "        .testTarget(name: \"CoreTests\", dependencies: [\"Core\"]),\n"
                "        .testTarget(name: \"ExtraTests\", dependencies: [\"Core\"]),\n"
                "    ]\n"
                ")\n"
            ),
        )
        self._write(co, "Sources/Core/Parser.swift", "struct Parser {}\n")
        self._write(co, "Sources/Core/Lexer.swift", "struct Lexer {}\n")
        self._write(co, "Sources/Core/Helper.swift", "struct Helper {}\n")
        self._write(co, "Tests/CoreTests/ParserTests.swift", "import XCTest\nfinal class ParserTests: XCTestCase {}\n")
        self._write(co, "Tests/CoreTests/LexerTests.swift", "import XCTest\nfinal class LexerTests: XCTestCase {}\n")
        self._write(co, "Tests/ExtraTests/ExtraTests.swift", "import XCTest\nfinal class ExtraTests: XCTestCase {}\n")

        single = plan_check.suggest_targeted_verify(["Sources/Core/Parser.swift"], co)
        self.assertEqual(single, ["swift test --filter ParserTests"])
        _assert_plain_verify_commands(self, single)

        same_target = plan_check.suggest_targeted_verify(
            ["Sources/Core/Parser.swift", "Sources/Core/Lexer.swift"], co
        )
        self.assertEqual(same_target, ["swift test --filter CoreTests"])
        _assert_plain_verify_commands(self, same_target)

        multi_target = plan_check.suggest_targeted_verify(
            ["Tests/CoreTests/ParserTests.swift", "Tests/ExtraTests/ExtraTests.swift"], co
        )
        self.assertEqual(multi_target, ["swift test"])
        _assert_plain_verify_commands(self, multi_target)

        unmatched = plan_check.suggest_targeted_verify(["Sources/Core/Helper.swift"], co)
        self.assertEqual(unmatched, ["swift test"])

        self.assertEqual(plan_check.suggest_targeted_verify(["README.md"], co), [])

        # Xcode project with shared scheme.
        co_xc = self._new_checkout("ios-xcode")
        self._write(co_xc, "SampleApp.xcodeproj/project.pbxproj", "// pbxproj\n")
        self._write(co_xc, "SampleApp.xcodeproj/xcshareddata/xcschemes/SampleScheme.xcscheme", "<Scheme/>\n")
        self._write(co_xc, "SampleApp/ContentView.swift", "struct ContentView {}\n")

        xc_cmds = plan_check.suggest_targeted_verify(["SampleApp/ContentView.swift"], co_xc)
        self.assertEqual(xc_cmds, ["xcodebuild test -project SampleApp.xcodeproj -scheme SampleScheme"])
        _assert_plain_verify_commands(self, xc_cmds)

    def test_swift_filters_use_verified_test_names_not_filenames(self) -> None:
        # Case A: Companion file name differs from XCTestCase class name.
        co_a = self._new_checkout("swift-mismatch-xctest")
        self._write(
            co_a,
            "Package.swift",
            (
                "// swift-tools-version: 5.9\n"
                "let package = Package(targets: [.testTarget(name: \"CoreTests\", dependencies: [\"Core\"])])\n"
            ),
        )
        self._write(co_a, "Sources/Core/Parser.swift", "struct Parser {}\n")
        self._write(
            co_a,
            "Tests/CoreTests/ParserTests.swift",
            (
                "import XCTest\n"
                "// final class CommentedOut: XCTestCase {}\n"
                "private struct HelperFixture { let raw: String }\n"
                "final class ParsingBehavior: XCTestCase {\n"
                "    func testParse() {}\n"
                "}\n"
            ),
        )
        by_src = plan_check.suggest_targeted_verify(["Sources/Core/Parser.swift"], co_a)
        self.assertEqual(by_src, ["swift test --filter ParsingBehavior"])
        self.assertNotIn("ParserTests", by_src[0])
        _assert_plain_verify_commands(self, by_src)

        by_test = plan_check.suggest_targeted_verify(["Tests/CoreTests/ParserTests.swift"], co_a)
        self.assertEqual(by_test, ["swift test --filter ParsingBehavior"])
        _assert_plain_verify_commands(self, by_test)

        # Case B: Custom base class (no recognizable XCTestCase/@Suite) must never filter by filename stem.
        co_b_minimal = self._new_checkout("swift-custom-base-minimal")
        self._write(co_b_minimal, "Package.swift", "// swift-tools-version: 5.9\n")
        self._write(
            co_b_minimal,
            "Tests/CoreTests/CustomSuite.swift",
            "import XCTest\nfinal class CustomSuite: BaseTestCase {\n    func testWorks() {}\n}\n",
        )
        custom_minimal = plan_check.suggest_targeted_verify(["Tests/CoreTests/CustomSuite.swift"], co_b_minimal)
        self.assertEqual(custom_minimal, ["swift test"])
        _assert_plain_verify_commands(self, custom_minimal)

        # With explicit default-path .testTarget(name: "CoreTests"), falls back to verified target, not filename.
        self._write(
            co_b_minimal,
            "Package.swift",
            "// swift-tools-version: 5.9\nlet p = Package(targets: [.testTarget(name: \"CoreTests\")])\n",
        )
        custom_verified_target = plan_check.suggest_targeted_verify(
            ["Tests/CoreTests/CustomSuite.swift"], co_b_minimal
        )
        self.assertEqual(custom_verified_target, ["swift test --filter CoreTests"])
        self.assertNotIn("CustomSuite", custom_verified_target[0])
        _assert_plain_verify_commands(self, custom_verified_target)

        # Custom path: in Package.swift maps Tests/CoreTests to RenamedCoreTests (never assumes dir == target).
        self._write(
            co_b_minimal,
            "Package.swift",
            (
                "// swift-tools-version: 5.9\n"
                "let p = Package(targets: [.testTarget(name: \"RenamedCoreTests\", path: \"Tests/CoreTests\")])\n"
            ),
        )
        custom_renamed_target = plan_check.suggest_targeted_verify(
            ["Tests/CoreTests/CustomSuite.swift"], co_b_minimal
        )
        self.assertEqual(custom_renamed_target, ["swift test --filter RenamedCoreTests"])
        _assert_plain_verify_commands(self, custom_renamed_target)

        # Dynamic/unverifiable custom path: in Package.swift falls back to full swift test.
        self._write(
            co_b_minimal,
            "Package.swift",
            "// swift-tools-version: 5.9\nlet p = Package(targets: [.testTarget(name: \"CoreTests\", path: dirVar)])\n",
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["Tests/CoreTests/CustomSuite.swift"], co_b_minimal),
            ["swift test"],
        )

        # Case C: Swift Testing @Suite struct in a differently named file uses verified suite name.
        co_c = self._new_checkout("swift-testing-suite")
        self._write(co_c, "Package.swift", "// swift-tools-version: 5.9\n")
        self._write(
            co_c,
            "Tests/CoreTests/FeatureChecks.swift",
            (
                "import Testing\n"
                "@Suite(\"Feature checks\")\n"
                "struct MyFeatureSuite {\n"
                "    @Test func works() {}\n"
                "}\n"
            ),
        )
        suite_cmds = plan_check.suggest_targeted_verify(["Tests/CoreTests/FeatureChecks.swift"], co_c)
        self.assertEqual(suite_cmds, ["swift test --filter MyFeatureSuite"])
        self.assertNotIn("FeatureChecks", suite_cmds[0])
        _assert_plain_verify_commands(self, suite_cmds)

        # Multiple test suites or top-level @Test outside a suite must not emit a partial class filter.
        self._write(
            co_c,
            "Tests/CoreTests/MixedTests.swift",
            (
                "import Testing\n"
                "@Suite struct FirstSuite { @Test func a() {} }\n"
                "@Test func standalone() {}\n"
            ),
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["Tests/CoreTests/MixedTests.swift"], co_c),
            ["swift test"],
        )

    def test_security_rejects_escaping_symlinks_and_unsafe_paths(self) -> None:
        outside_pkg = self.root / "outside_package.json"
        outside_pkg.write_text(json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8")
        co = self._new_checkout("unsafe-repo")
        (co / "package.json").symlink_to(outside_pkg)
        self._write(co, "src/app.ts", "export const x = 1;\n")
        self.assertEqual(plan_check.suggest_targeted_verify(["src/app.ts"], co), [])

        # Unsafe xcodeproj directory name with shell metacharacter must be ignored.
        co_bad_xc = self._new_checkout("bad-xcode")
        (co_bad_xc / "Bad;Proj.xcodeproj").mkdir()
        self._write(co_bad_xc, "App/Main.swift", "let x = 1\n")
        self.assertEqual(plan_check.suggest_targeted_verify(["App/Main.swift"], co_bad_xc), [])

        # Leading-dash test filenames must not be interpolated as CLI flags.
        co_dash = self._new_checkout("dash-targets")
        self._write(co_dash, "pytest.ini", "[pytest]\n")
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/-k.py", "tests/test_ok.py"], co_dash),
            ["python3 -m pytest tests/test_ok.py"],
        )
        self._write(
            co_dash,
            "package.json",
            json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2.0.0"}}),
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["src/-evil.test.ts", "../escape.test.ts"], co_dash),
            ["npm test"],
        )

    def test_emit_task_specs_auto_verify_multistack(self) -> None:
        co = self._new_checkout("emit-pytest")
        self._write(co, "pytest.ini", "[pytest]\n")
        self._write(co, "app/mod.py", "V = 1\n")
        self._write(co, "tests/test_mod.py", "import app.mod\n")

        plan_doc = {
            "tasks": [
                {
                    "id": "t-pytest",
                    "title": "Update app mod",
                    "task_prompt": "Update app/mod.py cleanly.",
                    "allowed_files": ["app/mod.py"],
                    "risk": "small",
                    "depends_on": [],
                }
            ]
        }
        out_dir = self.root / "out-pytest"
        emitted = plan_check.emit_task_specs(plan_doc, out_dir, auto_verify=True, checkout=co)
        spec = json.loads(emitted[0].read_text(encoding="utf-8"))
        self.assertEqual(spec["verify"], ["python3 -m pytest tests/test_mod.py"])

        # Swift checkout via auto_verify (mock shutil.which for portable Linux CI).
        co_swift = self._new_checkout("emit-swift")
        self._write(
            co_swift,
            "Package.swift",
            "// swift-tools-version: 5.9\nlet p = Package(targets: [.testTarget(name: \"KitTests\")])\n",
        )
        self._write(co_swift, "Sources/Kit/Engine.swift", "struct Engine {}\n")
        self._write(co_swift, "Tests/KitTests/EngineTests.swift", "import XCTest\nfinal class EngineTests: XCTestCase {}\n")
        swift_plan = {
            "tasks": [
                {
                    "id": "t-swift",
                    "title": "Update Swift engine",
                    "task_prompt": "Update Engine.swift cleanly.",
                    "allowed_files": ["Sources/Kit/Engine.swift"],
                    "verify": "auto",
                    "risk": "small",
                    "depends_on": [],
                }
            ]
        }
        with mock.patch("shutil.which", return_value="/usr/bin/swift"):
            emitted_swift = plan_check.emit_task_specs(swift_plan, self.root / "out-swift", checkout=co_swift)
        swift_spec = json.loads(emitted_swift[0].read_text(encoding="utf-8"))
        self.assertEqual(swift_spec["verify"], ["swift test --filter EngineTests"])


class CheckVerifyCommandsMultiStackTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-c8c-gate-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.env = _git_env(str(self.root))

    def _make_git_repo(self, name: str, files: dict[str, str]) -> tuple[Path, str]:
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], env=self.env, check=True, capture_output=True, text=True)
        for rel, content in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], env=self.env, check=True, capture_output=True, text=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "fixture"],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        )
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return repo, sha

    def _check(self, commands: list[str], repo: Path | None, sha: str | None, **kwargs):
        pinned = (self.root / "accept-policy.json", "0" * 64, commands)
        result = plan_check.check_verify_commands(
            pinned,
            "git",
            str(repo) if repo is not None else None,
            sha,
            self.env,
            **kwargs,
        )
        self.assertIs(result, pinned)

    def _assert_refused(self, commands: list[str], repo: Path | None, sha: str | None, position: int = 1, **kwargs) -> None:
        with self.assertRaises(ValueError) as ctx:
            self._check(commands, repo, sha, **kwargs)
        self.assertEqual(getattr(ctx.exception, "code", None), plan_check.VERIFY_MISSING_PYTHONPATH_SRC)
        self.assertIn(f"position {position}", str(ctx.exception))

    def test_accepts_non_src_python_node_and_swift_commands(self) -> None:
        flat_py, flat_sha = self._make_git_repo(
            "flat-py",
            {"app.py": "X = 1\n", "tests/test_app.py": "import app\n"},
        )
        self._check(
            [
                "pytest tests/test_app.py",
                "python3 -m pytest tests/test_app.py",
                "python3 -B -m unittest tests.test_app",
            ],
            flat_py,
            flat_sha,
        )

        # Node repo WITH a src/ directory (holding TypeScript, not Python).
        node_repo, node_sha = self._make_git_repo(
            "node-with-src",
            {
                "package.json": json.dumps({"name": "web", "scripts": {"test": "vitest run"}}),
                "src/index.ts": "export const value = 1;\n",
                "src/index.test.ts": "export {};\n",
            },
        )
        self._check(
            [
                "npm test",
                "npx vitest run",
                "npx vitest run src/index.test.ts",
                "pnpm test",
                "yarn test",
                "pytest scripts/test_smoke.py",
            ],
            node_repo,
            node_sha,
        )

        # Swift repo.
        swift_repo, swift_sha = self._make_git_repo(
            "swift-pkg",
            {
                "Package.swift": "// swift-tools-version: 5.9\n",
                "Sources/App/Main.swift": "struct Main {}\n",
                "Tests/AppTests/MainTests.swift": "final class MainTests {}\n",
            },
        )
        self._check(
            [
                "swift test",
                "swift test --filter MainTests",
                "xcodebuild test -project SampleApp.xcodeproj -scheme SampleApp",
            ],
            swift_repo,
            swift_sha,
        )

    def test_enforces_pythonpath_src_on_python_src_repo_including_bare_pytest(self) -> None:
        py_src, py_sha = self._make_git_repo(
            "py-src",
            {"src/pkg/__init__.py": "", "tests/test_pkg.py": "import pkg\n"},
        )
        for cmd in (
            "python3 -B -m unittest tests.test_pkg",
            "python3 -m pytest tests/test_pkg.py",
            "pytest tests/test_pkg.py",
            "/usr/bin/pytest -q",
        ):
            with self.subTest(cmd=cmd):
                self._assert_refused([cmd], py_src, py_sha)

        self._check(
            [
                "PYTHONPATH=src pytest tests/test_pkg.py",
                "PYTHONPATH=src python3 -m pytest tests/test_pkg.py",
                "PYTHONPATH=src python3 -B -m unittest tests.test_pkg",
                "npm test",
                "swift test",
            ],
            py_src,
            py_sha,
        )

    def test_respects_pyproject_and_pytest_ini_pythonpath_src(self) -> None:
        repo_toml, sha_toml = self._make_git_repo(
            "py-src-pyproject-pp",
            {
                "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
                "src/pkg/__init__.py": "",
                "tests/test_pkg.py": "import pkg\n",
            },
        )
        self._check(["pytest tests/test_pkg.py", "python3 -m pytest -q"], repo_toml, sha_toml)
        # unittest does not read pyproject.toml pythonpath, so it still requires PYTHONPATH=src.
        self._assert_refused(["python3 -B -m unittest tests.test_pkg"], repo_toml, sha_toml)

        repo_ini, sha_ini = self._make_git_repo(
            "py-src-ini-pp",
            {
                "pytest.ini": "[pytest]\npythonpath = . src\n",
                "src/pkg/__init__.py": "",
            },
        )
        self._check(["pytest tests/test_pkg.py", "python3 -m pytest"], repo_ini, sha_ini)

    def test_honors_pytest_config_precedence_before_exempting_pythonpath(self) -> None:
        # pytest.ini with empty [pytest] overrides pyproject.toml's pythonpath = ["src"].
        repo_masked, sha_masked = self._make_git_repo(
            "py-src-ini-masks-pyproject",
            {
                "pytest.ini": "[pytest]\n",
                "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
                "src/pkg/__init__.py": "",
                "tests/test_pkg.py": "import pkg\n",
            },
        )
        self._assert_refused(["pytest tests/test_pkg.py"], repo_masked, sha_masked)
        self._assert_refused(["python3 -m pytest tests/test_pkg.py"], repo_masked, sha_masked)
        self._check(["PYTHONPATH=src pytest tests/test_pkg.py"], repo_masked, sha_masked)
        self._check(["PYTHONPATH=src python3 -m pytest tests/test_pkg.py"], repo_masked, sha_masked)

        # pyproject.toml with [tool.pytest.ini_options] (no pythonpath) overrides tox.ini [pytest].
        repo_toml_masks_tox, sha_toml_masks_tox = self._make_git_repo(
            "py-src-toml-masks-tox",
            {
                "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-q"\n',
                "tox.ini": "[pytest]\npythonpath = src\n",
                "src/pkg/__init__.py": "",
            },
        )
        self._assert_refused(["pytest -q"], repo_toml_masks_tox, sha_toml_masks_tox)

        # pyproject.toml without [tool.pytest.ini_options] falls through to tox.ini [pytest].
        repo_fallthrough_tox, sha_fallthrough_tox = self._make_git_repo(
            "py-src-fallthrough-tox",
            {
                "pyproject.toml": '[project]\nname = "demo"\n',
                "tox.ini": "[pytest]\npythonpath = src\n",
                "src/pkg/__init__.py": "",
            },
        )
        self._check(["pytest -q"], repo_fallthrough_tox, sha_fallthrough_tox)

        # tox.ini with [pytest] (no pythonpath) overrides setup.cfg [tool:pytest].
        repo_tox_masks_cfg, sha_tox_masks_cfg = self._make_git_repo(
            "py-src-tox-masks-setupcfg",
            {
                "tox.ini": "[pytest]\naddopts = -q\n",
                "setup.cfg": "[tool:pytest]\npythonpath = src\n",
                "src/pkg/__init__.py": "",
            },
        )
        self._assert_refused(["pytest -q"], repo_tox_masks_cfg, sha_tox_masks_cfg)

        # tox.ini without [pytest] falls through to setup.cfg [tool:pytest].
        repo_fallthrough_cfg, sha_fallthrough_cfg = self._make_git_repo(
            "py-src-fallthrough-setupcfg",
            {
                "tox.ini": "[tox]\nenvlist = py311\n",
                "setup.cfg": "[tool:pytest]\npythonpath = src\n",
                "src/pkg/__init__.py": "",
            },
        )
        self._check(["pytest -q"], repo_fallthrough_cfg, sha_fallthrough_cfg)

    def test_pytest_command_config_overrides_accounted_per_candidate(self) -> None:
        repo, sha = self._make_git_repo(
            "py-src-pytest-overrides",
            {
                "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
                "alternate.ini": "[pytest]\naddopts = -q\n",
                "with_pp.ini": "[pytest]\npythonpath = src\n",
                "sub/with_pp.ini": "[pytest]\npythonpath = src\n",
                "src/pkg/__init__.py": "",
                "tests/test_example.py": "import pkg\n",
            },
        )

        # Plain pytest command still uses root pyproject.toml pythonpath = ["src"].
        self._check(["python3 -m pytest tests/test_example.py"], repo, sha)
        self._check(["pytest -o addopts=-q tests/test_example.py"], repo, sha)
        self._check(['python3 -m pytest -k "test_c or test_o" tests/test_example.py'], repo, sha)

        # Explicit -c/--config-file and -o/--override-ini removing src must be refused.
        for cmd in (
            "python3 -m pytest -c alternate.ini tests/test_example.py",
            "python3 -m pytest -calternate.ini tests/test_example.py",
            "python3 -m pytest -qc alternate.ini tests/test_example.py",
            "python3 -m pytest --config-file=alternate.ini tests/test_example.py",
            "python3 -m pytest --config-file alternate.ini tests/test_example.py",
            "python3 -m pytest -c missing.ini tests/test_example.py",
            "python3 -m pytest -c ../outside.ini tests/test_example.py",
            "python3 -m pytest -c /etc/pytest.ini tests/test_example.py",
            "python3 -m pytest -c sub/with_pp.ini tests/test_example.py",
            "python3 -m pytest -o pythonpath= tests/test_example.py",
            "python3 -m pytest -opythonpath= tests/test_example.py",
            "python3 -m pytest -qo pythonpath= tests/test_example.py",
            "python3 -m pytest --override-ini=pythonpath=other tests/test_example.py",
            "python3 -m pytest --override-ini pythonpath=other tests/test_example.py",
            "python3 -m pytest -o PYTHONPATH= tests/test_example.py",
            "python3 -m pytest -o pythonpath=src -o pythonpath=other tests/test_example.py",
            "python3 -m pytest --rootdir=tests tests/test_example.py",
            "python3 -m pytest -c",
            "python3 -m pytest -o",
        ):
            with self.subTest(refused=cmd):
                self._assert_refused([cmd], repo, sha)

        # Per-candidate evaluation flags the offending position in a multi-command list.
        self._assert_refused(
            [
                "python3 -m pytest tests/test_example.py",
                "python3 -m pytest -c alternate.ini tests/test_example.py",
            ],
            repo,
            sha,
            position=2,
        )

        # Explicit config with pythonpath=src, restoring -o pythonpath=src, or PYTHONPATH=src are accepted.
        self._check(
            [
                "python3 -m pytest -c with_pp.ini tests/test_example.py",
                "python3 -m pytest -c alternate.ini -o pythonpath=src tests/test_example.py",
                "python3 -m pytest -o pythonpath=other -o pythonpath=src tests/test_example.py",
                "PYTHONPATH=src python3 -m pytest -c alternate.ini tests/test_example.py",
                "PYTHONPATH=src python3 -m pytest -o pythonpath= tests/test_example.py",
            ],
            repo,
            sha,
        )

        # Without root pythonpath, -o pythonpath=src overrides config, while trailing chained tokens cannot spoof it.
        repo_no_pp, sha_no_pp = self._make_git_repo(
            "py-src-no-root-pp",
            {
                "pytest.ini": "[pytest]\naddopts = -q\n",
                "src/pkg/__init__.py": "",
                "tests/test_example.py": "import pkg\n",
            },
        )
        self._check(["python3 -m pytest -o pythonpath=src tests/test_example.py"], repo_no_pp, sha_no_pp)
        self._assert_refused(["python3 -m pytest -o pythonpath=other tests/test_example.py"], repo_no_pp, sha_no_pp)
        self._assert_refused(
            ["python3 -m pytest tests/test_example.py && echo -o pythonpath=src"],
            repo_no_pp,
            sha_no_pp,
        )

    def test_nested_pytest_config_supersedes_root_pythonpath_for_targeted_paths(self) -> None:
        # Root pytest.ini sets pythonpath = src, but tests/pytest.ini omits pythonpath.
        repo_nested, sha_nested = self._make_git_repo(
            "py-src-nested-pytest-ini",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "tests/pytest.ini": "[pytest]\naddopts = -q\n",
                "src/mylib/__init__.py": "",
                "src/mylib/core.py": "VALUE = 1\n",
                "tests/test_core.py": "import mylib.core\n",
                "tests/unit/test_sub.py": "import mylib.core\n",
                "other/test_other.py": "import mylib.core\n",
            },
        )
        for cmd in (
            "python3 -m pytest tests/test_core.py",
            "pytest tests/test_core.py",
            "python3 -m pytest -q tests/test_core.py",
            "python3 -m pytest --maxfail 1 tests/test_core.py",
            "python3 -m pytest tests/test_core.py::test_ok",
            "python3 -m pytest tests",
            "python3 -m pytest tests/",
            "python3 -m pytest tests/unit/test_sub.py",
            "python3 -m pytest -- tests/test_core.py",
        ):
            with self.subTest(refused=cmd):
                self._assert_refused([cmd], repo_nested, sha_nested)

        # Prefixing PYTHONPATH=src, running bare pytest at repo root, or spanning directories
        # whose common ancestor is repo root selects root pytest.ini (pythonpath = src) and is accepted.
        self._check(
            [
                "PYTHONPATH=src python3 -m pytest tests/test_core.py",
                "PYTHONPATH=src pytest tests/test_core.py",
                "python3 -m pytest",
                "pytest -q",
                "python3 -m pytest other/test_other.py",
                "python3 -m pytest tests/test_core.py other/test_other.py",
            ],
            repo_nested,
            sha_nested,
        )

        # Case 3: Root pytest.ini has pythonpath = src AND tests/pytest.ini has pythonpath = src ->
        # nested supersedes root and resolves src to tests/src != src, so targeted commands MUST be refused.
        repo_nested_pp, sha_nested_pp = self._make_git_repo(
            "py-src-nested-pytest-ini-pp",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "tests/pytest.ini": "[pytest]\npythonpath = src\n",
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._assert_refused(["python3 -m pytest tests/test_core.py"], repo_nested_pp, sha_nested_pp)
        self._assert_refused(["pytest tests/test_core.py"], repo_nested_pp, sha_nested_pp)
        self._check(
            [
                "PYTHONPATH=src python3 -m pytest tests/test_core.py",
                "PYTHONPATH=src pytest tests/test_core.py",
                "python3 -m pytest",
            ],
            repo_nested_pp,
            sha_nested_pp,
        )

        # Case 1: Repo with src/mylib, NO root pytest config, and tests/pytest.ini with pythonpath = src ->
        # pytest resolves src to tests/src != src, so bare pytest commands MUST be refused.
        repo_no_root_nested_src, sha_no_root_nested_src = self._make_git_repo(
            "py-src-no-root-nested-src",
            {
                "tests/pytest.ini": "[pytest]\npythonpath = src\n",
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._assert_refused(["python3 -m pytest tests/test_core.py"], repo_no_root_nested_src, sha_no_root_nested_src)
        self._assert_refused(["pytest tests/test_core.py"], repo_no_root_nested_src, sha_no_root_nested_src)
        self._check(
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
            repo_no_root_nested_src,
            sha_no_root_nested_src,
        )

        # Case 2: Repo with src/mylib, NO root pytest config, and tests/pytest.ini with pythonpath = ../src ->
        # resolves to repo-root src, so targeted commands under tests/ may omit PYTHONPATH=src.
        repo_no_root_nested_rel, sha_no_root_nested_rel = self._make_git_repo(
            "py-src-no-root-nested-rel",
            {
                "tests/pytest.ini": "[pytest]\npythonpath = ../src\n",
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._check(
            ["python3 -m pytest tests/test_core.py", "pytest tests/test_core.py"],
            repo_no_root_nested_rel,
            sha_no_root_nested_rel,
        )
        self._assert_refused(["python3 -m pytest"], repo_no_root_nested_rel, sha_no_root_nested_rel)

        # Relative ../src in tests/pytest.ini with root pytest.ini also resolves to repo-root src.
        repo_nested_rel, sha_nested_rel = self._make_git_repo(
            "py-src-nested-pytest-ini-rel",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "tests/pytest.ini": "[pytest]\npythonpath = ../src\n",
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._check(["python3 -m pytest tests/test_core.py"], repo_nested_rel, sha_nested_rel)

        # Deeply nested tests/unit/pytest.ini requires ../../src (not ../src) to resolve to repo-root src.
        repo_deep_nested, sha_deep_nested = self._make_git_repo(
            "py-src-deep-nested-pytest-ini",
            {
                "tests/unit/pytest.ini": "[pytest]\npythonpath = ../src\n",
                "tests/integration/pytest.ini": "[pytest]\npythonpath = ../../src\n",
                "src/mylib/__init__.py": "",
                "tests/unit/test_u.py": "import mylib\n",
                "tests/integration/test_i.py": "import mylib\n",
            },
        )
        self._assert_refused(["python3 -m pytest tests/unit/test_u.py"], repo_deep_nested, sha_deep_nested)
        self._check(["python3 -m pytest tests/integration/test_i.py"], repo_deep_nested, sha_deep_nested)

        # Same repo when tests/pytest.ini does NOT exist -> omitting PYTHONPATH=src is allowed.
        repo_root_only, sha_root_only = self._make_git_repo(
            "py-src-root-only-pytest-ini",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._check(["python3 -m pytest tests/test_core.py", "pytest tests/test_core.py"], repo_root_only, sha_root_only)

        # Nested pyproject.toml without [tool.pytest.ini_options] falls through to root pytest.ini.
        repo_nested_pyproject_pass, sha_nested_pyproject_pass = self._make_git_repo(
            "py-src-nested-pyproject-pass",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "tests/pyproject.toml": '[project]\nname = "nested"\n',
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._check(["python3 -m pytest tests/test_core.py"], repo_nested_pyproject_pass, sha_nested_pyproject_pass)

        # Nested pyproject.toml WITH [tool.pytest.ini_options] lacking pythonpath or using un-relativized ["src"] supersedes root pytest.ini.
        repo_nested_pyproject_block, sha_nested_pyproject_block = self._make_git_repo(
            "py-src-nested-pyproject-block",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "tests/pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-q"\n',
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._assert_refused(["python3 -m pytest tests/test_core.py"], repo_nested_pyproject_block, sha_nested_pyproject_block)

        repo_nested_pyproject_src, sha_nested_pyproject_src = self._make_git_repo(
            "py-src-nested-pyproject-src",
            {
                "tests/pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._assert_refused(["python3 -m pytest tests/test_core.py"], repo_nested_pyproject_src, sha_nested_pyproject_src)

        repo_nested_pyproject_rel, sha_nested_pyproject_rel = self._make_git_repo(
            "py-src-nested-pyproject-rel",
            {
                "tests/pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["../src"]\n',
                "src/mylib/__init__.py": "",
                "tests/test_core.py": "import mylib\n",
            },
        )
        self._check(["python3 -m pytest tests/test_core.py"], repo_nested_pyproject_rel, sha_nested_pyproject_rel)

    def test_spanning_targets_resolve_single_common_ancestor_pytest_config(self) -> None:
        # Root pytest.ini sets pythonpath = src, while tests/pytest.ini is empty.
        repo, sha = self._make_git_repo(
            "py-src-spanning-empty-nested-ini",
            {
                "pytest.ini": "[pytest]\npythonpath = src\n",
                "tests/pytest.ini": "",
                "src/mylib/__init__.py": "",
                "src/mylib/core.py": "VALUE = 1\n",
                "tests/test_core.py": "import mylib.core\n",
                "other/test_other.py": "import mylib.core\n",
            },
        )

        # Spanning targets have common ancestor at repo root -> effective config is root pytest.ini.
        # Both check_verify_commands and the checkout-based resolver accept omitting PYTHONPATH=src.
        self._check(
            [
                "python3 -m pytest tests/test_core.py other/test_other.py",
                "pytest tests/test_core.py other/test_other.py",
            ],
            repo,
            sha,
        )
        self.assertTrue(
            plan_check._checkout_pytest_has_pythonpath_for_targets(
                repo, ["tests/test_core.py", "other/test_other.py"], "src"
            )
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py", "other/test_other.py"], repo),
            ["python3 -m pytest other/test_other.py tests/test_core.py"],
        )

        # Single target tests/test_core.py has common ancestor tests/ -> effective config is empty
        # tests/pytest.ini, so PYTHONPATH=src is still required by both resolvers.
        self._assert_refused(["python3 -m pytest tests/test_core.py"], repo, sha)
        self._check(["PYTHONPATH=src python3 -m pytest tests/test_core.py"], repo, sha)
        self.assertFalse(
            plan_check._checkout_pytest_has_pythonpath_for_targets(repo, ["tests/test_core.py"], "src")
        )
        self.assertEqual(
            plan_check.suggest_targeted_verify(["tests/test_core.py"], repo),
            ["PYTHONPATH=src python3 -m pytest tests/test_core.py"],
        )

        # Spanning targets sharing a nested common ancestor (tests/) use tests/pytest.ini (pythonpath = ../src)
        # and do not re-check empty tests/unit/pytest.ini, whereas targeting tests/unit/test_u.py alone does.
        nested_repo, nested_sha = self._make_git_repo(
            "py-src-spanning-shared-nested-ancestor",
            {
                "tests/pytest.ini": "[pytest]\npythonpath = ../src\n",
                "tests/unit/pytest.ini": "",
                "src/mylib/__init__.py": "",
                "tests/unit/test_u.py": "import mylib\n",
                "tests/integration/test_i.py": "import mylib\n",
            },
        )
        self._check(
            ["python3 -m pytest tests/unit/test_u.py tests/integration/test_i.py"],
            nested_repo,
            nested_sha,
        )
        self.assertTrue(
            plan_check._checkout_pytest_has_pythonpath_for_targets(
                nested_repo, ["tests/unit/test_u.py", "tests/integration/test_i.py"], "src"
            )
        )
        self._assert_refused(["python3 -m pytest tests/unit/test_u.py"], nested_repo, nested_sha)
        self.assertFalse(
            plan_check._checkout_pytest_has_pythonpath_for_targets(
                nested_repo, ["tests/unit/test_u.py"], "src"
            )
        )

    def test_parameterization_and_checkoutless_fallback(self) -> None:
        py_src, py_sha = self._make_git_repo("py-param", {"src/pkg/__init__.py": ""})
        self._check(["python3 -B -m unittest tests.test_pkg"], py_src, py_sha, require_pythonpath_src=False)

        flat_py, flat_sha = self._make_git_repo("flat-param", {"app.py": "X = 1\n"})
        self._assert_refused(["pytest tests/test_app.py"], flat_py, flat_sha, require_pythonpath_src=True)

        lib_repo, lib_sha = self._make_git_repo("lib-param", {"lib/pkg/__init__.py": ""})
        self._assert_refused(["python3 -m pytest"], lib_repo, lib_sha, pythonpath_dir="lib")
        self._check(["PYTHONPATH=lib python3 -m pytest"], lib_repo, lib_sha, pythonpath_dir="lib")

        # Without checkout/base, only explicit Workro tests.test_* unittest commands require PYTHONPATH=src.
        self._assert_refused(["python3 -B -m unittest tests.test_alpha"], None, None)
        self._check(["pytest tests/test_app.py", "npm test", "npx vitest run", "swift test"], None, None)

        # Invalid parameterization fails closed.
        for bad_dir in ("", "../src", "/src", "src\\pkg"):
            with self.subTest(bad_dir=bad_dir):
                with self.assertRaises(ValueError):
                    self._check(["python3 -m pytest"], flat_py, flat_sha, pythonpath_dir=bad_dir)
        with self.assertRaises(ValueError):
            self._check(["python3 -m pytest"], flat_py, flat_sha, require_pythonpath_src="yes")  # type: ignore[arg-type]

    def test_shell_injection_checks_remain_fail_closed_for_multistack_commands(self) -> None:
        bad_commands = (
            "npm test && echo injected",
            "npx vitest run; id",
            "pytest tests/test_app.py | cat",
            "swift test $(whoami)",
            "swift test > /tmp/out",
        )
        for cmd in bad_commands:
            with self.subTest(cmd=cmd):
                plan_doc = {
                    "tasks": [
                        {
                            "id": "t-unsafe",
                            "title": "Unsafe verify test",
                            "task_prompt": "Test fail-closed parser.",
                            "allowed_files": ["app.py"],
                            "verify": [cmd],
                            "risk": "small",
                            "depends_on": [],
                        }
                    ]
                }
                out_dir = self.root / f"unsafe-{abs(hash(cmd))}"
                with self.assertRaises(ValueError) as ctx:
                    plan_check.emit_task_specs(plan_doc, out_dir)
                self.assertIn("plain command", str(ctx.exception))
                self.assertFalse(out_dir.exists())


if __name__ == "__main__":
    unittest.main()
