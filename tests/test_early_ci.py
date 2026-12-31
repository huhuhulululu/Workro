"""Tests for the early pull request of a writer that is not local."""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from tests import test_red_verify_rework as red
from tests import _helpers_workro_run as driver_tests
from tests._helpers_cli_run import policy_docs, write_exec
from workro import accept, dispatch, early_ci, ledger
from workro.policy import policy_digest

REPO_KEY = driver_tests.REPO_KEY
VERIFY = "python3 -I -B -c 'print(1)'"
EARLY = "workro/r-impl-pr"

# One JSON file holds the branches the engine wrote, the pull requests, the calls and the faults to inject.
# Engine branches are mirrored to the bare remote, because the driver also reads them with git.
FAKE_GH = '''#!{python}
import fcntl, json, subprocess, sys, urllib.parse
from pathlib import Path

state_path, bare, orca_log = Path({state!r}), {bare!r}, Path({orca_log!r})
args = sys.argv[1:]
lock = open(str(state_path) + ".lock", "a")
fcntl.flock(lock, fcntl.LOCK_EX)
state = json.loads(state_path.read_text(encoding="utf-8"))
starts = [json.loads(line) for line in orca_log.read_text(encoding="utf-8").splitlines()] if orca_log.exists() else []
reviews = sum(row[:2] == ["orchestration", "worker-start"] and "--help" not in row for row in starts)

def done(answer="", error="", rc=0):
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if answer != "":
        print(answer if isinstance(answer, str) else json.dumps(answer))
    if error:
        print("gh: " + error, file=sys.stderr)
    raise SystemExit(rc)

def git(*argv):
    return subprocess.run(["git", "--git-dir", bare, *argv], text=True, capture_output=True)

def head(branch):
    return state["branches"].get(branch) or git("rev-parse", "--verify", "-q", "refs/heads/" + branch).stdout.strip()

def row(pull):
    repo = {{"full_name": pull["repo"]}}
    return dict(number=pull["number"], node_id=f"PR_{{pull['number']}}", state=pull["state"], html_url=pull["url"],
                title=pull["title"], body=pull["body"], draft=pull["draft"],
                head=dict(ref=pull["head"], sha="1" * 40 if "stale_head" in state["faults"] else head(pull["head"]), repo=repo),
                base=dict(ref=pull["base"], repo=repo))

def opened(repo, branch):
    return [p for p in state["pulls"] if p["repo"] == repo and p["head"] == branch and p["state"] == "open"]

def create(repo, branch, base, title, body, draft=False):
    if opened(repo, branch) or not head(branch):
        done(error="a pull request already exists or the head is missing (HTTP 422)", rc=1)
    number = len(state["pulls"]) + 1
    state["pulls"].append(dict(number=number, repo=repo, head=branch, base=base, title=title, body=body, draft=draft, labels=[],
                               state="open", url=f"https://github.com/{{repo}}/pull/{{number}}", reviews=reviews))
    return state["pulls"][-1]

def option(name, default=""):
    return args[args.index(name) + 1] if name in args else default

def attempt(sha):
    return 1 + sum(call.get("rerun") == sha for call in state["calls"])

def run_id(sha):
    return int(sha[:12], 16)

def check_runs(sha):
    """Both required checks: green, unless the test made this attempt of the commit red. Job ids end with the attempt."""
    red = attempt(sha) in state["red"].get(sha, dict(attempts=[]))["attempts"]
    return [dict(__typename="CheckRun", databaseId=run_id(sha) * 100 + index * 10 + attempt(sha), isRequired=True,
                 name=f"test (ubuntu-latest, {{version}})", status="COMPLETED", conclusion="FAILURE" if red and not index else "SUCCESS",
                 startedAt="2026-01-01T00:00:00Z", completedAt="2026-01-01T00:00:10Z") for index, version in enumerate(("py3.9", "py3.12"))]

call = dict(argv=args, reviews=reviews)
state["calls"].append(call)
if args[:2] == ["run", "list"]:
    done("[]")
if args[:2] == ["pr", "create"]:
    if "create" in state["faults"]:
        done(error="connection refused", rc=1)
    body = Path(option("--body-file")).read_text(encoding="utf-8") if "--body-file" in args else option("--body")
    done(create(option("--repo"), option("--head"), option("--base"), option("--title"), body)["url"])
if args[:2] == ["pr", "view"]:
    pulls = opened(option("--repo"), args[2])
    if not pulls:
        done(error="no pull requests found", rc=1)
    pull, (owner, name) = pulls[0], option("--repo").split("/")
    done(dict(number=pull["number"], url=pull["url"], state="OPEN", headRefName=pull["head"], headRefOid=head(pull["head"]),
              baseRefName=pull["base"], isCrossRepository=False, headRepository=dict(name=name), headRepositoryOwner=dict(login=owner)))
if args[:1] != ["api"]:
    done(error="unknown command", rc=2)

if args[1] == "graphql":
    asked = json.load(sys.stdin)["variables"]
    number = asked["pr"] if "pr" in asked else int(asked["prId"][len("PR_"):])
    sha = head(next(p for p in state["pulls"] if p["number"] == number)["head"])
    if "pr" in asked:
        done(dict(data=dict(repository=dict(pullRequest=dict(id=f"PR_{{number}}", headRefOid=sha, isInMergeQueue=False,
                                                             isMergeQueueEnabled=False, autoMergeRequest=None)))))
    contexts = dict(pageInfo=dict(hasNextPage=False, endCursor=None), nodes=check_runs(sha))
    commit = dict(oid=sha, statusCheckRollup=dict(contexts=contexts))
    done(dict(data=dict(node=dict(headRefOid=sha, commits=dict(nodes=[dict(commit=commit)])))))

fields = {{}}
for flag, value in zip(args, args[1:]):
    if flag in ("-f", "--raw-field", "-F"):
        key, _, value = value.partition("=")
        if flag == "-F":
            value = Path(value[1:]).read_text(encoding="utf-8") if value[:1] == "@" else json.loads(value)
        if key.endswith("[]"):
            fields.setdefault(key, []).append(value)
        else:
            fields[key] = value
_, owner, name, endpoint = args[1].split("/", 3)
repo, method = owner + "/" + name, option("--method", "GET")
call.update(endpoint=endpoint, method=method, fields=fields)
faults = state["faults"]
if endpoint.startswith("actions/"):
    _, kind, wanted, *rest = endpoint.split("/")
    # Only a red commit has its jobs and its run read.
    sha = next(sha for sha in state["red"] if run_id(sha) == int(wanted) // (100 if kind == "jobs" else 1))
    if rest == ["logs"]:
        test = state["red"][sha]["test"]
        done("\\n".join(("setup", "===== FAILURES =====", f"E   trace end of {{test}}",
                         f"FAILED tests/test_note.py::{{test}} - AssertionError", "cleanup")))
    if rest == ["rerun"]:
        call["rerun"] = sha
        done({{}})
    done(dict(head_sha=sha, run_id=run_id(sha), run_attempt=attempt(sha), status="completed"))
if endpoint.startswith("git/ref/heads/"):
    if "read" in faults or ("read_after_review" in faults and reviews):
        done(error="server error (HTTP 502)", rc=1)
    sha = head(endpoint[len("git/ref/heads/"):])
    done(dict(object=dict(sha=sha)) if sha else "", *([] if sha else ["Not Found (HTTP 404)", 1]))
if endpoint == "git/refs" or endpoint.startswith("git/refs/heads/"):
    branch = fields["ref"][len("refs/heads/"):] if endpoint == "git/refs" else endpoint[len("git/refs/heads/"):]
    fast_forward = endpoint == "git/refs" or git("merge-base", "--is-ancestor", head(branch), fields["sha"]).returncode == 0
    if (endpoint != "git/refs" and "move" in faults) or not fast_forward:
        done(error="Update is not a fast forward (HTTP 422)", rc=1)
    state["branches"][branch] = fields["sha"]
    git("update-ref", "refs/heads/" + branch, fields["sha"]).check_returncode()
    if "lost_answer" in faults:
        done(error="connection reset", rc=1)
    done(dict(object=dict(sha=fields["sha"])))
if endpoint == "pulls" and method == "GET":
    rows = [row(p) for p in opened(repo, fields["head"].split(":", 1)[1]) if fields.get("base", p["base"]) == p["base"]]
    drift = state.get("drift")
    if drift and reviews >= drift["reviews"]:
        # The branch moves right after this answer, which still shows the old head.
        for p in opened(repo, fields["head"].split(":", 1)[1]):
            state["branches"][p["head"]] = drift["sha"]
            git("update-ref", "refs/heads/" + p["head"], drift["sha"]).check_returncode()
    done([rows] if "--slurp" in args else rows)
if endpoint == "pulls":
    done(row(create(repo, fields["head"], fields["base"], fields["title"], fields["body"], fields.get("draft", False))))
if endpoint == "labels":
    if fields["name"] in state["labels"]:
        done(error="already_exists (HTTP 422)", rc=1)
    state["labels"].append(fields["name"])
    done(dict(name=fields["name"]))
if endpoint.startswith("issues/"):
    _, number, _, *rest = endpoint.split("/")
    held = next(p for p in state["pulls"] if p["number"] == int(number))["labels"]
    if rest:
        label = urllib.parse.unquote(rest[0])
        if "unlabel" in faults:
            done(error="server error (HTTP 502)", rc=1)
        if label not in held:
            done(error="Label does not exist (HTTP 404)", rc=1)
        held.remove(label)
    else:
        wanted = fields["labels[]"]
        if "label" in faults or ("missing_labels" in faults and set(wanted) - set(state["labels"])):
            done(error="Validation Failed (HTTP 422)", rc=1)
        held.extend(label for label in wanted if label not in held)
    done([dict(name=label) for label in held])
pull = next(p for p in state["pulls"] if p["number"] == int(endpoint.split("/")[1]))
pull.update((key, value) for key, value in fields.items() if key in ("body", "state"))
done(row(pull))
'''


class _FakeGitHubBase(driver_tests._WorkroRunRealEndToEndBase):
    def setUp(self) -> None:
        super().setUp()
        self.hub = self.tmp / "github.json"
        self.hub.write_text(json.dumps({"branches": {}, "pulls": [], "calls": [], "faults": [], "red": {},
                                        "labels": list(early_ci.LABELS)}), encoding="utf-8")

    def _install_operator(self, **kwargs) -> None:
        super()._install_operator(**kwargs)
        write_exec(self.stub_bin / "gh", FAKE_GH.format(
            python=sys.executable, state=str(self.hub), bare=str(self.tmp / "remote.git"), orca_log=str(self.orca_log)))

    def _github(self) -> dict:
        return json.loads(self.hub.read_text(encoding="utf-8"))

    def _set_faults(self, *names: str, **state) -> None:
        self.hub.write_text(json.dumps(dict(self._github(), faults=names, **state)), encoding="utf-8")

    def _gh_api(self, endpoint: str, *fields: str) -> None:
        subprocess.run([str(self.stub_bin / "gh"), "api", f"repos/{REPO_KEY}/{endpoint}", "--method", "POST", *fields],
                       check=True, capture_output=True)

    def _seed_draft(self, tip: str, branch: str = EARLY) -> None:
        """An open draft pull request of the engine branch at tip, as an earlier process could have left it."""
        self._gh_api("git/refs", "-f", f"ref=refs/heads/{branch}", "-f", f"sha={tip}")
        self._gh_api("pulls", "-f", "title=draft", "-f", f"head={branch}", "-f", "base=main", "-f", "body=draft",
                     "-F", "draft=true")

    def _writes(self, prefix: str, method: str) -> list[dict]:
        return [call["fields"] for call in self._github()["calls"]
                if call.get("endpoint", "").startswith(prefix) and call["method"] == method]


class _EarlyDriverBase(_FakeGitHubBase):
    """The real driver against the fake, without tests."""

    _borrowed = red.RedVerifyReworkEndToEndTests
    _push_note_commit = _borrowed._push_note_commit
    _write_dispatch_wrapper = _borrowed._write_dispatch_wrapper
    _stop_dispatch_of_attempt_2 = _borrowed._stop_dispatch_of_attempt_2
    _setup_attempts = _borrowed._setup_attempts
    _run_with_verify = _borrowed._run_with_verify
    _writer_dispatches = _borrowed._writer_dispatches
    del _borrowed

    def setUp(self) -> None:
        super().setUp()
        # The real driver, with a counter in place of the pauses.
        self.pauses = self.tmp / "pauses.log"
        real = self.driver
        self.driver = self.tmp / "counted-driver"
        write_exec(self.driver, (
            f"#!{sys.executable}\n"
            "import runpy, sys\n"
            "from workro import early_ci\n"
            "def pause(seconds):\n"
            f"    with open({str(self.pauses)!r}, 'a') as log: log.write(f'{{seconds}}\\n')\n"
            "early_ci.pause = pause\n"
            f"sys.argv[0] = {str(real)!r}\n"
            f"runpy.run_path({str(real)!r}, run_name='__main__')\n"
        ))

    def _e2e_env(self, extra_env=None) -> dict[str, str]:
        env = super()._e2e_env(extra_env)
        # Neither variable is set: the early pull request is on by default.
        env.pop("WORKRO_CI_OBSERVE", None)
        env.pop("WORKRO_EARLY_PR", None)
        if self.early_pr is not None:
            env["WORKRO_EARLY_PR"] = self.early_pr
        return env

    def _paused(self) -> list[float]:
        return [float(line) for line in self.pauses.read_text().splitlines()] if self.pauses.exists() else []

    def _pr_rows(self) -> list[dict]:
        return [row for row in ledger.Ledger(str(self.state_dir)).read_events() if row.get("type") == "pr_opened"]

    def _assert_delivered(self, pull: dict, tip: str, branch: str = EARLY, *, run_id: str = "r") -> None:
        self.assertEqual((pull["state"], pull["head"], pull["draft"], pull["labels"]), ("open", branch, False, []))
        body_file = self.state_dir / "runs" / run_id / f"{run_id}-impl-pr-body.md"
        self.assertEqual(pull["body"], body_file.read_text(encoding="utf-8"))
        self.assertIn(tip, pull["body"])
        self.assertNotEqual(pull["body"], early_ci.BODY)
        self.assertEqual([(row["pr_number"], row["sha"]) for row in self._pr_rows()], [(pull["number"], tip)])

    flagged = False
    early_pr = None

    def _assert_stopped_unconfirmed(self, proc) -> None:
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("is not confirmed", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self._pr_rows(), [])
        self.assertFalse(any(call["argv"][:2] == ["pr", "create"] for call in self._github()["calls"]))
        self.assertFalse(any("state" in fields for fields in self._writes("pulls/", "PATCH")))
        self.assertEqual(sum(self._paused()), 4)

    def _forbid_self_merge(self) -> None:
        _, doc = policy_docs(REPO_KEY)
        doc["repos"][REPO_KEY]["no_self_merge"] = True
        doc["sha256"] = policy_digest(doc)
        (self.cfg_dir / "repo-policy.json").write_text(json.dumps(doc), encoding="utf-8")

    def _assert_no_early_pull_request(self, *extra_args: str) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        if self.flagged:
            self._forbid_self_merge()
        proc = self._run_with_verify("r", tips[1], VERIFY, extra_args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        github = self._github()
        self.assertEqual([call["argv"][:2] for call in github["calls"]], [["pr", "create"], ["pr", "view"]])
        self._assert_delivered(github["pulls"][0], tips[1], "workro/r-impl")


class EarlyPullRequestDriverTests(_EarlyDriverBase, unittest.TestCase):
    def test_green_run_ends_with_the_pull_request_opened_before_the_first_review(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        github = self._github()
        self.assertEqual(len(github["pulls"]), 1)
        self.assertEqual(github["pulls"][0]["reviews"], 0)
        self.assertEqual(github["pulls"][0]["title"], "feat: verify rework r")
        self.assertEqual([fields["body"] for fields in self._writes("pulls", "POST")], [early_ci.BODY])
        self._assert_delivered(github["pulls"][0], tips[1])
        self.assertEqual(github["branches"], {EARLY: tips[1]})
        self.assertEqual(self._writes("git/refs/", "PATCH"), [])
        self.assertEqual(self._paused(), [])
        self.assertNotIn("early pull request:", proc.stderr)

        # The second drive of a delivered task ends with already_accepted and only reads its ledger.
        calls = len(github["calls"])
        again = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(again.returncode, 1, again.stderr)
        self.assertIn("already_accepted", again.stderr)
        self.assertEqual(len(self._github()["calls"]), calls)
        self.assertEqual(self._github()["pulls"], github["pulls"])

    def test_refused_review_moves_the_branch_once_and_keeps_the_pull_request(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n"], ["reject:", "approve"])
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._writes("git/refs/", "PATCH"), [{"sha": tips[2], "force": False}])
        pulls = self._github()["pulls"]
        self.assertEqual(len(pulls), 1)
        self._assert_delivered(pulls[0], tips[2])

    def test_three_refused_reviews_close_the_pull_request(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n", "three\n"], ["reject:"] * 3)
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human:", proc.stderr)
        self.assertEqual([(pull["head"], pull["state"]) for pull in self._github()["pulls"]], [(EARLY, "closed")])
        self.assertEqual(self._github()["pulls"][0]["labels"], list(early_ci.LABELS))
        self.assertEqual(len(self._writes("issues/1/labels", "POST")), 3)
        self.assertEqual(self._pr_rows(), [])

    def test_resume_takes_the_open_pull_request_over_and_a_further_start_leaves_it_open(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n"], ["reject:", "approve"])
        flag = self._stop_dispatch_of_attempt_2("stop()")
        stopped = self._run_with_verify("r", tips[1], VERIFY)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertTrue(flag.exists())
        self.assertEqual([pull["state"] for pull in self._github()["pulls"]], ["open"])

        resumed = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(len(self._writer_dispatches()), 2)
        delivered = self._github()["pulls"]
        self.assertEqual(len(delivered), 1)
        self._assert_delivered(delivered[0], tips[2])

        again = self._run_with_verify("r", tips[1], VERIFY)
        self.assertIn("already_accepted", again.stderr)
        self.assertEqual(self._github()["pulls"], delivered)

    def test_unmovable_branch_closes_the_pull_request_and_delivers_from_the_writer_branch(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n"], ["reject:", "approve"])
        self._set_faults("move")
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        early, delivered = self._github()["pulls"]
        self.assertEqual((early["head"], early["state"]), (EARLY, "closed"))
        self._assert_delivered(delivered, tips[2], "workro/r-impl-attempt-2")
        # One try before the second review and three on delivery, each with one line per step.
        self.assertEqual(len(self._writes("git/refs/", "PATCH")), 4)
        self.assertEqual(proc.stderr.count("early pull request: move branch failed:"), 2)
        self.assertEqual(sum(self._paused()), 4)
        self.assertEqual(len(self._paused()), 2)

    def test_unread_branch_at_the_accepted_commit_keeps_and_delivers_the_pull_request(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        self._set_faults("read_after_review")
        stopped = self._run_with_verify("r", tips[1], VERIFY)
        self._assert_stopped_unconfirmed(stopped)
        self.assertEqual(stopped.stderr.count("early pull request: read branch failed:"), 1)
        self.assertEqual([(pull["state"], pull["labels"]) for pull in self._github()["pulls"]],
                         [("open", list(early_ci.LABELS))])

        self._set_faults()
        resumed = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        pulls = self._github()["pulls"]
        self.assertEqual(len(pulls), 1)
        self._assert_delivered(pulls[0], tips[1])
        self.assertEqual(len(self._writer_dispatches()), 1)

    def test_unread_branch_never_takes_a_draft_pull_request_over(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        self._seed_draft(tips[1])
        seeded = len(self._github()["calls"])
        self._set_faults("read")
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self._assert_stopped_unconfirmed(proc)
        github = self._github()
        # One read before the review and three on delivery, and nothing else reaches GitHub.
        self.assertEqual([call["endpoint"] for call in github["calls"][seeded:]], ["git/ref/heads/" + EARLY] * 4)
        self.assertEqual([(pull["state"], pull["draft"], pull["labels"]) for pull in github["pulls"]], [("open", True, [])])

    def test_draft_pull_request_is_closed_and_the_writer_branch_delivers(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        self._seed_draft(tips[1])
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        draft, delivered = self._github()["pulls"]
        self.assertEqual((draft["head"], draft["state"], draft["draft"], draft["labels"]), (EARLY, "closed", True, []))
        self._assert_delivered(delivered, tips[1], "workro/r-impl")
        self.assertEqual(proc.stderr.count("open pull request failed: existing pull request is draft"), 2)
        self.assertEqual(self._paused(), [])

    def test_batch_resume_delivers_the_same_accept_after_all_ref_reads_failed(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"], run_id="r-1")
        spec = self.tmp / "spec.json"
        spec.write_text(json.dumps({"task_file": self.task_file.name, "allowed_files": ["note.txt"],
                                    "verify": [VERIFY], "title": "Update note"}), encoding="utf-8")
        env = self._e2e_env({"FAKE_WAIT_COMMIT": tips[1], "FAKE_BRANCH": "workro/r-1-impl"})

        def drive():
            return subprocess.run([str(self.driver), "--task-spec", str(spec), "--repo", REPO_KEY,
                                   "--data-level", "normal", "--state-dir", str(self.state_dir), "--run-id", "r",
                                   "--poll-interval", "0.01", "--timeout", "60"],
                                  env=env, text=True, capture_output=True, timeout=180)

        self._set_faults("read")
        stopped = drive()
        self._assert_stopped_unconfirmed(stopped)
        self.assertEqual(self._github()["pulls"], [])

        self._set_faults()
        resumed = drive()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        github = self._github()
        self.assertEqual(len(github["pulls"]), 1)
        self._assert_delivered(github["pulls"][0], tips[1], "workro/r-1-impl-pr", run_id="r-1")
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual([row["type"] for row in events if row.get("node") == "r-1-impl"
                          and row["type"] in ("accept", "pr_open_failed", "pr_opened")],
                         ["accept", "pr_opened"])
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertIn("already_accepted", drive().stderr)
        self.assertEqual(self._github(), github)

    def test_resume_opens_the_missing_pull_request_when_the_product_bot_merges(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        self._forbid_self_merge()
        self._set_faults("create")
        stopped = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertIn("gh_pr_create_failed", stopped.stderr)
        self.assertEqual((self._github()["pulls"], self._pr_rows()), ([], []))

        self._set_faults()
        resumed = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        github = self._github()
        self.assertEqual(len(github["pulls"]), 1)
        self._assert_delivered(github["pulls"][0], tips[1], "workro/r-impl")
        self.assertEqual(github["branches"], {})
        events = ledger.Ledger(str(self.state_dir)).read_events()
        self.assertEqual([row["type"] for row in events if row.get("node") == "r-impl"
                          and row["type"] in ("accept", "pr_open_failed", "pr_opened")],
                         ["accept", "pr_open_failed", "pr_opened"])
        self.assertEqual(len(self._writer_dispatches()), 1)

        again = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(again.returncode, 1, again.stderr)
        self.assertIn("already_accepted", again.stderr)
        self.assertEqual(self._github(), github)
        self.assertEqual(len(self._pr_rows()), 1)
        self.assertEqual(len(self._writer_dispatches()), 1)

    def test_human_stop_closes_the_pull_request_after_a_head_mismatch_voids_accept(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n", "three\n"], ["reject:", "reject:", "approve"])
        self._set_faults("read_after_review")
        unread = self._run_with_verify("r", tips[1], VERIFY)
        self._assert_stopped_unconfirmed(unread)
        self.assertNotIn("remote_branch_sha_mismatch", unread.stderr)
        self.assertEqual(self._github()["branches"], {EARLY: tips[1]})
        self.assertEqual([p["state"] for p in self._github()["pulls"]], ["open"])

        # The branch is read again and moves back right after the delivery confirmed its pull request.
        self._set_faults(drift={"reviews": 3, "sha": tips[1]})
        stopped = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertIn("remote_branch_sha_mismatch", stopped.stderr)
        self.assertEqual(self._github()["branches"], {EARLY: tips[1]})
        self.assertEqual([p["state"] for p in self._github()["pulls"]], ["open"])
        self.assertEqual(self._pr_rows(), [])

        self._set_faults(drift=None)
        resumed = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(resumed.returncode, 20, resumed.stderr)
        self.assertIn("needs_human:", resumed.stderr)
        self.assertEqual([(p["head"], p["state"]) for p in self._github()["pulls"]], [(EARLY, "closed")])
        self.assertEqual(self._pr_rows(), [])

    def test_early_pull_request_by_default_without_the_observe_value(self) -> None:
        env = self._e2e_env()
        self.assertNotIn("WORKRO_CI_OBSERVE", env)
        self.assertNotIn("WORKRO_EARLY_PR", env)
        tips = self._setup_attempts(["one\n"], ["approve"])
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        github = self._github()
        self.assertEqual([(pull["reviews"], pull["draft"]) for pull in github["pulls"]], [(0, False)])
        self.assertEqual([fields["draft"] for fields in self._writes("pulls", "POST")], [False])
        self._assert_delivered(github["pulls"][0], tips[1])
        self.assertEqual(self._writes("issues/1/labels", "POST"), [{"labels[]": list(early_ci.LABELS)}])
        self.assertEqual([call["endpoint"] for call in github["calls"] if call.get("method") == "DELETE"],
                         ["issues/1/labels/workro%3Areview-in-progress", "issues/1/labels/DO%20NOT%20MERGE"])

    def test_no_early_pull_request_when_the_switch_is_off(self) -> None:
        self.early_pr = "off"
        self._assert_no_early_pull_request()

    def test_no_early_pull_request_when_the_switch_is_empty(self) -> None:
        self.early_pr = ""
        self._assert_no_early_pull_request()

    def test_no_early_pull_request_when_the_product_bot_merges(self) -> None:
        self.flagged = True
        self._assert_no_early_pull_request()

    def test_no_early_pull_request_when_a_pattern_covers_the_workflows(self) -> None:
        self._assert_no_early_pull_request("--allowed-file", ".github/workflows/deploy-*.yml")

    def test_no_early_pull_request_for_a_negated_workflow_character_class(self) -> None:
        self._assert_no_early_pull_request("--allowed-file", ".github/workflows/[!a-z]*.yml")

    def test_no_early_pull_request_for_a_local_writer(self) -> None:
        proc = self._run_batch(mixed=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = ledger.Ledger(str(self.state_dir)).read_events()
        placement = {row["node"]: row["placement"] for row in events if row.get("type") == "route" and row["node"].endswith("-impl")}
        self.assertEqual(sorted(placement.values()), ["agy_cloud", "local"])
        local = next(node for node, where in placement.items() if where == "local")
        remote = next(node for node, where in placement.items() if where != "local")
        github = self._github()
        self.assertEqual(list(github["branches"]), [dispatch.default_branch_for_node(remote) + "-pr"])
        self.assertEqual(len(github["pulls"]), 2)
        early_calls = [call for call in github["calls"] if local + "-pr" in json.dumps(call)]
        self.assertEqual(early_calls, [])


class RedCiDriverTests(_EarlyDriverBase, unittest.TestCase):
    """The full CI of an approved revision ends before its accept row is written."""

    def _set_red(self, tests: dict[str, tuple[str, list[int]]]) -> None:
        """Make the CI of these commits red: commit -> (failed test, red attempts)."""
        red = {sha: {"test": test, "attempts": attempts} for sha, (test, attempts) in tests.items()}
        self.hub.write_text(json.dumps(dict(self._github(), red=red)), encoding="utf-8")

    def _reruns(self) -> list[str]:
        return [call["rerun"] for call in self._github()["calls"] if "rerun" in call]

    def _rows(self, **wanted) -> list[dict]:
        return [row for row in ledger.Ledger(str(self.state_dir)).read_events()
                if all(row.get(key) == value for key, value in wanted.items())]

    def _second_prompt(self, red_tip: str) -> str:
        """The prompt of the second and last writer, which starts from the red commit."""
        calls = self._writer_dispatches()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][calls[1].index("--base") + 1], red_tip)
        return Path(calls[1][calls[1].index("--prompt-file") + 1]).read_text(encoding="utf-8")

    def _assert_one_delivery(self, tip: str) -> None:
        self.assertEqual([row["sha"] for row in self._rows(type="accept", node="r-impl")], [tip])
        pulls = self._github()["pulls"]
        self.assertEqual(len(pulls), 1)
        self._assert_delivered(pulls[0], tip)

    def test_red_twice_goes_back_to_the_writer(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n"], ["approve", "approve"])
        self._set_red({tips[1]: ("test_ci_one", [1, 2])})
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reruns(), [tips[1]])
        prompt = self._second_prompt(tips[1])
        self.assertIn("tests/test_note.py::test_ci_one", prompt)
        self.assertIn("trace end of test_ci_one", prompt)
        self.assertEqual([row["node"] for row in self._rows(type="submit", node_type="review")], ["r-rev", "r-rev-attempt-2"])
        self.assertEqual(len(self._rows(reason="review_rework")), 1)
        self._assert_one_delivery(tips[2])

    def test_red_then_green_on_the_second_attempt_delivers(self) -> None:
        tips = self._setup_attempts(["one\n"], ["approve"])
        self._set_red({tips[1]: ("test_ci_one", [1])})
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._reruns(), [tips[1]])
        self.assertEqual(len(self._writer_dispatches()), 1)
        self.assertEqual(self._rows(reason="review_rework"), [])
        self._assert_one_delivery(tips[1])

    def test_refused_review_with_red_ci_is_one_round(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n"], ["reject: preserve whitespace", "approve"])
        self._enable_rework_peer_writers()
        self._set_red({tips[1]: ("test_ci_one", [1, 2])})
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        findings, _, failed = self._second_prompt(tips[1]).partition("Failed command: full CI on GitHub")
        self.assertIn("preserve whitespace", findings)
        self.assertIn("tests/test_note.py::test_ci_one", failed)
        self.assertEqual(len(self._rows(reason="review_rework")), 1)
        self.assertEqual(self._reruns(), [])
        self._assert_one_delivery(tips[2])

    def test_three_red_revisions_stop_for_a_person(self) -> None:
        tips = self._setup_attempts(["one\n", "two\n", "three\n"], ["approve"] * 3)
        self._set_red({tip: (f"test_ci_{number}", [1, 2]) for number, tip in tips.items()})
        proc = self._run_with_verify("r", tips[1], VERIFY)
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertIn("needs_human:", proc.stderr)
        self.assertIn("tests/test_note.py::test_ci_3", proc.stderr)
        self.assertEqual(self._reruns(), list(tips.values()))
        self.assertEqual(len(self._writer_dispatches()), 3)
        self.assertEqual([(pull["head"], pull["state"]) for pull in self._github()["pulls"]], [(EARLY, "closed")])
        self.assertEqual(self._rows(type="accept", node="r-impl"), [])


class EarlyPullRequestStepTests(_FakeGitHubBase, unittest.TestCase):
    """The steps against the same fake, without a driver."""

    def setUp(self) -> None:
        super().setUp()
        self.tip, _ = self._setup_real_stack(branch="workro/r-impl")
        self.child = self._push_child(self.tip, "workro/r-impl-attempt-2")
        self.pauses: list[float] = []
        for patch in (mock.patch.dict(os.environ, PATH=f"{self.stub_bin}{os.pathsep}{os.environ['PATH']}"),
                      mock.patch.object(early_ci, "pause", self.pauses.append)):
            patch.start()
            self.addCleanup(patch.stop)

    def _early(self, *, repo=REPO_KEY, policy=None, allowed=("note.txt",), env=None, **level) -> early_ci.EarlyPullRequest:
        level.setdefault("data_level", "normal")
        return early_ci.EarlyPullRequest(
            {} if env is None else env, policy or policy_docs(repo)[1], repo=repo, base_branch="main", title="task",
            allowed_files=list(allowed), state_dir=str(self.state_dir), writer="r-impl", **level)

    @staticmethod
    def _signed(entries, legacy=None) -> dict:
        """A signed policy of normal repositories, with further keys per entry and in every legacy entry."""
        normal = {"local_only": False, "repo_class": "normal"}
        doc = {"version": 1, "repos": {repo: {**normal, **extra} for repo, extra in entries.items()},
               "legacy_policy": {"repos": {repo: {**normal, **(legacy or {})} for repo in entries}}}
        doc["sha256"] = policy_digest(doc)
        return doc

    def _labels(self) -> list[list[str]]:
        return [pull["labels"] for pull in self._github()["pulls"]]

    def _states(self) -> list[tuple[str, str]]:
        return [(pull["repo"], pull["state"]) for pull in self._github()["pulls"]]

    def _record(self, **row) -> None:
        ledger.Ledger(str(self.state_dir)).append({"node": "r-impl", **row})

    def test_policy_entry_decides_and_not_the_document(self) -> None:
        policy = self._signed({"org-x/product": {"no_self_merge": True}, REPO_KEY: {}})
        for repo in policy["repos"]:
            self._early(repo=repo, policy=policy).before_review(True, self.tip)
        self.assertEqual(self._states(), [(REPO_KEY, "open")])
        for entry in ({REPO_KEY: {"no_self_merge": False}}, {}):
            self.assertFalse(self._early(policy=self._signed(entry)).enabled)
        calls = self._github()["calls"]
        self._record(type="route", placement="agy_cloud")
        self._early(policy=self._signed({REPO_KEY: {"no_self_merge": True}})).stop()
        self.assertEqual(self._github()["calls"], calls)

    def test_switch_is_on_by_default_and_any_other_set_value_turns_it_off(self) -> None:
        self.assertTrue(self._early(env={"WORKRO_CI_OBSERVE": "off"}).enabled)
        for value in ("on", "1", "true", " ON ", "True"):
            self.assertTrue(self._early(env={"WORKRO_EARLY_PR": value}).enabled, value)
        for value in ("off", "0", "false", "", " ", "OFF", "yes", "once", "2", None, 1, True):
            with self.subTest(value=value):
                early = self._early(env={"WORKRO_EARLY_PR": value, "WORKRO_CI_OBSERVE": "once"})
                self.assertFalse(early.enabled)
                early.before_review(True, self.tip)
        self.assertEqual(self._github()["calls"], [])

    def test_only_a_normal_run_in_a_normal_repository_opens_early(self) -> None:
        self.assertTrue(self._early(policy=self._signed({REPO_KEY: {}})).enabled)
        unsigned = policy_docs(REPO_KEY)[1]
        del unsigned["sha256"]
        incomplete = policy_docs(REPO_KEY)[1]
        del incomplete["legacy_policy"]
        incomplete["sha256"] = policy_digest(incomplete)
        policies = {
            "local_only flag": policy_docs(REPO_KEY, local_only=True)[1],
            "local_only class": policy_docs(REPO_KEY, repo_class="local_only")[1],
            "legacy local_only flag": self._signed({REPO_KEY: {}}, {"local_only": True}),
            "phi class": policy_docs(REPO_KEY, repo_class="phi")[1],
            "workro phi class": self._signed({REPO_KEY: {"repo_class": "phi"}}),
            "legacy phi class": self._signed({REPO_KEY: {}}, {"repo_class": "PHI"}),
            "workro phi source": self._signed({REPO_KEY: {"source": "phi"}}),
            "legacy phi source": self._signed({REPO_KEY: {}}, {"source": "phi"}),
            "unsigned": unsigned,
            "incomplete": incomplete,
            "other repository": policy_docs("org-x/other")[1],
        }
        for name, policy in policies.items():
            with self.subTest(policy=name):
                self.assertFalse(self._early(policy=policy).enabled)
        self.assertFalse(early_ci.EarlyPullRequest(
            {}, None, repo=REPO_KEY, base_branch="main", title="task", allowed_files=["note.txt"],
            state_dir=str(self.state_dir), writer="r-impl", data_level="normal").enabled)
        for level in ("local_only", "phi", None, "NORMAL", " normal"):
            with self.subTest(data_level=level):
                self.assertFalse(self._early(data_level=level).enabled)
        early = early_ci.EarlyPullRequest(
            {}, policy_docs(REPO_KEY)[1], repo=REPO_KEY, base_branch="main", title="task", allowed_files=["note.txt"],
            state_dir=str(self.state_dir), writer="r-impl")
        self.assertFalse(early.enabled)
        early.before_review(True, self.tip)
        self.assertEqual(early.deliver("workro/r-impl", self.tip), "workro/r-impl")
        self.assertEqual(self._github()["calls"], [])

    def test_review_labels_stay_once_over_revisions_and_come_off_on_delivery(self) -> None:
        early, body = self._early(), self.tmp / "body.md"
        body.write_text("delivered\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            early.before_review(True, self.tip)
            early.before_review(True, self.tip)
            early.before_review(True, self.child)
            self.assertEqual(self._labels(), [list(early_ci.LABELS)])
            self.assertEqual(early.deliver("workro/r-impl-attempt-2", self.child), EARLY)
            self.assertEqual(len(self._writes("issues/1/labels", "POST")), 3)
            self.assertEqual(self._labels(), [list(early_ci.LABELS)])
            url = self._github()["pulls"][0]["url"]
            early.finish(EARLY, url, body)
            self.assertEqual((self._labels(), self._github()["pulls"][0]["body"]), ([[]], "delivered\n"))
            # A label that is already off answers HTTP 404, which counts as removed.
            early.finish(EARLY, url, body)
            calls = len(self._github()["calls"])
            early.finish("workro/r-impl-attempt-2", url, body)
            self.assertEqual(len(self._github()["calls"]), calls)
        self.assertEqual(err.getvalue(), "")

    def test_finish_never_calls_github_for_an_unreadable_pull_request_number(self) -> None:
        early = self._early()
        early.before_review(True, self.tip)
        calls = self._github()["calls"]
        for url in ("https://github.com/org-x/repo/pull/", "https://github.com/org-x/repo/pull/0", "pull/-1",
                    "pull/1?x", "pull/\u0661", "pull/1 ", None):
            err = io.StringIO()
            with self.subTest(url=url), redirect_stderr(err):
                early.finish(EARLY, url, self.tmp / "body.md")
                self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertEqual(self._github()["calls"], calls)

    def test_missing_labels_are_created_and_set_on_the_second_try(self) -> None:
        self._set_faults("missing_labels", labels=[early_ci.LABELS[1]])
        early, err = self._early(), io.StringIO()
        with redirect_stderr(err):
            early.before_review(True, self.tip)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(early.number, 1)
        self.assertEqual(self._labels(), [list(early_ci.LABELS)])
        self.assertEqual(self._github()["labels"], [early_ci.LABELS[1], early_ci.LABELS[0]])
        self.assertEqual([fields["name"] for fields in self._writes("labels", "POST")], list(early_ci.LABELS))
        self.assertEqual(len(self._writes("issues/1/labels", "POST")), 2)

    def test_label_failure_prints_one_line_and_keeps_the_pull_request(self) -> None:
        self._set_faults("label", "unlabel")
        early, err = self._early(), io.StringIO()
        with redirect_stderr(err):
            early.before_review(True, self.tip)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertIn("label pull request failed:", err.getvalue())
        self.assertEqual((early.number, self._states(), self._labels()), (1, [(REPO_KEY, "open")], [[]]))
        self.assertEqual(early.deliver("workro/r-impl", self.tip), EARLY)
        # A label that cannot be taken off prints one line each and the delivery stands.
        err = io.StringIO()
        with redirect_stderr(err):
            body = self.tmp / "body.md"
            body.write_text("delivered\n", encoding="utf-8")
            early.finish(EARLY, self._github()["pulls"][0]["url"], body)
        self.assertEqual(err.getvalue().count("remove pull request label failed:"), 2)
        self.assertEqual(len(err.getvalue().splitlines()), 2)
        self.assertEqual(self._states(), [(REPO_KEY, "open")])

    def test_draft_pull_request_is_never_reused(self) -> None:
        self._seed_draft(self.tip)
        early, err = self._early(), io.StringIO()
        with redirect_stderr(err):
            early.before_review(True, self.tip)
            self.assertIsNone(early.number)
            self.assertEqual(self._states(), [(REPO_KEY, "open")])
            self.assertEqual(early.deliver("workro/r-impl", self.tip), "workro/r-impl")
        self.assertIsNone(early.number)
        self.assertEqual(err.getvalue().count("open pull request failed: existing pull request is draft"), 2)
        self.assertEqual([(pull["state"], pull["draft"], pull["labels"]) for pull in self._github()["pulls"]],
                         [("closed", True, [])])
        self.assertEqual(self.pauses, [])

    def test_pull_request_with_another_head_is_never_reused(self) -> None:
        early, err = self._early(), io.StringIO()
        early.before_review(True, self.tip)
        self.assertEqual(early.number, 1)
        self._set_faults("stale_head")
        with redirect_stderr(err):
            early.before_review(True, self.tip)
            self.assertIsNone(early.number)
            self.assertEqual(self._states(), [(REPO_KEY, "open")])
            self.assertEqual(self.pauses, [])
            self.assertEqual(early.deliver("workro/r-impl", self.tip), "workro/r-impl")
        self.assertIsNone(early.number)
        self.assertEqual(err.getvalue().count(f"verify pull request head failed: expected {self.tip}, got {'1' * 40}"), 2)
        self.assertEqual(self._states(), [(REPO_KEY, "closed")])
        self.assertEqual(sum(self.pauses), 4)
        self.assertEqual(len(self._writes("issues/1/labels", "POST")), 1)

    def test_late_head_of_the_pull_request_is_seen_on_a_later_try(self) -> None:
        early = self._early()
        early.before_review(True, self.tip)
        self._set_faults("stale_head")
        with mock.patch.object(early_ci, "pause", lambda seconds: (self.pauses.append(seconds), self._set_faults())):
            self.assertEqual(early.deliver("workro/r-impl", self.tip), EARLY)
        self.assertEqual((early.number, self.pauses, self._states()), (1, [1.0], [(REPO_KEY, "open")]))

    def test_unread_branch_stops_the_delivery_and_closes_nothing(self) -> None:
        early = self._early()
        early.before_review(True, self.tip)
        self._set_faults("read")
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(accept.ReviewRejected):
            early.deliver("workro/r-impl", self.tip)
        self.assertIsNone(early.number)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertEqual(self._states(), [(REPO_KEY, "open")])
        self.assertEqual(sum(self.pauses), 4)


    def test_patterns_that_cover_a_workflow_file(self) -> None:
        for pattern in (".github/workflows/ci.yml", ".github/workflows", ".github/**", "**", "**/*.yml",
                        ".github/*/[!a-w]?.yaml", ".github/workflows/nested/*.txt"):
            self.assertTrue(early_ci.covers_workflows(["note.txt", pattern]), pattern)
        self.assertFalse(early_ci.covers_workflows(["src/**", "docs/*.yml", ".github/scripts/**", ".github/labels.yml"]))

    def test_workflow_scope_includes_nested_paths_and_case_insensitive_classes(self) -> None:
        for pattern, filename in ((".github/workflows/[!a-z]*.yml", "1-ci.yml"),
                                  (".github/workflows/release/**", "release/ci.yml"),
                                  (".github/workflows/release/", "release/ci.yml"),
                                  (".GITHUB/*/release/[^a-z0-9]*/**", "release/_build/ci.yml"),
                                  ("**/workflows/**/build/[0-9].yaml", "release/build/1.yaml")):
            with self.subTest(pattern=pattern):
                self.assertTrue(accept.path_within_owned_files(".github/workflows/" + filename, [pattern]))
                self.assertTrue(early_ci.covers_workflows(["note.txt", pattern]))
        self.assertFalse(early_ci.covers_workflows([".github/*", ".github/workflows-other/**", "*/scripts/**"]))

    def test_local_revision_closes_an_earlier_early_pull_request(self) -> None:
        early = self._early()
        early.before_review(False, self.tip)
        self.assertEqual(self._github()["calls"], [])
        self._record(type="route", placement="agy_cloud")
        early.before_review(True, self.tip)
        self.assertEqual(self._states(), [(REPO_KEY, "open")])
        early.before_review(False, self.child)
        self.assertEqual(self._states(), [(REPO_KEY, "closed")])
        self.assertEqual(self._github()["branches"], {EARLY: self.tip})

    def test_delivered_writer_is_never_touched(self) -> None:
        for kind in ("accept", "pr_opened"):
            with self.subTest(kind):
                rows = [{"node": "r-impl", "type": "route", "placement": "agy_cloud"}, {"node": "r-impl", "type": kind}]
                with mock.patch.object(ledger.Ledger, "read_events", return_value=rows):
                    early = self._early()
                    early.before_review(True, self.tip)
                    early.before_review(False, self.tip)
                    early.stop()
        self.assertEqual(self._github()["calls"], [])

    def test_revision_that_is_no_descendant_is_never_forced(self) -> None:
        early = self._early()
        early.before_review(True, self.child)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(early.deliver("workro/r-impl", self.tip), "workro/r-impl")
        self.assertEqual(self._states(), [(REPO_KEY, "closed")])
        self.assertEqual(self._github()["branches"], {EARLY: self.child})
        self.assertEqual({fields["force"] for fields in self._writes("git/refs/", "PATCH")}, {False})
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertEqual(sum(self.pauses), 4)

    def test_move_that_landed_without_an_answer_counts_as_moved(self) -> None:
        early = self._early()
        early.before_review(True, self.tip)
        self._set_faults("lost_answer")
        self.assertEqual(early.deliver("workro/r-impl-attempt-2", self.child), EARLY)
        self.assertEqual(self._states(), [(REPO_KEY, "open")])
        self.assertEqual(len(self._writes("git/refs/", "PATCH")), 1)
        self.assertEqual(self.pauses, [])

    def test_missing_gh_prints_one_line_and_never_raises(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, PATH=str(self.scratch_tmp)), redirect_stderr(err):
            self._early().before_review(True, self.tip)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertIn("read branch failed:", err.getvalue())


class GoDriveSwitchTests(unittest.TestCase):
    def test_go_drive_keeps_the_switch_of_the_operator_and_observes_once(self) -> None:
        from workro import cli, intake_split

        info = mock.Mock(checkout=Path("engine"), commit="c" * 40)
        journal = {"repo": REPO_KEY, "state_dir": "state", "base_sha": "b" * 40, "risk": "normal"}
        for given, expected in (("off", "off"), ("", ""), (None, "on")):
            deps = object.__new__(cli._GoDeps)
            deps.env = {} if given is None else {"WORKRO_EARLY_PR": given}
            done = subprocess.CompletedProcess([], 0, "", "")
            with self.subTest(given=given), \
                    mock.patch.object(cli._GoDeps, "_bind"), \
                    mock.patch.object(cli._GoDeps, "_children_from_ledger", side_effect=[None, []]), \
                    mock.patch.object(cli._GoDeps, "_prepare_launch", return_value=(info, {"WORKRO_EARLY_PR": "on"})), \
                    mock.patch.object(cli._GoDeps, "resume_command", return_value=""), \
                    mock.patch.object(intake_split, "_derive_split_data_level", return_value=("normal", None)), \
                    mock.patch.object(cli, "resolve_config_dir", return_value=Path("config")), \
                    mock.patch.object(cli.subprocess, "run", return_value=done) as run:
                self.assertEqual(deps.drive("r", [], journal), [])
                env = run.call_args.kwargs["env"]
                self.assertEqual((env["WORKRO_CI_OBSERVE"], env["WORKRO_EARLY_PR"]), ("once", expected))


if __name__ == "__main__":
    unittest.main()
