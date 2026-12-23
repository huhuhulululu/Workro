"""Synthetic forced-command and sequential deployment checks. No external transports."""
import contextlib
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SHA, OTHER, DIGEST = "a" * 40, "b" * 40, "c" * 64
REPO = "sample/project"
HOSTS = [dict(name=name, transport="ssh", alias="route-" + name) for name in ("A", "B")]
FILES = ("deploy-main.sh", "lib/deploy-gate.sh", "lib/deploy_gate.py", "drift-check.sh", "deploy-host.sh")
GOOD = dict(ok=True, reason="ok", commit=SHA, pointer=SHA, drift=False,
            start_check_enforced=True, release_sha256=DIGEST)
REPEATED = {"deploy_refused", "main_unconfirmed", "host_unconfirmed", "host_busy", "host_error"}


def failed_answer(reason="deploy_refused"):
    return dict(GOOD, ok=False, reason=reason, pointer=None, drift=True,
                start_check_enforced=False, release_sha256=None)


def write(path, data, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    if executable:
        path.chmod(0o700)


GIT = r'''#!/bin/sh
set -eu
case "$1" in
 clone)
    test "$#" = 6 && test "$2 $3 $4 $5" = 'PLACEHOLDER' || exit 2
    dest=$6
    mkdir "$dest"
    printf '%s\n' "$dest" > "$HOME/clone"
    test "$(ls -ld "$(dirname "$dest")" | cut -c1-10)" = 'drwx------' || exit 3
    if test -e "$HOME/interrupt"; then kill -TERM "$PPID"; fi
    echo clone >> "$HOME/log"
    ;;
 -C)
    test "$2" = "$(cat "$HOME/clone")" && test -d "$2" || exit 4
    case "$3" in
      rev-parse) cat "$HOME/main" ;;
      show) test "${4%%:*}" = "$(cat "$HOME/main")" && cat "$HOME/tree/${4#*:}" ;;
      *) exit 5 ;;
    esac ;;
 *) exit 6 ;;
esac
'''.replace("PLACEHOLDER", "--branch main -- https://github.com/" + REPO + ".git")

DEPLOY = r'''#!/bin/sh
set -eu
test "$1" = --repo && test "$2" = "$(cat "$DEST_ROOT/scripts/repository")"
test "$3" = "$(cat "$HOME/clone")" && test -d "$3"
test -z "${SRC_ROOT+x}${WORKRO_DEPLOY_SHA+x}${WORKRO_DEPLOY_ROOT+x}"
echo deploy >> "$HOME/log"
if test -e "$HOME/refuse"; then
    if test -s "$HOME/refuse"; then
        cat "$HOME/refuse" > "$DEST_ROOT/state/deploy-main/last-deployed"
    fi
    exit 3
fi
if test -f "$WORKRO_CONFIG_DIR/deploy.json"; then
    python3 -B -c 'import json, os; print(json.load(open(os.environ["WORKRO_CONFIG_DIR"]+"/deploy.json")).get("review_contexts", []))' > "$HOME/contexts"
fi
cat "$HOME/main" > "$DEST_ROOT/state/deploy-main/last-deployed"
mkdir -p "$HOME/.local/state/workro"
printf '%s\n' "$DEST_ROOT" > "$HOME/.local/state/workro/deploy-root"
echo deployed
'''

DRIFT = r'''#!/bin/sh
set -eu
echo drift >> "$HOME/log"
test "$#" = 0 && test -z "${WORKRO_DEPLOY_ROOT+x}" || exit 2
test "$WORKRO_DEPLOY_SHA" = "$(cat "$HOME/main")" && test "$SRC_ROOT" = "$(cat "$HOME/clone")" && test -d "$SRC_ROOT" || exit 2
test -z "$(find "$DEST_ROOT/release" -name '*.pyc')" && test ! -e "$HOME/drift"
'''

DOCTOR = '''import json, os, sys
from pathlib import Path
from .engine_pin import resolve_deploy_root
from .policy import resolve_config_dir
home, dest = Path(os.environ["HOME"]), Path(os.environ["DEST_ROOT"])
assert sys.dont_write_bytecode and sys.argv[1:] == ["doctor", "--start-check"]
assert not {"WORKRO_DEPLOY_ROOT", "SRC_ROOT", "WORKRO_DEPLOY_SHA"}.intersection(os.environ)
with (home / "log").open("a") as stream: print("start", file=stream)
if (home / "busy").exists(): (dest / ".deploy-lock").mkdir()
if (home / "change").exists(): (dest / "state/deploy-main/last-deployed").write_text("b" * 40)
settings = home / "doctor"
if settings.exists(): print(settings.read_text())
else:
    root, source = resolve_deploy_root(resolve_config_dir(), os.environ)
    print(json.dumps(dict(enforced=root is not None, source=source)))
sys.exit(int((home / "exit").read_text()) if (home / "exit").exists() else 0)
'''


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))

    def install(self, label="A"):
        home = self.tmp / label
        home.mkdir()
        scratch = tempfile.TemporaryDirectory(dir=os.path.realpath(tempfile.gettempdir()))
        self.addCleanup(scratch.cleanup)
        write(home / "temp-dir", os.path.realpath(scratch.name))
        root = home / "dest"
        for name, data in zip(FILES, [DEPLOY, "gate\n", "gate\n", DRIFT, (ROOT / "scripts/deploy-host.sh").read_text()]):
            write(root / "scripts" / name, data, True)
            write(home / "tree/scripts" / name, data)
        write(root / "scripts/repository", REPO + "\n")
        (root / "state/deploy-main").mkdir(parents=True)
        write(home / "main", SHA + "\n")
        write(home / "log", "")
        write(home / "bin/git", GIT, True)
        write(home / "bin/gh", '#!/bin/sh\necho unexpected >> "$HOME/log"\nexit 3\n', True)
        package = root / "release/src/workro"
        write(package / "__init__.py", "")
        write(package / "__main__.py", DOCTOR)
        for name in ("engine_pin.py", "policy.py", "schema.py", "orca_probe.py"):
            shutil.copyfile(ROOT / "src/workro" / name, package / name)
        return home

    def invoke(self, home, args=("deploy", SHA), *, env=None, original=None):
        environment = {"HOME": str(home), "PATH": str(home / "bin") + os.pathsep + os.environ["PATH"]}
        if original is not None:
            environment["SSH_ORIGINAL_COMMAND"] = original
        environment.update(env or {})
        if original is None:
            environment["TMPDIR"] = (home / "temp-dir").read_text()
        environment = {k: v for k, v in environment.items() if v is not None}
        result = subprocess.run([str(home / "dest/scripts/deploy-host.sh"), *args], cwd=self.tmp,
                                capture_output=True, text=True, env=environment, timeout=20)
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stderr)
        self.assertLessEqual(len(result.stdout), 4096)
        data = json.loads(result.stdout)
        self.assertEqual(set(data), set(GOOD))
        self.assertEqual(data["ok"], result.returncode == 0, result.stderr)
        return data, result

    def clean_clone(self, home):
        self.assertFalse(Path((home / "clone").read_text().strip()).parent.exists())

    def phase(self, hosts, runner, **kwargs):
        from workro.deploy_hosts import deploy_hosts
        records = []
        reason = deploy_hosts(REPO, SHA, hosts, runner, lambda label, data: records.append((label, data)), **kwargs)
        return reason, records

    def cli(self, runner, **kwargs):
        from workro.deploy_hosts import main
        out = io.StringIO()
        with patch.dict(os.environ, WORKRO_CONFIG_DIR=str(self.tmp)), contextlib.redirect_stdout(out):
            rc = main(["--repo", REPO, "--commit", SHA], runner=runner, **kwargs)
        report = json.loads(out.getvalue())
        self.assertEqual(report["ok"], rc == 0)
        return report


class DeployHostsTests(Fixture):
    def test_d1_order_and_remote_command(self):
        from workro.deploy_hosts import deploy_hosts
        events = []
        second_started = threading.Event()

        def runner(cmd, timeout, limit):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(limit, 4096)
            if cmd[0] == "gh":
                self.assertIn(f"repos/{REPO}/git/ref/heads/main", cmd)
                events.append("main")
                return 0, SHA, None
            self.assertEqual(cmd[:2], ["ssh", "-n"])
            for option in ("-T", "-a", "-oBatchMode=yes", "-oClearAllForwardings=yes", "-oConnectTimeout=15"):
                self.assertIn(option, cmd[:-4])
            if cmd[-3] == HOSTS[1]["alias"]:
                second_started.set()
            else:
                self.assertFalse(second_started.wait(0.1), "second host started while the first was pending")
            label = HOSTS[len(events) // 3]["name"]
            self.assertEqual(cmd[-4:], ["--", "route-" + label, "deploy", SHA])
            events.append("asked " + label)
            return 0, json.dumps(GOOD), None

        def record(label, data):
            self.assertEqual(data, dict(GOOD, tries=1))
            events.append("recorded " + label)

        self.assertEqual(deploy_hosts(REPO, SHA, HOSTS, runner, record), "ok")
        self.assertEqual(events, ["main", "asked A", "recorded A", "main", "asked B", "recorded B"])

    def test_d2_refusals_and_false_success(self):
        home = self.install()
        config = home / ".config/workro/deploy.json"
        for file, value, reason in [
                ("refuse", "", "deploy_refused"), ("drift", "", "drift"),
                ("doctor", '{"enforced":false}', "start_check_failed"),
                ("doctor", '{"enforced":1}', "start_check_failed"),
                ("doctor", '{"enforced":true,"reason":"invalid"}', "start_check_failed"),
                ("exit", "1", "start_check_failed"),
                (config, json.dumps({"deploy_root": str(home)}), "start_check_failed"),
                ("change", "", "pointer_changed")]:
            with self.subTest(file=file, value=value):
                write(home / file, value)
                data, proc = self.invoke(home)
                self.assertEqual(data["reason"], reason, proc.stderr)
                self.assertNotEqual(proc.returncode, 0)
                self.check_stop(proc.returncode, data, reason)
                (home / file).unlink()
        for update in ({"commit": OTHER}, {"drift": True}, {"start_check_enforced": False},
                       {"pointer": OTHER}, {"release_sha256": None}, {"release_sha256": "absent"}):
            data = dict(GOOD, **update)
            if data["release_sha256"] == "absent": del data["release_sha256"]
            with self.subTest(update=update):
                self.check_stop(0, data, "host_unconfirmed")
        self.check_stop(1, GOOD, "host_unconfirmed")

    def clock_and_pause(self, start=0.0):
        now, pauses = [start], []

        def pause(seconds):
            pauses.append(seconds)
            now[0] += seconds

        return now, pauses, lambda: now[0], pause

    def check_stop(self, rc, data, expected):
        calls = []
        _, pauses, clock, pause = self.clock_and_pause()

        def runner(cmd, timeout, limit):
            calls.append(cmd[0])
            return (0, SHA, None) if cmd[0] == "gh" else (rc, json.dumps(data), None)

        write(self.tmp / "deploy.json", json.dumps({"hosts": HOSTS}))
        report = self.cli(runner, clock=clock, pause=pause)
        self.assertFalse(report["ok"])
        tries = 4 if expected in REPEATED else 1
        self.assertEqual((report["reason"], calls), (expected, ["gh", "ssh"] * tries))
        self.assertEqual([(h["name"], h["reason"], h["tries"]) for h in report["hosts"]], [("A", expected, tries)])
        self.assertEqual(len(pauses), tries - 1)

    def test_d3_lost_answer_then_rerun(self):
        homes = [self.install(label) for label in ("A", "B")]
        hosts = [dict(name=h.name, transport="local", deploy_root=str(h / "dest")) for h in homes]
        calls = []

        def runner(cmd, timeout, limit):
            if cmd[0] == "gh": return 0, SHA, None
            home = Path(cmd[0]).parents[2]
            self.assertEqual(cmd, [str(home / "dest/scripts/deploy-host.sh"), "deploy", SHA])
            calls.append(home.name)
            _, result = self.invoke(home, cmd[1:])
            if len(calls) == 1: raise subprocess.TimeoutExpired(cmd, timeout)
            return result.returncode, result.stdout, None

        _, pauses, clock, pause = self.clock_and_pause()
        reason, records = self.phase(hosts, runner, clock=clock, pause=pause)
        self.assertEqual((reason, calls, len(pauses)), ("ok", ["A", "A", "B"], 1))
        self.assertEqual([(n, d["reason"], d["tries"]) for n, d in records], [("A", "ok", 2), ("B", "ok", 1)])
        self.assertEqual(self.phase(hosts, runner, clock=clock, pause=pause)[0], "ok")
        self.assertEqual(calls, ["A", "A", "B", "A", "B"])
        for home in homes:
            log = (home / "log").read_text().splitlines()
            self.assertEqual(log.count("deploy"), 1)
            self.assertEqual(log.count("drift"), calls.count(home.name))
            self.assertEqual(log.count("start"), calls.count(home.name))

    def test_d4_main_moves(self):
        for after in (0, 1):
            calls = []

            def runner(cmd, timeout, limit):
                if cmd[0] == "gh": return 0, OTHER if len(calls) == after else SHA, None
                calls.append(cmd)
                return 0, json.dumps(GOOD), None

            self.assertEqual(self.phase(HOSTS, runner)[0], "main_moved")
            self.assertEqual(len(calls), after)
        home = self.install()
        write(home / "main", OTHER)
        answer, _ = self.invoke(home)
        self.assertEqual(answer["reason"], "main_moved")
        self.assertEqual((home / "log").read_text().splitlines(), ["clone"])
        self.clean_clone(home)

    def test_d5_each_installed_file(self):
        home = self.install()
        for name in FILES:
            with self.subTest(name=name):
                committed = home / "tree/scripts" / name
                original = committed.read_text()
                write(committed, original + "\n")
                answer, result = self.invoke(home)
                self.assertEqual(answer["reason"], "gate_reinstall_needed")
                self.assertIn(name, result.stderr.split())
                self.assertNotIn("deploy", (home / "log").read_text().splitlines())
                self.clean_clone(home)
                write(committed, original)

    def test_d6_exact_request(self):
        home = self.install()
        for args in ([], ["other", SHA], ["deploy", SHA[:-1]], ["deploy", SHA.upper()], ["deploy", SHA + "0"],
                     ["deploy", SHA, "more"], ["deploy", SHA + "; touch marker"],
                     ["$(touch marker)", SHA], ["other; touch marker; #", SHA],
                     ["deploy", SHA + "$(touch marker)"], ["deploy", SHA + "\n"], ["deploy " + SHA]):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(home, args)[0]["reason"], "invalid_request")
                if args != ["deploy " + SHA]:
                    self.assertEqual(self.invoke(home, [], original=" ".join(args))[0]["reason"], "invalid_request")
                self.assertFalse((self.tmp / "marker").exists())
        self.assertEqual((home / "log").read_text(), "")
        self.assertFalse((home / "clone").exists())

    def test_d7_existing_pointer_checks_only(self):
        home = self.install()
        self.assertTrue(self.invoke(home)[0]["ok"])
        write(home / "log", "")
        write(home / "drift", "")
        answer, _ = self.invoke(home)
        self.assertEqual((answer["ok"], answer["drift"], answer["reason"]), (False, True, "drift"))
        self.assertEqual((home / "log").read_text().splitlines(), ["clone", "drift", "start"])

    def test_d8_invalid_lists_and_absence(self):
        def unused(*args):
            self.fail("invalid or missing configuration reached a host")

        config = self.tmp / "deploy.json"
        self.assertEqual(self.cli(unused)["reason"], "stops_at_merge")
        write(config, '{"review_contexts":123}')
        self.assertEqual(self.cli(unused)["reason"], "stops_at_merge")
        local = dict(name="B", transport="local", deploy_root=str(self.tmp))
        alias = self.tmp / "link"
        alias.symlink_to(self.tmp, target_is_directory=True)
        for hosts in ([], {}, None, [None], [HOSTS[0], dict(HOSTS[1], bogus=True)],
                      [HOSTS[0], dict(HOSTS[1], name="A")], [HOSTS[0], dict(HOSTS[1], alias="route-A")],
                      [local, dict(local, name="C", deploy_root=str(alias))],
                      [dict(HOSTS[0], name="-A")], [dict(HOSTS[0], alias="-a")],
                      [dict(HOSTS[0], name="a/b")], [dict(HOSTS[0], alias="a b")],
                      [dict(local, transport="other")], [dict(local, alias="A")],
                      [dict(local, deploy_root="relative")], [dict(name="A", transport="ssh")]):
            with self.subTest(hosts=hosts):
                write(config, json.dumps({"hosts": hosts}))
                self.assertEqual(self.cli(unused)["reason"], "invalid_hosts")
        for raw in ("[", "[]", "null", '{"ignored": NaN}'):
            write(config, raw)
            self.assertEqual(self.cli(unused)["reason"], "invalid_hosts")
        write(config, '{}')
        config.chmod(0)
        self.assertEqual(self.cli(unused)["reason"], "invalid_hosts")
        config.chmod(0o600)
        config.unlink()
        config.symlink_to(self.tmp / "missing")
        self.assertEqual(self.cli(unused)["reason"], "invalid_hosts")
        config.unlink()
        config.mkdir()
        self.assertEqual(self.cli(unused)["reason"], "invalid_hosts")

    def test_d9_release_hash_and_drift(self):
        a, b = [self.install(label) for label in ("A", "B")]
        for home, names in [(a, "wx"), (b, "xw")]:
            for name in names: write(home / "dest/release" / name, "bytes")

        def digest(home):
            answer, result = self.invoke(home)
            self.assertTrue(answer["ok"], result.stderr)
            value = answer["release_sha256"]
            self.assertRegex(value, r"^[0-9a-f]{64}$")
            return value

        # Directory traversal visits top-level files before src. Verify global byte order.
        release = a / "dest/release"
        ordered = sorted((p for p in release.rglob("*") if p.is_file()),
                         key=lambda p: os.fsencode(p.relative_to(release)))
        frames = []
        for path in ordered:
            data = path.read_bytes()
            frames.append(os.fsencode(path.relative_to(release)) + b"\0" + bytes([bool(path.stat().st_mode & 0o111)])
                          + len(data).to_bytes(8, "big") + data)
        initial = digest(a)
        self.assertEqual(initial, hashlib.sha256(b"".join(frames)).hexdigest())
        self.assertEqual(initial, digest(b))
        p = b / "dest/release/x"
        p.chmod(0o700)
        self.assertNotEqual(initial, digest(b))
        p.chmod(0o600)
        write(p, "byteS")
        self.assertNotEqual(initial, digest(b))
        write(p, "bytes")
        p.rename(p.with_name("y"))
        renamed = digest(b)
        self.assertNotEqual(initial, renamed)
        p.with_name("y").rename(p.with_name("xb"))
        write(p.with_name("xb"), "ytes")
        self.assertNotEqual(initial, digest(b))
        write(b / "dest/release/src/workro/__pycache__/sample.pyc", "cache")
        answer, _ = self.invoke(b)
        self.assertEqual((answer["ok"], answer["drift"], answer["reason"]), (False, True, "drift"))
        hashes = iter([initial, renamed])

        def runner(cmd, timeout, limit):
            if cmd[0] == "gh": return 0, SHA, None
            return 0, json.dumps(dict(GOOD, release_sha256=next(hashes))), None

        reason, records = self.phase(HOSTS, runner)
        self.assertEqual((reason, len(records)), ("release_mismatch", 2))

    def test_d10_bounded_private_answers(self):
        # Exercise the default runner and the process file descriptors at the CLI boundary.
        hosts = [dict(name="A", transport="ssh", alias="route-private")]
        write(self.tmp / "deploy.json", json.dumps({"hosts": hosts}))
        write(self.tmp / "bin/gh", '#!/bin/sh\nprintf "%s\\n" ' + SHA + '\n', True)
        canary = "/synthetic/private route-private synthetic-credential"
        response = self.tmp / "response"
        write(self.tmp / "bin/ssh", '#!/bin/sh\necho "' + canary + '" >&2\ncat "$HOME/response"\n', True)
        env = dict(HOME=str(self.tmp), WORKRO_CONFIG_DIR=str(self.tmp), PYTHONPATH=str(ROOT / "src"),
                   PATH=str(self.tmp / "bin") + os.pathsep + os.environ["PATH"])
        line = json.dumps(GOOD) + "\n"
        code = ("from workro.deploy_hosts import main\n"
                "raise SystemExit(main(clock=lambda: 0.0, pause=lambda seconds: None))")
        for raw in (line, "", canary, line + line, " " * 100000 + line, json.dumps(dict(GOOD, reason=canary)),
                    json.dumps(dict(GOOD, pointer=canary)), json.dumps(dict(GOOD, extra=canary))):
            with self.subTest(length=len(raw)):
                write(response, raw)
                proc = subprocess.run([sys.executable, "-B", "-c", code, "--repo", REPO,
                                       "--commit", SHA], cwd=self.tmp, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.stderr, "")
                self.assertNotIn(str(self.tmp), proc.stdout)
                for word in canary.split(): self.assertNotIn(word, proc.stdout)
                self.assertLess(len(proc.stdout), 4096)
                report = json.loads(proc.stdout)
                self.assertEqual(report["ok"], raw == line)
                self.assertEqual(proc.returncode == 0, raw == line)
                expected = "ok" if raw == line else "host_unconfirmed"
                self.assertEqual(report["reason"], expected)
                self.assertEqual(report["hosts"][0]["reason"], expected)
                self.assertEqual(report["hosts"][0]["tries"], 1 if raw == line else 4)

    def test_d11_lock_pointer_and_cleanup(self):
        home = self.install()
        lock = home / "dest/.deploy-lock"
        lock.mkdir()
        self.assertEqual(self.invoke(home)[0]["reason"], "host_busy")
        self.assertEqual((home / "log").read_text(), "")
        lock.rmdir()
        self.assertTrue(self.invoke(home)[0]["ok"])
        self.clean_clone(home)
        write(home / "change", "")
        answer, _ = self.invoke(home)
        self.assertEqual((answer["reason"], answer["pointer"]), ("pointer_changed", OTHER))
        self.clean_clone(home)
        write(home / "busy", "")
        self.assertEqual(self.invoke(home)[0]["reason"], "host_busy")
        self.clean_clone(home)
        lock.rmdir()
        (home / "change").unlink()
        self.assertEqual(self.invoke(home)[0]["reason"], "host_busy")
        self.clean_clone(home)
        lock.rmdir()
        (home / "busy").unlink()
        (home / "clone").unlink()
        write(home / "interrupt", "")
        answer, _ = self.invoke(home)
        self.assertFalse(answer["ok"])
        self.clean_clone(home)

    def test_d12_forced_environment(self):
        home = self.install()
        original = "deploy " + SHA
        for invalid in ("relative", None):
            self.assertEqual(self.invoke(home, [], original=original, env={"HOME": invalid})[0]["reason"], "invalid_environment")
        self.assertEqual((home / "log").read_text(), "")
        config = home / ".config/workro/deploy.json"
        write(config, '{"review_contexts":["custom/review"]}')
        answer, result = self.invoke(home, [], original=original)
        self.assertTrue(answer["ok"], result.stderr)
        self.assertEqual((home / "contexts").read_text().strip(), "['custom/review']")
        (home / "dest/state/deploy-main/last-deployed").unlink()
        wrong = dict.fromkeys(("WORKRO_DEPLOY_ROOT", "DEST_ROOT", "WORKRO_DEPLOY_SHA", "SRC_ROOT"), str(self.tmp))
        explicit = self.tmp / "cfg"
        write(explicit / "deploy.json", '{"review_contexts":["other/review"]}')
        answer, result = self.invoke(home, [], original=original, env=dict(wrong, WORKRO_CONFIG_DIR=str(explicit)))
        self.assertTrue(answer["ok"], result.stderr)
        self.assertEqual((home / "contexts").read_text().strip(), "['other/review']")

    def test_d13_retry_refused_twice_then_ok(self):
        from workro.deploy_hosts import deploy_hosts, main
        for fn in (deploy_hosts, main):
            params = inspect.signature(fn).parameters
            self.assertEqual((params["clock"].kind, params["clock"].default), (inspect.Parameter.KEYWORD_ONLY, time.monotonic))
            self.assertEqual((params["pause"].kind, params["pause"].default), (inspect.Parameter.KEYWORD_ONLY, time.sleep))
        calls, answers = [], iter([failed_answer(), failed_answer(), GOOD, GOOD])
        _, pauses, clock, pause = self.clock_and_pause(50.0)

        def runner(cmd, timeout, limit):
            calls.append((cmd, timeout, limit))
            if cmd[0] == "gh": return 0, SHA, None
            ans = next(answers)
            return (0 if ans["ok"] else 1), json.dumps(ans), None

        reason, records = self.phase(HOSTS, runner, clock=clock, pause=pause)
        self.assertEqual((reason, records), ("ok", [("A", dict(GOOD, tries=3)), ("B", dict(GOOD, tries=1))]))
        self.assertEqual([c[0][0] if c[0][0] == "gh" else c[0][-3] for c in calls],
                         ["gh", "route-A", "gh", "route-A", "gh", "route-A", "gh", "route-B"])
        self.assertEqual(len({(tuple(c), t, l) for c, t, l in calls[0:6:2]}), 1)
        self.assertEqual(len({(tuple(c), t, l) for c, t, l in calls[1:6:2]}), 1)
        self.assertEqual((calls[0][1:], calls[1][1:]), ((30, 4096), (600, 4096)))
        self.assertTrue(len(pauses) == 2 and 0 < pauses[0] < pauses[1])

    def test_d14_retry_refused_always(self):
        calls = []
        _, pauses, clock, pause = self.clock_and_pause()

        def runner(cmd, timeout, limit):
            calls.append("gh" if cmd[0] == "gh" else cmd[-3])
            if cmd[0] == "gh": return 0, SHA, None
            self.assertEqual(cmd[-3], "route-A")
            return 1, json.dumps(failed_answer()), None

        reason, records = self.phase(HOSTS, runner, clock=clock, pause=pause)
        self.assertEqual((reason, records), ("deploy_refused", [("A", dict(failed_answer(), tries=4))]))
        self.assertEqual(calls, ["gh", "route-A"] * 4)
        self.assertTrue(len(pauses) == 3 and 0 < pauses[0] < pauses[1] < pauses[2] and sum(pauses) <= 120)

    def test_d15_retry_window_limit(self):
        # The first call is outside the window; the pause and the second call are inside.
        for step, expected_pauses in ((121.0, 1), (105.0, 2)):
            with self.subTest(step=step):
                calls = []
                now, pauses, clock, pause = self.clock_and_pause(10.0)

                def runner(cmd, timeout, limit, delta=step, cur=now):
                    calls.append("gh" if cmd[0] == "gh" else cmd[-3])
                    if cmd[0] == "gh": return 0, SHA, None
                    cur[0] += delta
                    return 1, json.dumps(failed_answer()), None

                reason, records = self.phase(HOSTS, runner, clock=clock, pause=pause)
                self.assertEqual((reason, calls, len(pauses)), ("deploy_refused", ["gh", "route-A"] * 2, expected_pauses))
                self.assertEqual(records, [("A", dict(failed_answer(), tries=2))])

        # Start at exactly 120s after the first answer is still allowed, and host B gets a fresh window and pauses.
        pauses, now, seen = [], [0.0], {"route-A": 0, "route-B": 0}

        def pause_exact(seconds):
            pauses.append(seconds)
            now[0] = 220.0 if len(pauses) == 1 else now[0] + seconds

        def runner_exact(cmd, timeout, limit):
            if cmd[0] == "gh": return 0, SHA, None
            alias = cmd[-3]
            seen[alias] += 1
            if seen[alias] == 1:
                if alias == "route-A": now[0] = 100.0
                return 1, json.dumps(failed_answer()), None
            return 0, json.dumps(GOOD), None

        reason, records = self.phase(HOSTS, runner_exact, clock=lambda: now[0], pause=pause_exact)
        self.assertEqual((reason, records), ("ok", [("A", dict(GOOD, tries=2)), ("B", dict(GOOD, tries=2))]))
        self.assertTrue(len(pauses) == 2 and pauses[0] == pauses[1])

    def test_d16_retry_only_on_repeated_reasons(self):
        from workro.deploy_hosts import REASONS
        cases = [(r, (1, json.dumps(failed_answer(r)), None), r) for r in sorted(REASONS - {"ok"})]
        cases += [("host_unconfirmed", (0, "", "timeout"), "runner_error"),
                  ("host_unconfirmed", OSError("io"), "oserror"),
                  ("host_unconfirmed", subprocess.TimeoutExpired(["ssh"], 600), "subproc")]
        for expected, outcome, label in cases:
            with self.subTest(case=label):
                calls, pauses = [], []

                def runner(cmd, timeout, limit, out=outcome):
                    calls.append("gh" if cmd[0] == "gh" else cmd[-3])
                    if cmd[0] == "gh": return 0, SHA, None
                    if isinstance(out, BaseException): raise out
                    return out

                reason, records = self.phase(HOSTS, runner, clock=lambda: 0.0, pause=pauses.append)
                tries = 4 if expected in REPEATED else 1
                expected_calls = ["gh", "route-A"] * tries
                if expected == "main_moved":
                    expected_calls.append("gh")
                self.assertEqual((reason, calls, len(pauses)), (expected, expected_calls, tries - 1))
                self.assertEqual([(n, d["reason"], d["tries"]) for n, d in records], [("A", expected, tries)])

        calls, pauses = [], []
        reason, records = self.phase(
            HOSTS, lambda cmd, t, l: (calls.append("gh" if cmd[0] == "gh" else cmd[-3]) or (
                (0, SHA, None) if cmd[0] == "gh" else (0, json.dumps(GOOD), None))),
            clock=lambda: 0.0, pause=pauses.append,
        )
        self.assertEqual((reason, calls, pauses), ("ok", ["gh", "route-A", "gh", "route-B"], []))
        self.assertEqual(records, [("A", dict(GOOD, tries=1)), ("B", dict(GOOD, tries=1))])

    def test_d17_retry_stops_when_main_fails(self):
        # The moved main is followed by one compare, which says that it does not contain the commit.
        for later, expected, pause_count in (([(0, OTHER, None), (0, "diverged " + DIGEST[:40], None)], "main_moved", 1),
                                             ([(1, "", "gh-error")] * 3, "main_unconfirmed", 3)):
            with self.subTest(expected=expected):
                calls, mains = [], iter([(0, SHA, None)] + later)
                _, pauses, clock, pause = self.clock_and_pause()
                reason, records = self.phase(
                    HOSTS, lambda cmd, t, l, m=mains: (calls.append("gh" if cmd[0] == "gh" else cmd[-3]) or (
                        next(m) if cmd[0] == "gh" else (1, json.dumps(failed_answer()), None))),
                    clock=clock, pause=pause,
                )
                self.assertEqual((reason, calls, len(pauses)), (expected, ["gh", "route-A"] + ["gh"] * len(later), pause_count))
                self.assertEqual(records, [("A", dict(failed_answer(), tries=1))])

    def test_d18_retry_real_host_program(self):
        home = self.install("A")
        write(home / ".local/state/workro/deploy-root", str(home / "dest") + "\n")
        write(home / "refuse", SHA + "\n")
        pointer = home / "dest/state/deploy-main/last-deployed"
        self.assertFalse(pointer.exists())
        hosts = [dict(name="A", transport="local", deploy_root=str(home / "dest"))]
        calls, reasons = [], []
        _, pauses, clock, pause = self.clock_and_pause()

        def runner(cmd, timeout, limit):
            calls.append((cmd, timeout, limit))
            if cmd[0] == "gh": return 0, SHA, None
            answer, result = self.invoke(home, cmd[1:])
            self.assertEqual(pointer.read_text(), SHA + "\n")
            self.assertEqual((home / "log").read_text().splitlines().count("deploy"), 1)
            reasons.append(answer["reason"])
            return result.returncode, result.stdout, None

        reason, records = self.phase(hosts, runner, clock=clock, pause=pause)
        self.assertEqual((reason, len(pauses), len(calls)), ("ok", 1, 4))
        self.assertEqual(reasons, ["deploy_refused", "ok"])
        self.assertEqual((calls[0], calls[1]), (calls[2], calls[3]))
        self.assertEqual([c[0][0] for c in calls[:2]], ["gh", str(home / "dest/scripts/deploy-host.sh")])
        self.assertEqual([(n, d["ok"], d["reason"], d["tries"]) for n, d in records], [("A", True, "ok", 2)])
        log = (home / "log").read_text().splitlines()
        self.assertEqual((log.count("deploy"), log.count("drift"), log.count("start")), (1, 1, 1))
        self.clean_clone(home)

    def test_d19_host_answer_with_tries_refused(self):
        for rc, payload in ((0, dict(GOOD, tries=3)), (1, dict(failed_answer(), tries=9)),
                            (1, dict(failed_answer(), tries=1))):
            with self.subTest(rc=rc, payload=payload):
                calls, pauses = [], []
                reason, records = self.phase(
                    HOSTS, lambda cmd, t, l, code=rc, body=payload: (
                        calls.append("gh" if cmd[0] == "gh" else cmd[-3]) or (
                            (0, SHA, None) if cmd[0] == "gh" else (code, json.dumps(body), None))),
                    clock=lambda: 0.0, pause=pauses.append,
                )
                self.assertEqual((reason, calls, len(pauses)), ("host_unconfirmed", ["gh", "route-A"] * 4, 3))
                self.assertEqual([(n, d["ok"], d["reason"], d["tries"]) for n, d in records],
                                 [("A", False, "host_unconfirmed", 4)])
