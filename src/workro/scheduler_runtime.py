"""Ledger-backed claim, lease, and replay runtime for the task scheduler."""

import os

from workro.ledger import Ledger, _is_finite_number, _is_strict_int
from workro.redclass import VALID_RED_CLASSES, classify_failure
from .scheduler_graph import (
    RISK_LEVELS, GraphError, generate_review_nodes, validate_graph, _compute_ancestors,
    review_upstream_map, has_valid_mainline, paths_overlap, _resolve_now, _node_feature_key,
    fill_priority, resolve_review_exclusion, classify_bound_receipt, _resolve_claimed_and_model,
    _normalize_family, replay_lineage, _validate_implement_provenance,
)


def _lease_timestamp(lease_seconds, now):
    if not _is_finite_number(lease_seconds) or lease_seconds <= 0:
        raise GraphError("lease_seconds must be > 0", code="invalid_lease")
    return _resolve_now(now)


class Scheduler:
    """Durable, ledger-backed batch scheduler with atomic claims, leases, and fencing."""

    def __init__(
        self,
        nodes,
        ledger,
        *,
        gateway_groups=None,
        candidate_families=None,
        review_drafts=0,
        active_stack_layers=0,
        auto_generate_reviews=False,
        approved_plans=None,
        enforce_high_risk_topology=False,
        writer_bindings=None,
        check_overlaps=True,
    ):
        if not isinstance(ledger, Ledger):
            raise TypeError("ledger must be a Ledger instance")
        if auto_generate_reviews:
            nodes = generate_review_nodes(nodes)
        self.ledger = ledger
        validate_graph(nodes, approved_plans=approved_plans, check_owned_files=False,
                       check_overlaps=check_overlaps,
                       enforce_high_risk_topology=enforce_high_risk_topology)
        self.nodes = {n["id"]: dict(n) for n in nodes}
        self._node_order = [n["id"] for n in nodes]
        self._ancestors = _compute_ancestors(self.nodes)
        self.review_upstreams = review_upstream_map(self.nodes, self._ancestors, writer_bindings)
        self.gateway_groups = dict(gateway_groups or {})
        self.candidate_families = (
            None if candidate_families is None else frozenset(candidate_families)
        )
        self.review_drafts = int(review_drafts)
        self.active_stack_layers = int(active_stack_layers)
        self._approved_plans = (
            None if approved_plans is None else dict(approved_plans)
        )
        self.shelved_mainline_nodes = frozenset(
            nid for nid, n in self.nodes.items() if not has_valid_mainline(n)
        )
        if check_overlaps:
            validate_graph(nodes, approved_plans=approved_plans, unowned=self._unowned(self._replay_locked()))

    @staticmethod
    def _unowned(snapshot):
        return {nid for nid, state in snapshot["states"].items() if state["status"] in ("failed", "needs_human", "released")}

    def _ownership_conflict(self, node_id, owners):
        return any(
            other != node_id and other not in self._ancestors[node_id] and node_id not in self._ancestors[other]
            and any(paths_overlap(first, second) for first in self.nodes[node_id].get("owned_files") or ()
                    for second in self.nodes[other].get("owned_files") or ())
            for other in owners
        )

    def _event_matches_node(self, event, nid):
        if event.get("node") != nid:
            return False
        node_graph = self.nodes[nid].get("graph")
        ev_graph = event.get("graph")
        if node_graph and ev_graph:
            return node_graph == ev_graph
        return True

    def _replay_state_locked(self, *, verify_writer_models=False):
        """Replay durable scheduler state and model-lineage errors (caller must hold ledger lock)."""
        events = self.ledger.read_events()
        max_fence = 0
        states = {
            nid: {
                "node": nid,
                "attempts": 0,
                "attempt": 0,
                "fence": 0,
                "lease_until": None,
                "heartbeat": None,
                "active": False,
                "done": False,
                "unknown_submitted": False,
                "needs_you_reported": False,
                "status": "idle",
            }
            for nid in self.nodes
        }
        actual_families = {}
        actual_errors = {}
        active_submits = {nid: None for nid in self.nodes}
        active_submit_models = {}
        completed_receipts = {nid: None for nid in self.nodes}
        needs_you = []
        needs_you_seen = set()
        test_red_counts = {}
        infra_red_counts = {}
        failure_samples = {}
        shelved_features = {}

        for ev in events:
            if "fence" in ev and _is_strict_int(ev["fence"]):
                if ev["fence"] > max_fence:
                    max_fence = ev["fence"]

            etype = ev.get("type")
            nid = ev.get("node")

            if etype == "reject" and ev.get("feature") and ev.get("reason") in VALID_RED_CLASSES:
                feat = ev["feature"]
                if ev["reason"] == "test_red":
                    test_red_counts[feat] = test_red_counts.get(feat, 0) + 1
                    if ev.get("sample_ref"):
                        failure_samples[feat] = ev["sample_ref"]
                    if test_red_counts[feat] >= 3 or ev.get("status") == "shelved":
                        shelved_features[feat] = {
                            "rounds": test_red_counts[feat],
                            "sample_ref": failure_samples.get(feat),
                        }
                else:
                    infra_red_counts[feat] = infra_red_counts.get(feat, 0) + 1

            if nid not in states or not self._event_matches_node(ev, nid):
                continue
            st = states[nid]

            if etype == "reject":
                if not st["unknown_submitted"] and st["fence"] >= 1 and ev.get("fence") == st["fence"]:
                    st["done"] = False
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = "rejected"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    completed_receipts[nid] = None
                    actual_families.pop(nid, None)
                    actual_errors.pop(nid, None)
                continue

            if etype == "claim":
                if ev.get("state") == "write_ahead" or ev.get("status") == "write_ahead":
                    continue
                fence = ev.get("fence", 0)
                attempt = ev.get("attempt", 1)
                lease_until = ev.get("lease_until")
                ts = ev.get("timestamp")
                if ev.get("status") == "heartbeat":
                    if (
                        st["active"]
                        and not st["done"]
                        and not st["unknown_submitted"]
                        and fence == st["fence"]
                    ):
                        if lease_until is not None:
                            new_lu = float(lease_until)
                            st["lease_until"] = (
                                new_lu
                                if st["lease_until"] is None
                                else max(st["lease_until"], new_lu)
                            )
                        if ts is not None:
                            st["heartbeat"] = float(ts)
                else:
                    if st["unknown_submitted"] or st["done"]:
                        continue
                    st["attempts"] = max(st["attempts"], int(attempt))
                    st["attempt"] = int(attempt)
                    st["fence"] = int(fence)
                    st["lease_until"] = None if lease_until is None else float(lease_until)
                    st["heartbeat"] = None if ts is None else float(ts)
                    st["active"] = True
                    st["done"] = False
                    st["status"] = "claimed"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    completed_receipts[nid] = None
                    actual_errors.pop(nid, None)

            elif etype == "submit":
                if (
                    st["active"]
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                    and _is_strict_int(ev.get("attempt"))
                    and ev["attempt"] == st["attempt"]
                    and ev.get("status") == "submitted"
                    and ev.get("state") in (None, "submitted")
                ):
                    active_submits[nid] = {
                        "attempt": ev["attempt"],
                        "fence": ev["fence"],
                        "sample_ref": ev.get("sample_ref"),
                        "placement": ev.get("placement"),
                        "node_type": ev.get("node_type"),
                        "family": ev.get("family"),
                    }
                    if verify_writer_models and "model" in ev:
                        active_submit_models[nid] = ev["model"]
                    else:
                        active_submit_models.pop(nid, None)

            elif etype == "release":
                if ev.get("status") == "ownership_released":
                    continue
                if (ev.get("status") == "released" and not st["unknown_submitted"] and not st["done"]
                    and ev.get("fence", 0) == st["fence"]):
                    st.update(active=False, lease_until=None, status="released")
                    active_submits[nid] = None
                elif (
                    st["active"]
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                ):
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = "idle"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)

            elif etype == "unknown_submitted":
                if not st["done"] and ev.get("fence") == st["fence"]:
                    st["active"] = True
                    st["unknown_submitted"] = True
                    st["needs_you_reported"] = True
                    st["status"] = "unknown_submitted"
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    report_key = (nid, st["attempt"], st["fence"])
                    if report_key not in needs_you_seen:
                        needs_you_seen.add(report_key)
                        needs_you.append(
                            {
                                "node": nid,
                                "attempt": st["attempt"],
                                "fence": st["fence"],
                                "timestamp": ev.get("timestamp"),
                                "reason": ev.get("reason", "lease_expired_unknown"),
                            }
                        )

            elif etype == "receipt":
                if not (
                    st["active"]
                    and not st["done"]
                    and not st["unknown_submitted"]
                    and ev.get("fence") == st["fence"]
                ):
                    continue
                sub = active_submits.get(nid)
                verdict = classify_bound_receipt(ev, sub)
                if verdict == "done":
                    has_submit_model = nid in active_submit_models
                    sub_model = active_submit_models.pop(nid, None)
                    st["done"] = True
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = "done"
                    active_submits[nid] = None
                    completed_receipts[nid] = dict(ev)
                    raw_sub_fam = sub.get("family") if sub is not None else None
                    if verify_writer_models and has_submit_model:
                        resolved_fam, fam_err = _resolve_claimed_and_model(raw_sub_fam, sub_model)
                        if fam_err is not None:
                            actual_families.pop(nid, None)
                            actual_errors[nid] = fam_err
                        elif resolved_fam is not None:
                            actual_families[nid] = resolved_fam
                            actual_errors.pop(nid, None)
                    else:
                        sub_fam = _normalize_family(raw_sub_fam)
                        if sub_fam is not None:
                            actual_families[nid] = sub_fam
                elif verdict in ("failed", "needs_human"):
                    st["done"] = False
                    st["active"] = False
                    st["lease_until"] = None
                    st["status"] = verdict
                    active_submits[nid] = None
                    active_submit_models.pop(nid, None)
                    completed_receipts[nid] = None

        for nid in self._node_order:
            st = states[nid]
            if not st["active"]:
                continue
            unmet = [
                dep
                for dep in (self.nodes[nid].get("hard_deps") or [])
                if not states[dep]["done"]
            ]
            if unmet:
                raise GraphError(
                    f"active ledger claim for node {nid!r} has unmet hard_deps {unmet!r}",
                    code="unmet_dependency_claim",
                )

        snap = {
            "max_fence": max_fence,
            "states": states,
            "actual_families": actual_families,
            "active_submits": active_submits,
            "completed_receipts": completed_receipts,
            "needs_you": needs_you,
            "test_red_counts": test_red_counts,
            "infra_red_counts": infra_red_counts,
            "failure_samples": failure_samples,
            "shelved_features": shelved_features,
        }
        if verify_writer_models:
            snap["lineage"] = replay_lineage(events, self.review_upstreams)
        return snap, actual_errors

    def _replay_locked(self):
        """Replay durable scheduler state from the ledger (caller must hold ledger lock)."""
        return self._replay_state_locked()[0]

    def _active_stacked_layers(self, states):
        active_from_claims = sum(
            1
            for nid, st in states.items()
            if st["active"]
            and not st["done"]
            and (self.nodes[nid].get("stack_depth") or 0) >= 1
        )
        return active_from_claims + self.active_stack_layers

    def _compute_ready_and_blocked(self, snap, actual_errors=None):
        states = snap["states"]
        shelved_features = snap["shelved_features"]
        backpressure = (
            self.review_drafts > 3 or self._active_stacked_layers(states) >= 1
        )

        ready_nodes = []
        blocked_reviews = {}
        unowned = self._unowned(snap)
        owners = states.keys() - unowned

        for nid in self._node_order:
            node = self.nodes[nid]
            st = states[nid]
            if st["active"] or st["done"] or st["unknown_submitted"]:
                continue
            if st["status"] == "released" or (nid in unowned and self._ownership_conflict(nid, owners)):
                continue
            if nid in self.shelved_mainline_nodes:
                continue
            if _node_feature_key(node) in shelved_features:
                continue
            deps = node.get("hard_deps") or []
            if not all(states[d]["done"] for d in deps):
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

        ready_nodes.sort(key=lambda n: fill_priority(n))
        return ready_nodes, blocked_reviews

    @property
    def claims(self):
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            return {
                nid: dict(st)
                for nid, st in snap["states"].items()
                if st["active"] or st["done"] or st["unknown_submitted"]
            }

    @property
    def needs_you_reports(self):
        with self.ledger.exclusive_lock():
            return list(self._replay_locked()["needs_you"])

    @property
    def shelved_features(self):
        with self.ledger.exclusive_lock():
            return {
                k: dict(v) for k, v in self._replay_locked()["shelved_features"].items()
            }

    def ready(self, *, now=None):
        """Return all currently ready nodes ordered by Plan §5.1 fill priority."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            ready_nodes, _ = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            target = os.environ.get("WORKRO_NEXT_NODE")
            return [node for node in ready_nodes if node["id"] == target] if target else ready_nodes

    def blocked_reviews(self, *, now=None):
        """Return {node_id: reason} for dependency-ready reviews blocked by exclusion rules."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            _, blocked = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            return blocked

    def review_exclusion(self, node_id, *, now=None):
        """Verify writer lineage for routing even when the review is already claimed."""
        _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            node = self.nodes[node_id]
            return self._review_exclusion(node, snap, actual_errors)

    def _review_exclusion(self, node, snap, actual_errors):
        return resolve_review_exclusion(
            node, self.nodes, gateway_groups=self.gateway_groups,
            candidate_families=self.candidate_families, actual_families=snap["actual_families"],
            ancestors=self._ancestors, actual_errors=actual_errors,
            upstreams=self.review_upstreams, lineage=snap["lineage"],
        )

    def _node_event(self, etype, nid, *, attempt, fence, ts, **fields):
        node = self.nodes[nid]
        ev = {
            "type": etype,
            "node": nid,
            "node_type": node["type"],
            "attempt": attempt,
            "fence": fence,
            "timestamp": ts,
        }
        ev.update(fields)
        if node.get("graph"):
            ev["graph"] = node["graph"]
        return ev

    @staticmethod
    def _claim_view(node_id, attempt, fence, lease_until, ts):
        return {
            "node": node_id,
            "attempt": attempt,
            "fence": fence,
            "lease_until": lease_until,
            "heartbeat": ts,
            "done": False,
            "unknown_submitted": False,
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

    def claim(self, node_id, lease_seconds=600, *, now=None):
        """Atomically claim a single ready node and persist its claim event."""
        ts = _lease_timestamp(lease_seconds, now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            if node_id not in self.nodes:
                raise GraphError(f"unknown node {node_id!r}", code="unknown_node")
            if node_id in self.shelved_mainline_nodes:
                raise GraphError(
                    f"node {node_id!r} shelved: missing valid mainline",
                    code="node_shelved_no_mainline",
                )
            feat = _node_feature_key(self.nodes[node_id])
            if feat in snap["shelved_features"]:
                raise GraphError(
                    f"feature {feat!r} shelved after 3 test_red rounds",
                    code="feature_shelved",
                )
            ready_nodes, blocked = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            if node_id in blocked:
                raise GraphError(blocked[node_id], code=blocked[node_id])
            ready_ids = {n["id"] for n in ready_nodes}
            if node_id not in ready_ids:
                raise GraphError(f"node {node_id!r} not ready", code="node_not_ready")
            if self.nodes[node_id]["type"] == "implement":
                _validate_implement_provenance(
                    self.nodes[node_id],
                    approved_plans=self._approved_plans,
                    now=ts,
                )

            st = snap["states"][node_id]
            new_fence = snap["max_fence"] + 1
            new_attempt = st["attempts"] + 1
            lease_until = ts + float(lease_seconds)
            ev = self._build_claim_event(node_id, new_attempt, new_fence, ts, lease_until)
            self.ledger.append(ev)
            return self._claim_view(node_id, new_attempt, new_fence, lease_until, ts)

    def claim_batch(self, lease_seconds=600, *, now=None):
        """Atomically claim all ready nodes in one locked batch transaction."""
        ts = _lease_timestamp(lease_seconds, now)
        with self.ledger.exclusive_lock():
            snap, actual_errors = self._replay_state_locked(verify_writer_models=True)
            ready_nodes, _ = self._compute_ready_and_blocked(snap, actual_errors=actual_errors)
            if not ready_nodes:
                return []

            running_stacked = self._active_stacked_layers(snap["states"])
            fence = snap["max_fence"]
            events = []
            claims = []
            owners = snap["states"].keys() - self._unowned(snap)
            for n in ready_nodes:
                nid = n["id"]
                if self._ownership_conflict(nid, owners):
                    continue
                if n["type"] == "implement":
                    if self.review_drafts > 3 or running_stacked >= 1:
                        continue
                    if (n.get("stack_depth") or 0) >= 1:
                        running_stacked += 1

                fence += 1
                owners.add(nid)
                attempt = snap["states"][nid]["attempts"] + 1
                lease_until = ts + float(lease_seconds)
                events.append(
                    self._build_claim_event(nid, attempt, fence, ts, lease_until)
                )
                claims.append(self._claim_view(nid, attempt, fence, lease_until, ts))
            if events:
                self.ledger.append_many(events)
            return claims

    def heartbeat(self, node_id, lease_seconds=600, *, now=None, fence=None):
        """Extend an active claim's lease_until and persist to the ledger."""
        ts = _lease_timestamp(lease_seconds, now)
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None or not st["active"] or st["done"] or st["unknown_submitted"]:
                return False
            if fence is not None and fence != st["fence"]:
                return False
            proposed = ts + float(lease_seconds)
            new_lease_until = (
                proposed if st["lease_until"] is None else max(st["lease_until"], proposed)
            )
            ev = self._node_event(
                "claim", node_id, attempt=st["attempt"], fence=st["fence"], ts=ts,
                lease_until=new_lease_until, status="heartbeat",
            )
            self.ledger.append(ev)
            return True

    def expire(self, node_id, remote_state, *, now=None):
        """Handle lease expiration based on authoritative remote worker state."""
        if remote_state not in ("running", "stopped", "unknown"):
            raise GraphError(
                f"invalid remote_state {remote_state!r}",
                code="invalid_remote_state",
            )
        ts = _resolve_now(now)
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None:
                raise GraphError(f"unknown node {node_id!r}", code="unknown_node")
            if st["done"]:
                return "done"
            if st["unknown_submitted"]:
                return "unknown_submitted"
            if not st["active"]:
                return "not_claimed"
            if st["lease_until"] is None or ts < st["lease_until"]:
                return "not_expired"

            if remote_state == "running":
                return "running"

            if remote_state == "stopped":
                ev = self._node_event(
                    "release", node_id, attempt=st["attempt"], fence=st["fence"], ts=ts,
                    reason="lease_expired_stopped",
                )
                self.ledger.append(ev)
                return "released"

            # remote_state == "unknown": mark unknown_submitted, one Needs-you report, keep slot forever.
            ev = self._node_event(
                "unknown_submitted", node_id, attempt=st["attempt"], fence=st["fence"], ts=ts,
                reason="lease_expired_unknown", status="needs_you",
            )
            self.ledger.append(ev)
            return "unknown_submitted"

    def accept_receipt(self, node_id, fence):
        """Return True iff fence matches an active, non-done, non-unknown_submitted claim."""
        if not _is_strict_int(fence):
            return False
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None or not st["active"] or st["done"] or st["unknown_submitted"]:
                return False
            return fence == st["fence"]

    def complete(self, node_id, fence, *, actual=None, exit_code=0, now=None):
        """Confirm completion for a fence only when a real bound submit and success receipt exist."""
        del actual, exit_code, now
        if not _is_strict_int(fence):
            raise GraphError("fence must be an integer", code="stale_fence")
        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            st = snap["states"].get(node_id)
            if st is None:
                raise GraphError(f"unknown node {node_id!r}", code="unknown_node")
            if st["unknown_submitted"]:
                raise GraphError(
                    f"node {node_id!r} is locked in unknown_submitted state",
                    code="unknown_submitted_locked",
                )
            if not st["active"] and not st["done"]:
                raise GraphError(
                    f"node {node_id!r} is not actively claimed",
                    code="node_not_claimed",
                )
            if fence != st["fence"]:
                raise GraphError(
                    f"stale fence {fence} for node {node_id!r} (current {st['fence']})",
                    code="stale_fence",
                )
            existing_receipt = snap["completed_receipts"].get(node_id)
            if st["done"] and existing_receipt is not None and existing_receipt.get("fence") == fence:
                return existing_receipt
            if snap["active_submits"].get(node_id) is None:
                raise GraphError(
                    f"node {node_id!r} requires a real bound submit before completion",
                    code="missing_submit",
                )
            raise GraphError(
                f"node {node_id!r} requires a real bound success receipt before completion",
                code="missing_receipt",
            )

    def record_red(self, feature, classification, *, sample_ref=None, now=None):
        """Record a classified CI failure; shelves feature key at 3 test_red rounds."""
        if not isinstance(feature, str) or not feature.strip():
            raise GraphError("feature key must be a non-empty string", code="invalid_feature")
        if classification not in VALID_RED_CLASSES:
            raise GraphError(
                f"invalid red classification: {classification!r}",
                code="invalid_red_class",
            )
        ts = _resolve_now(now)
        feat = feature.strip()

        with self.ledger.exclusive_lock():
            snap = self._replay_locked()
            already_shelved = feat in snap["shelved_features"]
            ev = {
                "type": "reject",
                "feature": feat,
                "reason": classification,
                "timestamp": ts,
            }
            if sample_ref is not None:
                if not isinstance(sample_ref, str) or not sample_ref.strip():
                    raise GraphError(
                        "sample_ref must be a non-empty string",
                        code="invalid_sample_ref",
                    )
                ev["sample_ref"] = sample_ref.strip()

            if classification == "infra_red":
                ev["status"] = "shelved" if already_shelved else "infra_retry"
                self.ledger.append(ev)
                return already_shelved

            new_rounds = snap["test_red_counts"].get(feat, 0) + 1
            shelved = new_rounds >= 3
            ev["attempt"] = new_rounds
            ev["status"] = "shelved" if shelved else "rework"
            self.ledger.append(ev)
            return shelved

    def record_failure(self, feature, summary, *, sample_ref=None, now=None):
        """Classify a CI job summary via redclass and record it against feature."""
        classification = classify_failure(summary)
        return self.record_red(
            feature, classification, sample_ref=sample_ref, now=now
        )
