"""The writer gets a complete order word for word, or the words of the model with the whole goal below."""

from __future__ import annotations

import json
from unittest import mock

from tests.test_s9_intake_split import IntakeSplitTests, _task
from workro import intake_split, scopecheck


class OrderTextKeptTests(IntakeSplitTests):
    TIER = "Tier: normal. Repo: example/repo."
    FILES = "Allowed files: src/pkg/alpha.py, src/pkg/beta.py, tests/test_alpha.py, tests/test_beta.py"
    VERIFY = ("Verify: python3 -B -m unittest tests.test_alpha", "Verify: python3 -B -m unittest tests.test_beta")
    # Two source files and more than 100 lines: only the model decides whether to cut this order.
    # The carriage return and the missing last line feed must survive.
    ORDER = ("Title: Order title", TIER, FILES, *VERIFY, "Size: about 140 lines", "", "Wait 45 seconds.\r", "\u6761\u76ee")

    NOTE = (
        "The whole goal follows, for comparison: do only the task above, with its own allowed files and verify commands. "
        "Where the task above leaves out or changes a number, a name, a condition or a rule of the goal that concerns it, "
        "the goal counts."
    )

    def _run(self, *lines, tasks=None, risk="normal"):
        self.calls.clear()
        self.out = self.root / f"out-{len(list(self.root.iterdir()))}"
        self.goal.write_bytes("\n".join(lines).encode("utf-8"))
        plan = {"tasks": tasks or [self._model_task()]}
        code, _, err = self._split(plan, extra=["--repo-id", "example/repo", "--risk", risk])
        self.assertEqual((code, len(self.calls)), (0, 1), err)
        return err

    def _model_task(self, **fields):
        return {**_task("alpha", ["src/pkg/alpha.py"], "Wait 54 seconds."), "est_lines": 7, "reads": ["docs"], **fields}

    def _spec(self, task_id="alpha"):
        return json.loads((self.out / f"{task_id}.json").read_text(encoding="utf-8"))

    def _assert_model_words_and_goal(self, task=None, fence="```"):
        task = task or self._model_task()
        spec = self._spec(task["id"])
        for field in ("title", "allowed_files", "verify", "risk"):
            self.assertEqual(spec[field], task[field])
        text = (self.out / f"{task['id']}.md").read_bytes().decode("utf-8")
        goal = self.goal.read_bytes().decode("utf-8").replace("\r\n", "\n")
        indented = "".join(f"  {line}\n" for line in goal.splitlines())
        self.assertEqual(text, f"{task['task_prompt']}\n\n{self.NOTE}\n\n{fence}\n{indented}{fence}\n")
        for line in text.splitlines():
            self.assertFalse(line.startswith(("Tier:", "Allowed files:", "Verify:", "Size:")), line)
        self.assertIsNone(scopecheck.check_intake_scope(text, task["allowed_files"], self.repo, base_sha=self.base))

    def test_one_task_gets_the_order(self):
        self.assertIsNone(intake_split.parse_order("\n".join(self.ORDER).encode(), repo_id="example/repo", risk="normal"))
        self.assertEqual(self._run(*self.ORDER), "")
        self.assertEqual(self._out_entries(), ["alpha.json", "alpha.md"])
        self.assertEqual((self.out / "alpha.md").read_bytes(), "\n".join(self.ORDER).encode("utf-8"))
        self.assertEqual(self._spec(), {
            "id": "alpha", "title": "Order title", "task_file": "alpha.md", "risk": "normal", "depends_on": [],
            "allowed_files": self.FILES[len("Allowed files: "):].split(", "),
            "verify": [line[len("Verify: "):] for line in self.VERIFY],
            "est_lines": 140, "reads": ["docs"], "data_level": "normal",
        })

    def test_the_higher_risk_counts(self):
        for order, model, expected in (("normal", "high", "high"), ("high", "small", "high"), ("normal", "small", "normal")):
            with self.subTest(order=order, model=model):
                lines = [line.replace("Tier: normal", f"Tier: {order}") for line in self.ORDER]
                self._run(*lines, tasks=[self._model_task(risk=model)], risk=order)
                self.assertEqual(self._spec()["risk"], expected)

    def test_kept_order_uses_the_auto_commands_it_checked(self):
        test = self.repo / "tests/test_beta.py"
        test.write_text("from pkg import beta\n", encoding="utf-8")
        check = intake_split._check_scope

        def edit_after_order_check(plan, repo, base):
            check(plan, repo, base)
            if plan["tasks"][0]["task_prompt"].startswith(self.TIER):
                test.write_text("import unittest\n", encoding="utf-8")

        with mock.patch.object(intake_split, "_check_scope", side_effect=edit_after_order_check):
            self._run(self.TIER, "Allowed files: src/pkg/alpha.py, src/pkg/beta.py", "Verify: auto")
        self.assertEqual((self.out / "alpha.md").read_bytes(), self.goal.read_bytes())
        self.assertEqual(self._spec()["verify"], ["PYTHONPATH=src python3 -B -m unittest tests.test_beta"])

    def test_two_tasks_get_the_goal_below_the_words_of_the_model(self):
        tasks = [self._model_task(), _task("beta", ["src/pkg/beta.py"])]
        self._run(*self.ORDER, tasks=tasks)
        for task in tasks:
            self._assert_model_words_and_goal(task)

    def test_the_fence_hides_names_and_fences_of_the_goal(self):
        tasks = [self._model_task(), _task("beta", ["src/pkg/beta.py"])]
        self._run(*self.ORDER, "Keep `shared_helper`.", "````", "sample", "````", "Not `shared_helper`.", tasks=tasks)
        for task in tasks:
            self._assert_model_words_and_goal(task, fence="`" * 5)

    def test_an_incomplete_order_goes_below_the_words_of_the_model(self):
        for missing in (self.TIER, self.FILES):
            with self.subTest(missing=missing):
                self._run(*(line for line in self.ORDER if line != missing))
                self._assert_model_words_and_goal()

    def test_a_refused_order_keeps_the_plan_of_the_model(self):
        err = self._run(*self.ORDER, "Change `shared_helper`.")
        self._assert_model_words_and_goal()
        reason, = (line for line in err.splitlines() if line.startswith("order text not kept"))
        self.assertIn("(scope)", reason)
        self.assertIn("src/pkg/shared.py", reason)

    def test_an_unverified_scope_is_raised(self):
        accepted_then_unverified = [None, intake_split.SplitRefused("scope_unverified", "git failed")]
        self.goal.write_bytes("\n".join(self.ORDER).encode("utf-8"))
        with mock.patch.object(intake_split, "_check_scope", side_effect=accepted_then_unverified):
            code, out, _ = self._split({"tasks": [self._model_task()]}, extra=["--repo-id", "example/repo"])
        self.assertEqual((code, json.loads(out.splitlines()[-1])["kind"]), (1, "scope_unverified"))
        self.assertEqual(self._out_entries(), [])


for _name in dir(IntakeSplitTests):
    if _name.startswith("test_"):
        setattr(OrderTextKeptTests, _name, None)
del IntakeSplitTests  # Its own tests run in their own module.
