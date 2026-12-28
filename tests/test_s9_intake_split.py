"""Acceptance tests for ``workro split`` (intake splitting through a canned decompose reply)."""

from __future__ import annotations

import contextlib
import copy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.cli_harness import write_synthetic_repo_policy
from tests.replay_helpers import load_replay_fixture
from tests.test_orca_remote import _valid_orca_dict
from tests.test_plan_check_emit import REAL_PAIRS, REPO_ROOT
from tests.synthetic_shapes import linux_home_path, mail_address, tilde_home_path
from workro import cli, dispatch, entry, host_reservations, intake_split, ledger, plan_check, policy, route

_GIT_READ_ONLY = frozenset({"rev-parse", "ls-tree", "ls-files", "cat-file"})


def _git_env(home: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "HOME": home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    })
    return env


_DECISION = {"placement": "local", "lane_id": "fixture-lane", "agent": "fixture-agent", "model": "fixture-model", "effort": "high"}
_NORMAL_DATA = {"repo_class": "normal", "task_local_only": False, "no_model_read": []}


def _diagnose_route_fixture():
    """R2 replay config with diagnose ratings and a registered build stage (synthetic)."""
    base = copy.deepcopy(load_replay_fixture("R2"))
    base["snapshot"]["taken_at"] = datetime.now(timezone.utc).isoformat()
    config = base["config"]
    config["lanes"]["stages"].append({"name": "build", "placement_constraint": "any"})
    for rating in list(config["routing"]["ratings"]):
        diag = copy.deepcopy(rating)
        diag["id"] = "diag-" + rating["id"]
        diag["task_type"] = "diagnose"
        config["routing"]["ratings"].append(diag)
    return config, base["snapshot"]


_CUT_SENTENCES = (
    "Cut the goal into the smallest tasks that can each be reviewed and merged alone.",
    "Use depends_on only where the evidence is a real producer and consumer, never for convenience or reading order.",
    "Keep one task when a cut would make two tasks edit the same file.",
    "Each verify command is one plain command: no shell syntax, no pipe, no redirect, no command chain.",
)
_OVERLAP_SENTENCES = (
    "Unlisted companion tests emit a non-blocking advisory warning on stderr during plan and scope checks.",
    "Only the files a task lists in allowed_files, and its generated artifacts, count for the overlap of two tasks.",
    "A test that a task merely reaches through an import never counts, also when another task lists that test.",
    "Two unordered tasks that list the same file are refused as file_overlap.",
    "Under workro go, a task without prerequisites starts at once from main, without the changes of the other tasks.",
    "A task with prerequisites starts only after each of them is written, reviewed, merged and, where Workro deploys, deployed.",
)
_TITLE_SENTENCE = "Each title is one short Chinese line that says what changes, with identifiers in their original form."


_FIXTURE_FILES = {
    "src/pkg/__init__.py": "",
    "src/pkg/alpha.py": "def alpha():\n    return 1\n",
    "src/pkg/beta.py": "def beta():\n    return 2\n",
    "src/pkg/shared.py": "def shared_helper():\n    return 3\n",
    "tests/test_alpha.py": "import unittest\n",
    "tests/test_beta.py": "import unittest\n",
}


def _task(task_id: str, allowed: list, prompt: str = None, depends_on: list = None) -> dict:
    return {
        "id": task_id,
        "title": f"Update {task_id}",
        "task_prompt": prompt or f"Change the {task_id} module and its unit test only.",
        "allowed_files": allowed,
        "verify": [f"PYTHONPATH=src python3 -B -m unittest tests.test_{task_id}"],
        "risk": "small",
        "est_lines": 40,
        "depends_on": depends_on or [],
    }


def _sensitive_values() -> dict:
    return {
        "abs_path": linux_home_path("synth-op", "proj"),
        "tilde_path": tilde_home_path(".config", "workro", "cfg"),
        "email": mail_address("synth-op", "example.invalid"),
        "secret_sk": "sk" + "-" + "a" * 20,
    }


class IntakeSplitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="workro-split-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.repo = self.root / "repo"
        home = self.root / "home"
        home.mkdir()
        env = _git_env(str(home))

        def git(*args: str) -> str:
            return subprocess.run(["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", *args], env=env, check=True, capture_output=True, text=True).stdout

        git("init", "-q", str(self.repo))
        for rel, content in _FIXTURE_FILES.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", str(self.repo), "add", "--", *sorted(_FIXTURE_FILES))
        git("-C", str(self.repo), "commit", "-q", "-m", "fixture")
        self.base = git("-C", str(self.repo), "rev-parse", "HEAD").strip()
        self.goal = self.root / "goal.md"
        self.goal.write_text(
            "# Goal\n\nUpdate alpha and beta independently.\n\n"
            "Keep the module interfaces unchanged.\n"
            "The project uses Python and unittest.\n",
            encoding="utf-8",
        )
        self.out = self.root / "out"
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        write_synthetic_repo_policy(
            self.config_dir,
            "example/repo",
            entry={"local_only": False, "repo_class": "normal"},
            extra_repos={str(self.repo): {"local_only": True, "repo_class": "normal"}},
        )
        patcher = mock.patch.dict(os.environ, {"WORKRO_CONFIG_DIR": str(self.config_dir), "WORKRO_STATE_DIR": str(self.root / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []
        self.routed = []

    def _source(self, plan, revision=None) -> callable:
        replies = iter((plan, revision if revision is not None else plan))

        def source(brief, node, decision):
            self.calls.append((brief, dict(node), dict(decision)))
            reply = next(replies)
            return reply if isinstance(reply, str) else "```json\n" + json.dumps(reply) + "\n```\n"
        return source

    def _route(self, decision=_DECISION) -> callable:
        def route_fn(node):
            self.routed.append(dict(node))
            return dict(decision)
        return route_fn

    def _split(self, plan, *, revision=None, route_fn="default", extra=(), base_sha=None):
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(self.goal), "--repo", str(self.repo), "--base-sha", base_sha or self.base, "--out", str(self.out), *extra]
        kwargs = {} if plan is None else {"split_reply_source": self._source(plan, revision)}
        if route_fn is not None:
            kwargs["split_route_fn"] = self._route() if route_fn == "default" else route_fn
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def _out_entries(self) -> list:
        return sorted(p.name for p in self.out.iterdir()) if self.out.exists() else []

    def _write_repo_policy(self, entry: dict, *, legacy_entry: dict | None = None) -> None:
        doc = {"version": 1, "repos": {"example/repo": entry}, "legacy_policy_path": "legacy.json"}
        doc["sha256"] = policy.policy_digest(doc)
        legacy = {"repos": {"example/repo": entry if legacy_entry is None else legacy_entry}}
        for name, value in (("repo-policy.json", doc), ("legacy.json", legacy)):
            (self.config_dir / name).write_text(json.dumps(value), encoding="utf-8")

    def _replay_policy_plan(self, **fields):
        plan = {"tasks": [
            {**_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]), **fields},
            {**_task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]), **fields},
        ]}
        reply = self.root / "reply.json"
        reply.write_text(json.dumps(plan), encoding="utf-8")
        return self._split(None, extra=["--repo-id", "example/repo", "--reply-file", str(reply)])

    def test_replayed_plan_cannot_override_normal_data_level(self) -> None:
        self._write_repo_policy({"local_only": False, "repo_class": "normal"})
        code, out, err = self._replay_policy_plan(data_level="local_only", placement_constraint="host:local")
        self.assertFalse(self.out.exists())
        self.assertEqual(code, 1, err)
        refusal = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(refusal["kind"], "data_level_policy_mismatch")
        self.assertIn("alpha", refusal["finding"])
        self.assertIn("'local_only'", refusal["finding"])
        self.assertIn("'normal'", refusal["finding"])

    def test_replayed_plan_agrees_with_normal_policy(self) -> None:
        self._write_repo_policy({"local_only": False, "repo_class": "normal"})
        code, _, err = self._replay_policy_plan(data_level="normal")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
        for task_id in ("alpha", "beta"):
            spec = json.loads((self.out / f"{task_id}.json").read_text(encoding="utf-8"))
            self.assertEqual(spec["data_level"], "normal")
            self.assertNotIn("placement_constraint", spec)

    def test_replayed_plan_inherits_normal_policy_when_fields_are_omitted(self) -> None:
        self._write_repo_policy({"local_only": False})
        code, _, err = self._replay_policy_plan()
        self.assertEqual(code, 0, err)
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual(spec["data_level"], "normal")
        self.assertNotIn("placement_constraint", spec)

    def test_replayed_plan_cannot_add_placement_to_normal_policy(self) -> None:
        self._write_repo_policy({"local_only": False, "repo_class": "normal"})
        code, out, err = self._replay_policy_plan(data_level="normal", placement_constraint="host:local")
        self.assertEqual(code, 1, err)
        refusal = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(refusal["kind"], "placement_constraint_policy_mismatch")
        self.assertIn("alpha", refusal["finding"])
        self.assertIn("'host:local'", refusal["finding"])
        self.assertFalse(self.out.exists())

    def test_replayed_plan_uses_legacy_policy_restriction(self) -> None:
        self._write_repo_policy({"local_only": False}, legacy_entry={"local_only": True})
        code, _, err = self._replay_policy_plan(placement_constraint="local_only")
        self.assertEqual(code, 0, err)
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual(spec["data_level"], "local_only")
        self.assertEqual(spec["placement_constraint"], "host:local")

        # Legacy repo_class=phi now yields the no-model stop before routing or reply.
        self.out = self.root / "out-phi"
        self.routed.clear()
        self.calls.clear()
        self._write_repo_policy({"local_only": False}, legacy_entry={"local_only": True, "repo_class": "phi"})
        code_phi, out_phi, err_phi = self._replay_policy_plan()
        self.assertEqual(code_phi, 1, err_phi)
        self.assertEqual(json.loads(out_phi.strip().splitlines()[-1])["kind"], "data_level_phi_no_model")
        self.assertEqual(self.routed, [])
        self.assertEqual(self.calls, [])
        self.assertFalse(self.out.exists())

    def test_s1_two_disjoint_tasks_emit_two_checked_specs(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        code, out, err = self._split(plan)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md", "beta.json", "beta.md"])
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        self.assertEqual(sorted(Path(p).name for p in payload["task_specs"]), ["alpha.json", "beta.json"])
        specs = [str(self.out / "alpha.json"), str(self.out / "beta.json")]
        with contextlib.redirect_stdout(io.StringIO()) as checked:
            self.assertEqual(plan_check.main(["--plan", *specs]), 0)
        self.assertTrue(json.loads(checked.getvalue())["ok"])
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual(spec["task_file"], "alpha.md")
        self.assertEqual(spec["allowed_files"], ["src/pkg/alpha.py", "tests/test_alpha.py"])
        self.assertEqual(spec["data_level"], "local_only")
        self.assertEqual(spec["placement_constraint"], "host:local")
        self.assertIn("Change the alpha module", (self.out / "alpha.md").read_text(encoding="utf-8"))
        # The diagnose node is routed first; the reply call gets the brief, node and decision.
        self.assertEqual(len(self.routed), 1)
        routed = self.routed[0]
        self.assertEqual(routed["type"], "diagnose")
        self.assertEqual(routed["stages"], [{"name": "build"}])
        self.assertFalse({"lane", "lane_id", "agent", "model", "account", "base_sha"} & set(routed))
        self.assertEqual(len(self.calls), 1)
        brief, node, decision = self.calls[0]
        self.assertIn("# Decompose a task", brief)
        self.assertIn("Omit `data_level` and `placement_constraint` from each task.", brief)
        self.assertIn("Update alpha and beta independently.", brief)
        self.assertIn(self.base, brief)
        self.assertEqual(node, routed)
        self.assertEqual(decision, _DECISION)

    def test_s2_unordered_shared_file_refuses_with_file_overlap(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "src/pkg/shared.py"]),
            _task("beta", ["src/pkg/beta.py", "src/pkg/shared.py"]),
        ]}
        self.out.mkdir()
        code, out, err = self._split(plan)
        self.assertNotEqual(code, 0)
        self.assertIn("file_overlap", err)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["kind"], "file_overlap")
        self.assertEqual(self._out_entries(), [])

    def test_real_module_pairs_are_accepted_by_split(self) -> None:
        self.repo = REPO_ROOT
        base = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        for index, pair in enumerate(REAL_PAIRS):
            with self.subTest(pair=pair):
                self.out = self.root / f"out-pair-{index}"
                plan = {"tasks": [_task(f"t{n}", list(files)) for n, files in enumerate(pair)]}
                code, _, err = self._split(plan, base_sha=base, extra=["--repo-id", "example/repo"])
                self.assertEqual(code, 0, err)
                self.assertEqual(self._out_entries(), ["t0.json", "t0.md", "t1.json", "t1.md"])

    def test_listed_test_file_counts_only_between_unordered_tasks(self) -> None:
        shared = "tests/test_pair.py"
        self.base = self._commit_extra_file(shared, "from pkg import alpha, beta\n")
        alpha = {**_task("alpha", ["src/pkg/alpha.py", shared]), "owned_interfaces": ["api.alpha"]}
        beta = _task("beta", ["src/pkg/beta.py", shared])
        root = {**_task("root", ["src/pkg/shared.py"]), "owned_interfaces": ["api.root"]}

        def after(task: dict, producer: str) -> dict:
            ref = f"api.{producer}"
            edge = {"id": producer, "evidence": {"kind": "interface", "ref": ref}}
            return {**task, "imports": [ref], "depends_on": [edge]}

        with mock.patch.object(dispatch, "validate_batch_specs") as validate_wave:
            for tasks in ([alpha, beta], [root, after(alpha, "root"), after(beta, "root")]):
                with self.subTest(refused=len(tasks)):
                    code, out, err = self._split({"tasks": tasks})
                    self.assertEqual(code, 1, err)
                    self.assertEqual(json.loads(out.strip().splitlines()[-1])["kind"], "file_overlap")
                    self.assertFalse(self.out.exists())
            validate_wave.assert_not_called()
        listed_by_one = [_task("alpha", ["src/pkg/alpha.py"]), _task("beta", [shared])]
        for name, tasks in (("ordered", [alpha, after(beta, "alpha")]), ("listed-by-one", listed_by_one)):
            with self.subTest(accepted=name):
                self.out = self.root / f"out-{name}"
                code, _, err = self._split({"tasks": tasks})
                self.assertEqual(code, 0, err)
                self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md", "beta.json", "beta.md"])

    def test_skill_and_empty_skill_brief_state_the_cut_rules(self) -> None:
        goal = "Update alpha and beta. This is one task. Do not split it further."
        skill = intake_split.load_skill_text()
        brief = intake_split.build_brief("", goal, repo="example/repo", base_sha=self.base)
        for sentence in _CUT_SENTENCES:
            self.assertIn(sentence, skill)
            self.assertIn(sentence, brief)
        for text in (skill, brief):
            self.assertNotIn("A goal that says it is one task stays one task.", text)
        for sentence in (*_OVERLAP_SENTENCES, _TITLE_SENTENCE):
            self.assertIn(sentence, skill)
        self.assertNotIn("still fails hard", skill)
        self.assertNotIn("unlock as soon as", skill)
        self.assertNotIn("accepted commit as base", skill)
        self.assertTrue(brief.endswith(f"# Goal\n\n{goal}\n"))
        # The original goal is preserved and a two-task reply is allowed.
        self.goal.write_text(goal, encoding="utf-8")
        code, _, err = self._split({"tasks": [_task("alpha", ["src/pkg/alpha.py"]), _task("beta", ["src/pkg/beta.py"])]})
        self.assertEqual(code, 0, err)
        self.assertIn(goal, self.calls[0][0])

    def test_skill_example_plan_emits_with_chinese_titles(self) -> None:
        skill = intake_split.load_skill_text()
        docs = [json.loads(part.split("\n```", 1)[0]) for part in skill.split("```json\n")[1:]]
        plan, = [doc for doc in docs if isinstance(doc.get("tasks"), list)]
        self.assertEqual(len(plan_check.emit_task_specs(plan, self.out)), 2)
        titles = ["新增独立的 config_lint 检查", "说明 config_lint.check 的用法"]
        self.assertEqual([task["title"] for task in plan["tasks"]], titles)
        self.assertEqual([doc["title"] for doc in docs if "tasks" not in doc], titles[:1])
        for old in ("Add a standalone config linter", "Document the config linter"):
            self.assertNotIn(old, skill)

    def test_s3_scope_finding_refuses_and_writes_nothing(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"], prompt="Inline `shared_helper` into alpha."),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        code, out, err = self._split(plan)
        self.assertNotEqual(code, 0)
        self.assertIn("scope check refused task", err)
        self.assertIn("shared_helper", err)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["kind"], "scope")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("ref shared_helper: src/pkg/shared.py", self.calls[1][0])
        self.assertFalse(self.out.exists())

    def test_overlap_and_scope_findings_share_one_revision(self) -> None:
        bad = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "src/pkg/shared.py"], prompt="Update `beta` only."),
            _task("beta", ["src/pkg/beta.py", "src/pkg/shared.py"]),
        ]}
        fixed = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        code, _, err = self._split(bad, revision=fixed)
        self.assertEqual((code, len(self.calls)), (0, 2), err)
        revision_brief = self.calls[1][0]
        self.assertIn("file_overlap", revision_brief)
        self.assertIn("ref beta", revision_brief)
        self.assertEqual(err.splitlines()[0], "split plan refused (file_overlap), asking for one revision")

    def test_scope_check_skips_tasks_without_the_right_form(self) -> None:
        good = _task("alpha", ["src/pkg/alpha.py"], prompt="Update `beta` only.")
        malformed = [dict(good, id=task_id) for task_id in ("bad id", "a/b", " alpha ", "a..b", "", 7)]
        malformed += [dict(good, task_prompt=f"{good['task_prompt']}{tail}") for tail in ("\x00", "\ud800")]
        malformed += [dict(good, allowed_files=files) for files in ([], "src", ["../a.py"], ["src/pkg/alpha.py", 1])]
        for task in malformed:
            with self.subTest(task=task):
                self.calls.clear()
                code, out, _ = self._split({"tasks": [task]})
                refusal = json.loads(out.splitlines()[-1])
                self.assertEqual((code, refusal["kind"], len(self.calls)), (1, "plan_check", 2))
                self.assertNotIn("ref beta", refusal["finding"])
                # A well-formed neighbour is still checked.
                self.calls.clear()
                _, out, _ = self._split({"tasks": [task, dict(good, id="other", allowed_files=["src/pkg/shared.py"])]})
                refusal = json.loads(out.splitlines()[-1])
                self.assertEqual((refusal["kind"], refusal["finding"].count("ref beta")), ("plan_check", 1))

    def test_an_unverified_scope_does_not_hide_the_plan_check(self) -> None:
        bad = {"tasks": [dict(_task("alpha", ["src/pkg/alpha.py"]), verify=[])]}
        unverified = intake_split.SplitRefused("scope_unverified", "git failed")
        with mock.patch.object(intake_split, "_check_scope", side_effect=[unverified, None, None]):
            code, _, err = self._split(bad, revision={"tasks": [_task("alpha", ["src/pkg/alpha.py"])]})
        self.assertEqual((code, len(self.calls)), (0, 2), err)
        self.assertIn("Finding (plan_check): plan_check: alpha: verify", self.calls[1][0])
        self.assertIn("git failed", self.calls[1][0])

    def test_a_reply_without_plan_json_is_repaired_by_the_revision(self) -> None:
        good = {"tasks": [_task("alpha", ["src/pkg/alpha.py"])]}
        for reply, finding in (("not plan json", "decompose reply is not one plan JSON object"),
                               ("[" * 100000 + "]" * 100000, "plan JSON is too deeply nested")):
            with self.subTest(finding=finding):
                self.calls.clear()
                self.out = self.root / f"out-{len(finding)}"
                code, _, err = self._split(reply, revision=good)
                self.assertEqual((code, len(self.calls)), (0, 2), err)
                self.assertIn(f"Finding (invalid_plan_reply): {finding}\n", self.calls[1][0])
                self.assertIn("return the complete corrected plan JSON", self.calls[1][0])

    def test_a_kept_order_with_verify_auto_needs_a_unittest_command(self) -> None:
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts/leak_scan.py").write_text("", encoding="utf-8")
        for files, kept in (("src/pkg/alpha.py, tests/test_alpha.py", True), ("src/pkg/alpha.py", False)):
            with self.subTest(files=files):
                self.out = self.root / f"out-{kept}"
                self.goal.write_text(f"Tier: normal. Repo: example/repo.\nAllowed files: {files}\nVerify: auto", encoding="utf-8")
                task = _task("alpha", ["src/pkg/alpha.py"])
                code, _, err = self._split({"tasks": [task]}, extra=["--repo-id", "example/repo"])
                self.assertEqual((code, err), (0, ""))
                spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
                derived = ["PYTHONPATH=src python3 -B -m unittest tests.test_alpha", "python3 scripts/leak_scan.py"]
                self.assertEqual(spec["verify"], derived if kept else task["verify"])

    def test_a_listed_path_raises_a_small_order(self) -> None:
        self._write_high_risk_paths(["src/pkg/alpha.py"])
        order = intake_split.parse_order(
            b"Tier: small. Repo: example/repo.\nAllowed files: src/pkg/alpha.py\nVerify: make a\nSize: about 40 lines",
            repo_id="example/repo", risk="small")
        paths, _ = self._publish_order(order)
        self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["risk"], "high")

    def test_model_must_supply_commands_when_the_auto_order_has_no_tests(self) -> None:
        self.goal.write_text("Tier: normal. Repo: example/repo.\nAllowed files: src/pkg/alpha.py\nVerify: auto", encoding="utf-8")
        task = _task("alpha", ["src/pkg/alpha.py"])
        # Even an executable named auto on PATH cannot turn the sentinel into a command.
        program = self.root / "auto"
        program.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        program.chmod(0o700)
        for index, verify in enumerate(("auto", ["auto"], ["echo ok", "MODE=test 'auto'"])):
            with self.subTest(verify=verify):
                self.calls.clear()
                self.out = self.root / f"out-{index}"
                with mock.patch.dict(os.environ, {"PATH": os.pathsep.join((str(self.root), os.environ["PATH"]))}):
                    code, _, err = self._split({"tasks": [dict(task, verify=verify)]}, revision={"tasks": [task]},
                                               extra=["--repo-id", "example/repo"])
                self.assertEqual((code, len(self.calls)), (0, 2), err)
                self.assertEqual(json.loads((self.out / "alpha.json").read_bytes())["verify"], task["verify"])

    def test_revise_rejected_verify_command_on_the_same_route(self) -> None:
        task = _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"])
        bad = {"tasks": [dict(task, verify=["make test | cat"])]}
        code, _, err = self._split(bad, revision={"tasks": [task]})
        self.assertEqual(code, 0, err)
        self.assertEqual(err.splitlines(), ["split plan refused (plan_check), asking for one revision"])
        (first, node, decision), (second, next_node, next_decision) = self.calls
        self.assertEqual(self.routed, [node])
        self.assertEqual((next_node, next_decision), (node, decision))
        self.assertTrue(second.startswith(first))
        finding, refused = second[len(first):].split("Refused plan:\n")
        self.assertIn("alpha: verify command at position 1 rejected", finding)
        self.assertEqual(json.loads(refused), bad)
        self.assertEqual(json.loads((self.out / "alpha.json").read_bytes())["verify"], task["verify"])

    def test_second_refusal_reports_only_the_revised_plan_finding(self) -> None:
        task = _task("alpha", ["src/pkg/alpha.py"])
        bad = {"tasks": [dict(task, data_level="normal")]}
        revision = {"tasks": [dict(task, task_prompt="Update `beta`.")]}
        code, out, err = self._split(bad, revision=revision)
        self.assertEqual((code, len(self.calls), self._out_entries()), (1, 2, []))
        self.assertIn("data_level_policy_mismatch", err.splitlines()[0])
        self.assertIn("Repository policy requires 'local_only'", self.calls[1][0])
        result = json.loads(out.splitlines()[-1])
        self.assertEqual(result["kind"], "scope")
        self.assertIn("ref beta: src/pkg/beta.py", result["finding"])
        self.assertNotIn("data_level", result["finding"])

    def test_no_route_refuses_before_reply_and_writes_nothing(self) -> None:
        plan = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"])]}
        code, out, err = self._split(plan, route_fn=self._route({"placement": None, "reason": "no_capacity"}))
        self.assertNotEqual(code, 0)
        self.assertIn("no_capacity", err)
        self.assertEqual(json.loads(out.strip().splitlines()[-1])["kind"], "no_decompose_route")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.out.exists())

    def test_repo_id_names_the_routed_repo(self) -> None:
        plan = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"])]}
        code, _, err = self._split(plan, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.routed[0]["repo"], "example/repo")

    def test_default_route_fn_uses_existing_routing_on_success_path(self) -> None:
        config, snapshot = _diagnose_route_fixture()
        plan = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"])]}
        with mock.patch.object(cli, "load_config", return_value=config), \
                mock.patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                mock.patch.object(cli.readings, "snapshot", return_value=snapshot), \
                mock.patch.object(cli, "route_node", wraps=cli.route_node) as routed:
            code, _, err = self._split(plan, route_fn=None, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        self.assertEqual(routed.call_count, 1)
        self.assertEqual(routed.call_args.args[0]["type"], "diagnose")
        _, _, decision = self.calls[0]
        self.assertEqual(decision["placement"], "local")
        self.assertEqual(decision["lane_id"], "grok-local")
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md"])

    def test_decompose_node_is_a_valid_egress_routing_node(self) -> None:
        node = {**intake_split.decompose_node("example/repo"), "data_level": "normal", "data": dict(_NORMAL_DATA)}
        lanes = json.loads((Path(__file__).resolve().parents[1] / "config" / "lanes.json").read_text(encoding="utf-8"))
        self.assertEqual(route._resolve_stage_constraint(node, lanes), (None, "any"))
        facts = route.parse_node_egress(node, lanes)
        self.assertIsNotNone(facts)
        self.assertEqual((facts.repo, facts.stage), ("example/repo", "build"))
        bad = {**node, "placement_constraint": "any"}
        self.assertIsNone(route.parse_node_egress(bad, lanes))

    def _placement_constraint_route_fixture(self):
        config, snapshot = _diagnose_route_fixture()
        config["orca_remote"] = _valid_orca_dict(enabled=True, agents=["codex"])
        ratings = config["routing"]["ratings"]
        for rating in ratings:
            if rating.get("task_type") == "diagnose" and rating.get("agent") == "grok":
                rating["priority"] = 0
            elif rating.get("task_type") == "diagnose":
                rating["priority"] = 1
        lanes = config["lanes"]["lanes"]
        grok_local = next(lane for lane in lanes if lane["id"] == "grok-local")
        codex_local = {**grok_local, "id": "codex-local", "agent": "codex", "account_lane": "codex"}
        codex_remote = {**codex_local, "id": "codex-remote", "placement": "remote-a"}
        config["lanes"]["lanes"] = [grok_local, codex_local, codex_remote]
        snapshot = copy.deepcopy(snapshot)
        snapshot["remote_load"] = {
            "host": "remote-a", "state": "ok", "load_1m": 0,
            "taken_at": snapshot["taken_at"], "reason": None,
        }
        snapshot["key_allow"].append(
            {"key": codex_local["key"], "account": "acct-a3", "model": "gpt-5.4", "allowed": True},
        )
        node = {**intake_split.decompose_node("example/repo"), "data_level": "normal", "data": dict(_NORMAL_DATA)}
        return config, snapshot, node

    def _patched_split_route(self, config, snapshot):
        route_fn = cli._split_route_fn(None, None)
        patches = (
            mock.patch.object(cli, "load_config", return_value=config),
            mock.patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()),
            mock.patch.object(cli.readings, "snapshot", return_value=snapshot),
        )
        return route_fn, patches

    def test_decompose_node_placement_constraint_routes_local_only(self) -> None:
        config, snapshot, node = self._placement_constraint_route_fixture()
        route_fn, patches = self._patched_split_route(config, snapshot)
        node_free = {key: value for key, value in node.items() if key != "placement_constraint"}
        with patches[0], patches[1], patches[2]:
            self.assertEqual(route_fn(node_free)["lane_id"], "codex-remote")
            self.assertEqual(route_fn(node)["lane_id"], "grok-local")

        config_no_grok, snapshot_no_grok, node = self._placement_constraint_route_fixture()
        config_no_grok["lanes"]["lanes"] = [lane for lane in config_no_grok["lanes"]["lanes"] if lane["id"] != "grok-local"]
        route_fn, patches = self._patched_split_route(config_no_grok, snapshot_no_grok)
        node_free = {key: value for key, value in node.items() if key != "placement_constraint"}
        with patches[0], patches[1], patches[2]:
            self.assertEqual(route_fn(node_free)["lane_id"], "codex-remote")
            self.assertEqual(route_fn(node)["lane_id"], "codex-local")

        config_remote_only, snapshot_remote_only, node = self._placement_constraint_route_fixture()
        config_remote_only["lanes"]["lanes"] = [
            lane for lane in config_remote_only["lanes"]["lanes"] if lane["id"] == "codex-remote"
        ]
        route_fn, patches = self._patched_split_route(config_remote_only, snapshot_remote_only)
        with patches[0], patches[1], patches[2]:
            self.assertIsNone(route_fn(node).get("placement"))

        now = snapshot["taken_at"]
        refused = route.route(node, config_remote_only, snapshot_remote_only, now)
        self.assertEqual(refused["reason"], "unknown_placement_constraint")
        self.assertEqual(
            [(row["cand"], row["reason"]) for row in refused["excluded"]],
            [("host:local", "unknown_placement_constraint")],
        )
        routed = route.route(node, config, snapshot, now, placement_constraint="any")
        self.assertEqual(routed["lane_id"], "codex-remote")

    def _route_with_waits(self, readings, disk=lambda: None):
        """Route on a virtual clock; the last reading repeats. Return the answer, pauses, and snapshot count."""
        config, snapshot, node = self._placement_constraint_route_fixture()
        snapshots, now, pauses = [], [0.0], []

        def take_snapshot(**_kwargs):
            workers, procs, state = readings[min(len(snapshots), len(readings) - 1)]
            local = {"active_workers": workers, "external_procs": procs, "state": state}
            snapshots.append({**snapshot, "taken_at": datetime.now(timezone.utc).isoformat(), "local": local})
            return snapshots[-1]

        def sleep(seconds):
            pauses.append(seconds)
            now[0] += seconds

        route_fn = cli._split_route_fn(None, None, clock=lambda: now[0], sleep=sleep)
        with mock.patch.object(cli, "load_config", return_value=config), \
                mock.patch.object(cli.keyallow, "make_key_allow_provider", return_value=object()), \
                mock.patch.object(cli.readings, "snapshot", side_effect=take_snapshot), \
                mock.patch.object(route.local_disk, "local_disk_exclusion", side_effect=disk):
            return route_fn(node), pauses, len(snapshots)

    def test_split_route_waits_for_a_local_seat(self) -> None:
        full = (99, 0, "exhausted")
        result, pauses, tries = self._route_with_waits([full, full, (0, 0, "enough")])
        self.assertEqual((result["placement"], pauses, tries), ("local", [10, 10], 3), result)

    def test_split_route_waits_for_local_disk(self) -> None:
        low = route.LOCAL_DISK_LOW_REASON
        result, pauses, tries = self._route_with_waits([(0, 0, "enough")], disk=[low, low, None])
        self.assertEqual((result["placement"], pauses, tries), ("local", [10, 10], 3), result)

    def test_split_route_wait_ends_at_the_limit(self) -> None:
        result, pauses, _ = self._route_with_waits([(99, 0, "exhausted")])
        self.assertEqual((result.get("placement"), result["reason"]), (None, "no_legal_candidate"))
        self.assertIn("local_busy", [row["reason"] for row in result["excluded"]])
        self.assertEqual(sum(pauses), 1800)

    def test_split_route_does_not_wait_for_an_unreadable_reading(self) -> None:
        result, pauses, tries = self._route_with_waits([(None, None, "unknown")])
        self.assertEqual((result["reason"], pauses, tries), ("no_legal_candidate", [], 1))

    def test_without_reply_routes_then_refuses_without_launching(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(self.goal), "--repo", str(self.repo), "--base-sha", self.base, "--out", str(self.out)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, split_route_fn=self._route())
        self.assertNotEqual(code, 0)
        self.assertEqual(len(self.routed), 1)
        self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1])["kind"], "missing_exec_config")
        self.assertIn("local-exec.json", err.getvalue())
        self.assertFalse(self.out.exists())

    def test_reply_file_is_used_after_routing(self) -> None:
        reply = self.root / "reply.json"
        reply.write_text(json.dumps({"tasks": [_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"])]}), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        argv = ["split", str(self.goal), "--repo", str(self.repo), "--base-sha", self.base, "--out", str(self.out), "--reply-file", str(reply)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, split_route_fn=self._route())
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(self.routed), 1)
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md"])

    def _assert_isolated_run(self) -> None:
        plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"]),
            _task("beta", ["src/pkg/beta.py", "tests/test_beta.py"]),
        ]}
        real_popen = subprocess.Popen
        spawned = []

        def recording_popen(args, *a, **kw):
            spawned.append(list(args) if isinstance(args, (list, tuple)) else [args])
            return real_popen(args, *a, **kw)

        def forbidden(*a, **kw):
            raise AssertionError(f"unexpected process start: {a!r}")

        with mock.patch("subprocess.Popen", side_effect=recording_popen), \
                mock.patch("os.system", side_effect=forbidden), \
                mock.patch("os.posix_spawn", side_effect=forbidden), \
                mock.patch("os.fork", side_effect=forbidden):
            code, _, err = self._split(plan)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 1)
        # Only the read-only git object reads of the scope check run; no worker, run or writer.
        for argv in spawned:
            self.assertEqual(os.path.basename(str(argv[0])), "git", argv)
            sub = next(arg for arg in argv[1:] if not arg.startswith("-") and arg != str(self.repo) and os.path.realpath(arg) != str(self.repo))
            self.assertIn(sub, _GIT_READ_ONLY, argv)
        self.assertFalse(host_reservations.lock_path(self.config_dir).exists())
        self.assertFalse((self.root / "state").exists())

    def test_s4_registry_absent_stays_absent(self) -> None:
        registry = host_reservations.registry_path(self.config_dir)
        self._assert_isolated_run()
        self.assertFalse(registry.exists())

    def test_s4_registry_present_is_byte_identical(self) -> None:
        registry = host_reservations.registry_path(self.config_dir)
        registry.write_bytes(b'{"entries": [], "synthetic": true}\n')
        before = registry.read_bytes()
        before_stat = registry.stat()
        self._assert_isolated_run()
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual(registry.stat().st_mtime_ns, before_stat.st_mtime_ns)

    def _commit_extra_file(self, rel: str, content: str) -> str:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        env = _git_env(str(self.root / "home"))
        base_cmd = ["git", "-c", "gc.auto=0", "-c", "user.useConfigOnly=false", "-c", "user.email=", "-C", str(self.repo)]
        subprocess.run([*base_cmd, "add", "--", rel], env=env, check=True, capture_output=True, text=True)
        subprocess.run([*base_cmd, "commit", "-q", "-m", f"add {rel}"], env=env, check=True, capture_output=True, text=True)
        return subprocess.run([*base_cmd, "rev-parse", "HEAD"], env=env, check=True, capture_output=True, text=True).stdout.strip()

    def test_brief_with_empty_skill_states_backtick_scope_rule_and_omit_sentence(self) -> None:
        brief = intake_split.build_brief("", "Update alpha only.", repo="example/repo", base_sha=self.base)
        self.assertIn("Omit `data_level` and `placement_constraint` from each task.", brief)
        self.assertIn("a name wrapped in backticks means a symbol that the task changes in every file that uses it", brief)
        self.assertIn("outside allowed_files", brief)
        self.assertIn("Write every other name and every ordinary word without backticks.", brief)
        skill_text = intake_split.load_skill_text()
        self.assertIn("a name wrapped in backticks\nmeans a symbol that the task changes in every file that uses it", skill_text)
        self.assertIn("Write\nevery other name and every ordinary word without backticks.", skill_text)
        for token in ("HEAD", "status", "checkout", "updates", "wave", "base_sha"):
            self.assertNotIn(f"`{token}`", brief)
            self.assertNotIn(f"`{token}`", skill_text)

    def test_backticked_ordinary_words_refuse_and_plain_words_pass(self) -> None:
        tokens = ("HEAD", "status", "checkout", "updates", "wave", "base_sha", "shared_helper")
        new_base = self._commit_extra_file("src/pkg/outside_tokens.py", "TOKENS = " + repr(tokens) + "\n")
        allowed = ["src/pkg/alpha.py", "tests/test_alpha.py"]
        backticked = " ".join(f"`{word}`" for word in tokens)
        prompt = f"Review {backticked} while updating alpha."
        code, out, err = self._split({"tasks": [_task("alpha", allowed, prompt=prompt)]}, base_sha=new_base)
        self.assertNotEqual(code, 0)
        ref_lines = {line.strip().split(":", 1)[0]: line for line in err.splitlines() if line.startswith("  ref ")}
        for word in tokens:
            self.assertIn(f"ref {word}", ref_lines)
            self.assertIn("src/pkg/outside_tokens.py", ref_lines[f"ref {word}"])
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload["kind"], "scope")
        self.assertFalse(self.out.exists())

        plain_prompt = prompt.replace("`", "")
        code_ok, _, err_ok = self._split({"tasks": [_task("alpha", allowed, prompt=plain_prompt)]}, base_sha=new_base)
        self.assertEqual(code_ok, 0, err_ok)
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md"])

    def test_backticked_symbol_inside_allowed_passes_and_outside_refuses(self) -> None:
        allowed = ["src/pkg/alpha.py", "tests/test_alpha.py"]
        code, _, err = self._split({"tasks": [_task("alpha", allowed, prompt="Update `alpha` and its unit test.")]})
        self.assertEqual(code, 0, err)
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md"])

        for sym in ("beta", "shared_helper"):
            self.out = self.root / f"out-{sym}"
            code_bad, out_bad, _ = self._split({"tasks": [_task("alpha", allowed, prompt=f"Update `{sym}` only.")]})
            self.assertNotEqual(code_bad, 0)
            self.assertEqual(json.loads(out_bad.strip().splitlines()[-1])["kind"], "scope")
            self.assertFalse(self.out.exists())

    def test_scope_refusal_format_remediation_line_and_json_keys(self) -> None:
        allowed = ["src/pkg/alpha.py", "tests/test_alpha.py"]
        prompt = "Update `beta` and `shared_helper` inside alpha."
        code, out, err = self._split({"tasks": [_task("alpha", allowed, prompt=prompt)]})
        self.assertNotEqual(code, 0)
        remediation = "write the word without backticks when the task does not change that symbol, or add the files to allowed_files"
        note = "The parsed plan failed validation. A new go run is needed."
        self.assertIn("alpha: scope check refused task; outside references:", err)
        self.assertIn("  ref beta: src/pkg/beta.py", err)
        self.assertIn("  ref shared_helper: src/pkg/shared.py", err)
        self.assertEqual(err.count(remediation), 1)
        self.assertIn(note, err)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(sorted(payload.keys()), ["finding", "kind", "note", "ok"])
        self.assertIs(payload["ok"], False)
        self.assertEqual(payload["kind"], "scope")
        self.assertEqual(payload["note"], note)
        self.assertEqual(payload["finding"].count(remediation), 1)
        self.assertEqual(payload["finding"].splitlines()[-1], remediation)

    def test_other_refusal_kinds_keep_existing_messages_and_json_keys(self) -> None:
        note = "The parsed plan failed validation. A new go run is needed."
        overlap_plan = {"tasks": [
            _task("alpha", ["src/pkg/alpha.py", "src/pkg/shared.py"]),
            _task("beta", ["src/pkg/beta.py", "src/pkg/shared.py"]),
        ]}
        code, out, err = self._split(overlap_plan)
        self.assertNotEqual(code, 0)
        self.assertEqual(err.strip().splitlines(), [
            "split plan refused (file_overlap), asking for one revision",
            "split refused (file_overlap): plan_check: batch conflict: file_overlap between nodes 'alpha' and 'beta' ('src/pkg/shared.py', 'src/pkg/shared.py') without dependency ordering",
            note,
        ])
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload["kind"], "file_overlap")
        self.assertEqual(sorted(payload.keys()), ["finding", "kind", "note", "ok"])

        simple_plan = {"tasks": [_task("alpha", ["src/pkg/alpha.py", "tests/test_alpha.py"])]}
        code_nr, out_nr, err_nr = self._split(simple_plan, route_fn=self._route({"placement": None, "reason": "no_capacity"}))
        self.assertNotEqual(code_nr, 0)
        self.assertEqual(err_nr.strip(), "split refused (no_decompose_route): no diagnose route for the decompose worker: no_capacity")
        payload_nr = json.loads(out_nr.strip().splitlines()[-1])
        self.assertEqual(payload_nr["kind"], "no_decompose_route")
        self.assertEqual(sorted(payload_nr.keys()), ["finding", "kind", "ok"])

        self.calls.clear()
        code_ip, out_ip, err_ip = self._split("not plan json")
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual(code_ip, 0)
        self.assertEqual(err_ip.strip().splitlines(), [
            "split plan refused (invalid_plan_reply), asking for one revision",
            "split refused (invalid_plan_reply): decompose reply is not one plan JSON object",
        ])
        payload_ip = json.loads(out_ip.strip().splitlines()[-1])
        self.assertEqual(payload_ip["kind"], "invalid_plan_reply")
        self.assertEqual(sorted(payload_ip.keys()), ["finding", "kind", "ok"])

    def _assert_values_absent(self, *texts: str) -> None:
        for kind, value in _sensitive_values().items():
            for text in texts:
                # A plain assertNotIn would print the value on failure.
                self.assertFalse(value in text, f"{kind} value leaked")

    def test_split_refuses_each_sensitive_verify_line_and_matches_ledger(self) -> None:
        values = _sensitive_values()
        self.goal.write_text("\n".join((
            "This is one task. Do not split it.",
            "Tier: normal. Repo: example/repo.",
            "Allowed files: src/pkg/alpha.py",
            *(f"Verify: cat {value}" for value in values.values()),
        )), encoding="utf-8")
        code, out, err = self._split({"tasks": [_task("alpha", ["src/pkg/alpha.py"])]})
        self.assertEqual(code, 1, err)
        self.assertFalse(self.out.exists())
        self.assertEqual((self.calls, self.routed), ([], []))
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload["kind"], "sensitive_verify_line")
        self.assertTrue(payload["finding"].startswith("plan_check:"))
        self.assertIn("line 4 (abs_path), line 5 (tilde_path), line 6 (email), line 7 (secret_sk).", payload["finding"])
        self.assertIn("Take the sensitive value out", payload["finding"])
        self.assertIn("command name on PATH or a path relative to the repository", payload["finding"])
        self._assert_values_absent(out, err)
        for kind, value in values.items():
            with self.subTest(kind=kind):
                graph = json.dumps({"verify": [f"cat {value}"]})
                with self.assertRaisesRegex(ledger.LedgerError, rf"sensitive value \({kind}\) rejected in field 'graph'"):
                    ledger.validate_event({"type": "handover", "node": "order", "graph": graph})

    def test_other_lines_do_not_trigger_sensitive_verify_refusal(self) -> None:
        values = _sensitive_values().values()
        self.goal.write_text("\n".join((
            *(f"Prose mentions {value} here." for value in values),
            *(f"{indent}Verify: cat {value}" for indent in (" ", "\t") for value in values),
            "Allowed files: " + ", ".join(("src/pkg/alpha.py", *values)),
            "Verify: PYTHONPATH=src python3 -B -m unittest tests.test_alpha",
            "Verify: cat \u4e2d" + tilde_home_path("safe", "path"),
            "Prose\rVerify: cat " + tilde_home_path("cfg") + "\r\nMore prose.",
        )), encoding="utf-8")
        code, _, err = self._split({"tasks": [_task("alpha", ["src/pkg/alpha.py"])]})
        self.assertEqual(code, 0, err)
        self.assertEqual((len(self.calls), len(self.routed)), (1, 1))
        brief = self.calls[0][0]
        self.assertTrue(brief.endswith("Prose\nVerify: cat " + tilde_home_path("cfg") + "\nMore prose.\n"))

    def test_split_refuses_tilde_path_after_carriage_return_in_verify(self) -> None:
        path = _sensitive_values()["tilde_path"]
        self.goal.write_text(
            "Tier: normal. Repo: example/repo.\n"
            "Allowed files: src/pkg/alpha.py\n"
            f"Verify: \r cat {path}\n",
            encoding="utf-8",
        )
        code, out, err = self._split({"tasks": [_task("alpha", ["src/pkg/alpha.py"])]})
        self.assertEqual(code, 1, err)
        payload = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(payload["kind"], "sensitive_verify_line")
        self.assertIn("plan_check: line 3 (tilde_path).", payload["finding"])
        self._assert_values_absent(out, err)
        self.assertEqual((self.calls, self.routed), ([], []))
        self.assertFalse(self.out.exists())

    def test_only_a_line_feed_ends_a_sensitive_verify_line(self) -> None:
        path = _sensitive_values()["abs_path"]
        for mark in ("\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"):
            with self.subTest(mark=repr(mark)):
                text = "\n".join((
                    f"Prose{mark}Verify: ls {path}",
                    "Tier: normal. Repo: example/repo.",
                    "Allowed files: src/pkg/alpha.py",
                    f"Verify: ls a{mark}{path}",
                    "Size: about 40 lines",
                ))
                self.goal.write_text(text, encoding="utf-8")
                code, out, err = self._split({"tasks": [_task("alpha", ["src/pkg/alpha.py"])]})
                self.assertEqual(code, 1, err)
                self.assertIn("plan_check: line 4 (abs_path).", json.loads(out.strip().splitlines()[-1])["finding"])
                order = intake_split.parse_order(text.encode("utf-8"), repo_id="example/repo", risk="normal")
                self.assertEqual(order["tasks"][0]["verify"], [f"ls a{mark}{path}"])
                with self.assertRaises(intake_split.SplitRefused) as caught:
                    intake_split.publish_order(order, self.repo, self.base, self.out, repo_id="example/repo")
                self.assertEqual(caught.exception.kind, "sensitive_verify_line")
                self.assertIn("plan_check: line 4 (abs_path).", caught.exception.message)
                self._assert_values_absent(out, err, caught.exception.message)
                self.assertFalse(self.out.exists())
        self.assertEqual((self.calls, self.routed), ([], []))

    def test_go_split_refuses_before_route_and_records_new_run_command(self) -> None:
        verify = [f"Verify: cat {value}" for value in _sensitive_values().values()]
        cases = {
            "passed_through": ("This is one task. Do not split it.", "Tier: normal. Repo: example/repo.",
                               "Allowed files: src/pkg/alpha.py", *verify, "Size: about 40 lines"),
            "model": ("Change alpha only.", *verify),
        }
        for via, lines in cases.items():
            with self.subTest(via=via):
                run_dir = self.root / f"run-{via}"
                plan_dir, goal_path = run_dir / "plan", run_dir / "goal.md"
                plan_dir.mkdir(parents=True)
                goal_path.write_text("\n".join(lines), encoding="utf-8")
                args = mock.Mock(resume=run_dir.name, repo="example/repo")
                deps = cli._GoDeps(args, self.root / "state-go", None, None, None, None)
                deps._checkout = str(self.repo)
                deps._split_route_fn = self._route()
                deps._split_reply_source = self._source({"tasks": [_task("alpha", ["src/pkg/alpha.py"])]})
                new_run = deps.go_command("example/repo", "normal")
                self.assertNotEqual(new_run, deps.resume_command())
                for attempt in (1, 2):
                    out, err = io.StringIO(), io.StringIO()
                    with mock.patch.object(deps, "_prepare_launch", return_value=(None, {})), \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                            self.assertRaises(entry.PhaseRefused) as caught:
                        deps.split(goal_path, "example/repo", str(self.repo), self.base, plan_dir, "normal")
                    if attempt == 1:
                        self.assertEqual(deps.split_via, via)
                        self.assertIn("sensitive_verify_line", err.getvalue())
                    self.assertEqual(caught.exception.reason, "sensitive_verify_line")
                    self.assertEqual(caught.exception.next_command, new_run)
                    self._assert_values_absent(out.getvalue(), err.getvalue(), str(caught.exception))
                    self.assertEqual(list(plan_dir.iterdir()), [])
        self.assertEqual((self.calls, self.routed), ([], []))

    def _write_high_risk_paths(self, listed) -> None:
        doc = {"repos": {"example/repo": {"high_risk_paths": listed}}}
        (self.config_dir / "accept-policy.json").write_text(json.dumps(doc), encoding="utf-8")

    def _risk_after_policy(self, allowed, risk="normal"):
        plan, err = {"tasks": [{**_task("alpha", allowed), "risk": risk}]}, io.StringIO()
        with contextlib.redirect_stderr(err):
            intake_split._apply_repo_policy(plan, "example/repo")
        return plan["tasks"][0]["risk"], err.getvalue()

    def _small_order(self):
        lines = ("Tier: normal. Repo: example/repo.", "Allowed files: src/pkg/alpha.py", "Verify: make a",
                 "Size: about 40 lines", "Change alpha.")
        self.goal.write_text("\n".join(lines), encoding="utf-8")
        return intake_split.parse_order(self.goal.read_bytes(), repo_id="example/repo", risk="normal")

    def _publish_order(self, order):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            paths = intake_split.publish_order(order, self.repo, self.base, self.out, repo_id="example/repo")
        return paths, err.getvalue()

    def test_a_listed_path_raises_the_risk(self) -> None:
        file, folder = "src/pkg/alpha.py", "src/deploy/"
        self._write_high_risk_paths([file, folder])
        for allowed, hit in ((file, file), ("src/deploy/a/b.py", folder), ("src/", file), ("src/dep*/x.py", file),
                             ("src/deploy/*.py", folder)):
            for risk in ("small", "normal"):
                with self.subTest(allowed=allowed, risk=risk):
                    raised, err = self._risk_after_policy(["docs/a.md", allowed], risk)
                    self.assertEqual(raised, "high")
                    self.assertEqual(err.splitlines(), [
                        f"task 'alpha' may touch high-risk path {hit!r}: it gets the reviews of tier high"])
            self.assertEqual(self._risk_after_policy([allowed], "high"), ("high", ""))
        for allowed in ("src/deploy_notes/a.py", "src/deploy.py", "src/pkg/alpha.pyi", "src/pkg/beta.py"):
            with self.subTest(allowed=allowed):
                self.assertEqual(self._risk_after_policy([allowed]), ("normal", ""))
        for allowed, risk in ((file, "normal"), ([file, 1], "normal"), ([file], "urgent"), ([file], None), ([file], ["small"])):
            with self.subTest(malformed=(allowed, risk)):
                self.assertEqual(self._risk_after_policy(allowed, risk), (risk, ""))

    def test_each_way_into_the_split_raises_the_risk(self) -> None:
        self._write_high_risk_paths(["src/pkg/alpha.py"])
        note = "task {!r} may touch high-risk path 'src/pkg/alpha.py'"
        tasks = [_task("alpha", ["src/pkg/alpha.py"]), _task("beta", ["src/pkg/beta.py"])]
        code, _, err = self._split({"tasks": tasks}, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        risks = [json.loads((self.out / f"{name}.json").read_text(encoding="utf-8"))["risk"] for name in ("alpha", "beta")]
        self.assertEqual((risks, err.count(note.format("alpha")), err.count("high-risk")), (["high", "small"], 1, 1))

        # The plan of the model misses the listed path, so only the kept order can raise this task.
        order = self._small_order()
        self.out = self.root / "out-kept"
        code, _, err = self._split({"tasks": [tasks[1]]}, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        spec = json.loads((self.out / "beta.json").read_text(encoding="utf-8"))
        self.assertEqual((spec["risk"], spec["allowed_files"]), ("high", ["src/pkg/alpha.py"]))
        self.assertEqual((self.out / "beta.md").read_bytes(), self.goal.read_bytes())
        self.assertEqual(err.count(note.format("beta")), 1)

        self.out = self.root / "out-order"
        paths, err = self._publish_order(order)
        self.assertEqual(json.loads(paths[0].read_text(encoding="utf-8"))["risk"], "high")
        self.assertEqual(err.count(note.format("order")), 1)

    def test_risk_notice_uses_the_kept_order_paths(self) -> None:
        self._write_high_risk_paths(["src/pkg/alpha.py", "src/pkg/beta.py"])
        self.goal.write_text(
            "Tier: normal. Repo: example/repo.\nAllowed files: src/pkg/alpha.py, src/pkg/shared.py\nVerify: make a",
            encoding="utf-8",
        )
        task = {**_task("alpha", ["src/pkg/beta.py"]), "risk": "normal"}
        code, _, err = self._split({"tasks": [task]}, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual((spec["risk"], spec["allowed_files"]), ("high", ["src/pkg/alpha.py", "src/pkg/shared.py"]))
        self.assertEqual(err.splitlines(), [
            "task 'alpha' may touch high-risk path 'src/pkg/alpha.py': it gets the reviews of tier high"])

    def test_discarded_paths_do_not_raise_the_selected_plan(self) -> None:
        self._write_high_risk_paths(["src/pkg/beta.py"])
        self._small_order()
        task = {**_task("alpha", ["src/pkg/beta.py"]), "risk": "normal"}
        code, _, err = self._split({"tasks": [task]}, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual((spec["allowed_files"], spec["risk"], err), (["src/pkg/alpha.py"], "normal", ""))

        self.out = self.root / "out-fallback"
        self.goal.write_bytes(self.goal.read_bytes() + b"\nChange `shared_helper`.")
        code, _, err = self._split({"tasks": [task]}, extra=["--repo-id", "example/repo"])
        self.assertEqual(code, 0, err)
        spec = json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))
        self.assertEqual((spec["allowed_files"], spec["risk"]), (["src/pkg/beta.py"], "high"))
        self.assertIn("order text not kept (scope)", err)
        self.assertEqual(err.count("task 'alpha' may touch high-risk path 'src/pkg/beta.py'"), 1)

    def test_only_the_accepted_revision_announces_the_raise(self) -> None:
        self._write_high_risk_paths(["src/pkg/alpha.py"])
        alpha = {**_task("alpha", ["src/pkg/alpha.py"]), "risk": "normal"}
        beta = _task("beta", ["src/pkg/beta.py"])
        code, _, err = self._split({"tasks": [alpha, {**beta, "verify": []}]},
                                   revision={"tasks": [alpha, beta]}, extra=["--repo-id", "example/repo"])
        self.assertEqual((code, len(self.calls)), (0, 2), err)
        self.assertEqual(json.loads((self.out / "alpha.json").read_text(encoding="utf-8"))["risk"], "high")
        self.assertEqual(err.splitlines(), [
            "split plan refused (plan_check), asking for one revision",
            "task 'alpha' may touch high-risk path 'src/pkg/alpha.py': it gets the reviews of tier high"])

    def test_invalid_allowed_paths_are_left_to_plan_check(self) -> None:
        self._write_high_risk_paths(["src/pkg/alpha.py"])
        for bad in ("../docs/intro.md", "/docs/intro.md", "C:/docs/intro.md", ".git/config"):
            with self.subTest(path=bad):
                self.assertEqual(self._risk_after_policy(["src/pkg/alpha.py", bad]), ("normal", ""))
        order = intake_split.parse_order(
            b"Tier: normal. Repo: example/repo.\nAllowed files: ../docs/intro.md\nVerify: make a\nSize: about 40 lines",
            repo_id="example/repo", risk="normal",
        )
        paths, err = self._publish_order(order)
        self.assertIsNone(paths)
        self.assertIn("invalid allowed_files path", err)
        self.assertNotIn("high-risk", err)
        self.assertEqual(order["tasks"][0]["risk"], "normal")
        self.assertEqual(self._out_entries(), [])

    def test_no_listed_path_changes_nothing(self) -> None:
        allowed = ["src/pkg/alpha.py"]
        self.assertEqual(self._risk_after_policy(allowed), ("normal", ""))
        for doc in ({}, {"repos": {}}, {"repos": {"example/other": {"high_risk_paths": allowed}}},
                    {"repos": {"example/repo": {}}}, {"repos": {"example/repo": {"high_risk_paths": []}}}):
            with self.subTest(doc=doc):
                (self.config_dir / "accept-policy.json").write_text(json.dumps(doc), encoding="utf-8")
                self.assertEqual(self._risk_after_policy(allowed), ("normal", ""))

    def test_an_untrusted_list_refuses_the_split_at_once(self) -> None:
        entry_docs = [{"high_risk_paths": value} for value in (None, "marker", {"marker": 1}, ["marker", 1], ["marker", ""], [" "])]
        docs = ["marker", '["marker"]', *(json.dumps({"repos": repos}) for repos in (
            None, ["marker"], *({"example/repo": entry_doc} for entry_doc in (None, ["marker"], *entry_docs))))]
        good, bad = _task("alpha", ["src/pkg/alpha.py"]), "high_risk_paths_invalid"
        for doc in docs:
            with self.subTest(doc=doc):
                (self.config_dir / "accept-policy.json").write_text(doc, encoding="utf-8")
                self.calls.clear()
                code, out, err = self._split({"tasks": [good]}, extra=["--repo-id", "example/repo"])
                self.assertEqual((code, json.loads(out.splitlines()[-1])["kind"], len(self.calls)), (1, bad, 1), err)
                with self.assertRaises(intake_split.SplitRefused) as caught:
                    self._publish_order(self._small_order())
                self.assertEqual(caught.exception.kind, bad)
                self.assertNotIn("marker", out + err + caught.exception.message)
                self.assertFalse(self.out.exists())
        # The list can also break between the check of the plan and the check of the kept order.
        self._small_order()
        with mock.patch.object(intake_split, "_high_risk_paths", side_effect=[[], intake_split.SplitRefused(bad, "broken")]):
            code, out, err = self._split({"tasks": [good]}, extra=["--repo-id", "example/repo"])
        self.assertEqual((code, json.loads(out.splitlines()[-1])["kind"]), (1, bad), err)
        self.assertFalse(self.out.exists())


class ParseOrderTests(unittest.TestCase):
    REPO_ID = "example/repo"
    LINES = ("This is one task. Do not split it.", "Tier: normal. Repo: example/repo.",
             "Allowed files: src/a.py, docs/b c.md", "Verify: make a", "Verify: make b", "Body text.")
    SIZE = "Size: about 40 lines"
    SIZED = (*LINES, SIZE)

    def _parse(self, *lines, risk="normal", repo_id=REPO_ID):
        return intake_split.parse_order("\n".join(lines).encode("utf-8"), repo_id=repo_id, risk=risk)

    def _swap(self, old, *new):
        at = self.SIZED.index(old)
        return (*self.SIZED[:at], *new, *self.SIZED[at + 1:])

    def test_complete_forms(self):
        task, = self._parse(*self.SIZED)["tasks"]
        self.assertEqual(task, {
            "id": "order", "title": self.LINES[0], "task_prompt": "\n".join(self.SIZED), "risk": "normal",
            "allowed_files": ["src/a.py", "docs/b c.md"], "verify": ["make a", "make b"], "depends_on": [],
            "est_lines": 40,
        })
        two = self._swap(self.LINES[1], "Repo: example/repo.", "body", "Tier: normal.")
        self.assertEqual(self._parse(*two)["tasks"][0]["risk"], "normal")
        high = self._swap(self.LINES[1], "Tier: high. Repo: example/repo.")
        self.assertEqual(self._parse(*high, risk="high")["tasks"][0]["risk"], "high")
        small = self._swap(self.LINES[1], "Tier: small. Repo: example/repo.")
        self.assertEqual(self._parse(*small, risk="small")["tasks"][0]["risk"], "small")
        self.assertEqual(self._parse("", "  First line\t", *self.SIZED)["tasks"][0]["title"], "First line")
        self.assertEqual(self._parse(*self.SIZED, "Title:  New name ")["tasks"][0]["title"], "New name")
        for size, lines in (("0", ""), ("40", ""), ("40", ", tests included.")):
            self.assertEqual(self._parse(*self.LINES, f"Size: about {size} lines{lines}")["tasks"][0]["est_lines"], int(size))
        # Only a line that begins with a prefix is an order line, and only a line feed ends a line.
        kept = self._parse(*self.SIZED, " Verify: x", "body\r", "a\u2028Verify:", "a\x0cTier: x", "tier: x")
        self.assertEqual(kept["tasks"][0]["verify"], ["make a", "make b"])

    def test_size_digit_boundary_is_independent_of_python_settings(self):
        set_limit = getattr(sys, "set_int_max_str_digits", None)
        limits = (None,)
        if set_limit is not None:
            self.addCleanup(set_limit, sys.get_int_max_str_digits())
            limits = (0, sys.int_info.str_digits_check_threshold)
        for limit in limits:
            with self.subTest(python_digit_limit=limit):
                if set_limit is not None:
                    set_limit(limit)
                digits = "9" * 4300
                task, = self._parse(*self.LINES, f"Size: about {digits} lines")["tasks"]
                self.assertEqual(task["est_lines"], 10**4300 - 1)
                self.assertIsNone(self._parse(*self.LINES, f"Size: about {digits}0 lines"))

    def test_size_or_file_count_decides_with_or_without_a_declaration(self):
        one, tier, files, verify = self.LINES[:4]
        two = "Allowed files: src/a.py, src/b.py"
        for wording in ((), (one,), (one, one), (one + " ",), (one + "\r",), ("This is one task.",)):
            with self.subTest(wording=wording):
                lines = (*wording, tier, verify)
                self.assertIsNone(self._parse(*lines, files))
                self.assertIsNotNone(self._parse(*lines, files, self.SIZE))
                self.assertIsNotNone(self._parse(*lines, two, "Size: about 100 lines"))
                self.assertIsNone(self._parse(*lines, two, "Size: about 101 lines"))
                self.assertIsNone(self._parse(*lines, two))
        large = "Size: about 1000 lines"
        self.assertIsNotNone(self._parse(tier, verify, "Allowed files: a.py, tests/a.py, tests/sub/b.py, guide.md", large))
        for ext in ("js", "jsx", "ts", "tsx", "mjs", "cjs", "mts", "cts"):
            for kind in ("test", "spec"):
                with self.subTest(ext=ext, kind=kind):
                    self.assertIsNotNone(self._parse(tier, verify, f"Allowed files: src/a.{ext}, src/a.{kind}.{ext}", large))
                    self.assertIsNone(self._parse(tier, verify, f"Allowed files: src/a.{ext}, lib/a.{kind}.{ext}", large))
                    stem = f"src/api.{kind}.config"
                    self.assertIsNotNone(self._parse(tier, verify, f"Allowed files: {stem}.{ext}, {stem}.{kind}.{ext}", large))
                    self.assertIsNone(self._parse(tier, verify, f"Allowed files: src/api.config.{ext}, {stem}.{ext}", large))
        self.assertIsNotNone(self._parse(tier, verify, "Allowed files: pkg/a.py, pkg/test_a.py", large))
        self.assertIsNone(self._parse(tier, verify, "Allowed files: src/a.test.ts, src/b.py", large))
        for pattern in ("src/*.py", "src/?.py", "src/[ab].py", "src/"):
            with self.subTest(pattern=pattern):
                order = (tier, verify, f"Allowed files: {pattern}")
                self.assertIsNone(self._parse(*order))
                self.assertIsNotNone(self._parse(*order, "Size: about 100 lines"))
                self.assertIsNone(self._parse(*order, "Size: about 101 lines"))

    def test_other_forms_go_to_the_model(self):
        one, tier, files, verify = self.LINES[:4]
        cases = {
            **{f"missing {line}": self._swap(line) for line in (tier, files)},
            **{f"doubled {line}": (*self.SIZED, line) for line in (tier, files, verify)},
            "no verify": (one, tier, files, self.SIZE),
            "both tier shapes": (*self.SIZED, "Tier: normal."), "both repo shapes": (*self.SIZED, "Repo: example/repo."),
            "tier without repo": self._swap(tier, "Tier: normal."), "repo without tier": self._swap(tier, "Repo: example/repo."),
            "doubled title": (*self.SIZED, "Title: a", "Title: a"),
            "doubled size": (*self.LINES, "Size: about 1 lines", "Size: about 1 lines"),
        }
        others = {
            tier: (tier + "\r", "Tier: small. Repo: example/repo.", "Tier: Normal. Repo: example/repo.",
                   "Tier: high. Repo: example/repo.", "Tier: normal. Repo: example/other.", "Tier:normal. Repo: example/repo."),
            files: ("Allowed files:", "Allowed files: ", "Allowed files: a,b", "Allowed files: a, ", "Allowed files: a, , b",
                    "Allowed files: a,  b", "Allowed files:  a", "Allowed files: a ", "Allowed files: a\r"),
            verify: ("Verify:", "Verify: ", "Verify:  make", "Verify: make ", "Verify: make\r", "Verify: \t"),
        }
        cases.update({f"other {line!r}": self._swap(old, line) for old, new in others.items() for line in new})
        cases.update({f"extra {line!r}": (*self.SIZED, line, "tail") for line in ("Title:", "Title:  ", "Title: a\r")})
        cases.update({f"extra {line!r}": (*self.LINES, line, "tail") for line in (
            "Size: 40", "Size: about 040 lines", "Size: about +4 lines", "Size: about 4 line",
            "Size: about -4 lines", "Size: about \u0664 lines", "Size: about 4 lines\r", f"Size: about {'9' * 5000} lines")})
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertIsNone(self._parse(*lines))
        self.assertIsNone(self._parse(*self.SIZED, risk="high"))
        self.assertIsNone(self._parse(*self._swap(tier, "Tier: normal. Repo: example/repo."), risk="small"))
        for repo_id in ("repo", "a/b/c", "/b", "a/", "a b/c"):
            with self.subTest(repo_id=repo_id):
                self.assertIsNone(self._parse(*self._swap(tier, f"Tier: normal. Repo: {repo_id}."), repo_id=repo_id))
        self.assertIsNone(intake_split.parse_order(b"\xff\n" + "\n".join(self.SIZED).encode(), repo_id=self.REPO_ID, risk="normal"))

    def test_a_single_verify_auto_stays_a_text(self):
        head = (*self.LINES[:3], self.SIZE)
        self.assertEqual(self._parse(*head, "Verify: auto")["tasks"][0]["verify"], "auto")
        for lines in (("Verify: auto", "Verify: make a"), ("Verify: make a", "Verify: auto"), ("Verify: auto", "Verify: auto")):
            with self.subTest(lines=lines):
                self.assertIsNone(self._parse(*head, *lines))

    def test_tier_and_repo_period_optional(self):
        one, _, files, verify_a, verify_b, body = self.LINES
        tail = (body, self.SIZE)
        for tier_line in ("Tier: normal.", "Tier: normal"):
            for repo_line in ("Repo: example/repo.", "Repo: example/repo"):
                for header in ((f"{tier_line} {repo_line}",), (tier_line, repo_line), (repo_line, "between", tier_line)):
                    with self.subTest(header=header):
                        lines = (one, *header, files, verify_a, verify_b, *tail)
                        task, = self._parse(*lines)["tasks"]
                        self.assertEqual(task["risk"], "normal")
                        self.assertEqual(task["verify"], ["make a", "make b"])
                        self.assertEqual(task["task_prompt"], "\n".join(lines))
        good_repo = "Repo: example/repo"
        for bad_tier in ("Tier: small", "Tier: high", "Tier: Normal", "Tier: normal ", "Tier: normal..", "Tier: normal work"):
            with self.subTest(bad_tier=bad_tier):
                self.assertIsNone(self._parse(one, bad_tier, good_repo, files, verify_a, verify_b, *tail))
        good_tier = "Tier: normal"
        for bad_repo in ("Repo: repo", "Repo: example/other", "Repo: example/repository", "Repo: example/repo/a",
                         "Repo: example/repo is new"):
            with self.subTest(bad_repo=bad_repo):
                self.assertIsNone(self._parse(one, good_tier, bad_repo, files, verify_a, verify_b, *tail))
        base = (one, "Tier: normal Repo: example/repo", files, verify_a, verify_b, *tail)
        self.assertIsNone(self._parse(*base, "Tier: normal"))
        self.assertIsNone(self._parse(*base, "Repo: example/repo"))
        self.assertIsNone(self._parse(*base, "Tier: normal work goes on."))

    def test_title_without_title_line(self):
        tier, files, verify_a, verify_b = self.LINES[1:5]
        core = (tier, files, verify_a, verify_b, self.SIZE)
        padded = "  A readable title sentence.  "
        self.assertEqual(self._parse(*core, "", padded)["tasks"][0]["title"], padded.strip())
        s120 = "x" * 120
        self.assertEqual(self._parse(s120, *core)["tasks"][0]["title"], s120)
        s121 = "y" * 121
        self.assertEqual(self._parse(s121, *core)["tasks"][0]["title"], "y" * 119 + "\u2026")
        long_title = "z" * 200
        self.assertEqual(self._parse(*core, f"Title: {long_title}")["tasks"][0]["title"], long_title)
        self.assertEqual(self._parse(*core)["tasks"][0]["title"], tier)


if __name__ == "__main__":
    unittest.main()
