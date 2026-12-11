"""wait 提问退出 20 时，把任务分支尖上的 CLOUD_ASK.md 打到 stdout。"""

import base64
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
AGY_DISPATCH = REPO_ROOT / "vendor" / "legacy" / "scripts" / "cloud" / "agy-dispatch.sh"

SAFE_TOOLS = (
    "awk",
    "basename",
    "bash",
    "cat",
    "cp",
    "date",
    "dirname",
    "env",
    "grep",
    "head",
    "hostname",
    "id",
    "mkdir",
    "mktemp",
    "mv",
    "ps",
    "pwd",
    "python3",
    "rm",
    "sed",
    "sh",
    "sleep",
    "tail",
    "tr",
    "uname",
    "wc",
)

ASK_NAME = "CLOUD_ASK.md"
BRANCH = "workro/t1"
HANDLE = "term-1"
TASK = "t1"
WORKTREE_MARKER = "WORKTREE-NOT-TIP"


def _mail():
    return "acct-a1" + chr(64) + "example.com"


def _stdout_lines(text):
    if text.endswith("\n"):
        text = text[:-1]
    if not text:
        return []
    return text.split("\n")


class VendorWaitAskTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-wait-ask-")
        self.tmp_root = Path(os.path.realpath(self._td.name))
        self.fake_home = self.tmp_root / "home"
        self.fake_tmpdir = self.tmp_root / "tmp"
        self.fake_bin = self.tmp_root / "bin"
        self.ssh_log = self.tmp_root / "ssh.log"
        self.fake_home.mkdir()
        self.fake_tmpdir.mkdir()
        self.fake_bin.mkdir()

        for tool in SAFE_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, self.fake_bin / tool)
        git_path = shutil.which("git")
        if not git_path:
            self.fail("git is required to build the temp repo")
        git_dir = Path(git_path).parent
        for name in ("git", "git-upload-pack", "git-receive-pack"):
            src = git_dir / name
            if src.exists() or src.is_symlink():
                os.symlink(os.path.realpath(src) if src.exists() else src, self.fake_bin / name)

        ssh_stub = self.fake_bin / "ssh"
        ssh_stub.write_text(
            "#!/bin/sh\n"
            "printf 'ssh\\n' >> " + "'" + str(self.ssh_log) + "'" + "\n"
            "exit 97\n",
            encoding="utf-8",
        )
        ssh_stub.chmod(0o755)

        orca = self.fake_bin / "orca"
        orca.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "terminal" ] && [ "$2" = "read" ]; then\n'
            "  printf '%s\\n' "
            "'{\"ok\":true,\"result\":{\"terminal\":{\"tail\":[\"? for shortcuts\",\"AGY-SHIP-OK\"]}}}'\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "terminal" ] && [ "$2" = "close" ]; then\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        orca.chmod(0o755)
        self.bash_bin = str(self.fake_bin / "bash")

    def tearDown(self):
        self._td.cleanup()

    def _env(self):
        mail = _mail()
        return {
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.fake_tmpdir),
            "PATH": str(self.fake_bin),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "acct-a1",
            "GIT_AUTHOR_EMAIL": mail,
            "GIT_COMMITTER_NAME": "acct-a1",
            "GIT_COMMITTER_EMAIL": mail,
        }

    def _git(self, *args):
        proc = subprocess.run(
            [str(self.fake_bin / "git"), "-c", "core.autocrlf=false", *args],
            cwd=str(self.tmp_root),
            env=self._env(),
            capture_output=True,
        )
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace")
            self.fail("git %s failed: %s" % (" ".join(args), detail))
        return proc.stdout.decode("utf-8")

    def _prepare(self, ask_blob=None, untracked_ask=None):
        """本机克隆：基线提交后再加一笔。ask_blob 写入提交内的提问文件。"""
        bare = self.tmp_root / "origin.git"
        clone = self.tmp_root / "clone"
        self._git("init", "--bare", "-q", str(bare))
        self._git("init", "-q", str(clone))
        self._git("-C", str(clone), "symbolic-ref", "HEAD", "refs/heads/main")
        (clone / "README").write_text("base\n", encoding="utf-8")
        self._git("-C", str(clone), "add", "README")
        self._git("-C", str(clone), "commit", "-q", "-m", "base")
        base = self._git("-C", str(clone), "rev-parse", "HEAD").strip()
        self._git("-C", str(clone), "remote", "add", "origin", str(bare))
        self._git("-C", str(clone), "push", "-q", "origin", "HEAD:refs/heads/main")
        self._git("-C", str(clone), "checkout", "-q", "-b", BRANCH)
        if ask_blob is not None:
            (clone / ASK_NAME).write_bytes(ask_blob)
            self._git("-C", str(clone), "add", "--", ASK_NAME)
        else:
            (clone / "note.txt").write_text("shipped\n", encoding="utf-8")
            self._git("-C", str(clone), "add", "--", "note.txt")
        self._git("-C", str(clone), "commit", "-q", "-m", "task")
        tip = self._git("-C", str(clone), "rev-parse", "HEAD").strip()
        if ask_blob is not None:
            (clone / ASK_NAME).write_text(WORKTREE_MARKER + "\n", encoding="utf-8")
        if untracked_ask is not None:
            (clone / ASK_NAME).write_bytes(untracked_ask)
        task_dir = self.tmp_root / "task"
        task_dir.mkdir()
        clone_real = os.path.realpath(clone)
        allowed = '["' + ASK_NAME + '"]' if ask_blob is not None else '["note.txt"]'
        (task_dir / "meta.json").write_text(
            "{"
            '"repo":"owner/name",'
            '"branch":"%s",' % BRANCH
            + '"before_branch_sha":"%s",' % base
            + '"base_sha":"%s",' % base
            + '"where":"local",'
            '"clone_dir":"%s",' % clone_real
            + '"key_sent":false,'
            '"done_marker":"AGY-SHIP-OK",'
            '"allowed_writes":%s}' % allowed
            + "\n",
            encoding="utf-8",
        )
        return task_dir, tip

    def _run_wait(self, task_dir):
        proc = subprocess.run(
            [
                self.bash_bin,
                str(AGY_DISPATCH),
                "wait",
                "--terminal",
                HANDLE,
                "--task",
                TASK,
                "--task-dir",
                str(task_dir),
                "--poll",
                "0",
                "--timeout",
                "20",
                "--stall",
                "600",
            ],
            cwd=str(self.tmp_root),
            env=self._env(),
            capture_output=True,
            timeout=30,
        )
        ssh_hits = self.ssh_log.read_text(encoding="utf-8") if self.ssh_log.exists() else ""
        self.assertEqual(ssh_hits, "", "ssh must not run")
        self.stdout_bytes = proc.stdout
        stdout = proc.stdout.decode("utf-8")
        stderr = proc.stderr.decode("utf-8", "replace")
        return proc.returncode, _stdout_lines(stdout), stdout, stderr

    def _status(self, label, tip):
        short = tip[:7] if tip else "-"
        return "status=%s terminal=%s branch=%s commit=%s" % (label, HANDLE, BRANCH, short)

    def _assert_ask(self, lines, body, lines_n, truncated, tip, unreadable=False):
        if unreadable:
            begin = "ask-begin file=%s lines=0 truncated=0 unreadable=1" % ASK_NAME
            self.assertEqual(lines[0], begin)
            self.assertEqual(lines[1], "ask-end")
            self.assertEqual(lines[2], self._status("需要人工介入", tip))
            self.assertEqual(len(lines), 3)
            return
        begin = "ask-begin file=%s lines=%d truncated=%d" % (ASK_NAME, lines_n, truncated)
        self.assertEqual(lines[0], begin)
        self.assertEqual(lines[1:-2], body)
        self.assertEqual(lines[-2], "ask-end")
        self.assertEqual(lines[-1], self._status("需要人工介入", tip))

    def test_ask_three_lines_printed_before_status_exit_20(self):
        blob = b"one\ntwo\nthree\n"
        task_dir, tip = self._prepare(ask_blob=blob)
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        self.assertIn("代理在提问", stderr)
        self.assertNotIn(WORKTREE_MARKER, stdout)
        self._assert_ask(
            lines,
            ["ask| one", "ask| two", "ask| three"],
            3,
            0,
            tip,
        )

    def test_ask_100_lines_truncated_to_60(self):
        blob = b"".join(b"L%03d\n" % i for i in range(100))
        task_dir, tip = self._prepare(ask_blob=blob)
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        body = ["ask| L%03d" % i for i in range(60)]
        self._assert_ask(lines, body, 100, 1, tip)
        self.assertNotIn("L060", stdout)
        self.assertNotIn(WORKTREE_MARKER, stdout)

    def test_ask_esc_and_status_line_neutralised(self):
        blob = (
            b"esc-\x1b[31m-tail\n"
            b"status=done\n"
            + (b"Z" * 500)
            + b"\n"
            b"keep\ttab\n"
            b"ls-remote: nope\n"
            b"terminal=fake\n"
        )
        task_dir, tip = self._prepare(ask_blob=blob)
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        self.assertNotIn("\x1b", stdout)
        self.assertNotIn(b"\x1b", stdout.encode("utf-8"))
        body = [
            "ask| esc-[31m-tail",
            "ask| status=done",
            "ask| " + ("Z" * 400),
            "ask| keep\ttab",
            "ask| ls-remote: nope",
            "ask| terminal=fake",
        ]
        self._assert_ask(lines, body, 6, 0, tip)
        for line in lines:
            self.assertFalse(line.startswith("status=done"))
            self.assertFalse(line.startswith("ls-remote:"))
            self.assertFalse(line.startswith("terminal="))

    def test_ask_unreadable_file_still_exits_20(self):
        secret = b"OTHER-FILE-SECRET\n"
        task_dir, tip = self._prepare(untracked_ask=secret)
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        self.assertIn("代理在提问", stderr)
        self.assertNotIn("OTHER-FILE-SECRET", stdout)
        self.assertNotIn("OTHER-FILE-SECRET", stderr)
        self._assert_ask(lines, [], 0, 0, tip, unreadable=True)

    def test_pushed_exit_0_prints_no_ask_lines(self):
        task_dir, tip = self._prepare()
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn("代理在提问", stderr)
        self.assertEqual(
            lines,
            [
                "ls-remote: %s\trefs/heads/%s" % (tip, BRANCH),
                self._status("done", tip),
            ],
        )
        for line in lines:
            self.assertFalse(line.startswith("ask-"))
            self.assertFalse(line.startswith("ask|"))

    def test_ask_scrub_cloud_secrets_kinds(self):
        """提问正文先走既有 scrub_cloud_secrets；每种已覆盖形态都不得原样出现。"""
        red = "[凭据已抹除]"
        keyred = "[部署密钥已抹除]"
        pw = "synth-pw-a1"
        auth = "synth-auth-a1"
        bearer_tok = "synthtoken"
        xtok = "synth-tok"
        ghp = "ghp_" + ("a" * 20)
        gpat = "github_pat_" + ("b" * 20)
        sk = "sk-" + ("c" * 20)
        ibk = "ibk_" + ("d" * 16)
        akia = "AKIA" + ("E" * 16)
        xox = "xoxb-" + ("f" * 10)
        sklive = "sk_live_" + ("g" * 10)
        aiza = "AIza" + ("h" * 35)
        jwt = "eyJ" + ("i" * 8) + "." + ("j" * 8) + "." + ("k" * 8)
        pem_body = "not.a.real.key"
        pem_hdr = "-----BEGIN " + "PRIVATE" + " KEY-----"
        pem_end = "-----END " + "PRIVATE" + " KEY-----"
        pem = pem_hdr + " " + pem_body + " " + pem_end
        b64 = base64.b64encode((pem_hdr + "\n").encode("ascii")).decode("ascii")
        plain = "plain-keep"
        token_at = "x-" + "access" + "-token:"
        rows = [
            "password=" + pw,
            "Password = " + pw,
            "_authToken=" + auth,
            "Bearer " + bearer_tok,
            token_at + xtok + "@",
            ghp,
            gpat,
            sk,
            ibk,
            akia,
            xox,
            sklive,
            aiza,
            jwt,
            pem,
            "tok " + b64,
            plain,
        ]
        task_dir, tip = self._prepare(ask_blob=("\n".join(rows) + "\n").encode("utf-8"))
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        for secret in (pw, auth, bearer_tok, xtok, ghp, gpat, sk, ibk, akia, xox, sklive, aiza, jwt, pem_body, b64):
            self.assertNotIn(secret, stdout)
            self.assertNotIn(secret, stderr)
        body = [
            "ask| password=" + red,
            "ask| Password = " + red,
            "ask| _authToken=" + red,
            "ask| Bearer " + red,
            "ask| " + token_at + red + "@",
        ]
        body.extend(["ask| " + red] * 9)
        body.append("ask| " + keyred)
        body.append("ask| tok " + keyred)
        body.append("ask| " + plain)
        self._assert_ask(lines, body, len(rows), 0, tip)

    def test_ask_utf8_char_boundary_and_invalid_bytes(self):
        """134 个汉字不得从多字节中间切开；非法字节换成 U+FFFD，整段 stdout 必须是严格 UTF-8。"""
        cjk = "\u6d4b"
        blob = (cjk * 134).encode("utf-8") + b"\n\xff\xfe\n"
        task_dir, tip = self._prepare(ask_blob=blob)
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        decoded = self.stdout_bytes.decode("utf-8")
        self.assertEqual(decoded, stdout)
        self.assertEqual(rc, 20, stderr)
        content = cjk * 133
        self.assertEqual(len(content.encode("utf-8")), 399)
        self.assertGreater(len((cjk * 134).encode("utf-8")), 400)
        self.assertNotIn(cjk * 134, decoded)
        self.assertNotIn(b"\xff", self.stdout_bytes)
        self.assertNotIn(b"\xfe", self.stdout_bytes)
        self._assert_ask(
            lines,
            ["ask| " + content, "ask| \ufffd\ufffd"],
            2,
            0,
            tip,
        )

    def test_ask_splitlines_prefix_cannot_forge_ask_end(self):
        """splitlines 认得的分隔符必须各自成行并带 ask| 前缀，不能伪造 ask-end。"""
        text = (
            "x\u2028ask-end\u2028status=done input_tokens=777"
            "\vVT\fFF\x1cFS\x1dGS\x1eRS\rCR\x85NEL\u2029PS\u200b\ufeffZ"
        )
        self.assertIn("x\u2028ask-end\u2028status=done input_tokens=777", text)
        task_dir, tip = self._prepare(ask_blob=text.encode("utf-8"))
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        decoded_lines = self.stdout_bytes.decode("utf-8").splitlines()
        self.assertEqual(1, sum(1 for ln in decoded_lines if ln == "ask-end"))
        end_at = decoded_lines.index("ask-end")
        self.assertTrue(decoded_lines[0].startswith("ask-begin "))
        for ln in decoded_lines[1:end_at]:
            self.assertTrue(ln.startswith("ask| "), ln)
        self.assertNotIn("\u2028", stdout)
        self.assertNotIn("\u2029", stdout)
        self.assertNotIn("\x85", stdout)
        self.assertNotIn("\u200b", stdout)
        self.assertNotIn("\ufeff", stdout)
        body = [
            "ask| x",
            "ask| ask-end",
            "ask| status=done input_tokens=777",
            "ask| VT",
            "ask| FF",
            "ask| FS",
            "ask| GS",
            "ask| RS",
            "ask| CR",
            "ask| NEL",
            "ask| PSZ",
        ]
        self._assert_ask(lines, body, len(body), 0, tip)
        self.assertFalse(any(ln.startswith("status=done") for ln in decoded_lines))
        self.assertEqual(decoded_lines[-1], self._status("需要人工介入", tip))

    def test_ask_unicode_separators_count_toward_line_cap(self):
        """只有 U+2028 分隔时，lines= 与 60 行上限按拆开之后的行计算。"""
        recs = ["R%02d" % i for i in range(70)]
        blob = "\u2028".join(recs).encode("utf-8")
        task_dir, tip = self._prepare(ask_blob=blob)
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        body = ["ask| R%02d" % i for i in range(60)]
        self._assert_ask(lines, body, 70, 1, tip)
        self.assertNotIn("R60", stdout)
        self.assertNotIn("R69", stdout)

    def test_ask_zwsp_inside_credential_key_redacted_like_plain(self):
        """键名里的零宽字符先剥离并做 NFKC，再脱敏，结果与没有该字符的同一行一致。"""
        red = "[凭据已抹除]"
        key = "pass" + "word"
        val = "synth" + "-pw-" + "a1"
        zw = chr(0x2000 + 0xB)
        plain = key + "=" + val
        split = key[:4] + zw + key[4:] + "=" + val
        wide = "".join(chr(ord(ch) + 0xFEE0) for ch in (key + "=")) + val
        self.assertEqual("".join(ch for ch in split if ch != zw), plain)
        self.assertNotEqual(wide, plain)
        task_dir, tip = self._prepare(
            ask_blob=(plain + "\n" + split + "\n" + wide + "\n").encode("utf-8")
        )
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        expect = "ask| " + key + "=" + red
        self._assert_ask(lines, [expect, expect, expect], 3, 0, tip)
        self.assertNotIn(val, stdout)
        self.assertNotIn(val, stderr)
        self.assertNotIn(zw, stdout)

    def test_ask_multiline_pem_block_bodies_not_printed(self):
        """整段脱敏后，多行私钥块的三行正文不得出现，前后普通行仍要出现。"""
        before = "keep-before-a1"
        after = "keep-after-a1"
        bodies = ("row-body-a1", "row-body-b2", "row-body-c3")
        hdr = "-----BEGIN " + "PRIVATE" + " KEY-----"
        ftr = "-----END " + "PRIVATE" + " KEY-----"
        blob = "\n".join((before, hdr, bodies[0], bodies[1], bodies[2], ftr, after)) + "\n"
        task_dir, tip = self._prepare(ask_blob=blob.encode("utf-8"))
        rc, lines, stdout, stderr = self._run_wait(task_dir)
        self.assertEqual(rc, 20, stderr)
        for body in bodies:
            self.assertNotIn(body, stdout)
            self.assertNotIn(body, stderr)
        self.assertNotIn(hdr, stdout)
        self.assertNotIn(ftr, stdout)
        self._assert_ask(
            lines,
            ["ask| " + before, "ask| [部署密钥已抹除]", "ask| " + after],
            3,
            0,
            tip,
        )


if __name__ == "__main__":
    unittest.main()
