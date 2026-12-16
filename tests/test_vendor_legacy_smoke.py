"""Smoke tests for vendored legacy shell tools under vendor/legacy/."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from tests.synthetic_shapes import mail_address


REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "legacy"
MANIFEST_PATH = VENDOR_ROOT / "MANIFEST.md"
MANIFEST_DIR = VENDOR_ROOT / "manifest.d"
AGY_DISPATCH = VENDOR_ROOT / "scripts" / "cloud" / "agy-dispatch.sh"
CURSOR_DISPATCH = VENDOR_ROOT / "scripts" / "cloud" / "cursor-dispatch.sh"
VM_LEASE = VENDOR_ROOT / "scripts" / "vm" / "lease.sh"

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
    "jq",
    "mkdir",
    "mkfifo",
    "mktemp",
    "mv",
    "od",
    "paste",
    "printf",
    "pwd",
    "python3",
    "rm",
    "sed",
    "sh",
    "sort",
    "tail",
    "tee",
    "tr",
    "uname",
    "wc",
)
BLOCKED_TOOLS = ("orca", "ssh", "gh", "curl")
TRAP_EXIT_CODE = 97


REQUIRED_MANIFEST_ENV_VARS = (
    "WORKRO_REMOTE_HOST",
    "WORKRO_VENDOR_ROOT",
    "WORKRO_REPO_POLICY",
    "WORKRO_CLOUD_LANE_FILE",
    "WORKRO_ATTACHED_REPOS",
    "WORKRO_CURSOR_API_KEY_FILE",
)
_SHARD_HEADING_RE = re.compile(r"^#{1,6}\s+")
DEPLOY_SOURCES = {
    "scripts/deploy-main.sh": "scripts/deploy-main.sh",
    "scripts/drift-check.sh": "scripts/drift-check.sh",
    "scripts/lib/deploy-gate.sh": "scripts/lib/deploy-gate.sh",
    "scripts/lib/deploy_gate.py": "scripts/lib/deploy-gate.py",
}
_SHARD_PATH_HEADING_RE = re.compile(r"^#{1,6}\s+`((?:vendor/legacy|scripts)/[^`]+)`\s*$")
_SHARD_VENDOR_PATH_RE = re.compile(r"`((?:vendor/legacy|scripts)/[^`]+)`")
_SHARD_SOURCE_PATH_RE = re.compile(r"^\s*-\s*来源路径[：:]\s*\S", re.MULTILINE)
_SHARD_SOURCE_COMMIT_RE = re.compile(r"^\s*-\s*来源提交[：:]\s*`[0-9a-f]{40}`\s*$", re.MULTILINE)
_SHARD_REPO_ORIGINATED_RE = re.compile(r"^\s*-\s*来源路径[：:].*本仓新增", re.MULTILINE)


def _mangle_vendor_relpath(vendored_path):
    """Map 'vendor/legacy/a/b/c' to 'a__b__c.md'."""
    prefix = "vendor/legacy/"
    if vendored_path in DEPLOY_SOURCES:
        return DEPLOY_SOURCES[vendored_path].replace("/", "__") + ".md"
    if not vendored_path.startswith(prefix):
        raise ValueError(f"vendored path must start with {prefix!r}: {vendored_path!r}")
    rel = vendored_path[len(prefix) :]
    parts = rel.split("/")
    if not rel or "\\" in rel or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"invalid vendored path: {vendored_path!r}")
    return "__".join(parts) + ".md"


def _parse_manifest_shard(shard_text):
    """Parse a single manifest.d/*.md shard for its vendored path heading and provenance."""
    lines = shard_text.splitlines()
    heading_paths = []
    for line in lines:
        if _SHARD_HEADING_RE.match(line):
            heading_paths.extend(_SHARD_VENDOR_PATH_RE.findall(line))
    first_line_match = _SHARD_PATH_HEADING_RE.match(lines[0]) if lines else None
    return {
        "paths": heading_paths,
        "first_line_path": first_line_match.group(1) if first_line_match else None,
        "has_source_path": bool(_SHARD_SOURCE_PATH_RE.search(shard_text)),
        "has_source_commit": bool(_SHARD_SOURCE_COMMIT_RE.search(shard_text)),
        "is_repo_originated": bool(_SHARD_REPO_ORIGINATED_RE.search(shard_text)),
    }


def _collect_manifest_errors(repo_root):
    """Validate vendor/legacy/MANIFEST.md and vendor/legacy/manifest.d/*.md against disk."""
    errors = []
    vendor_root = repo_root / "vendor" / "legacy"
    manifest_path = vendor_root / "MANIFEST.md"
    manifest_dir = vendor_root / "manifest.d"

    if vendor_root.is_symlink():
        errors.append(("symlink", "vendor/legacy must not be a symlink"))
        return errors
    if not vendor_root.is_dir():
        errors.append(("missing_vendor_root", "vendor/legacy directory missing"))
        return errors

    # Walk vendor/legacy without following symlinks; reject any symlink anywhere inside.
    actual = set(DEPLOY_SOURCES)
    for parent in (repo_root / "scripts", repo_root / "scripts/lib"):
        if parent.is_symlink():
            errors.append(("symlink", f"deployment directory must not be a symlink: {parent.name}"))
            return errors
    for dirpath, dirnames, filenames in os.walk(vendor_root, followlinks=False):
        current = Path(dirpath)
        kept_dirs = []
        for dname in sorted(dirnames):
            dpath = current / dname
            if dpath.is_symlink():
                errors.append(
                    ("symlink", f"symlink forbidden under vendor/legacy: {dpath.relative_to(repo_root).as_posix()}")
                )
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            fpath = current / fname
            if fpath.is_symlink():
                errors.append(
                    ("symlink", f"symlink forbidden under vendor/legacy: {fpath.relative_to(repo_root).as_posix()}")
                )
                continue
            if fpath == manifest_path or current == manifest_dir or manifest_dir in fpath.parents:
                continue
            if stat.S_ISREG(fpath.lstat().st_mode):
                actual.add(fpath.relative_to(repo_root).as_posix())

    # Validate MANIFEST.md index header, baseline commit, and required operator env vars.
    if not manifest_path.exists() or manifest_path.is_symlink() or not stat.S_ISREG(manifest_path.lstat().st_mode):
        errors.append(("missing_manifest", "vendor/legacy/MANIFEST.md must exist as a regular file"))
    else:
        manifest_text = manifest_path.read_text(encoding="utf-8")
        if "manifest.d/" not in manifest_text:
            errors.append(("missing_index_pointer", "MANIFEST.md must point to manifest.d/"))
        header_text = manifest_text.split("## 已收录文件", 1)[0]
        if not re.search(r"`[0-9a-f]{40}`", header_text):
            errors.append(("missing_baseline_commit", "MANIFEST.md header must document a 40-hex baseline commit"))
        for var_name in REQUIRED_MANIFEST_ENV_VARS:
            if var_name not in manifest_text:
                errors.append(("missing_env_var", f"MANIFEST.md missing required env var: {var_name}"))

    # Validate manifest.d/*.md shards.
    by_path = {}
    shard_count = 0
    if not manifest_dir.exists() or manifest_dir.is_symlink() or not manifest_dir.is_dir():
        errors.append(("missing_manifest_dir", "vendor/legacy/manifest.d must exist as a directory"))
    else:
        for entry in sorted(manifest_dir.iterdir()):
            if entry.is_symlink():
                continue  # Already recorded by tree-wide symlink scan.
            if not stat.S_ISREG(entry.lstat().st_mode) or entry.suffix != ".md":
                errors.append(
                    ("unexpected_manifest_entry", f"manifest.d entry must be a regular .md file: {entry.name}")
                )
                continue
            shard_count += 1
            shard_text = entry.read_text(encoding="utf-8")
            info = _parse_manifest_shard(shard_text)

            if len(info["paths"]) != 1:
                errors.append(
                    (
                        "invalid_path_count",
                        f"{entry.name}: expected exactly 1 vendored path heading, got {len(info['paths'])}: {info['paths']!r}",
                    )
                )
            else:
                rel_path = info["paths"][0]
                if rel_path in DEPLOY_SOURCES:
                    lines = shard_text.splitlines()
                    if (f"- 来源路径：`{DEPLOY_SOURCES[rel_path]}`" not in lines or
                            "- 来源提交：`3e4fe0b1cb58a6d442e97342179974238cdd1738`" not in lines):
                        errors.append(("invalid_deploy_source", f"unexpected deployment source for {rel_path}"))
                if info["first_line_path"] != rel_path:
                    errors.append(
                        (
                            "invalid_heading",
                            f"{entry.name}: shard must start with a heading line naming `{rel_path}`",
                        )
                    )
                try:
                    expected_name = _mangle_vendor_relpath(rel_path)
                except ValueError as exc:
                    errors.append(("invalid_path", f"{entry.name}: {exc}"))
                else:
                    if entry.name != expected_name:
                        errors.append(
                            (
                                "misnamed_shard",
                                f"{entry.name}: expected filename {expected_name} for {rel_path}",
                            )
                        )
                    by_path.setdefault(rel_path, []).append(entry.name)

            if not info["has_source_path"]:
                errors.append(("missing_source_path", f"{entry.name}: missing '- 来源路径：' line"))
            if not (info["has_source_commit"] or info["is_repo_originated"]):
                errors.append(
                    (
                        "missing_provenance",
                        f"{entry.name}: must contain a 40-hex '- 来源提交：' line or '本仓新增' marker",
                    )
                )

    for rel_path, shard_names in sorted(by_path.items()):
        if len(shard_names) > 1:
            errors.append(("duplicate_path", f"duplicate vendored path {rel_path} across shards: {shard_names}"))

    if shard_count < 2:
        errors.append(("too_few_shards", f"manifest.d/ must list vendored files, found {shard_count}"))

    # Bijection between shard paths and regular vendored files on disk.
    for rel_path in sorted(by_path):
        disk_path = repo_root / rel_path
        if rel_path not in actual or disk_path.is_symlink() or not disk_path.is_file():
            errors.append(("extra_shard", f"shard entry missing regular vendored file on disk: {rel_path}"))

    for rel_path in sorted(actual):
        if rel_path not in by_path:
            errors.append(("missing_shard", f"vendored file missing shard in manifest.d/: {rel_path}"))

    return errors


def _assert_vendor_manifest_valid(repo_root):
    errors = _collect_manifest_errors(repo_root)
    if errors:
        detail = "\n".join(f"  [{code}] {msg}" for code, msg in errors)
        raise AssertionError(f"vendor manifest validation failed:\n{detail}")


def _vendor_legacy_digests(repo_root):
    """SHA-256 of every regular file under vendor/legacy. Symlinks fail closed."""
    vendor_root = repo_root / "vendor" / "legacy"
    if vendor_root.is_symlink() or not vendor_root.is_dir():
        raise AssertionError("vendor/legacy must be a real directory")
    found = {}
    for dirpath, dirnames, filenames in os.walk(vendor_root, followlinks=False):
        current = Path(dirpath)
        kept = []
        for dname in dirnames:
            dpath = current / dname
            if dpath.is_symlink():
                rel = dpath.relative_to(repo_root).as_posix()
                raise AssertionError(f"symlink forbidden under vendor/legacy: {rel}")
            kept.append(dname)
        dirnames[:] = kept
        for fname in filenames:
            fpath = current / fname
            rel = fpath.relative_to(repo_root).as_posix()
            if fpath.is_symlink() or not stat.S_ISREG(fpath.lstat().st_mode):
                raise AssertionError(f"vendored path is not a regular file: {rel}")
            found[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return found


TAIL_FILE = VENDOR_ROOT / "scripts" / "cloud" / "prompt-tail.md"
GENERIC_MARK = "通用要求："
DEFAULT_DONE_MARKER = "AGY-SHIP-OK"
EXPECTED_DELIVERY_PLATFORM = "验收在 macOS（自带 bash 3.2、BSD 工具、python 3.9）上运行，代码在 Linux 上也要能运行"
_OLD_DELIVERY_PLATFORM_PHRASES = (
    "你的环境是 Linux，Linux 上通过不算合格",
    "云端自测通过不代表合格",
    "交付在 macOS（自带 bash 3.2、BSD 工具、python 3.9）与 Linux 上都要能运行",
    "交付机器是 macOS",
)
_SAMPLE_TASK_BODY = (
    "真实样本：无（测试夹具，不含真实数据）\n"
    "允许写入的文件：`src/foo.py`\n"
    "任务内容"
)


def _extract_delivery_platform_line(text):
    matches = [
        line.strip()
        for line in text.splitlines()
        if "macOS（自带 bash 3.2、BSD 工具、python 3.9）" in line
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected exactly 1 delivery platform line, got {len(matches)}: {matches!r}")
    return matches[0]


def _extract_delivery_platform_clause(text):
    line = _extract_delivery_platform_line(text)
    if line.startswith("- "):
        line = line[2:]
    clause, sep, _ = line.partition("：")
    if not sep:
        raise AssertionError(f"delivery platform line missing colon separator: {line!r}")
    return clause


def _agy_preamble(where, task="t1", repo="owner/name", base="main"):
    agy_text = AGY_DISPATCH.read_text(encoding="utf-8")
    block = "PREAMBLE_LOCAL" if where == "local" else "PREAMBLE"
    m = re.search(rf"read -r -d '' {block} <<'EOT'\n(.*?)EOT", agy_text, re.S)
    if not m:
        raise AssertionError(f"missing {block} in agy-dispatch.sh")
    pre = m.group(1)
    done_hyphens = re.sub(r"[^-]", "", DEFAULT_DONE_MARKER)
    done_count = len(done_hyphens) + 1
    count_map = {2: "两", 3: "三", 4: "四", 5: "五", 6: "六", 7: "七", 8: "八", 9: "九"}
    done_count_cn = count_map.get(done_count, f"{done_count} ")
    done_words = DEFAULT_DONE_MARKER.replace("-", "、")
    return (
        pre.replace("@TASK@", task)
        .replace("@REPO@", repo)
        .replace("@BASE@", base)
        .replace("@DONE_WORDS@", done_words)
        .replace("@DONE_COUNT@", done_count_cn)
        .rstrip("\n")
    )


def _tail_for_where(where):
    tail_full = TAIL_FILE.read_text(encoding="utf-8")
    if where == "cloud":
        return tail_full
    idx = tail_full.find(GENERIC_MARK)
    if idx < 0:
        raise AssertionError("vendor tail missing anchor")
    return tail_full[idx:]


def _expected_full_prompt(where, task_body=_SAMPLE_TASK_BODY, task="t1", repo="owner/name", base="main"):
    body = task_body.rstrip("\n") + "\n\n" + _tail_for_where(where)
    return _agy_preamble(where, task, repo, base) + "\n\n---\n\n" + body


class VendorLegacySmokeTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-vendor-smoke-")
        self.tmp_root = Path(os.path.realpath(self._td.name))
        self.fake_home = self.tmp_root / "home"
        self.fake_tmpdir = self.tmp_root / "tmp"
        self.fake_bin = self.tmp_root / "bin"
        self.trap_log = self.tmp_root / "blocked-calls.log"
        self.fake_home.mkdir()
        self.fake_tmpdir.mkdir()
        self.fake_bin.mkdir()

        for tool in SAFE_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, self.fake_bin / tool)

        for blocked in BLOCKED_TOOLS:
            stub = self.fake_bin / blocked
            stub.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' '{blocked}' >> '{self.trap_log}'\n"
                f"exit {TRAP_EXIT_CODE}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

        self.bash_bin = str(self.fake_bin / "bash")

    def tearDown(self):
        self._td.cleanup()

    def _isolated_env(self, extra=None):
        env = {
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.fake_tmpdir),
            "PATH": str(self.fake_bin),
            "LC_ALL": "C",
        }
        if extra:
            for key, val in extra.items():
                if val is None:
                    env.pop(key, None)
                else:
                    env[key] = val
        return env

    def _run(self, args, extra_env=None):
        return subprocess.run(
            args,
            cwd=str(self.tmp_root),
            env=self._isolated_env(extra_env),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _assert_no_blocked_calls(self, proc):
        self.assertNotEqual(
            proc.returncode,
            TRAP_EXIT_CODE,
            f"blocked network/external tool was invoked; stderr={proc.stderr!r}",
        )
        invoked = self.trap_log.read_text(encoding="utf-8") if self.trap_log.exists() else ""
        self.assertEqual(invoked, "", f"blocked tools should not run, saw: {invoked!r}")

    def _agy_dispatch_cmd(self, prompt_file, *, where=None, extra_args=()):
        cmd = [
            self.bash_bin,
            str(AGY_DISPATCH),
            "--repo",
            "owner/name",
            "--task",
            "t1",
            "--prompt-file",
            str(prompt_file),
            "--model",
            "m1",
            *extra_args,
        ]
        if where is not None:
            cmd.extend(("--where", where))
        return cmd

    def _cursor_dispatch_cmd(self, prompt_file, extra_args=(), bash_bin=None):
        return [
            bash_bin or self.bash_bin,
            str(CURSOR_DISPATCH),
            "--repo",
            "owner/name",
            "--task",
            "t1",
            "--prompt-file",
            str(prompt_file),
            "--model",
            "composer-1",
            *extra_args,
        ]

    def test_a_bash_n_passes_for_every_vendored_sh(self):
        sh_files = sorted(VENDOR_ROOT.rglob("*.sh"))
        self.assertGreaterEqual(len(sh_files), 2, "expected vendored .sh files")
        for script in sh_files:
            proc = self._run([self.bash_bin, "-n", str(script)])
            self.assertEqual(
                proc.returncode,
                0,
                f"bash -n failed for {script.relative_to(REPO_ROOT)}: {proc.stderr}",
            )

    def test_docs_only_scope_is_restricted_to_allowlisted_paths(self):
        (self.fake_bin / "git").symlink_to(shutil.which("git"))
        repo = self.tmp_root / "scope-repo"
        repo.mkdir()
        scope_output = self.tmp_root / "scope-output"
        env = self._isolated_env({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
            "EVENT": "pull_request",
            "GITHUB_OUTPUT": str(scope_output),
        })

        def run(*args):
            proc = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout.strip()

        def git(*args):
            return run("git", "-c", "user.name=fixture", "-c", "user.email=fixture.invalid", *args)

        def write(path):
            file = repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("fixture\n", encoding="utf-8")

        def assert_scope(expected):
            git("add", "-A")
            git("commit", "-qm", "PR head")
            merge = git("commit-tree", "HEAD^{tree}", "-p", base, "-p", "HEAD", "-m", "PR merge")
            git("reset", "--hard", "-q", merge)
            scope_output.write_text("", encoding="utf-8")
            run(self.bash_bin, str(VENDOR_ROOT / "scripts/ci/decide-scope.sh"), "--docs-only")
            self.assertEqual(scope_output.read_text(encoding="utf-8"), f"docs_only={expected}\n")

        git("init", "-q")
        write("docs/relocate.md")
        write("src/relocate.md")
        git("add", "-A")
        git("commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        for paths, expected in (
            (("docs/x.md",), "true"),
            (("README.md",), "true"),
            (("docs/nested/page.rst", "skills/SKILL.md", "skills/tool/SKILL.md"), "true"),
            (("vendor/legacy/scripts/cloud/prompt-tail.md",), "false"),
            (("vendor/legacy/MANIFEST.md",), "false"),
            (("vendor/legacy/manifest.d/scripts__ci__decide-scope.sh.md",), "false"),
            (("src/notes.md",), "false"),
            (("skills/tool/example.json",), "false"),
            (("package.md/code.py",), "false"),
            (("skills/tool.md/code.py",), "false"),
            (("README.md", "tests/notes.md"), "false"),
        ):
            with self.subTest(paths=paths):
                git("reset", "--hard", "-q", base)
                for path in paths:
                    write(path)
                assert_scope(expected)

        for source, target in (
            ("docs/relocate.md", "src/from-docs.md"),
            ("src/relocate.md", "docs/from-src.md"),
        ):
            with self.subTest(source=source, target=target):
                git("reset", "--hard", "-q", base)
                git("mv", source, target)
                assert_scope("false")

    def test_b_agy_dispatch_usage_and_no_args_isolated(self):
        # --help exits with documented usage code 64 and prints usage to stderr.
        proc_help = self._run([self.bash_bin, str(AGY_DISPATCH), "--help"])
        self._assert_no_blocked_calls(proc_help)
        self.assertEqual(proc_help.returncode, 64, proc_help.stderr)
        self.assertIn("agy-dispatch.sh", proc_help.stderr)
        self.assertIn("用法", proc_help.stderr)

        # No arguments exits with documented usage code 64 and prints missing-arg guidance.
        proc_empty = self._run([self.bash_bin, str(AGY_DISPATCH)])
        self._assert_no_blocked_calls(proc_empty)
        self.assertEqual(proc_empty.returncode, 64, proc_empty.stderr)
        self.assertIn("--repo", proc_empty.stderr)

        # Sub-actions with --help exit 64 and print usage.
        for sub in ("wait", "quota"):
            proc_sub = self._run([self.bash_bin, str(AGY_DISPATCH), sub, "--help"])
            self._assert_no_blocked_calls(proc_sub)
            self.assertEqual(proc_sub.returncode, 64, f"{sub} --help: {proc_sub.stderr}")
            self.assertIn("用法", proc_sub.stderr)

    def test_b_vm_lease_usage_and_no_args_isolated(self):
        # No arguments exits with documented usage code 2 and prints usage to stderr.
        proc_empty = self._run([self.bash_bin, str(VM_LEASE)])
        self._assert_no_blocked_calls(proc_empty)
        self.assertEqual(proc_empty.returncode, 2, proc_empty.stderr)
        self.assertIn("用法: lease.sh", proc_empty.stderr)

        # --help exits with documented usage code 2 and prints usage.
        proc_help = self._run([self.bash_bin, str(VM_LEASE), "--help"])
        self._assert_no_blocked_calls(proc_help)
        self.assertEqual(proc_help.returncode, 2, proc_help.stderr)
        self.assertIn("用法: lease.sh", proc_help.stderr)

    def test_c_remote_host_usage_fails_closed_when_host_var_unset(self):
        # 1. quota --host with WORKRO_REMOTE_HOST unset (no host arg) fails closed.
        proc_missing = self._run([self.bash_bin, str(AGY_DISPATCH), "quota", "--host"])
        self._assert_no_blocked_calls(proc_missing)
        self.assertNotEqual(proc_missing.returncode, 0)
        self.assertIn("WORKRO_REMOTE_HOST", proc_missing.stderr)

        # 2. quota --host "" with WORKRO_REMOTE_HOST unset fails closed.
        proc_empty = self._run([self.bash_bin, str(AGY_DISPATCH), "quota", "--host", ""])
        self._assert_no_blocked_calls(proc_empty)
        self.assertNotEqual(proc_empty.returncode, 0)
        self.assertIn("WORKRO_REMOTE_HOST", proc_empty.stderr)

        # 3. wait --host with WORKRO_REMOTE_HOST unset fails closed.
        proc_wait = self._run(
            [self.bash_bin, str(AGY_DISPATCH), "wait", "--terminal", "term-1", "--task", "t1", "--host"]
        )
        self._assert_no_blocked_calls(proc_wait)
        self.assertNotEqual(proc_wait.returncode, 0)
        self.assertIn("WORKRO_REMOTE_HOST", proc_wait.stderr)

        # 4. dispatch --host with WORKRO_REMOTE_HOST unset fails closed.
        proc_dispatch = self._run(
            [self.bash_bin, str(AGY_DISPATCH), "--host", "--repo", "owner/name", "--task", "t1"]
        )
        self._assert_no_blocked_calls(proc_dispatch)
        self.assertNotEqual(proc_dispatch.returncode, 0)
        self.assertIn("WORKRO_REMOTE_HOST", proc_dispatch.stderr)

        # 5. Remote host given but WORKRO_VENDOR_ROOT unset fails closed before ssh.
        proc_no_root = self._run([self.bash_bin, str(AGY_DISPATCH), "quota", "--host", "host-x"])
        self._assert_no_blocked_calls(proc_no_root)
        self.assertNotEqual(proc_no_root.returncode, 0)
        self.assertIn("remote_vendor_root", proc_no_root.stderr)

    def test_c_egress_policy_unset_fails_closed_on_dry_run(self):
        prompt_file = self.tmp_root / "task.md"
        prompt_file.write_text("真实样本：无\n测试任务书\n", encoding="utf-8")
        proc = self._run(
            self._agy_dispatch_cmd(prompt_file, extra_args=("--dry-run",)),
            extra_env={
                "WORKRO_CLOUD_PAUSE_FILE": str(self.tmp_root / "no-pause"),
                "WORKRO_CLOUD_STATE_DIR": str(self.tmp_root / "agy-state"),
            },
        )
        self._assert_no_blocked_calls(proc)
        self.assertEqual(proc.returncode, 66, proc.stderr)
        self.assertIn("policy_unavailable", proc.stderr)

    def test_c_owner_path_env_vars_fail_closed_when_unset(self):
        # 1-2. agy-dispatch.sh: when HOME is unset or non-absolute, no defaults apply
        #      (even if XDG_STATE_HOME is set), preserving fail-closed behaviour.
        prompt_file, full_env = self._agy_dry_run_setup()
        xdg_dir = self.tmp_root / "ignored-xdg-without-abs-home"
        for bad_home in (None, "", "relative/home"):
            # 1. unset WORKRO_CLOUD_PAUSE_FILE fails closed (rc 66).
            no_pause = dict(full_env, HOME=bad_home, XDG_STATE_HOME=str(xdg_dir))
            no_pause.pop("WORKRO_CLOUD_PAUSE_FILE")
            proc_pause = self._run(
                self._agy_dispatch_cmd(prompt_file, where="cloud", extra_args=("--dry-run",)),
                extra_env=no_pause,
            )
            self._assert_no_blocked_calls(proc_pause)
            self.assertEqual(proc_pause.returncode, 66, f"bad_home={bad_home!r} stderr={proc_pause.stderr!r}")
            self.assertIn("WORKRO_CLOUD_PAUSE_FILE", proc_pause.stderr)

            # 2. unset WORKRO_CLOUD_STATE_DIR fails closed (rc 2).
            no_state = dict(full_env, HOME=bad_home, XDG_STATE_HOME=str(xdg_dir))
            no_state.pop("WORKRO_CLOUD_STATE_DIR")
            proc_state = self._run(
                self._agy_dispatch_cmd(prompt_file, where="cloud", extra_args=("--dry-run",)),
                extra_env=no_state,
            )
            self._assert_no_blocked_calls(proc_state)
            self.assertEqual(proc_state.returncode, 2, f"bad_home={bad_home!r} stderr={proc_state.stderr!r}")
            self.assertIn("WORKRO_CLOUD_STATE_DIR", proc_state.stderr)

        # 3. agy-dispatch.sh: unset WORKRO_AGY_SETTINGS_FILE with missing default settings file
        #    still fails closed (rc 10) without auto-writing trust config.
        no_settings = dict(full_env)
        no_settings.pop("WORKRO_AGY_SETTINGS_FILE")
        proc_settings = self._run(
            self._agy_dispatch_cmd(prompt_file, where="cloud", extra_args=("--dry-run",)),
            extra_env=no_settings,
        )
        self._assert_no_blocked_calls(proc_settings)
        self.assertEqual(proc_settings.returncode, 10, proc_settings.stderr)
        expected_default_settings = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
        self.assertIn(str(expected_default_settings), proc_settings.stderr)
        self.assertFalse(expected_default_settings.exists())

        # 4. instabox-api.sh: unset WORKRO_VM_STATE_BASE, WORKRO_INSTABOX_KEY_DIR, and
        #    WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX fail closed (rc 2).
        instabox_api = VENDOR_ROOT / "scripts" / "vm" / "instabox-api.sh"
        proc_vm_base = self._run([self.bash_bin, str(instabox_api), "install-id"])
        self._assert_no_blocked_calls(proc_vm_base)
        self.assertEqual(proc_vm_base.returncode, 2, proc_vm_base.stderr)
        self.assertIn("WORKRO_VM_STATE_BASE", proc_vm_base.stderr)

        state_base = self.tmp_root / "vm-state-base"
        console_dir = state_base / "console"
        console_dir.mkdir(parents=True, exist_ok=True)
        (console_dir / "shared.json").write_text(
            json.dumps(
                {
                    "instabox": {
                        "accounts": [
                            {"id": "acct_file", "key_source": "file"},
                            {"id": "acct_kc", "key_source": "keychain"},
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        proc_key_dir = self._run(
            [self.bash_bin, str(instabox_api), "key-check", "acct_file"],
            extra_env={"WORKRO_VM_STATE_BASE": str(state_base)},
        )
        self._assert_no_blocked_calls(proc_key_dir)
        self.assertEqual(proc_key_dir.returncode, 2, proc_key_dir.stderr)
        self.assertIn("WORKRO_INSTABOX_KEY_DIR", proc_key_dir.stderr)

        proc_kc = self._run(
            [self.bash_bin, str(instabox_api), "key-check", "acct_kc"],
            extra_env={"WORKRO_VM_STATE_BASE": str(state_base)},
        )
        self._assert_no_blocked_calls(proc_kc)
        self.assertEqual(proc_kc.returncode, 2, proc_kc.stderr)
        self.assertIn("WORKRO_INSTABOX_KEYCHAIN_SERVICE_PREFIX", proc_kc.stderr)

    def _make_strict_trap_bin(self, name, trapped_tools):
        trap_dir = self.tmp_root / f"strict-bin-{name}"
        trap_log = self.tmp_root / f"strict-trap-{name}.log"
        trap_dir.mkdir(exist_ok=True)
        for allowed in ("bash", "dirname"):
            resolved = shutil.which(allowed)
            if resolved:
                link = trap_dir / allowed
                if not link.exists():
                    os.symlink(resolved, link)
        for tool in trapped_tools:
            stub = trap_dir / tool
            stub.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' '{tool}' >> '{trap_log}'\n"
                f"exit {TRAP_EXIT_CODE}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
        return trap_dir, trap_log

    def test_f1_lease_sh_rejects_invalid_state_base_without_external_calls(self):
        trapped = (
            "jq", "curl", "orca", "ssh", "gh", "python3", "mktemp",
            "mkdir", "rm", "mv", "find", "cat", "sed", "stat", "date", "od",
        )
        trap_dir, trap_log = self._make_strict_trap_bin("lease", trapped)
        # Plant a decoys lease under relative/state to verify relative paths are never walked either.
        rel_lease = self.tmp_root / "relative" / "state" / "vm" / "leases" / "acct1" / "1.d"
        rel_lease.mkdir(parents=True, exist_ok=True)
        (rel_lease / "account").write_text("acct1\n", encoding="utf-8")
        bad_values = (None, "", "relative/state", "/tmp/../escape", "/")

        for bad in bad_values:
            for subcmd in (["list"], ["cap", "acct1"], ["delete", "m_123", "acct1"]):
                if trap_log.exists():
                    trap_log.unlink()
                env = {
                    "HOME": str(self.fake_home),
                    "TMPDIR": str(self.fake_tmpdir),
                    "PATH": str(trap_dir),
                    "LC_ALL": "C",
                }
                if bad is not None:
                    env["WORKRO_VM_STATE_BASE"] = bad
                proc = subprocess.run(
                    [str(trap_dir / "bash"), str(VM_LEASE), *subcmd],
                    cwd=str(self.tmp_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 2, f"bad={bad!r} subcmd={subcmd} stderr={proc.stderr!r}")
                self.assertEqual(proc.stdout, "", f"bad={bad!r} subcmd={subcmd} stdout={proc.stdout!r}")
                self.assertIn("WORKRO_VM_STATE_BASE", proc.stderr)
                invoked = trap_log.read_text(encoding="utf-8") if trap_log.exists() else ""
                self.assertEqual(invoked, "", f"external command ran for bad={bad!r} subcmd={subcmd}: {invoked!r}")

        # Direct sourced function calls must also check rc and non-empty before joining paths.
        for bad in (None, "", "relative/state"):
            for fn_call in (
                "lease_root",
                "lease_list_json",
                "lease_cooling acct1",
                "lease_open_adhoc acct1 testcmd",
                "lease_delete_machine m_123 acct1",
            ):
                if trap_log.exists():
                    trap_log.unlink()
                env = {
                    "HOME": str(self.fake_home),
                    "TMPDIR": str(self.fake_tmpdir),
                    "PATH": str(trap_dir),
                    "LC_ALL": "C",
                }
                if bad is not None:
                    env["WORKRO_VM_STATE_BASE"] = bad
                proc = subprocess.run(
                    [str(trap_dir / "bash"), "-c", f'. "{VM_LEASE}" && {fn_call}'],
                    cwd=str(self.tmp_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 2, f"bad={bad!r} fn={fn_call} stderr={proc.stderr!r}")
                self.assertEqual(proc.stdout, "", f"bad={bad!r} fn={fn_call} stdout={proc.stdout!r}")
                self.assertNotIn("/leases", proc.stdout)
                invoked = trap_log.read_text(encoding="utf-8") if trap_log.exists() else ""
                self.assertEqual(invoked, "", f"external command ran for bad={bad!r} fn={fn_call}: {invoked!r}")

    def test_f2_agy_dispatch_validates_state_dir_in_every_mode_before_external_calls(self):
        trapped = (
            "python3", "jq", "git", "agy", "orca", "ssh", "expect", "mktemp", "mkdir",
            "tr", "sed", "grep", "awk", "cat", "cp", "rm", "ls", "wc", "date", "head", "tail",
        )
        trap_dir, trap_log = self._make_strict_trap_bin("agy", trapped)
        prompt_file, full_env = self._agy_dry_run_setup()
        explicit_cwd = self.tmp_root / "explicit-cwd"
        explicit_cwd.mkdir(exist_ok=True)
        local_key = self.tmp_root / "synth-deploy-key"
        local_key.write_text("synthetic-key-not-real\n", encoding="utf-8")
        local_key.chmod(0o600)

        mode_arg_sets = (
            ("--where", "cloud", "--cwd", str(explicit_cwd), "--dry-run"),
            ("--where", "cloud", "--cwd", str(explicit_cwd)),
            ("--where", "cloud", "--dry-run"),
            ("--where", "local", "--key-file", str(local_key), "--dry-run"),
            ("--where", "local", "--key-file", str(local_key)),
        )
        # Explicit invalid WORKRO_CLOUD_STATE_DIR values fail closed even with absolute HOME;
        # unset/empty values fail closed when HOME is unset or relative; invalid XDG_STATE_HOME
        # also fails closed through the same state-dir validation before any external call.
        bad_cases = (
            ("explicit-rel", str(self.fake_home), None, "relative/state"),
            ("explicit-dotdot", str(self.fake_home), None, "/tmp/../escape"),
            ("explicit-root", str(self.fake_home), None, "/"),
            ("unset-no-home", None, None, None),
            ("empty-no-home", None, None, ""),
            ("unset-rel-home", "relative/home", None, None),
            ("empty-rel-home", "relative/home", None, ""),
            ("xdg-rel", str(self.fake_home), "relative/xdg", None),
            ("xdg-dotdot", str(self.fake_home), "/tmp/../escape", None),
        )

        for bidx, (label, home_val, xdg_val, state_val) in enumerate(bad_cases):
            for idx, mode_args in enumerate(mode_arg_sets):
                if trap_log.exists():
                    trap_log.unlink()
                case_tmp = self.tmp_root / f"agy-notmp-{bidx}-{idx}"
                case_tmp.mkdir(parents=True, exist_ok=True)
                env = {
                    "TMPDIR": str(case_tmp),
                    "PATH": str(trap_dir),
                    "LC_ALL": "C",
                    "WORKRO_REPO_POLICY": full_env["WORKRO_REPO_POLICY"],
                    "WORKRO_CLOUD_LANE_FILE": full_env["WORKRO_CLOUD_LANE_FILE"],
                    "WORKRO_AGY_SETTINGS_FILE": full_env["WORKRO_AGY_SETTINGS_FILE"],
                    "WORKRO_CLOUD_PAUSE_FILE": full_env["WORKRO_CLOUD_PAUSE_FILE"],
                }
                if home_val is not None:
                    env["HOME"] = home_val
                if xdg_val is not None:
                    env["XDG_STATE_HOME"] = xdg_val
                if state_val is not None:
                    env["WORKRO_CLOUD_STATE_DIR"] = state_val
                proc = subprocess.run(
                    [
                        str(trap_dir / "bash"),
                        str(AGY_DISPATCH),
                        "--repo",
                        "owner/name",
                        "--task",
                        "t1",
                        "--prompt-file",
                        str(prompt_file),
                        "--model",
                        "m1",
                        *mode_args,
                    ],
                    cwd=str(self.tmp_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 2, f"case={label} mode={mode_args} stderr={proc.stderr!r}")
                self.assertIn("WORKRO_CLOUD_STATE_DIR", proc.stderr)
                self.assertEqual(list(case_tmp.iterdir()), [], f"temp dir created for case={label} mode={mode_args}")
                invoked = trap_log.read_text(encoding="utf-8") if trap_log.exists() else ""
                self.assertEqual(invoked, "", f"external command ran for case={label} mode={mode_args}: {invoked!r}")

        # wait without --task-dir must also fail closed before running python3/orca when
        # HOME is unset/relative or WORKRO_CLOUD_STATE_DIR is invalid.
        wait_bad_envs = (
            {"TMPDIR": str(self.fake_tmpdir), "PATH": str(trap_dir), "LC_ALL": "C"},
            {"HOME": "relative/home", "TMPDIR": str(self.fake_tmpdir), "PATH": str(trap_dir), "LC_ALL": "C"},
            {
                "HOME": str(self.fake_home),
                "WORKRO_CLOUD_STATE_DIR": "relative/state",
                "TMPDIR": str(self.fake_tmpdir),
                "PATH": str(trap_dir),
                "LC_ALL": "C",
            },
        )
        for wait_env in wait_bad_envs:
            if trap_log.exists():
                trap_log.unlink()
            proc_wait = subprocess.run(
                [
                    str(trap_dir / "bash"),
                    str(AGY_DISPATCH),
                    "wait",
                    "--terminal",
                    "term-1",
                    "--task",
                    "t1",
                ],
                cwd=str(self.tmp_root),
                env=wait_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_wait.returncode, 2, f"wait_env={wait_env!r} stderr={proc_wait.stderr!r}")
            self.assertIn("WORKRO_CLOUD_STATE_DIR", proc_wait.stderr)
            invoked = trap_log.read_text(encoding="utf-8") if trap_log.exists() else ""
            self.assertEqual(invoked, "", f"external command ran in wait without valid state dir: {invoked!r}")

    def test_c_agy_dispatch_safe_defaults_under_fake_home(self):
        prompt_file, full_env = self._agy_dry_run_setup()
        policy_only_env = {
            "WORKRO_REPO_POLICY": full_env["WORKRO_REPO_POLICY"],
            "WORKRO_CLOUD_LANE_FILE": full_env["WORKRO_CLOUD_LANE_FILE"],
        }
        real_home = Path(os.path.realpath(str(self.fake_home)))
        default_state_dir = self.fake_home / ".local" / "state" / "workro-cloud"
        default_launch_dir = default_state_dir / "agy-launch"
        default_launch_real = real_home / ".local" / "state" / "workro-cloud" / "agy-launch"
        default_pause_file = self.fake_home / ".local" / "state" / "workro-cloud-paused"
        default_settings_file = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"

        default_settings_file.parent.mkdir(parents=True, exist_ok=True)
        default_settings_file.write_text(
            json.dumps({"trustedWorkspaces": [str(default_launch_real)]}),
            encoding="utf-8",
        )

        # 1. All three variables unset -> resolves to defaults under fake HOME.
        cloud_args = self._agy_dispatch_cmd(
            prompt_file, where="cloud", extra_args=("--dry-run",)
        )
        proc_cloud = self._run(cloud_args, extra_env=policy_only_env)
        self._assert_no_blocked_calls(proc_cloud)
        self.assertEqual(proc_cloud.returncode, 0, proc_cloud.stderr)
        self.assertTrue(default_launch_dir.is_dir(), "default state launch dir was not created")
        self.assertEqual(json.loads(proc_cloud.stdout)["cwd"], str(default_launch_real))

        # Local dry-run also resolves state dir default under fake HOME.
        local_args = [*cloud_args[:-1], "local"]
        proc_local = self._run(local_args, extra_env=policy_only_env)
        self._assert_no_blocked_calls(proc_local)
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        self.assertIn(str(default_state_dir / "agy-work"), json.loads(proc_local.stdout)["cwd"])

        # 2. Explicitly empty values also take the same defaults.
        empty_env = dict(
            policy_only_env,
            WORKRO_CLOUD_STATE_DIR="",
            WORKRO_CLOUD_PAUSE_FILE="",
            WORKRO_AGY_SETTINGS_FILE="",
        )
        proc_empty = self._run(cloud_args, extra_env=empty_env)
        self._assert_no_blocked_calls(proc_empty)
        self.assertEqual(proc_empty.returncode, 0, proc_empty.stderr)
        self.assertEqual(json.loads(proc_empty.stdout)["cwd"], str(default_launch_real))

        # 3. Default pause file is actively checked (both regular file and dangling symlink).
        default_pause_file.write_text("paused\n", encoding="utf-8")
        proc_paused = self._run(cloud_args, extra_env=policy_only_env)
        self._assert_no_blocked_calls(proc_paused)
        self.assertEqual(proc_paused.returncode, 66, proc_paused.stderr)
        self.assertIn(str(default_pause_file), proc_paused.stderr)
        default_pause_file.unlink()

        default_pause_file.symlink_to(self.tmp_root / "nonexistent-pause-target")
        proc_pause_sym = self._run(cloud_args, extra_env=policy_only_env)
        self._assert_no_blocked_calls(proc_pause_sym)
        self.assertEqual(proc_pause_sym.returncode, 66, proc_pause_sym.stderr)
        self.assertIn(str(default_pause_file), proc_pause_sym.stderr)
        default_pause_file.unlink()

        # 4. Default settings file is actively checked (untrusted workspace rejected with rc 10).
        default_settings_file.write_text(json.dumps({"trustedWorkspaces": []}), encoding="utf-8")
        proc_untrusted = self._run(cloud_args, extra_env=policy_only_env)
        self._assert_no_blocked_calls(proc_untrusted)
        self.assertEqual(proc_untrusted.returncode, 10, proc_untrusted.stderr)
        self.assertIn(str(default_settings_file), proc_untrusted.stderr)
        default_settings_file.write_text(
            json.dumps({"trustedWorkspaces": [str(default_launch_real)]}),
            encoding="utf-8",
        )

        # 5. Existing symlink refusal applies to defaulted launch directory.
        default_launch_dir.rmdir()
        sym_target = self.tmp_root / "sym-launch-target"
        sym_target.mkdir()
        default_launch_dir.symlink_to(sym_target)
        proc_launch_sym = self._run(cloud_args, extra_env=policy_only_env)
        self._assert_no_blocked_calls(proc_launch_sym)
        self.assertEqual(proc_launch_sym.returncode, 66, proc_launch_sym.stderr)
        self.assertIn("符号链接", proc_launch_sym.stderr)

    def test_c_agy_dispatch_safe_defaults_honour_xdg_state_home(self):
        prompt_file, full_env = self._agy_dry_run_setup()
        xdg_state = self.tmp_root / "custom-xdg-state"
        xdg_state.mkdir()
        xdg_state_real = Path(os.path.realpath(str(xdg_state)))
        xdg_launch_real = xdg_state_real / "workro-cloud" / "agy-launch"
        xdg_pause_file = xdg_state / "workro-cloud-paused"

        # Plant a decoy pause file under $HOME/.local/state to prove XDG_STATE_HOME takes precedence.
        home_state = self.fake_home / ".local" / "state"
        home_state.mkdir(parents=True, exist_ok=True)
        (home_state / "workro-cloud-paused").write_text("decoy\n", encoding="utf-8")

        default_settings_file = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
        default_settings_file.parent.mkdir(parents=True, exist_ok=True)
        default_settings_file.write_text(
            json.dumps({"trustedWorkspaces": [str(xdg_launch_real)]}),
            encoding="utf-8",
        )

        xdg_env = {
            "WORKRO_REPO_POLICY": full_env["WORKRO_REPO_POLICY"],
            "WORKRO_CLOUD_LANE_FILE": full_env["WORKRO_CLOUD_LANE_FILE"],
            "XDG_STATE_HOME": str(xdg_state),
        }
        cloud_args = self._agy_dispatch_cmd(
            prompt_file, where="cloud", extra_args=("--dry-run",)
        )
        proc = self._run(cloud_args, extra_env=xdg_env)
        self._assert_no_blocked_calls(proc)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["cwd"], str(xdg_launch_real))
        self.assertFalse((home_state / "workro-cloud").exists())

        # Local dry-run also honours XDG_STATE_HOME for state dir.
        proc_local = self._run([*cloud_args[:-1], "local"], extra_env=xdg_env)
        self._assert_no_blocked_calls(proc_local)
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        self.assertIn(str(xdg_state / "workro-cloud" / "agy-work"), json.loads(proc_local.stdout)["cwd"])

        # Pause file under XDG_STATE_HOME blocks dispatch with rc 66.
        xdg_pause_file.write_text("paused\n", encoding="utf-8")
        proc_paused = self._run(cloud_args, extra_env=xdg_env)
        self._assert_no_blocked_calls(proc_paused)
        self.assertEqual(proc_paused.returncode, 66, proc_paused.stderr)
        self.assertIn(str(xdg_pause_file), proc_paused.stderr)

    def test_c_agy_dispatch_explicit_env_overrides_defaults_and_xdg(self):
        prompt_file, full_env = self._agy_dry_run_setup()
        xdg_state = self.tmp_root / "xdg-override-decoy"
        xdg_state.mkdir()
        xdg_launch_real = Path(os.path.realpath(str(xdg_state))) / "workro-cloud" / "agy-launch"
        home_state = self.fake_home / ".local" / "state"
        home_state.mkdir(parents=True, exist_ok=True)
        # Plant pause decoys at both default locations and malformed JSON at default settings path.
        (home_state / "workro-cloud-paused").write_text("decoy\n", encoding="utf-8")
        xdg_pause_decoy = xdg_state / "workro-cloud-paused"
        xdg_pause_decoy.write_text("decoy\n", encoding="utf-8")
        default_settings_file = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
        default_settings_file.parent.mkdir(parents=True, exist_ok=True)
        default_settings_file.write_text("{not-valid-json", encoding="utf-8")

        explicit_env = dict(full_env, XDG_STATE_HOME=str(xdg_state))
        explicit_launch_real = os.path.realpath(
            str(Path(full_env["WORKRO_CLOUD_STATE_DIR"]) / "agy-launch")
        )
        cloud_args = self._agy_dispatch_cmd(
            prompt_file, where="cloud", extra_args=("--dry-run",)
        )
        # Falsifiable controls: removing each explicit override falls back to the defaulted path.
        no_explicit_pause = dict(explicit_env)
        no_explicit_pause.pop("WORKRO_CLOUD_PAUSE_FILE")
        proc_def_pause = self._run(cloud_args, extra_env=no_explicit_pause)
        self._assert_no_blocked_calls(proc_def_pause)
        self.assertEqual(proc_def_pause.returncode, 66, proc_def_pause.stderr)
        self.assertIn(str(xdg_pause_decoy), proc_def_pause.stderr)

        no_explicit_settings = dict(explicit_env)
        no_explicit_settings.pop("WORKRO_AGY_SETTINGS_FILE")
        proc_def_settings = self._run(cloud_args, extra_env=no_explicit_settings)
        self._assert_no_blocked_calls(proc_def_settings)
        self.assertEqual(proc_def_settings.returncode, 10, proc_def_settings.stderr)
        self.assertIn(str(default_settings_file), proc_def_settings.stderr)

        xdg_trust_settings = self.tmp_root / "xdg-trust-settings.json"
        xdg_trust_settings.write_text(
            json.dumps({"trustedWorkspaces": [str(xdg_launch_real)]}),
            encoding="utf-8",
        )
        no_explicit_state = dict(explicit_env, WORKRO_AGY_SETTINGS_FILE=str(xdg_trust_settings))
        no_explicit_state.pop("WORKRO_CLOUD_STATE_DIR")
        proc_def_state = self._run(cloud_args, extra_env=no_explicit_state)
        self._assert_no_blocked_calls(proc_def_state)
        self.assertEqual(proc_def_state.returncode, 0, proc_def_state.stderr)
        self.assertEqual(json.loads(proc_def_state.stdout)["cwd"], str(xdg_launch_real))

        # All three explicit values win over both $HOME defaults and XDG_STATE_HOME decoys.
        proc = self._run(cloud_args, extra_env=explicit_env)
        self._assert_no_blocked_calls(proc)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["cwd"], explicit_launch_real)

        # Explicit pause file is the one enforced.
        explicit_pause = Path(full_env["WORKRO_CLOUD_PAUSE_FILE"])
        explicit_pause.write_text("paused\n", encoding="utf-8")
        proc_paused = self._run(cloud_args, extra_env=explicit_env)
        self._assert_no_blocked_calls(proc_paused)
        self.assertEqual(proc_paused.returncode, 66, proc_paused.stderr)
        self.assertIn(str(explicit_pause), proc_paused.stderr)

    def test_c_agy_dispatch_policy_still_fails_closed_with_defaults_active(self):
        prompt_file, full_env = self._agy_dry_run_setup()
        real_home = Path(os.path.realpath(str(self.fake_home)))
        default_launch_real = real_home / ".local" / "state" / "workro-cloud" / "agy-launch"
        default_settings_file = self.fake_home / ".gemini" / "antigravity-cli" / "settings.json"
        default_settings_file.parent.mkdir(parents=True, exist_ok=True)
        default_settings_file.write_text(
            json.dumps({"trustedWorkspaces": [str(default_launch_real)]}),
            encoding="utf-8",
        )

        cloud_args = self._agy_dispatch_cmd(
            prompt_file, where="cloud", extra_args=("--dry-run",)
        )
        # Positive control: with policy and lane provided and the three defaulted vars unset,
        # dry-run succeeds via the defaults (fails if any default is reverted).
        proc_ok = self._run(
            cloud_args,
            extra_env={
                "WORKRO_REPO_POLICY": full_env["WORKRO_REPO_POLICY"],
                "WORKRO_CLOUD_LANE_FILE": full_env["WORKRO_CLOUD_LANE_FILE"],
            },
        )
        self._assert_no_blocked_calls(proc_ok)
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)

        # With the three defaulted vars unset and WORKRO_REPO_POLICY unset, egress gate still refuses (rc 66).
        proc_no_policy = self._run(
            cloud_args,
            extra_env={"WORKRO_CLOUD_LANE_FILE": full_env["WORKRO_CLOUD_LANE_FILE"]},
        )
        self._assert_no_blocked_calls(proc_no_policy)
        self.assertEqual(proc_no_policy.returncode, 66, proc_no_policy.stderr)
        self.assertIn("policy_unavailable", proc_no_policy.stderr)

        # With the three defaulted vars unset and WORKRO_CLOUD_LANE_FILE unset, egress gate still refuses (rc 66).
        proc_no_lane = self._run(
            cloud_args,
            extra_env={"WORKRO_REPO_POLICY": full_env["WORKRO_REPO_POLICY"]},
        )
        self._assert_no_blocked_calls(proc_no_lane)
        self.assertEqual(proc_no_lane.returncode, 66, proc_no_lane.stderr)
        self.assertIn("lane_unavailable", proc_no_lane.stderr)

    def test_c_remote_host_negative_when_vars_set_reaches_ssh_stub(self):
        # Falsifiability control: when both WORKRO_REMOTE_HOST and WORKRO_VENDOR_ROOT
        # are explicitly configured, --host proceeds to invoke ssh (our 97 trap).
        proc = self._run(
            [self.bash_bin, str(AGY_DISPATCH), "quota", "--host"],
            extra_env={
                "WORKRO_REMOTE_HOST": "host-x",
                "WORKRO_VENDOR_ROOT": "/opt/workro/vendor/legacy",
            },
        )
        self.assertEqual(proc.returncode, TRAP_EXIT_CODE, proc.stderr)
        self.assertTrue(self.trap_log.exists())
        self.assertEqual(self.trap_log.read_text(encoding="utf-8").splitlines(), ["ssh"])

    def _agy_dry_run_setup(self):
        policy_file = self.tmp_root / "policy.json"
        lane_file = self.tmp_root / "lane.md"
        prompt_file = self.tmp_root / "task.md"
        policy_file.write_text('{"owner/name": {"local_only": false}}\n', encoding="utf-8")
        lane_file.write_text("|owner/name|\n", encoding="utf-8")
        prompt_file.write_text(_SAMPLE_TASK_BODY + "\n", encoding="utf-8")
        state_dir = self.tmp_root / "agy-state"
        launch_dir = state_dir / "agy-launch"
        launch_dir.mkdir(parents=True, exist_ok=True)
        settings_path = self.tmp_root / "agy-settings.json"
        settings_path.write_text(
            json.dumps({"trustedWorkspaces": [str(launch_dir.resolve())]}),
            encoding="utf-8",
        )
        return prompt_file, {
            "WORKRO_REPO_POLICY": str(policy_file),
            "WORKRO_CLOUD_LANE_FILE": str(lane_file),
            "WORKRO_CLOUD_STATE_DIR": str(state_dir),
            "WORKRO_AGY_SETTINGS_FILE": str(settings_path),
            "WORKRO_CLOUD_PAUSE_FILE": str(self.tmp_root / "agy-pause"),
        }

    def _agy_dry_run(self, where, dispatch_script=AGY_DISPATCH, extra_env=None):
        prompt_file, common_env = self._agy_dry_run_setup()
        if extra_env:
            common_env.update(extra_env)
        args = [
            self.bash_bin,
            str(dispatch_script),
            "--repo",
            "owner/name",
            "--task",
            "t1",
            "--prompt-file",
            str(prompt_file),
            "--model",
            "m1",
            "--dry-run",
            "--where",
            where,
        ]
        return self._run(args, extra_env=common_env)

    def _copy_vendor_scripts_tree(self):
        scripts_root = self.tmp_root / "scripts"
        shutil.copytree(VENDOR_ROOT / "scripts", scripts_root)
        return scripts_root / "cloud" / "agy-dispatch.sh", scripts_root / "cloud" / "prompt-tail.md"

    def test_agy_local_dispatch_creates_task_branch_with_workro_identity(self):
        prompt, env = self._agy_dry_run_setup()
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")
        for tool in ("git", "chmod", "perl"):
            (self.fake_bin / tool).symlink_to(shutil.which(tool))

        def git(*args):
            result = self._run(["git", *args], env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        origin = str(self.tmp_root / "origin")
        git("init", "-q", origin)
        git("-C", origin, "symbolic-ref", "HEAD", "refs/heads/main")
        git("-C", origin, "-c", "user.name=fixture", "-c", "user.email=fixture.invalid",
            "commit", "-q", "--allow-empty", "-m", "base")
        git("config", "--global", f"url.{origin}.insteadOf", "https://github.com/owner/name.git")
        for tool, body in {
            "agy": 'printf "m1\\tfixture model\\n"',
            "expect": "exit 1",
            "orca": ('[ "$1 $2" = "terminal create" ] || exit 1\n'
                     'for dir in "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/*; do : > "$dir/driver.ready"; done\n'
                     "printf '%s\\n' '{\"terminal\":\"term-t1\"}'"),
        }.items():
            stub = self.fake_bin / tool
            stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            stub.chmod(0o755)

        proc = self._run([self.bash_bin, str(AGY_DISPATCH), "--where", "local", "--repo", "owner/name",
                          "--task", "t1", "--model", "m1", "--prompt-file", str(prompt)], env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("terminal=term-t1 branch=workro/t1", proc.stdout.splitlines())
        state = Path(env["WORKRO_CLOUD_STATE_DIR"])
        meta_file, = (state / "agy-tasks").glob("*/meta.json")
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["branch"], "workro/t1")
        clone = meta["clone_dir"]
        self.assertEqual(git("-C", clone, "symbolic-ref", "HEAD"), "refs/heads/workro/t1")
        git("-C", clone, "commit", "-q", "--allow-empty", "-m", "writer")
        self.assertEqual(git("-C", clone, "show", "-s", "--format=%an <%ae>"),
                         f"Workro <{mail_address('noreply', 'users.noreply.github.com')}>")
        self.assertEqual(git("-C", clone, "config", "--local", "--get", "user.name"), "Workro")
        self.assertEqual(git("-C", clone, "config", "--local", "--get", "user.email"),
                         mail_address("noreply", "users.noreply.github.com"))

        run_agy = (meta_file.parent / "run-agy.sh").read_text(encoding="utf-8")
        exec_line, = [ln for ln in run_agy.splitlines() if ln.startswith("exec ")]
        argv = shlex.split(exec_line)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings["trustedWorkspaces"], [clone])
        allow = settings["permissions"]["allow"]
        self.assertEqual(allow, [
            "command(git add)", "command(git commit)", "command(git status)",
            "command(git diff)", "command(git log)", "command(git rev-parse)",
            "command(git checkout)",
        ])
        self.assertFalse([e for e in allow if "push" in e])
        self.assertFalse([e for e in allow if "*" in e])
        agy_argv = argv[[os.path.basename(a) for a in argv].index("agy"):]
        self.assertEqual(agy_argv[1:4], ["-p", "--model", "m1"])
        self.assertEqual(agy_argv[agy_argv.index("--mode") + 1], "auto")
        self.assertEqual(agy_argv[agy_argv.index("--output-format") + 1], "json")
        self.assertRegex(agy_argv[agy_argv.index("--print-timeout") + 1], r"^[1-9][0-9]*s$")
        for banned in ("-i", "--dangerously-skip-permissions", "--remote-agent"):
            self.assertNotIn(banned, argv)
        self.assertNotIn("always-proceed", run_agy)
        launch = (meta_file.parent / "launch.sh").read_text(encoding="utf-8")
        self.assertNotIn("expect", launch)
        self.assertNotIn("agy-key-driver", launch)

    def test_agy_local_dispatch_supports_branch_and_sha40_base(self):
        prompt, base_env = self._agy_dry_run_setup()
        base_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")
        for tool in ("git", "chmod", "perl"):
            (self.fake_bin / tool).symlink_to(shutil.which(tool))

        def git(*args):
            result = self._run(["git", *args], base_env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        origin = self.tmp_root / "origin-sha.git"
        work = self.tmp_root / "work-sha"
        git("init", "--bare", "-q", str(origin))
        git("-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
        git("clone", "-q", str(origin), str(work))
        git("-C", str(work), "checkout", "-q", "-b", "main")
        (work / "README.md").write_text("base\n", encoding="utf-8")
        git("-C", str(work), "add", "README.md")
        git("-C", str(work), "-c", "user.name=fixture", "-c", "user.email=fixture.invalid",
            "commit", "-q", "-m", "base")
        main_sha = git("-C", str(work), "rev-parse", "HEAD")
        git("-C", str(work), "push", "-q", "origin", "main")

        # Create an additional commit pushed only to a non-branch ref so git clone --no-tags
        # over file:// does not fetch it initially, exercising dgit fetch --depth=1 origin <sha>.
        (work / "README.md").write_text("rework\n", encoding="utf-8")
        git("-C", str(work), "add", "README.md")
        git("-C", str(work), "-c", "user.name=fixture", "-c", "user.email=fixture.invalid",
            "commit", "-q", "-m", "rework-tip")
        pr_sha = git("-C", str(work), "rev-parse", "HEAD")
        git("-C", str(work), "push", "-q", "origin", f"{pr_sha}:refs/pull/19/head")

        git("config", "--global", f"url.file://{origin}.insteadOf", "https://github.com/owner/name.git")
        orca_log = self.tmp_root / "orca-sha-calls.log"
        for tool, body in {
            "agy": 'printf "m1\\tfixture model\\n"',
            "expect": "exit 1",
            "orca": (
                '[ "$1 $2" = "terminal create" ] || exit 1\n'
                f'printf "%s\\n" "$*" >> "{orca_log}"\n'
                'for dir in "$WORKRO_CLOUD_STATE_DIR"/agy-tasks/*; do : > "$dir/driver.ready"; done\n'
                "printf '%s\\n' '{\"terminal\":\"term-sha\"}'"
            ),
        }.items():
            stub = self.fake_bin / tool
            stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            stub.chmod(0o755)

        def run_case(case_id, task_id, base_arg):
            state_dir = self.tmp_root / f"state-{case_id}"
            refs_dir = self.tmp_root / f"refs-{case_id}"
            env = dict(base_env, WORKRO_CLOUD_STATE_DIR=str(state_dir))
            if orca_log.exists():
                orca_log.unlink()
            proc = self._run(
                [
                    self.bash_bin,
                    str(AGY_DISPATCH),
                    "--where", "local",
                    "--repo", "owner/name",
                    "--task", task_id,
                    "--model", "m1",
                    "--base", base_arg,
                    "--refs-dir", str(refs_dir),
                    "--prompt-file", str(prompt),
                ],
                env,
            )
            return proc, state_dir, refs_dir

        for case_id, task_id, base_arg, expected_sha in (
            ("branch", "t-branch", "main", main_sha),
            ("sha-main", "t-sha-main", main_sha, main_sha),
            ("sha-fetch", "t-sha-fetch", pr_sha, pr_sha),
        ):
            proc, state_dir, refs_dir = run_case(case_id, task_id, base_arg)
            self.assertEqual(proc.returncode, 0, f"{case_id}: {proc.stderr}")
            self.assertIn(f"terminal=term-sha branch=workro/{task_id}", proc.stdout.splitlines())
            self.assertTrue(orca_log.exists(), f"{case_id}: orca terminal create did not run")
            self.assertTrue(list(refs_dir.iterdir()), f"{case_id}: ref snapshot was not written")
            meta_file, = (state_dir / "agy-tasks").glob("*/meta.json")
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(meta["branch"], f"workro/{task_id}")
            self.assertEqual(meta["base_sha"], expected_sha)
            clone = meta["clone_dir"]
            self.assertEqual(git("-C", clone, "symbolic-ref", "HEAD"), f"refs/heads/workro/{task_id}")
            self.assertEqual(git("-C", clone, "rev-parse", "HEAD"), expected_sha)

        # Negative control: nonexistent 40-hex SHA fails closed with exit 2 before terminal creation.
        missing_sha = "f" * 40
        proc_bad, _, _ = run_case("sha-missing", "t-sha-missing", missing_sha)
        self.assertEqual(proc_bad.returncode, 2, proc_bad.stderr)
        self.assertFalse(orca_log.exists(), "orca terminal create must not run when SHA base is missing")

    def _headless_local_run(self, mode):
        """Dispatch --where local against a file:// origin with a fake headless agy, then return state."""
        prompt, env = self._agy_dry_run_setup()
        agy_pids = self.tmp_root / "agy-pids.txt"
        expect_log = self.tmp_root / "expect-calls.log"
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", FAKE_AGY_MODE=mode,
                   FAKE_AGY_PIDS=str(agy_pids))
        for tool in ("git", "chmod", "perl", "ps", "sleep", "id"):
            if not (self.fake_bin / tool).exists():
                (self.fake_bin / tool).symlink_to(shutil.which(tool))

        def git(*args):
            result = self._run(["git", *args], env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        origin = self.tmp_root / "origin-headless.git"
        work = self.tmp_root / "work-headless"
        git("init", "--bare", "-q", str(origin))
        git("-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main")
        git("clone", "-q", str(origin), str(work))
        git("-C", str(work), "checkout", "-q", "-b", "main")
        (work / "README.md").write_text("base\n", encoding="utf-8")
        git("-C", str(work), "add", "README.md")
        git("-C", str(work), "-c", "user.name=fixture", "-c", "user.email=fixture.invalid",
            "commit", "-q", "-m", "base")
        git("-C", str(work), "push", "-q", "origin", "main")
        git("config", "--global", f"url.file://{origin}.insteadOf", "https://github.com/owner/name.git")
        stubs = {
            "agy": (
                'case "$1" in models) printf "m1\\tfixture model\\n"; exit 0 ;; esac\n'
                '[ "$1 $2" != "-p /usage" ] || { printf "{}\\n"; exit 0; }\n'
                '[ "$1" = "-p" ] || exit 64\n'
                'prev=""; for a in "$@"; do\n'
                '  [ "$prev" = --print-timeout ] && case "$a" in *[0-9][a-z]*) ;; *) exit 2 ;; esac\n'
                '  prev="$a"\n'
                'done\n'
                'if [ "$FAKE_AGY_MODE" = hang ]; then\n'
                '  sleep 300 & a=$!; sleep 300 & b=$!; printf "%s %s %s\\n" "$$" "$a" "$b" > "$FAKE_AGY_PIDS"; wait; exit 0\n'
                'fi\n'
                'mkdir -p src && printf "x\\n" > src/foo.py && git add src/foo.py && git commit -q -m fixture || exit 3\n'
                'case "$FAKE_AGY_MODE" in\n'
                '  success) printf \'{"status":"SUCCESS","result":"AGY-SHIP-OK workro/t1"}\\n\'; exit 0 ;;\n'
                '  waiting) printf \'{"status":"WAITING"}\\n\'; exit 0 ;;\n'
                '  denied) printf \'{"status":"SUCCESS","result":"","denied_actions":'
                '[{"action":"custom","display_name":"UpdateSteps"}]}\\n\'; exit 0 ;;\n'
                '  *) printf \'{"status":"ERROR"}\\n\'; exit 1 ;;\n'
                'esac'
            ),
            "expect": f"printf 'expect\\n' >> '{expect_log}'; exit 1",
            "orca": (
                'case "$1 $2" in\n'
                '  "terminal create")\n'
                '    shift 2; cmd=""\n'
                '    while [ $# -gt 0 ]; do case "$1" in --command) cmd="$2"; shift 2 ;; *) shift ;; esac; done\n'
                '    /bin/bash -c "$cmd" </dev/null >/dev/null 2>&1 &\n'
                "    printf '%s\\n' '{\"terminal\":\"term-t1\"}' ;;\n"
                '  "terminal close") exit 0 ;;\n'
                '  *) exit 1 ;;\n'
                'esac'
            ),
        }
        for tool, body in stubs.items():
            stub = self.fake_bin / tool
            stub.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            stub.chmod(0o755)
        proc = self._run([self.bash_bin, str(AGY_DISPATCH), "--where", "local", "--repo", "owner/name",
                          "--task", "t1", "--model", "m1", "--prompt-file", str(prompt)], env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        task_dir, = (Path(env["WORKRO_CLOUD_STATE_DIR"]) / "agy-tasks").glob("t1-*")
        return env, task_dir, origin, agy_pids, expect_log

    def _headless_wait(self, env, *extra):
        return subprocess.run(
            [self.bash_bin, str(AGY_DISPATCH), "wait", "--terminal", "term-t1", "--task", "t1",
             "--poll", "1", "--timeout", "60", *extra],
            cwd=str(self.tmp_root), env=self._isolated_env(env), capture_output=True, text=True, timeout=90,
        )

    @staticmethod
    def _origin_task_ref(env, origin):
        out = subprocess.run(["git", "--git-dir", str(origin), "for-each-ref", "refs/heads/workro/"],
                             env=env | {"PATH": os.environ["PATH"]}, capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def test_agy_local_headless_success_pushes_and_completes(self):
        env, task_dir, origin, _, expect_log = self._headless_local_run("success")
        out_file = self.tmp_root / "response.txt"
        proc = self._headless_wait(env, "--out", str(out_file))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("status=done terminal=term-t1 branch=workro/t1", proc.stdout)
        self.assertIn("AGY-SHIP-OK workro/t1", out_file.read_text(encoding="utf-8"))
        self.assertIn("headless status=SUCCESS exit=0", proc.stderr)
        summary = json.loads((task_dir / "headless-status.json").read_text(encoding="utf-8"))
        self.assertEqual(summary, {"status": "SUCCESS", "exit_code": 0, "ok": True})
        self.assertIn("refs/heads/workro/t1", self._origin_task_ref(env, origin))
        self.assertFalse(expect_log.exists(), "expect must not run in --where local")

    def test_agy_local_headless_pushes_only_the_validated_commit(self):
        env, task_dir, origin, _, _ = self._headless_local_run("success")
        real_git = os.path.realpath(self.fake_bin / "git")
        mark = self.tmp_root / "late-commit.mark"
        wrapper = self.fake_bin / "git"
        wrapper.unlink()
        # After the allowed_writes check reads the diff, a late writer commits README.md on the task branch.
        wrapper.write_text(
            "#!/bin/sh\n"
            f'"{real_git}" "$@"; rc=$?\n'
            'case " $* " in *" diff-tree "*)\n'
            f'  if [ ! -e "{mark}" ]; then : > "{mark}"; printf "late\\n" > "$2/README.md"\n'
            f'    "{real_git}" -C "$2" commit -q -a -m late </dev/null >/dev/null 2>&1; fi ;;\n'
            "esac\nexit $rc\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        proc = self._headless_wait(env)
        self.assertTrue(mark.exists(), "late commit hook did not run")
        self.assertEqual(proc.returncode, 20, proc.stderr)
        self.assertNotIn("status=done", proc.stdout)

        def origin_git(*args):
            return subprocess.run(["git", "--git-dir", str(origin), *args], env=env | {"PATH": os.environ["PATH"]},
                                  capture_output=True, text=True, check=True).stdout
        self.assertEqual(origin_git("show", "refs/heads/workro/t1:README.md"), "base\n")
        self.assertEqual(origin_git("diff", "--name-only", "refs/heads/main", "refs/heads/workro/t1").split(),
                         ["src/foo.py"])

    def test_agy_local_headless_error_and_waiting_fail_fast_without_push(self):
        for mode, status, agy_rc, wait_rc in (("error", "ERROR", 1, 22), ("waiting", "WAITING", 0, 20)):
            with self.subTest(mode=mode):
                self.tearDown()
                self.setUp()
                env, task_dir, origin, _, expect_log = self._headless_local_run(mode)
                proc = self._headless_wait(env)
                self.assertEqual(proc.returncode, wait_rc, proc.stderr)
                self.assertIn(f"status={status}", proc.stderr)
                self.assertNotIn("status=done", proc.stdout)
                summary = json.loads((task_dir / "headless-status.json").read_text(encoding="utf-8"))
                self.assertEqual(summary, {"status": status, "exit_code": agy_rc, "ok": False})
                self.assertEqual(self._origin_task_ref(env, origin), "", "non-SUCCESS must never push")
                self.assertFalse(expect_log.exists(), "expect must not run in --where local")

    def test_agy_local_headless_denied_actions_fail_fast_without_push(self):
        """Negative sample: SUCCESS + exit 0 + non-empty denied_actions is DENIED, never pushed, never needs_human."""
        env, task_dir, origin, _, expect_log = self._headless_local_run("denied")
        proc = self._headless_wait(env)
        self.assertEqual(proc.returncode, 22, proc.stderr)
        self.assertIn("headless status=DENIED exit=0 denied_actions=UpdateSteps", proc.stderr)
        self.assertIn("status=DENIED terminal=term-t1 branch=workro/t1", proc.stdout)
        self.assertNotIn("status=done", proc.stdout)
        self.assertNotIn("需要人工介入", proc.stdout + proc.stderr)
        summary = json.loads((task_dir / "headless-status.json").read_text(encoding="utf-8"))
        self.assertEqual(summary, {"status": "DENIED", "exit_code": 0, "ok": False,
                                   "denied_actions": ["UpdateSteps"]})
        self.assertEqual(self._origin_task_ref(env, origin), "", "denied_actions must never push")
        self.assertFalse(expect_log.exists(), "expect must not run in --where local")

    def test_agy_local_preamble_forbids_custom_permission_tools(self):
        proc_local = self._agy_dry_run("local")
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        local_prompt = json.loads(proc_local.stdout)["prompt"]["text"]
        head = local_prompt.split("【Agy 本机执行者固定约束", 1)[1].split("\n\n", 1)[0]
        line = next((ln for ln in head.splitlines() if "update_steps" in ln), "")
        for tool in ("update_steps", "manage_task", "ask_question", "schedule", "invoke_subagent"):
            self.assertIn(tool, line)
        self.assertIn("无头模式", line)
        self.assertIn("自定义权限", line)
        self.assertIn("等它跑完", line)
        proc_cloud = self._agy_dry_run("cloud")
        self.assertEqual(proc_cloud.returncode, 0, proc_cloud.stderr)
        self.assertNotIn("update_steps", json.loads(proc_cloud.stdout)["prompt"]["text"])

    def test_agy_local_headless_sigterm_leaves_no_child_processes(self):
        """SIGTERM negative sample: zero surviving descendants in agy's own process group.

        Teardown covers agy's own process group (same-PGID descendants) only; processes that
        leave that group via setpgrp or setsid belong to OS cgroup or terminal teardown and are
        out of scope.
        """
        import signal
        import time

        env, task_dir, origin, agy_pids, expect_log = self._headless_local_run("hang")
        deadline = time.time() + 20
        while not (agy_pids.exists() and agy_pids.read_text(encoding="utf-8").strip()) and time.time() < deadline:
            time.sleep(0.1)
        pids = [int(x) for x in agy_pids.read_text(encoding="utf-8").split()]
        driver_pid = int((task_dir / "driver.pid").read_text(encoding="utf-8").strip())
        self.assertEqual(len(pids), 3)

        def alive(pid):
            out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
            return out.returncode == 0 and out.stdout.strip() != "" and not out.stdout.strip().startswith("Z")

        self.assertTrue(all(alive(p) for p in [driver_pid, *pids]))
        os.kill(driver_pid, signal.SIGTERM)
        status_file = task_dir / "headless-status.json"
        while not status_file.exists() and time.time() < deadline + 20:
            time.sleep(0.1)
        while alive(driver_pid) and time.time() < deadline + 25:
            time.sleep(0.1)
        try:
            self.assertEqual([p for p in [driver_pid, *pids] if alive(p)], [], "SIGTERM left child processes")
            self.assertEqual(json.loads(status_file.read_text(encoding="utf-8"))["status"], "TERMINATED")
        finally:
            for p in pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass
        self.assertEqual(self._origin_task_ref(env, origin), "")
        self.assertFalse(expect_log.exists(), "expect must not run in --where local")

    def _local_wait_watchdog_fixture(self, *, headless_summary=None, with_runner=False, orca_body=""):
        """Create a minimal local clone + task dir for wait watchdog negative samples."""
        for tool in ("git", "ps", "sleep", "id"):
            if not (self.fake_bin / tool).exists():
                (self.fake_bin / tool).symlink_to(shutil.which(tool))
        env = {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "WORKRO_CLOUD_STATE_DIR": str(self.tmp_root / "wd-state"),
        }

        def git(*args):
            res = self._run(["git", *args], env)
            self.assertEqual(res.returncode, 0, res.stderr)
            return res.stdout.strip()

        origin = self.tmp_root / "wd-origin.git"
        clone = self.tmp_root / "wd-clone"
        git("init", "--bare", "-q", str(origin))
        git("init", "-q", str(clone))
        git("-C", str(clone), "symbolic-ref", "HEAD", "refs/heads/main")
        (clone / "README.md").write_text("base\n", encoding="utf-8")
        git("-C", str(clone), "add", "README.md")
        git("-C", str(clone), "-c", "user.name=fixture", "-c", "user.email=fixture.invalid",
            "commit", "-q", "-m", "base")
        base_sha = git("-C", str(clone), "rev-parse", "HEAD")
        git("-C", str(clone), "remote", "add", "origin", str(origin))
        git("-C", str(clone), "push", "-q", "origin", "HEAD:refs/heads/main")
        git("-C", str(clone), "checkout", "-q", "-b", "workro/t1")
        (clone / "src").mkdir()
        (clone / "src" / "foo.py").write_text("x\n", encoding="utf-8")
        git("-C", str(clone), "add", "src/foo.py")
        git("-C", str(clone), "-c", "user.name=fixture", "-c", "user.email=fixture.invalid",
            "commit", "-q", "-m", "task")

        task_dir = self.tmp_root / "wd-task"
        task_dir.mkdir()
        (task_dir / "meta.json").write_text(
            json.dumps({
                "repo": "owner/name",
                "branch": "workro/t1",
                "before_branch_sha": base_sha,
                "base_sha": base_sha,
                "where": "local",
                "clone_dir": os.path.realpath(str(clone)),
                "key_sent": False,
                "done_marker": "AGY-SHIP-OK",
                "allowed_writes": ["src/foo.py"],
            }) + "\n",
            encoding="utf-8",
        )
        if with_runner:
            (task_dir / "run-headless.py").write_text("# fixture\n", encoding="utf-8")
        if headless_summary is not None:
            (task_dir / "headless-status.json").write_text(
                json.dumps(headless_summary) + "\n", encoding="utf-8"
            )
        orca = self.fake_bin / "orca"
        orca.write_text("#!/bin/sh\n" + orca_body + "\n", encoding="utf-8")
        orca.chmod(0o755)
        return env, task_dir, origin

    @staticmethod
    def _pid_alive(pid):
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        return out.returncode == 0 and out.stdout.strip() != "" and not out.stdout.strip().startswith("Z")

    def test_agy_wait_delayed_terminal_read_reports_existing_headless_error_not_124(self):
        """Negative sample: stalled terminal read with existing ERROR/WAITING summary reports it, not 124."""
        import signal
        import time

        for status, agy_rc, wait_rc in (("ERROR", 1, 22), ("WAITING", 0, 20)):
            with self.subTest(status=status):
                self.tearDown()
                self.setUp()
                read_mark = self.tmp_root / "read-started.mark"
                read_pids = self.tmp_root / "read-pids.txt"
                orca_body = (
                    'case "$1 $2" in\n'
                    '  "terminal read")\n'
                    f'    : > "{read_mark}"\n'
                    '    sleep 300 & c=$!\n'
                    f'    printf "%s %s\\n" "$$" "$c" > "{read_pids}"\n'
                    '    wait "$c"; exit 0 ;;\n'
                    '  "terminal close") exit 0 ;;\n'
                    '  *) exit 1 ;;\n'
                    'esac'
                )
                env, task_dir, origin = self._local_wait_watchdog_fixture(
                    headless_summary={"status": status, "exit_code": agy_rc, "ok": False},
                    with_runner=False,
                    orca_body=orca_body,
                )
                t0 = time.monotonic()
                proc = subprocess.run(
                    [
                        self.bash_bin, str(AGY_DISPATCH), "wait",
                        "--terminal", "term-t1", "--task", "t1",
                        "--task-dir", str(task_dir), "--poll", "1", "--timeout", "1",
                    ],
                    cwd=str(self.tmp_root), env=self._isolated_env(env),
                    capture_output=True, text=True, timeout=20,
                )
                elapsed = time.monotonic() - t0
                pids = [int(x) for x in read_pids.read_text(encoding="utf-8").split()] if read_pids.exists() else []
                try:
                    self._assert_no_blocked_calls(proc)
                    self.assertTrue(read_mark.exists(), "terminal read stub did not run")
                    self.assertEqual(proc.returncode, wait_rc, f"rc={proc.returncode} stderr={proc.stderr!r}")
                    self.assertNotEqual(proc.returncode, 124)
                    self.assertIn(f"headless status={status} exit={agy_rc}", proc.stderr)
                    self.assertIn(f"status={status}", proc.stderr)
                    self.assertNotIn("status=done", proc.stdout)
                    self.assertLess(elapsed, 6.0, f"delayed terminal read overran cutoff+grace: {elapsed:.2f}s")
                    self.assertEqual([p for p in pids if self._pid_alive(p)], [], "stalled terminal read left child pids")
                    self.assertEqual(self._origin_task_ref(env, origin), "", "non-SUCCESS must never push")
                finally:
                    for p in pids:
                        try:
                            os.kill(p, signal.SIGKILL)
                        except OSError:
                            pass

        # Headless local wait with a long poll (30s > timeout 1s) where ERROR summary is written
        # on the first branch check must wake at cutoff and report ERROR (22), not 124 and not 30s.
        self.tearDown()
        self.setUp()
        env, task_dir, origin = self._local_wait_watchdog_fixture(
            headless_summary=None, with_runner=True, orca_body="exit 1",
        )
        real_git = os.path.realpath(str(self.fake_bin / "git"))
        hook_mark = self.tmp_root / "summary-written.mark"
        git_wrap = self.fake_bin / "git"
        git_wrap.unlink()
        git_wrap.write_text(
            "#!/bin/sh\n"
            f'"{real_git}" "$@"; rc=$?\n'
            'case " $* " in *" rev-parse "*)\n'
            f'  if [ ! -e "{hook_mark}" ]; then : > "{hook_mark}"\n'
            f'    printf \'{{"status":"ERROR","exit_code":1,"ok":false}}\\n\' > "{task_dir}/headless-status.json"\n'
            '  fi ;;\n'
            'esac\nexit $rc\n',
            encoding="utf-8",
        )
        git_wrap.chmod(0o755)
        t0 = time.monotonic()
        proc = subprocess.run(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--terminal", "term-t1", "--task", "t1",
                "--task-dir", str(task_dir), "--poll", "30", "--timeout", "1",
            ],
            cwd=str(self.tmp_root), env=self._isolated_env(env),
            capture_output=True, text=True, timeout=20,
        )
        elapsed = time.monotonic() - t0
        self._assert_no_blocked_calls(proc)
        self.assertTrue(hook_mark.exists(), "git rev-parse hook did not run")
        self.assertEqual(proc.returncode, 22, proc.stderr)
        self.assertIn("headless status=ERROR exit=1", proc.stderr)
        self.assertLess(elapsed, 6.0, f"poll sleep overran cutoff: {elapsed:.2f}s")
        self.assertEqual(self._origin_task_ref(env, origin), "")

    def test_agy_wait_hung_terminal_read_cut_off_within_cutoff_plus_grace(self):
        """Negative sample: genuinely hung wait is cut off within cutoff+grace with no surviving children."""
        import signal
        import time

        # 1. Direct wait (--timeout 1): terminal read traps SIGTERM and sleeps, terminal close also hangs.
        #    Watchdog escalates to SIGKILL and bounds close cleanup within cutoff(1s) + grace(3s).
        read_pids = self.tmp_root / "hung-read-pids.txt"
        close_pids = self.tmp_root / "hung-close-pids.txt"
        orca_body = (
            'case "$1 $2" in\n'
            '  "terminal read")\n'
            '    trap "" TERM\n'
            '    sleep 300 & c=$!\n'
            f'    printf "%s %s\\n" "$$" "$c" > "{read_pids}"\n'
            '    while :; do sleep 300; done ;;\n'
            '  "terminal close")\n'
            '    sleep 300 & c=$!\n'
            f'    printf "%s %s\\n" "$$" "$c" > "{close_pids}"\n'
            '    wait "$c"; exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac'
        )
        env, task_dir, origin = self._local_wait_watchdog_fixture(
            headless_summary=None, with_runner=False, orca_body=orca_body,
        )
        t0 = time.monotonic()
        proc = subprocess.run(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--terminal", "term-t1", "--task", "t1",
                "--task-dir", str(task_dir), "--poll", "1", "--timeout", "1",
            ],
            cwd=str(self.tmp_root), env=self._isolated_env(env),
            capture_output=True, text=True, timeout=20,
        )
        elapsed = time.monotonic() - t0
        pids = []
        for pf in (read_pids, close_pids):
            if pf.exists():
                pids.extend(int(x) for x in pf.read_text(encoding="utf-8").split())
        try:
            self._assert_no_blocked_calls(proc)
            self.assertEqual(proc.returncode, 124, proc.stderr)
            self.assertTrue(read_pids.exists(), "hung terminal read stub did not run")
            self.assertTrue(close_pids.exists(), "hung terminal close stub did not run")
            self.assertLess(elapsed, 6.5, f"hung wait overran cutoff(1s)+grace(3s): {elapsed:.2f}s")
            self.assertEqual([p for p in pids if self._pid_alive(p)], [], "hung wait left child processes")
            self.assertEqual(self._origin_task_ref(env, origin), "")
        finally:
            for p in pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass

        # 2. Remote wait (AGY_DISPATCH_VIA_HOST set, --timeout 6): reserves margin before the 6s local cutoff.
        self.tearDown()
        self.setUp()
        remote_pids = self.tmp_root / "remote-hung-pids.txt"
        orca_remote = (
            'case "$1 $2" in\n'
            '  "terminal read")\n'
            '    sleep 300 & c=$!\n'
            f'    printf "%s %s\\n" "$$" "$c" > "{remote_pids}"\n'
            '    wait "$c"; exit 0 ;;\n'
            '  "terminal close") exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac'
        )
        env2, task_dir2, origin2 = self._local_wait_watchdog_fixture(
            headless_summary=None, with_runner=False, orca_body=orca_remote,
        )
        env2["AGY_DISPATCH_VIA_HOST"] = "host-x"
        t0 = time.monotonic()
        proc2 = subprocess.run(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--terminal", "term-t1", "--task", "t1",
                "--task-dir", str(task_dir2), "--poll", "1", "--timeout", "6",
            ],
            cwd=str(self.tmp_root), env=self._isolated_env(env2),
            capture_output=True, text=True, timeout=20,
        )
        elapsed2 = time.monotonic() - t0
        pids2 = [int(x) for x in remote_pids.read_text(encoding="utf-8").split()] if remote_pids.exists() else []
        try:
            self._assert_no_blocked_calls(proc2)
            self.assertEqual(proc2.returncode, 124, proc2.stderr)
            self.assertTrue(remote_pids.exists(), "remote hung terminal read stub did not run")
            self.assertLess(elapsed2, 5.5, f"remote wait must finish before 6s local cutoff: {elapsed2:.2f}s")
            self.assertEqual([p for p in pids2 if self._pid_alive(p)], [], "remote hung wait left child processes")
            self.assertEqual(self._origin_task_ref(env2, origin2), "")
        finally:
            for p in pids2:
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass

    def test_agy_wait_failed_orca_read_signal_exit_does_not_abort_wait(self):
        """Negative sample: failed orca read exiting 143/130/129/124 or signaled must not mimic wait signal/timeout."""
        # 1. With existing headless ERROR summary: failed orca read must not exit 143/130/129/124;
        #    wait must still read headless-status.json and fail fast with ERROR (22).
        error_cases = (
            ("exit-143", "exit 143", []),
            ("exit-130", "exit 130", []),
            ("exit-129", "exit 129", []),
            ("exit-124", "exit 124", []),
            ("sigterm-self", "kill -TERM $$", []),
            ("agent-read-143", "exit 143", ["--session", "sess-1"]),
        )
        for label, fail_cmd, extra_args in error_cases:
            with self.subTest(phase="error-summary", case=label):
                self.tearDown()
                self.setUp()
                read_log = self.tmp_root / "orca-reads.log"
                orca_body = (
                    'case "$1 $2" in\n'
                    '  "agent list"|"agent read"|"terminal read")\n'
                    f'    printf "%s %s\\n" "$1" "$2" >> "{read_log}"\n'
                    f'    {fail_cmd} ;;\n'
                    '  "terminal close") exit 0 ;;\n'
                    '  *) exit 1 ;;\n'
                    'esac'
                )
                env, task_dir, origin = self._local_wait_watchdog_fixture(
                    headless_summary={"status": "ERROR", "exit_code": 1, "ok": False},
                    with_runner=False,
                    orca_body=orca_body,
                )
                proc = subprocess.run(
                    [
                        self.bash_bin, str(AGY_DISPATCH), "wait",
                        "--terminal", "term-t1", "--task", "t1",
                        "--task-dir", str(task_dir), "--poll", "1", "--timeout", "2",
                        *extra_args,
                    ],
                    cwd=str(self.tmp_root), env=self._isolated_env(env),
                    capture_output=True, text=True, timeout=20,
                )
                self._assert_no_blocked_calls(proc)
                self.assertTrue(read_log.exists(), f"{label}: orca read stub did not run")
                self.assertEqual(proc.returncode, 22, f"{label}: rc={proc.returncode} stderr={proc.stderr!r}")
                self.assertIn("headless status=ERROR exit=1", proc.stderr)
                self.assertIn("status=ERROR", proc.stderr)
                self.assertEqual(self._origin_task_ref(env, origin), "")

        # 2. Without headless summary: failed orca read must keep polling until timeout,
        #    run terminal close and timeout cleanup, and exit 124 with the timeout message.
        timeout_cases = (
            ("exit-143", "exit 143", "1", "2"),
            ("exit-130", "exit 130", "0", "1"),
            ("exit-124", "exit 124", "0", "1"),
            ("sigterm-self", "kill -TERM $$", "0", "1"),
        )
        for label, fail_cmd, poll_s, timeout_s in timeout_cases:
            with self.subTest(phase="timeout-cleanup", case=label):
                self.tearDown()
                self.setUp()
                read_log = self.tmp_root / "orca-term-reads.log"
                close_mark = self.tmp_root / "orca-close.mark"
                orca_body = (
                    'case "$1 $2" in\n'
                    '  "agent list")\n'
                    f'    {fail_cmd} ;;\n'
                    '  "terminal read")\n'
                    f'    printf "r\\n" >> "{read_log}"\n'
                    f'    {fail_cmd} ;;\n'
                    '  "terminal close")\n'
                    f'    : > "{close_mark}"\n'
                    '    exit 0 ;;\n'
                    '  *) exit 1 ;;\n'
                    'esac'
                )
                env, task_dir, origin = self._local_wait_watchdog_fixture(
                    headless_summary=None,
                    with_runner=False,
                    orca_body=orca_body,
                )
                proc = subprocess.run(
                    [
                        self.bash_bin, str(AGY_DISPATCH), "wait",
                        "--terminal", "term-t1", "--task", "t1",
                        "--task-dir", str(task_dir), "--poll", poll_s, "--timeout", timeout_s,
                    ],
                    cwd=str(self.tmp_root), env=self._isolated_env(env),
                    capture_output=True, text=True, timeout=20,
                )
                self._assert_no_blocked_calls(proc)
                self.assertEqual(proc.returncode, 124, f"{label}: rc={proc.returncode} stderr={proc.stderr!r}")
                self.assertTrue(read_log.exists(), f"{label}: terminal read stub did not run")
                self.assertGreaterEqual(
                    len(read_log.read_text(encoding="utf-8").splitlines()),
                    2,
                    f"{label}: wait stopped polling after first failed read instead of waiting for timeout",
                )
                self.assertTrue(close_mark.exists(), f"{label}: timeout cleanup did not call terminal close")
                self.assertIn("超时", proc.stderr)
                self.assertEqual(self._origin_task_ref(env, origin), "")

    def test_agy_wait_watchdog_expiry_still_ships_existing_headless_success(self):
        """Negative sample: SUCCESS:0 summary read in the final iteration after watchdog expiry must ship, not return 124."""
        import signal
        import time

        # 1. Delayed terminal read hits cutoff, then final check reads SUCCESS:0 -> must push and exit 0.
        read_mark = self.tmp_root / "succ-read-started.mark"
        read_pids = self.tmp_root / "succ-read-pids.txt"
        orca_body = (
            'case "$1 $2" in\n'
            '  "terminal read")\n'
            f'    : > "{read_mark}"\n'
            '    sleep 300 & c=$!\n'
            f'    printf "%s %s\\n" "$$" "$c" > "{read_pids}"\n'
            '    wait "$c"; exit 0 ;;\n'
            '  "terminal close") exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac'
        )
        env, task_dir, origin = self._local_wait_watchdog_fixture(
            headless_summary={"status": "SUCCESS", "exit_code": 0, "ok": True},
            with_runner=False,
            orca_body=orca_body,
        )
        t0 = time.monotonic()
        proc = subprocess.run(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--terminal", "term-t1", "--task", "t1",
                "--task-dir", str(task_dir), "--poll", "1", "--timeout", "1",
            ],
            cwd=str(self.tmp_root), env=self._isolated_env(env),
            capture_output=True, text=True, timeout=20,
        )
        elapsed = time.monotonic() - t0
        pids = [int(x) for x in read_pids.read_text(encoding="utf-8").split()] if read_pids.exists() else []
        try:
            self._assert_no_blocked_calls(proc)
            self.assertTrue(read_mark.exists(), "terminal read stub did not run")
            self.assertEqual(proc.returncode, 0, f"rc={proc.returncode} stderr={proc.stderr!r}")
            self.assertIn("headless status=SUCCESS exit=0", proc.stderr)
            self.assertIn("status=done", proc.stdout)
            self.assertNotEqual(self._origin_task_ref(env, origin), "", "SUCCESS:0 must push task branch")
            self.assertLess(elapsed, 6.0, f"delayed terminal read with SUCCESS overran cutoff+grace: {elapsed:.2f}s")
            self.assertEqual([p for p in pids if self._pid_alive(p)], [], "stalled terminal read left child pids")
        finally:
            for p in pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass

        # 2. Headless local wait with long poll (30s > timeout 1s) where SUCCESS:0 appears right after
        #    first poll must wake at cutoff, ship the commit, and exit 0 (not 124).
        self.tearDown()
        self.setUp()
        env2, task_dir2, origin2 = self._local_wait_watchdog_fixture(
            headless_summary=None,
            with_runner=True,
            orca_body='case "$1 $2" in "terminal close") exit 0 ;; *) exit 1 ;; esac',
        )
        real_git = os.path.realpath(str(self.fake_bin / "git"))
        hook_mark = self.tmp_root / "succ-summary-written.mark"
        git_wrap = self.fake_bin / "git"
        git_wrap.unlink()
        git_wrap.write_text(
            "#!/bin/sh\n"
            f'"{real_git}" "$@"; rc=$?\n'
            'case " $* " in *" rev-parse "*)\n'
            f'  if [ ! -e "{hook_mark}" ]; then : > "{hook_mark}"\n'
            f'    printf \'{{"status":"SUCCESS","exit_code":0,"ok":true}}\\n\' > "{task_dir2}/headless-status.json"\n'
            '  fi ;;\n'
            'esac\nexit $rc\n',
            encoding="utf-8",
        )
        git_wrap.chmod(0o755)
        t0 = time.monotonic()
        proc2 = subprocess.run(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--terminal", "term-t1", "--task", "t1",
                "--task-dir", str(task_dir2), "--poll", "30", "--timeout", "1",
            ],
            cwd=str(self.tmp_root), env=self._isolated_env(env2),
            capture_output=True, text=True, timeout=20,
        )
        elapsed2 = time.monotonic() - t0
        self._assert_no_blocked_calls(proc2)
        self.assertTrue(hook_mark.exists(), "git rev-parse hook did not run")
        self.assertEqual(proc2.returncode, 0, f"rc={proc2.returncode} stderr={proc2.stderr!r}")
        self.assertIn("headless status=SUCCESS exit=0", proc2.stderr)
        self.assertIn("status=done", proc2.stdout)
        self.assertNotEqual(self._origin_task_ref(env2, origin2), "", "SUCCESS:0 at cutoff must push task branch")
        self.assertLess(elapsed2, 6.0, f"poll sleep overran cutoff: {elapsed2:.2f}s")

    def test_agy_wait_sigkill_process_group_kills_hung_orca_grandchild(self):
        """Negative sample: SIGKILL to wait's process group must also kill a hung orca grandchild."""
        import signal
        import time

        pids_file = self.tmp_root / "sigkill-orca-pids.txt"
        orca_body = (
            'case "$1 $2" in\n'
            '  "terminal read")\n'
            '    sleep 300 & c=$!\n'
            f'    printf "%s %s\\n" "$$" "$c" > "{pids_file}.tmp" && mv "{pids_file}.tmp" "{pids_file}"\n'
            '    wait "$c"; exit 0 ;;\n'
            '  "terminal close") exit 0 ;;\n'
            '  *) exit 1 ;;\n'
            'esac'
        )
        env, task_dir, _origin = self._local_wait_watchdog_fixture(
            headless_summary=None, with_runner=False, orca_body=orca_body,
        )
        proc = subprocess.Popen(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--terminal", "term-t1", "--task", "t1",
                "--task-dir", str(task_dir), "--poll", "1", "--timeout", "30",
            ],
            cwd=str(self.tmp_root), env=self._isolated_env(env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        pids = []
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if pids_file.exists():
                    parts = pids_file.read_text(encoding="utf-8").split()
                    if len(parts) == 2 and all(x.isdigit() for x in parts):
                        pids = [int(x) for x in parts]
                        break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertEqual(len(pids), 2, "hung orca grandchild did not start")
            self.assertTrue(all(self._pid_alive(p) for p in pids), f"expected orca pids alive: {pids}")
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
            wait_dead = time.monotonic() + 2.0
            while time.monotonic() < wait_dead and any(self._pid_alive(p) for p in pids):
                time.sleep(0.05)
            self.assertEqual(
                [p for p in pids if self._pid_alive(p)],
                [],
                "SIGKILL to wait process group left hung orca grandchild alive",
            )
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            for p in pids:
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_agy_cloud_and_local_preamble_sha40_base_uses_commit_checkout(self):
        prompt_file, common_env = self._agy_dry_run_setup()
        sha_upper = "9CDAC760123456789ABCDEF0123456789ABCDEF0"
        sha_lower = sha_upper.lower()

        def dry_run_with_base(where, base_arg):
            return self._run(
                [
                    self.bash_bin,
                    str(AGY_DISPATCH),
                    "--repo", "owner/name",
                    "--task", "t-sha-base",
                    "--prompt-file", str(prompt_file),
                    "--model", "m1",
                    "--base", base_arg,
                    "--dry-run",
                    "--where", where,
                ],
                extra_env=common_env,
            )

        proc_cloud = dry_run_with_base("cloud", sha_upper)
        self._assert_no_blocked_calls(proc_cloud)
        self.assertEqual(proc_cloud.returncode, 0, proc_cloud.stderr)
        cloud_prompt = json.loads(proc_cloud.stdout)["prompt"]["text"]
        self.assertIn(f"从基线提交 {sha_lower} 建分支 workro/t-sha-base", cloud_prompt)
        self.assertIn(f"git fetch --no-tags --depth=1 origin {sha_lower}", cloud_prompt)
        self.assertIn(f"git checkout -b workro/t-sha-base {sha_lower}", cloud_prompt)
        self.assertIn("严禁从 origin/main 或其他更新提交开工", cloud_prompt)
        self.assertNotIn(f"origin/{sha_lower}", cloud_prompt)
        self.assertNotIn(f"origin/{sha_upper}", cloud_prompt)

        proc_local = dry_run_with_base("local", sha_lower)
        self._assert_no_blocked_calls(proc_local)
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        local_prompt = json.loads(proc_local.stdout)["prompt"]["text"]
        self.assertIn(f"从基线提交 {sha_lower} 建", local_prompt)
        self.assertNotIn(f"origin/{sha_lower}", local_prompt)

        # Branch-name base keeps origin/<branch> wording unchanged.
        proc_branch = dry_run_with_base("cloud", "release/v1")
        self._assert_no_blocked_calls(proc_branch)
        self.assertEqual(proc_branch.returncode, 0, proc_branch.stderr)
        branch_prompt = json.loads(proc_branch.stdout)["prompt"]["text"]
        self.assertIn("从 origin/release/v1 建分支 workro/t-sha-base", branch_prompt)

    def test_d_composed_prompt_tail_by_where(self):
        proc_cloud = self._agy_dry_run("cloud")
        self._assert_no_blocked_calls(proc_cloud)
        self.assertEqual(proc_cloud.returncode, 0, proc_cloud.stderr)
        self.assertEqual(
            json.loads(proc_cloud.stdout)["prompt"]["text"],
            _expected_full_prompt("cloud"),
        )

        proc_local = self._agy_dry_run("local")
        self._assert_no_blocked_calls(proc_local)
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        self.assertEqual(
            json.loads(proc_local.stdout)["prompt"]["text"],
            _expected_full_prompt("local"),
        )

    def test_d_delivery_platform_wording_consistent_across_preambles_and_tail(self):
        proc_cloud = self._agy_dry_run("cloud")
        self._assert_no_blocked_calls(proc_cloud)
        self.assertEqual(proc_cloud.returncode, 0, proc_cloud.stderr)
        cloud_prompt = json.loads(proc_cloud.stdout)["prompt"]["text"]

        proc_local = self._agy_dry_run("local")
        self._assert_no_blocked_calls(proc_local)
        self.assertEqual(proc_local.returncode, 0, proc_local.stderr)
        local_prompt = json.loads(proc_local.stdout)["prompt"]["text"]

        for plan in (json.loads(proc_cloud.stdout), json.loads(proc_local.stdout)):
            self.assertEqual(plan["branch"], "workro/t1")
            self.assertIn("workro/t1", plan["prompt"]["text"])
            self.assertNotIn("agy/t1", plan["prompt"]["text"])

        cloud_pre, cloud_body = cloud_prompt.split("\n\n---\n\n", 1)
        local_pre, local_body = local_prompt.split("\n\n---\n\n", 1)
        tail_full = TAIL_FILE.read_text(encoding="utf-8")

        # Both preambles carry the exact same delivery-platform bullet line.
        cloud_bullet = _extract_delivery_platform_line(cloud_pre)
        local_bullet = _extract_delivery_platform_line(local_pre)
        self.assertEqual(cloud_bullet, local_bullet)

        # Cloud preamble, local preamble, and shared prompt tail all state the platform identically.
        clauses = {
            "cloud_preamble": _extract_delivery_platform_clause(cloud_pre),
            "local_preamble": _extract_delivery_platform_clause(local_pre),
            "prompt_tail": _extract_delivery_platform_clause(tail_full),
            "cloud_tail": _extract_delivery_platform_clause(cloud_body),
            "local_tail": _extract_delivery_platform_clause(local_body),
        }
        for label, clause in clauses.items():
            self.assertEqual(clause, EXPECTED_DELIVERY_PLATFORM, f"{label} mismatch: {clause!r}")

        # None of the old contradictory or single-platform phrasings remain.
        for label, blob in (
            ("cloud_prompt", cloud_prompt),
            ("local_prompt", local_prompt),
            ("prompt_tail", tail_full),
        ):
            for stale in _OLD_DELIVERY_PLATFORM_PHRASES:
                self.assertNotIn(stale, blob, f"stale wording in {label}: {stale!r}")

    def test_d_delivery_platform_wording_negative_detects_drift(self):
        # Verify each of the three wording sites is caught if reverted to its pre-fix text.
        cases = (
            ("cloud", "preamble", "交付在 macOS（自带 bash 3.2、BSD 工具、python 3.9）上运行，你的环境是 Linux，Linux 上通过不算合格"),
            ("local", "preamble", "交付在 macOS（自带 bash 3.2、BSD 工具、python 3.9）与 Linux 上都要能运行"),
            ("cloud", "tail", "交付机器是 macOS（自带 bash 3.2、BSD 工具、python 3.9），云端自测通过不代表合格"),
        )
        real_tmp = Path(os.path.realpath(self._td.name))
        for idx, (where, site, reverted_clause) in enumerate(cases):
            scripts_root = real_tmp / f"drift-{idx}" / "scripts"
            shutil.copytree(VENDOR_ROOT / "scripts", scripts_root)
            dispatch_copy = scripts_root / "cloud" / "agy-dispatch.sh"
            tail_copy = scripts_root / "cloud" / "prompt-tail.md"
            if site == "tail":
                text = tail_copy.read_text(encoding="utf-8")
                self.assertIn(EXPECTED_DELIVERY_PLATFORM, text)
                tail_copy.write_text(
                    text.replace(EXPECTED_DELIVERY_PLATFORM, reverted_clause, 1),
                    encoding="utf-8",
                )
            else:
                text = dispatch_copy.read_text(encoding="utf-8")
                marker = "PREAMBLE_LOCAL" if where == "local" else "PREAMBLE <<"
                pos = text.index(marker)
                target_pos = text.index(EXPECTED_DELIVERY_PLATFORM, pos)
                reverted = (
                    text[:target_pos]
                    + reverted_clause
                    + text[target_pos + len(EXPECTED_DELIVERY_PLATFORM) :]
                )
                dispatch_copy.write_text(reverted, encoding="utf-8")

            proc = self._agy_dry_run(where, dispatch_script=dispatch_copy)
            self._assert_no_blocked_calls(proc)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            pre, body = json.loads(proc.stdout)["prompt"]["text"].split("\n\n---\n\n", 1)
            extracted = _extract_delivery_platform_clause(body if site == "tail" else pre)
            self.assertNotEqual(extracted, EXPECTED_DELIVERY_PLATFORM)
            self.assertEqual(extracted, reverted_clause)

    def test_d_local_mode_tail_anchor_and_validation(self):
        dispatch_copy, tail_copy = self._copy_vendor_scripts_tree()
        vendor_tail = TAIL_FILE.read_text(encoding="utf-8")
        push_only = vendor_tail[: vendor_tail.find(GENERIC_MARK)].strip()

        tail_copy.write_text(push_only + "\n", encoding="utf-8")
        proc_missing = self._agy_dry_run("local", dispatch_script=dispatch_copy)
        self._assert_no_blocked_calls(proc_missing)
        self.assertEqual(proc_missing.returncode, 64, proc_missing.stderr)
        self.assertIn(GENERIC_MARK, proc_missing.stderr)
        self.assertIn("本机模式无法截取", proc_missing.stderr)
        self.assertEqual(proc_missing.stdout.strip(), "")

        tail_copy.write_text(GENERIC_MARK + "\n", encoding="utf-8")
        proc_empty = self._agy_dry_run("local", dispatch_script=dispatch_copy)
        self._assert_no_blocked_calls(proc_empty)
        self.assertEqual(proc_empty.returncode, 64, proc_empty.stderr)
        self.assertIn("之后没有内容", proc_empty.stderr)
        self.assertEqual(proc_empty.stdout.strip(), "")

        bad_tail = "推送段\u0001\n" + vendor_tail
        tail_copy.write_text(bad_tail, encoding="utf-8")
        proc_ctrl = self._agy_dry_run("local", dispatch_script=dispatch_copy)
        self._assert_no_blocked_calls(proc_ctrl)
        self.assertEqual(proc_ctrl.returncode, 64, proc_ctrl.stderr)
        self.assertIn("控制字符", proc_ctrl.stderr)

    def test_d_manifest_matches_vendored_files_bijection(self):
        self.assertTrue(MANIFEST_PATH.is_file(), "vendor/legacy/MANIFEST.md must exist")
        self.assertTrue(MANIFEST_DIR.is_dir(), "vendor/legacy/manifest.d must exist")
        _assert_vendor_manifest_valid(REPO_ROOT)

    def _copy_vendor_tree_for_manifest_test(self, name):
        tmp_repo = self.tmp_root / f"manifest-case-{name}"
        tmp_vendor = tmp_repo / "vendor" / "legacy"
        shutil.copytree(VENDOR_ROOT, tmp_vendor, symlinks=True)
        for path in DEPLOY_SOURCES:
            (tmp_repo / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / path, tmp_repo / path)
        _assert_vendor_manifest_valid(tmp_repo)
        return tmp_repo, tmp_vendor

    def test_d_manifest_deploy_source_mapping(self):
        repo, vendor = self._copy_vendor_tree_for_manifest_test("deploy-mapping")
        shard = vendor / "manifest.d/scripts__lib__deploy-gate.py.md"
        shard.write_text(shard.read_text(encoding="utf-8").replace("deploy-gate.py", "wrong.py"), encoding="utf-8")
        self.assertIn("invalid_deploy_source", [code for code, _ in _collect_manifest_errors(repo)])
        (repo / "scripts/deploy-main.sh").unlink()
        self.assertIn("extra_shard", [code for code, _ in _collect_manifest_errors(repo)])

    def test_d_manifest_negative_missing_shard(self):
        tmp_repo, tmp_vendor = self._copy_vendor_tree_for_manifest_test("missing-shard")
        (tmp_vendor / "manifest.d" / "scripts__vm__lease.sh.md").unlink()
        errors = _collect_manifest_errors(tmp_repo)
        self.assertEqual([code for code, _ in errors], ["missing_shard"], errors)
        with self.assertRaises(AssertionError) as ctx:
            _assert_vendor_manifest_valid(tmp_repo)
        self.assertIn("missing_shard", str(ctx.exception))

    def test_d_manifest_negative_extra_shard_for_nonexistent_file(self):
        tmp_repo, tmp_vendor = self._copy_vendor_tree_for_manifest_test("extra-shard")
        (tmp_vendor / "manifest.d" / "scripts__vm__does-not-exist.sh.md").write_text(
            "# `vendor/legacy/scripts/vm/does-not-exist.sh`\n"
            "- 来源路径：`scripts/vm/does-not-exist.sh`\n"
            "- 来源提交：`20d0b3614d803a08c4439eebb516e8ae8371b4e7`\n",
            encoding="utf-8",
        )
        errors = _collect_manifest_errors(tmp_repo)
        self.assertEqual([code for code, _ in errors], ["extra_shard"], errors)
        with self.assertRaises(AssertionError) as ctx:
            _assert_vendor_manifest_valid(tmp_repo)
        self.assertIn("extra_shard", str(ctx.exception))

    def test_d_manifest_negative_duplicate_path_across_shards(self):
        tmp_repo, tmp_vendor = self._copy_vendor_tree_for_manifest_test("duplicate-path")
        src_shard = tmp_vendor / "manifest.d" / "scripts__vm__lease.sh.md"
        dup_shard = tmp_vendor / "manifest.d" / "scripts__vm__lease-dup.sh.md"
        dup_shard.write_text(src_shard.read_text(encoding="utf-8"), encoding="utf-8")
        errors = _collect_manifest_errors(tmp_repo)
        codes = [code for code, _ in errors]
        self.assertIn("duplicate_path", codes, errors)
        with self.assertRaises(AssertionError) as ctx:
            _assert_vendor_manifest_valid(tmp_repo)
        self.assertIn("duplicate_path", str(ctx.exception))

    def test_d_manifest_negative_misnamed_shard(self):
        tmp_repo, tmp_vendor = self._copy_vendor_tree_for_manifest_test("misnamed-shard")
        src_shard = tmp_vendor / "manifest.d" / "scripts__vm__lease.sh.md"
        src_shard.rename(tmp_vendor / "manifest.d" / "wrong-name.md")
        errors = _collect_manifest_errors(tmp_repo)
        self.assertEqual([code for code, _ in errors], ["misnamed_shard"], errors)
        with self.assertRaises(AssertionError) as ctx:
            _assert_vendor_manifest_valid(tmp_repo)
        self.assertIn("misnamed_shard", str(ctx.exception))

    def test_d_manifest_negative_missing_provenance(self):
        # 1. Vendored shard stripped of its 40-hex source commit (no 本仓新增 marker).
        tmp_repo, tmp_vendor = self._copy_vendor_tree_for_manifest_test("missing-commit")
        shard = tmp_vendor / "manifest.d" / "scripts__vm__lease.sh.md"
        stripped = "\n".join(
            line for line in shard.read_text(encoding="utf-8").splitlines() if "来源提交" not in line
        ) + "\n"
        shard.write_text(stripped, encoding="utf-8")
        errors = _collect_manifest_errors(tmp_repo)
        self.assertEqual([code for code, _ in errors], ["missing_provenance"], errors)
        with self.assertRaises(AssertionError) as ctx:
            _assert_vendor_manifest_valid(tmp_repo)
        self.assertIn("missing_provenance", str(ctx.exception))

        # 2. Short (39-hex) source commit is also rejected.
        tmp_repo_short, tmp_vendor_short = self._copy_vendor_tree_for_manifest_test("short-commit")
        shard_short = tmp_vendor_short / "manifest.d" / "scripts__vm__lease.sh.md"
        shard_short.write_text(
            shard_short.read_text(encoding="utf-8").replace(
                "20d0b3614d803a08c4439eebb516e8ae8371b4e7",
                "20d0b3614d803a08c4439eebb516e8ae8371b4e",
            ),
            encoding="utf-8",
        )
        errors_short = _collect_manifest_errors(tmp_repo_short)
        self.assertEqual([code for code, _ in errors_short], ["missing_provenance"], errors_short)

        # 3. Repo-originated shard stripped of 本仓新增 marker (and without 40-hex commit).
        tmp_repo_orig, tmp_vendor_orig = self._copy_vendor_tree_for_manifest_test("missing-marker")
        shard_orig = tmp_vendor_orig / "manifest.d" / "scripts__vm__suite-entry.sh.md"
        shard_orig.write_text(
            shard_orig.read_text(encoding="utf-8").replace("本仓新增", "本地脚本"),
            encoding="utf-8",
        )
        errors_orig = _collect_manifest_errors(tmp_repo_orig)
        self.assertEqual([code for code, _ in errors_orig], ["missing_provenance"], errors_orig)

    def test_d_manifest_negative_multiple_paths_and_symlinks(self):
        # 1. Shard declaring two vendored paths violates single-path-per-shard.
        tmp_repo, tmp_vendor = self._copy_vendor_tree_for_manifest_test("two-paths")
        shard = tmp_vendor / "manifest.d" / "scripts__vm__lease.sh.md"
        shard.write_text(
            shard.read_text(encoding="utf-8") + "\n# `vendor/legacy/scripts/vm/instabox-api.sh`\n",
            encoding="utf-8",
        )
        errors = _collect_manifest_errors(tmp_repo)
        self.assertIn("invalid_path_count", [code for code, _ in errors], errors)
        with self.assertRaises(AssertionError):
            _assert_vendor_manifest_valid(tmp_repo)

        # 2. Symlink inside vendor/legacy is rejected.
        tmp_repo_sym, tmp_vendor_sym = self._copy_vendor_tree_for_manifest_test("symlink")
        (tmp_vendor_sym / "scripts" / "vm" / "sym.sh").symlink_to(tmp_vendor_sym / "scripts" / "vm" / "lease.sh")
        errors_sym = _collect_manifest_errors(tmp_repo_sym)
        self.assertEqual([code for code, _ in errors_sym], ["symlink"], errors_sym)
        with self.assertRaises(AssertionError):
            _assert_vendor_manifest_valid(tmp_repo_sym)

    def test_b_cursor_dispatch_usage_and_no_args_isolated(self):
        proc_help = self._run([self.bash_bin, str(CURSOR_DISPATCH), "--help"])
        self._assert_no_blocked_calls(proc_help)
        self.assertEqual(proc_help.returncode, 64, proc_help.stderr)
        self.assertIn("cursor-dispatch.sh", proc_help.stderr)
        self.assertIn("用法", proc_help.stderr)

        proc_empty = self._run([self.bash_bin, str(CURSOR_DISPATCH)])
        self._assert_no_blocked_calls(proc_empty)
        self.assertEqual(proc_empty.returncode, 64, proc_empty.stderr)
        self.assertIn("--repo", proc_empty.stderr)

    def _cursor_setup(self, task_body=_SAMPLE_TASK_BODY):
        policy_file = self.tmp_root / "cursor-policy.json"
        lane_file = self.tmp_root / "cursor-lane.md"
        prompt_file = self.tmp_root / "cursor-task.md"
        policy_file.write_text('{"owner/name": {"local_only": false}}\n', encoding="utf-8")
        lane_file.write_text("|owner/name|\n", encoding="utf-8")
        prompt_file.write_text(task_body + "\n", encoding="utf-8")
        return prompt_file, {
            "WORKRO_REPO_POLICY": str(policy_file),
            "WORKRO_CLOUD_LANE_FILE": str(lane_file),
        }

    def test_e_cursor_dispatch_egress_policy_unset_fails_closed(self):
        prompt_file = self.tmp_root / "cursor-egress-task.md"
        prompt_file.write_text(_SAMPLE_TASK_BODY + "\n", encoding="utf-8")
        proc = self._run(
            self._cursor_dispatch_cmd(prompt_file, extra_args=("--dry-run",))
        )
        self._assert_no_blocked_calls(proc)
        self.assertEqual(proc.returncode, 66, proc.stderr)
        self.assertIn("policy_unavailable", proc.stderr)

    def test_e_cursor_dispatch_key_file_unset_fails_closed(self):
        prompt_file, base_env = self._cursor_setup()
        for extra_args in ([], ["--dry-run"]):
            proc = self._run(
                self._cursor_dispatch_cmd(prompt_file, extra_args=extra_args),
                extra_env=base_env,
            )
            self._assert_no_blocked_calls(proc)
            self.assertEqual(proc.returncode, 2, f"args={extra_args} stderr={proc.stderr!r}")
            self.assertIn("WORKRO_CURSOR_API_KEY_FILE", proc.stderr)

    def test_e_cursor_dispatch_dry_run_synthetic_key_and_leak_guard(self):
        synthetic_key = "synth-cursor-key-0001-not-real"
        synthetic_b64 = base64.b64encode((synthetic_key + ":").encode("utf-8")).decode("ascii")
        key_file = self.tmp_root / "fake-cursor-key"
        key_file.write_text(synthetic_key + "\n", encoding="utf-8")
        key_file.chmod(0o600)

        prompt_file, base_env = self._cursor_setup()
        env_with_key = dict(base_env, WORKRO_CURSOR_API_KEY_FILE=str(key_file))
        proc = self._run(
            self._cursor_dispatch_cmd(prompt_file, extra_args=("--dry-run",)),
            extra_env=env_with_key,
        )
        self._assert_no_blocked_calls(proc)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(synthetic_key, proc.stdout)
        self.assertNotIn(synthetic_key, proc.stderr)
        self.assertNotIn(synthetic_b64, proc.stdout)
        self.assertNotIn(synthetic_b64, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body["model"], "composer-1")
        self.assertEqual(body["source"]["repository"], "https://github.com/owner/name")
        self.assertEqual(body["target"]["branchName"], "workro/t1")
        self.assertIn("refs/heads/workro/t1", body["prompt"]["text"])
        self.assertNotIn("cursor/t1", body["prompt"]["text"])
        self.assertIn(TAIL_FILE.read_text(encoding="utf-8"), body["prompt"]["text"])

        # Negative control: synthetic key embedded in prompt must be rejected (rc 65) without leaking.
        leaked_prompt = self.tmp_root / "cursor-leaked-task.md"
        leaked_prompt.write_text(_SAMPLE_TASK_BODY + "\n" + synthetic_key + "\n", encoding="utf-8")
        proc_leak = self._run(
            self._cursor_dispatch_cmd(leaked_prompt, extra_args=("--dry-run",)),
            extra_env=env_with_key,
        )
        self._assert_no_blocked_calls(proc_leak)
        self.assertEqual(proc_leak.returncode, 65, proc_leak.stderr)
        self.assertNotIn(synthetic_key, proc_leak.stdout)
        self.assertNotIn(synthetic_key, proc_leak.stderr)
        self.assertNotIn(synthetic_b64, proc_leak.stdout)
        self.assertNotIn(synthetic_b64, proc_leak.stderr)

        # Negative control: symlink key file must fail closed (rc 2) on non-dry-run.
        key_link = self.tmp_root / "fake-cursor-key-link"
        key_link.symlink_to(key_file)
        proc_link = self._run(
            self._cursor_dispatch_cmd(prompt_file),
            extra_env=dict(base_env, WORKRO_CURSOR_API_KEY_FILE=str(key_link)),
        )
        self._assert_no_blocked_calls(proc_link)
        self.assertEqual(proc_link.returncode, 2, proc_link.stderr)
        self.assertNotIn(synthetic_key, proc_link.stdout)
        self.assertNotIn(synthetic_key, proc_link.stderr)

    def test_f4_cursor_dispatch_key_file_requires_user_owned_0600_regular_file(self):
        synthetic_key = "synth-cursor-key-0600-not-real"
        prompt_file, base_env = self._cursor_setup()

        # Non-0600 regular files (0644, 0640, 0700) must fail closed in both live and dry-run modes.
        for bad_mode in (0o644, 0o640, 0o700):
            bad_key = self.tmp_root / f"fake-cursor-key-{oct(bad_mode)}"
            bad_key.write_text(synthetic_key + "\n", encoding="utf-8")
            bad_key.chmod(bad_mode)
            for extra_args in ([], ["--dry-run"]):
                proc = self._run(
                    self._cursor_dispatch_cmd(prompt_file, extra_args=extra_args),
                    extra_env=dict(base_env, WORKRO_CURSOR_API_KEY_FILE=str(bad_key)),
                )
                self._assert_no_blocked_calls(proc)
                self.assertEqual(proc.returncode, 2, f"mode={oct(bad_mode)} args={extra_args} stderr={proc.stderr!r}")
                self.assertIn("0600", proc.stderr)
                self.assertNotIn(synthetic_key, proc.stdout)
                self.assertNotIn(synthetic_key, proc.stderr)
                self.assertNotIn(str(bad_key), proc.stderr)

        # Directory (non-regular file) must fail closed in both live and dry-run modes.
        dir_key = self.tmp_root / "fake-cursor-key-dir"
        dir_key.mkdir(mode=0o700)
        for extra_args in ([], ["--dry-run"]):
            proc_dir = self._run(
                self._cursor_dispatch_cmd(prompt_file, extra_args=extra_args),
                extra_env=dict(base_env, WORKRO_CURSOR_API_KEY_FILE=str(dir_key)),
            )
            self._assert_no_blocked_calls(proc_dir)
            self.assertEqual(proc_dir.returncode, 2, f"dir args={extra_args} stderr={proc_dir.stderr!r}")
            self.assertIn("0600", proc_dir.stderr)

        # Symlink pointing to a valid 0600 key must also fail closed on dry-run.
        good_key = self.tmp_root / "fake-cursor-key-0600"
        good_key.write_text(synthetic_key + "\n", encoding="utf-8")
        good_key.chmod(0o600)
        sym_key = self.tmp_root / "fake-cursor-key-sym"
        sym_key.symlink_to(good_key)
        proc_sym_dry = self._run(
            self._cursor_dispatch_cmd(prompt_file, extra_args=("--dry-run",)),
            extra_env=dict(base_env, WORKRO_CURSOR_API_KEY_FILE=str(sym_key)),
        )
        self._assert_no_blocked_calls(proc_sym_dry)
        self.assertEqual(proc_sym_dry.returncode, 2, proc_sym_dry.stderr)
        self.assertNotIn(synthetic_key, proc_sym_dry.stdout)
        self.assertNotIn(synthetic_key, proc_sym_dry.stderr)

        # Positive control: user-owned 0600 regular file succeeds on dry-run.
        proc_ok = self._run(
            self._cursor_dispatch_cmd(prompt_file, extra_args=("--dry-run",)),
            extra_env=dict(base_env, WORKRO_CURSOR_API_KEY_FILE=str(good_key)),
        )
        self._assert_no_blocked_calls(proc_ok)
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertNotIn(synthetic_key, proc_ok.stdout)
        self.assertNotIn(synthetic_key, proc_ok.stderr)

        # Audit-hook proof: a 0644 key file is refused BEFORE open/os.open (never read),
        # while the valid 0600 key file IS opened (falsifiable positive control for the hook).
        key_0644 = self.tmp_root / "fake-cursor-key-0644-noread"
        key_0644.write_text(synthetic_key + "\n", encoding="utf-8")
        key_0644.chmod(0o644)
        audit_bin = self.tmp_root / "audit-bin"
        audit_bin.mkdir(exist_ok=True)
        for entry in self.fake_bin.iterdir():
            if entry.name == "python3":
                continue
            dst = audit_bin / entry.name
            if not dst.exists():
                os.symlink(entry, dst)
        audit_log = self.tmp_root / "key-open-audit.log"
        watched = {os.path.realpath(str(key_0644)), os.path.realpath(str(good_key))}
        wrapper = audit_bin / "python3"
        wrapper.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            f"WATCH = {sorted(watched)!r}\n"
            f"LOG = {str(audit_log)!r}\n"
            "args = list(sys.argv[1:])\n"
            "if '-c' in args:\n"
            "    idx = args.index('-c')\n"
            "    preamble = (\n"
            "        'import os as _ao, sys as _as\\n'\n"
            "        f'_AW = set({WATCH!r})\\n'\n"
            "        f'_AL = {LOG!r}\\n'\n"
            "        'def _ah(ev, a):\\n'\n"
            "        '    if ev == \"open\" and a and isinstance(a[0], (str, bytes)):\\n'\n"
            "        '        p = _ao.fsdecode(a[0])\\n'\n"
            "        '        rp = _ao.path.realpath(p)\\n'\n"
            "        '        if rp in _AW:\\n'\n"
            "        '            with open(_AL, \"a\", encoding=\"utf-8\") as _f: _f.write(rp + chr(10))\\n'\n"
            "        '_as.addaudithook(_ah)\\n'\n"
            "    )\n"
            "    args[idx + 1] = preamble + args[idx + 1]\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *args])\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)

        def _run_audited(key_path, extra_args):
            if audit_log.exists():
                audit_log.unlink()
            env = {
                "HOME": str(self.fake_home),
                "TMPDIR": str(self.fake_tmpdir),
                "PATH": str(audit_bin),
                "LC_ALL": "C",
                **base_env,
                "WORKRO_CURSOR_API_KEY_FILE": str(key_path),
            }
            return subprocess.run(
                self._cursor_dispatch_cmd(
                    prompt_file, extra_args=extra_args, bash_bin=str(audit_bin / "bash")
                ),
                cwd=str(self.tmp_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )

        for extra_args in ([], ["--dry-run"]):
            proc_noread = _run_audited(key_0644, extra_args)
            self._assert_no_blocked_calls(proc_noread)
            self.assertEqual(proc_noread.returncode, 2, f"args={extra_args} stderr={proc_noread.stderr!r}")
            self.assertIn("0600", proc_noread.stderr)
            self.assertNotIn(synthetic_key, proc_noread.stdout)
            self.assertNotIn(synthetic_key, proc_noread.stderr)
            opened = audit_log.read_text(encoding="utf-8") if audit_log.exists() else ""
            self.assertEqual(opened, "", f"0644 key file must not be opened/read (args={extra_args}), saw: {opened!r}")

        proc_read_ok = _run_audited(good_key, ["--dry-run"])
        self._assert_no_blocked_calls(proc_read_ok)
        self.assertEqual(proc_read_ok.returncode, 0, proc_read_ok.stderr)
        opened_good = audit_log.read_text(encoding="utf-8") if audit_log.exists() else ""
        self.assertIn(os.path.realpath(str(good_key)), opened_good, "audit hook must observe read of valid 0600 key")


class HostForwardEnvTests(unittest.TestCase):
    REMOTE_ENV_NAMES = (
        "REPO_POLICY",
        "CLOUD_LANE_FILE",
        "POLICY_REQUIRED",
        "ATTACHED_REPOS",
        "SSH_REMOTE_PREFIX",
    )

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-host-fwd-")
        self.tmp_root = Path(self._td.name)
        self.fake_home = self.tmp_root / "home"
        self.fake_tmpdir = self.tmp_root / "tmp"
        self.fake_bin = self.tmp_root / "bin"
        self.trap_log = self.tmp_root / "blocked-calls.log"
        self.ssh_calls_log = self.tmp_root / "ssh-calls.log"
        self.ssh_cmd_file = self.tmp_root / "ssh-last-arg.txt"
        self.fake_home.mkdir()
        self.fake_tmpdir.mkdir()
        self.fake_bin.mkdir()

        for tool in SAFE_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, self.fake_bin / tool)

        for blocked in BLOCKED_TOOLS:
            if blocked == "ssh":
                continue
            stub = self.fake_bin / blocked
            stub.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' '{blocked}' >> '{self.trap_log}'\n"
                f"exit {TRAP_EXIT_CODE}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

        fake_ssh = self.fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/sh\n"
            f"printf 'ssh\\n' >> '{self.ssh_calls_log}'\n"
            'last=""\n'
            'for arg in "$@"; do\n'
            '  last="$arg"\n'
            "done\n"
            f"printf '%s' \"$last\" > '{self.ssh_cmd_file}'\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)

        self.bash_bin = str(self.fake_bin / "bash")

    def tearDown(self):
        self._td.cleanup()

    def _run_host_quota(self, extra_env=None):
        env = {
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.fake_tmpdir),
            "PATH": str(self.fake_bin),
            "LC_ALL": "C",
            "WORKRO_VENDOR_ROOT": "/opt/workro/vendor/legacy",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [self.bash_bin, str(AGY_DISPATCH), "quota", "--host", "host-x"],
            cwd=str(self.tmp_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _assert_only_fake_ssh_ran(self, proc):
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr!r}")
        invoked = self.trap_log.read_text(encoding="utf-8") if self.trap_log.exists() else ""
        self.assertEqual(invoked, "", f"blocked tools should not run, saw: {invoked!r}")
        self.assertTrue(self.ssh_calls_log.exists(), "fake ssh was not invoked")
        self.assertEqual(self.ssh_calls_log.read_text(encoding="utf-8").splitlines(), ["ssh"])
        self.assertTrue(self.ssh_cmd_file.exists(), "fake ssh did not record remote command")
        return self.ssh_cmd_file.read_text(encoding="utf-8")

    @staticmethod
    def _sq(value):
        return "'" + value.replace("'", "'\\''") + "'"

    def test_a_forwards_remote_workro_vars_with_quoting(self):
        synthetic = {
            "REPO_POLICY": "/opt/workro/it's policy.json",
            "CLOUD_LANE_FILE": "/opt/workro/cloud's lane.txt",
            "POLICY_REQUIRED": "org-a/repo's one",
            "ATTACHED_REPOS": "org-a/r1 'org-b/r2'",
            "SSH_REMOTE_PREFIX": "ssh://git-host.example/it's path/",
        }
        extra_env = {f"WORKRO_REMOTE_{name}": val for name, val in synthetic.items()}
        proc = self._run_host_quota(extra_env=extra_env)
        rcmd = self._assert_only_fake_ssh_ran(proc)

        for name, val in synthetic.items():
            expected_assign = f"WORKRO_{name}={self._sq(val)} "
            self.assertIn(expected_assign, rcmd)

        # Also verify the final env-prefix line round-trips through bash to exact values.
        last_line = rcmd.splitlines()[-1]
        marker = 'exec bash "$S"'
        self.assertIn(marker, last_line)
        env_prefix = last_line.split(marker, 1)[0]
        probe = subprocess.run(
            [
                self.bash_bin,
                "-c",
                f'{env_prefix}"$1" -I -B -c \'import json, os; '
                'print(json.dumps({k: v for k, v in os.environ.items() if k.startswith("WORKRO_")}))\'',
                "probe",
                sys.executable,
            ],
            cwd=str(self.tmp_root),
            env={
                "HOME": str(self.fake_home),
                "TMPDIR": str(self.fake_tmpdir),
                "PATH": str(self.fake_bin),
                "LC_ALL": "C",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        received = json.loads(probe.stdout)
        self.assertEqual(
            received,
            {f"WORKRO_{name}": val for name, val in synthetic.items()},
        )

    def test_a_forwards_explicit_empty_remote_var(self):
        proc = self._run_host_quota(extra_env={"WORKRO_REMOTE_ATTACHED_REPOS": ""})
        rcmd = self._assert_only_fake_ssh_ran(proc)
        self.assertIn("WORKRO_ATTACHED_REPOS='' ", rcmd)
        for name in self.REMOTE_ENV_NAMES:
            if name != "ATTACHED_REPOS":
                self.assertNotIn(f"WORKRO_{name}=", rcmd)

    def test_b_unset_remote_vars_emit_no_workro_assignment(self):
        proc = self._run_host_quota()
        rcmd = self._assert_only_fake_ssh_ran(proc)
        self.assertNotIn("WORKRO_", rcmd)

    def test_c_unrelated_env_vars_are_never_forwarded(self):
        proc = self._run_host_quota(
            extra_env={
                "WORKRO_SECRET_X": "zzz",
                "GH_TOKEN": "zzz",
                "WORKRO_REPO_POLICY": "/opt/workro/local-only.json",
            }
        )
        rcmd = self._assert_only_fake_ssh_ran(proc)
        self.assertNotIn("WORKRO_SECRET_X", rcmd)
        self.assertNotIn("GH_TOKEN", rcmd)
        self.assertNotIn("zzz", rcmd)
        self.assertNotIn("local-only.json", rcmd)
        self.assertNotIn("WORKRO_", rcmd)

    def test_d_wait_host_forward_uses_non_pty_ssh_never_tt(self):
        real_tmp = Path(os.path.realpath(str(self.tmp_root)))
        args_file = real_tmp / "ssh-argv.txt"
        fake_ssh = self.fake_bin / "ssh"
        fake_ssh.write_text(
            "#!/bin/sh\n"
            f'for a in "$@"; do printf "%s\\n" "$a" >> "{args_file}"; done\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)
        proc = subprocess.run(
            [
                self.bash_bin, str(AGY_DISPATCH), "wait",
                "--host", "host-x", "--terminal", "term-1", "--task", "t1", "--timeout", "60",
            ],
            cwd=str(real_tmp),
            env={
                "HOME": str(self.fake_home),
                "TMPDIR": str(self.fake_tmpdir),
                "PATH": str(self.fake_bin),
                "LC_ALL": "C",
                "WORKRO_VENDOR_ROOT": "/opt/workro/vendor/legacy",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = args_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("-n", argv)
        for pty_flag in ("-t", "-tt", "-ttt"):
            self.assertNotIn(pty_flag, argv)
        self.assertIn("AGY_DISPATCH_VIA_HOST='host-x'", "\n".join(argv))


class VendoredVmAndGrokAssetsSmokeTests(unittest.TestCase):
    """Offline smoke tests for vendored VM provider/breaker/writer-setup and grok-cli + codex shared assets."""

    def test_shell_syntax_and_relative_deps_present(self):
        scripts_dir = VENDOR_ROOT / "scripts"
        shell_scripts = [
            scripts_dir / "vm" / "provider.sh",
            scripts_dir / "vm" / "providers" / "instabox.sh",
            scripts_dir / "vm" / "free-breaker.sh",
            scripts_dir / "vm" / "writer-setup.sh",
            scripts_dir / "codex-utils.sh",
            scripts_dir / "codex-cli" / "stall-watch.sh",
            scripts_dir / "codex-cli" / "schema-strict-check.sh",
            scripts_dir / "grok-cli" / "grok-home.sh",
            scripts_dir / "grok-cli" / "install-sandbox.sh",
            scripts_dir / "grok-cli" / "audit.sh",
            scripts_dir / "grok-cli" / "runner.sh",
        ]
        for script in shell_scripts:
            with self.subTest(script=script.relative_to(VENDOR_ROOT).as_posix()):
                self.assertTrue(script.is_file())
                proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.returncode, 0, proc.stderr)

        # Verify runner.sh relative dependency paths resolve to real regular files under vendor/legacy/scripts/.
        grok_dir = scripts_dir / "grok-cli"
        for rel in (
            "../codex-utils.sh",
            "../codex-cli/stall-watch.sh",
            "../codex-cli/schema-strict-check.sh",
            "grok-home.sh",
            "sandbox.toml.template",
            "review-schema.json",
            "review-schema.jq",
        ):
            resolved = (grok_dir / rel).resolve()
            self.assertTrue(resolved.is_file(), f"missing relative dependency {rel} -> {resolved}")

    def test_vm_provider_free_breaker_and_writer_setup_fail_closed(self):
        vm_dir = VENDOR_ROOT / "scripts" / "vm"
        env = {"PATH": os.environ.get("PATH", os.defpath)}

        # provider.sh --list finds vendored instabox and rejects mutating actions without egress policy.
        p_list = subprocess.run([str(vm_dir / "provider.sh"), "--list"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(p_list.returncode, 0, p_list.stderr)
        self.assertEqual(p_list.stdout.strip().splitlines(), ["instabox"])

        p_deny = subprocess.run([str(vm_dir / "provider.sh"), "instabox", "create", "acct-1"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(p_deny.returncode, 2)

        # free-breaker.sh classifies return codes cleanly.
        fb = subprocess.run(
            ["bash", "-c", f'. "{vm_dir / "free-breaker.sh"}" && free_breaker_classify_create 0 && printf : && free_breaker_classify_create 5'],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(fb.returncode, 0, fb.stderr)
        self.assertEqual(fb.stdout.strip(), "ok:env_fail")

        # writer-setup.sh refuses missing pin without --dry-run and accepts explicit --pi-pin in --dry-run.
        ws_fail = subprocess.run([str(vm_dir / "writer-setup.sh"), "pi"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(ws_fail.returncode, 2)
        ws_ok = subprocess.run(
            [str(vm_dir / "writer-setup.sh"), "pi", "--dry-run", "--pi-pin", "example-pi@1.2.3"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(ws_ok.returncode, 0, ws_ok.stderr)
        self.assertIn("DRY: npm install -g example-pi@1.2.3", ws_ok.stdout)

    def test_grok_cli_and_codex_shared_helpers_fail_closed_and_validate_schemas(self):
        scripts_dir = VENDOR_ROOT / "scripts"
        grok_dir = scripts_dir / "grok-cli"
        codex_dir = scripts_dir / "codex-cli"
        env = {"PATH": os.environ.get("PATH", os.defpath)}

        # codex-utils.sh glob_to_regex escapes ERE metacharacters cleanly.
        cu = subprocess.run(
            ["bash", "-c", f'. "{scripts_dir / "codex-utils.sh"}" && glob_to_regex "src/a+b/*.py"'],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(cu.returncode, 0, cu.stderr)
        self.assertEqual(cu.stdout, r"^src/a\+b/[^/]*\.py$")

        # grok-home.sh fails closed when GROK_AUTH_SOURCE is unset (never silently reads $HOME/.grok/auth.json).
        gh_fail = subprocess.run(
            ["bash", "-c", f'. "{grok_dir / "grok-home.sh"}" && gh_src_auth'],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(gh_fail.returncode, 0)

        # install-sandbox.sh fails closed without WORKRO_GROK_SANDBOX_DEST/TMP, and renders + verifies cleanly in temp dir.
        is_fail = subprocess.run([str(grok_dir / "install-sandbox.sh"), "--check"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(is_fail.returncode, 22)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            dest = root / "sandbox.toml"
            rt = root / "rt"
            bk = root / "bk"
            home = root / "home"
            home.mkdir()
            is_env = {
                **env,
                "HOME": str(home),
                "WORKRO_GROK_SANDBOX_DEST": str(dest),
                "WORKRO_GROK_SANDBOX_TMP": str(rt),
                "WORKRO_GROK_BACKUP_DIR": str(bk),
            }
            is_ok = subprocess.run([str(grok_dir / "install-sandbox.sh")], env=is_env, capture_output=True, text=True, timeout=10)
            self.assertEqual(is_ok.returncode, 0, is_ok.stderr)
            self.assertTrue(dest.is_file())
            is_chk = subprocess.run([str(grok_dir / "install-sandbox.sh"), "--check"], env=is_env, capture_output=True, text=True, timeout=10)
            self.assertEqual(is_chk.returncode, 0, is_chk.stderr)

            # audit.sh fails closed without GROK_AUDIT_MODEL.
            aud_fail = subprocess.run(
                [str(grok_dir / "audit.sh"), "challenge", "--prompt-file", str(dest), "--cwd", str(root)],
                env={**env, "HOME": str(home)}, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(aud_fail.returncode, 22)

        # schema-strict-check.sh and review-schema.jq validate review-schema.json when jq is installed.
        if shutil.which("jq"):
            sc = subprocess.run(
                [str(codex_dir / "schema-strict-check.sh"), str(grok_dir / "review-schema.json")],
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(sc.returncode, 0, sc.stderr)
            valid_review = json.dumps({"verdict": "approve", "summary": "ok", "findings": [], "next_steps": []})
            jq_ok = subprocess.run(
                ["jq", "-e", "-f", str(grok_dir / "review-schema.jq")],
                input=valid_review, env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(jq_ok.returncode, 0, jq_ok.stderr)
            jq_bad = subprocess.run(
                ["jq", "-e", "-f", str(grok_dir / "review-schema.jq")],
                input='{"verdict":"approve","summary":"ok","findings":[],"extra":1}',
                env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertNotEqual(jq_bad.returncode, 0)


class VendoredLegacyDigestTests(unittest.TestCase):
    def test_vendored_legacy_files_match_content_digests(self):
        table_path = Path(__file__).with_name("vendor_digests.json")
        table = json.loads(table_path.read_text(encoding="utf-8"))
        self.assertEqual(table.get("algorithm"), "sha256")
        actual = _vendor_legacy_digests(REPO_ROOT)
        expected = table["files"]
        self.assertEqual(sorted(actual), sorted(expected))
        mismatched = [rel for rel in sorted(actual) if actual[rel] != expected[rel]]
        self.assertEqual(mismatched, [], "vendored bytes changed: " + ", ".join(mismatched))


if __name__ == "__main__":
    unittest.main()
