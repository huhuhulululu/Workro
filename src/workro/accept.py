"""Zero-trust intake, trusted-store review binding, machine rerun, and PR opening (Plan §8.2, §8.4, §10).

Python 3.9 stdlib only. Reuses workro.ledger, workro.scheduler, workro.redclass,
and workro.readings without duplicating their logic or importing unmerged modules.
Every external command (git, gh, verify_commands, local audit entry) goes through one
injectable runner function so tests never touch the network, real remotes, or Orca.

Structural guarantees:
- Strict exact-key schemas per record (verdict, audit record, audit command, model identity,
  writer actual, gh pr view JSON) with zero field aliases, strict int/bool typing, and
  duplicate-key-rejecting JSON decoding; malformed inputs always yield structured reject
  results/events and never escape as unhandled exceptions.
- Trust comes solely from Workro's own state store (<ledger.state_dir>/evidence/) and ledger,
  never from self-declared fields in worker outputs or inline verdicts at implement accept."""

from __future__ import annotations

from .accept_core import *
from .accept_paths import *
from .accept_policy import *
from .accept_store import *
from .accept_fs import *
from .accept_scope import *
from .accept_remote import *
from .accept_decide import *


def _resolve_writer_attempt_fence(
    ledger: Ledger,
    *,
    node: str,
    repo: str,
    graph: Optional[str] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
) -> Tuple[Optional[int], Optional[int], Optional[int], Optional[int], Optional[str], Optional[str]]:
    """Resolve omitted writer (attempt, fence) from the ledger and compute lock key ids."""
    eff_attempt = attempt
    eff_fence = fence
    if eff_attempt is None or eff_fence is None:
        events, read_reason, read_detail = _safe_read_ledger_events(ledger)
        if read_reason is not None or events is None:
            return None, None, None, None, read_reason or "corrupt_ledger", read_detail
        for ev in reversed(events):
            etype = ev.get("type")
            if ev.get("node") != node:
                continue
            if etype == "claim":
                if ev.get("status") in ("heartbeat", "write_ahead") or ev.get("state") in ("heartbeat", "write_ahead"):
                    continue
            elif etype == "submit":
                if ev.get("status") not in (None, "submitted") or ev.get("state") not in (None, "submitted"):
                    continue
            elif etype != "receipt":
                continue
            if graph is not None and ev.get("graph") is not None and ev.get("graph") != graph:
                continue
            if ev.get("repo") is not None and ev.get("repo") != repo:
                continue
            if eff_attempt is not None and ev.get("attempt") is not None and ev.get("attempt") != eff_attempt:
                continue
            if eff_fence is not None and ev.get("fence") is not None and ev.get("fence") != eff_fence:
                continue
            ev_att = ev.get("attempt")
            ev_fence = ev.get("fence")
            if eff_attempt is None and _is_strict_int(ev_att) and ev_att >= 1:
                eff_attempt = ev_att
            if eff_fence is None and _is_strict_int(ev_fence) and ev_fence >= 1:
                eff_fence = ev_fence
            if eff_attempt is not None and eff_fence is not None:
                break
    lock_attempt = eff_attempt if eff_attempt is not None else 1
    lock_fence = eff_fence if eff_fence is not None else 1
    return eff_attempt, eff_fence, lock_attempt, lock_fence, None, None


def _existing_identical_writer_accept(
    events: Sequence[Mapping[str, Any]],
    accept_ev: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Return an existing latest writer accept if it matches accept_ev and has not been superseded."""
    node = accept_ev.get("node")
    latest_idx, latest = -1, None
    for idx, ev in enumerate(events):
        if ev.get("node") != node or ev.get("node_type") == "review":
            continue
        if ev.get("type") in ("accept", "reject"):
            latest_idx, latest = idx, ev
    if latest is None or latest.get("type") != "accept":
        return None
    for ev in events[latest_idx + 1:]:
        if ev.get("node") == node and ev.get("type") in ("claim", "submit", "release"):
            return None
    for key in (
        "node_type", "repo", "risk", "commit", "sha", "diff_sha256",
        "status", "exit_code", "family", "model", "rules_digest",
    ):
        if latest.get(key) != accept_ev.get(key):
            return None
    for key in ("attempt", "fence"):
        if accept_ev.get(key) is not None and latest.get(key) != accept_ev.get(key):
            return None
    return dict(latest)


def accept_worker_result(
    *,
    ledger: Ledger,
    worker_path: Union[str, Path],
    repo: str,
    base_sha: str,
    owned_files: Sequence[str],
    node: str,
    repo_policy: Optional[Mapping[str, Any]] = None,
    review_nodes: Optional[Sequence[str]] = None,
    expected_verdict_digests: Optional[Mapping[str, str]] = None,
    reviews: Optional[Sequence[Mapping[str, Any]]] = None,
    verdict: Optional[Mapping[str, Any]] = None,
    writer_family: Optional[str] = None,
    writer_actual: Optional[Mapping[str, Any]] = None,
    excluded_families: Optional[Sequence[str]] = None,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    readonly: bool = False,
    verdict_file: Optional[str] = None,
    expected_tip: Optional[str] = None,
    risk: str = "normal",
    graph: Optional[str] = None,
    feature: Optional[str] = None,
    node_type: Optional[str] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
    routing: Optional[Mapping[str, Any]] = None,
    worker_report: Optional[Mapping[str, Any]] = None,
    audit_capture: Optional[Mapping[str, Any]] = None,
    rules_digest: Optional[str] = None,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
) -> AcceptResult:
    """Gather immutable bound evidence from Workro's store + pinned snapshot, then make one fail-closed decision.

    - Read-only review nodes: require verdict_file (exact 5-key schema) + Workro-captured audit
      record in Workro's store; write accepted review (with full verdict_sha256) to store + ledger.
    - Write nodes: NEVER trust inline verdict/reviews; read already-accepted review verdicts and
      trusted audit records solely from Workro's own store via review_nodes, compare full verdict
      and audit digests against store + ledger, verify on a pinned detached snapshot, and re-read
      worktree HEAD under ledger lock right before appending 'accept'.
    """
    snapshot_roots: List[str] = []
    lock_stack = contextlib.ExitStack()
    try:
        del worker_report  # Never trust worker self-reports (Plan §8.2, W-13).

        if not isinstance(ledger, Ledger):
            return AcceptResult(ok=False, reason="invalid_ledger", detail="ledger must be a workro.ledger.Ledger instance")

        ts, now_err = _resolve_now_safe(now)
        if now_err is not None or ts is None:
            ev = _record_reject(ledger, reason="invalid_timestamp", timestamp=time.time())
            return AcceptResult(ok=False, reason="invalid_timestamp", detail=now_err, event_type="reject", ledger_event=ev)

        def _reject_early(reason: str, detail: Optional[str], **kw: Any) -> AcceptResult:
            ev = _record_reject(ledger, reason=reason, timestamp=ts, **kw)
            return AcceptResult(ok=False, reason=reason, detail=detail, event_type="reject", ledger_event=ev)

        eff_node_type = node_type if node_type is not None else ("review" if readonly else "implement")
        if not isinstance(eff_node_type, str) or eff_node_type not in VALID_NODE_TYPES:
            return _reject_early("invalid_node_type", f"invalid node_type: {eff_node_type!r}")
        if not _is_nonempty_str(node) or _has_control_chars(node):
            return _reject_early("invalid_node", "node id must be non-empty", repo=repo if _is_valid_repo_name(repo) else None)
        clean_node = node.strip()
        if not _is_valid_repo_name(repo):
            return _reject_early("invalid_repo", "repo must be canonical owner/name", node=clean_node, graph=graph)
        norm_repo = repo.strip()
        norm_base = _normalize_git_sha(base_sha)
        if norm_base is None:
            return _reject_early("invalid_base_sha", "base_sha must be a valid commit SHA", node=clean_node, graph=graph, repo=norm_repo)
        if not isinstance(risk, str) or risk not in VALID_RISK_LEVELS:
            return _reject_early("invalid_risk", f"invalid risk tier: {risk!r}", node=clean_node, graph=graph, repo=norm_repo)
        if attempt is not None and (not _is_strict_int(attempt) or attempt < 1):
            return _reject_early("invalid_attempt", "attempt must be strict int >= 1", node=clean_node, graph=graph, repo=norm_repo)
        if fence is not None and (not _is_strict_int(fence) or fence < 1):
            return _reject_early("invalid_fence", "fence must be strict int >= 1", node=clean_node, graph=graph, repo=norm_repo)

        eff_attempt = attempt
        eff_fence = fence
        if not readonly:
            eff_attempt, eff_fence, lock_attempt, lock_fence, af_reason, af_detail = _resolve_writer_attempt_fence(
                ledger,
                node=clean_node,
                repo=norm_repo,
                graph=graph,
                attempt=attempt,
                fence=fence,
            )
            if af_reason is not None or lock_attempt is None or lock_fence is None:
                return AcceptResult(ok=False, reason=af_reason or "corrupt_ledger", detail=af_detail)
            attempt_lock_cm, lock_err = _writer_attempt_lock(
                ledger.state_dir, norm_repo, clean_node, lock_attempt, lock_fence
            )
            if lock_err is not None or attempt_lock_cm is None:
                return AcceptResult(ok=False, reason=lock_err or "store_write_failed")
            try:
                lock_stack.enter_context(attempt_lock_cm)
            except OSError:
                return AcceptResult(ok=False, reason="store_write_failed")

        # Gate 1: Zero-trust worktree intake via pure-Python validation + engine-owned clean repo.
        intake, wt_git, clean_repo_dir, linked_snap_dir, linked_clean_home = _inspect_worktree_impl(
            worker_path,
            norm_base,
            owned_files,
            main_repo_path=main_repo_path,
            expected_worktree_path=expected_worktree_path,
            readonly=readonly,
            verdict_file=verdict_file,
            expected_tip=expected_tip,
            state_dir=ledger.state_dir,
            runner=runner,
            snapshot_roots=snapshot_roots,
        )

        def _reject(
            reason: str,
            detail: Optional[str],
            *,
            status: str = "rejected",
            exit_code: Optional[int] = None,
            family: Optional[str] = None,
            model: Optional[str] = None,
            rev_results: Tuple[ReviewEvidenceResult, ...] = (),
            verify_res: Optional[VerifyResult] = None,
            timed_out: Optional[bool] = None,
            command: Optional[str] = None,
            timeout_s: Optional[float] = None,
            elapsed_s: Optional[float] = None,
        ) -> AcceptResult:
            ev = _record_reject(
                ledger,
                reason=reason,
                timestamp=ts,
                node=clean_node,
                graph=graph,
                repo=norm_repo,
                node_type=eff_node_type,
                risk=risk,
                feature=feature,
                commit=norm_base,
                sha=intake.tip_sha,
                diff_sha256=intake.diff_sha256,
                exit_code=exit_code,
                status=status,
                attempt=eff_attempt,
                fence=eff_fence,
                family=family,
                model=model,
                routing=routing,
                timed_out=timed_out,
                command=command,
                timeout_s=timeout_s,
                elapsed_s=elapsed_s,
            )
            return AcceptResult(
                ok=False,
                reason=reason,
                detail=detail,
                event_type="reject",
                intake=intake,
                reviews=rev_results,
                verify=verify_res,
                ledger_event=ev,
            )

        if not intake.ok or intake.tip_sha is None or intake.diff_sha256 is None or wt_git is None or clean_repo_dir is None:
            return _reject(intake.reason or "intake_failed", intake.detail)

        pinned_tip = intake.tip_sha
        is_linked = wt_git.is_linked

        def _reverify_tip_before_ledger_write() -> Tuple[Optional[str], Optional[str]]:
            if is_linked:
                c_dir, c_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
                    wt_git.source_repo,
                    state_dir=ledger.state_dir,
                    runner=runner,
                    snapshot_roots=snapshot_roots,
                    include_source_head=_source_head_is_resolvable(wt_git.source_repo),
                )
                if f_err is not None or c_dir is None:
                    return "shared_git_dir", f_detail or "failed to re-fetch registered repo into engine clean repo"
                r_err, r_detail = _verify_tip_in_clean_repo(c_dir, pinned_tip, clean_home=c_home, runner=runner)
                if r_err is not None:
                    return "shared_git_dir", r_detail
                return None, None
            final_tip, final_err = _resolve_head_sha_from_git_dirs(wt_git.git_dir, wt_git.common_dir, reject_dir_symlinks=False)
            if final_err is not None or final_tip != pinned_tip:
                return "tip_moved_during_accept", f"worktree HEAD moved to {final_tip!r} during acceptance of pinned tip {pinned_tip}"
            return None, None

        # Read-only review node: load strict verdict_file + Workro-captured audit record, store accepted review + ledger accept.
        if readonly:
            assert intake.verdict_file is not None
            if verdict is not None or reviews is not None:
                return _reject("inline_verdict_forbidden", "read-only review intake reads verdict strictly from verdict_file, never inline")

            verdict_target = (
                Path(intake.verdict_file)
                if os.path.isabs(intake.verdict_file)
                else Path(worker_path) / intake.verdict_file
            )
            vdoc, vsha, v_reason, v_detail = _load_and_validate_verdict_file(verdict_target)
            if v_reason is not None or vdoc is None or vsha is None:
                return _reject(v_reason or "invalid_verdict_file", v_detail)

            rev_repo_path: Union[str, Path] = clean_repo_dir

            audit_doc, audit_sha, a_reason, a_detail = _load_trusted_audit_record(ledger, clean_node)
            if audit_capture is not None and (
                a_reason == "missing_audit_record"
                or (
                    audit_doc is not None
                    and audit_doc["tip"] != pinned_tip
                    and audit_doc["session"] != audit_capture.get("session")
                )
            ):
                if not isinstance(audit_capture, Mapping):
                    return _reject("invalid_audit_record", "audit_capture must be a mapping")
                cap = capture_review_audit(
                    ledger=ledger,
                    node=clean_node,
                    session=audit_capture.get("session", ""),
                    repo=norm_repo,
                    base_sha=norm_base,
                    tip_sha=pinned_tip,
                    diff_sha256=intake.diff_sha256,
                    audit_argv=audit_capture.get("audit_argv"),
                    repo_path=rev_repo_path if audit_capture.get("audit_argv") is None else None,
                    requested_model=audit_capture.get("requested_model"),
                    served_model=audit_capture.get("served_model"),
                    swapped=audit_capture.get("swapped"),
                    runner=runner,
                )
                if not cap.ok:
                    return _reject(cap.reason or "missing_audit_record", cap.detail)
                audit_doc, audit_sha, a_reason, a_detail = _load_trusted_audit_record(ledger, clean_node)
            if a_reason is not None or audit_doc is None or audit_sha is None:
                return _reject(a_reason or "missing_audit_record", a_detail)

            rres = verify_review_evidence(
                vdoc,
                audit_record=audit_doc,
                repo_path=rev_repo_path,
                expected_repo=norm_repo,
                expected_base=norm_base,
                expected_tip=pinned_tip,
                require_writer_family=False,
                runner=runner,
                _use_pinned_tip=True,
            )
            if not rres.ok or rres.served_family is None or rres.served_model is None or rres.session is None:
                return _reject(
                    rres.reason or "review_failed",
                    rres.detail,
                    family=rres.served_family,
                    model=rres.served_model,
                    rev_results=(rres,),
                )
            if rres.diff_sha256 != intake.diff_sha256:
                return _reject("diff_hash_mismatch", "recomputed review diff_sha256 mismatches intake diff_sha256", family=rres.served_family, model=rres.served_model)

            eff_review_rules_digest = _normalize_sha256(rules_digest)
            binding = dict(node=clean_node, repo=norm_repo, base_sha=norm_base, tip_sha=pinned_tip,
                           diff_sha256=intake.diff_sha256, verdict_sha256=vsha,
                           served_family=rres.served_family, served_model=rres.served_model)
            try:
                ev = _review_accept_event(
                    **binding, timestamp=ts, graph=graph, risk=risk, feature=feature,
                    attempt=attempt, fence=fence, rules_digest=eff_review_rules_digest, routing=routing,
                )
            except LedgerError as exc:
                return _reject("invalid_ledger_metadata", str(exc), family=rres.served_family, model=rres.served_model)

            with ledger.exclusive_lock():
                re_err, re_detail = _reverify_tip_before_ledger_write()
                if re_err is not None:
                    return _reject(re_err, re_detail, family=rres.served_family, model=rres.served_model)
                store_err = _store_accepted_review_record(
                    ledger, **binding, session=rres.session, verdict_doc=vdoc, audit_sha256=audit_sha,
                )
                if store_err is not None:
                    return _reject("store_write_failed", store_err, family=rres.served_family, model=rres.served_model)
                try:
                    ledger.append(ev)
                except (LedgerError, OSError) as exc:
                    return _reject("ledger_write_failed", str(exc), family=rres.served_family, model=rres.served_model)
            return AcceptResult(ok=True, event_type="accept", intake=intake, reviews=(rres,), ledger_event=ev, rules_digest=eff_review_rules_digest)

        # Write node Gate 2a: Never accept inline verdicts!
        if verdict is not None or reviews is not None:
            return _reject(
                "inline_verdict_forbidden",
                "writer accept must read already-accepted review verdicts from Workro's store via review_nodes, never inline verdicts",
            )
        if pinned_tip == norm_base:
            return _reject("empty_diff", "writer tip commit equals base_sha")

        # Write node Gate 2b: Resolve trusted writer actual identity (strict schema + receipt family/model consistency).
        eff_writer_family, eff_writer_model, wf_reason, wf_detail = _resolve_trusted_writer_actual_family(
            ledger=ledger,
            node=clean_node,
            repo=norm_repo,
            graph=graph,
            attempt=eff_attempt,
            fence=eff_fence,
            writer_actual=writer_actual,
            writer_family=writer_family,
        )
        if wf_reason == "corrupt_ledger":
            return AcceptResult(ok=False, reason="corrupt_ledger", detail=wf_detail, intake=intake)
        if wf_reason is not None or eff_writer_family is None:
            return _reject(wf_reason or "missing_writer_actual_identity", wf_detail)

        # Write node Gate 2c: Validate review_nodes list.
        if review_nodes is None or isinstance(review_nodes, (str, bytes)) or not isinstance(review_nodes, Sequence):
            reason = "insufficient_high_risk_reviews" if risk == "high" else "missing_review_evidence"
            return _reject(reason, "review_nodes sequence is required to load accepted reviews from Workro's store")

        clean_rev_nodes: List[str] = []
        for rn in review_nodes:
            if not _is_nonempty_str(rn) or _has_control_chars(rn):
                return _reject("missing_reviewer_intake_proof", f"invalid review node id: {rn!r}")
            clean_rev_nodes.append(rn.strip())

        if not clean_rev_nodes:
            if risk == "high":
                return _reject("insufficient_high_risk_reviews", None)
            required_reviews = 1
            return _reject("missing_review_evidence", f"risk={risk} requires at least {required_reviews} accepted review node(s)")

        if expected_verdict_digests is not None:
            if not isinstance(expected_verdict_digests, Mapping):
                return _reject("verdict_digest_mismatch", "expected_verdict_digests must be a mapping")
            if not set(expected_verdict_digests.keys()).issubset(set(clean_rev_nodes)):
                return _reject("verdict_digest_mismatch", "expected_verdict_digests contains unknown review node key")

        # Write node Gate 2d: Pre-validate trusted repo_policy before snapshotting.
        parsed_cmds, pol_reason, pol_detail = _extract_trusted_verify_commands(
            repo_policy if repo_policy is not None else {}, expected_repo=norm_repo
        )
        if pol_reason is not None or parsed_cmds is None:
            return _reject(pol_reason or "missing_repo_policy", pol_detail)
        verify_timeout_s, to_reason, to_detail = _extract_verify_timeout_s(
            repo_policy if repo_policy is not None else {}, expected_repo=norm_repo
        )
        if to_reason is not None:
            return _reject(to_reason, to_detail)

        # Use ONE pinned detached snapshot checkout at pinned_tip strictly from the engine clean repo.
        if linked_snap_dir is not None and linked_clean_home is not None:
            snapshot_dir = linked_snap_dir
            clean_home = linked_clean_home
        else:
            tmp_root, snapshot_dir, clean_home, snap_err = _create_pinned_snapshot(
                clean_repo_dir, pinned_tip, base_sha=norm_base, runner=runner
            )
            if tmp_root is not None:
                snapshot_roots.append(tmp_root)
            if snap_err is not None or tmp_root is None or snapshot_dir is None or clean_home is None:
                vfail = snap_err or VerifyResult(ok=False, reason="checkout_failed", detail="failed to create pinned snapshot", red_class="infra_red")
                return _reject(
                    vfail.reason or "checkout_failed",
                    vfail.detail,
                    status="infra_retry" if vfail.red_class == "infra_red" else "rejected",
                    exit_code=vfail.exit_code,
                    verify_res=vfail,
                )

        snap_diff_sha, _snap_diff_text, snap_diff_err = compute_diff_sha256(
            snapshot_dir, norm_base, pinned_tip, runner=runner
        )
        if snap_diff_err is not None or snap_diff_sha != intake.diff_sha256:
            return _reject("diff_hash_mismatch", "pinned snapshot diff_sha256 differs from intake diff_sha256")

        ledger_events, l_reason, l_detail = _safe_read_ledger_events(ledger)
        if l_reason is not None or ledger_events is None:
            return AcceptResult(ok=False, reason=l_reason or "corrupt_ledger", detail=l_detail, intake=intake)
        # The review plan reads the ledger itself: a failed read there ends this call as corrupt_ledger.
        plan_ledger = _ReadCheckedLedger(ledger)
        if risk != "high" and _recorded_high_risk(plan_ledger, ledger_events, clean_node):
            risk = "high"

        review_results: List[ReviewEvidenceResult] = []
        reviewer_families = {}
        verdict_digests = {}

        for rev_node in clean_rev_nodes:
            # Load accepted review record from Workro's own store (never inline).
            acc_rev, acc_reason, acc_detail = _load_accepted_review_record(ledger, rev_node)
            if acc_reason is not None or acc_rev is None:
                return _reject(acc_reason or "missing_reviewer_intake_proof", acc_detail, rev_results=tuple(review_results))

            # Compare full verdict digest if caller specified expected digest.
            stored_vsha = acc_rev["verdict_sha256"]
            if expected_verdict_digests is not None and rev_node in expected_verdict_digests:
                exp_d = _normalize_sha256(expected_verdict_digests[rev_node])
                if exp_d is None or exp_d != stored_vsha:
                    return _reject(
                        "verdict_digest_mismatch",
                        f"verdict digest for {rev_node!r} disagrees with stored accepted review digest",
                        rev_results=tuple(review_results),
                    )

            # Load trusted audit record from Workro's store and confirm its digest matches accepted review.
            audit_doc, audit_sha, a_reason, a_detail = _load_trusted_audit_record(ledger, rev_node)
            if a_reason is not None or audit_doc is None or audit_sha is None:
                return _reject(a_reason or "missing_audit_record", a_detail, rev_results=tuple(review_results))
            if audit_sha != acc_rev["audit_sha256"]:
                return _reject("audit_digest_mismatch", f"audit record digest changed for {rev_node!r}", rev_results=tuple(review_results))

            # Verify stored verdict + stored audit against the pinned detached snapshot.
            rres = verify_review_evidence(
                acc_rev["verdict"],
                audit_record=audit_doc,
                repo_path=snapshot_dir,
                expected_repo=norm_repo,
                expected_base=norm_base,
                expected_tip=pinned_tip,
                writer_family=eff_writer_family,
                excluded_families=excluded_families,
                require_writer_family=True,
                runner=runner,
                _use_pinned_tip=True,
            )
            review_results.append(rres)
            if not rres.ok or rres.served_family is None or rres.served_model is None:
                return _reject(
                    rres.reason or "review_failed",
                    rres.detail,
                    family=rres.served_family,
                    model=rres.served_model,
                    rev_results=tuple(review_results),
                )

            # Verify stored accepted review metadata agrees with re-verified evidence.
            if (
                acc_rev["repo"] != norm_repo
                or acc_rev["base"] != norm_base
                or acc_rev["tip"] != pinned_tip
                or acc_rev["diff_sha256"] != snap_diff_sha
                or acc_rev["session"] != rres.session
                or acc_rev["served_family"] != rres.served_family
                or acc_rev["served_model"] != rres.served_model
            ):
                return _reject(
                    "missing_reviewer_intake_proof",
                    f"stored accepted review metadata for {rev_node!r} disagrees with verified evidence",
                    family=rres.served_family,
                    model=rres.served_model,
                    rev_results=tuple(review_results),
                )

            # Verify bound ledger review accept record (including full verdict digest in sample_ref!).
            if not _has_bound_reviewer_intake_proof(
                ledger_events,
                review_node=rev_node,
                repo=norm_repo,
                base_sha=norm_base,
                tip_sha=pinned_tip,
                diff_sha256=snap_diff_sha,
                verdict_sha256=stored_vsha,
                served_family=rres.served_family,
                served_model=rres.served_model,
            ):
                return _reject(
                    "verdict_digest_mismatch",
                    f"ledger review accept record missing or verdict digest mismatch for {rev_node!r}",
                    family=rres.served_family,
                    model=rres.served_model,
                    rev_results=tuple(review_results),
                )

            reviewer_families[rev_node] = rres.served_family
            verdict_digests[rev_node] = stored_vsha

        if risk == "high":
            if len(set(reviewer_families.values())) != len(clean_rev_nodes):
                return _reject("duplicate_reviewer_family", None, rev_results=tuple(review_results))
            if len(clean_rev_nodes) != len(HIGH_RISK_REVIEW_ROLES):
                return _reject("insufficient_high_risk_reviews", None, rev_results=tuple(review_results))

        # Gate 3: Run trusted policy verify_commands inside the pinned detached snapshot.
        verify = _execute_verify_commands_in_checkout(
            snapshot_dir, clean_home, parsed_cmds, runner=runner, timeout_s=verify_timeout_s
        )
        if not verify.ok:
            reject_status = (
                "infra_retry"
                if verify.red_class == "infra_red"
                else ("rework" if verify.red_class == "test_red" else "rejected")
            )
            reject_reason = verify.red_class if verify.reason in VALID_RED_CLASSES else (verify.reason or "verify_failed")
            timeout_kw: Dict[str, Any] = {}
            if verify.timed_out:
                timeout_kw = {
                    "timed_out": True,
                    "command": verify.failed_command,
                    "timeout_s": verify.timeout_s,
                    "elapsed_s": verify.elapsed_s,
                }
            return _reject(
                reject_reason,
                verify.detail,
                status=reject_status,
                exit_code=verify.exit_code,
                rev_results=tuple(review_results),
                verify_res=verify,
                **timeout_kw,
            )

        eff_rules_digest = _normalize_sha256(rules_digest)
        if eff_rules_digest is None:
            for ev in reversed(ledger_events):
                if (
                    ev.get("type") in ("receipt", "submit")
                    and ev.get("node") == clean_node
                    and (attempt is None or ev.get("attempt") == attempt)
                    and (fence is None or ev.get("fence") == fence)
                ):
                    cand_rd = _normalize_sha256(ev.get("rules_digest"))
                    if cand_rd is not None:
                        eff_rules_digest = cand_rd
                        break

        try:
            accept_ev = _build_whitelisted_event(
                "accept",
                timestamp=ts,
                node=clean_node,
                graph=graph,
                repo=norm_repo,
                node_type=eff_node_type,
                risk=risk,
                feature=feature,
                commit=norm_base,
                sha=pinned_tip,
                diff_sha256=snap_diff_sha,
                status="accepted",
                exit_code=0,
                attempt=eff_attempt,
                fence=eff_fence,
                family=eff_writer_family,
                model=eff_writer_model,
                rules_digest=eff_rules_digest,
                routing=routing,
            )
        except LedgerError as exc:
            return _reject(
                "invalid_ledger_metadata",
                str(exc),
                rev_results=tuple(review_results),
                verify_res=verify,
            )

        # Recheck the pinned tip and high-risk review proof under the append lock.
        with ledger.exclusive_lock():
            re_err, re_detail = _reverify_tip_before_ledger_write()
            events: Optional[List[Dict[str, Any]]] = None
            if not re_err:
                events, read_err, read_detail = _safe_read_ledger_events(ledger)
                if read_err is not None or events is None:
                    return AcceptResult(
                        ok=False,
                        reason=read_err or "corrupt_ledger",
                        detail=read_detail,
                        intake=intake,
                        reviews=tuple(review_results),
                        verify=verify,
                    )
                if risk == "high":
                    re_err = _accepted_review_error(
                        plan_ledger, events, reviewer_families, node=clean_node, repo=norm_repo, base=norm_base,
                        tip=pinned_tip, diff=snap_diff_sha, writer_family=eff_writer_family,
                    )
                    if not re_err and not all(
                        _has_bound_reviewer_intake_proof(
                            events, review_node=review, repo=norm_repo, base_sha=norm_base, tip_sha=pinned_tip,
                            diff_sha256=snap_diff_sha, verdict_sha256=verdict_digests[review],
                            served_family=evidence.served_family, served_model=evidence.served_model,
                        ) for review, evidence in zip(clean_rev_nodes, review_results)
                    ):
                        re_err = "verdict_digest_mismatch"
            if re_err is not None:
                return _reject(
                    re_err,
                    re_detail,
                    rev_results=tuple(review_results),
                    verify_res=verify,
                )
            existing_accept = _existing_identical_writer_accept(events or (), accept_ev)
            if existing_accept is not None:
                accept_ev = existing_accept
            else:
                try:
                    ledger.append(accept_ev)
                except (LedgerError, OSError) as exc:
                    return _reject(
                        "ledger_write_failed",
                        str(exc),
                        rev_results=tuple(review_results),
                        verify_res=verify,
                    )

        return AcceptResult(
            ok=True,
            event_type="accept",
            intake=intake,
            reviews=tuple(review_results),
            verify=verify,
            ledger_event=accept_ev,
            rules_digest=eff_rules_digest,
        )
    except LedgerReadFailed as exc:
        # Nothing was decided: no reject is written for evidence that could not be read.
        return AcceptResult(ok=False, reason="corrupt_ledger", detail=str(exc))
    finally:
        lock_stack.close()
        for root in snapshot_roots:
            shutil.rmtree(root, ignore_errors=True)
