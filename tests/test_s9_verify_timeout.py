"""Acceptance tests T1-T5 for Issue 341: policy verify_timeout_s and timeout receipts."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from unittest import mock

from workro import accept, exec_local, plan_check
from workro.accept import (
    CommandResult,
    DEFAULT_VERIFY_TIMEOUT_S,
    accept_worker_result,
    capture_review_audit,
    compute_diff_sha256,
    default_runner,
    run_verify_commands,
)
from workro.ledger import Ledger, LedgerError, validate_event
from tests._helpers_accept_exec import (
    REPO_NAME,
    FakeRunner,
    _make_audit_record,
    _make_verdict,
)
from tests.test_accept_remote_guard import _remote_repo
from tests.test_review_cloud_branch import _CloudReviewHarness


SLOW_CMD = "python3 -c \"__import__('time').sleep(3)\""
FAST_CMD = "python3 -c 'print(1)'"
WRITER_ACTUAL = {"family": "anthropic", "served_model": "claude-opus-5-5"}


def _write_pinned_policy(run_dir: Path, doc: Mapping[str, Any]) -> Tuple[Path, str, Dict[str, Any]]:
    """Write a read-only pinned accept-policy.json + sha256 exactly as bin/workro-run does."""
    accept_dir = run_dir / "accept"
    accept_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    policy_path = accept_dir / "accept-policy.json"
    digest_path = accept_dir / "sha256"
    payload = (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    policy_path.write_bytes(payload)
    policy_path.chmod(0o400)
    digest_path.write_text(digest + "\n", encoding="ascii")
    digest_path.chmod(0o400)
    pinned = plan_check.check_policy_pin(policy_path, digest)
    return policy_path, digest, pinned


class VerifyTimeoutAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-s9-vto-")))
        self.addCleanup(self._cleanup_tmp)

    def _cleanup_tmp(self) -> None:
        for root, _dirs, files in os.walk(self.tmp):
            for name in files:
                p = os.path.join(root, name)
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "user.name=workro-test",
                "-c",
                "user.email=workro-test.invalid",
                "-C",
                str(repo),
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout.decode("utf-8", "replace").strip()

    def _make_local_accept_fixture(self, tag: str) -> Tuple[Ledger, Path, Path, str, str, Path]:
        base_dir = self.tmp / tag
        base_dir.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(str(base_dir / "state"))

        main_repo = base_dir / "main_repo"
        main_repo.mkdir()
        self._git(main_repo, "init")
        (main_repo / "src").mkdir()
        (main_repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self._git(main_repo, "add", "src/app.py")
        self._git(main_repo, "commit", "-m", "init")
        base_sha = self._git(main_repo, "rev-parse", "HEAD")

        writer = base_dir / "writer"
        subprocess.run(
            ["git", "clone", "--no-hardlinks", str(main_repo), str(writer)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        (writer / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git(writer, "add", "src/app.py")
        self._git(writer, "commit", "-m", "update value")
        tip_sha = self._git(writer, "rev-parse", "HEAD")

        diff_sha, _diff_text, err = compute_diff_sha256(writer, base_sha, tip_sha, runner=default_runner)
        self.assertIsNone(err)
        assert diff_sha is not None

        audit_doc = _make_audit_record(
            session=f"sess-{tag}",
            node="n-rev-1",
            repo=REPO_NAME,
            base=base_sha,
            tip=tip_sha,
            diff_sha256=diff_sha,
            commands=[{"command": f"git show {tip_sha}", "exit_code": 0, "stdout": "+VALUE = 42\n"}],
        )
        cap = capture_review_audit(
            ledger=ledger,
            node="n-rev-1",
            session=f"sess-{tag}",
            repo=REPO_NAME,
            base_sha=base_sha,
            tip_sha=tip_sha,
            diff_sha256=diff_sha,
            audit_argv=["workro-local-audit", "--session", f"sess-{tag}"],
            runner=FakeRunner(audit_stdout=json.dumps(audit_doc)),
        )
        self.assertTrue(cap.ok, cap.detail)

        rev_wt = base_dir / "rev_wt"
        subprocess.run(
            ["git", "clone", "--no-hardlinks", str(writer), str(rev_wt)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        verdict = _make_verdict(base=base_sha, tip=tip_sha, diff_sha256=diff_sha)
        (rev_wt / "verdict.json").write_text(json.dumps(verdict), encoding="utf-8")
        rev_acc = accept_worker_result(
            ledger=ledger,
            worker_path=rev_wt,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            expected_tip=tip_sha,
            owned_files=[],
            node="n-rev-1",
            readonly=True,
            verdict_file="verdict.json",
            runner=default_runner,
            now=900.0,
        )
        self.assertTrue(rev_acc.ok, rev_acc.detail)

        run_dir = base_dir / "state" / "runs" / f"run-{tag}"
        return ledger, main_repo, writer, base_sha, tip_sha, run_dir

    def _make_remote_guard_fixture(
        self, tag: str, *, policy_doc: Optional[Mapping[str, Any]] = None
    ) -> Tuple[Path, Dict[str, Any], _CloudReviewHarness, Ledger]:
        root = self.tmp / tag
        root.mkdir(parents=True, exist_ok=True)
        info = _remote_repo(root)
        harness = _CloudReviewHarness(root / "env", push_url=info["bare_url"], reg_repo=info["reg_repo"])
        if policy_doc is not None:
            policy_path = harness.env.config_dir / "accept-policy.json"
            policy_path.write_text(json.dumps(policy_doc, sort_keys=True) + "\n", encoding="utf-8")
        ledger = Ledger(str(harness.env.state_dir))
        ledger.append(
            {
                "type": "submit",
                "node": "run-impl",
                "node_type": "implement",
                "attempt": 1,
                "fence": 1,
                "status": "submitted",
                "state": "submitted",
                "sha": info["base"],
                "branch": info["branch"],
                "repo": "owner/demo-repo",
                "placement": "agy_cloud",
                "timestamp": 1.0,
            }
        )
        return root, info, harness, ledger

    def test_t1_local_accept_verify_timeout_receipt(self) -> None:
        """T1 (red on base): slow verify command outliving pinned verify_timeout_s records infra_red + timeout fields."""
        ledger, main_repo, writer, base_sha, _tip_sha, run_dir = self._make_local_accept_fixture("t1")
        _pol_path, _digest, pinned = _write_pinned_policy(
            run_dir,
            {
                "repos": {
                    REPO_NAME: {
                        "repo": REPO_NAME,
                        "verify_commands": [SLOW_CMD],
                        "verify_timeout_s": 2,
                    }
                }
            },
        )

        res = accept_worker_result(
            ledger=ledger,
            worker_path=writer,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            owned_files=["src/app.py"],
            node="n-impl-t1",
            graph="g-t1",
            feature="feat-timeout",
            repo_policy=pinned,
            review_nodes=["n-rev-1"],
            writer_actual=WRITER_ACTUAL,
            attempt=1,
            fence=1,
            runner=default_runner,
            now=1000.0,
        )

        self.assertFalse(res.ok, "slow verify command exceeding verify_timeout_s=2 must fail")
        self.assertEqual(res.reason, "infra_red")
        self.assertIsNotNone(res.verify)
        assert res.verify is not None
        self.assertEqual(res.verify.red_class, "infra_red")
        self.assertEqual(res.verify.reason, "infra_red")
        self.assertEqual(res.verify.exit_code, -1)
        self.assertIs(res.verify.timed_out, True)
        self.assertEqual(res.verify.failed_command, SLOW_CMD)
        self.assertEqual(res.verify.timeout_s, 2.0)
        self.assertIsInstance(res.verify.elapsed_s, float)
        assert res.verify.elapsed_s is not None
        self.assertGreaterEqual(res.verify.elapsed_s, 1.5)

        rejects = [ev for ev in ledger.read_events() if ev["type"] == "reject"]
        self.assertEqual(len(rejects), 1)
        ev = rejects[0]
        validate_event(ev)
        self.assertEqual(ev["reason"], "infra_red")
        self.assertEqual(ev["status"], "infra_retry")
        self.assertEqual(ev["exit_code"], -1)
        self.assertIs(ev["timed_out"], True)
        self.assertEqual(ev["command"], SLOW_CMD)
        self.assertEqual(ev["timeout_s"], 2.0)
        self.assertIsInstance(ev["elapsed_s"], (int, float))
        self.assertGreaterEqual(ev["elapsed_s"], 1.5)

    def test_t2_local_accept_passes_when_verify_timeout_above_runtime(self) -> None:
        """T2: the same slow command passes when pinned policy sets verify_timeout_s above its run time."""
        ledger, main_repo, writer, base_sha, _tip_sha, run_dir = self._make_local_accept_fixture("t2")
        _pol_path, _digest, pinned = _write_pinned_policy(
            run_dir,
            {
                "repos": {
                    REPO_NAME: {
                        "repo": REPO_NAME,
                        "verify_commands": [SLOW_CMD],
                        "verify_timeout_s": 10,
                    }
                }
            },
        )

        res = accept_worker_result(
            ledger=ledger,
            worker_path=writer,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            owned_files=["src/app.py"],
            node="n-impl-t2",
            graph="g-t2",
            feature="feat-timeout",
            repo_policy=pinned,
            review_nodes=["n-rev-1"],
            writer_actual=WRITER_ACTUAL,
            attempt=1,
            fence=1,
            runner=default_runner,
            now=1001.0,
        )

        self.assertTrue(res.ok, res.detail)
        self.assertEqual(res.event_type, "accept")
        self.assertIsNotNone(res.verify)
        assert res.verify is not None
        self.assertTrue(res.verify.ok)
        self.assertIs(res.verify.timed_out, False)
        self.assertIsNone(res.verify.timeout_s)
        self.assertIsNone(res.verify.elapsed_s)
        rejects = [ev for ev in ledger.read_events() if ev["type"] == "reject"]
        self.assertEqual(rejects, [])

    def test_t3_invalid_verify_timeout_refused_never_clamped(self) -> None:
        """T3: values above ceiling, zero, negative, string, bool are refused; ceiling+1 refused, ceiling accepted."""
        ceiling = accept.MAX_VERIFY_TIMEOUT_S
        self.assertIsInstance(ceiling, (int, float))
        self.assertGreater(ceiling, DEFAULT_VERIFY_TIMEOUT_S)

        # Ceiling itself is accepted (not rejected).
        ok_policy = {
            "repos": {
                REPO_NAME: {
                    "repo": REPO_NAME,
                    "verify_commands": [FAST_CMD],
                    "verify_timeout_s": ceiling,
                }
            }
        }
        parsed, err, _detail = accept._extract_trusted_verify_commands(ok_policy, expected_repo=REPO_NAME)
        self.assertIsNone(err)
        self.assertIsNotNone(parsed)
        extracted, to_err, _to_detail = accept._extract_verify_timeout_s(ok_policy, expected_repo=REPO_NAME)
        self.assertIsNone(to_err)
        self.assertEqual(extracted, float(ceiling))

        ledger, main_repo, writer, base_sha, tip_sha, _run_dir = self._make_local_accept_fixture("t3")
        bad_values: Sequence[Tuple[str, Any]] = (
            ("ceiling_plus_one", ceiling + 1),
            ("zero", 0),
            ("negative", -5),
            ("string", "30"),
            ("bool_true", True),
            ("bool_false", False),
            ("none", None),
        )
        for label, bad in bad_values:
            with self.subTest(case=label, value=bad):
                bad_policy = {
                    "repos": {
                        REPO_NAME: {
                            "repo": REPO_NAME,
                            "verify_commands": [FAST_CMD],
                            "verify_timeout_s": bad,
                        }
                    }
                }
                # 1. Policy pin / read check (used by bin/workro-run and delivery.py).
                cmds, pol_err, pol_detail = accept._extract_trusted_verify_commands(
                    bad_policy, expected_repo=REPO_NAME
                )
                self.assertIsNone(cmds)
                self.assertEqual(pol_err, "invalid_verify_timeout")
                self.assertTrue(pol_detail)

                # 2. run_verify_commands refuses without clamping.
                vres = run_verify_commands(
                    writer, tip_sha, bad_policy, expected_repo=REPO_NAME, runner=default_runner
                )
                self.assertFalse(vres.ok)
                self.assertEqual(vres.reason, "invalid_verify_timeout")

                # 3. accept_worker_result refuses without clamping.
                ares = accept_worker_result(
                    ledger=ledger,
                    worker_path=writer,
                    main_repo_path=main_repo,
                    repo=REPO_NAME,
                    base_sha=base_sha,
                    owned_files=["src/app.py"],
                    node=f"n-impl-t3-{label}",
                    repo_policy=bad_policy,
                    review_nodes=["n-rev-1"],
                    writer_actual=WRITER_ACTUAL,
                    attempt=1,
                    fence=1,
                    runner=default_runner,
                    now=1002.0,
                )
                self.assertFalse(ares.ok)
                self.assertEqual(ares.reason, "invalid_verify_timeout")

                # 4. Remote guard path refuses invalid verify_timeout_s in pinned policy.
                rroot, rinfo, rharness, rledger = self._make_remote_guard_fixture(
                    f"t3-remote-{label}",
                    policy_doc={
                        "repos": {
                            "owner/demo-repo": {
                                "repo": "owner/demo-repo",
                                "verify_commands": [FAST_CMD],
                                "verify_timeout_s": bad,
                            }
                        }
                    },
                )
                rres = exec_local.accept_remote_writer(
                    state_dir=str(rharness.env.state_dir),
                    config_dir=str(rharness.env.config_dir),
                    repo_key="owner/demo-repo",
                    branch=rinfo["branch"],
                    expected_base=rinfo["base"],
                    tip_sha=rinfo["tip"],
                    allowed_files=["app.txt"],
                    verify_commands=[FAST_CMD],
                    timeout_s=30.0,
                    ledger=rledger,
                    node="run-impl",
                    decision_path=rroot / "decision.json",
                )
                self.assertFalse(rres.accepted)
                self.assertEqual(rres.reason, "invalid_timeout")

        for label, bad in (("nan", float("nan")), ("pos_inf", float("inf")), ("neg_inf", float("-inf")), ("ceiling_plus_one", ceiling + 1), ("bool_true", True)):
            with self.subTest(direct_guard=label):
                _, err, _ = accept._extract_trusted_verify_commands(
                    {"repo": REPO_NAME, "verify_commands": [FAST_CMD], "verify_timeout_s": bad},
                    expected_repo=REPO_NAME,
                )
                self.assertEqual(err, "invalid_verify_timeout")
                gres = accept.guard_remote_snapshot(
                    str(writer),
                    base_sha=base_sha,
                    tip_sha=tip_sha,
                    allowed_files=["src/app.py"],
                    verify_commands=[FAST_CMD],
                    env={"PATH": os.environ.get("PATH", "")},
                    timeout_s=30.0,
                    verify_timeout_s=bad,  # type: ignore[arg-type]
                )
                self.assertFalse(gres.accepted)
                self.assertEqual(gres.reason, "invalid_timeout")

    def test_t4_remote_guard_verify_timeout_and_pin(self) -> None:
        """T4: remote guard reports verify_timeout with command, timeout_s, elapsed_s and honours pin."""
        # 4a: Pinned verify_timeout_s=2 around a 3s sleep repeats once for 1s; the refusal is that one-second run.
        root, info, harness, ledger = self._make_remote_guard_fixture(
            "t4-timeout",
            policy_doc={
                "repos": {
                    "owner/demo-repo": {
                        "repo": "owner/demo-repo",
                        "verify_commands": [SLOW_CMD],
                        "verify_timeout_s": 2,
                    }
                }
            },
        )
        decision_path = root / "decision.json"
        res = exec_local.accept_remote_writer(
            state_dir=str(harness.env.state_dir),
            config_dir=str(harness.env.config_dir),
            repo_key="owner/demo-repo",
            branch=info["branch"],
            expected_base=info["base"],
            tip_sha=info["tip"],
            allowed_files=["app.txt"],
            verify_commands=[SLOW_CMD],
            timeout_s=30.0,
            ledger=ledger,
            node="run-impl",
            decision_path=decision_path,
        )
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, "verify_timeout")
        self.assertEqual(res.decision["reason"], "verify_timeout")
        self.assertEqual(res.decision["command"], SLOW_CMD)
        self.assertEqual(res.decision["timeout_s"], 1.0)
        self.assertIsInstance(res.decision["elapsed_s"], (int, float))
        self.assertGreaterEqual(res.decision["elapsed_s"], 0.75)
        self.assertLess(res.decision["elapsed_s"], 1.75)
        self.assertIn(b"command was repeated", res.verify_output)
        self.assertEqual(set(res.decision), set(accept.REMOTE_ACCEPT_DECISION_KEYS) | {"command", "timeout_s", "elapsed_s"})
        written = json.loads(decision_path.read_text(encoding="utf-8"))
        self.assertEqual(written, res.decision)

        rejects = [ev for ev in ledger.read_events() if ev["type"] == "reject"]
        self.assertEqual(len(rejects), 1)
        validate_event(rejects[0])
        self.assertEqual(rejects[0]["reason"], "remote_accept_verify_timeout")
        self.assertIs(rejects[0]["timed_out"], True)
        self.assertEqual(rejects[0]["command"], SLOW_CMD)
        self.assertEqual(rejects[0]["timeout_s"], 1.0)
        self.assertGreaterEqual(rejects[0]["elapsed_s"], 0.75)
        self.assertLess(rejects[0]["elapsed_s"], 1.75)

        # 4b: Same command passes when pinned verify_timeout_s=10 is above its runtime.
        root_ok, info_ok, harness_ok, ledger_ok = self._make_remote_guard_fixture(
            "t4-pass",
            policy_doc={
                "repos": {
                    "owner/demo-repo": {
                        "repo": "owner/demo-repo",
                        "verify_commands": [SLOW_CMD],
                        "verify_timeout_s": 10,
                    }
                }
            },
        )
        res_ok = exec_local.accept_remote_writer(
            state_dir=str(harness_ok.env.state_dir),
            config_dir=str(harness_ok.env.config_dir),
            repo_key="owner/demo-repo",
            branch=info_ok["branch"],
            expected_base=info_ok["base"],
            tip_sha=info_ok["tip"],
            allowed_files=["app.txt"],
            verify_commands=[SLOW_CMD],
            timeout_s=30.0,
            ledger=ledger_ok,
            node="run-impl",
            decision_path=root_ok / "decision.json",
        )
        self.assertTrue(res_ok.accepted, res_ok.decision)
        self.assertEqual(res_ok.reason, "ok")
        self.assertEqual(set(res_ok.decision), set(accept.REMOTE_ACCEPT_DECISION_KEYS))
        self.assertNotIn(b"command was repeated", res_ok.verify_output)

    def test_timeout_ledger_keeps_safe_command_display_with_absolute_argument(self) -> None:
        private_arg = "/var/demo-fixture/input"
        command = f"{SLOW_CMD} {private_arg}"
        safe_display = shlex.join(shlex.split(SLOW_CMD)) + " [REDACTED]"
        policy = {"repos": {REPO_NAME: {
            "repo": REPO_NAME, "verify_commands": [command], "verify_timeout_s": 2,
        }}}

        with self.subTest(lane="local"):
            ledger, main_repo, writer, base_sha, _tip_sha, run_dir = self._make_local_accept_fixture("t1-path")
            _, _, pinned = _write_pinned_policy(run_dir, policy)
            res = accept_worker_result(
                ledger=ledger,
                worker_path=writer,
                main_repo_path=main_repo,
                repo=REPO_NAME,
                base_sha=base_sha,
                owned_files=["src/app.py"],
                node="n-impl-t1-path",
                repo_policy=pinned,
                review_nodes=["n-rev-1"],
                writer_actual=WRITER_ACTUAL,
                attempt=1,
                fence=1,
                runner=default_runner,
                now=1000.0,
            )
            self.assertEqual(res.reason, "infra_red")
            self.assertIsNotNone(res.verify)
            self.assertEqual(res.verify.failed_command, command)
            self._assert_redacted_timeout_row(ledger, safe_display, "infra_red", "infra_retry")

        with self.subTest(lane="remote"):
            repo_key = "owner/demo-repo"
            remote_policy = {"repos": {repo_key: {
                "repo": repo_key, "verify_commands": [command], "verify_timeout_s": 2,
            }}}
            root, info, harness, ledger = self._make_remote_guard_fixture("t4-path", policy_doc=remote_policy)
            res = exec_local.accept_remote_writer(
                state_dir=str(harness.env.state_dir),
                config_dir=str(harness.env.config_dir),
                repo_key=repo_key,
                branch=info["branch"],
                expected_base=info["base"],
                tip_sha=info["tip"],
                allowed_files=["app.txt"],
                verify_commands=[command],
                timeout_s=30.0,
                ledger=ledger,
                node="run-impl",
                decision_path=root / "decision.json",
            )
            self.assertEqual(res.reason, "verify_timeout")
            self.assertEqual(res.decision["command"], command)
            self.assertEqual(res.decision["timeout_s"], 1.0)
            self.assertIn(b"command was repeated", res.verify_output)
            self._assert_redacted_timeout_row(
                ledger, safe_display, "remote_accept_verify_timeout", "rejected", timeout_s=1.0, min_elapsed=0.75, max_elapsed=1.75,
            )

    def _assert_redacted_timeout_row(
        self, ledger: Ledger, display: str, reason: str, status: str, *, timeout_s: float = 2.0, min_elapsed: float = 1.5,
        max_elapsed: Optional[float] = None,
    ) -> None:
        rejects = [ev for ev in ledger.read_events() if ev["type"] == "reject"]
        self.assertEqual(len(rejects), 1)
        event = rejects[0]
        validate_event(event)
        self.assertEqual(event["reason"], reason)
        self.assertEqual(event["status"], status)
        self.assertIs(event["timed_out"], True)
        self.assertEqual(event.get("command"), display)
        self.assertEqual(event["timeout_s"], timeout_s)
        self.assertGreaterEqual(event["elapsed_s"], min_elapsed)
        if max_elapsed is not None:
            self.assertLess(event["elapsed_s"], max_elapsed)

    def test_t5_default_verify_timeout_is_300_when_absent(self) -> None:
        """T5: without verify_timeout_s in the pinned policy, the limit is 300s on local and remote paths."""
        ledger, main_repo, writer, base_sha, _tip_sha, run_dir = self._make_local_accept_fixture("t5")
        _pol_path, _digest, pinned = _write_pinned_policy(
            run_dir,
            {
                "repos": {
                    REPO_NAME: {
                        "repo": REPO_NAME,
                        "verify_commands": [FAST_CMD],
                    }
                }
            },
        )

        seen_timeouts: List[Optional[float]] = []

        def spy_runner(argv, *, cwd=None, env=None, timeout=None):
            if argv and argv[0] == "python3":
                seen_timeouts.append(timeout)
            return default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        res = accept_worker_result(
            ledger=ledger,
            worker_path=writer,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            owned_files=["src/app.py"],
            node="n-impl-t5-ok",
            repo_policy=pinned,
            review_nodes=["n-rev-1"],
            writer_actual=WRITER_ACTUAL,
            attempt=1,
            fence=1,
            runner=spy_runner,
            now=1005.0,
        )
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(seen_timeouts, [300.0])

        # Default timeout receipt also carries 300.0 when a command times out with no verify_timeout_s in policy.
        def default_timeout_runner(argv, *, cwd=None, env=None, timeout=None):
            if argv and argv[0] == "python3":
                raise subprocess.TimeoutExpired(argv, timeout or 300.0)
            return default_runner(argv, cwd=cwd, env=env, timeout=timeout)

        res_to = accept_worker_result(
            ledger=ledger,
            worker_path=writer,
            main_repo_path=main_repo,
            repo=REPO_NAME,
            base_sha=base_sha,
            owned_files=["src/app.py"],
            node="n-impl-t5-to",
            repo_policy=pinned,
            review_nodes=["n-rev-1"],
            writer_actual=WRITER_ACTUAL,
            attempt=1,
            fence=1,
            runner=default_timeout_runner,
            now=1006.0,
        )
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.reason, "infra_red")
        assert res_to.verify is not None
        self.assertIs(res_to.verify.timed_out, True)
        self.assertEqual(res_to.verify.timeout_s, 300.0)
        self.assertEqual(res_to.verify.failed_command, FAST_CMD)
        self.assertIsNotNone(res_to.ledger_event)
        assert res_to.ledger_event is not None
        self.assertIs(res_to.ledger_event["timed_out"], True)
        self.assertEqual(res_to.ledger_event["command"], FAST_CMD)
        self.assertEqual(res_to.ledger_event["timeout_s"], 300.0)
        self.assertGreaterEqual(res_to.ledger_event["elapsed_s"], 0.0)

        # Remote guard without verify_timeout_s in pinned policy defaults per-command limit to 300.0s.
        root_r, info_r, harness_r, ledger_r = self._make_remote_guard_fixture(
            "t5-remote",
            policy_doc={
                "repos": {
                    "owner/demo-repo": {
                        "repo": "owner/demo-repo",
                        "verify_commands": [FAST_CMD],
                    }
                }
            },
        )
        remote_timeouts: List[float] = []
        real_run_iso = accept.run_isolated_capped

        def spy_isolated(argv, *, cwd, env, timeout_s, cap_bytes=accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES):
            remote_timeouts.append(timeout_s)
            return real_run_iso(argv, cwd=cwd, env=env, timeout_s=timeout_s, cap_bytes=cap_bytes)

        with mock.patch("workro.accept_remote.run_isolated_capped", side_effect=spy_isolated):
            res_r = exec_local.accept_remote_writer(
                state_dir=str(harness_r.env.state_dir),
                config_dir=str(harness_r.env.config_dir),
                repo_key="owner/demo-repo",
                branch=info_r["branch"],
                expected_base=info_r["base"],
                tip_sha=info_r["tip"],
                allowed_files=["app.txt"],
                verify_commands=[FAST_CMD],
                timeout_s=600.0,
                ledger=ledger_r,
                node="run-impl",
                decision_path=root_r / "decision.json",
            )
        self.assertTrue(res_r.accepted, res_r.decision)
        self.assertEqual(remote_timeouts, [300.0])

    def test_t3_huge_int_verify_timeout_refused_without_overflow(self) -> None:
        """Huge JSON integers (e.g. 10**400) are refused with invalid_verify_timeout, never OverflowError."""
        driver_path = Path(__file__).resolve().parents[1] / "bin" / "workro-run"
        driver_ns = runpy.run_path(str(driver_path))
        pin_run_policy = driver_ns["pin_run_policy"]

        for label, huge in (("huge_pos", 10**400), ("huge_neg", -(10**400))):
            with self.subTest(case=label):
                val, err = accept.validate_verify_timeout_s(huge)
                self.assertIsNone(val)
                self.assertIsNotNone(err)

                cfg_dir = self.tmp / f"pin-cfg-{label}"
                cfg_dir.mkdir(parents=True, exist_ok=True)
                (cfg_dir / "accept-policy.json").write_text(
                    json.dumps({"repos": {REPO_NAME: {"repo": REPO_NAME, "verify_timeout_s": huge}}}) + "\n",
                    encoding="utf-8",
                )
                history = Ledger(str(self.tmp / f"pin-state-{label}"))
                run_dir = self.tmp / f"pin-state-{label}" / "runs" / f"run-{label}"
                stderr_buf = io.StringIO()
                with contextlib.redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as caught:
                    pin_run_policy(history, run_dir, cfg_dir, REPO_NAME, ["true"])
                self.assertNotEqual(caught.exception.code, 0)
                self.assertIn("invalid_verify_timeout", stderr_buf.getvalue())

                for field in ("timeout_s", "elapsed_s"):
                    with self.assertRaises(LedgerError):
                        validate_event(
                            {
                                "type": "reject",
                                "timestamp": 1.0,
                                "reason": "infra_red",
                                field: huge,
                            }
                        )

    def test_t4_remote_guard_pre_verify_budget_expiry_has_no_named_timeout_receipt(self) -> None:
        """Budget expiry during checkout/prep before verification starts must not name a command or assert timed_out."""
        root, info, harness, ledger = self._make_remote_guard_fixture(
            "t4-prep-timeout",
            policy_doc={
                "repos": {
                    "owner/demo-repo": {
                        "repo": "owner/demo-repo",
                        "verify_commands": [FAST_CMD],
                        "verify_timeout_s": 10,
                    }
                }
            },
        )

        prep_budget_s = 3.0
        t_start = time.monotonic()

        def slow_checkout_runner(argv, *, cwd=None, env=None, timeout=None):
            res = exec_local.default_runner(argv, cwd=cwd, env=env, timeout=timeout)
            if "checkout" in argv and res.returncode == 0:
                delay = (t_start + prep_budget_s + 0.15) - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            return res

        decision_path = root / "decision.json"
        res = exec_local.accept_remote_writer(
            state_dir=str(harness.env.state_dir),
            config_dir=str(harness.env.config_dir),
            repo_key="owner/demo-repo",
            branch=info["branch"],
            expected_base=info["base"],
            tip_sha=info["tip"],
            allowed_files=["app.txt"],
            verify_commands=[FAST_CMD],
            timeout_s=prep_budget_s,
            ledger=ledger,
            node="run-impl",
            runner=slow_checkout_runner,
            decision_path=decision_path,
        )
        self.assertFalse(res.accepted)
        self.assertEqual(res.reason, "verify_timeout")
        self.assertEqual(res.decision["verify_commands_run"], 0)
        self.assertNotIn("command", res.decision)
        self.assertNotIn("timeout_s", res.decision)
        self.assertNotIn("elapsed_s", res.decision)
        self.assertEqual(set(res.decision), set(accept.REMOTE_ACCEPT_DECISION_KEYS))

        rejects = [ev for ev in ledger.read_events() if ev["type"] == "reject"]
        self.assertEqual(len(rejects), 1)
        ev = rejects[0]
        validate_event(ev)
        self.assertEqual(ev["reason"], "remote_accept_verify_timeout")
        self.assertNotIn("timed_out", ev)
        self.assertNotIn("command", ev)
        self.assertNotIn("timeout_s", ev)
        self.assertNotIn("elapsed_s", ev)

        # Also verify guard_remote_snapshot directly when overall budget expires before command 1 starts.
        seed = root / "seed"
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root / "git-home"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        guard_budget_s = 2.0
        t_guard = time.monotonic()

        def slow_diff_runner(argv, *, cwd=None, env=None, timeout=None):
            r = default_runner(argv, cwd=cwd, env=env, timeout=timeout)
            if "diff" in argv and f"{info['base']}..{info['tip']}" in argv:
                delay = (t_guard + guard_budget_s + 0.15) - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            return r

        gres = accept.guard_remote_snapshot(
            str(seed),
            base_sha=info["base"],
            tip_sha=info["tip"],
            allowed_files=["app.txt"],
            verify_commands=[FAST_CMD],
            env=git_env,
            timeout_s=guard_budget_s,
            verify_timeout_s=10.0,
            git_runner=slow_diff_runner,
        )
        self.assertFalse(gres.accepted)
        self.assertEqual(gres.reason, "verify_timeout")
        self.assertEqual(gres.decision["verify_commands_run"], 0)
        self.assertNotIn("command", gres.decision)
        self.assertNotIn("timeout_s", gres.decision)
        self.assertNotIn("elapsed_s", gres.decision)

        direct_ledger = Ledger(str(root / "direct-state"))
        rec = accept.record_remote_accept_decision(
            direct_ledger,
            node="run-impl",
            repo="owner/demo-repo",
            attempt=1,
            fence=1,
            result=gres,
            timestamp=2.0,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["reason"], "remote_accept_verify_timeout")
        self.assertNotIn("timed_out", rec)
        self.assertNotIn("command", rec)
        self.assertNotIn("timeout_s", rec)
        self.assertNotIn("elapsed_s", rec)

    def test_remote_per_command_timeout_retries_once_at_one_second(self) -> None:
        """One remote retry at 1s after a short per-command limit: exit 0 accepts, a second limit refuses that run."""
        root, info, _harness, _ledger = self._make_remote_guard_fixture("retry-once")
        seed = str(root / "seed")
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root / "git-home"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        short = 0.4
        note = b"command was repeated"
        closed = set(accept.REMOTE_ACCEPT_DECISION_KEYS)

        def run(scripted, *, verify_timeout_s=short, overall_s=30.0, git_runner=None):
            calls: List[float] = []

            def spy(argv, *, cwd, env, timeout_s, cap_bytes=accept.REMOTE_VERIFY_OUTPUT_CAP_BYTES):
                calls.append(timeout_s)
                return scripted[len(calls) - 1]

            with mock.patch("workro.accept_remote.run_isolated_capped", side_effect=spy):
                res = accept.guard_remote_snapshot(
                    seed, base_sha=info["base"], tip_sha=info["tip"], allowed_files=["app.txt"],
                    verify_commands=[FAST_CMD], env=git_env, timeout_s=overall_s, verify_timeout_s=verify_timeout_s,
                    git_runner=git_runner,
                )
            return res, calls

        with self.subTest(second="exit 0"):
            res, calls = run([(None, True, b"slow\n"), (0, False, b"ok\n")])
            self.assertTrue(res.accepted, res.decision)
            self.assertEqual(calls, [short, 1.0])
            self.assertEqual(res.decision["verify_commands_run"], 1)
            self.assertIn(note, res.verify_output)
            self.assertEqual(set(res.decision), closed)

        with self.subTest(second="timeout"):
            res, calls = run([(None, True, b"slow\n"), (None, True, b"still\n")])
            self.assertEqual(res.reason, "verify_timeout")
            self.assertEqual(calls, [short, 1.0])
            self.assertEqual(res.decision["verify_commands_run"], 1)
            self.assertEqual(res.decision["timeout_s"], 1.0)
            self.assertGreaterEqual(res.decision["elapsed_s"], 0.0)
            self.assertIn(note, res.verify_output)
            self.assertEqual(set(res.decision), closed | {"command", "timeout_s", "elapsed_s"})

        with self.subTest(cut="overall budget"):
            res, calls = run([(None, True, b"")], verify_timeout_s=accept.MAX_VERIFY_TIMEOUT_S, overall_s=30.0)
            self.assertEqual(res.reason, "verify_timeout")
            self.assertEqual(len(calls), 1)
            self.assertLess(calls[0], accept.MAX_VERIFY_TIMEOUT_S)
            self.assertNotIn(note, res.verify_output)

        with self.subTest(budget="under one second"):
            budget, eff, started = 3.0, 0.4, time.monotonic()

            def slow_diff(argv, *, cwd=None, env=None, timeout=None):
                held = default_runner(argv, cwd=cwd, env=env, timeout=timeout)
                if "diff" in argv and f"{info['base']}..{info['tip']}" in argv:
                    hold = (started + budget - 0.7) - time.monotonic()
                    if hold > 0:
                        time.sleep(hold)
                return held

            res, calls = run([(None, True, b"")], verify_timeout_s=eff, overall_s=budget, git_runner=slow_diff)
            self.assertEqual(calls, [eff])
            self.assertEqual(res.reason, "verify_timeout")
            self.assertEqual(res.decision["timeout_s"], eff)
            self.assertNotIn(note, res.verify_output)


if __name__ == "__main__":
    unittest.main()
