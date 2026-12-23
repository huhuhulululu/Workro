"""A failed append leaves no trace, and one bad ledger does not refuse the seats of other runs."""

from __future__ import annotations

from contextlib import redirect_stderr
import errno
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from tests import config_test_dir
from workro import slots
from workro.host_reservations import (
    counts, reap_expired_reservations, register_state_dir, registry_path, release, reserve,
)
from workro.ledger import Ledger, LedgerError

NOW = 1000.0
BAD_ROWS = (b"{torn\n", b"[1]\n", b'{"type":"not_an_event"}\n', b"\xff\n", b'{"type":"not_an_event"}')


def _submit(node, fence=1):
    return {"type": "submit", "node": node, "graph": "task-a", "node_type": "implement", "placement": "local",
            "attempt": 1, "fence": fence, "state": "submitted", "status": "submitted", "timestamp": NOW,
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
    def opener(path, mode="r", **kwargs):
        return file_type(path, mode.replace("b", "")) if path == ledger.path else open(path, mode, **kwargs)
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

    def test_first_error_is_raised_when_the_cut_fails(self):
        self.ledger.append(_submit("n1"))
        with _ledger_opens_as(self.ledger, _FullDiskNoCut), self.assertRaisesRegex(OSError, "first error"):
            self.ledger.append(_submit("n2"))
        # The bytes stay as a fragment, which the next append removes.
        with self.assertRaises(LedgerError):
            self.ledger.read_events()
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


class SeatTest(unittest.TestCase):
    def setUp(self):
        root = _temp_root(self)
        self.cfg, self.own, self.other = root / "cfg", root / "own", root / "other"
        for path in (self.cfg, self.own, self.other):
            path.mkdir(mode=0o700)
        self.bad = self.other / "ledger.jsonl"

    def _reserve(self, token, state_dir=None, *, cap=9, now=NOW, **kwargs):
        err = io.StringIO()
        with redirect_stderr(err):
            result = reserve("local", "local", token, 1, state_dir or self.own, cap=cap, config_dir=self.cfg,
                             now=now, **kwargs)
        return result, err.getvalue()

    def _registry(self):
        return json.loads(registry_path(self.cfg).read_text())

    def test_bad_ledger_of_another_run_is_set_aside(self):
        self.assertEqual(self._reserve("other-1", self.other, reserve_ttl_s=1)[0], (True, None))
        entry = self._registry()["entries"]["other-1"]
        for number, row in enumerate(BAD_ROWS):
            with self.subTest(row=row):
                content = _line(_submit("n1")) + b"\n" + row
                if row.endswith(b"\n"):
                    content += _line(_submit("n2")) + b"\n"
                self.bad.write_bytes(content)
                # The entry is long expired, but without its ledger nothing proves that the seat is free.
                result, err = self._reserve(f"own-{number}", now=NOW + 500, cap=number + 2)
                self.assertEqual(result, (True, None))
                self.assertEqual((err.count(str(self.bad)), err.count("\n")), (1, 1))
                self.assertEqual(self._reserve("own-over", now=NOW + 500, cap=number + 2)[0], (False, "pool_cap_reached"))
                self.assertEqual(self._registry()["entries"]["other-1"], entry)
                self.assertIn(str(self.other), self._registry()["state_dirs"])
                self.assertEqual(self.bad.read_bytes(), content)

    def test_bad_ledger_of_another_run_keeps_its_release_marker(self):
        Ledger(str(self.other)).append(_submit("n1"))
        rows = self.bad.read_bytes()
        self.assertEqual(self._reserve("other-1", self.other, node_id="n1", dispatch_id="ctx_n1")[0], (True, None))
        self.assertEqual(release("other-1", 1, config_dir=self.cfg, now=NOW), (True, None))
        marker = self._registry()["released"]
        self.bad.write_bytes(b"{torn\n" + rows)
        self.assertEqual(self._reserve("own-1")[0], (True, None))
        self.assertEqual(self._registry()["released"], marker)
        self.bad.write_bytes(rows)
        self.assertEqual(counts(config_dir=self.cfg, now=NOW), {"local": {"local": 1}})

    def test_bad_ledger_of_the_asking_run_refuses(self):
        for row in BAD_ROWS:
            with self.subTest(row=row):
                (self.own / "ledger.jsonl").write_bytes(row)
                self.assertEqual(self._reserve("own-1"), ((False, "ledger_unreadable"), ""))
        self.assertFalse(registry_path(self.cfg).exists())

    def test_ledger_that_cannot_be_opened_is_handled_like_a_bad_one(self):
        self.assertEqual(self._reserve("other-1", self.other)[0], (True, None))
        real_open, real_stat = os.open, os.stat

        def denied(real):
            def call(path, *args, **kwargs):
                if str(path).startswith(str(self.other)):
                    raise PermissionError(errno.EACCES, "denied", str(path))
                return real(path, *args, **kwargs)
            return call

        def check():
            result, err = self._reserve("own-1", cap=1)
            self.assertEqual((result, err.count(str(self.bad))), ((False, "pool_cap_reached"), 1))
            self.assertEqual(self._reserve("other-2", self.other)[0], (False, "ledger_unreadable"))
            self.assertIn(str(self.other), self._registry()["state_dirs"])

        with self.subTest("rights"), patch("workro.host_reservations.os.open", denied(real_open)):
            check()
        with self.subTest("rights of the folder above"), \
                patch("workro.host_reservations.os.open", denied(real_open)), \
                patch("workro.host_reservations.os.stat", denied(real_stat)):
            result, err = self._reserve("own-1", cap=1)
            self.assertEqual((result, err.count(str(self.bad))), ((False, "pool_cap_reached"), 1))
        with self.subTest("link"):
            self.bad.symlink_to(self.own / "elsewhere")
            check()
            self.bad.unlink()
        with self.subTest("no regular file"):
            self.bad.mkdir()
            check()

    def test_fragment_in_another_ledger_is_silent_and_its_rows_count(self):
        content = _line(_submit("n1")) + b"\n" + _line(_submit("n2"))[:-5]
        self.bad.write_bytes(content)
        self.assertEqual(self._reserve("other-1", self.other), ((True, None), ""))
        self.assertEqual(self._reserve("own-1", cap=2), ((False, "pool_cap_reached"), ""))
        self.assertEqual(self._reserve("own-1", cap=3), ((True, None), ""))
        self.assertEqual(self.bad.read_bytes(), content)

    def test_counts_and_reaping_set_a_bad_ledger_aside(self):
        self.assertEqual(self._reserve("other-1", self.other, terminal_handle="term-1", reserve_ttl_s=1)[0], (True, None))
        self.bad.write_bytes(b"{torn\n")
        closed = []
        with redirect_stderr(io.StringIO()):
            report = reap_expired_reservations(
                config_dir=self.cfg, now=NOW + 500, terminal_closer=lambda *call: closed.append(call) or True)
            self.assertEqual(counts(config_dir=self.cfg, now=NOW + 500), {"local": {"local": 1}})
        self.assertEqual((report, closed), ({"closed": [], "close_failed": []}, []))

    def _local_seat(self, limit, placements=("local",)):
        (self.cfg / "limits.json").write_text(json.dumps({
            "freshness_s": 600, "local_workers": [1, 4], "plane_caps": {"value": {"cloud": 4, "remote": 4, "vm": 4, "local": 4}},
            "max_inflight_dispatches": 8,
            "hosts": {"host-a": {"placements": list(placements), "max_total": limit, "max_heavy": limit}},
        }))
        return {"placement": "local", "lane": "lane-a", "config_dir": self.cfg}

    def test_local_pool_with_host_alias_still_fills_physical_host(self):
        seat = self._local_seat(1)
        self.assertEqual(reserve("alias", "local", "other-1", 1, self.other, cap=2, config_dir=self.cfg,
                                 node_id="n1", task_id="task-a", attempt_id=1, now=NOW), (True, None))
        rows = _line(_submit("n1")) + b"\n"
        registry = self._registry()
        for suffix in (b"", b"{torn\n", b"{torn\n" + _line(_submit("n2")) + b"\n"):
            with self.subTest(suffix=suffix), redirect_stderr(io.StringIO()) as err:
                self.bad.write_bytes(rows + suffix)
                with self.assertRaises(slots.SlotRefused) as refused:
                    with slots.take("own-1", **seat):
                        pass
                self.assertEqual(refused.exception.code, "host_full")
                expected = int(bool(suffix))
                self.assertEqual((err.getvalue().count(str(self.bad)), len(err.getvalue().splitlines())),
                                 (expected, expected))
                self.assertEqual(self.bad.read_bytes(), rows + suffix)
                self.assertEqual(self._registry(), registry)
        # A refused slots.take must not silence a later standalone reserve request.
        result, err = self._reserve("own-after-refusal", cap=2)
        self.assertEqual(result, (True, None))
        self.assertEqual((err.count(str(self.bad)), len(err.splitlines())), (1, 1))

    def test_host_cap_counts_the_entries_of_a_bad_folder_once(self):
        seat = self._local_seat(2)
        identity = {"node_id": "n1", "task_id": "task-a", "attempt_id": 1}
        self.assertEqual(self._reserve("other-1", self.other, **identity)[0], (True, None))
        self.bad.write_bytes(b"{torn\n")
        err = io.StringIO()
        with redirect_stderr(err):
            # The live slot and the entry of the same attempt are one seat.
            with slots.take(slots.slot_key(self.other, "task-a", "n1", 1, 1), **seat), slots.take("own-1", **seat):
                pass
            self.assertEqual((err.getvalue().count(str(self.bad)), len(err.getvalue().splitlines())), (2, 2))
            with slots.take("own-1", **seat), self.assertRaises(slots.SlotRefused) as refused:
                slots.take("own-2", **seat)
        self.assertEqual(refused.exception.code, "host_full")
        self.assertEqual((err.getvalue().count(str(self.bad)), len(err.getvalue().splitlines())), (4, 4))

    def test_one_local_request_reports_a_bad_ledger_once_across_both_checks(self):
        seat = self._local_seat(3, placements=("local", "vm"))
        self.assertEqual(self._reserve("other-1", self.other)[0], (True, None))
        self.bad.write_bytes(_line(_submit("n1")) + b"\n{torn\n" + _line(_submit("n2")) + b"\n")
        # Both matching keys and dispatch/exec_local distinct keys report once per request.
        pairs = (("own-1", "own-1"), ("own-2", "own-2"),
                 (slots.slot_key(self.own, "task-b", "n3", 1, 1), "local:tok-3"))
        for slot_token, res_token in pairs:
            with self.subTest(token=res_token), redirect_stderr(io.StringIO()) as err:
                with slots.take(slot_token, **seat):
                    self.assertEqual((err.getvalue().count(str(self.bad)), len(err.getvalue().splitlines())), (1, 1))
                    result = reserve("local", "local", res_token, 1, self.own, cap=4, config_dir=self.cfg, now=NOW)
                self.assertEqual(result, (True, None))
                self.assertEqual((err.getvalue().count(str(self.bad)), len(err.getvalue().splitlines())), (1, 1))
        # Once slots.take closes, a standalone reserve is a new request and reports once.
        result, err = self._reserve("own-standalone", cap=6)
        self.assertEqual(result, (True, None))
        self.assertEqual((err.count(str(self.bad)), len(err.splitlines())), (1, 1))
        # A mapped non-local seat never calls reserve; slots.take still names the bad ledger once,
        # and holding that VM slot does not silence an unrelated local reserve.
        with redirect_stderr(io.StringIO()) as err:
            with slots.take("vm-1", placement="vm", lane="vm-lane", config_dir=self.cfg):
                self.assertEqual((err.getvalue().count(str(self.bad)), len(err.getvalue().splitlines())), (1, 1))
                res2, err2 = self._reserve("own-during-vm", cap=6)
        self.assertEqual(res2, (True, None))
        self.assertEqual((err2.count(str(self.bad)), len(err2.splitlines())), (1, 1))

    def test_counts_for_good_ledgers(self):
        ledger = Ledger(str(self.other))
        ledger.append_many([_submit("n1"), _submit("n2")])
        register_state_dir(self.other, config_dir=self.cfg)
        self.assertEqual(self._reserve("own-1"), ((True, None), ""))
        self.assertEqual(counts(config_dir=self.cfg, now=NOW), {"local": {"local": 3}})
        ledger.append({**_submit("n1"), "type": "receipt", "state": "completed", "status": "completed", "exit_code": 0})
        self.assertEqual(counts(config_dir=self.cfg, now=NOW), {"local": {"local": 2}})


if __name__ == "__main__":
    unittest.main()
