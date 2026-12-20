"""Offline Instabox job-wait responses and writer end proof."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import unittest

from tests import config_test_dir, test_keyless_entry, test_s9_vm_writer_e2e
from tests.test_keyless_entry import REPO_ROOT, _db_query
from tests.test_s9_vm_writer_shared import VM


FIXTURES = Path(__file__).parent / "fixtures" / "instabox_jobwait"
PROVIDER = REPO_ROOT / "vendor/legacy/scripts/vm/providers/instabox.sh"
JOB = "j0synth1"


def _fixture(name):
    return (FIXTURES / f"wait-{name}.json").read_text(encoding="utf-8")


class InstaboxJobWaitTests(unittest.TestCase):
    def setUp(self):
        temp = config_test_dir()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.entry = test_s9_vm_writer_e2e.VMWriterEndToEndTests._load_keyless_entry()
        # Exercise the vendored command with an isolated lease stub and an offline CLI.
        self.provider = self.root / "providers" / PROVIDER.name
        self.provider.parent.mkdir()
        shutil.copyfile(PROVIDER, self.provider)
        (self.root / "machines").mkdir()
        (self.root / "machines/m_synth").touch()
        (self.root / "lease.sh").write_text(
            'vm_state_dir() { printf "%s" "$TMPDIR"; }\n'
            'vm_acct_ok() { :; }\n'
            'vm_key_read() { :; }\n', encoding="utf-8",
        )
        self.cli = self.root / "wait-cli"
        self.cli.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$@" > "$TMPDIR/args"\n'
            'for arg do\n'
            '    if [ "$arg" = --json ]; then printf "%s" "$REPLY_JSON"; fi\n'
            'done\n'
            'exit "$REPLY_RC"\n', encoding="utf-8",
        )
        self.cli.chmod(0o700)

    def _wait(self, raw, rc):
        proc = subprocess.run(
            ["bash", str(self.provider), "job-wait", "m_synth", JOB, "7"],
            env={"PATH": os.defpath, "TMPDIR": str(self.root), "WORKRO_INSTABOX_BIN": str(self.cli),
                 "REPLY_JSON": raw, "REPLY_RC": str(rc)},
            capture_output=True, timeout=10,
        )
        self.assertEqual(proc.returncode, rc, proc.stderr)
        args = (self.root / "args").read_text(encoding="utf-8").splitlines()
        self.assertEqual(args.count("--json"), 1, args)
        args.remove("--json")
        self.assertEqual(args, ["jobs", "wait", "m_synth", JOB, "--timeout", "7s"])
        self.assertEqual(proc.stdout, raw.encode("utf-8"))
        doc = self.entry._decode_job_wait(proc.stdout, "instabox")
        return self.entry._classify_job_wait(proc.returncode, doc, JOB), doc

    def test_exited_with_matching_rc_proves_end(self):
        for name, rc in (("normal", 0), ("exit3", 3), ("killed", 143)):
            with self.subTest(name=name):
                state, doc = self._wait(_fixture(name), rc)
                self.assertEqual(state, "ended")
                self.assertEqual((doc["job_id"], doc["exit_code"]), (JOB, rc))
                self.assertIs(doc["oom_killed"], False)

    def test_running_with_rc_124_is_still_running(self):
        state, doc = self._wait(_fixture("running"), 124)
        self.assertEqual(state, "running")
        self.assertEqual(doc["job_id"], JOB)
        self.assertNotIn("exit_code", doc)

    def test_empty_or_contradictory_wait_is_an_error(self):
        normal = json.loads(_fixture("normal"))
        for raw, rc in (
            ("", 0),
            (json.dumps({"jobId": JOB, "status": "exited"}), 0),
            (json.dumps({"status": "exited", "exitCode": 0}), 0),
            (json.dumps(dict(normal, jobId="other")), 0),
            (json.dumps(dict(normal, status="unknown")), 0),
            (json.dumps(dict(normal, status="killed")), 0),
            (json.dumps(dict(normal, status="timeout")), 124),
            (json.dumps(dict(normal, exitCode=False)), 0),
            (json.dumps(dict(normal, exitCode=0.0)), 0),
            (json.dumps(dict(normal, exitCode="0")), 0),
            (_fixture("exit3"), 0),
            (_fixture("normal"), 3),
            (_fixture("normal"), 124),
            (_fixture("running"), 0),
            (json.dumps({"status": "running", "jobId": "other"}), 124),
        ):
            with self.subTest(raw=raw, rc=rc):
                self.assertEqual(self._wait(raw, rc)[0], "error")

    def test_engine_fields_and_aliases_must_agree_in_value_and_type(self):
        native = {"job_id": JOB, "status": "exited", "exit_code": 0, "oom_killed": False}
        both = {**native, **json.loads(_fixture("normal"))}
        for doc in (native, both):
            self.assertEqual(self._wait(json.dumps(doc), 0), ("ended", native))
        for change in ({"jobId": "other"}, {"exitCode": 3}, {"exitCode": False},
                       {"oomKilled": True}, {"oomKilled": 0}):
            with self.subTest(change=change):
                self.assertEqual(self._wait(json.dumps({**both, **change}), 0)[0], "error")


class WriterJobWaitTests(unittest.TestCase):
    def _wrap_provider(self, provider, command):
        local = provider.rename(provider.with_name("local-provider"))
        provider.write_text(
            '#!/bin/sh\n'
            f'local_provider={shlex.quote(str(local))}\n'
            f'{command}\n'
            'exec "$local_provider" "$@"\n', encoding="utf-8",
        )
        provider.chmod(0o700)

    def test_running_then_killed_needs_second_wait_for_confirmation(self):
        harness = test_keyless_entry.WriterJobProofTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        harness._set_cfg(
            job_start={"doc": {"jobId": JOB}},
            job_wait={"raw": _fixture("running"), "rc": 124},
            job_kill={"doc": {"status": "killed", "job_id": JOB}},
        )
        # Switch responses on job-kill, independently of timing or the poll interval.
        after_kill = harness.root / "after-kill.json"
        after_kill.write_text(json.dumps({
            **harness.cfg, "job_wait": {"raw": _fixture("killed"), "rc": 143},
        }), encoding="utf-8")
        self._wrap_provider(harness.provider, (
            'if [ "$2" = job-kill ]; then\n'
            f'    mv {shlex.quote(str(after_kill))} {shlex.quote(str(harness.cfg_path))} || exit 1\n'
            'fi'
        ))
        _, tarball, _ = harness._build_synthetic_repo()
        rc, doc = harness._run(harness._acquire_handle(), tarball, "true", "10")
        self.assertEqual((rc, doc["status"], doc["ambiguous"]), (0, "timeout", False), doc)
        self.assertEqual(harness._provider_actions()[-4:], ["job-wait", "job-kill", "job-wait", "exec-json"])
        self.assertEqual(harness._claims(), [])

    def test_real_cli_shape_runs_suite_and_releases(self):
        harness = test_s9_vm_writer_e2e.VMWriterEndToEndTests()
        harness.setUp()
        self.addCleanup(harness.tearDown)
        # Let the original provider wait for the local writer and its exit sentinel.
        # Substitute only the harness's dynamic job ID in the CLI response.
        self._wrap_provider(harness.provider, (
            'if [ "$2" = job-wait ]; then\n'
            '    "$local_provider" "$@" >/dev/null || exit $?\n'
            f'    exec sed "s/{JOB}/$4/" {shlex.quote(str(FIXTURES / "wait-normal.json"))}\n'
            'fi'
        ))
        marker = harness.root / "suite-ran"
        result = harness._run(suite=f"grep 'return 42' src/app.py > {shlex.quote(str(marker))}")
        harness.assert_ok(VM, result)
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "return 42")
        self.assertEqual(harness.actions[-3:], ["job-wait", "exec-json", "delete"])
        for table in ("run_claim", "slot"):
            self.assertEqual(_db_query(harness.root / "vm", f"SELECT id FROM {table}"), [])
        harness._assert_clean()
