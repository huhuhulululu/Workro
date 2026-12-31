"""W12-3: v1.0.0 launch honesty — changelog, README quickstart, reconcile stub labeling."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(os.path.realpath(__file__)).parent.parent
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
README_PATH = REPO_ROOT / "README.md"

_PROBE_ISOLATED_LANES = json.dumps(
    {
        "stages": [{"name": "build", "placement_constraint": "any"}],
        "lanes": [
            {
                "id": "smoke-forbidden",
                "agent": "grok",
                "placement": "local",
                "status": "forbidden",
                "entry": None,
                "submit_point": None,
                "reject_codes": None,
                "key": "direct",
            }
        ],
    },
    indent=2,
)


def _v1_0_0_section(changelog_text: str) -> str:
    marker = "## [1.0.0]"
    start = changelog_text.index(marker)
    rest = changelog_text[start + len(marker) :]
    next_heading = rest.find("\n## ")
    body = rest[:next_heading] if next_heading != -1 else rest
    return body


def _changelog_advertised_subcommands(section: str) -> set[str]:
    found: set[str] = set()
    for match in re.finditer(r"`workro ([a-z][-a-z0-9]*)", section):
        found.add(match.group(1))
    return found


def _run_workro(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = {
        k: v
        for k, v in os.environ.items()
        if k not in ("WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")
    }
    merged.update(env or {})
    if config_dir is not None:
        merged["WORKRO_CONFIG_DIR"] = str(config_dir)
    if state_dir is not None:
        merged["WORKRO_STATE_DIR"] = str(state_dir)
    merged.setdefault("PYTHONPATH", str(REPO_ROOT / "src"))
    return subprocess.run(
        [sys.executable, "-m", "workro", *argv],
        cwd=str(REPO_ROOT),
        env=merged,
        capture_output=True,
        text=True,
        timeout=120,
    )


class LaunchDocsChangelogTests(unittest.TestCase):
    def test_v1_0_0_changelog_does_not_advertise_reconcile(self) -> None:
        text = CHANGELOG_PATH.read_text(encoding="utf-8")
        section = _v1_0_0_section(text)
        self.assertNotIn("`workro reconcile`", section)
        self.assertNotIn("workro reconcile", section.lower().replace("`", ""))


class ReadmeEnglishQuickstartTests(unittest.TestCase):
    def test_readme_contains_three_minute_english_quickstart(self) -> None:
        text = README_PATH.read_text(encoding="utf-8")
        self.assertIn("English Quickstart (3-minute local smoke)", text)
        self.assertNotIn("/tmp/aro-cfg", text)
        for needle in (
            "aro --version",
            "aro init",
            "aro doctor",
            "local-exec.json",
            "accept-policy.json",
            "create",
            "symlink",
            "setuptools>=61",
            "workro 1.0.0",
            "$HOME/.config/aro-smoke",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)


class ReconcileHonestyAndChangelogCliTests(unittest.TestCase):
    def test_workro_help_marks_reconcile_not_implemented(self) -> None:
        proc = _run_workro(["--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = proc.stdout + proc.stderr
        self.assertIn("reconcile", combined)
        self.assertTrue(
            re.search(
                r"reconcile[\s\S]{0,120}(not yet implemented|not implemented|reserved)",
                combined,
                re.IGNORECASE,
            ),
            combined,
        )

    def test_reconcile_help_marks_reserved_not_yet_implemented(self) -> None:
        proc = _run_workro(["reconcile", "--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        combined = (proc.stdout + proc.stderr).lower()
        self.assertIn("reserved", combined)
        self.assertIn("not yet implemented", combined)

    def test_reconcile_stub_exits_one_with_not_implemented(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-w12-3-reconcile-") as tmp:
            base = Path(os.path.realpath(tmp))
            cfg = base / "cfg"
            state = base / "state"
            state.mkdir()
            proc = _run_workro(["reconcile"], config_dir=cfg, state_dir=state)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not implemented", proc.stderr.lower())

    def test_other_changelog_v1_commands_are_not_stubs(self) -> None:
        changelog = CHANGELOG_PATH.read_text(encoding="utf-8")
        advertised = _changelog_advertised_subcommands(_v1_0_0_section(changelog))
        self.assertGreater(len(advertised), 0)
        self.assertNotIn("reconcile", advertised)

        with tempfile.TemporaryDirectory(prefix="workro-w12-3-") as tmp:
            base = Path(os.path.realpath(tmp))
            cfg = base / "cfg"
            state = base / "state"
            init_cfg = base / "init-cfg"
            state.mkdir()

            boot = _run_workro(
                ["init", "--config-dir", str(cfg)],
                config_dir=cfg,
                state_dir=state,
            )
            self.assertEqual(boot.returncode, 0, boot.stdout + boot.stderr)
            (cfg / "lanes.json").write_text(_PROBE_ISOLATED_LANES, encoding="utf-8")

            sample_argv: dict[str, list[str]] = {
                "init": ["init", "--config-dir", str(init_cfg)],
                "doctor": ["doctor", "--config-dir", str(cfg), "--no-gateway-exec"],
                "probe": ["probe", "--config-dir", str(cfg), "--json"],
                "occupancy": ["occupancy", "show", "--config-dir", str(cfg)],
                "stop": [
                    "stop",
                    "node-1",
                    "--reason",
                    "smoke",
                    "--config-dir",
                    str(cfg),
                    "--state-dir",
                    str(state),
                ],
                "release": ["--state-dir", str(state), "release", "node-1", "--reason", "smoke"],
                "go": ["go", "--sweep", "--check"],
            }

            for cmd in sorted(advertised):
                with self.subTest(command=cmd):
                    argv = sample_argv.get(cmd, [cmd, "--help"])
                    proc = _run_workro(
                        argv,
                        config_dir=cfg,
                        state_dir=state,
                    )
                    combined = (proc.stdout + proc.stderr).lower()
                    self.assertNotIn(
                        "invalid_arguments",
                        combined,
                        f"changelog-advertised workro {cmd} must parse (argv={argv!r})",
                    )
                    self.assertNotIn(
                        "not implemented",
                        combined,
                        f"changelog-advertised workro {cmd} must not be a stub (argv={argv!r})",
                    )


if __name__ == "__main__":
    unittest.main()