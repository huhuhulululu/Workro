from contextlib import contextmanager, nullcontext
import json
import math
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import keyallow, vm_adapter
from workro.policy import ConfigFileError
from workro.vm_adapter import (
    DEFAULT_LONG_RUNNING_RULES,
    MAX_ESTIMATED_MINUTES,
    LeaseResult,
    VMLeaseAdapter,
    is_long_running,
    load_lease_entry,
)

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "config"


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


if __name__ == "__main__":
    unittest.main()
