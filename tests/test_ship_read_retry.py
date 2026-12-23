"""A failed read of the ship step is repeated. A wrong value and every write are not."""
from __future__ import annotations

from collections import Counter
import copy
import json
import subprocess
import types
import unittest
from unittest.mock import patch

from tests import test_s9_ship_main_moved, test_ship
from tests.test_ship import CHANGE, HEAD, OTHER, REPO, RUN
from workro import ship

SECRET = "synthetic-answer-text"
GONE = object()
REASONS = {
    "main": "api_failed", "user": "merger_missing", "queued": "queued_head_not_open", "pull": "pr_unverified",
    "files": "changed_files_incomplete", "recheck": "changed_files_incomplete", "statuses": "statuses_unverified",
    "fetch": "git_fetch_failed", "run": "run_binding_mismatch", "attempt": "run_binding_mismatch",
    "download": "gate_record_missing", "pr_checks": "checks_unverified", "check_page": "checks_unverified",
    "next_page": "checks_unverified", "comments": "comment_unconfirmed", "merged_pull": "pr_unverified",
    "squash": "api_failed",
}
PR, NODE = "data.repository.pullRequest", "data.node"
COMMIT = f"{NODE}.commits.nodes.0.commit"
CONTEXTS = f"{COMMIT}.statusCheckRollup.contexts"
# Read, field, a wrong value and its reason, the reason when the field stays empty.
FIELDS = [
    ("main", "ref", "refs/heads/other", "invalid_main", "invalid_main"),
    ("main", "object.type", "tag", "invalid_main", "invalid_main"),
    ("main", "object.sha", "short", "invalid_main", "invalid_main"),
    ("user", "login", "stranger", "merger_untrusted", "merger_missing"),
    ("user", "type", "Bot", "merger_untrusted", "merger_missing"),
    *(("run", name, wrong, "run_binding_mismatch", "run_binding_mismatch") for name, wrong in (
        ("id", RUN + 1), ("head_sha", OTHER), ("head_branch", "other"), ("event", "push"), ("path", "other.yml"),
        ("repository.full_name", "example/other"), ("head_repository.full_name", "example/other"), ("run_attempt", 2))),
    ("run", "status", "unknown", "gate_failed", "run_binding_mismatch"),
    ("run", "conclusion", "failure", "gate_failed", "run_binding_mismatch"),
    *((read, name, wrong, reason if read == "pull" else "queued_head_not_open" if reason != "pr_mismatch" else reason,
       REASONS[read]) for read in ("pull", "queued") for name, wrong, reason in (
        ("number", 9, "pr_mismatch"), ("base.ref", "other", "pr_mismatch"),
        ("base.repo.full_name", "example/other", "pr_mismatch"), ("state", "closed", "pr_not_open"),
        ("merged", True, "pr_not_open"), ("head.sha", OTHER, "pr_head_mismatch"))),
    ("pull", "changed_files", 9, "changed_files_incomplete", "pr_unverified"),
    ("queued", "base.sha", "short", "changed_files_incomplete", "queued_head_not_open"),
    ("recheck", "state", "closed", "changed_files_incomplete", "changed_files_incomplete"),
    ("recheck", "head.sha", OTHER, "changed_files_incomplete", "changed_files_incomplete"),
    ("files", "0.filename", "../x", "changed_files_incomplete", "changed_files_incomplete"),
    ("files", "0.status", "odd", "changed_files_incomplete", "changed_files_incomplete"),
    ("statuses", "0.state", "failure", "review_not_success", "review_not_success"),
    ("statuses", "0.creator.login", "stranger", "signature_untrusted", "signature_untrusted"),
    ("statuses", "0.creator.type", "Bot", "signature_untrusted", "signature_untrusted"),
    ("statuses", "0.context", "ci/other", "review_not_success", "review_not_success"),
    ("pr_checks", f"{PR}.headRefOid", OTHER, "pr_head_mismatch", "checks_unverified"),
    ("pr_checks", f"{PR}.isInMergeQueue", True, "automatic_merge_enabled", "checks_unverified"),
    ("pr_checks", f"{PR}.isMergeQueueEnabled", True, "automatic_merge_enabled", "checks_unverified"),
    ("check_page", f"{NODE}.headRefOid", OTHER, "pr_head_mismatch", "checks_unverified"),
    ("check_page", f"{COMMIT}.oid", OTHER, "pr_head_mismatch", "checks_unverified"),
    ("check_page", f"{CONTEXTS}.pageInfo.hasNextPage", "yes", "checks_incomplete", "checks_unverified"),
    ("check_page", f"{CONTEXTS}.pageInfo.endCursor", 5, "checks_incomplete", "checks_unverified"),
    *(("check_page", f"{CONTEXTS}.nodes.0.{name}", wrong, reason, "checks_unverified") for name, wrong, reason in (
        ("__typename", "Other", "checks_unverified"), ("isRequired", "yes", "checks_unverified"),
        ("conclusion", "FAILURE", "required_check_failed"), ("name", "ubuntu;", "invalid_job_name"),
        ("startedAt", "never", "invalid_job_duration"), ("completedAt", "never", "invalid_job_duration"))),
    ("merged_pull", "state", "open", "merge_unverified", "pr_unverified"),
    ("merged_pull", "merge_commit_sha", "short", "merge_unverified", "merge_unverified"),
    ("squash", "sha", OTHER, "merge_unverified", "api_failed"),
    ("squash", "parents", [{"sha": OTHER}] * 2, "merge_parent_mismatch", "api_failed"),
    ("squash", "parents.0.sha", OTHER, "merge_parent_mismatch", "api_failed"),
    ("squash", "tree.sha", OTHER, "merge_tree_mismatch", "api_failed"),
]


def answer(stdout=b"", stderr="", code=1):
    return lambda real: subprocess.CompletedProcess([], code, stdout, f"{stderr} {SECRET}".encode())


def raises(error):
    def fault(real):
        raise error
    return fault


def errors(message, **extra):
    return answer(json.dumps({"data": None, "errors": [dict(message=message, **extra)]}).encode(), f"gh: {message}")


def changed(path, value):
    def fault(real):
        result = real()
        doc = copy.deepcopy(json.loads(result.stdout))
        *parents, last = path.split(".")
        target = doc
        for key in parents:
            target = target[int(key) if isinstance(target, list) else key]
        if value is GONE:
            del target[last]
        else:
            target[last] = value
        result.stdout = json.dumps(doc).encode()
        return result
    return fault


ERROR = answer(stderr="gh: Server Error (HTTP 502)")
REFUSED = answer(stderr="gh: Bad credentials (HTTP 401)")
MISSING = answer(stderr="gh: Not Found (HTTP 404)")


class Clock:
    """Replace the clock and the pause of ship."""

    def __init__(self):
        self.now, self.pauses = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


class ShipReadRetry(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self, *, full=True, cli=None):
        """A run with a queued head, path tiers and two pages of checks uses all reads of a first run."""
        self.cli = cli or test_ship.ShipTest()
        if cli is None:
            self.addCleanup(self.cli.doCleanups)
            self.cli.setUp()
        self.full = full
        if full:
            self.cli.gate_tree = test_ship.BATCH
            path = self.cli.deploy_root / "state/deploy-main/high-tier-paths"
            path.write_text("src/tier\n", encoding="utf-8")
            path.chmod(0o600)
            for pr in (6, 7):
                self.cli.pr_files[pr] = [{"filename": CHANGE, "status": "modified"}]
            gh = self.cli.gh

            def paged(args, payload):
                data = json.loads(payload) if payload else {}
                if args[1] != "graphql" or "prId" not in data["variables"]:
                    return gh(args, payload)
                cursor, data["variables"]["after"] = data["variables"]["after"], None
                doc = copy.deepcopy(gh(args, json.dumps(data)))
                contexts = doc["data"]["node"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
                contexts["nodes"] = contexts["nodes"][1:] if cursor else contexts["nodes"][:1]
                contexts["pageInfo"] = {"hasNextPage": not cursor, "endCursor": None if cursor else "next"}
                return doc

            self.cli.gh = paged
        self.fake_run = self.cli.fake_run
        self.cli.fake_run = self.run_process
        self.reads, self.fault = [], None

    def name(self, argv, payload):
        cmd, *args = map(str, argv)
        if cmd == "git":
            return "fetch" if "fetch" in args else None
        if cmd != "gh":
            return None
        if args[:2] == ["run", "download"]:
            return "download"
        if args[1] == "graphql":
            variables = json.loads(payload)["variables"]
            return "pr_checks" if "pr" in variables else "next_page" if variables["after"] else "check_page"
        if payload:
            return None
        if args[1] == "user":
            return "user"
        endpoint = args[1][len(f"repos/{REPO}/"):]
        if endpoint.startswith("pulls/") and "/files" not in endpoint:
            if self.reads and self.reads[-1] in ("files", "recheck"):
                return "recheck"
            return "queued" if endpoint == "pulls/6" else "merged_pull" if self.cli.merged else "pull"
        return next(name for part, name in (
            ("git/ref/", "main"), ("/files", "files"), ("/statuses", "statuses"), ("/attempts/", "attempt"),
            ("actions/runs/", "run"), ("/comments", "comments"), ("git/commits/", "squash")) if part in endpoint)

    def run_process(self, argv, **kwargs):
        def real():
            return self.fake_run(argv, **kwargs)

        name = self.name(argv, kwargs.get("input"))
        if name is None:
            return real()
        index = len(self.reads)
        self.reads.append(name)
        if self.fault and self.fault[0] == name and index >= self.fault[1] and self.fault[2]:
            return self.fault[2].pop(0)(real)
        return real()

    def ship(self, name=None, faults=(), *, first=0, timeout=1000, interval=7):
        """Invoke ship. The faults answer the first reads with this name from the given position on."""
        self.reads, self.clock = [], Clock()
        self.fault = name and (name, first, [fault or (lambda real: real()) for fault in faults])
        parse_args = ship.parse_args

        def parsed(argv):
            args = parse_args(argv)
            args.timeout, args.poll_interval = timeout, interval
            return args

        with patch.object(ship, "parse_args", parsed), patch.object(ship, "time", self.clock):
            result = self.cli.invoke(queue=self.full)
        self.assertNotIn(SECRET, result.stderr)
        if name:
            self.assertEqual(self.fault[2], [], "each fault must be used")
        return result

    def sent(self):
        return len(self.cli.dispatches), len(self.cli.merges), len(self.cli.comments)

    def assert_merged(self, result, pauses=1):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.clock.pauses, [7] * pauses)
        self.assertEqual(self.sent(), (1, 1, 1))

    def assert_stopped(self, result, reason, kind="", pauses=0):
        self.assertEqual(result.returncode, 1, result.stdout)
        words = result.stderr.splitlines()[-1].removeprefix("workro-ship: ")
        self.assertEqual(words.split()[0], reason)
        self.assertTrue(words.endswith(kind), words)
        self.assertEqual(self.clock.pauses, [7] * pauses)
        if self.cli.statuses:
            self.assertEqual(self.cli.statuses[-1]["description"], reason)

    def first_run_reads(self):
        self.start()
        self.assert_merged(self.ship(), pauses=0)
        self.assertEqual(set(self.reads), set(REASONS) - {"attempt", "comments"})
        return self.reads

    def test_a_every_read_of_a_run_survives_one_failure(self):
        for index, name in enumerate(self.first_run_reads()):
            with self.subTest(index=index, read=name):
                self.start()
                self.assert_merged(self.ship(name, [ERROR], first=index))

    def test_b_g_five_failures_stop_and_a_resume_merges_once(self):
        for index, name in enumerate(self.first_run_reads()):
            with self.subTest(index=index, read=name):
                self.start()
                result = self.ship(name, [ERROR] * 5, first=index)
                self.assert_stopped(result, REASONS[name], "server_error", pauses=4)
                self.assertLessEqual(max(self.sent()), 1)
                self.assert_merged(self.ship(), pauses=0)

    def test_a_b_comments_after_an_unclear_answer(self):
        for faults, pauses in (([ERROR], 1), ([ERROR] * 5, 4), ([changed("0.body", None)], 1)):
            with self.subTest(pauses=pauses):
                self.start(full=False)
                self.cli.interrupt_at("comment")
                result = self.ship("comments", faults)
                if pauses == 4:
                    self.assert_stopped(result, "comment_unconfirmed", "server_error", pauses)
                    result, pauses = self.ship(), 0
                self.assert_merged(result, pauses)

    def test_a_b_first_attempt_of_a_rerun_gate(self):
        for faults, pauses in (([ERROR], 1), ([ERROR] * 5, 4), ([MISSING], 0)):
            with self.subTest(pauses=pauses):
                moved = test_s9_ship_main_moved.ShipMainMoved()
                self.addCleanup(moved.doCleanups)
                moved.setUp()
                moved.legacy_gate_failure("failure")
                moved.rerun_gate()
                self.start(full=False, cli=moved.cli)
                result = self.ship("attempt", faults)
                if pauses == 1:
                    self.assertEqual((result.returncode, self.clock.pauses), (0, [7]), result.stderr)
                    self.assertEqual(self.sent(), (2, 1, 1))  # The gate of the first call was red.
                else:
                    kind = "server_error" if pauses else "not_found"
                    self.assert_stopped(result, "run_binding_mismatch", kind, pauses)
                    self.assertEqual(self.sent(), (1, 0, 0))

    def test_inspect_rerun_retries_empty_field_on_queued_rerun(self):
        hosted = ship.Hosted(REPO)
        hosted.interval = 7
        clock = Clock()
        valid = dict(self.cli.run, id=42, run_attempt=2, status="queued", conclusion=None)
        payloads = [{**valid, "head_sha": None}, valid]
        calls = 0

        def run(argv, **kwargs):
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(argv, 0, json.dumps(payloads.pop(0)).encode(), b"")

        with patch.object(subprocess, "run", run), patch.object(ship, "time", clock):
            result = hosted.gate_run("actions/runs/42", 42, test_ship.MAIN, inspect_rerun=True)
        self.assertEqual((calls, clock.pauses, result["id"], result["run_attempt"]), (2, [7], 42, 2))

        moved = test_s9_ship_main_moved.ShipMainMoved()
        self.addCleanup(moved.doCleanups)
        moved.setUp()
        moved.legacy_gate_failure("failure")
        moved.rerun_gate()
        moved.runs[RUN].update(status="queued", conclusion=None)
        self.start(full=False, cli=moved.cli)
        cli_result = self.ship("run", [changed("head_sha", None)])
        self.assertEqual((cli_result.returncode, self.clock.pauses), (0, [7]), cli_result.stderr)
        self.assertEqual(self.sent(), (2, 1, 1))

    def test_legacy_rerun_empty_fields_retry_on_run_and_first_attempt(self):
        for read in ("run", "attempt"):
            for field_name in ("head_sha", "event"):
                for count in (1, 5):
                    with self.subTest(read=read, field=field_name, count=count):
                        moved = test_s9_ship_main_moved.ShipMainMoved()
                        self.addCleanup(moved.doCleanups)
                        moved.setUp()
                        moved.legacy_gate_failure("failure")
                        moved.rerun_gate()
                        self.start(full=False, cli=moved.cli)
                        result = self.ship(read, [changed(field_name, None)] * count)
                        if count == 1:
                            self.assertEqual((result.returncode, self.clock.pauses), (0, [7]), result.stderr)
                            self.assertEqual(self.sent(), (2, 1, 1))
                        else:
                            self.assert_stopped(result, "run_binding_mismatch", f"empty_field {field_name}", pauses=4)
                            self.assertEqual(self.sent(), (1, 0, 0))
        # A non-rerun legacy failed gate also retries missing binding fields before rebinding.
        for count in (1, 5):
            with self.subTest(legacy_single_attempt=count):
                moved = test_s9_ship_main_moved.ShipMainMoved()
                self.addCleanup(moved.doCleanups)
                moved.setUp()
                moved.legacy_gate_failure("failure")
                self.start(full=False, cli=moved.cli)
                result = self.ship("run", [changed("head_sha", None)] * count)
                if count == 1:
                    self.assertEqual((result.returncode, self.clock.pauses), (0, [7]), result.stderr)
                    self.assertEqual(self.sent(), (2, 1, 1))
                else:
                    self.assert_stopped(result, "run_binding_mismatch", "empty_field head_sha", pauses=4)
                    self.assertEqual(self.sent(), (1, 0, 0))
        # A wrong value on the first-attempt read still stops immediately without pausing.
        for field_name, wrong in (("head_sha", OTHER), ("run_attempt", 2)):
            with self.subTest(attempt_wrong=field_name):
                moved = test_s9_ship_main_moved.ShipMainMoved()
                self.addCleanup(moved.doCleanups)
                moved.setUp()
                moved.legacy_gate_failure("failure")
                moved.rerun_gate()
                self.start(full=False, cli=moved.cli)
                self.assert_stopped(self.ship("attempt", [changed(field_name, wrong)]), "run_binding_mismatch")
                self.assertEqual(self.sent(), (1, 0, 0))

    def test_a_b_each_empty_field(self):
        for name, path, _, _, reason in FIELDS:
            last = path.split(".")[-1]
            for value in (GONE, None, ""):
                with self.subTest(read=name, path=path, value=value):
                    self.start()
                    self.assert_merged(self.ship(name, [changed(path, value)]))
            with self.subTest(read=name, path=path, failures=5):
                self.start()
                result = self.ship(name, [changed(path, None)] * 5)
                self.assert_stopped(result, reason, last, pauses=4)
                self.assertIn(" empty_field ", result.stderr.splitlines()[-1])

    def test_kinds(self):
        def text(content):
            return answer(content, code=0)

        again = (
            ("timeout", raises(subprocess.TimeoutExpired("gh", 90))), ("no_answer", raises(OSError(SECRET))),
            ("no_answer", answer(code=-9)), ("timeout", answer(stderr="dial tcp: i/o timeout")),
            ("network", answer(stderr="error connecting to example.invalid")),
            ("rate_limit", answer(stderr="gh: API rate limit exceeded (HTTP 403)")),
            ("rate_limit", answer(stderr="gh: Too Many Requests (HTTP 429)")),
            ("server_error", answer(stderr="gh: HTTP 503")), ("unreadable", text(b"<html>")),
            ("unreadable", text(b"")), ("unreadable", text(b"\xff")), ("unreadable", text(b"null")),
            ("unreadable", text(b"[]")))
        final = (
            ("refused_credentials", answer(b"\xff", "HTTP 401 Bad credentials")),
            ("refused_credentials", REFUSED), ("refused_credentials", answer(stderr="gh auth login", code=4)),
            ("refused_credentials", answer(stderr="gh: Forbidden (HTTP 403)")), ("not_found", MISSING),
            ("invalid_request", answer(stderr="gh: Validation Failed (HTTP 422)")))
        query_again = (("unreadable", text(b'"busy"')), ("unreadable", text(b'{"errors":[{}]}')),
                       ("rate_limit", errors("limit", type="RATE_LIMITED")),
                       ("server_error", errors("Something went wrong while executing your query")))
        query_final = (("not_found", errors("no node", type="NOT_FOUND")), ("invalid_request", errors("Field is odd")),
                       ("refused_credentials", errors("no", type="FORBIDDEN")))
        git_again = (("network", answer(stderr="fatal: Could not resolve host: example.invalid", code=128)),
                     ("server_error", answer(stderr="fatal: The requested URL returned error: 503", code=128)))
        git_final = (("refused_credentials", answer(stderr="fatal: Authentication failed", code=128)),
                     ("not_found", answer(stderr="fatal: remote error: upload-pack: not our ref", code=128)))
        for name, repeated, stopped in (("user", again, final), ("pr_checks", again + query_again, final + query_final),
                                        ("fetch", git_again, git_final)):
            for kind, fault in repeated:
                with self.subTest(read=name, kind=kind):
                    self.start(full=False)
                    self.assert_stopped(self.ship(name, [fault] * 5), REASONS[name], kind, pauses=4)
                    self.assert_merged(self.ship(name, [fault]))
            for kind, fault in stopped:
                with self.subTest(read=name, kind=kind):
                    self.start(full=False)
                    self.assert_stopped(self.ship(name, [fault]), REASONS[name], kind)

    def test_c_first_look_at_the_dispatched_run(self):
        for fault in (MISSING, changed("head_sha", None)):
            self.start()
            result = self.ship("run", [fault])
            self.assert_merged(result)
            self.assertIn(f"gate_run={RUN}\n", result.stdout)
        self.start()
        self.assert_stopped(self.ship("run", [MISSING] * 5), "run_binding_mismatch", "not_found", pauses=4)
        # A later call did not dispatch this run.
        self.assert_stopped(self.ship("run", [MISSING]), "run_binding_mismatch", "not_found")
        self.assertEqual(self.sent(), (1, 0, 0))

    def test_c_d_not_found_and_refused_credentials_stop_at_once(self):
        for name in dict.fromkeys(self.first_run_reads()):
            for kind, fault in (("refused_credentials", REFUSED), ("not_found", MISSING)):
                if (name, kind) != ("run", "not_found"):
                    with self.subTest(read=name, kind=kind):
                        self.start()
                        self.assert_stopped(self.ship(name, [fault]), REASONS[name], kind)

    def test_d_each_wrong_value_stops_at_once(self):
        for name, path, wrong, reason, _ in FIELDS:
            with self.subTest(read=name, path=path):
                self.start()
                self.assert_stopped(self.ship(name, [changed(path, wrong)]), reason)
        # A wrong value counts even when another field is empty.
        self.start()
        both = lambda real: changed("event", None)(lambda: changed("head_sha", OTHER)(real))
        self.assert_stopped(self.ship("run", [both]), "run_binding_mismatch")

    def test_d_gate_record(self):
        def record(real_text):
            def run(argv, **kwargs):
                result = original(argv, **kwargs)
                if list(argv[:3]) == ["gh", "run", "download"] and texts:
                    path = ship.Path(argv[argv.index("-D") + 1]) / "merge-gate-record"
                    path.write_text(texts.pop(0), encoding="utf-8")
                return result
            texts = list(real_text)
            original = self.fake_run
            self.fake_run = run

        for text, reason in ((OTHER, "gate_tree_mismatch"), (f"{test_ship.BATCH}\n1 failed", "gate_record_invalid")):
            self.start()
            record([text])
            self.assert_stopped(self.ship(), reason)
        self.start()
        record(["", test_ship.BATCH])
        self.assert_merged(self.ship(), pauses=2)
        self.start()
        self.assert_stopped(self.ship("download", [answer(stderr="no valid artifacts found to download")]),
                            "gate_record_missing", "not_found")

    def test_incomplete_newest_status_cannot_authorize_merge(self):
        for row in ({"state": "success"}, None):
            self.start(full=False)
            statuses = self.cli.gh(["api", f"repos/{REPO}/commits/{HEAD}/statuses"], None)
            self.cli.head_statuses = {HEAD: [row, *statuses]}
            self.assert_stopped(self.ship(), "statuses_unverified", "empty_field context", pauses=4)
            self.assertEqual(self.sent(), (0, 0, 0))

    def test_extra_status_does_not_hide_a_missing_signer_field(self):
        for count in (1, 5):
            self.start(full=False)
            statuses = self.cli.gh(["api", f"repos/{REPO}/commits/{HEAD}/statuses"], None)
            self.cli.head_statuses = {HEAD: [*statuses, {"context": "88/extra", "state": "pending"}]}
            result = self.ship("statuses", [changed("0.creator.type", None)] * count)
            if count == 1:
                self.assert_merged(result)
            else:
                self.assert_stopped(result, "signature_untrusted", "empty_field creator.type", pauses=4)
                self.assertNotIn(statuses[0]["creator"]["login"], result.stderr)

    def test_files_with_previous_filename(self):
        self.cli.pr_files[6][0].update(status="copied", previous_filename=CHANGE)
        self.assert_merged(self.ship("files", [changed("0.previous_filename", None)]))

    def test_scalar_cannot_supply_a_nested_binding(self):
        for read, path, value, missing in (("run", "repository", REPO, "repository.full_name"),
                                           ("squash", "parents", [test_ship.MAIN], "parents.0.sha"),
                                           ("squash", "tree", test_ship.TREE, "tree.sha")):
            self.start(full=False)
            result = self.ship(read, [changed(path, value)] * 5)
            self.assert_stopped(result, REASONS[read], f"empty_field {missing}", pauses=4)

    def test_terminal_values_take_precedence_over_missing_fields(self):
        for name, missing, key, value, reason in (
                ("run", "event", "run_attempt", 2, "run_binding_mismatch"),
                ("run", "event", "conclusion", "failure", "gate_failed"),
                ("pr_checks", f"{PR}.id", f"{PR}.autoMergeRequest", {"enabledAt": "now"}, "automatic_merge_enabled")):
            self.start(full=False)
            def fault(real):
                return changed(missing, None)(lambda: changed(key, value)(real))
            self.assert_stopped(self.ship(name, [fault]), reason)
            self.assertEqual(self.sent(), (1, 0, 0))

    def test_e_a_good_read_sets_the_count_back(self):
        waiting = [lambda real: changed("status", "in_progress")(lambda: changed("conclusion", None)(real))]
        self.assert_merged(self.ship("run", [ERROR] * 4 + waiting + [ERROR] * 4), pauses=9)

    def test_e_deadline_inside_a_row_of_failures(self):
        for name in ("run", "download", "check_page"):
            self.start()
            result = self.ship(name, [ERROR] * 3, timeout=10, interval=4)
            self.assertEqual(self.clock.pauses, [4, 4, 2])
            self.assertIn(f"workro-ship: {REASONS[name]} server_error\n", result.stderr)
            self.assertEqual(self.sent(), (1, 0, 0))

    def test_resumed_gate_inspection_uses_the_wait_deadline(self):
        for name in ("run", "merged_pull"):
            self.start()
            self.assert_stopped(self.ship(name, [ERROR] * 5), REASONS[name], "server_error", pauses=4)
            before = self.sent()
            result = self.ship("run", [ERROR] * 3, timeout=10, interval=4)
            self.assertEqual(result.stderr.splitlines()[-1], "workro-ship: run_binding_mismatch server_error")
            self.assertEqual((self.clock.pauses, self.reads.count("run"), self.sent()), ([4, 4, 2], 3, before))
            self.assert_merged(self.ship(), pauses=0)

    def test_command_time_counts_towards_the_wait_deadline(self):
        for name in ("run", "next_page"):
            self.start()
            fake_run = self.fake_run
            def slow(argv, **kwargs):
                if self.name(argv, kwargs.get("input")) == name:
                    self.assertEqual(kwargs["timeout"], 6)
                    self.clock.now += 20
                return fake_run(argv, **kwargs)
            self.fake_run = slow
            result = self.ship(name, [ERROR], timeout=10, interval=4)
            self.assertEqual(result.stderr.splitlines()[-1], f"workro-ship: {REASONS[name]} timeout")
            self.assertEqual((self.clock.pauses, self.sent()), ([4], (1, 0, 0)))

    def test_slow_prepare_still_reads_completed_failed_gate(self):
        for prep_s, run_s, status, conclusion, expected_reason, expected_outcome in (
                (1.1, 0.0, "completed", "failure", "gate_failed", "gate_failed"),
                (0.99, 0.05, "completed", "failure", "gate_failed", "gate_failed"),
                (1.1, 0.0, "in_progress", None, "gate_timeout", None)):
            with self.subTest(prep_s=prep_s, run_s=run_s, status=status):
                self.start(full=False)
                self.cli.run.update(status=status, conclusion=conclusion)
                fake_run = self.fake_run

                def slow(argv, **kwargs):
                    if str(argv[0]).endswith("merge-pr.sh") and "--pre-check-only" in argv:
                        self.clock.now += prep_s
                    elif self.name(argv, kwargs.get("input")) == "run":
                        self.clock.now += run_s
                    return fake_run(argv, **kwargs)

                self.fake_run = slow
                result = self.ship(timeout=1, interval=7)
                self.assert_stopped(result, expected_reason)
                self.assertEqual((self.reads.count("run"), self.sent()), (1, (1, 0, 0)))
                path, = self.cli.state.rglob(f"ship-{HEAD}.json")
                record = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((record["phase"], record.get("outcome")), ("gating", expected_outcome))

    def phase(self):
        path, = self.cli.state.rglob(f"ship-{HEAD}.json")
        return json.loads(path.read_text(encoding="utf-8"))["phase"]

    def test_f_unclear_merge_reads_the_state_again(self):
        before = self.first_run_reads().index("merged_pull")
        for landed, faults, phase in ((False, 1, "commented"), (True, 1, "merging"), (False, 5, "merging")):
            with self.subTest(landed=landed, faults=faults):
                self.start()
                if landed:
                    fake_run = self.fake_run

                    def unclear(argv, **kwargs):
                        result = fake_run(argv, **kwargs)
                        if str(argv[0]).endswith("merge-pr.sh") and "--tier" in argv:
                            result.returncode = 9
                        return result

                    self.fake_run = unclear
                else:
                    self.cli.merge_result = "failed"
                result = self.ship("merged_pull" if landed else "pull", [ERROR] * faults, first=before)
                self.assert_stopped(result, "merge_failed", "server_error" if faults == 5 else "",
                                    pauses=min(faults, 4))
                self.assertEqual((self.sent(), self.phase()), ((1, 1, 1), phase))
                if landed:
                    self.assert_merged(self.ship(), pauses=0)

    def test_h_null_with_a_meaning(self):
        self.assertIsNone(self.cli.gh(["api", "graphql"], json.dumps(
            {"variables": {"pr": 7}}))["data"]["repository"]["pullRequest"]["autoMergeRequest"])
        self.assert_merged(self.ship(), pauses=0)
        running = lambda real: changed("status", "in_progress")(lambda: changed("conclusion", None)(real))
        node = f"{CONTEXTS}.nodes.0"

        def open_check(real):
            for path, value in (("status", "IN_PROGRESS"), ("conclusion", None), ("completedAt", None)):
                real = (lambda inner, path=path, value=value: lambda: changed(f"{node}.{path}", value)(inner))(real)
            return real()

        # More polls than the limit of failures: each is a good read that is not complete yet.
        for name, fault in (("run", running), ("check_page", open_check),
                            ("check_page", changed(f"{COMMIT}.statusCheckRollup", None))):
            with self.subTest(read=name):
                self.start()
                self.assert_merged(self.ship(name, [fault] * 7), pauses=7)

    def test_absent_key_is_not_a_null_with_a_meaning(self):
        for name, path in (("pr_checks", f"{PR}.autoMergeRequest"), ("check_page", f"{COMMIT}.statusCheckRollup")):
            self.start()
            self.assert_merged(self.ship(name, [changed(path, GONE)]))

    def test_other_callers_of_hosted_read_once(self):
        hosted = ship.Hosted(REPO)
        calls = Counter()

        def run(argv, **kwargs):
            calls["read"] += 1
            return subprocess.CompletedProcess(argv, 1, b"", b"gh: HTTP 502")

        with patch.object(subprocess, "run", run), self.assertRaises(ship.Refused) as refused:
            hosted.pull(types.SimpleNamespace(pr=7, head=HEAD))
        self.assertEqual((str(refused.exception), calls["read"]), ("pr_unverified", 1))


if __name__ == "__main__":
    unittest.main()
