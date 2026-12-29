import json
import math
import multiprocessing
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

try:
    from tests.synthetic_shapes import mail_address, tailnet_host
except ModuleNotFoundError:
    from synthetic_shapes import mail_address, tailnet_host  # type: ignore[no-redef]
from workro.ledger import EVENT_TYPES, Ledger, LedgerError, validate_event

# Assemble sensitive test payloads from neutral placeholders and fragments so
# repo boundary scanners never see literal credentials, emails, real names, or
# local paths in committed source.
_SK_TOKEN = "sk" + "-placeholder1234567890"
_GH_TOKEN = "gh" + "p_placeholder1234567890abcdef"
_AKIA_TOKEN = "AK" + "IAPLACEHOLDER00001"
_PEM_HEADER = "-----BEGIN RSA " + "PRIVATE" + " KEY-----"
_ASCII_EMAIL = "user-a" + "@" + "example.invalid"
_UNICODE_EMAIL = "\u7528\u6237a" + "@" + "\u793a\u4f8b.invalid"
_USERS_PATH = "/".join(["", "Us" + "ers", "user-a", "placeholder"])
_USERS_UNICODE_PATH = "/".join(["", "Us" + "ers", "\u7528\u6237a", "placeholder"])
_HOME_PATH = "/".join(["", "ho" + "me", "user-b", "placeholder"])
_PRIVATE_PATH = "/".join(["", "pri" + "vate", "var", "placeholder"])
_VAR_PATH = "/".join(["", "va" + "r", "tmp", "placeholder"])
_TILDE_PATH = "~" + "/.placeholder/key"
_TILDE_USER_PATH = "~" + "user-a/placeholder.txt"
_TILDE_UNICODE_PATH = "~" + "/\u6587\u6863/placeholder.txt"
_SK_UNICODE_TOKEN = "sk" + "-\u6d4b\u8bd51234"
_TS_NET_HOST = tailnet_host("host-placeholder", "")


def _append_many_worker(state_dir, worker_id, count):
    ledger = Ledger(state_dir)
    for i in range(count):
        ledger.append(
            {
                "type": "claim",
                "node": f"n-{worker_id}-{i}",
                "attempt": 1,
                "fence": worker_id * 1000 + i + 1,
                "account": "acct-a1",
            }
        )


def _batch_append_worker(state_dir, worker_id):
    ledger = Ledger(state_dir)
    events = [
        {
            "type": "claim",
            "node": f"b-{worker_id}-{i}",
            "attempt": 1,
            "fence": worker_id * 100 + i + 1,
            "account": "acct-a1",
        }
        for i in range(50)
    ]
    ledger.append_many(events)


class LedgerWhitelistAndSchemaTests(unittest.TestCase):
    def test_verification_results_are_bounded_and_scoped_to_vm_accept_receipts(self):
        item = {"exit_code": 0, "duration_ms": 25, "output_tail": "passed"}
        receipt = {"type": "receipt", "node_type": "vm_accept", "sha": "a" * 40,
                   "status": "completed", "exit_code": 0, "verification_results": [item]}
        self.assertEqual(validate_event(receipt), receipt)
        for changes in ({"node_type": "review"}, {"node_type": "implement"}, {"type": "submit"},
                        {"sha": "main"}, {"verification_results": [item] * 17},
                        {"verification_results": [{**item, "duration_ms": True}]},
                        {"verification_results": [{**item, "output_tail": "界" * 350}]},
                        {"verification_results": [{**item, "output_tail": _SK_TOKEN}]}):
            with self.subTest(fields=changes.keys()), self.assertRaises(LedgerError):
                validate_event({**receipt, **changes})

    def test_append_whitelist_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            event = {
                "type": "claim",
                "node": "n-task-1",
                "graph": "g-demo",
                "repo": "owner/demo",
                "node_type": "implement",
                "risk": "normal",
                "placement": "local",
                "agent": "codex",
                "model": "gpt-5.4",
                "effort": "high",
                "account": "acct-a1",
                "family": "openai",
                "attempt": 1,
                "fence": 1,
                "timestamp": 1700000000.5,
                "lease_until": 1700000600.5,
                "readings_state": "enough",
                "single_legal_candidate": True,
                "lock_wait_s": 0.25,
                "excluded": [{"cand": "acct-a2", "reason": "exhausted"}],
            }
            ledger.append(event)
            events = ledger.read_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["node"], "n-task-1")
            self.assertTrue(events[0]["single_legal_candidate"])
            self.assertAlmostEqual(events[0]["lock_wait_s"], 0.25)
            self.assertEqual(
                events[0]["excluded"], [{"cand": "acct-a2", "reason": "exhausted"}]
            )

    def test_all_plan_event_types_accepted(self):
        expected = {
            "handover",
            "supervisor_message",
            "graph_accepted",
            "graph_rejected",
            "claim",
            "route",
            "submit",
            "dispatch_failed",
            "dispatch_unknown",
            "receipt",
            "unknown_submitted",
            "review",
            "accept",
            "reject",
            "pr_opened",
            "pr_open_failed",
            "product_check",
            "merge",
            "cancel",
            "release",
            "worker_release",
            "gateway_usage",
        }
        self.assertEqual(EVENT_TYPES, expected)
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            for etype in sorted(expected):
                if etype in ("dispatch_failed", "dispatch_unknown"):
                    status = "pre_submit_failure" if etype == "dispatch_failed" else "submission_unknown"
                    ledger.append({"type": etype, "node": "n-1", "lane": "lane-1", "attempt": 1, "fence": 1, "reason": "fixture", "status": status})
                else:
                    ledger.append({"type": etype, "node": "n-1"})
            self.assertEqual(len(ledger.read_events()), len(expected))

    def test_dispatch_failed_and_dispatch_unknown_required_fields(self):
        for etype, status, wrong in (
            ("dispatch_failed", "pre_submit_failure", "submission_unknown"),
            ("dispatch_unknown", "submission_unknown", "pre_submit_failure"),
        ):
            base = {"type": etype, "node": "n-1", "lane": "lane-1", "attempt": 1, "fence": 1, "reason": "fixture", "status": status}
            self.assertEqual(validate_event(base), base)
            with_ev = dict(base, exit_code=7, sample_ref="term_1", branch="agy/n-1")
            self.assertEqual(validate_event(with_ev), with_ev)
            for key in ("node", "lane", "attempt", "fence", "reason", "status"):
                with self.subTest(etype=etype, missing=key):
                    with self.assertRaises(LedgerError):
                        validate_event({k: v for k, v in base.items() if k != key})
            for bad_patch in (
                {"status": wrong},
                {"status": "other"},
                {"attempt": 0},
                {"attempt": True},
                {"fence": 0},
                {"fence": "1"},
                {"lane": "   "},
                {"reason": ""},
                {"extra_field": "x"},
            ):
                with self.subTest(etype=etype, bad=bad_patch):
                    with self.assertRaises(LedgerError):
                        validate_event({**base, **bad_patch})

    def test_report_path_allows_relative_and_rejects_absolute_or_traversal(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            ledger.append({"type": "receipt", "node": "n-1", "report_path": "reports/n-1/attempt-1.json"})
            self.assertEqual(ledger.read_events()[0]["report_path"], "reports/n-1/attempt-1.json")
            for bad in ("/tmp/report.json", "../reports/a.json", "reports/../a.json", "~/report.json", "C:/report.json"):
                with self.subTest(bad=bad):
                    with self.assertRaises(LedgerError):
                        ledger.append({"type": "receipt", "node": "n-1", "report_path": bad})

    def test_worktree_path_allows_runtime_abs_path_and_rejects_relative_or_secrets(self):
        runtime_home_wt = "/" + "Us" + "ers/synth-op/orca/wt-1"
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            ledger.append({"type": "submit", "node": "n-1", "worktree_path": runtime_home_wt})
            self.assertEqual(ledger.read_events()[0]["worktree_path"], runtime_home_wt)
            for bad in ("relative/wt", "/tmp/../escape", "~/wt", "", " /tmp/wt", f"/tmp/{'sk' + '-secret123456'}"):
                with self.subTest(bad=bad):
                    with self.assertRaises(LedgerError):
                        ledger.append({"type": "submit", "node": "n-1", "worktree_path": bad})

    def test_review_submit_rejects_worktree_path_and_accepts_worktree_handle(self):
        runtime_home_wt = "/" + "Us" + "ers/synth-op/orca/wt-rev"
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            ledger.append({"type": "submit", "node": "rev-1", "node_type": "review", "worktree_handle": "wt_0123456789abcdef"})
            self.assertEqual(ledger.read_events()[0]["worktree_handle"], "wt_0123456789abcdef")
            with self.assertRaises(LedgerError):
                ledger.append({"type": "submit", "node": "rev-1", "node_type": "review", "worktree_path": runtime_home_wt})
            for bad_handle in (runtime_home_wt, "a/b", "wt..1", "~/wt", "", " wt_1", _SK_TOKEN, _ASCII_EMAIL):
                with self.subTest(bad_handle=bad_handle):
                    with self.assertRaises(LedgerError):
                        ledger.append({"type": "submit", "node": "rev-1", "node_type": "review", "worktree_handle": bad_handle})

    def test_cloud_review_closed_fields_validation(self):
        good_nonce = "0123456789abcdef01234567"
        good_sha = "a" * 40
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            ledger.append(
                {
                    "type": "submit",
                    "node": "rev-1",
                    "node_type": "review",
                    "branch": f"cursor/rv-rev-1-{good_nonce}",
                    "review_nonce": good_nonce,
                    "receipt_sha": good_sha,
                    "dispatched_agent_id": "bc_synth_rev1",
                    "review_verdict_file": "REVIEW_VERDICT.txt",
                    "expires_at": 1700001800.0,
                }
            )
            ledger.append(
                {
                    "type": "receipt",
                    "node": "rev-1",
                    "node_type": "review",
                    "review_nonce": good_nonce,
                    "receipt_sha": good_sha,
                    "dispatched_agent_id": "bc_synth_rev1",
                    "review_verdict": "reject",
                    "review_findings": ["line 1:\tcheck edge case\nmore detail", "line 2: missing guard"],
                    "exit_code": 0,
                }
            )
            events = ledger.read_events()
            self.assertEqual(events[0]["review_nonce"], good_nonce)
            self.assertEqual(events[0]["receipt_sha"], good_sha)
            self.assertEqual(events[0]["dispatched_agent_id"], "bc_synth_rev1")
            self.assertEqual(events[0]["review_verdict_file"], "REVIEW_VERDICT.txt")
            self.assertEqual(events[1]["review_verdict"], "reject")
            self.assertEqual(events[1]["review_findings"], ["line 1:\tcheck edge case\nmore detail", "line 2: missing guard"])

            bad_events = [
                # Wrong event types or missing/non-review node_type for all 6 review keys
                {"type": "handover", "node": "rev-1", "review_verdict": "approve"},
                {"type": "handover", "node": "rev-1", "node_type": "review", "review_nonce": good_nonce},
                {"type": "claim", "node": "rev-1", "node_type": "review", "receipt_sha": good_sha},
                {"type": "route", "node": "rev-1", "node_type": "review", "dispatched_agent_id": "bc_1"},
                {"type": "accept", "node": "rev-1", "node_type": "review", "review_verdict_file": "REVIEW_VERDICT.txt"},
                {"type": "submit", "node": "rev-1", "review_verdict_file": "REVIEW_VERDICT.txt"},
                {"type": "submit", "node": "impl-1", "node_type": "implement", "review_nonce": good_nonce, "expires_at": 1700001800.0},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict": "approve"},
                {"type": "unknown_submitted", "node": "rev-1", "node_type": "review", "review_verdict": "reject"},
                {"type": "review", "node": "rev-1", "node_type": "review", "review_verdict": "approve"},
                {"type": "review", "node": "rev-1", "node_type": "review", "review_findings": ["bad"]},
                # Missing/invalid expires_at on review submit
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": good_nonce},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": good_nonce, "expires_at": "2026-12-10T10:00:00Z"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": good_nonce, "expires_at": -1},
                # Bad review_nonce formats
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": "0123456789abcdef012345", "expires_at": 1700001800.0},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": "0123456789abcdef012345678", "expires_at": 1700001800.0},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": "0123456789ABCDEF01234567", "expires_at": 1700001800.0},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_nonce": "g" * 24, "expires_at": 1700001800.0},
                # Bad receipt_sha formats
                {"type": "submit", "node": "rev-1", "node_type": "review", "receipt_sha": "0" * 40},
                {"type": "submit", "node": "rev-1", "node_type": "review", "receipt_sha": "a" * 39},
                {"type": "submit", "node": "rev-1", "node_type": "review", "receipt_sha": "A" * 40},
                # Bad dispatched_agent_id formats
                {"type": "submit", "node": "rev-1", "node_type": "review", "dispatched_agent_id": "../bad"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "dispatched_agent_id": _SK_TOKEN},
                # Bad review_verdict_file formats (spaces, slashes, traversal, absolute, controls)
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "plain prose without slash or colon"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "sub/verdict.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "/abs/verdict.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "../escape.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "a..b.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": ".hidden.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "V\u009b.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "V\u200e.txt"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_verdict_file": "V\u2028.txt"},
                # Bad review_verdict & review_findings
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_verdict": "maybe"},
                {"type": "submit", "node": "rev-1", "node_type": "review", "review_findings": ["bad"]},
                {"type": "receipt", "node": "impl-1", "node_type": "implement", "review_findings": ["bad"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": []},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["bad\x00char"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["bad\x1b[31m"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["bad\rcr"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["c1\u009bseq"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["bidi\u202e"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["line\u2028sep"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["para\u2029sep"]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": [_SK_TOKEN]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["x" * 401]},
                {"type": "receipt", "node": "rev-1", "node_type": "review", "review_findings": ["a"] * 61},
            ]
            for bad in bad_events:
                with self.subTest(bad=bad):
                    with self.assertRaises(LedgerError):
                        ledger.append(bad)
            with self.assertRaisesRegex(
                LedgerError, r"disallowed control or format character in field 'review_findings'"
            ):
                ledger.append(
                    {
                        "type": "receipt",
                        "node": "rev-1",
                        "node_type": "review",
                        "review_findings": ["first clean line", "second\u2028line"],
                    }
                )

    def test_review_findings_rejects_all_sensitive_patterns_and_keeps_ask_lines_secret_only(self):
        gh_pat_token = "github_" + "pat_placeholder1234567890"
        with tempfile.TemporaryDirectory() as raw_d:
            ledger = Ledger(os.path.realpath(raw_d))
            clean_findings = [
                "src/workro/ledger.py:445:\tcheck sensitive guard\nkeep ask_lines scoped",
                "tests/test_ledger.py: verify repo-relative paths and task-1 identifiers",
            ]
            clean_event = {
                "type": "receipt",
                "node": "rev-clean",
                "node_type": "review",
                "review_verdict": "reject",
                "review_findings": clean_findings,
                "exit_code": 0,
            }
            ledger.append(clean_event)
            self.assertEqual(ledger.read_events()[-1]["review_findings"], clean_findings)

            sensitive_cases = (
                ("email", _ASCII_EMAIL),
                ("email", _UNICODE_EMAIL),
                ("abs_path", _USERS_PATH),
                ("abs_path", _USERS_UNICODE_PATH),
                ("abs_path", _HOME_PATH),
                ("abs_path", _PRIVATE_PATH),
                ("abs_path", _VAR_PATH),
                ("tilde_path", _TILDE_PATH),
                ("tilde_path", _TILDE_USER_PATH),
                ("tilde_path", _TILDE_UNICODE_PATH),
                ("tailnet_host", _TS_NET_HOST),
                ("secret_sk", _SK_TOKEN),
                ("secret_sk", _SK_UNICODE_TOKEN),
                ("secret_github", _GH_TOKEN),
                ("secret_github", gh_pat_token),
                ("secret_akia", _AKIA_TOKEN),
                ("secret_private_key", _PEM_HEADER),
            )
            for pat_kind, payload in sensitive_cases:
                with self.subTest(field="review_findings", pat_kind=pat_kind, payload=payload):
                    with self.assertRaisesRegex(
                        LedgerError,
                        rf"sensitive value \({pat_kind}\) rejected in field 'review_findings'",
                    ):
                        ledger.append(
                            {
                                "type": "receipt",
                                "node": "rev-bad",
                                "node_type": "review",
                                "review_findings": ["src/workro/ledger.py: ok", f"detail:\t{payload}\nend"],
                            }
                        )

            secret_cases = (
                ("secret_sk", _SK_TOKEN),
                ("secret_sk", _SK_UNICODE_TOKEN),
                ("secret_github", _GH_TOKEN),
                ("secret_github", gh_pat_token),
                ("secret_akia", _AKIA_TOKEN),
                ("secret_private_key", _PEM_HEADER),
            )
            for pat_kind, payload in secret_cases:
                with self.subTest(field="ask_lines", pat_kind=pat_kind, payload=payload):
                    with self.assertRaisesRegex(
                        LedgerError,
                        rf"sensitive value \({pat_kind}\) rejected in field 'ask_lines'",
                    ):
                        ledger.append(
                            {
                                "type": "receipt",
                                "node": "impl-ask-bad",
                                "exit_code": 20,
                                "ask_lines": [f"question: {payload}"],
                            }
                        )

            ask_non_secret = {
                "type": "receipt",
                "node": "impl-ask-ok",
                "exit_code": 20,
                "ask_lines": [
                    f"contact {_ASCII_EMAIL}",
                    f"path {_USERS_PATH}",
                    f"tilde {_TILDE_PATH}",
                    f"host {_TS_NET_HOST}",
                ],
            }
            ledger.append(ask_non_secret)
            self.assertEqual(ledger.read_events()[-1]["ask_lines"], ask_non_secret["ask_lines"])

    def test_usage_schema_accepts_present_and_unavailable_and_rejects_malformed(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            ledger.append({"type": "receipt", "node": "n-1", "usage": {"input_tokens": 1200, "output_tokens": 350, "cost_usd": 0.0125, "duration_s": 4.5, "source": "worker_report"}})
            ledger.append({"type": "receipt", "node": "n-2", "usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0, "duration_s": 0.0, "source": "executor"}})
            ledger.append({"type": "receipt", "node": "n-3", "usage": {"duration_s": 1.25, "source": "unavailable"}})
            events = ledger.read_events()
            self.assertEqual(events[0]["usage"]["input_tokens"], 1200)
            self.assertEqual(events[2]["usage"], {"duration_s": 1.25, "source": "unavailable"})
            bad_usages = (
                None, "unavailable", [], {},
                {"extra": 1}, {"input_tokens": -1}, {"input_tokens": 1.5}, {"input_tokens": True},
                {"output_tokens": "10"}, {"cost_usd": -0.01}, {"cost_usd": math.nan}, {"cost_usd": math.inf},
                {"cost_usd": False}, {"duration_s": -1}, {"duration_s": math.inf},
                {"source": ""}, {"source": _USERS_PATH}, {"source": _SK_TOKEN}, {"source": None},
            )
            for bad in bad_usages:
                with self.subTest(bad=bad):
                    with self.assertRaises(LedgerError):
                        ledger.append({"type": "receipt", "node": "n-bad", "usage": bad})

    def test_invalid_event_type_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            for bad in (None, "", "heartbeat", "debug", 123):
                with self.assertRaises(LedgerError):
                    ledger.append({"type": bad, "node": "n-1"})

    def test_unknown_top_level_key_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            with self.assertRaises(LedgerError):
                ledger.append({"type": "claim", "node": "n-1", "task_text": "hello"})

    def test_undeclared_nested_dict_or_list_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            # Scalar fields cannot hide nested dicts or lists
            with self.assertRaises(LedgerError):
                ledger.append({"type": "claim", "node": {"nested": "n-1"}})
            with self.assertRaises(LedgerError):
                ledger.append({"type": "claim", "node": ["n-1"]})
            with self.assertRaises(LedgerError):
                ledger.append({"type": "route", "reason": {"detail": "x"}})
            with self.assertRaises(LedgerError):
                ledger.append({"type": "route", "reason": ["exhausted"]})

    def test_nested_excluded_validates_keys_and_types_recursively(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            # Undeclared key inside declared nested dict
            with self.assertRaises(LedgerError):
                ledger.append(
                    {
                        "type": "route",
                        "node": "n-1",
                        "excluded": [
                            {"cand": "acct-a1", "reason": "exhausted", "extra": "bad"}
                        ],
                    }
                )
            # Missing required sub-key
            with self.assertRaises(LedgerError):
                ledger.append(
                    {
                        "type": "route",
                        "node": "n-1",
                        "excluded": [{"cand": "acct-a1"}],
                    }
                )
            # Nested container inside sub-key
            with self.assertRaises(LedgerError):
                ledger.append(
                    {
                        "type": "route",
                        "node": "n-1",
                        "excluded": [{"cand": "acct-a1", "reason": {"raw": "x"}}],
                    }
                )
            # Non-list excluded
            with self.assertRaises(LedgerError):
                ledger.append(
                    {
                        "type": "route",
                        "node": "n-1",
                        "excluded": {"cand": "acct-a1", "reason": "exhausted"},
                    }
                )
            # Sensitive string inside nested sub-key
            with self.assertRaises(LedgerError):
                ledger.append(
                    {
                        "type": "route",
                        "node": "n-1",
                        "excluded": [{"cand": _ASCII_EMAIL, "reason": "exhausted"}],
                    }
                )

    def test_section_18_whitelist_fields_type_and_value_checks(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            # Valid values
            ledger.append(
                {
                    "type": "route",
                    "node": "n-1",
                    "single_legal_candidate": False,
                    "lock_wait_s": 0,
                }
            )
            ledger.append(
                {
                    "type": "route",
                    "node": "n-2",
                    "single_legal_candidate": True,
                    "lock_wait_s": 1.75,
                }
            )
            # Invalid single_legal_candidate types
            for bad_bool in ("true", 1, 0, None, []):
                with self.assertRaises(LedgerError):
                    ledger.append(
                        {"type": "route", "node": "n-1", "single_legal_candidate": bad_bool}
                    )
            # Invalid lock_wait_s types and values
            for bad_wait in (-0.1, -1, True, False, "1.5", None, math.nan, math.inf):
                with self.assertRaises(LedgerError):
                    ledger.append(
                        {"type": "route", "node": "n-1", "lock_wait_s": bad_wait}
                    )

    def test_field_type_and_value_validation(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            bad_events = [
                {"type": "claim", "node": ""},
                {"type": "claim", "node": None},
                {"type": "claim", "node": 123},
                {"type": "claim", "node": "n-1", "attempt": 0},
                {"type": "claim", "node": "n-1", "attempt": -1},
                {"type": "claim", "node": "n-1", "attempt": True},
                {"type": "claim", "node": "n-1", "attempt": "1"},
                {"type": "claim", "node": "n-1", "fence": 0},
                {"type": "claim", "node": "n-1", "fence": False},
                {"type": "claim", "node": "n-1", "fence": 1.5},
                {"type": "claim", "node": "n-1", "risk": "extreme"},
                {"type": "claim", "node": "n-1", "node_type": "bogus"},
                {"type": "claim", "node": "n-1", "readings_state": "maybe"},
                {"type": "claim", "node": "n-1", "exit_code": True},
                {"type": "claim", "node": "n-1", "pr": 0},
                {"type": "claim", "node": "n-1", "pr_number": -3},
                {"type": "claim", "node": "n-1", "timestamp": -5},
                {"type": "claim", "node": "n-1", "timestamp": True},
                {"type": "claim", "node": "n-1", "timestamp": math.nan},
                {"type": "claim", "node": "n-1", "lease_until": math.inf},
            ]
            for ev in bad_events:
                with self.assertRaises(LedgerError, msg=f"expected failure for {ev!r}"):
                    ledger.append(ev)

    def test_sensitive_strings_rejected_before_serialization_including_non_ascii(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            sensitive_values = [
                _SK_TOKEN,
                _GH_TOKEN,
                _AKIA_TOKEN,
                _PEM_HEADER,
                _ASCII_EMAIL,
                _UNICODE_EMAIL,
                _USERS_PATH,
                _USERS_UNICODE_PATH,
                _HOME_PATH,
                _PRIVATE_PATH,
                _VAR_PATH,
                _TILDE_PATH,
                _TILDE_USER_PATH,
                _TILDE_UNICODE_PATH,
                _SK_UNICODE_TOKEN,
                _TS_NET_HOST,
                "prefix " + _USERS_UNICODE_PATH + " suffix",
                "prefix " + _TILDE_UNICODE_PATH,
            ]
            for val in sensitive_values:
                with self.assertRaises(
                    LedgerError, msg=f"expected sensitive value rejected: {val!r}"
                ):
                    ledger.append({"type": "claim", "node": "n-1", "reason": val})

    def test_benign_words_containing_sk_hyphen_not_false_positive(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            for safe_id in ("task-1", "n-risk-high", "disk-space-check"):
                ledger.append({"type": "claim", "node": safe_id, "attempt": 1, "fence": 1})
            self.assertEqual(len(ledger.read_events()), 3)

    def test_append_many_is_atomic_on_validation_failure(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            with self.assertRaises(LedgerError):
                ledger.append_many(
                    [
                        {"type": "claim", "node": "n-1", "attempt": 1, "fence": 1},
                        {"type": "claim", "node": "n-2", "secret": "oops"},
                    ]
                )
            self.assertEqual(ledger.read_events(), [])


class LedgerStateDirAndConcurrencyTests(unittest.TestCase):
    def test_rejects_state_dir_inside_current_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = os.path.realpath(os.path.join(tmp, "synthetic-repo"))
            os.makedirs(repo_root)
            subprocess.run(["git", "init", "-q", repo_root], check=True)
            candidate = os.path.join(repo_root, ".state")
            with self.assertRaises(LedgerError):
                Ledger(candidate)
            self.assertFalse(os.path.exists(candidate))

    def test_rejects_state_dir_inside_any_git_work_tree_and_git_worktree_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Standard git repo with .git directory
            repo_dir = os.path.join(tmp, "some_repo")
            os.makedirs(repo_dir)
            subprocess.run(
                ["git", "init", "-q", repo_dir],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            nested = os.path.join(repo_dir, "sub", "state")
            with self.assertRaises(LedgerError):
                Ledger(repo_dir)
            with self.assertRaises(LedgerError):
                Ledger(nested)
            self.assertFalse(os.path.exists(nested))

            # Linked worktree where .git is a file
            wt_dir = os.path.join(tmp, "linked_wt")
            os.makedirs(wt_dir)
            with open(os.path.join(wt_dir, ".git"), "w", encoding="utf-8") as fh:
                fh.write("gitdir: ../some_repo/.git/worktrees/linked_wt\n")
            wt_nested = os.path.join(wt_dir, "state")
            with self.assertRaises(LedgerError):
                Ledger(wt_nested)
            self.assertFalse(os.path.exists(wt_nested))

            # Symlink pointing into a git repo
            link_path = os.path.join(tmp, "sym_into_repo")
            os.symlink(repo_dir, link_path)
            with self.assertRaises(LedgerError):
                Ledger(os.path.join(link_path, "state"))

    def test_empty_env_var_falls_back_to_isolated_home_default(self):
        with tempfile.TemporaryDirectory() as fake_home:
            with patch.dict(os.environ, {"HOME": fake_home, "WORKRO_STATE_DIR": ""}):
                ledger = Ledger()
                expected = os.path.realpath(
                    os.path.join(fake_home, ".local", "state", "workro")
                )
                self.assertEqual(os.path.realpath(ledger.state_dir), expected)

                # Whitespace-only env var also falls back
                os.environ["WORKRO_STATE_DIR"] = "   "
                ledger2 = Ledger()
                self.assertEqual(os.path.realpath(ledger2.state_dir), expected)

                # Unset env var also falls back
                os.environ.pop("WORKRO_STATE_DIR", None)
                ledger3 = Ledger()
                self.assertEqual(os.path.realpath(ledger3.state_dir), expected)

    def test_two_processes_append_without_interleaving(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = multiprocessing.get_context("spawn")
            procs = [
                ctx.Process(target=_append_many_worker, args=(d, wid, 200))
                for wid in range(2)
            ]
            for p in procs:
                p.start()
            for p in procs:
                p.join()
                self.assertEqual(p.exitcode, 0)
            with open(os.path.join(d, "ledger.jsonl"), "r", encoding="utf-8") as f:
                lines = f.readlines()
            self.assertEqual(len(lines), 400)
            nodes = set()
            for line in lines:
                obj = json.loads(line)
                self.assertIsInstance(obj, dict)
                nodes.add(obj["node"])
            self.assertEqual(len(nodes), 400)

    def test_two_processes_batch_append_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            ctx = multiprocessing.get_context("spawn")
            procs = [
                ctx.Process(target=_batch_append_worker, args=(d, wid))
                for wid in range(2)
            ]
            for p in procs:
                p.start()
            for p in procs:
                p.join()
                self.assertEqual(p.exitcode, 0)
            ledger = Ledger(d)
            events = ledger.read_events()
            self.assertEqual(len(events), 100)
            # Each batch of 50 must be contiguous (no interleaving across atomic batch)
            first_prefix = events[0]["node"].split("-")[1]
            self.assertTrue(
                all(e["node"].startswith(f"b-{first_prefix}-") for e in events[:50])
            )
            second_prefix = "1" if first_prefix == "0" else "0"
            self.assertTrue(
                all(e["node"].startswith(f"b-{second_prefix}-") for e in events[50:])
            )


class LedgerEmailPatternTimingTests(unittest.TestCase):
    def test_ledger_email_pattern_linear_on_long_digit_dot_run(self):
        run = ("1234567890." * 20000)[:200000]
        self.assertNotIn("@", run)
        start = time.perf_counter()
        validate_event({"type": "receipt", "node": "n-1", "reason": run})
        # Linear scanning of 200 KB takes milliseconds; quadratic/catastrophic
        # backtracking on this input takes over a minute. A generous cap keeps
        # the regression check while tolerating slow or loaded CI runners.
        self.assertLess(time.perf_counter() - start, 5.0)
        for shape in (
            mail_address(),
            mail_address("synth.op"),
            mail_address("synth+tag"),
            mail_address("synth-ü", "例え.example.invalid"),
            "see " + mail_address("a.b+c") + " here",
        ):
            with self.subTest(shape=shape):
                with self.assertRaises(LedgerError):
                    validate_event({"type": "receipt", "node": "n-1", "reason": shape})


class LedgerRuleBindingAndLoadTelemetryTests(unittest.TestCase):
    def test_rules_digest_and_local_load_fields_validate_and_roundtrip(self):
        digest = "a" * 64
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            submit_ev = {
                "type": "submit",
                "node": "n-1",
                "attempt": 1,
                "fence": 1,
                "state": "submitted",
                "status": "submitted",
                "rules_digest": digest,
                "local_load_before": {"loadavg": [1.0, 2.0, 3.0], "writer_processes": 2},
            }
            receipt_ev = {
                "type": "receipt",
                "node": "n-1",
                "attempt": 1,
                "fence": 1,
                "state": "completed",
                "status": "completed",
                "exit_code": 0,
                "rules_digest": digest,
                "local_load_delta": {"loadavg": [-0.5, 0.25, 0.0], "writer_processes": -1},
            }
            receipt_null_ev = {
                "type": "receipt",
                "node": "n-2",
                "attempt": 1,
                "fence": 1,
                "state": "completed",
                "status": "completed",
                "exit_code": 0,
                "local_load_delta": {"loadavg": None, "writer_processes": None},
            }
            ledger.append_many([submit_ev, receipt_ev, receipt_null_ev])
            events = ledger.read_events()
            self.assertEqual(events, [submit_ev, receipt_ev, receipt_null_ev])

    def test_invalid_rules_digest_and_local_load_rejected(self):
        for bad_digest in ("", "A" * 64, "a" * 63, "a" * 65, "g" * 64, 123, None):
            with self.subTest(bad_digest=bad_digest):
                with self.assertRaises(LedgerError):
                    validate_event({"type": "submit", "node": "n-1", "rules_digest": bad_digest})
        for bad_before in (
            None,
            {},
            {"loadavg": [-0.1, 0.0, 0.0], "writer_processes": 0},
            {"loadavg": [1.0, 2.0, 3.0], "writer_processes": -1},
            {"loadavg": [1.0, 2.0], "writer_processes": 0},
            {"loadavg": [1.0, float("nan"), 3.0], "writer_processes": 0},
            {"loadavg": [1.0, 2.0, 3.0], "writer_processes": True},
            {"loadavg": [1.0, 2.0, 3.0], "writer_processes": 0, "extra": 1},
        ):
            with self.subTest(bad_before=bad_before):
                with self.assertRaises(LedgerError):
                    validate_event({"type": "submit", "node": "n-1", "local_load_before": bad_before})
        for bad_delta in (
            None,
            {"loadavg": [1.0, 2.0], "writer_processes": 0},
            {"loadavg": [1.0, float("inf"), 3.0], "writer_processes": 0},
            {"loadavg": [True, 0.0, 0.0], "writer_processes": 0},
            {"loadavg": [0.0, 0.0, 0.0], "writer_processes": False},
        ):
            with self.subTest(bad_delta=bad_delta):
                with self.assertRaises(LedgerError):
                    validate_event({"type": "receipt", "node": "n-1", "local_load_delta": bad_delta})

    def test_old_ledger_without_rules_digest_or_local_load_fields_still_loads(self):
        from workro import dispatch as workro_dispatch, remote_dispatch

        legacy_events = [
            {"type": "claim", "node": "n-old", "attempt": 1, "fence": 1, "agent": "codex"},
            {
                "type": "route", "node": "n-old", "attempt": 1, "fence": 1,
                "placement": "vm_pro", "lane": "codex-vm", "agent": "codex",
                "model": "gpt-5.4", "effort": "high", "account": "acct-a1", "family": "openai",
            },
            {
                "type": "submit", "node": "n-old", "graph": "g-old", "feature": "g-old",
                "node_type": "implement", "placement": "vm_pro", "lane": "codex-vm",
                "agent": "codex", "model": "gpt-5.4", "effort": "high",
                "account": "acct-a1", "family": "openai", "attempt": 1, "fence": 1,
                "repo": "example/synth-repo", "sha": "a" * 40, "branch": "agy/g-old",
                "sample_ref": "term_old_1", "state": "submitted", "status": "submitted",
                "timestamp": 1700000000.0,
            },
        ]
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(d)
            with open(ledger.path, "w", encoding="utf-8") as fh:
                for ev in legacy_events:
                    fh.write(json.dumps(ev) + "\n")
            loaded = ledger.read_events()
            self.assertEqual(len(loaded), 3)
            for ev in loaded:
                self.assertEqual(validate_event(ev), ev)
                self.assertNotIn("rules_digest", ev)
                self.assertNotIn("local_load_before", ev)
                self.assertNotIn("local_load_delta", ev)
            replayed = workro_dispatch.replay_ledger_nodes(loaded)
            self.assertEqual(replayed["n-old"]["state"], "claimed")
            ex, placement, err = remote_dispatch.load_submitted_remote_execution(loaded, "n-old")
            self.assertIsNone(err)
            self.assertEqual(placement, "vm_pro")
            assert ex is not None
            self.assertIsNone(ex.rules_digest)


if __name__ == "__main__":
    unittest.main()
