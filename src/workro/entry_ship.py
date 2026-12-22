"""Engine phase: ship child PRs in journal order, then deploy."""

from __future__ import annotations

import json
from pathlib import Path

from . import accept, dispatch
from .accept_policy import HIGH_RISK_REVIEW_ROLES
from .ledger import Ledger

_PHASE, _LOCAL = "ship", "ship_local.json"


def _merges(journal: dict, run_dir: Path) -> dict[str, str]:
    out = {str(k): v for k, v in (journal.get("merges") or {}).items() if isinstance(v, str)}
    p = run_dir / _LOCAL
    if p.is_file():
        try:
            loc = json.loads(p.read_text(encoding="utf-8")).get("merges")
            if isinstance(loc, dict):
                out.update({str(k): v for k, v in loc.items() if isinstance(k, str) and isinstance(v, str)})
        except (OSError, ValueError, RecursionError):
            pass
    return out


def _save(run_dir: Path, merges: dict[str, str]) -> None:
    t = run_dir / _LOCAL
    tmp = t.with_suffix(".tmp")
    tmp.write_text(json.dumps({"merges": merges}, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(t)


def _verdicts(engine_dir: Path, base_sha: str, head: str) -> list[str]:
    evs = Ledger(str(engine_dir)).read_events()
    nb, nh = accept._normalize_git_sha(base_sha), accept._normalize_git_sha(head)
    nodes = sorted({e.get("node") for e in evs if e.get("node_type") == "review" and isinstance(e.get("node"), str)})
    paths: list[str] = []
    for node in nodes:
        _, rec, bad = dispatch.latest_node(evs, node)
        if bad or rec.get("status") != "completed":
            continue
        rc = rec.get("exit_code")
        if rc is not None and (type(rc) is not int or rc != 0):
            continue
        dec = next((e for e in reversed(evs) if e.get("node") == node and e.get("node_type") == "review" and e.get("type") in ("accept", "reject")), None)
        if not dec or dec.get("type") != "accept" or dec.get("status") != "accepted":
            continue
        if accept._normalize_git_sha(dec.get("commit")) != nb or accept._normalize_git_sha(dec.get("sha")) != nh:
            continue
        rp = rec.get("report_path")
        if isinstance(rp, str) and rp.strip():
            paths.append(rp)
    return paths


def _head(pr: dict) -> str | None:
    h = pr.get("head")
    return h.get("sha") if isinstance(h, dict) else None


def _notify_hosts(hosts: list[dict]) -> list[dict]:
    return [
        {"label": r["name"], "commit": r.get("commit") or "", "drift": int(bool(r.get("drift"))), "release_hash": r.get("release_sha256") or ""}
        for r in hosts
        if isinstance(r, dict) and isinstance(r.get("name"), str)
    ]


def run(run_dir: Path, journal: dict, *, deps) -> dict:
    run_dir = Path(run_dir)
    repo, origin = journal["repo"], journal.get("origin")
    children = journal.get("children") or []
    merges, hosts = _merges(journal, run_dir), list(journal.get("hosts") or [])
    ctx: dict = {"pr": None, "head": None, "merge_commit": None}

    def done(status: str, reason: str, cmd: str = "") -> dict:
        st = {"done": "succeeded", "waiting": "waiting", "refused": "refused"}[status]
        fld: dict = {"phase": _PHASE, "state": st, "reason": reason, "repo": repo}
        if ctx["pr"] is not None:
            fld["pr"] = ctx["pr"]
        if ctx["head"]:
            fld["head"] = ctx["head"]
        if ctx["merge_commit"]:
            fld["merge_commit"] = ctx["merge_commit"]
        nh = _notify_hosts(hosts)
        if nh:
            fld["hosts"] = nh
        if status == "waiting" and cmd:
            fld["resume_command"] = cmd
        deps.notify(run_dir, fld, origin, "status")
        return {"phase": _PHASE, "status": status, "reason": reason, "next_command": cmd, "updates": {"merges": dict(merges), "hosts": list(hosts)}}

    last: str | None = None
    for ch in children:
        pr, head, key = ch["pr"], ch["head"], str(ch["pr"])
        ctx.update(pr=pr, head=head, merge_commit=merges.get(key))
        if key in merges:
            last = merges[key]
            continue
        po = deps.pull(repo, pr)
        ph = _head(po)
        if po.get("merged") and ph == head and isinstance(po.get("merge_commit_sha"), str):
            merges[key], last, ctx["merge_commit"] = po["merge_commit_sha"], po["merge_commit_sha"], po["merge_commit_sha"]
            _save(run_dir, merges)
            continue
        if ph != head:
            return done("refused", "head_moved")
        if po.get("state") == "closed" and not po.get("merged"):
            return done("refused", "pr_not_open")
        sig = deps.request_signature(repo, pr, head, ch["risk"]).get("state")
        if sig == "awaiting_signature":
            return done("waiting", "awaiting_signature", deps.resume_command())
        if sig != "signed":
            return done("refused", sig or "signature_request_unverified")
        try:
            spec = json.loads(Path(ch["spec"]).read_text(encoding="utf-8"))
            allow = spec["allowed_files"]
            if not isinstance(allow, list) or not allow:
                raise ValueError
        except (OSError, ValueError, KeyError, RecursionError):
            return done("refused", "invalid_spec")
        eng = Path(ch["child_run"]) / "engine"
        vps = _verdicts(eng, ch["base_sha"], head)
        need = len(HIGH_RISK_REVIEW_ROLES) if ch["risk"] == "high" else 1
        if len(vps) < need:
            return done("refused", "missing_verdict_file")
        argv = ["--repo", repo, "--pr", str(pr), "--head", head, "--base-sha", ch["base_sha"], "--risk", ch["risk"], "--engine-state-dir", str(eng)]
        for a in allow:
            argv += ["--allowed-file", a]
        for v in vps:
            argv += ["--verdict", v]
        rc, tail = deps.ship(argv)
        pa = deps.pull(repo, pr)
        if pa.get("merged") and _head(pa) == head and isinstance(pa.get("merge_commit_sha"), str):
            merges[key], last, ctx["merge_commit"] = pa["merge_commit_sha"], pa["merge_commit_sha"], pa["merge_commit_sha"]
            _save(run_dir, merges)
            continue
        if rc == 0:
            continue
        t = tail.strip() if isinstance(tail, str) else ""
        return done("refused", f"ship_refused: {t}" if t else "ship_refused")

    if not children:
        return done("done", "ok")
    if not last:
        return done("refused", "missing_merge")

    def record(name: str, answer: dict) -> None:
        hosts.append({"name": name, **answer})

    dr = deps.deploy(repo, last, record)
    if dr == "ok":
        return done("done", "ok")
    if dr == "stops_at_merge":
        return done("waiting", "deploy_by_hand", deps.deploy_command(last))
    return done("refused", dr)