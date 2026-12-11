"""Standalone, opt-in Stage 1 cross-run shadow index backed by SQLite WAL.

Implements Stage 1 of ``docs/design-cross-run-index.md`` as a strictly opt-in,
read-only-on-ledgers shadow projection. This module:

- Projects only the 6 Stage 1 event types and 23 whitelisted ledger fields
  (plus deterministic ``run_id``) by importing the existing schema whitelists
  directly from :mod:`workro.ledger` rather than duplicating them.
- Never writes into any run's ``state_dir`` and never creates ``ledger.jsonl``
  or ``ledger.jsonl.lock`` inside a ``state_dir``.
- Never participates in gating, routing, or acceptance decisions, and has zero
  wiring into ``bin/workro-run``, ``cli.py``, or any existing module.
- Uses stdlib ``sqlite3`` in WAL mode with two-phase lock-order discipline:
  Phase 1 scans per-run ledgers read-only with NO index lock held (preventing
  AB-BA deadlocks with executors holding ledger locks across I/O), and Phase 2
  commits inside a serialized ``BEGIN IMMEDIATE`` transaction guarded by a
  monotonic per-source watermark check so a concurrent ``rebuild_index`` cannot
  silently overwrite newer events already committed by ``update_index``
  (resolving Round 2 Review Finding HIGH 1).

Conservative choices for open questions in ``docs/design-cross-run-index.md`` §8:

1. **Orphan pre-claim cleanup (§8.1)**: Choose the most conservative option —
   require explicit operator ``worker_release``; ``rebuild_index`` never
   silently clears or fabricates release state for unresolved pre-claims or
   dispatches. Stage 1 projects committed ledger facts only and performs no
   gating or pre-claim cleanup.
2. **Index rotation and retention (§8.2)**: Choose the most conservative
   option — no automatic rotation, pruning, or silent deletion of historical
   rows. Every rebuild retains all projected events from the caller-supplied
   ``state_dirs`` deterministically so rebuilds remain idempotent and audit
   records are never dropped automatically.
3. **``max_inflight_dispatches_by_placement`` compatibility period (§8.3)**:
   Choose the most conservative option — retain the existing placement cap
   stacked alongside any future lane cap (stricter limit wins) during a
   compatibility period rather than dropping it on day one. In Stage 1 this
   module performs no gating at all and faithfully projects both ``placement``
   and ``lane`` (preserving non-local ``placement``/``lane`` pairs per Round 2
   LOW 2).
4. **Cross-run ``export.py`` handover correlation (§8.4)**: Choose the most
   conservative option — keep standalone cross-run summaries only and do not
   add ``handover`` correlation keys or modify/replace ``export.py``, keeping
   the Stage 1 privacy surface minimal.

Additional Round 2 review findings addressed conservatively:

- **HIGH 1**: Transactional SQLite WAL rebuild with monotonic watermark CAS
  check and Phase 1 re-scan retry prevents stale rebuild snapshots from
  clobbering newer concurrent updates.
- **MEDIUM 1**: ``update_index`` and ``rebuild_index`` share one canonical
  ``derive_run_id(state_dir)`` handle (no paths stored) and key rows by
  ``(source_id, line_no)`` where ``source_id`` is a SHA-256 of the real ledger
  path.
- **MEDIUM 2**: Recovery is exposed directly via ``rebuild_index`` in this
  standalone module without modifying ``cli.py``.
- **MEDIUM 3**: Strict format validation is enforced on ``repo``, ``branch``,
  ``sha``, ``commit``, and ``launch_model`` in addition to ``ledger`` schema
  and sensitive-pattern checks.
- **MEDIUM 4**: Stage 1 makes no gating inflight claims; per-run summaries
  report factual projected counts including ``worker_release`` statuses and
  terminal ``receipt`` counts separately.
- **MEDIUM 5**: ``query_verified_commits`` treats only ``merge`` events
  (``status="merged"``, ``exit_code=0``) and local driver-verified completed
  ``receipt`` events (``placement="local"``, ``status="completed"``,
  ``exit_code=0``) as verified by default. Non-local ``receipt.commit`` entries
  lack verification provenance in existing ledgers and are excluded unless
  callers explicitly opt in via ``include_unattested_remote_receipts=True``.
  Unverified ``submit`` events are never returned as verified commits.
- **LOW 1**: Process-wide mutex keyed by canonical ``index_path`` serializes
  multi-threaded callers alongside cross-process ``flock`` on
  ``<index_path>.lock`` during Phase 2 only.
- **LOW 2**: Local ``placement`` normalization applies only to
  ``exec_local.LOCAL_LANES`` values and never clobbers remote or
  ``cursor_cloud`` events carrying explicit ``placement`` and ``lane``.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from .run_index_query import (
    query_events,
    query_merges,
    query_run_summaries,
    query_skipped_lines,
    query_verified_commits,
)
from .run_index_write import (
    PROJECTED_EVENT_TYPES,
    PROJECTED_FIELD_SCHEMAS,
    PROJECTED_FIELDS,
    PROJECTED_USAGE_SCHEMAS,
    PROJECTED_USAGE_FIELDS,
    SKIP_REASONS,
    RunIndexError,
    derive_run_id,
    rebuild_index,
    update_index,
)

# Optional deterministic test hook (None in production; never used for sleeping).
# Assigned on this module so tests that set run_index._TEST_HOOK are observed
# by writers, which read the attribute at call time.
_TEST_HOOK: Optional[Callable[[str, Dict[str, Any]], None]] = None
