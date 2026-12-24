"""Offer the next signed pull request of a run to other calls of ship."""

import contextlib
from pathlib import Path
import re
import sys

from . import batch_proof, entry, ship
from .accept_core import _canonical_json_bytes, _canonical_sha256


def _remove(path):
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _warn(line):
    with contextlib.suppress(OSError, ValueError):
        print(f"workro go: {line}", file=sys.stderr)


class Queue:
    def __init__(self, journal, deps):
        self.repo, self.deps = journal["repo"], deps
        self.paths, self.current = {}, None
        try:
            args = ship.parse_args(["--repo", self.repo, "--batch", "."])
            directory = Path(ship.resolve_state_dir(args.state_dir)) / _canonical_sha256(self.repo.lower()) / "queue"
            if directory.is_symlink() or directory.parent.is_symlink():
                return
            # A resume can find a landing before it ever publishes the file left by a killed run.
            for child in journal["children"]:
                head = child["head"]
                if isinstance(head, str) and ship.SHA.fullmatch(head):
                    self.paths[head] = directory / f"{head}.json"
        except (OSError, ValueError, RuntimeError):
            pass

    def clear(self):
        for path in self.paths.values():
            _remove(path)

    def withdraw(self, head):
        # A later retry of this head in the same phase must also go alone.
        if path := self.paths.pop(head, None):
            _remove(path)

    def landed(self, batch):
        """Remove the files of all members, so that each of them looks for its landing on its next try."""
        for path in batch.values():
            _remove(path)

    def taken(self, head):
        """Tell whether another run removed the file that this run published for the head."""
        if head not in self.paths or not self.current or self.current["head"] != head:
            return False
        try:
            self.paths[head].lstat()
        except FileNotFoundError:
            return True
        except OSError:
            pass
        return False

    def publish(self, member):
        head = member["head"]
        if head not in self.paths or member == self.current:
            return
        path = self.paths[head]
        try:
            path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            ship.save_file(path, _canonical_json_bytes(member))
            self.current = member
        except (OSError, ValueError):
            self.withdraw(head)

    def _open_pr(self, path):
        try:
            task = ship.Task.parse(ship.read_json(path, "invalid_queue"), path.parent)
            ship.require(path.name == f"{task.head}.json", "invalid_queue")
            if (Path(task.engine_state_dir).parent / "stop").exists():
                return None
        except (OSError, ValueError, TypeError, ship.Refused):
            _warn(f"unreadable queue file {path.name!r}")
            return None
        try:
            pr = self.deps.pull(self.repo, task.pr)
            if pr["state"] == "open" and not pr.get("merged") and pr["head"]["sha"] == task.head:
                return task.pr
        except (entry.PhaseRefused, OSError, KeyError, TypeError):
            pass
        return None

    def _others(self, directory):
        candidates = []
        for path in directory.glob("*.json"):
            if path.stem in self.paths:
                continue
            try:
                candidates.append((path.stat().st_mtime_ns, path))
            except OSError:
                _warn(f"unreadable queue file {path.name!r}")
        return sorted(candidates)

    def batch(self, child):
        """Reserve one place for this run, then order all selected members by arrival."""
        own = self.paths.get(child["head"])
        if not own:
            return {}
        try:
            selected = [(own.stat().st_mtime_ns, own, child["pr"])]
            for modified, path in self._others(own.parent):
                number = self._open_pr(path)
                if number and number != child["pr"]:
                    selected.append((modified, path, number))
                    if len(selected) == batch_proof.MAX_MEMBERS:
                        break
        except OSError:
            if not self.taken(child["head"]):  # A taken head stays known, so that a busy lock leads to a look.
                self.withdraw(child["head"])
            return {}
        if len(selected) == 1:
            return {}
        return {pr: path for _, path, pr in sorted(selected)}

    def fallback(self, child, batch, reason):
        self.withdraw(child["head"])
        match = re.match(r"workro-ship: \S+ #([0-9]+)(?: |$)", reason)
        if match:
            for pr, path in batch.items():
                if pr != child["pr"] and str(pr) == match[1]:
                    _remove(path)
        _warn(f"batch did not land, shipping #{child['pr']} alone: {reason}")
