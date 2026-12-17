"""Sprint-9 s9-verify-auto-fill: bin/workro-run fills missing/auto verify from plan_check.

Synthetic checkouts only. Entry points are bin/workro-run main() (single-task CLI and
--task-spec batches); engine boundaries past preflight are stubbed so each test stops
right after the run's accept policy is pinned, which is what the engine consumes.
"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(os.path.realpath(str(Path(__file__).resolve().parent.parent)))
DRIVER = REPO_ROOT / "bin" / "workro-run"
sys.path.insert(0, str(REPO_ROOT / "src"))

from workro import cli as workro_cli, dispatch as workro_dispatch, plan_check  # noqa: E402

ORIGINAL_ORCA_ENV_ERROR = workro_cli.orca_session_env_error

REPO_KEY = "synth-org/synth-repo"
BASE_SHA = "a" * 40
EXPECTED_TARGETED = [
    "PYTHONPATH=src python3 -B -m unittest tests.test_synth_core",
    "python3 scripts/leak_scan.py",
]
PASS_THROUGH = [
    "python3 -c \"print('py''test')\"",
    "pytest 'tests/integration suite/test_core.py'",
    "python3 -m unittest discover -s tests",
]
VM_CHECK = 'test -z "${SSH_AUTH_SOCK-}" && printf ok'


def _load_driver():
    saved_path = list(sys.path)
    loader = importlib.machinery.SourceFileLoader("workro_run_s9_auto", str(DRIVER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    try:
        loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
    return module


class _Stop(Exception):
    pass


class AutoVerifyFillTest(unittest.TestCase):
    def setUp(self):
        self.env_before, self.path_before = dict(os.environ), list(sys.path)
        self.mod = _load_driver()
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="s9-auto-")))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.checkout = self.tmp / "checkout"
        (self.checkout / "src" / "synth").mkdir(parents=True)
        (self.checkout / "tests").mkdir()
        (self.checkout / "scripts").mkdir()
        (self.checkout / "src" / "synth" / "__init__.py").write_text("", encoding="utf-8")
        (self.checkout / "src" / "synth" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.checkout / "src" / "synth" / "other.py").write_text("OTHER = 2\n", encoding="utf-8")
        (self.checkout / "tests" / "test_synth_core.py").write_text(
            "from synth import core\n", encoding="utf-8")
        (self.checkout / "tests" / "test_synth_other.py").write_text(
            "import synth.other\n", encoding="utf-8")
        (self.checkout / "scripts" / "leak_scan.py").write_text("print('ok')\n", encoding="utf-8")
        self.cfg = self.tmp / "cfg"
        self.cfg.mkdir()
        (self.cfg / "local-exec.json").write_text(json.dumps({
            "repos": {REPO_KEY: str(self.checkout)},
            "entries": {"orca_cmd": "orca", "git_cmd": "git"},
        }), encoding="utf-8")
        self.state = self.tmp / "state"
        self.task_file = self.tmp / "task.txt"
        self.task_file.write_text("Synthetic task.\n", encoding="utf-8")
        self.pinned: dict[str, list[str]] = {}
        self.lock = threading.Lock()
        env = {k: v for k, v in os.environ.items() if not k.startswith("WORKRO_")}
        env["WORKRO_CONFIG_DIR"] = str(self.cfg)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        real_pin = self.mod.pin_run_policy

        def stop_after_pin(history, run_dir, cfg_dir, repo, verify, *auto):
            _, _, commands = real_pin(history, run_dir, cfg_dir, repo, verify, *auto)
            pinned = json.loads((run_dir / "accept" / "accept-policy.json").read_text(encoding="utf-8"))
            entry = pinned if "verify_commands" in pinned else pinned["repos"][repo]
            self.assertEqual(entry["verify_commands"], commands)
            with self.lock:
                self.pinned[run_dir.name] = commands
            raise _Stop()

        def fake_preflight(cfg_dir, repo, verify, env, **kwargs):
            return "orca", "git", str(self.checkout), "file:///nonexistent", verify, None, None

        self.started: list[dict] = []
        real_run_task = self.mod.run_task

        def record_run_task(args, raw_argv, batch=False):
            with self.lock:
                self.started.append({"task_file": args.task_file, "title": args.title, "verify": args.verify,
                                     "allowed": list(args.allowed_file), "run_id": args.run_id})
            return real_run_task(args, raw_argv, batch=batch)

        for target, name, value in ((self.mod, "pin_run_policy", stop_after_pin), (self.mod, "preflight", fake_preflight),
                                    (self.mod, "run_task", record_run_task),
                                    (workro_cli, "orca_session_env_error", lambda *a, **k: None)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _main(self, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                self.mod.main(argv)
            except _Stop:
                return 0, err.getvalue()
            except SystemExit as exc:
                return exc.code, err.getvalue()
        return 0, err.getvalue()

    def _single(self, *verify, allowed=("src/synth/core.py",), run_id="single"):
        argv = ["--repo", REPO_KEY, "--data-level", "normal", "--task-file", str(self.task_file),
                "--title", "synthetic auto task", "--config-dir", str(self.cfg),
                "--state-dir", str(self.state), "--run-id", run_id, "--base-sha", BASE_SHA,
                "--scope-check-off"]
        for path in allowed:
            argv += ["--allowed-file", path]
        for cmd in verify:
            argv += ["--verify", cmd]
        return self._main(argv)

    def _write_spec(self, name, **fields):
        spec = {"task_file": "task.txt", "title": f"spec {name}", "allowed_files": ["src/synth/core.py"], **fields}
        path = self.tmp / f"{name}.json"
        path.write_text(json.dumps(spec), encoding="utf-8")
        return path

    def _batch(self, *paths, run_id="batch"):
        argv = ["--repo", REPO_KEY, "--data-level", "normal", "--config-dir", str(self.cfg),
                "--state-dir", str(self.state), "--run-id", run_id, "--base-sha", BASE_SHA,
                "--scope-check-off"]
        for path in paths:
            argv += ["--task-spec", str(path)]
        return self._main(argv)

    # --- fill ---------------------------------------------------------------------------
    def test_suggestion_matches_expected_targeted_commands(self):
        self.assertEqual(plan_check.suggest_targeted_verify(["src/synth/core.py"], self.checkout), EXPECTED_TARGETED)

    def test_cli_missing_verify_is_filled(self):
        rc, err = self._single()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.pinned["single"], EXPECTED_TARGETED)

    def test_cli_verify_auto_is_filled(self):
        rc, err = self._single("auto")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.pinned["single"], EXPECTED_TARGETED)

    def test_missing_verify_is_filled_even_with_accept_policy_commands(self):
        (self.cfg / "accept-policy.json").write_text(json.dumps({"verify_commands": ["true"]}), encoding="utf-8")
        rc, err = self._single()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.pinned["single"], EXPECTED_TARGETED)
        rc, err = self._batch(self._write_spec("dag_missing", id="dag-missing", depends_on=[]), run_id="bp")
        self.assertEqual(self.pinned.get("bp-1"), EXPECTED_TARGETED, err)
        rc, err = self._batch(self._write_spec("flat_missing"), run_id="bq")
        self.assertEqual(self.pinned.get("bq-1"), EXPECTED_TARGETED, err)

    def test_spec_missing_verify_is_filled(self):
        rc, err = self._batch(self._write_spec("missing"), run_id="b1")
        self.assertEqual(self.pinned.get("b1-1"), EXPECTED_TARGETED, err)

    def test_spec_verify_auto_is_filled_string_and_list(self):
        rc, err = self._batch(self._write_spec("auto_str", verify="auto"),
                              self._write_spec("auto_list", verify=["auto"],
                                               allowed_files=["src/synth/other.py"], title="second"),
                              run_id="b2")
        self.assertEqual(self.pinned.get("b2-1"), EXPECTED_TARGETED, err)
        self.assertEqual(self.pinned.get("b2-2"), [
            "PYTHONPATH=src python3 -B -m unittest tests.test_synth_other",
            "python3 scripts/leak_scan.py",
        ], err)

    def test_dependency_spec_verify_auto_and_missing_are_filled(self):
        first = self._write_spec("dag_a", id="dag-a", depends_on=[], verify="auto")
        second = self._write_spec("dag_b", id="dag-b", depends_on=[],
                                  allowed_files=["src/synth/other.py"])
        rc, err = self._batch(first, second, run_id="b3")
        self.assertEqual(self.pinned.get("b3-1"), EXPECTED_TARGETED, err)
        self.assertEqual(self.pinned.get("b3-2"), [
            "PYTHONPATH=src python3 -B -m unittest tests.test_synth_other",
            "python3 scripts/leak_scan.py",
        ], err)

    def test_cli_verify_auto_resume_reuses_pinned_commands(self):
        rc, err = self._single("auto")
        self.assertEqual(rc, 0, err)
        (self.checkout / "tests" / "test_synth_core.py").unlink()
        self.pinned.clear()
        rc, err = self._single("auto")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.pinned["single"], EXPECTED_TARGETED)

    def test_driver_stays_within_line_budget(self):
        self.assertLessEqual(len(DRIVER.read_text(encoding="utf-8").splitlines()), 380)

    # --- fail closed --------------------------------------------------------------------
    def test_empty_suggestion_fails_closed_cli(self):
        (self.checkout / "scripts" / "leak_scan.py").unlink()
        rc, err = self._single("auto", allowed=("docs/notes.md",))
        self.assertNotEqual(rc, 0)
        self.assertIn("single (synthetic auto task)", err)
        self.assertIn("verify auto produced no valid targeted verify commands", err)
        self.assertEqual(self.pinned, {})
        self.assertFalse((self.state / "runs" / "single" / "accept").exists())

    def test_empty_suggestion_fails_closed_spec(self):
        (self.checkout / "scripts" / "leak_scan.py").unlink()
        good = self._write_spec("good", verify=["true"])
        bad = self._write_spec("bad", id="bad-task", verify="auto", allowed_files=["docs/notes.md"])
        rc, err = self._batch(good, bad, run_id="b4")
        self.assertNotEqual(rc, 0)
        self.assertIn("task bad-task", err)
        self.assertIn("verify auto produced no valid targeted verify commands", err)
        self.assertEqual(self.pinned, {}, "no task may start when a verify auto fill fails")

    def test_empty_suggestion_for_missing_verify_fails_that_task_closed(self):
        (self.checkout / "scripts" / "leak_scan.py").unlink()
        good = self._write_spec("good", verify=["true"])
        bad = self._write_spec("bad", allowed_files=["docs/notes.md"])
        for name, specs in (("flat", (good, bad)), ("dag", (self._write_spec("dgood", id="dgood", depends_on=[], verify=["true"]),
                                                            self._write_spec("dbad", id="dbad", depends_on=[], allowed_files=["docs/notes.md"])))):
            rc, err = self._batch(*specs, run_id=f"b9{name}")
            self.assertNotEqual(rc, 0)
            self.assertIn("task " + (str(bad) if name == "flat" else "dbad"), err)
            self.assertIn("verify auto produced no valid targeted verify commands", err)
            self.assertEqual(self.pinned, {}, "no sibling task may start when a missing-verify fill fails")
            self.assertFalse((self.state / "runs" / f"b9{name}-1" / "accept").exists())
        rc, err = self._single(allowed=("docs/notes.md",))
        self.assertNotEqual(rc, 0)
        self.assertIn("single (synthetic auto task)", err)
        self.assertEqual(self.pinned, {})

    def test_duplicate_json_keys_are_still_rejected(self):
        dup = self.tmp / "dup.json"
        dup.write_text('{"id": "dup", "depends_on": [], "task_file": "task.txt", "verify": "auto", '
                       '"allowed_files": ["src/synth/core.py"], "title": "one", "title": "two"}', encoding="utf-8")
        rc, err = self._batch(dup, run_id="bd")
        self.assertNotEqual(rc, 0)
        self.assertIn("duplicate JSON key: 'title'", err)
        self.assertEqual(self.pinned, {})

    def test_auto_mixed_with_command_is_refused(self):
        rc, err = self._single("auto", "true")
        self.assertNotEqual(rc, 0)
        self.assertIn("verify auto cannot be mixed", err)
        self.assertEqual(self.pinned, {})
        rc, err = self._batch(self._write_spec("mixed", id="mixed-task", verify=["true", "auto"]), run_id="b5")
        self.assertNotEqual(rc, 0)
        self.assertIn("task mixed-task: verify auto cannot be mixed", err)
        self.assertEqual(self.pinned, {})

    # --- no change ----------------------------------------------------------------------
    def test_supplied_commands_pass_through_unchanged(self):
        rc, err = self._single(*PASS_THROUGH)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.pinned["single"], PASS_THROUGH)
        spec = self._write_spec("supplied", verify=PASS_THROUGH)
        rc, err = self._batch(spec, run_id="b6")
        self.assertEqual(self.pinned.get("b6-1"), PASS_THROUGH, err)
        for verify in (PASS_THROUGH, [VM_CHECK], ["true"]):
            self.assertFalse(self.mod.auto_verify(verify, "x"))

    def test_vm_accept_spec_passes_through_unchanged(self):
        writer = self._write_spec("writer", id="writer", depends_on=[], owned_interfaces=["api.writer"],
                                  verify=PASS_THROUGH)
        vm = self.tmp / "vm.json"
        vm.write_text(json.dumps({"id": "vm-check", "type": "vm_accept", "imports": ["api.writer"],
                                  "depends_on": [{"id": "writer", "evidence": {"kind": "interface", "ref": "api.writer"}}],
                                  "allowed_files": [], "verify": [VM_CHECK]}), encoding="utf-8")
        args = mock.Mock(task_spec=[str(writer), str(vm)], config_dir=str(self.cfg), repo=REPO_KEY)
        self.assertEqual(self.mod.auto_verify_fills(args), {})
        seen = {}

        def fake_vm(entry, dag, batch, a, history, run_json):
            seen["verify"] = list(entry[2]["verify"])
            return None

        rc, err = self._batch(writer, vm, run_id="b7")
        self.assertEqual(self.pinned.get("b7-1"), PASS_THROUGH, err)
        standalone = self.tmp / "vm_sha.json"
        standalone.write_text(json.dumps({"id": "vm-sha", "type": "vm_accept", "sha": BASE_SHA,
                                          "allowed_files": [], "verify": [VM_CHECK]}), encoding="utf-8")
        self.state = self.tmp / "state-vm"
        with mock.patch.object(self.mod.dispatch, "drive_vm_accept", fake_vm):
            rc, err = self._batch(standalone, run_id="b8")
        self.assertEqual(seen.get("verify"), [VM_CHECK], err)
        self.assertEqual(json.loads(vm.read_text(encoding="utf-8"))["verify"], [VM_CHECK])

    # --- round 3: only verify changes, base rejections unchanged ----------------------------
    def _assert_error(self, rc, err, expected):
        self.assertNotEqual(rc, 0)
        self.assertIn(f"workro-run: {expected}", err)
        self.assertEqual((self.pinned, self.started), ({}, []))

    def test_fill_changes_only_verify(self):
        sub = self.tmp / "specs" / "nested"
        sub.mkdir(parents=True)
        (sub / "task.txt").write_text("Nested synthetic task.\n", encoding="utf-8")
        flat = sub / "flat.json"
        flat_text = json.dumps({"task_file": "task.txt", "title": "  nested title ", "allowed_files": ["src/synth/core.py"],
                                "extra": {"keep": [1, 2.5, None]}})
        flat.write_text(flat_text, encoding="utf-8")
        rc, err = self._batch(flat, run_id="r1")
        self.assertEqual(self.pinned.get("r1-1"), EXPECTED_TARGETED, err)
        self.assertEqual(self.started, [{"task_file": str(sub / "task.txt"), "title": "  nested title ",
                                         "verify": EXPECTED_TARGETED, "allowed": ["src/synth/core.py"], "run_id": "r1-1"}])
        self.assertEqual(flat.read_text(encoding="utf-8"), flat_text, "the spec file itself is never rewritten")
        self.started.clear()
        dag = sub / "dag.json"
        dag.write_text(json.dumps({"id": "dag-keep", "depends_on": [], "task_file": "task.txt", "title": "dag title",
                                   "allowed_files": ["src/synth/core.py"]}), encoding="utf-8")
        rc, err = self._batch(dag, run_id="r2")
        self.assertEqual(self.pinned.get("r2-1"), EXPECTED_TARGETED, err)
        self.assertEqual([(s["task_file"], s["title"], s["verify"]) for s in self.started],
                         [(str(sub / "task.txt"), "dag title", EXPECTED_TARGETED)])
        self.assertIs(plan_check.json, json)
        self.assertIs(workro_dispatch.json, json)

    def test_specs_base_rejects_keep_the_same_error(self):
        for verify in ({}, {"verify": "auto"}, {"verify": []}, {"verify": ["true"]}):
            self.pinned.clear()
            no_id = self._write_spec("no_id", depends_on=[], **verify)
            rc, err = self._batch(no_id, run_id="r3")
            self._assert_error(rc, err, f"{no_id}: expected non-empty id, task_file and title")
            for task_file in ("", "   "):
                dag_blank = self._write_spec("dag_blank", id="dag-blank", depends_on=[], task_file=task_file, **verify)
                rc, err = self._batch(dag_blank, run_id="r4")
                self._assert_error(rc, err, f"{dag_blank}: expected non-empty id, task_file and title")
                flat_blank = self._write_spec("flat_blank", task_file=task_file, **verify)
                rc, err = self._batch(flat_blank, run_id="r5")
                self._assert_error(rc, err, f"{flat_blank}: expected non-empty task_file, title and spec id")
            flat_missing = self._write_spec("flat_missing_tf", **verify)
            data = json.loads(flat_missing.read_text(encoding="utf-8"))
            del data["task_file"]
            flat_missing.write_text(json.dumps(data), encoding="utf-8")
            rc, err = self._batch(flat_missing, run_id="r6")
            self._assert_error(rc, err, f"{flat_missing}: expected non-empty task_file, title and spec id")
        for verify in ('', '"verify": [], ', '"verify": "auto", '):
            dup = self.tmp / "dup_flat.json"
            dup.write_text('{"task_file": "task.txt", ' + verify + '"allowed_files": ["src/synth/core.py"], '
                           '"title": "one", "title": "two"}', encoding="utf-8")
            rc, err = self._batch(dup, run_id="r7")
            self._assert_error(rc, err, "duplicate JSON key: 'title'")
        self.assertIs(plan_check.json, json)
        self.assertIs(workro_dispatch.json, json)

    def test_empty_verify_list_is_filled_like_missing(self):
        rc, err = self._batch(self._write_spec("flat_empty", verify=[]), run_id="e1")
        self.assertEqual(self.pinned.get("e1-1"), EXPECTED_TARGETED, err)
        rc, err = self._batch(self._write_spec("dag_empty", id="dag-empty", depends_on=[], verify=[]), run_id="e2")
        self.assertEqual(self.pinned.get("e2-1"), EXPECTED_TARGETED, err)
        (self.cfg / "accept-policy.json").write_text(json.dumps({"verify_commands": ["true"]}), encoding="utf-8")
        rc, err = self._batch(self._write_spec("flat_empty_policy", verify=[]), run_id="e3")
        self.assertEqual(self.pinned.get("e3-1"), EXPECTED_TARGETED, err)

    def test_all_fills_happen_in_preflight_before_any_task(self):
        events = []
        real_suggest = plan_check.suggest_targeted_verify

        def counting_suggest(allowed, root):
            events.append(("suggest", tuple(allowed)))
            return real_suggest(allowed, root)

        real_run_task = self.mod.run_task

        def note_start(args, raw_argv, batch=False):
            events.append(("start", args.run_id))
            return real_run_task(args, raw_argv, batch=batch)

        specs = (self._write_spec("p1", id="p1", depends_on=[]),
                 self._write_spec("p2", id="p2", depends_on=[], allowed_files=["src/synth/other.py"], verify="auto"))
        with mock.patch.object(plan_check, "suggest_targeted_verify", counting_suggest), \
                mock.patch.object(self.mod, "run_task", note_start):
            rc, err = self._batch(*specs, run_id="f1")
        kinds = [kind for kind, _ in events]
        self.assertEqual(kinds[:2], ["suggest", "suggest"], err)
        self.assertNotIn("suggest", kinds[2:])
        self.assertIn("start", kinds, err)
        self.assertIs(plan_check.suggest_targeted_verify, real_suggest)

    def test_invalid_suggestion_fails_preflight_naming_the_task(self):
        bad_results = ([], ["auto"], ["  "], ["true\nfalse"], [1], "true", None, ValueError("boom"), OSError("gone"))
        for result in bad_results:
            for shape in ("flat", "dag"):
                self.pinned.clear()
                extra = {"depends_on": []} if shape == "dag" else {}
                good = self._write_spec(f"{shape}_good", id=f"{shape}-good", verify=["true"], **extra)
                bad = self._write_spec(f"{shape}_bad", id=f"{shape}-bad", allowed_files=["src/synth/other.py"], **extra)

                def fake(allowed, root, result=result):
                    if isinstance(result, Exception):
                        raise result
                    return result

                with mock.patch.object(plan_check, "suggest_targeted_verify", fake):
                    rc, err = self._batch(good, bad, run_id=f"i-{shape}")
                self._assert_error(rc, err, f"preflight: task {shape}-bad: verify auto produced no valid targeted verify commands")
                self.assertFalse((self.state / "runs").exists())

    def test_accept_policy_default_does_not_stop_fill(self):
        for name, doc in (("top", {"verify_commands": ["true"]}),
                          ("repo", {"repos": {REPO_KEY: {"repo": REPO_KEY, "verify_commands": ["true"]}}})):
            (self.cfg / "accept-policy.json").write_text(json.dumps(doc), encoding="utf-8")
            self.state = self.tmp / f"state-{name}"
            rc, err = self._batch(self._write_spec(f"flat_{name}"), run_id=f"a{name}")
            self.assertEqual(self.pinned.get(f"a{name}-1"), EXPECTED_TARGETED, err)
            rc, err = self._batch(self._write_spec(f"dag_{name}", id=f"dag-{name}", depends_on=[]), run_id=f"d{name}")
            self.assertEqual(self.pinned.get(f"d{name}-1"), EXPECTED_TARGETED, err)
            rc, err = self._single(run_id=f"s{name}")
            self.assertEqual(self.pinned.get(f"s{name}"), EXPECTED_TARGETED, err)
            rc, err = self._batch(self._write_spec(f"keep_{name}", verify=PASS_THROUGH), run_id=f"k{name}")
            self.assertEqual(self.pinned.get(f"k{name}-1"), PASS_THROUGH, err)

    def test_fill_without_configured_checkout_fails_preflight(self):
        (self.cfg / "local-exec.json").write_text(json.dumps({"repos": {}, "entries": {"orca_cmd": "orca", "git_cmd": "git"}}),
                                                  encoding="utf-8")
        rc, err = self._batch(self._write_spec("nocheckout", id="no-checkout"), run_id="nc")
        self._assert_error(rc, err, f"preflight: task no-checkout: verify auto needs local-exec.json repos[{REPO_KEY!r}]")

    def test_patches_are_scoped_to_each_test(self):
        self.assertIsNot(workro_cli.orca_session_env_error, ORIGINAL_ORCA_ENV_ERROR)
        self._batch(self._write_spec("scoped"), run_id="sc")
        self.doCleanups()
        self.assertIs(workro_cli.orca_session_env_error, ORIGINAL_ORCA_ENV_ERROR)
        self.assertIs(plan_check.json, json)
        self.assertIs(workro_dispatch.json, json)
        self.assertEqual(dict(os.environ), self.env_before)
        self.assertEqual(sys.path, self.path_before)


if __name__ == "__main__":
    unittest.main()
