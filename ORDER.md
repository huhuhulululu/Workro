Title: 拆分任务单时，拆分模型知道等待的真实代价，少让本可同时开工的块互相等
This is one task. Do not split it.
Tier: normal. Repo: huhuhulululu/Workro.
Allowed files: skills/workro-decompose/SKILL.md, tests/test_s9_intake_split.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_s9_intake_split.IntakeSplitTests.test_skill_and_empty_skill_brief_state_the_cut_rules
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_s9_intake_split.IntakeSplitTests.test_skill_example_plan_emits_with_chinese_titles
Size: about 9 lines including tests, of which 0 are source.

STATE NOW
- intake_split.build_brief puts the whole text of skills/workro-decompose/SKILL.md first in the brief of the splitting model.
- The last paragraph of the section "Graphlib dependency scheduling" starts with "workro.plan_check and bin/workro-run schedule dependency batches directly" (names in backticks there). It says that downstream tasks unlock as soon as their prerequisites finish and that consumers inherit their producer's accepted commit as base.
- That is true only for one direct bin/workro-run batch. Under workro go each part of a split order is a run of its own (entry_parts.follow). A waiting part starts only when entry_parts._look finds every prerequisite in phase ship with status done, and a fresh main contains its merge commits. In a repository that Workro deploys, entry_ship.run reports done only after the deploy.
- So the model reads that a wait is cheap at the point where it decides on depends_on.
- A wait without evidence is already refused by plan_check._validate_evidence. A new check for it would never fire.

WANTED
Rule: the skill tells the splitting model the true start rule of workro go, and no longer the start rule of a bin/workro-run batch.
Replace that one paragraph, up to and including "producer's accepted commit as base.", with exactly these five lines. The last two stay on one line each:

```
Unordered (incomparable) tasks must have pairwise disjoint `allowed_files` and
`shared_resources`; only tasks ordered by a transitive `depends_on` path may
share files or resources.
Under workro go, a task without prerequisites starts at once from main, without the changes of the other tasks.
A task with prerequisites starts only after each of them is written, reviewed, merged and, where Workro deploys, deployed.
```

The fence is not part of the text. Keep the blank line before the next heading.

DECIDED
- Change the text of the skill only. No change below src/, and none to the brief text inside build_brief.
- The four cutting sentences at the top of the skill, the list of evidence kinds and the worked example with config-lint and config-lint-doc stay word for word.
- The skill loses the detail about commit inheritance in a direct batch. That is intended.

NOT OPEN
- No second question to the model, and no code that drops or refuses a wait between tasks with disjoint files. Code cannot prove that such a wait is not needed.
- No change to when a waiting part starts.
- No rewording of the cutting rule.

TESTS
In tests/test_s9_intake_split.py:
- Append the last two of the five lines, word for word, as two entries to _OVERLAP_SENTENCES.
- In test_skill_and_empty_skill_brief_state_the_cut_rules assert that neither "unlock as soon as" nor "accepted commit as base" is in the skill text.
- This test must be red on the old skill text and green on the new one.
- test_skill_example_plan_emits_with_chinese_titles stays unchanged and green.

Threat model: accidental faults on a trusted local machine. Findings that need a hostile local file system or a patched standard library are notes, not blockers.
Rules for the work:
- Python 3.9 must parse the code: no quote of the outer kind inside an f-string.
- No host names, gateway names or account ids in code, tests, fixtures, commit messages or PR text; neutral placeholders only.
- Commit messages: no Co-Authored-By, Claude-Session or other trailers; no URLs. The Workro-Attempt-UUID trailer the engine asks for is allowed; it must stay in the last paragraph. When the text of the engine asks for a line that starts with Cursor-Task, put that line in the same last paragraph, below the trailer, as the very last line of the message.
- Run tests under nice -n 15, one command at a time, nothing in the background, each under 200 seconds. Outside the Verify lines spend at most ten minutes on tests. The full suite is the work of CI; do not run it.
- If a present test states an end which this order removes, change only that expectation and name the test in the commit message. Weaken nothing else.
- Every Verify command passes.
Tests: while the behaviour is right, a missing or weak test case, or a test that is a few seconds slower, is a note. A Verify command or present test that fails, always or sometimes, a present check that became weaker, and ordered behaviour that no test would miss are reasons to reject.
The form of the commit message (order of the trailer lines, blank lines between them, lines a tool adds by itself) is a note, never a reason to reject; the squash drops these lines.
