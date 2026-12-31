#!/usr/bin/env bash
# usage: WORKRO_OPS_REPO=<owner/name> WORKRO_OPS_ENGINE=<engine-checkout> merge-pr.sh [--tier normal|high] <pr-number> <head-sha> (<gate-record> | --run <run-id>) [<other-batch-head>...]
#   Required env:
#     WORKRO_OPS_REPO    GitHub repository slug owner/name (no default).
#     WORKRO_OPS_ENGINE  Local engine git checkout used for fetch and merge-tree (no default).
#   Optional leading flag:
#     --tier normal|high Caller-declared PR tier (high requires 88/review and 88/blind).
#   With --pre-check-only <base-sha>, check the PR, review threads and denylist against
#   the first merge tree using local Git objects only. Skip gate records and merging.
#   With --run <run-id> (positive decimal GitHub Actions workflow run id), first refuses
#   (exit 9) before any gh call if any given head (PR head or trailing batch head) is a
#   duplicate or is already contained in origin/main. Then reads the run on github.com and
#   refuses (exit 9), naming the reason, unless all hold:
#     - repository matches WORKRO_OPS_REPO (and head_repository if present)
#     - workflow path is .github/workflows/merge-gate.yml (optionally @main or @refs/heads/main)
#     - event is workflow_dispatch
#     - head_branch is main
#     - status is completed
#     - conclusion is success
#   Then downloads only the artifact merge-gate-record of that run into a fresh temporary
#   directory (removed on every exit path, including SIGHUP/SIGINT/SIGTERM/SIGQUIT), refuses
#   (exit 9) if missing, over the size cap, not a single regular file, or empty, re-fetches
#   origin/main by explicit refspec and verifies its SHA with GitHub before computing the
#   current merge/batch tree. Runs the same record checks as the local <gate-record> form
#   and enforces the strict 5-line hosted gate format in order
#   (40-hex tree SHA, suite pytest summary, test_workro_run pytest summary, leak=0,
#   suite_seconds=<int>).
#   Rechecks GitHub main immediately before the squash. After success, verifies the resulting
#   squash commit's parent and tree (the first-head tree for a batch), or fails loudly.
#   Optional trailing arguments list the other heads of the same gated batch that are
#   not merged yet. Without them, <gate-record> line 1 must equal the tree from
#   git merge-tree --write-tree origin/main <head-sha>. With them, each listed head is
#   fetched and merged in the given order after <head-sha>, and <gate-record> line 1 must
#   equal that batch tree; any mismatch or conflict refuses with exit 9.
#   Also refuses (exit 9) unless <gate-record> contains at least two "<N> passed" lines,
#   no failure/error/conflict line, leak=0, and suite_seconds=<int>, and unless the PR is
#   open/unmerged targeting main on WORKRO_OPS_REPO with head <head-sha> and zero
#   unresolved review threads (paginated). Then squash-merges with --match-head-commit.
#   Reuses repo/SHA validation, sanitized git execution, GitHub REST API wrapper, and PR base validation
#   from scripts/lib/deploy_gate.py.
#   Every gh call targets the verified host github.com: GH_HOST is pinned for the checks and the
#   merge, the API calls pass --hostname github.com, and run download / pr merge name -R github.com/<owner/name>.
set -u

VERIFIED_GH_HOST=github.com

if [ -z "${WORKRO_OPS_REPO:-}" ]; then
  echo "merge-pr: missing required environment variable WORKRO_OPS_REPO" >&2
  exit 2
fi
if [ -z "${WORKRO_OPS_ENGINE:-}" ]; then
  echo "merge-pr: missing required environment variable WORKRO_OPS_ENGINE" >&2
  exit 2
fi

CALLER_TIER=""
CALLER_TIER_SET=0
while [ $# -gt 0 ]; do
  case "$1" in
    --tier)
      if [ $# -lt 2 ] || [ "$CALLER_TIER_SET" -ne 0 ] || [ -z "$2" ]; then
        echo "merge-pr: invalid --tier argument" >&2
        exit 2
      fi
      CALLER_TIER="$2"
      CALLER_TIER_SET=1
      shift 2
      ;;
    --tier=*)
      if [ "$CALLER_TIER_SET" -ne 0 ] || [ -z "${1#--tier=}" ]; then
        echo "merge-pr: invalid --tier argument" >&2
        exit 2
      fi
      CALLER_TIER="${1#--tier=}"
      CALLER_TIER_SET=1
      shift
      ;;
    *)
      break
      ;;
  esac
done

N="${1:-}"
H="${2:-}"
G="${3:-}"
R="$WORKRO_OPS_REPO"
E="$WORKRO_OPS_ENGINE"

if [ -z "$N" ] || [ -z "$H" ]; then
  echo "merge-pr: usage: WORKRO_OPS_REPO=<owner/name> WORKRO_OPS_ENGINE=<engine-checkout> merge-pr.sh <pr-number> <head-sha> <gate-record> [<other-batch-head>...]" >&2
  exit 2
fi
if [ "$G" = "--pre-check-only" ]; then
  GATE_MODE="pre-check"
  GATE_ARG="${4:-}"
  if [ "$#" -ne 4 ]; then
    echo "merge-pr: --pre-check-only requires one base SHA" >&2
    exit 9
  fi
  shift 4
elif [ "$G" = "--run" ]; then
  GATE_MODE="run"
  GATE_ARG="${4:-}"
  if [ "$#" -ge 4 ]; then
    shift 4
  else
    shift 3
  fi
else
  if [ -z "$G" ] || [ ! -f "$G" ]; then
    echo "merge-pr: gate record missing"
    exit 9
  fi
  GATE_MODE="file"
  GATE_ARG="$G"
  shift 3
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
DEPLOY_GATE_PY="${SCRIPT_DIR}/../lib/deploy_gate.py"
if [ -L "$DEPLOY_GATE_PY" ] || [ ! -f "$DEPLOY_GATE_PY" ] || [ ! -r "$DEPLOY_GATE_PY" ]; then
  echo "merge-pr: missing scripts/lib/deploy_gate.py" >&2
  exit 9
fi

GH_HOST="$VERIFIED_GH_HOST" exec python3 -I -B - "$DEPLOY_GATE_PY" "$R" "$E" "$N" "$H" "$GATE_MODE" "$GATE_ARG" "$CALLER_TIER" ${1+"$@"} <<'PY'
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

VERIFIED_GH_HOST = "github.com"
HOSTED_WORKFLOW_PATH = ".github/workflows/merge-gate.yml"
HOSTED_ARTIFACT_NAME = "merge-gate-record"
MAX_HOSTED_RECORD_BYTES = 1024 * 1024
HOSTED_TREE_RE = re.compile(r"[0-9a-f]{40}")
HOSTED_PYTEST_SUMMARY_RE = re.compile(
    r"[1-9][0-9]* passed"
    r"(?:, [1-9][0-9]* (?:skipped|deselected|xfailed|xpassed|warnings?))*"
    r" in [0-9]+\.[0-9]{2}s(?: \([0-9]+:[0-9]{2}:[0-9]{2}\))?"
)
HOSTED_LEAK_RE = re.compile(r"leak=0")
HOSTED_SUITE_SECONDS_RE = re.compile(r"suite_seconds=(?:0|[1-9][0-9]*)")

deploy_gate_py, repo, engine, pr_num, head, gate_mode, gate_arg, caller_tier = sys.argv[1:9]
batch_heads = sys.argv[9:]

spec = importlib.util.spec_from_file_location("deploy_gate", deploy_gate_py)
if spec is None or spec.loader is None:
    sys.stderr.write("merge-pr: cannot load scripts/lib/deploy_gate.py\n")
    sys.exit(9)
deploy_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_gate)

if not deploy_gate.REPO_RE.fullmatch(repo) or ".." in repo:
    sys.stderr.write(f"merge-pr: invalid WORKRO_OPS_REPO: {repo}\n")
    sys.exit(2)
if caller_tier and caller_tier not in ("small", "normal", "high"):
    print(f"merge-pr: invalid tier: {caller_tier}")
    sys.exit(9)
if not re.fullmatch(r"[1-9][0-9]*", pr_num):
    print(f"merge-pr: invalid PR number: {pr_num}")
    sys.exit(9)
if not deploy_gate.SHA_RE.fullmatch(head):
    print(f"merge-pr: invalid head SHA: {head}")
    sys.exit(9)
if gate_mode == "run" and not re.fullmatch(r"[1-9][0-9]*", gate_arg):
    print(f"merge-pr: invalid run id: {gate_arg}")
    sys.exit(9)
if gate_mode == "pre-check" and not deploy_gate.SHA_RE.fullmatch(gate_arg):
    print("merge-pr: invalid pre-check base SHA")
    sys.exit(9)
batch_desc = " ".join(batch_heads)
for other in batch_heads:
    if not deploy_gate.SHA_RE.fullmatch(other):
        print(f"merge-pr: invalid batch head SHA: {other}")
        sys.exit(9)

if gate_mode == "run":
    seen_heads = set()
    for candidate in (head, *batch_heads):
        key = candidate.lower()
        if key in seen_heads:
            print(f"merge-pr: duplicate head SHA: {candidate}")
            sys.exit(9)
        seen_heads.add(key)

HOSTED_WORKFLOW_PATHS = (
    HOSTED_WORKFLOW_PATH,
    f"{HOSTED_WORKFLOW_PATH}@{deploy_gate.BASE_BRANCH}",
    f"{HOSTED_WORKFLOW_PATH}@refs/heads/{deploy_gate.BASE_BRANCH}",
)
MAIN_REF = f"refs/heads/{deploy_gate.BASE_BRANCH}"
ORIGIN_MAIN_REF = f"refs/remotes/origin/{deploy_gate.BASE_BRANCH}"


def _workro_config_dir() -> str:
    raw = os.environ.get("WORKRO_CONFIG_DIR", "").strip()
    if raw:
        return os.path.abspath(os.path.expanduser(raw))
    return os.path.join(os.path.expanduser("~"), ".config", "workro")


_BLOB_HEADER_RE = re.compile(rb"([0-9a-f]+) blob ([0-9]{1,18})\n")
_NON_LF_LINEBREAK_CHARS = ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e")


class _DenylistMatcher:
    def __init__(
        self,
        patterns: list,
        cs_lits: list,
        ascii_ci_lits: list,
        other_ci_lits: list,
        ml_regexes: list,
        fallback_regexes: list,
    ) -> None:
        self.patterns = patterns
        self.cs_lits = tuple(cs_lits)
        self.ascii_ci_lits = tuple(ascii_ci_lits)
        self.other_ci_lits = tuple(other_ci_lits)
        self.ml_regexes = tuple(ml_regexes)
        self.fallback_regexes = tuple(fallback_regexes)
        self.ascii_ci_re = (
            re.compile("|".join(f"(?:{pat.pattern})" for _, pat in ascii_ci_lits), re.IGNORECASE)
            if ascii_ci_lits else None
        )
        self.other_ci_re = (
            re.compile("|".join(f"(?:{pat.pattern})" for _, pat in other_ci_lits), re.IGNORECASE)
            if other_ci_lits else None
        )

    def __bool__(self) -> bool:
        return bool(self.patterns)


_UNSAFE_ML_PREFILTER_RE = re.compile(
    r"\(\?(?!:)|\\[sSWDAZz0-9nrvfxuUN]|\[\^|[+*?}]\+"
)


def _compile_denylist_entry(entry: str, *, entry_no: int) -> tuple:
    if entry.startswith("re:"):
        raw = entry[3:]
        try:
            pat = re.compile(raw)
        except re.error as exc:
            raise ValueError(f"local denylist entry #{entry_no} has invalid regex") from exc
        ml_pat = None
        if _UNSAFE_ML_PREFILTER_RE.search(raw) is None:
            try:
                ml_pat = re.compile(raw, re.MULTILINE)
            except re.error:
                ml_pat = None
        return ("re", raw, pat, ml_pat)
    escaped = re.escape(entry)
    prefix = r"(?<![A-Za-z0-9])" if entry[0].isalnum() else ""
    suffix = r"(?![A-Za-z0-9])" if entry[-1].isalnum() else ""
    is_short_upper = len(entry) <= 3 and any(ch.isupper() for ch in entry)
    flags = 0 if is_short_upper else re.IGNORECASE
    pat = re.compile(prefix + escaped + suffix, flags)
    if is_short_upper:
        return ("cs_lit", entry, pat, None)
    if entry.isascii():
        return ("ascii_ci_lit", entry.lower(), pat, None)
    return ("other_ci_lit", entry, pat, None)


def _load_denylist_patterns(denylist_path: str) -> _DenylistMatcher:
    try:
        os.lstat(denylist_path)
    except FileNotFoundError:
        print("merge-pr: denylist unavailable")
        sys.exit(9)
    except OSError:
        print("merge-pr: denylist unavailable")
        sys.exit(9)

    try:
        st = os.stat(denylist_path)
    except FileNotFoundError:
        print("merge-pr: denylist unavailable")
        sys.exit(9)
    except OSError:
        print("merge-pr: denylist unavailable")
        sys.exit(9)

    if not stat.S_ISREG(st.st_mode):
        print("merge-pr: denylist unavailable")
        sys.exit(9)

    try:
        raw_text = Path(denylist_path).read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        print("merge-pr: denylist unavailable")
        sys.exit(9)

    patterns = []
    cs_lits = []
    ascii_ci_lits = []
    other_ci_lits = []
    ml_regexes = []
    fallback_regexes = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            kind, key, pat, ml_pat = _compile_denylist_entry(line, entry_no=len(patterns) + 1)
        except ValueError:
            print("merge-pr: denylist unavailable")
            sys.exit(9)
        patterns.append(pat)
        if kind == "cs_lit":
            cs_lits.append((key, pat))
        elif kind == "ascii_ci_lit":
            ascii_ci_lits.append((key, pat))
        elif kind == "other_ci_lit":
            other_ci_lits.append((key, pat))
        elif ml_pat is not None:
            ml_regexes.append((ml_pat, pat))
        else:
            fallback_regexes.append(pat)
    return _DenylistMatcher(patterns, cs_lits, ascii_ci_lits, other_ci_lits, ml_regexes, fallback_regexes)


def _has_non_lf_linebreak(text: str) -> bool:
    for ch in _NON_LF_LINEBREAK_CHARS:
        if ch in text:
            return True
    return False


def _denylist_text_any_hit(text: str, matcher: _DenylistMatcher) -> bool:
    if not text or not matcher:
        return False
    is_ascii = text.isascii()
    for lit, pat in matcher.cs_lits:
        if lit in text and pat.search(text):
            return True
    if matcher.ascii_ci_lits:
        if is_ascii:
            lower = text.lower()
            for lit_low, pat in matcher.ascii_ci_lits:
                if lit_low in lower and pat.search(text):
                    return True
        elif matcher.ascii_ci_re is not None and matcher.ascii_ci_re.search(text):
            return True
    if matcher.other_ci_re is not None and matcher.other_ci_re.search(text):
        return True
    re_candidates = []
    if matcher.ml_regexes:
        if is_ascii and not _has_non_lf_linebreak(text):
            for ml_pat, orig_pat in matcher.ml_regexes:
                if ml_pat.search(text):
                    re_candidates.append(orig_pat)
        else:
            re_candidates.extend(orig_pat for _, orig_pat in matcher.ml_regexes)
    if matcher.fallback_regexes:
        re_candidates.extend(matcher.fallback_regexes)
    if not re_candidates:
        return False
    for line in text.splitlines():
        for pat in re_candidates:
            if pat.search(line):
                return True
    return False


def _denylist_text_hits(text: str, matcher: _DenylistMatcher) -> int:
    if not text or not matcher:
        return 0
    is_ascii = text.isascii()
    candidates = []
    for lit, pat in matcher.cs_lits:
        if lit in text and pat.search(text):
            candidates.append(pat)
    if matcher.ascii_ci_lits:
        if is_ascii:
            lower = text.lower()
            for lit_low, pat in matcher.ascii_ci_lits:
                if lit_low in lower and pat.search(text):
                    candidates.append(pat)
        elif matcher.ascii_ci_re is not None and matcher.ascii_ci_re.search(text):
            for _, pat in matcher.ascii_ci_lits:
                if pat.search(text):
                    candidates.append(pat)
    if matcher.other_ci_re is not None and matcher.other_ci_re.search(text):
        for _, pat in matcher.other_ci_lits:
            if pat.search(text):
                candidates.append(pat)
    if matcher.ml_regexes:
        if is_ascii and not _has_non_lf_linebreak(text):
            for ml_pat, orig_pat in matcher.ml_regexes:
                if ml_pat.search(text):
                    candidates.append(orig_pat)
        else:
            candidates.extend(orig_pat for _, orig_pat in matcher.ml_regexes)
    if matcher.fallback_regexes:
        candidates.extend(matcher.fallback_regexes)
    if not candidates:
        return 0
    hits = 0
    for line in text.splitlines():
        for pat in candidates:
            if pat.search(line):
                hits += 1
                break
    return hits


def _denylist_field_hit(text: str, matcher: _DenylistMatcher) -> int:
    if not text or not matcher:
        return 0
    for pat in matcher.patterns:
        if pat.search(text):
            return 1
    return 0


def _git_tree_bytes(*args: str, stdin_bytes: bytes = b"") -> bytes:
    try:
        cp = subprocess.run(
            ["git", "-C", engine, "-c", "core.quotepath=off", *args],
            env=deploy_gate.clean_git_env(),
            input=stdin_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("merge-pr: cannot scan merge tree for denylist")
        sys.exit(9)
    if cp.returncode != 0:
        print("merge-pr: cannot scan merge tree for denylist")
        sys.exit(9)
    return cp.stdout


def _tree_hit_paths(tree_sha: str, matcher: _DenylistMatcher):
    if not matcher:
        return
    ls_raw = _git_tree_bytes("ls-tree", "-r", "-z", tree_sha)
    blobs = []
    for entry in ls_raw.split(b"\0"):
        if not entry:
            continue
        meta, tab, path = entry.partition(b"\t")
        parts = meta.split()
        if not tab or len(parts) != 3 or parts[1] not in (b"blob", b"tree", b"commit"):
            print("merge-pr: cannot scan merge tree for denylist")
            sys.exit(9)
        if parts[1] == b"blob":
            blobs.append((parts[2], path))
    raw = _git_tree_bytes("cat-file", "--batch", stdin_bytes=b"".join(sha + b"\n" for sha, _ in blobs))
    pos = 0
    for blob_sha, path in blobs:
        header = _BLOB_HEADER_RE.match(raw, pos)
        end = header.end() + int(header[2]) if header else 0
        if not header or header[1] != blob_sha or raw[end:end + 1] != b"\n":
            print("merge-pr: cannot scan merge tree for denylist")
            sys.exit(9)
        payload = raw[header.end():end]
        pos = end + 1
        if b"\x00" in payload:
            continue
        if _denylist_text_any_hit(payload.decode("utf-8", errors="replace"), matcher):
            yield path
    if pos != len(raw):
        print("merge-pr: cannot scan merge tree for denylist")
        sys.exit(9)


def _pr_commit_messages_for_denylist_legacy() -> list:
    try:
        rev_cp = deploy_gate.run_git(engine, "rev-list", "--reverse", f"{merge_base}..{head}")
    except SystemExit:
        print("merge-pr: cannot read PR commits for denylist")
        sys.exit(9)
    if rev_cp.returncode != 0:
        print("merge-pr: cannot read PR commits for denylist")
        sys.exit(9)
    messages = []
    for line in rev_cp.stdout.splitlines():
        sha = line.strip()
        if not deploy_gate.SHA_RE.fullmatch(sha):
            print("merge-pr: cannot read PR commits for denylist")
            sys.exit(9)
        try:
            log_cp = deploy_gate.run_git(engine, "log", "-1", "--format=%B", sha)
        except SystemExit:
            print("merge-pr: cannot read PR commits for denylist")
            sys.exit(9)
        if log_cp.returncode != 0:
            print("merge-pr: cannot read PR commits for denylist")
            sys.exit(9)
        messages.append(log_cp.stdout)
    return messages


def _pr_commit_messages_for_denylist() -> list:
    try:
        log_cp = deploy_gate.run_git(
            engine,
            "log",
            "--reverse",
            "-z",
            "--format=%H%x1f%B",
            f"{merge_base}..{head}",
        )
    except SystemExit:
        print("merge-pr: cannot read PR commits for denylist")
        sys.exit(9)
    if log_cp.returncode != 0:
        return _pr_commit_messages_for_denylist_legacy()
    if not log_cp.stdout:
        return []
    if not log_cp.stdout.endswith("\x00"):
        print("merge-pr: cannot read PR commits for denylist")
        sys.exit(9)
    messages = []
    for record in log_cp.stdout[:-1].split("\x00"):
        sha, sep, body = record.partition("\x1f")
        if not sep or not deploy_gate.SHA_RE.fullmatch(sha):
            print("merge-pr: cannot read PR commits for denylist")
            sys.exit(9)
        messages.append(body)
    return messages


def _check_denylist_before_merge(tree_sha: str) -> None:
    denylist_path = os.path.join(_workro_config_dir(), "denylist.txt")
    matcher = _load_denylist_patterns(denylist_path)

    pr_title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    pr_body = pr.get("body") if isinstance(pr.get("body"), str) else ""
    title_hits = _denylist_field_hit(pr_title, matcher)
    body_hits = _denylist_text_hits(pr_body, matcher)

    commit_hits = 0
    for message in _pr_commit_messages_for_denylist():
        if _denylist_text_any_hit(message, matcher):
            commit_hits += 1

    tree_hits = 0
    safe_paths = []
    for raw_path in _tree_hit_paths(tree_sha, matcher):
        tree_hits += 1
        if gate_mode == "pre-check":
            path = os.fsdecode(raw_path)
            display = path if path.isprintable() else ascii(path)
            if not _denylist_field_hit(path, matcher) and not _denylist_field_hit(display, matcher):
                safe_paths.append(display)
    if not (title_hits or body_hits or commit_hits or tree_hits):
        return
    if gate_mode == "pre-check":
        print("denylist_hit", *safe_paths)
    else:
        print(
            "merge-pr: denylist refused: "
            f"pr_title={title_hits} pr_body={body_hits} commits={commit_hits} tree_files={tree_hits}"
        )
    sys.exit(9)


def _remove_tree(path: str) -> None:
    for dirpath, dirnames, _ in os.walk(path, topdown=True, followlinks=False):
        try:
            os.chmod(dirpath, 0o700)
        except OSError:
            pass
        for name in dirnames:
            d = os.path.join(dirpath, name)
            try:
                if not os.path.islink(d):
                    os.chmod(d, 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _load_hosted_gate_lines(gh_bin: str, run_id: str) -> list:
    try:
        run = deploy_gate.gh_api_json(
            gh_bin,
            f"repos/{repo}/actions/runs/{run_id}",
            head,
            f"workflow run {run_id}",
        )
    except SystemExit:
        print(f"merge-pr: cannot read workflow run {run_id}")
        sys.exit(9)
    if not isinstance(run, dict):
        print(f"merge-pr: cannot read workflow run {run_id}")
        sys.exit(9)

    run_bad = []
    rid = run.get("id")
    if isinstance(rid, bool) or not isinstance(rid, int) or str(rid) != run_id:
        run_bad.append(f"run id {rid!r} != {run_id}")
    run_repo_obj = run.get("repository")
    run_repo = (
        run_repo_obj.get("full_name").strip()
        if isinstance(run_repo_obj, dict) and isinstance(run_repo_obj.get("full_name"), str)
        else ""
    )
    if run_repo.lower() != repo.lower():
        run_bad.append(f"repository {run_repo!r} != {repo}")
    head_repo_obj = run.get("head_repository")
    if not isinstance(head_repo_obj, dict):
        run_bad.append("head_repository missing")
    else:
        head_repo = (
            head_repo_obj.get("full_name").strip()
            if isinstance(head_repo_obj.get("full_name"), str)
            else ""
        )
        if head_repo.lower() != repo.lower():
            run_bad.append(f"head_repository {head_repo!r} != {repo}")
    run_path = run.get("path")
    if not isinstance(run_path, str) or run_path not in HOSTED_WORKFLOW_PATHS:
        run_bad.append(f"workflow path {run_path!r} != {HOSTED_WORKFLOW_PATH}")
    run_event = run.get("event")
    if not isinstance(run_event, str) or run_event != "workflow_dispatch":
        run_bad.append(f"event {run_event!r} != 'workflow_dispatch'")
    run_branch = run.get("head_branch")
    if not isinstance(run_branch, str) or run_branch != deploy_gate.BASE_BRANCH:
        run_bad.append(f"head_branch {run_branch!r} != {deploy_gate.BASE_BRANCH!r}")
    run_status = run.get("status")
    if not isinstance(run_status, str) or run_status != "completed":
        run_bad.append(f"status {run_status!r} != 'completed'")
    run_conclusion = run.get("conclusion")
    if not isinstance(run_conclusion, str) or run_conclusion != "success":
        run_bad.append(f"conclusion {run_conclusion!r} != 'success'")
    if run_bad:
        print(f"merge-pr: workflow run {run_id} refused: " + "; ".join(run_bad))
        sys.exit(9)

    handled_sigs = [
        sig
        for sig in (
            getattr(signal, "SIGHUP", None),
            getattr(signal, "SIGINT", None),
            getattr(signal, "SIGTERM", None),
            getattr(signal, "SIGQUIT", None),
        )
        if sig is not None
    ]

    def _on_signal(signum, _frame):
        sys.exit(128 + signum)

    tmp_dir = None
    prev_handlers = {}
    for sig in handled_sigs:
        prev = signal.getsignal(sig)
        if prev != signal.SIG_IGN:
            prev_handlers[sig] = signal.signal(sig, _on_signal)
    try:
        tmp_dir = tempfile.mkdtemp(prefix="workro-merge-pr-")
        try:
            dl = subprocess.run(
                [
                    gh_bin,
                    "run",
                    "download",
                    run_id,
                    "-R",
                    f"{VERIFIED_GH_HOST}/{repo}",
                    "-n",
                    HOSTED_ARTIFACT_NAME,
                    "-D",
                    tmp_dir,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=deploy_gate.GH_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} missing or download failed for run {run_id}")
            sys.exit(9)
        if dl.returncode != 0:
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} missing or download failed for run {run_id}")
            sys.exit(9)

        def _walk_err(_exc):
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} unreadable for run {run_id}")
            sys.exit(9)

        record_files = []
        for dirpath, dirnames, filenames in os.walk(tmp_dir, followlinks=False, onerror=_walk_err):
            for name in dirnames:
                entry = os.path.join(dirpath, name)
                try:
                    st = os.lstat(entry)
                except OSError:
                    print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} unreadable for run {run_id}")
                    sys.exit(9)
                if stat.S_ISLNK(st.st_mode):
                    print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} contains symlink for run {run_id}")
                    sys.exit(9)
            for name in filenames:
                entry = os.path.join(dirpath, name)
                try:
                    st = os.lstat(entry)
                except OSError:
                    print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} unreadable for run {run_id}")
                    sys.exit(9)
                if stat.S_ISLNK(st.st_mode):
                    print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} contains symlink for run {run_id}")
                    sys.exit(9)
                if not stat.S_ISREG(st.st_mode):
                    print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} contains non-regular file for run {run_id}")
                    sys.exit(9)
                record_files.append(entry)

        if not record_files:
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} missing record file for run {run_id}")
            sys.exit(9)
        if len(record_files) > 1:
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} contains more than one record file ({len(record_files)}) for run {run_id}")
            sys.exit(9)

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = -1
        try:
            fd = os.open(record_files[0], flags)
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                os.close(fd)
                fd = -1
                print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} contains non-regular file for run {run_id}")
                sys.exit(9)
            if fst.st_size > MAX_HOSTED_RECORD_BYTES:
                os.close(fd)
                fd = -1
                print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} record exceeds size limit for run {run_id}")
                sys.exit(9)
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw_bytes = fh.read(MAX_HOSTED_RECORD_BYTES + 1)
            if len(raw_bytes) > MAX_HOSTED_RECORD_BYTES:
                print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} record exceeds size limit for run {run_id}")
                sys.exit(9)
            text = raw_bytes.decode("utf-8")
            lines = [line.rstrip("\r\n") for line in io.StringIO(text, newline=None).readlines()]
        except (OSError, UnicodeDecodeError):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} record unreadable for run {run_id}")
            sys.exit(9)

        if not lines or not any(line.strip() for line in lines):
            print(f"merge-pr: artifact {HOSTED_ARTIFACT_NAME} record is empty for run {run_id}")
            sys.exit(9)
        return lines
    finally:
        for sig in prev_handlers:
            signal.signal(sig, signal.SIG_IGN)
        try:
            if tmp_dir is not None:
                _remove_tree(tmp_dir)
        finally:
            for sig, prev in prev_handlers.items():
                signal.signal(sig, prev)


def _check_hosted_record_strict(lines: list) -> None:
    if len(lines) != 5:
        print(f"merge-pr: hosted gate record refused: expected 5 lines, got {len(lines)}")
        sys.exit(9)
    checks = (
        (1, HOSTED_TREE_RE, "tree SHA"),
        (2, HOSTED_PYTEST_SUMMARY_RE, "suite pytest summary"),
        (3, HOSTED_PYTEST_SUMMARY_RE, "test_workro_run pytest summary"),
        (4, HOSTED_LEAK_RE, "leak=0"),
        (5, HOSTED_SUITE_SECONDS_RE, "suite_seconds=<int>"),
    )
    bad_strict = []
    for lineno, pat, label in checks:
        if not pat.fullmatch(lines[lineno - 1]):
            bad_strict.append(f"line {lineno} does not match {label}")
    if bad_strict:
        print("merge-pr: hosted gate record refused: " + "; ".join(bad_strict))
        sys.exit(9)


def _fetch_failed(target_head: str = "") -> None:
    if batch_heads:
        suffix = f" for {target_head}" if target_head else ""
        print(f"merge-pr: batch fetch failed{suffix} (batch: {batch_desc})")
    else:
        print("merge-pr: fetch failed")
    sys.exit(9)


def _conflict_msg(target_head: str) -> str:
    if batch_heads:
        return f"merge-pr: batch merge-tree conflict for {target_head} (batch: {batch_desc})"
    return "merge-pr: merge-tree conflict"


def _merge_tree(ref_a: str, ref_b: str, target_head: str) -> str:
    try:
        mt_cp = deploy_gate.run_git(engine, "merge-tree", "--write-tree", ref_a, ref_b)
    except SystemExit:
        print(_conflict_msg(target_head))
        sys.exit(9)
    if mt_cp.returncode != 0:
        print(_conflict_msg(target_head))
        sys.exit(9)
    mt_lines = [line.strip() for line in mt_cp.stdout.splitlines() if line.strip()]
    tree_sha = mt_lines[0] if mt_lines else ""
    if not deploy_gate.SHA_RE.fullmatch(tree_sha):
        print(_conflict_msg(target_head))
        sys.exit(9)
    return tree_sha


def _check_heads_not_in_main(main_sha: str) -> None:
    for candidate in (head, *batch_heads):
        try:
            anc = deploy_gate.run_git(engine, "merge-base", "--is-ancestor", candidate, main_sha)
        except SystemExit:
            print(f"merge-pr: cannot check ancestry for {candidate}")
            sys.exit(9)
        if anc.returncode == 0:
            print(f"merge-pr: head already in origin/main: {candidate}")
            sys.exit(9)
        if anc.returncode != 1:
            print(f"merge-pr: cannot check ancestry for {candidate}")
            sys.exit(9)


def _parse_retry_delays(env_name: str, default: tuple) -> tuple:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    parsed = []
    for tok in raw.replace(",", " ").split():
        try:
            val = float(tok)
        except ValueError:
            return default
        if not (0.0 <= val <= 10.0) or len(parsed) >= 5:
            return default
        parsed.append(val)
    return tuple(parsed) if parsed else default


_FETCH_RETRY_DELAYS = _parse_retry_delays("WORKRO_MERGE_FETCH_DELAYS", (1.0, 2.0))


def _git_fetch_with_retry(*fetch_args: str, target_head: str = "") -> None:
    total = len(_FETCH_RETRY_DELAYS) + 1
    for attempt in range(total):
        ok = False
        rc = None
        try:
            cp = deploy_gate.run_git(engine, *fetch_args)
            rc = cp.returncode
            ok = cp.returncode == 0
        except SystemExit:
            ok = False
        if ok:
            return
        if attempt < len(_FETCH_RETRY_DELAYS):
            delay = _FETCH_RETRY_DELAYS[attempt]
            sys.stderr.write(
                f"merge-pr: git fetch failed (attempt {attempt + 1}/{total}, rc={rc}); retrying in {delay}s\n"
            )
            if delay > 0:
                time.sleep(delay)
            continue
        _fetch_failed(target_head)


def _fetch_hosted_heads() -> str:
    _git_fetch_with_retry("fetch", "-q", "--no-tags", "origin", f"+{MAIN_REF}:{ORIGIN_MAIN_REF}", head, target_head=head)
    for other in batch_heads:
        _git_fetch_with_retry("fetch", "-q", "--no-tags", "origin", other, target_head=other)
    try:
        main_cp = deploy_gate.run_git(engine, "rev-parse", "--verify", f"{ORIGIN_MAIN_REF}^{{commit}}")
    except SystemExit:
        _fetch_failed()
    main_sha = main_cp.stdout.strip()
    if main_cp.returncode != 0 or not deploy_gate.SHA_RE.fullmatch(main_sha):
        _fetch_failed()
    return main_sha.lower()


def _fetch_hosted_main_only() -> str:
    _git_fetch_with_retry("fetch", "-q", "--no-tags", "origin", f"+{MAIN_REF}:{ORIGIN_MAIN_REF}")
    try:
        main_cp = deploy_gate.run_git(engine, "rev-parse", "--verify", f"{ORIGIN_MAIN_REF}^{{commit}}")
    except SystemExit:
        _fetch_failed()
    main_sha = main_cp.stdout.strip()
    if main_cp.returncode != 0 or not deploy_gate.SHA_RE.fullmatch(main_sha):
        _fetch_failed()
    return main_sha.lower()


def _github_main_sha(gh_bin: str) -> str:
    try:
        ref = deploy_gate.gh_api_json(gh_bin, f"repos/{repo}/git/ref/heads/{deploy_gate.BASE_BRANCH}", head, "main ref")
    except SystemExit:
        ref = None
    if isinstance(ref, dict) and ref.get("ref") == MAIN_REF:
        obj = ref.get("object")
        if isinstance(obj, dict) and obj.get("type") == "commit":
            sha = obj.get("sha")
            if isinstance(sha, str) and deploy_gate.SHA_RE.fullmatch(sha):
                return sha.lower()
    print("merge-pr: cannot verify GitHub main SHA")
    sys.exit(9)


gh_bin = None
merge_base = "origin/main"
if gate_mode == "run":
    merge_base = _fetch_hosted_heads()
    _check_heads_not_in_main(merge_base)
    gh_bin = shutil.which("gh")
    if not gh_bin:
        print("merge-pr: gh not found")
        sys.exit(9)
    raw_lines = _load_hosted_gate_lines(gh_bin, gate_arg)
    github_main = _github_main_sha(gh_bin)
    if merge_base != github_main:
        merge_base = _fetch_hosted_main_only()
        for attempt, delay in enumerate(_FETCH_RETRY_DELAYS, 1):
            if merge_base == github_main:
                break
            sys.stderr.write(
                f"merge-pr: fetched origin/main ({merge_base}) lags behind GitHub main ({github_main}) "
                f"(retry {attempt}/{len(_FETCH_RETRY_DELAYS)}); retrying in {delay}s\n"
            )
            if delay > 0:
                time.sleep(delay)
            merge_base = _fetch_hosted_main_only()
        if merge_base != github_main:
            print(f"merge-pr: fetched origin/main {merge_base} != GitHub main {github_main}, refusing")
            sys.exit(9)
        _check_heads_not_in_main(merge_base)
elif gate_mode == "pre-check":
    merge_base = gate_arg
else:
    _git_fetch_with_retry("fetch", "-q", "origin", "main", head, target_head=head)

first_tree = want = _merge_tree(merge_base, head, head)

if batch_heads:
    def _batch_commit(tree_sha: str, parent_a: str, parent_b: str) -> str:
        try:
            ct_cp = deploy_gate.run_git(
                engine,
                "-c",
                "user.name=Workro",
                "-c",
                "user.email=workro.invalid",
                "commit-tree",
                tree_sha,
                "-p",
                parent_a,
                "-p",
                parent_b,
                "-m",
                "batch-check",
            )
        except SystemExit:
            print(f"merge-pr: batch commit-tree failed (batch: {batch_desc})")
            sys.exit(9)
        commit_sha = ct_cp.stdout.strip() if ct_cp.returncode == 0 else ""
        if not deploy_gate.SHA_RE.fullmatch(commit_sha):
            print(f"merge-pr: batch commit-tree failed (batch: {batch_desc})")
            sys.exit(9)
        return commit_sha

    cur_commit = _batch_commit(want, merge_base, head)
    for idx, other in enumerate(batch_heads):
        if gate_mode != "run":
            _git_fetch_with_retry("fetch", "-q", "origin", other, target_head=other)
        want = _merge_tree(cur_commit, other, other)
        if idx + 1 < len(batch_heads):
            cur_commit = _batch_commit(want, cur_commit, other)

if gate_mode != "pre-check":
    if gate_mode == "file":
        try:
            with open(gate_arg, encoding="utf-8") as fh:
                raw_lines = [line.rstrip("\r\n") for line in fh.readlines()]
        except (OSError, UnicodeDecodeError):
            print("merge-pr: gate record missing")
            sys.exit(9)

    bad = []
    first_line = raw_lines[0] if raw_lines else None
    if first_line != want:
        if batch_heads:
            bad.append(f"tree {first_line!r} != batch merge result {want} (batch: {batch_desc})")
        else:
            bad.append(f"tree {first_line!r} != merge result {want}")
    stripped = [line.strip() for line in raw_lines]
    passed = [line for line in raw_lines if re.search(r"\b\d+ passed\b", line)]
    if len(passed) < 2:
        bad.append("missing full-suite or test_workro_run line")
    if any(re.search(r"\b(failed|errors?|conflicts?)\b", line, re.IGNORECASE) for line in raw_lines):
        bad.append("failure line present")
    if "leak=0" not in stripped or any(re.fullmatch(r"leak=.*", line) and line != "leak=0" for line in stripped):
        bad.append("leak=0 missing")
    if not any(re.fullmatch(r"suite_seconds=\d+", line) for line in stripped):
        bad.append("suite_seconds missing")
    if bad:
        print("merge-pr: gate record refused: " + "; ".join(bad))
        sys.exit(9)
    if gate_mode == "run":
        _check_hosted_record_strict(raw_lines)
    if batch_heads:
        print(f"merge-pr: gate record ok for batch tree {want} (batch: {batch_desc})")
    else:
        print(f"merge-pr: gate record ok for tree {want}")

if gh_bin is None:
    gh_bin = shutil.which("gh")
    if not gh_bin:
        print("merge-pr: gh not found")
        sys.exit(9)

deploy_gate.REPO = repo
pr_endpoint = f"repos/{repo}/pulls/{pr_num}"
try:
    pr = deploy_gate.gh_api_json(gh_bin, pr_endpoint, head, f"PR #{pr_num}")
except SystemExit:
    print(f"merge-pr: cannot read PR {pr_num}")
    sys.exit(9)
if not isinstance(pr, dict):
    print(f"merge-pr: cannot read PR {pr_num}")
    sys.exit(9)

head_obj = pr.get("head")
cur = head_obj.get("sha").strip() if isinstance(head_obj, dict) and isinstance(head_obj.get("sha"), str) else ""
if cur.lower() != head.lower():
    print(f"merge-pr: head is {cur}, expected {head}")
    sys.exit(9)
if not deploy_gate.valid_pr_base(pr) or pr.get("state") != "open" or pr.get("merged") is not False:
    print(f"merge-pr: PR {pr_num} base or state invalid")
    sys.exit(9)

owner, name = repo.split("/", 1)
query_first = (
    "query($owner:String!,$name:String!,$n:Int!){"
    "repository(owner:$owner,name:$name){"
    "pullRequest(number:$n){"
    "reviewThreads(first:100){totalCount pageInfo{hasNextPage endCursor} nodes{isResolved}}"
    "}}}"
)
query_next = (
    "query($owner:String!,$name:String!,$n:Int!,$after:String!){"
    "repository(owner:$owner,name:$name){"
    "pullRequest(number:$n){"
    "reviewThreads(first:100,after:$after){totalCount pageInfo{hasNextPage endCursor} nodes{isResolved}}"
    "}}}"
)
nodes = []
total = None
cursor = None
seen_cursors = set()
max_thread_pages = 100
for _page in range(max_thread_pages):
    gql_cmd = [
        gh_bin,
        "api",
        "graphql",
        "--hostname",
        VERIFIED_GH_HOST,
        "-f",
        f"query={query_next if cursor is not None else query_first}",
        "-f",
        f"owner={owner}",
        "-f",
        f"name={name}",
        "-F",
        f"n={pr_num}",
    ]
    if cursor is not None:
        gql_cmd.extend(["-f", f"after={cursor}"])
    try:
        gql = subprocess.run(
            gql_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=deploy_gate.GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("merge-pr: cannot read review threads")
        sys.exit(9)
    if gql.returncode != 0:
        print("merge-pr: cannot read review threads")
        sys.exit(9)

    try:
        payload = json.loads(gql.stdout)
        if not isinstance(payload, dict) or payload.get("errors"):
            raise ValueError("graphql error")
        threads = payload["data"]["repository"]["pullRequest"]["reviewThreads"]
        page_total = threads["totalCount"]
        page_nodes = threads["nodes"]
        page_info = threads.get("pageInfo")
    except (ValueError, KeyError, TypeError):
        print("merge-pr: cannot read review threads")
        sys.exit(9)

    if not isinstance(page_total, int) or isinstance(page_total, bool) or page_total < 0 or not isinstance(page_nodes, list):
        print("merge-pr: cannot read review threads")
        sys.exit(9)
    if total is None:
        total = page_total
    elif page_total != total:
        print("merge-pr: incomplete review threads, refusing")
        sys.exit(9)

    nodes.extend(page_nodes)

    if page_info is None:
        break
    if not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool):
        print("merge-pr: cannot read review threads")
        sys.exit(9)
    if not page_info["hasNextPage"]:
        break
    end_cursor = page_info.get("endCursor")
    if not isinstance(end_cursor, str) or not end_cursor or end_cursor in seen_cursors:
        print("merge-pr: incomplete review threads, refusing")
        sys.exit(9)
    seen_cursors.add(end_cursor)
    cursor = end_cursor
else:
    print("merge-pr: incomplete review threads, refusing")
    sys.exit(9)

if total is None or len(nodes) < total:
    print("merge-pr: incomplete review threads, refusing")
    sys.exit(9)

unresolved = sum(1 for node in nodes if not (isinstance(node, dict) and node.get("isResolved") is True))
if unresolved != 0:
    if gate_mode == "pre-check":
        print("unresolved_threads")
    else:
        print(f"merge-pr: {unresolved} unresolved review thread(s) on PR {pr_num}, refusing")
    sys.exit(9)

if gate_mode != "pre-check":
    print(f"merge-pr: PR {pr_num} head {head}, threads {total}, unresolved 0")

if gate_mode == "pre-check":
    _check_denylist_before_merge(first_tree)
    sys.exit(0)

try:
    sig_deploy_root = deploy_gate.resolve_deploy_root(os.environ)
except deploy_gate.SignatureCheckError as exc:
    print(f"merge-pr: {exc.code}: {exc.message}")
    sys.exit(9)

_check_denylist_before_merge(first_tree)

try:
    sig_policy = deploy_gate.load_signature_policy(sig_deploy_root)
except deploy_gate.SignatureCheckError as exc:
    for sig_notice in exc.notices:
        print(f"merge-pr: {sig_notice}")
    print(f"merge-pr: {exc.code}: {exc.message}")
    sys.exit(9)
for sig_notice in sig_policy.notices:
    print(f"merge-pr: {sig_notice}")

try:
    merger_user = deploy_gate._gh_api_json_strict(gh_bin, "user", head, "合并者")
except deploy_gate.SignatureCheckError as exc:
    print(f"merge-pr: merger_missing: {exc.message}")
    sys.exit(9)
try:
    merger_login = deploy_gate.validate_merger_user(merger_user, sig_policy, head)
except deploy_gate.SignatureCheckError as exc:
    print(f"merge-pr: {exc.code}: {exc.message}")
    sys.exit(9)

try:
    sig_result = deploy_gate.verify_head_signatures(
        repo=repo,
        pr_num=pr_num,
        head_sha=head,
        policy=sig_policy,
        pr_detail=pr,
        base_contexts=(deploy_gate.DEFAULT_REVIEW_CONTEXT,),
        caller_tier=caller_tier or None,
        caller="merge-pr",
        merger_login=merger_login,
        gh_bin=gh_bin,
    )
except deploy_gate.SignatureCheckError as exc:
    if exc.tier is not None:
        print(deploy_gate.format_tier_line("merge-pr", pr_num, exc.tier, exc.tier_reason))
    print(f"merge-pr: {exc.code}: {exc.message}")
    sys.exit(9)
print(deploy_gate.format_tier_line("merge-pr", pr_num, sig_result.tier, sig_result.tier_reason))


_SQUASH_COAUTHOR_RE = re.compile(r"^\s*Co-authored-by\s*:", re.IGNORECASE)
_SQUASH_EXACT_TRAILER_RE = re.compile(r"^\s*(?:Claude-Session|Cursor-Task|Workro-Attempt-UUID)\s*:")


def _build_squash_subject() -> str:
    pr_title = pr.get("title")
    if not isinstance(pr_title, str) or not pr_title.strip() or "\n" in pr_title or "\r" in pr_title or "\x00" in pr_title:
        print(f"merge-pr: cannot read PR {pr_num} title")
        sys.exit(9)
    return f"{pr_title} (#{pr_num})"


def _build_squash_body() -> str:
    try:
        log_cp = deploy_gate.run_git(engine, "log", "-1", "--format=%B", head)
    except SystemExit:
        print("merge-pr: cannot read head commit message")
        sys.exit(9)
    if log_cp.returncode != 0:
        print("merge-pr: cannot read head commit message")
        sys.exit(9)
    raw_lines = log_cp.stdout.replace("\r\n", "\n").split("\n")
    kept = [
        line for line in raw_lines
        if not (_SQUASH_COAUTHOR_RE.match(line) or _SQUASH_EXACT_TRAILER_RE.match(line))
    ]
    subj_idx = next((idx for idx, line in enumerate(kept) if line.strip()), None)
    if subj_idx is None:
        return ""
    body_lines = kept[subj_idx + 1:]
    while body_lines and not body_lines[0].strip():
        body_lines.pop(0)
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    return "\n".join(body_lines)


def _read_squash_commit():
    try:
        merged_pr = deploy_gate.gh_api_json(gh_bin, pr_endpoint, head, f"merged PR #{pr_num}")
        if not isinstance(merged_pr, dict) or merged_pr.get("merged") is not True or not deploy_gate.valid_pr_base(merged_pr):
            return None
        squash_sha = merged_pr.get("merge_commit_sha")
        if not isinstance(squash_sha, str) or not deploy_gate.SHA_RE.fullmatch(squash_sha):
            return None
        squash = deploy_gate.gh_api_json(gh_bin, f"repos/{repo}/git/commits/{squash_sha}", head, "squash commit")
    except SystemExit:
        return None
    return squash if isinstance(squash, dict) and squash.get("sha") == squash_sha else None


squash_subject = _build_squash_subject()
squash_body = _build_squash_body()
merge_cmd = [
    gh_bin,
    "pr",
    "merge",
    pr_num,
    "-R",
    f"{VERIFIED_GH_HOST}/{repo}",
    "--squash",
    "--match-head-commit",
    head,
    "--subject",
    squash_subject,
    "--body",
    squash_body,
]

_TRANSIENT_MERGE_ERR_RE = re.compile(
    r"(?:"
    r"base branch was modified"
    r"|try(?:\s+the\s+merge)?\s+again"
    r"|not\s+mergeable"
    r"|mergeable\s+state"
    r"|status\s+check.*pending"
    r"|50[0234]\b"
    r"|internal\s+server\s+error"
    r"|bad\s+gateway"
    r"|service\s+unavailable"
    r"|gateway\s+timeout"
    r"|connection\s+reset"
    r"|tls\s+handshake\s+timeout"
    r"|unexpected\s+eof"
    r")",
    re.IGNORECASE,
)
_NON_TRANSIENT_MERGE_ERR_RE = re.compile(
    r"(?:"
    r"head\s+branch\s+was\s+modified"
    r"|expected\s+head\s+oid"
    r"|already\s+merged"
    r"|not\s+open"
    r"|pull\s+request\s+is\s+closed"
    r"|review\s+is\s+required"
    r"|forbidden|unauthorized|401\b|403\b|404\b"
    r")",
    re.IGNORECASE,
)

_MERGE_RETRY_DELAYS = _parse_retry_delays("WORKRO_MERGE_RETRY_DELAYS", (1.0, 2.0, 3.0))
merged = None
for attempt in range(len(_MERGE_RETRY_DELAYS) + 1):
    if gate_mode == "run":
        github_main = _github_main_sha(gh_bin)
        if github_main != merge_base:
            print(f"merge-pr: main moved before merge ({merge_base} -> {github_main}), refusing")
            sys.exit(9)
    elif gate_mode == "file" and attempt > 0:
        try:
            recheck_pr = deploy_gate.gh_api_json(gh_bin, pr_endpoint, head, f"PR #{pr_num}")
        except SystemExit:
            print(f"merge-pr: cannot verify PR {pr_num} status before retry; inspect main and PR merge status")
            sys.exit(9)
        if not isinstance(recheck_pr, dict):
            print(f"merge-pr: cannot verify PR {pr_num} status before retry; inspect main and PR merge status")
            sys.exit(9)
        recheck_head_obj = recheck_pr.get("head")
        recheck_head = (
            recheck_head_obj.get("sha").strip()
            if isinstance(recheck_head_obj, dict) and isinstance(recheck_head_obj.get("sha"), str)
            else ""
        )
        if recheck_pr.get("merged") is True:
            merge_sha = recheck_pr.get("merge_commit_sha")
            if (
                deploy_gate.valid_pr_base(recheck_pr)
                and recheck_head.lower() == head.lower()
                and isinstance(merge_sha, str)
                and deploy_gate.SHA_RE.fullmatch(merge_sha)
            ):
                print(f"merge-pr: PR {pr_num} already merged ({merge_sha}); skipping retry")
                break
            print(f"merge-pr: PR {pr_num} already merged with unexpected head/base; refusing retry")
            sys.exit(9)
        if not deploy_gate.valid_pr_base(recheck_pr) or recheck_head.lower() != head.lower():
            print(f"merge-pr: PR {pr_num} head or base changed before retry; refusing")
            sys.exit(9)
        if recheck_pr.get("state") != "open" or recheck_pr.get("merged") is not False:
            print(f"merge-pr: PR {pr_num} is no longer open; refusing retry")
            sys.exit(9)
    sys.stdout.flush()
    try:
        merged = subprocess.run(
            merge_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=deploy_gate.GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        print(f"merge-pr: squash merge outcome unknown for PR {pr_num}; inspect main and PR merge status")
        sys.exit(9)
    if merged.returncode == 0:
        if merged.stdout:
            sys.stdout.write(merged.stdout)
        if merged.stderr:
            sys.stderr.write(merged.stderr)
        break
    combined_err = (merged.stderr or "") + "\n" + (merged.stdout or "")
    is_transient = (
        bool(_TRANSIENT_MERGE_ERR_RE.search(combined_err))
        and not _NON_TRANSIENT_MERGE_ERR_RE.search(combined_err)
    )
    if is_transient and attempt < len(_MERGE_RETRY_DELAYS):
        delay = _MERGE_RETRY_DELAYS[attempt]
        sys.stderr.write(
            f"merge-pr: transient squash merge failure on PR {pr_num} "
            f"(attempt {attempt + 1}/{len(_MERGE_RETRY_DELAYS) + 1}, rc={merged.returncode}); retrying in {delay}s\n"
        )
        if delay > 0:
            time.sleep(delay)
        continue
    if merged.stdout:
        sys.stdout.write(merged.stdout)
    if merged.stderr:
        sys.stderr.write(merged.stderr)
    sys.exit(merged.returncode)

if gate_mode == "run":
    squash = _read_squash_commit()
    if squash is None:
        print(f"merge-pr: cannot verify resulting squash for PR {pr_num}; inspect main and PR merge status")
        sys.exit(9)
    parents, tree = squash.get("parents"), squash.get("tree")
    if (
        not isinstance(parents, list) or len(parents) != 1 or not isinstance(parents[0], dict)
        or parents[0].get("sha") != merge_base or not isinstance(tree, dict) or tree.get("sha") != first_tree
    ):
        print(f"merge-pr: PR {pr_num} was merged, but squash {squash['sha']} does not match the gated parent/tree; inspect main")
        sys.exit(9)
PY
