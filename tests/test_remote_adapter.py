"""Tests for workro.remote_adapter (synthetic fake entries, stdlib only)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import unittest

from tests import config_test_dir
from workro import remote_adapter as ra
from workro.policy import ConfigFileError


def _write_script(directory: Path, name: str, body: str, *, executable: bool = True) -> str:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return str(path)


def _write_spec(directory: Path, name: str = "spec.md") -> Path:
    path = directory / name
    path.write_text("synthetic task spec\n", encoding="utf-8")
    return path


class TestEntryValidationAndConfig(unittest.TestCase):
    def test_load_lane_entry_and_env_allowlist_from_operator_config_dir(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            cfg.mkdir()
            entry_a = _write_script(root, "lane-a-dispatch", 'printf \'{"handle":"rem-cfg-1"}\\n\'')
            entry_b = _write_script(root, "lane-b-dispatch", 'printf \'{"handle":"rem-cfg-2"}\\n\'')
            (cfg / "remote.json").write_text(
                json.dumps({
                    "env_allowlist": ["LANG"],
                    "lanes": {
                        "lane-a": entry_a,
                        "lane-b": {"entry": entry_b, "env_allowlist": ["CUSTOM_REGION"]},
                    },
                }),
                encoding="utf-8",
            )
            self.assertEqual(ra.load_lane_entry("lane-a", config_dir=cfg), entry_a)
            self.assertEqual(ra.load_lane_entry("lane-a", env={"WORKRO_CONFIG_DIR": str(cfg)}), entry_a)
            self.assertEqual(ra.load_lane_config("lane-a", config_dir=cfg), (entry_a, frozenset({"LANG"})))
            self.assertEqual(
                ra.load_lane_config("lane-b", config_dir=cfg),
                (entry_b, frozenset({"LANG", "CUSTOM_REGION"})),
            )

    def test_rejects_relative_traversal_launchers_and_symlink_to_launcher(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            link_sh = root / "masked-entry"
            link_sh.symlink_to("/bin/sh")
            bad_entries = (
                None, 123, ["/opt/bin/entry"], "", "   ",
                "entry", "./entry", "bin/entry",
                "/opt/bin/../entry", "/opt/bin/entry/", " /opt/bin/entry", "/opt/bin/entry\n",
                "/bin/sh", "/bin/bash", "/bin/zsh", "/bin/dash", "/usr/bin/env",
                "/usr/bin/python", "/usr/bin/python3", "/usr/bin/python3.12",
                "/BIN/SH", "/usr/bin/Python3", str(link_sh),
            )
            for bad in bad_entries:
                with self.subTest(entry=bad):
                    with self.assertRaises(ValueError):
                        ra.validate_entry_path(bad)
                    with self.assertRaises(ValueError):
                        ra.submit(bad, spec, hdir)
                    with self.assertRaises(ValueError):
                        ra.watch(bad, "rem-1", hdir)

    def test_config_boundary_rejects_symlink_checkout_dup_keys_unknown_keys_and_bad_allowlist(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            cfg.mkdir()
            real = root / "real.json"
            real.write_text('{"lanes":{"lane-a":"/opt/workro/bin/dispatch"}}', encoding="utf-8")
            (cfg / "remote.json").symlink_to(real)
            with self.assertRaises(ConfigFileError):
                ra.load_lane_entry("lane-a", config_dir=cfg)
            (cfg / "remote.json").unlink()
            (cfg / "remote.json").write_text('{"lanes":{"lane-a":"/opt/a","lane-a":"/opt/b"}}', encoding="utf-8")
            with self.assertRaises(ConfigFileError):
                ra.load_lane_entry("lane-a", config_dir=cfg)
            for bad_doc in (
                '{"lanes":{"lane-a":"./relative"}}',
                '{"lanes":{"lane-b":"/opt/workro/bin/dispatch"}}',
                '{"lanes":{"lane-a":"/opt/workro/bin/dispatch"},"extra":1}',
                '{"lanes":{"lane-a":{"entry":"/opt/workro/bin/dispatch","extra":1}}}',
                '{"lanes":{"lane-a":"/opt/workro/bin/dispatch"},"env_allowlist":["BAD=NAME"]}',
                '{"lanes":{"lane-a":"/opt/workro/bin/dispatch"},"env_allowlist":"LANG"}',
                '{"lanes":{"lane-a":{"entry":"/opt/workro/bin/dispatch","env_allowlist":["*"]}}}',
            ):
                with self.subTest(doc=bad_doc):
                    (cfg / "remote.json").write_text(bad_doc, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        ra.load_lane_config("lane-a", config_dir=cfg)
            sub = cfg / "sub"
            sub.mkdir()
            (sub / "remote.json").write_text('{"lanes":{"lane-a":"/opt/workro/bin/dispatch"}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                ra.load_lane_entry("lane-a", config_dir=cfg, filename="../real.json")
            with self.assertRaises(ValueError):
                ra.load_lane_entry("lane-a", config_dir=cfg, filename="sub/remote.json")
            checkout_cfg = Path(__file__).resolve().parents[1] / "config"
            with self.assertRaises(ConfigFileError):
                ra.load_lane_entry("lane-a", config_dir=checkout_cfg, filename="lanes.json")

    def test_rejects_invalid_spec_args_timeout_cap_env_codes_handles_and_hdir_without_invoking(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            log = root / "ran.log"
            entry = _write_script(root, "entry", f'echo ran >> "{log}"\necho handle=rem-never')
            spec = _write_spec(root)
            spec_link = root / "spec-link.md"
            spec_link.symlink_to(spec)
            hdir = root / "handles"
            hdir_link = root / "handles-link"
            hdir.mkdir()
            hdir_link.symlink_to(hdir)

            for bad_spec in (root / "missing.md", root, spec_link, "", "a\x00b"):
                with self.subTest(bad_spec=bad_spec):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, bad_spec, hdir)
            for bad_args in ("--flag", b"--flag", [123], ["ok", "bad\x00arg"]):
                with self.subTest(bad_args=bad_args):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir, args=bad_args)
            for bad_timeout in (0, -1, True, False, float("nan"), float("inf"), "5"):
                with self.subTest(bad_timeout=bad_timeout):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir, timeout=bad_timeout)
            for bad_cap in (0, -10, True, False, 12.5, "1024"):
                with self.subTest(bad_cap=bad_cap):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir, max_output_bytes=bad_cap)
                    with self.assertRaises(ValueError):
                        ra.watch(entry, "rem-1", max_output_bytes=bad_cap)
            for bad_allow in ("PATH", b"PATH", [""], ["1BAD"], ["A=B"], ["*"], [123]):
                with self.subTest(bad_allow=bad_allow):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir, env_allowlist=bad_allow)
            with self.assertRaises(ValueError):
                ra.submit(entry, spec, hdir, env="not-a-dict")  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                ra.submit(entry, spec, hdir, env={"PATH": "/usr/bin", "KEEP": "bad\x00val"}, env_allowlist=["KEEP"])
            for bad_codes in ([0], [-1], [124], [128], [True], ["64"]):
                with self.subTest(bad_codes=bad_codes):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir, failed_codes=bad_codes)
            for bad_id in ("", "../x", "-flag", "a b", "a/b", "a..b", None, 12):
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(ValueError):
                        ra.validate_handle(bad_id)
            for bad_hdir in (hdir_link, spec, "", "a\x00b"):
                with self.subTest(bad_hdir=bad_hdir):
                    with self.assertRaises(ValueError):
                        ra.submit(entry, spec, hdir if False else bad_hdir)
            self.assertFalse(log.exists())


class TestTimeoutValidationBounds(unittest.TestCase):
    OVERSIZED = (10**400, -10**400, 1e300, ra.MAX_TIMEOUT_S + 1, float(10**18), -1e300)

    def test_max_timeout_constant(self) -> None:
        self.assertEqual(ra.MAX_TIMEOUT_S, 86400.0)

    def test_validate_timeout_rejects_huge_and_out_of_range_with_value_error(self) -> None:
        bad = self.OVERSIZED + (0, 0.0, -1, -0.5, True, False, float("nan"), float("inf"), float("-inf"), "5", None, [5], 1j)
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    ra.validate_timeout(value)
                self.assertNotIsInstance(ctx.exception, OverflowError)
                self.assertEqual(str(ctx.exception), "timeout must be a positive finite number")

    def test_validate_timeout_returns_float_for_valid_values_including_boundary(self) -> None:
        for value, expected in ((1, 1.0), (0.15, 0.15), (60, 60.0), (ra.MAX_TIMEOUT_S, 86400.0), (86400, 86400.0), (1e-9, 1e-9)):
            with self.subTest(value=value):
                out = ra.validate_timeout(value)
                self.assertIs(type(out), float)
                self.assertEqual(out, expected)

    def test_validate_timeout_custom_max(self) -> None:
        self.assertEqual(ra.validate_timeout(5, max_timeout_s=5), 5.0)
        self.assertEqual(ra.validate_timeout(2.5, max_timeout_s=10.0), 2.5)
        self.assertEqual(ra.validate_timeout(100000, max_timeout_s=1e6), 100000.0)
        for value in (5.0001, 6, 10**400):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ra.validate_timeout(value, max_timeout_s=5)
        for bad_max in (0, -1, True, False, float("nan"), float("inf"), 10**400, -10**400, "10", None):
            with self.subTest(bad_max=bad_max):
                with self.assertRaises(ValueError) as ctx:
                    ra.validate_timeout(1, max_timeout_s=bad_max)
                self.assertNotIsInstance(ctx.exception, OverflowError)

    def test_submit_and_watch_reject_oversized_timeouts_without_invoking_entry(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            log = root / "ran.log"
            entry = _write_script(root, "entry", f'echo ran >> "{log}"\necho handle=rem-never')
            spec = _write_spec(root)
            hdir = root / "handles"
            for value in self.OVERSIZED:
                with self.subTest(value=value):
                    with self.assertRaises(ValueError) as ctx:
                        ra.submit(entry, spec, hdir, timeout=value, task_id="task-big")
                    self.assertNotIsInstance(ctx.exception, OverflowError)
                    with self.assertRaises(ValueError) as ctx:
                        ra.watch(entry, "rem-1", hdir, timeout=value)
                    self.assertNotIsInstance(ctx.exception, OverflowError)
            self.assertFalse(log.exists())
            self.assertEqual(ra.list_handles(hdir), [])

    def test_submit_and_watch_accept_boundary_and_valid_int_float_timeouts(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            sub_entry = _write_script(root, "sub", 'printf "handle=rem-tmo-%s\\n" "$2"')
            watch_entry = _write_script(root, "w", 'printf "status=done\\n"')
            for idx, value in enumerate((ra.MAX_TIMEOUT_S, 86400, 30, 12.5)):
                with self.subTest(value=value):
                    res = ra.submit(sub_entry, spec, hdir, args=[str(idx)], timeout=value)
                    self.assertEqual((res.state, res.handle), ("accepted", f"rem-tmo-{idx}"))
                    w = ra.watch(watch_entry, res.handle, hdir, timeout=value)
                    self.assertEqual((w.state, w.reason), ("done", "done"))


class TestNoShellEnvAllowlistAndOutputCap(unittest.TestCase):
    def test_args_passed_as_list_without_shell_expansion(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            args_log = root / "argv.txt"
            pwn = root / "pwned"
            entry = _write_script(
                root,
                "capture-args",
                f'for a in "$@"; do printf "%s\\n" "$a" >> "{args_log}"; done\nprintf \'{{"handle":"rem-argv-1"}}\\n\'',
            )
            extra = [f"; touch {pwn}", "$(echo nope)", "two words", "--opt=a|b&c"]
            res = ra.submit(entry, spec, hdir, args=extra)
            self.assertEqual(res.state, "accepted")
            self.assertEqual(res.handle, "rem-argv-1")
            self.assertFalse(res.can_redispatch)
            self.assertFalse(pwn.exists())
            recorded = args_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(recorded, [str(spec.resolve()), *extra])

    def test_minimal_env_allowlist_forwards_only_path_and_config_names_for_submit_and_watch(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            cfg.mkdir()
            spec = _write_spec(root)
            hdir = root / "handles"
            sub_env_log = root / "sub-env.txt"
            watch_env_log = root / "watch-env.txt"
            sub_entry = _write_script(root, "sub-env", f'env > "{sub_env_log}"\nprintf "handle=rem-env-1\\n"')
            watch_entry = _write_script(root, "watch-env", f'env > "{watch_env_log}"\nprintf "status=done\\n"')
            (cfg / "remote.json").write_text(
                json.dumps({"lanes": {"lane-a": {"entry": sub_entry, "env_allowlist": ["ALLOWED_CFG_VAR"]}}}),
                encoding="utf-8",
            )
            entry_path, allow = ra.load_lane_config("lane-a", config_dir=cfg)
            ambient = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "ALLOWED_CFG_VAR": "from-config",
                "AMBIENT_SESSION_VAR": "must-drop-1",
                "AMBIENT_EXTRA_VAR": "must-drop-2",
            }
            # Submit with config allowlist forwards ONLY PATH + ALLOWED_CFG_VAR.
            res = ra.submit(entry_path, spec, hdir, env=ambient, env_allowlist=allow)
            self.assertEqual(res.state, "accepted")
            sub_dumped = sub_env_log.read_text(encoding="utf-8")
            self.assertIn("PATH=", sub_dumped)
            self.assertIn("ALLOWED_CFG_VAR=from-config", sub_dumped)
            self.assertNotIn("AMBIENT_SESSION_VAR=", sub_dumped)
            self.assertNotIn("AMBIENT_EXTRA_VAR=", sub_dumped)

            # Watch with default allowlist forwards ONLY PATH (drops even ALLOWED_CFG_VAR when not allowlisted).
            w_res = ra.watch(watch_entry, "rem-env-1", hdir, env=ambient)
            self.assertEqual(w_res.state, "done")
            watch_dumped = watch_env_log.read_text(encoding="utf-8")
            self.assertIn("PATH=", watch_dumped)
            self.assertNotIn("ALLOWED_CFG_VAR=", watch_dumped)
            self.assertNotIn("AMBIENT_SESSION_VAR=", watch_dumped)
            self.assertNotIn("AMBIENT_EXTRA_VAR=", watch_dumped)

            # Explicit allowlist on watch forwards ONLY PATH + explicit name.
            w_res2 = ra.watch(watch_entry, "rem-env-1", hdir, env=ambient, env_allowlist=("ALLOWED_CFG_VAR",))
            self.assertEqual(w_res2.state, "done")
            watch_dumped2 = watch_env_log.read_text(encoding="utf-8")
            self.assertIn("ALLOWED_CFG_VAR=from-config", watch_dumped2)
            self.assertNotIn("AMBIENT_SESSION_VAR=", watch_dumped2)

    def test_output_size_cap_enforced_for_submit_and_watch_without_redispatch(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            # Exact-cap valid output succeeds (64 bytes exact).
            exact_payload = '{"handle":"rem-cap-ok"}' + (" " * (64 - len('{"handle":"rem-cap-ok"}')))
            exact_entry = _write_script(root, "exact-cap", 'printf "%s" "$2"')
            ok_res = ra.submit(exact_entry, spec, hdir, args=[exact_payload], max_output_bytes=64)
            self.assertEqual(ok_res.state, "accepted")
            self.assertEqual(ok_res.handle, "rem-cap-ok")

            # Over-cap submit output (65 bytes > 64) -> unknown, task placeholder KEPT, second submit refused!
            c_over = root / "over-count.txt"
            noisy_sub = _write_script(
                root,
                "noisy-sub",
                f'echo 1 >> "{c_over}"\nprintf "%s" "$2"',
            )
            over_payload = '{"handle":"rem-over"}' + (" " * 50)
            r1 = ra.submit(noisy_sub, spec, hdir, args=[over_payload], task_id="task-cap", max_output_bytes=64)
            self.assertEqual(r1.state, "unknown")
            self.assertEqual(r1.reason, "output_too_large")
            self.assertFalse(r1.can_redispatch)
            r2 = ra.submit(noisy_sub, spec, hdir, args=['{"handle":"rem-over-2"}'], task_id="task-cap", max_output_bytes=64)
            self.assertEqual(r2.state, "unknown")
            self.assertFalse(r2.invoked)
            self.assertFalse(r2.can_redispatch)
            self.assertEqual(len(c_over.read_text(encoding="utf-8").splitlines()), 1)

            # Over-cap watch output -> needs_human (never done, never re-dispatch).
            noisy_watch = _write_script(root, "noisy-watch", 'printf \'{"status":"done"}\'; printf "%080d" 0')
            w_res = ra.watch(noisy_watch, "rem-cap-ok", hdir, max_output_bytes=64)
            self.assertEqual(w_res.state, "needs_human")
            self.assertEqual(w_res.reason, "output_too_large")
            self.assertFalse(w_res.can_redispatch)


class TestSubmitThreeStateMapping(unittest.TestCase):
    def test_accepted_strict_json_and_kv_outputs(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            emit = _write_script(root, "emit-ok", 'printf "%s" "$2"')
            cases = [
                ("json-handle", '{"handle":"rem-a1","extra":1}\n', "rem-a1"),
                ("json-id-status", '{"id":"rem-a2","status":"accepted","submitted":true}\n', "rem-a2"),
                ("kv-handle", "handle=rem-a3 lane=lane-a\n", "rem-a3"),
                ("kv-terminal", "terminal=rem-a4 branch=feat-a\n", "rem-a4"),
            ]
            for name, payload, expected in cases:
                with self.subTest(case=name):
                    res = ra.submit(emit, spec, hdir, args=[payload])
                    self.assertEqual(res.state, "accepted")
                    self.assertEqual(res.handle, expected)
                    self.assertEqual(res.rc, 0)
                    self.assertFalse(res.can_redispatch)
                    self.assertTrue(res.registered)
            self.assertEqual([r["handle"] for r in ra.list_handles(hdir)], ["rem-a1", "rem-a2", "rem-a3", "rem-a4"])

    def test_post_submit_register_failure_keeps_accepted_and_never_redispatches(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            hdir.mkdir()
            log = root / "calls.log"
            entry = _write_script(
                root,
                "chmod-after-claim",
                f'echo 1 >> "{log}"\nchmod 0555 "{hdir}"\nprintf "handle=rem-ro-1\\n"',
            )
            try:
                res = ra.submit(entry, spec, hdir, task_id="task-ro")
                self.assertEqual(res.state, "accepted")
                self.assertEqual(res.handle, "rem-ro-1")
                self.assertFalse(res.can_redispatch)
                self.assertFalse(res.registered)
                self.assertEqual(res.reason, "accepted_register_warn")
            finally:
                hdir.chmod(0o755)
            res2 = ra.submit(entry, spec, hdir, task_id="task-ro")
            self.assertFalse(res2.invoked)
            self.assertFalse(res2.can_redispatch)
            self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)

    def test_failed_requires_explicit_structured_not_submitted_and_failed_rc(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            absent_hdir = root / "absent-handles"
            self.assertEqual(ra.list_handles(absent_hdir), [])
            self.assertFalse(absent_hdir.exists())

            emit = _write_script(root, "fail-structured", 'printf "%s" "$2"; exit "$3"')
            # Every code in DEFAULT_FAILED_RCS with explicit structured not-submitted -> failed (safe to re-dispatch).
            for code in sorted(ra.DEFAULT_FAILED_RCS):
                with self.subTest(rc=code):
                    res = ra.submit(emit, spec, hdir, args=['{"submitted":false}\n', str(code)], task_id=f"task-f-{code}")
                    self.assertEqual(res.state, "failed")
                    self.assertIsNone(res.handle)
                    self.assertEqual(res.rc, code)
                    self.assertTrue(res.can_redispatch)
                    self.assertFalse(res.registered)

            # Accepted structured not-submitted forms + generator failed_codes.
            for payload in (
                "submitted=false\n",
                "status=not_submitted\n",
                '{"submitted":false,"status":"rejected"}\n',
                '{"submitted":false,"state":"not_submitted"}\n',
            ):
                with self.subTest(payload=payload):
                    res = ra.submit(emit, spec, hdir, args=[payload, "64"], failed_codes=(c for c in (64, 65)))
                    self.assertEqual(res.state, "failed")
                    self.assertTrue(res.can_redispatch)

            # Non-existent and non-executable entries never executed -> definite failed.
            non_exec = _write_script(root, "non-exec", "echo handle=rem-no", executable=False)
            for path in (str(root / "missing-entry"), non_exec):
                with self.subTest(entry=path):
                    res = ra.submit(path, spec, hdir, task_id="task-exec-fail")
                    self.assertEqual(res.state, "failed")
                    self.assertTrue(res.can_redispatch)
                    self.assertEqual(res.reason, "entry_exec_failed")
            self.assertEqual(ra.list_handles(hdir), [])

    def test_ambiguous_or_contradictory_failed_rc_maps_to_unknown_and_blocks_second_submit(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            cases = [
                ("rc2-receipt-pending", "receipt pending\n", "2"),
                ("rc2-status-accepted", "status=accepted\n", "2"),
                ("rc2-submitted-false-status-accepted-json", '{"submitted":false,"status":"accepted"}\n', "2"),
                ("rc2-submitted-false-status-accepted-kv", "submitted=false status=accepted\n", "2"),
                ("rc2-empty", "", "2"),
                ("rc2-mixed-prose", "receipt pending\nsubmitted=false\n", "2"),
                ("rc2-not-submitted-but-true", '{"status":"not_submitted","submitted":true}\n', "2"),
                ("rc2-submitted-nonbool", '{"submitted":"false"}\n', "2"),
                ("rc2-status-failed-no-flag", '{"status":"failed"}\n', "2"),
                ("rc2-conflict-status-state", '{"submitted":false,"status":"rejected","state":"accepted"}\n', "2"),
                ("rc64-handle-emitted", "submitted=false handle=rem-u3\n", "64"),
                ("rc64-wake-unarmed", "submitted=false wake=unarmed\n", "64"),
                ("rc5-unlisted-even-if-not-submitted", '{"submitted":false}\n', "5"),
            ]
            for idx, (name, payload, code) in enumerate(cases):
                with self.subTest(case=name):
                    counter = root / f"count-{idx}.txt"
                    entry = _write_script(root, f"amb-{idx}", f'echo 1 >> "{counter}"\nprintf "%s" "$2"; exit "$3"')
                    tid = f"task-amb-{idx}"
                    r1 = ra.submit(entry, spec, hdir, args=[payload, code], task_id=tid)
                    self.assertEqual(r1.state, "unknown")
                    self.assertFalse(r1.can_redispatch)
                    self.assertTrue(r1.invoked)
                    # Second submit of the same task_id MUST be refused: entry invoked strictly ONCE!
                    r2 = ra.submit(entry, spec, hdir, args=['{"handle":"rem-never"}', "0"], task_id=tid)
                    self.assertEqual(r2.state, "unknown")
                    self.assertFalse(r2.invoked)
                    self.assertFalse(r2.can_redispatch)
                    self.assertEqual(r2.reason, "prior_unknown")
                    self.assertEqual(len(counter.read_text(encoding="utf-8").splitlines()), 1)

    def test_timeouts_signals_unparsable_unlisted_rc_and_contradictory_rc0_map_to_unknown(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"

            slow = _write_script(root, "slow", "exec sleep 5")
            r_to = ra.submit(slow, spec, hdir, timeout=0.15)
            self.assertEqual(r_to.state, "unknown")
            self.assertIsNone(r_to.rc)
            self.assertFalse(r_to.can_redispatch)
            self.assertEqual(r_to.reason, "timeout")

            sig = _write_script(root, "sigterm", "kill -TERM $$")
            r_sig = ra.submit(sig, spec, hdir)
            self.assertEqual(r_sig.state, "unknown")
            self.assertLess(r_sig.rc, 0)
            self.assertFalse(r_sig.can_redispatch)
            self.assertEqual(r_sig.reason, "signal")

            exit_entry = _write_script(root, "exit-code", 'exit "$2"')
            for code, expected_reason in ((124, "timeout"), (130, "signal"), (137, "signal"), (143, "signal")):
                with self.subTest(code=code):
                    r = ra.submit(exit_entry, spec, hdir, args=[str(code)])
                    self.assertEqual(r.state, "unknown")
                    self.assertEqual(r.rc, code)
                    self.assertFalse(r.can_redispatch)
                    self.assertEqual(r.reason, expected_reason)

            for code in (1, 5, 6, 7, 9, 12, 42, 99):
                with self.subTest(unlisted_rc=code):
                    r = ra.submit(exit_entry, spec, hdir, args=[str(code)])
                    self.assertEqual(r.state, "unknown")
                    self.assertEqual(r.rc, code)
                    self.assertFalse(r.can_redispatch)
                    self.assertEqual(r.reason, "unknown_rc")

            emit = _write_script(root, "emit-out", 'printf "%s" "$2"; exit "${3:-0}"')
            bad_rc0 = [
                ("empty", ""),
                ("prose", "submitted ok without structured handle\n"),
                ("mixed-warn-prose", "WARN: ledger busy\nhandle=rem-mixed\n"),
                ("corrupt-json", '{"handle":"rem-1"'),
                ("dup-json", '{"handle":"rem-1","handle":"rem-2"}\n'),
                ("non-str-json", '{"handle":123}\n'),
                ("conflict-json", '{"handle":"rem-1","id":"rem-2"}\n'),
                ("conflict-kv", "handle=rem-1\nhandle=rem-2\n"),
                ("bad-handle-dotdot", "handle=rem..bad\n"),
                ("bad-handle-dash", "handle=-evil\n"),
                ("empty-kv", "handle=\n"),
                ("rc0-submitted-false", '{"handle":"rem-c1","submitted":false}\n'),
                ("rc0-status-failed", '{"handle":"rem-c2","status":"not_submitted"}\n'),
                ("rc0-conflict-status", '{"handle":"rem-c3","status":"accepted","state":"failed"}\n'),
                ("rc0-wake-unarmed", "handle=rem-u1 wake=unarmed\n"),
            ]
            for name, payload in bad_rc0:
                with self.subTest(rc0_bad=name):
                    r = ra.submit(emit, spec, hdir, args=[payload])
                    self.assertEqual(r.state, "unknown")
                    self.assertFalse(r.can_redispatch)

            bad_utf8 = _write_script(root, "bad-utf8", "printf '\\377\\376'")
            r_utf8 = ra.submit(bad_utf8, spec, hdir)
            self.assertEqual(r_utf8.state, "unknown")
            self.assertEqual(r_utf8.reason, "invalid_utf8")
            self.assertFalse(r_utf8.can_redispatch)


class TestNoRedispatchAndIdempotency(unittest.TestCase):
    def test_failed_allows_retry_while_unknown_and_accepted_block_redispatch(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"

            # 1. Explicit structured failed -> retry IS invoked and succeeds.
            c_fail = root / "fail-count.txt"
            flaky = _write_script(
                root,
                "fail-then-ok",
                f'echo x >> "{c_fail}"\n'
                f'n=$(wc -l < "{c_fail}")\n'
                'if [ "$n" -eq 1 ]; then printf \'{"submitted":false}\\n\'; exit 64; fi\n'
                'printf "handle=rem-retry-ok\\n"',
            )
            r1 = ra.submit(flaky, spec, hdir, task_id="task-retry")
            self.assertEqual(r1.state, "failed")
            self.assertTrue(r1.can_redispatch)
            r2 = ra.submit(flaky, spec, hdir, task_id="task-retry")
            self.assertEqual(r2.state, "accepted")
            self.assertEqual(r2.handle, "rem-retry-ok")
            self.assertFalse(r2.can_redispatch)
            self.assertEqual(len(c_fail.read_text(encoding="utf-8").splitlines()), 2)

            # 2. Accepted -> subsequent submit MUST NOT re-invoke entry.
            r3 = ra.submit(flaky, spec, hdir, task_id="task-retry")
            self.assertEqual(r3.state, "accepted")
            self.assertEqual(r3.handle, "rem-retry-ok")
            self.assertFalse(r3.invoked)
            self.assertFalse(r3.can_redispatch)
            self.assertEqual(r3.reason, "already_accepted")
            self.assertEqual(len(c_fail.read_text(encoding="utf-8").splitlines()), 2)

            # 3. Unknown -> subsequent submit MUST NOT re-invoke entry.
            c_unk = root / "unk-count.txt"
            ambiguous = _write_script(root, "ambiguous", f'echo x >> "{c_unk}"\nexit 5')
            ok_entry = _write_script(root, "ok-entry", f'echo x >> "{c_unk}"\nprintf "handle=rem-dup-bad\\n"')
            u1 = ra.submit(ambiguous, spec, hdir, task_id="task-unk")
            self.assertEqual(u1.state, "unknown")
            self.assertFalse(u1.can_redispatch)
            u2 = ra.submit(ok_entry, spec, hdir, task_id="task-unk")
            self.assertEqual(u2.state, "unknown")
            self.assertFalse(u2.invoked)
            self.assertFalse(u2.can_redispatch)
            self.assertEqual(u2.reason, "prior_unknown")
            self.assertEqual(len(c_unk.read_text(encoding="utf-8").splitlines()), 1)

    def test_corrupt_task_record_fails_closed_before_invoking(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            hdir.mkdir()
            (hdir / ".task.task-corrupt.json").write_text('{"state":"bogus"}', encoding="utf-8")
            log = root / "corrupt-ran.log"
            entry = _write_script(root, "entry", f'echo 1 >> "{log}"\nprintf "handle=rem-c1\\n"')
            with self.assertRaises(ValueError):
                ra.submit(entry, spec, hdir, task_id="task-corrupt")
            self.assertFalse(log.exists())

    def test_idempotent_registration_same_handle_twice_and_concurrent(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            self.assertTrue(ra.register_handle(hdir, "rem-idem-1"))
            self.assertFalse(ra.register_handle(hdir, "rem-idem-1"))
            self.assertEqual(len(ra.list_handles(hdir)), 1)

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: ra.register_handle(hdir, "rem-race-1"), range(16)))
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 15)
            self.assertEqual([r["handle"] for r in ra.list_handles(hdir)], ["rem-idem-1", "rem-race-1"])

            same = _write_script(root, "same-handle", 'printf "handle=rem-same-1\\n"')
            self.assertEqual(ra.submit(same, spec, hdir).state, "accepted")
            self.assertEqual(ra.submit(same, spec, hdir).state, "accepted")
            handles = [r["handle"] for r in ra.list_handles(hdir)]
            self.assertEqual(handles.count("rem-same-1"), 1)

            c_conc = root / "conc.log"
            slow_ok = _write_script(root, "slow-ok", f'echo 1 >> "{c_conc}"\nsleep 0.05\nprintf "handle=rem-conc-1\\n"')
            with ThreadPoolExecutor(max_workers=6) as pool:
                outs = list(pool.map(lambda _: ra.submit(slow_ok, spec, hdir, task_id="task-conc"), range(6)))
            self.assertEqual(sum(1 for o in outs if o.invoked), 1)
            self.assertEqual(len(c_conc.read_text(encoding="utf-8").splitlines()), 1)

            with self.assertRaises(ValueError):
                ra.register_handle(hdir, "rem-bad-st", state="failed")
            bad_link = hdir / "rem-link.json"
            bad_link.symlink_to(hdir / "rem-idem-1.json")
            with self.assertRaises(ValueError):
                ra.register_handle(hdir, "rem-link")
            with self.assertRaises(ValueError):
                ra._write_json(bad_link, {"handle": "rem-link", "state": "accepted"}, exclusive=False)
            (hdir / "rem-corrupt.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ConfigFileError):
                ra.register_handle(hdir, "rem-corrupt")


class TestWatchMappingAndAcceptedThenTimedOut(unittest.TestCase):
    def test_map_watch_result_three_states_and_strict_rc0_status_required(self) -> None:
        # done requires explicit structured done status on rc=0.
        for stdout in (
            "status=done",
            "handle=rem-1 status=done",
            '{"status":"completed"}',
            '{"state":"returned","head":"abc1234"}',
        ):
            with self.subTest(done_stdout=stdout):
                res = ra.map_watch_result("rem-1", 0, stdout)
                self.assertEqual(res.state, "done")
                self.assertFalse(res.can_redispatch)

        # rc=0 with empty, missing status, or unstructured prose -> needs_human, NEVER done!
        for missing_or_unstructured, expected_reason in (
            ("", "missing_status"),
            ("   \n", "missing_status"),
            ("handle=rem-1 head=abc1234", "missing_status"),
            ("{}", "missing_status"),
            ("all done", "unparsable_output"),
            ("receipt pending", "unparsable_output"),
            ("status=done\nextra unstructured prose", "unparsable_output"),
        ):
            with self.subTest(rc0_strict=missing_or_unstructured):
                res = ra.map_watch_result("rem-1", 0, missing_or_unstructured)
                self.assertEqual(res.state, "needs_human")
                self.assertEqual(res.reason, expected_reason)
                self.assertFalse(res.can_redispatch)

        # still_running
        for rc, stdout in (
            (75, ""),
            (0, "status=still_running"),
            (0, "status=running"),
            (0, '{"status":"pending"}'),
            (0, '{"state":"in_progress"}'),
            (0, "status=watching"),
        ):
            with self.subTest(running=(rc, stdout)):
                res = ra.map_watch_result("rem-1", rc, stdout)
                self.assertEqual(res.state, "still_running")
                self.assertFalse(res.can_redispatch)
        self.assertEqual(ra.map_watch_result("rem-1", 76, still_running_codes=(76,)).state, "still_running")

        # needs_human: explicit human-hold/error/timeout codes, signals, unlisted rc, corrupt/unarmed output
        for rc in sorted(ra.NEEDS_HUMAN_RCS) + [-15, 130, 137, 143, 42]:
            with self.subTest(human_rc=rc):
                res = ra.map_watch_result("rem-1", rc)
                self.assertEqual(res.state, "needs_human")
                self.assertFalse(res.can_redispatch)
        self.assertEqual(ra.map_watch_result("rem-1", None, timed_out=True).state, "needs_human")
        for bad_out in (
            "wake=unarmed",
            '{"status":"done","wake":"unarmed"}',
            "{corrupt",
            '{"status":"done","status":"running"}',
            '{"status":"done","state":"running"}',
            "status=mystery",
            "status=needs_human",
        ):
            with self.subTest(bad_out=bad_out):
                res = ra.map_watch_result("rem-1", 0, bad_out)
                self.assertEqual(res.state, "needs_human")
                self.assertFalse(res.can_redispatch)

        for bad_codes in ([0], [124], [20], [24], [13], [-1], [128], [True]):
            with self.subTest(bad_running_codes=bad_codes):
                with self.assertRaises(ValueError):
                    ra.map_watch_result("rem-1", 0, still_running_codes=bad_codes)
        with self.assertRaises(ValueError):
            ra.map_watch_result("rem-1", True)

    def test_watch_entry_rejects_symlink_unstructured_rc0_missing_and_bad_utf8(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            hdir = root / "handles"
            hdir.mkdir()
            target = root / "target.txt"
            target.write_text("dummy", encoding="utf-8")

            # Symlinked handle record fails closed BEFORE running watcher.
            ran = root / "sym-watch-ran.log"
            w_sym = _write_script(root, "w-sym", f'echo 1 >> "{ran}"\nprintf "status=done\\n"')
            (hdir / "rem-sym.json").symlink_to(target)
            with self.assertRaises(ConfigFileError):
                ra.watch(w_sym, "rem-sym", hdir)
            self.assertFalse(ran.exists())

            # Watcher returning rc=0 with empty or unstructured output -> needs_human, NEVER done!
            w_empty = _write_script(root, "w-empty", "true")
            w_prose = _write_script(root, "w-prose", 'printf "looks finished\\n"')
            self.assertEqual(ra.watch(w_empty, "rem-1").state, "needs_human")
            self.assertEqual(ra.watch(w_prose, "rem-1").state, "needs_human")

            # Missing watcher and invalid UTF-8 watcher stdout map to needs_human (never re-dispatch).
            w_miss = ra.watch(str(root / "no-such-watcher"), "rem-1")
            self.assertEqual(w_miss.state, "needs_human")
            self.assertFalse(w_miss.can_redispatch)
            w_bad_utf8 = _write_script(root, "w-bad-utf8", "printf '\\377\\376'")
            w_utf8 = ra.watch(w_bad_utf8, "rem-1")
            self.assertEqual(w_utf8.state, "needs_human")
            self.assertEqual(w_utf8.reason, "invalid_utf8")
            self.assertFalse(w_utf8.can_redispatch)

    def test_accepted_then_timed_out_never_causes_redispatch(self) -> None:
        with config_test_dir() as tmp:
            root = Path(tmp)
            spec = _write_spec(root)
            hdir = root / "handles"
            dispatch_log = root / "dispatch-count.txt"
            dispatcher = _write_script(root, "dispatch-once", f'echo 1 >> "{dispatch_log}"\nprintf \'{{"handle":"rem-e2e-1"}}\\n\'')
            watch_ttl = _write_script(root, "watch-ttl", "exit 124")
            watch_hang = _write_script(root, "watch-hang", "exec sleep 5")

            sub = ra.submit(dispatcher, spec, hdir, task_id="task-e2e")
            self.assertEqual(sub.state, "accepted")
            self.assertEqual(sub.handle, "rem-e2e-1")
            self.assertFalse(sub.can_redispatch)

            w_ttl = ra.watch(watch_ttl, sub.handle, hdir)
            self.assertEqual(w_ttl.state, "needs_human")
            self.assertEqual(w_ttl.rc, 124)
            self.assertEqual(w_ttl.reason, "timeout")
            self.assertFalse(w_ttl.can_redispatch)

            w_hang = ra.watch(watch_hang, sub.handle, hdir, timeout=0.15)
            self.assertEqual(w_hang.state, "needs_human")
            self.assertIsNone(w_hang.rc)
            self.assertEqual(w_hang.reason, "timeout")
            self.assertFalse(w_hang.can_redispatch)

            records = ra.list_handles(hdir)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["handle"], "rem-e2e-1")
            self.assertEqual(records[0]["state"], "accepted")
            self.assertEqual(records[0]["watch_state"], "needs_human")

            again = ra.submit(dispatcher, spec, hdir, task_id="task-e2e")
            self.assertEqual(again.state, "accepted")
            self.assertEqual(again.handle, "rem-e2e-1")
            self.assertFalse(again.invoked)
            self.assertFalse(again.can_redispatch)
            self.assertEqual(len(dispatch_log.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
