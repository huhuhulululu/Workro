import base64
from contextlib import contextmanager, nullcontext
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from scripts.vm.keyless_entry import _REMOTE_VM_ACCEPT_SUITE
from tests import config_test_dir
from workro import keyallow, vm_adapter
from workro.policy import ConfigFileError
from workro.vm_adapter import (
    DEFAULT_LONG_RUNNING_RULES,
    KEYLESS_ENV_ALLOWLIST,
    MAX_ESTIMATED_MINUTES,
    MAX_OUTPUT_LIMIT,
    MAX_TIMEOUT_S,
    LeaseResult,
    RunResult,
    VMLeaseAdapter,
    is_long_running,
    load_lease_entry,
)

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "config"


class VMAcceptSuiteTests(unittest.TestCase):
    def test_reap_process_group_permission_error_retries_until_missing(self):
        reap_timeout_s = 5.0
        hard_stop = time.monotonic() + reap_timeout_s + 5.0

        class Proc:
            pid = 123

            def __init__(self):
                self.kills = 0

            def poll(self):
                return 0 if self.kills else None

            def kill(self):
                self.kills += 1

            def wait(self, timeout=None):
                if timeout is None:
                    raise AssertionError("wait must be bounded")
                return 0

        calls = []

        def killpg(pgid, sig):
            if time.monotonic() > hard_stop:
                raise AssertionError("reap loop did not stop")
            calls.append(sig)
            if sig == 0 or calls.count(signal.SIGKILL) < 4:
                raise PermissionError
            raise ProcessLookupError

        proc = Proc()
        started = time.monotonic()
        with patch.object(vm_adapter.os, "killpg", side_effect=killpg):
            vm_adapter._reap_process_group(proc, reap_timeout_s=reap_timeout_s)
        elapsed = time.monotonic() - started
        kill = signal.SIGKILL
        self.assertEqual(calls, [kill, 0, kill, 0, kill, 0, kill])
        self.assertEqual(proc.kills, 1)
        self.assertLess(elapsed, reap_timeout_s)

    def test_reap_process_group_permission_error_obeys_deadline(self):
        reap_timeout_s = 1.0
        hard_stop = time.monotonic() + reap_timeout_s + 5.0

        class Proc:
            pid = 123

            def poll(self):
                return None

            def kill(self):
                raise PermissionError

            def wait(self, timeout=None):
                if timeout is None or timeout > reap_timeout_s + 1.0:
                    raise AssertionError("wait must be bounded by the reap deadline")
                time.sleep(max(0.0, min(timeout, hard_stop - time.monotonic())))
                raise subprocess.TimeoutExpired("proc", timeout)

        def killpg(pgid, sig):
            if time.monotonic() > hard_stop:
                raise AssertionError("reap loop did not stop")
            raise PermissionError

        started = time.monotonic()
        with patch.object(vm_adapter.os, "killpg", side_effect=killpg):
            vm_adapter._reap_process_group(Proc(), reap_timeout_s=reap_timeout_s)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, reap_timeout_s)
        self.assertLess(elapsed, reap_timeout_s + 0.6)

    def test_program_fetches_only_the_exact_sha_and_refuses_checkout_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "git"
            fake.write_text('''#!/bin/sh
set -eu
test "$GIT_TERMINAL_PROMPT" = 0
test "$GIT_CONFIG_NOSYSTEM" = 1
test "$GIT_CONFIG_GLOBAL" = /dev/null
test "$GIT_ALLOW_PROTOCOL" = https
test "$2" = credential.helper=
test "$4" = http.followRedirects=false
shift 4
case "$1" in
  init) test "$3" = --template= ;;
  fetch) test "$6" = -- && test "$7" = https://github.com/example/repo.git && test "$8" = "$EXPECTED_SHA" ;;
  checkout) test "$3" = --detach && test "$4" = FETCH_HEAD ;;
  rev-parse) printf '%s\\n' "$FETCHED_SHA" ;;
  *) exit 2 ;;
esac
''')
            fake.chmod(0o700)
            sha = "a" * 40
            archive = vm_adapter.prepare_vm_accept(root, "example/repo", sha,
                ["test -z \"${SSH_AUTH_SOCK-}\" && printf 'first result\\n'", "printf 'second result\\n' >&2; exit 9"])
            with tarfile.open(archive) as tar:
                (root / "task.json").write_bytes(tar.extractfile("task.json").read())
            env = {"PATH": f"{tmp}{os.pathsep}{os.defpath}", "EXPECTED_SHA": sha, "FETCHED_SHA": sha}
            argv = [sys.executable, "-c", _REMOTE_VM_ACCEPT_SUITE]
            result = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, check=True)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["sha"], sha)
            self.assertEqual([(row["exit_code"], row["output_tail"].strip()) for row in receipt["results"]],
                             [(0, "first result"), (9, "second result")])
            (root / "repo").rmdir()
            mismatch = subprocess.run(argv, cwd=root, env=dict(env, FETCHED_SHA="b" * 40), capture_output=True, text=True)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertEqual(mismatch.stdout, "")
            self.assertIn("checkout SHA mismatch", mismatch.stderr)

    def test_archive_path_is_canonical_when_temp_dir_is_symlinked(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp, "real")
            real.mkdir()
            link = Path(tmp, "link")
            link.symlink_to(real, target_is_directory=True)
            archive = vm_adapter.prepare_vm_accept(str(link), "example/repo", "a" * 40, ["true"])
            self.assertEqual(archive, os.path.join(os.path.realpath(real), "task.tar"))
            self.assertEqual(os.path.realpath(archive), archive)

    def test_run_vm_accept_keeps_lease_reason_and_run_error(self):
        class Adapter:
            acquire_timeout = 30

            def __init__(self, lease, run=None):
                self.lease, self.result = lease, run

            def acquire(self, *_args, **_kwargs):
                return self.lease

            def run(self, *_args, **_kwargs):
                return self.result

            def release(self, *_args, **_kwargs):
                return vm_adapter.LeaseResult("released", handle="h")

        denied = Adapter(vm_adapter.LeaseResult("denied", reason="quota_closed"))
        run, reason, released, detail = vm_adapter.run_vm_accept(denied, "t", "a.tar", 600, lambda: None)
        self.assertEqual((run, reason, released, detail), (None, "denied", False, {"reason": "quota_closed"}))
        failed = Adapter(vm_adapter.LeaseResult("leased", handle="h"),
                         vm_adapter.RunResult("error", error="invalid_tarball\x00" + "e" * 2000))
        run, reason, released, detail = vm_adapter.run_vm_accept(failed, "t", "a.tar", 600, lambda: None)
        self.assertEqual((reason, released), ("vm_run_failed", True))
        self.assertTrue(detail["error"].startswith("invalid_tarball"))
        self.assertNotIn("\x00", detail["error"])
        self.assertLessEqual(len(detail["error"]), vm_adapter.VM_ACCEPT_DETAIL_MAX)
        self.assertNotIn("reason", detail)

    def test_archive_rejects_branch_refs_and_untrusted_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            for repo, sha in (("example/repo", "refs/pull/1/head"), ("example/repo", "a" * 39),
                              ("example/repo", "0" * 40), ("https://example.invalid/repo", "a" * 40)):
                with self.subTest(repo=repo, sha=sha), self.assertRaises(ValueError):
                    vm_adapter.prepare_vm_accept(tmp, repo, sha, ["true"])


def _synthetic_writer_value():
    return bytes(65 + (i * 7) % 26 for i in range(48))


def _write_writer_config(config_dir: Path, *, prefix="0123456789abcdef") -> Path:
    directory = Path(os.path.realpath(config_dir)) / "private"
    directory.mkdir(mode=0o700, exist_ok=True)
    key = directory / "value"
    key.write_bytes(_synthetic_writer_value() + b"\n")
    key.chmod(0o600)
    model = "synthetic-model"
    key.with_suffix(".models").write_text(model + "\n", encoding="utf-8")
    (config_dir / "vm-writer.json").write_text(json.dumps({
        "key_file": str(key), "gateway_base_url": "https://[::1]/test", "model": model,
        "claude_sha256_prefix": prefix, "claude_version": "fixture version 1",
        "image": "synthetic-writer",
    }), encoding="utf-8")
    return key


def _write_fake_entry(root: Path, responses, name: str = "fake-lease-entry", dump_env: bool = False):
    """Write a small executable POSIX sh fake lease entry and operator config."""
    state_dir = root / f"{name}-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    for idx, item in enumerate(responses, 1):
        rc = item[0]
        out = item[1] if len(item) > 1 else ""
        action = item[2] if len(item) > 2 else None
        (state_dir / f"rc_{idx}").write_text(f"{rc}\n", encoding="utf-8")
        out_bytes = out if isinstance(out, bytes) else out.encode("utf-8")
        (state_dir / f"out_{idx}").write_bytes(out_bytes)
        if action is not None:
            (state_dir / f"act_{idx}").write_text(f"{action}\n", encoding="utf-8")

    env_snippet = ""
    if dump_env:
        env_snippet = (
            'printf \'PATH=%s\\nSECRET=%s\\nALLOWED=%s\\n\' '
            '"${PATH:-}" "${WORKRO_TEST_SECRET:-}" "${WORKRO_TEST_ALLOWED:-}" '
            '> "$DIR/env_$n"\n'
        )

    entry = root / name
    script = (
        "#!/bin/sh\n"
        "set -eu\n"
        f'DIR="{state_dir}"\n'
        'line=""\n'
        'for a in "$@"; do\n'
        '  line="${line}[${a}]"\n'
        "done\n"
        'printf \'%s\\n\' "$line" >> "$DIR/calls.log"\n'
        "n=1\n"
        'if [ -f "$DIR/idx" ]; then read -r n < "$DIR/idx"; fi\n'
        'printf \'%s\\n\' "$((n + 1))" > "$DIR/idx"\n'
        f"{env_snippet}"
        'if [ -f "$DIR/act_$n" ]; then\n'
        '  read -r act < "$DIR/act_$n"\n'
        '  case "$act" in\n'
        '    hang) : > "$DIR/ready_$n"; exec sleep 60 ;;\n'
        '    sigterm) kill -TERM $$; exec sleep 60 ;;\n'
        '    flood) while true; do printf \'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\'; done ;;\n'
        "  esac\n"
        "fi\n"
        'if [ -s "$DIR/out_$n" ]; then cat "$DIR/out_$n"; fi\n'
        'if [ ! -f "$DIR/rc_$n" ]; then exit 99; fi\n'
        'read -r rc < "$DIR/rc_$n"\n'
        'exit "$rc"\n'
    )
    entry.write_text(script, encoding="utf-8")
    entry.chmod(0o755)

    cfg_dir = root / f"{name}-cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(
        json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8"
    )
    return cfg_dir, entry, state_dir


def _read_calls(state_dir: Path):
    calls_log = state_dir / "calls.log"
    if not calls_log.exists():
        return []
    return calls_log.read_text(encoding="utf-8").splitlines()


@contextmanager
def _deterministic_timeout(ready_path: Path):
    """Wait for a hanging fake entry to publish ready_path, then trigger select() timeout."""
    real_selector_cls = vm_adapter.selectors.DefaultSelector
    triggered = False

    class _TimeoutOnReadySelector:
        def __init__(self):
            self._inner = real_selector_cls()

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def register(self, fileobj, events, data=None):
            return self._inner.register(fileobj, events, data)

        def select(self, timeout=None):
            nonlocal triggered
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
                return self._inner.select(timeout)
            deadline = time.monotonic() + timeout
            while not ready_path.exists():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                events = self._inner.select(min(0.01, remaining))
                if events:
                    return events
            events = self._inner.select(0)
            if events:
                return events
            triggered = True
            return []

    with patch.object(vm_adapter.selectors, "DefaultSelector", _TimeoutOnReadySelector):
        yield
    if not triggered:
        raise AssertionError(f"deterministic timeout did not trigger for {ready_path}")


class LongRunningClassifierTests(unittest.TestCase):
    def test_explicit_rule_table_and_strict_int_sane_range(self):
        self.assertTrue(is_long_running({"kind": "ci_overflow"}))
        self.assertTrue(is_long_running({"estimated_minutes": 15}))
        self.assertTrue(is_long_running({"estimated_minutes": MAX_ESTIMATED_MINUTES}))
        self.assertFalse(is_long_running({"estimated_minutes": 14}))
        self.assertFalse(is_long_running({"estimated_minutes": 0}))

        custom = {"kinds": ("nightly_bench",), "min_minutes": 30}
        self.assertTrue(is_long_running({"kind": "nightly_bench"}, rules=custom))
        self.assertTrue(is_long_running({"estimated_minutes": 30}, rules=custom))
        self.assertFalse(is_long_running({"kind": "ci_overflow", "estimated_minutes": 20}, rules=custom))
        # Knock-out control: empty rule table turns matching tasks to False.
        self.assertFalse(is_long_running({"kind": "ci_overflow", "estimated_minutes": 60}, rules={}))
        self.assertIn("min_minutes", DEFAULT_LONG_RUNNING_RULES)

    def test_unknown_bool_float_and_huge_estimated_minutes_fail_closed_no_overflow(self):
        negatives = [
            {},
            {"kind": "unknown_kind"},
            {"kind": " ci_overflow "},
            {"kind": None, "estimated_minutes": None},
            {"estimated_minutes": "60"},
            {"estimated_minutes": True},
            {"estimated_minutes": False},
            {"estimated_minutes": 15.0},
            {"estimated_minutes": 30.5},
            {"estimated_minutes": float("nan")},
            {"estimated_minutes": float("inf")},
            {"estimated_minutes": -1},
            {"estimated_minutes": MAX_ESTIMATED_MINUTES + 1},
            {"estimated_minutes": 10**400},
            {"kind": "ci_overflow", "estimated_minutes": True},
            {"kind": "ci_overflow", "estimated_minutes": 10**400},
            {"kind": "ci_overflow", "estimated_minutes": -5},
            None,
            "ci_overflow",
        ]
        for task in negatives:
            with self.subTest(task=task):
                self.assertFalse(is_long_running(task))

        self.assertFalse(is_long_running({"kind": "ci"}, rules={"kinds": "ci_overflow"}))
        self.assertFalse(is_long_running({"estimated_minutes": 99}, rules={"min_minutes": True}))
        self.assertFalse(is_long_running({"estimated_minutes": 99}, rules={"min_minutes": 15.0}))
        self.assertFalse(is_long_running({"estimated_minutes": 99}, rules={"min_minutes": 0}))
        self.assertFalse(is_long_running({"estimated_minutes": 99}, rules={"min_minutes": 10**400}))
        self.assertFalse(is_long_running({"estimated_minutes": 99}, rules=None))


class OperatorConfigAndGatewayValidatorTests(unittest.TestCase):
    def test_entry_only_from_operator_config_no_direct_path_param(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, entry, _ = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "lease-1"})),
            ])
            with self.assertRaises(TypeError):
                VMLeaseAdapter(str(entry))
            with self.assertRaises(TypeError):
                VMLeaseAdapter(entry=str(entry))
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            self.assertEqual(adapter.entry, str(entry))

    def test_reuses_keyallow_strict_command_validator_and_blocks_unsafe_paths(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            marker = root / "ran.marker"
            real_script = root / "real-entry"
            real_script.write_text(f'#!/bin/sh\necho ran > "{marker}"\nexit 0\n', encoding="utf-8")
            real_script.chmod(0o755)

            # Missing config, checkout config, and symlinked config rejected
            empty_cfg = root / "empty-cfg"
            empty_cfg.mkdir()
            with self.assertRaises(ConfigFileError):
                load_lease_entry(config_dir=empty_cfg)
            with self.assertRaises(ConfigFileError):
                load_lease_entry(config_dir=EXAMPLES_DIR)

            target_cfg = root / "target.json"
            target_cfg.write_text(json.dumps({"vm_lease_entry": str(real_script)}), encoding="utf-8")
            sym_cfg = root / "sym-cfg"
            sym_cfg.mkdir()
            (sym_cfg / "config.json").symlink_to(target_cfg)
            with self.assertRaises(ConfigFileError):
                load_lease_entry(config_dir=sym_cfg)

            # Verify load_lease_entry directly calls workro.keyallow._is_strict_command
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(
                json.dumps({"vm_lease_entry": str(real_script)}), encoding="utf-8"
            )
            with patch("workro.vm_adapter._is_strict_command", wraps=keyallow._is_strict_command) as spy:
                self.assertEqual(load_lease_entry(config_dir=cfg_dir), str(real_script))
                spy.assert_called_once_with(str(real_script))

            sym_entry = root / "linked-entry"
            sym_entry.symlink_to(real_script)
            non_exec = root / "non-exec-entry"
            non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            non_exec.chmod(0o644)
            sub_dir = root / "sub"
            sub_dir.mkdir()

            fake_launchers = []
            for lname in ("ash", "busybox", "fish", "dash", "ksh", "mksh", "yash", "pwsh", "rbash",
                          "csh", "tcsh", "python3.11", "perl5.34", "ruby3.2", "node", "node20",
                          "osascript", "bash5.2"):
                lp = root / lname
                lp.write_text(f'#!/bin/sh\necho ran > "{marker}"\nexit 0\n', encoding="utf-8")
                lp.chmod(0o755)
                fake_launchers.append(str(lp))

            bad_entries = [
                None,
                "",
                "   ",
                "./fake-entry",
                "fake-entry",
                f"{sub_dir}/../real-entry",
                f"{real_script}\n",
                "/bin/sh",
                "/bin/bash",
                "/bin/zsh",
                "/usr/bin/env",
                "/usr/bin/python",
                "/usr/bin/python3",
                *fake_launchers,
                str(sym_entry),
                str(sub_dir),
                str(non_exec),
                str(root / "missing-entry"),
            ]
            for candidate in bad_entries:
                with self.subTest(candidate=candidate):
                    (cfg_dir / "config.json").write_text(
                        json.dumps({"vm_lease_entry": candidate}), encoding="utf-8"
                    )
                    with self.assertRaises(ValueError):
                        VMLeaseAdapter(env={"WORKRO_CONFIG_DIR": str(cfg_dir)})

            # Post-init tampering (replacing executable with symlink) refused before exec
            (cfg_dir / "config.json").write_text(
                json.dumps({"vm_lease_entry": str(real_script)}), encoding="utf-8"
            )
            adapter = VMLeaseAdapter(env={"WORKRO_CONFIG_DIR": str(cfg_dir)})
            other = root / "other-entry"
            other.write_text(f'#!/bin/sh\necho ran > "{marker}"\nexit 0\n', encoding="utf-8")
            other.chmod(0o755)
            real_script.unlink()
            real_script.symlink_to(other)
            with self.assertRaises(ValueError):
                adapter.acquire()

            self.assertFalse(marker.exists(), "invalid entry must never execute")

    def test_validates_timeout_args_and_passes_args_as_list(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, _, state_dir = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "lease-01"})),
                (0, json.dumps({"status": "released"})),
            ])
            for bad_timeout in (0, -1, True, float("nan"), float("inf"), 10**400, 3601, "5"):
                with self.subTest(timeout=bad_timeout):
                    with self.assertRaises(ValueError):
                        VMLeaseAdapter(config_dir=cfg_dir, timeout=bad_timeout)

            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            for bad_args in ("--task t1", ["ok", "bad\x00arg"], [123]):
                with self.subTest(bad_args=bad_args):
                    with self.assertRaises(ValueError):
                        adapter.acquire(args=bad_args)
            self.assertEqual(_read_calls(state_dir), [])

            lease = adapter.acquire(args=["--task", "t1; echo injected"])
            self.assertEqual(lease, LeaseResult("leased", handle="lease-01"))
            rel = adapter.release(lease, args=["--tag", "done now"])
            self.assertEqual(rel, LeaseResult("released", handle="lease-01"))
            self.assertEqual(_read_calls(state_dir), [
                "[acquire][--task][t1; echo injected]",
                "[release][lease-01][--tag][done now]",
            ])


class StatelessAndContradictionMappingTests(unittest.TestCase):
    def test_stateless_401_403_429_returns_cooling_down_and_defers_state_to_entry(self):
        for label, trigger in (
            ("http_401", (4, json.dumps({"http_status": 401}))),
            ("http_403", (4, json.dumps({"http_status": 403}))),
            ("http_429", (3, json.dumps({"http_status": 429}))),
            ("rc3_bare", (3, "")),
        ):
            with self.subTest(trigger=label), config_test_dir() as tmp:
                cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                    trigger,
                    (3, json.dumps({"status": "cooling_down"})),
                    (0, json.dumps({"status": "leased", "handle": "lease-recovered"})),
                ])
                adapter = VMLeaseAdapter(config_dir=cfg_dir)

                # On 401/403/429 return cooling_down and do nothing else
                r1 = adapter.acquire()
                self.assertEqual(r1.status, "cooling_down")
                self.assertIsNone(r1.handle)
                self.assertEqual(_read_calls(state_dir), ["[acquire]"])

                # Adapter is stateless: next call delegates to external entry (which owns cooldown)
                r2 = adapter.acquire()
                self.assertEqual(r2.status, "cooling_down")
                r3 = adapter.acquire()
                self.assertEqual(r3, LeaseResult("leased", handle="lease-recovered"))
                self.assertEqual(_read_calls(state_dir), ["[acquire]", "[acquire]", "[acquire]"])

                # A fresh instance sees identical external entry authority
                adapter2 = VMLeaseAdapter(config_dir=cfg_dir)
                self.assertFalse(hasattr(adapter2, "_cooling_down"))
                self.assertFalse(hasattr(adapter2, "_unknown_create"))

    def test_clean_denied_mapping(self):
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                (2, json.dumps({"status": "denied", "reason": "preflight"})),
                (2, ""),
                (4, json.dumps({"http_status": 422, "reason": "bad_spec"})),
                (4, json.dumps({"status": "denied", "http_status": 400})),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            for _ in range(4):
                res = adapter.acquire()
                self.assertEqual(res.status, "denied")
                self.assertIsNone(res.handle)
            self.assertEqual(len(_read_calls(state_dir)), 4)

    def test_contradictory_ambiguous_timeout_signal_unknown_rc_map_to_unknown_never_denied(self):
        cases = [
            # Codex P1 regression: rc=2 with leased + 201 must be unknown, NEVER denied
            ("rc2_leased_201", (2, json.dumps({"status": "leased", "http_status": 201, "handle": "lease-1"}))),
            ("rc2_with_http_422", (2, json.dumps({"http_status": 422}))),
            ("rc2_with_handle", (2, json.dumps({"handle": "lease-1"}))),
            ("rc4_leased_202", (4, json.dumps({"status": "leased", "http_status": 202, "handle": "lease-1"}))),
            ("rc4_with_503", (4, json.dumps({"http_status": 503}))),
            ("rc4_422_with_handle", (4, json.dumps({"http_status": 422, "handle": "lease-1"}))),
            ("rc4_401_with_handle", (4, json.dumps({"http_status": 401, "handle": "lease-1"}))),
            ("rc3_with_denied", (3, json.dumps({"status": "denied"}))),
            ("rc3_with_422", (3, json.dumps({"http_status": 422}))),
            ("rc0_with_denied", (0, json.dumps({"status": "denied"}))),
            ("rc0_with_cooling_down", (0, json.dumps({"status": "cooling_down"}))),
            ("rc0_with_429", (0, json.dumps({"http_status": 429}))),
            ("rc0_with_503", (0, json.dumps({"status": "leased", "handle": "lease-1", "http_status": 503}))),
            ("rc0_missing_handle", (0, "{}")),
            ("ambiguous_then_401", (4, json.dumps({"ambiguous": True, "http_status": 401}))),
            ("ambiguous_then_429", (3, json.dumps({"ambiguous": True, "http_status": 429}))),
            ("ambiguous_then_422", (4, json.dumps({"ambiguous": True, "http_status": 422}))),
            ("rc5_unknown", (5, json.dumps({"http_status": 503}))),
            ("unknown_rc_1", (1, json.dumps({"handle": "lease-1"}))),
            ("unknown_rc_7", (7, "")),
            ("invalid_json", (0, "{truncated")),
            ("duplicate_json_key", (0, '{"status":"unknown","status":"leased","handle":"lease-1"}')),
            ("invalid_utf8", (0, b"\xff\xfe")),
            ("bool_http_status", (0, json.dumps({"status": "leased", "handle": "lease-1", "http_status": True}))),
            ("str_ambiguous", (0, json.dumps({"status": "leased", "handle": "lease-1", "ambiguous": "no"}))),
            ("timeout", (0, json.dumps({"handle": "lease-1"}), "hang")),
            ("signal_sigterm", (0, "", "sigterm")),
        ]
        for label, resp in cases:
            with self.subTest(case=label), config_test_dir() as tmp:
                cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [resp])
                adapter = VMLeaseAdapter(config_dir=cfg_dir)
                ctx = _deterministic_timeout(state_dir / "ready_1") if label == "timeout" else nullcontext()
                with ctx:
                    res = adapter.acquire()
                self.assertEqual(res.status, "unknown")
                self.assertIsNone(res.handle)
                # Unknown result must NEVER trigger release
                self.assertEqual(adapter.release(res).status, "unknown")
                self.assertEqual(_read_calls(state_dir), ["[acquire]"])


class ReleaseGuardTests(unittest.TestCase):
    def test_release_only_for_definitively_leased_handle(self):
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                (0, json.dumps({"status": "released"})),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)

            # Raw string or invalid handle rejected without calling entry
            with self.assertRaises(ValueError):
                adapter.release("lease-1")
            with self.assertRaises(ValueError):
                adapter.release(LeaseResult("leased", handle=None))
            with self.assertRaises(ValueError):
                adapter.release(LeaseResult("leased", handle="--all"))

            # Non-leased results (unknown, denied, cooling_down, released) never call entry
            for non_leased in (
                LeaseResult("unknown"),
                LeaseResult("unknown", handle="lease-1"),
                LeaseResult("denied"),
                LeaseResult("cooling_down"),
                LeaseResult("released", handle="lease-1"),
            ):
                with self.subTest(non_leased=non_leased):
                    self.assertEqual(adapter.release(non_leased).status, "unknown")
            self.assertEqual(_read_calls(state_dir), [])

            # Definitively leased handle DOES call entry
            rel = adapter.release(LeaseResult("leased", handle="lease-1"))
            self.assertEqual(rel, LeaseResult("released", handle="lease-1"))
            self.assertEqual(_read_calls(state_dir), ["[release][lease-1]"])

    def test_second_release_with_same_object_from_new_adapter_instance_is_not_sent(self):
        first_outcomes = [
            ("rc5_unknown", (5, json.dumps({"http_status": 503})), "unknown"),
            ("ambiguous_401", (4, json.dumps({"ambiguous": True, "http_status": 401})), "unknown"),
            ("contradictory_rc2_released", (2, json.dumps({"status": "released", "http_status": 200})), "unknown"),
            ("handle_mismatch", (0, json.dumps({"status": "released", "handle": "other-lease"})), "unknown"),
            ("timeout", (0, json.dumps({"status": "released"}), "hang"), "unknown"),
            ("signal_sigterm", (0, "", "sigterm"), "unknown"),
            ("clean_released", (0, json.dumps({"status": "released"})), "released"),
            ("clean_denied", (4, json.dumps({"http_status": 422})), "denied"),
            ("clean_cooling_down", (3, json.dumps({"http_status": 429})), "cooling_down"),
        ]
        for label, resp, expected_first in first_outcomes:
            with self.subTest(case=label), config_test_dir() as tmp:
                cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                    (0, json.dumps({"status": "leased", "handle": "lease-77"})),
                    resp,
                    (0, json.dumps({"status": "released"})),
                ])
                adapter1 = VMLeaseAdapter(config_dir=cfg_dir)
                adapter2 = VMLeaseAdapter(config_dir=cfg_dir)
                self.assertFalse(hasattr(adapter1, "_unknown_releases"))

                lease = adapter1.acquire()
                self.assertEqual(lease, LeaseResult("leased", handle="lease-77"))

                ctx = _deterministic_timeout(state_dir / "ready_2") if label == "timeout" else nullcontext()
                with ctx:
                    r1 = adapter1.release(lease)
                self.assertEqual(r1.status, expected_first)

                # Reusing the same LeaseResult in a NEW adapter instance (or same instance) MUST NOT send release
                r2 = adapter2.release(lease)
                r3 = adapter1.release(lease)
                r4 = adapter2.release(r1)
                self.assertEqual(r2.status, "unknown")
                self.assertEqual(r3.status, "unknown")
                self.assertEqual(r4.status, "unknown")
                self.assertEqual(_read_calls(state_dir), [
                    "[acquire]",
                    "[release][lease-77]",
                ])

    def test_release_404_distinguishes_rc0_released_vs_rc4_denied(self):
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                (4, json.dumps({"http_status": 404})),
                (0, json.dumps({"status": "released", "http_status": 404})),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            l1 = LeaseResult("leased", handle="lease-404")
            l2 = LeaseResult("leased", handle="lease-404")
            self.assertEqual(adapter.release(l1).status, "denied")
            self.assertEqual(VMLeaseAdapter(config_dir=cfg_dir).release(l1).status, "unknown")
            self.assertEqual(adapter.release(l2).status, "released")
            self.assertEqual(_read_calls(state_dir), [
                "[release][lease-404]",
                "[release][lease-404]",
            ])

    def test_concurrent_release_on_same_object_invokes_entry_once(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            calls_log = root / "concurrent.calls"
            entry = root / "stateless-release-entry"
            entry.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                f'printf \'%s\\n\' "$*" >> "{calls_log}"\n'
                'printf \'%s\\n\' \'{"status":"released"}\'\n'
                "exit 0\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(
                json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8"
            )
            a1 = VMLeaseAdapter(config_dir=cfg_dir)
            a2 = VMLeaseAdapter(config_dir=cfg_dir)
            lease = LeaseResult("leased", handle="lease-race")
            barrier = threading.Barrier(2, timeout=30)
            results = []
            res_lock = threading.Lock()

            def worker(adapter):
                barrier.wait()
                res = adapter.release(lease)
                with res_lock:
                    results.append(res.status)

            t1 = threading.Thread(target=worker, args=(a1,))
            t2 = threading.Thread(target=worker, args=(a2,))
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())

            self.assertEqual(sorted(results), ["released", "unknown"])
            lines = calls_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["release lease-race"])


class SubprocessSandboxTests(unittest.TestCase):
    def test_minimal_env_strips_ambient_secrets_and_forwards_explicit_allowlist(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, _, state_dir = _write_fake_entry(
                root,
                [
                    (0, json.dumps({"status": "leased", "handle": "lease-e1"})),
                    (0, json.dumps({"status": "leased", "handle": "lease-e2"})),
                ],
                dump_env=True,
            )
            for bad_allow in ("WORKRO_TEST_ALLOWED", ["BAD=NAME"], [123]):
                with self.subTest(bad_allow=bad_allow):
                    with self.assertRaises(ValueError):
                        VMLeaseAdapter(config_dir=cfg_dir, env_allowlist=bad_allow)

            with patch.dict(
                os.environ,
                {"WORKRO_TEST_SECRET": "secret-val", "WORKRO_TEST_ALLOWED": "allow-val"},
                clear=False,
            ):
                # Default: only PATH, neither secret nor unallowlisted var passes
                a1 = VMLeaseAdapter(config_dir=cfg_dir)
                self.assertEqual(a1.acquire().status, "leased")
                env1 = dict(line.split("=", 1) for line in (state_dir / "env_1").read_text(encoding="utf-8").splitlines())
                self.assertTrue(env1["PATH"])
                self.assertEqual(env1["SECRET"], "")
                self.assertEqual(env1["ALLOWED"], "")

                # Explicit allowlist forwards only allowlisted var; secret stays stripped
                a2 = VMLeaseAdapter(config_dir=cfg_dir, env_allowlist=("WORKRO_TEST_ALLOWED",))
                self.assertEqual(a2.acquire().status, "leased")
                env2 = dict(line.split("=", 1) for line in (state_dir / "env_2").read_text(encoding="utf-8").splitlines())
                self.assertTrue(env2["PATH"])
                self.assertEqual(env2["SECRET"], "")
                self.assertEqual(env2["ALLOWED"], "allow-val")

    def test_captured_output_size_cap_allows_exact_and_rejects_overflow(self):
        exact_payload = json.dumps({"status": "leased", "handle": "lease-cap"})
        cap = len(exact_payload.encode("utf-8"))
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg_dir, _, _ = _write_fake_entry(root, [
                (0, exact_payload),
                (0, exact_payload + " "),  # cap + 1 bytes -> overflow -> unknown
                (0, "", "flood"),          # unbounded stream -> killed immediately -> unknown
            ])
            for bad_cap in (0, -1, True, 1.5, 10**400, 1048577):
                with self.subTest(bad_cap=bad_cap):
                    with self.assertRaises(ValueError):
                        VMLeaseAdapter(config_dir=cfg_dir, max_output_bytes=bad_cap)

            adapter = VMLeaseAdapter(config_dir=cfg_dir, max_output_bytes=cap)
            self.assertEqual(adapter.acquire(), LeaseResult("leased", handle="lease-cap"))
            self.assertEqual(adapter.acquire().status, "unknown")
            self.assertEqual(adapter.acquire().status, "unknown")

    def test_env_allowlist_rejects_ssh_and_legacy_key_vars(self):
        self.assertEqual(
            set(KEYLESS_ENV_ALLOWLIST),
            {"WORKRO_VM_STATE_BASE", "VM_STATE", "WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX",
             "WORKRO_REPO_POLICY", "WORKRO_CLOUD_LANE_FILE", "WORKRO_INSTABOX_BIN", "PROVIDER_REPO", "HOME"},
        )
        with config_test_dir() as tmp:
            cfg_dir, _, _ = _write_fake_entry(Path(tmp), [])
            for forbidden in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_AGENT_EXTRA", "WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
                with self.subTest(forbidden=forbidden):
                    with self.assertRaises(ValueError):
                        VMLeaseAdapter(config_dir=cfg_dir, env_allowlist=(forbidden,))

    def test_operator_config_vm_provider_cmd_validated_and_ambient_stripped(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            provider = root / "fake-provider"
            provider.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            provider.chmod(0o755)
            entry = root / "env-echo-entry"
            dump = root / "child.env"
            entry.write_text(
                "#!/bin/sh\n"
                f'printf \'PROVIDER_CMD=%s\\n\' "${{PROVIDER_CMD:-}}" > "{dump}"\n'
                'printf \'{"status":"leased","handle":"h-cfg"}\\n\'\n'
                "exit 0\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)

            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            # Without vm_provider_cmd in config.json, ambient PROVIDER_CMD is stripped under KEYLESS_ENV_ALLOWLIST.
            (cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")
            a_no_prov = VMLeaseAdapter(
                env={"WORKRO_CONFIG_DIR": str(cfg_dir), "PROVIDER_CMD": str(provider)},
                env_allowlist=KEYLESS_ENV_ALLOWLIST,
            )
            self.assertEqual(a_no_prov.acquire().status, "leased")
            self.assertEqual(dump.read_text(encoding="utf-8").strip(), "PROVIDER_CMD=")

            # With vm_provider_cmd in operator config.json, PROVIDER_CMD is injected from trusted config.
            (cfg_dir / "config.json").write_text(
                json.dumps({"vm_lease_entry": str(entry), "vm_provider_cmd": str(provider)}),
                encoding="utf-8",
            )
            a_with_prov = VMLeaseAdapter(
                env={"WORKRO_CONFIG_DIR": str(cfg_dir), "PROVIDER_CMD": "/untrusted/override"},
                env_allowlist=KEYLESS_ENV_ALLOWLIST,
            )
            self.assertEqual(a_with_prov.acquire().status, "leased")
            self.assertEqual(dump.read_text(encoding="utf-8").strip(), f"PROVIDER_CMD={provider}")

            # Invalid vm_provider_cmd (shell or symlink) rejected fail-closed.
            sym_prov = root / "sym-prov"
            sym_prov.symlink_to(provider)
            for bad_prov in ("/bin/sh", str(sym_prov), "relative/prov"):
                (cfg_dir / "config.json").write_text(
                    json.dumps({"vm_lease_entry": str(entry), "vm_provider_cmd": bad_prov}),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    VMLeaseAdapter(config_dir=cfg_dir)

            # Post-init tampering of vm_provider_cmd to symlink is refused before exec.
            (cfg_dir / "config.json").write_text(
                json.dumps({"vm_lease_entry": str(entry), "vm_provider_cmd": str(provider)}),
                encoding="utf-8",
            )
            a_tamper = VMLeaseAdapter(config_dir=cfg_dir)
            other = root / "other-prov"
            other.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            other.chmod(0o755)
            provider.unlink()
            provider.symlink_to(other)
            with self.assertRaises(ValueError):
                a_tamper.acquire()


class AdapterRunAndLegacyKeyGuardTests(unittest.TestCase):
    def test_adapter_run_result_mapping_timeout_and_env(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            big_stdout = "x" * (80 * 1024)  # > 64 KiB default cap, within 1 MiB run budget
            cfg_dir, _, state_dir = _write_fake_entry(
                root,
                [
                    (0, json.dumps({
                        "status": "exited", "exit_code": 0, "stdout": big_stdout,
                        "stderr": "", "duration_ms": 120,
                    })),
                    (0, json.dumps({
                        "status": "exited", "exit_code": 7, "stdout": "fail",
                        "stderr": "trace", "duration_ms": 55,
                    })),
                    (0, json.dumps({
                        "status": "timeout", "timed_out": True, "stdout": "partial",
                        "duration_ms": 120000,
                    })),
                    (0, json.dumps({
                        "status": "killed", "signal": 9, "oom_killed": True, "stdout": "",
                    })),
                    (4, json.dumps({
                        "status": "error", "error": "provider_channel_down", "http_status": 503,
                    })),
                ],
            )
            adapter = VMLeaseAdapter(
                config_dir=cfg_dir,
                timeout=30.0,
                env_allowlist=KEYLESS_ENV_ALLOWLIST,
            )
            lease = LeaseResult("leased", handle="lease-run-1")

            seen_timeouts = []
            real_run_capped = vm_adapter._run_capped_detail

            def spy_run_capped(argv, timeout, env, max_bytes):
                seen_timeouts.append((timeout, max_bytes))
                return real_run_capped(argv, timeout, env, max_bytes)

            with patch.object(vm_adapter, "_run_capped_detail", side_effect=spy_run_capped):
                r_ok = adapter.run(
                    lease, ["--tarball", "/tmp/a.tar", "--suite-cmd", "true"],
                    suite_timeout=120, run_overhead_s=60.0,
                )
                r_nz = adapter.run(
                    lease, ["--tarball", "/tmp/a.tar", "--suite-cmd", "false", "--timeout", "10"],
                    suite_timeout=10, run_overhead_s=3595.0,
                )
                r_to = adapter.run(lease, suite_timeout=120)
                r_kill = adapter.run(lease, suite_timeout=60)
                r_err = adapter.run(lease, suite_timeout=60)

            self.assertEqual(r_ok.status, "exited")
            self.assertEqual(r_ok.exit_code, 0)
            self.assertEqual(len(r_ok.stdout), 80 * 1024)
            self.assertEqual(r_ok.duration_ms, 120)
            self.assertFalse(r_ok.ambiguous)

            self.assertEqual(r_nz.status, "exited")
            self.assertEqual(r_nz.exit_code, 7)
            self.assertEqual(r_nz.stderr, "trace")

            self.assertEqual(r_to.status, "timeout")
            self.assertTrue(r_to.timed_out)

            self.assertEqual(r_kill.status, "killed")
            self.assertEqual(r_kill.signal, 9)
            self.assertTrue(r_kill.oom_killed)

            self.assertEqual(r_err.status, "error")
            self.assertEqual(r_err.error, "provider_channel_down")
            self.assertEqual(r_err.http_status, 503)

            # Outer timeout exceeds default 30s and caps at MAX_TIMEOUT_S; output budget defaults to MAX_OUTPUT_LIMIT.
            self.assertEqual(seen_timeouts[0], (180.0, MAX_OUTPUT_LIMIT))
            self.assertEqual(seen_timeouts[1], (MAX_TIMEOUT_S, MAX_OUTPUT_LIMIT))

            # run() did not consume lease, and forwarded --timeout without duplication.
            self.assertFalse(lease._consumed)
            calls = _read_calls(state_dir)
            self.assertEqual(calls[0], "[run][lease-run-1][--tarball][/tmp/a.tar][--suite-cmd][true][--timeout][120]")
            self.assertEqual(calls[1], "[run][lease-run-1][--tarball][/tmp/a.tar][--suite-cmd][false][--timeout][10]")

    def test_run_rejects_invalid_timeout_no_clamping_and_conflicting_args(self):
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                (0, json.dumps({"status": "exited", "exit_code": 0})),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            lease = LeaseResult("leased", handle="lease-to")

            for bad_timeout in (0, -1, 601, 1000, True, False, 60.0, 12.5, "60", None, 10**400):
                with self.subTest(bad_timeout=bad_timeout):
                    with self.assertRaises(ValueError):
                        adapter.run(lease, suite_timeout=bad_timeout)

            for bad_overhead in (-1, -0.1, True, float("nan"), float("inf"), 3601, "10"):
                with self.subTest(bad_overhead=bad_overhead):
                    with self.assertRaises(ValueError):
                        adapter.run(lease, suite_timeout=60, run_overhead_s=bad_overhead)

            for bad_cap in (0, -1, True, 1.5, MAX_OUTPUT_LIMIT + 1):
                with self.subTest(bad_cap=bad_cap):
                    with self.assertRaises(ValueError):
                        adapter.run(lease, suite_timeout=60, max_output_bytes=bad_cap)

            for bad_args in (
                ["--timeout", "61"],
                ["--timeout=61"],
                ["--timeout"],
                "not-a-list",
                ["--cmd", "bad\x00val"],
            ):
                with self.subTest(bad_args=bad_args):
                    with self.assertRaises(ValueError):
                        adapter.run(lease, bad_args, suite_timeout=60)

            self.assertEqual(_read_calls(state_dir), [])

    def test_run_requires_unconsumed_leased_handle(self):
        with config_test_dir() as tmp:
            cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                (0, json.dumps({"status": "released"})),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)

            with self.assertRaises(ValueError):
                adapter.run("lease-1", suite_timeout=30)
            with self.assertRaises(ValueError):
                adapter.run(LeaseResult("leased", handle="--bad"), suite_timeout=30)

            for non_leased in (
                LeaseResult("unknown"),
                LeaseResult("denied"),
                LeaseResult("cooling_down"),
                LeaseResult("released", handle="lease-1"),
            ):
                with self.subTest(non_leased=non_leased):
                    res = adapter.run(non_leased, suite_timeout=30)
                    self.assertEqual(res.status, "error")
                    self.assertEqual(res.error, "not_definitively_leased")
            self.assertEqual(_read_calls(state_dir), [])

            lease = LeaseResult("leased", handle="lease-once")
            self.assertEqual(adapter.release(lease).status, "released")
            after_rel = adapter.run(lease, suite_timeout=30)
            self.assertEqual(after_rel.status, "error")
            self.assertEqual(after_rel.error, "lease_already_consumed")
            self.assertEqual(_read_calls(state_dir), ["[release][lease-once]"])

    def test_run_fail_closed_on_malformed_contradictory_overflow_and_outer_timeout(self):
        cases = [
            ("empty_stdout", (0, ""), "malformed_run_output"),
            ("invalid_json", (0, "{broken"), "malformed_run_output"),
            ("duplicate_key", (0, '{"status":"error","status":"exited","exit_code":0}'), "malformed_run_output"),
            ("invalid_utf8", (0, b"\xff\xfe"), "malformed_run_output"),
            ("lease_status_not_run", (0, json.dumps({"status": "leased", "handle": "h1"})), "malformed_run_output"),
            ("bool_exit_code", (0, json.dumps({"status": "exited", "exit_code": True})), "malformed_run_output"),
            ("neg_duration", (0, json.dumps({"status": "exited", "exit_code": 0, "duration_ms": -1})), "malformed_run_output"),
            ("exited_missing_code", (0, json.dumps({"status": "exited"})), "contradictory_exited_result"),
            ("exited_with_timed_out", (0, json.dumps({"status": "exited", "exit_code": 0, "timed_out": True})), "contradictory_exited_result"),
            ("exited_with_http_500", (0, json.dumps({"status": "exited", "exit_code": 0, "http_status": 500})), "contradictory_exited_result"),
            ("timeout_with_false", (0, json.dumps({"status": "timeout", "timed_out": False})), "contradictory_timeout_result"),
            ("ambiguous_exited", (0, json.dumps({"status": "exited", "exit_code": 0, "ambiguous": True})), "ambiguous_run_result"),
            ("rc2_claiming_exited", (2, json.dumps({"status": "exited", "exit_code": 0})), "contradictory_run_rc_2"),
            ("rc3_claiming_exited", (3, json.dumps({"status": "exited", "exit_code": 0})), "contradictory_run_rc_3"),
            ("rc4_claiming_exited", (4, json.dumps({"status": "exited", "exit_code": 0})), "contradictory_run_rc_4"),
            ("unexpected_rc_5", (5, json.dumps({"status": "exited", "exit_code": 0})), "unexpected_rc_5"),
            ("unexpected_rc_1", (1, ""), "unexpected_rc_1"),
            ("signal_sigterm", (0, "", "sigterm"), "unexpected_rc_-15"),
            ("outer_timeout", (0, "", "hang"), "outer_timeout"),
            ("output_flood", (0, "", "flood"), "output_overflow"),
        ]
        for label, resp, expected_err in cases:
            with self.subTest(case=label), config_test_dir() as tmp:
                cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [resp])
                adapter = VMLeaseAdapter(config_dir=cfg_dir)
                lease = LeaseResult("leased", handle="lease-fc")
                ctx = _deterministic_timeout(state_dir / "ready_1") if label == "outer_timeout" else nullcontext()
                with ctx:
                    res = adapter.run(lease, suite_timeout=30, max_output_bytes=4096)
                self.assertEqual(res.status, "error")
                self.assertTrue(res.ambiguous)
                self.assertEqual(res.error, expected_err)
                if label == "outer_timeout":
                    self.assertTrue(res.timed_out)
                if label == "output_flood":
                    self.assertTrue(res.truncated)

    def test_run_exact_1mib_cap_passes_and_1mib_plus_1_overflows(self):
        prefix = '{"status":"exited","exit_code":0,"stdout":"'
        suffix = '"}'
        exact_fill = MAX_OUTPUT_LIMIT - len(prefix) - len(suffix)
        exact_1mib = prefix + ("a" * exact_fill) + suffix
        self.assertEqual(len(exact_1mib.encode("utf-8")), MAX_OUTPUT_LIMIT)

        with config_test_dir() as tmp:
            cfg_dir, _, _ = _write_fake_entry(Path(tmp), [
                (0, exact_1mib),
                (0, exact_1mib + " "),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            lease = LeaseResult("leased", handle="lease-1mib")
            r_exact = adapter.run(lease, suite_timeout=60)
            self.assertEqual(r_exact.status, "exited")
            self.assertEqual(r_exact.exit_code, 0)
            self.assertEqual(len(r_exact.stdout), exact_fill)

            r_over = adapter.run(lease, suite_timeout=60)
            self.assertEqual(r_over.status, "error")
            self.assertTrue(r_over.truncated)
            self.assertEqual(r_over.error, "output_overflow")

    def test_legacy_ssh_key_guard_refuses_acquire_and_run_with_zero_child_calls(self):
        for var_name in ("WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
            for val in ("/tmp/legacy-id", ""):
                with self.subTest(var=var_name, val=val), config_test_dir() as tmp:
                    cfg_dir, _, state_dir = _write_fake_entry(Path(tmp), [
                        (0, json.dumps({"status": "leased", "handle": "lease-never"})),
                    ])
                    # Explicit env containing legacy key var (recorded in __init__ before _build_env).
                    adapter = VMLeaseAdapter(
                        env={"WORKRO_CONFIG_DIR": str(cfg_dir), var_name: val},
                    )
                    acq = adapter.acquire()
                    self.assertEqual(acq, LeaseResult("denied", reason="legacy_ssh_key_forbidden"))
                    run_res = adapter.run(LeaseResult("leased", handle="lease-x"), suite_timeout=30)
                    self.assertEqual(run_res, RunResult(status="error", error="legacy_ssh_key_forbidden"))
                    self.assertEqual(_read_calls(state_dir), [])

                    # Implicit env (env=None): recorded from os.environ in __init__ AND re-checked on call.
                    with patch.dict(os.environ, {var_name: val}, clear=False):
                        a_init = VMLeaseAdapter(config_dir=cfg_dir)
                    # Even after removing from os.environ, __init__ recorded it.
                    self.assertEqual(a_init.acquire(), LeaseResult("denied", reason="legacy_ssh_key_forbidden"))
                    self.assertEqual(
                        a_init.run(LeaseResult("leased", handle="lease-x"), suite_timeout=30),
                        RunResult(status="error", error="legacy_ssh_key_forbidden"),
                    )

                    # Clean at __init__ (env=None), then poisoned in os.environ before call.
                    a_late = VMLeaseAdapter(config_dir=cfg_dir)
                    with patch.dict(os.environ, {var_name: val}, clear=False):
                        self.assertEqual(a_late.acquire(), LeaseResult("denied", reason="legacy_ssh_key_forbidden"))
                        self.assertEqual(
                            a_late.run(LeaseResult("leased", handle="lease-x"), suite_timeout=30),
                            RunResult(status="error", error="legacy_ssh_key_forbidden"),
                        )
                    self.assertEqual(_read_calls(state_dir), [])

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_f5_timeout_and_cancel_kill_and_reap_grandchild_delete_helper(self):
        # F5 regression: adapter timeout, cancel, and detached-helper release paths must start
        # subprocesses in their own session/process group, kill the whole group, wait/reap it,
        # and never report teardown complete while a delete helper is still running.
        def _lock_is_free(lock_path: Path) -> bool:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                fcntl.flock(fd, fcntl.LOCK_UN)
                return True
            finally:
                os.close(fd)

        def _pid_alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                return True

        helper_code = (
            "import fcntl, os, sys, time\n"
            "lock_p, pid_p = sys.argv[1], sys.argv[2]\n"
            "fd = os.open(lock_p, os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "with open(pid_p, 'w', encoding='utf-8') as fh:\n"
            "    fh.write(str(os.getpid()))\n"
            "    fh.flush()\n"
            "time.sleep(60)\n"
        )

        # 1. Detached delete helper outliving a rc=0 leader MUST NOT cause adapter to report 'released';
        #    adapter must wait until timeout, kill & reap the grandchild helper, and return 'unknown'.
        with config_test_dir() as tmp:
            root = Path(tmp)
            helper_py = root / "delete_helper.py"
            helper_py.write_text(helper_code, encoding="utf-8")
            lock_path = root / "detached.lock"
            pid_path = root / "detached.pid"
            entry = root / "fake-detached-release"
            entry.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                f'"{sys.executable}" "{helper_py}" "{lock_path}" "{pid_path}" </dev/null >/dev/null 2>&1 &\n'
                f'while [ ! -s "{pid_path}" ]; do sleep 0.01; done\n'
                'printf \'{"status":"released","handle":"%s"}\\n\' "$2"\n'
                "exit 0\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")

            gc_pid = None
            try:
                adapter = VMLeaseAdapter(config_dir=cfg_dir, timeout=2.0)
                rel = adapter.release(LeaseResult("leased", handle="lease-detached"))
                self.assertEqual(
                    rel.status,
                    "unknown",
                    "adapter must never report teardown complete while a delete helper still runs",
                )
                gc_pid = int(pid_path.read_text(encoding="utf-8").strip())
                self.assertTrue(_lock_is_free(lock_path), "detached delete helper lock must be released after timeout")
                self.assertFalse(_pid_alive(gc_pid), "detached delete helper must be dead and reaped")
            finally:
                if gc_pid is not None:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except OSError:
                        pass

        # 2. Cancel path (KeyboardInterrupt during select) MUST kill & reap the whole child group.
        with config_test_dir() as tmp:
            root = Path(tmp)
            helper_py = root / "cancel_helper.py"
            helper_py.write_text(helper_code, encoding="utf-8")
            lock_path = root / "cancel.lock"
            pid_path = root / "cancel.pid"
            entry = root / "fake-cancel-entry"
            entry.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                f'"{sys.executable}" "{helper_py}" "{lock_path}" "{pid_path}" </dev/null >/dev/null 2>&1 &\n'
                f'while [ ! -s "{pid_path}" ]; do sleep 0.01; done\n'
                "exec sleep 60\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)

            real_selector_cls = vm_adapter.selectors.DefaultSelector

            class _CancelOnReadySelector:
                def __init__(self):
                    self._inner = real_selector_cls()

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def register(self, fileobj, events, data=None):
                    return self._inner.register(fileobj, events, data)

                def select(self, timeout=None):
                    deadline = time.monotonic() + 5.0
                    while not pid_path.is_file() or not pid_path.read_text(encoding="utf-8").strip():
                        if time.monotonic() >= deadline:
                            raise AssertionError("grandchild helper did not start")
                        time.sleep(0.01)
                    raise KeyboardInterrupt("simulated cancel")

            gc_pid = None
            try:
                with patch.object(vm_adapter.selectors, "DefaultSelector", _CancelOnReadySelector):
                    with self.assertRaises(KeyboardInterrupt):
                        vm_adapter._run_proc_capped(
                            [str(entry)], 10.0, {"PATH": os.environ.get("PATH", os.defpath)}, 4096
                        )
                gc_pid = int(pid_path.read_text(encoding="utf-8").strip())
                self.assertTrue(_lock_is_free(lock_path), "grandchild delete helper lock must be released on cancel")
                self.assertFalse(_pid_alive(gc_pid), "grandchild delete helper must be dead and reaped on cancel")
            finally:
                if gc_pid is not None:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except OSError:
                        pass

        # 3. KeyboardInterrupt during release when the shim ignores SIGTERM and runs its delete
        #    helper in a separate session (forwarding SIGUSR1 to kill & reap that session): cancel
        #    must signal with bounded grace + SIGUSR1 escalation (not immediate SIGKILL) so the
        #    nested delete helper session does not survive.
        with config_test_dir() as tmp:
            root = Path(tmp)
            helper_py = root / "nested_delete_helper.py"
            helper_py.write_text(helper_code, encoding="utf-8")
            lock_path = root / "nested_cancel.lock"
            pid_path = root / "nested_cancel.pid"
            entry = root / "fake-sigterm-ignoring-release"
            entry.write_text(
                f"#!{sys.executable}\n"
                "import os, signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "child = subprocess.Popen(\n"
                f"    [{sys.executable!r}, {str(helper_py)!r}, {str(lock_path)!r}, {str(pid_path)!r}],\n"
                "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                "    start_new_session=True,\n"
                ")\n"
                "def _on_usr1(signum, _frame):\n"
                "    try:\n"
                "        os.killpg(child.pid, signal.SIGKILL)\n"
                "    except OSError:\n"
                "        pass\n"
                "    try:\n"
                "        child.wait(timeout=1.0)\n"
                "    except Exception:\n"
                "        pass\n"
                "    os._exit(128 + signum)\n"
                "signal.signal(signal.SIGUSR1, _on_usr1)\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")

            real_selector_cls = vm_adapter.selectors.DefaultSelector

            class _CancelNestedOnReadySelector:
                def __init__(self):
                    self._inner = real_selector_cls()

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def register(self, fileobj, events, data=None):
                    return self._inner.register(fileobj, events, data)

                def select(self, timeout=None):
                    deadline = time.monotonic() + 5.0
                    while not pid_path.is_file() or not pid_path.read_text(encoding="utf-8").strip():
                        if time.monotonic() >= deadline:
                            raise AssertionError("nested delete helper did not start")
                        time.sleep(0.01)
                    raise KeyboardInterrupt("simulated cancel during release")

            gc_pid = None
            try:
                adapter = VMLeaseAdapter(config_dir=cfg_dir, timeout=30.0)
                with patch.object(vm_adapter.selectors, "DefaultSelector", _CancelNestedOnReadySelector):
                    with self.assertRaises(KeyboardInterrupt):
                        adapter.release(LeaseResult("leased", handle="lease-cancel-nested"))
                gc_pid = int(pid_path.read_text(encoding="utf-8").strip())
                self.assertTrue(_lock_is_free(lock_path), "nested delete helper lock must be released on cancel")
                self.assertFalse(_pid_alive(gc_pid), "nested delete helper in separate session must die on cancel")
            finally:
                if gc_pid is not None:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except OSError:
                        pass

    def test_run_contradictory_exited_zero_with_nonempty_error_and_clean_success(self):
        # _validate_run_output accepts pre-decoded run dicts and rejects invalid inputs without re-decoding.
        valid_doc = {"status": "exited", "exit_code": 0, "stdout": "ok\n", "error": "provider_err"}
        self.assertIs(vm_adapter._validate_run_output(valid_doc), valid_doc)
        self.assertIsNone(vm_adapter._validate_run_output(None))
        self.assertIsNone(vm_adapter._validate_run_output({"status": "exited", "exit_code": 0, "error": 123}))

        with config_test_dir() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg_dir, _, _ = _write_fake_entry(root, [
                (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": "ok\n", "error": "provider_err"})),
                (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": "clean\n"})),
                (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": "clean-empty\n", "error": ""})),
            ])
            adapter = VMLeaseAdapter(config_dir=cfg_dir)
            lease = LeaseResult("leased", handle="lease-err-check")

            res_bad = adapter.run(lease, suite_timeout=30)
            self.assertEqual(res_bad.status, "error")
            self.assertTrue(res_bad.ambiguous)
            self.assertEqual(res_bad.error, "provider_err")

            res_clean = adapter.run(lease, suite_timeout=30)
            self.assertEqual(res_clean.status, "exited")
            self.assertEqual(res_clean.exit_code, 0)
            self.assertEqual(res_clean.stdout, "clean\n")
            self.assertEqual(res_clean.error, "")
            self.assertFalse(res_clean.ambiguous)

            res_empty = adapter.run(lease, suite_timeout=30)
            self.assertEqual(res_empty.status, "exited")
            self.assertEqual(res_empty.exit_code, 0)
            self.assertEqual(res_empty.stdout, "clean-empty\n")
            self.assertEqual(res_empty.error, "")
            self.assertFalse(res_empty.ambiguous)


def _git(repo: Path, *args: str, env=None) -> str:
    import subprocess as _sp
    base_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_AUTHOR_NAME": "Workro Test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "Workro Test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if env:
        base_env.update(env)
    proc = _sp.run(
        ["git", "-C", str(repo), *args],
        env=base_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_test_git_repos(root: Path):
    """Create a bare remote origin and a base repo with one clean initial commit."""
    import subprocess as _sp
    bare = root / "origin.git"
    base = root / "base-repo"
    bare.mkdir()
    base.mkdir()
    _sp.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    _git(base, "init", "-q", "-b", "main")
    (base / "src").mkdir()
    (base / "src" / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    _git(base, "add", "src/app.py")
    _git(base, "commit", "-q", "-m", "initial")
    base_sha = _git(base, "rev-parse", "HEAD")
    _git(base, "remote", "add", "origin", str(bare))
    _git(base, "push", "-q", "origin", "main")
    return bare, base, base_sha


class VMWriterLaneRequirementsTests(unittest.TestCase):
    def test_acquire_budget_and_image_forwarding(self):
        from workro.lane_contract import Attempt

        with config_test_dir() as tmp:
            cfg_dir, _, _ = _write_fake_entry(Path(tmp), [])
            _write_writer_config(cfg_dir)
            writer = vm_adapter.VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir))
            for image, deadline, expected_timeout in ((None, 300.0, 90.0), ("template:base", 145.0, 45.0)):
                with self.subTest(image=image), patch.object(vm_adapter, "_run_capped", return_value=(2, b'{"status":"denied"}')) as run:
                    result = writer.execute(Attempt("instabox-vm", "task", 1, "a" * 40, deadline, 100.0, "attempt"),
                        task={}, branch_out="workro/task", base_repo=tmp, push_url="https://example.invalid/owner/repo.git",
                        now_fn=lambda: 100.0, image=image)
                    self.assertEqual(result.status, "denied")
                    argv, timeout, _, _ = run.call_args.args
                    self.assertEqual(timeout, expected_timeout)
                    extra = argv[argv.index("--image"):] if "--image" in argv else []
                    self.assertEqual(extra, [] if image is None else ["--image", image])
            with patch.object(vm_adapter, "_run_capped", return_value=(2, b'{"status":"denied"}')) as run:
                writer.lease_adapter.acquire(timeout=200.0)
                self.assertEqual(run.call_args.args[1], 120.0)

    def test_vm_push_uses_host_bound_credential_only_for_push(self):
        with config_test_dir() as tmp:
            _, base, base_sha = _init_test_git_repos(Path(tmp))
            (base / "src" / "app.py").write_text("def greet():\n    return 'updated'\n", encoding="utf-8")
            patch_text = _git(base, "diff") + "\n"
            push_url = "https://example.invalid/owner/repo.git"
            credential = {"host": "example.invalid", "helper": "synthetic-helper", "env_passthrough": ["WORKRO_TEST_PLACEHOLDER"]}
            pushes = []
            local_git = vm_adapter._run_git

            def run(argv, **kwargs):
                if "push" in argv:
                    pushes.append((argv, kwargs["env"]))
                    return 0, b"", b"", None
                self.assertNotIn("WORKRO_TEST_PLACEHOLDER", kwargs["env"])
                return local_git(argv, **kwargs)

            with patch.object(vm_adapter, "_run_git", side_effect=run), patch.dict(os.environ, {"WORKRO_TEST_PLACEHOLDER": "synthetic"}):
                options = dict(base_repo=base, base_sha=base_sha, branch_out="workro/task", push_url=push_url,
                               patch_text=patch_text, owned_files=["src/app.py"])
                denied = vm_adapter.export_and_push_vm_commit(**options, push_credential=dict(credential, host="other.invalid"))
                self.assertEqual(denied.reason, "push_credential_host_mismatch")
                self.assertFalse(pushes)
                result = vm_adapter.export_and_push_vm_commit(**options, push_credential=credential)
            self.assertTrue(result.ok, result)
            [(argv, env)] = pushes
            self.assertIn("credential.https://example.invalid.helper=synthetic-helper", argv)
            self.assertEqual(env["WORKRO_TEST_PLACEHOLDER"], "synthetic")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)

    def test_submit_recheck_releases_lease_without_running(self):
        with config_test_dir() as tmp:
            root = Path(os.path.realpath(tmp))
            cfg, _, state = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "fixture"})),
                (0, json.dumps({"status": "released"})),
            ])
            _write_writer_config(cfg)
            writer = vm_adapter.VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg))
            outcome = writer.execute(vm_adapter.Attempt("grok-vm", "task", 1, "a" * 40, 200, 100),
                task={"type": "implement"}, branch_out="workro/task", base_repo=root, push_url=str(root),
                now_fn=lambda: 110, on_submit=lambda: "stale_fence_at_submit")
            self.assertEqual((outcome.status, outcome.reason, outcome.released), ("rejected", "stale_fence_at_submit", True))
            self.assertEqual([line.split("]")[0] for line in _read_calls(state)], ["[acquire", "[release"])

    def test_truncation_preserves_full_digest_and_precheck_rejects_nested_git_file(self):
        prefix = "task" * 20
        self.assertNotEqual(vm_adapter.build_vm_task_id(prefix + "x", attempt=1),
                            vm_adapter.build_vm_task_id(prefix + "y", attempt=1))
        with self.assertRaises(ValueError):
            vm_adapter.build_vm_task_id(prefix, attempt=10**39)
        with patch.object(vm_adapter, "_run_git", return_value=(0, b"A\0nested/.git\0", b"", None)):
            result = vm_adapter._precheck_commit_in_repo(
                ".", base_sha="base", head_sha="head", owned_files=None, env={}, timeout=1, git_cmd="git")
        self.assertEqual(result.reason, "forbidden_git_path")

    def test_build_vm_task_id_rejects_huge_attempt_and_fence_before_formatting(self):
        expected = "attempt/fence suffix exceeds MAX_VM_TASK_ID_LEN"
        huge = 10**5000
        cases = (
            {"attempt": huge, "fence": 1},
            {"attempt": 1, "fence": huge},
            {"attempt": huge, "fence": huge},
        )
        for kwargs in cases:
            with self.subTest(kwargs={k: ("huge" if v is huge else v) for k, v in kwargs.items()}):
                # Fail red if the int is ever decimal-formatted: any str(int) call
                # beyond this tiny limit raises a different ValueError message.
                original_limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
                if original_limit is not None:
                    sys.set_int_max_str_digits(640)
                try:
                    with self.assertRaises(ValueError) as ctx:
                        vm_adapter.build_vm_task_id("task", **kwargs)
                finally:
                    if original_limit is not None:
                        sys.set_int_max_str_digits(original_limit)
                self.assertEqual(str(ctx.exception), expected)

    def test_build_vm_task_id_boundary_values_format_deterministically(self):
        limit = vm_adapter.MAX_VM_TASK_ID_LEN
        max_digits = limit - 6  # "-a" + "-f" + at least one digit for the other field
        largest = 10**max_digits - 1
        for kwargs in ({"attempt": largest, "fence": 1}, {"attempt": 1, "fence": largest}):
            with self.subTest(kwargs=kwargs):
                first = vm_adapter.build_vm_task_id("t", **kwargs)
                self.assertEqual(first, vm_adapter.build_vm_task_id("t", **kwargs))
                self.assertLessEqual(len(first), limit)
                self.assertTrue(first.endswith(f"-a{kwargs['attempt']}-f{kwargs['fence']}"))
        # Smallest values that no longer fit keep the existing error semantics.
        for kwargs in ({"attempt": largest + 1, "fence": 1}, {"attempt": 1, "fence": largest + 1},
                       {"attempt": 10**20, "fence": 10**22}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "attempt/fence suffix exceeds MAX_VM_TASK_ID_LEN"):
                    vm_adapter.build_vm_task_id("t", **kwargs)
        # A suffix that fits but squeezes the task digest keeps its distinct error.
        with self.assertRaisesRegex(ValueError, "insufficient room for task digest"):
            vm_adapter.build_vm_task_id("x" * 60, attempt=10**20, fence=10**11)
        self.assertEqual(vm_adapter.build_vm_task_id("task", attempt=3, fence=7), "task-a3-f7")

    def test_vm_suitability_filter_refuses_shell_and_test_heavy_tasks_with_typed_reason(self):
        from workro.lane_contract import Attempt
        from workro.vm_adapter import (
            VM_SUITABILITY_REFUSAL_REASONS,
            VMSuitabilityResult,
            VMWriterAdapter,
            check_vm_suitability,
        )

        clean = check_vm_suitability({
            "task_text": "Refactor helper function parse_name in src/app.py",
            "verify_commands": ["python3 -m py_compile src/app.py"],
            "data_level": "normal",
        })
        self.assertIsInstance(clean, VMSuitabilityResult)
        self.assertTrue(clean.suitable)
        self.assertIsNone(clean.reason)
        self.assertFalse(clean.fallthrough)

        verify_heavy = [
            ["bash tests/smoke-vm.sh"],
            ["PYTHONPATH=src python3 -m pytest tests/test_vm_adapter.py -q"],
            ["python3 -m unittest discover -s tests"],
            ["npm test"],
            ["docker compose up --exit-code-from test"],
            ["sh -c 'echo hi && false'"],
        ]
        for cmds in verify_heavy:
            with self.subTest(verify_commands=cmds):
                res = check_vm_suitability({"task_text": "Small edit", "verify_commands": cmds})
                self.assertFalse(res.suitable)
                self.assertEqual(res.reason, "vm_unsuitable_verify_env")
                self.assertIn(res.reason, VM_SUITABILITY_REFUSAL_REASONS)
                self.assertTrue(res.fallthrough)
                self.assertTrue(res.matched_signals)

        text_heavy = [
            "Run the full test suite and verify docker container startup",
            "Needs a bash 3.2 shell-heavy environment with bats and shellcheck",
            "Execute playwright e2e integration tests in headless browser",
        ]
        for txt in text_heavy:
            with self.subTest(task_text=txt):
                res = check_vm_suitability({"task_text": txt, "verify_commands": []})
                self.assertFalse(res.suitable)
                self.assertEqual(res.reason, "vm_unsuitable_task_env")
                self.assertIn(res.reason, VM_SUITABILITY_REFUSAL_REASONS)
                self.assertTrue(res.fallthrough)
                self.assertTrue(res.matched_signals)

        restricted = check_vm_suitability({"task_text": "Edit", "data_level": "restricted"})
        self.assertFalse(restricted.suitable)
        self.assertEqual(restricted.reason, "vm_unsuitable_data_level")
        self.assertTrue(restricted.fallthrough)

        heavy_kind = check_vm_suitability({"task_text": "Edit", "kind": "full_suite"})
        self.assertFalse(heavy_kind.suitable)
        self.assertEqual(heavy_kind.reason, "vm_unsuitable_task_kind")
        self.assertTrue(heavy_kind.fallthrough)

        bad_spec = check_vm_suitability(123)
        self.assertFalse(bad_spec.suitable)
        self.assertEqual(bad_spec.reason, "invalid_task_spec")
        self.assertTrue(bad_spec.fallthrough)

        # Unsuitable task makes zero lease/provider calls and returns typed fallthrough refusal.
        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            cfg_dir, _, state_dir = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "h-never"})),
            ])
            _write_writer_config(cfg_dir)
            writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir))
            attempt = Attempt("instabox-vm", "task-heavy", 1, base_sha, 200.0, 100.0, "tok-1")
            res = writer.execute(
                attempt,
                task={"task_text": "Edit", "verify_commands": ["pytest -q"]},
                branch_out="workro/task-heavy-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 110.0,
            )
            self.assertEqual(res.status, "refused")
            self.assertEqual(res.reason, "vm_unsuitable_verify_env")
            self.assertTrue(res.fallthrough)
            self.assertFalse(res.global_abort)
            self.assertEqual(_read_calls(state_dir), [])

    def test_tier_m_turn_budget_is_40_and_forwarded_to_writer(self):
        from workro.lane_contract import Attempt
        from workro.vm_adapter import (
            VM_WRITER_TIER_M_TURNS,
            VMWriterAdapter,
            resolve_writer_turn_budget,
        )

        self.assertEqual(VM_WRITER_TIER_M_TURNS, 40)
        self.assertEqual(resolve_writer_turn_budget("M"), 40)
        self.assertEqual(resolve_writer_turn_budget("M", requested_turns=40), 40)
        self.assertEqual(resolve_writer_turn_budget("M", requested_turns=25), 25)
        for bad in (0, -1, True, 41, 100, "40"):
            with self.subTest(bad_turns=bad):
                with self.assertRaises(ValueError):
                    resolve_writer_turn_budget("M", requested_turns=bad)
        for bad_tier in ("", "XL", None, 2):
            with self.subTest(bad_tier=bad_tier):
                with self.assertRaises(ValueError):
                    resolve_writer_turn_budget(bad_tier)

        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            patch_text = (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- a/src/app.py\n"
                "+++ b/src/app.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def greet():\n"
                "-    return 'hi'\n"
                "+    return 'hello'\n"
            )
            cfg_dir, _, state_dir = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "h-m40"})),
                (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": json.dumps({"patch": patch_text})})),
                (0, json.dumps({"status": "released"})),
            ])
            _write_writer_config(cfg_dir)
            writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir), tier="M")
            self.assertEqual(writer.turn_budget, 40)
            attempt = Attempt("instabox-vm", "task-m", 1, base_sha, 200.0, 100.0, "tok-m")
            res = writer.execute(
                attempt,
                task={"task_text": "Change greet return value", "verify_commands": ["python3 -m py_compile src/app.py"]},
                branch_out="workro/task-m-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 110.0,
            )
            self.assertEqual(res.status, "succeeded")
            self.assertEqual(res.turn_budget, 40)
            calls = _read_calls(state_dir)
            self.assertIn("[--max-turns][40]", calls[0])
            self.assertIn("[--max-turns][40]", calls[1])

    def test_unique_vm_task_id_per_retry_avoids_legacy_dedup_rc2(self):
        from workro.lane_contract import Attempt
        from workro.vm_adapter import MAX_VM_TASK_ID_LEN, VMWriterAdapter, build_vm_task_id

        id_a1_f1 = build_vm_task_id("task-dup", attempt=1, fence=1)
        id_a2_f1 = build_vm_task_id("task-dup", attempt=2, fence=1)
        id_a1_f2 = build_vm_task_id("task-dup", attempt=1, fence=2)
        id_a2_f2 = build_vm_task_id("task-dup", attempt=2, fence=2)
        self.assertEqual(len({id_a1_f1, id_a2_f1, id_a1_f2, id_a2_f2}), 4)
        self.assertEqual(id_a1_f1, build_vm_task_id("task-dup", attempt=1, fence=1))

        long_base = "very-long-task-identifier-" + ("x" * 60)
        long_1 = build_vm_task_id(long_base, attempt=1, fence=1)
        long_2 = build_vm_task_id(long_base, attempt=2, fence=1)
        long_3 = build_vm_task_id(long_base, attempt=1, fence=2)
        self.assertLessEqual(len(long_1), MAX_VM_TASK_ID_LEN)
        self.assertLessEqual(len(long_2), MAX_VM_TASK_ID_LEN)
        self.assertLessEqual(len(long_3), MAX_VM_TASK_ID_LEN)
        self.assertEqual(len({long_1, long_2, long_3}), 3)

        # Fake entry enforcing legacy dedup: identical --task-id returns rc=2, distinct retry succeeds.
        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            seen_file = root / "seen_tasks.log"
            entry = root / "dedup-entry"
            patch_text = (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- a/src/app.py\n"
                "+++ b/src/app.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def greet():\n"
                "-    return 'hi'\n"
                "+    return 'retry-ok'\n"
            )
            patch_json = json.dumps({"status": "exited", "exit_code": 0, "stdout": json.dumps({"patch": patch_text})})
            entry.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                'cmd="$1"; shift\n'
                'tid=""\n'
                'prev=""\n'
                'for a in "$@"; do\n'
                '  if [ "$prev" = "--task-id" ]; then tid="$a"; fi\n'
                '  prev="$a"\n'
                "done\n"
                'case "$cmd" in\n'
                "  acquire)\n"
                f'    if [ -f "{seen_file}" ] && grep -Fxq "$tid" "{seen_file}"; then\n'
                '      printf \'{"status":"denied","reason":"duplicate_task_id"}\\n\'\n'
                "      exit 2\n"
                "    fi\n"
                f'    printf \'%s\\n\' "$tid" >> "{seen_file}"\n'
                '    printf \'{"status":"leased","handle":"h-%s"}\\n\' "$tid"\n'
                "    exit 0 ;;\n"
                "  run)\n"
                f"    printf '%s\\n' {json.dumps(patch_json)}\n"
                "    exit 0 ;;\n"
                "  release)\n"
                '    printf \'{"status":"released"}\\n\'\n'
                "    exit 0 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")

            _write_writer_config(cfg_dir)
            writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir))
            task_doc = {"task_text": "Update greet", "verify_commands": []}
            a1 = Attempt("instabox-vm", "task-dup", 1, base_sha, 200.0, 100.0, "tok-1")
            r1 = writer.execute(a1, task=task_doc, branch_out="workro/task-dup-a1-f1", base_repo=base, push_url=str(bare), fence=1, now_fn=lambda: 110.0)
            self.assertEqual(r1.status, "succeeded")

            # Legitimate retry with attempt=2 gets a unique task_id and does NOT hit dedup rc=2.
            a2 = Attempt("instabox-vm", "task-dup", 2, base_sha, 300.0, 200.0, "tok-2")
            r2 = writer.execute(a2, task=task_doc, branch_out="workro/task-dup-a2-f1", base_repo=base, push_url=str(bare), fence=1, now_fn=lambda: 210.0)
            self.assertEqual(r2.status, "succeeded")

            # Legitimate retry with new fence=2 on same attempt=1 also gets a unique task_id.
            a3 = Attempt("instabox-vm", "task-dup", 1, base_sha, 400.0, 300.0, "tok-3")
            r3 = writer.execute(a3, task=task_doc, branch_out="workro/task-dup-a1-f2", base_repo=base, push_url=str(bare), fence=2, now_fn=lambda: 310.0)
            self.assertEqual(r3.status, "succeeded")

            # Exact same (task_id, attempt, fence) still triggers legacy dedup rc=2.
            a_dup = Attempt("instabox-vm", "task-dup", 1, base_sha, 500.0, 400.0, "tok-4")
            r_dup = writer.execute(a_dup, task=task_doc, branch_out="workro/task-dup-a1-f1", base_repo=base, push_url=str(bare), fence=1, now_fn=lambda: 410.0)
            self.assertEqual(r_dup.status, "denied")
            self.assertEqual(r_dup.reason, "duplicate_task_id")

    def test_vm_writer_exports_commit_pushes_branch_out_and_records_receipt(self):
        from workro.lane_contract import Attempt, Receipt, reconcile, validate_lease, validate_receipt
        from workro.vm_adapter import VMWriteReceipt, VMWriterAdapter

        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)

            # Simulate a commit made inside the VM and exported as a git bundle.
            vm_clone = root / "vm-clone"
            _git(root, "clone", "-q", str(base), str(vm_clone))
            (vm_clone / "src" / "app.py").write_text("def greet():\n    return 'from-vm'\n", encoding="utf-8")
            _git(vm_clone, "add", "src/app.py")
            _git(vm_clone, "commit", "-q", "-m", "vm writer edit")
            expected_sha = _git(vm_clone, "rev-parse", "HEAD")
            bundle_path = root / "vm-out.bundle"
            _git(vm_clone, "bundle", "create", str(bundle_path), f"{base_sha}..HEAD")

            cfg_dir, _, _ = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "h-deliv"})),
                (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": json.dumps({"bundle_path": str(bundle_path)})})),
                (0, json.dumps({"status": "released"})),
            ])
            _write_writer_config(cfg_dir)
            writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir))
            attempt = Attempt("instabox-vm", "task-deliv", 1, base_sha, 200.0, 100.0, "tok-deliv")
            branch_out = "workro/task-deliv-a1-f1"
            res = writer.execute(
                attempt,
                task={"task_text": "Update greeting", "verify_commands": []},
                branch_out=branch_out,
                base_repo=base,
                push_url=str(bare),
                owned_files=["src/app.py"],
                now_fn=lambda: 120.0,
            )
            self.assertEqual(res.status, "succeeded")
            self.assertIsInstance(res.receipt, VMWriteReceipt)
            self.assertIsInstance(res.receipt, Receipt)
            self.assertIsNone(validate_lease(res.contract_lease))
            self.assertIsNone(validate_receipt(res.receipt, attempt))
            self.assertEqual(res.receipt.branch, branch_out)
            self.assertEqual(res.receipt.sha, expected_sha)
            self.assertEqual(res.receipt.head_sha, expected_sha)
            self.assertEqual(res.receipt.base_sha, base_sha)
            self.assertEqual(
                reconcile([attempt], [res.contract_lease], [res.receipt], 125.0),
                {attempt.attempt_token: "done"},
            )
            # Verify the bare remote actually received branch_out at expected_sha.
            pushed_sha = _git(bare, "rev-parse", f"refs/heads/{branch_out}")
            self.assertEqual(pushed_sha, expected_sha)

            # Negative control: protected default branch_out refused with zero push.
            cfg_dir2, _, state_dir2 = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "h-prot"})),
                (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": json.dumps({"bundle_path": str(bundle_path)})})),
                (0, json.dumps({"status": "released"})),
            ], name="prot-entry")
            _write_writer_config(cfg_dir2)
            writer2 = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir2))
            attempt2 = Attempt("instabox-vm", "task-prot", 1, base_sha, 200.0, 100.0, "tok-prot")
            res_prot = writer2.execute(
                attempt2,
                task={"task_text": "Update greeting", "verify_commands": []},
                branch_out="main",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 120.0,
            )
            self.assertEqual(res_prot.status, "rejected")
            self.assertEqual(res_prot.reason, "protected_branch_forbidden")
            self.assertEqual(_read_calls(state_dir2), [])
            self.assertEqual(_git(bare, "rev-parse", "refs/heads/main"), base_sha)

    def test_precheck_t06_clean_patch_passes_and_dirty_patch_fails(self):
        from workro.vm_adapter import precheck_vm_patch

        with config_test_dir() as tmp:
            root = Path(tmp)
            _, base, base_sha = _init_test_git_repos(root)

            # 1. Legacy T06 regression: clean patch touching normal source file with NO legacy smoke-*.sh must PASS.
            clean_patch = (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- a/src/app.py\n"
                "+++ b/src/app.py\n"
                "@@ -1,2 +1,3 @@\n"
                " def greet():\n"
                "+    # clean change\n"
                "     return 'hi'\n"
            )
            res_clean = precheck_vm_patch(base, base_sha=base_sha, patch_text=clean_patch, owned_files=["src/app.py"])
            self.assertTrue(res_clean.ok, res_clean)
            self.assertTrue(res_clean.smokes_skipped)
            self.assertEqual(res_clean.changed_files, ("src/app.py",))

            # 2. Clean shell script with indented comment mentioning timeout and --timeout flag must PASS.
            clean_sh = (
                "diff --git a/scripts/helper.sh b/scripts/helper.sh\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/scripts/helper.sh\n"
                "@@ -0,0 +1,5 @@\n"
                "+#!/bin/sh\n"
                "+run_it() {\n"
                "+  # timeout and flock are handled by caller\n"
                "+  printf '%s\\n' \"--timeout 30\"\n"
                "+}\n"
            )
            res_sh = precheck_vm_patch(base, base_sha=base_sha, patch_text=clean_sh)
            self.assertTrue(res_sh.ok, res_sh)

            # 3. Negative controls: syntax error, conflict markers, GNU/bash32 trap, out-of-scope file, bad patch.
            bad_py = (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- a/src/app.py\n"
                "+++ b/src/app.py\n"
                "@@ -1,2 +1,2 @@\n"
                " def greet():\n"
                "-    return 'hi'\n"
                "+    return (\n"
            )
            self.assertFalse(precheck_vm_patch(base, base_sha=base_sha, patch_text=bad_py).ok)

            conflict_patch = (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- a/src/app.py\n"
                "+++ b/src/app.py\n"
                "@@ -1,2 +1,5 @@\n"
                " def greet():\n"
                "+<<<<<<< HEAD\n"
                "     return 'hi'\n"
                "+=======\n"
                "+    return 'bye'\n"
                "+>>>>>>> other\n"
            )
            self.assertFalse(precheck_vm_patch(base, base_sha=base_sha, patch_text=conflict_patch).ok)

            bad_sh = (
                "diff --git a/scripts/bad.sh b/scripts/bad.sh\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/scripts/bad.sh\n"
                "@@ -0,0 +1,3 @@\n"
                "+#!/bin/bash\n"
                "+declare -A map\n"
                "+readlink -f /tmp\n"
            )
            self.assertFalse(precheck_vm_patch(base, base_sha=base_sha, patch_text=bad_sh).ok)

            res_oos = precheck_vm_patch(base, base_sha=base_sha, patch_text=clean_patch, owned_files=["src/other.py"])
            self.assertFalse(res_oos.ok)
            self.assertEqual(res_oos.reason, "out_of_scope")

            res_unapply = precheck_vm_patch(base, base_sha=base_sha, patch_text="diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,2 +1,2 @@\n-nonexistent\n+boom\n")
            self.assertFalse(res_unapply.ok)
            self.assertEqual(res_unapply.reason, "patch_apply_failed")

    @unittest.skipUnless(os.name == "posix", "POSIX signals and process groups required")
    def test_writer_contract_deadline_and_sigterm_cleanup(self):
        from workro.lane_contract import Attempt, lane_may_go_live
        from workro.vm_adapter import VM_WRITER_LANE_CONTRACT, VMWriterAdapter

        allowed, reason = lane_may_go_live(VM_WRITER_LANE_CONTRACT)
        self.assertTrue(allowed, reason)

        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)

            # 1. Invalid attempt rejected fail-closed with 0 entry calls.
            cfg_dir, _, state_dir = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "h-bad"})),
            ])
            _write_writer_config(cfg_dir)
            writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir))
            bad_attempt = Attempt("instabox-vm", "task-1", 0, base_sha, 200.0, 100.0, "tok-bad")
            r_bad = writer.execute(
                bad_attempt,
                task={"task_text": "Edit", "verify_commands": []},
                branch_out="workro/task-1-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 110.0,
            )
            self.assertEqual(r_bad.status, "rejected")
            self.assertEqual(r_bad.reason, "invalid_attempt")
            self.assertEqual(_read_calls(state_dir), [])

            # 2. Expired deadline fails immediately with 0 entry calls.
            exp_attempt = Attempt("instabox-vm", "task-exp", 1, base_sha, 105.0, 100.0, "tok-exp")
            r_exp = writer.execute(
                exp_attempt,
                task={"task_text": "Edit", "verify_commands": []},
                branch_out="workro/task-exp-a1-f1",
                base_repo=base,
                push_url=str(bare),
                now_fn=lambda: 105.0,
            )
            self.assertEqual(r_exp.status, "timeout")
            self.assertEqual(r_exp.reason, "deadline_exceeded")
            self.assertEqual(_read_calls(state_dir), [])

            # 3. SIGTERM during active run kills grandchild process group and releases lease cleanly.
            helper_py = root / "sigterm_gc.py"
            helper_py.write_text(
                "import fcntl, os, sys, time\n"
                "lock_p, pid_p = sys.argv[1], sys.argv[2]\n"
                "fd = os.open(lock_p, os.O_CREAT | os.O_RDWR, 0o600)\n"
                "fcntl.flock(fd, fcntl.LOCK_EX)\n"
                "with open(pid_p, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(os.getpid()))\n"
                "    fh.flush()\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            lock_path = root / "sig.lock"
            pid_path = root / "sig.pid"
            calls_log = root / "sig.calls"
            entry = root / "sigterm-entry"
            entry.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                f'printf \'%s\\n\' "$1" >> "{calls_log}"\n'
                'case "$1" in\n'
                '  acquire) printf \'{"status":"leased","handle":"h-sig"}\\n\'; exit 0 ;;\n'
                "  run)\n"
                f'    "{sys.executable}" "{helper_py}" "{lock_path}" "{pid_path}" </dev/null >/dev/null 2>&1 &\n'
                f'    while [ ! -s "{pid_path}" ]; do sleep 0.01; done\n'
                "    exec sleep 60 ;;\n"
                '  release) printf \'{"status":"released"}\\n\'; exit 0 ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            entry.chmod(0o755)
            sig_cfg = root / "sig-cfg"
            sig_cfg.mkdir()
            (sig_cfg / "config.json").write_text(json.dumps({"vm_lease_entry": str(entry)}), encoding="utf-8")

            orig_handler = signal.getsignal(signal.SIGTERM)
            gc_pid = None

            def _send_sigterm_when_ready():
                deadline = time.monotonic() + 10.0
                while not pid_path.is_file() or not pid_path.read_text(encoding="utf-8").strip():
                    if time.monotonic() >= deadline:
                        return
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGTERM)

            sender = threading.Thread(target=_send_sigterm_when_ready, daemon=True)
            sender.start()
            try:
                _write_writer_config(sig_cfg)
                sig_writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=sig_cfg))
                sig_attempt = Attempt("instabox-vm", "task-sig", 1, base_sha, time.time() + 60.0, time.time(), "tok-sig")
                r_sig = sig_writer.execute(
                    sig_attempt,
                    task={"task_text": "Edit", "verify_commands": []},
                    branch_out="workro/task-sig-a1-f1",
                    base_repo=base,
                    push_url=str(bare),
                )
            finally:
                sender.join(timeout=5.0)
                if pid_path.is_file() and pid_path.read_text(encoding="utf-8").strip():
                    gc_pid = int(pid_path.read_text(encoding="utf-8").strip())

            self.assertEqual(signal.getsignal(signal.SIGTERM), orig_handler)
            self.assertEqual(r_sig.status, "terminated")
            self.assertEqual(r_sig.reason, "sigterm_cleanup")
            self.assertFalse(r_sig.global_abort)
            self.assertTrue(r_sig.released)
            self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines(), ["acquire", "run", "release"])
            self.assertIsNotNone(gc_pid)
            # Confirm grandchild process group is dead and its flock is free.
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

            # 4. Tight deadline during hanging run times out within deadline and releases lease.
            to_cfg, _, to_state = _write_fake_entry(root, [
                (0, json.dumps({"status": "leased", "handle": "h-tight-dl"})),
                (0, "", "hang"),
                (0, json.dumps({"status": "released"})),
            ], name="tight-dl-entry")
            _write_writer_config(to_cfg)
            to_writer = VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=to_cfg))
            t0 = time.time()
            to_attempt = Attempt("instabox-vm", "task-tight", 1, base_sha, t0 + 1.6, t0, "tok-tight")
            r_to = to_writer.execute(
                to_attempt,
                task={"task_text": "Edit", "verify_commands": []},
                branch_out="workro/task-tight-a1-f1",
                base_repo=base,
                push_url=str(bare),
            )
            self.assertEqual(r_to.status, "timeout")
            self.assertTrue(r_to.released)
            self.assertFalse(r_to.global_abort)
            self.assertEqual(len(_read_calls(to_state)), 3)



_B64_WRITER = (
    "import os\n"
    "from pathlib import Path\n"
    "Path('assets').mkdir(exist_ok=True)\n"
    "Path('assets/blob.bin').write_bytes(b'A' * 8192 + bytes([0x00, 0xff]))\n"
    "Path('data').mkdir(exist_ok=True)\n"
    "Path('data/invalid.txt').write_bytes(bytes([0xc3, 0x28]))\n"
    "p = Path('src/app.py')\n"
    "p.write_text(p.read_text(encoding='utf-8').replace(\"'hi'\", \"'hello'\"), encoding='utf-8')\n"
    "os.chmod('scripts/run.sh', 0o755)\n"
    "os.rename('docs/old_name.txt', 'docs/new_name.txt')\n"
)


def _init_binary_fixture(root: Path):
    """Base repo with files to edit, chmod and rename; returns (bare, base, base_sha, patch_bytes, writer_tree)."""
    bare, base, _ = _init_test_git_repos(root)
    (base / "scripts").mkdir()
    (base / "scripts" / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (base / "scripts" / "run.sh").chmod(0o644)
    (base / "docs").mkdir()
    (base / "docs" / "old_name.txt").write_text("".join(f"synthetic line {i}\n" for i in range(20)), encoding="utf-8")
    (base / "tools").mkdir()
    (base / "tools" / "bin_writer.py").write_text(_B64_WRITER, encoding="utf-8")
    _git(base, "add", "-A")
    _git(base, "commit", "-q", "-m", "fixture base")
    base_sha = _git(base, "rev-parse", "HEAD")
    _git(base, "push", "-q", "origin", "main")

    writer_tree_dir = root / "vm-writer-tree"
    _git(root, "clone", "-q", str(base), str(writer_tree_dir))
    subprocess.run([sys.executable, "-I", "-B", "tools/bin_writer.py"], cwd=writer_tree_dir, check=True)
    _git(writer_tree_dir, "add", "-A")
    writer_tree = _git(writer_tree_dir, "write-tree")
    proc = subprocess.run(
        ["git", "-C", str(writer_tree_dir), "-c", "core.quotepath=off", "diff", "--cached",
         "--binary", "--full-index", "-M", "--no-color", "--no-ext-diff", "--no-textconv", "HEAD", "--"],
        capture_output=True, check=True,
    )
    return bare, base, base_sha, proc.stdout, writer_tree


class VMWriterPatchB64Tests(unittest.TestCase):
    def _execute(self, root: Path, stdout_doc, name: str, branch_out: str, base: Path, bare: Path, base_sha: str):
        from workro.lane_contract import Attempt

        stdout = stdout_doc if isinstance(stdout_doc, str) else json.dumps(stdout_doc)
        cfg_dir, _, state_dir = _write_fake_entry(root, [
            (0, json.dumps({"status": "leased", "handle": f"h-{name}"})),
            (0, json.dumps({"status": "exited", "exit_code": 0, "stdout": stdout})),
            (0, json.dumps({"status": "released"})),
        ], name=name)
        _write_writer_config(cfg_dir)
        writer = vm_adapter.VMWriterAdapter(lease_adapter=VMLeaseAdapter(config_dir=cfg_dir))
        attempt = Attempt("instabox-vm", f"task-{name}", 1, base_sha, 200.0, 100.0, f"tok-{name}")
        res = writer.execute(
            attempt,
            task={"task_text": "Apply synthetic writer change", "verify_commands": []},
            branch_out=branch_out, base_repo=base, push_url=str(bare), now_fn=lambda: 110.0,
        )
        return res, state_dir

    def test_patch_b64_fixture_staged_commit_tree_equals_writer_tree(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha, patch_bytes, writer_tree = _init_binary_fixture(root)
            self.assertIn(b"rename from docs/old_name.txt", patch_bytes)
            self.assertIn(b"new mode 100755", patch_bytes)
            self.assertIn(b"\xc3\x28", patch_bytes)
            branch_out = "workro/task-b64-a1-f1"
            res, state_dir = self._execute(
                root, {"patch_b64": base64.b64encode(patch_bytes).decode("ascii")}, "b64", branch_out, base, bare, base_sha,
            )
            self.assertEqual((res.status, res.reason), ("succeeded", "ok"), res)
            self.assertTrue(res.released)
            pushed = _git(bare, "rev-parse", f"refs/heads/{branch_out}")
            self.assertEqual(res.receipt.sha, pushed)
            self.assertEqual(_git(bare, "rev-parse", f"{pushed}^{{tree}}"), writer_tree)
            self.assertEqual(_git(bare, "rev-parse", f"{pushed}^"), base_sha)
            self.assertEqual(len(_read_calls(state_dir)), 3)

    def test_precheck_vm_patch_accepts_the_same_patch_bytes(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            _, base, base_sha, patch_bytes, _ = _init_binary_fixture(root)
            res = vm_adapter.precheck_vm_patch(base, base_sha=base_sha, patch_bytes=patch_bytes)
            self.assertTrue(res.ok, res)
            self.assertEqual(
                set(res.changed_files),
                {"assets/blob.bin", "data/invalid.txt", "src/app.py", "scripts/run.sh",
                 "docs/old_name.txt", "docs/new_name.txt"},
            )
            both = vm_adapter.precheck_vm_patch(base, base_sha=base_sha, patch_bytes=patch_bytes, patch_text="x")
            self.assertEqual(both.reason, "ambiguous_precheck_input")
            self.assertEqual(vm_adapter.precheck_vm_patch(base, base_sha=base_sha, patch_bytes=b"").reason, "empty_patch")

    def test_empty_patch_b64_is_handled_like_empty_text_patch(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            results = {}
            for key, value in (("patch", ""), ("patch_b64", "")):
                branch_out = f"workro/task-empty-{key.replace('_', '-')}-a1-f1"
                res, _ = self._execute(root, {key: value}, f"empty-{key}", branch_out, base, bare, base_sha)
                results[key] = (res.status, res.reason, res.released, res.delivery.reason)
            self.assertEqual(results["patch_b64"], results["patch"])
            self.assertEqual(results["patch_b64"], ("failed", "empty_patch", True, "empty_patch"))
            self.assertEqual(_git(bare, "for-each-ref", "refs/heads/workro"), "")

    def test_malformed_or_invalid_patch_b64_is_rejected_and_nothing_applied(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            valid_text = "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,2 +1,2 @@\n def greet():\n-    return 'hi'\n+    return 'x'\n"
            valid_b64 = base64.b64encode(valid_text.encode("utf-8")).decode("ascii")
            self.assertTrue(valid_b64.endswith("="))
            cases = (
                ("both_keys", {"patch": valid_text, "patch_b64": valid_b64}, "malformed_run_output", None),
                ("b64_int", {"patch_b64": 123}, "malformed_run_output", None),
                ("b64_null", {"patch_b64": None}, "malformed_run_output", None),
                ("b64_list", {"patch_b64": [valid_b64]}, "malformed_run_output", None),
                ("bad_alphabet", {"patch_b64": "not base64!"}, "patch_apply_failed", "patch_apply_failed"),
                ("missing_padding", {"patch_b64": valid_b64.rstrip("=")}, "patch_apply_failed", "patch_apply_failed"),
                ("short_padding", {"patch_b64": "QQ"}, "patch_apply_failed", "patch_apply_failed"),
                ("non_canonical_bits", {"patch_b64": "QR=="}, "patch_apply_failed", "patch_apply_failed"),
                ("embedded_newline", {"patch_b64": valid_b64[:8] + "\n" + valid_b64[8:]}, "patch_apply_failed", "patch_apply_failed"),
                ("non_ascii", {"patch_b64": "QUJD\u00e9"}, "patch_apply_failed", "patch_apply_failed"),
            )
            for name, doc, reason, delivery_reason in cases:
                with self.subTest(case=name):
                    branch_out = f"workro/task-{name.replace('_', '-')}-a1-f1"
                    with patch.object(vm_adapter, "_apply_patch_to_stage", side_effect=AssertionError("applied")), \
                            patch.object(vm_adapter, "_stage_base_repo", side_effect=AssertionError("staged")):
                        res, state_dir = self._execute(root, doc, name.replace("_", "-"), branch_out, base, bare, base_sha)
                    self.assertEqual((res.status, res.reason), ("failed", reason), res)
                    self.assertTrue(res.released)
                    self.assertEqual(len(_read_calls(state_dir)), 3)
                    if delivery_reason is None:
                        self.assertIsNone(res.delivery)
                    else:
                        self.assertEqual(res.delivery.reason, delivery_reason)
                        self.assertFalse(res.delivery.ok)
            self.assertEqual(_git(bare, "for-each-ref", "refs/heads/workro"), "")

    def test_export_requires_exactly_one_artifact_and_decodes_strictly(self):
        with config_test_dir() as tmp:
            root = Path(tmp)
            bare, base, base_sha = _init_test_git_repos(root)
            common = dict(base_repo=base, base_sha=base_sha, branch_out="workro/task-x-a1-f1", push_url=str(bare))
            self.assertEqual(vm_adapter.export_and_push_vm_commit(**common, patch_text="x", patch_b64="").reason,
                             "missing_vm_export_artifact")
            self.assertEqual(vm_adapter.export_and_push_vm_commit(**common, bundle_path=str(root), patch_b64="").reason,
                             "missing_vm_export_artifact")
            self.assertEqual(vm_adapter.export_and_push_vm_commit(**common, patch_b64="@@@@").reason, "patch_apply_failed")
            self.assertEqual(vm_adapter.decode_patch_b64(""), b"")
            self.assertEqual(vm_adapter.decode_patch_b64("AP8="), b"\x00\xff")
            for bad in ("AP9=", "AP8", " AP8=", "AP8=\n", b"AP8=", None, 1):
                with self.subTest(bad=bad):
                    self.assertIsNone(vm_adapter.decode_patch_b64(bad))


class VMPlaneBreakerLockTimeoutTests(unittest.TestCase):
    def test_check_and_record_provider_rc_timeout_and_fail_closed_when_lock_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_base = os.path.realpath(tmp)
            breaker = vm_adapter.VMPlaneBreaker(state_base=state_base, timeout=0.1)
            # Seed a state file so record_provider_rc(0) also takes the locked path.
            breaker.state_file.write_text("0\n\n", encoding="utf-8")
            breaker._lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            holder_fd = os.open(str(breaker._lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

                t0 = time.monotonic()
                st_check = breaker.check(vm_adapter.VM_PLANE, now=1000)
                dt_check = time.monotonic() - t0
                self.assertTrue(st_check.open)
                self.assertFalse(st_check.allow_routing)
                self.assertFalse(st_check.global_abort)
                self.assertEqual(st_check.reason, "vm_plane_breaker_error")
                self.assertGreaterEqual(dt_check, 0.08)
                self.assertLess(dt_check, 0.5)

                t1 = time.monotonic()
                st_fail = breaker.record_provider_rc(5, now=1001)
                dt_fail = time.monotonic() - t1
                self.assertTrue(st_fail.open)
                self.assertFalse(st_fail.allow_routing)
                self.assertFalse(st_fail.global_abort)
                self.assertEqual(st_fail.reason, "vm_plane_breaker_error")
                self.assertEqual(st_fail.classification, "env_fail")
                self.assertEqual(st_fail.tripped_by_rc, 5)
                self.assertGreaterEqual(dt_fail, 0.08)
                self.assertLess(dt_fail, 0.5)

                t2 = time.monotonic()
                st_ok = breaker.record_provider_rc(0, now=1002)
                dt_ok = time.monotonic() - t2
                self.assertTrue(st_ok.open)
                self.assertFalse(st_ok.allow_routing)
                self.assertFalse(st_ok.global_abort)
                self.assertEqual(st_ok.reason, "vm_plane_breaker_error")
                self.assertEqual(st_ok.classification, "ok")
                self.assertIsNone(st_ok.tripped_by_rc)
                self.assertGreaterEqual(dt_ok, 0.08)
                self.assertLess(dt_ok, 0.5)
            finally:
                try:
                    fcntl.flock(holder_fd, fcntl.LOCK_UN)
                finally:
                    os.close(holder_fd)

            # Once the external holder releases the lock, normal breaker operations succeed.
            recovered = breaker.check(vm_adapter.VM_PLANE, now=1003)
            self.assertFalse(recovered.open)
            self.assertTrue(recovered.allow_routing)
            self.assertEqual(recovered.reason, "ok")
            tripped = breaker.record_provider_rc(5, now=1004)
            self.assertTrue(tripped.open)
            self.assertEqual(tripped.reason, "vm_plane_breaker_open")

    def test_locked_retries_until_lock_released_before_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_base = os.path.realpath(tmp)
            breaker = vm_adapter.VMPlaneBreaker(state_base=state_base, timeout=0.5)
            breaker._lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            holder_fd = os.open(str(breaker._lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            released = threading.Event()

            def _release_soon():
                time.sleep(0.04)
                try:
                    fcntl.flock(holder_fd, fcntl.LOCK_UN)
                finally:
                    os.close(holder_fd)
                    released.set()

            worker = threading.Thread(target=_release_soon)
            worker.start()
            try:
                t0 = time.monotonic()
                st = breaker.check(vm_adapter.VM_PLANE, now=2000)
                dt = time.monotonic() - t0
            finally:
                worker.join(timeout=2.0)
                if not released.is_set():
                    os.close(holder_fd)
            self.assertFalse(st.open)
            self.assertTrue(st.allow_routing)
            self.assertEqual(st.reason, "ok")
            self.assertLess(dt, 0.5)

    def test_locked_closes_and_unlocks_fd_on_success_timeout_and_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_base = os.path.realpath(tmp)
            breaker = vm_adapter.VMPlaneBreaker(state_base=state_base, timeout=0.05)
            opened: list[int] = []
            closed: list[int] = []
            flock_ops: list[tuple[int, int]] = []
            real_open = os.open
            real_close = os.close
            real_flock = fcntl.flock

            def spy_open(path, flags, *args, **kwargs):
                fd = real_open(path, flags, *args, **kwargs)
                if str(path) == str(breaker._lock_file):
                    opened.append(fd)
                return fd

            def spy_close(fd):
                if fd in opened:
                    closed.append(fd)
                return real_close(fd)

            def spy_flock(fd, op):
                if fd in opened:
                    flock_ops.append((fd, op))
                return real_flock(fd, op)

            # 1. Success path: acquires LOCK_EX | LOCK_NB, unlocks LOCK_UN, closes fd.
            with patch.object(vm_adapter.os, "open", side_effect=spy_open), \
                    patch.object(vm_adapter.os, "close", side_effect=spy_close), \
                    patch.object(vm_adapter.fcntl, "flock", side_effect=spy_flock):
                with breaker._locked():
                    pass
            self.assertEqual(len(opened), 1)
            self.assertEqual(closed, opened)
            self.assertEqual(flock_ops, [(opened[0], fcntl.LOCK_EX | fcntl.LOCK_NB), (opened[0], fcntl.LOCK_UN)])

            # 2. Exception inside body: still unlocks and closes fd.
            opened.clear()
            closed.clear()
            flock_ops.clear()
            with patch.object(vm_adapter.os, "open", side_effect=spy_open), \
                    patch.object(vm_adapter.os, "close", side_effect=spy_close), \
                    patch.object(vm_adapter.fcntl, "flock", side_effect=spy_flock):
                with self.assertRaises(RuntimeError):
                    with breaker._locked():
                        raise RuntimeError("boom")
            self.assertEqual(len(opened), 1)
            self.assertEqual(closed, opened)
            self.assertEqual(flock_ops, [(opened[0], fcntl.LOCK_EX | fcntl.LOCK_NB), (opened[0], fcntl.LOCK_UN)])

            # 3. Timeout via OSError(EACCES): closes fd cleanly without unlocking an unacquired lock.
            opened.clear()
            closed.clear()
            flock_ops.clear()

            def eacces_flock(fd, op):
                if fd in opened:
                    flock_ops.append((fd, op))
                    raise OSError(errno.EACCES, "busy")
                return real_flock(fd, op)

            with patch.object(vm_adapter.os, "open", side_effect=spy_open), \
                    patch.object(vm_adapter.os, "close", side_effect=spy_close), \
                    patch.object(vm_adapter.fcntl, "flock", side_effect=eacces_flock):
                st = breaker.check(vm_adapter.VM_PLANE, now=3000)
            self.assertEqual(st.reason, "vm_plane_breaker_error")
            self.assertFalse(st.allow_routing)
            self.assertEqual(len(opened), 1)
            self.assertEqual(closed, opened)
            self.assertTrue(flock_ops)
            self.assertTrue(all(op == (fcntl.LOCK_EX | fcntl.LOCK_NB) for _, op in flock_ops))


if __name__ == "__main__":
    unittest.main()
