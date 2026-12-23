"""An older ``workro go`` run waits for a younger run that already writes the same files."""
from __future__ import annotations

import json
from unittest import mock

from tests import test_s1b_wait as wait_fixtures
from tests.test_s1b_entry import pause_after_drive
from workro import entry

SPECS = [{"id": "alpha", "allowed_files": ["src/pkg/alpha.py"]}]
OTHER = [{"id": "beta", "allowed_files": ["src/pkg/beta.py"]}]
WRITER = dict(node="younger-1-impl", node_type="implement", attempt=1, fence=1, sample_ref="attempt-one")
SENT = dict(WRITER, type="submit", status="submitted")
ENDED = dict(WRITER, type="receipt", status="completed", state="completed", exit_code=0)
OPENED = dict(type="pr_opened", node=WRITER["node"], status="opened", pr_number=17)


@mock.patch.object(entry, "_drive", pause_after_drive)
class ActivePeerTests(wait_fixtures.EntryWaitCase):
    def _older(self, **options):
        return self._make_peer_run("older", **{"started_at": 100, "plan_specs": SPECS, **options})

    def _younger(self, *events, **options):
        return self._make_peer_run("younger", **{"started_at": 200, "plan_specs": SPECS,
                                                 "ledger_events": list(events), **options})

    def _edit(self, run_dir, **changes):
        path = run_dir / "journal.json"
        entry._write_json(path, dict(json.loads(path.read_text()), **changes))

    def _append(self, run_dir, *events, engine="engine"):
        with (run_dir / engine / "ledger.jsonl").open("a") as ledger:
            ledger.writelines(json.dumps(event) + "\n" for event in events)

    def _assert_waits(self, run, *named, **options):
        deps = self._wait_deps(**options)
        result, err = self._resume(run, deps)
        self.assertEqual((result["status"], result["reason"]), ("waiting", "awaiting_files"), err)
        self.assertFalse(deps.drive_journals)
        for text in named:
            self.assertIn(text, err)
        return deps

    def _assert_goes_on(self, run, **options):
        deps = self._wait_deps(**options)
        result, err = self._resume(run, deps)
        self.assertEqual(result["reason"], "awaiting_ship", err)
        self.assertEqual(len(deps.drive_journals), 1)
        self.assertEqual(deps._clock.sleeps, [])
        return deps

    def test_a_active_writer_holds_older_run_until_pull_request_settles(self):
        for outcome in ({"state": "closed", "merged": True}, {"state": "closed", "merged": False}):
            with self.subTest(outcome=outcome):
                self._older()
                younger = self._younger(SENT)
                state = {"state": "open"}

                def on_sleep(poll, _seconds):
                    self.assertFalse(deps.drive_journals)
                    if poll == 1:
                        self._append(younger, OPENED, ENDED)
                    elif poll == 3:
                        state.update(outcome)
                        self._write_repo_files({"src/pkg/alpha.py": f"value = {outcome['merged']!r}\n"})
                        self.current_base = self._commit("advance main")

                deps = self._wait_deps(deadline=600, poll_interval=30, on_sleep=on_sleep)
                deps.pull = lambda _repo, _pr: dict(state)
                with self._hold_run_lock(younger):
                    result, err = self._resume("older", deps)
                self.assertEqual(result["reason"], "awaiting_ship", err)
                self.assertIn("waiting for run younger", err)
                self.assertIn("src/pkg/alpha.py", err)
                self.assertGreaterEqual(len(deps._clock.sleeps), 3)
                self.assertEqual([j["base_sha"] for j in deps.drive_journals], [self.current_base])

    def test_b_open_pull_request_without_active_writer_holds_older_run(self):
        self._older()
        younger = self._younger(SENT, ENDED, OPENED)
        self._assert_waits("older", "younger", "#17")
        # The same pull request known only from the journal; a resume goes on waiting.
        (younger / "engine/ledger.jsonl").unlink()
        self._edit(younger, phase="ship", children=[{"pr": 17}])
        self._assert_waits("older", "younger", "#17")
        self._edit(younger, merges={"17": self.sha1})
        self._assert_goes_on("older")

    def test_c_younger_run_without_writer_or_pull_request_waits_itself(self):
        older, younger = self._older(), self._younger()
        with self._hold_run_lock(older):
            self._assert_waits("younger", "older")
        with self._hold_run_lock(younger):
            self._assert_goes_on("older")

    def test_d_disjoint_files_do_not_wait(self):
        self._older()
        younger = self._younger(SENT, OPENED, plan_specs=OTHER)
        with self._hold_run_lock(younger):
            self.assertEqual(self._assert_goes_on("older").gh_calls, [])

    def test_unknown_files_of_an_active_younger_run_block(self):
        self._older()
        self._younger(SENT, plan_specs=None)
        self._assert_waits("older", "younger", "shared_files=unknown")

    def test_e_ended_writer_and_settled_pull_requests_do_not_block(self):
        self._older()
        younger = self._younger(SENT, ENDED, OPENED, phase="ship", children=[{"pr": 17}], merges={"17": self.sha1})
        with self._hold_run_lock(younger):
            self._assert_goes_on("older")

    def test_f_exactly_one_of_both_runs_waits(self):
        older, younger = self._older(), self._younger(SENT)
        with self._hold_run_lock(younger):
            self._assert_waits("older", "younger")
        with self._hold_run_lock(older):
            self._assert_goes_on("younger")

    def test_leftover_of_an_earlier_wave_does_not_make_both_wait(self):
        # Review case: the merge event names a PR that the journal never settled.
        merged = dict(type="merge", node=WRITER["node"], status="merged", pr_number=23)
        leftovers = {"open PR": [SENT, ENDED, merged], "active writer": [SENT], "unreadable ledger": None}
        for own in (None, [SENT, ENDED, OPENED], [SENT]):
            for name, events in leftovers.items():
                for order in (("older", "younger"), ("younger", "older")):
                    with self.subTest(leftover=name, older_leftover=own, order=order):
                        options = dict(wave=2, extra_engine_dirs=("engine",),
                                       children=[{"pr": 11, "spec": "first.spec.json"}], merges={"11": self.sha1})
                        dirs = {"older": self._older(**(options if own else {})), "younger": self._younger(**options)}
                        for run, rows in (("older", own), ("younger", events)):
                            ledger = dirs[run] / "engine/ledger.jsonl"
                            ledger.write_text("{" if rows is None and run == "younger" else "")
                            self._append(dirs[run], *(rows or ()))
                        went_on = []
                        for run in (*order, *order):
                            deps = self._wait_deps()
                            with self._hold_run_lock(dirs["younger" if run == "older" else "older"]):
                                result, err = self._resume(run, deps)
                            if deps.drive_journals:
                                went_on.append(run)
                                break
                            self.assertEqual(result["reason"], "awaiting_files", err)
                        self.assertEqual(went_on, ["younger"])
                        # The run that went on now writes; the older one still waits.
                        self._append(dirs["younger"], dict(SENT, node="younger-w2-1-impl"), engine="engine-w2")
                        self._assert_waits("older", "younger")
                        (dirs["younger"] / "engine-w2/ledger.jsonl").unlink()

    def test_younger_run_waits_when_its_leftover_pull_request_is_no_longer_open(self):
        younger = self._younger(wave=2, extra_engine_dirs=("engine",))
        self._append(younger, OPENED)
        older = self._older()
        self._edit(older, base_sha="", status="waiting", reason="awaiting_files")
        for state in ({"state": "closed"}, OSError("fixture unavailable")):
            with self.subTest(state=state), self._hold_run_lock(older):
                deps = self._wait_deps()
                deps.pull = mock.Mock(side_effect=[state])
                result, err = self._resume("younger", deps)
                self.assertEqual(result["reason"], "awaiting_files", err)
                self.assertFalse(deps.drive_journals)

    def test_older_wait_for_another_run_does_not_free_a_younger_run_without_leftovers(self):
        older = self._older()
        self._edit(older, base_sha="", status="waiting", reason="awaiting_files")
        self._younger()
        with self._hold_run_lock(older):
            self._assert_waits("younger", "older")

    def test_older_writer_blocks_although_another_older_run_waits(self):
        younger = self._younger(wave=2, extra_engine_dirs=("engine",))
        self._append(younger, OPENED)
        older = self._older()
        self._edit(older, base_sha="", status="waiting", reason="awaiting_files")
        self._make_peer_run("writing", started_at=50, plan_specs=SPECS, ledger_events=[dict(SENT, node="writing-1-impl")])
        with self._hold_run_lock(older):
            self._assert_waits("younger", "writing")

    def test_later_wave_wait_preserves_open_pr_and_unreadable_prior_ledger(self):
        younger = self._younger(OPENED, wave=2, extra_engine_dirs=("engine",),
                                children=[{"pr": 11, "spec": "first.spec.json"}], merges={"11": self.sha1})
        with self._hold_run_lock(younger):
            with self.subTest(evidence="open PR"):
                self._older()
                self._assert_waits("older", "younger", "#17")
            (younger / "engine-w2/ledger.jsonl").unlink()
            prior = younger / "engine/ledger.jsonl"
            prior.write_text("{")
            with self.subTest(evidence="unreadable ledger"):
                self._older()
                self._assert_waits("older", "younger", f"unreadable ledger={prior}")
            prior.write_text("")
            self._older()
            self._assert_goes_on("older")

    def test_bad_pr_metadata_does_not_hide_a_younger_writer(self):
        younger = self._younger(SENT)
        with self._hold_run_lock(younger):
            for changes in ({"merges": {"broken": ""}}, {"children": ["broken"]},
                            {"children": [{"pr": "broken", "engine_state_dir": ["broken"]}]}):
                with self.subTest(changes=changes):
                    self._older()
                    self._edit(younger, **({"merges": {}, "children": []} | changes))
                    self._assert_waits("older", "younger", "src/pkg/alpha.py")

    def test_unreplayable_event_in_younger_ledger_blocks(self):
        self._older()
        younger = self._younger(SENT, dict(SENT, node=[]))
        with self._hold_run_lock(younger):
            self._assert_waits("older", "younger", f"unreadable ledger={younger / 'engine/ledger.jsonl'}")

    def test_unreadable_journal_of_known_younger_peer_during_wait(self):
        self._older()
        first = self._make_peer_run("first", started_at=50, plan_specs=SPECS, children=[{"pr": 11}])
        younger = self._younger()

        def settle_first(poll, _seconds):
            if poll == 1:
                self._edit(first, merges={"11": self.sha1})
                (younger / "journal.json").write_text("{")
                (younger / "engine/ledger.jsonl").write_text("{")

        deps = self._wait_deps(deadline=15, on_sleep=settle_first)
        result, err = self._resume("older", deps)
        self.assertEqual(result["reason"], "awaiting_ship", err)
        self.assertIn("dead run first", err)
        self.assertNotIn("younger", err)
        self.assertEqual(deps._clock.sleeps, [5])
        self.assertEqual(len(deps.drive_journals), 1)

    def test_known_younger_writer_is_rechecked_even_if_journal_read_fails(self):
        self._older()
        younger = self._younger(SENT)

        def finish_writer(poll, _seconds):
            if poll == 1:
                (younger / "journal.json").write_text("{")
            elif poll == 2:
                self._append(younger, ENDED)

        deps = self._wait_deps(deadline=15, on_sleep=finish_writer)
        result, err = self._resume("older", deps)
        self.assertEqual(result["reason"], "awaiting_ship", err)
        self.assertEqual(deps._clock.sleeps, [5, 5])
        self.assertEqual(len(deps.drive_journals), 1)

    def test_damaged_journal_of_known_younger_peer_keeps_the_older_run_waiting(self):
        def drop(*keys, **changes):
            return lambda doc: {**{k: v for k, v in doc.items() if k not in keys}, **changes}

        damages = {
            "started_at": drop(started_at="soon"), "goal file": drop("started_at", goal_file="missing.md"),
            "run": drop("run"), "other run": drop(run="older"), "repo": drop(repo=None), "phase": drop("phase"),
            "status": drop("status"), "state_dir": drop(state_dir=None), "children": drop(children=None),
            "child": drop(children=[{"pr": "17"}]), "empty": lambda doc: {},
        }
        for evidence in ("writer", "pull request"):
            for name, damage in damages.items():
                with self.subTest(evidence=evidence, damage=name):
                    self._older()
                    younger = self._younger(*([SENT] if evidence == "writer" else []),
                                            children=[] if evidence == "writer" else [{"pr": 17}])
                    path = younger / "journal.json"
                    if evidence != "writer":
                        (younger / "engine/ledger.jsonl").unlink(missing_ok=True)

                    def on_sleep(poll, _seconds):
                        if poll == 1:
                            path.write_text(json.dumps(damage(json.loads(path.read_text()))))

                    deps = self._assert_waits("older", "younger", deadline=15, on_sleep=on_sleep)
                    self.assertEqual(deps._clock.sleeps, [5, 5, 5])

    def test_unreadable_younger_ledger_blocks_only_with_shared_or_unknown_files(self):
        for specs, blocks in ((OTHER, False), (SPECS, True), (None, True)):
            with self.subTest(specs=specs):
                self._older()
                younger = self._younger(plan_specs=specs)
                (younger / "engine/ledger.jsonl").write_text("{")
                if blocks:
                    self._assert_waits("older", "younger", "unreadable ledger=")
                else:
                    self._assert_goes_on("older")

    def test_unreadable_younger_journal_fields_do_not_block(self):
        for changes in ({"children": None}, {"children": ["broken"]}, {"merges": {"broken": ""}}):
            with self.subTest(changes=changes):
                self._older()
                self._edit(self._younger(), **changes)
                self._assert_goes_on("older")

    def test_unreadable_pull_request_blocks_only_after_it_was_seen_open(self):
        self._older()
        self._younger(SENT, ENDED, OPENED)
        reads = [{"state": "open"}, OSError("fixture unavailable"), OSError("fixture unavailable")]
        deps = self._wait_deps(deadline=125)
        deps.pull = mock.Mock(side_effect=reads)
        result, err = self._resume("older", deps)
        self.assertEqual(result["reason"], "awaiting_files", err)
        self.assertEqual(deps.pull.call_count, 3)
        self.assertEqual(err.count("could not read pull request #17"), 1)
        self.assertEqual(sum(deps._clock.sleeps), 125)
        deps = self._wait_deps()
        deps.pull = mock.Mock(side_effect=OSError("fixture unavailable"))
        result, err = self._resume("older", deps)
        self.assertEqual(result["reason"], "awaiting_ship", err)
