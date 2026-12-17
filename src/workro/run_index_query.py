"""Read-only queries for the Stage 1 cross-run shadow index.

Public names are re-exported by :mod:`workro.run_index`.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .bench_report import _PLACEMENTS, _peak, _role, _route, _slot
from .run_index_write import RunIndexError, _connect_readonly, _resolve_index_path

_CONCURRENCY_FIELDS = ("type", "node", "node_type", "attempt", "fence", "placement", "lane", "status", "state", "exit_code")


def _ledger_view(row: sqlite3.Row) -> Dict[str, Any]:
    """Rebuild the ledger-shaped fields bench_report reads from a projected row.

    The index stores parsed timestamps as finite non-negative epochs, so they
    parse back to the same instant bench_report sees in the raw ledger.
    """
    view: Dict[str, Any] = {key: row[key] for key in _CONCURRENCY_FIELDS}
    view["timestamp"] = row["timestamp_epoch"]
    return view


def _concurrency(rows: Sequence[sqlite3.Row]) -> Dict[str, int]:
    """Off-machine counts and peak concurrency with bench_report's ledger semantics."""
    events = [_ledger_view(r) for r in rows]
    off_writers = off_reviewers = 0
    local_slots: List[Dict[str, Any]] = []
    off_slots: List[Dict[str, Any]] = []
    for event in events:
        if event["type"] != "submit":
            continue
        node = event["node"]
        if not isinstance(node, str) or not node:
            continue
        role = _role(node, event)
        if role is None:
            continue
        _, place = _slot(event, _route(events, node, event["attempt"], event["fence"]))
        if place == "local":
            local_slots.append(event)
        elif place in _PLACEMENTS and place != "unknown":
            off_writers += role == "writer"
            off_reviewers += role == "reviewer"
            off_slots.append(event)
    return {
        "off_machine_writers": off_writers,
        "off_machine_reviewers": off_reviewers,
        "peak_off_machine_concurrency": _peak(events, off_slots),
        "peak_local_concurrency": _peak(events, local_slots),
    }


def _bind_eq(clauses: List[str], params: List[Any], column: str, value: Optional[str]) -> None:
    if value is not None:
        clauses.append(column + " = ?")
        params.append(value)


def _fetch_all(index_path: Any, sql: str, params: Sequence[Any], what: str) -> List[sqlite3.Row]:
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    conn = _connect_readonly(canonical_index_path)
    try:
        return list(conn.execute(sql, params).fetchall())
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query {what}: {exc}") from exc
    finally:
        conn.close()


def _row_to_event_dict(row: sqlite3.Row) -> Dict[str, Any]:
    usage: Dict[str, Any] = {}
    if row["usage_input_tokens"] is not None:
        usage["input_tokens"] = row["usage_input_tokens"]
    if row["usage_output_tokens"] is not None:
        usage["output_tokens"] = row["usage_output_tokens"]
    if row["usage_cost_usd"] is not None:
        usage["cost_usd"] = row["usage_cost_usd"]
    if row["usage_duration_s"] is not None:
        usage["duration_s"] = row["usage_duration_s"]

    out: Dict[str, Any] = {
        "run_id": row["run_id"],
        "line_no": row["line_no"],
        "type": row["type"],
    }
    optional_pairs = (
        ("node", row["node"]),
        ("repo", row["repo"]),
        ("node_type", row["node_type"]),
        ("attempt", row["attempt"]),
        ("fence", row["fence"]),
        ("timestamp_epoch", row["timestamp_epoch"]),
        ("timestamp_iso", row["timestamp_iso"]),
        ("placement", row["placement"]),
        ("lane", row["lane"]),
        ("agent", row["agent"]),
        ("model", row["model"]),
        ("launch_model", row["launch_model"]),
        ("effort", row["effort"]),
        ("family", row["family"]),
        ("risk", row["risk"]),
        ("branch", row["branch"]),
        ("sha", row["sha"]),
        ("commit", row["commit_sha"]),
        ("pr_number", row["pr_number"]),
        ("status", row["status"]),
        ("state", row["state"]),
        ("exit_code", row["exit_code"]),
    )
    for key, val in optional_pairs:
        if val is not None:
            out[key] = val
    if usage:
        out["usage"] = usage
    return out


def query_events(
    index_path: Any,
    *,
    run_id: Optional[str] = None,
    event_type: Optional[str] = None,
    repo: Optional[str] = None,
    node: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query projected events read-only with optional deterministic filters."""
    clauses: List[str] = []
    params: List[Any] = []
    _bind_eq(clauses, params, "run_id", run_id)
    _bind_eq(clauses, params, "type", event_type)
    _bind_eq(clauses, params, "repo", repo)
    _bind_eq(clauses, params, "node", node)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM events {where} ORDER BY run_id ASC, line_no ASC"
    return [_row_to_event_dict(r) for r in _fetch_all(index_path, sql, params, "events")]


def query_skipped_lines(
    index_path: Any,
    *,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query recorded skipped/corrupt/truncated ledger line reasons read-only."""
    clauses: List[str] = []
    params: List[Any] = []
    _bind_eq(clauses, params, "run_id", run_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT run_id, line_no, byte_offset, reason FROM skipped_lines {where} "
        "ORDER BY run_id ASC, line_no ASC"
    )
    return [
        {
            "run_id": r["run_id"],
            "line_no": r["line_no"],
            "byte_offset": r["byte_offset"],
            "reason": r["reason"],
        }
        for r in _fetch_all(index_path, sql, params, "skipped lines")
    ]


def query_verified_commits(
    index_path: Any,
    *,
    repo: Optional[str] = None,
    run_id: Optional[str] = None,
    branch: Optional[str] = None,
    include_unattested_remote_receipts: bool = False,
) -> List[Dict[str, Any]]:
    """Return driver-verified commits from the index.

    By default (per Round 1 HIGH 3 and Round 2 MEDIUM 5):
    - Includes ``merge`` events with ``status='merged'``, ``exit_code=0``,
      ``state IN (NULL, 'merged')``, and a valid ``commit`` SHA
      (``provenance='merge'``).
    - Includes local driver-verified ``receipt`` events with
      ``placement='local'``, ``status='completed'``, ``exit_code=0``,
      ``state IN (NULL, 'completed')``, and a valid ``commit`` SHA
      (``provenance='local_receipt'``).
    - Excludes non-local ``receipt.commit`` entries unless
      ``include_unattested_remote_receipts=True`` (tagged
      ``provenance='remote_receipt_unattested'``) because existing ledgers do
      not record whether remote ``receipt.commit`` came from ``ls-remote`` or
      unverified script stdout.
    - Never includes ``submit``, ``unknown_submitted``, failed receipts, or
      unmerged ``merge`` events.
    """
    merge_clause = (
        "(type = 'merge' AND status = 'merged' AND exit_code = 0 "
        "AND (state IS NULL OR state = 'merged'))"
    )
    local_receipt_clause = (
        "(type = 'receipt' AND placement = 'local' AND status = 'completed' "
        "AND exit_code = 0 AND (state IS NULL OR state = 'completed'))"
    )
    remote_receipt_clause = (
        "(type = 'receipt' AND (placement IS NULL OR placement != 'local') "
        "AND status = 'completed' AND exit_code = 0 "
        "AND (state IS NULL OR state = 'completed'))"
    )
    if include_unattested_remote_receipts:
        kind_clause = f"({merge_clause} OR {local_receipt_clause} OR {remote_receipt_clause})"
    else:
        kind_clause = f"({merge_clause} OR {local_receipt_clause})"

    clauses = ["commit_sha IS NOT NULL", kind_clause]
    params: List[Any] = []
    _bind_eq(clauses, params, "repo", repo)
    _bind_eq(clauses, params, "run_id", run_id)
    _bind_eq(clauses, params, "branch", branch)

    sql = (
        "SELECT * FROM events WHERE "
        + " AND ".join(clauses)
        + " ORDER BY COALESCE(timestamp_epoch, -1.0) ASC, run_id ASC, line_no ASC"
    )
    rows = _fetch_all(index_path, sql, params, "verified commits")

    results: List[Dict[str, Any]] = []
    for r in rows:
        if r["type"] == "merge":
            provenance = "merge"
        elif r["placement"] == "local":
            provenance = "local_receipt"
        else:
            provenance = "remote_receipt_unattested"
        results.append(
            {
                "run_id": r["run_id"],
                "type": r["type"],
                "provenance": provenance,
                "node": r["node"],
                "repo": r["repo"],
                "branch": r["branch"],
                "commit": r["commit_sha"],
                "sha": r["sha"],
                "pr_number": r["pr_number"],
                "placement": r["placement"],
                "lane": r["lane"],
                "agent": r["agent"],
                "model": r["model"],
                "launch_model": r["launch_model"],
                "family": r["family"],
                "attempt": r["attempt"],
                "fence": r["fence"],
                "timestamp_iso": r["timestamp_iso"],
                "timestamp_epoch": r["timestamp_epoch"],
            }
        )
    return results


def query_merges(
    index_path: Any,
    *,
    repo: Optional[str] = None,
    run_id: Optional[str] = None,
    status: Optional[str] = None,
    merged_only: bool = False,
) -> List[Dict[str, Any]]:
    """Return projected ``merge`` events from the index."""
    clauses = ["type = 'merge'"]
    params: List[Any] = []
    _bind_eq(clauses, params, "repo", repo)
    _bind_eq(clauses, params, "run_id", run_id)
    _bind_eq(clauses, params, "status", status)
    if merged_only:
        clauses.append("status = 'merged'")
        clauses.append("exit_code = 0")
        clauses.append("(state IS NULL OR state = 'merged')")

    sql = (
        "SELECT * FROM events WHERE "
        + " AND ".join(clauses)
        + " ORDER BY COALESCE(timestamp_epoch, -1.0) ASC, run_id ASC, line_no ASC"
    )
    rows = _fetch_all(index_path, sql, params, "merges")
    return [
        {
            "run_id": r["run_id"],
            "node": r["node"],
            "repo": r["repo"],
            "branch": r["branch"],
            "commit": r["commit_sha"],
            "sha": r["sha"],
            "pr_number": r["pr_number"],
            "risk": r["risk"],
            "status": r["status"],
            "state": r["state"],
            "exit_code": r["exit_code"],
            "timestamp_iso": r["timestamp_iso"],
            "timestamp_epoch": r["timestamp_epoch"],
        }
        for r in rows
    ]


def query_run_summaries(
    index_path: Any,
    *,
    run_id: Optional[str] = None,
    repo: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return factual per-run summaries across all indexed runs."""
    canonical_index_path = _resolve_index_path(index_path, must_exist=True)
    conn = _connect_readonly(canonical_index_path)
    try:
        src_clauses: List[str] = []
        src_params: List[Any] = []
        _bind_eq(src_clauses, src_params, "run_id", run_id)
        src_where = f"WHERE {' AND '.join(src_clauses)}" if src_clauses else ""
        source_rows = conn.execute(
            f"SELECT DISTINCT run_id FROM ledger_sources {src_where} ORDER BY run_id ASC",
            src_params,
        ).fetchall()
        run_ids = [r["run_id"] for r in source_rows]

        ev_clauses: List[str] = []
        ev_params: List[Any] = []
        _bind_eq(ev_clauses, ev_params, "run_id", run_id)
        _bind_eq(ev_clauses, ev_params, "repo", repo)
        ev_where = f"WHERE {' AND '.join(ev_clauses)}" if ev_clauses else ""
        event_rows = conn.execute(
            f"SELECT * FROM events {ev_where} ORDER BY run_id ASC, line_no ASC",
            ev_params,
        ).fetchall()

        skip_clauses: List[str] = []
        skip_params: List[Any] = []
        _bind_eq(skip_clauses, skip_params, "run_id", run_id)
        skip_where = f"WHERE {' AND '.join(skip_clauses)}" if skip_clauses else ""
        skip_rows = conn.execute(
            f"SELECT run_id, reason FROM skipped_lines {skip_where} ORDER BY run_id ASC, line_no ASC",
            skip_params,
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise RunIndexError(f"failed to query run summaries: {exc}") from exc
    finally:
        conn.close()

    if repo is not None:
        # When filtered by repo, only include runs that have matching events.
        run_ids = sorted({r["run_id"] for r in event_rows})
    else:
        known = set(run_ids)
        for r in event_rows:
            known.add(r["run_id"])
        for r in skip_rows:
            known.add(r["run_id"])
        run_ids = sorted(known)

    by_run_events: Dict[str, List[sqlite3.Row]] = {rid: [] for rid in run_ids}
    for r in event_rows:
        if r["run_id"] in by_run_events:
            by_run_events[r["run_id"]].append(r)

    by_run_skips: Dict[str, Dict[str, int]] = {rid: {} for rid in run_ids}
    for r in skip_rows:
        rid = r["run_id"]
        if rid in by_run_skips:
            reason = r["reason"]
            by_run_skips[rid][reason] = by_run_skips[rid].get(reason, 0) + 1

    summaries: List[Dict[str, Any]] = []
    for rid in run_ids:
        evs = by_run_events[rid]
        event_counts: Dict[str, int] = {}
        nodes = set()
        repos = set()
        verified_commits = set()
        merge_count = 0
        pr_opened_count = 0
        worker_releases = {
            "released": 0,
            "stopped_and_released": 0,
            "release_failed": 0,
            "other": 0,
        }
        in_tok = 0
        out_tok = 0
        cost_usd = 0.0
        duration_s = 0.0
        first_ts: Optional[Tuple[float, str]] = None
        last_ts: Optional[Tuple[float, str]] = None

        for r in evs:
            etype = r["type"]
            event_counts[etype] = event_counts.get(etype, 0) + 1
            if r["node"] is not None:
                nodes.add(r["node"])
            if r["repo"] is not None:
                repos.add(r["repo"])
            if etype == "pr_opened":
                pr_opened_count += 1
            if (
                etype == "merge"
                and r["status"] == "merged"
                and r["exit_code"] == 0
                and r["state"] in (None, "merged")
            ):
                merge_count += 1
                if r["commit_sha"] is not None:
                    verified_commits.add((r["repo"], r["commit_sha"]))
            elif (
                etype == "receipt"
                and r["placement"] == "local"
                and r["status"] == "completed"
                and r["exit_code"] == 0
                and r["state"] in (None, "completed")
                and r["commit_sha"] is not None
            ):
                verified_commits.add((r["repo"], r["commit_sha"]))
            if etype == "worker_release":
                st = r["status"]
                if st in ("released", "stopped_and_released", "release_failed"):
                    worker_releases[st] += 1
                else:
                    worker_releases["other"] += 1

            if r["usage_input_tokens"] is not None:
                in_tok += int(r["usage_input_tokens"])
            if r["usage_output_tokens"] is not None:
                out_tok += int(r["usage_output_tokens"])
            if r["usage_cost_usd"] is not None:
                cost_usd += float(r["usage_cost_usd"])
            if r["usage_duration_s"] is not None:
                duration_s += float(r["usage_duration_s"])

            if r["timestamp_epoch"] is not None and r["timestamp_iso"] is not None:
                pair = (float(r["timestamp_epoch"]), str(r["timestamp_iso"]))
                if first_ts is None or pair[0] < first_ts[0]:
                    first_ts = pair
                if last_ts is None or pair[0] > last_ts[0]:
                    last_ts = pair

        skip_counts = by_run_skips[rid]
        summaries.append(
            {
                "run_id": rid,
                "total_events": len(evs),
                "event_counts": {k: event_counts[k] for k in sorted(event_counts)},
                "nodes": sorted(nodes),
                "repos": sorted(repos),
                "verified_commit_count": len(verified_commits),
                "merge_count": merge_count,
                "pr_opened_count": pr_opened_count,
                "worker_releases": worker_releases,
                "usage": {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cost_usd": round(cost_usd, 6),
                    "duration_s": round(duration_s, 6),
                },
                "skipped_line_count": sum(skip_counts.values()),
                "skipped_reasons": {k: skip_counts[k] for k in sorted(skip_counts)},
                "first_timestamp_iso": first_ts[1] if first_ts is not None else None,
                "last_timestamp_iso": last_ts[1] if last_ts is not None else None,
                **_concurrency(evs),
            }
        )
    return summaries
