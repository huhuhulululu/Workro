"""Remind an Orca worker once when its run inbox records a finished turn."""
import json
import re
import subprocess
import time


_SUBJECT = "Send worker_done for the finished work"
_BODY = ("Your turn ended without worker_done. If your work is finished, send worker_done for this dispatch now, "
         "as your instructions say. If it is not finished, finish it first and then send worker_done.")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def remind_unreported(command, did, show, history, submit, *, inbox_environment, call, clock, deadline, next_check):
    """Return the earliest next inbox check. Recording the send first also covers interrupted sends."""
    now = clock()
    run = show.get("runId")
    if (now < next_check or now >= deadline or history is None or submit.get("sample_ref") != did
            or not _ID.fullmatch(run if isinstance(run, str) else "")):
        return next_check
    if any(record.get("waitingOnHuman") in (True, "true", "yes")
           for record in (show, show.get("worker")) if isinstance(record, dict)):
        return next_check

    next_check = now + 60
    prefix = [command, "orchestration"]
    try:
        inbox = call([*prefix, "inbox", "--environment", inbox_environment, "--run", run, "--limit", "50", "--full", "--json"],
                     min(10, deadline - now))
        doc = json.loads(inbox.stdout)
        if inbox.returncode != 0 or doc.get("ok") is not True:
            return next_check
        escalation = None
        for message in doc["result"]["messages"]:
            kind = message.get("type")
            if kind not in ("escalation", "worker_done"):
                continue
            payload = message.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (ValueError, RecursionError):
                    payload = None
            if not isinstance(payload, dict):
                if kind == "worker_done":
                    return next_check
                continue
            if payload.get("dispatchId") != did:
                continue
            if kind == "worker_done":
                return next_check
            if payload.get("stopReason") == "finished":
                escalation = message.get("id")
        if not _ID.fullmatch(escalation or ""):
            return next_check

        marker = {k: submit[k] for k in ("node", "attempt", "fence", "sample_ref")}
        marker.update(type="supervisor_message", status="worker_reminded")
        with history.exclusive_lock():
            events = history.read_events()
            if submit not in events or any(all(row.get(k) == v for k, v in marker.items()) for row in events):
                return float("inf")
            if clock() >= deadline:
                return next_check
            history.append({**marker, "reason": escalation, "timestamp": time.time()})
        remaining = deadline - clock()
        if remaining > 0:
            call([*prefix, "send", "--environment", "local", "--to", f"dispatch:{did}", "--type", "handoff", "--subject", _SUBJECT,
                  "--body", _BODY], min(10, remaining))
        return float("inf")
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError, subprocess.SubprocessError):
        return next_check
