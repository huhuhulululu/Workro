"""Ship reviewed child PRs in journal order, then deploy the last merge.

Two or more signed children share one hosted gate. run-directory batch.json fixes
those children before the first ship call and records the gate that covers them, so
a resumed run asks for the same batch.
"""

import json
from pathlib import Path

from .accept_core import _canonical_sha256, _normalize_git_sha
from .accept_policy import HIGH_RISK_REVIEW_ROLES, write_json
from .host_reservations import replay_activity
from .ledger import Ledger
from .plan_check import _spec_allowed_files

SHIP_STATE = "ship-state"
# target and remaining describe the latest ship call: its child, and every child still to merge at that point.
BATCH_KEYS = {"wave", "children", "gate_run", "tree", "split", "target", "remaining", "deploy"}
# Results that withdraw a member of a started batch. Any other result leaves the signature
# unread, and the run stops instead of shipping without that member.
DROPOUTS = ("awaiting_signature", "rejected", "invalid_signature", "head_moved", "pr_not_open")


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


def _child_spec(repo, state_dir, child):
    """Return (queued specification, refusal). The target's ship arguments carry the same fields."""
    child_state_dir = child.get("engine_state_dir") or state_dir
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
    if len(paths) < (len(HIGH_RISK_REVIEW_ROLES) if child["risk"] == "high" else 1):
        return None, "missing_verdict_file"
    return dict(pr=child["pr"], head=child["head"], base_sha=child["base_sha"], risk=child["risk"],
                engine_state_dir=child_state_dir, verdicts=paths, allowed_files=list(allowed)), None


def _ship_argv(repo, spec):
    argv = ["--repo", repo, "--pr", str(spec["pr"]), "--head", spec["head"], "--base-sha", spec["base_sha"],
            "--risk", spec["risk"], "--engine-state-dir", spec["engine_state_dir"]]
    for name in spec["allowed_files"]:
        argv.extend(["--allowed-file", name])
    for path in spec["verdicts"]:
        argv.extend(["--verdict", path])
    return argv


def _ship_refusal(output):
    lines = output.rstrip().splitlines()
    return f"ship_refused: {lines[-1]}" if lines else "ship_refused"


def _ship_record(run_dir, repo, head):
    """Read the journal ship keeps for this head. Ship itself refuses an unreadable one."""
    path = run_dir / SHIP_STATE / _canonical_sha256(repo.lower()) / f"ship-{head.lower()}.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        binding = record["binding"]
        if isinstance(binding["heads"], list) and isinstance(binding["tree"], str):
            return record
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def _load_batch(path, journal):
    """Return this wave's batch, None before one exists, or raise ValueError."""
    if not path.exists():
        return None
    batch = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(batch, dict) or set(batch) != BATCH_KEYS or not isinstance(batch["children"], list):
        raise ValueError
    if batch["wave"] != journal.get("wave", 1):
        return None  # The run directory outlives a wave. Every child of an earlier wave has merged.
    known = [dict(pr=child["pr"], head=child["head"]) for child in journal["children"]]
    if not batch["children"] or any(member not in known for member in batch["children"]):
        raise ValueError
    return batch


def run(run_dir: Path, journal: dict, *, deps) -> dict:
    repo, state_dir = journal["repo"], journal["state_dir"]
    merges = dict(journal["merges"])
    hosts = {answer["name"]: answer for answer in journal["hosts"]}
    fields = {"phase": "ship", "repo": repo}
    children, batch_path = journal["children"], run_dir / "batch.json"
    batch, landed, shipped = None, {}, []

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

    def point(child):
        fields.update(pr=child["pr"], head=child["head"], merge_commit=merges.get(str(child["pr"])))

    def is_member(child):
        return batch is not None and dict(pr=child["pr"], head=child["head"]) in batch["children"]

    def read(child):
        """Return merged, open or a refusal, and record a merge."""
        fields.update(pr=child["pr"], head=child["head"], merge_commit=None)
        info = deps.pull(repo, child["pr"])
        if (info.get("head") or {}).get("sha") != child["head"]:
            return "head_moved"
        if not info.get("merged"):
            return "pr_not_open" if info.get("state") == "closed" else "open"
        commit = _normalize_git_sha(info.get("merge_commit_sha"))
        if not commit:
            return "missing_merge"
        merges[str(child["pr"])] = fields["merge_commit"] = commit
        landed[child["pr"]] = info.get("merged_at") or ""
        return "merged"

    def examine(child):
        """Return merged, signed or the reason this child cannot ship now."""
        state = read(child)
        if state != "open":
            return state
        return (deps.request_signature(repo, child["pr"], child["head"], child["risk"]).get("state")
                or "signature_request_unverified")

    def ship(child, extra=()):
        """Ship one child. Return None once it has merged, whatever ship itself reported."""
        point(child)
        spec, reason = _child_spec(repo, state_dir, child)
        if reason:
            return reason
        rc, output = deps.ship([*_ship_argv(repo, spec), *extra])
        state = read(child)
        if state == "merged":
            shipped.append(child["pr"])
            return None
        return _ship_refusal(output) if rc and state != "missing_merge" else "missing_merge"

    def update_batch(**values):
        if any(batch[key] != value for key, value in values.items()):
            batch.update(values)
            write_json(batch_path, batch)

    def sync_gate(head):
        """Copy the gate of this head's ship journal into the batch. Return whether it has a usable one."""
        record = _ship_record(run_dir, repo, head)
        if record is None:
            return False
        if record.get("outcome") == "gate_failed":
            if len(record["binding"]["heads"]) > 1:
                update_batch(split=True, gate_run=None, tree=None)
            return False
        if type(record.get("run_id")) is not int or record["run_id"] <= 0:
            return False
        update_batch(gate_run=record["run_id"], tree=record["binding"]["tree"])
        return True

    def ship_batch(fresh):
        """Merge the members in wave order. Return a refusal, or None when every remaining member has merged."""
        members = [child for child in children if is_member(child)]
        dropped, red = set(), {}
        if batch["target"]:
            sync_gate(batch["target"])
        if not batch["gate_run"] and not batch["split"]:
            any(sync_gate(child["head"]) for child in members)
        refusal, sent = None, []
        while True:
            live = []
            for child in members:
                pr = child["pr"]
                if pr in landed or pr in dropped or pr in red:
                    continue
                state = "signed" if fresh else examine(child)
                if state == "signed":
                    live.append(child)
                elif state in DROPOUTS:
                    dropped.add(pr)
                elif state != "merged":
                    return refusal or state
            fresh = False
            if refusal and all(child in live for child in sent):
                point(sent[0])
                return refusal
            if not live:
                break
            child, rest = live[0], live[1:]
            extra = ["--state-dir", str(run_dir / SHIP_STATE)]
            if batch["split"]:
                queue = []
            else:
                queue, record = rest, _ship_record(run_dir, repo, child["head"])
                if record and record.get("outcome") != "gate_failed":
                    # A recorded attempt keeps its heads. A member that returned after it gets a later gate.
                    queue = [item for item in rest if item["head"].lower() in record["binding"]["heads"]]
                for item in queue:
                    spec, reason = _child_spec(repo, state_dir, item)
                    if reason:
                        point(item)
                        return reason
                    path = run_dir / f"queued-{item['pr']}.json"
                    write_json(path, spec)
                    extra.extend(["--queued", str(path)])
                if batch["gate_run"]:
                    extra.extend(["--gate-run", str(batch["gate_run"])])
            update_batch(target=child["head"], remaining=[item["pr"] for item in (child, *rest)])
            was_split = batch["split"]
            refusal, sent = ship(child, extra), [child, *queue]
            sync_gate(child["head"])
            if refusal and batch["split"] and not was_split:
                refusal = None  # The shared gate is red. Give each member its own.
            elif refusal and not queue and refusal.endswith("gate_failed"):
                red[child["pr"]], refusal = refusal, None
        for child in members:
            if child["pr"] in red:
                point(child)
                return red[child["pr"]]
        # A member that dropped out once nothing else was left to ship ends the batch short of its gate.
        if dropped and (dropped.intersection(batch["remaining"] or dropped)
                        or not any(child["pr"] in landed for child in members)):
            return "no_remaining_heads"
        return None

    def unproven(child):
        """Return why main after this last merge is not the tree of the batch's green gate."""
        record = _ship_record(run_dir, repo, child["head"])
        if (record is None or record.get("run_id") != batch["gate_run"] or record["binding"]["tree"] != batch["tree"]
                or record["binding"].get("squash_tree") != batch["tree"]):
            return "batch_tree_mismatch"
        if record.get("phase") != "complete":
            # Ship was interrupted after the merge. It verifies the squash and does not merge again.
            spec, reason = _child_spec(repo, state_dir, child)
            if reason:
                return reason
            rc, output = deps.ship([*_ship_argv(repo, spec), "--state-dir", str(run_dir / SHIP_STATE)])
            record = _ship_record(run_dir, repo, child["head"])
            if rc or record is None or record.get("phase") != "complete":
                return _ship_refusal(output) if rc else "batch_tree_mismatch"
        return None

    try:
        batch = _load_batch(batch_path, journal)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return finish("refused", "invalid_batch")
    if batch is not None and batch["deploy"]:
        # The deployment was already decided. Nothing may ship after it.
        for child in children:
            read(child)
    else:
        if batch is not None:
            refusal = ship_batch(False)
            if refusal:
                return finish("refused", refusal)
        signed, waiting, blocked = [], None, None
        for child in children:
            if is_member(child):
                continue
            state = examine(child)
            if state == "signed":
                signed.append(child)
            elif state == "awaiting_signature":
                waiting = waiting or child
            elif state != "merged" and blocked is None:
                blocked = (child, state)
            if blocked and len(signed) != 1:
                break  # A lone signed child before the refusal still ships. Otherwise nothing does.
        if blocked and len(signed) != 1:
            point(blocked[0])
            return finish("refused", blocked[1])
        if batch is None and len(signed) > 1:
            batch = dict(wave=journal.get("wave", 1), children=[dict(pr=c["pr"], head=c["head"]) for c in signed],
                         gate_run=None, tree=None, split=False, target=None, remaining=[], deploy=None)
            write_json(batch_path, batch)
            signed = []
            refusal = ship_batch(True)
            if refusal:
                return finish("refused", refusal)
        for child in signed:
            refusal = ship(child)
            if refusal:
                return finish("refused", refusal)
        if blocked:
            point(blocked[0])
            return finish("refused", blocked[1])
        if waiting:
            point(waiting)
            return finish("waiting", "awaiting_signature", deps.resume_command())

    if journal.get("deferred"):
        return finish("done", "wave_merged")
    if not landed:
        return finish("done", "ok")

    def merge_order(item):
        # A child signed late can merge after its successors. Main ends at the newest merge.
        index, child = item
        pr = child["pr"]
        return shipped.index(pr) if pr in shipped else -1, landed[pr], is_member(child), index

    _, last = max(((i, c) for i, c in enumerate(children) if c["pr"] in landed), key=merge_order)
    commit = merges[str(last["pr"])]
    if batch is not None:
        if batch["deploy"]:
            commit = batch["deploy"]
        else:
            refusal = unproven(last) if is_member(last) else None
            if refusal:
                point(last)
                return finish("refused", refusal)
            update_batch(deploy=commit)
    point(last)
    reason = _deploy(run_dir, repo, commit, deps, hosts)
    if reason == "stops_at_merge":
        return finish("waiting", "deploy_by_hand", deps.deploy_command(commit))
    return finish("done" if reason == "ok" else "refused", reason)
