# CLOUD_ASK: s9eff-1-impl attempt 1 is blocked by existing test assertions

## Question

The goal requires the local Orca worker-start argv to carry `--effort <routed effort>`
right after `--model` whenever the launch model does not already end in `-<effort>`.
Two existing assertions in `tests/test_exec_local.py` require the opposite. That file is
not on the allowed list, and the task says not to change any existing assertion.

**May round 2 add `tests/test_exec_local.py` to the allowed files, so these two assertions
can be updated to expect `--effort high`?** The other option is to drop the requirement
for local lanes, but A1 needs the local requirement.

## The conflicting assertions (base b6a16d99d4e71295519f8e79ffbb92ac5bdf6413)

1. `tests/test_exec_local.py` `TestLocalImplementLane.test_implement_happy_path_and_collect_handoff`
   - Fixture: codex lane, model `gpt-5.4`, routed effort `high`, no launch_model.
   - `self.assertEqual(ws_argv, orca_probe.build_worker_start_argv(..., model="gpt-5.4", ...))`
     builds the expected argv without effort.
   - `self.assertNotIn("--effort", ws_argv)` (around line 464) explicitly forbids the flag.
2. `tests/test_exec_local.py` `TestLocalAuditAndNonRepoLanes.test_audit_happy_path_reuses_orca_worker_start_without_audit_script`
   - Fixture: grok review lane, model `grok-4`, routed effort `high`.
   - `self.assertEqual(argv, orca_probe.build_worker_start_argv(..., model="grok-4", ...))`
     expects an argv without effort.

With the change applied, both fail because the argv now has `'--effort', 'high'` before
`'--spec-file'`. These are the two tests the goal is meant to change.

## The change that was tested (not committed)

- `orca_probe.py`
  - Adds `VALID_WORKER_EFFORTS = {low, medium, high, xhigh}` and `worker_start_effort_args(model, effort)`.
  - This returns `[]` when the effort is None or when the model ends with `-<effort>`.
  - It raises `ValueError("invalid effort: ...")` for a token that is not canonical, the
    same way an invalid model is refused.
  - `build_worker_start_argv(..., effort=None)` inserts the result right after `--model <model>`.
  - `validate_worker_start_argv` accepts `--effort` only in the slot right after `--model`.
    An appended `--effort` is still `unknown_flag`, so the existing `tests/test_orca_probe.py`
    assertion still passes.
- `orca_remote.py`: `build_worker_start_argv(..., effort=None)` puts the same args right after `--model`.
- `exec_local_worker.py` and `remote_dispatch.py`: pass `effort=dispatch.effort` to the builders.

## Test results with the change applied

These modules pass:

- test_orca_probe, test_orca_remote, test_remote_dispatch, test_remote_review
- test_remote_ask_surface, test_accept_policy, test_automerge, test_cli
- test_cloud_review_delivery, test_export_privacy, test_m1_base_branch_pin
- test_m1_local_empty_diff, test_m2_serial_route, test_route, test_s9_batch_task_risk
- test_s9_claude_cloud_review_backup, test_vendor_legacy_smoke, test_w4_regate
- test_workro_run, test_workro_run_datalevel, test_workro_run_intake, test_dispatch

`test_exec_local` fails only the two tests listed above.

`tests/test_s9_launch_effort.py` was not written, because the task cannot be completed
within the allowed files.

## Proposed patch (for round 2)

```diff
diff --git a/src/workro/exec_local_worker.py b/src/workro/exec_local_worker.py
index 8223e6f..0ec438b 100644
--- a/src/workro/exec_local_worker.py
+++ b/src/workro/exec_local_worker.py
@@ -101,6 +101,7 @@ def _execute_local_orca_worker(
         base_sha=base_sha,
         worktree_mode=worktree_mode,
         item=item,
+        effort=dispatch.effort,
     )
     try:
         _reverify_rules_at_base(target_repo_path, dispatch, runner, cfg, state_dir)
diff --git a/src/workro/orca_probe.py b/src/workro/orca_probe.py
index 932252d..07b296a 100644
--- a/src/workro/orca_probe.py
+++ b/src/workro/orca_probe.py
@@ -34,6 +34,9 @@ REQUIRED_WORKER_START_FLAGS: Tuple[str, ...] = (
     "--spec-file",
 )
 OPTIONAL_WORKER_START_FLAGS: Tuple[str, ...] = ("--item",)
+EFFORT_FLAG = "--effort"
+# Canonical routed reasoning-effort tokens (mirrors exec_local_model.VALID_EFFORTS).
+VALID_WORKER_EFFORTS: FrozenSet[str] = frozenset({"low", "medium", "high", "xhigh"})
 ALL_WORKER_START_FLAGS: FrozenSet[str] = frozenset(
     REQUIRED_WORKER_START_FLAGS + OPTIONAL_WORKER_START_FLAGS
 )
@@ -158,6 +161,26 @@ def build_repo_list_argv(orca_cmd: str = "orca") -> List[str]:
     return [orca_cmd, *REPO_LIST_SUBCOMMAND, "--environment", LOCAL_ENVIRONMENT, "--json"]
 
 
+def is_valid_worker_effort(effort: Any) -> bool:
+    return isinstance(effort, str) and effort in VALID_WORKER_EFFORTS
+
+
+def worker_start_effort_args(model: str, effort: Optional[str]) -> List[str]:
+    """Return ``["--effort", effort]`` to place right after ``--model``.
+
+    Empty when no effort is routed, or when the launch model already encodes
+    the routed effort as a ``-<effort>`` suffix (argv stays as it was).
+    Raises ValueError for a non-canonical effort token.
+    """
+    if effort is None:
+        return []
+    if not is_valid_worker_effort(effort):
+        raise ValueError(f"invalid effort: {effort!r}")
+    if isinstance(model, str) and model.endswith(f"-{effort}"):
+        return []
+    return [EFFORT_FLAG, effort]
+
+
 def build_worker_start_argv(
     orca_cmd: str,
     *,
@@ -168,6 +191,7 @@ def build_worker_start_argv(
     base_sha: str,
     worktree_mode: str = DEFAULT_WORKTREE_MODE,
     item: Optional[int] = None,
+    effort: Optional[str] = None,
 ) -> List[str]:
     """Build exact contract argv for `orca orchestration worker-start`."""
     if not _is_canonical_str(orca_cmd):
@@ -182,6 +206,7 @@ def build_worker_start_argv(
         raise ValueError(f"invalid Orca agent: {agent!r}")
     if not _is_canonical_str(model) or any(ch.isspace() for ch in model):
         raise ValueError(f"invalid model: {model!r}")
+    effort_args = worker_start_effort_args(model, effort)
     if not _is_canonical_str(spec_file) or not os.path.isabs(spec_file):
         raise ValueError(f"spec_file must be an absolute path: {spec_file!r}")
     argv = [
@@ -199,6 +224,7 @@ def build_worker_start_argv(
         agent,
         "--model",
         model,
+        *effort_args,
         "--spec-file",
         spec_file,
     ]
@@ -332,7 +358,9 @@ def validate_worker_start_argv(
     parsed: Dict[str, str] = {}
     while idx < len(items):
         flag = items[idx]
-        if flag not in ALL_WORKER_START_FLAGS:
+        # --effort is contracted only in the slot right after --model's value.
+        effort_slot = flag == EFFORT_FLAG and idx >= 5 and items[idx - 2] == "--model"
+        if flag not in ALL_WORKER_START_FLAGS and not effort_slot:
             return None, "unknown_flag"
         if flag in parsed or idx + 1 >= len(items):
             return None, "invalid_arguments"
@@ -355,6 +383,8 @@ def validate_worker_start_argv(
         return None, "invalid_model"
     if not _is_canonical_str(parsed["--spec-file"]) or not os.path.isabs(parsed["--spec-file"]):
         return None, "invalid_arguments"
+    if EFFORT_FLAG in parsed and not is_valid_worker_effort(parsed[EFFORT_FLAG]):
+        return None, "invalid_arguments"
     if "--item" in parsed:
         if not parsed["--item"].isdigit() or int(parsed["--item"]) < 1:
             return None, "invalid_arguments"
diff --git a/src/workro/orca_remote.py b/src/workro/orca_remote.py
index b938642..8b9d236 100644
--- a/src/workro/orca_remote.py
+++ b/src/workro/orca_remote.py
@@ -621,6 +621,7 @@ def build_worker_start_argv(
     spec_file: str,
     model: Optional[str] = None,
     base_sha: Optional[str] = None,
+    effort: Optional[str] = None,
 ) -> List[str]:
     """Build exact argv list (no shell) for remote-a ``orca orchestration worker-start``."""
     if not cfg.enabled:
@@ -638,6 +639,9 @@ def build_worker_start_argv(
         raise ValueError("spec_file must be a clean absolute path")
     if model is not None and not _is_valid_token(model):
         raise ValueError(f"invalid model: {model!r}")
+    if effort is not None and model is None:
+        raise ValueError("effort requires model")
+    effort_args = orca_probe.worker_start_effort_args(model, effort) if model is not None else []
     if base_sha is not None and not orca_probe.is_valid_base_sha(base_sha):
         raise ValueError(f"invalid base_sha: {base_sha!r}")
     argv = [
@@ -648,7 +652,7 @@ def build_worker_start_argv(
         argv.extend(("--base-branch", base_sha))
     argv.extend(("--repo", repo_selector, "--agent", agent))
     if model is not None:
-        argv.extend(("--model", model))
+        argv.extend(("--model", model, *effort_args))
     argv.extend(("--task-title", task_title, "--spec-file", spec_file, "--json"))
     return _assert_safe_argv(argv)
 
diff --git a/src/workro/remote_dispatch.py b/src/workro/remote_dispatch.py
index 007bd6a..2e66101 100644
--- a/src/workro/remote_dispatch.py
+++ b/src/workro/remote_dispatch.py
@@ -1787,7 +1787,7 @@ def _execute_orca_remote(dispatch: exec_local.DispatchRecord, *, placement: str,
             base_prompt = dispatch.spec_text if review else _compose_remote_prompt(dispatch, handover, node, events, orca_cfg.timeouts.collect_s, now=ts)
             worker_spec = orca_remote.compose_worker_spec(base_prompt, branch=expected_branch, base_ref=eff_base, identity=orca_cfg.worker_identity, review=review)
             spec_file = exec_local._write_spec_file(_ledger.resolve_state_dir(ledger.state_dir), dataclasses.replace(dispatch, spec_text=worker_spec), readonly_review=(dispatch.node_type == "review"))
-            argv = orca_remote.build_worker_start_argv(orca_cfg, repo_key=dispatch.target_repo_key, agent=dispatch.agent, task_title=orca_remote.build_task_title(dispatch.task_id, dispatch.node_id, dispatch.attempt_id), spec_file=spec_file, model=dispatch.launch_model or dispatch.model, base_sha=eff_base)
+            argv = orca_remote.build_worker_start_argv(orca_cfg, repo_key=dispatch.target_repo_key, agent=dispatch.agent, task_title=orca_remote.build_task_title(dispatch.task_id, dispatch.node_id, dispatch.attempt_id), spec_file=spec_file, model=dispatch.launch_model or dispatch.model, base_sha=eff_base, effort=dispatch.effort)
         except (exec_local.ExecLocalError, _ledger.LedgerError, OSError, ValueError) as exc:
             reason = exc.code if isinstance(exc, exec_local.ExecLocalError) else ("state_dir_inside_git_work_tree" if isinstance(exc, _ledger.LedgerError) else ("secret_in_argv" if isinstance(exc, ValueError) and str(exc) == "secret_in_argv" else "spec_setup_failed"))
             return _done(dispatch, "rejected", reason)
```
