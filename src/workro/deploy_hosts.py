"""Deploy a merged commit to the configured hosts in order."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

from .gateway_snapshot import _run_bounded
from .policy import resolve_config_dir
from .schema import unique_object

LIMIT = 4096
RETRY_DELAYS = (10, 20, 40)
RETRY_WINDOW = 120
RETRY_REASONS = {"deploy_refused", "main_unconfirmed", "host_unconfirmed", "host_busy", "host_error", "pointer_changed"}
SHA = re.compile(r"[0-9a-f]{40}")
HASH = re.compile(r"[0-9a-f]{64}")
LABEL = re.compile(r"[a-zA-Z0-9._][a-zA-Z0-9._-]*")
REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_][a-zA-Z0-9._-]{0,99}")
REASONS = {"ok", "invalid_request", "invalid_environment", "host_error", "host_busy", "main_moved",
           "gate_reinstall_needed", "deploy_refused", "drift", "start_check_failed", "pointer_changed"}
SSH = ["ssh", "-n", "-T", "-a", "-oBatchMode=yes", "-oClearAllForwardings=yes", "-oConnectTimeout=15"]
ABSENT = object()


def configured_hosts():
    path = resolve_config_dir() / "deploy.json"
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return ABSENT
    if not stat.S_ISREG(mode) or not mode & 0o444:
        raise ValueError

    def invalid_constant(value):
        raise ValueError

    with path.open(encoding="utf-8") as stream:
        config = json.load(stream, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    if not isinstance(config, dict):
        raise ValueError
    return config.get("hosts", ABSENT)


def host_commands(hosts, commit):
    if not isinstance(hosts, list) or not hosts:
        raise ValueError
    commands, names, aliases, roots = [], set(), set(), set()
    for entry in hosts:
        if not isinstance(entry, dict):
            raise ValueError
        name = entry.get("name")
        if not isinstance(name, str) or not LABEL.fullmatch(name) or name in names:
            raise ValueError
        names.add(name)
        transport = entry.get("transport")
        if transport == "ssh" and set(entry) == {"name", "transport", "alias"}:
            alias = entry["alias"]
            if not isinstance(alias, str) or not LABEL.fullmatch(alias) or alias.lower() in aliases:
                raise ValueError
            aliases.add(alias.lower())
            cmd = [*SSH, "--", alias]
        elif transport == "local" and set(entry) == {"name", "transport", "deploy_root"}:
            root = entry["deploy_root"]
            if not isinstance(root, str) or not os.path.isabs(root):
                raise ValueError
            root = Path(root).resolve()
            info = root.stat()
            identity = (info.st_dev, info.st_ino)
            if not root.is_dir() or identity in roots:
                raise ValueError
            roots.add(identity)
            cmd = [str(root / "scripts/deploy-host.sh")]
        else:
            raise ValueError
        commands.append((name, [*cmd, "deploy", commit]))
    return commands


def checked_answer(commit, rc, output):
    unknown = dict(ok=False, reason="host_unconfirmed", commit=commit, pointer=None,
                   drift=True, start_check_enforced=False, release_sha256=None)
    if type(rc) is not int or not isinstance(output, str) or len(output) > LIMIT:
        return unknown
    try:
        line = output.removesuffix("\n")
        if "\n" in line or "\r" in line or not line.isascii():
            return unknown
        data = json.loads(line, object_pairs_hook=unique_object)
    except (ValueError, RecursionError):
        return unknown
    if not isinstance(data, dict) or data.keys() != unknown.keys() or data["commit"] != commit:
        return unknown
    if any(type(data[k]) is not bool for k in ("ok", "drift", "start_check_enforced")):
        return unknown
    for key, pattern in (("pointer", SHA), ("release_sha256", HASH)):
        value = data[key]
        if value is not None and (not isinstance(value, str) or not pattern.fullmatch(value)):
            return unknown
    reason = data["reason"]
    if not isinstance(reason, str) or reason not in REASONS:
        return unknown
    if not data["ok"] and rc != 0 and reason != "ok":
        return data
    proven = (rc == 0 and data["ok"] and reason == "ok" and data["pointer"] == commit
              and not data["drift"] and data["start_check_enforced"] and data["release_sha256"] is not None)
    return data if proven else unknown


def _check_main(repo, commit, runner):
    try:
        rc, main, error = runner(["gh", "api", "--hostname", "github.com", f"repos/{repo}/git/ref/heads/main",
                                  "--jq", ".object.sha"], 30, LIMIT)
    except (OSError, subprocess.SubprocessError):
        return "main_unconfirmed"
    if error or rc != 0 or not isinstance(main, str) or not SHA.fullmatch(main.removesuffix("\n")):
        return "main_unconfirmed"
    return None if main.removesuffix("\n") == commit else "main_moved"


def deploy_hosts(repo, commit, hosts, runner, record, *, clock=time.monotonic, pause=time.sleep):
    """Return a phase reason. runner(argv, timeout, byte_limit) returns (rc, stdout, error)."""
    if (not isinstance(repo, str) or not REPO.fullmatch(repo) or ".." in repo
            or not isinstance(commit, str) or not SHA.fullmatch(commit)):
        return "invalid_request"
    if hosts is ABSENT:
        return "stops_at_merge"
    try:
        commands = host_commands(hosts, commit)
    except (ValueError, RuntimeError, OSError):
        return "invalid_hosts"
    hashes = set()
    for name, cmd in commands:
        # The window opens at the first answer to be repeated. tries counts the calls of this host.
        origin = answer = None
        tries = 0
        for delay in (None, *RETRY_DELAYS):
            if delay is not None:
                if clock() - origin > RETRY_WINDOW:
                    break
                pause(delay)
                if clock() - origin > RETRY_WINDOW:
                    break
            reason = _check_main(repo, commit, runner)
            if reason is None:
                started = clock()
                # Safe to repeat: the command is the same, and the lock on the host answers host_busy.
                try:
                    rc, output, error = runner(cmd, 600, LIMIT)
                except (OSError, subprocess.SubprocessError):
                    rc, output, error = None, "", "unreadable"
                tries += 1
                answer = checked_answer(commit, rc, "" if error else output)
                reason = answer["reason"]
                if tries == 1 and origin is not None:
                    # A failed read of main opened the window; leave out the first deployment call.
                    origin += clock() - started
            if reason not in RETRY_REASONS:
                break
            if origin is None:
                origin = clock()
        if answer is not None:
            record(name, dict(answer, tries=tries))
        if reason != "ok":
            return reason
        hashes.add(answer["release_sha256"])
    return "ok" if len(hashes) == 1 else "release_mismatch"


def main(argv=None, runner=_run_bounded, *, clock=time.monotonic, pause=time.sleep):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args(argv)
    records = []

    def record(name, answer):
        records.append(dict(name=name, **answer))

    try:
        hosts = configured_hosts()
    except (OSError, ValueError, RecursionError):
        reason = "invalid_hosts"
    else:
        reason = deploy_hosts(args.repo, args.commit, hosts, runner, record, clock=clock, pause=pause)
    ok = reason in ("ok", "stops_at_merge")
    print(json.dumps(dict(ok=ok, reason=reason, hosts=records), separators=(",", ":")))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
