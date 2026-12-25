Title: 本机写手和评审的临时文件收进各自的文件夹，任务结束后自动删除，共享临时目录不再越积越多
This is one task. Do not split it.
Tier: high. Repo: huhuhulululu/Workro.
Allowed files: src/workro/cli.py, src/workro/dispatch.py, src/workro/entry_sweep.py, src/workro/exec_local_support.py, tests/test_dispatch_entry.py, tests/test_delivery_entry.py
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_dispatch_entry.DispatchEntryTests.test_sweep_deletes_the_temporary_files_of_a_released_worker_only
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_dispatch_entry tests.test_go_scan
Verify: PYTHONPATH=src python3 -B -m unittest tests.test_delivery_entry
Size: about 100 lines including tests, of which 44 are source.

STATE NOW
- `dispatch.dispatch_node` gives a local writer or reviewer a spec that names no place for temporary files. The agents make folders with free names in the shared temp folder. No record says which attempt made which, so nothing can delete them safely.
- Every report of a local attempt ends with a `worker_release` ledger row. For a local attempt it has `graph` (task id), `node`, `attempt` and `placement` (the lane). Its `status` is `released` or `stopped_and_released` only after Orca confirmed the end of the worker. `release_failed` and `operator_override` prove nothing.
- `cli._run_sweep` runs `entry_sweep.sweep` under the scan lock and a limit of 120 seconds, then prints the results. A scan starts by itself at the start and the end of every run.

WANTED
One rule first: a local attempt puts its temporary files in one folder that is its own by name, and a scan deletes exactly that folder once the ledger has the confirmed release of that attempt.
1. `exec_local_support.scratch_path(state_dir, task_id, node_id, attempt_id, lane)` returns `<state_dir>/tmp/<name>`. `<name>` is the first 10 hex digits of the SHA-256 of the JSON list `[task_id, node_id, attempt_id, lane]`. The name is short because sockets limit the length of a path.
2. `dispatch.dispatch_node`: when the placement is `local` and the node is not a non-repo node, append one rule to `raw_spec`, before `_compose_spec`. The rule says: put every temporary file, folder or clone that you make outside the repository below this folder, and create it first: `<path>`; it is deleted after your task, so leave no result there and stop what you started from it; files whose path this task names stay where it says; if you cannot write there, work as usual. The engine does not create the folder.
3. `entry_sweep.delete_scratch(deps)`: for each folder of `deps.read_state_dirs()`, list `tmp`. If it is absent or empty, do not read the ledger. Otherwise read it with `host_reservations._read_ledger_events_readonly(state_dir, ignore_fragment=True)`, compute `scratch_path` for each `worker_release` row with status `released` or `stopped_and_released`, and delete the computed folders that exist. Delete nothing else in `tmp`.
4. Before `shutil.rmtree`, walk the folder with `os.walk` and set mode 0700 on each folder in it. A read-only folder, for example of a module cache, would keep its files for ever. When the folder itself is a symlink, set no mode: `os.walk` would follow it into a folder of someone else.
5. `cli._run_sweep` calls `entry_sweep.delete_scratch(deps)` after `_emit(results)` and `sys.stdout.flush()`: the scan lock is free, the alarm is off and the result is out.
6. A failure prints one line on stderr and the work goes on with the next folder. `delete_scratch` never raises, and the exit code and the printed result do not change.

DECIDED
- The ledger row is the only proof. No age, no pattern of names, no marker file.
- The deletion is not in `record_worker_report`: that runs under the ledger lock and misses the other ways an attempt ends.
- The deletion is not inside `entry_sweep.sweep`: a second scan that finds the lock taken would skip its resumes, and the limit could cost the printed result.
- The missing fence in the name is safe: each new claim has a higher attempt, and `_write_spec_file` refuses a second spec for the same task, node, attempt and lane.
- Folders of attempts without a confirmed release stay.

NOT OPEN
- No new setting, option, timer, ledger row or journal field. `go --sweep --check` still writes nothing.
- The exact spec text in the tests of `exec_local` does not change. Remote and non-repo specs get no rule.
- Old folders in the shared temp folder, split workers, run folders, engines, branches and processes are other orders.

TESTS
Add `DispatchEntryTests.test_sweep_deletes_the_temporary_files_of_a_released_worker_only` in `tests/test_dispatch_entry.py`. Drive it through `dispatch`, `report` and `go --sweep`, with `WORKRO_STATE_DIR` set to the state folder of the fixture. Take three cases by what Orca answers to release, stop and the second release: `[0]`, `[1, 0, 0]`, `[1, 1]`. Assert:
- the spec names a folder directly below `<state>/tmp`;
- a sweep while the worker is live keeps it, and `--sweep --check` keeps it;
- when `shutil.rmtree` raises PermissionError, the exit code is 0, the result is `{}`, there is one line, and at that moment `cli._scan_lock` is free and the result is printed;
- when `read_state_dirs` or `scratch_path` raises OSError, the exit code is 0 and the result is `{}`;
- the folder, with a subfolder of mode 0500 in it, is gone after `released` and `stopped_and_released` and stays after `release_failed`;
- the folders of the same attempt with another task, node, attempt or lane stay, also with an `operator_override` row for the other attempt;
- the bytes of the ledger do not change.
In `tests/test_delivery_entry.py`, `test_g9_g10_g8_e2e_review_worker_start_canonical_verdict_audit_capture_and_sha_discovery` gets one more assertion: the spec of the local reviewer names a folder below `<state>/tmp/`.
No present test changes its expectation.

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
