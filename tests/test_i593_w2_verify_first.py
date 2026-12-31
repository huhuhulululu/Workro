"""Regression tests for Card W2-4: verify-before-review, verify_groups preservation, and built-in leak scan fallback."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests._helpers_cli_run import git_identity_env
from tests.synthetic_shapes import macos_home_path, mail_address, private_ipv4, tailnet_host
from tests import test_red_verify_rework as red
from tests._helpers_workro_run import REPO_KEY, _WorkroRunRealEndToEndBase
from workro import accept, early_ci, ledger, preflight_gate

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER_PATH = REPO_ROOT / "bin" / "workro-run"


def _load_driver_module():
    loader = importlib.machinery.SourceFileLoader("workro_run_w2_4_test", str(DRIVER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _run_git(cwd: Path, env: dict[str, str], *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args],
        env=env,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


class TestVerifyGroupsPolicyPreservation(unittest.TestCase):
    def test_run_policy_document_preserves_repo_verify_groups_without_cli_override(self) -> None:
        driver = _load_driver_module()
        repo = "org-synth/demo-repo"
        groups = [
            ["python3 -I -B -c 'print(1)'"],
            ["python3 -I -B -c 'print(2)'"],
        ]
        with tempfile.TemporaryDirectory(prefix="workro-w2-4-pol-") as tmp:
            cfg_dir = Path(tmp).resolve()
            (cfg_dir / "accept-policy.json").write_text(
                json.dumps(
                    {
                        "verify_groups": [["echo top-level-fallback"]],
                        "repos": {
                            repo: {
                                "repo": repo,
                                "verify_groups": groups,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            doc = driver.run_policy_document(str(cfg_dir), repo, [])
            self.assertEqual(doc["repos"][repo]["verify_groups"], groups)
            self.assertEqual(
                driver.policy_commands(doc, repo),
                ["python3 -I -B -c 'print(1)'", "python3 -I -B -c 'print(2)'"],
            )
            self.assertEqual(driver.policy_verify_groups(doc, repo), groups)

            # Explicit --verify override still strips top-level and repo-level verify_groups (PR #828 guard).
            override = ["python3 -I -B -c 'print(9)'"]
            doc_override = driver.run_policy_document(str(cfg_dir), repo, override)
            self.assertNotIn("verify_groups", doc_override)
            self.assertNotIn("verify_groups", doc_override["repos"][repo])
            self.assertEqual(doc_override["repos"][repo]["verify_commands"], override)
            self.assertIsNone(driver.policy_verify_groups(doc_override, repo))


class TestBuiltInLeakScanFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-w2-4-leak-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        self.env = git_identity_env(self.home, isolate_config=True)
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)

    def _init_repo_without_scanner(
        self,
        *,
        base_files: dict[str, str] | None = None,
    ) -> tuple[Path, Path, str]:
        bare = self.tmp / "remote.git"
        if bare.exists():
            shutil.rmtree(bare)
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=self.env, check=True)
        wt = self.tmp / "wt"
        if wt.exists():
            shutil.rmtree(wt)
        wt.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(wt)], env=self.env, check=True)
        files: dict[str, str] = {
            "src/app.py": "def value():\n    return 1\n",
            "note.txt": "base\n",
        }
        if base_files:
            files.update(base_files)
        for rel, content in files.items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _run_git(wt, self.env, "add", ".")
        _run_git(wt, self.env, "commit", "-q", "-m", "base")
        base_sha = _run_git(wt, self.env, "rev-parse", "HEAD")
        _run_git(wt, self.env, "push", "-q", bare.as_uri(), "HEAD:refs/heads/main")
        return wt, bare, base_sha

    def _commit_and_push(
        self,
        wt: Path,
        bare: Path,
        branch: str,
        updates: dict[str, str | bytes],
    ) -> str:
        _run_git(wt, self.env, "checkout", "-q", "-B", branch, "main")
        for rel, content in updates.items():
            path = wt / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        _run_git(wt, self.env, "add", "-A")
        _run_git(wt, self.env, "commit", "-q", "-m", f"update {branch}")
        tip = _run_git(wt, self.env, "rev-parse", "HEAD")
        _run_git(wt, self.env, "push", "-q", "-f", bare.as_uri(), f"HEAD:refs/heads/{branch}")
        return tip

    def _policy(self) -> dict:
        return {"repos": {REPO_KEY: {"verify_commands": ["python3 -c 'print(1)'"]}}}

    def _run_both_modes(self, wt: Path, bare: Path, branch: str, base_sha: str, tip: str, allowed: list[str]) -> None:
        preflight_gate.check_writer_revision(
            "run1-impl",
            repo=REPO_KEY,
            base_sha=base_sha,
            tip_sha=tip,
            allowed_files=allowed,
            risk="small",
            accept_policy=self._policy(),
            remote_writer=False,
            writer_worktree=str(wt),
        )
        preflight_gate.check_writer_revision(
            "run1-impl",
            repo=REPO_KEY,
            base_sha=base_sha,
            tip_sha=tip,
            allowed_files=allowed,
            risk="small",
            accept_policy=self._policy(),
            remote_writer=True,
            branch=branch,
            push_url=bare.as_uri(),
            state_dir=str(self.state_dir),
        )

    def test_builtin_diff_fallback_enforces_secret_rules_only_without_repo_scanner(self) -> None:
        wt, bare, base_sha = self._init_repo_without_scanner()
        # Construct all synthetic secret shapes programmatically so leak_scan stays exit 0.
        sk_token = "sk" + "-" + "a1b2" * 8
        aws_key = "AK" + "IA" + "0123456789ABCDEF"
        gh_token = "gh" + "p_" + "a1b2c3d4" * 4
        gh_pat = "github_" + "pat_" + "a1b2c3d4" * 4
        slack_token = "xox" + "b-" + "1234" * 5
        pem_hdr = "-" * 5 + "BE" + "GIN RSA PRI" + "VATE KE" + "Y" + "-" * 5
        hex40 = "a1b2c3d4e5" * 4
        bearer_hex = "Authorization: " + "Bearer " + hex40
        cases = (
            ("sk_key", f"TOKEN = {sk_token!r}\n", sk_token),
            ("aws_key", f"AWS = {aws_key!r}\n", aws_key),
            ("gh_token", f"GH = {gh_token!r}\n", gh_token),
            ("gh_pat", f"PAT = {gh_pat!r}\n", gh_pat),
            ("slack_token", f"SLACK = {slack_token!r}\n", slack_token),
            ("pem_key", f"KEY = {pem_hdr!r}\n", "PRIVATE KEY"),
            ("bearer_hex", f"HDR = {bearer_hex!r}\n", hex40),
        )
        for label, payload, secret_fragment in cases:
            for remote in (False, True):
                with self.subTest(kind=label, remote=remote):
                    tip = self._commit_and_push(wt, bare, f"workro/leak-{label}", {"src/app.py": payload})
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            repo=REPO_KEY,
                            base_sha=base_sha,
                            tip_sha=tip,
                            allowed_files=["src/app.py"],
                            risk="small",
                            accept_policy=self._policy(),
                            remote_writer=remote,
                            writer_worktree=str(wt),
                            branch=f"workro/leak-{label}",
                            push_url=bare.as_uri(),
                            state_dir=str(self.state_dir),
                        )
                    self.assertIn("leak_detected", str(ctx.exception))
                    self.assertNotIn(secret_fragment, str(ctx.exception))

    def test_builtin_diff_fallback_allows_public_hygiene_shapes_and_blocks_secrets_in_text_and_quoted_binary(self) -> None:
        wt, bare, base_sha = self._init_repo_without_scanner()
        # Construct non-secret hygiene shapes programmatically so scripts/leak_scan.py stays exit 0.
        sample_email = mail_address("user", "example.org")
        mac_home = macos_home_path("dev", "proj")
        linux_home = "/" + "ho" + "me/dev/proj"
        priv_ip = private_ipv4(10, 20, 30, 40)
        priv_host = tailnet_host("box", "tail9")
        generic_entropy = "".join(("Ab3d", "Ef7h", "Ij2k", "Lm9n", "Op4q", "Rs6t", "Uv8w", "Xy5z"))
        self.assertTrue(preflight_gate._high_entropy(generic_entropy))

        hygiene_tip = self._commit_and_push(
            wt,
            bare,
            "workro/private-repo-hygiene-pass",
            {
                "src/app.py": (
                    f"MAIL = {sample_email!r}\n"
                    f"MAC_DIR = {mac_home!r}\n"
                    f"LINUX_DIR = {linux_home!r}\n"
                    f"PRIVATE_IP = {priv_ip!r}\n"
                    f"TAILNET = {priv_host!r}\n"
                    f"TEST_ID = {generic_entropy!r}\n"
                ),
                'src/foo"bar.bin': b"\x00\x01" + f"{sample_email} {priv_ip} {generic_entropy}\n".encode("utf-8"),
            },
        )
        self._run_both_modes(wt, bare, "workro/private-repo-hygiene-pass", base_sha, hygiene_tip, ["src/**"])

        # Real secret-* credentials in text OR in a C-quoted binary path are still refused.
        sk_token = "sk" + "-" + "f1e2" * 8
        for label, updates in (
            ("text_secret", {"src/app.py": f"API_KEY = {sk_token!r}\n"}),
            ("quoted_binary_secret", {'src/foo"bar.bin': b"\x00\x01payload " + f"key={sk_token}\n".encode("utf-8")}),
        ):
            tip = self._commit_and_push(wt, bare, f"workro/fallback-{label}", updates)
            for remote in (False, True):
                with self.subTest(case=label, remote=remote):
                    with self.assertRaises(accept.ReviewRejected) as ctx:
                        preflight_gate.check_writer_revision(
                            "run1-impl",
                            repo=REPO_KEY,
                            base_sha=base_sha,
                            tip_sha=tip,
                            allowed_files=["src/**"],
                            risk="small",
                            accept_policy=self._policy(),
                            remote_writer=remote,
                            writer_worktree=str(wt),
                            branch=f"workro/fallback-{label}",
                            push_url=bare.as_uri(),
                            state_dir=str(self.state_dir),
                        )
                    self.assertIn("leak_detected", str(ctx.exception))
                    self.assertNotIn(sk_token, str(ctx.exception))

    def test_builtin_diff_fallback_has_zero_false_positives_on_clean_diff_and_untouched_legacy_lines(self) -> None:
        # Target repo has no scripts/leak_scan.py and an untouched pre-existing secret on line 1.
        legacy_secret = "sk" + "-" + "9988" * 8
        wt, bare, base_sha = self._init_repo_without_scanner(
            base_files={"src/app.py": f"# legacy: {legacy_secret}\ndef value():\n    return 1\n"}
        )
        clean_tip = self._commit_and_push(
            wt,
            bare,
            "workro/clean-diff",
            {"src/app.py": f"# legacy: {legacy_secret}\ndef value():\n    return 2\n"},
        )
        self._run_both_modes(wt, bare, "workro/clean-diff", base_sha, clean_tip, ["src/app.py"])

    def test_builtin_diff_fallback_honors_base_allowlist_blocks_tip_allowlist_and_scans_utf16_binary(self) -> None:
        allow_secret = "sk" + "-" + "b2c3" * 8
        wt, bare, base_sha = self._init_repo_without_scanner(
            base_files={".leakscan-allow": f"src/app.py:{allow_secret}\n"}
        )
        ok_tip = self._commit_and_push(wt, bare, "workro/base-allow", {"src/app.py": f"val = {allow_secret!r}\n"})
        self._run_both_modes(wt, bare, "workro/base-allow", base_sha, ok_tip, ["src/app.py"])

        # Adding .leakscan-allow on tip cannot bypass built-in diff fallback.
        wt2, bare2, base_sha2 = self._init_repo_without_scanner()
        bypass_tip = self._commit_and_push(
            wt2,
            bare2,
            "workro/tip-allow",
            {
                ".leakscan-allow": f"src/app.py:{allow_secret}\n",
                "src/app.py": f"val = {allow_secret!r}\n",
            },
        )
        with self.assertRaises(accept.ReviewRejected) as ctx:
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha2,
                tip_sha=bypass_tip,
                allowed_files=[".leakscan-allow", "src/app.py"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=False,
                writer_worktree=str(wt2),
            )
        self.assertIn("leak_detected", str(ctx.exception))

        # UTF-16 binary blob leak without scripts/leak_scan.py is still caught.
        sk_token = "sk" + "-" + "c3d4" * 8
        utf16_tip = self._commit_and_push(
            wt2,
            bare2,
            "workro/utf16-leak",
            {"note.txt": f"secret = {sk_token}\n".encode("utf-16")},
        )
        with self.assertRaises(accept.ReviewRejected) as ctx2:
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha2,
                tip_sha=utf16_tip,
                allowed_files=["note.txt"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=False,
                writer_worktree=str(wt2),
            )
        self.assertIn("leak_detected", str(ctx2.exception))

        # Added content starting with '++ ' cannot spoof '+++ /dev/null' to bypass diff scanning.
        spoof_tip = self._commit_and_push(
            wt2,
            bare2,
            "workro/diff-spoof",
            {"note.txt": f"++ /dev/null\n++ {allow_secret}\n"},
        )
        with self.assertRaises(accept.ReviewRejected) as ctx3:
            preflight_gate.check_writer_revision(
                "run1-impl",
                repo=REPO_KEY,
                base_sha=base_sha2,
                tip_sha=spoof_tip,
                allowed_files=["note.txt"],
                risk="small",
                accept_policy=self._policy(),
                remote_writer=False,
                writer_worktree=str(wt2),
            )
        self.assertIn("leak_detected", str(ctx3.exception))


class TestVerifyBeforeReviewUnitContracts(unittest.TestCase):
    def test_compat_noops_and_local_real_worktree_verify_before_review(self) -> None:
        from contextlib import nullcontext

        with tempfile.TemporaryDirectory(prefix="workro-w2-4-unit-") as tmp:
            root = Path(os.path.realpath(tmp))
            home = root / "home"
            home.mkdir(mode=0o700)
            env = git_identity_env(home, isolate_config=True)
            sd = root / "state"
            sd.mkdir(mode=0o700)
            cfg = root / "cfg"
            cfg.mkdir(mode=0o700)
            wt = root / "wt"
            wt.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(wt)], env=env, check=True)
            (wt / "note.txt").write_text("base\n", encoding="utf-8")
            _run_git(wt, env, "add", ".")
            _run_git(wt, env, "commit", "-q", "-m", "base")
            base_sha = _run_git(wt, env, "rev-parse", "HEAD")
            (wt / "note.txt").write_text("red\n", encoding="utf-8")
            _run_git(wt, env, "add", "note.txt")
            _run_git(wt, env, "commit", "-q", "-m", "red change")
            tip_sha = _run_git(wt, env, "rev-parse", "HEAD")

            history = ledger.Ledger(str(sd))
            submit = {
                "type": "submit",
                "node": "u-impl",
                "attempt": 1,
                "fence": 1,
                "sample_ref": "ctx_u_1",
                "status": "submitted",
                "placement": "local",
                "family": "openai",
                "sha": base_sha,
                "branch": "workro/u-impl",
                "repo": REPO_KEY,
            }
            history.append_many([
                {"type": "claim", "node": "u-impl", "attempt": 1, "fence": 1, "sample_ref": "ctx_u_1", "status": "claimed"},
                submit,
                {
                    "type": "receipt",
                    "node": "u-impl",
                    "attempt": 1,
                    "fence": 1,
                    "sample_ref": "ctx_u_1",
                    "status": "completed",
                    "exit_code": 0,
                    "commit": tip_sha,
                    "family": "openai",
                },
            ])
            early = early_ci.EarlyPullRequest(
                {}, None, repo=REPO_KEY, base_branch="main", title="t",
                allowed_files=["note.txt"], state_dir=str(sd), writer="u-impl", data_level="local_only",
            )
            run_dir = sd / "runs" / "u"
            run_dir.mkdir(parents=True)
            state_path = run_dir / "review-state.json"
            guard_path = run_dir / "u-impl-accept-guard.json"
            # 1. Already-approved tip is a no-op (resume compatibility).
            self.assertIsNone(
                early.verify_before_review(
                    history, submit, tip_sha, "workro/u-impl", guard_path, False,
                    remote=False, state={"approved_tip": tip_sha}, state_path=state_path,
                    verify_commands=["python3 -c 'raise SystemExit(1)'"], repo_key=REPO_KEY,
                    expected_base=base_sha, allowed_files=["note.txt"], timeout_s=30.0,
                    scoped_config=lambda: self.fail("must not open scoped_config on approved tip"),
                    load_commands=lambda _s: [], check_pin=lambda: None, writer_worktree=str(wt),
                )
            )
            # 2. Empty verify commands is a no-op.
            self.assertIsNone(
                early.verify_before_review(
                    history, submit, tip_sha, "workro/u-impl", guard_path, False,
                    remote=False, state={}, state_path=state_path,
                    verify_commands=[], repo_key=REPO_KEY,
                    expected_base=base_sha, allowed_files=["note.txt"], timeout_s=30.0,
                    scoped_config=lambda: nullcontext(str(cfg)),
                    load_commands=lambda _s: [], check_pin=lambda: None, writer_worktree=str(wt),
                )
            )
            # 3. Non-git stub local worktree is a no-op.
            stub_wt = root / "stub-wt"
            stub_wt.mkdir()
            self.assertIsNone(
                early.verify_before_review(
                    history, submit, tip_sha, "workro/u-impl", guard_path, False,
                    remote=False, state={}, state_path=state_path,
                    verify_commands=["python3 -c 'raise SystemExit(1)'"], repo_key=REPO_KEY,
                    expected_base=base_sha, allowed_files=["note.txt"], timeout_s=30.0,
                    scoped_config=lambda: nullcontext(str(cfg)),
                    load_commands=lambda _s: ["python3 -c 'raise SystemExit(1)'"],
                    check_pin=lambda: None, writer_worktree=str(stub_wt),
                )
            )
            # 4. Real local git worktree failing verify returns rework feedback immediately.
            fail_cmd = ["python3", "-I", "-B", "-c", "print('FAIL: test_local_pre'); raise SystemExit(1)"]
            (cfg / "accept-policy.json").write_text(
                json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_groups": [[fail_cmd]]}}}),
                encoding="utf-8",
            )
            state: dict = {}
            rework = early.verify_before_review(
                history, submit, tip_sha, "workro/u-impl", guard_path, False,
                remote=False, state=state, state_path=state_path,
                verify_commands=[fail_cmd], repo_key=REPO_KEY,
                expected_base=base_sha, allowed_files=["note.txt"], timeout_s=30.0,
                scoped_config=lambda: nullcontext(str(cfg)),
                load_commands=lambda _s: [fail_cmd],
                load_groups=lambda _s: [[fail_cmd]],
                check_pin=lambda: None, writer_worktree=str(wt),
            )
            self.assertIsNotNone(rework)
            red_tip, feedback = rework
            self.assertEqual(red_tip, tip_sha)
            self.assertIn("test_local_pre", feedback)
            self.assertEqual(state.get("escalation"), "same_writer")


class TestVerifyBeforeReviewsEndToEnd(_WorkroRunRealEndToEndBase, unittest.TestCase):
    _borrowed = red.RedVerifyReworkEndToEndTests
    _push_note_commit = _borrowed._push_note_commit
    _write_dispatch_wrapper = _borrowed._write_dispatch_wrapper
    _setup_attempts = _borrowed._setup_attempts
    _run_with_verify = _borrowed._run_with_verify
    _writer_dispatches = _borrowed._writer_dispatches
    del _borrowed

    def setUp(self) -> None:
        super().setUp()
        env = git_identity_env(self.home_dir)
        (self.repo_dir / "check_note.py").write_text(red.CHECK_NOTE_SCRIPT, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "check_note.py"], env=env, check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-q", "-m", "add check_note"], env=env, check=True)
        self.base_sha = subprocess.check_output(
            ["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], env=env, text=True
        ).strip()

    def test_high_risk_verify_failure_skips_all_three_reviews_and_reworks_immediately(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve"] * 3, run_id="hrv", high_risk=True)
        verify_cmd = red._verify_note_cmd("green-2", "test_high_risk_verify_first", extra_tail="hr_tail_marker")
        proc = self._run_with_verify("hrv", tips[1], verify_cmd, extra_args=("--risk", "high"))
        self.assertEqual(proc.returncode, 0, proc.stderr)

        events = ledger.Ledger(str(self.state_dir)).read_events()
        rev_submits = [ev["node"] for ev in events if ev.get("type") == "submit" and ev.get("node_type") == "review"]
        # Attempt 1 failed pinned verify: ZERO attempt-1 reviews may be submitted!
        self.assertFalse(any(n.startswith("hrv-rev-") and "attempt-2" not in n for n in rev_submits), rev_submits)
        self.assertEqual(
            sorted(rev_submits),
            ["hrv-rev-attempt-2-blind_primary", "hrv-rev-attempt-2-blind_secondary", "hrv-rev-attempt-2-security"],
        )
        accepted = next(ev for ev in events if ev.get("reason") == "remote_accept_ok")
        self.assertEqual(accepted["sha"], tips[2])

        # Rework prompt for attempt 2 carries the verify failure feedback.
        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 2)
        rework_prompt = Path(calls[1][calls[1].index("--prompt-file") + 1]).read_text(encoding="utf-8")
        self.assertIn("test_high_risk_verify_first", rework_prompt)
        self.assertIn("hr_tail_marker", rework_prompt)

    def test_no_rework_with_red_verify_stops_immediately_with_zero_reviews(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve"] * 3, run_id="nr", high_risk=True)
        verify_cmd = red._verify_note_cmd("green-2", "test_no_rework_stop")
        proc = self._run_with_verify("nr", tips[1], verify_cmd, extra_args=("--risk", "high", "--no-rework"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("remote accept guard refused nr-impl: verify_failed", proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        rev_submits = [ev["node"] for ev in events if ev.get("type") == "submit" and ev.get("node_type") == "review"]
        self.assertEqual(rev_submits, [])
        self.assertEqual(len(self._writer_dispatches()), 1)

    def test_three_red_verifies_exhaust_budget_with_zero_reviews_burned(self) -> None:
        tips = self._setup_attempts(["red-1\n", "red-2\n", "red-3\n"], ["approve"] * 9, run_id="b3", high_risk=True)
        verify_cmd = red._verify_note_cmd("never-present", "test_budget_three")
        proc = self._run_with_verify("b3", tips[1], verify_cmd, extra_args=("--risk", "high"))
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human:", proc.stderr)
        self.assertIn("test_budget_three", proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        rev_submits = [ev["node"] for ev in events if ev.get("type") == "submit" and ev.get("node_type") == "review"]
        self.assertEqual(rev_submits, [])
        self.assertEqual(len(self._writer_dispatches()), 3)

    def test_policy_verify_groups_flow_through_without_cli_verify_and_isolate_homes(self) -> None:
        tips = self._setup_attempts(["red-1\n", "green-2\n"], ["approve"], run_id="vg")
        g1_cmd = [
            "python3",
            "-I",
            "-B",
            "-c",
            (
                "import os, pathlib, sys; "
                "pathlib.Path(os.environ['HOME'], 'g1.flag').write_text('1'); "
                "txt = pathlib.Path('note.txt').read_text(); "
                "sys.exit(0 if 'green-2' in txt else 1)"
            ),
        ]
        g2_cmd = [
            "python3",
            "-I",
            "-B",
            "-c",
            (
                "import os, pathlib, sys; "
                "assert not pathlib.Path(os.environ['HOME'], 'g1.flag').exists(), 'HOME leaked across groups'; "
                "print('g2-isolated-ok')"
            ),
        ]
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps(
                {
                    "verify_groups": [[["python3", "-I", "-B", "-c", "raise SystemExit(9)"]]],
                    "repos": {
                        REPO_KEY: {
                            "repo": REPO_KEY,
                            "verify_groups": [[g1_cmd], [g2_cmd]],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        # Run driver WITHOUT --verify so repo-scoped verify_groups from accept-policy.json take effect.
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--data-level", "normal",
            "--title", "feat: verify groups isolation vg",
            "--state-dir", str(self.state_dir),
            "--run-id", "vg",
            "--poll-interval", "0.01",
            "--timeout", "60",
        ]
        proc = subprocess.run(
            cmd,
            env=self._e2e_env({"FAKE_WAIT_COMMIT": tips[1], "FAKE_BRANCH": "workro/vg-impl"}),
            text=True,
            capture_output=True,
            check=False,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        rev_submits = [ev["node"] for ev in events if ev.get("type") == "submit" and ev.get("node_type") == "review"]
        # Attempt 1 failed group 1 before any review; only attempt 2 was reviewed.
        self.assertEqual(rev_submits, ["vg-rev-attempt-2"])
        self.assertEqual(len(self._writer_dispatches()), 2)
        pinned = json.loads((self.state_dir / "runs" / "vg" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
        self.assertEqual(pinned["repos"][REPO_KEY]["verify_groups"], [[g1_cmd], [g2_cmd]])


if __name__ == "__main__":
    unittest.main()
