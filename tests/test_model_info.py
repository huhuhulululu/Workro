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
# Routing risk tiers select a catalog effort. A task_type x risk_tier cell is one
# best_for task on the entry whose effort that tier selects. An effort outside the
# map keeps its own label so a rated row cannot drop out of the grid.
_RISK_TIER_EFFORT = {"small": "medium", "normal": "high", "high": "xhigh"}
_EFFORT_RISK_TIER = {effort: tier for tier, effort in _RISK_TIER_EFFORT.items()}


def _real_temp_dir(tmpdir: str) -> str:
    """Resolve temp dirs that live under a symlink before tests use them."""
    return os.path.realpath(tmpdir)


def _risk_tier_for_effort(effort: Any) -> str:
    if isinstance(effort, str) and effort in _EFFORT_RISK_TIER:
        return _EFFORT_RISK_TIER[effort]
    return effort if isinstance(effort, str) else ""


def task_risk_cells(entries: List[Any]) -> Dict[str, Dict[Tuple[str, str], str]]:
    """Map each rated catalog model to its non-aggregated task_type x risk_tier cells."""
    cells: Dict[str, Dict[Tuple[str, str], str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model = entry.get("model")
        if not isinstance(model, str) or not model.strip():
            continue
        risk_tier = _risk_tier_for_effort(entry.get("effort"))
        positioning = entry.get("positioning")
        text = positioning if isinstance(positioning, str) else ""
        best_for = entry.get("best_for")
        grid = cells.setdefault(model, {})
        if not isinstance(best_for, list) or not best_for:
            grid[("", risk_tier)] = ""
            continue
        for task_type in best_for:
            task = task_type if isinstance(task_type, str) else ""
            grid[(task, risk_tier)] = text
    return cells


def empty_task_risk_cells(entries: List[Any]) -> List[str]:
    """Return errors for any empty task_type x risk_tier cell of a rated model."""
    cells = task_risk_cells(entries)
    if not cells:
        return ["catalog has no rated model"]
    errors: List[str] = []
    for model, grid in cells.items():
        if not grid:
            errors.append(f"{model}: no task_type x risk_tier cells")
            continue
        for (task_type, risk_tier), positioning in grid.items():
            if not task_type.strip():
                errors.append(f"{model}: empty task_type at risk_tier {risk_tier!r}")
            elif not risk_tier.strip():
                errors.append(f"{model}: empty risk_tier for task_type {task_type!r}")
            elif not positioning.strip():
                errors.append(f"{model}: empty cell {task_type} x {risk_tier}")
    return errors


def _coverage_rows(entries: List[Dict[str, Any]], model: str) -> List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]]:
    rows = []
    for entry in entries:
        if entry.get("model") != model:
            continue
        rows.append(
            (
                _risk_tier_for_effort(entry.get("effort")),
                tuple(entry.get("best_for") or ()),
                tuple(entry.get("avoid_for") or ()),
            )
        )
    return sorted(rows)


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

    def test_docs_mentions_catalog_path_and_not_config_path(self) -> None:
        text = validate_model_info_docs(DOCS_PATH)
        self.assertIn("catalog/model-info.json", text)
        self.assertNotIn("config/model-info.json", text)

    def test_rated_model_task_risk_cells_are_nonempty(self) -> None:
        entries = validate_model_info_catalog(CATALOG_PATH)
        self.assertEqual(empty_task_risk_cells(entries), [])

    def test_gpt_6_3_astra_is_rated(self) -> None:
        from workro.policy import load_catalog_models
        from workro.route import is_allowed_rating_source

        entries = validate_model_info_catalog(CATALOG_PATH)
        rated = load_catalog_models(CATALOG_PATH)
        self.assertIsNotNone(rated)
        self.assertIn("gpt-6.3-astra", rated)
        self.assertIn("gpt-6.2-astra", rated)
        self.assertIn("gpt-6.2-sol", rated)
        self.assertEqual(
            {entry["status"] for entry in entries if entry["model"] == "gpt-6.3-astra"},
            {"current"},
        )
        cells = task_risk_cells(entries)
        self.assertEqual(set(cells["gpt-6.3-astra"]), set(cells["gpt-6.2-astra"]))
        for (task_type, risk_tier), positioning in cells["gpt-6.3-astra"].items():
            self.assertTrue(task_type.strip())
            self.assertTrue(risk_tier.strip())
            self.assertTrue(positioning.strip())
        self.assertEqual(
            _coverage_rows(entries, "gpt-6.3-astra"),
            _coverage_rows(entries, "gpt-6.2-astra"),
        )
        efforts = {entry["effort"] for entry in entries if entry["model"] == "gpt-6.3-astra"}
        self.assertEqual(efforts, {"high", "xhigh"})
        for effort in efforts:
            source = f"catalog/model-info.json#gpt-6.3-astra/{effort}"
            self.assertTrue(is_allowed_rating_source(source, "gpt-6.3-astra", effort))
            self.assertFalse(is_allowed_rating_source(source, "gpt-6.3-astra", "low"))
        self.assertEqual(
            _coverage_rows(entries, "gpt-6.2-sol"),
            sorted(
                [
                    ("normal", ("review", "review_std", "diagnose"), ("block_impl", "replay")),
                    ("small", ("review_std", "review", "diagnose"), ("block_impl", "implement")),
                ]
            ),
        )

    def test_gpt_6_3_astra_evidence_is_not_copied_from_gpt_6_2(self) -> None:
        entries = validate_model_info_catalog(CATALOG_PATH)
        stolen = {
            ("ARC-AGI-2", 95.8),
            ("ARC-AGI-3", 70.3),
            ("MacroscopeBench", 83.2),
            ("MacroscopeBench", 90.0),
            ("MacroscopeBench", 77.4),
        }
        by_effort = {
            entry["effort"]: entry
            for entry in entries
            if entry.get("model") == "gpt-6.3-astra"
        }
        self.assertEqual(set(by_effort), {"high", "xhigh"})
        expected = {
            "xhigh": ("intelligence_index_xhigh", 62),
            "high": ("intelligence_index_high", 61),
        }
        for effort, (metric, value) in expected.items():
            evidence = by_effort[effort]["evidence"]
            self.assertEqual(
                [(item["benchmark"], item["metric"], item["value"]) for item in evidence],
                [("Artificial Analysis Intelligence Index", metric, value)],
            )
            self.assertFalse(stolen & {(item["benchmark"], item["value"]) for item in evidence})
            gap_text = "\n".join(by_effort[effort]["gaps"])
            self.assertIn("openai-gpt-6-2-astra", gap_text)
            self.assertIn("GPT-6.2 Astra high effort", gap_text)
            self.assertIn("not published for gpt-6.3-astra", gap_text)
        docs = DOCS_PATH.read_text(encoding="utf-8")
        for borrowed in ("95.8", "70.3", "83.2", "90.0", "77.4"):
            self.assertNotIn(borrowed, docs)
        self.assertIn("智能 62", docs)
        self.assertIn("智能 61", docs)

    def test_gpt_6_3_astra_codereviewbench_is_model_level_without_effort(self) -> None:
        entries = validate_model_info_catalog(CATALOG_PATH)
        astra = [entry for entry in entries if entry.get("model") == "gpt-6.3-astra"]
        self.assertEqual({entry["effort"] for entry in astra}, {"high", "xhigh"})
        absent_claims = (
            "code-review precision and ARC-AGI scores are not published",
            "public code-review precision and recall are not published",
        )
        for entry in astra:
            gap_text = "\n".join(entry["gaps"])
            effort = entry["effort"]
            self.assertIn("F2 61.3", gap_text)
            self.assertIn("precision 74.2%", gap_text)
            self.assertIn("recall 58.8%", gap_text)
            self.assertIn("does not identify an effort tier", gap_text)
            self.assertIn(f"effort-specific scores for {effort} are absent", gap_text)
            self.assertNotRegex(gap_text, r"CodeReviewBench[^\n]*do not list")
            for claim in absent_claims:
                self.assertNotIn(claim, entry["positioning"])
            self.assertIn("effort-specific code-review scores are absent", entry["positioning"])
        docs = DOCS_PATH.read_text(encoding="utf-8")
        self.assertIn("F2 61.3", docs)
        self.assertIn("74.2%", docs)
        self.assertIn("58.8%", docs)
        self.assertIn("未标思考档", docs)
        self.assertNotIn("代码审查精度与 ARC-AGI 尚未公布", docs)
        self.assertNotIn("公开代码审查精确率与召回率尚未公布", docs)

    def test_docs_switch_astra_mentions_to_gpt_6_3(self) -> None:
        for rel in ("docs/model-info.md", "docs/quickstart.md"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("gpt-6.3-astra", text)
            self.assertNotIn("gpt-6.2-astra", text)
            self.assertNotIn("gpt-6-2-astra", text)
        self.assertIn("gpt-6.2-sol", DOCS_PATH.read_text(encoding="utf-8"))


class TestModelInfoCatalogNegative(unittest.TestCase):
    """Negative checks: broken catalogue copies in temp dirs must be rejected."""

    def _load_valid_copy(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(validate_model_info_catalog(CATALOG_PATH))

    def _write_temp_catalog(self, tmpdir: str, payload: Any) -> Path:
        target = Path(_real_temp_dir(tmpdir)) / "catalog" / "model-info.json"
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

    def test_empty_task_risk_cell_is_reported(self) -> None:
        blank_position = self._load_valid_copy()
        blank_position[0]["positioning"] = ""
        self.assertTrue(empty_task_risk_cells(blank_position))

        blank_task = self._load_valid_copy()
        blank_task[0]["best_for"] = []
        self.assertTrue(empty_task_risk_cells(blank_task))

        with tempfile.TemporaryDirectory() as tmpdir:
            broken = self._load_valid_copy()
            broken[0]["positioning"] = "   "
            path = self._write_temp_catalog(tmpdir, broken)
            self.assertEqual(path.parent.parent, Path(_real_temp_dir(tmpdir)))
            with self.assertRaisesRegex(ValueError, "positioning"):
                validate_model_info_catalog(path)

    def test_rejects_docs_with_legacy_config_path_or_missing_catalog_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            docs_file = Path(_real_temp_dir(tmpdir)) / "model-info.md"
            docs_file.write_text("See config/model-info.json and catalog/model-info.json\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "legacy config/model-info.json"):
                validate_model_info_docs(docs_file)

            docs_file.write_text("# Model Info\nNo path here.\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "must mention catalog/model-info.json"):
                validate_model_info_docs(docs_file)


if __name__ == "__main__":
    unittest.main()
