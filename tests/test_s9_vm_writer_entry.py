"""Tests for VM writer entry foundations (prompt packaging, model/effort allowlist,
>600s job-start/job-wait writer timeout, and stderr/stdout separation).

Synthetic fixtures only; no network calls, no real VMs, no credentials.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from workro import vm_adapter, vm_writer_cmd
from workro.lane_contract import Attempt

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_PATH = REPO_ROOT / "scripts" / "vm" / "keyless_entry.py"
SPEC_DOC_PATH = REPO_ROOT / "docs" / "specs" / "keyless-vm-entry.md"

_REQUIRED_SPEC_SENTENCE = (
    "the old repo vm-key-setup.sh models path always sets group/cc-work plus its members "
    "from the old roles file, so it must not be run against the legion-vm key; it would "
    "undo the two-id allowlist (codex/gpt-6.3-astra, codex/gpt-6.2-sol)."
)


def _load_keyless_entry():
    spec = importlib.util.spec_from_file_location("_workro_keyless_entry_s9vwc", str(SHIM_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git_env(home: str, tmp: str) -> dict:
    return {
        "PATH": os.environ.get("PATH") or os.defpath,
        "HOME": home,
        "TMPDIR": tmp,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LANG": "C",
        "LC_ALL": "C",
    }


def _git(repo: str, env: dict, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            repo,
            "-c",
            "user.name=workro-test",
            "-c",
            "user.email=workro-test.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class ModelAndEffortAllowlistTests(unittest.TestCase):
    def test_defaults_and_two_allowed_models_with_canonical_efforts(self) -> None:
        self.assertEqual(
            vm_writer_cmd.resolve_vm_writer_model_effort(),
            ("codex/gpt-6.3-astra", "high"),
        )
        for raw_model, expected in (
            ("gpt-6.3-astra", "codex/gpt-6.3-astra"),
            ("codex/gpt-6.3-astra", "codex/gpt-6.3-astra"),
            ("gpt-6.2-sol", "codex/gpt-6.2-sol"),
            ("codex/gpt-6.2-sol", "codex/gpt-6.2-sol"),
        ):
            for effort in ("low", "medium", "high", "xhigh"):
                with self.subTest(model=raw_model, effort=effort):
                    self.assertEqual(
                        vm_writer_cmd.resolve_vm_writer_model_effort(raw_model, effort),
                        (expected, effort),
                    )

    def test_disallowed_models_and_non_canonical_efforts_rejected(self) -> None:
        for bad_model in (
            "",
            "   ",
            "gpt-5.4",
            "codex/gpt-5.4",
            "gpt-6.2-astra",
            "codex/gpt-6.2-astra",
            "claude-fable-5-2",
            "gemini-4-neon",
            "group/cc-work",
            "gw/codex/gpt-6.3-astra",
            "CODEX/GPT-6.3-ASTRA",
            "gpt-6.3-astra\n",
            123,
        ):
            with self.subTest(bad_model=bad_model):
                with self.assertRaisesRegex(ValueError, "unsupported_vm_writer_model"):
                    vm_writer_cmd.resolve_vm_writer_model_effort(bad_model, "high")  # type: ignore[arg-type]

        for bad_effort in ("", "   ", "max", "none", "minimal", "HIGH", "high\n", 1, True):
            with self.subTest(bad_effort=bad_effort):
                with self.assertRaisesRegex(ValueError, "invalid_vm_writer_effort"):
                    vm_writer_cmd.resolve_vm_writer_model_effort("codex/gpt-6.3-astra", bad_effort)  # type: ignore[arg-type]


class PromptTarballAndExtractionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-s9vwc-tar-")
        self.root = os.path.realpath(self._td.name)
        self.home = os.path.join(self.root, "home")
        self.tmp = os.path.join(self.root, "tmp")
        self.repo = os.path.join(self.root, "repo")
        self.out_dir = os.path.join(self.root, "out")
        for d in (self.home, self.tmp, self.repo, self.out_dir):
            os.makedirs(d, mode=0o700)
        self.env = _git_env(self.home, self.tmp)
        _git(self.repo, self.env, "init", "-q")
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        Path(self.repo, "src", "app.py").write_text("def answer():\n    return 41\n", encoding="utf-8")
        _git(self.repo, self.env, "add", "-A")
        _git(self.repo, self.env, "commit", "-q", "-m", "base")
        self.base_sha = _git(self.repo, self.env, "rev-parse", "HEAD")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_prompt_text_is_packaged_as_0600_member_and_absent_when_omitted(self) -> None:
        plain_tar = os.path.join(self.out_dir, "plain.tar.gz")
        self.assertTrue(vm_writer_cmd.build_vm_writer_tarball(self.repo, self.base_sha, plain_tar))
        with tarfile.open(plain_tar, "r:gz") as tf:
            self.assertNotIn(vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER, tf.getnames())

        prompt_body = "Synthetic task prompt: update src/app.py to return 42.\n"
        prompt_tar = os.path.join(self.out_dir, "with-prompt.tar.gz")
        self.assertTrue(
            vm_writer_cmd.build_vm_writer_tarball(
                self.repo, self.base_sha, prompt_tar, prompt_text=prompt_body,
            )
        )
        with tarfile.open(prompt_tar, "r:gz") as tf:
            member = tf.getmember(vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER)
            self.assertTrue(member.isreg())
            self.assertEqual(member.mode, 0o600)
            extracted = tf.extractfile(member)
            assert extracted is not None
            self.assertEqual(extracted.read().decode("utf-8"), prompt_body)

    def test_invalid_prompt_and_member_collision_fail_closed(self) -> None:
        for bad_prompt in ("", "   ", "hello\x00world", 42, b"bytes"):
            dest = os.path.join(self.out_dir, f"bad-{abs(hash(str(bad_prompt)))}.tar.gz")
            with self.subTest(bad_prompt=bad_prompt):
                self.assertFalse(
                    vm_writer_cmd.build_vm_writer_tarball(
                        self.repo, self.base_sha, dest, prompt_text=bad_prompt,  # type: ignore[arg-type]
                    )
                )
                self.assertFalse(os.path.lexists(dest))

        # Collision with a committed repo file of the reserved prompt member name must fail closed.
        Path(self.repo, vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER).write_text("repo file\n", encoding="utf-8")
        _git(self.repo, self.env, "add", "-A")
        _git(self.repo, self.env, "commit", "-q", "-m", "collision")
        coll_sha = _git(self.repo, self.env, "rev-parse", "HEAD")
        coll_dest = os.path.join(self.out_dir, "collision.tar.gz")
        self.assertFalse(
            vm_writer_cmd.build_vm_writer_tarball(
                self.repo, coll_sha, coll_dest, prompt_text="Prompt body\n",
            )
        )
        self.assertFalse(os.path.lexists(coll_dest))

    def test_remote_setup_extracts_prompt_outside_work_tree(self) -> None:
        ke = _load_keyless_entry()
        prompt_body = "Synthetic prompt sentinel: PROMPT_OUTSIDE_WORK_12345\n"
        tar_path = os.path.join(self.out_dir, "run.tar.gz")
        self.assertTrue(
            vm_writer_cmd.build_vm_writer_tarball(
                self.repo, self.base_sha, tar_path, prompt_text=prompt_body,
            )
        )
        setup_env = dict(self.env, TMPDIR=self.tmp)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", ke._REMOTE_WRITER_SETUP_PY, tar_path],
            env=setup_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        remote_root = json.loads(proc.stdout)["root"]
        try:
            prompt_file = Path(remote_root, "prompt.md")
            self.assertTrue(prompt_file.is_file())
            self.assertEqual(prompt_file.read_text(encoding="utf-8"), prompt_body)
            self.assertEqual(os.stat(prompt_file).st_mode & 0o777, 0o600)
            # Prompt must not enter work/ or git history.
            self.assertFalse(Path(remote_root, "work", vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER).exists())
            self.assertFalse(Path(remote_root, "work", "prompt.md").exists())
            # Relative path from cwd=work resolves to the prompt file.
            self.assertEqual(
                os.path.realpath(os.path.join(remote_root, "work", vm_writer_cmd.WRITER_PROMPT_REL_PATH)),
                os.path.realpath(str(prompt_file)),
            )
        finally:
            if os.path.isdir(remote_root):
                import shutil
                shutil.rmtree(remote_root, ignore_errors=True)

        # Negative test: a directory named .workro-writer-prompt.md is rejected fail-closed.
        bad_tar = os.path.join(self.out_dir, "bad-dir-prompt.tar")
        with tarfile.open(bad_tar, "w") as tf:
            ti = tarfile.TarInfo(vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            tf.addfile(ti)
        bad_proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", ke._REMOTE_WRITER_SETUP_PY, bad_tar],
            env=setup_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_proc.returncode, 125)


class WriterTimeoutAndOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="workro-s9vwc-run-")
        self.root = os.path.realpath(self._td.name)
        self.home = os.path.join(self.root, "home")
        self.tmp = os.path.join(self.root, "tmp")
        self.repo = os.path.join(self.root, "repo")
        self.bare = os.path.join(self.root, "origin.git")
        for d in (self.home, self.tmp, self.repo):
            os.makedirs(d, mode=0o700)
        self.env = _git_env(self.home, self.tmp)
        _git(self.repo, self.env, "init", "-q")
        os.makedirs(os.path.join(self.repo, "src"), exist_ok=True)
        os.makedirs(os.path.join(self.repo, "tools"), exist_ok=True)
        Path(self.repo, "src", "app.py").write_text("def answer():\n    return 41\n", encoding="utf-8")
        Path(self.repo, "tools", "stub_writer.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "prompt = Path('../prompt.md').read_text(encoding='utf-8')\n"
            "assert 'PROMPT_SECRET_SENTINEL_777' in prompt\n"
            "sys.stdout.write('writer noisy stdout line\\n')\n"
            "sys.stderr.write('writer noisy stderr line\\n')\n"
            "p = Path('src/app.py')\n"
            "p.write_text(p.read_text(encoding='utf-8').replace('return 41', 'return 42'), encoding='utf-8')\n",
            encoding="utf-8",
        )
        _git(self.repo, self.env, "add", "-A")
        _git(self.repo, self.env, "commit", "-q", "-m", "init")
        self.base_sha = _git(self.repo, self.env, "rev-parse", "HEAD")
        subprocess.run(
            ["git", "clone", "--bare", "-q", self.repo, self.bare],
            env=self.env,
            check=True,
        )

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_adapter_allows_gt_600s_only_for_writer_cmd_and_enforces_upper_bound(self) -> None:
        cfg_dir = Path(self.root, "cfg")
        cfg_dir.mkdir()
        calls_file = Path(self.root, "calls.jsonl")
        entry = Path(self.root, "fake-entry")
        entry.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"with open({str(calls_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "verb = sys.argv[1]\n"
            "if verb == 'acquire':\n"
            "    print(json.dumps({'status': 'leased', 'handle': 'h-long'}))\n"
            "elif verb == 'run':\n"
            "    print(json.dumps({'status': 'exited', 'exit_code': 0, 'stdout': json.dumps({'patch_b64': ''})}))\n"
            "elif verb == 'release':\n"
            "    print(json.dumps({'status': 'released'}))\n",
            encoding="utf-8",
        )
        entry.chmod(0o700)
        (cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")

        lease_adapter = vm_adapter.VMLeaseAdapter(config_dir=cfg_dir)
        lease = lease_adapter.acquire()
        self.assertEqual(lease.status, "leased")

        # Without --writer-cmd (or with empty/masqueraded --writer-cmd), >600s is still refused.
        for non_writer_args in (
            ["--tarball", "/tmp/a.tar", "--suite-cmd", "true"],
            ["--tarball", "/tmp/a.tar", "--suite-cmd", "--writer-cmd"],
            ["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "   "],
            ["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd="],
        ):
            with self.subTest(args=non_writer_args):
                with self.assertRaises(ValueError):
                    lease_adapter.run(lease, non_writer_args, suite_timeout=601)

        # With --writer-cmd, >600s up to MAX_TIMEOUT_S (3600) is accepted, >3600 still refused.
        with self.assertRaises(ValueError):
            lease_adapter.run(
                lease,
                ["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true"],
                suite_timeout=3601,
            )
        res = lease_adapter.run(
            lease,
            ["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true"],
            suite_timeout=1800,
        )
        self.assertEqual((res.status, res.exit_code), ("exited", 0))
        calls = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
        run_argv = next(c for c in calls if c[0] == "run")
        self.assertEqual(run_argv[run_argv.index("--timeout") + 1], "1800")
        lease_adapter.release(lease)

        # VMWriterAdapter forwards the full dispatch timeout (>600s) when --writer-cmd is present,
        # and keeps the 600s cap when --writer-cmd is absent.
        calls_file.unlink()
        writer = vm_adapter.VMWriterAdapter(lease_adapter=vm_adapter.VMLeaseAdapter(config_dir=cfg_dir))
        attempt_writer = Attempt("instabox-vm", "task-long", 1, self.base_sha, 1900.0, 100.0, "tok-long")
        writer.execute(
            attempt_writer,
            task={"task_text": "Edit", "verify_commands": []},
            branch_out="workro/task-long-a1",
            base_repo=self.repo,
            push_url=self.bare,
            extra_run_args=["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true"],
            now_fn=lambda: 100.0,
        )
        attempt_plain = Attempt("instabox-vm", "task-plain", 1, self.base_sha, 1900.0, 100.0, "tok-plain")
        writer.execute(
            attempt_plain,
            task={"task_text": "Edit", "verify_commands": []},
            branch_out="workro/task-plain-a1",
            base_repo=self.repo,
            push_url=self.bare,
            extra_run_args=["--tarball", "/tmp/a.tar", "--suite-cmd", "true"],
            now_fn=lambda: 100.0,
        )
        calls2 = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
        run_calls = [c for c in calls2 if c[0] == "run"]
        self.assertEqual(run_calls[0][run_calls[0].index("--timeout") + 1], "1800")
        self.assertEqual(run_calls[1][run_calls[1].index("--timeout") + 1], "600")

    def test_keyless_entry_budget_allows_gt_600s_only_in_writer_mode(self) -> None:
        ke = _load_keyless_entry()
        parser = ke._build_parser()

        plain = parser.parse_args(["run", "h-1", "--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--timeout", "601"])
        buf = io.BytesIO()
        with patch.object(sys, "stdout", type("_S", (), {"buffer": buf})()):
            budget, extra, err = ke._compute_operation_budget(plain)
        self.assertEqual((budget, extra, err), (None, None, 2))
        self.assertEqual(json.loads(buf.getvalue().decode("utf-8"))["error"], "invalid_timeout")

        writer_ok = parser.parse_args(
            ["run", "h-1", "--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true", "--timeout", "1800"]
        )
        self.assertEqual(ke._compute_operation_budget(writer_ok), (1800.0 + ke.EXEC_OVERHEAD_S, 1800, None))

        writer_over = parser.parse_args(
            ["run", "h-1", "--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true", "--timeout", "3601"]
        )
        buf2 = io.BytesIO()
        with patch.object(sys, "stdout", type("_S", (), {"buffer": buf2})()):
            budget2, extra2, err2 = ke._compute_operation_budget(writer_over)
        self.assertEqual((budget2, extra2, err2), (None, None, 2))
        self.assertEqual(json.loads(buf2.getvalue().decode("utf-8"))["error"], "invalid_timeout")

    def test_writer_runs_gt_600s_fake_clock_completes_with_stderr_verify_and_single_json_stdout(self) -> None:
        """A4 + A5 + prompt-file delivery: fake clock >600s completes, verify output on stderr,
        single JSON patch object on stdout, and bounded <=600s exec-json caps."""
        ke = _load_keyless_entry()
        prompt_text = "Synthetic prompt: PROMPT_SECRET_SENTINEL_777\nMake answer() return 42.\n"
        tar_path = os.path.join(self.root, "run.tar.gz")
        self.assertTrue(
            vm_writer_cmd.build_vm_writer_tarball(
                self.repo, self.base_sha, tar_path, prompt_text=prompt_text,
            )
        )

        def _run_with_timeout(suite_timeout: int):
            fake_clock = [1000.0]
            wait_calls = [0]
            recorded_argvs = []
            exec_timeouts = []
            writer_proc_holder = {}
            vm_tmp = os.path.join(self.root, f"vm-tmp-{suite_timeout}")
            os.makedirs(vm_tmp, mode=0o700, exist_ok=True)
            local_tar = os.path.join(self.root, f"pushed-{suite_timeout}.tar.gz")
            Path(local_tar).write_bytes(Path(tar_path).read_bytes())

            def fake_run_provider(argv, *, deadline, cap_s=None, max_stdout_bytes=0, extra_env=None, cwd=None, on_provider_spawn=None):
                recorded_argvs.append(list(argv))
                act = argv[2]
                run_env = dict(self.env, TMPDIR=vm_tmp)
                if act == "exec-json":
                    exec_timeouts.append(int(argv[4]))
                    wrapper = argv[5]
                    proc = subprocess.run(
                        ["sh", "-c", wrapper],
                        capture_output=True,
                        text=True,
                        env=run_env,
                        timeout=30,
                    )
                    out = json.dumps({
                        "status": "exited",
                        "exit_code": proc.returncode,
                        "stdout": proc.stdout,
                        "stderr": proc.stderr,
                        "duration_ms": 10,
                    }).encode("utf-8")
                    return 0, out, None
                if act == "job-start":
                    wrapper = argv[4]
                    # Run the real remote writer wrapper synchronously now; simulate 720s via job-wait fake clock.
                    proc = subprocess.run(
                        ["sh", "-c", wrapper],
                        capture_output=True,
                        text=True,
                        env=run_env,
                        timeout=30,
                    )
                    writer_proc_holder["rc"] = proc.returncode
                    return 0, json.dumps({"job_id": "job-long-1"}).encode("utf-8"), None
                if act == "job-wait":
                    wait_calls[0] += 1
                    wait_s = int(argv[5])
                    if writer_proc_holder.get("killed"):
                        return 0, json.dumps({"status": "killed", "signal": 15, "job_id": "job-long-1"}).encode("utf-8"), None
                    fake_clock[0] += float(wait_s)
                    # Writer completes after 720s of fake time (12 chunks of 60s).
                    if fake_clock[0] - 1000.0 >= 720.0:
                        return 0, json.dumps({"status": "exited", "exit_code": writer_proc_holder["rc"], "job_id": "job-long-1"}).encode("utf-8"), None
                    return 124, json.dumps({"status": "running", "job_id": "job-long-1"}).encode("utf-8"), None
                if act == "job-kill":
                    writer_proc_holder["killed"] = True
                    return 0, json.dumps({"status": "killed", "job_id": "job-long-1"}).encode("utf-8"), None
                raise AssertionError(f"unexpected provider action: {argv}")

            ns = ke._build_parser().parse_args([
                "run", "h-fake",
                "--tarball", local_tar,
                "--writer-cmd", f"{shlex.quote(sys.executable)} -I -B tools/stub_writer.py",
                "--suite-cmd", "echo 'VERIFY_STDOUT_SENTINEL'; echo 'VERIFY_STDERR_SENTINEL' >&2; grep -q 'return 42' src/app.py",
                "--timeout", str(suite_timeout),
            ])
            emitted = io.BytesIO()
            claim_cleared = [False]
            with patch.object(ke, "_run_provider", side_effect=fake_run_provider), \
                 patch.object(ke.time, "monotonic", side_effect=lambda: fake_clock[0]), \
                 patch.object(sys, "stdout", type("_S", (), {"buffer": emitted})()):
                rc = ke._run_writer_mode(
                    args=ns,
                    writer_cmd=ns.writer_cmd,
                    provider_cmd="/fake/provider",
                    pid="fakeprov",
                    vm_id="vm-1",
                    remote_tar=local_tar,
                    deadline=1000.0 + float(suite_timeout) + ke.EXEC_OVERHEAD_S,
                    suite_timeout=suite_timeout,
                    clear_run_claim=lambda: claim_cleared.__setitem__(0, True),
                    record_cooldown_and_clear_claim=lambda *a, **k: 3,
                )
            raw_out = emitted.getvalue().decode("utf-8")
            return rc, raw_out, recorded_argvs, exec_timeouts, wait_calls[0], claim_cleared[0]

        # Positive case: 1800s dispatch timeout -> 720s fake-time writer completes!
        rc, raw_out, argvs, exec_timeouts, waits, cleared = _run_with_timeout(1800)
        self.assertEqual(rc, 0, raw_out)
        self.assertTrue(cleared)
        self.assertEqual(waits, 12)
        # Setup and verify exec-json timeouts must stay capped at MAX_SUITE_TIMEOUT_S (600).
        self.assertEqual(len(exec_timeouts), 2)
        self.assertTrue(all(1 <= t <= vm_adapter.MAX_SUITE_TIMEOUT_S for t in exec_timeouts), exec_timeouts)
        # Prompt text never appears in any provider argv.
        for argv in argvs:
            for tok in argv:
                self.assertNotIn("PROMPT_SECRET_SENTINEL_777", tok)
        # Outer output is one JSON object; inner stdout is one JSON object with patch_b64; verify output is on stderr.
        outer_lines = [ln for ln in raw_out.splitlines() if ln.strip()]
        self.assertEqual(len(outer_lines), 1)
        doc = json.loads(outer_lines[0])
        self.assertEqual((doc["status"], doc["exit_code"]), ("exited", 0), doc)
        self.assertIn("VERIFY_STDOUT_SENTINEL", doc["stderr"])
        self.assertIn("VERIFY_STDERR_SENTINEL", doc["stderr"])
        self.assertIn("writer noisy stdout line", doc["stderr"])
        inner_lines = [ln for ln in doc["stdout"].splitlines() if ln.strip()]
        self.assertEqual(len(inner_lines), 1, doc["stdout"])
        patch_doc = json.loads(inner_lines[0])
        self.assertEqual(set(patch_doc.keys()), {"patch_b64"})
        patch_bytes = base64.b64decode(patch_doc["patch_b64"], validate=True)
        self.assertIn(b"-    return 41", patch_bytes)
        self.assertIn(b"+    return 42", patch_bytes)
        self.assertNotIn(b"prompt.md", patch_bytes)
        self.assertNotIn(b".workro-writer-prompt.md", patch_bytes)

        # Negative case: with a 600s cap, the same 720s fake-time writer times out and calls job-kill.
        rc_to, raw_to, argvs_to, _, _, cleared_to = _run_with_timeout(600)
        self.assertEqual(rc_to, 0, raw_to)
        self.assertTrue(cleared_to)
        doc_to = json.loads(raw_to)
        self.assertEqual(doc_to["status"], "timeout")
        self.assertTrue(doc_to["timed_out"])
        self.assertEqual(doc_to["stdout"], "")
        self.assertIn("job-kill", [a[2] for a in argvs_to])


class KeylessVmEntrySpecTests(unittest.TestCase):
    def test_spec_contains_required_allowlist_warning_verbatim(self) -> None:
        text = SPEC_DOC_PATH.read_text(encoding="utf-8")
        self.assertIn(_REQUIRED_SPEC_SENTENCE, text)


if __name__ == "__main__":
    unittest.main()
