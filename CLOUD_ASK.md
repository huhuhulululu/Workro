# CLOUD_ASK: s9vwc2-1-impl, attempt 1

Branch `workro/s9vwc2-1-impl` is at base `ad0aa37d4f918c3ec1f43a9fd7ced03b6ae9945a` plus this file only. No code has changed.

## Blocking question

A3 says that a route naming a model other than `codex/gpt-6.3-astra` or `codex/gpt-6.2-sol` is refused before acquire. That conflicts with existing assertions in `tests/test_s9_vm_writer_shared.py`:

- `VMWriterSharedTestBase.record()` (line 146) builds every vm_free writer dispatch with `model="gpt-5.4", effort="high"`. Almost every test in the file expects that dispatch to reach the VM and complete, for example `assert_ok(VM, ...)` and the `vm_calls()` checks, including the one test this task may change (`test_item8_...`).
- `Round4Item2VmAgentSettlementTests.vm_record()` (line 1003) sets `model="gpt-5.4"` explicitly. `test_r4_item2_vm_agent_implement_record_settles_its_submit` asserts `assert_ok` (line 1011) and asserts the receipt model `"gpt-5.4"` (line 1018).

With A3 enforced on `dispatch.model`, these dispatches are refused with no lease. That changes existing assertions beyond the single test the brief allows. No other test file reaches `_execute_vm_free_writer`. `tests/test_dispatch.py` covers only the vm_pro `vm_accept` path.

Which option do you want?

1. **(Recommended)** Change the fixture model to `gpt-6.3-astra` in `record()` (line 146) and in `vm_record()` (line 1003), and change the expected receipt model at line 1018 to `"gpt-6.3-astra"`. No other assertion changes. Writer dispatches then enforce A3 exactly as written.
2. Refuse only a model named through `dispatch.launch_model`, and run the default `codex/gpt-6.3-astra` at effort high for any other routed model. Not recommended: the receipt would record `gpt-5.4` while pi actually ran `gpt-6.3-astra`.

## Planned implementation, once this is answered

- `src/workro/vm_writer_cmd.py`:
  - `build_vm_writer_pi_cmd(model, effort)` returns `pi -p --mode json --model codex/<id> --thinking <effort> --tools read,grep,find,ls,edit,write --no-extensions --no-session @../prompt.md`. It accepts only the two allowed ids and an effort from `VALID_EFFORTS`, and raises `ValueError` for anything else.
  - `build_vm_writer_tarball(..., prompt_text=...)` adds the prompt as a reserved tar member. The member is refused if the tree already has that path.
- `scripts/vm/keyless_entry.py`:
  - Writer setup moves the reserved prompt member out of the work tree to `<root>/prompt.md`, so it never appears in the diff.
  - `run --writer-cmd` accepts `--timeout` up to the writer cap, which is above 600 s.
  - The setup and finish (verify) `exec-json` calls stay capped at `MAX_SUITE_TIMEOUT_S` (600 s).
  - Verify output already goes to stderr, and stdout is the single `{"patch_b64": ...}` object.
- `src/workro/vm_adapter.py`:
  - Adds `MAX_WRITER_TIMEOUT_S`.
  - `VMLeaseAdapter.run` and `VMWriterAdapter.execute` let a `--writer-cmd` run use the dispatch deadline instead of the 600 s cap.
- `src/workro/remote_dispatch.py`:
  - Validates the model, effort and lane image (`valid_vm_image`) before the write-ahead claim and acquire.
  - Puts the prompt in the tarball, passes `--writer-cmd`, and passes `image=` to `execute`.
- `docs/specs/keyless-vm-entry.md`: writer entry section, including the required sentence verbatim.
- `tests/test_s9_vm_writer_entry.py`: A1 to A5 against the real `keyless_entry` and a fake provider, with a fake clock for A4.
- `tests/test_s9_vm_writer_shared.py`: `test_item8_...` per the brief, plus whatever option 1 or 2 implies.

One gap, recorded but not part of this task's scope: acquire sends no `--max-runtime-s`, so the VM deletion bound stays at the 1800 s default (2700 s on Instabox). A writer near a 1800 s dispatch timeout fits within that bound, but a longer dispatch timeout would not.
