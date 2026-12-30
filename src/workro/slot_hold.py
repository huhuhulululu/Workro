"""Keep each local dispatch's capacity slot in its supervising driver."""
from __future__ import annotations

import atexit
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from threading import Event, Lock, Thread

from . import schema, slots
from .accept_policy import parse_driver_response
from .host_reservations import unknown_submitted_nodes
from .ledger import LedgerError
from .scheduler_graph import GraphError, is_needs_human_receipt
from .slots import slot_key as slot_key

DRIVER_SLOT_ENV = "WORKRO_DRIVER_SLOT"
KNOWN_STOP_ENV = "WORKRO_KNOWN_STOP"
NONLOCAL_DISPATCH = "nonlocal"
MAX_UNDELIVERED_RETRIES = 2
WRITER_BRANCH_BEFORE = "writer_branch_before"
WRITER_DELIVERY_UNPROVEN = "writer_no_delivery_unproven"


class _WriterUndelivered(Exception):
    """The writer attempt ended without a delivery and the order may start another."""


_REFUSED_WRITER_REASONS = {
    "cursor_head_not_descendant": "the head was not a descendant of the base commit",
    "cursor_empty_change": "it changed nothing",
    "cursor_out_of_scope": "it changed files outside the allowed files",
}


def _released_refused_writer_reason(events, node):
    """Return a refused collect reason only when its receipt and both releases are bound."""
    submit_index = next((i for i in range(len(events) - 1, -1, -1)
                         if events[i].get("node") == node and events[i].get("type") == "submit"
                         and events[i].get("status") == "submitted"), None)
    if submit_index is None:
        return None
    submit = events[submit_index]
    attempt = submit.get("attempt")
    if type(attempt) is not int:
        return None
    binding = (node, attempt, submit.get("fence"), submit.get("sample_ref"))
    related = [ev for ev in events[submit_index + 1:] if
               (ev.get("node"), ev.get("attempt"), ev.get("fence"), ev.get("sample_ref")) == binding]
    receipt = next((ev for ev in reversed(related) if ev.get("type") == "receipt"), None)
    if (receipt is None or receipt.get("placement") not in ("cursor_cloud", "claude_cloud")
            or receipt.get("placement") != submit.get("placement")
            or receipt.get("state") != "failed" or receipt.get("status") != "failed"
            or receipt.get("reason") not in _REFUSED_WRITER_REASONS):
        return None
    reason = receipt["reason"]
    releases = related[related.index(receipt) + 1:]
    worker_released = any(ev.get("type") == "worker_release" and ev.get("status") == "released"
                          and ev.get("reason") == reason for ev in releases)
    attempt_released = any(ev.get("type") == "release" and ev.get("status") == "attempt_failed"
                           and ev.get("reason") == reason for ev in releases)
    return reason if worker_released and attempt_released else None


@dataclass(frozen=True)
class Attempt:
    task: str
    node: str
    number: int
    fence: int

    @classmethod
    def from_event(cls, node, event):
        number, fence = event.get("attempt"), event.get("fence")
        if type(number) is int and number > 0 and type(fence) is int and fence > 0:
            return cls(event.get("graph") or event.get("feature") or node, node, number, fence)
        return None

    def receipted(self, events, *, before_submit=False):
        submitted = False
        for event in events:
            if event.get("node") != self.node:
                continue
            if event.get("attempt") != self.number or (event.get("graph") or event.get("feature") or self.task) != self.task:
                continue
            kind, state = event.get("type"), event.get("state")
            status, fence = event.get("status"), event.get("fence")
            if kind in ("submit", "unknown_submitted", "dispatch_unknown") and fence == self.fence:
                submitted = True
            if kind == "worker_release" and fence == self.fence and status in ("stopped_and_released", "operator_override"):
                return True
            if kind != "receipt" or state == "writer_unconfirmed":
                continue
            if state == "before_submit_point":
                if before_submit and not submitted and fence in (None, self.fence) and status in (
                    "before_submit_point", "submit_not_started", "backpressure",
                ):
                    return True
            elif fence == self.fence and (status in ("completed", "failed") or is_needs_human_receipt(event)):
                return True
        return False


class _DriverSlots:
    def __init__(self, history, config_dir):
        self.history = history
        self.config_dir = config_dir
        self._held = {}
        self._lock = Lock()
        self._exit_registered = False

    def _take(self, attempt, lane, kind="heavy", placement="local", *, resuming=False):
        return slots.take(slot_key(self.history.state_dir, attempt.task, attempt.node, attempt.number, attempt.fence),
                          placement=placement, lane=lane, kind=kind, config_dir=self.config_dir,
                          driver=True, resuming=resuming)

    def _remember(self, attempt, slot, since):
        # Called with _lock held. Keep even a failed batch task's unsettled slots until process exit.
        self._held[attempt] = (slot, since)
        if not self._exit_registered:
            atexit.register(self._report_unsettled)
            self._exit_registered = True

    def _report_unsettled(self):
        with self._lock:
            for attempt in self._held:
                print(f"workro-run: {attempt.node} attempt {attempt.number} (fence {attempt.fence}) slot ended with the driver", file=sys.stderr)

    def settle(self, node, number, *, before_submit=False):
        with self._lock:
            held = [(attempt, entry) for attempt, entry in self._held.items()
                    if attempt.node == node and attempt.number == number]
        if not held:
            return
        try:
            events = self.history.read_events()
        except (LedgerError, OSError):
            return
        with self._lock:
            for attempt, entry in held:
                slot, since = entry
                if self._held.get(attempt) == entry and attempt.receipted(events[since:], before_submit=before_submit):
                    slot.close()
                    del self._held[attempt]

    def _check_stop(self):
        from . import entry_wait  # entry_wait imports dispatch, which imports this module.

        # A stop file from before a resume by hand does not count.
        stop = entry_wait.stop_time(Path(self.history.state_dir).parent)
        if stop is not None and str(stop) != os.environ.get(KNOWN_STOP_ENV):
            raise slots.SlotError("run stopped", code="stop_requested")

    def dispatch(self, sh, node, claim, decision, kind="heavy"):
        """Acquire immediately before each dispatch call and observe its receipts on return.

        ``kind`` is "light" for review legs and "heavy" otherwise; it decides
        whether the seat counts toward its host's heavy cap.
        """
        attempt = Attempt.from_event(node, claim)
        lane = decision.get("lane_id") or decision.get("lane")

        def invoke(cmd, env):
            marker = NONLOCAL_DISPATCH
            slot = None
            placement = decision["placement"]
            try:
                self._check_stop()
                if placement == "local" or slots.placement_has_host(placement, config_dir=self.config_dir):
                    slot = self._take_for_dispatch(node, attempt, lane, kind, placement)
                if slot is None:
                    self._check_stop()
            except slots.SlotRefused as exc:
                return _refusal(cmd, "workro_inflight_cap", exc.code)
            except slots.SlotError as exc:
                return _refusal(cmd, exc.code)
            except (LedgerError, OSError):
                return _refusal(cmd, "workro_inflight_cap", "ledger_unreadable")
            if placement == "local":
                # An incomplete claim can reach dispatch for its normal validation.
                # The marker prevents it from taking the by-hand path.
                marker = f"{slot.key}:{slot.lane}" if slot else "unbound"
            try:
                result = sh(cmd, dict(env, **{DRIVER_SLOT_ENV: marker}))
                if slot is not None and _launch_refused(parse_driver_response(result.stdout)):
                    with self._lock:
                        slot.close()
                        del self._held[attempt]
                return result
            finally:
                self.settle(node, claim.get("attempt"), before_submit=True)

        return invoke

    def _take_for_dispatch(self, node, attempt, lane, kind="heavy", placement="local"):
        if attempt is None or not lane:
            return None
        with ExitStack() as rollback:
            with self.history.exclusive_lock():
                events = self.history.read_events()
                # Require the actual route to have been written for this claim before taking a slot.
                if not any(ev.get("type") == "route" and ev.get("node") == node and ev.get("fence") == attempt.fence
                           and ev.get("placement") == placement and ev.get("lane") == lane for ev in events):
                    return None
                self._check_stop()  # The ledger lock may have blocked since invoke's check.
                try:
                    slot = rollback.enter_context(self._take(attempt, lane, kind, placement))
                except slots.SlotError:
                    self._check_stop()  # A stopped run must not retry a capacity refusal.
                    raise
            with self._lock:
                self._check_stop()  # A stop during the capacity wait rolls back the unlaunched seat.
                self._remember(attempt, slot, len(events))
                rollback.pop_all()
            return slot

    @contextmanager
    def collecting(self, node, number, submit, route, since, *, kind="heavy", placement="local"):
        """Retry a resumed acquisition independently of the result collection calls."""
        attempt = Attempt.from_event(node, submit)
        lane = submit.get("lane") or route.get("lane") or submit.get("placement")
        finished = Event()
        if attempt is not None and placement != "local":
            try:
                if not slots.placement_has_host(placement, config_dir=self.config_dir):
                    attempt = None
            except slots.SlotError:
                attempt = None

        def retry():
            with self._lock:
                if attempt in self._held:
                    return
            while not finished.is_set():
                try:
                    slot = self._take(attempt, lane, kind, placement, resuming=True)
                except slots.SlotError:
                    finished.wait(0.25)
                    continue
                with self._lock:
                    if finished.is_set() or attempt in self._held:
                        slot.close()
                    else:
                        self._remember(attempt, slot, since)
                return

        if attempt is not None and lane:
            Thread(target=retry, daemon=True).start()
        try:
            yield
        finally:
            finished.set()
            self.settle(node, number)


def _launch_refused(doc):
    """Release on explicit pre-launch results. An unknown submit can also report dispatched=False."""
    if doc.get("dispatched") is not False or doc.get("dispatch_id"):
        return False
    if doc.get("status") == "unknown_submitted" or doc.get("terminal_reason") == "submission_unknown":
        return False
    if doc.get("dispatch_outcome") == "refused":
        return doc.get("submitted", False) is False
    return doc.get("submitted") is False and doc.get("status") in ("rejected", "before_submit_point", "backpressure")


def _refusal(cmd, reason, slot_reason=None):
    doc = {"dispatched": False, "dispatch_outcome": "refused", "reason": reason}
    if slot_reason is not None:
        doc["slot_reason"] = slot_reason
    return subprocess.CompletedProcess(cmd, 1, json.dumps(doc), "")



def local_rework_publication(events, node):
    """Return (submit, tip, base, worktree) for a rejected local writer, or None if the previous writer was remote."""
    from . import accept, dispatch

    rejection = dispatch.last_rework(events, node)
    if rejection is None:
        raise accept.ReviewRejected(f"missing review_rework rejection before remote rework of {node}")
    rej_idx = next((i for i in range(len(events) - 1, -1, -1) if events[i] is rejection), -1)
    prior = events[:rej_idx] if rej_idx >= 0 else events
    rej_attempt, rej_fence = rejection.get("attempt"), rejection.get("fence")
    sub_idx = next(
        (
            i for i in range(len(prior) - 1, -1, -1)
            if prior[i].get("node") == node
            and prior[i].get("type") == "submit"
            and prior[i].get("status") == "submitted"
            and (rej_fence is None or prior[i].get("fence") == rej_fence)
            and (rej_attempt is None or prior[i].get("attempt") == rej_attempt)
        ),
        -1,
    )
    if sub_idx < 0:
        raise accept.ReviewRejected(f"missing previous writer submit before remote rework of {node}")
    prev_sub = prior[sub_idx]
    prev_rt = next(
        (
            e for e in reversed(prior[:sub_idx])
            if e.get("node") == node
            and e.get("type") == "route"
            and isinstance(e.get("placement"), str) and e.get("placement").strip()
            and (prev_sub.get("fence") is None or e.get("fence") in (None, prev_sub.get("fence")))
            and (prev_sub.get("attempt") is None or e.get("attempt") in (None, prev_sub.get("attempt")))
        ),
        {},
    )
    if dispatch.placement_of(prev_rt, prev_sub) != "local":
        return None
    prev_rec = next(
        (
            e for e in reversed(prior[sub_idx + 1:])
            if e.get("node") == node
            and e.get("type") == "receipt"
            and not dispatch.is_before_submit_receipt(e)
            and (prev_sub.get("fence") is None or e.get("fence") in (None, prev_sub.get("fence")))
            and (prev_sub.get("attempt") is None or e.get("attempt") in (None, prev_sub.get("attempt")))
        ),
        {},
    )
    tip = rejection.get("commit")
    if prev_rec and prev_rec.get("commit") not in (None, tip):
        raise accept.ReviewRejected(f"rejected rework commit disagrees with local writer receipt for {node}")
    base = prev_rec.get("sha") or prev_sub.get("sha")
    wt = prev_sub.get("worktree_path")
    if not isinstance(tip, str) or not tip or not isinstance(base, str) or not base or not isinstance(wt, str) or not wt:
        raise accept.ReviewRejected(f"incomplete local writer metadata before remote rework of {node}")
    return prev_sub, tip, base, wt


def note_branch_before(history, config_dir, node, claim, repo, branch):
    """Snapshot the branch for this dispatch, superseding any lookup before an interrupted launch.

    A lookup with the same answer as the last one of this claim adds no row.
    """
    from . import remote_dispatch

    failure = None
    try:
        tip, error = remote_dispatch._ls_remote_commit(repo, branch, config_dir=config_dir, git_runner=None)
        head = "absent" if error == "remote_commit_not_found" else (tip or "unreadable")
    except Exception:
        head, failure = "unreadable", "branch lookup"
    row = {"type": "supervisor_message", "node": node, "attempt": claim.get("attempt") or 1,
           "status": WRITER_BRANCH_BEFORE, "branch": branch, "reason": f"pre_head:{head}"}
    if claim.get("fence") is not None:
        row["fence"] = claim["fence"]
    try:
        last = next((ev for ev in reversed(history.read_events())
                     if all(ev.get(key) == row.get(key) for key in ("type", "node", "attempt", "fence", "status"))), {})
        if (last.get("branch"), last.get("reason")) != (branch, row["reason"]):
            history.append({**row, "timestamp": time.time()})
    except Exception:
        failure = "ledger access"
    if failure:
        print(f"workro-run: writer branch baseline unreadable ({failure})", file=sys.stderr)


def record_undelivered(history, node, config_dir):
    """Return why the node's stopped last attempt delivered nothing, or None when that is not shown.

    The ledger alone proves it for a Claude cloud writer. For a stalled Gemini cloud writer the branch is read here.
    A branch can change later, so the first answer is kept in the ledger. The rounds and the number of new attempts
    are then the same after every resume.
    """
    from . import dispatch, remote_dispatch
    from .accept_policy import WRITER_NO_DELIVERY, undelivered_attempts

    events = history.read_events()
    submit, _, _ = dispatch.latest_node(events, node)
    number, fence, branch = submit.get("attempt"), submit.get("fence"), submit.get("branch")
    known = undelivered_attempts(events, node)
    if number in known:
        return known[number]
    if submit.get("placement") not in remote_dispatch.CLOUD_BRANCH_PLACEMENTS or not remote_dispatch.is_valid_task_branch(branch):
        return None
    rows = [ev for ev in events if ev.get("node") == node and ev.get("attempt") == number and ev.get("fence") == fence]
    if any(ev.get("type") == "supervisor_message" and ev.get("status") == WRITER_DELIVERY_UNPROVEN for ev in rows):
        return None
    last = lambda kind: next((ev for ev in reversed(rows) if ev.get("type") == kind), {})
    receipt, reason = last("receipt"), remote_dispatch.REMOTE_STALL_REASON
    if ((receipt.get("status"), receipt.get("state"), receipt.get("reason")) != ("failed", "failed", reason)
            or receipt.get("sample_ref") != submit.get("sample_ref")
            or last("worker_release").get("status") != "stopped_and_released" or last("release").get("status") != "attempt_failed"
            or any(is_needs_human_receipt(ev) for ev in rows)):
        return None
    tip, error = remote_dispatch._ls_remote_commit(submit.get("repo"), branch, config_dir=config_dir, git_runner=None)
    before = next((ev.get("reason") for ev in reversed(rows) if ev.get("type") == "supervisor_message"
                   and ev.get("status") == WRITER_BRANCH_BEFORE and ev.get("branch") == branch), None)
    undelivered = error == "remote_commit_not_found" or (not error and tip and before == f"pre_head:{tip}")
    status = WRITER_NO_DELIVERY if undelivered else WRITER_DELIVERY_UNPROVEN
    with history.exclusive_lock():
        # Keep the first decision even if two readers observe different branch heads.
        for ev in reversed(history.read_events()):
            if (ev.get("type") == "supervisor_message" and ev.get("node") == node and ev.get("attempt") == number
                    and ev.get("fence") == fence and ev.get("status") in (WRITER_NO_DELIVERY, WRITER_DELIVERY_UNPROVEN)):
                return reason if ev["status"] == WRITER_NO_DELIVERY else None
        history.append({"type": "supervisor_message", "node": node, "attempt": number, "fence": fence, "branch": branch,
                        "status": status, "reason": reason if undelivered else (error or f"branch_sha:{tip}"), "timestamp": time.time()})
    return reason if undelivered else None


def node_driver(a, history, cfg_dir, env, base, st_cmd, resume_cmd, run_dir, orca_cmd,
                impl_id, node_ref, review_state, review_state_path, review_budget_s, task, upstream_tip, batch,
                *, batch_route_lock, review_time_left, fmt_cmd, fail, run_json, sh, run_ok, collect_local,
                pinned_env, publish_review, publish_rework=None, writer_revision, clock, sleep=None):
    """Bind the driver’s route, dispatch, and collection sequence to one slot owner."""
    from . import accept, cli, cursor_cloud, dispatch, exec_local, remote_dispatch, rework_writer, scheduler
    from .accept_policy import MALFORMED_VERDICT, MalformedVerdict, ReviewNeedsHuman, undelivered_attempts, write_json

    holds = _DriverSlots(history, cfg_dir)
    parse_json = accept.parse_driver_response

    def renewable(nid):
        """True when the writer's last attempt delivered nothing and the order may start another."""
        return (nid == impl_id and record_undelivered(history, nid, cfg_dir) is not None
                and len(undelivered_attempts(history.read_events(), nid)) <= MAX_UNDELIVERED_RETRIES)

    def collected(p, col, nid, did, is_review):
        return (p.returncode == 0 and col.get("status") == "completed") or (
            not is_review and col.get("reason") == "already_collected"
            and cli.reusable_collected_receipt(history.read_events(), nid, did))

    def collect_again(p, col, nid, did, is_review):
        """True when the answer asks for another collect and no branch of drive_attempt decides it."""
        if col.get("retryable") is not True or col.get("status") == "needs_human" or collected(p, col, nid, did, is_review):
            return False
        reason = col.get("reason")
        if is_review and col.get("status") == "failed" and isinstance(reason, str) and (
                reason in dispatch._REVIEW_DEAD_REASONS or reason in MALFORMED_VERDICT):
            return False
        return not (nid == impl_id and _released_refused_writer_reason(history.read_events(), nid) is not None) and not renewable(nid)

    def collect_within_deadline(nid, did, is_review, placement, run_deadline):
        """Collect the submitted node, again while it is retryable, and return the last answer that came in time.

        The first try is not cut. One deadline, fixed before it, bounds every pause and every repeat.
        """
        deadline = accept.review_leg_run_deadline(a.timeout, run_deadline, clock=clock)
        if is_review:
            leg_left = accept.review_leg_remaining_s(cfg_dir, placement, sub_ev=dispatch.latest_node(history.read_events(), nid)[0])
            if leg_left is not None:
                deadline = min(deadline, clock() + leg_left)
        p = sh([*base, "collect", nid], env)
        while collect_again(p, parse_json(p.stdout), nid, did, is_review) and (left := deadline - clock()) > 0:
            try:
                budget = review_time_left()
                (sleep or time.sleep)(min(a.poll_interval, left) if budget is None else min(a.poll_interval, left, budget))
                if (left := deadline - clock()) <= 0:
                    break
                repeated = sh([*base, "collect", nid], env, timeout=left)
            except ReviewNeedsHuman as exc:
                # The persisted writer timer can stop a repeat just before the collect deadline.
                if str(exc) != accept.REWORK_WRITER_EXPIRED:
                    raise
                break
            finished = clock()
            if finished >= deadline:
                # Keep the last answer on timeout, but always surface a returned question.
                answer = parse_json(repeated.stdout)
                if not answer or (finished > deadline and answer.get("status") != "needs_human"):
                    break
            p = repeated
        return p

    def drive(nid: str, ho: dict, spec_fn, on_routed=None, *, _run_deadline: float | None = None) -> str:
        while True:
            try:
                return drive_attempt(nid, ho, spec_fn, on_routed, _run_deadline=_run_deadline)
            except _WriterUndelivered:
                if writer_revision()[1]:
                    task.review_deadline = accept.resume_review_clock(review_state_path, review_state, review_budget_s)

    def drive_attempt(nid: str, ho: dict, spec_fn, on_routed=None, *, _run_deadline: float | None = None) -> str:
        review_time_left()
        base_sha, feedback = writer_revision()
        reworking = bool(feedback and nid == impl_id)
        is_review = ho["kind"] == "review"
        seat_kind = "light" if is_review else "heavy"
        rewrite = not is_review and review_state.get("escalation") == "escalated"
        if not is_review:
            if a.est_lines is not None: ho["est_lines"] = a.est_lines
            observed_work_kinds = getattr(a, "observed_work_kind", None)
            if observed_work_kinds is None:
                observed_work_kinds = getattr(a, "observed_work_kinds", None)
            if observed_work_kinds is not None:
                raw_wk = list(observed_work_kinds) if isinstance(observed_work_kinds, (list, tuple)) else observed_work_kinds
                if not schema.validate(raw_wk, schema.OBSERVED_WORK_KINDS_SCHEMA):
                    raise ValueError(f"invalid observed_work_kinds: {observed_work_kinds!r}")
                ho["observed_work_kinds"] = raw_wk
            observed_est_lines = getattr(a, "observed_est_lines", None)
            if observed_est_lines is not None:
                if not schema.validate(observed_est_lines, schema.OBSERVED_EST_LINES_SCHEMA):
                    raise ValueError(f"invalid observed_est_lines: {observed_est_lines!r}")
                ho["observed_est_lines"] = observed_est_lines
        if not is_review or not ho.get("review_role"): node_ref[0] = nid
        hf, sf, rf = (run_dir / f"{nid}-{suffix}" for suffix in ("handover.json", "spec.md", "report.json"))
        remote_dispatch.reconcile_released_orca_failures(history)
        evs = history.read_events()
        if any(e.get("node") == nid and e.get("type") == "release" and e.get("status") == "released" for e in evs): fail(f"{nid} was released", fmt_cmd(st_cmd, cfg_dir))
        if nid in unknown_submitted_nodes(evs):
            fail(f"{nid} is unknown_submitted in ledger", fmt_cmd(st_cmd, cfg_dir))
        for bad_t in ("dispatch_unknown", "graph_rejected"):
            if any(e.get("node") == nid and e.get("type") == bad_t for e in evs): fail(f"{nid} is {bad_t} in ledger", fmt_cmd(st_cmd, cfg_dir))
        if remote_dispatch.has_pending_orca_release(evs, nid):
            rel_p = sh([*base, "collect", nid], env); evs = history.read_events()
            if remote_dispatch.has_pending_orca_release(evs, nid): fail(f"collect {nid} release still pending (rc={rel_p.returncode}): {parse_json(rel_p.stdout).get('reason') or rel_p.stderr.strip() or rel_p.stdout.strip()}", fmt_cmd(resume_cmd, cfg_dir), rel_p.returncode or 1)
        has_ho, has_plan = any(e.get("node") == nid and e.get("type") == "handover" for e in evs), any(e.get("node") == nid and e.get("type") == "graph_accepted" for e in evs)
        if has_ho and nid == impl_id and upstream_tip is not None:
            existing = json.loads(dispatch.read_regular_text(str(hf)))
            if existing.get("base_sha") != upstream_tip:
                fail(f"{nid} existing handover has a different dependency base", fmt_cmd(st_cmd, cfg_dir))
        ci = next((i for i in range(len(evs) - 1, -1, -1) if evs[i].get("node") == nid and evs[i].get("type") == "claim" and evs[i].get("status") not in ("heartbeat", "write_ahead") and evs[i].get("state") != "write_ahead"), -1)
        tail = evs[ci + 1:] if ci >= 0 else evs
        rt_ev = next((e for e in reversed(tail) if e.get("node") == nid and e.get("type") == "route"), {})
        si = next((i for i in range(len(tail) - 1, -1, -1) if tail[i].get("node") == nid and tail[i].get("type") == "submit" and tail[i].get("status") == "submitted"), -1)
        sub_ev, post_claim, post_sub = (tail[si] if si >= 0 else {}), [e for e in tail if e.get("node") == nid], ([e for e in tail[si + 1:] if e.get("node") == nid] if si >= 0 else [])
        rec_ev = next((e for e in reversed(post_sub) if e.get("type") == "receipt" and (not dispatch.is_before_submit_receipt(e) or scheduler.is_needs_human_receipt(e))), {})
        if rec_ev and scheduler.is_unconfirmed_writer_receipt(rec_ev, sub_ev, following_events=post_sub): fail(f"{nid} writer not confirmed stopped: {rec_ev.get('reason')}", fmt_cmd(st_cmd, cfg_dir))
        pending_sub = bool(sub_ev) and not rec_ev and not any(e.get("type") in ("release", "reject") for e in post_sub)
        if nid == impl_id and not pending_sub: task.review_deadline = accept.resume_review_clock(review_state_path, review_state, review_budget_s); review_time_left()
        if sub_ev and dispatch.remote_writer_ok(rec_ev, any(e.get("type") == "reject" for e in post_sub)):
            if on_routed: on_routed()
            return dispatch.placement_of(rt_ev, sub_ev)
        recorded_reason = rec_ev.get("reason")
        if is_review and isinstance(recorded_reason, str) and recorded_reason in MALFORMED_VERDICT:
            accept.check_remote_review_binding(history, nid, recorded_reason, cfg_dir, review_time_left)
            raise MalformedVerdict(f"{nid}: {recorded_reason}")
        refused_reason = _released_refused_writer_reason(evs, nid) if nid == impl_id else None
        renewed = bool(rec_ev) and not dispatch.remote_writer_ok(rec_ev, False) and (
            renewable(nid) or refused_reason is not None
        )
        if rec_ev and not a.retry_failed and not renewed and not dispatch.remote_writer_ok(rec_ev, False) and not (is_review and str(rec_ev.get("reason") or "") in dispatch._REVIEW_DEAD_REASONS):
            fail(f"{nid} stopped (exit_code={rec_ev.get('exit_code')}): {rec_ev.get('reason') or rec_ev.get('status')}", fmt_cmd([*resume_cmd, "--retry-failed"], cfg_dir))
        active_claim = ci >= 0 and not rec_ev and not any(e.get("type") in ("release", "reject") or (e.get("type") == "receipt" and not dispatch.is_before_submit_receipt(e)) for e in post_claim)
        if renewed:
            evs = history.read_events()  # The eligibility check may have recorded the Gemini branch decision.
        undelivered = undelivered_attempts(evs, nid) if nid == impl_id else {}
        last_sub = dispatch.latest_node(evs, nid)[0]
        last_reason = refused_reason or undelivered.get(last_sub.get("attempt"))
        prefailed = next((i for i in reversed(range(len(post_claim))) if post_claim[i].get("type") == "receipt"
                          and post_claim[i].get("state") == "before_submit_point"
                          and post_claim[i].get("attempt") == evs[ci].get("attempt")
                          and post_claim[i].get("fence") in (None, evs[ci].get("fence"))), None) if ci >= 0 else None
        prefailed_event = post_claim[prefailed] if prefailed is not None else None
        retryable_backpressure = (prefailed is not None and accept.is_unsubmitted_backpressure(
            evs, prefailed_event, node=nid, attempt=int(evs[ci].get("attempt") or 1),
            fence=int(evs[ci].get("fence") or 0),
        )) if ci >= 0 else False
        lane_refused = active_claim and prefailed is not None and any(
            e.get("type") == "dispatch_failed" and e.get("status") == "pre_submit_failure"
            and e.get("fence") == evs[ci].get("fence") for e in post_claim[prefailed + 1:])
        # A seat that was never submitted goes on, like a replacement writer in the middle of its pre-submit reroute.
        first_reroute = (lane_refused and not a.retry_failed
                         and not any(e.get("node") == nid and e.get("type") == "submit" for e in evs)
                         and not any(scheduler.is_needs_human_receipt(e) for e in post_claim))
        replacement_reroute = lane_refused and last_reason and evs[ci].get("attempt") == last_sub["attempt"] + 1
        if retryable_backpressure or first_reroute:
            claim = evs[ci]
            try:
                _, node_record, _ = cli._find_node_context(evs, history, nid)
                cloud_task_id = dispatch.node_task_id(node_record) if node_record else None
            except (OSError, ValueError, KeyError, TypeError, GraphError):
                cloud_task_id = None
            if not cloud_task_id:
                fail(f"{nid} task identity unreadable", fmt_cmd(st_cmd, cfg_dir))
            if cursor_cloud.has_inflight_claim(history.state_dir, cloud_task_id, nid):
                fail(f"{nid} has an in-flight cloud claim", fmt_cmd(st_cmd, cfg_dir))
        if prefailed is not None and not sub_ev and not a.retry_failed and not (
                retryable_backpressure or first_reroute or replacement_reroute):
            fail(f"{nid} failed before submit", fmt_cmd([*resume_cmd, "--retry-failed"], cfg_dir))
        if pending_sub:
            placement, disp, attempt = dispatch.placement_of(rt_ev, sub_ev), {"status": "submitted", "dispatch_id": sub_ev.get("sample_ref")}, int(sub_ev.get("attempt") or (evs[ci].get("attempt") if ci >= 0 else 1) or 1)
            if on_routed: on_routed()
        else:
            if not has_ho:
                exec_local._atomic_write_bytes(str(hf), (json.dumps(ho, indent=2) + "\n").encode("utf-8"))
                run_json([*base, "intake-handover", str(hf)], env, cfg_dir, f"intake-handover {nid}", st_cmd)
            if not has_plan: run_json([*base, "plan", nid], env, cfg_dir, f"plan {nid}", st_cmd)
            if active_claim:
                claim = evs[ci]
                attempt = int(claim.get("attempt") or 1)
            else:
                if nid == impl_id:
                    try:
                        accept.check_writer_budget(evs, impl_id, rewrite)
                    except ReviewNeedsHuman as exc:
                        if last_reason: exc.args = (f"{exc} (last attempt: {last_reason})",)
                        raise
                nxt = run_json([*base, "next"], dict(env, WORKRO_NEXT_NODE=nid), cfg_dir, f"next {nid}", st_cmd)
                if not nxt.get("claimable") or nxt.get("node") != nid:
                    fail(f"next did not claim {nid}: {nxt}", fmt_cmd(st_cmd, cfg_dir))
                claim = nxt
                rt_ev = {}
                attempt = int(claim.get("attempt") or 1)
            failed_set, impl_pl = (cli.failed_lanes_after_submit(evs, nid, attempt, fence=int(evs[ci].get("fence") or 0)) if active_claim else set()), (getattr(a, "implement_placement", None) if nid == impl_id else None)
            decision = rt_ev if (active_claim and not a.retry_failed and impl_pl is None and rt_ev.get("lane") not in failed_set) else {}
            if retryable_backpressure:
                decision = {}
            overrides = [*(["--base-sha", base_sha] if reworking else []), *(["--placement", impl_pl] if impl_pl is not None else [])]
            used_branches = {e["branch"] for e in evs if e.get("node") == nid and e.get("branch")
                             and (e.get("type") == "submit" or e.get("type") == "receipt" and e.get("commit"))}
            task_id = last_sub.get("graph") or last_sub.get("feature") or nid
            batch_writer = batch and not is_review
            reroute_on_cap = batch_writer or is_review
            lock, deadline = (batch_route_lock if batch_writer else None), accept.review_leg_run_deadline(a.timeout, _run_deadline, clock=clock)
            capacity_left = lambda: max(0.0, deadline - clock())
            noted_branches = set()  # A capacity wait repeats the dispatch, also through a new route. Look once per claim.
            while True:
                if lock is not None: lock.acquire()
                try:
                    try:
                        decision = rework_writer.writer_decision(
                            decision, base, nid, impl_pl, rewrite, env, cfg_dir, st_cmd,
                            run_json=run_json, capacity_wait=capacity_left, wait_lock=lock, events=evs,
                            step=rework_writer.review_route_step(evs, impl_id, nid) if is_review else
                            f"route {nid}" + (f" (last attempt: {last_reason})" if last_reason else ""),
                        )
                    except ReviewNeedsHuman as exc:
                        if last_reason: exc.args = (f"{exc} (last attempt: {last_reason})",)
                        raise
                    placement = decision.get("placement")
                    if not isinstance(placement, str) or not placement.strip():
                        fail(f"route {nid} missing placement", fmt_cmd(st_cmd, cfg_dir))
                    branch = dispatch.default_branch_for_node(f"{nid}-attempt-{attempt}")
                    if undelivered or refused_reason:
                        if placement != "local":
                            number = attempt
                            if placement in cursor_cloud._CLOUD_ROWS:
                                number += cursor_cloud._prior_retries(history.read_events(), nid)
                            branch = f"workro/{remote_dispatch._cloud_task(task_id, number)}"
                        elif branch in used_branches:
                            # Publication also accepts the node's default branch when it is still unused.
                            branch = dispatch.default_branch_for_node(nid)
                        if branch in used_branches:
                            # This lane cannot use a fresh, publishable branch for the claim. Route another.
                            history.append({"type": "dispatch_failed", "status": "pre_submit_failure", "node": nid,
                                            "attempt": attempt, "fence": claim["fence"], "lane": decision.get("lane_id") or decision["lane"],
                                            "reason": "writer_branch_already_used", "timestamp": time.time()})
                            decision = {}
                            continue
                    if on_routed: on_routed()
                    if is_review and placement != "local":
                        publish_review()
                    elif reworking and placement != "local" and publish_rework is not None:
                        publish_rework()
                    def launch(cmd, dispatch_env):
                        if nid == impl_id and placement in remote_dispatch.CLOUD_BRANCH_PLACEMENTS:
                            target = f"workro/{remote_dispatch._cloud_task(task_id, attempt)}"
                            if target not in noted_branches:
                                note_branch_before(history, cfg_dir, nid, claim, ho.get("repo"), target)
                                noted_branches.add(target)
                        return sh(cmd, dispatch_env)

                    spec = spec_fn(attempt, placement)
                    if reworking and nid == impl_id:
                        if not spec.endswith("\n"):
                            spec += "\n"
                        spec += (f"Add new commits on top of {base_sha}. Never amend, rebase, squash, reset or force push: "
                                 "that commit must stay an ancestor of the branch head.\n")
                    if refused_reason and nid == impl_id and not is_review:
                        spec += f"\nPrevious attempt was not accepted because {_REFUSED_WRITER_REASONS[refused_reason]}.\n"
                    exec_local._atomic_write_bytes(str(sf), spec.encode("utf-8"))
                    disp = run_json(
                        [*base, "dispatch", nid, "--spec-file", str(sf), *overrides,
                         *(["--branch", branch] if reworking or undelivered or refused_reason else []),
                         *(["--agent", decision["agent"], "--model", decision["model"]] if rewrite else [])],
                        pinned_env() if reworking else env, cfg_dir, f"dispatch {nid}", st_cmd,
                        capacity_wait=capacity_left(), allow_reroute=True, reroute_on_cap=reroute_on_cap,
                        review=is_review, resume=resume_cmd if reworking else None, wait_lock=lock,
                        invoke=holds.dispatch(launch, nid, claim, decision, seat_kind),
                    )
                finally:
                    if lock is not None: lock.release()
                # Dispatch atomically checks caps and submits. A capacity refusal lets us read fresh routing state.
                reason = disp.get("reason")
                pre_submit_failure = disp.get("failure_class") == "pre_submit_failure" or reason == "pre_submit_failure"
                if not (pre_submit_failure or accept.is_pool_cap_backpressure(disp) or (reroute_on_cap and reason == "workro_inflight_cap")): break
                decision = {}
        if disp.get("status") == "completed": return placement
        if reworking and disp.get("status") == "submitted" and (placement != "local" or (isinstance(disp.get("dispatch_id"), str) and bool(disp["dispatch_id"].strip()))): task.review_deadline = accept.pause_review_clock(review_state_path, review_state, attempt, 3 * a.timeout)
        did = disp.get("dispatch_id")
        review_leg = accept.ReviewLegCollection(history, nid, attempt, cfg_dir=cfg_dir, placement=placement, did=did, is_review=is_review,
                                               pending_submit=sub_ev if pending_sub else None, timeout_s=a.timeout, run_deadline=_run_deadline, clock=clock)
        if placement != "local":
            if disp.get("status") != "submitted":
                fail(f"non-local placement {placement!r} did not complete during dispatch", fmt_cmd(st_cmd, cfg_dir))
            with holds.collecting(nid, attempt, sub_ev if pending_sub else {}, rt_ev, len(evs), kind=seat_kind, placement=placement):
                retry_leg = review_leg.wait_remote(a.poll_interval, env, run_ok=run_ok, sh=sh, fail=fail, review_time_left=review_time_left)
                p = None if retry_leg else collect_within_deadline(nid, disp.get("dispatch_id"), is_review, placement, _run_deadline)
            if retry_leg:
                return drive(nid, ho, spec_fn, on_routed, _run_deadline=review_leg.retry_deadline)
            col = parse_json(p.stdout)
            if collected(p, col, nid, disp.get("dispatch_id"), is_review): return placement
            if nid == impl_id and _released_refused_writer_reason(history.read_events(), nid) is not None:
                raise _WriterUndelivered
            collected_reason = col.get("reason")
            if is_review and col.get("status") == "failed" and isinstance(collected_reason, str):
                accept.check_remote_review_binding(history, nid, collected_reason, cfg_dir, review_time_left)
                if collected_reason in dispatch._REVIEW_DEAD_REASONS:
                    # A cloud wait can be longer than the run timeout, so the next reviewer gets its own time.
                    next_deadline = None if placement in cursor_cloud._CLOUD_ROWS else review_leg.retry_deadline
                    return drive(nid, ho, spec_fn, on_routed, _run_deadline=next_deadline)
                if collected_reason in MALFORMED_VERDICT: raise MalformedVerdict(f"{nid}: {collected_reason}")
            if renewable(nid): raise _WriterUndelivered
            detail = col.get("reason") or col.get("error") or col.get("status") or p.stderr.strip() or p.stdout.strip() or f"rc={p.returncode}"
            if col.get("status") == "needs_human" and col.get("exit_code") == 20 and (ask := remote_dispatch.latest_ask_lines(history.read_events(), nid)) is not None:
                task.hook = None
                if any(ln.strip() for ln in ask): detail += "\n" + "\n".join(ask)
            if reworking and accept.paused_writer_finished(history.read_events(), nid, attempt): task.review_deadline = accept.resume_review_clock(review_state_path, review_state, review_budget_s)
            fail(f"collect {nid} did not complete (status={col.get('status')!r}, rc={p.returncode}): {detail}", fmt_cmd(resume_cmd, cfg_dir), p.returncode or 1)
        if not isinstance(did, str) or not did.strip():
            fail(f"dispatch {nid} missing dispatch_id", fmt_cmd(st_cmd, cfg_dir))
        def report(cmd, env):
            try:
                return sh(cmd, env)
            finally:
                holds.settle(nid, attempt)

        with holds.collecting(nid, attempt, sub_ev if pending_sub else {}, rt_ev, len(evs), kind=seat_kind):
            reroute_review = review_leg.collect_local(orca_cmd, did, rf, a.poll_interval, env, collect=collect_local)
            dead_writer_reason = None if reroute_review else review_leg.dead_without_report_reason
            if not reroute_review and dead_writer_reason is None:
                if reworking:
                    task.review_deadline = accept.resume_review_clock(review_state_path, review_state, review_budget_s)
                report_cmd = [*base, "report", nid, "--file", str(rf)]
                report_doc = run_json(report_cmd, env, cfg_dir, f"report {nid}", st_cmd, review=is_review, invoke=report)
                if report_doc.get("reason") == "report_artifact_empty" and is_review:
                    write_json(rf, accept.verdictless_report(json.loads(dispatch.read_regular_text(str(rf))), did, fail))
                    run_json(report_cmd, env, cfg_dir, f"report {nid}", st_cmd, invoke=report)
        if reroute_review:
            return drive(nid, ho, spec_fn, on_routed, _run_deadline=review_leg.retry_deadline)
        if dead_writer_reason is not None:
            if reworking:
                task.review_deadline = accept.resume_review_clock(review_state_path, review_state, review_budget_s)
            if a.retry_failed:
                return drive(nid, ho, spec_fn, on_routed, _run_deadline=_run_deadline)
            fail(
                f"{nid} stopped (exit_code=1): {dead_writer_reason}",
                fmt_cmd([*resume_cmd, "--retry-failed"], cfg_dir),
            )
        return placement

    return drive
