"""Card 2 tests: strict vm_free writer model and family identity verification.

100% synthetic fixtures only (acme/app, acme/local-app, synthetic model names,
throwaway git repos, local fake provider and fake CLI). Zero network calls,
zero real credentials, Python 3.9+ stdlib unittest with zero warnings.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests._helpers_remote_dispatch import ok_runner
from tests.cli_harness import CliFlowMixin, write_synthetic_repo_policy
from tests.synthetic_shapes import mail_address
from tests.test_keyless_entry import (
    SHIM_PATH,
    _default_provider_cfg,
    _read_provider_calls,
    _repo_env,
    _write_fake_provider,
)
from workro import exec_local, remote_dispatch, rule_bundle, vm_adapter, vm_writer_cmd
from workro.dispatch import count_inflight_dispatches
from workro.lane_contract import Attempt, Lease
from workro.ledger import Ledger, validate_event
from workro.vm_writer_cmd import (
    VM_WRITER_IDENTITY_MISMATCH,
    VM_WRITER_IDENTITY_MISSING,
    VM_WRITER_MODEL_NOT_ALLOWED,
    VMWriterConfig,
    build_vm_writer_launch_argv,
    extract_vm_writer_receipt_identity,
    load_vm_writer_config,
    normalize_vm_writer_family,
    normalize_vm_writer_model,
    resolve_vm_writer_model,
    resolve_vm_writer_observed_identity,
    verify_vm_writer_identity,
)

VM_FREE = "vm_free"
NOW = 1700000000.0
VERIFY = ["grep -q 'return 42' src/app.py"]
SYNTH_PATCH = (
    "diff --git a/src/app.py b/src/app.py\n"
    "--- a/src/app.py\n"
    "+++ b/src/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def answer():\n"
    "-    return 41\n"
    "+    return 42\n"
)


def _synthetic_key_bytes() -> bytes:
    """Deterministic 48-byte synthetic uppercase key that never trips leak_scan."""
    return bytes(65 + (i * 7) % 26 for i in range(48))


def _write_synthetic_writer_config(
    config_dir: Path,
    *,
    default_model: str = "claude-fable-5-2",
    allowed_models: tuple[str, ...] = ("claude-fable-5-2", "gpt-6.3-astra"),
    models_as_json: bool = False,
    prefix: str = "0123456789abcdef",
) -> Path:
    directory = Path(os.path.realpath(config_dir)) / "private"
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    key = directory / "writer_token"
    key.write_bytes(_synthetic_key_bytes() + b"\n")
    key.chmod(0o600)
    models_path = key.with_suffix(".models")
    if models_as_json:
        models_path.write_text(json.dumps(list(allowed_models)), encoding="utf-8")
    else:
        models_path.write_text("\n".join(allowed_models) + "\n", encoding="utf-8")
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


def _load_keyless_entry_module():
    spec = importlib.util.spec_from_file_location("workro_keyless_entry_card2_test", str(SHIM_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_FAKE_CLAUDE_CLI = r'''
import json, os, stat, sys
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("fixture version 1")
    sys.exit(0)

tools_dir = Path(__file__).parent
expected_key = bytes(65 + (i * 7) % 26 for i in range(48))
args = sys.argv[1:]
config = Path(os.environ["CLAUDE_CONFIG_DIR"])
work = Path.cwd()
prompt = sys.stdin.read()

obs = {
    "argv": args,
    "anthropic_keys": sorted(k for k in os.environ if k.startswith("ANTHROPIC_")),
    "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
    "key_matches": os.environb.get(b"ANTHROPIC_API_KEY") == expected_key,
    "config_dir_mode": stat.S_IMODE(config.stat().st_mode),
    "key_file_exists": (work.parent / "writer.key").exists(),
    "prompt_has_spec": "make answer() return 42" in prompt,
    "env_keys": sorted(os.environ.keys()),
}
(tools_dir / "cli_observed.json").write_text(json.dumps(obs), encoding="utf-8")

if (not obs["key_matches"]
        or obs["base_url"] != "https://[::1]/test"
        or obs["anthropic_keys"] != ["ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"]
        or obs["config_dir_mode"] != 0o700
        or obs["key_file_exists"]
        or not obs["prompt_has_spec"]):
    sys.exit(72)

app = Path("src/app.py")
app.write_text(app.read_text(encoding="utf-8").replace("return 41", "return 42"), encoding="utf-8")

behavior = json.loads((tools_dir / "cli_behavior.json").read_text(encoding="utf-8"))
if behavior.get("leak_key_in_model"):
    leaked = expected_key.decode("ascii")
    sys.stdout.write(json.dumps({"actual_model": leaked, "actual_family": "openai"}) + "\n")
    sys.exit(0)
if "stdout_text" in behavior:
    sys.stdout.write(behavior["stdout_text"])
sys.exit(int(behavior.get("exit_code", 0)))
'''


_FAKE_ADAPTER_ENTRY = """#!{python}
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


class VMWriterIdentityHelperTests(unittest.TestCase):
    """Direct unit tests for canonical normalization, pre-launch allowlist, and verification."""

    def test_normalize_model_and_family_and_provider_prefixes(self) -> None:
        self.assertEqual(normalize_vm_writer_model("gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertEqual(normalize_vm_writer_model("openai/gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertEqual(normalize_vm_writer_model("codex/gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertEqual(normalize_vm_writer_model("  OpenAI/GPT-6.3-Astra  "), "gpt-6.3-astra")
        self.assertEqual(normalize_vm_writer_model("anthropic/claude-fable-5-2"), "claude-fable-5-2")
        self.assertEqual(normalize_vm_writer_model("claude/claude-fable-5-2"), "claude-fable-5-2")
        self.assertEqual(normalize_vm_writer_model("claude-fable-5-2"), "claude-fable-5-2")
        self.assertEqual(normalize_vm_writer_model("xai/grok-7-nova"), "grok-7-nova")
        self.assertEqual(normalize_vm_writer_model("x-ai/grok-7-nova"), "grok-7-nova")
        self.assertEqual(normalize_vm_writer_model("grok/grok-7-nova"), "grok-7-nova")
        self.assertEqual(normalize_vm_writer_model("google/gemini-9-pulse"), "gemini-9-pulse")
        self.assertEqual(normalize_vm_writer_model("gemini/gemini-9-pulse"), "gemini-9-pulse")
        self.assertEqual(normalize_vm_writer_model("cursor/composer-2.5"), "composer-2.5")
        self.assertEqual(normalize_vm_writer_model("deepseek-v4.1-flash-sg"), "deepseek-v4.1-flash-sg")
        self.assertEqual(normalize_vm_writer_model("deepseek/deepseek-v4.1-flash-sg"), "deepseek-v4.1-flash-sg")
        self.assertEqual(normalize_vm_writer_model("grok-4.7-build"), "grok-4.7")
        self.assertEqual(normalize_vm_writer_model("grok/grok-4.7-build"), "grok-4.7")
        self.assertEqual(normalize_vm_writer_model("xai/grok-4.7-build"), "grok-4.7")
        self.assertEqual(normalize_vm_writer_model("x-ai/grok-4.7-build"), "grok-4.7")
        # Controlled alias applies only after vendor-prefix stripping, never for unknown gateways or non-aliased variants.
        self.assertEqual(normalize_vm_writer_model("provider-gw/grok-4.7-build"), "provider-gw/grok-4.7-build")
        self.assertEqual(normalize_vm_writer_model("grok-4.7-fast"), "grok-4.7-fast")
        self.assertEqual(normalize_vm_writer_model("grok-4.7-mini"), "grok-4.7-mini")
        self.assertEqual(normalize_vm_writer_model("grok-4.6"), "grok-4.6")

        for bad_model in (
            None,
            "",
            "   ",
            123,
            "auto",
            "fast",
            "default",
            "inherit",
            "openai/auto",
            "anthropic/gpt-6.3-astra",
            "openai/claude-fable-5-2",
            "codex/claude-fable-5-2",
            "claude/gpt-6.3-astra",
            "grok/gpt-6.3-astra",
            "gemini/gpt-6.3-astra",
            "cursor/gpt-6.3-astra",
            "deepseek/gpt-6.3-astra",
            "openai/deepseek-v4.1-flash-sg",
            "openai/grok-4.7-build",
            "openai//gpt-6.3-astra",
            "gpt-6.3\nastra",
            "gpt-6.3\x00astra",
            "gpt 6.3 astra",
        ):
            with self.subTest(bad_model=bad_model):
                self.assertIsNone(normalize_vm_writer_model(bad_model))

        for fam in ("openai", "ANTHROPIC", " Google ", "xai", "cursor", "deepseek"):
            with self.subTest(fam=fam):
                self.assertEqual(normalize_vm_writer_family(fam), fam.strip().lower())
        for bad_fam in (None, "", "   ", "unknown", "meta", "open\nai", "open\x00ai", 42):
            with self.subTest(bad_fam=bad_fam):
                self.assertIsNone(normalize_vm_writer_family(bad_fam))

    def test_verify_vm_writer_identity_match_missing_and_mismatch(self) -> None:
        # Exact and canonical provider-prefix matches succeed.
        match_cases = (
            ("gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("gpt-6.3-astra", "openai", "openai/gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("openai/gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("codex/gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("gpt-6.3-astra", "openai", "codex/gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("codex/gpt-6.3-astra", "openai", "openai/gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("claude-fable-5-2", "anthropic", "anthropic/claude-fable-5-2", "anthropic", "claude-fable-5-2", "anthropic"),
            ("anthropic/claude-fable-5-2", "anthropic", "claude-fable-5-2", "anthropic", "claude-fable-5-2", "anthropic"),
            ("grok-7-nova", "xai", "xai/grok-7-nova", "xai", "grok-7-nova", "xai"),
            ("grok-7-nova", "xai", "x-ai/grok-7-nova", "xai", "grok-7-nova", "xai"),
            ("x-ai/grok-7-nova", "xai", "grok-7-nova", "xai", "grok-7-nova", "xai"),
            ("gemini-9-pulse", "google", "google/gemini-9-pulse", "google", "gemini-9-pulse", "google"),
            ("google/gemini-9-pulse", "google", "gemini-9-pulse", "google", "gemini-9-pulse", "google"),
            ("grok-4.7", "xai", "grok-4.7-build", "xai", "grok-4.7", "xai"),
            ("grok-4.7", "xai", "grok/grok-4.7-build", "xai", "grok-4.7", "xai"),
            ("grok-4.7", "xai", "xai/grok-4.7-build", "xai", "grok-4.7", "xai"),
            ("deepseek-v4.1-flash-sg", "deepseek", "deepseek/deepseek-v4.1-flash-sg", "deepseek", "deepseek-v4.1-flash-sg", "deepseek"),
        )
        for em, ef, am, af, cm, cf in match_cases:
            with self.subTest(expected=(em, ef), actual=(am, af)):
                ok, reason, got_m, got_f = verify_vm_writer_identity(
                    expected_model=em,
                    expected_family=ef,
                    actual_model=am,
                    actual_family=af,
                )
                self.assertEqual((ok, reason, got_m, got_f), (True, None, cm, cf))

        # Missing/empty/unknown actual identity -> vm_writer_identity_missing.
        missing_cases = (
            (None, None),
            ("", "openai"),
            ("   ", "openai"),
            ("gpt-6.3-astra", None),
            ("gpt-6.3-astra", ""),
            ("gpt-6.3-astra", "   "),
            ("gpt-6.3-astra", "unknown_family"),
            ("unknown-model-99", "openai"),
            ("auto", "openai"),
            ("fast", "openai"),
        )
        for am, af in missing_cases:
            with self.subTest(missing=(am, af)):
                ok, reason, _, _ = verify_vm_writer_identity(
                    expected_model="gpt-6.3-astra",
                    expected_family="openai",
                    actual_model=am,
                    actual_family=af,
                )
                self.assertFalse(ok)
                self.assertEqual(reason, VM_WRITER_IDENTITY_MISSING)

        # Mismatched model or family -> vm_writer_identity_mismatch.
        mismatch_cases = (
            ("claude-fable-5-2", "anthropic"),
            ("anthropic/claude-fable-5-2", "anthropic"),
            ("codex/claude-fable-5-2", "openai"),
            ("gpt-6.2-sol", "openai"),
            ("openai/gpt-6.2-sol", "openai"),
            ("gpt-6.3-astra", "anthropic"),
            ("anthropic/gpt-6.3-astra", "openai"),
            ("provider-gw/gpt-6.3-astra", "openai"),
        )
        for am, af in mismatch_cases:
            with self.subTest(mismatch=(am, af)):
                ok, reason, _, _ = verify_vm_writer_identity(
                    expected_model="gpt-6.3-astra",
                    expected_family="openai",
                    actual_model=am,
                    actual_family=af,
                )
                self.assertFalse(ok)
                self.assertEqual(reason, VM_WRITER_IDENTITY_MISMATCH)

        # Controlled alias negative checks against expected_model="grok-4.7":
        # reject grok-4.7-fast, grok-4.7-mini, grok-4.6, wrong family, and unknown gateway prefix.
        for am, af in (
            ("grok-4.7-fast", "xai"),
            ("grok/grok-4.7-fast", "xai"),
            ("grok-4.7-mini", "xai"),
            ("grok/grok-4.7-mini", "xai"),
            ("grok-4.6", "xai"),
            ("grok/grok-4.6", "xai"),
            ("grok/grok-4.7-build", "openai"),
            ("openai/grok-4.7-build", "xai"),
            ("provider-gw/grok-4.7-build", "xai"),
        ):
            with self.subTest(grok_mismatch=(am, af)):
                ok, reason, _, _ = verify_vm_writer_identity(
                    expected_model="grok-4.7",
                    expected_family="xai",
                    actual_model=am,
                    actual_family=af,
                )
                self.assertFalse(ok)
                self.assertEqual(reason, VM_WRITER_IDENTITY_MISMATCH)

    def test_extract_and_resolve_receipt_identity(self) -> None:
        # Real stream-json assistant event with message.model + matching result.modelUsage succeeds.
        stream_ok = (
            json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "openai/gpt-6.3-astra"},
            }) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "modelUsage": {"gpt-6.3-astra": {"inputTokens": 42, "outputTokens": 12}},
            }) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(stream_ok)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), ("gpt-6.3-astra", "openai", None))

        # Assistant event identified by message.role=="assistant" without top-level type succeeds.
        models, fams = extract_vm_writer_receipt_identity(
            json.dumps({"message": {"role": "assistant", "model": "anthropic/claude-fable-5-2"}}) + "\n"
        )
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), ("claude-fable-5-2", "anthropic", None))

        ndjson = (
            json.dumps({"type": "system", "subtype": "init"}) + "\n"
            + json.dumps({"type": "assistant", "message": {"model": "openai/gpt-6.3-astra"}}) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(ndjson)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), ("gpt-6.3-astra", "openai", None))

        # Result-only modelUsage, top-level result.model, and top-level actual_model without an
        # assistant message.model MUST fail closed as missing (never pass).
        for no_assistant in (
            json.dumps({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "done",
                "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
            }) + "\n",
            json.dumps({"modelUsage": {"anthropic/claude-fable-5-2": {"inputTokens": 42}}}) + "\n",
            json.dumps({"type": "result", "model": "openai/gpt-6.3-astra"}) + "\n",
            json.dumps({"actual_model": "openai/gpt-6.3-astra", "actual_family": "openai"}) + "\n",
            json.dumps({"message": {"role": "user", "model": "gpt-6.3-astra"}}) + "\n",
            json.dumps({"type": "assistant", "message": {"role": "user", "model": "gpt-6.3-astra"}}) + "\n",
            json.dumps({"type": "result", "modelUsage": {"codex/gpt-6.3-astra": {"inputTokens": 7}}}, indent=2),
        ):
            with self.subTest(no_assistant=no_assistant):
                models, fams = extract_vm_writer_receipt_identity(no_assistant)
                self.assertEqual((models, fams), ((), ()))
                self.assertEqual(
                    resolve_vm_writer_observed_identity(models, fams),
                    (None, None, VM_WRITER_IDENTITY_MISSING),
                )

        # Real-CLI gateway substitution: assistant message.model returns claude-fable-5-2 while
        # result.modelUsage still echoes requested gpt-6.3-astra -> MUST fail closed as mismatch.
        sub_claude = (
            json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-fable-5-2"},
            }) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
            }) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(sub_claude)
        self.assertEqual(models, ("claude-fable-5-2", "gpt-6.3-astra"))
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Real-CLI gateway substitution: assistant message.model returns deepseek-v4.1-flash
        # (known canonical family deepseek) while result.modelUsage echoes gpt-6.3-astra -> mismatch.
        sub_deepseek = (
            json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "deepseek-v4.1-flash"},
            }) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
            }) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(sub_deepseek)
        self.assertEqual(models, ("deepseek-v4.1-flash", "gpt-6.3-astra"))
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Truly unknown family while result.modelUsage echoes requested -> missing.
        sub_unknown = (
            json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "mystery-v4.1-flash"},
            }) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
            }) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(sub_unknown)
        self.assertEqual(models, ("mystery-v4.1-flash", "gpt-6.3-astra"))
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISSING)

        # Controlled grok-4.7-build alias resolves to ("grok-4.7", "xai") only with assistant_model_seen.
        grok_alias_stream = (
            json.dumps({"type": "system", "subtype": "init", "model": "grok/grok-4.7-build"}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "model": "grok-4.7-build"},
            }) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "modelUsage": {"grok/grok-4.7-build": {"inputTokens": 10, "outputTokens": 5}},
            }) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(grok_alias_stream)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), ("grok-4.7", "xai", None))
        # Result-only grok/grok-4.7-build without assistant event still fails closed as missing.
        grok_result_only = json.dumps({
            "type": "result", "subtype": "success",
            "modelUsage": {"grok/grok-4.7-build": {"inputTokens": 10}},
        }) + "\n"
        models, fams = extract_vm_writer_receipt_identity(grok_result_only)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), (None, None, VM_WRITER_IDENTITY_MISSING))

        # Conflicting models in one run must still fail closed with mismatch.
        conflict = json.dumps(
            {"modelUsage": {"gpt-6.3-astra": {"inputTokens": 1}, "claude-fable-5-2": {"inputTokens": 1}}}
        )
        models, fams = extract_vm_writer_receipt_identity(conflict)
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Multiple assistant messages disagreeing on model fail closed with mismatch.
        multi_asst = (
            json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "gpt-6.3-astra"}}) + "\n"
            + json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "claude-fable-5-2"}}) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(multi_asst)
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Plain text / empty output has no model identity -> missing.
        models, fams = extract_vm_writer_receipt_identity("plain non-json output\n")
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), (None, None, VM_WRITER_IDENTITY_MISSING))

        # System/init-only events, diagnostic embedded JSON, and bare model dicts are NOT execution proof.
        for non_exec in (
            json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n",
            'Requested {"model":"gpt-6.3-astra"}\n',
            json.dumps({"model": "gpt-6.3-astra"}) + "\n",
            json.dumps({"type": "result", "modelUsage": {}}) + "\n",
        ):
            with self.subTest(non_exec=non_exec):
                models, fams = extract_vm_writer_receipt_identity(non_exec)
                self.assertEqual((models, fams), ((), ()))
                self.assertEqual(
                    resolve_vm_writer_observed_identity(models, fams),
                    (None, None, VM_WRITER_IDENTITY_MISSING),
                )

        # System/init line carrying a different model is ignored when real assistant execution follows.
        init_plus_exec = (
            json.dumps({"type": "system", "subtype": "init", "model": "claude-fable-5-2"}) + "\n"
            + json.dumps({"type": "assistant", "message": {"model": "codex/gpt-6.3-astra"}}) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(init_plus_exec)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), ("gpt-6.3-astra", "openai", None))

        # Duplicate JSON keys must preserve all values and fail closed as mismatch.
        dup_msg = '{"type":"assistant","message":{"model":"claude-fable-5-2","model":"gpt-6.3-astra"}}\n'
        models, fams = extract_vm_writer_receipt_identity(dup_msg)
        self.assertEqual(models, ("claude-fable-5-2", "gpt-6.3-astra"))
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Truncated trailing JSON event fails closed instead of accepting earlier assistant line.
        truncated = (
            json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
            + '{"type":"result","modelUsage":{"claude-fable-5-2": 1\n'
        )
        models, fams = extract_vm_writer_receipt_identity(truncated)
        self.assertEqual((models, fams), ((), ()))
        self.assertEqual(
            resolve_vm_writer_observed_identity(models, fams),
            (None, None, VM_WRITER_IDENTITY_MISSING),
        )

        # Pretty-printed single JSON assistant document succeeds cleanly.
        pretty_asst = json.dumps(
            {"type": "assistant", "message": {"role": "assistant", "model": "codex/gpt-6.3-astra"}},
            indent=2,
        )
        models, fams = extract_vm_writer_receipt_identity(pretty_asst)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), ("gpt-6.3-astra", "openai", None))

        # Repro 1A: subtype-without-type execution record carrying conflicting model must NOT be dropped.
        subtype_conflict = (
            json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
            + json.dumps({
                "subtype": "success",
                "actual_model": "claude-fable-5-2",
                "actual_family": "anthropic",
                "modelUsage": {"claude-fable-5-2": {"inputTokens": 1}},
            }) + "\n"
        )
        models, fams = extract_vm_writer_receipt_identity(subtype_conflict)
        self.assertEqual(models, ("gpt-6.3-astra", "claude-fable-5-2"))
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Repro 1B: duplicate type keys carrying conflicting modelUsage must NOT be silently discarded.
        dup_type_conflict = (
            json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
            + '{"type":"assistant","type":"result","modelUsage":{"claude-fable-5-2":{"inputTokens":1}}}\n'
        )
        models, fams = extract_vm_writer_receipt_identity(dup_type_conflict)
        self.assertEqual(models, ("gpt-6.3-astra", "claude-fable-5-2"))
        _, _, err = resolve_vm_writer_observed_identity(models, fams)
        self.assertEqual(err, VM_WRITER_IDENTITY_MISMATCH)

        # Duplicate type keys even with matching model must still fail closed.
        dup_type_same_model = '{"type":"assistant","type":"result","modelUsage":{"gpt-6.3-astra":{"inputTokens":1}}}\n'
        models, fams = extract_vm_writer_receipt_identity(dup_type_same_model)
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), (None, None, VM_WRITER_IDENTITY_MISSING))

        # Repro 2: padded diagnostic text with embedded JSON at 8192-byte tail boundary yields NO identity.
        padded_diag = "Requested " + '{"type":"result","model":"gpt-6.3-astra"}\n'.rjust(8192)
        models, fams = extract_vm_writer_receipt_identity(padded_diag)
        self.assertEqual((models, fams), ((), ()))
        self.assertEqual(resolve_vm_writer_observed_identity(models, fams), (None, None, VM_WRITER_IDENTITY_MISSING))

    def test_load_vm_writer_config_prelaunch_allowlist_and_launch_argv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="workro-id-cfg-") as td:
            cfg_dir = Path(os.path.realpath(td))
            _write_synthetic_writer_config(
                cfg_dir,
                default_model="claude-fable-5-2",
                allowed_models=("claude-fable-5-2", "openai/gpt-6.3-astra"),
                models_as_json=True,
            )
            # Canonical match resolves to exact allowlisted string for launch.
            cfg = load_vm_writer_config(
                cfg_dir,
                expected_model="gpt-6.3-astra",
                expected_family="openai",
                require_expected=True,
            )
            self.assertEqual(cfg.model, "openai/gpt-6.3-astra")
            argv = build_vm_writer_launch_argv("/usr/local/bin/claude", cfg, "40", json_output=True)
            self.assertEqual(argv[argv.index("--model") + 1], "openai/gpt-6.3-astra")
            self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
            self.assertIn("--verbose", argv)
            argv_plain = build_vm_writer_launch_argv("/usr/local/bin/claude", cfg, "40", json_output=False)
            self.assertNotIn("--output-format", argv_plain)
            self.assertNotIn("--verbose", argv_plain)

            # Unservable model refused pre-launch.
            with self.assertRaises(ValueError) as ctx_unservable:
                load_vm_writer_config(
                    cfg_dir,
                    expected_model="gpt-6.2-sol",
                    expected_family="openai",
                    require_expected=True,
                )
            self.assertEqual(str(ctx_unservable.exception), VM_WRITER_MODEL_NOT_ALLOWED)

            # Missing/empty expected_model or expected_family refused pre-launch.
            for em, ef in (("", "openai"), ("   ", "openai"), (None, "openai"), ("gpt-6.3-astra", ""), ("gpt-6.3-astra", None)):
                with self.subTest(expected=(em, ef)):
                    with self.assertRaises(ValueError) as ctx_missing:
                        load_vm_writer_config(
                            cfg_dir,
                            expected_model=em,
                            expected_family=ef,
                            require_expected=True,
                        )
                    self.assertEqual(str(ctx_missing.exception), VM_WRITER_IDENTITY_MISSING)

            # Family conflict between expected_model and expected_family refused pre-launch.
            with self.assertRaises(ValueError) as ctx_conflict:
                load_vm_writer_config(
                    cfg_dir,
                    expected_model="gpt-6.3-astra",
                    expected_family="anthropic",
                    require_expected=True,
                )
            self.assertEqual(str(ctx_conflict.exception), VM_WRITER_IDENTITY_MISMATCH)

            # Direct resolve_vm_writer_model check with prefix vs bare allowlist.
            base_cfg = VMWriterConfig(
                key_file=cfg.key_file,
                gateway_base_url=cfg.gateway_base_url,
                model="claude-fable-5-2",
                claude_sha256_prefix=cfg.claude_sha256_prefix,
                claude_version=cfg.claude_version,
                image=cfg.image,
            )
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "openai/gpt-6.3-astra",
                    "openai",
                    allowed_models=("claude-fable-5-2", "gpt-6.3-astra"),
                ),
                ("gpt-6.3-astra", None),
            )
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "codex/gpt-6.3-astra",
                    "openai",
                    allowed_models=("claude-fable-5-2", "gpt-6.3-astra"),
                ),
                ("gpt-6.3-astra", None),
            )
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "gpt-6.3-astra",
                    "openai",
                    allowed_models=("claude-fable-5-2", "codex/gpt-6.3-astra"),
                ),
                ("codex/gpt-6.3-astra", None),
            )
            # Deterministic allowlist precedence: exact > non-aliased > controlled alias.
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "grok-4.7",
                    "xai",
                    allowed_models=("grok/grok-4.7-build", "xai/grok-4.7", "grok-4.7"),
                ),
                ("grok-4.7", None),
            )
            for order in (("grok/grok-4.7-build", "xai/grok-4.7"), ("xai/grok-4.7", "grok/grok-4.7-build")):
                self.assertEqual(
                    resolve_vm_writer_model(base_cfg, "grok-4.7", "xai", allowed_models=order),
                    ("xai/grok-4.7", None),
                )
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "grok-4.7",
                    "xai",
                    allowed_models=("claude-fable-5-2", "grok/grok-4.7-build"),
                ),
                ("grok/grok-4.7-build", None),
            )
            for alias_order in (("grok/grok-4.7-build", "grok-4.7-build"), ("grok-4.7-build", "grok/grok-4.7-build")):
                self.assertEqual(
                    resolve_vm_writer_model(base_cfg, "grok-4.7", "xai", allowed_models=alias_order),
                    ("grok-4.7-build", None),
                )
            # Non-aliased variants must NOT resolve for grok-4.7.
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "grok-4.7",
                    "xai",
                    allowed_models=("grok-4.7-fast", "grok-4.7-mini", "grok-4.6"),
                ),
                (None, VM_WRITER_MODEL_NOT_ALLOWED),
            )
            self.assertEqual(
                resolve_vm_writer_model(
                    base_cfg,
                    "deepseek-v4.1-flash-sg",
                    "deepseek",
                    allowed_models=("claude-fable-5-2", "deepseek/deepseek-v4.1-flash-sg"),
                ),
                ("deepseek/deepseek-v4.1-flash-sg", None),
            )

            # Gateway-prefixed codex/gpt-6.3-astra in vm-writer.json matches bare allowlist ["gpt-6.3-astra"].
            _write_synthetic_writer_config(
                cfg_dir,
                default_model="codex/gpt-6.3-astra",
                allowed_models=("gpt-6.3-astra",),
                models_as_json=True,
            )
            cfg_codex_bare = load_vm_writer_config(
                cfg_dir,
                expected_model="codex/gpt-6.3-astra",
                expected_family="openai",
                require_expected=True,
            )
            self.assertEqual(cfg_codex_bare.model, "gpt-6.3-astra")
            cfg_codex_default = load_vm_writer_config(cfg_dir)
            self.assertEqual(cfg_codex_default.model, "gpt-6.3-astra")

            # Spoofed cross-family prefix in vm-writer.json is rejected even if listed in .models.
            _write_synthetic_writer_config(
                cfg_dir,
                default_model="anthropic/gpt-6.3-astra",
                allowed_models=("anthropic/gpt-6.3-astra", "gpt-6.3-astra"),
                models_as_json=True,
            )
            with self.assertRaises(ValueError) as ctx_spoof:
                load_vm_writer_config(cfg_dir)
            self.assertEqual(str(ctx_spoof.exception), VM_WRITER_MODEL_NOT_ALLOWED)


class VMWriterEndToEndIdentityTests(CliFlowMixin, unittest.TestCase):
    """Full end-to-end tests: _execute_vm_free_writer -> vm_adapter -> keyless_entry -> fake claude."""

    REPO = "acme/app"
    LOCAL_REPO = "acme/local-app"

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare)], check=True)
        self.scratch = self.root / "tmp"
        self.scratch.mkdir(mode=0o700)
        self.bin = self.root / "tools"
        self.bin.mkdir()
        self.cli = self.bin / "claude"
        self.cli.write_text(f"#!{sys.executable}\n" + _FAKE_CLAUDE_CLI, encoding="utf-8")
        self.cli.chmod(0o700)
        self.cli_prefix = hashlib.sha256(self.cli.read_bytes()).hexdigest()[:16]

        self.scenario_doc = _default_provider_cfg()
        self.scenario_doc["exec_json"] = {"run_wrapper_locally": True}
        self.provider, self.provider_cfg, self.provider_state = _write_fake_provider(self.root, self.scenario_doc)

        local_exec = {
            "repos": {self.REPO: str(self.repo_dir), self.LOCAL_REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare.as_uri(), self.LOCAL_REPO: self.bare.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
            "orca": {
                "enabled": True,
                "command": "orca",
                "environment": "remote-a-env",
                "repo_selectors": {self.REPO: "id:proj-remote-a"},
                "agents": ["codex", "grok"],
                "worker_identity": {"name": "Workro Bot", "email": mail_address("workro-bot", "example.invalid")},
                "poll_interval_s": 5,
                "timeouts": {"submit_s": 60, "poll_s": 15, "collect_s": 300, "release_s": 15},
            },
        }
        self.write_operator_configs(local_exec=local_exec)
        write_synthetic_repo_policy(
            self.config_dir,
            self.REPO,
            entry={"local_only": False, "repo_class": "normal"},
            extra_repos={self.LOCAL_REPO: {"local_only": True, "repo_class": "local_only"}},
        )
        (self.config_dir / "config.json").write_text(
            json.dumps(
                {
                    "legacy_repo_policy_path": "legacy-policy.json",
                    "vm_lease_entry": str(SHIM_PATH),
                    "vm_provider_cmd": str(self.provider),
                }
            ),
            encoding="utf-8",
        )
        self.key = _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2", "gpt-6.3-astra"),
            prefix=self.cli_prefix,
        )
        self.env = {
            **_repo_env(self.root, existing_repo=True),
            "VM_STATE": str(self.root / "vm"),
            "HOME": str(self.root),
            "TMPDIR": str(self.scratch),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", os.defpath),
        }
        self._n = 0

    def _reset_bare_refs(self) -> None:
        refs = subprocess.check_output(
            ["git", "-C", str(self.bare), "for-each-ref", "--format=%(refname)", "refs/heads/workro"],
            text=True,
        ).split()
        for ref in refs:
            subprocess.run(["git", "-C", str(self.bare), "update-ref", "-d", ref], check=True)

    def _new_ledger(self) -> Ledger:
        self._n += 1
        self._reset_bare_refs()
        (self.provider_state / "calls.jsonl").unlink(missing_ok=True)
        (self.bin / "cli_observed.json").unlink(missing_ok=True)
        return Ledger(str(self.root / f"state-{self._n}"))

    def _make_record(
        self,
        *,
        model: str = "gpt-6.3-astra",
        family: str = "openai",
        agent: str = "codex",
        lane: str = "instabox-vm",
        launch_model: str | None = None,
        repo: str | None = None,
        attempt_id: int = 1,
    ) -> exec_local.DispatchRecord:
        return exec_local.DispatchRecord(
            node_id="impl-1",
            task_id="task-1",
            attempt_id=attempt_id,
            lane=lane,
            agent=agent,
            model=model,
            effort="high",
            account_handle="acct-a1",
            target_repo_key=repo or self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: make answer() return 42.",
            node_type="implement",
            family=family,
            fence=1,
            launch_model=launch_model,
            rules_digest=rule_bundle.rules_digest(self.repo_dir),
        )

    def _run_e2e(
        self,
        *,
        model: str = "gpt-6.3-astra",
        family: str = "openai",
        agent: str = "codex",
        lane: str = "instabox-vm",
        launch_model: str | None = None,
        attempt_id: int = 1,
        ledger: Ledger | None = None,
        cli_behavior: dict | None = None,
        repo: str | None = None,
        verify: list[str] | None = None,
    ):
        if ledger is None:
            ledger = self._new_ledger()
        else:
            self._reset_bare_refs()
            (self.provider_state / "calls.jsonl").unlink(missing_ok=True)
            (self.bin / "cli_observed.json").unlink(missing_ok=True)
        (self.bin / "cli_behavior.json").write_text(
            json.dumps(cli_behavior if cli_behavior is not None else {}),
            encoding="utf-8",
        )
        self.provider_cfg.write_text(json.dumps(self.scenario_doc), encoding="utf-8")
        out_buf, err_buf = io.StringIO(), io.StringIO()
        rec = self._make_record(
            model=model, family=family, agent=agent, lane=lane, launch_model=launch_model,
            repo=repo, attempt_id=attempt_id,
        )
        handover = {
            "node": rec.node_id,
            "data_level": "normal",
            "acceptance": list(VERIFY if verify is None else verify),
        }
        with patch.dict(os.environ, self.env), patch.object(tempfile, "tempdir", str(self.scratch)), \
                redirect_stdout(out_buf), redirect_stderr(err_buf):
            result = remote_dispatch.execute_remote(
                rec,
                placement=VM_FREE,
                ledger=ledger,
                config_dir=self.config_dir,
                handover=handover,
                runner=ok_runner("ctx_unused"),
                now=NOW,
            )
        rows = _read_provider_calls(self.provider_state)
        actions = [row["argv"][1] for row in rows if len(row["argv"]) > 1]
        cli_obs_path = self.bin / "cli_observed.json"
        cli_obs = json.loads(cli_obs_path.read_text(encoding="utf-8")) if cli_obs_path.exists() else None
        return result, ledger, rows, actions, cli_obs, out_buf.getvalue(), err_buf.getvalue()

    def _assert_no_push_and_no_completed_receipt(self, ledger: Ledger) -> None:
        self.assertEqual(self.git(self.bare, "for-each-ref", "refs/heads/workro"), "")
        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in events))
        self.assertEqual(count_inflight_dispatches(events), 0)

    def test_routed_model_propagates_end_to_end_and_matching_receipt_commits(self) -> None:
        cases = (
            (
                "openai_prefix_stream_json_receipt",
                "gpt-6.3-astra",
                "openai",
                ("claude-fable-5-2", "gpt-6.3-astra"),
                "gpt-6.3-astra",
                (
                    json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
                    + json.dumps({
                        "type": "assistant",
                        "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "openai/gpt-6.3-astra"},
                    }) + "\n"
                    + json.dumps({
                        "type": "result",
                        "subtype": "success",
                        "modelUsage": {"gpt-6.3-astra": {"inputTokens": 12, "outputTokens": 4}},
                    }) + "\n"
                ),
                "gpt-6.3-astra",
                "openai",
            ),
            (
                "codex_prefix_route_bare_allowlist_and_bare_stream_json",
                "codex/gpt-6.3-astra",
                "openai",
                ("gpt-6.3-astra",),
                "gpt-6.3-astra",
                (
                    json.dumps({
                        "type": "assistant",
                        "message": {"role": "assistant", "model": "gpt-6.3-astra"},
                    }) + "\n"
                    + json.dumps({
                        "type": "result",
                        "subtype": "success",
                        "modelUsage": {"gpt-6.3-astra": {"inputTokens": 9}},
                    }) + "\n"
                ),
                "gpt-6.3-astra",
                "openai",
            ),
            (
                "anthropic_bare_message_role_assistant_for_prefixed_route",
                "anthropic/claude-fable-5-2",
                "anthropic",
                ("gpt-6.3-astra", "claude-fable-5-2"),
                "claude-fable-5-2",
                json.dumps({"message": {"role": "assistant", "model": "claude-fable-5-2"}}) + "\n",
                "claude-fable-5-2",
                "anthropic",
            ),
            (
                "ndjson_message_model_receipt",
                "gpt-6.3-astra",
                "openai",
                ("claude-fable-5-2", "openai/gpt-6.3-astra"),
                "openai/gpt-6.3-astra",
                (
                    json.dumps({"type": "system", "subtype": "init"}) + "\n"
                    + json.dumps({"type": "assistant", "message": {"model": "openai/gpt-6.3-astra"}}) + "\n"
                ),
                "gpt-6.3-astra",
                "openai",
            ),
            (
                "stream_json_assistant_and_model_usage_receipt",
                "gpt-6.3-astra",
                "openai",
                ("claude-fable-5-2", "gpt-6.3-astra"),
                "gpt-6.3-astra",
                (
                    json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
                    + json.dumps({
                        "type": "assistant",
                        "message": {"role": "assistant", "model": "gpt-6.3-astra"},
                    }) + "\n"
                    + json.dumps({"type": "result", "subtype": "success", "modelUsage": {"gpt-6.3-astra": {"inputTokens": 12}}}) + "\n"
                ),
                "gpt-6.3-astra",
                "openai",
            ),
            (
                "grok_controlled_alias_grok_4_7_build_receipt",
                "grok-4.7",
                "xai",
                ("claude-fable-5-2", "grok/grok-4.7-build"),
                "grok/grok-4.7-build",
                (
                    json.dumps({"type": "system", "subtype": "init", "model": "grok/grok-4.7-build"}) + "\n"
                    + json.dumps({
                        "type": "assistant",
                        "message": {"role": "assistant", "model": "grok/grok-4.7-build"},
                    }) + "\n"
                    + json.dumps({"type": "result", "subtype": "success", "modelUsage": {"grok-4.7-build": {"inputTokens": 8}}}) + "\n"
                ),
                "grok-4.7",
                "xai",
            ),
        )
        for label, req_model, req_family, allowlist, expected_cli_model, stdout_text, exp_canon_m, exp_canon_f in cases:
            with self.subTest(case=label):
                _write_synthetic_writer_config(
                    self.config_dir,
                    default_model=allowlist[0],
                    allowed_models=allowlist,
                    prefix=self.cli_prefix,
                )
                result, ledger, rows, actions, cli_obs, _, _ = self._run_e2e(
                    model=req_model,
                    family=req_family,
                    cli_behavior={"stdout_text": stdout_text},
                )
                self.assertEqual((result.status, result.submitted, result.reason), ("completed", True, None), result)
                self.assertIsNotNone(cli_obs)
                assert cli_obs is not None
                argv = cli_obs["argv"]
                self.assertEqual(argv[argv.index("--model") + 1], expected_cli_model)
                self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
                self.assertIn("--verbose", argv)
                self.assertIsNotNone(result.receipt)
                assert result.receipt is not None
                self.assertEqual(result.receipt["actual_model"], exp_canon_m)
                self.assertEqual(result.receipt["actual_family"], exp_canon_f)
                head = self.git(self.bare, "rev-parse", "refs/heads/workro/task-1")
                self.assertEqual(result.receipt["commit"], head)
                self.assertEqual(self.git(self.bare, "show", head + ":src/app.py"), "def answer():\n    return 42")
                self.assertEqual(actions[-1], "delete")
                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertEqual(count_inflight_dispatches(events), 0)
                for row in rows:
                    self.assertNotIn("ANTHROPIC_API_KEY", row["env_keys"])

    def test_prelaunch_refusal_when_allowlist_cannot_serve_or_expected_missing(self) -> None:
        # 1. Allowlist only permits claude-fable-5-2, but router selected gpt-6.3-astra / openai.
        _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2",),
            prefix=self.cli_prefix,
        )
        result, ledger, _, actions, cli_obs, _, _ = self._run_e2e(
            model="gpt-6.3-astra",
            family="openai",
            cli_behavior={"stdout_text": json.dumps({"model": "claude-fable-5-2"}) + "\n"},
        )
        self.assertEqual((result.status, result.submitted, result.reason), ("rejected", False, VM_WRITER_MODEL_NOT_ALLOWED))
        self.assertEqual(actions, [])
        self.assertIsNone(cli_obs)
        self.assertEqual(ledger.read_events(), [])
        self._assert_no_push_and_no_completed_receipt(ledger)

        # 2. Missing/empty expected_model or expected_family refuses before any acquire/launch.
        _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2", "gpt-6.3-astra"),
            prefix=self.cli_prefix,
        )
        for bad_model, bad_family in (("", "openai"), ("   ", "openai"), ("gpt-6.3-astra", "")):
            with self.subTest(bad_expected=(bad_model, bad_family)):
                result, ledger, _, actions, cli_obs, _, _ = self._run_e2e(
                    model=bad_model,
                    family=bad_family,
                )
                self.assertEqual((result.status, result.submitted), ("rejected", False))
                self.assertEqual(actions, [])
                self.assertIsNone(cli_obs)
                self._assert_no_push_and_no_completed_receipt(ledger)

        # 3. Family mismatch between routed model and routed family refuses pre-launch.
        result, ledger, _, actions, cli_obs, _, _ = self._run_e2e(
            model="gpt-6.3-astra",
            family="anthropic",
        )
        self.assertEqual((result.status, result.submitted, result.reason), ("rejected", False, VM_WRITER_IDENTITY_MISMATCH))
        self.assertEqual(actions, [])
        self.assertIsNone(cli_obs)
        self._assert_no_push_and_no_completed_receipt(ledger)

        # 4. Direct keyless_entry.py CLI acquire also refuses pre-launch with rc=2 and zero provider calls.
        _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2",),
            prefix=self.cli_prefix,
        )
        (self.provider_state / "calls.jsonl").unlink(missing_ok=True)
        ke_env = {
            **self.env,
            "WORKRO_CONFIG_DIR": str(self.config_dir),
            "PROVIDER_CMD": str(self.provider),
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SHIM_PATH),
                "acquire",
                "--vm-writer",
                "--task-id",
                "task-1-a1-f1",
                "--expected-model",
                "gpt-6.3-astra",
                "--expected-family",
                "openai",
            ],
            env=ke_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["reason"], VM_WRITER_MODEL_NOT_ALLOWED)
        self.assertEqual(_read_provider_calls(self.provider_state), [])

    def test_missing_or_unknown_receipt_identity_fails_closed_and_releases_vm(self) -> None:
        cases = (
            ("empty_stdout", ""),
            ("plain_text_stdout", "edited src/app.py cleanly\n"),
            ("system_init_only", json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"),
            ("diagnostic_requested_json", 'Requested {"model":"gpt-6.3-astra"}\n'),
            (
                "clipped_8192_tail_diagnostic_requested_result",
                "Requested " + '{"type":"result","model":"gpt-6.3-astra"}\n'.rjust(8192),
            ),
            ("bare_model_object_no_type", json.dumps({"model": "gpt-6.3-astra"}) + "\n"),
            (
                "real_json_result_only_model_usage_without_assistant",
                json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "edited src/app.py",
                    "modelUsage": {"gpt-6.3-astra": {"inputTokens": 120, "outputTokens": 35}},
                }) + "\n",
            ),
            (
                "result_only_top_level_model_without_assistant",
                json.dumps({"type": "result", "subtype": "success", "model": "gpt-6.3-astra"}) + "\n",
            ),
            (
                "top_level_actual_model_without_assistant",
                json.dumps({"actual_model": "gpt-6.3-astra", "actual_family": "openai"}) + "\n",
            ),
            (
                "assistant_unknown_family_mystery_while_result_echoes_requested",
                json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
                + json.dumps({
                    "type": "assistant",
                    "message": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "mystery-v4.1-flash",
                    },
                }) + "\n"
                + json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
                }) + "\n",
            ),
            (
                "message_role_user_without_assistant",
                json.dumps({"message": {"role": "user", "model": "gpt-6.3-astra"}}) + "\n",
            ),
            ("empty_actual_model", json.dumps({"actual_model": "", "actual_family": "openai"}) + "\n"),
            ("unknown_model_name", json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "mystery-model-99"}}) + "\n"),
            ("forbidden_alias_auto", json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "auto"}}) + "\n"),
            ("unknown_actual_family", json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "gpt-6.3-astra", "actual_family": "unknown_fam"}}) + "\n"),
            (
                "truncated_trailing_json_line",
                json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
                + '{"type":"result","modelUsage":{"claude-fable-5-2": 1\n',
            ),
            (
                "oversized_line_over_4mib_after_assistant",
                json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
                + '{"type":"result","result":"' + ("a" * (4 * 1024 * 1024 + 64))
                + '","modelUsage":{"claude-fable-5-2":{"inputTokens":1}}}\n',
            ),
        )
        for label, stdout_text in cases:
            with self.subTest(case=label):
                result, ledger, _, actions, cli_obs, _, _ = self._run_e2e(
                    model="gpt-6.3-astra",
                    family="openai",
                    cli_behavior={"stdout_text": stdout_text},
                )
                self.assertIsNotNone(cli_obs)
                self.assertEqual((result.status, result.reason), ("failed", VM_WRITER_IDENTITY_MISSING), result)
                self.assertIsNone(result.receipt)
                self.assertIn("create", actions)
                self.assertEqual(actions[-1], "delete")
                self._assert_no_push_and_no_completed_receipt(ledger)
                events = ledger.read_events()
                receipt = next(ev for ev in events if ev["type"] == "receipt")
                self.assertEqual(receipt["status"], "failed")
                self.assertIn(VM_WRITER_IDENTITY_MISSING, receipt["reason"])
                self.assertIn(("worker_release", "released"), [(e["type"], e.get("status")) for e in events])

    def test_mismatched_receipt_identity_fails_closed_and_releases_vm(self) -> None:
        cases = (
            (
                "gateway_substitution_assistant_claude_while_result_echoes_gpt",
                json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
                + json.dumps({
                    "type": "assistant",
                    "message": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-fable-5-2",
                    },
                }) + "\n"
                + json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
                }) + "\n",
            ),
            (
                "wrong_family_claude_for_gpt",
                json.dumps({
                    "type": "assistant",
                    "message": {"role": "assistant", "model": "claude-fable-5-2"},
                }) + "\n",
            ),
            (
                "wrong_family_prefixed_claude_for_gpt",
                json.dumps({
                    "type": "assistant",
                    "message": {"role": "assistant", "model": "anthropic/claude-fable-5-2"},
                }) + "\n",
            ),
            (
                "wrong_model_same_family_gpt_sol_for_astra",
                json.dumps({
                    "type": "assistant",
                    "message": {"role": "assistant", "model": "gpt-6.2-sol"},
                }) + "\n",
            ),
            (
                "wrong_model_same_family_prefixed_gpt_sol",
                json.dumps({
                    "type": "assistant",
                    "message": {"role": "assistant", "model": "openai/gpt-6.2-sol"},
                }) + "\n",
            ),
            (
                "unknown_gateway_prefix_provider_gw",
                json.dumps({
                    "type": "assistant",
                    "message": {"role": "assistant", "model": "provider-gw/gpt-6.3-astra"},
                }) + "\n",
            ),
            (
                "multiple_assistant_messages_disagreeing_models",
                json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "gpt-6.3-astra"}}) + "\n"
                + json.dumps({"type": "assistant", "message": {"role": "assistant", "model": "claude-fable-5-2"}}) + "\n",
            ),
            (
                "mixed_model_usage_multiple_models",
                json.dumps({"modelUsage": {"gpt-6.3-astra": {"inputTokens": 5}, "claude-fable-5-2": {"inputTokens": 3}}}) + "\n",
            ),
            (
                "duplicate_model_key_in_assistant_message",
                '{"type":"assistant","message":{"model":"claude-fable-5-2","model":"gpt-6.3-astra"}}\n',
            ),
            (
                "padded_65536_conflicting_model_usage",
                json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
                + json.dumps({
                    "type": "result",
                    "result": "x" * 65536,
                    "modelUsage": {"claude-fable-5-2": {"inputTokens": 1}},
                }) + "\n",
            ),
            (
                "subtype_without_type_conflicting_execution_record",
                json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
                + json.dumps({
                    "subtype": "success",
                    "actual_model": "claude-fable-5-2",
                    "actual_family": "anthropic",
                    "modelUsage": {"claude-fable-5-2": {"inputTokens": 1}},
                }) + "\n",
            ),
            (
                "duplicate_type_keys_conflicting_model_usage",
                json.dumps({"type": "assistant", "message": {"model": "gpt-6.3-astra"}}) + "\n"
                + '{"type":"assistant","type":"result","modelUsage":{"claude-fable-5-2":{"inputTokens":1}}}\n',
            ),
            (
                "assistant_known_family_deepseek_while_result_echoes_requested",
                json.dumps({"type": "system", "subtype": "init", "model": "gpt-6.3-astra"}) + "\n"
                + json.dumps({
                    "type": "assistant",
                    "message": {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": "deepseek-v4.1-flash",
                    },
                }) + "\n"
                + json.dumps({
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "modelUsage": {"gpt-6.3-astra": {"inputTokens": 100, "outputTokens": 20}},
                }) + "\n",
            ),
            (
                "duplicate_type_keys_same_model_fails_closed",
                '{"type":"assistant","type":"result","modelUsage":{"gpt-6.3-astra":{"inputTokens":1}}}\n',
            ),
        )
        for label, stdout_text in cases:
            with self.subTest(case=label):
                result, ledger, _, actions, cli_obs, _, _ = self._run_e2e(
                    model="gpt-6.3-astra",
                    family="openai",
                    cli_behavior={"stdout_text": stdout_text},
                )
                self.assertIsNotNone(cli_obs)
                self.assertEqual((result.status, result.reason), ("failed", VM_WRITER_IDENTITY_MISMATCH), result)
                self.assertIsNone(result.receipt)
                self.assertIn("create", actions)
                self.assertEqual(actions[-1], "delete")
                self._assert_no_push_and_no_completed_receipt(ledger)
                events = ledger.read_events()
                receipt = next(ev for ev in events if ev["type"] == "receipt")
                self.assertEqual(receipt["status"], "failed")
                self.assertIn(VM_WRITER_IDENTITY_MISMATCH, receipt["reason"])
                self.assertIn(("worker_release", "released"), [(e["type"], e.get("status")) for e in events])

    def test_mode_a_keyless_security_env_i_and_keyscan_intact(self) -> None:
        ke = _load_keyless_entry_module()
        cfg = load_vm_writer_config(
            self.config_dir,
            expected_model="gpt-6.3-astra",
            expected_family="openai",
            require_expected=True,
        )
        job_cmd = ke._claude_job("/tmp/run-root", "/usr/local/bin/claude", cfg, "40", json_output=True)
        self.assertIn("env -i", job_cmd)
        self.assertIn("--model", job_cmd)
        self.assertIn("gpt-6.3-astra", job_cmd)
        self.assertIn("--output-format", job_cmd)
        self.assertIn("stream-json", job_cmd)
        self.assertIn("--verbose", job_cmd)

        # Forbidden SSH / legacy key env vars remain refused by VMLeaseAdapter.
        for forbidden in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "WORKRO_VM_SSH_KEY", "VM_SSH_KEY"):
            with self.subTest(forbidden=forbidden):
                with self.assertRaises(ValueError):
                    vm_adapter.VMLeaseAdapter(config_dir=self.config_dir, env_allowlist=(forbidden,))

        # Key leaked inside actual_model is caught by vm_keyscan, rotates key, deletes VM, and never pushes.
        result, ledger, rows, actions, _, out_txt, err_txt = self._run_e2e(
            model="gpt-6.3-astra",
            family="openai",
            cli_behavior={"leak_key_in_model": True},
        )
        self.assertEqual((result.status, result.reason), ("failed", "vm_writer_key_hit_rotate_key"), result)
        self.assertEqual(actions[-1], "delete")
        self._assert_no_push_and_no_completed_receipt(ledger)
        key_str = _synthetic_key_bytes().decode("ascii")
        self.assertNotIn(key_str, out_txt)
        self.assertNotIn(key_str, err_txt)
        self.assertNotIn(key_str, json.dumps(ledger.read_events()))
        for row in rows:
            self.assertNotIn("ANTHROPIC_API_KEY", row["env_keys"])

    def test_grok_4_7_rejects_fast_mini_and_4_6_end_to_end(self) -> None:
        _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2", "grok/grok-4.7-build"),
            prefix=self.cli_prefix,
        )
        for bad_served in ("grok-4.7-fast", "grok-4.7-mini", "grok-4.6"):
            with self.subTest(bad_served=bad_served):
                stdout_text = (
                    json.dumps({"type": "assistant", "message": {"role": "assistant", "model": bad_served}}) + "\n"
                )
                result, ledger, _, actions, cli_obs, _, _ = self._run_e2e(
                    model="grok-4.7",
                    family="xai",
                    agent="grok",
                    cli_behavior={"stdout_text": stdout_text},
                )
                self.assertIsNotNone(cli_obs)
                self.assertEqual((result.status, result.reason), ("failed", VM_WRITER_IDENTITY_MISMATCH), result)
                self.assertEqual(actions[-1], "delete")
                self._assert_no_push_and_no_completed_receipt(ledger)

    def test_deepseek_agent_vm_on_vm_free_completion_failure_settlement_and_attempt2_retry(self) -> None:
        from workro import exec_local_config

        self.assertIsNone(remote_dispatch._vm_receipt_writer_agent("deepseek"))
        lanes_path = self.config_dir / "lanes.json"
        lanes_doc = json.loads(lanes_path.read_text(encoding="utf-8"))
        lanes_doc["lanes"].append({
            "id": "deepseek-vm",
            "agent": "vm",
            "account_lane": "deepseek",
            "placement": VM_FREE,
            "priority": 0,
            "key": "gateway",
            "launch_model": "group/pool-deepseek-free",
            "status": "live",
            "entry": "scripts/vm/keyless_entry.py",
            "submit_point": "lease acquired",
            "reject_codes": [2, 3, 4, 5, "REJECTED_PREFLIGHT"],
            "probe": "fixture probe",
            "source": "docs/specs/keyless-vm-entry.md",
        })
        lanes_path.write_text(json.dumps(lanes_doc), encoding="utf-8")
        _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2", "group/pool-deepseek-free"),
            prefix=self.cli_prefix,
        )
        ok_stdout = (
            json.dumps({"type": "system", "subtype": "init", "model": "group/pool-deepseek-free"}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"role": "assistant", "model": "deepseek/deepseek-v4.1-flash-sg"},
            }) + "\n"
            + json.dumps({
                "type": "result",
                "subtype": "success",
                "modelUsage": {"group/pool-deepseek-free": {"inputTokens": 11, "outputTokens": 4}},
            }) + "\n"
        )

        # 1. Completion with agent="vm" on lane="deepseek-vm", placement="vm_free":
        #    receipt keeps agent="vm" and settles cleanly so _count_ledger_submitted_unsettled == 0.
        res_ok, ledger_ok, _, actions_ok, cli_obs_ok, _, _ = self._run_e2e(
            model="deepseek-v4.1-flash-sg",
            family="deepseek",
            agent="vm",
            lane="deepseek-vm",
            launch_model="group/pool-deepseek-free",
            attempt_id=1,
            cli_behavior={"stdout_text": ok_stdout},
        )
        self.assertEqual((res_ok.status, res_ok.submitted, res_ok.reason), ("completed", True, None), res_ok)
        self.assertIsNotNone(cli_obs_ok)
        assert cli_obs_ok is not None
        self.assertEqual(cli_obs_ok["argv"][cli_obs_ok["argv"].index("--model") + 1], "group/pool-deepseek-free")
        self.assertEqual(actions_ok[-1], "delete")
        events_ok = ledger_ok.read_events()
        for ev in events_ok:
            self.assertEqual(validate_event(ev), ev)
        submit_ok = next(e for e in events_ok if e["type"] == "submit")
        receipt_ok = next(e for e in events_ok if e["type"] == "receipt")
        self.assertEqual((submit_ok["agent"], submit_ok["lane"], submit_ok["placement"], submit_ok["family"]),
                         ("vm", "deepseek-vm", VM_FREE, "deepseek"))
        self.assertEqual((receipt_ok["agent"], receipt_ok["lane"], receipt_ok["placement"], receipt_ok["family"]),
                         ("vm", "deepseek-vm", VM_FREE, "deepseek"))
        pending_ok = {
            "node": submit_ok["node"], "attempt": submit_ok["attempt"], "lane": submit_ok["placement"],
            "submitted_lane": submit_ok["lane"], "submitted_agent": submit_ok["agent"],
            "submitted_family": submit_ok["family"],
            "dispatch_id": submit_ok["sample_ref"], "node_type": submit_ok["node_type"],
            "fence": submit_ok.get("fence"), "repo": submit_ok.get("repo"), "sha": submit_ok.get("sha"),
        }
        self.assertTrue(exec_local_config._is_bound_terminal_receipt(receipt_ok, pending_ok, "task-1"))
        # Strict guard: agent="vm" on wrong lane or non-VM placement must still be rejected.
        self.assertFalse(exec_local_config._is_bound_terminal_receipt({**receipt_ok, "lane": "other-vm"}, pending_ok, "task-1"))
        self.assertFalse(exec_local_config._is_bound_terminal_receipt({**receipt_ok, "lane": "instabox-vm"}, pending_ok, "task-1"))
        self.assertFalse(exec_local_config._is_bound_terminal_receipt({**receipt_ok, "placement": "local"}, {**pending_ok, "lane": "local"}, "task-1"))
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_ok), 0)
        self.assertEqual(count_inflight_dispatches(events_ok), 0)

        # Attempt-2 retry after settled attempt-1 completion must NOT block with prior_attempt_pending_submit.
        attempt2_after_ok = self._make_record(
            model="deepseek-v4.1-flash-sg", family="deepseek", agent="vm",
            lane="deepseek-vm", launch_model="group/pool-deepseek-free", attempt_id=2,
        )
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger_ok, attempt2_after_ok))
        res_ok2, _, _, actions_ok2, _, _, _ = self._run_e2e(
            model="deepseek-v4.1-flash-sg",
            family="deepseek",
            agent="vm",
            lane="deepseek-vm",
            launch_model="group/pool-deepseek-free",
            attempt_id=2,
            ledger=ledger_ok,
            cli_behavior={"stdout_text": ok_stdout},
        )
        self.assertEqual((res_ok2.status, res_ok2.submitted, res_ok2.reason), ("completed", True, None), res_ok2)
        self.assertEqual(actions_ok2[-1], "delete")
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_ok), 0)

        # 2. Failure with agent="vm" on lane="deepseek-vm", placement="vm_free":
        #    failed receipt settles cleanly (_count_ledger_submitted_unsettled == 0) and attempt-2 retry succeeds.
        res_fail, ledger_fail, _, actions_fail, _, _, _ = self._run_e2e(
            model="deepseek-v4.1-flash-sg",
            family="deepseek",
            agent="vm",
            lane="deepseek-vm",
            launch_model="group/pool-deepseek-free",
            attempt_id=1,
            cli_behavior={"stdout_text": ok_stdout, "exit_code": 1},
        )
        self.assertEqual((res_fail.status, res_fail.reason), ("failed", "vm_writer_failed"), res_fail)
        self.assertEqual(actions_fail[-1], "delete")
        events_fail = ledger_fail.read_events()
        for ev in events_fail:
            self.assertEqual(validate_event(ev), ev)
        submit_fail = next(e for e in events_fail if e["type"] == "submit")
        fail_receipt = next(e for e in events_fail if e["type"] == "receipt" and e["status"] == "failed")
        self.assertEqual((submit_fail["agent"], submit_fail["lane"], submit_fail["placement"], submit_fail["family"]),
                         ("vm", "deepseek-vm", VM_FREE, "deepseek"))
        self.assertEqual((fail_receipt["agent"], fail_receipt["lane"], fail_receipt["placement"], fail_receipt["family"]),
                         ("vm", "deepseek-vm", VM_FREE, "deepseek"))
        self.assertIn(("worker_release", "released"), [(e["type"], e.get("status")) for e in events_fail])
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_fail), 0)
        self.assertEqual(count_inflight_dispatches(events_fail), 0)

        attempt2_after_fail = self._make_record(
            model="deepseek-v4.1-flash-sg", family="deepseek", agent="vm",
            lane="deepseek-vm", launch_model="group/pool-deepseek-free", attempt_id=2,
        )
        self.assertIsNone(exec_local._check_ledger_dispatch_allowed(ledger_fail, attempt2_after_fail))
        res_retry, _, _, actions_retry, _, _, _ = self._run_e2e(
            model="deepseek-v4.1-flash-sg",
            family="deepseek",
            agent="vm",
            lane="deepseek-vm",
            launch_model="group/pool-deepseek-free",
            attempt_id=2,
            ledger=ledger_fail,
            cli_behavior={"stdout_text": ok_stdout},
        )
        self.assertEqual((res_retry.status, res_retry.submitted, res_retry.reason), ("completed", True, None), res_retry)
        self.assertEqual(actions_retry[-1], "delete")
        self.assertEqual(exec_local_config._count_ledger_submitted_unsettled(ledger_fail), 0)


class VMAdapterAndDispatchDefenseInDepthTests(CliFlowMixin, unittest.TestCase):
    """Adapter-level, dispatch defense-in-depth, suitability, and 1-slot SQLite invariant tests."""

    REPO = "acme/app"
    LOCAL_REPO = "acme/local-app"

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(os.path.realpath(self.root))
        self.bare = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo_dir), str(self.bare)], check=True)
        self.entry_dir = self.root / "fake-entry"
        self.entry_dir.mkdir()
        self.entry = self.entry_dir / "vm-entry"
        self.entry.write_text(_FAKE_ADAPTER_ENTRY.format(python=sys.executable), encoding="utf-8")
        self.entry.chmod(0o700)

        local_exec = {
            "repos": {self.REPO: str(self.repo_dir), self.LOCAL_REPO: str(self.repo_dir)},
            "repo_push_urls": {self.REPO: self.bare.as_uri(), self.LOCAL_REPO: self.bare.as_uri()},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }
        self.write_operator_configs(local_exec=local_exec)
        write_synthetic_repo_policy(
            self.config_dir,
            self.REPO,
            entry={"local_only": False, "repo_class": "normal"},
            extra_repos={self.LOCAL_REPO: {"local_only": True, "repo_class": "local_only"}},
        )
        (self.config_dir / "config.json").write_text(
            json.dumps(
                {
                    "legacy_repo_policy_path": "legacy-policy.json",
                    "vm_lease_entry": str(self.entry),
                }
            ),
            encoding="utf-8",
        )
        _write_synthetic_writer_config(
            self.config_dir,
            default_model="claude-fable-5-2",
            allowed_models=("claude-fable-5-2", "gpt-6.3-astra"),
        )
        self._n = 0

    def _reset_bare_refs(self) -> None:
        refs = subprocess.check_output(
            ["git", "-C", str(self.bare), "for-each-ref", "--format=%(refname)", "refs/heads/workro"],
            text=True,
        ).split()
        for ref in refs:
            subprocess.run(["git", "-C", str(self.bare), "update-ref", "-d", ref], check=True)

    def _new_ledger(self) -> Ledger:
        self._n += 1
        self._reset_bare_refs()
        (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
        return Ledger(str(self.root / f"state-{self._n}"))

    def _set_scenario(self, scenario: dict) -> None:
        (self.entry_dir / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")

    def _calls(self) -> list[dict]:
        path = self.entry_dir / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def _verbs(self) -> list[str]:
        return [row["argv"][0] for row in self._calls()]

    def _dispatch_record(
        self,
        *,
        model: str = "gpt-6.3-astra",
        family: str = "openai",
        repo: str | None = None,
    ) -> exec_local.DispatchRecord:
        return exec_local.DispatchRecord(
            node_id="impl-1",
            task_id="task-1",
            attempt_id=1,
            lane="instabox-vm",
            agent="codex",
            model=model,
            effort="high",
            account_handle="acct-a1",
            target_repo_key=repo or self.REPO,
            base_sha=self.base_sha,
            owned_files=("src/app.py",),
            spec_text="Bounded synthetic spec: make answer() return 42.",
            node_type="implement",
            family=family,
            fence=1,
            rules_digest=rule_bundle.rules_digest(self.repo_dir),
        )

    def test_extract_vm_writer_identity_canonical_reconciliation(self) -> None:
        # Equivalent vendor/gateway-prefixed vs bare observations agree (conflict=False).
        agree_cases = (
            ("gpt-6.3-astra", "openai", "openai/gpt-6.3-astra", "openai"),
            ("openai/gpt-6.3-astra", "openai", "gpt-6.3-astra", "OpenAI"),
            ("codex/gpt-6.3-astra", "openai", "gpt-6.3-astra", "openai"),
            ("codex/gpt-6.3-astra", "openai", "openai/gpt-6.3-astra", "openai"),
            ("claude-fable-5-2", "anthropic", "anthropic/claude-fable-5-2", "anthropic"),
        )
        for top_m, top_f, doc_m, doc_f in agree_cases:
            with self.subTest(agree=(top_m, top_f, doc_m, doc_f)):
                run_res = vm_adapter.RunResult(
                    "exited", exit_code=0, actual_model=top_m, actual_family=top_f
                )
                raw_m, raw_f, conflict = vm_adapter._extract_vm_writer_identity(
                    run_res, {"actual_model": doc_m, "actual_family": doc_f}
                )
                self.assertFalse(conflict)
                self.assertEqual((raw_m, raw_f), (top_m, top_f))

        # Genuine model/family/prefix discrepancies report conflict=True.
        conflict_cases = (
            ("gpt-6.3-astra", "openai", "gpt-6.2-sol", "openai"),
            ("gpt-6.3-astra", "openai", "claude-fable-5-2", "anthropic"),
            ("gpt-6.3-astra", "openai", "gpt-6.3-astra", "anthropic"),
            ("gpt-6.3-astra", "openai", "anthropic/gpt-6.3-astra", "openai"),
            ("gpt-6.3-astra", "openai", "provider-gw/gpt-6.3-astra", "openai"),
        )
        for top_m, top_f, doc_m, doc_f in conflict_cases:
            with self.subTest(conflict=(top_m, top_f, doc_m, doc_f)):
                run_res = vm_adapter.RunResult(
                    "exited", exit_code=0, actual_model=top_m, actual_family=top_f
                )
                _, _, conflict = vm_adapter._extract_vm_writer_identity(
                    run_res, {"actual_model": doc_m, "actual_family": doc_f}
                )
                self.assertTrue(conflict)

        # Direct check: keyless_entry._resolve_report_identity never reparses clipped output_b64 tail
        # and requires assistant_model_seen=True before identity can pass.
        ke = _load_keyless_entry_module()
        import base64
        clipped_b64 = base64.b64encode(b'{"type":"result","model":"gpt-6.3-astra"}\n').decode("ascii")
        self.assertEqual(
            ke._resolve_report_identity({"output_b64": [clipped_b64, ""]}),
            (None, None, VM_WRITER_IDENTITY_MISSING),
        )
        self.assertEqual(
            ke._resolve_report_identity({"observed_models": ["gpt-6.3-astra"]}),
            (None, None, VM_WRITER_IDENTITY_MISSING),
        )
        self.assertEqual(
            ke._resolve_report_identity({"actual_model": "gpt-6.3-astra", "actual_family": "openai"}),
            (None, None, VM_WRITER_IDENTITY_MISSING),
        )
        self.assertEqual(
            ke._resolve_report_identity({"observed_models": ["gpt-6.3-astra"], "assistant_model_seen": True}),
            ("gpt-6.3-astra", "openai", None),
        )
        self.assertEqual(
            ke._resolve_report_identity({"observed_models": ["gpt-6.3-astra", "claude-fable-5-2"]}),
            (None, None, VM_WRITER_IDENTITY_MISMATCH),
        )
        self.assertEqual(
            ke._resolve_report_identity({"observed_models": ["gpt-6.3-astra"], "identity_conflict": True}),
            (None, None, VM_WRITER_IDENTITY_MISMATCH),
        )
        self.assertEqual(
            ke._resolve_report_identity({"observed_models": ["gpt-6.3-astra"], "identity_truncated": True}),
            (None, None, VM_WRITER_IDENTITY_MISSING),
        )

    def test_vm_adapter_rejects_omitted_mismatched_and_conflicting_receipt_and_releases(self) -> None:
        cases = (
            (
                "omitted_identity_not_copied",
                {"status": "exited", "exit_code": 0},
                {},
                VM_WRITER_IDENTITY_MISSING,
            ),
            (
                "wrong_family_claude_for_gpt",
                {"status": "exited", "exit_code": 0, "actual_model": "claude-fable-5-2", "actual_family": "anthropic"},
                {"actual_model": "claude-fable-5-2", "actual_family": "anthropic"},
                VM_WRITER_IDENTITY_MISMATCH,
            ),
            (
                "wrong_model_same_family_gpt_sol",
                {"status": "exited", "exit_code": 0, "actual_model": "gpt-6.2-sol", "actual_family": "openai"},
                {"actual_model": "gpt-6.2-sol", "actual_family": "openai"},
                VM_WRITER_IDENTITY_MISMATCH,
            ),
            (
                "top_level_vs_stdout_proof_conflict",
                {"status": "exited", "exit_code": 0, "actual_model": "gpt-6.3-astra", "actual_family": "openai"},
                {"actual_model": "gpt-6.2-sol", "actual_family": "openai"},
                VM_WRITER_IDENTITY_MISMATCH,
            ),
        )
        for label, run_out, proof_extra, expected_reason in cases:
            with self.subTest(case=label):
                self._reset_bare_refs()
                (self.entry_dir / "calls.jsonl").unlink(missing_ok=True)
                self._set_scenario(
                    {
                        "acquire": {"rc": 0, "out": {"status": "leased", "handle": "vm-h1"}},
                        "run": {"rc": 0, "stage_patch": SYNTH_PATCH, "proof_extra": proof_extra, "out": run_out},
                        "release": {"rc": 0, "out": {"status": "released"}},
                    }
                )
                spec_file = self.root / f"spec-{label}.md"
                spec_file.write_text("Bounded synthetic spec: make answer() return 42.\n", encoding="utf-8")
                lease_adapter = vm_adapter.VMLeaseAdapter(config_dir=self.config_dir)
                writer = vm_adapter.VMWriterAdapter(lease_adapter=lease_adapter)
                attempt = Attempt("instabox-vm", "task-1", 1, self.base_sha, NOW + 600.0, NOW, "tok-1")
                res = writer.execute(
                    attempt,
                    task={"type": "implement", "verify_commands": list(VERIFY), "data_level": "normal"},
                    branch_out="workro/task-1",
                    base_repo=self.repo_dir,
                    push_url=self.bare.as_uri(),
                    writer_spec=str(spec_file),
                    owned_files=("src/app.py",),
                    now_fn=lambda: NOW + 1.0,
                    expected_model="gpt-6.3-astra",
                    expected_family="openai",
                    require_identity=True,
                )
                self.assertEqual((res.status, res.reason, res.released), ("failed", expected_reason, True), res)
                self.assertIsNone(res.delivery)
                self.assertIsNone(res.receipt)
                self.assertEqual(self._verbs(), ["acquire", "run", "release"])
                self.assertEqual(self.git(self.bare, "for-each-ref", "refs/heads/workro"), "")

                # Verify routed model & family flags were propagated to both acquire and run.
                calls = self._calls()
                for verb_idx in (0, 1):
                    argv = calls[verb_idx]["argv"]
                    self.assertEqual(argv[argv.index("--expected-model") + 1], "gpt-6.3-astra")
                    self.assertEqual(argv[argv.index("--expected-family") + 1], "openai")

    def test_execute_vm_free_writer_defense_in_depth_refuses_and_releases_unconsumed_lease(self) -> None:
        cases = (
            ("missing_actual_identity", None, None, VM_WRITER_IDENTITY_MISSING),
            ("empty_actual_family", "gpt-6.3-astra", "", VM_WRITER_IDENTITY_MISSING),
            ("wrong_family_claude", "claude-fable-5-2", "anthropic", VM_WRITER_IDENTITY_MISMATCH),
            ("wrong_model_gpt_sol", "gpt-6.2-sol", "openai", VM_WRITER_IDENTITY_MISMATCH),
        )
        for label, actual_model, actual_family, expected_reason in cases:
            with self.subTest(case=label):
                ledger = self._new_ledger()
                self._set_scenario(
                    {
                        "release": {"rc": 0, "out": {"status": "released"}},
                    }
                )
                fake_delivery = vm_adapter.VMDeliveryResult(ok=True, branch="workro/task-1", sha="a" * 40)
                fake_lease = Lease(
                    attempt_token="tok-def",
                    plane=vm_adapter.VM_PLANE,
                    holder="vm-leaked-handle",
                    expires_at=NOW + 600.0,
                )

                def fake_execute(self_writer, attempt, **kwargs):
                    self.assertEqual(kwargs["expected_model"], "gpt-6.3-astra")
                    self.assertEqual(kwargs["expected_family"], "openai")
                    self.assertIs(kwargs["require_identity"], True)
                    if kwargs.get("on_submit"):
                        err = kwargs["on_submit"]()
                        self.assertIsNone(err)
                    return vm_adapter.VMWriterResult(
                        status="succeeded",
                        reason="ok",
                        vm_task_id="task-1-a1-f1",
                        delivery=fake_delivery,
                        contract_lease=fake_lease,
                        released=False,
                        actual_model=actual_model,
                        actual_family=actual_family,
                    )

                with patch.object(vm_adapter.VMWriterAdapter, "execute", fake_execute):
                    res = remote_dispatch.execute_remote(
                        self._dispatch_record(model="gpt-6.3-astra", family="openai"),
                        placement=VM_FREE,
                        ledger=ledger,
                        config_dir=self.config_dir,
                        handover={"node": "impl-1", "data_level": "normal", "acceptance": list(VERIFY)},
                        now=NOW,
                    )
                self.assertEqual((res.status, res.reason), ("failed", expected_reason), res)
                self.assertIsNone(res.receipt)
                # Unconditional release verified on unconsumed lease handle!
                self.assertEqual(self._verbs(), ["release"])
                self.assertEqual(self._calls()[0]["argv"], ["release", "vm-leaked-handle"])
                events = ledger.read_events()
                for ev in events:
                    self.assertEqual(validate_event(ev), ev)
                self.assertFalse(any(ev.get("type") == "receipt" and ev.get("status") == "completed" for ev in events))
                self.assertEqual(count_inflight_dispatches(events), 0)

        # Local-only repo (acme/local-app) remains strictly refused with zero VM calls.
        ledger = self._new_ledger()
        res_local = remote_dispatch.execute_remote(
            self._dispatch_record(model="gpt-6.3-astra", family="openai", repo=self.LOCAL_REPO),
            placement=VM_FREE,
            ledger=ledger,
            config_dir=self.config_dir,
            handover={"node": "impl-1", "data_level": "normal", "acceptance": list(VERIFY)},
            now=NOW,
        )
        self.assertEqual((res_local.status, res_local.submitted), ("rejected", False))
        self.assertEqual(self._verbs(), [])

    def test_verify_env_allowlist_and_single_slot_sqlite_and_outer_cap_untouched(self) -> None:
        # 1. Verify-env allowlist (vm_unsuitable_verify_env) remains strict.
        suit = vm_adapter.check_vm_suitability(
            {"type": "implement", "verify_commands": ["docker compose up"], "data_level": "normal"}
        )
        self.assertFalse(suit.suitable)
        self.assertEqual(suit.reason, "vm_unsuitable_verify_env")

        ledger = self._new_ledger()
        res = remote_dispatch.execute_remote(
            self._dispatch_record(model="gpt-6.3-astra", family="openai"),
            placement=VM_FREE,
            ledger=ledger,
            config_dir=self.config_dir,
            handover={"node": "impl-1", "data_level": "normal", "acceptance": ["pytest tests/"]},
            now=NOW,
        )
        self.assertEqual((res.status, res.submitted, res.reason), ("rejected", False, "vm_unsuitable_verify_env"))
        self.assertEqual(self._verbs(), [])

        # 2. 1-slot SQLite CHECK (id = 1) remains enforced in keyless_entry.py.
        ke = _load_keyless_entry_module()
        schema_sql = "\n".join(ke._SCHEMA_STMTS)
        self.assertEqual(schema_sql.count("id INTEGER PRIMARY KEY CHECK (id = 1)"), 3)
        conn = sqlite3.connect(":memory:")
        try:
            for stmt in ke._SCHEMA_STMTS:
                conn.execute(stmt)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO slot (id, handle, correlation_id, provider, account, vm_id, mode, state, "
                    "owner_pid, owner_token, created_at_epoch, max_runtime_s, correlation_key_supported) "
                    "VALUES (2, 'h2', 'workro-0123456789abcdef0123456789abcdef', 'fakeprov', 'acct-1', "
                    "'vm-2', 'A', 'leased', 1, 'tok', 1700000000, 600, 1)"
                )
        finally:
            conn.close()

        # 3. Outer cap 2 (slots.total >= 2 refuses acquire without calling create).
        with tempfile.TemporaryDirectory(prefix="workro-cap2-") as td:
            cap_root = Path(os.path.realpath(td))
            prov_cfg = _default_provider_cfg()
            prov_cfg["slots"] = {"total": 2, "labeled": 2, "unlabeled": 0}
            provider, _, prov_state = _write_fake_provider(cap_root, prov_cfg)
            cap_env = {
                **_repo_env(cap_root, existing_repo=True),
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(cap_root),
                "TMPDIR": str(cap_root),
                "VM_STATE": str(cap_root / "vm"),
                "WORKRO_CONFIG_DIR": str(self.config_dir),
                "PROVIDER_CMD": str(provider),
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SHIM_PATH),
                    "acquire",
                    "--vm-writer",
                    "--task-id",
                    "task-1-a1-f1",
                    "--expected-model",
                    "gpt-6.3-astra",
                    "--expected-family",
                    "openai",
                ],
                env=cap_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 3, proc.stderr)
            doc = json.loads(proc.stdout)
            self.assertEqual((doc["status"], doc["reason"]), ("cooling_down", "pool_saturated"))
            actions = [r["argv"][1] for r in _read_provider_calls(prov_state) if len(r["argv"]) > 1]
            self.assertIn("slots", actions)
            self.assertNotIn("create", actions)


if __name__ == "__main__":
    unittest.main()
