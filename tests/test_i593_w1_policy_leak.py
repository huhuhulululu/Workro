"""Regression tests for Card W1-1: policy fail-closed, Claude Cloud neutral identity, and leak_scan hardening."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from tests import config_test_dir
from workro import policy

REPO_ROOT = Path(__file__).resolve().parents[1]
SCANNER_PATH = REPO_ROOT / "scripts" / "leak_scan.py"
CLAUDE_DISPATCH_SCRIPT = REPO_ROOT / "scripts" / "cloud" / "claude-cloud-dispatch.sh"

_FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

record = Path(os.environ["FAKE_RECORD"])
with record.open("w", encoding="utf-8") as fh:
    json.dump({"args": sys.argv[1:], "env": dict(os.environ)}, fh)
sys.stderr.write("https://claude." + "ai/code/session-w1-neutral\\n")
sys.stderr.flush()
"""


def _signed_policy(repos: dict, **extra) -> dict:
    doc = {"version": 1, "repos": repos, **extra}
    doc["sha256"] = policy.policy_digest(doc)
    return doc


def _load_scanner_module():
    spec = importlib.util.spec_from_file_location("_leak_scan_w1_test", SCANNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PolicyFailClosedW1Tests(unittest.TestCase):
    """Verify policy_denied_placements fails closed and local_repo_policy_is_phi checks legacy policy."""

    def test_policy_denied_placements_fails_closed_on_invalid_workro_entry(self) -> None:
        bad_values = (
            "remote-a",
            [],
            ["remote-b"],
            ["REMOTE-A"],
            ["local"],
            ["remote-a", "remote-a"],
            [123],
            [" remote-a "],
        )
        for bad in bad_values:
            with self.subTest(bad=bad):
                repo_pol = _signed_policy({"acme/app": {"local_only": False, "denied_placements": bad}})
                self.assertEqual(
                    policy.policy_denied_placements("acme/app", repo_pol),
                    policy.DENIABLE_PLACEMENTS,
                )

    def test_policy_denied_placements_fails_closed_on_invalid_legacy_entry(self) -> None:
        repo_pol = _signed_policy({"acme/app": {"local_only": False, "denied_placements": ["remote-a"]}})
        for bad in (["typo-place"], [], "agy_cloud", ["agy_cloud", "agy_cloud"], ["local"]):
            with self.subTest(bad=bad):
                legacy_pol = {"repos": {"acme/app": {"local_only": False, "denied_placements": bad}}}
                # Explicit legacy_policy argument
                self.assertEqual(
                    policy.policy_denied_placements("acme/app", repo_pol, legacy_pol),
                    policy.DENIABLE_PLACEMENTS,
                )
                # Embedded legacy_policy via merge_repo_policies
                merged = policy.merge_repo_policies(repo_pol, legacy_pol)
                self.assertIsNotNone(merged)
                self.assertEqual(
                    policy.policy_denied_placements("acme/app", merged),
                    policy.DENIABLE_PLACEMENTS,
                )

    def test_policy_denied_placements_preserves_valid_union_and_absent_semantics(self) -> None:
        repo_pol = _signed_policy({"acme/app": {"local_only": False, "denied_placements": ["remote-a"]}})
        legacy_pol = {"repos": {"Acme/App": {"local_only": False, "denied_placements": ["agy_cloud"]}}}
        self.assertEqual(
            policy.policy_denied_placements("acme/app", repo_pol, legacy_pol),
            frozenset({"remote-a", "agy_cloud"}),
        )
        self.assertEqual(policy.policy_denied_placements("acme/other", repo_pol, legacy_pol), frozenset())

    def test_local_repo_policy_is_phi_consults_legacy_policy_path(self) -> None:
        with config_test_dir() as tmp:
            cfg = Path(tmp)
            legacy = {"repos": {"acme/clinic": {"local_only": True, "repo_class": "phi"}}}
            (cfg / "legacy.json").write_text(json.dumps(legacy), encoding="utf-8")
            main_pol = _signed_policy(
                {"acme/clinic": {"local_only": False, "repo_class": "normal"}},
                legacy_policy_path="legacy.json",
            )
            (cfg / "repo-policy.json").write_text(json.dumps(main_pol), encoding="utf-8")
            self.assertTrue(policy.local_repo_policy_is_phi("Acme/Clinic", config_dir=cfg))
            self.assertFalse(policy.local_repo_policy_is_phi("acme/other", config_dir=cfg))

    def test_local_repo_policy_is_phi_consults_config_json_legacy_even_when_repo_policy_missing(self) -> None:
        with config_test_dir() as tmp:
            cfg = Path(tmp)
            legacy = {"repos": {"acme/records": {"local_only": True, "source": "PHI"}}}
            (cfg / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
            (cfg / "config.json").write_text(
                json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}),
                encoding="utf-8",
            )
            # repo-policy.json intentionally absent
            self.assertTrue(policy.local_repo_policy_is_phi("acme/records", config_dir=cfg))
            self.assertTrue(policy.local_repo_policy_is_phi("ACME/RECORDS", config_dir=cfg))
            self.assertFalse(policy.local_repo_policy_is_phi("acme/public", config_dir=cfg))

    def test_local_repo_policy_is_phi_rejects_traversal_and_symlink_legacy(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            cfg.mkdir()
            outside = root / "outside.json"
            outside.write_text(
                json.dumps({"repos": {"acme/secret": {"local_only": True, "repo_class": "phi"}}}),
                encoding="utf-8",
            )
            (cfg / "linked.json").symlink_to(outside)
            for bad_name in ("../outside.json", "linked.json"):
                with self.subTest(bad_name=bad_name):
                    (cfg / "config.json").write_text(
                        json.dumps({"legacy_repo_policy_path": bad_name}),
                        encoding="utf-8",
                    )
                    self.assertFalse(policy.local_repo_policy_is_phi("acme/secret", config_dir=cfg))


class ClaudeCloudNeutralIdentityTests(unittest.TestCase):
    """Verify scripts/cloud/claude-cloud-dispatch.sh enforces neutral identity and bans Co-Authored-By."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        fake = self.root / "claude"
        fake.write_text(_FAKE_CLAUDE, encoding="utf-8")
        fake.chmod(0o700)
        self.record = self.root / "record.json"
        self.spec_path = self.root / "spec.json"
        self.config_path = self.root / "local-exec.json"
        self.spec = {
            "repo": "fixture/repo",
            "model": "sonnet[1m]",
            "sample": "synthetic only",
            "base": "a" * 40,
            "branch_out": "workro/fixture-neutral",
            "agent": "claude",
            "write": ["src/example.py"],
            "goal": "Do fixture work.\n\nCommit trailer (required): Workro-Attempt-UUID: fixture-w1",
        }
        self.spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        self.config_path.write_text(
            json.dumps({"repos": {self.spec["repo"]: str(self.checkout)}}),
            encoding="utf-8",
        )
        self.env = {
            "PATH": os.pathsep.join((str(self.root), str(Path(sys.executable).parent), os.defpath)),
            "HOME": str(self.root),
            "WORKRO_CONFIG_DIR": str(self.root),
            "FAKE_RECORD": str(self.record),
            "EMAIL": "".join(("host-leak", "@", "example.invalid")),
        }

    def _run_dispatch(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(CLAUDE_DISPATCH_SCRIPT), "--spec-file", str(self.spec_path), "--lane", "claude-cloud"],
            cwd=self.root,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_default_neutral_identity_and_co_authored_by_ban(self) -> None:
        res = self._run_dispatch()
        self.assertEqual(res.returncode, 0, res.stderr)
        rec = json.loads(self.record.read_text(encoding="utf-8"))
        prompt = rec["args"][1]
        expected_email = "@".join(("noreply", "users.noreply.github.com"))
        self.assertIn(f"Workro <{expected_email}>", prompt)
        self.assertIn("git config user.name", prompt)
        self.assertIn("git config user.email", prompt)
        self.assertIn("Co-Authored-By:", prompt)
        self.assertNotIn("EMAIL", rec["env"])
        self.assertEqual(rec["env"].get("GIT_AUTHOR_NAME"), "Workro")
        self.assertEqual(rec["env"].get("GIT_AUTHOR_EMAIL"), expected_email)
        self.assertEqual(rec["env"].get("GIT_COMMITTER_NAME"), "Workro")
        self.assertEqual(rec["env"].get("GIT_COMMITTER_EMAIL"), expected_email)

    def test_configured_neutral_identity_and_invalid_identity_fails_closed(self) -> None:
        custom_email = "@".join(("bot", "example.invalid"))
        self.config_path.write_text(
            json.dumps({
                "repos": {self.spec["repo"]: str(self.checkout)},
                "claude_cloud": {"worker_identity": {"name": "Workro Bot", "email": custom_email}},
            }),
            encoding="utf-8",
        )
        res = self._run_dispatch()
        self.assertEqual(res.returncode, 0, res.stderr)
        rec = json.loads(self.record.read_text(encoding="utf-8"))
        prompt = rec["args"][1]
        self.assertIn(f"Workro Bot <{custom_email}>", prompt)
        self.assertEqual(rec["env"].get("GIT_AUTHOR_NAME"), "Workro Bot")
        self.assertEqual(rec["env"].get("GIT_AUTHOR_EMAIL"), custom_email)

        # Invalid worker_identity must fail closed before launching CLI
        self.record.unlink()
        self.config_path.write_text(
            json.dumps({
                "repos": {self.spec["repo"]: str(self.checkout)},
                "claude_cloud": {"worker_identity": {"name": "Bad\nName", "email": custom_email}},
            }),
            encoding="utf-8",
        )
        bad_res = self._run_dispatch()
        self.assertEqual(bad_res.returncode, 16)
        self.assertFalse(self.record.exists())


class LeakScanHardeningW1Tests(unittest.TestCase):
    """Verify new leak_scan detectors, false-positive boundaries, and hot-regex performance."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(os.path.realpath(self._tmp.name)) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = os.environ.copy()
        self.env.pop("WORKRO_LEAK_WORDS_FILE", None)

    def _write(self, rel: str, text: str) -> None:
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "--", rel], cwd=self.repo, check=True)

    def _scan(self) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCANNER_PATH)],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_tailscale_cgnat_ipv4_range(self) -> None:
        hits = [
            ".".join(("100", "64", "0", "1")),
            ".".join(("100", "92", "41", "18")),
            ".".join(("100", "127", "255", "254")) + ":8080",
        ]
        self._write("probe.txt", "\n".join(hits) + "\n")
        res = self._scan()
        self.assertEqual(res.returncode, 1, res.stderr)
        for ln, val in enumerate(hits, 1):
            self.assertIn(f"probe.txt:{ln}:private-ip:", res.stdout)
            self.assertNotIn(val.split(":")[0], res.stdout + res.stderr)

        clean = [
            ".".join(("100", "63", "255", "255")),
            ".".join(("100", "128", "0", "1")),
            ".".join(("100", "92", "256", "1")),
            "v" + ".".join(("100", "92", "41", "18")),
        ]
        self._write("probe.txt", "\n".join(clean) + "\n")
        ok = self._scan()
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_ipv6_ula_detection_and_boundaries(self) -> None:
        ula_samples = [
            ":".join(("fd7a", "115c", "a1e0", "", "1")),
            ":".join(("fd00", "", "1")),
            "[" + ":".join(("fd9b", "2a4c", "8810", "", "42")) + "]:8080",
            ":".join(("FD12", "9876", "ABCD", "", "9")),
        ]
        self._write("probe.txt", "\n".join(ula_samples) + "\n")
        res = self._scan()
        self.assertEqual(res.returncode, 1, res.stderr)
        for ln in range(1, len(ula_samples) + 1):
            self.assertIn(f"probe.txt:{ln}:private-ip:", res.stdout)

        clean = [
            "fe80::1",
            "2001:db8::1",
            "::1",
            'fd12: "yaml_value"',
        ]
        self._write("probe.txt", "\n".join(clean) + "\n")
        ok = self._scan()
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_slack_instabox_and_aws_asia_keys(self) -> None:
        samples = [
            ("secret-slack", "".join(("xo", "xb-", "1234" * 5))),
            ("secret-slack", "".join(("xo", "xp-", "9876543210-abcdef"))),
            ("secret-slack", "".join(("xo", "xa-", "2-abcdef123456"))),
            ("secret-slack", "".join(("xo", "xr-", "abcdef123456"))),
            ("secret-slack", "".join(("xo", "xs-", "abcdef123456"))),
            ("secret-instabox", "".join(("ib", "k_", "a1b2c3d4e5f6"))),
            ("secret-asia", "".join(("AS", "IA", "Q7W2E9R4T6Y1U3I5"))),
        ]
        for idx, (kind, val) in enumerate(samples):
            with self.subTest(kind=kind, idx=idx):
                self._write("probe.txt", f"token={val}\n")
                res = self._scan()
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertIn(f"probe.txt:1:{kind}:", res.stdout)
                self.assertNotIn(val, res.stdout + res.stderr)

        clean = [
            "".join(("X", "AS", "IA", "Q7W2E9R4T6Y1U3I5")),
            "".join(("AS", "IA", "Q7W2E9R4T6Y1U3I")),
            "".join(("AS", "IA", "Q7W2E9R4T6Y1U3I5Z")),
            r"ibk_[A-Za-z0-9_-]{8,}",
            r"xox[baprs]-[A-Za-z0-9_-]{8,}",
        ]
        self._write("probe.txt", "\n".join(clean) + "\n")
        ok = self._scan()
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_personal_email_direct_and_concatenated(self) -> None:
        gmail_dom = "".join(("gm", "ail.com"))
        icloud_dom = "".join(("ic", "loud.com"))
        relay_dom = "".join(("privaterelay.", "appleid.com"))
        lines = [
            "".join(("联系bob", "@", gmail_dom)),
            "".join(("@", icloud_dom)),
            "".join(("@", relay_dom)),
            f'"alice" + "@{gmail_dom}"',
            '"bob" + "@" + "' + icloud_dom[:2] + '" + "' + icloud_dom[2:] + '"',
            '"id" + "@" + "' + relay_dom[:13] + '" + "' + relay_dom[13:] + '"',
            f'"carol" "@{gmail_dom}"',
        ]
        self._write("probe.txt", "\n".join(lines) + "\n")
        res = self._scan()
        self.assertEqual(res.returncode, 1, res.stderr)
        for ln in range(1, len(lines) + 1):
            self.assertIn(f"probe.txt:{ln}:personal-email:", res.stdout, res.stdout)

        # Benign neutral noreply and example domains stay clean when concatenated
        benign = [
            '"noreply" + "@" + "users.noreply.github.com"',
            '"bot" + "@" + "example.invalid"',
        ]
        self._write("probe.txt", "\n".join(benign) + "\n")
        ok = self._scan()
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_ssh_and_codex_private_auth_paths(self) -> None:
        ssh_ed = "/".join(("~", ".ssh", "".join(("id_", "ed25519"))))
        ssh_ed_work = ssh_ed + "_work"
        ssh_rsa = "/".join(("$HOME", ".ssh", "".join(("id_", "rsa"))))
        ssh_rsa_ci = ssh_rsa + "-ci"
        ssh_ed_pub_pem = ssh_ed_work + ".pub.pem"
        codex_auth = "/".join(("~", "".join((".co", "dex")), "".join(("au", "th.json"))))
        codex_home = "/".join(("${HOME}", "".join((".co", "dex")), "".join(("au", "th.json"))))
        lines = [ssh_ed, ssh_ed_work, ssh_rsa, ssh_rsa_ci, ssh_ed_pub_pem, codex_auth, codex_home]
        self._write("probe.txt", "\n".join(lines) + "\n")
        res = self._scan()
        self.assertEqual(res.returncode, 1, res.stderr)
        for ln in range(1, len(lines) + 1):
            self.assertIn(f"probe.txt:{ln}:private-auth-path:", res.stdout, res.stdout)

        # Public keys (.pub), including suffixed key names, are not private keys
        pub_lines = [
            ssh_ed + ".pub",
            ssh_ed_work + ".pub",
            ssh_rsa_ci + ".pub",
            ssh_ed + ".work.pub",
            f"Upload {ssh_ed_work}.pub.",
        ]
        self._write("probe.txt", "\n".join(pub_lines) + "\n")
        ok = self._scan()
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)

    def test_private_host_adversarial_long_line_linear_time(self) -> None:
        scanner = _load_scanner_module()
        host = ".".join(("mybox", "local"))
        self._write("probe.txt", ("a." * 50000) + f" {host}\n")
        buf = io.StringIO()
        t0 = time.perf_counter()
        with contextlib.redirect_stdout(buf):
            rc = scanner.scan(self.repo, ["probe.txt"], {}, [])
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(rc, 1)
        self.assertIn("probe.txt:1:private-host:", buf.getvalue())

    def test_leak_scan_exits_zero_on_workro_repo(self) -> None:
        res = subprocess.run(
            [sys.executable, str(SCANNER_PATH)],
            cwd=REPO_ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
