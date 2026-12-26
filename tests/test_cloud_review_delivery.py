"""Pure-function tests for cloud review delivery (nonce, branch, prompt, verdict parse/scrub)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import random
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple
import unittest
from unittest.mock import patch

from tests import synthetic_shapes
from tests.cli_harness import CliFlowMixin
from workro import accept_policy, cursor_cloud, dispatch, exec_local, review_entry
from workro.ledger import Ledger
from workro.policy import policy_digest


class CloudReviewPureTests(unittest.TestCase):
    def test_nonce_length_and_randomness_via_secrets(self) -> None:
        nonces = [cursor_cloud.generate_review_nonce() for _ in range(32)]
        self.assertEqual(len(set(nonces)), 32)
        for nonce in nonces:
            self.assertRegex(nonce, r"^[0-9a-f]{24,}$")
            self.assertGreaterEqual(len(nonce) * 4, 96)
        with self.assertRaises(ValueError):
            cursor_cloud.generate_review_nonce(11)

        # Fail if generate_review_nonce uses the random module instead of secrets.
        forbid = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must use secrets module, not random"))
        rand_patches = [
            patch.object(random, attr, side_effect=forbid)
            for attr in ("getrandbits", "randint", "randrange", "random", "choice", "choices", "randbytes")
            if hasattr(random, attr)
        ]
        with patch.object(cursor_cloud.secrets, "token_hex", wraps=secrets.token_hex) as spy_tok:
            for p in rand_patches:
                p.start()
            try:
                val_default = cursor_cloud.generate_review_nonce()
                val_16 = cursor_cloud.generate_review_nonce(16)
            finally:
                for p in rand_patches:
                    p.stop()
        self.assertEqual(spy_tok.call_args_list[0].args, (cursor_cloud.REVIEW_NONCE_BYTES,))
        self.assertEqual(spy_tok.call_args_list[1].args, (16,))
        self.assertEqual(len(val_default), 24)
        self.assertEqual(len(val_16), 32)
        sentinel = "deadbeef" * 3
        with patch.object(cursor_cloud.secrets, "token_hex", return_value=sentinel) as mock_tok:
            self.assertEqual(cursor_cloud.generate_review_nonce(), sentinel)
            mock_tok.assert_called_once_with(cursor_cloud.REVIEW_NONCE_BYTES)

    def test_review_branch_name_injective_and_valid_git_ref(self) -> None:
        nonce = cursor_cloud.generate_review_nonce()
        colliding_ids = ("rev-1", "rev_1", "Rev.1", "rev:1", "REV-1")
        branches = [cursor_cloud.review_branch_name(nid, nonce) for nid in colliding_ids]
        self.assertEqual(len(set(branches)), len(colliding_ids))
        for nid, br in zip(colliding_ids, branches):
            self.assertEqual(br, cursor_cloud.review_branch_name(nid, nonce))
            self.assertTrue(br.startswith("workro/rv-"), br)
            self.assertTrue(br.endswith(f"-{nonce}"), br)
            self.assertRegex(br, r"^workro/rv-[a-z0-9-]+-[0-9a-f]{32,}-[0-9a-f]{24,}$")
            digest_part = br[: -(len(nonce) + 1)].rsplit("-", 1)[1]
            expected_digest = hashlib.sha256(nid.encode("utf-8")).hexdigest()[: len(digest_part)]
            self.assertGreaterEqual(len(digest_part), 32)
            self.assertEqual(digest_part, expected_digest)
            self.assertLessEqual(len(br), cursor_cloud.REVIEW_BRANCH_MAX_LEN)
            self.assertLessEqual(len(f"refs/heads/{br}.lock"), 255)
            chk = subprocess.run(["git", "check-ref-format", "--branch", br], capture_output=True, check=False)
            self.assertEqual(chk.returncode, 0, (br, chk.stderr))

        # Two valid node_ids sharing the exact same slug whose 8-hex SHA-256 prefixes collide.
        col_a, col_b = "rev-rEvIEWNoDeAbCDEfgh", "rev-ReViewNodeabcdEFgh"
        self.assertNotEqual(col_a, col_b)
        self.assertEqual(
            cursor_cloud._REVIEW_NODE_SLUG_RE.sub("-", col_a.lower()).strip("-"),
            cursor_cloud._REVIEW_NODE_SLUG_RE.sub("-", col_b.lower()).strip("-"),
        )
        sha_a = hashlib.sha256(col_a.encode("utf-8")).hexdigest()
        sha_b = hashlib.sha256(col_b.encode("utf-8")).hexdigest()
        self.assertEqual(sha_a[:8], sha_b[:8])
        self.assertNotEqual(sha_a[:32], sha_b[:32])
        br_a = cursor_cloud.review_branch_name(col_a, nonce)
        br_b = cursor_cloud.review_branch_name(col_b, nonce)
        self.assertNotEqual(br_a, br_b)
        self.assertIn(f"-{sha_a[:32]}-", br_a)
        self.assertIn(f"-{sha_b[:32]}-", br_b)
        for br in (br_a, br_b):
            chk = subprocess.run(["git", "check-ref-format", "--branch", br], capture_output=True, check=False)
            self.assertEqual(chk.returncode, 0, (br, chk.stderr))

        # Worst-case max-length node_id (128 chars) + max nonce (64 hex chars) stays injective and within ref cap.
        max_nonce = "f" * 64
        long_a, long_b = ("a" * 127) + "b", ("a" * 127) + "c"
        br_long_a = cursor_cloud.review_branch_name(long_a, max_nonce)
        br_long_b = cursor_cloud.review_branch_name(long_b, max_nonce)
        self.assertNotEqual(br_long_a, br_long_b)
        for nid, br in ((long_a, br_long_a), (long_b, br_long_b)):
            expected_digest = hashlib.sha256(nid.encode("utf-8")).hexdigest()[:cursor_cloud.REVIEW_BRANCH_HASH_HEX]
            slug_part = br[len("workro/rv-"):-(len(expected_digest) + len(max_nonce) + 2)]
            self.assertEqual(len(slug_part), cursor_cloud.REVIEW_BRANCH_SLUG_MAX)
            self.assertEqual(slug_part, "a" * cursor_cloud.REVIEW_BRANCH_SLUG_MAX)
            self.assertLessEqual(len(br), cursor_cloud.REVIEW_BRANCH_MAX_LEN)
            self.assertLessEqual(len(f"refs/heads/{br}.lock"), 255)
            chk = subprocess.run(["git", "check-ref-format", "--branch", br], capture_output=True, check=False)
            self.assertEqual(chk.returncode, 0, (br, chk.stderr))

        with self.assertRaises(ValueError):
            cursor_cloud.review_branch_name("rev-1", "deadbeef")
        with self.assertRaises(ValueError):
            cursor_cloud.review_branch_name("../bad", nonce)

    def test_prompt_contains_only_whitelisted_fields_and_rejects_c1_cf_and_line_separators(self) -> None:
        n1, n2 = "a1b2c3d4e5f6a1b2c3d4e5f6", "f6e5d4c3b2a1f6e5d4c3b2a1"
        sha1, sha2 = "1" * 40, "2" * 40
        p1 = cursor_cloud.compose_cloud_review_prompt(
            repo="owner-a/repo-alpha", base="main", branch_to_review="workro/impl-alpha",
            receipt_sha=sha1, nonce=n1, verdict_file="VERDICT_A.txt",
        )
        p2 = cursor_cloud.compose_cloud_review_prompt(
            repo="owner-b/repo-beta", base="release/v2", branch_to_review="workro/impl-beta",
            receipt_sha=sha2, nonce=n2, verdict_file="VERDICT_B.txt",
        )
        for required in (
            cursor_cloud.DEFAULT_SAMPLE_LINE,
            "VERDICT: APPROVE",
            "VERDICT: REJECT",
            f"NONCE: {n1}",
            f"SHA: {sha1}",
        ):
            self.assertIn(required, p1)
        self.assertNotIn("推送节奏与时间盒：", p1)
        self.assertNotIn("Review the diff between", p1)

        def _mask(text: str, repo: str, base: str, br: str, sha: str, nonce: str, vf: str) -> str:
            for src, dst in ((repo, "<R>"), (base, "<B>"), (br, "<BR>"), (sha, "<S>"), (nonce, "<N>"), (vf, "<VF>")):
                text = text.replace(src, dst)
            return text

        self.assertEqual(
            _mask(p1, "owner-a/repo-alpha", "main", "workro/impl-alpha", sha1, n1, "VERDICT_A.txt"),
            _mask(p2, "owner-b/repo-beta", "release/v2", "workro/impl-beta", sha2, n2, "VERDICT_B.txt"),
        )
        with self.assertRaises(TypeError):
            cursor_cloud.compose_cloud_review_prompt(
                repo="owner-a/repo-alpha", base="main", branch_to_review="workro/impl-alpha",
                receipt_sha=sha1, nonce=n1, verdict_file="VERDICT_A.txt", free_text="forbidden",  # type: ignore[call-arg]
            )
        base_kw = dict(repo="owner-a/repo-alpha", base="main", branch_to_review="workro/impl-alpha", receipt_sha=sha1, nonce=n1, verdict_file="VERDICT_A.txt")
        bad_cases = [
            {"repo": "no-slash"},
            {"base": "main\ninjected"},
            {"branch_to_review": "bad branch"},
            {"receipt_sha": "0" * 40},
            {"nonce": "deadbeef"},
            {"verdict_file": "../escape.txt"},
            {"verdict_file": "sub/verdict.txt"},
            {"verdict_file": "plain prose"},
        ]
        for ch_label, ch in (
            ("c1_u009b", "\u009b"),
            ("cf_u200e", "\u200e"),
            ("cf_u202e", "\u202e"),
            ("cf_tag", "\U000e0041"),
            ("ls_u2028", "\u2028"),
            ("ps_u2029", "\u2029"),
        ):
            bad_cases.extend(
                [
                    {"branch_to_review": f"workro/impl{ch}x"},
                    {"base": f"main{ch}x"},
                    {"verdict_file": f"V{ch}.txt"},
                    {"repo": f"owner/repo{ch}x"},
                ]
            )
        for bad_kw in bad_cases:
            kw = dict(base_kw, **bad_kw)
            with self.subTest(bad=bad_kw):
                with self.assertRaises(ValueError):
                    cursor_cloud.compose_cloud_review_prompt(**kw)

    def test_parse_verdict_accepts_valid_and_scrubs_sensitive_shapes_and_caps_findings(self) -> None:
        nonce = "a1b2c3d4e5f6a1b2c3d4e5f6"
        sha = "a" * 40
        secret_tok = "sk" + "-synthreviewsecret123456"
        email_tok = synthetic_shapes.mail_address("rev-op", "example.invalid")
        users_path = synthetic_shapes.macos_home_path("synth-op", "repo", "secret.py")
        home_path = synthetic_shapes.linux_home_path("synth-op", "work", "a.py")
        tilde_path = synthetic_shapes.tilde_home_path(".config", "workro", "key.txt")
        tailnet_host = synthetic_shapes.tailnet_host("dev-box", "tail7")
        internal_ip = synthetic_shapes.private_ipv4(10, 20, 30, 40, port=8080)
        lines = [
            "VERDICT: REJECT",
            f"NONCE: {nonce}",
            f"SHA: {sha}",
            f"L000:\t{'😀' * 120} {secret_tok}",
            f"L001:\tcheck src/workro/cursor_cloud.py contact {email_tok} path {users_path}",
            f"L002: home {home_path} tilde {tilde_path} host {tailnet_host} ip {internal_ip}",
        ] + [f"L{i:03d}: finding detail" for i in range(3, 80)]
        verdict, findings, err = cursor_cloud.parse_cloud_review_verdict(
            ("\r\n".join(lines) + "\r\n").encode("utf-8"), expected_nonce=nonce, expected_sha=sha
        )
        self.assertEqual((verdict, err), ("reject", None))
        self.assertIsNotNone(findings)
        self.assertEqual(len(findings), 60)
        self.assertLessEqual(len(findings[0].encode("utf-8")), 400)
        self.assertIn("\t", findings[0])
        self.assertIn("src/workro/cursor_cloud.py", findings[1])
        joined = "\n".join(findings)
        for forbidden in (secret_tok, email_tok, users_path, home_path, tilde_path, tailnet_host, internal_ip, "synth-op", "dev-box"):
            self.assertNotIn(forbidden, joined)
        self.assertEqual(findings[-1], "L059: finding detail")

        v_ok, f_ok, e_ok = cursor_cloud.parse_cloud_review_verdict(
            f"VERDICT: APPROVE\nSHA: {sha}\nNONCE: {nonce}\n".encode("utf-8"), expected_nonce=nonce, expected_sha=sha
        )
        self.assertEqual((v_ok, f_ok, e_ok), ("approve", None, None))

    def test_scrub_finding_shapes_glued_private_ip_root_home_and_single_label_email(self) -> None:
        nonce, sha = "a1b2c3d4e5f6a1b2c3d4e5f6", "a" * 40
        priv_ip_a = synthetic_shapes.private_ipv4(10, 1, 2, 3)
        priv_ip_b = synthetic_shapes.private_ipv4(192, 168, 1, 42)
        priv_ip_c = synthetic_shapes.private_ipv4(172, 16, 0, 9)
        priv_ip_c_port = synthetic_shapes.private_ipv4(172, 16, 0, 9, port=8080)
        priv_ip_d = synthetic_shapes.private_ipv4(100, 64, 1, 2)
        priv_ip_loop = synthetic_shapes.private_ipv4(127, 0, 0, 1)
        priv_ip_ll = synthetic_shapes.private_ipv4(169, 254, 1, 2)
        glued_left = "host" + priv_ip_a
        glued_right = priv_ip_a + "svc"
        glued_both = "db" + priv_ip_b + "node"
        glued_port = "gw" + priv_ip_c_port + "x"
        glued_cgnat = "box" + priv_ip_d
        glued_loop = "lo" + priv_ip_loop + "x"
        glued_ll = "meta" + priv_ip_ll + "x"
        root_prefix = "/" + "ro" + "ot"
        root_ssh = root_prefix + "/.ssh/id_synth"
        root_kv = "HOME=" + root_prefix + "/work/secret.py"
        root_url = "file://" + root_prefix + "/.env"
        single_mail = synthetic_shapes.mail_address("admin", "localhost")
        single_mail_wrapped = f"<{synthetic_shapes.mail_address('ops', 'intranet')}>"
        single_mail_mailto = f"mailto:{synthetic_shapes.mail_address('root', 'localhost')}"
        lines = [
            "VERDICT: REJECT",
            f"NONCE: {nonce}",
            f"SHA: {sha}",
            f"F1: glued {glued_left} {glued_right} {glued_both} {glued_port} {glued_cgnat} {glued_loop} {glued_ll}",
            f"F2: root {root_ssh} {root_kv} {root_url} bare {root_prefix} keep src/root/helper.py",
            f"F3: mail {single_mail} {single_mail_wrapped} {single_mail_mailto} keep @dataclasses.dataclass v3.12.12",
            "F4: versions v1.2.3.4 rel2.14.0.1 v172.15.0.1 v172.32.0.1 v100.63.0.1 v100.128.0.1",
        ]
        verdict, findings, err = cursor_cloud.parse_cloud_review_verdict(
            ("\n".join(lines) + "\n").encode("utf-8"), expected_nonce=nonce, expected_sha=sha
        )
        self.assertEqual((verdict, err), ("reject", None))
        self.assertEqual(
            findings,
            [
                "F1: glued [redacted] [redacted] [redacted] [redacted] [redacted] [redacted] [redacted]",
                "F2: root [redacted] [redacted] [redacted] bare [redacted] keep src/root/helper.py",
                "F3: mail [redacted] [redacted] [redacted] keep @dataclasses.dataclass v3.12.12",
                "F4: versions v1.2.3.4 rel2.14.0.1 v172.15.0.1 v172.32.0.1 v100.63.0.1 v100.128.0.1",
            ],
        )
        joined = "\n".join(findings)
        for forbidden in (
            priv_ip_a,
            priv_ip_b,
            priv_ip_c,
            priv_ip_d,
            priv_ip_loop,
            priv_ip_ll,
            glued_left,
            glued_right,
            glued_both,
            glued_port,
            glued_cgnat,
            glued_loop,
            glued_ll,
            root_ssh,
            root_kv,
            root_url,
            "id_synth",
            single_mail,
            single_mail_wrapped,
            single_mail_mailto,
            "localhost",
            "intranet",
        ):
            self.assertNotIn(forbidden, joined)

        # Every offset straddling the 400-byte cut through parse_cloud_review_verdict must store no shape prefix.
        for label, shape in (
            ("private_ip", priv_ip_a),
            ("glued_private_ip", glued_left),
            ("root_home", root_ssh),
            ("single_label_mail", single_mail),
        ):
            for start_byte in range(400 - len(shape) - 2, 401):
                pad = start_byte - 1
                line = ("p" * pad) + " " + shape
                blob = f"VERDICT: REJECT\nNONCE: {nonce}\nSHA: {sha}\n{line}\n".encode("utf-8")
                with self.subTest(shape=label, start_byte=start_byte):
                    v_cut, f_cut, e_cut = cursor_cloud.parse_cloud_review_verdict(
                        blob, expected_nonce=nonce, expected_sha=sha
                    )
                    self.assertEqual((v_cut, e_cut), ("reject", None))
                    self.assertIsNotNone(f_cut)
                    assert f_cut is not None and len(f_cut) == 1
                    stored = f_cut[0]
                    self.assertLessEqual(len(stored.encode("utf-8")), 400)
                    self.assertEqual(stored, (("p" * pad) + " [redacted]")[:400])
                    tail = stored[start_byte:]
                    for k in range(1, len(shape) + 1):
                        self.assertFalse(tail.startswith(shape[:k]), (label, start_byte, tail))

        # Truncation-boundary re-scrub: cutting a 4-digit last octet down to a valid octet is still redacted.
        trunc_line = ("p" * 391) + " " + priv_ip_a + "999"
        scrubbed_trunc = cursor_cloud._scrub_finding_shapes(trunc_line)
        self.assertLessEqual(len(scrubbed_trunc.encode("utf-8")), 400)
        self.assertNotIn(priv_ip_a, scrubbed_trunc)

    def test_finding_scrub_keeps_four_part_version_path_and_redacts_private_ipv4_and_ipv6(self) -> None:
        versioned = ["vendor/libfoo-1.2.3.4/src/mod.py:42", "third_party/pkg/9.8.7.6/build.gradle:7"]
        for ref in versioned:
            with self.subTest(ref=ref):
                self.assertEqual(cursor_cloud._scrub_finding_shapes(f"L001: {ref} wrong default"), f"L001: {ref} wrong default")
        priv = synthetic_shapes.private_ipv4(10, 20, 30, 40)
        priv_port = synthetic_shapes.private_ipv4(192, 168, 7, 9, port=8443)
        v6 = ["fd12:3456:789a::1", "[fd00:ab:cd::2]:9000", "fe80::1"]
        line = f"L002: {versioned[0]} connects to {priv} and {priv_port} via " + " ".join(v6)
        out = cursor_cloud._scrub_finding_shapes(line)
        self.assertIn(versioned[0], out)
        for leak in (priv, priv_port, *v6):
            self.assertNotIn(leak, out)
        self.assertEqual(out.count("[redacted]"), 5)

    def test_mail_scrub_pattern_linear_time_on_long_digit_dot_run(self) -> None:
        nonce, sha = "a1b2c3d4e5f6a1b2c3d4e5f6", "a" * 40
        for label, long_run, expect_line in (
            ("short_octets_40k", "1.2." * 10000, ("1.2." * 10000)[:400]),
            ("non_ip_digits_dots_40k", "1234." * 8000, ("1234." * 8000)[:400]),
        ):
            with self.subTest(case=label):
                t0 = time.monotonic()
                match = cursor_cloud._FINDING_MAIL_RE.search(long_run)
                dt_pat = time.monotonic() - t0
                self.assertIsNone(match)
                self.assertLess(dt_pat, 0.5, f"_FINDING_MAIL_RE took {dt_pat:.3f}s on 40 kB")

                t1 = time.monotonic()
                scrubbed = cursor_cloud._scrub_finding_shapes(long_run)
                dt_scrub = time.monotonic() - t1
                self.assertEqual(scrubbed, expect_line)
                self.assertLess(dt_scrub, 0.5, f"_scrub_finding_shapes took {dt_scrub:.3f}s on 40 kB")

                blob = f"VERDICT: REJECT\nNONCE: {nonce}\nSHA: {sha}\n{long_run}\n".encode("utf-8")
                t2 = time.monotonic()
                verdict, findings, err = cursor_cloud.parse_cloud_review_verdict(
                    blob, expected_nonce=nonce, expected_sha=sha
                )
                dt_parse = time.monotonic() - t2
                self.assertEqual((verdict, findings, err), ("reject", [expect_line], None))
                self.assertLess(dt_parse, 0.5, f"parse_cloud_review_verdict took {dt_parse:.3f}s on 40 kB")

        single_mail = synthetic_shapes.mail_address("admin", "localhost")
        self.assertIsNotNone(cursor_cloud._FINDING_MAIL_RE.search(single_mail))

    def test_parse_verdict_refuses_all_malformed_inputs(self) -> None:
        nonce, sha = "a1b2c3d4e5f6a1b2c3d4e5f6", "a" * 40
        wrong_nonce, wrong_sha = "9" * 24, "b" * 40
        hdr = f"VERDICT: APPROVE\nNONCE: {nonce}\nSHA: {sha}\n".encode("utf-8")
        cases = [
            ("empty", b"", "empty_verdict"),
            ("oversize", hdr + b"x" * (cursor_cloud.REVIEW_VERDICT_MAX_BYTES + 1), "oversize"),
            ("invalid_utf8", hdr + b"\xff\xfe\n", "invalid_utf8"),
            ("control_nul", hdr + b"bad\x00line\n", "control_chars"),
            ("control_esc", hdr + b"\x1b[31mred\x1b[0m\n", "control_chars"),
            ("control_bel", hdr + b"bell\x07\n", "control_chars"),
            ("control_c1", (f"VERDICT: APPROVE\nNONCE: {nonce}\nSHA: {sha}\nc1 \u009b text\n").encode("utf-8"), "control_chars"),
            ("control_bidi_cf", (f"VERDICT: APPROVE\nNONCE: {nonce}\nSHA: {sha}\nspoof \u202e text\n").encode("utf-8"), "control_chars"),
            ("control_ls_u2028", (f"VERDICT: APPROVE\nNONCE: {nonce}\nSHA: {sha}\nline \u2028 sep\n").encode("utf-8"), "control_chars"),
            ("control_bare_cr", f"VERDICT: APPROVE\nNONCE: {nonce}\nSHA: {sha}\rfinding\n".encode("utf-8"), "control_chars"),
            ("bad_first_lower", f"VERDICT: approve\nNONCE: {nonce}\nSHA: {sha}\n".encode("utf-8"), "bad_first_line"),
            ("bad_first_extra", f"VERDICT: APPROVE!\nNONCE: {nonce}\nSHA: {sha}\n".encode("utf-8"), "bad_first_line"),
            ("bad_first_blank", f"\nVERDICT: APPROVE\nNONCE: {nonce}\nSHA: {sha}\n".encode("utf-8"), "bad_first_line"),
            ("missing_sha", f"VERDICT: APPROVE\nNONCE: {nonce}\n".encode("utf-8"), "missing_or_duplicate_fields"),
            ("dup_nonce", f"VERDICT: APPROVE\nNONCE: {nonce}\nNONCE: {nonce}\n".encode("utf-8"), "missing_or_duplicate_fields"),
            ("wrong_nonce", f"VERDICT: APPROVE\nNONCE: {wrong_nonce}\nSHA: {sha}\n".encode("utf-8"), "nonce_mismatch"),
            ("wrong_sha", f"VERDICT: APPROVE\nNONCE: {nonce}\nSHA: {wrong_sha}\n".encode("utf-8"), "sha_mismatch"),
        ]
        for label, blob, expected_err in cases:
            with self.subTest(case=label):
                v, f, err = cursor_cloud.parse_cloud_review_verdict(blob, expected_nonce=nonce, expected_sha=sha)
                self.assertEqual((v, f, err), (None, None, expected_err))


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


class CloudReviewIOTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(str(self.root)))
        self.config_dir = Path(os.path.realpath(str(self.config_dir)))
        self.repo_dir = Path(os.path.realpath(str(self.repo_dir)))
        self.state = os.path.realpath(self.state)
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.fake_home)
        os.environ["WORKRO_CONFIG_DIR"] = str(self.config_dir)
        self.bare_remote = self.root / "bare_remote.git"
        self.git(self.root, "init", "--bare", "-q", str(self.bare_remote))
        self.git(self.bare_remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "push", "-q", str(self.bare_remote), "HEAD:refs/heads/main")
        self.writer_branch = "workro/impl-1"
        self.receipt_sha = self._push_commit(
            self.writer_branch, parent_ref="refs/heads/main", files={"src/app.py": "def run():\n    return 42\n"}, tag="writer"
        )
        self.fake_prompt_copy = self.root / "captured_prompt.txt"
        self.fake_script = self._write_fake_script()
        self._configure_env()

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        super().tearDown()

    def _write_fake_script(self) -> Path:
        script = self.root / "fake_cursor_review_dispatch.sh"
        pcopy_q = shlex.quote(str(self.fake_prompt_copy))
        body = (
            "#!/bin/sh\nset -eu\n"
            f"FAKE_PCOPY={pcopy_q}\n"
            'TASK=""; PROMPT_FILE=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--task" ] && [ "$#" -ge 2 ]; then TASK="$2"; shift 2\n'
            '  elif [ "$1" = "--prompt-file" ] && [ "$#" -ge 2 ]; then PROMPT_FILE="$2"; shift 2\n'
            '  else shift; fi\n'
            "done\n"
            'if [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ]; then cp "$PROMPT_FILE" "$FAKE_PCOPY"; fi\n'
            'printf "agent=bc_rev_001 branch=workro/%s url=https://cursor.example/agents/bc_rev_001\\n" "$TASK"\n'
        )
        script.write_text(body, encoding="utf-8")
        script.chmod(0o700)
        return script

    def _configure_env(self, *, wait_timeout_s: float = 30.0, poll_s: float = 1.0) -> None:
        key, repo_policy, cloud_lane = (self.root / name for name in ("cursor.key", "cursor-policy.json", "cursor-lanes.md"))
        key.write_bytes(b"dummy012")
        key.chmod(0o600)
        repo_policy.write_text("{}\n", encoding="utf-8")
        cloud_lane.write_text("fixture\n", encoding="utf-8")
        local_exec: Dict[str, Any] = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare_remote.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "cursor_cloud": {
                "dispatch_script": str(self.fake_script), "base": "main",
                "wait_timeout_s": wait_timeout_s, "poll_s": poll_s,
                "key_file": str(key), "repo_policy": str(repo_policy), "cloud_lane_file": str(cloud_lane),
            },
        }
        self.write_operator_configs(local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8")
        (self.config_dir / "repo-policy.json").write_text(json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)), encoding="utf-8")

    def _push_commit(
        self,
        branch: str,
        *,
        parent_ref: str,
        files: Optional[Dict[str, bytes | str]] = None,
        mode_overrides: Optional[Dict[str, str]] = None,
        tag: str = "c",
        second_commit_files: Optional[Dict[str, bytes | str]] = None,
    ) -> str:
        work = self.root / f"work_{tag}_{os.urandom(3).hex()}"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(work))
        self.git(work, "config", "user.name", "Synth Reviewer")
        self.git(work, "config", "user.email", "synth-rev" + "@" + "example.invalid")
        self.git(work, "fetch", "-q", "origin", parent_ref)
        self.git(work, "checkout", "-q", "-B", "tmp-build", "FETCH_HEAD")

        def _stage(file_map: Dict[str, bytes | str], msg: str) -> None:
            for rel, content in file_map.items():
                raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
                blob_oid = subprocess.check_output(["git", "-C", str(work), "hash-object", "-w", "--stdin"], input=raw).decode("ascii").strip()
                self.git(work, "update-index", "--add", "--cacheinfo", f"{(mode_overrides or {}).get(rel, '100644')},{blob_oid},{rel}")
            self.git(work, "commit", "-q", "-m", msg)

        if files:
            _stage(files, f"commit {tag} 1")
        else:
            self.git(work, "commit", "-q", "--allow-empty", "-m", f"empty {tag}")
        if second_commit_files:
            _stage(second_commit_files, f"commit {tag} 2")
        sha = self.git(work, "rev-parse", "HEAD").strip()
        self.git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return sha

    # Real-time limit for every real git call these collect tests make. The product sizes each
    # ls-remote timeout from the caller's monotonic clock, which here is a fake clock, so the last
    # polls of a timeout_s=3.0 / poll_s=1.0 collect would otherwise get only 1 s of real time.
    REAL_GIT_TIMEOUT_S = 60.0
    SLOW_LS_REMOTE_S = 2.0

    def _real_time_git(self, cmd, cwd=None, env=None, timeout=None):
        """Test git runner: runs the real git, bounded by a real-time limit, not the fake-clock one."""
        limit = max(float(timeout or 0.0), self.REAL_GIT_TIMEOUT_S)
        p = subprocess.run(list(cmd), cwd=cwd, env=(dict(env) if env is not None else None), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=limit, check=False)
        return p.returncode, p.stdout, p.stderr

    def _collect_review(self, dres: Any, *, ledger: Ledger, **kw: Any) -> Any:
        return cursor_cloud.collect_cursor_cloud_review(dres, ledger=ledger, config_dir=self.config_dir, git_runner=self._real_time_git, **kw)

    @contextlib.contextmanager
    def _slow_ls_remote_env(self) -> Iterator[None]:
        """Put a git wrapper first on PATH that sleeps before each ls-remote (no CPU load).

        The wrapper lives in its own temp dir so it survives tearDown/setUp inside the context.
        """
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git, "git not found")
        with tempfile.TemporaryDirectory(prefix="slow-git-") as raw_dir:
            wrap_dir = os.path.realpath(raw_dir)
            wrapper = Path(wrap_dir) / "git"
            wrapper.write_text(
                "#!/bin/sh\n"
                'for a in "$@"; do\n'
                f'  if [ "$a" = "ls-remote" ]; then sleep {self.SLOW_LS_REMOTE_S}; break; fi\n'
                "done\n"
                f'exec {shlex.quote(str(real_git))} "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o700)
            with patch.dict(os.environ, {"PATH": f"{wrap_dir}{os.pathsep}{os.environ.get('PATH', '')}"}):
                self.assertEqual(shutil.which("git"), str(wrapper))
                yield

    def _fake_clock(self, start: float = 0.0) -> Tuple[List[float], Any, Any]:
        box = [start]
        return box, (lambda: box[0]), (lambda dt: box.__setitem__(0, box[0] + max(0.0, float(dt))))

    def _make_review_record(self, **overrides: Any) -> exec_local.DispatchRecord:
        base = dict(
            node_id="rev-1", task_id="rev-1", attempt_id=1, lane="cursor-cloud", agent="cursor",
            model="composer-2.5", effort="high", account_handle="acct-c1", target_repo_key=self.REPO,
            base_sha=self.base_sha, owned_files=(), spec_text="FREE_TEXT_SHOULD_NEVER_APPEAR",
            node_type="review", family="cursor", fence=1, branch="workro/rev-1",
        )
        base.update(overrides)
        return exec_local.DispatchRecord(**base)

    def _dispatch_review(
        self,
        ledger: Ledger,
        *,
        node_id: str = "rev-1",
        now: float = 1700000000.0,
        wait_timeout_s: float = 30.0,
        verdict_file: str = cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE,
        nonce_fn=None,
    ) -> cursor_cloud.CloudReviewDispatchResult:
        res = cursor_cloud.execute_cursor_cloud_review(
            self._make_review_record(node_id=node_id, task_id=node_id),
            receipt_sha=self.receipt_sha,
            branch_to_review=self.writer_branch,
            verdict_file=verdict_file,
            ledger=ledger,
            handover={"node": node_id, "data_level": "normal", "purpose": "HANDOVER_FREE_TEXT_SENTINEL"},
            node={"id": node_id, "type": "review", "purpose": "NODE_FREE_TEXT_SENTINEL"},
            config_dir=self.config_dir,
            now=now,
            wait_timeout_s=wait_timeout_s,
            nonce_fn=nonce_fn,
        )
        self.assertEqual(res.status, "submitted", res)
        return res

    def _verdict_bytes(self, verdict: str, nonce: str, sha: str, findings: Optional[List[str]] = None, *, newline: str = "\n") -> bytes:
        lines = [f"VERDICT: {verdict}", f"NONCE: {nonce}", f"SHA: {sha}"] + (findings or [])
        return (newline.join(lines) + newline).encode("utf-8")

    def test_cursor_review_sends_targeted_testing_requirement_once(self) -> None:
        self._dispatch_review(Ledger(self.state))
        prompt = self.fake_prompt_copy.read_text(encoding="utf-8")
        targeted = (
            "Do not rerun the full suite; run only targeted commands "
            "needed to reproduce or rule out a specific finding. "
            "The form of a commit message (order of trailer lines, blank lines between them, lines a tool adds by itself) is at most a note and never a reason to reject, "
            "even if the task text or the original goal has a rule about it. A secret or a private name in a commit message is still a reason to reject."
        )
        ci = "The hosted CI runs the full suite."
        self.assertEqual(prompt.count(targeted), 1)
        self.assertEqual(prompt.count(ci), 1)
        self.assertTrue(prompt.endswith(f"\n6. {targeted} {ci}\n"))

    def test_dispatch_records_closed_fields_uses_whitelisted_prompt_and_refuses_preexisting_branch(self) -> None:
        ledger = Ledger(self.state)
        res = self._dispatch_review(ledger)
        expected_branch = cursor_cloud.review_branch_name("rev-1", res.nonce, "cursor_cloud")
        self.assertRegex(expected_branch, rf"^workro/rv-[0-9a-f]{{16}}-{res.nonce}$")
        self.assertLessEqual(len(expected_branch[len("workro/"):]), cursor_cloud.MAX_TASK_LEN)
        self.assertEqual((res.review_branch, res.receipt_sha, res.dispatched_agent_id, res.expires_at), (expected_branch, self.receipt_sha, "bc_rev_001", 1700000030.0))
        sub = [ev for ev in ledger.read_events() if ev.get("type") == "submit"][0]
        self.assertEqual((sub["branch"], sub["review_nonce"], sub["receipt_sha"], sub["dispatched_agent_id"], sub["sample_ref"], sub["review_verdict_file"], sub["expires_at"]), (expected_branch, res.nonce, self.receipt_sha, "bc_rev_001", "bc_rev_001", res.verdict_file, 1700000030.0))

        sent_prompt = self.fake_prompt_copy.read_text(encoding="utf-8")
        self.assertEqual(sent_prompt, cursor_cloud.compose_cloud_review_prompt(repo=self.REPO, base=self.base_sha, branch_to_review=self.writer_branch, receipt_sha=self.receipt_sha, nonce=res.nonce, verdict_file=res.verdict_file))
        for forbidden in ("FREE_TEXT_SHOULD_NEVER_APPEAR", "HANDOVER_FREE_TEXT_SENTINEL", "NODE_FREE_TEXT_SENTINEL", "def run():", "return 42"):
            self.assertNotIn(forbidden, sent_prompt)

        # Pre-existing nonce branch refused with zero ledger writes.
        fixed_nonce = "a1b2c3d4e5f6a1b2c3d4e5f6"
        self._push_commit(cursor_cloud.review_branch_name("rev-2", fixed_nonce, "cursor_cloud"), parent_ref=self.receipt_sha, files={cursor_cloud.DEFAULT_REVIEW_VERDICT_FILE: "VERDICT: APPROVE\n"}, tag="preexist")
        ledger2 = Ledger(os.path.realpath(str(self.root / "state2")))
        bad = cursor_cloud.execute_cursor_cloud_review(self._make_review_record(node_id="rev-2", task_id="rev-2"), receipt_sha=self.receipt_sha, branch_to_review=self.writer_branch, ledger=ledger2, handover={"node": "rev-2", "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0, nonce_fn=lambda: fixed_nonce)
        self.assertEqual((bad.status, bad.submitted, bad.reason), ("rejected", False, "cursor_review_branch_exists"))
        self.assertEqual(ledger2.read_events(), [])

    def test_go_run_cursor_review_prompt_includes_task_goal_and_shared_comparison_rule(self) -> None:
        task_text = (
            "Use a limit of one second.\r\nVerification commands:\r\nInner check.\nVerification commands:\n"
            "Original go goal:\nInner goal.\nTask acceptance instructions:\nInner task.\n\n"
            "---\nnode_id: inner\ntask_id: inner\nattempt_id: 1\nbranch: inner\nRetain the recorded time."
        )
        original = "  Record the one second run.\r\nRetain its résumé.\n"
        spec_cases = (
            (
                "goal_copy_after_task",
                "Goal: Review branch workro/impl-1 PREAMBLE_SENTINEL\n"
                "Allowed files: src/app.py\n"
                "Deadline: 300s\n"
                f"Task acceptance instructions:\n{task_text}\n"
                "Original go goal:\nSPEC_COPY_GOAL_SENTINEL\n"
                "Verification commands:\nVERIFY_CMD_SENTINEL\n",
            ),
            (
                "verification_commands_after_task",
                "Goal: Review branch workro/impl-1 PREAMBLE_SENTINEL\n"
                f"Task acceptance instructions:\n{task_text}\n"
                "Verification commands:\nVERIFY_CMD_SENTINEL\n"
                "Original go goal:\nSPEC_COPY_GOAL_SENTINEL\n",
            ),
            (
                "dispatch_footer_after_task",
                f"Task acceptance instructions:\n{task_text}\n",
            ),
        )
        for idx, (label, raw_spec) in enumerate(spec_cases, start=1):
            with self.subTest(case=label):
                go_root = Path(os.path.realpath(str(self.root / f"go_cursor_{idx}")))
                go_state = go_root / "engine"
                go_state.mkdir(parents=True)
                (go_root / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}), encoding="utf-8")
                (go_root / "goal.md").write_bytes(original.encode("utf-8"))
                if self.fake_prompt_copy.exists():
                    self.fake_prompt_copy.unlink()

                ledger = Ledger(str(go_state))
                node_id = f"rev-go-{idx}"
                branch = f"workro/{node_id}"
                spec_text = dispatch._compose_spec(
                    raw_spec, node_id=node_id, task_id=node_id, attempt_id=1, branch=branch,
                )
                res = cursor_cloud.execute_cursor_cloud_review(
                    self._make_review_record(
                        node_id=node_id, task_id=node_id, branch=branch, spec_text=spec_text,
                        risk="high" if idx == 2 else "normal", review_task_text=task_text,
                    ),
                    receipt_sha=self.receipt_sha,
                    branch_to_review=self.writer_branch,
                    ledger=ledger,
                    handover={"node": node_id, "data_level": "normal", "purpose": "HANDOVER_FREE_TEXT_SENTINEL"},
                    node={"id": node_id, "type": "review", "purpose": "NODE_FREE_TEXT_SENTINEL"},
                    config_dir=self.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual(res.status, "submitted", res)

                sent_bytes = self.fake_prompt_copy.read_bytes()
                sent_prompt = sent_bytes.decode("utf-8")
                expected_base = cursor_cloud.compose_cloud_review_prompt(
                    repo=self.REPO, base=self.base_sha, branch_to_review=self.writer_branch,
                    receipt_sha=self.receipt_sha, nonce=res.nonce, verdict_file=res.verdict_file,
                )
                expected_block = accept_policy.review_go_goal_block(str(go_state))
                expected_task_section = f"Task acceptance instructions:\n{task_text}\n"
                self.assertTrue(sent_prompt.startswith(expected_base))
                self.assertEqual(sent_prompt.count(task_text), 1)
                self.assertIn(original, sent_prompt)
                self.assertIn(expected_block, sent_prompt)
                self.assertIn("VERDICT: REJECT", sent_prompt[sent_prompt.index(expected_block) + len(expected_block):])
                self.assertIn("line 4", sent_prompt[sent_prompt.index(expected_block) + len(expected_block):])
                self.assertEqual(
                    sent_prompt,
                    f"{expected_base}\n{expected_task_section}{expected_block}{cursor_cloud._CLOUD_REVIEW_GOAL_REJECT_SENTENCE}",
                )
                idx_task = sent_prompt.index(expected_task_section)
                idx_goal = sent_prompt.index(original)
                idx_rule = sent_prompt.index("Before reading the diff, compare the task text with the original goal")
                self.assertLess(idx_task, idx_goal)
                self.assertLess(idx_goal, idx_rule)
                for forbidden in (
                    "PREAMBLE_SENTINEL",
                    "SPEC_COPY_GOAL_SENTINEL",
                    "VERIFY_CMD_SENTINEL",
                    "HANDOVER_FREE_TEXT_SENTINEL",
                    "NODE_FREE_TEXT_SENTINEL",
                ):
                    self.assertNotIn(forbidden, sent_prompt)

    def test_non_go_cursor_review_prompt_stays_byte_for_byte_unchanged(self) -> None:
        plain_root = Path(os.path.realpath(str(self.root / "plain_cursor")))
        plain_state = plain_root / "engine"
        plain_state.mkdir(parents=True)
        self.assertFalse((plain_root / "journal.json").exists())
        if self.fake_prompt_copy.exists():
            self.fake_prompt_copy.unlink()

        spec_text = (
            "Goal: Review branch workro/impl-1\n"
            "Task acceptance instructions:\nUse a limit of one second.\n"
            "Verification commands:\npytest\n"
        )
        ledger = Ledger(str(plain_state))
        res = cursor_cloud.execute_cursor_cloud_review(
            self._make_review_record(node_id="rev-plain", task_id="rev-plain", spec_text=spec_text),
            receipt_sha=self.receipt_sha,
            branch_to_review=self.writer_branch,
            ledger=ledger,
            handover={"node": "rev-plain", "data_level": "normal", "purpose": "HANDOVER_FREE_TEXT_SENTINEL"},
            node={"id": "rev-plain", "type": "review", "purpose": "NODE_FREE_TEXT_SENTINEL"},
            config_dir=self.config_dir,
            now=1700000000.0,
        )
        self.assertEqual(res.status, "submitted", res)
        expected_bytes = cursor_cloud.compose_cloud_review_prompt(
            repo=self.REPO, base=self.base_sha, branch_to_review=self.writer_branch,
            receipt_sha=self.receipt_sha, nonce=res.nonce, verdict_file=res.verdict_file,
        ).encode("utf-8")
        self.assertEqual(self.fake_prompt_copy.read_bytes(), expected_bytes)

    def test_go_run_cursor_review_needs_stored_task_text_and_accepts_an_empty_one(self) -> None:
        spec_text = "Task acceptance instructions:\nUse a limit of one second.\nVerification commands:\ntrue"
        for label, task_text in (("missing", None), ("empty", "")):
            with self.subTest(case=label):
                go_root = Path(os.path.realpath(str(self.root / f"text_cursor_{label}")))
                go_state = go_root / "engine"
                go_state.mkdir(parents=True)
                (go_root / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}), encoding="utf-8")
                (go_root / "goal.md").write_text("Record the run.\n", encoding="utf-8")
                ledger, node_id = Ledger(str(go_state)), f"rev-text-{label}"
                res = cursor_cloud.execute_cursor_cloud_review(
                    self._make_review_record(node_id=node_id, task_id=node_id, spec_text=spec_text, review_task_text=task_text),
                    receipt_sha=self.receipt_sha, branch_to_review=self.writer_branch, ledger=ledger,
                    handover={"node": node_id, "data_level": "normal"}, config_dir=self.config_dir, now=1700000000.0,
                )
                if task_text is None:
                    self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "review_task_text_unavailable"))
                    self.assertFalse(self.fake_prompt_copy.exists())
                    self.assertFalse((go_state / "cursor_claims").exists())
                    self.assertFalse((go_state / "specs").exists())
                    self.assertEqual(ledger.read_events(), [])
                else:
                    self.assertEqual(res.status, "submitted", res)
                    self.assertIn("\nTask acceptance instructions:\n\nOriginal go goal:\n", self.fake_prompt_copy.read_text(encoding="utf-8"))

    def test_go_run_cursor_review_refuses_unreadable_goal_without_launch_claim_or_ledger(self) -> None:
        for label, body in (("missing", None), ("empty", b""), ("invalid_utf8", b"\xff\xfe")):
            with self.subTest(case=label):
                bad_root = Path(os.path.realpath(str(self.root / f"bad_cursor_{label}")))
                bad_state = bad_root / "engine"
                bad_state.mkdir(parents=True)
                (bad_root / "journal.json").write_text(json.dumps({"goal_file": "goal.md"}), encoding="utf-8")
                if body is not None:
                    (bad_root / "goal.md").write_bytes(body)
                if self.fake_prompt_copy.exists():
                    self.fake_prompt_copy.unlink()

                ledger = Ledger(str(bad_state))
                node_id = f"rev-bad-{label}"
                res = cursor_cloud.execute_cursor_cloud_review(
                    self._make_review_record(
                        node_id=node_id,
                        task_id=node_id,
                        spec_text="Task acceptance instructions:\nUse a limit of one second.\nVerification commands:\ntrue\n",
                    ),
                    receipt_sha=self.receipt_sha,
                    branch_to_review=self.writer_branch,
                    ledger=ledger,
                    handover={"node": node_id, "data_level": "normal"},
                    config_dir=self.config_dir,
                    now=1700000000.0,
                )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "review_goal_unreadable"))
                self.assertFalse(self.fake_prompt_copy.exists())
                self.assertFalse(cursor_cloud.has_inflight_claim(str(bad_state), node_id, node_id))
                self.assertFalse((bad_state / "cursor_claims").exists())
                self.assertEqual(ledger.read_events(), [])

    def test_collect_accepts_approve_and_reject_via_fetch_and_cat_file_no_checkout(self) -> None:
        for idx, (label, raw_v, expect_ok, expect_reason) in enumerate([("approve", "APPROVE", True, "review_approved"), ("reject", "REJECT", False, "review_rejected")], start=1):
            with self.subTest(verdict=label):
                self.tearDown(); self.setUp()
                ledger = Ledger(self.state)
                dres = self._dispatch_review(ledger, node_id=f"rev-{idx}")
                sentinel = f"LOCAL-FINDING-SENTINEL-{label}"
                tip = self._push_commit(dres.review_branch, parent_ref=self.receipt_sha, files={dres.verdict_file: self._verdict_bytes(raw_v, dres.nonce, self.receipt_sha, [f"{sentinel}:\tchecked"], newline="\r\n")}, tag=f"ok_{label}")
                seen: List[List[str]] = []

                def spy_git(cmd, cwd=None, env=None, timeout=None):
                    seen.append(list(cmd))
                    p = subprocess.run(list(cmd), cwd=cwd, env=(dict(env) if env is not None else None), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
                    return p.returncode, p.stdout, p.stderr

                _, mono, slp = self._fake_clock(0.0)
                cres = cursor_cloud.collect_cursor_cloud_review(dres, ledger=ledger, config_dir=self.config_dir, git_runner=spy_git, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
                self.assertEqual((cres.outcome, cres.approved, cres.verdict, cres.reason, cres.commit, cres.ledger_recorded), (label, expect_ok, label, expect_reason, tip, True))
                self.assertEqual(cres.findings, (f"{sentinel}:\tchecked",))
                self.assertTrue(any("fetch" in c for c in seen))
                self.assertTrue(any("cat-file" in c for c in seen))
                for forb in ("checkout", "switch", "worktree", "reset"):
                    self.assertFalse(any(forb in c for c in seen), seen)
                self.assertEqual(list((Path(self.state) / "cursor_scratch").iterdir()), [])
                rcpt = [ev for ev in ledger.read_events() if ev.get("type") == "receipt"][0]
                self.assertEqual(rcpt["review_findings"], [f"{sentinel}:\tchecked"])

    def test_collect_refuses_other_branch_two_commits_wrong_parent_extra_file_and_bad_content(self) -> None:
        # 1) Other branch forged in caller + other branch pushed on remote while recorded branch absent.
        ledger = Ledger(self.state)
        dres = self._dispatch_review(ledger)
        other_br = cursor_cloud.review_branch_name("rev-1", "f" * 24, "cursor_cloud")
        self._push_commit(other_br, parent_ref=self.receipt_sha, files={dres.verdict_file: self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha)}, tag="other_br")
        forged = cursor_cloud.CloudReviewDispatchResult(dres.status, dres.submitted, dres.retryable, dres.slot_kept, dres.node_id, dres.task_id, dres.attempt_id, other_br, dres.nonce, dres.receipt_sha, dres.dispatched_agent_id, dres.verdict_file, dres.expires_at, execution=dres.execution)
        calls: List[List[str]] = []
        cf = cursor_cloud.collect_cursor_cloud_review(forged, ledger=ledger, config_dir=self.config_dir, git_runner=lambda c, **kw: (calls.append(list(c)) or (0, b"", b"")), now=1700000010.0)
        self.assertEqual((cf.outcome, cf.approved, cf.reason), ("refused", False, "review_branch_mismatch"))
        self.assertEqual(calls, [])
        _, mono, slp = self._fake_clock(0.0)
        cm = self._collect_review(dres, ledger=ledger, timeout_s=3.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((cm.outcome, cm.approved, cm.reason, cm.ledger_recorded), ("missing", False, "review_verdict_missing", True))

        # 2) Structural + content refusals -> all review_unparseable, approved=False, ledger recorded.
        wrong_nonce, wrong_sha = "9" * 24, "b" * 40
        cases = [
            ("two_commits", False, lambda vf, vb: {"README.tmp": b"1\n"}, None, lambda vf, vb: {vf: vb}, "invalid_commit_parent"),
            ("parent_not_receipt", True, lambda vf, vb: {vf: vb}, None, None, "invalid_commit_parent"),
            ("extra_file", False, lambda vf, vb: {vf: vb, "EXTRA.txt": b"x\n"}, None, None, "extra_or_missing_files"),
            ("modified_code", False, lambda vf, vb: {vf: vb, "src/app.py": b"tampered\n"}, None, None, "extra_or_missing_files"),
            ("wrong_filename", False, lambda vf, vb: {"OTHER.txt": vb}, None, None, "wrong_verdict_file"),
            ("nested_verdict_path", False, lambda vf, vb: {f"nested/{vf}": vb}, None, None, "wrong_verdict_file"),
            ("empty_commit", False, lambda vf, vb: None, None, None, "extra_or_missing_files"),
            ("symlink_mode", False, lambda vf, vb: {vf: b"src/app.py"}, lambda vf: {vf: "120000"}, None, "wrong_file_mode"),
            ("exec_mode", False, lambda vf, vb: {vf: vb}, lambda vf: {vf: "100755"}, None, "wrong_file_mode"),
            ("wrong_nonce", False, lambda vf, vb: {vf: self._verdict_bytes("APPROVE", wrong_nonce, self.receipt_sha)}, None, None, "nonce_mismatch"),
            ("wrong_sha", False, lambda vf, vb: {vf: self._verdict_bytes("APPROVE", dres.nonce, wrong_sha)}, None, None, "sha_mismatch"),
            ("bad_first_line", False, lambda vf, vb: {vf: f"VERDICT: approve\nNONCE: {dres.nonce}\nSHA: {self.receipt_sha}\n".encode()}, None, None, "bad_first_line"),
            ("oversize", False, lambda vf, vb: {vf: vb + b"x" * (cursor_cloud.REVIEW_VERDICT_MAX_BYTES + 1)}, None, None, "oversize"),
            ("invalid_utf8", False, lambda vf, vb: {vf: vb + b"\xff\xfe\n"}, None, None, "invalid_utf8"),
            ("control_chars", False, lambda vf, vb: {vf: vb + b"bad\x00\x1b[31m\n"}, None, None, "control_chars"),
        ]
        for label, use_base_parent, files_fn, modes_fn, second_fn, exp_detail in cases:
            with self.subTest(case=label):
                self.tearDown(); self.setUp()
                ledger = Ledger(self.state)
                dres = self._dispatch_review(ledger)
                vb = self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha)
                if label == "wrong_sha":
                    files_val = {dres.verdict_file: self._verdict_bytes("APPROVE", dres.nonce, wrong_sha)}
                elif label == "bad_first_line":
                    files_val = {dres.verdict_file: f"VERDICT: approve\nNONCE: {dres.nonce}\nSHA: {self.receipt_sha}\n".encode()}
                else:
                    files_val = files_fn(dres.verdict_file, vb)
                self._push_commit(dres.review_branch, parent_ref=(self.base_sha if use_base_parent else self.receipt_sha), files=files_val, mode_overrides=(modes_fn(dres.verdict_file) if modes_fn else None), second_commit_files=(second_fn(dres.verdict_file, vb) if second_fn else None), tag=label)
                _, mono, slp = self._fake_clock(0.0)
                cres = self._collect_review(dres, ledger=ledger, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
                self.assertEqual((cres.outcome, cres.approved, cres.reason, cres.detail, cres.ledger_recorded), ("unparseable", False, "review_unparseable", exp_detail, True))

        # 3) Merge commit (2 parents: receipt_sha + base_sha) -> invalid_commit_parent.
        self.tearDown(); self.setUp()
        ledger = Ledger(self.state)
        dres = self._dispatch_review(ledger)
        work = self.root / "work_merge_commit"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(work))
        self.git(work, "config", "user.name", "Synth Reviewer")
        self.git(work, "config", "user.email", "synth-rev" + "@" + "example.invalid")
        self.git(work, "fetch", "-q", "origin", self.receipt_sha)
        self.git(work, "checkout", "-q", "-B", "tmp-merge", "FETCH_HEAD")
        (work / dres.verdict_file).write_bytes(self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha))
        self.git(work, "add", dres.verdict_file)
        tree_oid = self.git(work, "write-tree").strip()
        merge_sha = subprocess.check_output(
            ["git", "-C", str(work), "commit-tree", tree_oid, "-p", self.receipt_sha, "-p", self.base_sha, "-m", "merge"],
            env={**os.environ, "GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a" + "@" + "example.invalid", "GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a" + "@" + "example.invalid"},
        ).decode().strip()
        self.git(work, "push", "-q", "origin", f"{merge_sha}:refs/heads/{dres.review_branch}")
        _, mono, slp = self._fake_clock(0.0)
        cmrg = self._collect_review(dres, ledger=ledger, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((cmrg.outcome, cmrg.approved, cmrg.reason, cmrg.detail, cmrg.ledger_recorded), ("unparseable", False, "review_unparseable", "invalid_commit_parent", True))

        # 4) Rename case: moving an existing tracked file to the verdict filename must be refused.
        self.tearDown(); self.setUp()
        ledger = Ledger(self.state)
        dres = self._dispatch_review(ledger)
        work_rn = self.root / "work_rename_commit"
        self.git(self.root, "clone", "-q", str(self.bare_remote), str(work_rn))
        self.git(work_rn, "config", "user.name", "Synth Reviewer")
        self.git(work_rn, "config", "user.email", "synth-rev" + "@" + "example.invalid")
        self.git(work_rn, "fetch", "-q", "origin", self.receipt_sha)
        self.git(work_rn, "checkout", "-q", "-B", "tmp-rename", "FETCH_HEAD")
        self.git(work_rn, "mv", "src/app.py", dres.verdict_file)
        (work_rn / dres.verdict_file).write_bytes(self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha))
        self.git(work_rn, "add", dres.verdict_file)
        self.git(work_rn, "commit", "-q", "-m", "rename to verdict")
        self.git(work_rn, "push", "-q", "origin", f"HEAD:refs/heads/{dres.review_branch}")
        _, mono, slp = self._fake_clock(0.0)
        crn = self._collect_review(dres, ledger=ledger, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((crn.outcome, crn.approved, crn.reason, crn.detail, crn.ledger_recorded), ("unparseable", False, "review_unparseable", "extra_or_missing_files", True))

    def test_collect_bounded_fetch_and_pre_read_size_cap(self) -> None:
        def _make_spy():
            seen: List[List[str]] = []
            def spy(cmd, cwd=None, env=None, timeout=None):
                seen.append(list(cmd))
                p = subprocess.run(list(cmd), cwd=cwd, env=(dict(env) if env is not None else None), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
                return p.returncode, p.stdout, p.stderr
            return seen, spy

        # 1) Pre-read cat-file -s cap (allowFilter off): oversize fails BEFORE cat-file blob is invoked.
        ledger = Ledger(self.state)
        dres = self._dispatch_review(ledger)
        big_v = self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha) + (b"x" * (cursor_cloud.REVIEW_VERDICT_MAX_BYTES + 1))
        self._push_commit(dres.review_branch, parent_ref=self.receipt_sha, files={dres.verdict_file: big_v}, tag="preread_cap")
        seen1, spy1 = _make_spy()
        _, mono, slp = self._fake_clock(0.0)
        r1 = cursor_cloud.collect_cursor_cloud_review(dres, ledger=ledger, config_dir=self.config_dir, git_runner=spy1, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((r1.outcome, r1.approved, r1.reason, r1.detail), ("unparseable", False, "review_unparseable", "oversize"))
        self.assertTrue(any("cat-file" in c and "-s" in c for c in seen1), seen1)
        self.assertFalse(any("cat-file" in c and "blob" in c for c in seen1), seen1)

        # 2) Partial-clone server (uploadpack.allowFilter=true): extra huge blob rejected with ZERO blobs fetched.
        self.tearDown(); self.setUp()
        self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")
        ledger = Ledger(self.state)
        dres2 = self._dispatch_review(ledger)
        self._push_commit(dres2.review_branch, parent_ref=self.receipt_sha, files={dres2.verdict_file: self._verdict_bytes("APPROVE", dres2.nonce, self.receipt_sha), "HUGE.bin": b"z" * 100000}, tag="blobless_extra")
        seen2: List[List[str]] = []
        blobs_after_fetch: List[str] = []

        def spy2(cmd, cwd=None, env=None, timeout=None):
            seen2.append(list(cmd))
            p = subprocess.run(list(cmd), cwd=cwd, env=(dict(env) if env is not None else None), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
            if "fetch" in cmd:
                bare_dir = cmd[cmd.index("-C") + 1]
                objs = subprocess.check_output(["git", "-C", bare_dir, "rev-list", "--all", "--objects", "--missing=allow-any"], env=env, text=True)
                blobs_after_fetch.extend(ln for ln in objs.splitlines() if "HUGE.bin" in ln or dres2.verdict_file in ln)
            return p.returncode, p.stdout, p.stderr

        _, mono, slp = self._fake_clock(0.0)
        r2 = cursor_cloud.collect_cursor_cloud_review(dres2, ledger=ledger, config_dir=self.config_dir, git_runner=spy2, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((r2.outcome, r2.approved, r2.reason, r2.detail), ("unparseable", False, "review_unparseable", "extra_or_missing_files"))
        fetches2 = [c for c in seen2 if "fetch" in c]
        self.assertEqual(len(fetches2), 1, fetches2)
        self.assertIn("--filter=blob:none", fetches2[0])
        self.assertEqual(blobs_after_fetch, [])

        # 3) Partial-clone server: valid verdict fetches tree blobless first, then reads verdict via blob:limit.
        self.tearDown(); self.setUp()
        self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")
        ledger = Ledger(self.state)
        dres3 = self._dispatch_review(ledger)
        self._push_commit(dres3.review_branch, parent_ref=self.receipt_sha, files={dres3.verdict_file: self._verdict_bytes("APPROVE", dres3.nonce, self.receipt_sha)}, tag="blobless_ok")
        seen3, spy3 = _make_spy()
        _, mono, slp = self._fake_clock(0.0)
        r3 = cursor_cloud.collect_cursor_cloud_review(dres3, ledger=ledger, config_dir=self.config_dir, git_runner=spy3, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((r3.outcome, r3.approved, r3.reason), ("approve", True, "review_approved"))
        fetches3 = [c for c in seen3 if "fetch" in c]
        self.assertEqual(len(fetches3), 3, fetches3)
        self.assertIn("--filter=blob:none", fetches3[0])
        self.assertIn(f"--filter=blob:limit={cursor_cloud.REVIEW_VERDICT_MAX_BYTES + 1}", fetches3[1])

        # 4) Partial-clone server: oversize verdict excluded by blob:limit and never read with cat-file blob.
        self.tearDown(); self.setUp()
        self.git(self.bare_remote, "config", "uploadpack.allowFilter", "true")
        ledger = Ledger(self.state)
        dres4 = self._dispatch_review(ledger)
        big_v4 = self._verdict_bytes("APPROVE", dres4.nonce, self.receipt_sha) + (b"x" * (cursor_cloud.REVIEW_VERDICT_MAX_BYTES + 1))
        self._push_commit(dres4.review_branch, parent_ref=self.receipt_sha, files={dres4.verdict_file: big_v4}, tag="blobless_oversize")
        seen4, spy4 = _make_spy()
        _, mono, slp = self._fake_clock(0.0)
        r4 = cursor_cloud.collect_cursor_cloud_review(dres4, ledger=ledger, config_dir=self.config_dir, git_runner=spy4, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
        self.assertEqual((r4.outcome, r4.approved, r4.reason, r4.detail), ("unparseable", False, "review_unparseable", "oversize"))
        self.assertFalse(any("cat-file" in c and "blob" in c for c in seen4), seen4)

    def test_collect_vendor_agent_id_comparison_and_late_or_missing_guards(self) -> None:
        # 1) Vendor agent-id mismatch vs match
        ledger = Ledger(self.state)
        dres = self._dispatch_review(ledger)
        self._push_commit(dres.review_branch, parent_ref=self.receipt_sha, files={dres.verdict_file: self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha)}, tag="ag_mis")
        _, mono, slp = self._fake_clock(0.0)
        bad_ag = self._collect_review(dres, ledger=ledger, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono, reported_agent_id="bc_other_writer")
        self.assertEqual((bad_ag.outcome, bad_ag.approved, bad_ag.reason, bad_ag.detail, bad_ag.ledger_recorded), ("unparseable", False, "review_unparseable", "agent_mismatch", True))

        self.tearDown(); self.setUp()
        ledger = Ledger(self.state)
        dres2 = self._dispatch_review(ledger)
        self._push_commit(dres2.review_branch, parent_ref=self.receipt_sha, files={dres2.verdict_file: self._verdict_bytes("APPROVE", dres2.nonce, self.receipt_sha)}, tag="ag_ok")
        _, mono, slp = self._fake_clock(0.0)
        ok_ag = self._collect_review(dres2, ledger=ledger, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono, reported_agent_id=dres2.dispatched_agent_id)
        self.assertEqual((ok_ag.outcome, ok_ag.approved, ok_ag.reason), ("approve", True, "review_approved"))

        # 2) Late verdict past expires_at -> NEVER APPROVE, records ledger receipt, no silent local fallback.
        with patch.object(exec_local, "execute_local", side_effect=AssertionError("no silent local fallback")), patch.object(review_entry, "run_review", side_effect=AssertionError("no silent local review fallback")):
            self.tearDown(); self.setUp()
            ledger = Ledger(self.state)
            dres3 = self._dispatch_review(ledger, now=1700000000.0, wait_timeout_s=30.0)
            self._push_commit(dres3.review_branch, parent_ref=self.receipt_sha, files={dres3.verdict_file: self._verdict_bytes("APPROVE", dres3.nonce, self.receipt_sha)}, tag="late_exp")
            _, mono, slp = self._fake_clock(0.0)
            late1 = self._collect_review(dres3, ledger=ledger, now=1700000031.0, sleep_fn=slp, monotonic_fn=mono)
            self.assertEqual((late1.outcome, late1.approved, late1.verdict, late1.reason, late1.ledger_recorded), ("late", False, "late", "review_verdict_late", True))

            # 3) Late push stabilizing after expires_at during poll -> NEVER APPROVE.
            self.tearDown(); self.setUp()
            ledger = Ledger(self.state)
            dres4 = self._dispatch_review(ledger, now=1700000000.0, wait_timeout_s=5.0)
            pushed = [False]
            box, mono, orig_slp = self._fake_clock(0.0)

            def delayed_slp(dt: float) -> None:
                orig_slp(dt)
                if not pushed[0] and box[0] >= 6.0:
                    self._push_commit(dres4.review_branch, parent_ref=self.receipt_sha, files={dres4.verdict_file: self._verdict_bytes("APPROVE", dres4.nonce, self.receipt_sha)}, tag="late_poll")
                    pushed[0] = True

            late2 = self._collect_review(dres4, ledger=ledger, timeout_s=15.0, poll_s=3.0, now=1700000000.0, sleep_fn=delayed_slp, monotonic_fn=mono)
            self.assertEqual((late2.outcome, late2.approved, late2.reason, late2.ledger_recorded), ("late", False, "review_verdict_late", True))

            # 4) Late push after missing timeout receipt cannot become APPROVE.
            self.tearDown(); self.setUp()
            ledger = Ledger(self.state)
            dres5 = self._dispatch_review(ledger, now=1700000000.0, wait_timeout_s=30.0)
            _, mono, slp = self._fake_clock(0.0)
            miss = self._collect_review(dres5, ledger=ledger, timeout_s=3.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
            self.assertEqual((miss.outcome, miss.approved, miss.reason, miss.ledger_recorded), ("missing", False, "review_verdict_missing", True))
            self._push_commit(dres5.review_branch, parent_ref=self.receipt_sha, files={dres5.verdict_file: self._verdict_bytes("APPROVE", dres5.nonce, self.receipt_sha)}, tag="late_after_miss")
            _, mono2, slp2 = self._fake_clock(0.0)
            retry = self._collect_review(dres5, ledger=ledger, timeout_s=5.0, poll_s=1.0, now=1700000020.0, sleep_fn=slp2, monotonic_fn=mono2)
            self.assertEqual((retry.outcome, retry.approved, retry.reason), ("refused", False, "already_collected"))
            self.assertFalse(any(ev.get("review_verdict") == "approve" for ev in ledger.read_events()))

            # 5) Hand-crafted submit omitting expires_at -> NEVER skips cutoff, treated as late and recorded.
            self.tearDown(); self.setUp()
            ledger = Ledger(self.state)
            dres6 = self._dispatch_review(ledger, now=1700000000.0, wait_timeout_s=30.0)
            self._push_commit(dres6.review_branch, parent_ref=self.receipt_sha, files={dres6.verdict_file: self._verdict_bytes("APPROVE", dres6.nonce, self.receipt_sha)}, tag="missing_exp")
            # Rewrite ledger.jsonl stripping expires_at from submit to simulate missing deadline field.
            raw_lines = [json.loads(ln) for ln in Path(ledger.path).read_text(encoding="utf-8").splitlines() if ln.strip()]
            for ev in raw_lines:
                if ev.get("type") == "submit":
                    ev.pop("expires_at", None)
            Path(ledger.path).write_text("\n".join(json.dumps(ev) for ev in raw_lines) + "\n", encoding="utf-8")
            _, mono3, slp3 = self._fake_clock(0.0)
            no_exp = self._collect_review(dres6, ledger=ledger, now=1700000005.0, sleep_fn=slp3, monotonic_fn=mono3)
            self.assertEqual((no_exp.outcome, no_exp.approved, no_exp.verdict, no_exp.reason, no_exp.ledger_recorded), ("late", False, "late", "review_verdict_late", True))

    def test_collect_missing_verdict_replay_with_slow_ls_remote(self) -> None:
        # Issue 342 replay: each real ls-remote takes ~2 s, with no CPU load, and the same missing-verdict
        # collect calls (timeout_s=3.0, poll_s=1.0 on a fake clock) as the two tests above must still
        # report missing / review_verdict_missing / ledger recorded, not refused / ls_remote_failed.
        with self._slow_ls_remote_env():
            with self.subTest(case="other_branch_recorded_branch_absent"):
                ledger = Ledger(self.state)
                dres = self._dispatch_review(ledger)
                _, mono, slp = self._fake_clock(0.0)
                cm = self._collect_review(dres, ledger=ledger, timeout_s=3.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
                self.assertEqual((cm.outcome, cm.approved, cm.reason, cm.ledger_recorded), ("missing", False, "review_verdict_missing", True))
            with self.subTest(case="late_push_after_missing_timeout"):
                self.tearDown(); self.setUp()
                ledger = Ledger(self.state)
                dres5 = self._dispatch_review(ledger, now=1700000000.0, wait_timeout_s=30.0)
                _, mono, slp = self._fake_clock(0.0)
                miss = self._collect_review(dres5, ledger=ledger, timeout_s=3.0, poll_s=1.0, now=1700000010.0, sleep_fn=slp, monotonic_fn=mono)
                self.assertEqual((miss.outcome, miss.approved, miss.reason, miss.ledger_recorded), ("missing", False, "review_verdict_missing", True))

    def _configure_status_address(self):
        script = self.fake_script.read_text(encoding="utf-8")
        self.fake_script.write_text(script.replace("set -eu\n", 'set -eu\nC_API_BASE="http://127.0.0.1:1"\n'), encoding="utf-8")

    def _collect_with_status(self, answer, *, wait=900.0, poll_s=15.0, push_at=None, verdict="APPROVE", api_base=True, placement="cursor_cloud", oversleep=0.0):
        """Collect one review on a fake clock. Return the result, its end, the times of the questions and the new rows."""
        self.tearDown(); self.setUp()
        if api_base:
            self._configure_status_address()
        self._configure_env(wait_timeout_s=wait)
        if placement == "claude_cloud":
            # The same script with a status address, so only the placement can stop the question.
            config = self.config_dir / "local-exec.json"
            doc = json.loads(config.read_text(encoding="utf-8"))
            doc["claude_cloud"] = {key: doc["cursor_cloud"][key] for key in ("dispatch_script", "base", "wait_timeout_s", "poll_s")}
            config.write_text(json.dumps(doc), encoding="utf-8")
        ledger = Ledger(self.state)
        dres = self._dispatch_review(ledger, wait_timeout_s=wait)
        before = len(ledger.read_events())
        box, mono, advance = self._fake_clock()
        asked: List[float] = []
        pushed: List[str] = []

        def status(base, agent_id, **kw):
            self.assertEqual((base, agent_id), ("http://127.0.0.1:1", dres.dispatched_agent_id))
            asked.append(box[0])
            value = answer(box[0]) if callable(answer) else answer
            if isinstance(value, Exception):
                raise value
            return value

        def slp(dt):
            advance(dt + oversleep)
            if push_at is not None and box[0] >= push_at and not pushed:
                pushed.append(self._push_commit(dres.review_branch, parent_ref=self.receipt_sha, tag="grace",
                                                files={dres.verdict_file: self._verdict_bytes(verdict, dres.nonce, self.receipt_sha)}))

        with patch.object(cursor_cloud, "_fetch_cursor_agent_status", status):
            res = self._collect_review(dres, ledger=ledger, poll_s=poll_s, now=1700000000.0, sleep_fn=slp, monotonic_fn=mono, placement=placement)
        return res, box[0], asked, ledger.read_events()[before:]

    def _assert_missing(self, res, rows) -> None:
        self.assertEqual((res.outcome, res.approved, res.reason, res.exit_code, res.ledger_recorded), ("missing", False, "review_verdict_missing", 124, True))
        self.assertEqual([(r["type"], r["status"], r["reason"], r["review_verdict"]) for r in rows], [("receipt", "failed", "review_verdict_missing", "missing")])

    def test_ended_review_agent_without_push_is_missing_after_the_grace_time(self) -> None:
        for status in ("FINISHED", "ERROR", "CANCELLED", "EXPIRED"):
            with self.subTest(status=status):
                res, end, asked, rows = self._collect_with_status(lambda now: status if now >= 30.0 else "RUNNING")
                self._assert_missing(res, rows)
                self.assertEqual((end, asked), (30.0 + cursor_cloud._CURSOR_FINISHED_GRACE_S, [0.0, 15.0, 30.0, 45.0, 60.0, 75.0]))

    def test_late_wake_keeps_the_two_poll_rule_and_the_expiry(self) -> None:
        for push_at in (51.0, 62.0):
            with self.subTest(push_at=push_at):
                res, end, asked, rows = self._collect_with_status(
                    lambda now: "FINISHED" if now == 0 else "RUNNING", push_at=push_at, oversleep=2.0)
                self.assertEqual(end, 62.0)
                if push_at == 51.0:
                    self.assertEqual((res.outcome, asked), ("approve", [0.0, 17.0, 34.0]))
                    self.assertEqual([(r["type"], r["review_verdict"]) for r in rows], [("receipt", "approve")])
                else:
                    # Only the last poll sees this head.
                    self._assert_missing(res, rows)
                    self.assertEqual(asked, [0.0, 17.0, 34.0, 51.0])
        # At the review expiry too, a head that only the last poll sees is missing.
        res, end, _, rows = self._collect_with_status(
            lambda now: "FINISHED" if now == 0 else "RUNNING", wait=60.0, push_at=62.0, oversleep=2.0)
        self._assert_missing(res, rows)
        self.assertEqual(end, 62.0)
        # Past the review expiry (rec_exp), an oversleep still cannot approve a verdict that two polls saw.
        res_late, end_late, _, rows_late = self._collect_with_status(
            lambda now: "FINISHED" if now == 0 else "RUNNING", wait=60.0, push_at=51.0, oversleep=2.0)
        self.assertEqual((res_late.outcome, res_late.approved, res_late.reason, end_late), ("late", False, "review_verdict_late", 62.0))
        self.assertEqual([(r["type"], r["review_verdict"]) for r in rows_late], [("receipt", "late")])

    def test_real_git_final_poll_confirms_a_head_and_never_delivers_a_new_one(self) -> None:
        # Exact fake clock (left == 0.0 on the final poll) with real git_runner=None must not pass timeout=0.0.
        approved, missing = ("approve", True, "review_approved"), ("missing", False, "review_verdict_missing")
        for label, answer, wait, push_at, expected in (
            ("ended_prev_sha", "FINISHED", 900.0, 40.0, approved),
            ("ended_last_interval", "FINISHED", 900.0, 50.0, missing),
            ("running_prev_sha", "RUNNING", 60.0, 40.0, approved),
            ("running_last_interval", "RUNNING", 60.0, 50.0, missing),
            ("error_prev_sha", "error", 60.0, 40.0, approved),
            ("raises_prev_sha", RuntimeError("synthetic"), 60.0, 40.0, approved),
        ):
            with self.subTest(fake_clock=label):
                self.tearDown(); self.setUp()
                self._configure_status_address()
                self._configure_env(wait_timeout_s=wait)
                ledger = Ledger(self.state)
                dres = self._dispatch_review(ledger, wait_timeout_s=wait)
                staged = self._push_commit(
                    "workro/staged-verdict", parent_ref=self.receipt_sha, tag=label,
                    files={dres.verdict_file: self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha)},
                )
                self.git(self.bare_remote, "update-ref", "-d", "refs/heads/workro/staged-verdict")
                box, mono, advance = self._fake_clock()
                published = [False]

                def status(base, agent_id, **kw):
                    if isinstance(answer, Exception):
                        raise answer
                    return answer

                def slp(dt):
                    advance(dt)
                    if not published[0] and box[0] >= push_at:
                        self.git(self.bare_remote, "update-ref", f"refs/heads/{dres.review_branch}", staged)
                        published[0] = True

                with patch.object(cursor_cloud, "_fetch_cursor_agent_status", status):
                    res = cursor_cloud.collect_cursor_cloud_review(
                        dres, ledger=ledger, config_dir=self.config_dir, git_runner=None,
                        poll_s=15.0, now=1700000000.0, sleep_fn=slp, monotonic_fn=mono,
                    )
                self.assertEqual((res.outcome, res.approved, res.reason, box[0]), (*expected, 60.0))

        # Real time.monotonic / time.sleep + git_runner=None: normal sleep overshoot past deadline still confirms.
        for label, answer, grace_s, timeout_s, publish_on_call, expected in (
            ("ended_confirm", "FINISHED", 3.0, 30.0, 1, approved),
            ("ended_final_interval", "FINISHED", 3.0, 30.0, 2, missing),
            ("running_confirm", "RUNNING", 60.0, 3.0, 1, approved),
            ("error_confirm", "error", 60.0, 3.0, 1, approved),
            ("raises_confirm", RuntimeError("synthetic"), 60.0, 3.0, 1, approved),
        ):
            with self.subTest(real_clock=label):
                self.tearDown(); self.setUp()
                self._configure_status_address()
                self._configure_env(wait_timeout_s=30.0)
                ledger = Ledger(self.state)
                dres = self._dispatch_review(ledger, wait_timeout_s=30.0)
                staged = self._push_commit(
                    "workro/staged-verdict", parent_ref=self.receipt_sha, tag=label,
                    files={dres.verdict_file: self._verdict_bytes("APPROVE", dres.nonce, self.receipt_sha)},
                )
                self.git(self.bare_remote, "update-ref", "-d", "refs/heads/workro/staged-verdict")
                calls = [0]

                def status(base, agent_id, **kw):
                    calls[0] += 1
                    if calls[0] == publish_on_call:
                        self.git(self.bare_remote, "update-ref", f"refs/heads/{dres.review_branch}", staged)
                    if isinstance(answer, Exception):
                        raise answer
                    return answer

                started = time.monotonic()
                with patch.object(cursor_cloud, "_CURSOR_FINISHED_GRACE_S", grace_s), \
                     patch.object(cursor_cloud, "_fetch_cursor_agent_status", status):
                    res = cursor_cloud.collect_cursor_cloud_review(
                        dres, ledger=ledger, config_dir=self.config_dir, git_runner=None,
                        timeout_s=timeout_s, poll_s=1.5, now=1700000000.0,
                    )
                self.assertGreaterEqual(time.monotonic() - started, 3.0)
                self.assertEqual(calls[0], publish_on_call)
                self.assertEqual((res.outcome, res.approved, res.reason), expected)

    def test_status_read_uses_remaining_wait_and_cannot_trigger_a_late_git_poll(self) -> None:
        self._configure_status_address()
        ledger = Ledger(self.state)
        sent = self._dispatch_review(ledger, wait_timeout_s=30.0)
        before = len(ledger.read_events())
        _, mono, advance = self._fake_clock()
        polls = []
        self._push_commit(sent.review_branch, parent_ref=self.receipt_sha, tag="late",
                          files={sent.verdict_file: self._verdict_bytes("APPROVE", sent.nonce, self.receipt_sha)})

        def git(argv, **kwargs):
            if "ls-remote" in argv:
                polls.append(mono())
                if mono() == 0:
                    return 0, f"{self.receipt_sha}\t{argv[-1]}\n".encode(), b""
            return self._real_time_git(argv, **kwargs)

        def slow_read(*args):
            advance(1.5)
            return json.dumps({"id": sent.dispatched_agent_id, "status": "FINISHED"}).encode()

        with patch.object(cursor_cloud.urllib.request.OpenerDirector, "open") as request:
            response = request.return_value.__enter__.return_value
            response.headers = {}
            response.read.side_effect = slow_read
            res = cursor_cloud.collect_cursor_cloud_review(
                sent, ledger=ledger, config_dir=self.config_dir, git_runner=git, timeout_s=1.0, poll_s=0.25,
                now=1700000000.0, sleep_fn=advance, monotonic_fn=mono)
        self._assert_missing(res, ledger.read_events()[before:])
        self.assertEqual(request.call_args.kwargs["timeout"], 1.0)
        self.assertEqual(polls, [0.0])

    def test_review_agent_not_known_to_be_ended_waits_the_full_time(self) -> None:
        for label, answer, api_base in (("running", "RUNNING", True), ("error", "error", True),
                                        ("raises", RuntimeError("synthetic"), True), ("no_address", "FINISHED", False)):
            with self.subTest(case=label):
                res, end, asked, rows = self._collect_with_status(answer, wait=120.0, api_base=api_base)
                self._assert_missing(res, rows)
                self.assertEqual((end, asked), (120.0, [15.0 * n for n in range(8)] if api_base else []))

    def test_verdict_pushed_in_the_grace_time_needs_two_polls(self) -> None:
        # The last two cases see the head for the first time on the last poll, so it is not delivered.
        for verdict, outcome, push_at, poll_s, end_at in (("APPROVE", "approve", 20.0, 15.0, 45.0), ("REJECT", "reject", 20.0, 15.0, 45.0),
                                                          ("APPROVE", "missing", 60.0, 15.0, 60.0), ("REJECT", "missing", 60.0, 90.0, 60.0)):
            with self.subTest(verdict=verdict, push_at=push_at, poll_s=poll_s):
                res, end, _, rows = self._collect_with_status("FINISHED", push_at=push_at, verdict=verdict, poll_s=poll_s)
                self.assertEqual((res.outcome, res.approved, end), (outcome, outcome == "approve", end_at))
                if outcome == "missing":
                    self._assert_missing(res, rows)
                self.assertEqual([(r["type"], r["review_verdict"]) for r in rows], [("receipt", outcome)])

    def test_ended_answer_near_the_present_end_does_not_extend_the_wait(self) -> None:
        res, end, _, rows = self._collect_with_status(lambda now: "FINISHED" if now >= 90.0 else "RUNNING", wait=100.0)
        self._assert_missing(res, rows)
        self.assertEqual(end, 100.0)

    def test_claude_cloud_review_never_asks_for_the_agent_status(self) -> None:
        with patch.object(cursor_cloud, "review_branch_name", lambda node, nonce, placement="", real=cursor_cloud.review_branch_name: real(node, nonce, "cursor_cloud")):
            res, end, asked, rows = self._collect_with_status("FINISHED", wait=120.0, placement="claude_cloud")
        self.assertEqual((res.outcome, end, asked, len(rows)), ("missing", 120.0, [], 1))


class AgyCloudReviewStartsAtWriterTipTests(CliFlowMixin, unittest.TestCase):
    """The agy-cloud reviewer is started on the writer tip, never on the base (synthetic fixtures)."""

    def setUp(self) -> None:
        super().setUp()
        from tests import test_remote_review
        from tests._helpers_remote_dispatch import install_agy_orca_stub
        helper = test_remote_review.RemoteReviewTest
        for name in ("_write_orca_local_exec", "_set_repo_policy", "_make_record", "_push_branch_commit",
                     "_prepare_agy_review_repo", "_agy_review_record", "_submit_agy_review"):
            setattr(self, name, getattr(helper, name).__get__(self))
        install_agy_orca_stub(self)

    def test_agy_cloud_review_dispatch_carries_writer_tip_not_base(self) -> None:
        from tests._helpers_remote_dispatch import parse_fake_log
        import dataclasses
        from workro import orca_remote, remote_dispatch

        ledger, tip, _digest, _worker, now = self._prepare_agy_review_repo()
        self.assertNotEqual(tip, self.base_sha)
        log = self.root / "agy-review-tip.log"
        with patch.dict(os.environ, {"FAKE_LOG": str(log)}):
            execution = self._submit_agy_review(ledger, "rev-tip", now)
        self.assertEqual(execution.status, "submitted", execution)

        spec = Path(execution.spec_file).read_text(encoding="utf-8")
        self.assertIn(f"git checkout --detach {tip}", spec)
        self.assertIn("git fetch origin refs/heads/workro/writer", spec)
        self.assertIn(f"`git rev-parse HEAD` prints exactly `{tip}`", spec)
        self.assertIn(f"exactly one parent, `{tip}`", spec)
        self.assertIn("without committing or pushing anything", spec)
        self.assertNotIn(f"git checkout --detach {self.base_sha}", spec)
        self.assertIn(orca_remote.REVIEW_VERDICT_FILE, spec)

        launches = [c["argv"] for c in parse_fake_log(log) if c["argv"] and c["argv"][0] != "wait"]
        self.assertEqual(len(launches), 1, launches)
        argv = launches[0]
        child = argv[argv.index("--worktree") + 1].split("::", 1)[-1]
        head = subprocess.check_output(["git", "-C", child, "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(head, tip)
        self.assertNotEqual(head, self.base_sha)
        record = json.loads(Path(remote_dispatch._remote_worktree_record_path(
            ledger.state_dir, execution.task_id, execution.node_id, execution.attempt_id,
        )).read_text(encoding="utf-8"))
        self.assertEqual(record["base_sha"], tip)
        # The launch argv hands the writer tip to agy-dispatch.sh as --base, never the run base.
        self.assertEqual(argv[argv.index("--base") + 1], tip)
        self.assertNotIn(self.base_sha, argv)

        # A writer dispatch on the same lane still launches with the run base as --base.
        writer_log = self.root / "agy-writer-base.log"
        writer_rec = dataclasses.replace(
            self._make_record(agent="agy", model="gemini-2.5-pro", family="google", node_id="impl-base", task_id="impl-base"),
            lane="agy-cloud",
        )
        with patch.dict(os.environ, {"FAKE_LOG": str(writer_log)}):
            writer_exec = remote_dispatch.execute_remote(
                writer_rec, placement="agy_cloud", ledger=Ledger(str(self.root / "state-writer-base")),
                config_dir=self.config_dir, now=now,
            )
        self.assertEqual(writer_exec.status, "submitted", writer_exec)
        writer_launches = [c["argv"] for c in parse_fake_log(writer_log) if c["argv"] and c["argv"][0] != "wait"]
        self.assertEqual(len(writer_launches), 1, writer_launches)
        writer_argv = writer_launches[0]
        self.assertEqual(writer_argv[writer_argv.index("--base") + 1], self.base_sha)
        self.assertNotEqual(writer_argv[writer_argv.index("--base") + 1], tip)

    def test_agy_cloud_review_spec_names_only_repo_root_verdict_and_final_steps(self) -> None:
        import dataclasses
        from workro import orca_remote, remote_dispatch

        ledger, tip, _digest, _worker, now = self._prepare_agy_review_repo()
        node = "rev-spec"
        local_path = exec_local.verdict_path_for(ledger.state_dir, node, node, 1)
        record = dataclasses.replace(
            self._agy_review_record(node, task_id=node),
            spec_text=f"Goal: Review synth/repo and write 5-key verdict json to {local_path}.\nAllowed files: src/app.py",
        )
        ledger.append({"type": "graph_accepted", "node": node, "writer_node_id": "writer"})
        with patch.dict(os.environ, {"FAKE_LOG": str(self.root / "agy-review-spec.log")}):
            execution = remote_dispatch.execute_remote(record, placement="agy_cloud", ledger=ledger,
                                                       config_dir=self.config_dir, now=now)
        self.assertEqual(execution.status, "submitted", execution)
        spec = Path(execution.spec_file).read_text(encoding="utf-8")
        self.assertNotIn(local_path, spec)
        self.assertNotIn("verdicts/", spec)
        self.assertNotIn(".verdict.json", spec)
        self.assertIn(f"`{orca_remote.REVIEW_VERDICT_FILE}` at the repository root", spec)
        self.assertGreater(spec.index("Final steps"), spec.index("Trusted verdict wrapper"))
        final = spec[spec.index("Final steps"):spec.index("\n---\nmode: read-only")]
        steps = (
            f"Write only `{orca_remote.REVIEW_VERDICT_FILE}`",
            f'`git add {orca_remote.REVIEW_VERDICT_FILE} && git commit -m "review verdict"`',
            "Workro identity",
            "`git status --short`",
            "Push",
            "done marker",
        )
        positions = [final.find(step) for step in steps]
        self.assertTrue(all(p >= 0 for p in positions), (positions, final))
        self.assertEqual(positions, sorted(positions), final)
        self.assertTrue(final.rstrip().endswith("done marker."), final)

    def test_agy_cloud_review_collect_confirms_stale_or_exited_terminal_and_releases(self) -> None:
        from workro import dispatch, remote_dispatch, scheduler

        ledger, _tip, _digest, _worker, now = self._prepare_agy_review_repo()
        for mode, confirmed in (("stale", True), ("already_exited", True), ("close_failed", False)):
            with self.subTest(mode=mode):
                node = f"rev-stop-{mode.replace('_', '-')}"
                close_log = self.root / f"{node}-close"
                env = {"FAKE_LOG": str(self.root / f"{node}.log"), "FAKE_TERMINAL": f"term-{node}",
                       "FAKE_WAIT_RC": "20", "FAKE_WAIT_STDOUT": "", "FAKE_ORCA_CLOSE_LOG": str(close_log),
                       "FAKE_ORCA_STOP_MODE": mode}
                with patch.dict(os.environ, env):
                    execution = self._submit_agy_review(ledger, node, now)
                    before = len(ledger.read_events())
                    res = remote_dispatch.collect_remote(execution, ledger=ledger, config_dir=self.config_dir)
                events = ledger.read_events()
                appended = [(e["type"], e.get("state"), e.get("status"), e.get("reason")) for e in events[before:]]
                self.assertEqual(close_log.read_text(encoding="utf-8").split(), [execution.dispatch_id])
                if confirmed:
                    self.assertEqual((res.outcome, res.reason), ("failed", "orca_worker_stopped"))
                    self.assertEqual(appended, [
                        ("receipt", "failed", "failed", "orca_worker_stopped"),
                        ("worker_release", "released", "stopped_and_released", "orca_worker_stopped"),
                        ("release", None, "attempt_failed", "orca_worker_stopped"),
                    ])
                    submit, receipt, _ = dispatch.latest_node(events, node)
                    self.assertTrue(scheduler.is_confirmed_released_failed_writer(
                        receipt, submit, [e for e in events if e.get("node") == node]))
                else:
                    self.assertEqual((res.outcome, res.reason), ("failed", "agy_review_stop_unconfirmed"))
                    self.assertEqual(appended, [("receipt", "retryable_failed", "backpressure", "agy_review_stop_unconfirmed")])


if __name__ == "__main__":
    unittest.main()
