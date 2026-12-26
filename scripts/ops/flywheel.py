#!/usr/bin/env python3
"""Report from the run folders of workro go: original orders, causes of trouble, effect of repairs. Read only."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

DAY = 86400.0
JUDGED_ORDERS, NEWEST = 60, 12
_REPLACES = re.compile(r"^Replaces:\s*([0-9A-Za-z_-]{8,})", re.M)
_RULES_HEADING = re.compile(r"(?:#+\s*)?(?:rules(?: for the work)?|(?:common|general|shared|standard) rules|"
                            r"通用规则|共同规则|工作规则|通用要求)\s*[:：]?", re.I)
_RULE_LINE = re.compile(
    r"(?:[-*]|\d+[.)])?\s*(?:(?:common|general|shared|standard) rules?\b|通用规则|共同规则|通用要求|"
    r"run tests under nice\b|commit messages?(?::| must\b)|提交信息[：:])", re.I)
_LOOP = re.compile(r"^Loop: (?!undo )(.+) in ([\w.-]+), before (\d+) of (\d+)[ \t]*$", re.M)
_UNDO = re.compile(r"^Loop: undo (.+) in ([\w.-]+)[ \t]*$", re.M)
_HEX = re.compile(r"(?<![0-9a-z])(?:[0-9a-f]{8,}|(?=[a-f]*\d)[0-9a-f]{7})(?![0-9a-z])", re.I)
_NUMBER = re.compile(r"\d+(?:\.\d+)*")


@dataclass
class Run:
    id: str
    repo: str
    goal: str
    status: str
    reason: str
    parent: Optional[str]
    started: float
    ended: float
    stop: bool
    rows: List[dict]
    stuck: bool
    children: List[dict]
    merges: Dict[str, str]
    parts: List["Run"] = field(default_factory=list)

    @property
    def family(self) -> List["Run"]:
        return [self] + self.parts


def default_state_dir() -> str:
    """The same folder as _state_dir in src/workro/cli.py."""
    return os.environ.get("WORKRO_STATE_DIR") or os.path.join(os.path.expanduser("~/.config/workro"), "state")


def _is_time(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _row_time(row: dict, key: str = "timestamp") -> Optional[float]:
    """The ledger allows a number or a text as the time of a row."""
    value = row.get(key)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return float(value) if _is_time(value) else None


def _read_rows(folder: Path) -> List[dict]:
    rows = []
    for path in sorted(folder.glob("engine*/ledger.jsonl")):
        # What follows the last line feed is a cut line, or nothing.
        for line in path.read_bytes().split(b"\n")[:-1]:
            if line.strip():
                rows.append(json.loads(line.decode("utf-8")))
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("ledger row is not an object")
    return rows


def _read_run(folder: Path) -> Run:
    path = folder / "journal.json"
    journal = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(journal, dict) or not isinstance(journal.get("repo"), str) or not journal["repo"]:
        raise ValueError("invalid journal")
    ended, started, parent = path.stat().st_mtime, journal.get("started_at"), journal.get("parent")
    children, merges = journal.get("children"), journal.get("merges")
    children = children if isinstance(children, list) else []
    if not all(isinstance(child, dict) for child in children):
        raise ValueError("child is not an object")
    return Run(
        id=folder.name, repo=journal["repo"], goal=(folder / "goal.md").read_text(encoding="utf-8", errors="replace"),
        status=str(journal.get("status") or ""), reason=str(journal.get("reason") or ""),
        parent=parent if isinstance(parent, str) and parent else None,
        started=float(started) if _is_time(started) else ended, ended=ended,
        stop=(folder / "stop").exists(), rows=_read_rows(folder),
        stuck=(folder / "stuck").exists() or (folder / "sweep-notified").exists(), children=children,
        merges={str(key): str(value) for key, value in merges.items()} if isinstance(merges, dict) else {})


def read(entry: Path) -> Tuple[List[Run], int]:
    """Return the orders by start time, each with its parts, and the number of unreadable folders."""
    runs, skipped = {}, 0
    for folder in sorted(entry.iterdir()) if entry.is_dir() else []:
        if not folder.is_dir():
            continue
        try:
            runs[folder.name] = _read_run(folder)
        except (OSError, ValueError, RecursionError):
            skipped += 1
    for run in runs.values():
        if run.parent in runs:
            runs[run.parent].parts.append(run)
    return sorted((r for r in runs.values() if not r.parent), key=lambda r: (r.started, r.id)), skipped


def _requirements(goal: str) -> set:
    """Even a small history can have a rules section or individually labelled rules at the end."""
    lines = []
    for line in map(str.strip, goal.splitlines()):
        if _RULES_HEADING.fullmatch(line):
            break
        if line:
            lines.append(line)
    while lines and _RULE_LINE.match(lines[-1]):
        lines.pop()
    return {line for line in lines if len(line) > 25}


def _telling_lines(orders: Sequence[Run]) -> Dict[str, set]:
    lines = {o.id: _requirements(o.goal) for o in orders}
    count = Counter(line for own in lines.values() for line in own)
    return {name: {line for line in own if count[line] <= 6} for name, own in lines.items()}


def _predecessor(x: Run, earlier: Sequence[Run], telling: Dict[str, set], continued: set) -> Optional[Run]:
    named = _REPLACES.search(x.goal)
    if named:
        return next((y for y in reversed(earlier) if any(r.id.startswith(named.group(1)) for r in y.family)), None)
    best, best_share = None, 0.4
    for y in earlier:
        shorter = min(len(telling[x.id]), len(telling[y.id]))
        if (not shorter or y.id in continued or y.status == "done" or not (y.status == "refused" or y.stop)
                or x.started - y.started > 3 * DAY):
            continue
        share = len(telling[x.id] & telling[y.id]) / shorter
        if share >= best_share:  # Of equal shares the later run wins.
            best, best_share = y, share
    return best


def chain(orders: Sequence[Run]) -> List[List[Run]]:
    """Join the runs of one original order. Runs that replace the same run stay in one chain, by start time."""
    telling, continued = _telling_lines(orders), set()
    chain_of: Dict[str, List[Run]] = {}
    chains = []
    for x in orders:
        earlier = [y for y in orders if y.repo == x.repo and y.started < x.started]
        y = _predecessor(x, earlier, telling, continued)
        if y is None:
            chain_of[x.id] = [x]
            chains.append(chain_of[x.id])
        else:
            continued.add(y.id)
            chain_of[x.id] = chain_of[y.id]
            chain_of[x.id].append(x)
    return chains


def _hand(run: Run) -> bool:
    return run.stop or any(row.get("status") == "operator_override" or row.get("type") == "operator_stop"
                           or row.get("reason") == "operator_stopped" for row in run.rows)


def _unmerged(order: Run) -> bool:
    """The reason prs_open stays after the merge, so only the merge commits tell. One open part is enough."""
    return any(run.status == "done" and run.reason.startswith("prs_open")
               and (not run.children or any(child.get("pr") and str(child["pr"]) not in run.merges
                                            for child in run.children))
               for run in order.family)


def _stopped_by_hand(run: Run) -> bool:
    return run.status != "done" and (run.stop or run.reason == "stop_requested")


def _hangs(run: Run) -> bool:
    return run.stuck and run.status in ("running", "waiting") and not _stopped_by_hand(run)


def original_orders(chains: Sequence[List[Run]], now: float, days: int) -> List[str]:
    out = ["ORIGINAL ORDERS"]
    for repo in sorted({c[0].repo for c in chains}):
        for label, low, high in (("recent", now - days * DAY, math.inf), ("prior", now - 2 * days * DAY, now - days * DAY)):
            chosen = [c for c in chains if c[0].repo == repo and low <= c[0].started < high]
            unmerged = [c for c in chosen if _unmerged(c[-1])]
            stopped = [c for c in chosen if _stopped_by_hand(c[-1])]
            delivered = [c for c in chosen if c[-1].status == "done" and not _unmerged(c[-1])]
            alone = [c for c in delivered if len(c) == 1 and not any(map(_hand, c[0].family))]
            still_open = [c for c in chosen if c[-1].status in ("running", "waiting") and not _stopped_by_hand(c[-1])]
            minutes = [(c[-1].ended - c[0].started) / 60 for c in delivered]
            median = f"{statistics.median(minutes):.1f}" if minutes else "-"
            out.append(f"{repo} {label}: orders={len(chosen)} delivered={len(delivered)} no_hand={len(alone)} "
                       f"unmerged={len(unmerged)} stopped={len(stopped)} open={len(still_open)} median_min={median}")
    return out


def _judged(order: Run) -> bool:
    # The order's own run decides about a stop: a part that ended later does not hide it.
    return not _stopped_by_hand(order) and any(run.status == "refused" or _hangs(run) or any(
        row.get("type") == "pr_opened" or row.get("reason") == "review_rework"
        or row.get("review_verdict") in ("approve", "reject")
        or (row.get("type") in ("accept", "reject") and row.get("node_type") == "review")
        for row in run.rows) for run in order.family)


def _judged_orders(orders: Sequence[Run], chains: Sequence[List[Run]]) -> List[Run]:
    """Exclude the whole chain if its last run was stopped, keeping start order for repair verdicts."""
    stopped = {run.id for c in chains if _stopped_by_hand(c[-1]) for run in c}
    return [o for o in orders if o.id not in stopped and _judged(o)]


def _plain(text: str) -> str:
    return _NUMBER.sub("#", _HEX.sub("#", " ".join(text.split())))


def _node_rework_minutes(rows: Sequence[dict], ended: float) -> Optional[float]:
    """Minutes from the first review_rework of one node to its pull request, else to the end of the run."""
    reworks = [row for row in rows if row.get("reason") == "review_rework"]
    if not reworks:
        return None
    start = _row_time(min(reworks, key=lambda row: _row_time(row) or math.inf))
    if start is None:
        return 0.0
    opened = [_row_time(row) for row in rows if row.get("type") == "pr_opened"]
    return max(0.0, min((t for t in opened if t is not None and t >= start), default=ended) - start) / 60


def _rework_minutes(run: Run) -> Optional[float]:
    """The sum over the nodes of the run. All rows without a node are one node of their own."""
    nodes: Dict[str, List[dict]] = {}
    for row in run.rows:
        nodes.setdefault(str(row.get("node") or ""), []).append(row)
    minutes = [m for m in (_node_rework_minutes(rows, run.ended) for rows in nodes.values()) if m is not None]
    return sum(minutes) if minutes else None


def _order_causes(order: Run) -> Dict[str, float]:
    """Map each cause that hit the order to its minutes. A stop costs the whole time of the refused run."""
    found: Dict[str, float] = {}
    for run in order.family:
        rework = _rework_minutes(run)
        if rework is not None:
            found["refused"] = found.get("refused", 0.0) + rework
        if _hangs(run):
            found["stuck"] = found.get("stuck", 0.0) + max(0.0, run.ended - run.started) / 60
        if run.status == "refused" and run.reason and run.reason != "stop_requested":
            cause = "stop " + _plain(run.reason)
            found[cause] = found.get(cause, 0.0) + max(0.0, run.ended - run.started) / 60
    return found


def _is_real(cause: str, hit: Sequence[bool], minutes: float) -> bool:
    """hit tells for each judged order, newest first, if the cause hit it."""
    total, half, newest = sum(hit), len(hit) // 2, hit[:NEWEST]
    return (total >= 5 and sum(hit[:half]) >= 2 and sum(hit[half:]) >= 2
            and sum(newest) / len(newest) >= total / len(hit) / 2
            and (minutes >= 10 if cause == "refused" else total * 12 > len(hit)))


def causes(orders: Sequence[Run], judged_orders: Optional[Sequence[Run]] = None) -> Tuple[List[str], bool]:
    """Return the lines of the block, and if a cause is REAL. Minutes are the mean over all judged orders."""
    if judged_orders is None:
        judged_orders = _judged_orders(orders, chain(orders))
    out, any_real = ["CAUSES"], False
    for repo in sorted({o.repo for o in orders}):
        judged = [o for o in judged_orders if o.repo == repo]
        judged = sorted(judged, key=lambda o: (o.ended, o.id), reverse=True)[:JUDGED_ORDERS]
        found = [_order_causes(o) for o in judged]
        out.append(f"{repo}: {len(judged)} judged")
        for cause in sorted({c for f in found for c in f}, key=lambda c: (-sum(c in f for f in found), c)):
            hit = [cause in f for f in found]
            minutes = sum(f.get(cause, 0.0) for f in found) / len(judged)
            real = _is_real(cause, hit, minutes)
            any_real = any_real or real
            out.append(f"{'REAL' if real else 'quiet'} {cause} hits={sum(hit)}/{len(hit)} "
                       f"last{NEWEST}={sum(hit[:NEWEST])} min_per_order={minutes:.1f}")
            if real:
                out.extend([f"  {o.id}" for o, h in zip(judged, hit) if h][:5])
    return out, any_real


def _loop_cause(text: str) -> str:
    cause = _plain(text)
    if cause in ("refused", "stuck") or cause.startswith("stop "):
        return cause
    return "stop " + cause


def _verdict(cause: str, hit: Sequence[bool], before: Tuple[int, int], age: float) -> str:
    """hit tells for each of the next judged orders after the repair, at most the full number, if the cause hit it."""
    need = 20 if cause == "refused" else 40
    hits = sum(hit)
    # Allowed is half of the old share a/b of the full number, so hits / need <= a / b / 2.
    if hits * 2 * before[1] > need * before[0] if cause == "refused" else hits:
        return "take back"
    if len(hit) >= need:
        return "keep"
    return "too few orders" if age >= 14 * DAY else "wait"


def _order_failed(order: Run) -> bool:
    return bool(_order_causes(order))


def _repair_time(order: Run) -> float:
    """The latest merge of the pull requests. One without a readable time counts from the end of its run."""
    times = []
    for run in order.family:
        for child in run.children:
            if child.get("pr"):
                merged = _row_time(child, "merged_at")
                times.append(run.ended if merged is None else merged)
    return max(times, default=order.ended)


def _overall_failure_take_back(run: Run, since: float, name: str, cause: str,
                               judged_orders: Sequence[Run]) -> Optional[Tuple[int, int]]:
    """If failed orders rose enough after the time since of the repair, return the before and after counts."""
    need = 20 if cause == "refused" else 40
    margin = 3 if need == 20 else 5
    # Loop names omit the owner. Keep each repository's judged orders in start order.
    by_repo: Dict[str, List[Run]] = {}
    for order in judged_orders:
        if order.repo.split("/")[-1] == name:
            by_repo.setdefault(order.repo, []).append(order)
    for same in by_repo.values():
        before = [o for o in same if o.started < run.started][-need:]
        if len(before) < need:
            continue
        after = [o for o in same if o.started > since][:need]
        failed_before = sum(map(_order_failed, before))
        failed_after = sum(map(_order_failed, after))
        if failed_after - failed_before >= margin:
            return failed_before, failed_after
    return None


def repairs(orders: Sequence[Run], now: float,
            judged_orders: Optional[Sequence[Run]] = None) -> Tuple[List[str], bool, bool]:
    """Return the lines of the block, if a repair is in wait, and if one has to be taken back."""
    if judged_orders is None:
        judged_orders = _judged_orders(orders, chain(orders))
    out, waits, take_back = ["REPAIRS"], False, False
    for run in orders:
        loop = _LOOP.search(run.goal) if run.status == "done" and not _unmerged(run) else None
        if not loop or int(loop.group(4)) == 0:
            continue
        cause, name, since = _loop_cause(loop.group(1)), loop.group(2), _repair_time(run)
        # The repair may stand in another repository than the orders that it helps.
        after = [o for o in judged_orders if o.repo.split("/")[-1] == name and o.started > since]
        need = 20 if cause == "refused" else 40
        hit = [cause in _order_causes(o) for o in after][:need]
        verdict = _verdict(cause, hit, (int(loop.group(3)), int(loop.group(4))), now - since)
        undone = any((_loop_cause(c), n) == (cause, name) and o.status == "done" and not _unmerged(o)
                     for o in orders if o.started > since for c, n in _UNDO.findall(o.goal))
        overall = _overall_failure_take_back(run, since, name, cause, judged_orders)
        overall_take_back = overall is not None and verdict != "take back"
        if overall_take_back:
            verdict = "take back"
        waits = waits or verdict == "wait"
        take_back = take_back or (verdict == "take back" and not undone)
        repo = ", ".join(sorted({o.repo for o in orders if o.repo.split("/")[-1] == name})) or "unknown repository"
        failed_note = (f", failed_before={overall[0]} failed_after={overall[1]}"
                       if overall_take_back and not undone else "")
        out.append(f"{verdict}{' (undone)' if verdict == 'take back' and undone else ''}: {cause} in {repo}, "
                   f"repair {run.id}, hits={sum(hit)}/{len(hit)}{failed_note}")
    return out, waits, take_back


def main(argv: Optional[Sequence[str]] = None, *, now: Optional[float] = None) -> int:
    parser = argparse.ArgumentParser(prog="flywheel.py", description=__doc__)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)  # A wrong argument ends with 2.
    if not 1 <= args.days <= 36500:
        parser.error("--days must be from 1 to 36500")
    if args.state_dir is not None and not Path(args.state_dir).is_dir():
        parser.error("--state-dir is not a folder")
    now = time.time() if now is None else now
    orders, skipped = read(Path(args.state_dir or default_state_dir()) / "entry")
    chains = chain(orders)
    judged = _judged_orders(orders, chains)
    cause_lines, real = causes(orders, judged)
    repair_lines, waits, take_back = repairs(orders, now, judged)
    print("\n".join([f"skipped unreadable folders: {skipped}"] + original_orders(chains, now, args.days)
                    + cause_lines + repair_lines))
    return 0 if (real or take_back) and not waits else 3


if __name__ == "__main__":
    sys.exit(main())
