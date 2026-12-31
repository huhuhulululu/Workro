"""Item 358 C1b, using the shared verifier's CLI and git fixtures."""
import json
import unittest

from tests import test_s2_signatures as fixtures
from workro import automerge

GATE = fixtures.GATE
PROTECTED = "protected/"
NOTICE = "high-tier-paths absent: path tiers are off"
PLACES = ("ship", "merge-pr", "verify", "merge")


def file(name, status="added", **extra):
    return dict(filename=name, status=status, **extra)


def signatures(blind=False):
    names = ["88/review", "88/blind"] if blind else ["88/review"]
    return [fixtures._st(name, "success", "reviewer") for name in names]


def git(gate, *args):
    return fixtures._run_git(gate.src, gate.home, *args)


def commit(gate):
    git(gate, "commit", "-q", "-m", "change")
    gate.target_commit = git(gate, "rev-parse", "HEAD")
    return gate.target_commit


def stage(gate, name, *, mode="100644", oid=None):
    oid = oid or git(gate, "rev-parse", "HEAD:README.md")
    git(gate, "update-index", "--add", "--cacheinfo", mode, oid, name)


def install(directory, entries):
    if entries is not None:
        fixtures._write_600(directory / "high-tier-paths", entries + "\n")


class PathTierTests(unittest.TestCase):
    def ship(self, tier, rows, blind, entries):
        cli = fixtures.test_ship.ShipTestBase()
        self.addCleanup(cli.doCleanups)
        cli.setUp()
        if tier != cli.task["risk"]:
            cli.task = cli.evidence(7, fixtures.test_ship.HEAD, tier)
        cli.pr_files[7] = rows
        cli.head_statuses = {cli.task["head"]: signatures(blind)}
        install(cli.deploy_root / "state/deploy-main", entries)
        return cli

    def deploy(self, entries=PROTECTED):
        gate = fixtures._DeployGateHarness(self)
        install(gate.gate_state, entries)
        return gate

    def run_at(self, place, rows, *, tier="normal", entries=PROTECTED, blind=False):
        if place == "ship":
            cli = self.ship(tier, rows, blind, entries)
            result = cli.invoke()
            if result.returncode:
                self.assertEqual(cli.dispatches, [])
            return result, cli.gh_requests
        if place == "merge-pr":
            gate = fixtures._MergePrHarness(self)
            install(gate.gate_state, entries)
            gate.state["files"] = rows
            gate.state["statuses_by_head"][gate.head] = signatures(blind)
            return gate.run("--tier", tier)
        gate = self.deploy(entries)
        gate.state["files"] = rows
        gate.state["statuses_by_head"][fixtures.HEAD_A] = signatures(blind)
        if place == "merge":
            return gate.merge()
        fixtures._write_600(gate.gate_state / "last-deployed", gate.target_commit)
        for row in rows:
            stage(gate, row["filename"])
        result = gate.verify(target=commit(gate))
        return result, [json.loads(line) for line in gate.calls_log.read_text().splitlines()]

    def outcome(self, result, reason=None):
        output = result.stdout + result.stderr
        if reason is None:
            self.assertEqual(result.returncode, 0, output)
        else:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertRegex(output, r"\b" + reason + r"\b")

    def test_m01_listed_directory(self):
        for place in PLACES:
            for blind in (False, True):
                with self.subTest(place=place, blind=blind):
                    result, _ = self.run_at(place, [file("protected/new")], blind=blind)
                    self.outcome(result, None if blind else "blind_not_success")

    def test_m02_outside(self):
        for place in PLACES:
            with self.subTest(place=place):
                result, _ = self.run_at(place, [file("outside")])
                self.outcome(result)

    def test_m03_caller_high(self):
        for place in PLACES[:2]:
            with self.subTest(place=place):
                result, _ = self.run_at(place, [file("outside")], tier="high")
                self.outcome(result, "blind_not_success")
                if place == "merge-pr":
                    self.assertIn("tier=high reason=merge_pr_tier_option", result.stdout)

    def test_m04_rename(self):
        for old, new in (("protected/item", "out"), ("out", "protected/item")):
            with self.subTest(old=old, new=new):
                result, _ = self.run_at("merge", [file(new, "renamed", previous_filename=old)])
                self.outcome(result, "blind_not_success")
            with self.subTest(git_old=old, git_new=new):
                gate = self.deploy()
                stage(gate, old)
                fixtures._write_600(gate.gate_state / "last-deployed", commit(gate))
                git(gate, "update-index", "--force-remove", "--", old)
                stage(gate, new)
                git(gate, "config", "diff.renames", "true")
                self.outcome(gate.verify(target=commit(gate)), "blind_not_success")

    def test_m05_deletion(self):
        with self.subTest(source="API"):
            result, _ = self.run_at("merge", [file("protected/item", "removed")])
            self.outcome(result, "blind_not_success")
        gate = self.deploy()
        stage(gate, "protected/item")
        fixtures._write_600(gate.gate_state / "last-deployed", commit(gate))
        git(gate, "update-index", "--force-remove", "--", "protected/item")
        with self.subTest(source="git"):
            self.outcome(gate.verify(target=commit(gate)), "blind_not_success")

    def test_m06_normalization(self):
        for entry, name in (("Case", "cASE"), ("caf\xe9", "cafe\u0301"), ("Straße", "STRASSE")):
            with self.subTest(entry=entry, name=name):
                result, _ = self.run_at("merge", [file(name)], entries=entry)
                self.outcome(result, "blind_not_success")
                for path in (entry, name):
                    self.assertEqual(GATE._norm_nfc(path), automerge._norm_nfc(path))

    def test_m07_entry_boundaries(self):
        for entry, name, high in (("item", "items", False), ("item", "item/child", False),
                                  ("dir/", "directory", False), ("dir/", "dir", True)):
            with self.subTest(entry=entry, name=name):
                result, _ = self.run_at("merge", [file(name)], entries=entry)
                self.outcome(result, "blind_not_success" if high else None)

    def test_m09_invalid_policy(self):
        gate = self.deploy(None)
        gate.state["files"] = [file("protected/item")]
        path = gate.gate_state / "high-tier-paths"
        bad = ["one" + c + "two" for c in "*?[]{}!\\"]
        bad += ["/path", "~dir/path", " path", "path ", "dir//path", "dir//", "dir/./path", "dir/../path"]
        cases = [(entry, 2) for entry in bad]
        cases += [("\ufeffprotected/", 1), ("\u200bprotected/", 2), ("one\rtwo", 2), ("\ufeff# comment", 1)]
        for entry, line_no in cases:
            with self.subTest(entry=entry, line_no=line_no):
                lines = ["good"]
                lines.insert(line_no - 1, entry)
                fixtures._write_600(path, "\n".join(lines) + "\n")
                result, _ = gate.merge()
                self.outcome(result, "high_tier_paths_invalid")
                self.assertIn(f"high-tier-paths line {line_no}: invalid path", result.stderr)
        for kind in ("empty", "comments", "mode", "symlink"):
            with self.subTest(kind=kind):
                fixtures._write_600(path, {"empty": "", "comments": "# comment\n\n"}.get(kind, "good\n"))
                if kind == "mode":
                    path.chmod(0o644)
                if kind == "symlink":
                    path.rename(path.with_suffix(".real"))
                    path.symlink_to(path.with_suffix(".real"))
                result, _ = gate.merge()
                self.outcome(result, "high_tier_paths_invalid")

    def test_m10_second_page(self):
        rows = [file(str(i)) for i in range(100)] + [file("protected/new")]
        for place in ("ship", "merge-pr", "merge"):
            with self.subTest(place=place):
                result, _ = self.run_at(place, rows)
                self.outcome(result, "blind_not_success")

    def test_m11_incomplete_files(self):
        gate = self.deploy()
        hundred = [file(str(i)) for i in range(100)]
        for label, count, rows, failure in (
            ("count", 3, [file("a"), file("b")], None), ("duplicate", 2, [file("a"), file("a")], None),
            ("bad name", 1, [file(None)], None), ("missing old name", 1, [file("new", "renamed")], None),
            ("malformed row", 1, [None], None), ("page failure", 101, hundred, 2), ("API cap", 3001, [], None),
        ):
            with self.subTest(label=label):
                gate.state.update(files=rows, changed_files=count, failed_files_page=failure)
                result, calls = gate.merge()
                self.outcome(result, "changed_files_incomplete")
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in calls))

    def test_m12_git_diff(self):
        for label, name, high in (("newline", "outside\nprotected/file", False),
                                  ("unicode", "protected/é", True), ("bytes", "protected/\udcff", True),
                                  ("mode", "protected/tool", True), ("gitlink", "protected/module", True)):
            with self.subTest(label=label):
                gate = self.deploy()
                for key, value in (("diff.renames", "true"), ("diff.ignoreSubmodules", "all"), ("core.quotePath", "true")):
                    git(gate, "config", key, value)
                if label in ("mode", "gitlink"):
                    stage(gate, name, mode="160000" if label == "gitlink" else "100644",
                          oid=gate.base_commit if label == "gitlink" else None)
                    commit(gate)
                fixtures._write_600(gate.gate_state / "last-deployed", gate.target_commit)
                if label == "gitlink":
                    stage(gate, name, mode="160000", oid=gate.target_commit)
                else:
                    stage(gate, name, mode="100755" if label == "mode" else "100644")
                result = gate.verify(target=commit(gate))
                self.outcome(result, "blind_not_success" if high else None)

    def test_m13_shallow(self):
        gate = self.deploy("normal.txt")
        full = gate.src
        cursor = gate.gate_state / "last-deployed"
        shallow = gate.root / "shallow"
        git(gate, "clone", "--no-local", "--depth=1", str(full), str(shallow))
        gate.src = shallow
        with self.subTest(cursor="missing commit"):
            self.outcome(gate.verify(), "deploy_history_incomplete")
        cursor.unlink()
        for directory, reason in ((shallow, "commit_parent_unavailable"), (full, "blind_not_success")):
            with self.subTest(directory=directory.name):
                gate.src = directory
                self.outcome(gate.verify(), reason)

    def test_m14_absent(self):
        for place, requests in zip(PLACES, (27, 5, 3, 4)):
            with self.subTest(place=place):
                result, calls = self.run_at(place, [file("protected/new")], entries=None)
                self.outcome(result)
                self.assertEqual(len(calls), requests, [c[:2] for c in calls])
                self.assertEqual((result.stdout + result.stderr).count(NOTICE), 1)

    def test_first_policy_entry_and_raw_row_count(self):
        for place in ("merge-pr", "merge", "verify"):
            with self.subTest(place=place):
                rows = [file("other"), file("protected/Name"), file("protected/name")]
                result, _ = self.run_at(place, rows, entries="# comment\n\nPrOteCtEd/\nother", blind=True)
                self.outcome(result)
                self.assertIn("tier=high reason=PrOteCtEd/", result.stdout)

    def test_ship_path_snapshot(self):
        cli = self.ship("normal", [file("protected/item")], False, "outside")
        cli.on_comment = lambda: install(cli.deploy_root / "state/deploy-main", PROTECTED)
        self.outcome(cli.invoke())

    def test_m15_required_review(self):
        for place in ("verify", "merge"):
            for signed, match, review in ((True, False, None), (True, True, None), (True, False, "88/review"),
                                           (True, False, "88/ReViEw"), (False, False, None)):
                with self.subTest(place=place, signed=signed, match=match, review=review):
                    gate = self.deploy("normal.txt" if match else None)
                    gate.state["files"] = [file("normal.txt")]
                    contexts = ["--review-context=workro/review"]
                    statuses = [fixtures._st("workro/review", "success", "operator")]
                    if signed:
                        fixtures._write_600(gate.gate_state / "trusted-signers", "reviewer\n")
                    if review:
                        contexts.append("--review-context=" + review)
                    if match or review:
                        statuses.extend(signatures(match))
                    gate.state["statuses_by_head"][fixtures.HEAD_A] = statuses
                    result = gate.verify(*contexts) if place == "verify" else gate.merge(*contexts)[0]
                    invalid = signed and review is None
                    self.outcome(result, "required_review_missing" if invalid else None)
                    if invalid:
                        self.assertEqual(gate.calls_log.read_text(), "")

    def test_m16_unrelated_creator(self):
        policy = GATE.SignaturePolicy(frozenset({"operator"}), frozenset({"reviewer"}))
        for fields in ({}, {"creator": None}, {"creator": "malformed"}):
            with self.subTest(fields=fields):
                GATE.verify_head_signatures(repo=fixtures.REPO, pr_num=7, head_sha=fixtures.HEAD_A, policy=policy,
                                            merger_login="operator", statuses=[dict(context="ci/build", **fields), *signatures()])

    def test_m17_older_commit(self):
        gate = self.deploy("normal.txt")
        older = gate.target_commit
        stage(gate, "outside")
        commit(gate)
        # The fixture serves the latest PR by default. Give the older commit its own PR and head.
        pr = dict(number=8, merged=True, merged_at="merged", merge_commit_sha=older, merged_by=gate.state["user"],
                  head={"sha": fixtures.OLD_HEAD}, base={"ref": "main", "repo": {"full_name": fixtures.REPO}})
        prefix = "repos/" + fixtures.REPO
        gate.state["responses"] = {f"{prefix}/commits/{older}/pulls": [pr], f"{prefix}/pulls/8": pr}
        gate.state["statuses_by_head"][fixtures.OLD_HEAD] = signatures()
        result = gate.verify()
        self.outcome(result, "blind_not_success")
        self.assertIn("PR #8", result.stderr)

    def test_m18_batch(self):
        for blind in (False, True):
            with self.subTest(queued_blind=blind):
                cli = self.ship("normal", [file("outside")], False, PROTECTED)
                cli.pr_files[6] = [file("protected/item")]
                cli.head_statuses[fixtures.test_ship.QUEUED] = signatures(blind)
                cli.gate_tree = fixtures.test_ship.BATCH
                result = cli.invoke(queue=True)
                self.outcome(result, None if blind else "blind_not_success")
                if blind:
                    self.assertEqual(cli.merge_tiers, ["normal"])
                else:
                    self.assertEqual(cli.dispatches, [])
        with self.subTest(batch_merge=True):
            gate = fixtures._MergePrHarness(self)
            install(gate.gate_state, PROTECTED)
            seed = gate.root / "seed"
            def seed_git(*args):
                return fixtures._run_git(seed, gate.home, *args)
            seed_git("checkout", "-q", "-b", "queued", "main")
            (seed / "protected").mkdir()
            (seed / "protected/item").write_text("queued")
            seed_git("add", ".")
            seed_git("commit", "-qm", "queued")
            queued = seed_git("rev-parse", "HEAD")
            seed_git("push", "-q", "origin", "queued")
            seed_git("merge", "--no-commit", "--no-ff", "feature")
            lines = gate.gate_file.read_text().splitlines()
            gate.gate_file.write_text("\n".join([seed_git("write-tree"), *lines[1:], ""]))
            gate.state["files"] = [file("feature.txt")]
            result, _ = gate.run("--tier", "normal", batch=(queued,))
            self.outcome(result)
            self.assertIn("tier=normal reason=no_path_match", result.stdout)

    def test_m19_latest_unlisted_failure(self):
        gate = self.deploy(None)
        fixtures._write_600(gate.gate_state / "trusted-signers", "reviewer\n")
        gate.state["statuses_by_head"][fixtures.HEAD_A] = [fixtures._st("88/review", "failure", "other"), *signatures()]
        result = gate.verify()
        self.assertEqual(result.returncode, 3)
        self.assertIn("failure", result.stderr)

    def test_m20_pr_changed_while_reading_files(self):
        for field in ("head", "changed_files"):
            with self.subTest(field=field):
                rows = [file(str(i)) for i in range(101)]
                cli = self.ship("normal", rows, False, PROTECTED)
                gh = cli.gh

                def change_after_last_page(args, payload):
                    response = gh(args, payload)
                    if args[1].endswith("/pulls/7/files?per_page=100&page=2"):
                        if field == "head":
                            cli.prs[7] = fixtures.OLD_HEAD
                        else:
                            cli.pr_files[7] = rows + [file("extra")]
                    return response

                cli.gh = change_after_last_page
                result = cli.invoke()
                self.outcome(result, "changed_files_incomplete")
                self.assertIn("PR #7: PR changed while reading files", result.stderr)
                self.assertEqual(cli.dispatches, [])
