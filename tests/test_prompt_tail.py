"""Tests for the shared worker prompt tail (vendor/legacy/scripts/cloud/prompt-tail.md)."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = REPO_ROOT / "vendor" / "legacy"
CLOUD_DIR = VENDOR_ROOT / "scripts" / "cloud"
TAIL_FILE = CLOUD_DIR / "prompt-tail.md"
AGY_DISPATCH = CLOUD_DIR / "agy-dispatch.sh"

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

PUSH_PREFLIGHT_LINE = (
    "推送预检：开工第一步就对任务分支执行 git push --dry-run origin HEAD:<任务分支>。"
    "失败的话立即停下，回复「推送预检失败」并贴出原始错误，不要等做完才发现推不上去。"
)
PUSH_AND_FALLBACK_LINE = (
    "点名冒烟通过后推送任务分支，同一轮回修的全部改动合并成一次推送，不要攒到任务结束才推；"
    "推送一律写明目标分支：git push origin HEAD:refs/heads/<你的分支>，推送后贴 git ls-remote origin <你的分支>。"
    "推送失败按交回兜底，回复里直接贴出 git format-patch origin/<base>..HEAD --stdout 的完整内容及 sha256，"
    "超过 60000 字节按提交逐条分开贴。"
)
GENERAL_REQUIREMENTS_PARAGRAPH = (
    "通用要求：只改可写清单里的文件；不加任何任务书没要求的新功能、新子命令、新开关；"
    "事实与任务书不符时停下说明（写 `CLOUD_ASK.md`，其余能做的照做）。"
    "每项配「去掉修复就红」的负样本；既有用例保持通过，不得删改既有断言（确需修改的逐条说明）。"
    "测试不联网、不建真机、HOME 与状态目录与临时目录都指到测试自建的目录、不用 `nohup` 启动被测脚本、"
    "不靠 sleep 碰运气（用测试钩子控制时序）。命令前台跑完再继续，不要放后台等通知。"
    "提交信息用中文，不带任何署名行（提交后用 `git log -1 --format=%B` 自查，出现 `Co-authored-by` 就改掉再提交）。"
    "先交付再打磨：修复与新用例通过一遍即提交，随后在前台跑完全量自测，后续修复可追加提交，勿等全量跑完才首次提交。"
)
MACOS_COMPAT_FACTS = (
    "验收在 macOS（自带 bash 3.2、BSD 工具、python 3.9）上运行，代码在 Linux 上也要能运行："
    "宿主侧脚本不用 `stat -c` 单写（先 `-c` 再退 `-f`）、`readlink -f`、`date -d`、"
    "无后缀 `sed -i`、`grep -P`、`find -printf`、`flock`、`timeout`、`declare -A`、"
    "`${v,,}`、`mapfile`、`{var}>file`；`head -c 0` 在 BSD 上报错；"
    "命令替换里不放 heredoc，也不直接写 case 分支；变量后紧跟中文必须写 `${var}`；"
    "python 一律 python3 -I -B；按有无免密 sudo 分支的测试两条分支都要实跑。"
)
KEPT_SAFETY_UNCERTAIN = "删除或销账类操作在结果不确定时保留记录、返回未确认"
KEPT_SAFETY_EXACT_ID = "按唯一标识全字相等并核对归属来删除资源"
FINAL_TABLE_INSTRUCTION = (
    "最终汇报给一张表：各项的实现位置、测试用例名、「去掉修复后变红」的一行证据；另列被修改的既有断言。"
)

REMOVED_PHRASES = (
    "gh pr update-branch",
    "批量更新分支",
    "一个 PR 一个 PR 来",
    "判定规则以真机采集的原样数据为准",
    "改时间预算时先把每一层扣了什么列成表",
)

FINAL_TABLE_EQUIVALENT_MARKERS = (
    "给一张表",
    "各项的实现位置",
    "去掉修复后变红",
    "被修改的既有断言",
)

_SAMPLE_TASK_BODY = (
    "真实样本：无（测试夹具，不含真实数据）\n"
    "允许写入的文件：`vendor/legacy/scripts/cloud/prompt-tail.md`\n"
    "任务内容"
)


def _extract_preamble(agy_dispatch_text, block_name):
    match = re.search(rf"read -r -d '' {block_name} <<'EOT'\n(.*?)EOT", agy_dispatch_text, re.S)
    if not match:
        raise AssertionError(f"missing {block_name} in agy-dispatch.sh")
    return match.group(1)


def _preamble_has_final_table_instruction(preamble_text):
    return any(marker in preamble_text for marker in FINAL_TABLE_EQUIVALENT_MARKERS)


def _validate_tail_content(tail_text, *, preambles_have_final_table):
    """Return a list of policy violations for a prompt-tail.md candidate."""
    violations = []
    for forbidden in REMOVED_PHRASES:
        if forbidden in tail_text:
            violations.append(f"forbidden phrase present: {forbidden}")

    required_anchors = (
        ("push_preflight", PUSH_PREFLIGHT_LINE),
        ("push_and_fallback", PUSH_AND_FALLBACK_LINE),
        ("general_requirements", GENERAL_REQUIREMENTS_PARAGRAPH),
        ("macos_compat_facts", MACOS_COMPAT_FACTS),
        ("safety_uncertain", KEPT_SAFETY_UNCERTAIN),
        ("safety_exact_id", KEPT_SAFETY_EXACT_ID),
    )
    for label, anchor in required_anchors:
        if anchor not in tail_text:
            violations.append(f"missing required anchor: {label}")

    if preambles_have_final_table:
        if FINAL_TABLE_INSTRUCTION in tail_text:
            violations.append("duplicate final_table instruction present")
    else:
        if FINAL_TABLE_INSTRUCTION not in tail_text:
            violations.append("missing final_table instruction when preambles lack equivalent")

    return violations


class PromptTailContentTests(unittest.TestCase):
    def setUp(self):
        self.tail_text = TAIL_FILE.read_text(encoding="utf-8")
        self.dispatch_text = AGY_DISPATCH.read_text(encoding="utf-8")

    def test_removed_orchestrator_and_incident_history_clauses_absent(self):
        for phrase in REMOVED_PHRASES:
            self.assertNotIn(phrase, self.tail_text)
        # Push block should have only push preflight and push/fallback lines (line 3 gone).
        push_block = self.tail_text.split("\n\n通用要求：", 1)[0]
        self.assertEqual(push_block.splitlines(), [PUSH_PREFLIGHT_LINE, PUSH_AND_FALLBACK_LINE])

    def test_kept_anchors_remain_unchanged(self):
        lines = self.tail_text.splitlines()
        self.assertIn(PUSH_PREFLIGHT_LINE, lines)
        self.assertIn(PUSH_AND_FALLBACK_LINE, lines)
        self.assertIn(GENERAL_REQUIREMENTS_PARAGRAPH, lines)
        self.assertIn(MACOS_COMPAT_FACTS, self.tail_text)
        self.assertIn(KEPT_SAFETY_UNCERTAIN, self.tail_text)
        self.assertIn(KEPT_SAFETY_EXACT_ID, self.tail_text)

        # Last paragraph keeps macOS/BSD facts verbatim, the two universal writer rules,
        # and the final-table instruction (since preambles do not include an equivalent).
        expected_last_line = (
            f"{MACOS_COMPAT_FACTS}"
            f"{KEPT_SAFETY_UNCERTAIN}；{KEPT_SAFETY_EXACT_ID}。"
            f"{FINAL_TABLE_INSTRUCTION}"
        )
        self.assertEqual(lines[-1], expected_last_line)

    def test_final_table_kept_because_preambles_lack_equivalent(self):
        cloud_preamble = _extract_preamble(self.dispatch_text, "PREAMBLE")
        local_preamble = _extract_preamble(self.dispatch_text, "PREAMBLE_LOCAL")

        # Both preambles only specify the done-marker line, not the evidence table.
        self.assertIn("最终汇报最后单独一行输出", cloud_preamble)
        self.assertIn("最终汇报最后单独一行输出", local_preamble)
        self.assertFalse(_preamble_has_final_table_instruction(cloud_preamble))
        self.assertFalse(_preamble_has_final_table_instruction(local_preamble))

        self.assertIn(FINAL_TABLE_INSTRUCTION, self.tail_text)
        self.assertEqual(
            _validate_tail_content(self.tail_text, preambles_have_final_table=False),
            [],
        )

    def test_negative_reverted_or_corrupted_tail_fails_validation(self):
        # 1. Re-introducing line 3 (orchestrator gh pr update-branch) must fail.
        with_line3 = self.tail_text.replace(
            PUSH_AND_FALLBACK_LINE,
            PUSH_AND_FALLBACK_LINE
            + "\n批量更新分支（gh pr update-branch）或变基，要一个 PR 一个 PR 来，前一个 CI 排上队之后再动下一个，不要一次性全推。",
            1,
        )
        self.assertTrue(_validate_tail_content(with_line3, preambles_have_final_table=False))

        # 2. Re-introducing dropped incident-history lessons must fail.
        with_real_device_lesson = self.tail_text.replace(
            KEPT_SAFETY_UNCERTAIN,
            "判定规则以真机采集的原样数据为准；" + KEPT_SAFETY_UNCERTAIN,
            1,
        )
        self.assertTrue(
            _validate_tail_content(with_real_device_lesson, preambles_have_final_table=False)
        )

        with_budget_lesson = self.tail_text.replace(
            f"{KEPT_SAFETY_EXACT_ID}。",
            f"{KEPT_SAFETY_EXACT_ID}；改时间预算时先把每一层扣了什么列成表。",
            1,
        )
        self.assertTrue(
            _validate_tail_content(with_budget_lesson, preambles_have_final_table=False)
        )

        # 3. Dropping any kept anchor or universal writer safety rule must fail.
        for anchor in (
            PUSH_PREFLIGHT_LINE,
            PUSH_AND_FALLBACK_LINE,
            GENERAL_REQUIREMENTS_PARAGRAPH,
            MACOS_COMPAT_FACTS,
            KEPT_SAFETY_UNCERTAIN,
            KEPT_SAFETY_EXACT_ID,
            FINAL_TABLE_INSTRUCTION,
        ):
            dropped = self.tail_text.replace(anchor, "", 1)
            violations = _validate_tail_content(dropped, preambles_have_final_table=False)
            self.assertTrue(violations, f"dropping anchor was not caught: {anchor[:30]!r}")


class PromptTailDispatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="workro-prompt-tail-")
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

    def _run_dry_dispatch(self, where, dispatch_script=AGY_DISPATCH):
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
            json.dumps({"trustedWorkspaces": [os.path.realpath(str(launch_dir))]}),
            encoding="utf-8",
        )

        env = {
            "HOME": str(self.fake_home),
            "TMPDIR": str(self.fake_tmpdir),
            "PATH": str(self.fake_bin),
            "LC_ALL": "C",
            "WORKRO_REPO_POLICY": str(policy_file),
            "WORKRO_CLOUD_LANE_FILE": str(lane_file),
            "WORKRO_CLOUD_STATE_DIR": str(state_dir),
            "WORKRO_AGY_SETTINGS_FILE": str(settings_path),
            "WORKRO_CLOUD_PAUSE_FILE": str(self.tmp_root / "agy-pause"),
        }
        proc = subprocess.run(
            [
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
            ],
            cwd=str(self.tmp_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(proc.returncode, TRAP_EXIT_CODE, proc.stderr)
        invoked = self.trap_log.read_text(encoding="utf-8") if self.trap_log.exists() else ""
        self.assertEqual(invoked, "", f"blocked tools should not run, saw: {invoked!r}")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)["prompt"]["text"]

    def test_dispatched_prompt_cloud_and_local_contain_kept_and_exclude_removed(self):
        cloud_prompt = self._run_dry_dispatch("cloud")
        local_prompt = self._run_dry_dispatch("local")

        for label, blob in (("cloud", cloud_prompt), ("local", local_prompt)):
            for forbidden in REMOVED_PHRASES:
                self.assertNotIn(forbidden, blob, f"{label} prompt still contains {forbidden!r}")
            for required in (
                GENERAL_REQUIREMENTS_PARAGRAPH,
                MACOS_COMPAT_FACTS,
                KEPT_SAFETY_UNCERTAIN,
                KEPT_SAFETY_EXACT_ID,
                FINAL_TABLE_INSTRUCTION,
            ):
                self.assertIn(required, blob, f"{label} prompt missing {required[:30]!r}")

        self.assertIn(PUSH_PREFLIGHT_LINE, cloud_prompt)
        self.assertIn(PUSH_AND_FALLBACK_LINE, cloud_prompt)
        self.assertNotIn(PUSH_PREFLIGHT_LINE, local_prompt)
        self.assertNotIn(PUSH_AND_FALLBACK_LINE, local_prompt)

    def test_negative_reverted_tail_in_dispatch_copy_is_detected(self):
        scripts_copy = self.tmp_root / "reverted-scripts"
        shutil.copytree(VENDOR_ROOT / "scripts", scripts_copy)
        tail_copy = scripts_copy / "cloud" / "prompt-tail.md"
        dispatch_copy = scripts_copy / "cloud" / "agy-dispatch.sh"

        # Restore line 3 and dropped clauses in the copied tail and confirm dispatch emits them
        # so our assertions would fail if the fix were removed.
        reverted = (
            f"{PUSH_PREFLIGHT_LINE}\n"
            f"{PUSH_AND_FALLBACK_LINE}\n"
            "批量更新分支（gh pr update-branch）或变基，要一个 PR 一个 PR 来，前一个 CI 排上队之后再动下一个，不要一次性全推。\n\n"
            f"{GENERAL_REQUIREMENTS_PARAGRAPH}\n\n"
            f"{MACOS_COMPAT_FACTS}"
            "判定规则以真机采集的原样数据为准；"
            f"{KEPT_SAFETY_UNCERTAIN}；{KEPT_SAFETY_EXACT_ID}；"
            "改时间预算时先把每一层扣了什么列成表。"
            f"{FINAL_TABLE_INSTRUCTION}"
        )
        tail_copy.write_text(reverted, encoding="utf-8")

        cloud_prompt = self._run_dry_dispatch("cloud", dispatch_script=dispatch_copy)
        local_prompt = self._run_dry_dispatch("local", dispatch_script=dispatch_copy)
        self.assertIn("gh pr update-branch", cloud_prompt)
        self.assertIn("判定规则以真机采集的原样数据为准", local_prompt)
        self.assertIn("改时间预算时先把每一层扣了什么列成表", local_prompt)
        self.assertTrue(_validate_tail_content(reverted, preambles_have_final_table=False))


if __name__ == "__main__":
    unittest.main()
