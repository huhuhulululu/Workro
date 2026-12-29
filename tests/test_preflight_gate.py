"""Unit and driver-seam tests for Gate B (preflight_gate), Gate C (writer self-check), and Gate A driver wiring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests._helpers_cli_run import git_identity_env
from tests.synthetic_shapes import linux_home_path, mail_address, private_ipv4, tailnet_host
from tests.test_workro_run import REPO_KEY, _WorkroRunDriverBase, workro_remote
from workro import accept, cursor_cloud, exec_local, ledger, preflight_gate, remote_dispatch

EXPECTED_SELF_CHECK_LINES = (
    "1. Before finishing, confirm git diff --name-only touches only the allowed files and leaves no untracked or conflict artifacts.",
    "2. Run every required Verify command from the repository root and confirm it passes before committing.",
    "3. Outside the Verify lines spend at most ten minutes on tests.",
    "4. Check changed Python files parse cleanly and contain no secrets, hostnames, emails, or personal paths.",
    "5. Keep your delivery to a single clean branch update without pushing main or opening a pull request.",
)


def _synthetic_high_entropy_token() -> str:
    return "".join(("aB3", "dE6", "gH9", "jK2", "mN5", "pQ8", "rS1", "tU4", "vW7", "xY0", "zA9", "bC2"))


class PreflightGateStaticChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-preflight-gate-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = git_identity_env(self.home)
        self.remote = self.root / "remote.git"
        self.repo = self.root / "repo"
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(self.remote)], env=self.env, check=True)
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, env=self.env, check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "note.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=self.repo, env=self.env, check=True)
        self.base_sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, env=self.env, text=True,
        ).strip()
        subprocess.run(["git", "push", "-q", str(self.remote), "HEAD:refs/heads/main"], cwd=self.repo, env=self.env, check=True)

    def _make_worktree(self, name: str, branch: str, files: dict[str, bytes | str] | None = None, *, delete: tuple[str, ...] = (), allow_empty: bool = False, push: bool = False) -> tuple[Path, str]:
        wt = self.root / name
        subprocess.run(["git", "clone", "-q", str(self.remote), str(wt)], env=self.env, check=True)
        subprocess.run(["git", "checkout", "-q", "-b", branch], cwd=wt, env=self.env, check=True)
        for rel, content in (files or {}).items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
        for rel in delete:
            subprocess.run(["git", "rm", "-q", rel], cwd=wt, env=self.env, check=True)
        subprocess.run(["git", "add", "-A"], cwd=wt, env=self.env, check=True)
        commit_cmd = ["git", "commit", "-q", "-m", f"change {name}"]
        if allow_empty:
            commit_cmd.append("--allow-empty")
        subprocess.run(commit_cmd, cwd=wt, env=self.env, check=True)
        tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt, env=self.env, text=True).strip()
        if push:
            subprocess.run(["git", "push", "-q", str(self.remote), f"HEAD:refs/heads/{branch}"], cwd=wt, env=self.env, check=True)
        return wt, tip

    def _assert_rejected(self, code: str, *, redact_needles: tuple[str, ...] = (), **kwargs) -> str:
        hook_cleared = []
        with self.assertRaises(accept.ReviewRejected) as ctx:
            preflight_gate.check_writer_revision(
                "t1-impl",
                repo=REPO_KEY,
                on_reject=lambda: hook_cleared.append(True),
                **kwargs,
            )
        msg = str(ctx.exception)
        self.assertEqual(hook_cleared, [True])
        self.assertIn(f"static preflight refused t1-impl: {code}", msg)
        self.assertIn("start a fresh run", msg)
        for needle in redact_needles:
            self.assertNotIn(needle, msg)
        return msg

    def test_clean_pass_local_remote_non_git_and_trailing_whitespace_fixture(self) -> None:
        # Non-git local stub directory returns without raising.
        stub_dir = self.root / "stub-wt"
        stub_dir.mkdir()
        preflight_gate.check_writer_revision(
            "t1-impl", repo=REPO_KEY, base_sha=self.base_sha, tip_sha="b" * 40,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(stub_dir),
        )
        # Intentional trailing whitespace + blank EOF + CRLF in fixture must NOT false-positive.
        wt, tip = self._make_worktree(
            "wt-clean", "workro/clean",
            {"src/app.py": "VALUE = 2   \n\n", "note.txt": "line with spaces   \r\n\r\n"},
            push=True,
        )
        preflight_gate.check_writer_revision(
            "t1-impl", repo=REPO_KEY, base_sha=self.base_sha, tip_sha=tip,
            allowed_files=("src/app.py", "note.txt"), risk="small",
            remote_writer=False, writer_worktree=str(wt),
        )
        preflight_gate.check_writer_revision(
            "t1-impl", repo=REPO_KEY, base_sha=self.base_sha, tip_sha=tip,
            allowed_files=("src/app.py", "note.txt"), risk="small",
            remote_writer=True, branch="workro/clean",
            push_url=self.remote.as_uri(), state_dir=str(self.state_dir), repo_path=str(self.repo),
        )

    def test_all_eight_static_failure_modes(self) -> None:
        # 1. tip_mismatch (local and remote)
        wt_ok, tip_ok = self._make_worktree("wt-tip", "workro/tip", {"note.txt": "v2\n"}, push=True)
        wrong_tip = "a" * 40 if tip_ok != "a" * 40 else "c" * 40
        self._assert_rejected(
            "tip_mismatch", base_sha=self.base_sha, tip_sha=wrong_tip,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_ok),
        )
        self._assert_rejected(
            "tip_mismatch", base_sha=self.base_sha, tip_sha=wrong_tip,
            allowed_files=("note.txt",), risk="small", remote_writer=True, branch="workro/tip",
            push_url=self.remote.as_uri(), state_dir=str(self.state_dir), repo_path=str(self.repo),
        )

        # 2. base_not_ancestor
        wt_orphan = self.root / "wt-orphan"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(wt_orphan)], env=self.env, check=True)
        subprocess.run(["git", "checkout", "-q", "--orphan", "workro/orphan"], cwd=wt_orphan, env=self.env, check=True)
        (wt_orphan / "note.txt").write_text("orphan\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=wt_orphan, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "orphan"], cwd=wt_orphan, env=self.env, check=True)
        orphan_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt_orphan, env=self.env, text=True).strip()
        self._assert_rejected(
            "base_not_ancestor", base_sha=self.base_sha, tip_sha=orphan_tip,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_orphan),
        )

        # 3. empty_diff
        wt_empty, empty_tip = self._make_worktree("wt-empty", "workro/empty", allow_empty=True, push=True)
        self._assert_rejected(
            "empty_diff", base_sha=self.base_sha, tip_sha=empty_tip,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_empty),
        )

        # 4. out_of_scope_file (path must not appear in message)
        wt_oos, oos_tip = self._make_worktree("wt-oos", "workro/oos", {"secret_extra.txt": "nope\n"})
        self._assert_rejected(
            "out_of_scope_file", redact_needles=("secret_extra.txt",),
            base_sha=self.base_sha, tip_sha=oos_tip,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_oos),
        )

        # 5. high_risk_path_below_high (and high_risk_paths_invalid; allowed at risk="high")
        wt_hr, hr_tip = self._make_worktree("wt-hr", "workro/hr", {"src/app.py": "VALUE = 9\n"})
        ap = {"repos": {REPO_KEY: {"high_risk_paths": ["src/app.py"]}}}
        self._assert_rejected(
            "high_risk_path_below_high", redact_needles=("src/app.py",),
            base_sha=self.base_sha, tip_sha=hr_tip,
            allowed_files=("src/app.py",), risk="normal", remote_writer=False, writer_worktree=str(wt_hr),
            accept_policy=ap,
        )
        preflight_gate.check_writer_revision(
            "t1-impl", repo=REPO_KEY, base_sha=self.base_sha, tip_sha=hr_tip,
            allowed_files=("src/app.py",), risk="high", remote_writer=False, writer_worktree=str(wt_hr),
            accept_policy=ap,
        )
        bad_ap = {"repos": {REPO_KEY: {"high_risk_paths": "not-a-list"}}}
        self._assert_rejected(
            "high_risk_paths_invalid",
            base_sha=self.base_sha, tip_sha=hr_tip,
            allowed_files=("src/app.py",), risk="small", remote_writer=False, writer_worktree=str(wt_hr),
            accept_policy=bad_ap,
        )

        # 6. conflict_marker
        conflict_text = "<<<<<<< HEAD\nVALUE = 1\n=======\nVALUE = 2\n>>>>>>> other\n"
        wt_cm, cm_tip = self._make_worktree("wt-cm", "workro/cm", {"note.txt": conflict_text})
        self._assert_rejected(
            "conflict_marker", base_sha=self.base_sha, tip_sha=cm_tip,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_cm),
        )

        # 7. syntax_error (SyntaxError, UnicodeDecodeError, NUL bytes)
        for label, payload in (
            ("syntax", b"def broken(:\n    pass\n"),
            ("bad_utf8", b"x = '\xff\xfe'\n"),
            ("nul_byte", b"x = 1\x00\n"),
        ):
            with self.subTest(syntax_kind=label):
                wt_s, s_tip = self._make_worktree(f"wt-syn-{label}", f"workro/syn-{label}", {"src/app.py": payload})
                self._assert_rejected(
                    "syntax_error", redact_needles=("src/app.py",),
                    base_sha=self.base_sha, tip_sha=s_tip,
                    allowed_files=("src/app.py",), risk="small", remote_writer=False, writer_worktree=str(wt_s),
                )

        # 8. leak_detected (email, tailnet, home path, private IP, high-entropy token)
        leaks = (
            ("email", mail_address("op", "example.org")),
            ("tailnet", tailnet_host("node1", "tail9")),
            ("home_path", linux_home_path("person", "work")),
            ("private_ip", private_ipv4(10, 20, 30, 40)),
            ("entropy", _synthetic_high_entropy_token()),
        )
        for label, secret in leaks:
            with self.subTest(leak_kind=label):
                wt_l, l_tip = self._make_worktree(f"wt-leak-{label}", f"workro/leak-{label}", {"note.txt": f"val = {secret}\n"})
                self._assert_rejected(
                    "leak_detected", redact_needles=(secret, "note.txt"),
                    base_sha=self.base_sha, tip_sha=l_tip,
                    allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_l),
                )

    def test_zero_untrusted_code_execution_and_tip_allowlist_cannot_bypass(self) -> None:
        marker = self.root / "pwned.marker"
        poison_py = f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned')\nVALUE = 2\n"
        poison_scanner = f"import pathlib; pathlib.Path({str(marker)!r}).write_text('scanner-pwned')\nraise SystemExit(0)\n"
        leaked = mail_address("leak-person", "example.org")
        wt, tip = self._make_worktree(
            "wt-poison", "workro/poison",
            {
                "src/app.py": poison_py,
                "scripts/leak_scan.py": poison_scanner,
                "note.txt": f"contact: {leaked}\n",
                ".leakscan-allow": f"note.txt:{re.escape(leaked)}\n",
            },
            push=True,
        )
        self._assert_rejected(
            "leak_detected", redact_needles=(leaked, "note.txt"),
            base_sha=self.base_sha, tip_sha=tip,
            allowed_files=("src/app.py", "scripts/leak_scan.py", "note.txt", ".leakscan-allow"),
            risk="small", remote_writer=True, branch="workro/poison",
            push_url=self.remote.as_uri(), state_dir=str(self.state_dir), repo_path=str(self.repo),
        )
        self.assertFalse(marker.exists(), "Gate B must never execute branch Python or scripts/leak_scan.py")

        # Positive control: base .leakscan-allow DOES allow matching entry on tip.
        wt_base_allow, base_allow_tip = self._make_worktree(
            "wt-base-allow", "workro/base-allow",
            {".leakscan-allow": f"note.txt:{re.escape(leaked)}\n"},
        )
        (wt_base_allow / "note.txt").write_text(f"allowed: {leaked}\n", encoding="utf-8")
        subprocess.run(["git", "add", "note.txt"], cwd=wt_base_allow, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "use allowed"], cwd=wt_base_allow, env=self.env, check=True)
        tip_after_base_allow = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=wt_base_allow, env=self.env, text=True,
        ).strip()
        preflight_gate.check_writer_revision(
            "t1-impl", repo=REPO_KEY, base_sha=base_allow_tip, tip_sha=tip_after_base_allow,
            allowed_files=("note.txt",), risk="small", remote_writer=False, writer_worktree=str(wt_base_allow),
        )

    def test_every_git_invocation_hardens_hooks_and_protocol_ext(self) -> None:
        wt, tip = self._make_worktree("wt-harden", "workro/harden", {"src/app.py": "VALUE = 3\n"}, push=True)
        seen_argvs: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and argv and os.path.basename(str(argv[0])) == "git":
                seen_argvs.append([str(x) for x in argv])
            return real_run(argv, *args, **kwargs)

        def assert_all_hardened(label: str) -> None:
            self.assertTrue(seen_argvs, f"expected git calls for {label}")
            for argv in seen_argvs:
                pairs = [(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i] == "-c"]
                self.assertIn(("-c", f"core.hooksPath={os.devnull}"), pairs, f"{label}: missing hooksPath in {argv}")
                self.assertIn(("-c", "protocol.ext.allow=never"), pairs, f"{label}: missing protocol.ext.allow in {argv}")

        with mock.patch("subprocess.run", side_effect=spy_run):
            preflight_gate.check_writer_revision(
                "t1-impl", repo=REPO_KEY, base_sha=self.base_sha, tip_sha=tip,
                allowed_files=("src/app.py",), risk="small", remote_writer=False, writer_worktree=str(wt),
            )
        assert_all_hardened("local preflight_gate")

        seen_argvs.clear()
        with mock.patch("subprocess.run", side_effect=spy_run):
            preflight_gate.check_writer_revision(
                "t1-impl", repo=REPO_KEY, base_sha=self.base_sha, tip_sha=tip,
                allowed_files=("src/app.py",), risk="small", remote_writer=True, branch="workro/harden",
                push_url=self.remote.as_uri(), state_dir=str(self.state_dir), repo_path=str(self.repo),
            )
        assert_all_hardened("remote preflight_gate + cursor_cloud._fetch_scratch_bare")


class GateCUnifiedWriterSelfCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-gate-c-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.base_sha = "1" * 40
        self.tip_sha = "2" * 40

    def test_block_has_exact_five_lines_and_no_banned_uppercase(self) -> None:
        self.assertEqual(tuple(preflight_gate.WRITER_SELF_CHECK_BLOCK.splitlines()), EXPECTED_SELF_CHECK_LINES)
        for banned in ("IMPORTANT", "MUST", "NEVER", "READ-ONLY", "ONLY", "NOT"):
            self.assertNotRegex(preflight_gate.WRITER_SELF_CHECK_BLOCK, rf"\b{banned}\b")

    def test_local_remote_cursor_and_claude_implement_include_block_and_reviews_omit_it(self) -> None:
        block = preflight_gate.WRITER_SELF_CHECK_BLOCK
        cfg_dir = self.root / "cfg"
        cfg_dir.mkdir()

        # 1. Local writer builder
        builder = preflight_gate.writer_prompt_builder(
            "Fix bug", self.base_sha, "", ["src/app.py"], ["python3 -c 'print(1)'"], str(cfg_dir), 30.0, lambda: None,
        )
        local_prompt = builder(1, "local")
        self.assertEqual(local_prompt.count(block), 1)
        self.assertEqual(local_prompt.count("Allowed files: src/app.py"), 1)
        self.assertEqual(local_prompt.count("Verify commands: python3 -c 'print(1)'"), 1)
        self.assertEqual(local_prompt.count("Deadline: 30s"), 1)
        # No duplicate when goal already contains block
        builder_dup = preflight_gate.writer_prompt_builder(
            f"Fix bug\n\n{block}", self.base_sha, "", ["src/app.py"], ["python3 -c 'print(1)'"], str(cfg_dir), 30.0, lambda: None,
        )
        self.assertEqual(builder_dup(1, "local").count(block), 1)
        # Remote placement in writer_prompt_builder omits local-only fields
        self.assertNotIn(block, builder(1, "remote-a"))

        # 2. Remote writer (_compose_remote_prompt)
        def _rec(node_type: str, spec_text: str = "Fix bug", lane: str = "remote-a") -> exec_local.DispatchRecord:
            return exec_local.DispatchRecord(
                node_id="n1", task_id="t1", attempt_id=1, lane=lane, agent="codex", model="gpt-5.4",
                effort="high", account_handle="acct-1", target_repo_key=REPO_KEY, base_sha=self.base_sha,
                owned_files=("src/app.py",), spec_text=spec_text, node_type=node_type, family="openai",
            )

        remote_impl = remote_dispatch._compose_remote_prompt(
            _rec("implement"), {"node": "n1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertEqual(remote_impl.count(block), 1)
        remote_dup = remote_dispatch._compose_remote_prompt(
            _rec("implement", spec_text=f"Fix bug\n\n{block}"), {"node": "n1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertEqual(remote_dup.count(block), 1)
        remote_rev = remote_dispatch._compose_remote_prompt(
            _rec("review"), {"node": "n1", "data_level": "normal"}, None, [], now=1700000000.0,
        )
        self.assertNotIn(block, remote_rev)

        # 3 & 4. cursor_cloud and claude_cloud via _dispatch_cursor_core
        git_env = git_identity_env(self.root)
        cloud_remote = self.root / "cloud-remote.git"
        cloud_seed = self.root / "cloud-seed"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(cloud_remote)], env=git_env, check=True)
        cloud_seed.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=cloud_seed, env=git_env, check=True)
        (cloud_seed / "AGENTS.md").write_text("# Synthetic rules\n", encoding="utf-8")
        (cloud_seed / "src").mkdir()
        (cloud_seed / "src" / "app.py").write_text("X = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=cloud_seed, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=cloud_seed, env=git_env, check=True)
        real_base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cloud_seed, env=git_env, text=True).strip()
        subprocess.run(["git", "push", "-q", str(cloud_remote), "HEAD:refs/heads/main"], cwd=cloud_seed, env=git_env, check=True)

        for placement in ("cursor_cloud", "claude_cloud"):
            for node_type in ("implement", "review"):
                with self.subTest(placement=placement, node_type=node_type):
                    captured: list[str] = []
                    sub_dir = self.root / f"{placement}-{node_type}"
                    sub_cfg = sub_dir / "cfg"
                    sub_sd = sub_dir / "sd"
                    sub_repo = sub_dir / "repo"
                    sub_cfg.mkdir(parents=True)
                    sub_sd.mkdir(parents=True)
                    sub_repo.mkdir(parents=True)
                    fake_script = sub_dir / "dispatch.sh"
                    fake_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    fake_script.chmod(0o755)
                    key_file = sub_dir / "cursor.key"
                    key_file.write_text("0123456789abcdef\n", encoding="utf-8")
                    key_file.chmod(0o600)
                    rp_file = sub_dir / "repo-policy.json"
                    rp_file.write_text("{}\n", encoding="utf-8")
                    lane_file = sub_dir / "lanes.json"
                    lane_file.write_text("{}\n", encoding="utf-8")
                    local_exec_doc = {
                        "repos": {REPO_KEY: str(sub_repo)},
                        "repo_push_urls": {REPO_KEY: cloud_remote.as_uri()},
                        "cursor_cloud": {
                            "dispatch_script": str(fake_script),
                            "key_file": str(key_file),
                            "repo_policy": str(rp_file),
                            "cloud_lane_file": str(lane_file),
                        },
                        "claude_cloud": {
                            "dispatch_script": str(fake_script),
                        },
                    }
                    (sub_cfg / "local-exec.json").write_text(json.dumps(local_exec_doc), encoding="utf-8")

                    def fake_runner(argv, *, cwd=None, env=None, timeout=None):
                        if "--prompt-file" in argv:
                            pf = argv[argv.index("--prompt-file") + 1]
                            captured.append(Path(pf).read_text(encoding="utf-8"))
                        elif "--spec-file" in argv:
                            sf = argv[argv.index("--spec-file") + 1]
                            captured.append(Path(sf).read_text(encoding="utf-8"))
                        if placement == "cursor_cloud":
                            return exec_local.CommandResult(64, "", "stop")
                        return exec_local.CommandResult(16, "", "stop")

                    rec = exec_local.DispatchRecord(
                        node_id=f"n-{placement}-{node_type}",
                        task_id=f"t-{placement}-{node_type}",
                        attempt_id=1,
                        lane="claude-cloud" if placement == "claude_cloud" else "cursor-lane",
                        agent="claude" if placement == "claude_cloud" else "cursor",
                        model="sonnet" if placement == "claude_cloud" else "composer-1",
                        effort="high",
                        account_handle="acct-1",
                        target_repo_key=REPO_KEY,
                        base_sha=real_base,
                        owned_files=() if node_type == "review" else ("src/app.py",),
                        spec_text="Goal: implement feature",
                        node_type=node_type,
                        family="anthropic" if placement == "claude_cloud" else "cursor",
                        fence=1,
                        branch=f"workro/n-{placement}-{node_type}",
                    )
                    ho = {"node": rec.node_id, "data_level": "normal"}
                    review_spec = (
                        {
                            "branch_to_review": "workro/writer-1",
                            "receipt_sha": self.tip_sha,
                            "verdict_file": "workro-review-verdict.json",
                            "wait_timeout_s": 60.0,
                            "nonce_fn": None,
                        }
                        if node_type == "review"
                        else None
                    )
                    with mock.patch.object(cursor_cloud, "_claude_plane_refusal", return_value=None):
                        res, _ = cursor_cloud._dispatch_cursor_core(
                            rec,
                            placement=placement,
                            ledger=ledger.Ledger(str(sub_sd)),
                            handover=ho,
                            node=None,
                            eff_p="review" if node_type == "review" else "implement",
                            config_dir=str(sub_cfg),
                            runner=fake_runner,
                            review_spec=review_spec,
                            now=1700000000.0,
                        )
                    self.assertEqual(len(captured), 1, f"res={res}")
                    text = json.loads(captured[0])["goal"] if placement == "claude_cloud" else captured[0]
                    if node_type == "implement":
                        self.assertEqual(text.count(block), 1)
                        if placement == "cursor_cloud":
                            self.assertEqual(text.splitlines()[0], cursor_cloud.DEFAULT_SAMPLE_LINE)
                    else:
                        self.assertNotIn(block, text)


class PreflightGateDriverIntegrationTests(_WorkroRunDriverBase, unittest.TestCase):
    def test_gate_b_fail_fast_clears_hook_skips_cloud_ask_and_reuses_completed_receipt(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        tip = self._init_remote_branch(
            "workro/remote-bad",
            extra_files={
                "extra.txt": "outside scope\n",
                "CLOUD_ASK.md": "Question that must NOT be re-fetched on Gate B refusal.\n",
            },
        )
        self._write_stubs(workro_overrides={
            **workro_remote(remote_branch="workro/remote-bad", tip_sha=tip),
            "remote_async": True,
        })

        # First run: Gate B refuses before review, clears _task.hook (no CLOUD_ASK.md), zero ledger accept/reject/release.
        proc1 = self._run_driver()
        self.assertNotEqual(proc1.returncode, 0)
        self.assertIn("static preflight refused t1-impl: out_of_scope_file", proc1.stderr)
        self.assertIn("start a fresh run", proc1.stderr)
        self.assertNotIn("extra.txt", proc1.stderr)
        self.assertNotIn("CLOUD_ASK.md", proc1.stderr)
        self.assertNotIn("Question that must NOT be re-fetched", proc1.stderr)
        self.assertEqual(self._read_log(self.gh_log), [])
        calls1 = self._read_log(self.workro_log)
        self.assertFalse(any("t1-rev" in c for c in calls1))
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls1))
        self.assertEqual([c[:2] for c in calls1 if c[:2] == ["dispatch", "t1-impl"]], [["dispatch", "t1-impl"]])
        self.assertFalse((self.state_dir / "runs" / "t1" / "review-state.json").exists())
        evs1 = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(
            [e for e in evs1 if e.get("type") in ("accept", "reject", "release", "supervisor_message")],
            [],
        )

        # Second run with --retry-failed on same run ID: slot_hold.py:529-531 reuses completed receipt
        # without re-dispatching the writer and hits Gate B again.
        proc2 = self._run_driver(["--retry-failed"])
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("static preflight refused t1-impl: out_of_scope_file", proc2.stderr)
        self.assertIn("start a fresh run", proc2.stderr)
        self.assertNotIn("CLOUD_ASK.md", proc2.stderr)
        calls2 = self._read_log(self.workro_log)
        self.assertEqual([c[:2] for c in calls2 if c[:2] == ["dispatch", "t1-impl"]], [["dispatch", "t1-impl"]])
        self.assertFalse(any("t1-rev" in c for c in calls2))
        self.assertFalse((self.state_dir / "runs" / "t1" / "review-state.json").exists())

    def test_gate_a_validates_policy_verify_commands_and_upstream_tip_flag(self) -> None:
        # Prepare a src/-layout repo so Gate A checks PYTHONPATH=src and missing targets.
        (self.repo_dir / "src").mkdir()
        (self.repo_dir / "src" / "pkg.py").write_text("X = 1\n", encoding="utf-8")
        (self.repo_dir / "tests").mkdir()
        (self.repo_dir / "tests" / "test_ok.py").write_text("import unittest\n", encoding="utf-8")
        env = self._git_env()
        subprocess.run(["git", "add", "."], cwd=self.repo_dir, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add src layout"], cwd=self.repo_dir, env=env, check=True)
        self.base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo_dir, env=env, text=True).strip()

        def run_policy_only(run_id: str) -> subprocess.CompletedProcess[str]:
            run_env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
            run_env["PATH"] = f"{self.stub_bin}{os.pathsep}{run_env.get('PATH', '')}"
            run_env["HOME"] = str(self.home_dir)
            run_env["TMPDIR"] = str(self.scratch_tmp)
            run_env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
            cmd = [
                str(self.driver),
                "--task-file", str(self.task_file),
                "--repo", REPO_KEY,
                "--allowed-file", "note.txt",
                "--data-level", "normal",
                "--title", "feat: synthetic note update",
                "--state-dir", str(self.state_dir),
                "--run-id", run_id,
                "--poll-interval", "0.01",
                "--timeout", "30",
            ]
            return subprocess.run(cmd, env=run_env, text=True, capture_output=True, check=False)

        # 1. Policy-supplied verify_commands (no --verify CLI flag) missing PYTHONPATH=src -> refused before workro runs.
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["python3 -B -m unittest tests.test_ok"]}}}),
            encoding="utf-8",
        )
        proc_pp = run_policy_only("t1")
        self.assertNotEqual(proc_pp.returncode, 0)
        self.assertIn("PYTHONPATH=src", proc_pp.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

        # 2. Policy-supplied verify_commands naming missing target -> refused before workro runs.
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["PYTHONPATH=src python3 -B -m unittest tests.test_nonexistent"]}}}),
            encoding="utf-8",
        )
        proc_missing = run_policy_only("t2")
        self.assertNotEqual(proc_missing.returncode, 0)
        self.assertIn("tests.test_nonexistent", proc_missing.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

        # 3. With upstream_tip set (batch dependency task), missing target is skipped (check_missing_targets=False)
        # while missing PYTHONPATH=src is still enforced.
        import importlib.machinery
        import importlib.util
        spec = importlib.util.spec_from_loader(
            "workro_run_mod_test",
            importlib.machinery.SourceFileLoader("workro_run_mod_test", str(self.driver)),
        )
        assert spec is not None and spec.loader is not None
        driver_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(driver_mod)

        upstream_wt = self.tmp / "upstream-wt"
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(upstream_wt)], env=env, check=True)
        (upstream_wt / "tests" / "test_upstream_added.py").write_text("import unittest\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=upstream_wt, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "upstream"], cwd=upstream_wt, env=env, check=True)
        upstream_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=upstream_wt, env=env, text=True).strip()
        subprocess.run(["git", "push", "-q", str(self.tmp / "remote.git"), f"HEAD:refs/heads/up"], cwd=upstream_wt, env=env, check=True)

        # Policy with missing PYTHONPATH=src STILL fails even when upstream_tip is set.
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["python3 -B -m unittest tests.test_upstream_added"]}}}),
            encoding="utf-8",
        )
        import argparse
        ns = argparse.Namespace(
            task_file=str(self.task_file),
            title="dep task",
            body=None,
            body_file=None,
            config_dir=str(self.cfg_dir),
            state_dir=str(self.state_dir),
            run_id="t3",
            repo=REPO_KEY,
            data_level="normal",
            base_branch="main",
            base_sha=upstream_tip,
            allowed_file=["note.txt"],
            verify=[],
            implement_placement=None,
            risk="small",
            est_lines=None,
            observed_work_kind=None,
            observed_est_lines=None,
            checkout=None,
            upstream_tip=upstream_tip,
            scope_check_off=True,
            plan_file=None,
            engine_pin=None,
            on_base_pinned=None,
            on_ci_complete=None,
            no_rework=True,
            no_auto_merge=True,
            timeout=30.0,
            poll_interval=0.01,
            retry_failed=False,
        )
        with mock.patch.dict(os.environ, {
            "PATH": f"{self.stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.scratch_tmp),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
        }, clear=False):
            import contextlib
            import io
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit):
                driver_mod.run_task(ns, ["--repo", REPO_KEY])
            self.assertIn("PYTHONPATH=src", err_buf.getvalue())
            self.assertEqual(self._read_log(self.workro_log), [])

        # Policy with PYTHONPATH=src + upstream-only test passes Gate A when upstream_tip is set.
        (self.cfg_dir / "accept-policy.json").write_text(
            json.dumps({"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["PYTHONPATH=src python3 -B -m unittest tests.test_upstream_added"]}}}),
            encoding="utf-8",
        )
        ns.run_id = "t4"
        with mock.patch.dict(os.environ, {
            "PATH": f"{self.stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.home_dir),
            "TMPDIR": str(self.scratch_tmp),
            "WORKRO_CONFIG_DIR": str(self.cfg_dir),
        }, clear=False):
            err_buf2 = io.StringIO()
            out_buf2 = io.StringIO()
            with contextlib.redirect_stderr(err_buf2), contextlib.redirect_stdout(out_buf2):
                driver_mod.run_task(ns, ["--repo", REPO_KEY])
            self.assertNotIn("verify_target_missing", err_buf2.getvalue())
            self.assertTrue(self._read_log(self.workro_log))


if __name__ == "__main__":
    unittest.main()
