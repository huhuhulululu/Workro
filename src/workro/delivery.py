"""Zero-trust acceptance and PR delivery wiring (Package 3) over workro.accept."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import accept, dispatch as workro_dispatch, exec_local
from .ledger import Ledger
from .policy import ConfigFileError, load_repo_policy, read_config_object, resolve_config_dir

_PASSING_CHECK_STATUSES = frozenset({"passed", "ok", "accepted", "completed"})
_UNRECORDED = "未记录"


def _repo_path_from_trusted_config(repo: Optional[str]) -> Optional[str]:
    if not repo:
        return None
    try:
        return exec_local.load_local_exec_config().repos.get(repo)
    except exec_local.ExecLocalError:
        return None


def _first_canonical_str(*values: Any) -> Optional[str]:
    return next((v for v in values if exec_local._is_canonical_str(v)), None)


def _routing_metadata(*sources: Optional[Mapping[str, Any]]) -> Optional[Dict[str, str]]:
    out: Dict[str, str] = {}
    for src in sources:
        if isinstance(src, Mapping):
            for key in ("placement", "agent", "model", "effort", "account", "family"):
                if key not in out and exec_local._is_canonical_str(src.get(key)):
                    out[key] = src[key]
    return out or None


def _discover_accepted_review_nodes(
    events: Sequence[Mapping[str, Any]],
    scheduler: Any,
    node_id: str,
    repo: Optional[str],
    base_sha: str,
    *,
    tip_sha: Optional[str] = None,
) -> Optional[List[str]]:
    norm_base = accept._normalize_git_sha(base_sha)
    norm_tip = accept._normalize_git_sha(tip_sha) if tip_sha is not None else None
    candidates: List[str] = []
    for rev_id, n in scheduler.nodes.items():
        if n.get("type") == "review" and (n.get("review_of") == node_id or node_id in (n.get("hard_deps") or ())):
            if rev_id not in candidates:
                candidates.append(rev_id)
    for ev in events:
        if ev.get("type") == "graph_accepted" and ev.get("writer_node_id") == node_id:
            rev_id = ev.get("node")
            if isinstance(rev_id, str) and rev_id and rev_id not in candidates:
                candidates.append(rev_id)
    accepted: List[str] = []
    for rev_id in candidates:
        latest = next(
            (ev for ev in reversed(events)
             if ev.get("type") in ("accept", "reject") and ev.get("node_type") == "review"
             and ev.get("node") == rev_id and ev.get("repo") == repo
             and accept._normalize_git_sha(ev.get("commit")) == norm_base),
            None,
        )
        if (
            latest is not None
            and latest.get("type") == "accept"
            and (norm_tip is None or accept._normalize_git_sha(latest.get("sha")) == norm_tip)
        ):
            accepted.append(rev_id)
    return accepted or None


def read_body_text(path: str) -> str:
    """Read a regular non-symlink UTF-8 PR body file while keeping exact newlines."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError("file unreadable or symlink rejected") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    if b"\x00" in raw:
        raise ValueError("null byte in file")
    return raw.decode("utf-8")


def given_pr_body(body: Optional[str], body_file: Optional[str]) -> Optional[str]:
    """The whole PR body given on the command line (the file wins), or None to generate one."""
    text = read_body_text(body_file) if body_file is not None else body
    if text is not None and not text.strip():
        raise ValueError("PR body is empty")
    return text


def _recorded_identity(events: Sequence[Mapping[str, Any]], node_id: str, attempt: Optional[int] = None) -> str:
    """``family/model`` of one node attempt (default: the latest submitted), from its receipt, then its submit.

    Rows without an attempt belong to the attempt the preceding claim or submit opened. Route rows are only the
    route wish, so they are never read.
    """
    submits: Dict[int, Mapping[str, Any]] = {}
    receipts: Dict[int, Mapping[str, Any]] = {}
    current = latest = 1
    for ev in events:
        kind = ev.get("type")
        if ev.get("node") != node_id or kind not in ("claim", "submit", "receipt"):
            continue
        ev_attempt = ev.get("attempt", current)
        if kind != "receipt":
            current = ev_attempt
        if kind == "submit" and ev.get("status") == "submitted":
            latest = ev_attempt
            submits[ev_attempt] = ev
            receipts.pop(ev_attempt, None)
        elif kind == "receipt" and ev.get("status") == "completed":
            receipts[ev_attempt] = ev
    wanted = latest if attempt is None else attempt
    receipt, submit = receipts.get(wanted, {}), submits.get(wanted, {})
    return "/".join(_first_canonical_str(receipt.get(key), submit.get(key)) or _UNRECORDED for key in ("family", "model"))


def build_pr_body(
    ledger: Ledger, events: Sequence[Mapping[str, Any]], *, node_id: str, attempt: int, title: str, repo: str,
    base_branch: str, base_sha: str, branch: str, tip_sha: str,
    reviews: Sequence[Tuple[str, Optional[int], str, str]],
) -> str:
    """Generated PR body shared by the local and remote opens.

    ``reviews`` holds (review node, attempt or None for its latest, verdict, diff sha256) per counted review.
    """
    scheduler, _ = accept._review_scheduler(ledger, events)
    nodes = scheduler.nodes if scheduler else {}
    order = accept.HIGH_RISK_REVIEW_ROLES
    wrote: Dict[str, List[str]] = {}
    for number in range(1, attempt):
        if any(ev.get("type") == "receipt" and ev.get("status") == "completed" and ev.get("node") == node_id
               and ev.get("attempt") == number for ev in events):
            wrote.setdefault(_recorded_identity(events, node_id, number).partition("/")[0], []).append(str(number))
    wrote.pop(_UNRECORDED, None)
    rows = []
    families = {}
    for review_id, review_attempt, verdict, diff_sha256 in reviews:
        role = _first_canonical_str(nodes.get(review_id, {}).get("review_role")) or _UNRECORDED
        identity = _recorded_identity(events, review_id, review_attempt)
        family = families[role] = identity.partition("/")[0]
        rows.append((role, f"审查：{role} {identity} {verdict} {diff_sha256}", family))
    rows.sort(key=lambda row: order.index(row[0]) if row[0] in order else len(order))
    lines = [line for _, line, _ in rows]
    lines.extend(f"注意：{role} 审查由写过第 {'、'.join(wrote[family])} 轮的 {family} 家族担任。" for role, _, family in rows if family in wrote)
    blind = {families.get(role, _UNRECORDED) for role in ("blind_primary", "blind_secondary")}
    security = families.get("security")
    if len(blind) == 2 and _UNRECORDED not in blind and security in blind:
        lines.append(f"安全审查与一位盲审共用 {security} 家族，两位盲审来自不同家族。")
    return "\n".join((
        f"变更：{title}", f"仓库：{repo}", f"基线：{base_branch} {base_sha}", f"分支：{branch}", f"提交：{tip_sha}",
        f"作者：{_recorded_identity(events, node_id, attempt)}", *lines,
    ))


def remote_pr_body(
    ledger: Ledger, node_id: str, reviews: Sequence[Tuple[str, Mapping[str, str]]], *, repo: str, base_sha: str, tip_sha: str, **facts: str,
) -> str:
    """Generated body for a remote writer's PR; ``reviews`` are the driver's passing (review node, verdict) pairs."""
    events = ledger.read_events()
    accepted = accept.find_remote_accept(
        events, node=node_id, repo=repo, base_sha=accept._normalize_git_sha(base_sha), tip_sha=accept._normalize_git_sha(tip_sha),
    ) or {}
    return build_pr_body(
        ledger, events, node_id=node_id, attempt=accepted.get("attempt", 0), repo=repo, base_sha=base_sha, tip_sha=tip_sha,
        reviews=[(review, None, doc["verdict"], doc["diff_sha256"]) for review, doc in reviews], **facts,
    )


def _counted_local_reviews(
    ledger: Ledger, events: Sequence[Mapping[str, Any]], scheduler: Any, accept_ev: Mapping[str, Any], *, high_risk: bool,
) -> List[Tuple[str, Optional[int], str, str]]:
    """The passing reviews behind a local writer accept: every role for high risk, otherwise the latest one."""
    before = events[:next(i for i, ev in enumerate(events) if ev is accept_ev)]
    repo, base, tip = accept_ev["repo"], accept._normalize_git_sha(accept_ev.get("commit")), accept._normalize_git_sha(accept_ev["sha"])
    decisions: Dict[str, Mapping[str, Any]] = {}
    for ev in before:
        if (ev.get("type") in ("accept", "reject") and ev.get("node_type") == "review" and ev.get("repo") == repo
                and accept._normalize_git_sha(ev.get("commit")) == base):
            decisions.pop(ev.get("node"), None)
            decisions[ev.get("node")] = ev
    counted = {
        review: ev for review, ev in decisions.items()
        if ev["type"] == "accept" and accept._normalize_git_sha(ev.get("sha")) == tip and ev.get("diff_sha256") == accept_ev["diff_sha256"]
    }
    # A review named with --review-node may be outside the plan, so an unlinked one counts only when none is linked.
    linked = _discover_accepted_review_nodes(before, scheduler, accept_ev["node"], repo, base, tip_sha=tip) if base else None
    chosen = [review for review in counted if review in (linked or ())] or list(counted)
    rows = []
    for review in chosen if high_risk else chosen[-1:]:
        ev = counted[review]
        record, _, _ = accept._load_accepted_review_record(ledger, review)
        bound = record is not None and ev.get("sample_ref") == f"verdict:{record['verdict_sha256']}"
        rows.append((review, ev.get("attempt"), record["verdict"]["verdict"] if bound else _UNRECORDED, ev["diff_sha256"]))
    return rows


def _recorded_worktree_from_submit(ev: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not isinstance(ev, Mapping):
        return None
    ws = ev.get("worktree_path")
    if exec_local._is_canonical_str(ws) and os.path.isabs(ws) and not os.path.islink(ws) and os.path.isdir(ws):
        return ws
    return None


def _writer_worktree_for_review(
    events: Sequence[Mapping[str, Any]],
    node_id: str,
    node: Mapping[str, Any],
) -> Optional[str]:
    writer_id = exec_local.resolve_writer_node_id(events, node_id, node=node)
    if writer_id is None:
        return None
    for ev in reversed(events):
        if (
            ev.get("type") == "submit"
            and ev.get("node") == writer_id
            and (ev.get("node_type") == "implement" or ev.get("placement") == exec_local.LANE_IMPLEMENT)
            and exec_local._is_canonical_str(ev.get("graph"))
            and exec_local._is_strict_int(ev.get("attempt"))
            and ev["attempt"] >= 1
        ):
            return _recorded_worktree_from_submit(ev)
    return None


def _load_trusted_policies(*, include_repo_policy: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
    cfg_dir = resolve_config_dir()
    accept_pol: Optional[Dict[str, Any]] = None
    try:
        accept_pol = read_config_object(cfg_dir / "accept-policy.json")
    except ConfigFileError as exc:
        if exc.kind != "missing":
            return None, None, "invalid_repo_policy"
    repo_pol: Optional[Dict[str, Any]] = None
    if include_repo_policy and os.path.lexists(cfg_dir / "repo-policy.json"):
        repo_pol = load_repo_policy(config_dir=cfg_dir)
        if repo_pol is None:
            return None, None, "invalid_repo_policy"
    return accept_pol, repo_pol, None


def _find_bound_accept(events: Sequence[Mapping[str, Any]], node_id: str, state: Mapping[str, Any]) -> Tuple[Optional[Mapping[str, Any]], Optional[str]]:
    claim_idx = workro_dispatch.latest_scheduler_claim_index(events, node_id)
    latest_idx, latest = -1, None
    for idx, ev in enumerate(events):
        if ev.get("node") == node_id and ev.get("type") in ("accept", "reject") and ev.get("node_type") != "review":
            latest_idx, latest = idx, ev
    if latest is None or latest.get("type") != "accept":
        return None, "missing_accept"
    if state["fence"] < 1 or claim_idx < 0 or latest.get("fence") != state["fence"] or latest_idx <= claim_idx:
        return None, "stale_accept_fence"
    if state["attempt"] >= 1 and latest.get("attempt") != state["attempt"]:
        return None, "stale_accept_attempt"
    if any(ev.get("type") == "release" and ev.get("node") == node_id for ev in events[latest_idx + 1:]):
        return None, "requeued_after_accept"
    if not all(exec_local._is_canonical_str(latest.get(k)) for k in ("repo", "sha", "diff_sha256")):
        return None, "invalid_accept_event"
    if any(ev.get("type") == "pr_opened" and ev.get("node") == node_id and ev.get("sha") == latest["sha"] for ev in events):
        return None, "pr_already_opened"
    return latest, None


def _collect_required_checks(
    *, explicit_checks: Optional[Sequence[str]], node: Mapping[str, Any],
    accept_policy: Optional[Mapping[str, Any]], repo_policy: Optional[Mapping[str, Any]], repo: str,
) -> List[str]:
    ordered: List[str] = []

    def _add(items: Any) -> None:
        if isinstance(items, (list, tuple)):
            for item in items:
                if exec_local._is_canonical_str(item) and item not in ordered:
                    ordered.append(item)

    _add(explicit_checks)
    _add(node.get("required_checks"))
    for pol in (accept_policy, repo_policy):
        if not isinstance(pol, Mapping):
            continue
        sub = pol["repos"].get(repo) if isinstance(pol.get("repos"), Mapping) else None
        entry = sub if isinstance(sub, Mapping) else pol
        _add(entry.get("required_checks"))
        if entry.get("require_visual") is True and "visual" not in ordered:
            ordered.append("visual")
    return ordered


def _missing_required_checks(
    events: Sequence[Mapping[str, Any]], *, node_id: str, tip_sha: str, accept_ev: Mapping[str, Any], required_checks: Sequence[str]
) -> List[str]:
    missing: List[str] = []
    if not exec_local._is_strict_int(accept_ev.get("exit_code")) or accept_ev["exit_code"] != 0:
        missing.append("verify_commands")
    for chk in required_checks:
        latest = next(
            (ev for ev in reversed(events)
             if ev.get("type") == "product_check" and ev.get("node") == node_id and ev.get("sha") == tip_sha
             and (ev.get("sample_ref") == f"check:{chk}" or ev.get("feature") == chk)),
            None,
        )
        if latest is None:
            missing.append(chk)
            continue
        st, rc = latest.get("status"), latest.get("exit_code")
        if not (isinstance(st, str) and st.strip().lower() in _PASSING_CHECK_STATUSES and (rc is None or (exec_local._is_strict_int(rc) and rc == 0))):
            missing.append(chk)
    return missing


def _missing_dependency_merges(events: Sequence[Mapping[str, Any]], *, node: Mapping[str, Any], repo: str) -> List[str]:
    """Require a merge receipt bound to each hard_dep's latest delivered head SHA."""
    missing: List[str] = []
    for dep_id in node.get("hard_deps") or ():
        if not exec_local._is_canonical_str(dep_id):
            continue
        deliv_idx, expected_sha = -1, None
        for idx, ev in enumerate(events):
            if ev.get("node") == dep_id and ev.get("repo") == repo and (
                ev.get("type") == "pr_opened" or (ev.get("type") == "accept" and ev.get("node_type") != "review")
            ):
                sha = accept._normalize_git_sha(ev.get("sha"))
                if sha is not None:
                    deliv_idx, expected_sha = idx, sha
        if expected_sha is None:
            missing.append(dep_id)
            continue
        latest_merge = next((ev for ev in reversed(events[deliv_idx + 1:]) if ev.get("type") == "merge" and ev.get("node") == dep_id), None)
        if (
            latest_merge is None
            or latest_merge.get("repo") != repo
            or latest_merge.get("status") != "merged"
            or not exec_local._is_strict_int(latest_merge.get("exit_code"))
            or latest_merge["exit_code"] != 0
            or accept._normalize_git_sha(latest_merge.get("sha")) != expected_sha
        ):
            missing.append(dep_id)
    return missing


def accept_node(
    *,
    ledger: Ledger,
    node_id: str,
    find_node_context: Callable[[Sequence[Mapping[str, Any]], Ledger, str], Tuple[Any, Any, Any]],
    worktree: Optional[str] = None,
    main_repo: Optional[str] = None,
    base_sha: Optional[str] = None,
    expected_tip: Optional[str] = None,
    review_nodes: Optional[Sequence[str]] = None,
    verdict_file: Optional[str] = None,
    runner: Optional[Callable[..., Any]] = None,
    now: Optional[float] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Validate receipt preconditions and run zero-trust acceptance via workro.accept."""
    with ledger.exclusive_lock():
        ctx, err = workro_dispatch.load_node_state(ledger, node_id, find_node_context)
        if err or ctx is None:
            return 1, {"accepted": False, "reason": err or "unknown_node"}
        events, handover, node, scheduler, state, task_id = (
            ctx["events"], ctx["handover"], ctx["node"], ctx["scheduler"], ctx["state"], ctx["task_id"]
        )
        if node.get("type") not in ("implement", "review"):
            return 1, {"accepted": False, "reason": "unsupported_accept_node_type"}
        claim_idx = workro_dispatch.latest_scheduler_claim_index(events, node_id, state["fence"]) if (state["fence"] >= 1 and state["attempt"] >= 1) else -1
        if claim_idx < 0:
            return 1, {"accepted": False, "reason": "missing_receipt"}
        sub_ev, receipt_ev, sub_err = workro_dispatch.find_bound_submit_and_receipt(
            events, node_id, task_id, state["attempt"], state["fence"], claim_idx
        )
        if sub_err:
            return 1, {"accepted": False, "reason": sub_err}
        if sub_ev is None:
            return 1, {"accepted": False, "reason": "missing_submit"}
        if receipt_ev is None:
            return 1, {"accepted": False, "reason": "missing_receipt"}
        if receipt_ev.get("status") != "completed" or receipt_ev.get("exit_code") != 0:
            return 1, {"accepted": False, "reason": "receipt_failed"}

        ridx, route_ev = workro_dispatch.latest_route_event(events, node_id)
        if route_ev is None or route_ev.get("fence") != state["fence"] or ridx <= claim_idx:
            route_ev = None
        repo = receipt_ev.get("repo") or node.get("repo") or handover.get("repo")
        if not accept._is_valid_repo_name(repo):
            return 1, {"accepted": False, "reason": "invalid_repo"}
        resolved_base = base_sha if base_sha is not None else (receipt_ev.get("sha") or node.get("base_sha"))
        if not resolved_base:
            return 1, {"accepted": False, "reason": "missing_base_sha"}
        if accept._normalize_git_sha(resolved_base) is None:
            return 1, {"accepted": False, "reason": "invalid_base_sha"}
        if expected_tip is not None and accept._normalize_git_sha(expected_tip) is None:
            return 1, {"accepted": False, "reason": "invalid_expected_tip"}
        if worktree is not None and (not exec_local._is_canonical_str(worktree) or not os.path.isdir(worktree)):
            return 1, {"accepted": False, "reason": "invalid_worktree"}
        if main_repo is not None and (not exec_local._is_canonical_str(main_repo) or not os.path.isdir(main_repo)):
            return 1, {"accepted": False, "reason": "invalid_main_repo"}
        risk_val = node.get("risk") or handover.get("risk") or "normal"
        if risk_val not in accept.VALID_RISK_LEVELS:
            return 1, {"accepted": False, "reason": "invalid_risk"}
        readonly, attempt_num = node["type"] == "review", receipt_ev["attempt"]
        resolved_verdict_file: Optional[str] = None
        audit_capture: Optional[Dict[str, Any]] = None
        if readonly:
            if review_nodes is not None:
                return 1, {"accepted": False, "reason": "invalid_review_node"}
            if verdict_file is None:
                raw_report_path = receipt_ev.get("report_path")
                if exec_local._is_canonical_str(raw_report_path):
                    candidate_verdict = os.path.join(ledger.state_dir, raw_report_path)
                    vf_norm, _vf_ext, vf_reason, _vf_detail = accept._validate_verdict_path(
                        candidate_verdict, state_dir=ledger.state_dir
                    )
                    if vf_reason is not None or vf_norm is None:
                        return 1, {"accepted": False, "reason": "invalid_verdict_file"}
                    resolved_verdict_file = vf_norm
                else:
                    resolved_verdict_file = exec_local.verdict_path_for(ledger.state_dir, task_id, node_id, attempt_num)
            else:
                vf_norm, _vf_ext, vf_reason, _vf_detail = accept._validate_verdict_path(
                    verdict_file, state_dir=ledger.state_dir
                )
                if vf_reason is not None or vf_norm is None:
                    return 1, {"accepted": False, "reason": "invalid_verdict_file"}
                resolved_verdict_file = vf_norm
            session_id = _first_canonical_str(sub_ev.get("sample_ref"), receipt_ev.get("sample_ref")) or f"{node_id}-attempt-{attempt_num}"
            req_model = _first_canonical_str(route_ev.get("model") if route_ev is not None else None, sub_ev.get("model"), receipt_ev.get("model"))
            served_model = _first_canonical_str(receipt_ev.get("model"), req_model)
            audit_capture = {"session": session_id, "requested_model": req_model, "served_model": served_model}
        else:
            if verdict_file is not None:
                return 1, {"accepted": False, "reason": "invalid_verdict_file"}
            if review_nodes is not None and any(not exec_local._is_canonical_str(r) for r in review_nodes):
                return 1, {"accepted": False, "reason": "invalid_review_node"}
        configured_repo = _repo_path_from_trusted_config(repo)
        recorded_ws = _recorded_worktree_from_submit(sub_ev)
        has_writer = readonly and exec_local.resolve_writer_node_id(events, node_id, node=node) is not None
        writer_ws = _writer_worktree_for_review(events, node_id, node) if has_writer else None
        expected_worktree = (writer_ws if has_writer else recorded_ws) if readonly else recorded_ws
        worker_path = worktree if worktree else expected_worktree
        if not worker_path:
            return 1, {"accepted": False, "reason": "missing_worktree"}
        is_linked = accept._is_linked_worktree_dot_git(worker_path)
        recorded_tip = accept._normalize_git_sha(sub_ev.get("commit") if readonly else receipt_ev.get("commit"))
        if is_linked:
            if main_repo is not None:
                main_repo_path: Optional[str] = (
                    main_repo
                    if (configured_repo is not None and os.path.realpath(main_repo) == os.path.realpath(configured_repo))
                    else None
                )
            else:
                main_repo_path = configured_repo
            if expected_tip is not None and recorded_tip is not None and accept._normalize_git_sha(expected_tip) != recorded_tip:
                return 1, {"accepted": False, "reason": "stale_tip"}
            eff_expected_tip = recorded_tip
        else:
            main_repo_path = main_repo if main_repo is not None else configured_repo
            eff_expected_tip = (
                expected_tip
                if expected_tip is not None
                else (recorded_tip if readonly else None)
            )
        accept_pol: Optional[Dict[str, Any]] = None
        if not readonly:
            accept_pol, _, pol_err = _load_trusted_policies()
            if pol_err is not None:
                return 1, {"accepted": False, "reason": pol_err}
            _, verify_err, _ = accept._extract_trusted_verify_commands(accept_pol or {}, expected_repo=repo)
            if verify_err is not None:
                return 1, {"accepted": False, "reason": verify_err}
        eff_reviews = list(review_nodes) if review_nodes is not None else None
        routing = _routing_metadata(receipt_ev, route_ev)
        writer_rules_digest = receipt_ev.get("rules_digest") or sub_ev.get("rules_digest")

    cmd_runner = workro_dispatch.adapt_command_runner(runner)
    if not readonly and eff_reviews is None:
        if is_linked:
            live_tip = eff_expected_tip
        else:
            wt_git, _w_err, _w_detail = accept.resolve_worktree_git_source(
                Path(worker_path), main_repo_path=main_repo_path, expected_worktree_path=expected_worktree
            )
            live_tip = wt_git.head_sha if wt_git is not None else None
        eff_reviews = _discover_accepted_review_nodes(
            events, scheduler, node_id, repo, resolved_base, tip_sha=live_tip
        )

    result = accept.accept_worker_result(
        ledger=ledger, worker_path=worker_path, repo=repo, base_sha=resolved_base,
        owned_files=list(node.get("owned_files") or []), node=node_id, repo_policy=accept_pol,
        review_nodes=eff_reviews, main_repo_path=main_repo_path,
        expected_worktree_path=expected_worktree, readonly=readonly,
        verdict_file=resolved_verdict_file, expected_tip=eff_expected_tip,
        risk=risk_val,
        graph=task_id, feature=receipt_ev.get("feature") or task_id, node_type=node["type"],
        attempt=attempt_num, fence=state["fence"], routing=routing,
        audit_capture=audit_capture,
        rules_digest=writer_rules_digest,
        runner=cmd_runner, now=now,
    )
    return (0 if result.ok else 1), {
        "accepted": result.ok, "ok": result.ok, "reason": result.reason, "detail": result.detail,
        "event_type": result.event_type,
        "intake": result.intake.to_dict() if result.intake is not None else None,
        "reviews": [r.to_dict() for r in result.reviews],
        "verify": result.verify.to_dict() if result.verify is not None else None,
        "rules_digest": result.rules_digest,
        "ledger_event": result.ledger_event,
    }


def _refuse_pr(reason: str, **extra: Any) -> Tuple[int, Dict[str, Any]]:
    return 1, {"opened": False, "ready": False, "ready_notice": None, "pr_url": None, "reason": reason, **extra}


def open_pr_for_node(
    *,
    ledger: Ledger,
    node_id: str,
    find_node_context: Callable[[Sequence[Mapping[str, Any]], Ledger, str], Tuple[Any, Any, Any]],
    worktree: Optional[str] = None,
    branch: Optional[str] = None,
    base_branch: str = "main",
    title: Optional[str] = None,
    body: Optional[str] = None,
    body_file: Optional[str] = None,
    remote: str = "origin",
    required_checks: Optional[Sequence[str]] = None,
    runner: Optional[Callable[..., Any]] = None,
    now: Optional[float] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Verify accept, required checks, dependency merges, and live HEAD before opening PR."""
    with ledger.exclusive_lock():
        ctx, err = workro_dispatch.load_node_state(ledger, node_id, find_node_context)
        if err or ctx is None:
            return _refuse_pr(err or "unknown_node")
        events, handover, node, state, task_id = ctx["events"], ctx["handover"], ctx["node"], ctx["state"], ctx["task_id"]
        if node.get("type") == "review":
            return _refuse_pr("review_node_cannot_open_pr")
        accept_ev, acc_err = _find_bound_accept(events, node_id, state)
        if acc_err or accept_ev is None:
            return _refuse_pr(acc_err or "missing_accept")
        repo, tip_sha, diff_sha256 = accept_ev["repo"], accept_ev["sha"], accept_ev["diff_sha256"]

        accept_pol, repo_pol, pol_err = _load_trusted_policies(include_repo_policy=True)
        if pol_err is not None:
            return _refuse_pr(pol_err)
        req_checks = _collect_required_checks(
            explicit_checks=required_checks, node=node, accept_policy=accept_pol, repo_policy=repo_pol, repo=repo
        )
        missing_checks = _missing_required_checks(
            events, node_id=node_id, tip_sha=tip_sha, accept_ev=accept_ev, required_checks=req_checks
        )
        if missing_checks:
            return _refuse_pr("missing_required_check", missing_checks=missing_checks)
        missing_deps = _missing_dependency_merges(events, node=node, repo=repo)
        if missing_deps:
            return _refuse_pr("missing_dependency_merge", missing_dependencies=missing_deps)

        attempt_num = accept_ev.get("attempt") or state["attempt"]
        risk = accept_ev.get("risk") or node.get("risk") or handover.get("risk")
        initial_fence, initial_attempt = state["fence"], state["attempt"]
        if worktree is not None and not exec_local._is_canonical_str(worktree):
            return _refuse_pr("invalid_worktree")
        claim_idx = workro_dispatch.latest_scheduler_claim_index(events, node_id)
        submit_for_pr = next(
            (ev for ev in reversed(events[claim_idx + 1:])
             if ev.get("type") == "submit" and ev.get("node") == node_id
             and ev.get("attempt") == attempt_num
             and (ev.get("fence") is None or ev.get("fence") == initial_fence)),
            None,
        )
        recorded_ws = _recorded_worktree_from_submit(submit_for_pr)
        repo_path = worktree if worktree else recorded_ws
        if not repo_path:
            return _refuse_pr("missing_worktree")
        try:
            exec_cfg = exec_local.load_local_exec_config()
        except exec_local.ExecLocalError as exc:
            return _refuse_pr(exc.code)
        configured_repo, push_url, push_credential = exec_cfg.repos.get(repo), exec_cfg.repo_push_urls.get(repo), exec_cfg.push_credential
        recorded_branch = next(
            (ev["branch"] for ev in reversed(events[claim_idx + 1:])
             if ev.get("node") == node_id and exec_local._is_canonical_str(ev.get("branch"))),
            None,
        )
        routing = _routing_metadata(accept_ev)

    eff_branch = branch if branch is not None else (recorded_branch or workro_dispatch.default_branch_for_node(node_id))
    if not accept._is_valid_branch_name(eff_branch):
        return _refuse_pr("invalid_branch")
    if eff_branch in accept.PROTECTED_DEFAULT_BRANCHES:
        return _refuse_pr("protected_branch_forbidden")
    if not accept._is_valid_branch_name(base_branch):
        return _refuse_pr("invalid_base_branch")
    if eff_branch == base_branch:
        return _refuse_pr("branch_equals_base")
    if not exec_local._is_canonical_str(remote) or remote.startswith("-"):
        return _refuse_pr("invalid_remote")
    if not push_url:
        return _refuse_pr("missing_push_url")
    if not accept._is_valid_push_url(push_url):
        return _refuse_pr("invalid_push_url")
    if push_credential is not None:
        roots = (repo_path, configured_repo) if configured_repo else (repo_path,)
        push_credential, cred_reason = accept.parse_push_credential(push_credential, forbidden_roots=roots, push_url=push_url)
        if cred_reason is not None or push_credential is None:
            return _refuse_pr(cred_reason or "invalid_push_credential")
    eff_title = title if title is not None else f"节点 {node_id}"
    if body_file is not None:
        try:
            eff_body = read_body_text(body_file)
        except (OSError, ValueError):
            return _refuse_pr("invalid_body_file")
        if not eff_body.strip():
            return _refuse_pr("empty_body_file")
    elif body is not None:
        eff_body = body
    else:
        eff_body = build_pr_body(
            ledger, events, node_id=node_id, attempt=attempt_num, title=eff_title, repo=repo,
            base_branch=base_branch, base_sha=accept_ev.get("commit") or _UNRECORDED, branch=eff_branch, tip_sha=tip_sha,
            reviews=_counted_local_reviews(ledger, events, ctx["scheduler"], accept_ev, high_risk=risk == "high"),
        )
    if not isinstance(eff_title, str) or not eff_title.strip() or not isinstance(eff_body, str) or not eff_body.strip():
        return _refuse_pr("invalid_pr_metadata")

    cmd_runner = workro_dispatch.adapt_command_runner(runner)
    clean_roots: List[str] = []

    def _prepare_clean_push_repo() -> Tuple[Optional[Path], Optional[str], Optional[str], Optional[str]]:
        wt, w_err, w_detail = accept.resolve_worktree_git_source(
            Path(repo_path), main_repo_path=configured_repo, expected_worktree_path=recorded_ws
        )
        if w_err is not None or wt is None:
            return None, w_err or "shared_git_dir", w_detail, None
        if not wt.is_linked:
            head_ok, live_head, h_err, h_detail = accept.verify_head_matches(repo_path, tip_sha, runner=cmd_runner)
            if not head_ok:
                return None, h_err or "head_changed_after_accept", h_detail, live_head
        c_dir, c_home, f_err, f_detail = accept._ensure_and_fetch_clean_repo(
            wt.source_repo,
            state_dir=ledger.state_dir,
            runner=cmd_runner,
            snapshot_roots=clean_roots,
            include_source_head=accept._source_head_is_resolvable(wt.source_repo),
        )
        if f_err is not None or c_dir is None:
            return None, ("shared_git_dir" if wt.is_linked else "git_error"), f_detail, None
        r_err, r_detail = accept._verify_tip_in_clean_repo(c_dir, tip_sha, clean_home=c_home, runner=cmd_runner)
        if r_err is not None:
            return None, ("shared_git_dir" if wt.is_linked else "head_changed_after_accept"), r_detail, None
        return c_dir, None, None, None

    clean_repo_dir, prep_err, prep_detail, prep_head = _prepare_clean_push_repo()
    if prep_err is not None or clean_repo_dir is None:
        extra = {"expected_tip": tip_sha, "actual_head": prep_head} if prep_head is not None else {}
        return _refuse_pr(prep_err or "shared_git_dir", detail=prep_detail, **extra)

    def _recheck_before_push() -> Optional[str]:
        cur, cur_err = workro_dispatch.load_node_state(ledger, node_id, find_node_context)
        if cur_err or cur is None:
            return cur_err or "unknown_node"
        cur_events, cur_node, cur_state = cur["events"], cur["node"], cur["state"]
        if cur_state["fence"] != initial_fence or cur_state["attempt"] != initial_attempt:
            return "stale_accept_fence"
        cur_accept, cur_acc_err = _find_bound_accept(cur_events, node_id, cur_state)
        if cur_acc_err or cur_accept is None:
            return cur_acc_err or "missing_accept"
        if cur_accept["sha"] != tip_sha or cur_accept["diff_sha256"] != diff_sha256:
            return "stale_accept_fence"
        if _missing_required_checks(cur_events, node_id=node_id, tip_sha=tip_sha, accept_ev=cur_accept, required_checks=req_checks):
            return "missing_required_check"
        if _missing_dependency_merges(cur_events, node=cur_node, repo=repo):
            return "missing_dependency_merge"
        _, re_err, _, _ = _prepare_clean_push_repo()
        return re_err

    result = accept.open_pr(
        clean_repo_dir, repo, eff_branch, base_branch, tip_sha, eff_title, eff_body,
        push_url=push_url, push_credential=push_credential, ledger=ledger, node=node_id, graph=task_id,
        risk=risk,
        diff_sha256=diff_sha256, routing=routing, verify_head=False,
        pre_push_check=_recheck_before_push, runner=cmd_runner, now=now,
    )
    ready_notice = (
        {"node": node_id, "repo": repo, "branch": result.branch, "base_branch": result.base_branch,
         "tip_sha": result.tip_sha, "pr_number": result.pr_number, "pr_url": result.pr_url}
        if result.ok else None
    )
    return (0 if result.ok else 1), {
        "opened": result.ok, "ok": result.ok, "ready": result.ok, "ready_notice": ready_notice,
        "pr_url": result.pr_url, "pr_number": result.pr_number, "branch": result.branch,
        "base_branch": result.base_branch, "tip_sha": result.tip_sha,
        "reason": result.reason, "detail": result.detail, "ledger_event": result.ledger_event,
    }
