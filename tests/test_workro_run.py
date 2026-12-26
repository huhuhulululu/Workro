"""Integration tests for bin/workro-run using fake workro/orca stubs in isolated temporary checkouts."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from threading import Barrier, Event
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "bin" / "workro-run"
SRC_DIR = REPO_ROOT / "src"
FAKE_AGY_DISPATCH = REPO_ROOT / "tests" / "fixtures" / "remote_dispatch" / "fake_agy_dispatch.sh"

from tests._helpers_cli_run import (  # noqa: E402
    any_stages,
    fake_dispatch_env,
    git_identity_env,
    materialize_e2e_operator,
    policy_docs,
    workro_remote,
    write_exec as _write_exec,
)
from tests.cli_harness import write_synthetic_repo_policy  # noqa: E402
import workro  # noqa: E402
from workro import accept, cli, delivery, exec_local, ledger, orca_probe, schema  # noqa: E402

REPO_KEY = "org-x/repo-y"


def _isolated_checkout(root: Path, workro: Path | None = None) -> Path:
    """Make root a throwaway checkout: a copy of bin/workro-run, src and config linked in, and an optional bin/workro.

    bin/workro-run always runs its sibling bin/workro, so tests place their workro stub there, not on PATH.
    """
    bin_dir = root / "bin"
    bin_dir.mkdir(exist_ok=True)
    driver = bin_dir / "workro-run"
    shutil.copy2(DRIVER, driver)
    (root / "src").symlink_to(SRC_DIR, target_is_directory=True)
    shutil.copytree(REPO_ROOT / "config", root / "config")  # example config; a symlink is refused as a config dir
    if workro is not None:
        shutil.copy2(workro, bin_dir / "workro")
    return driver
PROJ_ID = "proj_synth_0001"
TIP_SHA = "b" * 40


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], text=True, capture_output=True, check=False)
    state = proc.stdout.strip()
    return proc.returncode == 0 and bool(state) and not state.startswith("Z")


def _cleanup_recorded_pids(pids_path: Path) -> None:
    if not pids_path.exists():
        return
    try:
        recorded = [int(tok) for tok in pids_path.read_text(encoding="utf-8").split()]
    except (OSError, ValueError):
        return
    if recorded:
        try:
            os.killpg(recorded[0], signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in recorded:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "note.txt").write_text("hello\n", encoding="utf-8")
    (repo_dir / "AGENTS.md").write_text("# Synthetic Repo Rules\nFollow task scope.\n", encoding="utf-8")
    env = git_identity_env(repo_dir.parent)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, env=env, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, env=env, text=True).strip()


FAKE_ORCA_TEMPLATE = '''#!{python}
import json, os, sys
from pathlib import Path

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
log = Path({log_file!r})
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args[:3] == ["orchestration", "worker-start", "--help"]:
    if cfg.get("break_help"):
        print("orca orchestration worker-start\\nOptions:\\n  --help\\n")
        raise SystemExit(0)
    print(cfg["help_text"])
    raise SystemExit(0)

if args[:2] == ["repo", "list"]:
    print(json.dumps({{"id": "req_1", "ok": True, "result": {{"repos": [{{"id": cfg["proj_id"], "path": cfg["orca_repo_path"]}}], "repoIconIds": {{}}}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    if did == "ctx_synth_blind_primary" and cfg.get("primary_wait"):
        if cfg["primary_wait"] == "slow":
            import time
            state = Path(cfg["review_state"])
            secondary = Path(cfg["poll_dir"], "ctx_synth_blind_secondary.count")
            until = time.monotonic() + 30
            while not secondary.exists() or int(secondary.read_text()) < cfg.get("polls_until_done", 2):
                if time.monotonic() >= until:
                    raise SystemExit("secondary review did not finish first")
                time.sleep(0.02)
            time.sleep(0.3)  # reviewer skew: the primary returns well after the secondary
            if "started" in json.loads(state.read_text()):
                raise SystemExit("coordination clock started before the review round joined")
            Path(cfg["poll_dir"], "primary-waiting").write_text(repr(time.time()))
        else:
            secondary = Path(cfg["poll_dir"], "ctx_synth_blind_secondary.count")
            print(json.dumps({{"result": {{"state": "succeeded" if secondary.exists() else "running"}}}}))
            raise SystemExit(0)
    cnt_path = Path(cfg["poll_dir"]) / f"{{did}}.count"
    n = int(cnt_path.read_text()) + 1 if cnt_path.exists() else 1
    cnt_tmp = cnt_path.with_name(f"{{cnt_path.name}}.{{os.getpid()}}.tmp")
    cnt_tmp.write_text(str(n))
    os.replace(cnt_tmp, cnt_path)
    st = "running" if n < cfg.get("polls_until_done", 2) else cfg.get("worker_state", "succeeded")
    tid = cfg["tasks"][did]
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": tid, "runId": "run_synth_1", "state": st}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "inbox"]:
    if cfg.get("inbox_error"):
        print("mailbox unavailable", file=sys.stderr)
        raise SystemExit(7)
    msgs = []
    for did, payload in cfg.get("inbox_payloads", {{}}).items():
        msgs.append({{"type": "worker_done", "payload": json.dumps(payload)}})
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)

print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''


FAKE_GIT_TEMPLATE = '''#!{python}
import json, subprocess, sys
from pathlib import Path

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
log = Path({log_file!r})
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if "ls-remote" in args:
    branch = args[-1].split("/", 2)[-1]
    if branch in cfg.get("ls_remote_fail_branches", ()):
        print(cfg.get("ls_remote_stderr", "ls-remote failed"), file=sys.stderr)
        raise SystemExit(cfg.get("ls_remote_rc", 128))
    sha = cfg.get("remote_main_sha", "f" * 40)
    print(f"{{sha}}\\trefs/heads/{{branch}}")
    raise SystemExit(0)
raise SystemExit(subprocess.call(["git", *args]))
'''


FAKE_GH_TEMPLATE = '''#!{python}
import fcntl, json, sys
from pathlib import Path

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
log = Path({log_file!r})
args = sys.argv[1:]
body = ""
if "--body-file" in args:
    bf = Path(args[args.index("--body-file") + 1])
    if bf.is_file():
        body = bf.read_bytes().decode("utf-8")
with log.with_suffix(".lock").open("a+", encoding="utf-8") as lfh:
    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
    try:
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"argv": args, "body": body}}) + "\\n")
    finally:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
if args[:2] == ["pr", "view"]:
    import subprocess
    repo = args[args.index("--repo") + 1]
    owner, name = repo.split("/")
    remote = subprocess.run(["git", "--git-dir", str(log.parent / "remote.git"), "rev-parse", "--verify", "-q", "refs/heads/" + args[2]], text=True, capture_output=True)
    if remote.returncode == 0:  # remote writer: GitHub reports the pushed branch head and the PR's own number
        tip, number = remote.stdout.strip(), int(cfg["pr_url"].rstrip("/").rsplit("/", 1)[1])
    else:
        tip = subprocess.check_output(["git", "-C", str(log.parent / "local-writer"), "rev-parse", "HEAD"], text=True).strip()
        number = 99
    print(json.dumps(dict(number=number, url=cfg["pr_url"], state="OPEN", headRefName=args[2], headRefOid=cfg.get("head_oid", tip),
                          baseRefName="main", isCrossRepository=False, headRepository=dict(name=name), headRepositoryOwner=dict(login=owner))))
    raise SystemExit(0)
if cfg.get("fail_rc"):
    print(cfg.get("fail_stderr", "gh failed"), file=sys.stderr)
    raise SystemExit(cfg["fail_rc"])
print(cfg.get("pr_url", "https://github.com/org-x/repo-y/pull/77"))
raise SystemExit(0)
'''


FAKE_WORKRO_TEMPLATE = '''#!{python}
import fcntl, hashlib, json, os, sys, time
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import cli, exec_local, schema

cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))
log = Path({log_file!r})

args = sys.argv[1:]
state_dir = None
if len(args) >= 2 and args[0] == "--state-dir":
    state_dir = args[1]
    args = args[2:]

cmd = args[0] if args else ""
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps([cmd, *args[1:]]) + "\\n")

fail_at = cfg.get("fail_at")
if fail_at and cmd == fail_at.get("cmd") and (not fail_at.get("node") or (len(args) > 1 and args[1] == fail_at["node"])):
    max_fails = fail_at.get("fail_times")
    cnt_path = Path({state_file!r}).with_suffix(".fail_count")
    seen = int(cnt_path.read_text(encoding="utf-8")) if cnt_path.exists() else 0
    if max_fails is None or seen < max_fails:
        cnt_tmp = cnt_path.with_name(f"{{cnt_path.name}}.{{os.getpid()}}.tmp")
        cnt_tmp.write_text(str(seen + 1), encoding="utf-8")
        os.replace(cnt_tmp, cnt_path)
        print(json.dumps(fail_at.get("body", {{"ok": False, "reason": "injected_failure"}})))
        raise SystemExit(fail_at.get("rc", 1))

db_path = Path(state_dir) / "stub-db.json"
db_path.parent.mkdir(parents=True, exist_ok=True)
db_lock = db_path.with_suffix(".lock").open("w")
fcntl.flock(db_lock, fcntl.LOCK_EX)
db = json.loads(db_path.read_text(encoding="utf-8")) if db_path.exists() else {{"handovers": {{}}, "planned": [], "claimed": None, "routed": {{}}, "specs": {{}}, "reports": {{}}}}

def save_db():
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_text(json.dumps(db), encoding="utf-8")

def append_ledger(ev):
    # Recorded identity overrides per node kind and event type; None drops the field.
    role = "review" if "-rev" in ev["node"] else "implement"
    for key, value in cfg.get("recorded", {{}}).get(role + "_" + ev["type"], {{}}).items():
        ev[key] = value
        if value is None:
            del ev[key]
    lp = Path(state_dir) / "ledger.jsonl"
    lp.parent.mkdir(parents=True, exist_ok=True)
    with lp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev) + "\\n")

if cmd == "intake-handover":
    doc = json.loads(Path(args[1]).read_text(encoding="utf-8"))
    if not schema.validate(doc, cli.HANDOVER):
        print(json.dumps({{"error": "invalid handover"}}))
        raise SystemExit(2)
    nid = doc["item_ref"]
    db["handovers"][nid] = doc
    save_db()
    print(json.dumps({{"accepted": True, "handover_id": nid}}))
elif cmd == "plan":
    nid = args[1]
    db["planned"].append(nid)
    save_db()
    print(json.dumps({{"accepted": True, "nodes": [nid]}}))
elif cmd == "next":
    nid = os.environ.get("WORKRO_NEXT_NODE") or db["planned"][0]
    if nid in db["planned"]:
        db["planned"].remove(nid)
    db["claimed"] = nid
    att = cfg.get("next_attempt", 1)
    if cfg.get("track_attempts"):
        att = db.setdefault("attempts", {{}}).get(nid, cfg.get("attempt_base", 0)) + 1
        db["attempts"][nid] = att
        append_ledger({{"type": "claim", "node": nid, "attempt": att, "fence": att, "status": "claimed"}})
    save_db()
    print(json.dumps({{"claimable": True, "node": nid, "attempt": att, "fence": att if cfg.get("track_attempts") else len(db["handovers"])}}))
elif cmd == "route":
    nid = args[1]
    ho = db["handovers"][nid]
    is_rev = ho["kind"] == "review"
    if not is_rev and cfg.get("route_delay_s"):
        time.sleep(float(cfg["route_delay_s"]))
    placement = cfg.get("impl_placement", "local") if not is_rev else cfg.get("review_placement", "local")
    family = {{"blind_secondary": "google", "security": "xai"}}.get(ho.get("review_role"), "anthropic") if ho["risk_tier"] == "high" and is_rev else (cfg.get("review_family", "fam-b") if is_rev else cfg.get("impl_family", "fam-a"))
    if not is_rev and "impl_rework_family" in cfg and db.get("attempts", {{}}).get(nid, 1) >= 2:
        family = cfg["impl_rework_family"]
    if is_rev and ho["writer_node"]["actual_family"] == family:
        print(json.dumps({{"routed": False, "reason": "no_legal_candidate"}}))
        raise SystemExit(1)
    if "implement_route" in cfg.get("recorded", {{}}) and not is_rev:
        route_att = db.get("attempts", {{}}).get(nid, 1)
        append_ledger({{"type": "route", "node": nid, "attempt": route_att, "fence": route_att, "placement": placement}})
    db["routed"][nid] = {{"placement": placement, "family": family}}
    save_db()
    print(json.dumps({{"routed": True, "decision": {{"placement": placement, "family": family, "agent": "agy", "model": "m1", "lane_id": "l1"}}}}))
elif cmd == "dispatch":
    nid = args[1]
    spec_file = args[args.index("--spec-file") + 1]
    db["specs"][nid] = Path(spec_file).read_text(encoding="utf-8")
    save_db()
    ho = db["handovers"][nid]
    rt = db["routed"][nid]
    cur_att = db.get("attempts", {{}}).get(nid, cfg.get("attempt", 1))
    if rt["placement"] != "local":
        if cfg.get("remote_async"):
            br = cfg.get("remote_branch", "workro/t1-impl")
            term = cfg.get("remote_terminal", "term_synth_01")
            append_ledger({{"type": "submit", "node": nid, "node_type": ho["kind"], "attempt": cur_att, "fence": cur_att, "status": "submitted", "state": "submitted", "placement": rt["placement"], "lane": "l1", "sample_ref": term, "branch": br, "sha": ho["base_sha"], "family": rt["family"], "risk": ho["risk_tier"], "exit_code": 0}})
            print(json.dumps({{"dispatched": True, "status": "submitted", "dispatch_outcome": "dispatched", "dispatch_id": term, "branch": br}}))
            raise SystemExit(0)
        if cfg.get("remote_supported"):
            br = cfg.get("remote_branch", "workro/t1-impl")
            rc = cfg.get("remote_exit_code", 0)
            st = cfg.get("remote_receipt_status", "completed" if rc == 0 else "failed")
            append_ledger({{"type": "submit", "node": nid, "attempt": 1, "fence": 1, "status": "submitted", "placement": rt["placement"], "branch": br, "sha": ho["base_sha"], "family": rt["family"], "risk": ho["risk_tier"], "exit_code": 0}})
            rec_ev = {{"type": "receipt", "node": nid, "status": st, "placement": rt["placement"], "branch": br, "sha": ho["base_sha"], "family": rt["family"], "exit_code": rc}}
            if cfg.get("remote_record_commit", True):
                rec_ev["commit"] = cfg["tip_sha"]
            append_ledger(rec_ev)
            if cfg.get("remote_unknown_submitted"):
                append_ledger({{"type": "unknown_submitted", "node": nid, "status": "needs_you", "reason": "out_of_scope_or_manual"}})
            print(json.dumps({{"dispatched": True, "status": "completed", "dispatch_outcome": "dispatched"}}))
            raise SystemExit(0)
        print(json.dumps({{"dispatched": False, "dispatch_outcome": "refused", "reason": "non_local_placement"}}))
        raise SystemExit(1)
    is_rev = ho["kind"] == "review"
    did = "ctx_synth_rev_1" if is_rev else "ctx_synth_impl_1"
    if is_rev and (role := ho.get("review_role")):
        did = "ctx_synth_" + role
    if nid.endswith("-verdict-retry"):
        did += "_retry"
    wt = cfg["review_wt"] if is_rev else cfg["writer_wt"]
    binding = {{}} if is_rev else {{"attempt": cur_att, "fence": cur_att, "branch": "workro/" + nid}}
    if not is_rev and rt["family"] in cfg.get("impl_models", {{}}):
        binding.update(model=cfg["impl_models"][rt["family"]], effort="high")
    append_ledger({{"type": "submit", "node": nid, **binding, "status": "submitted", "worktree_path": wt, "sha": ho["base_sha"], "family": rt["family"], "risk": ho["risk_tier"], "sample_ref": did}})
    if is_rev:
        vp = exec_local.verdict_path_for(state_dir, nid, nid, 1)
        Path(vp).parent.mkdir(parents=True, exist_ok=True)
        verdict = cfg.get("review_verdicts", {{}}).get(ho.get("review_role"), cfg.get("review_verdict", "approve"))
        if nid.endswith("-verdict-retry"):
            verdict = cfg.get("retry_verdict", verdict)
        Path(vp).write_text(json.dumps({{"repo": cfg.get("review_repo", ho["repo"]), "base": ho["base_sha"], "tip": cfg.get("review_tip_sha", cfg["tip_sha"]), "diff_sha256": "c" * 64, "verdict": verdict}}), encoding="utf-8")
        orca_path = Path({orca_state_file!r})
        orca_cfg = json.loads(orca_path.read_text(encoding="utf-8"))
        orca_cfg["inbox_payloads"][did] = {{"taskId": "task_synth_rev_1", "dispatchId": did, "outcome": "succeeded", "reportPath": vp}}
        orca_cfg["tasks"][did] = "task_synth_rev_1"
        update = orca_path.with_name(f"{{orca_path.name}}.{{os.getpid()}}.tmp")
        update.write_text(json.dumps(orca_cfg), encoding="utf-8")
        update.replace(orca_path)
    print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": wt}}))
elif cmd == "collect":
    nid = args[1]
    ho = db["handovers"][nid]
    rt = db["routed"][nid]
    br = cfg.get("remote_branch", "workro/t1-impl")
    if prior := cfg.get("collect_already_collected"):
        # The killed driver's collect already recorded this receipt; a second collect refuses without a ledger write.
        prior_ok = prior == "completed"
        append_ledger({{"type": "receipt", "node": nid, "attempt": 1, "fence": 1, "sample_ref": cfg.get("remote_terminal", "term_synth_01"), "status": prior, "state": prior, "reason": "pushed" if prior_ok else "failed", "exit_code": 0 if prior_ok else 1, "placement": rt["placement"], "lane": "l1", "branch": br, "sha": ho["base_sha"], "family": rt["family"], **({{"commit": cfg["tip_sha"]}} if prior_ok else {{}})}})
        print(json.dumps({{"collected": False, "status": "failed", "outcome": "refused", "reason": "already_collected"}}))
        raise SystemExit(1)
    st = cfg.get("collect_status", "completed")
    ec = cfg.get("collect_exit_code", 0 if st == "completed" else (20 if st == "needs_human" else 1))
    reason = cfg.get("collect_reason", "pushed" if st == "completed" else ("out_of_scope_or_manual" if st == "needs_human" else "failed"))
    commit = cfg["tip_sha"] if (st == "completed" and cfg.get("remote_record_commit", True)) else None
    cur_att = db.get("attempts", {{}}).get(nid, cfg.get("attempt", 1))
    term = cfg.get("remote_terminal", "term_synth_01")
    rec_ev = {{"type": "receipt", "node": nid, "attempt": cur_att, "fence": cur_att, "sample_ref": term, "status": st, "state": st, "placement": rt["placement"], "branch": br, "sha": ho["base_sha"], "family": rt["family"], "exit_code": ec, "reason": reason}}
    if commit:
        rec_ev["commit"] = commit
    append_ledger(rec_ev)
    if cfg.get("collect_confirmed_release"):
        append_ledger({{"type": "worker_release", "node": nid, "attempt": cur_att, "fence": cur_att, "sample_ref": term, "status": "released", "state": "released", "reason": reason}})
        append_ledger({{"type": "release", "node": nid, "attempt": cur_att, "fence": cur_att, "status": "attempt_failed", "reason": reason}})
    if st == "needs_human" or cfg.get("remote_unknown_submitted"):
        append_ledger({{"type": "unknown_submitted", "node": nid, "status": "needs_you", "reason": reason}})
    print(json.dumps({{"collected": st == "completed", "status": st, "branch": br, "commit": commit, "exit_code": ec, "reason": reason}}))
    raise SystemExit(cfg.get("collect_rc", 0 if st == "completed" else 1))
elif cmd == "report":
    nid = args[1]
    rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))
    db["reports"][nid] = rep
    save_db()
    ho = db["handovers"][nid]
    rt = db["routed"][nid]
    cur_att = db.get("attempts", {{}}).get(nid, cfg.get("attempt", 1))
    if ho["kind"] == "implement" and cfg.get("impl_report_fail_attempt") == cur_att:
        append_ledger({{"type": "receipt", "node": nid, "attempt": cur_att, "fence": cur_att, "sample_ref": rep.get("dispatchId"), "status": "failed", "state": "failed", "sha": ho["base_sha"], "family": rt["family"], "exit_code": 1, "reason": "local_report_failed"}})
        print(json.dumps({{"reported": False, "status": "failed", "reason": "local_report_failed"}}))
        raise SystemExit(1)
    ev = {{"type": "receipt", "node": nid, "attempt": cur_att, "fence": cur_att, "status": "completed", "sha": ho["base_sha"], "family": rt["family"], "exit_code": 0}}
    if rep.get("dispatchId"):
        ev["sample_ref"] = rep["dispatchId"]
    if ho["kind"] == "implement":
        ev["commit"] = cfg["tip_sha"]
    else:
        if "reportPath" not in rep:
            print(json.dumps({{"reported": False, "reason": "invalid_report_file"}}))
            raise SystemExit(1)
        rel_rp = "reports/" + nid + "/attempt-1.json"
        dest_rp = Path(state_dir) / rel_rp
        dest_rp.parent.mkdir(parents=True, exist_ok=True)
        dest_rp.write_bytes(Path(rep["reportPath"]).read_bytes())
        ev["report_path"] = rel_rp
    append_ledger(ev)
    print(json.dumps({{"reported": True, "status": "completed", "node_id": nid}}))
elif cmd == "accept":
    nid = args[1]
    if capture := os.environ.get("FIXTURE_POLICY_CAPTURE"):
        fcntl.flock(db_lock, fcntl.LOCK_UN)
        config = Path(os.environ["WORKRO_CONFIG_DIR"])
        ap_path = config / "accept-policy.json"
        content = ap_path.read_bytes()
        target = Path(capture) / nid
        ready = target.with_suffix(".ready")
        ready.write_text(json.dumps({{"path": str(ap_path), "content": content.decode(),
                                     "mode": ap_path.stat().st_mode & 0o777,
                                     "digest": hashlib.sha256(content).hexdigest(),
                                     "pin": os.environ.get("WORKRO_RUN_ACCEPT_POLICY_SHA256")}}))
        ready.replace(target)
        if nid.endswith("-rev"):
            deadline = time.monotonic() + 60
            while not (Path(capture) / "continue").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            target.with_suffix(".after").write_bytes(ap_path.read_bytes())
    if nid.endswith("-rev") and os.environ.get("FIXTURE_POLICY_TAMPER"):
        ap_path = Path(os.environ["WORKRO_CONFIG_DIR"]) / "accept-policy.json"
        ap_path.chmod(0o600)
        ap_path.write_text('{{"verify_commands":["false"]}}')
    print(json.dumps({{"accepted": True, "ok": True, "node": nid}}))
elif cmd == "open-pr":
    nid = args[1]
    title = args[args.index("--title") + 1]
    base_b = args[args.index("--base") + 1] if "--base" in args else "main"
    pr_num = (cfg.get("pr_numbers") or {{}}).get(nid)
    extra = {{"pr_number": pr_num, "pr_url": f"https://github.com/org-x/repo-y/pull/{{pr_num}}"}} if pr_num else {{}}
    print(json.dumps({{"opened": True, "ok": True, "node": nid, "title": title, "base_branch": base_b, "branch": "workro/" + nid, **extra}}))
else:
    print(json.dumps({{"error": "unknown cmd " + cmd}}))
    raise SystemExit(2)
'''


class _WorkroRunDriverBase:
    """Shared isolated checkout and fake CLI fixture for bin/workro-run driver tests."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-run-test-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home_dir = self.tmp / "home"
        self.home_dir.mkdir(mode=0o700)
        self.scratch_tmp = self.tmp / "tmpdir"
        self.scratch_tmp.mkdir(mode=0o700)
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.other_repo = self.tmp / "other-clone"
        self.other_repo.mkdir()
        self.writer_wt = self.tmp / "wt-writer"
        self.writer_wt.mkdir()
        self.review_wt = self.tmp / "wt-review"
        self.review_wt.mkdir()
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.driver = _isolated_checkout(self.tmp)
        self.stub_bin = self.tmp / "bin"
        self.poll_dir = self.tmp / "polls"
        self.poll_dir.mkdir()
        self.task_file = self.tmp / "task.txt"
        self.task_file.write_text("Update note.txt cleanly.\n", encoding="utf-8")
        self.orca_log = self.tmp / "orca.log"
        self.workro_log = self.tmp / "workro.log"
        self.gh_log = self.tmp / "gh.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.workro_state = self.tmp / "workro-state.json"
        self.gh_state = self.tmp / "gh-state.json"
        self.git_state = self.tmp / "git-state.json"
        self.git_log = self.tmp / "git.log"
        self._write_local_exec()
        write_synthetic_repo_policy(self.cfg_dir, REPO_KEY)
        self.remote_main_sha = self._push_remote_main()
        self._write_stubs()

    def _git_env(self) -> dict[str, str]:
        return git_identity_env(self.home_dir, isolate_config=True)

    def _push_remote_main(self) -> str:
        bare = self.tmp / "remote.git"
        env = self._git_env()
        if not bare.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=env, check=True)
            subprocess.run(["git", "-C", str(self.repo_dir), "push", "-q", bare.as_uri(), "HEAD:refs/heads/main"], env=env, check=True)
            subprocess.run(["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"], env=env, check=True)
        return subprocess.check_output(["git", "ls-remote", bare.as_uri(), "refs/heads/main"], env=env, text=True).split()[0]

    def _write_local_exec(self, *, repo_path: Path | None = None, include_push_url: bool = True, push_url: str | None = None, extra: dict | None = None, git_cmd: str = "git") -> None:
        doc: dict = {
            "repos": {REPO_KEY: str(repo_path or self.repo_dir)},
            "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"},
            "worktree_selectors": {REPO_KEY: "new-top-level"},
            "agents": {"agy": "antigravity", "cursor": "cursor"},
            "entries": {"orca_cmd": "orca", "git_cmd": git_cmd},
        }
        if include_push_url:
            doc["repo_push_urls"] = {REPO_KEY: push_url or (self.tmp / "remote.git").as_uri()}
        if extra:
            doc.update(extra)
        (self.cfg_dir / "local-exec.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")

    def _init_remote_branch(self, branch: str, *, extra_files: dict[str, str] | None = None) -> str:
        bare = self.tmp / "remote.git"
        if not bare.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        work = self.tmp / f"remote-work-{branch.replace('/', '_')}"
        env = git_identity_env(self.tmp)
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work)], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=env, check=True)
        (work / "note.txt").write_text(f"updated on {branch}\n", encoding="utf-8")
        for rel, content in (extra_files or {}).items():
            (work / rel).write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"commit on {branch}"], env=env, check=True)
        sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=env, text=True).strip()
        subprocess.run(["git", "-C", str(work), "push", "-q", f"file://{bare}", f"HEAD:refs/heads/{branch}"], env=env, check=True)
        return sha

    def _write_stubs(self, *, orca_overrides: dict | None = None, workro_overrides: dict | None = None, gh_overrides: dict | None = None, git_overrides: dict | None = None, use_fake_git: bool = False, push_url: str | None = None) -> None:
        orca_cfg = {
            "proj_id": PROJ_ID,
            "orca_repo_path": str(self.repo_dir),
            "help_text": orca_probe.build_fake_worker_start_help(),
            "poll_dir": str(self.poll_dir),
            "polls_until_done": 2,
            "tasks": {"ctx_synth_impl_1": "task_synth_impl_1", "ctx_synth_rev_1": "task_synth_rev_1"},
            "inbox_payloads": {
                "ctx_synth_impl_1": {
                    "taskId": "task_synth_impl_1",
                    "dispatchId": "ctx_synth_impl_1",
                    "outcome": "succeeded",
                    "filesModified": ["note.txt"],
                },
            },
        }
        if orca_overrides:
            orca_cfg.update(orca_overrides)
        self.orca_state.write_text(json.dumps(orca_cfg), encoding="utf-8")

        workro_cfg = {
            "writer_wt": str(self.writer_wt),
            "review_wt": str(self.review_wt),
            "tip_sha": TIP_SHA,
        }
        if workro_overrides:
            workro_cfg.update(workro_overrides)
        self.workro_state.write_text(json.dumps(workro_cfg), encoding="utf-8")

        gh_cfg = {"pr_url": f"https://github.com/{REPO_KEY}/pull/77"}
        if gh_overrides:
            gh_cfg.update(gh_overrides)
        self.gh_state.write_text(json.dumps(gh_cfg), encoding="utf-8")

        git_cfg = {"remote_main_sha": self.remote_main_sha}
        if git_overrides:
            git_cfg.update(git_overrides)
        self.git_state.write_text(json.dumps(git_cfg), encoding="utf-8")
        if use_fake_git:
            _write_exec(
                self.stub_bin / "git-fake",
                FAKE_GIT_TEMPLATE.format(python=sys.executable, state_file=str(self.git_state), log_file=str(self.git_log)),
            )
            self._write_local_exec(git_cmd=str(self.stub_bin / "git-fake"), push_url=push_url)

        _write_exec(
            self.stub_bin / "gh",
            FAKE_GH_TEMPLATE.format(python=sys.executable, state_file=str(self.gh_state), log_file=str(self.gh_log)),
        )
        _write_exec(
            self.stub_bin / "orca",
            FAKE_ORCA_TEMPLATE.format(python=sys.executable, state_file=str(self.orca_state), log_file=str(self.orca_log)),
        )
        _write_exec(
            self.stub_bin / "workro",
            FAKE_WORKRO_TEMPLATE.format(
                python=sys.executable,
                src_dir=str(SRC_DIR),
                state_file=str(self.workro_state),
                orca_state_file=str(self.orca_state),
                log_file=str(self.workro_log),
            ),
        )

    def _run_driver(self, extra_args: list[str] | None = None, *, review_budget=None, process_timeout=None, extra_env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "python3 -c 'print(1)'",
            "--data-level", "normal",
            "--title", "feat: synthetic note update",
            "--state-dir", str(self.state_dir),
            "--run-id", "t1",
            "--poll-interval", "0.01",
            "--timeout", "30",
            *(extra_args or []),
        ]
        if review_budget is not None:
            cmd = [sys.executable, "-c", "import runpy, sys\n"
                   "main = runpy.run_path(sys.argv.pop(1))['main']\n"
                   "main.__globals__['REVIEW_BUDGET_S'] = float(sys.argv.pop(1))\nmain()",
                   cmd[0], str(review_budget), *cmd[1:]]
        return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False, timeout=process_timeout)

    def _batch_cmd(self, *changes, run_id="planner", state=None):
        cmd = [str(self.driver), "--repo", REPO_KEY, "--data-level", "normal",
               "--config-dir", str(self.cfg_dir), "--state-dir", str(state or self.state_dir),
               "--run-id", run_id, "--base-sha", self.base_sha,
               "--poll-interval", "0.01", "--timeout", "60", "--scope-check-off"]
        for index, change in enumerate(changes):
            spec = self.tmp / f"{run_id}-{index}.json"
            spec.write_text(json.dumps({"id": f"task-{index}", "task_file": self.task_file.name,
                                        "title": f"task {index}", "allowed_files": [f"file-{index}.txt"],
                                        "verify": ["true"], **change}))
            cmd.extend(("--task-spec", str(spec)))
        return cmd

    def _fixture_env(self, **extra):
        return {**self._git_env(), "PATH": f"{self.stub_bin}{os.pathsep}{os.environ['PATH']}",
                "TMPDIR": str(self.scratch_tmp),
                "WORKRO_CONFIG_DIR": str(self.cfg_dir), **extra}

    def _assert_batch_refused(self, diagnostic, *changes):
        proc = subprocess.run(self._batch_cmd(*changes), env=self._fixture_env(),
                              capture_output=True, text=True, timeout=60)
        self.assertIn(diagnostic, proc.stderr)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.workro_log.exists())

    def _commit_files(self, files: dict[str, str]) -> str:
        env = git_identity_env(self.home_dir)
        for rel, text in files.items():
            (self.repo_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo_dir / rel).write_text(text, encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "--", *files], env=env, check=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-q", "-m", "newer"], env=env, check=True)
        return subprocess.check_output(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], env=env, text=True).strip()

    def _read_log(self, path: Path) -> list[list[str]]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _assert_pr_refusal_prints_no_command(self, reason: str, gh: dict) -> None:
        branch = f"workro/{reason.replace('_', '-')}"
        self._write_stubs(
            workro_overrides=workro_remote(remote_branch=branch, tip_sha=self._init_remote_branch(branch)),
            gh_overrides=gh,
        )
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(f"remote PR open refused for t1-impl: {reason}", proc.stderr)
        for leaked in ("gh pr", "--body-file", "auth failed", "Next command", str(self.tmp), "pr-body"):
            self.assertNotIn(leaked, proc.stderr)
        self.assertEqual(sum(c["argv"][:2] == ["pr", "create"] for c in self._read_log(self.gh_log)), 1)


class WorkroRunDriverTests(_WorkroRunDriverBase, unittest.TestCase):

    def test_intake_scope_check_reads_pinned_base_not_newer_head_or_dirty_tree(self):
        self.task_file.write_text("Update `pinned_ident` in note.txt.\n", encoding="utf-8")
        self._commit_files({"other.txt": "pinned_ident\n"})
        (self.repo_dir / "AGENTS.md").write_text("pinned_ident dirty\n", encoding="utf-8")
        (self.repo_dir / "untracked.txt").write_text("pinned_ident\n", encoding="utf-8")
        pinned = self._run_driver(["--base-sha", self.base_sha])
        self.assertNotIn("scope check refused", pinned.stderr)
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertTrue(self.workro_log.exists())
        # Negative control: with no pinned base the newer HEAD commit is checked and refuses.
        self.workro_log.unlink()
        refused = self._run_driver(["--run-id", "t-head"])
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertIn("ref pinned_ident: other.txt", refused.stderr)
        self.assertNotIn("AGENTS.md", refused.stderr.split("Next command:", 1)[0])
        self.assertNotIn("untracked.txt", refused.stderr)
        self.assertFalse(self.workro_log.exists())

    def test_intake_scope_check_fails_closed_on_flag_like_or_unknown_base_sha(self):
        for bad in ("-x", "--output=/dev/null", "f" * 40, "HEAD:note.txt"):
            with self.subTest(base_sha=bad):
                proc = self._run_driver([f"--base-sha={bad}"])
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("invalid base_sha", proc.stderr)
                self.assertFalse(self.workro_log.exists())

    def test_intake_unlisted_companion_test_is_advisory_and_outside_ref_still_refuses(self):
        self._commit_files({"src/workro/pinmod.py": "X = 1\n", "tests/test_pinmod.py": "from workro import pinmod\n",
                            "other.txt": "pinned_ident\n"})
        self.task_file.write_text("Update src/workro/pinmod.py.\n", encoding="utf-8")
        proc = self._run_driver(["--allowed-file", "src/workro/pinmod.py"])
        self.assertIn("advisory", proc.stderr)
        self.assertIn("companion-test workro.pinmod: tests/test_pinmod.py", proc.stderr)
        self.assertNotIn("scope check refused", proc.stderr)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.task_file.write_text("Update `pinned_ident` in src/workro/pinmod.py.\n", encoding="utf-8")
        refused = self._run_driver(["--allowed-file", "src/workro/pinmod.py", "--run-id", "t-out"])
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertIn("ref pinned_ident: other.txt", refused.stderr)
        self.assertNotIn("tests/test_pinmod.py", refused.stderr.split("scope check refused", 1)[1].split("Next command:", 1)[0])

    def test_live_planner_refuses_symlink_outside_registered_checkout(self):
        (self.repo_dir / "escape").symlink_to(self.other_repo, target_is_directory=True)
        self._assert_batch_refused("outside the repo checkout",
                                   {"depends_on": [], "allowed_files": ["escape/file.py"]})

    def test_live_planner_requires_nonempty_verify_even_with_global_default(self):
        (self.cfg_dir / "accept-policy.json").write_text('{"verify_commands":["true"]}')
        self._assert_batch_refused("verify must be a non-empty list", {"depends_on": [], "verify": []})

    def test_live_planner_detects_ast_companion_test_overlap(self):
        tests = self.repo_dir / "tests"
        tests.mkdir()
        (tests / "test_contract.py").write_text("from planner_example import contract\n")
        cmd = self._batch_cmd({"depends_on": [], "allowed_files": ["planner_example.py"]},
                              {"allowed_files": ["tests/test_contract.py"]})
        proc = subprocess.run(cmd, env=self._fixture_env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("file_overlap", proc.stderr)

    def test_live_planner_rejects_bare_hard_deps(self):
        self._assert_batch_refused("missing_dependency_evidence", {}, {"hard_deps": ["task-0"]})

    def test_live_planner_persists_manifest_node_map(self):
        lock = "lockfile:fixture.lock"
        child = {"id": "outputs", "shared_resources": [lock], "depends_on": [
            {"id": "inputs", "evidence": {"kind": "resource", "ref": lock}},
        ]}
        parent = {"id": "inputs", "shared_resources": [lock]}
        proc = subprocess.run(self._batch_cmd(child, parent), env=self._fixture_env(),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        db = json.loads((self.state_dir / "stub-db.json").read_text())
        metadata = json.loads((self.state_dir / "run-metadata.json").read_text())
        self.assertEqual(metadata["manifest_node_map"], {"outputs": "planner-1-impl", "inputs": "planner-2-impl"})
        self.assertNotIn("ci_run_map", metadata)
        self.assertNotIn("runs", metadata)
        for runtime_node in metadata["manifest_node_map"].values():
            self.assertEqual(db["handovers"][runtime_node]["base_sha"], self.base_sha)

    def test_batch_auto_merge_off_records_pr_ci_run_via_fake_gh(self):
        self._write_stubs(workro_overrides={"pr_numbers": {"planner-1-impl": 101}})
        _write_exec(
            self.stub_bin / "gh",
            f"""#!{sys.executable}
import json, sys
args = sys.argv[1:]
if args[:2] == ["run", "list"]:
    sha = args[args.index("--commit") + 1]
    print(json.dumps([{{
        "databaseId": 88421,
        "headSha": sha,
        "status": "completed",
        "conclusion": "success",
        "startedAt": "2026-12-14T10:00:00Z",
        "createdAt": "2026-12-14T09:59:55Z",
        "updatedAt": "2026-12-14T10:02:15Z",
    }}]))
    raise SystemExit(0)
print("unexpected gh call", args, file=sys.stderr)
raise SystemExit(2)
""",
        )
        spec = {"id": "solo", "depends_on": []}
        proc = subprocess.run(self._batch_cmd(spec), env=self._fixture_env(),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        metadata = json.loads((self.state_dir / "run-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["manifest_node_map"], {"solo": "planner-1-impl"})
        self.assertEqual(metadata["ci_run_map"], {"solo": 88421})
        self.assertEqual(len(metadata["runs"]), 1)
        row = metadata["runs"][0]
        self.assertEqual(row["task_id"], "solo")
        self.assertEqual(row["run_id"], 88421)
        self.assertEqual(row["pr_number"], 101)
        self.assertEqual(row["repo"], REPO_KEY)
        self.assertEqual(row["conclusion"], "success")
        self.assertEqual(row["started_at"], "2026-12-14T10:00:00Z")
        self.assertEqual(row["completed_at"], "2026-12-14T10:02:15Z")

    def test_batch_auto_merge_off_gh_failure_records_nothing_and_prints_reason(self):
        self._write_stubs(workro_overrides={"pr_numbers": {"planner-1-impl": 102}})
        _write_exec(
            self.stub_bin / "gh",
            f"""#!{sys.executable}
import sys
print("gh auth token missing", file=sys.stderr)
raise SystemExit(1)
""",
        )
        proc = subprocess.run(self._batch_cmd({"id": "solo", "depends_on": []}), env=self._fixture_env(),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        metadata = json.loads((self.state_dir / "run-metadata.json").read_text(encoding="utf-8"))
        self.assertNotIn("ci_run_map", metadata)
        self.assertNotIn("runs", metadata)
        self.assertIn("ci_run_map not recorded", proc.stderr)

    def test_hand_ci_wait_polls_until_limit_with_and_without_no_auto_merge(self):
        self._write_stubs(
            orca_overrides={"polls_until_done": 1},
            workro_overrides={"pr_numbers": {"hand-noam-1-impl": 103, "hand-auto-1-impl": 104, "hand-other-1-impl": 105}},
        )
        for no_auto_merge, run_id, env_val in ((True, "hand-noam", None), (False, "hand-auto", None), (True, "hand-other", "ONCE")):
            with self.subTest(no_auto_merge=no_auto_merge, ci_observe=env_val):
                state = self.tmp / f"state-{run_id}"
                calls_file = self.tmp / f"gh-calls-{run_id}.log"
                _write_exec(
                    self.stub_bin / "gh",
                    f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ["run", "list"]:
    sha = args[args.index("--commit") + 1]
    with Path({str(calls_file)!r}).open("a", encoding="utf-8") as fh:
        fh.write(sha + "\\n")
    print(json.dumps([{{
        "databaseId": 88501,
        "headSha": sha,
        "status": "in_progress",
        "conclusion": None,
        "startedAt": "2026-12-14T10:00:00Z",
        "createdAt": "2026-12-14T09:59:55Z",
        "updatedAt": "2026-12-14T10:00:05Z",
    }}]))
    raise SystemExit(0)
print("unexpected gh call", args, file=sys.stderr)
raise SystemExit(2)
""",
                )
                cmd = [*self._batch_cmd({"id": "solo", "depends_on": []}, run_id=run_id, state=state),
                       "--timeout", "1", "--poll-interval", "0.2"]
                if no_auto_merge:
                    cmd.append("--no-auto-merge")
                env = self._fixture_env()
                if env_val is None:
                    env.pop("WORKRO_CI_OBSERVE", None)
                else:
                    env["WORKRO_CI_OBSERVE"] = env_val
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                calls = calls_file.read_text(encoding="utf-8").splitlines() if calls_file.exists() else []
                self.assertGreaterEqual(len(calls), 3, proc.stderr)
                metadata = json.loads((state / "run-metadata.json").read_text(encoding="utf-8"))
                self.assertNotIn("ci_run_map", metadata)
                self.assertNotIn("runs", metadata)
                self.assertIn("ci_run_map not recorded", proc.stderr)

    def test_accept_rechecks_policy_digest_before_each_invocation(self):
        proc = subprocess.run(self._batch_cmd({}), env=self._fixture_env(FIXTURE_POLICY_TAMPER="1"),
                              capture_output=True, text=True, timeout=60)
        self.assertIn("accept policy digest mismatch", proc.stderr)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual([args[1] for args in self._read_log(self.workro_log) if args[0] == "accept"],
                         ["planner-1-rev"])

    def test_policy_runs_repository_commands_before_order_once(self):
        argv, semicolon = ["python3", "-c", "print(1)"], ["python3", "-c", "import sys; sys.exit(0)"]
        required = ["true first", argv, semicolon, "true last", "true first"]
        policy = {"repos": {REPO_KEY: {"verify_commands": required, "verify_timeout_s": 30}}}
        (self.cfg_dir / "accept-policy.json").write_text(json.dumps(policy))
        (self.tmp / "continue").touch()
        # _run_driver supplies the first --verify; the second has the same arguments in other quotes.
        order = ["python3 -c 'print(1)'", 'python3 -c "print(1)"', "true last", "true extra", "true extra"]
        proc = self._run_driver([arg for cmd in order[1:] for arg in ("--verify", cmd)],
                                extra_env={"FIXTURE_POLICY_CAPTURE": str(self.tmp)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected = ["true first", argv, semicolon, "true last", "true extra"]
        pinned = json.loads((self.state_dir / "runs/t1/accept/accept-policy.json").read_text())
        self.assertEqual(pinned["repos"][REPO_KEY], {
            "repo": REPO_KEY, "verify_timeout_s": 30, "verify_commands": expected, "order_commands": order,
        })
        db = json.loads((self.state_dir / "stub-db.json").read_text())
        self.assertEqual(db["handovers"]["t1-impl"]["acceptance"], [
            "true first", "python3 -c 'print(1)'", "python3 -c 'import sys; sys.exit(0)'", "true last", "true extra"])
        captured = json.loads((self.tmp / "t1-impl").read_text())
        self.assertEqual(json.loads(captured["content"]), pinned)
        parsed, error, _ = accept._extract_trusted_verify_commands(pinned, expected_repo=REPO_KEY)
        self.assertIsNone(error)
        self.assertEqual([command for command, _, _ in parsed],
                         [["true", "first"], argv, semicolon, ["true", "last"], ["true", "extra"]])

    def _pin_policy(self, verify):
        pin = runpy.run_path(str(DRIVER))["pin_run_policy"]
        return pin(ledger.Ledger(str(self.state_dir)), self.state_dir / "runs/t1", self.cfg_dir, REPO_KEY, verify)

    def test_policy_resume_compares_original_order_with_top_level_defaults(self):
        policy = {"verify_commands": ["true global"], "required_checks": ["lint"],
                  "repos": {REPO_KEY: {"verify_commands": ["true local"]}}}
        (self.cfg_dir / "accept-policy.json").write_text(json.dumps(policy))
        order = ["true extra", "true extra"]
        path, digest, commands = self._pin_policy(order)
        self.assertEqual(commands, ["true global", "true extra"])
        pinned = json.loads(path.read_text())
        self.assertNotIn("verify_commands", pinned)
        self.assertEqual(pinned["required_checks"], ["lint"])
        self.assertEqual(self._pin_policy(order), (path, digest, commands))
        self.assertEqual(self._pin_policy([]), (path, digest, commands))
        with self.assertRaisesRegex(ValueError, "--verify disagrees with the pinned accept policy for this run"):
            self._pin_policy(["true extra"])

    def test_policy_without_verify_preserves_document_and_legacy_resume(self):
        commands = ["true first", "true first", "true last"]
        policy = {"repos": {REPO_KEY: {"verify_commands": commands, "required_checks": ["lint"]}}}
        (self.cfg_dir / "accept-policy.json").write_text(json.dumps(policy))
        path, digest, pinned = self._pin_policy([])
        self.assertEqual(json.loads(path.read_text()), policy)
        self.assertEqual(pinned, commands)
        self.assertEqual(self._pin_policy(commands), (path, digest, commands))
        with self.assertRaisesRegex(ValueError, "--verify disagrees"):
            self._pin_policy(["true last"])

    def test_policy_refuses_malformed_repository_commands_and_blank_verify(self):
        proc = self._run_driver(["--verify", " "])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("preflight: --verify command must not be empty", proc.stderr)
        for required in ("true", None, [42], [[]], [["true", 1]], [" "]):
            with self.subTest(required=required):
                policy = {"repos": {REPO_KEY: {"verify_commands": required}}}
                (self.cfg_dir / "accept-policy.json").write_text(json.dumps(policy))
                proc = self._run_driver()
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("preflight: invalid accept-policy.json", proc.stderr)
        self.assertFalse((self.state_dir / "runs/t1/accept").exists())
        self.assertFalse(self.workro_log.exists())

    def test_concurrent_accept_policies_survive_an_aborted_run(self):
        for a_batch in (False, True):
            with self.subTest(aborted_batch=a_batch):
                self._check_concurrent_accept_policies(a_batch)

    def _check_concurrent_accept_policies(self, a_batch):
        global_path = self.cfg_dir / "accept-policy.json"
        original = b'{  "verify_commands" : ["true global"] }\n'
        global_path.write_bytes(original)
        global_stat = global_path.stat()
        modes = (("a", a_batch, "true alpha"), ("b", not a_batch, "true beta"))
        processes, captures = [], []
        try:
            for label, batch, verify in modes:
                run_id = f"concurrent-{a_batch}-{label}"
                state, capture = self.tmp / f"{run_id}-state", self.tmp / f"{run_id}-capture"
                capture.mkdir()
                if batch:
                    cmd = self._batch_cmd({"verify": [verify]}, run_id=run_id, state=state)
                else:
                    cmd = [str(self.driver), "--task-file", str(self.task_file), "--repo", REPO_KEY,
                           "--allowed-file", "note.txt", "--verify", verify, "--data-level", "normal",
                           "--title", label, "--state-dir", str(state), "--run-id", run_id,
                           "--poll-interval", "0.01", "--timeout", "60"]
                process = subprocess.Popen(cmd, env=self._fixture_env(FIXTURE_POLICY_CAPTURE=str(capture)),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                           start_new_session=True)
                processes.append(process)
                review = capture / f"{run_id}{'-1' if batch else ''}-rev"
                deadline = time.monotonic() + 60
                while not review.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(review.exists(), process.communicate()[1] if process.poll() is not None else run_id)
                captures.append((capture, review, json.loads(review.read_text()), global_path.read_bytes()))
            os.killpg(processes[0].pid, signal.SIGKILL)
            processes[0].communicate(timeout=30)
            shared_after_abort = global_path.read_bytes()
            captures[1][0].joinpath("continue").touch()
            _, stderr = processes[1].communicate(timeout=60)
            self.assertEqual(processes[1].returncode, 0, stderr)
            self.assertEqual(processes[0].returncode, -signal.SIGKILL)
            self.assertEqual([shared for _, _, _, shared in captures], [original, original])
            self.assertEqual(shared_after_abort, original)
            self.assertEqual(global_path.read_bytes(), original)
            self.assertEqual((global_path.stat().st_ino, global_path.stat().st_mtime_ns),
                             (global_stat.st_ino, global_stat.st_mtime_ns))
            for (_, _, snapshot, _), (_, _, verify) in zip(captures, modes):
                self.assertEqual(json.loads(snapshot["content"])["repos"][REPO_KEY]["verify_commands"], ["true global", verify])
                self.assertEqual(snapshot["mode"], 0o400)
                self.assertEqual(snapshot["digest"], snapshot["pin"])
            self.assertNotEqual(captures[0][2]["path"], captures[1][2]["path"])
            capture, review, snapshot, _ = captures[1]
            self.assertEqual(review.with_suffix(".after").read_bytes(), snapshot["content"].encode())
            writer = json.loads(capture.joinpath(review.name.replace("-rev", "-impl")).read_text())
            self.assertEqual(writer, snapshot)
        finally:
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=30)

    def test_driver_within_380_line_hard_budget(self) -> None:
        lines = DRIVER.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 380, f"bin/workro-run exceeded the 380-line budget: {len(lines)}")


class WorkroRunDriverReviewTests(_WorkroRunDriverBase, unittest.TestCase):
    def test_non_split_high_risk_drives_three_reviews_and_gates_open_pr(self):
        self._write_stubs(orca_overrides={"primary_wait": "secondary"})
        process = self._run_driver(["--risk", "high", "--no-rework", "--timeout", "30"], process_timeout=60)
        self.assertEqual(process.returncode, 0, process.stderr)
        primary, secondary, security, writer = "t1-rev-blind_primary", "t1-rev-blind_secondary", "t1-rev-security", "t1-impl"
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "accept"], [primary, secondary, security, writer])
        self.assertEqual(calls[-1][:2], ["open-pr", writer])
        # The security seat is routed only after both blind reviews reported.
        steps = [c[:2] for c in calls]
        self.assertGreater(steps.index(["route", security]), max(steps.index(["report", primary]), steps.index(["report", secondary])))
        db = json.loads((self.state_dir / "stub-db.json").read_text())
        for review, role, family in ((primary, "blind_primary", "anthropic"), (secondary, "blind_secondary", "google"),
                                     (security, "security", "xai")):
            handover = db["handovers"][review]
            self.assertEqual((handover["review_role"], handover["writer_node"]["id"]), (role, writer))
            self.assertEqual(db["routed"][review]["family"], family)
            template_line = next(line for line in db["specs"][review].splitlines() if line.startswith("Copy this exact five-key"))
            template = json.loads(template_line.split(": ", 1)[1])
            self.assertEqual(set(template), accept.VERDICT_EXACT_KEYS)
            self.assertEqual((template["repo"], template["base"], template["tip"]), (REPO_KEY, self.base_sha, TIP_SHA))
            self.assertIsInstance(template["verdict"], str)

    def test_high_risk_no_rework_refuses_secondary_rejection(self):
        self._write_stubs(workro_overrides={"review_verdicts": {"blind_secondary": "reject: secondary finding"}})
        process = self._run_driver(["--risk", "high", "--no-rework"])
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("secondary finding", process.stderr)
        calls = self._read_log(self.workro_log)
        self.assertCountEqual([c[1] for c in calls if c[0] == "report"],
                              ["t1-impl", "t1-rev-blind_primary", "t1-rev-blind_secondary"])
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls))

    def test_blind_review_blocks_unsupported_input_when_it_demonstrates_a_regression(self):
        finding = {"category": "speculative baseline input", "location": "src/intake.py:84",
                   "invariant": "Rejected records leave the existing snapshot intact",
                   "reproducer": "Seed a snapshot, then submit an unsupported record. The new cleanup clears the snapshot before validation raises.",
                   "summary": "The invalid record was rejected on baseline too. The deletion is new."}
        self._write_stubs(workro_overrides={"review_verdicts": {"blind_secondary": json.dumps({"findings": [finding]})}})
        result = self._run_driver(["--risk", "high", "--no-rework"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("NO-GO", result.stderr)
        self.assertIn("Rejected records leave the existing snapshot intact", result.stderr)
        self.assertFalse(any(c[0] == "open-pr" for c in self._read_log(self.workro_log)))

    def test_stop_loss_starts_at_joined_verdicts_after_reviewer_skew(self):
        state_path = self.state_dir / "runs" / "t1" / "review-state.json"
        self._write_stubs(orca_overrides={"primary_wait": "slow", "review_state": str(state_path)})
        result = self._run_driver(["--risk", "high"], review_budget=0.1, process_timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(state_path.read_text())
        self.assertGreaterEqual(state["started"], float((self.poll_dir / "primary-waiting").read_text()))
        self.assertGreater(state["started"], (self.poll_dir / "ctx_synth_blind_secondary.count").stat().st_mtime)
        self.assertNotIn("spent", state)
        self.assertEqual(state["approved_tip"], TIP_SHA)
        calls = self._read_log(self.workro_log)
        self.assertIn(["report", "t1-rev-blind_secondary"], [c[:2] for c in calls])
        self.assertIn(["report", "t1-rev-blind_primary"], [c[:2] for c in calls])
        self.assertEqual(calls[-1][:2], ["open-pr", "t1-impl"])

    def test_resume_keeps_the_first_review_deadline(self):
        review_state = self.state_dir / "runs" / "t1" / "review-state.json"
        review_state.parent.mkdir(parents=True)
        review_state.write_text(json.dumps({"started": time.time() - 86401}), encoding="utf-8")
        result = self._run_driver(["--retry-failed"])
        self.assertEqual(result.returncode, 20, result.stderr)
        self.assertIn("24-hour coordination budget from joined review verdicts", result.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

        # A clock that began 13 minutes ago is far inside the budget.
        review_state.write_text(json.dumps({"started": time.time() - 13 * 60}), encoding="utf-8")
        result = self._run_driver(["--retry-failed"])
        self.assertNotIn("coordination budget from joined review verdicts", result.stderr)
        self.assertNotEqual(self._read_log(self.workro_log), [])

    def test_resume_keeps_coordination_time_spent_before_the_writer_pause(self):
        review_state = self.state_dir / "runs" / "t1" / "review-state.json"
        review_state.parent.mkdir(parents=True)
        # Only 10s since the writer finished, but 86395s were already spent before it.
        review_state.write_text(json.dumps({"started": time.time() - 10, "spent": 86395.0, "writer_expiry_attempt": 2}), encoding="utf-8")
        result = self._run_driver(["--retry-failed"])
        self.assertEqual(result.returncode, 20, result.stderr)
        self.assertIn("24-hour coordination budget", result.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

    def test_resume_keeps_the_persisted_rework_writer_expiry(self):
        review_state = self.state_dir / "runs" / "t1" / "review-state.json"
        review_state.parent.mkdir(parents=True)
        # The coordination clock is paused (plenty left), but the writer's absolute expiry has passed.
        review_state.write_text(json.dumps({"spent": 5.0, "writer_expires": time.time() - 1, "writer_expiry_attempt": 2}), encoding="utf-8")
        result = self._run_driver(["--retry-failed"])
        self.assertEqual(result.returncode, 20, result.stderr)
        self.assertIn("rework writer expiry elapsed", result.stderr)
        self.assertEqual(self._read_log(self.workro_log), [])

    def test_failed_rework_writer_resumes_coordination_clock_on_exit_and_retry(self):
        # 1. Local rework attempt 2 fails at report (fail() at line 59): clock must resume immediately.
        review_state = self.state_dir / "runs" / "t1" / "review-state.json"
        self._write_stubs(workro_overrides={
            "track_attempts": True,
            "impl_family": "openai",
            "impl_rework_family": "google",
            "impl_models": {"openai": "gpt-6.2-astra", "google": "gemini-4-neon"},
            "review_family": "anthropic",
            "review_verdict": "reject: fix note.txt",
            "impl_report_fail_attempt": 2,
        })
        failed = self._run_driver(["--timeout", "60"])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("local_report_failed", failed.stderr)
        state = json.loads(review_state.read_text(encoding="utf-8"))
        self.assertIn("started", state)
        self.assertNotIn("writer_expires", state)
        self.assertEqual(state["writer_expiry_attempt"], 2)

        # Resuming with --retry-failed must bound attempt 3's pre-submit coordination by the
        # 24-hour coordination budget (not attempt 2's 60s writer_expires).
        self._write_stubs(workro_overrides={
            "track_attempts": True,
            "review_verdict": "approve",
            "route_delay_s": 0.6,
        })
        stopped = self._run_driver(["--retry-failed", "--timeout", "60"], review_budget=0.25)
        self.assertEqual(stopped.returncode, 20, stopped.stderr)
        self.assertIn("24-hour coordination budget", stopped.stderr)
        self.assertNotIn("rework writer expiry", stopped.stderr)

    def test_failed_remote_rework_writer_and_stale_paused_state_resume_coordination_clock(self):
        # 1. Remote rework attempt 2 exits with a confirmed terminal failure (collect fail() at line 312).
        env = self._git_env()
        subprocess.run(["git", "clone", "-q", (self.tmp / "remote.git").as_uri(), str(self.writer_wt)],
                       env=env, check=True)
        (self.writer_wt / "note.txt").write_text("round one\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-qam", "synthetic round one"], cwd=self.writer_wt, env=env, check=True)
        round_one_tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.writer_wt,
                                                env=env, text=True).strip()
        review_state = self.state_dir / "runs" / "t1" / "review-state.json"
        history = ledger.Ledger(str(self.state_dir))
        verdict_rel = "reports/t1-rev/attempt-1.json"
        verdict_abs = self.state_dir / verdict_rel
        verdict_abs.parent.mkdir(parents=True, exist_ok=True)
        verdict_abs.write_text(json.dumps({
            "repo": REPO_KEY, "base": self.base_sha, "tip": round_one_tip, "diff_sha256": "c" * 64, "verdict": "reject: fix note.txt",
        }), encoding="utf-8")
        history.append_many([
            {"type": "claim", "node": "t1-impl", "attempt": 1, "fence": 1, "status": "claimed"},
            {"type": "submit", "node": "t1-impl", "node_type": "implement", "attempt": 1, "fence": 1,
             "status": "submitted", "placement": "local", "worktree_path": str(self.writer_wt),
             "branch": "workro/t1-impl", "sha": self.base_sha, "family": "fam-a", "risk": "small", "sample_ref": "ctx_1"},
            {"type": "receipt", "node": "t1-impl", "node_type": "implement", "attempt": 1, "fence": 1,
             "status": "completed", "commit": round_one_tip, "sha": self.base_sha, "family": "fam-a", "exit_code": 0,
             "sample_ref": "ctx_1"},
            {"type": "reject", "node": "t1-impl", "attempt": 1, "fence": 1, "reason": "review_rework",
             "commit": round_one_tip, "sample_ref": "t1-rev", "report_path": verdict_rel},
        ])
        review_state.parent.mkdir(parents=True, exist_ok=True)
        review_state.write_text(json.dumps({"writer_attempt": 1, "started": time.time() - 5.0}), encoding="utf-8")
        self._write_stubs(workro_overrides={
            "track_attempts": True,
            "attempt_base": 1,
            "impl_placement": "remote_a",
            "remote_async": True,
            "collect_status": "failed",
            "collect_exit_code": 23,
            "collect_reason": "remote_push_or_verify_failed",
            "collect_confirmed_release": True,
        })
        failed = self._run_driver(["--timeout", "60"])
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn("remote_push_or_verify_failed", failed.stderr)
        after_fail = json.loads(review_state.read_text(encoding="utf-8"))
        self.assertIn("started", after_fail)
        self.assertNotIn("writer_expires", after_fail)
        self.assertEqual(after_fail["writer_expiry_attempt"], 2)

        # 2. Even if the driver had crashed before resuming the clock (leaving started absent and
        #    attempt 2's writer_expires in the past), --retry-failed must not falsely fail closed
        #    with REWORK_WRITER_EXPIRED.
        review_state.write_text(json.dumps({
            "writer_attempt": 1, "spent": 10.0, "writer_expires": time.time() - 5.0, "writer_expiry_attempt": 2,
        }), encoding="utf-8")
        self._write_stubs(workro_overrides={
            "track_attempts": True,
            "attempt_base": 2,
            "impl_placement": "local",
            "review_verdict": "approve",
        })
        resumed = self._run_driver(["--retry-failed", "--timeout", "60"])
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        final_state = json.loads(review_state.read_text(encoding="utf-8"))
        self.assertEqual(final_state["writer_expiry_attempt"], 3)
        self.assertEqual(final_state["approved_tip"], TIP_SHA)

        # 3. Conversely, if a crashed driver left a long stale writer_expires after attempt 2 failed,
        #    pre-submit coordination for attempt 3 must still trip REVIEW_STOP_LOSS (not wait out writer_expires).
        review_state.write_text(json.dumps({
            "writer_attempt": 1, "spent": 86399.7, "writer_expires": time.time() + 1800.0, "writer_expiry_attempt": 2,
        }), encoding="utf-8")
        # Reset ledger to the post-attempt-2 confirmed failure state.
        lp = self.state_dir / "ledger.jsonl"
        events = [ev for ev in history.read_events() if ev.get("attempt", 0) <= 2 and ev.get("node") == "t1-impl"]
        lp.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")
        self._write_stubs(workro_overrides={
            "track_attempts": True,
            "attempt_base": 2,
            "impl_placement": "local",
            "route_delay_s": 0.6,
            "review_verdict": "approve",
        })
        bounded = self._run_driver(["--retry-failed", "--timeout", "1800"])
        self.assertEqual(bounded.returncode, 20, bounded.stderr)
        self.assertIn("24-hour coordination budget", bounded.stderr)
        self.assertNotIn("rework writer expiry", bounded.stderr)

    def test_repo_typo_is_a_binding_rejection_without_retry(self):
        self._write_stubs(workro_overrides={"review_repo": "org-x/reop-y"})
        process = self._run_driver()
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertIn(f"invalid_binding: verdict repo does not match expected key {REPO_KEY!r}", process.stderr)
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "dispatch"], ["t1-impl", "t1-rev"])
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls))
        rejects = [
            ev for ev in ledger.Ledger(str(self.state_dir)).read_events()
            if ev.get("type") == "reject" and ev.get("node") == "t1-rev" and ev.get("reason") == "invalid_binding"
        ]
        self.assertEqual(len(rejects), 1)
        self.assertIsInstance(rejects[0].get("timestamp"), (int, float))
        self.assertNotIsInstance(rejects[0].get("timestamp"), bool)

    def test_malformed_verdict_gets_one_retry_without_another_writer(self):
        self._write_stubs(workro_overrides={"review_verdict": "{", "retry_verdict": "approve"})
        process = self._run_driver()
        self.assertEqual(process.returncode, 0, process.stderr)
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "dispatch"], ["t1-impl", "t1-rev", "t1-rev-verdict-retry"])
        self.assertEqual([c[1] for c in calls if c[0] == "accept"], ["t1-rev-verdict-retry", "t1-impl"])

    def test_empty_verdict_twice_stops_for_human_review(self):
        self._write_stubs(workro_overrides={"review_verdict": ""})
        process = self._run_driver()
        self.assertEqual(process.returncode, 20, process.stderr)
        self.assertIn("needs_human: malformed verdict retry exhausted", process.stderr)
        calls = self._read_log(self.workro_log)
        self.assertEqual([c[1] for c in calls if c[0] == "dispatch"], ["t1-impl", "t1-rev", "t1-rev-verdict-retry"])
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in calls))

    def test_local_writer_published_before_remote_review(self):
        env = dict(self._git_env(), GIT_AUTHOR_NAME="Workro")
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.writer_wt), *args], env=env, text=True).strip()
        git("clone", "-q", str(self.repo_dir), ".")
        git("commit", "--allow-empty", "-m", "synthetic writer")
        tip = git("rev-parse", "HEAD")
        self._write_stubs(workro_overrides={"tip_sha": tip, "review_placement": "remote-a",
            "fail_at": {"cmd": "dispatch", "node": "t1-rev", "body": {"reason": "review_started"}}})
        self.assertIn("review_started", self._run_driver().stderr)
        remote = str(self.tmp / "remote.git")
        self.assertEqual(git("-C", remote, "rev-parse", "workro/t1-impl"), tip)
        self.assertEqual(git("-C", remote, "show", "-s", "--format=%an <%ae>", tip), f"Workro <{env['GIT_AUTHOR_EMAIL']}>")
        git("commit", "--allow-empty", "-m", "other contributor")
        other = git("rev-parse", "HEAD")
        git("push", "-q", remote, "HEAD:refs/heads/workro/t1-impl")
        git("checkout", "-q", "--detach", tip)
        self.assertIn("local writer push refused", self._run_driver().stderr)
        self.assertEqual(git("-C", remote, "rev-parse", "workro/t1-impl"), other)

    def test_accept_rejection_retry_gets_fresh_review(self):
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "accept", "node": "t1-impl"}})
        self.assertIn("injected_failure", self._run_driver().stderr)
        ledger.Ledger(str(self.state_dir)).append({"type": "reject", "node": "t1-impl", "attempt": 1, "fence": 1, "reason": "verify_failed"})
        self._write_stubs(workro_overrides={"tip_sha": "d" * 40, "attempt": 2})
        proc = self._run_driver(["--retry-failed"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(["accept", "t1-rev-attempt-2"], self._read_log(self.workro_log))


class WorkroRunDriverFlowTests(_WorkroRunDriverBase, unittest.TestCase):
    def test_happy_path_chains_e2e3_commands_and_builds_review_from_ledger(self) -> None:
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")

        pr_out = json.loads(proc.stdout)
        self.assertTrue(pr_out["opened"])
        self.assertEqual(pr_out["title"], "feat: synthetic note update")
        self.assertEqual(pr_out["base_branch"], "main")
        self.assertEqual(pr_out["branch"], "workro/t1-impl")

        workro_calls = self._read_log(self.workro_log)
        self.assertEqual(
            [c[0] for c in workro_calls],
            [
                "intake-handover", "plan", "next", "route", "dispatch", "report",
                "intake-handover", "plan", "next", "route", "dispatch", "report",
                "accept", "accept", "open-pr",
            ],
        )
        # Accept order matches e2e3: review first, then writer; local path never calls gh directly.
        self.assertEqual(workro_calls[12], ["accept", "t1-rev"])
        self.assertEqual(workro_calls[13], ["accept", "t1-impl"])
        self.assertEqual(self._read_log(self.gh_log), [])

        # Preflight ran probe_orca.py (worker-start --help) and polled worker-show >1x.
        orca_calls = self._read_log(self.orca_log)
        self.assertIn(["orchestration", "worker-start", "--help"], orca_calls)
        impl_polls = [c for c in orca_calls if c[:2] == ["orchestration", "worker-show"] and "ctx_synth_impl_1" in c]
        self.assertEqual(len(impl_polls), 2)

        ap = json.loads((self.state_dir / "runs" / "t1" / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
        self.assertEqual(ap["repos"][REPO_KEY]["verify_commands"], ["python3 -c 'print(1)'"])
        self.assertFalse((self.cfg_dir / "accept-policy.json").exists())

        # Verify impl handover computed base_sha and plan_sha256 automatically.
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        expected_plan_sha = hashlib.sha256(self.task_file.read_bytes()).hexdigest()
        self.assertEqual(db["handovers"]["t1-impl"]["base_sha"], self.base_sha)
        self.assertEqual(db["handovers"]["t1-impl"]["source"]["plan_sha256"], expected_plan_sha)

        # Verify review handover & spec came strictly from ledger + verdict_path_for.
        rev_ho = db["handovers"]["t1-rev"]
        self.assertEqual(rev_ho["writer_node"]["id"], "t1-impl")
        self.assertEqual(rev_ho["writer_node"]["actual_family"], "fam-a")
        self.assertEqual(rev_ho["base_sha"], self.base_sha)

        impl_spec = db["specs"]["t1-impl"]
        self.assertEqual(impl_spec.count("Allowed files: note.txt"), 1)
        self.assertEqual(impl_spec.count("Verify commands: python3 -c 'print(1)'"), 1)
        self.assertEqual(impl_spec.count("Deadline: 30s"), 1)
        for zh in ("允许写入的文件：", "时间预算：", "验收命令：", "截止时间（UTC）："):
            self.assertNotIn(zh, impl_spec)
        expected_vp = exec_local.verdict_path_for(str(self.state_dir), "t1-rev", "t1-rev", 1)
        rev_spec = db["specs"]["t1-rev"]
        self.assertIn(TIP_SHA, rev_spec)
        self.assertIn(str(self.writer_wt), rev_spec)
        template = json.loads(next(line.split(": ", 1)[1] for line in rev_spec.splitlines() if line.startswith("Copy this exact five-key")))
        self.assertEqual(template, {"repo": REPO_KEY, "base": self.base_sha, "tip": TIP_SHA,
                                    "diff_sha256": "<computed SHA-256>", "verdict": "approve"})
        self.assertEqual(db["handovers"]["t1-impl"]["acceptance"], ap["repos"][REPO_KEY]["verify_commands"])
        self.assertIn(expected_vp, rev_spec)

        # Writer report keeps exact 3 contract keys (drops filesModified); review keeps 4 keys with reportPath.
        self.assertEqual(
            db["reports"]["t1-impl"],
            {"taskId": "task_synth_impl_1", "dispatchId": "ctx_synth_impl_1", "outcome": "succeeded"},
        )
        self.assertEqual(
            db["reports"]["t1-rev"],
            {"taskId": "task_synth_rev_1", "dispatchId": "ctx_synth_rev_1", "outcome": "succeeded", "reportPath": expected_vp},
        )

    def test_inbox_failure_stops_before_report(self) -> None:
        self._write_stubs(orca_overrides={"inbox_error": True})
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("mailbox unavailable", proc.stderr)
        self.assertEqual(self._read_log(self.workro_log)[-1][0], "dispatch")

    def test_missing_done_in_full_inbox_flags_truncation(self) -> None:
        others = {str(i): {"dispatchId": str(i), "taskId": "other", "outcome": "succeeded"} for i in range(50)}
        self._write_stubs(orca_overrides={"inbox_payloads": others})
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("worker_done for ctx_synth_impl_1 not found", proc.stderr)
        self.assertIn("truncated", proc.stderr)
        self.assertEqual(self._read_log(self.workro_log)[-1][0], "dispatch")

    def test_preflight_failures_stop_before_workro(self) -> None:
        for label, kind in (("wrong_repos_path", "path"), ("missing_push_url", "push"), ("probe_orca", "probe")):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                if kind == "path":
                    self._write_local_exec(repo_path=self.other_repo, include_push_url=True)
                    needles, check_policy = ("repos[", str(self.other_repo), str(self.repo_dir)), True
                elif kind == "push":
                    self._write_local_exec(repo_path=self.repo_dir, include_push_url=False)
                    needles, check_policy = ("repo_push_urls",), True
                else:
                    self._write_stubs(orca_overrides={"break_help": True})
                    needles, check_policy = ("probe_orca.py", "Next command:"), False
                proc = self._run_driver()
                self.assertNotEqual(proc.returncode, 0)
                for needle in needles:
                    self.assertIn(needle, proc.stderr)
                self.assertEqual(self._read_log(self.workro_log), [])
                if check_policy:
                    self.assertFalse((self.cfg_dir / "accept-policy.json").exists())

    def test_retry_reroutes_old_claim_and_never_resumes_released_node(self) -> None:
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": "t1-impl", "rc": 1, "body": {"reason": "no_legal_candidate"}}})
        state = ledger.Ledger(str(self.state_dir))
        node = {"node": "t1-impl"}
        state.append_many([dict(node, type="handover"), dict(node, type="graph_accepted"),
                           dict(node, type="claim", attempt=1, fence=1, status="claimed"),
                           dict(node, type="route", attempt=1, fence=1, placement="local", lane="failed-lane"),
                           dict(node, type="receipt", attempt=1, state="before_submit_point", status="before_submit_point")])
        retried = self._run_driver(["--retry-failed"])
        self.assertIn("no_legal_candidate", retried.stderr)
        self.assertEqual(self._read_log(self.workro_log), [["route", "t1-impl"]])
        state.append(dict(node, type="release", status="released", attempt=1, fence=1))
        stopped = self._run_driver(["--retry-failed"])
        self.assertIn("was released", stopped.stderr)
        self.assertEqual(self._read_log(self.workro_log), [["route", "t1-impl"]])

    def test_mid_step_failure_prints_next_command_and_stops(self) -> None:
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "route", "node": "t1-rev", "rc": 1, "body": {"routed": False, "reason": "no_legal_candidate"}}})
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no_legal_candidate", proc.stderr)
        self.assertIn("Next command:", proc.stderr)
        self.assertIn("route t1-rev", proc.stderr)
        self.assertIn("WORKRO_CONFIG_DIR=", proc.stderr)
        # Stopped immediately after route t1-rev: no retry, no dispatch/report/accept/open-pr.
        workro_calls = self._read_log(self.workro_log)
        self.assertEqual(workro_calls[-1], ["route", "t1-rev"])
        self.assertEqual(len([c for c in workro_calls if c == ["route", "t1-rev"]]), 1)

    def test_batch_waiter_stops_on_no_legal_candidate_even_with_local_capacity_and_retries_backpressure(self) -> None:
        spec = self.task_file.parent / "batch-spec.json"
        spec.write_text(json.dumps({
            "task_file": str(self.task_file.name),
            "allowed_files": ["note.txt"],
            "verify": ["true"],
            "title": "batch review waiter check",
        }), encoding="utf-8")

        def run_batch(run_id: str, timeout: str) -> subprocess.CompletedProcess[str]:
            env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
            env["PATH"] = f"{self.stub_bin}{os.pathsep}{env.get('PATH', '')}"
            env["HOME"] = str(self.home_dir)
            env["TMPDIR"] = str(self.scratch_tmp)
            env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
            cmd = [
                str(self.driver),
                "--task-spec", str(spec),
                "--repo", REPO_KEY,
                "--data-level", "normal",
                "--config-dir", str(self.cfg_dir),
                "--state-dir", str(self.state_dir),
                "--run-id", run_id,
                "--poll-interval", "0.01",
                "--timeout", timeout,
                "--scope-check-off",
            ]
            return subprocess.run(cmd, env=env, text=True, capture_output=True, check=False)

        # 1. Top-level reason no_legal_candidate with local_capacity in excluded must NOT retry for timeout.
        self._write_stubs(workro_overrides={
            "fail_at": {
                "cmd": "route",
                "node": "bw1-1-rev",
                "rc": 1,
                "body": {
                    "routed": False,
                    "reason": "no_legal_candidate",
                    "excluded": [
                        {"cand": "agy-cloud/gemini-2.5-pro", "reason": "review_placement_not_deliverable"},
                        {"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"},
                    ],
                },
            }
        })
        proc_nlc = run_batch("bw1", "1.5")
        self.assertNotEqual(proc_nlc.returncode, 0)
        self.assertIn("no_legal_candidate", proc_nlc.stderr)
        route_calls_nlc = [c for c in self._read_log(self.workro_log) if c == ["route", "bw1-1-rev"]]
        self.assertEqual(len(route_calls_nlc), 1, f"must not retry no_legal_candidate: {route_calls_nlc}")

        # 2. Positive control: top-level reason backpressure with local_capacity in excluded still retries and succeeds.
        self.workro_log.unlink(missing_ok=True)
        self.workro_state.with_suffix(".fail_count").unlink(missing_ok=True)
        self._write_stubs(workro_overrides={
            "fail_at": {
                "cmd": "route",
                "node": "bw2-1-rev",
                "rc": 1,
                "fail_times": 1,
                "body": {
                    "routed": False,
                    "reason": "backpressure",
                    "excluded": [
                        {"cand": "agy-cloud/gemini-2.5-pro", "reason": "review_placement_not_deliverable"},
                        {"cand": "grok-local/grok-4/acct-b1", "reason": "local_capacity"},
                    ],
                },
            }
        })
        proc_bp = run_batch("bw2", "30.0")
        self.assertEqual(proc_bp.returncode, 0, msg=f"stderr={proc_bp.stderr}\nstdout={proc_bp.stdout}")
        route_calls_bp = [c for c in self._read_log(self.workro_log) if c == ["route", "bw2-1-rev"]]
        self.assertEqual(len(route_calls_bp), 2, f"expected 1 backpressure retry then success: {route_calls_bp}")

    def test_non_local_placement_without_cli_support_stops_clearly(self) -> None:
        self._write_stubs(workro_overrides=workro_remote(supported=False))
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("non-local placement", proc.stderr)
        self.assertIn("Next command:", proc.stderr)
        orca_calls = self._read_log(self.orca_log)
        self.assertFalse(any(c[:2] == ["orchestration", "worker-show"] for c in orca_calls))

    def test_non_local_placement_completed_skips_local_collect(self) -> None:
        self._write_stubs(workro_overrides=workro_remote(tip_sha=self._init_remote_branch("workro/t1-impl")))
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        orca_calls = self._read_log(self.orca_log)
        self.assertFalse(any(c[:2] == ["orchestration", "worker-show"] and "ctx_synth_impl_1" in c for c in orca_calls))
        workro_calls = self._read_log(self.workro_log)
        self.assertFalse(any(c[:2] == ["report", "t1-impl"] for c in workro_calls))

    def test_unknown_submitted_points_to_status_not_redispatch(self) -> None:
        self._write_stubs(workro_overrides={"fail_at": {"cmd": "dispatch", "node": "t1-impl", "rc": 1, "body": {"dispatched": False, "status": "unknown_submitted", "reason": "non_repo_timeout"}}})
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Next command:", proc.stderr)
        self.assertIn(" status", proc.stderr)
        self.assertNotIn(" dispatch ", proc.stderr.split("Next command:", 1)[1])

    def test_worker_poll_timeout_stops_and_prints_next_command(self) -> None:
        self._write_stubs(orca_overrides={"polls_until_done": 999})
        proc = self._run_driver(extra_args=["--timeout", "0.05", "--poll-interval", "0.01"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("timed out waiting", proc.stderr)
        self.assertIn("Next command:", proc.stderr)
        self.assertIn("worker-show", proc.stderr)
        workro_calls = self._read_log(self.workro_log)
        self.assertEqual(workro_calls[-1][0], "dispatch")
        self.assertFalse(any(c[0] == "report" for c in workro_calls))


class WorkroRunDriverRemoteAndPreflightTests(_WorkroRunDriverBase, unittest.TestCase):
    def test_remote_writer_local_review_happy_path(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        tip = self._init_remote_branch("workro/remote-t1")
        self._write_stubs(
            workro_overrides=workro_remote(remote_branch="workro/remote-t1", tip_sha=tip),
            gh_overrides={"pr_url": f"https://github.com/{REPO_KEY}/pull/88"},
        )
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/88")

        # Writer skipped local collect & report; review collected & reported locally; no workro accept/open-pr.
        orca_calls = self._read_log(self.orca_log)
        self.assertFalse(any(c[:2] == ["orchestration", "worker-show"] and "ctx_synth_impl_1" in c for c in orca_calls))
        self.assertEqual(len([c for c in orca_calls if c[:2] == ["orchestration", "worker-show"] and "ctx_synth_rev_1" in c]), 2)
        workro_calls = self._read_log(self.workro_log)
        self.assertEqual(
            [c[0] for c in workro_calls],
            [
                "intake-handover", "plan", "next", "route", "dispatch",
                "intake-handover", "plan", "next", "route", "dispatch", "report",
            ],
        )
        self.assertFalse(any(c[0] in ("accept", "open-pr") for c in workro_calls))

        # Ledger writer submit has no worktree_path; review handover + spec give repo, base, branch, commit (no worktree).
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        rev_ho = db["handovers"]["t1-rev"]
        self.assertEqual(rev_ho["repo"], REPO_KEY)
        self.assertEqual(rev_ho["base_sha"], self.base_sha)
        self.assertIn("workro/remote-t1", rev_ho["acceptance"][0])
        self.assertIn(tip, rev_ho["acceptance"][0])
        self.assertNotIn(str(self.writer_wt), rev_ho["acceptance"][0])

        impl_spec = db["specs"]["t1-impl"]
        rev_spec = db["specs"]["t1-rev"]
        self.assertIn("Goal:", impl_spec)
        self.assertIn(f"Base: {self.base_sha}", impl_spec)
        for dup in ("Allowed files:", "Verify commands:", "Deadline:"):
            self.assertNotIn(dup, impl_spec)
        self.assertEqual(db["handovers"]["t1-impl"]["owned_files"], ["note.txt"])
        self.assertEqual(db["handovers"]["t1-impl"]["acceptance"], ["python3 -c 'print(1)'"])
        self.assertIn("Goal:", rev_spec)
        self.assertEqual(rev_spec.count("Allowed files: note.txt"), 1)
        self.assertNotIn("Verify commands:", rev_spec)
        self.assertEqual(rev_spec.count("Deadline: 30s"), 1)
        for spec in (impl_spec, rev_spec):
            for banned in ("IMPORTANT", "MUST", "NEVER", "READ-ONLY", "ONLY", "NOT"):
                self.assertNotRegex(spec, rf"\b{banned}\b")
        self.assertIn(REPO_KEY, rev_spec)
        self.assertIn(self.base_sha, rev_spec)
        self.assertIn("workro/remote-t1", rev_spec)
        self.assertIn(tip, rev_spec)
        self.assertIn("own workspace", rev_spec)
        self.assertNotIn(str(self.writer_wt), rev_spec)
        self.assertNotIn("Writer worktree", rev_spec)

        # Opened PR via gh pr create on existing branch with generated --body-file; no push.
        gh_all = self._read_log(self.gh_log)
        self.assertEqual([c["argv"][:2] for c in gh_all], [["pr", "create"], ["pr", "view"]])
        gh_calls = gh_all[:1]
        argv = gh_calls[0]["argv"]
        self.assertEqual(argv[:2], ["pr", "create"])
        self.assertEqual(argv[argv.index("--repo") + 1], REPO_KEY)
        self.assertEqual(argv[argv.index("--base") + 1], "main")
        self.assertEqual(argv[argv.index("--head") + 1], "workro/remote-t1")
        self.assertEqual(argv[argv.index("--title") + 1], "feat: synthetic note update")
        body_file = Path(argv[argv.index("--body-file") + 1])
        self.assertTrue(body_file.is_file())
        self.assertIn("workro/remote-t1", gh_calls[0]["body"])
        self.assertIn(tip, gh_calls[0]["body"])
        self.assertIn("approve", gh_calls[0]["body"])
        guard = json.loads((self.state_dir / "runs" / "t1" / "t1-impl-accept-guard.json").read_text(encoding="utf-8"))
        self.assertEqual((guard["accepted"], guard["reason"], guard["tip_sha"], guard["base_sha"]), (True, "ok", tip, self.base_sha))
        guard_evs = [e for e in ledger.Ledger(str(self.state_dir)).read_events() if e.get("node") == "t1-impl" and e["type"] in ("accept", "reject")]
        self.assertEqual([(e["type"], e["reason"], e["commit"], e["sha"]) for e in guard_evs], [("accept", "remote_accept_ok", self.base_sha, tip)])

    def test_remote_writer_out_of_scope_refused_before_pr(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        tip = self._init_remote_branch("workro/remote-oos", extra_files={"extra.txt": "not allowed\n"})
        self._write_stubs(workro_overrides=workro_remote(remote_branch="workro/remote-oos", tip_sha=tip))
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("remote accept guard refused t1-impl: out_of_scope_file", proc.stderr)
        self.assertNotIn("extra.txt", proc.stderr)
        self.assertEqual(self._read_log(self.gh_log), [])
        evs = [e for e in ledger.Ledger(str(self.state_dir)).read_events() if e.get("node") == "t1-impl" and e["type"] in ("accept", "reject")]
        self.assertEqual([(e["type"], e["reason"]) for e in evs], [("reject", "remote_accept_out_of_scope_file")])

    def test_cursor_cloud_writer_keeps_spec_facts_once(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        self._write_stubs(
            workro_overrides=workro_remote(placement="cursor_cloud", remote_branch="workro/t1-impl", tip_sha=self._init_remote_branch("workro/t1-impl")),
            gh_overrides={"pr_url": f"https://github.com/{REPO_KEY}/pull/89"},
        )
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        impl_spec = db["specs"]["t1-impl"]
        self.assertEqual(impl_spec.count("Allowed files: note.txt"), 1)
        self.assertEqual(impl_spec.count("Verify commands: python3 -c 'print(1)'"), 1)
        self.assertEqual(impl_spec.count("Deadline: 5400s"), 1)

    def test_remote_writer_legacy_receipt_never_queries_task_ref(self) -> None:
        self._write_stubs(workro_overrides=workro_remote(placement="agy_cloud", remote_branch="agy/t1-impl", remote_record_commit=False),
                          use_fake_git=True)
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("invalid remote writer metadata", proc.stderr)
        for args in self._read_log(self.git_log):
            self.assertNotIn("refs/heads/agy/t1-impl", args)

    def test_writer_tip_fallback_ls_remote_redacts_push_url_userinfo(self) -> None:
        self._init_remote_branch("workro/lsr-branch")
        cred_url = "https://user:pass@127.0.0.1/org-x/repo-y.git"
        self._write_stubs(
            workro_overrides=workro_remote(remote_branch="workro/lsr-branch", remote_record_commit=False),
            use_fake_git=True,
            push_url=cred_url,
            git_overrides={"ls_remote_fail_branches": ["workro/lsr-branch"], "ls_remote_stderr": "fatal: auth failed for https://user:pass@127.0.0.1/x.git"},
        )
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("base_unresolvable", proc.stderr)
        self.assertIn("git ls-remote workro/lsr-branch failed", proc.stderr)
        self.assertNotIn("user:pass", proc.stderr)
        next_line = proc.stderr.split("Next command:", 1)[1]
        self.assertNotIn("user:pass", next_line)
        self.assertIn("[REDACTED]", next_line)
        blob = proc.stderr + json.dumps(ledger.Ledger(str(self.state_dir)).read_events())
        self.assertNotIn("user:pass", blob)

    def test_remote_writer_resolves_commit_via_git_ls_remote_when_ledger_omits_commit(self) -> None:
        remote_sha = self._init_remote_branch("workro/lsr-branch")
        self._write_stubs(
            workro_overrides=workro_remote(
                remote_branch="workro/lsr-branch", remote_record_commit=False, review_tip_sha=remote_sha,
            ),
        )
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/77")

        db = json.loads((self.state_dir / "stub-db.json").read_text(encoding="utf-8"))
        self.assertIn(remote_sha, db["handovers"]["t1-rev"]["acceptance"][0])
        self.assertIn(remote_sha, db["specs"]["t1-rev"])
        # Confirm git ls-remote ran outside registered repo (registered repo never fetched remote_sha).
        chk = subprocess.run(["git", "-C", str(self.repo_dir), "cat-file", "-e", f"{remote_sha}^{{commit}}"], capture_output=True)
        self.assertNotEqual(chk.returncode, 0)

    def test_remote_writer_stops_before_opening_pr(self) -> None:
        cases = (
            ("default_branch", "main", {}, None, "default/base branch", False),
            ("ls_remote_missing", "workro/missing-branch", {"remote_record_commit": False}, "workro/other-branch", "ls-remote", False),
            ("tip_mismatch", "workro/tip-mismatch", {"review_tip_sha": "d" * 40}, None, "mismatched verdict", False),
            ("review_nogo", "workro/remote-nogo", {"review_verdict": "reject"}, None, "NO-GO", True),
        )
        for label, branch, extra, seed_branch, needle, nogo in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                if seed_branch:
                    self._init_remote_branch(seed_branch)
                self._write_stubs(workro_overrides=workro_remote(remote_branch=branch, **extra))
                proc = self._run_driver(extra_args=["--no-rework"] if nogo else None)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(needle, proc.stderr)
                self.assertIn("Next command:", proc.stderr)
                self.assertEqual(self._read_log(self.gh_log), [])
                if nogo:
                    workro_calls = self._read_log(self.workro_log)
                    self.assertFalse(any(c[0] in ("accept", "open-pr") for c in workro_calls))
                    self.assertEqual(workro_calls[-1][:2], ["report", "t1-rev"])

    def test_remote_writer_nonzero_exit_stops_and_prints_remote_cloud_ask(self) -> None:
        self._init_remote_branch("workro/ask-branch", extra_files={"CLOUD_ASK.md": "Blocked: confirm target API shape.\n"})
        self._write_stubs(
            workro_overrides=workro_remote(
                remote_branch="workro/ask-branch", remote_exit_code=20,
                remote_receipt_status="needs_human", remote_unknown_submitted=True,
            ),
        )
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CLOUD_ASK.md (t1-impl):", proc.stderr)
        self.assertIn("Blocked: confirm target API shape.", proc.stderr)
        self.assertIn("Next command:", proc.stderr)
        self.assertEqual(self._read_log(self.gh_log), [])
        workro_calls = self._read_log(self.workro_log)
        self.assertFalse(any("t1-rev" in c for c in workro_calls))

    def test_local_failure_prints_worktree_cloud_ask(self) -> None:
        (self.writer_wt / "CLOUD_ASK.md").write_text("Need clarification on note.txt format.\n", encoding="utf-8")
        self._write_stubs(orca_overrides={"polls_until_done": 999})
        proc = self._run_driver(extra_args=["--timeout", "0.05", "--poll-interval", "0.01"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CLOUD_ASK.md (t1-impl):", proc.stderr)
        self.assertIn("Need clarification on note.txt format.", proc.stderr)
        self.assertIn("Next command:", proc.stderr)

    def test_remote_gh_pr_create_failure_prints_no_gh_command_path_or_stderr(self) -> None:
        self._assert_pr_refusal_prints_no_command("gh_pr_create_failed", {"fail_rc": 1, "fail_stderr": f"gh error: auth failed at {self.tmp}/secret"})

    def test_remote_pr_head_mismatch_prints_no_gh_command_or_path(self) -> None:
        self._assert_pr_refusal_prints_no_command("pr_head_sha_mismatch", {"head_oid": "f" * 40})

    def test_remote_submitted_runs_collect_and_completes_pr(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        self._write_stubs(
            workro_overrides=workro_remote(
                placement="agy_cloud", supported=None, remote_async=True, remote_branch="workro/t1-cloud",
                tip_sha=self._init_remote_branch("workro/t1-cloud"), collect_status="completed",
            ),
            gh_overrides={"pr_url": f"https://github.com/{REPO_KEY}/pull/91"},
        )
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/91")
        workro_calls = self._read_log(self.workro_log)
        self.assertEqual(
            [c[0] for c in workro_calls],
            [
                "intake-handover", "plan", "next", "route", "dispatch", "collect",
                "intake-handover", "plan", "next", "route", "dispatch", "report",
            ],
        )
        self.assertEqual(workro_calls[5], ["collect", "t1-impl"])
        orca_calls = self._read_log(self.orca_log)
        self.assertFalse(any(c[:2] == ["orchestration", "worker-show"] and "ctx_synth_impl_1" in c for c in orca_calls))
        gh_calls = [c for c in self._read_log(self.gh_log) if c["argv"][:2] == ["pr", "create"]]
        self.assertEqual(len(gh_calls), 1)
        self.assertEqual(gh_calls[0]["argv"][gh_calls[0]["argv"].index("--head") + 1], "workro/t1-cloud")

    def test_remote_collect_needs_human_stops_and_prints_collect_next_command(self) -> None:
        self._init_remote_branch("workro/t1-ask", extra_files={"CLOUD_ASK.md": "Blocked: confirm cloud scope.\n"})
        self._write_stubs(
            workro_overrides=workro_remote(
                placement="agy_cloud", supported=None, remote_async=True, remote_branch="workro/t1-ask",
                collect_status="needs_human", collect_exit_code=20, collect_reason="out_of_scope_or_manual",
            ),
        )
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("CLOUD_ASK.md (t1-impl):", proc.stderr)
        self.assertIn("Blocked: confirm cloud scope.", proc.stderr)
        self.assertIn("Next command:", proc.stderr)
        next_line = proc.stderr.split("Next command:", 1)[1]
        self.assertIn("WORKRO_CONFIG_DIR=", next_line)
        self.assertIn("workro-run", next_line)
        self.assertIn("--run-id t1", next_line)
        self.assertIn(f"--state-dir {self.state_dir}", next_line)
        self.assertEqual(self._read_log(self.gh_log), [])
        workro_calls = self._read_log(self.workro_log)
        self.assertEqual(workro_calls[-1], ["collect", "t1-impl"])
        self.assertFalse(any("t1-rev" in c for c in workro_calls))

    def test_remote_collect_failed_and_non_completed_rc0_stop_with_collect_next_command(self) -> None:
        for label, overrides in (
            ("failed_rc1", {"collect_status": "failed", "collect_rc": 1, "collect_exit_code": 1, "collect_reason": "failed"}),
            ("needs_human_rc0_defense", {"collect_status": "needs_human", "collect_rc": 0, "collect_exit_code": 20, "collect_reason": "out_of_scope_or_manual"}),
        ):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._write_stubs(
                    workro_overrides=workro_remote(
                        placement="agy_cloud", supported=None, remote_async=True,
                        remote_branch="workro/t1-fail", **overrides,
                    ),
                )
                proc = self._run_driver()
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("Next command:", proc.stderr)
                next_line = proc.stderr.split("Next command:", 1)[1]
                self.assertIn("workro-run", next_line)
                self.assertIn("--run-id t1", next_line)
                self.assertIn(f"--state-dir {self.state_dir}", next_line)
                self.assertEqual(self._read_log(self.gh_log), [])
                workro_calls = self._read_log(self.workro_log)
                self.assertEqual(workro_calls[-1], ["collect", "t1-impl"])
                self.assertFalse(any("t1-rev" in c for c in workro_calls))

    def test_relaunched_driver_reuses_already_collected_completed_writer_receipt(self) -> None:
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        self._write_stubs(
            workro_overrides=workro_remote(
                placement="claude_cloud", supported=None, remote_async=True, remote_branch="workro/t1-cloud",
                tip_sha=self._init_remote_branch("workro/t1-cloud"), collect_already_collected="completed",
            ),
            gh_overrides={"pr_url": f"https://github.com/{REPO_KEY}/pull/92"},
        )
        proc = self._run_driver()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertNotIn("already_collected", proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/92")
        calls = [c[0] for c in self._read_log(self.workro_log)]
        self.assertEqual(calls.count("collect"), 1)
        self.assertIn("report", calls[calls.index("collect"):])  # review continued

    def test_already_collected_without_completed_receipt_still_stops(self) -> None:
        self._write_stubs(
            workro_overrides=workro_remote(
                placement="claude_cloud", supported=None, remote_async=True, remote_branch="workro/t1-cloud",
                collect_already_collected="failed",
            ),
        )
        proc = self._run_driver()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("collect t1-impl did not complete", proc.stderr)
        self.assertIn("already_collected", proc.stderr)
        self.assertFalse(any("t1-rev" in c for c in self._read_log(self.workro_log)))

    def test_preflight_requires_orca_session_env_for_live_worker_start_lanes(self) -> None:
        lane = {"id": "agy-remote", "agent": "agy", "account_lane": "agy", "placement": "remote-a", "priority": 2,
                "key": "gateway", "status": "live", "entry": "orca orchestration worker-start",
                "submit_point": "dispatch accepted", "reject_codes": [17], "probe": "entry connectivity and identity"}
        (self.cfg_dir / "lanes.json").write_text(json.dumps({"stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}], "lanes": [lane]}), encoding="utf-8")
        self._write_local_exec(extra={"orca": {"enabled": True, "command": "orca", "environment": "remote-a-env", "agents": ["grok"], "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"}, "worker_identity": {"name": "Workro", "email": "workro@localhost"}}})
        proc = self._run_driver(extra_env={
            "ORCA_AGENT_SESSION_ID": "synthetic-session",
            "ORCA_AGENT_SESSION_SPAWN_TOKEN": None,
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("preflight: orca_session_env_missing (ORCA_AGENT_SESSION_SPAWN_TOKEN unset", proc.stderr)
        self.assertIn("agy-remote", proc.stderr)
        self.assertNotIn("synthetic-session", proc.stderr)
        self.assertFalse(self.state_dir.exists())
        self.assertFalse(self.workro_log.exists())
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())
        self.assertFalse(self.orca_log.exists())

    def test_preflight_runs_after_task_spec_validation_and_checks_local_worker_start_lane(self) -> None:
        lane = {"id": "local_audit", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1,
                "key": "direct", "status": "live", "entry": "orca orchestration worker-start",
                "submit_point": "dispatch accepted", "reject_codes": [17], "probe": "entry connectivity and identity"}
        (self.cfg_dir / "lanes.json").write_text(json.dumps({"stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}], "lanes": [lane]}), encoding="utf-8")
        _write_exec(self.stub_bin / "orca", "#!/bin/sh\nexit 0\n")
        env = {k: v for k, v in self._fixture_env().items() if k not in ("ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN")}

        proc_bad_spec = subprocess.run(
            self._batch_cmd({"data_level": "secret"}, run_id="badspec"),
            env=env, text=True, capture_output=True, check=False, timeout=60,
        )
        self.assertNotEqual(proc_bad_spec.returncode, 0)
        self.assertIn("data_level", proc_bad_spec.stderr)
        self.assertNotIn("orca_session_env_missing", proc_bad_spec.stderr)
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())

        proc_local = self._run_driver(extra_env={
            "ORCA_AGENT_SESSION_ID": None,
            "ORCA_AGENT_SESSION_SPAWN_TOKEN": None,
        })
        self.assertNotEqual(proc_local.returncode, 0)
        self.assertIn("preflight: orca_session_env_missing (ORCA_AGENT_SESSION_ID, ORCA_AGENT_SESSION_SPAWN_TOKEN unset", proc_local.stderr)
        self.assertIn("local_audit", proc_local.stderr)
        self.assertFalse(self.workro_log.exists())
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())
        self.assertFalse(self.orca_log.exists())

    def test_preflight_passes_with_exact_orca_session_env_vars(self) -> None:
        lane = {"id": "agy-remote", "agent": "agy", "account_lane": "agy", "placement": "remote-a", "priority": 2,
                "key": "gateway", "status": "live", "entry": "orca orchestration worker-start",
                "submit_point": "dispatch accepted", "reject_codes": [17], "probe": "entry connectivity and identity"}
        (self.cfg_dir / "lanes.json").write_text(json.dumps({"stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}], "lanes": [lane]}), encoding="utf-8")
        self._write_local_exec(extra={"orca": {"enabled": True, "command": "orca", "environment": "remote-a-env", "agents": ["grok"], "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"}, "worker_identity": {"name": "Workro", "email": "workro@localhost"}}})
        proc = self._run_driver(extra_env={
            "ORCA_AGENT_SESSION_ID": "synthetic-session",
            "ORCA_AGENT_SESSION_SPAWN_TOKEN": "synthetic-spawn-token",
        })
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertNotIn("orca_session_env_missing", proc.stderr)
        self.assertTrue(self.orca_log.exists())

    def test_depends_on_batch_refuses_missing_orca_session_without_creating_state_or_ledger(self) -> None:
        lane = {"id": "agy-remote", "agent": "agy", "account_lane": "agy", "placement": "remote-a", "priority": 2,
                "key": "gateway", "status": "live", "entry": "orca orchestration worker-start",
                "submit_point": "dispatch accepted", "reject_codes": [17], "probe": "entry connectivity and identity"}
        (self.cfg_dir / "lanes.json").write_text(json.dumps({"stages": [{"name": "build", "placement_constraint": "any"}, {"name": "review", "placement_constraint": "any"}], "lanes": [lane]}), encoding="utf-8")
        self._write_local_exec(extra={"orca": {"enabled": True, "command": "orca", "environment": "remote-a-env", "agents": ["grok"], "repo_selectors": {REPO_KEY: f"id:{PROJ_ID}"}, "worker_identity": {"name": "Workro", "email": "workro@localhost"}}})
        lock = "lockfile:fixture.lock"
        child = {"id": "outputs", "shared_resources": [lock], "depends_on": [
            {"id": "inputs", "evidence": {"kind": "resource", "ref": lock}},
        ]}
        parent = {"id": "inputs", "shared_resources": [lock]}
        env = {
            k: v for k, v in self._fixture_env().items()
            if k not in ("ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN")
        }
        self.assertFalse(self.state_dir.exists())
        proc = subprocess.run(
            self._batch_cmd(child, parent, run_id="depnosess"),
            env=env, text=True, capture_output=True, check=False, timeout=60,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("orca_session_env_missing", proc.stderr)
        self.assertIn("ORCA_AGENT_SESSION_ID, ORCA_AGENT_SESSION_SPAWN_TOKEN unset", proc.stderr)
        self.assertIn("agy-remote", proc.stderr)
        self.assertFalse(self.state_dir.exists(), f"state_dir was created: {list(self.state_dir.iterdir()) if self.state_dir.exists() else []}")
        self.assertFalse((self.state_dir / "ledger.jsonl").exists())
        self.assertFalse((self.state_dir / "run-metadata.json").exists())
        self.assertFalse(self.workro_log.exists())
        self.assertFalse(self.orca_log.exists())


REAL_E2E_ORCA_TEMPLATE = '''#!{python}
from contextlib import contextmanager
import fcntl, json, os, re, subprocess, sys
from pathlib import Path

sys.path.insert(0, {src_dir!r})
from workro import orca_probe

cfg_path = Path({state_file!r})
lock_path = cfg_path.with_suffix(".lock")
log = Path({log_file!r})
args = sys.argv[1:]

@contextmanager
def _state_lock():
    with lock_path.open("a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f"{{path.name}}.{{os.getpid()}}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)

def _load_cfg():
    return json.loads(cfg_path.read_text(encoding="utf-8"))

def _update_inbox(did: str, entry: dict) -> None:
    with _state_lock():
        fresh = _load_cfg()
        fresh.setdefault("inbox", {{}})[did] = entry
        _write_atomic(cfg_path, json.dumps(fresh))

with _state_lock():
    cfg = _load_cfg()
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

if args[:3] == ["orchestration", "worker-start", "--help"]:
    print(orca_probe.build_fake_worker_start_help())
    raise SystemExit(0)

if args[:2] == ["repo", "list"]:
    print(orca_probe.build_fake_repo_list_json([{{"id": cfg["proj_id"], "path": cfg["repo_path"], "displayName": "repo-y"}}]))
    raise SystemExit(0)

if args[:2] == ["worktree", "create"]:
    project = args[args.index("--repo") + 1].removeprefix("id:")
    parent = args[args.index("--parent-worktree") + 1]
    assert parent == f"id:{{project}}::{{cfg['repo_path']}}"
    assert args[args.index("--setup") + 1] == "skip"
    base = args[args.index("--base-branch") + 1]
    child = Path(cfg["repo_path"]).parent / args[args.index("--name") + 1]
    subprocess.run(["git", "-C", cfg["repo_path"], "worktree", "add", "--detach", "-q", str(child), base], check=True)
    print(json.dumps({{"ok": True, "result": {{"worktree": {{"id": f"{{project}}::{{child}}"}}}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-list"]:
    active = Path(cfg["poll_dir"], "active").exists()
    print(json.dumps({{"ok": True, "result": {{"workers": [{{"agent":"codex"}}] if active else []}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-start"]:
    parsed, err = orca_probe.validate_worker_start_argv(["orca", *args], orca_cmd="orca")
    if err or parsed is None:
        print(f"error_code={{err or 'invalid_arguments'}}", file=sys.stderr)
        raise SystemExit(1)
    spec_text = Path(parsed["--spec-file"]).read_text(encoding="utf-8")
    m_vp = re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec_text)
    if not m_vp and os.environ.get("FAKE_BATCH_MIXED"):
        wt = Path(cfg["poll_dir"]).parent / "local-writer"
        subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)
        name = re.search(r"Allowed files: (file-\\d.txt)", spec_text).group(1)
        (wt / name).write_text("batch change")
        subprocess.run(["git", "-C", str(wt), "add", name], check=True)
        subprocess.run(["git", "-C", str(wt), "-c", "user.name=test", "-c", "user.email=workro-test.invalid", "commit", "-qm", "local"], check=True)
        did = "ctx_batch_local"
        _update_inbox(did, {{"dispatchId": did, "taskId": "task_batch_local", "outcome": "succeeded"}})
        Path(cfg["poll_dir"], "active").touch()
        print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
        raise SystemExit(0)
    if not m_vp:
        print("missing verdict path in spec", file=sys.stderr)
        raise SystemExit(2)
    vp = Path(m_vp.group(1))
    vp.parent.mkdir(parents=True, exist_ok=True)
    m_bt = re.search(r"base main \\(([0-9a-f]+)\\) branch \\S+ commit ([0-9a-f]+)", spec_text) if os.environ.get("FAKE_BATCH_PER_WRITER") else None
    vp.write_text(json.dumps({{
        "repo": cfg["repo"], "base": m_bt.group(1) if m_bt else cfg["base_sha"], "tip": m_bt.group(2) if m_bt else cfg["tip_sha"],
        "diff_sha256": cfg["diff_sha256"], "verdict": cfg.get("verdict", "approve"),
    }}), encoding="utf-8")
    if "decisions" in cfg:
        with _state_lock():
            index = len(_load_cfg().get("inbox", {{}}))
        doc = json.loads(vp.read_text())
        base, tip = re.search(r"base main \\(([0-9a-f]+)\\) branch \\S+ commit ([0-9a-f]+)", spec_text).groups()
        doc.update(base=base, tip=tip, verdict=cfg["decisions"][index])
        doc["diff_sha256"] = cfg.get("diff_by_tip", {{}}).get(tip, doc["diff_sha256"])
        vp.write_text(json.dumps(doc))
    # Like a real reviewer, hash `git diff base..tip` for the revision under review (fetched from the push remote).
    from workro import accept
    doc = json.loads(vp.read_text())
    real_diff = accept.compute_diff_sha256(Path(cfg["poll_dir"]).parent / "remote.git", doc["base"], doc["tip"])[0]
    if real_diff and doc["tip"] not in cfg.get("diff_by_tip", {{}}):
        vp.write_text(json.dumps(dict(doc, diff_sha256=real_diff)))
    if os.environ.get("FAKE_BATCH_MIXED") and "local-writer" in spec_text:
        from workro import accept
        writer = Path(cfg["poll_dir"]).parent / "local-writer"
        tip = subprocess.check_output(["git", "-C", str(writer), "rev-parse", "HEAD"], text=True).strip()
        doc = json.loads(vp.read_text())
        doc.update(tip=tip, diff_sha256=accept.compute_diff_sha256(writer, cfg["base_sha"], tip)[0])
        vp.write_text(json.dumps(doc))
    wt = Path(cfg["review_wt"])
    did = cfg["review_did"] if "batch-" not in str(vp) and "decisions" not in cfg else "ctx_" + vp.parent.name.replace("-", "_") + "_" + vp.stem.replace("-", "_").replace(".", "_")
    with _state_lock():
        if not (wt / ".git").exists():
            staged = wt.with_name(f"{{wt.name}}.{{os.getpid()}}.tmp")
            subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(staged)], check=True)
            staged.rename(wt)
        fresh = _load_cfg()
        fresh.setdefault("inbox", {{}})[did] = {{"taskId": cfg["review_tid"], "dispatchId": did, "outcome": "succeeded", "reportPath": str(vp)}}
        _write_atomic(cfg_path, json.dumps(fresh))
    print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg['proj_id']}}::{{wt}}"))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-show"]:
    did = args[args.index("--dispatch") + 1]
    cnt_path = Path(cfg["poll_dir"]) / f"{{did}}.count"
    with _state_lock():
        n = int(cnt_path.read_text(encoding="utf-8")) + 1 if cnt_path.exists() else 1
        _write_atomic(cnt_path, str(n))
    if did == "ctx_batch_local":
        import time
        time.sleep(0.6)
        Path(cfg["poll_dir"], "active").unlink(missing_ok=True)
    st = "running" if n < 2 else "succeeded"
    print(json.dumps({{"ok": True, "result": {{"dispatchId": did, "taskId": cfg["review_tid"], "runId": "run_e2e_1", "state": st}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "inbox"]:
    with _state_lock():
        fresh = _load_cfg()
    msgs = [{{"type": "worker_done", "payload": json.dumps(p)}} for p in fresh.get("inbox", {{}}).values()]
    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}}))
    raise SystemExit(0)

if args[:2] == ["orchestration", "worker-release"]:
    print("released")
    raise SystemExit(0)

print(f"unexpected orca args: {{args}}", file=sys.stderr)
raise SystemExit(2)
'''

FAKE_CAPACITY_SCRIPT = '''#!/bin/sh
now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
printf '实时余量（阈值 10%%，生成于 %s）\\n' "$now"
printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'
printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 实测/remote\\n'
printf 'claude   acct-d1   5 hours 90%% · 7 days 85%%                 可用     -                 实测/claude\\n'
'''


def _depends_on(*producers):
    return {
        "imports": [f"api.{producer}" for producer in producers],
        "depends_on": [
            {"id": producer, "evidence": {"kind": "interface", "ref": f"api.{producer}"}}
            for producer in producers
        ],
    }


class ChinesePrBodyTests(_WorkroRunDriverBase, unittest.TestCase):
    """The pull request body the driver opens with, on the remote and the local writer path."""

    TITLE = "feat: synthetic note update"
    BRANCH = "workro/remote-t1"
    WRITER = {"family": "fam-a", "model": "model-a"}
    REVIEWER = {"family": "fam-b", "model": "model-b"}

    def _remote_stubs(self, recorded, **overrides):
        self._write_local_exec(extra={"remote_dispatch": {"wait_timeout_s": 5400}})
        tip = self._init_remote_branch(self.BRANCH)
        self._write_stubs(workro_overrides=workro_remote(
            remote_branch=self.BRANCH, tip_sha=tip, recorded=recorded, **overrides))
        return tip

    def _created(self, proc, log=None):
        """The title and body of the one pull request the driver created."""
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        (call,) = [c for c in self._read_log(log or self.gh_log) if c["argv"][:2] == ["pr", "create"]]
        return call["argv"][call["argv"].index("--title") + 1], call["body"]

    def _expected(self, tip, writer, reviewer):
        return "\n".join((
            f"变更：{self.TITLE}", f"仓库：{REPO_KEY}", f"基线：main {self.base_sha}", f"分支：{self.BRANCH}", f"提交：{tip}",
            f"作者：{writer}", f"审查：未记录 {reviewer} approve {'c' * 64}",
        ))

    def test_remote_body_has_every_label_and_recorded_identities(self):
        tip = self._remote_stubs({"implement_receipt": self.WRITER, "review_receipt": self.REVIEWER})
        title, body = self._created(self._run_driver())
        self.assertEqual(title, self.TITLE)
        self.assertEqual(body, self._expected(tip, "fam-a/model-a", "fam-b/model-b"))

    def test_field_missing_from_the_receipt_comes_from_the_submit(self):
        tip = self._remote_stubs({
            "implement_submit": {"family": "fam-other", "model": "model-submit"}, "implement_receipt": {"family": "fam-a"},
            "review_submit": self.REVIEWER, "review_receipt": {"family": None},
        })
        _, body = self._created(self._run_driver())
        self.assertEqual(body, self._expected(tip, "fam-a/model-submit", "fam-b/model-b"))

    def test_rework_body_names_the_accepted_attempt(self):
        rejected_tip = self._init_remote_branch("workro/remote-first")
        verdict = self.state_dir / "reports" / "t1-rev" / "attempt-1.json"
        verdict.parent.mkdir(parents=True)
        verdict.write_text(json.dumps({"repo": REPO_KEY, "base": self.base_sha, "tip": rejected_tip,
                                       "diff_sha256": "d" * 64, "verdict": "reject: fix note.txt"}))
        first = {"node": "t1-impl", "attempt": 1, "fence": 1}
        run = dict(first, node_type="implement", placement="remote", branch="workro/remote-first", sha=self.base_sha,
                   family="fam-first", model="model-first", sample_ref="ctx_first")
        ledger.Ledger(str(self.state_dir)).append_many([
            {"type": "claim", **first, "status": "claimed"},
            {"type": "route", **first, "placement": "remote"},
            {"type": "submit", **run, "status": "submitted", "risk": "small"},
            {"type": "receipt", **run, "status": "completed", "commit": rejected_tip, "exit_code": 0},
            {"type": "reject", **first, "reason": "review_rework", "commit": rejected_tip, "sample_ref": "t1-rev",
             "report_path": "reports/t1-rev/attempt-1.json"},
        ])
        tip = self._remote_stubs(
            {"implement_route": {"family": "fam-wish", "model": "model-wish"}, "implement_submit": {"family": "fam-second"},
             "implement_receipt": {"family": "fam-second", "model": "model-second"}, "review_receipt": self.REVIEWER},
            supported=None, remote_async=True, track_attempts=True, attempt_base=1)
        review_state = self.state_dir / "runs" / "t1" / "review-state.json"
        review_state.parent.mkdir(parents=True)
        review_state.write_text(json.dumps({"writer_attempt": 1, "started": time.time()}))
        _, body = self._created(self._run_driver())
        self.assertEqual(body, self._expected(tip, "fam-second/model-second", "fam-b/model-b"))
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual([e["attempt"] for e in events if e["type"] == "accept"], [2])
        self.assertIn("fam-wish", [e.get("family") for e in events if e["type"] == "route"])

    def test_high_risk_body_lists_the_three_roles_in_order(self):
        # High-risk opening needs real plan and review records, so this one drives the real CLI over stub workers.
        stack = WorkroRunRealEndToEndTests("test_f4_high_risk_remote_driver_opens_after_three_role_reviews")
        stack.setUp()
        self.addCleanup(stack.doCleanups)
        branch = "workro/high-impl"
        tip = stack._setup_high_risk_stack(branch)
        orca_doc = json.loads(stack.orca_state.read_text())
        stack.orca_state.write_text(json.dumps(dict(orca_doc, decisions=["approve"] * 3)))
        proc = stack._run_real_driver("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        _, body = self._created(proc, stack.gh_log)
        diff = orca_doc["diff_sha256"]
        self.assertEqual(body.splitlines()[5:], [
            "作者：openai/gpt-6.2-astra",
            f"审查：blind_primary anthropic/claude-fable-5-2 approve {diff}",
            f"审查：blind_secondary xai/grok-4.7 approve {diff}",
            f"审查：security google/gemini-4-neon approve {diff}",
        ])
        for hidden in ("acct-", "ctx_e2e", "agy_cloud", "local_audit", "high-rev", str(stack.tmp)):
            self.assertNotIn(hidden, body)

    def test_missing_model_is_unrecorded_even_when_the_route_and_launch_name_one(self):
        tip = self._remote_stubs({
            "implement_route": {"family": "fam-wish", "model": "model-wish"},
            "implement_submit": {"launch_model": "model-launch"}, "implement_receipt": {"launch_model": "model-launch"},
            "review_submit": {"family": None}, "review_receipt": {"family": None},
        }, review_family="fam-b")
        _, body = self._created(self._run_driver())
        self.assertEqual(body, self._expected(tip, "fam-a/未记录", "未记录/未记录"))

    def test_explicit_body_is_the_whole_remote_body(self):
        body_file = self.tmp / "given.md"
        body_file.write_text("  file body\n\n第二行\n", encoding="utf-8")
        self._remote_stubs({})
        for run_id, flags, expected in (
            ("s1", ["--body", "string body\n"], "string body\n"),
            ("s2", ["--body-file", str(body_file)], "  file body\n\n第二行\n"),
            ("s3", ["--body", "string body", "--body-file", str(body_file)], "  file body\n\n第二行\n"),
        ):
            with self.subTest(flags=flags):
                self.gh_log.unlink(missing_ok=True)
                shutil.rmtree(self.state_dir, ignore_errors=True)
                title, body = self._created(self._run_driver(["--run-id", run_id, "--title", "计划：原样标题", *flags]))
                self.assertEqual((title, body), ("计划：原样标题", expected))

    def test_local_open_gets_only_the_body_flags_that_were_given(self):
        body_file = self.tmp / "given.md"
        body_file.write_bytes(b"file body\n")
        for run_id, flags, expected in (
            ("l1", [], None),
            ("l2", ["--body", "string body"], b"string body"),
            ("l3", ["--body-file", str(body_file)], b"file body\n"),
        ):
            with self.subTest(flags=flags):
                shutil.rmtree(self.state_dir, ignore_errors=True)
                shutil.rmtree(self.poll_dir)
                self.poll_dir.mkdir()
                self._write_stubs()
                proc = self._run_driver(["--run-id", run_id, *flags])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                cmd = self._read_log(self.workro_log)[-1]
                bf = self.state_dir / "runs" / run_id / f"{run_id}-impl-pr-body.md"
                tail = [] if expected is None else ["--body-file", str(bf)]
                self.assertEqual(cmd, ["open-pr", f"{run_id}-impl", "--title", self.TITLE, "--base", "main", *tail])
                if expected is None:
                    self.assertFalse(bf.exists())
                else:
                    self.assertEqual(bf.read_bytes(), expected)

    def test_exact_body_bytes_and_leading_dash_on_remote_and_local_paths(self):
        mixed = b"---\r\n- item\r--flag\n"
        body_file = self.tmp / "mixed.md"
        body_file.write_bytes(mixed)
        crlf_file = self.tmp / "crlf.md"
        crlf_file.write_bytes(b"\r\n")
        sym_file = self.tmp / "sym.md"
        sym_file.symlink_to(body_file)
        for flags in (["--body=\r\n"], ["--body-file", str(crlf_file)],
                      ["--body=ok", "--body-file", str(crlf_file)], ["--body-file", str(sym_file)]):
            with self.subTest(refused=flags):
                proc = self._run_driver(flags)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("invalid --body or --body-file", proc.stderr)
        self.assertFalse(self.workro_log.exists())
        self.assertFalse(self.gh_log.exists())

        cases = (
            ("d1", ["--body=---"], b"---"),
            ("d2", [f"--body={mixed.decode('utf-8')}"], mixed),
            ("d3", ["--body-file", str(body_file)], mixed),
            ("d4", ["--body=---", "--body-file", str(body_file)], mixed),
        )
        self._remote_stubs({})
        for run_id, flags, expected in cases:
            with self.subTest(path="remote", run_id=run_id):
                self.gh_log.unlink(missing_ok=True)
                shutil.rmtree(self.state_dir, ignore_errors=True)
                _, body = self._created(self._run_driver(["--run-id", run_id, *flags]))
                bf = self.state_dir / "runs" / run_id / f"{run_id}-impl-pr-body.md"
                self.assertEqual(bf.read_bytes(), expected)
                self.assertEqual(body.encode("utf-8"), expected)

        parser = cli._build_parser()
        for run_id, flags, expected in cases:
            with self.subTest(path="local", run_id=run_id):
                shutil.rmtree(self.state_dir, ignore_errors=True)
                shutil.rmtree(self.poll_dir)
                self.poll_dir.mkdir()
                self._write_stubs()
                proc = self._run_driver(["--run-id", f"loc-{run_id}", *flags])
                self.assertEqual(proc.returncode, 0, proc.stderr)
                cmd = self._read_log(self.workro_log)[-1]
                self.assertNotIn("--body", cmd)
                parsed = parser.parse_args(cmd)
                self.assertEqual(Path(parsed.body_file).read_bytes(), expected)
                self.assertEqual(delivery.read_body_text(parsed.body_file).encode("utf-8"), expected)

    def test_unusable_body_or_a_shared_batch_body_stops_before_any_dispatch(self):
        for flags in (["--body", " "], ["--body-file", str(self.tmp / "absent.md")]):
            with self.subTest(flags=flags):
                proc = self._run_driver(flags)
                self.assertEqual(proc.returncode, 1)
                self.assertIn("invalid --body or --body-file", proc.stderr)
        batch = subprocess.run([*self._batch_cmd({}), "--body", "one body"], env=self._fixture_env(), text=True, capture_output=True)
        self.assertEqual(batch.returncode, 2)
        self.assertIn("--task-spec cannot be combined", batch.stderr)
        self.assertFalse(self.workro_log.exists())

    def test_body_leaves_out_private_run_details(self):
        private = {"lane": "placeholder-lane", "account": "placeholder-account", "placement": "placeholder-host",
                   "sample_ref": "placeholder-session"}
        tip = self._remote_stubs({
            "implement_submit": private, "implement_receipt": {**private, **self.WRITER},
            "review_receipt": {"lane": "placeholder-lane", "account": "placeholder-account", **self.REVIEWER},
        })
        _, body = self._created(self._run_driver())
        self.assertEqual(body, self._expected(tip, "fam-a/model-a", "fam-b/model-b"))
        stored = (self.state_dir / "ledger.jsonl").read_text(encoding="utf-8")
        for value in private.values():
            self.assertIn(value, stored)
            self.assertNotIn(value, body)
        for hidden in ("t1-impl", "t1-rev", "ctx_synth", str(self.tmp)):
            self.assertNotIn(hidden, body)


class WorkroRunDagTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.state = self.root / "state"
        self.driver = runpy.run_path(str(DRIVER))["main"].__globals__
        (self.root / "limits.json").write_text(json.dumps({"local_workers": {"value": [1, 2]}}))
        (self.root / "local-exec.json").write_text(json.dumps({"repos": {REPO_KEY: str(self.root)}}))
        write_synthetic_repo_policy(self.root, REPO_KEY)

    def run_batch(self, tasks, execute, expected):
        args = ["--repo", REPO_KEY, "--data-level", "normal", "--config-dir", str(self.root),
                "--state-dir", str(self.state), "--run-id", "dag-fixture"]
        for task, fields in tasks.items():
            spec = self.root / f"spec-{task}.json"
            spec.write_text(json.dumps({"id": task, "task_file": "task.txt", "title": task,
                                        "allowed_files": [f"src/{task}.py"],
                                        "owned_interfaces": [f"api.{task}"], "verify": ["true"], **fields}))
            args.extend(("--task-spec", str(spec)))
        errors = io.StringIO()
        with patch.dict(self.driver, {"run_task": execute}), redirect_stdout(io.StringIO()), redirect_stderr(errors):
            with self.assertRaises(SystemExit) as stopped:
                self.driver["main"](args)
        self.assertEqual(stopped.exception.code, expected, errors.getvalue())
        return errors.getvalue()

    def test_diamond_runs_forks_concurrently_and_joins_after_both(self):
        ready = {task: Event() for task in "abcd"}
        fork = Barrier(2, timeout=30)

        def execute(args, *_argv, **_kwargs):
            task = args.title
            if task in ("b", "c"):
                self.assertTrue(ready["a"].is_set())
                fork.wait()
            elif task == "d":
                self.assertTrue(ready["b"].is_set() and ready["c"].is_set())
            ready[task].set()
            return TIP_SHA

        self.run_batch({"d": _depends_on("b", "c"), "b": _depends_on("a"),
                        "c": _depends_on("a"), "a": {}}, execute, 0)
        self.assertTrue(all(event.is_set() for event in ready.values()))
        events = ledger.Ledger(str(self.state)).read_events()
        statuses = {(event["feature"], event["status"]) for event in events}
        self.assertEqual(statuses, {(task, status) for task in "abcd" for status in ("planned", "succeeded")})
        planned_d = next(event for event in events if event["feature"] == "d" and event["status"] == "planned")
        self.assertEqual(planned_d["reason"], 'depends_on=["b", "c"]')
        self.assertEqual(planned_d["sample_ref"], "dag-fixture-1")

    def test_vm_accept_depends_on_implement_and_dispatches_the_published_sha(self):
        seen = []
        sha = "1" * 40
        def writer(args, *_argv, **_kwargs):
            self.assertEqual(args.title, "writer")
            ledger.Ledger(str(self.state)).append(dict(type="pr_opened", status="opened", node=f"{args.run_id}-impl",
                                                        repo=REPO_KEY, sha=sha))
            seen.append("writer")
            return sha
        engine_src = str(Path(workro.__file__).resolve().parents[1])
        def operator(cmd, env, *_args, **_kwargs):
            verb = cmd[3]
            seen.append(verb)
            self.assertEqual(env["PYTHONPATH"].split(os.pathsep), [engine_src, "/existing/path"])
            self.assertEqual({k: v for k, v in env.items() if k not in ("PYTHONPATH", "WORKRO_CONFIG_DIR", "WORKRO_NEXT_NODE")},
                             {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "WORKRO_CONFIG_DIR")})
            if verb == "intake-handover":
                handover = json.loads(Path(cmd[4]).read_text())
                self.assertEqual((handover["kind"], handover["base_sha"], handover["acceptance"]),
                                 ("vm_accept", sha, ["make test"]))
            if verb == "next":
                return {"node": env["WORKRO_NEXT_NODE"]}
            if verb in ("route", "dispatch"):
                self.assertEqual(cmd[cmd.index("--placement") + 1], "vm_pro")
            return {"status": "completed"}
        with patch.dict(self.driver, {"run_json": operator}), patch.dict(os.environ, {"PYTHONPATH": "/existing/path"}):
            self.run_batch({"verify": {**_depends_on("writer"), "type": "vm_accept", "allowed_files": [],
                                       "verify": ["make test"]}, "writer": {}}, writer, 0)
        self.assertEqual(seen, ["writer", "intake-handover", "plan", "next", "route", "dispatch"])

    def test_ready_child_runs_while_an_unrelated_root_is_still_running(self):
        roots_started = Barrier(2, timeout=30)
        child_started = Event()

        def execute(args, *_argv, **_kwargs):
            if args.title in ("a", "b"):
                roots_started.wait()
            if args.title == "b":
                self.assertTrue(child_started.wait(timeout=30))
            if args.title == "c":
                child_started.set()
            return TIP_SHA

        self.run_batch({"a": {"depends_on": []}, "b": {}, "c": _depends_on("a")}, execute, 0)

    def test_failure_skips_transitive_dependents_and_runs_independent_work(self):
        def execute(args, *_argv, **_kwargs):
            if args.title == "a":
                raise SystemExit(7)
            return TIP_SHA

        fake = Mock(side_effect=execute)
        errors = self.run_batch({"a": {}, "b": _depends_on("a"), "c": _depends_on("a"),
                                 "d": _depends_on("b", "c", "e"), "e": {}}, fake, 1)
        self.assertCountEqual([call.args[0].title for call in fake.call_args_list], ["a", "e"])
        events = ledger.Ledger(str(self.state)).read_events()
        skipped = {event["feature"]: event["reason"] for event in events if event["status"] == "skipped"}
        self.assertEqual(skipped, dict.fromkeys("bcd", "upstream task 'a' failed"))
        self.assertIn("skipped 'd': upstream task 'a' failed", errors)

    def test_invalid_dag_blocks_all_launches(self):
        for fields, diagnostic in (
            ({"a": _depends_on("b"), "b": _depends_on("a")}, "dependency_cycle"),
            ({"a": {}, "b": _depends_on("typo")}, "missing dependency 'typo'"),
            ({"a": {"depends_on": []}, "b": {"allowed_files": ["src/a.py"]}}, "file_overlap"),
            ({"a": {}, "b": {"depends_on": "a"}}, "depends_on must be a list"),
        ):
            with self.subTest(diagnostic=diagnostic):
                fake = Mock()
                self.assertIn(diagnostic, self.run_batch(fields, fake, 1))
                fake.assert_not_called()
                self.assertFalse(self.state.exists())

    def test_incomparable_cross_wave_overlap_rejected_before_launch(self):
        cases = (
            ({"b": {"allowed_files": ["src/shared.py"]},
              "c": {**_depends_on("a"), "allowed_files": ["src/shared.py"]}}, "src/shared.py"),
            ({"b": {"allowed_files": ["src/*/x.py"]},
              "c": {**_depends_on("a"), "allowed_files": ["src/a/b/x.py"]},
              "a": {"depends_on": [], "allowed_files": ["lib/a.py"]}}, "src/*/x.py"),
            ({"b": {"shared_resources": ["lockfile:pkg.lock"]},
              "c": {**_depends_on("a"), "shared_resources": ["lockfile:pkg.lock"]}}, "overlapping_shared_resources"),
        )
        for extra, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                fake = Mock()
                fields = {"a": {"depends_on": []}, **extra}
                self.assertIn(diagnostic, self.run_batch(fields, fake, 1))
                fake.assert_not_called()
                self.assertFalse(self.state.exists())

    def test_ordered_overlap_still_runs(self):
        seen = []

        def execute(args, *_argv, **_kwargs):
            seen.append(args.title)
            return TIP_SHA

        self.run_batch({"a": {"depends_on": []}, "b": {"allowed_files": ["src/shared.py"]},
                        "c": {**_depends_on("b"), "allowed_files": ["src/shared.py"]}}, execute, 0)
        self.assertCountEqual(seen, ["a", "b", "c"])
        self.assertLess(seen.index("b"), seen.index("c"))

    def test_flat_batch_remains_concurrent_and_records_no_dependency_events(self):
        workers = Barrier(2, timeout=30)
        def execute(*_args, **_kwargs):
            workers.wait()
            return TIP_SHA

        fake = Mock(side_effect=execute)
        self.run_batch({"a": {}, "b": {}}, fake, 0)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()), ["batch-locks"])


class _WorkroRunRealEndToEndBase:
    """Shared real bin/workro-run -> real bin/workro fixture for end-to-end tests."""

    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="workro-e2e-real-")))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home_dir = self.tmp / "home"
        self.home_dir.mkdir(mode=0o700)
        self.scratch_tmp = self.tmp / "tmpdir"
        self.scratch_tmp.mkdir(mode=0o700)
        self.repo_dir = self.tmp / "repo"
        self.base_sha = _init_git_repo(self.repo_dir)
        self.cfg_dir = self.tmp / "cfg"
        self.cfg_dir.mkdir()
        self.state_dir = self.tmp / "state"
        self.driver = _isolated_checkout(self.tmp, REPO_ROOT / "bin" / "workro")
        self.stub_bin = self.tmp / "bin"
        self.poll_dir = self.tmp / "polls"
        self.poll_dir.mkdir()
        self.review_wt = self.tmp / "review-wt"
        self.task_file = self.tmp / "task.txt"
        self.task_file.write_text("Update note.txt for remote e2e.\n", encoding="utf-8")
        self.orca_log = self.tmp / "orca.log"
        self.gh_log = self.tmp / "gh.log"
        self.fake_dispatch_log = self.tmp / "fake_dispatch.log"
        self.orca_state = self.tmp / "orca-state.json"
        self.gh_state = self.tmp / "gh-state.json"
        self.cap_script = self.tmp / "fake_capacity.sh"
        _write_exec(self.cap_script, FAKE_CAPACITY_SCRIPT)

    def _init_remote_commit(self, branch: str) -> tuple[str, str, Path]:
        bare = self.tmp / "remote.git"
        if not bare.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        work = self.tmp / f"remote-work-{branch.replace('/', '_')}"
        env = git_identity_env(self.home_dir)
        subprocess.run(["git", "clone", "-q", str(self.repo_dir), str(work)], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch], env=env, check=True)
        (work / "note.txt").write_text(f"remote change on {branch}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "note.txt"], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"remote {branch}"], env=env, check=True)
        tip = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=env, text=True).strip()
        diff_sha, _, diff_err = accept.compute_diff_sha256(work, self.base_sha, tip)
        self.assertIsNone(diff_err)
        subprocess.run(["git", "-C", str(work), "push", "-q", bare.as_uri(), f"HEAD:refs/heads/{branch}"], env=env, check=True)
        return tip, diff_sha, bare

    def _install_operator(self, *, routing, lanes, push_url, dispatch_script, wait_timeout_s, orca_doc, pr_url, cap_body=None):
        materialize_e2e_operator(
            cfg_dir=self.cfg_dir, stub_bin=self.stub_bin, routing=routing, lanes=lanes,
            repo_key=REPO_KEY, repo_dir=self.repo_dir, push_url=push_url, proj_id=PROJ_ID,
            dispatch_script=dispatch_script, wait_timeout_s=wait_timeout_s,
            orca_state=self.orca_state, gh_state=self.gh_state, orca_log=self.orca_log, gh_log=self.gh_log,
            orca_doc=orca_doc, pr_url=pr_url, python=sys.executable, src_dir=SRC_DIR,
            orca_template=REAL_E2E_ORCA_TEMPLATE, gh_template=FAKE_GH_TEMPLATE,
            cap_script=self.cap_script, cap_body=cap_body,
        )

    def _setup_real_stack(self, *, branch: str, dispatch_script: Path = FAKE_AGY_DISPATCH, wait_timeout_s: float = 5400) -> tuple[str, str]:
        tip_sha, diff_sha, bare = self._init_remote_commit(branch)
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
                {"id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
            ],
            "groups": {"openai": ["openai"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1"], "anthropic": ["acct-d1"]},
        }
        lanes = {"stages": any_stages(), "lanes": [
            {"id": "agy-cloud-codex", "agent": "codex", "account_lane": "codex", "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7"},
            {"id": "local_audit", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7"},
        ]}
        self._install_operator(
            routing=routing, lanes=lanes, push_url=bare.as_uri(), dispatch_script=dispatch_script,
            wait_timeout_s=wait_timeout_s, pr_url=f"https://github.com/{REPO_KEY}/pull/99",
            orca_doc={
                "proj_id": PROJ_ID, "repo": REPO_KEY, "repo_path": str(self.repo_dir),
                "base_sha": self.base_sha, "tip_sha": tip_sha, "diff_sha256": diff_sha,
                "review_wt": str(self.review_wt), "review_did": "ctx_e2e_rev_1", "review_tid": "task_e2e_rev_1",
                "poll_dir": str(self.poll_dir), "verdict": "approve",
            },
        )
        return tip_sha, diff_sha

    def _e2e_env(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in ("ORCA_CLI_COMMAND", "WORKRO_CONFIG_DIR", "WORKRO_STATE_DIR")}
        env["PATH"] = f"{self.stub_bin}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        env["HOME"] = str(self.home_dir)
        env["TMPDIR"] = str(self.scratch_tmp)
        env["WORKRO_CONFIG_DIR"] = str(self.cfg_dir)
        env["WORKRO_CAPACITY_SCRIPT"] = str(self.cap_script)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["FAKE_LOG"] = str(self.fake_dispatch_log)
        # The local_audit lane dispatches through Orca worker-start, so the driver preflight needs a (synthetic) Orca session.
        env.update(ORCA_AGENT_SESSION_ID="synthetic-e2e-session", ORCA_AGENT_SESSION_SPAWN_TOKEN="synthetic-e2e-token")
        if extra_env:
            env.update(extra_env)
        return env

    def _run_real_driver(self, run_id: str, extra_env: dict[str, str] | None = None, extra_args=(), review_budget=None) -> subprocess.CompletedProcess[str]:
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "python3 -c 'print(1)'",
            "--data-level", "normal",
            "--title", f"feat: real e2e {run_id}",
            "--state-dir", str(self.state_dir),
            "--run-id", run_id,
            "--poll-interval", "0.01",
            "--timeout", "60",
        ]
        if review_budget is not None:
            cmd = [sys.executable, "-c", "import runpy, sys\n"
                   "main = runpy.run_path(sys.argv.pop(1))['main']\n"
                   "main.__globals__['REVIEW_BUDGET_S'] = float(sys.argv.pop(1))\nmain()",
                   cmd[0], str(review_budget), *cmd[1:]]
        return subprocess.run([*cmd, *extra_args], env=self._e2e_env(extra_env), text=True, capture_output=True, check=False, timeout=180)

    def _run_batch(self, invalid=False, mixed=False, dag=False, stacked_edge=None, overlap=False):
        branch, wrapper = "workro/batch-impl", self.tmp / "batch-dispatch.sh"
        tip, _ = self._setup_real_stack(branch=branch, dispatch_script=wrapper)
        # Publish a task branch only when its writer actually goes to the remote lane.
        cases = []
        parent = self.base_sha
        for n in (1, 2):
            task = f"batch-{n}-impl"
            sha = self._push_child(parent, f"fixture/{task}", f"file-{n - 1}.txt")
            if n == 1 and (dag or stacked_edge):
                self.accepted_parent_tip = parent = sha
            cases.append(
                f"*{task}*) export FAKE_BRANCH=workro/{task} FAKE_WAIT_COMMIT={sha} "
                f"FAKE_TERMINAL=term_00000000-0000-4000-8000-0000000000e{n} ;;\n"
            )
        bare = shlex.quote(str(self.tmp / "remote.git"))
        wait_gate = ""
        if overlap:
            limits_path = self.cfg_dir / "limits.json"
            limits = json.loads(limits_path.read_text())
            limits["plane_caps"]["value"]["cloud"] = 2
            limits_path.write_text(json.dumps(limits))
        if mixed or overlap:
            markers = shlex.quote(str(self.tmp))
            ready = (f'[ -f {shlex.quote(str(self.poll_dir / "ctx_batch_local.count"))} ]' if mixed else
                     f'[ -f {markers}/batch-1-impl.waiting ] && [ -f {markers}/batch-2-impl.waiting ]')
            wait_gate = (
                'if [ "$1" = wait ]; then\n'
                f'  touch {markers}/"${{FAKE_BRANCH##*/}}.waiting"\n'
                '  for attempt in $(seq 1 1200); do\n'
                f'    if {ready}; then break; fi\n'
                '    if [ "$attempt" = 1200 ]; then exit 1; fi\n'
                '    sleep 0.05\n'
                '  done\n'
                'fi\n'
            )
        _write_exec(wrapper, '#!/bin/sh\nset -eu\ncase "$*" in\n' + "".join(cases) + "esac\n" +
                    f'if [ "$1" != wait ]; then git -C {bare} update-ref "refs/heads/$FAKE_BRANCH" "$FAKE_WAIT_COMMIT"; fi\n' +
                    wait_gate +
                    f'exec {shlex.quote(str(FAKE_AGY_DISPATCH))} "$@"\n')
        if mixed:
            lanes_path = self.cfg_dir / "lanes.json"
            lanes = json.loads(lanes_path.read_text())
            lanes["lanes"][0]["priority"] = 2
            lanes["lanes"].append(dict(lanes["lanes"][1], id="local_orca_worker", agent="codex", account_lane="codex", priority=0))
            lanes_path.write_text(json.dumps(lanes))
            limits_path = self.cfg_dir / "limits.json"
            limits = json.loads(limits_path.read_text())
            limits["local_workers"]["value"] = [1, 1]
            # Off-machine wins until the cloud cap is full; the next writer then stays local.
            limits["plane_caps"]["value"].update(local=1, remote=1, cloud=1)
            limits_path.write_text(json.dumps(limits))
        specs = []
        for index in range(2):
            path = self.tmp / f"spec-{index}.json"
            spec = {"task_file": "task.txt", "allowed_files": [f"file-{index}.txt"],
                    "verify": ["true"], "title": f"batch task {index}"}
            if dag or stacked_edge:
                spec.update(id=f"task-{index}", depends_on=[])
                if index:
                    spec["reads"] = ["file-0.txt"]
                    spec["depends_on"] = [{"id": "task-0", "evidence": {"kind": "file", "ref": "file-0.txt"}}]
                if stacked_edge == "interface":
                    spec.update(_depends_on("task-0") if index else {"owned_interfaces": ["api.task-0"]})
            path.write_text(json.dumps(spec))
            if index == 0 and invalid:
                path.write_text("{}")
            specs.extend(["--task-spec", str(path)])
        env = self._e2e_env({"FAKE_DISPATCH_MODE": "ok", "FAKE_BATCH_MIXED": "1" if mixed else "", "FAKE_BATCH_PER_WRITER": "1", "FAKE_BRANCH": branch,
                             "FAKE_WAIT_RC": "0", "FAKE_WAIT_COMMIT": tip,
                             "FAKE_TERMINAL": "term_00000000-0000-4000-8000-0000000000e7"})
        return subprocess.run([str(self.driver), *specs, "--repo", REPO_KEY, "--data-level", "normal",
                               "--state-dir", str(self.state_dir), "--run-id", "batch", "--poll-interval", "0.03",
                               "--timeout", "90", "--base-sha", self.base_sha], env=env, capture_output=True, text=True, timeout=180)

    def _assert_child_runs_on_accepted_tip(self, kind):
        proc = self._run_batch(stacked_edge=kind)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        submit = next((event for event in events if event.get("type") == "submit" and event.get("node") == "batch-2-impl"), None)
        self.assertIsNotNone(submit, proc.stderr)
        self.assertEqual(submit.get("sha"), self.accepted_parent_tip, proc.stderr)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parent_accept = next(event for event in events if event.get("type") == "accept" and event.get("node") == "batch-1-impl")
        self.assertEqual(submit["sha"], parent_accept["sha"])
        self.assertLess(events.index(parent_accept), events.index(submit))
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], text=True).strip(),
                         self.base_sha)

    def _parse_dispatch_calls(self) -> list[list[str]]:
        if not self.fake_dispatch_log.exists():
            return []
        calls: list[list[str]] = []
        for line in self.fake_dispatch_log.read_text(encoding="utf-8").splitlines():
            if line == "CALL":
                calls.append([])
            elif calls and line.startswith("ARG="):
                calls[-1].append(line[4:])
        return calls

    def _push_child(self, parent: str, branch: str, path: str = "note.txt") -> str:
        work, bare = self.tmp / f"child-{branch.replace('/', '_')}", self.tmp / "remote.git"
        env = git_identity_env(self.home_dir)
        subprocess.run(["git", "clone", "-q", bare.as_uri(), str(work)], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", branch, parent], env=env, check=True)
        (work / path).write_text(f"rework on {branch}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", path], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"rework {branch}"], env=env, check=True)
        subprocess.run(["git", "-C", str(work), "push", "-q", bare.as_uri(), f"HEAD:refs/heads/{branch}"], env=env, check=True)
        return subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], env=env, text=True).strip()

    def _enable_rework_peer_writers(self, first_writer="openai") -> None:
        """Add a google writer beside codex, so a refused round has another legal family to go to."""
        routing_path = self.cfg_dir / "routing.json"
        lanes_path = self.cfg_dir / "lanes.json"
        routing = json.loads(routing_path.read_text())
        lanes = json.loads(lanes_path.read_text())
        impl = next(rating for rating in routing["ratings"] if rating.get("task_type") == "implement")
        cloud_lane = lanes["lanes"][0]
        routing["ratings"].append(dict(
            impl, id="impl-agy", agent="agy", family="google", group="Gemini Models", model="gemini-4-neon",
            source="catalog/model-info.json#gemini-4-neon/high", effort="high", priority=1,
        ))
        if first_writer == "google":
            impl["priority"] = 2
        routing["groups"]["Gemini Models"] = ["google"]
        routing["group_members"]["Gemini Models"] = ["acct-g1"]
        lanes["lanes"].append(dict(cloud_lane, id="agy-rework-google", agent="agy", orca_agent="antigravity", account_lane="agy", priority=1))
        routing_path.write_text(json.dumps(routing))
        lanes_path.write_text(json.dumps(lanes))
        with self.cap_script.open("a") as capacity:
            capacity.write(
                "printf 'agy      acct-g1   Gemini Models/weekly 85%% · Gemini Models/5h 90%% · 够用的组：Gemini Models 可用     -                 实测/agy\\n'\n"
            )

    def _rework_run(self, decisions, *, rework_wait="", extra_args=(), review_budget=None, first_writer="openai"):
        # Each script invocation reports the tip for its own attempt-numbered branch (real pushed commits).
        wrapper = self.tmp / "dispatch.sh"
        tip, _ = self._setup_real_stack(branch="workro/r-impl", dispatch_script=wrapper)
        self._enable_rework_peer_writers(first_writer)
        self.attempt_tips = {2: self._push_child(tip, "workro/r-impl-attempt-2")}
        self.attempt_tips[3] = self._push_child(self.attempt_tips[2], "workro/r-impl-attempt-3")
        # rework_wait runs only in the attempt-2 `wait`, i.e. after the rework writer was confirmed submitted.
        hook = f'if [ "$1" = wait ]; then case "$*" in *attempt-2*) {rework_wait} ;; esac; fi\n' if rework_wait else ""
        _write_exec(wrapper, "#!/bin/sh\n" + hook + "case \"$*\" in\n" +
                    "".join(f"*attempt-{n}*) export FAKE_WAIT_COMMIT={self.attempt_tips[n]} ;;\n" for n in (2, 3)) +
                    f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        cfg = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(cfg, decisions=decisions)))
        proc = self._run_real_driver("r", {"FAKE_WAIT_COMMIT": tip}, extra_args, review_budget)
        calls = [args for args in self._parse_dispatch_calls() if args[0] != "wait"]
        tasks = [args[args.index("--task") + 1] for args in calls]
        self.assertEqual(tasks, ["r-impl", *[f"r-impl-attempt-{i}" for i in range(2, len(decisions)+1)]], proc.stderr)
        self.assertEqual([args[args.index("--base")+1] for args in calls], [self.base_sha, tip, self.attempt_tips[2]][:len(tasks)])
        for index, args in enumerate(calls[1:]):
            prompt = Path(args[args.index("--prompt-file")+1]).read_text()
            self.assertIn(decisions[index], prompt)
        return proc

    def _setup_high_risk_stack(self, branch, dispatch_script=FAKE_AGY_DISPATCH, *, third_reviewer=True):
        tip, _ = self._setup_real_stack(branch=branch, dispatch_script=dispatch_script)
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        review = routing["ratings"][1]
        routing["ratings"].append(dict(review, id="rev-grok", agent="grok", group="xai",
                                      family="xai", model="grok-4.7", source="catalog/model-info.json#grok-4.7/high", priority=1))
        routing["groups"]["xai"] = ["xai"]
        routing["group_members"]["xai"] = ["acct-b1"]
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        audit = lanes["lanes"][1]
        lanes["lanes"].append(dict(audit, id="grok-audit", agent="grok", account_lane="grok", priority=2))
        rows = ["printf 'grok     acct-b1   7 days 85%%                 可用     -                 实测/grok\\n'\n"]
        if third_reviewer:
            # The blind seats take the two best-rated families; this one is left for the security seat.
            routing["ratings"].append(dict(review, id="rev-agy", agent="agy", group="Gemini Models", family="google",
                                          model="gemini-4-neon", source="catalog/model-info.json#gemini-4-neon/high", priority=2))
            routing["groups"]["Gemini Models"] = ["google"]
            routing["group_members"]["Gemini Models"] = ["acct-g1"]
            lanes["lanes"].append(dict(audit, id="agy-audit", agent="agy", orca_agent="antigravity", account_lane="agy", priority=3))
            rows.append("printf 'agy      acct-g1   Gemini Models/weekly 85%% · Gemini Models/5h 90%% · 够用的组：Gemini Models 可用     -                 实测/agy\\n'\n")
        routing_path.write_text(json.dumps(routing))
        lanes_path.write_text(json.dumps(lanes))
        with self.cap_script.open("a") as capacity:
            capacity.writelines(rows)
        return tip

    def _assert_e11_resume_proc(self, proc) -> None:
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/101")

    def _assert_e11_resume(self, env5, tip5, ev_before, ev_after) -> None:
        # The resume re-verifies, keeps the one accept and the one writer, and opens the missing PR.
        self.assertEqual(sum(e["type"] == "accept" and e.get("node") == "e11-impl" for e in ev_after), 1)
        self.assertEqual(sum(e["type"] == "submit" and e.get("node") == "e11-impl" for e in ev_after), 1)
        self.assertEqual([e["sha"] for e in ev_after if e["type"] == "pr_opened"], [tip5])
        self.assertEqual([e["sha"] for e in ev_after[ev_before:] if e["type"] == "pr_opened"], [tip5])

    def _setup_multi_lane_stack(self, *, branches: dict[str, str], include_local_codex: bool = False, dispatch_script=FAKE_AGY_DISPATCH):
        tips, diffs = {}, {}
        bare = None
        for label, branch in branches.items():
            tip, diff, bare = self._init_remote_commit(branch)
            tips[label], diffs[label] = tip, diff
        first_label = next(iter(branches))
        routing = {
            "ratings": [
                {"id": "impl-codex", "source": "catalog/model-info.json#gpt-6.2-astra/xhigh", "task_type": "implement", "agent": "codex", "family": "openai", "group": "openai", "model": "gpt-6.2-astra", "effort": "xhigh", "priority": 0},
                {"id": "impl-agy", "source": "catalog/model-info.json#gemini-4-neon/high", "task_type": "implement", "agent": "agy", "family": "google", "group": "Gemini Models", "model": "gemini-4-neon", "effort": "high", "priority": 1},
                {"id": "rev-claude", "source": "catalog/model-info.json#claude-fable-5-2/high", "task_type": "review", "agent": "claude", "family": "anthropic", "group": "anthropic", "model": "claude-fable-5-2", "effort": "high", "priority": 0},
            ],
            "groups": {"openai": ["openai"], "Gemini Models": ["google"], "anthropic": ["anthropic"]},
            "group_members": {"openai": ["acct-a1"], "Gemini Models": ["acct-g1"], "anthropic": ["acct-d1"]},
        }
        lane_entries = [
            {"id": "agy-cloud-codex", "agent": "codex", "account_lane": "codex", "placement": "agy_cloud", "priority": 0, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7"},
            {"id": "agy-remote", "agent": "agy", "account_lane": "agy", "placement": "remote-a", "priority": 2, "key": "direct", "status": "live", "entry": "scripts/cloud/agy-dispatch.sh", "submit_point": "remote_dispatch_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7"},
            {"id": "local_audit", "agent": "claude", "account_lane": "claude", "placement": "local", "priority": 1, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7"},
            {"id": "claude-stopped", "agent": "claude", "account_lane": "claude", "placement": "claude_cloud", "priority": 0, "key": "direct", "status": "stopped", "entry": None, "submit_point": None, "reject_codes": None, "probe": None, "source": "plan §7"},
            {"id": "gemini-app", "agent": "agy", "account_lane": "gemini", "placement": "local", "priority": 99, "key": "none", "status": "forbidden", "entry": None, "submit_point": None, "reject_codes": None, "probe": None, "source": "P-010"},
        ]
        if include_local_codex:
            lane_entries.append(
                {"id": "local-codex", "agent": "codex", "account_lane": "codex", "placement": "local", "priority": 3, "key": "direct", "status": "live", "entry": "orca orchestration worker-start", "submit_point": "orca_worker_start_invoked", "reject_codes": [17, "REJECTED_PREFLIGHT"], "probe": "fixture probe", "source": "plan §7"}
            )
        lanes = {"stages": any_stages(), "lanes": lane_entries}
        cap_body = FAKE_CAPACITY_SCRIPT + (
            "printf 'agy      acct-g1   Gemini Models/weekly 85%% · Gemini Models/5h 90%% · 够用的组：Gemini Models 可用     -                 实测/agy\\n'\n"
        )
        self._install_operator(
            routing=routing, lanes=lanes, push_url=bare.as_uri(), dispatch_script=dispatch_script,
            wait_timeout_s=60, pr_url=f"https://github.com/{REPO_KEY}/pull/105", cap_body=cap_body,
            orca_doc={
                "proj_id": PROJ_ID, "repo": REPO_KEY, "repo_path": str(self.repo_dir),
                "base_sha": self.base_sha, "tip_sha": tips[first_label], "diff_sha256": diffs[first_label],
                "review_wt": str(self.review_wt), "review_did": "ctx_e2e_rev_pl", "review_tid": "task_e2e_rev_pl",
                "poll_dir": str(self.poll_dir), "verdict": "approve",
            },
        )
        return tips, diffs


class WorkroRunRealEndToEndBatchTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    def test_file_edge_uses_accepted_parent_tip(self):
        self._assert_child_runs_on_accepted_tip("file")

    def test_interface_edge_uses_accepted_parent_tip(self):
        self._assert_child_runs_on_accepted_tip("interface")

    def test_batch_opens_prs_each_and_in_dependency_order(self):
        for label, dag, compare in (("each", False, self.assertCountEqual), ("dependency_order", True, self.assertEqual)):
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                proc = self._run_batch(dag=dag)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                titles = [a for a in (json.loads(line)["argv"] for line in self.gh_log.read_text().splitlines()) if a[:2] == ["pr", "create"]]
                compare([args[args.index("--title") + 1] for args in titles], ["batch task 0", "batch task 1"])

    def test_real_e2e_orca_stub_is_concurrency_safe_for_worker_start_and_show(self):
        from concurrent.futures import ThreadPoolExecutor

        self._setup_real_stack(branch="workro/batch-impl")
        orca_bin = str(self.stub_bin / "orca")
        env = self._e2e_env()
        specs = []
        for idx in (1, 2):
            node = f"batch-{idx}-rev"
            vp = exec_local.verdict_path_for(str(self.state_dir), node, node, 1)
            spec = self.tmp / f"{node}.spec.txt"
            spec.write_text(f"Goal: Review {REPO_KEY} and write 5-key verdict json to {vp}.\n", encoding="utf-8")
            specs.append((node, spec))

        start_barrier = Barrier(3, timeout=30)
        done_starts = Event()

        def run_start(spec: Path):
            start_barrier.wait()
            return subprocess.run(
                [orca_bin, "orchestration", "worker-start", "--environment", "local", "--worktree", "new-top-level",
                 "--base-branch", self.base_sha,
                 "--repo", f"id:{PROJ_ID}", "--agent", "claude", "--model", "claude-fable-5-2",
                 "--spec-file", str(spec)],
                env=env, capture_output=True, text=True, check=False,
            )

        def poll_inbox():
            start_barrier.wait()
            results = []
            while not done_starts.is_set() or len(results) < 2:
                results.append(subprocess.run(
                    [orca_bin, "orchestration", "inbox", "--environment", "local", "--json"],
                    env=env, capture_output=True, text=True, check=False,
                ))
            return results

        with self.subTest(race="worker_start_and_inbox"):
            with ThreadPoolExecutor(max_workers=3) as pool:
                f1 = pool.submit(run_start, specs[0][1])
                f2 = pool.submit(run_start, specs[1][1])
                f_inbox = pool.submit(poll_inbox)
                r1, r2 = f1.result(), f2.result()
                done_starts.set()
                inbox_runs = f_inbox.result()

            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            for proc in inbox_runs:
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(json.loads(proc.stdout)["ok"])
            final_inbox = json.loads(subprocess.check_output(
                [orca_bin, "orchestration", "inbox", "--environment", "local", "--json"], env=env, text=True,
            ))
            dids = {json.loads(msg["payload"])["dispatchId"] for msg in final_inbox["result"]["messages"]}
            self.assertEqual(dids, {"ctx_batch_1_rev_attempt_1_verdict", "ctx_batch_2_rev_attempt_1_verdict"})
            self.assertTrue((self.review_wt / ".git").exists())

        with self.subTest(race="worker_show_counter"):
            show_did = "ctx_batch_2_rev_attempt_1_verdict"
            workers = 8
            show_barrier = Barrier(workers, timeout=30)

            def run_show(_idx: int):
                show_barrier.wait()
                return subprocess.run(
                    [orca_bin, "orchestration", "worker-show", "--environment", "local", "--dispatch", show_did, "--json"],
                    env=env, capture_output=True, text=True, check=False,
                )

            with ThreadPoolExecutor(max_workers=workers) as pool:
                show_results = list(pool.map(run_show, range(workers)))
            for proc in show_results:
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["result"]["dispatchId"], show_did)
            self.assertEqual(int((self.poll_dir / f"{show_did}.count").read_text(encoding="utf-8")), workers)

    def test_batch_writers_overlap_on_the_same_plane_under_cap(self):
        proc = self._run_batch(overlap=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        writers = [ev for ev in events if ev.get("node") in {"batch-1-impl", "batch-2-impl"}]
        submitted = [idx for idx, ev in enumerate(writers) if ev["type"] == "submit" and ev.get("placement") == "agy_cloud"]
        completed = [idx for idx, ev in enumerate(writers) if ev["type"] == "receipt" and ev.get("status") == "completed"]
        self.assertEqual(len(submitted), 2, writers)
        self.assertEqual(len(completed), 2, writers)
        self.assertLess(max(submitted), min(completed), writers)

    def test_batch_cloud_cap_spills_peer_to_local(self):
        proc = self._run_batch(mixed=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        writers = [e for e in events if e["type"] == "submit" and e["node"].endswith("-impl")]
        self.assertCountEqual([e["placement"] for e in writers], ["local_orca_worker", "agy_cloud"])
        self.assertEqual(sum(json.loads(line)["argv"][:2] == ["pr", "create"] for line in self.gh_log.read_text().splitlines()), 2)
        remote_calls = [args for args in self._parse_dispatch_calls() if args[0] != "wait"]
        self.assertEqual(len(remote_calls), 1)
        remote_prompt = Path(os.path.realpath(remote_calls[0][remote_calls[0].index("--prompt-file") + 1])).read_text(encoding="utf-8")
        self.assertEqual(remote_prompt.count("允许写入的文件："), 1)
        self.assertEqual(remote_prompt.count("时间预算：5400s"), 1)
        self.assertEqual(remote_prompt.count("截止时间（UTC）："), 1)
        self.assertEqual(remote_prompt.count("验收命令：true"), 1)
        for dup in ("Allowed files:", "Verify commands:", "Deadline:"):
            self.assertNotIn(dup, remote_prompt)

    def test_batch_bad_spec_blocks_before_dispatch(self):
        proc = self._run_batch(invalid=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.gh_log.exists())
        self.assertIn("expected allowed_files", proc.stderr)


class WorkroRunRealEndToEndReworkTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    def test_rework_dispatch_receives_the_pinned_run_policy(self):
        captured = self.tmp / "rework-policy.json"
        _write_exec(self.stub_bin / "workro", f'''#!{sys.executable}
import hashlib, json, os, sys
from pathlib import Path
from workro import cli

args = sys.argv[1:]
if args[2:4] == ["dispatch", "r-impl"] and "--branch" in args:
    policy_path = os.environ.get("WORKRO_RUN_ACCEPT_POLICY_PATH")
    record = {{"path": policy_path, "pin": os.environ.get("WORKRO_RUN_ACCEPT_POLICY_SHA256")}}
    if policy_path:
        path = Path(policy_path)
        content = path.read_bytes()
        record.update(digest=hashlib.sha256(content).hexdigest(), mode=path.stat().st_mode & 0o777,
                      verify=json.loads(content)["repos"][{REPO_KEY!r}]["verify_commands"])
    Path({str(captured)!r}).write_text(json.dumps(record))
raise SystemExit(cli.main(args))
''')
        proc = self._rework_run(["reject: preserve whitespace", "approve"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        observed = json.loads(captured.read_text())
        self.assertTrue(observed["path"])
        self.assertEqual(observed["digest"], observed["pin"])
        self.assertEqual(observed["mode"], 0o400)
        self.assertEqual(observed["verify"], ["python3 -c 'print(1)'"])

    def test_rework_opens_latest_reviewed_branch(self):
        proc = self._rework_run(["reject: preserve whitespace in note.txt", "approve"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pr = next(c for c in map(json.loads, self.gh_log.read_text().splitlines()) if c["argv"][:2] == ["pr", "create"])
        self.assertEqual(pr["argv"][pr["argv"].index("--head")+1], "workro/r-impl-attempt-2")
        self.assertIn(self.attempt_tips[2], pr["body"])

    def test_rework_after_pre_submit_failure_and_successful_fallback(self):
        # Reproduce a failed lane on the first claim, before the fallback lane submits.
        _write_exec(self.stub_bin / "workro", f'''#!{sys.executable}
import sys
from workro import cli, ledger

args = sys.argv[1:]
if args[2:4] == ["dispatch", "r-impl"] and "--branch" not in args:
    ledger.Ledger(args[1]).append({{"type": "receipt", "node": "r-impl", "attempt": 1,
        "state": "before_submit_point", "status": "submit_not_started", "lane": "previous-lane"}})
raise SystemExit(cli.main(args))
''')
        proc = self._rework_run(["reject: preserve whitespace in note.txt", "approve"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        receipts = [ev["status"] for ev in events if ev["node"] == "r-impl" and ev["type"] == "receipt"]
        self.assertEqual(receipts, ["submit_not_started", "completed", "completed"])

    def test_slow_rework_writer_pauses_the_coordination_clock(self):
        # Scaled: a 7s writer against a 5s coordination budget stands in for a >12-minute rework.
        started = time.monotonic()
        proc = self._rework_run(["reject: preserve whitespace in note.txt", "approve"], rework_wait="sleep 7", review_budget=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertGreaterEqual(time.monotonic() - started, 7)
        self.assertNotIn("stop-loss", proc.stderr)
        state = json.loads((self.state_dir / "runs" / "r" / "review-state.json").read_text())
        self.assertEqual(state["writer_expiry_attempt"], 2)
        self.assertEqual(state["approved_tip"], self.attempt_tips[2])

    def test_hung_rework_writer_hits_writer_expiry_and_reaps_the_wait_group(self):
        self.assertTrue(_process_alive(os.getpid()))
        pids = self.tmp / "wait-pids"
        self.addCleanup(_cleanup_recorded_pids, pids)
        started = time.monotonic()
        proc = self._rework_run(["reject: preserve whitespace in note.txt", "approve"],
                                rework_wait=f"sleep 300 & echo \"$$ $!\" > {shlex.quote(str(pids))}; wait",
                                extra_args=("--timeout", "3"))
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human: rework writer expiry elapsed", proc.stderr)
        self.assertNotIn("stop-loss", proc.stderr)
        self.assertLess(time.monotonic() - started, 60)
        leader, sleeper = map(int, pids.read_text().split())
        for pid in (leader, sleeper):
            self.assertFalse(_process_alive(pid), f"orphaned wait process {pid}")
        state = json.loads((self.state_dir / "runs" / "r" / "review-state.json").read_text())
        self.assertEqual(state["status"], "needs_human")
        self.assertEqual(state["writer_expiry_attempt"], 2)

    def test_rework_stops_after_third_verdict(self):
        proc = self._rework_run(["reject: first finding", "reject: second finding", "reject: third finding"])
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human: three reviewed revisions exhausted", proc.stderr)
        self.assertIn("third finding", proc.stderr)
        self.assertIn("workro/r-impl-attempt-3", proc.stderr)
        path = Path(proc.stderr.split(" verdict=", 1)[1].splitlines()[0])
        self.assertEqual(json.loads(path.read_text())["tip"], self.attempt_tips[3])
        self.assertFalse(self.gh_log.exists())

    def test_second_valid_block_on_codex_stops_before_third_writer(self):
        """Google is refused in prose, codex in JSON; the google quota is spent by then, so no writer is left."""
        block = json.dumps({"findings": [{"location": "note.txt:1", "invariant": "keep whitespace", "reproducer": "compare indent"}]})
        spend_google = f"sed -i.bak 's/weekly 85%%/weekly 0%%/' {shlex.quote(str(self.cap_script))}"
        proc = self._rework_run(["reject: first finding", block], first_writer="google", rework_wait=spend_google)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("round 3 rewrite excluding writer family openai", proc.stderr)
        state = json.loads((self.state_dir / "runs/r/review-state.json").read_text())
        self.assertEqual(state["escalation"], "needs_human")
        self.assertFalse(self.gh_log.exists())
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual([e["family"] for e in events if e["node"] == "r-impl" and e["type"] == "submit"], ["google", "openai"])
        rejects = [e for e in events if e["node"] == "r-impl" and e.get("reason") == "review_rework"]
        verdicts = [json.loads((self.state_dir / e["report_path"]).read_text())["verdict"] for e in rejects]
        self.assertEqual(verdicts, ["reject: first finding", block])

    def test_second_block_escalates_writer_and_rebinds_review(self):
        """Two evidence-backed blocks escalate a non-openai writer to codex and rebind review.

        Escalation only exists for a non-openai first writer (an openai writer has no stronger
        rewrite family). Cloud-first implement ranking puts rating priority (#7) ahead of the
        remaining-quota tiebreaker, so with the shared fixture the priority-0 codex rating would
        now be the first writer. This test therefore ranks the agy rating ahead of codex so the
        first writer stays google; the asserted google, google, openai sequence is unchanged.
        """
        wrapper = self.tmp / "escalate.sh"
        tips, _ = self._setup_multi_lane_stack(branches={"initial": "workro/r-impl"}, dispatch_script=wrapper)
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        for rating in routing["ratings"]:
            if rating["id"] == "impl-codex":
                rating["priority"] = 2
        routing_path.write_text(json.dumps(routing))
        second = self._push_child(tips["initial"], "workro/r-impl-attempt-2")
        third = self._push_child(second, "workro/r-impl-attempt-3")
        _write_exec(wrapper, "#!/bin/sh\ncase \"$*\" in\n" +
                    f"*attempt-2*) export FAKE_WAIT_COMMIT={second} ;;\n*attempt-3*) export FAKE_WAIT_COMMIT={third} ;;\n" +
                    f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        block = json.dumps({"findings": [{"location": "note.txt:1", "invariant": "keep whitespace", "reproducer": "compare indent"}]})
        cfg = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(cfg, decisions=[block, block, "approve"])))
        proc = self._run_real_driver("r", {"FAKE_WAIT_COMMIT": tips["initial"]})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual([row["family"] for row in events if row["type"] == "route" and row["node"] == "r-impl"],
                         ["google", "openai", "google"])
        self.assertEqual([row["node"] for row in events if row["type"] == "handover" and row["node_type"] == "review"],
                         ["r-rev", "r-rev-attempt-2", "r-rev-attempt-3"])
        self.assertEqual(json.loads((self.state_dir / "runs/r/review-state.json").read_text())["escalation"], "escalated")


class WorkroRunRealEndToEndTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    """Real bin/workro-run -> real bin/workro -> fake_agy_dispatch.sh + fake orca + fake gh."""

    def test_f4_high_risk_remote_driver_opens_after_three_role_reviews(self):
        branch = "workro/high-impl"
        tip = self._setup_high_risk_stack(branch)
        orca_doc = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(orca_doc, decisions=["approve"] * 3)))
        process = self._run_real_driver("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        self.assertEqual(process.returncode, 0, process.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        accepted = next(ev for ev in events if ev["type"] == "accept" and ev["node"] == "high-impl")
        self.assertEqual(accepted["review_families"], ["anthropic", "google", "xai"])
        self.assertEqual(accepted["review_nodes"], ["high-rev-blind_primary", "high-rev-security", "high-rev-blind_secondary"])
        self.assertEqual(sum(json.loads(line)["argv"][:2] == ["pr", "create"] for line in self.gh_log.read_text().splitlines()), 1)
        submitted = {ev["node"]: ev["family"] for ev in events if ev["type"] == "submit" and ev.get("node_type") == "review"}
        self.assertEqual(submitted, {"high-rev-blind_primary": "anthropic", "high-rev-blind_secondary": "xai",
                                     "high-rev-security": "google"})
        security = next(ev for ev in events if ev["type"] == "route" and ev["node"] == "high-rev-security")
        self.assertEqual(sorted(row["cand"] for row in security["excluded"]),
                         ["grok-audit/grok-4.7", "local_audit/claude-fable-5-2"])

    def test_high_risk_accepts_a_clean_patch_with_only_speculative_notes(self):
        branch = "workro/high-impl"
        tip = self._setup_high_risk_stack(branch)
        orca_doc = json.loads(self.orca_state.read_text())
        notes = json.dumps({"findings": [
            {"category": "BLOCK", "location": "note.txt:1", "summary": "For correctness, I prefer a shorter sentence."},
            {"summary": "A downstream reader might misparse non-UTF-8 input, which the contract excludes."},
            {"summary": "An unrelated baseline log message could use different punctuation."},
        ]})
        self.orca_state.write_text(json.dumps(dict(orca_doc, decisions=[notes, "approve", "approve"])))
        result = self._run_real_driver("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        self.assertEqual(result.returncode, 0, result.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertFalse(any(e.get("reason") == "review_rework" for e in events))
        self.assertTrue(any(e.get("reason") == "remote_accept_ok" for e in events))
        self.assertTrue(any(json.loads(line)["argv"][:2] == ["pr", "create"] for line in self.gh_log.read_text().splitlines()))

    def test_high_risk_retries_one_malformed_verdict_with_three_distinct_passing_reviewers(self):
        branch = "workro/high-impl"
        tip = self._setup_high_risk_stack(branch)
        cfg = json.loads(self.orca_state.read_text())
        self.orca_state.write_text(json.dumps(dict(cfg, decisions=["{", "approve", "approve", "approve"])))
        result = self._run_real_driver("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        self.assertEqual(result.returncode, 0, result.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        accepted = next(e for e in events if e.get("reason") == "remote_accept_ok")
        self.assertEqual(set(accepted["review_families"]), {"anthropic", "google", "xai"})
        self.assertEqual(sum(n.endswith("-verdict-retry") for n in accepted["review_nodes"]), 1)
        self.assertIn("high-rev-security", accepted["review_nodes"])
        self.assertFalse(any(e.get("reason") == "review_rework" for e in events))

    def test_high_risk_rework_runs_every_review_role_for_the_new_tip(self):
        branch = "workro/high-impl"
        next_branch = "workro/high-impl-attempt-2"
        wrapper = self.tmp / "dispatch.sh"
        tip = self._setup_high_risk_stack(branch, wrapper)
        # The round-1 openai writer is rejected with evidence, so round 2 needs a writer of another family.
        routing_path = self.cfg_dir / "routing.json"
        routing = json.loads(routing_path.read_text())
        routing["ratings"].append({"id": "impl-agy", "source": "catalog/model-info.json#gemini-4-neon/high", "task_type": "implement", "agent": "agy", "family": "google", "group": "Gemini Models", "model": "gemini-4-neon", "effort": "high", "priority": 1})
        # The round-2 google writer and both blind seats leave only the openai family for the security seat.
        routing["ratings"].append(dict(routing["ratings"][0], id="rev-openai", task_type="review", agent="cursor", priority=3))
        routing_path.write_text(json.dumps(routing))
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"].append(dict(lanes["lanes"][0], id="agy-remote", agent="agy", account_lane="agy", placement="remote-a", priority=2))
        lanes["lanes"].append(dict(lanes["lanes"][1], id="openai-audit", agent="cursor", account_lane="codex", priority=4))
        lanes_path.write_text(json.dumps(lanes))
        next_tip = self._push_child(tip, next_branch)
        _write_exec(wrapper, "#!/bin/sh\ncase \"$*\" in\n" +
                    f"*attempt-2*) export FAKE_WAIT_COMMIT={next_tip} FAKE_BRANCH={next_branch} ;;\n" +
                    f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        orca_doc = json.loads(self.orca_state.read_text())
        shared = {"location": "note.txt:1", "invariant": "Preserve the record terminator",
                  "reproducer": "Read an empty record and observe that its terminator is missing"}
        primary = json.dumps({"findings": [shared, {"location": "note.txt:2", "invariant": "first finding", "reproducer": "First fixture"}]})
        secondary = json.dumps({"findings": [{**shared, "category": "baseline speculation"},
                                             {"location": "note.txt:3", "invariant": "second finding", "reproducer": "Second fixture"}]})
        diff, _, err = accept.compute_diff_sha256(self.tmp / f"child-{next_branch.replace('/', '_')}", self.base_sha, next_tip)
        self.assertIsNone(err)
        self.orca_state.write_text(json.dumps(dict(orca_doc, diff_by_tip={next_tip: diff},
                                                  decisions=[primary, secondary, "approve", "approve", "approve"])))
        process = self._run_real_driver("high", {"FAKE_WAIT_COMMIT": tip, "FAKE_BRANCH": branch}, ["--risk", "high"])
        self.assertEqual(process.returncode, 0, process.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        rejections = [ev for ev in events if ev.get("reason") == "review_rework"]
        self.assertEqual(len(rejections), 1)
        rejection = rejections[0]
        from workro import dispatch
        _, findings = accept.resume_review_rework(str(self.state_dir), rejection)
        self.assertEqual(findings.count(shared["invariant"]), 1)
        dispatch_calls = [args for args in self._parse_dispatch_calls() if args[0] != "wait"]
        rework_prompt = Path(dispatch_calls[1][dispatch_calls[1].index("--prompt-file") + 1]).read_text()
        self.assertEqual(rework_prompt.count(shared["invariant"]), 1)
        self.assertIn("first finding", findings)
        self.assertIn("second finding", findings)
        for path in ("verdict.json", "../outside/verdict.json", str(self.tmp / "outside/verdict.json")):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "invalid saved rejection"):
                dispatch.resume_rework(str(self.state_dir), {**rejection, "review_rework_paths": [path]})
        accepted = next(ev for ev in events if ev.get("reason") == "remote_accept_ok")
        self.assertEqual(accepted["sha"], next_tip)
        self.assertEqual(accepted["review_nodes"], ["high-rev-attempt-2-blind_primary", "high-rev-attempt-2-security",
                                                    "high-rev-attempt-2-blind_secondary"])
        self.assertEqual(accepted["review_families"], ["anthropic", "openai", "xai"])
        self.assertFalse(any(ev["node"] == "high-rev-security" for ev in events if ev["type"] == "submit"))

    def test_real_e2e_remote_writer_collect_local_review_acceptances_and_pr(self) -> None:
        branch = "workro/e7-impl"
        tip_sha, diff_sha = self._setup_real_stack(branch=branch)
        proc = self._run_real_driver("e7", fake_dispatch_env("term_00000000-0000-4000-8000-0000000000e7", FAKE_BRANCH=branch, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip_sha))
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/99")

        # Fake dispatch script called twice with real dispatch + wait phases.
        dcalls = self._parse_dispatch_calls()
        self.assertEqual(len(dcalls), 2, dcalls)
        self.assertEqual(dcalls[0][::2], ["--host", "--where", "--worktree", "--repo", "--task",
                                         "--prompt-file", "--model", "--base", "--purpose"])
        self.assertEqual(dcalls[0][1], "synth-remote-host")
        self.assertIn("--where", dcalls[0])
        self.assertEqual(dcalls[0][dcalls[0].index("--where") + 1], "cloud")
        self.assertEqual(dcalls[0][dcalls[0].index("--task") + 1], "e7-impl")
        self.assertEqual(
            dcalls[1],
            ["wait", "--host", dcalls[0][1], "--terminal", "term_00000000-0000-4000-8000-0000000000e7",
             "--task", dcalls[0][9], "--branch", branch, "--timeout", "5400"],
        )
        # Real end-to-end remote prompt states each fact once via the Chinese header (no English duplicates).
        prompt_path = Path(os.path.realpath(dcalls[0][dcalls[0].index("--prompt-file") + 1]))
        prompt_text = prompt_path.read_text(encoding="utf-8")
        prompt_lines = prompt_text.splitlines()
        self.assertEqual(prompt_lines[0], "真实样本：无（仅合成夹具与桩，不含任何真实数据与凭据）")
        self.assertEqual(prompt_lines[1], "允许写入的文件：note.txt")
        self.assertEqual(prompt_lines[2], "时间预算：5400s")
        self.assertRegex(prompt_lines[3], r"^截止时间（UTC）：\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertNotIn("推送节奏与时间盒：", prompt_text)
        self.assertEqual(prompt_lines[5], "验收命令：python3 -c 'print(1)'")
        self.assertEqual(prompt_text.count("允许写入的文件："), 1)
        self.assertEqual(prompt_text.count("时间预算："), 1)
        self.assertEqual(prompt_text.count("截止时间（UTC）："), 1)
        self.assertEqual(prompt_text.count("验收命令："), 1)
        self.assertEqual(prompt_text.count("python3 -c 'print(1)'"), 1)
        for dup in ("Allowed files:", "Verify commands:", "Deadline:", "截止时间："):
            self.assertNotIn(dup, prompt_text)

        # Validate every ledger event at each step in order.
        events = ledger.Ledger(str(self.state_dir)).read_events()
        for ev in events:
            self.assertEqual(ledger.validate_event(ev), ev)
        impl_events = [e for e in events if e.get("node") == "e7-impl"]
        rev_events = [e for e in events if e.get("node") == "e7-rev"]
        # The fixture pushes the branch before the dispatch, so the driver keeps the commit it already had.
        before = impl_events.pop(4)
        self.assertEqual((before["type"], before["status"], before["branch"], before["reason"]),
                         ("supervisor_message", "writer_branch_before", branch, f"pre_head:{tip_sha}"))
        self.assertEqual(
            [(e["type"], e.get("status")) for e in impl_events],
            [
                ("handover", None),
                ("graph_accepted", None),
                ("claim", "claimed"),
                ("route", None),
                ("claim", "write_ahead"),
                ("submit", "submitted"),
                ("receipt", "completed"),
                ("accept", "accepted"),
                ("pr_opened", "opened"),
                ("merge", "off"),
            ],
        )
        self.assertEqual(impl_events[3]["placement"], "agy_cloud")
        self.assertEqual(impl_events[3]["family"], "openai")
        self.assertEqual((impl_events[5]["sample_ref"], impl_events[5]["branch"]), ("term_00000000-0000-4000-8000-0000000000e7", branch))
        impl_receipt = impl_events[6]
        expected_local_receipt_fields = {
            "type", "node", "graph", "feature", "node_type", "placement",
            "agent", "model", "effort", "account", "family", "attempt",
            "timestamp", "state", "status", "sample_ref", "repo", "sha",
            "commit", "fence", "branch", "exit_code",
        }
        self.assertTrue(expected_local_receipt_fields.issubset(set(impl_receipt.keys())), impl_receipt.keys())
        self.assertRegex(impl_receipt["commit"], r"^[0-9a-f]{40}$")
        self.assertNotEqual(impl_receipt["commit"], tip_sha[:7])
        self.assertEqual((impl_receipt["exit_code"], impl_receipt["commit"], impl_receipt["branch"]), (0, tip_sha, branch))

        self.assertEqual(
            [(e["type"], e.get("status")) for e in rev_events],
            [
                ("handover", None),
                ("graph_accepted", None),
                ("claim", "claimed"),
                ("route", None),
                ("claim", "write_ahead"),
                ("submit", "submitted"),
                ("receipt", "completed"),
                ("worker_release", "released"),
                # G1 records small-tier review evidence at PR open.
                ("accept", "accepted"),
            ],
        )
        self.assertEqual((rev_events[1]["writer_node_id"], rev_events[1]["family"]), ("e7-impl", "openai"))
        self.assertEqual((rev_events[3]["placement"], rev_events[3]["family"], rev_events[3]["agent"]), ("local", "anthropic", "claude"))
        # Seam 1: review dispatch reads the bound full 40-hex writer tip from the collect receipt.
        self.assertEqual(exec_local._bound_writer_tip_from_ledger(events, str(self.state_dir), "e7-rev"), tip_sha)
        self.assertEqual(rev_events[5].get("commit"), tip_sha)
        self.assertEqual(rev_events[6]["exit_code"], 0)
        rel_rp = rev_events[6]["report_path"]
        vdoc, _, v_err, _ = accept._load_and_validate_verdict_file(self.state_dir / rel_rp)
        self.assertIsNone(v_err)
        self.assertEqual(vdoc, {"repo": REPO_KEY, "base": self.base_sha, "tip": tip_sha, "diff_sha256": diff_sha, "verdict": "approve"})

        # gh pr create invoked once on the existing remote branch with bound metadata.
        gh_calls = [json.loads(ln) for ln in self.gh_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([c["argv"][:2] for c in gh_calls], [["pr", "create"], ["pr", "view"]])
        gh_calls = gh_calls[:1]
        argv = gh_calls[0]["argv"]
        self.assertEqual(argv[:2], ["pr", "create"])
        self.assertEqual(argv[argv.index("--head") + 1], branch)
        self.assertEqual(argv[argv.index("--base") + 1], "main")
        self.assertIn(tip_sha, gh_calls[0]["body"])
        self.assertIn(diff_sha, gh_calls[0]["body"])
        self.assertIn("approve", gh_calls[0]["body"])

        # Final workro status reports both nodes done and 0 unknown_submitted.
        st_proc = subprocess.run([str(REPO_ROOT / "bin" / "workro"), "--state-dir", str(self.state_dir), "status"], env=self._e2e_env(), text=True, capture_output=True, check=True)
        st = json.loads(st_proc.stdout)
        self.assertEqual(st["unknown_submitted"], 0)
        self.assertEqual(st["nodes"]["e7-impl"]["state"], "done")
        self.assertEqual(st["nodes"]["e7-rev"]["state"], "done")

    def test_retry_preflight_allows_stopped_rated_lane_but_route_stays_fail_closed(self) -> None:
        self._setup_real_stack(branch="workro/stopped-impl")
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"][0]["status"] = "stopped"
        lanes_path.write_text(json.dumps(lanes))
        result = self._run_real_driver("stopped", extra_args=["--retry-failed"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("route stopped-impl", result.stderr)
        self.assertNotIn("rated_lane_not_live", result.stderr)
        self.assertEqual(self._parse_dispatch_calls(), [])

    def test_real_e2e_resume_already_submitted_and_resumable_next_command(self) -> None:
        # 1. Exact e7-impl case: remote writer already submitted in ledger -> re-running bin/workro-run
        #    with the same --run-id and --state-dir collects e7-impl without re-intaking or re-dispatching.
        branch = "workro/e7-impl"
        tip_sha, _ = self._setup_real_stack(branch=branch)
        workro_bin = str(REPO_ROOT / "bin" / "workro")
        env_d = self._e2e_env(fake_dispatch_env("term_00000000-0000-4000-8000-0000000000e7", FAKE_BRANCH=branch, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip_sha))
        plan_sha = hashlib.sha256(self.task_file.read_bytes()).hexdigest()
        ho_file = self.tmp / "pre-e7-handover.json"
        ho_file.write_text(json.dumps({
            "item_ref": "e7-impl", "repo": REPO_KEY, "acceptance": ["feat: real e2e e7"],
            "risk_tier": "small", "handed_at": "2026-12-10T01:00:00Z", "kind": "implement",
            "data_level": "normal", "source": {"plan_sha256": plan_sha, "approval": "workro-run:e7"},
            "owned_files": ["note.txt"], "base_sha": self.base_sha,
        }), encoding="utf-8")
        spec_file = self.tmp / "pre-e7-spec.md"
        spec_file.write_text("Goal: Update note.txt.\n", encoding="utf-8")
        for subcmd in (
            ["intake-handover", str(ho_file)],
            ["plan", "e7-impl"],
            ["next"],
            ["route", "e7-impl"],
            ["dispatch", "e7-impl", "--spec-file", str(spec_file)],
        ):
            if subcmd[0] == "dispatch":
                ledger.Ledger(str(self.state_dir)).append({
                    "type": "receipt", "node": "e7-impl", "attempt": 1,
                    "state": "before_submit_point", "status": "submit_not_started",
                    "lane": "previous-lane", "reason": "before_submit_point:remote_dispatch_exec_failed",
                })
            r = subprocess.run([workro_bin, "--state-dir", str(self.state_dir), *subcmd], env=env_d, text=True, capture_output=True, check=False)
            self.assertEqual(r.returncode, 0, msg=f"{subcmd}: {r.stdout}\n{r.stderr}")
        self.assertEqual(len(self._parse_dispatch_calls()), 1)

        proc = self._run_real_driver("e7", env_d)
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertEqual(proc.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/99")
        dcalls = self._parse_dispatch_calls()
        self.assertEqual(len(dcalls), 2, dcalls)
        self.assertEqual(dcalls[1][0], "wait")
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(len([e for e in events if e.get("node") == "e7-impl" and e.get("type") == "handover"]), 1)
        self.assertEqual(len([e for e in events if e.get("node") == "e7-impl" and e.get("type") == "submit"]), 1)
        self.assertEqual([e["status"] for e in events if e.get("node") == "e7-impl" and e.get("type") == "receipt"], ["submit_not_started", "completed"])

        # 2. A human hold remains unsafe even with explicit retry and an available fallback.
        self.tearDown()
        self.setUp()
        branch2 = "workro/e8-impl-attempt-2"
        self._setup_real_stack(branch=branch2)
        lanes_path = self.cfg_dir / "lanes.json"
        lanes = json.loads(lanes_path.read_text())
        lanes["lanes"].append(dict(lanes["lanes"][0], id="agy-cloud-backup", priority=10))
        lanes_path.write_text(json.dumps(lanes))
        proc_fail = self._run_real_driver("e8", fake_dispatch_env("term_00000000-0000-4000-8000-0000000000e8", FAKE_WAIT_RC="20"))
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertIn("status='needs_human'", proc_fail.stderr)
        self.assertIn("Next command:", proc_fail.stderr)
        next_cmd_str = proc_fail.stderr.split("Next command:", 1)[1].strip().splitlines()[0].strip()
        toks = shlex.split(next_cmd_str)
        self.assertTrue(toks[0].startswith("WORKRO_CONFIG_DIR="))
        resume_argv = toks[1:]
        self.assertIn("--run-id", resume_argv)
        self.assertIn("e8", resume_argv)
        self.assertIn("--state-dir", resume_argv)
        self.assertIn(str(self.state_dir), resume_argv)

        self.assertNotIn("--retry-failed", resume_argv)
        events_before = ledger.Ledger(str(self.state_dir)).read_events()
        calls_before = self._parse_dispatch_calls()
        stopped = subprocess.run([*resume_argv, "--retry-failed"], env=self._e2e_env(), text=True, capture_output=True)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertIn("writer not confirmed stopped", stopped.stderr)
        self.assertIn("needs_human", stopped.stderr)
        self.assertEqual(self._parse_dispatch_calls(), calls_before)
        self.assertEqual(ledger.Ledger(str(self.state_dir)).read_events(), events_before)

        # 3. Collect pre-run refusal leaves node submitted; executing the printed Next command
        #    resumes straight at collect (never re-dispatches!) and completes PR.
        self.tearDown()
        self.setUp()
        branch3 = "workro/e9-impl"
        wrapper = self.tmp / "toggle_dispatch.sh"
        _write_exec(wrapper, f"#!/bin/sh\nif [ \"${{1:-}}\" != \"wait\" ] && [ -n \"${{DISABLE_AFTER_DISPATCH:-}}\" ]; then\n  chmod 0644 \"$0\"\nfi\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n")
        tip3, _ = self._setup_real_stack(branch=branch3, dispatch_script=wrapper)
        proc_ref = self._run_real_driver("e9", fake_dispatch_env("term_00000000-0000-4000-8000-0000000000e9", FAKE_BRANCH=branch3, DISABLE_AFTER_DISPATCH="1"))
        self.assertNotEqual(proc_ref.returncode, 0)
        self.assertIn("remote_dispatch_script_not_executable", proc_ref.stderr)
        next_cmd_3 = proc_ref.stderr.split("Next command:", 1)[1].strip().splitlines()[0].strip()
        resume_argv_3 = shlex.split(next_cmd_3)[1:]
        wrapper.chmod(0o755)
        proc_res3 = subprocess.run(
            resume_argv_3,
            env=self._e2e_env(fake_dispatch_env("term_00000000-0000-4000-8000-0000000000e9", FAKE_BRANCH=branch3, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip3)),
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(proc_res3.returncode, 0, msg=f"stderr={proc_res3.stderr}\nstdout={proc_res3.stdout}")
        self.assertEqual(proc_res3.stdout.strip(), f"https://github.com/{REPO_KEY}/pull/99")
        dcalls3 = self._parse_dispatch_calls()
        self.assertEqual(len(dcalls3), 2, dcalls3)
        self.assertEqual(dcalls3[1][0], "wait")
        ev3 = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(len([e for e in ev3 if e.get("node") == "e9-impl" and e.get("type") == "submit"]), 1)

        # 4. Collect timeout writes unknown_submitted; executing printed Next command fails closed
        #    without re-intaking or re-dispatching.
        self.tearDown()
        self.setUp()
        branch4 = "workro/e10-impl"
        self._setup_real_stack(branch=branch4, wait_timeout_s=0.2)
        proc_to = self._run_real_driver("e10", fake_dispatch_env("term_00000000-0000-4000-8000-000000000010", FAKE_BRANCH=branch4, FAKE_WAIT_RC="0", FAKE_SLEEP="5"))
        self.assertNotEqual(proc_to.returncode, 0)
        self.assertIn("collect_timeout", proc_to.stderr)
        next_cmd_4 = proc_to.stderr.split("Next command:", 1)[1].strip().splitlines()[0].strip()
        resume_argv_4 = shlex.split(next_cmd_4)[1:]
        calls_before = len(self._parse_dispatch_calls())
        proc_to2 = subprocess.run([*resume_argv_4, "--retry-failed"], env=self._e2e_env(), text=True, capture_output=True, check=False)
        self.assertNotEqual(proc_to2.returncode, 0)
        self.assertIn("unknown_submitted", proc_to2.stderr)
        self.assertEqual(len(self._parse_dispatch_calls()), calls_before)

        # 5. Resume after both impl and rev completed (e.g. gh pr create failed earlier):
        #    re-running skips both impl and rev completely and opens PR cleanly.
        self.tearDown()
        self.setUp()
        branch5 = "workro/e11-impl"
        tip5, _ = self._setup_real_stack(branch=branch5)
        self.gh_state.write_text(json.dumps({"fail_rc": 1, "fail_stderr": "gh transient error"}), encoding="utf-8")
        env5 = fake_dispatch_env("term_00000000-0000-4000-8000-000000000011", FAKE_BRANCH=branch5, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip5)
        proc_gh_fail = self._run_real_driver("e11", env5)
        self.assertNotEqual(proc_gh_fail.returncode, 0)
        self.assertIn("remote PR open refused for e11-impl: gh_pr_create_failed", proc_gh_fail.stderr)
        self.assertNotIn("gh transient error", proc_gh_fail.stderr)
        dcalls_before = len(self._parse_dispatch_calls())
        ev_before = len(ledger.Ledger(str(self.state_dir)).read_events())
        self.gh_state.write_text(json.dumps({"pr_url": f"https://github.com/{REPO_KEY}/pull/101"}), encoding="utf-8")
        proc_gh_ok = self._run_real_driver("e11", env5)
        self._assert_e11_resume_proc(proc_gh_ok)
        self.assertEqual(len(self._parse_dispatch_calls()), dcalls_before)
        ev_after = ledger.Ledger(str(self.state_dir)).read_events()
        self._assert_e11_resume(env5, tip5, ev_before, ev_after)

    def test_real_e2e_remote_open_pr_blocks_on_non_go_verdict_and_nonzero_writer_exit(self) -> None:
        # 1. Review verdict is not GO (e.g. "reject") -> no PR is opened.
        branch_nogo = "workro/e12-impl"
        tip_nogo, _ = self._setup_real_stack(branch=branch_nogo)
        orca_cfg = json.loads(self.orca_state.read_text(encoding="utf-8"))
        orca_cfg["verdict"] = "reject"
        self.orca_state.write_text(json.dumps(orca_cfg), encoding="utf-8")
        proc_nogo = self._run_real_driver("e12", fake_dispatch_env("term_00000000-0000-4000-8000-000000000012", FAKE_BRANCH=branch_nogo, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tip_nogo), ["--no-rework"])
        self.assertNotEqual(proc_nogo.returncode, 0)
        self.assertIn("NO-GO", proc_nogo.stderr)
        self.assertFalse(self.gh_log.exists(), "gh pr create must not run when review verdict is not GO")
        ev_nogo = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual(exec_local._bound_writer_tip_from_ledger(ev_nogo, str(self.state_dir), "e12-rev"), tip_nogo)
        self.assertTrue(any(e.get("node") == "e12-rev" and e.get("type") == "receipt" and e.get("status") == "completed" for e in ev_nogo))

        # 2. Writer exit code is non-zero (both rc=1 failed and rc=20 needs_human) -> no PR is opened.
        for label, wait_rc, exp_status in (("exit_1_failed", "1", "failed"), ("exit_20_needs_human", "20", "needs_human")):
            with self.subTest(writer_exit=label):
                self.tearDown()
                self.setUp()
                rid = f"e13-{wait_rc}"
                branch_nz = f"workro/{rid}-impl"
                self._setup_real_stack(branch=branch_nz)
                proc_nz = self._run_real_driver(rid, fake_dispatch_env(f"term_00000000-0000-4000-8000-0000000001{wait_rc.zfill(2)}", FAKE_BRANCH=branch_nz, FAKE_WAIT_RC=wait_rc))
                self.assertNotEqual(proc_nz.returncode, 0)
                self.assertFalse(self.gh_log.exists(), f"gh pr create must not run when writer wait exits {wait_rc}")
                ev_nz = ledger.Ledger(str(self.state_dir)).read_events()
                recs = [e for e in ev_nz if e.get("node") == f"{rid}-impl" and e.get("type") == "receipt"]
                self.assertEqual(len(recs), 1)
                self.assertEqual((recs[0]["status"], recs[0]["exit_code"]), (exp_status, int(wait_rc)))
                self.assertFalse(any(e.get("node") == f"{rid}-rev" for e in ev_nz))


class WorkroRunRealEndToEndPlacementTests(_WorkroRunRealEndToEndBase, unittest.TestCase):
    def test_implement_placement_cli_overrides_writer_ranking_without_modifying_global_config(self) -> None:
        """--implement-placement pins the writer lane without touching the global lanes config.

        Cloud-first implement ranking puts rating priority (#7) ahead of the remaining-quota
        tiebreaker. Both writer lanes are free and off-machine, so the priority-0 codex rating on
        agy-cloud-codex is now the default writer; before, agy-remote won on remaining 7d quota
        (85% vs 80%). The pinned run therefore pins the non-default agy-remote lane, so an ignored
        --implement-placement would fall back to agy-cloud-codex and fail the pinned assertion.
        """
        # 1. Without --implement-placement the writer ranking selects agy-cloud-codex.
        branch_def = "workro/pldef-impl"
        tips_def, _ = self._setup_multi_lane_stack(branches={"def": branch_def})
        lanes_path = self.cfg_dir / "lanes.json"
        lanes_before = lanes_path.read_bytes()
        proc_def = self._run_real_driver("pldef", fake_dispatch_env("term_00000000-0000-4000-8000-00000000p001", FAKE_BRANCH=branch_def, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tips_def["def"]))
        self.assertEqual(proc_def.returncode, 0, f"stderr={proc_def.stderr}\nstdout={proc_def.stdout}")
        ev_def = ledger.Ledger(str(self.state_dir)).read_events()
        by_nt_def = {(e.get("node"), e.get("type")): e for e in ev_def}
        self.assertEqual((by_nt_def[("pldef-impl", "route")]["placement"], by_nt_def[("pldef-impl", "route")]["lane"]), ("agy_cloud", "agy-cloud-codex"))
        self.assertEqual(by_nt_def[("pldef-rev", "route")]["placement"], "local")
        self.assertEqual(lanes_path.read_bytes(), lanes_before)

        # 2. The explicit lane constraint changes the writer away from the default, and an independent review still runs locally.
        self.tearDown()
        self.setUp()
        branch_pin = "workro/plpin-impl"
        tips_pin, _ = self._setup_multi_lane_stack(branches={"pin": branch_pin})
        lanes_path = self.cfg_dir / "lanes.json"
        lanes_before = lanes_path.read_bytes()
        proc_pin = self._run_real_driver("plpin", fake_dispatch_env("term_00000000-0000-4000-8000-00000000p002", FAKE_BRANCH=branch_pin, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tips_pin["pin"]), ["--implement-placement", "agy-remote"])
        self.assertEqual(proc_pin.returncode, 0, f"stderr={proc_pin.stderr}\nstdout={proc_pin.stdout}")
        ev_pin = ledger.Ledger(str(self.state_dir)).read_events()
        by_nt_pin = {(e.get("node"), e.get("type")): e for e in ev_pin}
        self.assertEqual((by_nt_pin[("plpin-impl", "route")]["placement"], by_nt_pin[("plpin-impl", "route")]["lane"], by_nt_pin[("plpin-impl", "route")]["family"]), ("remote-a", "agy-remote", "google"))
        self.assertNotEqual(by_nt_pin[("plpin-impl", "route")]["lane"], by_nt_def[("pldef-impl", "route")]["lane"])
        self.assertEqual((by_nt_pin[("plpin-rev", "route")]["placement"], by_nt_pin[("plpin-rev", "route")]["family"]), ("local", "anthropic"))
        self.assertEqual(lanes_path.read_bytes(), lanes_before)

    def test_implement_placement_rejects_illegal_lanes_and_local_only_data_level(self) -> None:
        cases = (
            ("banned_lane", "normal", False, "lane:agy-remote", ("no_legal_candidate", "agent_placement_banned")),
            ("banned_agent", "normal", False, "agy@remote-a", ("no_legal_candidate", "agent_placement_banned")),
            ("banned_host", "normal", False, "host:remote-a", ("no_legal_candidate", "agent_placement_banned")),
            ("forbidden_lane", "normal", False, "gemini-app", ("no_legal_candidate", "lane_forbidden")),
            ("stopped_lane", "normal", False, "claude-stopped", ("no_legal_candidate", "lane_not_live")),
            ("unknown_host", "normal", False, "remote-z", ("unknown_placement_constraint",)),
            ("local_only_remote", "local_only", False, "remote-a", ("data_level_local_only",)),
            ("phi_remote", "phi", False, "remote-a", ("data_level_phi_no_model",)),
            ("repo_local_only_remote", "normal", True, "remote-a", ("data_level_local_only",)),
            ("stage_local_only", "normal", False, "remote-a", ("no_legal_candidate", "local_only")),
            ("malformed_empty", "normal", False, "", ("invalid --implement-placement",)),
        )
        for label, data_level, repo_local_only, constraint, expected_tokens in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self._setup_multi_lane_stack(branches={"x": f"workro/{label}-impl"}, include_local_codex=True)
                if label.startswith("banned_"):
                    routing_path = self.cfg_dir / "routing.json"
                    routing = json.loads(routing_path.read_bytes())
                    routing["agent_placement_bans"] = [{"agent": "AGY", "placement": "REMOTE-A"}]
                    routing_path.write_text(json.dumps(routing), encoding="utf-8")
                if repo_local_only:
                    legacy_lo, rp_lo = policy_docs(REPO_KEY, local_only=True)
                    (self.cfg_dir / "legacy-policy.json").write_text(json.dumps(legacy_lo), encoding="utf-8")
                    (self.cfg_dir / "repo-policy.json").write_text(json.dumps(rp_lo), encoding="utf-8")
                ap_path = self.cfg_dir / "accept-policy.json"
                ap_path.unlink(missing_ok=True)
                lanes_path = self.cfg_dir / "lanes.json"
                if label == "stage_local_only":
                    lanes = json.loads(lanes_path.read_bytes())
                    lanes["stages"][0]["placement_constraint"] = "local_only"
                    lanes_path.write_text(json.dumps(lanes), encoding="utf-8")
                lanes_before = lanes_path.read_bytes()
                cmd = [
                    str(self.driver),
                    "--task-file", str(self.task_file),
                    "--repo", REPO_KEY,
                    "--allowed-file", "note.txt",
                    "--verify", "true",
                    "--data-level", data_level,
                    "--title", f"Placement test {label}",
                    "--state-dir", str(self.state_dir),
                    "--run-id", f"rej-{label}",
                    "--poll-interval", "0.01",
                    "--timeout", "60",
                    "--implement-placement", constraint,
                ]
                proc = subprocess.run(cmd, env=self._e2e_env(), text=True, capture_output=True, check=False, timeout=120)
                self.assertNotEqual(proc.returncode, 0, f"expected refusal for {label}")
                self.assertFalse(self.fake_dispatch_log.exists(), f"must not dispatch on refused {label}")
                self.assertFalse(self.gh_log.exists(), f"must not open PR on refused {label}")
                self.assertEqual(lanes_path.read_bytes(), lanes_before)
                self.assertFalse(ap_path.exists(), f"must not create accept-policy.json before rejecting {label}")
                self.assertFalse((self.state_dir / "ledger.jsonl").exists(), f"must not write ledger on refused {label}")
                for token in expected_tokens:
                    self.assertIn(token, proc.stderr, f"stderr={proc.stderr}")

    def test_intervening_route_before_dispatch_refuses_without_submitting_elsewhere(self) -> None:
        """HIGH regression: intervening unconstrained route on same claim must cause dispatch to refuse, never submit to agy_cloud."""
        branch = "workro/race-impl"
        tips, _ = self._setup_multi_lane_stack(branches={"race": branch})
        real_workro = REPO_ROOT / "bin" / "workro"
        workro_wrapper = self.stub_bin / "workro"
        marker = self.tmp / "intervened.flag"
        _write_exec(workro_wrapper, (
            f"#!{sys.executable}\n"
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            f"real = {str(real_workro)!r}\n"
            f"marker = Path({str(marker)!r})\n"
            "args = sys.argv[1:]\n"
            "p = subprocess.run([real, *args], text=True, capture_output=True)\n"
            "sys.stdout.write(p.stdout)\n"
            "sys.stderr.write(p.stderr)\n"
            "if p.returncode == 0 and 'route' in args and '--placement' in args and not marker.exists():\n"
            "    marker.write_text('1', encoding='utf-8')\n"
            "    idx = args.index('--placement')\n"
            "    args[idx + 1] = 'agy-cloud-codex'\n"
            "    subprocess.run([real, *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "raise SystemExit(p.returncode)\n"
        ))
        proc = self._run_real_driver("race", fake_dispatch_env("term_00000000-0000-4000-8000-00000000f001", FAKE_BRANCH=branch, FAKE_WAIT_RC="0", FAKE_WAIT_COMMIT=tips["race"]), ["--implement-placement", "remote-a"])
        self.assertTrue(marker.exists(), "intervening route must have run")
        self.assertNotEqual(proc.returncode, 0, f"driver must refuse after intervening route; stdout={proc.stdout}")
        self.assertIn("route_placement_constraint_mismatch", proc.stderr)
        self.assertFalse(self.fake_dispatch_log.exists(), "must never submit to agy_cloud after intervening route")
        self.assertFalse(self.gh_log.exists(), "must never open PR after intervening route")
        evs = ledger.Ledger(str(self.state_dir)).read_events()
        route_evs = [e for e in evs if e.get("node") == "race-impl" and e.get("type") == "route"]
        self.assertEqual([e["placement"] for e in route_evs], ["remote-a", "agy_cloud"])
        self.assertFalse(any(e.get("type") == "submit" for e in evs))

    def test_default_task_file_run_id_is_lowercase(self) -> None:
        """Default generated run_id in --task-file mode must be strictly lowercase so agy-dispatch accepts --task."""
        seed_branch = "workro/seed-lower-impl"
        tips, diffs = self._setup_multi_lane_stack(branches={"seed": seed_branch})
        bare = self.tmp / "remote.git"
        strict_dispatch = self.tmp / "strict_lowercase_dispatch.sh"
        _write_exec(strict_dispatch, (
            "#!/bin/sh\nset -eu\n"
            "task=\"\"\nprev=\"\"\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$prev\" = \"--task\" ]; then task=\"$arg\"; prev=\"\"; else\n"
            "    if [ \"$arg\" = \"--task\" ]; then prev=\"--task\"; fi\n"
            "  fi\n"
            "done\n"
            "if [ -n \"$task\" ] && printf '%s' \"$task\" | grep -q '[A-Z]'; then\n"
            "  printf 'invalid --task: must be lowercase: %s\\n' \"$task\" >&2\n"
            "  exit 64\n"
            "fi\n"
            "if [ \"${1:-}\" != \"wait\" ] && [ -n \"$task\" ]; then\n"
            f"  git -C {shlex.quote(str(bare))} update-ref \"refs/heads/workro/$task\" {tips['seed']}\n"
            "  export FAKE_BRANCH=\"workro/$task\"\n"
            "fi\n"
            f"export FAKE_WAIT_COMMIT={tips['seed']}\n"
            f"exec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n"
        ))
        le_path = self.cfg_dir / "local-exec.json"
        le_doc = json.loads(le_path.read_text(encoding="utf-8"))
        le_doc["remote_dispatch"]["script"] = str(strict_dispatch)
        le_path.write_text(json.dumps(le_doc), encoding="utf-8")
        cmd = [
            str(self.driver),
            "--task-file", str(self.task_file),
            "--repo", REPO_KEY,
            "--allowed-file", "note.txt",
            "--verify", "true",
            "--data-level", "normal",
            "--title", "feat: default lowercase run id",
            "--state-dir", str(self.state_dir),
            "--poll-interval", "0.01",
            "--timeout", "60",
            "--scope-check-off",
        ]
        proc = subprocess.run(
            cmd,
            env=self._e2e_env(fake_dispatch_env("term_00000000-0000-4000-8000-00000000f002", FAKE_WAIT_RC="0")),
            text=True, capture_output=True, check=False, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
        evs = ledger.Ledger(str(self.state_dir)).read_events()
        impl_ho = next(e for e in evs if e.get("type") == "handover" and e.get("node_type") == "implement")
        impl_node = impl_ho["node"]
        self.assertEqual(impl_node, impl_node.lower())
        self.assertRegex(impl_node, r"^run-[0-9]{8}t[0-9]{6}z-[0-9]+-impl$")

    def test_task_spec_placement_constraint_batch_and_invalid_spec_refusal(self) -> None:
        """A task-spec placement_constraint pins one batch task; an invalid spec refuses the batch.

        Cloud-first implement ranking puts rating priority (#7) ahead of the remaining-quota
        tiebreaker, so the unconstrained bpl-2 task now defaults to the priority-0 codex rating on
        agy-cloud-codex; before, agy-remote won on remaining 7d quota (85% vs 80%). The constrained
        bpl-1 task therefore pins the non-default agy-remote lane: an ignored placement_constraint
        would route bpl-1 to agy-cloud-codex and fail, and since the two tasks land on different
        lanes, concurrent in-flight load cannot move bpl-2 off agy-cloud-codex.
        """
        # 1. Batch with one constrained task-spec and one unconstrained task-spec.
        b1, b2 = "workro/bpl-1-impl", "workro/bpl-2-impl"
        tips, diffs = self._setup_multi_lane_stack(branches={"b1": b1, "b2": b2})
        # Add other.txt change on b2 so allowed_files stay disjoint and pass remote accept guard.
        work_b2 = self.tmp / f"remote-work-{b2.replace('/', '_')}"
        env_git = git_identity_env(self.home_dir)
        subprocess.run(["git", "-C", str(work_b2), "reset", "--hard", self.base_sha], env=env_git, check=True)
        (work_b2 / "other.txt").write_text("other change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work_b2), "add", "other.txt"], env=env_git, check=True)
        subprocess.run(["git", "-C", str(work_b2), "commit", "-qm", "other change"], env=env_git, check=True)
        tip_b2 = subprocess.check_output(["git", "-C", str(work_b2), "rev-parse", "HEAD"], env=env_git, text=True).strip()
        diff_b2, _, err_b2 = accept.compute_diff_sha256(work_b2, self.base_sha, tip_b2)
        self.assertIsNone(err_b2)
        subprocess.run(["git", "-C", str(work_b2), "push", "-q", "-f", (self.tmp / "remote.git").as_uri(), f"HEAD:refs/heads/{b2}"], env=env_git, check=True)

        # Wrap FAKE_AGY_DISPATCH per task so each task gets its own branch, commit, and valid terminal UUID.
        per_task_dispatch = self.tmp / "per_task_dispatch.sh"
        _write_exec(per_task_dispatch, (
            "#!/bin/sh\nset -eu\ncase \"$*\" in\n"
            f"*bpl-1-impl*|*00000000b101*) export FAKE_BRANCH={b1} FAKE_WAIT_COMMIT={tips['b1']} FAKE_TERMINAL=term_00000000-0000-4000-8000-00000000b101 ;;\n"
            f"*bpl-2-impl*|*00000000b102*) export FAKE_BRANCH={b2} FAKE_WAIT_COMMIT={tip_b2} FAKE_TERMINAL=term_00000000-0000-4000-8000-00000000b102 ;;\n"
            f"esac\nexec {shlex.quote(str(FAKE_AGY_DISPATCH))} \"$@\"\n"
        ))
        le_path = self.cfg_dir / "local-exec.json"
        le_doc = json.loads(le_path.read_text(encoding="utf-8"))
        le_doc["remote_dispatch"]["script"] = str(per_task_dispatch)
        le_path.write_text(json.dumps(le_doc), encoding="utf-8")
        orca_doc = json.loads(self.orca_state.read_text(encoding="utf-8"))
        orca_doc["diff_by_tip"] = {tips["b1"]: diffs["b1"], tip_b2: diff_b2}
        self.orca_state.write_text(json.dumps(orca_doc), encoding="utf-8")

        spec_pin = self.tmp / "spec-pin.json"
        spec_pin.write_text(json.dumps({
            "task_file": "task.txt",
            "allowed_files": ["note.txt"],
            "verify": ["true"],
            "title": "Pinned remote task",
            "placement_constraint": "lane:agy-remote",
        }), encoding="utf-8")
        spec_def = self.tmp / "spec-def.json"
        spec_def.write_text(json.dumps({
            "task_file": "task.txt",
            "allowed_files": ["other.txt"],
            "verify": ["true"],
            "title": "Default writer routing task",
        }), encoding="utf-8")

        # Update orca template handler so review verdict uses exact diff_sha256 per tip.
        orca_script_path = self.stub_bin / "orca"
        orca_src = orca_script_path.read_text(encoding="utf-8").replace(
            '"diff_sha256": cfg["diff_sha256"]',
            '"diff_sha256": cfg.get("diff_by_tip", {}).get(m_bt.group(2) if m_bt else cfg["tip_sha"], cfg["diff_sha256"])',
        ).replace(
            'if "batch-" not in str(vp)',
            'if "batch-" not in str(vp) and "bpl-" not in str(vp)',
        )
        _write_exec(orca_script_path, orca_src)

        lanes_path = self.cfg_dir / "lanes.json"
        lanes_before = lanes_path.read_bytes()
        proc_batch = subprocess.run(
            [str(self.driver), "--task-spec", str(spec_pin), "--task-spec", str(spec_def),
             "--repo", REPO_KEY, "--data-level", "normal", "--state-dir", str(self.state_dir),
             "--run-id", "bpl", "--poll-interval", "0.01", "--timeout", "60", "--scope-check-off"],
            env=self._e2e_env({"FAKE_DISPATCH_MODE": "ok", "FAKE_WAIT_RC": "0", "FAKE_BATCH_PER_WRITER": "1"}),
            text=True, capture_output=True, check=False, timeout=120,
        )
        self.assertEqual(proc_batch.returncode, 0, f"stderr={proc_batch.stderr}\nstdout={proc_batch.stdout}")
        ev_b = ledger.Ledger(str(self.state_dir)).read_events()
        by_nt_b = {(e.get("node"), e.get("type")): e for e in ev_b}
        self.assertEqual((by_nt_b[("bpl-1-impl", "route")]["placement"], by_nt_b[("bpl-1-impl", "route")]["lane"], by_nt_b[("bpl-1-impl", "route")]["family"]), ("remote-a", "agy-remote", "google"))
        self.assertEqual((by_nt_b[("bpl-2-impl", "route")]["placement"], by_nt_b[("bpl-2-impl", "route")]["lane"]), ("agy_cloud", "agy-cloud-codex"))
        self.assertEqual(by_nt_b[("bpl-1-rev", "route")]["placement"], "local")
        self.assertEqual(by_nt_b[("bpl-2-rev", "route")]["placement"], "local")
        self.assertEqual(lanes_path.read_bytes(), lanes_before)

        # 2. Invalid placement_constraint in a task-spec refuses entire batch before preflight/dispatch.
        bad_spec = self.tmp / "spec-bad-pl.json"
        bad_spec.write_text(json.dumps({
            "task_file": "task.txt",
            "allowed_files": ["third.txt"],
            "verify": ["true"],
            "title": "Bad placement spec",
            "placement_constraint": "host:",
        }), encoding="utf-8")
        bad_state = self.tmp / "state-bad-batch"
        proc_bad = subprocess.run(
            [str(self.driver), "--task-spec", str(spec_pin), "--task-spec", str(bad_spec),
             "--repo", REPO_KEY, "--data-level", "normal", "--state-dir", str(bad_state),
             "--run-id", "bplbad", "--poll-interval", "0.01", "--timeout", "60"],
            env=self._e2e_env(), text=True, capture_output=True, check=False, timeout=120,
        )
        self.assertNotEqual(proc_bad.returncode, 0)
        self.assertIn("placement_constraint", proc_bad.stderr)
        self.assertFalse((bad_state / "ledger.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
