"""Writer acceptance decision and verified pull-request opening."""
from __future__ import annotations

import sys

from .accept_core import *
from .accept_paths import *
from .accept_policy import *
from .accept_store import *
from .accept_fs import *
from .accept_scope import *
from .accept_remote import *

def _latest_writer_receipt(
    events: Sequence[Mapping[str, Any]],
    *,
    node: str,
    repo: str,
    graph: Optional[str],
    attempt: Optional[int],
    fence: Optional[int],
) -> Optional[Mapping[str, Any]]:
    """The newest ledger receipt of a writer node that the given graph, repo, attempt and fence do not rule out."""
    latest_receipt: Optional[Mapping[str, Any]] = None
    for ev in events:
        if ev.get("type") != "receipt" or ev.get("node") != node:
            continue
        if graph is not None and ev.get("graph") is not None and ev.get("graph") != graph:
            continue
        if ev.get("repo") is not None and ev.get("repo") != repo:
            continue
        if attempt is not None and ev.get("attempt") is not None and ev.get("attempt") != attempt:
            continue
        if fence is not None and ev.get("fence") is not None and ev.get("fence") != fence:
            continue
        latest_receipt = ev
    return latest_receipt

def _resolved_writer_attempt(
    ledger: Ledger, *, node: str, repo: str, graph: Optional[str], attempt: Optional[int], fence: Optional[int],
) -> Tuple[Optional[int], Optional[int]]:
    """The attempt and fence an accept decides for: an omitted one defaults to the trusted writer receipt's."""
    if attempt is not None and fence is not None:
        return attempt, fence
    receipt = _latest_writer_receipt(ledger.read_events(), node=node, repo=repo, graph=graph, attempt=attempt, fence=fence) or {}
    recorded = {key: receipt.get(key) if _is_strict_int(receipt.get(key)) and receipt[key] >= 1 else None for key in ("attempt", "fence")}
    return (recorded["attempt"] if attempt is None else attempt), (recorded["fence"] if fence is None else fence)

@contextlib.contextmanager
def _writer_attempt_lock(ledger: Ledger, *, node: str, repo: str, graph: Optional[str], attempt: Optional[int], fence: Optional[int]):
    """Hold the one exclusive lock of a writer attempt; yields its attempt and fence with defaults resolved.

    The defaults are read again under the lock, so the key always names the attempt the caller then
    decides for, and calls with and without explicit ids for one attempt wait on the same file.
    """
    ids = dict(node=node, repo=repo, graph=graph, attempt=attempt, fence=fence)
    while True:
        key = _resolved_writer_attempt(ledger, **ids)
        with _exclusive_flock(_writer_attempt_lock_path(ledger.state_dir, node, *key)):
            if key == _resolved_writer_attempt(ledger, **ids):
                yield key
                return

def _resolve_trusted_writer_actual_family(
    *,
    ledger: Ledger,
    node: str,
    repo: str,
    graph: Optional[str] = None,
    attempt: Optional[int] = None,
    fence: Optional[int] = None,
    writer_actual: Optional[Mapping[str, Any]],
    writer_family: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Resolve writer's trusted actual (family, model) strictly from writer_actual and/or latest matching ledger receipt.

    Enforces exact 2-key writer_actual {family, served_model} and checks BOTH family and model
    (and single-family agent) on ledger receipts (rejecting e.g. family='anthropic' vs model='gpt-5.4'
    even when writer_actual is None).
    """
    actual_from_record: Optional[str] = None
    model_from_record: Optional[str] = None
    if writer_actual is not None:
        key_err = _check_exact_keys(writer_actual, WRITER_ACTUAL_EXACT_KEYS, "writer_actual")
        if key_err is not None:
            return None, None, "missing_writer_actual_identity", key_err
        raw_fam = writer_actual["family"]
        raw_model = writer_actual["served_model"]
        if not _is_clean_str(raw_fam) or not _is_clean_str(raw_model):
            return None, None, "missing_writer_actual_identity", "writer_actual requires clean family and served_model strings"
        explicit_fam = normalize_family(raw_fam)
        inferred_fam = infer_family_from_model(raw_model)
        if explicit_fam is None or inferred_fam is None:
            return None, None, "missing_writer_actual_identity", "writer_actual requires valid family and recognizable served_model"
        if explicit_fam != inferred_fam:
            return None, None, "contradictory_writer_family", f"writer_actual family {explicit_fam!r} conflicts with served_model {raw_model!r}"
        actual_from_record = explicit_fam
        model_from_record = raw_model

    events, read_reason, read_detail = _safe_read_ledger_events(ledger)
    if read_reason is not None or events is None:
        return None, None, read_reason or "corrupt_ledger", read_detail

    latest_receipt = _latest_writer_receipt(events, node=node, repo=repo, graph=graph, attempt=attempt, fence=fence)

    actual_from_ledger: Optional[str] = None
    model_from_ledger: Optional[str] = None
    if latest_receipt is not None:
        has_fam = "family" in latest_receipt
        has_model = "model" in latest_receipt
        rfam: Optional[str] = None
        rmodel_fam: Optional[str] = None
        if has_fam:
            rfam = normalize_family(latest_receipt.get("family"))
            if rfam is None:
                return None, None, "missing_writer_actual_identity", "ledger receipt contains unrecognized family"
        if has_model:
            raw_rm = latest_receipt.get("model")
            rmodel_fam = infer_family_from_model(raw_rm)
            if rmodel_fam is None:
                return None, None, "missing_writer_actual_identity", f"ledger receipt contains unrecognized model {raw_rm!r}"
            if isinstance(raw_rm, str) and raw_rm.strip():
                model_from_ledger = raw_rm.strip()
        if rfam is not None and rmodel_fam is not None and rfam != rmodel_fam:
            return (
                None,
                None,
                "contradictory_writer_family",
                f"ledger receipt family {rfam!r} conflicts with model family {rmodel_fam!r}",
            )
        actual_from_ledger = rfam or rmodel_fam
        if "agent" in latest_receipt and actual_from_ledger is not None:
            raw_agent = latest_receipt.get("agent")
            if isinstance(raw_agent, str):
                agent_fam = _SINGLE_FAMILY_AGENTS.get(raw_agent.strip().lower())
                if agent_fam is not None and agent_fam != actual_from_ledger:
                    return (
                        None,
                        None,
                        "contradictory_writer_family",
                        f"ledger receipt agent {raw_agent!r} conflicts with family {actual_from_ledger!r}",
                    )

    if actual_from_record is not None and actual_from_ledger is not None and actual_from_record != actual_from_ledger:
        return None, None, "contradictory_writer_family", "writer_actual disagrees with ledger receipt family"

    trusted_family = actual_from_record or actual_from_ledger
    trusted_model = model_from_record or model_from_ledger
    if trusted_family is None:
        return None, None, "missing_writer_actual_identity", "missing trusted writer actual identity (writer_actual or ledger receipt required)"

    if writer_family is not None:
        norm_wf = normalize_family(writer_family)
        if norm_wf is None or norm_wf != trusted_family:
            return None, None, "contradictory_writer_family", "writer_family disagrees with trusted writer actual identity"

    return trusted_family, trusted_model, None, None

def _review_accept_event(*, repo, base_sha, tip_sha, diff_sha256, verdict_sha256, served_family, served_model, **metadata):
    """Bind the ledger intake proof to the fields written by _store_accepted_review_record."""
    return _build_whitelisted_event(
        "accept", node_type="review", status="accepted", repo=repo, commit=base_sha, sha=tip_sha,
        diff_sha256=diff_sha256, sample_ref=f"verdict:{verdict_sha256}", family=served_family,
        model=served_model, **metadata,
    )


def _has_bound_reviewer_intake_proof(
    events: Sequence[Mapping[str, Any]],
    *,
    review_node: str,
    repo: str,
    base_sha: str,
    tip_sha: str,
    diff_sha256: str,
    verdict_sha256: str,
    served_family: str,
    served_model: str,
) -> bool:
    """Return True iff the latest ledger review decision for (node, repo, base, tip) is a bound accept matching verdict_sha256."""
    expected_ref = f"verdict:{verdict_sha256}"
    latest_ev: Optional[Mapping[str, Any]] = None
    for ev in events:
        if ev.get("type") not in ("accept", "reject"):
            continue
        if ev.get("node_type") != "review":
            continue
        if ev.get("node") != review_node:
            continue
        if ev.get("repo") != repo:
            continue
        if _normalize_git_sha(ev.get("commit")) != base_sha:
            continue
        if _normalize_git_sha(ev.get("sha")) != tip_sha:
            continue
        latest_ev = ev

    if latest_ev is None or latest_ev.get("type") != "accept":
        return False
    if _normalize_sha256(latest_ev.get("diff_sha256")) != diff_sha256:
        return False
    if latest_ev.get("sample_ref") != expected_ref:
        return False
    if normalize_family(latest_ev.get("family")) != served_family:
        return False
    ev_model = latest_ev.get("model")
    if not isinstance(ev_model, str) or ev_model.strip() != served_model:
        return False
    return True

def _has_bound_accept_record(
    events: Sequence[Mapping[str, Any]],
    *,
    repo: str,
    node: str,
    tip_sha: str,
    diff_sha256: Optional[str] = None,
) -> bool:
    for ev in events:
        if ev.get("type") != "accept":
            continue
        if ev.get("node_type") == "review":
            continue
        if ev.get("repo") != repo:
            continue
        if ev.get("node") != node:
            continue
        if _normalize_git_sha(ev.get("sha")) != tip_sha:
            continue
        ev_diff = _normalize_sha256(ev.get("diff_sha256"))
        if ev_diff is None:
            continue
        if diff_sha256 is not None and ev_diff != diff_sha256:
            continue
        return True
    return False

def _latest_writer_decision(events: Sequence[Mapping[str, Any]], node: str) -> Optional[Mapping[str, Any]]:
    """The newest accept or reject recorded for a writer node; review decisions are not writer decisions."""
    return next((ev for ev in reversed(events) if ev.get("node") == node
                 and ev.get("type") in ("accept", "reject") and ev.get("node_type") != "review"), None)

def _recorded_writer_accept(events: Sequence[Mapping[str, Any]], accept_ev: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The same accept when it is already the node's newest ledger event, so a repeated decision is kept once."""
    newest = next((ev for ev in reversed(events) if ev.get("node") == accept_ev["node"]), None)
    return newest if newest is not None and {**newest, "timestamp": accept_ev["timestamp"]} == accept_ev else None


def _parse_ls_remote_heads_strict(stdout: str, branch: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    target_ref = f"refs/heads/{branch}"
    matched_shas: List[str] = []
    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) != 2:
            return None, "ls_remote_malformed", f"malformed ls-remote line: {raw_line!r}"
        sha_cand = _normalize_git_sha(parts[0])
        ref_name = parts[1]
        if sha_cand is None:
            return None, "ls_remote_malformed", f"invalid SHA in ls-remote line: {raw_line!r}"
        if ref_name != target_ref:
            return None, "ls_remote_ambiguous", f"unexpected ref in ls-remote output: {ref_name!r}"
        matched_shas.append(sha_cand)

    if len(matched_shas) == 0:
        return None, "remote_branch_missing", f"git ls-remote does not report {target_ref}"
    if len(matched_shas) > 1:
        return None, "ls_remote_ambiguous", f"git ls-remote returned {len(matched_shas)} entries for {target_ref}"
    return matched_shas[0], None, None

def _validate_pr_url(
    pr_url: Any,
    expected_repo: str,
    expected_number: int,
    *,
    expected_host: str = "github.com",
) -> Tuple[Optional[str], Optional[str]]:
    """Validate a PR URL without raising on malformed input."""
    if not _is_clean_str(pr_url):
        return "pr_url_mismatch", "gh pr view missing or untrimmed PR url"
    try:
        parsed = urlparse(pr_url)
        port = parsed.port
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
    except ValueError as exc:
        return "pr_url_mismatch", f"malformed PR url: {exc}"
    if parsed.scheme != "https" or not hostname or port is not None or username or password:
        return "pr_url_mismatch", f"malformed or insecure PR url: {pr_url!r}"
    if hostname.lower() != expected_host.lower():
        return "pr_url_mismatch", f"PR url host {hostname!r} does not match {expected_host!r}"
    if parsed.query or parsed.fragment:
        return "pr_url_mismatch", f"PR url must not contain query or fragment: {pr_url!r}"
    m = _PR_URL_PATH_RE.match(parsed.path)
    if not m:
        return "pr_url_mismatch", f"PR url path does not match /<owner>/<repo>/pull/<num>: {pr_url!r}"
    url_repo, url_num = m.groups()
    if url_repo.lower() != expected_repo.lower():
        return "pr_url_mismatch", f"PR url targets repo {url_repo!r}, not {expected_repo!r}"
    if url_num != str(expected_number):
        return "pr_url_mismatch", f"PR url number {url_num} disagrees with pr number {expected_number}"
    return None, None

def _validate_gh_pr_view_json(
    raw_stdout: str,
    *,
    expected_repo: str,
    expected_branch: str,
    expected_base: str,
    expected_tip: str,
) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str]]:
    """Strictly parse and validate gh pr view JSON (rejecting dup keys, cross-repo forks, malformed URLs)."""
    pr_doc, json_err = _loads_json_strict(raw_stdout)
    if json_err is not None or pr_doc is None:
        return None, None, "pr_view_malformed", json_err or "gh pr view returned invalid JSON"

    key_err = _check_exact_keys(pr_doc, GH_PR_VIEW_EXACT_KEYS, "gh pr view")
    if key_err is not None:
        return None, None, "pr_view_malformed", key_err

    pr_number = pr_doc["number"]
    pr_url = pr_doc["url"]
    pr_state = pr_doc["state"]
    pr_head_ref = pr_doc["headRefName"]
    raw_head_oid = pr_doc["headRefOid"]
    pr_base_ref = pr_doc["baseRefName"]
    is_cross_repo = pr_doc["isCrossRepository"]
    head_repo = pr_doc["headRepository"]
    head_owner = pr_doc["headRepositoryOwner"]

    if not _is_strict_int(pr_number) or pr_number < 1:
        return None, None, "pr_view_malformed", "gh pr view number must be strict positive int"
    if not _is_clean_str(pr_state) or pr_state.upper() != "OPEN":
        return None, None, "pr_not_open", f"gh pr view reported non-OPEN state: {pr_state!r}"
    if not _is_strict_bool(is_cross_repo):
        return None, None, "pr_view_malformed", "gh pr view isCrossRepository must be strict bool"
    if is_cross_repo is not False:
        return None, None, "pr_cross_repository_forbidden", "cross-repository fork PRs are forbidden"

    if pr_head_ref != expected_branch or pr_base_ref != expected_base:
        return None, None, "pr_branch_mismatch", f"gh pr view branch mismatch (head={pr_head_ref!r}, base={pr_base_ref!r})"
    pr_head_oid = _normalize_git_sha(raw_head_oid) if _is_clean_str(raw_head_oid) else None
    if pr_head_oid != expected_tip:
        return None, None, "pr_head_sha_mismatch", f"gh pr view headRefOid {raw_head_oid!r} != expected tip {expected_tip!r}"

    expected_owner, expected_name = expected_repo.split("/", 1)

    if not isinstance(head_repo, Mapping):
        return None, None, "pr_view_malformed", "gh pr view headRepository must be an object"
    if not set(head_repo.keys()).issubset(GH_HEAD_REPO_ALLOWED_KEYS) or "name" not in head_repo:
        return None, None, "pr_view_malformed", "gh pr view headRepository has unexpected or missing keys"
    hr_name = head_repo["name"]
    if not _is_clean_str(hr_name) or hr_name.lower() != expected_name.lower():
        return None, None, "pr_head_repository_mismatch", f"gh pr view headRepository.name {hr_name!r} != {expected_name!r}"
    if "nameWithOwner" in head_repo:
        hr_nwo = head_repo["nameWithOwner"]
        if not _is_clean_str(hr_nwo) or hr_nwo.lower() != expected_repo.lower():
            return None, None, "pr_head_repository_mismatch", f"gh pr view headRepository.nameWithOwner {hr_nwo!r} != {expected_repo!r}"
    if "id" in head_repo and not _is_clean_str(head_repo["id"]):
        return None, None, "pr_view_malformed", "gh pr view headRepository.id must be clean non-empty string"

    if not isinstance(head_owner, Mapping):
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner must be an object"
    if not set(head_owner.keys()).issubset(GH_HEAD_OWNER_ALLOWED_KEYS) or "login" not in head_owner:
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner has unexpected or missing keys"
    ho_login = head_owner["login"]
    if not _is_clean_str(ho_login) or ho_login.lower() != expected_owner.lower():
        return None, None, "pr_head_repository_mismatch", f"gh pr view headRepositoryOwner.login {ho_login!r} != {expected_owner!r}"
    if "id" in head_owner and not _is_clean_str(head_owner["id"]):
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner.id must be clean non-empty string"
    if "name" in head_owner and head_owner["name"] is not None and not isinstance(head_owner["name"], str):
        return None, None, "pr_view_malformed", "gh pr view headRepositoryOwner.name must be string or null"

    url_reason, url_detail = _validate_pr_url(pr_url, expected_repo, pr_number)
    if url_reason is not None:
        return None, None, url_reason, url_detail

    return pr_number, pr_url, None, None


def _find_existing_open_pr(
    runner: Optional[RunnerFn],
    *,
    cwd: str,
    repo: str,
    branch: str,
    base_branch: str,
    tip_sha: str,
) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str]]:
    """Resolve a unique open PR, checking every page and detecting a different base."""
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return None, None, None, None
    # Include other base branches so an open PR against the wrong base can be reported.
    result, error = _invoke_runner(
        runner,
        ["gh", "api", f"repos/{repo}/pulls", "--method", "GET", "--paginate", "--slurp",
         "--raw-field", "state=open", "--raw-field", f"head={owner}:{branch}"],
        cwd=cwd,
    )
    if error is not None or result is None or result.returncode != 0:
        return None, None, None, None

    malformed = (None, None, "pr_list_malformed", "invalid pull request list response")
    try:
        pages = json.loads(result.stdout, object_pairs_hook=_no_dup_object_pairs_hook, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return malformed
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return malformed

    candidate = None
    other_base = False
    for pr in (row for page in pages for row in page):
        if not isinstance(pr, dict) or pr.get("state") not in ("open", "closed", "merged"):
            return malformed
        if pr["state"] != "open":
            continue
        head, base = pr.get("head"), pr.get("base")
        if not all(isinstance(ref, dict) and _is_clean_str(ref.get("ref")) for ref in (head, base)):
            return malformed
        head_repo, base_repo = head.get("repo"), base.get("repo")
        if head_repo is None and "repo" in head:
            continue  # The source repository was deleted.
        if not all(isinstance(ref_repo, dict) and _is_clean_str(ref_repo.get("full_name")) for ref_repo in (head_repo, base_repo)):
            return malformed
        if head_repo["full_name"].lower() != repo.lower() or base_repo["full_name"].lower() != repo.lower() or head["ref"] != branch:
            continue
        if base["ref"] != base_branch:
            other_base = True
            continue
        if candidate is not None:
            return None, None, "pr_list_ambiguous", "multiple open PRs match the repository, head and base"
        candidate = pr

    if candidate is None:
        if other_base:
            return None, None, "pr_branch_mismatch", "existing open PR targets a different base branch"
        return None, None, None, None

    pr_number, pr_url = candidate.get("number"), candidate.get("html_url")
    if not _is_strict_int(pr_number) or pr_number < 1:
        return malformed
    raw_head_oid = candidate["head"].get("sha")
    if not _is_clean_str(raw_head_oid) or _normalize_git_sha(raw_head_oid) != tip_sha:
        return None, None, "pr_head_sha_mismatch", "existing open PR head does not match the accepted tip"
    url_reason, url_detail = _validate_pr_url(pr_url, repo, pr_number)
    if url_reason is not None:
        return None, None, url_reason, url_detail
    return pr_number, pr_url, None, None


def _read_created_pr(
    runner: Optional[RunnerFn],
    *,
    cwd: str,
    repo: str,
    branch: str,
    base_branch: str,
    tip_sha: str,
) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str], Optional[int]]:
    result, error = _invoke_runner(
        runner,
        ["gh", "pr", "view", branch, "--repo", repo, "--json", "number,url,state,headRefName,headRefOid,baseRefName,isCrossRepository,headRepository,headRepositoryOwner"],
        cwd=cwd,
    )
    if error is not None or result is None or result.returncode != 0:
        detail = error or (result.stderr.strip() if result else "gh pr view failed")
        return None, None, "pr_view_failed", detail, result.returncode if result else -1
    return (*_validate_gh_pr_view_json(
        result.stdout, expected_repo=repo, expected_branch=branch, expected_base=base_branch, expected_tip=tip_sha,
    ), None)


def verify_head_matches(
    repo_path: Union[str, Path],
    expected_tip: str,
    *,
    main_repo_path: Optional[Union[str, Path]] = None,
    expected_worktree_path: Optional[Union[str, Path]] = None,
    runner: Optional[RunnerFn] = None,
) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Verify live worktree HEAD still points to expected_tip without executing git inside repo_path."""
    del runner
    norm_tip = _normalize_git_sha(expected_tip)
    if norm_tip is None:
        return False, None, "invalid_tip", "expected_tip must be a valid commit SHA"
    wt_git, err, detail = resolve_worktree_git_source(
        Path(repo_path),
        main_repo_path=main_repo_path,
        expected_worktree_path=expected_worktree_path,
    )
    if err is not None or wt_git is None or wt_git.head_sha is None:
        return False, None, "head_unreadable", detail or err or "cannot resolve live worktree HEAD"
    live_head = wt_git.head_sha
    if live_head != norm_tip:
        return (
            False,
            live_head,
            "head_changed_after_accept",
            f"worktree HEAD {live_head} changed after accept of {norm_tip}",
        )
    return True, live_head, None, None

@_ledger_reads_fail_closed(OpenPRResult)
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
    """Push from engine clean repo to explicit trusted push_url and open PR via gh in an empty cwd."""
    del remote  # Never read remote.* from any repo's git config; explicit push_url is required.
    if not isinstance(ledger, Ledger):
        return OpenPRResult(ok=False, reason="missing_accept_record", detail="open_pr requires a Ledger with a bound accept record")

    ts, now_err = _resolve_now_safe(now)
    if now_err is not None or ts is None:
        ev = _record_reject(ledger, reason="invalid_timestamp", timestamp=time.time())
        return OpenPRResult(ok=False, reason="invalid_timestamp", detail=now_err, ledger_event=ev)

    def _reject_early(reason: str, detail: str, **kw: Any) -> OpenPRResult:
        ev = _record_reject(ledger, reason=reason, timestamp=ts, **kw)
        return OpenPRResult(ok=False, reason=reason, detail=_redact_error_text(detail), ledger_event=ev)

    if not isinstance(repo_path, (str, Path)) or not str(repo_path).strip():
        return _reject_early("invalid_worker_path", "repo_path must be a non-empty path")
    if not _is_valid_repo_name(repo):
        return _reject_early("invalid_repo", "repo must be canonical owner/name")
    norm_repo = repo.strip()
    if risk is not None and (not isinstance(risk, str) or risk not in VALID_RISK_LEVELS):
        return _reject_early("invalid_risk", f"invalid risk tier: {risk!r}", repo=norm_repo)
    if not _is_nonempty_str(node) or _has_control_chars(node):
        return _reject_early("missing_accept_record", "open_pr requires a non-empty node id bound to an accept record", repo=norm_repo)
    clean_node = node.strip()
    if not _is_valid_branch_name(branch):
        return _reject_early("invalid_branch", f"invalid branch name: {branch!r}", node=clean_node, repo=norm_repo)
    if branch in PROTECTED_DEFAULT_BRANCHES:
        return _reject_early("protected_branch_forbidden", f"refusing to push default branch {branch!r}", node=clean_node, repo=norm_repo)
    if not _is_valid_branch_name(base_branch):
        return _reject_early("invalid_base_branch", f"invalid base_branch: {base_branch!r}", node=clean_node, repo=norm_repo)
    if branch == base_branch:
        return _reject_early("branch_equals_base", "head branch must differ from base branch", node=clean_node, repo=norm_repo)
    if push_url is None:
        return _reject_early("missing_push_url", "explicit operator-configured push_url is required", node=clean_node, repo=norm_repo)
    if not _is_valid_push_url(push_url):
        return _reject_early("invalid_push_url", "invalid git push_url", node=clean_node, repo=norm_repo)
    clean_push_url = push_url
    cred: Optional[PushCredential] = None
    if push_credential is not None:
        cred, cred_reason = parse_push_credential(push_credential, forbidden_roots=(repo_path,), push_url=clean_push_url)
        if cred_reason is not None or cred is None:
            return _reject_early(cred_reason or "invalid_push_credential", cred_reason or "invalid push_credential", node=clean_node, repo=norm_repo)
    norm_tip = _normalize_git_sha(tip_sha)
    if norm_tip is None:
        return _reject_early("invalid_tip", "tip_sha must be a valid commit SHA", node=clean_node, repo=norm_repo)
    norm_diff = _normalize_sha256(diff_sha256) if diff_sha256 is not None else None
    if diff_sha256 is not None and norm_diff is None:
        return _reject_early("invalid_diff_sha256", "diff_sha256 must be a valid 64-hex SHA-256", node=clean_node, repo=norm_repo, sha=norm_tip)
    if not _is_nonempty_str(title) or not _is_nonempty_str(body):
        return _reject_early("invalid_pr_metadata", "PR title and body must be non-empty", node=clean_node, repo=norm_repo, sha=norm_tip)

    def _fail_pr(
        reason: str,
        detail: str,
        *,
        exit_code: Optional[int] = None,
        void_accept: bool = True,
    ) -> OpenPRResult:
        common = dict(
            node=clean_node, graph=graph, repo=norm_repo, risk=risk, sha=norm_tip,
            diff_sha256=norm_diff, exit_code=exit_code, routing=routing,
        )
        if void_accept:
            led_ev = _record_reject(ledger, reason=reason, timestamp=ts, **common)
        else:
            led_ev = _record_pr_open_failed(ledger, reason=reason, timestamp=ts, **common)
        return OpenPRResult(ok=False, reason=reason, detail=_redact_error_text(detail), branch=branch, base_branch=base_branch, tip_sha=norm_tip, ledger_event=led_ev)

    lock_ctx = ledger.exclusive_lock() if pre_push_check is not None else contextlib.nullcontext()
    with lock_ctx:
        if pre_push_check is not None:
            check_err = pre_push_check()
            if check_err is not None:
                return OpenPRResult(ok=False, reason=check_err, detail="pre-push lock check refused", branch=branch, base_branch=base_branch, tip_sha=norm_tip)

        ledger_events = ledger.read_events()
        bound = dict(repo=norm_repo, node=clean_node, tip_sha=norm_tip, diff_sha256=norm_diff)
        unbound_detail = f"no verifiable accept record in ledger bound to repo={norm_repo!r}, node={clean_node!r}, tip={norm_tip}"
        if not _has_bound_accept_record(ledger_events, **bound):
            return _fail_pr("missing_accept_record", unbound_detail)
        # The open-pr command reads the node's newest writer decision. Read the same one here: a later
        # reject, or a later accept of another revision, leaves this revision without an accept.
        latest = _latest_writer_decision(ledger_events, clean_node)
        if latest is None or not _has_bound_accept_record([latest], **bound):
            return OpenPRResult(ok=False, reason="missing_accept", detail=unbound_detail, branch=branch, base_branch=base_branch, tip_sha=norm_tip)

        if verify_head:
            head_ok, _live_head, head_reason, head_detail = verify_head_matches(repo_path, norm_tip, runner=runner)
            if not head_ok:
                reason, detail = head_reason or "head_changed_after_accept", head_detail or "worktree HEAD changed after accept"
                if pre_push_check is not None:
                    return OpenPRResult(ok=False, reason=reason, detail=detail, branch=branch, base_branch=base_branch, tip_sha=norm_tip)
                return _fail_pr(reason, detail)

        push_repo, clean_roots, push_home = Path(repo_path), [], None
        clean_repos_root = os.path.realpath(str(Path(ledger.state_dir) / "clean-repos"))
        cred_args = ["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"] if cred else []
        try:
            if (os.path.lexists(push_repo / ".git") or os.path.isfile(push_repo / "HEAD")) and not _is_path_within_dir(push_repo, clean_repos_root):
                c_dir, c_home, f_err, f_detail = _ensure_and_fetch_clean_repo(
                    push_repo, state_dir=ledger.state_dir, runner=runner, snapshot_roots=clean_roots,
                    include_source_head=_source_head_is_resolvable(push_repo),
                )
                if f_err is not None or c_dir is None:
                    return _fail_pr("git_push_failed", f_detail or "failed to fetch repo into engine clean repo")
                push_repo, push_home = c_dir, c_home
            if push_home is None:
                push_home = os.path.realpath(tempfile.mkdtemp(prefix="workro-push-home-"))
                clean_roots.append(push_home)
            git_env, env_err = _push_git_env(push_home, cred)
            if env_err is not None or git_env is None:
                return _fail_pr("invalid_push_credential", env_err or "invalid push_credential environment")

            push_res, push_err = _invoke_runner(
                runner,
                ["git", "-C", str(push_repo), "-c", "protocol.ext.allow=never", *cred_args, "push", "--no-verify", "--", clean_push_url, f"{norm_tip}:refs/heads/{branch}"],
                env=git_env,
            )
            if push_err is not None or push_res is None or push_res.returncode != 0:
                return _fail_pr("git_push_failed", push_err or (push_res.stderr.strip() if push_res else "git push failed"), exit_code=push_res.returncode if push_res else -1)

            gh_cwd = os.path.realpath(tempfile.mkdtemp(prefix="workro-gh-"))
            try:
                pr_number, pr_url = None, None
                create_res, create_err = _invoke_runner(
                    runner,
                    ["gh", "pr", "create", "--repo", norm_repo, "--base", base_branch, "--head", branch, "--title", title, "--body", body],
                    cwd=gh_cwd,
                )
                if create_err is not None or create_res is None or create_res.returncode != 0:
                    pr_number, pr_url, reason, detail = _find_existing_open_pr(
                        runner, cwd=gh_cwd, repo=norm_repo, branch=branch, base_branch=base_branch, tip_sha=norm_tip,
                    )
                    if pr_number is None or pr_url is None:
                        return _fail_pr(
                            reason or "gh_pr_create_failed",
                            detail or create_err or (create_res.stderr.strip() if create_res else "gh pr create failed"),
                            exit_code=create_res.returncode if create_res else -1,
                            void_accept=False,
                        )

                ls_res, ls_err = _invoke_runner(
                    runner,
                    ["git", "-C", str(push_repo), "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--heads", "--", clean_push_url, f"refs/heads/{branch}"],
                    env=git_env,
                )
                if ls_err is not None or ls_res is None or ls_res.returncode != 0:
                    return _fail_pr("ls_remote_failed", ls_err or (ls_res.stderr.strip() if ls_res else "git ls-remote failed"), exit_code=ls_res.returncode if ls_res else -1)
                remote_sha, ls_reason, ls_detail = _parse_ls_remote_heads_strict(ls_res.stdout, branch)
                if ls_reason is not None or remote_sha is None:
                    return _fail_pr(ls_reason or "remote_branch_missing", ls_detail or "ls-remote verification failed")
                if remote_sha != norm_tip:
                    return _fail_pr("remote_branch_sha_mismatch", f"remote branch SHA {remote_sha} != expected tip {norm_tip}")

                if pr_number is None:
                    pr_number, pr_url, reason, detail, exit_code = _read_created_pr(
                        runner, cwd=gh_cwd, repo=norm_repo, branch=branch, base_branch=base_branch, tip_sha=norm_tip,
                    )
                    if reason is not None or pr_number is None or pr_url is None:
                        return _fail_pr(
                            reason or "pr_view_malformed",
                            detail if detail is not None else "gh pr view validation failed",
                            exit_code=exit_code,
                            void_accept=False,
                        )
            finally:
                shutil.rmtree(gh_cwd, ignore_errors=True)
        finally:
            for root in clean_roots:
                shutil.rmtree(root, ignore_errors=True)

        try:
            ledger_ev = _build_whitelisted_event(
                "pr_opened", timestamp=ts, node=clean_node, graph=graph, repo=norm_repo, risk=risk,
                sha=norm_tip, diff_sha256=norm_diff, pr_number=pr_number, status="opened", routing=routing,
            )
            ledger.append(ledger_ev)
        except (LedgerError, OSError) as exc:
            return _fail_pr("invalid_ledger_metadata", str(exc), void_accept=False)

        return OpenPRResult(ok=True, branch=branch, base_branch=base_branch, tip_sha=norm_tip, pr_number=pr_number, pr_url=pr_url, ledger_event=ledger_ev)

def _remote_audit_matches(audit, verdict, session, requested, receipt_model):
    """Only reuse a captured audit of this dispatch and its actual diff on a retry."""
    if audit["session"] != session or any(audit[key] != verdict[key] for key in ("repo", "base", "tip", "diff_sha256")):
        return False
    identity = audit["model_identity"]
    if (identity["requested"], identity["served"], identity["swapped"]) != (requested, receipt_model, requested != receipt_model):
        return False
    command = audit["commands"][0]
    return (command["command"] == f"git diff {verdict['base']}..{verdict['tip']}" and command["exit_code"] == 0
            and hashlib.sha256(command["stdout"].encode("utf-8", "surrogatepass")).hexdigest() == verdict["diff_sha256"])


def _report_remote_review_evidence_skip(node, reason):
    print(f"workro: remote review {node!r} evidence skipped ({reason})", file=sys.stderr)


def _normal_remote_reviews(ledger, events, *, node, repo, base, tip, diff):
    """Collect passing reviews for small and normal writers after the remote guard checked the diff."""
    from . import dispatch
    from .scheduler import replay_lineage

    scheduler, error = _remote_review_scheduler(ledger, events)
    if error or not scheduler:
        return {}, None, error
    risk = scheduler.nodes.get(node, {}).get("risk", "normal")
    if risk not in ("small", "normal"):
        return {}, None, None
    lineage = replay_lineage(events, scheduler.review_upstreams)
    writer = lineage.get(node, {})
    if not writer.get("family") or not writer.get("receipt") or writer["submit"].get("repo") != repo:
        return {}, risk, None
    reviews = {}
    for review, upstreams in scheduler.review_upstreams.items():
        if node not in upstreams:
            continue
        state = lineage.get(review, {})
        receipt, family = state.get("receipt"), state.get("family")
        if not receipt or not family or family == writer["family"] or state["submit"].get("repo") != repo:
            continue
        try:
            verdict, _ = dispatch.driver_review(ledger.state_dir, review, receipt, False, repo, base, tip, diff_sha256=diff)
        except (OSError, ValueError):
            continue
        if verdict["verdict"].lower() in PASSING_VERDICTS:
            reviews.setdefault(family, _RemoteReview(review, verdict, state["submit"], receipt, state.get("route_model")))
    return reviews, risk, None


def _remote_review_evidence_sources(reviews):
    from .delivery import _first_canonical_str

    sources = []
    for family, review in sorted(reviews.items()):
        session = _first_canonical_str(review.submit.get("sample_ref"), review.receipt.get("sample_ref"))
        if not session:
            _report_remote_review_evidence_skip(review.node, "no_session")
            continue
        receipt_model = review.receipt.get("model")
        if not _is_clean_str(receipt_model):
            _report_remote_review_evidence_skip(review.node, "no_receipt_model")
            continue
        requested = _first_canonical_str(review.route_model, review.submit.get("model"), receipt_model)
        sources.append((family, review, session, requested, receipt_model))
    return sources


def _stage_remote_reviews(ledger, events, sources, *, risk, bare, runner, timestamp):
    """Store the proving reviews under the PR lock and return their pending ledger events."""
    if any(_has_symlink_component(Path(ledger.state_dir) / "evidence" / name) for name in ("audits", "accepted_reviews")):
        return [], "store_write_failed"
    pending = []
    for family, review, session, requested, receipt_model in sources:
        node, verdict = review.node, review.verdict
        submit, receipt = review.submit, review.receipt
        if infer_family_from_model(receipt_model) != family:
            return [], "invalid_model_identity"
        revision = dict(repo=verdict["repo"], base_sha=verdict["base"], tip_sha=verdict["tip"],
                        diff_sha256=verdict["diff_sha256"])
        binding = dict(**revision, verdict_sha256=_canonical_sha256(verdict), served_family=family, served_model=receipt_model)
        # Record the model source on the intake event alongside the shared review record.
        event = _review_accept_event(
            **binding, node=node, timestamp=timestamp, risk=risk, graph=receipt.get("graph"), feature=receipt.get("feature"),
            attempt=submit["attempt"], fence=submit.get("fence"), routing=receipt, reason="receipt_reported_model",
            rules_digest=_normalize_sha256(receipt.get("rules_digest") or submit.get("rules_digest")),
        )

        # A previous attempt may have stored either file before the ledger append failed.
        audit, audit_sha, _, _ = _load_trusted_audit_record(ledger, node)
        if audit is None or not _remote_audit_matches(audit, verdict, session, requested, receipt_model):
            capture = capture_review_audit(
                ledger=ledger, node=node, session=session, **revision, repo_path=bare,
                requested_model=requested, served_model=receipt_model, runner=runner,
            )
            if not capture.ok or not capture.audit_sha256:
                reason = capture.reason or "missing_audit_record"
                if audit is None:
                    return [], reason
                _report_remote_review_evidence_skip(node, reason)
                continue
            audit_sha = capture.audit_sha256

        record, _, _ = _load_accepted_review_record(ledger, node)
        if (not record or record["session"] != session or record["audit_sha256"] != audit_sha or record["verdict"] != verdict
                or any(record[key] != binding[key] for key in ("verdict_sha256", "served_family", "served_model"))
                or any(record[key] != verdict[key] for key in ("repo", "base", "tip", "diff_sha256"))):
            store_error = _store_accepted_review_record(
                ledger, node=node, **binding, session=session, verdict_doc=verdict, audit_sha256=audit_sha,
            )
            if store_error:
                return [], "store_write_failed"
        latest = next((e for e in reversed(events)
                       if e.get("node") == node and e.get("type") in ("submit", "accept", "reject")), {})
        if latest.get("status") != "accepted" or not _has_bound_reviewer_intake_proof([latest], review_node=node, **binding):
            pending.append(event)
    return pending, None


@_ledger_reads_fail_closed(OpenPRResult)
def open_remote_pr(
    *,
    ledger: Ledger,
    node: str,
    repo: str,
    branch: str,
    base_branch: str,
    base_sha: str,
    tip_sha: str,
    title: str,
    body_file: Union[str, Path],
    push_url: str,
    push_credential: Optional[Union[PushCredential, Mapping[str, Any]]] = None,
    git_cmd: str = "git",
    forbidden_roots: Sequence[Union[str, Path]] = (),
    runner: Optional[RunnerFn] = None,
    now: Optional[float] = None,
) -> OpenPRResult:
    """Open the PR for a remote writer's already-pushed branch, bound to its remote guard accept.

    The remote ref must equal the accepted tip before and after PR creation, and
    the head oid of a created or existing PR must match it too. The ledger lock
    prevents another driver from interleaving the acceptance check and PR recording.
    """
    with ledger.exclusive_lock():
        return _open_remote_pr_locked(ledger=ledger, node=node, repo=repo, branch=branch, base_branch=base_branch, base_sha=base_sha,
                                      tip_sha=tip_sha, title=title, body_file=body_file, push_url=push_url, push_credential=push_credential,
                                      git_cmd=git_cmd, forbidden_roots=forbidden_roots, runner=runner, now=now)

def _open_remote_pr_locked(
    *, ledger: Ledger, node: str, repo: str, branch: str, base_branch: str, base_sha: str, tip_sha: str, title: str,
    body_file: Union[str, Path], push_url: str, push_credential: Optional[Union[PushCredential, Mapping[str, Any]]],
    git_cmd: str, forbidden_roots: Sequence[Union[str, Path]], runner: Optional[RunnerFn], now: Optional[float],
) -> OpenPRResult:
    ts = time.time() if now is None else now
    norm_base, norm_tip = _normalize_git_sha(base_sha), _normalize_git_sha(tip_sha)
    if not (_is_valid_repo_name(repo) and _is_valid_branch_name(branch) and _is_valid_branch_name(base_branch)) or branch in PROTECTED_DEFAULT_BRANCHES or branch == base_branch:
        return OpenPRResult(ok=False, reason="invalid_branch", detail="invalid repo, branch or base branch")
    if norm_base is None or norm_tip is None:
        return OpenPRResult(ok=False, reason="invalid_tip", detail="base and tip must be commit SHAs")
    if push_url is None or not _is_valid_push_url(push_url):
        return OpenPRResult(ok=False, reason="invalid_push_url", detail="invalid git push_url")
    events, l_reason, l_detail = _safe_read_ledger_events(ledger)
    if l_reason is not None or events is None:
        return OpenPRResult(ok=False, reason=l_reason or "corrupt_ledger", detail=l_detail or "corrupt ledger")
    acc = find_remote_accept(events, node=node, repo=repo, base_sha=norm_base, tip_sha=norm_tip)
    if acc is None:
        return OpenPRResult(ok=False, reason="missing_accept_record", detail="no remote guard accept bound to this node, repo and tip")
    acc_idx = max(i for i, e in enumerate(events) if e is acc)
    diff = acc.get("diff_sha256")
    revision = dict(node=node, repo=repo, base=norm_base, tip=norm_tip, diff=diff)
    reviews, review_error = _proving_remote_reviews(ledger, events, **revision)
    # Only high-risk reviews require blind roles and come directly from the guard.
    review_risk = "high"
    if not review_error and not reviews:
        reviews, review_risk, review_error = _normal_remote_reviews(ledger, events, **revision)
    if review_error:
        return OpenPRResult(ok=False, reason=review_error, detail="missing distinct passing high-risk reviews")
    prior_pr = find_remote_pr_opened(events, after=acc_idx, node=node, repo=repo, tip_sha=norm_tip)
    if prior_pr is not None:
        return _prior_pr_outcome(prior_pr, repo)
    common = dict(node=node, node_type="implement", repo=repo, commit=norm_base, sha=norm_tip, diff_sha256=diff, attempt=acc.get("attempt"), fence=acc.get("fence"))

    def _fail(reason: str, detail: str, *, void_accept: bool, exit_code: Optional[int] = None) -> OpenPRResult:
        rec = _record_reject if void_accept else _record_pr_open_failed
        led_ev = rec(ledger, reason=reason, timestamp=ts, exit_code=exit_code, **common)
        return OpenPRResult(ok=False, reason=reason, detail=_redact_error_text(detail), branch=branch, base_branch=base_branch, tip_sha=norm_tip, ledger_event=led_ev)

    tmp = os.path.realpath(tempfile.mkdtemp(prefix="workro-remote-pr-"))
    try:
        cred: Optional[PushCredential] = None
        if push_credential is not None:
            cred, cred_reason = parse_push_credential(push_credential, forbidden_roots=(*forbidden_roots, tmp), push_url=push_url)
            if cred_reason is not None or cred is None:
                return OpenPRResult(ok=False, reason=cred_reason or "invalid_push_credential", detail="invalid push_credential")
        cred_args = ["-c", f"credential.https://{cred.host}.helper=", "-c", f"credential.https://{cred.host}.helper={cred.helper}"] if cred else []
        home, gh_cwd = os.path.join(tmp, "home"), os.path.join(tmp, "gh")
        os.mkdir(home, 0o700)
        os.mkdir(gh_cwd, 0o700)
        git_env, env_err = _push_git_env(home, cred)
        if env_err is not None or git_env is None:
            return OpenPRResult(ok=False, reason="invalid_push_credential", detail=env_err or "invalid push_credential environment")
        git_env["GIT_CEILING_DIRECTORIES"] = tmp

        def _remote_sha() -> Tuple[Optional[str], Optional[str], str]:
            res, err = _invoke_runner(runner, [git_cmd, "-c", "protocol.ext.allow=never", *cred_args, "ls-remote", "--heads", "--", push_url, f"refs/heads/{branch}"], cwd=home, env=git_env)
            if err is not None or res is None or res.returncode != 0:
                return None, "ls_remote_failed", err or (res.stderr.strip() if res else "git ls-remote failed")
            sha, reason, detail = _parse_ls_remote_heads_strict(res.stdout, branch)
            return sha, reason, detail or ""

        pr_number, pr_url = None, None
        for phase in ("before", "after"):
            if phase == "after":
                create_res, create_err = _invoke_runner(runner, ["gh", "pr", "create", "--repo", repo, "--base", base_branch, "--head", branch, "--title", title, "--body-file", str(body_file)], cwd=gh_cwd)
                if create_err is not None or create_res is None or create_res.returncode != 0:
                    pr_number, pr_url, reason, detail = _find_existing_open_pr(
                        runner, cwd=gh_cwd, repo=repo, branch=branch, base_branch=base_branch, tip_sha=norm_tip,
                    )
                    if pr_number is None or pr_url is None:
                        return _fail(
                            reason or "gh_pr_create_failed",
                            detail or create_err or (create_res.stderr.strip() if create_res else "gh pr create failed"),
                            void_accept=False,
                            exit_code=create_res.returncode if create_res else -1,
                        )
            remote_sha, ls_reason, ls_detail = _remote_sha()
            if ls_reason is not None or remote_sha is None:
                return _fail(ls_reason or "remote_branch_missing", ls_detail or "ls-remote verification failed", void_accept=False)
            if remote_sha != norm_tip:
                return _fail("remote_branch_sha_mismatch", f"remote branch SHA {remote_sha} != accepted tip {norm_tip} ({phase} gh pr create)", void_accept=True)
        if pr_number is None:
            pr_number, pr_url, reason, detail, exit_code = _read_created_pr(
                runner, cwd=gh_cwd, repo=repo, branch=branch, base_branch=base_branch, tip_sha=norm_tip,
            )
            if reason is not None or pr_number is None or pr_url is None:
                return _fail(
                    reason or "pr_view_malformed",
                    detail if detail is not None else "gh pr view validation failed",
                    void_accept=reason == "pr_head_sha_mismatch",
                    exit_code=exit_code,
                )
        pending = []
        sources = _remote_review_evidence_sources(reviews)
        if sources:
            from .cursor_cloud import _fetched_bare

            # The writer guard has discarded its scratch repo. Capture a real audit of the same pinned diff.
            try:
                with _fetched_bare(git_cmd, push_url, branch, norm_tip, tmp, forbidden_roots, runner,
                                   DEFAULT_CMD_TIMEOUT_S, push_credential=cred) as (bare, _, _, run, fetch_error):
                    if fetch_error:
                        return _fail("review_fetch_failed", "failed to fetch the accepted review revision", void_accept=False)
                    pending, error = _stage_remote_reviews(
                        ledger, events, sources, risk=review_risk, bare=bare,
                        runner=lambda argv, **_: run(*argv[1:])[0], timestamp=ts,
                    )
                    if error:
                        return _fail(error, "failed to store accepted review evidence", void_accept=False)
            except (LedgerError, OSError) as exc:
                return _fail("store_write_failed", exc.__class__.__name__, void_accept=False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        ev = _build_whitelisted_event("pr_opened", timestamp=ts, node=node, node_type="implement", repo=repo, commit=norm_base, sha=norm_tip, diff_sha256=diff, pr_number=pr_number, status="opened")
        if pending:
            ledger.append_many([*pending, ev])
        else:
            ledger.append(ev)
    except (LedgerError, OSError) as exc:
        return OpenPRResult(ok=False, reason="ledger_write_failed", detail=exc.__class__.__name__, branch=branch, base_branch=base_branch, tip_sha=norm_tip)
    return OpenPRResult(ok=True, branch=branch, base_branch=base_branch, tip_sha=norm_tip, pr_number=pr_number, pr_url=pr_url, ledger_event=ev)

__all__ = [name for name in globals() if not name.startswith("__")]
