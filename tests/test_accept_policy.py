import json
import os
from pathlib import Path

import pytest

from workro import accept


BINDING = ("example/synthetic", "a" * 40, "b" * 40)


def verdict(decision):
    repo, base, tip = BINDING
    return {"repo": repo, "base": base, "tip": tip, "diff_sha256": "c" * 64, "verdict": decision}


def test_complete_evidence_blocks_despite_speculation_and_baseline_labels():
    finding = {"category": "baseline speculation", "location": "src/parse.py:17",
               "invariant": "A rejected update preserves the saved snapshot",
               "reproducer": "Submit a truncated update after saving a snapshot and observe the snapshot disappear"}
    note = {"location": "src/parse.py:21", "summary": "For correctness, prefer a different variable name"}
    duplicate = {**finding, "category": "BLOCK", "summary": "Same counterexample"}
    clean, reason, detail = accept._validate_strict_verdict(verdict(json.dumps({"findings": [finding, note, duplicate]})))
    assert (reason, detail) == (None, None)
    assert clean["verdict"].startswith("reject: ")
    assert clean["verdict"].count("src/parse.py:17") == 1
    assert "different variable name" not in clean["verdict"]


@pytest.mark.parametrize("missing", ["location", "invariant", "reproducer"])
def test_finding_requires_all_three_evidence_fields(missing):
    finding = {"category": "BLOCK", "location": "src/parse.py:17", "invariant": "data integrity",
               "reproducer": "Submit a truncated update"}
    del finding[missing]
    clean, reason, detail = accept._validate_strict_verdict(verdict(json.dumps({"findings": [finding]})))
    assert (clean, reason, detail) == (verdict("approve"), None, None)


@pytest.mark.parametrize("decision", [{"findings": []}, "", "{", '{"findings": [], "findings": []}', '{"findings": [5]}'])
def test_verdict_keeps_a_strict_outer_schema_and_rejects_malformed_findings(decision):
    clean, reason, _ = accept._validate_strict_verdict(verdict(decision))
    assert (clean, reason) == (None, "invalid_verdict_schema")


@pytest.mark.parametrize("repo", ["example/synthetiic", "example/syntheti c"])
def test_bound_verdict_rejects_repo_typos_even_with_an_invalid_key_shape(tmp_path, repo):
    state_dir = Path(os.path.realpath(tmp_path))
    report = state_dir / "reports" / "review.json"
    report.parent.mkdir()
    report.write_text(json.dumps({**verdict("approve"), "repo": repo}), encoding="utf-8")
    clean, path, reason, detail = accept.read_bound_review(str(state_dir), "reports/review.json", BINDING)
    assert clean is None
    assert path == str(report)
    assert reason == "invalid_binding"
    assert detail == "verdict repo does not match expected key 'example/synthetic'"
