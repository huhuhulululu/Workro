# Model-lineage table (see `docs/specs/highrisk-gate.md` model-lineage paragraph)

## Today (origin/main)

| Reader | Location | Behavior |
|---|---|---|
| Accept | `accept.py:908` `infer_family_from_model` | Strip, lower; exact `_FAMILY_ALIASES` (`accept.py:170`, `914-915`) first; else first `startswith` in `_MODEL_PREFIX_TO_FAMILY` (`accept.py:182`); only on full-string miss, basename retry on segment after last `/` scans prefixes only and does not repeat the exact-alias match (`accept.py:919-923`); else `None` (`accept.py:998` refuses `unknown_reviewer_family`). |
| Exec-local | `exec_local.py:401` `_compatible_families`, `exec_local.py:419` `_infer_family` | `codex`/`grok`/`cursor`/`claude` → one family; `agy` in `_compatible_families`: `claude-`→`anthropic`, `gemini-`→`google`, else `{google, anthropic}` (`exec_local.py:411-415`); `_infer_family` on `agy` checks only `claude-`, else `google` (`exec_local.py:429`); raises on unknown agent. |
| Route exclusion | `scheduler.py:796` `resolve_review_exclusion`, `cli.py:901-905` | Empty upstream: `writer` must be `verified` (`scheduler.py:826-829`) or blocks `unknown_writer_family`. Nonempty upstream: per writer use `actual_map` or `writer.actual.family` (`scheduler.py:845-853`); if missing, require known gateway group or block `unknown_writer_family_and_gateway_group` (`scheduler.py:855-864`); add group families, then also add `route.family` or `_AGENT_TO_FAMILY` (`scheduler.py:22`, `886-892`) — not instead of group. `review_exclusion` at `scheduler.py:1518`. Blocked review `route`: `_route_excluded`, no ledger append. |
| Accept agent map | `accept.py:65` `_SINGLE_FAMILY_AGENTS` | Receipt cross-check at `accept.py:2978`; `cursor` and `agy` absent. |
| Accept aliases | `accept.py:170` `_FAMILY_ALIASES` | Used by `normalize_family` and `infer_family_from_model`. |
| Route account map | `route.py:572` `_account_family_for_model` | `readings-map` `model_families` exact key, else `account.family`. |
| Readings lane default | `readings.py:52-61` `LANE_META` | Lane → default family for snapshots. |
| Readings agy group | `readings.py:554` `_infer_agy_family` | Group-name substrings, default `google`; used at `readings.py:731`. |
| Bundle gate | `route.py:1006` `_model_family_gate_reason`, `route.py:1624` `_derive_family_from_model` | Only reader of `routing.model_family` (`config/routing.json:72`); non-bundle `route()` uses rating `family` label (`route.py:1405`). |

Duplicate prefix tables: `accept.py:182`, `exec_local.py:411-415` (`agy` only), `config/routing.json` `model_family`, `route.py:1624` (bundle path only).

## State

- **Module:** `src/workro/model_lineage.py` — `PREFIX_TO_FAMILY` copied from today's `_MODEL_PREFIX_TO_FAMILY` (`accept.py:182`) and one exported `infer_family_from_model(model: str) -> str | None`.
- **Shape:** lowercase canonical family token per model prefix string.
- **Rule:** exact `_FAMILY_ALIASES` match first (same tokens as `accept.py:170`); then longest matching prefix wins; equal-length tie → `None`.
- **Normalization:** strip, lower; only when the full string matches nothing, apply the basename retry to the segment after the last `/` using the prefix scan only (no alias step, matching today's accept behavior so nothing changes for existing inputs).
- **No entry:** lookup returns `None`. Accept refuses (`unknown_reviewer_family` / `missing_writer_actual_identity`). Route exclusion treats unverified writer as unknown and blocks; `route` appends nothing. Exec-local rejects contradictory `family` on launch manifest.
- **Labels:** `ratings[].family`, `route.family`, receipt `family` are claims checked against inferred family; mismatch is rejected, not a second countable family.
- **Config:** `routing.model_family` stays; bundle path keeps reading it exactly as today until a follow-up removes the key.

## Acceptance (each names one negative test)

1. **Parity** — wherever lookup returns a family, accept, exec-local (`_infer_family`), and route exclusion agree on every table row; crossed cases: (a) agent `cursor`, model `gpt-5.4` → all three return `openai` after the change (today exec-local returns `cursor`); (b) two-family agent `agy`, model `unknown-model` (matching no alias and no table prefix) → lookup returns `None` and `_compatible_families` stays `{google, anthropic}` as today (not a refusal); parity is not asserted on lookup miss for the compat set; **fails:** `test_lineage_reader_drift`.
2. **Unknown model** — absent table entry blocks review `route` with no ledger event; **fails:** `test_route_unknown_model_appends_nothing`.
3. **Single family per model** — two ratings, same model, different `family` labels, exclusion counts one writer family; **fails:** `test_dual_label_same_model_counts_one_family`.
4. **Replay** — pre-migration ledgers replay bit-identically; **fails:** `test_legacy_ledger_replay_unchanged`.
5. **Ambiguous prefix** — equal-length tie in the code table returns `None`; `test_conflicting_prefix_families_unknown_model` stays unchanged (bundle path still reads `routing.model_family`); **fails:** `test_lineage_equal_length_prefix_tie_returns_none`.

## Implementation touch list

| File | Change |
|---|---|
| `src/workro/model_lineage.py` | **add** canonical table + lookup |
| `src/workro/accept.py` | import lookup; **delete** `_MODEL_PREFIX_TO_FAMILY` |
| `src/workro/exec_local.py` | **delete** agent/`agy` prefix branches; derive from lookup (+ agent allowlist for compat set) |
| `src/workro/scheduler.py` | **delete** `_AGENT_TO_FAMILY` model bypass; infer writer `route.model` via lookup |