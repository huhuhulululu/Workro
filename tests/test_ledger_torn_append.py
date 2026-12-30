"""A failed append leaves no trace, and a torn last ledger line does not refuse seat requests."""

from __future__ import annotations

import errno
import fcntl
import io
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import slots
from workro.host_reservations import (
    HostReservationError, counts, register_state_dir, registry_path, release, reserve,
)
from workro.ledger import Ledger

NOW = 1000.0
BAD_ROWS = (b"{torn\n", b"[1]\n", b'{"type":"not_an_event"}\n', b"\xff\n", b'{"type":"not_an_event"}')


def _submit(node, placement="local"):
    return {"type": "submit", "node": node, "graph": "task-a", "node_type": "implement", "placement": placement,
            "attempt": 1, "fence": 1, "state": "submitted", "status": "submitted", "timestamp": NOW,
            "sample_ref": f"ctx_{node}"}


def _line(event):
    return json.dumps(event, separators=(",", ":")).encode()


def _temp_root(test):
    context = config_test_dir()
    root = context.__enter__()
    test.addCleanup(context.__exit__, None, None, None)
    return Path(os.path.realpath(root))


class _FullDisk(io.FileIO):
    """Store the first bytes of a write, then report a full disk."""

    cut_fails = False
    room = 10

    def write(self, data):
        if self.room:
            stored = super().write(bytes(data[:self.room]))
            self.room = 0
            return stored
        raise OSError(errno.ENOSPC, "first error")

    def truncate(self, size=None):
        if self.cut_fails:
            raise OSError(errno.EIO, "cut error")
        return super().truncate(size)


class _FullDiskNoCut(_FullDisk):
    cut_fails = True


def _ledger_opens_as(ledger, file_type):
    writer = threading.current_thread()

    def opener(path, mode="r", **kwargs):
        if path == ledger.path and threading.current_thread() is writer:
            return file_type(path, mode.replace("b", ""))
        return open(path, mode, **kwargs)

    return patch("workro.ledger.open", opener, create=True)


class AppendTest(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(str(_temp_root(self) / "state"))
        self.path = Path(self.ledger.path)

    def test_failed_write_leaves_the_bytes_of_before(self):
        whole = _line(_submit("n1"))
        for before in (b"", whole + b"\n", whole):
            with self.subTest(before=before):
                self.path.write_bytes(before)
                with _ledger_opens_as(self.ledger, _FullDisk), self.assertRaisesRegex(OSError, "first error"):
                    self.ledger.append_many([_submit("n2"), _submit("n3")])
                self.assertEqual(self.path.read_bytes(), before)
                self.ledger.append(_submit("n4"))
                self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n1", "n4"] if before else ["n4"])

    def test_failed_sync_leaves_the_bytes_of_before(self):
        self.ledger.append(_submit("n1"))
        before = self.path.read_bytes()
        with patch("workro.ledger.os.fsync", side_effect=OSError(errno.EIO, "sync error")):
            with self.assertRaisesRegex(OSError, "sync error"):
                self.ledger.append(_submit("n2"))
        self.assertEqual(self.path.read_bytes(), before)
        self.ledger.append(_submit("n3"))
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n1", "n3"])

    def test_first_error_is_raised_when_the_cut_fails(self):
        self.ledger.append(_submit("n1"))
        with _ledger_opens_as(self.ledger, _FullDiskNoCut), self.assertRaisesRegex(OSError, "first error"):
            self.ledger.append(_submit("n2"))
        # The bytes stay as a fragment on disk (skipped by read_events), which the next append removes.
        self.assertTrue(self.path.read_bytes().endswith(_line(_submit("n2"))[:_FullDiskNoCut.room]))
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n1"])
        self.ledger.append(_submit("n3"))
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n1", "n3"])

    def test_next_append_removes_a_fragment_and_keeps_a_complete_object(self):
        first, last, new = _line(_submit("n1")), _line(_submit("n2")), _line(_submit("n3"))
        for tail, kept in ((last[:-1], b""), (b"\xff", b""), (b"\0\0", b""), (b"12", b""), (last, last + b"\n")):
            for head in (b"", first + b"\n"):
                with self.subTest(tail=tail, head=head):
                    self.path.write_bytes(head + tail)
                    self.ledger.append(_submit("n3"))
                    self.assertEqual(self.path.read_bytes(), head + kept + new + b"\n")

    def test_failed_write_after_a_removed_fragment_keeps_the_rows(self):
        rows = _line(_submit("n1")) + b"\n"
        self.path.write_bytes(rows + b'{"type":"sub')
        with _ledger_opens_as(self.ledger, _FullDisk), self.assertRaisesRegex(OSError, "first error"):
            self.ledger.append(_submit("n2"))
        self.assertEqual(self.path.read_bytes(), rows)

    def test_waiting_append_lands_after_the_cut(self):
        self.ledger.append(_submit("n1"))
        real_flock = fcntl.flock
        steps, waited, at_lock = [], [], threading.Event()

        def lock_is_held():
            with open(self.ledger.lock_path, "a") as probe:
                try:
                    real_flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False

        def flock(fd, operation):
            if threading.current_thread() is second and operation == fcntl.LOCK_EX:
                waited.append(lock_is_held())
                at_lock.set()
            return real_flock(fd, operation)

        class Probed(_FullDisk):
            def _note(self, step):
                steps.append((step, lock_is_held()))

            def seek(self, *args):
                self._note("look")
                return super().seek(*args)

            def write(self, data):
                if not at_lock.is_set():
                    second.start()
                    if not at_lock.wait(30):
                        raise AssertionError("second writer did not reach the ledger lock")
                self._note("write")
                return super().write(data)

            def truncate(self, size=None):
                self._note("cut")
                result = super().truncate(size)
                self._note("after cut")
                return result

        # Another Ledger object, so that only the file lock orders the two appends.
        other = Ledger(self.ledger.state_dir)
        second = threading.Thread(target=other.append, args=(_submit("n3"),))
        # Keep the fault installed while the waiting writer opens the ledger.
        with patch("workro.ledger.fcntl.flock", flock), _ledger_opens_as(self.ledger, Probed):
            try:
                with self.assertRaisesRegex(OSError, "first error"):
                    self.ledger.append(_submit("n2"))
            finally:
                if second.ident is not None:
                    second.join()
        self.assertEqual(waited, [True])
        self.assertEqual([step for step, _ in steps], ["look", "look", "write", "write", "cut", "after cut"])
        self.assertTrue(all(held for _, held in steps), steps)
        self.assertEqual([e["node"] for e in self.ledger.read_events()], ["n1", "n3"])


class SeatTest(unittest.TestCase):
    def setUp(self):
        root = _temp_root(self)
        self.cfg, self.own, self.other = root / "cfg", root / "own", root / "other"
        for path in (self.cfg, self.own, self.other):
            path.mkdir(mode=0o700)
        self.ledger = self.other / "ledger.jsonl"

    def _reserve(self, token, state_dir=None, *, cap=9, **kwargs):
        return reserve("local", "local", token, 1, state_dir or self.own, cap=cap, config_dir=self.cfg, now=NOW, **kwargs)

    def _registry(self):
        return json.loads(registry_path(self.cfg).read_text())

    def _limits(self, total):
        (self.cfg / "limits.json").write_text(json.dumps({
            "freshness_s": 600, "local_workers": [1, 4], "plane_caps": {"value": {"cloud": 4, "remote": 4, "vm": 4, "local": 4}},
            "max_inflight_dispatches": 8,
            "hosts": {name: {"placements": [placement], "max_total": total, "max_heavy": total}
                      for name, placement in (("host-a", "local"), ("host-b", "vm"))},
        }))

    def _take(self, placement):
        return slots.take("own-1", placement=placement, lane="lane-a", config_dir=self.cfg)

    def test_fragment_in_another_ledger_keeps_the_rows_before_it(self):
        register_state_dir(self.other, config_dir=self.cfg)
        for placement in ("local", "vm"):
            rows = _line(_submit("n1", placement)) + b"\n"
            seen = []
            for tail in (b"", _line(_submit("n2", placement))[:-5], b"\xff"):
                with self.subTest(placement=placement, tail=tail):
                    self.ledger.write_bytes(rows + tail)
                    seen.append(counts(config_dir=self.cfg, now=NOW))
                    self.assertEqual(sum(sum(pools.values()) for pools in seen[-1].values()), 1)
                    self.assertEqual(seen[-1], seen[0])
                    self._limits(1)
                    with self.assertRaises(slots.SlotRefused) as refused:
                        self._take(placement)
                    self.assertEqual(refused.exception.code, "host_full")
                    self._limits(2)
                    with self._take(placement):
                        pass
                    local_rows = int(placement == "local")
                    if local_rows:
                        self.assertEqual(self._reserve("own-1", cap=1), (False, "pool_cap_reached"))
                    self.assertEqual(self._reserve("own-1", cap=1 + local_rows), (True, None))
                    self.assertEqual(release("own-1", 1, config_dir=self.cfg, now=NOW), (True, None))
                    self.assertEqual(self._registry()["entries"], {})
                    self.assertEqual(self.ledger.read_bytes(), rows + tail)

    def test_fragment_in_the_ledger_of_the_asking_run(self):
        content = _line(_submit("n1")) + b"\n" + _line(_submit("n2"))[:-5]
        self.ledger.write_bytes(content)
        self.assertEqual(self._reserve("own-1", self.other, cap=1), (False, "pool_cap_reached"))
        self.assertEqual(self._reserve("own-1", self.other, cap=2), (True, None))
        self.assertEqual(self._registry()["entries"]["own-1"]["ledger_start"], 1)
        self.assertEqual(self.ledger.read_bytes(), content)

    def test_release_with_a_fragment_writes_the_marker(self):
        rows = _line(_submit("n1")) + b"\n"
        markers = []
        for tail in (b"", b'{"type":"rec'):
            with self.subTest(tail=tail):
                self.ledger.unlink(missing_ok=True)
                self.assertEqual(self._reserve("other-1", self.other, node_id="n1", dispatch_id="ctx_n1"), (True, None))
                self.ledger.write_bytes(rows + tail)
                self.assertEqual(release("other-1", 1, config_dir=self.cfg, now=NOW), (True, None))
                markers.append(self._registry()["released"])
                self.assertEqual(len(markers[-1]), 1)
                self.assertEqual(counts(config_dir=self.cfg, now=NOW), {})
                self.assertEqual(self.ledger.read_bytes(), rows + tail)
        self.assertEqual(markers[0], markers[1])

    def _assert_refused_with_path(self):
        before = registry_path(self.cfg).read_bytes()
        self.assertEqual(self._reserve("own-1"), (False, "ledger_unreadable"))
        with self.assertRaises(HostReservationError) as unread:
            counts(config_dir=self.cfg, now=NOW)
        with self.assertRaises(slots.SlotError) as refused:
            self._take("local")
        for error in (unread.exception, refused.exception):
            self.assertEqual(error.code, "ledger_unreadable")
            self.assertIn(str(self.ledger), str(error))
        self.assertEqual(registry_path(self.cfg).read_bytes(), before)
        self.assertEqual(list(self.cfg.rglob("*.slot")), [])

    def test_bad_ledger_of_another_run_refuses_and_names_its_path(self):
        self._limits(4)
        register_state_dir(self.other, config_dir=self.cfg)
        for row in BAD_ROWS:
            with self.subTest(row=row):
                content = _line(_submit("n1")) + b"\n" + row
                if row.endswith(b"\n"):
                    # A torn last line does not hide the bad line before it.
                    content += _line(_submit("n2")) + b"\n" + b'{"type":"sub'
                self.ledger.write_bytes(content)
                self._assert_refused_with_path()
                self.assertEqual(self.ledger.read_bytes(), content)
        self.ledger.unlink()
        with self.subTest("link"):
            self.ledger.symlink_to(self.own / "elsewhere")
            self._assert_refused_with_path()
            self.ledger.unlink()
        with self.subTest("no regular file"):
            self.ledger.mkdir()
            self._assert_refused_with_path()

    def test_counts_for_good_ledgers(self):
        ledger = Ledger(str(self.other))
        ledger.append_many([_submit("n1"), _submit("n2")])
        register_state_dir(self.other, config_dir=self.cfg)
        self.assertEqual(self._reserve("own-1"), (True, None))
        self.assertEqual(counts(config_dir=self.cfg, now=NOW), {"local": {"local": 3}})
        ledger.append({**_submit("n1"), "type": "receipt", "state": "completed", "status": "completed", "exit_code": 0})
        self.assertEqual(counts(config_dir=self.cfg, now=NOW), {"local": {"local": 2}})
        # A complete last row without its newline counts like any other.
        with self.ledger.open("ab") as out:
            out.write(_line(_submit("n3")))
        self.assertEqual(counts(config_dir=self.cfg, now=NOW), {"local": {"local": 3}})


if __name__ == "__main__":
    unittest.main()
