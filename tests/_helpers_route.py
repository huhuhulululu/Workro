"""Shared synthetic fixtures for the route test modules.

Builders return the same dict shapes the tests used to inline. Assertion
values stay at the call site.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from tests import config_test_dir
from workro.policy import policy_digest
from workro.route import _load_catalog_model_tiers
from workro.types import VALID_FAMILIES

_UNSET = object()
ROUTE_NOW = "2026-12-09T12:00:00Z"


def verified_writer(family):
    return {
        "actual_family": family,
        "verified": True,
        "verified_by": "ledger",
        "status": "verified",
    }


def repo_policy(repos):
    policy = {
        "version": 1,
        "repos": {name: dict(entry) for name, entry in repos.items()},
        "legacy_policy": {
            "repos": {name: dict(entry) for name, entry in repos.items()},
        },
    }
    policy["sha256"] = policy_digest(policy)
    return policy


def bundle_repo_policy(repos):
    policy = {
        "version": 1,
        "repos": repos,
        "legacy_policy": {"repos": {name: dict(entry) for name, entry in repos.items()}},
    }
    policy["sha256"] = policy_digest(policy)
    return policy


def fixed_sha_policy(repos, *, sha=None):
    return {
        "version": 1,
        "sha256": "a" * 64 if sha is None else sha,
        "repos": repos,
    }


def digested_policy(repos, *, legacy=None, blank_sha=False):
    policy = {"version": 1, "repos": repos}
    if blank_sha:
        policy["sha256"] = ""
    if legacy is not None:
        policy["legacy_policy"] = legacy
    policy["sha256"] = policy_digest(policy)
    return policy


def limits(*, freshness_s=600, local_workers=None, plane_caps=None, external_procs=12, extra=None):
    doc = {
        "freshness_s": {"value": freshness_s},
        "local_workers": {"value": [2, 3] if local_workers is None else list(local_workers)},
        "plane_caps": {
            "value": {"cloud": 3, "remote": 3, "vm": 3, "local": 3} if plane_caps is None else plane_caps,
        },
        "external_procs": {"value": external_procs},
    }
    if extra:
        doc.update(extra)
    return doc


def node_data(**overrides):
    data = {"repo_class": "normal", "task_local_only": False, "no_model_read": []}
    data.update(overrides)
    return data


def rating(rid, *, task_type, agent, family, group, model, effort="high", priority=0, source="owner line", **extra):
    row = {
        "id": rid,
        "source": source,
        "task_type": task_type,
        "agent": agent,
        "family": family,
        "group": group,
        "model": model,
        "effort": effort,
        "priority": priority,
    }
    row.update(extra)
    return row


def lane(
    lane_id,
    *,
    agent,
    placement="local",
    priority=0,
    key="direct",
    status="live",
    account_lane=_UNSET,
    entry="entry",
    submit_point="submit",
    reject_codes=_UNSET,
    probe="probe",
    **extra,
):
    row = {"id": lane_id, "agent": agent}
    if account_lane is not _UNSET:
        row["account_lane"] = account_lane
    if reject_codes is _UNSET:
        codes = [17]
    elif isinstance(reject_codes, tuple):
        codes = list(reject_codes)
    else:
        codes = reject_codes
    row.update({
        "placement": placement,
        "priority": priority,
        "key": key,
        "status": status,
        "entry": entry,
        "submit_point": submit_point,
        "reject_codes": codes,
        "probe": probe,
    })
    row.update(extra)
    return row


def account(name, *, lane, family, group, paid=False, state="enough", windows=None, **extra):
    row = {
        "lane": lane,
        "account": name,
        "family": family,
        "group": group,
        "paid": paid,
        "state": state,
        "windows": {"5h": 80, "7d": 80} if windows is None else windows,
    }
    row.update(extra)
    return row


def orca_remote(*, agents, environment="remote-a-env", command="orca", enabled=True,
                repo="example/repo", selector="id:proj-r1", name="Workro", email="workro@localhost"):
    return {
        "enabled": enabled,
        "command": command,
        "environment": environment,
        "agents": list(agents),
        "repo_selectors": {repo: selector},
        "worker_identity": {"name": name, "email": email},
    }


def make_rating(
    rating_id,
    *,
    task_type="implement",
    agent="agent-a",
    family=None,
    group="grp-a",
    model="model-m1",
    effort="high",
    priority=0,
    source="benchmark",
):
    if family is None:
        family = sorted(VALID_FAMILIES)[0]
    return {
        "id": rating_id,
        "source": source,
        "task_type": task_type,
        "agent": agent,
        "family": family,
        "group": group,
        "model": model,
        "effort": effort,
        "priority": priority,
    }


def make_lane(
    lane_id,
    *,
    agent="agent-a",
    account_lane=None,
    placement="local",
    priority=0,
    key="direct",
    status="live",
    paused=None,
    paused_until=None,
):
    row = {
        "id": lane_id,
        "agent": agent,
        "account_lane": account_lane if account_lane is not None else agent,
        "placement": placement,
        "priority": priority,
        "key": key,
        "status": status,
        "entry": "synth-entry",
        "submit_point": "synth-submit",
        "reject_codes": [17],
        "probe": "synth-probe",
        "source": "measured",
    }
    if paused is not None:
        row["paused"] = paused
    if paused_until is not None:
        row["paused_until"] = paused_until
    return row


def make_account(
    account_name,
    *,
    lane="agent-a",
    family=None,
    group="grp-a",
    paid=False,
    state="enough",
    windows=None,
    cooldown_until=None,
    reset_at=None,
):
    if family is None:
        family = sorted(VALID_FAMILIES)[0]
    return {
        "lane": lane,
        "account": account_name,
        "family": family,
        "group": group,
        "paid": paid,
        "state": state,
        "windows": {"5h": 80, "7d": 80} if windows is None else windows,
        "cooldown_until": cooldown_until,
        "reset_at": reset_at,
    }


def make_node(
    node_id="node-s1",
    *,
    task_type="implement",
    risk="normal",
    repo="org-a/repo-open",
    stage="work",
    data_level=None,
    writer=None,
    remote_repo=None,
):
    node = {
        "id": node_id,
        "type": task_type,
        "risk": risk,
        "repo": repo,
        "stages": [{"name": stage}],
        "data": node_data(),
    }
    if data_level is not None:
        node["data_level"] = data_level
    if writer is not None:
        node["writer"] = writer
    if remote_repo is not None:
        node["remote_repo"] = remote_repo
    return node


def build_env(
    ratings,
    lanes,
    accounts,
    *,
    groups=None,
    group_members=None,
    paid_accounts=None,
    account_windows=None,
    agent_placement_bans=None,
    repos=None,
    stages=None,
    key_allow=None,
    local=None,
    taken_at=ROUTE_NOW,
    freshness_s=600,
    readings_map=None,
):
    if groups is None:
        groups = {}
        for item in ratings:
            groups.setdefault(item["group"], [])
            if item["family"] not in groups[item["group"]]:
                groups[item["group"]].append(item["family"])
        for item in accounts:
            grp = item.get("group")
            fam = item.get("family")
            if isinstance(grp, str) and fam in VALID_FAMILIES:
                groups.setdefault(grp, [])
                if fam not in groups[grp]:
                    groups[grp].append(fam)
    if group_members is None:
        group_members = {}
        for item in accounts:
            if item.get("paid") is False and isinstance(item.get("group"), str):
                group_members.setdefault(item["group"], [])
                if item["account"] not in group_members[item["group"]]:
                    group_members[item["group"]].append(item["account"])
    if readings_map is None:
        lane_specs = {}
        for item in accounts:
            lane_name = item.get("lane")
            if isinstance(lane_name, str) and lane_name not in lane_specs:
                lane_specs[lane_name] = {"required_windows": ["5h", "7d"]}
        readings_map = {"lanes": lane_specs, "providers": {}, "valid": True}

    routing = {
        "ratings": ratings,
        "groups": groups,
        "group_members": group_members,
    }
    catalog_tiers = _load_catalog_model_tiers() or {}
    synthetic_tiers = {
        item["model"]: "L"
        for item in ratings
        if isinstance(item, dict)
        and isinstance(item.get("model"), str)
        and item["model"].strip()
        and item["model"] not in catalog_tiers
    }
    if synthetic_tiers:
        routing["model_tiers"] = synthetic_tiers
    if paid_accounts is not None:
        routing["paid_accounts"] = paid_accounts
    if account_windows is not None:
        routing["account_windows"] = account_windows
    if agent_placement_bans is not None:
        routing["agent_placement_bans"] = agent_placement_bans

    config = {
        "routing": routing,
        "lanes": {
            "stages": stages if stages is not None else [{"name": "work", "placement_constraint": "any"}],
            "lanes": lanes,
        },
        "repo_policy": repo_policy(
            repos if repos is not None else {"org-a/repo-open": {"local_only": False}}
        ),
        "limits": limits(freshness_s=freshness_s, extra={"placement_exec_host": {"value": {
            "remote-a": "remote-a", "agy_cloud": "remote-a",
            "remote-x": "fixture-off-host", "remote-y": "fixture-off-host",
            "cloud-x": "fixture-off-host", "cloud-y": "fixture-off-host",
        }}}),
        "readings_map": readings_map,
    }
    snapshot = {
        "taken_at": taken_at,
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": taken_at, "reason": None},
        "accounts": accounts,
        "key_allow": [] if key_allow is None else key_allow,
        "local": {"state": "enough"} if local is None else local,
    }
    return config, snapshot


def review_delivery_env(
    *,
    now,
    node_type="review",
    risk="normal",
    writer_family="openai",
    local_state="exhausted",
    include_local_review_lanes=True,
    extra_non_local_lanes=None,
    include_second_local_family=False,
):
    ratings = [
        rating("review-agy", task_type="review", agent="agy", family="google", group="google", model="gemini-2.5-pro", priority=0),
        rating("review-codex", task_type="review", agent="codex", family="openai", group="openai", model="gpt-5.4", priority=1),
        rating("review-grok", task_type="review", agent="grok", family="xai", group="xai", model="grok-4", priority=2),
        rating("implement-agy", task_type="implement", agent="agy", family="google", group="google", model="gemini-2.5-pro", priority=0),
    ]
    lanes = [lane(
        "agy-cloud", agent="agy", account_lane="agy", placement="agy_cloud", priority=0,
        entry="scripts/cloud/agy-dispatch.sh", submit_point="remote_dispatch_invoked", probe="fixture probe",
    )]
    if extra_non_local_lanes:
        lanes.extend(extra_non_local_lanes)
    local_tail = dict(entry="orca orchestration worker-start", submit_point="dispatch accepted", probe="fixture probe", priority=3)
    if include_local_review_lanes:
        lanes.extend([
            lane("codex-local", agent="codex", account_lane="codex", placement="local", **local_tail),
            lane("grok-local", agent="grok", account_lane="grok", placement="local", **local_tail),
        ])
    groups = {"google": ["google"], "openai": ["openai"], "xai": ["xai"]}
    group_members = {"google": ["acct-c1"], "openai": ["acct-a1"], "xai": ["acct-b1"]}
    clock = dict(cooldown_until=None, reset_at=None)
    accounts = [
        account("acct-c1", lane="agy", family="google", group="google", **clock),
        account("acct-a1", lane="codex", family="openai", group="openai", **clock),
        account("acct-b1", lane="grok", family="xai", group="xai", **clock),
    ]
    if include_second_local_family:
        ratings.append(rating(
            "review-claude", task_type="review", agent="claude", family="anthropic",
            group="anthropic", model="claude-sonnet-4-6", priority=3,
        ))
        lanes.append(lane("claude-local", agent="claude", account_lane="claude", placement="local", **local_tail))
        groups["anthropic"] = ["anthropic"]
        group_members["anthropic"] = ["acct-d1"]
        accounts.append(account("acct-d1", lane="claude", family="anthropic", group="anthropic", **clock))

    legacy = {"repos": {"example/repo": {"local_only": False}}}
    stage_name = "review" if node_type == "review" else "build"
    node = {
        "id": f"n-c27-{node_type}",
        "type": node_type,
        "risk": risk,
        "repo": "example/repo",
        "stages": [{"name": stage_name}],
        "data": node_data(),
    }
    if node_type == "review":
        node["writer"] = verified_writer(writer_family)
    config = {
        "routing": {
            "ratings": ratings,
            "groups": groups,
            "group_members": group_members,
            "model_tiers": {
                "gemini-2.5-pro": "L",
                "gpt-5.4": "L",
                "grok-4": "L",
                "claude-sonnet-4-6": "L",
            },
        },
        "lanes": {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": lanes,
        },
        "repo_policy": digested_policy({"example/repo": {"local_only": False}}, legacy=legacy, blank_sha=True),
        "limits": limits(extra={"agy_claude_5h_percent": {"value": 30}}),
        "readings_map": {
            "lanes": {
                "agy": {"group": "google", "required_windows": ["5h", "7d"]},
                "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
                "grok": {"group": "xai", "required_windows": ["7d"]},
                "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
            },
            "providers": {},
            "valid": True,
        },
    }
    snapshot = {
        "taken_at": now,
        "remote_load": {"host": "remote-a", "state": "ok", "load_1m": 0.5, "taken_at": now, "reason": None},
        "accounts": accounts,
        "key_allow": [],
        "local": {
            "active_workers": 3 if local_state == "exhausted" else 1,
            "external_procs": 2,
            "state": local_state,
        },
    }
    return node, config, snapshot


def real_config_root(tmp):
    return Path(os.path.realpath(tmp))


def plant_executable(root, name, body="#!/bin/sh\nexit 0\n"):
    path = Path(root) / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def plant_json(root, name, doc):
    path = Path(root) / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def config_dir():
    return config_test_dir()


def orca_worker(dispatch_id, *, state, liveness, agent, terminal, host="local"):
    return {
        "dispatchId": dispatch_id,
        "state": state,
        "liveness": liveness,
        "agent": agent,
        "terminalState": terminal,
        "host": host,
    }


def workers_payload(workers):
    return json.dumps({"ok": True, "result": {"workers": workers}})


def capacity_ps_worker_runner(*, capacity_out, workers_json):
    def runner(argv, timeout=None, env=None):
        cmd = " ".join(argv)
        if "capacity.sh" in cmd:
            return 0, capacity_out
        if "worker-list" in argv:
            return 0, workers_json
        if argv and argv[0] == "ps":
            if "stat=,comm=" in cmd:
                return 0, "  101 S sleep\n"
            return 0, "  101 sleep 60\n"
        raise AssertionError(f"unexpected command: {argv!r}")
    return runner


def provider_row(lane_name, family, group, *, paid=False, windows=("5h", "7d")):
    return {
        "lane": lane_name,
        "family": family,
        "group": group,
        "paid": paid,
        "required_windows": windows,
    }
