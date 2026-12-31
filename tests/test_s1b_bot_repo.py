"""``workro go`` on a repo whose own bot merges, with stubbed writers and pull requests."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time as real_time
import unittest
from pathlib import Path
from unittest import mock

from tests._helpers_cli_run import policy_docs, write_json_docs
from tests._helpers_s1b_entry import pause_after_drive, write_plan_specs
from workro import cli, entry, entry_bot_repo, entry_ship, entry_sweep, intake_split, ship
from workro.ledger import Ledger
from workro.policy import DataLevelDecision, policy_digest, resolve_config_dir
from workro import host_reservations

REAL_DRIVE = cli._GoDeps.drive
REPO = "org/product"
TWO = [{"id": "a", "verify": ["echo a"]}, {"id": "b"}]
CHAIN = [{"id": "a", "verify": ["echo a"]}, {"id": "b", "depends_on": ["a"]}]


def link(pr):
    return f"https://example.invalid/{REPO}/pull/{pr}"


def check(name="ci", conclusion="SUCCESS", status="COMPLETED", *, database_id=None, workflow=None):
    row = dict(__typename="CheckRun", name=name, status=status, conclusion=conclusion, isRequired=False)
    if database_id is not None:
        row["databaseId"] = database_id
    if workflow is not None:
        row["checkSuite"] = dict(workflowRun=dict(workflow=dict(name=workflow)))
    return row


def job_answer(head, *, id=1, name="macos-build", **overrides):
    doc = {
        "id": id, "run_attempt": 1, "head_sha": head, "status": "completed", "conclusion": "cancelled",
        "created_at": "2026-12-23T23:46:18Z", "started_at": "2026-12-23T23:46:18Z",
        "completed_at": "2026-12-24T00:05:33Z", "name": name, "steps": [], "labels": ["macos-15"],
        "runner_id": 0, "runner_name": "", "runner_group_id": 0, "runner_group_name": "",
    }
    doc.update(overrides)
    return doc


def context(name, state):
    return dict(__typename="StatusContext", context=name, state=state)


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
        self.now, self.pauses, self.checks, self.jobs, self.job_calls = 0, [], {}, {}, []
        self.switch, self.switch_reads = {"enabled": True}, []
        clock = mock.Mock(monotonic=lambda: self.now, sleep=self.pause, time=real_time.time)
        self.api = mock.Mock(side_effect=lambda path, *, reason: self.pulls[int(path.split("/")[1])])
        self.forbidden = {name: mock.Mock(side_effect=AssertionError(name)) for name in ("request_signature", "ship", "deploy")}
        stubs = dict(
            parts_as_runs=False,  # These tests keep the waves of old runs.
            checkout=lambda deps, repo: self.calls.append("checkout") or str(root), _handoff=self.handoff,
            prepare_engine=lambda deps, *a, **kw: ("", False), engine_commit=lambda deps, journal: "",
            base_sha=lambda deps, repo: self.main, base_contains=lambda deps, repo, base, commits: base in commits,
            split=self.split, drive=self.drive, peer_state_dirs=self.make_peer_state_dirs(),
            landing=lambda deps, repo, head: None, **self.forbidden)
        for patch in (mock.patch.multiple(cli._GoDeps, **stubs),
                      mock.patch.object(entry_ship, "SIGNATURE_WAIT_SECONDS", 0),
                      mock.patch.object(entry_ship, "_sleep", side_effect=AssertionError("sleep")),
                      mock.patch.object(entry_bot_repo, "time", clock), mock.patch.object(ship, "time", clock),
                      mock.patch.object(entry_sweep, "spawn", mock.Mock(side_effect=AssertionError("spawn"))),
                      mock.patch.object(cli, "_scan_soon"),
                      mock.patch.dict(ship.accept_decide._validate_pr_url.__kwdefaults__, expected_host="example.invalid"),
                      mock.patch.object(ship, "command", side_effect=self.pull_command),
                      mock.patch.object(ship, "read_command", side_effect=self.check_command),
                      mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.cfg), "WORKRO_STATE_DIR": str(self.state),
                                                   "ORCA_AGENT_SESSION_ID": "", "HOME": str(root / "home")})):
            patch.start()
            self.addCleanup(patch.stop)

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds

    def make_peer_state_dirs(self):
        state = self.state

        def peer_state_dirs(deps, *, timeout=None):
            if not getattr(deps, "sweeping", False):
                return []
            root = deps._state_root or os.environ.get("WORKRO_STATE_DIR", "")
            entry_root = Path(root) / "entry"
            if not entry_root.is_dir():
                return []
            return [str(path / "engine") for path in entry_root.iterdir() if (path / "engine").is_dir()]

        return peer_state_dirs

    def sweep(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["go", "--sweep", "--repo", REPO])
        self.assertEqual(code, 0, err.getvalue())
        return err.getvalue()

    def pull_command(self, argv, reason, **kwargs):
        return json.dumps(self.api("/".join(argv[2].split("/")[-2:]), reason=reason))

    def check_command(self, argv, reason, *, env, data, timeout):
        if argv[2].startswith(f"repos/{REPO}/actions/jobs/"):
            raw_id = argv[2].rsplit("/", 1)[1]
            self.job_calls.append(int(raw_id) if raw_id.isdigit() else raw_id)
            answer = self.jobs[int(raw_id)]
            answer = answer() if callable(answer) else answer
            return answer if isinstance(answer, str) else json.dumps(answer)
        if argv[2] == f"repos/{REPO}/actions/permissions":
            self.assertEqual((reason, data), ("checks_unverified", None))
            self.switch_reads.append(timeout)
            answer = self.switch() if callable(self.switch) else self.switch
            return answer if isinstance(answer, str) else json.dumps(answer)
        self.assertEqual(argv[2], "graphql")
        payload = json.loads(data)
        self.assertIn("databaseId", payload["query"])
        self.assertIn("workflowRun", payload["query"])
        node_id = payload["variables"]["prId"]
        pr = next(pr for pr, info in self.pulls.items() if info["node_id"] == node_id)
        checks = self.checks.get(pr, [check()])
        if callable(checks):
            checks = checks()
        head = self.pulls[pr]["head"]["sha"]
        contexts = dict(nodes=checks, pageInfo=dict(hasNextPage=False))
        commit = dict(oid=head, statusCheckRollup=dict(contexts=contexts))
        return json.dumps(dict(data=dict(node=dict(headRefOid=head, commits=dict(nodes=[dict(commit=commit)])))))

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
            self.pulls[pr] = dict(node_id=f"node-{pr}", state="open", merged=False, head={"sha": head},
                                  base={"ref": "main"}, html_url=link(pr))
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
        row = dict(state="closed", merged=True, merge_commit_sha=self.main, base={"ref": "main"})
        row.update(fields)
        self.pulls[pr].update(row)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_independent_tasks_end_at_open_pull_requests(self):
        self.begin()
        del self.pulls[8]["html_url"]
        doc = self.resume("ship", "done", "prs_open")
        self.assertEqual((doc["prs"], doc["next_command"]), ([link(7), link(8)], ""))
        self.assertIn(f"- next_step: {link(7)} {link(8)}\n", (self.run_dir / "report.md").read_text())
        self.assertEqual([child.get("pr_url") for child in self.journal()["children"]], [link(7), None])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_done_run_says_whether_its_pull_requests_are_merged(self):
        handed_in = "handed in, NOT merged: the bot of this repository must check and merge the open pull requests"
        for merged, text in (((), handed_in), ((7,), handed_in), ((7, 8), "merged, not deployed by this run")):
            with self.subTest(merged=merged):
                self.pulls.clear()
                self.assertNotIn("outcome", self.begin())
                for pr in merged:
                    self.merge(pr)
                doc = self.resume("ship", "done", "prs_open")
                self.assertEqual(doc["outcome"], text)
                first = f"{REPO} {text} (prs_open); next: {link(7)} {link(8)}."
                self.assertEqual((self.run_dir / "report.md").read_text().splitlines()[0], first)
                # A repeated letter has the same text.
                record = self.run_dir / "notify.json"
                record.write_text(json.dumps(dict(json.loads(record.read_text()), outcome="failed")))
                (self.run_dir / "report.md").unlink()
                with mock.patch.dict(os.environ, ORCA_AGENT_SESSION_ID="other-1"):
                    self.assertEqual(self.resume("ship", "done", "prs_open"), doc)
                self.assertEqual((self.run_dir / "report.md").read_text().splitlines()[0], first)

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
    def test_green_checks_and_duplicate_name_with_one_failure(self):
        self.begin()
        self.checks[7] = [check(), check("skipped", "SKIPPED"), check("neutral", "NEUTRAL"), context("ci", "SUCCESS")]
        self.checks[7].append(check("ci", "FAILURE"))
        doc = self.resume("ship", "refused", "checks_failed:ci")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        self.assertEqual(self.pauses, [])
        self.checks[7].pop()
        self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_pending_checks_share_deadline_and_can_turn_green(self):
        self.begin()
        self.checks.update({7: [context("ci", "PENDING")], 8: [context("ci", "EXPECTED")]})
        doc = self.resume("ship", "waiting", "checks_timeout")
        self.assertEqual(self.now, 3600)
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        self.checks.clear()
        self.checks[7] = lambda: [check(status="IN_PROGRESS")] if self.now == 3600 else [check()]
        self.resume("ship", "done", "prs_open")
        self.assertEqual((self.now, self.pauses[-1]), (3630, 30))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_optional_failures_refuse_first_wave_of_chain(self):
        self.specs = [*TWO, {"id": "c", "depends_on": ["a", "b"]}]
        self.begin()
        self.checks[8] = [check("op\n\x7f\x85\u2028\u2029tional", "FAILURE"), context("ctx", "ERROR")]
        doc = self.resume("ship", "refused", "checks_failed:ctx, optional")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        report = (self.run_dir / "report.md").read_text()
        self.assertIn("- state: refused\n", report)
        self.assertNotIn("- state: succeeded\n", report)
        self.checks[7] = [context("ctx", "FAILURE"), check("z" * 300, "FAILURE")]
        self.resume("ship", "refused", ("checks_failed:ctx, optional, " + "z" * 300)[:300])
        self.checks.clear()
        self.resume("ship", "waiting", "awaiting_bot_merge")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_unreadable_checks_retry_with_a_green_sibling(self):
        self.begin()

        def missing():
            raise ship.ReadFailed("checks_unverified", "network")

        self.checks[7] = missing
        doc = self.resume("ship", "waiting", "checks_unverified")
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        self.assertEqual(self.now, 3600)
        self.checks[7] = lambda: missing() if self.now == 3600 else [check()]
        self.resume("ship", "done", "prs_open")
        self.assertEqual((self.now, self.pauses[-1]), (3610, 10))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_lost_pull_read_during_poll(self):
        self.begin()
        get_pull = self.api.side_effect

        def pull(path, *, reason):
            if path == "pulls/7" and self.now == 30:
                raise ship.Refused("pr_unverified")
            return get_pull(path, reason=reason)

        self.api.side_effect = pull
        self.checks[7] = lambda: [check(status="QUEUED")] if self.now < 90 else [check()]
        self.resume("ship", "done", "prs_open")
        self.assertEqual(self.pauses, [30] * 3)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_empty_checks_need_confirmation(self):
        self.begin()
        self.checks[7] = lambda: [] if not self.now else [check("late", "FAILURE")]
        self.resume("ship", "refused", "checks_failed:late")
        self.assertEqual(self.now, 30)
        self.checks[7] = []
        self.resume("ship", "done", "prs_open")
        self.assertEqual(self.now, 90)
        self.pulls.clear()
        self.begin()
        self.checks[8] = []
        self.resume("ship", "done", "prs_open: no checks")
        self.assertEqual(self.now, 150)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_actions_off_ends_the_wait_for_empty_checks(self):
        self.begin()
        self.checks, self.switch = {7: [], 8: []}, {"enabled": False}
        self.resume("ship", "done", "prs_open: no checks")
        self.assertEqual((self.pauses, self.switch_reads), ([], [30]))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_any_other_actions_answer_keeps_the_wait(self):
        def failure(kind):
            return lambda: (_ for _ in ()).throw(ship.ReadFailed("checks_unverified", kind))

        self.checks = {7: [], 8: []}
        for label, answer in (("true", {"enabled": True}), ("null", {"enabled": None}), ("zero", {"enabled": 0}),
                              ("text", {"enabled": "false"}), ("missing", {}), ("list", []), ("not_json", "{bad"),
                              ("network", failure("network")), ("not_found", failure("not_found"))):
            with self.subTest(case=label):
                self.now, self.switch = 0, answer
                for record in (self.pauses, self.switch_reads, self.pulls):
                    record.clear()
                self.begin()
                self.resume("ship", "done", "prs_open: no checks")
                self.assertEqual((self.pauses, self.switch_reads), ([30, 30], [30]))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_actions_off_still_waits_beside_a_reporter_or_an_unread_list(self):
        self.switch = {"enabled": False}
        failed = [context("bot", "FAILURE")]
        for label, checks in (
                ("reporter", {7: [context("bot", "SUCCESS")], 8: lambda: failed if self.now else []}),
                ("unread", {7: [], 8: lambda: failed if self.now else [{}]})):
            with self.subTest(case=label):
                self.now = 0
                self.pauses.clear()
                self.pulls.clear()
                self.begin()
                self.checks = checks
                self.resume("ship", "refused", "checks_failed:bot")
                self.assertEqual((self.pauses, self.switch_reads), ([30], []))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_head_moves_or_closes_while_pending(self):
        for state, reason in (("open", "head_moved"), ("closed", "pr_not_open")):
            with self.subTest(state=state):
                self.now = 0
                self.pulls.clear()
                self.begin()

                def move():
                    if self.now:
                        self.pulls[7].update(state=state, head={"sha": "f" * 40})
                    return [check(status="QUEUED")]

                self.checks[7] = move
                self.resume("ship", "refused", reason)
                self.assertEqual(self.now, 30)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_merge_during_wait_records_commit_and_counts_only_open_checks(self):
        self.begin()

        def merging():
            if self.now:
                self.merge(7)
            return [check(status="QUEUED")]

        self.checks.update({7: merging, 8: []})
        self.resume("ship", "done", "prs_open: no checks")
        self.assertEqual((self.now, self.journal()["merges"]), (60, {"7": self.main}))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_cancelled_without_machine_waits_for_queued_then_green(self):
        self.begin()
        cancelled = check("macos-build", "CANCELLED", database_id=1, workflow="ci")
        self.jobs[1] = job_answer(self.pulls[7]["head"]["sha"])
        self.checks[7] = lambda: [cancelled, check("macos-build", None if self.now < 60 else "SUCCESS",
                                                   "QUEUED" if self.now < 60 else "COMPLETED", database_id=2, workflow="ci")]
        self.resume("ship", "done", "prs_open")
        self.assertEqual((self.now, self.job_calls), (60, [1]))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_cancelled_without_machine_stops_waiting_and_resumes_green(self):
        self.begin()
        cancelled = check("macos-build", "CANCELLED", database_id=1, workflow="ci")
        self.jobs[1] = job_answer(self.pulls[7]["head"]["sha"], runner_id=None, runner_name=None)
        # Same name from another workflow does not replace the missing check.
        self.checks[7] = [cancelled, check("macos-build", "SUCCESS", database_id=2, workflow="other")]
        doc = self.resume("ship", "waiting", "checks_no_machine:macos-build")
        self.assertEqual(self.now, 3600)
        self.assertIn(f"--resume {self.run_dir.name}", doc["next_command"])
        self.checks[7] = [check("macos-build", "CANCELLED", database_id=1), check("macos-build", "SUCCESS", database_id=2)]
        self.resume("ship", "waiting", "checks_no_machine:macos-build")
        self.checks[7] = [cancelled]
        self.checks[8] = [context("ci", "PENDING")]
        self.resume("ship", "waiting", "checks_timeout")
        self.checks[8] = lambda: (_ for _ in ()).throw(ship.ReadFailed("checks_unverified", "network"))
        self.resume("ship", "waiting", "checks_unverified")
        long_name = "z\n" + "z" * 300
        self.jobs[3] = job_answer(self.pulls[8]["head"]["sha"], id=3, name=long_name)
        self.checks[8] = [check(long_name, "CANCELLED", database_id=3, workflow="ci")]
        self.resume("ship", "waiting", ("checks_no_machine:macos-build, " + "z" * 301)[:300])
        self.checks.update({7: [cancelled, check("macos-build", "SUCCESS", database_id=4, workflow="ci")], 8: [check()]})
        self.resume("ship", "done", "prs_open")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_skipped_or_neutral_does_not_replace_no_machine_check(self):
        self.begin()
        cancelled = check("macos-build", "CANCELLED", database_id=1, workflow="ci")
        self.jobs[1] = job_answer(self.pulls[7]["head"]["sha"])
        for conclusion in ("SKIPPED", "NEUTRAL"):
            with self.subTest(conclusion=conclusion):
                self.checks[7] = [cancelled, check("macos-build", conclusion, database_id=2, workflow="ci")]
                self.resume("ship", "waiting", "checks_no_machine:macos-build")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_cancelled_with_machine_or_bad_job_answer_refuses(self):
        self.begin()
        head = self.pulls[7]["head"]["sha"]
        for bad_check in (check("macos-build", "CANCELLED", database_id=None, workflow="ci"),
                          check("macos-build", "CANCELLED", database_id=0, workflow="ci"),
                          check("macos-build", "CANCELLED", database_id=True, workflow="ci"),
                          check("macos-build", "FAILURE", database_id=1, workflow="ci")):
            self.job_calls.clear()
            self.checks[7] = [bad_check]
            self.resume("ship", "refused", "checks_failed:macos-build")
            self.assertEqual(self.job_calls, [])
        self.checks[7] = [check("macos-build", "CANCELLED", database_id=1, workflow="ci")]
        cases = [("runner_id", job_answer(head, runner_id=7)), ("runner_id_bool", job_answer(head, runner_id=False)),
                 ("runner_name", job_answer(head, runner_name="runner-1")),
                 ("steps", job_answer(head, steps=[{"name": "Set up job"}])),
                 ("other_head", job_answer("f" * 40)), ("other_name", job_answer(head, name="other-build")),
                 ("other_id", job_answer(head, id=99)), ("id_bool", job_answer(head, id=True)),
                 ("status", job_answer(head, status="in_progress")), ("conclusion", job_answer(head, conclusion="failure")),
                 ("non_dict", []), ("unreadable", "{bad"),
                 ("not_found", lambda: (_ for _ in ()).throw(ship.ReadFailed("checks_unverified", "not_found")))]
        for field in ("id", "head_sha", "name", "status", "conclusion", "steps", "runner_id", "runner_name"):
            cases.append((f"missing_{field}", {k: v for k, v in job_answer(head).items() if k != field}))
        for label, answer in cases:
            with self.subTest(case=label):
                self.jobs[1] = answer
                self.resume("ship", "refused", "checks_failed:macos-build")

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_cancelled_without_machine_and_red_same_name_refuses(self):
        self.begin()
        self.jobs[1] = job_answer(self.pulls[7]["head"]["sha"])
        self.checks[7] = [check("macos-build", "CANCELLED", database_id=1, workflow="ci"),
                          check("macos-build", "FAILURE", database_id=2, workflow="ci")]
        self.resume("ship", "refused", "checks_failed:macos-build")
        self.assertEqual((self.pauses, self.job_calls), ([], [1]))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_proven_no_machine_job_is_asked_once_across_polls(self):
        self.begin()
        cancelled = check("macos-build", "CANCELLED", database_id=1, workflow="ci")
        self.jobs[1] = job_answer(self.pulls[7]["head"]["sha"])
        polls = 0

        def checks():
            nonlocal polls
            polls += 1
            return [cancelled] if polls < 3 else [cancelled, check("macos-build", "SUCCESS", database_id=2, workflow="ci")]

        self.checks[7] = checks
        self.resume("ship", "done", "prs_open")
        self.assertEqual((polls, self.pauses, self.job_calls), (3, [30, 30], [1]))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_records_bot_merges_and_rechecks_without_reads(self):
        handed_in = "handed in, NOT merged: the bot of this repository must check and merge the open pull requests"
        merged_line = f"{REPO} merged, not deployed by this run (prs_open); next: {link(7)} {link(8)}."
        self.begin()
        doc = self.resume("ship", "done", "prs_open")
        self.assertEqual(doc["outcome"], handed_in)
        before_notify = (self.run_dir / "notify.json").read_text(encoding="utf-8")
        self.merge(7)
        self.merge(8)
        pulls_before = len(self.api.call_args_list)
        self.sweep()
        pulls_after = len(self.api.call_args_list)
        self.assertEqual(pulls_after - pulls_before, 2)
        journal = self.journal()
        self.assertEqual(journal["merges"], {"7": self.main, "8": self.main})
        self.assertEqual((self.run_dir / "report.md").read_text(encoding="utf-8").splitlines()[0], merged_line)
        self.assertEqual((self.run_dir / "notify.json").read_text(encoding="utf-8"), before_notify)
        entry_sweep.spawn.assert_not_called()
        journal_bytes = (self.run_dir / "journal.json").read_bytes()
        report_bytes = (self.run_dir / "report.md").read_bytes()
        self.api.reset_mock()
        self.sweep()
        self.api.assert_not_called()
        self.assertEqual((self.run_dir / "journal.json").read_bytes(), journal_bytes)
        self.assertEqual((self.run_dir / "report.md").read_bytes(), report_bytes)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_keeps_merge_time_in_child_rows_and_age_of_journal(self):
        self.begin()
        self.resume("ship", "done", "prs_open")
        path, before = self.run_dir / "journal.json", self.journal()
        old = real_time.time() - 3600
        os.utime(path, (old, old))
        age = path.stat().st_mtime_ns
        self.merge(7, merged_at="2026-01-02T03:04:05Z")
        self.merge(8)  # This answer has no merged_at.
        reads = self.api.call_count
        self.sweep()
        self.assertEqual(self.api.call_count - reads, 2)
        after = self.journal()
        first, second = before["children"]
        self.assertEqual(after["children"], [dict(first, merged_at="2026-01-02T03:04:05Z"), second])
        self.assertEqual(after["merges"], {"7": self.main, "8": self.main})
        self.assertEqual(set(after), set(before))
        self.assertEqual(path.stat().st_mtime_ns, age)

    def test_pull_child_keeps_only_the_time_of_a_merge(self):
        text = "2026-01-02T03:04:05Z"
        for info, kept in ((dict(merged=True, merged_at=text), {"merged_at": text}), (dict(merged=True), {}),
                           (dict(merged=True, merged_at=None), {}), (dict(merged=False, merged_at=None), {}),
                           (dict(merged=False, merged_at=text), {})):
            with self.subTest(info=info):
                child = dict(pr=7)
                entry_bot_repo.pull_child(REPO, child, mock.Mock(pull=mock.Mock(return_value=info)))
                self.assertEqual(child, dict(pr=7, **kept))

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_keeps_journal_when_landing_is_incomplete_or_unreadable(self):
        self.begin()
        self.resume("ship", "done", "prs_open")
        journal_path, report_path = self.run_dir / "journal.json", self.run_dir / "report.md"
        before_journal, before_report = journal_path.read_bytes(), report_path.read_bytes()
        head8 = self.journal()["children"][1]["head"]

        def sweep_unchanged():
            self.sweep()
            self.assertEqual(journal_path.read_bytes(), before_journal)
            self.assertEqual(report_path.read_bytes(), before_report)

        self.merge(7)
        sweep_unchanged()
        self.pulls[8].update(state="closed", merged=False)
        sweep_unchanged()
        self.pulls[8].update(state="closed", merged=True, merge_commit_sha=self.main, head={"sha": "f" * 40},
                              base={"ref": "main"})
        sweep_unchanged()
        self.pulls[8].update(head={"sha": head8}, base={"ref": "dev"})
        sweep_unchanged()
        self.merge(7)
        self.merge(8)
        get_pull = self.api.side_effect

        def fail_first(path, *, reason):
            if path == "pulls/7":
                raise ship.Refused("pr_unverified")
            return get_pull(path, reason=reason)

        self.api.side_effect = fail_first
        sweep_unchanged()
        self.api.side_effect = get_pull

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_updates_split_order_when_parts_record_merges(self):
        handed_in = "handed in, NOT merged: the bot of this repository must check and merge the open pull requests"
        order = self.state / "entry" / "order-1"
        engine = order / "engine"
        engine.mkdir(parents=True)
        part_a = self.state / "entry" / "part-a"
        part_b = self.state / "entry" / "part-b"
        for folder in (part_a, part_b):
            (folder / "engine").mkdir(parents=True)

        def part_journal(run, pr, head):
            return dict(
                repo=REPO, phase="ship", status="done", reason="prs_open", next_command="", run=run,
                state_dir=str((self.state / "entry" / run / "engine")), children=[dict(pr=pr, head=head, risk="normal")],
                merges={str(pr): self.main}, auto_resume=True, deferred=False, parts={}, parts_told={},
            )

        for run, pr, head in (("part-a", 7, "7" * 40), ("part-b", 8, "8" * 40)):
            path = self.state / "entry" / run / "journal.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            entry._write_json(path, part_journal(run, pr, head))

        order_doc = dict(
            repo=REPO, phase="ship", status="done", reason="parts_done", next_command="", run="order-1",
            state_dir=str(engine), parts={"a": "part-a", "b": "part-b"}, children=[],
            parts_told={
                "a": dict(phase="ship", status="done", reason="prs_open", note="pull request not read"),
                "b": dict(phase="ship", status="done", reason="prs_open", note="pull request not read"),
            },
            auto_resume=True, deferred=False, merges={},
        )
        entry._write_json(order / "journal.json", order_doc)
        host_reservations.register_state_dir(engine, config_dir=resolve_config_dir())
        self.assertEqual(entry.outcome(order_doc, order_doc), handed_in)
        merged_line = f"{REPO} merged, not deployed by this run (parts_done); next:"
        self.sweep()
        journal = json.loads((order / "journal.json").read_text())
        for name in ("a", "b"):
            self.assertEqual(journal["parts_told"][name]["note"], "landed")
        self.assertEqual(entry.outcome(journal, journal), "merged, not deployed by this run")
        self.assertTrue((order / "report.md").read_text().splitlines()[0].startswith(merged_line))
        self.api.assert_not_called()

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_records_merges_past_a_corrupt_journal(self):
        self.begin()
        self.resume("ship", "done", "prs_open")
        self.merge(7)
        self.merge(8)
        old = real_time.time() - 3600
        os.utime(self.run_dir / "journal.json", (old, old))
        broken = self.run_dir.parent / "other-run"
        broken.mkdir()
        (broken / "journal.json").write_text("{", encoding="utf-8")
        reads = self.api.call_count
        self.sweep()
        self.assertEqual(self.api.call_count - reads, 2)
        self.assertEqual(self.journal()["merges"], {"7": self.main, "8": self.main})
        self.assertIn(" merged, not deployed", (self.run_dir / "report.md").read_text(encoding="utf-8").splitlines()[0])

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_ends_recording_at_the_first_failed_read(self):
        self.begin()
        self.resume("ship", "done", "prs_open")
        older = self.run_dir.parent / "older-run"
        older.mkdir()
        entry._write_json(older / "journal.json", self.journal())
        old = real_time.time() - 3600
        os.utime(older / "journal.json", (old, old))
        self.api.reset_mock()
        self.api.side_effect = ship.Refused("pr_unverified")
        self.sweep()
        self.assertEqual(self.api.call_count, 1)

    def test_corrupt_part_journal_does_not_hold_up_other_parts(self):
        root = self.state / "entry"
        done = dict(phase="ship", status="done", reason="prs_open", children=[dict(pr=7)], merges={"7": self.main})
        for run in ("part-a", "part-b"):
            (root / run).mkdir(parents=True)
        (root / "part-a" / "journal.json").write_text("{", encoding="utf-8")
        entry._write_json(root / "part-b" / "journal.json", done)
        order = dict(state_dir=str(root / "order-1" / "engine"), parts={"a": "part-a", "b": "part-b"}, parts_told={})
        updates = entry_bot_repo._record_merges_updates(order, mock.Mock(side_effect=AssertionError("read")))
        self.assertEqual(updates, {"parts_told": {
            "b": dict(phase="ship", status="done", reason="prs_open", note="landed")}})

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_recorded_merge_does_not_send_an_expired_failed_letter(self):
        self.begin()
        self.resume("ship", "done", "prs_open")
        self.merge(7)
        self.merge(8)
        journal_path, notify_path = self.run_dir / "journal.json", self.run_dir / "notify.json"
        record = json.loads(notify_path.read_text(encoding="utf-8")) if notify_path.exists() else {}
        entry._write_json(notify_path, dict(record, outcome="failed"))
        self.assertTrue(entry_sweep._notify_failed(self.run_dir))
        old = real_time.time() - 3 * 24 * 3600
        for path in (journal_path, notify_path):
            os.utime(path, (old, old))
        with mock.patch.object(entry, "_send") as send:
            self.sweep()
            self.assertEqual(self.journal()["merges"], {"7": self.main, "8": self.main})
            self.sweep()
            send.assert_not_called()
        self.assertAlmostEqual(journal_path.stat().st_mtime, old, delta=1)

    @mock.patch.object(entry, "_drive", pause_after_drive)
    def test_sweep_skips_stale_stopped_and_locked_bot_runs(self):
        self.begin()
        self.resume("ship", "done", "prs_open")
        self.merge(7)
        self.merge(8)
        journal_path = self.run_dir / "journal.json"
        fresh = journal_path.read_bytes()
        import time as time_mod
        old = time_mod.time() - entry_bot_repo._MERGE_SCAN_AGE - 1
        os.utime(journal_path, (old, old))
        self.sweep()
        self.assertEqual(journal_path.read_bytes(), fresh)
        os.utime(journal_path, (time_mod.time(), time_mod.time()))
        (self.run_dir / "stop").touch()
        self.sweep()
        self.assertEqual(journal_path.read_bytes(), fresh)
        (self.run_dir / "stop").unlink()
        with cli._GoRunLock(self.run_dir, create=True):
            self.sweep()
            self.assertEqual(journal_path.read_bytes(), fresh)
        self.sweep()
        self.assertNotEqual(journal_path.read_bytes(), fresh)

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
