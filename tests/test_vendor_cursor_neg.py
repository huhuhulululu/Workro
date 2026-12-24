"""Negative tests for the four cursor vendor review findings.

Synthetic values only. Each failing case is red without the matching fix.
"""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "legacy"
CURSOR_DISPATCH = VENDOR_ROOT / "scripts" / "cloud" / "cursor-dispatch.sh"
PROMPT_TAIL = VENDOR_ROOT / "scripts" / "cloud" / "prompt-tail.md"
EGRESS_GATE = VENDOR_ROOT / "scripts" / "lib" / "egress-gate.sh"

SYNTHETIC_KEY = "synth-cursor-key-0001-not-real"
TASK_BODY = "真实样本：无（测试夹具，不含真实数据）\n允许写入的文件：`src/foo.py`\n任务内容\n"

REAL_TOOLS = (
    "awk",
    "basename",
    "bash",
    "cat",
    "cp",
    "dirname",
    "env",
    "git",
    "grep",
    "jq",
    "mkdir",
    "mktemp",
    "paste",
    "ps",
    "python3",
    "rm",
    "sed",
    "sort",
    "tr",
)


def _b64(key=SYNTHETIC_KEY):
    return base64.b64encode((key + ":").encode("utf-8")).decode("ascii")


def _realpath(path):
    return os.path.realpath(str(path))


def _write_exe(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _link_tools(bin_dir):
    for name in REAL_TOOLS:
        resolved = shutil.which(name)
        if resolved and not (bin_dir / name).exists():
            os.symlink(resolved, bin_dir / name)


def _tree_text(root):
    if not root.exists():
        return ""
    chunks = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        chunks.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(chunks)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self.server.post_count = getattr(self.server, "post_count", 0) + 1
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length:
            self.rfile.read(length)
        body = self.server.payload
        self.send_response(self.server.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _Server(object):
    def __init__(self, status, payload):
        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.status_code = status
        self.httpd.payload = payload if isinstance(payload, bytes) else payload.encode("utf-8")
        self.httpd.post_count = 0
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.daemon = True
        self.thread.start()

    @property
    def port(self):
        return self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class CursorDispatchNegTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-cursor-neg-")
        self.root = Path(_realpath(self._td.name))
        self.home = self.root / "home"
        self.tmpdir = self.root / "tmp"
        self.bin_dir = self.root / "bin"
        self.snap = self.root / "snap"
        self.refs = self.root / "refs"
        self.reg_log = self.root / "registrar-argv.txt"
        for path in (self.home, self.tmpdir, self.bin_dir, self.snap, self.refs):
            path.mkdir()
        _link_tools(self.bin_dir)
        self.git_ls_remote_count = self.root / "git-ls-remote-count"
        self.git_fail_max = self.root / "git-fail-max"
        self.sleep_log = self.root / "sleep-log.txt"
        self._install_fake_git()
        self._install_fake_sleep()
        self._install_fake_rm()
        self.key_file = self.root / "cursor-api-key"
        self.key_file.write_text(SYNTHETIC_KEY + "\n", encoding="utf-8")
        self.key_file.chmod(0o600)
        self.policy = self.root / "policy.json"
        self.lane = self.root / "lane.md"
        self.prompt = self.root / "task.md"
        self.policy.write_text('{"owner/name": {"local_only": false}}\n', encoding="utf-8")
        self.lane.write_text("|owner/name|\n", encoding="utf-8")
        self.prompt.write_text(TASK_BODY, encoding="utf-8")
        self.server = None

    def tearDown(self):
        if self.server is not None:
            self.server.close()
        self._td.cleanup()

    def _set_git_fail_max(self, n):
        self.git_fail_max.write_text("%d\n" % n, encoding="utf-8")
        if self.git_ls_remote_count.exists():
            self.git_ls_remote_count.unlink()

    def _install_fake_git(self):
        git_path = self.bin_dir / "git"
        counter = _realpath(self.git_ls_remote_count)
        failmax = _realpath(self.git_fail_max)
        if git_path.is_symlink() or git_path.exists():
            git_path.unlink()
        self.git_fail_max.write_text("0\n", encoding="utf-8")
        _write_exe(
            git_path,
            "#!/bin/sh\n"
            "if [ \"$1\" = ls-remote ]; then\n"
            "  n=0\n"
            "  [ -f '%s' ] && n=$(cat '%s')\n"
            "  n=$((n + 1))\n"
            "  printf '%%s\\n' \"$n\" > '%s'\n"
            "  fm=0\n"
            "  [ -f '%s' ] && fm=$(cat '%s')\n"
            "  if [ \"$n\" -le \"$fm\" ]; then\n"
            "    exit 1\n"
            "  fi\n"
            "  printf 'ref: refs/heads/main\\tHEAD\\n'\n"
            "  printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\trefs/heads/main\\n'\n"
            "  exit 0\n"
            "fi\n"
            "printf 'unexpected git\\n' >&2\n"
            "exit 1\n"
            % (counter, counter, counter, failmax, failmax),
        )

    def _install_fake_sleep(self):
        sleep_path = self.bin_dir / "sleep"
        if sleep_path.is_symlink() or sleep_path.exists():
            sleep_path.unlink()
        log = _realpath(self.sleep_log)
        _write_exe(
            sleep_path,
            "#!/bin/sh\n"
            "printf '%%s\\n' \"$1\" >> '%s'\n"
            "exit 0\n" % log,
        )

    def _install_fake_rm(self):
        rm_path = self.bin_dir / "rm"
        if rm_path.is_symlink() or rm_path.exists():
            rm_path.unlink()
        snap = _realpath(self.snap)
        _write_exe(
            rm_path,
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  case \"$arg\" in -*) continue ;; esac\n"
            "  if [ -d \"$arg\" ]; then\n"
            "    base=\"${arg##*/}\"\n"
            "    case \"$base\" in\n"
            "      cursor-dispatch.*)\n"
            "        cp -R \"$arg\" \"%s/$base\"\n"
            "        ;;\n"
            "    esac\n"
            "  fi\n"
            "done\n"
            "exec /bin/rm \"$@\"\n" % snap,
        )

    def _env(self, include_console_state=True):
        env = {
            "HOME": _realpath(self.home),
            "TMPDIR": _realpath(self.tmpdir),
            "PATH": _realpath(self.bin_dir),
            "LC_ALL": "C",
            "WORKRO_CURSOR_API_KEY_FILE": _realpath(self.key_file),
            "WORKRO_REPO_POLICY": _realpath(self.policy),
            "WORKRO_CLOUD_LANE_FILE": _realpath(self.lane),
        }
        if include_console_state:
            env["WORKRO_CONSOLE_STATE_DIR"] = _realpath(self.root / "console-state")
        return env

    def _layout(self, port):
        cloud = self.root / "layout" / "scripts" / "cloud"
        console = self.root / "layout" / "scripts" / "console"
        lib = self.root / "layout" / "scripts" / "lib"
        legion = self.root / "layout" / "scripts" / "legion"
        fleet = self.root / "layout" / "scripts" / "fleet"
        for path in (cloud, console, lib, legion, fleet):
            path.mkdir(parents=True, exist_ok=True)
        _write_exe(fleet / "capacity.sh", "#!/bin/sh\nexit 0\n")
        text = CURSOR_DISPATCH.read_text(encoding="utf-8")
        text = text.replace(
            'C_API_BASE="https://api.cursor.com"',
            'C_API_BASE="http://127.0.0.1:%d"' % port,
            1,
        )
        text = text.replace('C_API_SCHEME="https"', 'C_API_SCHEME="http"', 1)
        text = text.replace('C_API_HOST="api.cursor.com"', 'C_API_HOST="127.0.0.1"', 1)
        script = cloud / "cursor-dispatch.sh"
        script.write_text(text, encoding="utf-8")
        script.chmod(0o755)
        shutil.copyfile(PROMPT_TAIL, cloud / "prompt-tail.md")
        os.symlink(EGRESS_GATE, lib / "egress-gate.sh")
        os.symlink(VENDOR_ROOT / "scripts" / "legion" / "policy.sh", legion / "policy.sh")
        log = _realpath(self.reg_log)
        self.assertNotIn("'", log)
        _write_exe(
            console / "cloud-task-register.sh",
            "#!/bin/sh\nprintf '%%s\\n' \"$@\" >> '%s'\nexit 0\n" % log,
        )
        return script

    def _start(self, status, obj):
        self.server = _Server(status, json.dumps(obj))
        return self._layout(self.server.port)

    def _run(self, script, trace=False, include_console_state=True):
        cmd = [str(self.bin_dir / "bash")]
        if trace:
            cmd.append("-x")
        cmd.extend(
            [
                str(script),
                "--repo",
                "owner/name",
                "--task",
                "t1",
                "--prompt-file",
                _realpath(self.prompt),
                "--model",
                "composer-1",
                "--refs-dir",
                _realpath(self.refs),
            ]
        )
        return subprocess.run(
            cmd,
            cwd=str(self.root),
            env=self._env(include_console_state=include_console_state),
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _assert_secret_absent(self, blob, label):
        self.assertNotIn(SYNTHETIC_KEY, blob, label)
        self.assertNotIn(_b64(), blob, label)

    def _captured_text(self):
        return _tree_text(self.snap) + "\n" + _tree_text(self.tmpdir)

    def test_f1_raw_key_in_id_rejected(self):
        script = self._start(200, {"id": SYNTHETIC_KEY, "target": {"url": "https://cursor.com/agents?id=bc-ok"}})
        proc = self._run(script)
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self._assert_secret_absent(proc.stdout, "stdout")
        self._assert_secret_absent(proc.stderr, "stderr")
        self._assert_secret_absent(self.reg_log.read_text(encoding="utf-8") if self.reg_log.exists() else "", "argv")

    def test_f1_basic_form_in_target_url_rejected(self):
        url = "https://cursor.com/agents?id=" + _b64()
        script = self._start(200, {"id": "bc-Agent1", "target": {"url": url}})
        proc = self._run(script)
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self._assert_secret_absent(proc.stdout, "stdout")
        self._assert_secret_absent(proc.stderr, "stderr")
        self._assert_secret_absent(self._captured_text(), "temp")

    def test_f1_bash_x_trace_leaks_nowhere(self):
        url = "https://cursor.com/agents?id=" + _b64()
        script = self._start(200, {"id": SYNTHETIC_KEY, "target": {"url": url}})
        proc = self._run(script, trace=True)
        self.assertEqual(proc.returncode, 7, proc.stderr[-2000:])
        argv = self.reg_log.read_text(encoding="utf-8") if self.reg_log.exists() else ""
        snaps = [p for p in self.snap.iterdir() if p.is_dir()]
        self.assertTrue(snaps, "dispatch temp dir was not captured")
        for label, blob in (
            ("stdout", proc.stdout),
            ("stderr", proc.stderr),
            ("temp", self._captured_text()),
            ("argv", argv),
        ):
            self._assert_secret_absent(blob, label)

    def test_f1_clean_200_still_exits_0(self):
        script = self._start(
            200,
            {"id": "bc-okagent1", "target": {"url": "https://cursor.com/agents?id=bc-okagent1"}},
        )
        proc = self._run(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("agent=bc-okagent1 branch=workro/t1 url=https://cursor.com/agents?id=bc-okagent1", proc.stdout)
        self._assert_secret_absent(proc.stdout, "stdout")
        self._assert_secret_absent(proc.stderr, "stderr")
        argv = self.reg_log.read_text(encoding="utf-8")
        self.assertIn("bc-okagent1", argv)
        self._assert_secret_absent(argv, "argv")

    def test_f1_unset_console_state_skips_registrar_without_default(self):
        script = self._start(
            200,
            {"id": "bc-okagent2", "target": {"url": "https://cursor.com/agents?id=bc-okagent2"}},
        )
        proc = self._run(script, include_console_state=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WORKRO_CONSOLE_STATE_DIR", proc.stderr)
        self.assertFalse(self.reg_log.exists(), "registrar must not run when WORKRO_CONSOLE_STATE_DIR is unset")

    def test_f3_429_rate_limit_exceeded_exits_8(self):
        script = self._start(429, {"error": {"code": "rate_limit_exceeded", "message": "too many requests"}})
        proc = self._run(script)
        self.assertEqual(proc.returncode, 8, proc.stderr)
        self.assertIn("限流", proc.stderr)

    def test_f3_401_usage_word_exits_4(self):
        script = self._start(401, {"error": {"code": "unauthorized", "message": "usage denied"}})
        proc = self._run(script)
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertIn("认证失败", proc.stderr)

    def test_f3_quota_word_still_exits_3(self):
        script = self._start(400, {"error": {"code": "insufficient_quota", "message": "billing quota exceeded"}})
        proc = self._run(script)
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertIn("额度", proc.stderr)

    _REFS_ERR_LINE = "无法读取远端引用，未发送请求，未启动代理"

    def test_refs_ls_remote_one_fail_then_success(self):
        self._set_git_fail_max(1)
        script = self._start(
            200,
            {"id": "bc-retry1", "target": {"url": "https://cursor.com/agents?id=bc-retry1"}},
        )
        proc = self._run(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.git_ls_remote_count.read_text(encoding="utf-8").strip(), "2")
        self.assertEqual(self.sleep_log.read_text(encoding="utf-8").splitlines(), ["2"])
        self.assertEqual(self.server.httpd.post_count, 1)
        snaps = list(self.refs.glob("refs-before-*"))
        self.assertEqual(len(snaps), 1)
        snap_text = snaps[0].read_text(encoding="utf-8")
        self.assertIn("ref: refs/heads/main", snap_text)
        self.assertIn("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", snap_text)

    def test_refs_ls_remote_three_failures_no_request_exit_10(self):
        self._set_git_fail_max(3)
        script = self._start(
            200,
            {"id": "bc-nosend", "target": {"url": "https://cursor.com/agents?id=bc-nosend"}},
        )
        proc = self._run(script)
        self.assertEqual(proc.returncode, 10, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr.strip(), self._REFS_ERR_LINE)
        self.assertEqual(self.git_ls_remote_count.read_text(encoding="utf-8").strip(), "3")
        self.assertEqual(self.sleep_log.read_text(encoding="utf-8").splitlines(), ["2", "5"])
        self.assertEqual(self.server.httpd.post_count, 0)
        self.assertEqual(list(self.refs.glob("refs-before-*")), [])


if __name__ == "__main__":
    unittest.main()
