"""Tests for VM writer entry foundations (prompt packaging, model/effort allowlist,
>600s job-start/job-wait writer timeout, and stderr/stdout separation).

Synthetic fixtures only; no network calls, no real VMs, no credentials.
"""

from __future__ import annotations

import base64
import dataclasses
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

from tests import test_s9_vm_writer_shared as shared
from workro import exec_local, remote_dispatch, vm_adapter, vm_writer_cmd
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
            ("codex/gpt-6.3-astra", "codex/gpt-6.3-astra"),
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
            "gpt-6.3-astra",
            "gpt-6.2-sol",
            " codex/gpt-6.3-astra",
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

    def test_tracked_file_named_like_the_prompt_member_stays_in_the_work_tree(self) -> None:
        ke = _load_keyless_entry()
        Path(self.repo, vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER).write_text("tracked synthetic file\n", encoding="utf-8")
        _git(self.repo, self.env, "add", "-A")
        _git(self.repo, self.env, "commit", "-q", "-m", "tracked prompt-named file")
        sha = _git(self.repo, self.env, "rev-parse", "HEAD")
        tar_path = os.path.join(self.out_dir, "plain-tracked.tar.gz")
        self.assertTrue(vm_writer_cmd.build_vm_writer_tarball(self.repo, sha, tar_path))
        with tarfile.open(tar_path, "r:gz") as tf:
            member = tf.getmember(vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER)
            self.assertNotIn(vm_writer_cmd.WRITER_PROMPT_PAX_KEY, member.pax_headers)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", ke._REMOTE_WRITER_SETUP_PY, tar_path],
            env=dict(self.env, TMPDIR=self.tmp), capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        remote_root = json.loads(proc.stdout)["root"]
        try:
            self.assertEqual(Path(remote_root, "work", vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER).read_text(encoding="utf-8"),
                             "tracked synthetic file\n")
            self.assertFalse(Path(remote_root, "prompt.md").exists())
        finally:
            import shutil
            shutil.rmtree(remote_root, ignore_errors=True)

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

        # Negative test: a directory carrying the prompt marker is rejected fail-closed.
        bad_tar = os.path.join(self.out_dir, "bad-dir-prompt.tar")
        with tarfile.open(bad_tar, "w", format=tarfile.PAX_FORMAT) as tf:
            ti = tarfile.TarInfo(vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            ti.pax_headers = {vm_writer_cmd.WRITER_PROMPT_PAX_KEY: "1"}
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

        # VMWriterAdapter forwards the whole remaining dispatch time (>600s) as the run timeout when
        # --writer-cmd is present (no run overhead carved out of the writer's deadline), and keeps the
        # 600s cap when --writer-cmd is absent.
        calls_file.unlink()
        writer = vm_adapter.VMWriterAdapter(lease_adapter=vm_adapter.VMLeaseAdapter(config_dir=cfg_dir))
        attempt_writer = Attempt("instabox-vm", "task-long", 1, self.base_sha, 1960.0, 100.0, "tok-long")
        writer.execute(
            attempt_writer,
            task={"task_text": "Edit", "verify_commands": []},
            branch_out="workro/task-long-a1",
            base_repo=self.repo,
            push_url=self.bare,
            extra_run_args=["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true"],
            now_fn=lambda: 100.0,
        )
        attempt_plain = Attempt("instabox-vm", "task-plain", 1, self.base_sha, 1960.0, 100.0, "tok-plain")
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
        self.assertEqual(run_calls[0][run_calls[0].index("--timeout") + 1], "1860")
        self.assertEqual(run_calls[1][run_calls[1].index("--timeout") + 1], "600")

        # A 650s dispatch: the writer run gets all 650s, so a writer needing 610s is not cut at 590s.
        calls_file.unlink()
        attempt_650 = Attempt("instabox-vm", "task-650", 1, self.base_sha, 750.0, 100.0, "tok-650")
        writer.execute(
            attempt_650,
            task={"task_text": "Edit", "verify_commands": []},
            branch_out="workro/task-650-a1",
            base_repo=self.repo,
            push_url=self.bare,
            extra_run_args=["--tarball", "/tmp/a.tar", "--suite-cmd", "true", "--writer-cmd", "true"],
            now_fn=lambda: 100.0,
        )
        calls3 = [json.loads(line) for line in calls_file.read_text(encoding="utf-8").splitlines()]
        run_650 = next(c for c in calls3 if c[0] == "run")
        self.assertEqual(run_650[run_650.index("--timeout") + 1], "650")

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

        def _run_with_timeout(suite_timeout: int, writer_s: float = 720.0):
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
                    # Writer completes after writer_s of fake time (720s: 12 chunks of 60s); a wait
                    # returns as soon as the writer exits, so the clock stops at its exit.
                    if fake_clock[0] + float(wait_s) - 1000.0 >= writer_s:
                        fake_clock[0] = 1000.0 + writer_s
                        return 0, json.dumps({"status": "exited", "exit_code": writer_proc_holder["rc"], "job_id": "job-long-1"}).encode("utf-8"), None
                    fake_clock[0] += float(wait_s)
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

        # A 650s dispatch timeout: a writer that needs 610s of fake time completes within it.
        rc_650, raw_650, argvs_650, _, _, _ = _run_with_timeout(650, writer_s=610.0)
        self.assertEqual(rc_650, 0, raw_650)
        doc_650 = json.loads(raw_650)
        self.assertEqual((doc_650["status"], doc_650["exit_code"]), ("exited", 0), doc_650)
        self.assertNotIn("job-kill", [a[2] for a in argvs_650])

        # Negative case: with a 600s cap, the same 720s fake-time writer times out and calls job-kill.
        rc_to, raw_to, argvs_to, _, _, cleared_to = _run_with_timeout(600)
        self.assertEqual(rc_to, 0, raw_to)
        self.assertTrue(cleared_to)
        doc_to = json.loads(raw_to)
        self.assertEqual(doc_to["status"], "timeout")
        self.assertTrue(doc_to["timed_out"])
        self.assertEqual(doc_to["stdout"], "")
        self.assertIn("job-kill", [a[2] for a in argvs_to])


class PiWriterArgvTests(unittest.TestCase):
    def test_exact_pi_argv_with_provider_model_effort_and_prompt_path(self) -> None:
        self.assertEqual(
            vm_writer_cmd.build_vm_writer_pi_argv("synthprov", "codex/gpt-6.2-sol", "medium"),
            [
                "pi", "-p", "--mode", "json", "--model", "synthprov/codex/gpt-6.2-sol", "--thinking", "medium",
                "--tools", "read,grep,find,ls,edit,write", "-nc", "-ns", "--no-extensions", "--no-mcp", "--no-session",
                "@../prompt.md", "按文件中的任务书完成，最后一条消息只写一行结果说明",
            ],
        )
        default_argv = vm_writer_cmd.build_vm_writer_pi_argv("synthprov")
        self.assertEqual(default_argv[5], "synthprov/codex/gpt-6.3-astra")
        self.assertEqual(default_argv[7], "high")
        cmd = vm_writer_cmd.build_vm_writer_pi_cmd("synthprov", "codex/gpt-6.3-astra", "xhigh")
        self.assertEqual(shlex.split(cmd), vm_writer_cmd.build_vm_writer_pi_argv("synthprov", "codex/gpt-6.3-astra", "xhigh"))

    def test_bad_provider_model_effort_or_prompt_path_refused(self) -> None:
        for bad in ("", " synthprov", "-x", "a b", "a/b", "../p", "p;rm", "p$(x)", None, 7, "x" * 65):
            with self.subTest(provider=bad):
                with self.assertRaisesRegex(ValueError, "invalid_vm_writer_provider"):
                    vm_writer_cmd.build_vm_writer_pi_argv(bad)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "unsupported_vm_writer_model"):
            vm_writer_cmd.build_vm_writer_pi_argv("synthprov", "codex/gpt-5.4", "high")
        with self.assertRaisesRegex(ValueError, "invalid_vm_writer_effort"):
            vm_writer_cmd.build_vm_writer_pi_argv("synthprov", "codex/gpt-6.3-astra", "max")
        for bad_path in ("", "-p", "a b", "../", "./x", "a//b", "x\n", "$(x)"):
            with self.subTest(prompt_path=bad_path):
                with self.assertRaisesRegex(ValueError, "invalid_vm_writer_prompt_path"):
                    vm_writer_cmd.build_vm_writer_pi_argv("synthprov", prompt_path=bad_path)


# ---------------------------------------------------------------------------------------------
# Dispatch-level writer entry: remote_dispatch -> VMWriterAdapter -> keyless_entry run.
# ---------------------------------------------------------------------------------------------

_PROMPT_SENTINEL = "PROMPT_SENTINEL_S9VWC_4417"
_ENTRY_SPEC = f"Bounded synthetic spec: make answer() return 42. {_PROMPT_SENTINEL}"

# The pi stub committed in the throwaway repo: like pi, it resolves the provider of --model from the
# models.json in its agent dir (PI_CODING_AGENT_DIR, else ~/.pi/agent), checks its own argv shape,
# reads the task from the prompt file named by @path, edits one file and prints the real git diff of
# the work tree (against the run's base repository, the sibling ../base.git).
_PI_STUB = """#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
agent_dir = os.environ.get("PI_CODING_AGENT_DIR") or os.path.join(os.path.expanduser("~"), ".pi", "agent")
try:
    providers = json.loads(Path(agent_dir, "models.json").read_text(encoding="utf-8"))["providers"]
except (OSError, ValueError, KeyError, TypeError):
    sys.stderr.write("pi stub: no pi configuration\\n"); sys.exit(6)
EXPECTED = ["-p", "--mode", "json", "--model", None, "--thinking", "high",
            "--tools", "read,grep,find,ls,edit,write", "-nc", "-ns", "--no-extensions", "--no-mcp", "--no-session"]
args = sys.argv[1:]
if len(args) != len(EXPECTED) + 2 or any(e is not None and a != e for a, e in zip(args, EXPECTED)):
    sys.stderr.write("pi stub: unexpected argv\\n"); sys.exit(3)
provider, _, model = args[4].partition("/")
if provider not in providers or model not in providers[provider].get("models", ()):
    sys.stderr.write("pi stub: model not in pi configuration\\n"); sys.exit(7)
prompt_ref, instruction = args[-2:]
if not prompt_ref.startswith("@") or instruction != "\\u6309\\u6587\\u4ef6\\u4e2d\\u7684\\u4efb\\u52a1\\u4e66\\u5b8c\\u6210\\uff0c\\u6700\\u540e\\u4e00\\u6761\\u6d88\\u606f\\u53ea\\u5199\\u4e00\\u884c\\u7ed3\\u679c\\u8bf4\\u660e":
    sys.stderr.write("pi stub: unexpected prompt reference\\n"); sys.exit(4)
prompt = Path(prompt_ref[1:]).read_text(encoding="utf-8")
if "PROMPT_SENTINEL_S9VWC_4417" not in prompt:
    sys.exit(5)
app = Path("src/app.py")
app.write_text(app.read_text(encoding="utf-8").replace("return 41", "return 42"), encoding="utf-8")
res = subprocess.run(["git", "--git-dir=../base.git", "--work-tree=.", "diff"],
                     stdin=subprocess.DEVNULL, capture_output=True, text=True)
if res.returncode != 0 or not res.stdout:
    sys.stderr.write("pi stub: git diff failed\\n"); sys.exit(8)
sys.stdout.write(json.dumps({"type": "result", "patch": res.stdout}) + "\\n")
"""

_CHECK_ANSWER = (
    "from pathlib import Path\n"
    "import sys\n"
    "print('VERIFY_OUT_SENTINEL')\n"
    "sys.exit(0 if 'return 42' in Path('src/app.py').read_text(encoding='utf-8') else 1)\n"
)

# Provider command in front of the local fake provider: the fake VM image has the committed pi
# stub on PATH (the work tree's tools/ directory); everything else is the fake provider unchanged.
_PROVIDER_FRONT = """#!{python}
import os, sys
real = {real!r}
argv = sys.argv[1:]
if len(argv) >= 2 and argv[1] == "job-start":
    # The fake VM user's normal home, where the VM image keeps the pi configuration.
    os.environ["HOME"] = {vm_home!r}
    os.environ.pop("PI_CODING_AGENT_DIR", None)
    needle = "PATH=/usr/local/bin:"
    if not any(needle in a for a in argv[2:]):
        sys.exit(97)
    argv = argv[:2] + [a.replace(needle, "PATH=tools:/usr/local/bin:") for a in argv[2:]]
os.execv(real, [real] + argv)
"""


class _EntryDispatchBase(shared.VMWriterSharedTestBase):
    def entry_record(self, **changes):
        return dataclasses.replace(self.record(shared.VM), spec_text=_ENTRY_SPEC, **changes)


class WriterDispatchRefusalTests(_EntryDispatchBase):
    """A3 and the lane image/provider gates: refused before any spec, claim or acquire (no lease)."""

    def test_a3_model_outside_allowlist_or_non_canonical_effort_refused_before_acquire(self) -> None:
        for changes, reason in (
            ({"model": "codex/gpt-5.4"}, "unsupported_vm_writer_model"),
            ({"model": "gpt-6.3-astra"}, "unsupported_vm_writer_model"),
            ({"model": "codex/gpt-6.2-astra"}, "unsupported_vm_writer_model"),
            ({"effort": "max"}, "invalid_vm_writer_effort"),
            ({"effort": "HIGH"}, "invalid_vm_writer_effort"),
        ):
            with self.subTest(changes=changes):
                ledger = self.new_ledger()
                res = self.run_lane(shared.VM, self.entry_record(**changes), ledger)
                self.assert_clean_reject(ledger, res, reason)
                self.assertNotIn("acquire", self.verbs())

    def test_a3_launch_model_outside_allowlist_refused_before_acquire(self) -> None:
        ledger = self.new_ledger()
        with patch.object(remote_dispatch, "_launch_model_err", return_value=None):
            res = self.run_lane(shared.VM, self.entry_record(launch_model="codex/gpt-5.4"), ledger)
        self.assert_clean_reject(ledger, res, "unsupported_vm_writer_model")

    def test_routed_second_model_and_effort_reach_the_writer_cmd(self) -> None:
        ledger = self.new_ledger()
        self.assert_ok(shared.VM, self.run_lane(shared.VM, self.entry_record(model="codex/gpt-6.2-sol", effort="medium"), ledger))
        argv = next(c for c in self.vm_calls() if c["argv"][0] == "run")["argv"]
        writer = shlex.split(argv[argv.index("--writer-cmd") + 1])
        self.assertEqual(writer[writer.index("--model") + 1], "synthprov/codex/gpt-6.2-sol")
        self.assertEqual(writer[writer.index("--thinking") + 1], "medium")

    def _with_vm_lane(self, **lane_changes) -> None:
        lane = dict(shared.VM_LANE)
        for key, value in lane_changes.items():
            if value is None:
                lane.pop(key, None)
            else:
                lane[key] = value
        (self.config_dir / "lanes.json").write_text(json.dumps(shared.vm_writer_lanes(lane)), encoding="utf-8")

    def test_lane_without_valid_image_refused_before_acquire(self) -> None:
        for image, reason in ((None, "missing_vm_image"), ("default", "invalid_vm_image"),
                              ("--image=x", "invalid_vm_image"), ("template:a b", "invalid_vm_image")):
            with self.subTest(image=image):
                self._with_vm_lane(image=image)
                ledger = self.new_ledger()
                self.assert_clean_reject(ledger, self.run_lane(shared.VM, self.entry_record(), ledger), reason)
        self._with_vm_lane(id="other-vm")
        ledger = self.new_ledger()
        self.assert_clean_reject(ledger, self.run_lane(shared.VM, self.entry_record(), ledger), "vm_writer_lane_not_configured")

    def test_image_from_lane_is_passed_to_acquire(self) -> None:
        ledger = self.new_ledger()
        self.assert_ok(shared.VM, self.run_lane(shared.VM, self.entry_record(), ledger))
        acquire = next(c for c in self.vm_calls() if c["argv"][0] == "acquire")["argv"]
        self.assertEqual(acquire[acquire.index("--image") + 1], shared.VM_IMAGE)

    def test_missing_or_invalid_pi_provider_refused_before_acquire(self) -> None:
        for provider, reason in ((None, "missing_vm_writer_provider"), ("", "invalid_vm_writer_provider"),
                                 ("a/b", "invalid_vm_writer_provider"), (["x"], "invalid_vm_writer_provider")):
            with self.subTest(provider=provider):
                cfg = json.loads((self.config_dir / "config.json").read_text(encoding="utf-8"))
                cfg.pop(remote_dispatch.VM_WRITER_PI_PROVIDER_KEY, None)
                if provider is not None:
                    cfg[remote_dispatch.VM_WRITER_PI_PROVIDER_KEY] = provider
                (self.config_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
                ledger = self.new_ledger()
                self.assert_clean_reject(ledger, self.run_lane(shared.VM, self.entry_record(), ledger), reason)

    def test_a4_dispatch_timeout_above_600_reaches_the_writer_run(self) -> None:
        ledger = self.new_ledger()
        self.assert_ok(shared.VM, self.run_lane(shared.VM, self.entry_record(), ledger, timeout_s=1800))
        argv = next(c for c in self.vm_calls() if c["argv"][0] == "run")["argv"]
        run_timeout = int(argv[argv.index("--timeout") + 1])
        self.assertGreater(run_timeout, vm_adapter.MAX_SUITE_TIMEOUT_S)
        self.assertLessEqual(run_timeout, 1800)


class WriterDispatchEndToEndTests(_EntryDispatchBase):
    """A1, A2, A5: the real keyless_entry against the local fake provider, through VMWriterAdapter
    and remote_dispatch. The fake provider runs the real remote wrappers locally on the pushed tarball."""

    def setUp(self) -> None:
        super().setUp()
        from tests import test_keyless_entry as tke
        tools = self.repo_dir / "tools"
        tools.mkdir(exist_ok=True)
        (tools / "pi").write_text(_PI_STUB, encoding="utf-8")
        (tools / "pi").chmod(0o755)
        (tools / "check_answer.py").write_text(_CHECK_ANSWER, encoding="utf-8")
        self.git(self.repo_dir, "add", "-A")
        self.git(self.repo_dir, "commit", "-q", "-m", "synthetic pi stub")
        self.base_sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        self.git(self.repo_dir, "push", "-q", self.bare.as_uri(), "HEAD:refs/heads/synthetic-base")
        # The entry's egress gate reads the repo's origin slug against the synthetic policy and list.
        self.git(self.repo_dir, "remote", "add", "origin", "https://example.invalid/example/repo.git")
        pcfg = tke._default_provider_cfg()
        pcfg["exec_json"] = {"run_wrapper_locally": True}
        fake, _cfg_path, self.p_state = tke._write_fake_provider(self.root, pcfg)
        front = self.root / "provider-front"
        vm_home = self.root / "vm-user-home"
        (vm_home / ".pi" / "agent").mkdir(parents=True, mode=0o700)
        (vm_home / ".pi" / "agent" / "models.json").write_text(json.dumps({"providers": {shared.PI_PROVIDER: {
            "models": sorted(vm_writer_cmd.VM_WRITER_ALLOWED_MODELS)}}}), encoding="utf-8")
        front.write_text(_PROVIDER_FRONT.format(python=sys.executable, real=str(fake), vm_home=str(vm_home)),
                         encoding="utf-8")
        front.chmod(0o700)
        cfg = json.loads((self.config_dir / "config.json").read_text(encoding="utf-8"))
        cfg.update({"vm_lease_entry": str(SHIM_PATH), "vm_provider_cmd": str(front)})
        (self.config_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        policy_file = self.root / "egress-policy.json"
        policy_file.write_text('{"example/repo":{"local_only":false}}', encoding="utf-8")
        cloud_file = self.root / "cloud.md"
        cloud_file.write_text("| example/repo | synthetic |\n", encoding="utf-8")
        home = self.root / "entry-home"
        home.mkdir(mode=0o700)
        env = {"VM_STATE": str(self.root / "vm-state"), "WORKRO_REPO_POLICY": str(policy_file),
               "WORKRO_CLOUD_LANE_FILE": str(cloud_file), "HOME": str(home)}
        env_patch = patch.dict(os.environ, env)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for var in ("WORKRO_VM_STATE_BASE", "WORKRO_INSTABOX_BIN", "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX"):
            os.environ.pop(var, None)
        self.addCleanup(self._kill_jobs)

    def _kill_jobs(self) -> None:
        for meta in (self.p_state / "jobs").glob("*.meta.json") if (self.p_state / "jobs").is_dir() else ():
            try:
                os.killpg(int(json.loads(meta.read_text(encoding="utf-8"))["pgid"]), 9)
            except (OSError, ValueError, KeyError):
                pass

    def provider_calls(self):
        path = self.p_state / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []

    def _spy_runs(self):
        captured = []
        real_run = vm_adapter.VMLeaseAdapter.run

        def spy(adapter, lease, args=(), **kwargs):
            res = real_run(adapter, lease, args, **kwargs)
            captured.append(res)
            return res

        return captured, patch.object(vm_adapter.VMLeaseAdapter, "run", spy)

    def test_a1_real_entry_writer_stub_edit_lands_on_the_pushed_branch(self) -> None:
        ledger = self.new_ledger()
        captured, spy = self._spy_runs()
        with spy:
            res = self.run_lane(shared.VM, self.entry_record(), ledger, timeout_s=900)
        self.assertEqual((res.status, res.submitted), ("completed", True), res)
        # The stub resolved its provider from the VM user's pi configuration and printed the real
        # git diff of its edit (its writer log reaches the run's stderr).
        self.assertEqual(len(captured), 1)
        stub_docs = [json.loads(line) for line in captured[0].stderr.splitlines()
                     if line.startswith('{"type": "result"')]
        self.assertEqual(len(stub_docs), 1, captured[0].stderr)
        self.assertIn("-    return 41\n+    return 42", stub_docs[0]["patch"])
        self.assertIn("a/src/app.py", stub_docs[0]["patch"])
        heads = subprocess.run(["git", "--git-dir", str(self.bare), "for-each-ref", "--format=%(refname:short)", "refs/heads/workro/"],
                               capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(len(heads), 1, heads)
        pushed = subprocess.run(["git", "--git-dir", str(self.bare), "show", f"{heads[0]}:src/app.py"],
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual(pushed, "def answer():\n    return 42\n")
        parent = subprocess.run(["git", "--git-dir", str(self.bare), "rev-parse", f"{heads[0]}^"],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(parent, self.base_sha)
        # The writer ran under job-start/job-wait, never as a plain exec-json suite run.
        actions = [c["argv"][1] for c in self.provider_calls() if len(c["argv"]) >= 2]
        self.assertIn("job-start", actions)
        self.assertIn("job-wait", actions)
        self.assertNotIn("job-kill", actions)

        # A2: the prompt text is in no argv the fake provider recorded; the writer-cmd value is paths
        # and the model/effort tokens only.
        for call in self.provider_calls():
            for tok in call["argv"]:
                self.assertNotIn(_PROMPT_SENTINEL, tok)
                self.assertNotIn("make answer() return 42", tok)
        job_start = next(c["argv"] for c in self.provider_calls() if len(c["argv"]) >= 2 and c["argv"][1] == "job-start")
        wrapper_argv = shlex.split(job_start[-1])
        writer_value = wrapper_argv[-1]
        self.assertEqual(shlex.split(writer_value), vm_writer_cmd.build_vm_writer_pi_argv("synthprov"))
        self.assertNotIn(_PROMPT_SENTINEL, writer_value)
        self.assertFalse(exec_local._contains_secret_shape(writer_value))

    def test_plain_tarball_keeps_a_tracked_prompt_named_file_in_the_work_tree(self) -> None:
        # Real entry and local fake provider, plain pinned tarball (no prompt): an ordinary tracked
        # file named like the prompt member is extracted into work/ as on the base entry.
        (self.repo_dir / vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER).write_text("tracked\n", encoding="utf-8")
        self.git(self.repo_dir, "add", "-A")
        self.git(self.repo_dir, "commit", "-q", "-m", "tracked prompt-named file")
        sha = self.git(self.repo_dir, "rev-parse", "HEAD")
        tar_path = self.root / "plain.tar.gz"
        self.assertTrue(vm_writer_cmd.build_vm_writer_tarball(str(self.repo_dir), sha, str(tar_path)))
        lease_adapter = vm_adapter.VMLeaseAdapter(config_dir=self.config_dir,
                                                  env=dict(os.environ, PROVIDER_REPO=str(self.repo_dir)),
                                                  env_allowlist=vm_adapter.KEYLESS_ENV_ALLOWLIST)
        lease = lease_adapter.acquire(["--task-id", "plain-tracked", "--max-turns", "4", "--image", shared.VM_IMAGE])
        self.assertEqual(lease.status, "leased", lease)
        try:
            run = lease_adapter.run(lease, ["--tarball", str(tar_path), "--writer-cmd", "true",
                                            "--suite-cmd", f"test -f {vm_writer_cmd.WRITER_PROMPT_TAR_MEMBER}"],
                                    suite_timeout=120)
        finally:
            lease_adapter.release(lease)
        self.assertEqual((run.status, run.exit_code), ("exited", 0), run)

    def test_a5_verify_output_on_stderr_and_stdout_is_one_patch_object(self) -> None:
        captured = []
        real_run = vm_adapter.VMLeaseAdapter.run

        def spy(adapter, lease, args=(), **kwargs):
            res = real_run(adapter, lease, args, **kwargs)
            captured.append(res)
            return res

        ledger = self.new_ledger()
        with patch.object(vm_adapter.VMLeaseAdapter, "run", spy):
            res = self.run_lane(shared.VM, self.entry_record(), ledger, timeout_s=900)
        self.assertEqual((res.status, res.submitted), ("completed", True), res)
        self.assertEqual(len(captured), 1)
        run = captured[0]
        self.assertEqual((run.status, run.exit_code), ("exited", 0), run)
        self.assertIn("VERIFY_OUT_SENTINEL", run.stderr)
        self.assertNotIn("VERIFY_OUT_SENTINEL", run.stdout)
        doc = json.loads(run.stdout)
        self.assertEqual(set(doc), {"patch_b64"})
        patch_bytes = base64.b64decode(doc["patch_b64"], validate=True)
        self.assertIn(b"+    return 42", patch_bytes)
        self.assertNotIn(b"prompt.md", patch_bytes)
        self.assertNotIn(_PROMPT_SENTINEL.encode("ascii"), patch_bytes)


class KeylessVmEntrySpecTests(unittest.TestCase):
    def test_spec_contains_required_allowlist_warning_verbatim(self) -> None:
        text = SPEC_DOC_PATH.read_text(encoding="utf-8")
        self.assertIn(_REQUIRED_SPEC_SENTENCE, text)


if __name__ == "__main__":
    unittest.main()
