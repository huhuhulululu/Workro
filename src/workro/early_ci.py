"""Open the pull request of a writer that is not local before its reviews, so that CI runs beside them.

GitHub holds the whole state: one engine branch and its open pull request. A step that fails there prints one line
and never ends the run."""
from __future__ import annotations

import json
import sys
import time

from . import accept, dispatch
from .ledger import Ledger, LedgerError

WORKFLOWS = ".github/workflows/"
DELIVERY_PAUSES_S = (1.0, 3.0)  # between the three tries of a delivery
BODY = "评审仍在进行，任何人都不得合并这个 PR。\n\nThe reviews still run. Nobody may merge this pull request.\n"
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
    """Return (number, head commit) of a pull request, or None when the row is malformed."""
    try:
        number, head = row["number"], accept._normalize_git_sha(row["head"]["sha"])
    except (KeyError, TypeError):
        return None
    return (number, head) if type(number) is int and number > 0 and head else None


class EarlyPullRequest:
    """The one early pull request of a run."""

    def __init__(self, env, policy, *, repo, base_branch, title, allowed_files, state_dir, writer):
        entry = (policy.get("repos") or {}).get(repo)
        self.enabled = (env.get("WORKRO_CI_OBSERVE") == "once" and isinstance(entry, dict)
                        and "no_self_merge" not in entry and not covers_workflows(allowed_files))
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
            self._publish(tip)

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
        if self._publish(tip, DELIVERY_PAUSES_S) is False:
            self._close()
            return writer_branch
        # An unread branch may hold the accepted commit. Closing would cancel its CI and block the commit for good.
        return self.branch

    def finish(self, branch, pr_url, body_file):
        """Replace the fixed text with the generated delivery text."""
        if self.enabled and branch == self.branch:
            _, error = _gh(f"repos/{self.repo}/pulls/{pr_url.rsplit('/', 1)[-1]}", "--method", "PATCH",
                           "-F", f"body=@{body_file}")
            if error:
                _report("update pull request text", error)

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

    def _publish(self, tip, pauses=()):
        """Bring the branch to tip and make sure that it has an open pull request.

        Return True when the branch is at tip, False when it is known not to be, and None when that is unknown."""
        tip, at_tip, failure = accept._normalize_git_sha(tip), None, None
        for wait in (0, *pauses):
            if wait:
                pause(wait)
            moved, failure = self._advance(tip)
            if moved:
                at_tip = True
                found, failure = self._find_or_open()
                self.number = found[0] if found else None
                if found and found[1] == tip:
                    break
                # GitHub shows a moved head on the pull request a little later, so a delivery looks again.
            elif at_tip is not True and (moved is False or failure[0] != _READ):
                at_tip = moved
        if failure:
            _report(*failure)
        return at_tip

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
            rows = [row for row in rows if row["state"] == "open" and row["head"]["ref"] == self.branch]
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
