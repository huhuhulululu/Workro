#!/usr/bin/env bash
# usage: WORKRO_OPS_REPO=<owner/name> WORKRO_OPS_ENGINE=<engine-checkout> merge-pr.sh <pr-number> <head-sha> <gate-record> [<other-batch-head>...]
#   Required env:
#     WORKRO_OPS_REPO    GitHub repository slug owner/name (no default).
#     WORKRO_OPS_ENGINE  Local engine git checkout used for fetch and merge-tree (no default).
#   Optional trailing arguments list the other heads of the same gated batch that are
#   not merged yet. Without them, <gate-record> line 1 must equal the tree from
#   git merge-tree --write-tree origin/main <head-sha>. With them, each listed head is
#   fetched and merged in the given order after <head-sha>, and <gate-record> line 1 must
#   equal that batch tree; any mismatch or conflict refuses with exit 9.
#   Also refuses (exit 9) unless <gate-record> contains at least two "<N> passed" lines,
#   no failure/error/conflict line, leak=0, and suite_seconds=<int>, and unless the PR is
#   open/unmerged targeting main on WORKRO_OPS_REPO with head <head-sha> and zero
#   unresolved review threads (<= 100 total). Then squash-merges with --match-head-commit.
#   Reuses repo/SHA validation, sanitized git execution, GitHub REST API wrapper, and PR base validation
#   from scripts/lib/deploy_gate.py.
#   Every gh call targets the verified host github.com: GH_HOST is pinned for the checks and the
#   merge, the API calls pass --hostname github.com, and the merge names -R github.com/<owner/name>.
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

N="${1:-}"
H="${2:-}"
G="${3:-}"
R="$WORKRO_OPS_REPO"
E="$WORKRO_OPS_ENGINE"

if [ -z "$N" ] || [ -z "$H" ]; then
  echo "merge-pr: usage: WORKRO_OPS_REPO=<owner/name> WORKRO_OPS_ENGINE=<engine-checkout> merge-pr.sh <pr-number> <head-sha> <gate-record> [<other-batch-head>...]" >&2
  exit 2
fi
if [ -z "$G" ] || [ ! -f "$G" ]; then
  echo "merge-pr: gate record missing"
  exit 9
fi
shift 3

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
DEPLOY_GATE_PY="${SCRIPT_DIR}/../lib/deploy_gate.py"
if [ -L "$DEPLOY_GATE_PY" ] || [ ! -f "$DEPLOY_GATE_PY" ] || [ ! -r "$DEPLOY_GATE_PY" ]; then
  echo "merge-pr: missing scripts/lib/deploy_gate.py" >&2
  exit 9
fi

GH_HOST="$VERIFIED_GH_HOST" python3 -I -B - "$DEPLOY_GATE_PY" "$R" "$E" "$N" "$H" "$G" "$@" <<'PY' || exit $?
import importlib.util
import json
import re
import shutil
import subprocess
import sys

deploy_gate_py, repo, engine, pr_num, head, gate_path = sys.argv[1:7]
batch_heads = sys.argv[7:]

spec = importlib.util.spec_from_file_location("deploy_gate", deploy_gate_py)
if spec is None or spec.loader is None:
    sys.stderr.write("merge-pr: cannot load scripts/lib/deploy_gate.py\n")
    sys.exit(9)
deploy_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_gate)

if not deploy_gate.REPO_RE.fullmatch(repo) or ".." in repo:
    sys.stderr.write(f"merge-pr: invalid WORKRO_OPS_REPO: {repo}\n")
    sys.exit(2)
if not re.fullmatch(r"[1-9][0-9]*", pr_num):
    print(f"merge-pr: invalid PR number: {pr_num}")
    sys.exit(9)
if not deploy_gate.SHA_RE.fullmatch(head):
    print(f"merge-pr: invalid head SHA: {head}")
    sys.exit(9)
for other in batch_heads:
    if not deploy_gate.SHA_RE.fullmatch(other):
        print(f"merge-pr: invalid batch head SHA: {other}")
        sys.exit(9)

try:
    fetch_cp = deploy_gate.run_git(engine, "fetch", "-q", "origin", "main", head)
except SystemExit:
    print("merge-pr: fetch failed")
    sys.exit(9)
if fetch_cp.returncode != 0:
    print("merge-pr: fetch failed")
    sys.exit(9)

try:
    mt_cp = deploy_gate.run_git(engine, "merge-tree", "--write-tree", "origin/main", head)
except SystemExit:
    print("merge-pr: merge-tree conflict")
    sys.exit(9)
if mt_cp.returncode != 0:
    print("merge-pr: merge-tree conflict")
    sys.exit(9)
mt_lines = [line.strip() for line in mt_cp.stdout.splitlines() if line.strip()]
want = mt_lines[0] if mt_lines else ""
if not deploy_gate.SHA_RE.fullmatch(want):
    print("merge-pr: merge-tree conflict")
    sys.exit(9)

batch_desc = " ".join(batch_heads)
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

    cur_commit = _batch_commit(want, "origin/main", head)
    for idx, other in enumerate(batch_heads):
        try:
            other_fetch = deploy_gate.run_git(engine, "fetch", "-q", "origin", other)
        except SystemExit:
            print(f"merge-pr: batch fetch failed for {other}")
            sys.exit(9)
        if other_fetch.returncode != 0:
            print(f"merge-pr: batch fetch failed for {other}")
            sys.exit(9)
        try:
            mt_cp = deploy_gate.run_git(engine, "merge-tree", "--write-tree", cur_commit, other)
        except SystemExit:
            print(f"merge-pr: batch merge-tree conflict for {other} (batch: {batch_desc})")
            sys.exit(9)
        if mt_cp.returncode != 0:
            print(f"merge-pr: batch merge-tree conflict for {other} (batch: {batch_desc})")
            sys.exit(9)
        mt_lines = [line.strip() for line in mt_cp.stdout.splitlines() if line.strip()]
        want = mt_lines[0] if mt_lines else ""
        if not deploy_gate.SHA_RE.fullmatch(want):
            print(f"merge-pr: batch merge-tree conflict for {other} (batch: {batch_desc})")
            sys.exit(9)
        if idx + 1 < len(batch_heads):
            cur_commit = _batch_commit(want, cur_commit, other)

try:
    with open(gate_path, encoding="utf-8") as fh:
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
if batch_heads:
    print(f"merge-pr: gate record ok for batch tree {want} (batch: {batch_desc})")
else:
    print(f"merge-pr: gate record ok for tree {want}")

gh_bin = shutil.which("gh")
if not gh_bin:
    print("merge-pr: gh not found")
    sys.exit(9)

deploy_gate.REPO = repo
try:
    pr = deploy_gate.gh_api_json(gh_bin, f"repos/{repo}/pulls/{pr_num}", head, f"PR #{pr_num}")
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
query = (
    "query($owner:String!,$name:String!,$n:Int!){"
    "repository(owner:$owner,name:$name){"
    "pullRequest(number:$n){"
    "reviewThreads(first:100){totalCount nodes{isResolved}}"
    "}}}"
)
try:
    gql = subprocess.run(
        [
            gh_bin,
            "api",
            "graphql",
            "--hostname",
            "github.com",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"n={pr_num}",
        ],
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
    total = threads["totalCount"]
    nodes = threads["nodes"]
except (ValueError, KeyError, TypeError):
    print("merge-pr: cannot read review threads")
    sys.exit(9)

if not isinstance(total, int) or isinstance(total, bool) or not isinstance(nodes, list):
    print("merge-pr: cannot read review threads")
    sys.exit(9)
if total > 100:
    print("merge-pr: more than 100 threads, refusing")
    sys.exit(9)
if len(nodes) < total:
    print("merge-pr: incomplete review threads, refusing")
    sys.exit(9)

unresolved = sum(1 for node in nodes if not (isinstance(node, dict) and node.get("isResolved") is True))
if unresolved != 0:
    print(f"merge-pr: {unresolved} unresolved review thread(s) on PR {pr_num}, refusing")
    sys.exit(9)

print(f"merge-pr: PR {pr_num} head {head}, threads {total}, unresolved 0")
PY

GH_HOST="$VERIFIED_GH_HOST" gh pr merge "$N" -R "$VERIFIED_GH_HOST/$R" --squash --match-head-commit "$H"
