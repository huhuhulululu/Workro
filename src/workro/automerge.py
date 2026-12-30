"""Fail-closed, serialized delivery of reviewed pull requests.

Version 1 auto-merges only non-executable documentation files under docs/
(mode 100644, allowed doc/image extensions, excluding behaviour inputs).
The pre-merge full suite runs solely via remote_suite.run_remote_suite on the
exact merge tree; there is no local suite execution or fallback, and
code-changing PRs keep manual merge until a sandboxed suite exists.
"""
import fnmatch, inspect, json, os, re, selectors, signal, stat, subprocess, tempfile, time, unicodedata
from pathlib import Path
from threading import Lock
from . import accept, ledger as workro_ledger, schema
try: from . import remote_suite
except ImportError: remote_suite = None

_LOCK, _RUN_LOCK = Lock(), Lock()
GIT_TIMEOUT_S, HOST_TIMEOUT_S, SUITE_TIMEOUT_S, _PGID_WAIT_S = accept.DEFAULT_CMD_TIMEOUT_S, 60.0, 600.0, 2.0
_SHA40_RE, _POS_INT_RE = re.compile(r"[0-9a-f]{40}"), re.compile(r"[1-9][0-9]*")
_ALLOWED_MODE_PAIRS = frozenset({("000000", "100644"), ("100644", "100644"), ("100644", "000000")})
_ALLOWED_DOC_EXTS = frozenset({".md", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"})
_DENIED_PATHS = frozenset({"docs/model-info.md", "readme.md", "cloud_ask.md"})

class _StepTimeout(Exception):
    def __init__(self, step): self.step = step

class _CiRecordingError(Exception):
    pass

def _norm_nfc(raw): return unicodedata.normalize("NFC", unicodedata.normalize("NFC", raw).casefold())

def _check_eligibility(old_m, new_m, raw_path, extra_excludes=()):
    if accept.GIT_SYMLINK_MODE in (old_m, new_m): return "auto_merge_not_eligible:symlink"
    if accept.GIT_GITLINK_MODE in (old_m, new_m): return "auto_merge_not_eligible:gitlink"
    if (old_m, new_m) not in _ALLOWED_MODE_PAIRS: return "auto_merge_not_eligible:executable_mode" if "100755" in (old_m, new_m) else "auto_merge_not_eligible:mode_change"
    if type(raw_path) is not str or not raw_path or "\x00" in raw_path or "\\" in raw_path: return "auto_merge_not_eligible:path"
    norm = _norm_nfc(raw_path)
    if not norm or norm.startswith("/") or norm.endswith("/") or "//" in norm: return "auto_merge_not_eligible:path"
    parts = norm.split("/")
    if any(p in ("", ".", "..") or p.startswith(".git") for p in parts): return "auto_merge_not_eligible:path"
    if norm in _DENIED_PATHS: return "auto_merge_not_eligible:behaviour_input"
    if parts[0] != "docs" or len(parts) < 2: return "auto_merge_not_eligible:path"
    leaf = parts[-1]; _, ext = os.path.splitext(leaf)
    if leaf.startswith(".") or not ext or ext not in _ALLOWED_DOC_EXTS: return "auto_merge_not_eligible:extension"
    if any((norm == p or norm.startswith(p + "/")) if (d or ("*" not in p and "?" not in p)) else fnmatch.fnmatchcase(norm, p) for p, d in extra_excludes): return "auto_merge_not_eligible:policy_excluded"
    return None

def _parse_pr_number(number, repo):
    if type(number) is int and number >= 1: return number
    if type(number) is str and type(repo) is str and repo:
        prefix = f"https://github.com/{repo}/pull/"
        if number.startswith(prefix) and _POS_INT_RE.fullmatch(suffix := number[len(prefix):]): return int(suffix)
    return None

def _safe_text(text):
    clean = accept._redact_error_text(re.sub(r"[\x00\r\n]+", " ", str(text)).strip())
    for _k, pat in workro_ledger._SENSITIVE_PATTERNS: clean = pat.sub("[REDACTED]", clean)
    return clean[:512].strip() or "auto_merge_event"

def _record_decision(ledger_obj, status, *, node, repo, branch, tip, pr_num, risk, reason=None, commit=None):
    if ledger_obj is None: return
    ev = {"type": "merge", "node_type": "merge", "status": status, "timestamp": time.time(),
          **{k: _safe_text(v) for k, v in (("node", node), ("repo", repo), ("branch", branch)) if type(v) is str and v.strip()},
          **({"sha": tip} if type(tip) is str and _SHA40_RE.fullmatch(tip) else {}),
          **({"commit": commit} if type(commit) is str and _SHA40_RE.fullmatch(commit) else {}),
          **({"pr_number": pr_num} if type(pr_num) is int and pr_num >= 1 else {}),
          **({"risk": risk} if risk in ("small", "normal", "high") else {}),
          **({"exit_code": 0} if status == "merged" else {}),
          **({"reason": _safe_text(reason)} if reason else {})}
    ledger_obj.append(ev)

def _load_policy(config, repo):
    bad = lambda msg: (None, f"malformed auto-merge policy: {msg}")
    try: fd = os.open(Path(config), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError: return None, None
    except (OSError, TypeError): return bad("unreadable or symlink")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): return bad("not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = None; raw = json.load(stream, object_pairs_hook=schema.unique_object)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError): return bad("invalid JSON")
    finally:
        if fd is not None: os.close(fd)
    if type(raw) is not dict: return bad("root must be object")
    if "repos" not in raw: return None, None
    if type(repos := raw["repos"]) is not dict: return bad("repos must be object")
    if repo not in repos: return None, None
    if type(entry := repos[repo]) is not dict: return bad("repo entry must be object")
    if (switch := entry.get("auto_merge", False)) is False: return None, None
    if switch is not True: return bad("invalid auto_merge switch")
    if type(raw_extra := entry.get("high_risk_paths", [])) is not list: return bad("high_risk_paths must be list")
    extra_rules = []
    for item in raw_extra:
        if type(item) is not str or not item or item != item.strip() or "\x00" in item: return bad("invalid high_risk_paths entry")
        norm = re.sub(r"^(?:\./)+", "", re.sub(r"/+", "/", _norm_nfc(item).replace("\\", "/"))).rstrip("/")
        if not norm or norm.startswith("/") or ".." in norm.split("/"): return bad("invalid high_risk_paths entry")
        extra_rules.append((norm, item.endswith(("/", "\\"))))
    return tuple(extra_rules), None

def _kill_pgrp(pgid):
    try: os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError): return
    deadline = time.monotonic() + _PGID_WAIT_S
    while time.monotonic() < deadline:
        try: os.killpg(pgid, 0); time.sleep(0.01)
        except (ProcessLookupError, PermissionError): return

def _run_cmd(args, *, cwd, env, timeout, step):
    proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    pgid, out_buf, err_buf, deadline, sel = proc.pid, bytearray(), bytearray(), time.monotonic() + timeout, selectors.DefaultSelector()
    try:
        sel.register(proc.stdout, selectors.EVENT_READ, out_buf); sel.register(proc.stderr, selectors.EVENT_READ, err_buf)
        while sel.get_map():
            if (rem := deadline - time.monotonic()) <= 0: raise _StepTimeout(step)
            for key, _ in sel.select(timeout=rem):
                if not (chunk := os.read(key.fd, 4096)): sel.unregister(key.fileobj); continue
                key.data.extend(chunk)
        if (rem := deadline - time.monotonic()) <= 0: raise _StepTimeout(step)
        try: proc.wait(timeout=rem)
        except subprocess.TimeoutExpired: raise _StepTimeout(step) from None
    finally:
        sel.close(); [s.close() for s in (proc.stdout, proc.stderr) if s]
        _kill_pgrp(pgid)
        if proc.poll() is None:
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired: pass
    return subprocess.CompletedProcess(args, proc.returncode, out_buf.decode("utf-8", errors="replace"), err_buf.decode("utf-8", errors="replace"))


def _git_context(git, work_dir, remote_options):
    options, raw_env, error = remote_options(work_dir)
    if error: return None, None, "remote authentication setup failed"
    git_env = {k: v for k, v in raw_env.items() if k not in accept._STRIPPED_GIT_ENV_KEYS and not k.startswith(accept._STRIPPED_GIT_ENV_PREFIXES)}
    git_env.update(accept._GIT_ISOLATION_ENV, GIT_CEILING_DIRECTORIES=str(Path(work_dir).resolve().parent))
    return options, (lambda *a, step="git": _run_cmd([git, "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never", *a], cwd=work_dir, env=git_env, timeout=GIT_TIMEOUT_S, step=step)), None


def merge_if_enabled(config, repo, base_branch, branch, base, tip, number, risk, git, remote, env, remote_options, stop=None, *, ledger=None, node=None, on_ci_complete=None):
    with _RUN_LOCK:
        pr_num = _parse_pr_number(number, repo)
        extra_rules, pol_err = _load_policy(config, repo)
        if pol_err is None and extra_rules is None: status, reason, commit = "off", None, None
        elif pol_err: status, reason, commit = "stopped", pol_err, None
        elif stop is not None and stop.is_set(): status, reason, commit = "stopped", "an earlier auto-merge failed", None
        else: status, reason, commit = _merge(config, extra_rules, repo, base_branch, branch, base, tip, pr_num, risk, git, remote, env, remote_options, on_ci_complete)
        if reason and stop is not None: stop.set()
        try: _record_decision(ledger, status, node=node, repo=repo, branch=branch, tip=tip, pr_num=pr_num, risk=risk, reason=reason, commit=commit)
        except (OSError, ValueError): return "ALERT: PR merged but ledger recording failed; inspect manually" if status == "merged" else (reason or "auto-merge ledger recording failed")
        return reason


def _merge(config, extra_rules, repo, base_branch, branch, base, tip, number, risk, git, remote, env, remote_options, on_ci_complete):
    with _LOCK:
        merged_on_github, alert, stop = False, (lambda m: f"ALERT: PR merged but {m}; inspect manually"), (lambda r: ("stopped", r, None))
        try:
            if risk not in ("small", "normal"): return "not_eligible", "auto_merge_not_eligible:declared_risk", None
            if base_branch != "main" or number is None: return stop("invalid PR number or base branch")
            if type(branch) is not str or not branch: return stop("invalid branch")
            if not all(type(v) is str and _SHA40_RE.fullmatch(v) for v in (base, tip)): return stop("invalid reviewed base or tip")
            with tempfile.TemporaryDirectory(prefix="workro-merge-post-") as post_dir:
                os.chmod(post_dir, 0o700); post_real = Path(post_dir).resolve()
                with tempfile.TemporaryDirectory(prefix="workro-merge-prep-") as prep_dir:
                    options, prep, err = _git_context(git, prep_dir, remote_options)
                    if err: return stop(err)
                    if prep("check-ref-format", "--branch", branch, step="git_check_ref").returncode: return stop("invalid branch")
                    if prep("init", "-q", step="git_init").returncode: return stop("scratch repository initialization failed")
                    if prep(*options, "fetch", "-q", "--no-tags", "--", remote, "+refs/heads/main:refs/remotes/workro/main", f"+refs/heads/{branch}:refs/remotes/workro/reviewed", step="git_fetch").returncode: return stop("fetch main or reviewed tip failed")
                    main, fetched_tip = prep("rev-parse", "refs/remotes/workro/main", step="git_rev_parse_main").stdout.strip(), prep("rev-parse", "refs/remotes/workro/reviewed", step="git_rev_parse_tip").stdout.strip()
                    if not _SHA40_RE.fullmatch(main) or fetched_tip != tip or prep("cat-file", "-e", f"{tip}^{{commit}}", step="git_cat_file").returncode: return stop("reviewed tip missing or differs from fetched tip")
                    if prep("merge-base", "--is-ancestor", base, tip, step="git_base_tip_ancestor").returncode: return stop("reviewed base missing or not an ancestor of tip")
                    if prep("merge-base", "--is-ancestor", base, main, step="git_base_main_ancestor").returncode: return stop("reviewed base is not an ancestor of main")
                    mb = prep("merge-base", main, tip, step="git_merge_base"); merge_base = mb.stdout.strip()
                    if mb.returncode or not _SHA40_RE.fullmatch(merge_base): return stop("merge-base unavailable")
                    if tip == base or tip == merge_base: return stop("auto_merge_empty_diff: tip equals base or merge-base")
                    def check_diff(left, right, step):
                        diff = prep("-c", "core.quotepath=off", "diff", "--raw", "-z", "--no-renames", left, right, step=step)
                        rows, perr = (None, "diff failed") if diff.returncode else accept._parse_git_diff_raw_z(diff.stdout)
                        if perr or rows is None: return stop("reviewed paths unavailable")
                        if not rows: return stop("auto_merge_empty_diff: no changed files between merge-base and tip")
                        for old_m, new_m, _st, path in rows:
                            if rsn := _check_eligibility(old_m, new_m, path, extra_rules): return "not_eligible", rsn, None
                        return None
                    if res := check_diff(merge_base, tip, "git_diff"): return res
                    if prep("checkout", "-q", "--detach", main, step="git_checkout").returncode: return stop("scratch checkout failed")
                    if prep("-c", "user.name=Workro", "-c", "user.email=workro@localhost", "merge", "--no-ff", "--no-edit", tip, step="git_merge").returncode: return stop("temporary merge conflict or failure")
                    if prep("merge-base", "--is-ancestor", tip, "HEAD", step="git_merge_ancestor").returncode: return stop("reviewed tip missing from temporary merge")
                    if res := check_diff(main, "HEAD", "git_diff_merged"): return res
                    tree_sha = prep("rev-parse", "HEAD^{tree}", step="git_rev_parse_tree").stdout.strip()
                    if not _SHA40_RE.fullmatch(tree_sha): return stop("merge tree unavailable")
                    run_rs = getattr(remote_suite, "run_remote_suite", None)
                    if not callable(run_rs): return stop("auto_merge_suite_unavailable")

                    def record_run(run):
                        try:
                            on_ci_complete({**run, "pr_number": number, "repo": repo, "head_sha": tip})
                        except (OSError, ValueError) as exc:
                            raise _CiRecordingError from exc

                    rs_kwargs = {
                        "repo_path": prep_dir,
                        "config_dir": Path(config).resolve().parent,
                        "timeout_s": SUITE_TIMEOUT_S,
                        "on_complete": record_run if on_ci_complete is not None else None,
                    }
                    try:
                        rs_params = inspect.signature(run_rs).parameters
                        if "repo" in rs_params or any(
                            p.kind is inspect.Parameter.VAR_KEYWORD for p in rs_params.values()
                        ):
                            rs_kwargs["repo"] = repo
                    except (TypeError, ValueError):
                        rs_kwargs["repo"] = repo
                    rs_res = run_rs(tree_sha, **rs_kwargs)
                    if not isinstance(rs_res, tuple) or len(rs_res) != 4: return stop("auto_merge_suite_unavailable")
                    rs_status, rs_rc, _rs_log, _rs_reason = rs_res
                    if rs_status == "refused": return stop("auto_merge_suite_unavailable")
                    if rs_status == "timeout": return stop("auto_merge_timeout:suite")
                    if rs_status != "passed" or rs_rc != 0: return stop("full suite failed")
                if any(post_real.iterdir()): return stop("post-suite directory tampered")
                options, post, err = _git_context(git, str(post_real), remote_options)
                if err: return stop(err)
                if post("init", "-q", step="git_post_init").returncode: return stop("post-suite scratch initialization failed")
                gh = lambda step, *a: _run_cmd(["gh", *a], cwd=str(post_real), env=env, timeout=HOST_TIMEOUT_S, step=step)
                main_ok = lambda step: (cur := post(*options, "ls-remote", "--heads", "--", remote, "refs/heads/main", step=step)).returncode == 0 and cur.stdout.strip() == f"{main}\trefs/heads/main"
                if not main_ok("git_ls_remote_post_suite"): return stop("main moved or could not be checked after full suite")
                view = gh("gh_pr_view", "pr", "view", str(number), "--repo", repo, "--json", "baseRefName,state")
                if view.returncode: return stop("gh pr view failed")
                info = json.loads(view.stdout, object_pairs_hook=schema.unique_object)
                if type(info) is not dict or info.get("baseRefName") != "main" or info.get("state") != "OPEN": return stop("PR is not open against main")
                if not main_ok("git_ls_remote_pre_merge"): return stop("main moved or could not be checked immediately before merge")
                result = gh("gh_pr_merge", "pr", "merge", str(number), "--repo", repo, "--squash", "--match-head-commit", tip)
                if result.returncode: return stop("gh pr merge failed: " + accept._redact_error_text(result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"))
                merged_on_github = True
                view = gh("gh_merge_commit", "pr", "view", str(number), "--repo", repo, "--json", "mergeCommit")
                if view.returncode: return stop(alert("merge commit verification failed"))
                try: data = json.loads(view.stdout, object_pairs_hook=schema.unique_object); commit = data["mergeCommit"].get("oid") if type(data) is dict and type(data.get("mergeCommit")) is dict else None
                except (ValueError, AttributeError, KeyError, IndexError): return stop(alert("merge commit response is invalid"))
                if type(commit) is not str or not _SHA40_RE.fullmatch(commit): return stop(alert("merge commit is missing"))
                if post(*options, "fetch", "-q", "--no-tags", "--", remote, "+refs/heads/main:refs/remotes/workro/after", step="git_fetch_after").returncode: return stop(alert("main could not be fetched"))
                parents = post("rev-list", "--parents", "-n", "1", commit, step="git_rev_list"); parts = parents.stdout.split()
                if parents.returncode or len(parts) < 2 or parts[0] != commit: return stop(alert("merge parent is unavailable"))
                if parts[1] != main: return stop(f"ALERT: auto_merge_untested_base tested_main={main} actual_parent={parts[1]}; PR already merged, inspect manually")
                return "merged", None, commit
        except _CiRecordingError:
            return stop("auto_merge_ci_recording_failed")
        except _StepTimeout as exc:
            return stop(f"ALERT: auto_merge_timeout:{exc.step}; PR merge state uncertain or already merged, inspect manually" if (merged_on_github or exc.step == "gh_pr_merge") else f"auto_merge_timeout:{exc.step}")
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
            return stop(f"{'ALERT: PR already merged; verification failed' if merged_on_github else 'auto-merge failed'}: {type(exc).__name__}")
