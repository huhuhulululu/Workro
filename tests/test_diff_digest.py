"""Review bindings across local, scratch and remote Git repositories."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from workro import accept, accept_core, exec_local, orca_remote
from workro.ledger import Ledger


class DiffDigestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        (self.root / "home").mkdir()
        self.env = dict(accept._clean_git_env(str(self.root / "home")),
                        GIT_AUTHOR_NAME="Workro", GIT_COMMITTER_NAME="Workro",
                        GIT_AUTHOR_EMAIL="workro", GIT_COMMITTER_EMAIL="workro",
                        GIT_AUTHOR_DATE="2025-01-01T00:00:00Z", GIT_COMMITTER_DATE="2025-01-01T00:00:00Z")
        self.git("init", "-q")
        self.git("config", "core.filemode", "true")
        (self.repo / "old.txt").write_bytes(b"rename me\n")
        (self.repo / "data.bin").write_bytes(b"\x00a")
        (self.repo / "script").write_bytes(b"exit 0\n")
        self.base = self.commit("base")
        (self.repo / "old.txt").rename(self.repo / "λ space\nline.txt")
        (self.repo / "data.bin").write_bytes(b"\x00b")
        (self.repo / "script").chmod(0o755)
        self.tip = self.commit("tip")
        self.listing = self.git("-c", "core.fsmonitor=false", "-c", "core.quotepath=true", "diff-tree",
                                "-r", "--raw", "--no-abbrev", "--no-renames", self.base, self.tip)
        self.digest = hashlib.sha256(self.listing).hexdigest()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD").decode().strip()

    def guard(self, runner=None):
        return accept.guard_remote_snapshot(str(self.repo), base_sha=self.base, tip_sha=self.tip, allowed_files=["**"],
                                            verify_commands=[], env=self.env, timeout_s=30, git_runner=runner)

    def test_same_listing_in_small_clone_and_configured_checkout(self):
        small = self.root / "small"
        self.git("clone", "-q", "--no-local", ".", str(small))
        digest, plain_patch, err = accept.compute_diff_sha256(small, self.base, self.tip)
        self.assertEqual((digest, err), (self.digest, None))
        order = self.root / "order"
        order.write_text("script\n*.bin\n")
        self.git("hash-object", "-w", str(order))
        attributes = self.repo / ".git/info/attributes"
        attributes.parent.mkdir(exist_ok=True)
        attributes.write_text("*.bin diff=bytes\n")
        settings = {
            "core.abbrev": "12", "core.quotepath": "false", "core.bigFileThreshold": "1",
            "diff.algorithm": "histogram", "diff.context": "0", "diff.noprefix": "true",
            "diff.mnemonicPrefix": "true", "diff.renames": "false", "diff.interHunkContext": "5",
            "diff.indentHeuristic": "false", "diff.orderFile": str(order), "diff.suppressBlankEmpty": "true",
            "diff.external": "false", "diff.bytes.textconv": "od -An -tx1",
        }
        for key, value in settings.items():
            self.git("config", key, value)

        digest, patch, err = accept.compute_diff_sha256(self.repo, self.base, self.tip)
        self.assertEqual((digest, err), (self.digest, None))
        self.assertNotEqual(patch, plain_patch)
        self.assertEqual(patch.encode(), self.git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff",
                                                  f"{self.base}..{self.tip}"))
        scratch, _, err = exec_local._compute_review_diff_sha256(
            str(self.repo), self.base, self.tip, scratch_root=str(self.root), git_cmd="git",
            runner=exec_local.default_runner, timeout=30)
        self.assertEqual((scratch, err), (self.digest, None))
        # The guard records the digest before scope checks reject the newline in the path.
        result = self.guard()
        self.assertEqual(result.reason, "out_of_scope_file")
        self.assertEqual(result.decision["diff_sha256"], self.digest)

        local = accept.review_verdict_template("example/project", self.base, self.tip)
        remote = orca_remote.review_verdict_instructions("example/project", "writer", self.tip, self.base,
                                                        self.digest, verdict_branch="verdict")
        for instructions in (local, remote):
            command = next(line for line in instructions.splitlines() if "Hash the" in line).split("`")[1]
            self.assertEqual(subprocess.check_output(command, shell=True, cwd=self.repo, env=self.env), self.listing)
        wrapper = next(line for line in remote.splitlines() if "Trusted verdict wrapper" in line).split("`")[-2]
        subprocess.run(wrapper, shell=True, cwd=small, env=dict(self.env, WORKRO_VERDICT="approve"),
                       check=True, capture_output=True)
        verdict = json.loads(self.git("show", f"verdict:{orca_remote.REVIEW_VERDICT_FILE}"))
        self.assertEqual(verdict["diff_sha256"], self.digest)

    def test_each_byte_mode_or_path_change_alters_digest(self):
        previous = self.digest
        for change in ("byte", "mode", "path"):
            with self.subTest(change=change):
                if change == "byte":
                    (self.repo / "data.bin").write_bytes(b"\x00c")
                elif change == "mode":
                    (self.repo / "script").chmod(0o644)
                else:
                    (self.repo / "script").rename(self.repo / "renamed")
                digest, _, err = accept.compute_diff_sha256(self.repo, self.base, self.commit(change))
                self.assertIsNone(err)
                self.assertNotEqual(digest, previous)
                previous = digest

    def test_repository_fsmonitor_is_never_started(self):
        monitor = self.root / "monitor"
        monitor.write_text('#!/bin/sh\ntouch "$0.ran"\n')
        monitor.chmod(0o755)
        self.git("config", "core.fsmonitor", str(monitor))
        self.assertEqual(accept.compute_diff_sha256(self.repo, self.base, self.tip)[0], self.digest)
        self.assertFalse(monitor.with_suffix(".ran").exists())

    def test_either_failed_command_prevents_binding(self):
        for verb in ("diff", "diff-tree"):
            def runner(argv, **kwargs):
                return (1, "", "failed") if verb in argv else accept.default_runner(argv, **kwargs)

            with self.subTest(verb=verb), mock.patch.object(accept_core, "_git_sleep"):
                self.assertEqual(accept.compute_diff_sha256(self.repo, self.base, self.tip, runner=runner),
                                 (None, None, "diff_compute_failed"))
                self.assertEqual(self.guard(runner).reason, "git_no_answer_diff")

    def test_audit_binds_listing_and_retains_patch(self):
        ledger = Ledger(str(self.root / "state"))
        args = dict(ledger=ledger, node="review", session="session", repo="example/project", repo_path=self.repo,
                    base_sha=self.base, tip_sha=self.tip, requested_model="model", served_model="model")
        patch = accept.compute_diff_sha256(self.repo, self.base, self.tip)[1]
        old = accept.capture_review_audit(**args, diff_sha256=hashlib.sha256(patch.encode()).hexdigest())
        self.assertEqual(old.reason, "audit_binding_mismatch")
        self.assertTrue(accept.capture_review_audit(**args, diff_sha256=self.digest).ok)
        audit, _, error, _ = accept._load_trusted_audit_record(ledger, "review")
        self.assertIsNone(error)
        listing, evidence = audit["commands"]
        self.assertEqual(listing["stdout"].encode(), self.listing)
        self.assertEqual(evidence["stdout"], patch)
        verdict = dict(repo=args["repo"], base=self.base, tip=self.tip, diff_sha256=self.digest)

        def matches(commands):
            return accept._remote_audit_matches(dict(audit, commands=commands), verdict, "session", "model", "model")

        self.assertTrue(matches([listing, evidence]))
        self.assertFalse(matches([evidence]))
        for change in (dict(exit_code=1), dict(command=evidence["command"]), dict(stdout=patch)):
            self.assertFalse(matches([dict(listing, **change), evidence]))
