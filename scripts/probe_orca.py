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

from workro import exec_local, orca_probe  # noqa: E402


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Probe local Orca CLI against Workro's dispatch contract.")
    parser.add_argument("--orca-cmd", default=None, help="Orca CLI binary (default: local-exec.json or $ORCA_CLI_COMMAND or 'orca').")
    parser.add_argument("--agent", action="append", default=[], help="Orca agent id to verify (repeatable; defaults to all contract agents).")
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

    agents = list(args.agent) if args.agent else sorted(orca_probe.VALID_ORCA_AGENTS)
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
