"""Issue 334: agy-cloud writer ask and unpushed-commit surfacing (A1-A5).

Replays the live --where local headless shape through the real vendored
agy-dispatch.sh (driven by a fake agy binary against a bare file:// origin)
and through workro.remote_dispatch / bin/workro-run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from tests.cli_harness import CliFlowMixin
from workro import exec_local, orca_probe, remote_dispatch
from workro.ledger import Ledger, validate_event
from workro.policy import policy_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_DISPATCH = REPO_ROOT / "vendor" / "legacy" / "scripts" / "cloud" / "agy-dispatch.sh"
WORKRO_RUN = REPO_ROOT / "bin" / "workro-run"
_DISPATCH_HOST = "synth-remote-host"
_LOAD_PROBE_HOST = "synth-load-probe"

_SAFE_TOOLS = (
    "awk",
    "basename",
    "bash",
    "cat",
    "chmod",
    "cp",
    "date",
    "dirname",
    "env",
    "grep",
    "head",
    "hostname",
    "id",
    "jq",
    "mkdir",
    "mkfifo",
    "mktemp",
    "mv",
    "od",
    "paste",
    "perl",
    "printf",
    "ps",
    "pwd",
    "python3",
    "rm",
    "sed",
    "sh",
    "sleep",
    "sort",
    "tail",
    "tee",
    "tr",
    "uname",
    "wc",
)

# Run argv[1] with /bin/bash as the leader of a new session (portable setsid; macOS has no setsid(1)).
_DETACH_PY = "import os, sys; os.setsid(); os.execv('/bin/bash', ['/bin/bash', '-c', sys.argv[1]])"


def _process_table() -> dict[int, tuple[int, int, str]] | None:
    """Return {pid: (ppid, pgid, stat)} from ps (Linux and macOS), or None when ps is unusable."""
    ps = shutil.which("ps") or "/bin/ps"
    try:
        proc = subprocess.run(
            [ps, "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "stat="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    table: dict[int, tuple[int, int, str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and all(p.isdigit() for p in parts[:3]):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3])
    return table or None


def _launched_tree(table: dict[int, tuple[int, int, str]], roots: set[int], excluded_groups: set[int]) -> set[int]:
    """Processes in the recorded terminal sessions' groups, their descendants, and those descendants' groups."""
    groups = set(roots) - excluded_groups
    members = {pid for pid, (_ppid, pgid, _stat) in table.items() if pgid in groups}
    while True:
        grown = {pid for pid, (ppid, _pgid, _stat) in table.items() if ppid in members}
        groups |= {table[pid][1] for pid in members | grown} - excluded_groups
        grown |= {pid for pid, (_ppid, pgid, _stat) in table.items() if pgid in groups}
        if grown <= members:
            return members
        members |= grown


def _signal_pid(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def _stop_groups_without_ps(roots: set[int]) -> None:
    """Fallback without ps: TERM the terminal sessions (the runner forwards it to agy's group), then KILL."""
    for sig, grace in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 0.0)):
        live = set()
        for root in roots:
            try:
                os.killpg(root, sig)
                live.add(root)
            except OSError:
                pass
        deadline = time.monotonic() + grace
        while live and time.monotonic() < deadline:
            for root in list(live):
                try:
                    os.killpg(root, 0)
                except OSError:
                    live.discard(root)
            time.sleep(0.05)

_SYNTH_SK = "sk" + "-synthsecret1234567890abcd"
_SYNTH_GH = "gh" + "p_" + ("a" * 30)
_SYNTH_BEARER = "Ab3Cd6Ef9Gh2Ij5Kl8Mn1Op4"
_COMMIT_ALLOWED_CHANGE = (
    'printf "def answer():\n    return 42\n" > src/app.py\n'
    'git add src/app.py && git commit -q -m "update app" || exit 3\n'
)


def _signed_policy(repos: dict, legacy: dict) -> dict:
    doc = {"version": 1, "repos": repos, "legacy_policy": legacy}
    doc["sha256"] = policy_digest(doc)
    return doc


class AgyCloudAskSurfacingTests(CliFlowMixin, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root_real = Path(os.path.realpath(str(self.root)))
        self.fake_home = self.root_real / "agy_home"
        self.fake_bin = self.root_real / "agy_bin"
        self.agy_state = self.root_real / "agy_cloud_state"
        self.origin_bare = self.root_real / "origin.git"
        self.fake_home.mkdir()
        self.fake_bin.mkdir()
        self.agy_state.mkdir()

        for tool in _SAFE_TOOLS:
            resolved = shutil.which(tool)
            if resolved and not (self.fake_bin / tool).exists():
                os.symlink(resolved, self.fake_bin / tool)
        git_path = shutil.which("git")
        self.assertIsNotNone(git_path, "git is required")
        git_dir = Path(str(git_path)).parent
        for name in ("git", "git-upload-pack", "git-receive-pack"):
            src = git_dir / name
            if (src.exists() or src.is_symlink()) and not (self.fake_bin / name).exists():
                os.symlink(os.path.realpath(src) if src.exists() else src, self.fake_bin / name)

        # Push the synthetic repo from CliFlowMixin to a bare file:// origin.
        self.git(self.root_real, "init", "--bare", "-q", str(self.origin_bare))
        self.git(self.origin_bare, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.repo_dir, "branch", "-M", "main")
        self.git(self.repo_dir, "remote", "add", "origin", f"file://{self.origin_bare}")
        self.git(self.repo_dir, "push", "-q", "origin", "main")

        # Operator policy files for real agy-dispatch.sh egress-gate.
        self.agy_policy_file = self.root_real / "agy-repo-policy.json"
        self.agy_policy_file.write_text(
            json.dumps({self.REPO: {"local_only": False}}) + "\n",
            encoding="utf-8",
        )
        self.agy_lane_file = self.root_real / "agy-cloud-lane.md"
        self.agy_lane_file.write_text(f"|{self.REPO}|\n", encoding="utf-8")
        self.agy_settings_file = self.root_real / "agy-settings.json"
        launch_dir = self.agy_state / "agy-launch"
        launch_dir.mkdir(parents=True, exist_ok=True)
        self.agy_settings_file.write_text(
            json.dumps({"trustedWorkspaces": [os.path.realpath(str(launch_dir))]}),
            encoding="utf-8",
        )

        # Fake orca supporting repo list, worktree create, terminal create (launching real
        # launch.sh -> run-headless.py -> fake agy), and terminal close.
        repo_real = os.path.realpath(str(self.repo_dir))
        repo_list_json = json.dumps({
            "id": "req_1",
            "ok": True,
            "result": {"repos": [{"id": self.REPO_PROJECT_ID, "path": repo_real}], "repoIconIds": {}},
        })
        flags_text = " ".join(sorted(orca_probe.REQUIRED_WORKER_START_FLAGS))
        agents_text = " ".join(sorted(orca_probe.VALID_ORCA_AGENTS))
        child_wt_base = self.root_real / "child_wts"
        child_wt_base.mkdir()
        self.launched_sessions = self.root_real / "launched_sessions.txt"
        fake_orca = self.fake_bin / "orca"
        fake_orca.write_text(
            "#!/bin/sh\n"
            'case "$1 $2" in\n'
            '  "repo list")\n'
            f"    printf '%s\\n' '{repo_list_json}'\n"
            "    exit 0 ;;\n"
            '  "worktree create")\n'
            "    shift 2; name=''; base=''\n"
            '    while [ $# -gt 0 ]; do\n'
            '      case "$1" in\n'
            '        --name) name="$2"; shift 2 ;;\n'
            '        --base-branch) base="$2"; shift 2 ;;\n'
            '        *) shift ;;\n'
            "      esac\n"
            "    done\n"
            f'    dest="{child_wt_base}/$name"\n'
            f'    git -C "{repo_real}" worktree add --detach -q "$dest" "$base" || exit 1\n'
            f'    printf \'{{"ok":true,"result":{{"worktree":{{"id":"{self.REPO_PROJECT_ID}::%s"}}}}}}\\n\' "$dest"\n'
            "    exit 0 ;;\n"
            '  "worktree rm")\n'
            "    printf '{\"ok\":true,\"result\":{\"removed\":true}}\\n'\n"
            "    exit 0 ;;\n"
            '  "terminal create")\n'
            "    shift 2; cmd=''\n"
            '    while [ $# -gt 0 ]; do\n'
            '      case "$1" in\n'
            '        --command) cmd="$2"; shift 2 ;;\n'
            '        *) shift ;;\n'
            "      esac\n"
            "    done\n"
            # Real Orca runs the terminal inside its own server process, so the launched
            # agy outlives the dispatch call. The dispatch subprocess is spawned with
            # start_new_session=True and its whole process group is reaped when it returns
            # (remote_dispatch._run_wait), so a plain `&` child here would be killed with it
            # whenever the fake agy has not finished yet (slow or loaded runner). Start the
            # launch command in its own session, and record its id for tearDown.
            f'    "{sys.executable}" -I -B -c "{_DETACH_PY}" "$cmd" </dev/null >/dev/null 2>&1 &\n'
            f'    printf \'%s\\n\' "$!" >> "{self.launched_sessions}"\n'
            '    printf \'{"terminal":"term-s9-1"}\\n\'\n'
            "    exit 0 ;;\n"
            '  "terminal close")\n'
            "    printf '{\"ok\":true,\"result\":{\"close\":{\"handle\":\"term-s9-1\",\"ptyKilled\":true}}}\\n'\n"
            "    exit 0 ;;\n"
            "  *)\n"
            f'    printf "%s %s\\n" "{flags_text}" "{agents_text}"\n'
            "    exit 0 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        fake_orca.chmod(0o755)

        # The load probe accepts only the load command. Keep dispatch forwarding local.
        fake_ssh = self.fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/sh\n"
            '[ "$#" -ge 2 ] || exit 64\n'
            "for arg do host=$command; command=$arg; done\n"
            'case "$host" in\n'
            f"  {_LOAD_PROBE_HOST})\n"
            '    [ "$command" = "cat /proc/loadavg" ] || exit 64\n'
            "    printf '0.10 0.20 0.30 1/2 3\\n' ;;\n"
            f'  {_DISPATCH_HOST}) exec /bin/sh -c "$command" ;;\n'
            "  *) exit 64 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)

        fake_expect = self.fake_bin / "expect"
        fake_expect.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        fake_expect.chmod(0o755)

        self.cap_script = self.root_real / "fake_cap.sh"
        self.cap_script.write_text(
            "#!/bin/sh\n"
            'now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")\n'
            "printf '实时余量（阈值 10%%，生成于 %s）\\n' \"$now\"\n"
            "printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'\n"
            "printf 'agy      acct-g1   Gemini Models/weekly 85%% · Gemini Models/5h 90%% · 够用的组：Gemini Models 可用     -                 实测/agy\\n'\n",
            encoding="utf-8",
        )
        self.cap_script.chmod(0o755)

    def tearDown(self) -> None:
        try:
            self._stop_launched_terminals()
        finally:
            super().tearDown()

    def _stop_launched_terminals(self) -> None:
        """Stop every process a fake terminal started (normally all have exited by now).

        The headless runner starts agy in a session of its own, so killing the terminal
        session alone would orphan agy and leave it writing into the fixture. Freeze the
        whole tree first (SIGSTOP, repeated until no new process appears, so nothing can
        fork or exit-and-forward in between), then SIGKILL it and wait until it is gone.
        """
        try:
            raw_ids = self.launched_sessions.read_text(encoding="utf-8").split()
        except OSError:
            return
        roots = {int(r) for r in raw_ids if r.isdigit() and int(r) > 1}
        if not roots:
            return
        excluded = {os.getpid(), os.getppid(), 1}
        excluded_groups = {os.getpgrp(), 0, 1}
        frozen: set[int] = set()
        for _ in range(100):
            table = _process_table()
            if table is None:
                _stop_groups_without_ps(roots)
                return
            tree = _launched_tree(table, roots, excluded_groups) - excluded
            new = sorted(tree - frozen)
            if not new:
                break
            for pid in new:
                _signal_pid(pid, signal.SIGSTOP)
            frozen.update(new)
        for pid in frozen:
            _signal_pid(pid, signal.SIGKILL)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            table = _process_table()
            if table is None or not any(pid in table and "Z" not in table[pid][2] for pid in frozen):
                break
            time.sleep(0.05)

    def _write_fake_agy(self, body: str) -> None:
        fake_agy = self.fake_bin / "agy"
        fake_agy.write_text(
            "#!/bin/sh\n"
            'case "$1" in models) printf "gemini-4-neon\\tfixture model\\n"; exit 0 ;; esac\n'
            '[ "$1 $2" != "-p /usage" ] || { printf "{}\\n"; exit 0; }\n'
            '[ "$1" = "-p" ] || exit 64\n'
            f"{body}\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)

    def _clean_git_env(self) -> dict[str, str]:
        """Return an env stripped of caller Git config/repo overrides with file:// allowed."""
        stripped_keys = {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_SYSTEM",
            "GIT_ALLOW_PROTOCOL",
        }
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in stripped_keys and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
        }
        env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
        })
        return env

    def git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "-C", str(repo), *args],
            env=self._clean_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout.decode("utf-8", "replace").strip()

    def _git_instead_of_env(self) -> dict[str, str]:
        """Map https://github.com/<REPO>.git -> file://<origin_bare> independent of global gitconfig."""
        return {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{self.origin_bare}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{self.REPO}.git",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
        }

    def _write_dispatch_wrapper(
        self,
        name: str,
        *,
        before_wait_hook: str = "",
        wait_stderr_log: Path | None = None,
        wait_out: Path | None = None,
    ) -> Path:
        """Thin wrapper exporting isolated test env vars, then execing the REAL agy-dispatch.sh."""
        wrapper = self.root_real / name
        hook_block = ""
        if before_wait_hook:
            hook_block = f'if [ "$1" = "wait" ]; then\n{before_wait_hook}\nfi\n'
        if wait_stderr_log is not None:
            wait_exec = (
                f'  "{self.fake_bin / "bash"}" "{AGY_DISPATCH}" wait --poll 1 "$@" 2>"{wait_stderr_log}"; _rc=$?\n'
                f'  cat "{wait_stderr_log}" >&2\n'
                '  exit "$_rc"\n'
            )
        else:
            wait_exec = f'  exec "{self.fake_bin / "bash"}" "{AGY_DISPATCH}" wait --poll 1 "$@"\n'
        if wait_out is not None:
            wait_exec = f'  set -- --out "{wait_out}" "$@"\n' + wait_exec
        git_exports = "".join(
            f"export {k}={shlex.quote(v)}\n" for k, v in self._git_instead_of_env().items()
        )
        wrapper.write_text(
            "#!/bin/sh\n"
            f'export HOME="{self.fake_home}"\n'
            f'export PATH="{self.fake_bin}"\n'
            f'export WORKRO_CLOUD_STATE_DIR="{self.agy_state}"\n'
            f'export WORKRO_CLOUD_PAUSE_FILE="{self.root_real / "no-pause"}"\n'
            f'export WORKRO_REPO_POLICY="{self.agy_policy_file}"\n'
            f'export WORKRO_CLOUD_LANE_FILE="{self.agy_lane_file}"\n'
            f'export WORKRO_POLICY_REQUIRED="{self.REPO}"\n'
            f'export WORKRO_AGY_SETTINGS_FILE="{self.agy_settings_file}"\n'
            f'export WORKRO_VENDOR_ROOT="{REPO_ROOT / "vendor" / "legacy"}"\n'
            "unset GIT_CONFIG_PARAMETERS\n"
            f"{git_exports}"
            f"{hook_block}"
            'if [ "$1" = "wait" ]; then\n'
            '  shift\n'
            f"{wait_exec}"
            "fi\n"
            f'exec "{self.fake_bin / "bash"}" "{AGY_DISPATCH}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        return wrapper

    def _configure_agy_cloud(self, wrapper: Path) -> None:
        repo_real = os.path.realpath(str(self.repo_dir))
        lanes_doc = {
            "stages": [
                {"name": "build", "placement_constraint": "any"},
                {"name": "review", "placement_constraint": "any"},
            ],
            "lanes": [
                {
                    "id": "agy-cloud",
                    "agent": "agy",
                    "account_lane": "agy",
                    "placement": "agy_cloud",
                    "priority": 0,
                    "key": "direct",
                    "status": "live",
                    "entry": "scripts/cloud/agy-dispatch.sh",
                    "submit_point": "remote_dispatch_invoked",
                    "reject_codes": [17, "REJECTED_PREFLIGHT"],
                    "probe": "fixture probe",
                    "source": "plan §7",
                }
            ],
        }
        local_exec = {
            "repos": {self.REPO: repo_real},
            "repo_push_urls": {self.REPO: f"file://{self.origin_bare}"},
            "repo_selectors": {self.REPO: f"id:{self.REPO_PROJECT_ID}"},
            "entries": {"orca_cmd": str(self.fake_bin / "orca"), "git_cmd": str(self.fake_bin / "git")},
            "remote_dispatch_script": str(wrapper),
            "remote_host": _LOAD_PROBE_HOST,
            "remote_dispatch": {
                "worktree": f"id:{self.REPO_PROJECT_ID}::{repo_real}",
                "where": "local",
                "wait_timeout_s": 60,
            },
            "remote_dispatch_by_lane": {"agy-cloud": {"host": _DISPATCH_HOST}},
        }
        self.write_operator_configs(lanes=lanes_doc, local_exec=local_exec)
        legacy = {"repos": {self.REPO: {"local_only": False, "repo_class": "normal"}}}
        (self.config_dir / "legacy-policy.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.config_dir / "config.json").write_text(
            json.dumps({"legacy_repo_policy_path": "legacy-policy.json"}), encoding="utf-8"
        )
        (self.config_dir / "repo-policy.json").write_text(
            json.dumps(_signed_policy({self.REPO: {"local_only": False, "repo_class": "normal"}}, legacy)),
            encoding="utf-8",
        )
        (self.config_dir / "routing.json").write_text(
            json.dumps({
                "ratings": [
                    {
                        "id": "impl-agy",
                        "source": "catalog/model-info.json#gemini-4-neon/high",
                        "task_type": "implement",
                        "agent": "agy",
                        "family": "google",
                        "group": "Gemini Models",
                        "model": "gemini-4-neon",
                        "effort": "high",
                        "priority": 0,
                    }
                ],
                "groups": {"Gemini Models": ["google"]},
                "group_members": {"Gemini Models": ["acct-g1"]},
                "model_tiers": {"gemini-4-neon": "L"},
            }),
            encoding="utf-8",
        )

    def _origin_ref_sha(self, branch: str) -> str:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.origin_bare), "rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
            env=self._clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def _origin_rev_list(self, branch: str) -> list[str]:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.origin_bare), "rev-list", f"{self.base_sha}..refs/heads/{branch}"],
            env=self._clean_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]

    def _origin_show(self, spec: str) -> str:
        proc = subprocess.run(
            ["git", "--git-dir", str(self.origin_bare), "show", spec],
            env=self._clean_git_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    def _agy_snapshot(self) -> dict:
        snap = self.fresh_snapshot()
        snap["accounts"].append({
            "lane": "agy",
            "account": "acct-g1",
            "family": "google",
            "group": "Gemini Models",
            "paid": False,
            "state": "enough",
            "windows": {"5h": 100, "7d": 80},
            "cooldown_until": None,
            "reset_at": None,
        })
        return snap

    def _dispatch_and_collect(
        self,
        item_ref: str,
        wrapper: Path,
        *,
        owned_files: list[str] | None = None,
    ) -> tuple[remote_dispatch.CollectResult, dict, Ledger]:
        self.state = str(self.root / f"state_{item_ref}")
        self._configure_agy_cloud(wrapper)
        self.intake_plan_claim(item_ref=item_ref, owned_files=owned_files or ["src/app.py"])
        with patch("workro.cli.readings.snapshot", return_value=self._agy_snapshot()):
            rcode, rrows, _ = self.invoke("route", item_ref, "--placement", "agy-cloud")
        self.assertEqual(rcode, 0, rrows)

        clean_env = self._clean_git_env()
        clean_env.update({
            "PATH": f"{self.fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.fake_home),
            **self._git_instead_of_env(),
        })
        with patch.dict(os.environ, clean_env, clear=True):
            dcode, drows, _ = self.invoke("dispatch", item_ref, "--spec-file", str(self.spec_file))
            self.assertEqual(dcode, 0, drows)
            row = drows[0]
            fields = {k: row[k] for k in exec_local.ExecutionResult.__dataclass_fields__ if k in row}
            ex = exec_local.ExecutionResult(**fields)
            ledger = Ledger(self.state)
            cres = remote_dispatch.collect_remote(ex, ledger=ledger, timeout_s=45.0)

        events = ledger.read_events()
        for ev in events:
            self.assertEqual(validate_event(ev), ev)
        rcpts = [e for e in events if e["type"] == "receipt" and e.get("node") == item_ref]
        self.assertTrue(rcpts, f"no receipt recorded for {item_ref}: {events}")
        return cres, rcpts[-1], ledger

    def _run_driver_for_log(self, run_id: str, wrapper: Path) -> tuple[subprocess.CompletedProcess, Path]:
        self._configure_agy_cloud(wrapper)
        task_file = self.root_real / f"task_{run_id}.md"
        task_file.write_text("Update src/app.py for issue 334 replay.\n", encoding="utf-8")
        state_dir = self.root_real / f"driver_state_{run_id}"
        env = {
            "PATH": f"{self.fake_bin}{os.pathsep}{REPO_ROOT / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.root_real),
            "WORKRO_CONFIG_DIR": os.path.realpath(str(self.config_dir)),
            "WORKRO_CAPACITY_SCRIPT": str(self.cap_script),
            "PYTHONPATH": str(REPO_ROOT / "src"),
            **self._git_instead_of_env(),
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(WORKRO_RUN),
                "--task-file",
                str(task_file),
                "--repo",
                self.REPO,
                "--allowed-file",
                "src/app.py",
                "--verify",
                "true",
                "--data-level",
                "normal",
                "--title",
                f"test: {run_id}",
                "--run-id",
                run_id,
                "--state-dir",
                str(state_dir),
                "--timeout",
                "60",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        return proc, state_dir

    def test_a1_committed_change_and_cloud_ask_pushes_and_records_pointer(self) -> None:
        """A1: allowed commit + committed CLOUD_ASK.md + exit 0 without marker pushes both and records pointer."""
        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "Question: confirm expected return value.\\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            'printf \'{"status":"SUCCESS","response":"Paused with question in CLOUD_ASK.md."}\\n\'\n'
            "exit 0"
        )
        wrapper = self._write_dispatch_wrapper("dispatch_a1.sh")
        cres, rcpt, ledger = self._dispatch_and_collect("impl-a1", wrapper)
        branch = "workro/impl-a1"

        tip_sha = self._origin_ref_sha(branch)
        self.assertTrue(tip_sha, f"expected task branch {branch} pushed to fake origin")
        commits = self._origin_rev_list(branch)
        self.assertEqual(len(commits), 2, f"expected 2 commits on {branch}, got {commits}")
        self.assertEqual(commits[0], tip_sha)
        self.assertIn("return 42", self._origin_show(f"{tip_sha}:src/app.py"))
        self.assertIn("confirm expected return value", self._origin_show(f"{tip_sha}:CLOUD_ASK.md"))

        self.assertEqual((cres.outcome, cres.exit_code, cres.commit), ("needs_human", 20, tip_sha))
        self.assertEqual(rcpt["status"], "needs_human")
        self.assertEqual(rcpt["exit_code"], 20)
        self.assertEqual(rcpt.get("report_path"), "CLOUD_ASK.md")
        self.assertEqual(rcpt.get("commit"), tip_sha)
        expected_pointer = f"question in CLOUD_ASK.md on branch {branch} at {tip_sha}"
        self.assertIn(expected_pointer, rcpt.get("ask_lines") or [])
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "impl-a1")[0], expected_pointer)

        # Replay through bin/workro-run to verify the pointer line lands in the run log.
        proc, state_dir = self._run_driver_for_log("a1run", wrapper)
        self.assertNotEqual(proc.returncode, 0)
        drv_branch = "workro/a1run-impl"
        drv_tip = self._origin_ref_sha(drv_branch)
        self.assertTrue(drv_tip, f"driver run did not push {drv_branch}: {proc.stderr}")
        self.assertEqual(len(self._origin_rev_list(drv_branch)), 2)
        drv_pointer = f"question in CLOUD_ASK.md on branch {drv_branch} at {drv_tip}"
        self.assertIn(drv_pointer, proc.stderr)
        drv_rcpt = [e for e in Ledger(str(state_dir)).read_events() if e["type"] == "receipt"][-1]
        self.assertEqual((drv_rcpt["status"], drv_rcpt.get("report_path"), drv_rcpt.get("commit")),
                         ("needs_human", "CLOUD_ASK.md", drv_tip))

    def test_error_with_committed_question_does_not_publish(self) -> None:
        self._write_fake_agy(
            _COMMIT_ALLOWED_CHANGE
            + 'printf "Question: confirm scope.\n" > CLOUD_ASK.md\n'
            + 'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            + 'printf \'{"status":"ERROR"}\\n\'\n'
            + 'exit 1\n'
        )
        wrapper = self._write_dispatch_wrapper("dispatch_error_ask.sh")
        result, receipt, _ = self._dispatch_and_collect("impl-error-ask", wrapper)
        self.assertEqual((result.outcome, result.exit_code), ("needs_human", 20))
        self.assertEqual(self._origin_ref_sha("workro/impl-error-ask"), "", "failed writer published its task ref")
        self.assertEqual(receipt["ask_lines"], ["Question: confirm scope."])

    def test_a2_uncommitted_cloud_ask_is_committed_pushed_and_recorded(self) -> None:
        """A2: allowed commit + uncommitted CLOUD_ASK.md commits CLOUD_ASK.md, pushes both, and records ask."""
        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "Question: uncommitted ask needs decision.\\n" > CLOUD_ASK.md\n'
            'printf \'{"status":"SUCCESS","response":"Wrote CLOUD_ASK.md without committing it."}\\n\'\n'
            "exit 0"
        )
        wrapper = self._write_dispatch_wrapper("dispatch_a2.sh")
        cres, rcpt, ledger = self._dispatch_and_collect("impl-a2", wrapper)
        branch = "workro/impl-a2"

        tip_sha = self._origin_ref_sha(branch)
        self.assertTrue(tip_sha, f"expected task branch {branch} pushed to fake origin")
        commits = self._origin_rev_list(branch)
        self.assertEqual(len(commits), 2, f"expected 2 commits (work + auto-committed ask), got {commits}")
        self.assertEqual(commits[0], tip_sha)
        self.assertIn("uncommitted ask needs decision", self._origin_show(f"{tip_sha}:CLOUD_ASK.md"))
        self.assertIn("return 42", self._origin_show(f"{tip_sha}:src/app.py"))

        self.assertEqual((cres.outcome, cres.exit_code, cres.commit), ("needs_human", 20, tip_sha))
        self.assertEqual(rcpt["status"], "needs_human")
        self.assertEqual(rcpt.get("report_path"), "CLOUD_ASK.md")
        self.assertEqual(rcpt.get("commit"), tip_sha)
        expected_pointer = f"question in CLOUD_ASK.md on branch {branch} at {tip_sha}"
        self.assertEqual(rcpt["ask_lines"][0], expected_pointer)
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "impl-a2")[0], expected_pointer)

        # Ignored uncommitted regular CLOUD_ASK.md (via .git/info/exclude) is still committed, pushed, and recorded.
        self._write_fake_agy(
            'printf "def answer():\\n    return 43\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "/CLOUD_ASK.md\\n" >> .git/info/exclude\n'
            'printf "Question: ignored uncommitted ask needs decision.\\n" > CLOUD_ASK.md\n'
            'printf \'{"status":"SUCCESS","response":"Wrote ignored CLOUD_ASK.md without committing it."}\\n\'\n'
            "exit 0"
        )
        wrapper_ign = self._write_dispatch_wrapper("dispatch_a2_ignored.sh")
        cres_i, rcpt_i, ledger_i = self._dispatch_and_collect("impl-a2-ign", wrapper_ign)
        branch_i = "workro/impl-a2-ign"
        tip_i = self._origin_ref_sha(branch_i)
        self.assertTrue(tip_i, f"expected task branch {branch_i} pushed to fake origin")
        self.assertEqual(len(self._origin_rev_list(branch_i)), 2)
        self.assertIn("ignored uncommitted ask needs decision", self._origin_show(f"{tip_i}:CLOUD_ASK.md"))
        self.assertIn("return 43", self._origin_show(f"{tip_i}:src/app.py"))
        self.assertEqual((cres_i.outcome, cres_i.exit_code, cres_i.commit), ("needs_human", 20, tip_i))
        self.assertEqual(rcpt_i["status"], "needs_human")
        self.assertEqual(rcpt_i.get("report_path"), "CLOUD_ASK.md")
        self.assertEqual(rcpt_i.get("commit"), tip_i)
        expected_pointer_i = f"question in CLOUD_ASK.md on branch {branch_i} at {tip_i}"
        self.assertEqual(rcpt_i["ask_lines"][0], expected_pointer_i)
        self.assertIn("Question: ignored uncommitted ask needs decision.", rcpt_i["ask_lines"])
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger_i.read_events(), "impl-a2-ign")[0], expected_pointer_i)

    def test_a3_commits_without_cloud_ask_or_done_marker_pushed_and_needs_human(self) -> None:
        """A3: commits on task branch, no CLOUD_ASK.md, no completion marker -> pushed and needs_human with sha."""
        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "partial work" || exit 3\n'
            'printf \'{"status":"SUCCESS","response":"Finished step 1 but stopped without done marker."}\\n\'\n'
            "exit 0"
        )
        wrapper = self._write_dispatch_wrapper("dispatch_a3.sh")
        cres, rcpt, ledger = self._dispatch_and_collect("impl-a3", wrapper)
        branch = "workro/impl-a3"

        tip_sha = self._origin_ref_sha(branch)
        self.assertTrue(tip_sha, f"expected task branch {branch} pushed to fake origin")
        commits = self._origin_rev_list(branch)
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0], tip_sha)

        self.assertEqual((cres.outcome, cres.exit_code, cres.commit), ("needs_human", 20, tip_sha))
        self.assertEqual(rcpt["status"], "needs_human")
        self.assertEqual(rcpt["exit_code"], 20)
        self.assertEqual(rcpt.get("commit"), tip_sha)
        self.assertNotIn("report_path", rcpt)
        self.assertTrue(rcpt.get("ask_lines"))
        self.assertIn(tip_sha, rcpt["ask_lines"][0])
        self.assertIn(branch, rcpt["ask_lines"][0])
        self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), "impl-a3"), rcpt["ask_lines"])

        # Missing or malformed headless-result.json after status appears must still yield needs_human with tip sha.
        for tag, action in (
            ("miss", 'rm -f "$(dirname "$_f")/headless-result.json"'),
            ("bad", 'printf "{not-valid-json" > "$(dirname "$_f")/headless-result.json"'),
        ):
            item_ref = f"impl-a3-{tag}"
            hook = (
                'for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do\n'
                f'  for _f in "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/{item_ref}-*/headless-status.json; do\n'
                f'    [ -f "$_f" ] && {action} && break 2\n'
                "  done\n"
                "  sleep 0.1\n"
                "done"
            )
            w = self._write_dispatch_wrapper(f"dispatch_a3_{tag}.sh", before_wait_hook=hook)
            cres_x, rcpt_x, _ = self._dispatch_and_collect(item_ref, w)
            br_x = f"workro/{item_ref}"
            tip_x = self._origin_ref_sha(br_x)
            self.assertTrue(tip_x, f"{tag}: expected branch {br_x} pushed")
            self.assertEqual((cres_x.outcome, cres_x.exit_code, cres_x.commit), ("needs_human", 20, tip_x))
            self.assertEqual(rcpt_x["status"], "needs_human")
            self.assertEqual(rcpt_x["exit_code"], 20)
            self.assertEqual(rcpt_x.get("commit"), tip_x)
            self.assertNotIn("report_path", rcpt_x)
            self.assertIn(tip_x, (rcpt_x.get("ask_lines") or [""])[0])

    def test_a4_out_of_scope_commit_refuses_push_and_keeps_existing_receipt(self) -> None:
        """A4: commit touching a file outside allowed list -> no push, clone kept, receipt/message as today."""
        self._write_fake_agy(
            'printf "VALUE = 99\\n" > src/other.py\n'
            'git add src/other.py && git commit -q -m "out of scope" || exit 3\n'
            'printf "Question: touched outside file.\\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            'printf \'{"status":"SUCCESS","response":"Stopped after out-of-scope edit."}\\n\'\n'
            "exit 0"
        )
        wrapper = self._write_dispatch_wrapper("dispatch_a4.sh")
        cres, rcpt, _ = self._dispatch_and_collect("impl-a4", wrapper, owned_files=["src/app.py"])
        branch = "workro/impl-a4"

        self.assertEqual(self._origin_ref_sha(branch), "", "out-of-scope commit must never be pushed")
        self.assertEqual((cres.outcome, cres.exit_code, cres.commit, cres.reason),
                         ("needs_human", 20, None, "needs_human: 需要人工介入"))
        self.assertEqual(rcpt["status"], "needs_human")
        self.assertEqual(rcpt["exit_code"], 20)
        self.assertEqual(rcpt["reason"], "needs_human: 需要人工介入")
        self.assertNotIn("commit", rcpt)
        self.assertNotIn("report_path", rcpt)
        self.assertEqual(rcpt.get("ask_lines"), ["Question: touched outside file."])

        # Clone directory is kept for human inspection.
        meta_files = list((self.agy_state / "agy-tasks").glob("impl-a4-*/meta.json"))
        self.assertEqual(len(meta_files), 1)
        clone_dir = Path(json.loads(meta_files[0].read_text(encoding="utf-8"))["clone_dir"])
        self.assertTrue(clone_dir.is_dir(), f"expected clone kept at {clone_dir}")

        # Committed ask plus an unrelated untracked file also refuses push while preserving ask_lines.
        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "Question: choose a value.\\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            'printf "stray\\n" > stray.txt\n'
            'printf \'{"status":"SUCCESS","response":"Left stray file."}\\n\'\n'
            "exit 0"
        )
        wrapper_dirty = self._write_dispatch_wrapper("dispatch_a4_dirty.sh")
        cres_d, rcpt_d, _ = self._dispatch_and_collect("impl-a4-dirty", wrapper_dirty, owned_files=["src/app.py"])
        self.assertEqual(self._origin_ref_sha("workro/impl-a4-dirty"), "", "dirty clone must never be pushed")
        self.assertEqual((cres_d.outcome, cres_d.exit_code, cres_d.commit, cres_d.reason),
                         ("needs_human", 20, None, "needs_human: 需要人工介入"))
        self.assertNotIn("commit", rcpt_d)
        self.assertNotIn("report_path", rcpt_d)
        self.assertEqual(rcpt_d.get("ask_lines"), ["Question: choose a value."])

    def test_a5_headless_result_response_scrubbed_bounded_and_malformed_safe(self) -> None:
        """A5: response text is scrubbed and bounded with the ask; missing/malformed file changes nothing else."""
        long_line = "R" * 500
        resp_lines = [
            f"Summary: secret {_SYNTH_SK} {_SYNTH_GH} Bearer {_SYNTH_BEARER}",
            long_line,
            *[f"detail-line-{i:02d}" for i in range(1, 45)],
        ]
        resp_payload = json.dumps({"status": "SUCCESS", "response": "\n".join(resp_lines)})
        payload_file = self.root_real / "a5_response.json"
        payload_file.write_text(resp_payload + "\n", encoding="utf-8")

        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "Question: check response handling.\\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            f'cat "{payload_file}"\n'
            "exit 0"
        )
        wrapper_ok = self._write_dispatch_wrapper("dispatch_a5_ok.sh")
        cres, rcpt, _ = self._dispatch_and_collect("impl-a5-ok", wrapper_ok)
        tip_ok = self._origin_ref_sha("workro/impl-a5-ok")
        self.assertTrue(tip_ok)
        self.assertEqual((cres.outcome, cres.exit_code, cres.commit), ("needs_human", 20, tip_ok))
        ask_lines = rcpt.get("ask_lines") or []
        joined = "\n".join(ask_lines)
        self.assertIn(f"question in CLOUD_ASK.md on branch workro/impl-a5-ok at {tip_ok}", ask_lines[0])
        self.assertIn("Summary: secret", joined)
        for secret in (_SYNTH_SK, _SYNTH_GH, _SYNTH_BEARER):
            self.assertNotIn(secret, joined)
        self.assertLessEqual(len(ask_lines), 60)
        for ln in ask_lines:
            self.assertLessEqual(len(ln.encode("utf-8")), 400)
        self.assertNotIn("R" * 401, joined)
        self.assertNotIn("detail-line-44", joined)

        # Single-line 6000-byte response must also be bounded in wait stderr diagnostic output.
        huge_payload = self.root_real / "a5_huge.json"
        huge_payload.write_text(json.dumps({"status": "SUCCESS", "response": "B" * 6000}) + "\n", encoding="utf-8")
        wait_stderr_log = self.root_real / "a5_huge_wait.stderr"
        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "Question: bounded stderr check.\\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            f'cat "{huge_payload}"\n'
            "exit 0"
        )
        wrapper_huge = self._write_dispatch_wrapper("dispatch_a5_huge.sh", wait_stderr_log=wait_stderr_log)
        cres_h, rcpt_h, _ = self._dispatch_and_collect("impl-a5-huge", wrapper_huge)
        tip_h = self._origin_ref_sha("workro/impl-a5-huge")
        self.assertTrue(tip_h)
        self.assertEqual((cres_h.outcome, cres_h.exit_code, cres_h.commit), ("needs_human", 20, tip_h))
        wait_err = wait_stderr_log.read_text(encoding="utf-8")
        self.assertIn("B" * 400, wait_err)
        self.assertNotIn("B" * 401, wait_err)
        self.assertNotIn("B" * 401, "\n".join(rcpt_h.get("ask_lines") or []))

        # Missing headless-result.json changes nothing else about the ask push/recording.
        self._write_fake_agy(
            'printf "def answer():\\n    return 42\\n" > src/app.py\n'
            'git add src/app.py && git commit -q -m "update app" || exit 3\n'
            'printf "Question: missing result json.\\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            'printf \'{"status":"SUCCESS"}\\n\'\n'
            "exit 0"
        )
        remove_hook = (
            'for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do\n'
            '  for _f in "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/impl-a5-miss-*/headless-status.json; do\n'
            '    [ -f "$_f" ] && rm -f "$(dirname "$_f")/headless-result.json" && break 2\n'
            "  done\n"
            "  sleep 0.1\n"
            "done"
        )
        wrapper_miss = self._write_dispatch_wrapper("dispatch_a5_miss.sh", before_wait_hook=remove_hook)
        cres_m, rcpt_m, _ = self._dispatch_and_collect("impl-a5-miss", wrapper_miss)
        tip_m = self._origin_ref_sha("workro/impl-a5-miss")
        self.assertTrue(tip_m)
        self.assertEqual((cres_m.outcome, cres_m.exit_code, cres_m.commit), ("needs_human", 20, tip_m))
        self.assertEqual(rcpt_m.get("report_path"), "CLOUD_ASK.md")
        self.assertEqual(rcpt_m.get("commit"), tip_m)
        self.assertEqual(
            rcpt_m.get("ask_lines"),
            [
                f"question in CLOUD_ASK.md on branch workro/impl-a5-miss at {tip_m}",
                "Question: missing result json.",
            ],
        )

        # Malformed headless-result.json changes nothing else about the ask push/recording.
        corrupt_hook = (
            'for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do\n'
            '  for _f in "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/impl-a5-bad-*/headless-status.json; do\n'
            '    [ -f "$_f" ] && printf "{not-valid-json" > "$(dirname "$_f")/headless-result.json" && break 2\n'
            "  done\n"
            "  sleep 0.1\n"
            "done"
        )
        wrapper_bad = self._write_dispatch_wrapper("dispatch_a5_bad.sh", before_wait_hook=corrupt_hook)
        cres_b, rcpt_b, _ = self._dispatch_and_collect("impl-a5-bad", wrapper_bad)
        tip_b = self._origin_ref_sha("workro/impl-a5-bad")
        self.assertTrue(tip_b)
        self.assertEqual((cres_b.outcome, cres_b.exit_code, cres_b.commit), ("needs_human", 20, tip_b))
        self.assertEqual(rcpt_b.get("report_path"), "CLOUD_ASK.md")
        self.assertEqual(rcpt_b.get("commit"), tip_b)
        self.assertEqual(
            rcpt_b.get("ask_lines"),
            [
                f"question in CLOUD_ASK.md on branch workro/impl-a5-bad at {tip_b}",
                "Question: missing result json.",
            ],
        )


    def test_r3_1_exit_zero_without_valid_result_pushes_unmarked_commit(self) -> None:
        for suffix in ("missing", "empty", "invalid"):
            with self.subTest(result=suffix):
                item = f"impl-r31-{suffix}"
                command = {
                    "missing": f'rm -f "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/{item}-*/headless-result.json',
                    "empty": ":",
                    "invalid": "printf '{not-valid-json'",
                }[suffix]
                self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f"{command} || exit 3\nexit 0")
                wrapper = self._write_dispatch_wrapper(f"dispatch_{item}.sh")
                result, receipt, _ = self._dispatch_and_collect(item, wrapper)
                tip = self._origin_ref_sha(f"workro/{item}")
                self.assertEqual((result.outcome, result.exit_code), ("needs_human", 20))
                self.assertTrue(tip)
                self.assertEqual(result.commit, tip)
                self.assertEqual(receipt.get("commit"), tip)
                self.assertNotIn("report_path", receipt)

    def test_r3_2_malformed_result_does_not_override_observed_marker(self) -> None:
        for suffix, replacement in (("empty", "{}"), ("response", '{"response":"No marker here."}')):
            with self.subTest(result=suffix):
                item = f"impl-r32-{suffix}"
                payload = json.dumps({"status": "SUCCESS", "result": f"AGY-SHIP-OK workro/{item}"})
                self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f"printf '%s\\n' '{payload}'\n")
                wrapper = self._write_dispatch_wrapper(
                    f"dispatch_{item}.sh",
                    before_wait_hook=(
                        '_i=0\n'
                        'while [ "$_i" -lt 100 ]; do\n'
                        f'  for _f in "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/{item}-*/headless-status.json; do\n'
                        '    if [ -f "$_f" ]; then\n'
                        f'''      printf '%s\\n' '{replacement}' > "$(dirname "$_f")/headless-result.json" || exit 3\n'''
                        '      _updated=yes\n'
                        '      break 2\n'
                        '    fi\n'
                        '  done\n'
                        '  sleep 0.1\n'
                        '  _i=$((_i + 1))\n'
                        'done\n'
                        '[ "${_updated:-}" = yes ] || exit 3'
                    ),
                )
                result, receipt, _ = self._dispatch_and_collect(item, wrapper)
                tip = self._origin_ref_sha(f"workro/{item}")
                self.assertEqual((result.outcome, result.exit_code), ("pushed", 0))
                self.assertTrue(tip)
                self.assertEqual(receipt.get("commit"), tip)
                self.assertEqual(receipt["status"], "completed")

    def test_r3_3_oversized_response_keeps_scrubbed_bounded_opening(self) -> None:
        payload = self.root_real / "r33_result.json"
        response = f"Opening note: Bearer {_SYNTH_BEARER}\n" + ("Z" * (1024 * 1024)) + "\nTrailing note"
        payload.write_text(json.dumps({"status": "SUCCESS", "response": response}), encoding="utf-8")
        stderr = self.root_real / "r33_wait.stderr"
        self._write_fake_agy(
            _COMMIT_ALLOWED_CHANGE
            + 'printf "Question: confirm scope.\n" > CLOUD_ASK.md\n'
            + f'cat "{payload}"\n'
        )
        wrapper = self._write_dispatch_wrapper("dispatch_r33.sh", wait_stderr_log=stderr)
        result, receipt, _ = self._dispatch_and_collect("impl-r33", wrapper)
        tip = self._origin_ref_sha("workro/impl-r33")
        self.assertTrue(tip)
        self.assertEqual((result.outcome, result.exit_code, result.commit), ("needs_human", 20, tip))
        self.assertEqual(receipt.get("report_path"), "CLOUD_ASK.md")
        ask = "\n".join(receipt["ask_lines"])
        self.assertIn("Opening note: Bearer", ask)
        for body in (ask, stderr.read_text(encoding="utf-8")):
            self.assertNotIn(_SYNTH_BEARER, body)
            self.assertNotIn("Z" * 401, body)

    def test_r3_4_guard_refusal_keeps_original_reason(self) -> None:
        self._write_fake_agy(
            'printf "VALUE = 99\n" > src/other.py\n'
            'git add src/other.py && git commit -q -m "out of scope" || exit 3\n'
            'printf "Question: confirm scope.\n" > CLOUD_ASK.md\n'
            'git add CLOUD_ASK.md && git commit -q -m "add ask" || exit 3\n'
            'printf \'{"status":"SUCCESS","response":"Agent mentioned permission denied."}\n\'\n'
        )
        stderr = self.root_real / "r34_wait.stderr"
        wrapper = self._write_dispatch_wrapper("dispatch_r34.sh", wait_stderr_log=stderr)
        result, receipt, _ = self._dispatch_and_collect("impl-r34", wrapper)
        self.assertEqual(result.reason, "needs_human: 需要人工介入")
        self.assertEqual((result.outcome, result.exit_code, result.commit), ("needs_human", 20, None))
        self.assertEqual(receipt["reason"], "needs_human: 需要人工介入")
        self.assertEqual(receipt["ask_lines"], ["Question: confirm scope."])
        self.assertEqual(self._origin_ref_sha("workro/impl-r34"), "")
        self.assertNotIn("Agent mentioned permission denied.", stderr.read_text(encoding="utf-8"))

    def test_r3_5_clean_completion_writes_original_result_to_wait_out(self) -> None:
        result_text = "\n".join([
            "Detailed result",
            *[f"Line {i:02d} " + "x" * 400 for i in range(20)],
            "AGY-SHIP-OK workro/impl-r35",
        ])
        payload = self.root_real / "r35_result.json"
        payload.write_text(
            json.dumps({"status": "SUCCESS", "result": result_text, "response": "Separate agent response."}),
            encoding="utf-8",
        )
        self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f'cat "{payload}"\n')
        out = self.root_real / "r35_wait.out"
        wrapper = self._write_dispatch_wrapper("dispatch_r35.sh", wait_out=out)
        result, receipt, _ = self._dispatch_and_collect("impl-r35", wrapper)
        self.assertEqual((result.outcome, result.exit_code), ("pushed", 0))
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(out.read_text(encoding="utf-8"), result_text + "\n")

    def test_r4_1_surrogate_in_optional_response_does_not_block_clean_ship(self) -> None:
        """Lone surrogates in optional response text must not prevent a clean writer from shipping."""
        payload = self.root_real / "r41_result.json"
        payload.write_text(
            '{"status":"SUCCESS","result":"AGY-SHIP-OK workro/impl-r41","response":"Summary \\ud800"}\n',
            encoding="utf-8",
        )
        self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f'cat "{payload}"\n')
        out = self.root_real / "r41_wait.out"
        wrapper = self._write_dispatch_wrapper("dispatch_r41.sh", wait_out=out)
        result, receipt, _ = self._dispatch_and_collect("impl-r41", wrapper)
        tip = self._origin_ref_sha("workro/impl-r41")
        self.assertTrue(tip, "expected task branch workro/impl-r41 pushed to fake origin")
        self.assertEqual((result.outcome, result.exit_code, result.commit), ("pushed", 0, tip))
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt.get("commit"), tip)
        self.assertEqual(out.read_text(encoding="utf-8"), "AGY-SHIP-OK workro/impl-r41\n")

        # On a handoff (no done marker), a lone surrogate in response is replaced with U+FFFD and surfaced.
        handoff_payload = self.root_real / "r41_handoff.json"
        handoff_payload.write_text(
            '{"status":"SUCCESS","response":"Question \\ud800 confirm value."}\n',
            encoding="utf-8",
        )
        self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f'cat "{handoff_payload}"\n')
        wrapper_h = self._write_dispatch_wrapper("dispatch_r41_handoff.sh")
        res_h, rcpt_h, _ = self._dispatch_and_collect("impl-r41-handoff", wrapper_h)
        tip_h = self._origin_ref_sha("workro/impl-r41-handoff")
        self.assertTrue(tip_h)
        self.assertEqual((res_h.outcome, res_h.exit_code, res_h.commit), ("needs_human", 20, tip_h))
        self.assertIn("Question \ufffd confirm value.", "\n".join(rcpt_h.get("ask_lines") or []))

    def test_exit_zero_handoff_with_empty_or_missing_result(self) -> None:
        response = f"Confirm scope without Bearer {_SYNTH_BEARER}.\n" + "Q" * 500
        for suffix, result_fields in (("empty", {"result": ""}), ("missing", {})):
            with self.subTest(result=suffix):
                item = f"impl-exit-zero-{suffix}"
                payload = json.dumps({"response": response, **result_fields})
                self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f"printf '%s\\n' '{payload}'\nexit 0\n")
                wrapper = self._write_dispatch_wrapper(f"dispatch_{item}.sh")
                result, receipt, _ = self._dispatch_and_collect(item, wrapper)
                self.assertEqual((result.outcome, result.exit_code), ("needs_human", 20))
                tip = self._origin_ref_sha(f"workro/{item}")
                self.assertTrue(tip)
                self.assertEqual(result.commit, tip)
                self.assertEqual(receipt["commit"], tip)
                ask = "\n".join(receipt["ask_lines"])
                self.assertIn("Confirm scope without Bearer", ask)
                self.assertNotIn(_SYNTH_BEARER, ask)
                self.assertIn("Q" * 400, ask)
                self.assertNotIn("Q" * 401, ask)

    def test_exit_20_status_commit_without_origin_ref_is_not_recorded(self) -> None:
        self._write_fake_agy('printf \'{"status":"WAITING"}\\n\'\nexit 0\n')
        branch = "workro/impl-local-tip"
        wrapper = self._write_dispatch_wrapper(
            "dispatch_local_tip.sh",
            before_wait_hook=(
                "printf '%s\\n' 'ask-begin' 'ask| Question: confirm scope.' 'ask-end' "
                f"'status=needs_human branch={branch} commit={self.base_sha}'\n"
                "exit 20"
            ),
        )
        result, receipt, _ = self._dispatch_and_collect("impl-local-tip", wrapper)
        self.assertEqual(self._origin_ref_sha(branch), "")
        self.assertEqual((result.outcome, result.exit_code), ("needs_human", 20))
        self.assertIsNone(result.commit, "status commit is not a verified remote tip")
        self.assertNotIn("commit", receipt)
        self.assertEqual(receipt["ask_lines"], ["Question: confirm scope."])

    def test_r4_2_response_only_handoff_surfaces_bounded_scrubbed_response(self) -> None:
        """Headless handoff with nonempty string response surfaces it even when status/result metadata is absent or invalid."""
        cases = (
            ("response-only", '{"response":"Question: confirm the expected value."}'),
            (
                "invalid-meta",
                json.dumps({
                    "status": 123,
                    "result": False,
                    "response": f"Question: confirm value without {_SYNTH_SK} or Bearer {_SYNTH_BEARER}.\n" + ("Q" * 500),
                }),
            ),
        )
        for tag, raw_json in cases:
            with self.subTest(case=tag):
                item = f"impl-r42-{tag}"
                payload = self.root_real / f"r42_{tag}.json"
                payload.write_text(raw_json + "\n", encoding="utf-8")
                self._write_fake_agy(_COMMIT_ALLOWED_CHANGE + f'cat "{payload}"\n')
                wrapper = self._write_dispatch_wrapper(f"dispatch_{item}.sh")
                result, receipt, ledger = self._dispatch_and_collect(item, wrapper)
                branch = f"workro/{item}"
                tip = self._origin_ref_sha(branch)
                self.assertTrue(tip, f"{tag}: expected branch {branch} pushed")
                self.assertEqual((result.outcome, result.exit_code, result.commit), ("needs_human", 20, tip))
                self.assertEqual(receipt["status"], "needs_human")
                self.assertEqual(receipt["exit_code"], 20)
                self.assertEqual(receipt.get("commit"), tip)
                ask_lines = receipt.get("ask_lines") or []
                self.assertIn(branch, ask_lines[0])
                self.assertIn(tip, ask_lines[0])
                joined = "\n".join(ask_lines)
                if tag == "response-only":
                    self.assertIn("Question: confirm the expected value.", joined)
                else:
                    self.assertIn("Question: confirm value without", joined)
                    self.assertNotIn(_SYNTH_SK, joined)
                    self.assertNotIn(_SYNTH_BEARER, joined)
                    self.assertNotIn("Q" * 401, joined)
                    for ln in ask_lines:
                        self.assertLessEqual(len(ln.encode("utf-8")), 400)
                self.assertEqual(remote_dispatch.latest_ask_lines(ledger.read_events(), item), ask_lines)


if __name__ == "__main__":
    unittest.main()
