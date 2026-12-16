"""vm_accept dispatch must not hold the global ledger lock while a VM is acquired."""

from __future__ import annotations

import json
import threading
import unittest
from unittest.mock import patch

from tests.test_dispatch import VMAcceptFixtureMixin
from workro import dispatch as workro_dispatch
from workro.ledger import Ledger

_LOCK_WAIT_S = 5.0


class VMAcceptLedgerLockTests(VMAcceptFixtureMixin, unittest.TestCase):
    def _concurrent_append(self, build_event):
        """Take the ledger lock from another caller/thread and append; report whether it finished in time."""
        done = threading.Event()
        errors = []

        def worker():
            try:
                other = Ledger(self.state)
                with other.exclusive_lock():
                    other.append(build_event(other.read_events()))
                done.set()
            except Exception as exc:  # surfaced via errors below
                errors.append(exc)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        finished = done.wait(_LOCK_WAIT_S)
        return thread, finished, errors

    def _dispatch_with_acquire_hook(self, hook):
        original = workro_dispatch.vm_adapter.VMLeaseAdapter.acquire
        observed = {}

        def acquire(adapter, *args, **kwargs):
            observed.update(hook())
            return original(adapter, *args, **kwargs)

        with patch.object(workro_dispatch.vm_adapter.VMLeaseAdapter, "acquire", acquire):
            code, doc = self._dispatch_accept()
        thread = observed.get("thread")
        if thread is not None:
            thread.join(_LOCK_WAIT_S * 2)
        return code, doc, observed

    def test_concurrent_caller_can_lock_and_append_while_vm_acquire_is_blocked(self):
        claim = self._claim_accept()
        marker = dict(type="dispatch_failed", status="pre_submit_failure", node="other-node",
                      lane="instabox-vm", attempt=1, fence=1, reason="concurrent_writer")

        def hook():
            # Read the raw file: Ledger.read_events() would take the lock from this (dispatching) thread.
            with open(self.ledger.path, encoding="utf-8") as stream:
                events = [json.loads(line) for line in stream if line.strip()]
            write_ahead = [ev for ev in events if ev.get("type") == "claim" and ev.get("reason") == "vm_acquire"]
            thread, finished, errors = self._concurrent_append(lambda _events: dict(marker))
            return dict(thread=thread, finished=finished, errors=errors, write_ahead=len(write_ahead))

        code, doc, observed = self._dispatch_with_acquire_hook(hook)
        self.assertEqual(observed["write_ahead"], 1, "write_ahead claim must precede VM acquire")
        self.assertTrue(observed["finished"], "ledger lock was held while the VM was being acquired")
        self.assertEqual(observed["errors"], [])
        self.assertEqual(code, 0, doc)
        events = self.ledger.read_events()
        self.assertTrue(any(ev.get("reason") == "concurrent_writer" for ev in events))
        submits = [ev for ev in events if ev.get("type") == "submit" and ev.get("node") == "verify-1"]
        self.assertEqual([(ev["attempt"], ev["fence"]) for ev in submits], [(claim["attempt"], claim["fence"])])
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "run", "release"])

    def test_fence_mutation_while_unlocked_refuses_submit(self):
        claim = self._claim_accept()

        def bump_fence(events):
            original = [ev for ev in events if ev.get("type") == "claim" and ev.get("node") == "verify-1"
                        and ev.get("status") not in ("heartbeat", "write_ahead") and ev.get("state") != "write_ahead"][-1]
            return dict(original, fence=claim["fence"] + 1)

        def hook():
            thread, finished, errors = self._concurrent_append(bump_fence)
            return dict(thread=thread, finished=finished, errors=errors)

        code, doc, observed = self._dispatch_with_acquire_hook(hook)
        self.assertTrue(observed["finished"], "fence mutation could not take the ledger lock during VM acquire")
        self.assertEqual(observed["errors"], [])
        self.assertEqual((code, doc["dispatched"], doc["reason"]), (1, False, "stale_fence_at_submit"))
        events = self.ledger.read_events()
        self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == "verify-1" for ev in events))
        receipts = [ev for ev in events if ev.get("type") == "receipt" and ev.get("node") == "verify-1"]
        self.assertEqual([(ev["state"], ev["status"], ev["reason"], ev["attempt"], ev["fence"]) for ev in receipts],
                         [("before_submit_point", "submit_not_started", "stale_fence_at_submit",
                           claim["attempt"], claim["fence"])])
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "release"])
        # The confirmed-released stale dispatch must not block the newer claim.
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "verify-1"))
        self.assertEqual(workro_dispatch.failed_lanes(events, "verify-1", claim["attempt"], fence=claim["fence"] + 1), set())
        self.ledger.append(dict(type="route", node="verify-1", attempt=claim["attempt"], fence=claim["fence"] + 1,
                                lane="instabox-vm", placement="vm_pro", agent="vm"))
        code, doc = self._dispatch_accept()
        self.assertEqual((code, doc["dispatched"], doc["status"]), (0, True, "completed"), doc)
        submits = [ev for ev in self.ledger.read_events() if ev.get("type") == "submit" and ev.get("node") == "verify-1"]
        self.assertEqual([(ev["attempt"], ev["fence"]) for ev in submits], [(claim["attempt"], claim["fence"] + 1)])

    def test_inflight_cap_rechecked_at_submit_after_lock_release(self):
        claim = self._claim_accept()
        limits_path = self.config_dir / "limits.json"
        limits = json.loads(limits_path.read_text(encoding="utf-8"))
        limits["max_inflight_dispatches"] = 1
        limits_path.write_text(json.dumps(limits), encoding="utf-8")
        # Another dispatch submits (and stays open) while this one is acquiring its VM without the lock.
        other_submit = dict(type="submit", state="submitted", status="submitted", node="other-vm-node",
                            node_type="vm_accept", placement="vm_pro", lane="instabox-vm", agent="vm",
                            attempt=1, fence=claim["fence"] + 100, sample_ref="other-sample")

        def hook():
            thread, finished, errors = self._concurrent_append(lambda _events: dict(other_submit))
            return dict(thread=thread, finished=finished, errors=errors)

        code, doc, observed = self._dispatch_with_acquire_hook(hook)
        self.assertTrue(observed["finished"], "concurrent submit could not take the ledger lock during VM acquire")
        self.assertEqual(observed["errors"], [])
        self.assertEqual((code, doc["dispatched"], doc["reason"]), (1, False, "workro_inflight_cap"), doc)
        events = self.ledger.read_events()
        self.assertFalse(any(ev.get("type") == "submit" and ev.get("node") == "verify-1" for ev in events))
        self.assertEqual(workro_dispatch.count_inflight_dispatches(events), 1)
        self.assertFalse(workro_dispatch.unresolved_write_ahead(events, "verify-1"))
        self.assertEqual(self.calls.read_text().splitlines(), ["acquire", "release"])


if __name__ == "__main__":
    unittest.main()
