"""Run from the root of a checkout: python3 -B review/cloud_ref_scope.py (about two minutes, three parts side by side).

A real bin/workro-run order goes to the real agy-dispatch.sh --where cloud (task repository: a product; attached
repository: the workflow repository). While its writer works, the real `go --sweep --detached` runs over one older landed
run. The part "other" has no scan: another run creates a branch instead. Then the writer pushes a correct commit and prints its marker. Remotes are local bare repositories.
"""
import json, os, subprocess, sys, threading, time, unittest
from pathlib import Path
sys.path[:0] = [os.getcwd(), os.path.join(os.getcwd(), "src")]
from tests import test_s9_agy_cloud_ask as agy
from workro import entry
from workro.ledger import Ledger

FLOW = entry.GO_REPOS[0]
OUT = []
SWEEP = """
import sys
from workro import cli, ship
ship.Hosted.pages = lambda self, endpoint, reason: []
sys.exit(cli.main(['go', '--sweep', '--detached']))
"""


class Case(agy.AgyCloudAskSurfacingTests):
    def setUp(self):
        super().setUp()
        self.flow = self.root_real / "flow.git"
        self.git(self.root_real, "clone", "-q", "--bare", str(self.origin_bare), str(self.flow))
        self.git(self.flow, "config", "uploadpack.allowFilter", "true")
        self.git(self.flow, "update-ref", "refs/heads/workro/old", self.base_tip())
        self.git(self.flow, "update-ref", "refs/pull/7/head", self.base_tip())
        orca = self.fake_bin / "orca"
        text = orca.read_text()
        close = '  "terminal close")\n'
        assert close in text
        text = text.replace(close, close + f'    : > "{self.root_real}/closed"\n')
        text = text.replace('case "$1 $2" in\n', 'case "$1 $2" in\n'
            '  "agent list") exit 1 ;;\n'
            '  "terminal read")\n'
            f'    [ ! -e "{self.root_real}/closed" ] || exit 1\n'
            f'    if [ -e "{self.root_real}/marker" ]; then last="AGY-SHIP-OK"; else last="esc to cancel"; fi\n'
            '    printf \'{"ok":true,"result":{"terminal":{"tail":["? for shortcuts","%s"]}}}\\n\' "$last"\n'
            '    exit 0 ;;\n', 1)
        orca.write_text(text)
        (self.fake_bin / "expect").write_text('#!/bin/sh\n: > "$4/driver.ready"\nwhile :; do sleep 1; done\n')
        self._write_fake_agy("exit 0")

    def base_tip(self):
        return self.git(self.origin_bare, "rev-parse", "refs/heads/main")

    def _git_instead_of_env(self):
        env = super()._git_instead_of_env()
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_1=f"url.file://{self.root_real}/flow.git.insteadOf",
                   GIT_CONFIG_VALUE_1=f"https://github.com/{FLOW}.git")
        return env

    def _write_dispatch_wrapper(self, name, **kw):
        path = super()._write_dispatch_wrapper(name, **kw)
        path.write_text(path.read_text().replace("unset GIT", f'export WORKRO_ATTACHED_REPOS="{FLOW}"\nunset GIT', 1))
        return path

    def _configure_agy_cloud(self, wrapper):
        super()._configure_agy_cloud(wrapper)
        path = self.config_dir / "local-exec.json"
        doc = json.loads(path.read_text())
        doc["remote_dispatch"]["where"] = "cloud"
        path.write_text(json.dumps(doc))

    def sweep(self):
        """One landed run of the workflow repository, as entry.py and the ledger write it, and the detached scan."""
        cfg, state = self.root_real / "scan-config", self.root_real / "scan-state"
        run = state / "entry" / "old"
        cfg.mkdir()
        (run / "engine").mkdir(parents=True)
        tip = self.base_tip()
        entry._write_json(cfg / "local-exec.json", dict(repos={FLOW: str(self.root_real)},
                                                        repo_push_urls={FLOW: f"file://{self.flow}"}))
        Ledger(str(run / "engine")).append(dict(type="receipt", node="old-impl", attempt=1, fence=1, status="completed",
                                                state="completed", branch="workro/old", commit=tip))
        entry._write_json(run / "journal.json", dict(
            run="old", auto_resume=False, repo=FLOW, phase="done", status="done", state_dir=str(run / "engine"),
            checkout=str(self.root_real), reason="ok", next_command="", children=[dict(pr=7, head=tip)],
            merges={"7": tip}, hosts=[], deferred=[], origin="starter"))
        env = dict(self._clean_git_env(), HOME=str(self.fake_home), PATH=str(self.fake_bin), WORKRO_CONFIG_DIR=str(cfg),
                   WORKRO_STATE_DIR=str(state), PYTHONPATH=str(Path.cwd() / "src"),
                   ORCA_AGENT_SESSION_ID="caller", ORCA_AGENT_SESSION_SPAWN_TOKEN="synthetic")
        subprocess.run([sys.executable, "-B", "-c", "import sys; from workro import host_reservations as h; "
                        "h.register_state_dir(sys.argv[1])", str(run / "engine")], env=env, check=True)
        env["PATH"] += os.pathsep + os.environ["PATH"]
        p = subprocess.run([sys.executable, "-B", "-c", SWEEP], env=env, capture_output=True, text=True)
        assert p.returncode == 0, p.stderr

    def writer(self, scan):
        try:
            limit = time.monotonic() + 60
            while not (metas := list(self.agy_state.glob("agy-tasks/*/meta.json"))) and time.monotonic() < limit:
                time.sleep(.1)
            branch = json.loads(metas[0].read_text())["branch"]
            if scan == "scan":
                self.sweep()
            elif scan == "other":
                self.git(self.flow, "update-ref", "refs/heads/workro/new", self.base_tip())
            work = self.root_real / "writer"
            self.git(self.root_real, "clone", "-q", str(self.origin_bare), str(work))
            (work / "src/app.py").write_text("def answer():\n    return 42\n")
            self.git(work, "commit", "-qam", "update app")
            self.git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
            self.tip = self.git(work, "rev-parse", "HEAD")
        except Exception as exc:
            print("writer", repr(exc), getattr(exc, "stderr", ""), file=sys.stderr)
        (self.root_real / "marker").touch()

    def drive(self, scan):
        thread = threading.Thread(target=self.writer, args=(scan,))
        thread.start()
        proc, state = self._run_driver_for_log("job", self._write_dispatch_wrapper("d.sh"))
        thread.join()
        again = self._run_driver_for_log("job", self.root_real / "d.sh")[0] if scan == "scan" else proc
        rows = [e for e in Ledger(str(state)).read_events() if e.get("node") == "job-impl"]
        got = [(e["type"], e.get("status"), e.get("reason"), e.get("exit_code"), e.get("commit") == self.tip)
               for e in rows if e["type"] in ("receipt", "unknown_submitted", "release")]
        marks = [json.loads(p.read_text())["violations"] for p in self.agy_state.glob("agy-tasks/*/ref-scope-violation.json")]
        errors = [l for l in proc.stderr.splitlines() if "job-impl" in l]
        OUT.append(f"PART {scan}; old workflow branch deleted: "
                   f"{'workro/old' not in self.git(self.flow, 'for-each-ref')}; writer rows (type, status, reason, exit, "
                   f"commit recorded): {got}; violations: {[(v['repo'], v['ref'], v['action']) for m in marks for v in m]}; "
                   f"driver exit {proc.returncode}: {errors[-1:]}")
        if again is not proc:
            OUT.append(f"same order run again (resume): exit {again.returncode}: "
                       f"{[l for l in again.stderr.splitlines() if l.startswith('workro-run: ')][-1:]}")

    def test_control(self): self.drive("control")
    def test_scan(self): self.drive("scan")
    def test_other(self): self.drive("other")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        parts = [subprocess.Popen([sys.executable, "-B", __file__, part], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True) for part in ("control", "scan", "other")]
        for part in parts:
            print(part.communicate()[0], end="")
    else:
        result = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(Case("test_" + sys.argv[1]))
        print("\n".join(OUT) if result.wasSuccessful() else f"PART {sys.argv[1]}: the script itself failed")
