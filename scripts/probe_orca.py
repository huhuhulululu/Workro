#!/usr/bin/env python3
"""Live local Orca contract probe runner (invoked manually outside unittest/CI).

Calls workro.orca_probe.probe_orca_contract against the real local Orca CLI
(`orca orchestration worker-start --help` and `orca repo list --environment local --json`)
and exits 0 iff every required parameter, agent name, and configured project
registration exists.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workro import exec_local, orca_probe, policy  # noqa: E402


def _configured_orca_agents(config_dir: Optional[str]) -> List[str]:
    """Collect additional valid Orca agents configured in local-exec.json or live lanes.json."""
    extra: List[str] = []
    seen = set()

    def _add(agent_id: object) -> None:
        if orca_probe.is_valid_orca_agent(agent_id) and agent_id not in seen:
            seen.add(agent_id)
            extra.append(agent_id)

    try:
        cfg = exec_local.load_local_exec_config(config_dir=config_dir)
        for orca_agent in cfg.agents.values():
            _add(orca_agent)
    except exec_local.ExecLocalError:
        pass

    try:
        cfg_path = policy.resolve_config_dir(config_dir) / "local-exec.json"
        raw_doc = policy.read_config_object(cfg_path)
    except (policy.ConfigFileError, OSError):
        raw_doc = None
    if isinstance(raw_doc, dict):
        raw_agents = raw_doc.get("agents")
        if isinstance(raw_agents, dict):
            for orca_agent in raw_agents.values():
                _add(orca_agent)
        raw_orca = raw_doc.get("orca")
        if isinstance(raw_orca, dict) and raw_orca.get("enabled") is not False:
            raw_orca_agents = raw_orca.get("agents")
            if isinstance(raw_orca_agents, list):
                for item in raw_orca_agents:
                    _add(item)

    try:
        lanes_map = exec_local.load_lanes_config(config_dir=config_dir)
        for lane in lanes_map.values():
            if lane.status == "live" and lane.orca_agent is not None:
                _add(lane.orca_agent)
    except exec_local.ExecLocalError:
        pass

    return sorted(extra)


def resolve_required_agents(
    *,
    explicit_agents: Sequence[str] = (),
    config_dir: Optional[str] = None,
) -> List[str]:
    """Return required Orca agents: explicit --agent list, or core defaults plus configured agents."""
    if explicit_agents:
        return list(explicit_agents)
    required = set(orca_probe.DEFAULT_REQUIRED_ORCA_AGENTS)
    required.update(_configured_orca_agents(config_dir))
    return sorted(required)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Probe local Orca CLI against Workro's dispatch contract.")
    parser.add_argument("--orca-cmd", default=None, help="Orca CLI binary (default: local-exec.json or $ORCA_CLI_COMMAND or 'orca').")
    parser.add_argument("--agent", action="append", default=[], help="Orca agent id to verify (repeatable; defaults to core Orca agents plus any configured in local-exec.json or live lanes.json).")
    parser.add_argument("--repo", action="append", default=[], help="Orca project selector id:<id> to verify (repeatable; defaults to local-exec.json repo_selectors if present).")
    parser.add_argument("--config-dir", default=None, help="Optional WORKRO_CONFIG_DIR override.")
    args = parser.parse_args(argv)

    orca_cmd = args.orca_cmd
    repos: List[str] = list(args.repo)
    if orca_cmd is None or not repos:
        try:
            cfg = exec_local.load_local_exec_config(config_dir=args.config_dir)
            if orca_cmd is None:
                orca_cmd = cfg.orca_cmd
            if not repos:
                repos = list(cfg.repo_selectors.values())
        except exec_local.ExecLocalError:
            if orca_cmd is None:
                orca_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip() or "orca"

    agents = resolve_required_agents(explicit_agents=args.agent, config_dir=args.config_dir)
    result = orca_probe.probe_orca_contract(
        orca_cmd=orca_cmd,
        required_flags=orca_probe.REQUIRED_WORKER_START_FLAGS,
        required_agents=agents,
        required_repo_selectors=repos,
    )
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
