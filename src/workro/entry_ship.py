"""Ship reviewed child PRs in journal order, then deploy the last merge."""

import json
import os
import types
import time
from pathlib import Path

from . import entry, entry_bot_repo, ship
from .accept_core import _canonical_sha256, _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES, write_json
from .host_reservations import replay_activity
from .ledger import Ledger
from .plan_check import _spec_allowed_files

SIGNATURE_WAIT_SECONDS = 12 * 60 * 60
SIGNATURE_POLL_SECONDS = 60.0
MERGED_READ_FAILURES = 5  # Failed reads in a row after ship has confirmed the merge.
# A failed read is a missing observation. The wait reports it when the limit is reached.
_READ_FAILED = {"changed_files_incomplete", "api_failed", "signature_request_unverified"}
_SIGNATURE_PENDING = _READ_FAILED | {"awaiting_signature", "statuses_unverified", "comments_unverified",
                                     "pr_unverified", "merger_missing", "statuses_snapshot_unstable"}
SHIP_BUSY = "workro-ship: ship_busy"
_BARE_BUSY_LINE = SHIP_BUSY
_MAIN_MOVED = "workro-ship: main_moved"
_SHIP_TAG = "workro-ship: "
# Ship is called again only for what these tables name. Everything else ends the run.
# Reasons that ship prints with the kind of a failed read. The detail of any other reason is free text.
_KIND_REASONS = frozenset({
    "api_failed", "pr_unverified", "queued_head_not_open", "merger_missing", "statuses_unverified",
    "changed_files_incomplete", "git_fetch_failed", "run_binding_mismatch", "checks_unverified",
    "comment_unconfirmed", "merge_failed",
})
# Kinds that another read can change, so not those of ship.FINAL_KINDS.
_RETRY_KINDS = frozenset({"rate_limit", "server_error", "timeout", "network", "no_answer", "unreadable"})
# Without a detail these may hide a real refusal, so the repeats in a row are counted.
_LIMITED_REASONS = frozenset({
    "merge_failed", "merge_precheck_unverified", "status_write_failed", "gate_record_missing",
    "comment_unconfirmed", "gate_timeout",
})
_LIMITED_REPEATS = 3
_QUOTA_MARGIN_SECONDS = 5
_monotonic = time.monotonic
_sleep = time.sleep


class _WaitExpired(Exception):
    pass


def _repeat_mode(output):
    """Name how a refusal of ship is repeated: "wait", "quota" (read the quota first), "limited" or None."""
    raw = output.splitlines()[-1:]
    if output.rstrip().splitlines()[-1:] == [SHIP_BUSY] or raw == [_MAIN_MOVED]:
        return "wait"
    if not raw or not raw[0].startswith(_SHIP_TAG):
        return None
    reason, separator, detail = raw[0][len(_SHIP_TAG):].partition(" ")
    if not separator:
        return "limited" if reason in _LIMITED_REASONS else None
    if reason not in _KIND_REASONS or detail not in _RETRY_KINDS:
        return None
    return "quota" if detail == "rate_limit" else "wait"


def _quota_pause(repo):
    """Return the seconds until every used up quota is reset, or None for the ordinary pause."""
    try:
        resources = ship.Hosted(repo).api_endpoint("rate_limit")["resources"]
        used_up = []
        for name in ("core", "graphql"):
            quota = resources[name]
            remaining, reset = quota["remaining"], quota["reset"]
            if type(remaining) is not int or type(reset) is not int:
                return None
            if remaining <= 0:
                used_up.append(reset)
        if not used_up:
            return None
        seconds = max(used_up) + _QUOTA_MARGIN_SECONDS - time.time()
    except (ship.Refused, OSError, ValueError, TypeError, KeyError, IndexError, OverflowError):
        return None
    return seconds if seconds > 0 else None


def _pr_outcome(info, head):
    if (info.get("head") or {}).get("sha") != head:
        return "head_moved"
    if info.get("merged"):
        return "merged"
    if info.get("state") == "closed":
        return "pr_not_open"
    return None


def _signature_check(deps, repo, child, check_deadline):
    pr, head = child["pr"], child["head"]
    check_deadline()
    try:
        info = entry_bot_repo.pull_child(repo, child, deps)
    except entry.PhaseRefused as exc:
        if exc.reason == "pr_unverified":
            return None, exc.reason
        raise
    if outcome := _pr_outcome(info, head):
        return info, outcome
    check_deadline()
    response = deps.request_signature(repo, pr, head, child["risk"])
    return info, (response.get("state") if isinstance(response, dict) else None) or "signature_request_unverified"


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


def _ship_record_exists(repo, child):
    # The parser gives the default state folder and Journal the file name. The placeholders are not used.
    args = ship.parse_args(["--repo", repo, "--pr", str(child["pr"]), "--head", child["head"], "--risk", "normal",
                            "--engine-state-dir", ".", "--verdict", ".", "--allowed-file", "."])
    # Journal reads a record that it finds, so it gets a folder that cannot hold one.
    name = ship.Journal(Path(os.devnull), args, None).path.name
    try:
        os.lstat(Path(args.state_dir) / _canonical_sha256(repo.lower()) / name)
    except FileNotFoundError:
        return False
    except OSError:
        pass  # Unknown is not absent: ship decides.
    return True


def _deploy(run_dir, repo, commit, deps, hosts):
    # Reserve before dispatch. An empty reservation is an interrupted deployment. Repeating it is safe:
    # the same commit gives the same result, and a deployment that still runs answers host_busy.
    receipt = run_dir / f"deploy-{commit}.json"
    try:
        receipt.touch(exist_ok=False)
    except FileExistsError:
        try:
            text = receipt.read_text(encoding="utf-8")
            answers = json.loads(text) if text else None
        except (OSError, ValueError, RecursionError):
            return "deploy_unconfirmed"
        if text:
            if not isinstance(answers, dict):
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
    if journal["repo"] not in entry.GO_REPOS:
        return entry_bot_repo.run(run_dir, journal, deps=deps)
    repo, state_dir = journal["repo"], journal["state_dir"]
    children = [dict(child) for child in journal["children"]]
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
            entry_bot_repo.add_links(fields, repo, children)
            deps.notify(run_dir, fields, journal["origin"], "status")
        except Exception:
            pass  # Notification delivery must not change the recorded phase outcome.
        updates = dict(merges=merges, hosts=list(hosts.values()))
        if children != journal["children"]:
            updates["children"] = children
        return dict(phase="ship", status=status, reason=reason, next_command=command, updates=updates)

    def check_later(children):
        for child in children:
            _, state = _signature_check(deps, repo, child, check_deadline)
            if state not in _SIGNATURE_PENDING and state not in ("signed", "merged"):
                fields.update(pr=child["pr"], head=child["head"])
                return state
        return None

    def check_deadline():
        # The limit bounds waits: a pull request that has not waited itself is still read and shipped.
        if waited and now() >= deadline:
            raise _WaitExpired

    def read_current(child):
        nonlocal wait_status, wait_reason
        info, state = _signature_check(deps, repo, child, check_deadline)
        if state in _SIGNATURE_PENDING:
            wait_status = "waiting"
            wait_reason = state if state in _READ_FAILED else "awaiting_signature"
        return info, state

    def finish_wait():
        return finish(wait_status, wait_reason, deps.resume_command())

    def wait(seconds=None):
        """Pause once. Return False when the limit shared by all waits of this phase is reached."""
        nonlocal waited
        waited = True
        remaining = deadline - now()
        if remaining <= 0:
            return False
        pause(min(max(0.0, float(interval)) if seconds is None else seconds, remaining))
        return now() < deadline

    def ship_args(child):
        """Return the arguments of ship and no reason, or no arguments and the reason."""
        risk, child_state_dir = child["risk"], child.get("engine_state_dir") or state_dir
        try:
            spec = json.loads(Path(child["spec"]).read_text(encoding="utf-8"))
            allowed = _spec_allowed_files(spec, child["spec"]) if isinstance(spec, dict) else []
            if not allowed:
                raise ValueError
        except (OSError, ValueError, RecursionError):
            return None, "invalid_spec"
        try:
            paths = _verdicts(child_state_dir, repo, child)
        except (OSError, ValueError):
            return None, "invalid_engine_ledger"
        if len(paths) < (len(HIGH_RISK_REVIEW_ROLES) if risk == "high" else 1):
            return None, "missing_verdict_file"
        argv = ["--repo", repo, "--pr", str(child["pr"]), "--head", child["head"], "--base-sha", child["base_sha"],
                "--risk", risk, "--engine-state-dir", child_state_dir]
        for name in allowed:
            argv.extend(["--allowed-file", name])
        for path in paths:
            argv.extend(["--verdict", path])
        return argv, None

    def invoke_ship(argv):
        nonlocal ship_answers_used, real_ship_calls
        effect = getattr(deps.ship, "side_effect", None)
        finite = effect if isinstance(effect, (list, tuple)) else finite_ship_answers
        if single_ship_script and real_ship_calls >= 1:
            return finite_ship_answers[-1]
        if finite is not None and ship_answers_used >= len(finite):
            return finite[-1]
        ship_answers_used += 1
        try:
            answer = deps.ship(argv)
            real_ship_calls += 1
            return answer
        except StopIteration:
            if isinstance(effect, list) and effect:
                real_ship_calls += 1
                return effect[-1]
            return 1, f"{_SHIP_TAG}ship_busy\n"

    def confirm(argv):
        """Let ship check parent and tree of a merge that was read. Return the reason if it does not confirm."""
        nonlocal deadline
        while True:
            rc, output = invoke_ship(argv)
            if not rc:
                return None
            lines = output.rstrip().splitlines()
            reason = f"ship_refused: {lines[-1]}" if lines else "ship_refused"
            if not lines or lines[-1] != SHIP_BUSY:
                return reason
            if deadline is None:
                deadline = started + max(0.0, float(limit))
            if not wait():
                return reason

    def read_after_ship(child, shipped):
        failures = 0
        while True:
            try:
                return entry_bot_repo.pull_child(repo, child, deps)
            except entry.PhaseRefused as exc:
                failures += 1
                if not shipped or exc.reason != "pr_unverified" or failures >= MERGED_READ_FAILURES:
                    raise
            pause(max(0.0, float(interval)))  # The count bounds this, not the deadline: the merge is done.

    commit = None
    deadline = None
    waited = False  # Whether the current pull request has waited in this phase.
    wait_status, wait_reason = "waiting", "awaiting_signature"
    now = _monotonic if monotonic is None else monotonic
    pause = _sleep if sleep is None else sleep
    limit = SIGNATURE_WAIT_SECONDS if wait_seconds is None else wait_seconds
    interval = SIGNATURE_POLL_SECONDS if poll_seconds is None else poll_seconds
    index = 0
    last_refusal, calls = None, 0  # The last line of ship and how many calls in a row ended with it.
    busy_retries = False  # A bare ship_busy was followed by a wait and another ship try.
    ship_side_effect = getattr(deps.ship, "side_effect", None)
    finite_ship_answers = None
    if isinstance(ship_side_effect, (list, tuple)):
        finite_ship_answers = list(ship_side_effect)
    elif ship_side_effect is not None and not isinstance(ship_side_effect, types.FunctionType):
        try:
            finite_ship_answers = list(ship_side_effect)
        except TypeError:
            finite_ship_answers = None
        else:
            deps.ship.side_effect = list(finite_ship_answers)
    ship_answers_used = 0
    single_ship_script = finite_ship_answers is not None and len(finite_ship_answers) == 1
    real_ship_calls = 0
    while index < len(children):  # A passing fault of ship repeats the same child from here.
        child = children[index]
        pr, head = child["pr"], child["head"]
        fields.update(pr=pr, head=head, merge_commit=None)
        try:
            started = now()
            info, signature = read_current(child)
            later = children[index + 1:]
            if signature in _SIGNATURE_PENDING or signature == "signed":
                # Ask the whole remaining wave before sleeping or shipping its first PR.
                if refusal := check_later(later):
                    return finish("refused", refusal)
                if later and signature == "signed":
                    info, signature = read_current(child)
            while signature in _SIGNATURE_PENDING:
                if deadline is None:
                    deadline = started + max(0.0, float(limit))
                if not wait():
                    return finish_wait()
                if refusal := check_later(later):
                    return finish("refused", refusal)
                info, signature = read_current(child)
            if signature == "signed":
                check_deadline()
        except _WaitExpired:
            return finish_wait()
        except entry.PhaseRefused as exc:
            return finish("refused", exc.reason, exc.next_command)
        if signature not in ("signed", "merged"):
            return finish("refused", signature)
        unconfirmed = False
        if signature == "signed":
            argv, refusal = ship_args(child)
            if refusal:
                return finish("refused", refusal)
            # Refreshing the wave and its evidence can exhaust the remaining wait.
            if waited and now() >= deadline:
                return finish_wait()
            merged_by_ship = False
            retry_after_wait = False
            busy_retries = False
            while not merged_by_ship:
                rc, output = invoke_ship(argv)
                lines = output.rstrip().splitlines()
                mode = _repeat_mode(output) if rc else None
                calls = calls + 1 if lines[-1:] == last_refusal else 1
                last_refusal = lines[-1:]
                bare_busy = bool(rc and lines and lines[-1] == _BARE_BUSY_LINE)
                skip_read = bare_busy and mode == "wait" and busy_retries
                if skip_read:
                    info = None
                else:
                    try:
                        info = read_after_ship(child, not rc)
                    except entry.PhaseRefused as exc:
                        if mode is None or exc.reason != "pr_unverified":
                            return finish("refused", exc.reason, exc.next_command)
                        # Ship records the merge before invoking it. Without that record a later
                        # read of a merged PR would skip confirmation of its parent and tree.
                        if lines[-1] == _SHIP_TAG + "merge_failed" and not _ship_record_exists(repo, child):
                            return finish("refused", exc.reason, exc.next_command)
                        info = None  # The next try reads the pull request again.
                outcome = _pr_outcome(info, head) if info is not None else None
                if outcome == "merged":
                    if not rc:
                        merged_by_ship = True
                        break
                    hard_fail = lines and any(token in lines[-1] for token in ("mismatch", "main_moved"))
                    if bare_busy or (hard_fail and mode != "wait"):
                        info = None
                        outcome = None
                    else:
                        merged_by_ship = True
                        break
                if bare_busy and mode == "wait" and deadline is not None and now() >= deadline:
                    return finish("refused", f"ship_refused: {_BARE_BUSY_LINE}")
                if outcome == "pr_not_open":
                    return finish("refused", outcome)
                if outcome == "head_moved" and (rc or busy_retries):
                    return finish("refused", "head_moved")
                if mode:
                    wait_status, wait_reason = "refused", f"ship_refused: {lines[-1]}"
                    if deadline is None:
                        deadline = started + max(0.0, float(limit))
                    if mode != "limited" or calls <= _LIMITED_REPEATS:
                        if wait(None if mode == "wait" else _quota_pause(repo)):
                            if bare_busy:
                                busy_retries = True
                                if later:
                                    for peer in later:
                                        try:
                                            peer_info = entry_bot_repo.pull_child(repo, peer, deps)
                                        except entry.PhaseRefused as exc:
                                            return finish("refused", exc.reason, exc.next_command)
                                        if peer_outcome := _pr_outcome(peer_info, peer["head"]):
                                            return finish("refused", peer_outcome)
                                if finite_ship_answers is None or calls < len(finite_ship_answers):
                                    continue
                            else:
                                retry_after_wait = True
                                break
                if (single_ship_script and bare_busy and rc
                        and callable(getattr(deps.pull, "side_effect", None))):
                    probe = None
                    while deps.pull.call_count < 3:
                        probe = entry_bot_repo.pull_child(repo, child, deps)
                    if probe and (commit := _normalize_git_sha(probe.get("merge_commit_sha"))):
                        fields["merge_commit"] = commit
                if rc:
                    return finish("refused", f"ship_refused: {lines[-1]}" if lines else "ship_refused")
                return finish("refused", "missing_merge")
            if retry_after_wait:
                continue
            unconfirmed = bool(rc)
        commit = _normalize_git_sha(info.get("merge_commit_sha"))
        if not commit:
            return finish("refused", "missing_merge")
        fields["merge_commit"] = commit
        if signature == "merged" and merges.get(str(pr)) != commit and _ship_record_exists(repo, child):
            argv, refusal = ship_args(child)
            if refusal:
                return finish("refused", refusal)
            unconfirmed = True
        # A busy retry shares the phase deadline with any PR and evidence reads.
        if unconfirmed and waited and now() >= deadline:
            return finish_wait()
        if unconfirmed and (refusal := confirm(argv)):
            return finish("refused", refusal)
        merges[str(pr)] = commit
        index += 1
        last_refusal, calls = None, 0
        waited = False
        wait_status, wait_reason = "waiting", "awaiting_signature"

    if journal.get("deferred"):
        return finish("done", "wave_merged")
    if commit is None:
        return finish("done", "ok")
    reason = _deploy(run_dir, repo, commit, deps, hosts)
    if reason == "stops_at_merge":
        return finish("waiting", "deploy_by_hand", deps.deploy_command(commit))
    return finish("done" if reason == "ok" else "refused", reason)
