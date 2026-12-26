"""Importing the CLI loads no command module until a command uses it."""
from __future__ import annotations

import builtins
import dis
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import cli, rework_writer
from workro.ledger import Ledger

SRC = Path(__file__).resolve().parents[1] / "src"
LAZY = ("dispatch", "cursor_cloud", "remote_dispatch", "orca_remote", "vm_adapter", "delivery", "entry", "entry_ship",
        "entry_sweep", "ship", "intake_split", "split_worker")
# The names that cli.py bound at its top before the modules were deferred.
COMMAND_MODULES = {
    **{name: name for name in LAZY if name != "dispatch"},
    **{name: name for name in ("entry_bot_repo", "entry_branches", "entry_handoff", "entry_parts", "entry_wait",
                               "plane_status", "rework_writer", "signature_request")},
    "workro_dispatch": "dispatch", "workro_doctor": "doctor",
}


def run_python(script, *args, **env):
    return subprocess.run([sys.executable, "-B", "-c", script, *args], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(SRC), **env})


def run_each(script, cases, **env):
    """Yield each case with its finished process, a few processes at a time."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        yield from zip(cases, pool.map(lambda case: run_python(script, *case, **env), cases))


def unresolved_globals(code, known):
    """Names that a function in ``code`` reads as globals and that are not in ``known``."""
    found = set()
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            name = getattr(const, "co_qualname", const.co_name)
            found |= {(name, i.argval) for i in dis.get_instructions(const)
                      if i.opname == "LOAD_GLOBAL" and i.argval not in known}
            found |= unresolved_globals(const, known)
    return found


class CliLazyImportTests(unittest.TestCase):
    def test_fresh_import_leaves_command_modules_unloaded(self):
        proc = run_python("import json, sys, workro.cli; print(json.dumps(sorted(sys.modules)))")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual({f"workro.{name}" for name in LAZY} & set(json.loads(proc.stdout)), set())

    def test_each_command_module_is_read_as_the_module_itself(self):
        # A process of its own for each name: any of them can be the first that is loaded.
        script = ("import sys, workro.cli as cli; name, module = sys.argv[1:]; assert module not in sys.modules\n"
                  "assert getattr(cli, name) is sys.modules[module]")
        for (name, _), proc in run_each(script, [(name, f"workro.{module}") for name, module in COMMAND_MODULES.items()]):
            with self.subTest(name=name):
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_function_is_patched_through_a_module_that_is_not_loaded_yet(self):
        proc = run_python(
            "import sys, workro.cli\nfrom unittest.mock import patch\n"
            "assert 'workro.remote_dispatch' not in sys.modules\n"
            "with patch('workro.cli.remote_dispatch.reconcile_released_orca_failures') as fake:\n"
            "    from workro import remote_dispatch\n"
            "    assert remote_dispatch.reconcile_released_orca_failures is fake\n"
            "assert remote_dispatch.reconcile_released_orca_failures is not fake\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_other_deferred_names_keep_their_values(self):
        proc = run_python(
            "import workro.cli as cli\n"
            "with cli._pre_submit_failures_keep_lane():\n"
            "    assert cli.failed_lanes_after_submit([], 'n', 1) == set()\n"
            "from workro import dispatch, entry_wait\n"
            "assert cli._lanes_burned_by_events is dispatch.failed_lanes\n"
            "assert cli._GoDeps.wait_poll_interval == entry_wait.DEFAULT_POLL_INTERVAL_S\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = cli._build_parser().parse_args(["route", "n", rework_writer.EXCLUDE_WRITER_FAMILY, "openai"])
        self.assertEqual(args.exclude_writer_family, ["openai"])
        with self.assertRaises(AttributeError):
            cli.no_such_name

    def test_every_plain_name_in_a_function_resolves(self):
        path = SRC / "workro" / "cli.py"
        # A deferred name that some reader already loaded is in vars(cli), but a new process does not have it.
        deferred = {*COMMAND_MODULES, "_lanes_burned_by_events"}
        known = (set(vars(cli)) - deferred) | set(dir(builtins))
        self.assertEqual(unresolved_globals(compile(path.read_text(encoding="utf-8"), str(path), "exec"), known), set())
        self.assertEqual(unresolved_globals(compile("def f():\n    return entry.run\n", "x", "exec"), known), {("f", "entry")})

    def test_start_check_fails_for_each_command_module_that_cannot_be_imported(self):
        script = ("import sys\nfrom importlib.abc import MetaPathFinder\n"
                  "class Broken(MetaPathFinder):\n"
                  "    def find_spec(self, name, path, target=None):\n"
                  "        if name == sys.argv[1]: raise ImportError('synthetic broken module')\n"
                  "sys.meta_path.insert(0, Broken())\n"
                  "from workro.cli import main\nsys.exit(main(['doctor', '--start-check']))\n")
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(WORKRO_CONFIG_DIR=os.path.realpath(tmp), WORKRO_DEPLOY_ROOT="")
            proc = run_python(script, "none", **env)
            self.assertIn("enforced", proc.stdout, proc.stderr)
            self.assertNotIn("synthetic broken module", proc.stderr)
            for (module,), proc in run_each(script, [(f"workro.{module}",) for module in COMMAND_MODULES.values()], **env):
                with self.subTest(module=module):
                    self.assertEqual((proc.returncode, proc.stdout), (1, ""))
                    self.assertIn("synthetic broken module", proc.stderr)


class CliLazyCommandTests(CliFlowMixin, unittest.TestCase):
    def _handover(self, item_ref, **fields):
        self.handover_file.write_text(json.dumps({
            "item_ref": item_ref, "repo": self.REPO, "acceptance": ["checks pass"], "data_level": "normal",
            "risk_tier": "small", "handed_at": "2026-12-09T10:00:00Z", "kind": "implement",
            "source": {"plan_sha256": self.PLAN_SHA, "approval": "approval-1"}, "base_sha": self.base_sha,
            "owned_files": ["src/other.py"], **fields,
        }), encoding="utf-8")
        self.assertEqual(self.invoke("intake-handover", str(self.handover_file))[0], 0)

    def _assert_light_command(self, command, node, expected):
        script = ("import json, sys\nfrom workro.cli import main\ncode = main(sys.argv[1:])\n"
                  "print(json.dumps([code, sorted(sys.modules)]))")
        with self.subTest(command=command, node=node):
            proc = run_python(script, "--state-dir", self.state, command, node)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            code, loaded = json.loads(proc.stdout.splitlines()[-1])
            self.assertEqual(code, expected)
            self.assertEqual({f"workro.{name}" for name in LAZY} & set(loaded), set())

    def test_plan_and_route_load_no_command_module_that_they_do_not_use(self):
        self._handover("impl-2")
        self._assert_light_command("plan", "unknown", 2)
        self._assert_light_command("route", "impl-2", 1)

    def test_replaying_a_plan_with_an_unreleased_submit_stays_light(self):
        split = [{"id": "part", "type": "diagnose", "hard_deps": [], "owned_files": [], "data": {}}]
        self._handover("batch", draft_split=split)
        self.assertEqual(self.invoke("plan", "batch")[0], 0)
        Ledger(self.state).append({"type": "submit", "node": "other", "status": "submitted",
                                   "placement": "remote-a", "agent": "codex"})
        self._assert_light_command("plan", "batch", 0)
        self._assert_light_command("route", "unknown", 1)

    def test_plan_and_route_stop_on_corrupt_submit_without_worker_release(self):
        self._handover("impl-2")
        corrupt = {"type": "submit", "node": "other", "status": "submitted", "placement": "remote-a", "agent": []}
        with Path(self.state, "ledger.jsonl").open("a", encoding="utf-8") as ledger:
            ledger.write(json.dumps(corrupt) + "\n")
        before = self.ledger_bytes()
        message = "unhashable type: 'list'"
        for command in ("plan", "route"):
            with self.subTest(command=command):
                self.assertEqual(self.invoke(command, "impl-2"), (2, [{"error": message}], message + "\n"))
                self.assertEqual(self.ledger_bytes(), before)

    def _crash_after_worker_release(self):
        """impl-1 has a confirmed release of its worker without the two events that settle the failure."""
        claim = self.intake_plan_claim()
        self._handover("impl-2")
        base = {"node": "impl-1", "graph": "impl-1", "node_type": "implement", "placement": "remote-a", "agent": "codex",
                "attempt": claim["attempt"], "fence": claim["fence"], "sample_ref": "ctx_synth_0001", "repo": self.REPO}
        now = datetime.now(timezone.utc).timestamp()
        Ledger(self.state).append_many([
            {**base, "type": "submit", "status": "submitted", "state": "submitted", "sha": self.base_sha, "timestamp": now},
            {**base, "type": "worker_release", "state": "released", "status": "released", "reason": "released", "timestamp": now},
        ])
        return len(Ledger(self.state).read_events())

    def _settled(self, before):
        return [(ev["type"], ev["status"]) for ev in Ledger(self.state).read_events()[before:] if ev["node"] == "impl-1"]

    def test_plan_rechecks_a_worker_settled_after_the_first_read(self):
        before = self._crash_after_worker_release()

        class SettledAfterRead(Ledger):
            def read_events(self):
                snapshot = super().read_events()
                if len(snapshot) == before:
                    cli.remote_dispatch.reconcile_released_orca_failures(Ledger(self.state_dir))
                return snapshot

        with patch.object(cli, "Ledger", SettledAfterRead):
            self.assertEqual(self.invoke("plan", "impl-2")[0], 0)
        self.assertEqual(self._settled(before), [("receipt", "failed"), ("release", "attempt_failed")])

    def test_plan_and_route_settle_a_released_worker(self):
        for command in ("plan", "route"):
            with self.subTest(command=command):
                self.state = str(self.root / f"state-{command}")
                before = self._crash_after_worker_release()
                if command == "plan":
                    self.assertEqual(self.invoke("plan", "impl-2")[0], 0)
                else:
                    code, rows, _ = self.route_node("impl-1")
                    self.assertEqual((code, rows[0]["reason"]), (1, "node_not_claimed"))
                self.assertEqual(self._settled(before), [("receipt", "failed"), ("release", "attempt_failed")])


if __name__ == "__main__":
    unittest.main()
