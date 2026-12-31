"""Open the pull request of a writer that is not local before its reviews, so that CI runs beside them.

GitHub holds the whole state: one engine branch and its open pull request. A step that fails there prints one line
and never ends the run."""
from __future__ import annotations

from collections.abc import Sequence
from functools import partial
import json
import os
import shutil
import sys
import time
import urllib.parse

from . import accept, dispatch, policy
from .ledger import Ledger, LedgerError

WORKFLOWS = ".github/workflows/"
DELIVERY_PAUSES_S = (1.0, 3.0)  # between the three tries of a delivery
BODY = "评审仍在进行，任何人都不得合并这个 PR。\n\nThe reviews still run. Nobody may merge this pull request.\n"
LABELS = ("workro:review-in-progress", "DO NOT MERGE")  # on the pull request while its reviews run
_READ = "read branch"
pause = time.sleep


def covers_workflows(allowed_files):
    """True when an allowed file or pattern covers a file below .github/workflows."""
    if accept.path_within_owned_files(WORKFLOWS + "ci.yml", allowed_files):
        return True
    # Intersect narrower scopes with all descendants using the same matcher as acceptance.
    # The first * requires at least one segment below the directory. ** alone can match zero.
    for entry in allowed_files:
        pattern, error = accept._validate_owned_pattern(entry)
        if not error and accept.paths_overlap(pattern, WORKFLOWS + "*/**"):
            return True
    return False


def _report(step, detail):
    text = " ".join(accept._redact_error_text(detail or "no answer").split())[:300]
    print(f"workro early pull request: {step} failed: {text}", file=sys.stderr)


def _gh(*args):
    """Return (answer, None) or (None, error) of one gh api call."""
    result, error = accept._invoke_runner(None, ["gh", "api", *args])
    if error is not None or result is None:
        return None, error or "no answer"
    if result.returncode != 0:
        return None, result.stderr.strip() or f"gh ended with code {result.returncode}"
    try:
        return json.loads(result.stdout), None
    except (ValueError, RecursionError):
        return None, "unreadable answer"


def _pull(row):
    """Return (number, head commit, draft) of a pull request, or None when the row is malformed."""
    try:
        number, head, draft = row["number"], accept._normalize_git_sha(row["head"]["sha"]), row["draft"]
    except (KeyError, TypeError):
        return None
    return (number, head, draft) if type(number) is int and number > 0 and head and type(draft) is bool else None


def _early_pr_env_enabled(env):
    """On unless WORKRO_EARLY_PR is set. A set value turns it on only as on, 1 or true."""
    if "WORKRO_EARLY_PR" not in env:
        return True
    val = env["WORKRO_EARLY_PR"]
    return isinstance(val, str) and val.strip().lower() in ("on", "1", "true")


class EarlyPullRequest:
    """The one early pull request of a run."""

    def __init__(self, env, policy_doc, *, repo, base_branch, title, allowed_files, state_dir, writer, data_level=None):
        # The commit leaves the machine early only when the run and the repository policy are both normal.
        self.enabled = False
        if _early_pr_env_enabled(env) and data_level == "normal":
            decision = policy.classify_repo_policy(repo, policy_doc)
            if decision.ok and decision.policy_level == "normal":
                entry = policy_doc["repos"].get(repo)
                self.enabled = (isinstance(entry, dict) and "no_self_merge" not in entry
                                and not covers_workflows(allowed_files))
        self.repo, self.base_branch, self.title = repo, base_branch, title
        self.state_dir, self.writer = state_dir, writer
        self.branch = dispatch.default_branch_for_node(writer) + "-pr"
        self.number = None  # The open pull request, known only when before_review left the branch at its commit.

    def before_review(self, remote, tip):
        """Show a revision that is not local to CI. A local one ends an earlier early pull request."""
        self.number = None
        if not remote:
            self.stop()
            return
        if not self.enabled:
            return
        rows = self._unopened_rows()
        if rows is not None and not any(row.get("type") == "accept" for row in rows):
            self._publish(tip, apply_labels=True)

    def stop(self):
        """Close an undelivered remote PR on a local handoff or a stop for a person."""
        if not self.enabled:
            return
        rows = self._unopened_rows()
        if not rows or not self._had_remote_writer(rows):
            return
        # A head mismatch records a reject that voids the earlier accept.
        latest = next((row["type"] for row in reversed(rows) if row.get("type") in ("accept", "reject", "submit")), None)
        if latest != "accept":
            self._close()

    def verify_before_review(
        self,
        history,
        submit,
        tip,
        branch,
        decision_path,
        no_rework,
        *,
        remote,
        state,
        state_path,
        verify_commands,
        repo_key,
        expected_base,
        allowed_files,
        timeout_s,
        scoped_config,
        load_commands,
        check_pin,
        load_groups=None,
        writer_worktree=None,
        git_cmd="git",
        runner=None,
    ):
        """Run pinned verification before reviews so red commits rework without burning review calls.

        Returns None when verification passes (or is skipped for already-approved/accepted tips,
        absent verify commands, or stub non-git local worktrees), else returns (red_tip, feedback)
        from accept.rework_verify_failure (or raises ReviewRejected / ReviewNeedsHuman).
        """
        from . import exec_local

        if state.get("approved_tip") == tip:
            return None
        try:
            evs = history.read_events()
        except (LedgerError, OSError, ValueError):
            evs = []
        norm_tip = accept._normalize_git_sha(tip)
        norm_base = accept._normalize_git_sha(expected_base)
        if norm_base and norm_tip and accept.find_remote_accept(
            evs, node=self.writer, repo=repo_key, base_sha=norm_base, tip_sha=norm_tip
        ) is not None:
            return None
        if not remote:
            if not (
                writer_worktree
                and os.path.isdir(writer_worktree)
                and os.path.lexists(os.path.join(writer_worktree, ".git"))
            ):
                return None

        subs = [
            e for e in evs
            if e.get("node") == self.writer and e.get("type") == "submit" and e.get("status") == "submitted"
        ]
        last = subs[-1] if subs else {}
        base = accept._normalize_git_sha(subs[0].get("sha")) if subs else None

        def _record_and_rework(res):
            accept.record_remote_accept_decision(
                history,
                node=self.writer,
                repo=repo_key,
                attempt=last.get("attempt"),
                fence=last.get("fence"),
                result=res,
                timestamp=time.time(),
            )
            if decision_path is not None:
                try:
                    exec_local._atomic_write_bytes(
                        str(decision_path),
                        (json.dumps(res.decision, sort_keys=True) + "\n").encode("utf-8"),
                    )
                except (OSError, exec_local.ExecLocalError):
                    pass
            check_pin()
            return accept.rework_verify_failure(
                history,
                self.writer,
                submit,
                tip,
                branch,
                res,
                decision_path,
                no_rework,
                state=state,
                state_path=state_path,
                verify_commands=verify_commands,
            )

        with scoped_config() as scoped:
            cmds = load_commands(scoped)
            explicit_groups = load_groups(scoped) if load_groups is not None else None
            if not cmds and not explicit_groups:
                return None
            if base is None or norm_base != base:
                return _record_and_rework(accept._remote_decision("base_mismatch", base_sha=base, tip_sha=norm_tip))
            if norm_tip is None:
                return _record_and_rework(accept._remote_decision("invalid_sha", base_sha=base))
            if not accept._is_valid_repo_name(repo_key):
                return _record_and_rework(accept._remote_decision("invalid_repo", base_sha=base, tip_sha=norm_tip))
            if remote and not exec_local._is_valid_branch_name(branch):
                return _record_and_rework(accept._remote_decision("invalid_branch", base_sha=base, tip_sha=norm_tip))
            if isinstance(allowed_files, (str, bytes)) or not isinstance(allowed_files, Sequence):
                return _record_and_rework(accept._remote_decision("missing_allowed_files", base_sha=base, tip_sha=norm_tip))
            if isinstance(cmds, (str, bytes)) or not isinstance(cmds, Sequence):
                return _record_and_rework(accept._remote_decision("verify_command_invalid", base_sha=base, tip_sha=norm_tip))
            if explicit_groups is not None and (isinstance(explicit_groups, (str, bytes)) or not isinstance(explicit_groups, Sequence)):
                return _record_and_rework(accept._remote_decision("verify_command_invalid", base_sha=base, tip_sha=norm_tip))
            overall_timeout_s = accept._finite_float_or_none(timeout_s)
            if overall_timeout_s is None or overall_timeout_s <= 0:
                return _record_and_rework(accept._remote_decision("invalid_timeout", base_sha=base, tip_sha=norm_tip))

            _, _, high_risk = accept._remote_review_context(
                history, evs, node=self.writer, repo=repo_key, base=base, tip=norm_tip
            )
            deadline = time.monotonic() + overall_timeout_s
            eff_config_dir = exec_local.resolve_config_dir(scoped)
            verify_timeout_s = None
            try:
                accept_pol = exec_local.read_config_object(eff_config_dir / "accept-policy.json")
            except exec_local.ConfigFileError as exc:
                if exc.kind != "missing":
                    return _record_and_rework(accept._remote_decision("invalid_timeout", base_sha=base, tip_sha=norm_tip))
                accept_pol = None
            if accept_pol is not None:
                verify_timeout_s, to_reason, _ = accept._extract_verify_timeout_s(accept_pol, expected_repo=repo_key)
                if to_reason is not None and (high_risk or to_reason != "missing_repo_policy"):
                    return _record_and_rework(accept._remote_decision("invalid_timeout", base_sha=base, tip_sha=norm_tip))
            effective_verify_groups = exec_local._resolve_remote_verify_groups(
                accept_pol, repo_key, cmds, explicit_groups
            )

            if remote:
                try:
                    cfg = exec_local.load_local_exec_config(config_dir=scoped)
                except exec_local.ExecLocalError:
                    return _record_and_rework(accept._remote_decision("scratch_unavailable", base_sha=base, tip_sha=norm_tip))
                repo_path = cfg.repos.get(repo_key)
                if not repo_path:
                    return _record_and_rework(accept._remote_decision("scratch_unavailable", base_sha=base, tip_sha=norm_tip))
                forbidden = tuple(r for r in (repo_path, *cfg.repos.values()) if r)
                scratch_root = None
                try:
                    scratch_root, cwd, err = exec_local._materialize_review_scratch(
                        history.state_dir, cfg, repo_key, repo_path, branch, norm_tip,
                        runner or exec_local.default_runner, overall_timeout_s, for_accept=True,
                    )
                    if err in accept.GIT_NO_ANSWER_REASONS:
                        return _record_and_rework(accept._remote_decision(err, base_sha=base, tip_sha=norm_tip))
                    if err is not None or cwd is None or scratch_root is None:
                        reason = "tip_mismatch" if err == "review_scratch_tip_mismatch" else "scratch_unavailable"
                        return _record_and_rework(accept._remote_decision(reason, base_sha=base, tip_sha=norm_tip))
                    verify_home = os.path.join(scratch_root, "verify-home")
                    verify_tmp = os.path.join(scratch_root, "verify-tmp")
                    try:
                        os.mkdir(verify_home, 0o700)
                        os.mkdir(verify_tmp, 0o700)
                        fetch_head = os.path.join(cwd, ".git", "FETCH_HEAD")
                        if os.path.lexists(fetch_head):
                            os.unlink(fetch_head)
                    except OSError:
                        return _record_and_rework(accept._remote_decision("scratch_unavailable", base_sha=base, tip_sha=norm_tip))
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _record_and_rework(accept._remote_decision("verify_timeout", base_sha=base, tip_sha=norm_tip))
                    verify_env = {**exec_local._scratch_isolation_env(scratch_root, verify_home), "TMPDIR": verify_tmp}
                    res = accept.guard_remote_snapshot(
                        cwd,
                        base_sha=base,
                        tip_sha=norm_tip,
                        allowed_files=allowed_files,
                        verify_commands=cmds,
                        env=verify_env,
                        timeout_s=remaining,
                        verify_timeout_s=verify_timeout_s,
                        git_cmd=cfg.git_cmd,
                        git_runner=exec_local._adapt_accept_runner(runner) if runner is not None else None,
                        high_risk_check=None if high_risk else partial(accept.high_risk_path_refusal, accept_pol, repo_key),
                        verify_groups=effective_verify_groups,
                    )
                finally:
                    if scratch_root is not None:
                        exec_local._rmtree_scratch(scratch_root, history.state_dir, forbidden_roots=forbidden)
            else:
                tmp_root = None
                try:
                    tmp_root, cwd, clean_home, snap_err = accept._create_pinned_snapshot(
                        writer_worktree,
                        norm_tip,
                        base_sha=base,
                        timeout_s=min(overall_timeout_s, accept.DEFAULT_VERIFY_TIMEOUT_S),
                    )
                    if snap_err is not None or cwd is None or clean_home is None or tmp_root is None:
                        reason = "base_not_ancestor" if (snap_err is not None and snap_err.reason == "base_not_ancestor") else "scratch_unavailable"
                        return _record_and_rework(accept._remote_decision(reason, base_sha=base, tip_sha=norm_tip))
                    verify_tmp = os.path.join(tmp_root, "verify-tmp")
                    try:
                        os.mkdir(verify_tmp, 0o700)
                    except OSError:
                        return _record_and_rework(accept._remote_decision("scratch_unavailable", base_sha=base, tip_sha=norm_tip))
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return _record_and_rework(accept._remote_decision("verify_timeout", base_sha=base, tip_sha=norm_tip))
                    verify_env = {**exec_local._scratch_isolation_env(tmp_root, clean_home), "TMPDIR": verify_tmp}
                    res = accept.guard_remote_snapshot(
                        cwd,
                        base_sha=base,
                        tip_sha=norm_tip,
                        allowed_files=allowed_files,
                        verify_commands=cmds,
                        env=verify_env,
                        timeout_s=remaining,
                        verify_timeout_s=verify_timeout_s,
                        git_cmd=git_cmd,
                        high_risk_check=None if high_risk else partial(accept.high_risk_path_refusal, accept_pol, repo_key),
                        verify_groups=effective_verify_groups,
                    )
                finally:
                    if tmp_root is not None:
                        shutil.rmtree(tmp_root, ignore_errors=True)

        if res.accepted:
            return None
        return _record_and_rework(res)

    def accept_revision(self, history, submit, tip, *args, remote, expected_base, **kwargs):
        """Re-run the guard on resume. Only a still-bound accept without a recorded PR can resume delivery.

        This holds in every repository, also where no early pull request is allowed."""
        try:
            return accept.accept_revision(history, self.writer, submit, tip, *args, remote=remote,
                                          expected_base=expected_base, **kwargs)
        except accept.ReviewRejected as exc:
            if not remote or str(exc) != f"remote accept guard refused {self.writer}: already_accepted":
                raise
            rows = self._unopened_rows()
            if not rows or not accept.find_remote_accept(rows, node=self.writer, repo=self.repo,
                                                         base_sha=expected_base, tip_sha=tip):
                raise
            return None

    def deliver(self, writer_branch, tip):
        """Return the branch whose pull request delivers the accepted commit."""
        if not self.enabled:
            return writer_branch
        at_tip = self._publish(tip, DELIVERY_PAUSES_S, apply_labels=False)
        if self.number is not None:
            return self.branch
        if at_tip is False:
            self._close()
            return writer_branch
        # An unread branch may hold the accepted commit, so it stays open. Its pull request is not confirmed, so
        # the delivery must not take it over either: it could be a draft, which CI skips.
        raise accept.ReviewRejected(f"early pull request of {self.writer} is not confirmed; "
                                    "delivery stopped with the branch and the pull request untouched")

    def finish(self, branch, pr_url, body_file):
        """Replace the fixed text with the generated delivery text and take the review labels off."""
        if not self.enabled or branch != self.branch:
            return
        number = pr_url.rsplit("/", 1)[-1] if isinstance(pr_url, str) else ""
        if not (number.isascii() and number.isdecimal() and int(number) > 0):
            _report("update pull request text", "unreadable pull request number")
            return
        _, error = _gh(f"repos/{self.repo}/pulls/{number}", "--method", "PATCH", "-F", f"body=@{body_file}")
        if error:
            _report("update pull request text", error)
        for label in LABELS:
            _, error = _gh(f"repos/{self.repo}/issues/{number}/labels/{urllib.parse.quote(label, safe='')}",
                           "--method", "DELETE")
            if error and "HTTP 404" not in error:  # 404: the label is already off
                _report("remove pull request label", error)

    def _unopened_rows(self):
        """The writer's ledger rows until delivery records a PR, or None after that or when unreadable."""
        try:
            rows = [row for row in Ledger(self.state_dir).read_events() if row.get("node") == self.writer]
        except (LedgerError, OSError, ValueError) as exc:
            _report("read ledger", type(exc).__name__)
            return None
        return None if any(row.get("type") == "pr_opened" for row in rows) else rows

    @staticmethod
    def _had_remote_writer(rows):
        return any(row.get("type") == "route" and row.get("placement") not in (None, "", "local") for row in rows)

    def _publish(self, tip, pauses=(), *, apply_labels=False):
        """Bring the branch to tip and make sure that it has an open pull request that is no draft.

        Set self.number only for such a pull request at tip. Return True when the branch is at tip, False when the
        branch or its pull request is known to be unusable, and None when that is unknown."""
        tip, at_tip, failure, stale = accept._normalize_git_sha(tip), None, None, False
        for wait in (0, *pauses):
            if wait:
                pause(wait)
            self.number, stale = None, False
            moved, failure = self._advance(tip)
            if moved:
                at_tip = True
                found, failure = self._find_or_open()
                if not found:
                    continue
                if found[2]:  # CI skips a draft.
                    at_tip, failure = False, ("open pull request", "existing pull request is draft")
                    break
                if found[1] == tip:
                    self.number, failure = found[0], None
                    if apply_labels:
                        self._apply_labels(found[0])
                    break
                # GitHub shows a moved head on the pull request a little later, so a delivery looks again.
                stale, failure = True, ("verify pull request head", f"expected {tip}, got {found[1]}")
            elif at_tip is not True and (moved is False or failure[0] != _READ):
                at_tip = moved
        if stale:
            at_tip = False
        if failure:
            _report(*failure)
        return at_tip

    def _apply_labels(self, number):
        """Put the review labels on the pull request. A failure prints one line and changes nothing else."""
        def add():
            return _gh(f"repos/{self.repo}/issues/{number}/labels", "--method", "POST",
                       *(arg for label in LABELS for arg in ("-f", f"labels[]={label}")))[1]
        error = add()
        if error:
            for label in LABELS:  # A label that already exists answers HTTP 422, and the second try decides.
                _gh(f"repos/{self.repo}/labels", "--method", "POST", "-f", f"name={label}")
            error = add()
        if error:
            _report("label pull request", error)

    def _advance(self, tip):
        """One try. Return (at tip, failure), with None in place of a bool when the commit of the branch is unknown."""
        held, error = self._read()
        if error:
            return None, (_READ, error)
        if held == tip:
            return True, None
        if held is None:
            step = "create branch"
            _, error = _gh(f"repos/{self.repo}/git/refs", "--method", "POST",
                           "-f", f"ref=refs/heads/{self.branch}", "-f", f"sha={tip}")
        else:
            step = "move branch"
            _, error = _gh(f"repos/{self.repo}/git/refs/heads/{self.branch}", "--method", "PATCH",
                           "-f", f"sha={tip}", "-F", "force=false")
        if not error:
            return True, None
        # A write without an answer can still have landed.
        held, unread = self._read()
        if held == tip:
            return True, None
        return (None if unread else False), (step, error)

    def _read(self):
        """Return (commit, error). Both are None when the branch does not exist."""
        doc, error = _gh(f"repos/{self.repo}/git/ref/heads/{self.branch}")
        if error:
            return None, None if "HTTP 404" in error else error
        try:
            held = accept._normalize_git_sha(doc["object"]["sha"])
        except (KeyError, TypeError):
            held = None
        return held, None if held else "unreadable answer"

    def _find(self):
        """Return (pull request, error). Both are None when no pull request of the branch is open."""
        rows, error = _gh(f"repos/{self.repo}/pulls", "--method", "GET", "-f", "state=open",
                          "-f", f"head={self.repo.split('/', 1)[0]}:{self.branch}", "-f", f"base={self.base_branch}")
        if error:
            return None, error
        try:
            rows = [row for row in rows if row["state"] == "open" and row["head"]["ref"] == self.branch
                    and row["base"]["ref"] == self.base_branch]
        except (KeyError, TypeError):
            return None, "unreadable answer"
        if not rows:
            return None, None
        found = _pull(rows[0])
        return found, None if found else "unreadable answer"

    def _find_or_open(self):
        found, error = self._find()
        if error:
            return None, ("look up pull request", error)
        if found:
            return found, None
        doc, error = _gh(f"repos/{self.repo}/pulls", "--method", "POST", "-f", f"title={self.title}",
                         "-f", f"head={self.branch}", "-f", f"base={self.base_branch}", "-f", f"body={BODY}",
                         "-F", "draft=false")
        found = None if error else _pull(doc)
        return found, None if found else ("open pull request", error or "unreadable answer")

    def _close(self):
        found, error = self._find()
        if found:
            _, error = _gh(f"repos/{self.repo}/pulls/{found[0]}", "--method", "PATCH", "-f", "state=closed")
        if error:
            _report("close pull request", error)
