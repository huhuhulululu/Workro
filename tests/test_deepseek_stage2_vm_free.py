"""Stage 2B tests: VM Free DeepSeek group launch handle, identity isolation, and inflight cap closure.

Pure synthetic fixtures only (neutral placeholders group/pool-deepseek-free, acct-ds-1,
acme/app). No network calls, no real gateways/VMs, no credentials, macOS realpath safe.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests._helpers_doctor import _clean_routing, _live_local_lanes
from workro import (
    cli as workro_cli,
    dispatch as workro_dispatch,
    doctor,
    exec_local,
    exec_local_config,
    exec_local_validate,
    remote_dispatch,
    rule_bundle,
    vm_adapter,
    vm_keyscan,
)
from workro.ledger import Ledger, validate_event
from workro.vm_writer_cmd import (
    VM_WRITER_IDENTITY_MISMATCH,
    VM_WRITER_IDENTITY_MISSING,
    VM_WRITER_MODEL_NOT_ALLOWED,
    VMWriterConfig,
    build_vm_writer_launch_argv,
    extract_vm_writer_receipt_identity,
    load_vm_writer_config,
    resolve_vm_writer_model,
    resolve_vm_writer_observed_identity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
KEYLESS_ENTRY_PATH = REPO_ROOT / "scripts" / "vm" / "keyless_entry.py"
GROUP_HANDLE = "group/pool-deepseek-free"
DS_MODEL = "deepseek-v4.1-flash-sg"
DS_ACCOUNT = "acct-ds-1"
VM_FREE = "vm_free"
NOW = 1_700_000_000.0
VERIFY_CMDS = ["PYTHONPATH=src python3 -B -m unittest tests.test_deepseek_stage2_vm_free"]
SYNTH_PATCH = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def answer():\n"
    "-    return 41\n"
    "+    return 42\n"
)


def _synth_key() -> bytes:
    return bytes(65 + (i * 7) % 26 for i in range(48))


def _load_keyless_entry():
    spec = importlib.util.spec_from_file_location("workro_keyless_entry_stage2b", str(KEYLESS_ENTRY_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_writer_cfg(
    config_dir: Path,
    *,
    default_model: str = "claude-fable-5-2",
    allowed_models: tuple[str, ...] = ("claude-fable-5-2", GROUP_HANDLE),
    prefix: str = "0123456789abcdef",
) -> Path:
    priv = Path(os.path.realpath(config_dir)) / "private"
    priv.mkdir(mode=0o700, exist_ok=True)
    priv.chmod(0o700)
    key = priv / "writer_token"
    key.write_bytes(_synth_key() + b"\n")
    key.chmod(0o600)
    key.with_suffix(".models").write_text("\n".join(allowed_models) + "\n", encoding="utf-8")
    (config_dir / "vm-writer.json").write_text(
        json.dumps(
            {
                "key_file": str(key),
                "gateway_base_url": "https://[::1]/test",
                "model": default_model,
                "claude_sha256_prefix": prefix,
                "claude_version": "fixture version 1",
                "image": "synthetic-writer",
            }
        ),
        encoding="utf-8",
    )
    return key


def _deepseek_vm_lane(**overrides) -> dict:
    row = {
        "id": "deepseek-vm",
        "agent": "vm",
        "account_lane": "deepseek",
        "placement": VM_FREE,
        "priority": 0,
        "key": "gateway",
        "launch_model": GROUP_HANDLE,
        "status": "live",
        "entry": "scripts/vm/keyless_entry.py",
        "submit_point": "lease acquired",
        "reject_codes": [2, 3, 4, 5, "REJECTED_PREFLIGHT"],
        "probe": "fixture probe",
        "source": "docs/specs/keyless-vm-entry.md",
    }
    row.update(overrides)
    return row


def _deepseek_routing(**overrides) -> dict:
    doc = {
        "groups": {"deepseek-free": ["deepseek"], "openai": ["openai"]},
        "group_members": {"deepseek-free": [DS_ACCOUNT], "openai": ["acct-o1"]},
        "ratings": [
            {
                "id": "impl-deepseek-vm",
                "source": "catalog/model-info.json#deepseek-v4.1-flash-sg/high",
                "task_type": "implement",
                "agent": "vm",
                "family": "deepseek",
                "group": "deepseek-free",
                "model": DS_MODEL,
                "effort": "high",
                "launch_model": GROUP_HANDLE,
                "priority": 0,
            },
            {
                "id": "impl-codex",
                "source": "owner line",
                "task_type": "implement",
                "agent": "codex",
                "family": "openai",
                "group": "openai",
                "model": "gpt-5.4",
                "effort": "high",
                "launch_model": "gw-a/openai/gpt-5.4",
                "priority": 1,
            },
        ],
        "model_tiers": {DS_MODEL: "L", "gpt-5.4": "L"},
    }
    doc.update(overrides)
    return doc


def _run_remote_writer_wrapper(ke_mod, stdout_text: str) -> dict:
    """Execute keyless_entry._REMOTE_WRITER_RUN_PY against a synthetic local CLI emitter."""
    with tempfile.TemporaryDirectory(prefix="workro-s2b-wrap-") as td:
        root = Path(os.path.realpath(td))
        work = root / "work"
        home = root / "home"
        vmtmp = root / "tmp"
        for d in (work, home, vmtmp):
            d.mkdir(mode=0o700)
        key_file = root / "writer.key"
        key_file.write_bytes(_synth_key())
        key_file.chmod(0o600)
        (root / "writer.prompt").write_text("Bounded synthetic spec.\n", encoding="utf-8")
        cli_bin = root / "fake-cli"
        cli_bin.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"sys.stdout.write({stdout_text!r})\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        cli_bin.chmod(0o700)
        cmd_argv = [str(cli_bin), "-p", "--model", GROUP_HANDLE]
        run_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(home),
            "TMPDIR": str(vmtmp),
            "ANTHROPIC_API_KEY": _synth_key().decode("ascii"),
        }
        proc = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c", ke_mod._REMOTE_WRITER_RUN_PY,
                str(root), json.dumps(cmd_argv), "https://[::1]/test",
            ],
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads((root / "writer.status.json").read_text(encoding="utf-8"))


_FAKE_STAGE2B_ENTRY = """#!{python}
import json, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"argv": argv}}) + "\\n")
with open(os.path.join(here, "scenario.json"), "r", encoding="utf-8") as fh:
    scen = json.load(fh)
resp = scen.get(argv[0], {{}})
out = dict(resp.get("out", {{}}))
if argv[0] == "run" and "stage_patch" in resp:
    stage = argv[argv.index("--writer-stage") + 1]
    subprocess.run(
        ["git", "-C", stage, "apply", "--index", "-"],
        input=resp["stage_patch"].encode("utf-8"),
        check=True,
    )
    tree = subprocess.check_output(["git", "-C", stage, "write-tree"], text=True).strip()
    proof = {{"scanned_tree": tree}}
    if "proof_extra" in resp:
        proof.update(resp["proof_extra"])
    out["stdout"] = json.dumps(proof)
sys.stdout.write(json.dumps(out))
sys.exit(int(resp.get("rc", 0)))
"""


class DeepSeekGroupIdentityAndKeylessEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-s2b-id-")
        self.root = Path(os.path.realpath(self._tmp.name))
        self.ke = _load_keyless_entry()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_group_launch_model_allowlist_resolution_and_no_fallback(self) -> None:
        cfg_dir = self.root / "cfg-ok"
        cfg_dir.mkdir()
        _write_writer_cfg(cfg_dir, allowed_models=("claude-fable-5-2", GROUP_HANDLE))

        cfg = load_vm_writer_config(
            cfg_dir,
            expected_model=DS_MODEL,
            expected_family="deepseek",
            require_expected=True,
            launch_model=GROUP_HANDLE,
            expected_launch_group=GROUP_HANDLE,
        )
        self.assertEqual(cfg.model, GROUP_HANDLE)
        argv = build_vm_writer_launch_argv("/usr/local/bin/claude", cfg, "40", json_output=True)
        self.assertEqual(argv[argv.index("--model") + 1], GROUP_HANDLE)

        # Missing group handle in .models MUST fail closed and never fall back to bare or deepseek/<model>.
        cfg_nofb = self.root / "cfg-nofb"
        cfg_nofb.mkdir()
        _write_writer_cfg(
            cfg_nofb,
            allowed_models=("claude-fable-5-2", DS_MODEL, f"deepseek/{DS_MODEL}"),
        )
        with self.assertRaises(ValueError) as cm:
            load_vm_writer_config(
                cfg_nofb,
                expected_model=DS_MODEL,
                expected_family="deepseek",
                require_expected=True,
                launch_model=GROUP_HANDLE,
                expected_launch_group=GROUP_HANDLE,
            )
        self.assertEqual(str(cm.exception), VM_WRITER_MODEL_NOT_ALLOWED)

        base_cfg = VMWriterConfig(
            key_file=cfg.key_file,
            gateway_base_url=cfg.gateway_base_url,
            model="claude-fable-5-2",
            claude_sha256_prefix=cfg.claude_sha256_prefix,
            claude_version=cfg.claude_version,
            image=cfg.image,
        )
        for bad_lm, exp_grp in (
            (None, GROUP_HANDLE),
            ("group/pool-other", GROUP_HANDLE),
            (f" {GROUP_HANDLE} ", GROUP_HANDLE),
            (f"{GROUP_HANDLE}\n", GROUP_HANDLE),
            (DS_MODEL, GROUP_HANDLE),
            (f"deepseek/{DS_MODEL}", GROUP_HANDLE),
        ):
            with self.subTest(launch_model=bad_lm, expected_group=exp_grp):
                self.assertEqual(
                    resolve_vm_writer_model(
                        base_cfg,
                        DS_MODEL,
                        "deepseek",
                        allowed_models=(GROUP_HANDLE, "group/pool-other", DS_MODEL, f"deepseek/{DS_MODEL}"),
                        launch_model=bad_lm,
                        expected_launch_group=exp_grp,
                    ),
                    (None, VM_WRITER_MODEL_NOT_ALLOWED),
                )

    def test_receipt_source_isolation_and_exact_pre_strip_echo(self) -> None:
        # 1. Valid DeepSeek free group stream: assistant=real model, result.modelUsage={group: ...}.
        ok_stream = (
            json.dumps({"type": "system", "subtype": "init", "model": GROUP_HANDLE}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "model": f"deepseek/{DS_MODEL}"}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "modelUsage": {GROUP_HANDLE: {"inputTokens": 10}}}) + "\n"
        )
        m_ok, f_ok = extract_vm_writer_receipt_identity(ok_stream, expected_launch_model=GROUP_HANDLE)
        self.assertEqual(m_ok, (f"deepseek/{DS_MODEL}",))
        self.assertEqual(resolve_vm_writer_observed_identity(m_ok, f_ok), (DS_MODEL, "deepseek", None))

        wstat_ok = _run_remote_writer_wrapper(self.ke, ok_stream)
        self.assertEqual(wstat_ok.get("observed_models"), [f"deepseek/{DS_MODEL}"])
        self.assertEqual(wstat_ok.get("observed_result_usage_models"), [GROUP_HANDLE])
        self.assertTrue(wstat_ok.get("assistant_model_seen"))
        self.assertEqual(
            self.ke._resolve_report_identity(wstat_ok, expected_launch_model=GROUP_HANDLE),
            (DS_MODEL, "deepseek", None),
        )

        # 2. Legacy expected_launch_model=None stream & conflict stream retain existing return codes.
        legacy_ok = (
            json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "gpt-6.3-astra"}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "modelUsage": {"gpt-6.3-astra": {"inputTokens": 5}}}) + "\n"
        )
        m_leg, f_leg = extract_vm_writer_receipt_identity(legacy_ok, expected_launch_model=None)
        self.assertEqual(resolve_vm_writer_observed_identity(m_leg, f_leg), ("gpt-6.3-astra", "openai", None))
        wstat_leg = _run_remote_writer_wrapper(self.ke, legacy_ok)
        self.assertEqual(
            self.ke._resolve_report_identity(wstat_leg, expected_launch_model=None),
            ("gpt-6.3-astra", "openai", None),
        )

        legacy_conflict = (
            json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "claude-fable-5-2"}}) + "\n"
            + json.dumps({"type": "result", "subtype": "success", "modelUsage": {"gpt-6.3-astra": {"inputTokens": 5}}}) + "\n"
        )
        mc, fc = extract_vm_writer_receipt_identity(legacy_conflict, expected_launch_model=None)
        self.assertEqual(resolve_vm_writer_observed_identity(mc, fc)[2], VM_WRITER_IDENTITY_MISMATCH)
        wstat_conf = _run_remote_writer_wrapper(self.ke, legacy_conflict)
        self.assertEqual(
            self.ke._resolve_report_identity(wstat_conf, expected_launch_model=None)[2],
            VM_WRITER_IDENTITY_MISMATCH,
        )

        # 3. Negative (1): Pre-strip exact echo rejects padded/newline group handles in both vm_writer_cmd & keyless_entry.
        for padded_echo in (f" {GROUP_HANDLE} ", f"{GROUP_HANDLE}\n"):
            with self.subTest(padded_echo=padded_echo):
                padded_stream = (
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "model": f"deepseek/{DS_MODEL}"}}) + "\n"
                    + json.dumps({"type": "result", "subtype": "success", "modelUsage": {padded_echo: {"inputTokens": 10}}}) + "\n"
                )
                mp, fp = extract_vm_writer_receipt_identity(padded_stream, expected_launch_model=GROUP_HANDLE)
                _, _, err_cmd = resolve_vm_writer_observed_identity(mp, fp)
                self.assertIsNotNone(err_cmd)
                wstat_pad = _run_remote_writer_wrapper(self.ke, padded_stream)
                self.assertEqual(wstat_pad.get("observed_result_usage_models"), [padded_echo])
                _, _, err_ke = self.ke._resolve_report_identity(wstat_pad, expected_launch_model=GROUP_HANDLE)
                self.assertIsNotNone(err_ke)

        # 4. Negative (2): Swapped sources, result-only without assistant, expected_launch_model=None/non-group,
        #    extra model, other group, duplicate type conflict, and truncated reports all fail closed.
        neg_streams = (
            (
                "swapped_assistant_group_result_real",
                json.dumps({"type": "assistant", "message": {"role": "assistant", "model": GROUP_HANDLE}}) + "\n"
                + json.dumps({"type": "result", "subtype": "success", "modelUsage": {f"deepseek/{DS_MODEL}": {"inputTokens": 3}}}) + "\n",
                GROUP_HANDLE,
            ),
            (
                "result_only_no_assistant",
                json.dumps({"type": "result", "subtype": "success", "modelUsage": {GROUP_HANDLE: {"inputTokens": 3}}}) + "\n",
                GROUP_HANDLE,
            ),
            (
                "expected_launch_model_none_with_group_usage",
                ok_stream,
                None,
            ),
            (
                "expected_launch_model_non_group_with_group_usage",
                ok_stream,
                DS_MODEL,
            ),
            (
                "extra_model_in_result_usage",
                json.dumps({"type": "assistant", "message": {"role": "assistant", "model": f"deepseek/{DS_MODEL}"}}) + "\n"
                + json.dumps({"type": "result", "subtype": "success", "modelUsage": {GROUP_HANDLE: {"inputTokens": 2}, "gpt-6.3-astra": {"inputTokens": 2}}}) + "\n",
                GROUP_HANDLE,
            ),
            (
                "other_group_in_result_usage",
                json.dumps({"type": "assistant", "message": {"role": "assistant", "model": f"deepseek/{DS_MODEL}"}}) + "\n"
                + json.dumps({"type": "result", "subtype": "success", "modelUsage": {"group/pool-other": {"inputTokens": 2}}}) + "\n",
                GROUP_HANDLE,
            ),
            (
                "duplicate_type_key_conflict",
                json.dumps({"type": "assistant", "message": {"role": "assistant", "model": f"deepseek/{DS_MODEL}"}}) + "\n"
                + '{"type":"assistant","type":"result","modelUsage":{"group/pool-deepseek-free":{"inputTokens":2}}}\n',
                GROUP_HANDLE,
            ),
        )
        for label, stream, exp_lm in neg_streams:
            with self.subTest(case=label):
                mn, fn = extract_vm_writer_receipt_identity(stream, expected_launch_model=exp_lm)
                _, _, err_cmd = resolve_vm_writer_observed_identity(mn, fn)
                self.assertIsNotNone(err_cmd, (label, mn, fn))
                wstat = _run_remote_writer_wrapper(self.ke, stream)
                _, _, err_ke = self.ke._resolve_report_identity(wstat, expected_launch_model=exp_lm)
                self.assertIsNotNone(err_ke, (label, wstat))

        # Conflict / truncated flags in keyless_entry._resolve_report_identity fail closed first.
        base_rep = {
            "observed_models": [f"deepseek/{DS_MODEL}"],
            "observed_result_usage_models": [GROUP_HANDLE],
            "assistant_model_seen": True,
        }
        self.assertEqual(
            self.ke._resolve_report_identity({**base_rep, "identity_conflict": True}, expected_launch_model=GROUP_HANDLE),
            (None, None, VM_WRITER_IDENTITY_MISMATCH),
        )
        self.assertEqual(
            self.ke._resolve_report_identity({**base_rep, "identity_truncated": True}, expected_launch_model=GROUP_HANDLE),
            (None, None, VM_WRITER_IDENTITY_MISSING),
        )

    def test_keyless_entry_cli_budget_and_report_scanner_guards(self) -> None:
        parser = self.ke._build_parser()
        # Reject --launch-model without --vm-writer, empty, padded, or control chars.
        bad_argvs = (
            ["acquire", "--launch-model", GROUP_HANDLE],
            ["acquire", "--vm-writer", "--launch-model", ""],
            ["acquire", "--vm-writer", "--launch-model", f" {GROUP_HANDLE} "],
            ["acquire", "--vm-writer", "--launch-model", f"{GROUP_HANDLE}\n"],
            ["acquire", "--vm-writer", "--launch-model", "group/pool deepseek"],
        )
        for argv in bad_argvs:
            with self.subTest(argv=argv):
                parsed = parser.parse_args(argv)
                with patch("sys.stdout"):
                    budget, extra, rc = self.ke._compute_operation_budget(parsed)
                self.assertEqual((budget, extra, rc), (None, None, 2))

        # Valid --vm-writer --launch-model passes budget validation.
        ok_parsed = parser.parse_args([
            "acquire", "--vm-writer", "--expected-model", DS_MODEL,
            "--expected-family", "deepseek", "--launch-model", GROUP_HANDLE,
        ])
        budget, _extra, rc = self.ke._compute_operation_budget(ok_parsed)
        self.assertIsNotNone(budget)
        self.assertIsNone(rc)

        # _scan_writer_return validates observed_result_usage_models shape and scans for leaked keys.
        key_ba = bytearray(_synth_key())
        matcher = vm_keyscan._KeyMatcher(key_ba)
        try:
            base_res = {"status": "exited", "exit_code": 0, "stderr": ""}
            base_rep = {"writer_status_read": True, "key_hit": False, "output_b64": ["", ""], "patch_b64": ""}
            for bad_field, expected_err in (
                ("not-a-list", "vm_writer_scan_unconfirmed"),
                (["a"] * 17, "vm_writer_scan_unconfirmed"),
                ([123], "vm_writer_scan_unconfirmed"),
                ([_synth_key().decode("ascii")], "vm_writer_key_hit_rotate_key"),
            ):
                with self.subTest(bad_field=bad_field):
                    tree, err = self.ke._scan_writer_return(
                        str(self.root),
                        base_res,
                        {**base_rep, "observed_result_usage_models": bad_field},
                        key_ba,
                        deadline=1e12,
                        matcher=matcher,
                    )
                    self.assertIsNone(tree)
                    self.assertEqual(err, expected_err)
        finally:
            matcher.close()


class DeepSeekDoctorAndLaneValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="workro-s2b-doc-")
        self.root = Path(os.path.realpath(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_doctor_paid_config_allows_deepseek_gateway_group_and_rejects_others(self) -> None:
        cfg_dir = self.root / "cfg"
        cfg_dir.mkdir()
        routing = _clean_routing()
        lanes = _live_local_lanes()
        lanes["lanes"].append(_deepseek_vm_lane(status="entry_present_unprobed"))
        findings = doctor._check_paid_config(routing, lanes, config_dir=cfg_dir)
        self.assertEqual(findings, [])

        # Committed config/lanes.json passes _check_paid_config cleanly.
        example_lanes = json.loads((REPO_ROOT / "config" / "lanes.json").read_text(encoding="utf-8"))
        self.assertEqual(doctor._check_paid_config(routing, example_lanes, config_dir=cfg_dir), [])

        # Non-deepseek or non-gateway group launch_model must still fail with lane_launch_model_invalid.
        for label, bad_lane in (
            ("non_deepseek_account_lane", _deepseek_vm_lane(id="codex-bad", agent="codex", account_lane="codex", key="gateway")),
            ("direct_key", _deepseek_vm_lane(key="direct")),
            ("oauth_key", _deepseek_vm_lane(key="oauth")),
            ("none_key", _deepseek_vm_lane(key="none")),
            ("invalid_group_fast", _deepseek_vm_lane(launch_model="group/pool-fast")),
            ("padded_group", _deepseek_vm_lane(launch_model=f" {GROUP_HANDLE} ")),
        ):
            with self.subTest(case=label):
                bad_doc = copy.deepcopy(_live_local_lanes())
                bad_doc["lanes"].append(bad_lane)
                res = doctor._check_paid_config(routing, bad_doc, config_dir=cfg_dir)
                self.assertEqual([f["check"] for f in res], ["lane_launch_model_invalid"])

    def test_vm_agent_lane_placement_and_event_agent_guards(self) -> None:
        self.assertTrue(exec_local_validate._is_valid_vm_agent_lane("vm", "deepseek-vm", "vm_free"))
        self.assertTrue(exec_local_validate._is_valid_vm_agent_lane("vm", "instabox-vm", "vm_free"))
        self.assertTrue(exec_local_validate._is_valid_vm_agent_lane("vm", "instabox-vm", "vm_pro"))

        # Negative (4): wrong placement, unknown lane, and unhashable list types return False without TypeError.
        for agent, lane_id, placement in (
            ("vm", "deepseek-vm", "vm_pro"),
            ("vm", "deepseek-vm", "local"),
            ("vm", "other-vm", "vm_free"),
            ("codex", "deepseek-vm", "vm_free"),
            ("vm", ["deepseek-vm"], "vm_free"),
            ("vm", "deepseek-vm", ["vm_free"]),
            ("vm", None, "vm_free"),
            ("vm", "deepseek-vm", None),
        ):
            with self.subTest(agent=agent, lane_id=lane_id, placement=placement):
                self.assertFalse(exec_local_validate._is_valid_vm_agent_lane(agent, lane_id, placement))

        for bad_pl in ("vm_pro", "local"):
            with self.assertRaises(exec_local.ExecLocalError) as cm:
                exec_local_validate._parse_lanes_config_doc({"lanes": [_deepseek_vm_lane(placement=bad_pl)]})
            self.assertEqual(cm.exception.code, "invalid_lanes_config")

        # Event agent guard: deepseek-vm forbids vm_pro/local and codex; instabox-vm OpenAI forbids grok.
        self.assertTrue(exec_local_validate._is_valid_vm_event_agent(
            "deepseek-vm", "vm_free", "vm", "deepseek",
            submitted_agent="vm", submitted_family="deepseek", is_receipt=True,
        ))
        for label, kwargs in (
            ("ds_vm_pro", dict(lane_id="deepseek-vm", placement="vm_pro", ev_agent="vm", ev_family="deepseek")),
            ("ds_local", dict(lane_id="deepseek-vm", placement="local", ev_agent="vm", ev_family="deepseek")),
            ("ds_codex_receipt", dict(lane_id="deepseek-vm", placement="vm_free", ev_agent="codex", ev_family="deepseek", is_receipt=True)),
            ("ds_codex_release", dict(lane_id="deepseek-vm", placement="vm_free", ev_agent="codex", ev_family="deepseek", is_receipt=False)),
            ("instabox_openai_grok", dict(lane_id="instabox-vm", placement="vm_free", ev_agent="grok", ev_family="openai", submitted_agent="vm", submitted_family="openai", is_receipt=True)),
            ("instabox_openai_wrong_family", dict(lane_id="instabox-vm", placement="vm_free", ev_agent="codex", ev_family="xai", submitted_agent="vm", submitted_family="openai", is_receipt=True)),
            ("other_vm", dict(lane_id="other-vm", placement="vm_free", ev_agent="vm", ev_family="deepseek")),
            ("list_lane_id", dict(lane_id=["deepseek-vm"], placement="vm_free", ev_agent="vm", ev_family="deepseek")),
            ("list_placement", dict(lane_id="deepseek-vm", placement=["vm_free"], ev_agent="vm", ev_family="deepseek")),
        ):
            with self.subTest(case=label):
                self.assertFalse(exec_local_validate._is_valid_vm_event_agent(**kwargs))

    def test_instabox_openai_vm_submit_codex_failed_receipt_vm_release_settles(self) -> None:
        # Positive (2): remote_dispatch.py:2105-2110,2128-2131 emits submit=vm, failed receipt=codex, worker_release=vm.
        state_dir = str(self.root / "state-instabox")
        ledger = Ledger(state_dir)
        rec = exec_local.DispatchRecord(
            node_id="impl-o1",
            task_id="task-o1",
            attempt_id=1,
            lane="instabox-vm",
            agent="vm",
            model="gpt-5.4",
            effort="high",
            account_handle="acct-o1",
            target_repo_key="acme/app",
            base_sha="a" * 40,
            owned_files=("src/app.py",),
            spec_text="Synthetic spec.",
            node_type="implement",
            family="openai",
            fence=1,
        )
        sample_ref = "task-o1-a1-f1"
        sub, sub_row = remote_dispatch._submit_row(
            rec, VM_FREE, NOW, sample_ref=sample_ref, branch="workro/task-o1",
            binding="vm_writer:vm_free", before_load=None,
        )
        fail_rows = remote_dispatch._failed_terminal_rows(
            sub, VM_FREE, NOW + 1.0, "vm_writer_failed",
            sample_ref=sample_ref, branch="workro/task-o1", exit_code=1,
            worker_release_reason="vm_released",
        )
        rows = [sub_row] + fail_rows
        for ev in rows:
            self.assertEqual(validate_event(ev), ev)
        self.assertEqual(sub_row["agent"], "vm")
        failed_rec_ev = next(e for e in fail_rows if e["type"] == "receipt")
        rel_ev = next(e for e in fail_rows if e["type"] == "worker_release")
        self.assertEqual((failed_rec_ev["agent"], rel_ev["agent"]), ("codex", "vm"))

        ledger.append_many(rows)
        events = ledger.read_events()
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 0)
        self.assertEqual(workro_dispatch._resolve_inflight_entries(events)[0], [])

        attempt2 = exec_local.DispatchRecord(**{**rec.__dict__, "attempt_id": 2})
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger, attempt2))

    def test_validate_dispatch_deepseek_launch_model_enforcement(self) -> None:
        cfg_dir = self.root / "cfg-val"
        cfg_dir.mkdir()
        (cfg_dir / "routing.json").write_text(json.dumps(_deepseek_routing()), encoding="utf-8")
        (cfg_dir / "lanes.json").write_text(json.dumps({"lanes": [_deepseek_vm_lane()]}), encoding="utf-8")
        base_rec = {
            "node_id": "impl-ds-1",
            "task_id": "task-ds-1",
            "attempt_id": 1,
            "lane": "deepseek-vm",
            "agent": "vm",
            "model": DS_MODEL,
            "effort": "high",
            "account_handle": DS_ACCOUNT,
            "target_repo_key": "acme/app",
            "base_sha": "a" * 40,
            "owned_files": ["src/app.py"],
            "spec_text": "Synthetic spec.",
            "node_type": "implement",
            "family": "deepseek",
            "launch_model": GROUP_HANDLE,
        }
        allowed = {"vm": (DS_MODEL, "deepseek-v4.1-flash-1017")}
        ok_rec = exec_local.validate_dispatch(
            base_rec, allowed_models_by_agent=allowed, config_dir=cfg_dir, target_placement=VM_FREE,
        )
        self.assertEqual(ok_rec.launch_model, GROUP_HANDLE)

        for label, mut in (
            ("missing_launch_model", {"launch_model": None}),
            ("bare_launch_model", {"launch_model": DS_MODEL}),
            ("other_group", {"launch_model": "group/pool-other"}),
            ("old_1017_model", {"model": "deepseek-v4.1-flash-1017"}),
            ("old_1017_group", {"launch_model": "group/pool-deepseek-1017"}),
        ):
            with self.subTest(case=label):
                bad = dict(base_rec)
                if mut.get("launch_model") is None and "launch_model" in mut:
                    bad.pop("launch_model", None)
                else:
                    bad.update(mut)
                with self.assertRaises(exec_local.ExecLocalError) as cm:
                    exec_local.validate_dispatch(
                        bad, allowed_models_by_agent=allowed, config_dir=cfg_dir, target_placement=VM_FREE,
                    )
                self.assertEqual(cm.exception.code, "invalid_launch_model")

        # Lane with key="direct" must fail closed.
        (cfg_dir / "lanes.json").write_text(
            json.dumps({"lanes": [_deepseek_vm_lane(key="direct")]}), encoding="utf-8",
        )
        with self.assertRaises(exec_local.ExecLocalError) as cm_dir:
            exec_local.validate_dispatch(
                base_rec, allowed_models_by_agent=allowed, config_dir=cfg_dir, target_placement=VM_FREE,
            )
        self.assertEqual(cm_dir.exception.code, "invalid_launch_model")

    def test_validate_dispatch_vm_lane_agent_rules(self) -> None:
        cfg_dir = self.root / "cfg-vm-agent"
        cfg_dir.mkdir()
        (cfg_dir / "routing.json").write_text(json.dumps(_deepseek_routing()), encoding="utf-8")
        (cfg_dir / "lanes.json").write_text(json.dumps({"lanes": [_deepseek_vm_lane()]}), encoding="utf-8")
        allowed = {"vm": (DS_MODEL, "gpt-5.4"), "codex": ("gpt-5.4", DS_MODEL), "grok": (DS_MODEL,)}

        for placement in (VM_FREE, "vm_pro"):
            with self.subTest(lane="instabox-vm", placement=placement):
                rec = exec_local.validate_dispatch(
                    {
                        "node_id": "impl-ib-1",
                        "task_id": "task-ib-1",
                        "attempt_id": 1,
                        "lane": "instabox-vm",
                        "agent": "codex",
                        "model": "gpt-5.4",
                        "effort": "high",
                        "account_handle": "acct-o1",
                        "target_repo_key": "acme/app",
                        "base_sha": "a" * 40,
                        "owned_files": ["src/app.py"],
                        "spec_text": "Synthetic spec.",
                        "node_type": "implement",
                        "family": "openai",
                    },
                    allowed_models_by_agent=allowed,
                    config_dir=cfg_dir,
                    target_placement=placement,
                )
                self.assertEqual((rec.lane, rec.agent, rec.model), ("instabox-vm", "codex", "gpt-5.4"))

        for bad_agent in ("codex", "grok"):
            with self.subTest(lane="deepseek-vm", agent=bad_agent):
                with self.assertRaises(exec_local.ExecLocalError) as cm:
                    exec_local.validate_dispatch(
                        {
                            "node_id": "impl-ds-bad",
                            "task_id": "task-ds-bad",
                            "attempt_id": 1,
                            "lane": "deepseek-vm",
                            "agent": bad_agent,
                            "model": DS_MODEL,
                            "effort": "high",
                            "account_handle": DS_ACCOUNT,
                            "target_repo_key": "acme/app",
                            "base_sha": "a" * 40,
                            "owned_files": ["src/app.py"],
                            "spec_text": "Synthetic spec.",
                            "node_type": "implement",
                            "family": "deepseek",
                            "launch_model": GROUP_HANDLE,
                        },
                        allowed_models_by_agent=allowed,
                        config_dir=cfg_dir,
                        target_placement=VM_FREE,
                    )
                self.assertEqual(cm.exception.code, "invalid_agent")


class DeepSeekVMFreeEndToEndAndConcurrencyTests(CliFlowMixin, unittest.TestCase):
    REPO = "acme/app"

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.state = os.path.realpath(self.state)
        self.config_dir = Path(os.path.realpath(self.config_dir))
        self.repo_dir = Path(os.path.realpath(self.repo_dir))
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare)], check=True)
        self.entry_dir = self.root / "fake-entry"
        self.entry_dir.mkdir(mode=0o700)
        self.entry = self.entry_dir / "vm-entry"
        self.entry.write_text(_FAKE_STAGE2B_ENTRY.format(python=sys.executable), encoding="utf-8")
        self.entry.chmod(0o700)
        self.provider_cmd = self.entry_dir / "fake-provider"
        self.provider_cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.provider_cmd.chmod(0o700)

        self._write_base_configs()
        (self.repo_dir / "src" / "other.py").write_text("def other():\n    return 1\n", encoding="utf-8")
        self.git(str(self.repo_dir), "add", "src/other.py")
        self.git(str(self.repo_dir), "commit", "--no-gpg-sign", "-m", "add other.py")
        self.base_sha = self.git(str(self.repo_dir), "rev-parse", "HEAD")
        subprocess.run(["git", "-C", str(self.repo_dir), "push", "-q", str(self.bare), "HEAD:main"], check=True)

    def _write_base_configs(
        self,
        *,
        routing: dict | None = None,
        lanes: dict | None = None,
        limits: dict | None = None,
        allowed_models: tuple[str, ...] = ("claude-fable-5-2", GROUP_HANDLE),
    ) -> None:
        local_exec = {
            "repos": {self.REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        lanes_doc = lanes if lanes is not None else {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                _deepseek_vm_lane(),
                {
                    "id": "codex-local",
                    "agent": "codex",
                    "account_lane": "codex",
                    "placement": "local",
                    "priority": 1,
                    "key": "gateway",
                    "status": "live",
                    "entry": "orca orchestration worker-start",
                    "submit_point": "dispatch accepted",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                },
            ],
        }
        limits_doc = limits if limits is not None else {
            "freshness_s": {"value": 600, "source": "fixture"},
            "local_workers": {"value": [2, 3], "source": "fixture"},
            "external_procs": {"value": 12, "source": "fixture"},
            "plane_caps": {"value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3}, "source": "fixture"},
            "max_inflight_dispatches": 4,
            "max_inflight_dispatches_by_placement": {"vm_free": 1, "vm_pro": 2},
            "max_inflight_dispatches_by_lane": {"deepseek-vm": 1},
        }
        self.write_operator_configs(
            routing=(routing if routing is not None else _deepseek_routing()),
            lanes=lanes_doc,
            limits=limits_doc,
            local_exec=local_exec,
        )
        write_synthetic_repo_policy(
            self.config_dir,
            self.REPO,
            entry={"local_only": False, "repo_class": "normal"},
        )
        (self.config_dir / "config.json").write_text(
            json.dumps({"vm_lease_entry": str(self.entry), "vm_provider_cmd": str(self.provider_cmd)}),
            encoding="utf-8",
        )
        _write_writer_cfg(self.config_dir, allowed_models=allowed_models)

    def _set_scenario(self, doc: dict) -> None:
        (self.entry_dir / "scenario.json").write_text(json.dumps(doc), encoding="utf-8")

    def _calls(self) -> list[dict]:
        p = self.entry_dir / "calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _reset_calls_and_refs(self) -> None:
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        refs = subprocess.check_output(
            ["git", "-C", str(self.bare), "for-each-ref", "--format=%(refname)", "refs/heads/workro"],
            text=True,
        ).split()
        for ref in refs:
            subprocess.run(["git", "-C", str(self.bare), "update-ref", "-d", ref], check=True)

    def _seed_claimed_and_routed(
        self,
        ledger: Ledger,
        *,
        node_id: str = "impl-1",
        task_id: str = "task-ds",
        attempt: int = 1,
        fence: int = 1,
        lane: str = "deepseek-vm",
        placement: str = VM_FREE,
        agent: str = "vm",
        model: str = DS_MODEL,
        family: str = "deepseek",
        effort: str = "high",
        account: str = DS_ACCOUNT,
        group: str | None = "deepseek-free",
        paid: bool | None = False,
        launch_model: str | None = GROUP_HANDLE,
        owned_files: list[str] | None = None,
    ) -> Path:
        spec_file = self.root / f"{node_id}-spec.md"
        spec_file.write_text("Bounded synthetic spec: make answer() return 42.\n", encoding="utf-8")
        handover = {
            "item_ref": node_id,
            "repo": self.REPO,
            "acceptance": list(VERIFY_CMDS),
            "data_level": "normal",
            "risk_tier": "normal",
            "handed_at": "2026-12-29T00:00:00Z",
            "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"},
            "base_sha": self.base_sha,
            "owned_files": list(owned_files if owned_files is not None else ["src/app.py"]),
        }
        ho_file = self.root / f"{node_id}-handover.json"
        ho_file.write_text(json.dumps(handover), encoding="utf-8")
        prev_state = self.state
        self.state = ledger.state_dir
        try:
            self.assertEqual(self.invoke("intake-handover", str(ho_file))[0], 0)
            self.assertEqual(self.invoke("plan", node_id)[0], 0)
            with patch.dict(os.environ, {"WORKRO_NEXT_NODE": node_id}):
                code, rows, err = self.invoke("next")
            self.assertEqual(code, 0, (rows, err))
            claim = rows[0]
        finally:
            self.state = prev_state

        route_ev: dict = {
            "type": "route",
            "node": node_id,
            "graph": claim.get("graph", node_id),
            "feature": claim.get("feature", node_id),
            "attempt": claim["attempt"],
            "fence": claim["fence"],
            "lane": lane,
            "placement": placement,
            "agent": agent,
            "model": model,
            "effort": effort,
            "account": account,
            "family": family,
            "timestamp": NOW,
        }
        if group is not None:
            route_ev["group"] = group
        if paid is not None:
            route_ev["paid"] = paid
        if launch_model is not None:
            route_ev["launch_model"] = launch_model
        self.assertEqual(validate_event(route_ev), route_ev)
        ledger.append(route_ev)
        return spec_file

    def _run_dispatch(self, ledger: Ledger, node_id: str, spec_file: Path):
        env = {
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            "WORKRO_STATE_DIR": str(ledger.state_dir),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
        }
        with patch.dict(os.environ, env):
            return workro_dispatch.dispatch_node(
                ledger=ledger,
                node_id=node_id,
                spec_file=str(spec_file),
                find_node_context=workro_cli._find_node_context,
                handover_record_loader=workro_cli._handover_record,
                now=NOW + 1.0,
            )

    def test_dispatch_node_vm_free_deepseek_e2e_completion_failure_and_attempt2_retry(self) -> None:
        # Positive (1): Full dispatch_node -> target_placement="vm_free" -> 4-way binding ->
        # --launch-model group/pool-deepseek-free -> CLI --model group/pool-deepseek-free ->
        # normalized ("deepseek-v4.1-flash-sg", "deepseek") -> commit push -> settled to 0.
        ledger = Ledger(str(self.root / "state-e2e-ok"))
        spec_file = self._seed_claimed_and_routed(ledger, node_id="impl-1", task_id="task-ds-ok", attempt=1, fence=1)
        self._set_scenario({
            "acquire": {"rc": 0, "out": {"status": "leased", "handle": "vm-ds-1"}},
            "run": {
                "rc": 0,
                "stage_patch": SYNTH_PATCH,
                "proof_extra": {"actual_model": DS_MODEL, "actual_family": "deepseek"},
                "out": {"status": "exited", "exit_code": 0, "actual_model": DS_MODEL, "actual_family": "deepseek"},
            },
            "release": {"rc": 0, "out": {"status": "released"}},
        })
        code, doc = self._run_dispatch(ledger, "impl-1", spec_file)
        self.assertEqual((code, doc["dispatched"], doc["status"]), (0, True, "completed"), doc)

        calls = self._calls()
        self.assertEqual([c["argv"][0] for c in calls], ["acquire", "run", "release"])
        for idx in (0, 1):
            argv = calls[idx]["argv"]
            self.assertEqual(argv[argv.index("--launch-model") + 1], GROUP_HANDLE)
            self.assertEqual(argv[argv.index("--expected-model") + 1], DS_MODEL)
            self.assertEqual(argv[argv.index("--expected-family") + 1], "deepseek")

        cfg_resolved = load_vm_writer_config(
            self.config_dir,
            expected_model=DS_MODEL,
            expected_family="deepseek",
            require_expected=True,
            launch_model=GROUP_HANDLE,
            expected_launch_group=GROUP_HANDLE,
        )
        cli_argv = build_vm_writer_launch_argv("/usr/local/bin/claude", cfg_resolved, "40", json_output=True)
        self.assertEqual(cli_argv[cli_argv.index("--model") + 1], GROUP_HANDLE)

        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 0)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 0)
        pushed = subprocess.check_output(
            ["git", "-C", str(self.bare), "for-each-ref", "--format=%(refname)", "refs/heads/workro"],
            text=True,
        ).strip()
        self.assertIn("refs/heads/workro/", pushed)

        # Failure + confirmed worker_release settles to 0 and attempt-2 retry succeeds.
        self._reset_calls_and_refs()
        ledger_f = Ledger(str(self.root / "state-e2e-fail"))
        spec_f = self._seed_claimed_and_routed(ledger_f, node_id="impl-1", task_id="task-ds-fail", attempt=1, fence=1)
        self._set_scenario({
            "acquire": {"rc": 0, "out": {"status": "leased", "handle": "vm-ds-f1"}},
            "run": {"rc": 4, "out": {"status": "exited", "exit_code": 1, "error": "vm_writer_failed"}},
            "release": {"rc": 0, "out": {"status": "released"}},
        })
        code_f, doc_f = self._run_dispatch(ledger_f, "impl-1", spec_f)
        self.assertEqual((code_f, doc_f["status"]), (1, "failed"), doc_f)
        ev_f = ledger_f.read_events()
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_f), 0)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(ev_f), 0)

        # Attempt-2 retry after failure + confirmed release settles cleanly.
        self._reset_calls_and_refs()
        attempt2_rec = exec_local.DispatchRecord(
            node_id="impl-1",
            task_id="impl-1",
            attempt_id=2,
            lane="deepseek-vm",
            agent="vm",
            model=DS_MODEL,
            effort="high",
            account_handle=DS_ACCOUNT,
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: make answer() return 42.",
            node_type="implement",
            family="deepseek",
            fence=2,
            launch_model=GROUP_HANDLE,
            rules_digest=rule_bundle.rules_digest(self.repo_dir),
        )
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger_f, attempt2_rec))
        self._set_scenario({
            "acquire": {"rc": 0, "out": {"status": "leased", "handle": "vm-ds-f2"}},
            "run": {
                "rc": 0,
                "stage_patch": SYNTH_PATCH,
                "proof_extra": {"actual_model": DS_MODEL, "actual_family": "deepseek"},
                "out": {"status": "exited", "exit_code": 0, "actual_model": DS_MODEL, "actual_family": "deepseek"},
            },
            "release": {"rc": 0, "out": {"status": "released"}},
        })
        env = {
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            "WORKRO_STATE_DIR": str(ledger_f.state_dir),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
        }
        with patch.dict(os.environ, env):
            res_r = remote_dispatch.execute_remote(
                attempt2_rec,
                placement=VM_FREE,
                ledger=ledger_f,
                config_dir=self.config_dir,
                handover={"node": "impl-1", "data_level": "normal", "acceptance": list(VERIFY_CMDS)},
                now=NOW + 5.0,
            )
        self.assertEqual((res_r.status, res_r.submitted, res_r.reason), ("completed", True, None), res_r)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_f), 0)
        self.assertEqual(workro_dispatch.count_inflight_dispatches(ledger_f.read_events()), 0)

        # Freed cap=1 slot also permits dispatch_node for a second node on deepseek-vm.
        self._reset_calls_and_refs()
        other_patch = (
            "diff --git a/src/other.py b/src/other.py\n"
            "--- a/src/other.py\n"
            "+++ b/src/other.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def other():\n"
            "-    return 1\n"
            "+    return 2\n"
        )
        self._set_scenario({
            "acquire": {"rc": 0, "out": {"status": "leased", "handle": "vm-ds-f3"}},
            "run": {
                "rc": 0,
                "stage_patch": other_patch,
                "proof_extra": {"actual_model": DS_MODEL, "actual_family": "deepseek"},
                "out": {"status": "exited", "exit_code": 0, "actual_model": DS_MODEL, "actual_family": "deepseek"},
            },
            "release": {"rc": 0, "out": {"status": "released"}},
        })
        spec2 = self._seed_claimed_and_routed(
            ledger_f, node_id="impl-2", task_id="task-ds-2", attempt=1, fence=1, owned_files=["src/other.py"],
        )
        code_2, doc_2 = self._run_dispatch(ledger_f, "impl-2", spec2)
        self.assertEqual((code_2, doc_2.get("dispatched"), doc_2.get("status")), (0, True, "completed"), doc_2)
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_f), 0)

    def test_dispatch_node_four_way_binding_and_guard_regressions(self) -> None:
        # Negative (3): four-way binding & allowlist rejections.
        cases = (
            ("other_group_handle", dict(launch_model="group/pool-other"), None, None, None),
            ("lane_key_direct", {}, None, {"lanes": [_deepseek_vm_lane(key="direct")]}, None),
            ("lane_key_oauth", {}, None, {"lanes": [_deepseek_vm_lane(key="oauth")]}, None),
            ("paid_true", dict(paid=True), None, None, None),
            ("paid_none", dict(paid=None), None, None, None),
            ("account_not_in_group_members", dict(account="acct-rogue"), None, None, None),
            (
                "account_in_paid_accounts",
                {},
                _deepseek_routing(paid_accounts={"deepseek-free": [DS_ACCOUNT]}),
                None,
                None,
            ),
            (
                "old_1017_model",
                dict(model="deepseek-v4.1-flash-1017"),
                _deepseek_routing(
                    ratings=[{
                        "id": "impl-ds-1017", "source": "owner line", "task_type": "implement",
                        "agent": "vm", "family": "deepseek", "group": "deepseek-free",
                        "model": "deepseek-v4.1-flash-1017", "effort": "high",
                        "launch_model": GROUP_HANDLE, "priority": 0,
                    }]
                ),
                None,
                None,
            ),
            (
                "models_missing_group_no_fallback",
                {},
                None,
                None,
                ("claude-fable-5-2", DS_MODEL, f"deepseek/{DS_MODEL}"),
            ),
        )
        for idx, (label, route_kw, routing_ovr, lanes_ovr, allow_ovr) in enumerate(cases, start=1):
            with self.subTest(case=label):
                self._reset_calls_and_refs()
                self._write_base_configs(
                    routing=routing_ovr,
                    lanes=(
                        {"stages": [{"name": "build", "placement_constraint": "any"}], **lanes_ovr}
                        if lanes_ovr is not None
                        else None
                    ),
                    allowed_models=(allow_ovr if allow_ovr is not None else ("claude-fable-5-2", GROUP_HANDLE)),
                )
                ledger = Ledger(str(self.root / f"state-neg-{idx}"))
                spec_file = self._seed_claimed_and_routed(ledger, node_id=f"impl-neg-{idx}", **route_kw)
                code, doc = self._run_dispatch(ledger, f"impl-neg-{idx}", spec_file)
                self.assertEqual((code, doc["dispatched"]), (1, False), (label, doc))
                if label == "models_missing_group_no_fallback":
                    self.assertEqual(doc["reason"], VM_WRITER_MODEL_NOT_ALLOWED)
                self.assertEqual(self._calls(), [])
                self.assertEqual(
                    subprocess.check_output(
                        ["git", "-C", str(self.bare), "for-each-ref", "refs/heads/workro"], text=True,
                    ),
                    "",
                )

        # Negative (6): Host pre-push verify_vm_writer_identity refuses mismatched served model and never pushes.
        self._reset_calls_and_refs()
        self._write_base_configs()
        self._set_scenario({
            "acquire": {"rc": 0, "out": {"status": "leased", "handle": "vm-ds-badid"}},
            "run": {
                "rc": 0,
                "stage_patch": SYNTH_PATCH,
                "proof_extra": {"actual_model": "gpt-6.3-astra", "actual_family": "openai"},
                "out": {"status": "exited", "exit_code": 0, "actual_model": "gpt-6.3-astra", "actual_family": "openai"},
            },
            "release": {"rc": 0, "out": {"status": "released"}},
        })
        ledger_id = Ledger(str(self.root / "state-badid"))
        spec_id = self._seed_claimed_and_routed(ledger_id, node_id="impl-badid")
        code_id, doc_id = self._run_dispatch(ledger_id, "impl-badid", spec_id)
        self.assertEqual((code_id, doc_id["status"], doc_id["reason"]), (1, "failed", VM_WRITER_IDENTITY_MISMATCH), doc_id)
        self.assertEqual(
            subprocess.check_output(["git", "-C", str(self.bare), "for-each-ref", "refs/heads/workro"], text=True),
            "",
        )

        # Negative (6): vm_unsuitable_verify_env still blocks heavy verify commands.
        suit = vm_adapter.check_vm_suitability({"type": "implement", "verify_commands": ["pytest -q"], "data_level": "normal"})
        self.assertFalse(suit.suitable)
        self.assertEqual(suit.reason, "vm_unsuitable_verify_env")

        # Negative (6): Codex gateway 3-segment launch_model guard still rejects group/ handle.
        codex_routing = _deepseek_routing()
        codex_routing["ratings"][1]["launch_model"] = "group/audit-b"
        self._write_base_configs(routing=codex_routing)
        ledger_cx = Ledger(str(self.root / "state-cx"))
        spec_cx = self._seed_claimed_and_routed(
            ledger_cx,
            node_id="impl-cx",
            lane="codex-local",
            placement="local",
            agent="codex",
            model="gpt-5.4",
            family="openai",
            account="acct-o1",
            group="openai",
            paid=False,
            launch_model="group/audit-b",
        )
        code_cx, doc_cx = self._run_dispatch(ledger_cx, "impl-cx", spec_cx)
        self.assertEqual((code_cx, doc_cx["dispatched"], doc_cx["reason"]), (1, False, "launch_model_unqualified"), doc_cx)

    def test_non_paid_launch_error_codex_deepseek_gateway_lane_keeps_group_and_1214_binding(self) -> None:
        codex_lane = {
            "id": "deepseek-codex-gw", "agent": "codex", "account_lane": "deepseek", "placement": "local",
            "priority": 0, "key": "gateway", "launch_model": GROUP_HANDLE, "status": "live",
            "entry": "orca orchestration worker-start", "submit_point": "dispatch accepted",
            "reject_codes": [17], "probe": "fixture probe", "source": "fixture",
        }

        def check(model: str, launch_model: str):
            routing = _deepseek_routing(ratings=[{
                "id": "impl-ds-codex", "source": "owner line", "task_type": "implement",
                "agent": "codex", "family": "deepseek", "group": "deepseek-free",
                "model": model, "effort": "high", "launch_model": launch_model, "priority": 0,
            }])
            self._write_base_configs(
                routing=routing,
                lanes={"stages": [{"name": "build", "placement_constraint": "any"}], "lanes": [codex_lane]},
            )
            consumed = {
                "agent": "codex", "family": "deepseek", "model": model, "effort": "high",
                "lane": "deepseek-codex-gw", "placement": "local", "account": DS_ACCOUNT,
                "group": "deepseek-free", "paid": False, "launch_model": launch_model,
            }
            with patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir)}):
                return workro_dispatch._non_paid_launch_error(
                    routing["ratings"], consumed, "implement", "normal", routing=routing,
                )

        self.assertEqual(
            check("deepseek-v4.1-flash-1017", "gw-a/ds/deepseek-v4.1-flash-1017"), "launch_model_unqualified",
        )
        self.assertEqual(check(DS_MODEL, f"gw-a/ds/{DS_MODEL}"), "launch_model_unqualified")
        self.assertEqual(check(DS_MODEL, "group/pool-other"), "launch_model_unqualified")
        self.assertEqual(check("deepseek-v4.1-flash-1017", GROUP_HANDLE), "launch_model_unqualified")
        self.assertEqual(check(DS_MODEL, GROUP_HANDLE), "launch_model_unqualified")

    def test_inflight_cap_and_settlement_reject_cross_lane_placement_agent_spoofing(self) -> None:
        # Negative (5): dispatch.py:624-649,696,2018-2022 & exec_local_config settlement closure.
        self._write_base_configs()
        base_submit = {
            "type": "submit",
            "state": "submitted",
            "status": "submitted",
            "node": "impl-1",
            "graph": "task-cap",
            "feature": "task-cap",
            "node_type": "implement",
            "placement": VM_FREE,
            "lane": "deepseek-vm",
            "agent": "vm",
            "model": DS_MODEL,
            "effort": "high",
            "account": DS_ACCOUNT,
            "family": "deepseek",
            "attempt": 1,
            "fence": 1,
            "sample_ref": "task-cap-a1-f1",
            "repo": self.REPO,
            "sha": self.base_sha,
            "timestamp": NOW,
        }
        same_failed = {
            **base_submit,
            "type": "receipt",
            "state": "failed",
            "status": "failed",
            "exit_code": 1,
            "reason": "vm_writer_failed",
            "timestamp": NOW + 1.0,
        }
        base_release = {
            "type": "worker_release",
            "node": "impl-1",
            "graph": "task-cap",
            "feature": "task-cap",
            "placement": VM_FREE,
            "lane": "deepseek-vm",
            "agent": "vm",
            "family": "deepseek",
            "attempt": 1,
            "fence": 1,
            "sample_ref": "task-cap-a1-f1",
            "state": "released",
            "status": "released",
            "reason": "vm_released",
            "timestamp": NOW + 2.0,
        }

        tamper_cases = (
            (
                "cross_lane_instabox_completed_receipt",
                [
                    base_submit,
                    {
                        **base_submit,
                        "type": "receipt",
                        "state": "completed",
                        "status": "completed",
                        "exit_code": 0,
                        "reason": "ok",
                        "lane": "instabox-vm",
                        "timestamp": NOW + 1.0,
                    },
                ],
            ),
            (
                "same_failed_plus_cross_lane_instabox_release",
                [base_submit, same_failed, {**base_release, "lane": "instabox-vm"}],
            ),
            (
                "same_failed_plus_wrong_placement_vm_pro_release",
                [base_submit, same_failed, {**base_release, "placement": "vm_pro"}],
            ),
            (
                "same_failed_plus_wrong_agent_codex_release",
                [base_submit, same_failed, {**base_release, "agent": "codex"}],
            ),
            (
                "cross_lane_failed_receipt_plus_same_lane_release",
                [base_submit, {**same_failed, "lane": "instabox-vm"}, base_release],
            ),
        )

        attempt2_rec = exec_local.DispatchRecord(
            node_id="impl-1",
            task_id="task-cap",
            attempt_id=2,
            lane="deepseek-vm",
            agent="vm",
            model=DS_MODEL,
            effort="high",
            account_handle=DS_ACCOUNT,
            target_repo_key=self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Synthetic spec.",
            node_type="implement",
            family="deepseek",
            fence=2,
            launch_model=GROUP_HANDLE,
        )

        for idx, (label, tampered_events) in enumerate(tamper_cases, start=1):
            with self.subTest(case=label):
                self._reset_calls_and_refs()
                for ev in tampered_events:
                    self.assertEqual(validate_event(ev), ev, (label, ev))
                ledger = Ledger(str(self.root / f"state-cap-{idx}"))
                ledger.append_many(tampered_events)
                events = ledger.read_events()

                self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1, label)
                self.assertEqual(workro_dispatch.count_inflight_dispatches_by_lane(events).get("deepseek-vm"), 1, label)
                self.assertTrue(
                    workro_dispatch._inflight_cap_exceeded(
                        events, VM_FREE, 4, {"vm_free": 1}, "deepseek-vm", {"deepseek-vm": 1},
                    ),
                    label,
                )
                self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger), 1, label)
                self.assertEqual(
                    exec_local._check_ledger_dispatch_allowed(ledger, attempt2_rec),
                    "prior_attempt_pending_submit",
                    label,
                )

                # Real dispatch_node on a second node must be refused with workro_inflight_cap.
                spec2 = self._seed_claimed_and_routed(ledger, node_id="impl-2", task_id="task-cap-2", attempt=1, fence=1)
                code2, doc2 = self._run_dispatch(ledger, "impl-2", spec2)
                self.assertEqual((code2, doc2["dispatched"], doc2["reason"]), (1, False, "workro_inflight_cap"), (label, doc2))
                self.assertEqual(self._calls(), [], label)

    def test_operator_override_release_checks_resolved_lane_when_submit_omits_lane(self) -> None:
        route_ev = {
            "type": "route",
            "node": "impl-ov",
            "graph": "task-ov",
            "feature": "task-ov",
            "attempt": 1,
            "fence": 1,
            "placement": "local",
            "lane": "codex-local",
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": "acct-o1",
            "family": "openai",
            "timestamp": NOW,
        }
        submit_ev = {
            "type": "submit",
            "state": "submitted",
            "status": "submitted",
            "node": "impl-ov",
            "graph": "task-ov",
            "feature": "task-ov",
            "node_type": "implement",
            "placement": "local",
            "agent": "codex",
            "model": "gpt-5.4",
            "effort": "high",
            "account": "acct-o1",
            "family": "openai",
            "attempt": 1,
            "fence": 1,
            "sample_ref": "task-ov-a1-f1",
            "repo": self.REPO,
            "sha": self.base_sha,
            "timestamp": NOW + 0.5,
        }
        failed_ev = {
            **submit_ev,
            "type": "receipt",
            "state": "writer_unconfirmed",
            "status": "failed",
            "exit_code": 1,
            "reason": "worker_failed",
            "timestamp": NOW + 1.0,
        }
        base_override = {
            "type": "worker_release",
            "node": "impl-ov",
            "graph": "task-ov",
            "feature": "task-ov",
            "attempt": 1,
            "fence": 1,
            "sample_ref": "task-ov-a1-f1",
            "state": "operator_override",
            "status": "operator_override",
            "reason": "operator_verified_stopped",
            "timestamp": NOW + 2.0,
        }

        cases = (
            ("other_local_keeps_slot", {**base_override, "lane": "other-local"}, 1, True),
            ("codex_local_frees_slot", {**base_override, "lane": "codex-local"}, 0, False),
            ("no_lane_frees_slot", dict(base_override), 0, False),
        )
        for idx, (label, rel_ev, exp_count, exp_exceeded) in enumerate(cases, start=1):
            with self.subTest(case=label):
                rows = [route_ev, submit_ev, failed_ev, rel_ev]
                for ev in rows:
                    self.assertEqual(validate_event(ev), ev, (label, ev))
                ledger = Ledger(str(self.root / f"state-ov-{idx}"))
                ledger.append_many(rows)
                events = ledger.read_events()
                self.assertEqual(workro_dispatch.count_inflight_dispatches(events), exp_count, label)
                self.assertEqual(
                    workro_dispatch._inflight_cap_exceeded(
                        events, "local", 4, {"local": 1}, "codex-local", {"codex-local": 1},
                    ),
                    exp_exceeded,
                    label,
                )


if __name__ == "__main__":
    unittest.main()
