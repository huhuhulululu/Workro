"""Shared fake CLI, SSH, and executable-script builders for tests.

Pure Python 3.9 stdlib only. No TestCase subclasses, no test_* functions, and
no imports from tests.test_*, so unittest discovery ignores this module.
"""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import shutil
import sys
from typing import Any, Optional, Sequence, Tuple, Union


PathLike = Union[Path, str]

SSH_EXEC_STUB = '#!/bin/sh\nfor arg do command=$arg; done\nexec /bin/sh -c "$command"\n'
SSH_LOADAVG_STUB = (
    '#!/bin/sh\nfor arg do command=$arg; done\n'
    'if [ "$command" = "cat /proc/loadavg" ]; then printf "0.5 0.5 0.5\\n"; exit 0; fi\n'
    'exec /bin/sh -c "$command"\n'
)


def write_exec(path: PathLike, body: str, *, mode: int = 0o755, mkdir: bool = False) -> Path:
    """Write UTF-8 text to *path*, chmod it to *mode* (default 0o755), and return Path."""
    target = Path(path)
    if mkdir:
        target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    target.chmod(mode)
    return target


def write_sh_script(
    path: PathLike, body: str, *, strict: bool = False, mode: int = 0o755, mkdir: bool = False,
) -> Path:
    """Write a POSIX /bin/sh script with optional `set -eu` and executable permissions."""
    header = "#!/bin/sh\nset -eu\n" if strict else "#!/bin/sh\n"
    suffix = "" if (not body or body.endswith("\n")) else "\n"
    return write_exec(path, header + body + suffix, mode=mode, mkdir=mkdir)


def write_py_script(
    path: PathLike, body: str, *, python: Optional[str] = None, mode: int = 0o755, mkdir: bool = False,
) -> Path:
    """Write an executable Python script using *python* (default sys.executable)."""
    interp = python or sys.executable
    suffix = "" if (not body or body.endswith("\n")) else "\n"
    return write_exec(path, f"#!{interp}\n{body}{suffix}", mode=mode, mkdir=mkdir)


def write_py_wrapper(
    path: PathLike, py_code: str, *, python: Optional[str] = None, mode: int = 0o755,
) -> Path:
    """Write a `.stub_impl` Python file and a `python -I -B` shell wrapper at *path*."""
    target = Path(path)
    impl = target.with_suffix(".stub_impl")
    impl.write_text(py_code, encoding="utf-8")
    impl.chmod(0o644)
    interp = python or sys.executable
    return write_sh_script(target, f'exec "{interp}" -I -B "{impl}" "$@"\n', mode=mode)


def write_fake_ssh(
    path: PathLike,
    *,
    loadavg_line: Optional[str] = "0.5 0.5 0.5",
    load_host: Optional[str] = None,
    dispatch_host: Optional[str] = None,
    log_path: Optional[PathLike] = None,
    exit_code: Optional[int] = None,
    mode: int = 0o755,
    mkdir: bool = False,
) -> Path:
    """Write a parametrized fake `ssh` executable."""
    if exit_code is not None:
        lines = [f"printf 'ssh\\n' >> {shlex.quote(str(log_path))}"] if log_path is not None else []
        lines.append(f"exit {int(exit_code)}")
        return write_sh_script(path, "\n".join(lines), mode=mode, mkdir=mkdir)
    if load_host is not None or dispatch_host is not None:
        probe_out = loadavg_line if loadavg_line is not None else "0.5 0.5 0.5"
        cases = []
        if load_host is not None:
            cases.append(f"  {load_host})\n    [ \"$command\" = \"cat /proc/loadavg\" ] || exit 64\n    printf '{probe_out}\\n' ;;")
        if dispatch_host is not None:
            cases.append(f'  {dispatch_host}) exec /bin/sh -c "$command" ;;')
        body = '[ "$#" -ge 2 ] || exit 64\nfor arg do host=$command; command=$arg; done\ncase "$host" in\n' + "\n".join(cases) + "\n  *) exit 64 ;;\nesac\n"
        return write_sh_script(path, body, mode=mode, mkdir=mkdir)
    if loadavg_line is None:
        return write_exec(path, SSH_EXEC_STUB, mode=mode, mkdir=mkdir)
    if loadavg_line == "0.5 0.5 0.5":
        return write_exec(path, SSH_LOADAVG_STUB, mode=mode, mkdir=mkdir)
    body = f'for arg do command=$arg; done\nif [ "$command" = "cat /proc/loadavg" ]; then printf "{loadavg_line}\\n"; exit 0; fi\nexec /bin/sh -c "$command"\n'
    return write_sh_script(path, body, mode=mode, mkdir=mkdir)


def install_fake_ssh_dir(bin_dir: PathLike, **kwargs: Any) -> Path:
    """Create *bin_dir* if needed and install a fake `ssh` script inside it."""
    directory = Path(bin_dir)
    directory.mkdir(parents=True, exist_ok=True)
    return write_fake_ssh(directory / "ssh", **kwargs)


def write_fake_gh(
    path: PathLike, body: str, *, shell: bool = False, python: Optional[str] = None, mode: int = 0o755, mkdir: bool = False,
) -> Path:
    """Write an executable fake `gh` stub (Python by default, or POSIX sh when *shell=True*)."""
    return write_sh_script(path, body, mode=mode, mkdir=mkdir) if shell else write_py_script(path, body, python=python, mode=mode, mkdir=mkdir)


def write_fake_gh_pr_view(
    path: PathLike,
    *,
    state_file: PathLike,
    log_file: PathLike,
    pr_number: int = 99,
    writer_wt_key: str = "writer_wt",
    cloud_branch_key: Optional[str] = None,
    cloud_tip_key: Optional[str] = None,
    python: Optional[str] = None,
    mode: int = 0o755,
) -> Path:
    """Write a fake `gh` Python CLI handling `pr view` and logging invocations."""
    tip_expr = f'subprocess.check_output(["git", "-C", cfg[{writer_wt_key!r}], "rev-parse", "HEAD"], text=True).strip()'
    if cloud_branch_key and cloud_tip_key:
        tip_expr = f"cfg[{cloud_tip_key!r}] if args[2] == cfg.get({cloud_branch_key!r}) else {tip_expr}"
    body = (
        "import json, subprocess, sys\nfrom pathlib import Path\n"
        f"cfg = json.loads(Path({str(state_file)!r}).read_text(encoding='utf-8'))\nargs = sys.argv[1:]\n"
        f"with Path({str(log_file)!r}).open('a', encoding='utf-8') as fh: fh.write(json.dumps({{'argv': args}}) + '\\n')\n"
        "if args[:2] == ['pr', 'view']:\n"
        "    owner, name = args[args.index('--repo') + 1].split('/')\n"
        f"    tip = {tip_expr}\n"
        f"    print(json.dumps({{'number': {int(pr_number)}, 'url': cfg['pr_url'], 'state': 'OPEN', 'headRefName': args[2], "
        "'headRefOid': tip, 'baseRefName': 'main', 'isCrossRepository': False, "
        "'headRepository': {'name': name}, 'headRepositoryOwner': {'login': owner}}))\n"
        "    raise SystemExit(0)\nprint(cfg['pr_url'])\nraise SystemExit(0)\n"
    )
    return write_py_script(path, body, python=python, mode=mode)


def write_fake_gh_merge(
    path: PathLike,
    *,
    default_commits: Optional[Sequence[dict[str, Any]]] = None,
    support_env_overrides: bool = False,
    python: Optional[str] = None,
    mode: int = 0o755,
) -> Path:
    """Write a fake `gh` Python CLI for ops merge-pr and batch-merge smoke tests."""
    commits_json = json.dumps(list(default_commits) if default_commits is not None else [{"commit": {"message": "feature"}}])
    env_log_block = (
        'if os.environ.get("FAKE_GH_ENV_LOG"):\n'
        '    with open(os.environ["FAKE_GH_ENV_LOG"], "a", encoding="utf-8") as fh: '
        'fh.write(json.dumps({"argv": args, "gh_host": os.environ.get("GH_HOST")}) + "\\n")\n'
    ) if support_env_overrides else ""
    graphql_block = (
        'if args[:2] == ["api", "graphql"]:\n'
        '    resolved = os.environ.get("FAKE_THREADS_RESOLVED", "yes") == "yes"\n'
        '    print(json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"totalCount": 1, "nodes": [{"isResolved": resolved}]}}}}})); sys.exit(0)\n'
    ) if support_env_overrides else (
        'if args[:2] == ["api", "graphql"]:\n'
        '    print(json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"totalCount": 1, "nodes": [{"isResolved": True}]}}}}})); sys.exit(0)\n'
    )
    body = (
        "import json, os, sys\nargs = sys.argv[1:]\n"
        'with open(os.environ["FAKE_GH_CALLS"], "a", encoding="utf-8") as fh: fh.write(json.dumps(args) + "\\n")\n'
        + env_log_block
        + 'if args[:2] == ["pr", "merge"]: sys.exit(0)\n'
        + graphql_block
        + 'if args[:1] == ["api"] and args[1] == "user":\n'
        '    print(os.environ.get("FAKE_USER_JSON", json.dumps({"login": "operator", "type": "User"}))); sys.exit(0)\n'
        'repo = os.environ["WORKRO_OPS_REPO"]\n'
        f'if args[:1] == ["api"] and args[1] == f"repos/{{repo}}/pulls/42/commits": print(os.environ.get("FAKE_PR_COMMITS_JSON", {commits_json!r})); sys.exit(0)\n'
        'if args[:1] == ["api"] and args[1] == f"repos/{repo}/pulls/42":\n'
        '    print(json.dumps({"number": 42, "state": "open", "merged": False, "title": os.environ.get("FAKE_PR_TITLE", "synthetic pr title"), '
        '"body": os.environ.get("FAKE_PR_BODY", "synthetic pr body"), "base": {"ref": "main", "repo": {"full_name": repo}}, '
        '"head": {"sha": os.environ["FAKE_PR_HEAD"]}})); sys.exit(0)\n'
        'if args[:1] == ["api"] and args[1] == f"repos/{repo}/commits/{os.environ[\'FAKE_PR_HEAD\'].lower()}/statuses?per_page=100":\n'
        '    print(os.environ.get("FAKE_STATUSES_JSON", json.dumps([{"context": "88/review", "state": "success", "creator": {"login": "reviewer", "type": "User"}}]))); sys.exit(0)\n'
        'sys.stderr.write("unexpected gh invocation: " + repr(args) + "\\n"); sys.exit(1)\n'
    )
    return write_py_script(path, body, python=python, mode=mode)


def write_fake_claude_dispatch(
    path: PathLike,
    *,
    dispatch_id: str = "sess_synth_01",
    log_file: Optional[PathLike] = None,
    env_log_file: Optional[PathLike] = None,
    spec_out: Optional[PathLike] = None,
    argv_out: Optional[PathLike] = None,
    env_json_out: Optional[PathLike] = None,
    write_session_state: bool = False,
    default_session_status: str = "ended",
    python: Optional[str] = None,
    mode: int = 0o755,
) -> Path:
    """Write a fake `claude-cloud` dispatch script accepting `--spec-file`."""
    lines = ["import json, os, sys", "from pathlib import Path", "argv = sys.argv[1:]"]
    if log_file is not None:
        lines.append(f"with open({str(log_file)!r}, 'a', encoding='utf-8') as fh: fh.write('CALL\\n' + ''.join(f'ARG={{a}}\\n' for a in argv))")
    if argv_out is not None:
        lines.append(f"Path({str(argv_out)!r}).write_text(json.dumps(argv), encoding='utf-8')")
    lines.append("doc = json.load(open(argv[argv.index('--spec-file') + 1], encoding='utf-8'))")
    if spec_out is not None:
        lines.append(f"Path({str(spec_out)!r}).write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8')")
    if env_log_file is not None:
        lines.append(f"Path({str(env_log_file)!r}).write_text(''.join(f'{{k}}=\\n' for k in sorted(os.environ)), encoding='utf-8')")
    if env_json_out is not None:
        lines.append(f"Path({str(env_json_out)!r}).write_text(json.dumps(sorted(os.environ.keys())), encoding='utf-8')")
    if write_session_state:
        lines.extend([
            f"status = os.environ.get('FAKE_SESSION_STATUS', {default_session_status!r})",
            "folder = Path(os.environ['WORKRO_STATE_DIR']) / 'claude_sessions'; folder.mkdir(parents=True, exist_ok=True)",
            f"(folder / '{dispatch_id}.json').write_text(json.dumps({{'dispatch_id': {dispatch_id!r}, 'status': status}}), encoding='utf-8')",
        ])
    lines.append(f"print(json.dumps({{'ok': True, 'lane': 'claude-cloud', 'dispatch_id': {dispatch_id!r}, 'branch': doc['branch_out'], 'url': None}}, separators=(',', ':')))")
    return write_py_script(path, "\n".join(lines) + "\n", python=python, mode=mode)


def write_fake_claude_cli(
    path: PathLike,
    *,
    session_id: Optional[str] = "session-fixture",
    record_path: Optional[PathLike] = None,
    record_user_and_anthropic: bool = False,
    submit_log: Optional[PathLike] = None,
    stderr_text: Optional[str] = None,
    ansi_tail: str = "",
    exit_code: int = 0,
    python: Optional[str] = None,
    mode: int = 0o755,
    mkdir: bool = False,
) -> Path:
    """Write a fake `claude` CLI binary for dispatch-script and key-file tests."""
    lines = ["import json, os, sys"]
    if submit_log is not None:
        lines.append(f"open({str(submit_log)!r}, 'a', encoding='utf-8').write('submit\\n')")
    if record_path is not None:
        rec_expr = "{'cwd': os.getcwd(), 'user': os.environ.get('USER'), 'anthropic': [k for k in os.environ if k.startswith('ANTHROPIC_')]}" if record_user_and_anthropic else "{'cwd': os.getcwd()}"
        lines.append(f"open({str(record_path)!r}, 'w', encoding='utf-8').write(json.dumps({rec_expr}))")
    if stderr_text is not None:
        lines.append(f"sys.stderr.write({stderr_text!r}); sys.stderr.flush()")
    elif session_id is not None:
        lines.append(f"sys.stderr.write('\\x1b[32mhttps://claude.' + 'ai/code/' + {session_id!r} + '\\x1b[0m' + {ansi_tail!r}); sys.stderr.flush()")
    if exit_code or (session_id is None and stderr_text is None and record_path is None and submit_log is None):
        lines.append(f"sys.exit({int(exit_code)})")
    return write_py_script(path, "\n".join(lines) + "\n", python=python, mode=mode, mkdir=mkdir)


def write_fake_cursor_dispatch(
    path: PathLike, *, agent_id: str = "bc_synth_001", prompt_copy: Optional[PathLike] = None, mode: int = 0o755,
) -> Path:
    """Write a fake `cursor` cloud dispatch shell script."""
    if prompt_copy is not None:
        body = (
            f"FAKE_PCOPY={shlex.quote(str(prompt_copy))}\n"
            'TASK=""; PROMPT_FILE=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--task" ] && [ "$#" -ge 2 ]; then TASK="$2"; shift 2\n'
            '  elif [ "$1" = "--prompt-file" ] && [ "$#" -ge 2 ]; then PROMPT_FILE="$2"; shift 2\n'
            "  else shift; fi\ndone\n"
            'if [ -n "$PROMPT_FILE" ] && [ -f "$PROMPT_FILE" ]; then cp "$PROMPT_FILE" "$FAKE_PCOPY"; fi\n'
        )
    else:
        body = 'TASK=""\nwhile [ "$#" -gt 0 ]; do\n  if [ "$1" = "--task" ] && [ "$#" -ge 2 ]; then TASK="$2"; shift 2\n  else shift; fi\ndone\n'
    body += f'printf "agent={agent_id} branch=workro/%s url=https://cursor.example/agents/{agent_id}\\n" "$TASK"\n'
    return write_sh_script(path, body, strict=True, mode=mode)


def make_cursor_dispatch_copy(
    layout: PathLike,
    *,
    port: int,
    repo_key: str,
    synth_key: str,
    fake_git_body: str,
    bind_egress_paths: bool = False,
    repo_root: Optional[Path] = None,
    mode: int = 0o755,
) -> Tuple[Path, Path, Path, Path]:
    """Create a loopback-patched copy of vendor/legacy/scripts/cloud/cursor-dispatch.sh."""
    vendor_root = (repo_root if repo_root is not None else Path(__file__).resolve().parents[1]) / "vendor" / "legacy"
    layout_path = Path(layout)
    cloud, lib, legion, refs_dir = layout_path / "scripts/cloud", layout_path / "scripts/lib", layout_path / "scripts/legion", layout_path / "refs"
    for directory in (cloud, lib, legion, refs_dir):
        directory.mkdir(parents=True, exist_ok=True)
    key_file, policy_file, lane_file = layout_path / "cursor-api-key", layout_path / "policy.json", layout_path / "lane.md"
    key_file.write_text(synth_key + "\n", encoding="utf-8")
    key_file.chmod(0o600)
    policy_file.write_text(json.dumps({repo_key: {"local_only": False}}) + "\n", encoding="utf-8")
    lane_file.write_text(f"|{repo_key}|\n", encoding="utf-8")
    fake_git = write_sh_script(layout_path / "fake-git.sh", fake_git_body, mode=mode)
    text = (vendor_root / "scripts/cloud/cursor-dispatch.sh").read_text(encoding="utf-8")
    replacements = [
        ('C_API_BASE="https://api.cursor.com"', f'C_API_BASE="http://127.0.0.1:{port}"'),
        ('C_API_SCHEME="https"', 'C_API_SCHEME="http"'),
        ('C_API_HOST="api.cursor.com"', 'C_API_HOST="127.0.0.1"'),
        ('C_GIT="git"', f'C_GIT="{fake_git}"'),
        ('REFS_DIR=".claude-state/cloud"', f'REFS_DIR="{refs_dir}"'),
    ]
    if bind_egress_paths:
        replacements.extend([
            ('C_KEY_FILE="${WORKRO_CURSOR_API_KEY_FILE:-}"', f'C_KEY_FILE="{key_file}"'),
            ('C_REPO_POLICY="${WORKRO_REPO_POLICY:-}"', f'C_REPO_POLICY="{policy_file}"'),
            ('C_CLOUD_LANE="${WORKRO_CLOUD_LANE_FILE:-}"', f'C_CLOUD_LANE="{lane_file}"'),
        ])
    for old, new in replacements:
        if old not in text:
            raise AssertionError(f"expected anchor missing in cursor-dispatch.sh: {old}")
        text = text.replace(old, new, 1)
    script = write_exec(cloud / "cursor-dispatch.sh", text, mode=mode)
    for rel, dst in (("scripts/cloud/prompt-tail.md", cloud / "prompt-tail.md"), ("scripts/lib/egress-gate.sh", lib / "egress-gate.sh"), ("scripts/legion/policy.sh", legion / "policy.sh")):
        shutil.copyfile(vendor_root / rel, dst)
    return script, key_file, policy_file, lane_file


def make_stub_orca_template(run_id: str, *, log_calls: bool = True) -> str:
    """Return a format-string template for the stub `orca` CLI used in workro-run tests."""
    log_block = 'with Path({log_file!r}).open("a", encoding="utf-8") as fh:\n    fh.write(json.dumps(sys.argv[1:]) + "\\n")\n\n' if log_calls else ""
    return (
        "#!{python}\nimport json, sys\nfrom pathlib import Path\n\n"
        'cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))\n'
        + log_block
        + 'args = sys.argv[1:]\n'
        'if args[:3] == ["orchestration", "worker-start", "--help"]:\n    print(cfg["help_text"]); raise SystemExit(0)\n'
        'if args[:2] == ["repo", "list"]:\n    print(json.dumps({{"id": "req_1", "ok": True, "result": {{"repos": [{{"id": cfg["proj_id"], "path": cfg["repo_path"]}}], "repoIconIds": {{}}}}}})); raise SystemExit(0)\n'
        f'if args[:2] == ["orchestration", "worker-show"]:\n    did = args[args.index("--dispatch") + 1]\n    print(json.dumps({{{{"ok": True, "result": {{{{"dispatchId": did, "taskId": "task_" + did, "runId": {run_id!r}, "state": "succeeded"}}}}}}}})); raise SystemExit(0)\n'
        'if args[:2] == ["orchestration", "inbox"]:\n    inbox_dir = Path(cfg["inbox_dir"])\n    msgs = [{{"type": "worker_done", "payload": p.read_text(encoding="utf-8")}} for p in sorted(inbox_dir.glob("*.json"))]\n    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}})); raise SystemExit(0)\n'
        'print(f"unexpected orca args: {{args}}", file=sys.stderr)\nraise SystemExit(2)\n'
    )


def make_stub_workro_template(*, use_ledger_api: bool = False, secondary_family: str = "fam-b") -> str:
    """Return a format-string template for the stub `workro` CLI in workro-run tests."""
    imports = "from workro import cli, exec_local, ledger, schema" if use_ledger_api else "from workro import cli, exec_local, schema"
    ledger_init = "history = ledger.Ledger(state_dir)\n" if use_ledger_api else (
        'def append_ledger(ev):\n'
        '    lp = Path(state_dir) / "ledger.jsonl"\n'
        '    lp.parent.mkdir(parents=True, exist_ok=True)\n'
        '    with lp.open("a", encoding="utf-8") as fh: fh.write(json.dumps(ev) + "\\n")\n'
    )
    append_call = "history.append" if use_ledger_api else "append_ledger"
    write_ho = 'exec_local._atomic_write_bytes(str(ho_dir / f"{{nid}}.json"), (json.dumps(doc) + "\\n").encode("utf-8"))' if use_ledger_api else '(ho_dir / f"{{nid}}.json").write_text(json.dumps(doc), encoding="utf-8")'
    write_vp = 'exec_local._atomic_write_bytes(vp, json.dumps(vdoc).encode("utf-8"))' if use_ledger_api else 'Path(vp).write_text(json.dumps(vdoc), encoding="utf-8")'
    write_inbox = 'exec_local._atomic_write_bytes(str(inbox_dir / f"{{did}}.json"), json.dumps(payload).encode("utf-8"))' if use_ledger_api else '(inbox_dir / f"{{did}}.json").write_text(json.dumps(payload), encoding="utf-8")'
    write_rep = 'exec_local._atomic_write_bytes(str(dest_rp), Path(rep["reportPath"]).read_bytes())' if use_ledger_api else 'dest_rp.write_bytes(Path(rep["reportPath"]).read_bytes())'
    sec_lit = repr(secondary_family).replace("{", "{{").replace("}", "}}")
    review_family_def = (
        'def review_family(ho): return "fam-b"\n'
        if secondary_family == "fam-b"
        else f'def review_family(ho): return {sec_lit} if ho.get("review_role") == "blind_secondary" else "fam-b"\n'
    )
    return (
        "#!{python}\nimport json, os, sys\nfrom pathlib import Path\n\n"
        f"sys.path.insert(0, {{src_dir!r}})\n{imports}\n\n"
        'cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))\n'
        'with Path({log_file!r}).open("a", encoding="utf-8") as fh: fh.write(json.dumps(sys.argv[1:]) + "\\n")\n'
        'args = sys.argv[1:]\nstate_dir = ""\n'
        'if len(args) >= 2 and args[0] == "--state-dir":\n    state_dir = args[1]; args = args[2:]\n'
        'cmd = args[0] if args else ""\n'
        'fail_at = cfg.get("fail_at")\n'
        'if fail_at and cmd == fail_at.get("cmd") and (not fail_at.get("node") or (len(args) > 1 and args[1] == fail_at["node"])):\n'
        '    print(json.dumps({{"ok": False, "reason": "injected_failure"}})); raise SystemExit(1)\n'
        'ho_dir = Path(state_dir) / "stub-ho"; ho_dir.mkdir(parents=True, exist_ok=True)\n'
        'inbox_dir = Path(cfg["inbox_dir"]); inbox_dir.mkdir(parents=True, exist_ok=True)\n'
        f"{ledger_init}"
        f"{review_family_def}"
        'if cmd == "intake-handover":\n'
        '    doc = json.loads(Path(args[1]).read_text(encoding="utf-8"))\n'
        '    if not schema.validate(doc, cli.HANDOVER):\n        print(json.dumps({{"error": "invalid handover"}})); raise SystemExit(2)\n'
        f'    nid = doc["item_ref"]; {write_ho}\n'
        '    print(json.dumps({{"accepted": True, "handover_id": nid}}))\n'
        'elif cmd == "plan":\n    nid = args[1]; print(json.dumps({{"accepted": True, "nodes": [nid]}}))\n'
        'elif cmd == "next":\n    nid = os.environ.get("WORKRO_NEXT_NODE", ""); print(json.dumps({{"claimable": True, "node": nid, "attempt": 1, "fence": 1}}))\n'
        'elif cmd == "route":\n    nid = args[1]; ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))\n'
        '    family = review_family(ho) if ho["kind"] == "review" else "fam-a"\n'
        '    print(json.dumps({{"routed": True, "decision": {{"placement": "local", "family": family, "agent": "agy", "model": "m1", "lane_id": "l1"}}}}))\n'
        'elif cmd == "dispatch":\n    nid = args[1]; ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))\n'
        '    is_rev = ho["kind"] == "review"; did = f"ctx_{{nid.replace(\'-\', \'_\')}}"; wt = cfg["review_wt"] if is_rev else cfg["writer_wt"]\n'
        '    fam = review_family(ho) if is_rev else "fam-a"\n'
        f'    {append_call}({{{{"type": "submit", "node": nid, "status": "submitted", "worktree_path": wt, "sha": ho["base_sha"], "family": fam, "risk": ho["risk_tier"], "sample_ref": did}}}})\n'
        '    payload = {{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded"}}\n'
        '    if is_rev:\n        vp = exec_local.verdict_path_for(state_dir, nid, nid, 1); Path(vp).parent.mkdir(parents=True, exist_ok=True)\n'
        '        vdoc = {{"repo": ho["repo"], "base": ho["base_sha"], "tip": cfg["tip_sha"], "diff_sha256": "c" * 64, "verdict": "approve"}}\n'
        f'        {write_vp}; payload["reportPath"] = vp\n'
        f'    {write_inbox}\n'
        '    print(json.dumps({{"dispatched": True, "dispatch_outcome": "dispatched", "status": "submitted", "dispatch_id": did, "worktree_path": wt}}))\n'
        'elif cmd == "report":\n    nid = args[1]; rep = json.loads(Path(args[args.index("--file") + 1]).read_text(encoding="utf-8"))\n'
        '    ho = json.loads((ho_dir / f"{{nid}}.json").read_text(encoding="utf-8"))\n'
        '    fam = review_family(ho) if ho["kind"] == "review" else "fam-a"\n'
        '    ev = {{"type": "receipt", "node": nid, "status": "completed", "sha": ho["base_sha"], "family": fam, "exit_code": 0}}\n'
        '    if ho["kind"] == "implement": ev["commit"] = cfg["tip_sha"]\n'
        '    else:\n        rel_rp = "reports/" + nid + "/attempt-1.json"; dest_rp = Path(state_dir) / rel_rp; dest_rp.parent.mkdir(parents=True, exist_ok=True)\n'
        f'        {write_rep}; ev["report_path"] = rel_rp\n'
        f'    {append_call}(ev); print(json.dumps({{{{"reported": True, "status": "completed", "node_id": nid}}}}))\n'
        'elif cmd == "accept": print(json.dumps({{"accepted": True, "ok": True, "node": args[1]}}))\n'
        'elif cmd == "open-pr": print(json.dumps({{"opened": True, "ok": True, "node": args[1]}}))\n'
        'else: print(json.dumps({{"error": "unknown cmd " + cmd}})); raise SystemExit(2)\n'
    )


def make_real_e2e_orca_template(
    *,
    writer_wt_key: str = "writer_wt",
    impl_file_content: str = "scoped_sym = 2\n",
    impl_dispatch_id: str = "ctx_c2_impl_1",
    review_dispatch_id: Optional[str] = "ctx_c2_rev_1",
    run_id: str = "run_c2_1",
    cloud_fallback: bool = False,
    support_verdict_modes: bool = True,
) -> str:
    """Return a format-string template for the real-stack E2E `orca` CLI stub."""
    if cloud_fallback:
        doc_block = (
            f'    if str(cfg[{writer_wt_key!r}]) in spec_text:\n'
            f'        writer = Path(cfg[{writer_wt_key!r}])\n'
            '        tip = subprocess.check_output(["git", "-C", str(writer), "rev-parse", "HEAD"], text=True).strip()\n'
            '        diff_sha, _, err = accept.compute_diff_sha256(writer, cfg["base_sha"], tip)\n'
            '        if err: print(f"diff error: {{err}}", file=sys.stderr); raise SystemExit(2)\n'
            '        doc = {{"repo": cfg["repo"], "base": cfg["base_sha"], "tip": tip, "diff_sha256": diff_sha, "verdict": "approve"}}\n'
            '    else:\n'
            '        doc = {{"repo": cfg["repo"], "base": cfg["base_sha"], "tip": cfg["cloud_tip_sha"], "diff_sha256": cfg["cloud_diff_sha256"], "verdict": "approve"}}\n'
        )
    else:
        doc_block = (
            f'    writer = Path(cfg[{writer_wt_key!r}])\n'
            '    tip = subprocess.check_output(["git", "-C", str(writer), "rev-parse", "HEAD"], text=True).strip()\n'
            '    diff_sha, _, derr = accept.compute_diff_sha256(writer, cfg["base_sha"], tip)\n'
            '    if derr: print(f"diff error: {{derr}}", file=sys.stderr); raise SystemExit(2)\n'
            '    doc = {{"repo": cfg["repo"], "base": cfg["base_sha"], "tip": tip, "diff_sha256": diff_sha, "verdict": "approve"}}\n'
        )
    if support_verdict_modes:
        verdict_block = (
            '    mode = cfg.get("verdict_mode", "write")\n'
            '    if mode in ("write", "empty"):\n        vp.parent.mkdir(parents=True, exist_ok=True); vp.write_text(json.dumps(doc) if mode == "write" else "", encoding="utf-8")\n'
            '    elif mode == "symlink":\n        vp.parent.mkdir(parents=True, exist_ok=True); ext = Path(cfg["external_verdict"]); ext.write_text(json.dumps(doc), encoding="utf-8"); os.symlink(str(ext), str(vp))\n'
            '    elif mode == "internal_symlink":\n        vp.parent.mkdir(parents=True, exist_ok=True); internal = vp.parent / "real-verdict.json"; internal.write_text(json.dumps(doc), encoding="utf-8"); os.symlink(str(internal), str(vp))\n'
        )
    else:
        verdict_block = '    vp.parent.mkdir(parents=True, exist_ok=True); vp.write_text(json.dumps(doc), encoding="utf-8")\n'
    if review_dispatch_id is None:
        rev_done = (
            '    did = "ctx_" + vp.parent.name.replace("-", "_") + "_" + vp.stem.replace("-", "_").replace(".", "_")\n'
            '    (inbox_dir / f"{{did}}.json").write_text(json.dumps({{"taskId": "task_" + did, "dispatchId": did, "outcome": "succeeded", "reportPath": str(vp)}}), encoding="utf-8")\n'
        )
    else:
        rev_done = (
            f'    did = {review_dispatch_id!r}\n'
            f'    wd = {{{{"taskId": "task_{review_dispatch_id[4:] if review_dispatch_id.startswith("ctx_") else review_dispatch_id}", "dispatchId": did, "outcome": "succeeded"}}}}\n'
            '    if cfg.get("include_report_path"): wd["reportPath"] = str(vp)\n'
            '    (inbox_dir / f"{{did}}.json").write_text(json.dumps(wd), encoding="utf-8")\n'
        )
    impl_task_id = "task_" + (impl_dispatch_id[4:] if impl_dispatch_id.startswith("ctx_") else impl_dispatch_id)
    return (
        "#!{python}\nimport json, os, re, subprocess, sys\nfrom pathlib import Path\n\n"
        "sys.path.insert(0, {src_dir!r})\nfrom workro import accept, orca_probe\n\n"
        'cfg = json.loads(Path({state_file!r}).read_text(encoding="utf-8"))\n'
        'inbox_dir = Path(cfg["inbox_dir"]); inbox_dir.mkdir(parents=True, exist_ok=True)\n'
        'with Path({log_file!r}).open("a", encoding="utf-8") as fh: fh.write(json.dumps(sys.argv[1:]) + "\\n")\n'
        'args = sys.argv[1:]\n'
        'if args[:3] == ["orchestration", "worker-start", "--help"]: print(orca_probe.build_fake_worker_start_help()); raise SystemExit(0)\n'
        'if args[:2] == ["repo", "list"]: print(orca_probe.build_fake_repo_list_json([{{"id": cfg["proj_id"], "path": cfg["repo_path"], "displayName": "repo-y"}}])); raise SystemExit(0)\n'
        'if args[:2] == ["orchestration", "worker-list"]: print(json.dumps({{"ok": True, "result": {{"workers": []}}}})); raise SystemExit(0)\n'
        'if args[:2] == ["orchestration", "worker-start"]:\n'
        '    parsed, err = orca_probe.validate_worker_start_argv(["orca", *args], orca_cmd="orca")\n'
        '    if err or parsed is None: print(f"error_code={{err or \'invalid_arguments\'}}", file=sys.stderr); raise SystemExit(1)\n'
        '    spec_text = Path(parsed["--spec-file"]).read_text(encoding="utf-8")\n'
        '    m_vp = re.search(r"verdict json to (\\S+\\.verdict\\.json)", spec_text)\n'
        '    if not m_vp:\n'
        f'        wt = Path(cfg[{writer_wt_key!r}]); subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)\n'
        '        fname = re.search(r"Allowed files: ([^,\\n]+)", spec_text).group(1).strip()\n'
        f'        target = wt / fname; target.parent.mkdir(parents=True, exist_ok=True); target.write_text({impl_file_content!r}, encoding="utf-8")\n'
        '        subprocess.run(["git", "-C", str(wt), "add", fname], check=True)\n'
        '        subprocess.run(["git", "-C", str(wt), "-c", "user.name=workro-test", "-c", "user.email=workro-test.invalid", "commit", "-qm", "local change"], check=True)\n'
        f'        did = {impl_dispatch_id!r}\n'
        f'        (inbox_dir / f"{{{{did}}}}.json").write_text(json.dumps({{{{"dispatchId": did, "taskId": {impl_task_id!r}, "outcome": "succeeded"}}}}), encoding="utf-8")\n'
        '        print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg[\'proj_id\']}}::{{wt}}")); raise SystemExit(0)\n'
        '    vp = Path(m_vp.group(1))\n'
        + doc_block
        + verdict_block
        + '    wt = Path(cfg["review_wt"])\n    if not wt.exists(): subprocess.run(["git", "clone", "-q", cfg["repo_path"], str(wt)], check=True)\n'
        + rev_done
        + '    print(orca_probe.format_receipt_line(did, agent=parsed["--agent"], model=parsed["--model"], workspace=f"{{cfg[\'proj_id\']}}::{{wt}}")); raise SystemExit(0)\n'
        f'if args[:2] == ["orchestration", "worker-show"]:\n    did = args[args.index("--dispatch") + 1]\n    print(json.dumps({{{{"ok": True, "result": {{{{"dispatchId": did, "taskId": "task_" + did, "runId": {run_id!r}, "state": "succeeded"}}}}}}}})); raise SystemExit(0)\n'
        'if args[:2] == ["orchestration", "inbox"]:\n    msgs = [{{"type": "worker_done", "payload": p.read_text(encoding="utf-8")}} for p in sorted(inbox_dir.glob("*.json"))]\n    print(json.dumps({{"ok": True, "result": {{"messages": msgs, "count": len(msgs)}}}})); raise SystemExit(0)\n'
        'if args[:2] == ["orchestration", "worker-release"]: print("released"); raise SystemExit(0)\n'
        'print(f"unexpected orca args: {{args}}", file=sys.stderr); raise SystemExit(2)\n'
    )


def write_fake_capacity_script(
    path: PathLike, *, codex_source: str = "实测/remote", claude_source: str = "实测/claude", extra_lines: str = "", mode: int = 0o755,
) -> Path:
    """Write a synthetic capacity-report shell script."""
    body = (
        'now=$(date -u +"%Y-%m-%dT%H:%M:%SZ")\n'
        "printf '实时余量（阈值 10%%，生成于 %s）\\n' \"$now\"\n"
        "printf '通道       账户      关键窗口剩余                                   状态     重置/恢复             来源\\n'\n"
        f"printf 'codex    acct-a1   5 hours 100%% · 7 days 80%%                可用     -                 {codex_source}\\n'\n"
        f"printf 'claude   acct-d1   5 hours 90%% · 7 days 85%%                 可用     -                 {claude_source}\\n'\n"
        + extra_lines
    )
    return write_sh_script(path, body, mode=mode)
