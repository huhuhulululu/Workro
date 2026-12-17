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
        for label, note, secret, stable_prefix, stable_suffix in samples:
            with self.subTest(path_kind=label):
                events = _merged_events(f"h-path-{label}", extra_receipt={"note": note})
                sanitized, raw_text, doc, summary_json = _export_both(events)
                sanitized_json = json.dumps(sanitized, sort_keys=True)
                json_secret = json.dumps(secret)[1:-1]
                self.assertIn(json_secret, raw_text)
                self.assertNotIn(json_secret, sanitized_json)
                self.assertNotIn(secret, sanitized[1]["note"])
                self.assertNotIn(json_secret, summary_json)
                self.assertEqual(sanitized[1]["note"], f"{stable_prefix}[redacted]{stable_suffix}")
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
                self.assertEqual(sanitized[1]["note"], "called [redacted] cleanly")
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
        for label, note, secret, expected in cases:
            with self.subTest(cred_kind=label):
                events = _merged_events(f"h-cred-{label}", extra_receipt={"note": note})
                sanitized, raw_text, doc, summary_json = _export_both(events)
                sanitized_json = json.dumps(sanitized, sort_keys=True)
                self.assertIn(secret, raw_text)
                self.assertNotIn(secret, sanitized_json)
                self.assertNotIn(secret, summary_json)
                self.assertEqual(sanitized[1]["note"], expected)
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
        self.assertEqual(sanitized[1]["note"], "contact [redacted] host [redacted] db [redacted] addr [redacted] ok")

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
        self.assertEqual(out_a["meta"]["k:[redacted]"], [{"inner_note": "see [redacted] ok"}])
        self.assertIn("stable-1", out_a["meta"].values())
        self.assertIn("stable-2", out_a["meta"].values())
        parsed_graph = json.loads(out_a["graph"])
        self.assertEqual(parsed_graph["item_ref"], "h-rec")
        self.assertEqual(parsed_graph["reason"], "failed")
        self.assertEqual(parsed_graph["prefix_[redacted]"], "val [redacted]")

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
            "note": "Basic checks passed in src/workro/export.py with Token count 5",
            "usage": {
                "duration_s": 12.5,
                "input_tokens": 1200,
                "output_tokens": 300,
                "cost_usd": 0.02,
                "source": "worker_report",
            },
            "acceptance": ["unit tests", "lint clean"],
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


if __name__ == "__main__":
    unittest.main()
