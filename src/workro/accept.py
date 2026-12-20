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
from .scheduler import HIGH_RISK_REVIEW_ROLES, replay_lineage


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

        ledger_events: Optional[List[Dict[str, Any]]] = None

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
            if reason == "missing_security_review":
                prior_events = ledger_events if ledger_events is not None else (_safe_read_ledger_events(ledger)[0] or ())
                latest_writer = next(
                    (
                        e for e in reversed(prior_events)
                        if e.get("node") == clean_node
                        and e.get("type") in ("accept", "reject")
                        and e.get("node_type") != "review"
                    ),
                    None,
                )
                if latest_writer is None or latest_writer.get("type") != "accept":
                    # Preserve the completed writer so the same revision can finish review.
                    return AcceptResult(ok=False, reason=reason, detail=detail, intake=intake, reviews=rev_results)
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
                attempt=attempt,
                fence=fence,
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
            attempt=attempt,
            fence=fence,
            writer_actual=writer_actual,
            writer_family=writer_family,
        )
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

        required_reviews = len(HIGH_RISK_REVIEW_ROLES) if risk == "high" else 1
        # With exactly two reviews, validate both blinds before offering a security-only resume.
        if len(clean_rev_nodes) < required_reviews and not (risk == "high" and len(clean_rev_nodes) == 2):
            reason = "insufficient_high_risk_reviews" if risk == "high" else "missing_review_evidence"
            return _reject(reason, f"risk={risk} requires at least {required_reviews} accepted review node(s)")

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
            return _reject(l_reason or "corrupt_ledger", l_detail)
        review_results: List[ReviewEvidenceResult] = []
        roles, passed = {}, {}
        prior_families = {}
        scheduler = None
        if risk == "high":
            scheduler, error = _remote_review_scheduler(ledger, ledger_events)
            if error:
                return _reject(error, "unable to read the accepted review graph")
            roles = _high_risk_review_roles(scheduler, clean_node)
            if any(node not in roles for node in clean_rev_nodes):
                return _reject("unlabelled_high_risk_review", "review nodes require an accepted role bound to this writer")
            selected = [roles[node] for node in clean_rev_nodes]
            if len(selected) != len(set(selected)):
                return _reject("duplicate_high_risk_review_role", "each high-risk role requires its own review node")
        lineage = replay_lineage(ledger_events, scheduler.review_upstreams if scheduler else None,
                                 prior_writer_families=prior_families)
        if risk == "high":
            security_receipted = _security_receipted(ledger, lineage, roles, repo=norm_repo, base=norm_base, tip=pinned_tip)
        writer_families = _review_writer_families(clean_node, eff_writer_family, prior_families, lineage,
                                                   scheduler, clean_rev_nodes)
        if None in writer_families:
            return _reject("unknown_writer_family", "unable to verify an earlier writer family")

        def _has_review_reject_for_binding(rev_id: str) -> bool:
            return any(
                e.get("type") == "reject"
                and e.get("node_type") == "review"
                and e.get("node") == rev_id
                and e.get("repo") == norm_repo
                and _normalize_git_sha(e.get("commit")) == norm_base
                and _normalize_git_sha(e.get("sha")) == pinned_tip
                for e in ledger_events
            )

        for rev_node in clean_rev_nodes:
            if (
                risk == "high"
                and roles[rev_node] == "security"
                and not security_receipted
                and not _has_review_reject_for_binding(rev_node)
            ):
                # Validate both blinds even when the caller also listed the pending security node.
                continue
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

            if rres.served_family in writer_families:
                return _reject("same_family_reviewer", "reviewer family wrote an earlier revision",
                               rev_results=tuple(review_results))
            if risk == "high":
                review_state = lineage.get(rev_node, {})
                submit, receipt = review_state.get("submit", {}), review_state.get("receipt")
                latest = next((e for e in reversed(ledger_events) if e.get("node") == rev_node
                               and e.get("type") in ("accept", "reject", "submit")), None)
                session = submit.get("sample_ref") or f"{rev_node}-attempt-{submit.get('attempt')}"
                if (not _review_has_binding(receipt, latest, submit)
                        or latest.get("sample_ref") != f"verdict:{stored_vsha}" or submit.get("repo") != norm_repo
                        or review_state.get("family") != rres.served_family
                        or session != rres.session):
                    return _reject("missing_reviewer_intake_proof", "approval is not bound to the current review receipt",
                                   rev_results=tuple(review_results))
                passed[roles[rev_node]] = (rres.served_family, rev_node)

        if risk == "high":
            error = _high_risk_review_error(passed, writer_families, security_receipted=security_receipted)
            if error:
                detail = ("security is the only missing review role" if error == "missing_security_review" else
                          "high-risk acceptance requires all three review roles from distinct non-writer families")
                return _reject(error, detail, rev_results=tuple(review_results))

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
                attempt=attempt,
                fence=fence,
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

        # Final atomic decision under ledger lock: re-verify tip before writing accept.
        with ledger.exclusive_lock():
            if risk == "high":
                current, error, detail = _safe_read_ledger_events(ledger)
                if error or current is None:
                    return _reject(error or "corrupt_ledger", detail)
                relevant = {clean_node, *clean_rev_nodes}
                for review in clean_rev_nodes:
                    relevant.update(scheduler.review_upstreams[review])
                if any(e.get("node") in relevant and e.get("type") in ("submit", "receipt", "accept", "reject", "claim", "release", "unknown_submitted")
                       for e in current[len(ledger_events):]):
                    return _reject("missing_reviewer_intake_proof", "review evidence changed during verification")
            re_err, re_detail = _reverify_tip_before_ledger_write()
            if re_err is not None:
                return _reject(
                    re_err,
                    re_detail,
                    rev_results=tuple(review_results),
                    verify_res=verify,
                )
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
    finally:
        for root in snapshot_roots:
            shutil.rmtree(root, ignore_errors=True)


def _verify_local_high_risk_reviews_for_open_pr(
    ledger: Ledger,
    ledger_events: Sequence[Mapping[str, Any]],
    *,
    repo: str,
    node: str,
    tip_sha: str,
    diff_sha256: Optional[str],
    risk: Optional[str],
) -> Optional[str]:
    """Recheck all three high-risk review roles on the exact head before opening a local PR."""
    acc_ev = next(
        (
            ev for ev in reversed(ledger_events)
            if ev.get("type") == "accept"
            and ev.get("node_type") != "review"
            and ev.get("repo") == repo
            and ev.get("node") == node
            and _normalize_git_sha(ev.get("sha")) == tip_sha
            and _normalize_sha256(ev.get("diff_sha256")) is not None
            and (diff_sha256 is None or _normalize_sha256(ev.get("diff_sha256")) == diff_sha256)
        ),
        None,
    )
    if acc_ev is None:
        return None
    scheduler, sched_err = _remote_review_scheduler(ledger, ledger_events)
    is_high = (
        risk == "high"
        or acc_ev.get("risk") == "high"
        or (scheduler is not None and scheduler.nodes.get(node, {}).get("risk") == "high")
        or any(
            ev.get("node") == node and ev.get("type") in ("handover", "submit") and ev.get("risk") == "high"
            for ev in ledger_events
        )
    )
    if not is_high:
        return None
    if sched_err or scheduler is None:
        return sched_err or "insufficient_high_risk_reviews"
    norm_base = _normalize_git_sha(acc_ev.get("commit"))
    eff_diff = diff_sha256 or _normalize_sha256(acc_ev.get("diff_sha256"))
    if norm_base is None or eff_diff is None:
        return "insufficient_high_risk_reviews"
    eff_writer_family, _, wf_reason, _ = _resolve_trusted_writer_actual_family(
        ledger=ledger,
        node=node,
        repo=repo,
        attempt=acc_ev.get("attempt"),
        fence=acc_ev.get("fence"),
        writer_actual=None,
        writer_family=acc_ev.get("family"),
    )
    if wf_reason is not None or eff_writer_family is None:
        return "insufficient_high_risk_reviews"
    roles = _high_risk_review_roles(scheduler, node)
    prior_families: Dict[str, Any] = {}
    lineage = replay_lineage(ledger_events, scheduler.review_upstreams, prior_writer_families=prior_families)
    security_receipted = _security_receipted(ledger, lineage, roles, repo=repo, base=norm_base, tip=tip_sha)
    passed: Dict[str, Tuple[str, str]] = {}
    for rev_node, role in roles.items():
        acc_rev, acc_reason, _ = _load_accepted_review_record(ledger, rev_node)
        if acc_reason is not None or acc_rev is None:
            continue
        audit_doc, audit_sha, a_reason, _ = _load_trusted_audit_record(ledger, rev_node)
        if a_reason is not None or audit_doc is None or audit_sha != acc_rev.get("audit_sha256"):
            continue
        verdict_doc = acc_rev.get("verdict")
        if not isinstance(verdict_doc, Mapping) or str(verdict_doc.get("verdict", "")).lower() not in PASSING_VERDICTS:
            continue
        stored_vsha = acc_rev.get("verdict_sha256")
        if stored_vsha != _canonical_sha256(verdict_doc):
            continue
        served_family = acc_rev.get("served_family")
        served_model = acc_rev.get("served_model")
        if not served_family or not served_model or infer_family_from_model(served_model) != served_family:
            continue
        if (
            acc_rev.get("repo") != repo
            or acc_rev.get("base") != norm_base
            or acc_rev.get("tip") != tip_sha
            or acc_rev.get("diff_sha256") != eff_diff
            or audit_doc.get("repo") != repo
            or audit_doc.get("base") != norm_base
            or audit_doc.get("tip") != tip_sha
            or audit_doc.get("diff_sha256") != eff_diff
            or audit_doc.get("session") != acc_rev.get("session")
        ):
            continue
        if not _has_bound_reviewer_intake_proof(
            ledger_events,
            review_node=rev_node,
            repo=repo,
            base_sha=norm_base,
            tip_sha=tip_sha,
            diff_sha256=eff_diff,
            verdict_sha256=stored_vsha,
            served_family=served_family,
            served_model=served_model,
        ):
            continue
        review_state = lineage.get(rev_node, {})
        submit, receipt = review_state.get("submit", {}), review_state.get("receipt")
        latest = next(
            (
                e for e in reversed(ledger_events)
                if e.get("node") == rev_node and e.get("type") in ("accept", "reject", "submit")
            ),
            None,
        )
        session = submit.get("sample_ref") or f"{rev_node}-attempt-{submit.get('attempt')}"
        if (
            not _review_has_binding(receipt, latest, submit)
            or latest.get("sample_ref") != f"verdict:{stored_vsha}"
            or submit.get("repo") != repo
            or review_state.get("family") != served_family
            or session != acc_rev.get("session")
        ):
            continue
        if role in passed:
            return "duplicate_high_risk_review_role"
        passed[role] = (served_family, rev_node)
    writer_families = _review_writer_families(
        node, eff_writer_family, prior_families, lineage, scheduler, [rn for _, rn in passed.values()]
    )
    if None in writer_families:
        return "unknown_writer_family"
    return _high_risk_review_error(passed, writer_families, security_receipted=security_receipted)


_accept_decide_open_pr = open_pr


def open_pr(
    repo_path: Union[str, Path],
    repo: str,
    branch: str,
    base_branch: str,
    tip_sha: str,
    title: str,
    body: str,
    *,
    push_url: Optional[str] = None,
    push_credential: Optional[Union[PushCredential, Mapping[str, Any]]] = None,
    remote: Optional[str] = None,
    ledger: Optional[Ledger] = None,
    node: Optional[str] = None,
    graph: Optional[str] = None,
    risk: Optional[str] = None,
    diff_sha256: Optional[str] = None,
    routing: Optional[Mapping[str, Any]] = None,
    verify_head: bool = False,
    pre_push_check: Optional[Callable[[], Optional[str]]] = None,
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
) -> OpenPRResult:
    """Wrap accept_decide.open_pr to recheck all three high-risk review roles on the exact head."""
    def _recheck_high_risk() -> Optional[str]:
        if not isinstance(ledger, Ledger):
            return None
        if not _is_valid_repo_name(repo) or not _is_nonempty_str(node) or _has_control_chars(node):
            return None
        if risk is not None and (not isinstance(risk, str) or risk not in VALID_RISK_LEVELS):
            return None
        norm_tip = _normalize_git_sha(tip_sha)
        if norm_tip is None:
            return None
        norm_diff = _normalize_sha256(diff_sha256) if diff_sha256 is not None else None
        if diff_sha256 is not None and norm_diff is None:
            return None
        evs, l_err, _ = _safe_read_ledger_events(ledger)
        if l_err is not None or evs is None:
            return l_err or "corrupt_ledger"
        return _verify_local_high_risk_reviews_for_open_pr(
            ledger,
            evs,
            repo=repo.strip(),
            node=node.strip(),
            tip_sha=norm_tip,
            diff_sha256=norm_diff,
            risk=risk,
        )

    eff_pre_push = pre_push_check
    if pre_push_check is not None:
        def _wrapped_pre_push() -> Optional[str]:
            err = pre_push_check()
            if err is not None:
                return err
            return _recheck_high_risk()

        eff_pre_push = _wrapped_pre_push
    elif (
        isinstance(ledger, Ledger)
        and isinstance(repo_path, (str, Path)) and bool(str(repo_path).strip())
        and _is_valid_repo_name(repo)
        and (risk is None or (isinstance(risk, str) and risk in VALID_RISK_LEVELS))
        and _is_nonempty_str(node) and not _has_control_chars(node)
        and _is_valid_branch_name(branch) and branch not in PROTECTED_DEFAULT_BRANCHES
        and _is_valid_branch_name(base_branch) and branch != base_branch
        and push_url is not None and _is_valid_push_url(push_url)
        and _normalize_git_sha(tip_sha) is not None
        and (diff_sha256 is None or _normalize_sha256(diff_sha256) is not None)
        and _is_nonempty_str(title) and _is_nonempty_str(body)
    ):
        with ledger.exclusive_lock():
            hr_err = _recheck_high_risk()
        if hr_err is not None:
            return OpenPRResult(
                ok=False,
                reason=hr_err,
                detail="high-risk PR requires all three verified review roles on the exact head",
                branch=branch,
                base_branch=base_branch,
                tip_sha=_normalize_git_sha(tip_sha),
            )

    return _accept_decide_open_pr(
        repo_path,
        repo,
        branch,
        base_branch,
        tip_sha,
        title,
        body,
        push_url=push_url,
        push_credential=push_credential,
        remote=remote,
        ledger=ledger,
        node=node,
        graph=graph,
        risk=risk,
        diff_sha256=diff_sha256,
        routing=routing,
        verify_head=verify_head,
        pre_push_check=eff_pre_push,
        runner=runner,
        now=now,
    )
