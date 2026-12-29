"""Shared builders for CLI and workro-run tests.

No TestCase subclasses and no test_* functions, so unittest discovery ignores
this module.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import subprocess

from workro.readings import DEFAULT_PLACEMENT_EXEC_HOST


CLI_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cli"
PLAN_SHA = "a" * 64
SSH_STUB = ('#!/bin/sh\nfor arg do command=$arg; done\n'
            'if [ "$command" = "cat /proc/loadavg" ]; then printf "0.5 0.5 0.5\\n"; exit 0; fi\n'
            'exec /bin/sh -c "$command"\n')


def load_cli_json(name: str):
    return json.loads((CLI_FIXTURES / name).read_text(encoding="utf-8"))


def load_cli_config_snapshot(*, stamp: bool = False):
    config = load_cli_json("config.json")
    snapshot = load_cli_json("snapshot.json")
    if stamp:
        snapshot["taken_at"] = datetime.now(timezone.utc).isoformat()
    snapshot["remote_load"] = {"host": "remote-a", "state": "ok", "load_1m": 0.5,
                               "taken_at": snapshot["taken_at"], "reason": None}
    return config, snapshot


def readings_without_valid():
    from tests.replay_helpers import REPLAY_READINGS_MAP

    return {key: value for key, value in REPLAY_READINGS_MAP.items() if key != "valid"}


def write_config_fragments(root, config) -> None:
    root = Path(root)
    for name, doc in (
        ("routing", config.get("routing", {})),
        ("lanes", config.get("lanes", {})),
        ("limits", config.get("limits", {})),
        ("readings-map", readings_without_valid()),
    ):
        (root / f"{name}.json").write_text(json.dumps(doc))


def impl_node(node_id, files, *, hard_deps=(), risk="small", plan_sha, approval="approval-1", data=None):
    return {
        "id": node_id,
        "type": "implement",
        "risk": risk,
        "hard_deps": list(hard_deps),
        "owned_files": list(files),
        "source": {"plan_sha256": plan_sha, "approval": approval},
        "data": {} if data is None else data,
    }


def review_node(node_id, hard_deps, *, risk="small", review_of=None, owned_files=(), writer=None, data=None):
    node = {"id": node_id, "type": "review", "risk": risk, "hard_deps": list(hard_deps)}
    if review_of is not None:
        node["review_of"] = review_of
    node["owned_files"] = list(owned_files)
    node["data"] = {} if data is None else data
    if writer is not None:
        node["writer"] = writer
    return node


def verified_writer(family="google"):
    return {
        "actual_family": family,
        "verified": True,
        "verified_by": "ledger",
        "status": "verified",
    }


def workro_remote(*, placement="remote", supported=True, **extra):
    doc = {"impl_placement": placement}
    if supported is not None:
        doc["remote_supported"] = supported
    doc.update(extra)
    return doc


def git_identity_env(home, *, isolate_config: bool = False) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "workro-test",
        "GIT_AUTHOR_EMAIL": "workro-test.invalid",
        "GIT_COMMITTER_NAME": "workro-test",
        "GIT_COMMITTER_EMAIL": "workro-test.invalid",
    }
    if isolate_config:
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    return env


def ensure_bare(bare: Path) -> None:
    if not bare.exists():
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)


def plane_limits(*, external_procs=9999, local_workers=None, plane=None):
    return {
        "freshness_s": {"value": 600, "source": "default-unsourced"},
        "placement_exec_host": {"value": dict(DEFAULT_PLACEMENT_EXEC_HOST), "source": "fixture"},
        "local_workers": {"value": list(local_workers or [2, 3]), "source": "default-unsourced"},
        "plane_caps": {"value": dict(plane or {"cloud": 3, "remote": 3, "vm": 3, "local": 3})},
        "external_procs": {"value": external_procs, "source": "default-unsourced"},
    }


def any_stages():
    return [
        {"name": "build", "placement_constraint": "any"},
        {"name": "review", "placement_constraint": "any"},
    ]


def policy_docs(repo_key, *, local_only=False, repo_class="normal"):
    from workro.policy import policy_digest

    legacy = {"repos": {repo_key: {"local_only": local_only, "repo_class": repo_class}}}
    repo_pol = {
        "version": 1,
        "repos": {repo_key: {"local_only": local_only, "repo_class": repo_class}},
        "legacy_policy": legacy,
    }
    repo_pol["sha256"] = policy_digest(repo_pol)
    return legacy, repo_pol


def cloud_local_exec(repo_key, repo_dir, push_url, proj_id, script, wait_timeout_s):
    return {
        "repos": {repo_key: str(repo_dir)},
        "repo_push_urls": {repo_key: push_url},
        "repo_selectors": {repo_key: f"id:{proj_id}"},
        "worktree_selectors": {repo_key: "new-top-level"},
        "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        "remote_dispatch": {
            "script": str(script),
            "host": "synth-remote-host",
            "worktree": f"id:wt-1::{repo_dir}",
            "where": "cloud",
            "wait_timeout_s": wait_timeout_s,
        },
    }


def write_json_docs(directory, docs) -> None:
    directory = Path(directory)
    for name, doc in docs.items():
        (directory / name).write_text(json.dumps(doc), encoding="utf-8")


def fake_dispatch_env(terminal, **fields):
    env = {"FAKE_DISPATCH_MODE": "ok", "FAKE_TERMINAL": terminal}
    env.update(fields)
    return env


def write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def materialize_e2e_operator(
    *,
    cfg_dir,
    stub_bin,
    routing,
    lanes,
    repo_key,
    repo_dir,
    push_url,
    proj_id,
    dispatch_script,
    wait_timeout_s,
    orca_state,
    gh_state,
    orca_log,
    gh_log,
    orca_doc,
    pr_url,
    python,
    src_dir,
    orca_template,
    gh_template,
    cap_script=None,
    cap_body=None,
):
    legacy, repo_pol = policy_docs(repo_key)
    write_json_docs(cfg_dir, {
        # A scoped ban: these fixtures run unrelated local claude and agy work on normal or policyless repositories.
        "routing.json": {"native_cloud_local_ban": {"cursor": ["replay"]}, **routing},
        "lanes.json": lanes,
        "limits.json": plane_limits(),
        "readings-map.json": readings_without_valid(),
        "local-exec.json": cloud_local_exec(repo_key, repo_dir, push_url, proj_id, dispatch_script, wait_timeout_s),
        "legacy-policy.json": legacy,
        "config.json": {"legacy_repo_policy_path": "legacy-policy.json"},
        "repo-policy.json": repo_pol,
    })
    if cap_script is not None and cap_body is not None:
        write_exec(cap_script, cap_body)
    orca_state.write_text(json.dumps(orca_doc), encoding="utf-8")
    gh_state.write_text(json.dumps({"pr_url": pr_url}), encoding="utf-8")
    write_exec(stub_bin / "orca", orca_template.format(
        python=python, src_dir=str(src_dir), state_file=str(orca_state), log_file=str(orca_log),
    ))
    write_exec(stub_bin / "gh", gh_template.format(python=python, state_file=str(gh_state), log_file=str(gh_log)))
    write_exec(stub_bin / "ssh", SSH_STUB)


def submit_event(node, sample_ref, *, attempt=1, fence=1, timestamp=1, placement="local_orca_worker", family=None, **extra):
    event = {
        "type": "submit",
        "node": node,
        "attempt": attempt,
        "fence": fence,
        "timestamp": timestamp,
        "placement": placement,
        "state": "submitted",
        "status": "submitted",
        "sample_ref": sample_ref,
    }
    if family is not None:
        event["family"] = family
    event.update(extra)
    return event


def receipt_event(node, sample_ref, *, attempt=1, fence=1, timestamp=2, placement=None, family=None, state="completed", status="completed", exit_code=0, **extra):
    event = {
        "type": "receipt",
        "node": node,
        "attempt": attempt,
        "fence": fence,
        "timestamp": timestamp,
    }
    if placement is not None:
        event["placement"] = placement
    event["state"] = state
    event["status"] = status
    event["exit_code"] = exit_code
    event["sample_ref"] = sample_ref
    if family is not None:
        event["family"] = family
    event.update(extra)
    return event
