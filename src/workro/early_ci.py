"""Open the pull request of a writer that is not local before its reviews, so that CI runs beside them.

GitHub holds the whole state: one engine branch and its open pull request. A step that fails there prints one line
and never ends the run."""
from __future__ import annotations

from fnmatch import fnmatchcase
import json
import re
import string
import sys
import time

from . import accept, dispatch
from .ledger import Ledger, LedgerError

WORKFLOWS = ".github/workflows/"
DELIVERY_PAUSES_S = (1.0, 3.0)  # between the three tries of a delivery
BODY = "评审仍在进行，任何人都不得合并这个 PR。\n\nThe reviews still run. Nobody may merge this pull request.\n"
_READ = "read branch"
pause = time.sleep


def _example(segment):
    """A literal file or directory name that the glob segment matches."""
    def member(match):
        glob = match.group().replace("[^", "[!", 1)
        return next((ch for ch in string.ascii_letters + string.digits if fnmatchcase(ch, glob)), match.group(1)[:1])

    return re.sub(r"\[[!^]?(\]?[^\]]*)\]", member, segment).replace("*", "x").replace("?", "x")


def covers_workflows(allowed_files):
    """True when an allowed file or pattern covers a file below .github/workflows."""
    for pattern in allowed_files:
        parts = [_example(part) for part in pattern.rstrip("/").split("/") if part != "**"]
        names = ["x.yml", "x.yaml", *("/".join(parts[index:]) for index in range(len(parts)))]
        if any(accept.path_within_owned_files(WORKFLOWS + name, [pattern]) for name in names):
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

    def before_review(self, remote, tip):
        """Show a revision that is not local to CI. A local one ends an earlier early pull request."""
        rows = self._undelivered_rows()
        if rows is None:
            return
        if remote:
            self._publish(tip)
        elif self._had_remote_writer(rows):
            self._close()

    def stop(self):
        """Close the pull request because the run stops for a person."""
        rows = self._undelivered_rows()
        if rows is not None and self._had_remote_writer(rows):
            self._close()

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

    def _undelivered_rows(self):
        """The ledger rows of the writer, or None when there must be no early step."""
        if not self.enabled:
            return None
        try:
            rows = [row for row in Ledger(self.state_dir).read_events() if row.get("node") == self.writer]
        except (LedgerError, OSError, ValueError) as exc:
            _report("read ledger", type(exc).__name__)
            return None
        return None if any(row.get("type") in ("accept", "pr_opened") for row in rows) else rows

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
