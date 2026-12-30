"""Deterministic synthetic tests for live-board.json validation and the atomic routing config store."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import unittest

from tests import config_test_dir
from tests.synthetic_shapes import mail_address, private_host, tailnet_host
from workro import ops_config

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "config"
STORE_PATH = REPO_ROOT / "scripts" / "live-board" / "routing_config_store.py"
_SYNTH_SK = "sk" + "-" + "synth0000000000000000"
_FROZEN_CLOCK = 1_700_000_000.0


def _load_store_module():
    spec = importlib.util.spec_from_file_location("live_board_routing_config_store", STORE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load_store_module()
RoutingConfigError = store_mod.RoutingConfigError


def _stub(path: Path, body: str, mode: int = 0o755) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(mode)
    return path


def _write_private(path: Path, data, mode: int = 0o600) -> None:
    raw = data if isinstance(data, bytes) else (
        data if isinstance(data, str) else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    path.write_bytes(raw)
    path.chmod(mode)


class _TmpBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = config_test_dir()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(mode=0o700)
        self.cfg_dir.chmod(0o700)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir(mode=0o755)


# ---------------------------------------------------------------------------
# ops_config: live-board.json
# ---------------------------------------------------------------------------

class LiveBoardConfigTest(_TmpBase):
    def setUp(self) -> None:
        super().setUp()
        self.workro_bin = _stub(self.bin_dir / "workro", "exit 0\n")
        self.orca_cmd = _stub(self.bin_dir / "orca", "exit 0\n")

    def doc(self, **changes):
        base = {
            "version": 1,
            "host_label": "host-local",
            "bind_host": "127.0.0.1",
            "port": 18030,
            "state_dir": str(self.root / "state" / "live-board"),
            "launchd_label": "org.example.aro.live-board",
            "workro_bin": str(self.workro_bin),
            "orca_cmd": str(self.orca_cmd),
            "local_bots": ["bot-alpha", "bot-beta"],
            "remote_bots": [{"bot": "bot-remote", "environment": "remote-host"}],
            "bot_repo_map": {"bot-alpha": "org/app-alpha", "bot-remote": "org/app-remote"},
            "plane_labels": {"local": "本机", "remote-a": "远端节点"},
            "allowed_hosts": [],
            "allowed_host_suffixes": [],
            "cache_ttl_s": 2.0,
            "collection_budget_s": 4.2,
        }
        base.update(changes)
        return base

    def write(self, doc, mode: int = 0o600) -> None:
        _write_private(self.cfg_dir / "live-board.json", doc, mode)

    def assert_rejects(self, doc, reason=None, field=None, secret=None, check_exec=True):
        with self.assertRaises(ops_config.OpsConfigError) as caught:
            ops_config.validate_live_board_config(doc, check_exec=check_exec)
        exc = caught.exception
        self.assertEqual(exc.filename, "live-board.json")
        if reason is not None:
            self.assertEqual(exc.reason, reason)
        if field is not None:
            self.assertEqual(exc.field, field)
        if secret is not None:
            self.assertNotIn(secret, str(exc))
        return exc

    # -- positive ---------------------------------------------------------

    def test_valid_file_loads_with_deterministic_digest(self):
        self.write(self.doc())
        first = ops_config.load_live_board_config(config_dir=self.cfg_dir)
        second = ops_config.load_live_board_config(env={"WORKRO_CONFIG_DIR": str(self.cfg_dir)})
        self.assertEqual(first, second)
        self.assertRegex(first["config_digest"], r"^[0-9a-f]{16}$")
        self.assertEqual(set(first) - {"config_digest"}, set(ops_config.ALLOWED_LIVE_BOARD_KEYS))
        changed = ops_config.validate_live_board_config(self.doc(port=18031))
        self.assertNotEqual(changed["config_digest"], first["config_digest"])
        self.assertEqual(
            ops_config.validate_live_board_config(self.doc(cache_ttl_s=2))["config_digest"], first["config_digest"],
        )

    def test_constants_are_exact(self):
        self.assertEqual(ops_config.ALLOWED_LIVE_BOARD_KEYS, frozenset({
            "version", "host_label", "bind_host", "port", "state_dir", "launchd_label", "workro_bin", "orca_cmd",
            "local_bots", "remote_bots", "bot_repo_map", "plane_labels", "allowed_hosts", "allowed_host_suffixes",
            "cache_ttl_s", "collection_budget_s",
        }))
        self.assertEqual(ops_config.ALLOWED_REMOTE_BOT_KEYS, frozenset({"bot", "environment"}))
        self.assertEqual(
            ops_config.CANONICAL_PLANE_IDS,
            ("local", "claude_cloud", "codex_cloud", "cursor_cloud", "agy_cloud", "agy_native_cloud", "remote-a", "vm_free", "vm_pro"),
        )

    def test_committed_example_validates_without_exec_check(self):
        raw = (EXAMPLES / "live-board.example.json").read_bytes()
        doc = json.loads(raw)
        self.assertEqual(stat.S_IMODE((EXAMPLES / "live-board.example.json").stat().st_mode) & 0o111, 0)
        first = ops_config.validate_live_board_config(doc, check_exec=False)
        self.assertEqual(first, ops_config.validate_live_board_config(json.loads(raw), check_exec=False))
        self.assertEqual(first["allowed_hosts"], [])
        self.assertEqual(first["allowed_host_suffixes"], [])
        self.assertEqual((first["port"], first["bind_host"]), (18030, "127.0.0.1"))
        self.assertIsNone(ops_config.sensitive_string_reason(raw.decode("utf-8")))

    def test_loopback_bind_hosts_and_empty_collections(self):
        for raw, want in (("127.0.0.1", "127.0.0.1"), ("::1", "::1"), ("localhost", "localhost"), ("LocalHost", "localhost")):
            self.assertEqual(ops_config.validate_live_board_config(self.doc(bind_host=raw))["bind_host"], want)
        out = ops_config.validate_live_board_config(
            self.doc(local_bots=[], remote_bots=[], bot_repo_map={}, plane_labels={}))
        self.assertEqual((out["local_bots"], out["remote_bots"], out["bot_repo_map"], out["plane_labels"]), ([], [], {}, {}))

    def test_unicode_names_and_private_runtime_hosts_accepted(self):
        hosts = ["board.example.org", "localhost", "127.0.0.1", "::1", private_host("board"), tailnet_host("board")]
        suffixes = ["example.org", tailnet_host("tail7", "")]
        out = ops_config.validate_live_board_config(self.doc(
            local_bots=["看板机器人", "bot β"],
            remote_bots=[{"bot": "远端机器人", "environment": "remote-host"}],
            bot_repo_map={"看板机器人": "org/app_alpha.v2"},
            plane_labels={plane: "平面 " + str(i) for i, plane in enumerate(ops_config.CANONICAL_PLANE_IDS)},
            allowed_hosts=hosts, allowed_host_suffixes=suffixes,
        ))
        self.assertEqual(out["local_bots"], ["看板机器人", "bot β"])
        self.assertEqual(out["allowed_hosts"], hosts)
        self.assertEqual(out["allowed_host_suffixes"], suffixes)
        self.assertEqual(len(out["plane_labels"]), 9)

    def test_number_bounds_accepted(self):
        for ttl, budget in ((0.5, 0.5), (60, 30), (60.0, 30.0), (1, 1)):
            out = ops_config.validate_live_board_config(self.doc(cache_ttl_s=ttl, collection_budget_s=budget))
            self.assertEqual((out["cache_ttl_s"], out["collection_budget_s"]), (float(ttl), float(budget)))
        for port in (1, 65535):
            self.assertEqual(ops_config.validate_live_board_config(self.doc(port=port))["port"], port)

    # -- file and directory guards ---------------------------------------

    def load_reason(self):
        with self.assertRaises(ops_config.OpsConfigError) as caught:
            ops_config.load_live_board_config(config_dir=self.cfg_dir)
        self.assertNotIn(str(self.root), str(caught.exception))
        return caught.exception.reason

    def test_missing_file_and_duplicate_keys(self):
        self.assertEqual(self.load_reason(), "file_missing")
        text = json.dumps(self.doc())
        self.write(text[:-1] + ', "port": 18031}')
        self.assertEqual(self.load_reason(), "invalid_json")
        self.write("[]")
        self.assertEqual(self.load_reason(), "expected_json_object")

    def test_wrong_modes_rejected(self):
        self.write(self.doc(), mode=0o644)
        self.assertEqual(self.load_reason(), "file_mode_invalid")
        self.write(self.doc())
        self.cfg_dir.chmod(0o755)
        self.assertEqual(self.load_reason(), "config_dir_mode_invalid")
        self.cfg_dir.chmod(0o700)
        self.assertEqual(ops_config.load_live_board_config(config_dir=self.cfg_dir)["version"], 1)

    def test_symlinked_dir_file_and_state_dir_rejected(self):
        self.write(self.doc())
        link_dir = self.root / "cfg-link"
        link_dir.symlink_to(self.cfg_dir, target_is_directory=True)
        with self.assertRaises(ops_config.OpsConfigError) as caught:
            ops_config.load_live_board_config(config_dir=link_dir)
        self.assertEqual(caught.exception.reason, "config_dir_symlink_rejected")

        real = self.root / "real.json"
        _write_private(real, self.doc())
        (self.cfg_dir / "live-board.json").unlink()
        (self.cfg_dir / "live-board.json").symlink_to(real)
        self.assertEqual(self.load_reason(), "file_symlink_rejected")

        target = self.root / "state-real"
        target.mkdir()
        (self.root / "state-link").symlink_to(target, target_is_directory=True)
        self.assert_rejects(self.doc(state_dir=str(self.root / "state-link")), "symlink_rejected", "state_dir")
        self.assert_rejects(self.doc(state_dir=str(self.root / "state-link" / "sub")), "symlink_rejected", "state_dir")
        self.assert_rejects(self.doc(state_dir=str(self.workro_bin)), "not_a_directory", "state_dir")
        self.assert_rejects(self.doc(state_dir="state/live-board"), "path_must_be_absolute", "state_dir")
        self.assert_rejects(self.doc(state_dir=str(self.root / ".." / "x")), "path_traversal_rejected", "state_dir")

    # -- top level --------------------------------------------------------

    def test_shape_unknown_and_missing_keys(self):
        for bad in ([], None, "x", 1):
            self.assert_rejects(bad, "expected_json_object")
        self.assert_rejects(self.doc(extra_key_name=1), "unknown_key", "top_level", secret="extra_key_name")
        for key in sorted(ops_config.ALLOWED_LIVE_BOARD_KEYS):
            doc = self.doc()
            del doc[key]
            self.assert_rejects(doc, "missing_key", key)

    def test_bad_version(self):
        for bad in (0, 2, True, "1", 1.0, None):
            self.assert_rejects(self.doc(version=bad), "invalid_version", "version")
        self.write(self.doc(version=2))
        self.assertEqual(self.load_reason(), "invalid_version")

    def test_non_loopback_bind_host(self):
        for bad in ("0.0.0.0", "::", "198.51.100.1", "", "*", "board.example.org", " 127.0.0.1", "127.0.0.1:80"):
            self.assert_rejects(self.doc(bind_host=bad), "bind_host_not_loopback", "bind_host",
                                secret=bad if len(bad) > 3 else None)
        self.assert_rejects(self.doc(bind_host=127), "expected_string", "bind_host")

    def test_invalid_port(self):
        for bad in (0, 65536, -1):
            self.assert_rejects(self.doc(port=bad), "out_of_range", "port")
        for bad in (True, "18030", 18030.0, None):
            self.assert_rejects(self.doc(port=bad), "expected_integer", "port")

    def test_control_and_surrogate_errors_never_echo_values(self):
        for bad in ("bad\x85label", "bad\ud800label"):
            for field in ("host_label", "state_dir", "workro_bin", "orca_cmd"):
                value = "/opt/workro-example/" + bad
                self.assert_rejects(self.doc(**{field: value}), "control_char_rejected", field, secret=value)

    def test_host_label_rules(self):
        for bad, reason in (("", "empty_string"), (" pad", "surrounding_whitespace_rejected"),
                            ("a\tb", "control_char_rejected"), ("x" * 65, "too_long"),
                            ("host;rm", "shell_metachar_rejected"), (7, "expected_string"),
                            (mail_address(), "email_shape_rejected"), (private_host("board"), "private_host_rejected"),
                            (_SYNTH_SK, "credential_shape_rejected")):
            self.assert_rejects(self.doc(host_label=bad), reason, "host_label",
                                secret=bad if isinstance(bad, str) and len(bad) > 3 else None)

    # -- commands ---------------------------------------------------------

    def test_forbidden_or_broken_commands(self):
        (self.bin_dir / "tool-link").symlink_to("/bin/sh")
        plain = self.bin_dir / "plain-file"
        plain.write_text("data\n", encoding="utf-8")
        plain.chmod(0o644)
        for field in ("workro_bin", "orca_cmd"):
            for bad in ("/bin/sh", "/usr/bin/python3", "/usr/bin/env", "bin/workro", "/opt/x/../workro",
                        "/opt/x/tool;id", "/opt/x/tool $(id)"):
                self.assert_rejects(self.doc(**{field: bad}), "forbidden_or_invalid_command", field, secret=bad)
                self.assert_rejects(self.doc(**{field: bad}), "forbidden_or_invalid_command", field, check_exec=False)
            self.assert_rejects(self.doc(**{field: str(self.bin_dir / "tool-link")}), "resolved_executable_forbidden", field)
            self.assert_rejects(self.doc(**{field: str(plain)}), "file_not_executable", field)
            self.assert_rejects(self.doc(**{field: str(self.bin_dir / "absent")}), "executable_not_found", field)
            self.assert_rejects(self.doc(**{field: str(self.bin_dir)}), "executable_not_regular_file", field)
            self.assert_rejects(self.doc(**{field: 5}), "expected_string", field)
            ok = ops_config.validate_live_board_config(self.doc(**{field: str(self.bin_dir / "absent")}), check_exec=False)
            self.assertEqual(ok[field], str(self.bin_dir / "absent"))

    def test_invalid_launchd_label(self):
        for bad in ("org/example", "org example", "-org.example", "org.example;x", "x" * 129, ".hidden"):
            self.assert_rejects(self.doc(launchd_label=bad), "invalid_launchd_label", "launchd_label", secret=bad)
        self.assert_rejects(self.doc(launchd_label=private_host("svc")), "private_host_rejected", "launchd_label")
        self.assert_rejects(self.doc(launchd_label=""), "empty_string", "launchd_label")

    # -- bots -------------------------------------------------------------

    def test_bad_bot_names(self):
        cases = (("-rf", "leading_dash_rejected"), ("bot/x", "path_separator_rejected"),
                 ("bot\\x", "shell_metachar_rejected"), ("bot;x", "shell_metachar_rejected"),
                 ("bot$x", "shell_metachar_rejected"), ("bot`x", "shell_metachar_rejected"),
                 (" zeta", "surrounding_whitespace_rejected"), ("bot\nx", "control_char_rejected"),
                 ("", "empty_string"), ("b" * 65, "too_long"), (3, "expected_string"),
                 (mail_address(), "email_shape_rejected"), (_SYNTH_SK, "credential_shape_rejected"))
        for bad, reason in cases:
            secret = bad if isinstance(bad, str) and len(bad) > 3 else None
            self.assert_rejects(self.doc(local_bots=[bad]), reason, "local_bots", secret=secret)
            self.assert_rejects(self.doc(remote_bots=[{"bot": bad, "environment": "remote-host"}]),
                                reason, "remote_bots.bot", secret=secret)
            if isinstance(bad, str):
                self.assert_rejects(self.doc(bot_repo_map={bad: "org/app"}), reason, "bot_repo_map", secret=secret)

    def test_duplicate_and_colliding_bots(self):
        self.assert_rejects(self.doc(local_bots=["bot-alpha", "bot-alpha"]), "duplicate_entry", "local_bots",
                            secret="bot-alpha")
        twice = [{"bot": "bot-remote", "environment": "remote-host"}, {"bot": "bot-remote", "environment": "other-host"}]
        self.assert_rejects(self.doc(remote_bots=twice), "duplicate_entry", "remote_bots.bot", secret="bot-remote")
        self.assert_rejects(self.doc(remote_bots=[{"bot": "bot-alpha", "environment": "remote-host"}]),
                            "bot_listed_local_and_remote", "remote_bots.bot", secret="bot-alpha")

    def test_remote_bot_shape(self):
        self.assert_rejects(self.doc(local_bots="bot-alpha"), "expected_list", "local_bots")
        self.assert_rejects(self.doc(remote_bots={}), "expected_list", "remote_bots")
        self.assert_rejects(self.doc(remote_bots=["bot-remote"]), "expected_object", "remote_bots")
        self.assert_rejects(self.doc(remote_bots=[{"bot": "b1", "environment": "e1", "host": "h1"}]),
                            "unknown_key", "remote_bots")
        self.assert_rejects(self.doc(remote_bots=[{"bot": "b1"}]), "missing_key", "remote_bots.environment")
        self.assert_rejects(self.doc(remote_bots=[{"environment": "e1"}]), "missing_key", "remote_bots.bot")
        for bad in ("remote host", "-remote", "remote/host", "remote;host", "e" * 129):
            self.assert_rejects(self.doc(remote_bots=[{"bot": "b1", "environment": bad}]),
                                "invalid_environment", "remote_bots.environment", secret=bad)
        self.assert_rejects(self.doc(remote_bots=[{"bot": "b1", "environment": tailnet_host()}]),
                            "private_host_rejected", "remote_bots.environment")

    def test_invalid_bot_repo_map_and_plane_labels(self):
        self.assert_rejects(self.doc(bot_repo_map=[]), "expected_object", "bot_repo_map")
        for bad in ("app-alpha", "org/app/extra", "org/..", "../app", "org/a..b", "org/app alpha", "/app", "org/", "org/app;x"):
            self.assert_rejects(self.doc(bot_repo_map={"bot-alpha": bad}), "invalid_owner_repo", "bot_repo_map", secret=bad)
        self.assert_rejects(self.doc(bot_repo_map={"bot-alpha": 5}), "expected_string", "bot_repo_map")
        self.assert_rejects(self.doc(plane_labels=[]), "expected_object", "plane_labels")
        self.assert_rejects(self.doc(plane_labels={"remote-z": "label"}), "unknown_plane_id", "plane_labels",
                            secret="remote-z")
        for bad, reason in (("", "empty_string"), ("x" * 65, "too_long"), ("a|b", "shell_metachar_rejected"),
                            (" pad ", "surrounding_whitespace_rejected"), ("a\x7fb", "control_char_rejected"),
                            (mail_address(), "email_shape_rejected"), (9, "expected_string")):
            self.assert_rejects(self.doc(plane_labels={"local": bad}), reason, "plane_labels")

    # -- hosts ------------------------------------------------------------

    def test_invalid_allowed_hosts(self):
        cases = (("*.example.org", "wildcard_rejected"), ("*", "wildcard_rejected"),
                 ("board.example.org:8443", "invalid_host"), ("board.example.org/x", "invalid_host"),
                 ("Board.example.org", "uppercase_rejected"), ("board example.org", "whitespace_rejected"),
                 ("board\x00.example.org", "control_char_rejected"), (".example.org", "invalid_host"),
                 ("board..example.org", "invalid_host"), ("-board.example.org", "invalid_host"),
                 ("198.51.100.1", "invalid_host"), ("0.0.0.0", "invalid_host"), ("::", "invalid_host"),
                 ("a" * 64 + ".example.org", "invalid_host"), (".".join(["a" * 60] * 5), "too_long"),
                 ("", "empty_string"), (7, "expected_string"), (mail_address(), "email_shape_rejected"),
                 ("password=hunter2x", "credential_shape_rejected"))
        for bad, reason in cases:
            self.assert_rejects(self.doc(allowed_hosts=[bad]), reason, "allowed_hosts",
                                secret=bad if isinstance(bad, str) and len(bad) > 3 else None)
        self.assert_rejects(self.doc(allowed_hosts="localhost"), "expected_list", "allowed_hosts")
        self.assert_rejects(self.doc(allowed_hosts=["a.example.org", "a.example.org"]), "duplicate_entry", "allowed_hosts")

    def test_invalid_allowed_host_suffixes(self):
        cases = ((".example.org", "invalid_host_suffix"), ("org", "invalid_host_suffix"),
                 ("localhost", "invalid_host_suffix"), ("*.example.org", "wildcard_rejected"),
                 ("example.org:443", "invalid_host_suffix"), ("example.org.", "invalid_host_suffix"),
                 ("Example.org", "uppercase_rejected"), ("example .org", "whitespace_rejected"),
                 ("example\n.org", "control_char_rejected"), ("example.org/x", "invalid_host_suffix"),
                 (".".join(["a" * 60] * 5), "too_long"), ("", "empty_string"), (None, "expected_string"),
                 (mail_address(), "email_shape_rejected"))
        for bad, reason in cases:
            self.assert_rejects(self.doc(allowed_host_suffixes=[bad]), reason, "allowed_host_suffixes",
                                secret=bad if isinstance(bad, str) and len(bad) > 3 else None)
        self.assert_rejects(self.doc(allowed_host_suffixes={}), "expected_list", "allowed_host_suffixes")
        self.assert_rejects(self.doc(allowed_host_suffixes=["example.org", "example.org"]),
                            "duplicate_entry", "allowed_host_suffixes")

    # -- numbers ----------------------------------------------------------

    def test_invalid_timing_numbers(self):
        for field, high in (("cache_ttl_s", 60.0), ("collection_budget_s", 30.0)):
            for bad in (0.49, 0, -1, high + 0.01, 10 ** 400):
                self.assert_rejects(self.doc(**{field: bad}), "out_of_range", field)
            for bad in (float("nan"), float("inf"), float("-inf")):
                self.assert_rejects(self.doc(**{field: bad}), "non_finite_number", field)
            for bad in (True, False, "2.0", None, [2.0]):
                self.assert_rejects(self.doc(**{field: bad}), "expected_number", field)


# ---------------------------------------------------------------------------
# routing_config_store
# ---------------------------------------------------------------------------

_DOCTOR_OK = 'printf \'{"ok": true, "findings": []}\'\n'
_LAUNCH_MODEL = "composer-2.5-high"


def _fixture_docs():
    """Committed neutral examples, with rated lanes switched live so the real preflight passes."""
    routing = json.loads((EXAMPLES / "routing.json").read_text(encoding="utf-8"))
    lanes = json.loads((EXAMPLES / "lanes.json").read_text(encoding="utf-8"))
    limits = json.loads((EXAMPLES / "limits.json").read_text(encoding="utf-8"))
    for lane in lanes["lanes"]:
        if lane["id"] == "claude-cloud" or (lane["status"] == "entry_present_unprobed" and lane["id"] != "instabox-vm"):
            lane["status"] = "live"
    lanes["lanes"].append({
        "id": "spare-stopped", "agent": "grok", "placement": "local", "status": "stopped",
        "entry": None, "submit_point": None, "reject_codes": None,
    })
    for rating in routing["ratings"]:
        if rating["id"] == "implement-cursor":
            rating["launch_model"] = _LAUNCH_MODEL
    return routing, lanes, limits


class _StoreBase(_TmpBase):
    def setUp(self) -> None:
        super().setUp()
        self.routing, self.lanes, limits = _fixture_docs()
        _write_private(self.cfg_dir / "routing.json", self.routing)
        _write_private(self.cfg_dir / "lanes.json", self.lanes)
        _write_private(self.cfg_dir / "limits.json", limits)
        self.record = self.root / "doctor-record.txt"
        self.doctor = _stub(self.bin_dir / "workro", _DOCTOR_OK)
        self.changes = []
        self.store = self.make_store()

    def make_store(self, **kwargs):
        options = {
            "workro_bin": self.doctor,
            "workro_src": REPO_ROOT / "src",
            "catalog_file": REPO_ROOT / "catalog" / "model-info.json",
            "env": {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            "on_change": lambda target, result: self.changes.append((target, result)),
            "clock": lambda: _FROZEN_CLOCK,
        }
        options.update(kwargs)
        return store_mod.RoutingConfigStore(self.cfg_dir, **options)

    def live(self, target: str) -> bytes:
        return (self.cfg_dir / store_mod.TARGET_FILES[target]).read_bytes()

    def sha(self, target: str) -> str:
        return hashlib.sha256(self.live(target)).hexdigest()

    def etag(self, target: str) -> str:
        return '"' + self.sha(target) + '"'

    def ui_backups(self, target: str):
        prefix = store_mod.TARGET_FILES[target] + ".bak-ui-"
        return sorted(p.name for p in self.cfg_dir.iterdir() if p.name.startswith(prefix))

    def save(self, target, doc, store=None, **kwargs):
        if not kwargs:
            kwargs = {"if_match": self.etag(target)}
        return (store or self.store).save(target, doc, **kwargs)

    def assert_fails(self, status, code, call, *, target="routing"):
        before = {name: self.live(name) for name in ("routing", "lanes")}
        backups = (self.ui_backups("routing"), self.ui_backups("lanes"))
        with self.assertRaises(RoutingConfigError) as caught:
            call()
        exc = caught.exception
        self.assertEqual((exc.http_status, exc.code), (status, code), exc.to_dict())
        self.assertEqual(exc.to_dict()["code"], code)
        self.assertFalse(exc.to_dict()["ok"])
        self.assertEqual(before, {name: self.live(name) for name in ("routing", "lanes")})
        self.assertEqual(backups, (self.ui_backups("routing"), self.ui_backups("lanes")))
        self.assertEqual([p.name for p in self.cfg_dir.iterdir() if ".tmp-ui-" in p.name], [])
        return exc

    def bumped(self, step: int = 1):
        doc = copy.deepcopy(self.routing)
        doc["ratings"][0]["priority"] += step
        return doc

    def lanes_with(self, lane_id: str, **fields):
        doc = copy.deepcopy(self.lanes)
        for lane in doc["lanes"]:
            if lane["id"] == lane_id:
                lane.update(fields)
        return doc


class StrictJsonAndConstantsTest(unittest.TestCase):
    def test_strict_json_loads(self):
        self.assertEqual(store_mod.strict_json_loads('{"a": [1, 2.5, null]}'), {"a": [1, 2.5, None]})
        self.assertEqual(store_mod.strict_json_loads(b'{"a": 1}'), {"a": 1})
        self.assertEqual(store_mod.strict_json_loads("[1]", require_object=False), [1])
        cases = (('{"a": 1, "a": 2}', "duplicate_json_key"), ('{"a": {"b": 1, "b": 1}}', "duplicate_json_key"),
                 ('{"a": NaN}', "non_finite_number"), ('{"a": Infinity}', "non_finite_number"),
                 ('{"a": -Infinity}', "non_finite_number"), ("{", "invalid_json"), ("", "invalid_json"),
                 ("[1]", "expected_json_object"), ('"x"', "expected_json_object"), (b"\xff\xfe{", "invalid_json"),
                 (5, "invalid_json"))
        for raw, code in cases:
            with self.subTest(code=code, raw=raw):
                with self.assertRaises(RoutingConfigError) as caught:
                    store_mod.strict_json_loads(raw)
                self.assertEqual((caught.exception.http_status, caught.exception.code), (400, code))
                self.assertIsInstance(caught.exception.message, str)
                self.assertIsNone(caught.exception.details)

    def test_routing_top_keys_match_engine_schema(self):
        from workro import route, schema
        expected = frozenset({
            "ratings", "groups", "group_members", "paid_accounts", "account_windows", "group_sources",
            "disabled_models", "agent_placement_bans", "tier_table", "paid_allow", "model_family", "shadow_routing",
            "native_cloud_local_ban", "state_machine_paths", "model_tiers",
        })
        self.assertEqual(store_mod.ALLOWED_ROUTING_TOP_KEYS, expected)
        engine = set(schema.ROUTING["keys"]) | set(schema.ROUTING["optional"])
        engine |= set(route._EXTENDED_ROUTING["keys"]) | set(route._EXTENDED_ROUTING["optional"])
        self.assertEqual(store_mod.ALLOWED_ROUTING_TOP_KEYS, engine)
        self.assertEqual(store_mod.CORE_DISABLED_MODELS, ("auto", "fast", "default", "inherit"))
        self.assertEqual(store_mod.STAGE_COPY_ALLOWLIST, (
            "routing.json", "lanes.json", "limits.json", "readings-map.json", "keyallow-map.json", "local-exec.json",
            "repo-policy.json", "legacy-repo-policy.json", "deploy.json", "capacity.json", "live-board.json",
        ))
        self.assertEqual(stat.S_IMODE(STORE_PATH.stat().st_mode) & 0o111, 0)

    def test_source_discovery_order(self):
        self.assertEqual(store_mod.discover_workro_src(env={}), REPO_ROOT / "src")
        self.assertEqual(store_mod.discover_catalog_file(env={}), REPO_ROOT / "catalog" / "model-info.json")
        env = {"WORKRO_SRC": "/opt/workro-example/src", "WORKRO_CATALOG_FILE": "/opt/workro-example/catalog.json"}
        self.assertEqual(store_mod.discover_workro_src(env=env), Path("/opt/workro-example/src"))
        self.assertEqual(store_mod.discover_catalog_file(env=env), Path("/opt/workro-example/catalog.json"))
        self.assertEqual(store_mod.discover_workro_src("/opt/other/src", env=env), Path("/opt/other/src"))
        self.assertEqual(store_mod.discover_catalog_file("/opt/other/c.json", env=env), Path("/opt/other/c.json"))
        self.assertEqual(store_mod.discover_workro_src(env={}, workro_bin="/opt/workro-example/bin/workro"),
                         REPO_ROOT / "src")


class StoreReadAndConcurrencyTest(_StoreBase):
    def test_get_state_never_writes(self):
        before = sorted((p.name, p.stat().st_mtime_ns) for p in self.cfg_dir.iterdir())
        state = self.store.get_state()
        again = self.store.get_state()
        self.assertEqual(before, sorted((p.name, p.stat().st_mtime_ns) for p in self.cfg_dir.iterdir()))
        self.assertEqual(state, again)
        for target, doc in (("routing", self.routing), ("lanes", self.lanes)):
            entry = state["files"][target]
            self.assertEqual(entry["doc"], doc)
            self.assertEqual(entry["sha256"], self.sha(target))
            self.assertEqual(entry["etag"], self.etag(target))
            self.assertEqual((entry["revision"], entry["backups"]), (1, []))
        self.assertIn("native_cloud_local_ban", state["files"]["routing"]["doc"])

    def test_missing_precondition_is_428(self):
        self.assert_fails(428, "precondition_required", lambda: self.store.save("routing", self.bumped()))
        self.assert_fails(428, "precondition_required", lambda: self.store.rollback("routing", "routing.json.bak-ui-20200101T000000Z"))

    def test_star_and_weak_if_match_are_400(self):
        sha = self.sha("routing")
        for bad in ("*", 'W/"' + sha + '"', sha, '"' + sha[:10] + '"', "", '"' + sha + '", "' + sha + '"', 5):
            with self.subTest(bad=bad):
                self.assert_fails(400, "invalid_if_match", lambda: self.store.save("routing", self.bumped(), if_match=bad))
        self.assert_fails(400, "invalid_expected_version",
                          lambda: self.store.save("routing", self.bumped(), expected_version_sha256="abc"))
        for bad in (True, 0, "1", 1.0):
            self.assert_fails(400, "invalid_expected_revision",
                              lambda: self.store.save("routing", self.bumped(), expected_revision=bad))

    def test_stale_version_is_409_with_current(self):
        stale = "0" * 64
        current = {"current_revision": 1, "current_sha256": self.sha("routing")}
        for kwargs in ({"if_match": '"' + stale + '"'}, {"expected_version_sha256": stale}, {"expected_revision": 7},
                       {"if_match": self.etag("routing"), "expected_revision": 2},
                       {"expected_version_sha256": self.sha("routing"), "if_match": '"' + stale + '"'}):
            with self.subTest(kwargs=sorted(kwargs)):
                exc = self.assert_fails(409, "version_conflict", lambda: self.store.save("routing", self.bumped(), **kwargs))
                self.assertEqual(exc.details, current)
        first = self.save("routing", self.bumped(), expected_revision=1, expected_version_sha256=self.sha("routing"))
        self.assertEqual(first["revision"], 2)
        exc = self.assert_fails(409, "version_conflict",
                                lambda: self.store.save("routing", self.bumped(2), expected_revision=1))
        self.assertEqual(exc.details, {"current_revision": 2, "current_sha256": self.sha("routing")})

    def test_external_edit_moves_revision(self):
        self.assertEqual(self.store.get_state()["files"]["routing"]["revision"], 1)
        _write_private(self.cfg_dir / "routing.json", self.bumped())
        self.assertEqual(self.store.get_state()["files"]["routing"]["revision"], 2)
        self.assertEqual(self.store.get_state()["files"]["lanes"]["revision"], 1)

    def test_bad_payloads_are_400(self):
        text = json.dumps(self.bumped())
        cases = ((text[:-1] + ', "ratings": []}', "duplicate_json_key"),
                 (text[:-1] + ', "shadow_routing": NaN}', "non_finite_number"),
                 (text[:-1] + ', "shadow_routing": Infinity}', "non_finite_number"),
                 ("[]", "expected_json_object"), ("{", "invalid_json"),
                 ({"ratings": float("nan")}, "invalid_json"), ({"ratings": float("inf")}, "invalid_json"))
        for payload, code in cases:
            with self.subTest(code=code):
                self.assert_fails(400, code, lambda: self.save("routing", payload))
        for target in ("limits", "routing.json", "", None, "../routing"):
            self.assert_fails(400, "invalid_target", lambda: self.store.save(target, self.bumped(), if_match=self.etag("routing")))

    def test_lock_contention_is_503(self):
        lock_path = self.cfg_dir / store_mod.LOCK_FILENAME
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        busy = self.make_store(lock_timeout_s=0.1)
        self.assert_fails(503, "lock_busy", lambda: self.save("routing", self.bumped(), store=busy))
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.save("routing", self.bumped(), store=busy)["target"], "routing")

    def test_symlink_and_mode_guards_are_400(self):
        etag = self.etag("routing")
        real = self.root / "routing-real.json"
        _write_private(real, self.routing)
        (self.cfg_dir / "routing.json").unlink()
        (self.cfg_dir / "routing.json").symlink_to(real)
        for call in (self.store.get_state, lambda: self.store.save("routing", self.bumped(), if_match=etag),
                     lambda: self.store.save("lanes", self.lanes_with("agy-remote", status="stopped"),
                                             if_match=self.etag("lanes"))):
            with self.assertRaises(RoutingConfigError) as caught:
                call()
            self.assertEqual((caught.exception.http_status, caught.exception.code), (400, "symlink_rejected"))
        self.assertTrue((self.cfg_dir / "routing.json").is_symlink())
        self.assertEqual(json.loads(real.read_text(encoding="utf-8")), self.routing)
        (self.cfg_dir / "routing.json").unlink()
        _write_private(self.cfg_dir / "routing.json", self.routing, mode=0o644)
        with self.assertRaises(RoutingConfigError) as caught:
            self.store.get_state()
        self.assertEqual((caught.exception.http_status, caught.exception.code), (400, "file_mode_invalid"))
        (self.cfg_dir / "routing.json").chmod(0o600)
        self.cfg_dir.chmod(0o755)
        with self.assertRaises(RoutingConfigError) as caught:
            self.store.get_state()
        self.assertEqual(caught.exception.code, "config_dir_mode_invalid")
        self.cfg_dir.chmod(0o700)
        link = self.root / "cfg-link"
        link.symlink_to(self.cfg_dir, target_is_directory=True)
        with self.assertRaises(RoutingConfigError) as caught:
            store_mod.RoutingConfigStore(link).get_state()
        self.assertEqual((caught.exception.http_status, caught.exception.code), (400, "symlink_rejected"))

    def test_symlinked_lock_file_rejected(self):
        outside = self.root / "outside.lock"
        _write_private(outside, b"")
        (self.cfg_dir / store_mod.LOCK_FILENAME).symlink_to(outside)
        self.assert_fails(400, "symlink_rejected", lambda: self.save("routing", self.bumped()))


class StoreSaveTest(_StoreBase):
    def test_valid_routing_save_is_atomic_and_backed_up(self):
        old_bytes = self.live("routing")
        doc = self.bumped()
        self.assertIn("native_cloud_local_ban", doc)
        result = self.save("routing", doc)
        path = self.cfg_dir / "routing.json"
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), doc)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertTrue(stat.S_ISREG(path.lstat().st_mode))
        self.assertEqual((result["revision"], result["sha256"], result["etag"]), (2, self.sha("routing"), self.etag("routing")))
        self.assertEqual(self.ui_backups("routing"), [result["backup"]])
        backup = self.cfg_dir / result["backup"]
        self.assertEqual(backup.read_bytes(), old_bytes)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(result["backup"], "routing.json.bak-ui-20231114T221320Z")
        self.assertEqual([(t, r["revision"]) for t, r in self.changes], [("routing", 2)])
        self.assertEqual(stat.S_IMODE((self.cfg_dir / store_mod.LOCK_FILENAME).stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.cfg_dir.iterdir() if ".tmp-ui-" in p.name], [])
        state = self.store.get_state()["files"]
        self.assertEqual((state["routing"]["revision"], state["routing"]["backups"]), (2, [result["backup"]]))
        self.assertEqual((state["lanes"]["revision"], state["lanes"]["backups"]), (1, []))
        again = self.save("routing", json.dumps(self.bumped(2)), expected_revision=2)
        self.assertEqual(again["revision"], 3)

    def test_valid_lanes_save(self):
        old_bytes = self.live("lanes")
        routing_bytes = self.live("routing")
        doc = self.lanes_with("agy-remote", status="stopped")
        result = self.save("lanes", doc)
        self.assertEqual(json.loads(self.live("lanes")), doc)
        self.assertEqual(stat.S_IMODE((self.cfg_dir / "lanes.json").stat().st_mode), 0o600)
        self.assertEqual((self.cfg_dir / result["backup"]).read_bytes(), old_bytes)
        self.assertEqual(self.ui_backups("lanes"), [result["backup"]])
        self.assertEqual(self.ui_backups("routing"), [])
        self.assertEqual(self.live("routing"), routing_bytes)
        self.assertEqual([(t, r["revision"]) for t, r in self.changes], [("lanes", 2)])
        self.routing, self.lanes = self.routing, doc
        back = self.save("lanes", self.lanes_with("agy-remote", status="live"))
        self.assertEqual(back["revision"], 3)

    def test_on_change_failure_does_not_undo_commit(self):
        def boom(target, result):
            raise RuntimeError("synthetic")
        result = self.save("routing", self.bumped(), store=self.make_store(on_change=boom))
        self.assertTrue(result["on_change_failed"])
        self.assertEqual(json.loads(self.live("routing")), self.bumped())

    def test_stage_dir_is_private_and_copies_only_allowlist(self):
        _stub(self.doctor, (
            'test "$1" = doctor || exit 9\n'
            '{ ls -a "$WORKRO_CONFIG_DIR"; stat -c "mode=%a" "$WORKRO_CONFIG_DIR" 2>/dev/null'
            ' || stat -f "mode=%Lp" "$WORKRO_CONFIG_DIR"; echo "dir=$WORKRO_CONFIG_DIR"; } > "' + str(self.record) + '"\n'
            + _DOCTOR_OK))
        for name in (".env", "credentials.json", "config.json", "notes.txt"):
            _write_private(self.cfg_dir / name, "{}")
        _write_private(self.cfg_dir / "repo-policy.json", json.loads((EXAMPLES / "repo-policy.json").read_text()))
        self.save("routing", self.bumped())
        lines = self.record.read_text(encoding="utf-8").split()
        names = {line for line in lines if "=" not in line} - {".", ".."}
        self.assertEqual(names, {"routing.json", "lanes.json", "limits.json", "repo-policy.json"})
        self.assertIn("mode=700", lines)
        stage = [line[4:] for line in lines if line.startswith("dir=")][0]
        self.assertNotEqual(stage, str(self.cfg_dir))
        self.assertEqual(os.path.realpath(stage), stage)
        self.assertFalse(os.path.exists(stage))

    def test_25_saves_in_one_frozen_second_keep_20_distinct_backups(self):
        external = self.cfg_dir / "routing.json.bak-cfg-20200101"
        _write_private(external, b"external\n")
        other = self.cfg_dir / "lanes.json.bak-ui-20200101T000000Z"
        _write_private(other, self.lanes)
        fast = self.make_store(workro_src=self.fake_src())
        made = []
        for step in range(1, 26):
            result = self.save("routing", self.bumped(step), store=fast)
            made.append(result["backup"])
            self.assertTrue((self.cfg_dir / result["backup"]).is_file(), step)
            self.assertNotIn(result["backup"], result["pruned"])
        self.assertEqual(len(set(made)), 25)
        self.assertTrue(all(name.startswith("routing.json.bak-ui-20231114T221320Z") for name in made))
        self.assertEqual(self.ui_backups("routing"), sorted(made[5:]))
        self.assertEqual(fast.list_backups("routing"), made[:4:-1])
        self.assertEqual(external.read_bytes(), b"external\n")
        self.assertTrue(other.is_file())
        self.assertEqual(result["revision"], 26)
        self.assertEqual(len(self.changes), 25)
        self.assertEqual(json.loads((self.cfg_dir / made[-1]).read_text(encoding="utf-8")), self.bumped(24))
        for name in made[5:]:
            self.assertEqual(stat.S_IMODE((self.cfg_dir / name).stat().st_mode), 0o600)

    def fake_src(self) -> Path:
        """A tiny stand-in package so the 25-save loop does not import the full engine each time."""
        package = self.root / "fake-src" / "workro"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "route.py").write_text(
            "def preflight_lanes_config(config_dir, catalog_path=None):\n    return None\n", encoding="utf-8")
        return package.parent


class StoreStageTwoTest(_StoreBase):
    def reject(self, code, target, doc, store=None):
        return self.assert_fails(422, code, lambda: self.save(target, doc, store=store))

    def test_nested_schema_is_checked_before_doctor_on_save_and_rollback(self):
        from workro import route, schema
        # A passing doctor and real preflight alone do not validate group values.
        doc = self.bumped()
        doc["groups"]["openai"] = "not-a-list"
        self.assertFalse(schema.validate(doc, route._EXTENDED_ROUTING))
        name = "routing.json.bak-ui-20200101T000000Z"
        _write_private(self.cfg_dir / name, doc)
        _stub(self.doctor, 'touch "' + str(self.record) + '"\n' + _DOCTOR_OK)
        self.reject("schema_invalid", "routing", doc)
        self.assert_fails(422, "schema_invalid", lambda: self.store.rollback(
            "routing", name, if_match=self.etag("routing")))
        _write_private(self.cfg_dir / "routing.json", doc)
        self.reject("schema_invalid", "lanes", self.lanes)
        self.assertFalse(self.record.exists())
        self.assertEqual(self.changes, [])

    def test_engine_validates_nested_ratings_extensions_and_lanes(self):
        for change in ({"effort": "invalid"}, {"roles": [1]}, {"extra": True},
                       {"last_resort": 1}, {"model_tier": "unknown"}):
            with self.subTest(change=change):
                doc = self.bumped()
                doc["ratings"][0].update(change)
                self.reject("schema_invalid", "routing", doc)
        for change in ({"group_members": {"group": {"accounts": []}}},
                       {"state_machine_paths": [False]}, {"model_tiers": {"model": 2}},
                       {"agent_placement_bans": [{}]}, {"account_windows": {}}):
            with self.subTest(change=change):
                self.reject("schema_invalid", "routing", {**self.routing, **change})
        for change in ({"reject_codes": [True]}, {"extra": 0}, {"status": []}, {"paused_until": 1}):
            with self.subTest(change=change):
                self.reject("schema_invalid", "lanes", self.lanes_with("agy-remote", **change))
        self.reject("schema_invalid", "lanes", {**self.lanes, "stages": [{"name": "build"}]})

    def test_valid_engine_extensions_survive_save(self):
        doc = self.bumped()
        doc["ratings"][0].update(model_tier="M", last_resort=False)
        doc.update(state_machine_paths=["src/example.py"], model_tiers={doc["ratings"][0]["model"]: "M"})
        self.save("routing", doc)
        self.assertEqual(json.loads(self.live("routing")), doc)
        lanes = self.lanes_with("agy-remote", paused_until=None)
        self.save("lanes", lanes)
        self.assertEqual(json.loads(self.live("lanes")), lanes)

    def test_locks_apply_to_save_and_rollback(self):
        renamed = self.bumped()
        renamed["ratings"][0]["id"] = "renamed"
        for target, doc, code in (
            ("routing", renamed, "immutable_rating_field"),
            ("lanes", self.lanes_with("gemini-app", status="stopped"), "lane_forbidden_locked"),
            ("lanes", self.lanes_with("instabox-vm", status="live"), "lane_unprobed_locked"),
            ("lanes", self.lanes_with("spare-stopped", status="live"), "lane_contract_missing"),
        ):
            with self.subTest(code=code):
                self.reject(code, target, doc)
                name = target + ".json.bak-ui-20200101T000000Z"
                _write_private(self.cfg_dir / name, doc)
                self.assert_fails(422, code, lambda: self.store.rollback(target, name, if_match=self.etag(target)))

    def test_pauses_remove_task_coverage_and_last_active_lane(self):
        doc = copy.deepcopy(self.lanes)
        for lane in doc["lanes"]:
            if lane["status"] == "live" and lane["agent"] in {"codex", "grok"}:
                lane["paused"] = True
        exc = self.reject("task_type_coverage", "lanes", doc)
        self.assertEqual(exc.details, {"task_types": ["diagnose"]})
        for lane in doc["lanes"]:
            if lane["status"] == "live":
                lane["paused_until"] = "9999-01-01T00:00:00Z"
        self.reject("last_live_lane", "lanes", doc)

    def test_overflowing_number_never_reaches_disk(self):
        raw = json.dumps(self.routing)[:-1] + ', "shadow_routing": 1e999}'
        self.assert_fails(400, "non_finite_number", lambda: self.save("routing", raw))
        name = "routing.json.bak-ui-20200101T000000Z"
        _write_private(self.cfg_dir / name, raw)
        self.assert_fails(422, "backup_invalid", lambda: self.store.rollback(
            "routing", name, if_match=self.etag("routing")))

    def test_core_disabled_models_stay_locked(self):
        for core in store_mod.CORE_DISABLED_MODELS:
            doc = copy.deepcopy(self.routing)
            doc["disabled_models"] = [item for item in doc["disabled_models"] if item["model"] != core]
            self.reject("core_disabled_model_locked", "routing", doc)
        doc = copy.deepcopy(self.routing)
        del doc["disabled_models"]
        self.reject("core_disabled_model_locked", "routing", doc)

    def test_disabling_a_launch_model_in_use_is_rejected(self):
        doc = copy.deepcopy(self.routing)
        doc["disabled_models"].append({"model": _LAUNCH_MODEL.upper(), "source": "synthetic"})
        exc = self.reject("disabled_model_in_launch_model", "routing", doc)
        self.assertEqual(exc.details, {"ratings": ["implement-cursor"]})
        ok = copy.deepcopy(self.routing)
        ok["disabled_models"].append({"model": "synthetic-unused-model", "source": "synthetic"})
        self.assertEqual(self.save("routing", ok)["revision"], 2)

    def test_task_type_coverage_is_enforced(self):
        for task_type in ("implement", "review", "diagnose"):
            doc = copy.deepcopy(self.routing)
            doc["ratings"] = [r for r in doc["ratings"] if r["task_type"] != task_type]
            exc = self.reject("task_type_coverage", "routing", doc)
            self.assertEqual(exc.details, {"task_types": [task_type]})
        doc = copy.deepcopy(self.routing)
        for model in {r["model"] for r in doc["ratings"] if r["task_type"] == "diagnose"}:
            doc["disabled_models"].append({"model": model, "source": "synthetic"})
        self.assertIn("diagnose", self.reject("task_type_coverage", "routing", doc).details["task_types"])

    def test_immutable_rating_fields_and_schema(self):
        for field in store_mod.IMMUTABLE_RATING_FIELDS:
            if field == "id":
                continue
            doc = copy.deepcopy(self.routing)
            doc["ratings"][0][field] = "synthetic-change"
            exc = self.reject("immutable_rating_field", "routing", doc)
            self.assertEqual(exc.details, {"ratings": [doc["ratings"][0]["id"]]})
        doc = copy.deepcopy(self.routing)
        doc["unknown_top"] = 1
        self.reject("unknown_routing_key", "routing", doc)
        for mutate in (lambda d: d.pop("groups"), lambda d: d["ratings"].append(dict(d["ratings"][0])),
                       lambda d: d["ratings"][0].update(priority=-1), lambda d: d.update(ratings={}),
                       lambda d: d["disabled_models"].append("auto")):
            doc = copy.deepcopy(self.routing)
            mutate(doc)
            self.reject("schema_invalid", "routing", doc)
        self.reject("schema_invalid", "lanes", {"stages": self.lanes["stages"], "lanes": []})
        self.reject("schema_invalid", "lanes", {**self.lanes, "extra": 1})
        self.reject("schema_invalid", "lanes", self.lanes_with("agy-remote", status="paused"))

    def test_last_live_lane_cannot_be_stopped(self):
        doc = copy.deepcopy(self.lanes)
        for lane in doc["lanes"]:
            if lane["status"] == "live":
                lane["status"] = "stopped"
        self.reject("last_live_lane", "lanes", doc)
        paused = copy.deepcopy(self.lanes)
        for lane in paused["lanes"]:
            lane["paused"] = True
        self.reject("last_live_lane", "lanes", paused)

    def test_forbidden_unprobed_and_contractless_lanes_cannot_be_toggled(self):
        for status in ("live", "stopped", "entry_present_unprobed"):
            exc = self.reject("lane_forbidden_locked", "lanes", self.lanes_with("gemini-app", status=status))
            self.assertEqual(exc.details, {"lane": "gemini-app"})
        self.reject("lane_forbidden_locked", "lanes", self.lanes_with("agy-remote", status="forbidden"))
        removed = copy.deepcopy(self.lanes)
        removed["lanes"] = [lane for lane in removed["lanes"] if lane["id"] != "gemini-app"]
        self.reject("lane_forbidden_locked", "lanes", removed)
        for status in ("live", "stopped"):
            self.reject("lane_unprobed_locked", "lanes", self.lanes_with("instabox-vm", status=status))
        self.reject("lane_unprobed_locked", "lanes", self.lanes_with("agy-remote", status="entry_present_unprobed"))
        exc = self.reject("lane_contract_missing", "lanes", self.lanes_with("spare-stopped", status="live"))
        self.assertEqual(exc.details, {"lane": "spare-stopped"})

    def test_doctor_failures_are_422(self):
        variants = {
            "findings": 'printf \'{"ok": false, "findings": [{"check": "synthetic_check", "severity": "error", "detail": "x"}]}\'\nexit 1\n',
            "error_with_ok_true": 'printf \'{"ok": true, "findings": [{"check": "synthetic_error", "severity": "error", "detail": "x"}]}\'\n',
            "missing_severity": 'printf \'{"ok": true, "findings": [{"check": "synthetic_unknown", "detail": "x"}]}\'\n',
            "rc_only": _DOCTOR_OK + "exit 3\n",
            "ok_not_true": 'printf \'{"ok": 1, "findings": []}\'\n',
            "no_findings_key": 'printf \'{"ok": true}\'\n',
            "bad_output": "echo not-json\n",
            "dup_keys": 'printf \'{"ok": false, "ok": true, "findings": []}\'\n',
            "timeout": "sleep 30\n",
            "oversized": "head -c 200000 /dev/zero | tr '\\000' 'x'\n",
            "oversized_stderr": "head -c 200000 /dev/zero | tr '\\000' 'x' >&2\n" + _DOCTOR_OK,
        }
        quick = self.make_store(doctor_timeout_s=0.4)
        for name, body in variants.items():
            with self.subTest(variant=name):
                _stub(self.doctor, body)
                exc = self.reject("doctor_rejected", "routing", self.bumped(), store=quick)
                if name in ("timeout", "oversized", "bad_output"):
                    self.assertEqual(exc.details["reason"], name)
                if name == "oversized_stderr":
                    self.assertEqual(exc.details["reason"], "oversized")
                if name == "findings":
                    self.assertEqual(exc.details, {"reason": "findings", "checks": ["synthetic_check"]})
                if name == "error_with_ok_true":
                    self.assertEqual(exc.details, {"reason": "findings", "checks": ["synthetic_error"]})
        _stub(self.doctor, _DOCTOR_OK, mode=0o644)
        self.assertEqual(self.reject("doctor_rejected", "routing", self.bumped()).details["reason"], "spawn_failed")
        self.reject("doctor_rejected", "lanes", self.lanes_with("agy-remote", status="stopped"),
                    store=self.make_store(workro_bin=None))
        self.assertEqual(self.changes, [])

    def test_doctor_warning_only_findings_do_not_block_save(self):
        _stub(self.doctor, 'printf \'{"ok": true, "findings": [{"check": "synthetic_warn", "severity": "warn", "detail": "x"}]}\'\n')
        result = self.save("routing", self.bumped())
        self.assertEqual(result["revision"], 2)

    def test_missing_or_broken_workro_src_is_preflight_unavailable(self):
        broken = self.root / "broken-src"
        (broken / "workro").mkdir(parents=True)
        (broken / "workro" / "__init__.py").write_text("", encoding="utf-8")
        (broken / "workro" / "route.py").write_text("raise RuntimeError('synthetic')\n", encoding="utf-8")
        raising = self.root / "raising-src"
        (raising / "workro").mkdir(parents=True)
        (raising / "workro" / "__init__.py").write_text("", encoding="utf-8")
        (raising / "workro" / "route.py").write_text(
            "def preflight_lanes_config(config_dir, catalog_path=None):\n    raise RuntimeError('synthetic')\n",
            encoding="utf-8")
        for options in ({"workro_src": self.root / "absent-src"}, {"workro_src": broken}, {"workro_src": raising},
                        {"workro_src": self.bin_dir}, {"catalog_file": self.root / "absent-catalog.json"},
                        {"python_bin": str(self.root / "absent-python")}):
            with self.subTest(options=sorted(options)):
                self.reject("preflight_unavailable", "routing", self.bumped(), store=self.make_store(**options))
        self.assertEqual(self.changes, [])

    def test_real_preflight_rejects_stopping_a_rated_agents_only_lane(self):
        from workro import route
        exc = self.reject("preflight_rejected", "lanes", self.lanes_with("claude-cloud", status="stopped"))
        self.assertEqual(exc.details, {"reason": "rated_lane_not_live"})
        self.assertIsNone(route.preflight_lanes_config(self.cfg_dir))
        bad_ban = copy.deepcopy(self.routing)
        bad_ban["native_cloud_local_ban"] = {"claude": ["not-a-role"]}
        self.reject("preflight_rejected", "routing", bad_ban)
        bad_launch = copy.deepcopy(self.routing)
        bad_launch["ratings"][1]["launch_model"] = "composer-2.5-fast"
        self.assertEqual(self.reject("preflight_rejected", "routing", bad_launch).details["reason"], "invalid_launch_model")
        self.assertEqual(self.changes, [])


class StoreRollbackTest(_StoreBase):
    def test_rollback_restores_backup_and_is_reversible(self):
        v1 = self.live("routing")
        first = self.save("routing", self.bumped())
        v2 = self.live("routing")
        self.assertNotEqual(v1, v2)
        result = self.store.rollback("routing", first["backup"], if_match=self.etag("routing"))
        self.assertEqual(self.live("routing"), v1)
        self.assertEqual(stat.S_IMODE((self.cfg_dir / "routing.json").stat().st_mode), 0o600)
        self.assertEqual((result["revision"], result["sha256"]), (3, hashlib.sha256(v1).hexdigest()))
        self.assertNotEqual(result["backup"], first["backup"])
        self.assertEqual((self.cfg_dir / result["backup"]).read_bytes(), v2)
        self.assertEqual((self.cfg_dir / first["backup"]).read_bytes(), v1)
        self.assertEqual(self.store.list_backups("routing"), [result["backup"], first["backup"]])
        self.assertEqual([t for t, _ in self.changes], ["routing", "routing"])
        undo = self.store.rollback("routing", result["backup"], expected_revision=3)
        self.assertEqual(self.live("routing"), v2)
        self.assertEqual(undo["revision"], 4)
        self.assertEqual(len(self.ui_backups("routing")), 3)

    def test_rollback_checks_version_and_name(self):
        first = self.save("routing", self.bumped())
        self.assert_fails(409, "version_conflict",
                          lambda: self.store.rollback("routing", first["backup"], if_match='"' + "0" * 64 + '"'))
        self.assert_fails(400, "invalid_if_match", lambda: self.store.rollback("routing", first["backup"], if_match="*"))
        for bad in ("routing.json", "../routing.json.bak-ui-20200101T000000Z", "lanes.json.bak-ui-20200101T000000Z",
                    "routing.json.bak-cfg-20200101", "routing.json.bak-ui-x", 5):
            self.assert_fails(400, "invalid_backup_name",
                              lambda: self.store.rollback("routing", bad, if_match=self.etag("routing")))
        self.assert_fails(404, "backup_missing", lambda: self.store.rollback(
            "routing", "routing.json.bak-ui-20200101T000000Z", if_match=self.etag("routing")))

    def test_corrupt_or_invalid_backup_is_422(self):
        name = "routing.json.bak-ui-20200101T000000Z"
        unlocked = copy.deepcopy(self.routing)
        unlocked["disabled_models"] = []
        uncovered = copy.deepcopy(self.routing)
        uncovered["ratings"] = [r for r in uncovered["ratings"] if r["task_type"] != "review"]
        text = json.dumps(self.routing)
        cases = (("{", "backup_invalid"), (text[:-1] + ', "ratings": []}', "backup_invalid"),
                 (text[:-1] + ', "shadow_routing": NaN}', "backup_invalid"), ("[]", "backup_invalid"),
                 (unlocked, "core_disabled_model_locked"), (uncovered, "task_type_coverage"),
                 ({"ratings": []}, "schema_invalid"))
        for payload, code in cases:
            with self.subTest(code=code):
                _write_private(self.cfg_dir / name, payload)
                self.assert_fails(422, code, lambda: self.store.rollback("routing", name, if_match=self.etag("routing")))
        _write_private(self.cfg_dir / name, self.bumped(3))
        _stub(self.doctor, "exit 1\n")
        self.assert_fails(422, "doctor_rejected", lambda: self.store.rollback("routing", name, if_match=self.etag("routing")))
        _stub(self.doctor, _DOCTOR_OK)
        self.assert_fails(422, "preflight_unavailable", lambda: self.make_store(workro_src=self.root / "absent").rollback(
            "routing", name, if_match=self.etag("routing")))
        lanes_name = "lanes.json.bak-ui-20200101T000000Z"
        _write_private(self.cfg_dir / lanes_name, self.lanes_with("claude-cloud", status="stopped"))
        self.assert_fails(422, "preflight_rejected",
                          lambda: self.store.rollback("lanes", lanes_name, if_match=self.etag("lanes")))
        (self.cfg_dir / name).chmod(0o644)
        self.assert_fails(400, "file_mode_invalid", lambda: self.store.rollback("routing", name, if_match=self.etag("routing")))
        (self.cfg_dir / name).unlink()
        (self.cfg_dir / name).symlink_to(self.cfg_dir / "limits.json")
        self.assert_fails(400, "symlink_rejected", lambda: self.store.rollback("routing", name, if_match=self.etag("routing")))
        self.assertEqual(self.changes, [])


if __name__ == "__main__":
    unittest.main()
