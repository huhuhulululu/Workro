"""Regression tests for Sprint-9 hardened export redaction (src/workro/export.py)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import unittest
from typing import Any, Dict, List, Optional, Tuple

from tests.synthetic_shapes import (
    linux_home_path,
    macos_home_path,
    mail_address,
    private_host,
    private_ipv4,
    tailnet_host,
    tilde_home_path,
    windows_home_path,
)
from workro.export import _read_ledger_events, _sanitize_event, export, export_json
from workro.ledger import Ledger


def _ph(value: str) -> str:
    """Deterministic allow-list placeholder for a non-safe free-text string."""
    return "redacted:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _write_raw_ledger(state_dir: str, events: List[Dict[str, Any]]) -> None:
    path = os.path.join(state_dir, "ledger.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=True, separators=(",", ":")) + "\n")


def _export_both(events: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any], str]:
    with tempfile.TemporaryDirectory() as raw_dir:
        state_dir = os.path.realpath(raw_dir)
        _write_raw_ledger(state_dir, events)
        raw_text = json.dumps(Ledger(state_dir).read_events(), sort_keys=True)
        _, sanitized = _read_ledger_events(state_dir)
        doc = export(state_dir)
        summary_json = export_json(state_dir)
        return sanitized, raw_text, doc, summary_json


def _merged_events(
    hid: str,
    *,
    pr_number: int = 10,
    extra_handover: Optional[Dict[str, Any]] = None,
    extra_receipt: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    handover: Dict[str, Any] = {
        "type": "handover",
        "node": hid,
        "repo": "owner/repo-s9",
        "timestamp": "2026-12-17T01:00:00Z",
    }
    if extra_handover:
        handover.update(extra_handover)
    receipt: Dict[str, Any] = {
        "type": "receipt",
        "node": hid,
        "attempt": 1,
        "fence": 1,
        "status": "completed",
        "exit_code": 0,
        "timestamp": "2026-12-17T01:05:00Z",
    }
    if extra_receipt:
        receipt.update(extra_receipt)
    return [
        handover,
        receipt,
        {
            "type": "pr_opened",
            "node": hid,
            "repo": "owner/repo-s9",
            "pr_number": pr_number,
            "status": "opened",
            "timestamp": "2026-12-17T01:10:00Z",
        },
        {
            "type": "merge",
            "repo": "owner/repo-s9",
            "pr_number": pr_number,
            "status": "merged",
            "exit_code": 0,
            "timestamp": "2026-12-17T01:20:00Z",
        },
    ]


# Assemble synthetic secret fixtures dynamically so static leak scanners never see literal tokens.
_SYNTH_SK = "sk" + "-proj-synth0export0redaction001"
_SYNTH_GHP = "gh" + "p_" + "synth0export0token0001"
_SYNTH_GHPAT = "github_" + "pat_" + "synth0export0token0002"
_SYNTH_AKIA = "AK" + "IA" + "0123456789ABCDEF"
_SYNTH_AIZA = "AI" + "za" + "SySynthExportKey01234567"
_SYNTH_SLACK = "xo" + "xb-" + "1234567890-synth-token"
_SYNTH_GITLAB = "gl" + "pat-" + "synth0export0token01"
_SYNTH_JWT = ".".join(
    (
        "ey" + "JhbGciOiJIUzI1NiJ9",
        "ey" + "JzdWIiOiJzeW50aC11c2VyIn0",
        "SynthSig0123456789abcdef",
    )
)
_SYNTH_HEX32 = hashlib.md5(b"s9-synthetic-hex-secret").hexdigest()
_SYNTH_HEX64 = hashlib.sha256(b"s9-synthetic-sha256-secret").hexdigest()
_SYNTH_B64_PADDED = base64.b64encode(b"s9-synthetic-secret-payload-bytes").decode("ascii")
_SYNTH_B64_URL = base64.urlsafe_b64encode(b"s9-synthetic-urlsafe-secret-data!").decode("ascii").rstrip("=")
_SYNTH_HIGH_ENTROPY = "".join(
    (
        "K9mP", "qR2v", "X8zL", "4nB7", "cF1d", "G6hJ", "3wT5", "yU0s", "Ae3N",
    )
)
_SYNTH_PEM_HEAD = "-----" + "BEGIN RSA " + "PRI" + "VATE " + "KE" + "Y-----"
_SYNTH_PEM_TAIL = "-----" + "END RSA " + "PRI" + "VATE " + "KE" + "Y-----"
_SYNTH_PEM_BODY = base64.b64encode(b"synthetic-pem-key-material-not-real-012345").decode("ascii")
_SYNTH_PEM_BLOCK = f"{_SYNTH_PEM_HEAD}\n{_SYNTH_PEM_BODY}\n{_SYNTH_PEM_TAIL}"


class Sprint9ExportRedactionTests(unittest.TestCase):
    def test_reason_colon_strips_free_text_and_preserves_stable_code(self) -> None:
        unix_path = macos_home_path("synth-op", "private", "runner.py")
        events = [
            {
                "type": "handover",
                "node": "h-reason",
                "repo": "owner/repo-s9",
                "timestamp": "2026-12-17T01:00:00Z",
            },
            {
                "type": "receipt",
                "node": "h-reason",
                "attempt": 1,
                "fence": 1,
                "status": "failed",
                "exit_code": 1,
                "reason": f"failed: {unix_path}",
                "timestamp": "2026-12-17T01:01:00Z",
            },
            {
                "type": "receipt",
                "node": "h-reason",
                "attempt": 1,
                "fence": 1,
                "status": "failed",
                "exit_code": 1,
                "reason": f"failed: {_SYNTH_SK}",
                "timestamp": "2026-12-17T01:02:00Z",
            },
            {
                "type": "receipt",
                "node": "h-reason",
                "attempt": 1,
                "fence": 1,
                "status": "failed",
                "exit_code": 1,
                "reason": "before_submit_point:orca_probe_failed:private-detail",
                "timestamp": "2026-12-17T01:03:00Z",
            },
            {
                "type": "route",
                "node": "h-reason",
                "reason": "routed",
                "excluded": [{"cand": "lane-a", "reason": "quota: secret-tenant-note"}],
                "timestamp": "2026-12-17T01:04:00Z",
            },
        ]
        sanitized, raw_text, doc, summary_json = _export_both(events)
        sanitized_json = json.dumps(sanitized, sort_keys=True)

        for secret in (unix_path, _SYNTH_SK, "orca_probe_failed", "private-detail", "secret-tenant-note"):
            self.assertIn(secret, raw_text)
            self.assertNotIn(secret, sanitized_json)
            self.assertNotIn(secret, summary_json)

        self.assertEqual(sanitized[1]["reason"], "failed")
        self.assertEqual(sanitized[2]["reason"], "failed")
        self.assertEqual(sanitized[3]["reason"], "before_submit_point")
        self.assertEqual(sanitized[4]["excluded"], [{"cand": "lane-a", "reason": "quota"}])
        self.assertEqual(doc["handovers"][0]["handover_id"], "h-reason")

    def test_before_submit_point_reason_colon_still_skips_rework_count(self) -> None:
        events = [
            {"type": "handover", "node": "h-bsp", "timestamp": 100},
            {"type": "claim", "node": "h-bsp", "attempt": 1, "fence": 1},
            {
                "type": "receipt",
                "node": "h-bsp",
                "attempt": 1,
                "fence": 1,
                "status": "failed",
                "exit_code": 1,
                "reason": "before_submit_point:probe_secret_flag",
            },
            {"type": "claim", "node": "h-bsp", "attempt": 2, "fence": 2},
        ]
        sanitized, raw_text, doc, summary_json = _export_both(events)
        self.assertIn("probe_secret_flag", raw_text)
        self.assertNotIn("probe_secret_flag", json.dumps(sanitized, sort_keys=True))
        self.assertNotIn("probe_secret_flag", summary_json)
        self.assertEqual(sanitized[2]["reason"], "before_submit_point")
        self.assertEqual(doc["handovers"][0]["rework_rounds"], 0)

    def test_absolute_filesystem_paths_redacted_across_all_variants(self) -> None:
        unix_home = macos_home_path("synth-op", "workspace", "secret.py")
        unix_opt = "/opt/private-org/workro/secret.sh"
        unix_custom = "/srv/internal-app/config.json"
        win_drive = windows_home_path("synth-op", "repo", "secret.txt")
        win_fwd = "D:/private-drive/keys/app.cfg"
        unc_path = "\\\\fileserver\\private-share\\secret.dat"
        tilde_path = tilde_home_path(".config", "workro", "secret.env")
        tilde_user = "~synth-op/.ssh/config"
        file_uri = f"file://{linux_home_path('synth-op', 'repo', 'secret.md')}"

        samples = [
            ("unix_home", f"checked {unix_home} ok", unix_home, "checked ", " ok"),
            ("unix_opt", f"exec {unix_opt} done", unix_opt, "exec ", " done"),
            ("unix_custom", f"loaded {unix_custom} ready", unix_custom, "loaded ", " ready"),
            ("win_drive", f"opened {win_drive} ok", win_drive, "opened ", " ok"),
            ("win_fwd", f"read {win_fwd} ok", win_fwd, "read ", " ok"),
            ("unc", f"mounted {unc_path} ok", unc_path, "mounted ", " ok"),
            ("tilde", f"config {tilde_path} loaded", tilde_path, "config ", " loaded"),
            ("tilde_user", f"ssh {tilde_user} skipped", tilde_user, "ssh ", " skipped"),
            ("file_uri", f"uri {file_uri} parsed", file_uri, "uri ", " parsed"),
        ]
        for label, note, secret, _stable_prefix, _stable_suffix in samples:
            with self.subTest(path_kind=label):
                events = _merged_events(f"h-path-{label}", extra_receipt={"note": note})
                sanitized, raw_text, doc, summary_json = _export_both(events)
                sanitized_json = json.dumps(sanitized, sort_keys=True)
                json_secret = json.dumps(secret)[1:-1]
                self.assertIn(json_secret, raw_text)
                self.assertNotIn(json_secret, sanitized_json)
                self.assertNotIn(secret, sanitized[1]["note"])
                self.assertNotIn(json_secret, summary_json)
                self.assertEqual(sanitized[1]["note"], _ph(note))
                self.assertEqual(doc["handovers"][0]["handover_id"], f"h-path-{label}")
                self.assertEqual(doc["handovers"][0]["status"], "merged")

    def test_urls_redacted_for_http_https_ws_wss_and_arbitrary_schemes(self) -> None:
        urls = [
            ("http", "http://internal-api.example/v1/jobs?key=1"),
            ("https", "https" + "://bot:pw" + "@" + "git.example.com:8443/org/private.git"),
            ("ws", "ws://stream.example.com:9000/events"),
            ("wss", "wss://gateway.example.com/v2/live?session=abc"),
            ("s3", "s3://private-artifacts-bucket/runs/42.tar"),
            ("custom_scheme", "custom+v1://tenant.example/resource/99"),
        ]
        for label, url in urls:
            with self.subTest(scheme=label):
                events = _merged_events(
                    f"ho-{url}",
                    pr_number=20,
                    extra_receipt={"note": f"called {url} cleanly"},
                )
                sanitized, raw_text, doc, summary_json = _export_both(events)
                sanitized_json = json.dumps(sanitized, sort_keys=True)
                self.assertIn(url, raw_text)
                self.assertNotIn(url, sanitized_json)
                self.assertNotIn(url, summary_json)
                self.assertEqual(sanitized[1]["note"], _ph(f"called {url} cleanly"))
                expected_id = "redacted:" + hashlib.sha256(f"ho-{url}".encode("utf-8")).hexdigest()[:16]
                self.assertEqual(doc["handovers"][0]["handover_id"], expected_id)
                self.assertEqual(doc["handovers"][0]["status"], "merged")

    def test_credential_like_values_redacted_across_all_subclasses(self) -> None:
        basic_secret = base64.b64encode(b"synth-user:synth-pass").decode("ascii")
        openai_key = "OPENAI_" + "API_KEY"
        db_pw_key = "db_" + "password"
        cases = [
            (
                "auth_header_bearer",
                "hdr Authorization: Bearer synth_bearer_secret_98765 failed",
                "synth_bearer_secret_98765",
                "hdr Authorization: Bearer [redacted] failed",
            ),
            (
                "auth_header_basic",
                f"hdr Authorization: Basic {basic_secret} rejected",
                basic_secret,
                "hdr Authorization: Basic [redacted] rejected",
            ),
            (
                "auth_header_digest",
                'hdr Proxy-Authorization: Digest username="synth", response="deadbeef1234"',
                "deadbeef1234",
                "hdr Proxy-Authorization: Digest [redacted]",
            ),
            (
                "assignment_inline",
                f'env {openai_key}="synth-inline-secret" status=ok',
                "synth-inline-secret",
                f'env {openai_key}="[redacted]" status=ok',
            ),
            (
                "assignment_password",
                f"cfg {db_pw_key}=synth_pw_value_42 retries=2",
                "synth_pw_value_42",
                f"cfg {db_pw_key}=[redacted] retries=2",
            ),
            (
                "vendor_sk",
                f"rejected {_SYNTH_SK} at gate",
                _SYNTH_SK,
                "rejected [redacted] at gate",
            ),
            (
                "vendor_github",
                f"token {_SYNTH_GHP} and {_SYNTH_GHPAT} blocked",
                _SYNTH_GHP,
                "token [redacted] and [redacted] blocked",
            ),
            (
                "vendor_aws_google_slack_gitlab",
                f"keys {_SYNTH_AKIA} {_SYNTH_AIZA} {_SYNTH_SLACK} {_SYNTH_GITLAB} denied",
                _SYNTH_AKIA,
                "keys [redacted] [redacted] [redacted] [redacted] denied",
            ),
            (
                "vendor_jwt",
                f"jwt {_SYNTH_JWT} expired",
                _SYNTH_JWT,
                "jwt [redacted] expired",
            ),
            (
                "long_hex_32",
                f"digest {_SYNTH_HEX32} verified",
                _SYNTH_HEX32,
                "digest [redacted] verified",
            ),
            (
                "long_hex_64",
                f"digest {_SYNTH_HEX64} verified",
                _SYNTH_HEX64,
                "digest [redacted] verified",
            ),
            (
                "long_base64_padded",
                f"blob {_SYNTH_B64_PADDED} done",
                _SYNTH_B64_PADDED,
                "blob [redacted] done",
            ),
            (
                "long_base64_urlsafe",
                f"blob {_SYNTH_B64_URL} done",
                _SYNTH_B64_URL,
                "blob [redacted] done",
            ),
            (
                "high_entropy_token",
                f"opaque {_SYNTH_HIGH_ENTROPY} done",
                _SYNTH_HIGH_ENTROPY,
                "opaque [redacted] done",
            ),
            (
                "pem_armored_block",
                f"loaded {_SYNTH_PEM_BLOCK} end",
                _SYNTH_PEM_BODY,
                "loaded [redacted] end",
            ),
            (
                "pem_truncated_header",
                f"loaded {_SYNTH_PEM_HEAD}\n{_SYNTH_PEM_BODY}",
                _SYNTH_PEM_BODY,
                "loaded [redacted]",
            ),
        ]
        for label, note, secret, _old_expected in cases:
            with self.subTest(cred_kind=label):
                events = _merged_events(f"h-cred-{label}", extra_receipt={"note": note})
                sanitized, raw_text, doc, summary_json = _export_both(events)
                sanitized_json = json.dumps(sanitized, sort_keys=True)
                self.assertIn(secret, raw_text)
                self.assertNotIn(secret, sanitized_json)
                self.assertNotIn(secret, summary_json)
                self.assertEqual(sanitized[1]["note"], _ph(note))
                self.assertEqual(doc["handovers"][0]["handover_id"], f"h-cred-{label}")

    def test_credential_named_json_keys_redact_values_and_preserve_siblings(self) -> None:
        k_api = "api" + "_key"
        k_x_api = "X-" + "Api-Key"
        k_client_sec = "client" + "_secret"
        events = _merged_events(
            "h-cred-keys",
            extra_receipt={
                k_api: "short-secret-1",
                "headers": {"Authorization": "Bearer hdr-secret-2", k_x_api: "hdr-secret-3"},
                "nested": {k_client_sec: "short-secret-4", "safe_flag": True},
            },
        )
        sanitized, raw_text, doc, summary_json = _export_both(events)
        sanitized_json = json.dumps(sanitized, sort_keys=True)
        for secret in ("short-secret-1", "hdr-secret-2", "hdr-secret-3", "short-secret-4"):
            self.assertIn(secret, raw_text)
            self.assertNotIn(secret, sanitized_json)
            self.assertNotIn(secret, summary_json)
        self.assertEqual(sanitized[1][k_api], "[redacted]")
        self.assertEqual(sanitized[1]["headers"], {"Authorization": "[redacted]", k_x_api: "[redacted]"})
        self.assertEqual(sanitized[1]["nested"], {k_client_sec: "[redacted]", "safe_flag": True})
        self.assertEqual(doc["handovers"][0]["handover_id"], "h-cred-keys")

    def test_reused_leak_scan_patterns_email_private_host_and_private_ip(self) -> None:
        email = mail_address("synth-op", "example.invalid")
        t_host = tailnet_host("runner-box", "tail7")
        p_host = private_host("db-prod", "internal")
        p_ip = private_ipv4(10, 20, 30, 40, port=8443)
        note = f"contact {email} host {t_host} db {p_host} addr {p_ip} ok"
        events = _merged_events("h-leakscan", extra_receipt={"note": note})
        sanitized, raw_text, _, summary_json = _export_both(events)
        sanitized_json = json.dumps(sanitized, sort_keys=True)
        for secret in (email, t_host, p_host, p_ip):
            self.assertIn(secret, raw_text)
            self.assertNotIn(secret, sanitized_json)
            self.assertNotIn(secret, summary_json)
        self.assertEqual(sanitized[1]["note"], _ph(note))

    def test_sensitive_handover_ids_redacted_in_export_summary(self) -> None:
        k_api = "api" + "_key"
        samples = [
            ("auth_header", "ho-Authorization: Bearer synth_id_tok_999", "synth_id_tok_999"),
            ("assignment", f"ho-{k_api}=synth_id_secret_888", "synth_id_secret_888"),
            ("vendor_prefix", f"ho-{_SYNTH_GHP}", _SYNTH_GHP),
            ("long_hex", f"ho-{_SYNTH_HEX32}", _SYNTH_HEX32),
            ("long_base64", f"ho-{_SYNTH_B64_PADDED}", _SYNTH_B64_PADDED),
            ("pem", f"ho-{_SYNTH_PEM_BLOCK}", _SYNTH_PEM_BODY),
        ]
        for label, hid, secret in samples:
            with self.subTest(summary_id_kind=label):
                events = _merged_events(hid, pr_number=30)
                sanitized, raw_text, doc, summary_json = _export_both(events)
                self.assertIn(secret, raw_text)
                self.assertNotIn(secret, json.dumps(sanitized, sort_keys=True))
                self.assertNotIn(secret, summary_json)
                expected_id = "redacted:" + hashlib.sha256(hid.encode("utf-8")).hexdigest()[:16]
                self.assertEqual(doc["handovers"][0]["handover_id"], expected_id)
                self.assertEqual(doc["handovers"][0]["status"], "merged")
                self.assertEqual(doc["summary"], {"merged": 1, "total": 1, "unverified": 0})

    def test_recursive_key_and_value_redaction_is_deterministic_and_idempotent(self) -> None:
        unix_key = macos_home_path("synth-op", "k-one")
        url_key = "https://secret.example.com/hook"
        embedded_json = json.dumps(
            {
                "item_ref": "h-rec",
                f"prefix_{_SYNTH_SK}": f"val {_SYNTH_HEX32}",
                "reason": f"failed: {unix_key}",
            },
            separators=(",", ":"),
        )
        ev_a: Dict[str, Any] = {
            "type": "handover",
            "node": "h-rec",
            "graph": embedded_json,
            "meta": {
                unix_key: "stable-1",
                url_key: "stable-2",
                f"k:{_SYNTH_B64_PADDED}": [{"inner_note": f"see {url_key} ok"}],
            },
            "timestamp": "2026-12-17T01:00:00Z",
        }
        ev_b: Dict[str, Any] = {
            "type": "handover",
            "node": "h-rec",
            "graph": embedded_json,
            "meta": {
                url_key: "stable-2",
                unix_key: "stable-1",
                f"k:{_SYNTH_B64_PADDED}": [{"inner_note": f"see {url_key} ok"}],
            },
            "timestamp": "2026-12-17T01:00:00Z",
        }

        out_a = _sanitize_event(ev_a)
        out_b = _sanitize_event(ev_b)
        json_a = json.dumps(out_a, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        json_b = json.dumps(out_b, sort_keys=True, ensure_ascii=True, separators=(",", ":"))

        # Order-independent determinism and idempotency.
        self.assertEqual(json_a, json_b)
        self.assertEqual(_sanitize_event(out_a), out_a)

        for secret in (unix_key, url_key, _SYNTH_SK, _SYNTH_HEX32, _SYNTH_B64_PADDED):
            self.assertNotIn(secret, json_a)

        # Stable values and stable prefixes survive recursive key+value redaction.
        self.assertEqual(out_a["meta"][_ph(f"k:{_SYNTH_B64_PADDED}")], [{"inner_note": _ph(f"see {url_key} ok")}])
        self.assertIn("stable-1", out_a["meta"].values())
        self.assertIn("stable-2", out_a["meta"].values())
        parsed_graph = json.loads(out_a["graph"])
        self.assertEqual(parsed_graph["item_ref"], "h-rec")
        self.assertEqual(parsed_graph["reason"], "failed")
        self.assertEqual(parsed_graph[_ph(f"prefix_{_SYNTH_SK}")], _ph(f"val {_SYNTH_HEX32}"))

    def test_clean_record_and_summary_round_trip_unchanged(self) -> None:
        clean_receipt: Dict[str, Any] = {
            "type": "receipt",
            "node": "h-clean-1",
            "repo": "owner/repo-s9",
            "attempt": 1,
            "fence": 1,
            "status": "completed",
            "reason": "verify_failed",
            "exit_code": 0,
            "worktree_handle": "wt_0123456789abcdef",
            "rel_report": "reports/n-0.md",
            "note": "checks_passed:token_count-5",
            "usage": {
                "duration_s": 12.5,
                "input_tokens": 1200,
                "output_tokens": 300,
                "cost_usd": 0.02,
                "source": "worker_report",
            },
            "acceptance": ["unit_tests", "lint_clean"],
            "excluded": [{"cand": "lane-a", "reason": "quota"}],
            "single_legal_candidate": False,
            "timestamp": "2026-12-17T01:05:00Z",
        }
        events = [
            {
                "type": "handover",
                "node": "h-clean-1",
                "repo": "owner/repo-s9",
                "timestamp": "2026-12-17T01:00:00Z",
            },
            clean_receipt,
            {
                "type": "pr_opened",
                "node": "h-clean-1",
                "repo": "owner/repo-s9",
                "pr_number": 7,
                "status": "opened",
                "timestamp": "2026-12-17T01:10:00Z",
            },
            {
                "type": "merge",
                "repo": "owner/repo-s9",
                "pr_number": 7,
                "status": "merged",
                "exit_code": 0,
                "timestamp": "2026-12-17T01:20:00Z",
            },
        ]
        sanitized, _, doc, summary_json = _export_both(events)
        self.assertEqual(sanitized[1], clean_receipt)
        self.assertEqual(
            doc,
            {
                "handovers": [
                    {
                        "elapsed_handover_to_merge_s": 1200.0,
                        "handover_id": "h-clean-1",
                        "handover_time": "2026-12-17T01:00:00Z",
                        "merge_time": "2026-12-17T01:20:00Z",
                        "pr_open_time": "2026-12-17T01:10:00Z",
                        "rework_rounds": 0,
                        "status": "merged",
                    }
                ],
                "summary": {"merged": 1, "total": 1, "unverified": 0},
            },
        )
        self.assertEqual(json.loads(summary_json), doc)

    def test_reason_auth_prefix_and_multiline_strip_free_text_after_colon(self) -> None:
        events = [
            {
                "type": "handover",
                "node": "h-reason-edge",
                "repo": "owner/repo-s9",
                "reason": "auth_failed: synthetic tenant note",
                "timestamp": "2026-12-17T01:00:00Z",
            },
            {
                "type": "receipt",
                "node": "h-reason-edge",
                "attempt": 1,
                "fence": 1,
                "status": "failed",
                "exit_code": 1,
                "reason": "failed\ndetail: tenant-private-note",
                "timestamp": "2026-12-17T01:01:00Z",
            },
            {
                "type": "receipt",
                "node": "h-reason-edge",
                "attempt": 1,
                "fence": 1,
                "status": "failed",
                "exit_code": 1,
                "reason": "verify_failed:\ntenant-private-note",
                "timestamp": "2026-12-17T01:02:00Z",
            },
        ]
        sanitized, raw_text, _, summary_json = _export_both(events)
        sanitized_json = json.dumps(sanitized, sort_keys=True)
        for secret in ("synthetic tenant note", "tenant-private-note"):
            self.assertIn(secret, raw_text)
            self.assertNotIn(secret, sanitized_json)
            self.assertNotIn(secret, summary_json)
        self.assertEqual(sanitized[0]["reason"], "auth_failed")
        self.assertEqual(sanitized[1]["reason"], _ph("failed\ndetail: tenant-private-note"))
        self.assertEqual(sanitized[2]["reason"], "verify_failed")
        for ev in sanitized:
            self.assertEqual(_sanitize_event(ev), ev)

    def test_unix_root_level_prefixed_forward_unc_and_spaced_paths_redacted(self) -> None:
        home_docs = macos_home_path("synth-op", "My Documents", "secret.txt")
        home_notes = macos_home_path("synth-op", "My Documents", "notes.txt")
        home_cache = macos_home_path("synth-op", "secret.txt")
        win_quoted = 'opened "C:\\Program Files\\Tenant\\private.txt" ok'
        win_reason = "C:\\Program Files\\secret\\key.txt"
        unc_spaced = "\\\\fileserver\\share name\\secret.dat"
        tilde_spaced = "~/Library/Application Support/secret.env"
        file_uri_spaced = f"file://{home_docs}"
        fwd_unc = "//fileserver/private-share/secret.dat"

        receipt_ev: Dict[str, Any] = {
            "type": "receipt",
            "node": "h-path-edge",
            "attempt": 1,
            "fence": 1,
            "status": "completed",
            "exit_code": 0,
            "note": f"see {home_docs} now",
            "reason": win_reason,
            "log": f"mounted {unc_spaced} ok",
            "cfg": tilde_spaced,
            "uri": file_uri_spaced,
            "quoted": win_quoted,
            "root_note": "read /tenant.txt ok",
            "cache_note": f"cache_{home_cache}",
            "fwd_unc_note": f"mounted {fwd_unc} ok",
            home_notes: "stable",
            "timestamp": "2026-12-17T01:05:00Z",
        }
        events = [
            {
                "type": "handover",
                "node": "h-path-edge",
                "repo": "owner/repo-s9",
                "timestamp": "2026-12-17T01:00:00Z",
            },
            receipt_ev,
        ]
        sanitized, raw_text, _, summary_json = _export_both(events)
        sanitized_json = json.dumps(sanitized, sort_keys=True)
        for secret in (
            "Documents/secret.txt",
            "Documents/notes.txt",
            "Files\\secret\\key.txt",
            "Files\\Tenant\\private.txt",
            "name\\secret.dat",
            "Support/secret.env",
            "/tenant.txt",
            home_cache,
            fwd_unc,
        ):
            json_secret = json.dumps(secret)[1:-1]
            self.assertIn(json_secret, raw_text)
            self.assertNotIn(json_secret, sanitized_json)
            self.assertNotIn(json_secret, summary_json)

        clean_rcpt = sanitized[1]
        self.assertEqual(clean_rcpt["note"], _ph(receipt_ev["note"]))
        # Only the stable code before the first colon survives (here the bare drive letter).
        self.assertEqual(clean_rcpt["reason"], "C")
        self.assertEqual(clean_rcpt["log"], _ph(receipt_ev["log"]))
        self.assertEqual(clean_rcpt["cfg"], _ph(tilde_spaced))
        self.assertEqual(clean_rcpt["uri"], _ph(file_uri_spaced))
        self.assertEqual(clean_rcpt["quoted"], _ph(win_quoted))
        self.assertEqual(clean_rcpt["root_note"], _ph("read /tenant.txt ok"))
        self.assertEqual(clean_rcpt["cache_note"], _ph(f"cache_{home_cache}"))
        self.assertEqual(clean_rcpt["fwd_unc_note"], _ph(f"mounted {fwd_unc} ok"))
        self.assertEqual(clean_rcpt[_ph(home_notes)], "stable")
        self.assertEqual(_sanitize_event(clean_rcpt), clean_rcpt)

        # Prefixed/embedded absolute paths in handover nodes must never be published in handover_id.
        leaky_nodes = [
            ("root_prose", "read /tenant.txt ok", "/tenant.txt"),
            ("dash_etc", "id-/etc/shadow", "/etc/shadow"),
            ("dash_tmp", "id-/tmp/workro-secret/trace.log", "/tmp/workro-secret/trace.log"),
            ("under_opt", "id_/opt/private-org/secret.sh", "/opt/private-org/secret.sh"),
            ("dot_opt", "id./opt/private-org/secret.sh", "/opt/private-org/secret.sh"),
            ("fwd_unc_node", f"note {fwd_unc}", fwd_unc),
        ]
        for label, bad_node, secret in leaky_nodes:
            with self.subTest(bad_node_kind=label):
                node_events = [
                    {
                        "type": "handover",
                        "node": bad_node,
                        "repo": "owner/repo-s9",
                        "timestamp": "2026-12-17T01:00:00Z",
                    }
                ]
                node_sanitized, node_raw, _, node_summary = _export_both(node_events)
                self.assertIn(secret, node_raw)
                self.assertNotIn(secret, json.dumps(node_sanitized, sort_keys=True))
                self.assertNotIn(secret, node_summary)

    def test_ipv6_url_and_punctuated_url_schemes_redacted(self) -> None:
        ipv6_url = "https://[2001:db8::1]/tenant-secret"
        dash_url = "-https://secret.example/repo.git"
        prose_dash_url = "see -https://secret.example/private.git"
        events = [
            {
                "type": "handover",
                "node": dash_url,
                "repo": "owner/repo-s9",
                "timestamp": "2026-12-17T01:00:00Z",
            },
            {
                "type": "handover",
                "node": prose_dash_url,
                "repo": "owner/repo-s9",
                "timestamp": "2026-12-17T01:00:00Z",
            },
            {
                "type": "receipt",
                "node": dash_url,
                "attempt": 1,
                "fence": 1,
                "status": "completed",
                "exit_code": 0,
                "note": f"hit {ipv6_url} ok",
                "meta": {ipv6_url: "stable-ipv6"},
                "timestamp": "2026-12-17T01:05:00Z",
            },
        ]
        sanitized, raw_text, doc, summary_json = _export_both(events)
        sanitized_json = json.dumps(sanitized, sort_keys=True)
        for secret in ("[2001:db8::1]", "tenant-secret", "secret.example/repo.git", "secret.example/private.git"):
            self.assertIn(secret, raw_text)
            self.assertNotIn(secret, sanitized_json)
            self.assertNotIn(secret, summary_json)
        self.assertEqual(sanitized[2]["note"], _ph(f"hit {ipv6_url} ok"))
        self.assertEqual(sanitized[2]["meta"], {_ph(ipv6_url): "stable-ipv6"})
        expected_ids = sorted(
            "redacted:" + hashlib.sha256(hid.encode("utf-8")).hexdigest()[:16]
            for hid in (dash_url, prose_dash_url)
        )
        self.assertEqual([row["handover_id"] for row in doc["handovers"]], expected_ids)

    def test_custom_auth_scheme_camelcase_cred_stripe_sk_and_short_or_slash_base64(self) -> None:
        stripe_sk = "sk" + "_test_" + ("ZqRT" * 6)
        b64_slash_40 = base64.b64encode(hashlib.sha256(b"2622").digest()[:30]).decode("ascii")
        b64_24_unpadded = base64.b64encode(b"s9-export-secret!!").decode("ascii")
        b64_24_padded = base64.b64encode(b"s9-export-secret!").decode("ascii")
        b64_24_pad2 = base64.b64encode(b"s9-export-secret").decode("ascii")
        camel_key = "client" + "Secret"

        cases = [
            ("auth_apikey", "Authorization: ApiKey synth-private", "synth-private", "Authorization: ApiKey [redacted]"),
            ("auth_custom", "Authorization: CustomScheme synth-private", "synth-private", "Authorization: [redacted]"),
            ("camel_assign", f"{camel_key}=synth-private", "synth-private", f"{camel_key}=[redacted]"),
            ("stripe_sk", stripe_sk, stripe_sk, "[redacted]"),
            ("b64_slash_40", b64_slash_40, b64_slash_40, "[redacted]"),
            ("b64_24_unpadded", b64_24_unpadded, b64_24_unpadded, "[redacted]"),
            ("b64_24_padded", f"tok {b64_24_padded} ok", b64_24_padded, "tok [redacted] ok"),
            ("b64_24_pad2", f"tok {b64_24_pad2} ok", b64_24_pad2, "tok [redacted] ok"),
        ]
        for label, probe, secret, _old_expected in cases:
            with self.subTest(case=label):
                events = _merged_events(probe, pr_number=40, extra_receipt={"note": probe, camel_key: "synth-json-val"})
                sanitized, raw_text, doc, summary_json = _export_both(events)
                sanitized_json = json.dumps(sanitized, sort_keys=True)
                self.assertIn(secret, raw_text)
                self.assertNotIn(secret, sanitized_json)
                self.assertNotIn(secret, summary_json)
                self.assertNotIn("synth-json-val", sanitized_json)
                self.assertEqual(sanitized[1]["note"], _ph(probe))
                self.assertEqual(sanitized[1][camel_key], "[redacted]")
                expected_id = "redacted:" + hashlib.sha256(probe.encode("utf-8")).hexdigest()[:16]
                self.assertEqual(doc["handovers"][0]["handover_id"], expected_id)
                self.assertEqual(doc["handovers"][0]["status"], "merged")
                for ev in sanitized:
                    self.assertEqual(_sanitize_event(ev), ev)

    def test_merge_verification_requires_matching_repo_even_when_repo_is_redacted(self) -> None:
        repo_release = "ExampleOrg" + "/" + "Project2026" + "-production-release"
        repo_staging = "ExampleOrg" + "/" + "Project2026" + "-production-staging"
        for label, open_repo, merge_repo in (
            ("pascal_slug", repo_release, repo_staging),
            ("url_repo", "https://git.example/org/release.git", "https://git.example/org/staging.git"),
        ):
            with self.subTest(repo_kind=label):
                events = [
                    {"type": "handover", "node": "h-repo-check", "repo": open_repo, "timestamp": 100},
                    {"type": "pr_opened", "node": "h-repo-check", "repo": open_repo, "pr_number": 1, "timestamp": 110},
                    {"type": "merge", "repo": merge_repo, "pr_number": 1, "status": "merged", "exit_code": 0, "timestamp": 120},
                ]
                _, _, doc, _ = _export_both(events)
                self.assertEqual(doc["handovers"][0]["status"], "unverified")
                self.assertIsNone(doc["handovers"][0]["merge_time"])
                self.assertIsNone(doc["handovers"][0]["elapsed_handover_to_merge_s"])

                matching_events = [
                    {"type": "handover", "node": "h-repo-check", "repo": open_repo, "timestamp": 100},
                    {"type": "pr_opened", "node": "h-repo-check", "repo": open_repo, "pr_number": 1, "timestamp": 110},
                    {"type": "merge", "repo": open_repo, "pr_number": 1, "status": "merged", "exit_code": 0, "timestamp": 120},
                ]
                _, _, match_doc, _ = _export_both(matching_events)
                self.assertEqual(match_doc["handovers"][0]["status"], "merged")
                self.assertEqual(match_doc["handovers"][0]["elapsed_handover_to_merge_s"], 20.0)

    def test_verified_split_membership_preserved_for_redacted_parent_and_child_ids(self) -> None:
        parent_hex = "a" * 32
        child_hex = "b" * 32
        cases = [
            ("redacted_parent", parent_hex, "n-alpha", "redacted:" + hashlib.sha256(parent_hex.encode("utf-8")).hexdigest()[:16], parent_hex),
            ("redacted_child", "item-split", child_hex, "item-split", child_hex),
            ("redacted_both", parent_hex, child_hex, "redacted:" + hashlib.sha256(parent_hex.encode("utf-8")).hexdigest()[:16], parent_hex),
        ]
        for label, parent_id, child_id, expected_hid, forbidden in cases:
            with self.subTest(split_case=label), tempfile.TemporaryDirectory() as raw_dir:
                state_dir = os.path.realpath(raw_dir)
                split_payload = json.dumps([{"id": child_id, "type": "implement"}], separators=(",", ":")).encode("utf-8")
                split_sha = hashlib.sha256(split_payload).hexdigest()
                split_dir = os.path.join(state_dir, "handover-splits")
                os.makedirs(split_dir, exist_ok=True)
                split_file = os.path.join(split_dir, hashlib.sha256(parent_id.encode("utf-8")).hexdigest() + ".json")
                with open(split_file, "wb") as fh:
                    fh.write(split_payload)

                _write_raw_ledger(
                    state_dir,
                    [
                        {
                            "type": "handover",
                            "node": parent_id,
                            "repo": "owner/repo-s9",
                            "split_sha256": split_sha,
                            "timestamp": 100,
                        },
                        {
                            "type": "pr_opened",
                            "node": child_id,
                            "repo": "owner/repo-s9",
                            "pr_number": 1,
                            "status": "opened",
                            "timestamp": 110,
                        },
                        {
                            "type": "merge",
                            "node": child_id,
                            "repo": "owner/repo-s9",
                            "pr_number": 1,
                            "status": "merged",
                            "exit_code": 0,
                            "timestamp": 120,
                        },
                    ],
                )
                _, sanitized = _read_ledger_events(state_dir)
                doc = export(state_dir)
                summary_json = export_json(state_dir)

                self.assertNotIn(forbidden, json.dumps(sanitized, sort_keys=True))
                self.assertNotIn(forbidden, summary_json)
                self.assertEqual(doc["summary"], {"merged": 1, "total": 1, "unverified": 0})
                row = doc["handovers"][0]
                self.assertEqual(row["handover_id"], expected_hid)
                self.assertEqual(row["status"], "merged")
                self.assertIsNotNone(row["pr_open_time"])
                self.assertEqual(row["elapsed_handover_to_merge_s"], 20.0)



def _all_keys(value: Any) -> List[str]:
    keys: List[str] = []
    if isinstance(value, dict):
        for key, inner in value.items():
            keys.append(str(key))
            keys.extend(_all_keys(inner))
    elif isinstance(value, list):
        for inner in value:
            keys.extend(_all_keys(inner))
    return keys


# Round 2 reproducers: each probe is free text that a deny-list regex failed to cut a secret out of.
_R3_B64_SHORT = base64.b64encode(b"zq:r3pw").decode("ascii").rstrip("=")
_R3_REPRODUCERS: Tuple[Tuple[str, str, str], ...] = (
    ("quoted_password_apostrophe", "login password=\"it's-zqr3-apos-pw\" ok", "zqr3-apos-pw"),
    ("cookie_assignment", "sent cookie=zqr3-cookie-val; path=x", "zqr3-cookie-val"),
    ("authorization_token_token", "hdr Authorization: Token token=zqr3-token-val", "zqr3-token-val"),
    ("url_semicolon_param", "hit https://example.com/a;zqr3-semi-param/b ok", "zqr3-semi-param"),
    ("url_paren_param", "see (https://example.com/(zqr3-paren-param)) ok", "zqr3-paren-param"),
    ("non_ascii_unix_path", "read /srv/dossi\u00e9r/zqr3-nonascii.txt ok", "zqr3-nonascii"),
    ("windows_path_parens", "open C:\\Program Files (x86)\\zqr3-winparen\\app.cfg ok", "zqr3-winparen"),
    (
        "long_spaced_directory",
        "wrote /opt/My Very Long Shared Team Directory/zqr3-spaced-dir/out.txt ok",
        "zqr3-spaced-dir",
    ),
    ("extended_unc_path", "mount \\\\?\\UNC\\fileserver\\zqr3-unc-share\\x.dat ok", "zqr3-unc-share"),
    ("short_unpadded_base64", f"auth Basic {_R3_B64_SHORT} sent", _R3_B64_SHORT),
    ("json_embedded_api_key", '{"cfg":{"api' + '_key":"zqr3-json-key"},"n":1}', "zqr3-json-key"),
)


class Round3AllowListTests(unittest.TestCase):
    def _assert_marker_absent(self, label: str, probe: str, marker: str) -> None:
        good_hid = f"h-r3-{label}"
        events = _merged_events(
            good_hid,
            pr_number=50,
            extra_receipt={
                "note": probe,
                probe: "stable",
                "reason": f"verify_failed: {probe}",
                "nested": {"inner": [probe], "graph": probe},
            },
        )
        events += _merged_events(f"ho {probe}", pr_number=51)
        events.append(
            {
                "type": "handover",
                "graph": json.dumps({"item_ref": f"item {probe}", "note": probe}),
                "repo": "owner/repo-s9",
                "timestamp": "2026-12-17T01:00:00Z",
            }
        )
        sanitized, raw_text, doc, summary_json = _export_both(events)
        self.assertIn(json.dumps(marker)[1:-1], raw_text)
        records = json.dumps(sanitized, sort_keys=True, ensure_ascii=False)
        self.assertNotIn(marker, records)
        for key in _all_keys(sanitized) + _all_keys(doc):
            self.assertNotIn(marker, key)
        self.assertNotIn(marker, json.dumps(doc["summary"], sort_keys=True))
        self.assertNotIn(marker, json.dumps(doc, sort_keys=True, ensure_ascii=False))
        self.assertNotIn(marker, summary_json)

        receipt = sanitized[1]
        self.assertEqual(receipt["note"], _ph(probe))
        self.assertEqual(receipt["reason"], "verify_failed")
        self.assertEqual(receipt[_ph(probe)], "stable")
        rows = {row["handover_id"]: row for row in doc["handovers"]}
        self.assertEqual(rows[good_hid]["status"], "merged")
        self.assertEqual(doc["summary"]["total"], len(doc["handovers"]))
        for hid in rows:
            self.assertRegex(hid, r"^(?:h-r3-[a-z0-9_]+|redacted:[0-9a-f]{16})$")
        for ev in sanitized:
            self.assertEqual(_sanitize_event(ev), ev)

    def test_quoted_password_with_apostrophe(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[0])

    def test_cookie_assignment(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[1])

    def test_authorization_token_scheme_with_token_param(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[2])

    def test_url_path_parameter_after_semicolon(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[3])

    def test_url_path_parameter_after_parenthesis(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[4])

    def test_non_ascii_unix_path(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[5])

    def test_windows_path_with_parentheses(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[6])

    def test_long_spaced_directory_path(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[7])

    def test_extended_length_unc_path(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[8])

    def test_unpadded_base64_under_24_chars(self) -> None:
        self.assertLess(len(_R3_B64_SHORT), 24)
        self._assert_marker_absent(*_R3_REPRODUCERS[9])

    def test_json_embedded_api_key(self) -> None:
        self._assert_marker_absent(*_R3_REPRODUCERS[10])

    def test_two_distinct_handovers_never_merge_in_summary(self) -> None:
        first = "private handover one"
        # A literal id equal to the first id's placeholder must still count as its own handover.
        second = _ph(first)
        third = "private handover two"
        events = (
            _merged_events(first, pr_number=61)
            + _merged_events(second, pr_number=62)
            + _merged_events(third, pr_number=63)
        )
        sanitized, _, doc, summary_json = _export_both(events)
        self.assertEqual(doc["summary"], {"merged": 3, "total": 3, "unverified": 0})
        self.assertEqual(len(doc["handovers"]), 3)
        self.assertEqual(
            sorted(row["handover_id"] for row in doc["handovers"]),
            sorted([_ph(first), second, _ph(third)]),
        )
        for row in doc["handovers"]:
            self.assertEqual(row["status"], "merged")
            self.assertEqual(row["elapsed_handover_to_merge_s"], 1200.0)
        for private in (first, third):
            self.assertNotIn(private, json.dumps(sanitized, sort_keys=True))
            self.assertNotIn(private, summary_json)

    def test_clean_structured_record_round_trips_unchanged(self) -> None:
        record: Dict[str, Any] = {
            "type": "receipt",
            "node": "h-r3-clean",
            "graph": "g-r3:alpha",
            "feature": "feat.export-v3",
            "repo": "owner/repo-s9",
            "rel_report": "reports/r3/n-1.md",
            "attempt": 2,
            "fence": 3,
            "status": "completed",
            "state": "merged",
            "reason": "verify_failed",
            "exit_code": 0,
            "pr_number": 9,
            "usage": {"duration_s": 1.5, "source": "worker_report", "input_tokens": 10},
            "acceptance": ["unit_tests", "lint_clean"],
            "excluded": [{"cand": "lane-a", "reason": "quota"}],
            "flag": None,
            "ok": True,
            "timestamp": "2026-12-17T01:05:00+00:00",
        }
        self.assertEqual(_sanitize_event(record), record)
        sanitized, _, _, _ = _export_both([record])
        self.assertEqual(sanitized, [record])


if __name__ == "__main__":
    unittest.main()
