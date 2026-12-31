"""Shared helpers, templates, and base fixture classes for bin/workro-run tests.

No test_* methods and no runTest method, so unittest discovery ignores this
module.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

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
        env["WORKRO_EARLY_PR"] = "off"  # The fake gh of these fixtures has no gh api.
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
                "WORKRO_CONFIG_DIR": str(self.cfg_dir), "WORKRO_EARLY_PR": "off", **extra}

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


def _depends_on_resources(*producers):
    return {
        "shared_resources": [f"deploy_target:{producer}" for producer in producers],
        "depends_on": [
            {"id": producer, "evidence": {"kind": "resource", "ref": f"deploy_target:{producer}"}}
            for producer in producers
        ],
    }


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
        env["WORKRO_EARLY_PR"] = "off"  # The fake gh of these fixtures has no gh api.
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



class WorkroRunDriverHarness(_WorkroRunDriverBase, unittest.TestCase):
    """Instantiable driver harness without test_* methods."""


class WorkroRunRealEndToEndHarness(_WorkroRunRealEndToEndBase, unittest.TestCase):
    """Instantiable real-stack E2E harness without test_* methods."""
