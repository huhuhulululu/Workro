"""Pending route reservations: back-to-back unpinned routes spread across tied lanes.

Synthetic configs, snapshots and ledger events only; no network, no real workers.
"""

from __future__ import annotations

import copy
from datetime import datetime
import unittest
from unittest import mock

from tests._helpers_route import (
    ROUTE_NOW,
    build_env,
    limits,
    make_account,
    make_lane,
    make_node,
    make_rating,
    verified_writer,
)
from workro import dispatch as workro_dispatch
from workro.route import route

_NOW_TS = datetime.fromisoformat(ROUTE_NOW.replace("Z", "+00:00")).timestamp()


def _claim(node, *, fence=1, attempt=1, ts=_NOW_TS - 60, **extra):
    return {"type": "claim", "node": node, "attempt": attempt, "fence": fence, "status": "claimed",
            "lease_until": ts + 600, "timestamp": ts, **extra}


def _route_ev(node, lane, placement="agy_cloud", *, fence=1, attempt=1, ts=_NOW_TS - 30, reason="routed"):
    return {"type": "route", "node": node, "attempt": attempt, "fence": fence, "lane": lane,
            "placement": placement, "agent": "codex", "reason": reason, "timestamp": ts}


def _write_ahead(node, placement="agy_cloud", *, fence=1, attempt=1):
    return {"type": "claim", "node": node, "attempt": attempt, "fence": fence, "state": "write_ahead",
            "status": "write_ahead", "placement": placement, "timestamp": _NOW_TS - 20}


def _submit(node, lane, placement="agy_cloud", *, fence=1, attempt=1):
    return {"type": "submit", "node": node, "attempt": attempt, "fence": fence, "lane": lane, "placement": placement,
            "state": "submitted", "status": "submitted", "sample_ref": f"term-{node}", "timestamp": _NOW_TS - 10}


class _TiedLanesMixin:
    def setUp(self):
        ratings = [make_rating("impl-codex", task_type="implement", agent="codex", family="openai",
                               group="openai", model="gpt-5.4", priority=0)]
        lanes = [make_lane("agy-a", agent="codex", placement="agy_cloud", priority=0),
                 make_lane("agy-b", agent="codex", placement="agy_cloud", priority=0)]
        accounts = [make_account("acct-a1", lane="codex", family="openai", group="openai")]
        self.config, self.snapshot = build_env(ratings, lanes, accounts, repos={"org-a/repo-open": {"local_only": False}})
        self.config["limits"] = limits(local_workers=[1, 2], plane_caps={"cloud": 3, "remote": 2, "vm": 1, "local": 2})

    def _lane_for(self, node_id, events, *, fence=1, attempt=1, config=None):
        decision = workro_dispatch.route_after_dispatch_failures(
            route, make_node(node_id=node_id), config or self.config, self.snapshot, ROUTE_NOW,
            events=events, fence=fence, attempt=attempt, node_id=node_id,
        )
        self.assertTrue(decision.get("placement"), decision)
        return decision["lane_id"]

    def _router_kwargs(self, node_id, events, config=None):
        router = mock.Mock(return_value={"placement": "agy_cloud", "lane_id": "agy-a"})
        workro_dispatch.route_after_dispatch_failures(
            router, make_node(node_id=node_id), self.config if config is None else config, self.snapshot, ROUTE_NOW,
            events=events, fence=1, attempt=1, node_id=node_id,
        )
        return router.call_args.kwargs


class BackToBackRouteSpreadTests(_TiedLanesMixin, unittest.TestCase):
    def test_second_route_before_first_write_ahead_takes_other_tied_lane(self):
        first = self._lane_for("n-a", [_claim("n-a"), _claim("n-b")])
        self.assertEqual(first, "agy-a")
        events = [_claim("n-a"), _claim("n-b"), _route_ev("n-a", first)]
        second = self._lane_for("n-b", events)
        self.assertNotEqual(first, second)
        self.assertEqual(second, "agy-b")


class StalePendingRouteTests(_TiedLanesMixin, unittest.TestCase):
    def _assert_not_counted(self, events, config=None):
        self.assertEqual(self._lane_for("n-b", events, config=config), "agy-a")
        kwargs = self._router_kwargs("n-b", events, config)
        self.assertEqual(kwargs["inflight_by_lane"], {})
        self.assertEqual(kwargs["inflight_by_plane"], {})

    def test_route_older_than_configured_window_is_ignored(self):
        self._assert_not_counted([_claim("n-a", ts=_NOW_TS - 900), _route_ev("n-a", "agy-a", ts=_NOW_TS - 601)])

    def test_route_older_than_default_window_is_ignored(self):
        config = dict(self.config, limits={k: v for k, v in self.config["limits"].items() if k != "freshness_s"})
        old = [_claim("n-a", ts=_NOW_TS - 900), _route_ev("n-a", "agy-a", ts=_NOW_TS - 700)]
        self.assertEqual(self._router_kwargs("n-b", old, config)["inflight_by_lane"], {})
        recent = [_claim("n-a", ts=_NOW_TS - 900), _route_ev("n-a", "agy-a", ts=_NOW_TS - 500)]
        self.assertEqual(self._router_kwargs("n-b", recent, config)["inflight_by_lane"], {"agy-a": 1})

    def test_route_no_longer_claimed_is_ignored(self):
        base = [_claim("n-a"), _route_ev("n-a", "agy-a")]
        cases = {
            "released": base + [{"type": "release", "node": "n-a", "attempt": 1, "fence": 1, "status": "released"}],
            "newer_claim": base + [_claim("n-a", fence=2, attempt=2)],
            "newer_fence_heartbeat": base + [_claim("n-a", fence=2, status="heartbeat")],
            "worker_release": base + [{"type": "worker_release", "node": "n-a", "attempt": 1, "fence": 1, "status": "released"}],
            "receipt": base + [{"type": "receipt", "node": "n-a", "attempt": 1, "fence": 1, "status": "failed"}],
            "done": base + [{"type": "done", "node": "n-a", "attempt": 1, "fence": 1}],
            "fence_mismatch": [_claim("n-a", fence=2), _route_ev("n-a", "agy-a", fence=1)],
            "attempt_mismatch": [_claim("n-a", attempt=2), _route_ev("n-a", "agy-a", attempt=1)],
            "never_claimed": [_route_ev("n-a", "agy-a")],
            "not_routed_reason": [_claim("n-a"), _route_ev("n-a", "agy-a", reason="blocked")],
            "missing_lane": [_claim("n-a"), dict(_route_ev("n-a", "agy-a"), lane=None)],
            "newer_route_elsewhere": base + [_route_ev("n-a", "agy-b", fence=2, attempt=2)],
        }
        for name, events in cases.items():
            with self.subTest(case=name):
                self._assert_not_counted(events)

    def test_heartbeat_keeps_route_pending(self):
        events = [_claim("n-a"), _route_ev("n-a", "agy-a"), _claim("n-a", status="heartbeat", ts=_NOW_TS - 5)]
        self.assertEqual(self._router_kwargs("n-b", events)["inflight_by_lane"], {"agy-a": 1})
        self.assertEqual(self._lane_for("n-b", events), "agy-b")


class PendingThenSubmitCountedOnceTests(_TiedLanesMixin, unittest.TestCase):
    def test_route_then_write_ahead_then_submit_counts_once(self):
        events = [_claim("n-a"), _route_ev("n-a", "agy-a"), _write_ahead("n-a"), _submit("n-a", "agy-a")]
        kwargs = self._router_kwargs("n-b", events)
        self.assertEqual(kwargs["inflight_by_lane"], {"agy-a": 1})
        self.assertEqual(kwargs["inflight_by_plane"], {"cloud": 1})
        self.assertEqual(self._lane_for("n-b", events), "agy-b")

    def test_unknown_submitted_holds_slot_once(self):
        events = [_claim("n-a"), _route_ev("n-a", "agy-a"),
                  {"type": "unknown_submitted", "node": "n-a", "attempt": 1, "fence": 1}]
        kwargs = self._router_kwargs("n-b", events)
        self.assertEqual(kwargs["inflight_by_lane"], {"agy-a": 1})
        self.assertEqual(kwargs["inflight_by_plane"], {"cloud": 1})


class SelfRerouteTests(_TiedLanesMixin, unittest.TestCase):
    def test_node_rerouting_does_not_count_its_own_route(self):
        events = [_claim("n-a"), _route_ev("n-a", "agy-a")]
        kwargs = self._router_kwargs("n-a", events)
        self.assertEqual((kwargs["inflight_by_lane"], kwargs["inflight_by_plane"]), ({}, {}))
        self.assertEqual(self._lane_for("n-a", events), "agy-a")

    def test_other_pending_route_still_counts_during_self_reroute(self):
        events = [_claim("n-a"), _claim("n-b"), _route_ev("n-a", "agy-a"), _route_ev("n-b", "agy-b")]
        kwargs = self._router_kwargs("n-a", events)
        self.assertEqual(kwargs["inflight_by_lane"], {"agy-b": 1})
        self.assertEqual(self._lane_for("n-a", events), "agy-a")


class PendingPlaneCountTests(_TiedLanesMixin, unittest.TestCase):
    def test_plane_count_includes_pending_route(self):
        events = [_claim("n-a"), _claim("n-c"), _route_ev("n-a", "agy-a"),
                  _route_ev("n-c", "remote-x", placement="remote-a"), _submit("n-z", "agy-b")]
        kwargs = self._router_kwargs("n-b", events)
        self.assertEqual(kwargs["inflight_by_plane"], {"cloud": 2, "remote": 1})
        self.assertEqual(kwargs["inflight_by_lane"], {"agy-a": 1, "agy-b": 1, "remote-x": 1})

    def test_pending_route_alone_never_triggers_cap_exclusion(self):
        # Ranking load keeps the pending pick in full; cap admission stays on submitted dispatches.
        self.config["limits"] = limits(local_workers=[1, 2], plane_caps={"cloud": 1, "remote": 2, "vm": 1, "local": 2},
                                       extra={workro_dispatch.LANE_INFLIGHT_CAP_KEY: {"agy-a": 1}})
        events = [_claim("n-a"), _route_ev("n-a", "agy-a")]
        kwargs = self._router_kwargs("n-b", events)
        self.assertEqual((kwargs["inflight_by_lane"], kwargs["inflight_by_plane"]), ({"agy-a": 1}, {"cloud": 1}))
        only_a = dict(self.config, lanes=dict(self.config["lanes"], lanes=[self.config["lanes"]["lanes"][0]]))
        self.assertEqual(self._lane_for("n-b", events, config=only_a), "agy-a")
        submitted = [_claim("n-a"), _route_ev("n-a", "agy-a"), _write_ahead("n-a"), _submit("n-a", "agy-a")]
        capped = workro_dispatch.route_after_dispatch_failures(
            route, make_node(node_id="n-b"), only_a, self.snapshot, ROUTE_NOW,
            events=submitted, fence=1, attempt=1, node_id="n-b",
        )
        self.assertIsNone(capped.get("placement"), capped)
        self.assertTrue(any(item["reason"] in ("lane_inflight_cap", "plane_inflight_cap") for item in capped["excluded"]), capped)

    def test_caller_config_is_not_mutated(self):
        self.config["limits"] = limits(local_workers=[1, 2], plane_caps={"cloud": 1, "remote": 2, "vm": 1, "local": 2},
                                       extra={workro_dispatch.LANE_INFLIGHT_CAP_KEY: {"agy-a": 1, "agy-b": 1}})
        before = copy.deepcopy(self.config)
        self._lane_for("n-b", [_claim("n-a"), _route_ev("n-a", "agy-a")])
        self.assertEqual(self.config, before)


class PendingRouteFullRankingWeightTests(_TiedLanesMixin, unittest.TestCase):
    """Pending picks keep full ranking weight even where cap admission ignores them."""

    def _with_caps(self, lane_caps, cloud=3):
        self.config["limits"] = limits(local_workers=[1, 2], plane_caps={"cloud": cloud, "remote": 2, "vm": 1, "local": 2},
                                       extra={workro_dispatch.LANE_INFLIGHT_CAP_KEY: lane_caps})

    def test_cap_one_tied_lanes_still_spread(self):
        for cloud in (1, 2, 3):
            with self.subTest(cloud=cloud):
                self._with_caps({"agy-a": 1, "agy-b": 1}, cloud=cloud)
                first = self._lane_for("n-a", [_claim("n-a"), _claim("n-b")])
                self.assertEqual(first, "agy-a")
                second = self._lane_for("n-b", [_claim("n-a"), _claim("n-b"), _route_ev("n-a", first)])
                self.assertEqual(second, "agy-b")

    def test_pending_on_top_of_submitted_below_cap_still_spreads(self):
        self._with_caps({"agy-a": 2, "agy-b": 2})
        events = [_submit("n-x", "agy-a"), _submit("n-y", "agy-b"), _claim("n-a"), _route_ev("n-a", "agy-a")]
        kwargs = self._router_kwargs("n-b", events)
        self.assertEqual(kwargs["inflight_by_lane"], {"agy-a": 2, "agy-b": 1})
        self.assertEqual(kwargs["inflight_by_plane"], {"cloud": 3})
        self.assertEqual(self._lane_for("n-b", events), "agy-b")



class PendingPlaneRankingTests(unittest.TestCase):
    """Review ranking reads plane load: a pending cloud pick on a cap-1 cloud plane steers to an idle plane."""

    def test_review_spreads_to_idle_plane_after_pending_cloud_pick(self):
        ratings = [make_rating("rev-codex", task_type="review", agent="codex", family="openai",
                               group="openai", model="gpt-5.4", priority=0)]
        lanes = [make_lane("agy-c1", agent="codex", placement="agy_cloud", priority=0),
                 make_lane("agy-c2", agent="codex", placement="agy_cloud", priority=0),
                 make_lane("vm-r1", agent="codex", placement="vm_free", priority=0)]
        accounts = [make_account("acct-a1", lane="codex", family="openai", group="openai")]
        config, snapshot = build_env(ratings, lanes, accounts, repos={"org-a/repo-open": {"local_only": False}})
        config["limits"] = limits(local_workers=[1, 2], plane_caps={"cloud": 1, "remote": 1, "vm": 1, "local": 2})

        def pick(node_id, events):
            node = make_node(node_id=node_id, task_type="review", writer=verified_writer("anthropic"))
            decision = workro_dispatch.route_after_dispatch_failures(
                route, node, config, snapshot, ROUTE_NOW, events=events, fence=1, attempt=1, node_id=node_id)
            self.assertTrue(decision.get("placement"), decision)
            return decision["lane_id"], decision["placement"]

        first = pick("r-a", [_claim("r-a"), _claim("r-b")])
        self.assertEqual(first, ("agy-c1", "agy_cloud"))
        events = [_claim("r-a"), _claim("r-b"), _route_ev("r-a", "agy-c1")]
        self.assertEqual(workro_dispatch.count_pending_routes(events, ROUTE_NOW, exclude_node="r-b"),
                         ({"agy-c1": 1}, {"cloud": 1}))
        self.assertEqual(pick("r-b", events), ("vm-r1", "vm_free"))

class RerouteAfterRolledBackWriteAheadTests(_TiedLanesMixin, unittest.TestCase):
    def _rolled_back(self, then_lane="agy-b"):
        return [
            _claim("n-a"), _route_ev("n-a", "agy-a"), _write_ahead("n-a"),
            {"type": "receipt", "node": "n-a", "attempt": 1, "fence": 1, "placement": "agy_cloud",
             "state": "before_submit_point", "status": "submit_not_started",
             "reason": "before_submit_point:remote_dispatch_exec_failed", "timestamp": _NOW_TS - 15},
            _route_ev("n-a", then_lane, ts=_NOW_TS - 5),
        ]

    def test_reroute_after_rolled_back_write_ahead_is_pending(self):
        events = self._rolled_back()
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "n-a"))
        self.assertEqual(workro_dispatch.count_pending_routes(events, ROUTE_NOW, exclude_node="n-b"),
                         ({"agy-b": 1}, {"cloud": 1}))
        self.assertEqual(self._lane_for("n-b", self._rolled_back("agy-a")), "agy-b")

    def test_unresolved_write_ahead_before_reroute_is_not_pending(self):
        events = [_claim("n-a"), _route_ev("n-a", "agy-a"), _write_ahead("n-a"), _route_ev("n-a", "agy-b", ts=_NOW_TS - 5)]
        self.assertEqual(workro_dispatch.count_pending_routes(events, ROUTE_NOW, exclude_node="n-b"), ({}, {}))

    def test_write_ahead_after_reroute_clears_pending(self):
        events = self._rolled_back() + [_write_ahead("n-a")]
        self.assertEqual(workro_dispatch.count_pending_routes(events, ROUTE_NOW, exclude_node="n-b"), ({}, {}))

if __name__ == "__main__":
    unittest.main()
