"""Ship reviewed child PRs in journal order, then deploy the last merge."""

import contextlib
import json
import os
import sys
import time
from pathlib import Path

from . import entry, entry_bot_repo, entry_wait, ship, ship_queue
from .accept_core import _canonical_sha256, _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES, write_json
from .host_reservations import replay_activity
from .ledger import Ledger
from .plan_check import _spec_allowed_files

SIGNATURE_WAIT_SECONDS = 12 * 60 * 60
SIGNATURE_POLL_SECONDS = 60.0
MERGED_READ_FAILURES = 5  # Failed reads in a row after ship has confirmed the merge.
# A failed read is a missing observation. The wait reports it when the limit is reached.
_READ_FAILED = {"changed_files_incomplete", "api_failed", "signature_request_unverified", ship.LANDING_UNVERIFIED}
_SIGNATURE_PENDING = _READ_FAILED | {"awaiting_signature", "statuses_unverified", "comments_unverified",
                                     "pr_unverified", "merger_missing", "statuses_snapshot_unstable"}
SHIP_BUSY = "workro-ship: ship_busy"
_WAIT_FOR_SHIP = (SHIP_BUSY, "workro-ship: merge_unknown")
_MAIN_MOVED = "workro-ship: main_moved"
# Without a proof of the landing here, another look at it can still find one.
_HEAD_LANDED = f"workro-ship: {ship.HEAD_LANDED}"
_LANDING_MISMATCH = f"workro-ship: {ship.LANDING_UNVERIFIED} {ship.SQUASH_UNPROVEN}"
_SHIP_TAG = "workro-ship: "
# Ship is called again only for what these tables name. Everything else ends the run.
# Reasons that ship prints with the kind of a failed read. The detail of any other reason is free text.
_KIND_REASONS = frozenset({
    "api_failed", "pr_unverified", "queued_head_not_open", "merger_missing", "statuses_unverified",
    "changed_files_incomplete", "git_fetch_failed", "run_binding_mismatch", "checks_unverified",
    "comment_unconfirmed", "merge_failed", ship.LANDING_UNVERIFIED,
})
# Kinds that another read can change, so not those of ship.FINAL_KINDS.
_RETRY_KINDS = frozenset({"rate_limit", "server_error", "timeout", "network", "no_answer", "unreadable"})
# Without a detail these may hide a real refusal, so the repeats in a row are counted.
# Red gates are also counted in total for each pull request: other lines between them do not start that count again.
_LIMITED_REASONS = frozenset({
    "merge_failed", "merge_precheck_unverified", "status_write_failed", "gate_record_missing",
    "comment_unconfirmed", "gate_timeout", "gate_failed",
})
_LIMITED_REPEATS = 3
_QUOTA_MARGIN_SECONDS = 5
_monotonic = time.monotonic
_sleep = time.sleep
_UNREAD = object()  # The landing of a head whose lookup has failed.


class _WaitExpired(Exception):
    pass


def _repeat_mode(output):
    """Name how a refusal of ship is repeated: "wait", "quota" (read the quota first), "limited" or None."""
    raw = output.splitlines()[-1:]
    lines = output.rstrip().splitlines()
    if (lines and lines[-1] in _WAIT_FOR_SHIP) or raw in ([_MAIN_MOVED], [_HEAD_LANDED], [_LANDING_MISMATCH]):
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


def _signature_check(deps, repo, child, check_deadline, stop_asked):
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
    if stop_asked():
        return info, "stop_requested"
    check_deadline()
    response = deps.request_signature(repo, pr, head, child["risk"])
    return info, (response.get("state") if isinstance(response, dict) else None) or "signature_request_unverified"


def close_landed(hosted, pr, head, batch):
    """Link the batch in the pull request of a landed head and close it. Raise ship.Refused if a step is unclear."""
    if hosted.pull_info(pr)["state"] != "open":
        return
    marker, endpoint = f"<!-- workro-landed {head} -->", f"issues/{pr}/comments"
    if not any(str(row.get("body")).startswith(marker) for row in hosted.pages(endpoint, "comments_unverified")):
        body = f"{marker}\nHead {head} landed on main with #{batch}."
        answer = hosted.api(endpoint, {"body": body}, reason="comment_unconfirmed")
        ship.require(isinstance(answer, dict) and answer.get("body") == body, "comment_unconfirmed")
    # The head can have moved since the first read, and closing would then hide work that has not landed.
    info = hosted.pull_info(pr)
    ship.require(info["head"]["sha"] == head, "head_moved")
    if info["state"] == "open":
        answer = hosted.api(f"pulls/{pr}", {"state": "closed"}, reason="close_unconfirmed", method="PATCH")
        ship.require(isinstance(answer, dict) and answer.get("state") == "closed", "close_unconfirmed")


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
    queue = ship_queue.Queue(journal, deps)
    try:
        return _run(run_dir, journal, deps, queue, wait_seconds, poll_seconds, monotonic, sleep)
    finally:
        queue.clear()


def _run(run_dir, journal, deps, queue, wait_seconds, poll_seconds, monotonic, sleep):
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
            _, state = inspect(child)
            if state not in _SIGNATURE_PENDING and state not in ("signed", "merged", "landed"):
                fields.update(pr=child["pr"], head=child["head"])
                return state
        return None

    def check_deadline():
        # The limit bounds waits: a pull request that has not waited itself is still read and shipped.
        if waited and now() >= deadline:
            raise _WaitExpired

    def stop_asked():
        # A stop file from before this process took up the run counts only once it is renewed.
        return entry_wait.stop_time(run_dir) not in (None, getattr(deps, "known_stop", None))

    def look(child, *, again=False):
        """Return the landing of a head, None or _UNREAD. Between two looks the phase has waited or called ship."""
        seen, landing = landings.get(child["pr"], (None, _UNREAD))
        if seen != turn and (again or landing is _UNREAD):
            try:
                landing = deps.landing(repo, child["head"])
            except entry.PhaseRefused:
                landing = _UNREAD
            landings[child["pr"]] = turn, landing
        return landing

    def inspect(child):
        """Read the pull request and the signature of a head that has not landed."""
        check_deadline()
        info, state, landing = None, None, look(child)
        if landing is None:
            info, state = _signature_check(deps, repo, child, check_deadline, stop_asked)
            if state not in _SIGNATURE_PENDING and state not in ("signed", "merged"):
                landing = look(child, again=True)  # The head may have landed during a wait. Then this is no refusal.
        if landing is _UNREAD:
            return None, ship.LANDING_UNVERIFIED
        return (info, state) if landing is None else (None, "landed")

    def read_current(child):
        nonlocal wait_status, wait_reason
        info, state = inspect(child)
        if state in _SIGNATURE_PENDING:
            wait_status = "waiting"
            wait_reason = state if state in _READ_FAILED else "awaiting_signature"
        return info, state

    def finish_wait():
        return finish(wait_status, wait_reason, deps.resume_command())

    def wait(seconds=None):
        """Pause once. Return False when the limit shared by all waits of this phase is reached."""
        nonlocal waited, turn
        waited, turn = True, turn + 1
        remaining = deadline - now()
        if remaining <= 0:
            return False
        pause(min(max(0.0, float(interval)) if seconds is None else seconds, remaining))
        return now() < deadline

    def ship_args(child, *, publish=False):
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
        if publish:
            queue.publish(dict(pr=child["pr"], head=child["head"], base_sha=child["base_sha"], risk=risk,
                               engine_state_dir=os.path.abspath(child_state_dir), allowed_files=allowed, verdicts=paths))
        argv = ["--repo", repo, "--pr", str(child["pr"]), "--head", child["head"], "--base-sha", child["base_sha"],
                "--risk", risk, "--engine-state-dir", child_state_dir]
        for name in allowed:
            argv.extend(["--allowed-file", name])
        for path in paths:
            argv.extend(["--verdict", path])
        return argv, None

    def call_ship(child, argv, batch=None):
        """Call ship once and look for a landing. A failed look repeats here.

        While the lock is busy, look only once, and only if another run removed the queue file of the head."""
        nonlocal turn, deadline, wait_status, wait_reason
        if batch:
            argv = ["--repo", repo]
            for path in batch.values():
                argv.extend(["--batch", str(path)])
        rc, output = deps.ship(argv)
        turn += 1
        if output.rstrip().splitlines()[-1:] == [SHIP_BUSY]:
            landing = look(child, again=True) if queue.taken(child["head"]) else None
            return rc, output, None if landing is _UNREAD else landing
        while True:
            landing = look(child, again=True)
            if landing is not _UNREAD and (landing is not None or not batch or (rc and landing is None)):
                break
            if not rc and not batch:
                return rc, output, None  # Ship looked under the lock and then confirmed a merge of its own.
            wait_status, wait_reason = "waiting", ship.LANDING_UNVERIFIED
            if deadline is None:
                deadline = started + max(0.0, float(limit))
            if not wait():
                raise _WaitExpired
        if batch and landing:
            queue.landed(batch)
        return rc, output, landing

    def confirm(child, argv):
        """Let ship check parent and tree of a merge that was read. Return the reason of a refusal and a landing."""
        nonlocal deadline
        limited = 0  # A total: other lines between them do not start this count again.
        while True:
            rc, output, landing = call_ship(child, argv)
            if not rc or landing:
                return None, landing
            lines = output.rstrip().splitlines()
            reason = f"ship_refused: {lines[-1]}" if lines else "ship_refused"
            mode = _repeat_mode(output)
            limited += mode == "limited"
            if mode is None or limited > _LIMITED_REPEATS:
                return reason, None
            if deadline is None:
                deadline = started + max(0.0, float(limit))
            if not wait(None if mode == "wait" else _quota_pause(repo)):
                return reason, None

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

    def advance(child, merged):
        nonlocal commit, index, last_refusal, calls, red_gates, waited, wait_status, wait_reason
        queue.withdraw(child["head"])
        merges[str(child["pr"])] = fields["merge_commit"] = commit = merged
        index += 1
        last_refusal, calls, red_gates = None, 0, 0
        waited = False
        wait_status, wait_reason = "waiting", "awaiting_signature"

    def land(child, landing):
        """Record the merge of the batch, then close the pull request of the run as far as that works."""
        nonlocal batched
        batched = True
        advance(child, landing.commit)
        try:
            deps.close_landed(repo, child["pr"], child["head"], landing.batch)
        except Exception as exc:  # The head is on main. What stays open is a matter for a person.
            problem = str(exc) if isinstance(exc, ship.Refused) else type(exc).__name__
            with contextlib.suppress(OSError, ValueError):
                print(f"workro go: pull request #{child['pr']} landed with #{landing.batch}, but its comment "
                      f"or its closing is not confirmed: {problem}", file=sys.stderr)

    def newest(commit):
        """A batch can land before the merge of an earlier child. The deployment needs the last merge."""
        deps.base_sha(repo)  # This brings main into the checkout.
        for child in children:
            other = merges[str(child["pr"])]
            if other != commit and deps.base_contains(repo, other, [commit]):
                commit = other
        return commit

    landings, turn = {}, 0  # The last look at each pull request, and the number of waits and calls of ship so far.
    batched = False
    commit = None
    deadline = None
    waited = False  # Whether the current pull request has waited in this phase.
    wait_status, wait_reason = "waiting", "awaiting_signature"
    now = _monotonic if monotonic is None else monotonic
    pause = _sleep if sleep is None else sleep
    limit = SIGNATURE_WAIT_SECONDS if wait_seconds is None else wait_seconds
    interval = SIGNATURE_POLL_SECONDS if poll_seconds is None else poll_seconds
    index = 0
    for child in children:
        look(child)
    last_refusal, calls = None, 0  # The last line of ship and how many calls in a row ended with it.
    red_gates = 0  # How many calls for the current pull request alone ended with a red gate.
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
        if signature not in ("signed", "merged", "landed"):
            return finish("refused", signature)
        unconfirmed = False
        if signature == "landed":
            land(child, look(child))
            continue
        if signature == "signed":
            argv, refusal = ship_args(child, publish=True)
            if refusal:
                return finish("refused", refusal)
            # Refreshing the wave and its evidence can exhaust the remaining wait.
            if waited and now() >= deadline:
                return finish_wait()
            waited_for_lock = halted = False
            while True:
                batch = queue.batch(child)
                if halted := stop_asked():
                    break
                try:
                    rc, output, landing = call_ship(child, argv, batch)
                except _WaitExpired:
                    return finish_wait()
                lines = output.rstrip().splitlines()
                if batch and not landing and lines[-1:] != [SHIP_BUSY]:
                    reason = lines[-1] if lines else "ship_refused"
                    queue.fallback(child, batch, reason if rc else "landing_missing")
                    if rc and reason == "workro-ship: merge_unknown":
                        wait_status, wait_reason = "refused", f"ship_refused: {reason}"
                        if deadline is None:
                            deadline = started + max(0.0, float(limit))
                        if not wait():
                            return finish("refused", wait_reason)
                    continue
                calls = calls + 1 if lines[-1:] == last_refusal else 1
                last_refusal = lines[-1:]
                red_gates += last_refusal == [_SHIP_TAG + "gate_failed"]
                if not rc or landing or not lines or lines[-1] not in _WAIT_FOR_SHIP:
                    break
                # Ship resolves pending merges and checks everything under the lock on retry.
                waited_for_lock = True
                wait_status, wait_reason = "refused", f"ship_refused: {lines[-1]}"
                if deadline is None:
                    deadline = started + max(0.0, float(limit))
                if not wait():
                    return finish("refused", wait_reason)
            if halted:
                waited = False  # The queue lookup can outlast the signature wait; the pull request still needs a fresh read.
                continue  # The next read tells whether the pull request is merged by now.
            if landing:
                land(child, landing)
                continue
            mode = _repeat_mode(output) if rc else None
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
            # After a lock wait, ship can fail reading main before it sees that the PR changed.
            outcome = _pr_outcome(info, head) if info is not None else None
            if outcome != "merged":
                if rc and info is not None and stop_asked():
                    waited = False  # The time that ship took must not turn the stop into an expired wait.
                    continue
                if outcome and rc and (mode or waited_for_lock):
                    return finish("refused", outcome)
                if mode:
                    wait_status, wait_reason = "refused", f"ship_refused: {lines[-1]}"
                    if deadline is None:
                        deadline = started + max(0.0, float(limit))
                    if mode != "limited" or max(calls, red_gates) <= _LIMITED_REPEATS:
                        if wait(None if mode == "wait" else _quota_pause(repo)):
                            continue
                if rc:
                    return finish("refused", f"ship_refused: {lines[-1]}" if lines else "ship_refused")
                return finish("refused", "missing_merge")
            # Ship records its intent before merging. A merge seen after a lock wait without a record was external.
            unconfirmed = bool(rc) and (not waited_for_lock or _ship_record_exists(repo, child))
        merged = _normalize_git_sha(info.get("merge_commit_sha"))
        if not merged:
            return finish("refused", "missing_merge")
        fields["merge_commit"] = merged
        if signature == "merged" and merges.get(str(pr)) != merged and _ship_record_exists(repo, child):
            argv, refusal = ship_args(child)
            if refusal:
                return finish("refused", refusal)
            unconfirmed = True
        # A busy retry shares the phase deadline with any PR and evidence reads.
        if unconfirmed and waited and now() >= deadline:
            return finish_wait()
        if unconfirmed:
            try:
                refusal, landing = confirm(child, argv)
            except _WaitExpired:
                return finish_wait()
            if refusal:
                return finish("refused", refusal)
            if landing:
                land(child, landing)
                continue
        advance(child, merged)

    if journal.get("deferred"):
        return finish("done", "wave_merged")
    if commit is None:
        return finish("done", "ok")
    if batched and len(children) > 1:
        try:
            commit = newest(commit)
        except entry.PhaseRefused as exc:
            return finish("refused", exc.reason, exc.next_command)
    reason = _deploy(run_dir, repo, commit, deps, hosts)
    if reason == "stops_at_merge":
        return finish("waiting", "deploy_by_hand", deps.deploy_command(commit))
    return finish("done" if reason == "ok" else "refused", reason)
