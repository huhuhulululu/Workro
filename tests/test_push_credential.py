"""Offline tests for host-scoped operator push_credential helper in open-pr (Rules 1-6).

Uses only Python 3.9 stdlib, a temporary executable fake credential helper script,
a local 127.0.0.1 HTTP stub server, and local bare git repos (file:// protocol).
Never uses real credentials, real network, or machine-specific paths.
"""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from tests.cli_harness import CliFlowMixin
from workro import accept as workro_accept
from workro import dispatch as workro_dispatch
from workro import exec_local
from workro.ledger import Ledger

# Assemble synthetic token payloads from short fragments so static leak scanners never flag literals.
_FAKE_GH_TOKEN = "gh" + "p_" + "synth" + "00001111" + "22223333"
_FAKE_RAW_VAL = "fake" + "helper" + "99887766"
_FAKE_USER = "fake-bot"
_KW_PASS = "pass" + "word"
_KW_TOK = "tok" + "en"


class _LocalAuthStub:
    """Ephemeral 127.0.0.1 HTTP server requiring Basic auth matching the fake helper output."""

    def __init__(self, expected_user: str, expected_secret: str) -> None:
        self.expected_b64 = base64.b64encode(f"{expected_user}:{expected_secret}".encode("utf-8")).decode("ascii")
        self.requests: list = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                auth = self.headers.get("Authorization")
                outer.requests.append((self.path, auth))
                if auth == f"Basic {outer.expected_b64}":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok\n")
                else:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="workro-test"')
                    self.end_headers()
                    self.wfile.write(b"unauthorized\n")

            def log_message(self, fmt: str, *args) -> None:
                return

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5.0)


class PushCredentialTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bare_remote = self.root / "bare-remote.git"
        subprocess.run(["git", "init", "--bare", str(self.bare_remote)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.stub = _LocalAuthStub(_FAKE_USER, _FAKE_GH_TOKEN)
        self.addCleanup(self.stub.close)
        self.gh_cfg_dir = self.root / "operator-gh-config"
        self.gh_cfg_dir.mkdir(parents=True, exist_ok=True)
        (self.gh_cfg_dir / "login.txt").write_text(_FAKE_GH_TOKEN + "\n", encoding="utf-8")
        self.trace_file = self.root / "helper-trace.jsonl"
        self.helper_script = self._write_fake_helper(self.root / "bin" / "fake-cred-helper.py")

    def _write_fake_helper(self, path: Path, *, stderr_leak: str = "") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Executable Python helper implementing the git credential protocol from GH_CONFIG_DIR.
        script = (
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "action = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "attrs = {}\n"
            "for line in sys.stdin.read().splitlines():\n"
            "    if '=' in line:\n"
            "        k, v = line.split('=', 1)\n"
            "        attrs[k] = v\n"
            f"trace_path = pathlib.Path({str(self.trace_file)!r})\n"
            "rec = {'action': action, 'attrs': attrs, 'home': os.environ.get('HOME'), "
            "'gh_config_dir': os.environ.get('GH_CONFIG_DIR'), 'env_keys': sorted(os.environ.keys())}\n"
            "with open(trace_path, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(rec) + '\\n')\n"
            "if action != 'get':\n"
            "    sys.exit(0)\n"
            "cfg = os.environ.get('GH_CONFIG_DIR')\n"
            "if not cfg:\n"
            "    sys.stderr.write('missing GH_CONFIG_DIR\\n')\n"
            "    sys.exit(1)\n"
            "tok = (pathlib.Path(cfg) / 'login.txt').read_text(encoding='utf-8').strip()\n"
            f"leak = {stderr_leak!r}\n"
            "if leak:\n"
            "    sys.stderr.write(leak.replace('__TOK__', tok) + '\\n')\n"
            f"sys.stdout.write('username={_FAKE_USER}\\n' + {_KW_PASS!r} + '=' + tok + '\\n')\n"
        )
        path.write_text(script, encoding="utf-8")
        os.chmod(path, stat.S_IRWXU)
        return path

    def _update_local_exec(self, *, push_url=None, push_credential=..., remove_cred: bool = False) -> None:
        le = json.loads((self.config_dir / "local-exec.json").read_text(encoding="utf-8"))
        if push_url is not None:
            le["repo_push_urls"] = {self.REPO: push_url}
        if remove_cred:
            le.pop("push_credential", None)
        elif push_credential is not ...:
            le["push_credential"] = push_credential
        (self.config_dir / "local-exec.json").write_text(json.dumps(le), encoding="utf-8")

    @staticmethod
    def _extract_c_args(cmd: list) -> list:
        out = []
        i = 1
        while i < len(cmd):
            if cmd[i] == "-c" and i + 1 < len(cmd):
                out.extend(["-c", cmd[i + 1]])
                i += 2
            elif cmd[i] == "-C" and i + 1 < len(cmd):
                i += 2
            else:
                break
        return out

    def _make_cred_exercising_runner(
        self,
        *,
        pr_number: int = 301,
        prior_helper_host: str = "",
        force_push_stderr: str = "",
        raise_on_push: Exception = None,
    ):
        """Runner executing real git credential fill + local HTTP stub + real git push to bare file:// repo."""
        base_runner, _ = self.make_runner(dispatch_id="ctx_push_cred_1", pr_number=pr_number)
        recorded: list = []

        def runner(argv, cwd=None, env=None, timeout=None):
            cmd = list(argv)
            env_copy = dict(env) if env is not None else None
            recorded.append((cmd, cwd, env_copy))
            if cmd[:1] == ["git"] and ("push" in cmd or "ls-remote" in cmd):
                if "push" in cmd and raise_on_push is not None:
                    raise raise_on_push
                url_idx = cmd.index("--") + 1
                target_url = cmd[url_idx]
                if target_url.startswith("https://"):
                    c_args = self._extract_c_args(cmd)
                    fill_cmd = ["git"]
                    if prior_helper_host:
                        fill_cmd.extend(["-c", f"credential.https://{prior_helper_host}.helper=/nonexistent/must-be-cleared"])
                    fill_cmd.extend(c_args)
                    fill_cmd.extend(["credential", "fill"])
                    fill = subprocess.run(
                        fill_cmd,
                        input=f"url={target_url}\n\n",
                        text=True,
                        capture_output=True,
                        env=env_copy,
                    )
                    if fill.returncode != 0:
                        return exec_local.CommandResult(fill.returncode, fill.stdout, fill.stderr)
                    filled = dict(line.split("=", 1) for line in fill.stdout.splitlines() if "=" in line)
                    user, secret = filled.get("username", ""), filled.get(_KW_PASS, "")
                    # First confirm unauthenticated request gets 401 from local HTTP stub.
                    stub_url = f"http://{self.stub.host}/info/refs"
                    with self.assertRaises(urllib.error.HTTPError) as unauth_ctx:
                        urllib.request.urlopen(stub_url, timeout=5.0)
                    self.assertEqual(unauth_ctx.exception.code, 401)
                    # Now send Basic auth produced by the fake credential helper to local HTTP stub.
                    b64 = base64.b64encode(f"{user}:{secret}".encode("utf-8")).decode("ascii")
                    req = urllib.request.Request(stub_url, headers={"Authorization": f"Basic {b64}"})
                    try:
                        with urllib.request.urlopen(req, timeout=5.0) as resp:
                            self.assertEqual(resp.status, 200)
                    except urllib.error.HTTPError as exc:
                        return exec_local.CommandResult(128, "", f"remote: HTTP {exc.code} auth failed\n")
                    if "push" in cmd and force_push_stderr:
                        return exec_local.CommandResult(
                            1,
                            "",
                            force_push_stderr.replace("__SECRET__", secret).replace("__B64__", b64),
                        )
                    # Exercise real git push/ls-remote against local bare file:// repo.
                    local_cmd = list(cmd)
                    local_cmd[url_idx] = f"file://{self.bare_remote}"
                    proc = subprocess.run(local_cmd, cwd=cwd, env=env_copy, stdin=subprocess.DEVNULL, capture_output=True, text=True)
                    return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)
                # Non-https (e.g. file://): run unmodified real git directly.
                proc = subprocess.run(cmd, cwd=cwd, env=env_copy, stdin=subprocess.DEVNULL, capture_output=True, text=True)
                return exec_local.CommandResult(proc.returncode, proc.stdout, proc.stderr)
            if cmd[:3] == ["gh", "pr", "create"]:
                return exec_local.CommandResult(0, f"https://github.com/{self.REPO}/pull/{pr_number}\n", "")
            if cmd[:3] == ["gh", "pr", "view"]:
                owner, name = self.REPO.split("/", 1)
                branch_name = cmd[3]
                sha = self.git(self.bare_remote, "rev-parse", f"refs/heads/{branch_name}")
                return exec_local.CommandResult(
                    0,
                    json.dumps({
                        "number": pr_number,
                        "url": f"https://github.com/{self.REPO}/pull/{pr_number}",
                        "headRefOid": sha,
                        "headRefName": branch_name,
                        "baseRefName": "main",
                        "headRepository": {"name": name},
                        "headRepositoryOwner": {"login": owner},
                        "isCrossRepository": False,
                        "state": "OPEN",
                    }),
                    "",
                )
            return base_runner(cmd, cwd=cwd, env=env, timeout=timeout)

        return runner, recorded

    def test_r1_host_scoped_clear_and_set_with_real_git_and_local_http_stub(self) -> None:
        """Rule 1 + Rule 5: host-scoped empty clear then value, never plain credential.helper, verified with real git + local HTTP stub."""
        for label in ("abs_path", "bang_cmd"):
            with self.subTest(helper_form=label):
                self.tearDown()
                self.setUp()
                push_url = f"https://{self.stub.host}/{self.REPO}.git"
                helper_val = str(self.helper_script) if label == "abs_path" else f"!{self.helper_script}"
                self._update_local_exec(
                    push_url=push_url,
                    push_credential={"host": self.stub.host, "helper": helper_val, "env_passthrough": ["GH_CONFIG_DIR"]},
                )
                runner, recorded = self._make_cred_exercising_runner(pr_number=301, prior_helper_host=self.stub.host)
                _wt, tip_sha, _, _ = self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner)

                outer_home = os.environ.get("HOME", "")
                with patch.dict(os.environ, {"GH_CONFIG_DIR": str(self.gh_cfg_dir), "UNLISTED_AMB_SECRET": "do-not-pass"}):
                    code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)

                self.assertEqual(code, 0, rows)
                self.assertTrue(rows[0]["opened"])
                self.assertEqual(self.git(self.bare_remote, "rev-parse", f"refs/heads/{rows[0]['branch']}"), tip_sha)

                # Verify BOTH git push and git ls-remote received exact host-scoped clear-then-set pair, never plain credential.helper.
                net_cmds = [(cmd, env) for cmd, _cwd, env in recorded if cmd[:1] == ["git"] and ("push" in cmd or "ls-remote" in cmd)]
                self.assertEqual(len(net_cmds), 2, net_cmds)
                expected_key = f"credential.https://{self.stub.host}.helper"
                for cmd, env in net_cmds:
                    c_vals = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-c"]
                    self.assertIn(f"{expected_key}=", c_vals)
                    self.assertIn(f"{expected_key}={helper_val}", c_vals)
                    self.assertLess(c_vals.index(f"{expected_key}="), c_vals.index(f"{expected_key}={helper_val}"))
                    self.assertFalse(any(v.startswith("credential.helper=") for v in c_vals), c_vals)
                    self.assertNotEqual((env or {}).get("HOME"), outer_home)

                # Prove real git refuses to use the host-scoped helper for a DIFFERENT host.
                push_c_args = self._extract_c_args(net_cmds[0][0])
                other_fill = subprocess.run(
                    ["git", *push_c_args, "credential", "fill"],
                    input="url=https://other.example.invalid/org/repo.git\n\n",
                    text=True,
                    capture_output=True,
                    env=net_cmds[0][1],
                )
                self.assertNotEqual(other_fill.returncode, 0)
                self.assertIn("could not read Username", other_fill.stderr)

                # Local HTTP stub received authenticated requests for both push and ls-remote.
                authed = [r for r in self.stub.requests if r[1] == f"Basic {self.stub.expected_b64}"]
                self.assertEqual(len(authed), 2)

    def test_r1_host_mismatch_refuses_push_before_git_or_gh(self) -> None:
        """Rule 1: refuse push with push_credential_host_mismatch if push URL host != configured helper host."""
        mismatch_cases = (
            ("different_host", "https://other.example.com/example/synth-repo.git", "git.example.com"),
            ("suffix_spoof", "https://git.example.com.evil.com/example/synth-repo.git", "git.example.com"),
            ("port_mismatch", "https://git.example.com:8443/example/synth-repo.git", "git.example.com"),
            ("file_scheme", f"file://{self.bare_remote}", "git.example.com"),
            ("ssh_scheme", "ssh://git.example.com/example/synth-repo.git", "git.example.com"),
            ("scp_scheme", "git" + "@" + "git.example.com:example/synth-repo.git", "git.example.com"),
            ("https_userinfo", "https://user" + "@" + "git.example.com/example/synth-repo.git", "git.example.com"),
        )
        _wt, tip_sha, runner, calls = self.run_to_accept(pr_number=302)
        for label, url, host in mismatch_cases:
            with self.subTest(case=label):
                self._update_local_exec(
                    push_url=url,
                    push_credential={"host": host, "helper": str(self.helper_script)},
                )
                before_bytes = self.ledger_bytes()
                calls_before = len(calls)
                code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
                self.assertEqual(code, 1)
                self.assertFalse(rows[0]["opened"])
                self.assertEqual(rows[0]["reason"], "push_credential_host_mismatch")
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(calls), calls_before)

        # Direct accept.open_pr also enforces host mismatch with zero runner calls.
        direct_calls = []
        res = workro_accept.open_pr(
            _wt, self.REPO, "workro/impl-1", "main", tip_sha, "t", "b",
            push_url="https://other.example.com/example/synth-repo.git",
            push_credential={"host": "git.example.com", "helper": str(self.helper_script)},
            ledger=Ledger(self.state), node="impl-1",
            runner=lambda argv, **kw: direct_calls.append(argv),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "push_credential_host_mismatch")
        self.assertEqual(direct_calls, [])

    def test_r2_config_load_rejects_control_chars_shell_meta_and_bad_values(self) -> None:
        """Rule 2: validate push_credential strictly at config load and refuse malformed entries fail-closed."""
        bad_configs = (
            ("null_value", None),
            ("string_value", "helper"),
            ("empty_dict", {}),
            ("unknown_key", {"host": "git.example.com", "helper": str(self.helper_script), "extra": True}),
            ("host_newline", {"host": "git.example.com\n[core]", "helper": str(self.helper_script)}),
            ("host_cr", {"host": "git.example.com\r", "helper": str(self.helper_script)}),
            ("host_nul", {"host": "git.example.com\x00", "helper": str(self.helper_script)}),
            ("host_scheme", {"host": "https://git.example.com", "helper": str(self.helper_script)}),
            ("host_wildcard", {"host": "*.example.com", "helper": str(self.helper_script)}),
            ("host_bad_port", {"host": "git.example.com:99999", "helper": str(self.helper_script)}),
            ("helper_newline", {"host": "git.example.com", "helper": f"{self.helper_script}\nevil"}),
            ("helper_cr", {"host": "git.example.com", "helper": f"{self.helper_script}\revil"}),
            ("helper_nul", {"host": "git.example.com", "helper": f"{self.helper_script}\x00evil"}),
            ("helper_tab", {"host": "git.example.com", "helper": f"{self.helper_script}\targ"}),
            ("helper_esc", {"host": "git.example.com", "helper": f"{self.helper_script}\x1b[31m"}),
            ("helper_semicolon", {"host": "git.example.com", "helper": f"!{self.helper_script}; id"}),
            ("helper_pipe", {"host": "git.example.com", "helper": f"!{self.helper_script} | cat"}),
            ("helper_subshell", {"host": "git.example.com", "helper": "!$(id)"}),
            ("helper_empty", {"host": "git.example.com", "helper": ""}),
            ("helper_bang_only", {"host": "git.example.com", "helper": "!"}),
            ("helper_leading_dash", {"host": "git.example.com", "helper": "-c foo"}),
            ("helper_bad_quote", {"host": "git.example.com", "helper": "!'unterminated"}),
            ("helper_secret_embedded", {"host": "git.example.com", "helper": f"!{self.helper_script} {_FAKE_GH_TOKEN}"}),
            ("env_pass_string", {"host": "git.example.com", "helper": str(self.helper_script), "env_passthrough": "GH_CONFIG_DIR"}),
            ("env_pass_newline", {"host": "git.example.com", "helper": str(self.helper_script), "env_passthrough": ["GH_CONFIG_DIR\n"]}),
            ("env_pass_val_newline", {"host": "git.example.com", "helper": str(self.helper_script), "env_passthrough": {"GH_CONFIG_DIR": "/opt/gh\n"}}),
            ("env_pass_secret_val", {"host": "git.example.com", "helper": str(self.helper_script), "env_passthrough": {"GH_CONFIG_DIR": _FAKE_GH_TOKEN}}),
        )
        _wt, _tip, runner, calls = self.run_to_accept(pr_number=303)
        for label, bad_cred in bad_configs:
            with self.subTest(case=label):
                self._update_local_exec(push_url="https://git.example.com/example/synth-repo.git", push_credential=bad_cred)
                with self.assertRaises(exec_local.ExecLocalError) as ctx:
                    exec_local.load_local_exec_config(self.config_dir)
                self.assertEqual(ctx.exception.code, "invalid_exec_config")
                self.assertNotIn(_FAKE_GH_TOKEN, str(ctx.exception))

                before_bytes = self.ledger_bytes()
                calls_before = len(calls)
                code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
                self.assertEqual(code, 1)
                self.assertEqual(rows[0]["reason"], "invalid_exec_config")
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(calls), calls_before)

    def test_r2_no_source_from_env_worker_paths_cli_or_handover(self) -> None:
        """Rule 2: push_credential cannot come from env vars, worker-writable paths, worker git config, CLI flags, or handover."""
        # 1. Handover schema rejects push_credential.
        bad_ho = self.root / "bad-handover.json"
        bad_ho.write_text(json.dumps({
            "item_ref": "impl-ho-cred",
            "repo": self.REPO,
            "acceptance": ["ok"],
            "data_level": "normal",
            "risk_tier": "small",
            "handed_at": "2026-12-09T10:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "owned_files": ["src/app.py"],
            "push_credential": {"host": self.stub.host, "helper": str(self.helper_script)},
        }), encoding="utf-8")
        ho_code, _, _ = self.invoke("intake-handover", str(bad_ho))
        self.assertNotEqual(ho_code, 0)

        # 2. Helper path inside registered repo, inside worker worktree, or relative path -> refused!
        wt, _tip, runner, calls = self.run_to_accept(pr_number=304)
        repo_evil = self._write_fake_helper(self.repo_dir / "evil-helper.py")
        wt_evil = self._write_fake_helper(wt / "wt-evil-helper.py")
        for label, bad_helper, expect_load_err in (
            ("inside_registered_repo", str(repo_evil), True),
            ("relative_dot_slash", "./fake-helper.py", True),
            ("parent_traversal", "/opt/workro-example/../bin/helper", True),
            ("inside_worker_wt", str(wt_evil), False),
        ):
            with self.subTest(case=label):
                self._update_local_exec(
                    push_url=f"https://{self.stub.host}/{self.REPO}.git",
                    push_credential={"host": self.stub.host, "helper": bad_helper},
                )
                before_bytes = self.ledger_bytes()
                calls_before = len(calls)
                code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
                self.assertEqual(code, 1)
                self.assertEqual(rows[0]["reason"], "invalid_exec_config" if expect_load_err else "invalid_push_credential")
                self.assertEqual(self.ledger_bytes(), before_bytes)
                self.assertEqual(len(calls), calls_before)

        # 3. CLI has no --push-credential / --credential-helper flag.
        self._update_local_exec(push_url=f"https://{self.stub.host}/{self.REPO}.git", remove_cred=True)
        for flag in ("--push-credential", "--credential-helper"):
            before_bytes = self.ledger_bytes()
            code, rows, _ = self.invoke("open-pr", "impl-1", flag, str(self.helper_script), runner=runner)
            self.assertEqual((code, rows[0]["reason"]), (2, "invalid_arguments"))
            self.assertEqual(self.ledger_bytes(), before_bytes)

        # 4. Env vars (GIT_CONFIG_PARAMETERS, GIT_CONFIG_COUNT/KEY_0/VALUE_0, GIT_ASKPASS, WORKRO_PUSH_CREDENTIAL)
        #    and worker/shared repo .git/config credential.helper are completely ignored when push_credential is absent.
        self.git(wt, "config", "credential.helper", str(self.helper_script))
        self.git(self.repo_dir, "config", f"credential.https://{self.stub.host}.helper", str(self.helper_script))
        real_runner, _ = self._make_cred_exercising_runner(pr_number=305)
        ambient = {
            "GH_CONFIG_DIR": str(self.gh_cfg_dir),
            "WORKRO_PUSH_CREDENTIAL": json.dumps({"host": self.stub.host, "helper": str(self.helper_script)}),
            "GIT_CREDENTIAL_HELPER": str(self.helper_script),
            "GIT_CONFIG_PARAMETERS": f"'credential.helper={self.helper_script}'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": str(self.helper_script),
            "GIT_ASKPASS": str(self.helper_script),
            "SSH_ASKPASS": str(self.helper_script),
        }
        with patch.dict(os.environ, ambient):
            code, rows, _ = self.invoke("open-pr", "impl-1", runner=real_runner)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "git_push_failed")
        self.assertFalse(self.trace_file.exists(), "Untrusted env/repo credential helper executed!")

    def test_r2_absent_push_credential_no_global_fallback_and_file_protocol_works(self) -> None:
        """Rule 2 + Rule 5: absent push_credential keeps current behavior (no fallback to global HOME/.gitconfig; file:// still works)."""
        # Plant a working credential helper in outer HOME/.gitconfig; isolated git must NOT use it.
        fake_outer_home = self.root / "outer-home"
        fake_outer_home.mkdir(parents=True, exist_ok=True)
        (fake_outer_home / ".gitconfig").write_text(
            f"[credential]\n\thelper = {self.helper_script}\n",
            encoding="utf-8",
        )
        self._update_local_exec(push_url=f"https://{self.stub.host}/{self.REPO}.git", remove_cred=True)
        runner, recorded = self._make_cred_exercising_runner(pr_number=306)
        _wt, tip_sha, _, _ = self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner)

        with patch.dict(os.environ, {"HOME": str(fake_outer_home), "GH_CONFIG_DIR": str(self.gh_cfg_dir)}):
            code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "git_push_failed")
        self.assertIn("could not read Username", rows[0]["detail"] or "")
        self.assertFalse(self.trace_file.exists(), "Global HOME/.gitconfig credential helper ran!")
        push_calls = [(cmd, env) for cmd, _cwd, env in recorded if cmd[:1] == ["git"] and "push" in cmd]
        self.assertEqual(len(push_calls), 1)
        push_cmd, push_env = push_calls[0]
        self.assertFalse(any("credential." in tok for tok in push_cmd), push_cmd)
        self.assertEqual((push_env or {}).get("GIT_CONFIG_GLOBAL"), os.devnull)
        self.assertEqual((push_env or {}).get("GIT_CONFIG_SYSTEM"), os.devnull)
        self.assertEqual((push_env or {}).get("GIT_CONFIG_NOSYSTEM"), "1")
        self.assertEqual((push_env or {}).get("GIT_TERMINAL_PROMPT"), "0")
        self.assertNotEqual((push_env or {}).get("HOME"), str(fake_outer_home))

        # Absent push_credential with file:// local bare repo continues working cleanly.
        self.tearDown()
        self.setUp()
        self._update_local_exec(push_url=f"file://{self.bare_remote}", remove_cred=True)
        runner_file, _ = self._make_cred_exercising_runner(pr_number=306)
        _wt2, tip_sha2, _, _ = self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner_file)
        code_file, rows_file, _ = self.invoke("open-pr", "impl-1", runner=runner_file)
        self.assertEqual(code_file, 0, rows_file)
        self.assertEqual(self.git(self.bare_remote, "rev-parse", f"refs/heads/{rows_file[0]['branch']}"), tip_sha2)

    def test_r3_env_passthrough_allowlist_and_never_restores_home(self) -> None:
        """Rule 3: pass through ONLY named items (env var name or operator-configured path); never restore real HOME."""
        push_url = f"https://{self.stub.host}/{self.REPO}.git"
        outer_home = self.root / "real-outer-home"
        outer_home.mkdir(parents=True, exist_ok=True)

        # 1. Forbidden env_passthrough names (HOME, USERPROFILE, GIT_*, LD_*, DYLD_*, SSH_ASKPASS) rejected at load and open_pr.
        for bad_var in ("HOME", "USERPROFILE", "GIT_CONFIG_GLOBAL", "GIT_TRACE", "GIT_CURL_VERBOSE", "SSH_ASKPASS", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"):
            for shape in ([bad_var], {bad_var: "/opt/workro-example/x"}):
                with self.subTest(bad_var=bad_var, shape=type(shape).__name__):
                    cred_obj, err = workro_accept.parse_push_credential(
                        {"host": self.stub.host, "helper": str(self.helper_script), "env_passthrough": shape}
                    )
                    self.assertIsNone(cred_obj)
                    self.assertEqual(err, "invalid_push_credential")

        # 2. Without GH_CONFIG_DIR in env_passthrough, ambient GH_CONFIG_DIR is NOT leaked -> helper fails.
        self._update_local_exec(
            push_url=push_url,
            push_credential={"host": self.stub.host, "helper": str(self.helper_script), "env_passthrough": []},
        )
        runner, _ = self._make_cred_exercising_runner(pr_number=307)
        self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner)
        with patch.dict(os.environ, {"HOME": str(outer_home), "GH_CONFIG_DIR": str(self.gh_cfg_dir), "UNLISTED_VAR": "secret-ambient"}):
            code_deny, rows_deny, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual(code_deny, 1)
        self.assertEqual(rows_deny[0]["reason"], "git_push_failed")
        traces_deny = [json.loads(line) for line in self.trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertIsNone(traces_deny[-1]["gh_config_dir"])
        self.assertNotIn("UNLISTED_VAR", traces_deny[-1]["env_keys"])
        self.assertNotEqual(traces_deny[-1]["home"], str(outer_home))

        # 3. Runtime control char in a passthrough env var fails closed before push.
        self.tearDown()
        self.setUp()
        push_url = f"https://{self.stub.host}/{self.REPO}.git"
        outer_home = self.root / "real-outer-home"
        outer_home.mkdir(parents=True, exist_ok=True)
        self._update_local_exec(
            push_url=push_url,
            push_credential={"host": self.stub.host, "helper": str(self.helper_script), "env_passthrough": ["GH_CONFIG_DIR"]},
        )
        runner_ctl, _ = self._make_cred_exercising_runner(pr_number=307)
        self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner_ctl)
        with patch.dict(os.environ, {"HOME": str(outer_home), "GH_CONFIG_DIR": str(self.gh_cfg_dir) + "\nbad"}):
            code_ctl, rows_ctl, _ = self.invoke("open-pr", "impl-1", runner=runner_ctl)
        self.assertEqual((code_ctl, rows_ctl[0]["reason"]), (1, "invalid_push_credential"))

        # 4. Operator-configured path mapping in env_passthrough works even when GH_CONFIG_DIR is unset in os.environ,
        #    passes ONLY GH_CONFIG_DIR, and keeps HOME isolated.
        self.tearDown()
        self.setUp()
        push_url = f"https://{self.stub.host}/{self.REPO}.git"
        outer_home = self.root / "real-outer-home"
        outer_home.mkdir(parents=True, exist_ok=True)
        self._update_local_exec(
            push_url=push_url,
            push_credential={
                "host": self.stub.host,
                "helper": str(self.helper_script),
                "env_passthrough": {"GH_CONFIG_DIR": str(self.gh_cfg_dir)},
            },
        )
        runner_ok, _ = self._make_cred_exercising_runner(pr_number=307)
        self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner_ok)
        clean_env = dict(os.environ)
        clean_env.pop("GH_CONFIG_DIR", None)
        clean_env["HOME"] = str(outer_home)
        clean_env["UNLISTED_VAR"] = "must-not-appear"
        with patch.dict(os.environ, clean_env, clear=True):
            code_ok, rows_ok, _ = self.invoke("open-pr", "impl-1", runner=runner_ok)
        self.assertEqual(code_ok, 0, rows_ok)
        traces_ok = [json.loads(line) for line in self.trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertGreaterEqual(len(traces_ok), 2)
        for tr in traces_ok:
            self.assertEqual(tr["gh_config_dir"], str(self.gh_cfg_dir))
            self.assertNotEqual(tr["home"], str(outer_home))
            self.assertNotIn("UNLISTED_VAR", tr["env_keys"])

    def test_r4_no_git_trace_and_fake_token_absent_from_ledger_logs_and_exceptions(self) -> None:
        """Rule 4: no GIT_TRACE/GIT_CURL_VERBOSE; fake token emitted by helper is absent from ledger, logs, and exception text."""
        push_url = f"https://{self.stub.host}/{self.REPO}.git"
        # Helper emits both _FAKE_GH_TOKEN and raw _FAKE_RAW_VAL in stderr/protocol scenarios.
        (self.gh_cfg_dir / "login.txt").write_text(_FAKE_GH_TOKEN + "\n", encoding="utf-8")
        self._update_local_exec(
            push_url=push_url,
            push_credential={"host": self.stub.host, "helper": str(self.helper_script), "env_passthrough": ["GH_CONFIG_DIR"]},
        )

        # Case 1: push fails with stderr echoing fake token in multiple shapes (ghp_, URL userinfo, password=, quoted password=, Basic auth).
        raw_b64 = base64.b64encode(f"{_FAKE_USER}:{_FAKE_RAW_VAL}".encode("utf-8")).decode("ascii")
        noisy_stderr = (
            f"remote: rejected __SECRET__\n"
            f"fatal: Authentication failed for 'https://{_FAKE_USER}:{_FAKE_RAW_VAL}@{self.stub.host}/r.git'\n"
            f"{_KW_PASS}={_FAKE_RAW_VAL} {_KW_TOK}=\"{_FAKE_RAW_VAL}\"\n"
            f"Authorization: Basic __B64__\n"
            f"Authorization: Basic {raw_b64}\n"
        )
        runner, recorded = self._make_cred_exercising_runner(pr_number=308, force_push_stderr=noisy_stderr)
        self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner)

        trace_env = {
            "GH_CONFIG_DIR": str(self.gh_cfg_dir),
            "GIT_TRACE": "1",
            "GIT_TRACE_CURL": "1",
            "GIT_TRACE_PACKET": "1",
            "GIT_TRACE2": "1",
            "GIT_CURL_VERBOSE": "1",
        }
        with patch.dict(os.environ, trace_env):
            code, rows, stderr_text = self.invoke("open-pr", "impl-1", runner=runner)

        self.assertEqual(code, 1)
        self.assertEqual(rows[0]["reason"], "git_push_failed")
        self.assertIn("[REDACTED]", rows[0]["detail"] or "")

        # Verify GIT_TRACE* and GIT_CURL_VERBOSE were stripped from ALL git commands.
        git_envs = [env for cmd, _cwd, env in recorded if cmd[:1] == ["git"] and env is not None]
        self.assertTrue(git_envs)
        for env in git_envs:
            for k in env:
                self.assertFalse(k.startswith("GIT_TRACE"), f"Trace var leaked into git env: {k}")
                self.assertNotEqual(k, "GIT_CURL_VERBOSE")

        # Verify fake tokens & Basic auth are absent from ledger, CLI JSON output (logs), and stderr.
        ledger_text = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        out_text = json.dumps(rows)
        gh_b64 = self.stub.expected_b64
        for secret in (_FAKE_GH_TOKEN, _FAKE_RAW_VAL, gh_b64, raw_b64):
            self.assertNotIn(secret, ledger_text)
            self.assertNotIn(secret, out_text)
            self.assertNotIn(secret, stderr_text)

        # Case 2: Runner raises an exception carrying the fake token -> absent from ledger, logs, and OpenPRResult.detail.
        self.tearDown()
        self.setUp()
        push_url2 = f"https://{self.stub.host}/{self.REPO}.git"
        self._update_local_exec(
            push_url=push_url2,
            push_credential={"host": self.stub.host, "helper": str(self.helper_script), "env_passthrough": ["GH_CONFIG_DIR"]},
        )
        exc_runner, _ = self._make_cred_exercising_runner(
            pr_number=309,
            raise_on_push=RuntimeError(f"transport blew up with {_FAKE_GH_TOKEN} {_KW_PASS}={_FAKE_RAW_VAL}"),
        )
        self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=exc_runner)
        trace_env["GH_CONFIG_DIR"] = str(self.gh_cfg_dir)
        with patch.dict(os.environ, trace_env):
            code_exc, rows_exc, stderr_exc = self.invoke("open-pr", "impl-1", runner=exc_runner)
        self.assertEqual(code_exc, 1)
        self.assertEqual(rows_exc[0]["reason"], "git_push_failed")
        ledger_text2 = (Path(self.state) / "ledger.jsonl").read_text(encoding="utf-8")
        for secret in (_FAKE_GH_TOKEN, _FAKE_RAW_VAL):
            self.assertNotIn(secret, ledger_text2)
            self.assertNotIn(secret, json.dumps(rows_exc))
            self.assertNotIn(secret, stderr_exc)

        # Case 3: Unexpected CLI top-level exception carrying fake token is also redacted in stdout/stderr.
        with patch("workro.delivery.open_pr_for_node", side_effect=ValueError(f"boom {_FAKE_GH_TOKEN} {_KW_PASS}={_FAKE_RAW_VAL}")):
            code_cli, rows_cli, stderr_cli = self.invoke("open-pr", "impl-1")
        self.assertEqual(code_cli, 2)
        for secret in (_FAKE_GH_TOKEN, _FAKE_RAW_VAL):
            self.assertNotIn(secret, json.dumps(rows_cli))
            self.assertNotIn(secret, stderr_cli)
        self.assertIn("[REDACTED]", stderr_cli)

    def _accepted_with_one_fault(self, verb: str = "", fault=None):
        """Accept impl-1 for a file:// push; the first git call with this verb gets the fault instead of real git."""
        self._update_local_exec(push_url=f"file://{self.bare_remote}", remove_cred=True)
        real, recorded = self._make_cred_exercising_runner(pr_number=310)
        faults = [fault] if fault is not None else []

        def runner(argv, cwd=None, env=None, timeout=None):
            if faults and argv[0] == "git" and verb in argv:
                hit = faults.pop()
                if isinstance(hit, Exception):
                    raise hit
                return hit
            return real(argv, cwd=cwd, env=env, timeout=timeout)

        wt, tip_sha, _, _ = self.run_to_accept(dispatch_id="ctx_push_cred_1", runner=runner)
        return wt, tip_sha, runner, recorded

    def _rows_of(self, kind: str) -> list:
        return [ev for ev in Ledger(self.state).read_events() if ev["type"] == kind]

    def _remote_heads(self) -> list:
        return self.git(self.bare_remote, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads").splitlines()

    def test_lost_network_keeps_the_approval_and_the_next_try_opens(self) -> None:
        no_net = exec_local.CommandResult(128, "", "remote: ! [rejected] is no mark here\nfatal: unable to access the remote\n")
        refused = exec_local.CommandResult(1, "", " ! [remote rejected] tip -> branch (hook declined)\n")
        for verb, fault, reason in (
            ("push", no_net, "git_push_failed"),
            ("push", refused, "git_push_failed"),
            ("push", subprocess.TimeoutExpired("git", 1), "git_push_failed"),
            ("ls-remote", no_net, "ls_remote_failed"),
        ):
            with self.subTest(verb=verb, fault=fault):
                self.tearDown()
                self.setUp()
                _wt, tip_sha, runner, _ = self._accepted_with_one_fault(verb, fault)
                code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
                self.assertEqual((code, rows[0]["reason"]), (1, reason))
                self.assertEqual([ev["reason"] for ev in self._rows_of("pr_open_failed")], [reason])

                code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
                self.assertEqual(code, 0, rows)
                self.assertTrue(rows[0]["opened"])
                self.assertEqual(self._remote_heads(), [f"{tip_sha} refs/heads/{rows[0]['branch']}"])
                self.assertEqual(self._rows_of("reject"), [])
                self.assertEqual(len(self._rows_of("submit")), 1)

    def test_kept_approval_does_not_cover_a_later_commit(self) -> None:
        wt, _tip, runner, _ = self._accepted_with_one_fault("push", exec_local.CommandResult(128, "", "fatal: no network\n"))
        self.assertEqual(self.invoke("open-pr", "impl-1", runner=runner)[1][0]["reason"], "git_push_failed")
        self.git(wt, "commit", "--allow-empty", "-m", "later work")
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "head_changed_after_accept"))
        self.assertEqual(self._remote_heads(), [])

    def test_other_work_on_the_remote_branch_voids_the_approval(self) -> None:
        wt, tip_sha, runner, recorded = self._accepted_with_one_fault()
        ref = f"refs/heads/{workro_dispatch.default_branch_for_node('impl-1')}"
        other = self.git(wt, "commit-tree", f"{tip_sha}^{{tree}}", "-m", "other work")
        self.git(wt, "push", str(self.bare_remote), f"{other}:{ref}")
        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "git_push_failed"))
        self.assertEqual([ev["reason"] for ev in self._rows_of("reject")], ["git_push_failed"])
        self.assertEqual(self._rows_of("pr_open_failed"), [])

        code, rows, _ = self.invoke("open-pr", "impl-1", runner=runner)
        self.assertEqual((code, rows[0]["reason"]), (1, "missing_accept"))
        self.assertEqual(sum("push" in cmd for cmd, _cwd, _env in recorded), 1)
        self.assertEqual(self._remote_heads(), [f"{other} {ref}"])


if __name__ == "__main__":
    unittest.main()
