"""Local load admission exempts diagnose nodes (split judge) only."""

import os
import unittest
from unittest.mock import patch

from tests.test_local_disk import _route_env
from tests.test_local_load import _KEY, _LIMITS
from workro import local_disk, route


class LocalLoadJudgeTests(unittest.TestCase):
    def setUp(self):
        disk = patch.object(local_disk, "local_disk_exclusion", return_value=None)
        self.disk = disk.start()
        self.addCleanup(disk.stop)
        sample = patch.object(os, "getloadavg", return_value=(10, 0, 0), create=True)
        self.sample = sample.start()
        self.addCleanup(sample.stop)

    def _env(self, node_type, *, remote=False):
        node, cfg, snap = _route_env(node_type=node_type, include_remote=remote)
        cfg["limits"][_KEY] = {"value": dict(_LIMITS), "source": "synthetic"}
        return node, cfg, snap, snap["taken_at"]

    def test_high_load_allows_diagnose_blocks_writer_and_review(self):
        self.assertEqual(route.route(*self._env("diagnose"))["placement"], "local")
        for kind in ("implement", "review"):
            with self.subTest(kind=kind):
                result = route.route(*self._env(kind, remote=True))
                self.assertEqual([row["reason"] for row in result["excluded"]], ["local_host_load"])

    def test_unreadable_load_allows_diagnose_blocks_writer_and_review(self):
        for reading in (OSError(), (float("nan"), 0, 0)):
            with self.subTest(reading=reading):
                if isinstance(reading, BaseException):
                    self.sample.side_effect = reading
                else:
                    self.sample.side_effect = None
                    self.sample.return_value = reading
                self.assertEqual(route.route(*self._env("diagnose"))["placement"], "local")
                result = route.route(*self._env("implement", remote=True))
                self.assertEqual(result["excluded"][0]["reason"], "local_host_load")
                result = route.route(*self._env("review", remote=True))
                self.assertEqual(result["excluded"][0]["reason"], "local_host_load")

    def test_disk_still_blocks_diagnose(self):
        self.disk.return_value = "local_disk_low"
        result = route.route(*self._env("diagnose"))
        self.assertEqual(result["excluded"][0]["reason"], "local_disk_low")
        self.sample.assert_not_called()