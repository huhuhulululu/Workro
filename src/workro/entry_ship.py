"""Ship reviewed child PRs in journal order, then deploy the last merge."""

import hashlib
import json
import os
import time
from pathlib import Path

from .accept_core import _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES, write_json
from .host_reservations import replay_activity
from .ledger import Ledger
from .plan_check import _spec_allowed_files

SIGNATURE_WAIT_SECONDS = 12 * 60 * 60
SIGNATURE_POLL_SECONDS = 15.0
_monotonic = time.monotonic
_sleep = time.sleep


def _signature_wait_marker(run_dir: Path, pr, head) -> Path:
    sha = _normalize_git_sha(head) or hashlib.sha256(str(head).encode("utf-8")).hexdigest()
    return run_dir / f"signature-wait-{pr}-{sha}.json"


def _await_signature(
    run_dir: Path, journal: dict, deps, repo: str, pr, head: str, risk: str, *,
    first_unmerged: bool, deadline_box: list,
    wait_seconds=None, poll_seconds=None, monotonic=None, sleep=None,
):
    marker = _signature_wait_marker(run_dir, pr, head)
    if marker.is_symlink():
        return "entry_state_unavailable"
    created = False
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        created = True
    except FileExistsError:
        pass
    except OSError:
        return "entry_state_unavailable"

    already_requested = (not created) or (first_unmerged and journal.get("reason") == "awaiting_signature")
    now_fn = _monotonic if monotonic is None else monotonic
    sleep_fn = _sleep if sleep is None else sleep
    limit = SIGNATURE_WAIT_SECONDS if wait_seconds is None else wait_seconds
    interval = SIGNATURE_POLL_SECONDS if poll_seconds is None else poll_seconds

    if not already_requested and deadline_box[0] is None:
        deadline_box[0] = now_fn() + max(0.0, float(limit))

    response = deps.request_signature(repo, pr, head, risk)
    signature = response.get("state") if isinstance(response, dict) else None
    if signature != "awaiting_signature":
        if created and signature != "signed":
            marker.unlink(missing_ok=True)
        return signature

    if already_requested:
        return signature

    while signature == "awaiting_signature":
        remaining = deadline_box[0] - now_fn()
        if remaining <= 0:
            break
        sleep_fn(min(max(0.0, float(interval)), remaining))
        response = deps.request_signature(repo, pr, head, risk)
        signature = response.get("state") if isinstance(response, dict) else None
    return signature


def _verdicts(state_dir, repo, child):
    # workro-run names its review slots <child_run>-rev, with attempt/role/retry suffixes.
    binding = (repo, child["base_sha"], child["head"])
    receipts, approvals = {}, {}
    for _, event in replay_activity(Ledger(state_dir).read_events()):
        node, kind = event.get("node", ""), event.get("type")
        owner, separator, suffix = node.rpartition("-rev")
        if owner != child["child_run"] or not separator or (suffix and not suffix.startswith("-")):
            continue
        if kind == "receipt" and event.get("status") in ("before_submit_point", "backpressure"):
            continue
        if kind in ("submit", "reject", "unknown_submitted", "receipt"):
            approvals.pop(node, None)
            receipts.pop(node, None)
        if kind == "receipt" and event.get("node_type") == "review" and event.get("status") == "completed":
            if event.get("exit_code", 0) == 0 and event.get("report_path"):
                receipts[node] = event
        if kind != "accept":
            continue
        approvals.pop(node, None)
        receipt = receipts.get(node)
        if not receipt or any(k in event and k in receipt and receipt[k] != event[k] for k in ("repo", "attempt", "fence")):
            continue
        if (event.get("node_type") == "review" and event.get("status") == "accepted"
                and (event.get("repo"), event.get("commit"), event.get("sha")) == binding):
            approvals[node] = receipt["report_path"]
    return list(dict.fromkeys(approvals[node] for node in sorted(approvals)))


def _deploy(run_dir, repo, commit, deps, hosts):
    # Reserve before dispatch. An interrupted deployment has an unknown outcome.
    receipt = run_dir / f"deploy-{commit}.json"
    try:
        receipt.touch(exist_ok=False)
    except FileExistsError:
        try:
            answers = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "deploy_unconfirmed"
        hosts.update(answers)
        return "ok"

    def record(name, answer):
        hosts[name] = dict(name=name, **answer)

    try:
        reason = deps.deploy(repo, commit, record)
    except (OSError, RuntimeError):
        return "deploy_unconfirmed"
    if reason == "ok":
        write_json(receipt, hosts)
    else:
        receipt.unlink()
    return reason


def run(
    run_dir: Path, journal: dict, *, deps,
    wait_seconds=None, poll_seconds=None, monotonic=None, sleep=None,
) -> dict:
    repo, state_dir = journal["repo"], journal["state_dir"]
    merges = dict(journal["merges"])
    hosts = {answer["name"]: answer for answer in journal["hosts"]}
    fields = {"phase": "ship", "repo": repo}

    def finish(status, reason, command=""):
        if status == "refused" and not command:
            command = deps.resume_command()
        fields.update(state="succeeded" if status == "done" else status, reason=reason, resume_command=command or None)
        fields["hosts"] = [dict(label=h["name"], commit=h["commit"], drift=int(h["drift"]),
                               release_hash=h["release_sha256"] or "unknown") for h in hosts.values()]
        try:
            deps.notify(run_dir, fields, journal["origin"], "status")
        except Exception:
            pass  # Notification delivery must not change the recorded phase outcome.
        return dict(phase="ship", status=status, reason=reason, next_command=command,
                    updates=dict(merges=merges, hosts=list(hosts.values())))

    commit = None
    first_unmerged = True
    deadline_box = [None]
    for child in journal["children"]:
        pr, head, risk = child["pr"], child["head"], child["risk"]
        child_state_dir = child.get("engine_state_dir") or state_dir
        fields.update(pr=pr, head=head, merge_commit=None)
        info = deps.pull(repo, pr)
        if (info.get("head") or {}).get("sha") != head:
            return finish("refused", "head_moved")
        if not info.get("merged"):
            if info.get("state") == "closed":
                return finish("refused", "pr_not_open")
            signature = _await_signature(
                run_dir, journal, deps, repo, pr, head, risk,
                first_unmerged=first_unmerged, deadline_box=deadline_box,
                wait_seconds=wait_seconds, poll_seconds=poll_seconds,
                monotonic=monotonic, sleep=sleep,
            )
            first_unmerged = False
            if signature == "awaiting_signature":
                return finish("waiting", signature, deps.resume_command())
            if signature != "signed":
                return finish("refused", signature or "signature_request_unverified")
            try:
                spec = json.loads(Path(child["spec"]).read_text(encoding="utf-8"))
                allowed = _spec_allowed_files(spec, child["spec"]) if isinstance(spec, dict) else []
                if not allowed:
                    raise ValueError
            except (OSError, ValueError, RecursionError):
                return finish("refused", "invalid_spec")
            try:
                paths = _verdicts(child_state_dir, repo, child)
            except (OSError, ValueError):
                return finish("refused", "invalid_engine_ledger")
            if len(paths) < (len(HIGH_RISK_REVIEW_ROLES) if risk == "high" else 1):
                return finish("refused", "missing_verdict_file")
            argv = ["--repo", repo, "--pr", str(pr), "--head", head, "--base-sha", child["base_sha"],
                    "--risk", risk, "--engine-state-dir", child_state_dir]
            for name in allowed:
                argv.extend(["--allowed-file", name])
            for path in paths:
                argv.extend(["--verdict", path])
            rc, output = deps.ship(argv)
            info = deps.pull(repo, pr)
            if not info.get("merged") or (info.get("head") or {}).get("sha") != head:
                if rc:
                    lines = output.rstrip().splitlines()
                    return finish("refused", f"ship_refused: {lines[-1]}" if lines else "ship_refused")
                return finish("refused", "missing_merge")
        commit = _normalize_git_sha(info.get("merge_commit_sha"))
        if not commit:
            return finish("refused", "missing_merge")
        merges[str(pr)] = fields["merge_commit"] = commit

    if journal.get("deferred"):
        return finish("done", "wave_merged")
    if commit is None:
        return finish("done", "ok")
    reason = _deploy(run_dir, repo, commit, deps, hosts)
    if reason == "stops_at_merge":
        return finish("waiting", "deploy_by_hand", deps.deploy_command(commit))
    return finish("done" if reason == "ok" else "refused", reason)
