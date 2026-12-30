"""Regression tests for Item 578 (T5): live-board staging of legacy repo policy and advisory catalog_parse_failed."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, Optional
import unittest

from tests import config_test_dir
from workro import policy

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "config"
WORKRO_BIN = REPO_ROOT / "bin" / "workro"
STORE_PATH = REPO_ROOT / "scripts" / "live-board" / "routing_config_store.py"
_FROZEN_CLOCK = 1_700_000_000.0
_LAUNCH_MODEL = "composer-2.5-high"


def _load_store_module():
    spec = importlib.util.spec_from_file_location("live_board_routing_config_store_i578", STORE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load_store_module()
RoutingConfigError = store_mod.RoutingConfigError


def _write_private(path: Path, data: Any, mode: int = 0o600) -> None:
    if isinstance(data, bytes):
        raw = data
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(raw)
    path.chmod(mode)


def _stub(path: Path, body: str, mode: int = 0o755) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(mode)
    return path


def _sealed_repo_policy(
    repos: Dict[str, Any],
    *,
    legacy_policy_path: Optional[str] = None,
) -> Dict[str, Any]:
    doc: Dict[str, Any] = {"version": 1, "repos": repos}
    if legacy_policy_path is not None:
        doc["legacy_policy_path"] = legacy_policy_path
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _fixture_docs():
    """Committed neutral examples with rated lanes live and grok-vm left stopped for real doctor."""
    routing = json.loads((EXAMPLES / "routing.json").read_text(encoding="utf-8"))
    lanes = json.loads((EXAMPLES / "lanes.json").read_text(encoding="utf-8"))
    limits = json.loads((EXAMPLES / "limits.json").read_text(encoding="utf-8"))
    for lane in lanes["lanes"]:
        if lane["id"] == "claude-cloud" or (
            lane["status"] == "entry_present_unprobed" and lane["id"] not in ("instabox-vm", "grok-vm")
        ):
            lane["status"] = "live"
    for rating in routing["ratings"]:
        if rating["id"] == "implement-cursor":
            rating["launch_model"] = _LAUNCH_MODEL
    return routing, lanes, limits


class LiveBoardStageRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.cfg_dir.chmod(0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(mode=0o755)

        self.routing, self.lanes, self.limits = _fixture_docs()
        _write_private(self.cfg_dir / "routing.json", self.routing)
        _write_private(self.cfg_dir / "lanes.json", self.lanes)
        _write_private(self.cfg_dir / "limits.json", self.limits)

    def _make_store(self, *, workro_bin: Path = WORKRO_BIN) -> Any:
        return store_mod.RoutingConfigStore(
            self.cfg_dir,
            workro_bin=workro_bin,
            workro_src=REPO_ROOT / "src",
            catalog_file=REPO_ROOT / "catalog" / "model-info.json",
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            clock=lambda: _FROZEN_CLOCK,
        )

    def _live(self, target: str) -> bytes:
        return (self.cfg_dir / store_mod.TARGET_FILES[target]).read_bytes()

    def _etag(self, target: str) -> str:
        return '"' + hashlib.sha256(self._live(target)).hexdigest() + '"'

    def _bumped_routing(self, step: int = 1) -> Dict[str, Any]:
        doc = copy.deepcopy(self.routing)
        doc["ratings"][0]["priority"] += step
        return doc

    def _lanes_with(self, lane_id: str, **fields: Any) -> Dict[str, Any]:
        doc = copy.deepcopy(self.lanes)
        for lane in doc["lanes"]:
            if lane["id"] == lane_id:
                lane.update(fields)
        return doc

    # ------------------------------------------------------------------
    # Test A: legacy-repo-policy.json and sibling legacy policy staging
    # ------------------------------------------------------------------

    def test_a_stage_two_stages_legacy_repo_policy_and_allows_real_doctor_save(self) -> None:
        self.assertIn("legacy-repo-policy.json", store_mod.STAGE_COPY_ALLOWLIST)
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="legacy-repo-policy.json",
            ),
        )
        _write_private(
            self.cfg_dir / "legacy-repo-policy.json",
            {"repos": {"example/app-a": {"local_only": False, "repo_class": "normal"}}},
        )

        store = self._make_store(workro_bin=WORKRO_BIN)
        routing_res = store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertTrue(routing_res["ok"])
        self.assertEqual(routing_res["revision"], 2)

        lanes_res = store.save(
            "lanes",
            self._lanes_with("agy-remote", status="stopped"),
            if_match=self._etag("lanes"),
        )
        self.assertTrue(lanes_res["ok"])
        self.assertEqual(lanes_res["revision"], 2)

    def test_a_stage_two_stages_validated_sibling_legacy_policy_from_repo_and_config(self) -> None:
        # Referenced via repo-policy.json legacy_policy_path (sibling .json outside fixed allowlist)
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="legacy-policy.json",
            ),
        )
        _write_private(
            self.cfg_dir / "legacy-policy.json",
            {"repos": {"example/app-a": {"local_only": False, "repo_class": "normal"}}},
        )
        store = self._make_store(workro_bin=WORKRO_BIN)
        res1 = store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["revision"], 2)

        # Referenced via config.json legacy_repo_policy_path
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy({"example/app-a": {"local_only": False, "repo_class": "normal"}}),
        )
        _write_private(
            self.cfg_dir / "config.json",
            {"legacy_repo_policy_path": "legacy-policy.json", "note": "NOT-STAGED"},
        )
        res2 = store.save("routing", self._bumped_routing(2), if_match=self._etag("routing"))
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["revision"], 3)

    # ------------------------------------------------------------------
    # Test B: missing, corrupt, traversal, symlink, or secret legacy ref
    # ------------------------------------------------------------------

    def test_b_missing_or_corrupt_legacy_repo_policy_still_rejected(self) -> None:
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="legacy-repo-policy.json",
            ),
        )
        store = self._make_store(workro_bin=WORKRO_BIN)
        before = self._live("routing")

        # Missing legacy-repo-policy.json -> repo_policy_invalid
        with self.assertRaises(RoutingConfigError) as missing_exc:
            store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertEqual(missing_exc.exception.http_status, 422)
        self.assertEqual(missing_exc.exception.code, "doctor_rejected")
        self.assertEqual(missing_exc.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertEqual(self._live("routing"), before)

        # Corrupt JSON in legacy-repo-policy.json -> repo_policy_invalid
        _write_private(self.cfg_dir / "legacy-repo-policy.json", "{corrupt-json")
        with self.assertRaises(RoutingConfigError) as corrupt_exc:
            store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertEqual(corrupt_exc.exception.http_status, 422)
        self.assertEqual(corrupt_exc.exception.code, "doctor_rejected")
        self.assertEqual(corrupt_exc.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertEqual(self._live("routing"), before)

        # Invalid schema in legacy-repo-policy.json -> repo_policy_invalid
        _write_private(self.cfg_dir / "legacy-repo-policy.json", {"unexpected_key": True})
        with self.assertRaises(RoutingConfigError) as schema_exc:
            store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertEqual(schema_exc.exception.http_status, 422)
        self.assertEqual(schema_exc.exception.code, "doctor_rejected")
        self.assertEqual(schema_exc.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertEqual(self._live("routing"), before)

        # Corrupt sibling legacy file outside allowlist -> still rejected fail-closed
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="alt-legacy.json",
            ),
        )
        _write_private(self.cfg_dir / "alt-legacy.json", "{corrupt-json")
        with self.assertRaises(RoutingConfigError) as alt_exc:
            store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertEqual(alt_exc.exception.http_status, 422)
        self.assertEqual(alt_exc.exception.code, "doctor_rejected")
        self.assertEqual(alt_exc.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertEqual(self._live("routing"), before)

    def test_b_traversal_symlink_and_secret_files_never_staged(self) -> None:
        outside = self.root / "outside-legacy.json"
        _write_private(outside, {"repos": {"example/app-a": {"local_only": False, "repo_class": "normal"}}})
        before = self._live("routing")
        store = self._make_store(workro_bin=WORKRO_BIN)

        # Traversal path must never escape config_dir
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="../outside-legacy.json",
            ),
        )
        with self.assertRaises(RoutingConfigError) as trav_exc:
            store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertEqual(trav_exc.exception.code, "doctor_rejected")
        self.assertEqual(trav_exc.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertEqual(self._live("routing"), before)

        # Non-legacy JSON (e.g. credentials.json) must NEVER be copied to stage
        record = self.root / "stage-files.txt"
        spy_doctor = _stub(
            self.bin_dir / "spy-doctor",
            'ls -a "$WORKRO_CONFIG_DIR" > "' + str(record) + '"\n'
            'PYTHONPATH="' + str(REPO_ROOT / "src") + '" exec "' + sys.executable
            + '" -B -m workro.cli doctor\n',
        )
        _write_private(self.cfg_dir / "credentials.json", {"secret_value": "synthetic-do-not-stage"})
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="credentials.json",
            ),
        )
        with self.assertRaises(RoutingConfigError) as cred_exc:
            self._make_store(workro_bin=spy_doctor).save(
                "routing", self._bumped_routing(1), if_match=self._etag("routing")
            )
        self.assertEqual(cred_exc.exception.code, "doctor_rejected")
        self.assertEqual(cred_exc.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertNotIn("credentials.json", record.read_text(encoding="utf-8").split())

        # Symlink legacy policy file must NEVER be followed
        (self.cfg_dir / "legacy-link.json").symlink_to(outside)
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="legacy-link.json",
            ),
        )
        with self.assertRaises(RoutingConfigError) as link_exc:
            store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertEqual((link_exc.exception.http_status, link_exc.exception.code), (400, "symlink_rejected"))
        self.assertEqual(self._live("routing"), before)

    # ------------------------------------------------------------------
    # Test C: catalog_parse_failed is non-blocking advisory; real errors block
    # ------------------------------------------------------------------

    def test_c_real_doctor_catalog_parse_failed_is_advisory_not_blocking(self) -> None:
        # Configure gateway_cmd + gateway_prefix in config.json and run REAL doctor.run_doctor
        # with check_gateway=True and a degraded gateway runner that produces empty/unparsable output.
        _write_private(
            self.cfg_dir / "config.json",
            {"gateway_cmd": "/bin/true", "gateway_prefix": "gw"},
        )
        degraded_doctor_code = (
            "import json, sys; "
            "from workro import doctor; "
            "report = doctor.run_doctor(check_gateway=True, gateway_runner=lambda *a, **k: (0, '')); "
            "assert report['ok'] is False and any("
            "f['check'] == 'catalog_parse_failed' and f['severity'] == 'error' for f in report['findings']), report; "
            "print(json.dumps(report)); "
            "sys.exit(0 if report['ok'] else 1)"
        )
        degraded_doctor = _stub(
            self.bin_dir / "workro-degraded-gw",
            'PYTHONPATH="' + str(REPO_ROOT / "src") + '" exec "' + sys.executable
            + '" -B -c "' + degraded_doctor_code + '"\n',
        )

        store = self._make_store(workro_bin=degraded_doctor)
        routing_res = store.save("routing", self._bumped_routing(1), if_match=self._etag("routing"))
        self.assertTrue(routing_res["ok"])
        self.assertEqual(routing_res["revision"], 2)
        self.assertIn({"check": "catalog_parse_failed", "severity": "warn"}, routing_res["warnings"])

        # Operators can still stop a broken lane while the external gateway is degraded
        lanes_res = store.save(
            "lanes",
            self._lanes_with("agy-remote", status="stopped"),
            if_match=self._etag("lanes"),
        )
        self.assertTrue(lanes_res["ok"])
        self.assertEqual(lanes_res["revision"], 2)
        self.assertIn({"check": "catalog_parse_failed", "severity": "warn"}, lanes_res["warnings"])

    def test_c_real_error_alongside_catalog_parse_failed_still_blocks(self) -> None:
        # Combine degraded gateway (catalog_parse_failed) with a genuinely broken repo-policy.json
        _write_private(
            self.cfg_dir / "config.json",
            {"gateway_cmd": "/bin/true", "gateway_prefix": "gw"},
        )
        _write_private(
            self.cfg_dir / "repo-policy.json",
            _sealed_repo_policy(
                {"example/app-a": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="missing-legacy.json",
            ),
        )
        degraded_doctor_code = (
            "import json, sys; "
            "from workro import doctor; "
            "report = doctor.run_doctor(check_gateway=True, gateway_runner=lambda *a, **k: (0, '')); "
            "assert any(f['check'] == 'catalog_parse_failed' and f['severity'] == 'error' for f in report['findings']); "
            "assert any(f['check'] == 'repo_policy_invalid' and f['severity'] == 'error' for f in report['findings']); "
            "print(json.dumps(report)); "
            "sys.exit(0 if report['ok'] else 1)"
        )
        degraded_doctor = _stub(
            self.bin_dir / "workro-degraded-with-err",
            'PYTHONPATH="' + str(REPO_ROOT / "src") + '" exec "' + sys.executable
            + '" -B -c "' + degraded_doctor_code + '"\n',
        )

        before = self._live("routing")
        with self.assertRaises(RoutingConfigError) as caught:
            self._make_store(workro_bin=degraded_doctor).save(
                "routing", self._bumped_routing(1), if_match=self._etag("routing")
            )
        self.assertEqual(caught.exception.http_status, 422)
        self.assertEqual(caught.exception.code, "doctor_rejected")
        self.assertEqual(caught.exception.details, {"reason": "findings", "checks": ["repo_policy_invalid"]})
        self.assertEqual(self._live("routing"), before)

        # Synthetic check: routing_config_invalid alongside catalog_parse_failed also blocks
        mixed_stub = _stub(
            self.bin_dir / "workro-mixed",
            'printf \'{"ok": false, "findings": ['
            '{"check": "catalog_parse_failed", "severity": "error", "detail": "degraded"}, '
            '{"check": "routing_config_invalid", "severity": "error", "detail": "bad"}'
            ']}\'\nexit 1\n',
        )
        with self.assertRaises(RoutingConfigError) as mixed_exc:
            self._make_store(workro_bin=mixed_stub).save(
                "routing", self._bumped_routing(1), if_match=self._etag("routing")
            )
        self.assertEqual(mixed_exc.exception.code, "doctor_rejected")
        self.assertEqual(mixed_exc.exception.details, {"reason": "findings", "checks": ["routing_config_invalid"]})
        self.assertEqual(self._live("routing"), before)

    def test_c_catalog_parse_failed_edge_cases_stay_fail_closed_and_clean_response_unchanged(self) -> None:
        # Clean doctor run must not add a warnings key (preserves exact save response schema)
        clean_stub = _stub(self.bin_dir / "workro-clean", 'printf \'{"ok": true, "findings": []}\'\n')
        clean_res = self._make_store(workro_bin=clean_stub).save(
            "routing", self._bumped_routing(1), if_match=self._etag("routing")
        )
        self.assertTrue(clean_res["ok"])
        self.assertNotIn("warnings", clean_res)

        # Fail-closed negative variants must still trigger doctor_rejected
        bad_variants = (
            ("ok_false_empty_findings", 'printf \'{"ok": false, "findings": []}\'\nexit 1\n'),
            (
                "ok_false_warn_only",
                'printf \'{"ok": false, "findings": [{"check": "live_lane_banned", "severity": "warn", "detail": "x"}]}\'\nexit 1\n',
            ),
            (
                "advisory_with_rc_2",
                'printf \'{"ok": false, "findings": [{"check": "catalog_parse_failed", "severity": "error", "detail": "x"}]}\'\nexit 2\n',
            ),
            (
                "advisory_missing_severity",
                'printf \'{"ok": true, "findings": [{"check": "catalog_parse_failed", "detail": "x"}]}\'\n',
            ),
            (
                "advisory_ok_false_rc_0",
                'printf \'{"ok": false, "findings": [{"check": "catalog_parse_failed", "severity": "error", "detail": "x"}]}\'\nexit 0\n',
            ),
        )
        before = self._live("routing")
        for label, body in bad_variants:
            with self.subTest(variant=label):
                bad_stub = _stub(self.bin_dir / f"workro-{label}", body)
                with self.assertRaises(RoutingConfigError) as caught:
                    self._make_store(workro_bin=bad_stub).save(
                        "routing", self._bumped_routing(2), if_match=self._etag("routing")
                    )
                self.assertEqual((caught.exception.http_status, caught.exception.code), (422, "doctor_rejected"))
                self.assertEqual(self._live("routing"), before)


if __name__ == "__main__":
    unittest.main()
