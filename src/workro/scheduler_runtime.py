"""Ledger-backed claim, lease, and replay runtime for the task scheduler."""

import os

from workro.ledger import Ledger, _is_finite_number, _is_strict_int
from workro.redclass import VALID_RED_CLASSES, classify_failure
from .scheduler_graph import (
    RISK_LEVELS, GraphError, generate_review_nodes, validate_graph, _compute_ancestors,
    review_upstream_map, has_valid_mainline, paths_overlap, _resolve_now, _node_feature_key,
    fill_priority, resolve_review_exclusion, classify_bound_receipt, _resolve_claimed_and_model,
    _normalize_family, replay_lineage, _validate_implement_provenance,
    normalize_path, _normalize_overlap_path, _has_glob_meta,
    extract_shared_resources, _PATH_NORMALIZED_RESOURCE_KINDS,
)


def _fail(message, code):
    raise GraphError(message, code=code)


def _nonempty(value, message, code):
    if not isinstance(value, str) or not value.strip():
        _fail(message, code)
    return value.strip()


def _extend_lease(current, proposed):
    return proposed if current is None else max(current, proposed)


def _lease_timestamp(lease_seconds, now):
    if not _is_finite_number(lease_seconds) or lease_seconds <= 0:
        _fail("lease_seconds must be > 0", "invalid_lease")
    return _resolve_now(now)


def _idle_state(nid):
    return {
        "node": nid, "attempts": 0, "attempt": 0, "fence": 0, "lease_until": None,
        "heartbeat": None, "active": False, "done": False, "unknown_submitted": False,
        "needs_you_reported": False, "status": "idle",
    }


def _open_claim(snap, node_id, fence=None):
    st = snap["states"].get(node_id)
    if st is None or not st["active"] or st["done"] or st["unknown_submitted"] or st.get("status") == "superseded":
        return None
    if fence is not None and fence != st["fence"]:
        return None
    return st


def _live_claim(st, fence):
    return (
        st["active"]
        and not st["done"]
        and not st["unknown_submitted"]
        and st.get("status") != "superseded"
        and fence == st["fence"]
    )


def _parse_overlap_entry(raw_path):
    """Classify a validated path/glob into (norm_path, prefix_tuple, is_glob, overlap_path)."""
    norm_path = normalize_path(raw_path)
    overlap_path = _normalize_overlap_path(norm_path)
    segs = tuple(overlap_path.split("/"))
    if not _has_glob_meta(segs):
        return (norm_path, segs, False, overlap_path)
    if segs[-1] == "**" and not _has_glob_meta(segs[:-1]):
        return (norm_path, segs[:-1], False, overlap_path)
    lit_len = 0
    for seg in segs:
        if "*" in seg or "?" in seg or "[" in seg:
            break
        lit_len += 1
    return (norm_path, segs[:lit_len], True, overlap_path)


class _PathOverlapIndex:
    """Prefix-indexed path/glob overlap detector equivalent to pairwise paths_overlap."""

    __slots__ = ("_exact_nodes", "_exact_desc", "_glob_nodes", "_glob_desc")

    def __init__(self):
        self._exact_nodes = {}
        self._exact_desc = {}
        self._glob_nodes = {}
        self._glob_desc = {}

    def add_entry(self, nid, entry):
        norm_path, prefix, is_glob, overlap_path = entry
        item = (nid, norm_path, overlap_path)
        nodes_map = self._glob_nodes if is_glob else self._exact_nodes
        desc_map = self._glob_desc if is_glob else self._exact_desc
        nodes_map.setdefault(prefix, []).append(item)
        for depth in range(len(prefix)):
            desc_map.setdefault(prefix[:depth], []).append(item)

    def add_entries(self, nid, entries):
        for entry in entries:
            self.add_entry(nid, entry)

    def find_conflict(self, nid, entries, ancestors):
        """Return (other_nid, other_norm_path, norm_path) for first unordered overlap, or None."""
        if not entries:
            return None
        anc_nid = ancestors[nid]
        exact_nodes = self._exact_nodes
        exact_desc = self._exact_desc
        glob_nodes = self._glob_nodes
        glob_desc = self._glob_desc
        for norm_path, prefix, is_glob, overlap_path in entries:
            for depth in range(len(prefix) + 1):
                key = prefix[:depth]
                bucket = exact_nodes.get(key)
                if bucket:
                    for other_nid, other_norm, other_ov in bucket:
                        if other_nid == nid or other_nid in anc_nid or nid in ancestors[other_nid]:
                            continue
                        if not is_glob or paths_overlap(other_ov, overlap_path):
                            return (other_nid, other_norm, norm_path)
                gbucket = glob_nodes.get(key)
                if gbucket:
                    for other_nid, other_norm, other_ov in gbucket:
                        if other_nid == nid or other_nid in anc_nid or nid in ancestors[other_nid]:
                            continue
                        if paths_overlap(other_ov, overlap_path):
                            return (other_nid, other_norm, norm_path)
            dbucket = exact_desc.get(prefix)
            if dbucket:
                for other_nid, other_norm, other_ov in dbucket:
                    if other_nid == nid or other_nid in anc_nid or nid in ancestors[other_nid]:
                        continue
                    if not is_glob or paths_overlap(other_ov, overlap_path):
                        return (other_nid, other_norm, norm_path)
            gdbucket = glob_desc.get(prefix)
            if gdbucket:
                for other_nid, other_norm, other_ov in gdbucket:
                    if other_nid == nid or other_nid in anc_nid or nid in ancestors[other_nid]:
                        continue
                    if paths_overlap(other_ov, overlap_path):
                        return (other_nid, other_norm, norm_path)
        return None


class Scheduler:
    """Durable, ledger-backed batch scheduler with atomic claims, leases, and fencing."""

    def __init__(
        self, nodes, ledger, *, gateway_groups=None, candidate_families=None,
        review_drafts=0, active_stack_layers=0, auto_generate_reviews=False,
        approved_plans=None, enforce_high_risk_topology=False, writer_bindings=None,
        check_overlaps=True,
    ):
        init_events = getattr(self, "_init_events", None)
        if hasattr(self, "_init_events"):
            del self._init_events
        if not isinstance(ledger, Ledger):
            raise TypeError("ledger must be a Ledger instance")
        if auto_generate_reviews:
            nodes = generate_review_nodes(nodes)
        self.ledger = ledger
        validate_graph(
            nodes, approved_plans=approved_plans, check_owned_files=False,
            check_overlaps=False, enforce_high_risk_topology=enforce_high_risk_topology,
        )
        self.nodes = {n["id"]: dict(n) for n in nodes}
        self._node_order = [n["id"] for n in nodes]
        self._ancestors = _compute_ancestors(self.nodes)
        self._owned_entries = {
            nid: tuple(_parse_overlap_entry(p) for p in (node.get("owned_files") or ()))
            for nid, node in self.nodes.items()
        }
        self.review_upstreams = review_upstream_map(self.nodes, self._ancestors, writer_bindings)
        self.gateway_groups = dict(gateway_groups or {})
        self.candidate_families = None if candidate_families is None else frozenset(candidate_families)
        self.review_drafts = int(review_drafts)
        self.active_stack_layers = int(active_stack_layers)
        self._approved_plans = None if approved_plans is None else dict(approved_plans)
        self.shelved_mainline_nodes = frozenset(
            nid for nid, node in self.nodes.items() if not has_valid_mainline(node)
        )
        if check_overlaps:
            self._check_shared_resource_overlaps()
            snap = self._replay_locked(events=init_events)
            self._check_owned_file_overlaps(snap)

    @staticmethod
    def _unowned(snapshot):
        return {
            nid for nid, state in snapshot["states"].items()
            if state["status"] in ("failed", "needs_human", "released")
        }

    def _build_overlap_index(self, node_ids):
        index = _PathOverlapIndex()
        owned_entries = self._owned_entries
        for nid in node_ids:
            entries = owned_entries.get(nid)
            if entries:
                index.add_entries(nid, entries)
        return index

    def _check_shared_resource_overlaps(self):
        ancestors = self._ancestors
        exact_owners = {}
        path_indices = {}
        for nid in self._node_order:
            raw = self.nodes[nid].get("shared_resources")
            if raw is None:
                continue
            shared = extract_shared_resources(self.nodes[nid])
            if not shared:
                continue
            anc_nid = ancestors[nid]
            for kind, name in shared:
                key = (kind, name)
                prev = exact_owners.get(key)
                if prev:
                    for other_nid in prev:
                        if other_nid != nid and other_nid not in anc_nid and nid not in ancestors[other_nid]:
                            _fail(
                                f"nodes {other_nid!r} and {nid!r} conflict on shared_resources {[key]!r} without hard_deps ordering",
                                "overlapping_shared_resources",
                            )
                if kind in _PATH_NORMALIZED_RESOURCE_KINDS:
                    idx = path_indices.get(kind)
                    if idx is None:
                        idx = path_indices[kind] = _PathOverlapIndex()
                    entry = _parse_overlap_entry(name)
                    conflict = idx.find_conflict(nid, (entry,), ancestors)
                    if conflict is not None:
                        other_nid, other_norm, _norm = conflict
                        other_key = (kind, _normalize_overlap_path(other_norm))
                        pair = sorted({other_key, key})
                        _fail(
                            f"nodes {other_nid!r} and {nid!r} conflict on shared_resources {pair!r} without hard_deps ordering",
                            "overlapping_shared_resources",
                        )
                    idx.add_entry(nid, entry)
                exact_owners.setdefault(key, []).append(nid)

    def _check_owned_file_overlaps(self, snapshot):
        unowned = self._unowned(snapshot)
        states = snapshot["states"]
        ancestors = self._ancestors
        owned_entries = self._owned_entries
        index = _PathOverlapIndex()
        pending = []
        for nid in self._node_order:
            if nid in unowned:
                continue
            entries = owned_entries[nid]
            if not entries:
                continue
            if states[nid]["done"]:
                # Already-settled nodes cannot concurrently conflict with each other;
                # keep them indexed so active/idle nodes still reject undeclared overlaps.
                index.add_entries(nid, entries)
            else:
                pending.append((nid, entries))
        for nid, entries in pending:
            conflict = index.find_conflict(nid, entries, ancestors)
            if conflict is not None:
                other_nid, other_norm, norm_path = conflict
                _fail(
                    f"nodes {other_nid!r} and {nid!r} have overlapping owned_files ({other_norm!r}, {norm_path!r}) without hard_deps ordering",
                    "overlapping_owned_files",
                )
            index.add_entries(nid, entries)

    def _ownership_conflict(self, node_id, owners, *, index=None):
        entries = self._owned_entries.get(node_id)
        if not entries:
            return False
        if index is None:
            index = self._build_overlap_index(owners)
        return index.find_conflict(node_id, entries, self._ancestors) is not None

    def _event_matches_node(self, event, nid):
        node_graph, ev_graph = self.nodes[nid].get("graph"), event.get("graph")
        return event.get("node") == nid and (not (node_graph and ev_graph) or node_graph == ev_graph)

    def _replay_state_locked(self, *, verify_writer_models=False, events=None):
        """Replay durable scheduler state and model-lineage errors (caller must hold ledger lock)."""
        if events is None:
            events = self.ledger.read_events()
        max_fence = 0
        states = {nid: _idle_state(nid) for nid in self.nodes}
        actual_families, actual_errors = {}, {}
        active_submits = {nid: None for nid in self.nodes}
        active_submit_models, completed_receipts = {}, {nid: None for nid in self.nodes}
        needs_you, needs_you_seen = [], set()
        test_red_counts, infra_red_counts = {}, {}
        failure_samples, shelved_features = {}, {}
        invalid_claims = set()

        def clear_work(nid, *, models=True, receipts=False, families=False, errors=False):
            active_submits[nid] = None
            if models:
                active_submit_models.pop(nid, None)
            if receipts:
                completed_receipts[nid] = None
            if families:
                actual_families.pop(nid, None)
            if errors:
                actual_errors.pop(nid, None)

        def settle(st, status, *, done=False, active=False):
            st.update(done=done, active=active, lease_until=None, status=status)

        for ev in events:
            fence_ev = ev.get("fence")
            if _is_strict_int(fence_ev) and fence_ev > max_fence:
                max_fence = fence_ev
            etype, nid = ev.get("type"), ev.get("node")
            if etype == "reject" and ev.get("feature") and ev.get("reason") in VALID_RED_CLASSES:
                feat = ev["feature"]
                if ev["reason"] == "test_red":
                    rounds = test_red_counts[feat] = test_red_counts.get(feat, 0) + 1
                    if ev.get("sample_ref"):
                        failure_samples[feat] = ev["sample_ref"]
                    if rounds >= 3 or ev.get("status") == "shelved":
                        shelved_features[feat] = {
                            "rounds": rounds, "sample_ref": failure_samples.get(feat),
                        }
                else:
                    infra_red_counts[feat] = infra_red_counts.get(feat, 0) + 1
            if nid not in states or not self._event_matches_node(ev, nid):
                continue
            st = states[nid]
            if etype == "reject":
                if not st["unknown_submitted"] and st["fence"] >= 1 and ev.get("fence") == st["fence"]:
                    was_done = st["done"]
                    settle(st, "rejected")
                    invalid_claims.discard(nid)
                    clear_work(nid, receipts=True, families=True, errors=True)
                    if was_done:
                        for dep_nid, dep_st in states.items():
                            if (
                                dep_st["active"]
                                and not dep_st["unknown_submitted"]
                                and dep_nid not in invalid_claims
                                and nid in self._ancestors[dep_nid]
                            ):
                                has_submit = active_submits.get(dep_nid) is not None
                                settle(dep_st, "superseded", active=has_submit)
                                if has_submit:
                                    active_submit_models.pop(dep_nid, None)
                                    completed_receipts[dep_nid] = None
                                    actual_families.pop(dep_nid, None)
                                    actual_errors.pop(dep_nid, None)
                                else:
                                    clear_work(dep_nid, receipts=True, families=True, errors=True)
                continue
            if etype == "claim":
                if ev.get("state") == "write_ahead" or ev.get("status") == "write_ahead":
                    continue
                fence, attempt = ev.get("fence", 0), ev.get("attempt", 1)
                lease_until, ts = ev.get("lease_until"), ev.get("timestamp")
                if ev.get("status") == "heartbeat":
                    if _live_claim(st, fence):
                        if lease_until is not None:
                            st["lease_until"] = _extend_lease(st["lease_until"], float(lease_until))
                        if ts is not None:
                            st["heartbeat"] = float(ts)
                elif not st["unknown_submitted"] and not st["done"]:
                    st.update(
                        attempts=max(st["attempts"], int(attempt)), attempt=int(attempt),
                        fence=int(fence),
                        lease_until=None if lease_until is None else float(lease_until),
                        heartbeat=None if ts is None else float(ts),
                        active=True, done=False, status="claimed",
                    )
                    if all(states[dep]["done"] for dep in self._ancestors[nid]):
                        invalid_claims.discard(nid)
                    else:
                        invalid_claims.add(nid)
                    clear_work(nid, receipts=True, errors=True)
                continue
            if etype == "submit" and _live_claim(st, ev.get("fence")) and _is_strict_int(ev.get("attempt")) and ev["attempt"] == st["attempt"] and ev.get("status") == "submitted" and ev.get("state") in (None, "submitted"):
                active_submits[nid] = {
                    "attempt": ev["attempt"], "fence": ev["fence"], "sample_ref": ev.get("sample_ref"),
                    "placement": ev.get("placement"), "node_type": ev.get("node_type"),
                    "family": ev.get("family"),
                }
                if verify_writer_models and "model" in ev:
                    active_submit_models[nid] = ev["model"]
                else:
                    active_submit_models.pop(nid, None)
                continue
            if etype == "release":
                if ev.get("status") == "ownership_released":
                    continue
                if ev.get("status") == "released" and not st["unknown_submitted"] and not st["done"] and ev.get("fence", 0) == st["fence"]:
                    st.update(active=False, lease_until=None, status="released")
                    active_submits[nid] = None
                    invalid_claims.discard(nid)
                elif _live_claim(st, ev.get("fence")):
                    settle(st, "idle")
                    clear_work(nid)
                    invalid_claims.discard(nid)
                elif (
                    st["active"]
                    and st.get("status") == "superseded"
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                ):
                    settle(st, "superseded")
                    clear_work(nid, receipts=True, families=True, errors=True)
                    invalid_claims.discard(nid)
                continue
            if etype == "unknown_submitted" and not st["done"] and ev.get("fence") == st["fence"]:
                st.update(
                    active=True, unknown_submitted=True, needs_you_reported=True, status="unknown_submitted",
                )
                clear_work(nid)
                report_key = (nid, st["attempt"], st["fence"])
                if report_key not in needs_you_seen:
                    needs_you_seen.add(report_key)
                    needs_you.append({
                        "node": nid, "attempt": st["attempt"], "fence": st["fence"],
                        "timestamp": ev.get("timestamp"),
                        "reason": ev.get("reason", "lease_expired_unknown"),
                    })
                continue
            if etype != "receipt":
                continue
            if (
                st["active"]
                and st.get("status") == "superseded"
                and not st["done"]
                and not st["unknown_submitted"]
                and ev.get("fence") == st["fence"]
            ):
                if classify_bound_receipt(ev, active_submits.get(nid)) is not None:
                    settle(st, "superseded")
                    invalid_claims.discard(nid)
                    clear_work(nid, receipts=True, families=True, errors=True)
                continue
            if not _live_claim(st, ev.get("fence")):
                continue
            sub = active_submits.get(nid)
            verdict = classify_bound_receipt(ev, sub)
            if verdict == "done":
                has_model = nid in active_submit_models
                sub_model = active_submit_models.pop(nid, None)
                settle(st, "done", done=True)
                invalid_claims.discard(nid)
                active_submits[nid] = None
                completed_receipts[nid] = dict(ev)
                raw_fam = sub.get("family") if sub is not None else None
                if verify_writer_models and has_model:
                    resolved, err = _resolve_claimed_and_model(raw_fam, sub_model)
                    if err is not None:
                        actual_families.pop(nid, None)
                        actual_errors[nid] = err
                    elif resolved is not None:
                        actual_families[nid] = resolved
                        actual_errors.pop(nid, None)
                else:
                    fam = _normalize_family(raw_fam)
                    if fam is not None:
                        actual_families[nid] = fam
            elif verdict in ("failed", "needs_human"):
                settle(st, verdict)
                invalid_claims.discard(nid)
                clear_work(nid, receipts=True)

        for nid in self._node_order:
            if not states[nid]["active"]:
                continue
            if (states[nid]["unknown_submitted"] or states[nid].get("status") == "superseded") and nid not in invalid_claims:
                continue
            unmet = [dep for dep in (self.nodes[nid].get("hard_deps") or []) if not states[dep]["done"]]
            if unmet:
                _fail(
                    f"active ledger claim for node {nid!r} has unmet hard_deps {unmet!r}",
                    "unmet_dependency_claim",
                )
        snap = {
            "max_fence": max_fence, "states": states, "actual_families": actual_families,
            "active_submits": active_submits, "completed_receipts": completed_receipts,
            "needs_you": needs_you, "test_red_counts": test_red_counts,
            "infra_red_counts": infra_red_counts, "failure_samples": failure_samples,
            "shelved_features": shelved_features,
        }
        if verify_writer_models:
            snap["lineage"] = replay_lineage(events, self.review_upstreams)
            snap["events"] = events
        return snap, actual_errors

    def _replay_locked(self, *, events=None):
        """Replay durable scheduler state from the ledger (caller must hold ledger lock)."""
        return self._replay_state_locked(events=events)[0]

    def _active_stacked_layers(self, states):
        stacked = sum(
            1 for nid, st in states.items()
            if st["active"] and not st["done"] and st.get("status") != "superseded"
            and (self.nodes[nid].get("stack_depth") or 0) >= 1
        )
        return stacked + self.active_stack_layers

    def _compute_ready_and_blocked(self, snap, actual_errors=None):
        states, shelved = snap["states"], snap["shelved_features"]
        backpressure = self.review_drafts > 3 or self._active_stacked_layers(states) >= 1
        ready_nodes, blocked_reviews = [], {}
        unowned = self._unowned(snap)
        owners = states.keys() - unowned
        owners_index = None
        for nid in self._node_order:
            node, st = self.nodes[nid], states[nid]
            if st["active"] or st["done"] or st["unknown_submitted"]:
                continue
            if st["status"] == "released":
                continue
            if nid in unowned:
                if owners_index is None:
                    owners_index = self._build_overlap_index(owners)
                if self._ownership_conflict(nid, owners, index=owners_index):
                    continue
            if nid in self.shelved_mainline_nodes or _node_feature_key(node) in shelved:
                continue
            if not all(states[dep]["done"] for dep in self._ancestors[nid]):
                continue
            if node["type"] == "implement" and backpressure:
                continue
            out_node = dict(node)
            if node["type"] == "review":
                excl = self._review_exclusion(node, snap, actual_errors)
                if excl["blocked"]:
                    blocked_reviews[nid] = excl["reason"]
                    continue
                out_node["exclude_families"] = sorted(excl["excluded"])
                out_node["eligible_families"] = sorted(excl["eligible"])
            ready_nodes.append(out_node)
        ready_nodes.sort(key=lambda node: fill_priority(node))
        return ready_nodes, blocked_reviews

    def _locked_replay(self):
        with self.ledger.exclusive_lock():
            return self._replay_locked()

    def _verified_pair(self):
        return self._replay_state_locked(verify_writer_models=True)

    @property
    def claims(self):
        snap = self._locked_replay()
        return {
            nid: dict(st) for nid, st in snap["states"].items()
            if st["active"] or st["done"] or st["unknown_submitted"]
        }

    @property
    def needs_you_reports(self):
        return list(self._locked_replay()["needs_you"])

    @property
    def shelved_features(self):
        return {key: dict(value) for key, value in self._locked_replay()["shelved_features"].items()}

    def _ready_locked(self, now):
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, errs = self._verified_pair()
            return self._compute_ready_and_blocked(snap, actual_errors=errs)

    def ready(self, *, now=None):
        """Return all currently ready nodes ordered by Plan §5.1 fill priority."""
        ready_nodes, _blocked = self._ready_locked(now)
        target = os.environ.get("WORKRO_NEXT_NODE")
        return [node for node in ready_nodes if node["id"] == target] if target else ready_nodes

    def blocked_reviews(self, *, now=None):
        """Return {node_id: reason} for dependency-ready reviews blocked by exclusion rules."""
        _ready, blocked = self._ready_locked(now)
        return blocked

    def review_exclusion(self, node_id, *, now=None):
        """Verify writer lineage for routing even when the review is already claimed."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, errs = self._verified_pair()
            return self._review_exclusion(self.nodes[node_id], snap, errs)

    def _review_exclusion(self, node, snap, actual_errors):
        return resolve_review_exclusion(
            node, self.nodes, gateway_groups=self.gateway_groups,
            candidate_families=self.candidate_families, actual_families=snap["actual_families"],
            ancestors=self._ancestors, actual_errors=actual_errors,
            upstreams=self.review_upstreams, lineage=snap["lineage"], events=snap["events"],
        )

    def _node_event(self, etype, nid, *, attempt, fence, ts, **fields):
        node = self.nodes[nid]
        ev = {
            "type": etype, "node": nid, "node_type": node["type"],
            "attempt": attempt, "fence": fence, "timestamp": ts,
        }
        ev.update(fields)
        if node.get("graph"):
            ev["graph"] = node["graph"]
        return ev

    @staticmethod
    def _claim_view(node_id, attempt, fence, lease_until, ts):
        return {
            "node": node_id, "attempt": attempt, "fence": fence, "lease_until": lease_until,
            "heartbeat": ts, "done": False, "unknown_submitted": False,
        }

    def _build_claim_event(self, nid, attempt, fence, ts, lease_until):
        ev = self._node_event(
            "claim", nid, attempt=attempt, fence=fence, ts=ts,
            lease_until=lease_until, status="claimed",
        )
        node = self.nodes[nid]
        if node.get("repo"):
            ev["repo"] = node["repo"]
        if node.get("risk") in RISK_LEVELS:
            ev["risk"] = node["risk"]
        return ev

    def _mint_claim(self, snap, nid, ts, lease_seconds, fence):
        attempt = snap["states"][nid]["attempts"] + 1
        lease_until = ts + float(lease_seconds)
        return (
            self._build_claim_event(nid, attempt, fence, ts, lease_until),
            self._claim_view(nid, attempt, fence, lease_until, ts),
        )

    def _guard_claim(self, node_id, snap):
        if node_id not in self.nodes:
            _fail(f"unknown node {node_id!r}", "unknown_node")
        if node_id in self.shelved_mainline_nodes:
            _fail(f"node {node_id!r} shelved: missing valid mainline", "node_shelved_no_mainline")
        feat = _node_feature_key(self.nodes[node_id])
        if feat in snap["shelved_features"]:
            _fail(f"feature {feat!r} shelved after 3 test_red rounds", "feature_shelved")

    def claim(self, node_id, lease_seconds=600, *, now=None):
        """Atomically claim a single ready node and persist its claim event."""
        ts = _lease_timestamp(lease_seconds, now)
        with self.ledger.exclusive_lock():
            snap, errs = self._verified_pair()
            self._guard_claim(node_id, snap)
            ready_nodes, blocked = self._compute_ready_and_blocked(snap, actual_errors=errs)
            if node_id in blocked:
                _fail(blocked[node_id], blocked[node_id])
            if node_id not in {node["id"] for node in ready_nodes}:
                _fail(f"node {node_id!r} not ready", "node_not_ready")
            if self.nodes[node_id]["type"] == "implement":
                _validate_implement_provenance(
                    self.nodes[node_id], approved_plans=self._approved_plans, now=ts,
                )
            ev, view = self._mint_claim(snap, node_id, ts, lease_seconds, snap["max_fence"] + 1)
            self.ledger.append(ev)
            return view

    def claim_batch(self, lease_seconds=600, *, now=None):
        """Atomically claim all ready nodes in one locked batch transaction."""
        ts = _lease_timestamp(lease_seconds, now)
        with self.ledger.exclusive_lock():
            snap, errs = self._verified_pair()
            ready_nodes, _blocked = self._compute_ready_and_blocked(snap, actual_errors=errs)
            if not ready_nodes:
                return []
            running_stacked = self._active_stacked_layers(snap["states"])
            fence, events, claims = snap["max_fence"], [], []
            owners = snap["states"].keys() - self._unowned(snap)
            owners_index = self._build_overlap_index(owners)
            for node in ready_nodes:
                nid = node["id"]
                if self._ownership_conflict(nid, owners, index=owners_index):
                    continue
                if node["type"] == "implement":
                    if self.review_drafts > 3 or running_stacked >= 1:
                        continue
                    if (node.get("stack_depth") or 0) >= 1:
                        running_stacked += 1
                fence += 1
                owners.add(nid)
                owners_index.add_entries(nid, self._owned_entries[nid])
                ev, view = self._mint_claim(snap, nid, ts, lease_seconds, fence)
                events.append(ev)
                claims.append(view)
            if events:
                self.ledger.append_many(events)
            return claims

    def heartbeat(self, node_id, lease_seconds=600, *, now=None, fence=None):
        """Extend an active claim's lease_until and persist to the ledger."""
        ts = _lease_timestamp(lease_seconds, now)
        with self.ledger.exclusive_lock():
            st = _open_claim(self._replay_locked(), node_id, fence)
            if st is None:
                return False
            new_until = _extend_lease(st["lease_until"], ts + float(lease_seconds))
            self.ledger.append(self._node_event(
                "claim", node_id, attempt=st["attempt"], fence=st["fence"], ts=ts,
                lease_until=new_until, status="heartbeat",
            ))
            return True

    def expire(self, node_id, remote_state, *, now=None):
        """Handle lease expiration based on authoritative remote worker state."""
        if remote_state not in ("running", "stopped", "unknown"):
            _fail(f"invalid remote_state {remote_state!r}", "invalid_remote_state")
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            st = self._replay_locked()["states"].get(node_id)
            if st is None:
                _fail(f"unknown node {node_id!r}", "unknown_node")
            if st["done"]:
                return "done"
            if st["unknown_submitted"]:
                return "unknown_submitted"
            if not st["active"] or st.get("status") == "superseded":
                return "not_claimed"
            if st["lease_until"] is None or ts < st["lease_until"]:
                return "not_expired"
            if remote_state == "running":
                return "running"
            if remote_state == "stopped":
                self.ledger.append(self._node_event(
                    "release", node_id, attempt=st["attempt"], fence=st["fence"], ts=ts,
                    reason="lease_expired_stopped",
                ))
                return "released"
            self.ledger.append(self._node_event(
                "unknown_submitted", node_id, attempt=st["attempt"], fence=st["fence"], ts=ts,
                reason="lease_expired_unknown", status="needs_you",
            ))
            return "unknown_submitted"

    def accept_receipt(self, node_id, fence):
        """Return True iff fence matches an active, non-done, non-unknown_submitted claim."""
        if not _is_strict_int(fence):
            return False
        with self.ledger.exclusive_lock():
            return _open_claim(self._replay_locked(), node_id, fence) is not None

    def complete(self, node_id, fence, *, actual=None, exit_code=0, now=None):
        """Confirm completion for a fence only when a real bound submit and success receipt exist."""
        del actual, exit_code, now
        if not _is_strict_int(fence):
            _fail("fence must be an integer", "stale_fence")
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None:
                _fail(f"unknown node {node_id!r}", "unknown_node")
            if st["unknown_submitted"]:
                _fail(f"node {node_id!r} is locked in unknown_submitted state", "unknown_submitted_locked")
            if st.get("status") == "superseded" or (not st["active"] and not st["done"]):
                _fail(f"node {node_id!r} is not actively claimed", "node_not_claimed")
            if fence != st["fence"]:
                _fail(
                    f"stale fence {fence} for node {node_id!r} (current {st['fence']})",
                    "stale_fence",
                )
            existing = snap["completed_receipts"].get(node_id)
            if st["done"] and existing is not None and existing.get("fence") == fence:
                return existing
            if snap["active_submits"].get(node_id) is None:
                _fail(f"node {node_id!r} requires a real bound submit before completion", "missing_submit")
            _fail(f"node {node_id!r} requires a real bound success receipt before completion", "missing_receipt")

    def record_red(self, feature, classification, *, sample_ref=None, now=None):
        """Record a classified CI failure; shelves feature key at 3 test_red rounds."""
        feat = _nonempty(feature, "feature key must be a non-empty string", "invalid_feature")
        if classification not in VALID_RED_CLASSES:
            _fail(f"invalid red classification: {classification!r}", "invalid_red_class")
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            ev = {"type": "reject", "feature": feat, "reason": classification, "timestamp": ts}
            if sample_ref is not None:
                ev["sample_ref"] = _nonempty(
                    sample_ref, "sample_ref must be a non-empty string", "invalid_sample_ref",
                )
            if classification == "infra_red":
                already = feat in snap["shelved_features"]
                ev["status"] = "shelved" if already else "infra_retry"
                self.ledger.append(ev)
                return already
            rounds = snap["test_red_counts"].get(feat, 0) + 1
            shelved = rounds >= 3
            ev["attempt"] = rounds
            ev["status"] = "shelved" if shelved else "rework"
            self.ledger.append(ev)
            return shelved

    def record_failure(self, feature, summary, *, sample_ref=None, now=None):
        """Classify a CI job summary via redclass and record it against feature."""
        return self.record_red(feature, classify_failure(summary), sample_ref=sample_ref, now=now)
