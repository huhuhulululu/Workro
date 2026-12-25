Title: 合并前的全量测试按实测时间分份，并让每份先跑最慢的文件，每个任务少等一分多钟就能上线
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: scripts/ci/merge_gate.sh, tests/test_merge_gate.py, tests/test_boundary.py, tests/test_run_full_suite.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_merge_gate.CIFanOutTests tests.test_merge_gate.HostedMergeGateTests.test_regate_uses_the_original_file_order_without_split_cases
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_boundary.TestBoundaryRulesNegative tests.test_boundary.TestRepoBoundaries
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_run_full_suite.RunFullSuiteTests
Size: about 70 lines including tests, of which 32 are source.

STATE NOW
- The gate runs the suite in 8 parts and ends with its slowest part. In 25 real gates the median part job took 237 to 319 seconds, but part 6 took 405.
- `pack()` in `scripts/ci/merge_gate.sh` weighs a whole file by its number of cases unless the weight table lists it. Only `tests/test_s9_vm_writer_e2e.py` is listed (65). `tests/test_s9_g1_push.py` has 5 cases and needs 118 seconds, but counts 5.
- Inside a part, `pytest -n auto --dist loadfile` starts the files with the most cases first. So a slow file with few cases starts last and the part waits for one worker.
- `--no-loadscope-reorder` (pytest-xdist 3.8.0, the version the workflows pin) keeps the order of the arguments.

WANTED
1. Rule: the parts are balanced by measured seconds, and each part starts its slowest files first.
2. In the weight table replace the line of `tests/test_s9_vm_writer_e2e.py` with these lines, each as `# weight tests/<name>.py <seconds>`:
   test_s9_vm_writer_e2e 191, test_red_verify_rework 185, test_s9_rework_family 183, test_early_ci 183, test_keyless_entry 165, test_w4_regate 157, test_s9_review_leg_deadline 147, test_s9_g1_push 118, test_s9_slot_hold 116, test_ci_macos_scope 105, test_workro_run_intake 104, test_s9_peer_writer 100, test_entry_sweep 99, test_ci_select 95, test_remote_dispatch 94, test_suite_entry_vm 83, test_merge_gate 79, test_s1a_run_lock 77, test_s358_data_level 76, test_suite_entry_vm_real_helper 75, test_run_full_suite 68, test_automerge 67, test_s9_agy_cloud_ask 56, test_s9_rework_writer_fallback 55, test_cursor_refusal 53.
   Change the comment above the table: a path line holds the measured seconds of a whole file of 50 seconds or more; any other whole file weighs its number of cases.
3. In `write_share()`, directly after the `serial_items = ...` line, sort `suite_items` in place: items with `::` first, then whole files by `read_weights().get(item, plan['files'][item])`, largest first. The sort must be stable, so the cases of one file stay together.
4. In part mode call `run_pytest suite -n auto --dist loadfile --no-loadscope-reorder "${share_suite[@]}"`.

DECIDED
- Both halves land together. Simulated slowest part: 427 seconds now, 410 with the order alone, 326 with the weights alone, 287 with both.
- The plan file stays sorted and `check_plan()` stays as it is. Only the argument order of a share changes.
- Do not sort the cases of a file by their own weights: that mixes its classes and repeats their class setup.
- The serial fallback without xdist and the one-machine gate at the end of the script do not get the flag.

NOT OPEN
- The number of parts, the serial phase, `pack()`, `check_plan()`, `read_weights()`, the join, `FIXTURE_SECONDS`, the workflow files, and the lines weighted by case.
- No new option, setting, timer or file.

TESTS
In `tests/test_merge_gate.py`, class `CIFanOutTests`, each red before the change:
- `test_slow_files_with_few_cases_go_to_different_parts`: with `commit_cases`, one case each for s9_vm_writer_e2e, red_verify_rework, s9_rework_family, early_ci, keyless_entry, s9_review_leg_deadline, s9_g1_push and s9_slot_hold, `workro_run=1`, and ten ordinary files of 40 cases. The 8-part plan holds exactly one of the eight in each part, the smallest part has 1 file and the largest 3 (a load that counts cases instead of seconds, or weights in a wrong unit, fails here).
- `test_the_class_fixture_file_fills_its_part`: `workro_run=1`, `s1b_go=2`, `w4_regate=1` and sixteen ordinary files of 40 cases. In the 8-part plan the part with `tests/test_w4_regate.py` has no other whole file.
- `test_a_part_starts_its_slowest_file_first`: `alpha=3, beta=1, gamma=9, s1b_go=2, w4_regate=1, workro_run=1`, planned and run as one part with `ci_call`. The files in the plan are sorted. The JUnit cases of the result come in the file order s1b_go, w4_regate, gamma, alpha, beta, workro_run.
Present tests that change, and why:
- `test_regate_uses_the_original_file_order_without_split_cases`: w4_regate now outweighs alpha. Use `s9_vm_writer_e2e` in place of `alpha`, on part 2, with regate on part 3 as before. Do not swap the expectation instead: the special rule for the fixture also puts regate on part 2, so the test could no longer tell the two rules apart.
- `tests/test_boundary.py`: the exact suite line in `_check_merge_gate_ubuntu_pins`, and the search and replacement texts of `gate_drops_suite_xdist` and `gate_adds_deselect`, get the flag.
- `tests/test_run_full_suite.py`: `_extract_pytest_selection_args` accepts `--no-loadscope-reorder` as a flag without a value. It selects no tests.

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
