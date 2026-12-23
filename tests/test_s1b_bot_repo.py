"""``workro go`` on a repo whose own bot merges, with stubbed writers and pull requests."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from tests._helpers_cli_run import policy_docs, write_json_docs
from tests.test_s1b_entry import pause_after_drive, write_plan_specs
from workro import cli, entry, entry_bot_repo, entry_ship, intake_split, ship
from workro.ledger import Ledger
from workro.policy import DataLevelDecision, policy_digest

REAL_DRIVE = cli._GoDeps.drive
REPO = "org/product"
TWO = [{"id": "a", "verify": ["echo a"]}, {"id": "b"}]
CHAIN = [{"id": "a", "verify": ["echo a"]}, {"id": "b", "depends_on": ["a"]}]


def link(pr):
    return f"https://example.invalid/{REPO}/pull/{pr}"


def _green_check(name="ci"):
    return {"__typename": "CheckRun", "name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}


class BotRepoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(os.path.realpath(temp.name))
        self.cfg, self.state = root / "cfg", root / "state"
        self.cfg.mkdir()
        self.state.mkdir()
        self.policy()
        self.calls, self.pulls, self.specs, self.main, self.reviewed = [], {}, TWO, "1" * 40, True
        self.clock, self.pauses = [1000.0], []
        self.check_plans = {}
        self.check_read_errors = {}
        self.api = mock.Mock(side_effect=lambda path, *, reason: self.pulls[int(path.split("/")[1])])
        self.forbidden = {name: mock.Mock(side_effect=AssertionError(name)) for name in ("request_signature", "ship", "deploy")}
        stubs = dict(
            checkout=lambda deps, repo: self.calls.append("checkout") or str(root), _handoff=self.handoff,
            prepare_engine=lambda deps, *a, **kw: ("", False), engine_commit=lambda deps, journal: "",
            base_sha=lambda deps, repo: self.main, base_contains=lambda deps, repo, base, commits: base in commits,
            split=self.split, drive=self.drive, peer_state_dirs=lambda deps: [], **self.forbidden)
        for patch in (mock.patch.multiple(cli._GoDeps, **stubs),
                      mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 0),
                      mock.patch.object(entry_ship, "_sleep", side_effect=AssertionError("sleep")),
                      mock.patch.object(entry_bot_repo, "_monotonic", side_effect=lambda: self.clock[0]),
                      mock.patch.object(entry_bot_repo, "_sleep", side_effect=self._pause),
                      mock.patch.object(cli.ship, "Hosted", side_effect=self._hosted),
                      mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state),
                                                   "ORCA_AGENT_SESSION_ID": ""})):
            patch.start()
            self.addCleanup(patch.stop)

    def _pause(self, seconds):
        self.pauses.append(seconds)
        self.clock[0] += seconds

    def _checks_for(self, pr):
        if pr in self.check_read_errors:
            raise ship.Refused(self.check_read_errors[pr])
        plan = self.check_plans.get(pr)
        if callable(plan):
            return plan()
        if isinstance(plan, list) and plan and isinstance(plan[0], list):
            return plan.pop(0)
        if plan is not None:
            return list(plan)
        return [_green_check()]

    def _hosted(self, repo):
        outer = self

        class HostedStub:
            host = "example.invalid"
            interval = None
            deadline = None

            def __init__(self, _repo):
                self.api = outer.api

            def check_contexts(self, head, pr_id):
                pr = int(pr_id.rsplit("_", 1)[-1]) if isinstance(pr_id, str) and "_" in pr_id else None
                if pr is None:
                    for num, row in outer.pulls.items():
                        if row.get("node_id") == pr_id:
                            pr = num
                            break
                for check in outer._checks_for(pr):
                    yield check

            def repeat(self, read):
                return read()

            @contextmanager
            def read_deadline(self, deadline):
                self.deadline = deadline
                try:
                    yield
                finally:
                    self.deadline = None

        return HostedStub(repo)

    def set_checks(self, pr, plan):
        self.check_plans[pr] = plan
        self.check_read_errors.pop(pr, None)

    def test_modules_import_independently(self):
        for name in ("workro.entry", "workro.entry_ship", "workro.entry_bot_repo"):
            with self.subTest(module=name):
                subprocess.run([sys.executable, "-B", "-c", f"import {name}"], check=True, timeout=10)

    def test_go_opens_bot_repo_prs_in_one_call(self):
        self.assertNotIn(REPO, entry.GO_REPOS)
        doc = self.go("Deliver.", "--repo", REPO)
        self.assertEqual((doc["phase"], doc["status"], doc["reason"], doc["prs"]),
                         ("ship", "done", "prs_open", [link(7), link(8)]))
        self.assertEqual(self.calls.count(("drive", self.main)), 1)
        entry_ship._sleep.assert_not_called()

    def test_both_levels_end_at_open_prs_and_only_local_only_is_pinned(self):
        for local_only, level, pin in ((True, "local_only", "host:local"), (False, "normal", None)):
            with self.subTest(level=level):
                self.calls.clear()
                self.pulls.clear()
                self.policy(local_only=local_only)
                self.assertEqual(entry_bot_repo.decide(REPO), (True, None))
                doc = self.go("Deliver.", "--repo", REPO)
                self.assertEqual((doc["phase"], doc["status"], doc["reason"], doc["prs"]),
                                 ("ship", "done", "prs_open", [link(7), link(8)]))
                self.run_dir = self.state / "entry" / doc["run"]
                journal = self.journal()
                self.assertEqual(journal["merges"], {})
                specs = [json.loads(Path(path).read_text()) for path in journal["specs"]]
                self.assertEqual([(spec["data_level"], spec.get("placement_constraint")) for spec in specs], [(level, pin)] * 2)
                self.assertEqual(self.drive_command(journal), level)

    def drive_command(self, journal):
        """Run the real drive with a stubbed engine and return the data level that it passes on."""
        info = mock.Mock(checkout=Path("/engine"), commit="c" * 40)
        deps = cli._GoDeps(mock.Mock(resume=journal["run"], repo=REPO), self.state, None, None, None, None)
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(deps, "_prepare_launch", return_value=(info, {})), \
                mock.patch.object(deps, "_children_from_ledger", side_effect=[None, []]), \
                mock.patch.object(cli.subprocess, "run", return_value=done) as run:
            REAL_DRIVE(deps, journal["run"], journal["specs"], journal)
        command = run.call_args.args[0]
        self.assertIn("--no-auto-merge", command)
        self.assertNotIn("--implement-placement", command)
        return command[command.index("--data-level") + 1]

    def policy(self, *, repo=REPO, local_only=True, repo_class="normal", **flag):
        legacy, doc = policy_docs(repo, local_only=local_only, repo_class=repo_class)
        doc["repos"][repo].update(flag or {"no_self_merge": True})
        doc["sha256"] = policy_digest(doc)
        write_json_docs(self.cfg, {"repo-policy.json": doc, "legacy-policy.json": legacy,
                                   "config.json": {"legacy_repo_policy_path": "legacy-policy.json"}})

    def handoff(self, run_dir, journal, *, deps):
        return dict(phase="handoff", status="done", reason="", next_command="", updates={})

    def split(self, goal, repo, checkout, base, plan_dir, risk):
        self.calls.append("split")
        # The real policy step of the split sets the level and the pin of each task.
        plan = {"tasks": [dict(spec) for spec in self.specs]}
        if repo == REPO:
            intake_split._apply_repo_policy(plan, repo)
        return write_plan_specs(plan_dir, plan["tasks"])

    def drive(self, run, specs, journal):
        self.calls.append(("drive", journal["base_sha"]))
        children = []
        for index, spec in enumerate(specs, 1):
            pr, child_run = len(self.pulls) + 7, f"{run}-{index}"
            head, report = f"{pr:040x}", f"{child_run}.json"
            self.pulls[pr] = {"state": "open", "merged": False, "head": {"sha": head}, "html_url": link(pr),
                              "node_id": f"PR_kwDO_{pr}"}
            row = dict(node=f"{child_run}-rev", node_type="review", repo=journal["repo"], attempt=1, fence=1)
            if self.reviewed:
                Ledger(journal["state_dir"]).append_many([
                    dict(row, type="submit", status="submitted"),
                    dict(row, type="receipt", status="completed", exit_code=0, report_path=report),
                    dict(row, type="accept", status="accepted", commit=journal["base_sha"], sha=head)])
            children.append(dict(child_run=child_run, spec=spec, pr=pr, head=head, base_sha=journal["base_sha"],
                                 risk=journal["risk"], task=json.loads(Path(spec).read_text())["id"]))
        return children

    def go(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["go", *argv])
        doc = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(code, {"done": 0, "waiting": 20}.get(doc["status"], 1))
        for stub in self.forbidden.values():
            stub.assert_not_called()
        return doc

    def begin(self, repo=REPO, *argv):
        doc = self.go("Deliver.", "--repo", repo, *argv)
        self.assertEqual(doc["reason"], "awaiting_ship")
        self.run_dir = self.state / "entry" / doc["run"]
        return doc

    def resume(self, phase, status, reason):
        doc = self.go("--resume", self.run_dir.name)
        self.assertEqual((doc["phase"], doc["status"], doc["reason"]), (phase, status, reason))
        return doc

    def journal(self):
        return json.loads((self.run_dir / "journal.json").read_text())

    def merge(self, pr, **fields):
        self.main = "a" * 40
        self.pulls[pr].update(state="closed", merged=True, merge_commit_sha=self.main, **fields)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_independent_tasks_end_at_open_pull_requests(self):
        self.begin()
        del self.pulls[8]["html_url"]
        doc = self.resume("ship", "done", "prs_open")
        self.assertEqual((doc["prs"], doc["next_command"]), ([link(7), link(8)], ""))
        self.assertIn(f"- next_step: {link(7)} {link(8)}\n", (self.run_dir / "report.md").read_text())
        self.assertEqual([child.get("pr_url") for child in self.journal()["children"]], [link(7), None])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_second_wave_waits_for_the_bot_merge(self):
        self.specs = CHAIN
        for local_only in (True, False):
            with self.subTest(local_only=local_only):
                self.policy(local_only=local_only)
                self.calls.clear()
                self.pulls.clear()
                self.main = "1" * 40
                self.begin()
                calls = list(self.calls)
                first = self.resume("ship", "waiting", "awaiting_bot_merge")
                self.assertIn(f"--resume {self.run_dir.name}", first["next_command"])
                self.assertEqual(self.resume("ship", "waiting", "awaiting_bot_merge"), first)
                self.assertEqual(self.calls, calls)
                self.merge(7)
                self.resume("drive", "waiting", "awaiting_ship")
                self.assertEqual(self.calls, [*calls, ("drive", self.main)])
                self.assertEqual(self.journal()["merges"], {"7": self.main})
                self.assertEqual(self.resume("ship", "done", "prs_open")["prs"], [link(7), link(8)])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_merge_of_another_head_starts_no_next_wave(self):
        self.specs = CHAIN
        self.begin()
        calls, head = list(self.calls), self.pulls[7]["head"]
        for moved in ({"sha": "f" * 40}, None):
            with self.subTest(head=moved):
                self.merge(7, head=moved)
                doc = self.resume("ship", "refused", "head_moved")
                self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
                journal = self.journal()
                self.assertEqual((journal["merges"], journal["wave"], self.calls), ({}, 1, calls))
        # A closed, unmerged pull request keeps its reason, also with another head.
        self.pulls[7].update(merged=False, head={"sha": "f" * 40})
        self.resume("ship", "refused", "pr_not_open")
        self.merge(7, head=head)
        self.resume("drive", "waiting", "awaiting_ship")
        self.assertEqual((self.journal()["merges"], self.calls), ({"7": self.main}, [*calls, ("drive", self.main)]))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_later_moved_head_preserves_merges_from_before_resume(self):
        self.policy(local_only=False)
        self.specs = [*TWO, {"id": "c", "depends_on": ["a", "b"]}]
        for first_recorded in (False, True):
            with self.subTest(first_recorded=first_recorded):
                self.pulls.clear()
                self.main = "1" * 40
                self.begin()
                self.merge(7)
                if first_recorded:
                    self.resume("ship", "waiting", "awaiting_bot_merge")
                before = self.journal()["merges"]
                self.assertEqual(before, {"7": self.main} if first_recorded else {})
                calls = list(self.calls)
                self.merge(8, head={"sha": "f" * 40})
                self.resume("ship", "refused", "head_moved")
                journal = self.journal()
                self.assertEqual(journal["merges"], before)
                self.assertEqual((journal["wave"], self.calls), (1, calls))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_every_pull_request_of_the_wave_must_merge(self):
        self.specs = [*TWO, {"id": "c", "depends_on": ["a"]}]
        self.begin()
        calls = list(self.calls)
        self.merge(7)
        self.resume("ship", "waiting", "awaiting_bot_merge")
        self.assertEqual((self.journal()["merges"], self.calls), ({"7": self.main}, calls))
        self.pulls[8]["state"] = "closed"
        self.assertTrue(self.resume("ship", "refused", "pr_not_open")["next_command"])
        self.pulls[8]["merged"] = True
        self.resume("ship", "refused", "missing_merge")
        self.assertEqual(self.calls, calls)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_open_pull_request_needs_recorded_head_and_verdicts(self):
        self.begin()
        self.pulls[7]["head"] = {"sha": "f" * 40}
        self.resume("ship", "refused", "head_moved")
        self.reviewed = False
        self.begin()
        self.resume("ship", "refused", "missing_verdict_file")
        self.reviewed = True
        self.begin(REPO, "--risk", "high")
        self.resume("ship", "refused", "missing_verdict_file")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_notify_failure_keeps_outcome(self):
        self.begin()
        with mock.patch.object(cli._GoDeps, "notify", side_effect=RuntimeError("down")):
            self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pull_refusal_preserves_earlier_merge_and_preferred_link(self):
        self.begin()
        canonical = "https://example.invalid/canonical/pull/7"
        self.merge(7, html_url=canonical)
        self.pulls[7]["merge_commit_sha"] = self.main.upper()
        self.api.side_effect = [self.pulls[7], cli.ship.Refused("pr_unverified")]
        doc = self.resume("ship", "refused", "pr_unverified")
        journal = self.journal()
        self.assertEqual((journal["merges"], journal["children"][0]["pr_url"]), ({"7": self.main}, canonical))
        self.assertEqual(doc["prs"], [canonical, link(8)])
        self.assertIn("- next_step: " + " ".join(doc["prs"]), (self.run_dir / "report.md").read_text())

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_workflow_keeps_preferred_links_before_and_after_merge(self):
        self.specs = [{"id": "a", "allowed_files": ["src/a"]}]
        self.begin(entry.GO_REPOS[0])
        first = "https://example.invalid/canonical/pull/7"
        last = "https://example.invalid/renamed/pull/7"
        self.pulls[7]["html_url"] = first

        def ship_pr(argv):
            self.merge(7, html_url=last)
            return 0, ""

        with mock.patch.multiple(cli._GoDeps, request_signature=mock.Mock(side_effect=[
                {"state": "awaiting_signature"}, {"state": "signed"}]), ship=mock.Mock(side_effect=ship_pr),
                deploy=mock.Mock(return_value="ok")):
            for status, reason, url in (("waiting", "awaiting_signature", first), ("done", "ok", last)):
                self.assertEqual(self.resume("ship", status, reason)["prs"], [url])
                self.assertEqual(self.journal()["children"][0]["pr_url"], url)
                self.assertIn(f"- next_step: {url}\n", (self.run_dir / "report.md").read_text())

    def test_policy_refusals_start_nothing(self):
        for reason, entry_fields in (
                ("bot_repo_flag_missing", {"source": "operator"}), ("bot_repo_flag_false", {"no_self_merge": False}),
                ("bot_repo_flag_not_bool", {"no_self_merge": "true"}), ("repo_policy_missing_entry", {"repo": "org/other"}),
                ("bot_repo_flag_false", {"local_only": False, "no_self_merge": False}),
                ("bot_repo_flag_missing", {"local_only": False, "source": "operator"}),
                ("data_level_phi_no_model", {"repo_class": "phi", "no_self_merge": True}),
                ("repo_policy_unreadable", None), ("repo_policy_digest_invalid", None)):
            with self.subTest(reason=reason):
                self.policy(**(entry_fields or {}))
                path = self.cfg / "repo-policy.json"
                if reason == "repo_policy_unreadable":
                    path.write_text("{")
                elif reason == "repo_policy_digest_invalid":
                    path.write_text(json.dumps(dict(json.loads(path.read_text()), sha256="0" * 64)))
                doc = self.go("Deliver.", "--repo", REPO)
                self.assertEqual((doc["phase"], doc["status"], doc["reason"], doc["prs"]), ("handoff", "refused", reason, []))
                self.assertEqual((list(self.state.iterdir()), self.calls), ([], []))

    def test_any_other_level_is_not_enabled(self):
        for level in ("other", None):
            with self.subTest(level=level), mock.patch("workro.policy.classify_repo_policy",
                                                       return_value=DataLevelDecision(True, level, None, None)):
                self.assertEqual(entry_bot_repo.decide(REPO), (False, "bot_repo_level_not_enabled"))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_resume_refuses_after_the_flag_is_removed(self):
        self.begin()
        calls, before = list(self.calls), self.journal()
        self.policy(source="operator")
        with mock.patch.object(cli._GoDeps, "pull", side_effect=AssertionError("pull")):
            self.resume("ship", "refused", "bot_repo_flag_missing")
        self.assertEqual((self.calls, self.journal()), (calls, before))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_policy_recheck_at_ship_and_before_next_wave(self):
        self.specs = CHAIN
        for between_waves in (False, True):
            module, name = (entry, "_next_wave") if between_waves else (cli.entry_ship, "run")
            original = getattr(module, name)
            for reason, revoke in (
                    ("repo_policy_unreadable", lambda: (self.cfg / "repo-policy.json").write_text("{")),
                    ("bot_repo_flag_missing", lambda: self.policy(source="operator")),
                    ("bot_repo_flag_false", lambda: self.policy(local_only=False, no_self_merge=False)),
                    ("data_level_phi_no_model", lambda: self.policy(repo_class="phi"))):
                with self.subTest(between_waves=between_waves, reason=reason):
                    self.main = "1" * 40
                    self.pulls.clear()
                    self.begin()
                    self.merge(7)
                    calls = list(self.calls)

                    def change_at_boundary(*args, **kwargs):
                        revoke()
                        self.api.reset_mock()
                        return original(*args, **kwargs)

                    with mock.patch.object(module, name, change_at_boundary), mock.patch.object(cli._GoDeps, "base_sha") as base:
                        refused = self.resume("ship", "refused", reason)
                        self.assertIn(f"--resume {self.run_dir.name}", refused["next_command"])
                        self.api.assert_not_called()
                        base.assert_not_called()
                    self.assertEqual((self.calls, self.journal()["wave"]), (calls, 1))
                    self.assertEqual(self.journal()["merges"], {"7": self.main} if between_waves else {})
                    self.policy()
                    self.resume("drive", "waiting", "awaiting_ship")
                    self.assertEqual(self.calls, [*calls, ("drive", self.main)])
                    self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_all_green_including_skipped_end_at_prs_open(self):
        self.set_checks(7, [_green_check("a"), {"__typename": "CheckRun", "name": "b", "status": "COMPLETED", "conclusion": "SKIPPED"}])
        self.set_checks(8, [_green_check()])
        self.begin()
        self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_two_runs_same_name_one_red_refused(self):
        dup = "dup"
        self.set_checks(7, [
            {"__typename": "CheckRun", "name": dup, "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "name": dup, "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        self.set_checks(8, [_green_check()])
        self.begin()
        doc = self.resume("ship", "refused", "checks_failed:dup")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_pending_then_green_waits_and_pauses(self):
        pending = {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS"}
        self.set_checks(7, [[pending], [_green_check()]])
        self.set_checks(8, [_green_check()])
        self.begin()
        self.pauses.clear()
        self.resume("ship", "done", "prs_open")
        self.assertTrue(self.pauses)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_pending_until_limit_reports_checks_timeout(self):
        pending = {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS"}
        self.set_checks(7, [pending])
        self.set_checks(8, [pending])
        self.begin()
        self.clock[0] = 0.0
        self.pauses.clear()
        with mock.patch.object(entry_bot_repo, "CHECK_WAIT_SECONDS", 25), mock.patch.object(entry_bot_repo, "CHECK_POLL_SECONDS", 10):
            doc = self.resume("ship", "waiting", "checks_timeout")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_red_optional_run_and_status_context_refused(self):
        self.set_checks(7, [
            {"__typename": "CheckRun", "name": "optional", "status": "COMPLETED", "conclusion": "FAILURE", "isRequired": False},
            {"__typename": "StatusContext", "context": "ctx", "state": "ERROR"},
        ])
        self.set_checks(8, [_green_check()])
        self.begin()
        doc = self.resume("ship", "refused", "checks_failed:ctx, optional")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        report = (self.run_dir / "report.md").read_text()
        self.assertIn("- state: refused\n", report)
        self.assertNotIn("- state: succeeded\n", report)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_failed_reason_strips_line_breaks_from_names(self):
        self.set_checks(7, [{"__typename": "CheckRun", "name": "bad\ncheck", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.set_checks(8, [_green_check()])
        self.begin()
        self.resume("ship", "refused", "checks_failed:badcheck")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_read_failure_once_then_success(self):
        fails = [True]

        def flaky():
            if fails[0]:
                fails[0] = False
                raise ship.Refused("checks_unverified")
            return [_green_check()]

        self.set_checks(7, flaky)
        self.set_checks(8, [_green_check()])
        self.begin()
        self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_read_always_fails_reports_checks_unverified(self):
        self.check_read_errors[7] = "checks_unverified"
        self.check_read_errors[8] = "checks_unverified"
        self.begin()
        self.clock[0] = 0.0
        with mock.patch.object(entry_bot_repo, "CHECK_WAIT_SECONDS", 5):
            doc = self.resume("ship", "waiting", "checks_unverified")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_empty_then_green_before_sixty_seconds(self):
        self.set_checks(7, [[], [_green_check("late")]])
        self.set_checks(8, [_green_check()])
        self.begin()
        self.clock[0] = 0.0
        self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_empty_for_sixty_seconds_reports_no_checks(self):
        self.set_checks(7, [])
        self.set_checks(8, [])
        self.begin()
        self.clock[0] = 0.0
        self.pauses.clear()
        self.resume("ship", "done", "prs_open: no checks")
        self.assertGreaterEqual(sum(self.pauses), entry_bot_repo.NO_CHECKS_CONFIRM_SECONDS)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_wait_sees_head_moved(self):
        self.begin()
        self.pulls[7]["head"] = {"sha": "f" * 40}
        self.resume("ship", "refused", "head_moved")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_wait_sees_closed_pull_request(self):
        self.begin()
        self.pulls[7].update(state="closed", merged=False)
        self.resume("ship", "refused", "pr_not_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_wait_sees_merge_on_chain_wave(self):
        self.specs = CHAIN
        def merge_on_poll():
            if not self.pulls[7].get("merged"):
                self.merge(7)
            return [_green_check()]

        self.set_checks(7, merge_on_poll)
        self.set_checks(8, [_green_check()])
        self.begin()
        self.resume("ship", "waiting", "awaiting_bot_merge")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_two_open_one_red_refused(self):
        self.set_checks(7, [_green_check()])
        self.set_checks(8, [{"__typename": "CheckRun", "name": "red", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.begin()
        self.resume("ship", "refused", "checks_failed:red")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_chain_first_wave_red_not_awaiting_bot_merge(self):
        self.specs = CHAIN
        self.set_checks(7, [{"__typename": "CheckRun", "name": "red", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.set_checks(8, [_green_check()])
        self.begin()
        doc = self.resume("ship", "refused", "checks_failed:red")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        self.assertNotEqual(doc["reason"], "awaiting_bot_merge")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pr_checks_resume_after_failure_with_green_checks(self):
        self.set_checks(7, [{"__typename": "CheckRun", "name": "red", "status": "COMPLETED", "conclusion": "FAILURE"}])
        self.set_checks(8, [_green_check()])
        self.begin()
        self.resume("ship", "refused", "checks_failed:red")
        self.set_checks(7, [_green_check()])
        self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_only_workflow_specs_get_pinned_verify(self):
        for repo, pinned in ((REPO, []), (entry.GO_REPOS[0], [*entry.PINNED_VERIFY])):
            with self.subTest(repo=repo):
                self.specs = [*TWO, {"id": "c", "depends_on": ["a"]}]
                patch = mock.patch("workro.policy.load_repo_policy_checked", side_effect=AssertionError("policy read"))
                with patch if pinned else contextlib.nullcontext():
                    self.begin(repo)
                    specs = [json.loads(Path(path).read_text()) for path in self.journal()["specs"]]
                self.assertEqual([spec.get("verify") for spec in specs], [[*pinned, "echo a"], pinned or None])
        # A later wave uses the same rule.
        self.begin()
        for pr in (max(self.pulls) - 1, max(self.pulls)):
            self.merge(pr)
        self.resume("drive", "waiting", "awaiting_ship")
        self.assertNotIn("verify", json.loads(Path(self.journal()["wave_specs"][0]).read_text()))


if __name__ == "__main__":
    unittest.main()
