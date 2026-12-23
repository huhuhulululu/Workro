from contextlib import contextmanager, redirect_stderr, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from tests import test_ship
from tests.test_ship import Interrupted
from workro import accept_core, accept_store, entry_ship, notify, ship, signature_request
from workro.accept_policy import HIGH_RISK_REVIEW_ROLES
from workro.deploy_hosts import checked_answer
from workro.ledger import Ledger

REPO, BASE, HEAD, MERGE, LAST = "org/demo", "b" * 40, "c" * 40, "d" * 40, "e" * 40


def pull(merge=None, *, head=HEAD, closed=False):
    return {"head": {"sha": head}, "state": "closed" if closed or merge else "open",
            "merged": bool(merge), "merge_commit_sha": merge}


class EntryShipTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_dir = Path(os.path.realpath(temp.name))
        self.engine = self.run_dir / "engine"
        self.ledger = Ledger(str(self.engine))
        spec = self.run_dir / "spec.json"
        spec.write_text(json.dumps({"allowed_files": ["src/a", "src/b"]}), encoding="utf-8")
        self.child = dict(task="a", child_run="c1", spec=str(spec), pr=7, base_sha=BASE, head=HEAD, risk="normal")
        self.journal = dict(repo=REPO, state_dir=str(self.engine), children=[self.child], deferred=[],
                            merges={}, hosts=[], origin=None)
        self.deps = Mock()
        self.deps.pull.return_value = pull()
        self.deps.request_signature.return_value = {"state": "signed"}
        self.deps.ship.return_value = (0, "")
        self.deps.deploy.return_value = "ok"
        self.deps.resume_command.return_value = "workro resume --run r1"
        self.deps.deploy_command.side_effect = lambda commit: f"deploy {commit}"
        self.deps.notify.side_effect = lambda directory, fields, *_: notify.write_report(directory, fields)

    def review(self, node="c1-rev", *, repo=REPO, head=HEAD, attempt=1, accepted=True):
        path = f"{node}-{attempt}.json"
        (self.engine / path).write_text("{}", encoding="utf-8")
        row = dict(node=node, node_type="review", repo=repo, attempt=attempt, fence=attempt)
        self.ledger.append_many([dict(row, type="submit", status="submitted"),
                                 dict(row, type="receipt", status="completed", exit_code=0, report_path=path)])
        if accepted:
            self.ledger.append(dict(row, type="accept", status="accepted", commit=BASE, sha=head))
        return path

    def phase(self, status, reason):
        count = self.deps.notify.call_count
        deferred = list(self.journal["deferred"])
        result = entry_ship.run(self.run_dir, self.journal, deps=self.deps)
        self.assertEqual(set(result), {"phase", "status", "reason", "next_command", "updates"})
        self.assertEqual((result["phase"], result["status"], result["reason"]), ("ship", status, reason))
        self.assertEqual(set(result["updates"]), {"merges", "hosts"})
        self.assertEqual(self.deps.notify.call_count, count + 1)
        directory, fields, origin, kind = self.deps.notify.call_args.args
        self.assertEqual((directory, origin, kind, fields["reason"]), (self.run_dir, None, "status", reason))
        self.assertEqual(fields["state"], "succeeded" if status == "done" else status)
        self.assertEqual(self.journal["deferred"], deferred)
        return result

    def test_signature_resume_exact_args_and_merge_recovery(self):
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        self.assertEqual(self.phase("waiting", "awaiting_signature")["next_command"], "workro resume --run r1")
        self.deps.ship.assert_not_called()
        self.review(accepted=False)
        verdict = self.review(attempt=2)
        self.deps.pull.side_effect = [pull(), InterruptedError(), pull(MERGE)]
        with self.assertRaises(InterruptedError):  # Process lost after ship merged, before the phase could return.
            entry_ship.run(self.run_dir, self.journal, deps=self.deps)
        result = self.phase("done", "ok")
        self.assertEqual(result["updates"]["merges"], {"7": MERGE})
        self.deps.ship.assert_called_once_with(["--repo", REPO, "--pr", "7", "--head", HEAD,
            "--base-sha", BASE, "--risk", "normal", "--engine-state-dir", str(self.engine),
            "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", verdict])
        self.assertEqual(self.deps.request_signature.call_args_list, [call(REPO, 7, HEAD, "normal")] * 2)
        self.deps.deploy.assert_called_once()

    def test_ship_failure_reconciles_remote_result(self):
        self.review()
        self.deps.ship.return_value = (1, "notice\nworkro-ship: gate_failed\n")
        self.deps.pull.side_effect = [pull(), pull(), pull(), pull(MERGE)]
        self.phase("refused", "ship_refused: workro-ship: gate_failed")
        self.assertIn("workro-ship: gate_failed", (self.run_dir / "report.md").read_text())
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.phase("done", "ok")["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.deps.ship.call_count, 2)

    def test_closed_and_moved_pr(self):
        self.journal["merges"] = {"7": MERGE}
        for pr, reason in [(pull(closed=True), "pr_not_open"), (pull(MERGE, head=LAST), "head_moved")]:
            self.deps.pull.return_value = pr
            self.phase("refused", reason)
        self.deps.request_signature.assert_not_called()
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_signature_refusals(self):
        for state in ("rejected", "signature_request_unverified"):
            self.deps.request_signature.return_value = {"state": state}
            self.phase("refused", state)
        self.deps.ship.assert_not_called()
        self.deps.deploy.assert_not_called()

    def test_review_selection(self):
        self.child["risk"] = "high"
        self.review("c2-rev")
        self.review("c1-rev-verdict-retry", repo="org/other")
        self.review("c1-rev-attempt-3", head=LAST)
        self.review()
        self.review(attempt=2, accepted=False)
        for role in HIGH_RISK_REVIEW_ROLES[:2]:
            self.review(f"c1-rev-{role}")
        self.phase("refused", "missing_verdict_file")
        self.deps.ship.assert_not_called()

    def test_second_child_controls_deployment(self):
        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        self.review("c2-rev")
        self.deps.pull.side_effect = [pull(MERGE), pull(), pull(MERGE), pull(), pull(), pull(MERGE), pull(LAST)]
        self.deps.request_signature.side_effect = [{"state": "awaiting_signature"}, {"state": "signed"}]
        self.assertEqual(self.phase("waiting", "awaiting_signature")["updates"]["merges"], {"7": MERGE})
        self.assertEqual(self.phase("refused", "missing_merge")["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()
        self.assertEqual(self.phase("done", "ok")["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, LAST))

    def test_deploy_results_and_notify_failure(self):
        self.deps.pull.return_value = pull(MERGE)
        self.deps.deploy.return_value = "stops_at_merge"
        self.assertEqual(self.phase("waiting", "deploy_by_hand")["next_command"], f"deploy {MERGE}")
        answer = checked_answer(MERGE, 1, "")

        def refuse(repo, commit, record):
            record("target", answer)
            return answer["reason"]

        self.deps.deploy.side_effect = refuse
        self.assertEqual(self.phase("refused", "host_unconfirmed")["updates"]["hosts"], [dict(name="target", **answer)])
        self.assertIn("release_hash=unknown", (self.run_dir / "report.md").read_text())
        success = dict(answer, ok=True, reason="ok", drift=False, pointer=MERGE,
                       start_check_enforced=True, release_sha256="a" * 64)

        def deploy(repo, commit, record):
            record("target", success)
            return "ok"

        self.deps.deploy.side_effect = deploy
        self.deps.notify.side_effect = RuntimeError("notify down")
        self.phase("done", "ok")
        count = self.deps.deploy.call_count
        self.assertEqual(self.phase("done", "ok")["updates"]["hosts"], [dict(name="target", **success)])
        self.assertEqual(self.deps.deploy.call_count, count)

    def test_interrupted_deployment_requires_reconciliation(self):
        self.deps.pull.return_value = pull(MERGE)
        self.deps.deploy.side_effect = OSError("reply lost")
        self.phase("refused", "deploy_unconfirmed")
        self.phase("refused", "deploy_unconfirmed")
        self.deps.deploy.assert_called_once()

    def test_deferred_skips_deploy_and_refused_child_keeps_resume(self):
        self.journal["deferred"] = ["later"]
        self.deps.pull.return_value = pull(MERGE)
        res = self.phase("done", "wave_merged")
        self.assertEqual(res["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()
        self.deps.deploy_command.assert_not_called()

        self.journal["children"].append(dict(self.child, child_run="c2", task="b", pr=8))
        for side_effect, expected in (
            ([pull(MERGE), pull(closed=True)], "pr_not_open"),
            ([pull(MERGE), pull()], "missing_verdict_file"),
        ):
            self.deps.pull.side_effect = side_effect
            refused = self.phase("refused", expected)
            self.assertEqual(refused["next_command"], "workro resume --run r1")
            self.assertEqual(refused["updates"]["merges"], {"7": MERGE})
        self.deps.deploy.assert_not_called()

    def test_wave_child_engine_state_dir_and_old_journal_fallback(self):
        # Acceptance K: ship reads wave-2 child verdicts from its engine_state_dir; child without it falls back to journal state_dir.
        # One child is signed at a time, so each ships on its own.
        engine_w2 = self.run_dir / "engine-w2"
        engine_w2.mkdir(mode=0o700)
        ledger_w2 = Ledger(str(engine_w2))
        v1 = self.review("c1-rev")
        v2 = "c2-rev-1.json"
        (engine_w2 / v2).write_text("{}", encoding="utf-8")
        row2 = dict(node="c2-rev", node_type="review", repo=REPO, attempt=1, fence=1)
        ledger_w2.append_many([dict(row2, type="submit", status="submitted"),
                               dict(row2, type="receipt", status="completed", exit_code=0, report_path=v2),
                               dict(row2, type="accept", status="accepted", commit=BASE, sha=HEAD)])
        child2 = dict(self.child, child_run="c2", task="b", pr=8, engine_state_dir=str(engine_w2))
        self.journal["children"] = [self.child, child2]
        self.deps.pull.side_effect = [pull(), pull(), pull(MERGE), pull(MERGE), pull(), pull(LAST)]
        self.deps.request_signature.side_effect = [{"state": state} for state in ("signed", "awaiting_signature", "signed")]
        self.phase("waiting", "awaiting_signature")
        result = self.phase("done", "ok")
        self.assertFalse((self.run_dir / "batch.json").exists())
        self.assertEqual(result["updates"]["merges"], {"7": MERGE, "8": LAST})
        self.assertEqual(self.deps.ship.call_args_list, [
            call(["--repo", REPO, "--pr", "7", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                  "--engine-state-dir", str(self.engine), "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", v1]),
            call(["--repo", REPO, "--pr", "8", "--head", HEAD, "--base-sha", BASE, "--risk", "normal",
                  "--engine-state-dir", str(engine_w2), "--allowed-file", "src/a", "--allowed-file", "src/b", "--verdict", v2]),
        ])
        # Negative check: child2 pointing to an empty directory does not pick up verdicts from self.engine.
        empty_w3 = self.run_dir / "engine-w3"
        empty_w3.mkdir(mode=0o700)
        self.journal["children"] = [dict(self.child, engine_state_dir=str(empty_w3))]
        self.deps.pull.side_effect = self.deps.request_signature.side_effect = None
        self.deps.pull.return_value = pull()
        self.phase("refused", "missing_verdict_file")

    def test_refusals_before_a_batch_exists(self):
        # Three children. The middle one refuses the run before anything ships.
        self.review()
        self.journal["children"] = [dict(self.child, pr=pr) for pr in (7, 8, 9)]
        for second, state, reason in ((pull(closed=True), "signed", "pr_not_open"), (pull(head=LAST), "signed", "head_moved"),
                                      (pull(), "rejected", "rejected")):
            with self.subTest(reason=reason):
                self.deps.pull.side_effect = lambda _, pr: second if pr == 8 else pull()
                self.deps.request_signature.side_effect = lambda _, pr, *__: {"state": state if pr == 8 else "signed"}
                self.phase("refused", reason)
        self.deps.ship.assert_not_called()
        self.assertFalse((self.run_dir / "batch.json").exists())

    def test_one_signed_child_before_a_refused_child_still_ships(self):
        self.review()
        self.journal["children"] = [self.child, dict(self.child, pr=8)]
        self.deps.pull.side_effect = [pull(), pull(closed=True), pull(MERGE)]
        self.assertEqual(self.phase("refused", "pr_not_open")["updates"]["merges"], {"7": MERGE})
        self.assertNotIn("--state-dir", self.deps.ship.call_args.args[0])
        self.deps.deploy.assert_not_called()

    def test_child_signed_late_is_deployed_as_the_newest_merge(self):
        self.review()
        self.journal["children"] = [self.child, dict(self.child, pr=8)]
        self.deps.pull.side_effect = [dict(pull(LAST), merged_at="2025-01-02T00:00:00Z"),
                                      dict(pull(MERGE), merged_at="2025-01-01T00:00:00Z")]
        self.phase("done", "ok")
        self.assertEqual(self.deps.deploy.call_args.args[:2], (REPO, LAST))

    def test_unusable_batch_file_is_refused(self):
        for text in ("{", "[]", json.dumps(dict(wave=1, children=[dict(pr=99, head=HEAD)]))):
            (self.run_dir / "batch.json").write_text(text, encoding="utf-8")
            self.phase("refused", "invalid_batch")
        self.deps.pull.assert_not_called()


class Host:
    """The hosted service over a real Git origin. Ship and the signature request run unmodified."""

    def __init__(self, case):
        self.case = case
        self.cli = test_ship.ShipTest()
        case.addCleanup(self.cli.doCleanups)
        self.cli.setUp()
        self.git = self.cli.git_command
        self.base = self.cli.init_real_git()
        self.root = self.cli.root
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.prs, self.runs, self.dispatches, self.merges, self.deploys = {}, {}, [], [], []
        self.argvs, self.posted, self.statuses = [], {}, []
        self.red = set()       # A gate over any of these heads fails.
        self.unsigned = set()
        self.on = lambda event, pr=None: None
        self.next_run = 900
        self.children = []

    def main(self):
        return self.git("rev-parse", "main").decode().strip()

    def tree(self, commit):
        return self.git("rev-parse", f"{commit}^{{tree}}").decode().strip()

    def merged_tree(self, main, heads):
        for head in heads:
            tree = self.cli.git_merge(main, head)
            main = self.cli.git_merge_commit(tree, main, head)
        return tree

    def child(self, pr):
        path = f"src/item{pr}.py"
        self.git("checkout", "-q", "--detach", self.base)
        head = self.cli.git_change(path, f"change {pr}\n", f"change {pr}")
        state, run = self.root / f"engine-{pr}", f"c{pr}"
        diff = self.git("-c", "core.quotepath=off", "diff", "--no-color", "--no-ext-diff", f"{self.base}..{head}")
        digest = hashlib.sha256(diff).hexdigest()
        ledger, node, report = Ledger(str(state)), f"{run}-rev", f"{run}.json"
        binding = dict(repo=REPO, commit=self.base, sha=head, diff_sha256=digest, risk="normal")
        ledger.append(dict(binding, type="accept", node=run, node_type="implement", status="accepted",
                           family="openai", model="gpt-synthetic"))
        verdict = dict(repo=REPO, base=self.base, tip=head, diff_sha256=digest, verdict="approve")
        (state / report).write_text(json.dumps(verdict), encoding="utf-8")
        verdict_digest = accept_core._canonical_sha256(verdict)
        self.case.assertIsNone(accept_store._store_accepted_review_record(
            ledger, node=node, session=node, repo=REPO, base_sha=self.base, tip_sha=head, diff_sha256=digest,
            verdict_doc=verdict, verdict_sha256=verdict_digest, audit_sha256="f" * 64,
            served_family="xai", served_model="grok-synthetic"))
        ledger.append(dict(type="receipt", node_type="review", node=node, status="completed", report_path=report))
        ledger.append(dict(binding, type="accept", node_type="review", node=node, status="accepted",
                           family="xai", model="grok-synthetic", sample_ref=f"verdict:{verdict_digest}"))
        spec = self.root / f"spec-{pr}.json"
        spec.write_text(json.dumps({"allowed_files": [path]}), encoding="utf-8")
        self.prs[pr] = dict(head=head, state="open", merge=None)
        self.children.append(dict(task=f"t{pr}", child_run=run, spec=str(spec), pr=pr, base_sha=self.base, head=head,
                                  risk="normal", engine_state_dir=str(state)))
        return head

    def foreign_commit(self):
        self.git("checkout", "-q", "main")
        self.cli.git_change("foreign.txt", "foreign\n", "foreign")
        self.git("checkout", "-q", "--detach", self.base)

    # The deps seam of entry_ship.

    def pull(self, _repo, pr):
        data = self.prs[pr]
        return dict(number=pr, changed_files=0, head={"sha": data["head"]}, state=data["state"],
                    base={"ref": "main", "repo": {"full_name": REPO}}, merged=bool(data["merge"]),
                    merge_commit_sha=data["merge"])

    def request_signature(self, repo, pr, head, risk):
        with self.environment():
            return signature_request.request_signature(repo, pr, head, risk, ship.Hosted(repo))

    def ship(self, argv):
        self.argvs.append(argv)
        stderr = io.StringIO()
        with self.environment(), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = ship.main([*argv, "--engine", str(self.cli.engine), "--timeout", "0.2", "--poll-interval", "0.01"])
        return code, stderr.getvalue()

    def deploy(self, repo, commit, record):
        self.deploys.append(commit)
        return "ok"

    def resume_command(self):
        return "resume"

    def deploy_command(self, commit):
        return "deploy"

    def notify(self, *_):
        pass

    @contextmanager
    def environment(self):
        env = dict(os.environ, HOME=str(self.cli.home_dir), WORKRO_CONFIG_DIR=str(self.cli.config_dir),
                   WORKRO_DEPLOY_ROOT=str(self.cli.deploy_root))
        with patch.dict(os.environ, env, clear=True), patch.object(subprocess, "run", self.process):
            yield

    # The processes ship starts.

    def process(self, argv, **kwargs):
        args = [str(item) for item in argv]
        if args[0] == "git":
            return self.cli.real_git_run(argv, **kwargs)
        if args[0] == "gh":
            data = self.gh(args[1:], json.loads(kwargs["input"]) if kwargs.get("input") else None)
            return subprocess.CompletedProcess(argv, 0, data if isinstance(data, bytes) else json.dumps(data).encode(), b"")
        self.case.assertEqual(Path(args[0]).name, "merge-pr.sh")
        if "--pre-check-only" in args:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        self.case.assertEqual((args[1:3], args[5]), (["--tier", "normal"], "--run"))
        return self.merge(argv, int(args[3]), args[4], int(args[6]), args[7:])

    def merge(self, argv, pr, head, run, others):
        self.on("before_merge", pr)
        main, data = self.main(), self.prs[pr]
        # The checks merge-pr.sh makes on its own: an open head, a green run and the tree in its own order.
        self.case.assertEqual((data["state"], data["head"], self.runs[run]["conclusion"]), ("open", head, "success"))
        self.case.assertNotIn(pr, self.unsigned)
        self.case.assertEqual(self.merged_tree(main, [head, *others]), self.runs[run]["tree"])
        squash = self.git("commit-tree", self.cli.git_merge(main, head), "-p", main, "-m", f"squash {pr}").decode().strip()
        self.git("update-ref", "refs/heads/main", squash)
        data.update(state="closed", merge=squash)
        self.merges.append(pr)
        self.on("merged", pr)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    def gh(self, args, data):
        if args[:2] == ["run", "download"]:
            (Path(args[args.index("-D") + 1]) / "merge-gate-record").write_text(
                f"{self.runs[int(args[2])]['tree']}\n7 passed in 1.00s\n3 passed in 2.00s\nleak=0\nsuite_seconds=3\n",
                encoding="utf-8")
            return b""
        if args[1] == "graphql":
            return self.graphql(data["variables"])
        if args[1] == "user":
            return {"login": "operator", "type": "User"}
        endpoint = args[1][len(f"repos/{REPO}/"):].split("?")[0]
        parts = endpoint.split("/")
        if endpoint == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.main()}}
        if parts[0] == "pulls":
            return [] if parts[-1] == "files" else self.pull(REPO, int(parts[1]))
        if parts[0] == "commits":
            unsigned = any(self.prs[pr]["head"] == parts[1] for pr in self.unsigned)
            return [] if unsigned else [{"context": "88/review", "state": "success",
                                         "creator": {"login": "reviewer", "type": "User"}}]
        if parts[0] == "statuses":
            self.statuses.append((parts[1], data["state"], data["description"]))
            return data
        if parts[0] == "issues":
            comments = self.posted.setdefault(int(parts[1]), [])
            if data is None:
                return comments
            comments.append(dict(data, id=len(comments) + 1, user={"login": "operator"}))
            return comments[-1]
        if parts[:2] == ["git", "commits"]:
            return {"sha": parts[2], "parents": [{"sha": self.git("rev-parse", f"{parts[2]}^").decode().strip()}],
                    "tree": {"sha": self.tree(parts[2])}}
        if parts[-1] == "dispatches":
            heads, main = data["inputs"]["head_shas"].split(), data["inputs"]["base_sha"]
            self.next_run += 1
            self.dispatches.append(heads)
            self.runs[self.next_run] = dict(
                id=self.next_run, head_sha=main, head_branch="main", run_attempt=1, repository={"full_name": REPO},
                head_repository={"full_name": REPO}, path=".github/workflows/merge-gate.yml", event="workflow_dispatch",
                status="completed", conclusion="failure" if self.red.intersection(heads) else "success",
                tree=self.merged_tree(main, heads))
            return {"workflow_run_id": self.next_run}
        self.case.assertEqual(parts[:2], ["actions", "runs"])
        self.on("gate")
        return self.runs[int(parts[2])]

    def graphql(self, variables):
        if "pr" in variables:
            pr = variables["pr"]
            return {"data": {"repository": {"pullRequest": dict(
                id=str(pr), headRefOid=self.prs[pr]["head"], isInMergeQueue=False, isMergeQueueEnabled=False,
                autoMergeRequest=None)}}}
        head = self.prs[int(variables["prId"])]["head"]
        contexts = {"nodes": self.cli.checks, "pageInfo": {"hasNextPage": False}}
        return {"data": {"node": {"headRefOid": head, "commits": {"nodes": [
            {"commit": {"oid": head, "statusCheckRollup": {"contexts": contexts}}}]}}}}


class EntryShipBatchTests(unittest.TestCase):
    def wave(self, count):
        self.host = Host(self)
        self.heads = [self.host.child(pr) for pr in range(11, 11 + count)]
        self.journal = dict(repo=REPO, state_dir=str(self.host.root / "engine-11"), children=self.host.children,
                            deferred=[], merges={}, hosts=[], origin=None)

    def phase(self, status, reason):
        result = entry_ship.run(self.host.run_dir, self.journal, deps=self.host)
        self.assertEqual((result["status"], result["reason"]), (status, reason))
        self.assertEqual(set(result["updates"]["merges"]), {str(pr) for pr in self.host.merges})
        return result

    def batch(self):
        return json.loads((self.host.run_dir / "batch.json").read_text(encoding="utf-8"))

    def record(self, head):
        path, = (self.host.run_dir / "ship-state").rglob(f"ship-{head}.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def once(self, event, action, pr=None):
        def hook(name, number=None):
            if name == event and pr in (None, number):
                self.host.on = lambda *_: None
                action()

        self.host.on = hook

    def kill(self, event, pr=None):
        def stop():
            raise Interrupted()

        self.once(event, stop, pr)
        with self.assertRaises(Interrupted):
            entry_ship.run(self.host.run_dir, self.journal, deps=self.host)

    def flag(self, argv, name):
        return [argv[index + 1] for index, item in enumerate(argv) if item == name]

    def assert_deployed_once(self, tree=None):
        host = self.host
        self.assertEqual(host.deploys, [host.main()])
        self.assertEqual(host.tree(host.main()), tree or host.runs[host.next_run]["tree"])

    def test_a_three_signed_children_share_one_gate(self):
        self.wave(3)
        host, (one, two, three) = self.host, self.heads
        self.phase("done", "ok")
        self.assertEqual(host.dispatches, [[two, three, one]])
        self.assertEqual(host.merges, [11, 12, 13])
        self.assert_deployed_once(host.runs[901]["tree"])
        self.assertEqual(self.batch()["children"], [dict(pr=11 + i, head=head) for i, head in enumerate(self.heads)])
        self.assertEqual((self.batch()["gate_run"], self.batch()["tree"]), (901, host.runs[901]["tree"]))
        self.assertEqual([self.flag(argv, "--gate-run") for argv in host.argvs], [[], ["901"], ["901"]])
        self.assertEqual([[json.loads(Path(path).read_text())["pr"] for path in self.flag(argv, "--queued")]
                          for argv in host.argvs], [[12, 13], [13], []])
        self.assertEqual({tuple(self.flag(argv, "--state-dir")) for argv in host.argvs}, {(str(host.run_dir / "ship-state"),)})
        # The original claim still names the call that dispatched the run.
        claim, = (host.run_dir / "ship-state").rglob("run-*.json")
        self.assertEqual(json.loads(claim.read_text())["binding"], self.record(one)["binding"])

    def test_b_red_shared_gate_gives_each_child_its_own(self):
        self.wave(3)
        host, (one, two, three) = self.host, self.heads
        host.red = {two}
        self.phase("refused", "ship_refused: workro-ship: gate_failed")
        self.assertEqual(host.dispatches, [[two, three, one], [one], [two], [three]])
        self.assertEqual((host.merges, host.deploys), ([11, 13], []))
        for argv in host.argvs[1:]:
            self.assertEqual((self.flag(argv, "--queued"), self.flag(argv, "--gate-run")), ([], []))
        # The child's own gate passes on a later resume. Its merge is the newest one, and main ends at its tree.
        host.red = set()
        self.phase("done", "ok")
        self.assertEqual((host.dispatches[4:], host.merges), ([[two]], [11, 13, 12]))
        self.assert_deployed_once()

    def test_b_kill_before_the_red_outcome_is_recorded(self):
        self.wave(2)
        self.host.red = {self.heads[1]}
        self.kill("gate")
        self.phase("refused", "ship_refused: workro-ship: gate_failed")
        self.assertEqual(self.host.dispatches, [[self.heads[1], self.heads[0]], [self.heads[0]], [self.heads[1]]])
        self.assertEqual((self.host.merges, self.host.deploys), ([11], []))

    def test_c_kill_after_dispatch_and_between_merges(self):
        for event, pr in (("gate", None), ("before_dispatch_saved", None), ("merged", 11), ("before_merge", 12), ("merged", 13)):
            with self.subTest(event=event, pr=pr):
                self.wave(3)
                if event == "before_dispatch_saved":
                    save = ship.Journal.save

                    def interrupted(journal, **values):
                        if values.get("phase") == "gating":
                            raise Interrupted()
                        save(journal, **values)

                    with patch.object(ship.Journal, "save", interrupted), self.assertRaises(Interrupted):
                        entry_ship.run(self.host.run_dir, self.journal, deps=self.host)
                else:
                    self.kill(event, pr)
                if event == "before_merge":
                    # No answer from the script: the journal stays in merging, as today.
                    self.phase("refused", "ship_refused: workro-ship: merge_unverified")
                    self.assertEqual((len(self.host.dispatches), self.host.merges, self.host.deploys), (1, [11], []))
                    continue
                self.phase("done", "ok")
                self.assertEqual((len(self.host.dispatches), self.host.merges), (1, [11, 12, 13]))
                self.assert_deployed_once()

    def test_c_empty_gate_run_is_recovered_from_the_journal(self):
        self.wave(2)
        self.kill("gate")
        self.assertIsNone(self.batch()["gate_run"])
        self.phase("done", "ok")
        self.assertEqual(self.flag(self.host.argvs[1], "--gate-run"), ["901"])
        self.assertEqual(self.batch()["tree"], self.host.runs[901]["tree"])

    def test_d_foreign_commit_between_merges(self):
        self.wave(3)
        host, (one, two, three) = self.host, self.heads
        ship_call = host.ship

        def ship_then_move(argv):
            answer = ship_call(argv)
            if host.merges == [11] and len(host.dispatches) == 1:
                host.foreign_commit()
            return answer

        host.ship = ship_then_move
        self.phase("done", "ok")
        self.assertEqual(host.dispatches, [[two, three, one], [three, two]])
        self.assertEqual(host.merges, [11, 12, 13])
        self.assertEqual(self.batch()["gate_run"], 902)
        self.assert_deployed_once(host.runs[902]["tree"])

    def test_e_withdrawn_signature_after_the_gate(self):
        for event, pr in (("gate", None), ("merged", 11)):
            with self.subTest(event=event):
                self.wave(3)
                host, (one, _two, three) = self.host, self.heads
                self.once(event, lambda: host.unsigned.add(12), pr)
                self.phase("done", "ok")
                self.assertEqual(host.merges, [11, 13])
                self.assertEqual(host.dispatches[1:], [[three, one]] if event == "gate" else [[three]])
                self.assert_deployed_once()

    def test_e_unread_signature_stops_the_batch(self):
        self.wave(2)
        read, states = self.host.request_signature, [None, None, "api_failed"]
        self.host.request_signature = lambda *args: {"state": states.pop(0) or read(*args)["state"]}
        self.phase("refused", "api_failed")
        self.assertEqual((self.host.merges, self.host.deploys), ([11], []))
        self.host.request_signature = read
        self.phase("done", "ok")
        self.assertEqual(len(self.host.dispatches), 1)

    def test_f_unsigned_child_waits_and_is_not_added(self):
        self.wave(3)
        host = self.host
        host.unsigned.add(11)
        self.phase("waiting", "awaiting_signature")
        self.assertEqual((host.dispatches, host.merges, host.deploys),
                         ([[self.heads[2], self.heads[1]]], [12, 13], []))
        self.phase("waiting", "awaiting_signature")
        host.unsigned.clear()
        before = self.batch()["children"]
        self.phase("done", "ok")
        self.assertEqual((host.merges, self.batch()["children"]), ([12, 13, 11], before))
        for name in ("--state-dir", "--queued", "--gate-run"):
            self.assertNotIn(name, host.argvs[-1])
        self.assert_deployed_once()

    def test_f_signature_during_the_batch_is_not_added(self):
        self.wave(3)
        self.host.unsigned.add(13)
        self.kill("gate")
        self.host.unsigned.clear()
        self.phase("done", "ok")
        self.assertEqual(self.host.dispatches, [[self.heads[1], self.heads[0]], [self.heads[2]]])
        self.assertEqual(self.host.merges, [11, 12, 13])
        self.assert_deployed_once()

    def test_g_busy_lock_reaches_the_entry_reason(self):
        self.wave(2)
        directory = self.host.run_dir / "ship-state" / accept_core._canonical_sha256(REPO)
        directory.mkdir(parents=True)
        with open(directory / "repo.lock", "w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            self.phase("refused", "ship_refused: workro-ship: ship_busy")
        self.assertEqual((self.host.dispatches, self.host.merges), ([], []))
        self.phase("done", "ok")

    def test_h_no_remaining_heads(self):
        def close():
            self.host.prs[12]["state"] = "closed"

        def move():
            self.host.prs[12]["head"] = LAST

        for dropout in (close, move, lambda: self.host.unsigned.add(12)):
            with self.subTest(dropout=dropout):
                self.wave(2)
                self.once("merged", dropout, 11)
                for _ in range(2):
                    self.phase("refused", "no_remaining_heads")
                self.assertEqual((self.host.merges, len(self.host.dispatches), self.host.deploys), ([11], 1, []))

    def test_h_no_remaining_heads_on_separate_gates(self):
        # The own gate of the first child covers main exactly, but the batch still ended short.
        self.wave(2)
        self.host.red = {self.heads[1]}
        self.once("merged", lambda: self.host.unsigned.add(12), 11)
        for _ in range(2):
            self.phase("refused", "no_remaining_heads")
        self.assertEqual((self.host.merges, self.host.deploys), ([11], []))

    def test_h_dropout_while_a_borrowed_gate_is_in_use(self):
        self.wave(3)
        host = self.host
        # The third child drops out while the second one is between its gate check and its merge.
        reads = []

        def hook(event, pr=None):
            if event == "gate" and host.merges == [11]:
                reads.append(event)
                if len(reads) == 2:
                    host.unsigned.add(13)

        host.on = hook
        self.phase("done", "ok")
        self.assertEqual((host.merges, host.dispatches[1:]), ([11, 12], [[self.heads[1]]]))
        self.assert_deployed_once()

    def test_i_named_run_refusals(self):
        for case in ("claim", "workflow", "attempt"):
            with self.subTest(case=case):
                self.wave(2)
                self.kill("merged", 11)
                run = self.host.runs[901]
                if case == "claim":
                    claim, = (self.host.run_dir / "ship-state").rglob("run-901.json")
                    claim.unlink()
                elif case == "workflow":
                    run["path"] = ".github/workflows/other.yml"
                else:
                    run["run_attempt"] = 2
                self.phase("refused", "ship_refused: workro-ship: run_binding_mismatch")
                self.assertEqual((len(self.host.dispatches), self.host.merges, self.host.deploys), (1, [11], []))

    def test_i_red_or_foreign_named_run_dispatches_a_new_gate(self):
        for case in ("red", "other_head"):
            with self.subTest(case=case):
                self.wave(2)
                self.kill("merged", 11)
                if case == "red":
                    self.host.runs[901]["conclusion"] = "failure"
                else:
                    claim, = (self.host.run_dir / "ship-state").rglob("run-901.json")
                    record = json.loads(claim.read_text())
                    record["binding"]["heads"] = [self.heads[0]]
                    claim.write_text(json.dumps(record))
                self.phase("done", "ok")
                self.assertEqual(self.host.dispatches[1:], [[self.heads[1]]])

    def test_deferred_wave_and_the_next_wave_have_their_own_batches(self):
        self.wave(2)
        self.journal["deferred"] = ["later"]
        self.phase("done", "wave_merged")
        self.assertEqual(self.host.deploys, [])
        self.host.base = self.host.main()
        self.heads += [self.host.child(pr) for pr in (13, 14)]
        self.journal.update(deferred=[], wave=2)
        self.phase("done", "ok")
        self.assertEqual(self.host.dispatches[1:], [[self.heads[3], self.heads[2]]])
        self.assertEqual([child["pr"] for child in self.batch()["children"]], [13, 14])
        self.assert_deployed_once()

    def test_unverified_last_squash_is_not_deployed(self):
        self.wave(2)
        self.kill("merged", 12)
        tree = self.host.tree
        self.host.tree = lambda commit: BASE
        self.phase("refused", "ship_refused: workro-ship: merge_tree_mismatch")
        self.host.tree = tree
        self.assertEqual(self.host.deploys, [])
        self.phase("done", "ok")
        self.assertEqual((self.host.merges, len(self.host.deploys)), ([11, 12], 1))

    def test_nothing_ships_after_the_deployment_was_decided(self):
        self.wave(3)
        self.once("merged", lambda: self.host.unsigned.add(12), 11)
        self.host.deploy = Mock(side_effect=Interrupted())
        with self.assertRaises(Interrupted):
            entry_ship.run(self.host.run_dir, self.journal, deps=self.host)
        self.host.unsigned.clear()
        self.phase("refused", "deploy_unconfirmed")
        self.assertEqual(self.host.merges, [11, 13])
        self.host.deploy.assert_called_once()
