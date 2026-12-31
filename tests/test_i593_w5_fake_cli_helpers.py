"""Unit tests for Item 593 Wave 5 Card W5-2 (tests/_helpers_fake_cli.py)."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

from tests import _helpers_fake_cli as fake_cli


TESTS_DIR = Path(__file__).resolve().parent
SRC_DIR = TESTS_DIR.parent / "src"


class FakeCliHelpersTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-w5-2-helpers-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(os.path.realpath(self._td.name))

    def test_helper_module_has_zero_test_imports_and_zero_discovered_cases(self) -> None:
        helper_path = TESTS_DIR / "_helpers_fake_cli.py"
        tree = ast.parse(helper_path.read_text(encoding="utf-8"), filename=str(helper_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("tests.test_"), alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertFalse((node.module or "").startswith("tests.test_"), node.module)
        suite = unittest.TestLoader().loadTestsFromModule(fake_cli)
        self.assertEqual(suite.countTestCases(), 0)

    def test_write_exec_sh_py_and_wrapper_permissions_and_execution(self) -> None:
        raw = fake_cli.write_exec(self.root / "nested" / "raw.sh", "#!/bin/sh\necho hi\n", mkdir=True)
        self.assertEqual(stat.S_IMODE(raw.stat().st_mode), 0o755)
        self.assertEqual(subprocess.check_output([str(raw)], text=True).strip(), "hi")

        strict = fake_cli.write_sh_script(self.root / "strict.sh", 'printf "%s" "$UNSET_VAR"', strict=True, mode=0o700)
        self.assertEqual(stat.S_IMODE(strict.stat().st_mode), 0o700)
        self.assertNotEqual(subprocess.run([str(strict)], capture_output=True).returncode, 0)

        py = fake_cli.write_py_script(self.root / "echo.py", "import sys; print('ok:' + ','.join(sys.argv[1:]))")
        self.assertEqual(stat.S_IMODE(py.stat().st_mode), 0o755)
        self.assertEqual(subprocess.check_output([str(py), "a", "b"], text=True).strip(), "ok:a,b")

        wrapped = fake_cli.write_py_wrapper(self.root / "wrap", "import sys; print('w:' + sys.argv[1])")
        self.assertEqual(stat.S_IMODE(wrapped.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(wrapped.with_suffix(".stub_impl").stat().st_mode), 0o644)
        self.assertEqual(subprocess.check_output([str(wrapped), "arg1"], text=True).strip(), "w:arg1")

    def test_fake_ssh_variants(self) -> None:
        ssh_default = fake_cli.install_fake_ssh_dir(self.root / "ssh_def")
        self.assertEqual(stat.S_IMODE(ssh_default.stat().st_mode), 0o755)
        self.assertEqual(subprocess.check_output([str(ssh_default), "host-a", "cat /proc/loadavg"], text=True).strip(), "0.5 0.5 0.5")
        self.assertEqual(subprocess.check_output([str(ssh_default), "host-a", "echo ok"], text=True).strip(), "ok")

        ssh_exec = fake_cli.write_fake_ssh(self.root / "ssh_exec", loadavg_line=None)
        self.assertEqual(subprocess.check_output([str(ssh_exec), "host-a", "echo plain"], text=True).strip(), "plain")

        ssh_gated = fake_cli.write_fake_ssh(
            self.root / "ssh_gated", load_host="probe-host", dispatch_host="run-host", loadavg_line="0.10 0.20 0.30",
        )
        self.assertEqual(subprocess.check_output([str(ssh_gated), "probe-host", "cat /proc/loadavg"], text=True).strip(), "0.10 0.20 0.30")
        self.assertEqual(subprocess.check_output([str(ssh_gated), "run-host", "echo ran"], text=True).strip(), "ran")
        self.assertEqual(subprocess.run([str(ssh_gated), "probe-host", "echo nope"], capture_output=True).returncode, 64)
        self.assertEqual(subprocess.run([str(ssh_gated), "other-host", "echo nope"], capture_output=True).returncode, 64)

        log = self.root / "ssh.log"
        ssh_fail = fake_cli.write_fake_ssh(self.root / "ssh_fail", log_path=log, exit_code=97)
        self.assertEqual(subprocess.run([str(ssh_fail)], capture_output=True).returncode, 97)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["ssh"])

    def test_fake_gh_helpers(self) -> None:
        gh_sh = fake_cli.write_fake_gh(self.root / "gh_sh", 'printf "gh:%s\\n" "$1"', shell=True)
        self.assertEqual(subprocess.check_output([str(gh_sh), "ping"], text=True).strip(), "gh:ping")

        state, log = self.root / "gh_state.json", self.root / "gh.log"
        state.write_text(json.dumps({
            "pr_url": "https://github.com/org/repo/pull/77", "cloud_branch": "workro/c1", "cloud_tip_sha": "f" * 40,
        }), encoding="utf-8")
        gh_view = fake_cli.write_fake_gh_pr_view(
            self.root / "gh_view", state_file=state, log_file=log, pr_number=77,
            cloud_branch_key="cloud_branch", cloud_tip_key="cloud_tip_sha",
        )
        out = json.loads(subprocess.check_output([str(gh_view), "pr", "view", "workro/c1", "--repo", "org/repo"], text=True))
        self.assertEqual((out["number"], out["headRefOid"], out["headRepository"]["name"]), (77, "f" * 40, "repo"))
        self.assertEqual(subprocess.check_output([str(gh_view), "pr", "create"], text=True).strip(), "https://github.com/org/repo/pull/77")

        calls = self.root / "merge_calls.jsonl"
        gh_merge = fake_cli.write_fake_gh_merge(self.root / "gh_merge", default_commits=[{"commit": {"message": "c1"}}])
        env = {**os.environ, "FAKE_GH_CALLS": str(calls), "WORKRO_OPS_REPO": "org/repo", "FAKE_PR_HEAD": "a" * 40}
        pr_doc = json.loads(subprocess.check_output([str(gh_merge), "api", "repos/org/repo/pulls/42"], env=env, text=True))
        commits = json.loads(subprocess.check_output([str(gh_merge), "api", "repos/org/repo/pulls/42/commits"], env=env, text=True))
        self.assertEqual((pr_doc["number"], commits[0]["commit"]["message"]), (42, "c1"))
        self.assertEqual(len(calls.read_text(encoding="utf-8").splitlines()), 2)

    def test_fake_claude_cursor_capacity_and_templates(self) -> None:
        spec = self.root / "spec.json"
        spec.write_text(json.dumps({"branch_out": "workro/t1"}), encoding="utf-8")
        log, env_log, spec_out, argv_out, env_json = (self.root / n for n in ("c.log", "e.log", "s.json", "a.json", "ej.json"))
        state_dir = self.root / "state"
        disp = fake_cli.write_fake_claude_dispatch(
            self.root / "claude_disp.py", dispatch_id="sess_test_1", log_file=log, env_log_file=env_log,
            spec_out=spec_out, argv_out=argv_out, env_json_out=env_json, write_session_state=True,
        )
        res = json.loads(subprocess.check_output(
            [str(disp), "--spec-file", str(spec)], env={**os.environ, "WORKRO_STATE_DIR": str(state_dir)}, text=True,
        ))
        self.assertEqual((res["ok"], res["dispatch_id"], res["branch"]), (True, "sess_test_1", "workro/t1"))
        self.assertTrue((state_dir / "claude_sessions" / "sess_test_1.json").is_file())
        self.assertEqual(json.loads(spec_out.read_text(encoding="utf-8")), {"branch_out": "workro/t1"})

        rec = self.root / "cli_rec.json"
        cli = fake_cli.write_fake_claude_cli(self.root / "claude", record_path=rec, session_id="sid-9")
        proc = subprocess.run([str(cli)], capture_output=True, text=True, check=True)
        self.assertIn("sid-9", proc.stderr)
        self.assertIn("cwd", json.loads(rec.read_text(encoding="utf-8")))

        prompt_src, prompt_dst = self.root / "prompt.txt", self.root / "prompt_copy.txt"
        prompt_src.write_text("hello prompt\n", encoding="utf-8")
        cur = fake_cli.write_fake_cursor_dispatch(self.root / "cur.sh", agent_id="bc_t1", prompt_copy=prompt_dst)
        cur_out = subprocess.check_output([str(cur), "--task", "n1", "--prompt-file", str(prompt_src)], text=True)
        self.assertIn("agent=bc_t1 branch=workro/n1", cur_out)
        self.assertEqual(prompt_dst.read_text(encoding="utf-8"), "hello prompt\n")

        cap = fake_cli.write_fake_capacity_script(self.root / "cap.sh", codex_source="实测/local")
        self.assertIn("实测/local", subprocess.check_output([str(cap)], text=True))

        for tmpl in (
            fake_cli.make_stub_orca_template("r1"),
            fake_cli.make_stub_workro_template(use_ledger_api=True),
            fake_cli.make_stub_workro_template(use_ledger_api=True, secondary_family="fam-c"),
            fake_cli.make_real_e2e_orca_template(),
        ):
            code = tmpl.format(python="/usr/bin/python3", src_dir="/tmp/src", state_file="/tmp/s", log_file="/tmp/l")
            compile(code, "<template>", "exec")

    def test_fake_gh_merge_env_override_isolation(self) -> None:
        base_env = {
            **os.environ,
            "WORKRO_OPS_REPO": "org/repo",
            "FAKE_PR_HEAD": "a" * 40,
            "GH_HOST": "ghe.example",
            "FAKE_THREADS_RESOLVED": "no",
        }

        # Batch-merge default (support_env_overrides=False) must ignore FAKE_GH_ENV_LOG and FAKE_THREADS_RESOLVED.
        batch_calls = self.root / "batch_calls.jsonl"
        batch_env_log = self.root / "batch_env.jsonl"
        gh_batch = fake_cli.write_fake_gh_merge(
            self.root / "gh_batch", default_commits=[{"commit": {"message": "head1"}}],
        )
        batch_env = {**base_env, "FAKE_GH_CALLS": str(batch_calls), "FAKE_GH_ENV_LOG": str(batch_env_log)}
        batch_gql = json.loads(subprocess.check_output([str(gh_batch), "api", "graphql"], env=batch_env, text=True))
        self.assertTrue(batch_gql["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["isResolved"])
        self.assertFalse(batch_env_log.exists())

        # Single-merge opt-in (support_env_overrides=True) must honor FAKE_GH_ENV_LOG and FAKE_THREADS_RESOLVED.
        single_calls = self.root / "single_calls.jsonl"
        single_env_log = self.root / "single_env.jsonl"
        gh_single = fake_cli.write_fake_gh_merge(self.root / "gh_single", support_env_overrides=True)
        single_env = {**base_env, "FAKE_GH_CALLS": str(single_calls), "FAKE_GH_ENV_LOG": str(single_env_log)}
        single_gql_no = json.loads(subprocess.check_output([str(gh_single), "api", "graphql"], env=single_env, text=True))
        self.assertFalse(single_gql_no["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["isResolved"])
        env_records = [json.loads(line) for line in single_env_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(env_records, [{"argv": ["api", "graphql"], "gh_host": "ghe.example"}])

        single_gql_yes = json.loads(subprocess.check_output(
            [str(gh_single), "api", "graphql"], env={**single_env, "FAKE_THREADS_RESOLVED": "yes"}, text=True,
        ))
        self.assertTrue(single_gql_yes["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["isResolved"])

    def test_stub_workro_template_secondary_review_family(self) -> None:
        for label, kwargs, expected_secondary in (
            ("default_fam_b", {}, "fam-b"),
            ("explicit_fam_c", {"secondary_family": "fam-c"}, "fam-c"),
        ):
            case_dir = self.root / label
            state_dir = case_dir / "state"
            ho_dir = state_dir / "stub-ho"
            ho_dir.mkdir(parents=True)
            inbox_dir = case_dir / "inbox"
            state_file = case_dir / "workro_state.json"
            log_file = case_dir / "workro.log"
            state_file.write_text(json.dumps({
                "inbox_dir": str(inbox_dir),
                "writer_wt": str(case_dir / "writer_wt"),
                "review_wt": str(case_dir / "review_wt"),
                "tip_sha": "b" * 40,
            }), encoding="utf-8")

            for nid, role in (("rev-pri", "primary"), ("rev-sec", "blind_secondary")):
                (ho_dir / f"{nid}.json").write_text(json.dumps({
                    "item_ref": nid,
                    "kind": "review",
                    "review_role": role,
                    "repo": "org/repo",
                    "base_sha": "a" * 40,
                    "risk_tier": "high",
                }), encoding="utf-8")

            stub = fake_cli.write_exec(
                case_dir / "workro",
                fake_cli.make_stub_workro_template(**kwargs).format(
                    python=sys.executable, src_dir=str(SRC_DIR), state_file=str(state_file), log_file=str(log_file),
                ),
            )
            pri_route = json.loads(subprocess.check_output([str(stub), "--state-dir", str(state_dir), "route", "rev-pri"], text=True))
            sec_route = json.loads(subprocess.check_output([str(stub), "--state-dir", str(state_dir), "route", "rev-sec"], text=True))
            self.assertEqual(pri_route["decision"]["family"], "fam-b")
            self.assertEqual(sec_route["decision"]["family"], expected_secondary)

            subprocess.check_output([str(stub), "--state-dir", str(state_dir), "dispatch", "rev-sec"], text=True)
            rep_file = case_dir / "rep.json"
            inbox_payload = json.loads((inbox_dir / "ctx_rev_sec.json").read_text(encoding="utf-8"))
            rep_file.write_text(json.dumps({"reportPath": inbox_payload["reportPath"]}), encoding="utf-8")
            subprocess.check_output(
                [str(stub), "--state-dir", str(state_dir), "report", "rev-sec", "--file", str(rep_file)], text=True,
            )
            ledger_events = [json.loads(line) for line in (state_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([ev["family"] for ev in ledger_events], [expected_secondary, expected_secondary])


if __name__ == "__main__":
    unittest.main()
