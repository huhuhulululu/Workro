"""Card 585C (Item 585 Part 2): remote-a Codex OAuth routing, config validation, and remote account selection."""
from __future__ import annotations

import copy
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests import config_test_dir
from tests._helpers_remote_dispatch import write_repo_policy
from tests._helpers_route import build_env, limits as make_limits, make_account, make_lane, make_node, make_rating, orca_remote as make_orca_remote_cfg
from tests.synthetic_shapes import mail_address
from workro import dispatch, exec_local, keyallow, orca_remote, remote_dispatch, route, rule_bundle
from workro.ledger import Ledger

NOW = "2026-12-30T12:00:00Z"
REPO_KEY = "org-x/repo-y"
_SYNTH_SECRET = "sk" + "-synthsecret1234567890"


def _limits_doc() -> dict:
    return make_limits(
        freshness_s=600,
        plane_caps={"local": 3, "remote": 4, "vm": 2, "cloud": 4},
        extra={"max_inflight_dispatches_by_placement": {"value": {"remote-a": 4, "local": 3, "codex_cloud": 4}, "source": "fixture"}},
    )


def _valid_orca_dict(**overrides):
    doc = {
        "enabled": True,
        "command": "orca",
        "environment": "remote-a-env",
        "repo_selectors": {REPO_KEY: "id:proj-remote-1"},
        "agents": ["codex", "grok"],
        "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
        "poll_interval_s": 5,
        "timeouts": {
            "submit_s": 60,
            "poll_s": 15,
            "collect_s": 1800,
            "release_s": 15,
        },
    }
    doc.update(overrides)
    return doc


def _is_lock_held(lock_path: Path) -> bool:
    """Return True iff another fd currently holds an exclusive flock on lock_path."""
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


class TestRemoteACodexOAuthRoutingAndKeyallow(unittest.TestCase):
    """Route, dispatch launch-model, and keyallow checks for remote-a Codex OAuth."""

    def _codex_rating(self) -> dict:
        return {
            **make_rating(
                "impl-codex",
                task_type="implement",
                agent="codex",
                family="openai",
                group="openai",
                model="gpt-6.3-astra",
                priority=0,
            ),
            "tier": "S",
            "launch_model": "gw/bob/gpt-6.3-astra",
        }

    def test_remote_a_codex_oauth_routes_available_account_and_skips_launch_model(self) -> None:
        rating = self._codex_rating()
        lane_a = {
            **make_lane(
                "codex-remote-oauth-a",
                agent="codex",
                placement="remote-a",
                priority=0,
                account_lane="codex",
                key="oauth",
            ),
            "account_ref": "acct-aaa111",
        }
        lane_b = {
            **make_lane(
                "codex-remote-oauth-b",
                agent="codex",
                placement="remote-a",
                priority=1,
                account_lane="codex",
                key="oauth",
            ),
            "account_ref": "acct-bbb222",
        }
        gw_lane = make_lane(
            "codex-remote-bob",
            agent="codex",
            placement="remote-a",
            priority=2,
            account_lane="codex",
            key="gateway",
        )
        acct_exhausted = {
            **make_account("acct-aaa111", lane="codex", family="openai", group="openai", paid=False,
                           state="exhausted", windows={"5h": 0, "7d": 0}),
            "account_source": "orca_oauth",
        }
        acct_ready = {
            **make_account("acct-bbb222", lane="codex", family="openai", group="openai", paid=False,
                           state="enough", windows={"5h": 85, "7d": 75}),
            "account_source": "orca_oauth",
        }
        gw_acct = make_account("bob", lane="codex", family="openai", group="openai", paid=False,
                               state="enough", windows={"5h": 95, "7d": 95})

        config, snapshot = build_env(
            [rating],
            [lane_a, lane_b, gw_lane],
            [acct_exhausted, acct_ready, gw_acct],
            key_allow=[{"lane": "codex", "key": "gateway", "accounts": ["bob"], "models": ["gpt-6.3-astra"]}],
            repos={REPO_KEY: {"local_only": False}},
            taken_at=NOW,
        )
        config["limits"] = _limits_doc()
        config["orca_remote"] = make_orca_remote_cfg(agents=("codex",), repo=REPO_KEY)
        snapshot["capacity_fresh"] = True
        snapshot["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.4, "taken_at": NOW, "reason": None}
        node = {**make_node(task_type="implement", risk="small", repo=REPO_KEY), "est_lines": 40, "owned_files": ["src/app.py"]}

        res = route.route(node, config, snapshot, NOW)
        self.assertEqual(
            (res.get("lane_id"), res.get("placement"), res.get("account")),
            ("codex-remote-oauth-b", "remote-a", "acct-bbb222"),
            res,
        )
        self.assertNotIn("launch_model", res)
        self.assertFalse(any(e["reason"] == "oauth_lane_forbids_paid" for e in res["excluded"]), res)

        # keyallow.extract_lane_keys accepts codex + remote-a + key="oauth" without returning None.
        self.assertEqual(keyallow.extract_lane_keys(config["lanes"]), {"codex": ("gateway",)})
        self.assertEqual(keyallow.extract_lane_keys({"lanes": [lane_a, lane_b]}), {})

        # dispatch._non_paid_launch_error accepts remote-a + codex + key="oauth" with no launch_model,
        # rejects when launch_model is supplied, and keeps gateway codex-remote-bob unchanged.
        consumed_oauth = {
            "lane": "codex-remote-oauth-b",
            "agent": "codex",
            "family": "openai",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "account": "acct-bbb222",
            "group": "openai",
            "paid": False,
        }
        consumed_gw = {
            "lane": "codex-remote-bob",
            "agent": "codex",
            "family": "openai",
            "model": "gpt-6.3-astra",
            "effort": "high",
            "account": "bob",
            "group": "openai",
            "paid": False,
            "launch_model": "gw/bob/gpt-6.3-astra",
        }
        with patch.object(dispatch, "_policy_doc", return_value=(config["lanes"], None)):
            self.assertIsNone(dispatch._non_paid_launch_error([rating], consumed_oauth, "implement", "small"))
            self.assertEqual(
                dispatch._non_paid_launch_error(
                    [rating], {**consumed_oauth, "launch_model": "gw/bob/gpt-6.3-astra"}, "implement", "small"
                ),
                "route_launch_model_mismatch",
            )
            self.assertIsNone(dispatch._non_paid_launch_error([rating], consumed_gw, "implement", "small"))

    def test_remote_a_codex_oauth_rejects_paid_and_non_oauth_rows_and_invalid_lanes(self) -> None:
        rating = self._codex_rating()
        oauth_lane = {
            **make_lane("codex-remote-oauth", agent="codex", placement="remote-a", priority=0,
                        account_lane="codex", key="oauth"),
            "account_ref": "acct-aaa111",
        }
        node = {**make_node(task_type="implement", risk="small", repo=REPO_KEY), "est_lines": 40, "owned_files": ["src/app.py"]}

        # Paid account rejected with oauth_lane_forbids_paid.
        paid_acct = {
            **make_account("acct-aaa111", lane="codex", family="openai", group="openai", paid=True, windows={"balance": 50}),
            "account_source": "orca_oauth",
        }
        cfg_paid, snap_paid = build_env(
            [rating], [oauth_lane], [paid_acct], paid_accounts={"openai": ["acct-aaa111"]},
            repos={REPO_KEY: {"local_only": False}}, taken_at=NOW,
        )
        cfg_paid["limits"] = _limits_doc()
        cfg_paid["orca_remote"] = make_orca_remote_cfg(agents=("codex",), repo=REPO_KEY)
        snap_paid["capacity_fresh"] = True
        snap_paid["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.4, "taken_at": NOW, "reason": None}
        res_paid = route.route(node, cfg_paid, snap_paid, NOW)
        self.assertIsNone(res_paid.get("placement"), res_paid)
        self.assertIn({"cand": "codex-remote-oauth/gpt-6.3-astra/acct-aaa111", "reason": "oauth_lane_forbids_paid"}, res_paid["excluded"])

        # Non-orca_oauth account row rejected with oauth_account_source_mismatch.
        no_src_acct = make_account("acct-aaa111", lane="codex", family="openai", group="openai", paid=False, windows={"5h": 80, "7d": 70})
        cfg_ns, snap_ns = build_env([rating], [oauth_lane], [no_src_acct], repos={REPO_KEY: {"local_only": False}}, taken_at=NOW)
        cfg_ns["limits"] = _limits_doc()
        cfg_ns["orca_remote"] = make_orca_remote_cfg(agents=("codex",), repo=REPO_KEY)
        snap_ns["capacity_fresh"] = True
        snap_ns["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.4, "taken_at": NOW, "reason": None}
        res_ns = route.route(node, cfg_ns, snap_ns, NOW)
        self.assertIsNone(res_ns.get("placement"), res_ns)
        self.assertIn({"cand": "codex-remote-oauth/gpt-6.3-astra/acct-aaa111", "reason": "oauth_account_source_mismatch"}, res_ns["excluded"])

        # Other agents on remote-a and other placements with key="oauth" stay rejected.
        self.assertFalse(route._is_invalid_oauth_lane(oauth_lane))
        for bad_agent in ("claude", "cursor", "agy", "grok"):
            bad = make_lane(f"{bad_agent}-remote-oauth", agent=bad_agent, placement="remote-a", key="oauth")
            self.assertTrue(route._is_invalid_oauth_lane(bad), bad_agent)
            self.assertIsNone(keyallow.extract_lane_keys({"lanes": [bad]}), bad_agent)
        for bad_pl in ("vm_free", "vm_pro", "claude_cloud", "cursor_cloud", "agy_cloud", "agy_native_cloud"):
            bad = make_lane(f"codex-oauth-{bad_pl}", agent="codex", placement=bad_pl, key="oauth")
            self.assertTrue(route._is_invalid_oauth_lane(bad), bad_pl)
            self.assertIsNone(keyallow.extract_lane_keys({"lanes": [bad]}), bad_pl)


class TestOrcaRemoteOAuthConfigAndArgv(unittest.TestCase):
    """orca_remote.py config validation, SSH argv builder, and JSON output parser."""

    def test_backwards_compatible_defaults_and_valid_oauth_fields(self) -> None:
        cfg_default, err_default = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err_default)
        assert cfg_default is not None
        self.assertEqual(cfg_default.oauth_remote_accounts, {})
        self.assertIs(type(cfg_default.oauth_remote_accounts), dict)
        self.assertIsNone(cfg_default.oauth_select_ssh_host)

        cfg, err = orca_remote.parse_orca_remote_config(
            _valid_orca_dict(
                oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
                oauth_select_ssh_host="remote-host-1",
            )
        )
        self.assertIsNone(err)
        assert cfg is not None
        self.assertEqual(cfg.oauth_remote_accounts, {"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"})
        self.assertIs(type(cfg.oauth_remote_accounts), dict)
        self.assertEqual(cfg.oauth_select_ssh_host, "remote-host-1")

    def test_deepcopy_orca_remote_config_default_and_populated(self) -> None:
        cfg_empty_direct = orca_remote.OrcaRemoteConfig(
            command="orca",
            environment="remote-a-env",
            repo_selector=None,
            repo_selectors={REPO_KEY: "id:proj-remote-1"},
            agents=frozenset({"codex"}),
            worker_identity=orca_remote.WorkerIdentity(
                name="Workro Bot",
                email=mail_address("workro-bot", "example.invalid"),
            ),
            enabled=True,
        )
        cfg_empty_parsed, err_empty = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err_empty)
        assert cfg_empty_parsed is not None
        for cfg_empty in (cfg_empty_direct, cfg_empty_parsed):
            copied_empty = copy.deepcopy(cfg_empty)
            self.assertEqual(copied_empty, cfg_empty)
            self.assertEqual(copied_empty.oauth_remote_accounts, {})
            self.assertIsNot(copied_empty.oauth_remote_accounts, cfg_empty.oauth_remote_accounts)
            wrapped_empty = copy.deepcopy({"orca_remote": cfg_empty})
            self.assertEqual(wrapped_empty["orca_remote"], cfg_empty)

        cfg_pop, err_pop = orca_remote.parse_orca_remote_config(
            _valid_orca_dict(
                oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
                oauth_select_ssh_host="remote-host-1",
            )
        )
        self.assertIsNone(err_pop)
        assert cfg_pop is not None
        copied_pop = copy.deepcopy(cfg_pop)
        self.assertEqual(copied_pop, cfg_pop)
        self.assertEqual(
            copied_pop.oauth_remote_accounts,
            {"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
        )
        self.assertIsNot(copied_pop.oauth_remote_accounts, cfg_pop.oauth_remote_accounts)
        wrapped_pop = copy.deepcopy({"orca_remote": cfg_pop})
        self.assertEqual(wrapped_pop["orca_remote"], cfg_pop)

    def test_rejects_invalid_oauth_remote_accounts_and_ssh_host(self) -> None:
        bad_cases = (
            {"oauth_remote_accounts": ["acct-aaa111"]},
            {"oauth_remote_accounts": "acct-aaa111"},
            {"oauth_remote_accounts": {"bad-handle": "remote-acct-1"}},
            {"oauth_remote_accounts": {"acct-AAA111": "remote-acct-1"}},
            {"oauth_remote_accounts": {"acct-aaa11": "remote-acct-1"}},
            {"oauth_remote_accounts": {"acct-aaa1111": "remote-acct-1"}},
            {"oauth_remote_accounts": {"acct-aaa111": ""}},
            {"oauth_remote_accounts": {"acct-aaa111": 123}},
            {"oauth_remote_accounts": {"acct-aaa111": "-oProxyCommand=sh"}},
            {"oauth_remote_accounts": {"acct-aaa111": "remote acct 1"}},
            {"oauth_remote_accounts": {"acct-aaa111": "remote/acct-1"}},
            {"oauth_remote_accounts": {"acct-aaa111": "remote..acct"}},
            {"oauth_remote_accounts": {"acct-aaa111": "remote;id"}},
            {"oauth_remote_accounts": {"acct-aaa111": _SYNTH_SECRET}},
            {"oauth_select_ssh_host": ""},
            {"oauth_select_ssh_host": 123},
            {"oauth_select_ssh_host": "-oProxyCommand=sh"},
            {"oauth_select_ssh_host": "remote host"},
            {"oauth_select_ssh_host": "remote;id"},
            {"oauth_select_ssh_host": "remote..host"},
            {"oauth_select_ssh_host": "remote/host"},
            {"oauth_select_ssh_host": _SYNTH_SECRET},
        )
        for overrides in bad_cases:
            with self.subTest(overrides=overrides):
                cfg, err = orca_remote.parse_orca_remote_config(_valid_orca_dict(**overrides))
                self.assertIsNone(cfg)
                self.assertEqual(err, "invalid_orca_config")

    def test_build_remote_account_select_argv_and_parse_output(self) -> None:
        cfg_host, err = orca_remote.parse_orca_remote_config(
            _valid_orca_dict(
                oauth_remote_accounts={"acct-aaa111": "remote-acct-1"},
                oauth_select_ssh_host="remote-host-1",
            )
        )
        self.assertIsNone(err)
        assert cfg_host is not None
        self.assertEqual(
            orca_remote.build_remote_account_select_argv(cfg_host, "remote-acct-1"),
            [
                "ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "remote-host-1",
                "orca", "account", "select", "--agent", "codex", "--account", "remote-acct-1", "--json",
            ],
        )

        # Fallback to environment when oauth_select_ssh_host is omitted.
        cfg_fallback, err2 = orca_remote.parse_orca_remote_config(_valid_orca_dict())
        self.assertIsNone(err2)
        assert cfg_fallback is not None
        self.assertEqual(
            orca_remote.build_remote_account_select_argv(cfg_fallback, "remote-acct-2"),
            [
                "ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "remote-a-env",
                "orca", "account", "select", "--agent", "codex", "--account", "remote-acct-2", "--json",
            ],
        )

        # Disabled config and bad tokens fail closed.
        cfg_disabled, _ = orca_remote.parse_orca_remote_config(_valid_orca_dict(enabled=False))
        assert cfg_disabled is not None
        with self.assertRaises(ValueError):
            orca_remote.build_remote_account_select_argv(cfg_disabled, "remote-acct-1")
        for bad_id in ("", "-bad", "a b", "a/b", "a..b", _SYNTH_SECRET):
            with self.assertRaises(ValueError):
                orca_remote.build_remote_account_select_argv(cfg_host, bad_id)

        # Strict JSON response parser.
        good_out = json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-1"}})
        self.assertIsNone(orca_remote.parse_remote_account_select_output(good_out, "remote-acct-1"))
        bad_outputs = (
            "",
            "not-json",
            json.dumps(["ok"]),
            json.dumps({"ok": False, "result": {"activeAccountId": "remote-acct-1"}}),
            json.dumps({"result": {"activeAccountId": "remote-acct-1"}}),
            json.dumps({"ok": True, "result": "remote-acct-1"}),
            json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-2"}}),
            json.dumps({"ok": True, "result": {}}),
        )
        for bad_out in bad_outputs:
            with self.subTest(stdout=bad_out):
                self.assertEqual(
                    orca_remote.parse_remote_account_select_output(bad_out, "remote-acct-1"),
                    "remote_oauth_account_select_failed",
                )


class TestRemoteACodexOAuthDispatch(unittest.TestCase):
    """End-to-end _execute_orca_remote / execute_remote tests for remote-a Codex OAuth."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-c585c-")
        self.root = Path(os.path.realpath(self._tmp.name))
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir(mode=0o700)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo_dir)], check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.name", "Workro Bot"], check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.email", mail_address("workro-bot", "example.invalid")], check=True)
        (self.repo_dir / "AGENTS.md").write_text("# Test rules\n", encoding="utf-8")
        (self.repo_dir / "src").mkdir()
        (self.repo_dir / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "AGENTS.md", "src/app.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-q", "-m", "init"], check=True)
        self.base_sha = subprocess.check_output(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], text=True).strip()
        self.rules_digest = rule_bundle.rules_digest(self.repo_dir)

        self.bare_remote = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare_remote)], check=True)

        self._cfg_ctx = config_test_dir()
        self.config_dir = Path(self._cfg_ctx.__enter__())
        self._write_configs()

    def tearDown(self) -> None:
        self._cfg_ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def _write_configs(
        self,
        *,
        oauth_remote_accounts=None,
        oauth_select_ssh_host="remote-host-1",
        local_only: bool = False,
        repo_class: str = "normal",
    ) -> None:
        orca_block = _valid_orca_dict()
        if oauth_remote_accounts is not None:
            orca_block["oauth_remote_accounts"] = oauth_remote_accounts
        if oauth_select_ssh_host is not None:
            orca_block["oauth_select_ssh_host"] = oauth_select_ssh_host
        local_exec = {
            "repos": {REPO_KEY: str(self.repo_dir)},
            "repo_push_urls": {REPO_KEY: self.bare_remote.as_uri()},
            "repo_selectors": {REPO_KEY: "id:proj-remote-1"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": orca_block,
        }
        (self.config_dir / "local-exec.json").write_text(json.dumps(local_exec), encoding="utf-8")
        lanes_doc = {
            "lanes": [
                make_lane("codex-remote-oauth", agent="codex", placement="remote-a", priority=0,
                          account_lane="codex", key="oauth"),
                make_lane("codex-remote-bob", agent="codex", placement="remote-a", priority=1,
                          account_lane="codex", key="gateway"),
            ],
            "stages": [{"stage": "work", "allowed_placements": ["remote-a", "local"]}],
        }
        (self.config_dir / "lanes.json").write_text(json.dumps(lanes_doc), encoding="utf-8")
        routing_doc = {
            "ratings": [
                {
                    **make_rating("r-codex", task_type="implement", agent="codex", family="openai",
                                  group="openai", model="gpt-6.3-astra", priority=0),
                    "launch_model": "gw/bob/gpt-6.3-astra",
                }
            ],
            "disabled_models": [],
        }
        (self.config_dir / "routing.json").write_text(json.dumps(routing_doc), encoding="utf-8")
        (self.config_dir / "gateway-keys.json").write_text(
            json.dumps({"gateway_prefix": "gw", "keys": {"gateway": {"provider": "bob"}}}),
            encoding="utf-8",
        )
        (self.config_dir / "key-allow.json").write_text(
            json.dumps({"codex": {"bob": {"provider": "bob", "key": "gateway", "models": ["gpt-6.3-astra"]}}}),
            encoding="utf-8",
        )
        write_repo_policy(self.config_dir, REPO_KEY, local_only=local_only, repo_class=repo_class)

    def _make_dispatch(
        self,
        *,
        lane: str = "codex-remote-oauth",
        account_handle: str = "acct-aaa111",
        launch_model=None,
        node_id: str = "n-oauth-1",
        task_id: str = "t-oauth-1",
    ) -> exec_local.DispatchRecord:
        return exec_local.DispatchRecord(
            node_id=node_id,
            task_id=task_id,
            attempt_id=1,
            lane=lane,
            agent="codex",
            model="gpt-6.3-astra",
            effort="high",
            account_handle=account_handle,
            launch_model=launch_model,
            target_repo_key=REPO_KEY,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded spec for remote-a Codex OAuth worker",
            node_type="implement",
            family="openai",
            fence=1,
            rules_digest=self.rules_digest,
        )

    def test_mapped_oauth_dispatch_selects_account_under_flock_then_starts_worker_and_releases_lock(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
            oauth_select_ssh_host="remote-host-1",
        )
        ledger = Ledger(str(self.root / "state-ok"))
        lock_path = self.config_dir / ".remote-codex-oauth-remote-a-env.lock"
        calls = []
        lock_states = []

        def fake_runner(argv, **kwargs):
            calls.append(list(argv))
            lock_states.append(_is_lock_held(lock_path))
            if argv and argv[0] == "ssh":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-1"}}), ""
                )
            if argv and argv[0] == "orca":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_oauth001", "state": "ready"}}), ""
                )
            raise AssertionError(f"unexpected argv: {argv}")

        rec = self._make_dispatch(account_handle="acct-aaa111")
        res = remote_dispatch.execute_remote(
            rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=fake_runner, now=1700000000.0
        )
        self.assertEqual((res.status, res.submitted, res.dispatch_id), ("submitted", True, "ctx_oauth001"), res)
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0],
            [
                "ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "remote-host-1",
                "orca", "account", "select", "--agent", "codex", "--account", "remote-acct-1", "--json",
            ],
        )
        self.assertEqual(calls[1][:5], ["orca", "orchestration", "worker-start", "--on", "remote-a-env"])
        # Selector flock held across both account select and worker-start, then released immediately after.
        self.assertEqual(lock_states, [True, True])
        self.assertFalse(_is_lock_held(lock_path))
        self.assertFalse((self.config_dir / ".remote-orca-oauth-pending-remote-a-env.json").exists())
        self.assertEqual([e["type"] for e in ledger.read_events()], ["claim", "submit"])

    def test_unmapped_oauth_account_fails_closed_before_write_ahead_and_spawn(self) -> None:
        self._write_configs(oauth_remote_accounts={"acct-aaa111": "remote-acct-1"})
        cases = (
            ("unmapped_handle", self._make_dispatch(account_handle="acct-bbb222", node_id="n-unmap-1", task_id="t-unmap-1")),
            ("oauth_lane_non_oauth_handle", self._make_dispatch(lane="codex-remote-oauth", account_handle="bob", node_id="n-unmap-2", task_id="t-unmap-2")),
        )
        for label, rec in cases:
            with self.subTest(case=label):
                ledger = Ledger(str(self.root / f"state-{label}"))
                calls = []

                def never_runner(argv, **kwargs):
                    calls.append(list(argv))
                    raise AssertionError("must not invoke ssh or worker-start")

                res = remote_dispatch.execute_remote(
                    rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=never_runner, now=1700000000.0
                )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "remote_oauth_account_unmapped"))
                self.assertEqual(calls, [])
                self.assertEqual(ledger.read_events(), [])

    def test_failed_account_select_fails_closed_without_write_ahead_or_worker_start_and_unlinks_spec(self) -> None:
        self._write_configs(oauth_remote_accounts={"acct-aaa111": "remote-acct-1"})
        lock_path = self.config_dir / ".remote-codex-oauth-remote-a-env.lock"
        cases = (
            ("nonzero_rc", lambda argv, **kw: exec_local.CommandResult(255, "", "ssh failed"), "remote_oauth_account_select_failed"),
            ("mismatch_id", lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-2"}}), ""), "remote_oauth_account_select_failed"),
            ("not_ok", lambda argv, **kw: exec_local.CommandResult(0, json.dumps({"ok": False, "error": "not_found"}), ""), "remote_oauth_account_select_failed"),
            ("bad_json", lambda argv, **kw: exec_local.CommandResult(0, "not-json", ""), "remote_oauth_account_select_failed"),
            ("timeout", lambda argv, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, kw.get("timeout", 1))), "orca_submit_timeout"),
        )
        for label, select_fn, expected_reason in cases:
            with self.subTest(case=label):
                state_dir = self.root / f"state-fail-{label}"
                ledger = Ledger(str(state_dir))
                calls = []

                def failing_runner(argv, **kwargs):
                    calls.append(list(argv))
                    if argv and argv[0] == "ssh":
                        return select_fn(argv, **kwargs)
                    raise AssertionError(f"worker-start must not run after select failure: {argv}")

                rec = self._make_dispatch(node_id=f"n-fail-{label}", task_id=f"t-fail-{label}")
                res = remote_dispatch.execute_remote(
                    rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=failing_runner, now=1700000000.0
                )
                self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, expected_reason))
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], "ssh")
                self.assertEqual(ledger.read_events(), [])
                self.assertFalse(_is_lock_held(lock_path))
                specs_dir = state_dir / "specs"
                remaining_specs = list(specs_dir.rglob("*")) if specs_dir.exists() else []
                self.assertFalse(any(p.is_file() for p in remaining_specs), remaining_specs)

    def test_gateway_codex_remote_bob_skips_account_select_completely(self) -> None:
        self._write_configs(oauth_remote_accounts={"acct-aaa111": "remote-acct-1"})
        ledger = Ledger(str(self.root / "state-gw-bob"))
        calls = []

        def gw_runner(argv, **kwargs):
            calls.append(list(argv))
            if argv and argv[0] == "ssh":
                raise AssertionError("gateway lane must not invoke ssh account select")
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_gwbob01"}}), "")

        rec = self._make_dispatch(
            lane="codex-remote-bob",
            account_handle="bob",
            launch_model="gw/bob/gpt-6.3-astra",
            node_id="n-bob-1",
            task_id="t-bob-1",
        )
        with patch.object(keyallow, "load_gateway_prefix", return_value="gw"), \
             patch.object(keyallow, "load_keyallow_map", return_value={"codex": {"bob": {"provider": "bob", "key": "gateway", "models": ["gpt-6.3-astra"]}}}), \
             patch.object(exec_local, "_expected_gateway_provider", return_value="bob"):
            res = remote_dispatch.execute_remote(
                rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=gw_runner, now=1700000000.0
            )
        self.assertEqual((res.status, res.submitted, res.dispatch_id), ("submitted", True, "ctx_gwbob01"), res)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:5], ["orca", "orchestration", "worker-start", "--on", "remote-a-env"])
        self.assertEqual(calls[0][calls[0].index("--model") + 1], "gw/bob/gpt-6.3-astra")
        self.assertFalse((self.config_dir / ".remote-orca-oauth-pending-remote-a-env.json").exists())

    def test_local_only_and_phi_guards_remain_enforced_for_remote_a_codex_oauth(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-aaa111": "remote-acct-1"},
            local_only=True,
            repo_class="phi",
        )
        ledger = Ledger(str(self.root / "state-phi"))
        calls = []

        def never_runner(argv, **kwargs):
            calls.append(list(argv))
            raise AssertionError("PHI/local_only repo must never spawn ssh or remote worker")

        rec = self._make_dispatch(account_handle="acct-aaa111", node_id="n-phi-1", task_id="t-phi-1")
        res = remote_dispatch.execute_remote(
            rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=never_runner, now=1700000000.0
        )
        self.assertEqual((res.status, res.submitted), ("rejected", False))
        self.assertEqual(calls, [])
        self.assertEqual(ledger.read_events(), [])

    def test_account_select_runner_fallback_host_and_lock_timeout(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-bbb222": "remote-acct-2"},
            oauth_select_ssh_host=None,
        )
        ledger = Ledger(str(self.root / "state-sep-runner"))
        select_calls = []
        worker_calls = []

        def select_runner(argv, **kwargs):
            select_calls.append(list(argv))
            return exec_local.CommandResult(
                0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-2"}}), ""
            )

        def worker_runner(argv, **kwargs):
            worker_calls.append(list(argv))
            return exec_local.CommandResult(
                0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_oauth002", "state": "ready"}}), ""
            )

        rec = self._make_dispatch(account_handle="acct-bbb222", node_id="n-sep-1", task_id="t-sep-1")
        res = remote_dispatch.execute_remote(
            rec,
            placement="remote-a",
            ledger=ledger,
            config_dir=self.config_dir,
            runner=worker_runner,
            account_select_runner=select_runner,
            now=1700000000.0,
        )
        self.assertEqual((res.status, res.submitted, res.dispatch_id), ("submitted", True, "ctx_oauth002"), res)
        self.assertEqual(len(select_calls), 1)
        self.assertEqual(
            select_calls[0][:8],
            ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "remote-a-env"],
        )
        self.assertEqual(len(worker_calls), 1)

        # When another holder keeps the selector flock past submit_deadline, fail closed with orca_submit_timeout.
        lock_path = self.config_dir / ".remote-codex-oauth-remote-a-env.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state_to = self.root / "state-lock-to"
            ledger_to = Ledger(str(state_to))
            called = []

            def never_called(argv, **kwargs):
                called.append(list(argv))
                raise AssertionError("must not run while selector lock is held")

            rec_to = self._make_dispatch(account_handle="acct-bbb222", node_id="n-lockto-1", task_id="t-lockto-1")
            res_to = remote_dispatch.execute_remote(
                rec_to,
                placement="remote-a",
                ledger=ledger_to,
                config_dir=self.config_dir,
                runner=never_called,
                now=1700000000.0,
                timeout_s=0.6,
            )
            self.assertEqual((res_to.status, res_to.submitted, res_to.reason), ("rejected", False, "orca_submit_timeout"))
            self.assertEqual(called, [])
            self.assertEqual(ledger_to.read_events(), [])
            specs_dir = state_to / "specs"
            remaining = list(specs_dir.rglob("*")) if specs_dir.exists() else []
            self.assertFalse(any(p.is_file() for p in remaining), remaining)
        finally:
            os.close(fd)

    def _fake_clock(self, start: float = 100.0):
        state = {"now": start, "sleeps": []}

        def monotonic() -> float:
            return state["now"]

        def sleep(dt: float) -> None:
            state["sleeps"].append(dt)
            state["now"] += dt

        return monotonic, sleep, state

    def test_starting_worker_confirmed_by_worker_show_clears_pending_and_allows_account_b(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
            oauth_select_ssh_host="remote-host-1",
        )
        lock_path = self.config_dir / ".remote-codex-oauth-remote-a-env.lock"
        pending_path = self.config_dir / ".remote-orca-oauth-pending-remote-a-env.json"
        mono, slp, _clk = self._fake_clock()

        calls1 = []
        show_obs = []
        show_n = {"n": 0}

        def runner1(argv, **kwargs):
            calls1.append(list(argv))
            if argv[0] == "ssh":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-1"}}), ""
                )
            if argv[:3] == ["orca", "orchestration", "worker-start"]:
                self.assertTrue(_is_lock_held(lock_path))
                self.assertTrue(pending_path.exists())
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_start001", "state": "starting"}}), ""
                )
            if argv[:3] == ["orca", "orchestration", "worker-show"]:
                show_n["n"] += 1
                show_obs.append((_is_lock_held(lock_path), pending_path.exists()))
                st_name = "starting" if show_n["n"] == 1 else "running"
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_start001", "state": st_name}}), ""
                )
            raise AssertionError(f"unexpected argv: {argv}")

        ledger1 = Ledger(str(self.root / "state-bind-1"))
        rec1 = self._make_dispatch(account_handle="acct-aaa111", node_id="n-bind-1", task_id="t-bind-1")
        res1 = remote_dispatch.execute_remote(
            rec1,
            placement="remote-a",
            ledger=ledger1,
            config_dir=self.config_dir,
            runner=runner1,
            now=1700000001.0,
            monotonic=mono,
            sleep=slp,
        )
        self.assertEqual((res1.status, res1.submitted, res1.dispatch_id), ("submitted", True, "ctx_start001"), res1)
        self.assertEqual(show_obs, [(True, True), (True, True)])
        self.assertFalse(_is_lock_held(lock_path))
        self.assertFalse(pending_path.exists())

        # Second back-to-back dispatch to Account B selects Account B and succeeds.
        calls2 = []

        def runner2(argv, **kwargs):
            calls2.append(list(argv))
            if argv[0] == "ssh":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-2"}}), ""
                )
            if argv[:3] == ["orca", "orchestration", "worker-start"]:
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_start002", "state": "ready"}}), ""
                )
            raise AssertionError(f"unexpected argv: {argv}")

        ledger2 = Ledger(str(self.root / "state-bind-2"))
        rec2 = self._make_dispatch(account_handle="acct-bbb222", node_id="n-bind-2", task_id="t-bind-2")
        res2 = remote_dispatch.execute_remote(
            rec2,
            placement="remote-a",
            ledger=ledger2,
            config_dir=self.config_dir,
            runner=runner2,
            now=1700000002.0,
            monotonic=mono,
            sleep=slp,
        )
        self.assertEqual((res2.status, res2.submitted, res2.dispatch_id), ("submitted", True, "ctx_start002"), res2)
        self.assertEqual(calls2[0][-2], "remote-acct-2")
        self.assertEqual(len(calls2), 2)
        self.assertFalse(pending_path.exists())

    def test_starting_worker_unconfirmed_persists_pending_and_blocks_account_b_and_unlinks_spec(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
            oauth_select_ssh_host="remote-host-1",
        )
        lock_path = self.config_dir / ".remote-codex-oauth-remote-a-env.lock"
        pending_path = self.config_dir / ".remote-orca-oauth-pending-remote-a-env.json"

        for label, show_reply in (
            (
                "stays_starting",
                exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_stuck001", "state": "starting"}}), ""
                ),
            ),
            (
                "show_fails",
                exec_local.CommandResult(1, "", "remote show failed"),
            ),
        ):
            with self.subTest(case=label):
                if pending_path.exists():
                    pending_path.unlink()
                mono, slp, _clk = self._fake_clock()

                def runner1(argv, **kwargs):
                    if argv[0] == "ssh":
                        return exec_local.CommandResult(
                            0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-1"}}), ""
                        )
                    if argv[:3] == ["orca", "orchestration", "worker-start"]:
                        return exec_local.CommandResult(
                            0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_stuck001", "state": "starting"}}), ""
                        )
                    if argv[:3] == ["orca", "orchestration", "worker-show"]:
                        return show_reply
                    raise AssertionError(f"unexpected argv: {argv}")

                ledger1 = Ledger(str(self.root / f"state-unconf-1-{label}"))
                rec1 = self._make_dispatch(account_handle="acct-aaa111", node_id=f"n-unconf-1-{label}", task_id=f"t-unconf-1-{label}")
                with patch.object(exec_local, "_ORCA_OAUTH_READY_TIMEOUT_S", 0.5), \
                     patch.object(exec_local, "_ORCA_OAUTH_READY_POLL_INTERVAL_S", 0.25):
                    res1 = remote_dispatch.execute_remote(
                        rec1,
                        placement="remote-a",
                        ledger=ledger1,
                        config_dir=self.config_dir,
                        runner=runner1,
                        now=1700000010.0,
                        monotonic=mono,
                        sleep=slp,
                    )
                self.assertEqual((res1.status, res1.submitted, res1.dispatch_id), ("submitted", True, "ctx_stuck001"), res1)
                self.assertFalse(_is_lock_held(lock_path))
                self.assertTrue(pending_path.exists())
                self.assertEqual(stat.S_IMODE(os.lstat(pending_path).st_mode), 0o600)
                raw_txt = pending_path.read_text(encoding="utf-8")
                self.assertNotIn("remote-acct-1", raw_txt)
                self.assertEqual(
                    json.loads(raw_txt),
                    {
                        "account_handle": "acct-aaa111",
                        "dispatch_id": "ctx_stuck001",
                        "reason": "remote_oauth_binding_unconfirmed",
                        "recorded_at": 1700000010.0,
                    },
                )

                # Second back-to-back dispatch to Account B fails closed BEFORE account select and worker-start, unlinking spec.
                calls2 = []

                def runner2(argv, **kwargs):
                    calls2.append(list(argv))
                    if argv[:3] == ["orca", "orchestration", "worker-show"]:
                        return show_reply
                    raise AssertionError(f"must not call ssh account select or worker-start: {argv}")

                state2 = self.root / f"state-unconf-2-{label}"
                ledger2 = Ledger(str(state2))
                rec2 = self._make_dispatch(account_handle="acct-bbb222", node_id=f"n-unconf-2-{label}", task_id=f"t-unconf-2-{label}")
                res2 = remote_dispatch.execute_remote(
                    rec2,
                    placement="remote-a",
                    ledger=ledger2,
                    config_dir=self.config_dir,
                    runner=runner2,
                    now=1700000011.0,
                    monotonic=mono,
                    sleep=slp,
                )
                self.assertEqual(
                    (res2.status, res2.submitted, res2.reason),
                    ("rejected", False, "remote_oauth_pending_unconfirmed"),
                    res2,
                )
                self.assertEqual(len(calls2), 1)
                self.assertEqual(calls2[0][:3], ["orca", "orchestration", "worker-show"])
                self.assertFalse(any(c[0] == "ssh" for c in calls2))
                self.assertFalse(any(c[:3] == ["orca", "orchestration", "worker-start"] for c in calls2))
                self.assertEqual(ledger2.read_events(), [])
                specs_dir = state2 / "specs"
                remaining = list(specs_dir.rglob("*")) if specs_dir.exists() else []
                self.assertFalse(any(p.is_file() for p in remaining), remaining)
                self.assertTrue(pending_path.exists())

        # Corrupt pending marker fails closed before account select with zero subprocess calls.
        pending_path.write_text("{corrupt-json", encoding="utf-8")
        state_bad = self.root / "state-corrupt-pending"
        ledger_bad = Ledger(str(state_bad))
        bad_calls = []
        res_bad = remote_dispatch.execute_remote(
            self._make_dispatch(account_handle="acct-bbb222", node_id="n-corrupt-1", task_id="t-corrupt-1"),
            placement="remote-a",
            ledger=ledger_bad,
            config_dir=self.config_dir,
            runner=lambda argv, **kw: bad_calls.append(list(argv)),
            now=1700000012.0,
        )
        self.assertEqual((res_bad.status, res_bad.submitted, res_bad.reason), ("rejected", False, "remote_oauth_pending_unconfirmed"))
        self.assertEqual(bad_calls, [])
        specs_bad = state_bad / "specs"
        self.assertFalse(any(p.is_file() for p in (specs_bad.rglob("*") if specs_bad.exists() else [])))

    def test_unknown_submitted_persists_pending_and_blocks_account_b_while_gateway_stays_unaffected(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
            oauth_select_ssh_host="remote-host-1",
        )
        lock_path = self.config_dir / ".remote-codex-oauth-remote-a-env.lock"
        pending_path = self.config_dir / ".remote-orca-oauth-pending-remote-a-env.json"

        def runner_unk(argv, **kwargs):
            if argv[0] == "ssh":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-1"}}), ""
                )
            if argv[:3] == ["orca", "orchestration", "worker-start"]:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))
            raise AssertionError(f"unexpected argv: {argv}")

        ledger1 = Ledger(str(self.root / "state-unk-1"))
        rec1 = self._make_dispatch(account_handle="acct-aaa111", node_id="n-unk-1", task_id="t-unk-1")
        res1 = remote_dispatch.execute_remote(
            rec1, placement="remote-a", ledger=ledger1, config_dir=self.config_dir, runner=runner_unk, now=1700000020.0
        )
        self.assertEqual((res1.status, res1.submitted, res1.reason), ("failed", False, "orca_submit_unknown"), res1)
        self.assertFalse(_is_lock_held(lock_path))
        self.assertTrue(pending_path.exists())
        self.assertEqual(
            json.loads(pending_path.read_text(encoding="utf-8")),
            {
                "account_handle": "acct-aaa111",
                "dispatch_id": None,
                "reason": "remote_oauth_worker_unknown_submitted",
                "recorded_at": 1700000020.0,
            },
        )

        # Second dispatch to Account B fails closed WITHOUT calling worker-show, account select, or worker-start.
        state2 = self.root / "state-unk-2"
        ledger2 = Ledger(str(state2))
        calls2 = []

        def never_runner(argv, **kwargs):
            calls2.append(list(argv))
            raise AssertionError(f"must not invoke ssh or orca while unknown_submitted pending guard is active: {argv}")

        rec2 = self._make_dispatch(account_handle="acct-bbb222", node_id="n-unk-2", task_id="t-unk-2")
        res2 = remote_dispatch.execute_remote(
            rec2, placement="remote-a", ledger=ledger2, config_dir=self.config_dir, runner=never_runner, now=1700000021.0
        )
        self.assertEqual((res2.status, res2.submitted, res2.reason), ("rejected", False, "remote_oauth_pending_unconfirmed"), res2)
        self.assertEqual(calls2, [])
        self.assertEqual(ledger2.read_events(), [])
        specs2 = state2 / "specs"
        self.assertFalse(any(p.is_file() for p in (specs2.rglob("*") if specs2.exists() else [])))

        # Gateway lane (codex-remote-bob) NEVER touches or gets blocked by the OAuth pending marker.
        gw_calls = []

        def gw_runner(argv, **kwargs):
            gw_calls.append(list(argv))
            return exec_local.CommandResult(0, json.dumps({"ok": True, "result": {"dispatchId": "ctx_gwbob02"}}), "")

        ledger_gw = Ledger(str(self.root / "state-unk-gw"))
        rec_gw = self._make_dispatch(
            lane="codex-remote-bob",
            account_handle="bob",
            launch_model="gw/bob/gpt-6.3-astra",
            node_id="n-gw-2",
            task_id="t-gw-2",
        )
        with patch.object(keyallow, "load_gateway_prefix", return_value="gw"), \
             patch.object(keyallow, "load_keyallow_map", return_value={"codex": {"bob": {"provider": "bob", "key": "gateway", "models": ["gpt-6.3-astra"]}}}), \
             patch.object(exec_local, "_expected_gateway_provider", return_value="bob"):
            res_gw = remote_dispatch.execute_remote(
                rec_gw, placement="remote-a", ledger=ledger_gw, config_dir=self.config_dir, runner=gw_runner, now=1700000022.0
            )
        self.assertEqual((res_gw.status, res_gw.submitted, res_gw.dispatch_id), ("submitted", True, "ctx_gwbob02"), res_gw)
        self.assertEqual(len(gw_calls), 1)
        self.assertEqual(gw_calls[0][:3], ["orca", "orchestration", "worker-start"])
        self.assertTrue(pending_path.exists())

    def test_pending_recovery_once_worker_show_reports_bound_and_pre_submit_reject_clears_pending(self) -> None:
        self._write_configs(
            oauth_remote_accounts={"acct-aaa111": "remote-acct-1", "acct-bbb222": "remote-acct-2"},
            oauth_select_ssh_host="remote-host-1",
        )
        pending_path = self.config_dir / ".remote-orca-oauth-pending-remote-a-env.json"

        # Recovery: persisted dispatch_id later reports bound via worker-show -> clears pending, selects Account B, succeeds.
        for idx, (label, show_payload) in enumerate(
            (
                ("ready", {"ok": True, "result": {"dispatchId": "ctx_prev001", "state": "ready"}}),
                ("running", {"ok": True, "result": {"dispatchId": "ctx_prev001", "state": "running"}}),
                ("completed", {"ok": True, "result": {"dispatchId": "ctx_prev001", "state": "completed"}}),
                ("exited_liveness", {"ok": True, "result": {"dispatchId": "ctx_prev001", "state": "starting", "liveness": "exited"}}),
            ),
            start=1,
        ):
            with self.subTest(recovery=label):
                pending_path.write_text(
                    json.dumps(
                        {
                            "account_handle": "acct-aaa111",
                            "dispatch_id": "ctx_prev001",
                            "reason": "remote_oauth_binding_unconfirmed",
                            "recorded_at": 1700000000.0,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.chmod(pending_path, 0o600)
                calls = []

                def rec_runner(argv, **kwargs):
                    calls.append(list(argv))
                    if argv[:3] == ["orca", "orchestration", "worker-show"]:
                        return exec_local.CommandResult(0, json.dumps(show_payload), "")
                    if argv[0] == "ssh":
                        # Pending marker must already be cleared before switching to Account B.
                        self.assertFalse(pending_path.exists())
                        return exec_local.CommandResult(
                            0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-2"}}), ""
                        )
                    if argv[:3] == ["orca", "orchestration", "worker-start"]:
                        return exec_local.CommandResult(
                            0, json.dumps({"ok": True, "result": {"dispatchId": f"ctx_rec00{idx}", "state": "ready"}}), ""
                        )
                    raise AssertionError(f"unexpected argv: {argv}")

                ledger = Ledger(str(self.root / f"state-rec-{label}"))
                rec = self._make_dispatch(account_handle="acct-bbb222", node_id=f"n-rec-{idx}", task_id=f"t-rec-{idx}")
                res = remote_dispatch.execute_remote(
                    rec, placement="remote-a", ledger=ledger, config_dir=self.config_dir, runner=rec_runner, now=1700000030.0 + idx
                )
                self.assertEqual((res.status, res.submitted, res.dispatch_id), ("submitted", True, f"ctx_rec00{idx}"), res)
                self.assertEqual([c[0] for c in calls], ["orca", "ssh", "orca"])
                self.assertEqual(calls[0][:3], ["orca", "orchestration", "worker-show"])
                self.assertEqual(calls[1][-2], "remote-acct-2")
                self.assertEqual(calls[2][:3], ["orca", "orchestration", "worker-start"])
                self.assertFalse(pending_path.exists())

        # Clean pre-submit rejection from worker-start clears the write-ahead pending marker.
        ledger_rej = Ledger(str(self.root / "state-presub-rej"))
        saw_pending_at_start = []

        def rej_runner(argv, **kwargs):
            if argv[0] == "ssh":
                return exec_local.CommandResult(
                    0, json.dumps({"ok": True, "result": {"activeAccountId": "remote-acct-1"}}), ""
                )
            if argv[:3] == ["orca", "orchestration", "worker-start"]:
                saw_pending_at_start.append(pending_path.exists())
                return exec_local.CommandResult(
                    1,
                    json.dumps({"ok": False, "error": {"code": "invalid_repo", "data": {"effectsApplied": False}}}),
                    "",
                )
            raise AssertionError(f"unexpected argv: {argv}")

        rec_rej = self._make_dispatch(account_handle="acct-aaa111", node_id="n-rej-1", task_id="t-rej-1")
        res_rej = remote_dispatch.execute_remote(
            rec_rej, placement="remote-a", ledger=ledger_rej, config_dir=self.config_dir, runner=rej_runner, now=1700000040.0
        )
        self.assertEqual((res_rej.status, res_rej.submitted), ("rejected", False), res_rej)
        self.assertEqual(saw_pending_at_start, [True])
        self.assertFalse(pending_path.exists())


if __name__ == "__main__":
    unittest.main()
