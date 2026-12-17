"""Sprint-9 tests for the codex magpie gateway config check in `workro.lane_probe`."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
from typing import Tuple
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import cli, lane_probe

FIXED_NOW = datetime(2026, 12, 16, 8, 30, 0, tzinfo=timezone.utc)
SENTINEL = "synthetic-sentinel-value-do-not-print"

CONNECTED_TOML = (
    "# synthetic codex config\n"
    "\n"
    f'model = "{SENTINEL}"\n'
    'model_provider = "magpie"  # gateway\n'
    "\n"
    "[model_providers.magpie]\n"
    'name = "magpie"\n'
)


def _codex_lane(lane_id: str = "codex-remote", *, key: str = "gateway") -> dict:
    return {
        "id": lane_id,
        "agent": "codex",
        "account_lane": "codex",
        "placement": "remote-a",
        "priority": 2,
        "key": key,
        "status": "entry_present_unprobed",
        "entry": "/opt/fake/codex",
        "submit_point": "dispatch accepted",
        "reject_codes": [17, "REJECTED_PREFLIGHT"],
        "probe": "entry connectivity and identity",
    }


def _lanes_doc(lanes: list) -> dict:
    return {
        "stages": [
            {"name": "build", "placement_constraint": "any"},
            {"name": "review", "placement_constraint": "any"},
        ],
        "lanes": lanes,
    }


class CheckCodexGatewayConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_path = self.root / "config.toml"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, text: str) -> Path:
        self.cfg_path.write_text(text, encoding="utf-8")
        return self.cfg_path

    def _check_quietly(self, path) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = lane_probe.check_codex_gateway_config(path)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(SENTINEL, json.dumps(result))
        return result

    def _assert_hint(self, result: dict) -> None:
        hint = result["remediation"]
        self.assertTrue(hint.startswith("magpie codex "), hint)
        self.assertGreater(len(hint.split()), 2)
        self.assertNotIn("login", hint.lower())

    def _assert_unrecognized(self, result: dict) -> None:
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_config_unrecognized")
        self._assert_hint(result)

    def test_connected(self) -> None:
        result = self._check_quietly(self._write(CONNECTED_TOML))
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")

    def test_connected_accepts_str_and_single_quotes(self) -> None:
        result = self._check_quietly(str(self._write("model_provider = 'magpie'\n")))
        self.assertTrue(result["ok"])

    def test_disconnected_other_provider(self) -> None:
        result = self._check_quietly(self._write(
            f'model = "{SENTINEL}"\nmodel_provider = "models"\n[model_providers.magpie]\nname = "magpie"\n'
        ))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_magpie_disconnected")
        self._assert_hint(result)

    def test_missing_file(self) -> None:
        result = self._check_quietly(self.root / "absent" / "config.toml")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_config_missing")
        self.assertNotIn("login", result["remediation"].lower())

    def test_symlink_refused(self) -> None:
        real = self.root / "real.toml"
        real.write_text(CONNECTED_TOML, encoding="utf-8")
        link = self.root / "link.toml"
        os.symlink(str(real), str(link))
        opened = []
        real_open = os.open

        def spy_open(path, *args, **kwargs):
            opened.append(os.fspath(path))
            return real_open(path, *args, **kwargs)

        with patch.object(lane_probe.os, "open", spy_open):
            result = self._check_quietly(link)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_config_symlink_refused")
        self.assertEqual(opened, [])

    def test_non_regular_file_refused(self) -> None:
        directory = self.root / "dir.toml"
        directory.mkdir()
        result = self._check_quietly(directory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_config_refused")

    def test_commented_out_model_provider_counts_as_missing(self) -> None:
        result = self._check_quietly(self._write('# model_provider = "magpie"\nmodel = "x"\n'))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_magpie_disconnected")
        self._assert_hint(result)

    def test_model_provider_only_inside_section_counts_as_missing(self) -> None:
        result = self._check_quietly(self._write(
            'model = "x"\n\n[profiles.review]\nmodel_provider = "magpie"\n'
        ))
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "codex_magpie_disconnected")

    def test_unquoted_value_is_unrecognized(self) -> None:
        result = self._check_quietly(self._write("model_provider = magpie\n"))
        self._assert_unrecognized(result)

    def test_multiline_string_in_top_level_is_unrecognized(self) -> None:
        result = self._check_quietly(self._write(
            'developer_instructions = """\n'
            'model_provider = "magpie"\n'
            '"""\n'
            'model_provider = "models"\n'
        ))
        self._assert_unrecognized(result)

    def test_multiline_literal_string_and_array_contents_are_not_keys(self) -> None:
        result = self._check_quietly(self._write(
            "notes = \'\'\'\nmodel_provider = \"magpie\"\n\'\'\'\n"
            "extra = [\n  \"a\", # model_provider = \"magpie\"\n]\n"
            'model = "x"\n'
        ))
        self._assert_unrecognized(result)

    def test_provider_after_closed_multiline_string_is_unrecognized(self) -> None:
        result = self._check_quietly(self._write(
            'developer_instructions = """\nsay "hi" \\""" still inside\n"""\n'
            'model_provider = "magpie"\n'
        ))
        self._assert_unrecognized(result)

    def test_large_file_after_section_header_is_still_connected(self) -> None:
        body = "model_provider = 'magpie'\n[profiles.example]\n" + "# comment\n" * 105000
        result = self._check_quietly(self._write(body))
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")

    # --- Round 3 strict recognizer regressions -------------------------------

    def test_plain_double_quoted_with_trailing_comment_is_connected(self) -> None:
        result = self._check_quietly(self._write(
            f'model = "{SENTINEL}"\n  model_provider = "magpie"   # gateway "quoted" note\n'
        ))
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")

    def test_plain_single_quoted_with_trailing_comment_is_connected(self) -> None:
        result = self._check_quietly(self._write(
            "model_provider='magpie'#gateway\r\n[model_providers.magpie]\r\n"
        ))
        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")

    def test_quoted_key_multiline_case_is_unrecognized(self) -> None:
        # Round 2 review: a quoted key containing `=` hid the multiline opener,
        # so the string body was read as a top-level model_provider line.
        result = self._check_quietly(self._write(
            '"notes = x" = """\n'
            'model_provider = "magpie"\n'
            '"""\n'
        ))
        self._assert_unrecognized(result)

    def test_quoted_model_provider_key_is_unrecognized(self) -> None:
        for text in (
            '"model_provider" = "magpie"\n',
            "'model_provider' = 'magpie'\n",
            '"model\\u005fprovider" = "magpie"\n',
            'other = 1\n"x" = "y"\nmodel_provider = "magpie"\n',
        ):
            with self.subTest(text=text):
                self._assert_unrecognized(self._check_quietly(self._write(text)))

    def test_triple_quoted_magpie_is_unrecognized(self) -> None:
        for text in (
            'model_provider = """magpie"""\n',
            "model_provider = '''magpie'''\n",
            'model_provider = """\nmagpie"""\n',
        ):
            with self.subTest(text=text):
                self._assert_unrecognized(self._check_quietly(self._write(text)))

    def test_unicode_escape_magpie_is_unrecognized(self) -> None:
        for text in (
            'model_provider = "magp\\u0069e"\n',
            'model_provider = "magp\\U00000069e"\n',
            'model_provider = "magpie"\nmodel = "a\\tb"\n',
        ):
            with self.subTest(text=text):
                self._assert_unrecognized(self._check_quietly(self._write(text)))

    def test_other_value_forms_and_duplicates_are_unrecognized(self) -> None:
        for text in (
            "model_provider = 42\n",
            'model_provider = ["magpie"]\n',
            'model_provider = "magpie" "x"\n',
            'model_provider = "magpie"\nmodel_provider = "magpie"\n',
            'model_provider.name = "magpie"\n',
            'cfg = {\n  model_provider = "magpie"\n}\n',
            'list = [\n[1]]\nmodel_provider = "magpie"\n',
            'model_provider = "magpie"\ngarbage line\n',
        ):
            with self.subTest(text=text):
                self._assert_unrecognized(self._check_quietly(self._write(text)))

    def test_provider_after_single_line_strings_multiline_array_is_connected(self) -> None:
        result = self._check_quietly(self._write(
            'notify = [\n  "a # not a comment",\n  \'b]\',\n]\nmodel_provider = "magpie"\n'
        ))
        self.assertTrue(result["ok"])

    def test_recognized_other_value_is_disconnected(self) -> None:
        for text in ('model_provider = "models"\n', "model_provider = ''\n", 'x = 1\n'):
            with self.subTest(text=text):
                result = self._check_quietly(self._write(text))
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], "codex_magpie_disconnected")
                self._assert_hint(result)

    def test_symlinked_parent_directory_is_refused(self) -> None:
        real_dir = self.root / "real-codex"
        real_dir.mkdir()
        (real_dir / "config.toml").write_text(CONNECTED_TOML, encoding="utf-8")
        link_dir = self.root / "codex-link"
        os.symlink(str(real_dir), str(link_dir))
        opened = []
        real_open = os.open

        def spy_open(path, *args, **kwargs):
            opened.append(os.fspath(path))
            return real_open(path, *args, **kwargs)

        with patch.object(lane_probe.os, "open", spy_open):
            for candidate in (
                link_dir / "config.toml",
                Path(str(link_dir) + "/../real-codex/config.toml"),
            ):
                with self.subTest(candidate=str(candidate)):
                    result = self._check_quietly(candidate)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["reason"], "codex_config_symlink_refused")
        self.assertEqual(opened, [])

    def test_opens_only_the_named_file(self) -> None:
        path = self._write(CONNECTED_TOML)
        opened = []
        real_open = os.open

        def spy_open(p, *args, **kwargs):
            opened.append(os.fspath(p))
            return real_open(p, *args, **kwargs)

        with patch.object(lane_probe.os, "open", spy_open), \
                patch("builtins.open", side_effect=AssertionError("builtins.open used")):
            result = self._check_quietly(path)
        self.assertTrue(result["ok"])
        self.assertEqual(opened, [str(path)])


class CodexGatewayPreflightProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "config"
        self.cfg_dir.mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_toml = self.root / "codex" / "config.toml"
        self.codex_toml.parent.mkdir()
        self._env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
            "WORKRO_STATE_DIR": str(self.root / "state"),
            "TMPDIR": str(self.root),
        })
        self._env.start()
        os.environ.pop("CODEX_HOME", None)
        (self.cfg_dir / "lanes.json").write_text(
            json.dumps(_lanes_doc([_codex_lane()]), indent=2) + "\n", encoding="utf-8"
        )
        self.calls = []

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _runner(self, argv, timeout=None, env=None):
        self.calls.append(list(argv))
        return 0, "OK\n", ""

    def _probe(self, **kwargs) -> dict:
        return lane_probe.probe_lanes(
            config_dir=self.cfg_dir,
            runner=self._runner,
            timeout_s=5,
            now_fn=lambda: FIXED_NOW,
            **kwargs,
        )

    def test_preflight_surfaces_disconnected_reason(self) -> None:
        self.codex_toml.write_text('model_provider = "models"\n', encoding="utf-8")
        report = self._probe(codex_config_paths={"codex-remote": str(self.codex_toml)})
        row = report["results"][0]
        self.assertFalse(report["ok"])
        self.assertEqual(row["status"], "stopped")
        self.assertEqual(row["probe_reason"], "codex_magpie_disconnected")
        self.assertTrue(row["remediation"].startswith("magpie codex "))
        self.assertNotIn("login", row["remediation"])
        self.assertEqual(self.calls, [])
        text = lane_probe.format_probe_report(report)
        self.assertIn("reason=codex_magpie_disconnected", text)
        self.assertIn("remediation: magpie codex", text)

    def test_preflight_surfaces_missing_config(self) -> None:
        report = self._probe(codex_config_paths={"codex": str(self.codex_toml)})
        self.assertEqual(report["results"][0]["probe_reason"], "codex_config_missing")
        self.assertEqual(self.calls, [])

    def test_preflight_connected_runs_cli_probe(self) -> None:
        self.codex_toml.write_text(CONNECTED_TOML, encoding="utf-8")
        report = self._probe(codex_config_paths={"codex-remote": str(self.codex_toml)})
        row = report["results"][0]
        self.assertTrue(row["ok"])
        self.assertEqual(row["probe_reason"], "ok")
        self.assertNotIn("remediation", row)
        self.assertEqual(len(self.calls), 1)

    def test_non_gateway_codex_lane_is_not_gated(self) -> None:
        (self.cfg_dir / "lanes.json").write_text(
            json.dumps(_lanes_doc([_codex_lane(key="none")])) + "\n", encoding="utf-8"
        )
        report = self._probe(codex_config_paths={"codex-remote": str(self.codex_toml)})
        self.assertEqual(report["results"][0]["probe_reason"], "ok")

    def test_cli_probe_reads_codex_config_paths_from_config_json(self) -> None:
        self.codex_toml.write_text(
            f'model = "{SENTINEL}"\nmodel_provider = "models"\n', encoding="utf-8"
        )
        (self.cfg_dir / "config.json").write_text(
            json.dumps({"codex_config_paths": {"codex-remote": str(self.codex_toml)}}) + "\n",
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["probe", "--json"], runner=self._runner)
        self.assertNotIn(SENTINEL, out.getvalue() + err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertNotEqual(code, 0)
        row = payload["results"][0]
        self.assertEqual(row["probe_reason"], "codex_magpie_disconnected")
        self.assertEqual(row["remediation"], lane_probe.CODEX_GATEWAY_REMEDIATION)
        self.assertEqual(self.calls, [])


    def _cli_probe(self) -> Tuple[int, dict, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["probe", "--json"], runner=self._runner)
        return code, json.loads(out.getvalue()), out.getvalue() + err.getvalue()

    def test_cli_probe_checks_default_home_codex_config_without_config_json(self) -> None:
        default_cfg = self.home / ".codex" / "config.toml"
        default_cfg.parent.mkdir()
        default_cfg.write_text(
            f'model = "{SENTINEL}"\nmodel_provider = \'models\'\n', encoding="utf-8"
        )
        code, payload, text = self._cli_probe()
        self.assertNotIn(SENTINEL, text)
        self.assertNotEqual(code, 0)
        self.assertFalse(payload["ok"])
        row = payload["results"][0]
        self.assertEqual(row["probe_reason"], "codex_magpie_disconnected")
        self.assertEqual(row["remediation"], lane_probe.CODEX_GATEWAY_REMEDIATION)
        self.assertEqual(self.calls, [])

    def test_default_home_codex_config_connected_runs_cli_probe(self) -> None:
        default_cfg = self.home / ".codex" / "config.toml"
        default_cfg.parent.mkdir()
        default_cfg.write_text(CONNECTED_TOML, encoding="utf-8")
        code, payload, _ = self._cli_probe()
        self.assertEqual(code, 0)
        self.assertEqual(payload["results"][0]["probe_reason"], "ok")
        self.assertEqual(len(self.calls), 1)

    def test_default_codex_config_missing_is_reported(self) -> None:
        report = self._probe()
        self.assertEqual(report["results"][0]["probe_reason"], "codex_config_missing")
        self.assertEqual(self.calls, [])

    def test_codex_home_env_overrides_default_location(self) -> None:
        codex_home = self.root / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text('model_provider = "models"\n', encoding="utf-8")
        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            report = self._probe()
        self.assertEqual(report["results"][0]["probe_reason"], "codex_magpie_disconnected")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
