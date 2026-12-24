"""Retry transient failures while workro go reads remote main for base_sha."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._helpers_cli_run import ensure_bare, git_identity_env, write_json_docs
from workro import cli, entry

REPO = entry.GO_REPOS[0]


def _git_c_path(cmd: list) -> str | None:
    args = [str(a) for a in cmd]
    if "-C" not in args:
        return None
    idx = args.index("-C")
    return os.path.realpath(args[idx + 1]) if idx + 1 < len(args) else None


def _match_remote_main_fetch(cmd: list, cwd) -> bool:
    args = [str(a) for a in cmd]
    if "fetch" not in args or "+refs/heads/main:refs/heads/main" not in " ".join(args):
        return False
    if cwd and "workro-go-base-" in os.path.realpath(str(cwd)):
        return True
    scratch = _git_c_path(cmd)
    return bool(scratch and "workro-go-base-" in scratch)


def _match_import_fetch(cmd: list, repo_path: str) -> bool:
    args = [str(a) for a in cmd]
    if "fetch" not in args or "refs/heads/main" not in args or "+refs/heads/main" in " ".join(args):
        return False
    repo = _git_c_path(cmd)
    return repo == os.path.realpath(repo_path)


def _git_gate(spec: dict, repo_path: str, *, real_run=subprocess.run):
    counts = {"remote": 0, "import": 0, "timeouts": 0}

    def run(cmd, **kwargs):
        cwd = kwargs.get("cwd")
        if isinstance(cmd, list) and _match_remote_main_fetch(cmd, cwd):
            counts["remote"] += 1
            n = counts["remote"]
            if n <= int(spec.get("timeout_remote", 0)):
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 60))
            if n <= int(spec.get("fail_remote", 0)):
                leak = str(spec.get("leak", "remote-fetch-failure-marker"))
                return subprocess.CompletedProcess(cmd, 1, "", leak)
        if isinstance(cmd, list) and _match_import_fetch(cmd, repo_path):
            counts["import"] += 1
            if counts["import"] <= int(spec.get("fail_import", 0)):
                return subprocess.CompletedProcess(cmd, 1, "", "import failed")
        return real_run(cmd, **kwargs)

    return run, counts


class GoBaseFetchHarness(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-go-base-fetch-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.home = self.root / "home"
        self.cfg = self.root / "cfg"
        self.state = self.root / "state"
        self.remote = self.root / "remote.git"
        self.checkout = self.root / "checkout"
        for d in (self.home, self.cfg, self.state):
            d.mkdir()
        self.git_env = git_identity_env(self.home, isolate_config=True)
        git = lambda cwd, *a: subprocess.check_output(["git", *a], cwd=cwd, env=self.git_env, text=True, timeout=15).strip()
        ensure_bare(self.remote)
        subprocess.run(
            ["git", "--git-dir", str(self.remote), "config", "uploadpack.allowAnySHA1InWant", "true"],
            env=self.git_env,
            check=True,
            timeout=15,
        )
        self.checkout.mkdir()
        git(self.checkout, "init", "-q", "-b", "main")
        (self.checkout / "README.md").write_text("base\n", encoding="utf-8")
        git(self.checkout, "add", "README.md")
        git(self.checkout, "commit", "-q", "-m", "base")
        git(self.checkout, "push", "-q", str(self.remote), "main")
        self.main_sha = subprocess.check_output(
            ["git", "--git-dir", str(self.remote), "rev-parse", "refs/heads/main"],
            env=self.git_env,
            text=True,
            timeout=15,
        ).strip()
        write_json_docs(
            self.cfg,
            {
                "local-exec.json": {
                    "repos": {REPO: str(self.checkout)},
                    "repo_push_urls": {REPO: self.remote.as_uri()},
                    "entries": {"git_cmd": "git"},
                },
            },
        )
        self.env_patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "WORKRO_CONFIG_DIR": str(self.cfg)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.pause_patch = mock.patch.object(cli, "_GO_BASE_FETCH_PAUSES_S", (0.0, 0.0))
        self.pause_patch.start()
        self.addCleanup(self.pause_patch.stop)
        args = mock.Mock(resume="run-abc", repo=REPO)
        self.deps = cli._GoDeps(args, self.state, None, None, None, None)
        self.deps._checkout = str(self.checkout)
        self.sleeps: list[float] = []
        self.deps.sleep = self.sleeps.append

    def _call(self, gate=None):
        err = io.StringIO()
        patch = mock.patch.object(cli.subprocess, "run", side_effect=gate) if gate else contextlib.nullcontext()
        with patch, contextlib.redirect_stderr(err):
            sha = self.deps.base_sha(REPO)
        return sha, err.getvalue()

    def _refuse(self, fn):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(entry.PhaseRefused) as ctx:
                fn()
        return ctx.exception, err.getvalue()


class GoBaseFetchTests(GoBaseFetchHarness):
    def test_second_try_after_one_failed_remote_fetch(self) -> None:
        gate, _ = _git_gate({"fail_remote": 1, "leak": "opaque-push-credential-leak-marker"}, str(self.checkout))
        sha, err = self._call(gate)
        self.assertEqual(sha, self.main_sha)
        self.assertEqual(err.splitlines(), ["workro go: base_sha fetch try 1 failed"])
        self.assertNotIn(self.remote.as_uri(), err)
        self.assertNotIn("opaque-push-credential-leak-marker", err)
        self.assertNotIn("credential", err.lower())

    def test_success_after_two_timeouts(self) -> None:
        gate, counts = _git_gate({"timeout_remote": 2}, str(self.checkout))
        sha, err = self._call(gate)
        self.assertEqual((sha, counts["remote"]), (self.main_sha, 3))
        self.assertEqual(err.splitlines(), ["workro go: base_sha fetch try 1 failed", "workro go: base_sha fetch try 2 failed"])

    def test_three_failures_end_unavailable(self) -> None:
        gate, _ = _git_gate({"fail_remote": 9}, str(self.checkout))

        def run_out() -> None:
            with mock.patch.object(cli.subprocess, "run", side_effect=gate):
                self.deps.base_sha(REPO)

        exc, err = self._refuse(run_out)
        self.assertEqual(exc.reason, "base_sha_unavailable")
        self.assertTrue(exc.next_command.endswith("--resume run-abc"))
        self.assertEqual(
            err.splitlines(),
            ["workro go: base_sha fetch try 1 failed", "workro go: base_sha fetch try 2 failed",
             "workro go: base_sha fetch try 3 failed"],
        )

    def test_import_failure_then_success(self) -> None:
        gate, _ = _git_gate({"fail_import": 1}, str(self.checkout))
        sha, err = self._call(gate)
        self.assertEqual(sha, self.main_sha)
        self.assertEqual(err.splitlines(), ["workro go: base_sha fetch try 1 failed"])

    def test_moving_main_between_tries_uses_newer_tip(self) -> None:
        gate, counts = _git_gate({"fail_remote": 1}, str(self.checkout))

        def wrapped(cmd, **kwargs):
            if isinstance(cmd, list) and _match_remote_main_fetch(cmd, kwargs.get("cwd")) and counts["remote"] == 1:
                (self.checkout / "moved.md").write_text("move\n", encoding="utf-8")
                subprocess.check_call(["git", "-C", str(self.checkout), "add", "moved.md"], env=self.git_env, timeout=15)
                subprocess.check_call(["git", "-C", str(self.checkout), "commit", "-q", "-m", "move"], env=self.git_env, timeout=15)
                subprocess.check_call(["git", "-C", str(self.checkout), "push", "-q", str(self.remote), "main"], env=self.git_env, timeout=15)
            return gate(cmd, **kwargs)

        with mock.patch.object(cli.subprocess, "run", side_effect=wrapped):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                sha = self.deps.base_sha(REPO)
        new_main = subprocess.check_output(
            ["git", "--git-dir", str(self.remote), "rev-parse", "refs/heads/main"],
            env=self.git_env,
            text=True,
            timeout=15,
        ).strip()
        self.assertEqual(sha, new_main)
        self.assertNotEqual(sha, self.main_sha)

    def test_missing_checkout_does_not_retry(self) -> None:
        self.deps._checkout = str(self.root / "missing-checkout")
        exc, err = self._refuse(lambda: self.deps.base_sha(REPO))
        self.assertEqual(exc.reason, "missing_repo_checkout")
        self.assertEqual(err, "")
        self.assertEqual(self.sleeps, [])

    def test_missing_address_and_bad_credential_skip_retry(self) -> None:
        le = json.loads((self.cfg / "local-exec.json").read_text(encoding="utf-8"))
        le.pop("repo_push_urls", None)
        (self.cfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        exc, err = self._refuse(lambda: self.deps.base_sha(REPO))
        self.assertEqual(exc.reason, "base_sha_unavailable")
        self.assertEqual(err, "")
        le["repo_push_urls"] = {REPO: self.remote.as_uri()}
        le["push_credential"] = {"host": "push-cred-host.invalid", "helper": str(self.root / "no-helper")}
        (self.cfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        exc2, err2 = self._refuse(lambda: self.deps.base_sha(REPO))
        self.assertEqual(exc2.reason, "base_sha_unavailable")
        self.assertEqual(err2, "")

    def test_remote_address_lookup_timeout_keeps_unavailable_reason(self) -> None:
        le = json.loads((self.cfg / "local-exec.json").read_text(encoding="utf-8"))
        le.pop("repo_push_urls")
        (self.cfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        subprocess.run(["git", "-C", str(self.checkout), "remote", "add", "origin", str(self.remote)],
                       env=self.git_env, check=True, timeout=15)
        err = subprocess.TimeoutExpired(["git", "remote", "get-url", "origin"], 15)
        with mock.patch.object(cli.subprocess, "run", side_effect=err) as run:
            exc, stderr = self._refuse(lambda: self.deps.base_sha(REPO))
        self.assertEqual(exc.reason, "base_sha_unavailable")
        self.assertTrue(exc.next_command.endswith("--resume run-abc"))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(stderr, "")

    def test_missing_git_binary_keeps_unavailable_reason(self) -> None:
        le = json.loads((self.cfg / "local-exec.json").read_text(encoding="utf-8"))
        le.pop("repo_push_urls")
        le["entries"]["git_cmd"] = str(self.root / "missing-git")
        (self.cfg / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")
        subprocess.run(["git", "-C", str(self.checkout), "remote", "add", "origin", str(self.remote)],
                       env=self.git_env, check=True, timeout=15)
        exc, err = self._refuse(lambda: self.deps.base_sha(REPO))
        self.assertEqual(exc.reason, "base_sha_unavailable")
        self.assertTrue(exc.next_command.endswith("--resume run-abc"))
        self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
