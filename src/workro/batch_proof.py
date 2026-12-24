"""Read the chain of merge commits that carries the heads of several runs.

The history alone is the proof. No text, no file of this machine and no branch name takes part, and
nothing here asks GitHub, so a chain can be read before its merge as well as after it.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import tempfile

from . import ship

MAX_MEMBERS = 4


@dataclass(frozen=True)
class Chain:
    start: str  # The commit of main on which the chain starts.
    members: tuple[str, ...]  # The heads in the order in which the chain takes them.
    tree: str  # The tree of the last commit.


def read_chain(engine, main, tip, repeat):
    """Return the chain that ends at tip and no reason, or no chain and the reason.

    main is a commit of main. A read that fails raises ship.Refused, so it is never taken for an answer.
    """
    with tempfile.TemporaryDirectory() as scratch:
        snapshot = ship.Snapshot(engine, os.path.realpath(scratch), main, (), repeat, commits=(tip,))
        members, commit, tip_tree = [], tip, None
        while not snapshot.is_ancestor(commit, main):
            if len(members) == MAX_MEMBERS:
                return None, "batch_too_long"
            tree, *parents = snapshot.git("rev-parse", f"{commit}^{{tree}}", f"{commit}^@").split()
            if len(parents) != 2:
                return None, "batch_link_parents"
            try:
                merged, _ = snapshot.trees(parents[0], parents[1:])
            except ship.CommandFailed as exc:
                if exc.result.returncode != 1:
                    raise
                return None, "batch_link_conflict"  # merge-tree reports a conflict with this status.
            if merged != tree:
                return None, "batch_link_tree"
            tip_tree = tip_tree or tree
            commit = parents[0]
            members.insert(0, parents[1])
        return (Chain(commit, tuple(members), tip_tree), None) if members else (None, "batch_empty")
