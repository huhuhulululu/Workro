#!/usr/bin/env python3
"""usage: WORKRO_OPS_ENGINE=<engine-checkout> premise-scan.py <base-sha> <out> <term>...

Required env:
  WORKRO_OPS_ENGINE  Path to the git checkout to scan (no default).

Lists every assertion line in tests/ at <base-sha> that names one of <term>
(changed functions, flags, reason strings), plus assertEqual/assertNotIn/assertIn/
assertIsNone/assertIsNotNone lines in any test function that references one of them.
Tracked names are read with -z (no git path quoting). Writes <out>; launch scripts use launch-guard.sh to require that <out> exists,
is non-empty, and is newer than the spec file.
"""

import os
import re
import subprocess
import sys

GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def _clean_git_env() -> dict:
    env = os.environ.copy()
    for key in GIT_ENV_STRIP:
        env.pop(key, None)
    return env


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    engine = os.environ.get("WORKRO_OPS_ENGINE", "")
    if not engine:
        sys.stderr.write("premise-scan: missing required environment variable WORKRO_OPS_ENGINE\n")
        return 2
    if len(args) < 3:
        sys.stderr.write(
            "premise-scan: usage: WORKRO_OPS_ENGINE=<engine-checkout> premise-scan.py <base-sha> <out> <term>...\n"
        )
        return 2

    base, out_path, terms = args[0], args[1], args[2:]
    git_env = _clean_git_env()

    try:
        files_out = subprocess.check_output(
            ["git", "-c", "core.quotepath=off", "-C", engine, "ls-tree", "-r", "-z", "--name-only", base, "tests/"],
            env=git_env,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"premise-scan: git ls-tree failed: {exc}\n")
        return 1
    # -z output is NUL-separated and never path-quoted, so non-ASCII names survive intact.
    files = [name.decode("utf-8", "surrogateescape") for name in files_out.split(b"\0") if name]

    hits = []
    for rel_path in files:
        if not rel_path.endswith(".py"):
            continue
        try:
            src = subprocess.check_output(
                ["git", "-C", engine, "show", f"{base}:{rel_path}".encode("utf-8", "surrogateescape")],
                env=git_env,
            ).decode("utf-8", "replace").splitlines()
        except (OSError, subprocess.CalledProcessError) as exc:
            sys.stderr.write(f"premise-scan: git show failed for {rel_path}: {exc}\n")
            return 1
        func, func_uses = None, False
        for lineno, line in enumerate(src, 1):
            match = re.match(r"\s*def (test_\w+)", line)
            if match:
                func, func_uses = match.group(1), False
            if any(term in line for term in terms):
                func_uses = True
            if re.search(r"\bassert\w*\(|^\s*assert\b", line) and (
                any(term in line for term in terms)
                or (func_uses and re.search(r"assert(Equal|NotIn|In|IsNone|IsNotNone)\b", line))
            ):
                hits.append(f"{rel_path}:{lineno}:{func}: {line.strip()[:200]}")

    with open(out_path, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(f"base={base} terms={' '.join(terms)}\n" + "\n".join(hits) + "\n")
    print(f"{len(hits)} assertion lines -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
