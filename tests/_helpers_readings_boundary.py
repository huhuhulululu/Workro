"""Shared fixtures for tests/test_readings.py and tests/test_boundary.py.

No test_* functions and no TestCase with test methods, so discovery skips it.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Sequence

from tests.replay_helpers import REPLAY_READINGS_MAP
from workro import readings

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "readings"
PROBE_SCRIPT = REPO_ROOT / "scripts" / "probe-local.sh"
LIMITS_PATH = FIXTURES_DIR / "limits.example.json"
EXAMPLE_MAP_PATH = FIXTURES_DIR / "readings-map.example.json"

_SKIP = object()


def _fixture_text(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _parse_cap(text, now, freshness_s=600, readings_map=REPLAY_READINGS_MAP):
    """Parse capacity text with the standard lane window map unless a test opts out."""
    return readings.parse_capacity_summary(
        text, now=now, freshness_s=freshness_s, readings_map=readings_map,
    )


def _fake_runner(
    capacity_rc=0,
    capacity_out="",
    capacity_exc=None,
    orca_pages=None,
    orca_rc=0,
    orca_exc=None,
    ps_comm_out="",
    ps_args_out="",
    ps_rc=0,
    ps_exc=None,
    bash_is_capacity=False,
    record_argvs=False,
):
    """Build a deterministic command runner stub for readings.snapshot()."""
    orca_calls = []
    capacity_envs = []
    argvs = []

    def runner(argv, timeout=None, env=None):
        if record_argvs:
            argvs.append(list(argv))
        cmd_str = " ".join(argv)
        if "capacity.sh" in cmd_str or (bash_is_capacity and argv and argv[0] == "bash"):
            capacity_envs.append(dict(env or {}))
            if capacity_exc is not None:
                raise capacity_exc
            return capacity_rc, capacity_out
        if "worker-list" in argv:
            orca_calls.append(list(argv))
            if orca_exc is not None:
                raise orca_exc
            if orca_pages is not None:
                cursor = None
                if "--cursor" in argv:
                    cursor = argv[argv.index("--cursor") + 1]
                return orca_rc, orca_pages[cursor]
            return orca_rc, _fixture_text("orca_workers_active.json")
        if argv and argv[0] == "ps":
            if ps_exc is not None:
                raise ps_exc
            if "pid=,stat=,comm=" in cmd_str:
                return ps_rc, ps_comm_out
            if "pid=,args=" in cmd_str:
                return ps_rc, ps_args_out
        raise AssertionError("Unexpected command invocation: %r" % (argv,))

    runner.orca_calls = orca_calls
    runner.capacity_envs = capacity_envs
    runner.argvs = argvs
    return runner


def ps_runner(**kwargs):
    """fake runner whose ps(1) answers are the checked-in comm/args fixtures."""
    kwargs.setdefault("ps_comm_out", _fixture_text("ps_comm.txt"))
    kwargs.setdefault("ps_args_out", _fixture_text("ps_args.txt"))
    return _fake_runner(**kwargs)


def forbid_bash(inner, message, calls=None):
    """Delegate to inner, recording argv and refusing a capacity-script bash invocation."""
    def runner(argv, timeout=None, env=None):
        if calls is not None:
            calls.append(list(argv))
        if argv and argv[0] == "bash":
            raise AssertionError(message)
        return inner(argv, timeout=timeout, env=env)

    return runner


def readings_map(lanes, *, providers=None, valid=True, include_valid=True):
    """Build the in-memory readings map used by parse and snapshot tests."""
    data = {"lanes": lanes, "providers": {} if providers is None else providers}
    if include_valid:
        data["valid"] = valid
    return data


def flat_limits(freshness_s=600, local_workers=(2, 3), external_procs=12):
    return {
        "freshness_s": freshness_s,
        "local_workers": list(local_workers),
        "external_procs": external_procs,
    }


def wrapped_limits(freshness_s=600, local_workers=(2, 3), external_procs=12, source=None):
    """limits.json object form. source=None keeps {value}; a string adds source."""
    def wrap(value):
        item = {"value": value}
        if source is not None:
            item["source"] = source
        return item

    return {
        "freshness_s": wrap(freshness_s),
        "local_workers": wrap(list(local_workers)),
        "external_procs": wrap(external_procs),
    }


def review_rating(model, *, rating_id, priority, group="openai", family="openai", agent="codex"):
    """One routing rating row. Repeated catalog rows differ only by id, model, and priority."""
    return {
        "id": rating_id,
        "source": "owner line",
        "task_type": "review",
        "agent": agent,
        "family": family,
        "group": group,
        "model": model,
        "effort": "high",
        "priority": priority,
    }


def codex_local_lane():
    """The single live codex lane used by the snapshot-then-route fixture."""
    return {
        "stages": [{"name": "review", "placement_constraint": "any"}],
        "lanes": [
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
                "probe": "entry connectivity",
            },
        ],
    }


def ledger_verified_writer(family="google"):
    return {
        "actual_family": family,
        "verified": True,
        "verified_by": "ledger",
        "status": "verified",
    }


def review_node(*, node_id, repo, writer_family="google", task_local_only=True):
    return {
        "id": node_id,
        "type": "review",
        "risk": "normal",
        "repo": repo,
        "stages": [{"name": "review"}],
        "data": {"repo_class": "normal", "task_local_only": task_local_only, "no_model_read": []},
        "writer": ledger_verified_writer(writer_family),
    }


@contextmanager
def workro_config_env(path) -> Iterator[None]:
    """Point WORKRO_CONFIG_DIR at path and restore the previous value."""
    old = os.environ.get("WORKRO_CONFIG_DIR")
    os.environ["WORKRO_CONFIG_DIR"] = str(path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("WORKRO_CONFIG_DIR", None)
        else:
            os.environ["WORKRO_CONFIG_DIR"] = old


def run_gateway_snapshot(limits_path, quota, now, local_runner):
    """Install a stub gateway, drop WORKRO_CAPACITY_SCRIPT, and snapshot."""
    from unittest.mock import patch

    cfg = Path(limits_path).parent
    gateway = cfg / "gw-bin"
    gateway.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gateway.chmod(0o755)
    (cfg / "config.json").write_text(
        json.dumps({"gateway_cmd": str(gateway)}), encoding="utf-8",
    )
    calls: List[list] = []

    def gw_runner(argv, timeout_s, max_output_bytes, env):
        calls.append(list(argv))
        return (0, quota, None) if "quota" in argv else (1, "", "unused")

    cleaned = dict(os.environ)
    cleaned.pop("WORKRO_CAPACITY_SCRIPT", None)
    with patch.dict(os.environ, cleaned, clear=True):
        snap = readings.snapshot(
            limits_path=limits_path,
            now=now,
            run_cmd=local_runner,
            gateway_runner=gw_runner,
        )
    return snap, calls


def assert_account_row(
    test,
    acct,
    *,
    state,
    family=_SKIP,
    paid=_SKIP,
    windows=_SKIP,
    reset_at=_SKIP,
    not_enough=False,
):
    """Replay one account's original field assertions. Skipped fields are not checked."""
    if not_enough:
        test.assertNotEqual(acct["state"], "enough")
    test.assertEqual(acct["state"], state)
    if family is not _SKIP:
        test.assertEqual(acct["family"], family)
    if paid is True:
        test.assertTrue(acct["paid"])
    elif paid is False:
        test.assertFalse(acct["paid"])
    if windows is not _SKIP:
        test.assertEqual(acct["windows"], windows)
    if reset_at is not _SKIP:
        if reset_at is None:
            test.assertIsNone(acct["reset_at"])
        else:
            test.assertEqual(acct["reset_at"], reset_at)


def _make_fake_orca(tmpdir, wait_rc=0, status_ok=True):
    log_file = Path(tmpdir) / "orca.log"
    script = Path(tmpdir) / "fake-orca"
    status_json = (
        '{"ok":true,"result":{"app":{"running":true},"graph":{"state":"ready"}}}'
        if status_ok
        else '{"ok":false,"error":"runtime_unavailable"}'
    )
    script.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "%s"\n'
        'case "$*" in\n'
        '  *"status"*)\n'
        "    printf '%s\\n'\n"
        '    [ "%s" = "True" ] && exit 0 || exit 1\n'
        "    ;;\n"
        '  *"worker-list"*)\n'
        '    printf \'{"ok":true,"result":{"workers":[]}}\\n\'\n'
        "    exit 0\n"
        "    ;;\n"
        '  *"terminal create"*)\n'
        '    printf \'{"ok":true,"result":{"terminal":{"handle":"term_probe_fake_1"}}}\\n\'\n'
        "    exit 0\n"
        "    ;;\n"
        '  *"terminal wait"*)\n'
        '    printf \'{"ok":true,"result":{"wait":{"satisfied":true,"status":"exited","exitCode":%d}}}\\n\'\n'
        "    exit %d\n"
        "    ;;\n"
        '  *"terminal close"*)\n'
        '    printf \'{"ok":true,"result":{"close":{"ptyKilled":true}}}\\n\'\n'
        "    exit 0\n"
        "    ;;\n"
        "  *)\n"
        '    echo "unexpected: $*" >&2\n'
        "    exit 2\n"
        "    ;;\n"
        "esac\n" % (log_file, status_json, str(status_ok), wait_rc, wait_rc),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log_file


def run_probe_local(tmpdir, *, wait_rc=0, status_ok=True, date="2026-12-09"):
    """Run scripts/probe-local.sh against the fake Orca CLI and return its outputs."""
    _make_fake_orca(tmpdir, wait_rc=wait_rc, status_ok=status_ok)
    log_file = Path(tmpdir) / "orca.log"
    out_md = Path(tmpdir) / ("local-%s.md" % date)
    env = dict(os.environ, ORCA_CLI_COMMAND=str(Path(tmpdir) / "fake-orca"))
    proc = subprocess.run(
        ["bash", str(PROBE_SCRIPT), "--date", date, "--output", str(out_md)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
    )
    content = out_md.read_text(encoding="utf-8") if out_md.exists() else ""
    calls = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    return proc, out_md, content, calls


@contextmanager
def temp_repo(*, realpath=False) -> Iterator[Path]:
    """Temporary directory used as a synthetic repository root."""
    with tempfile.TemporaryDirectory() as td:
        yield Path(os.path.realpath(td) if realpath else td)


def write_rel(root: Path, rel: str, content: str) -> Path:
    target = Path(root) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def git_ls_files(repo_root: Path, extra_args: Sequence[str]) -> Optional[List[Path]]:
    """git ls-files -z paths, or None when git is absent or the command fails."""
    if not (repo_root / ".git").exists():
        return None
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z", *extra_args],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    files: List[Path] = []
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        rel = Path(raw.decode("utf-8", errors="surrogateescape"))
        full = repo_root / rel
        if not full.is_dir():
            files.append(rel)
    return sorted(set(files))


def assert_rule_hit(test, hits, rule: str) -> None:
    test.assertTrue(any(rule in hit for hit in hits), hits)


def cursor_models_map() -> Dict[str, Any]:
    return readings_map({"cursor": {"group": "group-c", "required_windows": ["cursor_models"]}})


def cursor_routing() -> Dict[str, Any]:
    return {
        "groups": ["group-c"],
        "group_members": {},
        "account_windows": {
            "subscription": {"required": ["5h", "7d"], "optional": ["30d"]},
            "paid": {"required": [], "optional": ["5h", "7d", "30d"]},
        },
    }
