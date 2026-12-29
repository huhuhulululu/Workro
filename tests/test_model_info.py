"""Validation tests for the public model capability catalogue and its docs."""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import unittest
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from tests._helpers_route import ROUTE_NOW, account, build_env, lane, node_data, rating, verified_writer
from workro.policy import load_catalog_models
from workro.route import ALLOWED_RISKS, route
from workro.schema import unique_object


REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "catalog" / "model-info.json"
DOCS_PATH = REPO_ROOT / "docs" / "model-info.md"

MAX_DOCS_LINES = 200


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()

ALLOWED_STATUSES = frozenset({"current", "deprecated", "unlisted"})
ALLOWED_TASK_KINDS = frozenset(
    {
        "block_impl",
        "bounded_fix",
        "diagnose",
        "host_accept",
        "implement",
        "merge",
        "replay",
        "review",
        "review_std",
    }
)
REQUIRED_ENTRY_KEYS = frozenset(
    {
        "family",
        "vendor",
        "model",
        "effort",
        "positioning",
        "best_for",
        "avoid_for",
        "evidence",
        "gaps",
        "status",
    }
)
REQUIRED_EVIDENCE_KEYS = frozenset({"benchmark", "metric", "value", "url", "checked"})
FORBIDDEN_KEY_RE = re.compile(
    r"(?:score|success[_-]?rate|pass[_-]?rate|measured)",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_non_empty_str(value: Any) -> bool:
    return type(value) is str and bool(value.strip())


def _find_forbidden_keys_outside_evidence(
    node: Any,
    *,
    path: str,
    skip_evidence_key: bool = False,
) -> List[str]:
    errors: List[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            key_path = f"{path}.{key}"
            if isinstance(key, str) and FORBIDDEN_KEY_RE.search(key):
                errors.append(f"{key_path}: forbidden self-scoring key outside evidence")
            if skip_evidence_key and key == "evidence":
                continue
            if isinstance(value, (dict, list)):
                errors.extend(
                    _find_forbidden_keys_outside_evidence(
                        value,
                        path=key_path,
                        skip_evidence_key=False,
                    )
                )
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            if isinstance(item, (dict, list)):
                errors.extend(
                    _find_forbidden_keys_outside_evidence(
                        item,
                        path=f"{path}[{idx}]",
                        skip_evidence_key=False,
                    )
                )
    return errors


def _validate_task_list(
    value: Any,
    *,
    field: str,
    min_len: int,
    max_len: int,
    prefix: str,
) -> List[str]:
    if not isinstance(value, list):
        return [f"{prefix}.{field}: must be a list"]
    errors: List[str] = []
    if not (min_len <= len(value) <= max_len):
        errors.append(
            f"{prefix}.{field}: expected {min_len} to {max_len} items, got {len(value)}"
        )
    seen: Set[str] = set()
    for idx, kind in enumerate(value):
        if not _is_non_empty_str(kind):
            errors.append(f"{prefix}.{field}[{idx}]: must be a non-empty string")
            continue
        if kind not in ALLOWED_TASK_KINDS:
            errors.append(f"{prefix}.{field}[{idx}]: unknown task kind {kind!r}")
        if kind in seen:
            errors.append(f"{prefix}.{field}[{idx}]: duplicate task kind {kind!r}")
        seen.add(kind)
    return errors


def _validate_evidence_item(
    item: Any,
    *,
    prefix: str,
    max_checked_date: date,
) -> List[str]:
    if not isinstance(item, dict):
        return [f"{prefix}: evidence item must be an object"]
    errors: List[str] = []
    missing = sorted(REQUIRED_EVIDENCE_KEYS - set(item))
    if missing:
        errors.append(f"{prefix}: missing required evidence keys {missing}")
    if "benchmark" in item and not _is_non_empty_str(item["benchmark"]):
        errors.append(f"{prefix}.benchmark: must be a non-empty string")
    if "metric" in item and not _is_non_empty_str(item["metric"]):
        errors.append(f"{prefix}.metric: must be a non-empty string")
    if "value" in item:
        val = item["value"]
        if type(val) not in (int, float) or not math.isfinite(val):
            errors.append(f"{prefix}.value: must be a finite number")
    if "url" in item:
        url = item["url"]
        if not _is_non_empty_str(url):
            errors.append(f"{prefix}.url: must be a non-empty https URL")
        else:
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.netloc:
                errors.append(f"{prefix}.url: must be a valid https URL, got {url!r}")
    if "checked" in item:
        checked = item["checked"]
        if not _is_non_empty_str(checked) or not _ISO_DATE_RE.match(checked):
            errors.append(f"{prefix}.checked: must be YYYY-MM-DD, got {checked!r}")
        else:
            try:
                checked_date = date.fromisoformat(checked)
            except ValueError:
                errors.append(f"{prefix}.checked: invalid calendar date {checked!r}")
            else:
                if checked_date > max_checked_date:
                    errors.append(
                        f"{prefix}.checked: date {checked} is after {max_checked_date.isoformat()}"
                    )
    return errors


def validate_model_info_catalog(
    catalog_path: Path,
    *,
    max_checked_date: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """Load and validate a model-info JSON catalogue, raising ValueError on any violation."""
    effective_max_date = _utc_today() if max_checked_date is None else max_checked_date
    try:
        raw_text = catalog_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read catalogue {catalog_path}: {exc}") from exc

    try:
        data = json.loads(raw_text, object_pairs_hook=unique_object)
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {catalog_path}: {exc}") from exc

    if not isinstance(data, list) or not data:
        raise ValueError("catalogue must be a non-empty JSON list")

    errors: List[str] = []
    seen_pairs: Set[Tuple[str, str]] = set()

    for idx, entry in enumerate(data):
        prefix = f"entry[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{prefix}: must be a JSON object")
            continue

        errors.extend(
            _find_forbidden_keys_outside_evidence(
                entry,
                path=prefix,
                skip_evidence_key=True,
            )
        )

        missing = sorted(REQUIRED_ENTRY_KEYS - set(entry))
        if missing:
            errors.append(f"{prefix}: missing required keys {missing}")

        for str_field in ("family", "vendor", "model", "effort", "positioning"):
            if str_field in entry and not _is_non_empty_str(entry[str_field]):
                errors.append(f"{prefix}.{str_field}: must be a non-empty string")

        status = entry.get("status")
        if "status" in entry and status not in ALLOWED_STATUSES:
            errors.append(f"{prefix}.status: invalid status {status!r}")

        if "best_for" in entry:
            errors.extend(
                _validate_task_list(
                    entry["best_for"],
                    field="best_for",
                    min_len=1,
                    max_len=3,
                    prefix=prefix,
                )
            )
        if "avoid_for" in entry:
            errors.extend(
                _validate_task_list(
                    entry["avoid_for"],
                    field="avoid_for",
                    min_len=0,
                    max_len=2,
                    prefix=prefix,
                )
            )
        if isinstance(entry.get("best_for"), list) and isinstance(entry.get("avoid_for"), list):
            overlap = sorted(set(entry["best_for"]) & set(entry["avoid_for"]))
            if overlap:
                errors.append(f"{prefix}: best_for and avoid_for overlap on {overlap}")

        if "gaps" in entry:
            gaps = entry["gaps"]
            if not isinstance(gaps, list):
                errors.append(f"{prefix}.gaps: must be a list")
            else:
                for gap_idx, gap in enumerate(gaps):
                    if not _is_non_empty_str(gap):
                        errors.append(f"{prefix}.gaps[{gap_idx}]: must be a non-empty string")

        if "evidence" in entry:
            evidence = entry["evidence"]
            if not isinstance(evidence, list):
                errors.append(f"{prefix}.evidence: must be a list")
            else:
                for ev_idx, ev in enumerate(evidence):
                    errors.extend(
                        _validate_evidence_item(
                            ev,
                            prefix=f"{prefix}.evidence[{ev_idx}]",
                            max_checked_date=effective_max_date,
                        )
                    )

        if (
            isinstance(entry.get("evidence"), list)
            and len(entry["evidence"]) == 0
            and isinstance(entry.get("gaps"), list)
            and len(entry["gaps"]) == 0
        ):
            errors.append(f"{prefix}: entry with empty evidence must have non-empty gaps")

        model = entry.get("model")
        effort = entry.get("effort")
        if _is_non_empty_str(model) and _is_non_empty_str(effort):
            pair = (model, effort)
            if pair in seen_pairs:
                errors.append(f"{prefix}: duplicate (model, effort) pair {pair!r}")
            seen_pairs.add(pair)

    if errors:
        raise ValueError("; ".join(errors))
    return data


def validate_model_info_docs(
    docs_path: Path,
    *,
    max_lines: int = MAX_DOCS_LINES,
) -> str:
    """Validate docs/model-info.md path references and length."""
    try:
        text = docs_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read docs {docs_path}: {exc}") from exc

    errors: List[str] = []
    if "catalog/model-info.json" not in text:
        errors.append("docs must mention catalog/model-info.json")
    if "config/model-info.json" in text:
        errors.append("docs must not mention legacy config/model-info.json")
    line_count = len(text.splitlines())
    if line_count > max_lines:
        errors.append(f"docs must be at most {max_lines} lines, got {line_count}")

    if errors:
        raise ValueError("; ".join(errors))
    return text


class TestModelInfoCatalog(unittest.TestCase):
    """Positive checks for catalog/model-info.json and docs/model-info.md."""

    def test_catalog_valid_and_task_kinds_match_constant(self) -> None:
        entries = validate_model_info_catalog(CATALOG_PATH)
        self.assertGreater(len(entries), 0)
        observed_kinds: Set[str] = set()
        for entry in entries:
            observed_kinds.update(entry["best_for"])
            observed_kinds.update(entry["avoid_for"])
        self.assertEqual(observed_kinds, ALLOWED_TASK_KINDS)

    def test_catalog_rated_tasks_route_at_each_eligible_risk_tier(self) -> None:
        from workro.route import model_tier_from_catalog

        # These implement rows have tier M at the listed effort.
        below_high_risk_minimum = {
            ("claude-fable-5-2", "high"),
            ("claude-opus-5-5", "high"),
            ("composer-2.5", "high"),
            ("gemini-4-carbon", "medium"),
            ("gpt-6.2-sol", "medium"),
        }
        # High-risk diagnose enforces minimum tier M, excluding every S-tier catalog entry.
        below_high_risk_diagnose = {
            ("deepseek-v4.1-flash-sg", "high"),
            ("deepseek-v4.1-flash-sg", "medium"),
            ("grok-4.7", "xhigh"),
            ("grok-4.7", "high"),
            ("grok-4.6", "xhigh"),
            ("gpt-6.2-astra", "high"),
        }
        for entry in validate_model_info_catalog(CATALOG_PATH):
            model, effort, family = entry["model"], entry["effort"], entry["family"]
            source = f"catalog/model-info.json#{model}/{effort}"
            agent = "codex" if family == "openai" else "agent-a"
            is_deepseek = family == "deepseek"
            rating_extra = {"launch_model": "group/pool-deepseek-free"} if is_deepseek else {}
            ratings = [
                rating(
                    f"rating-{task_type}", task_type=task_type, agent=agent,
                    family=family, group=family, model=model, effort=effort, source=source,
                    **rating_extra,
                )
                for task_type in entry["best_for"]
            ]
            if is_deepseek:
                lane_row = lane(
                    "local-a",
                    agent=agent,
                    account_lane="deepseek",
                    key="gateway",
                    launch_model="group/pool-deepseek-free",
                )
                acct_row = account("acct-a1", lane="deepseek", family=family, group=family, paid=False)
                env_extra = {
                    "group_members": {"deepseek": ["acct-a1"]},
                    "key_allow": [{"key": "gateway", "account": "acct-a1", "model": model, "allowed": True}],
                }
            else:
                lane_row = lane("local-a", agent=agent)
                acct_row = account("acct-a1", lane=agent, family=family, group=family)
                env_extra = {}
            config, snapshot = build_env(
                ratings,
                [lane_row],
                [acct_row],
                **env_extra,
            )
            writer = verified_writer("google" if family == "openai" else "openai")
            # A scalar routing effort applies wherever the model meets the complexity minimum.
            for task_type in entry["best_for"]:
                if task_type == "diagnose":
                    tier = model_tier_from_catalog(model, effort=effort)
                    self.assertEqual(tier == "S", (model, effort) in below_high_risk_diagnose)
                for risk in sorted(ALLOWED_RISKS):
                    with self.subTest(model=model, effort=effort, task_type=task_type, risk=risk):
                        node = {
                            "id": "node-a", "type": task_type, "risk": risk, "stage": "work",
                            "repo": "org-a/repo-open", "writer": writer, "data": node_data(),
                            "owned_files": ["src/app.py"], "est_lines": 100,
                        }
                        result = route(node, config, snapshot, ROUTE_NOW, required_reviewer_families=1)
                        if task_type == "implement" and risk == "high" and (model, effort) in below_high_risk_minimum:
                            self.assertEqual(result["reason"], "no_legal_candidate", result)
                            self.assertIn({"cand": f"local-a/{model}", "reason": "below_min_tier"}, result["excluded"])
                            continue
                        if task_type == "diagnose" and risk == "high" and (model, effort) in below_high_risk_diagnose:
                            self.assertEqual(result["reason"], "no_legal_candidate", result)
                            self.assertIn({"cand": f"local-a/{model}", "reason": "below_min_tier"}, result["excluded"])
                            continue
                        self.assertEqual((result["model"], result["effort"]), (model, effort), result)
                        self.assertEqual(result["decided_by"]["source"], source)

    def test_gpt_6_3_astra_is_rated(self) -> None:
        model = "gpt-6.3-astra"
        self.assertIn(model, load_catalog_models(CATALOG_PATH) or ())
        task_types_by_effort = {
            entry["effort"]: set(entry["best_for"])
            for entry in validate_model_info_catalog(CATALOG_PATH)
            if entry["model"] == model and entry["status"] == "current"
        }
        self.assertEqual(task_types_by_effort, {
            "high": {"block_impl", "implement", "review"},
            "xhigh": {"review", "diagnose", "block_impl"},
        })

    def test_docs_mentions_catalog_path_and_not_config_path(self) -> None:
        text = validate_model_info_docs(DOCS_PATH)
        self.assertIn("catalog/model-info.json", text)
        self.assertNotIn("config/model-info.json", text)

    def test_four_new_s_tier_gpt_rows_selectable_locally_without_displacing_grok_s_preference(self) -> None:
        from workro.route import model_tier_from_catalog

        new_pairs = (
            ("gpt-6-luna", "low"),
            ("gpt-6-luna", "medium"),
            ("gpt-6.1-sol", "low"),
            ("gpt-6.1-sol", "medium"),
        )
        entries = {(e["model"], e["effort"]): e for e in validate_model_info_catalog(CATALOG_PATH)}
        for model, effort in new_pairs:
            with self.subTest(model=model, effort=effort):
                entry = entries[(model, effort)]
                self.assertEqual(entry["status"], "unlisted")
                self.assertEqual(entry["best_for"], ["bounded_fix"])
                self.assertEqual(entry["avoid_for"], [])
                self.assertEqual(entry["evidence"], [])
                self.assertTrue(entry["gaps"] and all(isinstance(g, str) and g.strip() for g in entry["gaps"]))
                self.assertNotIn("tier", entry)
                self.assertEqual(model_tier_from_catalog(model, effort=effort), "S")

                # Selectable on a local-only class S fixture.
                source = f"catalog/model-info.json#{model}/{effort}"
                cfg, snap = build_env(
                    [rating("impl-s", task_type="implement", agent="codex", family="openai", group="openai",
                            model=model, effort=effort, source=source)],
                    [lane("codex-local", agent="codex", placement="local", key="direct")],
                    [account("acct-oa1", lane="codex", family="openai", group="openai")],
                )
                node_s = {
                    "id": "node-s", "type": "implement", "risk": "small", "stage": "work",
                    "repo": "org-a/repo-open", "data": node_data(task_local_only=True),
                    "owned_files": ["src/app.py"], "est_lines": 20,
                }
                res = route(node_s, cfg, snap, ROUTE_NOW)
                self.assertEqual((res["model"], res["effort"], res["placement"]), (model, effort, "local"), res)
                # Class M excludes S-tier writer with below_min_tier.
                node_m = dict(node_s, est_lines=101)
                res_m = route(node_m, cfg, snap, ROUTE_NOW)
                self.assertEqual(res_m.get("reason"), "no_legal_candidate", res_m)
                self.assertIn({"cand": f"codex-local/{model}", "reason": "below_min_tier"}, res_m["excluded"])

        # Existing gpt-6.1-sol high entry remains deprecated.
        self.assertEqual(entries[("gpt-6.1-sol", "high")]["status"], "deprecated")

        # Production class S preference stays grok-4.7 when both grok-4.7 and an S-tier GPT rating exist.
        cfg_prod, snap_prod = build_env(
            [
                rating("impl-grok", task_type="implement", agent="grok", family="xai", group="xai",
                       model="grok-4.7", effort="high", priority=2, source="catalog/model-info.json#grok-4.7/high"),
                rating("impl-gpt-s", task_type="implement", agent="codex", family="openai", group="openai",
                       model="gpt-6-luna", effort="medium", priority=3, source="catalog/model-info.json#gpt-6-luna/medium"),
            ],
            [
                lane("grok-local", agent="grok", placement="local", priority=2, key="direct"),
                lane("codex-local", agent="codex", placement="local", priority=3, key="direct"),
            ],
            [
                account("acct-g1", lane="grok", family="xai", group="xai"),
                account("acct-c1", lane="codex", family="openai", group="openai"),
            ],
            groups={"xai": ["xai"], "openai": ["openai"]},
        )
        prod_node = {
            "id": "node-s-prod", "type": "implement", "risk": "small", "stage": "work",
            "repo": "org-a/repo-open", "data": node_data(),
            "owned_files": ["src/app.py"], "est_lines": 20,
        }
        res_prod = route(prod_node, cfg_prod, snap_prod, ROUTE_NOW)
        self.assertEqual((res_prod["agent"], res_prod["model"]), ("grok", "grok-4.7"), res_prod)

    def test_deepseek_v4_1_flash_sg_unlisted_entries_and_docs(self) -> None:
        entries = {(e["model"], e["effort"]): e for e in validate_model_info_catalog(CATALOG_PATH)}
        for effort in ("medium", "high"):
            with self.subTest(effort=effort):
                entry = entries[("deepseek-v4.1-flash-sg", effort)]
                self.assertEqual(entry["family"], "deepseek")
                self.assertEqual(entry["vendor"], "DeepSeek")
                self.assertEqual(entry["status"], "current")
                self.assertEqual(entry["checkpoint"], "1214")
                self.assertEqual(entry["best_for"], ["bounded_fix", "diagnose"])
                self.assertEqual(entry["avoid_for"], ["block_impl", "review"])
                self.assertTrue(entry["gaps"] and all(isinstance(g, str) and g.strip() for g in entry["gaps"]))
                if effort == "high":
                    tb_rows = [
                        ev for ev in entry["evidence"]
                        if ev["benchmark"] == "Terminal-Bench 4.1"
                    ]
                    self.assertEqual(len(tb_rows), 1)
                    self.assertEqual(tb_rows[0]["metric"], "resolution_rate_pct")
                    self.assertEqual(tb_rows[0]["value"], 53.0)
                    self.assertEqual(tb_rows[0]["checkpoint"], "1214")
                    self.assertEqual(tb_rows[0]["url"], "https://www.tbench.ai/")
                    self.assertEqual(tb_rows[0]["checked"], "2026-12-29")
                else:
                    self.assertEqual(entry["evidence"], [])
        grok_entry = entries[("grok-4.7", "xhigh")]
        grok_tb = [ev for ev in grok_entry["evidence"] if ev["benchmark"] == "Terminal-Bench 4.1"]
        self.assertEqual(len(grok_tb), 1)
        self.assertEqual(grok_tb[0]["value"], 25.3)
        self.assertEqual(grok_tb[0]["url"], "https://www.tbench.ai/")
        self.assertEqual(grok_tb[0]["checked"], "2026-12-29")
        docs_text = validate_model_info_docs(DOCS_PATH)
        self.assertIn("deepseek-v4.1-flash-sg", docs_text)
        self.assertIn("1214", docs_text)
        self.assertIn("53.0%", docs_text)
        self.assertIn("25.3%", docs_text)
        self.assertLessEqual(len(docs_text.splitlines()), MAX_DOCS_LINES)


class TestModelInfoCatalogNegative(unittest.TestCase):
    """Negative checks: broken catalogue copies in temp dirs must be rejected."""

    def _load_valid_copy(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(validate_model_info_catalog(CATALOG_PATH))

    def _write_temp_catalog(self, tmpdir: str, payload: Any) -> Path:
        target = Path(os.path.realpath(tmpdir)) / "catalog" / "model-info.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return target

    def test_rejects_missing_and_non_https_evidence_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            broken_missing = self._load_valid_copy()
            del broken_missing[0]["evidence"][0]["url"]
            missing_path = self._write_temp_catalog(tmpdir, broken_missing)
            with self.assertRaisesRegex(ValueError, "missing required evidence keys.*url"):
                validate_model_info_catalog(missing_path)

            broken_http = self._load_valid_copy()
            broken_http[0]["evidence"][0]["url"] = "http://artificialanalysis.ai/leaderboards/models"
            http_path = self._write_temp_catalog(tmpdir, broken_http)
            with self.assertRaisesRegex(ValueError, "valid https URL"):
                validate_model_info_catalog(http_path)

    def test_rejects_future_and_unparseable_checked_date(self) -> None:
        today_utc = _utc_today()
        tomorrow_utc = today_utc + timedelta(days=1)
        future_utc = today_utc + timedelta(days=2)
        with tempfile.TemporaryDirectory() as tmpdir:
            broken_future = self._load_valid_copy()
            broken_future[0]["evidence"][0]["checked"] = future_utc.isoformat()
            future_path = self._write_temp_catalog(tmpdir, broken_future)
            with self.assertRaisesRegex(ValueError, r"is after \d{4}-\d{2}-\d{2}"):
                validate_model_info_catalog(future_path)

            broken_tomorrow = self._load_valid_copy()
            broken_tomorrow[0]["evidence"][0]["checked"] = tomorrow_utc.isoformat()
            tomorrow_path = self._write_temp_catalog(tmpdir, broken_tomorrow)
            with self.assertRaisesRegex(ValueError, f"is after {today_utc.isoformat()}"):
                validate_model_info_catalog(tomorrow_path, max_checked_date=today_utc)

            today_copy = self._load_valid_copy()
            today_copy[0]["evidence"][0]["checked"] = today_utc.isoformat()
            today_path = self._write_temp_catalog(tmpdir, today_copy)
            self.assertEqual(len(validate_model_info_catalog(today_path)), len(today_copy))

            broken_bad = self._load_valid_copy()
            broken_bad[0]["evidence"][0]["checked"] = "2026-02-30"
            bad_path = self._write_temp_catalog(tmpdir, broken_bad)
            with self.assertRaisesRegex(ValueError, "invalid calendar date"):
                validate_model_info_catalog(bad_path)

    def test_rejects_empty_evidence_with_empty_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            broken = self._load_valid_copy()
            broken[0]["evidence"] = []
            broken[0]["gaps"] = []
            path = self._write_temp_catalog(tmpdir, broken)
            with self.assertRaisesRegex(ValueError, "empty evidence must have non-empty gaps"):
                validate_model_info_catalog(path)

            valid_empty_ev = self._load_valid_copy()
            valid_empty_ev[0]["evidence"] = []
            valid_empty_ev[0]["gaps"] = ["No directly verified public benchmark values"]
            valid_path = self._write_temp_catalog(tmpdir, valid_empty_ev)
            self.assertEqual(len(validate_model_info_catalog(valid_path)), len(valid_empty_ev))

    def test_rejects_forbidden_score_like_keys_outside_evidence(self) -> None:
        forbidden_cases = (
            ("score", 99),
            ("local_score", 99),
            ("success_rate", 0.95),
            ("pass_rate", 0.92),
            ("measured", True),
            ("measured_pass_rate", 0.88),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            for key, val in forbidden_cases:
                with self.subTest(forbidden_key=key):
                    broken = self._load_valid_copy()
                    broken[0][key] = val
                    path = self._write_temp_catalog(tmpdir, broken)
                    with self.assertRaisesRegex(ValueError, "forbidden self-scoring key"):
                        validate_model_info_catalog(path)

            nested_broken = self._load_valid_copy()
            nested_broken[0]["notes"] = {"local_pass_rate": 0.9}
            nested_path = self._write_temp_catalog(tmpdir, nested_broken)
            with self.assertRaisesRegex(ValueError, "forbidden self-scoring key"):
                validate_model_info_catalog(nested_path)

    def test_rejects_duplicate_model_effort_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            broken = self._load_valid_copy()
            broken.append(copy.deepcopy(broken[0]))
            path = self._write_temp_catalog(tmpdir, broken)
            with self.assertRaisesRegex(ValueError, "duplicate \\(model, effort\\) pair"):
                validate_model_info_catalog(path)

    def test_rejects_unknown_task_kind_and_invalid_bounds_or_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            unknown_kind = self._load_valid_copy()
            unknown_kind[0]["best_for"] = ["review", "invented_kind"]
            path = self._write_temp_catalog(tmpdir, unknown_kind)
            with self.assertRaisesRegex(ValueError, "unknown task kind"):
                validate_model_info_catalog(path)

            bad_status = self._load_valid_copy()
            bad_status[0]["status"] = "experimental"
            path = self._write_temp_catalog(tmpdir, bad_status)
            with self.assertRaisesRegex(ValueError, "invalid status"):
                validate_model_info_catalog(path)

            too_many_avoid = self._load_valid_copy()
            too_many_avoid[0]["avoid_for"] = ["bounded_fix", "replay", "merge"]
            path = self._write_temp_catalog(tmpdir, too_many_avoid)
            with self.assertRaisesRegex(ValueError, "expected 0 to 2 items"):
                validate_model_info_catalog(path)

    def test_rejects_docs_with_legacy_config_path_or_missing_catalog_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_file = Path(os.path.realpath(tmpdir)) / "model-info.md"
            docs_file.write_text("See config/model-info.json and catalog/model-info.json\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "legacy config/model-info.json"):
                validate_model_info_docs(docs_file)

            docs_file.write_text("# Model Info\nNo path here.\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must mention catalog/model-info.json"):
                validate_model_info_docs(docs_file)


if __name__ == "__main__":
    unittest.main()
