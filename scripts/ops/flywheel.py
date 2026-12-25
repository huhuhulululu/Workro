#!/usr/bin/env python3
"""Read workro go entry folders and summarize orders, causes, and repairs."""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

_DAY = 86400.0
_SHA40 = re.compile(r"\b[0-9a-f]{40}\b", re.I)
_SHA64 = re.compile(r"\b[0-9a-f]{64}\b", re.I)
_NUM = re.compile(r"\b\d+\b")
_RUN_ID = re.compile(r"\b[0-9a-f]{8,}\b", re.I)

def _now() -> float:
    raw = (os.environ.get("WORKRO_FLYWHEEL_NOW") or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return time.time()


_NOW: Callable[[], float] = _now


def default_state_dir() -> str:
    raw = (os.environ.get("WORKRO_STATE_DIR") or "").strip()
    if raw:
        return os.path.expanduser(raw)
    cfg = (os.environ.get("WORKRO_CONFIG_DIR") or "").strip()
    if cfg:
        return os.path.join(os.path.expanduser(cfg), "state")
    return os.path.join(os.path.expanduser("~/.config/workro"), "state")


@dataclass
class RunRec:
    rid: str
    path: Path
    repo: str
    journal: dict
    goal: str
    started: float
    ended: float
    status: str
    reason: str
    parent: Optional[str]
    parts: Dict[str, str]
    stop: bool
    events: List[dict] = field(default_factory=list)


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_ledger(run_dir: Path) -> List[dict]:
    rows: List[dict] = []
    for ledger_path in sorted(run_dir.glob("engine*/ledger.jsonl")):
        try:
            raw = ledger_path.read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if text and not text.endswith("\n") and lines:
            lines = lines[:-1]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _parse_replaces(goal: str) -> Optional[str]:
    for line in goal.splitlines():
        if line.startswith("Replaces:"):
            tok = line.split(":", 1)[1].strip().split()[0] if ":" in line else ""
            return tok if len(tok) >= 8 else None
    return None


def _hand_events(events: Sequence[dict]) -> bool:
    for ev in events:
        if ev.get("status") == "operator_override":
            return True
        if ev.get("type") == "operator_stop":
            return True
        if ev.get("reason") == "operator_stopped":
            return True
    return False


def read(entry_root: Path) -> Tuple[List[RunRec], int]:
    skipped = 0
    runs: List[RunRec] = []
    if not entry_root.is_dir():
        return runs, skipped
    for child in sorted(entry_root.iterdir()):
        if not child.is_dir():
            continue
        journal_path = child / "journal.json"
        try:
            journal = _read_json(journal_path)
            goal = (child / "goal.md").read_text(encoding="utf-8", errors="replace")
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            skipped += 1
            continue
        repo = journal.get("repo")
        if not isinstance(repo, str) or "/" not in repo:
            skipped += 1
            continue
        parent = journal.get("parent")
        if not (isinstance(parent, str) and parent and Path(parent).name == parent and parent != ".."):
            parent = None
        parts = journal.get("parts") or {}
        if not isinstance(parts, dict):
            parts = {}
        started = journal.get("started_at")
        if not isinstance(started, (int, float)):
            started = _mtime(journal_path)
        ended = _mtime(journal_path)
        stop = (child / "stop").exists()
        events = _read_ledger(child)
        if parts:
            for folder in parts.values():
                if isinstance(folder, str):
                    part_dir = child.parent / folder
                    if (part_dir / "stop").exists():
                        stop = True
                    events = events + _read_ledger(part_dir)
        runs.append(
            RunRec(
                rid=child.name,
                path=child,
                repo=repo,
                journal=journal,
                goal=goal,
                started=float(started),
                ended=ended,
                status=str(journal.get("status") or ""),
                reason=str(journal.get("reason") or ""),
                parent=parent,
                parts={k: v for k, v in parts.items() if isinstance(k, str) and isinstance(v, str)},
                stop=stop,
                events=events,
            )
        )
    return runs, skipped


def _telling_lines(goal: str) -> List[str]:
    return [ln.strip() for ln in goal.splitlines() if len(ln.strip()) > 25]


def _line_pool(runs: Sequence[RunRec]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for run in runs:
        if run.parent:
            continue
        for ln in _telling_lines(run.goal):
            counts[ln] = counts.get(ln, 0) + 1
    return counts


def _filtered_lines(goal: str, pool: Dict[str, int]) -> List[str]:
    return [ln for ln in _telling_lines(goal) if pool.get(ln, 0) <= 6]


def _overlap(a: Sequence[str], b: Sequence[str]) -> float:
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    shorter = a if len(a) <= len(b) else b
    if not shorter:
        return 0.0
    hit = sum(1 for ln in shorter if ln in (sa if shorter is a else sb))
    return hit / len(shorter)


def _continues_to(x: RunRec, y: RunRec, pool: Dict[str, int], continued: Set[str]) -> bool:
    if x.repo != y.repo or x.rid == y.rid or y.rid in continued:
        return False
    rep = _parse_replaces(x.goal)
    if rep and (y.rid == rep or y.rid.startswith(rep[:8]) or rep.startswith(y.rid[:8])):
        return True
    if rep:
        return False
    if y.status == "done" and not y.stop:
        return False
    if x.started < y.started or x.started - y.started > 3 * _DAY:
        return False
    la, lb = _filtered_lines(x.goal, pool), _filtered_lines(y.goal, pool)
    return _overlap(la, lb) >= 0.4


def _pick_predecessor(x: RunRec, candidates: Sequence[RunRec], pool: Dict[str, int], continued: Set[str]) -> Optional[str]:
    best: Optional[Tuple[float, float, str]] = None
    la = _filtered_lines(x.goal, pool)
    for y in candidates:
        if y.rid == x.rid or y.parent:
            continue
        rep = _parse_replaces(x.goal)
        if rep:
            if y.rid == rep or y.rid.startswith(rep[:8]) or rep.startswith(y.rid[:8]):
                return y.rid
            continue
        if not _continues_to(x, y, pool, continued):
            continue
        lb = _filtered_lines(y.goal, pool)
        share = _overlap(la, lb)
        key = (share, y.started, y.rid)
        if best is None or key > best:
            best = key
    return best[2] if best else None


@dataclass
class Chain:
    runs: List[RunRec]

    @property
    def first(self) -> RunRec:
        return self.runs[0]

    @property
    def last(self) -> RunRec:
        return self.runs[-1]


def chain(runs: Sequence[RunRec]) -> List[Chain]:
    tops = [r for r in runs if not r.parent]
    by_id = {r.rid: r for r in tops}
    pool = _line_pool(runs)
    pred: Dict[str, str] = {}
    continued: Set[str] = set()
    for x in sorted(tops, key=lambda r: r.started):
        pred_id = _pick_predecessor(x, tops, pool, continued)
        if pred_id:
            pred[x.rid] = pred_id
            continued.add(pred_id)
    children: Dict[str, List[str]] = {}
    for newer, older in pred.items():
        children.setdefault(older, []).append(newer)
    roots = [r for r in tops if r.rid not in pred]
    chains_out: List[Chain] = []
    for root in sorted(roots, key=lambda r: r.started):
        seq = [root]
        cur = root
        while children.get(cur.rid):
            nxt_id = sorted(children[cur.rid], key=lambda i: by_id[i].started)[-1]
            nxt = by_id[nxt_id]
            seq.append(nxt)
            cur = nxt
        chains_out.append(Chain(seq))
    return chains_out


def _chain_state(ch: Chain) -> str:
    last = ch.last
    if last.status == "done":
        return "delivered"
    if last.status in ("running", "waiting") and not last.stop:
        return "open"
    return "stopped"


def _without_hand(ch: Chain) -> bool:
    if len(ch.runs) != 1:
        return False
    if _chain_state(ch) != "delivered":
        return False
    r = ch.runs[0]
    if r.stop or r.parts:
        return False
    if _hand_events(r.events):
        return False
    return True


def orders_block(chains: Sequence[Chain], now: float, days: int) -> List[str]:
    lines: List[str] = []
    by_repo: Dict[str, List[Chain]] = {}
    for ch in chains:
        by_repo.setdefault(ch.first.repo, []).append(ch)
    recent_lo, recent_hi = now - days * _DAY, now
    prior_lo, prior_hi = now - 2 * days * _DAY, now - days * _DAY
    lines.append("ORIGINAL ORDERS")
    for repo in sorted(by_repo):
        for label, lo, hi in (("recent", recent_lo, recent_hi), ("prior", prior_lo, prior_hi)):
            subset = [c for c in by_repo[repo] if lo <= c.first.started < hi]
            delivered = [c for c in subset if _chain_state(c) == "delivered"]
            no_hand = [c for c in delivered if _without_hand(c)]
            open_n = sum(1 for c in subset if _chain_state(c) == "open")
            mins: List[float] = []
            for c in delivered:
                mins.append(max(0.0, (c.last.ended - c.first.started) / 60.0))
            med = statistics.median(mins) if mins else None
            med_s = "-" if med is None else f"{med:.1f}"
            lines.append(
                f"{repo} {label}: orders={len(subset)} delivered={len(delivered)} "
                f"no_hand={len(no_hand)} open={open_n} median_min={med_s}"
            )
    return lines


def _sanitize_cause(text: str) -> str:
    text = _SHA64.sub("#", text)
    text = _SHA40.sub("#", text)
    text = _RUN_ID.sub("#", text)
    text = _NUM.sub("#", text)
    return text


def _judged(run: RunRec) -> bool:
    if run.status == "refused":
        return True
    for ev in run.events:
        if ev.get("type") == "pr_opened":
            return True
        if ev.get("type") in ("accept", "reject") and ev.get("node_type") == "review":
            return True
    return False


def _order_causes(run: RunRec) -> List[Tuple[str, float]]:
    causes: List[Tuple[str, float]] = []
    end = run.ended
    mins = max(0.0, (end - run.started) / 60.0)
    for ev in run.events:
        if ev.get("type") == "reject" and ev.get("reason") == "review_rework":
            t0 = float(ev.get("timestamp") or run.started)
            pr_t = None
            for ev2 in run.events:
                if ev2.get("type") == "pr_opened":
                    pr_t = float(ev2.get("timestamp") or end)
            mins = max(0.0, ((pr_t if pr_t is not None else end) - t0) / 60.0)
            causes.append(("refused", mins))
            break
    if run.status == "refused" and run.reason and run.reason != "stop_requested":
        causes.append((f"stop {run.reason}", mins))
    return causes


def _parse_loops(goal: str, repo: str) -> List[Tuple[str, str, int, int]]:
    short = repo.split("/", 1)[-1]
    loops: List[Tuple[str, str, int, int]] = []
    for line in goal.splitlines():
        if line.startswith("Loop: undo "):
            continue
        if not line.startswith("Loop:"):
            continue
        body = line[len("Loop:") :].strip()
        if " in " not in body or ", before " not in body:
            continue
        left, rest = body.split(" in ", 1)
        repo_bit, tail = rest.split(", before ", 1)
        if repo_bit.strip() != short:
            continue
        if " of " not in tail:
            continue
        a_s, b_s = tail.split(" of ", 1)
        try:
            loops.append((left.strip(), repo_bit.strip(), int(a_s.strip()), int(b_s.strip())))
        except ValueError:
            continue
    return loops


def causes_block(runs: Sequence[RunRec], now: float) -> Tuple[List[str], Dict[str, dict], List[RunRec]]:
    tops = sorted([r for r in runs if not r.parent], key=lambda r: r.ended, reverse=True)
    judged = [r for r in tops if _judged(r)][:60]
    by_repo: Dict[str, List[RunRec]] = {}
    for r in judged:
        by_repo.setdefault(r.repo, []).append(r)
    lines = ["CAUSES"]
    meta: Dict[str, dict] = {}
    for repo in sorted(by_repo):
        lines.append(repo)
        orders = by_repo[repo]
        tallies: Dict[str, List[Tuple[RunRec, float]]] = {}
        for r in orders:
            for cause, mins in _order_causes(r):
                key = _sanitize_cause(cause)
                tallies.setdefault(key, []).append((r, mins))
        for cause, hits in sorted(tallies.items()):
            all_n = len(hits)
            recent = [h for h in hits if h[0] in orders[:12]]
            recent_n = len(recent)
            half = max(1, len(orders) // 2)
            older_half = orders[half:]
            newer_half = orders[:half]
            older_hits = [h for h in hits if h[0] in older_half]
            newer_hits = [h for h in hits if h[0] in newer_half]
            avg_min = statistics.mean(m for _, m in hits) if hits else 0.0
            share_all = all_n / len(orders) if orders else 0.0
            share_12 = recent_n / min(12, len(orders)) if orders else 0.0
            real = (
                all_n >= 5
                and len(older_hits) >= 2
                and len(newer_hits) >= 2
                and share_12 >= 0.5 * share_all
            )
            if cause == "refused":
                real = real and avg_min >= 10.0
            elif cause.startswith("stop "):
                real = real or recent_n > 1
            tag = "REAL" if real else "quiet"
            lines.append(f"{tag} {cause} hits={all_n}/{len(orders)} recent={recent_n} minutes={avg_min:.1f}")
            meta[f"{repo}\0{cause}"] = {"real": real, "hits": hits, "avg_min": avg_min}
            if real:
                for r, _ in sorted(hits, key=lambda t: t[0].ended, reverse=True)[:5]:
                    lines.append(f"  {r.rid}")
    return lines, meta, judged


def repairs_block(
    runs: Sequence[RunRec],
    cause_meta: Dict[str, dict],
    judged_by_repo: Dict[str, List[RunRec]],
    now: float,
) -> Tuple[List[str], bool, bool, Set[str]]:
    lines = ["REPAIRS"]
    any_wait = False
    any_take_back = False
    wait_causes: Set[str] = set()
    undo: Set[Tuple[str, str]] = set()
    for run in runs:
        for line in run.goal.splitlines():
            if not line.startswith("Loop: undo "):
                continue
            body = line[len("Loop: undo ") :].strip()
            if " in " in body:
                c, repo_bit = body.split(" in ", 1)
                undo.add((repo_bit.strip(), c.strip()))
    repairs: List[Tuple[RunRec, str, str, int, int]] = []
    for run in sorted(runs, key=lambda r: r.ended):
        if run.parent:
            continue
        for cause, _repo_bit, a, b in _parse_loops(run.goal, run.repo):
            repairs.append((run, run.repo, cause, a, b))
    for run, repo, cause, a, b in repairs:
        short = repo.split("/", 1)[-1]
        key = f"{repo}\0{_sanitize_cause(cause)}"
        judged = judged_by_repo.get(repo, [])
        after = [r for r in judged if r.ended > run.ended]
        need = 20 if cause == "refused" else 40
        window = after[:need]
        hit = 0
        for r in window:
            for c, _ in _order_causes(r):
                if _sanitize_cause(c) == _sanitize_cause(cause):
                    hit += 1
                    break
        old_share = 0.0
        meta = cause_meta.get(key)
        if meta and judged:
            old_share = len(meta["hits"]) / len(judged)
        verdict = "wait"
        if len(after) >= need:
            if cause == "refused":
                new_share = hit / len(window) if window else 0.0
                verdict = "keep" if new_share <= 0.5 * old_share else "take back"
            else:
                verdict = "keep" if hit == 0 else "take back"
        elif now - run.ended >= 14 * _DAY:
            verdict = "too few orders"
        if verdict == "wait":
            any_wait = True
            wait_causes.add(key)
        if verdict == "take back" and (short, cause) not in undo:
            any_take_back = True
        lines.append(f"{repo} {_sanitize_cause(cause)} {verdict}")
    return lines, any_wait, any_take_back, wait_causes


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="flywheel.py")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--days", type=int, default=7)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    if args.days < 1:
        return 2
    root = Path(args.state_dir or default_state_dir()).expanduser()
    entry = root / "entry"
    now = _NOW()
    runs, skipped = read(entry)
    chains = chain(runs)
    out: List[str] = []
    if skipped:
        out.append(f"skipped unreadable folders: {skipped}")
    out.extend(orders_block(chains, now, args.days))
    cause_lines, cause_meta, judged_list = causes_block(runs, now)
    out.extend(cause_lines)
    judged_by_repo: Dict[str, List[RunRec]] = {}
    for r in judged_list:
        judged_by_repo.setdefault(r.repo, []).append(r)
    repair_lines, any_wait, any_take_back, wait_causes = repairs_block(
        runs, cause_meta, judged_by_repo, now
    )
    out.extend(repair_lines)
    for line in out:
        print(line)
    real_any = any(
        v.get("real") and key not in wait_causes for key, v in cause_meta.items()
    )
    if any_wait:
        return 3
    if any_take_back:
        return 0
    if real_any:
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())