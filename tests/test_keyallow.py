"""Tests for workro.keyallow (Python 3.9 stdlib unittest only)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
import unittest

from tests import config_test_dir

from workro import keyallow
from workro import readings
from workro import route as workro_route
from workro.policy import policy_digest, resolve_config_dir

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "keyallow"

SAMPLE_LANES_CFG = {
    "stages": [
        {"name": "build", "placement_constraint": "any"},
        {"name": "review", "placement_constraint": "any"},
        {"name": "verify", "placement_constraint": "local_only"},
    ],
    "lanes": [
        {
            "id": "codex-local",
            "agent": "codex",
            "account_lane": "codex",
            "placement": "local",
            "priority": 1,
            "key": "gateway",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "grok-local",
            "agent": "grok",
            "account_lane": "grok",
            "placement": "local",
            "priority": 2,
            "key": "gateway",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "cursor-local",
            "agent": "cursor",
            "account_lane": "cursor",
            "placement": "local",
            "priority": 2,
            "key": "gateway",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "agy-local",
            "agent": "agy",
            "account_lane": "agy",
            "placement": "local",
            "priority": 2,
            "key": "gateway",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "claude-local",
            "agent": "claude",
            "account_lane": "claude",
            "placement": "local",
            "priority": 3,
            "key": "gateway",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "openai-paid",
            "agent": "openai",
            "account_lane": "openai",
            "placement": "local",
            "priority": 4,
            "key": "key-paid",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "anthropic-paid",
            "agent": "anthropic",
            "account_lane": "anthropic",
            "placement": "local",
            "priority": 4,
            "key": "key-paid",
            "status": "live",
            "entry": "orca orchestration worker-start",
            "submit_point": "dispatch accepted",
            "reject_codes": [17, "REJECTED_PREFLIGHT"],
            "probe": "entry connectivity",
        },
        {
            "id": "gemini-app",
            "agent": "agy",
            "account_lane": "gemini",
            "placement": "local",
            "priority": 99,
            "key": "none",
            "status": "forbidden",
            "entry": None,
            "submit_point": None,
            "reject_codes": None,
            "probe": None,
        },
    ],
}

SAMPLE_RATED_MODELS = {
    "codex": ["model-x", "model-x@256k"],
    "grok": ["model-y"],
    "cursor": ["model-z", "model-z@128k"],
    "agy": ["model-w"],
    "claude": ["model-v"],
    "openai": ["model-x", "model-u"],
    "anthropic": ["model-v"],
}

SAMPLE_ACCOUNTS = [
    {"lane": "codex", "account": "acct-a1"},
    {"lane": "grok", "account": "acct-b1"},
    {"lane": "cursor", "account": "acct-c1"},
    {"lane": "agy", "account": "acct-d1"},
    {"lane": "claude", "account": "acct-e1"},
    {"lane": "openai", "account": "acct-f1"},
]


def _fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _write_config_dir(
    root: Path,
    *,
    config_doc=None,
    map_doc=None,
) -> Path:
    if config_doc is not None:
        (root / "config.json").write_text(
            config_doc if isinstance(config_doc, str) else json.dumps(config_doc),
            encoding="utf-8",
        )
    if map_doc is not None:
        (root / "keyallow-map.json").write_text(
            map_doc if isinstance(map_doc, str) else json.dumps(map_doc),
            encoding="utf-8",
        )
    return root


def _make_fake_runner(rc=0, stdout="", exc=None, raw_return=None):
    calls = []

    def runner(argv, timeout=None, env=None):
        calls.append({"argv": list(argv), "timeout": timeout, "env": env})
        if exc is not None:
            raise exc
        if raw_return is not None:
            return raw_return
        return rc, stdout

    runner.calls = calls
    return runner


def _read_optional_local_sample(sample_path: Path):
    """Return text if sample_path exists as a readable regular UTF-8 file; None if absent; raise on error."""
    try:
        os.lstat(sample_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AssertionError("local gateway-groups.sample.txt cannot be accessed") from exc

    try:
        st = os.stat(sample_path)
    except FileNotFoundError as exc:
        raise AssertionError("local gateway-groups.sample.txt is a broken symlink") from exc
    except OSError as exc:
        raise AssertionError("local gateway-groups.sample.txt cannot be stat'd") from exc

    if not stat.S_ISREG(st.st_mode):
        raise AssertionError("local gateway-groups.sample.txt exists but is not a regular file")

    try:
        raw_bytes = sample_path.read_bytes()
    except OSError as exc:
        raise AssertionError("local gateway-groups.sample.txt is not readable") from exc

    try:
        return raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise AssertionError("local gateway-groups.sample.txt is not valid UTF-8") from exc


class TestKeyAllowPositive(unittest.TestCase):
    """Positive paths: valid synthetic fixtures matching real gateway layout and end-to-end integration."""

    def test_parse_normal_synthetic_fixture_all_shapes(self):
        catalog = keyallow.parse_groups_output(_fixture_text("groups_normal.txt"))
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(len(catalog.groups), 5)

        grp_alpha = catalog.groups[0]
        self.assertEqual(grp_alpha.display_name, "主组 Alpha")
        self.assertEqual(grp_alpha.group_id, "group/alpha")
        self.assertEqual(grp_alpha.mode, "order · stays turn")
        self.assertEqual(len(grp_alpha.members), 3)
        self.assertEqual(grp_alpha.members[0].prefix, "gw")
        self.assertEqual(grp_alpha.members[0].provider, "codex")
        self.assertEqual(grp_alpha.members[0].model, "model-x")
        self.assertEqual(grp_alpha.members[0].ctx, "256k")
        self.assertEqual(grp_alpha.members[0].effort, "xhigh")
        self.assertTrue(grp_alpha.members[0].served)
        # Different prefix (off != gw) parses cleanly as a separate route key.
        self.assertEqual(grp_alpha.members[1].prefix, "off")
        self.assertEqual(grp_alpha.members[1].provider, "codex")
        self.assertEqual(grp_alpha.members[1].model, "model-x")
        self.assertTrue(grp_alpha.members[1].served)
        # Balanced parens inside (not served: ...) reason.
        self.assertEqual(grp_alpha.members[2].provider, "openai")
        self.assertEqual(grp_alpha.members[2].model, "model-x")
        self.assertFalse(grp_alpha.members[2].served)
        self.assertEqual(grp_alpha.members[2].not_served_reason, "OpenAI (key) is off")

        grp_beta = catalog.groups[1]
        self.assertEqual(grp_beta.display_name, "Model Name 5.2 found")
        self.assertEqual(grp_beta.group_id, "auto/beta")
        self.assertEqual(grp_beta.mode, "fast · stays turn")
        self.assertEqual(grp_beta.members[0].effort, "low")
        # Prefixed @128k variant and bare 2-segment member without prefix both parse.
        self.assertEqual(grp_beta.members[1].prefix, "gw")
        self.assertEqual(grp_beta.members[1].provider, "cursor")
        self.assertEqual(grp_beta.members[1].model, "model-z")
        self.assertEqual(grp_beta.members[1].ctx, "128k")
        self.assertTrue(grp_beta.members[1].served)
        self.assertIsNone(grp_beta.members[2].prefix)
        self.assertEqual(grp_beta.members[2].provider, "cursor")
        self.assertEqual(grp_beta.members[2].model, "model-z")
        self.assertIsNone(grp_beta.members[2].ctx)
        self.assertTrue(grp_beta.members[2].served)

        grp_gamma = catalog.groups[2]
        self.assertEqual(grp_gamma.mode, "smart")
        self.assertIsNone(grp_gamma.members[1].prefix)
        self.assertEqual(grp_gamma.members[1].provider, "anthropic")
        self.assertEqual(grp_gamma.members[1].model, "model-v")
        self.assertFalse(grp_gamma.members[1].served)
        self.assertEqual(grp_gamma.members[1].not_served_reason, "Provider (beta) is off")

        self.assertEqual(catalog.groups[3].mode, "order no member ready")
        self.assertEqual(catalog.groups[4].mode, "pace no member ready")

        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "model-x", "256k"): True,
                ("off", "codex", "model-x", None): True,
                ("gw", "codex", "model-x", None): True,
                ("gw", "openai", "model-x", None): False,
                ("gw", "openai", "model-u", None): False,
                (None, "openai", "model-u", None): False,
                ("gw", "grok", "model-y", None): True,
                ("gw", "cursor", "model-z", "128k"): True,
                (None, "cursor", "model-z", None): True,
                ("gw", "agy-cli", "model-w", None): True,
                (None, "agy-cli", "model-w", None): True,
                (None, "anthropic", "model-v", None): False,
            },
        )

    def test_parse_crlf_and_mixed_tier_separators(self):
        mixed = (
            "  Group One   group/one   order · stays turn   gw/codex/model-x@256k:xhigh · grok/model-y:low → gw/openai/model-x (not served: Quota is off)\r\n"
            "  Group Two   auto/two    smart                gw/cursor/model-z\r\n"
        )
        catalog = keyallow.parse_groups_output(mixed)
        self.assertIsNotNone(catalog)
        assert catalog is not None
        self.assertEqual(
            catalog.status_map(),
            {
                ("gw", "codex", "model-x", "256k"): True,
                (None, "grok", "model-y", None): True,
                ("gw", "openai", "model-x", None): False,
                ("gw", "cursor", "model-z", None): True,
            },
        )

    def test_collect_key_allow_with_synthetic_config_dir_and_fixture(self):
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
            provider = keyallow.make_key_allow_provider(
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models=SAMPLE_RATED_MODELS,
                config_dir=cfg_dir,
                runner=runner,
                timeout=5.0,
            )
            rows = provider(SAMPLE_ACCOUNTS)

        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0]["argv"], ["/opt/workro-example/bin/gw", "groups"])
        self.assertEqual(runner.calls[0]["timeout"], 5.0)

        by_triple = {(r["key"], r["account"], r["model"]): r["allowed"] for r in rows}
        self.assertEqual(
            by_triple,
            {
                ("gateway", "acct-a1", "model-x"): True,
                ("gateway", "acct-a1", "model-x@256k"): True,
                ("gateway", "acct-b1", "model-y"): True,
                # Bare cursor/model-z (no prefix) and gw/cursor/model-z@128k (@ctx variant) do NOT allow model-z!
                ("gateway", "acct-c1", "model-z"): False,
                ("gateway", "acct-c1", "model-z@128k"): True,
                ("gateway", "acct-d1", "model-w"): True,
                ("gateway", "acct-e1", "model-v"): False,
                ("key-paid", "acct-f1", "model-x"): False,
                ("key-paid", "acct-f1", "model-u"): False,
            },
        )

    def test_default_run_cmd_real_temp_script_offline(self):
        with config_test_dir() as tmp:
            base = Path(tmp)
            ok_script = base / "fake-gw-ok"
            ok_script.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "groups" ]; then\n'
                "  printf '  Group Alpha   group/alpha   smart   gw/codex/model-x\\n'\n"
                "  exit 0\n"
                "fi\n"
                "exit 2\n",
                encoding="utf-8",
            )
            ok_script.chmod(ok_script.stat().st_mode | stat.S_IXUSR)
            catalog = keyallow.fetch_gateway_catalog(str(ok_script), timeout=30.0)
            self.assertIsNotNone(catalog)
            assert catalog is not None
            self.assertEqual(catalog.status_map(), {("gw", "codex", "model-x", None): True})

            nz_script = base / "fake-gw-nz"
            nz_script.write_text(
                "#!/bin/sh\n"
                "printf '  Group Alpha   group/alpha   smart   gw/codex/model-x\\n'\n"
                "exit 1\n",
                encoding="utf-8",
            )
            nz_script.chmod(nz_script.stat().st_mode | stat.S_IXUSR)
            self.assertIsNone(keyallow.fetch_gateway_catalog(str(nz_script), timeout=30.0))

            bad_utf8_script = base / "fake-gw-bad-utf8"
            bad_utf8_script.write_text(
                "#!/bin/sh\n"
                "printf '\\377\\376\\n'\n"
                "exit 0\n",
                encoding="utf-8",
            )
            bad_utf8_script.chmod(bad_utf8_script.stat().st_mode | stat.S_IXUSR)
            self.assertIsNone(keyallow.fetch_gateway_catalog(str(bad_utf8_script), timeout=30.0))

            slow_script = base / "fake-gw-slow"
            slow_script.write_text("#!/bin/sh\nsleep 2\n", encoding="utf-8")
            slow_script.chmod(slow_script.stat().st_mode | stat.S_IXUSR)
            self.assertIsNone(keyallow.fetch_gateway_catalog(str(slow_script), timeout=0.05))


class TestKeyAllowLocalSample(unittest.TestCase):
    """Local-only check for WORKRO_CONFIG_DIR/gateway-groups.sample.txt without skipping in CI."""

    def test_local_gateway_groups_sample_if_present(self):
        sample_path = resolve_config_dir() / "gateway-groups.sample.txt"
        sample_text = _read_optional_local_sample(sample_path)
        if sample_text is None:
            # Absent in clean CI environments: return cleanly without skipping.
            return
        catalog = keyallow.parse_groups_output(sample_text)
        self.assertIsNotNone(
            catalog,
            "WORKRO_CONFIG_DIR/gateway-groups.sample.txt exists but parse_groups_output returned None",
        )
        assert catalog is not None
        self.assertGreater(len(catalog.groups), 0)
        self.assertGreater(len(catalog.status_by_route), 0)

    def test_local_sample_helper_fails_closed_on_unreadable_or_non_regular(self):
        with config_test_dir() as tmp:
            base = Path(tmp)

            # Absent file returns None cleanly (no skip).
            self.assertIsNone(_read_optional_local_sample(base / "missing.txt"))

            # Valid regular UTF-8 sample parses cleanly.
            good = base / "good.txt"
            good.write_text(_fixture_text("groups_normal.txt"), encoding="utf-8")
            good_text = _read_optional_local_sample(good)
            self.assertIsNotNone(good_text)
            self.assertIsNotNone(keyallow.parse_groups_output(good_text))

            # Directory at sample path must fail.
            as_dir = base / "dir.txt"
            as_dir.mkdir()
            with self.assertRaises(AssertionError):
                _read_optional_local_sample(as_dir)

            # Broken symlink at sample path must fail.
            broken = base / "broken.txt"
            broken.symlink_to(base / "does-not-exist.txt")
            with self.assertRaises(AssertionError):
                _read_optional_local_sample(broken)

            # Invalid UTF-8 bytes must fail.
            bad_utf8 = base / "bad-utf8.txt"
            bad_utf8.write_bytes(b"\xff\xfe\x00")
            with self.assertRaises(AssertionError):
                _read_optional_local_sample(bad_utf8)

            # Unreadable regular file (chmod 000) must fail when non-root.
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                unreadable = base / "unreadable.txt"
                unreadable.write_text(_fixture_text("groups_normal.txt"), encoding="utf-8")
                os.chmod(unreadable, 0)
                try:
                    with self.assertRaises(AssertionError):
                        _read_optional_local_sample(unreadable)
                finally:
                    os.chmod(unreadable, 0o600)


class TestKeyAllowNegativeRules(unittest.TestCase):
    """Negative tests: removing any rule in src/workro/keyallow.py turns its test red."""

    def test_negative_missing_or_corrupt_gateway_cmd_returns_none_without_running(self):
        """Rule: missing, non-string, empty, corrupt, or duplicate-key gateway_cmd => None for all, runner never called."""
        map_doc = _fixture_text("keyallow-map.example.json")
        bad_configs = [
            None,  # config.json absent
            "{}",  # gateway_cmd and gateway_prefix both missing
            {"gateway_prefix": "gw"},  # gateway_prefix present, ONLY gateway_cmd missing
            {"gateway_cmd": "", "gateway_prefix": "gw"},
            {"gateway_cmd": None, "gateway_prefix": "gw"},
            {"gateway_cmd": 123, "gateway_prefix": "gw"},
            {"gateway_cmd": ["gw"], "gateway_prefix": "gw"},
            "{corrupt-json",
            '{"gateway_cmd": "/opt/bin/gw", "gateway_cmd": "/opt/bin/gw2", "gateway_prefix": "gw"}',  # duplicate JSON key
            '["not-a-dict"]',
        ]
        for cfg_doc in bad_configs:
            with config_test_dir() as tmp:
                cfg_dir = _write_config_dir(Path(tmp), config_doc=cfg_doc, map_doc=map_doc)
                runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
                if isinstance(cfg_doc, str) and cfg_doc != "{}":
                    with self.assertRaisesRegex(keyallow.ConfigFileError, "config.json"):
                        keyallow.collect_key_allow(
                            SAMPLE_ACCOUNTS, lanes_cfg=SAMPLE_LANES_CFG,
                            rated_models=SAMPLE_RATED_MODELS, config_dir=cfg_dir, runner=runner,
                        )
                    self.assertEqual(runner.calls, [])
                    continue
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=runner,
                )
                self.assertEqual(runner.calls, [], f"runner must not be called for config={cfg_doc!r}")
                self.assertTrue(rows)
                self.assertTrue(
                    all(r["allowed"] is None for r in rows),
                    f"expected all None for config={cfg_doc!r}, got {rows!r}",
                )

        # Directory at config.json also fails closed without invoking runner.
        with config_test_dir() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "config.json").mkdir()
            (cfg_dir / "keyallow-map.json").write_text(map_doc, encoding="utf-8")
            runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
            with self.assertRaisesRegex(keyallow.ConfigFileError, "config.json"):
                keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS, lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS, config_dir=cfg_dir, runner=runner,
                )
            self.assertEqual(runner.calls, [])

    def test_negative_missing_or_invalid_gateway_prefix_returns_none_for_all(self):
        """Rule (1): missing, padded, non-string, or invalid gateway_prefix in config.json => None for all, runner never called."""
        map_doc = _fixture_text("keyallow-map.example.json")
        bad_prefix_configs = [
            {"gateway_cmd": "/opt/workro-example/bin/gw"},  # missing gateway_prefix
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": ""},
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": None},
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": 123},
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": " gw "},
            {"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw/sub"},
            '{"gateway_cmd": "/opt/workro-example/bin/gw", "gateway_prefix": "gw", "gateway_prefix": "off"}',
        ]
        for cfg_doc in bad_prefix_configs:
            with config_test_dir() as tmp:
                cfg_dir = _write_config_dir(Path(tmp), config_doc=cfg_doc, map_doc=map_doc)
                runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
                if isinstance(cfg_doc, str):
                    with self.assertRaisesRegex(keyallow.ConfigFileError, r"invalid JSON: config\.json"):
                        keyallow.collect_key_allow(
                            SAMPLE_ACCOUNTS, lanes_cfg=SAMPLE_LANES_CFG,
                            rated_models=SAMPLE_RATED_MODELS, config_dir=cfg_dir, runner=runner,
                        )
                    self.assertEqual(runner.calls, [])
                    continue
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=runner,
                )
                self.assertEqual(runner.calls, [], f"runner must not run for prefix config={cfg_doc!r}")
                self.assertTrue(rows)
                self.assertTrue(all(r["allowed"] is None for r in rows), f"expected all None for {cfg_doc!r}")

        # Direct evaluate_key_allow without gateway_prefix also fails closed to None.
        catalog = keyallow.parse_groups_output("  Group Alpha   group/alpha   smart   gw/codex/model-x\n")
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        rows_no_prefix = keyallow.evaluate_key_allow(
            [{"lane": "codex", "account": "acct-a1"}],
            catalog=catalog,
            lane_to_provider={"codex": "codex"},
            lane_keys=lane_keys,
            rated_models={"codex": ["model-x"]},
            gateway_prefix=None,
        )
        self.assertEqual(
            rows_no_prefix,
            [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": None, "why": "unknown"}],
        )

    def test_negative_wrong_prefix_and_bare_provider_model_never_allow(self):
        """Rule (1): off/codex/model-x (wrong prefix) and bare codex/model-x (no prefix) never yield allowed=True."""
        cases = [
            ("  Group Off    group/off    smart   off/codex/model-x\n", "not_in_catalog"),
            ("  Group Bare   group/bare   smart   codex/model-x\n", "not_in_catalog"),
            (
                "  Group Mix    group/mix    order · stays turn   off/codex/model-x → codex/model-x → gw/codex/model-x (not served: Gw is off)\n",
                "not_served",
            ),
        ]
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex"}},
            )
            for stdout, expected_why in cases:
                rows = keyallow.collect_key_allow(
                    [{"lane": "codex", "account": "acct-a1"}],
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models={"codex": ["model-x"]},
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=stdout),
                )
                self.assertEqual(
                    rows,
                    [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": False, "why": expected_why}],
                    f"expected False ({expected_why}) for {stdout!r}, got {rows!r}",
                )

    def test_negative_ctx_variant_mismatch_never_allows(self):
        """Rule (2): gw/codex/model-x@999k never allows rated model-x; explicit @ctx matches only exact @ctx."""
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex"}},
            )
            # Exact Codex case: gw/codex/model-x@999k must NOT allow rated 'model-x' (nor 'model-x@256k').
            rows_ctx = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x", "model-x@256k", "model-x@999k"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(
                    rc=0,
                    stdout="  Group Ctx   group/ctx   smart   gw/codex/model-x@999k\n",
                ),
            )
            by_model = {r["model"]: r["allowed"] for r in rows_ctx}
            self.assertIs(by_model["model-x"], False)
            self.assertIs(by_model["model-x@256k"], False)
            self.assertIs(by_model["model-x@999k"], True)

            # Reverse: gw/codex/model-x (no @ctx) allows 'model-x' but MUST NOT allow 'model-x@256k'.
            rows_no_ctx = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x", "model-x@256k"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(
                    rc=0,
                    stdout="  Group Base   group/base   smart   gw/codex/model-x\n",
                ),
            )
            by_model_base = {r["model"]: r["allowed"] for r in rows_no_ctx}
            self.assertIs(by_model_base["model-x"], True)
            self.assertIs(by_model_base["model-x@256k"], False)

    def test_negative_effort_ignored_for_matching_and_contradiction_returns_none_for_all(self):
        """Rule (3): :effort is ignored for matching, rejected in rated_models, and contradictory across effort => None for all."""
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex", "grok": "grok"}},
            )
            # Positive control: gw/codex/model-x:low served matches rated 'model-x'.
            rows_low_served = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(
                    rc=0,
                    stdout="  Group Low   group/low   smart   gw/codex/model-x:low\n",
                ),
            )
            self.assertEqual(
                rows_low_served,
                [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": True, "why": "served"}],
            )

            # Not-served effort variant yields False.
            rows_low_off = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(
                    rc=0,
                    stdout="  Group Low   group/low   order no member ready   gw/codex/model-x:low (not served: Gw is off)\n",
                ),
            )
            self.assertEqual(
                rows_low_off,
                [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": False, "why": "not_served"}],
            )

            # Contradiction across effort variants for same (prefix, provider, model, ctx) => None for ALL (including grok!).
            effort_contradictions = [
                (
                    "  Group A   group/a   smart   gw/codex/model-x:low\n"
                    "  Group B   group/b   smart   gw/codex/model-x:xhigh (not served: Gw is off)\n"
                    "  Group C   group/c   smart   gw/grok/model-y\n"
                ),
                (
                    "  Group A   group/a   order · stays turn   gw/codex/model-x → gw/codex/model-x:low (not served: Gw is off)\n"
                    "  Group C   group/c   smart                gw/grok/model-y\n"
                ),
                (
                    "  Group A   group/a   smart   gw/codex/model-x@256k:xhigh\n"
                    "  Group B   group/b   smart   gw/codex/model-x@256k:low (not served: Gw is off)\n"
                    "  Group C   group/c   smart   gw/grok/model-y\n"
                ),
            ]
            for out in effort_contradictions:
                self.assertIsNone(keyallow.parse_groups_output(out), f"effort contradiction must fail: {out!r}")
                rows_c = keyallow.collect_key_allow(
                    [
                        {"lane": "codex", "account": "acct-a1"},
                        {"lane": "grok", "account": "acct-b1"},
                    ],
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models={"codex": ["model-x"], "grok": ["model-y"]},
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=out),
                )
                self.assertTrue(rows_c)
                self.assertTrue(all(r["allowed"] is None for r in rows_c), f"expected all None, got {rows_c!r}")

            # Rated model carrying :effort is invalid and fails closed.
            self.assertIsNone(keyallow.validate_rated_models({"codex": ["model-x:low"]}))
            self.assertIsNone(keyallow.validate_rated_models({"codex": ["model-x@256k:xhigh"]}))

    def test_negative_not_served_members_return_false(self):
        """Rule: member marked (not served...) in 3-segment or 2-segment form => allowed=False, never True."""
        stdout = (
            "  Group One   group/one   order no member ready   gw/codex/model-x@256k:xhigh (not served: Codex is off) → openai/model-x (not served: OpenAI (key) is off)\n"
            "  Group Two   auto/two    pace no member ready    gw/grok/model-y (not served) · anthropic/model-v (not served: Anthropic is off)\n"
        )
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            runner = _make_fake_runner(rc=0, stdout=stdout)
            rows = keyallow.collect_key_allow(
                [
                    {"lane": "codex", "account": "acct-a1"},
                    {"lane": "grok", "account": "acct-b1"},
                    {"lane": "claude", "account": "acct-e1"},
                    {"lane": "openai", "account": "acct-f1"},
                ],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models=SAMPLE_RATED_MODELS,
                config_dir=cfg_dir,
                runner=runner,
            )
        self.assertTrue(rows)
        for row in rows:
            self.assertIs(row["allowed"], False, f"expected False for not-served row: {row!r}")

    def test_negative_missing_or_wrong_two_space_indent_rejected(self):
        """Rule: every line must start with exact two ASCII spaces and have no trailing space or tabs."""
        bad_indents = [
            "Group Alpha   group/alpha   smart   gw/codex/model-x\n",  # 0 leading spaces
            " Group Alpha   group/alpha   smart   gw/codex/model-x\n",  # 1 leading space
            "   Group Alpha   group/alpha   smart   gw/codex/model-x\n",  # 3 leading spaces
            "\tGroup Alpha   group/alpha   smart   gw/codex/model-x\n",  # tab indent
            "  Group Alpha\tgroup/alpha\tsmart\tgw/codex/model-x\n",  # tab columns
            "  Group Alpha   group/alpha   smart   gw/codex/model-x \n",  # trailing space
        ]
        for line in bad_indents:
            self.assertIsNone(keyallow.parse_groups_output(line), f"wrong indent/tab accepted: {line!r}")

    def test_negative_unreadable_and_malformed_output_returns_none_for_all(self):
        """Rule: any unreadable/malformed line in stdout poisons entire catalog => None for all."""
        bad_outputs = [
            _fixture_text("groups_malformed.txt"),
            "  Group Alpha   group/alpha   smart\n",  # missing members
            "  Group Alpha   smart   gw/codex/model-x\n",  # only 3 columns (missing group_id)
            "  alpha group/alpha smart gw/codex/model-x\n",  # single-space columns instead of 2+ spaces
            "  Group Alpha   group/alpha   123mode   gw/codex/model-x\n",  # invalid mode
            "  Group Alpha   group/alpha   gw/codex/model-x   gw/grok/model-y\n",  # slash in mode
            "  Group Alpha   group//a   smart   gw/codex/model-x\n",  # invalid group_id //
            "  Group Alpha   group/a   smart   a/b/c/d\n",  # 4 segments
            "  Group Alpha   group/a   smart   model-x\n",  # 1 segment
            "  Group Alpha   group/a   smart   gw/codex/model-x@\n",  # empty @ctx
            "  Group Alpha   group/a   smart   gw/codex/model-x:\n",  # empty :effort
            "  Group Alpha   group/a   smart   gw/codex/model-x:xhigh@256k\n",  # reversed :effort@ctx
            "  Group Alpha   group/a   smart   gw/codex/model-x→gw/grok/model-y\n",  # missing spaces around sep
            "  Group Alpha   group/a   smart   gw/codex/model-x | gw/grok/model-y\n",  # wrong separator
            "  Group Alpha   group/a   smart   gw/codex/model-x →\n",  # dangling separator
            "  Group Alpha   group/a   smart   gw/codex/model-x\n\n  Group Beta   auto/b   smart   gw/grok/model-y\n",  # blank interior line
            "  Group Alpha   group/a   smart   gw/codex/model-x\x1b[32m\n",  # ANSI escape
            "  Group Alpha   group/a   smart   gw/codex/model-x\r  Group Beta   auto/b   smart   gw/grok/model-y\n",  # lone CR
            "  Group Alpha   group/a   smart   gw/codex/model-x\u2028  Group Beta   auto/b   smart   gw/grok/model-y\n",  # Unicode line sep
        ]
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            for bad_out in bad_outputs:
                self.assertIsNone(
                    keyallow.parse_groups_output(bad_out),
                    f"malformed output unexpectedly parsed: {bad_out!r}",
                )
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=bad_out),
                )
                self.assertTrue(rows)
                self.assertTrue(
                    all(r["allowed"] is None for r in rows),
                    f"expected all None for malformed output {bad_out!r}, got {rows!r}",
                )

    def test_negative_unknown_suffix_and_malformed_not_served_rejected(self):
        """Rule: unknown parenthetical suffix or malformed/unbalanced (not served...) fails closed => None."""
        bad_lines = [
            "  Group Alpha   group/a   smart   gw/codex/model-x (disabled)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (degraded)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (NOT SERVED)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served) extra\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served: )\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served:  is off)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served: is off )\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x(not served: is off)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served: Provider (beta is off)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served: Provider ) is off)\n",
            "  Group Alpha   group/a   smart   gw/codex/model-x (not served missing colon)\n",
        ]
        for line in bad_lines:
            self.assertIsNone(keyallow.parse_groups_output(line), f"unexpected parse for {line!r}")

    def test_negative_timeout_oserror_and_nonzero_exit_return_none_for_all(self):
        """Rule: runner timeout, OSError, or non-zero exit (even with valid stdout) => None for all."""
        valid_out = _fixture_text("groups_normal.txt")
        runners = [
            _make_fake_runner(exc=subprocess.TimeoutExpired(cmd=["gw", "groups"], timeout=5)),
            _make_fake_runner(exc=FileNotFoundError("no such binary")),
            _make_fake_runner(exc=PermissionError("denied")),
            _make_fake_runner(rc=1, stdout=valid_out),
            _make_fake_runner(rc=2, stdout=valid_out),
        ]
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            for runner in runners:
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=runner,
                )
                self.assertEqual(len(runner.calls), 1)
                self.assertTrue(rows)
                self.assertTrue(all(r["allowed"] is None for r in rows), f"got {rows!r}")

    def test_negative_empty_output_returns_none_for_all(self):
        """Rule: empty or whitespace-only stdout => None for all."""
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            for empty_out in ("", "\n", "   \n", "\r\n"):
                self.assertIsNone(keyallow.parse_groups_output(empty_out))
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=empty_out),
                )
                self.assertTrue(rows)
                self.assertTrue(all(r["allowed"] is None for r in rows))

    def test_negative_unmapped_lane_returns_none(self):
        """Rule: lane missing from WORKRO_CONFIG_DIR/keyallow-map.json => allowed=None (mapped lanes still work)."""
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex"}},  # grok intentionally unmapped
            )
            rows = keyallow.collect_key_allow(
                [
                    {"lane": "codex", "account": "acct-a1"},
                    {"lane": "grok", "account": "acct-b1"},
                ],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models=SAMPLE_RATED_MODELS,
                config_dir=cfg_dir,
                runner=_make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt")),
            )
        by_acct = {r["account"]: r["allowed"] for r in rows if r["model"] in ("model-x", "model-y")}
        self.assertIs(by_acct["acct-a1"], True)
        self.assertIsNone(by_acct["acct-b1"])

        # Missing keyallow-map.json completely => every lane unmapped => None for all.
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=None,
            )
            runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
            rows_no_map = keyallow.collect_key_allow(
                SAMPLE_ACCOUNTS,
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models=SAMPLE_RATED_MODELS,
                config_dir=cfg_dir,
                runner=runner,
            )
        self.assertEqual(runner.calls, [])
        self.assertTrue(all(r["allowed"] is None for r in rows_no_map))

    def test_negative_corrupt_keyallow_map_fails_closed(self):
        """Rule: corrupt, unknown-key, or duplicate-key keyallow-map.json => None for all."""
        bad_maps = [
            "{not-json",
            '{"lanes": {"codex": "codex"}, "extra": 1}',
            '{"lanes": {"codex": "codex", "codex": "openai"}}',  # duplicate JSON key
            '{"lanes": ["codex"]}',
            '{"lanes": {"codex": "gw/codex"}}',  # slash in provider
            '{"lanes": {"codex": 123}}',
            "{}",
        ]
        for bad_map in bad_maps:
            with config_test_dir() as tmp:
                cfg_dir = _write_config_dir(
                    Path(tmp),
                    config_doc=_fixture_text("config.example.json"),
                    map_doc=bad_map,
                )
                runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
                with self.assertRaisesRegex(keyallow.ConfigFileError, "keyallow-map.json"):
                    keyallow.collect_key_allow(
                        SAMPLE_ACCOUNTS, lanes_cfg=SAMPLE_LANES_CFG,
                        rated_models=SAMPLE_RATED_MODELS, config_dir=cfg_dir, runner=runner,
                    )
                self.assertEqual(runner.calls, [], f"runner must not run on corrupt map {bad_map!r}")

    def test_negative_model_only_served_under_different_provider_is_false(self):
        """Rule: model served under provider openai must NOT allow lane mapped to provider codex."""
        stdout = "  Group OpenAI   group/oai   smart   gw/openai/model-x:xhigh\n"
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex", "openai": "openai"}},
            )
            rows = keyallow.collect_key_allow(
                [
                    {"lane": "codex", "account": "acct-a1"},
                    {"lane": "openai", "account": "acct-f1"},
                ],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x"], "openai": ["model-x"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(rc=0, stdout=stdout),
            )
        by_pair = {(r["key"], r["account"], r["model"]): r["allowed"] for r in rows}
        self.assertIs(by_pair[("gateway", "acct-a1", "model-x")], False)
        self.assertIs(by_pair[("key-paid", "acct-f1", "model-x")], True)

    def test_negative_unrated_or_banned_model_never_allowed(self):
        """Rule: gateway-served model not in lane's rated_models (or banned model) is never allowed=True."""
        stdout = "  Group Alpha   group/alpha   order · stays turn   gw/codex/model-unrated · gw/codex/model-x\n"
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex"}},
            )
            rows = keyallow.collect_key_allow(
                [
                    {"lane": "codex", "account": "acct-a1", "model": "model-unrated"},
                    {"lane": "codex", "account": "acct-a2", "model": "model-x"},
                ],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x"]},
                config_dir=cfg_dir,
                runner=_make_fake_runner(rc=0, stdout=stdout),
            )
            by_acct = {(r["account"], r["model"]): r["allowed"] for r in rows}
            self.assertIs(by_acct[("acct-a1", "model-unrated")], False)
            self.assertIs(by_acct[("acct-a2", "model-x")], True)

            for banned in ("auto", "fast", "model-fast", "default", "inherit"):
                bad_rows = keyallow.collect_key_allow(
                    [{"lane": "codex", "account": "acct-a1"}],
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models={"codex": [banned]},
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=f"  Group Alpha   group/alpha   smart   gw/codex/{banned}\n"),
                )
                self.assertTrue(all(r["allowed"] is None for r in bad_rows), f"banned model {banned!r} leaked")

        routing_with_disabled = {
            "disabled_models": [{"model": "model-x", "source": "P-023"}],
            "ratings": [
                {"agent": "codex", "model": "model-x"},
                {"agent": "codex", "model": "model-y"},
            ],
        }
        derived = keyallow.rated_models_from_config(routing_with_disabled, SAMPLE_LANES_CFG)
        self.assertEqual(derived, {"codex": ("model-y",)})

    def test_negative_padded_names_in_output_rejected(self):
        """Rule: strict parsing rejects padded lines, columns, member tokens, separators, and suffixes."""
        padded_outputs = [
            _fixture_text("groups_padded.txt"),
            "   Group Alpha   group/a   smart   gw/codex/model-x\n",  # extra leading space
            "  Group Alpha   group/a   smart   gw/codex/model-x \n",  # trailing space
            "  Group Alpha   group/a   smart   gw /codex/model-x\n",  # padded prefix
            "  Group Alpha   group/a   smart   gw/ codex /model-x\n",  # padded provider
            "  Group Alpha   group/a   smart   gw/codex/model-x  →  gw/grok/model-y\n",  # padded arrow sep
            "  Group Alpha   group/a   smart   gw/codex/model-x  ·  gw/grok/model-y\n",  # padded dot sep
            "  Group Alpha   group/a   smart   gw/codex/model-x  (not served: Gw is off)\n",  # double space before suffix
            "  Group  Alpha   group/a   smart   gw/codex/model-x\n",  # double space inside display name
            "\ufeff  Group Alpha   group/a   smart   gw/codex/model-x\n",  # UTF-8 BOM
            "  Group\u00a0Alpha   group/a   smart   gw/codex/model-x\n",  # NBSP
            "  Group Alpha   group/a   smart   gw/codex/model-x\u200b\n",  # zero-width space
        ]
        for out in padded_outputs:
            self.assertIsNone(keyallow.parse_groups_output(out), f"padded output must fail: {out!r}")

    def test_negative_padded_names_in_configs_and_inputs_rejected(self):
        """Rule: padded names in config.json, keyallow-map.json, lanes_cfg, rated_models, accounts, or catalog fail closed."""
        valid_out = _fixture_text("groups_normal.txt")

        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc={"gateway_cmd": " /opt/workro-example/bin/gw ", "gateway_prefix": "gw"},
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            runner = _make_fake_runner(rc=0, stdout=valid_out)
            rows = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models=SAMPLE_RATED_MODELS,
                config_dir=cfg_dir,
                runner=runner,
            )
            self.assertEqual(runner.calls, [])
            self.assertEqual(rows[0]["allowed"], None)

        for bad_map in ({"lanes": {" codex": "codex"}}, {"lanes": {"codex": "codex "}}):
            with config_test_dir() as tmp:
                cfg_dir = _write_config_dir(
                    Path(tmp),
                    config_doc=_fixture_text("config.example.json"),
                    map_doc=bad_map,
                )
                runner = _make_fake_runner(rc=0, stdout=valid_out)
                with self.assertRaisesRegex(keyallow.ConfigFileError, r"invalid mapping: keyallow-map\.json"):
                    keyallow.collect_key_allow(
                        [{"lane": "codex", "account": "acct-a1"}],
                        lanes_cfg=SAMPLE_LANES_CFG,
                        rated_models=SAMPLE_RATED_MODELS,
                        config_dir=cfg_dir,
                        runner=runner,
                    )
                self.assertEqual(runner.calls, [])

        bad_lanes = {
            "lanes": [
                {
                    "id": "codex-local",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "local",
                    "key": " gateway ",
                    "status": "live",
                }
            ]
        }
        self.assertIsNone(keyallow.extract_lane_keys(bad_lanes))

        self.assertIsNone(keyallow.validate_rated_models({" codex": ["model-x"]}))
        self.assertIsNone(keyallow.validate_rated_models({"codex": ["model-x "]}))

        catalog = keyallow.parse_groups_output(valid_out)
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        for bad_acct in (
            {"lane": " codex ", "account": "acct-a1"},
            {"lane": "codex", "account": " acct-a1 "},
            {"lane": "codex", "account": "acct-a1", "model": " model-x "},
        ):
            rows = keyallow.evaluate_key_allow(
                [bad_acct],
                catalog=catalog,
                lane_to_provider={"codex": "codex"},
                lane_keys=lane_keys,
                rated_models={"codex": ["model-x"]},
                gateway_prefix="gw",
            )
            self.assertTrue(rows)
            self.assertTrue(all(r["allowed"] is None for r in rows), f"padded account {bad_acct!r} leaked")
            if bad_acct["account"] == " acct-a1 ":
                self.assertNotEqual(rows[0]["account"], "acct-a1")

        for bad_cat in (
            keyallow.GatewayCatalog(groups=(), status_by_route=(((" gw", "codex", "model-x", None), True),)),
            keyallow.GatewayCatalog(groups=(), status_by_route=((("gw", " codex", "model-x", None), True),)),
            keyallow.GatewayCatalog(groups=(), status_by_route=((("gw", "codex", "model-x", " 256k"), True),)),
            keyallow.GatewayCatalog(
                groups=(),
                status_by_route=(
                    (("gw", "codex", "model-x", None), True),
                    (("gw", "codex", "model-x", None), False),
                ),
            ),
            keyallow.GatewayCatalog(groups=(), status_by_route=((("gw", "codex", "model-x", None), 1),)),  # type: ignore[arg-type]
        ):
            rows = keyallow.evaluate_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                catalog=bad_cat,
                lane_to_provider={"codex": "codex"},
                lane_keys=lane_keys,
                rated_models={"codex": ["model-x"]},
                gateway_prefix="gw",
            )
            self.assertEqual(rows[0]["allowed"], None)

    def test_negative_duplicate_group_id_lines_return_none_for_all(self):
        """Rule: duplicate group_id lines (contradictory or repeated) fail closed => None for all."""
        dup_contradictory = _fixture_text("groups_contradictory_duplicate_group.txt")
        dup_different_members = (
            "  Group Alpha   group/alpha   order · stays turn   gw/codex/model-x\n"
            "  Group Alpha   group/alpha   fast · stays turn    gw/grok/model-y\n"
        )
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            for out in (dup_contradictory, dup_different_members):
                self.assertIsNone(keyallow.parse_groups_output(out))
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=out),
                )
                self.assertTrue(rows)
                self.assertTrue(all(r["allowed"] is None for r in rows))

    def test_negative_contradictory_served_and_not_served_return_none_for_all(self):
        """Rule: same (prefix, provider, model) shown both served and not served => None for all."""
        cross_line_prefixed = _fixture_text("groups_contradictory_pair.txt")
        cross_line_unprefixed = (
            "  Group Alpha   group/alpha   smart   codex/model-x\n"
            "  Group Beta    auto/beta     smart   codex/model-x (not served: Direct is off)\n"
        )
        same_line = (
            "  Group Alpha   group/alpha   order · stays turn   gw/codex/model-x → gw/codex/model-x (not served: Gw is off)\n"
            "  Group Beta    auto/beta     smart                gw/grok/model-y\n"
        )
        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            for out in (cross_line_prefixed, cross_line_unprefixed, same_line):
                self.assertIsNone(keyallow.parse_groups_output(out))
                rows = keyallow.collect_key_allow(
                    SAMPLE_ACCOUNTS,
                    lanes_cfg=SAMPLE_LANES_CFG,
                    rated_models=SAMPLE_RATED_MODELS,
                    config_dir=cfg_dir,
                    runner=_make_fake_runner(rc=0, stdout=out),
                )
                self.assertTrue(rows)
                self.assertTrue(all(r["allowed"] is None for r in rows))

    def test_negative_invalid_or_forbidden_lanes_config_fails_closed(self):
        """Rule: forbidden lane, key='none', missing key, or invalid lanes config => allowed=None."""
        catalog = keyallow.parse_groups_output(
            "  Group Gem   group/gem   smart   gw/gemini/model-g\n"
        )
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        self.assertIsNotNone(lane_keys)
        assert lane_keys is not None
        self.assertNotIn("gemini", lane_keys)

        rows = keyallow.evaluate_key_allow(
            [{"lane": "gemini", "account": "acct-g1"}],
            catalog=catalog,
            lane_to_provider={"gemini": "gemini"},
            lane_keys=lane_keys,
            rated_models={"gemini": ["model-g"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            rows,
            [{"key": "unknown", "account": "acct-g1", "model": "model-g", "allowed": None, "why": "unknown"}],
        )

        for bad_lanes in (
            None,
            {},
            {"lanes": []},
            {"lanes": [{"id": "x", "agent": "codex", "status": "live", "key": None}]},
            {"lanes": [{"id": "x", "agent": "codex", "status": "bogus", "key": "gateway"}]},
        ):
            self.assertIsNone(keyallow.extract_lane_keys(bad_lanes))

    def test_negative_invalid_timeout_and_runner_return_fail_closed(self):
        """Rule: non-positive/bool/NaN timeout or malformed runner return => None for all."""
        for bad_timeout in (0, -1, True, float("nan"), float("inf"), "5"):
            runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
            self.assertIsNone(
                keyallow.fetch_gateway_catalog("/opt/workro-example/bin/gw", runner=runner, timeout=bad_timeout)  # type: ignore[arg-type]
            )
            self.assertEqual(runner.calls, [])

        for bad_ret in ("not-a-tuple", (0,), (False, "x"), (0, 123), (0, None)):
            runner = _make_fake_runner(raw_return=bad_ret)
            self.assertIsNone(
                keyallow.fetch_gateway_catalog("/opt/workro-example/bin/gw", runner=runner)
            )

        with config_test_dir() as tmp:
            cfg_dir = _write_config_dir(
                Path(tmp),
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            runner = _make_fake_runner(rc=0, stdout=_fixture_text("groups_normal.txt"))
            rows = keyallow.collect_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                lanes_cfg=SAMPLE_LANES_CFG,
                rated_models={"codex": ["model-x"]},
                routing_cfg={"ratings": []},
                config_dir=cfg_dir,
                runner=runner,
            )
            self.assertEqual(runner.calls, [])
            self.assertEqual(rows[0]["allowed"], None)

    def test_negative_conflicting_output_key_account_model_collapses_to_none(self):
        """Rule: duplicate (key, account, model) with conflicting allowed collapses to single None entry."""
        catalog = keyallow.parse_groups_output(
            "  Group Alpha   group/alpha   order · stays turn   gw/codex/model-x → gw/openai/model-x (not served: OpenAI is off)\n"
        )
        shared_key_lanes = {"codex": ("gateway",), "openai": ("gateway",)}
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "acct-shared"},
                {"lane": "openai", "account": "acct-shared"},
            ],
            catalog=catalog,
            lane_to_provider={"codex": "codex", "openai": "openai"},
            lane_keys=shared_key_lanes,
            rated_models={"codex": ["model-x"], "openai": ["model-x"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            rows,
            [{"key": "gateway", "account": "acct-shared", "model": "model-x", "allowed": None, "why": "unknown"}],
        )

    def test_negative_unknown_account_sentinel_and_corrupt_account_list_fail_closed(self):
        """Rule: sentinel account='unknown' or non-dict item in accounts list never returns allowed=True."""
        catalog = keyallow.parse_groups_output("  Group Alpha   group/alpha   smart   gw/codex/model-x\n")
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "unknown"},
                {"lane": "codex", "account": "acct-a1"},
            ],
            catalog=catalog,
            lane_to_provider={"codex": "codex"},
            lane_keys=lane_keys,
            rated_models={"codex": ["model-x"]},
            gateway_prefix="gw",
        )
        by_acct = {r["account"]: r["allowed"] for r in rows}
        self.assertIsNone(by_acct["unknown"])
        self.assertIs(by_acct["acct-a1"], True)

        corrupt_rows = keyallow.evaluate_key_allow(
            ["not-a-dict", {"lane": "codex", "account": "acct-a1"}],  # type: ignore[list-item]
            catalog=catalog,
            lane_to_provider={"codex": "codex"},
            lane_keys=lane_keys,
            rated_models={"codex": ["model-x"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            corrupt_rows,
            [{"key": "gateway", "account": "acct-a1", "model": "model-x", "allowed": None, "why": "unknown"}],
        )

    def test_why_distinguishes_served_not_served_not_in_catalog_and_unknown(self):
        """Each key-allow entry exposes why in {served, not_served, not_in_catalog, unknown} without loosening allowed."""
        stdout = (
            "  Group Astra   group/astra   order · stays turn   gw/openai/gpt-6.2-astra:high\n"
            "  Group Codex   group/codex   order · stays turn   gw/codex/gpt-5.4:high → gw/codex/gpt-5.2 (not served: Codex is off)\n"
        )
        catalog = keyallow.parse_groups_output(stdout)
        self.assertIsNotNone(catalog)
        lane_keys = keyallow.extract_lane_keys(SAMPLE_LANES_CFG)
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "acct-a1"},
                {"lane": "openai", "account": "acct-f1"},
                {"lane": "grok", "account": "acct-b1"},
            ],
            catalog=catalog,
            lane_to_provider={"codex": "codex", "openai": "openai"},  # grok unmapped
            lane_keys=lane_keys,
            rated_models={
                "codex": ["gpt-6.2-astra", "gpt-5.2", "gpt-5.4"],
                "openai": ["gpt-6.2-astra"],
                "grok": ["model-y"],
            },
            gateway_prefix="gw",
        )
        by_triple = {(r["key"], r["account"], r["model"]): (r["allowed"], r["why"]) for r in rows}
        self.assertEqual(
            by_triple,
            {
                ("gateway", "acct-a1", "gpt-6.2-astra"): (False, "not_in_catalog"),
                ("gateway", "acct-a1", "gpt-5.2"): (False, "not_served"),
                ("gateway", "acct-a1", "gpt-5.4"): (True, "served"),
                ("key-paid", "acct-f1", "gpt-6.2-astra"): (True, "served"),
                ("gateway", "acct-b1", "model-y"): (None, "unknown"),
            },
        )

        # Unknown (None) or invalid catalog yields allowed=None and why='unknown'.
        for bad_catalog in (
            None,
            keyallow.GatewayCatalog(groups=(), status_by_route=()),
            keyallow.GatewayCatalog(groups=(), status_by_route=(((" gw", "codex", "gpt-5.4", None), True),)),
        ):
            unknown_rows = keyallow.evaluate_key_allow(
                [{"lane": "codex", "account": "acct-a1"}],
                catalog=bad_catalog,
                lane_to_provider={"codex": "codex"},
                lane_keys=lane_keys,
                rated_models={"codex": ["gpt-6.2-astra", "gpt-5.4"]},
                gateway_prefix="gw",
            )
            self.assertEqual(
                unknown_rows,
                [
                    {"key": "gateway", "account": "acct-a1", "model": "gpt-6.2-astra", "allowed": None, "why": "unknown"},
                    {"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": None, "why": "unknown"},
                ],
            )

        # Unrated explicit model stays allowed=False with why='unknown' (never served or not_in_catalog).
        unrated_rows = keyallow.evaluate_key_allow(
            [{"lane": "codex", "account": "acct-a1", "model": "gpt-5.4"}],
            catalog=catalog,
            lane_to_provider={"codex": "codex"},
            lane_keys=lane_keys,
            rated_models={"codex": ["gpt-6.2-astra"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            unrated_rows,
            [{"key": "gateway", "account": "acct-a1", "model": "gpt-5.4", "allowed": False, "why": "unknown"}],
        )

        # Conflicting False reasons (not_in_catalog vs not_served) on same (key, account, model) collapse why to 'unknown'.
        conflict_cat = keyallow.parse_groups_output(
            "  Group OpenAI   group/oai   smart   gw/openai/model-x (not served: OpenAI is off)\n"
        )
        conflict_rows = keyallow.evaluate_key_allow(
            [
                {"lane": "codex", "account": "acct-shared"},
                {"lane": "openai", "account": "acct-shared"},
            ],
            catalog=conflict_cat,
            lane_to_provider={"codex": "codex", "openai": "openai"},
            lane_keys={"codex": ("gateway",), "openai": ("gateway",)},
            rated_models={"codex": ["model-x"], "openai": ["model-x"]},
            gateway_prefix="gw",
        )
        self.assertEqual(
            conflict_rows,
            [{"key": "gateway", "account": "acct-shared", "model": "model-x", "allowed": False, "why": "unknown"}],
        )


class TestKeyAllowReadingsAndRouteIntegration(unittest.TestCase):
    """End-to-end integration with workro.readings.snapshot and workro.route.route (no edits to either)."""

    def _make_route_config(self):
        lanes_cfg = json.loads((REPO_ROOT / "config" / "lanes.json").read_text(encoding="utf-8"))
        fixtures = {lane["id"]: lane for lane in SAMPLE_LANES_CFG["lanes"]}
        lanes_cfg["lanes"].extend([
            dict(fixtures["codex-local"], priority=3),
            dict(fixtures["claude-local"], id="agy-claude", account_lane="agy", priority=1),
            dict(fixtures["claude-local"]),
        ])
        for lane in lanes_cfg["lanes"]:
            if lane["status"] == "entry_present_unprobed":
                lane["status"] = "live"
        routing_cfg = json.loads((REPO_ROOT / "config" / "routing.json").read_text(encoding="utf-8"))
        routing_cfg["group_members"] = {
            "openai": ["acct-c1", "acct-c2"],
            "xai": ["acct-g1"],
            "google": ["acct-a1"],
            "anthropic": ["acct-d1"],
            "cursor": ["acct-k1"],
        }
        legacy = {"repos": {"example/repo": {"local_only": True}}}
        repo_policy = {
            "version": 1,
            "repos": {"example/repo": {"local_only": True}},
            "legacy_policy": legacy,
        }
        repo_policy["sha256"] = policy_digest(repo_policy)
        limits_cfg = json.loads((REPO_ROOT / "config" / "limits.json").read_text(encoding="utf-8"))
        return {
            "lanes": lanes_cfg,
            "routing": routing_cfg,
            "repo_policy": repo_policy,
            "limits": limits_cfg,
        }

    def test_integration_readings_snapshot_and_route_end_to_end(self):
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        now_iso = "2026-12-09T17:48:00Z"
        cap_out = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                     状态     重置/恢复      来源\n"
            "codex    acct-c1   5 hours 100% · 7 days 25%        可用     12-09T22:47Z 实测/remote\n"
            "codex    acct-c2   5 hours 100% · 7 days 60%        可用     12-09T22:47Z 实测/remote\n"
            "grok     acct-g1   5 hours 90% · 7 days 80%         可用     12-11T04:27Z 实测/remote\n"
            "claude   acct-d1   5 hours 90% · 7 days 80%         可用     -            实测/claude\n"
        )
        orca_empty = json.dumps({"ok": True, "result": {"workers": []}})
        ps_comm = "  201 S claude\n"
        ps_args = "  201 claude -p one\n"
        gw_out = _fixture_text("groups_route_integration.txt")

        def unified_runner(argv, timeout=None, env=None):
            cmd_str = " ".join(argv)
            if "capacity.sh" in cmd_str:
                return 0, cap_out
            if "worker-list" in argv:
                return 0, orca_empty
            if argv and argv[0] == "ps":
                return 0, (ps_comm if "stat=,comm=" in cmd_str else ps_args)
            if argv == ["/opt/workro-example/bin/gw", "groups"]:
                return 0, gw_out
            raise AssertionError(f"Unexpected command: {argv!r}")

        cfg = self._make_route_config()
        route_readings_map = {
            "lanes": {
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "grok": {"group": "xai", "required_windows": ["5h", "7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        }
        cfg["readings_map"] = route_readings_map
        node = {
            "id": "n-w2-4-review",
            "type": "review",
            "risk": "normal",
            "repo": "example/repo",
            "stages": [{"name": "review"}],
            "data": {"repo_class": "normal", "task_local_only": True, "no_model_read": []},
            "writer": {
                "actual_family": "google",
                "verified": True,
                "verified_by": "ledger",
                "status": "verified",
            },
        }

        with config_test_dir() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            cap_script = cfg_dir / "capacity.sh"
            cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cap_script.chmod(0o755)
            _write_config_dir(
                cfg_dir,
                config_doc=_fixture_text("config.example.json"),
                map_doc=_fixture_text("keyallow-map.example.json"),
            )
            readings_map_path = cfg_dir / "readings-map.json"
            readings_map_path.write_text(
                json.dumps({
                    key: value for key, value in route_readings_map.items() if key != "valid"
                }),
                encoding="utf-8",
            )

            limits_path = cfg_dir / "limits.json"
            limits_path.write_text(
                json.dumps({
                    "freshness_s": {"value": 600},
                    "local_workers": {"value": [2, 3]},
                    "external_procs": {"value": 12},
                }),
                encoding="utf-8",
            )
            snap_default = readings.snapshot(
                limits_path=limits_path,
                now=now,
                capacity_script=str(cap_script),
                run_cmd=unified_runner,
                readings_map_path=readings_map_path,
            )
            res_default = workro_route.route(node, cfg, snap_default, now_iso)
            self.assertEqual(res_default["reason"], "no_legal_candidate")
            self.assertIn("key_not_allowed", {e["reason"] for e in res_default["excluded"]})

            provider = keyallow.make_key_allow_provider(
                lanes_cfg=cfg["lanes"],
                routing_cfg=cfg["routing"],
                config_dir=cfg_dir,
                runner=unified_runner,
            )
            snap_with_keyallow = readings.snapshot(
                limits_path=limits_path,
                now=now,
                capacity_script=str(cap_script),
                run_cmd=unified_runner,
                readings_map_path=readings_map_path,
                key_allow_provider=provider,
            )
            res_ok = workro_route.route(node, cfg, snap_with_keyallow, now_iso)
            self.assertEqual(res_ok["agent"], "codex")
            self.assertEqual(res_ok["model"], "gpt-6.2-sol")
            self.assertEqual(res_ok["account"], "acct-c2")
            self.assertEqual(res_ok["placement"], "local")
            self.assertIn(
                {"cand": "claude-local/claude-fable-5-2/acct-d1", "reason": "model_not_in_catalog"},
                res_ok["excluded"],
            )

            stale_now = datetime(2026, 12, 9, 18, 5, 0, tzinfo=timezone.utc)
            snap_stale = readings.snapshot(
                limits_path=limits_path,
                now=stale_now,
                capacity_script=str(cap_script),
                run_cmd=unified_runner,
                readings_map_path=readings_map_path,
                key_allow_provider=provider,
            )
            self.assertTrue(all(ka["allowed"] is None for ka in snap_stale["key_allow"]))
            res_stale = workro_route.route(node, cfg, snap_stale, "2026-12-09T18:05:00Z")
            self.assertEqual(res_stale["reason"], "no_legal_candidate")

    def test_integration_duplicate_agy_account_rows_deduplicated_for_route(self):
        """Two AGY group rows sharing acct-p produce one key_allow row per (key, account, model)."""
        cfg = self._make_route_config()
        rated = keyallow.rated_models_from_config(cfg["routing"], cfg["lanes"])
        self.assertIsNotNone(rated)
        assert rated is not None
        self.assertEqual(rated["agy"], ("gemini-4-neon", "claude-fable-5-2"))

        catalog = keyallow.parse_groups_output(_fixture_text("groups_route_integration.txt"))
        lane_keys = keyallow.extract_lane_keys(cfg["lanes"])
        rows = keyallow.evaluate_key_allow(
            [
                {"lane": "agy", "account": "acct-p", "group": "Gemini Models"},
                {"lane": "agy", "account": "acct-p", "group": "Claude and GPT models"},
            ],
            catalog=catalog,
            lane_to_provider={"agy": "agy-cli"},
            lane_keys=lane_keys,
            rated_models=rated,
            gateway_prefix="gw",
        )
        self.assertEqual(
            rows,
            [
                {"key": "gateway", "account": "acct-p", "model": "gemini-4-neon", "allowed": True, "why": "served"},
                {"key": "gateway", "account": "acct-p", "model": "claude-fable-5-2", "allowed": False, "why": "not_in_catalog"},
            ],
        )

    def test_integration_codex_not_in_catalog_and_not_served_fallback_to_served_model(self):
        """End-to-end: codex missing member -> model_not_in_catalog; not served -> key_not_allowed; served model selected."""
        now = datetime(2026, 12, 9, 17, 48, 0, tzinfo=timezone.utc)
        now_iso = "2026-12-09T17:48:00Z"
        cap_out = (
            "实时余量（阈值 10%，生成于 2026-12-09T17:47:29Z）\n"
            "通道       账户      关键窗口剩余                     状态     重置/恢复      来源\n"
            "codex    acct-c1   5 hours 100% · 7 days 60%        可用     12-09T22:47Z 实测/remote\n"
        )
        orca_empty = json.dumps({"ok": True, "result": {"workers": []}})
        ps_comm = "  201 S claude\n"
        ps_args = "  201 claude -p one\n"
        # Catalog has NO gw/codex/gpt-6.2-astra (only gw/openai/gpt-6.2-astra),
        # marks gw/codex/gpt-5.2 as not served, and serves gw/codex/gpt-5.4.
        gw_out = (
            "  Group Astra   group/astra   order · stays turn   gw/openai/gpt-6.2-astra:high\n"
            "  Group Codex   group/codex   order · stays turn   gw/codex/gpt-5.2 (not served: Codex is off) → gw/codex/gpt-5.4:high\n"
        )

        def unified_runner(argv, timeout=None, env=None):
            cmd_str = " ".join(argv)
            if "capacity.sh" in cmd_str:
                return 0, cap_out
            if "worker-list" in argv:
                return 0, orca_empty
            if argv and argv[0] == "ps":
                return 0, (ps_comm if "stat=,comm=" in cmd_str else ps_args)
            if argv == ["/opt/workro-example/bin/gw", "groups"]:
                return 0, gw_out
            raise AssertionError(f"Unexpected command: {argv!r}")

        cfg = self._make_route_config()
        cfg["routing"]["ratings"] = [
            {
                "id": "review-codex-astra",
                "source": "owner line",
                "task_type": "review",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-6.2-astra",
                "effort": "high",
                "priority": 0,
            },
            {
                "id": "review-codex-off",
                "source": "owner line",
                "task_type": "review",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.2",
                "effort": "high",
                "priority": 1,
            },
            {
                "id": "review-codex-served",
                "source": "owner line",
                "task_type": "review",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.4",
                "effort": "high",
                "priority": 2,
            },
        ]
        cfg["routing"]["group_members"] = {"openai": ["acct-c1"]}
        route_readings_map = {
            "lanes": {"codex": {"group": "openai", "required_windows": ["5h", "7d"]}},
            "providers": {},
            "valid": True,
        }
        cfg["readings_map"] = route_readings_map
        node = {
            "id": "n-codex-catalog-split",
            "type": "review",
            "risk": "normal",
            "repo": "example/repo",
            "stages": [{"name": "review"}],
            "data": {"repo_class": "normal", "task_local_only": True, "no_model_read": []},
            "writer": {
                "actual_family": "google",
                "verified": True,
                "verified_by": "ledger",
                "status": "verified",
            },
        }

        with config_test_dir() as raw_tmp:
            cfg_dir = Path(os.path.realpath(raw_tmp))
            cap_script = cfg_dir / "capacity.sh"
            cap_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            cap_script.chmod(0o755)
            _write_config_dir(
                cfg_dir,
                config_doc=_fixture_text("config.example.json"),
                map_doc={"lanes": {"codex": "codex", "openai": "openai"}},
            )
            readings_map_path = cfg_dir / "readings-map.json"
            readings_map_path.write_text(
                json.dumps({"lanes": route_readings_map["lanes"], "providers": {}}),
                encoding="utf-8",
            )
            limits_path = cfg_dir / "limits.json"
            limits_path.write_text(
                json.dumps({
                    "freshness_s": {"value": 600},
                    "local_workers": {"value": [2, 3]},
                    "external_procs": {"value": 12},
                }),
                encoding="utf-8",
            )
            provider = keyallow.make_key_allow_provider(
                lanes_cfg=cfg["lanes"],
                routing_cfg=cfg["routing"],
                config_dir=cfg_dir,
                runner=unified_runner,
            )
            snap = readings.snapshot(
                limits_path=limits_path,
                now=now,
                capacity_script=str(cap_script),
                run_cmd=unified_runner,
                readings_map_path=readings_map_path,
                key_allow_provider=provider,
            )
            by_model = {ka["model"]: (ka["allowed"], ka["why"]) for ka in snap["key_allow"]}
            self.assertEqual(
                by_model,
                {
                    "gpt-6.2-astra": (False, "not_in_catalog"),
                    "gpt-5.2": (False, "not_served"),
                    "gpt-5.4": (True, "served"),
                },
            )
            res = workro_route.route(node, cfg, snap, now_iso)
            self.assertEqual(res["agent"], "codex")
            self.assertEqual(res["model"], "gpt-5.4")
            self.assertEqual(res["account"], "acct-c1")
            self.assertIn(
                {"cand": "codex-local/gpt-6.2-astra/acct-c1", "reason": "model_not_in_catalog"},
                res["excluded"],
            )
            self.assertIn(
                {"cand": "codex-local/gpt-5.2/acct-c1", "reason": "key_not_allowed"},
                res["excluded"],
            )


class TestTrustedOAuthLaneKeys(unittest.TestCase):
    """Trusted local OAuth codex lanes are omitted from gateway keys; invalid OAuth rows fail closed."""

    def _lane(self, lane_id, *, agent="codex", account_lane="codex", placement="local", key="oauth", status="live"):
        return {
            "id": lane_id,
            "agent": agent,
            "account_lane": account_lane,
            "placement": placement,
            "priority": 1,
            "key": key,
            "status": status,
            "entry": "orca orchestration worker-start" if status != "forbidden" else None,
            "submit_point": "dispatch accepted" if status != "forbidden" else None,
            "reject_codes": [17] if status != "forbidden" else None,
            "probe": "fixture probe" if status != "forbidden" else None,
        }

    def test_extract_lane_keys_omits_trusted_local_oauth_and_keeps_gateway_and_direct(self):
        lanes_cfg = {
            "lanes": [
                self._lane("codex-oauth-local", agent="codex", account_lane="codex", placement="local", key="oauth"),
                self._lane("codex-oauth-cloud", agent="codex", account_lane="codex", placement="codex_cloud", key="oauth"),
                self._lane("codex-oauth-remote", agent="codex", account_lane="codex", placement="remote-a", key="oauth"),
                self._lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", key="gateway"),
                self._lane("claude-direct", agent="claude", account_lane="claude", placement="local", key="direct"),
            ]
        }
        extracted = keyallow.extract_lane_keys(lanes_cfg)
        self.assertEqual(extracted, {"codex": ("gateway",), "claude": ("direct",)})

        only_oauth = {"lanes": [self._lane("codex-oauth-local")]}
        self.assertEqual(keyallow.extract_lane_keys(only_oauth), {})

        only_cloud_oauth = {"lanes": [self._lane("codex-oauth-cloud", placement="codex_cloud")]}
        self.assertEqual(keyallow.extract_lane_keys(only_cloud_oauth), {})

        only_remote_oauth = {"lanes": [self._lane("codex-oauth-remote", placement="remote-a")]}
        self.assertEqual(keyallow.extract_lane_keys(only_remote_oauth), {})

    def test_extract_lane_keys_fails_closed_on_illegal_non_forbidden_oauth_row(self):
        illegal_cases = (
            ("wrong_agent", self._lane("claude-oauth", agent="claude", account_lane="claude", placement="local", key="oauth")),
            ("wrong_agent_codex_cloud", self._lane("claude-oauth-cc", agent="claude", account_lane="claude", placement="codex_cloud", key="oauth")),
            ("wrong_agent_remote_a", self._lane("claude-oauth-ra", agent="claude", account_lane="claude", placement="remote-a", key="oauth")),
            ("vm_placement", self._lane("codex-oauth-vm", agent="codex", account_lane="codex", placement="vm_pro", key="oauth")),
            ("vm_free_placement", self._lane("codex-oauth-vmfree", agent="codex", account_lane="codex", placement="vm_free", key="oauth")),
            ("claude_cloud_placement", self._lane("codex-oauth-ccloud", agent="codex", account_lane="codex", placement="claude_cloud", key="oauth")),
            ("cursor_cloud_placement", self._lane("codex-oauth-cursor", agent="codex", account_lane="codex", placement="cursor_cloud", key="oauth")),
            ("agy_cloud_placement", self._lane("codex-oauth-agy", agent="codex", account_lane="codex", placement="agy_cloud", key="oauth")),
            ("agy_native_cloud_placement", self._lane("codex-oauth-agyn", agent="codex", account_lane="codex", placement="agy_native_cloud", key="oauth")),
            ("missing_placement", {k: v for k, v in self._lane("codex-oauth-no-place").items() if k != "placement"}),
        )
        for label, bad_lane in illegal_cases:
            with self.subTest(case=label):
                lanes_cfg = {
                    "lanes": [
                        self._lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", key="gateway"),
                        bad_lane,
                    ]
                }
                self.assertIsNone(keyallow.extract_lane_keys(lanes_cfg))

    def test_extract_lane_keys_skips_forbidden_oauth_row(self):
        lanes_cfg = {
            "lanes": [
                self._lane("codex-remote", agent="codex", account_lane="codex", placement="remote-a", key="gateway"),
                self._lane("forbidden-oauth-remote", agent="claude", account_lane="claude", placement="remote-a", key="oauth", status="forbidden"),
            ]
        }
        self.assertEqual(keyallow.extract_lane_keys(lanes_cfg), {"codex": ("gateway",)})


class TestKeyAllowPublicRepoHygiene(unittest.TestCase):
    """Ensure all W2-4 owned files satisfy public-repo boundary checks."""

    def test_owned_files_contain_only_synthetic_placeholders(self):
        from tests.test_boundary import (
            check_email_addresses,
            check_secret_shapes,
            check_stdlib_only_imports,
            check_tailnet_hostnames,
            check_users_paths,
            PYTHON_39_STDLIB_MODULES,
        )

        owned = [
            Path("src/workro/keyallow.py"),
            Path("tests/test_keyallow.py"),
            *(p.relative_to(REPO_ROOT) for p in sorted(FIXTURES_DIR.rglob("*")) if p.is_file()),
        ]
        self.assertGreaterEqual(len(owned), 5)
        self.assertEqual([], check_secret_shapes(REPO_ROOT, files=owned))
        self.assertEqual([], check_email_addresses(REPO_ROOT, files=owned))
        self.assertEqual([], check_tailnet_hostnames(REPO_ROOT, files=owned))
        self.assertEqual([], check_users_paths(REPO_ROOT, files=owned))
        self.assertEqual([], check_stdlib_only_imports(REPO_ROOT, stdlib_modules=PYTHON_39_STDLIB_MODULES))


if __name__ == "__main__":
    unittest.main()
