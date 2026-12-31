"""Regression tests for Item 593 Wave 5 Card W5-4a:
Extract workro.cursor_cloud_review from workro.cursor_cloud.

Verifies:
1. Python 3.9 stdlib-only import hygiene and bidirectional clean import order.
2. Line-count reduction of src/workro/cursor_cloud.py (>= 350 LOC extracted) and deduplication.
3. 100% symbol re-export identity and monkeypatch parity through workro.cursor_cloud.
4. Cloud review submit, polling, parsing/scrubbing, materialization, and error-path parity.

Synthetic data only; Python 3.9+ stdlib.
"""
from __future__ import annotations

import ast
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.parse

from workro import cursor_cloud, cursor_cloud_review, exec_local, remote_dispatch
from workro.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
CURSOR_CLOUD_PATH = SRC_DIR / "workro" / "cursor_cloud.py"
CURSOR_CLOUD_REVIEW_PATH = SRC_DIR / "workro" / "cursor_cloud_review.py"

# Baseline LOC of src/workro/cursor_cloud.py immediately prior to W5-4a extraction.
_PRE_SPLIT_CURSOR_CLOUD_LOC = 3043

# Python 3.9 stdlib allowlist covering modules permitted in cursor_cloud / cursor_cloud_review.
_PY39_STDLIB_ALLOW = frozenset({
    "__future__", "base64", "contextlib", "dataclasses", "hashlib", "hmac",
    "http", "json", "math", "os", "pathlib", "re", "secrets", "signal",
    "stat", "subprocess", "sys", "tempfile", "threading", "time", "typing",
    "urllib", "uuid",
})

_SHA_BASE = "1" * 40
_SHA_RECEIPT = "a" * 40
_SHA_REVIEW = "b" * 40
_NONCE = "0123456789abcdef01234567"


def _top_level_imports(path: Path) -> tuple[bool, set[str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    has_future_annotations = False
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__" and any(a.name == "annotations" for a in node.names):
                has_future_annotations = True
            if node.level == 0 and node.module:
                imports.add(node.module.split(".", 1)[0])
    return has_future_annotations, imports


def _make_review_dispatch(
    *,
    node_id: str = "rev-1",
    task_id: str = "task-1",
    attempt_id: int = 1,
    node_type: str = "review",
    target_repo_key: str = "owner/repo",
    base_sha: str = _SHA_BASE,
    tip_sha: str | None = _SHA_RECEIPT,
) -> exec_local.DispatchRecord:
    return exec_local.DispatchRecord(
        task_id=task_id,
        node_id=node_id,
        node_type=node_type,
        lane="cursor-cloud-1",
        agent="cursor",
        model="composer-2",
        effort="medium",
        account_handle="acct-1",
        family="cursor",
        attempt_id=attempt_id,
        fence=1,
        target_repo_key=target_repo_key,
        owned_files=("src/app.py",),
        spec_text="review spec",
        base_sha=base_sha,
        tip_sha=tip_sha,
    )


def _make_review_execution(
    *,
    node_id: str = "rev-1",
    task_id: str = "task-1",
    attempt_id: int = 1,
    node_type: str = "review",
    status: str = "submitted",
    submitted: bool = True,
    dispatch_id: str = "ag_rev_1",
    branch: str = "",
) -> exec_local.ExecutionResult:
    return exec_local.ExecutionResult(
        status=status,
        submitted=submitted,
        retryable=False,
        slot_kept=True,
        node_id=node_id,
        task_id=task_id,
        attempt_id=attempt_id,
        fence=1,
        node_type=node_type,
        lane="cursor-cloud-1",
        agent="cursor",
        model="composer-2",
        effort="medium",
        account_handle="acct-1",
        family="cursor",
        target_repo_key="owner/repo",
        base_sha=_SHA_BASE,
        branch=branch,
        dispatch_id=dispatch_id,
    )


class CursorCloudSplitHygieneTests(unittest.TestCase):
    """Verify Python 3.9 stdlib-only hygiene, LOC reduction, deduplication, and import order."""

    def test_python39_stdlib_only_imports_and_syntax(self) -> None:
        for path in (CURSOR_CLOUD_PATH, CURSOR_CLOUD_REVIEW_PATH):
            with self.subTest(path=path.name):
                has_future, imports = _top_level_imports(path)
                self.assertTrue(has_future, f"{path.name} must import annotations from __future__")
                non_internal = imports - {"workro"}
                self.assertTrue(
                    non_internal <= _PY39_STDLIB_ALLOW,
                    f"{path.name} has non-3.9/non-stdlib imports: {sorted(non_internal - _PY39_STDLIB_ALLOW)}",
                )
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                match_cls = getattr(ast, "Match", None)
                if match_cls is not None:
                    self.assertFalse(
                        any(isinstance(node, match_cls) for node in ast.walk(tree)),
                        f"{path.name} must not use Python 3.10+ match statements",
                    )

    def test_cursor_cloud_loc_reduction_and_module_ownership(self) -> None:
        cc_lines = len(CURSOR_CLOUD_PATH.read_text(encoding="utf-8").splitlines())
        rev_lines = len(CURSOR_CLOUD_REVIEW_PATH.read_text(encoding="utf-8").splitlines())
        extracted_loc = _PRE_SPLIT_CURSOR_CLOUD_LOC - cc_lines
        self.assertGreaterEqual(
            extracted_loc,
            350,
            f"Expected >= 350 LOC extracted from cursor_cloud.py, got {extracted_loc} ({cc_lines} LOC remaining)",
        )
        self.assertGreaterEqual(rev_lines, 350)
        for fn_name in (
            "execute_cursor_cloud_review",
            "collect_cursor_cloud_review",
            "compose_cloud_review_prompt",
            "parse_cloud_review_verdict",
            "review_branch_name",
            "generate_review_nonce",
            "review_environments",
            "_poll_until_stable",
            "_verify_and_read_review_verdict",
            "_materialize_claude_review_verdict",
            "_cursor_review_head",
        ):
            fn = getattr(cursor_cloud_review, fn_name)
            self.assertEqual(fn.__module__, "workro.cursor_cloud_review", fn_name)

    def test_standalone_bidirectional_import_order_and_cli_laziness(self) -> None:
        env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}
        scripts = (
            "import workro.cursor_cloud_review as r; assert r.REVIEW_NONCE_BYTES == 12; "
            "assert r.generate_review_nonce(12); import workro.cursor_cloud as c; "
            "assert c.collect_cursor_cloud_review is r.collect_cursor_cloud_review",
            "import workro.cursor_cloud as c, workro.cursor_cloud_review as r; "
            "assert c.execute_cursor_cloud_review is r.execute_cursor_cloud_review",
            "import sys, workro.cli; "
            "assert 'workro.cursor_cloud' not in sys.modules and 'workro.cursor_cloud_review' not in sys.modules",
        )
        for code in scripts:
            with self.subTest(code=code[:48]):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", code],
                    capture_output=True, text=True, timeout=30, env=env, check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_internal_deduplication_and_https_url_guard_intact(self) -> None:
        self.assertIs(cursor_cloud._CO_AUTHORED_BY_LINE_RE, remote_dispatch._CO_AUTHORED_BY_LINE_RE)
        self.assertTrue(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("https://api.example.test")))
        self.assertTrue(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("http://127.0.0.1:8080")))
        self.assertTrue(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("http://localhost:8080")))
        self.assertTrue(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("http://[::1]:8080")))
        self.assertFalse(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("http://api.example.test")))
        self.assertFalse(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("file:///etc/passwd")))
        self.assertFalse(cursor_cloud._is_allowed_cursor_api_url(urllib.parse.urlsplit("https://")))


class CursorCloudReexportAndMonkeypatchParityTests(unittest.TestCase):
    """Verify exact symbol re-export identity and monkeypatchability through workro.cursor_cloud."""

    def test_every_reexported_symbol_is_identical_on_cursor_cloud(self) -> None:
        expected = set(cursor_cloud_review._REEXPORT_NAMES)
        self.assertTrue(expected, "_REEXPORT_NAMES must not be empty")
        for name in sorted(expected):
            with self.subTest(symbol=name):
                self.assertTrue(hasattr(cursor_cloud, name), f"cursor_cloud missing {name}")
                self.assertIs(getattr(cursor_cloud, name), getattr(cursor_cloud_review, name))

    def test_public_review_signatures_preserved(self) -> None:
        self.assertIn("receipt_sha", inspect.signature(cursor_cloud.execute_cursor_cloud_review).parameters)
        self.assertIn("branch_to_review", inspect.signature(cursor_cloud.execute_cursor_cloud_review).parameters)
        self.assertIn("reported_agent_id", inspect.signature(cursor_cloud.collect_cursor_cloud_review).parameters)
        self.assertEqual(
            inspect.signature(cursor_cloud.generate_review_nonce).parameters["nbytes"].default,
            cursor_cloud.REVIEW_NONCE_BYTES,
        )
        self.assertEqual(
            inspect.signature(cursor_cloud.compose_cloud_review_prompt).parameters["verdict_file"].default,
            cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
        )

    def test_monkeypatch_review_environments_via_cursor_cloud(self) -> None:
        with patch.object(
            cursor_cloud,
            "load_cursor_cloud_config",
            return_value=({"environments": {"cursor-1": "env-a"}}, None),
        ) as mock_load:
            self.assertEqual(cursor_cloud.review_environments("/tmp/fake"), {"cursor-1": "env-a"})
            self.assertEqual(cursor_cloud_review.review_environments("/tmp/fake"), {"cursor-1": "env-a"})
            self.assertEqual(mock_load.call_count, 2)

    def test_monkeypatch_nonce_and_branch_and_prompt_via_cursor_cloud(self) -> None:
        with patch.object(cursor_cloud.secrets, "token_hex", return_value=_NONCE) as mock_hex:
            self.assertEqual(cursor_cloud.generate_review_nonce(), _NONCE)
            mock_hex.assert_called_once_with(cursor_cloud.REVIEW_NONCE_BYTES)

        dispatch = _make_review_dispatch()
        spec = {
            "receipt_sha": _SHA_RECEIPT,
            "branch_to_review": "workro/task-1",
            "verdict_file": cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
            "wait_timeout_s": None,
            "nonce_fn": None,
        }
        with patch.object(cursor_cloud, "generate_review_nonce", return_value=_NONCE), \
                patch.object(cursor_cloud, "review_branch_name", return_value="workro/rv-patched"):
            nonce, br, task, err = cursor_cloud._prepare_review_dispatch_branch(dispatch, spec, "cursor_cloud")
            self.assertEqual((nonce, br, task, err), (_NONCE, "workro/rv-patched", "rv-patched", None))

        with patch.object(cursor_cloud, "compose_cloud_review_prompt", return_value="PATCHED_PROMPT"):
            out = cursor_cloud._compose_review_dispatch_prompt(dispatch, spec, _SHA_BASE, _NONCE, "")
            self.assertEqual(out, "PATCHED_PROMPT")

        # Also verify direct patching on cursor_cloud_review works when cursor_cloud is unpatched.
        with patch.object(cursor_cloud_review, "compose_cloud_review_prompt", return_value="DIRECT_PATCH"):
            out = cursor_cloud_review._compose_review_dispatch_prompt(dispatch, spec, _SHA_BASE, _NONCE, "")
            self.assertEqual(out, "DIRECT_PATCH")

    def test_monkeypatch_execute_and_poll_and_max_bytes_via_cursor_cloud(self) -> None:
        dispatch = _make_review_dispatch()
        ex = _make_review_execution(branch="workro/rv-x")
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = str(Path(os.path.realpath(raw_tmp)))
            ledger = Ledger(tmp)
            with patch.object(
                cursor_cloud,
                "_dispatch_cursor_core",
                return_value=(ex, {"review_branch": "workro/rv-x", "nonce": _NONCE, "expires_at": 2000.0}),
            ) as mock_core:
                res = cursor_cloud.execute_cursor_cloud_review(
                    dispatch,
                    receipt_sha=_SHA_RECEIPT,
                    branch_to_review="workro/task-1",
                    ledger=ledger,
                )
            self.assertIsInstance(res, cursor_cloud.CloudReviewDispatchResult)
            self.assertIsInstance(res, cursor_cloud_review.CloudReviewDispatchResult)
            self.assertEqual(
                (res.status, res.submitted, res.review_branch, res.nonce, res.receipt_sha, res.expires_at),
                ("submitted", True, "workro/rv-x", _NONCE, _SHA_RECEIPT, 2000.0),
            )
            self.assertEqual(mock_core.call_args.kwargs["eff_p"], "review:rev-1")

        # Monkeypatching _poll_ls_remote, _review_agent_ended, and _CURSOR_FINISHED_GRACE_S on cursor_cloud.
        clock = {"t": 0.0}
        slept = []
        with patch.object(cursor_cloud, "_poll_ls_remote", return_value=(None, None)), \
                patch.object(cursor_cloud, "_review_agent_ended", return_value=True), \
                patch.object(cursor_cloud, "_CURSOR_FINISHED_GRACE_S", 5.0):
            sha, err = cursor_cloud._poll_until_stable(
                "git", "https://example.test/owner/repo.git", "workro/rv-x",
                None, 600.0, 2.0, (),
                lambda: clock["t"],
                lambda dt: (slept.append(dt), clock.__setitem__("t", clock["t"] + dt)),
                status_fn=lambda _rem: "FINISHED",
            )
        self.assertEqual((sha, err), (None, None))
        self.assertAlmostEqual(clock["t"], 5.0)

        # Monkeypatching REVIEW_VERDICT_MAX_BYTES on cursor_cloud takes effect in parse_cloud_review_verdict.
        raw = f"VERDICT: APPROVE\nNONCE: {_NONCE}\nSHA: {_SHA_RECEIPT}\n" + ("a" * 40)
        with patch.object(cursor_cloud, "REVIEW_VERDICT_MAX_BYTES", 32):
            verdict, findings, verr = cursor_cloud.parse_cloud_review_verdict(
                raw.encode("utf-8"), expected_nonce=_NONCE, expected_sha=_SHA_RECEIPT,
            )
        self.assertEqual((verdict, findings, verr), (None, None, "oversize"))

    def test_monkeypatch_review_branch_constants_and_result_classes_via_cursor_cloud(self) -> None:
        nonce = "ab" * 12
        # 1. REVIEW_BRANCH_MAX_LEN patched on cursor_cloud triggers invalid_review_branch.
        with patch.object(cursor_cloud, "REVIEW_BRANCH_MAX_LEN", 1):
            with self.assertRaisesRegex(ValueError, "^invalid_review_branch$"):
                cursor_cloud.review_branch_name("node", nonce)

        # Also verify REVIEW_BRANCH_SLUG_MAX, REVIEW_BRANCH_HASH_HEX, and _REVIEW_NODE_SLUG_RE via cursor_cloud.
        with patch.object(cursor_cloud, "REVIEW_BRANCH_SLUG_MAX", 4), \
                patch.object(cursor_cloud, "REVIEW_BRANCH_HASH_HEX", 8), \
                patch.object(cursor_cloud, "_REVIEW_NODE_SLUG_RE", re.compile(r"[^a-z]+")):
            br = cursor_cloud.review_branch_name("Node-123-Extra", nonce, "claude_cloud")
            parts = br[len("workro/rv-"):].split("-")
            self.assertEqual(parts[0], "node")
            self.assertEqual(len(parts[1]), 8)
            self.assertEqual(parts[2], nonce)

        # 2. CloudReviewDispatchResult patched on cursor_cloud is used by execute_cursor_cloud_review.
        dispatch = _make_review_dispatch()
        ex = _make_review_execution(branch="workro/rv-x")
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = str(Path(os.path.realpath(raw_tmp)))
            ledger = Ledger(tmp)
            with patch.object(
                cursor_cloud,
                "_dispatch_cursor_core",
                return_value=(ex, {"review_branch": "workro/rv-x", "nonce": _NONCE, "expires_at": 2000.0}),
            ), patch.object(cursor_cloud, "CloudReviewDispatchResult", return_value="patched-dispatch") as mock_dres:
                res = cursor_cloud.execute_cursor_cloud_review(
                    dispatch,
                    receipt_sha=_SHA_RECEIPT,
                    branch_to_review="workro/task-1",
                    ledger=ledger,
                )
            self.assertEqual(res, "patched-dispatch")
            mock_dres.assert_called_once()

            # 3. CloudReviewCollectResult patched on cursor_cloud is used across invalid, refuse, and recorded paths.
            with patch.object(cursor_cloud, "CloudReviewCollectResult", return_value="patched") as mock_cres:
                self.assertEqual(
                    cursor_cloud.collect_cursor_cloud_review("not-a-result", ledger=ledger),
                    "patched",
                )
                self.assertEqual(
                    cursor_cloud.collect_cursor_cloud_review(
                        _make_review_execution(submitted=False), ledger=ledger,
                    ),
                    "patched",
                )
            self.assertEqual(mock_cres.call_count, 2)

            br = cursor_cloud.review_branch_name("rev-1", _NONCE, "cursor_cloud")
            ex_sub = _make_review_execution(branch=br)
            sub_ev = {
                "branch": br,
                "review_nonce": _NONCE,
                "receipt_sha": _SHA_RECEIPT,
                "dispatched_agent_id": "ag_rev_1",
                "sample_ref": "ag_rev_1",
                "review_verdict_file": cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
                "expires_at": 1700000600.0,
                "timestamp": 1700000000.0,
            }
            lcfg = exec_local.LocalExecConfig(
                git_cmd="git",
                repos={"owner/repo": tmp},
                repo_push_urls={"owner/repo": "https://example.test/owner/repo.git"},
            )
            prep = (
                sub_ev, {"wait_timeout_s": 600.0, "poll_s": 15.0}, lcfg, tmp,
                "https://example.test/owner/repo.git", (tmp,),
                1700000700.0, "cursor_cloud", 1700000000.0, "ag_rev_1", "task-1", br, "ag_rev_1",
            )
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(prep, None)), \
                    patch.object(cursor_cloud, "_cursor_review_head", return_value=(None, None)), \
                    patch.object(cursor_cloud, "_record_collect_receipt", return_value=None), \
                    patch.object(cursor_cloud, "CloudReviewCollectResult", return_value="patched") as mock_rec_cres:
                res = cursor_cloud.collect_cursor_cloud_review(ex_sub, ledger=ledger, now=1700000700.0)
            self.assertEqual(res, "patched")
            mock_rec_cres.assert_called_once()


class CursorCloudReviewBehaviorParityTests(unittest.TestCase):
    """Verify cloud review parsing, spec validation, head pinning, and collection error/happy paths."""

    def test_prompt_and_branch_and_verdict_parsing_and_scrubbing(self) -> None:
        br_cursor = cursor_cloud.review_branch_name("rev-1", _NONCE, "cursor_cloud")
        br_claude = cursor_cloud.review_branch_name("rev-1", _NONCE, "claude_cloud")
        self.assertTrue(br_cursor.startswith("workro/rv-"))
        self.assertLessEqual(len(br_cursor[len("workro/"):]), cursor_cloud.MAX_TASK_LEN)
        self.assertIn("-rev-1-", br_claude)
        with self.assertRaises(ValueError):
            cursor_cloud.review_branch_name("../bad", _NONCE)
        with self.assertRaises(ValueError):
            cursor_cloud.review_branch_name("rev-1", "deadbeef")

        prompt = cursor_cloud.compose_cloud_review_prompt(
            repo="owner/repo",
            base=_SHA_BASE,
            branch_to_review="workro/task-1",
            receipt_sha=_SHA_RECEIPT,
            nonce=_NONCE,
        )
        self.assertIn(cursor_cloud.DEFAULT_SAMPLE_LINE, prompt)
        self.assertIn(f"NONCE: {_NONCE}", prompt)
        self.assertIn(f"SHA: {_SHA_RECEIPT}", prompt)

        priv_ip = ".".join(("192", "168", "1", "42"))
        mail = "@".join(("reviewer", "example.test"))
        raw = (
            f"VERDICT: REJECT\nNONCE: {_NONCE}\nSHA: {_SHA_RECEIPT}\n"
            f"L12: host {priv_ip} contact {mail} breaks check\n"
        ).encode("utf-8")
        verdict, findings, err = cursor_cloud.parse_cloud_review_verdict(
            raw, expected_nonce=_NONCE, expected_sha=_SHA_RECEIPT,
        )
        self.assertEqual((verdict, err), ("reject", None))
        self.assertIsNotNone(findings)
        self.assertNotIn(priv_ip, findings[0])
        self.assertNotIn(mail, findings[0])
        self.assertIn("[redacted]", findings[0])

        for label, blob, expected_err in (
            ("empty", b"", "empty_verdict"),
            ("bad_utf8", b"\xff\xfe", "invalid_utf8"),
            ("control", f"VERDICT: APPROVE\nNONCE: {_NONCE}\nSHA: {_SHA_RECEIPT}\n\x07bad\n".encode(), "control_chars"),
            ("bad_first", f"APPROVE\nNONCE: {_NONCE}\nSHA: {_SHA_RECEIPT}\n".encode(), "bad_first_line"),
            ("missing_field", f"VERDICT: APPROVE\nNONCE: {_NONCE}\n".encode(), "missing_or_duplicate_fields"),
            ("nonce_mismatch", f"VERDICT: APPROVE\nNONCE: {'f' * 24}\nSHA: {_SHA_RECEIPT}\n".encode(), "nonce_mismatch"),
            ("sha_mismatch", f"VERDICT: APPROVE\nNONCE: {_NONCE}\nSHA: {'c' * 40}\n".encode(), "sha_mismatch"),
        ):
            with self.subTest(case=label):
                v, f, e = cursor_cloud.parse_cloud_review_verdict(
                    blob, expected_nonce=_NONCE, expected_sha=_SHA_RECEIPT,
                )
                self.assertEqual((v, f, e), (None, None, expected_err))

    def test_validate_review_dispatch_spec_and_unparseable_mapping(self) -> None:
        base_spec = {
            "receipt_sha": _SHA_RECEIPT,
            "branch_to_review": "workro/task-1",
            "verdict_file": cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
            "wait_timeout_s": None,
            "nonce_fn": None,
        }
        disp = _make_review_dispatch()
        _, _, err = cursor_cloud._validate_review_dispatch_spec(disp, base_spec, _SHA_BASE, 600.0, claude=False)
        self.assertIsNone(err)

        cases = (
            ("timeout", disp, {**base_spec, "wait_timeout_s": -1.0}, _SHA_BASE, False, "invalid_wait_timeout_s"),
            ("node_type", _make_review_dispatch(node_type="implement"), base_spec, _SHA_BASE, False, "invalid_review_node_type"),
            ("repo", _make_review_dispatch(target_repo_key="badrepo"), base_spec, _SHA_BASE, False, "missing_repo"),
            ("receipt_sha", disp, {**base_spec, "receipt_sha": "A" * 40}, _SHA_BASE, False, "invalid_receipt_sha"),
            ("branch", disp, {**base_spec, "branch_to_review": "bad branch"}, _SHA_BASE, False, "invalid_branch_to_review"),
            ("verdict_file", disp, {**base_spec, "verdict_file": "../x.txt"}, _SHA_BASE, False, "invalid_verdict_file"),
            ("cursor_base", disp, base_spec, "", False, "invalid_cursor_base"),
            ("claude_base", disp, base_spec, "", True, "invalid_claude_base"),
            ("tip_mismatch", _make_review_dispatch(tip_sha="c" * 40), base_spec, _SHA_BASE, True, "review_tip_mismatch"),
        )
        for label, d_rec, sp, eff_b, is_claude, expected_err in cases:
            with self.subTest(case=label):
                _, _, got_err = cursor_cloud._validate_review_dispatch_spec(
                    d_rec, sp, eff_b, 600.0, claude=is_claude,
                )
                self.assertEqual(got_err, expected_err)

        self.assertEqual(cursor_cloud._claude_review_unparseable_reason("oversize"), "invalid_review_verdict_size")
        self.assertEqual(cursor_cloud._claude_review_unparseable_reason("wrong_verdict_file"), "missing_verdict_file")
        self.assertEqual(cursor_cloud._claude_review_unparseable_reason("bad_first_line"), "invalid_review_verdict")

    def test_cursor_review_head_pinning_and_tamper_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = str(Path(os.path.realpath(raw_tmp)))
            ex = _make_review_execution()
            submit = {
                "review_nonce": _NONCE,
                "receipt_sha": _SHA_RECEIPT,
                "review_verdict_file": cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
                "dispatched_agent_id": "ag_rev_1",
                "expires_at": 1700000600.0,
                "timestamp": 1700000000.0,
            }
            meta_file = Path(cursor_cloud._meta_path(tmp, ex.task_id, ex.node_id, ex.attempt_id))
            meta_file.parent.mkdir(parents=True, exist_ok=True)
            meta_file.write_text(json.dumps(submit), encoding="utf-8")

            self.assertEqual(cursor_cloud._cursor_review_head(tmp, ex, submit), (None, None))
            self.assertEqual(
                cursor_cloud._cursor_review_head(tmp, ex, submit, head=_SHA_REVIEW, seen_at=1700000100.0),
                (_SHA_REVIEW, None),
            )
            # Subsequent call returns the pinned head even if a different candidate head is passed.
            self.assertEqual(
                cursor_cloud._cursor_review_head(tmp, ex, submit, head="d" * 40, seen_at=1700000200.0),
                (_SHA_REVIEW, None),
            )
            # Mismatched submit binding rejects metadata.
            tampered = {**submit, "review_nonce": "f" * 24}
            self.assertEqual(cursor_cloud._cursor_review_head(tmp, ex, tampered), (None, "invalid_cursor_meta"))

    def test_collect_cursor_cloud_review_happy_and_error_paths_with_monkeypatched_cursor_cloud(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = str(Path(os.path.realpath(raw_tmp)))
            ledger = Ledger(tmp)
            # 1. Invalid dispatch_result type, unsubmitted, non-review node_type.
            self.assertEqual(
                cursor_cloud.collect_cursor_cloud_review("not-a-result", ledger=ledger).reason,
                "invalid_collect_args",
            )
            self.assertEqual(
                cursor_cloud.collect_cursor_cloud_review(
                    _make_review_execution(submitted=False), ledger=ledger,
                ).reason,
                "not_submitted",
            )
            self.assertEqual(
                cursor_cloud.collect_cursor_cloud_review(
                    _make_review_execution(node_type="implement"), ledger=ledger,
                ).reason,
                "invalid_review_node_type",
            )

            br = cursor_cloud.review_branch_name("rev-1", _NONCE, "cursor_cloud")
            ex = _make_review_execution(branch=br)
            sub_ev = {
                "branch": br,
                "review_nonce": _NONCE,
                "receipt_sha": _SHA_RECEIPT,
                "dispatched_agent_id": "ag_rev_1",
                "sample_ref": "ag_rev_1",
                "review_verdict_file": cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
                "expires_at": 1700000600.0,
                "timestamp": 1700000000.0,
            }
            lcfg = exec_local.LocalExecConfig(
                git_cmd="git",
                repos={"owner/repo": tmp},
                repo_push_urls={"owner/repo": "https://example.test/owner/repo.git"},
            )
            cfg = {"wait_timeout_s": 600.0, "poll_s": 15.0}

            def _prep_tuple(ts_val: float, caller_branch: str = br, eff_pl: str = "cursor_cloud"):
                return (
                    sub_ev, cfg, lcfg, tmp, "https://example.test/owner/repo.git", (tmp,),
                    ts_val, eff_pl, 1700000000.0, "ag_rev_1", "task-1", caller_branch, "ag_rev_1",
                )

            # 2. Branch mismatch refuses without writing ledger.
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(_prep_tuple(1700000010.0, caller_branch="workro/other"), None)):
                res = cursor_cloud.collect_cursor_cloud_review(ex, ledger=ledger, now=1700000010.0)
            self.assertEqual((res.outcome, res.reason, res.detail, res.ledger_recorded), ("refused", "review_branch_mismatch", "wrong_branch", False))

            # 3. Late before polling records late receipt.
            recorded: list[dict] = []
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(_prep_tuple(1700000700.0), None)), \
                    patch.object(cursor_cloud, "_cursor_review_head", return_value=(None, None)), \
                    patch.object(cursor_cloud, "_record_collect_receipt", side_effect=lambda *a, **kw: (recorded.append(a[7]), None)[1]):
                res = cursor_cloud.collect_cursor_cloud_review(ex, ledger=ledger, now=1700000700.0)
            self.assertEqual((res.outcome, res.verdict, res.reason, res.ledger_recorded), ("late", "late", "review_verdict_late", True))
            self.assertEqual(recorded[-1]["review_verdict"], "late")

            # 4. Agent mismatch records unparseable receipt.
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(_prep_tuple(1700000010.0), None)), \
                    patch.object(cursor_cloud, "_cursor_review_head", return_value=(None, None)), \
                    patch.object(cursor_cloud, "_record_collect_receipt", side_effect=lambda *a, **kw: (recorded.append(a[7]), None)[1]):
                res = cursor_cloud.collect_cursor_cloud_review(
                    ex, ledger=ledger, now=1700000010.0, reported_agent_id="ag_wrong",
                )
            self.assertEqual((res.outcome, res.reason, res.detail), ("unparseable", "review_unparseable", "agent_mismatch"))

            # 5. Missing after poll records missing (exit_code 124).
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(_prep_tuple(1700000010.0), None)), \
                    patch.object(cursor_cloud, "_cursor_review_head", return_value=(None, None)), \
                    patch.object(cursor_cloud, "_poll_until_stable", return_value=(None, None)), \
                    patch.object(cursor_cloud, "_record_collect_receipt", side_effect=lambda *a, **kw: (recorded.append(a[7]), None)[1]):
                res = cursor_cloud.collect_cursor_cloud_review(
                    ex, ledger=ledger, now=1700000010.0, monotonic_fn=lambda: 10.0, sleep_fn=lambda _: None,
                )
            self.assertEqual((res.outcome, res.reason, res.exit_code), ("missing", "review_verdict_missing", 124))

            # 6. Transient fetch_failed on cursor_cloud refuses with _FETCH_NO_ANSWER and writes no receipt.
            before_count = len(recorded)
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(_prep_tuple(1700000010.0), None)), \
                    patch.object(cursor_cloud, "_cursor_review_head", return_value=(_SHA_REVIEW, None)), \
                    patch.object(cursor_cloud, "_verify_and_read_review_verdict", return_value=(None, "fetch_failed", None)):
                res = cursor_cloud.collect_cursor_cloud_review(ex, ledger=ledger, now=1700000010.0)
            self.assertEqual((res.outcome, res.reason, res.ledger_recorded), ("refused", cursor_cloud._FETCH_NO_ANSWER, False))
            self.assertEqual(len(recorded), before_count)

            # 7. Happy-path APPROVE verdict records completed receipt and report_path.
            approve_blob = f"VERDICT: APPROVE\nNONCE: {_NONCE}\nSHA: {_SHA_RECEIPT}\nL01: looks clean\n".encode("utf-8")
            with patch.object(cursor_cloud, "_prepare_collect", return_value=(_prep_tuple(1700000010.0), None)), \
                    patch.object(cursor_cloud, "_cursor_review_head", return_value=(_SHA_REVIEW, None)), \
                    patch.object(cursor_cloud, "_verify_and_read_review_verdict", return_value=(approve_blob, None, None)), \
                    patch.object(cursor_cloud, "_materialize_claude_review_verdict", return_value=("verdicts/v.json", None, None)), \
                    patch.object(cursor_cloud, "_record_collect_receipt", side_effect=lambda *a, **kw: (recorded.append(a[7]), None)[1]):
                res = cursor_cloud.collect_cursor_cloud_review(ex, ledger=ledger, now=1700000010.0)
            self.assertEqual(
                (res.outcome, res.approved, res.verdict, res.reason, res.commit, res.report_path, res.ledger_recorded),
                ("approve", True, "approve", "review_approved", _SHA_REVIEW, "verdicts/v.json", True),
            )
            self.assertEqual(recorded[-1]["report_path"], "verdicts/v.json")
            self.assertEqual(recorded[-1]["commit"], _SHA_REVIEW)


if __name__ == "__main__":
    unittest.main()
