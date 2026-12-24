"""Check a reviewed PR head and ask for missing commit statuses in a PR comment."""
import argparse
import json
from itertools import count
import time
from types import SimpleNamespace

from . import ship

_SEEN = {}
_REMEMBER_SECONDS = 600


def _has_failed_status(hosted, task):
    gate = ship._load_deploy_gate()

    def read(endpoint, _sha, _label):
        return hosted.api_endpoint(endpoint, reason="statuses_unverified")

    try:
        statuses = gate.fetch_head_statuses(None, hosted.repo, task.head, task.pr, api_json=read)
    except gate.SignatureCheckError as exc:
        raise ship.Refused(exc.code) from None
    latest = {}
    for entry in statuses:  # The API returns the newest status first.
        context = entry.get("context") if isinstance(entry, dict) else None
        if isinstance(context, str) and context.casefold() in ("88/review", "88/blind"):
            latest.setdefault(context.casefold(), entry.get("state"))
    return any(state in ("failure", "error") for state in latest.values())


def _ask(hosted, task, tier):
    marker = f"<!-- workro-signature-request {task.head} -->"
    endpoint = f"issues/{task.pr}/comments"
    user = hosted.api_endpoint("user", reason="merger_missing")
    login = user.get("login") if isinstance(user, dict) else None
    ship.require(isinstance(login, str) and login, "merger_missing")
    waiting = {"state": "awaiting_signature"}
    for page in count(1):
        comments = hosted.api(f"{endpoint}?per_page=100&page={page}", reason="comments_unverified")
        ship.require(isinstance(comments, list), "comments_unverified")
        for comment in comments:
            ship.require(isinstance(comment, dict) and isinstance(comment.get("body"), str), "comments_unverified")
            if marker in comment["body"] and comment["user"]["login"].casefold() == login.casefold():
                return waiting
        if len(comments) < 100:
            break

    names, reason = "88/review", ""
    if tier == "high":
        names += " and 88/blind"
        reason = " The task was declared high risk." if task.risk == "high" else " The change touches a protected path."
    body = (f"{marker}\nPlease sign head {task.head}. A signature is a commit status on that head. "
            f"Required statuses are {names}.{reason}")
    hosted.pull(task)
    try:
        result = hosted.api(endpoint, {"body": body}, reason="request_unconfirmed")
        ship.require(isinstance(result, dict) and type(result.get("id")) is int and result["id"] > 0
                     and result.get("body") == body, "request_unconfirmed")
    except ship.Refused:
        waiting["request_unconfirmed"] = True
    return waiting


def request_signature(repo, pr, head, risk, hosted, *, remember=True):
    """Return the verifier's decision or a head-specific request for signatures."""
    key = None
    try:
        ship.require(isinstance(repo, str) and ship.REPO.fullmatch(repo) and ".." not in repo
                     and repo == hosted.repo, "invalid_repo")
        ship.require(type(pr) is int and pr > 0, "invalid_pr")
        ship.require(risk in ("small", "normal", "high"), "invalid_risk")
        task = SimpleNamespace(pr=pr, head=ship.sha(head, "invalid_head"), risk=risk)
        key = (repo, pr, task.head, risk)
        statuses = None
        if remember:
            try:
                gate = ship._load_deploy_gate()
                def read(endpoint, _sha, _label):
                    return hosted.api_endpoint(endpoint, reason="statuses_unverified")
                statuses = gate.fetch_head_statuses(None, hosted.repo, task.head, task.pr, api_json=read)
            except ship.Refused:
                _SEEN.pop(key, None)
                statuses = None
            except gate.SignatureCheckError:
                _SEEN.pop(key, None)
                statuses = None
            else:
                seen = _SEEN.get(key)
                if seen is not None and time.monotonic() - seen[1] < _REMEMBER_SECONDS and seen[0] == statuses:
                    return {"state": "awaiting_signature"}
        try:
            hosted.check_open([task])
        except ship.Refused as exc:
            if str(exc) in ("signature_untrusted", "signer_matches_merger"):
                result = {"state": "invalid_signature"}
            else:
                if str(exc) not in ("review_not_success", "blind_not_success"):
                    raise
                if _has_failed_status(hosted, task):
                    result = {"state": "rejected"}
                else:
                    result = _ask(hosted, task, exc.tier)
        else:
            result = {"state": "signed"}
        if remember:
            if statuses is not None and result.get("state") == "awaiting_signature" and "request_unconfirmed" not in result:
                _SEEN[key] = (statuses, time.monotonic())
            else:
                _SEEN.pop(key, None)
        return result
    except ship.Refused as exc:
        if remember and key is not None:
            _SEEN.pop(key, None)
        return {"state": "head_moved" if str(exc) == "pr_head_mismatch" else str(exc)}
    except (KeyError, TypeError, AttributeError, IndexError):
        if remember and key is not None:
            _SEEN.pop(key, None)
        return {"state": "signature_request_unverified"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--risk", required=True)
    args = parser.parse_args(argv)
    try:
        pr = int(args.pr)
    except ValueError:
        result = {"state": "invalid_pr"}
    else:
        result = request_signature(args.repo, pr, args.head, args.risk, ship.Hosted(args.repo), remember=False)
    print(json.dumps(result))
    return {"signed": 0, "awaiting_signature": 20}.get(result["state"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
