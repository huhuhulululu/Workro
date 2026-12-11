import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
API = "https://api.cursor.com"
WAIT_SECONDS = 600
POLL_SECONDS = 10
CLEAN_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"
result = dict(task="cloud-return-relay", agent=None, head=None, tree=None, smokes=[], pr=None)
class Stop(Exception):
    def __init__(self, code, reason):
        self.code, self.reason = code, reason
def run(*args, cwd=None, data=None, env=None, code=20):
    process = subprocess.run(args, cwd=cwd, input=data, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=120)
    if process.returncode:
        raise Stop(code, "命令失败：" + args[0])
    return process.stdout
def git(*args, cwd=None, data=None, env=None):
    return run("git", *args, cwd=cwd, data=data, env=env).decode().strip()
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
def request(url, body=None, auth=False):
    try:
        return request_bytes(url, body, auth)
    except Stop:
        raise
    except Exception:
        raise Stop(21, "API 或补丁下载失败") from None
def request_bytes(url, body=None, auth=False):
    headers = {}
    if auth:
        key_file = os.environ.get("WORKRO_CURSOR_API_KEY_FILE", "").strip()
        if not key_file:
            raise Stop(21, "未设置 WORKRO_CURSOR_API_KEY_FILE")
        key = Path(key_file).read_text().strip()
        if not key:
            raise Stop(21, "Cursor 密钥为空")
        headers["Authorization"] = "Basic " + base64.b64encode((key + ":").encode()).decode()
    payload = None if body is None else json.dumps(body).encode()
    headers["Content-Type"] = "application/json"
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(url, data=payload, headers=headers), timeout=120) as response:
        return response.read()
def remote(ref):
    text = git("ls-remote", "--heads", "origin", ref)
    return text.split()[0] if text else ""
def tree(head, cwd=None):
    return git("rev-parse", head + "^{tree}", cwd=cwd)
def check_tree(work, expected, head):
    git("add", "-A", cwd=work)
    if git("write-tree", cwd=work) != expected or tree("HEAD", work) != expected or git("rev-parse", "HEAD", cwd=work) != head:
        raise Stop(24, "冒烟树或 PR 头与回收树不一致")
def terminate(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        for row in subprocess.check_output(['/bin/ps', '-axo', 'pid=,pgid='], stderr=subprocess.DEVNULL, timeout=1).decode().splitlines():
            pid, pgid = map(int, row.split())
            try:
                if pgid != process.pid and os.getsid(pid) == process.pid:
                    os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
    except (OSError, subprocess.SubprocessError, AttributeError, ValueError):
        result['process_cleanup'] = '进程枚举失败，仅终止已知进程组'
def safe_script(work, path):
    target = work / path
    for entry in [target, *target.parents]:
        if entry == work:
            return target
        if entry.is_symlink() or not entry.resolve().is_relative_to(work.resolve()):
            raise Stop(24, '冒烟路径越界或包含符号链接')
def smoke(command, work, timeout=None):
    try:
        with tempfile.TemporaryFile() as log:
            process = subprocess.Popen(command, cwd=work, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                process.wait(timeout=120) if timeout is None else process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                terminate(process)
                process.wait(timeout=1)
                return 124, "timeout"
            log.seek(0)
            failed = process.returncode or re.search(br"(?im)^.*\b(?:SKIP|FAIL)\b|command not found|: not found|No such file or directory", log.read())
            return process.returncode, "failed" if failed else "passed"
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError:
        return 127, "dependency"
def rewrite(base, head):
    mapping = {}
    for commit in git("rev-list", "--reverse", "--topo-order", base + ".." + head).splitlines():
        raw = run("git", "cat-file", "commit", commit)
        header, message = raw.split(b"\n\n", 1)
        clean = b"\n".join(line for line in message.split(b"\n")
                            if not re.match(br"\s*Co-authored-by\s*:", line, re.I))
        parents = [line[7:].decode() for line in header.splitlines() if line.startswith(b"parent ")]
        new_parents = [mapping.get(parent, parent) for parent in parents]
        if clean == message and parents == new_parents:
            mapping[commit] = commit
            continue
        commit_env = os.environ.copy()
        for role in ("author", "committer"):
            identity = next(line for line in header.splitlines() if line.startswith(role.encode() + b" "))
            name, email, stamp = re.match(br"\w+ (.*) <([^>]+)> (.*)", identity).groups()
            for field, value in zip(("NAME", "EMAIL", "DATE"), (name, email, b"@" + stamp)):
                commit_env["GIT_" + role.upper() + "_" + field] = value.decode()
        command = ["commit-tree", tree(commit)]
        for parent in new_parents:
            command.extend(["-p", parent])
        mapping[commit] = git(*command, data=clean, env=commit_env)
    return mapping.get(head, head)
def execute(options):
    if not re.fullmatch(r"bc-[A-Za-z0-9_-]+", options.agent) or not options.branch.startswith("cursor/"):
        raise Stop(64, "agent 或 branch 不合法")
    git("check-ref-format", "refs/heads/" + options.branch)
    if bool(options.patch_path) != bool(options.sha256) or (options.sha256 and not re.fullmatch(r"[a-fA-F0-9]{64}", options.sha256)):
        raise Stop(64, "补丁路径和 sha256 必须成对提供")
    for path in options.smoke:
        if not path.startswith("tests/") or ".." in Path(path).parts:
            raise Stop(64, "冒烟路径必须在 tests/ 内")
    state_dir_env = os.environ.get("STATE_DIR", "").strip()
    if not state_dir_env:
        raise Stop(64, "未设置 STATE_DIR")
    state_dir = Path(state_dir_env)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / (options.agent + ".json")).open("a+") as state:
        fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state.seek(0)
        saved = json.loads(state.read() or "{}")
        ref = "refs/heads/" + options.branch
        git("fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        base = git("rev-parse", "origin/main")
        smoke_sources = []
        for path in options.smoke:
            try:
                smoke_sources.append(run("git", "show", "origin/main:" + path))
            except Stop:
                raise Stop(23, "main 不存在冒烟：" + path)
        expected_remote = remote(ref)
        if not expected_remote and not saved.get("repush_attempted"):
            if not os.environ.get("WORKRO_CURSOR_API_KEY_FILE", "").strip():
                raise Stop(21, "未设置 WORKRO_CURSOR_API_KEY_FILE")
            saved.update(repush_attempted=True, branch=options.branch)
            state.seek(0)
            state.truncate()
            json.dump(saved, state)
            state.flush()
            os.fsync(state.fileno())
            try:
                request(API + "/v0/agents/" + options.agent + "/followup",
                        {"prompt": {"text": "请只重推一次当前结果到 " + options.branch + "；不要开 PR。"}}, True)
            except Exception:
                pass
            deadline = time.monotonic() + WAIT_SECONDS
            while True:
                expected_remote = remote(ref)
                if expected_remote or time.monotonic() >= deadline:
                    break
                time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
        temporary = tempfile.mkdtemp(prefix="cloud-return-")
        candidate, baseline = Path(temporary) / "candidate", Path(temporary) / "main"
        added = []
        try:
            if expected_remote:
                git("fetch", "--no-tags", "origin", ref)
                head = git("rev-parse", "FETCH_HEAD")
                if head != expected_remote:
                    raise Stop(24, "远端头在回收时变化")
            else:
                if not options.patch_path:
                    raise Stop(21, "重推后无分支，未提供补丁")
                metadata = json.loads(request(API + "/v0/agents/" + options.agent + "/artifacts/download?" +
                                              urllib.parse.urlencode({"path": options.patch_path}), auth=True))
                url = metadata.get("url") or metadata["downloadUrl"]
                if urllib.parse.urlsplit(url).scheme != urllib.parse.urlsplit(API).scheme:
                    raise Stop(21, "补丁下载协议不符")
                patch = request(url)
                if hashlib.sha256(patch).hexdigest() != options.sha256.lower():
                    raise Stop(22, "补丁 sha256 不符")
                head = base
            git("worktree", "add", "--detach", str(candidate), head)
            added.append(candidate)
            if not expected_remote:
                git("switch", "-c", "cloud-return/" + options.agent + "-" + str(os.getpid()), cwd=candidate)
                git("am", "--", cwd=candidate, data=patch)
                head = git("rev-parse", "HEAD", cwd=candidate)
            if git("rev-list", "--count", base + ".." + head) == "0":
                raise Stop(21, "回收分支无新增提交")
            result["tree"] = tree(head)
            head = rewrite(base, head)
            result["head"] = head
            if tree(head) != result["tree"]:
                raise Stop(24, "去署名改变了回收树")
            git("checkout", "--detach", head, cwd=candidate)
            git("worktree", "add", "--detach", str(baseline), base)
            added.append(baseline)
            push = ["push", "--force-with-lease=" + ref + ":" + expected_remote, "origin", head + ":" + ref]
            git(push[0], "--dry-run", *push[1:])
            for index, path in enumerate(options.smoke):
                entry = dict(path=path, results=[])
                result["smokes"].append(entry)
                for mode in ("regular", "clean"):
                    codes = []
                    for work, expected, work_head in ((candidate, result["tree"], head), (baseline, tree(base), base)):
                        safe_script(work, path)
                        script, backup = work / path, Path(temporary) / "original-smoke"
                        original = script.exists() or script.is_symlink()
                        if original:
                            script.rename(backup)
                        script.parent.mkdir(parents=True, exist_ok=True)
                        script.write_bytes(smoke_sources[index])
                        script.chmod(0o755)
                        command = ["bash", str(script)]
                        if mode == "clean":
                            command = ["env", "-i", "HOME=" + str(Path.home()), "PATH=" + CLEAN_PATH] + command
                        try:
                            codes.append(smoke(command, work))
                            if script.read_bytes() != smoke_sources[index]:
                                raise Stop(24, "冒烟脚本在执行中变化")
                        finally:
                            script.unlink(missing_ok=True)
                            if original:
                                backup.rename(script)
                        check_tree(work, expected, work_head)
                    entry["results"].append(dict(environment=mode, candidate=codes[0][0], main=codes[1][0], candidate_status=codes[0][1], main_status=codes[1][1]))
                    if codes[0][1] != "passed":
                        raise Stop(23, "候选冒烟未通过")
            check_tree(candidate, result["tree"], head)
            if options.dry_run:
                return "dry-run 冒烟完成"
            with (state_dir / "publish.lock").open("a") as publication:
                fcntl.flock(publication, fcntl.LOCK_EX)
                opened = json.loads(run("gh", "pr", "list", "--state", "open", "--author", "@me", "--limit", "3", "--json", "number", code=26))
                if len(opened) >= 3:
                    raise Stop(25, "已有三个打开的 PR")
                check_tree(candidate, result["tree"], head)
                run("git", *push, code=26)
                if remote(ref) != head or tree(head) != result["tree"]:
                    raise Stop(24, "推送头与冒烟树不一致")
                output = run("gh", "pr", "create", "--base", "main", "--head", options.branch,
                             "--title", "云端回收：" + options.agent, "--body", "main 冒烟已完成两种环境对照。", code=26).decode().strip()
                result["pr"] = int(output.rstrip("/").split("/")[-1])
                observed = json.loads(run("gh", "pr", "view", str(result["pr"]), "--json", "headRefOid", code=26))
                if observed["headRefOid"] != head:
                    raise Stop(24, "PR 头与冒烟头不一致")
            return "已开 ready PR"
        finally:
            deadline = time.monotonic() + 5
            cleanup = [["git", "worktree", "remove", "--force", str(work)] for work in reversed(added)]
            if not expected_remote:
                cleanup.append(["git", "branch", "-D", "cloud-return/" + options.agent + "-" + str(os.getpid())])
            cleanup.append(["rm", "-rf", temporary])
            for command in cleanup:
                if time.monotonic() >= deadline or smoke(command, None, timeout=max(0.01, deadline - time.monotonic()))[1] != "passed":
                    result['cleanup_residue'] = dict(path=temporary, worktrees=[str(work) for work in added], branch=None if expected_remote else "cloud-return/" + options.agent + "-" + str(os.getpid()))
                    break
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--smoke", action="append", required=True)
    parser.add_argument("--patch-path")
    parser.add_argument("--sha256")
    parser.add_argument("--dry-run", action="store_true")
    code = 0
    try:
        options = parser.parse_args()
        result["agent"] = options.agent
        reason = execute(options)
    except SystemExit:
        code, reason = 64, "参数错误或帮助"
    except Stop as error:
        code, reason = error.code, error.reason
    except Exception:
        code, reason = 21, "状态、依赖、API 或补丁处理失败"
    result.update(stop_reason=reason, exit_code=code)
    print(json.dumps(result, ensure_ascii=False))
    return code
if __name__ == "__main__":
    sys.exit(main())
